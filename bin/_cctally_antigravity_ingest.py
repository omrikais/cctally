"""Antigravity accounting ingest: discovery, lineage, ledger and witness.

#1144 S1, spec §6.0, §6.2, §6.5, §6.6.4 and §6.7 (the accounting phases).
This module owns:

* discovery and selection (``discover_antigravity_stores``,
  ``selection_digest``, ``resolve_selection``);
* the data-directory overlap refusal predicate (``antigravity_overlap``),
  evaluated by ``bin/cctally`` ``main`` before any write;
* the sync (``sync_antigravity_cache``): plan, inventory, the read-safe
  snapshot child (``_lib_antigravity_snapshot``), lineage binding, install
  batches and finish, each write transaction under the documented lock order;
* the attempt ledger's order-independent reduction (``reduce_attempt``);
* reads (``get_antigravity_entries``) and the §6.0 admission rule
  (``selection_receipt``, ``admission``);
* the ledger witness (``witness_state`` and the writer protocol);
* what the dashboard needs of the store (#1146 S3): whether it is settled
  (``settled_read``), the inventory fingerprint its worker compares, and the
  collection of derived history (``collect_derived_history``).

The parent never opens a producer file: inventory uses ``lstat`` and
``scandir`` only, and every byte of a producer store is read by the child.

Where state lives (for the readers, I4 and I5):

* the receipt is the newest ``antigravity_walks`` row with ``state =
  'complete'`` for the selection digest under the live cache incarnation; it
  records ``population_seq_at_finish`` and ``feed_head_at_finish``;
* each inventoried root's outcome is ``antigravity_roots.last_outcome``
  (``ok``, ``absent`` or ``store_unreadable``) with ``store_count``;
* each source's last probe outcome is ``antigravity_sources.
  last_probe_outcome`` (``admitted``, ``unchanged`` or a §6.4 store outcome),
  and its presence is ``antigravity_sources.present``;
* every root, source, profile and conversation row carries ``pop``, the
  ``antigravity_population_seq`` revision of its last change.

``admission(conn, selection, cut_head=None)`` applies the §6.0 rule in the
caller's snapshot: a receipt exists, no selected row has a ``pop`` above the
receipt's ``population_seq_at_finish``, and (for a projected read) the cut is
at or beyond ``feed_head_at_finish``.

Lock events (F15, the §11.3 driver). ``record_lock_event(phase, event,
t_ns)`` is a no-op unless enabled, either in process (``LOCK_EVENT_HOOK``, a
callable taking the same three arguments) or through the environment variable
``CCTALLY_ANTIGRAVITY_LOCK_EVENTS`` naming an output file. The file receives
one JSON line per event, appended::

    {"phase": "plan"|"bind"|"install"|"finish"|..., "event": "acquire"|
     "acquired"|"contended"|"release", "t_ns": <time.monotonic_ns()>,
     "pid": <os.getpid()>}

``acquire`` is stamped before the flock attempt, ``acquired`` once every lock
is held, ``release`` once every lock is released. The in-process hook is
called at each event (so a test may probe the held locks); file lines of one
transaction are buffered while its locks are held and written after the
release, so the file costs the critical path nothing beyond a timestamp.
"""
from __future__ import annotations

import base64
import contextlib
import dataclasses
import datetime as dt
import errno
import fcntl
import hashlib
import json
import os
import pathlib
import sqlite3
import stat
import subprocess
import time
import uuid
from typing import Callable, Mapping, Sequence

import _lib_antigravity_snapshot as snap
import _lib_antigravity_wire as wire
from _lib_antigravity_paths import (
    ENV_DATA_DIR,
    ROLE_OVERRIDE,
    ROOT_ROLES,
    root_profile as _root_profile,
)
from _lib_cache_writer_lock import (
    acquire_ordered_flocks,
    release_cache_writer_flocks,
)
from _lib_source_identity import (
    canonical_identity_from_root_key,
    source_root_key,
)


# ── constants ─────────────────────────────────────────────────────────────

PROVIDER = "antigravity"
# The default store roots under ``$HOME/.gemini`` and their roles (§6.2),
# ``ROLE_OVERRIDE``, ``ENV_DATA_DIR`` and ``_root_profile`` live in
# ``_lib_antigravity_paths`` (#1145 S2), shared with S2's protected-root guard.
ENV_LOCK_EVENTS = "CCTALLY_ANTIGRAVITY_LOCK_EVENTS"

OUTCOME_OK = "ok"
OUTCOME_ABSENT = "absent"
OUTCOME_UNREADABLE = wire.STORE_UNREADABLE

DEFAULT_BUDGET_S = 60.0
#: The install batch target (§6.7); every batch installs at least one unit.
BATCH_TARGET_S = 0.050
#: One deadline over the whole ordered lock set of one transaction.
LOCK_TIMEOUT_S = 15.0
#: §6.7: the analytics and ``cctally antigravity`` reads sync "inline as
#: Codex does", and Codex's routine auto-sync makes one non-blocking attempt
#: at the cache flock. A read-path sync therefore waits for the lock set at
#: most this long in total, summed over all of its write transactions; once
#: spent, the sync ends ``contended`` exactly as a ``LOCK_TIMEOUT_S`` expiry
#: does and the read proceeds on retained state, which the §6.10 coverage
#: rules disclose. The explicit ``cache-sync`` keeps ``LOCK_TIMEOUT_S`` per
#: transaction.
READ_PATH_LOCK_WAIT_S = 1.0

WITNESS_LOG_NAME = "antigravity-ledger-witness.log"
WITNESS_COMPACT_BYTES = 4 * 1024 * 1024

META_WALK_SEQ = "antigravity_walk_seq"
META_POPULATION_SEQ = "antigravity_population_seq"
META_LEDGER_EPOCH = "antigravity_ledger_epoch"
META_WITNESS_SEQ = "antigravity_witness_seq"
META_RETENTION_CURSOR = "antigravity_retention_cursor"
_INCARNATION_KEY = "cache_incarnation_id"

#: One collection transaction's candidate rows, and a pass's wall clock
#: (#1146 S3 §6.3); a transaction keeps ``BATCH_TARGET_S``.
COLLECT_ROWS = 512
COLLECT_BUDGET_S = 0.250
COLLECT_BUSY_TIMEOUT_MS = 100
#: The wall clock of one ``prune_feed_if_due``.
PRUNE_BUDGET_S = 0.250

#: Outcomes that leave a unit's walk incomplete (§6.7 walk completeness).
TRANSIENT_OUTCOMES = frozenset((
    wire.STORE_NOT_REACHED, wire.STORE_UNSTABLE_COPY,
    wire.STORE_ENDPOINT_UNAVAILABLE, wire.STORE_CHANGED_DURING_SYNC,
    wire.STORE_UNREADABLE,
))
#: Permanent typed outcomes: a unit ending here does not block completeness.
PERMANENT_OUTCOMES = frozenset((
    wire.STORE_UNSUPPORTED_REVISION, wire.STORE_UNSUPPORTED_SCHEMA,
    wire.STORE_UNSUPPORTED_LEGACY_PB, wire.STORE_MALFORMED,
))

_LANE_COLUMNS = ("input_tokens, output_tokens, cache_write_tokens,"
                 " cache_read_tokens, thinking_tokens, visible_output_tokens")
_PROVENANCE_PRIORITY = {p: i for i, p in enumerate(wire.TIMESTAMP_PROVENANCES)}

#: The test seam for the snapshot child's argv (``None`` in production, where
#: ``_lib_antigravity_snapshot.child_argv()`` runs it under ``-I``). The pytest
#: write detector refuses a ``-I`` child, so tests set ``-P`` here.
_CHILD_ARGV_OVERRIDE: "list[str] | None" = None
#: Test seam: called as ``_PHASE_HOOK(phase)`` before each phase's write
#: transaction (``plan``, ``bind``, ``install``, ``finish``), outside any lock.
_PHASE_HOOK = None
#: In-process lock-event sink; see the module docstring.
LOCK_EVENT_HOOK = None

#: The lock sets this process has taken, for diagnostics. Changed only while
#: one is held, so no two threads change it at once.
_LOCK_SETS_TAKEN = 0


def lock_sets_taken() -> int:
    """How often this process entered an Antigravity write section."""
    return _LOCK_SETS_TAKEN

#: The test suite's real-profile guard (``tests/conftest.py``): when set, a
#: discovery reaching this directory (or inside it) raises before any root is
#: read. Unset in production.
ENV_FORBIDDEN_ROOT = "CCTALLY_TEST_FORBID_ANTIGRAVITY_ROOT"


class AntigravityUnavailable(RuntimeError):
    """Migration 059 is not admitted on this cache (§6.6.2): Antigravity is
    ``unavailable``, exit 3 with the §3 Q5 message where a command reports."""


class AntigravityOverlap(RuntimeError):
    """The cctally data directory lies inside an Antigravity store root."""


class AntigravityLockContended(RuntimeError):
    """The ordered lock set of one write transaction was not acquired."""


class _Stopped(AntigravityLockContended):
    """The caller's ``should_stop`` came true before a write transaction: the
    walk ends exactly as a contended one, so it settles nothing."""


class _WitnessPrepareFailed(RuntimeError):
    pass


# ── lock events and the write transaction ─────────────────────────────────

def record_lock_event(phase: str, event: str, t_ns: int) -> None:
    """Record one lock event for F15 and the §11.3 driver (no-op unless the
    in-process hook or ``CCTALLY_ANTIGRAVITY_LOCK_EVENTS`` enables it)."""
    hook = LOCK_EVENT_HOOK
    if hook is not None:
        hook(phase, event, t_ns)
    _write_lock_events([(phase, event, t_ns)])


def _write_lock_events(events) -> None:
    target = os.environ.get(ENV_LOCK_EVENTS)
    if not target or not events:
        return
    pid = os.getpid()
    text = "".join(json.dumps({"phase": phase, "event": event, "t_ns": int(t_ns),
                               "pid": pid}, separators=(",", ":")) + "\n"
                   for phase, event, t_ns in events)
    try:
        with open(target, "a", encoding="utf-8") as handle:
            handle.write(text)
    except OSError:
        pass


class _LockEvents:
    """One transaction's events: the in-process hook is told at once (it may
    observe the held locks); file lines are buffered and written after the
    release, off the lock-holding critical path."""

    def __init__(self, phase: str):
        self.phase = phase
        self.hook = LOCK_EVENT_HOOK
        self.to_file = bool(os.environ.get(ENV_LOCK_EVENTS))
        self.buffer: list = []

    def __call__(self, event: str) -> None:
        if self.hook is None and not self.to_file:
            return
        t_ns = time.monotonic_ns()
        if self.hook is not None:
            self.hook(self.phase, event, t_ns)
        if self.to_file:
            self.buffer.append((self.phase, event, t_ns))

    def flush(self) -> None:
        if self.buffer:
            _write_lock_events(self.buffer)
            self.buffer = []


def antigravity_lock_set() -> "list[tuple[pathlib.Path, int]]":
    """The §6.7 order: maintenance (shared) → ``cache.db.lock`` (exclusive)
    → ``cache.db.antigravity.lock`` (exclusive). The Codex slot is skipped."""
    import _cctally_core
    return [
        (pathlib.Path(_cctally_core.CACHE_LOCK_MAINTENANCE_PATH), fcntl.LOCK_SH),
        (pathlib.Path(_cctally_core.CACHE_LOCK_PATH), fcntl.LOCK_EX),
        (pathlib.Path(_cctally_core.CACHE_LOCK_ANTIGRAVITY_PATH), fcntl.LOCK_EX),
    ]


class LockWaitBudget:
    """A cumulative lock-wait allowance shared by every write transaction of
    one sync (``READ_PATH_LOCK_WAIT_S``): each acquisition may wait only
    what is left, and what it waited is spent."""

    def __init__(self, seconds: float):
        self.remaining = max(float(seconds), 0.0)

    def spend(self, seconds: float) -> None:
        self.remaining = max(self.remaining - max(seconds, 0.0), 0.0)


class WriteTxn:
    """One Antigravity write transaction (see ``antigravity_write_transaction``).

    ``pop()`` allocates this transaction's population revision once, on the
    first change that needs it. ``pre_commit`` callables run before COMMIT
    (a raise rolls the transaction back); ``post_commit`` ones after it,
    still under the locks."""

    def __init__(self, conn, phase: str):
        self.conn = conn
        self.phase = phase
        self.pre_commit: list = []
        self.post_commit: list = []
        self._pop: "int | None" = None

    def pop(self) -> int:
        if self._pop is None:
            current = _meta_int(self.conn, META_POPULATION_SEQ)
            self._pop = current + 1
            _set_meta(self.conn, META_POPULATION_SEQ, str(self._pop))
        return self._pop


@contextlib.contextmanager
def antigravity_locks(phase: str, *, timeout: "float | None" = None,
                      budget: "LockWaitBudget | None" = None):
    """Hold the §6.7 lock set (maintenance shared → ``cache.db.lock`` →
    ``cache.db.antigravity.lock``) for the block, taken under one deadline
    and released in reverse order. Raises ``AntigravityLockContended``
    without running the block when it is not acquired in time. Every
    acquisition and release is recorded through ``record_lock_event``. The
    block opens its own SQLite transactions (the projector's owner step and
    drain, #1144 S1 §6.12).

    The set yields to a fresh #1055 Claude waiter (a hook-tick Claude leg
    waiting for ``cache.db.lock``): while one is fresh no lock is taken, and
    a waiter that registers while the set is being taken makes the set
    release at once (an ``acquired``/``release`` pair) and wait again. The
    backoff is the #1055 short poll and counts toward ``timeout``; a waiter
    still fresh at the deadline ends the transaction contended.

    ``timeout`` defaults to ``LOCK_TIMEOUT_S``; a ``budget`` caps it at what
    the budget has left and is charged the time waited, acquired or not."""
    import _cctally_core
    import _lib_codex_drain_admission as adm
    app_dir = _cctally_core.APP_DIR
    if timeout is None:
        timeout = LOCK_TIMEOUT_S
    if budget is not None:
        timeout = min(timeout, budget.remaining)
    started = time.monotonic()
    deadline = started + max(timeout, 0.0)
    record = _LockEvents(phase)
    record("acquire")
    while True:
        while adm.claude_waiter_fresh(app_dir):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            adm._sleep(min(adm.SHORT_POLL_SECONDS, remaining))
        remaining = deadline - time.monotonic()
        held = None
        if remaining > 0 or not adm.claude_waiter_fresh(app_dir):
            held = acquire_ordered_flocks(antigravity_lock_set(),
                                          timeout=max(remaining, 0.0))
        if held is None:
            if budget is not None:
                budget.spend(time.monotonic() - started)
            record("contended")
            record.flush()
            raise AntigravityLockContended(phase)
        record("acquired")
        if not adm.claude_waiter_fresh(app_dir):
            break
        release_cache_writer_flocks(held)
        record("release")
    if budget is not None:
        budget.spend(time.monotonic() - started)
    global _LOCK_SETS_TAKEN
    _LOCK_SETS_TAKEN += 1
    try:
        yield
    finally:
        release_cache_writer_flocks(held)
        record("release")
        record.flush()


@contextlib.contextmanager
def antigravity_write_transaction(conn, phase: str, *,
                                  timeout: "float | None" = None,
                                  budget: "LockWaitBudget | None" = None):
    """Take the §6.7 lock order under one deadline, then ``BEGIN IMMEDIATE``.

    Commits when the body returns (after its ``pre_commit`` callables), runs
    ``post_commit`` and ``_lib_wal_checkpoint.after_commit``, then releases
    the locks in reverse order. Raises ``AntigravityLockContended`` without
    writing when the lock set is not acquired in time. Every acquisition and
    release is recorded through ``record_lock_event``. ``timeout`` and
    ``budget`` are ``antigravity_locks``'s."""
    import _lib_wal_checkpoint
    with antigravity_locks(phase, timeout=timeout, budget=budget):
        txn = WriteTxn(conn, phase)
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield txn
            for callback in txn.pre_commit:
                callback()
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        for callback in txn.post_commit:
            callback()
        _lib_wal_checkpoint.after_commit(conn)


def _phase(phase: str) -> None:
    if _PHASE_HOOK is not None:
        _PHASE_HOOK(phase)


# ── cache_meta helpers ────────────────────────────────────────────────────

def _meta(conn, key: str) -> "str | None":
    row = conn.execute("SELECT value FROM cache_meta WHERE key = ?",
                       (key,)).fetchone()
    return None if row is None else row[0]


def _meta_int(conn, key: str) -> int:
    value = _meta(conn, key)
    try:
        return int(value) if value is not None else 0
    except ValueError:
        return 0


def _set_meta(conn, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO cache_meta (key, value) VALUES (?, ?)"
        " ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, value))


def _utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _incarnation(conn) -> str:
    return _meta(conn, _INCARNATION_KEY) or ""


# ── discovery and selection (§6.2) ────────────────────────────────────────

@dataclasses.dataclass(frozen=True)
class DiscoveredRoot:
    """One store root, walked once whatever lexical names reach it."""

    root_path: str                      # realpath of the store root
    lexical_paths: "tuple[str, ...]"    # every absolute lexical name, sorted
    role: str                           # app | cli | ide | backup | override
    profile_paths: "tuple[str, ...]"    # canonical profiles reaching it, sorted
    exists: bool                        # a directory at discovery
    unreadable_entry: bool              # an override entry missing or not a dir
    named: bool = False                 # reached through an override entry


@dataclasses.dataclass(frozen=True)
class Discovery:
    """The roots and profiles an invocation names. Building it opens no
    producer file (``realpath`` and ``stat`` only)."""

    mode: str                           # "default" | "override"
    roots: "tuple[DiscoveredRoot, ...]"
    profile_paths: "tuple[str, ...]"    # selected canonical profiles, sorted
    present_profiles: "tuple[str, ...]" # those whose directory exists


def _is_dir(path: str) -> bool:
    try:
        return stat.S_ISDIR(os.stat(path).st_mode)
    except OSError:
        return False


def discover_antigravity_stores(*, env: Mapping[str, str],
                                home: "pathlib.Path | str") -> Discovery:
    """Discover the selected roots and profiles (§6.2).

    With ``ANTIGRAVITY_DATA_DIR`` set (comma-separated, blank entries
    ignored) its entries replace the default walk of ``$HOME/.gemini``'s four
    roots. An entry named ``conversations`` names its parent; a root whose
    lexical parent is ``.gemini`` and whose basename is a role name belongs
    to that ``.gemini`` profile, any other root is its own ``override``
    profile. A missing or non-directory entry is kept as one unreadable
    root, never replaced by the defaults."""
    raw = env.get(ENV_DATA_DIR)
    entries: "list[tuple[str, str, str, bool]]" = []  # lexical, profile, role, override
    if raw is not None and raw.strip():
        mode = "override"
        for part in raw.split(","):
            part = part.strip()
            if not part:
                continue
            lexical = os.path.abspath(os.path.expanduser(part))
            if os.path.basename(lexical) == "conversations":
                lexical = os.path.dirname(lexical)
            profile, role = _root_profile(lexical)
            entries.append((lexical, profile, role, True))
    else:
        mode = "default"
        profile = os.path.abspath(os.path.join(os.fspath(home), ".gemini"))
        for name, role in ROOT_ROLES:
            entries.append((os.path.join(profile, name), profile, role, False))
    merged: "dict[str, dict]" = {}
    profiles: "set[str]" = set()
    for lexical, profile, role, override in entries:
        root_path = os.path.realpath(lexical)
        canonical_profile = os.path.realpath(profile)
        profiles.add(canonical_profile)
        exists = _is_dir(root_path)
        item = merged.setdefault(root_path, {
            "lexical": set(), "role": role, "profiles": set(), "exists": exists,
            "unreadable": False, "named": False})
        item["lexical"].add(lexical)
        item["profiles"].add(canonical_profile)
        if override:
            item["named"] = True
            if not exists:
                item["unreadable"] = True
    roots = tuple(
        DiscoveredRoot(root_path=path, lexical_paths=tuple(sorted(item["lexical"])),
                       role=item["role"], profile_paths=tuple(sorted(item["profiles"])),
                       exists=item["exists"], unreadable_entry=item["unreadable"],
                       named=item["named"])
        for path, item in sorted(merged.items()))
    profile_paths = tuple(sorted(profiles))
    discovery = Discovery(
        mode=mode, roots=roots, profile_paths=profile_paths,
        present_profiles=tuple(p for p in profile_paths if _is_dir(p)))
    forbidden = os.environ.get(ENV_FORBIDDEN_ROOT)
    if forbidden:
        base = forbidden.rstrip(os.sep)
        for path in [r.root_path for r in roots] + list(profile_paths):
            if path == base or path.startswith(base + os.sep):
                raise RuntimeError(
                    f"test isolation: Antigravity discovery reached {path}")
    return discovery


def default_discovery() -> Discovery:
    return discover_antigravity_stores(env=os.environ, home=pathlib.Path.home())


def selection_digest(discovery: Discovery) -> str:
    """The digest of the selected profile paths, sorted (§6.2): computed at
    plan time and needing no lineage."""
    text = "\0".join(("antigravity-selection-v1",) + discovery.profile_paths)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def antigravity_overlap(app_dir, discovery: Discovery) -> bool:
    """True when the realpath of ``app_dir`` (which need not exist) equals or
    lies inside the realpath of any discovered root. Creates nothing."""
    return _overlaps_root(os.path.realpath(os.fspath(app_dir)), discovery)


def _overlaps_root(app: str, discovery: Discovery) -> bool:
    """Compare the resolved data directory with the discovered real paths."""
    for root in discovery.roots:
        base = root.root_path.rstrip(os.sep) or os.sep
        if app == base or app.startswith(base + os.sep):
            return True
    return False


def invocation_includes_antigravity(args) -> bool:
    """Whether a parsed invocation's selection includes Antigravity (§6.7):
    a direct or subgroup Antigravity command, an analytics or ``explain``
    command with ``--source antigravity`` (or ``all`` once that command's
    source set admits Antigravity), ``cache-sync`` with ``--source
    antigravity`` or the default ``all``, ``report`` with ``--source
    antigravity`` or ``all`` (#1145 S2), a mutating ``setup
    --antigravity``, every ``budget --vendor antigravity`` form, or a
    ``config set``/``unset`` of the Antigravity budget (#1145 S2 §6.1), and
    the dashboard, whose worker reads every provider and which writes its
    stores under ``--no-sync`` too (#1146 S3)."""
    import _cctally_parser
    command = getattr(args, "command", None)
    source = getattr(args, "source", None)
    # I5 registers the `cctally antigravity <leaf>` subgroup; its leaves are
    # Antigravity-only whatever their namespace carries.
    if command == "antigravity" or getattr(args, "antigravity_leaf", None):
        return True
    if command in ("project", "diff", "range-cost", "cache-report", "explain"):
        # I6 admits Antigravity into ANALYTICS_SOURCES with the analytics and
        # explain legs; until then `all` reads Claude and Codex only.
        if source == "antigravity":
            return True
        return source == "all" and "antigravity" in getattr(
            _cctally_parser, "ANALYTICS_SOURCES", ())
    if command == "dashboard":
        return True
    if command == "cache-sync":
        # I4 adds `--source antigravity`; the default `all` parses today.
        return source in ("antigravity", "all")
    if command == "report":
        # #1145 S2 §6.10: report's `all` admits Antigravity.
        return source == "antigravity" or (
            source == "all" and "antigravity" in getattr(
                _cctally_parser, "REPORT_SOURCES", ()))
    if command == "setup":
        # #1145 S2 §6.1: the mutating Antigravity setup modes (the
        # `--status` and `--dry-run` previews write nothing).
        return (bool(getattr(args, "antigravity", False))
                or bool(getattr(args, "antigravity_hooks", False))) and not (
            getattr(args, "status", False) or getattr(args, "dry_run", False))
    if command == "budget":
        return getattr(args, "vendor", None) == "antigravity"
    if command == "config":
        key = getattr(args, "key", None) or ""
        return getattr(args, "action", None) in ("set", "unset") and (
            key == "budget.antigravity" or key.startswith("budget.antigravity."))
    return False


OVERLAP_MESSAGE = ("Antigravity data is not read because the cctally data"
                   " directory is inside an Antigravity data directory.")


@dataclasses.dataclass(frozen=True)
class Selection:
    """A discovery resolved to lineages in one read snapshot (§6.0, §6.2)."""

    digest: str
    profile_paths: "tuple[str, ...]"
    root_paths: "tuple[str, ...]"
    profile_ids: "tuple[int, ...]"
    lineage_keys: "tuple[str, ...]"
    lineage_warnings: "tuple[dict, ...]" = ()


def resolve_selection(conn, discovery: Discovery) -> Selection:
    """Resolve the selection's lineages in ``conn``'s snapshot: the lineage of
    each selected profile path's active profile (or, with none active there,
    of the retired profiles at that path), plus the lineages of the owners of
    every root the selection reaches."""
    lineages: "set[str]" = set()
    profile_ids: "set[int]" = set()
    for path in discovery.profile_paths:
        rows = conn.execute(
            "SELECT profile_id, lineage_root_key, state FROM antigravity_profiles"
            " WHERE canonical_path = ?", (path,)).fetchall()
        active = [r for r in rows if r[2] == "active"]
        for profile_id, key, _state in (active or rows):
            profile_ids.add(int(profile_id))
            if key:
                lineages.add(key)
    root_paths = tuple(root.root_path for root in discovery.roots)
    for root_path in root_paths:
        row = conn.execute(
            "SELECT p.profile_id, p.lineage_root_key FROM antigravity_roots r"
            " JOIN antigravity_profiles p ON p.profile_id = r.profile_id"
            " WHERE r.root_path = ?", (root_path,)).fetchone()
        if row is not None:
            profile_ids.add(int(row[0]))
            if row[1]:
                lineages.add(row[1])
    warnings = _lineage_warnings(conn, sorted(lineages))
    return Selection(
        digest=selection_digest(discovery), profile_paths=discovery.profile_paths,
        root_paths=root_paths, profile_ids=tuple(sorted(profile_ids)),
        lineage_keys=tuple(sorted(lineages)), lineage_warnings=warnings)


def _lineage_warnings(conn, lineage_keys) -> "tuple[dict, ...]":
    involved: "set[str]" = set()
    for key in lineage_keys:
        for (evidence,) in conn.execute(
                "SELECT lineage_evidence FROM antigravity_profiles"
                " WHERE lineage_root_key = ?", (key,)):
            try:
                data = json.loads(evidence) if evidence else {}
            except ValueError:
                data = {}
            if data.get("ambiguous"):
                involved.update(data["ambiguous"])
    if not involved:
        return ()
    counts = {}
    for key in sorted(involved):
        counts[key] = conn.execute(
            "SELECT COUNT(*) FROM antigravity_attempts WHERE lineage_root_key = ?",
            (key,)).fetchone()[0]
    return ({"code": "lineage_ambiguous", "lineages": counts},)


# ── receipts and the admission rule (§6.0) ────────────────────────────────

@dataclasses.dataclass(frozen=True)
class Receipt:
    walk_seq: int
    population_seq_at_finish: int
    feed_head_at_finish: "int | None"
    finished_utc: "str | None"


@dataclasses.dataclass(frozen=True)
class Admission:
    certified: bool
    reason: "str | None"          # no_receipt | population_changed | cut_behind
    receipt: "Receipt | None"


def selection_receipt(conn, selection: Selection) -> "Receipt | None":
    """The newest ``complete`` walk for the selection digest under the live
    incarnation. A ``running`` row is never a receipt."""
    row = conn.execute(
        "SELECT walk_seq, population_seq_at_finish, feed_head_at_finish,"
        " finished_utc FROM antigravity_walks"
        " WHERE selection_digest = ? AND state = 'complete'"
        " AND cache_incarnation = ? ORDER BY walk_seq DESC LIMIT 1",
        (selection.digest, _incarnation(conn))).fetchone()
    if row is None:
        return None
    return Receipt(int(row[0]), int(row[1] or 0),
                   None if row[2] is None else int(row[2]), row[3])


def selection_max_pop(conn, selection: Selection) -> int:
    """The greatest ``pop`` of any root, source, profile or conversation in
    the selection."""
    best = 0
    lineages = list(selection.lineage_keys)
    roots = list(selection.root_paths)
    for chunk in _chunks(roots):
        marks = ",".join("?" * len(chunk))
        row = conn.execute(
            "SELECT MAX(pop) FROM antigravity_roots WHERE root_path IN (" + marks + ")",
            chunk).fetchone()
        best = max(best, int(row[0] or 0))
        row = conn.execute(
            "SELECT MAX(pop) FROM antigravity_sources WHERE root_path IN (" + marks + ")",
            chunk).fetchone()
        best = max(best, int(row[0] or 0))
    for chunk in _chunks(lineages):
        marks = ",".join("?" * len(chunk))
        row = conn.execute(
            "SELECT MAX(pop) FROM antigravity_profiles"
            " WHERE lineage_root_key IN (" + marks + ")", chunk).fetchone()
        best = max(best, int(row[0] or 0))
        row = conn.execute(
            "SELECT MAX(s.pop) FROM antigravity_sources s"
            " JOIN antigravity_profiles p ON p.profile_id = s.profile_id"
            " WHERE p.lineage_root_key IN (" + marks + ")", chunk).fetchone()
        best = max(best, int(row[0] or 0))
        row = conn.execute(
            "SELECT MAX(pop) FROM antigravity_conversations"
            " WHERE lineage_root_key IN (" + marks + ")", chunk).fetchone()
        best = max(best, int(row[0] or 0))
    return best


def admission(conn, selection: Selection, *,
              cut_head: "int | None" = None) -> Admission:
    """The §6.0 admission rule in ``conn``'s current snapshot. Callers run it
    inside the same read transaction as their rows (or the cut)."""
    receipt = selection_receipt(conn, selection)
    if receipt is None:
        return Admission(False, "no_receipt", None)
    if selection_max_pop(conn, selection) > receipt.population_seq_at_finish:
        return Admission(False, "population_changed", receipt)
    if cut_head is not None and (receipt.feed_head_at_finish is None
                                 or cut_head < receipt.feed_head_at_finish):
        return Admission(False, "cut_behind", receipt)
    return Admission(True, None, receipt)


def _chunks(values, size: int = 400):
    for start in range(0, len(values), size):
        yield values[start:start + size]


# ── settled stores (#1146 S3 §6.2) ────────────────────────────────────────

@dataclasses.dataclass(frozen=True)
class SettledRead:
    """Whether the selection's stored figures are the result of finished
    walks, decided in the reader's own transaction.

    ``state`` is ``settled``; ``absent`` (proven: every selected root is
    absent now, nothing was ever retained and no ledger loss is known);
    ``refill`` (the base tables are being refilled); ``unsettled`` (retained
    evidence no finish vouched for) or ``never_read`` (nothing retained)."""

    state: str
    roots: "tuple[tuple[str, int, int], ...]"   # (root, its walk, greatest source number)
    unfinished_other_roots: int
    complete: bool
    finished_utc: "str | None"

    @property
    def ok(self) -> bool:
        return self.state in ("settled", "absent")

    def at_or_after(self, walk_seq: "int | None") -> bool:
        """Whether this result includes everything walk ``walk_seq`` read.
        ``None`` asks only for a finished result."""
        if not self.ok:
            return False
        if walk_seq is None or self.state == "absent":
            return True
        return all(walk >= walk_seq for _root, walk, _source in self.roots)


@dataclasses.dataclass(frozen=True)
class _RootStanding:
    walk_seq: int                   # 0 without a row
    source_seq: int                 # greatest install or probe number under it
    walk_state: "str | None"
    reasons: "tuple[str, ...]"
    incarnation: "str | None"
    finished_utc: "str | None"

    @property
    def finished(self) -> bool:
        """The root's last walk vouches for everything under it."""
        return self.source_seq <= self.walk_seq and "abandoned" not in self.reasons


def _root_standings(conn, root_paths) -> "dict[str, _RootStanding]":
    walks: dict = {}
    sources: "dict[str, int]" = {}
    for chunk in _chunks(list(root_paths)):
        marks = ",".join("?" * len(chunk))
        for row in conn.execute(
                "SELECT r.root_path, r.last_walk_seq, w.state, w.incomplete_reason,"
                " w.cache_incarnation, w.finished_utc FROM antigravity_roots r"
                " LEFT JOIN antigravity_walks w ON w.walk_seq = r.last_walk_seq"
                " WHERE r.root_path IN (" + marks + ")", chunk):
            walks[row[0]] = tuple(row[1:])
        # The probe number counts too: a probe's outcome changes coverage
        # and stamps nothing else.
        for path, installed, probed in conn.execute(
                "SELECT root_path, MAX(last_walk_seq), MAX(last_probe_walk_seq)"
                " FROM antigravity_sources WHERE root_path IN (" + marks + ")"
                " GROUP BY root_path", chunk):
            sources[path] = max(int(installed or 0), int(probed or 0))
    standings = {}
    for path in root_paths:
        walk_seq, state, reason, incarnation, finished = walks.get(path, (None,) * 5)
        standings[path] = _RootStanding(
            int(walk_seq or 0), sources.get(path, 0), state,
            tuple((reason or "").split(",")), incarnation, finished)
    return standings


def _retains(conn, selection: Selection) -> bool:
    """Whether the selection has any stored call or source."""
    for table, column, values in (
            ("antigravity_sources", "root_path", selection.root_paths),
            ("antigravity_attempts", "lineage_root_key", selection.lineage_keys)):
        for chunk in _chunks(list(values)):
            if conn.execute("SELECT 1 FROM " + table + " WHERE " + column + " IN ("
                            + ",".join("?" * len(chunk)) + ") LIMIT 1", chunk).fetchone():
                return True
    return False


def _unfinished_other_roots(conn, selection: Selection) -> int:
    """The calls of the selection's lineages with evidence from a root
    outside it that no finish vouched for and whose directory still exists.
    No walk of this selection can finish such a root, so it only qualifies
    the result."""
    selected = set(selection.root_paths)
    others: "set[str]" = set()
    for chunk in _chunks(list(selection.lineage_keys)):
        others.update(row[0] for row in conn.execute(
            "SELECT DISTINCT s.root_path FROM antigravity_sources s"
            " JOIN antigravity_profiles p ON p.profile_id = s.profile_id"
            " WHERE p.lineage_root_key IN (" + ",".join("?" * len(chunk)) + ")", chunk)
            if row[0] is not None and row[0] not in selected)
    if not others:
        return 0
    unfinished = [path for path, standing in _root_standings(conn, sorted(others)).items()
                  if not standing.finished and _is_dir(path)]
    calls: "set[int]" = set()
    for root_path in unfinished:
        for chunk in _chunks(list(selection.lineage_keys)):
            calls.update(row[0] for row in conn.execute(
                "SELECT DISTINCT a.id FROM antigravity_sources s"
                " JOIN antigravity_observations o ON o.source_id = s.source_id"
                " JOIN antigravity_attempts a ON a.id = o.attempt_id"
                " WHERE s.root_path = ? AND a.lineage_root_key IN ("
                + ",".join("?" * len(chunk)) + ")", (root_path, *chunk)))
    return len(calls)


def _refilling(conn) -> bool:
    """Whether the provider's base tables are being refilled. The read
    models' own arming (``owner``) refills nothing."""
    import _cctally_db
    readiness = _cctally_db.accounting_provider_readiness(conn, PROVIDER)
    return (readiness is not None and readiness[0] == "rebuilding"
            and readiness[2] in _cctally_db.REBUILD_ORIGINS)


def settled_read(conn, selection: Selection, discovery: Discovery) -> SettledRead:
    """Decide the settled rule in ``conn``'s current snapshot, for the
    ``selection`` resolved from ``discovery`` in the same transaction.
    Writes nothing. The caller has checked that 059 is admitted."""
    import _cctally_core
    retained = _retains(conn, selection)
    if not retained and roots_absent_now(discovery) and witness_state(
            conn, _cctally_core.APP_DIR).state in ("none", "recovered"):
        return SettledRead("absent", (), 0, True, None)
    standings = _root_standings(conn, selection.root_paths)
    roots = tuple((path, s.walk_seq, s.source_seq) for path, s in standings.items())
    incarnation = _incarnation(conn)
    if _refilling(conn):
        state = "refill"
    elif standings and all(s.walk_state is not None and s.incarnation == incarnation
                           and s.finished for s in standings.values()):
        state = "settled"
    else:
        state = "unsettled" if retained else "never_read"
    if state != "settled":
        return SettledRead(state, roots, 0, False, None)
    finished = [s.finished_utc for s in standings.values() if s.finished_utc]
    return SettledRead(
        state, roots, _unfinished_other_roots(conn, selection),
        all(s.walk_state == "complete" for s in standings.values()),
        min(finished) if finished else None)


# ── the attempt reduction (§6.5) ──────────────────────────────────────────

@dataclasses.dataclass(frozen=True)
class ObservationRow:
    """One retained observation as the reduction sees it."""

    observation_id: "int | None"
    record_kind: str
    record_position: int
    usage_slot: str
    evidence: str
    code: str
    kind_rank: int
    live: bool                       # role of its newest image is not backup
    timestamp_utc: "str | None"
    timestamp_provenance: "str | None"
    model: "str | None"
    model_enum: "str | None"
    vector_state: "str | None"
    lanes: "tuple[int | None, ...]"  # in wire.LANES order
    source_path: str = ""            # final surrogate tie-break only

    def identity(self) -> tuple:
        return (self.record_kind, self.record_position, self.usage_slot,
                self.evidence)


@dataclasses.dataclass(frozen=True)
class AcceptedAttempt:
    timestamp_utc: "str | None"
    time_state: str                 # resolved | ambiguous | missing
    timestamp_provenance: "str | None"
    model: "str | None"
    model_enum: "str | None"
    lanes: "tuple[int | None, ...]"
    lane_presence: int
    lane_conflict: int
    vector_state: str
    origin: str
    conflict: int
    selected: ObservationRow


def _origin(row: ObservationRow) -> str:
    if row.record_kind == "step":
        return "step"
    return "retry" if row.usage_slot.startswith("retry:") else "generation"


def _unanimous(values) -> "tuple[object, bool]":
    """``(value, conflict)`` over the values present (non-None)."""
    present = {v for v in values if v is not None}
    if not present:
        return None, False
    if len(present) == 1:
        return next(iter(present)), False
    return None, True


def reduce_attempt(observations) -> AcceptedAttempt:
    """The accepted fields of one attempt: a pure function of its retained
    observations, whatever their arrival order (§6.5). Mirror observations
    never reach here."""
    obs = list(observations)
    if not obs:
        raise ValueError("an attempt needs at least one observation")
    lanes, presence, lane_conflict = [], 0, 0
    for index, lane in enumerate(wire.LANES):
        value, conflicted = _unanimous(o.lanes[index] for o in obs)
        lanes.append(value)
        if conflicted:
            lane_conflict |= wire.LANE_BITS[lane]
        elif value is not None:
            presence |= wire.LANE_BITS[lane]
    model, model_conflict = _unanimous(o.model for o in obs)
    model_enum, enum_conflict = _unanimous(o.model_enum for o in obs)
    vector = (wire.VECTOR_INCOMPATIBLE
              if any(o.vector_state == wire.VECTOR_INCOMPATIBLE for o in obs)
              else wire.VECTOR_SUPPORTED)
    top_rank = max((o.kind_rank, o.live) for o in obs)
    top = [o for o in obs if (o.kind_rank, o.live) == top_rank]
    times = {o.timestamp_utc for o in top}
    if len(times) == 1 and None not in times:
        timestamp = next(iter(times))
        time_state = "resolved"
        provenance = min((o.timestamp_provenance for o in top),
                         key=lambda p: _PROVENANCE_PRIORITY.get(p, 99))
    elif times == {None}:
        timestamp = None
        if any(o.timestamp_provenance == wire.PROV_AMBIGUOUS for o in top):
            time_state, provenance = "ambiguous", wire.PROV_AMBIGUOUS
        else:
            time_state, provenance = "missing", wire.PROV_MISSING
    else:
        timestamp, time_state, provenance = None, "ambiguous", wire.PROV_AMBIGUOUS
    selected = min(top, key=lambda o: (o.identity(), o.source_path))
    conflict = int(bool(lane_conflict) or model_conflict or enum_conflict)
    return AcceptedAttempt(
        timestamp_utc=timestamp, time_state=time_state,
        timestamp_provenance=provenance, model=model, model_enum=model_enum,
        lanes=tuple(lanes), lane_presence=presence, lane_conflict=lane_conflict,
        vector_state=vector, origin=_origin(selected), conflict=conflict,
        selected=selected)


# ── witness (§6.6.4) ──────────────────────────────────────────────────────

def attempt_digest(native_conversation_id: str, response_id: str) -> str:
    raw = ("antigravity\0" + native_conversation_id + "\0" + response_id).encode("utf-8")
    return base64.urlsafe_b64encode(hashlib.sha256(raw).digest()).decode("ascii")[:22]


def root_digest(root_path: str) -> str:
    raw = ("antigravity-root\0" + root_path).encode("utf-8")
    return base64.urlsafe_b64encode(hashlib.sha256(raw).digest()).decode("ascii")[:22]


def witness_path(app_dir) -> pathlib.Path:
    return pathlib.Path(os.fspath(app_dir)) / WITNESS_LOG_NAME


def _read_witness(path: pathlib.Path) -> "list[dict]":
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return []
    records = []
    for raw in data.split(b"\n"):
        if not raw.strip():
            continue
        try:
            obj = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            continue
        if isinstance(obj, dict) and isinstance(obj.get("t"), str):
            records.append(obj)
    return records


def _append_witness(path: pathlib.Path, record: dict) -> None:
    line = json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n"
    fd = os.open(os.fspath(path), os.O_WRONLY | os.O_APPEND | os.O_CREAT
                 | getattr(os, "O_CLOEXEC", 0), 0o600)
    try:
        os.write(fd, line.encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)


@dataclasses.dataclass
class _EpochLog:
    epoch: str
    order: int
    prepares: "dict[int, dict]" = dataclasses.field(default_factory=dict)
    commits: "dict[int, str]" = dataclasses.field(default_factory=dict)
    aborts: "set[int]" = dataclasses.field(default_factory=set)
    snapshot_ids: "dict[str, set]" = dataclasses.field(default_factory=dict)
    snapshot_seq: int = 0
    snapshot_written: "str | None" = None
    terminal: "dict | None" = None   # the loss or recovered record

    def max_seq(self) -> int:
        return max([self.snapshot_seq, *self.prepares, *self.commits, *self.aborts])


def _parse_epochs(records: "list[dict]") -> "dict[str, _EpochLog]":
    epochs: "dict[str, _EpochLog]" = {}

    def get(epoch) -> "_EpochLog | None":
        if not isinstance(epoch, str) or not epoch:
            return None
        if epoch not in epochs:
            epochs[epoch] = _EpochLog(epoch, len(epochs))
        return epochs[epoch]

    for record in records:
        kind = record["t"]
        if kind in ("loss", "recovered"):
            log = get(record.get("lostEpoch"))
            if log is not None and log.terminal is None:
                log.terminal = record
            continue
        log = get(record.get("epoch"))
        seq = record.get("seq")
        if log is None or not isinstance(seq, int):
            continue
        if kind == "prepare" and isinstance(record.get("ids"), dict):
            log.prepares[seq] = record["ids"]
        elif kind == "commit":
            log.commits[seq] = record.get("writtenUtc") or ""
        elif kind == "abort":
            log.aborts.add(seq)
        elif kind == "snapshot" and isinstance(record.get("ids"), dict):
            log.snapshot_ids = {k: set(v) for k, v in record["ids"].items()
                                if isinstance(v, list)}
            log.snapshot_seq = seq
            log.snapshot_written = record.get("writtenUtc")
    return epochs


def _committed_ids(log: _EpochLog, *, seq_limit: "int | None" = None
                   ) -> "tuple[dict[str, set], dict[str, set], str | None]":
    """``(committed ids by root, uncertain ids by root, last commit time)``.
    With ``seq_limit`` (the cache's own epoch) an unpaired prepare at or
    below it is committed and above it aborted; without it an unpaired
    prepare is uncertain."""
    committed = {k: set(v) for k, v in log.snapshot_ids.items()}
    uncertain: "dict[str, set]" = {}
    last = log.snapshot_written
    for seq, ids in sorted(log.prepares.items()):
        if seq <= log.snapshot_seq:
            continue
        if seq in log.commits:
            if seq_limit is not None and seq > seq_limit:
                continue
            target = committed
            last = log.commits[seq] or last
        elif seq in log.aborts:
            continue
        elif seq_limit is not None:
            if seq > seq_limit:
                continue
            target = committed
        else:
            target = uncertain
        for root, values in ids.items():
            if isinstance(values, list):
                target.setdefault(root, set()).update(values)
    return committed, uncertain, last


@dataclasses.dataclass(frozen=True)
class LedgerLoss:
    """The §6.6.4 loss state: ``none`` (no loss inferred), ``unknown``,
    ``lost`` (a demonstrated loss) or ``recovered``."""

    state: str
    lost_calls: int = 0
    before_date: "str | None" = None

    def as_json(self) -> dict:
        return {"state": self.state, "lostCalls": self.lost_calls,
                "beforeDate": self.before_date}


def _comparable_roots(conn) -> "set[str]":
    """Root digests a complete walk of this cache inventoried with a definite
    outcome (``ok`` or ``absent``)."""
    digests = set()
    for root_path, outcome, walk_seq in conn.execute(
            "SELECT r.root_path, r.last_outcome, r.last_walk_seq"
            " FROM antigravity_roots r JOIN antigravity_walks w"
            " ON w.walk_seq = r.last_walk_seq WHERE w.state = 'complete'"):
        if outcome in (OUTCOME_OK, OUTCOME_ABSENT):
            digests.add(root_digest(root_path))
    return digests


def _current_digests(conn) -> "set[str]":
    return {attempt_digest(native, response) for native, response in conn.execute(
        "SELECT native_conversation_id, response_id FROM antigravity_attempts")}


def _epoch_verdict(conn, log: _EpochLog, comparable, current) -> LedgerLoss:
    if log.terminal is not None:
        if log.terminal.get("t") == "loss":
            return LedgerLoss("lost", int(log.terminal.get("lostCalls") or 0),
                              log.terminal.get("beforeDate"))
        return LedgerLoss("recovered")
    committed, uncertain, last = _committed_ids(log)
    if not committed and not uncertain:
        return LedgerLoss("none")
    if not set(committed) | set(uncertain) <= comparable:
        return LedgerLoss("unknown")
    lost = sum(len(ids - current) for ids in committed.values())
    if lost:
        return LedgerLoss("lost", lost, last)
    if any(ids - current for ids in uncertain.values()):
        return LedgerLoss("unknown")
    return LedgerLoss("recovered")


def _loss_verdicts(conn, app_dir) -> "list[tuple[_EpochLog, LedgerLoss]]":
    epochs = _parse_epochs(_read_witness(witness_path(app_dir)))
    if not epochs:
        return []
    cache_epoch = _meta(conn, META_LEDGER_EPOCH)
    baselines = [log for log in epochs.values() if log.epoch != cache_epoch]
    if not baselines:
        return []
    comparable = _comparable_roots(conn)
    current = _current_digests(conn)
    return [(log, _epoch_verdict(conn, log, comparable, current))
            for log in sorted(baselines, key=lambda log: log.order)]


def witness_state(conn, app_dir) -> LedgerLoss:
    """The loss state from the witness log and the cache, read-only (§6.6.4).
    Writes neither the log nor the cache. ``none`` when there is no log or
    no earlier epoch with committed calls."""
    verdicts = [v for _log, v in _loss_verdicts(conn, app_dir) if v.state != "none"]
    if not verdicts:
        return LedgerLoss("none")
    if any(v.state == "unknown" for v in verdicts):
        return LedgerLoss("unknown")
    lost = [v for v in verdicts if v.state == "lost"]
    if lost:
        dates = [v.before_date for v in lost if v.before_date]
        return LedgerLoss("lost", sum(v.lost_calls for v in lost),
                          max(dates) if dates else None)
    return LedgerLoss("recovered")


def _witness_settle(conn, app_dir) -> None:
    """Writer-side witness upkeep, under the install locks: append the missing
    record of the cache epoch's unpaired prepare, and the ``loss`` or
    ``recovered`` record of each decided earlier epoch."""
    path = witness_path(app_dir)
    epochs = _parse_epochs(_read_witness(path))
    cache_epoch = _meta(conn, META_LEDGER_EPOCH)
    own = epochs.get(cache_epoch) if cache_epoch else None
    if own is not None:
        cache_seq = _meta_int(conn, META_WITNESS_SEQ)
        for seq in sorted(own.prepares):
            if seq in own.commits or seq in own.aborts or seq <= own.snapshot_seq:
                continue
            if cache_seq >= seq:
                _append_witness(path, {"t": "commit", "epoch": cache_epoch,
                                       "seq": seq, "writtenUtc": _utc_now()})
            else:
                _append_witness(path, {"t": "abort", "epoch": cache_epoch,
                                       "seq": seq})
    for log, verdict in _loss_verdicts(conn, app_dir):
        if log.terminal is not None:
            continue
        if verdict.state == "lost":
            _append_witness(path, {"t": "loss", "lostEpoch": log.epoch,
                                   "lostCalls": verdict.lost_calls,
                                   "beforeDate": verdict.before_date})
        elif verdict.state == "recovered":
            _append_witness(path, {"t": "recovered", "lostEpoch": log.epoch})


def _witness_settle_quietly(conn, app_dir) -> None:
    try:
        _witness_settle(conn, app_dir)
    except OSError:
        pass


def _witness_compact(conn, app_dir) -> None:
    """Rewrite the cache epoch's committed records as one ``snapshot`` when
    the log exceeds 4 MiB (temporary file, fsync, rename). Records of every
    other epoch are kept verbatim, in order."""
    path = witness_path(app_dir)
    try:
        if path.stat().st_size <= WITNESS_COMPACT_BYTES:
            return
    except FileNotFoundError:
        return
    cache_epoch = _meta(conn, META_LEDGER_EPOCH)
    if not cache_epoch:
        return
    records = _read_witness(path)
    epochs = _parse_epochs(records)
    own = epochs.get(cache_epoch)
    if own is None:
        return
    seq_limit = _meta_int(conn, META_WITNESS_SEQ)
    committed, _uncertain, last = _committed_ids(own, seq_limit=seq_limit)
    kept = [r for r in records
            if r.get("epoch") != cache_epoch and r.get("lostEpoch") != cache_epoch]
    kept.append({"t": "snapshot", "epoch": cache_epoch, "seq": seq_limit,
                 "ids": {k: sorted(v) for k, v in sorted(committed.items())},
                 "writtenUtc": last})
    temporary = path.with_name(path.name + f".{os.getpid()}.tmp")
    fd = os.open(os.fspath(temporary), os.O_WRONLY | os.O_CREAT | os.O_TRUNC
                 | getattr(os, "O_CLOEXEC", 0), 0o600)
    try:
        for record in kept:
            os.write(fd, (json.dumps(record, sort_keys=True, separators=(",", ":"))
                          + "\n").encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(temporary, path)


def _witness_next_seq(conn, app_dir, epoch: str) -> int:
    epochs = _parse_epochs(_read_witness(witness_path(app_dir)))
    log_max = epochs[epoch].max_seq() if epoch in epochs else 0
    return max(_meta_int(conn, META_WITNESS_SEQ), log_max) + 1


# ── inventory (§6.2) ──────────────────────────────────────────────────────

@dataclasses.dataclass(frozen=True)
class Unit:
    unit_id: str
    kind: str                       # conversation_db | planner_mirror | legacy_pb
    path: str                       # realpath of the store file
    root_path: str
    native_conversation_id: str


@dataclasses.dataclass
class RootInventory:
    root: DiscoveredRoot
    outcome: str
    units: "list[Unit]" = dataclasses.field(default_factory=list)
    exists: bool = False            # the root is a directory at inventory time


def _lstat_regular(path: str) -> bool:
    try:
        return stat.S_ISREG(os.lstat(path).st_mode)
    except OSError:
        return False


def _root_terminal_outcome(root: DiscoveredRoot) -> "tuple[str | None, bool]":
    """``(outcome, exists)`` of a root before any store is listed (§6.2):
    ``absent`` for a missing default root or an existing root with no
    ``conversations`` directory, ``store_unreadable`` for a missing named
    override entry or an unusable ``conversations`` entry, else ``None``
    (the root has a ``conversations`` directory to list). ``stat`` and
    ``lstat`` only; it opens no producer file."""
    if not _is_dir(root.root_path):
        # A named override entry that is missing is unreadable; a missing
        # default root is simply absent.
        return (OUTCOME_UNREADABLE if root.named else OUTCOME_ABSENT), False
    conversations = os.path.join(root.root_path, "conversations")
    try:
        st = os.lstat(conversations)
    except FileNotFoundError:
        return OUTCOME_ABSENT, True
    except OSError:
        return OUTCOME_UNREADABLE, True
    if not stat.S_ISDIR(st.st_mode):
        return OUTCOME_UNREADABLE, True
    return None, True


def roots_absent_now(discovery: Discovery) -> bool:
    """The live §6.2 check behind a receipt-less ``absent`` (§6.10): every
    selected root's inventory outcome would be ``absent`` right now. A
    discovery with no root, or any root that is unreadable or has a
    ``conversations`` directory, is not absent. Reaches no store and opens
    no producer file. (A forbidden root never gets here: building the
    discovery already raised.)"""
    if not discovery.roots:
        return False
    return all(_root_terminal_outcome(root)[0] == OUTCOME_ABSENT
               for root in discovery.roots)


def _inventory_root(root: DiscoveredRoot, counter) -> RootInventory:
    """Inventory one root now (its existence is re-read here, not taken from
    the discovery): ``lstat`` and ``scandir`` only."""
    outcome, exists = _root_terminal_outcome(root)
    if outcome is not None:
        return RootInventory(root, outcome, exists=exists)
    conversations = os.path.join(root.root_path, "conversations")
    units: "list[Unit]" = []
    try:
        with os.scandir(conversations) as listing:
            names = sorted(entry.name for entry in listing)
        for name in names:
            full = os.path.join(conversations, name)
            if name.endswith(".db") and _lstat_regular(full):
                units.append(Unit(next(counter), snap.KIND_DB, full,
                                  root.root_path, name[:-3]))
            elif name.endswith(".pb") and _lstat_regular(full):
                units.append(Unit(next(counter), "legacy_pb", full,
                                  root.root_path, name[:-3]))
        brain = os.path.join(root.root_path, "brain")
        try:
            with os.scandir(brain) as listing:
                ids = sorted(entry.name for entry in listing
                             if entry.is_dir(follow_symlinks=False))
        except FileNotFoundError:
            ids = []
        for native in ids:
            mirror = os.path.join(brain, native, ".system_generated", "logs",
                                  "transcript.jsonl")
            if _lstat_regular(mirror):
                units.append(Unit(next(counter), snap.KIND_MIRROR, mirror,
                                  root.root_path, native))
    except OSError:
        return RootInventory(root, OUTCOME_UNREADABLE, exists=True)
    return RootInventory(root, OUTCOME_OK, units, exists=True)


def _id_counter():
    index = 0
    while True:
        index += 1
        yield f"u{index}"


def _stat_part(path: str) -> "list | None":
    """What tells one version of a producer file from the next, from
    ``lstat`` alone; ``None`` for a file that is not there."""
    try:
        st = os.lstat(path)
    except OSError as exc:
        return None if exc.errno == errno.ENOENT else [exc.errno]
    return [stat.S_ISREG(st.st_mode), st.st_dev, st.st_ino, st.st_size,
            st.st_mtime_ns, st.st_ctime_ns]


def inventory_fingerprint(discovery: Discovery, *, incarnation: str) -> str:
    """One digest of everything that makes a walk of ``discovery`` read
    something else (#1146 S3 §6.2), over the inventory a sync takes. Opens
    no producer file and writes nothing. A shared-memory file contributes
    its presence and identity only: every reader touches its times, and a
    commit published through it alone is the header probe's to notice."""
    parts: list = ["antigravity-inventory-v1", incarnation, wire.DECODER_REVISION,
                   discovery.mode, discovery.profile_paths, discovery.present_profiles]
    counter = _id_counter()
    for root in discovery.roots:
        inventory = _inventory_root(root, counter)
        units = []
        for unit in inventory.units:
            files = [_stat_part(unit.path)]
            if unit.kind == snap.KIND_DB:
                shm = _stat_part(unit.path + "-shm")
                files += [_stat_part(unit.path + "-wal"), shm and shm[:3]]
            units.append([unit.kind, unit.path, files])
        parts.append([root.root_path, root.lexical_paths, root.role, root.named,
                      root.profile_paths, inventory.exists, inventory.outcome, units])
    text = json.dumps(parts, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# ── the sync ──────────────────────────────────────────────────────────────

@dataclasses.dataclass(frozen=True)
class AntigravitySyncResult:
    """One sync. ``state`` is ``complete``, ``incomplete`` or ``superseded``.
    ``stores_read`` counts stores copied and decoded this run, ``unchanged``
    the stores affirmed unchanged without a copy, ``new_calls`` the attempts
    newly counted. ``outcomes`` counts each unit's final outcome and
    ``root_outcomes`` each root's.

    #1146 S3: ``contended`` says a write transaction was not taken (a busy
    lock, or a caller that stopped the walk), so the store is not settled by
    this walk. ``mirror_pending`` says a mirror this walk skipped has no
    database left, so another walk has something to read.
    ``ambiguous_tails`` names the stores whose next commit may be published
    without any file changing, and ``tail_endpoints`` the endpoint this walk
    read in each (``_lib_antigravity_snapshot.endpoint_token``), which a
    later ``probe_endpoints`` is compared with."""

    walk_seq: int
    state: str
    stores_read: int = 0
    unchanged: int = 0
    new_calls: int = 0
    outcomes: "dict[str, int]" = dataclasses.field(default_factory=dict)
    receipt_written: bool = False
    incomplete_reason: "str | None" = None
    stores_discovered: int = 0
    root_outcomes: "dict[str, int]" = dataclasses.field(default_factory=dict)
    contended: bool = False
    mirror_pending: bool = False
    ambiguous_tails: "tuple[str, ...]" = ()
    tail_endpoints: "dict[str, str]" = dataclasses.field(default_factory=dict)


@dataclasses.dataclass
class _Walk:
    conn: object
    walk_seq: int
    incarnation: str
    rebuild_token: "str | None"
    discovery: Discovery
    app_dir: str
    inventories: "list[RootInventory]"
    owners: "dict[str, str]" = dataclasses.field(default_factory=dict)       # root -> profile path
    profile_ids: "dict[str, int]" = dataclasses.field(default_factory=dict)  # path -> id (active)
    lineage_of: "dict[str, str]" = dataclasses.field(default_factory=dict)   # path -> lineage key
    deferred_profiles: "set[str]" = dataclasses.field(default_factory=set)
    superseded: bool = False
    abandoned: bool = False
    contended: bool = False
    outcomes: "dict[str, str]" = dataclasses.field(default_factory=dict)     # unit -> final
    inventoried_paths: "set[str]" = dataclasses.field(default_factory=set)
    conversation_tie: "dict[tuple, tuple]" = dataclasses.field(default_factory=dict)
    new_calls: int = 0
    reasons: "list[str]" = dataclasses.field(default_factory=list)
    lock_budget: "LockWaitBudget | None" = None   # a read-path sync's wait
    should_stop: "Callable[[], bool] | None" = None
    db_natives: "set[str]" = dataclasses.field(default_factory=set)
    skipped_mirrors: "list[Unit]" = dataclasses.field(default_factory=list)
    mirror_pending: bool = False
    imaged: "set[int]" = dataclasses.field(default_factory=set)  # sources given an image

    def check_stop(self) -> None:
        if self.should_stop is not None and self.should_stop():
            raise _Stopped("stopped")


def _feed_head(conn) -> "int | None":
    try:
        row = conn.execute("SELECT head_seq FROM accounting_feed_state"
                           " WHERE provider = ?", (PROVIDER,)).fetchone()
    except Exception:  # noqa: BLE001 — a disarmed or legacy store
        return None
    return None if row is None else int(row[0])


def _rebuild_token(conn) -> "str | None":
    import _cctally_db
    readiness = _cctally_db.accounting_provider_readiness(conn, PROVIDER)
    if readiness is None or readiness[0] != "rebuilding":
        return None
    return readiness[1]


def sync_antigravity_cache(conn, *, rebuild: bool = False,
                           budget_s: float = DEFAULT_BUDGET_S,
                           discovery: "Discovery | None" = None,
                           lock_wait_s: "float | None" = None,
                           should_stop: "Callable[[], bool] | None" = None,
                           on_child: "Callable[[subprocess.Popen], None] | None" = None
                           ) -> AntigravitySyncResult:
    """Run one Antigravity accounting walk (§6.7): plan, inventory, snapshot
    child, bind, install batches and finish. ``rebuild`` re-snapshots every
    selected unit whatever its fingerprint and deletes nothing.
    ``lock_wait_s`` (a read path's ``READ_PATH_LOCK_WAIT_S``) bounds the
    walk's total lock wait over all its write transactions; ``None`` gives
    each transaction ``LOCK_TIMEOUT_S`` (the explicit ``cache-sync``).
    ``should_stop`` is asked before the child and before each write
    transaction, and ends the walk as a contended one; ``on_child`` gets the
    snapshot child as it starts, so a stopping caller can kill it. After its
    finish and its witness records the walk collects derived history
    (``collect_derived_history``), unless it was stopped or contended. Raises
    ``AntigravityUnavailable`` when 059 is not admitted and
    ``AntigravityOverlap`` when the data directory lies inside a root."""
    import _cctally_core
    import _cctally_db
    import _lib_wal_checkpoint
    _cctally_core.require_capability("WRITE", entry="sync_antigravity_cache")
    if not _cctally_db.accounting_admits_antigravity(conn):
        raise AntigravityUnavailable(
            "Antigravity accounting is unavailable until migration"
            " 059_antigravity_accounting is applied")
    discovery = discovery or default_discovery()
    # The configured directory may be a symlink. Use its existing target for
    # the whole walk, keeping the no-symlink checks below it intact.
    app_dir = os.path.realpath(_cctally_core.APP_DIR, strict=True)
    if _overlaps_root(app_dir, discovery):
        raise AntigravityOverlap(OVERLAP_MESSAGE)
    snap.sweep_scratch(app_dir)
    _lib_wal_checkpoint.arm(conn)

    lock_budget = None if lock_wait_s is None else LockWaitBudget(lock_wait_s)

    # 1. Plan: walk_seq before inventory.
    _phase("plan")
    try:
        if should_stop is not None and should_stop():
            raise _Stopped("plan")
        with antigravity_write_transaction(conn, "plan", budget=lock_budget) as txn:
            walk_seq = _meta_int(conn, META_WALK_SEQ) + 1
            _set_meta(conn, META_WALK_SEQ, str(walk_seq))
            incarnation = _incarnation(conn)
            token = _rebuild_token(conn)
            conn.execute(
                "INSERT INTO antigravity_walks (walk_seq, selection_digest,"
                " roots_digest, cache_incarnation, rebuild_token, state,"
                " started_utc) VALUES (?, ?, ?, ?, ?, 'running', ?)",
                (walk_seq, selection_digest(discovery), _roots_digest(discovery),
                 incarnation, token, _utc_now()))
    except AntigravityLockContended:
        return AntigravitySyncResult(walk_seq=0, state="incomplete",
                                     incomplete_reason="contended",
                                     contended=True)

    # 2. Inventory, outside any lock.
    counter = _id_counter()
    inventories = [_inventory_root(root, counter) for root in discovery.roots]
    walk = _Walk(conn, walk_seq, incarnation, token, discovery, app_dir, inventories,
                 lock_budget=lock_budget, should_stop=should_stop)
    for inventory in inventories:
        walk.owners[inventory.root.root_path] = _root_owner(conn, inventory.root)
    units = [u for inv in inventories for u in inv.units]
    for unit in units:
        walk.inventoried_paths.add(unit.path)

    # 3. Snapshot child.
    results: "dict[str, snap.UnitResult]" = {}
    try:
        walk.check_stop()
        results = _run_snapshot(walk, units, rebuild=rebuild, budget_s=budget_s,
                                on_child=on_child)
    except _Stopped:
        walk.contended = True

    # 4. Bind.
    _phase("bind")
    try:
        if not walk.contended:
            walk.check_stop()
            _bind_profiles(walk, results)
    except AntigravityLockContended:
        walk.contended = True

    # 5. Install batches.
    _phase("install")
    pending = [u for u in units]
    while pending and not walk.contended:
        try:
            walk.check_stop()
            pending = _install_batch(walk, pending, results)
        except AntigravityLockContended:
            walk.contended = True
    for unit in pending:
        walk.outcomes.setdefault(unit.unit_id, wire.STORE_NOT_REACHED)

    # 6. Finish.
    _phase("finish")
    receipt = False
    state = "incomplete"
    stopped = False
    try:
        walk.check_stop()
        state, receipt = _finish(walk)
    except AntigravityLockContended as exc:
        stopped = isinstance(exc, _Stopped)
        walk.contended = True
        walk.reasons.append("contended")
    if not stopped:
        _prune_feed(conn)
        if not walk.contended:
            collect_derived_history(conn, fresh=sorted(walk.imaged))
    _lib_wal_checkpoint.at_boundary(conn)
    counts: "dict[str, int]" = {}
    for outcome in walk.outcomes.values():
        counts[outcome] = counts.get(outcome, 0) + 1
    tails = {u.path: snap.endpoint_token(r.fingerprint["endpoint"])
             for u in units for r in (results.get(u.unit_id),)
             if r is not None and r.tail == snap.TAIL_AMBIGUOUS and r.fingerprint}
    root_counts: "dict[str, int]" = {}
    for inventory in inventories:
        root_counts[inventory.outcome] = root_counts.get(inventory.outcome, 0) + 1
    return AntigravitySyncResult(
        walk_seq=walk_seq, state=state,
        stores_read=counts.get(snap.OUTCOME_ADMITTED, 0),
        unchanged=counts.get(snap.OUTCOME_UNCHANGED, 0),
        new_calls=walk.new_calls, outcomes=counts, receipt_written=receipt,
        incomplete_reason=None if state == "complete" else ",".join(
            dict.fromkeys(walk.reasons)) or None,
        stores_discovered=len(units), root_outcomes=root_counts,
        contended=walk.contended, mirror_pending=walk.mirror_pending,
        ambiguous_tails=tuple(sorted(tails)), tail_endpoints=tails)


def _prune_feed(conn) -> None:
    import _cctally_cache
    try:
        _cctally_cache._prune_accounting_feed(conn, PROVIDER)
    except Exception:  # noqa: BLE001 — pruning never fails a sync
        pass


def _roots_digest(discovery: Discovery) -> str:
    text = "\0".join(("antigravity-roots-v1",)
                     + tuple(r.root_path for r in discovery.roots))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _root_owner(conn, root: DiscoveredRoot) -> str:
    """The owning profile path of a root: its recorded owner when the root has
    a row with one, else the smallest canonical profile reaching it now."""
    row = conn.execute(
        "SELECT p.canonical_path FROM antigravity_roots r JOIN antigravity_profiles p"
        " ON p.profile_id = r.profile_id WHERE r.root_path = ?",
        (root.root_path,)).fetchone()
    return row[0] if row is not None else root.profile_paths[0]


def _source_row(conn, path: str):
    return conn.execute(
        "SELECT source_id, profile_id, current_image_seq, current_fingerprint,"
        " present, last_walk_seq, last_probe_outcome, pop, kind"
        " FROM antigravity_sources WHERE canonical_path = ?", (path,)).fetchone()


def _run_snapshot(walk: _Walk, units, *, rebuild: bool, budget_s: float,
                  on_child=None):
    """Run the child over the DB and mirror units. Mirror units are skipped
    for a native conversation with a DB in this walk's inventory or a present
    DB source in the owner's lineage (§6.5). Returns the per-unit results
    (legacy ``.pb`` units are classified here)."""
    conn = walk.conn
    walk.db_natives = {u.native_conversation_id for u in units if u.kind == snap.KIND_DB}
    results: "dict[str, snap.UnitResult]" = {}
    request_units = []
    for unit in units:
        if unit.kind == "legacy_pb":
            results[unit.unit_id] = snap.UnitResult(
                unit.unit_id, unit.kind, wire.STORE_UNSUPPORTED_LEGACY_PB)
            continue
        row = _source_row(conn, unit.path)
        if unit.kind == snap.KIND_MIRROR:
            if _mirror_shadowed(walk, unit):
                walk.skipped_mirrors.append(unit)
                results[unit.unit_id] = snap.UnitResult(unit.unit_id, unit.kind, "skipped")
                continue
        entry = {"id": unit.unit_id, "kind": unit.kind, "path": unit.path}
        # A unit of a profile with no active row yet is always re-read: its
        # records are the binding's continuity evidence (§6.2).
        bound = _active_profile(conn, walk.owners.get(unit.root_path)) is not None
        if row is not None and row[2] is not None and row[3] and not rebuild and bound:
            try:
                previous = json.loads(row[3])
            except ValueError:
                previous = None
            if isinstance(previous, dict):
                entry["cursor" if unit.kind == snap.KIND_MIRROR
                      else "expected_fingerprint"] = previous
        request_units.append(entry)
    if request_units:
        scratch = snap.make_scratch(walk.app_dir)
        try:
            child = snap.run_child({"scratch": scratch, "units": request_units},
                                   timeout_s=budget_s, argv=_CHILD_ARGV_OVERRIDE,
                                   on_start=on_child)
        finally:
            snap.remove_scratch(scratch)
        results.update(child.units)
    return results


def _mirror_shadowed(walk: _Walk, unit: Unit) -> bool:
    """Whether a mirror counts for nothing because its conversation has a
    database: one this walk inventoried (undecodable or not), or a present
    one in the owner's lineage (§6.5)."""
    return unit.native_conversation_id in walk.db_natives or _lineage_has_db(
        walk.conn, walk.owners.get(unit.root_path), unit.native_conversation_id)


def _active_profile(conn, profile_path):
    if profile_path is None:
        return None
    return conn.execute(
        "SELECT profile_id, lineage_root_key FROM antigravity_profiles"
        " WHERE canonical_path = ? AND state = 'active'", (profile_path,)).fetchone()


def _lineage_has_db(conn, profile_path, native: str) -> bool:
    if profile_path is None:
        return False
    row = conn.execute(
        "SELECT 1 FROM antigravity_sources s JOIN antigravity_profiles p"
        " ON p.profile_id = s.profile_id JOIN antigravity_profiles o"
        " ON o.lineage_root_key = p.lineage_root_key AND o.canonical_path = ?"
        " WHERE s.kind = 'conversation_db' AND s.present = 1"
        " AND s.native_conversation_id = ? LIMIT 1",
        (profile_path, native)).fetchone()
    return row is not None


# ── bind (§6.2 lineage binding) ───────────────────────────────────────────

def _identity_set(records) -> "set[tuple]":
    return {(r.record_kind, r.record_position, r.usage_slot,
             wire.observation_evidence(r)) for r in records}


def _lanes_of(record) -> tuple:
    return tuple(getattr(record, lane) for lane in wire.LANES)


def _new_lineage_key(conn, origin_path: str) -> "tuple[str, int]":
    n = conn.execute("SELECT COUNT(*) FROM antigravity_lineages WHERE origin_path = ?",
                     (origin_path,)).fetchone()[0]
    return source_root_key(origin_path + "\0" + str(n)), int(n)


def _move_evidence(conn, stores, lineage_key: str) -> "str | None":
    """The provenance store path when ``stores`` (``[(path, native, records)]``
    of one new profile) carry verified move evidence for ``lineage_key``."""
    found = None
    for path, native, records in stores:
        identities = _identity_set(records)
        for source_id, image_seq in conn.execute(
                "SELECT s.source_id, s.current_image_seq FROM antigravity_sources s"
                " JOIN antigravity_profiles p ON p.profile_id = s.profile_id"
                " WHERE p.lineage_root_key = ? AND s.kind = 'conversation_db'"
                " AND s.native_conversation_id = ? AND s.current_image_seq IS NOT NULL",
                (lineage_key, native)).fetchall():
            members = conn.execute(
                "SELECT o.record_kind, o.record_position, o.usage_slot, o.evidence,"
                " o.code FROM antigravity_image_members m JOIN antigravity_observations o"
                " ON o.id = m.observation_id WHERE m.source_id = ? AND m.image_seq = ?",
                (source_id, image_seq)).fetchall()
            if not any(code in wire.ATTEMPT_CODES for *_x, code in members):
                continue
            if all(tuple(m[:4]) in identities for m in members):
                found = found or path
    if found is None:
        return None
    for _path, native, records in stores:
        for record in records:
            if record.code not in wire.ATTEMPT_CODES or not record.response_id:
                continue
            row = conn.execute(
                "SELECT " + _LANE_COLUMNS + ", lane_conflict FROM antigravity_attempts"
                " WHERE lineage_root_key = ? AND native_conversation_id = ?"
                " AND response_id = ?", (lineage_key, native, record.response_id)
            ).fetchone()
            if row is not None and (tuple(row[:6]) != _lanes_of(record) or row[6]):
                return None
    return found


def _bind_profiles(walk: _Walk, results) -> None:
    """Bind each new profile of this walk's inventory, in one transaction,
    from bindings and ``lstat`` results re-read under the install locks."""
    conn = walk.conn
    # A root's owner is permanent (§6.2): a recorded owner outside this
    # invocation's selection still owns it while its directory exists.
    candidates = sorted({walk.owners[inv.root.root_path] for inv in walk.inventories
                         if inv.exists and _is_dir(walk.owners[inv.root.root_path])})
    known = {}
    for path in candidates:
        row = conn.execute(
            "SELECT profile_id, lineage_root_key FROM antigravity_profiles"
            " WHERE canonical_path = ? AND state = 'active'", (path,)).fetchone()
        if row is not None:
            known[path] = row
    new = [p for p in candidates if p not in known]
    for path, (profile_id, key) in known.items():
        walk.profile_ids[path] = int(profile_id)
        walk.lineage_of[path] = key
    if not new:
        return
    with antigravity_write_transaction(conn, "bind", budget=walk.lock_budget) as txn:
        now = _utc_now()
        evidence: "dict[str, dict[str, str]]" = {}
        decided: "dict[str, str | None]" = {}
        for path in new:
            row = conn.execute(
                "SELECT profile_id, lineage_root_key FROM antigravity_profiles"
                " WHERE canonical_path = ? AND state = 'active'", (path,)).fetchone()
            if row is not None:     # another walk bound it meanwhile
                walk.profile_ids[path] = int(row[0])
                walk.lineage_of[path] = row[1]
                continue
            stores, complete = [], True
            for inventory in walk.inventories:
                if walk.owners[inventory.root.root_path] != path:
                    continue
                for unit in inventory.units:
                    if unit.kind != snap.KIND_DB:
                        continue
                    result = results.get(unit.unit_id)
                    if result is None or result.child_outcome != snap.OUTCOME_ADMITTED:
                        if result is None or result.outcome not in PERMANENT_OUTCOMES:
                            complete = False
                        continue
                    stores.append((unit.path, unit.native_conversation_id, result.records))
            if not complete:
                walk.deferred_profiles.add(path)
                continue
            evidence[path] = {}
            for (key,) in conn.execute("SELECT lineage_root_key FROM antigravity_lineages"):
                store = _move_evidence(conn, stores, key)
                if store is not None:
                    evidence[path][key] = store
        for path in new:
            if path in walk.deferred_profiles or path in walk.profile_ids:
                continue
            eligible, competing, undecided = [], [], False
            for key, store in sorted(evidence[path].items()):
                state = _lineage_eligibility(conn, key)
                if state == "undecided":
                    undecided = True
                elif state == "eligible":
                    eligible.append(key)
                elif state == "moved":
                    competing.append(key)
            if undecided:
                walk.deferred_profiles.add(path)
                continue
            rivals = [key for key in eligible
                      if any(key in evidence[other] for other in evidence
                             if other != path and other not in walk.deferred_profiles)]
            if len(eligible) == 1 and not rivals and not competing:
                key = eligible[0]
                retired = [r[0] for r in conn.execute(
                    "SELECT profile_id FROM antigravity_profiles"
                    " WHERE lineage_root_key = ? AND state = 'active'", (key,))]
                conn.execute(
                    "UPDATE antigravity_profiles SET state = 'retired', present = 0,"
                    " pop = ? WHERE lineage_root_key = ? AND state = 'active'",
                    (txn.pop(), key))
                lineage_evidence = {"kind": "moved_from", "moved_from": retired,
                                    "store": evidence[path][key]}
            else:
                key, n = _new_lineage_key(conn, path)
                conn.execute(
                    "INSERT INTO antigravity_lineages (lineage_root_key, origin_path,"
                    " origin_n, created_utc) VALUES (?, ?, ?, ?)", (key, path, n, now))
                involved = sorted(set(eligible) | set(competing))
                lineage_evidence = {"kind": "new"}
                if len(eligible) > 1 or rivals or competing:
                    lineage_evidence["ambiguous"] = sorted(set(involved) | {key})
            cursor = conn.execute(
                "INSERT INTO antigravity_profiles (canonical_path, state,"
                " lineage_root_key, lineage_evidence, present, last_walk_seq, pop,"
                " first_seen_utc, last_seen_utc) VALUES (?, 'active', ?, ?, 1, ?, ?, ?, ?)",
                (path, key, json.dumps(lineage_evidence, sort_keys=True),
                 walk.walk_seq, txn.pop(), now, now))
            walk.profile_ids[path] = int(cursor.lastrowid)
            walk.lineage_of[path] = key
            decided[path] = key
    if walk.deferred_profiles:
        walk.reasons.append("binding_deferred")


def _lineage_eligibility(conn, key: str) -> str:
    """``eligible`` when every active profile of the lineage fails ``lstat``
    with ENOENT now; ``undecided`` on any other ``lstat`` error; else
    ``moved`` when its active profile was bound by move evidence (a later
    competing profile), else ``live``."""
    rows = conn.execute(
        "SELECT canonical_path, lineage_evidence FROM antigravity_profiles"
        " WHERE lineage_root_key = ? AND state = 'active'", (key,)).fetchall()
    gone = True
    moved = False
    for path, evidence in rows:
        try:
            os.lstat(path)
            gone = False
        except FileNotFoundError:
            pass
        except OSError:
            return "undecided"
        try:
            if json.loads(evidence or "{}").get("kind") == "moved_from":
                moved = True
        except ValueError:
            pass
    if gone:
        return "eligible"
    return "moved" if moved else "live"


# ── install (§6.7 phase 4) ────────────────────────────────────────────────

def _install_batch(walk: _Walk, pending, results):
    """Install units until the 50 ms target (at least one), in one write
    transaction wrapped by the witness protocol. Returns the units left."""
    conn = walk.conn
    started = time.monotonic()
    done: list = []
    newly: "dict[str, list[str]]" = {}
    batch_outcomes: "dict[str, str]" = {}
    try:
        with antigravity_write_transaction(conn, "install",
                                           budget=walk.lock_budget) as txn:
            try:
                _witness_settle(conn, walk.app_dir)
            except OSError as exc:
                raise _WitnessPrepareFailed(str(exc)) from exc
            if _incarnation(conn) != walk.incarnation:
                walk.abandoned = True
                walk.reasons.append("incarnation_changed")
                for unit in pending:
                    walk.outcomes[unit.unit_id] = wire.STORE_NOT_REACHED
                return []
            for unit in pending:
                if done and time.monotonic() - started >= BATCH_TARGET_S:
                    break
                result = results.get(unit.unit_id)
                outcome = _install_unit(walk, txn, unit, result, newly)
                batch_outcomes[unit.unit_id] = outcome
                done.append(unit)
            if newly:
                _witness_wrap(walk, txn, newly, batch_outcomes)
    except _WitnessPrepareFailed:
        # §6.6.4: a failed prepare rolls the batch back; its units (and the
        # rest of this walk's) are not reached.
        walk.abandoned = True
        walk.reasons.append("witness_unavailable")
        for unit in pending:
            walk.outcomes[unit.unit_id] = wire.STORE_NOT_REACHED
        return []
    walk.outcomes.update(batch_outcomes)
    walk.new_calls += sum(len(ids) for ids in newly.values())
    return pending[len(done):]


def _witness_wrap(walk: _Walk, txn: WriteTxn, newly, batch_outcomes) -> None:
    conn = walk.conn
    epoch = _meta(conn, META_LEDGER_EPOCH)
    if not epoch:
        epoch = uuid.uuid4().hex
        _set_meta(conn, META_LEDGER_EPOCH, epoch)
    seq = _witness_next_seq(conn, walk.app_dir, epoch)
    _set_meta(conn, META_WITNESS_SEQ, str(seq))
    path = witness_path(walk.app_dir)
    ids = {root: sorted(set(values)) for root, values in sorted(newly.items())}

    def prepare():
        try:
            _append_witness(path, {"t": "prepare", "epoch": epoch, "seq": seq,
                                   "ids": ids})
        except OSError as exc:
            raise _WitnessPrepareFailed(str(exc)) from exc

    def commit():
        try:
            _append_witness(path, {"t": "commit", "epoch": epoch, "seq": seq,
                                   "writtenUtc": _utc_now()})
            _witness_compact(conn, walk.app_dir)
        except OSError:
            pass  # classified by the next writer from antigravity_witness_seq

    txn.pre_commit.append(prepare)
    txn.post_commit.append(commit)


def _ensure_source(walk: _Walk, txn: WriteTxn, unit: Unit, kind: str):
    conn = walk.conn
    row = _source_row(conn, unit.path)
    if row is not None:
        return row
    owner = walk.owners[unit.root_path]
    profile_id = walk.profile_ids.get(owner)
    if profile_id is None:
        return None
    conn.execute(
        "INSERT INTO antigravity_sources (profile_id, root_path, kind, canonical_path,"
        " native_conversation_id, present, last_walk_seq, pop)"
        " VALUES (?, ?, ?, ?, ?, 1, 0, ?)",
        (profile_id, unit.root_path, kind, unit.path, unit.native_conversation_id,
         txn.pop()))
    return _source_row(conn, unit.path)


def _scope_superseded(walk: _Walk, source_row) -> bool:
    conn = walk.conn
    if source_row is not None and int(source_row[5] or 0) > walk.walk_seq:
        return True
    root = conn.execute(
        "SELECT MAX(last_walk_seq) FROM antigravity_roots WHERE root_path IN"
        " (SELECT root_path FROM antigravity_sources WHERE source_id = ?)",
        (source_row[0],)).fetchone() if source_row is not None else None
    return bool(root and root[0] and int(root[0]) > walk.walk_seq)


def _stamp_superseded(walk: _Walk, source_id: int) -> None:
    """Number the source above every finished walk (#1146 S3 §6.2): this
    superseded walk just changed what a reader counts or certifies, and its
    own number is below the root's, so nothing else would show that no
    finish vouches for it. The next walk's number is higher still. ``pop``
    is left alone: the certification rule is S1's."""
    seq = _meta_int(walk.conn, META_WALK_SEQ) + 1
    _set_meta(walk.conn, META_WALK_SEQ, str(seq))
    walk.conn.execute("UPDATE antigravity_sources SET last_walk_seq = ?"
                      " WHERE source_id = ?", (seq, source_id))


def _set_probe(walk: _Walk, txn: WriteTxn, source_row, outcome: str) -> None:
    if source_row is None or walk.superseded:
        return
    changed = source_row[6] != outcome
    walk.conn.execute(
        "UPDATE antigravity_sources SET last_probe_outcome = ?, last_probe_walk_seq = ?,"
        " last_probe_utc = ?, pop = CASE WHEN ? THEN ? ELSE pop END"
        " WHERE source_id = ?",
        (outcome, walk.walk_seq, _utc_now(), int(changed),
         txn.pop() if changed else 0, source_row[0]))


def _install_unit(walk: _Walk, txn: WriteTxn, unit: Unit, result, newly) -> str:
    conn = walk.conn
    if result is not None and result.outcome == "skipped":
        return "skipped"
    owner = walk.owners[unit.root_path]
    if owner in walk.deferred_profiles or owner not in walk.profile_ids:
        if owner not in walk.deferred_profiles:
            # A root whose owning profile has no directory: count it unread.
            walk.reasons.append("unowned_root")
        return wire.STORE_NOT_REACHED
    kind = snap.KIND_MIRROR if unit.kind == snap.KIND_MIRROR else snap.KIND_DB
    first_sight = _source_row(conn, unit.path) is None
    source = _ensure_source(walk, txn, unit, kind)
    if source is None:
        return wire.STORE_NOT_REACHED
    if _scope_superseded(walk, source):
        walk.superseded = True
    outcome = result.outcome if result is not None else wire.STORE_NOT_REACHED
    has_image = (result is not None and result.child_outcome == snap.OUTCOME_ADMITTED
                 and outcome in (snap.OUTCOME_ADMITTED, wire.STORE_CHANGED_DURING_SYNC))
    changed = False
    if has_image:
        changed = _install_image(walk, txn, unit, source, result, newly)
    if walk.superseded and (first_sight or changed):
        _stamp_superseded(walk, int(source[0]))
    if has_image:
        _set_probe(walk, txn, _source_row(conn, unit.path), outcome)
        return outcome
    if outcome == snap.OUTCOME_UNCHANGED:
        stored = source[3]
        probed = snap.canonical_fingerprint(
            result.cursor if kind == snap.KIND_MIRROR else result.fingerprint)
        if stored is None or stored != probed or source[2] is None:
            _set_probe(walk, txn, source, wire.STORE_NOT_REACHED)
            return wire.STORE_NOT_REACHED
        if not walk.superseded:
            changed = int(source[4] or 0) != 1
            conn.execute(
                "UPDATE antigravity_sources SET present = 1, last_walk_seq = ?,"
                " pop = CASE WHEN ? THEN ? ELSE pop END WHERE source_id = ?",
                (walk.walk_seq, changed, txn.pop() if changed else 0, source[0]))
        _set_probe(walk, txn, _source_row(conn, unit.path), outcome)
        return outcome
    _set_probe(walk, txn, source, outcome)
    return outcome


def _role_for(walk: _Walk, unit: Unit) -> str:
    for inventory in walk.inventories:
        if inventory.root.root_path == unit.root_path:
            return inventory.root.role
    return ROLE_OVERRIDE


def _install_image(walk: _Walk, txn: WriteTxn, unit: Unit, source, result,
                   newly) -> bool:
    """Install one image; returns whether an attempt or a conversation row
    was created or changed for readers (what a superseded walk must show)."""
    conn = walk.conn
    source_id = int(source[0])
    walk.imaged.add(source_id)
    role = _role_for(walk, unit)
    image_seq = int(conn.execute(
        "SELECT COALESCE(MAX(image_seq), 0) + 1 FROM antigravity_images"
        " WHERE source_id = ?", (source_id,)).fetchone()[0])
    if unit.kind == snap.KIND_MIRROR:
        fingerprint = snap.canonical_fingerprint(result.cursor or {})
        endpoint = None
    else:
        fingerprint = snap.canonical_fingerprint(result.fingerprint or {})
        endpoint = (result.fingerprint or {}).get("endpoint", {}).get("kind")
        if endpoint not in ("empty", "published", "main_only"):
            endpoint = None
    conn.execute(
        "INSERT INTO antigravity_images (source_id, image_seq, walk_seq, superseded,"
        " fingerprint, endpoint_kind, installed_utc) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (source_id, image_seq, walk.walk_seq, int(walk.superseded), fingerprint,
         endpoint, _utc_now()))
    member_ids: "list[int]" = []
    by_key: "dict[str, list[int]]" = {}
    attached: "dict[int, int | None]" = {}
    # The source's retained observations by identity, read once: a reinstall
    # re-reads every record of the store, and two statements per already
    # known record kept the hold proportional to the store's history (F15).
    known = {tuple(row[:4]): (row[4], row[5]) for row in conn.execute(
        "SELECT record_kind, record_position, usage_slot, evidence, id, attempt_id"
        " FROM antigravity_observations WHERE source_id = ?", (source_id,))}
    for record in result.records:
        evidence = wire.observation_evidence(record)
        identity = (record.record_kind, record.record_position, record.usage_slot,
                    evidence)
        hit = known.get(identity)
        if hit is None:
            cursor = conn.execute(
                "INSERT OR IGNORE INTO antigravity_observations (source_id, record_kind,"
                " record_position, usage_slot, evidence, code, kind_rank, timestamp_utc,"
                " timestamp_provenance, model, model_enum, " + _LANE_COLUMNS + ","
                " lane_presence, vector_state, first_walk_seq)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (source_id, *identity, record.code, record.kind_rank,
                 record.timestamp_utc, record.timestamp_provenance, record.model,
                 None if record.model_enum is None else str(record.model_enum),
                 *_lanes_of(record), record.lane_presence, record.vector_state,
                 walk.walk_seq))
            if cursor.rowcount == 1:
                hit = (cursor.lastrowid, None)
            else:
                hit = conn.execute(
                    "SELECT id, attempt_id FROM antigravity_observations"
                    " WHERE source_id = ? AND record_kind = ? AND record_position = ?"
                    " AND usage_slot = ? AND evidence = ?",
                    (source_id, *identity)).fetchone()
            known[identity] = hit
        observation_id = int(hit[0])
        attached[observation_id] = hit[1]
        member_ids.append(observation_id)
        if (record.code in wire.ATTEMPT_CODES and record.response_id
                and record.record_kind != "mirror"):
            # Mirror observations are retained but never count (§6.5).
            by_key.setdefault(record.response_id, []).append(observation_id)
    if unit.kind == snap.KIND_MIRROR and result.mirror_mode == "append" \
            and source[2] is not None:
        member_ids.extend(r[0] for r in conn.execute(
            "SELECT observation_id FROM antigravity_image_members"
            " WHERE source_id = ? AND image_seq = ?", (source_id, source[2])))
    conn.executemany(
        "INSERT OR IGNORE INTO antigravity_image_members (source_id, image_seq,"
        " observation_id, role) VALUES (?, ?, ?, ?)",
        [(source_id, image_seq, oid, role) for oid in dict.fromkeys(member_ids)])
    if not walk.superseded:
        conn.execute(
            "UPDATE antigravity_sources SET current_image_seq = ?, current_fingerprint = ?,"
            " decoder_revision = ?, present = 1, last_walk_seq = ?, pop = ?"
            " WHERE source_id = ?",
            (image_seq, fingerprint, wire.DECODER_REVISION, walk.walk_seq, txn.pop(),
             source_id))
    lineage = walk.lineage_of[walk.owners[unit.root_path]]
    native = unit.native_conversation_id
    changed = False
    for response_id, observation_ids in sorted(by_key.items()):
        if _attempt_settled(conn, lineage, native, response_id, observation_ids,
                            attached, role=role, image_seq=image_seq):
            continue
        effect = _recompute_attempt(walk, txn, lineage, native, response_id,
                                    observation_ids)
        changed = changed or effect is not None
        if effect == "created":
            newly.setdefault(root_digest(unit.root_path), []).append(
                attempt_digest(native, response_id))
    # #1261: after every image, also one whose calls were all settled, because
    # a record outside any call can name a number or contradict its name. A
    # returned profile's source keeps its earlier lineage, whose evidence this
    # image extends as well.
    import _cctally_db
    (source_lineage,) = conn.execute(
        "SELECT lineage_root_key FROM antigravity_profiles WHERE profile_id = ?",
        (source[1],)).fetchone()
    for owner in dict.fromkeys((lineage, source_lineage)):
        if _cctally_db.name_antigravity_step_calls(conn, owner, native):
            changed = True
    created = _upsert_conversation(walk, txn, lineage, native, member_ids,
                                   result.meta if unit.kind == snap.KIND_DB else None,
                                   superseded=walk.superseded)
    return changed or created


def _attempt_settled(conn, lineage: str, native: str, response_id: str,
                     observation_ids, attached, *, role: str,
                     image_seq: int) -> bool:
    """True when re-reducing this attempt cannot change it (§6.7 install
    recomputes the *affected* attempts): every observation of it in the image
    already existed and is attached to the attempt row of this exact
    identity, so its retained observation set is the one its last
    reduction read; and each one's newest membership before this image
    (``image_seq``) had this image's ``role``, so the only other input a new
    image can change (``live``, the role of an observation's newest image)
    is unchanged. That newest image may be a superseded one, never the
    source's current image, so the source's current role is not the input.
    A reinstalled store then re-reduces only its new calls instead of its
    whole history under the install locks (F15)."""
    owners = {attached.get(oid) for oid in observation_ids}
    if len(owners) != 1 or None in owners:
        return False
    row = conn.execute(
        "SELECT id FROM antigravity_attempts WHERE lineage_root_key = ?"
        " AND native_conversation_id = ? AND response_id = ?",
        (lineage, native, response_id)).fetchone()
    if row is None or row[0] != next(iter(owners)):
        return False
    for observation_id in dict.fromkeys(observation_ids):
        prior = conn.execute(
            "SELECT role FROM antigravity_image_members WHERE observation_id = ?"
            " AND image_seq < ? ORDER BY image_seq DESC LIMIT 1",
            (observation_id, image_seq)).fetchone()
        if prior != (role,):
            return False
    return True


def _observation_rows_sql(where: str) -> str:
    return (
        "SELECT o.id, o.record_kind, o.record_position, o.usage_slot, o.evidence,"
        " o.code, o.kind_rank, o.timestamp_utc, o.timestamp_provenance, o.model,"
        " o.model_enum, o.vector_state, " + ", ".join(
            "o." + lane for lane in wire.LANES) + ", s.canonical_path,"
        " (SELECT m.role FROM antigravity_image_members m"
        "  WHERE m.observation_id = o.id ORDER BY m.image_seq DESC LIMIT 1)"
        " FROM antigravity_observations o JOIN antigravity_sources s"
        " ON s.source_id = o.source_id WHERE " + where)


def _observation_rows(conn, where: str, params) -> "list[ObservationRow]":
    rows = conn.execute(_observation_rows_sql(where), params).fetchall()
    out = []
    for row in rows:
        out.append(ObservationRow(
            observation_id=row[0], record_kind=row[1], record_position=row[2],
            usage_slot=row[3], evidence=row[4], code=row[5], kind_rank=int(row[6] or 0),
            live=row[19] != "backup", timestamp_utc=row[7], timestamp_provenance=row[8],
            model=row[9], model_enum=row[10], vector_state=row[11],
            lanes=tuple(row[12:18]), source_path=row[18]))
    return out


def _recompute_attempt(walk: _Walk, txn: WriteTxn, lineage: str, native: str,
                       response_id: str, new_ids) -> "str | None":
    """Recompute one attempt from every retained observation; returns
    ``created`` when the attempt row is new (a newly counted call),
    ``changed`` when an existing row's accepted fields changed, else
    ``None``."""
    conn = walk.conn
    row = conn.execute(
        "SELECT id, timestamp_utc, time_state, timestamp_provenance, model, model_enum,"
        " " + _LANE_COLUMNS + ", lane_presence, lane_conflict, vector_state, origin,"
        " selected_observation_id, conflict, conversation_key"
        " FROM antigravity_attempts WHERE lineage_root_key = ?"
        " AND native_conversation_id = ? AND response_id = ?",
        (lineage, native, response_id)).fetchone()
    marks = ",".join("?" * len(new_ids))
    if row is None:
        observations = _observation_rows(conn, "o.id IN (" + marks + ")", list(new_ids))
    else:
        observations = _observation_rows(
            conn, "(o.attempt_id = ? OR o.id IN (" + marks + "))", [row[0], *new_ids])
    accepted = reduce_attempt(observations)
    if row is not None and accepted.origin == row[15] == "step" \
            and accepted.model_enum == row[5]:
        # #1261: the reduction has no name for a step call. The stored one
        # comes from the conversation, and ``name_antigravity_step_calls``
        # decides it again at the end of this image.
        accepted = dataclasses.replace(accepted, model=row[4])
    key = canonical_identity_from_root_key(PROVIDER, "conversation", lineage, native, None)
    values = (accepted.timestamp_utc, accepted.time_state, accepted.timestamp_provenance,
              accepted.model, accepted.model_enum, *accepted.lanes,
              accepted.lane_presence, accepted.lane_conflict, accepted.vector_state,
              accepted.origin, accepted.selected.observation_id, accepted.conflict, key)
    if row is None:
        cursor = conn.execute(
            "INSERT INTO antigravity_attempts (lineage_root_key, native_conversation_id,"
            " response_id, timestamp_utc, time_state, timestamp_provenance, model,"
            " model_enum, " + _LANE_COLUMNS + ", lane_presence, lane_conflict,"
            " vector_state, origin, selected_observation_id, conflict, conversation_key,"
            " account_key, first_seen_utc)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,"
            " 'unattributed', ?)",
            (lineage, native, response_id, *values, _utc_now()))
        attempt_id = int(cursor.lastrowid)
        effect = "created"
    else:
        attempt_id = int(row[0])
        effect = None
        if tuple(row[1:]) != values:
            effect = "changed"
            conn.execute(
                "UPDATE antigravity_attempts SET timestamp_utc = ?, time_state = ?,"
                " timestamp_provenance = ?, model = ?, model_enum = ?,"
                " input_tokens = ?, output_tokens = ?, cache_write_tokens = ?,"
                " cache_read_tokens = ?, thinking_tokens = ?, visible_output_tokens = ?,"
                " lane_presence = ?, lane_conflict = ?, vector_state = ?, origin = ?,"
                " selected_observation_id = ?, conflict = ?, conversation_key = ?"
                " WHERE id = ?", (*values, attempt_id))
    conn.execute(
        "UPDATE antigravity_observations SET attempt_id = ? WHERE id IN (" + marks + ")"
        " AND attempt_id IS NULL", [attempt_id, *new_ids])
    return effect


def _meta_tie(member_ids, conn, meta) -> tuple:
    best = None
    if member_ids:
        marks = ",".join("?" * len(member_ids))
        rows = conn.execute(
            "SELECT record_kind, record_position, usage_slot, evidence, id"
            " FROM antigravity_observations WHERE id IN (" + marks + ")",
            list(member_ids)).fetchall()
        if rows:
            best = min(rows, key=lambda r: tuple(r[:4]))
    identity = tuple(best[:4]) if best is not None else ("~",)
    payload = json.dumps(meta.to_wire() if meta is not None else None, sort_keys=True)
    return (identity, payload), (best[4] if best is not None else None)


def _upsert_conversation(walk: _Walk, txn: WriteTxn, lineage: str, native: str,
                         member_ids, meta, *, superseded: bool) -> bool:
    """Create or update the conversation row; returns whether it is new."""
    conn = walk.conn
    key = canonical_identity_from_root_key(PROVIDER, "conversation", lineage, native, None)
    row = conn.execute(
        "SELECT workspace_folder, git_root, branch, parent_native_id,"
        " evidence_observation_id FROM antigravity_conversations"
        " WHERE conversation_key = ?", (key,)).fetchone()
    created = row is None
    if created:
        conn.execute(
            "INSERT INTO antigravity_conversations (conversation_key, lineage_root_key,"
            " native_conversation_id, pop, first_seen_utc) VALUES (?, ?, ?, ?, ?)",
            (key, lineage, native, txn.pop(), _utc_now()))
        row = (None, None, None, None, None)
    if meta is None or superseded:
        return created
    tie, evidence_id = _meta_tie(member_ids, conn, meta)
    previous = walk.conversation_tie.get(key)
    if previous is not None and previous <= tie:
        return created
    walk.conversation_tie[key] = tie
    fields = (meta.workspace_folder, meta.git_root, meta.branch, meta.parent_native_id)
    if tuple(row[:4]) == fields and row[4] == evidence_id:
        return created
    conn.execute(
        "UPDATE antigravity_conversations SET workspace_folder = ?, git_root = ?,"
        " branch = ?, parent_native_id = ?, evidence_observation_id = ?, pop = ?"
        " WHERE conversation_key = ?", (*fields, evidence_id, txn.pop(), key))
    return created


# ── finish (§6.7 phase 5) ─────────────────────────────────────────────────

def _finish(walk: _Walk) -> "tuple[str, bool]":
    import _cctally_db
    conn = walk.conn
    with antigravity_write_transaction(conn, "finish", budget=walk.lock_budget) as txn:
        _witness_settle(conn, walk.app_dir)
        # Loss and recovery records follow this walk's committed outcome.
        txn.post_commit.append(lambda: _witness_settle_quietly(conn, walk.app_dir))
        now = _utc_now()
        if _incarnation(conn) != walk.incarnation:
            walk.abandoned = True
            walk.reasons.append("incarnation_changed")
        for inventory in walk.inventories:
            row = conn.execute(
                "SELECT last_walk_seq FROM antigravity_roots WHERE root_path = ?",
                (inventory.root.root_path,)).fetchone()
            if row is not None and row[0] is not None and int(row[0]) > walk.walk_seq:
                walk.superseded = True
        if not walk.superseded and not walk.abandoned:
            _finish_roots(walk, txn, now)
            _finish_absence(walk, txn)
            # The whole question again, whichever walk published an absence.
            walk.mirror_pending = any(not _mirror_shadowed(walk, unit)
                                      for unit in walk.skipped_mirrors)
            _finish_profiles(walk, txn, now)
            _finish_parent_edges(walk, txn)
        state, reason = _walk_state(walk)
        receipt = state == "complete"
        population = _meta_int(conn, META_POPULATION_SEQ)
        head = _feed_head(conn) if receipt else None
        conn.execute(
            "UPDATE antigravity_walks SET state = ?, incomplete_reason = ?,"
            " population_seq_at_finish = ?, feed_head_at_finish = ?, finished_utc = ?"
            " WHERE walk_seq = ?",
            (state, reason, population if receipt else None,
             (head if head is not None else 0) if receipt else None, now,
             walk.walk_seq))
        if receipt and walk.rebuild_token is not None \
                and _rebuild_token(conn) == walk.rebuild_token:
            _cctally_db.accounting_complete_rebuild(conn, PROVIDER, walk.rebuild_token)
    return state, receipt


def _walk_state(walk: _Walk) -> "tuple[str, str | None]":
    if walk.superseded:
        return "superseded", "superseded"
    reasons = list(walk.reasons)
    for inventory in walk.inventories:
        if inventory.outcome not in (OUTCOME_OK, OUTCOME_ABSENT):
            reasons.append("root_" + inventory.outcome)
    for outcome in walk.outcomes.values():
        if outcome in TRANSIENT_OUTCOMES:
            reasons.append(outcome)
    if walk.abandoned or walk.contended:
        reasons.append("abandoned")
    if reasons:
        walk.reasons = list(dict.fromkeys(reasons))
        return "incomplete", ",".join(walk.reasons)
    return "complete", None


def _finish_roots(walk: _Walk, txn: WriteTxn, now: str) -> None:
    conn = walk.conn
    for inventory in walk.inventories:
        root = inventory.root
        owner = walk.owners[root.root_path]
        profile_id = walk.profile_ids.get(owner)
        row = conn.execute(
            "SELECT profile_id, role, last_outcome, store_count FROM antigravity_roots"
            " WHERE root_path = ?", (root.root_path,)).fetchone()
        count = len(inventory.units)
        if row is None:
            conn.execute(
                "INSERT INTO antigravity_roots (root_path, profile_id, role,"
                " last_walk_seq, last_outcome, store_count, pop)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (root.root_path, profile_id, root.role, walk.walk_seq,
                 inventory.outcome, count, txn.pop()))
        else:
            changed = row[2] != inventory.outcome or row[3] != count
            conn.execute(
                "UPDATE antigravity_roots SET profile_id = COALESCE(profile_id, ?),"
                " last_walk_seq = ?, last_outcome = ?, store_count = ?,"
                " pop = CASE WHEN ? THEN ? ELSE pop END WHERE root_path = ?",
                (profile_id, walk.walk_seq, inventory.outcome, count, int(changed),
                 txn.pop() if changed else 0, root.root_path))
        recorded_owner = conn.execute(
            "SELECT profile_id FROM antigravity_roots WHERE root_path = ?",
            (root.root_path,)).fetchone()[0]
        if profile_id is not None and recorded_owner != profile_id:
            # The owner is a path: a returning path's new active profile
            # takes over the retired profile's roots (§6.2 returning path).
            state = conn.execute(
                "SELECT state, canonical_path FROM antigravity_profiles"
                " WHERE profile_id = ?", (recorded_owner,)).fetchone()
            if state is None or (state[0] == "retired" and state[1] == owner):
                conn.execute(
                    "UPDATE antigravity_roots SET profile_id = ?, pop = ?"
                    " WHERE root_path = ?", (profile_id, txn.pop(), root.root_path))
                recorded_owner = profile_id
        for lexical in root.lexical_paths:
            reaching_other = any(
                walk.profile_ids.get(p) not in (None, recorded_owner)
                for p in root.profile_paths)
            if lexical != root.root_path or reaching_other:
                conn.execute(
                    "INSERT INTO antigravity_root_aliases (alias_path, root_path,"
                    " evidence, recorded_utc) VALUES (?, ?, 'same_realpath', ?)"
                    " ON CONFLICT(alias_path) DO NOTHING",
                    (lexical, root.root_path, now))


def _finish_absence(walk: _Walk, txn: WriteTxn) -> None:
    """Publish absence only for a source under a root this walk inventoried
    with a definite outcome (``ok``, or ``absent`` with zero stores), that
    this walk did not inventory, whose ``last_walk_seq`` is below this
    walk's. A failed or unreadable root publishes none."""
    conn = walk.conn
    definite = [inv.root.root_path for inv in walk.inventories
                if inv.outcome in (OUTCOME_OK, OUTCOME_ABSENT)]
    for chunk in _chunks(definite):
        marks = ",".join("?" * len(chunk))
        rows = conn.execute(
            "SELECT source_id, canonical_path FROM antigravity_sources"
            " WHERE present = 1 AND last_walk_seq < ? AND root_path IN (" + marks + ")",
            [walk.walk_seq, *chunk]).fetchall()
        gone = [sid for sid, path in rows if path not in walk.inventoried_paths]
        if gone:
            pop = txn.pop()
            conn.executemany(
                "UPDATE antigravity_sources SET present = 0, pop = ? WHERE source_id = ?",
                [(pop, sid) for sid in gone])


def _finish_profiles(walk: _Walk, txn: WriteTxn, now: str) -> None:
    conn = walk.conn
    present = set(walk.discovery.present_profiles)
    for path in walk.discovery.profile_paths:
        row = conn.execute(
            "SELECT profile_id, present FROM antigravity_profiles"
            " WHERE canonical_path = ? AND state = 'active'", (path,)).fetchone()
        if row is None:
            continue
        flag = int(path in present)
        changed = int(row[1] or 0) != flag
        conn.execute(
            "UPDATE antigravity_profiles SET present = ?, last_walk_seq = ?,"
            " last_seen_utc = CASE WHEN ? THEN ? ELSE last_seen_utc END,"
            " pop = CASE WHEN ? THEN ? ELSE pop END WHERE profile_id = ?",
            (flag, walk.walk_seq, flag, now, int(changed),
             txn.pop() if changed else 0, row[0]))


def _finish_parent_edges(walk: _Walk, txn: WriteTxn) -> None:
    conn = walk.conn
    lineages = sorted(set(walk.lineage_of.values()))
    for lineage in lineages:
        for key, parent, current_key, edge in conn.execute(
                "SELECT conversation_key, parent_native_id, parent_conversation_key,"
                " parent_edge FROM antigravity_conversations"
                " WHERE lineage_root_key = ?", (lineage,)).fetchall():
            if parent is None:
                if edge is not None or current_key is not None:
                    conn.execute(
                        "UPDATE antigravity_conversations SET parent_conversation_key ="
                        " NULL, parent_edge = NULL, pop = ? WHERE conversation_key = ?",
                        (txn.pop(), key))
                continue
            known = conn.execute(
                "SELECT conversation_key FROM antigravity_conversations"
                " WHERE lineage_root_key = ? AND native_conversation_id = ?",
                (lineage, parent)).fetchone()
            new_key = known[0] if known is not None else None
            new_edge = "verified" if known is not None else "unverified"
            if (current_key, edge) != (new_key, new_edge):
                conn.execute(
                    "UPDATE antigravity_conversations SET parent_conversation_key = ?,"
                    " parent_edge = ?, pop = ? WHERE conversation_key = ?",
                    (new_key, new_edge, txn.pop(), key))


# ── derived-history collection (#1146 S3 §6.3) ────────────────────────────

@dataclasses.dataclass(frozen=True)
class CollectionResult:
    """The rows one pass deleted, and why it did nothing or stopped early
    (``None`` for a pass that ran to its bound): ``busy`` (another writer),
    ``refill``, ``incarnation``, ``unadmitted`` or ``error``."""

    members: int = 0
    images: int = 0
    walks: int = 0
    skipped: "str | None" = None
    elapsed_s: float = 0.0


class _CollectionSkipped(Exception):
    pass


#: The delete statements, each with its keep rule re-decided in the write
#: transaction. A membership goes only while a newer one of the same
#: observation (named by the plan) exists; an image only once nothing
#: refers to it.
_DELETE_MEMBER = (
    "DELETE FROM antigravity_image_members WHERE source_id = :source"
    " AND image_seq = :seq AND observation_id = :obs AND image_seq IS NOT"
    " (SELECT current_image_seq FROM antigravity_sources WHERE source_id = :source)"
    " AND EXISTS (SELECT 1 FROM antigravity_image_members n WHERE n.source_id = :source"
    "  AND n.image_seq = :newer AND n.observation_id = :obs) AND :newer > image_seq")
_DELETE_IMAGE = (
    "DELETE FROM antigravity_images WHERE source_id = :source AND image_seq = :seq"
    " AND image_seq IS NOT"
    " (SELECT current_image_seq FROM antigravity_sources WHERE source_id = :source)"
    " AND image_seq < (SELECT MAX(image_seq) FROM antigravity_images WHERE source_id = :source)"
    " AND NOT EXISTS (SELECT 1 FROM antigravity_image_members m"
    "  WHERE m.source_id = :source AND m.image_seq = :seq)")
#: The same image rule for the plan, so a pass with nothing to delete takes
#: no lock.
_REDUNDANT_IMAGE = (
    "i.image_seq IS NOT"
    " (SELECT current_image_seq FROM antigravity_sources s WHERE s.source_id = i.source_id)"
    " AND i.image_seq < (SELECT MAX(image_seq) FROM antigravity_images x"
    "  WHERE x.source_id = i.source_id)"
    " AND NOT EXISTS (SELECT 1 FROM antigravity_image_members m"
    "  WHERE m.source_id = i.source_id AND m.image_seq = i.image_seq)")
_COLLECTED = ("members", "images", "walks")


def _kept_walks(conn) -> "set[int]":
    """The finished walks some reader still names: every root's last walk,
    the greatest complete one per digest and incarnation (the receipt), and
    the newest finish per digest. Running walks are kept by state."""
    keep = {int(row[0]) for row in conn.execute(
        "SELECT last_walk_seq FROM antigravity_roots WHERE last_walk_seq IS NOT NULL")}
    keep.update(int(row[0]) for row in conn.execute(
        "SELECT MAX(walk_seq) FROM antigravity_walks WHERE state = 'complete'"
        " GROUP BY selection_digest, cache_incarnation"))
    for digest, finished in conn.execute(
            "SELECT selection_digest, MAX(finished_utc) FROM antigravity_walks"
            " GROUP BY selection_digest").fetchall():
        if finished is not None:
            keep.add(int(conn.execute(
                "SELECT MAX(walk_seq) FROM antigravity_walks WHERE selection_digest = ?"
                " AND finished_utc = ?", (digest, finished)).fetchone()[0]))
    return keep


class _Collector:
    """One bounded pass over ``conn`` (outside any transaction)."""

    def __init__(self, conn, budget_s: float):
        self.conn = conn
        self.deadline = time.monotonic() + budget_s
        self.incarnation = _incarnation(conn)
        self.deleted = dict.fromkeys(_COLLECTED, 0)

    def newer_membership(self, source, seq, obs, current) -> "int | None":
        """An ``image_seq`` above ``seq`` that also holds ``obs``: the
        current image when it does (one key lookup), else the greatest."""
        if current is not None and current > seq and self.conn.execute(
                "SELECT 1 FROM antigravity_image_members WHERE source_id = ?"
                " AND image_seq = ? AND observation_id = ?",
                (source, current, obs)).fetchone():
            return int(current)
        newest = self.conn.execute(
            "SELECT MAX(image_seq) FROM antigravity_image_members"
            " WHERE observation_id = ?", (obs,)).fetchone()[0]
        return int(newest) if newest is not None and newest > seq else None

    def plan_members(self, keys) -> "tuple[list, int]":
        """``(delete parameters, keys looked at)``; at least one key, then as
        many as the pass's time allows."""
        plan, seen = [], 0
        current: dict = {}
        for source, seq, obs in keys:
            if seen and time.monotonic() >= self.deadline:
                break
            seen += 1
            if source not in current:
                row = self.conn.execute(
                    "SELECT current_image_seq FROM antigravity_sources"
                    " WHERE source_id = ?", (source,)).fetchone()
                current[source] = None if row is None else row[0]
            if seq == current[source]:
                continue
            newer = self.newer_membership(source, seq, obs, current[source])
            if newer is not None:
                plan.append({"source": source, "seq": seq, "obs": obs, "newer": newer})
        return plan, seen

    def apply(self, *, members=(), images=(), walks=(), cursor=None) -> int:
        """Delete the planned rows that still may go, in one transaction, and
        store ``cursor`` (a one-tuple). Returns the rows deleted."""
        if not (members or images or walks or cursor):
            return 0
        counts = dict.fromkeys(_COLLECTED, 0)
        with antigravity_write_transaction(self.conn, "collect", timeout=0.0) as txn:
            conn = txn.conn
            if _incarnation(conn) != self.incarnation:
                raise _CollectionSkipped("incarnation")
            if _refilling(conn):
                raise _CollectionSkipped("refill")
            for relation, statement, rows in (
                    ("members", _DELETE_MEMBER, members), ("images", _DELETE_IMAGE, images)):
                for row in rows:
                    counts[relation] += conn.execute(statement, row).rowcount
            if walks:
                keep = _kept_walks(conn)
                counts["walks"] = conn.executemany(
                    "DELETE FROM antigravity_walks WHERE walk_seq = ?"
                    " AND state IN ('complete', 'incomplete', 'superseded')",
                    [(w,) for w in walks if w not in keep]).rowcount
            if cursor:
                _set_meta(conn, META_RETENTION_CURSOR, cursor[0])
        for relation, count in counts.items():
            self.deleted[relation] += max(count, 0)
        return sum(max(count, 0) for count in counts.values())

    # The rows a sync just made redundant: what its new images replaced.
    def fresh(self, source: int) -> None:
        conn = self.conn
        row = conn.execute("SELECT current_image_seq FROM antigravity_sources"
                           " WHERE source_id = ?", (source,)).fetchone()
        if row is None or row[0] is None:
            return
        seq, obs = int(row[0]), 0
        while time.monotonic() < self.deadline:
            # Newest first: the replaced image is the one just below.
            keys = conn.execute(
                "SELECT source_id, image_seq, observation_id FROM antigravity_image_members"
                " WHERE source_id = ? AND (image_seq, observation_id) < (?, ?)"
                " ORDER BY image_seq DESC, observation_id DESC LIMIT ?",
                (source, seq, obs, COLLECT_ROWS)).fetchall()
            plan, seen = self.plan_members(keys)
            self.apply(members=plan)
            if seen < COLLECT_ROWS or not plan:
                break
            _source, seq, obs = keys[seen - 1]
        images = conn.execute(
            "SELECT i.image_seq FROM antigravity_images i WHERE i.source_id = ?"
            " AND " + _REDUNDANT_IMAGE + " ORDER BY i.image_seq DESC LIMIT ?",
            (source, COLLECT_ROWS)).fetchall()
        self.apply(images=[{"source": source, "seq": r[0]} for r in images])

    def fresh_walks(self) -> None:
        keep = _kept_walks(self.conn)
        self.apply(walks=[row[0] for row in self.conn.execute(
            "SELECT walk_seq FROM antigravity_walks WHERE state <> 'running'"
            " ORDER BY walk_seq DESC LIMIT ?", (COLLECT_ROWS,)) if row[0] not in keep])

    def backlog(self) -> None:
        """One batch of at most ``COLLECT_ROWS`` candidates from the stored
        cursor on: memberships, then images, then walks, then round again."""
        conn = self.conn
        stored = _meta(conn, META_RETENTION_CURSOR)
        try:
            at = json.loads(stored) if stored else {}
            relation, after = at["in"], [int(x) for x in at["after"]]
            if at["incarnation"] != self.incarnation or relation not in _COLLECTED \
                    or len(after) != 3:
                raise ValueError(relation)
        except (ValueError, KeyError, TypeError):
            relation, after = "members", [0, 0, 0]
        work: dict = {name: [] for name in _COLLECTED}
        room = COLLECT_ROWS
        for index in range(_COLLECTED.index(relation), len(_COLLECTED)):
            relation = _COLLECTED[index]
            if relation == "members":
                keys = conn.execute(
                    "SELECT source_id, image_seq, observation_id"
                    " FROM antigravity_image_members"
                    " WHERE (source_id, image_seq, observation_id) > (?, ?, ?)"
                    " ORDER BY source_id, image_seq, observation_id LIMIT ?",
                    (*after, room)).fetchall()
                work[relation], seen = self.plan_members(keys)
            elif relation == "images":
                keys = conn.execute(
                    "SELECT i.source_id, i.image_seq, 0, " + _REDUNDANT_IMAGE
                    + " FROM antigravity_images i WHERE (i.source_id, i.image_seq) > (?, ?)"
                    " ORDER BY i.source_id, i.image_seq LIMIT ?",
                    (*after[:2], room)).fetchall()
                seen = len(keys)
                work[relation] = [{"source": k[0], "seq": k[1]} for k in keys if k[3]]
            else:
                keys = conn.execute(
                    "SELECT walk_seq, 0, 0 FROM antigravity_walks WHERE walk_seq > ?"
                    " ORDER BY walk_seq LIMIT ?", (after[0], room)).fetchall()
                seen = len(keys)
                work[relation] = [k[0] for k in keys]
            if seen == room or seen < len(keys):
                after = list(keys[seen - 1][:3])
                break
            room -= seen
            after = [0, 0, 0]
        else:
            relation = "members"
        cursor = json.dumps({"incarnation": self.incarnation, "in": relation,
                             "after": after}, sort_keys=True)
        if work["walks"]:
            keep = _kept_walks(conn)
            work["walks"] = [w for w in work["walks"] if w not in keep]
        self.apply(**work, cursor=(cursor,) if cursor != stored else None)


def collect_derived_history(conn, *, budget_s: float = COLLECT_BUDGET_S,
                            fresh: "Sequence[int]" = ()) -> CollectionResult:
    """Delete image, membership and walk rows no reader can see any more
    (#1146 S3 §6.3): first those of ``fresh`` (the sources a sync just gave
    a new image), then one backlog batch from the stored cursor. Every
    observation keeps its newest membership, so its role, and every source
    its current and greatest image. Observations, attempts, conversations,
    sources, roots, profiles and counters are never touched.

    Never waits behind another writer (no lock wait, a 100 ms SQLite busy
    timeout) and never raises for a store it cannot write: a skipped pass is
    tried again after the next sync."""
    import _cctally_db
    started = time.monotonic()
    pass_ = None
    skipped = None
    timeout = None
    try:
        if conn.in_transaction:
            raise _CollectionSkipped("busy")
        if not _cctally_db.accounting_admits_antigravity(conn):
            raise _CollectionSkipped("unadmitted")
        timeout = int(conn.execute("PRAGMA busy_timeout").fetchone()[0])
        conn.execute(f"PRAGMA busy_timeout = {COLLECT_BUSY_TIMEOUT_MS}")
        # The backlog batch keeps its share of the pass.
        pass_ = _Collector(conn, max(budget_s - BATCH_TARGET_S, 0.0) if fresh else budget_s)
        if fresh:
            for source in fresh:
                pass_.fresh(int(source))
            pass_.fresh_walks()
            pass_.deadline = started + budget_s
        pass_.backlog()
    except AntigravityLockContended:
        skipped = "busy"
    except _CollectionSkipped as exc:
        skipped = str(exc)
    except sqlite3.OperationalError as exc:
        text = str(exc).lower()
        skipped = "busy" if "locked" in text or "busy" in text else "error"
    except sqlite3.Error:
        skipped = "error"
    finally:
        if timeout is not None:
            try:
                conn.execute(f"PRAGMA busy_timeout = {timeout}")
            except sqlite3.Error:
                pass
    deleted = pass_.deleted if pass_ is not None else {}
    return CollectionResult(**deleted, skipped=skipped,
                            elapsed_s=time.monotonic() - started)


def prune_feed_if_due(conn) -> str:
    """Prune this provider's accounting feed when a prune is due and no sync
    will do it (#1146 S3 §6.3): ``pruned``, ``not_due`` or ``busy`` (another
    writer holds a lock, or the prune found no room to work)."""
    import _cctally_read_model_owner as owner
    if not owner._prune_due(conn, PROVIDER, time.time()):
        return "not_due"
    try:
        with antigravity_locks("prune", timeout=0.0):
            deadline = time.monotonic() + PRUNE_BUDGET_S
            budget = owner.TxBudget()
            deleted = 0
            while time.monotonic() < deadline:
                count = owner.prune_feed(conn, PROVIDER, budget=budget)
                deleted += count
                if count < budget.max_rows:
                    break
    except AntigravityLockContended:
        return "busy"
    return "pruned" if deleted or not owner._prune_due(
        conn, PROVIDER, time.time()) else "busy"


# ── reads (§6.7, §6.10) ───────────────────────────────────────────────────

@dataclasses.dataclass(frozen=True)
class AttemptRow:
    lineage_root_key: str
    native_conversation_id: str
    response_id: str
    conversation_key: str
    timestamp_utc: "str | None"
    time_state: str
    timestamp_provenance: "str | None"
    model: "str | None"
    model_enum: "str | None"
    input_tokens: "int | None"
    output_tokens: "int | None"
    cache_write_tokens: "int | None"
    cache_read_tokens: "int | None"
    thinking_tokens: "int | None"
    visible_output_tokens: "int | None"
    lane_presence: int
    lane_conflict: int
    vector_state: str
    origin: str
    conflict: int
    account_key: str
    current_support: bool


_ATTEMPT_SELECT = (
    "SELECT a.lineage_root_key, a.native_conversation_id, a.response_id,"
    " a.conversation_key, a.timestamp_utc, a.time_state, a.timestamp_provenance,"
    " a.model, a.model_enum, a.input_tokens, a.output_tokens, a.cache_write_tokens,"
    " a.cache_read_tokens, a.thinking_tokens, a.visible_output_tokens,"
    " a.lane_presence, a.lane_conflict, a.vector_state, a.origin, a.conflict,"
    " a.account_key, EXISTS (SELECT 1 FROM antigravity_observations o"
    "  JOIN antigravity_sources s ON s.source_id = o.source_id"
    "  JOIN antigravity_image_members m ON m.source_id = s.source_id"
    "   AND m.image_seq = s.current_image_seq AND m.observation_id = o.id"
    "  WHERE o.attempt_id = a.id AND s.present = 1)"
    " FROM antigravity_attempts a")


def format_bound(value: "dt.datetime | None") -> "str | None":
    """A datetime as the fixed-width microsecond UTC text the ledger stores,
    so range bounds compare as text (§6.4, §6.10)."""
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=dt.timezone.utc)
    return value.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def read_attempts(conn, selection: Selection, range_start=None, range_end=None,
                  *, resolved_only: bool = True) -> "tuple[AttemptRow, ...]":
    """The selection's attempts in ``[range_start, range_end]`` (inclusive,
    fixed-width UTC text), read in ``conn``'s snapshot."""
    if not selection.lineage_keys:
        return ()
    rows = []
    start, end = format_bound(range_start), format_bound(range_end)
    for chunk in _chunks(list(selection.lineage_keys)):
        marks = ",".join("?" * len(chunk))
        where = " WHERE a.lineage_root_key IN (" + marks + ")"
        params: list = list(chunk)
        if resolved_only:
            where += " AND a.time_state = 'resolved'"
        if start is not None:
            where += " AND a.timestamp_utc >= ?"
            params.append(start)
        if end is not None:
            where += " AND a.timestamp_utc <= ?"
            params.append(end)
        rows.extend(conn.execute(
            _ATTEMPT_SELECT + where + " ORDER BY a.timestamp_utc, a.lineage_root_key,"
            " a.native_conversation_id, a.response_id", params).fetchall())
    return tuple(AttemptRow(*row[:21], current_support=bool(row[21])) for row in rows)


@dataclasses.dataclass
class AntigravityRead:
    """One read: ``conn_snapshot`` holds an open read transaction in which
    ``selection`` and ``attempts`` were read; consumers compute coverage in
    the same snapshot, then ``close()``."""

    conn_snapshot: object
    selection: Selection
    attempts: "tuple[AttemptRow, ...]"
    sync: "AntigravitySyncResult | None"
    discovery: Discovery

    def close(self) -> None:
        conn = self.conn_snapshot
        try:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
        finally:
            conn.close()


def get_antigravity_entries(range_start, range_end, *, skip_sync: bool = False,
                            discovery: "Discovery | None" = None) -> AntigravityRead:
    """Open the cache through the normal opener, sync inline unless
    ``skip_sync``, then read the selection and its in-range attempts in one
    read snapshot. The inline sync is a read-path sync: its lock wait is
    bounded by ``READ_PATH_LOCK_WAIT_S`` (§6.7). Raises
    ``AntigravityUnavailable`` when 059 is not admitted."""
    import _cctally_cache
    import _cctally_db
    discovery = discovery or default_discovery()
    conn = _cctally_cache.open_cache_db()
    try:
        if not _cctally_db.accounting_admits_antigravity(conn):
            raise AntigravityUnavailable(
                "Antigravity accounting is unavailable until migration"
                " 059_antigravity_accounting is applied")
        result = None
        if not skip_sync:
            result = sync_antigravity_cache(conn, discovery=discovery,
                                            lock_wait_s=READ_PATH_LOCK_WAIT_S)
        conn.execute("BEGIN DEFERRED")
        selection = resolve_selection(conn, discovery)
        attempts = read_attempts(conn, selection, range_start, range_end)
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        conn.close()
        raise
    return AntigravityRead(conn, selection, attempts, result, discovery)
