"""Owner side of the incremental accounting read models (#862 §5.1, §5.5, §5.6).

Owner-only, ``process`` authority: every function here writes ``cache.db``
and is called by an owner thread (the dashboard and TUI tick, explicit
``cache-sync``) or by a cache writer's bounded maintenance step
(``prune_feed`` from ``sync_cache``/``sync_codex_cache``). Dashboard requests
never call into this module (``_ROUTE_CEILINGS`` unchanged).

What lives here:

* **The owner phase** (``arm_owner_phase``): once ``user_version >= 54`` is
  committed it arms the feed in one transaction together with each provider's
  readiness from its completion evidence and fresh epochs (readiness must be
  decided atomically with arming, or a clear between the two would be
  missed), then seeds every unseeded debug count in its own transaction
  (lock hold recorded) and schedules one ``bootstrap_pending`` generation per
  ready provider.
* **The consumer fence** (``fence``): spec §5.1's compare-and-set statement,
  verbatim, plus the live store incarnation as ``_cctally_store_access`` reads
  it (``cache_meta.cache_incarnation_id``). Every projector transaction (apply,
  page, stage, promote, collect-adjacent renewals) begins with it; its
  positions and the transaction's work commit together, so a lost response
  before or after a commit can never apply twice: the next fence fails and the
  projector re-reads the durable positions (``enrol``).
* **Enrolment** (``enrol``): resumes a valid consumer under a new lease token
  or, for one whose epoch, incarnation, kernel or format differs, whose
  position fell below the floor or that a cutoff marked
  ``rebuild_required``, re-enrols it in one fenced transaction that records the
  current epoch and incarnation, sets its pruning position to the head and
  starts a new shadow generation. It never touches a generation's
  ``applied_seq``.
* **The projector** (``run_projector``, ``drain_through``), **bootstrap**
  (``bootstrap_step``), **versioned multi-transaction application** with O(1)
  promotion by ``applied_seq``, **pruning and the cutoff** (``prune_feed``),
  **generation leases, retirement and collection** (§5.6), **frozen
  publication persistence** and the **owner-phase fallback capture**
  (``owner_phase_capture``, §5.5 step 2) under all four ``TxBudget`` limits.

The applier seam (``ProjectionApplier``)
----------------------------------------

Projection maintenance (applying events to the §5.2 tables) is not here: it
is the applier's job (T6). This module owns sequencing, fencing, budgets,
fences and generation state, and calls the applier for the table writes:

* ``apply_events(conn, provider, events, *, version_at)`` applies decoded
  ``FeedEvent``\\ s in order. ``version_at=None`` writes rows in place (the
  caller is inside one fenced transaction whose positions advance to the
  last event); an integer ``T`` writes versions (``v_from = T``, the version it
  replaces closed with ``v_to = T``; an open staged version, ``v_from`` above
  the generation's ``applied_seq``, is updated in place, so later folds join
  the same open versions). Each event carries ``apply_old``/``apply_new``:
  a side whose flag is False is already reflected by a bootstrap page or a
  scope recomputation and must not be retracted or installed. When a side's
  scope needs a recomputation that one transaction cannot hold, the applier
  applies everything else, applies nothing for that scope and lists it in
  ``ApplyStats.scopes_pending``; an in-place caller then rolls the
  transaction back and reruns the batch as a versioned application.
* ``bootstrap_page(conn, provider, relation, lo_id, hi_id, *, generation_id)``
  reads the base rows of ``relation`` with ids in ``[lo_id, hi_id]``, joined
  with their metadata, and installs their contributions in the shadow
  ``generation_id``, all on ``conn`` in one snapshot: the caller's
  transaction (which records the page fence beside it), or, for an applier
  with ``page_tables``, the page's preparation snapshot (below).
* ``recompute_scope_chunk(conn, provider, scope_kind, scope_key, lo_id, hi_id,
  *, version_at)`` retracts scope ``(scope_kind, scope_key)``'s contributions
  of the entries with ids in ``[lo_id, hi_id]`` and recomputes them from base
  rows (versions at ``version_at``; in place on a shadow).
* ``applying_generation()`` (this module) names the generation every applier
  call writes; ``apply_events`` and ``recompute_scope_chunk`` read it there.
* ``event_scopes(provider, event)`` returns ``(old_scopes, new_scopes)``, the
  ``ScopeRef``\\ s each side of an event belongs to, so the per-side replay rule
  can judge each side against the fences of its own scopes.

Optional: ``bootstrap_relations(provider)`` (default: the provider's entry
table), ``collect_versions(conn, provider, generation_id, through_seq, *,
limit) -> int`` (superseded versions, ``v_to <= through_seq``, deleted in a
bounded batch; called by ``collect_step``) and ``page_tables``, the keyed
tables ``bootstrap_page`` writes: with it, each page is prepared outside the
writer lock on a read-only snapshot whose writes to those tables go to a
page-local pending map, and installed by one autocommit statement whose
generated TEMP trigger writes the page, its fence and its position inside
one ``sqlite3_step`` (§1 F1.6 and #1175, the comment above
``PAGE_INSTALL_CHUNK_ROWS``); without it, the page runs inside its
transaction. ``register_applier`` installs the process's applier;
without one, ``run_projector`` reports ``no_applier`` and changes nothing,
so no generation is ever promoted with empty projections.
"""
from __future__ import annotations

import contextlib
import contextvars
import dataclasses
import datetime as dt
import functools
import hashlib
import itertools
import json
import math
import os
import re
import sqlite3
import threading
import time
import urllib.parse
import uuid
from dataclasses import dataclass, field
from typing import (Any, Callable, Mapping, NamedTuple, Protocol, Sequence,
                    runtime_checkable)

import _cctally_db as db
import _lib_cpu_pacer
from _lib_read_models import KERNEL_VERSION, PROJECTION_FORMAT


#: #1144 S1 §6.12: the provider work set of every legacy owner path (the
#: dashboard owner phase and its scheduling, the projector rotation, the
#: owed-prune rotation, lease maintenance and collection). Antigravity's
#: projection is serviced only by ``antigravity_owner_step``; the store's
#: admitted provider set (``admitted_providers``) is a separate input, never
#: a work set.
TICK_PROVIDERS = ("claude", "codex")
#: The legacy name of ``TICK_PROVIDERS``.
PROVIDERS = TICK_PROVIDERS
ANTIGRAVITY = "antigravity"
#: Projector consumer and generation leases (spec §5.1, §5.6): ten minutes,
#: renewed when half expired.
LEASE_SECONDS = 600
#: Feed cutoff (spec §5.1): retained events or ``captured_at`` age.
FEED_CUTOFF_EVENTS = 131_072
FEED_CUTOFF_SECONDS = 7 * 24 * 3600
#: #1271: an ordinary release waits until this many events, or the age of the
#: oldest one, can be released, so that not every sync writes for it.
FEED_RELEASE_EVENTS = 256
FEED_RELEASE_SECONDS = 600
SPEED_POLICY_VERSION = 2
#: Orders succession between producers of one store (§5.6).
PRODUCER_VERSION = f"read-models/{PROJECTION_FORMAT}.{KERNEL_VERSION}"
#: Each provider's entry relation, the default bootstrap relation.
ENTRY_RELATIONS = {"claude": "session_entries",
                   "codex": "codex_session_entries",
                   "antigravity": "antigravity_attempts"}
#: Base-row ids per bootstrap page and per scope-recomputation chunk; at most
#: this many rows, so one page fits the D4 row budget.
PAGE_IDS = 512
#: #862 M1 D2: a bootstrap page holds a number of base ROWS (not an id span)
#: that adapts to the lock hold its last page measured, so each page
#: transaction (its trigger and dependent writes included) stays inside the D4
#: milliseconds. At full size the 512-id pages measured holds up to
#: 159-173 ms (Claude) and 86 ms (Codex), and since the ids are sparse (550k
#: Claude rows over ~10M ids) most of the 19,708 pages were empty while a
#: dense one cost ~0.34 ms a row: a cost per id cannot size the next page,
#: a cost per row can. The page's upper id is the ``width``-th row's id. The
#: first page of a relation is ``PAGE_START_ROWS`` rows, a page at most
#: doubles its width, and the width aims at ``PAGE_TARGET_FRACTION`` of the
#: budget, leaving the rest for a dearer page than the one measured: in the
#: full-size dashboard, aiming at half the budget let 16 of 1,953 pages run
#: to 50-57 ms (a page up to 2.3 times its predecessor's cost per row, and
#: the dashboard's other threads contend for the interpreter while a page
#: holds the lock). Never more than ``PAGE_IDS`` rows (the D4 row budget).
PAGE_START_ROWS = 16
PAGE_TARGET_FRACTION = 0.35
#: #862 §1 F3.1: a split page's width aims at this fraction of D4's
#: dependent-write and operand-byte bounds at the rate its predecessor wrote
#: them. Aimed at the bound itself, a page's ordinary variation in writes per
#: row put a third of the offline current-size pages over it (974 of 3,105
#: Claude steps prepared twice), and each such page's first preparation was
#: thrown away.
PAGE_BOUND_HEADROOM = 0.8
#: #862 fix round 2 (D-TC1 Q1): the first page after an owner-thread gap runs
#: the same work per row 2.36 times more slowly (macOS resumes the thread on
#: an efficiency core, or on a performance core still at about 2.3 GHz), so
#: the width the controller grew from the fast pages before the gap overran
#: D4: 96-99 % of the 50-255 ms pages were that page. A page that follows a
#: gap longer than ``PAGE_GAP_SECONDS`` since the relation's previous page
#: ended is ``PAGE_POST_GAP_FRACTION`` of the width (at least
#: ``PAGE_START_ROWS``, never wider than the width), and its hold does not
#: feed the width: the next page, back at the ordinary rate, gets the width
#: an ordinary measurement gave.
#:
#: The threshold: in D-TC1 every gap bin under 200 ms ran at the ordinary
#: rate (41-57 us an id), while the CPU pacer's pauses (``pace()``, p50
#: 251 ms, p95 252.6 ms), the owner admission's waits (p50 105 ms) and the
#: tick starts (500 ms and more) were followed by the slow page (95-111 us
#: an id). 100 ms is half the shortest slow gap and above every ordinary one.
#:
#: The fraction: the post-pause page ran 2.36 times slower in the dashboard
#: (8.49 M instructions per held ms against 20.0 M) and 2.69 times offline
#: (7.46 M against 20.1 M). A third of the width holds 0.79 and 0.90 of the
#: ordinary page's time, so the slow page stays within the target the
#: ordinary pages aim at, with the margin that target already leaves.
PAGE_GAP_SECONDS = 0.1
PAGE_POST_GAP_FRACTION = 1 / 3
#: Per ``(store, generation, relation)``: the next bootstrap page's width in
#: rows. Process-local (a restarted owner starts again at
#: ``PAGE_START_ROWS``) and dropped once the generation's page phase ends.
_PAGE_WIDTHS: "dict[tuple[str, int, str], int]" = {}
#: Per the same key: the monotonic time the relation's last page committed
#: (D-TC1: the gap since then decides a post-gap page); dropped with the
#: widths.
_PAGE_ENDS: "dict[tuple[str, int, str], float]" = {}
#: FIX13 (§1 F1.6; M-FULL3 finding (b)): per the same key, the measured cost
#: per row (milliseconds) of the relation's last installed split page: its
#: preparation and installation (the ``page_ms`` the width is sized from)
#: over its width. A page's predicted cost is this times its width; a page
#: prepared after a gap records none (its time says nothing about the
#: ordinary rate). Dropped with the widths.
_PAGE_ROW_MS: "dict[tuple[str, int, str], float]" = {}
#: FIX13: per store, the ``tick_deadline`` of the tick in which a split page
#: last started a preparation. A page whose tick shows none is alone in it
#: and is always admitted, so the admission rule cannot stall bootstrap.
_PAGE_TICKS: "dict[str, float]" = {}
#: The upper bound of the tail fence (ids above a relation's upper key).
_TAIL_HI = (1 << 62)
_FENCE_KEY_SEP = "\x1f"


# ── budgets, events, applier ────────────────────────────────────────────────

@dataclass(frozen=True)
class TxBudget:
    """D4 per-transaction limits (spec §4 D4, §5.5): feed rows, decoded
    operand bytes and elapsed milliseconds (dependent writes are bounded by
    ``max_rows`` too). ``max_events`` (None: ``max_rows``) is how many feed
    rows a batch starts with: an event writes more than one row, and a batch
    over a limit is rolled back and done again in halves."""

    max_rows: int = 512
    max_bytes: int = 1 << 20
    max_ms: float = 50.0
    max_events: "int | None" = None


#: #945 A3: the limits of an explicit ``cache-sync``'s drain. Its steps write
#: a page of many indexes once for 2,048 events and not once for 256, which
#: was a tenth of what a moved Codex home wrote. Only this command waits for
#: it; an owner tick of the dashboard keeps ``TxBudget()``.
CACHE_SYNC_TX_BUDGET = TxBudget(max_rows=8192, max_bytes=16 << 20,
                                max_ms=250.0, max_events=2048)


class ScopeRef(NamedTuple):
    """One recomputation scope: a kind (path, conversation, root, ...) and
    its key, both opaque to this module."""

    kind: str
    key: str


@dataclass(frozen=True)
class FeedEvent:
    """One decoded ``accounting_change_feed`` row.

    ``old``/``new`` map operand names (``ACCOUNTING_FED_TABLES[...].operands``)
    to the stored values, bit-exactly; an absent image is None. ``row_id`` is
    the new image's rowid, ``old_row_id`` the old one's. ``apply_old`` and
    ``apply_new`` are the per-side replay verdicts (§5.6).
    """

    seq: int
    provider: str
    source_table: str
    op: str
    row_id: "int | None"
    old_row_id: "int | None"
    captured_at: "str | None"
    old: "Mapping[str, Any] | None"
    new: "Mapping[str, Any] | None"
    apply_old: bool = True
    apply_new: bool = True

    @property
    def decoded_bytes(self) -> int:
        """Operand bytes this event decodes to (the D4 byte budget)."""
        total = 64
        for image in (self.old, self.new):
            if image:
                for value in image.values():
                    if isinstance(value, (str, bytes)):
                        total += len(value)
                    else:
                        total += 8
        return total


@dataclass(frozen=True)
class ApplyStats:
    """What one applier call did: rows written (the dependent-writes
    budget), bytes read, and any scopes it could not apply in place."""

    rows_written: int = 0
    bytes_read: int = 0
    scopes_pending: "tuple[ScopeRef, ...]" = ()


@runtime_checkable
class ProjectionApplier(Protocol):
    """The projection-maintenance seam (module docstring)."""

    def apply_events(self, conn, provider: str, events: Sequence[FeedEvent],
                     *, version_at: "int | None") -> ApplyStats: ...

    def bootstrap_page(self, conn, provider: str, relation: str, lo_id: int,
                       hi_id: int, *, generation_id: int) -> ApplyStats: ...

    def recompute_scope_chunk(self, conn, provider: str, scope_kind: str,
                              scope_key: Any, lo_id: int, hi_id: int, *,
                              version_at: "int | None") -> ApplyStats: ...

    def event_scopes(self, provider: str, event: FeedEvent
                     ) -> "tuple[Sequence[ScopeRef], Sequence[ScopeRef]]": ...


DEFAULT_APPLIER: "ProjectionApplier | None" = None

_APPLYING: "contextvars.ContextVar[int | None]" = contextvars.ContextVar(
    "read_model_applying_generation", default=None)


def applying_generation() -> "int | None":
    """The generation an applier call writes (set around every call): the
    ruled ``apply_events``/``recompute_scope_chunk`` signatures carry no
    generation, so the applier reads it here."""
    return _APPLYING.get()


@contextlib.contextmanager
def _applying(generation_id: int):
    token = _APPLYING.set(int(generation_id))
    try:
        yield
    finally:
        _APPLYING.reset(token)


def register_applier(applier: "ProjectionApplier | None") -> None:
    """Install (or, with None, remove) this process's applier."""
    global DEFAULT_APPLIER
    DEFAULT_APPLIER = applier


def _named_operands() -> "dict[str, tuple[str, ...]]":
    out = {table.table: table.operands for table in db.ACCOUNTING_FED_TABLES}
    # The guarded triggers' rows (``_rm_guarded_triggers``).
    out["codex_alias_winner"] = ("source_root_key", "native_id", "alias")
    out["codex_cursor_facts"] = ("basename", "path", "last_byte_offset")
    return out


_OPERANDS = _named_operands()
_FEED_COLUMNS = (
    "seq, provider, source_table, op, row_id, old_row_id, captured_at, "
    + ", ".join(f"o{i}, n{i}" for i in range(db.ACCOUNTING_FEED_OPERAND_SLOTS)))


def decode_event(row: Sequence[Any]) -> FeedEvent:
    """A feed row (``_FEED_COLUMNS`` order) decoded through
    ``ACCOUNTING_FED_TABLES``."""
    seq, provider, source_table, op, row_id, old_row_id, captured_at = row[:7]
    slots = row[7:]
    olds = slots[0::2]
    news = slots[1::2]
    names = _OPERANDS.get(source_table, ())
    entry = any(t.table == source_table and t.kind == "entry"
                for t in db.ACCOUNTING_FED_TABLES)
    if op == "full":
        has_old = has_new = False
    elif entry or op != "scope":
        has_new = op in ("insert", "update")
        has_old = op in ("delete", "update")
    else:
        has_new = any(v is not None for v in news[:len(names)])
        has_old = any(v is not None for v in olds[:len(names)])
    old = dict(zip(names, olds)) if has_old else None
    new = dict(zip(names, news)) if has_new else None
    return FeedEvent(int(seq), provider, source_table, op, row_id, old_row_id,
                     captured_at, old, new)


# ── clock, identity, small reads ────────────────────────────────────────────

def _now(now: "float | None") -> float:
    return time.time() if now is None else float(now)


def _iso(epoch: float) -> str:
    """The feed's own timestamp spelling (``strftime('%Y-%m-%dT%H:%M:%fZ')``),
    so text comparisons with ``captured_at`` and lease times are exact."""
    moment = dt.datetime.fromtimestamp(epoch, tz=dt.timezone.utc)
    return (moment.strftime("%Y-%m-%dT%H:%M:%S")
            + f".{moment.microsecond // 1000:03d}Z")


_PROCESS_HOLDER: "str | None" = None


def process_holder() -> str:
    """``<pid>:<process start identity>`` of this process (§5.6), computed
    once per process (the start identity may spawn ``ps``)."""
    global _PROCESS_HOLDER
    pid = os.getpid()
    if _PROCESS_HOLDER is None or not _PROCESS_HOLDER.startswith(f"{pid}:"):
        start = db._process_start_identity(pid) or "unknown"
        _PROCESS_HOLDER = f"{pid}:{start}"
    return _PROCESS_HOLDER


def _split_holder(holder: "str | None") -> "tuple[int | None, str | None]":
    if not holder or ":" not in holder:
        return None, None
    pid_text, start = holder.split(":", 1)
    try:
        return int(pid_text), start
    except ValueError:
        return None, None


def holder_alive(holder: "str | None") -> bool:
    """A holder is live while its pid runs with the same start identity."""
    if holder == process_holder():
        return True
    pid, start = _split_holder(holder)
    if pid is None or not db._pid_is_alive(pid):
        return False
    if start and start != "unknown":
        actual = db._process_start_identity(pid)
        if actual is not None and actual != start:
            return False
    return True


def pricing_digest(provider: str) -> str:
    """The provider's pricing digest (§5.7): Codex is
    ``codex_pricing_identity``; Claude hashes its cards, tier threshold,
    1-hour cache-write multiplier and fast multipliers, and the quota
    model's coefficient eras (bounds and token-class weights), which the
    calibration's weighted-units lanes are priced with (kernel 2): an era
    edit reprices exactly as a card edit does."""
    import _lib_pricing
    if provider == "codex":
        return _lib_pricing.live_codex_pricing_identity()
    if provider == "antigravity":
        # #1144 S1 §6.9.1: Antigravity's own accounting identity, never a
        # borrowed Claude digest.
        return _lib_pricing.antigravity_accounting_identity()
    import _lib_quota_model
    snapshot = _lib_pricing.current_pricing_snapshot()
    payload = {
        "claude_pricing": snapshot.claude_pricing,
        "tier_threshold": snapshot.tier_thresholds.get("claude"),
        "cache_write_1h_multiplier": snapshot.cache_write_1h_multiplier,
        "fast_multipliers": snapshot.fast_multipliers.get("claude"),
        "quota_coefficient_eras": [
            (era.id, era.start.isoformat(),
             None if era.end is None else era.end.isoformat(),
             [list(weight) for weight in era.weights])
            for era in _lib_quota_model.COEFFICIENT_ERAS],
    }
    return hashlib.sha256(json.dumps(
        payload, sort_keys=True, separators=(",", ":"), default=str,
    ).encode("utf-8")).hexdigest()[:16]


def consumer_name(provider: str, digest: str) -> str:
    return (f"projector:{provider}:{PROJECTION_FORMAT}:{KERNEL_VERSION}:"
            f"{digest}")


def store_incarnation(conn) -> "str | None":
    """The store's authoritative incarnation, read exactly as
    ``_cctally_store_access._read_store`` reads it."""
    row = conn.execute(
        "SELECT value FROM cache_meta WHERE key = 'cache_incarnation_id'"
    ).fetchone()
    return None if row is None else row[0]


def _store_identity(conn) -> str:
    for _seq, name, path in conn.execute("PRAGMA database_list"):
        if name == "main":
            return str(path or ":memory:")
    return ":memory:"


def _user_version(conn) -> int:
    return int(conn.execute("PRAGMA user_version").fetchone()[0])


def _migration_index() -> int:
    for index, migration in enumerate(db._CACHE_MIGRATIONS, start=1):
        if migration.name == db.ACCOUNTING_READ_MODELS_MIGRATION:
            return index
    raise RuntimeError("054 is not registered")


def _marker_present(conn) -> bool:
    try:
        return conn.execute(
            "SELECT 1 FROM schema_migrations WHERE name = ?",
            (db.ACCOUNTING_READ_MODELS_MIGRATION,)).fetchone() is not None
    except sqlite3.OperationalError:
        return False


def _feed_state(conn, provider: str) -> "tuple[str, int, int] | None":
    row = conn.execute(
        "SELECT feed_epoch, head_seq, floor_seq FROM accounting_feed_state"
        " WHERE provider = ?", (provider,)).fetchone()
    return None if row is None else (row[0], int(row[1]), int(row[2]))


def feed_head(conn, provider: str) -> int:
    state = _feed_state(conn, provider)
    return 0 if state is None else state[1]


def _servability(conn, provider: str) -> "str | None":
    """None when a projector may run for ``provider``; else the reason."""
    if not db.accounting_feed_armed(conn):
        return "disarmed"
    readiness = db.accounting_provider_readiness(conn, provider)
    if readiness is None:
        return "disarmed"
    if readiness[0] != "ready":
        return "rebuilding"
    return None


def _begin(conn) -> None:
    if conn.in_transaction:
        raise RuntimeError("read-model owner transaction opened inside "
                           "another transaction")
    # #862 fix round 2 (D-TC1 Q2): every owner write connection owns its
    # checkpoints before its first write. ``owner_tick``'s fresh connection
    # ran the owner phase and the leases before ``run_projector`` armed it,
    # so those commits kept SQLite's automatic checkpoint, which copied the
    # backlog other writers left inside the committing statement, under the
    # writer lock (U7j: 84,736 frames, a 3,513 ms commit). Idempotent: one
    # pragma read once armed.
    _arm_wal_checkpoints(conn)
    conn.execute("BEGIN IMMEDIATE")


def _commit(conn) -> None:
    """Commit an owner transaction opened by ``_begin`` and report its frames
    to the writer-owned checkpoint policy, whose size trigger then bounds the
    WAL after the commit returns, outside the writer lock (as ``_Tx`` does
    for the projector's transactions)."""
    conn.commit()
    _wal_after_commit(conn)


def _commit_timed(conn, acquired: float, holds: "dict[str, float]",
                  wal: "dict[str, float]", step: str) -> None:
    """``_commit`` for an owner-phase step whose writer lock was acquired at
    ``acquired`` (``time.monotonic()`` right after ``_begin``): the step's
    hold, acquisition through commit, goes to ``holds`` and the post-commit
    WAL work to ``wal``, apart (§1 F2.1)."""
    conn.commit()
    committed = time.monotonic()
    holds[step] = (committed - acquired) * 1000.0
    _wal_after_commit(conn)
    wal[step] = (time.monotonic() - committed) * 1000.0


def _rollback(conn) -> None:
    try:
        if conn.in_transaction:
            conn.rollback()
    except sqlite3.Error:
        pass


def _is_lock_error(exc: BaseException) -> bool:
    text = str(exc).lower()
    return "locked" in text or "busy" in text


#: Seconds between two identical diagnostic lines of one process (op,
#: outcome, exception class): a store contended for minutes must not write
#: four lines a second.
DIAGNOSTIC_INTERVAL_SECONDS = 60.0
_DIAG_LAST: "dict[tuple[str, str, str], float]" = {}


def _diagnostic(op: str, outcome: str, *, provider: "str | None" = None,
                detail: str = "", exc: "BaseException | None" = None) -> None:
    """One durable line in the diagnostic log (``hook-tick.log``), never on
    stdout or stderr: the owner threads run under a live TUI or dashboard,
    and ``cache-sync``'s output stays byte-identical. ``detail`` carries the
    caller's own ``k=v`` fragments; anything from an exception goes through
    the log's privacy scrub. Rate-limited per process; never raises."""
    try:
        key = (op, outcome, "" if exc is None else type(exc).__name__)
        moment = time.monotonic()
        last = _DIAG_LAST.get(key)
        if last is not None and moment - last < DIAGNOSTIC_INTERVAL_SECONDS:
            return
        _DIAG_LAST[key] = moment
        from _cctally_record import (
            _hook_log_error_detail, _hook_log_safe_free_text,
            _hook_tick_log_line, _hook_tick_log_rotate_if_needed,
        )
        parts = [_iso(time.time())]
        if provider:
            parts.append(f"provider={provider}")
        parts += [f"op={op}", f"result={outcome}"]
        if detail:
            parts.append(detail)
        if exc is not None:
            safe = _hook_log_safe_free_text(_hook_log_error_detail(exc))
            if safe:
                parts.append(f"error={safe}")
        _hook_tick_log_line(" ".join(parts))
        _hook_tick_log_rotate_if_needed()
    except Exception:
        pass


def _clear_leaked_writer_rows(conn) -> int:
    """Delete a writer marker or suppression row a fresh transaction can see.

    Both rows are transaction-local by protocol; one that is visible here was
    committed by a writer that failed between its insert and its delete, and
    would otherwise disable the conservative fence (or the feed) for good.
    One atomic statement or the caller's write transaction (#1152: pruning
    runs its own guarded cleanup statement, ``_PRUNE_LEAKED_SQL``)."""
    cursor = conn.execute(
        "DELETE FROM cache_meta WHERE key IN (?, ?)",
        (db.ACCOUNTING_WRITER_MARKER_KEY, db.ACCOUNTING_FEED_SUPPRESS_KEY))
    return max(0, int(cursor.rowcount))


def _leaked_writer_rows(conn) -> bool:
    return conn.execute(
        "SELECT 1 FROM cache_meta WHERE key IN (?, ?) LIMIT 1",
        (db.ACCOUNTING_WRITER_MARKER_KEY,
         db.ACCOUNTING_FEED_SUPPRESS_KEY)).fetchone() is not None


# ── the owner phase (§5.1, §5.10, §5.13) ─────────────────────────────────────

@dataclass(frozen=True)
class ArmReport:
    """What one owner phase did. ``lock_holds_ms`` names each step's write
    transaction (``arm``, ``seed:<count key>``, ``schedule``) and its hold,
    from the writer lock's acquisition through the commit (§1 F1.6, F2.1).
    ``post_commit_wal_ms`` is, per step, the WAL work its commit handed to
    the checkpoint policy (``_wal_after_commit``), which runs after the
    commit, outside the writer lock, and is not part of the hold (#862
    M-FULL2 finding (c): the hold used to include it, so a 3,480 ms
    size-triggered checkpoint was reported as a 3,513 ms arm hold)."""

    armed: bool
    newly_armed: bool = False
    readiness: "Mapping[str, str]" = field(default_factory=dict)
    seeded: "tuple[str, ...]" = ()
    scheduled: "Mapping[str, int]" = field(default_factory=dict)
    lock_holds_ms: "Mapping[str, float]" = field(default_factory=dict)
    reason: "str | None" = None
    post_commit_wal_ms: "Mapping[str, float]" = field(default_factory=dict)


def _completion_evidence(conn, provider: str) -> bool:
    if provider == ANTIGRAVITY:
        # #1144 S1 §6.12: the ledger reflects at least one complete inventory
        # under the live incarnation (a selection's own coverage is the
        # admission rule's, §6.0).
        return conn.execute(
            "SELECT 1 FROM antigravity_walks WHERE state = 'complete'"
            " AND cache_incarnation = ? LIMIT 1",
            (store_incarnation(conn) or "",)).fetchone() is not None
    if provider == "claude":
        keys = db.ACCOUNTING_CLAUDE_VERDICT_KEYS
    elif provider == "codex":
        keys = (db.ACCOUNTING_CODEX_COMPLETION_KEY,)
    else:
        raise ValueError(f"unknown read-model provider {provider!r}")
    marks = ", ".join("?" for _ in keys)
    return conn.execute(
        f"SELECT 1 FROM cache_meta WHERE key IN ({marks}) LIMIT 1",
        tuple(keys)).fetchone() is not None


def admitted_providers(conn) -> "tuple[str, ...]":
    """The providers the store admits (#1144 S1 §6.6.2): all three once
    ``accounting_admits_antigravity``, else Claude and Codex. What is armed
    and counted, never what an owner path works on."""
    return (db.ACCOUNTING_ALL_PROVIDERS if db.accounting_admits_antigravity(conn)
            else TICK_PROVIDERS)


def _count_sources(providers: "Sequence[str]" = TICK_PROVIDERS,
                   ) -> "list[tuple[str, str, str]]":
    out = []
    for table in db.ACCOUNTING_FED_TABLES:
        # #1144 S1: the Antigravity count is seeded only once Antigravity is
        # admitted; a legacy-shape store's two-provider CHECK refuses it.
        if table.count_key is None or table.provider not in providers:
            continue
        where = ""
        if table.image_filter is not None:
            where = " WHERE " + table.image_filter.format(img=table.table)
        out.append((table.count_key, table.provider,
                    f"SELECT COUNT(*) FROM {table.table}{where}"))
    return out


def _seed_alias_counts(conn) -> None:
    """Seed ``codex_alias_count`` inside the arming transaction: the scope
    triggers that maintain it fire only once armed, so seeding and arming
    together leave no window in which a write is counted against an empty
    table (ruling 1). Both seeds count exactly the aliases the triggers
    count (``_rm_alias_inc``: a root and a non-empty native id)."""
    conn.execute("DELETE FROM codex_alias_count")
    # No index serves ``(source_root_key, native_thread_id)``, so the thread
    # seed groups in Python over one streamed read (one entry per group)
    # instead of a GROUP BY temp B-tree over the whole table (#901 I1).
    threads: "dict[tuple[str, str], int]" = {}
    for key in conn.execute(
            "SELECT source_root_key, native_thread_id"
            " FROM codex_conversation_threads WHERE source_root_key IS NOT NULL"
            " AND native_thread_id IS NOT NULL AND native_thread_id != ''"):
        threads[key] = threads.get(key, 0) + 1
    conn.executemany(
        "INSERT INTO codex_alias_count (kind, root_key, native_id, n)"
        " VALUES ('thread', ?, ?, ?)",
        [(root, native, n) for (root, native), n in threads.items()])
    conn.execute(
        "INSERT INTO codex_alias_count (kind, root_key, native_id, n)"
        " SELECT 'file', source_root_key, last_native_thread_id, COUNT(*)"
        " FROM codex_session_files WHERE source_root_key IS NOT NULL"
        " AND last_native_thread_id IS NOT NULL"
        " AND last_native_thread_id != ''"
        " GROUP BY source_root_key, last_native_thread_id")


#: Snapshot attempts of one count seed before its locked fallback (#862
#: R3-E R1): the first and at most two retries.
SEED_SNAPSHOT_ATTEMPTS = 3

_SEED_UPSERT = (
    "INSERT INTO read_model_counts (count_key, provider, n, seeded,"
    " seeded_at) VALUES (?, ?, ?, 1, ?) ON CONFLICT(count_key) DO"
    " UPDATE SET n = excluded.n, seeded = 1,"
    " seeded_at = excluded.seeded_at")


def _count_seeded(conn, count_key: str) -> bool:
    row = conn.execute(
        "SELECT seeded FROM read_model_counts WHERE count_key = ?",
        (count_key,)).fetchone()
    return row is not None and row[0] == 1


def _seed_count(conn, count_key: str, provider: str, sql: str, *,
                stamp: str, holds: "dict[str, float]",
                wal: "dict[str, float]") -> bool:
    """Seed one unseeded count; False when another seeder already did.

    #862 R3-E R1: the count is scanned outside the writer lock. A deferred
    transaction checks ``seeded`` and counts in one read snapshot; the
    upsert then upgrades it to a write, which SQLite grants only while no
    connection has committed since that snapshot (``SQLITE_BUSY_SNAPSHOT``
    otherwise), so the count stays exact against the ``seeded = 1``
    triggers. The hold runs from the upgrade. The attempt runs with no busy
    handler (a busy writer fails it at once, never waits inside it); a
    failed attempt rolls back and retries, and after
    ``SEED_SNAPSHOT_ATTEMPTS`` the count is taken under ``BEGIN IMMEDIATE``,
    as before, its scan warm by then. A cold full-size scan held the lock
    1.4 s there (U7P), against F3.2's count-seed bound of under 1 s."""
    for _attempt in range(SEED_SNAPSHOT_ATTEMPTS):
        if conn.in_transaction:
            raise RuntimeError("read-model owner transaction opened inside "
                               "another transaction")
        _arm_wal_checkpoints(conn)
        previous = conn.execute("PRAGMA busy_timeout").fetchone()[0]
        conn.execute("PRAGMA busy_timeout = 0")
        restored = False
        try:
            try:
                conn.execute("BEGIN")
                if _count_seeded(conn, count_key):
                    _rollback(conn)
                    return False
                n = int(conn.execute(sql).fetchone()[0])
                acquired = time.monotonic()
                conn.execute(_SEED_UPSERT, (count_key, provider, n, stamp))
            except sqlite3.OperationalError as exc:
                _rollback(conn)
                if not _is_lock_error(exc):
                    raise
                continue
            except BaseException:
                _rollback(conn)
                raise
            conn.execute(f"PRAGMA busy_timeout = {int(previous)}")
            restored = True
            try:
                _commit_timed(conn, acquired, holds, wal, f"seed:{count_key}")
            except BaseException:
                _rollback(conn)
                raise
            return True
        finally:
            if not restored:
                conn.execute(f"PRAGMA busy_timeout = {int(previous)}")
    _begin(conn)
    acquired = time.monotonic()
    try:
        if _count_seeded(conn, count_key):
            _rollback(conn)
            return False
        n = int(conn.execute(sql).fetchone()[0])
        conn.execute(_SEED_UPSERT, (count_key, provider, n, stamp))
        _commit_timed(conn, acquired, holds, wal, f"seed:{count_key}")
    except BaseException:
        _rollback(conn)
        raise
    return True


def _missing_054_objects(conn) -> "set[str]":
    """054 tables, indexes and triggers absent from the store (one indexed
    ``sqlite_master`` read): the frozen 054 inventory plus the objects of the
    store's recorded ``accounting_shape`` (#1144 S1 spec §6.6.2), so a later
    provider's triggers never make a legacy store look incomplete."""
    names = list(dict.fromkeys((
        *db._054_OBJECT_NAMES,
        *db.accounting_read_model_object_names(db.accounting_shape(conn)))))
    marks = ", ".join("?" for _ in names)
    present = {row[0] for row in conn.execute(
        f"SELECT name FROM sqlite_master WHERE name IN ({marks})", names)}
    return set(names) - present


def _failure_current(conn, provider: str, digest: str) -> bool:
    """Whether this binary's consumer recorded a persistent applier failure
    under the provider's current rebuild token (the compatibility key: token,
    digest through the consumer name, format and kernel). A new token, digest
    or kernel clears it."""
    row = conn.execute(
        "SELECT failed_token, format, kernel_version"
        " FROM accounting_feed_consumers WHERE name = ?",
        (consumer_name(provider, digest),)).fetchone()
    if row is None or row[0] is None:
        return False
    state = db.accounting_provider_readiness(conn, provider)
    return (state is not None and row[0] == state[1]
            and int(row[1]) == PROJECTION_FORMAT
            and int(row[2]) == KERNEL_VERSION)


def _arm_provider_rows(conn, provider: str, stamp: str) -> str:
    """Insert (or reset) one provider's readiness and feed rows inside the
    caller's write transaction; returns its readiness. The floor starts at
    the shared feed's head, under a fresh epoch."""
    ready = _completion_evidence(conn, provider)
    state = "ready" if ready else "rebuilding"
    conn.execute(
        "INSERT INTO accounting_provider_state (provider, state,"
        " rebuild_token, rebuild_origin, changed_at)"
        " VALUES (?, ?, ?, ?, ?) ON CONFLICT(provider) DO UPDATE"
        " SET state = excluded.state,"
        " rebuild_token = excluded.rebuild_token,"
        " rebuild_origin = excluded.rebuild_origin,"
        " changed_at = excluded.changed_at",
        (provider, state, uuid.uuid4().hex,
         None if ready else "owner", stamp))
    # Nothing fed before arming can be trusted: the floor
    # starts at the head, under a fresh epoch.
    head = int(conn.execute(
        "SELECT COALESCE(MAX(seq), 0) FROM sqlite_sequence"
        " WHERE name = 'accounting_change_feed'"
    ).fetchone()[0])
    conn.execute(
        "INSERT INTO accounting_feed_state (provider, format,"
        " feed_epoch, head_seq, floor_seq, retraction_seq)"
        " VALUES (?, ?, ?, ?, ?, 0) ON CONFLICT(provider) DO"
        " UPDATE SET format = excluded.format,"
        " feed_epoch = excluded.feed_epoch,"
        " head_seq = excluded.head_seq,"
        " floor_seq = excluded.floor_seq",
        (provider, db.ACCOUNTING_FEED_FORMAT,
         uuid.uuid4().hex, head, head))
    return state


def _provider_armed(conn, provider: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM accounting_provider_state WHERE provider = ?",
        (provider,)).fetchone() is not None


def arm_provider(conn, provider: str, *, now: "float | None" = None) -> bool:
    """Arm one admitted provider an armed store lacks (#1144 S1 §6.7,
    §6.12): its readiness and feed rows in one transaction. False (no write)
    when the store is disarmed, the provider is not admitted or it is
    already armed. Takes no flock: the caller holds whatever its provider's
    write order requires."""
    if (not db.accounting_feed_armed(conn)
            or provider not in admitted_providers(conn)
            or _provider_armed(conn, provider)):
        return False
    _begin(conn)
    try:
        if (not db.accounting_feed_armed(conn)
                or _provider_armed(conn, provider)):
            _rollback(conn)
            return False
        _arm_provider_rows(conn, provider, _iso(_now(now)))
        _commit(conn)
    except BaseException:
        _rollback(conn)
        raise
    return True


def arm_owner_phase(conn, *, now: "float | None" = None,
                    providers: "Sequence[str]" = TICK_PROVIDERS) -> ArmReport:
    """The 054 owner phase (§5.13): arm, readiness, epochs, count seeds,
    bootstrap scheduling, each in its own bounded transaction.

    Arms only once ``user_version >= 54`` is committed and the 054 marker is
    present (the marker/version window stays disarmed). Arming, the readiness
    decision and the epochs share one transaction, so a clear or completion
    cannot slip between reading the evidence and arming. Idempotent: an armed
    store only reseeds unseeded counts and schedules missing bootstraps.
    Arms only a store holding every 054 object, redelivering missing ones
    first; never schedules a key whose applier failure stands.

    #1144 S1 §6.12: arming, readiness and the count seeds cover every
    provider the store admits (``admitted_providers``); scheduling covers
    only ``providers``, the caller's work set, so no legacy path ever
    schedules an Antigravity generation."""
    holds: "dict[str, float]" = {}
    wal: "dict[str, float]" = {}
    # D-TC1 Q2: armed before any write here, the objects' redelivery
    # included, and outside every measured hold (the first arm of a store
    # opens the process's keeper).
    _arm_wal_checkpoints(conn)
    if _user_version(conn) < _migration_index() or not _marker_present(conn):
        return ArmReport(armed=False, reason="schema")
    if _missing_054_objects(conn):
        # A crash between the dispatcher's stamp and its post-dispatch step
        # leaves a 054-stamped store without (part of) its objects: arming it
        # would leave the feed silent while projections looked servable.
        # Redeliver them first (atomic; tables keep their rows). #1144 S1
        # §6.6.2: through the post-dispatch delivery, so the store's recorded
        # shape is redelivered as it stands, and a fresh store stopped before
        # that delivery (its shape still legacy while 059 is stamped) reaches
        # the three-provider shape here, before anything is armed.
        db.deliver_accounting_shape(conn)
        if _missing_054_objects(conn):
            return ArmReport(armed=False, reason="objects")
    newly = False
    readiness: "dict[str, str]" = {}
    if not db.accounting_feed_armed(conn) or _leaked_writer_rows(conn):
        _begin(conn)
        acquired = time.monotonic()
        try:
            _clear_leaked_writer_rows(conn)
            if (_user_version(conn) >= _migration_index()
                    and _marker_present(conn)
                    and not db.accounting_feed_armed(conn)):
                db._ensure_store_incarnation_id(conn, "cache.db")
                stamp = _iso(_now(now))
                for provider in admitted_providers(conn):
                    readiness[provider] = _arm_provider_rows(
                        conn, provider, stamp)
                _seed_alias_counts(conn)
                conn.execute(
                    "INSERT INTO cache_meta(key, value) VALUES(?, ?)"
                    " ON CONFLICT(key) DO NOTHING",
                    (db.ACCOUNTING_FEED_ARMED_KEY, stamp))
                newly = True
            _commit_timed(conn, acquired, holds, wal, "arm")
        except BaseException:
            _rollback(conn)
            raise
    admitted = admitted_providers(conn)
    for provider in admitted:
        # An armed store missing an admitted provider (armed before it was
        # admitted): arm it in its own transaction.
        if provider not in readiness:
            arm_provider(conn, provider, now=now)
    if not readiness or set(readiness) != set(admitted):
        for provider in admitted:
            state = db.accounting_provider_readiness(conn, provider)
            readiness[provider] = state[0] if state else "disarmed"
    seeded = []
    for count_key, provider, sql in _count_sources(admitted):
        row = conn.execute(
            "SELECT seeded FROM read_model_counts WHERE count_key = ?",
            (count_key,)).fetchone()
        if row is not None and row[0] == 1:
            continue
        if _seed_count(conn, count_key, provider, sql,
                       stamp=_iso(_now(now)), holds=holds, wal=wal):
            seeded.append(count_key)
    scheduled: "dict[str, int]" = {}
    pending = [p for p in providers if readiness.get(p) == "ready"
               and _scheduled_generation(conn, p) is None
               and not _failure_current(conn, p, pricing_digest(p))]
    if pending:
        _begin(conn)
        acquired = time.monotonic()
        try:
            for provider in pending:
                if _scheduled_generation(conn, provider) is not None:
                    continue
                scheduled[provider] = _insert_generation(
                    conn, provider, pricing_digest(provider),
                    state="bootstrap_pending", now=now)
            _commit_timed(conn, acquired, holds, wal, "schedule")
        except BaseException:
            _rollback(conn)
            raise
    return ArmReport(armed=True, newly_armed=newly, readiness=readiness,
                     seeded=tuple(seeded), scheduled=scheduled,
                     lock_holds_ms=holds, post_commit_wal_ms=wal)


# ── generations ─────────────────────────────────────────────────────────────

_GEN_COLUMNS = ("generation, provider, projection_format, kernel_version,"
                " pricing_digest, store_incarnation, feed_epoch, target_seq,"
                " applied_seq, state, page_progress, parent_generation")


@dataclass(frozen=True)
class Generation:
    generation: int
    provider: str
    projection_format: int
    kernel_version: int
    pricing_digest: str
    store_incarnation: str
    feed_epoch: str
    target_seq: int
    applied_seq: int
    state: str
    progress: "dict[str, Any]"
    parent: "int | None"


def _generation_from(row) -> Generation:
    progress = {}
    if row[10]:
        try:
            progress = json.loads(row[10])
        except (TypeError, ValueError):
            progress = {}
    return Generation(int(row[0]), row[1], int(row[2]), int(row[3]), row[4],
                      row[5], row[6], int(row[7]), int(row[8]), row[9],
                      progress, row[11])


def load_generation(conn, generation_id: int) -> "Generation | None":
    return _load_generation_raw(conn, generation_id)[0]


def _load_generation_raw(conn, generation_id: int,
                         ) -> "tuple[Generation | None, str | None]":
    """``load_generation`` and the raw ``page_progress`` text of the same
    row read (the one-statement installer compares that text, never a
    re-serialization, #1175 §5.1)."""
    row = conn.execute(
        f"SELECT {_GEN_COLUMNS} FROM read_model_generations"
        " WHERE generation = ?", (generation_id,)).fetchone()
    if row is None:
        return None, None
    return _generation_from(row), row[10]


def active_generation(conn, provider: str, digest: "str | None" = None,
                      ) -> "Generation | None":
    """The active generation of this binary's pointer (incarnation, format,
    kernel, provider, digest)."""
    row = conn.execute(
        f"SELECT {_GEN_COLUMNS} FROM read_model_generations"
        " WHERE store_incarnation = ? AND projection_format = ?"
        " AND kernel_version = ? AND provider = ? AND pricing_digest = ?"
        " AND state = 'active'",
        (store_incarnation(conn), PROJECTION_FORMAT, KERNEL_VERSION, provider,
         digest or pricing_digest(provider))).fetchone()
    return None if row is None else _generation_from(row)


def serving_generation(conn, provider: str, digest: "str | None" = None,
                       ) -> "Generation | None":
    """The active generation a reader may serve now, or None.

    Served only while the feed is armed, the provider is ready, and the
    generation's epoch is the provider's current one with ``applied_seq`` at
    or above the floor: a generation a cutoff overtook, or one from before a
    rebuild, is never served at the new head while its successor builds."""
    if _servability(conn, provider) is not None:
        return None
    generation = active_generation(conn, provider, digest)
    state = _feed_state(conn, provider)
    if (generation is None or state is None
            or generation.feed_epoch != state[0]
            or generation.applied_seq < state[2]):
        return None
    return generation


def _scheduled_generation(conn, provider: str) -> "int | None":
    row = conn.execute(
        "SELECT generation FROM read_model_generations"
        " WHERE store_incarnation IS ? AND projection_format = ?"
        " AND kernel_version = ? AND provider = ? AND pricing_digest = ?"
        " AND state IN ('bootstrap_pending', 'building', 'active')"
        " ORDER BY generation DESC LIMIT 1",
        (store_incarnation(conn), PROJECTION_FORMAT, KERNEL_VERSION, provider,
         pricing_digest(provider))).fetchone()
    return None if row is None else int(row[0])


def _insert_generation(conn, provider: str, digest: str, *, state: str,
                       epoch: str = "", target_seq: int = 0,
                       progress: "dict | None" = None,
                       parent: "int | None" = None,
                       now: "float | None" = None) -> int:
    stamp = _iso(_now(now))
    cursor = conn.execute(
        "INSERT INTO read_model_generations (provider, projection_format,"
        " feed_format, kernel_version, pricing_digest, speed_policy_version,"
        " store_identity, store_incarnation, feed_epoch, producer_version,"
        " parent_generation, target_seq, applied_seq, state, page_progress,"
        " created_at, updated_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?)",
        (provider, PROJECTION_FORMAT, db.ACCOUNTING_FEED_FORMAT,
         KERNEL_VERSION, digest, SPEED_POLICY_VERSION, _store_identity(conn),
         store_incarnation(conn) or "", epoch, PRODUCER_VERSION, parent,
         target_seq, state, None if progress is None else json.dumps(progress),
         stamp, stamp))
    return int(cursor.lastrowid)


def _save_generation(conn, generation_id: int, *, now: "float | None" = None,
                     **changes: Any) -> None:
    columns = []
    values: "list[Any]" = []
    for name, value in changes.items():
        if name == "progress":
            columns.append("page_progress = ?")
            values.append(json.dumps(value))
        else:
            columns.append(f"{name} = ?")
            values.append(value)
    columns.append("updated_at = ?")
    values.append(_iso(_now(now)))
    conn.execute(
        f"UPDATE read_model_generations SET {', '.join(columns)}"
        " WHERE generation = ?", (*values, generation_id))


def target_generation(conn, f: "ConsumerFence") -> "Generation | None":
    """The generation a consumer maintains: its newest building or active
    generation under the consumer's epoch."""
    row = conn.execute(
        f"SELECT {_GEN_COLUMNS} FROM read_model_generations"
        " WHERE store_incarnation = ? AND projection_format = ?"
        " AND kernel_version = ? AND provider = ? AND pricing_digest = ?"
        " AND feed_epoch = ? AND state IN ('building', 'active')"
        " ORDER BY generation DESC LIMIT 1",
        (f.store_incarnation, f.format, f.kernel_version, f.provider,
         f.pricing_digest, f.feed_epoch)).fetchone()
    return None if row is None else _generation_from(row)


# ── the consumer fence (§5.1) ────────────────────────────────────────────────

@dataclass(frozen=True)
class ConsumerFence:
    """A projector consumer's lease and the positions its next transaction
    must find (``fence`` compares them all)."""

    name: str
    provider: str
    pricing_digest: str
    token: str
    holder: str
    format: int
    kernel_version: int
    store_incarnation: str
    feed_epoch: str
    acknowledged_seq: int
    staged_through_seq: int
    page_seq: int
    lease_until: str


class FenceRefused(Exception):
    """A projector cannot enrol (``reason``: ``disarmed``, ``rebuilding``,
    ``leased``, ``raced``, ``failed``)."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class _FenceLost(Exception):
    """The fence changed no row, or a commit's outcome is unknown: re-read
    the durable positions."""


class _PageYielded(Exception):
    """A split bootstrap page gives its step back with its progress
    untouched (§1 F1.6, FIX12): its preparation or install admission
    reached the tick's deadline (``late``), or its preparation failed on
    the store's own error below ``PAGE_PREPARE_ATTEMPTS``."""

    def __init__(self, why: str, *, prepare_ms: float = 0.0,
                 late: bool = False) -> None:
        super().__init__(why)
        self.prepare_ms = prepare_ms
        self.late = late


class _ApplyFailed(Exception):
    """The applier raised a non-SQLite exception on the smallest unit it can
    be given (one feed event, one bootstrap page, one scope chunk): retrying
    it reproduces the failure, so the generation is marked ``failed``."""

    def __init__(self, seq: "int | None", where: str, exc: BaseException):
        super().__init__(f"{where}: {type(exc).__name__}: {exc}")
        self.seq = seq
        self.where = where
        self.exc = exc


def _applier_error(exc: BaseException) -> bool:
    """An exception the applier raised itself (not the store's, not the
    protocol's own control flow)."""
    return (isinstance(exc, Exception)
            and not isinstance(exc, (sqlite3.Error, _FenceLost, _ApplyFailed,
                                     FenceRefused, _PageYielded,
                                     _InstallerInvariant)))


_FENCE_SQL = (
    "UPDATE accounting_feed_consumers SET lease_until = :new_until,"
    " acknowledged_seq = :new_ack, staged_through_seq = :new_staged,"
    " page_seq = :new_page"
    " WHERE name = :name AND lease_token = :token AND lease_until > :now"
    " AND state = 'live' AND format = :format AND kernel_version = :kernel"
    " AND store_incarnation = :incarnation AND feed_epoch = :epoch"
    " AND acknowledged_seq = :expected_ack"
    " AND staged_through_seq = :expected_staged"
    " AND page_seq = :expected_page"
    " AND :epoch = (SELECT feed_epoch FROM accounting_feed_state"
    " WHERE provider = :provider)"
    " AND (SELECT state FROM accounting_provider_state"
    " WHERE provider = :provider) = 'ready'"
    " AND :expected_ack >= (SELECT floor_seq FROM accounting_feed_state"
    " WHERE provider = :provider)"
    " AND EXISTS (SELECT 1 FROM schema_migrations"
    " WHERE name = '054_accounting_read_models')"
    " AND EXISTS (SELECT 1 FROM cache_meta"
    " WHERE key = 'accounting_feed_armed')"
    " AND :incarnation = (SELECT value FROM cache_meta"
    " WHERE key = 'cache_incarnation_id')")


def _fence_params(f: ConsumerFence, *, new_ack: int, new_staged: int,
                  new_page: int, moment: float) -> dict:
    """``_FENCE_SQL``'s parameters for moving ``f`` to the new positions at
    ``moment`` (the lease renewed to ``LEASE_SECONDS`` past it): the one
    source ``fence`` and the one-statement installer (#1175) both bind."""
    return {
        "new_until": _iso(moment + LEASE_SECONDS), "new_ack": new_ack,
        "new_staged": new_staged, "new_page": new_page, "name": f.name,
        "token": f.token, "now": _iso(moment), "format": f.format,
        "kernel": f.kernel_version, "incarnation": f.store_incarnation,
        "epoch": f.feed_epoch, "expected_ack": f.acknowledged_seq,
        "expected_staged": f.staged_through_seq,
        "expected_page": f.page_seq, "provider": f.provider,
    }


def _advanced_fence(f: ConsumerFence, *, new_ack: int, new_staged: int,
                    new_page: int, moment: float) -> ConsumerFence:
    """The fence a successful compare-and-set with ``_fence_params(f, …)``
    leaves: the same lease token at the new positions, its lease renewed
    from ``moment``."""
    return dataclasses.replace(
        f, acknowledged_seq=new_ack, staged_through_seq=new_staged,
        page_seq=new_page, lease_until=_iso(moment + LEASE_SECONDS))


def fence(conn, f: ConsumerFence, *, new_ack: int, new_staged: int,
          new_page: int, now: "float | None" = None) -> bool:
    """Run §5.1's compare-and-set inside the caller's write transaction:
    True when exactly one row changed (the lease is renewed to ten minutes
    from ``now`` and the positions move to the new values)."""
    cursor = conn.execute(_FENCE_SQL, _fence_params(
        f, new_ack=new_ack, new_staged=new_staged, new_page=new_page,
        moment=_now(now)))
    return cursor.rowcount == 1


def _advance(conn, f: ConsumerFence, *, ack: "int | None" = None,
             staged: "int | None" = None, page: "int | None" = None,
             now: "float | None" = None) -> ConsumerFence:
    """``fence`` with the positions given (others unchanged), returning the
    advanced fence or raising ``_FenceLost``."""
    new_ack = f.acknowledged_seq if ack is None else ack
    new_staged = f.staged_through_seq if staged is None else staged
    new_page = f.page_seq if page is None else page
    moment = _now(now)
    if not fence(conn, f, new_ack=new_ack, new_staged=new_staged,
                 new_page=new_page, now=moment):
        raise _FenceLost()
    return _advanced_fence(f, new_ack=new_ack, new_staged=new_staged,
                           new_page=new_page, moment=moment)


def enrol(conn, provider: str, digest: str, *, holder: "str | None" = None,
          now: "float | None" = None,
          progress: "ProjectorProgress | None" = None,
          budget: "TxBudget | None" = None) -> ConsumerFence:
    """Take the provider's projector lease for this binary's digest (§5.1).

    A valid consumer resumes from its durable positions under a new token; an
    invalid one (epoch, incarnation, kernel or format differs, position below
    the floor, ``rebuild_required``, or no generation left to maintain)
    re-enrols: its pruning position becomes the head, and a new shadow
    generation starts its bootstrap. Never touches any generation's
    ``applied_seq``. Raises ``FenceRefused`` when the provider is disarmed or
    rebuilding, another live process holds the lease, or the key's applier
    failure stands (``failed``). Re-enrolment under a new rebuild token clears
    a recorded failure.

    The holder's liveness probe (it may spawn ``ps``) runs before the writer
    lock; at the write the lease columns must still be the probed ones, else
    the enrolment raced a takeover.

    #1181: the writer lock is held for one SQLite statement per attempt. The
    decision is made in Python from one coherent snapshot, then one
    result-free ``INSERT INTO temp."_cctally_rme_<mode>"`` dispatches it; the
    view's TEMP trigger rechecks every decision input (a changed one aborts
    ``:stale`` and the next attempt decides again, at most three) and writes
    the resume or the replacement. A connection that cannot use the
    statement (no statement walk, TEMP storage that is not memory, a journal
    that is not WAL) takes the explicit route: today's transaction. Every
    dispatch's hold is recorded in ``progress`` under ``budget``
    (``_EnrolHold``). Raises ``_InstallerInvariant`` on an unsafe connection
    (a transaction or live write statement on it, a TEMP shadow, a foreign
    TEMP trigger) or an unproven release; the caller discards it."""
    relations = _enrol_relations(provider)
    _enrol_preconditions(conn, relations)
    holder = holder or process_holder()
    moment = _now(now)
    name = consumer_name(provider, digest)
    seen = conn.execute(
        "SELECT lease_owner, lease_token, lease_until"
        " FROM accounting_feed_consumers WHERE name = ?", (name,)).fetchone()
    if (seen is not None and seen[1] is not None and seen[2] is not None
            and seen[2] > _iso(moment) and seen[0] != holder
            and holder_alive(seen[0])):
        raise FenceRefused("leased")
    if _failure_current(conn, provider, digest):
        raise FenceRefused("failed")
    route, why = _enrol_route(conn, relations)
    hold = _EnrolHold(conn, provider, progress, budget)
    if route == "explicit":
        _note_explicit(conn, "read-model-enrol", f"why={why}",
                       provider=provider)
        return _enrol_explicit(conn, hold, provider, digest, name, holder,
                               moment, seen,
                               walk=why != "no-statement-walk")
    return _enrol_statement(conn, hold, provider, digest, name, holder,
                            moment, seen, relations)


def _enrol_explicit(conn, hold: _EnrolHold, provider: str, digest: str,
                    name: str, holder: str, moment: float, seen, *,
                    walk: bool) -> ConsumerFence:
    """The explicit route (#1181 §5.5): today's write transaction, with the
    hold recorded from ``BEGIN IMMEDIATE`` to the return of its commit or
    rollback and ``count_changes`` off for the call (today's resume reads
    ``rowcount``). A commit error re-raises raw; a rollback that fails, or
    leaves the transaction open (or, with the statement ``walk``, a live
    write statement), records an unbounded hold and raises
    ``_InstallerInvariant``. ``seen`` is the probed lease."""
    _arm_wal_checkpoints(conn)
    counting = int(conn.execute("PRAGMA count_changes").fetchone()[0])
    if counting:
        conn.execute("PRAGMA count_changes = 0")
    error = None
    try:
        t0 = time.monotonic()
        try:
            _begin(conn)
            reason = _servability(conn, provider)
            if reason is not None:
                raise FenceRefused(reason)
            epoch, head, floor = _feed_state(conn, provider)
            incarnation = store_incarnation(conn)
            if incarnation is None:
                raise FenceRefused("disarmed")
            row = conn.execute(
                "SELECT provider, format, kernel_version, store_incarnation,"
                " feed_epoch, acknowledged_seq, staged_through_seq, page_seq,"
                " lease_owner, lease_token, lease_until, state"
                " FROM accounting_feed_consumers WHERE name = ?",
                (name,)).fetchone()
            if (row is not None and row[9] is not None and row[10] is not None
                    and row[10] > _iso(moment) and row[8] != holder
                    and (seen is None or tuple(row[8:11]) != tuple(seen))):
                raise FenceRefused("raced")
            if _failure_current(conn, provider, digest):
                raise FenceRefused("failed")
            token = uuid.uuid4().hex
            until = _iso(moment + LEASE_SECONDS)
            valid = (row is not None and row[11] == "live"
                     and row[4] == epoch and row[3] == incarnation
                     and int(row[2]) == KERNEL_VERSION
                     and int(row[1]) == PROJECTION_FORMAT
                     and int(row[5]) >= floor)
            probe = ConsumerFence(name, provider, digest, token, holder,
                                  PROJECTION_FORMAT, KERNEL_VERSION, incarnation,
                                  epoch, 0, 0, 0, until)
            target = target_generation(conn, probe) if valid else None
            if valid and target is not None:
                ack, staged, page = int(row[5]), int(row[6]), int(row[7])
                cursor = conn.execute(
                    "UPDATE accounting_feed_consumers SET lease_owner = ?,"
                    " lease_token = ?, lease_until = ? WHERE name = ?"
                    " AND acknowledged_seq = ? AND staged_through_seq = ?"
                    " AND page_seq = ? AND lease_token IS ?",
                    (holder, token, until, name, ack, staged, page, row[9]))
                if cursor.rowcount != 1:
                    raise FenceRefused("raced")
            else:
                ack = staged = head
                page = 0 if row is None else int(row[7]) + 1
                conn.execute(
                    "INSERT INTO accounting_feed_consumers (name, provider,"
                    " format, kernel_version, store_incarnation, feed_epoch,"
                    " acknowledged_seq, staged_through_seq, page_seq, lease_owner,"
                    " lease_token, lease_until, state)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'live')"
                    " ON CONFLICT(name) DO UPDATE SET format = excluded.format,"
                    " kernel_version = excluded.kernel_version,"
                    " store_incarnation = excluded.store_incarnation,"
                    " feed_epoch = excluded.feed_epoch,"
                    " acknowledged_seq = excluded.acknowledged_seq,"
                    " staged_through_seq = excluded.staged_through_seq,"
                    " page_seq = excluded.page_seq,"
                    " lease_owner = excluded.lease_owner,"
                    " lease_token = excluded.lease_token,"
                    " lease_until = excluded.lease_until, state = 'live',"
                    " failed_token = NULL, failed_seq = NULL,"
                    " failed_reason = NULL",
                    (name, provider, PROJECTION_FORMAT, KERNEL_VERSION,
                     incarnation, epoch, ack, staged, page, holder, token, until))
                _start_shadow(conn, provider, digest, epoch, head, now=moment)
            conn.commit()
        except BaseException as exc:
            failed = None
            proven = False
            try:
                if conn.in_transaction:
                    conn.rollback()
            except Exception as rollback_error:
                failed = rollback_error
            finally:
                t1 = time.monotonic()
                proven = (failed is None and not conn.in_transaction
                          and (not walk
                               or _live_write_statement(conn) is False))
                if proven:
                    hold.record((t1 - t0) * 1000.0, committed=False)
                else:
                    hold.record_unbounded((t1 - t0) * 1000.0)
            if not proven and isinstance(exc, Exception):
                raise _InstallerInvariant(
                    "the read-model enrolment could not release its "
                    "connection") from (failed or exc)
            raise
        t1 = time.monotonic()
        hold.record((t1 - t0) * 1000.0, committed=True)
        _wal_after_commit(conn)
    except BaseException as exc:
        error = exc
        raise
    finally:
        if counting:
            try:
                conn.execute(f"PRAGMA count_changes = {counting}")
            except Exception as restore:
                if error is None or isinstance(error, Exception):
                    raise _InstallerInvariant(
                        "the read-model enrolment could not restore its "
                        "connection") from restore
    return ConsumerFence(name, provider, digest, token, holder,
                         PROJECTION_FORMAT, KERNEL_VERSION, incarnation, epoch,
                         ack, staged, page, until)


def _relations(applier, provider: str) -> "tuple[str, ...]":
    hook = getattr(applier, "bootstrap_relations", None)
    if hook is not None:
        return tuple(hook(provider))
    return (ENTRY_RELATIONS[provider],)


def _start_shadow(conn, provider: str, digest: str, epoch: str, head: int, *,
                  now: float) -> int:
    """A new shadow generation at ``head`` (§5.6): per-relation upper keys,
    the tail fence for ids above them, stale shadows marked failed, a
    scheduled ``bootstrap_pending`` row reused."""
    incarnation = store_incarnation(conn)
    key = (incarnation, PROJECTION_FORMAT, KERNEL_VERSION, provider, digest)
    conn.execute(
        "UPDATE read_model_generations SET state = 'failed', updated_at = ?"
        " WHERE store_incarnation = ? AND projection_format = ?"
        " AND kernel_version = ? AND provider = ? AND pricing_digest = ?"
        " AND state = 'building'", (_iso(now), *key))
    parent = conn.execute(
        "SELECT generation FROM read_model_generations"
        " WHERE store_incarnation = ? AND projection_format = ?"
        " AND kernel_version = ? AND provider = ? AND pricing_digest = ?"
        " AND state = 'active'", key).fetchone()
    relations = {}
    for relation in _relations(DEFAULT_APPLIER, provider):
        upper = int(conn.execute(
            f"SELECT COALESCE(MAX(rowid), 0) FROM {relation}").fetchone()[0])
        relations[relation] = {"upper": upper, "next": 1}
    progress = {"phase": "pages", "start_seq": head, "relations": relations,
                "scopes": [], "versioned": None}
    pending = conn.execute(
        "SELECT generation FROM read_model_generations"
        " WHERE store_incarnation = ? AND projection_format = ?"
        " AND kernel_version = ? AND provider = ? AND pricing_digest = ?"
        " AND state = 'bootstrap_pending' ORDER BY generation DESC LIMIT 1",
        key).fetchone()
    if pending is not None:
        generation_id = int(pending[0])
        _save_generation(conn, generation_id, now=now, state="building",
                         feed_epoch=epoch, target_seq=head, applied_seq=0,
                         progress=progress,
                         parent_generation=None if parent is None
                         else int(parent[0]))
    else:
        generation_id = _insert_generation(
            conn, provider, digest, state="building", epoch=epoch,
            target_seq=head, progress=progress,
            parent=None if parent is None else int(parent[0]), now=now)
    for relation, info in relations.items():
        _record_fence(conn, generation_id, provider, "page", relation,
                      info["upper"] + 1, _TAIL_HI, head)
    return generation_id


def _record_fence(conn, generation_id: int, provider: str, kind: str,
                  fence_key: str, lo_id: int, hi_id: int,
                  fence_seq: int) -> None:
    conn.execute(
        "INSERT INTO read_model_fences (generation, provider, kind, fence_key,"
        " lo_id, hi_id, fence_seq) VALUES (?, ?, ?, ?, ?, ?, ?)"
        " ON CONFLICT(generation, provider, kind, fence_key, lo_id) DO UPDATE"
        " SET hi_id = excluded.hi_id, fence_seq = excluded.fence_seq",
        (generation_id, provider, kind, fence_key, lo_id, hi_id, fence_seq))


def _scope_fence_key(scope: ScopeRef) -> str:
    return f"{scope.kind}{_FENCE_KEY_SEP}{scope.key}"


def _fence_at(conn, generation_id: int, provider: str, kind: str,
              fence_key: str, row_id: "int | None") -> int:
    """The fence sequence covering ``row_id`` (0 when none). For a scope
    side without an entry id, the minimum over the scope's chunks (a scope
    change is reflected only once every chunk saw it)."""
    if row_id is None:
        if kind != "scope":
            return 0
        row = conn.execute(
            "SELECT MIN(fence_seq), COUNT(*) FROM read_model_fences"
            " WHERE generation = ? AND provider = ? AND kind = ?"
            " AND fence_key = ?",
            (generation_id, provider, kind, fence_key)).fetchone()
        return int(row[0]) if row and row[1] else 0
    row = conn.execute(
        "SELECT hi_id, fence_seq FROM read_model_fences"
        " WHERE generation = ? AND provider = ? AND kind = ?"
        " AND fence_key = ? AND lo_id <= ? ORDER BY lo_id DESC LIMIT 1",
        (generation_id, provider, kind, fence_key, int(row_id))).fetchone()
    if row is None or int(row[0]) < int(row_id):
        return 0
    return int(row[1])


def _has_fences_above(conn, generation_id: int, seq: int) -> bool:
    return conn.execute(
        "SELECT 1 FROM read_model_fences WHERE generation = ?"
        " AND fence_seq > ? LIMIT 1", (generation_id, seq)).fetchone() is not None


def _mask(conn, applier, generation: Generation,
          event: FeedEvent) -> FeedEvent:
    """§5.6's per-side replay rule: each side applies only when its sequence
    is above both its page fence and the fences of its own scopes."""
    provider = generation.provider
    relations = generation.progress.get("relations") or {}
    page_relation = event.source_table if event.source_table in relations \
        else None
    old_scopes, new_scopes = applier.event_scopes(provider, event)

    def side_fence(row_id, scopes) -> int:
        best = 0
        if page_relation is not None and row_id is not None:
            best = _fence_at(conn, generation.generation, provider, "page",
                             page_relation, row_id)
        entry = event.source_table in ENTRY_RELATIONS.values()
        for scope in scopes:
            best = max(best, _fence_at(
                conn, generation.generation, provider, "scope",
                _scope_fence_key(ScopeRef(*scope)),
                row_id if entry else None))
        return best

    apply_old = event.old is not None and (
        event.seq > side_fence(event.old_row_id, old_scopes))
    apply_new = event.new is not None and (
        event.seq > side_fence(event.row_id, new_scopes))
    if event.op == "scope" or event.old is None or event.new is None:
        # A side-less image keeps its flag True (nothing to apply anyway).
        apply_old = apply_old if event.old is not None else True
        apply_new = apply_new if event.new is not None else True
    return dataclasses.replace(event, apply_old=apply_old,
                               apply_new=apply_new)


def _read_events(conn, provider: str, after_seq: int, budget: TxBudget,
                 ) -> "list[FeedEvent]":
    rows = conn.execute(
        f"SELECT {_FEED_COLUMNS} FROM accounting_change_feed"
        " WHERE provider = ? AND seq > ? ORDER BY seq LIMIT ?",
        (provider, after_seq, max(1, min(
            budget.max_rows, budget.max_events or budget.max_rows)))
        ).fetchall()
    events = []
    used = 0
    for row in rows:
        event = decode_event(row)
        if events and used + event.decoded_bytes > budget.max_bytes:
            break
        used += event.decoded_bytes
        events.append(event)
    return events


# ── the projector (§5.5) ─────────────────────────────────────────────────────

@dataclass
class ProjectorProgress:
    """One ``run_projector`` call's outcome. ``state`` is ``caught_up``,
    ``working`` (the tick budget ended first), ``no_applier``, ``disarmed``,
    ``rebuilding``, ``leased``, ``contended``, ``raced`` or ``failed``."""

    provider: str
    state: str = "working"
    generation: "int | None" = None
    applied_seq: int = 0
    head_seq: int = 0
    events_applied: int = 0
    transactions: int = 0
    lost_fences: int = 0
    overruns: int = 0
    pruned: int = 0
    max_lock_hold_ms: float = 0.0
    #: #1152 §5.8: whether the tail's prune slice made a productive write.
    prune_progressed: bool = False
    #: #1181 §5.5: confirmed enrolment commits. ``transactions`` counts them
    #: too (D4); the idle and cadence signals read ``transactions -
    #: enrolments``, so an enrolment-only run stays idle there.
    enrolments: int = 0
    #: #1181 §5.5: enrolment holds whose release was never proven (the
    #: caller discards the connection). Each also counts as an overrun, and
    #: ``max_lock_hold_ms`` is then only a lower bound. Telemetry only.
    unbounded_holds: int = 0


@dataclass(frozen=True)
class BootstrapProgress:
    """One ``bootstrap_step``'s outcome. For a page: ``prepare_ms`` is its
    preparation outside the writer lock (0 for a page prepared inside it),
    ``hold_ms`` its installing transaction's hold, acquisition through
    commit (§1 F1.6)."""

    generation_id: int
    phase: str
    pages_done: int = 0
    events_applied: int = 0
    promoted: bool = False
    fence: "ConsumerFence | None" = None
    prepare_ms: float = 0.0
    hold_ms: float = 0.0
    #: The page was yielded with its progress untouched (its preparation
    #: outlasted the tick, or failed on the store's own error): the tick
    #: ends and a later step prepares it again (§1 F1.6, FIX12).
    yielded: bool = False
    #: #862 §1 F3.2 (Q2a): the page's announcement parked a delivery, which
    #: ends the tick's install burst (the next page waits for a later tick).
    burst_ended: bool = False
    #: The handoff outside the hold: draining the delivery units, the
    #: nonblocking writer attempt and reopening (ms; F3.2's allowance).
    handoff_ms: float = 0.0


#: The fence a process holds per (store file, consumer name).
_FENCES: "dict[tuple[str, str], ConsumerFence]" = {}


def _cached_fence(conn, provider: str, digest: str, holder: str,
                  ) -> "ConsumerFence | None":
    f = _FENCES.get((_store_identity(conn), consumer_name(provider, digest)))
    return f if f is not None and f.holder == holder else None


def _remember_fence(conn, f: "ConsumerFence | None", provider: str,
                    digest: str) -> None:
    key = (_store_identity(conn), consumer_name(provider, digest))
    if f is None:
        _FENCES.pop(key, None)
    else:
        _FENCES[key] = f


def _arm_wal_checkpoints(conn) -> None:
    """Make the projector's connection a writer-owned-checkpoint writer
    (#901 W9, #862 M1 D2). Unarmed, it kept SQLite's automatic checkpoint,
    which runs within the committing statement once the WAL holds 1,000
    frames: at full size those commits took 70-116 ms of a page
    transaction's measured 95-195 ms while its writes took 19-27 ms. Armed,
    the policy checkpoints after the commit returns. Best-effort and
    idempotent; outside any transaction."""
    try:
        import _lib_wal_checkpoint
        if not conn.in_transaction and not _lib_wal_checkpoint.armed(conn):
            _lib_wal_checkpoint.arm(conn)
    except (ImportError, sqlite3.Error):
        pass


#: §5.11: the projector's connection gets an 8 MiB page cache with mmap
#: off (the readers' held snapshots get 2 MiB per attached schema), in
#: SQLite's negative-KiB form.
PROJECTOR_CACHE_KIB = 8192


def _size_projector_cache(conn) -> None:
    """Give the projector's connection its §5.11 page cache (8 MiB) and
    turn mmap off. SQLite's default (about 2 MB) evicted the index pages a
    full-size bootstrap page or reconcile chunk walks again (#862 I8b).
    Best-effort and idempotent; outside any transaction, as
    ``_arm_wal_checkpoints``."""
    try:
        if conn.in_transaction:
            return
        if (conn.execute("PRAGMA main.cache_size").fetchone()[0]
                != -PROJECTOR_CACHE_KIB):
            conn.execute(f"PRAGMA main.cache_size=-{PROJECTOR_CACHE_KIB}")
        if conn.execute("PRAGMA main.mmap_size").fetchone()[0] != 0:
            conn.execute("PRAGMA main.mmap_size=0")
    except sqlite3.Error:
        pass


def _wal_after_commit(conn) -> None:
    try:
        import _lib_wal_checkpoint
        _lib_wal_checkpoint.after_commit(conn)
    except (ImportError, sqlite3.Error):
        pass


def _wal_record_commit(conn, handle) -> None:
    """``_wal_after_commit`` for a commit a live query handle follows
    (#862 §1 F2.2): its frames are recorded now, and the size-due
    checkpoint runs once ``handle`` is released."""
    try:
        import _lib_wal_checkpoint
        db_path = _lib_wal_checkpoint.record_commit(conn)
        if db_path is not None:
            handle.after_release(
                lambda: _lib_wal_checkpoint.checkpoint_if_size_due(db_path))
    except (ImportError, sqlite3.Error):
        pass


class _Tx:
    """One fenced write transaction with its lock-hold measurement.

    The hold runs from ``BEGIN IMMEDIATE`` (the writer lock) through the
    commit, so it includes every trigger and dependent write. A committed
    transaction whose hold passed ``budget.max_ms``, or that its caller
    marked ``over`` (the row budget), is a D4 overrun (#862 M1 D2: the
    counter used to see only the event path's row and pre-commit checks).

    #1175: the one-statement installer opens no transaction here; it uses
    an unentered ``_Tx`` as its hold accounting and records the wall time of
    its one install call through ``_record_hold`` (committed or not), so
    D4's transaction, overrun and maximum-hold counters keep one meaning
    across both routes."""

    def __init__(self, conn, progress: "ProjectorProgress | None",
                 budget: "TxBudget | None" = None):
        self.conn = conn
        self.progress = progress
        self.budget = budget if budget is not None else TxBudget()
        self.started = 0.0
        #: The caller's row or byte bound was exceeded (a one-row page over
        #: D4's dependent writes or operand bytes, #862 §1 F3.1): a committed
        #: hold counts as an overrun whatever its length. The installer sets
        #: it from the plan before its call (``_over``).
        self.over = False
        #: The committed hold (acquisition through commit), once committed.
        self.held_ms = 0.0
        #: ``time.monotonic()`` at the successful commit itself, before the
        #: post-commit WAL work (F2.1's page gap counts from it).
        self.committed_at: "float | None" = None

    def __enter__(self):
        _begin(self.conn)
        self.started = time.monotonic()
        return self

    def elapsed_ms(self) -> float:
        return (time.monotonic() - self.started) * 1000.0

    def _record_hold(self, held: float, *, committed: bool) -> None:
        if self.progress is None:
            return
        if committed:
            self.progress.transactions += 1
        self.progress.max_lock_hold_ms = max(
            self.progress.max_lock_hold_ms, held)
        if (committed and self.over) or held > self.budget.max_ms:
            self.progress.overruns += 1

    def commit(self) -> None:
        try:
            self.conn.commit()
        except sqlite3.Error:
            # The outcome is unknown (a lost response): the durable positions
            # decide, so the caller re-reads them.
            _rollback(self.conn)
            raise _FenceLost()
        self.committed_at = time.monotonic()
        held = self.held_ms = (self.committed_at - self.started) * 1000.0
        self._record_hold(held, committed=True)
        self._returned()
        # The frames this commit appended go to the writer-owned checkpoint
        # policy, which checkpoints outside any transaction (#901 W9).
        _wal_after_commit(self.conn)

    def _returned(self) -> None:
        """The commit returned and its hold is recorded; the post-commit WAL
        work follows (a subclass's release point, #862 §1 F3.2)."""

    def __exit__(self, exc_type, exc, tb):
        if exc_type is not None:
            _rollback(self.conn)
            if self.committed_at is None:
                # #862 §1 F1.6 (FIX12): a hold runs from acquisition through
                # commit OR rollback, so a transaction that lost its fence
                # (a rejected page installation, for example) and rolled
                # back still counts its hold, and its overrun.
                self._record_hold(self.elapsed_ms(), committed=False)
        return False


class _EnrolHold(_Tx):
    """#1181 §5.5: an enrolment's hold recorder. Never enters a transaction
    (the statement route opens none; the explicit route opens its own): each
    dispatch records its one outcome through the inherited
    ``_record_hold``, so D4's transaction, overrun and maximum-hold counters
    keep one meaning. A confirmed commit also counts an enrolment; a hold
    whose release was never proven is *unbounded*: an overrun whatever its
    measured length, and ``unbounded_holds``."""

    def __init__(self, conn, provider: str,
                 progress: "ProjectorProgress | None",
                 budget: "TxBudget | None" = None):
        super().__init__(conn, progress if progress is not None
                         else ProjectorProgress(provider), budget)

    def __enter__(self):
        raise RuntimeError("_EnrolHold records holds; it opens none")

    def record(self, held: float, *, committed: bool) -> None:
        self._record_hold(held, committed=committed)
        if committed:
            self.progress.enrolments += 1

    def record_unbounded(self, held: float) -> None:
        before = self.progress.overruns
        self._record_hold(held, committed=False)
        if self.progress.overruns == before:
            self.progress.overruns += 1
        self.progress.unbounded_holds += 1


def _delivery_gate():
    """The process's delivery gate (#862 §1 F3.2), or None without the
    dashboard's encoder module."""
    try:
        import _lib_dashboard_json
    except ImportError:
        return None
    return _lib_dashboard_json


class _HandoffTx(_Tx):
    """A split page's installing transaction under the delivery handoff
    (#862 §1 F3.2, Q2a and Q2c), kept for #1175's explicit route.

    Once the page is prepared and funded: automatic cyclic collection is
    suppressed process-wide (its prior state saved), admission to new
    delivery units closes and the active units drain within the shared
    5 ms allowance, then one nonblocking ``BEGIN IMMEDIATE`` is attempted.
    A drain that outlasts the allowance or a busy writer withdraws and the
    page is yielded (``_PageYielded``). At the return of commit or rollback
    the hold is recorded, admission reopens and the prior collection state
    is restored, before the post-commit WAL work; the cleanup runs on every
    exit, a failed acquisition included, and releases only what this
    attempt acquired (``_Admission``)."""

    def __init__(self, conn, progress, budget, *, tick=None):
        super().__init__(conn, progress, budget)
        self.tick = tick
        self.handoff_ms = 0.0
        #: Whether the announcement parked a delivery (the burst ends).
        self.parked = False
        self._admission: "_Admission | None" = None

    def __enter__(self):
        lib = _delivery_gate()
        if lib is None:
            return super().__enter__()
        gate = lib.DELIVERY_GATE
        if self.conn.in_transaction:
            raise _InstallerInvariant(
                "read-model owner transaction opened inside another "
                "transaction")
        # Outside the gate: the connection's checkpoint arming.
        _arm_wal_checkpoints(self.conn)
        admission = self._admission = _Admission(lib, self.tick)
        try:
            admission.enter()
            # One nonblocking ``BEGIN IMMEDIATE``: a busy writer raises at
            # once and the page is yielded, instead of blocking inside the
            # handoff.
            previous = self.conn.execute(
                "PRAGMA busy_timeout").fetchone()[0]
            self.conn.execute("PRAGMA busy_timeout = 0")
            try:
                _begin(self.conn)
                # The writer lock is held from here: the restore below is
                # the hold's, not the handoff's.
                self.started = time.monotonic()
            except sqlite3.OperationalError as exc:
                if not _is_lock_error(exc):
                    raise
                raise _PageYielded("busy") from exc
            finally:
                # #862 R3-E R7: the allowance covers the drain and the
                # writer attempt, from the announcement's close.
                admission.handoff_ms = admission.since_close()
                self.handoff_ms = admission.handoff_ms
                self.conn.execute(f"PRAGMA busy_timeout = {int(previous)}")
            if self.handoff_ms > gate.ALLOWANCE_SECONDS * 1000.0:
                # The attempt outlasted the allowance: withdraw.
                _rollback(self.conn)
                self._record_hold(self.elapsed_ms(), committed=False)
                raise _PageYielded("handoff")
            return self
        except BaseException:
            self._release()
            raise

    def _release(self) -> None:
        """Reopen admission, then restore the collection state, once.
        Reopening is timed into ``handoff_ms`` (#862 R3-E R7)."""
        admission = self._admission
        if admission is None:
            return
        admission.release()
        self.parked = admission.parked
        self.handoff_ms = admission.handoff_ms

    def _returned(self) -> None:
        # Admission reopens and collection resumes at the commit's return,
        # before the post-commit WAL work (F2.2: outside hold and gate).
        self._release()

    def __exit__(self, exc_type, exc, tb):
        try:
            return super().__exit__(exc_type, exc, tb)
        finally:
            self._release()


class _InstallerInvariant(RuntimeError):
    """The one-statement installer found its connection unsafe (#1175
    §5.5): a transaction open or a write statement live before it, a TEMP
    shadow of a table either route resolves unqualified, a completion or
    release check that failed, an unexpected exception out of the install
    call, or a restoration that failed. Never an applier failure
    (``_applier_error`` excludes it): ``run_projector`` drops the cached
    fence and re-raises, and the caller discards the connection."""


class _InstallRequest(NamedTuple):
    """One installation (#1175 §5.1): a prepared page (``kind="page"``,
    with its plan and fence record) or the pages-to-replay switch
    (``kind="replay"``). ``old_progress`` is the raw ``page_progress`` text
    the caller read; ``new_progress`` the text to write; ``fence_params``
    is ``_fence_params(…)`` for the one page-sequence step;
    ``fence_record`` is ``(provider, kind, key, lo, hi, fence sequence)``
    or None."""

    kind: str
    generation_id: int
    old_progress: str
    new_progress: str
    fence_params: dict
    fence_record: "tuple[str, str, str, int, int, int] | None"
    plan: "_PagePlan | None"


class _InstallResult(NamedTuple):
    """A committed installation: its hold, the moment the call returned
    (``committed_at``, the next page's gap counts from it), whether the
    announcement parked a delivery, the handoff time and the route
    (``statement`` or ``explicit``)."""

    committed: bool
    held_ms: float
    committed_at: "float | None"
    parked: bool
    handoff_ms: float
    route: str


class _Admission:
    """The delivery handoff's admission, owning only what this attempt
    acquired (#862 §1 F3.2): the install window after a granted
    ``begin_install``, then the process-wide GC suppression, then the
    announcement. ``release`` reopens admission (timed into
    ``handoff_ms``) and restores collection, once each, only when this
    attempt took them. Shared by ``_HandoffTx`` and the installer."""

    def __init__(self, lib, tick):
        self.lib = lib
        self.tick = tick
        self.window = False
        self.gc = False
        self.parked = False
        self.handoff_ms = 0.0

    def enter(self) -> None:
        gate = self.lib.DELIVERY_GATE
        if not gate.begin_install(self.tick):
            raise _PageYielded("handoff")
        self.window = True
        self.lib.GC_SUPPRESSION.suppress()
        self.gc = True
        if not gate.announce():
            self.handoff_ms = self.since_close()
            raise _PageYielded("handoff")

    def since_close(self) -> float:
        """Milliseconds since the announcement closed admission (0 when
        none did), on the gate's clock."""
        closed = self.lib.DELIVERY_GATE.drain_started
        if closed is None:
            return 0.0
        return (time.perf_counter() - closed) * 1000.0

    def outlasted(self) -> bool:
        """Whether admission has been closed longer than the allowance."""
        return self.since_close() > (
            self.lib.DELIVERY_GATE.ALLOWANCE_SECONDS * 1000.0)

    def release(self) -> None:
        # Each step is attempted (#1175 §5.4): a reopening that raises still
        # restores collection, so it cannot stay disabled for the process.
        try:
            if self.window:
                self.window = False
                reopening = time.perf_counter()
                self.parked = self.lib.DELIVERY_GATE.end_install()
                self.handoff_ms += (time.perf_counter() - reopening) * 1000.0
        finally:
            if self.gc:
                self.gc = False
                self.lib.GC_SUPPRESSION.restore()


#: The tables either installation route resolves without a schema
#: qualifier (its write targets and ``_FENCE_SQL``'s reads): a TEMP table or
#: view of one of these names would receive or answer them (#1175 P4).
_UNQUALIFIED_TABLES = frozenset(
    name.encode().lower() for name in (
        "accounting_feed_consumers", "read_model_generations",
        "read_model_fences", "accounting_feed_state",
        "accounting_provider_state", "schema_migrations", "cache_meta",
        *db.ACCOUNTING_VERSIONED_TABLES))
_TEMP_STORE_FILE_ONLY: "bool | None" = None
_EXPLICIT_NOTED: "Any" = None
_INSTALL_SHAPES: "dict[tuple[str, int], dict[str, _TableShape]]" = {}


def _sqlite_code(exc: BaseException) -> "int | None":
    code = getattr(exc, "sqlite_errorcode", None)
    return int(code) if isinstance(code, int) else None


def _designated_abort(exc: BaseException) -> bool:
    return (isinstance(exc, sqlite3.IntegrityError)
            and _sqlite_code(exc) == 1811
            and str(exc) in (_RMI_ABORT_FENCE, _RMI_ABORT_POSITION))


def _refused(exc: BaseException) -> bool:
    """A lock was not obtained: primary ``SQLITE_BUSY`` or ``SQLITE_LOCKED``
    in any extended form."""
    code = _sqlite_code(exc)
    if code is None:
        return False
    return code & 0xFF in (5, 6)


def _no_shadow(conn, tables) -> None:
    """P4: no TEMP table or view, other than the installer's, is named
    (ASCII case-insensitively) like a table either route resolves
    unqualified."""
    names = _UNQUALIFIED_TABLES | {t.encode().lower() for t in tables}
    for name, kind in conn.execute(
            "SELECT name, type FROM temp.sqlite_master"
            " WHERE type IN ('table', 'view')"):
        if (name.encode().lower() in names
                and not name.startswith(_RMI_PREFIX)):
            raise _InstallerInvariant(
                f"a TEMP {kind} shadows {name} on the owner connection")


def _memory_temp(conn) -> bool:
    """P3: memory TEMP storage, set to ``WRITER_TEMP_STORE`` when the
    connection holds no TEMP object (changing it would drop them)."""
    global _TEMP_STORE_FILE_ONLY
    if _TEMP_STORE_FILE_ONLY is None:
        _TEMP_STORE_FILE_ONLY = any(
            row[0] == "TEMP_STORE=0"
            for row in conn.execute("PRAGMA compile_options"))
    if _TEMP_STORE_FILE_ONLY:
        return False
    if conn.execute("PRAGMA temp_store").fetchone()[0] == 2:
        return True
    if conn.execute("SELECT count(*) FROM temp.sqlite_master"
                    ).fetchone()[0]:
        return False
    try:
        import _cctally_store
        _cctally_store.apply_writer_temp_store(conn)
    except ImportError:
        conn.execute("PRAGMA temp_store = MEMORY")
    return conn.execute("PRAGMA temp_store").fetchone()[0] == 2


def _install_shapes(conn, tables) -> "dict[str, _TableShape]":
    """The page tables' shapes on the owner connection, kept per store and
    schema version."""
    key = (_store_identity(conn),
           int(conn.execute("PRAGMA main.schema_version").fetchone()[0]))
    shapes = _INSTALL_SHAPES.get(key)
    if shapes is None:
        _INSTALL_SHAPES.clear()
        shapes = _INSTALL_SHAPES[key] = {}
    for table in tables:
        if table not in shapes:
            shapes[table] = _table_shape(conn, "main", table)
    return shapes


def _ensure_install_objects(conn, wanted, prefix: "str | None" = None
                            ) -> None:
    """P5: every reserved object as generated. ``wanted`` is ``(name,
    kind, ddl)`` in creation order. A missing or differing reserved object,
    and any other reserved object, is dropped and recreated; an object
    outside the reserved prefix is never touched. ``prefix`` is the
    reserved prefix: the page installer's ``_RMI_PREFIX`` by default (it is
    defined below), the enrolment's ``_RME_PREFIX`` for #1181."""
    if prefix is None:
        prefix = _RMI_PREFIX
    want = {name: (kind, _stored_form(ddl)) for name, kind, ddl in wanted}
    reserved = ("SELECT type, name, sql FROM temp.sqlite_master"
                " WHERE substr(name, 1, ?) = ?")
    order = {"trigger": 0, "index": 1, "view": 2, "table": 3}
    rows = conn.execute(reserved, (len(prefix), prefix)).fetchall()
    for kind, name, sql in sorted(rows, key=lambda r: order.get(r[0], 4)):
        if want.get(name) != (kind, sql) and kind in order:
            conn.execute(f"DROP {kind.upper()} IF EXISTS temp.{_quote(name)}")
    present = {row[1] for row in conn.execute(
        reserved, (len(prefix), prefix))}
    for name, _kind, ddl in wanted:
        if name not in present:
            conn.execute(ddl)


def _install_objects(shapes, ops, *, fence_record: bool) -> list:
    wanted = [(_RMI_VIEW, "view", _view_ddl())]
    indexes = []
    for op in ops:
        name, create, index = _staging_ddl(shapes[op.table], op.table)
        wanted.append((name, "table", create))
        indexes.append((_RMI_PREFIX + "x_" + name.rsplit("_", 1)[1],
                        "index", index))
    trigger, ddl = _trigger_ddl(shapes, _plan_shape(ops),
                                fence_record=fence_record)
    return wanted + indexes + [(trigger, "trigger", ddl)]


def _note_explicit(conn, op: str, detail: str, *,
                   provider: "str | None" = None) -> None:
    """One ``<op> explicit`` line per connection and operation (the page
    installer's ``read-model-page-install``, #1181's ``read-model-enrol``).
    ``sqlite3.Connection`` takes no weak reference, so a connection is
    remembered by its object id together with its ``sqlite3 *`` handle (a
    reused pair only costs a missing line); the memory is bounded. The
    handle is read only on a runtime whose connection layout
    ``_lib_wal_checkpoint`` knows, and any failure to read it leaves the
    object id alone as the identity: a diagnostic never fails the page."""
    global _EXPLICIT_NOTED
    import _lib_wal_checkpoint
    if _EXPLICIT_NOTED is None or len(_EXPLICIT_NOTED) > 64:
        _EXPLICIT_NOTED = {}
    identity = None
    try:
        if _lib_wal_checkpoint._db_status_function() is not None:
            identity = _lib_wal_checkpoint._connection_handle(conn)
    except Exception:
        identity = None
    marker = identity if identity is not None else 0
    if _EXPLICIT_NOTED.get((op, id(conn))) == marker:
        return
    _EXPLICIT_NOTED[(op, id(conn))] = marker
    _diagnostic(op, "explicit", provider=provider, detail=detail)


def _explicit_writes(conn, request: _InstallRequest) -> None:
    """The installation as separate statements inside the caller's write
    transaction (the explicit route): the same compare-and-sets, the
    plan's statements and the fence record."""
    if conn.execute(_FENCE_SQL, request.fence_params).rowcount != 1:
        raise _FenceLost()
    if conn.execute(
            "UPDATE read_model_generations SET page_progress = ?,"
            " updated_at = ? WHERE generation = ? AND state = 'building'"
            " AND store_incarnation = ? AND page_progress = ?",
            (request.new_progress, request.fence_params["now"],
             request.generation_id, request.fence_params["incarnation"],
             request.old_progress)).rowcount != 1:
        raise _FenceLost()
    if request.plan is not None:
        for statement, rows in request.plan.statements:
            conn.executemany(statement, rows)
    if request.fence_record is not None:
        _record_fence(conn, request.generation_id, *request.fence_record)


def _over(request: _InstallRequest, budget: TxBudget) -> bool:
    plan = request.plan
    return plan is not None and (plan.rows > budget.max_rows
                                 or plan.operand_bytes > budget.max_bytes)


def _install_explicit(conn, request: _InstallRequest, *, progress, budget,
                      tick, gated: bool) -> _InstallResult:
    """The explicit route (#1175 §5.3), for a connection the one-statement
    installation cannot use: TEMP storage that is not memory (the staging
    would inflate the connection's WAL frame count, so D4's frame checks and
    ``_wal_after_commit`` would misread), a journal that is not WAL, or an
    unavailable statement walk while ``count_changes`` reads 0. Two forms,
    both today's transaction with the same compare-and-set SQL as separate
    statements (``_explicit_writes``): a page under the delivery handoff
    (``_HandoffTx``, or ``_Tx`` when ungated) and the replay switch on a
    plain ``_Tx``. The writer lock then spans several returns to Python, as
    before #1175; the first use on a connection logs one
    ``read-model-page-install explicit`` diagnostic line."""
    if request.kind == "replay" or not gated:
        tx = _Tx(conn, progress, budget)
    else:
        tx = _HandoffTx(conn, progress, budget, tick=tick)
    try:
        with tx:
            if request.kind == "page" and _past(tick):
                raise _PageYielded("tick", late=True)
            _explicit_writes(conn, request)
            tx.over = _over(request, budget)
            tx.commit()
    except _PageYielded as yielded:
        yielded.parked = getattr(tx, "parked", False)
        yielded.handoff_ms = getattr(tx, "handoff_ms", 0.0)
        raise
    return _InstallResult(True, tx.held_ms, tx.committed_at,
                          getattr(tx, "parked", False),
                          getattr(tx, "handoff_ms", 0.0), "explicit")


def _released(conn) -> bool:
    """The release check: no transaction and no live write statement."""
    return not conn.in_transaction and not _live_write_statement(conn)


def _install(conn, request: _InstallRequest, *, progress, budget,
             tick: "float | None", gated: bool) -> _InstallResult:
    """Install one prepared page, or the replay switch, with exactly one
    autocommit statement on ``conn`` (#1175 §5.3-§5.6): ``_INSTALL_SQL``,
    whose TEMP ``INSTEAD OF`` trigger takes and releases the writer lock
    inside one ``sqlite3_step``, so no return to Python happens while it is
    held. ``gated``: under the delivery handoff when the gate exists (a
    nonblocking attempt; a refusal yields ``busy``); otherwise the
    connection's own ``busy_timeout`` and a refusal re-raises.

    Raises ``_PageYielded`` (``handoff``, ``tick``, ``busy``) with the
    attempt's ``parked`` and ``handoff_ms``, ``_FenceLost`` on a designated
    abort, ``_InstallerInvariant`` on an unsafe connection, or re-raises a
    failed ``sqlite3.Error`` unchanged after the release check. A
    connection whose TEMP storage is not memory or whose journal is not WAL
    takes the explicit route (today's transaction); so does one where the
    statement walk is unavailable and ``count_changes`` read 0."""
    # P1: exclusive, idle, no live write statement.
    legacy = getattr(sqlite3, "LEGACY_TRANSACTION_CONTROL", None)
    if conn.in_transaction or (
            legacy is not None
            and getattr(conn, "autocommit", legacy) != legacy):
        raise _InstallerInvariant(
            "read-model installation on a connection inside a transaction "
            "or outside legacy transaction control")
    walk = _live_write_statement(conn)
    if walk:
        raise _InstallerInvariant(
            "read-model installation beside a live write statement")
    counting = int(conn.execute("PRAGMA count_changes").fetchone()[0])
    tables = [op.table for op in request.plan.ops] if (
        request.plan is not None) else []
    _no_shadow(conn, tables)
    if walk is None and counting:
        raise _InstallerInvariant(
            "read-model installation cannot inspect its statements and "
            "count_changes is on")
    gate = _delivery_gate() if gated else None
    route = "statement"
    why = ""
    if walk is None:
        route, why = "explicit", "no-statement-walk"
    elif not _memory_temp(conn):
        route, why = "explicit", "temp-store"
    elif str(conn.execute("PRAGMA journal_mode").fetchone()[0]
             ).lower() != "wal":
        route, why = "explicit", "journal-mode"
    changed: "dict[str, Any]" = {}
    admission = None
    committed = False
    error = None
    try:
        if conn.isolation_level is not None:
            changed["isolation_level"] = conn.isolation_level
            conn.isolation_level = None
        if counting:
            changed["count_changes"] = counting
            conn.execute("PRAGMA count_changes = 0")
        if route == "explicit":
            _note_explicit(conn, "read-model-page-install",
                           f"kind={request.kind} why={why}",
                           provider=request.fence_params.get("provider"))
            return _install_explicit(conn, request, progress=progress,
                                     budget=budget, tick=tick,
                                     gated=gate is not None)
        ops = request.plan.ops if request.plan is not None else ()
        shapes = _install_shapes(conn, tables)
        _ensure_install_objects(conn, _install_objects(
            shapes, ops, fence_record=request.fence_record is not None))
        _stage_plan(conn, shapes, ops)
        _arm_wal_checkpoints(conn)
        if gate is not None:
            changed["busy_timeout"] = int(
                conn.execute("PRAGMA busy_timeout").fetchone()[0])
            conn.execute("PRAGMA busy_timeout = 0")
        params = _install_parameters(
            generation_id=request.generation_id,
            old_progress=request.old_progress,
            new_progress=request.new_progress,
            updated_at=request.fence_params["now"],
            fence_params=request.fence_params,
            fence_record=request.fence_record)
        hold = _Tx(conn, progress, budget)
        hold.over = _over(request, budget)
        if gate is not None:
            admission = _Admission(gate, tick)
            admission.enter()
            # Dispatch admission: the last check before the call.
            if _past(tick):
                raise _PageYielded("tick", late=True)
            withdrawn = admission.outlasted()
            # The allowance covers admission through dispatch, from the
            # announcement's close; reopening adds to it (#862 R3-E R7).
            admission.handoff_ms = admission.since_close()
            if withdrawn:
                raise _PageYielded("handoff")
        t0 = time.monotonic()
        try:
            cursor = conn.execute(_INSTALL_SQL, params)
        except sqlite3.Error as exc:
            held = (time.monotonic() - t0) * 1000.0
            hold._record_hold(held, committed=False)
            if not _released(conn):
                raise _InstallerInvariant(
                    "the read-model installation left its connection "
                    "holding a lock") from exc
            if _designated_abort(exc):
                raise _FenceLost() from exc
            if _refused(exc) and gate is not None:
                raise _PageYielded("busy") from exc
            raise
        except Exception as exc:
            hold._record_hold((time.monotonic() - t0) * 1000.0,
                              committed=False)
            raise _InstallerInvariant(
                "the read-model installation call raised") from exc
        # §5 step 11: the hold ends at the call's return; §5.5's release
        # checks follow it and never lengthen it (under a GIL-holding
        # thread they wait for the interpreter after the writer lock is
        # gone, #1175 M1).
        t1 = time.monotonic()
        if (cursor.description is not None or conn.in_transaction
                or _live_write_statement(conn)):
            cleanup_error = None
            try:
                cursor.close()
                if conn.in_transaction:
                    conn.rollback()
            except Exception as cleanup:
                cleanup_error = cleanup
            hold._record_hold((time.monotonic() - t0) * 1000.0,
                              committed=False)
            raise _InstallerInvariant(
                "the read-model installation did not complete in one "
                "statement") from cleanup_error
        else:
            hold.held_ms = (t1 - t0) * 1000.0
            hold._record_hold(hold.held_ms, committed=True)
            committed = True
            result = _InstallResult(True, hold.held_ms, t1, False, 0.0,
                                    "statement")
    except BaseException as exc:
        error = exc
        raise
    finally:
        # §5.4 steps 12-13: every release step is attempted, whichever
        # failed before it; the first failure is the invariant's cause.
        failures: list = []

        def attempt(step) -> None:
            try:
                step()
            except Exception as exc:
                failures.append(exc)

        if admission is not None:
            attempt(admission.release)
        if isinstance(error, _PageYielded):
            error.parked = admission.parked if admission else getattr(
                error, "parked", False)
            error.handoff_ms = (admission.handoff_ms if admission
                                else getattr(error, "handoff_ms", 0.0))
        for name in ("busy_timeout", "count_changes"):
            if name in changed:
                attempt(lambda name=name: conn.execute(
                    f"PRAGMA {name} = {int(changed[name])}"))
        if "isolation_level" in changed:
            attempt(lambda: setattr(conn, "isolation_level",
                                    changed["isolation_level"]))
        if failures:
            raise _InstallerInvariant(
                "the read-model installation could not restore its "
                "connection") from failures[0]
    if committed:
        result = result._replace(parked=admission.parked if admission
                                 else False,
                                 handoff_ms=admission.handoff_ms if admission
                                 else 0.0)
        # The frames this commit appended go to the writer-owned checkpoint
        # policy, outside the gate (#901 W9).
        _wal_after_commit(conn)
    return result


def _apply_batch(conn, f: ConsumerFence, applier, generation: Generation,
                 events: "list[FeedEvent]", *, version_at: "int | None",
                 budget: TxBudget, progress: ProjectorProgress,
                 in_place_visible: bool, now: "float | None",
                 ) -> "tuple[str, Any]":
    """Apply ``events`` in one fenced transaction.

    ``in_place_visible`` (an active generation applied in place): a
    ``scopes_pending`` answer or a budget overrun rolls back, because the
    rows would be visible at the unchanged ``applied_seq``. Otherwise
    (a shadow, or staged versions) the writes are invisible and commit.
    Returns ``("ok", fence)``, ``("scopes", scopes)`` (rolled back) or
    ``("over", None)`` (rolled back, retry smaller)."""
    end = events[-1].seq
    with _Tx(conn, progress, budget) as tx:
        if generation.state == "active" and version_at is None:
            new_f = _advance(conn, f, ack=end, staged=end, now=now)
        else:
            new_f = _advance(conn, f, ack=(end if generation.state == "building"
                                           else f.acknowledged_seq),
                             staged=end, now=now)
        fresh = load_generation(conn, generation.generation)
        if fresh is None or fresh.state not in ("building", "active"):
            raise _FenceLost()
        if any(event.op == "full" for event in events):
            raise _FenceLost()
        masked = events
        if _has_fences_above(conn, generation.generation, events[0].seq - 1):
            masked = [_mask(conn, applier, fresh, event) for event in events]
        with _applying(generation.generation):
            stats = applier.apply_events(conn, f.provider, masked,
                                         version_at=version_at)
        over = (stats.rows_written > budget.max_rows
                or tx.elapsed_ms() > budget.max_ms)
        if in_place_visible and stats.scopes_pending:
            _rollback(conn)
            return "scopes", tuple(stats.scopes_pending)
        if in_place_visible and over and len(events) > 1:
            _rollback(conn)
            return "over", None
        # Counted by the commit, with any hold the commit itself adds.
        tx.over = over
        prog = dict(fresh.progress)
        if stats.scopes_pending:
            _queue_scopes(conn, generation.generation, prog, f.provider,
                          stats.scopes_pending, applier)
        if generation.state == "active" and version_at is None:
            _save_generation(conn, generation.generation, now=now,
                             applied_seq=end, target_seq=end, progress=prog)
        else:
            if version_at is not None:
                prog["versioned"] = {"target": end}
            _save_generation(conn, generation.generation, now=now,
                             target_seq=end, progress=prog)
        tx.commit()
    progress.events_applied += len(events)
    return "ok", new_f


def _queue_scopes(conn, generation_id: int, prog: dict, provider: str,
                  scopes: "Sequence[ScopeRef]", applier=None) -> None:
    """Queue scope recomputations (resumable, in the generation's progress).

    Each scope is chunked over the provider's entry ids up to the upper key
    read now; ids above it are inserted after the current head, so the tail
    fence is recorded now, at that head. A re-queued scope drops its earlier
    fences first: its chunks run before any further event is applied, at
    heads at or above every earlier fence, so the new fences dominate (an old
    tail fence left behind would otherwise cover ids a new chunk owns)."""
    relation = ENTRY_RELATIONS[provider]
    whole = int(conn.execute(
        f"SELECT COALESCE(MAX(rowid), 0) FROM {relation}").fetchone()[0])
    head = feed_head(conn, provider)
    queued = {(s[0], s[1]) for s in prog.get("scopes", [])}
    # An applier may bound a scope's chunks to its own id range (optional
    # ``scope_id_bounds(conn, provider, scope) -> (lo, hi)``), so a scope is
    # not walked over the whole relation in empty chunks.
    bounds = getattr(applier or DEFAULT_APPLIER, "scope_id_bounds", None)
    for scope in scopes:
        scope = ScopeRef(*scope)
        if (scope.kind, scope.key) in queued:
            continue
        lo, upper = 1, whole
        if bounds is not None:
            lo, upper = bounds(conn, provider, scope)
        fence_key = _scope_fence_key(scope)
        conn.execute(
            "DELETE FROM read_model_fences WHERE generation = ?"
            " AND provider = ? AND kind = 'scope' AND fence_key = ?",
            (generation_id, provider, fence_key))
        _record_fence(conn, generation_id, provider, "scope", fence_key,
                      upper + 1, _TAIL_HI, head)
        prog.setdefault("scopes", []).append(
            [scope.kind, scope.key, int(lo), int(upper)])
        queued.add((scope.kind, scope.key))


def _scope_chunk(conn, f: ConsumerFence, applier, generation: Generation,
                 *, version_at: "int | None", progress: ProjectorProgress,
                 now: "float | None") -> ConsumerFence:
    """Recompute the next id chunk of the first queued scope in one fenced
    transaction (it advances ``page_seq``) and record its scope fence."""
    with _Tx(conn, progress) as tx:
        new_f = _advance(conn, f, page=f.page_seq + 1, now=now)
        fresh = load_generation(conn, generation.generation)
        if fresh is None:
            raise _FenceLost()
        prog = dict(fresh.progress)
        kind, key, lo, upper = prog["scopes"][0]
        scope = ScopeRef(kind, key)
        head = feed_head(conn, f.provider)
        hi = min(upper, lo + PAGE_IDS - 1)
        if lo <= upper:
            try:
                with _applying(generation.generation):
                    applier.recompute_scope_chunk(conn, f.provider, kind, key,
                                                  lo, hi,
                                                  version_at=version_at)
            except Exception as exc:
                if not _applier_error(exc):
                    raise
                raise _ApplyFailed(None, f"scope {kind}", exc) from exc
            _record_fence(conn, generation.generation, f.provider, "scope",
                          _scope_fence_key(scope), lo, hi, head)
        if hi >= upper:
            prog["scopes"] = prog["scopes"][1:]
        else:
            prog["scopes"][0] = [kind, key, hi + 1, upper]
        _save_generation(conn, generation.generation, now=now, progress=prog)
        tx.commit()
    return new_f


def _next_page_progress(generation: Generation, relation: str,
                        hi: int) -> dict:
    """``generation``'s page progress with ``relation`` advanced past
    ``hi``."""
    new_prog = dict(generation.progress)
    new_prog["relations"] = dict(new_prog["relations"])
    new_prog["relations"][relation] = dict(new_prog["relations"][relation],
                                           next=hi + 1)
    return new_prog


def _next_page_width(width: int, held_ms: float, budget: TxBudget, *,
                     step_ms: "float | None" = None,
                     plan: "_PagePlan | None" = None) -> int:
    """The next bootstrap page's width in rows from this page's measured
    hold (#862 M1 D2): scaled toward ``PAGE_TARGET_FRACTION`` of the budget,
    at most doubled, at least one row, never above ``PAGE_IDS``.

    #862 §1 F3.1: a split page's ``held_ms`` is its installation's hold
    alone, and its ``step_ms`` (preparation, installation and post-commit
    work) bounds the width separately, toward ``_page_step_target_ms``, so
    a page still fits what a tick leaves without its preparation narrowing
    it toward the lock target. With its installation ``plan``, the width
    also stays within the dependent writes and operand bytes D4 allows at
    the rate this page wrote them."""
    target = budget.max_ms * PAGE_TARGET_FRACTION
    grown = 2 * width
    scaled = grown if held_ms <= 0 else int(width * target / held_ms)
    out = min(PAGE_IDS, grown, scaled)
    if step_ms is not None and step_ms > 0:
        out = min(out, int(width * _page_step_target_ms() / step_ms))
    if plan is not None:
        out = min(out, _plan_page_width(width, plan, budget))
    return max(1, out)


def _plan_page_width(width: int, plan: "_PagePlan", budget: TxBudget) -> int:
    """The width that writes ``PAGE_BOUND_HEADROOM`` of D4's dependent-write
    and operand-byte bounds at the rate ``plan`` wrote them over ``width``
    rows (#862 §1 F3.1)."""
    out = PAGE_IDS
    if plan.rows > 0:
        out = min(out, int(width * budget.max_rows * PAGE_BOUND_HEADROOM)
                  // plan.rows)
    if plan.operand_bytes > 0:
        out = min(out, int(width * budget.max_bytes * PAGE_BOUND_HEADROOM)
                  // plan.operand_bytes)
    return max(1, out)


def _page_step_target_ms() -> float:
    """The step a split page aims at (#862 §1 F3.1):
    ``PAGE_TARGET_FRACTION`` of what an owner tick leaves for projection,
    so a page after a gap and a page at the full width both fit one tick."""
    return (PAGE_TARGET_FRACTION * 1000.0
            * (OWNER_TICK_SECONDS - TICK_MAINTENANCE_SECONDS))


def _bounded_page_width(width: int, plan: "_PagePlan",
                        budget: TxBudget) -> int:
    """The width a prepared page must shorten to before it installs
    (#862 §1 F3.1): ``width`` when its installation writes at most
    ``budget.max_rows`` rows and ``budget.max_bytes`` operand bytes, else
    the narrower width aimed below those bounds (``_plan_page_width``) at
    the rate it wrote them."""
    if plan.rows <= budget.max_rows and plan.operand_bytes <= budget.max_bytes:
        return width
    return min(width - 1, _plan_page_width(width, plan, budget))


# ── split bootstrap pages (§1 F1.6) ────────────────────────────────────────
#
# #862 M-FULL2: after F2.1's sizing, 12 production-shape bootstrap pages still
# held the writer lock 51-66 ms while the owner thread ran 13-32 ms of CPU and
# other dashboard threads held the interpreter: the page's source reads and
# its contribution preparation ran inside its ``BEGIN IMMEDIATE``, so every
# delay of the preparation was a writer-lock hold. An applier that names the
# tables its pages write (``page_tables``) has each page prepared outside the
# writer lock and installed in one short step (#1175: one statement):
#
# * **Prepare**, on a private connection (``_PagePreparer``) that reads the
#   store read-only in ONE snapshot (one read transaction): the generation's
#   page position, the feed head (the page fence ``F_page``), the page's
#   upper id and the applier's ``bootstrap_page`` itself, which reads the
#   bounded id interval and its joined metadata. Its projection reads and
#   writes go through the page's pending map (``PageRows``, §1 F3.9 Q8): a
#   page-local map of final row images keyed by table and primary key, which
#   every later read of the page merges with the snapshot, so it sees the
#   page's own earlier inserts, updates and deletes exactly as inside a
#   transaction. ``PageRows.plan`` turns the map into the installation: an
#   insert per new row, an update of the changed columns per existing row, a
#   delete per removed row, nothing for a row that ends unchanged. No TEMP
#   object is written or read; the snapshot ends with the read transaction.
# * **Install**, on the owner's connection, by ONE autocommit statement
#   (#1175, ``_install``): ``INSERT INTO temp."_cctally_rmi_install"``, whose
#   generated ``INSTEAD OF INSERT`` trigger runs the consumer fence's
#   compare-and-set (``_FENCE_SQL``: lease, store incarnation, feed epoch and
#   positions), the generation's compare-and-set on the page progress text
#   the preparation's snapshot read (still ``building``, same position),
#   every page table's deletes, keyed update groups and ordered inserts from
#   the plan staged in TEMP (``_stage_plan``), and the CAPTURED page fence
#   record. SQLite takes and releases the writer lock inside that one
#   ``sqlite3_step``, so the connection never returns to Python while it
#   holds the lock (no GIL hand-off, no collection, no other thread's turn
#   inside the hold). A lost compare-and-set raises the designated
#   ``RAISE(ABORT)`` and the whole statement rolls back. The pages-to-replay
#   switch installs the same way, without a plan. The installer checks its
#   connection before every call (P1-P6: idle, no live write statement,
#   ``count_changes`` off for the call, memory TEMP storage, no TEMP shadow
#   of a table it resolves unqualified, reserved objects equal to their
#   stored form, WAL); a connection whose TEMP storage is not memory or
#   whose journal is not WAL, or whose statement walk is unavailable while
#   ``count_changes`` reads 0, takes the explicit route instead
#   (``_install_explicit``: today's ``_HandoffTx`` transaction for a page,
#   ``_Tx`` for the switch, the same compare-and-set SQL as separate
#   statements, one diagnostic line per connection). An unsafe connection
#   raises ``_InstallerInvariant`` and is discarded.
# * **Rejection.** A preparation whose snapshot already shows another
#   position, store or generation state, and an installation whose fence or
#   position no longer holds, raise ``_FenceLost``: nothing it prepared is
#   written and the projector re-reads its durable positions. Only the
#   consumer's lease holder writes a building generation's rows, and each of
#   its page and scope transactions moves ``page_seq``, so a fence that still
#   holds at installation means the rows the preparation read are unchanged.
# * **Later feed changes.** A base row committed after the capture is in the
#   feed above the captured fence, so the per-side rule replays it once.
#
# The bounds are kept: a page is at most ``PAGE_IDS`` rows, and the
# installation commits only what the page wrote; the tick's absolute
# deadline is carried through the preparation and the install admission
# (FIX12: a page that reaches it is yielded untouched), and a preparation
# starts only when its predicted cost fits the rest of the tick (FIX13,
# ``_PAGE_ROW_MS``; a page alone in its tick is always admitted). An applier
# without ``page_tables`` (the protocol's test appliers) keeps the page inside
# one transaction. A page whose preparation fails on the store's own error (a
# write to the read-only store, or a statement naming a page table outside
# the pending map, reads as one) is yielded untouched and
# prepared again outside the lock on a later tick; after
# ``PAGE_PREPARE_ATTEMPTS`` consecutive failures it is prepared inside its
# transaction, with a diagnostic line.
#
# #862 §1 F3.1 (D-TC3 Q1) made the split cheap per page. The preparer keeps
# the store attached for one funded burst (a projector run) and detaches it
# when the run ends or a page meets a maintenance fence, instead of
# attaching, with a full schema parse, for every page. A split page's width
# follows its installation's hold (``tx.held_ms``) toward the 17.5 ms target,
# bounded separately by its step (``_page_step_target_ms``), whose measured
# cost per row is the estimate that admits a further page in the same tick.
# The prepared installation's dependent writes and operand bytes are checked
# against D4 before it installs: a page over either is shortened and
# prepared again (``_bounded_page_width``), and only a one-row page installs
# over them, as a counted overrun.

#: Rows per multi-row ``INSERT`` of a page's operands: the TEMP staging the
#: one-statement installation reads (#1175, outside the writer lock), and the
#: explicit route's installation statements, where one statement step (one
#: interpreter-lock hand-off) installs up to this many rows.
PAGE_INSTALL_CHUNK_ROWS = 32
#: SQLite's smallest default bound on a statement's parameters.
_SQLITE_PARAMETER_FLOOR = 999
#: The private page-preparation connection's page cache (§5.11's projector
#: figure: it walks the index pages the projector's connection used to).
PAGE_PREPARE_CACHE_KIB = PROJECTOR_CACHE_KIB
#: FIX12: consecutive preparations of one generation's pages that may fail
#: on the store's own error (not a lock) before a page is prepared inside
#: its transaction instead. Each earlier failure yields the page with its
#: progress untouched and ends the tick, so a transient error is retried
#: outside the writer lock on a later tick, while a persistent one (a page
#: that writes outside the applier's ``page_tables``) still completes after
#: this many tries, with a diagnostic line, instead of stalling bootstrap.
PAGE_PREPARE_ATTEMPTS = 3
#: SQLite virtual-machine steps between two checks of the tick's deadline
#: inside a page's preparation.
PAGE_PREPARE_PROGRESS_STEPS = 1000
#: Per ``(store, generation)``: consecutive failed page preparations.
_PAGE_PREPARE_FAILURES: "dict[tuple[str, int], int]" = {}


def _quote(name: str) -> str:
    return '"' + str(name).replace('"', '""') + '"'


def _file_identity(path: str) -> "tuple[int, int] | None":
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_dev, st.st_ino)


class _TableOps(NamedTuple):
    """One page table's net changes in a page plan, the form the
    one-statement installer stages (#1175): primary-key tuples to delete;
    update groups in plan order, each ``(changed columns, rows of changed
    values + primary key)``; full images to insert, in plan order."""

    table: str
    deletes: "tuple[tuple, ...]"
    updates: "tuple[tuple[tuple[str, ...], tuple[tuple, ...]], ...]"
    inserts: "tuple[tuple, ...]"


class _PagePlan(NamedTuple):
    """A prepared page's installation: ``(statement, parameter rows)``
    pairs (the explicit route's), the rows it writes (its dependent writes)
    and their operand bytes, and the same net changes per table as
    ``_TableOps`` (the one-statement installer's, #1175)."""

    statements: "tuple[tuple[str, list], ...]"
    rows: int
    operand_bytes: int
    ops: "tuple[_TableOps, ...]" = ()


def _operand_bytes(rows) -> int:
    """Operand bytes of installation rows, counted as
    ``FeedEvent.decoded_bytes`` counts an image's values: strings and blobs
    by length, any other value as 8."""
    total = 0
    for row in rows:
        for value in row:
            total += len(value) if isinstance(value, (str, bytes)) else 8
    return total


# ── the page-local pending map (§1 F3.9 Q8) ─────────────────────────────────

def _sqlite_key(value) -> tuple:
    """``value``'s position in SQLite's ``BINARY`` ordering: NULL, then
    numbers, then text (by code point, which is UTF-8 byte order), then
    blobs."""
    if value is None:
        return (0, 0)
    if isinstance(value, (bool, int, float)):
        return (1, value)
    if isinstance(value, str):
        return (2, value)
    return (3, bytes(value))


@functools.total_ordering
class _Descending:
    """Inverts one ordering term (an ``ORDER BY ... DESC`` column)."""

    __slots__ = ("key",)

    def __init__(self, key):
        self.key = key

    def __eq__(self, other):
        return self.key == other.key

    def __lt__(self, other):
        return other.key < self.key


def _compare(op: str, value, operand) -> bool:
    """SQLite's comparison ``value op operand`` (NULL compares false)."""
    if op == "notnull":
        return value is not None
    if op == "null":
        return value is None
    if value is None or operand is None:
        return False
    a, b = _sqlite_key(value), _sqlite_key(operand)
    if op == "=":
        return a == b
    if op == "!=":
        return a != b
    if op == "<":
        return a < b
    if op == "<=":
        return a <= b
    if op == ">":
        return a > b
    if op == ">=":
        return a >= b
    raise ValueError(f"unsupported comparison {op!r}")


_SQL_OPS = {"=": "= ?", "!=": "!= ?", "<": "< ?", "<=": "<= ?", ">": "> ?",
            ">=": ">= ?", "notnull": "IS NOT NULL", "null": "IS NULL"}
_INTEGER_TEXT = re.compile(r"\s*[+-]?\d+\s*\Z")
_REAL_TEXT = re.compile(
    r"\s*[+-]?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?\s*\Z")


def _affinity(declared: str) -> str:
    """A column's affinity from its declared type (SQLite §3.1)."""
    t = (declared or "").upper()
    if "INT" in t:
        return "integer"
    if "CHAR" in t or "CLOB" in t or "TEXT" in t:
        return "text"
    if "BLOB" in t or not t:
        return "blob"
    if "REAL" in t or "FLOA" in t or "DOUB" in t:
        return "real"
    return "numeric"


def _affine(value, affinity: str):
    """``value`` as a column of ``affinity`` stores it, so a pending image
    reads back exactly as the row the installation writes."""
    if isinstance(value, bool):
        value = int(value)
    if isinstance(value, (bytearray, memoryview)):
        return bytes(value)
    if value is None or affinity == "blob":
        return value
    if affinity == "text":
        if isinstance(value, int):
            return str(value)
        if isinstance(value, float):
            text = f"{value:.15g}"
            return text if any(c in text for c in ".enia") else text + ".0"
        return value
    if isinstance(value, str):
        if _INTEGER_TEXT.match(value):
            number = int(value)
            if -(1 << 63) <= number < (1 << 63):
                return float(number) if affinity == "real" else number
        if _REAL_TEXT.match(value):
            value = float(value)
        else:
            return value
    if affinity == "real":
        return float(value) if isinstance(value, int) else value
    if (isinstance(value, float) and value.is_integer()
            and -(1 << 63) <= value < (1 << 63)):
        return int(value)
    return value


def _default(text: "str | None"):
    """A column's ``DEFAULT`` literal (``PRAGMA table_info``'s text)."""
    if text is None or text.upper() == "NULL":
        return None
    if _INTEGER_TEXT.match(text):
        return int(text)
    if _REAL_TEXT.match(text):
        return float(text)
    if len(text) >= 2 and text[0] == text[-1] == "'":
        return text[1:-1].replace("''", "'")
    raise sqlite3.OperationalError(f"unsupported column default {text!r}")


def _same(a, b) -> bool:
    """Whether a stored value and a pending one are the same SQLite value
    (an update writes only the columns this answers False for)."""
    if a is None or b is None:
        return a is b
    return _sqlite_key(a)[0] == _sqlite_key(b)[0] and (
        bytes(a) == bytes(b) if _sqlite_key(a)[0] == 3 else a == b)


class _TableShape(NamedTuple):
    """One page table's columns, primary key and installation statements."""

    columns: "tuple[str, ...]"
    pk: "tuple[str, ...]"
    #: The primary key without ``v_from``: the columns an open row is
    #: looked up by (at most one row per key has ``v_to IS NULL``).
    open_key: "tuple[str, ...]"
    affinity: "dict[str, str]"
    defaults: "dict[str, Any]"
    chunk: int
    insert_one: str
    insert_chunk: str
    delete: str
    #: ``UPDATE main.T SET ``: an update's changed columns and its key
    #: follow (``PageRows.plan``).
    update: str
    #: Each primary-key column's declared type and collation, which the
    #: installer's staging column carries (#1175): staging then applies the
    #: affinity a bound parameter meets at ``"T".pk = ?``.
    key_decl: "dict[str, tuple[str, str]]"


def _key_collations(conn, schema: str, table: str) -> "dict[str, str]":
    """The primary-key index's collation per key column (``BINARY`` for a
    rowid key, which has no index)."""
    q = _quote
    for row in conn.execute(f"PRAGMA {schema}.index_list({q(table)})"):
        if row[3] == "pk":
            return {r[2]: r[4] for r in conn.execute(
                f"PRAGMA {schema}.index_xinfo({q(row[1])})")
                if r[5] and r[2] is not None}
    return {}


def _table_shape(conn, schema: str, table: str) -> _TableShape:
    q = _quote
    info = conn.execute(
        f"PRAGMA {schema}.table_info({q(table)})").fetchall()
    if not info:
        raise sqlite3.OperationalError(f"no page table {table}")
    columns = tuple(row[1] for row in info)
    pk = tuple(row[1] for row in sorted((r for r in info if r[5]),
                                        key=lambda r: r[5]))
    if not pk or "v_to" not in columns:
        raise sqlite3.OperationalError(
            f"page table {table} is not a versioned table")
    collations = _key_collations(conn, schema, table)
    marks = "(" + ", ".join("?" for _ in columns) + ")"
    chunk = max(1, min(PAGE_INSTALL_CHUNK_ROWS,
                       _SQLITE_PARAMETER_FLOOR // len(columns)))
    cols = ", ".join(q(c) for c in columns)
    name = q(table)
    insert = f"INSERT INTO main.{name} ({cols}) VALUES "
    return _TableShape(
        columns=columns, pk=pk,
        open_key=tuple(c for c in pk if c != "v_from"),
        affinity={row[1]: _affinity(row[2]) for row in info},
        defaults={row[1]: _default(row[4]) for row in info},
        chunk=chunk, insert_one=insert + marks,
        insert_chunk=insert + ", ".join(marks for _ in range(chunk)),
        delete=(f"DELETE FROM main.{name} WHERE "
                + " AND ".join(f"{q(c)} = ?" for c in pk)),
        update=f"UPDATE main.{name} SET ",
        key_decl={row[1]: (row[2] or "", collations.get(row[1], "BINARY"))
                  for row in info if row[5]})


class _GuardedConnection:
    """The preparation connection as a direct page's applier sees it: every
    statement that names a page table raises, because the page's own
    pending changes are visible only through its ``PageRows``. An unrouted
    read would otherwise see the snapshot without them; this makes it the
    store's own error instead (the page is prepared again, and after
    ``PAGE_PREPARE_ATTEMPTS`` it runs inside its transaction)."""

    __slots__ = ("_conn", "_rows")

    def __init__(self, conn, rows: "PageRows"):
        self._conn = conn
        self._rows = rows

    def execute(self, sql, parameters=()):
        if self._rows.names_page_table(sql):
            raise sqlite3.OperationalError(
                "a direct bootstrap page read a page table outside its "
                "pending map")
        return self._conn.execute(sql, parameters)

    def __getattr__(self, name):
        return getattr(self._conn, name)


class PageRows:
    """A direct bootstrap page's pending changes over one store snapshot
    (#862 §1 F3.9 Q8).

    The applier's accounting logic runs against ``conn`` (the snapshot,
    read-only) and writes nothing there: each write lands in this
    page-local map, keyed by table and primary key, as the row's final
    image (or None for a removed row). Every later read of the page goes
    through ``open_row`` or ``select``, which merge the snapshot with the
    map, so it sees the page's earlier pending inserts, updates and
    deletes, an ordered witness seek included. Repeated changes to one key
    coalesce. ``plan`` turns the map into the installation: an insert for a
    new row, an update of the changed columns for an existing one, a
    delete for a removed one and nothing for a row whose final image equals
    the stored one. No TEMP object is written or read."""

    def __init__(self, conn, schema: str = "main", *,
                 tables: "Sequence[str] | None" = None,
                 shapes: "dict[str, _TableShape] | None" = None):
        self.conn = conn
        self.schema = schema
        self._shapes = {} if shapes is None else shapes
        self._tables = None if tables is None else frozenset(tables)
        self._names = None
        #: ``table -> {pk: image or None}``: the page's final images.
        self.final: "dict[str, dict[tuple, dict | None]]" = {}
        #: ``table -> {pk: image or None}``: the snapshot's row at first
        #: touch (None: absent).
        self.base: "dict[str, dict[tuple, dict | None]]" = {}
        #: ``table -> {open key: pk or None}``: the open row of each key
        #: the page looked up or wrote.
        self.open: "dict[str, dict[tuple, tuple | None]]" = {}
        #: ``table -> {equality columns -> {values -> {pk}}}`` over the
        #: final images, built by the first ``select`` that filters on
        #: those columns and kept by every later ``put``.
        self._indexes: "dict[str, dict[tuple, dict[tuple, set]]]" = {}
        #: The same over the snapshot rows of the written keys: the rows a
        #: snapshot read must skip, so a bounded seek reads at most that
        #: many more.
        self._shadowed: "dict[str, dict[tuple, dict[tuple, set]]]" = {}

    # -- shape -------------------------------------------------------------

    def shape(self, table: str) -> _TableShape:
        shape = self._shapes.get(table)
        if shape is None:
            shape = self._shapes[table] = _table_shape(
                self.conn, self.schema, table)
        return shape

    def names_page_table(self, sql: str) -> bool:
        if self._tables is None:
            return False
        if self._names is None:
            self._names = re.compile(
                r"\b(" + "|".join(re.escape(t) for t in sorted(self._tables))
                + r")\b")
        return self._names.search(sql) is not None

    def guarded(self, conn) -> _GuardedConnection:
        return _GuardedConnection(conn, self)

    def pk(self, table: str, row: Mapping[str, Any]) -> tuple:
        return tuple(row[c] for c in self.shape(table).pk)

    def blank(self, table: str) -> "dict[str, Any]":
        """A new row's image before its values: the columns' defaults."""
        image = dict(self.shape(table).defaults)
        image["v_to"] = None
        return image

    # -- reads -------------------------------------------------------------

    def _src(self, table: str) -> str:
        return f"{self.schema}.{_quote(table)}"

    def _fetch(self, table: str, pk: tuple) -> "dict | None":
        shape = self.shape(table)
        src = self._src(table)
        row = self.conn.execute(
            f"SELECT * FROM {src} WHERE "
            + " AND ".join(f"{_quote(c)} = ?" for c in shape.pk),
            pk).fetchone()
        return None if row is None else dict(zip(shape.columns, row))

    def row(self, table: str, pk: tuple) -> "dict | None":
        """The row at ``pk`` as the page sees it now."""
        final = self.final.get(table)
        if final is not None and pk in final:
            return final[pk]
        base = self.base.setdefault(table, {})
        if pk not in base:
            base[pk] = self._fetch(table, pk)
        return base[pk]

    def open_row(self, table: str, match: Mapping[str, Any]
                 ) -> "dict | None":
        """The open row (``v_to IS NULL``) whose open key is ``match``."""
        shape = self.shape(table)
        key = tuple(match[c] for c in shape.open_key)
        opened = self.open.setdefault(table, {})
        if key in opened:
            pk = opened[key]
            return None if pk is None else self.row(table, pk)
        src = self._src(table)
        row = self.conn.execute(
            f"SELECT * FROM {src} WHERE "
            + " AND ".join(f"{_quote(c)} = ?" for c in shape.open_key)
            + " AND v_to IS NULL", key).fetchone()
        if row is None:
            opened[key] = None
            return None
        image = dict(zip(shape.columns, row))
        pk = self.pk(table, image)
        base = self.base.setdefault(table, {})
        base.setdefault(pk, image)
        opened[key] = pk
        return self.row(table, pk)

    def select(self, table: str, columns: Sequence[str], *,
               eq: "Sequence[tuple[str, Any]]" = (),
               extra: "Sequence[tuple[str, str, Any]]" = (),
               where: "tuple[str, Sequence, Callable] | None" = None,
               order: "Sequence[tuple[str, bool]]" = (),
               limit: "int | None" = None) -> "list[tuple]":
        """Open rows of ``table`` as the page sees them: ``columns`` of the
        rows whose ``eq`` columns equal their values and that pass every
        ``(column, op, operand)`` of ``extra`` and ``where``'s
        ``(sql, parameters, predicate)``, in ``order`` (``(column,
        descending)`` terms, SQLite's ordering), at most ``limit``."""
        shape = self.shape(table)
        terms = [f"{_quote(c)} = ?" for c, _v in eq]
        params = [v for _c, v in eq]
        for c, op, operand in extra:
            terms.append(f"{_quote(c)} {_SQL_OPS[op]}")
            if op not in ("notnull", "null"):
                params.append(operand)
        if where is not None:
            terms.append(f"({where[0]})")
            params.extend(where[1])
        terms.append("v_to IS NULL")
        order_sql = (" ORDER BY " + ", ".join(
            f"{_quote(c)}{' DESC' if desc else ''}" for c, desc in order)
            if order else "")
        final = self.final.get(table)
        src = self._src(table)
        if not final:
            sql = (f"SELECT {', '.join(_quote(c) for c in columns)} FROM"
                   f" {src} WHERE {' AND '.join(terms)}"
                   f"{order_sql}" + ("" if limit is None else " LIMIT ?"))
            if limit is not None:
                params.append(int(limit))
            return [tuple(row) for row in self.conn.execute(sql, params)]
        if limit is not None and limit <= 0:
            return []
        eq_cols = tuple(c for c, _v in eq)
        bucket = self._index(table, eq_cols).get(
            tuple(v for _c, v in eq), ())
        candidates = []
        for pk in bucket:
            image = final[pk]
            if image is None or image.get("v_to") is not None:
                continue
            if not all(_compare(op, image.get(c), operand)
                       for c, op, operand in extra):
                continue
            if where is not None and not where[2](image):
                continue
            candidates.append(image)

        def sort_key(image):
            return tuple(_Descending(_sqlite_key(image[c])) if desc
                         else _sqlite_key(image[c]) for c, desc in order)

        candidates.sort(key=sort_key)
        wanted = list(dict.fromkeys((*shape.pk, *columns,
                                     *(c for c, _d in order))))
        sql = (f"SELECT {', '.join(_quote(c) for c in wanted)} FROM"
               f" {src} WHERE {' AND '.join(terms)}{order_sql}")
        if limit is not None:
            # A bounded seek stays bounded: past ``limit`` it skips at most
            # the snapshot rows this page wrote under the same key.
            shadowed = self._shadow_index(table, eq_cols).get(
                tuple(v for _c, v in eq), ())
            sql += " LIMIT ?"
            params.append(int(limit) + len(shadowed))
        npk = len(shape.pk)
        out: "list[tuple]" = []
        it = iter(candidates)
        pending = next(it, None)
        for row in self.conn.execute(sql, params):
            if tuple(row[:npk]) in final:
                continue
            image = dict(zip(wanted, row))
            if order:
                key = sort_key(image)
                while pending is not None and sort_key(pending) < key:
                    out.append(tuple(pending[c] for c in columns))
                    if limit is not None and len(out) >= limit:
                        return out
                    pending = next(it, None)
            out.append(tuple(image[c] for c in columns))
            if limit is not None and len(out) >= limit:
                return out
        while pending is not None:
            out.append(tuple(pending[c] for c in columns))
            if limit is not None and len(out) >= limit:
                return out
            pending = next(it, None)
        return out

    def _index(self, table: str, eq_cols: tuple) -> "dict[tuple, set]":
        indexes = self._indexes.setdefault(table, {})
        index = indexes.get(eq_cols)
        if index is None:
            index = indexes[eq_cols] = {}
            for pk, image in self.final.get(table, {}).items():
                if image is not None:
                    index.setdefault(tuple(image[c] for c in eq_cols),
                                     set()).add(pk)
        return index

    def _shadow_index(self, table: str, eq_cols: tuple
                      ) -> "dict[tuple, set]":
        indexes = self._shadowed.setdefault(table, {})
        index = indexes.get(eq_cols)
        if index is None:
            index = indexes[eq_cols] = {}
            base = self.base.get(table, {})
            for pk in self.final.get(table, {}):
                stored = base.get(pk)
                if stored is not None:
                    index.setdefault(tuple(stored[c] for c in eq_cols),
                                     set()).add(pk)
        return index

    # -- writes ------------------------------------------------------------

    def put(self, table: str, pk: "tuple | Mapping[str, Any]",
            image: "Mapping[str, Any] | None") -> None:
        """Make ``image`` (None: no row) the page's row at ``pk``."""
        shape = self.shape(table)
        if not isinstance(pk, tuple):
            pk = self.pk(table, pk)
        stored = self.row(table, pk)        # the snapshot's row, once
        final = self.final.setdefault(table, {})
        if pk not in final and stored is not None:
            stored = self.base[table][pk]
            for eq_cols, index in self._shadowed.get(table, {}).items():
                index.setdefault(tuple(stored[c] for c in eq_cols),
                                 set()).add(pk)
        before = final.get(pk)
        if image is not None:
            image = {c: _affine(image.get(c), shape.affinity[c])
                     for c in shape.columns}
            if self.pk(table, image) != pk:
                raise ValueError(f"{table}: image does not carry its key")
        for eq_cols, index in self._indexes.get(table, {}).items():
            if before is not None:
                values = tuple(before[c] for c in eq_cols)
                members = index.get(values)
                if members is not None:
                    members.discard(pk)
            if image is not None:
                index.setdefault(tuple(image[c] for c in eq_cols),
                                 set()).add(pk)
        final[pk] = image
        opened = self.open.setdefault(table, {})
        key = tuple(pk[shape.pk.index(c)] for c in shape.open_key)
        if image is not None and image.get("v_to") is None:
            opened[key] = pk
        elif opened.get(key) == pk:
            opened[key] = None

    # -- the installation --------------------------------------------------

    def plan(self) -> _PagePlan:
        """The page's net changes as ``(statement, parameter rows)`` pairs
        for ``executemany`` on the owner's connection, per table: deletes,
        then updates of the changed columns, then inserts in chunks of
        ``chunk`` rows; with the rows they write and their operand bytes
        (the D4 bounds checked before installation, F3.1)."""
        statements = []
        ops = []
        written = operand_bytes = 0
        for table, final in self.final.items():
            shape = self.shape(table)
            base = self.base.get(table, {})
            deletes: "list[tuple]" = []
            inserts: "list[tuple]" = []
            updates: "dict[tuple, list[tuple]]" = {}
            for pk, image in final.items():
                stored = base.get(pk)
                if image is None:
                    if stored is not None:
                        deletes.append(pk)
                    continue
                if stored is None:
                    inserts.append(tuple(image[c] for c in shape.columns))
                    continue
                changed = tuple(c for c in shape.columns
                                if not _same(stored[c], image[c]))
                if changed:
                    updates.setdefault(changed, []).append(
                        tuple(image[c] for c in changed) + pk)
            if deletes:
                statements.append((shape.delete, deletes))
                written += len(deletes)
                operand_bytes += _operand_bytes(deletes)
            for changed, rows in updates.items():
                statements.append((
                    shape.update + ", ".join(f"{_quote(c)} = ?" for c in changed)
                    + " WHERE " + " AND ".join(f"{_quote(c)} = ?"
                                               for c in shape.pk), rows))
                written += len(rows)
                operand_bytes += _operand_bytes(rows)
            if inserts:
                written += len(inserts)
                operand_bytes += _operand_bytes(inserts)
                whole = len(inserts) - len(inserts) % shape.chunk
                if whole:
                    statements.append((shape.insert_chunk, [
                        tuple(itertools.chain.from_iterable(
                            inserts[i:i + shape.chunk]))
                        for i in range(0, whole, shape.chunk)]))
                if whole < len(inserts):
                    statements.append((shape.insert_one, inserts[whole:]))
            if deletes or updates or inserts:
                ops.append(_TableOps(
                    table, tuple(deletes),
                    tuple((changed, tuple(rows))
                          for changed, rows in updates.items()),
                    tuple(inserts)))
        return _PagePlan(tuple(statements), written, operand_bytes,
                         tuple(ops))


# ── #1175: the one-statement page installation's generated SQL ─────────────
#
# A split page is installed by one autocommit statement on the owner
# connection, ``_INSTALL_SQL``: an insert into a TEMP view whose TEMP
# ``INSTEAD OF INSERT`` trigger runs the whole installation inside that one
# ``sqlite3_step`` (the consumer compare-and-set, the generation
# compare-and-set and progress write, the plan writes read from per-table
# TEMP staging, then the page fence record). The writer lock is taken and
# released inside the step, so no return to Python happens while it is
# held. Every object the installer creates carries ``_RMI_PREFIX``; the
# installer drops only such objects. The generators below are pure.

_RMI_PREFIX = "_cctally_rmi_"
#: The installer's fixed TEMP view.
_RMI_VIEW = _RMI_PREFIX + "install"
#: Changes every trigger name when the generated program changes.
_RMI_GENERATOR_VERSION = 2
#: The designated trigger aborts (``SQLITE_CONSTRAINT_TRIGGER``, 1811).
_RMI_ABORT_FENCE = "cctally-read-model-install:fence"
_RMI_ABORT_POSITION = "cctally-read-model-install:position"
#: ``_FENCE_SQL``'s named parameters, in first-use order.
_FENCE_PARAM_NAMES = tuple(dict.fromkeys(
    re.findall(r":([a-z_]+)", _FENCE_SQL)))
#: The page fence record's columns of the install statement.
_FENCE_RECORD_COLUMNS = ("fr_provider", "fr_kind", "fr_key", "fr_lo",
                         "fr_hi", "fr_seq")
#: The install statement's columns (the view's), one set for pages and the
#: replay switch.
_INSTALL_COLUMNS = _FENCE_PARAM_NAMES + (
    "generation", "old_progress", "new_progress",
    "updated_at") + _FENCE_RECORD_COLUMNS
#: The one installation statement: result-free, no ``RETURNING``.
_INSTALL_SQL = (
    f"INSERT INTO temp.{_quote(_RMI_VIEW)} ("
    + ", ".join(_quote(c) for c in _INSTALL_COLUMNS) + ") VALUES ("
    + ", ".join(f":{c}" for c in _INSTALL_COLUMNS) + ")")


def _rmi_digest(identity) -> str:
    return hashlib.sha256(json.dumps(
        identity, separators=(",", ":")).encode()).hexdigest()[:12]


def _collation_sql(name: str) -> str:
    return name if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) else (
        _quote(name))


def _staging_ddl(shape: _TableShape, table: str) -> "tuple[str, str, str]":
    """``table``'s staging: its name, its ``CREATE TEMP TABLE`` and its
    ``CREATE INDEX``. The name carries a digest of the table's schema
    identity (column names, affinities, key types, collations and order).
    Staging holds ``"_op"`` (``d``/``u``/``i``), ``"_grp"`` (the update
    group), ``"_ord"`` (the insert order), then every column: each key
    column with its declared type and collation, every payload column
    without a type (it keeps the bound value's storage class; the page table
    applies its own affinity on assignment, as to a bound parameter)."""
    q = _quote
    digest = _rmi_digest([
        table, list(shape.columns), list(shape.pk),
        [[c, *shape.key_decl[c]] for c in shape.pk],
        [[c, shape.affinity[c]] for c in shape.columns]])
    name = f"{_RMI_PREFIX}s_{table}_{digest}"
    columns = ['"_op" TEXT', '"_grp" INTEGER', '"_ord" INTEGER']
    for column in shape.columns:
        if column in shape.key_decl:
            decl, collation = shape.key_decl[column]
            columns.append(q(column) + (f" {decl}" if decl else "")
                           + f" COLLATE {_collation_sql(collation)}")
        else:
            columns.append(q(column))
    create = f"CREATE TEMP TABLE {q(name)} ({', '.join(columns)})"
    index = (f"CREATE INDEX {q(f'{_RMI_PREFIX}x_{digest}')} ON {q(name)}"
             ' ("_op", "_grp", ' + ", ".join(
                 f"{q(c)} COLLATE "
                 f"{_collation_sql(shape.key_decl[c][1])}"
                 for c in shape.pk) + ")")
    return name, create, index


def _view_ddl() -> str:
    """The installer's TEMP view: one column per install parameter."""
    return (f"CREATE TEMP VIEW {_quote(_RMI_VIEW)} AS SELECT "
            + ", ".join(f"NULL AS {_quote(c)}" for c in _INSTALL_COLUMNS))


def _fence_trigger_sql() -> str:
    """``_FENCE_SQL`` as a trigger statement: each ``:x`` becomes
    ``NEW."x"`` and each read is qualified ``main.<table>`` (the write
    target stays unqualified, as SQLite requires inside a trigger); quoted
    text is never touched."""
    parts = re.split(r"('(?:[^']|'')*')", _FENCE_SQL)
    for i in range(0, len(parts), 2):
        part = re.sub(r":([a-z_]+)\b", r'NEW."\1"', parts[i])
        parts[i] = re.sub(r"\bFROM ([a-z_]+)\b", r"FROM main.\1", part)
    return "".join(parts)


def _plan_shape(ops: "Sequence[_TableOps]") -> tuple:
    """A plan's operation shape: per table in plan order, its update
    groups' changed columns."""
    return tuple((op.table, tuple(changed for changed, _rows in op.updates))
                 for op in ops)


def _trigger_statements(shapes: "dict[str, _TableShape]", plan_shape, *,
                        fence_record: bool) -> "list[str]":
    """The installation trigger's program, in order (#1175 §5.1): the
    consumer compare-and-set and its abort, the generation compare-and-set
    and its abort, each table's deletes, update groups and inserts from its
    staging, then (pages only) the fence record as an update and an
    insert-if-absent."""
    q = _quote
    out = [
        _fence_trigger_sql(),
        f"SELECT RAISE(ABORT, '{_RMI_ABORT_FENCE}') WHERE changes() <> 1",
        "UPDATE read_model_generations SET page_progress ="
        ' NEW."new_progress", updated_at = NEW."updated_at"'
        ' WHERE generation = NEW."generation" AND state = \'building\''
        ' AND store_incarnation = NEW."incarnation"'
        ' AND page_progress = NEW."old_progress"',
        f"SELECT RAISE(ABORT, '{_RMI_ABORT_POSITION}') WHERE changes() <> 1",
    ]
    for table, groups in plan_shape:
        shape = shapes[table]
        stage = "temp." + q(_staging_ddl(shape, table)[0])
        target = q(table)
        # SQLite 3.45.1 stops the row-value IN seek at generation when
        # that integer leads a mixed-type key. Put the first text column
        # first on both sides so deletes and updates seek the entire key.
        # The staging index and bound rows stay in primary-key order.
        key = ", ".join(q(c) for c in shape.pk[1:] + shape.pk[:1])
        out.append(f"DELETE FROM {target} WHERE ({key}) IN (SELECT {key}"
                   f" FROM {stage} WHERE \"_op\" = 'd' AND \"_grp\" = 0)")
        for group, changed in enumerate(groups):
            if len(changed) == 1:
                columns = q(changed[0])
            else:
                columns = "(" + ", ".join(q(c) for c in changed) + ")"
            picks = ", ".join(f"s.{q(c)}" for c in changed)
            join = " AND ".join(f"s.{q(c)} = {target}.{q(c)}"
                                for c in shape.pk)
            out.append(
                f"UPDATE {target} SET {columns} = (SELECT {picks}"
                f" FROM {stage} AS s WHERE s.\"_op\" = 'u'"
                f" AND s.\"_grp\" = {group} AND {join})"
                f" WHERE ({key}) IN (SELECT {key} FROM {stage}"
                f" WHERE \"_op\" = 'u' AND \"_grp\" = {group})")
        columns = ", ".join(q(c) for c in shape.columns)
        out.append(f"INSERT INTO {target} ({columns}) SELECT {columns}"
                   f" FROM {stage} WHERE \"_op\" = 'i' AND \"_grp\" = 0"
                   ' ORDER BY "_ord"')
    if fence_record:
        match = ('generation = NEW."generation"'
                 ' AND provider = NEW."fr_provider" AND kind = NEW."fr_kind"'
                 ' AND fence_key = NEW."fr_key" AND lo_id = NEW."fr_lo"')
        out.append('UPDATE read_model_fences SET hi_id = NEW."fr_hi",'
                   f' fence_seq = NEW."fr_seq" WHERE {match}')
        out.append(
            "INSERT INTO read_model_fences (generation, provider, kind,"
            " fence_key, lo_id, hi_id, fence_seq) SELECT NEW.\"generation\","
            ' NEW."fr_provider", NEW."fr_kind", NEW."fr_key", NEW."fr_lo",'
            ' NEW."fr_hi", NEW."fr_seq" WHERE NOT EXISTS (SELECT 1 FROM'
            f" main.read_model_fences WHERE {match})")
    return out


def _trigger_ddl(shapes: "dict[str, _TableShape]", plan_shape, *,
                 fence_record: bool) -> "tuple[str, str]":
    """The installation trigger's name and its ``CREATE TEMP TRIGGER``. The
    name carries a digest of the operation shape (table order, staging
    names, update groups, whether a fence record is written) and of
    ``_RMI_GENERATOR_VERSION``."""
    identity = [_RMI_GENERATOR_VERSION, bool(fence_record), [
        [table, _staging_ddl(shapes[table], table)[0],
         [list(changed) for changed in groups]]
        for table, groups in plan_shape]]
    name = f"{_RMI_PREFIX}t_{_rmi_digest(identity)}"
    body = "".join(statement + "; " for statement in _trigger_statements(
        shapes, plan_shape, fence_record=fence_record))
    return name, (f"CREATE TEMP TRIGGER {_quote(name)} INSTEAD OF INSERT"
                  f" ON temp.{_quote(_RMI_VIEW)} BEGIN {body}END")


def _stored_form(ddl: str) -> str:
    """How ``temp.sqlite_master.sql`` stores a generated ``CREATE TEMP …``
    (without ``TEMP``; the generators never qualify a created name), so an
    intact object compares equal."""
    if ddl.startswith("CREATE TEMP "):
        return "CREATE " + ddl[len("CREATE TEMP "):]
    return ddl


def _stage_plan(conn, shapes: "dict[str, _TableShape]",
                ops: "Sequence[_TableOps]") -> None:
    """Empty each planned table's staging and fill it with the plan's
    operations, in multi-row chunks within the parameter floor (the three
    metadata columns counted). Temp-only writes: in autocommit they take no
    ``main`` lock."""
    q = _quote
    for op in ops:
        shape = shapes[op.table]
        stage = "temp." + q(_staging_ddl(shape, op.table)[0])
        width = len(shape.columns) + 3
        chunk = max(1, min(PAGE_INSTALL_CHUNK_ROWS,
                           _SQLITE_PARAMETER_FLOOR // width))
        keys = [shape.columns.index(c) for c in shape.pk]
        rows: "list[tuple]" = []

        def staged(kind, group, order, pk, changed=(), values=()):
            row = [None] * len(shape.columns)
            for column, value in zip(changed, values):
                row[shape.columns.index(column)] = value
            for index, value in zip(keys, pk):
                row[index] = value
            return (kind, group, order, *row)

        for pk in op.deletes:
            rows.append(staged("d", 0, None, pk))
        for group, (changed, updates) in enumerate(op.updates):
            for values in updates:
                rows.append(staged("u", group, None, values[len(changed):],
                                   changed, values[:len(changed)]))
        for order, image in enumerate(op.inserts):
            rows.append(("i", 0, order, *image))
        conn.execute(f"DELETE FROM {stage}")
        marks = "(" + ", ".join("?" for _ in range(width)) + ")"
        whole = len(rows) - len(rows) % chunk
        if whole:
            conn.executemany(
                f"INSERT INTO {stage} VALUES " + ", ".join(
                    marks for _ in range(chunk)),
                [tuple(itertools.chain.from_iterable(rows[i:i + chunk]))
                 for i in range(0, whole, chunk)])
        if whole < len(rows):
            conn.executemany(f"INSERT INTO {stage} VALUES {marks}",
                             rows[whole:])


def _install_parameters(*, generation_id: int, old_progress: str,
                        new_progress: str, updated_at: str,
                        fence_params: dict, fence_record) -> dict:
    """The install statement's parameters: the fence's (``_fence_params``),
    the generation's compare-and-set and progress texts, and the page fence
    record ``(provider, kind, key, lo, hi, fence sequence)`` or None."""
    params = dict(fence_params)
    params.update(generation=generation_id, old_progress=old_progress,
                  new_progress=new_progress, updated_at=updated_at)
    params.update(zip(_FENCE_RECORD_COLUMNS,
                      fence_record or (None,) * len(_FENCE_RECORD_COLUMNS)))
    return params


_STMT_API: "tuple | None" = None
_STMT_API_RESOLVED = False


def _statement_api():
    """``sqlite3_next_stmt``, ``sqlite3_stmt_busy`` and
    ``sqlite3_stmt_readonly`` from the stdlib extension's own SQLite, or
    None where ``_lib_wal_checkpoint``'s plumbing is unavailable (a
    non-CPython or free-threaded build)."""
    global _STMT_API, _STMT_API_RESOLVED
    if _STMT_API_RESOLVED:
        return _STMT_API
    _STMT_API_RESOLVED = True
    try:
        import _lib_wal_checkpoint
        if _lib_wal_checkpoint._db_status_function() is None:
            return None
        import _sqlite3
        import ctypes
        lib = ctypes.CDLL(_sqlite3.__file__)
        next_stmt = lib.sqlite3_next_stmt
        next_stmt.argtypes = (ctypes.c_void_p, ctypes.c_void_p)
        next_stmt.restype = ctypes.c_void_p
        busy = lib.sqlite3_stmt_busy
        busy.argtypes = (ctypes.c_void_p,)
        busy.restype = ctypes.c_int
        readonly = lib.sqlite3_stmt_readonly
        readonly.argtypes = (ctypes.c_void_p,)
        readonly.restype = ctypes.c_int
        _STMT_API = (next_stmt, busy, readonly)
    except (ImportError, OSError, AttributeError):
        _STMT_API = None
    return _STMT_API


def _live_write_statement(conn) -> "bool | None":
    """Whether a write statement is live on ``conn`` (stepped and not yet
    reset or finalized): it holds the writer lock even in autocommit. A
    live read statement does not count. None when the statement walk is
    unavailable, which includes a connection handle that cannot be read
    (``take_frames``' guard)."""
    api = _statement_api()
    if api is None:
        return None
    import _lib_wal_checkpoint
    try:
        handle = _lib_wal_checkpoint._connection_handle(conn)
    except (ValueError, OverflowError):
        return None
    if handle is None:
        return None
    next_stmt, busy, readonly = api
    statement = next_stmt(handle, None)
    while statement:
        if busy(statement) and not readonly(statement):
            return True
        statement = next_stmt(handle, statement)
    return False


#: The direct page an applier call on this thread writes into (set around
#: a split page's ``bootstrap_page``; None otherwise).
_PAGE_ROWS: "contextvars.ContextVar[PageRows | None]" = contextvars.ContextVar(
    "read_model_page_rows", default=None)


# ── #1181: enrolment as one bounded statement ────────────────────────────────

#: The enrolment's reserved TEMP object prefix (§5.4), apart from the page
#: installer's ``_RMI_PREFIX``.
_RME_PREFIX = "_cctally_rme_"
_RME_RESUME_VIEW = _RME_PREFIX + "resume"
_RME_REPLACE_VIEW = _RME_PREFIX + "replace"
#: The replacement's write-time cut: head, parent, pending and each
#: relation's upper key, captured first (deliberately without a key).
_RME_CUT = _RME_PREFIX + "cut"
#: Changes every enrolment trigger name when a generated program changes.
_RME_GENERATOR_VERSION = 1
#: The designated trigger aborts (``SQLITE_CONSTRAINT_TRIGGER``, 1811).
_RME_ABORT_STALE = "cctally-read-model-enrol:stale"
_RME_ABORT_VALUE = "cctally-read-model-enrol:value"
_RME_ABORT_SHADOW = "cctally-read-model-enrol:shadow"
#: Dispatches per enrolment before a stale call is ``raced`` (Q3).
_RME_ATTEMPTS = 3
#: Tables an enrolment program writes or reads by an unqualified name: a
#: TEMP trigger on any of them is refused, whatever its name (§5.1 step 1).
_RME_GUARDED_TABLES = frozenset(
    name.encode().lower() for name in (
        "accounting_feed_consumers", "read_model_generations",
        "read_model_fences", _RME_CUT))
_RME_VIEWS = frozenset(
    name.encode().lower() for name in (_RME_RESUME_VIEW, _RME_REPLACE_VIEW))
#: The snapshot's twelve consumer columns (§5.2), as the guard's
#: parameter names; replacement never compares ``staged_through_seq``.
_RME_CONSUMER_COLUMNS = (
    ("format", "s_format"), ("kernel_version", "s_kernel"),
    ("store_incarnation", "s_cinc"), ("feed_epoch", "s_cepoch"),
    ("acknowledged_seq", "s_ack"), ("staged_through_seq", "s_staged"),
    ("page_seq", "s_page"), ("lease_owner", "s_owner"),
    ("lease_token", "s_ltoken"), ("lease_until", "s_until"),
    ("state", "s_cstate"), ("failed_token", "s_failed"))
#: Every enrolment statement's guard parameters.
_RME_GUARD_PARAMS = (
    "provider", "name", "digest", "format", "kernel", "s_armed", "s_rstate",
    "s_rtoken", "s_fn", "s_epoch", "s_inc", "s_cn",
    *(param for _column, param in _RME_CONSUMER_COLUMNS),
    "s_vbase", "s_acki", "s_valid")
_RME_RESUME_PARAMS = _RME_GUARD_PARAMS + (
    "holder", "token", "until", "old_token", "ack", "staged", "page")
_RME_REPLACE_PARAMS = _RME_GUARD_PARAMS + (
    "holder", "token", "until", "page", "stamp", "feed_format", "speed",
    "identity", "producer")


def _rme_literal(text: str) -> str:
    return "'" + str(text).replace("'", "''") + "'"


def _rme_armed_sql() -> str:
    """``db._RM_ARMED`` with every table qualified ``main.``."""
    return ("(EXISTS (SELECT 1 FROM main.schema_migrations WHERE name = "
            f"{_rme_literal(db.ACCOUNTING_READ_MODELS_MIGRATION)})"
            " AND EXISTS (SELECT 1 FROM main.cache_meta WHERE key = "
            f"{_rme_literal(db.ACCOUNTING_FEED_ARMED_KEY)}))")


_RME_INCARNATION = ("(SELECT value FROM main.cache_meta"
                    " WHERE key = 'cache_incarnation_id')")


def _rme_k5(prefix: str = "NEW.") -> str:
    p = prefix
    return (f"store_incarnation = {p}\"s_inc\" AND projection_format ="
            f" {p}\"format\" AND kernel_version = {p}\"kernel\" AND provider ="
            f" {p}\"provider\" AND pricing_digest = {p}\"digest\"")


def _rme_k6_target(columns: str) -> str:
    """The newest K6 ``building`` or ``active`` row (``target_generation``
    under the snapshot's incarnation and epoch)."""
    return (f"SELECT {columns} FROM main.read_model_generations WHERE "
            + _rme_k5() + " AND feed_epoch = NEW.\"s_epoch\""
            " AND state IN ('building', 'active')"
            " ORDER BY generation DESC LIMIT 1")


def _rme_cut(key: str) -> str:
    # The cut is named literally (``_RME_CUT``), so the dynamic-read census
    # sees a fixed target.
    return ('(SELECT v FROM temp."_cctally_rme_cut"'
            f" WHERE k = {_rme_literal(key)})")


def _rme_guards(mode: str, relations: "tuple[str, ...]") -> "list[str]":
    """The stale guard, then the presence-aware value guard (§5.4)."""
    state = ("(SELECT {} FROM main.accounting_provider_state"
             " WHERE provider = NEW.\"provider\")")
    feed = ("(SELECT {} FROM main.accounting_feed_state"
            " WHERE provider = NEW.\"provider\")")
    consumer = ("(SELECT {} FROM main.accounting_feed_consumers"
                " WHERE name = NEW.\"name\")")
    equal = [
        f"{_rme_armed_sql()} IS NEW.\"s_armed\"",
        f"{state.format('state')} IS NEW.\"s_rstate\"",
        f"{state.format('rebuild_token')} IS NEW.\"s_rtoken\"",
        f"{feed.format('count(*)')} IS NEW.\"s_fn\"",
        f"{feed.format('feed_epoch')} IS NEW.\"s_epoch\"",
        f"{_RME_INCARNATION} IS NEW.\"s_inc\"",
        f"{consumer.format('count(*)')} IS NEW.\"s_cn\""]
    for column, param in _RME_CONSUMER_COLUMNS:
        if mode == "replace" and column == "staged_through_seq":
            continue
        equal.append(f"{consumer.format(column)} IS NEW.\"{param}\"")
    equal.append(
        "(CASE WHEN NEW.\"s_vbase\" THEN NEW.\"s_acki\" >= "
        f"{feed.format('floor_seq')} ELSE 0 END) IS NEW.\"s_valid\"")
    equal.append(
        "(CASE WHEN NEW.\"s_valid\" THEN EXISTS ("
        + _rme_k6_target("1") + ") ELSE 0 END) = "
        + ("1" if mode == "resume" else "0"))
    integer = "typeof({}) = 'integer'"
    values = [
        feed.format(integer.format("head_seq") + " AND "
                    + integer.format("floor_seq")),
        "(NEW.\"s_cn\" = 0 OR " + consumer.format(" AND ".join(
            integer.format(c) for c in (
                "format", "kernel_version", "acknowledged_seq",
                "staged_through_seq", "page_seq"))) + ")"]
    if mode == "resume":
        values.append("(" + _rme_k6_target(" AND ".join(
            integer.format(c) for c in (
                "generation", "projection_format", "kernel_version",
                "target_seq", "applied_seq"))) + ")")
    else:
        values.extend(
            f"(SELECT COALESCE(MAX(rowid), 0) FROM main.{_quote(r)})"
            " < 9223372036854775807" for r in relations)
    return [
        f"SELECT RAISE(ABORT, {_rme_literal(_RME_ABORT_STALE)})"
        f" WHERE NOT COALESCE(({' AND '.join(equal)}), 0)",
        f"SELECT RAISE(ABORT, {_rme_literal(_RME_ABORT_VALUE)})"
        f" WHERE NOT COALESCE(({' AND '.join(values)}), 0)"]


def _rme_resume_statements() -> "list[str]":
    return _rme_guards("resume", ()) + [
        "UPDATE accounting_feed_consumers SET lease_owner = NEW.\"holder\","
        " lease_token = NEW.\"token\", lease_until = NEW.\"until\""
        " WHERE name = NEW.\"name\" AND acknowledged_seq = NEW.\"ack\""
        " AND staged_through_seq = NEW.\"staged\" AND page_seq = NEW.\"page\""
        " AND lease_token IS NEW.\"old_token\"",
        f"SELECT RAISE(ABORT, {_rme_literal(_RME_ABORT_STALE)})"
        " WHERE changes() <> 1"]


def _rme_progress_sql(relations: "tuple[str, ...]") -> str:
    """``json.dumps`` of ``_start_shadow``'s progress, by concatenation of
    proven integers (whose SQL text is Python's ``str(int)``)."""
    parts = [_rme_literal('{"phase": "pages", "start_seq": '), _rme_cut("head"),
             _rme_literal(', "relations": {')]
    for i, relation in enumerate(relations):
        if i:
            parts.append(_rme_literal(", "))
        parts.extend([_rme_literal(json.dumps(relation) + ': {"upper": '),
                      _rme_cut(f"u{i}"), _rme_literal(', "next": 1}')])
    parts.append(_rme_literal('}, "scopes": [], "versioned": null}'))
    return "(" + " || ".join(parts) + ")"


def _rme_replace_statements(relations: "tuple[str, ...]") -> "list[str]":
    head = _rme_cut("head")
    generations = "SELECT generation FROM main.read_model_generations WHERE "
    cut = [f"SELECT 'head', (SELECT head_seq FROM main.accounting_feed_state"
           " WHERE provider = NEW.\"provider\")",
           f"SELECT 'parent', ({generations}{_rme_k5()}"
           " AND state = 'active')",
           f"SELECT 'pending', ({generations}{_rme_k5()}"
           " AND state = 'bootstrap_pending'"
           " ORDER BY generation DESC LIMIT 1)"]
    cut.extend(f"SELECT 'u{i}', (SELECT COALESCE(MAX(rowid), 0)"
               f" FROM main.{_quote(r)})" for i, r in enumerate(relations))
    progress = _rme_progress_sql(relations)
    shadow = f"({generations}{_rme_k5()} AND state = 'building')"
    statements = _rme_guards("replace", relations) + [
        'DELETE FROM "_cctally_rme_cut"',
        'INSERT INTO "_cctally_rme_cut" (k, v) ' + " UNION ALL ".join(cut),
        "UPDATE accounting_feed_consumers SET format = NEW.\"format\","
        " kernel_version = NEW.\"kernel\","
        " store_incarnation = NEW.\"s_inc\", feed_epoch = NEW.\"s_epoch\","
        f" acknowledged_seq = {head}, staged_through_seq = {head},"
        " page_seq = NEW.\"page\", lease_owner = NEW.\"holder\","
        " lease_token = NEW.\"token\", lease_until = NEW.\"until\","
        " state = 'live', failed_token = NULL, failed_seq = NULL,"
        " failed_reason = NULL WHERE name = NEW.\"name\""
        " AND NEW.\"s_cn\" = 1",
        "INSERT INTO accounting_feed_consumers (name, provider, format,"
        " kernel_version, store_incarnation, feed_epoch, acknowledged_seq,"
        " staged_through_seq, page_seq, lease_owner, lease_token,"
        " lease_until, state) SELECT NEW.\"name\", NEW.\"provider\","
        " NEW.\"format\", NEW.\"kernel\", NEW.\"s_inc\", NEW.\"s_epoch\","
        f" {head}, {head}, NEW.\"page\", NEW.\"holder\", NEW.\"token\","
        " NEW.\"until\", 'live' WHERE NEW.\"s_cn\" = 0",
        "UPDATE read_model_generations SET state = 'failed',"
        f" updated_at = NEW.\"stamp\" WHERE {_rme_k5()}"
        " AND state = 'building'",
        "UPDATE read_model_generations SET state = 'building',"
        f" feed_epoch = NEW.\"s_epoch\", target_seq = {head},"
        f" applied_seq = 0, page_progress = {progress},"
        f" parent_generation = {_rme_cut('parent')},"
        " updated_at = NEW.\"stamp\""
        f" WHERE generation = {_rme_cut('pending')}",
        "INSERT INTO read_model_generations (provider, projection_format,"
        " feed_format, kernel_version, pricing_digest, speed_policy_version,"
        " store_identity, store_incarnation, feed_epoch, producer_version,"
        " parent_generation, target_seq, applied_seq, state, page_progress,"
        " created_at, updated_at) SELECT NEW.\"provider\", NEW.\"format\","
        " NEW.\"feed_format\", NEW.\"kernel\", NEW.\"digest\", NEW.\"speed\","
        " NEW.\"identity\", NEW.\"s_inc\", NEW.\"s_epoch\","
        f" NEW.\"producer\", {_rme_cut('parent')}, {head}, 0, 'building',"
        f" {progress}, NEW.\"stamp\", NEW.\"stamp\""
        f" WHERE {_rme_cut('pending')} IS NULL",
        f"SELECT RAISE(ABORT, {_rme_literal(_RME_ABORT_SHADOW)})"
        " WHERE (SELECT count(*) FROM main.read_model_generations"
        f" WHERE {_rme_k5()} AND state = 'building') <> 1"]
    for i, relation in enumerate(relations):
        key = (f"generation = {shadow} AND provider = NEW.\"provider\""
               f" AND kind = 'page' AND fence_key = {_rme_literal(relation)}"
               f" AND lo_id = {_rme_cut(f'u{i}')} + 1")
        statements += [
            f"UPDATE read_model_fences SET hi_id = {_TAIL_HI},"
            f" fence_seq = {head} WHERE {key}",
            "INSERT INTO read_model_fences (generation, provider, kind,"
            f" fence_key, lo_id, hi_id, fence_seq) SELECT {shadow},"
            f" NEW.\"provider\", 'page', {_rme_literal(relation)},"
            f" {_rme_cut(f'u{i}')} + 1, {_TAIL_HI}, {head} WHERE NOT EXISTS"
            f" (SELECT 1 FROM main.read_model_fences WHERE {key})"]
    return statements


def _rme_view_ddl(view: str, params: "tuple[str, ...]") -> str:
    return (f"CREATE TEMP VIEW {_quote(view)} AS SELECT "
            + ", ".join(f"NULL AS {_quote(c)}" for c in params))


def _rme_trigger(mode: str, relations: "tuple[str, ...]"
                 ) -> "tuple[str, str]":
    """An enrolment trigger's name and its ``CREATE TEMP TRIGGER``. The name
    carries a digest of ``_RME_GENERATOR_VERSION``; the replace trigger's
    also of the relation tuple its program embeds."""
    if mode == "resume":
        identity: list = [_RME_GENERATOR_VERSION, "resume"]
        view, statements = _RME_RESUME_VIEW, _rme_resume_statements()
    else:
        identity = [_RME_GENERATOR_VERSION, "replace", list(relations)]
        view = _RME_REPLACE_VIEW
        statements = _rme_replace_statements(relations)
    name = f"{_RME_PREFIX}t_{mode}_{_rmi_digest(identity)}"
    body = "".join(statement + "; " for statement in statements)
    return name, (f"CREATE TEMP TRIGGER {_quote(name)} INSTEAD OF INSERT"
                  f" ON temp.{_quote(view)} BEGIN {body}END")


def _rme_objects(relations: "tuple[str, ...]") -> list:
    """P5's wanted set: the cut, both views and both triggers."""
    resume, resume_ddl = _rme_trigger("resume", relations)
    replace, replace_ddl = _rme_trigger("replace", relations)
    return [
        (_RME_CUT, "table",
         f"CREATE TEMP TABLE {_quote(_RME_CUT)} (k TEXT, v INTEGER)"),
        (_RME_RESUME_VIEW, "view",
         _rme_view_ddl(_RME_RESUME_VIEW, _RME_RESUME_PARAMS)),
        (_RME_REPLACE_VIEW, "view",
         _rme_view_ddl(_RME_REPLACE_VIEW, _RME_REPLACE_PARAMS)),
        (resume, "trigger", resume_ddl), (replace, "trigger", replace_ddl)]


def _rme_insert_sql(view: str, params: "tuple[str, ...]") -> str:
    """The one enrolment statement: result-free, no ``RETURNING``."""
    return (f"INSERT INTO temp.{_quote(view)} ("
            + ", ".join(_quote(c) for c in params) + ") VALUES ("
            + ", ".join(f":{c}" for c in params) + ")")


def _enrol_relations(provider: str) -> "tuple[str, ...]":
    """``_relations(DEFAULT_APPLIER, provider)`` deduplicated in
    first-occurrence order: the set and order ``_start_shadow``'s dict
    emits."""
    return tuple(dict.fromkeys(_relations(DEFAULT_APPLIER, provider)))


def _enrol_preconditions(conn, relations: "tuple[str, ...]") -> None:
    """§5.1 step 1, before any unqualified read: P1 (idle, legacy
    transaction control, no live write statement), P4 (no TEMP shadow) and
    the attachment check (no TEMP trigger on a table the enrolment programs
    resolve unqualified; none on an enrolment view outside the reserved
    prefix)."""
    legacy = getattr(sqlite3, "LEGACY_TRANSACTION_CONTROL", None)
    if conn.in_transaction or (
            legacy is not None
            and getattr(conn, "autocommit", legacy) != legacy):
        raise _InstallerInvariant(
            "read-model enrolment on a connection inside a transaction or "
            "outside legacy transaction control")
    if _live_write_statement(conn) is True:
        raise _InstallerInvariant(
            "read-model enrolment beside a live write statement")
    _no_shadow(conn, relations)
    for name, table in conn.execute(
            "SELECT name, tbl_name FROM temp.sqlite_master"
            " WHERE type = 'trigger'").fetchall():
        target = str(table).encode().lower()
        if target in _RME_GUARDED_TABLES or (
                target in _RME_VIEWS
                and not str(name).startswith(_RME_PREFIX)):
            raise _InstallerInvariant(
                f"a TEMP trigger {name} is attached to {table} on the owner "
                "connection")


def _enrol_route(conn, relations: "tuple[str, ...]") -> "tuple[str, str]":
    """§5.6: ``("statement", "")`` with the reserved objects as generated
    (P5), or ``("explicit", why)``."""
    counting = int(conn.execute("PRAGMA count_changes").fetchone()[0])
    walk = _live_write_statement(conn)
    if walk is None and counting:
        raise _InstallerInvariant(
            "read-model enrolment cannot inspect its statements and "
            "count_changes is on")
    if walk is None:
        return "explicit", "no-statement-walk"
    if not _memory_temp(conn):
        return "explicit", "temp-store"
    if str(conn.execute("PRAGMA journal_mode").fetchone()[0]
           ).lower() != "wal":
        return "explicit", "journal-mode"
    _ensure_install_objects(conn, _rme_objects(relations), prefix=_RME_PREFIX)
    return "statement", ""


def _enrol_dispatch(conn, sql: str, params) -> "sqlite3.Cursor":
    """The one statement execute of an enrolment attempt (a test seam)."""
    return conn.execute(sql, params)


def _rme_abort(exc: BaseException, message: str) -> bool:
    return (isinstance(exc, sqlite3.IntegrityError)
            and _sqlite_code(exc) == 1811 and str(exc) == message)


def _enrol_snapshot(conn, provider: str, digest: str, name: str):
    """§5.2: one autocommit ``SELECT``, fully fetched, of every decision
    input, every table qualified ``main.``."""
    gen = ", ".join(f"g.{c.strip()}" for c in _GEN_COLUMNS.split(","))
    consumer = ", ".join(f"c.{column}" for column, _p in _RME_CONSUMER_COLUMNS)
    rows = conn.execute(
        f"SELECT {_rme_armed_sql()}, r.state, r.rebuild_token,"
        " f.provider IS NOT NULL, f.feed_epoch, f.head_seq, f.floor_seq,"
        f" {_RME_INCARNATION}, c.name IS NOT NULL, {consumer}, {gen}"
        " FROM (SELECT 1) AS one"
        " LEFT JOIN main.accounting_provider_state AS r"
        " ON r.provider = :provider"
        " LEFT JOIN main.accounting_feed_state AS f ON f.provider = :provider"
        " LEFT JOIN main.accounting_feed_consumers AS c ON c.name = :name"
        f" LEFT JOIN (SELECT {_GEN_COLUMNS} FROM main.read_model_generations"
        f" WHERE store_incarnation = {_RME_INCARNATION}"
        " AND projection_format = :format AND kernel_version = :kernel"
        " AND provider = :provider AND pricing_digest = :digest"
        " AND feed_epoch = (SELECT feed_epoch FROM main.accounting_feed_state"
        " WHERE provider = :provider) AND state IN ('building', 'active')"
        " ORDER BY generation DESC LIMIT 1) AS g ON 1",
        {"provider": provider, "name": name, "digest": digest,
         "format": PROJECTION_FORMAT, "kernel": KERNEL_VERSION}).fetchall()
    if len(rows) != 1:
        raise RuntimeError("the enrolment snapshot is not one row")
    return rows[0]


def _enrol_decide(row, *, provider: str, digest: str, name: str,
                  holder: str, moment: float, seen):
    """§5.3: today's decision over the snapshot, in today's order. Returns
    ``(mode, guard params, decoded)``; ``decoded`` is ``(incarnation,
    epoch, ack, staged, page)`` (resume) or ``(incarnation, epoch, None,
    None, page)`` (replace). Raises today's refusals and decode errors."""
    armed, r_state, r_token, f_present, f_epoch, f_head, f_floor = row[:7]
    incarnation, c_present = row[7], row[8]
    c = row[9:21]
    gen = row[21:]
    (c_format, c_kernel, c_inc, c_epoch, c_ack, c_staged, c_page, c_owner,
     c_ltoken, c_until, c_state, c_failed) = c
    if not armed or r_state is None:
        raise FenceRefused("disarmed")
    if r_state != "ready":
        raise FenceRefused("rebuilding")
    epoch, head, floor = None if not f_present else (
        f_epoch, int(f_head), int(f_floor))
    if incarnation is None:
        raise FenceRefused("disarmed")
    if (c_present and c_ltoken is not None and c_until is not None
            and c_until > _iso(moment) and c_owner != holder
            and (seen is None
                 or (c_owner, c_ltoken, c_until) != tuple(seen))):
        raise FenceRefused("raced")
    if (c_present and c_failed is not None and c_failed == r_token
            and int(c_format) == PROJECTION_FORMAT
            and int(c_kernel) == KERNEL_VERSION):
        raise FenceRefused("failed")
    vbase = bool(c_present and c_state == "live" and c_epoch == epoch
                 and c_inc == incarnation and int(c_kernel) == KERNEL_VERSION
                 and int(c_format) == PROJECTION_FORMAT)
    acki = int(c_ack) if vbase else None
    valid = vbase and acki >= floor
    target = _generation_from(gen) if valid and gen[0] is not None else None
    params = {"provider": provider, "name": name, "digest": digest,
              "format": PROJECTION_FORMAT, "kernel": KERNEL_VERSION,
              "s_armed": 1, "s_rstate": r_state, "s_rtoken": r_token,
              "s_fn": 1, "s_epoch": epoch, "s_inc": incarnation,
              "s_cn": 1 if c_present else 0,
              "s_vbase": int(vbase), "s_acki": acki, "s_valid": int(valid)}
    for (_column, param), value in zip(_RME_CONSUMER_COLUMNS, c):
        params[param] = value
    if valid and target is not None:
        ack, staged, page = int(c_ack), int(c_staged), int(c_page)
        params.update(ack=ack, staged=staged, page=page, old_token=c_ltoken)
        return "resume", params, (incarnation, epoch, ack, staged, page)
    page = 0 if not c_present else int(c_page) + 1
    params["page"] = page
    return "replace", params, (incarnation, epoch, None, None, page)


def _enrol_statement(conn, hold: "_EnrolHold", provider: str, digest: str,
                     name: str, holder: str, moment: float, seen,
                     relations: "tuple[str, ...]") -> ConsumerFence:
    """The statement route (§5.1 step 4): up to ``_RME_ATTEMPTS`` attempts
    of snapshot, decision and one dispatch, under one token and until."""
    token = uuid.uuid4().hex
    until = _iso(moment + LEASE_SECONDS)
    common = {"holder": holder, "token": token, "until": until}
    replace_extra = {"stamp": _iso(moment),
                     "feed_format": db.ACCOUNTING_FEED_FORMAT,
                     "speed": SPEED_POLICY_VERSION,
                     "identity": _store_identity(conn),
                     "producer": PRODUCER_VERSION}
    for _attempt in range(_RME_ATTEMPTS):
        row = _enrol_snapshot(conn, provider, digest, name)
        mode, params, decoded = _enrol_decide(
            row, provider=provider, digest=digest, name=name, holder=holder,
            moment=moment, seen=seen)
        params.update(common)
        if mode == "resume":
            sql = _rme_insert_sql(_RME_RESUME_VIEW, _RME_RESUME_PARAMS)
        else:
            params.update(replace_extra)
            sql = _rme_insert_sql(_RME_REPLACE_VIEW, _RME_REPLACE_PARAMS)
        if not _enrol_attempt(conn, hold, sql, params):
            continue
        incarnation, epoch, ack, staged, page = decoded
        if mode == "replace":
            receipt = conn.execute(
                "SELECT acknowledged_seq, staged_through_seq, page_seq"
                " FROM main.accounting_feed_consumers"
                " WHERE name = ? AND lease_token = ?",
                (name, token)).fetchall()
            if not receipt:
                raise FenceRefused("raced")
            ack, staged, page = (int(v) for v in receipt[0])
        return ConsumerFence(name, provider, digest, token, holder,
                             PROJECTION_FORMAT, KERNEL_VERSION, incarnation,
                             epoch, ack, staged, page, until)
    raise FenceRefused("raced")


def _enrol_settle(conn, hold: "_EnrolHold", t0: float, cursor=None) -> bool:
    """Release a dispatch that did not prove release at its return: close
    ``cursor``, roll back any open transaction and check release again. The
    hold runs to the cleanup's end, recorded uncommitted, and unbounded when
    release stays unproven (an interrupted cleanup re-raises after the
    record). Returns whether release was proven."""
    proven = False
    try:
        if cursor is not None:
            cursor.close()
        if conn.in_transaction:
            conn.rollback()
        proven = (not conn.in_transaction
                  and _live_write_statement(conn) is False)
    except Exception:
        proven = False
    finally:
        held = (time.monotonic() - t0) * 1000.0
        if proven:
            hold.record(held, committed=False)
        else:
            hold.record_unbounded(held)
    return proven


def _enrol_attempt(conn, hold: "_EnrolHold", sql: str, params) -> bool:
    """One dispatch (§5.5, statement route). Returns True on a confirmed
    commit (counted, WAL notified, connection restored) and False on a
    ``:stale`` abort; raises ``ValueError`` on ``:value``,
    ``_InstallerInvariant`` on an unproven release, an unexpected exception
    or a failed restoration, and re-raises any other SQLite error, and any
    ``BaseException`` that is not an ``Exception``, unchanged."""
    _arm_wal_checkpoints(conn)
    changed: "dict[str, Any]" = {}
    restored = False
    error = None

    def restore(raising: bool) -> None:
        failures: list = []
        if "count_changes" in changed:
            try:
                conn.execute(
                    f"PRAGMA count_changes = {int(changed['count_changes'])}")
            except Exception as exc:
                failures.append(exc)
        if "isolation_level" in changed:
            try:
                conn.isolation_level = changed["isolation_level"]
            except Exception as exc:
                failures.append(exc)
        if failures and raising:
            raise _InstallerInvariant(
                "the read-model enrolment could not restore its "
                "connection") from failures[0]

    try:
        if conn.isolation_level is not None:
            changed["isolation_level"] = conn.isolation_level
            conn.isolation_level = None
        counting = int(conn.execute("PRAGMA count_changes").fetchone()[0])
        if counting:
            changed["count_changes"] = counting
            conn.execute("PRAGMA count_changes = 0")
        t0 = time.monotonic()
        try:
            cursor = _enrol_dispatch(conn, sql, params)
        except sqlite3.Error as exc:
            t1 = time.monotonic()
            if not conn.in_transaction and _live_write_statement(conn) is False:
                hold.record((t1 - t0) * 1000.0, committed=False)
            elif not _enrol_settle(conn, hold, t0):
                raise _InstallerInvariant(
                    "the read-model enrolment left its connection holding "
                    "a lock") from exc
            if _rme_abort(exc, _RME_ABORT_STALE):
                return False
            if _rme_abort(exc, _RME_ABORT_VALUE):
                raise ValueError(
                    "the read-model enrolment met a non-integer store "
                    "value") from exc
            raise
        except BaseException as exc:
            t1 = time.monotonic()
            if not conn.in_transaction and _live_write_statement(conn) is False:
                hold.record((t1 - t0) * 1000.0, committed=False)
            else:
                _enrol_settle(conn, hold, t0)
            if isinstance(exc, Exception):
                raise _InstallerInvariant(
                    "the read-model enrolment call raised") from exc
            raise
        # The hold ends at the call's return; the checks below never
        # lengthen it.
        t1 = time.monotonic()
        if (cursor.description is None and not conn.in_transaction
                and _live_write_statement(conn) is False):
            hold.record((t1 - t0) * 1000.0, committed=True)
            restored = True
            try:
                _wal_after_commit(conn)
            finally:
                restore(True)
            return True
        _enrol_settle(conn, hold, t0, cursor)
        raise _InstallerInvariant(
            "the read-model enrolment did not complete in one statement")
    except BaseException as exc:
        error = exc
        raise
    finally:
        if not restored:
            restore(error is None or isinstance(error, Exception))


def page_rows() -> "PageRows | None":
    """The pending map of the direct bootstrap page this applier call
    prepares (§1 F3.9 Q8), or None when the call writes its connection."""
    return _PAGE_ROWS.get()


@contextlib.contextmanager
def _page_rows(rows: PageRows):
    token = _PAGE_ROWS.set(rows)
    try:
        yield
    finally:
        _PAGE_ROWS.reset(token)


class _PagePreparer:
    """A private, read-only connection to one store, on which a direct page
    is prepared (module comment above ``PAGE_INSTALL_CHUNK_ROWS``).

    Its ``main`` is an in-memory database and the store is attached
    read-only as ``src``. The page's applier reads the store through its
    ``PageRows`` and writes nothing here (§1 F3.9 Q8): no TEMP object
    exists on this connection. Any write fails on the read-only store.

    #862 §1 F3.1: the store stays attached for one funded burst of pages
    (one projector run), so its schema is parsed once per burst rather than
    once per page (D-TC3 Q1: 40 s of the 80 s offline regression). It is
    detached when the burst ends (``release``: the owner yields or exits)
    and at a page that meets a maintenance fence, so an idle preparer never
    holds the store against a repair. Each page still reads in its own
    fresh read transaction. The page tables' shapes are kept until the
    store's file identity (``_page_preparer``) or schema (``current``)
    changes."""

    def __init__(self, path: str, tables: "Sequence[str]"):
        self.path = path
        self.tables = tuple(tables)
        self.identity = _file_identity(path)
        self.lock = threading.Lock()
        self.uri = "file:" + urllib.parse.quote(path) + "?mode=ro"
        self.attached = False
        self.conn = sqlite3.connect(":memory:", uri=True, isolation_level=None,
                                    timeout=10, check_same_thread=False)
        try:
            # Built inside a burst: the attachment stays for its pages.
            self._attach()
            self.schema_version = self._schema_version()
            self.shapes = {t: _table_shape(self.conn, "src", t)
                           for t in self.tables}
        except BaseException:
            self.conn.close()
            raise

    def _attach(self) -> None:
        if self.attached:
            return
        self.conn.execute("ATTACH DATABASE ? AS src", (self.uri,))
        self.attached = True
        self.conn.execute(
            f"PRAGMA src.cache_size = -{PAGE_PREPARE_CACHE_KIB}")
        self.conn.execute("PRAGMA src.mmap_size = 0")

    def _detach(self) -> None:
        """Drop the store's attachment (FIX12): outside a burst the
        preparer holds no descriptor of the store, so a maintenance drain
        (a repair, a quarantine) never waits on an idle preparer."""
        if not self.attached:
            return
        try:
            self.conn.execute("DETACH DATABASE src")
        except sqlite3.Error:
            return
        self.attached = False

    def _schema_version(self) -> int:
        return int(self.conn.execute(
            "PRAGMA src.schema_version").fetchone()[0])

    def current(self) -> bool:
        """Attach the store for this burst (once) and answer whether the
        kept table shapes still match its schema (False: rebuild)."""
        self._attach()
        return self._schema_version() == self.schema_version

    def release(self) -> None:
        """End the burst: detach the store; the table shapes stay."""
        self._detach()

    def rows(self) -> PageRows:
        """A fresh pending map for one page, over this connection's
        snapshot of the store."""
        return PageRows(self.conn, "src", tables=self.tables,
                        shapes=self.shapes)

    def begin(self) -> None:
        # The store is attached for the burst (``release`` detaches it).
        # Deferred: the page's own snapshot is taken by its first read and
        # kept by every later one until ``end``.
        self._attach()
        self.conn.execute("BEGIN")

    def end(self) -> None:
        """End the page's read transaction (its snapshot); the store stays
        attached for the burst (F3.1)."""
        try:
            if self.conn.in_transaction:
                self.conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass

    def close(self) -> None:
        try:
            self.conn.close()
        except sqlite3.Error:
            pass


#: Per store path: this process's page preparer (opened on a store's first
#: split page, closed when a generation's page phase ends here).
_PAGE_PREPARERS: "dict[str, _PagePreparer]" = {}
_PAGE_PREPARERS_LOCK = threading.Lock()


def _page_tables(applier) -> "tuple[str, ...]":
    return tuple(getattr(applier, "page_tables", None) or ())


def _page_preparer(path: str, tables: "tuple[str, ...]") -> _PagePreparer:
    with _PAGE_PREPARERS_LOCK:
        prep = _PAGE_PREPARERS.get(path)
        if prep is not None and (prep.tables != tables
                                 or prep.identity != _file_identity(path)):
            _PAGE_PREPARERS.pop(path, None)
            prep.close()
            prep = None
        if prep is None:
            prep = _PagePreparer(path, tables)
            _PAGE_PREPARERS[path] = prep
        return prep


def _drop_page_preparer(path: str) -> None:
    with _PAGE_PREPARERS_LOCK:
        prep = _PAGE_PREPARERS.pop(path, None)
    if prep is not None:
        with prep.lock:
            prep.close()


#: The stores this thread's current burst attached (#862 §1 F3.1), so the
#: burst's end detaches them without a statement on the owner's connection.
_PAGE_BURST = threading.local()


def _burst_attached(path: str) -> None:
    paths = getattr(_PAGE_BURST, "paths", None)
    if paths is None:
        paths = _PAGE_BURST.paths = set()
    paths.add(path)


def _release_page_preparer(path: str) -> None:
    """End the store's burst (#862 §1 F3.1): its preparer, if any, detaches
    the store and keeps its table shapes for the next burst."""
    with _PAGE_PREPARERS_LOCK:
        prep = _PAGE_PREPARERS.get(path)
    if prep is not None:
        with prep.lock:
            prep.release()


def _end_page_burst() -> None:
    """Detach every store this thread's burst attached."""
    paths = getattr(_PAGE_BURST, "paths", None)
    while paths:
        _release_page_preparer(paths.pop())


def _maintenance_fenced(path: str) -> bool:
    """Whether a maintenance fence (a keeper-yield request, a repair or a
    quarantine) stands on the store (``_lib_wal_checkpoint.live_fence``).
    A fence that cannot be read counts as standing: the page then attaches
    for itself alone, as every page did before F3.1."""
    try:
        import _lib_wal_checkpoint
        return _lib_wal_checkpoint.live_fence(path) is not None
    except Exception:  # noqa: BLE001 — unknown is a fence
        return True


def _page_position_holds(generation: "Generation | None", relation: str,
                         lo: int, upper: int) -> bool:
    """Whether ``generation`` is still building and its page phase still
    stands at ``lo`` of ``relation`` (whose upper key is ``upper``)."""
    if generation is None or generation.state != "building":
        return False
    prog = generation.progress
    info = (prog.get("relations") or {}).get(relation)
    return (prog.get("phase") == "pages" and info is not None
            and int(info["next"]) == lo and int(info["upper"]) == upper)


def _page_hi(conn, relation: str, lo: int, upper: int, width: int) -> int:
    """The page's upper id: its ``width``-th row's, or ``upper`` when fewer
    rows remain."""
    row = conn.execute(
        f"SELECT rowid FROM {relation} WHERE rowid BETWEEN ? AND ?"
        " ORDER BY rowid LIMIT 1 OFFSET ?",
        (lo, upper, width - 1)).fetchone()
    return upper if row is None else int(row[0])


def _past(deadline: "float | None") -> bool:
    return deadline is not None and time.monotonic() >= deadline


def _prepare_failed(path: str, generation: Generation,
                    exc: BaseException) -> None:
    """A page preparation failed on the store's own error (FIX12): below
    ``PAGE_PREPARE_ATTEMPTS`` consecutive failures of the generation's
    pages the page is yielded untouched (``_PageYielded``), to be prepared
    again outside the lock on a later tick; at the bound it is prepared
    inside its transaction (this returns), with a diagnostic line."""
    key = (path, generation.generation)
    failures = _PAGE_PREPARE_FAILURES.get(key, 0) + 1
    if failures < PAGE_PREPARE_ATTEMPTS:
        _PAGE_PREPARE_FAILURES[key] = failures
        _diagnostic("read-model-page-prepare", "retry",
                    provider=generation.provider,
                    detail=f"attempt={failures}", exc=exc)
        raise _PageYielded("prepare-error")
    _PAGE_PREPARE_FAILURES.pop(key, None)
    _diagnostic("read-model-page-prepare", "inline",
                provider=generation.provider, detail=f"attempts={failures}",
                exc=exc)


def _prepare_page(conn, applier, generation: Generation, f: ConsumerFence,
                  relation: str, lo: int, upper: int, width: int,
                  tables: "tuple[str, ...]", *,
                  tick_deadline: "float | None" = None,
                  ) -> "tuple[int, int, _PagePlan, Generation, str] | None":
    """Prepare one bootstrap page outside the writer lock: ``(hi, captured
    page fence, installation plan, the snapshot's generation, its raw
    page-progress text)``, or None when this page is prepared
    inside its transaction instead (no file-backed store, or
    ``PAGE_PREPARE_ATTEMPTS`` consecutive preparations failed on the
    store's own error). Raises ``_PageYielded`` when the preparation
    reaches ``tick_deadline`` (checked before it starts, inside its
    statements and when it ends: the page's progress is untouched) or
    fails below that bound, ``_FenceLost`` when the snapshot shows the page
    already moved, and ``_ApplyFailed`` for the applier's own error."""
    provider = generation.provider
    path = _store_identity(conn)
    if path == ":memory:" or not path:
        return None
    if _past(tick_deadline):
        raise _PageYielded("tick", late=True)
    started = time.monotonic()
    # F3.1: a page that meets a maintenance fence attaches for itself alone
    # and leaves the store detached, so the drain can proceed mid-burst.
    fenced = _maintenance_fenced(path)
    prep = None
    try:
        for _rebuild in range(2):
            prep = _page_preparer(path, tables)
            with prep.lock:
                if prep.current():
                    break
            # The store's schema changed under the kept shapes: rebuild.
            _drop_page_preparer(path)
            prep = None
        if prep is None:
            prep = _page_preparer(path, tables)
        _burst_attached(path)
    except sqlite3.Error as exc:
        if _is_lock_error(exc):
            raise
        _drop_page_preparer(path)
        _prepare_failed(path, generation, exc)
        return None
    failed = None
    late = False
    with prep.lock:
        if tick_deadline is not None:
            # The tick's deadline inside the preparation's statements.
            prep.conn.set_progress_handler(
                lambda: 1 if _past(tick_deadline) else 0,
                PAGE_PREPARE_PROGRESS_STEPS)
        try:
            prep.begin()
            m = prep.conn
            snapshot, raw_progress = _load_generation_raw(
                m, generation.generation)
            if (not _page_position_holds(snapshot, relation, lo, upper)
                    or store_incarnation(m) != f.store_incarnation):
                raise _FenceLost()
            head = feed_head(m, provider)
            hi = _page_hi(m, relation, lo, upper, width)
            rows = prep.rows()
            try:
                with _applying(generation.generation), _page_rows(rows):
                    applier.bootstrap_page(m, provider, relation, lo, hi,
                                           generation_id=generation.generation)
            except Exception as exc:
                if not _applier_error(exc):
                    raise
                raise _ApplyFailed(
                    None, f"page {relation} {lo}-{hi}", exc) from exc
            plan = rows.plan()
        except sqlite3.Error as exc:
            if _past(tick_deadline):
                late = True     # interrupted at the tick's deadline
            elif _is_lock_error(exc):
                raise
            else:
                failed = exc
        finally:
            if tick_deadline is not None:
                prep.conn.set_progress_handler(None, 0)
            prep.end()
            if fenced:
                prep.release()
    prepare_ms = (time.monotonic() - started) * 1000.0
    if late or (failed is None and _past(tick_deadline)):
        raise _PageYielded("tick", prepare_ms=prepare_ms, late=True)
    if failed is not None:
        # The preparer is rebuilt for the next attempt.
        _drop_page_preparer(path)
        _prepare_failed(path, generation, failed)
        return None
    _PAGE_PREPARE_FAILURES.pop((path, generation.generation), None)
    return hi, head, plan, snapshot, raw_progress


def bootstrap_step(conn, provider: str, generation_id: int, *,
                   budget: TxBudget = TxBudget(),
                   fence: "ConsumerFence | None" = None,
                   applier: "ProjectionApplier | None" = None,
                   progress: "ProjectorProgress | None" = None,
                   now: "float | None" = None,
                   tick_deadline: "float | None" = None) -> BootstrapProgress:
    """One bounded step of a shadow generation's bootstrap (§5.6).

    Pages: stable id ranges of each relation up to its upper key, each page
    installed by the applier with its page fence (the head at the page's
    snapshot) advancing ``page_seq``: in one fenced transaction for an
    applier without ``page_tables`` (or a page whose preparation keeps
    failing, the inline route), and otherwise prepared outside the writer
    lock (§1 F1.6) and installed by one autocommit statement (#1175,
    ``_install``: the generated trigger writes the page, its fence record
    and its next position inside one ``sqlite3_step``, or the explicit route
    on a connection the statement cannot use). The switch from pages to
    replay installs the same way, ungated. A
    split page keeps the inline page's bounds: at most its width in rows
    (``PAGE_IDS`` at most), and the tick's absolute ``tick_deadline``
    (``time.monotonic()``) carried through its preparation and its install
    admission; a page that reaches it, or whose preparation fails on the
    store's own error below ``PAGE_PREPARE_ATTEMPTS``, is yielded with its
    progress untouched (``yielded``) and prepared again on a later tick; a
    page whose predicted cost (its relation's cost per row times its width)
    exceeds the rest of a tick another split page already ran in is yielded
    the same way without being prepared (FIX13). Then
    queued scope recomputations (chunks with their own fences), then a
    fenced promotion at the staged position, never waiting for the feed head
    (ruling 2 of #862 I3): the events above it are applied in place on the
    active generation afterwards, under the per-side rule."""
    applier = applier or DEFAULT_APPLIER
    if applier is None or fence is None:
        raise ValueError("bootstrap_step needs an applier and a fence")
    progress = progress or ProjectorProgress(provider)
    generation, raw_progress = _load_generation_raw(conn, generation_id)
    if generation is None or generation.state != "building":
        raise _FenceLost()
    prog = generation.progress
    f = fence
    if prog.get("phase") == "pages":
        pending = [(rel, info) for rel, info in prog["relations"].items()
                   if info["next"] <= info["upper"]]
        if pending:
            relation, info = pending[0]
            lo = int(info["next"])
            width_key = (_store_identity(conn), generation_id, relation)
            width = max(1, min(PAGE_IDS, _PAGE_WIDTHS.get(
                width_key, PAGE_START_ROWS)))
            # D-TC1: the relation's first page is already the narrowest; a
            # later page after an owner-thread gap runs a fraction of it.
            ended = _PAGE_ENDS.get(width_key)
            after_gap = (ended is not None
                         and time.monotonic() - ended > PAGE_GAP_SECONDS)
            page_width = width if not after_gap else min(width, max(
                PAGE_START_ROWS, int(width * PAGE_POST_GAP_FRACTION)))
            upper = int(info["upper"])
            tables = _page_tables(applier)
            lib = _delivery_gate() if tables else None
            if lib is not None and lib.DELIVERY_GATE.install_deferred(
                    tick_deadline):
                # #862 §1 F3.2: an earlier announcement of this tick parked
                # a delivery, so the burst ended (Q2a), or a collection is
                # pending or running (Q2c); the page is prepared on a later
                # tick, after the deliveries' or the collection's turn.
                return BootstrapProgress(generation_id, "pages", fence=f,
                                         yielded=True, burst_ended=True)
            if tables and tick_deadline is not None:
                # FIX13 (§1 F1.6; M-FULL3 finding (b)): a preparation starts
                # only when the tick can finish it. Its predicted cost is
                # the relation's measured cost per row times its width; a
                # page the rest of the tick cannot fit ends the step
                # unprepared, its width unchanged, instead of being
                # interrupted at the deadline and discarded. A relation
                # with no recorded cost is admitted, and so is a page alone
                # in its tick (no split page started a preparation under
                # this deadline): a page too dear for what a tick leaves
                # after other work therefore still runs first in a later
                # tick, so the rule never stalls bootstrap. The deadline
                # interrupt inside the preparation stays as the backstop.
                store = width_key[0]
                row_ms = _PAGE_ROW_MS.get(width_key)
                remaining_ms = (tick_deadline - time.monotonic()) * 1000.0
                if (row_ms is not None
                        and _PAGE_TICKS.get(store) == tick_deadline
                        and remaining_ms < row_ms * page_width):
                    return BootstrapProgress(generation_id, "pages", fence=f,
                                             prepare_ms=0.0, yielded=True)
                _PAGE_TICKS[store] = tick_deadline
            started = attempt_started = time.monotonic()
            prepared = None
            try:
                while tables:
                    attempt_started = time.monotonic()
                    prepared = _prepare_page(
                        conn, applier, generation, f, relation, lo, upper,
                        page_width, tables, tick_deadline=tick_deadline)
                    if prepared is not None and _past(tick_deadline):
                        raise _PageYielded(
                            "tick", late=True,
                            prepare_ms=(time.monotonic() - started) * 1000.0)
                    if prepared is None or page_width <= 1:
                        break
                    # F3.1: D4's dependent-write and operand-byte bounds are
                    # checked before installation. A page over either is
                    # shortened and prepared again; only a one-row page,
                    # which cannot be shortened, installs over them, as a
                    # counted overrun.
                    shorter = _bounded_page_width(page_width, prepared[2],
                                                  budget)
                    if shorter >= page_width:
                        break
                    _PAGE_WIDTHS[width_key] = max(1, min(
                        width, width * shorter // page_width))
                    page_width = shorter
            except _PageYielded as yielded:
                if yielded.late and yielded.prepare_ms > 0:
                    # A late yield's time is a lower bound of the page's
                    # cost (FIX13): a preparation interrupted a few
                    # milliseconds after a late start measured only that
                    # part, so it never grows the width. It shrinks it only
                    # when that bound alone is above the step a page aims
                    # at (F3.1: ``_page_step_target_ms``): a real cost, which
                    # a preparation that outlasted the time it had always
                    # shows, so the page reaches a width a later tick fits
                    # (post-gap or not).
                    shrunk = _next_page_width(page_width, 0.0, budget,
                                              step_ms=yielded.prepare_ms)
                    if shrunk < page_width:
                        _PAGE_WIDTHS[width_key] = shrunk
                return BootstrapProgress(generation_id, "pages", fence=f,
                                         prepare_ms=yielded.prepare_ms,
                                         yielded=True)
            prepare_ms = 0.0
            plan = None
            tx = None
            if prepared is not None:
                prepare_ms = (time.monotonic() - started) * 1000.0
                hi, head, plan, snapshot, page_text = prepared
                # #862 §1 F3.2: a page is funded when its tick still has
                # time; only then is the handoff announced.
                if _past(tick_deadline):
                    return BootstrapProgress(generation_id, "pages", fence=f,
                                             prepare_ms=prepare_ms,
                                             yielded=True)
                # #1175: one autocommit statement installs the page (its
                # fence, its progress, its plan and its fence record), so
                # the writer lock is never held across a return to Python.
                moment = _now(now)
                positions = dict(new_ack=f.acknowledged_seq,
                                 new_staged=f.staged_through_seq,
                                 new_page=f.page_seq + 1, moment=moment)
                try:
                    tx = _install(conn, _InstallRequest(
                        kind="page", generation_id=generation_id,
                        old_progress=page_text,
                        new_progress=json.dumps(_next_page_progress(
                            snapshot, relation, hi)),
                        fence_params=_fence_params(f, **positions),
                        fence_record=(provider, "page", relation, lo, hi,
                                      head),
                        plan=plan), progress=progress, budget=budget,
                        tick=tick_deadline, gated=True)
                except _PageYielded as yielded:
                    return BootstrapProgress(
                        generation_id, "pages", fence=f,
                        prepare_ms=prepare_ms, yielded=True,
                        burst_ended=getattr(yielded, "parked", False),
                        handoff_ms=getattr(yielded, "handoff_ms", 0.0))
                f = _advanced_fence(f, **positions)
                # F3.1: the page's step (its last preparation, its
                # installation and the post-commit work), which predicts
                # the next page's cost; its width follows the hold.
                page_ms = (time.monotonic() - attempt_started) * 1000.0
            else:
                with _Tx(conn, progress, budget) as tx:
                    f = _advance(conn, f, page=f.page_seq + 1, now=now)
                    fresh = load_generation(conn, generation_id)
                    if fresh is None or fresh.state != "building":
                        raise _FenceLost()
                    head = feed_head(conn, provider)
                    # The page ends at its ``width``-th row (in this
                    # snapshot, so the page fence covers exactly what the
                    # page read), or at the relation's upper key when fewer
                    # rows remain.
                    hi = _page_hi(conn, relation, lo, upper, page_width)
                    try:
                        with _applying(generation_id):
                            applier.bootstrap_page(
                                conn, provider, relation, lo, hi,
                                generation_id=generation_id)
                    except Exception as exc:
                        if not _applier_error(exc):
                            raise
                        raise _ApplyFailed(
                            None, f"page {relation} {lo}-{hi}", exc) from exc
                    _record_fence(conn, generation_id, provider, "page",
                                  relation, lo, hi, head)
                    _save_generation(conn, generation_id, now=now,
                                     progress=_next_page_progress(
                                         fresh, relation, hi))
                    tx.commit()
                page_ms = tx.elapsed_ms()
            # The gap the next page is sized by counts from this page's
            # commit, not from the end of its post-commit WAL work (§1 F2.1,
            # FIX12), so a long checkpoint cannot hide it.
            _PAGE_ENDS[width_key] = tx.committed_at
            if after_gap:
                # The slow page's hold says nothing about the ordinary rate
                # (a shortening above may still have narrowed the width).
                _PAGE_WIDTHS[width_key] = min(
                    width, _PAGE_WIDTHS.get(width_key, width))
            elif plan is not None:
                # F3.1 (D-TC3 Q1): a split page's width is sized from its
                # installation's hold, the writer-lock time D4 bounds, not
                # from its whole step: the preparation outside the lock no
                # longer narrows the page. The step still bounds it, so a
                # page stays within what a tick fits, and so do the
                # dependent writes and operand bytes it installed.
                _PAGE_WIDTHS[width_key] = _next_page_width(
                    page_width, tx.held_ms, budget, step_ms=page_ms,
                    plan=plan)
                # FIX13: the split page's step cost per row, which predicts
                # the relation's next page before it is prepared.
                _PAGE_ROW_MS[width_key] = page_ms / page_width
            else:
                _PAGE_WIDTHS[width_key] = _next_page_width(
                    width, page_ms, budget)
            return BootstrapProgress(
                generation_id, "pages", pages_done=1, fence=f,
                prepare_ms=prepare_ms, hold_ms=tx.held_ms,
                burst_ended=bool(getattr(tx, "parked", False)),
                handoff_ms=getattr(tx, "handoff_ms", 0.0))
        # #1175 §5.8: the switch is one installation with no plan writes
        # and no fence record, outside the delivery handoff (a busy writer
        # propagates as a lock error, ``contended``). The page state is
        # cleared only after it committed.
        moment = _now(now)
        positions = dict(new_ack=f.acknowledged_seq,
                         new_staged=f.staged_through_seq,
                         new_page=f.page_seq + 1, moment=moment)
        _install(conn, _InstallRequest(
            kind="replay", generation_id=generation_id,
            old_progress=raw_progress,
            new_progress=json.dumps(dict(prog, phase="replay")),
            fence_params=_fence_params(f, **positions), fence_record=None,
            plan=None), progress=progress, budget=budget, tick=None,
            gated=False)
        f = _advanced_fence(f, **positions)
        store = _store_identity(conn)
        for widths in (_PAGE_WIDTHS, _PAGE_ENDS, _PAGE_ROW_MS):
            for key in [key for key in widths
                        if key[0] == store and key[1] == generation_id]:
                del widths[key]
        _PAGE_PREPARE_FAILURES.pop((store, generation_id), None)
        _drop_page_preparer(store)
        return BootstrapProgress(generation_id, "replay", fence=f)
    if prog.get("scopes"):
        f = _scope_chunk(conn, f, applier, generation, version_at=None,
                         progress=progress, now=now)
        return BootstrapProgress(generation_id, "scopes", fence=f)
    # Promotion at the staged position ``T`` (ruling 2 of #862 I3): every
    # page done and no scope queued. Waiting for the feed head instead would
    # starve under a writer that keeps appending. The events above ``T`` are
    # then applied in place on the active generation, still masked by the
    # page and scope fences above ``T``; a reader matches a cut only once
    # ``applied_seq`` equals the head.
    with _Tx(conn, progress, budget) as tx:
        fresh = load_generation(conn, generation_id)
        if (fresh is None or fresh.state != "building"
                or fresh.progress.get("scopes")):
            _rollback(conn)
            return BootstrapProgress(generation_id, "replay", fence=f)
        head = f.staged_through_seq
        f = _advance(conn, f, ack=head, staged=head, page=f.page_seq + 1,
                     now=now)
        moment = _iso(_now(now))
        conn.execute(
            "UPDATE read_model_generations SET state = 'superseded',"
            " updated_at = ? WHERE store_incarnation = ?"
            " AND projection_format = ? AND kernel_version = ?"
            " AND provider = ? AND pricing_digest = ? AND state = 'active'",
            (moment, fresh.store_incarnation, fresh.projection_format,
             fresh.kernel_version, provider, fresh.pricing_digest))
        _save_generation(conn, generation_id, now=now, state="active",
                         applied_seq=head, target_seq=head,
                         progress=dict(fresh.progress, phase="done",
                                       versioned=None))
        tx.commit()
    return BootstrapProgress(generation_id, "done", promoted=True, fence=f)


def _active_step(conn, f: ConsumerFence, applier, generation: Generation,
                 budget: TxBudget, progress: ProjectorProgress,
                 now: "float | None") -> "ConsumerFence | None":
    """One step on an active generation: in place, or the open versioned
    application (scope chunks, folds, then the O(1) promotion)."""
    versioned = generation.progress.get("versioned")
    if versioned:
        target = int(versioned["target"])
        if generation.progress.get("scopes"):
            return _scope_chunk(conn, f, applier, generation,
                                version_at=target, progress=progress, now=now)
        # Ruling 2: promote at the staged position; later events are then
        # applied in place (masked by the scope fences above ``T``).
        return _promote(conn, f, generation, progress=progress, now=now)
    head = feed_head(conn, f.provider)
    if f.acknowledged_seq >= head:
        return None
    limit = budget
    while True:
        events = _read_events(conn, f.provider, f.acknowledged_seq, limit)
        if not events:
            # Behind the head with nothing retained above this position:
            # pruning passed it (a cutoff). Never report caught up; the fence
            # decides on re-enrolment.
            raise _FenceLost()
        try:
            outcome, value = _apply_batch(
                conn, f, applier, generation, events, version_at=None,
                budget=budget, progress=progress, in_place_visible=True,
                now=now)
        except Exception as exc:
            if not _applier_error(exc):
                raise
            # The batch rolled back. Halve it down to the one event that
            # fails, committing the events before it (§5.5, P1-2).
            if len(events) > 1:
                limit = dataclasses.replace(
                    limit, max_rows=max(1, len(events) // 2))
                continue
            raise _ApplyFailed(events[0].seq, "event", exc) from exc
        if outcome == "ok":
            return value
        if outcome == "over":
            limit = dataclasses.replace(
                limit, max_rows=max(1, len(events) // 2))
            continue
        # Scopes pending: open a versioned application at the batch's end.
        try:
            return _open_versioned(conn, f, applier, generation, events,
                                   value, budget=budget, progress=progress,
                                   now=now)
        except Exception as exc:
            if not _applier_error(exc):
                raise
            raise _ApplyFailed(events[-1].seq, "versioned", exc) from exc


def _open_versioned(conn, f: ConsumerFence, applier, generation: Generation,
                    events: "list[FeedEvent]", scopes, *, budget: TxBudget,
                    progress: ProjectorProgress,
                    now: "float | None") -> ConsumerFence:
    """§5.5: stage the batch as versions at ``T`` (its last sequence), queue
    the scopes; ``applied_seq`` stays below ``T`` until the promotion."""
    target = events[-1].seq
    with _Tx(conn, progress, budget) as tx:
        new_f = _advance(conn, f, staged=target, now=now)
        fresh = load_generation(conn, generation.generation)
        masked = events
        if _has_fences_above(conn, generation.generation, events[0].seq - 1):
            masked = [_mask(conn, applier, fresh, e) for e in events]
        with _applying(generation.generation):
            stats = applier.apply_events(conn, f.provider, masked,
                                         version_at=target)
        prog = dict(fresh.progress)
        prog["versioned"] = {"target": target}
        _queue_scopes(conn, generation.generation, prog, f.provider,
                      tuple(scopes) + tuple(stats.scopes_pending), applier)
        _save_generation(conn, generation.generation, now=now,
                         target_seq=target, progress=prog)
        tx.commit()
    progress.events_applied += len(events)
    return new_f


def _promote(conn, f: ConsumerFence, generation: Generation, *,
             progress: ProjectorProgress,
             now: "float | None") -> "ConsumerFence | None":
    """The O(1) promotion: ``applied_seq = T`` and the pruning position, in
    one fenced transaction that touches no projection row."""
    with _Tx(conn, progress) as tx:
        fresh = load_generation(conn, generation.generation)
        if fresh is None or fresh.progress.get("scopes"):
            _rollback(conn)
            return f
        target = f.staged_through_seq
        new_f = _advance(conn, f, ack=target, staged=target, now=now)
        _save_generation(conn, generation.generation, now=now,
                         applied_seq=target, target_seq=target,
                         progress=dict(fresh.progress, versioned=None))
        tx.commit()
    return new_f


def _renew_if_half(conn, f: ConsumerFence, progress: ProjectorProgress,
                   now: "float | None") -> ConsumerFence:
    """Renew an idle consumer's lease once half of it has passed, with its
    positions unchanged, so pruning keeps its retained events."""
    moment = _now(now)
    if f.lease_until > _iso(moment + LEASE_SECONDS / 2):
        return f
    with _Tx(conn, progress) as tx:
        new_f = _advance(conn, f, now=moment)
        tx.commit()
    return new_f


#: Characters of a failure reason kept in the consumer and generation rows.
FAILURE_REASON_CHARS = 500


def _mark_failed(conn, f: ConsumerFence, generation_id: int,
                 failure: _ApplyFailed, *, now: "float | None") -> bool:
    """Record a persistent applier failure in one fenced transaction: the
    generation becomes ``failed`` (never served) with the failing sequence,
    unit and reason in its progress, and the consumer ``rebuild_required``
    with its lease cleared and the failure keyed to the provider's current
    rebuild token, so neither this process nor a restart retries or
    re-bootstraps the key until a new token, digest or kernel clears it.
    False when the fence is lost (another owner decides)."""
    reason = str(failure)[:FAILURE_REASON_CHARS]
    _begin(conn)
    try:
        if not fence(conn, f, new_ack=f.acknowledged_seq,
                     new_staged=f.staged_through_seq, new_page=f.page_seq,
                     now=now):
            _rollback(conn)
            return False
        state = db.accounting_provider_readiness(conn, f.provider)
        token = None if state is None else state[1]
        fresh = load_generation(conn, generation_id)
        prog = dict(fresh.progress) if fresh is not None else {}
        prog["failure"] = {"seq": failure.seq, "where": failure.where,
                           "reason": reason, "token": token}
        _save_generation(conn, generation_id, now=now, state="failed",
                         progress=prog)
        conn.execute(
            "UPDATE accounting_feed_consumers SET state = 'rebuild_required',"
            " lease_token = NULL, failed_token = ?, failed_seq = ?,"
            " failed_reason = ? WHERE name = ?",
            (token, failure.seq, reason, f.name))
        _commit(conn)
    except BaseException:
        _rollback(conn)
        raise
    return True


def run_projector(conn, provider: str, *, budget: TxBudget = TxBudget(),
                  tick_deadline: float,
                  applier: "ProjectionApplier | None" = None,
                  holder: "str | None" = None,
                  now: "float | None" = None) -> ProjectorProgress:
    """Advance the provider's projector until it is caught up or
    ``tick_deadline`` (``time.monotonic()``) passes (§5.5: ≤ 250 ms a tick).

    Every transaction is fenced and bounded by ``budget``. A lost fence (a
    takeover, a cutoff, an epoch or incarnation change, or a commit whose
    response was lost) re-reads the durable positions through ``enrol``; lock
    contention yields. Pruning runs when due: one slice of guarded
    autocommit writes under ``tick_deadline`` (#1152). A
    non-SQLite exception from the applier on the smallest unit it can be
    given, repeated by one immediate retry, marks the generation ``failed``
    (``_mark_failed``); the state is then ``failed`` and later runs refuse
    at enrolment."""
    applier = applier or DEFAULT_APPLIER
    progress = ProjectorProgress(provider)
    if applier is None:
        progress.state = "no_applier"
        return progress
    holder = holder or process_holder()
    digest = pricing_digest(provider)
    _arm_wal_checkpoints(conn)
    _size_projector_cache(conn)
    reason = _servability(conn, provider)
    if reason is not None:
        # Disarmed (a downgrade trimmed the marker) or rebuilding: nothing a
        # cached fence covers may be applied or served.
        _remember_fence(conn, None, provider, digest)
        progress.state = reason
        return progress
    f = _cached_fence(conn, provider, digest, holder)
    attempts = 0
    retried: "set[tuple[int, int | None, str]]" = set()
    try:
        while time.monotonic() < tick_deadline:
            # #862 Task B: between two fenced transactions the projector
            # holds its lease and no lock, so the owner's CPU pacer may
            # pause here (never inside a transaction: D4).
            if _lib_cpu_pacer.outside_transaction(conn):
                _lib_cpu_pacer.pace()
            if f is None:
                if attempts >= 3:
                    progress.state = "raced"
                    break
                attempts += 1
                try:
                    f = enrol(conn, provider, digest, holder=holder, now=now,
                              progress=progress, budget=budget)
                except FenceRefused as exc:
                    progress.state = exc.reason
                    break
            generation = target_generation(conn, f)
            if generation is None:
                f = None
                continue
            progress.generation = generation.generation
            try:
                if generation.state == "building":
                    step = bootstrap_step(conn, provider,
                                          generation.generation, budget=budget,
                                          fence=f, applier=applier,
                                          progress=progress, now=now,
                                          tick_deadline=tick_deadline)
                    f = step.fence
                    if step.yielded or step.burst_ended:
                        # The page gave its step back untouched, or its
                        # announcement parked a delivery (#862 §1 F3.2):
                        # this tick ends (``working``), and a later one
                        # prepares the next page.
                        break
                    continue
                new_f = _active_step(conn, f, applier, generation, budget,
                                     progress, now)
            except _FenceLost:
                progress.lost_fences += 1
                f = None
                continue
            except Exception as exc:
                if not isinstance(exc, _ApplyFailed):
                    if not _applier_error(exc):
                        raise
                    exc = _ApplyFailed(None, generation.state, exc)
                _rollback(conn)
                unit = (generation.generation, exc.seq, exc.where)
                if unit not in retried:
                    # One immediate retry from the unchanged durable
                    # positions: only a failure that repeats is persistent.
                    retried.add(unit)
                    continue
                if _mark_failed(conn, f, generation.generation, exc, now=now):
                    _diagnostic(
                        "read-model-apply", "failed", provider=provider,
                        detail=(f"generation={generation.generation}"
                                f" seq={exc.seq} unit={exc.where.split()[0]}"),
                        exc=exc.exc)
                    progress.state = "failed"
                    f = None
                    break
                progress.lost_fences += 1
                f = None
                continue
            if new_f is None:
                f = _renew_if_half(conn, f, progress, now)
                progress.state = "caught_up"
                break
            f = new_f
    except _InstallerInvariant:
        # #1175 §5.5: the connection is unsafe; the caller discards it, and
        # the next run re-enrols from durable state.
        _remember_fence(conn, None, provider, digest)
        raise
    except sqlite3.OperationalError as exc:
        _rollback(conn)
        if not _is_lock_error(exc):
            raise
        progress.state = "contended"
    except _FenceLost:
        progress.lost_fences += 1
        f = None
    finally:
        # #862 §1 F3.1: the run is the preparer's burst. When the owner
        # yields or exits the run, the stores it attached are detached.
        _end_page_burst()
    _remember_fence(conn, f, provider, digest)
    if f is not None:
        generation = target_generation(conn, f)
        if generation is not None:
            progress.applied_seq = generation.applied_seq
    progress.head_seq = feed_head(conn, provider) if _feed_state(
        conn, provider) else 0
    if progress.state not in ("contended", "disarmed"):
        # #1152: one prune slice under the tick's deadline; one the deadline
        # cut short is owed a turn at the next owner tick (§5.8).
        pruned = _prune(conn, provider, budget=budget,
                        tick_deadline=tick_deadline, now=now)
        progress.pruned = pruned.deleted
        progress.prune_progressed = pruned.progressed
    return progress


#: The owner-thread tick's budget (spec §5.5: at most 250 ms of projection
#: per tick, all providers together); its last ``TICK_MAINTENANCE_SECONDS``
#: are kept for the owner's leases and one bounded collection step.
OWNER_TICK_SECONDS = 0.25
TICK_MAINTENANCE_SECONDS = 0.05
#: Per store path: the state the owner phase last ran against
#: ``(incarnation, file identity, user_version)`` and its outcome (``None``
#: once armed, else the refusal reason). ``_owner_phase_due`` compares it.
_OWNER_STATE: "dict[str, tuple[tuple, str | None]]" = {}
#: Per store path, the monotonic time before which a failed owner phase is
#: not retried: an error other than lock contention (a broken store) would
#: otherwise take the phase's write transaction again on every tick.
_OWNER_ARM_RETRY_AT: "dict[str, float]" = {}
OWNER_ARM_RETRY_SECONDS = 60.0
#: #862 M1 D3: whether this process's last owner tick ended with projection
#: work its deadline cut short (a bootstrap, or an event backlog). One
#: 250 ms owner tick per ~5.9 s dashboard iteration made the full-size
#: bootstrap take 815 s (Claude) and 1,064 s (both) against a 55 s and 17 s
#: continuous loop; while this is set the dashboard's sync loop runs further
#: owner ticks in its cooldown (`_dashboard_sync_loop`). Projection work
#: sets it only while catching up. #1152 §5.8: it is also set while a prune
#: is owed a turn (``_PRUNE_OWED``), which can happen in steady state (a
#: contended or deadline-cut prune), so those ticks run the catch-up
#: cadence until the owed prune makes a productive write or finds nothing
#: due.
_CATCH_UP_PENDING = [False]
#: #862 §1 F3.10 (Q11): whether this process's last owner tick committed
#: projection work (a projector or bootstrap transaction; #1152: or a
#: productive prune write). A backlog is
#: *progressing* while the last tick both left work and advanced it; the
#: dashboard's catch-up then returns to its next step sooner.
_LAST_TICK_ADVANCED = [False]


def catch_up_pending() -> bool:
    """Whether the last owner tick left projection work (#862 M1 D3)."""
    return _CATCH_UP_PENDING[0]


def last_tick_advanced() -> bool:
    """Whether the last owner tick committed projection work (#862 §1
    F3.10, Q11)."""
    return _LAST_TICK_ADVANCED[0]


def _owner_state(conn, path: str) -> tuple:
    try:
        st = os.stat(path)
        ident: "tuple[int, int] | None" = (st.st_dev, st.st_ino)
    except OSError:
        ident = None
    return (store_incarnation(conn), ident, _user_version(conn))


def _owner_phase_due(conn, path: str) -> bool:
    """Whether this tick must run the owner phase, from indexed reads only
    (P2-2): the first tick of the process, a changed store (incarnation, file
    identity or ``user_version``: a replaced file, a downgrade and
    re-upgrade), a schema not yet migrated, or, on an armed store, a missing
    arm key, a missing or unseeded count row (a clear) or a leaked writer
    row. A refusal other than the schema's waits for the store to change."""
    entry = _OWNER_STATE.get(path)
    if entry is None or entry[0] != _owner_state(conn, path):
        return True
    outcome = entry[1]
    if outcome == "schema":
        return True
    if outcome is not None:
        return False
    if not db.accounting_feed_armed(conn) or _leaked_writer_rows(conn):
        return True
    seeded = conn.execute(
        "SELECT COUNT(*), COALESCE(MIN(seeded), 0) FROM read_model_counts"
        ).fetchone()
    return (int(seeded[0]) < len(_count_sources(admitted_providers(conn)))
            or int(seeded[1]) == 0)


def maintain_generation_leases(conn, *, holder: "str | None" = None,
                               now: "float | None" = None,
                               providers: "Sequence[str]" = TICK_PROVIDERS,
                               ) -> None:
    """The owner's own generation leases (§5.6): a ``builder`` lease on each
    provider's generation it maintains and the active one it serves; its
    leases on any other generation (a superseded or failed one) are released
    so collection is not held back by the owner itself; the kept ones are
    renewed once half expired. ``providers`` is the caller's work set
    (#1144 S1 §6.12): another provider's builder leases are neither taken
    nor released here."""
    holder = holder or process_holder()
    keep: "set[int]" = set()
    for provider in providers:
        digest = pricing_digest(provider)
        f = _cached_fence(conn, provider, digest, holder)
        target = None if f is None else target_generation(conn, f)
        if target is not None:
            keep.add(target.generation)
        active = active_generation(conn, provider, digest)
        if active is not None:
            keep.add(active.generation)
    marks = ", ".join("?" for _ in providers)
    held = {int(row[0]) for row in conn.execute(
        "SELECT l.generation FROM read_model_generation_leases AS l"
        " JOIN read_model_generations AS g ON g.generation = l.generation"
        f" WHERE l.holder = ? AND g.provider IN ({marks})",
        (holder, *providers))}
    for generation_id in sorted(keep - held):
        acquire_generation_lease(conn, generation_id, "builder",
                                 holder=holder, now=now)
    # Only this process's BUILDER leases outside {target, active} go: a
    # reader lease keeps the generation a publication was built from until
    # that publication is replaced (`hold_reader_leases`, #862 I4 ruling 3).
    stale = sorted(held - keep)
    if stale:
        marks = ", ".join("?" for _ in stale)
        _begin(conn)
        try:
            conn.execute(
                "DELETE FROM read_model_generation_leases WHERE holder = ?"
                " AND purpose = 'builder'"
                f" AND generation IN ({marks})", (holder, *stale))
            _commit(conn)
        except BaseException:
            _rollback(conn)
            raise
    renew_leases(conn, holder=holder, now=now)


#: The generation each provider's installed publication in this process was
#: built from (§5.6, amendment 5a *Leases*): its reader lease is kept until a
#: later publication of the provider is actually installed
#: (``note_installed``), whatever later builds capture and reject.
_PUBLISHED_READERS: "dict[str, int]" = {}
#: Whether this process's owner thread runs the projector (``owner_tick``
#: ran at least once). A ``--no-sync`` owner never projects (§5.5 *Readers
#: without the projector*), so its build capture never runs one either.
_PROJECTING = [False]


def hold_reader_leases(conn, generations: "Sequence[int]", *,
                       holder: "str | None" = None,
                       now: "float | None" = None) -> bool:
    """Hold a ``reader`` lease on each of ``generations`` (§5.6) and release
    this process's reader leases on every generation neither they nor an
    installed publication (``_PUBLISHED_READERS``) use. False when a
    generation no longer admits a reader (retiring, failed or gone), in
    which case nothing is released.

    Leases follow the installed publication (§5.5 amendment 5a): a build
    that captures a replacement generation and is then rejected or kept
    leaves the installed publication's lease in place, however many times
    it happens; the lease moves only when ``note_installed`` records the
    replacement, and this call releases the old one on the next owner
    phase. A held lease whose purpose is ``builder`` is upgraded to
    ``reader`` (one row per process and generation);
    ``maintain_generation_leases`` never deletes a reader lease, and a
    released reader lease on a generation the owner still maintains is
    re-acquired as ``builder`` by its next tick."""
    holder = holder or process_holder()
    wanted = {int(g) for g in generations}
    held = {int(row[0]): row[1] for row in conn.execute(
        "SELECT generation, purpose FROM read_model_generation_leases"
        " WHERE holder = ?", (holder,))}
    for generation_id in sorted(wanted):
        if held.get(generation_id) == "reader":
            continue
        if acquire_generation_lease(conn, generation_id, "reader",
                                    holder=holder, now=now) is None:
            return False
    keep = wanted | set(_PUBLISHED_READERS.values())
    stale = sorted(g for g, purpose in held.items()
                   if purpose == "reader" and g not in keep)
    if stale:
        marks = ", ".join("?" for _ in stale)
        _begin(conn)
        try:
            conn.execute(
                "DELETE FROM read_model_generation_leases WHERE holder = ?"
                " AND purpose = 'reader'"
                f" AND generation IN ({marks})", (holder, *stale))
            _commit(conn)
        except BaseException:
            _rollback(conn)
            raise
    renew_leases(conn, holder=holder, now=now)
    return True


def note_installed(provider: str, generation: "int | None") -> None:
    """Record that ``provider``'s publication built from ``generation``
    (None: built cold, from no generation) was installed in this process
    (§5.5 amendment 5a *Leases*). No store work: the next owner phase's
    ``hold_reader_leases`` releases the lease the replaced publication
    held."""
    if generation is None:
        _PUBLISHED_READERS.pop(provider, None)
    else:
        _PUBLISHED_READERS[provider] = int(generation)


def _owner_capture(conn, providers: "Sequence[str]", *, each: bool = False):
    """``capture_cut`` on the owner connection, in one deferred read
    transaction (the snapshot every statement of the capture reads)."""
    import _cctally_read_model_query as query
    if conn.in_transaction:
        raise RuntimeError("read-model capture opened inside another "
                           "transaction")
    conn.execute("BEGIN DEFERRED")
    try:
        return query.capture_cut(conn, providers, each=each)
    finally:
        _rollback(conn)


def _lease_serving(conn, providers: "Sequence[str]", *,
                   now: "float | None" = None) -> "frozenset[int]":
    """Hold reader leases on each provider's serving generation (the ones a
    cut handle opened next can select), at the owner's authority, before
    the handle opens; returns the generations now leased (empty when one
    no longer admits a reader)."""
    conn.execute("BEGIN DEFERRED")
    try:
        found = [serving_generation(conn, provider) for provider in providers]
    finally:
        _rollback(conn)
    generations = {g.generation for g in found if g is not None}
    if not hold_reader_leases(conn, sorted(generations), now=now):
        return frozenset()
    return frozenset(generations)


def _settle(handle, leased: "frozenset[int]"):
    """The handle with every provider whose generation this process holds
    no reader lease on dropped from its cut (a generation promoted between
    the lease and the handle's open): that provider is kept or read cold,
    never read from an unleased generation across the build."""
    if handle is None or handle.cut is None:
        return handle
    unleased = {item.provider for item in handle.cut.providers
                if item.generation not in leased}
    if unleased:
        _diagnostic("read-model-capture", "unleased",
                    detail=",".join(sorted(unleased)))
        handle.cut = handle.cut.without(unleased)
    return handle


def _handoff_capture(conn, providers: "Sequence[str]",
                     leased: "frozenset[int]", *,
                     now: "float | None" = None,
                     committed: "list | None" = None):
    """§5.5 step 2 with its handoff (amendment 5a, revisions 3 and 4).

    1. Admission, in #787's lock order: the maintenance lock SHARED, then
       the cache writer flock ``CACHE_LOCK_PATH`` (``contended`` when a
       writer holds it: the handoff yields).
    2. Under the writer flock, eligibility and the pending tail of EVERY
       provider the build reads are decided again (not only the ones an
       earlier cut found pending): each provider with a serving generation
       this process holds a reader lease on (``leased``) is captured, its
       tail applied and its projector lease checked in the same write
       transaction (``owner_phase_capture``), within the four D4 limits,
       and committed. A commit that landed before the flock (a Claude
       append while Codex lagged) is applied with the rest.
    3. The cut handle's snapshot is pinned (``pin_cut_snapshot``: its
       admission and its first read) within the remaining D4 time, and the
       writer flock is released immediately after the pin: no generation,
       feed or cut read runs under it after the commit.
    4. The whole provider set is verified in that pinned snapshot
       (``verify_cut_handle``), after the release.

    Every transition that can invalidate the cut between the commit and
    the pin either takes ``CACHE_LOCK_PATH`` (held here) or needs a lease
    this owner holds through the pin: a provider's projector lease
    (promotion, application, bootstrap, enrolment, a ``cache-sync`` drain),
    checked for every captured provider inside the capture's transaction,
    or its generation's reader lease (retirement, collection), held in
    ``leased`` (see ``docs/architecture.md``, *The build's cut handle*).

    Returns ``(handle, result)``. No handle when the flock is contended, no
    provider is eligible, a limit refused the capture, or the pin was
    refused or ran out of the remaining D4 time (``pin``): the capture's
    commit stands either way (the projector keeps its progress). A refusal
    after the commit opens no second cut (#862 §1 F2.2, revision 5): the
    caller publishes through the provider keep plan. ``committed``: a list
    the capture's successful commit appends to, at the commit itself, so
    the caller knows of it even when this raises. ``lock_hold_ms`` is the
    flock's whole hold."""
    import _cctally_core
    import _cctally_read_model_query as query
    from _lib_cache_writer_lock import (
        acquire_ordered_flocks,
        release_cache_writer_flocks,
    )
    import fcntl
    started = time.monotonic()
    held = acquire_ordered_flocks(
        [(_cctally_core.CACHE_LOCK_MAINTENANCE_PATH, fcntl.LOCK_SH),
         (_cctally_core.CACHE_LOCK_PATH, fcntl.LOCK_EX)], timeout=None)
    if held is None:
        return None, CaptureResult(False, reason="contended")
    snapshot = None
    released = None
    handle = None
    committed = [] if committed is None else committed
    # #862 §1 F2.2 (revision 5): EVERY committed exit reports the commit's
    # frames exactly once, here, after the writer flock is released. The
    # capture commits directly, so nothing runs between its commit and the
    # pin, and this connection closes with the build, so frames not
    # reported here wait for the 90 s timer. The marker is set at the
    # successful commit itself (``on_commit``), before the fence memory, so
    # a bookkeeping failure cannot suppress the report. On the verified
    # path the frames are recorded at once and the checkpoint they may make
    # due runs only once the handle is released (``CutHandle.after_release``):
    # no checkpoint runs while the live handle pins the WAL. A refused pin
    # (no snapshot) and a verification that raises (`verify_cut_handle`
    # releases the snapshot before it raises) report with no query handle
    # live, and the commit stands.
    try:
        try:
            conn.execute("BEGIN DEFERRED")
            try:
                eligible = []
                for provider in dict.fromkeys(providers):
                    serving = serving_generation(conn, provider)
                    if serving is not None and serving.generation in leased:
                        eligible.append(provider)
            finally:
                _rollback(conn)
            limits = TxBudget()
            if not eligible:
                result = CaptureResult(False, reason="ineligible")
            else:
                spent_ms = (time.monotonic() - started) * 1000
                budget = TxBudget(max_rows=limits.max_rows,
                                  max_bytes=limits.max_bytes,
                                  max_ms=max(0.0, limits.max_ms - spent_ms))
                result = owner_phase_capture(
                    conn, eligible, read_cut=lambda c: None, budget=budget,
                    now=now, on_commit=lambda: committed.append(True),
                    defer_remember=True)
            if result.captured:
                # The D4 deadline is taken once, as an absolute value:
                # rebuilt as a later read plus a remainder read earlier, it
                # moved out by any pause between the two reads (#1111).
                deadline = started + limits.max_ms / 1000
                if time.monotonic() < deadline:
                    snapshot = query.pin_cut_snapshot(admit_by=deadline)
                if snapshot is None:
                    result = dataclasses.replace(result, captured=False,
                                                 reason="pin")
        except BaseException:
            if snapshot is not None:
                snapshot.release()
            raise
        finally:
            release_cache_writer_flocks(held)
            released = time.monotonic()
        hold_ms = (released - started) * 1000
        remember, result = result.remember, dataclasses.replace(
            result, lock_hold_ms=hold_ms, remember=None)
        if remember is not None:
            # The committed capture's fence memory, after the pin and the
            # flock release (#862 §1 F2.2, FIX12): nothing of the owner's
            # runs between the commit and the pin.
            try:
                remember()
            except BaseException:
                if snapshot is not None:
                    snapshot.release()
                raise
        handle = query.verify_cut_handle(snapshot, providers)
    finally:
        if committed:
            if handle is not None:
                _wal_record_commit(conn, handle)
            else:
                _wal_after_commit(conn)
    return handle, result


def reader_leases_held(conn, generations: "Sequence[int]", *,
                       holder: "str | None" = None,
                       now: "float | None" = None) -> "frozenset[int]":
    """Of ``generations``, the ones on which this process holds an
    unexpired lease and which still admit a reader (§5.5 amendment 5a: the
    generation lease is revalidated before installation). One read; no
    store work."""
    wanted = sorted({int(g) for g in generations})
    if not wanted:
        return frozenset()
    holder = holder or process_holder()
    marks = ", ".join("?" for _ in wanted)
    rows = conn.execute(
        "SELECT l.generation FROM read_model_generation_leases AS l"
        " JOIN read_model_generations AS g ON g.generation = l.generation"
        " WHERE l.holder = ? AND l.lease_until > ?"
        f" AND g.state IN ('active', 'superseded') AND l.generation IN"
        f" ({marks})", (holder, _iso(_now(now)), *wanted)).fetchall()
    return frozenset(int(row[0]) for row in rows)


def open_build_cut(providers: "Sequence[str]", *,
                   may_project: "bool | None" = None,
                   now: "float | None" = None,
                   refused: "list | None" = None):
    """The owner phase of a build's cut (§5.5, amendment 5a), at the owner's
    ``process`` authority, ending with the build's open cut handle
    (``_cctally_read_model_query.CutHandle``), or None.

    Each provider is decided on its own; the handle's cut covers the ones
    whose generation matches its feed head in the handle's snapshot.

    0. Read the cut on the owner connection.
    1. While a provider is uncovered and this process projects: run each
       provider's projector once (one tick's budget) and read it again.
    2. While one still is: the step-2 handoff (``_handoff_capture``):
       under the cache writer flock every provider the build reads is
       decided again and applied in one bounded transaction, the handle's
       snapshot is pinned right after the commit, the flock is released,
       and the whole provider set is verified in that snapshot, so the
       build reads that cut whatever commits follow.
    3. Otherwise lease the serving generations and open the handle, whose
       own snapshot decides what the cut covers: an uncovered provider is
       kept at its last coherent publication or read cold by the build.

    A step-2 handoff that committed and then could not pin or verify its
    cut opens no second cut (#862 §1 F2.2, revision 5): the answer is None
    and the build's ``providers`` are appended to ``refused``, so the
    caller publishes them through the provider keep plan, keeping the
    prior publication while the committed progress stands.

    The handle opens once, after every owner step, so no owner work runs
    inside it; the returned handle is open and the caller runs no owner
    step until it releases it. A thread that cannot run the owner phase (a request
    ceiling or another query scope) gets None and keeps the cold path.
    Never raises: a failure is logged to the diagnostic log and answers
    None."""
    import _cctally_store_access
    import _cctally_read_model_query as query
    providers = tuple(providers)
    query.forbid_owner_step("read-model build capture")
    if may_project is None:
        may_project = _PROJECTING[0]
    if _cctally_store_access.reads_through_query():
        return None

    def covered_cut(cut) -> bool:
        return cut is not None and all(
            cut.covers(provider) for provider in providers)

    conn = None
    handle = None
    handoff_committed: list = []
    try:
        import _cctally_cache
        conn = _cctally_cache.open_cache_db()
        if not db.accounting_feed_armed(conn):
            return None
        # D-TC1 Q2: the build's owner connection leases and may project.
        _arm_wal_checkpoints(conn)

        def opened():
            nonlocal handle
            leased = _lease_serving(conn, providers, now=now)
            handle = query.open_cut_handle(providers)
            return _settle(handle, leased)

        cut = _owner_capture(conn, providers, each=True)
        if covered_cut(cut) or not may_project:
            return opened()
        if DEFAULT_APPLIER is None:
            import _cctally_read_model_apply
            _cctally_read_model_apply.register()
        deadline = time.monotonic() + OWNER_TICK_SECONDS
        for provider in providers:
            run_projector(conn, provider, budget=TxBudget(),
                          tick_deadline=deadline, now=now)
        cut = _owner_capture(conn, providers, each=True)
        if covered_cut(cut):
            return opened()
        pending = _fallback_providers(conn, providers, cut)
        if not pending:
            return opened()
        leased = _lease_serving(conn, providers, now=now)
        handle, result = _handoff_capture(
            conn, providers, leased, now=now, committed=handoff_committed)
        _diagnostic("read-model-capture",
                    "captured" if result.captured else
                    (result.reason or "refused"),
                    detail=f"lock_hold_ms={result.lock_hold_ms:.3f}")
        if handle is None:
            if handoff_committed:
                if refused is not None:
                    refused.extend(providers)
                return None
            handle = query.open_cut_handle(providers)
        return _settle(handle, leased)
    except Exception as exc:
        if handle is not None:
            handle.release()
        if conn is not None:
            _rollback(conn)
        if handoff_committed and refused is not None:
            refused.extend(providers)
        locked = isinstance(exc, sqlite3.OperationalError) and \
            _is_lock_error(exc)
        _diagnostic("read-model-capture", "contended" if locked else "error",
                    exc=exc)
        return None
    finally:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass


def build_capture(providers: "Sequence[str]", *,
                  may_project: "bool | None" = None,
                  now: "float | None" = None, each: bool = False):
    """``open_build_cut``'s cut as a value, its handle released at once: the
    owner phase for a caller that reads the cut on its own verified
    sessions (``_cctally_read_model_query.using_cut``; tests). ``each``
    False: None unless the cut covers every provider."""
    handle = open_build_cut(providers, may_project=may_project, now=now)
    if handle is None:
        return None
    try:
        cut = handle.cut
    finally:
        handle.release()
    if cut is None or (not each and not all(
            cut.covers(provider) for provider in providers)):
        return None
    return cut


def _fallback_providers(conn, providers: "Sequence[str]",
                        cut) -> "tuple[str, ...]":
    """The providers the owner-phase fallback applies: each requested one
    the cut does not cover that has a serving generation to catch up (a
    rebuilding, bootstrapping or disarmed provider has nothing to apply,
    and asking for its fence would refuse the whole capture)."""
    out = []
    for provider in providers:
        if cut is not None and cut.covers(provider):
            continue
        conn.execute("BEGIN DEFERRED")
        try:
            serving = serving_generation(conn, provider)
        finally:
            _rollback(conn)
        if serving is not None:
            out.append(provider)
    return tuple(out)


def _run_owner_phase_if_due(conn, *, now: "float | None" = None) -> None:
    """The 054 owner phase (``arm_owner_phase``) on ``conn`` when
    ``_owner_phase_due`` finds it needed and no failure's retry delay is
    running, its outcome recorded for the next due check. Raises what the
    phase raised (a lock error retries on the next call; any other error
    delays the retry by ``OWNER_ARM_RETRY_SECONDS``)."""
    import _cctally_core
    path = str(_cctally_core.CACHE_DB_PATH)
    if not (_owner_phase_due(conn, path)
            and time.monotonic() >= _OWNER_ARM_RETRY_AT.get(path, 0.0)):
        return
    try:
        report = arm_owner_phase(conn, now=now)
    except Exception as exc:
        if not (isinstance(exc, sqlite3.OperationalError)
                and _is_lock_error(exc)):
            _OWNER_ARM_RETRY_AT[path] = (
                time.monotonic() + OWNER_ARM_RETRY_SECONDS)
        raise
    _OWNER_ARM_RETRY_AT.pop(path, None)
    _OWNER_STATE[path] = (_owner_state(conn, path),
                          None if report.armed else report.reason)


def owner_phase_step(*, now: "float | None" = None) -> None:
    """The startup owner's schema open and 054 owner phase alone (#862 §1
    F3.10, Q12): ``owner_tick``'s first step, with no projector, crossing
    ladder, root configuration, lease or collection work after it. On a
    complete 053 store the open applies 054 and the phase arms the feed and
    decides each provider's readiness, which gives a build's serving phase
    the rebuild tokens it records a live publication under. The dashboard
    runs it before its first (cache-only) publication; the first projector
    page waits for the next ``owner_tick``. Never raises (logged to the
    diagnostic log, like ``owner_tick``); never inside a build's open cut
    handle (``HeldSnapshotViolation``)."""
    import _cctally_read_model_query as query
    query.forbid_owner_step("read-model owner phase")
    conn = None
    try:
        import _cctally_cache
        conn = _cctally_cache.open_cache_db()
        _arm_wal_checkpoints(conn)
        _run_owner_phase_if_due(conn, now=now)
    except Exception as exc:
        if conn is not None:
            _rollback(conn)
        locked = isinstance(exc, sqlite3.OperationalError) and \
            _is_lock_error(exc)
        _diagnostic("read-model-arm", "contended" if locked else "error",
                    exc=exc)
    finally:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass


def owner_tick(*, now: "float | None" = None) -> None:
    """The dashboard and TUI owner threads' read-model step (#862 T7).

    Runs at the owner thread's ``process`` authority, after the tick's
    ingest, inside one ``OWNER_TICK_SECONDS`` deadline: the 054 owner phase
    when ``_owner_phase_due`` finds it needed, any owed prune slice (#1152
    §5.8), each provider's projector until the last
    ``TICK_MAINTENANCE_SECONDS``, then the owner's generation
    leases and one bounded collection step (§5.6). Registers the real
    applier when none is. Never raises: any exception is rolled back and
    logged to the diagnostic log, the next tick retries, and the tick's
    publication never waits on projection (P1-2). Never inside a build's
    open cut handle (§5.5 amendment 5a): that raises
    ``HeldSnapshotViolation``."""
    import _cctally_read_model_query as query
    query.forbid_owner_step("read-model owner tick")
    deadline = time.monotonic() + OWNER_TICK_SECONDS
    _PROJECTING[0] = True
    conn = None
    try:
        import _cctally_cache
        if DEFAULT_APPLIER is None:
            import _cctally_read_model_apply
            _cctally_read_model_apply.register()
        conn = _cctally_cache.open_cache_db()
        # D-TC1 Q2: the tick's connection owns its checkpoints before the
        # owner phase, the leases or the projector write on it.
        _arm_wal_checkpoints(conn)
        _run_owner_phase_if_due(conn, now=now)
        project_until = deadline - TICK_MAINTENANCE_SECONDS
        pending = False
        _LAST_TICK_ADVANCED[0] = False
        # #1152 §5.8: prunes a deadline or contention deferred, or a
        # provider the fixed order skipped, get the slice's start.
        store = _store_identity(conn)
        advanced = _owed_prunes(conn, store, project_until, now)
        for index, provider in enumerate(TICK_PROVIDERS):
            if time.monotonic() >= project_until:
                pending = True
                _PRUNE_OWED.update((store, skipped)
                                   for skipped in TICK_PROVIDERS[index:])
                break
            progress = run_projector(conn, provider, budget=TxBudget(),
                                     tick_deadline=project_until, now=now)
            pending = pending or getattr(progress, "state", None) == "working"
            # #1181 §5.5: an enrolment-only run is not projection progress.
            advanced = (advanced
                        or getattr(progress, "transactions", 0)
                        - getattr(progress, "enrolments", 0) > 0
                        or getattr(progress, "prune_progressed", False))
        _CATCH_UP_PENDING[0] = pending or _prune_owed(store)
        _LAST_TICK_ADVANCED[0] = advanced
        if time.monotonic() < project_until:
            sync_crossing_ladders(conn, deadline=project_until, now=now)
        if time.monotonic() < project_until:
            sync_root_configuration(conn, deadline=project_until, now=now)
        if db.accounting_feed_armed(conn):
            maintain_generation_leases(conn, now=now)
            collect_step(conn, budget=TxBudget(), deadline=deadline, now=now)
    except Exception as exc:
        # A failing tick never asks for more ticks (the next iteration
        # retries it).
        _CATCH_UP_PENDING[0] = False
        _LAST_TICK_ADVANCED[0] = False
        if conn is not None:
            _rollback(conn)
        locked = isinstance(exc, sqlite3.OperationalError) and \
            _is_lock_error(exc)
        _diagnostic("read-model-tick", "contended" if locked else "error",
                    exc=exc)
    finally:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass


# ── Codex quota crossing ladders (§5.4 H9) ──────────────────────────────────

#: Per store path: the crossing ladders this process's builds read that the
#: stored ladder did not fully hold, keyed ``(generation, block key,
#: partition)``. The owner's ladder step stores them; a build never writes.
_CROSSING_DEMANDS: "dict[str, dict[tuple[int, str, str], Any]]" = {}
#: Ladders one store may have pending (a build demands every current block
#: partition at most once per build, so this is far above any real count).
MAX_CROSSING_DEMANDS = 512


def _crossing_store() -> str:
    import _cctally_core
    return str(_cctally_core.CACHE_DB_PATH)


def note_crossing_ladders(generation: int, ladders) -> None:
    """Record ``(CrossingBlock, partition)`` ladders a reader found not
    (fully) stored for generation ``generation``; the owner's next ladder
    step stores them. In-memory, process-local and bounded."""
    pending = _CROSSING_DEMANDS.setdefault(_crossing_store(), {})
    for block, partition in ladders:
        key = (int(generation), str(block.block_key), str(partition))
        if key in pending or len(pending) < MAX_CROSSING_DEMANDS:
            pending[key] = block


def sync_crossing_ladders(conn, *, budget: TxBudget = TxBudget(),
                          deadline: float, holder: "str | None" = None,
                          now: "float | None" = None,
                          current_at: "float | None" = None) -> int:
    """The owner's crossing-ladder step (§5.4 H9), run after the projector.

    In fenced transactions on the Codex consumer this process holds (its
    positions unchanged, so the step is ordered with every projector
    transaction), and only on the active generation with no versioned
    application open: deletes the stored ladders of blocks that opened more
    than one block span before ``current_at`` (default: ``now``, the clock
    the fence's lease runs on), then stores each demanded ladder of
    that generation (``sync_ladder``: orphaned crossings deleted, the
    intervals a ladder change touches recomputed from slots and edges, the
    rest kept), as many as fit ``budget`` per transaction until
    ``deadline``. Demands of another generation, or of a block that is no
    longer current, are dropped. Returns how
    many demands remain when this call stored at least one, else 0 (no
    progress is possible: no demand, no lease, or a refused fence)."""
    pending = _CROSSING_DEMANDS.get(_crossing_store(), {})
    holder = holder or process_holder()
    digest = pricing_digest("codex")
    f = _cached_fence(conn, "codex", digest, holder)
    if f is None:
        return 0
    generation = target_generation(conn, f)
    if (generation is None or generation.state != "active"
            or generation.progress.get("versioned")
            or generation.applied_seq != f.acknowledged_seq):
        return 0
    import _lib_read_models as rm
    now_us = int((_now(now) if current_at is None else current_at)
                 * 1_000_000)
    # A demand of another generation, or of a block no longer current (it
    # would be collected again on the next step), is dropped unstored.
    for key in [k for k, block in pending.items()
                if k[0] != generation.generation
                or block.opening[0] < now_us - rm.CROSSING_BLOCK_SPAN_US]:
        pending.pop(key, None)
    import _cctally_read_model_apply as apply
    # #862 I8i: with no demand and no expired ladder there is nothing to
    # write, so no fenced transaction opens. Opening one anyway renewed the
    # lease on every tick, a commit every ~5 s at idle that moved cache.db's
    # write identity for every reuse keyed on it; the projector's idle path
    # keeps the lease (`_renew_if_half`).
    if not pending and not apply.expired_ladders_present(
            conn, generation.generation, now_us):
        return 0
    progressed = False
    collect = True
    while time.monotonic() < deadline and (collect or pending):
        done = []
        try:
            with _Tx(conn, None) as tx:
                new_f = _advance(conn, f, now=now)
                rows = 0
                if collect:
                    rows = apply.collect_expired_ladders(
                        conn, generation.generation, now_us,
                        limit=budget.max_rows)
                    collect = rows >= budget.max_rows
                for key, block in list(pending.items()):
                    if done and (rows >= budget.max_rows
                                 or tx.elapsed_ms() >= budget.max_ms):
                        break
                    try:
                        rows += apply.sync_ladder(conn, generation.generation,
                                                  block, key[2])
                    except ValueError:
                        pass
                    done.append(key)
                tx.commit()
        except _FenceLost:
            _remember_fence(conn, None, "codex", digest)
            return 0
        except sqlite3.OperationalError as exc:
            _rollback(conn)
            if not _is_lock_error(exc):
                raise
            return 0
        f = new_f
        _remember_fence(conn, f, "codex", digest)
        for key in done:
            pending.pop(key, None)
        progressed = progressed or bool(done)
        if not done and not collect:
            break
    return len(pending) if progressed else 0


# ── Codex root-configuration facts (§5.4 Codex root eligibility) ──────────

#: Per (store, generation): the retired set of an unfinished rebuild and the
#: page cursor to resume after (process-local; a restart rebuilds anew).
_ROOT_CONFIG_PROGRESS: "dict[tuple[str, int], tuple[frozenset, str]]" = {}


def _retired_candidates(conn, configured: "frozenset[str]") -> "frozenset":
    import _cctally_cache
    return _cctally_cache.codex_withholding_candidates(conn, configured)


def root_configuration_complete(conn, retired: "frozenset[str]", *,
                                generation: "int | None" = None) -> bool:
    """Whether the active Codex generation's facts are complete for the
    retired root set ``retired``."""
    import _cctally_read_model_apply as apply
    if generation is None:
        active = active_generation(conn, "codex")
        if active is None:
            return False
        generation = active.generation
    stored, complete = apply.root_configuration_state(conn, generation)
    return complete and stored == frozenset(retired)


def sync_root_configuration(conn, *, budget: TxBudget = TxBudget(),
                            deadline: float, holder: "str | None" = None,
                            now: "float | None" = None,
                            configured_root_keys: "frozenset[str] | None"
                            = None,
                            max_transactions: "int | None" = None) -> int:
    """The owner's root-configuration step (§5.4), run after the projector.

    The facts (``codex_retired_copies``, ``codex_cursor_facts``) are built
    for the live retired set: ``codex_withholding_candidates`` over the
    configured roots (``codex_configured_root_keys`` unless given). When
    the active generation's completed set differs (after bootstrap, a
    ``codex_source_roots`` change, a new entry root or a configuration
    change), ``rebuild_root_configuration`` refiles them in pages of
    ``budget.max_rows`` cursors, one fenced transaction each, under the
    same preconditions as the ladder step. A complete configuration costs
    one read and no write. Returns 1 while a rebuild remains unfinished
    after this call, else 0."""
    import _cctally_read_model_apply as apply
    holder = holder or process_holder()
    digest = pricing_digest("codex")
    f = _cached_fence(conn, "codex", digest, holder)
    if f is None:
        return 0
    generation = target_generation(conn, f)
    if (generation is None or generation.state != "active"
            or generation.progress.get("versioned")
            or generation.applied_seq != f.acknowledged_seq):
        return 0
    if configured_root_keys is None:
        import _cctally_cache
        configured_root_keys = _cctally_cache.codex_configured_root_keys()
    configured = frozenset(configured_root_keys)
    if root_configuration_complete(conn, _retired_candidates(conn, configured),
                                   generation=generation.generation):
        return 0
    key = (_store_identity(conn), generation.generation)
    done = 0
    while time.monotonic() < deadline and (
            max_transactions is None or done < max_transactions):
        try:
            with _Tx(conn, None) as tx:
                new_f = _advance(conn, f, now=now)
                retired = _retired_candidates(conn, configured)
                if root_configuration_complete(
                        conn, retired, generation=generation.generation):
                    tx.commit()
                    _ROOT_CONFIG_PROGRESS.pop(key, None)
                    f = new_f
                    _remember_fence(conn, f, "codex", digest)
                    return 0
                state = _ROOT_CONFIG_PROGRESS.get(key)
                after = state[1] if state and state[0] == retired else None
                resume = apply.rebuild_root_configuration(
                    conn, generation.generation, retired, after=after,
                    limit=budget.max_rows, seq=generation.applied_seq)
                tx.commit()
        except _FenceLost:
            _remember_fence(conn, None, "codex", digest)
            return 0
        except sqlite3.OperationalError as exc:
            _rollback(conn)
            if not _is_lock_error(exc):
                raise
            return 0
        f = new_f
        _remember_fence(conn, f, "codex", digest)
        done += 1
        if resume is None:
            _ROOT_CONFIG_PROGRESS.pop(key, None)
            return 0
        _ROOT_CONFIG_PROGRESS[key] = (retired, resume)
    return 1


def drain_through(conn, provider: str, head_seq: int, *,
                  applier: "ProjectionApplier | None" = None,
                  budget: TxBudget = TxBudget(),
                  max_seconds: "float | None" = None) -> None:
    """Run the projector until the provider's active generation reflects
    ``head_seq`` (explicit ``cache-sync``), or no further progress is
    possible (no applier, disarmed, rebuilding, leased elsewhere, or the
    key's applier failure stands)."""
    applier = applier or DEFAULT_APPLIER
    if applier is None or head_seq <= 0:
        return
    deadline = None if max_seconds is None else (
        time.monotonic() + max_seconds)
    idle = 0
    while deadline is None or time.monotonic() < deadline:
        progress = run_projector(conn, provider, budget=budget,
                                 tick_deadline=time.monotonic() + 0.25,
                                 applier=applier)
        if progress.state in ("no_applier", "disarmed", "rebuilding",
                              "leased", "raced", "failed"):
            return
        active = active_generation(conn, provider)
        if active is not None and active.applied_seq >= head_seq:
            return
        # #1181 §5.5: an enrolment-only run counts toward the idle exit.
        if progress.transactions - progress.enrolments == 0:
            idle += 1
            if idle >= 3:
                return
        else:
            idle = 0


# ── the Antigravity owner step and drain (#1144 S1 §6.7, §6.12) ──────────────

#: The drain's bound (§6.12), applied to every projector step.
ANTIGRAVITY_DRAIN_SECONDS = 30.0
#: One projector step's own tick inside the drain: a step holds the §6.7
#: lock set for at most about this long.
DRAIN_STEP_SECONDS = 0.25
#: The drain's clock (``time.monotonic``); a test seam.
_drain_clock = time.monotonic


@dataclass(frozen=True)
class DrainResult:
    """``status`` is ``drained``, ``empty`` or ``incomplete``; ``reason``
    names an incomplete drain's cause (``disarmed``, ``unavailable``,
    ``rebuilding``, ``leased``, ``raced``, ``failed``, ``contended``,
    ``stale`` or ``deadline``)."""

    status: str
    reason: "str | None" = None

    @property
    def label(self) -> str:
        return self.status if self.reason is None else (
            f"{self.status}:{self.reason}")


def _incomplete(reason: str) -> DrainResult:
    return DrainResult("incomplete", reason)


def _antigravity_locks(phase: str, deadline: float):
    """The §6.7 lock set for one owner-step or drain mutation, waited on no
    longer than the drain has left (``AntigravityLockContended`` past it)."""
    import _cctally_antigravity_ingest as ingest
    remaining = max(0.0, deadline - _drain_clock())
    return ingest.antigravity_locks(
        phase, timeout=min(ingest.LOCK_TIMEOUT_S, remaining))


def _default_selection(conn):
    import _cctally_antigravity_ingest as ingest
    return ingest.resolve_selection(conn, ingest.default_discovery())


def _seed_antigravity_count(conn, *, now: "float | None") -> bool:
    """Seed the Antigravity count when unseeded, in one write transaction
    (the caller holds the §6.7 lock set, so no Antigravity writer moves the
    table between the count and the upsert)."""
    for count_key, provider, sql in _count_sources((ANTIGRAVITY,)):
        if _count_seeded(conn, count_key):
            continue
        _begin(conn)
        try:
            if _count_seeded(conn, count_key):
                _rollback(conn)
                continue
            n = int(conn.execute(sql).fetchone()[0])
            conn.execute(_SEED_UPSERT, (count_key, provider, n,
                                        _iso(_now(now))))
            _commit(conn)
        except BaseException:
            _rollback(conn)
            raise
        return True
    return False


def _schedule_antigravity(conn, *, now: "float | None") -> "int | None":
    """Schedule the Antigravity generation of this binary's digest when the
    provider is ready and none is scheduled (one transaction)."""
    state = db.accounting_provider_readiness(conn, ANTIGRAVITY)
    digest = pricing_digest(ANTIGRAVITY)
    if (state is None or state[0] != "ready"
            or _scheduled_generation(conn, ANTIGRAVITY) is not None
            or _failure_current(conn, ANTIGRAVITY, digest)):
        return None
    _begin(conn)
    try:
        if _scheduled_generation(conn, ANTIGRAVITY) is not None:
            _rollback(conn)
            return None
        generation = _insert_generation(conn, ANTIGRAVITY, digest,
                                        state="bootstrap_pending", now=now)
        _commit(conn)
    except BaseException:
        _rollback(conn)
        raise
    return generation


def antigravity_owner_step(conn, *, deadline: float, selection=None,
                           applier: "ProjectionApplier | None" = None,
                           now: "float | None" = None) -> DrainResult:
    """Antigravity's projection work after an explicit sync (§6.7 step 5):
    on an armed store, arm the provider if it is missing, seed its count,
    schedule its generation, run ``drain_antigravity`` and one bounded
    collection of its own generations; a disarmed store does nothing
    (``incomplete:disarmed``). Works on Antigravity alone: no Claude or
    Codex count, alias count, generation or lease is touched. Every mutation
    holds the §6.7 lock set at its transaction boundary. ``deadline`` is on
    ``time.monotonic()``; ``selection`` defaults to the default discovery's.
    The result is logged through ``_diagnostic``; accounting never depends
    on it."""
    import _cctally_antigravity_ingest as ingest
    result = _incomplete("disarmed")
    try:
        if not db.accounting_admits_antigravity(conn):
            result = _incomplete("unavailable")
            return result
        if not db.accounting_feed_armed(conn):
            return result
        if applier is None:
            if DEFAULT_APPLIER is None:
                import _cctally_read_model_apply
                _cctally_read_model_apply.register()
            applier = DEFAULT_APPLIER
        if selection is None:
            selection = _default_selection(conn)
        if _drain_clock() >= deadline:
            result = _incomplete("deadline")
            return result
        try:
            with _antigravity_locks("owner_step", deadline):
                arm_provider(conn, ANTIGRAVITY, now=now)
                _seed_antigravity_count(conn, now=now)
                _schedule_antigravity(conn, now=now)
        except ingest.AntigravityLockContended:
            result = _incomplete("contended")
            return result
        result = drain_antigravity(conn, deadline=deadline,
                                   selection=selection, applier=applier,
                                   now=now)
        if _drain_clock() < deadline:
            try:
                with _antigravity_locks("drain", deadline):
                    collect_step(conn, applier=applier, deadline=deadline,
                                 now=now, providers=(ANTIGRAVITY,))
            except ingest.AntigravityLockContended:
                pass
        return result
    finally:
        _diagnostic("antigravity-drain", result.label, provider=ANTIGRAVITY)


def _selection_attempts(conn, selection) -> int:
    import _cctally_antigravity_ingest as ingest
    keys = list(selection.lineage_keys)
    total = 0
    for chunk in ingest._chunks(keys):
        marks = ", ".join("?" for _ in chunk)
        total += int(conn.execute(
            "SELECT COUNT(*) FROM antigravity_attempts"
            f" WHERE lineage_root_key IN ({marks})", chunk).fetchone()[0])
    return total


def _antigravity_cut_result(conn, selection, head: int) -> DrainResult:
    """§6.12 steps 4-5 in one read snapshot: a matching Antigravity cut that
    passes ``verify_cut``, is at or beyond ``head`` and certifies the
    selection (§6.0), then ``empty`` or ``drained`` by the selection's
    attempt rows in that same snapshot."""
    import _cctally_antigravity_ingest as ingest
    import _cctally_read_model_query as query
    conn.execute("BEGIN")
    try:
        cut = query.capture_cut(conn, (ANTIGRAVITY,))
        if cut is None:
            return _incomplete("stale")
        try:
            query.verify_cut(conn, cut)
        except query.CutMoved:
            return _incomplete("stale")
        item = cut.of(ANTIGRAVITY)
        if item.applied_seq < head:
            return _incomplete("stale")
        if not ingest.admission(conn, selection,
                                cut_head=item.applied_seq).certified:
            return _incomplete("stale")
        return DrainResult("empty" if _selection_attempts(conn, selection)
                           == 0 else "drained")
    finally:
        if conn.in_transaction:
            conn.execute("ROLLBACK")


def drain_antigravity(conn, *, deadline: float, selection,
                      applier: "ProjectionApplier | None" = None,
                      budget: TxBudget = TxBudget(),
                      now: "float | None" = None) -> DrainResult:
    """Drain the Antigravity projector through the feed head after a walk
    (§6.12). Disarmed: ``incomplete:disarmed``, no work. Armed: read the head
    H, run projector steps until the active generation reflects H (a missing
    generation bootstraps whatever H is, H = 0 included), keep its leases,
    then capture and check the cut (``_antigravity_cut_result``).

    ``deadline`` (``time.monotonic()``) bounds every step: none starts after
    it, and a step that overruns it (its own transactions committed or
    rolled back) ends the drain ``incomplete:deadline``. Each step and the
    lease maintenance hold the §6.7 lock set. The projector's own prune runs
    in each step, and a consumer the cutoff overtook re-enrols (re-bootstraps)
    at the next step."""
    import _cctally_antigravity_ingest as ingest
    applier = applier or DEFAULT_APPLIER
    if not db.accounting_feed_armed(conn):
        return _incomplete("disarmed")
    reason = _servability(conn, ANTIGRAVITY)
    if reason is not None:
        return _incomplete(reason)
    if applier is None:
        return _incomplete("failed")
    head = feed_head(conn, ANTIGRAVITY)
    digest = pricing_digest(ANTIGRAVITY)
    idle = 0
    while True:
        active = active_generation(conn, ANTIGRAVITY, digest)
        if active is not None and active.applied_seq >= head:
            break
        start = _drain_clock()
        if start >= deadline:
            return _incomplete("deadline")
        try:
            with _antigravity_locks("drain", deadline):
                progress = run_projector(
                    conn, ANTIGRAVITY, budget=budget,
                    tick_deadline=time.monotonic() + min(
                        DRAIN_STEP_SECONDS, max(0.0, deadline - start)),
                    applier=applier, now=now)
        except ingest.AntigravityLockContended:
            return _incomplete("contended")
        if progress.state in ("no_applier", "disarmed", "rebuilding",
                              "leased", "raced", "failed", "contended"):
            return _incomplete("failed" if progress.state == "no_applier"
                               else progress.state)
        if _drain_clock() > deadline:
            return _incomplete("deadline")
        # #1181 §5.5: an enrolment-only run counts toward the idle exit.
        if progress.transactions - progress.enrolments == 0:
            idle += 1
            if idle >= 3:
                return _incomplete("stale")
        else:
            idle = 0
    if _drain_clock() >= deadline:
        return _incomplete("deadline")
    try:
        with _antigravity_locks("drain", deadline):
            maintain_generation_leases(conn, now=now,
                                       providers=(ANTIGRAVITY,))
    except ingest.AntigravityLockContended:
        return _incomplete("contended")
    return _antigravity_cut_result(conn, selection, head)


# ── the owner-phase fallback capture (§5.5 step 2) ──────────────────────────

@dataclass(frozen=True)
class CaptureResult:
    """``captured`` with the cut inputs ``value``, or the limit that
    prevented the capture (``events``, ``bytes``, ``writes``, ``elapsed``,
    ``scopes``, ``lease``, ``versioned``)."""

    captured: bool
    value: Any = None
    reason: "str | None" = None
    lock_hold_ms: float = 0.0
    #: With ``defer_remember``: the committed capture's fence memory, for
    #: the caller to run once its pin is taken (#862 §1 F2.2).
    remember: "Callable[[], None] | None" = None


def owner_phase_capture(conn, providers: Sequence[str], *,
                        read_cut: Callable[[Any], Any],
                        applier: "ProjectionApplier | None" = None,
                        budget: TxBudget = TxBudget(),
                        holder: "str | None" = None,
                        now: "float | None" = None,
                        on_commit: "Callable[[], None] | None" = None,
                        defer_remember: bool = False,
                        ) -> CaptureResult:
    """Apply the remaining tail and read the cut inputs in ONE write
    transaction, within all four D4 limits (events, decoded bytes, dependent
    writes, elapsed including ``read_cut``), only while this process holds
    each provider's projector lease. Any limit reached first rolls back, so
    the caller keeps its last coherent publication. ``on_commit`` runs at
    the successful commit itself, before the fence memory is updated
    (#862 §1 F2.2), so a bookkeeping failure after it cannot hide the
    commit from the caller. ``defer_remember``: the fence memory (each
    provider's pricing digest and the store's ``PRAGMA database_list``) is
    not updated here but returned as ``remember``, so the step-2 handoff
    runs no owner work between its commit and its pin (F2.2)."""
    applier = applier or DEFAULT_APPLIER
    holder = holder or process_holder()
    if applier is None:
        return CaptureResult(False, reason="lease")
    fences = {}
    for provider in providers:
        f = _cached_fence(conn, provider, pricing_digest(provider), holder)
        if f is None:
            return CaptureResult(False, reason="lease")
        fences[provider] = f
    started = time.monotonic()
    events_used = 0
    bytes_used = 0
    writes = 0
    advanced = {}

    def over(reason: str) -> CaptureResult:
        _rollback(conn)
        return CaptureResult(False, reason=reason,
                             lock_hold_ms=(time.monotonic() - started) * 1000)

    _begin(conn)
    try:
        for provider, f in fences.items():
            generation = target_generation(conn, f)
            if (generation is None or generation.state != "active"
                    or generation.progress.get("versioned")):
                return over("versioned")
            head = feed_head(conn, provider)
            new_f = f
            if f.acknowledged_seq < head:
                rows = conn.execute(
                    f"SELECT {_FEED_COLUMNS} FROM accounting_change_feed"
                    " WHERE provider = ? AND seq > ? ORDER BY seq LIMIT ?",
                    (provider, f.acknowledged_seq,
                     budget.max_rows - events_used + 1)).fetchall()
                events = [decode_event(row) for row in rows]
                events_used += len(events)
                if events_used > budget.max_rows or (
                        events and events[-1].seq != head):
                    return over("events")
                bytes_used += sum(e.decoded_bytes for e in events)
                if bytes_used > budget.max_bytes:
                    return over("bytes")
                try:
                    new_f = _advance(conn, f, ack=head, staged=head, now=now)
                except _FenceLost:
                    return over("lease")
                masked = events
                if _has_fences_above(conn, generation.generation,
                                     events[0].seq - 1):
                    masked = [_mask(conn, applier, generation, e)
                              for e in events]
                with _applying(generation.generation):
                    stats = applier.apply_events(conn, provider, masked,
                                                 version_at=None)
                if stats.scopes_pending:
                    return over("scopes")
                writes += stats.rows_written
                if writes > budget.max_rows:
                    return over("writes")
                _save_generation(conn, generation.generation, now=now,
                                 applied_seq=head, target_seq=head)
            else:
                try:
                    new_f = _advance(conn, f, now=now)
                except _FenceLost:
                    return over("lease")
            advanced[provider] = new_f
            if (time.monotonic() - started) * 1000 > budget.max_ms:
                return over("elapsed")
        value = read_cut(conn)
        if (time.monotonic() - started) * 1000 > budget.max_ms:
            return over("elapsed")
        conn.commit()
        if on_commit is not None:
            on_commit()
    except BaseException:
        _rollback(conn)
        raise
    hold_ms = (time.monotonic() - started) * 1000

    def remember() -> None:
        for provider, new_f in advanced.items():
            _remember_fence(conn, new_f, provider, pricing_digest(provider))

    if defer_remember:
        return CaptureResult(True, value=value, lock_hold_ms=hold_ms,
                             remember=remember)
    remember()
    return CaptureResult(True, value=value, lock_hold_ms=hold_ms)


# ── pruning and the cutoff (§5.1; #1152) ─────────────────────────────────────
#
# #1152: one multi-statement prune transaction held the ``cache.db`` writer
# lock across every statement boundary, and each boundary re-acquires the
# GIL: beside a CPU-bound thread of the same process #862 measured holds of
# 156 ms and 65 ms against the 50 ms budget. Pruning now plans outside the
# writer lock and makes every change one guarded, non-``RETURNING`` DML
# statement in SQLite autocommit, so its lock is taken and released inside
# one ``sqlite3_step`` with the GIL released. Each statement carries the
# plan's identity (provider epoch, store incarnation, the 054 marker and the
# arm key), so a stale plan changes nothing. A call is a series of *slices*
# (``_prune``), each admitted under an elapsed deadline from per-store
# estimates and a learned DELETE width; spec
# ``docs/superpowers/specs/2026-12-04-1152-prune-elapsed-bound-design.md``.

#: #1152 §5.3: a carried zero count cut is recomputed once the head has
#: advanced this many sequences, or this many seconds have passed, since it
#: was computed (or once the identity or the floor changed), so a crossing
#: after ingest stops is found within a minute.
FEED_CUTOFF_RECHECK_SEQ = 4096
FEED_CUTOFF_RECHECK_SECONDS = 60
#: #1152 §5.1: ``prune_feed`` runs at most this many slices, another only
#: while one ends ``deadline`` or ``refused`` having deleted nothing.
PRUNE_SLICES = 4
#: #1152 §5.5: plan re-reads after a zero-row write, per slice.
PRUNE_REPLANS = 2
#: #1152 §5.6: a fresh process's first DELETE width (at most ``max_rows``).
PRUNE_START_ROWS = 16
#: Per ``(store, provider)`` (store: the main database path, as
#: ``_OWNER_STATE``): the learned DELETE width (§5.6); the last measured
#: estimates in ms, ``per_row``, ``release``, ``mark`` and ``wal`` (§5.5;
#: absent counts as 0); the carried cut (§5.3); the ``(plan identity,
#: cut)`` of a mark phase completed for that cut, so the next slice starts
#: at the release instead of repeating the marks (§5.4); and the pairs whose
#: due prune got no productive write in a tick (§5.8). ``_PRUNE_TURN``
#: rotates, per store, the provider the owner tick's owed turn starts with.
_PRUNE_WIDTH: "dict[tuple[str, str], int]" = {}
_PRUNE_MARKED: "dict[tuple[str, str], tuple[tuple, int]]" = {}
_PRUNE_EST: "dict[tuple[str, str], dict[str, float]]" = {}
_PRUNE_PLAN: "dict[tuple[str, str], _CarriedCut]" = {}
_PRUNE_OWED: "set[tuple[str, str]]" = set()
_PRUNE_TURN: "dict[str, int]" = {}


class PruneWrite(NamedTuple):
    """One prune write attempt (#1152 §5.6): ``op`` is ``clear_leaked``,
    ``mark``, ``release`` or ``delete``; ``elapsed_ms`` times only the
    statement's ``execute`` (writer acquisition and the post-step GIL wait
    included), an upper bound of its writer-lock hold; ``outcome`` is ``ok``
    or ``contended``."""

    op: str
    rows: int
    elapsed_ms: float
    outcome: str


class PruneSliceResult(NamedTuple):
    """One prune slice (#1152 §5.1): the events it deleted, whether it made
    a productive write (a mark, a floor advance or a deletion), and how it
    ended: ``idle`` (nothing due), ``done`` (nothing due left), ``budget``
    (deleted ``max_rows``), ``deadline``, ``refused`` (work due, the next
    unit's estimate did not fit), ``contended`` or ``stale``."""

    deleted: int
    progressed: bool
    outcome: str


class _CarriedCut(NamedTuple):
    """§5.3: a cut computed at ``(incarnation, epoch, floor)``; ``cut`` 0 is
    a zero count cut, computed at ``head`` and monotonic time ``at``."""

    ident: tuple
    head: int
    at: float
    cut: int


class _PrunePlan(NamedTuple):
    """One plan read. ``waiting`` counts the events an ordinary release may
    take (above the floor, read by every live consumer), at most
    ``FEED_RELEASE_EVENTS`` of them; ``releasable`` says that such a release
    is due (#1271)."""

    epoch: str
    head: int
    floor: int
    incarnation: "str | None"
    armed: bool
    leaked: bool
    prefix: bool
    waiting: int
    releasable: bool
    oldest: "str | None"

    def identity(self) -> tuple:
        return (self.incarnation, self.epoch, self.armed)


def _prune_clock() -> float:
    """Every prune timing reads this (tests replace it)."""
    return time.monotonic()


def _prune_write(conn, op: str, sql: str, params) -> PruneWrite:
    """Run one prune write and time only its ``execute`` (#1152 §5.6). A
    lock error is returned as ``contended``, never raised; any other error
    is logged (op, elapsed, error class) and re-raised. Nothing else runs
    inside the timed interval, so a recorder wrapping this sees every
    attempt."""
    started = _prune_clock()
    try:
        cursor = conn.execute(sql, params)
    except sqlite3.OperationalError as exc:
        elapsed = (_prune_clock() - started) * 1000.0
        if _is_lock_error(exc):
            return PruneWrite(op, 0, elapsed, "contended")
        _diagnostic("read-model-prune", "error",
                    detail=f"op={op} elapsed_ms={elapsed:.3f}", exc=exc)
        raise
    except sqlite3.Error as exc:
        elapsed = (_prune_clock() - started) * 1000.0
        _diagnostic("read-model-prune", "error",
                    detail=f"op={op} elapsed_ms={elapsed:.3f}", exc=exc)
        raise
    elapsed = (_prune_clock() - started) * 1000.0
    return PruneWrite(op, max(0, int(cursor.rowcount)), elapsed, "ok")


#: The provider's prune limit: the head, or the lowest acknowledgement of a
#: ``live`` consumer, its lease expired or not (P2-3), whichever is lower.
#: Read inside every statement that uses it (§5.7 (a)).
_PRUNE_CAP = (
    "COALESCE((SELECT MIN(acknowledged_seq) FROM accounting_feed_consumers"
    " WHERE provider = :p AND state = 'live'), {head})")
_PRUNE_LIMIT = (
    "MIN((SELECT head_seq FROM accounting_feed_state WHERE provider = :p), "
    + _PRUNE_CAP.format(
        head="(SELECT head_seq FROM accounting_feed_state"
        " WHERE provider = :p)") + ")")
#: The DELETE width is bound as ``CAST(:w AS INTEGER)``: SQLite re-prepares
#: a statement whose bare ``LIMIT`` parameter changes value (the planner
#: reads it), and the learned width changes as it doubles, so a bare ``:w``
#: would re-compile the drain and the paced release on each change.
#: §5.4: every prune write changes nothing unless the plan's identity holds.
_PRUNE_GUARD = (
    " AND (SELECT feed_epoch FROM accounting_feed_state WHERE provider = :p)"
    " IS :epoch"
    " AND EXISTS (SELECT 1 FROM schema_migrations WHERE name = :migration)"
    " AND EXISTS (SELECT 1 FROM cache_meta WHERE key = :armed_key)"
    " AND (SELECT value FROM cache_meta WHERE key = 'cache_incarnation_id')"
    " IS :incarnation")
_PRUNE_PLAN_SQL = (
    "SELECT s.feed_epoch, s.head_seq, s.floor_seq,"
    " (SELECT value FROM cache_meta WHERE key = 'cache_incarnation_id'),"
    " EXISTS (SELECT 1 FROM schema_migrations WHERE name = :migration)"
    " AND EXISTS (SELECT 1 FROM cache_meta WHERE key = :armed_key),"
    " EXISTS (SELECT 1 FROM cache_meta WHERE key IN (:marker, :suppress)),"
    " EXISTS (SELECT 1 FROM accounting_change_feed WHERE provider = :p"
    " AND seq <= s.floor_seq),"
    " (SELECT COUNT(*) FROM (SELECT 1 FROM accounting_change_feed"
    " WHERE provider = :p AND seq > s.floor_seq AND seq <= MIN(s.head_seq, "
    + _PRUNE_CAP.format(head="s.head_seq") + ") LIMIT :batch)),"
    " (SELECT captured_at FROM accounting_change_feed WHERE provider = :p"
    " AND seq > s.floor_seq ORDER BY seq LIMIT 1)"
    " FROM accounting_feed_state s WHERE s.provider = :p")
_PRUNE_LEAKED_SQL = (
    "DELETE FROM cache_meta WHERE key IN (:marker, :suppress)" + _PRUNE_GUARD)
_PRUNE_DRAIN_SQL = (
    "DELETE FROM accounting_change_feed WHERE seq IN (SELECT seq FROM"
    " accounting_change_feed WHERE provider = :p AND seq <= (SELECT floor_seq"
    " FROM accounting_feed_state WHERE provider = :p) ORDER BY seq LIMIT CAST(:w AS INTEGER))"
    + _PRUNE_GUARD)
_PRUNE_MARK_SQL = (
    "UPDATE accounting_feed_consumers SET state = 'rebuild_required',"
    " lease_token = NULL WHERE name IN (SELECT name FROM"
    " accounting_feed_consumers WHERE provider = :p AND acknowledged_seq < :cut"
    " AND (state <> 'rebuild_required' OR lease_token IS NOT NULL)"
    " ORDER BY name LIMIT :n)"
    " AND :cut > (SELECT floor_seq FROM accounting_feed_state"
    " WHERE provider = :p)" + _PRUNE_GUARD)
_PRUNE_CUT_RELEASE_SQL = (
    "UPDATE accounting_feed_state SET floor_seq = MIN(:cut, head_seq, "
    + _PRUNE_CAP.format(head="head_seq") + "), pruned_at = :now"
    " WHERE provider = :p AND MIN(:cut, head_seq, "
    + _PRUNE_CAP.format(head="head_seq") + ") > floor_seq" + _PRUNE_GUARD)
_PRUNE_PACED_RELEASE_SQL = (
    "UPDATE accounting_feed_state SET floor_seq = (SELECT MAX(seq) FROM"
    " (SELECT seq FROM accounting_change_feed WHERE provider = :p"
    " AND seq > :floor AND seq <= " + _PRUNE_LIMIT
    + " ORDER BY seq LIMIT CAST(:w AS INTEGER))), pruned_at = :now"
    " WHERE provider = :p AND floor_seq = :floor"
    " AND NOT EXISTS (SELECT 1 FROM accounting_change_feed WHERE provider = :p"
    " AND seq <= :floor)"
    " AND EXISTS (SELECT 1 FROM accounting_change_feed WHERE provider = :p"
    " AND seq > :floor AND seq <= " + _PRUNE_LIMIT + ")" + _PRUNE_GUARD)
#: §5.5: the estimate terms of each unit's cost.
_PRUNE_TERMS = {"clear_leaked": ("wal",), "drain": ("per_row", "wal"),
                "mark": ("mark", "wal"), "release": ("release", "wal"),
                "pair": ("release", "per_row", "wal")}


def _prune_params(provider: str) -> dict:
    return {"p": provider, "migration": db.ACCOUNTING_READ_MODELS_MIGRATION,
            "armed_key": db.ACCOUNTING_FEED_ARMED_KEY,
            "marker": db.ACCOUNTING_WRITER_MARKER_KEY,
            "suppress": db.ACCOUNTING_FEED_SUPPRESS_KEY}


def _plan_read(conn, provider: str, moment: float) -> "_PrunePlan | None":
    """§5.3's plan read: one autocommit SELECT outside the writer lock.

    An ordinary release is due at ``moment`` with a full batch, or when the
    oldest event it could take is old enough (#1271). That event is the oldest
    one above the floor, because events are released in order."""
    row = conn.execute(
        _PRUNE_PLAN_SQL,
        {**_prune_params(provider), "batch": FEED_RELEASE_EVENTS}).fetchone()
    if row is None:
        return None
    waiting, oldest = int(row[7]), row[8]
    releasable = waiting > 0 and (
        waiting >= FEED_RELEASE_EVENTS
        or oldest <= _iso(moment - FEED_RELEASE_SECONDS))
    return _PrunePlan(row[0], int(row[1]), int(row[2]), row[3], bool(row[4]),
                      bool(row[5]), bool(row[6]), waiting, releasable, oldest)


def _count_cut(conn, provider: str, floor: int, head: int) -> int:
    """The count cutoff's sequence (0 when within 131,072 events)."""
    if head - floor <= FEED_CUTOFF_EVENTS:
        return 0
    row = conn.execute(
        "SELECT seq FROM accounting_change_feed WHERE provider = ?"
        " AND seq > ? ORDER BY seq DESC LIMIT 1 OFFSET ?",
        (provider, floor, FEED_CUTOFF_EVENTS)).fetchone()
    return 0 if row is None else int(row[0])


def _age_cut(conn, provider: str, floor: int, oldest: "str | None",
             now: float) -> int:
    """The seven-day cutoff's sequence (0 when the oldest retained event
    above the floor is younger)."""
    limit_text = _iso(now - FEED_CUTOFF_SECONDS)
    if oldest is None or oldest >= limit_text:
        return 0
    row = conn.execute(
        "SELECT MAX(seq) FROM accounting_change_feed WHERE provider = ?"
        " AND seq > ? AND captured_at < ?",
        (provider, floor, limit_text)).fetchone()
    return 0 if row is None or row[0] is None else int(row[0])


def _cutoff_seq(conn, provider: str, floor: int, head: int,
                now: float) -> int:
    """The highest sequence the cutoff removes (0 when within bounds),
    computed afresh."""
    oldest = conn.execute(
        "SELECT captured_at FROM accounting_change_feed"
        " WHERE provider = ? AND seq > ? ORDER BY seq LIMIT 1",
        (provider, floor)).fetchone()
    return max(_count_cut(conn, provider, floor, head),
               _age_cut(conn, provider, floor,
                        None if oldest is None else oldest[0], now))


def _pending_cut(conn, provider: str, key: tuple, plan: _PrunePlan,
                 now: float) -> int:
    """§5.3: the cut above the plan's floor (0 when none), from the carried
    cut when it still holds."""
    ident = (plan.incarnation, plan.epoch, plan.floor)
    carried = _PRUNE_PLAN.get(key)
    count = None
    if carried is not None and carried.ident == ident:
        if carried.cut > plan.floor:
            return carried.cut
        if (carried.cut == 0
                and plan.head - carried.head < FEED_CUTOFF_RECHECK_SEQ
                and _prune_clock() - carried.at < FEED_CUTOFF_RECHECK_SECONDS):
            count = 0
    if count is None:
        count = 0
        if plan.head - plan.floor > FEED_CUTOFF_EVENTS:
            # Only a read's result is carried: within the event count the
            # count cut is 0 without one.
            count = _count_cut(conn, provider, plan.floor, plan.head)
            _PRUNE_PLAN[key] = _CarriedCut(ident, plan.head, _prune_clock(),
                                           count)
    cut = max(count, _age_cut(conn, provider, plan.floor, plan.oldest, now))
    if cut > count:
        _PRUNE_PLAN[key] = _CarriedCut(ident, plan.head, _prune_clock(), cut)
    return cut if cut > plan.floor else 0


def _prune_due(conn, provider: str, moment: float) -> bool:
    """Whether ``provider``'s feed has pruning due: a leaked writer row (on
    an armed store), a released prefix (events at or below the floor), a batch
    of releasable events or an old one (#1271), or a cut, computed afresh (no
    carried state), so the soak settler's final check is authoritative."""
    plan = _plan_read(conn, provider, moment)
    if plan is None:
        return False
    if (plan.armed and plan.leaked) or plan.prefix or plan.releasable:
        return True
    return _cutoff_seq(conn, provider, plan.floor, plan.head,
                       moment) > plan.floor


def _prune_cost(est: "dict[str, float]", kind: str, rows: int = 1) -> float:
    """§5.5: a unit's estimated cost in ms."""
    per_row = est.get("per_row", 0.0)
    wal = est.get("wal", 0.0)
    if kind == "drain":
        return rows * per_row + wal
    if kind == "pair":
        return est.get("release", 0.0) + rows * per_row + 2 * wal
    if kind == "mark":
        return est.get("mark", 0.0) + wal
    if kind == "release":
        return est.get("release", 0.0) + wal
    return wal


def _set_busy_timeout(conn, ms: int) -> None:
    """Set the connection's busy timeout outside the statement cache. The
    value changes with every write (the time left), and ``execute`` would
    cache each distinct ``PRAGMA`` text, evicting the connection's reused
    statements; ``executescript`` prepares it once and keeps nothing. Only
    called in autocommit (``isolation_level`` None, no open transaction),
    where ``executescript`` commits nothing."""
    conn.executescript(f"PRAGMA busy_timeout = {int(ms)}")


class _PruneSlice:
    """One slice of ``_prune`` (#1152 §5.2-§5.6)."""

    def __init__(self, conn, provider: str, budget: TxBudget,
                 deadline: float, moment: float, key: tuple):
        self.conn = conn
        self.provider = provider
        self.budget = budget
        self.deadline = deadline
        self.moment = moment
        self.key = key
        self.est = _PRUNE_EST.setdefault(key, {})
        self.params = _prune_params(provider)
        self.deleted = 0
        self.progressed = False
        self.found = False
        self.admitted = False
        self.allowance = 0.0
        self.saved = None

    def remaining(self) -> float:
        return (self.deadline - _prune_clock()) * 1000.0

    def result(self, outcome: str) -> PruneSliceResult:
        return PruneSliceResult(self.deleted, self.progressed, outcome)

    def restore(self) -> None:
        """§5.2: put the caller's busy timeout and ``isolation_level`` back,
        also after an exception."""
        if self.saved is None:
            return
        level, timeout = self.saved
        self.saved = None
        try:
            _set_busy_timeout(self.conn, timeout)
        finally:
            self.conn.isolation_level = level

    def write(self, op: str, sql: str, extra: dict) -> PruneWrite:
        """One guarded autocommit write whose lock wait is capped by the
        time left (1 ms past the deadline), then its post-commit WAL work,
        timed outside the write."""
        conn = self.conn
        if self.saved is None:
            timeout = int(conn.execute("PRAGMA busy_timeout").fetchone()[0])
            self.saved = (conn.isolation_level, timeout)
            conn.isolation_level = None
            _arm_wal_checkpoints(conn)
        _set_busy_timeout(conn, max(1, math.ceil(self.remaining())))
        written = _prune_write(conn, op, sql, {**self.params, **extra})
        if written.outcome == "ok":
            started = _prune_clock()
            _wal_after_commit(conn)
            self.est["wal"] = (_prune_clock() - started) * 1000.0
        return written

    def width(self) -> int:
        cap = self.budget.max_rows - self.deleted
        return max(1, min(_PRUNE_WIDTH.get(self.key, PRUNE_START_ROWS),
                          self.budget.max_rows, cap))

    def fit(self, kind: str, left: float) -> int:
        """The largest width whose cost fits ``left`` ms (0: none)."""
        width = self.width()
        per_row = self.est.get("per_row", 0.0)
        fixed = _prune_cost(self.est, kind, 0)
        if fixed + per_row > left:
            return 0
        if per_row <= 0:
            return width
        return max(1, min(width, int((left - fixed) / per_row)))

    def learn_delete(self, written: PruneWrite, width: int) -> None:
        """§5.6: the next width and the per-row estimate from a DELETE. A
        DELETE that finished under the target grows the width by at least
        one row: its elapsed includes a fixed per-statement cost (M1: the
        post-step GIL wait), which would otherwise pin a small width."""
        if written.rows <= 0:
            return
        elapsed = written.elapsed_ms
        self.est["per_row"] = elapsed / written.rows
        max_rows = self.budget.max_rows
        if elapsed <= 0:
            nxt = min(max_rows, 2 * width)
        else:
            target = PAGE_TARGET_FRACTION * self.budget.max_ms
            floor = width + 1 if elapsed < target else 1
            nxt = min(max_rows, 2 * width,
                      max(int(width * target / elapsed), floor))
        _PRUNE_WIDTH[self.key] = max(1, nxt)

    def refuse(self, kind: str) -> PruneSliceResult:
        """§5.5 recovery: when no unit was admitted in this slice, or when
        even one row of the refused unit exceeds the allowance the slice had
        after planning (it could not fit alone), scale the unit's estimates
        so its one-row cost is at most half that allowance (and at least
        halve them). A sample can be sporadic: the commit that ran a
        size-triggered PASSIVE checkpoint (~200 ms) leaves a ``wal`` term
        far above the next commit's WAL work, which is small once that
        checkpoint has run. Halving once per refusing slice would take
        about log2(cost / allowance) slices to recover, so ``prune_feed``
        would yield 0 with work due; scaled, the next slice with a similar
        allowance admits one row, with half the allowance as margin, and
        its fresh sample replaces the estimate."""
        cost = _prune_cost(self.est, kind)
        if not self.admitted or cost > self.allowance:
            factor = 0.5
            if cost > 0 and self.allowance > 0:
                factor = min(0.5, 0.5 * self.allowance / cost)
            for term in _PRUNE_TERMS[kind]:
                if term in self.est:
                    self.est[term] *= factor
        return self.result("refused")

    def delete(self, width: int) -> "PruneWrite":
        written = self.write("delete", _PRUNE_DRAIN_SQL, {"w": width})
        if written.outcome == "ok":
            self.learn_delete(written, width)
            self.deleted += written.rows
            self.progressed = self.progressed or written.rows > 0
        return written

    def run(self) -> PruneSliceResult:
        conn, provider = self.conn, self.provider
        plan = _plan_read(conn, provider, self.moment)
        if plan is None or not plan.armed:
            return self.result("idle")
        identity = plan.identity()
        # §5.4's guard: every write names the planned epoch and incarnation.
        self.params.update(epoch=plan.epoch, incarnation=plan.incarnation)
        self.allowance = self.remaining()
        replans = 0
        releasing = False
        # A mark phase completed by an earlier slice carries over: a slice
        # that marks and then lacks the time for the release would otherwise
        # repeat the marks every slice, and under a steady per-statement
        # cost the release would never fit. Safety does not rest on it: the
        # release caps the floor at the lowest live acknowledgement inside
        # its statement, so a consumer the carried marks missed holds it.
        marked_cut = 0
        carried = _PRUNE_MARKED.get(self.key)
        if carried is not None:
            if carried[0] == identity:
                marked_cut = carried[1]
            else:
                del _PRUNE_MARKED[self.key]
        while True:
            if self.deleted >= self.budget.max_rows:
                return self.result("budget")
            cut = 0
            if plan.leaked:
                kind = "clear_leaked"
            elif plan.prefix:
                kind = "drain"
            else:
                cut = _pending_cut(conn, provider, self.key, plan,
                                   self.moment)
                if cut:
                    kind = "release" if marked_cut == cut else "mark"
                elif plan.releasable or (releasing and plan.waiting):
                    # A release that began takes the whole batch: its pairs
                    # are narrower, and the rest alone would not be due.
                    kind = "pair"
                    releasing = True
                else:
                    return self.result("done" if self.found else "idle")
            self.found = True
            left = self.remaining()
            if left <= 0:
                return self.result("deadline")
            width = 0
            if kind in ("drain", "pair"):
                width = self.fit(kind, left)
                if not width:
                    return self.refuse(kind)
            elif _prune_cost(self.est, kind) > left:
                return self.refuse(kind)
            self.admitted = True
            replan = False
            if kind == "clear_leaked":
                written = self.write("clear_leaked", _PRUNE_LEAKED_SQL, {})
                replan = written.rows == 0
            elif kind == "drain":
                written = self.delete(width)
                replan = written.rows == 0
            elif kind == "mark":
                n = max(1, self.budget.max_rows)
                written = self.write("mark", _PRUNE_MARK_SQL,
                                     {"cut": cut, "n": n})
                if written.outcome == "ok":
                    self.est["mark"] = written.elapsed_ms
                    self.progressed = self.progressed or written.rows > 0
                    if written.rows < n:
                        marked_cut = cut
                        _PRUNE_MARKED[self.key] = (identity, cut)
            elif kind == "release":
                written = self.write("release", _PRUNE_CUT_RELEASE_SQL,
                                     {"cut": cut, "now": _iso(self.moment)})
                if written.outcome == "ok":
                    self.est["release"] = written.elapsed_ms
                    self.progressed = self.progressed or written.rows > 0
                replan = written.rows == 0
                # A consumer that enrolled live below the cut after the marks
                # holds the floor below it until a later mark covers it.
                marked_cut = 0
                _PRUNE_MARKED.pop(self.key, None)
            else:
                written = self.write(
                    "release", _PRUNE_PACED_RELEASE_SQL,
                    {"floor": plan.floor, "w": width,
                     "now": _iso(self.moment)})
                if written.outcome == "ok":
                    self.est["release"] = written.elapsed_ms
                    replan = written.rows == 0
                    if not replan:
                        # The pair's DELETE runs without a fresh deadline
                        # check (§5.5); its lock wait is still capped.
                        self.progressed = True
                        written = self.delete(width)
                        replan = written.rows == 0
            if written.outcome != "ok":
                return self.result("contended")
            if replan:
                if replans >= PRUNE_REPLANS:
                    return self.result("contended")
                if self.remaining() <= 0:
                    return self.result("deadline")
                replans += 1
            plan = _plan_read(conn, provider, self.moment)
            if plan is None or plan.identity() != identity:
                _PRUNE_PLAN.pop(self.key, None)
                return self.result("stale")


def _prune(conn, provider: str, *, budget: TxBudget,
           tick_deadline: "float | None",
           now: "float | None") -> PruneSliceResult:
    """One prune slice (#1152 §5.1-§5.8), when due.

    Plans outside the writer lock, then admits units in priority order
    (leaked writer rows, the released prefix, the cutoff's marks and
    release, a paced release and its DELETE), each write one guarded
    autocommit statement, until nothing is due, ``budget.max_rows`` events
    were deleted, or admission stops at the deadline ``min(start +
    budget.max_ms, tick_deadline)``. The continuation is durable (the
    floor, the marks, any released prefix) plus the carried width,
    estimates and cut. A no-op inside an open transaction or with a
    non-positive budget; never raises a lock error. Records the pair owed
    when it found work and made no productive write (§5.8)."""
    if conn.in_transaction or budget.max_ms <= 0 or budget.max_rows <= 0:
        return PruneSliceResult(0, False, "idle")
    # The slice deadline is on ``_prune_clock()`` and ``tick_deadline`` on
    # ``time.monotonic()``: the same clock in production, so a test that
    # replaces ``_prune_clock`` must pass a ``tick_deadline`` on its clock.
    deadline = _prune_clock() + budget.max_ms / 1000.0
    if tick_deadline is not None:
        deadline = min(deadline, tick_deadline)
    key = (_store_identity(conn), provider)
    work = _PruneSlice(conn, provider, budget, deadline, _now(now), key)
    try:
        try:
            # A store without the 054 tables has nothing to plan (the plan
            # read names them); checked here, where the call graph of the
            # access registry reaches it.
            if db.accounting_feed_armed(conn):
                result = work.run()
            else:
                result = work.result("idle")
        except sqlite3.OperationalError as exc:
            if not _is_lock_error(exc):
                raise
            result = work.result("contended")
    finally:
        work.restore()
    if result.outcome in ("idle", "done") or result.progressed:
        _PRUNE_OWED.discard(key)
    elif work.found and result.outcome in ("deadline", "refused",
                                           "contended"):
        # A lock error before any work was found (the plan read) leaves
        # the debt as it was: owing a turn needs found work (§5.8).
        _PRUNE_OWED.add(key)
    return result


def prune_feed(conn, provider: str, *, budget: TxBudget = TxBudget(),
               now: "float | None" = None) -> int:
    """Bounded pruning, when due (§5.1; #1152).

    Deletes events at or below the lowest pruning position of a ``live``
    consumer, leased or expired (all of them when there is none), once a batch
    of them or an old one waits (``_plan_read``, #1271). Each write first
    releases the floor to the highest sequence it will delete, in its own
    guarded write capped by the head and that position, then deletes
    the released events. When the retained feed exceeds 131,072 events or
    seven days of ``captured_at``, the cutoff first sets every overtaken
    consumer ``rebuild_required`` and clears its lease token, in bounded
    resumable batches, then advances the floor (no epoch is re-minted, so a
    covered consumer stays covered). Every write is one autocommit statement
    admitted under an elapsed deadline of ``budget.max_ms``. Runs up to
    ``PRUNE_SLICES`` slices, another only while one ends ``deadline`` or
    ``refused`` having deleted nothing. Returns the number of events this
    call deleted. A return of 0 does not mean the feed is pruned: the call
    may have yielded with work due (lock contention, or estimates above the
    budget that its refused slices only lowered), so a caller that needs
    completion checks ``_prune_due``. A no-op on a disarmed store or inside
    an open transaction; never raises a lock error."""
    if conn.in_transaction or budget.max_ms <= 0 or budget.max_rows <= 0:
        return 0
    deleted = 0
    for _ in range(PRUNE_SLICES):
        result = _prune(conn, provider, budget=budget, tick_deadline=None,
                        now=now)
        deleted += result.deleted
        if result.deleted or result.outcome not in ("deadline", "refused"):
            break
    return deleted


def _prune_owed(store: str) -> bool:
    """Whether ``_owed_prunes`` has a turn to give. Antigravity's debt is not
    one: its own writer prunes its feed (#1146 S3 §6.3), so counting it would
    keep the legacy catch-up awake for nothing."""
    return any(key[0] == store and key[1] in TICK_PROVIDERS for key in _PRUNE_OWED)


def _owed_prunes(conn, store: str, tick_deadline: float,
                 now: "float | None") -> bool:
    """§5.8: the owner tick's owed turn, before its provider loop: one slice
    for each owed provider, the starting provider rotating each tick, under
    ``tick_deadline``. Returns whether any made a productive write."""
    owed = [p for p in TICK_PROVIDERS if (store, p) in _PRUNE_OWED]
    if not owed:
        return False
    turn = _PRUNE_TURN.get(store, 0) % len(TICK_PROVIDERS)
    _PRUNE_TURN[store] = turn + 1
    advanced = False
    for provider in TICK_PROVIDERS[turn:] + TICK_PROVIDERS[:turn]:
        if (store, provider) not in _PRUNE_OWED:
            continue
        # ``tick_deadline`` is on ``time.monotonic()``, which ``_prune``
        # compares with its ``_prune_clock()`` slice deadline (the same
        # clock in production).
        if time.monotonic() >= tick_deadline:
            break
        result = _prune(conn, provider, budget=TxBudget(),
                        tick_deadline=tick_deadline, now=now)
        advanced = advanced or result.progressed
    return advanced


# ── generation leases, retirement and collection (§5.6) ──────────────────────

@dataclass(frozen=True)
class Lease:
    generation: int
    holder: str
    pid: int
    process_start_time: str
    purpose: str
    lease_until: str


_ADMIT = {"reader": ("active", "superseded"),
          "builder": ("bootstrap_pending", "building", "active", "superseded")}


def acquire_generation_lease(conn, generation_id: int, purpose: str, *,
                             holder: "str | None" = None,
                             now: "float | None" = None) -> "Lease | None":
    """One transaction that admits only an admissible generation (a reader:
    ``active`` or ``superseded``), rechecking the state, and writes this
    process's lease row (one per process and generation, ten minutes).
    Returns None when the generation is retiring, failed or gone."""
    if purpose not in _ADMIT:
        raise ValueError(f"unknown lease purpose {purpose!r}")
    holder = holder or process_holder()
    pid, start = _split_holder(holder)
    moment = _now(now)
    until = _iso(moment + LEASE_SECONDS)
    _begin(conn)
    try:
        states = _ADMIT[purpose]
        row = conn.execute(
            "SELECT state FROM read_model_generations WHERE generation = ?",
            (generation_id,)).fetchone()
        if row is None or row[0] not in states:
            conn.rollback()
            return None
        conn.execute(
            "INSERT INTO read_model_generation_leases (generation, holder, pid,"
            " process_start_time, purpose, lease_until)"
            " VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(generation, holder) DO"
            " UPDATE SET purpose = excluded.purpose,"
            " lease_until = excluded.lease_until",
            (generation_id, holder, pid or 0, start or "unknown", purpose,
             until))
        _commit(conn)
    except BaseException:
        _rollback(conn)
        raise
    return Lease(generation_id, holder, pid or 0, start or "unknown", purpose,
                 until)


def renew_leases(conn, *, holder: "str | None" = None,
                 now: "float | None" = None) -> None:
    """Renew this process's generation leases once half expired, only for
    generations that still admit them (a retiring generation's lease runs
    out instead). At most one small write per five minutes per process."""
    holder = holder or process_holder()
    moment = _now(now)
    half = _iso(moment + LEASE_SECONDS / 2)
    if conn.execute(
            "SELECT 1 FROM read_model_generation_leases WHERE holder = ?"
            " AND lease_until <= ? LIMIT 1", (holder, half)).fetchone() is None:
        return
    _begin(conn)
    try:
        conn.execute(
            "UPDATE read_model_generation_leases SET lease_until = ?"
            " WHERE holder = ? AND lease_until <= ? AND generation IN ("
            " SELECT generation FROM read_model_generations"
            " WHERE state IN ('bootstrap_pending', 'building', 'active',"
            " 'superseded'))",
            (_iso(moment + LEASE_SECONDS), holder, half))
        _commit(conn)
    except BaseException:
        _rollback(conn)
        raise


def _live_leases(conn, generation_id: int, now_text: str) -> int:
    """Leases on the generation that are unexpired AND whose process (pid
    with that start time) still exists; dead holders are ignored."""
    count = 0
    for holder, _until in conn.execute(
            "SELECT holder, lease_until FROM read_model_generation_leases"
            " WHERE generation = ? AND lease_until > ?",
            (generation_id, now_text)).fetchall():
        if holder_alive(holder):
            count += 1
    return count


def _retained_failure(conn, generation: Generation) -> bool:
    """A generation marked ``failed`` by a standing applier failure: it is
    kept (never served) as the failure's evidence until a new rebuild token,
    digest or kernel clears the failure, then collected."""
    failure = generation.progress.get("failure")
    if generation.state != "failed" or not isinstance(failure, dict):
        return False
    row = conn.execute(
        "SELECT failed_token FROM accounting_feed_consumers WHERE name = ?",
        (consumer_name(generation.provider, generation.pricing_digest),)
    ).fetchone()
    state = db.accounting_provider_readiness(conn, generation.provider)
    return (row is not None and row[0] is not None and state is not None
            and row[0] == state[1] == failure.get("token"))


def _retire_reason(conn, generation: Generation, now_text: str,
                   ) -> "str | None":
    if generation.state == "failed" and _retained_failure(conn, generation):
        return None
    if generation.state in ("superseded", "failed"):
        return generation.state
    if generation.state not in ("active", "bootstrap_pending", "building"):
        return None
    state = _feed_state(conn, generation.provider)
    if (generation.state == "active" and state is not None
            and generation.applied_seq < state[2]):
        return "below_floor"
    if generation.store_incarnation != (store_incarnation(conn) or ""):
        return "incarnation"
    if generation.state == "active":
        # Replaced: another pointer (digest, kernel or format) of the same
        # provider and incarnation is active and was maintained more
        # recently (``updated_at`` moves with every applied transaction).
        updated = conn.execute(
            "SELECT updated_at FROM read_model_generations"
            " WHERE generation = ?", (generation.generation,)).fetchone()[0]
        newer = conn.execute(
            "SELECT 1 FROM read_model_generations WHERE provider = ?"
            " AND state = 'active' AND generation != ?"
            " AND store_incarnation = ? AND (pricing_digest IS NOT ?"
            " OR kernel_version IS NOT ? OR projection_format IS NOT ?)"
            " AND (updated_at > ? OR (updated_at = ? AND generation > ?))"
            " LIMIT 1",
            (generation.provider, generation.generation,
             generation.store_incarnation, generation.pricing_digest,
             generation.kernel_version, generation.projection_format,
             updated, updated, generation.generation)).fetchone()
        if newer is not None and _live_leases(
                conn, generation.generation, now_text) == 0:
            return "pointer_replaced"
    return None


def retire_generation(conn, generation_id: int, *,
                      now: "float | None" = None) -> bool:
    """Mark a generation ``retiring`` (closing admission) in one
    compare-and-set transaction when it is superseded or failed, its
    pointer was replaced by a newer digest, kernel or format with no live
    lease of a process pinned to it, its ``applied_seq`` fell below the
    floor, or its incarnation is gone. Returns whether it was marked."""
    moment = _now(now)
    _begin(conn)
    try:
        generation = load_generation(conn, generation_id)
        if generation is None:
            conn.rollback()
            return False
        reason = _retire_reason(conn, generation, _iso(moment))
        if reason is None:
            conn.rollback()
            return False
        cursor = conn.execute(
            "UPDATE read_model_generations SET state = 'retiring',"
            " updated_at = ? WHERE generation = ? AND state = ?",
            (_iso(moment), generation_id, generation.state))
        _commit(conn)
    except BaseException:
        _rollback(conn)
        raise
    return cursor.rowcount == 1


def _generation_tables(conn) -> "list[tuple[str, tuple[str, ...]]]":
    """Every 054 table keyed by ``generation`` with its primary-key columns
    (the collection deletes by key; the generation row itself goes last)."""
    out = []
    for table in db.ACCOUNTING_READ_MODEL_TABLES:
        if table == "read_model_generations":
            continue
        info = conn.execute(
            "SELECT name, pk FROM pragma_table_info(?)", (table,)).fetchall()
        names = {row[0] for row in info}
        if "generation" not in names:
            continue
        pk = tuple(row[0] for row in sorted(
            (r for r in info if r[1]), key=lambda r: r[1]))
        out.append((table, pk or ("rowid",)))
    return out


def collect_step(conn, *, budget: TxBudget = TxBudget(),
                 applier: "ProjectionApplier | None" = None,
                 deadline: "float | None" = None,
                 now: "float | None" = None,
                 providers: "Sequence[str]" = TICK_PROVIDERS) -> int:
    """One bounded collection step (§5.6). Retires every eligible generation,
    then, for one retiring generation with no live lease (rechecked inside
    the transaction), deletes up to ``budget.max_rows`` of its rows; a
    generation with no rows left is deleted with its leases. Also drops
    fences every consumer passed and, through the applier's optional
    ``collect_versions``, superseded versions (opening that transaction only
    when its optional ``versions_collectable`` probe finds some). Stops
    between transactions once ``deadline`` (``time.monotonic()``) passes.
    Returns the rows deleted. Only generations of ``providers`` (the
    caller's work set, #1144 S1 §6.12) are retired or collected."""
    applier = applier or DEFAULT_APPLIER
    moment = _now(now)
    work = tuple(providers)
    in_work = "provider IN ({})".format(", ".join("?" for _ in work))

    def late() -> bool:
        return deadline is not None and time.monotonic() >= deadline

    for (generation_id,) in conn.execute(
            "SELECT generation FROM read_model_generations"
            " WHERE state IN ('superseded', 'failed', 'active',"
            f" 'bootstrap_pending', 'building') AND {in_work}",
            work).fetchall():
        if late():
            return 0
        generation = load_generation(conn, int(generation_id))
        if generation is not None and _retire_reason(
                conn, generation, _iso(moment)) is not None:
            retire_generation(conn, int(generation_id), now=moment)
    deleted = 0
    retiring = conn.execute(
        "SELECT generation FROM read_model_generations WHERE state = 'retiring'"
        f" AND {in_work} ORDER BY generation", work).fetchall()
    tables = _generation_tables(conn) if retiring else []
    for (generation_id,) in retiring:
        generation_id = int(generation_id)
        if late():
            return deleted
        _begin(conn)
        try:
            state = conn.execute(
                "SELECT state FROM read_model_generations WHERE generation = ?",
                (generation_id,)).fetchone()
            if state is None or state[0] != "retiring" or _live_leases(
                    conn, generation_id, _iso(moment)):
                conn.rollback()
                continue
            room = max(1, budget.max_rows)
            for table, pk in tables:
                if room <= 0:
                    break
                if table == "read_model_generation_leases":
                    continue
                columns = ", ".join(pk)
                cursor = conn.execute(
                    f"DELETE FROM {table} WHERE ({columns}) IN ("
                    f" SELECT {columns} FROM {table} WHERE generation = ?"
                    " LIMIT ?)", (generation_id, room))
                count = max(0, int(cursor.rowcount))
                room -= count
                deleted += count
            if room > 0:
                conn.execute(
                    "DELETE FROM read_model_generation_leases"
                    " WHERE generation = ?", (generation_id,))
                conn.execute(
                    "DELETE FROM read_model_generations WHERE generation = ?"
                    " AND state = 'retiring'", (generation_id,))
            _commit(conn)
        except BaseException:
            _rollback(conn)
            raise
        if deleted >= budget.max_rows:
            return deleted
    for generation in [load_generation(conn, int(row[0])) for row in
                       conn.execute(
                           "SELECT generation FROM read_model_generations"
                           f" WHERE state IN ('active', 'building') AND {in_work}",
                           work)]:
        if generation is None or late():
            continue
        passed = (generation.applied_seq if generation.state == "active"
                  else generation.target_seq)
        if conn.execute(
                "SELECT 1 FROM read_model_fences WHERE generation = ?"
                " AND fence_seq <= ? AND kind = 'scope' LIMIT 1",
                (generation.generation, passed)).fetchone() is None and (
                generation.state != "active" or conn.execute(
                    "SELECT 1 FROM read_model_fences WHERE generation = ?"
                    " LIMIT 1", (generation.generation,)).fetchone() is None):
            deleted += _collect_versions(conn, applier, generation, budget,
                                         late)
            continue
        _begin(conn)
        try:
            # A page fence matters until every page finished; once the
            # generation is active every fence at or below what it reflects
            # is dead. A scope fence of a queued scope is kept.
            kinds = ("page", "scope") if generation.state == "active" \
                else ("scope",)
            queued = {_scope_fence_key(ScopeRef(s[0], s[1]))
                      for s in generation.progress.get("scopes", [])}
            rows = conn.execute(
                "SELECT kind, fence_key, lo_id FROM read_model_fences"
                " WHERE generation = ? AND fence_seq <= ? LIMIT ?",
                (generation.generation, passed,
                 max(1, budget.max_rows))).fetchall()
            for kind, fence_key, lo_id in rows:
                if kind not in kinds or fence_key in queued:
                    continue
                conn.execute(
                    "DELETE FROM read_model_fences WHERE generation = ?"
                    " AND provider = ? AND kind = ? AND fence_key = ?"
                    " AND lo_id = ?",
                    (generation.generation, generation.provider, kind,
                     fence_key, lo_id))
                deleted += 1
            _commit(conn)
        except BaseException:
            _rollback(conn)
            raise
        deleted += _collect_versions(conn, applier, generation, budget, late)
    return deleted


def _collect_versions(conn, applier, generation: Generation,
                      budget: TxBudget, late: Callable[[], bool]) -> int:
    """One bounded transaction deleting an active generation's versions
    closed at or below its ``applied_seq`` (no reader at or above it can see
    them), opened only when there are some."""
    hook = getattr(applier, "collect_versions", None)
    if hook is None or generation.state != "active" or late():
        return 0
    probe = getattr(applier, "versions_collectable", None)
    if probe is not None and not probe(conn, generation.provider,
                                       generation.generation,
                                       generation.applied_seq):
        return 0
    _begin(conn)
    try:
        deleted = int(hook(conn, generation.provider, generation.generation,
                           generation.applied_seq,
                           limit=max(1, budget.max_rows)) or 0)
        _commit(conn)
    except BaseException:
        _rollback(conn)
        raise
    return deleted


# ── frozen publication (§5.6) ────────────────────────────────────────────────

class CompatKey(NamedTuple):
    """What a persisted freeze is valid for: a compatible restart during the
    same refill (store incarnation, provider, rebuild token) by a binary with
    the same projection format, kernel and pricing digest."""

    store_incarnation: str
    provider: str
    rebuild_token: str
    format: int
    kernel: int
    pricing_digest: str


@dataclass(frozen=True)
class FrozenSourceResult:
    """A provider's last coherent server-side source result, title-free, as
    an opaque encoded payload (its type belongs to the query layer)."""

    compat: CompatKey
    payload: bytes
    observed_at: str


def persist_frozen(conn, provider: str, result: FrozenSourceResult, *,
                   now: "float | None" = None) -> None:
    """Persist the freeze once (the first tick that observes the transition
    wins; a second persist of the same key changes nothing) and drop the
    provider's freezes for any other key."""
    compat = result.compat
    if compat.provider != provider:
        raise ValueError("frozen result belongs to another provider")
    _begin(conn)
    try:
        conn.execute(
            "DELETE FROM read_model_frozen_publication WHERE provider = ?"
            " AND NOT (store_incarnation = ? AND rebuild_token = ?"
            " AND projection_format = ? AND kernel_version = ?"
            " AND pricing_digest = ?)",
            (provider, compat.store_incarnation, compat.rebuild_token,
             compat.format, compat.kernel, compat.pricing_digest))
        conn.execute(
            "INSERT INTO read_model_frozen_publication (store_incarnation,"
            " provider, rebuild_token, projection_format, kernel_version,"
            " pricing_digest, payload, observed_at, persisted_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT DO NOTHING",
            (compat.store_incarnation, provider, compat.rebuild_token,
             compat.format, compat.kernel, compat.pricing_digest,
             sqlite3.Binary(bytes(result.payload)), result.observed_at,
             _iso(_now(now))))
        _commit(conn)
    except BaseException:
        _rollback(conn)
        raise


def load_frozen(conn, provider: str,
                compat: CompatKey) -> "FrozenSourceResult | None":
    """The persisted freeze for exactly ``compat``, or None."""
    if compat.provider != provider:
        return None
    row = conn.execute(
        "SELECT payload, observed_at FROM read_model_frozen_publication"
        " WHERE store_incarnation = ? AND provider = ? AND rebuild_token = ?"
        " AND projection_format = ? AND kernel_version = ?"
        " AND pricing_digest = ?",
        (compat.store_incarnation, provider, compat.rebuild_token,
         compat.format, compat.kernel, compat.pricing_digest)).fetchone()
    if row is None:
        return None
    return FrozenSourceResult(compat, bytes(row[0]), row[1])


def drop_frozen(conn, provider: str, *,
                keep: "CompatKey | None" = None) -> int:
    """Drop the provider's persisted freezes (§5.6) except the one for
    ``keep``: every one once the provider is ready again, or those an
    incompatible binary or an earlier refill left. A read finds nothing to
    drop on almost every tick, so the write transaction opens only when one
    exists. Returns how many rows went."""
    params: "tuple" = (provider,)
    keep_sql = ""
    if keep is not None:
        keep_sql = (" AND NOT (store_incarnation = ? AND rebuild_token = ?"
                    " AND projection_format = ? AND kernel_version = ?"
                    " AND pricing_digest = ?)")
        params = (provider, keep.store_incarnation, keep.rebuild_token,
                  keep.format, keep.kernel, keep.pricing_digest)
    found = conn.execute(
        "SELECT 1 FROM read_model_frozen_publication WHERE provider = ?"
        + keep_sql + " LIMIT 1", params).fetchone()
    if found is None:
        return 0
    _begin(conn)
    try:
        deleted = conn.execute(
            "DELETE FROM read_model_frozen_publication WHERE provider = ?"
            + keep_sql, params).rowcount
        _commit(conn)
    except BaseException:
        _rollback(conn)
        raise
    return int(deleted or 0)


def current_compat(conn, provider: str) -> "CompatKey | None":
    """The key a freeze persisted now would carry (the provider's current
    rebuild token), or None on a disarmed store."""
    readiness = db.accounting_provider_readiness(conn, provider)
    incarnation = store_incarnation(conn)
    if readiness is None or incarnation is None or readiness[1] is None:
        return None
    return CompatKey(incarnation, provider, readiness[1], PROJECTION_FORMAT,
                     KERNEL_VERSION, pricing_digest(provider))
