"""Which passes leave the dashboard (#1157 spec §3.2, holder 2).

A pass is *bulk* when it would do corpus-scale work. Two tests decide it,
over the plan's own scope (every enumerated source file for a full plan, the
exact path set for a targeted one), immediately before the sync call:

0. **Refusals first.** When the sync would defer or refuse instead of doing
   the pass's work (`_cctally_cache.*_sync_refusal`, read through the sync's
   own preflight helpers), the pass stays in-process, whatever its markers or
   size: a successful child pass would clear none of those conditions, so
   every recurring pass would otherwise be a child that does nothing. The
   refusal is cheap in-process, as it was before #1157. Examples: a targeted
   call meeting a consumed marker, a malformed replay record, the rebuild
   preflight's refused prune or undecodable compressed history, a Claude
   rebuild's pricing / stamp / free-space / reclaim deferral, and the Codex
   conversation sync's cache-side fences.
1. **Rebuild or replay work.** The sync's own read-only classifier
   (`_cctally_cache.classify_*_rebuild`) reports a reason: the call's
   ``rebuild`` argument, a marker the sync consumes, or ``legacy_import``
   (the full opener's derivation).
2. **Work estimate.** Otherwise the pass is bulk when `estimate_pass_work`
   reaches `BULK_PASS_MIN_BYTES`, or when a compressed container's work is
   unknown.

The estimator reads the pass's cursors in ONE query and enumerates through the
pass's own discovery (`_discover_codex_files_with_roots` / the qualified
targets for Codex, `_iter_claude_jsonl_files` / the path set for Claude). It
stats each file once and never opens or decodes one.

- A plain Codex source counts ``size - offset`` unless the Codex walks'
  replacement rule says a different file now holds the path, or the size
  shrank below the offset; then its whole size. That rule is
  `_lib_ingest_frontier.source_identity_replaced`: the inode decides, the
  device only corroborates (``st_dev`` is assigned at mount, so a remount
  changes it with no file changed), and a cursor without an inode is no
  evidence. The estimate predicts the walk's work, so it uses the walk's rule:
  counting a remounted or identity-less file whole would make every recurring
  pass bulk while its walk finds nothing to do and never rewrites the cursor.
- A Claude transcript follows the Claude conversation walk instead, which
  never decides by identity: nothing when the walk's unchanged test holds
  (`_cctally_cache.claude_source_unchanged`), its whole size when it shrank
  below the offset, else ``size - offset`` (its incarnation resolver
  continues a changed file whose content still extends the cursor, such as
  a copied or restored tree, from the offset).
- A ``.jsonl.zst`` container counts ``decoded - offset`` only when its cursor
  recorded a decoded size for this exact container (same container size and
  mtime, and no replacement under the same rule). Otherwise its work is
  unknown and the pass is bulk: one frame's declared size cannot bound a
  multi-frame stream. With no zstd decoder available the walks skip every
  compressed container (`decoder-unavailable`), so such containers count
  nothing. A container whose bytes failed to decode with a decoder present
  counts nothing while its exact fingerprint is in this process's memo
  (`remember_decode_errors`, fed from each Codex sync's
  ``decode_error_containers``, in-process or from a child's reply); any
  change to the container makes it unknown work again.
- A Codex cursor whose source discovery no longer finds (a full plan only)
  counts its committed offset when the canonical prune would retire it under
  its scope and refusal rules (`_partition_codex_prune_candidates` with the
  non-destructive witnessed refusal). A refused (protected or temporarily
  unavailable) path contributes nothing. Claude retires nothing.
- A file the Codex walks hold on every pass counts nothing, by the walks'
  own predicates: a discovered path whose retained identity the prune scope
  refuses (``protected_paths`` of a full walk), and a container whose
  verification rejected exactly its current fingerprint
  (`_codex_rejection_holds`). A successful pass never clears either, so
  funding a child for them would repeat on every pass. Holds that clear on
  their own (a pending verification, a requalification hold, a population
  file deferred to its publication unit) still count.
"""
from __future__ import annotations

import contextlib
import dataclasses
import os
import pathlib
import sqlite3
import sys
import threading
import time

import _lib_cpu_pacer
import _lib_ingest_frontier as _ingest_frontier

#: The work-estimate threshold (spec §3.2 test 2).
BULK_PASS_MIN_BYTES = 64 * 1024 * 1024

_CURSOR_TABLES = {
    "codex-accounting": "codex_session_files",
    "codex-conversations": "codex_conversation_source_files",
    "claude-conversations": "conversation_source_files",
}

_CLASSIFIERS = {
    "codex-accounting": "classify_codex_accounting_rebuild",
    "codex-conversations": "classify_codex_conversation_rebuild",
    "claude-conversations": "classify_claude_conversation_rebuild",
}

_REFUSALS = {
    "codex-accounting": "codex_accounting_sync_refusal",
    "codex-conversations": "codex_conversation_sync_refusal",
    "claude-conversations": "claude_conversation_sync_refusal",
}


@dataclasses.dataclass
class WorkEstimate:
    unread: int
    retired: int
    unknown_compressed: int
    total: int
    cost_s: float


def _cache():
    return sys.modules.get("_cctally_cache") or __import__("_cctally_cache")


# ── the decode-error memo (#1157 spec §3.2) ─────────────────────────────
#
# A compressed container whose stream fails to decode is skipped by both
# Codex walks on every pass and gets no cursor, so the estimate alone would
# read it as unknown work forever and fund a child on every pass. Each sync
# reports the exact `ContainerFingerprint` of every such skip
# (`CodexIngestStats.decode_error_containers`); this process keeps them in
# memory only. A decode error is a property of those bytes, so the same
# fingerprint fails again; any change to the container (size, mtime,
# device, inode, path) is a different fingerprint and unknown work again.

#: Bounded: the set is cleared when full (a cleared memo costs one more
#: skipping child per corrupt container, never a wrong pass).
DECODE_ERROR_MEMO_CAP = 4096

_DECODE_ERRORS: set = set()
_DECODE_ERRORS_LOCK = threading.Lock()


def remember_decode_errors(stats) -> None:
    """Memoize the decode-error fingerprints a Codex sync reported."""
    found = list(getattr(stats, "decode_error_containers", None) or ())
    if not found:
        return
    with _DECODE_ERRORS_LOCK:
        if len(_DECODE_ERRORS) + len(found) > DECODE_ERROR_MEMO_CAP:
            _DECODE_ERRORS.clear()
        _DECODE_ERRORS.update(found)


def known_decode_errors() -> frozenset:
    with _DECODE_ERRORS_LOCK:
        return frozenset(_DECODE_ERRORS)


def forget_decode_errors() -> None:
    """Clear the memo (tests)."""
    with _DECODE_ERRORS_LOCK:
        _DECODE_ERRORS.clear()


def _column_names(conn, table: str) -> "set[str]":
    try:
        return {row[1] for row in conn.execute(f"PRAGMA main.table_info({table})")}
    except sqlite3.Error:
        return set()


def _read_cursors(conn, table: str, only=None) -> dict:
    """``{path: row}`` for the pass's cursor table: every row in one query,
    or with ``only`` just those paths' rows by primary key (#1218: a targeted
    estimate reads its own scope, never every retained source). Columns a
    store at an older schema lacks read as NULL."""
    present = _column_names(conn, table)
    if not present:
        return {}
    wanted = ("size_bytes", "mtime_ns", "last_byte_offset", "device_id",
              "inode", "container_kind", "container_size_bytes",
              "decoded_size_bytes", "source_root_key", "container_state",
              "pending_container_fingerprint", "source_ctime_ns")
    select = ", ".join(c if c in present else f"NULL AS {c}" for c in wanted)
    query = f"SELECT path, {select} FROM main.{table}"
    if only is None:
        rows = conn.execute(query).fetchall()
    else:
        paths = sorted({str(path) for path in only})
        rows = []
        for start in range(0, len(paths), 400):
            chunk = paths[start:start + 400]
            rows.extend(conn.execute(
                query + " WHERE path IN (" + ",".join("?" for _ in chunk)
                + ")", chunk))
    return {str(row[0]): dict(zip(wanted, row[1:])) for row in rows}


def _replaced(row, device, inode) -> bool:
    """The walks' replacement verdict for this cursor row (module docstring)."""
    return _ingest_frontier.source_identity_replaced(
        row["device_id"], row["inode"], device, inode)


def _plain_unread(size: int, device: int, inode: int, row) -> int:
    if row is None:
        return size
    offset = int(row["last_byte_offset"] or 0)
    if size < offset or _replaced(row, device, inode):
        return size
    return size - offset


def _zstd_unread(fp, row) -> "int | None":
    """Trusted unread decoded bytes, or None when unknown."""
    if (row is None or row["container_kind"] != "zstd"
            or row["decoded_size_bytes"] is None
            or row["container_size_bytes"] is None):
        return None
    if (int(row["container_size_bytes"]) != int(fp.size)
            or int(row["mtime_ns"] or -1) != int(fp.mtime_ns)
            or _replaced(row, fp.device, fp.inode)):
        return None
    return max(0, int(row["decoded_size_bytes"])
               - int(row["last_byte_offset"] or 0))


#: #1218: files a full Codex estimate compares between two checkpoints.
_ESTIMATE_PACE_FILES = 64


@contextlib.contextmanager
def _paced_full_estimate(conn):
    """#1218: a full Codex estimate lists the whole tree right before the
    walk lists it again, and it holds no flock, so its checkpoints may pause.
    They do under a bound of their own, which also keeps the CPU reservation
    booked for that walk open. Inside a bound the caller holds they would
    spend the locked walk's allowance, and inside a transaction they would
    hold it open, so there the estimate never pauses."""
    if (_lib_cpu_pacer.PACER.in_bounded()
            or not _lib_cpu_pacer.outside_transaction(conn)):
        with _lib_cpu_pacer.held():
            yield
        return
    with _cache()._paced_discovery(conn), _lib_cpu_pacer.bounded(
            _lib_cpu_pacer.MAX_PAUSE_PER_CALL_SECONDS):
        yield


def _codex_estimate(conn, table: str, scope) -> "tuple[int, int, int]":
    cache = _cache()
    import _lib_codex_rollout_container as rc
    targeted = scope is not None
    if targeted:
        files = cache._qualify_codex_targets({str(p) for p in scope})
        cursors = _read_cursors(
            conn, table, only=[d.source_path for d in files])
    else:
        cursors = _read_cursors(conn, table)
        files = cache._discover_codex_files_with_roots()
    unread = unknown = 0
    # Without a decoder the walks skip every compressed container
    # (`decoder-unavailable`) and record no cursor for it: no work to predict.
    # Resolved per estimate, as the walks resolve it per pass, so a decoder
    # installed later makes the containers unknown work again.
    no_decoder = rc.decoder_capability() == "unavailable"
    failed = known_decode_errors()
    lazy: dict = {}

    def prune_scope():
        # The full walks' prune scope and roots, built once per estimate.
        if not lazy:
            lazy["scope"] = cache._codex_prune_scope(list(files))
            lazy["roots"] = cache._codex_provider_roots()
        return lazy["scope"]

    def refusal(path, root_key):
        return cache._codex_witnessed_refusal(
            prune_scope(), path, root_key, roots=lazy["roots"], conn=conn,
            table=table)

    def protected(path, row) -> bool:
        # A full walk skips a discovered path whose retained identity the
        # scope refuses (`protected_paths`; accounting also protects the
        # empty root key) and writes no cursor for it.
        if targeted or row is None:
            return False
        root_key = row["source_root_key"]
        if table == "codex_session_files" and root_key == "":
            return True
        return refusal(path, root_key) is not None

    seen: set[str] = set()
    for index, discovered in enumerate(files):
        if not targeted and index % _ESTIMATE_PACE_FILES == 0:
            _lib_cpu_pacer.auto_pace()
        key = str(discovered.source_path)
        seen.add(key)
        fp = discovered.container_fingerprint
        if not isinstance(fp, rc.ContainerFingerprint):
            selected = cache._select_codex_container(discovered.source_path)
            if selected is None:
                continue
            fp = selected.fingerprint
        row = cursors.get(key)
        if row is not None and cache._codex_rejection_holds(
                row["container_state"], row["pending_container_fingerprint"],
                fp):
            continue
        if fp.kind == rc.ZSTD:
            if no_decoder or fp in failed:
                continue
            work = _zstd_unread(fp, row)
        else:
            work = _plain_unread(int(fp.size), fp.device, fp.inode, row)
        if work == 0 or protected(key, row):
            continue
        if work is None:
            unknown += 1
        else:
            unread += work
    retired = 0
    if not targeted:
        orphans = [(path, row["source_root_key"])
                   for path, row in cursors.items() if path not in seen]
        if orphans:
            safe, _refused, _sr, _rr = cache._partition_codex_prune_candidates(
                prune_scope(), orphans, set(), refusal=refusal)
            retired = sum(int(cursors[path]["last_byte_offset"] or 0)
                          for path, _root in safe)
    return unread, retired, unknown


def _claude_estimate(conn, table: str, scope) -> int:
    cache = _cache()
    if scope is not None:
        paths = [pathlib.Path(p) for p in scope]
        cursors = _read_cursors(conn, table, only=paths)
    else:
        cursors = _read_cursors(conn, table)
        paths = cache._iter_claude_jsonl_files()
    unread = 0
    for path in paths:
        try:
            st = os.stat(path)
        except OSError:
            continue
        unread += _claude_unread(cache, st, cursors.get(str(path)))
    return unread


def _claude_unread(cache, st, row) -> int:
    """The Claude conversation walk's work for one transcript (module
    docstring): its own unchanged test, never the Codex identity rule."""
    size = int(st.st_size)
    if row is None:
        return size
    if cache.claude_source_unchanged(
            size, st.st_mtime_ns, st.st_ctime_ns, st.st_ino,
            row["size_bytes"], row["mtime_ns"], row["source_ctime_ns"],
            row["inode"]):
        return 0
    offset = int(row["last_byte_offset"] or 0)
    return size if size < offset else size - offset


def estimate_pass_work(conn, operation: str, scope) -> WorkEstimate:
    """The pass's corpus-scale work (spec §3.2 test 2); ``scope`` is None for
    a full plan or the targeted plan's path set."""
    table = _CURSOR_TABLES.get(operation)
    if table is None:
        raise ValueError(f"no work estimate for {operation!r}")
    started = time.perf_counter()
    if operation == "claude-conversations":
        unread, retired, unknown = _claude_estimate(conn, table, scope), 0, 0
    else:
        with (_paced_full_estimate(conn) if scope is None
              else contextlib.nullcontext()):
            unread, retired, unknown = _codex_estimate(conn, table, scope)
    return WorkEstimate(unread=unread, retired=retired,
                        unknown_compressed=unknown, total=unread + retired,
                        cost_s=time.perf_counter() - started)


def is_bulk_pass(conn, operation: str, scope, *,
                 rebuild: bool) -> "tuple[bool, str]":
    """``(bulk, reason)``: a classifier reason, ``estimate``,
    ``unknown_compressed``, or ``""`` when the pass stays in-process
    (including every pass whose sync would defer or refuse).

    Armed forced-retention debt is not a reason (#1157 spec §3.8 rule 6,
    corrected): a visit deletes only what the 4 MiB/min allowance funds, so
    a child for a debt whose expired rows outlast one visit would launch
    empty on every tick; the dashboard's ordinary budgeted visit services
    it. An armed slice fence alone is cleared by an in-process whole-tree
    pass, so it is not one either."""
    cache = _cache()
    refusal = getattr(cache, _REFUSALS[operation])(
        conn, rebuild=rebuild, targeted=scope is not None,
        known_decode_errors=known_decode_errors())
    if refusal is not None:
        return False, ""
    reason = getattr(cache, _CLASSIFIERS[operation])(conn, rebuild=rebuild)
    if reason is not None:
        return True, reason
    estimate = estimate_pass_work(conn, operation, scope)
    if estimate.unknown_compressed:
        return True, "unknown_compressed"
    if estimate.total >= BULK_PASS_MIN_BYTES:
        return True, "estimate"
    return False, ""
