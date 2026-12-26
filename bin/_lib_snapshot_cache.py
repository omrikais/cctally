"""Snapshot-rebuild cache infrastructure for the dashboard/TUI (#268).

Pure, unit-testable cache primitives for the per-tick `DataSnapshot`
rebuild. The dashboard's background sync thread rebuilds the whole
snapshot every `--sync-interval`; on a large instance a from-scratch
rebuild re-aggregates the entire history each tick and pegs a CPU core.
This module holds the cheap change-signals + immutable-aggregate caches
that let the rebuild recompute only the current/dirty slice and serve
immutable past periods from memory.

Design spec: docs/superpowers/specs/2026-07-04-dashboard-rebuild-perf-design.md

What lives here (M0):
- `SnapshotSignature` + `compute_signature` — a composite data-version
  signature over EVERY table the cached surfaces read (spec §3). Cheap
  `MAX(id)` b-tree descents + a `(count, max-rowid)` change-signal over
  the reset-event tables, plus a monotonic generation counter. When the
  signature is unchanged the rebuild can take the idle path.
- `new_min_timestamp` — the per-builder timestamp watermark (spec §3,
  Codex F1): the earliest EVENT time among genuinely-new rows, so a
  late/backfilled entry (new `id`, OLD `timestamp_utc`) forces recompute
  of the affected PAST bucket, not just the current one.
- `bump_generation` / `current_generation` — a monotonic counter bumped
  by any path that deletes/rewrites history in place (orphan prune,
  `cache-sync --rebuild`); part of the signature so a deletion that
  leaves `MAX(id)` unchanged still invalidates (spec §7, Codex F4).
- `BucketCache` — immutable per-past-bucket `BucketUsage` cache for the
  Group A calendar builders (daily / monthly / weekly), spec §5.1.
- `SessionCache` — immutable per-session aggregate cache over the FULL
  window for the Group B sessions builder, spec §5.2 / Codex F5.

Design invariants (spec §7):
- Every cached value is treated as IMMUTABLE — callers store finished
  aggregates and never mutate them in place (SSE client threads read the
  published snapshot concurrently).
- These functions take explicit `sqlite3.Connection` objects and plain
  values; no dashboard/TUI imports, no DB opening of their own.

`session_entries` / `codex_session_entries` live in `cache.db`;
`weekly_usage_snapshots` / `weekly_cost_snapshots` / `week_reset_events`
/ `weekly_credit_floors` live in `stats.db` (bin/_cctally_db.py,
bin/_cctally_core.py). `compute_signature` takes both conns for that
reason.
"""
from __future__ import annotations

import collections
import contextlib
import datetime as dt
import hashlib
import itertools
import os
import sqlite3
import sys
import threading
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Callable, Literal, NamedTuple

from _cctally_core import parse_iso_datetime

# #271: the current-bucket accumulator (below) reuses the aggregators' single
# per-entry fold primitive so the incremental append is byte-identical to the
# full pass (spec §6/§7). This is the ONE deliberate runtime coupling to
# _lib_aggregators — the cache primitives above stay decoupled (BucketUsage is
# still a TYPE_CHECKING-only hint). _lib_aggregators imports only _cctally_core,
# so there is no import cycle.
from _lib_aggregators import _fold_entry, _finalize_bucket, _new_bucket_acc
from _lib_retained_size import (
    RETAINED_SIZE_WORK_LOCK,
    RETAINED_SIZE_WORKER_DUTY,
    RetainedSizeCancelled,
    retained_size_bytes,
)

if TYPE_CHECKING:  # type hints only — no runtime coupling to the aggregators
    from _lib_aggregators import BucketUsage, ClaudeSessionUsage


# === Task 0.1 — composite data-version signature ===========================


class SnapshotSignature(NamedTuple):
    """Cheap composite change-signal over every source table (spec §3).

    Equality is value-equality (NamedTuple), so an unchanged signature
    across two ticks means no cached surface's inputs moved → idle path.
    """

    max_entry_id: int
    max_wus_id: int
    max_wcs_id: int
    reset_sig: tuple[int, int]
    max_codex_id: int
    generation: int
    # #270 §7a: the O(1) `cache_meta` mutation counter. An id-stable in-place
    # finalization UPSERT advances this leg while `max_entry_id` stays flat, so
    # the dashboard leaves the idle path and recomputes the affected bucket.
    entry_mutation_seq: int = 0
    # #294 S4: Codex metadata, root, quota, and destructive mutations can
    # leave `MAX(codex_session_entries.id)` flat. The cache-local physical
    # sequence supplies that missing identity leg; the stats digest arrives
    # from the independently-committed quota/budget projection database.
    codex_physical_mutation_seq: int = 0
    # #582: path-ledger accounting changes must leave the snapshot idle path,
    # even when MAX(id) and the broader physical counter stay flat. This leg
    # is internal dispatch identity only; published data-version bytes retain
    # their existing contract.
    codex_accounting_mutation_seq: int = 0
    codex_stats_digest: str = ""
    # #341 finding 9: a digest of the account registry + the providers' on-disk
    # identity-file/active-account state. Empty for every <=1-account install (no
    # account ever observed), so it is byte-neutral there; otherwise it flips on
    # an account SWITCH with zero new ingested rows, so the idle short-circuit is
    # left and the `active` marker rebuilds on the next tick.
    accounts_digest: str = ""
    # public #5: the hook's budgeted-ingest backlog record, which feeds the
    # Codex envelope's `ingest_backlog` field. A tick whose budgeted walk
    # consumed only deduped or non-`token_count` bytes moves NO other cache leg,
    # so without this the backlog changes with nothing to publish it and the
    # hero's "totals will rise" note goes stale or missing until some unrelated
    # Codex mutation happens along. Empty when nothing is owed (the writer
    # DELETEs the key at zero), so a fully-ingested store is byte-neutral.
    codex_ingest_backlog_sig: str = ""
    # #556 S3 §2.9: the Claude twin of `codex_stats_digest`. The stats legs
    # above are `MAX(id)` over the two weekly snapshot tables plus the
    # reset-event change signal, and a Claude milestone INSERT or an
    # `alerted_at` arming UPDATE touches none of them — measured: inserting a
    # `budget_milestones` row with `vendor='claude'` left every other leg
    # byte-identical. Without this leg a fired Claude alert could leave the
    # idle path short-circuiting on a retained prior bundle. Unlike the two
    # legs above, this one is a digest and is never empty: a store with no
    # armed Claude alert carries a constant hash, not the empty string.
    claude_stats_digest: str = ""
    # #836 spec 5.7 item 1: the Claude weekly rejection state
    # (`_lib_dashboard_sources.claude_weekly_retired_digest`) — a credit
    # retry's in-place retirement, a restoration, or the deletion of a
    # referenced snapshot moves no leg above. Empty on a store with no retired
    # snapshot and no unavailable five-hour join, so it is byte-neutral there.
    claude_weekly_retired_digest: str = ""
    # #1050 spec 4.5 item 1: the published leg of stats.db's Claude content
    # revision (`_lib_stats_content_revision.revision_leg`). An in-place
    # rewrite of a Claude-published row (a Model-A convergence, a reviewed
    # rederive, the open-block projection) moves none of the append-shaped
    # legs above; the trigger-maintained revision moves on every one. `""` on a
    # never-mutated, never-repaired, never-published store (byte-neutral), and
    # a fresh `"?"` nonce per read on an untrusted one, so it never idles.
    claude_content_revision: str = ""
    # #862 §5.10: the durable per-provider source-deletion counts
    # (`accounting_feed_state.retraction_seq`, `(claude, codex)`), which the
    # delete and probe triggers move in the writer's own transaction. A
    # non-maximum delete by any process moves no leg above, so without this
    # the dispatch would idle on a snapshot taken before the deletion.
    # `(0, 0)` on a store with the feed never armed.
    retraction_seq: tuple[int, int] = (0, 0)


def _max_id(conn: sqlite3.Connection, table: str) -> int:
    """`MAX(id)` on an autoincrement table, 0 on empty or missing table.

    A single rowid b-tree descent (O(1)-ish). Returns 0 on a fresh /
    partially-migrated DB where the table does not yet exist, so the
    signature never raises.
    """
    try:
        row = conn.execute(f"SELECT COALESCE(MAX(id), 0) FROM {table}").fetchone()
        return int(row[0])
    except sqlite3.Error:
        return 0


def _entry_mutation_seq(conn: sqlite3.Connection) -> int:
    """Current ``session_entries`` mutation counter from ``cache_meta`` (§7a).

    Reads the O(1) KV counter (key ``session_entries_mutation_seq``) that
    ``sync_cache`` bumps on every insert AND every WHERE-passing in-place UPSERT
    (#270). This is the new ``entry_mutation_seq`` signature leg: an id-stable
    finalization advances it even though ``MAX(session_entries.id)`` is flat, so
    the dashboard leaves the idle path and recomputes the affected bucket.

    An O(1) KV read — NOT a ``MAX(mutation_seq)`` full scan (that is exactly the
    per-tick cost #268 removed). Degrades to 0 on a fresh / partially-migrated DB
    where the ``cache_meta`` table or the key is absent (like ``_max_id`` /
    ``_reset_sig``), so the signature never raises.
    """
    try:
        row = conn.execute(
            "SELECT value FROM cache_meta "
            "WHERE key='session_entries_mutation_seq'"
        ).fetchone()
    except sqlite3.Error:
        return 0
    if row is None or row[0] is None:
        return 0
    return int(row[0])


def _codex_physical_mutation_seq(conn: sqlite3.Connection) -> int:
    """Read the O(1) Codex physical mutation sequence, degrading to zero."""
    try:
        row = conn.execute(
            "SELECT value FROM cache_meta "
            "WHERE key='codex_physical_mutation_seq'"
        ).fetchone()
    except sqlite3.Error:
        return 0
    if row is None or row[0] is None:
        return 0
    try:
        return int(row[0])
    except (TypeError, ValueError):
        return 0


def _codex_ingest_backlog_sig(conn: sqlite3.Connection) -> str:
    """Digest of the ``codex_ingest_backlog`` record, ``""`` when absent (#5).

    The same O(1) ``cache_meta`` KV read as the mutation counters above — one
    primary-key lookup on a table with a handful of rows, so this stays off the
    per-tick cost that #268 removed.

    A DIGEST rather than the parsed counts: the whole record is what the
    envelope publishes (``files``, ``bytes`` and the one-hour ``since`` clock),
    and hashing the stored bytes covers every field including any added later,
    without teaching the signature the record's shape. The writer DELETEs the
    key once the backlog drains, so ``""`` is both "never had one" and
    "finished" — which is what keeps the version string byte-identical to the
    pre-#5 one for the overwhelming majority of installs.
    """
    try:
        row = conn.execute(
            "SELECT value FROM cache_meta WHERE key='codex_ingest_backlog'"
        ).fetchone()
    except sqlite3.Error:
        return ""
    if row is None or not row[0]:
        return ""
    return hashlib.sha256(str(row[0]).encode("utf-8")).hexdigest()[:16]


def accounting_retractions(conn: sqlite3.Connection) -> tuple[int, int]:
    """``(claude, codex)`` ``accounting_feed_state.retraction_seq`` (#862
    §5.10): one primary-key read per provider; ``(0, 0)`` on a store without
    the feed (pre-054, or a reader that cannot see the table)."""
    try:
        rows = dict(conn.execute(
            "SELECT provider, retraction_seq FROM accounting_feed_state"
        ).fetchall())
    except sqlite3.Error:
        return (0, 0)
    try:
        return (int(rows.get("claude") or 0), int(rows.get("codex") or 0))
    except (TypeError, ValueError):
        return (0, 0)


def _reset_sig(conn: sqlite3.Connection) -> tuple[int, int]:
    """Change-signal over the two reset-event tables combined (spec §3).

    A credit / reset re-shapes a PAST weekly bucket with NO new
    `session_entries` row, so the composite signature must cover it.
    Uses `(COUNT(*), MAX(rowid))` over `week_reset_events` +
    `weekly_credit_floors`: the count catches inserts, the max-rowid
    catches the (rare) case where a delete+insert keeps the count level.
    `rowid` aliases the tables' `INTEGER PRIMARY KEY id`. Returns (0, 0)
    on a fresh DB where the tables are absent.
    """
    try:
        row = conn.execute(
            "SELECT (SELECT COUNT(*) FROM week_reset_events)"
            "     + (SELECT COUNT(*) FROM weekly_credit_floors),"
            "       (SELECT COALESCE(MAX(rowid), 0) FROM week_reset_events)"
            "     + (SELECT COALESCE(MAX(rowid), 0) FROM weekly_credit_floors)"
        ).fetchone()
        return (int(row[0]), int(row[1]))
    except sqlite3.Error:
        return (0, 0)


def compute_signature(
    cache_conn: sqlite3.Connection,
    stats_conn: sqlite3.Connection,
    *,
    generation: int,
    codex_stats_digest: str = "",
    accounts_digest: str = "",
    claude_stats_digest: str = "",
    claude_weekly_retired_digest: str = "",
    claude_content_revision: str = "",
) -> SnapshotSignature:
    """Composite data-version signature across cache.db + stats.db (spec §3).

    ``cache_conn`` reads ``session_entries`` / ``codex_session_entries``
    (cache.db); ``stats_conn`` reads ``weekly_usage_snapshots`` /
    ``weekly_cost_snapshots`` / the reset-event tables (stats.db).
    ``generation`` is the current cache-generation counter, folded in so
    an in-place history deletion (which need not lower any ``MAX(id)``)
    still advances the signature.
    """
    return SnapshotSignature(
        max_entry_id=_max_id(cache_conn, "session_entries"),
        max_wus_id=_max_id(stats_conn, "weekly_usage_snapshots"),
        max_wcs_id=_max_id(stats_conn, "weekly_cost_snapshots"),
        reset_sig=_reset_sig(stats_conn),
        max_codex_id=_max_id(cache_conn, "codex_session_entries"),
        generation=int(generation),
        entry_mutation_seq=_entry_mutation_seq(cache_conn),
        codex_physical_mutation_seq=_codex_physical_mutation_seq(cache_conn),
        codex_accounting_mutation_seq=(
            _codex_accounting_mutation_seq(cache_conn) or 0
        ),
        codex_stats_digest=str(codex_stats_digest),
        accounts_digest=str(accounts_digest),
        codex_ingest_backlog_sig=_codex_ingest_backlog_sig(cache_conn),
        claude_stats_digest=str(claude_stats_digest),
        claude_weekly_retired_digest=str(claude_weekly_retired_digest),
        claude_content_revision=str(claude_content_revision),
        retraction_seq=accounting_retractions(cache_conn),
    )


# === #857 — the Codex quota-dependency identity =============================


#: Bumped whenever the leg set below changes, so an identity captured by an
#: older build can never compare equal to one read by a newer rule.
CODEX_QUOTA_DEPENDENCY_VERSION = "codex-quota-dependency-v1"

#: `_cctally_quota._DASHBOARD_PROJECTION_CERTIFICATE_KEY`, spelled here because
#: this kernel may not import the quota glue; a test pins the two together.
_CODEX_PROJECTION_CERTIFICATE_KEY = "codex_quota_projection_certificate"

@contextlib.contextmanager
def one_read_snapshot(conn: sqlite3.Connection):
    """Run the enclosed reads on ONE database snapshot.

    Joins a transaction the caller already holds — the dashboard's pinned
    source build, or the dispatch read that wraps its signature and its Codex
    quota-dependency identity in one — rather than nesting one; otherwise opens
    a deferred read transaction and rolls it back, leaving the connection as it
    was found. Without it each statement reads its own snapshot, so a commit
    landing between two legs yields an identity no database state ever had. A
    deferred ``BEGIN`` takes no lock and pins no snapshot until the first read,
    so work done inside the block before that read holds nothing. A failing
    ``BEGIN`` raises ``sqlite3.Error`` to the caller, whose own handler decides.
    """
    if conn.in_transaction:
        yield
        return
    conn.execute("BEGIN")
    try:
        yield
    finally:
        try:
            conn.rollback()
        except sqlite3.Error:
            pass


def codex_cache_file_identity(path: object) -> tuple[int, int] | None:
    """``(st_dev, st_ino)`` of the file ``path`` names NOW (#857).

    ``None`` when it cannot be stat'ed. A path is only a name: this describes
    whichever file holds it at the instant of the call, which is why
    `codex_quota_dependency_identity` brackets its reads with it rather than
    trusting one stat.
    """
    try:
        file_stat = os.stat(path)  # type: ignore[arg-type]
    except (OSError, TypeError, ValueError):
        return None
    return (int(file_stat.st_dev), int(file_stat.st_ino))


def codex_quota_observation_legs(
    conn: sqlite3.Connection,
) -> tuple[int, str] | None:
    """The cache.db half of the quota-observation identity (#583 S5, #857).

    ``(quota_window_change_log high-water, codex_window_attribution_revision)``,
    read on one snapshot. Its callers are the doctor's quota-probe signal, the
    dashboard's cross-build quota memo (`_codex_quota_reuse_identity`) and the
    quota-dependency identity below; each leg's query is stated once, the
    revision's in `_read_codex_window_attribution_revision`, which the
    accounting population signature reads too.

    The high-water mark is read from ``sqlite_sequence``, not ``MAX(seq)``: the
    projector PRUNES consumed ledger entries, and ``AUTOINCREMENT`` keeps its
    high-water across that ``DELETE``, so a prune never reads as a regression.
    Every insert, delete and semantic update of ``quota_window_snapshots`` is
    recorded by the ledger triggers, including a write that forgot to advance
    ``codex_physical_mutation_seq``. The attribution revision covers the overlay
    the journal applies with no ``quota_window_snapshots`` write at all.

    ``None`` means "cannot establish identity" and every caller must treat it
    as a cold read: an absent or unreadable ledger is not an idle ledger.
    """
    try:
        with one_read_snapshot(conn):
            table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' "
                "AND name='quota_window_change_log'"
            ).fetchone()
            if table is None:
                return None
            seq_row = conn.execute(
                "SELECT seq FROM sqlite_sequence "
                "WHERE name='quota_window_change_log'"
            ).fetchone()
            revision = _read_codex_window_attribution_revision(conn)
    except sqlite3.Error:
        return None
    try:
        high_water = 0 if seq_row is None else int(seq_row[0])
    except (TypeError, ValueError):
        return None
    return (high_water, "" if revision is None else revision)


def _codex_projection_certificate_digest(conn: sqlite3.Connection) -> str:
    """SHA-256 of the certificate's stored bytes, ``""`` when absent.

    Raises ``sqlite3.Error``; the identity's handler decides what that means.
    """
    row = conn.execute(
        "SELECT value FROM cache_meta WHERE key=?",
        (_CODEX_PROJECTION_CERTIFICATE_KEY,),
    ).fetchone()
    if row is None or row[0] is None:
        return ""
    return hashlib.sha256(str(row[0]).encode("utf-8")).hexdigest()


#: #888 S2 §5.5: the bounded reasons `codex_quota_dependency_identity` hands
#: its ``diagnostic`` sink, one per ``None`` return.
CODEX_QUOTA_DEPENDENCY_UNREADABLE_REASONS = (
    "unobserved_file",
    "no_database_path",
    "sqlite_error",
    "ledger_unreadable",
    "file_changed",
)


def codex_quota_dependency_identity(
    conn: sqlite3.Connection,
    *,
    opened_file: "tuple[int, int] | None",
    diagnostic: "Callable[[str], None] | None" = None,
) -> tuple | None:
    """What a Codex quota verdict depends on beyond the signature legs (#857).

    The dispatch signature carries ``codex_physical_mutation_seq`` and the
    accounting ledger, but not three inputs that can change a Codex cycle or
    projection verdict on their own: the dedicated quota change ledger (a
    writer that forgot the physical counter, or manual repair), the window
    attribution revision (which also invalidates the projection certificate
    with no row write), and the projection certificate itself (a
    certificate-only recovery or loss). Nor does it see the database file being
    replaced by a restored copy whose counters match.

    Legs: the version tag, ``st_dev`` / ``st_ino`` of the file this connection
    reads, the two observation legs above, and a digest of the certificate's
    stored bytes (empty when absent). The digest covers only the certificate's
    CONTENTS. Whether those contents are valid is decided with inputs this
    identity does not carry: ``codex_physical_mutation_seq``, which the
    certificate must match, is a dispatch-signature leg and part of the Codex
    ``data_version``; and the stats.db ``quota_projection_state`` it is checked
    against is covered by ``codex_stats_digest``, also in both. The contents
    are the one part neither of those sees, so they are this identity's leg,
    and the key and the version together cover the rest.

    File identity is ``(st_dev, st_ino)`` rather than the path string: the
    dashboard compares an identity read on its pinned read-write connection with
    one read at dispatch on another connection, and the path SQLite reports is
    a spelling of the same file that two openers need not share.

    **What is bound.** ``opened_file`` is REQUIRED: the
    ``codex_cache_file_identity`` of the configured database path, observed by
    the caller BEFORE it opened ``conn``. After this function's last read, the
    path ``PRAGMA database_list`` reports for ``conn`` — resolved once, here —
    is stat'ed once more, and the identity exists only when that stat names the
    same file. SQLite opens the main database file when the connection is
    created and reads through that one descriptor for its lifetime; a stat of
    a path, by contrast, describes whatever file holds the name at that
    instant. So agreement between a stat taken before the open and a stat of
    the connection's own path taken after every read proves the connection
    read the file both name. The binding has two blind spots, either mistaken
    for no replacement only when every other leg of the identity matches as
    well: a file moved away and then back to that same inode inside the
    bracket; and, on a filesystem that reuses inode numbers (APFS does not), a
    replacement that received the number of the file it replaced once that
    file was freed, whose identity then names the same ``(st_dev, st_ino)`` as
    a stamp taken on its predecessor. Disagreement is ``None``: the file was
    replaced between the open and the last read (a stat then names the NEW
    inode beside the OLD rows), or the connection was opened on a different
    file than the configured path names.

    **There is no fallback.** ``opened_file=None`` — the pre-open stat failed,
    whether because the name was absent (a fresh install, or a restore caught
    mid-rename) or for any other reason — yields ``None``: nothing observed
    before the open, so nothing establishes which file the connection opened,
    and a bracket that began after the open could stat a replacement twice
    around reads from the replaced file. A caller that needs an identity where
    the file did not exist yet must observe the file its first open created
    and open AGAIN (the dashboard's dispatch read does exactly that). A
    replacement AFTER the bracket needs nothing more: the connection keeps
    reading the file the identity names, and the next read, on a new
    connection, names the new file.

    Every leg is read on ONE snapshot (`one_read_snapshot`), so a commit
    landing between two legs cannot produce an identity no state ever had.
    Every read is O(1) — ``PRAGMA database_list`` once, one ``stat``, a catalog
    lookup and three primary-key reads — because the dashboard pays it on
    every idle tick. It is STABLE while nothing changes: none of the legs moves
    on a read, a WAL checkpoint, or a ledger prune. ``None`` means "cannot
    establish identity", which every caller must treat as "rebuild".

    **Diagnostic (#888 S2 §5.5).** ``diagnostic``, when given, receives one
    bounded reason from `CODEX_QUOTA_DEPENDENCY_UNREADABLE_REASONS` before each
    ``None`` return, and nothing on success: ``unobserved_file`` (no pre-open
    observation), ``no_database_path`` (the connection names no main file),
    ``sqlite_error`` (a leg's read raised), ``ledger_unreadable`` (the quota
    change ledger or its high-water could not be read) and ``file_changed``
    (the file after the reads is not the one observed before the open, or
    cannot be stat'ed). The reason names a category only, never a path or an
    exception's text. The tuple-or-``None`` result is unchanged.

    **The documented bound (#888 S2 §5.7).** The identity reads no file
    timestamps. It binds the opened file by ``(st_dev, st_ino)`` before the
    open and after the read, plus three mutation-count legs (the ledger
    high-water, the attribution revision and the certificate digest) that
    count mutations and do not hash the quota rows. Only a local filesystem is
    supported: ``cache.db`` runs in WAL mode, which SQLite does not support
    over NFS or SMB. Two collision blind spots remain, each mistaken for no
    change only when every mutation-count leg matches too: (a) an A → B → A
    pathname replacement inside one observation bracket, which needs no inode
    reuse; (b) a replacement between brackets by a different store that
    reuses the same device and inode numbers. Two stores with equal counts can
    hold different quota rows, so a colliding identity can keep serving the
    earlier evidence until another distinguishing input forces a rebuild (a
    ledger advance, an attribution change, a certificate change or a decision
    deadline); no finite bound is established. Persistent unreadability is
    fail-closed: the identity is refused on every read, and the dashboard now
    reports it through ``diagnostic``. A device or inode that changes between
    individually successful brackets costs one rebuild per change and is never
    ``None``; a stable device renumber costs one rebuild.
    """
    def unreadable(reason: str) -> None:
        if diagnostic is not None:
            diagnostic(reason)

    if opened_file is None:
        unreadable("unobserved_file")
        return None
    path = codex_main_database_path(conn)
    if not path:
        unreadable("no_database_path")
        return None
    try:
        with one_read_snapshot(conn):
            legs = codex_quota_observation_legs(conn)
            certificate = _codex_projection_certificate_digest(conn)
    except sqlite3.Error:
        unreadable("sqlite_error")
        return None
    if legs is None:
        unreadable("ledger_unreadable")
        return None
    after = codex_cache_file_identity(path)
    if after is None or after != tuple(opened_file):
        unreadable("file_changed")
        return None
    return (CODEX_QUOTA_DEPENDENCY_VERSION, *after, *legs, certificate)


# === Task 0.2 — new-entry timestamp watermark ==============================


def new_min_timestamp(
    cache_conn: sqlite3.Connection,
    last_seen_max_id: int,
) -> "dt.datetime | None":
    """Earliest EVENT time among genuinely-new session_entries rows.

    Returns ``MIN(timestamp_utc)`` over rows with ``id > last_seen_max_id``
    as an aware UTC datetime, or ``None`` when there are no such rows.

    This is the per-builder dirty-bucket watermark (spec §3, Codex F1).
    ``session_entries.id`` is INGEST order, not event time — a resumed or
    late-ingested file produces a NEW ``id`` carrying an OLD
    ``timestamp_utc``. So when the signature advances, the affected time
    window starts at the earliest event time among the new rows, which may
    reach back into a PAST calendar bucket; each builder recomputes every
    one of its buckets whose window ends after this watermark and serves
    strictly-older buckets from cache.

    Returns ``None`` on a missing table (fresh DB) so callers can treat it
    as "no new rows".
    """
    try:
        row = cache_conn.execute(
            "SELECT MIN(timestamp_utc) FROM session_entries WHERE id > ?",
            (last_seen_max_id,),
        ).fetchone()
    except sqlite3.Error:
        return None
    if row is None or row[0] is None:
        return None
    # Parse via the repo's canonical ISO helper (handles both `...Z` and
    # `...+00:00` stored forms), then normalize to a UTC-tzinfo instant so
    # downstream comparisons against UTC bucket boundaries are exact.
    parsed = parse_iso_datetime(row[0], "session_entries.timestamp_utc")
    return parsed.astimezone(dt.timezone.utc)


def changed_min_timestamp(
    cache_conn: sqlite3.Connection,
    last_seen_seq: int,
) -> "dt.datetime | None":
    """Earliest event time among rows CHANGED since ``last_seen_seq`` (§7b).

    Returns ``MIN(mutation_min_ts) WHERE mutation_seq > last_seen_seq`` as an
    aware UTC datetime, or ``None`` when there are no such rows. Generalizes
    ``new_min_timestamp`` from the ``id`` watermark to the #270 ``mutation_seq``
    watermark; the same parse / normalize-to-UTC path and the same
    ``None``-on-missing-table degrade.

    Load-bearing byte-identity invariant: on a PURE-INSERT interval every changed
    row is a fresh insert carrying a new ``id`` (> last_seen_id), a new
    ``mutation_seq`` (> last_seen_seq), and ``mutation_min_ts == timestamp_utc``,
    and no existing row was re-stamped — so ``{mutation_seq > last_seen_seq}`` ==
    ``{id > last_seen_id}`` and ``MIN(mutation_min_ts)`` == ``MIN(timestamp_utc)``,
    i.e. this equals ``new_min_timestamp(last_seen_id)`` (late-ingest reach-back
    included). When an in-place update landed, the seq set additionally contains
    the updated row, whose ``mutation_min_ts = min(all event times it has held)``
    pulls the watermark back to the EARLIEST bucket it has touched, so both the
    old bucket (stripped from) and the new bucket (added to) are recomputed;
    over-marking the between-buckets is byte-safe. ``MIN()`` ignores the NULL
    ``mutation_min_ts`` of any legacy seq-0 row (which this ``> last_seen_seq``
    predicate never selects anyway).

    Backed by ``idx_entries_mutation_seq(mutation_seq, mutation_min_ts)`` — an
    index-only range-min over the handful of rows changed since the last tick, so
    #268's per-tick full-scan is not reintroduced.
    """
    try:
        row = cache_conn.execute(
            "SELECT MIN(mutation_min_ts) FROM session_entries "
            "WHERE mutation_seq > ?",
            (last_seen_seq,),
        ).fetchone()
    except sqlite3.Error:
        return None
    if row is None or row[0] is None:
        return None
    # Parse via the repo's canonical ISO helper (both ``...Z`` and ``...+00:00``
    # stored forms), then normalize to a UTC-tzinfo instant so downstream
    # comparisons against UTC bucket boundaries are exact.
    parsed = parse_iso_datetime(row[0], "session_entries.mutation_min_ts")
    return parsed.astimezone(dt.timezone.utc)


# === Task 0.3 — cache-generation counter ===================================
#
# A monotonic counter bumped by any path that deletes/rewrites history in
# place (orphan prune, `cache-sync --rebuild`). Folded into the composite
# signature (§3) so a deletion that leaves MAX(id) unchanged still
# invalidates the caches (spec §7, Codex F4). Guarded by a lock: the
# counter is bumped from the sync thread and read during signature compute
# on the same thread, but the lock makes any future off-thread bump safe.

_GENERATION_LOCK = threading.Lock()
_GENERATION = 0


def bump_generation() -> int:
    """Monotonically advance the cache-generation counter; return the new value."""
    global _GENERATION
    with _GENERATION_LOCK:
        _GENERATION += 1
        return _GENERATION


def current_generation() -> int:
    """Return the current cache-generation counter."""
    with _GENERATION_LOCK:
        return _GENERATION


# === Owner-thread tripwire (#279 S5 F6.3, spec §8) =========================
# The snapshot caches are single-writer-AT-A-TIME, under ``sync_lock`` — NOT
# "the periodic sync thread only": /api/sync and /api/settings legitimately
# rebuild on REQUEST threads while holding the lock (gate P1-1). So ownership
# means "the thread currently holding sync_lock for this rebuild", marked
# overwrite-on-call at the entry of the locked rebuild body
# (bin/_cctally_tui.py::_make_run_sync_now_locked._locked). Unarmed (never
# marked) => _assert_owner is a NO-OP, so every existing test and the TUI
# (which never arm) are untouched; a raise (not a log) on an armed foreign-
# thread mutation is deliberate — silent cache corruption is the failure mode
# being priced out.
_OWNER_THREAD_IDENT: int | None = None


def mark_owner_thread() -> None:
    """Record the calling thread as the cache owner (overwrite-on-call).

    Called at the entry of the locked rebuild body
    (``_make_run_sync_now_locked._locked``) — ownership means "the thread
    currently holding ``sync_lock``", NOT "the periodic sync thread":
    /api/sync and /api/settings legitimately rebuild on request threads
    (#279 S5 gate P1-1). Unarmed (never marked) => _assert_owner is a
    no-op, so tests and the TUI need no changes.
    """
    global _OWNER_THREAD_IDENT
    _OWNER_THREAD_IDENT = threading.get_ident()


def reset_owner_thread() -> None:
    global _OWNER_THREAD_IDENT
    _OWNER_THREAD_IDENT = None


def _restore_owner_thread(owner_ident: int | None) -> None:
    """Restore the owner that was active before a lock-scoped helper."""
    global _OWNER_THREAD_IDENT
    _OWNER_THREAD_IDENT = owner_ident


def _assert_owner() -> None:
    if _OWNER_THREAD_IDENT is not None and threading.get_ident() != _OWNER_THREAD_IDENT:
        raise RuntimeError(
            "snapshot-cache mutation from non-owner thread; rebuilds must "
            "run under sync_lock (see mark_owner_thread)"
        )


# #684: the retained-memory verifier keys work to actual cache mutation, not
# publisher ticks or wall-clock-derived data-version strings.  The first write
# after a claimed generation advances the counter; subsequent writes coalesce
# until the publisher submits one shallow container snapshot.  A later write
# advances it again and cooperatively cancels the now-superseded walk.
_SNAPSHOT_ACCELERATOR_DIRTY = True
_SNAPSHOT_ACCELERATOR_DIRTY_LOCK = threading.Lock()
_SNAPSHOT_ACCELERATOR_GENERATION = 0


def _mark_snapshot_accelerators_dirty() -> None:
    global _SNAPSHOT_ACCELERATOR_DIRTY
    global _SNAPSHOT_ACCELERATOR_GENERATION
    if _SNAPSHOT_ACCELERATOR_DIRTY:
        return
    with _SNAPSHOT_ACCELERATOR_DIRTY_LOCK:
        if not _SNAPSHOT_ACCELERATOR_DIRTY:
            _SNAPSHOT_ACCELERATOR_DIRTY = True
            _SNAPSHOT_ACCELERATOR_GENERATION += 1


def _take_snapshot_accelerator_dirty() -> int | None:
    """Claim the coalesced mutation generation for one background walk."""
    global _SNAPSHOT_ACCELERATOR_DIRTY
    with _SNAPSHOT_ACCELERATOR_DIRTY_LOCK:
        if not _SNAPSHOT_ACCELERATOR_DIRTY:
            return None
        _SNAPSHOT_ACCELERATOR_DIRTY = False
        return int(_SNAPSHOT_ACCELERATOR_GENERATION)


def _snapshot_retained_shape(value) -> tuple:
    """Cheap replacement signature; deep truth is rechecked periodically."""
    try:
        length = len(value)
    except (TypeError, AttributeError):
        length = None
    namespace = getattr(value, "__dict__", None)
    children = ()
    if isinstance(namespace, dict):
        children = tuple(sorted(
            (
                str(key),
                type(child).__name__,
                sys.getsizeof(child),
                len(child) if hasattr(child, "__len__") else None,
            )
            for key, child in namespace.items()
        ))
    return (type(value).__name__, sys.getsizeof(value), length, children)


class _ObservedSnapshotDict(dict):
    """Dictionary whose successful mutations invalidate aggregate sizing."""

    def __init__(self, *args, always_mark_replacements=False, **kwargs):
        self._always_mark_replacements = bool(always_mark_replacements)
        super().__init__(*args, **kwargs)

    def __setitem__(self, key, value):
        existed = key in self
        prior = self.get(key)
        super().__setitem__(key, value)
        if (
            not existed
            or self._always_mark_replacements
            or _snapshot_retained_shape(prior) != _snapshot_retained_shape(value)
        ):
            _mark_snapshot_accelerators_dirty()

    def __delitem__(self, key):
        super().__delitem__(key)
        _mark_snapshot_accelerators_dirty()

    def clear(self):
        if self:
            super().clear()
            _mark_snapshot_accelerators_dirty()

    def pop(self, key, default=None):
        existed = key in self
        value = super().pop(key, default)
        if existed:
            _mark_snapshot_accelerators_dirty()
        return value

    def update(self, *args, **kwargs):
        super().update(*args, **kwargs)
        if args or kwargs:
            _mark_snapshot_accelerators_dirty()


# === Task 0.4 — Group A bucket cache holder ================================


class BucketCache:
    """Immutable per-past-bucket `BucketUsage` cache for the calendar builders.

    Stores the raw immutable aggregate (a `BucketUsage`) per past bucket,
    keyed by ``(builder_key, bucket_label)`` where ``builder_key`` is one
    of ``"daily"`` / ``"monthly"`` / ``"weekly"`` and ``bucket_label`` is
    that builder's bucket identifier (``"2026-06-30"`` daily, ``"2026-06"``
    monthly, the SubWeek key for weekly).

    Spec §5.1: the cache holds the RAW aggregate, never the final
    presentation row, and values are treated IMMUTABLE — a recomputed
    bucket is put whole (never mutated in place), so an SSE client thread
    reading a previously-published snapshot's rows can never observe a
    torn value (spec §7 / Codex F7).
    """

    def __init__(self) -> None:
        self._store: "dict[tuple[str, str], BucketUsage]" = (
            _ObservedSnapshotDict())

    def get(self, builder_key: str, bucket_label: str) -> "BucketUsage | None":
        """Return the cached aggregate for this bucket, or None on a miss."""
        return self._store.get((builder_key, bucket_label))

    def put(self, builder_key: str, bucket_label: str, bucket: "BucketUsage") -> None:
        """Store the (immutable) aggregate for this bucket."""
        self._store[(builder_key, bucket_label)] = bucket

    def drop_from(
        self, builder_key: str, predicate: "Callable[[str], bool]"
    ) -> None:
        """Evict cached buckets for ``builder_key`` whose label matches ``predicate``.

        Used to invalidate the dirty tail: pass a predicate that is True for
        every bucket label at/after the watermark (or otherwise known dirty).
        Only the given ``builder_key``'s namespace is touched.
        """
        doomed = [
            key
            for key in self._store
            if key[0] == builder_key and predicate(key[1])
        ]
        for key in doomed:
            del self._store[key]

    def clear(self) -> None:
        """Drop every cached bucket across all builders (full invalidation)."""
        self._store.clear()


# === Task 0.5 — Group B session cache holder ===============================


class SessionCache:
    """Immutable per-session aggregate cache over the FULL sessions window.

    Holds ALL sessions in the builder's window (spec §5.2 / Codex F5),
    keyed by the resolved session identity — NOT just the visible top 100.
    Sorting/truncating for the 100-row view is done over ``get_all()`` each
    tick, so a session that was previously below the cut can promote into
    view once it gets new activity; caching only the visible slice would
    make that impossible.

    Values are aggregated ``ClaudeSessionUsage`` rows, treated immutable: a
    changed session is fully re-aggregated and ``put`` whole (a resumed /
    straddling session re-aggregates from its entire entry set, so there is
    no split-row bug), never mutated in place (spec §7 / Codex F7).
    """

    def __init__(self) -> None:
        self._store: "dict[str, ClaudeSessionUsage]" = _ObservedSnapshotDict(
            always_mark_replacements=True)

    def get_all(self) -> "dict[str, ClaudeSessionUsage]":
        """Return a shallow COPY of every cached session, keyed by identity.

        A copy so a caller's sort/truncate over the candidate set can never
        mutate the module-level store (the immutable-cache discipline). The
        aggregate values are shared (they are themselves immutable).
        """
        return dict(self._store)

    def put(self, session_key: str, session: "ClaudeSessionUsage") -> None:
        """Store (or replace) the aggregate for one session identity."""
        self._store[session_key] = session

    def drop(self, session_keys: "set[str]") -> None:
        """Remove the given session identities; absent keys are ignored."""
        for key in session_keys:
            self._store.pop(key, None)

    def clear(self) -> None:
        """Drop every cached session (full invalidation)."""
        self._store.clear()


# === Task 2.1 — Group A cached-bucket recompute helper =====================
#
# The shared per-past-bucket aggregate cache for the three calendar
# builders (daily / monthly / weekly), plus the two entry points the
# dashboard builders call:
#
# - ``cached_buckets`` — the PURE per-bucket assembly loop: recompute the
#   current + caller-marked-dirty buckets whole (from a timestamp-ordered
#   fetch, spec §5.1 / Codex F3), serve clean past buckets from the
#   ``BucketCache``, and recompute (cold-miss) any label the cache lacks.
# - ``build_cached_group_a`` — the STATEFUL wrapper: each Group A builder
#   is self-caching and independently byte-correct (M2 key decision — no
#   dependency on the not-yet-built M5 dispatch). It tracks THIS builder's
#   own last-seen ``(MAX(session_entries.id), extra_signature)`` alongside
#   the builder's ``BucketCache`` namespace, derives the dirty predicate
#   from the new-entry timestamp watermark (``new_min_timestamp``), and
#   full-invalidates the namespace on an ``extra_signature`` change (weekly
#   snapshot/reset legs, or the daily/monthly display-tz flip) or a
#   ``MAX(id)`` regression (cache.db rebuilt). Cold, warm, and invalidated
#   ticks are all byte-identical to a from-scratch aggregation.
#
# Module-level state follows the ``_PROJECTS_ENV_MEMO`` precedent (spec §7):
# a single shared ``BucketCache`` namespaced by ``builder_key`` and a
# per-builder last-seen dict. Every cached value is an IMMUTABLE
# ``BucketUsage``; the builders build FRESH presentation rows over the
# assembled list each tick and never mutate a cached aggregate (Codex F7).

_GROUP_A_CACHE = BucketCache()
_GROUP_A_LAST_SEEN: "dict[str, dict]" = _ObservedSnapshotDict()


def group_a_cache() -> BucketCache:
    """Return the shared Group A ``BucketCache`` (daily/monthly/weekly)."""
    return _GROUP_A_CACHE


def reset_group_a_state() -> None:
    """Clear the Group A bucket cache AND every builder's last-seen state.

    Test hook + the M5 orphan-prune / ``cache-sync --rebuild`` invalidation
    entry point: after history is deleted or rewritten in place, drop every
    cached bucket and reset the watermarks so the next rebuild recomputes
    from scratch (spec §7 / Codex F4).
    """
    _assert_owner()
    _GROUP_A_CACHE.clear()
    _GROUP_A_LAST_SEEN.clear()
    reset_group_a_current_state()


# === #271 — incremental current-bucket accumulator =========================
#
# The Group A builders (daily / monthly / weekly) re-fold the whole OPEN
# bucket every warm tick (`cached_buckets` recomputes `current_label` from a
# full window fetch). On a recency-dense instance that open week/month/day
# holds tens of thousands of entries, so the recompute dominates the residual
# warm rebuild (#271 §1). This holds a persisted single-left-fold accumulator
# per builder key: each warm tick folds only the DELTA (new-by-id OR
# newly-in-window-because-`now`-advanced) into the running aggregate, with a
# full-recompute fallback when a late older-timestamp row lands mid-bucket.
#
# Byte-identity rests on the pinned `(timestamp_utc, id)` fold order (#271 §5)
# + the shared `_fold_entry` primitive (§6): the incremental append reproduces
# the full left-fold exactly. Single-writer (sync thread only), module state,
# never reachable from a published DataSnapshot (F7 — the snapshot holds the
# finalized BucketUsage, not `acc`).


@dataclass
class CurrentBucketAccumulator:
    """Persisted running fold of one Group A builder's CURRENT bucket (§7a)."""
    label: str
    acc: dict                    # running _new_bucket_acc() shape
    tail: "tuple | None"         # (timestamp_utc, id) of the last folded entry
    last_seen_id: int            # max session_entries.id reconciled (= cur_max_id)
    last_seen_seq: int           # #270 §8: the mutation_seq watermark (= cur_max_seq)
    last_now: dt.datetime        # now_utc upper bound used to clamp the last fold


_GROUP_A_CURRENT: "dict[str, CurrentBucketAccumulator]" = _ObservedSnapshotDict()


def reset_group_a_current_state() -> None:
    """Drop every builder's current-bucket accumulator (prune-site + full-invalidate)."""
    _assert_owner()
    _GROUP_A_CURRENT.clear()


def _finalize_or_none(label, acc, tail):
    """Finalize ``acc`` into a ``BucketUsage``, or ``None`` when nothing was
    folded (``tail is None`` ⇒ an empty/gap bucket, matching a from-scratch
    ``aggregate_one`` returning ``None``)."""
    return None if tail is None else _finalize_bucket(label, acc)


def accumulate_current_bucket(prior, *, current_label, cur_now, cur_max_id,
                              cur_max_seq, fetch_all, fetch_delta, membership,
                              mode="auto"):
    """Pure §7b tick algorithm. Returns ``(BucketUsage | None, CurrentBucketAccumulator)``.

    ``fetch_all() -> list[(id, UsageEntry)]`` over the whole current-bucket
    window (cold / fallback); ``fetch_delta(after_seq, after_ts) ->
    list[(id, UsageEntry)]`` the ``(mutation_seq > after_seq OR ts > after_ts)``
    delta (#270 §8 re-key); both ordered ``(timestamp_utc, id)``.
    ``membership(entry) -> bool`` keeps exactly the entries the full pass assigns
    to ``current_label``.

    #270 §8: the delta is keyed on ``mutation_seq`` (a strict superset of the old
    ``id`` leg — every insert carries a fresh seq, so the insert path stays
    byte-identical), so an id-stable in-place finalization of a current-bucket
    row now appears in the delta. But the incremental fold cannot un-fold a stale
    contribution: a finalization that keeps or increases its timestamp sorts
    AT-OR-AFTER ``tail`` and the ``(ts,id) <= tail`` gate would append it,
    double-counting the already-folded partial. So any delta row that is a
    PRE-EXISTING row (``id <= reconciled_max_id``) forces a cold refold of the
    whole current bucket instead. Genuine new inserts (``id > reconciled_max_id``)
    proceed through the unchanged ``(ts,id)``-vs-``tail`` gate + append.
    """
    def _cold():
        acc = _new_bucket_acc()
        tail = None
        for eid, e in fetch_all():
            if e.model == "<synthetic>" or not membership(e):
                continue
            _fold_entry(acc, e, mode)
            tail = (e.timestamp, eid)
        return acc, tail

    # Cold refold on: no prior, a bucket rollover (label change), OR a backward
    # wall-clock step (`cur_now < prior.last_now`, e.g. an NTP adjustment). The
    # current-bucket fetch window is clamped to `now_utc`; if `now` moves
    # backward with no data change, the empty-delta fast path would reuse the
    # larger prior fold set and OVER-count vs a from-scratch pass over the
    # shrunken `[start, cur_now]` window. A graceful cold refold matches
    # from-scratch byte-for-byte — never `assert`, a clock step must not crash
    # the dashboard (#271 M1 review).
    if (
        prior is None
        or prior.label != current_label
        or cur_now < prior.last_now
    ):
        acc, tail = _cold()
        new = CurrentBucketAccumulator(current_label, acc, tail, cur_max_id,
                                       cur_max_seq, cur_now)
        return _finalize_or_none(current_label, acc, tail), new

    delta = [
        (eid, e) for eid, e in fetch_delta(prior.last_seen_seq, prior.last_now)
        if e.model != "<synthetic>" and membership(e)
    ]
    if not delta:
        # From-scratch fold set unchanged since last tick → byte-identical.
        new = CurrentBucketAccumulator(current_label, prior.acc, prior.tail,
                                       cur_max_id, cur_max_seq, cur_now)
        return _finalize_or_none(current_label, prior.acc, prior.tail), new

    # #270 §8: any PRE-EXISTING row in the seq-delta (id <= reconciled_max_id) is
    # an in-place update (a finalization UPSERT re-stamped its seq) — or the
    # near-impossible clock-advance re-entry — that the incremental fold cannot
    # safely reconcile (appending would double-count the already-folded partial).
    # Discard the delta and cold-refold the whole current bucket (always
    # byte-correct, bounded to this bucket). Checked BEFORE the fold-order gate so
    # a timestamp-non-decreasing finalization (which sorts past `tail`, evading
    # that gate) is caught here.
    if any(eid <= prior.last_seen_id for eid, _e in delta):
        acc, tail = _cold()
        new = CurrentBucketAccumulator(current_label, acc, tail, cur_max_id,
                                       cur_max_seq, cur_now)
        return _finalize_or_none(current_label, acc, tail), new

    # Guard: every folded delta row must sort AFTER the tail (a strict suffix).
    # tail None ⇒ prior folded nothing ⇒ the delta IS the full member set (each
    # current member has mutation_seq>last_seen_seq OR ts>last_now), so appending
    # == full fold.
    if prior.tail is not None and any(
        (e.timestamp, eid) <= prior.tail for eid, e in delta
    ):
        acc, tail = _cold()  # late-ingest mid-bucket fallback
        new = CurrentBucketAccumulator(current_label, acc, tail, cur_max_id,
                                       cur_max_seq, cur_now)
        return _finalize_or_none(current_label, acc, tail), new

    acc = prior.acc  # mutate in place (module state, never published)
    tail = prior.tail
    for eid, e in delta:  # fetch_delta returns (timestamp_utc, id) ascending
        _fold_entry(acc, e, mode)
        tail = (e.timestamp, eid)
    new = CurrentBucketAccumulator(current_label, acc, tail, cur_max_id,
                                   cur_max_seq, cur_now)
    return _finalize_or_none(current_label, acc, tail), new


def cached_buckets(
    builder_key: str,
    *,
    cache: BucketCache,
    all_bucket_labels: "list[str]",
    current_label: "str | None",
    dirty_predicate: "Callable[[str], bool]",
    fetch_bucket_entries: "Callable[[str], list]",
    aggregate_one: "Callable[[str, list], object | None]",
    current_override: "Callable[[], object | None] | None" = None,
) -> "list[object]":
    """Assemble one Group A builder's per-bucket aggregates (spec §5.1).

    For each label in ``all_bucket_labels`` (caller order — pass oldest→newest
    so the assembled list matches ``_aggregate_*``'s ascending-key output):

    - If the label is ``current_label`` and ``current_override`` is supplied
      (#271 §8a), the current bucket is produced by ``current_override()`` — the
      incremental accumulator — INSTEAD of the full ``aggregate_one`` recompute.
      The override returns the finalized ``BucketUsage`` (or ``None`` for a
      no-data current bucket, handled by the same gap-drop below).
    - Else if the label is ``current_label`` or ``dirty_predicate`` returns True
      (the watermark reached it, or a forced recompute), recompute it WHOLE via
      ``aggregate_one(label, fetch_bucket_entries(label))`` — a
      timestamp-ordered fetch, so ``_aggregate_buckets`` first-seen model order
      reproduces the full-history pass byte-for-byte (Codex F3).
    - Otherwise serve the cached ``BucketUsage``; on a cache MISS (cold start /
      post-invalidation) recompute it the same way.

    ``aggregate_one`` / ``current_override`` return ``None`` for a label with no
    data (a gap day/month/week): the bucket is omitted from the result and any
    stale cache entry for that label is evicted. The returned list therefore
    contains only buckets-with-data — exactly what
    ``_aggregate_daily/_monthly/_weekly`` over the full entry set returns — in
    ``all_bucket_labels`` order.

    Values are stored/served as-is (immutable ``BucketUsage``); this loop never
    mutates a bucket in place (spec §7). ``current_override`` stays a pure hook:
    the assembly order, past-bucket serve/cold-miss, and gap-drop are untouched.
    """
    result: "list[object]" = []
    for label in all_bucket_labels:
        if label == current_label and current_override is not None:
            bucket = current_override()
        else:
            recompute = (label == current_label) or dirty_predicate(label)
            bucket = None
            if not recompute:
                bucket = cache.get(builder_key, label)
            if bucket is None:  # forced recompute OR cold miss
                bucket = aggregate_one(label, fetch_bucket_entries(label))
        if bucket is None:
            # Gap bucket (no data): drop any stale cache entry, omit from output.
            cache.drop_from(builder_key, lambda lbl, _t=label: lbl == _t)
        else:
            cache.put(builder_key, label, bucket)
            result.append(bucket)
    return result


def build_cached_group_a(
    builder_key: str,
    *,
    cache_conn: sqlite3.Connection,
    all_bucket_labels: "list[str]",
    current_label: "str | None",
    bucket_end_of: "Callable[[str], dt.datetime | None]",
    fetch_bucket_entries: "Callable[[str], list]",
    aggregate_one: "Callable[[str, list], object | None]",
    extra_signature: object = None,
    use_current_accumulator: bool = False,
    now_utc: "dt.datetime | None" = None,
    current_all_fetch: "Callable[[str], list] | None" = None,
    current_delta_fetch: "Callable[[str, int, dt.datetime], list] | None" = None,
    membership_of: "Callable[[object], bool] | None" = None,
) -> "list[object]":
    """Stateful Group A assembly: invalidation + watermark + ``cached_buckets``.

    ``cache_conn`` is a ``cache.db`` connection (reads
    ``MAX(session_entries.id)`` + the new-entry watermark). ``bucket_end_of``
    maps a label to an aware-UTC datetime that is at-or-after that bucket's
    window end — a bucket is watermark-dirty when its end is after
    ``new_min_timestamp`` (over-estimating the end only over-marks buckets
    dirty, which is safe: it never serves stale past data). ``extra_signature``
    is any hashable value whose change forces a full namespace invalidation
    (the weekly snapshot/reset legs, or the daily/monthly display-tz label) —
    e.g. a weekly bucket still transitioning through a credit rides the
    weekly builder's ``extra_signature`` full-invalidate rather than a
    per-label recompute flag.

    Returns the assembled ``BucketUsage`` list (cache hits for clean past
    labels, fresh recompute for current + dirty), in ``all_bucket_labels``
    order, and updates this builder's last-seen state.
    """
    _assert_owner()
    # #862 §5.3a: a bucket folded under one money arithmetic is never served
    # under the other (a build's exact sums vs a caller's left folds).
    money_arithmetic_guard()
    cur_max_id = _max_id(cache_conn, "session_entries")
    # #270 §7c: split max_id's two duties — the incremental watermark + "any
    # new work?" gate move to the O(1) `cache_meta` mutation counter (an
    # id-stable in-place finalization advances the seq while `max_id` stays
    # flat), while `max_id` stays the regression backstop below.
    cur_max_seq = _entry_mutation_seq(cache_conn)
    state = _GROUP_A_LAST_SEEN.get(builder_key)
    full_invalidate = state is not None and (
        state.get("extra") != extra_signature
        or cur_max_id < int(state.get("max_id", 0))
        or cur_max_seq < int(state.get("max_seq", 0))  # belt-and-suspenders
    )
    if full_invalidate:
        _GROUP_A_CACHE.drop_from(builder_key, lambda _lbl: True)
        # The current bucket's boundaries may have shifted (a weekly signature
        # move / cache.db rebuild) → discard the accumulator so the override
        # cold-refolds this tick (#271 §8c).
        _GROUP_A_CURRENT.pop(builder_key, None)

    if state is None or full_invalidate:
        # Cold start OR post-invalidation: recompute every label. (Cold already
        # cache-misses; being explicit also covers the boundary/signature-shift
        # case where a stale label could otherwise collide with a fresh window.)
        def dirty(_label: str) -> bool:
            return True
    else:
        # #270 §7b: the change-aware watermark over `mutation_min_ts` (the
        # earliest event time any row CHANGED-since-last-tick has held), so an
        # id-stable finalization that landed in / moved to a closed bucket marks
        # it dirty. Reduces to `new_min_timestamp(max_id)` on a pure-insert tick.
        new_min_ts = changed_min_timestamp(cache_conn, int(state.get("max_seq", 0)))

        def dirty(label: str) -> bool:
            if new_min_ts is None:
                return False
            end = bucket_end_of(label)
            return end is not None and end > new_min_ts

    # #271 §8a/§8b: when the incremental accumulator is enabled, the current
    # bucket is produced by folding only the delta each tick instead of a full
    # re-aggregate. #270 §8: the delta's lower bound is now the mutation_seq
    # watermark `cur_max_seq` (the same O(1) `cache_meta` counter the signature
    # + Group A dirty-predicate read), reused via prior.last_seen_seq inside the
    # accumulator, so an id-stable in-place finalization of a current-bucket row
    # is caught (and cold-refolded). Gated ON only by the sync-thread
    # `_group_a_*_buckets` closures; every other caller leaves it off
    # (byte-identical to today).
    current_override = None
    if use_current_accumulator and current_label is not None:
        def current_override():
            prior = _GROUP_A_CURRENT.get(builder_key)
            bucket, new_state = accumulate_current_bucket(
                prior,
                current_label=current_label,
                cur_now=now_utc,
                cur_max_id=cur_max_id,
                cur_max_seq=cur_max_seq,
                fetch_all=lambda: current_all_fetch(current_label),
                fetch_delta=lambda aseq, ats: current_delta_fetch(
                    current_label, aseq, ats),
                membership=membership_of,
                mode="auto",
            )
            _GROUP_A_CURRENT[builder_key] = new_state
            return bucket

    buckets = cached_buckets(
        builder_key,
        cache=_GROUP_A_CACHE,
        all_bucket_labels=all_bucket_labels,
        current_label=current_label,
        dirty_predicate=dirty,
        fetch_bucket_entries=fetch_bucket_entries,
        aggregate_one=aggregate_one,
        current_override=current_override,
    )
    _GROUP_A_LAST_SEEN[builder_key] = {
        "max_id": cur_max_id, "max_seq": cur_max_seq, "extra": extra_signature,
    }
    return buckets


# === Task 3.1 — changed-session resolution (join + filename-stem fallback) ==


def affected_session_keys(
    cache_conn: sqlite3.Connection,
    last_seen_seq: int,
) -> "set[str]":
    """Resolved session identities for entries CHANGED since ``last_seen_seq`` (§5.2).

    Mirrors ``_aggregate_claude_sessions`` grouping EXACTLY: identity is
    ``session_files.session_id`` when the ``LEFT JOIN`` on ``source_path``
    yields a non-null id, else the filename-stem of ``source_path``
    (``os.path.splitext(os.path.basename(path))[0]``) — the same fallback
    the aggregator applies when ``entry.session_id is None``
    (``bin/_lib_aggregators.py``). ``<synthetic>``-model rows are skipped
    (the aggregator skips them before the fallback), so a purely-synthetic
    new row contributes no key.

    ``session_entries`` has NO ``session_id`` column — identity comes from
    the join to ``session_files`` — so the returned keys key IDENTICALLY to
    the aggregator's session grouping (Codex F5). Returns an empty set on a
    missing table (fresh / partially-migrated DB) so callers never raise.

    #270 (§7d, Codex-2c): keyed on ``mutation_seq > last_seen_seq``, NOT
    ``id > last_seen`` — so an id-stable in-place finalization of an EXISTING
    session's row (same id, advanced seq) surfaces that session as affected and
    it re-aggregates. On a pure-insert interval every changed row carries a
    fresh seq (> last_seen_seq) exactly when its id > last_seen, so the affected
    set is byte-identical to the old id-keyed one.
    """
    try:
        rows = cache_conn.execute(
            "SELECT se.source_path, sf.session_id "
            "FROM session_entries se "
            "LEFT JOIN session_files sf ON sf.path = se.source_path "
            "WHERE se.mutation_seq > ? AND se.model != '<synthetic>'",
            (last_seen_seq,),
        ).fetchall()
    except sqlite3.Error:
        return set()
    keys: "set[str]" = set()
    for source_path, session_id in rows:
        if session_id is not None:
            keys.add(session_id)
        else:
            keys.add(os.path.splitext(os.path.basename(source_path))[0])
    return keys


# === Task 3.2 — Group B session aggregate cache over the FULL window =======
#
# Module-level state following the Group A precedent (spec §7): a single
# shared ``SessionCache`` holding ALL sessions in the 365-day window (NOT
# just the visible top 100 — Codex F5), plus this builder's own last-seen
# ``MAX(session_entries.id)`` watermark. Every cached value is an immutable
# ``ClaudeSessionUsage``; the builder builds FRESH ``TuiSessionRow`` objects
# from the assembled list each tick and never mutates a cached aggregate
# (Codex F7). Mutated ONLY on the sync thread (single-writer, like Group A).

_SESSION_CACHE = SessionCache()
_SESSION_LAST_SEEN: "dict" = _ObservedSnapshotDict()


def session_cache() -> SessionCache:
    """Return the shared Group B ``SessionCache`` (all sessions in-window)."""
    money_arithmetic_guard()
    return _SESSION_CACHE


def reset_session_cache_state() -> None:
    """Clear the session cache AND its last-seen watermark (full invalidation).

    Test hook + the M5 orphan-prune / ``cache-sync --rebuild`` invalidation
    entry point: after history is deleted or rewritten in place, drop every
    cached session and reset the watermark so the next rebuild re-aggregates
    the whole window from scratch (spec §7 / Codex F4).
    """
    _assert_owner()
    _SESSION_CACHE.clear()
    _SESSION_LAST_SEEN.clear()


# === #582 — persistent Codex accounting rows by dirty physical path =========


#: Bumped when anything about how this population or the labels derived from
#: it is COMPUTED changes, rather than when the data changes. A consumer
#: comparing the signature is therefore invalidated by an algorithm change as
#: well as by a mutation, which is what lets the project label cache retain
#: derived labels across ticks at all.
CODEX_POPULATION_SIGNATURE_VERSION = "codex-accounting-population-v1"


@dataclass(frozen=True)
class CodexAccountingCacheResult:
    """One cold or incrementally refreshed accounting population."""

    entries: tuple[object, ...]
    dirty_paths: tuple[tuple[str, str], ...]
    dirty_accounts: tuple[str, ...]
    cold: bool
    changed_old: tuple[object, ...] = ()
    changed_new: tuple[object, ...] = ()
    #: The exact identity of the population in `entries` (#769 S6 T2a, #716
    #: Task B). A consumer that compares this instead of scanning the rows
    #: cannot serve a stale population, and a clean comparison visits no row at
    #: all. `None` means "cannot establish an identity", which every consumer
    #: must treat as a cold read rather than as a hit.
    population_signature: tuple | None = None
    #: #857: the capture-owned accounting provenance token — the never-reused
    #: name of the population in `entries` (`build_cached_codex_accounting`
    #: states when it is minted and when preserved). The dashboard stamps it on
    #: the generation this capture builds and admits a retained generation
    #: only while its stamp equals `codex_accounting_consumed_provenance()`.
    provenance_token: int | None = None
    #: #872: the NAME of the population `changed_old` / `changed_new` are
    #: relative to — the prior state's `population_signature` and provenance
    #: token, read before this call mutated the state. `None` on every COLD
    #: result: a cold delta replaces the whole population relative to nothing
    #: a consumer can name (an empty state, a reset, an overflow clear, or a
    #: semantic/start/end/sequence/overflow cold trigger), so a consumer must
    #: derive from the full population instead of advancing retained state.
    base_population_signature: tuple | None = None
    base_provenance_token: int | None = None


_CODEX_ACCOUNTING_CACHE_STATE: dict[str, object] = _ObservedSnapshotDict()
_CODEX_ACCOUNTING_MAX_DIRTY_PATHS = 300

#: #857: the server-only ``clock_data`` key a Codex generation carries its
#: capture's accounting provenance token under (`None` for a build that
#: bypassed the qualified accounting read, which no admission gate accepts).
CODEX_ACCOUNTING_PROVENANCE_KEY = "codex_accounting_provenance"
#: The state-dictionary key the token of the population the dictionary holds
#: lives under. Inside the dictionary on purpose: a checkpoint copies it and a
#: restore puts it back together with exactly the state it names, never apart.
_CODEX_ACCOUNTING_PROVENANCE_STATE_KEY = "provenance_token"
#: The token allocator. Never rewound: not by a reset, not by a restore and not
#: by memory eviction, so no two populations this process ever held — however
#: their ``population_signature`` generations compare after a clear — share a
#: token.
_CODEX_ACCOUNTING_PROVENANCE_TOKENS = itertools.count(1)
#: The token of the population the process accounting cache most recently
#: CONSUMED — set by every successful `build_cached_codex_accounting` call.
#: Deliberately OUTSIDE `_CODEX_ACCOUNTING_CACHE_STATE`: snapshot memory
#: enforcement clears that dictionary after a published build, and an eviction
#: consumes nothing, so it must not invalidate the generation just published.
#: A reset or a checkpoint restore does not move it either. When the failed
#: build's capture minted, a generation stamped with the checkpoint's token
#: predates accounting this process consumed once and stays refused until a
#: capture names the population again; when that capture preserved the token,
#: it consumed nothing, and the checkpoint's generation correctly stays current.
_CODEX_ACCOUNTING_CONSUMED_PROVENANCE: int | None = None


@dataclass(frozen=True)
class CodexConsumedRecord:
    """What the owner's last finalized Codex accounting consumption covered.

    #888 S2 item 5 (spec §5.6). A constant-size record kept beside
    `_CODEX_ACCOUNTING_CONSUMED_PROVENANCE` and, like it, outside the evictable
    carrier, so snapshot memory enforcement cannot make an unchanged store
    read as pending accounting. ``token`` is the token that consumption
    recorded as consumed; ``ledger_seq`` is the accounting ledger head it read
    (``None`` when unreadable, which never certifies anything); ``kind`` says
    which capture consumed (``cold`` also names a projected population, which
    re-resolves every identity live); ``regroup_generation`` is the pending
    #1059 regroup generation the consumption serviced, read after that build's
    sweep (W1: Codex compares against it instead of waiting on Claude's
    acknowledgment of the global marker). Process-local and never persisted
    (§5.8); route-private folds never write it.
    """

    token: int
    ledger_seq: int | None
    kind: Literal["cold", "delta", "fallback"]
    regroup_generation: int | None


_CODEX_ACCOUNTING_CONSUMED_RECORD: CodexConsumedRecord | None = None


def record_codex_accounting_consumed(record: CodexConsumedRecord) -> None:
    """Record the owner's finalized Codex consumption (#888 S2 §5.6).

    Written together with every owner assignment of the consumed token, by
    `_consume_codex_accounting_provenance`. A route-private carrier's
    consumption is request-local and never moves the owner's record.
    """
    global _CODEX_ACCOUNTING_CONSUMED_RECORD
    if _route_codex_state() is not None:
        return
    _CODEX_ACCOUNTING_CONSUMED_RECORD = record


def codex_accounting_consumed_record() -> CodexConsumedRecord | None:
    """The owner's last consumed-accounting record, or ``None`` (§5.6).

    ``None`` on a route-private carrier too: a route has no owner record to
    certify an empty carrier with, so its pending check stays pending."""
    if _route_codex_state() is not None:
        return None
    return _CODEX_ACCOUNTING_CONSUMED_RECORD


def codex_regroup_pending() -> bool:
    """Whether a #1059 regroup is pending FOR CODEX (#888 S2 W1).

    The global pending generation clears only once Claude's projects,
    publication and range fold all succeed (`_tui_acknowledge_project_regroup`),
    so Codex compares it with the generation its own last consumption serviced
    instead: pending while the global one is newer than that, or while no
    consumption has recorded one."""
    pending = project_regroup_pending()
    if pending is None:
        return False
    record = codex_accounting_consumed_record()
    return (record is None or record.regroup_generation is None
            or record.regroup_generation < int(pending))


def reset_codex_accounting_consumption_for_tests() -> None:
    """Clear the consumed record and the consumed token (test hook only).

    #888 S2 §5.8. The token allocator is never rewound, so no token a later
    test mints can equal one an earlier test stamped. Ordinary eviction,
    dispatch invalidation and checkpoint restoration never call this.
    """
    global _CODEX_ACCOUNTING_CONSUMED_PROVENANCE
    global _CODEX_ACCOUNTING_CONSUMED_RECORD
    _CODEX_ACCOUNTING_CONSUMED_PROVENANCE = None
    _CODEX_ACCOUNTING_CONSUMED_RECORD = None


def codex_accounting_consumed_provenance() -> int | None:
    """The token of the accounting population this process last consumed.

    #857. An O(1) read of a module global — no database, no state walk — so
    every Codex admission gate can compare a retained generation's stamp
    against it on every tick. ``None`` until the first qualified capture.
    Not owner-asserted because it mutates nothing. It is safe only because
    every writer is owner-asserted and every gate reads on the owner thread, so
    no read can land between a capture's state write and its consume call.
    """
    route = _route_codex_state()
    if route is not None:
        return route["consumed"]
    return _CODEX_ACCOUNTING_CONSUMED_PROVENANCE


def _mint_codex_accounting_provenance() -> int:
    """A token no earlier population of this process has carried (#857)."""
    return next(_CODEX_ACCOUNTING_PROVENANCE_TOKENS)


def _consume_codex_accounting_provenance(
    token: int,
    *,
    kind: Literal["cold", "delta", "fallback"],
    ledger_seq: int | None,
    regroup_generation: int | None,
) -> int:
    """Record ``token`` as the last consumed population's name and return it.

    #888 S2 §5.6: the owner's consumed record is written in the same step,
    so no consumption can move the token without the record that lets an
    evicted carrier read as not pending."""
    global _CODEX_ACCOUNTING_CONSUMED_PROVENANCE
    route = _route_codex_state()
    if route is not None:
        route["consumed"] = token
        return token
    _CODEX_ACCOUNTING_CONSUMED_PROVENANCE = token
    record_codex_accounting_consumed(CodexConsumedRecord(
        token=int(token),
        ledger_seq=None if ledger_seq is None else int(ledger_seq),
        kind=kind,
        regroup_generation=(
            None if regroup_generation is None else int(regroup_generation)),
    ))
    return token


# #862 FIX5 (§5.8, items 5 and 8): a request route's Codex fold keeps its
# accounting state ROUTE-LOCAL. The share route folds the Codex read model on
# an HTTP request thread; the process carrier above belongs to the owner
# thread (`_assert_owner`), so checkpointing it there raised once the owner
# was marked, and restoring it from a request thread could roll back a
# population the owner built meanwhile. Inside `route_private_codex_state`
# this thread's Codex accounting functions read and write a private carrier
# instead: its state dictionary (population, cursor, signature, forced paths,
# provenance token), its requalify-all marker and its consumed token. The
# owner's carrier is never mutated, checkpointed or restored by the route.
#
# The private carrier is SEEDED from a copy of the owner's
# (`seed_route_private_codex_state`) when the route's journal opens, under
# the dashboard source gate, while no owner build is open. It has to be:
# the derived source caches the route reads consume the carrier's DELTAS, so
# a cold private carrier over the owner's warm caches would apply the whole
# population on top of a generation that already holds it. Under the gate
# the copy and the caches name one generation, and the route's fold is the
# warm fold whose bytes equal the cold one's. The copy is a shallow `dict`
# of immutable values; nothing in the owner's state is shared mutably. The
# token allocator stays shared: it only mints.
_ROUTE_CODEX_STATE = threading.local()


@contextlib.contextmanager
def route_private_codex_state():
    """Run this thread's Codex accounting against a private carrier for the
    ``with`` block (#862 FIX5); empty until seeded."""
    prior = getattr(_ROUTE_CODEX_STATE, "state", None)
    _ROUTE_CODEX_STATE.state = {
        "accounting": {},
        "identity": {"codex_requalify_all": False,
                     "codex_requalify_sets": 0},
        "consumed": None,
    }
    try:
        yield
    finally:
        _ROUTE_CODEX_STATE.state = prior


def seed_route_private_codex_state() -> None:
    """Copy the owner's carrier, marker and consumed token into this
    thread's private carrier (a read; the owner's state is not touched).
    Only meaningful while no owner build can be mutating it (the caller holds
    the dashboard source gate's route section)."""
    route = _route_codex_state()
    if route is None:
        return
    route["accounting"] = dict(_CODEX_ACCOUNTING_CACHE_STATE)
    route["identity"] = {
        "codex_requalify_all": bool(
            _PROJECT_IDENTITY_STATE.get("codex_requalify_all")),
        "codex_requalify_sets": int(
            _PROJECT_IDENTITY_STATE.get("codex_requalify_sets", 0)),
    }
    route["consumed"] = _CODEX_ACCOUNTING_CONSUMED_PROVENANCE


def _route_codex_state() -> "dict | None":
    return getattr(_ROUTE_CODEX_STATE, "state", None)


def in_route_private_codex_state() -> bool:
    return _route_codex_state() is not None


def _codex_accounting_state() -> dict:
    """The Codex accounting carrier this thread reads and writes."""
    route = _route_codex_state()
    return _CODEX_ACCOUNTING_CACHE_STATE if route is None else (
        route["accounting"])


def _codex_identity_state() -> dict:
    """Where this thread's Codex requalify-all marker lives."""
    route = _route_codex_state()
    return _PROJECT_IDENTITY_STATE if route is None else route["identity"]


def _assert_codex_owner() -> None:
    """`_assert_owner`, except for a route-private carrier, which no other
    thread can see."""
    if _route_codex_state() is None:
        _assert_owner()


def reset_codex_accounting_cache_state() -> None:
    """Drop #582's value-only Codex accounting cache and ledger cursor.

    #857: the consumed provenance token and its allocator are untouched. A
    reset consumes nothing, and the next capture goes cold and mints a token
    no earlier population carried.

    #1059: a reset that discards pending forced paths collapses them into the
    requalify-all marker first, so the next capture re-qualifies everything.
    """
    _assert_codex_owner()
    _collapse_codex_forced_paths()
    _codex_accounting_state().clear()


def checkpoint_codex_accounting_cache_state() -> dict[str, object]:
    """Copy the value-only state so a failed source build can roll back.

    The copy carries the population's provenance token (#857), so a restore
    puts back exactly the state that token names.
    """
    _assert_codex_owner()
    return dict(_codex_accounting_state())


def restore_codex_accounting_cache_state(state: dict[str, object]) -> None:
    """Restore a checkpoint after downstream source construction fails.

    #857: the state's own token comes back with it, but the CONSUMED token does
    not move back and the allocator is never rewound. If the failed build's
    capture minted, a generation stamped with the checkpoint's token predates
    accounting that build consumed and stays refused until a capture names the
    population again; if it preserved the token, it consumed nothing and that
    generation correctly stays current.
    """
    _assert_codex_owner()
    _codex_accounting_state().clear()
    _codex_accounting_state().update(state)


# #1059 §6.4: the state key of the pending forced re-qualification set — an
# immutable frozenset of `(source_root_key, source_path)` identities whose
# retained `project_key` a filesystem regroup made stale. Inside the state
# dictionary on purpose: a checkpoint copies it and a restore puts it back with
# exactly the population it names.
_CODEX_ACCOUNTING_FORCED_PATHS_KEY = "forced_paths"


def _collapse_codex_forced_paths() -> None:
    """Record that a population with pending forced paths is being discarded.

    #1059 §6.4 (P1): the discarded paths cannot be named any more, so they
    collapse into `codex_requalify_all`, which lives in the identity state that
    no clear helper touches. The next capture goes cold and clears it.
    """
    if _codex_accounting_state().get(_CODEX_ACCOUNTING_FORCED_PATHS_KEY):
        _set_codex_requalify_all()


def _set_codex_requalify_all() -> None:
    """Set the requalify-all marker and count the setting (its generation)."""
    _codex_identity_state()["codex_requalify_all"] = True
    _codex_identity_state()["codex_requalify_sets"] = (
        int(_codex_identity_state().get("codex_requalify_sets", 0)) + 1)


def codex_requalify_all_mark() -> "tuple[bool, int]":
    """The requalify-all marker and how many times it has been set.

    #862 T10 (I5e): a projected capture, which re-resolves every identity
    live, takes this before it reads and discharges the marker only when the
    mark is unchanged once its resolution is done, so a marker set while it
    read survives it."""
    return (bool(_codex_identity_state().get("codex_requalify_all")),
            int(_codex_identity_state().get("codex_requalify_sets", 0)))


def discharge_codex_requalify_all() -> None:
    """Clear the requalify-all marker for a capture that re-qualified every
    identity (#862 T10 I5e; a cold capture clears it itself)."""
    _assert_codex_owner()
    _codex_identity_state()["codex_requalify_all"] = False


def force_codex_accounting_paths(select: "Callable[[object], bool]") -> int:
    """Add the retained entries ``select`` accepts to the pending forced set.

    #1059 §6.2 step 4: one scan of the retained population. Each selected
    entry contributes `(str(source_root_key), str(source_path))`; the rest of
    the state is left exactly as it is, so the forced paths are reloaded by the
    next warm capture's ordinary replacement path. Returns the number of
    identities newly added.
    """
    _assert_codex_owner()
    state = _codex_accounting_state()
    if not state:
        # An empty state is cold by construction: nothing is retained, so
        # nothing can be stale. #888 S2 (V3): but a population this process
        # already CONSUMED — a fallback or projected generation, or one whose
        # carrier memory enforcement evicted — may still be what a retained
        # generation publishes, and its identities cannot be named any more.
        # So the flip obliges a full re-qualification, conservatively, through
        # the same marker forced-path collapse sets. Eviction alone (no flip)
        # never reaches here and sets nothing.
        if codex_accounting_consumed_provenance() is not None:
            _set_codex_requalify_all()
        return 0
    pending = frozenset(state.get(_CODEX_ACCOUNTING_FORCED_PATHS_KEY) or ())
    selected = {
        (str(entry.source_root_key), str(entry.source_path))
        for entry in state.get("entries", ())
        if select(entry)
    }
    added = selected - pending
    if added:
        state[_CODEX_ACCOUNTING_FORCED_PATHS_KEY] = frozenset(pending | added)
    return len(added)


def codex_accounting_work_outstanding() -> bool:
    """Whether a regroup's Codex re-qualification has not been consumed yet."""
    return bool(
        _codex_accounting_state().get(_CODEX_ACCOUNTING_FORCED_PATHS_KEY)
        or _codex_identity_state().get("codex_requalify_all")
    )


def _codex_accounting_mutation_seq(conn: sqlite3.Connection) -> int | None:
    """Return the dedicated ledger sequence, or ``None`` when unsupported."""
    try:
        row = conn.execute(
            "SELECT value FROM cache_meta "
            "WHERE key='codex_accounting_mutation_seq'"
        ).fetchone()
        table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' "
            "AND name='codex_accounting_change_log'"
        ).fetchone()
    except sqlite3.Error:
        return None
    if table is None or row is None or row[0] is None:
        return None
    try:
        return int(row[0])
    except (TypeError, ValueError):
        return None


def _codex_window_attribution_revision(conn: sqlite3.Connection) -> str | None:
    """`codex_window_attributions`' revision — a LEADING attribution signal.

    An earlier version of this docstring said that window-scoped spend adoption
    rewrites `account_key` on existing rows and bumps this revision in the same
    transaction. Both halves were wrong, and the leg is worth keeping for a
    different reason.

    The restamp does not need this leg. `account_key` is a member of
    `_CODEX_ACCOUNTING_SEMANTIC_COLUMNS` (`bin/_cctally_db.py`), so an UPDATE to
    it fires `trg_codex_accounting_upd`, advances `codex_accounting_mutation_seq`
    and marks the path dirty — the ledger DDL's own docstring calls this "the
    ordinary account-adoption case", and the sequence leg above already carries
    it. And `apply_codex_window_spend_adoption` (`bin/_cctally_cache.py`) does
    not call `bump_codex_window_attribution_revision` at all; the three callers
    are in `bin/_cctally_journal.py` and belong to the `codex_window_attributions`
    overlay, a different table outside the accounting population.

    What this leg actually covers is the GAP BETWEEN the two. The revision
    advances in the same transaction as the overlay's own rows, during journal
    replay. The restamp those rows imply is performed later, by
    `reconcile_codex_window_attribution_spend` at the end of the next Codex
    sync. Between the two the accounting ledger head has not moved, so a memo
    keyed on the ledger alone would keep serving a population built before the
    operator's attribution landed. Carrying the revision turns that window into
    an unnecessary miss, which is the direction this signature is written in.

    An unreadable revision reads as ``None`` here, which the signature treats
    as one more value; the #857 identity reads the same query through
    `_read_codex_window_attribution_revision` instead, because there an
    unreadable leg must refuse the identity rather than become a value.
    """
    try:
        return _read_codex_window_attribution_revision(conn)
    except sqlite3.Error:
        return None


def _read_codex_window_attribution_revision(
    conn: sqlite3.Connection,
) -> str | None:
    """The ONE statement of the attribution-revision read; raises on error."""
    row = conn.execute(
        "SELECT value FROM cache_meta "
        "WHERE key='codex_window_attribution_revision'"
    ).fetchone()
    return None if row is None or row[0] is None else str(row[0])


def codex_main_database_path(conn: sqlite3.Connection) -> str | None:
    """The path SQLite reports for ``conn``'s ``main`` database, or ``None``."""
    try:
        return next(
            str(row[2]) for row in conn.execute("PRAGMA database_list")
            if str(row[1]) == "main"
        )
    except (sqlite3.Error, StopIteration):
        return None


def current_codex_population_signature() -> tuple | None:
    """The signature of the population the process cache currently holds.

    Read by the project and label caches, which are built from that population
    but are not handed the `CodexAccountingCacheResult` that produced it.
    """
    _assert_codex_owner()
    signature = _codex_accounting_state().get("population_signature")
    return signature if isinstance(signature, tuple) else None


def codex_accounting_cache_pending(conn: sqlite3.Connection) -> bool:
    """Whether the process cache has not consumed the durable ledger head.

    #1059 §6.4: also True while a regroup's Codex re-qualification is
    outstanding, so exact-version reuse and settled retention are refused
    until a capture consumes it.

    #888 S2 §5.6: an empty carrier answers from the consumed record.
    """
    _assert_codex_owner()
    if codex_accounting_work_outstanding():
        return True
    current = _codex_accounting_mutation_seq(conn)
    if current is None:
        return True
    if not _codex_accounting_state():
        # #888 S2 item 5 (§5.6): an EMPTY carrier — evicted, reset by a
        # fallback, or never filled — is pending unless the consumed record
        # certifies that the population last consumed already saw this exact
        # ledger head and that no regroup is pending for Codex (W1). Forced
        # paths and requalification were refused above.
        record = codex_accounting_consumed_record()
        return not (
            record is not None
            and record.token == codex_accounting_consumed_provenance()
            and record.ledger_seq is not None
            and record.ledger_seq == current
            and not codex_regroup_pending()
        )
    return current != int(_codex_accounting_state().get("seq", -1))


def build_cached_codex_accounting(
    *,
    cache_conn: sqlite3.Connection,
    range_start: dt.datetime,
    range_end: dt.datetime,
    extra_signature: object,
    load_all: "Callable[[], tuple[object, ...]]",
    load_paths: "Callable[[tuple[tuple[str, str], ...]], tuple[object, ...]]",
    path_of: "Callable[[object], tuple[str, str]]",
    account_of: "Callable[[object], str]",
    order_key: "Callable[[object], object]",
    identity_of: "Callable[[object], object] | None" = None,
    finalize_entries: "Callable[[tuple[object, ...], tuple[object, ...] | None], tuple[object, ...]] | None" = None,
) -> CodexAccountingCacheResult:
    """Cold-load once, then replace only ledger-dirty Codex file populations.

    The cache retains plain immutable values and one integer cursor.  A missing
    ledger, cursor gap, full marker, semantic-key change, range-start change,
    or clock regression goes cold.  When the upper bound advances, paths with
    already-stored future rows crossing into the range are dirtied even though
    no mutation sequence moved.

    #857: every successful call also returns — and records as the process's
    CONSUMED provenance (`codex_accounting_consumed_provenance`) — the
    population's provenance token, established here beside the state it names.
    A cold reconstruction, a ledger advance (whether or not it dirties a path)
    and a path replacement (a revealed future row included) each MINT a token
    no earlier population carried; only a capture that changed nothing — same
    ledger head, no dirty path, an upper bound that revealed no row — PRESERVES
    the state's token. A failed load publishes nothing, token included.
    """
    money_arithmetic_guard()
    _assert_codex_owner()
    if (
        range_start.tzinfo is None or range_start.utcoffset() is None
        or range_end.tzinfo is None or range_end.utcoffset() is None
        or range_end <= range_start
    ):
        raise ValueError("Codex accounting cache range must be aware and ordered")
    current_seq = _codex_accounting_mutation_seq(cache_conn)
    database_path = codex_main_database_path(cache_conn)
    attribution_revision = _codex_window_attribution_revision(cache_conn)
    # #888 S2 W1: the regroup generation this capture services, read after
    # the build's sweep and before any resolution (a cold load re-resolves
    # every identity; a delta reloads every forced path).
    serviced_regroup = project_regroup_pending()
    state = _codex_accounting_state()
    prior_cached_entries = tuple(state.get("entries", ())) if state else ()
    # #872: the delta's base, read before any branch below mutates the state.
    prior_signature = state.get("population_signature") if state else None
    if not isinstance(prior_signature, tuple):
        prior_signature = None
    prior_token = (
        state.get(_CODEX_ACCOUNTING_PROVENANCE_STATE_KEY) if state else None)
    if not isinstance(prior_token, int):
        prior_token = None

    def signature(generation: int) -> tuple | None:
        """The exact identity of the population this call is returning.

        `range_end` is deliberately NOT a leg. It advances on every tick, so a
        signature carrying it would move every tick and no consumer could ever
        reuse anything — which is the same trap `_cached_projects_wire` already
        records for its own key. An upper bound that actually reveals a row
        dirties that row's path, and the generation below moves with it; an
        upper bound that reveals nothing leaves the population identical, and
        saying so is correct rather than optimistic.
        """
        if current_seq is None or database_path is None:
            # No ledger is not an idle ledger. Refusing to name an identity is
            # what makes every consumer take a cold read.
            return None
        return (
            CODEX_POPULATION_SIGNATURE_VERSION,
            database_path,
            int(current_seq),
            int(generation),
            range_start,
            extra_signature,
            attribution_revision,
        )
    cold = (
        current_seq is None
        or not state
        # #1059 §6.4: a discarded population had pending forced paths.
        or bool(_codex_identity_state().get("codex_requalify_all"))
        or state.get("extra") != extra_signature
        or state.get("start") != range_start
        or range_end < state.get("end", range_end)
        or current_seq < int(state.get("seq", 0))
    )
    dirty: set[tuple[str, str]] = set()
    if not cold:
        last_seq = int(state["seq"])
        if current_seq > last_seq:
            try:
                changes = tuple(cache_conn.execute(
                    "SELECT mutation_seq, change_kind, source_root_key, source_path "
                    "FROM codex_accounting_change_log "
                    "WHERE mutation_seq > ? ORDER BY mutation_seq, seq",
                    (last_seq,),
                ))
            except sqlite3.Error:
                cold = True
            else:
                if (
                    not changes
                    or int(changes[0][0]) > last_seq + 1
                    or int(changes[-1][0]) != current_seq
                    or any(row[1] == "full" for row in changes)
                ):
                    cold = True
                else:
                    dirty.update(
                        (str(row[2] or ""), str(row[3]))
                        for row in changes
                        if row[1] == "path" and row[3]
                    )
        prior_end = state.get("end")
        if not cold and isinstance(prior_end, dt.datetime) and range_end > prior_end:
            try:
                dirty.update(
                    (str(root or ""), str(path))
                    for root, path in cache_conn.execute(
                        "SELECT DISTINCT source_root_key, source_path "
                        "FROM codex_session_entries "
                        "WHERE timestamp_utc >= ? AND timestamp_utc < ?",
                        (prior_end.astimezone(dt.timezone.utc).isoformat(),
                         range_end.astimezone(dt.timezone.utc).isoformat()),
                    )
                )
            except sqlite3.Error:
                cold = True
        # #1059 §6.4: a regroup's forced re-qualification joins the dirty set
        # BEFORE the bound below, so forced plus ledger paths count together.
        if not cold:
            dirty.update(state.get(_CODEX_ACCOUNTING_FORCED_PATHS_KEY) or ())
        # The qualified path loader emits two SQL parameters and one OR arm per
        # identity. Beyond this bound a cold indexed range read is both safer
        # and cheaper than approaching SQLite's variable/expression limits.
        if not cold and len(dirty) > _CODEX_ACCOUNTING_MAX_DIRTY_PATHS:
            cold = True

    if cold:
        note_project_work("codexLoadAll")
        entries = tuple(sorted(tuple(load_all()), key=order_key))
        if finalize_entries is not None:
            entries = tuple(finalize_entries(entries, None))
        accounts = tuple(sorted({
            str(account_of(entry))
            for entry in (*prior_cached_entries, *entries)
        }))
        generation = int(state.get("generation", 0)) + 1
        population_signature = signature(generation)
        # #857: a reconstruction is a new population, whatever it contains.
        provenance_token = _mint_codex_accounting_provenance()
        _codex_accounting_state().clear()
        _codex_accounting_state().update({
            "entries": entries,
            "seq": 0 if current_seq is None else current_seq,
            "start": range_start,
            "end": range_end,
            "extra": extra_signature,
            "generation": generation,
            "population_signature": population_signature,
            _CODEX_ACCOUNTING_PROVENANCE_STATE_KEY: provenance_token,
        })
        # #1059 §6.4: a committed cold capture re-qualified everything, so it
        # consumed every forced path (the clear above) and the marker.
        _codex_identity_state()["codex_requalify_all"] = False
        return CodexAccountingCacheResult(
            entries, (), accounts, True, prior_cached_entries, entries,
            population_signature=population_signature,
            provenance_token=_consume_codex_accounting_provenance(
                provenance_token, kind="cold", ledger_seq=current_seq,
                regroup_generation=serviced_regroup),
        )

    prior_entries = tuple(state["entries"])
    if not dirty:
        population_signature = signature(int(state.get("generation", 0)))
        # #857: no row moved, but a ledger advance still consumed a ledger
        # state the population did not carry before, so it is renamed; only a
        # capture over the same head keeps the state's token.
        provenance_token = state.get(_CODEX_ACCOUNTING_PROVENANCE_STATE_KEY)
        if (
            current_seq != int(state.get("seq", -1))
            or not isinstance(provenance_token, int)
        ):
            provenance_token = _mint_codex_accounting_provenance()
        state["seq"] = current_seq
        state["end"] = range_end
        state["population_signature"] = population_signature
        state[_CODEX_ACCOUNTING_PROVENANCE_STATE_KEY] = provenance_token
        return CodexAccountingCacheResult(
            prior_entries, (), (), False,
            population_signature=population_signature,
            provenance_token=_consume_codex_accounting_provenance(
                provenance_token, kind="delta", ledger_seq=current_seq,
                regroup_generation=serviced_regroup),
            base_population_signature=prior_signature,
            base_provenance_token=prior_token,
        )

    dirty_paths = tuple(sorted(dirty))
    prior_dirty = tuple(
        entry for entry in prior_entries if path_of(entry) in dirty
    )
    note_project_work("codexLoadPaths")
    note_project_work("codexLoadPathsPaths", len(dirty_paths))
    replacements = tuple(load_paths(dirty_paths))
    entries = tuple(sorted(
        (
            *(entry for entry in prior_entries if path_of(entry) not in dirty),
            *replacements,
        ),
        key=order_key,
    ))
    if finalize_entries is not None:
        entries = tuple(finalize_entries(entries, prior_entries))
    entry_identity = identity_of or order_key
    prior_by_identity = {entry_identity(entry): entry for entry in prior_dirty}
    replacement_by_identity = {
        entry_identity(entry): entry for entry in replacements
    }
    changed_old = tuple(
        entry for identity, entry in prior_by_identity.items()
        if identity not in replacement_by_identity
        or replacement_by_identity[identity] != entry
    )
    changed_new = tuple(
        entry for identity, entry in replacement_by_identity.items()
        if identity not in prior_by_identity
        or prior_by_identity[identity] != entry
    )
    dirty_accounts = tuple(sorted(
        {str(account_of(entry)) for entry in (*changed_old, *changed_new)}
    ))
    # A same-cardinality path replacement can change the deep retained graph
    # while keeping the tuple's shallow shape. Mark this semantic replacement
    # explicitly; the routine ``seq``/``end`` watermark updates below do not.
    _mark_snapshot_accelerators_dirty()
    generation = int(state.get("generation", 0)) + 1
    population_signature = signature(generation)
    # #857: a path replacement is a new population, even one whose rows
    # compare equal — the ledger moved or the bound revealed a row.
    provenance_token = _mint_codex_accounting_provenance()
    state["entries"] = entries
    state["seq"] = current_seq
    state["end"] = range_end
    state["generation"] = generation
    state["population_signature"] = population_signature
    state[_CODEX_ACCOUNTING_PROVENANCE_STATE_KEY] = provenance_token
    # #1059 §6.4: the forced paths were reloaded as part of `dirty`, so the
    # committed state no longer carries them.
    state.pop(_CODEX_ACCOUNTING_FORCED_PATHS_KEY, None)
    return CodexAccountingCacheResult(
        entries, dirty_paths, dirty_accounts, False, changed_old, changed_new,
        population_signature=population_signature,
        provenance_token=_consume_codex_accounting_provenance(
            provenance_token, kind="delta", ledger_seq=current_seq,
            regroup_generation=serviced_regroup),
        base_population_signature=prior_signature,
        base_provenance_token=prior_token,
    )


def build_cached_sessions(
    *,
    cache_conn: sqlite3.Connection,
    aggregate_all: "Callable[[], list]",
    reaggregate: "Callable[[int, set], list]",
    extra_signature: object = None,
) -> "list":
    """Stateful Group B assembly: cold full-aggregate / warm affected-only (spec §5.2).

    ``cache_conn`` is a ``cache.db`` connection (reads
    ``MAX(session_entries.id)`` + the affected-session set). ``aggregate_all``
    returns the full ``list[ClaudeSessionUsage]`` for the window (cold path).
    ``reaggregate(last_seen, affected_keys)`` returns the re-aggregated
    ``ClaudeSessionUsage`` for exactly the sessions touched since ``last_seen``
    (warm path) — a straddling/resumed session re-aggregates WHOLE from its
    own full in-window entry set, so no split-row bug. ``extra_signature`` is
    any hashable whose change forces a full cold rebuild.

    Cold when: no prior state, ``extra_signature`` changed, or a
    ``MAX(id)`` regression (cache.db rebuilt). Warm otherwise, re-aggregating
    only the affected sessions and updating their cache rows in place of the
    stale ones. Returns the FULL cached session list (UNSORTED — the caller
    window-filters, sorts by ``last_activity`` desc, and truncates to the
    view limit, which is what preserves correct eviction/**promotion** at the
    100-row boundary, Codex F5).

    Each returned/stored value is an immutable ``ClaudeSessionUsage`` keyed by
    its resolved ``session_id`` (which the aggregator sets to the stem for
    fallback sessions), so the cache keys match ``affected_session_keys``.
    """
    _assert_owner()
    # #862 §5.3a: a bucket folded under one money arithmetic is never served
    # under the other (a build's exact sums vs a caller's left folds).
    money_arithmetic_guard()
    cur_max_id = _max_id(cache_conn, "session_entries")
    # #270 §7c/§7d: the warm "any new work?" gate + the affected-set query key
    # on the `mutation_seq` counter (an id-stable in-place finalization of an
    # EXISTING session advances the seq while `max_id` stays flat); `max_id`
    # remains the cache.db-rebuild regression backstop.
    cur_max_seq = _entry_mutation_seq(cache_conn)
    state = _SESSION_LAST_SEEN
    cold = (
        not state
        or state.get("extra") != extra_signature
        or cur_max_id < int(state.get("max_id", 0))
        or cur_max_seq < int(state.get("max_seq", 0))  # belt-and-suspenders
    )
    if cold:
        _SESSION_CACHE.clear()
        for sess in aggregate_all():
            _SESSION_CACHE.put(sess.session_id, sess)
    else:
        last_seen_seq = int(state.get("max_seq", 0))
        if cur_max_seq > last_seen_seq:
            affected = affected_session_keys(cache_conn, last_seen_seq)
            if affected:
                # `reaggregate` re-fetches each affected session's FULL in-window
                # entry set (seq-keyed too — Codex-2c), so the aggregate is
                # byte-identical to from-scratch even for an id-stable update.
                for sess in reaggregate(last_seen_seq, affected):
                    _SESSION_CACHE.put(sess.session_id, sess)
    # Fixed-key watermark update. Clearing first would falsely classify every
    # unchanged tick as retained-memory growth and cancel the deep verifier.
    _SESSION_LAST_SEEN["max_id"] = cur_max_id
    _SESSION_LAST_SEEN["max_seq"] = cur_max_seq
    _SESSION_LAST_SEEN["extra"] = extra_signature
    return list(_SESSION_CACHE.get_all().values())


# === Task 4.2 — doctor payload TTL memo (spec §6) ==========================
#
# The dashboard envelope used to re-fork the `security` keychain subprocess
# (via `doctor_gather_state`) once PER SSE CLIENT PER TICK. §6 moves the
# doctor gather onto the sync-thread `DataSnapshot` (precomputed once per
# rebuild). This short-TTL memo further guards against back-to-back WARM
# rebuilds re-forking `security` every tick — the keychain/symlink/log state
# it reads changes rarely. The `compute` callable is INJECTED so this module
# stays decoupled from the doctor I/O layer (no `_cctally_doctor` import).
# The lazy `GET /api/doctor` endpoint deliberately does NOT route through
# this memo — an explicit user refresh must be live.

DOCTOR_MEMO_TTL_S = 30.0

_DOCTOR_MEMO_LOCK = threading.Lock()
# Tiny, fixed-key TTL payload. Its routine 30-second clear/repopulate must not
# cancel a production-scale accounting walk forever; the five-minute aggregate
# remeasurement backstop still includes and verifies it.
_DOCTOR_MEMO: "dict" = {}


def doctor_payload_memo(
    now_utc: dt.datetime,
    runtime_bind: "str | None",
    *,
    ttl_s: float,
    compute: "Callable[[dt.datetime, str | None], dict]",
    dependency: object = None,
) -> dict:
    """Return the doctor envelope payload, recomputing via ``compute`` only
    when the memo is cold — never computed, older than ``ttl_s``, a clock
    regression (``now_utc`` before the cached instant), or a ``runtime_bind``
    change (the bind feeds ``safety.dashboard_bind``).

    ``compute(now_utc, runtime_bind) -> dict`` is the injected
    gather→checks→envelope-dict step; it runs OUTSIDE the lock so the
    `security` subprocess fork never serializes other readers. In practice
    only the sync thread calls this, so the (harmless) double-compute a
    concurrent caller could trigger never happens.

    ``dependency`` (#973 spec 5.9) is an opaque key the payload also depends
    on, the cache's Codex quota conflict revision: a change recomputes inside
    the TTL. ``None`` means the key could not be read (a live cache repair
    marker, maintenance, no session), which is not evidence of a change: it
    never invalidates by itself, and a recompute under it keeps the last
    known value, so a real change is still caught once the key reads again.
    """
    with _DOCTOR_MEMO_LOCK:
        cached = _DOCTOR_MEMO
        computed_at = cached.get("computed_at")
        known = cached.get("dependency")
        fresh = (
            bool(cached)
            and cached.get("runtime_bind") == runtime_bind
            and (dependency is None or known == dependency)
            and computed_at is not None
            and now_utc >= computed_at
            and (now_utc - computed_at).total_seconds() < ttl_s
        )
        if fresh:
            return cached["payload"]
    payload = compute(now_utc, runtime_bind)
    with _DOCTOR_MEMO_LOCK:
        _DOCTOR_MEMO.clear()
        _DOCTOR_MEMO["payload"] = payload
        _DOCTOR_MEMO["computed_at"] = now_utc
        _DOCTOR_MEMO["runtime_bind"] = runtime_bind
        _DOCTOR_MEMO["dependency"] = (
            dependency if dependency is not None else known)
    return payload


def reset_doctor_memo() -> None:
    """Drop the memoized doctor payload and the deferred frames' memoized
    ``rebuild_worker`` value (test hook + M5 invalidation entry)."""
    with _DOCTOR_MEMO_LOCK:
        _DOCTOR_MEMO.clear()
        _REBUILD_WORKER_MEMO.clear()


# #997 D10: while an epoch rebuild is pending or running every stats open
# defers, so the dashboard serves only the deferred startup frame and deferred
# ticks, neither of which runs the doctor gather. Their doctor block still
# carries the `db.rebuild_worker` aggregate, from the worker snapshots alone
# (file reads and a `ps` probe per pid; no stats open, no cctally lock). This
# memo keeps a deferred tick from forking `ps` every tick, on the doctor
# payload's TTL and freshness rule. Same injected-`compute` decoupling.
REBUILD_WORKER_MEMO_TTL_S = DOCTOR_MEMO_TTL_S

_REBUILD_WORKER_MEMO: "dict" = {}


def rebuild_worker_memo(
    now_utc: dt.datetime,
    *,
    ttl_s: float,
    compute: "Callable[[dt.datetime], dict | None]",
) -> "dict | None":
    """Return the deferred frames' ``rebuild_worker`` value, recomputing via
    ``compute(now_utc)`` only when the memo is cold: never computed, older
    than ``ttl_s``, or a clock regression. ``compute`` runs outside the
    lock, exactly as in `doctor_payload_memo`."""
    with _DOCTOR_MEMO_LOCK:
        cached = _REBUILD_WORKER_MEMO
        computed_at = cached.get("computed_at")
        fresh = (
            computed_at is not None
            and now_utc >= computed_at
            and (now_utc - computed_at).total_seconds() < ttl_s
        )
        if fresh:
            return cached["value"]
    value = compute(now_utc)
    with _DOCTOR_MEMO_LOCK:
        _REBUILD_WORKER_MEMO.clear()
        _REBUILD_WORKER_MEMO["value"] = value
        _REBUILD_WORKER_MEMO["computed_at"] = now_utc
    return value


# === Task 5.1 — idle-path dispatch state (last signature + snapshot) ========
#
# The dashboard sync-thread rebuild computes the composite ``SnapshotSignature``
# at the top of every tick; when it is UNCHANGED versus the last published
# rebuild AND no wall-clock day/week/month boundary has rolled over, the rebuild
# takes the IDLE path (spec §3): it reuses the last published snapshot's heavy
# period/session rows and re-patches only the time-derived fields, skipping ALL
# re-aggregation — so an idle dashboard sits near 0% CPU. This module holds that
# last ``(signature, snapshot)`` pair.
#
# Sync-thread-only, single-writer — same discipline as the Group A / session
# caches (spec §7). The snapshot is stored as an OPAQUE object: this module
# never introspects it, keeping the "no dashboard/TUI import" design (the caller
# in bin/_cctally_tui.py owns the ``DataSnapshot`` type and all patching).

_LAST_DISPATCH_KEY: object = None
_LAST_PUBLISHED_SNAPSHOT: object = None


def dispatch_state() -> "tuple[object, object]":
    """Return the ``(last dispatch key, last published snapshot)`` pair (spec §3).

    ``(None, None)`` before the first rebuild or after a reset. The dispatch key
    is the caller's opaque hashable — the composite ``SnapshotSignature`` bundled
    with a render key (resolved display-tz + config) covering the render inputs
    the DB signature does not; the caller compares it whole. The snapshot is an
    opaque ``DataSnapshot`` reference the caller owns.
    """
    return (_LAST_DISPATCH_KEY, _LAST_PUBLISHED_SNAPSHOT)


def store_dispatch_state(dispatch_key: object, snapshot: object) -> None:
    """Record the dispatch key + published snapshot for the next idle short-circuit.

    Called once per rebuild (idle or full) so the next tick compares against the
    key the just-published snapshot was built from.
    """
    _assert_owner()
    global _LAST_DISPATCH_KEY, _LAST_PUBLISHED_SNAPSHOT
    _LAST_DISPATCH_KEY = dispatch_key
    _LAST_PUBLISHED_SNAPSHOT = snapshot


def reset_dispatch_state() -> None:
    """Drop the idle-path ``(key, snapshot)`` memo (test hook + isolation).

    A fresh process starts with no memo; tests reset it between rebuilds so a
    prior test's leftover snapshot can't be idle-served under a matching key. Not
    part of the M5.2 prune invalidation — the generation bump (a signature leg)
    already forces the next rebuild off the idle path.
    """
    _assert_owner()
    global _LAST_DISPATCH_KEY, _LAST_PUBLISHED_SNAPSHOT
    _LAST_DISPATCH_KEY = None
    _LAST_PUBLISHED_SNAPSHOT = None


# === #1059 SD3 — project work counters =======================================
#
# Cumulative counts of the expensive work sites a warm tick can reach, so the
# claim "an unchanged filesystem causes no closed-week rebuild" is measured at
# the work itself rather than inferred from a reconcile flag (`hit=True` on the
# projects reconcile means only that reconciliation succeeded). Plain integers,
# incremented only and never reset in production; `/api/debug/backend` reads a
# copy. Deliberately not an accelerator root: they hold no cached value, so
# memory enforcement must never clear them.
_PROJECT_WORK_KINDS = (
    "closedWeekComputes",
    "fullWindowProjectWalks",
    "currentWeekColdFolds",
    "weekrefCostComputes",
    "rangeFullRefolds",
    "codexLoadAll",
    "codexLoadPaths",
    "codexLoadPathsPaths",
)
_PROJECT_WORK_LOCK = threading.Lock()
_PROJECT_WORK_COUNTS: dict[str, int] = dict.fromkeys(_PROJECT_WORK_KINDS, 0)


def note_project_work(kind: str, n: int = 1) -> None:
    """Add ``n`` to one work counter; an unknown ``kind`` raises ``ValueError``."""
    if kind not in _PROJECT_WORK_COUNTS:
        raise ValueError(f"unknown project work kind: {kind!r}")
    with _PROJECT_WORK_LOCK:
        _PROJECT_WORK_COUNTS[kind] += int(n)


def project_work_stats() -> dict[str, int]:
    """A copy of every work counter (all eight keys, integers)."""
    with _PROJECT_WORK_LOCK:
        return {kind: int(_PROJECT_WORK_COUNTS[kind])
                for kind in _PROJECT_WORK_KINDS}


def reset_project_work_stats() -> None:
    """Zero every work counter (test hook only)."""
    with _PROJECT_WORK_LOCK:
        for kind in _PROJECT_WORK_KINDS:
            _PROJECT_WORK_COUNTS[kind] = 0


# === #269 M0 — shared per-weekref immutable-cost cache (B1 trend + B3 forecast)
#
# A closed subscription week's cost is IMMUTABLE, so it is computed once and
# reused until a signal invalidates it (spec §4). Both `build_trend_view`'s
# reset-event weeks (`_compute_cost_for_weekref`) and forecast's trailing-4-week
# fallback (`_select_dollars_per_percent` → `_sum_cost_for_range`) call the same
# per-closed-week cost primitive from two sites; one shared cache keyed by the
# week's `(week_start_at, week_end_at)` boundaries serves both. The OPEN (current)
# week is never cached — it is decided per call from `week_end_at > now_utc`, so a
# just-closed week caches on the next tick and the newly-opened week always
# recomputes (no `_snapshot_period_rolled_over` dependence).
#
# Module-level state follows the Group A / session-cache precedent (spec §7): a
# plain dict of immutable floats + a per-cache last-seen dict, mutated only on the
# dashboard sync thread (single-writer). Every cached value is an immutable float;
# each rebuild builds FRESH trend / forecast presentation objects and never
# mutates a cached value (Codex F7).

_WEEKREF_COST_CACHE: dict = _ObservedSnapshotDict()
_WEEKREF_COST_LAST_SEEN: dict = _ObservedSnapshotDict()


def _weekref_key(week_start_at, week_end_at):
    """Canonical UTC-ISO key for a subscription week's cost.

    Normalizes both boundaries to UTC before serializing, so two callers that
    resolve the same physical week in different tzinfos key identically.
    """
    return (
        week_start_at.astimezone(dt.timezone.utc).isoformat(),
        week_end_at.astimezone(dt.timezone.utc).isoformat(),
    )


def reset_weekref_cost_state():
    """Clear the weekref-cost cache + its watermark (full invalidation).

    Called from the orphan-prune site (a prune deletes ``session_entries``
    possibly WITHOUT lowering ``MAX(id)``, so the reconcile's max-id-regression
    check cannot catch it — the explicit clear must) and as a test hook.
    """
    _assert_owner()
    _WEEKREF_COST_CACHE.clear()
    _WEEKREF_COST_LAST_SEEN.clear()


def cached_weekref_cost(*, week_start_at, week_end_at, now_utc, compute):
    """Get-or-compute a subscription week's cost (spec §4).

    The OPEN week (``week_end_at > now_utc``) is always recomputed and never
    cached — open-vs-closed is decided per call so a just-closed week caches on
    the next tick and the newly-opened week always recomputes. A CLOSED week is
    served from ``_WEEKREF_COST_CACHE`` on a hit, else computed via ``compute``
    and stored. ``compute`` is the caller's from-scratch closure
    (``_compute_cost_for_weekref`` for B1, ``_sum_cost_for_range`` for B3), so
    the returned float is bit-identical to today's.
    """
    money_arithmetic_guard()
    import _cctally_read_model_query as _rmq
    if _rmq.build_cut("claude") is not None:
        # #862 F9 (spec §5.9): a build holding a matching Claude cut costs
        # every week from the projections (`_sum_cost_for_range`), bounded
        # by the week's slots, so the cache retires for it: its reconcile
        # has no deletion leg, and a closed week kept here would hold its
        # pre-delete cost after another process deleted one of its entries.
        # Dropped while the projections serve, so a later build without a
        # cut starts cold rather than from values the deletes never reached.
        if _WEEKREF_COST_CACHE:
            _WEEKREF_COST_CACHE.clear()
        note_project_work("weekrefCostComputes")
        return compute()
    if week_end_at > now_utc:
        note_project_work("weekrefCostComputes")
        return compute()
    key = _weekref_key(week_start_at, week_end_at)
    hit = _WEEKREF_COST_CACHE.get(key)
    if hit is not None:  # 0.0 is a legitimate cached value, not a miss
        return hit
    note_project_work("weekrefCostComputes")
    val = compute()
    _WEEKREF_COST_CACHE[key] = val
    return val


def reconcile_weekref_cache(cache_conn, *, max_entry_id, max_mutation_seq, reset_sig):
    """Once-per-non-idle-rebuild invalidation for the weekref-cost cache (spec §4).

    Driven by ``_tui_build_snapshot`` after the idle-path check, before the
    builders run, using the already-computed dispatch-signature legs
    (``max_entry_id`` + ``max_mutation_seq`` + ``reset_sig`` are passed in — no
    extra query for those):

    - Cold (no last-seen): record last-seen, return — no eviction.
    - ``reset_sig`` changed OR ``max_entry_id < last_seen`` (cache.db rebuilt
      out-of-process) OR ``max_mutation_seq < last_seen_seq``: full ``clear()``.
      A credit/reset re-shapes a past week's cost; reset events are rare, so a
      conservative full clear is correct and cheap. A max-id / seq regression
      means the ids no longer map to the same rows.
    - ``max_mutation_seq > last_seen_seq`` (#270 §7c — the seq gate, so an
      id-stable in-place finalization with a flat ``max_entry_id`` still
      evicts): evict cached weeks whose ``week_end_at`` is
      ``>= changed_min_timestamp(cache_conn, last_seen_seq)`` — a
      genuinely-changed row (new OR finalized-in-place) could fall inside them
      (F1 late-ingest / #270 in-place). The bound is ``>=``, NOT ``>``, because
      ``_sum_cost_for_range`` / ``iter_entries`` sum an inclusive
      ``[start, end]`` window, so a row whose timestamp lands exactly on
      ``week_end_at`` belongs to that week (Codex-1). Over-eviction is byte-safe
      (forces a recompute). Normally ``wm`` is recent and no closed week drops.

    Idempotent within a tick: after the first call updates last-seen, a later
    call in the same tick sees no delta (``max_mutation_seq == last_seen_seq``,
    ``reset_sig`` unchanged) and no-ops — never re-running the watermark query.

    Connection lifecycle (Codex-4): the ``changed_min_timestamp`` watermark query
    is the only use of ``cache_conn`` and runs only on the
    ``max_mutation_seq > last_seen_seq`` branch; the caller passes a short-lived
    cache connection, opened for that query.
    """
    money_arithmetic_guard()
    _assert_owner()
    ls = _WEEKREF_COST_LAST_SEEN
    if not ls:  # cold
        ls["max_id"] = max_entry_id
        ls["max_seq"] = max_mutation_seq
        ls["reset_sig"] = reset_sig
        return
    if (
        reset_sig != ls["reset_sig"]
        or max_entry_id < ls["max_id"]
        or max_mutation_seq < ls["max_seq"]
    ):
        _WEEKREF_COST_CACHE.clear()  # reset/credit, or cache.db rebuilt
        ls["max_id"] = max_entry_id
        ls["max_seq"] = max_mutation_seq
        ls["reset_sig"] = reset_sig
        return
    if max_mutation_seq > ls["max_seq"]:
        wm = changed_min_timestamp(cache_conn, ls["max_seq"])
        if wm is not None:
            for key in list(_WEEKREF_COST_CACHE):
                # key = (start_iso, end_iso); inclusive [start,end] window, so
                # evict when the week's end >= the earliest changed event time.
                if dt.datetime.fromisoformat(key[1]) >= wm:
                    del _WEEKREF_COST_CACHE[key]
        ls["max_id"] = max_entry_id
        ls["max_seq"] = max_mutation_seq
        ls["reset_sig"] = reset_sig


# === #269 M4 — projects-envelope per-(project, week) incremental cache =======
#
# `_build_projects_envelope` re-iterates all ~190K window entries every warm
# tick, doing a per-entry `_resolve_project_key` + cost + per-(project, week)
# aggregation. At scale that builder DOMINATES the warm rebuild (spec §13). A
# CLOSED week's per-project aggregate is IMMUTABLE, so cache it and recompute
# only the CURRENT week each warm tick (spec §14 Win 2).
#
# Storage (opaque — this module never introspects the aggregate object, keeping
# the "no dashboard/TUI import" design, exactly like `BucketCache`):
# - `_PROJECTS_ENV_WEEK_CACHE`: `{(bucket_path, week_iso) -> agg}` per closed
#   week. The dashboard packs a `(cost_usd, sessions_count, first_seen,
#   last_seen, first_order, first_id, first_key)` record; here it is opaque.
# - `_PROJECTS_ENV_WEEK_TOTALS`: `{week_iso -> total_cost}` cached as its OWN
#   entry-order aggregate (spec §14(a) — never re-summed from project buckets,
#   which would re-associate the float sum). ALSO the "week computed" registry:
#   a week is a cache HIT iff its `week_iso` is present here (an empty computed
#   week is stored with total 0.0 and no bucket rows, so cold empty weeks are
#   not re-queried every tick).
# - `_PROJECTS_ENV_LAST_SEEN`: `{max_id, max_wus_id, sf_sig}` this cache last
#   reconciled against.
#
# Single-writer (sync thread only), immutable values, fresh presentation each
# tick — the Group A / weekref discipline (spec §6, Codex F7).

_PROJECTS_ENV_WEEK_CACHE: dict = _ObservedSnapshotDict()
_PROJECTS_ENV_WEEK_TOTALS: dict = _ObservedSnapshotDict()
_PROJECTS_ENV_LAST_SEEN: dict = _ObservedSnapshotDict()

# #271 M4 (spec §20): the CURRENT-week per-project aggregate is re-folded from
# scratch every warm tick (the closed weeks are already cache-served). This
# single-slot accumulator folds only the new-by-id delta each warm tick,
# byte-identically — the exact Item-1 incremental single-left-fold, but per
# project and simpler (the current-week window `[cw_start, cw_end]` is FIXED, not
# `now`-clamped, so the delta predicate is purely `id > reconciled_max_id`; no
# `last_now` machinery). Single-writer (sync thread only), module state, never
# reachable from a published DataSnapshot (F7 — the snapshot holds the finalized
# buckets, not the running `mut`). The `mut` is opaque here (the dashboard
# packs/unpacks it — same "no dashboard import" discipline as `BucketCache`).
_PROJECTS_ENV_CURRENT: dict = _ObservedSnapshotDict({"state": None})


_PROJECTS_ENV_KEY_SEP = "|"


def projects_env_week_key(week_start, week_end=None):
    """Canonical UTC-ISO identity for one subscription-week INTERVAL.

    #620 S1: the key carries both bounds, not the start alone. This cache was
    structurally seven-day — the start was the whole identity and
    ``reconcile_projects_env_cache`` reconstructed the end as ``start + 7d``
    — which was sound only while a week could not move. Once the Projects
    panel follows real reset instants, an early reset delivered mid-week ends
    a week sooner without moving its start, so a start-keyed entry answers
    with an aggregate folded over a window that no longer exists. Carrying
    the end makes that a MISS, which is the invalidation: the week is
    recomputed over its new interval and re-stored under its new identity.

    ``week_end=None`` means the nominal seven-day week, so every pre-existing
    single-argument caller keeps its exact meaning.

    The dashboard resolves week bounds as aware-UTC datetimes; normalizing to
    UTC before serializing keeps the key stable and parseable back by
    ``projects_env_week_bounds`` (for the watermark compare).
    """
    start = week_start.astimezone(dt.timezone.utc)
    end = (
        start + dt.timedelta(days=7) if week_end is None
        else week_end.astimezone(dt.timezone.utc)
    )
    return f"{start.isoformat()}{_PROJECTS_ENV_KEY_SEP}{end.isoformat()}"


def projects_env_week_bounds(week_iso):
    """Parse a key produced by ``projects_env_week_key`` back to
    ``(start, end)``, or ``None`` when it is not one.

    Returning ``None`` rather than raising is deliberate: the watermark
    eviction below treats an unparseable key as dirty, and over-eviction is
    byte-safe (the week is simply recomputed) while a raised exception on the
    sync thread is not.
    """
    if not isinstance(week_iso, str):
        return None
    start_s, sep, end_s = week_iso.partition(_PROJECTS_ENV_KEY_SEP)
    if not sep:
        return None
    try:
        return (
            dt.datetime.fromisoformat(start_s),
            dt.datetime.fromisoformat(end_s),
        )
    except ValueError:
        return None


def reset_projects_env_state():
    """Clear the projects-envelope week cache + totals + watermark + the
    CURRENT-week accumulator slot (#271 M4).

    Called from the orphan-prune site (a prune deletes ``session_entries``
    possibly WITHOUT lowering ``MAX(id)``, so the reconcile's regression check
    cannot catch it — the explicit clear must) and as a test hook. The
    current-week slot rides this same clear (spec §20): a prune can re-key a
    current-week bucket_path, so it must cold-refold next tick.
    """
    _assert_owner()
    _PROJECTS_ENV_WEEK_CACHE.clear()
    _PROJECTS_ENV_WEEK_TOTALS.clear()
    _PROJECTS_ENV_LAST_SEEN.clear()
    reset_projects_env_current_state()


#: #862 §5.3a: the money arithmetic the cross-build accelerators were filled
#: under (``None`` until the first use). A value folded as a left fold is never
#: served to a build that publishes exact sums, nor the reverse.
_ACCELERATOR_MONEY: dict = {"exact": None}


def money_arithmetic_guard() -> None:
    """Discard every cross-build accelerator (response-preserving, as the
    overflow fallback does) when the caller's money arithmetic
    (``_lib_exact_sum.exact_money``) differs from the one they were filled
    under. A dashboard process builds under one arithmetic, so this fires
    only where one process mixes a build with a CLI-arithmetic caller.

    Every reconcile calls it before it reads or records its last-seen
    watermarks, and every accessor before it reads or writes: a discard at the
    first accessor of a build, after the reconcile, would drop the watermark
    the reconcile just recorded, and the next build would re-record it cold
    and serve a late-ingested closed week stale."""
    import _lib_exact_sum
    exact = _lib_exact_sum.exact_money()
    if _ACCELERATOR_MONEY["exact"] not in (None, exact):
        # The Doctor block carries no money, and the build computes it
        # before its first accessor (#862 §5.5 amendment 5a: before the cut
        # handle opens), so an arithmetic switch must not discard it.
        _clear_snapshot_accelerators(keep_doctor=True)
    _ACCELERATOR_MONEY["exact"] = exact


def reset_projects_env_current_state():
    """Drop the projects-envelope CURRENT-week accumulator slot (#271 §20).

    A standalone hook (mirrors ``reset_group_a_current_state``); also invoked by
    ``reset_projects_env_state`` (prune site + test reset) and by
    ``reconcile_projects_env_cache``'s full-clear branch, so a project-key remap
    / prune / cache.db rebuild cold-refolds the current week the same tick the
    closed-week cache clears.
    """
    _assert_owner()
    _PROJECTS_ENV_CURRENT["state"] = None


def session_files_sig(cache_conn) -> "tuple[int, int]":
    """`(COUNT(*), COALESCE(MAX(rowid), 0))` over ``session_files`` (Codex-M4 P2).

    ``sync_cache`` lazily backfills ``session_files.session_id`` /
    ``project_path`` for OLD entries — moving a closed week's row from
    ``(unknown)`` to a project, or changing a per-week session count — WITHOUT
    advancing ``MAX(session_entries.id)`` / ``MAX(weekly_usage_snapshots.id)``.
    So the envelope cache keys this cheap change-signal and full-clears when it
    moves. Returns ``(0, 0)`` on a missing table (fresh DB) so callers never
    raise.

    #271 §9d rider (tightened by #567): this ``(COUNT(*), MAX(rowid))`` leg
    does NOT by itself catch the in-place ``ON CONFLICT(path) DO UPDATE SET
    project_path = COALESCE(...)`` attribution backfill — that UPDATE preserves
    both values. `_ensure_session_files_row` therefore stamps the joined
    `session_entries` rows with a fresh mutation sequence when it fills either
    identity column. The envelope's mutation-sequence reconcile catches that
    pure metadata move even when no new entry is ingested.
    """
    try:
        row = cache_conn.execute(
            "SELECT COUNT(*), COALESCE(MAX(rowid), 0) FROM session_files"
        ).fetchone()
        return (int(row[0]), int(row[1]))
    except sqlite3.Error:
        return (0, 0)


def projects_env_week_get(week_iso):
    """Return ``(buckets_by_bucket_path, total_cost)`` for a cached week, or
    ``None`` on a miss.

    ``_PROJECTS_ENV_WEEK_TOTALS`` is the presence registry: a week is a HIT iff
    its key is present (an empty computed week is stored with total 0.0 and no
    bucket rows, so it is a HIT with an empty bucket map). The bucket rows are
    reassembled by scanning ``_PROJECTS_ENV_WEEK_CACHE`` for this week's keys —
    the distinct-bucket_path count is small (project count), so the scan is
    cheap.
    """
    money_arithmetic_guard()
    if week_iso not in _PROJECTS_ENV_WEEK_TOTALS:
        return None
    total = _PROJECTS_ENV_WEEK_TOTALS[week_iso]
    by_bp = {
        bp: agg
        for (bp, wk), agg in _PROJECTS_ENV_WEEK_CACHE.items()
        if wk == week_iso
    }
    return by_bp, total


def projects_env_week_put(week_iso, buckets_by_bp, total) -> None:
    """Store one CLOSED week's per-bucket aggregates + entry-order total.

    ``total`` is registered even when ``buckets_by_bp`` is empty, so a
    computed-empty week is a HIT (not a perpetual miss). Values are stored
    as-is (immutable); this never mutates a stored aggregate in place.
    """
    money_arithmetic_guard()
    _assert_owner()
    _PROJECTS_ENV_WEEK_TOTALS[week_iso] = total
    for bp, agg in buckets_by_bp.items():
        _PROJECTS_ENV_WEEK_CACHE[(bp, week_iso)] = agg


def accumulate_projects_current_week(*, week_key, cur_max_id, cur_max_seq,
                                     fetch_all_raw, fetch_delta_rows,
                                     finalize, fold):
    """Single-slot incremental fold of the projects-envelope CURRENT week (#271 §20).

    Returns ``(finalized_buckets, week_total)`` — the exact
    ``_aggregate_projects_week`` public shape — folding only the changed-row delta
    each warm tick instead of re-folding the whole ~12K-entry current week
    (the closed weeks are already cache-served). The dashboard injects the
    fold/finalize/fetch callables so this module keeps no dashboard import
    (the ``BucketCache`` / ``build_cached_group_a`` discipline).

    Injected closures (all capture the current-week window ``[cw_start, cw_end]``
    and the live conn on the dashboard side):
      ``fetch_all_raw() -> (mut_with_sessions_sets, week_total, tail)`` — the
        full-window raw fold (cold seed / fold-order fallback).
      ``fetch_delta_rows(after_seq) -> list[row]`` — rows with
        ``mutation_seq > after_seq`` in the current-week window (#270 §8 re-key),
        already membership/``<synthetic>``-filtered AND sorted
        ``(timestamp_utc, id)``; ``row[0]`` is the ``id``, ``row[1]`` the
        ``timestamp_utc``, so ``rows[0]`` is the minimum genuine current-week entry.
      ``fold(mut, row) -> entry_cost | None`` — the shared ``_fold_projects_entry``
        (byte-identical arithmetic to the cold path).
      ``finalize(mut) -> {bucket_path: agg}`` — the public finalize.

    Simpler than the Group A accumulator (spec §20): the current-week aggregate
    is a pure function of ``(conn, cw_start)`` over the FIXED ``[cw_start, cw_end]``
    window (no moving-``now`` clamp), so there is no ``last_now`` field / empty-
    delta-by-time machinery.

    #270 §8: the delta is re-keyed from ``id > reconciled_max_id`` to
    ``mutation_seq > reconciled_max_seq`` — a strict superset (every insert
    carries a fresh seq monotone with id, so on a pure-insert tick the delta row
    set is byte-identical to today), so an id-stable in-place finalization of a
    current-week row now appears in the delta. But the incremental fold cannot
    un-fold that row's already-folded stale partial: any delta row that is a
    PRE-EXISTING row (``id <= reconciled_max_id``) discards the delta and forces a
    cold refold (checked BEFORE the fold-order gate, so a timestamp-non-decreasing
    finalization that sorts past ``tail`` is still caught). Genuine new inserts
    (``id > reconciled_max_id``) proceed through the unchanged fold-order gate +
    append.

    - **Cold** (``prior is None``, ``label`` changed = Monday rollover / window
      slide, or ``cur_max_id < reconciled_max_id`` = cache.db rebuilt): seed the
      slot from ``fetch_all_raw()``; finalize and return.
    - **Warm**: fetch the ``mutation_seq > reconciled_max_seq`` delta (empty when
      ``cur_max_seq`` did not advance — the fast path, no fetch). **Pre-existing-row
      cold-refold (#270 §8):** any delta ``row`` with ``row[0] <= reconciled_max_id``
      → discard + cold refold. **Fold-order gate:** the delta is ``(ts_iso, id)``-
      sorted, so ``rows[0]`` is the minimum; if it sorts ``(ts_iso, id) <= tail`` a
      late older-timestamp backfill landed mid-week → discard the delta and cold-
      refold (byte-safe; first-row-only is sufficient under the total order).
      ``tail is None`` ⇒ prior folded nothing ⇒ the delta is a pure suffix, so no
      gate. Otherwise ``fold`` each delta row onto ``prior.mut`` in order.
    - ``reconciled_max_id`` / ``reconciled_max_seq`` advance to
      ``cur_max_id`` / ``cur_max_seq`` on EVERY path (cold, empty delta, append,
      fallback). They are the tick's GLOBAL ``MAX(session_entries.id)`` /
      ``MAX(mutation_seq)``, DECOUPLED from ``tail`` (Codex-P2a): a quiet current
      week has a folded-max far below the global max because high ids/seqs land in
      OTHER weeks (recent backfills), so keying the delta on the folded-max would
      re-scan every tick and let the ~63ms floor creep back.

    F7: the running ``mut`` is module state, never reachable from a published
    snapshot — ``finalize`` builds a FRESH bucket map each tick, so mutating
    ``mut`` next tick cannot tear a prior snapshot.
    """
    _assert_owner()
    import _lib_exact_sum
    money_arithmetic_guard()
    prior = _PROJECTS_ENV_CURRENT["state"]
    cold = (
        prior is None
        or prior["label"] != week_key
        or cur_max_id < prior["reconciled_max_id"]
    )
    rows: list = []
    if not cold:
        if cur_max_seq > prior["reconciled_max_seq"]:
            rows = fetch_delta_rows(prior["reconciled_max_seq"])
        # #270 §8: any PRE-EXISTING row (id <= reconciled_max_id) is an id-stable
        # in-place finalization the incremental fold cannot reconcile → cold
        # refold. Checked BEFORE the fold-order gate (a timestamp-non-decreasing
        # finalization sorts PAST tail and would evade that gate).
        if rows and any(r[0] <= prior["reconciled_max_id"] for r in rows):
            cold = True
        # Fold-order gate: rows are (ts_iso, id)-sorted so rows[0] is the
        # minimum; if it sorts <= tail, some genuinely-new row is out of the
        # from-scratch fold order → cold refold. (tail None ⇒ prior folded
        # nothing ⇒ the delta is a pure suffix; never gate against None.)
        elif (
            rows
            and prior["tail"] is not None
            and (rows[0][1], rows[0][0]) <= prior["tail"]
        ):
            cold = True
    if cold:
        note_project_work("currentWeekColdFolds")
        mut, week_total, tail = fetch_all_raw()
        _PROJECTS_ENV_CURRENT["state"] = {
            "label": week_key,
            "mut": mut,
            "week_total": week_total,
            "tail": tail,
            "reconciled_max_id": cur_max_id,
            "reconciled_max_seq": cur_max_seq,
        }
        return finalize(mut), _lib_exact_sum.money_value(week_total)
    # Warm: append the delta onto the running mut in (ts_iso, id) order. The
    # week_total is its OWN entry-order accumulator (never re-summed from the
    # per-bucket costs — spec §14(a) non-association rule).
    mut = prior["mut"]
    week_total = prior["week_total"]
    tail = prior["tail"]
    for row in rows:
        entry_cost = fold(mut, row)
        if entry_cost is None:  # defensive: fetch_delta_rows pre-filters
            continue
        week_total = _lib_exact_sum.money_add(week_total, entry_cost)
        tail = (row[1], row[0])
    prior["week_total"] = week_total
    prior["tail"] = tail
    prior["reconciled_max_id"] = cur_max_id
    prior["reconciled_max_seq"] = cur_max_seq
    return finalize(mut), _lib_exact_sum.money_value(week_total)


def reconcile_projects_env_cache(cache_conn, *, max_entry_id, max_mutation_seq,
                                 max_wus_id, sf_sig):
    """Once-per-non-idle-rebuild invalidation for the projects-envelope cache.

    Driven by ``_tui_build_snapshot`` after the idle-path check, before the
    envelope builder runs, using the dispatch-signature legs (``max_entry_id``,
    ``max_mutation_seq``, ``max_wus_id``) + a ``session_files`` signal
    (``sf_sig``) passed in:

    - Cold (no last-seen): record last-seen, return — no eviction.
    - ``sf_sig`` changed (attribution backfill, Codex-M4 P2) OR
      ``max_entry_id < last_seen`` (cache.db rebuilt) OR
      ``max_mutation_seq < last_seen_seq``: full clear. Conservative but
      byte-safe (recompute). ``max_wus_id`` stays tracked in last-seen
      but is deliberately NOT a full-clear trigger (#271 §9) — a `record-usage`
      write reuses this cost cache; the whole-envelope memo refreshes attribution.
    - ``max_mutation_seq > last_seen_seq`` (#270 §7c — the seq gate, so an
      id-stable in-place finalization with a flat ``max_entry_id`` still evicts):
      evict cached weeks (and their bucket rows + week total) whose
      ``week_end (= parse(week_iso) + 7d)`` is
      ``>= changed_min_timestamp(cache_conn, last_seen_seq)`` — a
      genuinely-changed row could fall inside them (F1 late-ingest / #270
      in-place). The bound is ``>=`` (Codex-1); over-eviction is byte-safe.

    Idempotent within a tick: after the first call updates last-seen, a later
    call with the same signature sees no delta and no-ops (never re-running the
    watermark query). The short-lived ``cache_conn`` is used only for the
    watermark query on the ``max_mutation_seq > last_seen_seq`` branch (Codex-4).
    """
    money_arithmetic_guard()
    _assert_owner()
    ls = _PROJECTS_ENV_LAST_SEEN
    if not ls:  # cold
        ls["max_id"] = max_entry_id
        ls["max_seq"] = max_mutation_seq
        ls["max_wus_id"] = max_wus_id
        ls["sf_sig"] = sf_sig
        return
    if (
        sf_sig != ls["sf_sig"]
        or max_entry_id < ls["max_id"]
        or max_mutation_seq < ls["max_seq"]
    ):
        # NOTE (#271 §9): max_wus_id is deliberately NOT a full-clear trigger. The
        # cached per-(project, week) aggregates are session_entries-only; a WUS
        # bump (a `record-usage` write) changes the attribution denominator,
        # which the whole-envelope memo (_PROJECTS_ENV_MEMO, still keyed on
        # max_wus_id) recomputes fresh on its own miss. Do NOT re-add
        # `max_wus_id != ls["max_wus_id"]` here.
        #
        # #620 S1 amends the REASON, not the decision. A WUS bump can now also
        # move a week BOUNDARY, because the Projects panel follows real reset
        # instants — so the old justification ("a WUS bump changes only the
        # denominator") is no longer true. A full clear is still unnecessary,
        # because the cache identity now carries the interval: a moved
        # boundary produces a different key, which misses and recomputes,
        # while every week whose interval did not move stays a legitimate hit.
        # That is a strictly narrower invalidation than a full clear and is
        # what keeps a `record-usage` write from re-folding twelve weeks.
        _PROJECTS_ENV_WEEK_CACHE.clear()
        _PROJECTS_ENV_WEEK_TOTALS.clear()
        # #271 M4 (spec §20): the current-week accumulator rides the SAME
        # full-clear signals (sf_sig attribution remap / max_entry_id regression)
        # — an sf_sig move can re-key a current-week bucket_path, so cold-refold.
        reset_projects_env_current_state()
        ls["max_id"] = max_entry_id
        ls["max_seq"] = max_mutation_seq
        ls["max_wus_id"] = max_wus_id
        ls["sf_sig"] = sf_sig
        return
    if max_mutation_seq > ls["max_seq"]:
        wm = changed_min_timestamp(cache_conn, ls["max_seq"])
        if wm is not None:
            # #620 S1: the week's real end comes off the key rather than being
            # reconstructed as `start + 7d`, because a drifted reset day makes
            # a genuinely short week and a `+7d` reconstruction would compare
            # the wrong instant. An unparseable key is treated as dirty;
            # over-eviction is byte-safe (the week is recomputed).
            dirty = []
            for wk in list(_PROJECTS_ENV_WEEK_TOTALS):
                bounds = projects_env_week_bounds(wk)
                if bounds is None or bounds[1] >= wm:
                    dirty.append(wk)
            for wk in dirty:
                _PROJECTS_ENV_WEEK_TOTALS.pop(wk, None)
                for key in [k for k in _PROJECTS_ENV_WEEK_CACHE if k[1] == wk]:
                    del _PROJECTS_ENV_WEEK_CACHE[key]
        ls["max_id"] = max_entry_id
        ls["max_seq"] = max_mutation_seq
        ls["max_wus_id"] = max_wus_id
        ls["sf_sig"] = sf_sig


def evict_projects_env_weeks_for_buckets(buckets) -> int:
    """Evict every cached CLOSED week holding a bucket in ``buckets`` (#1059).

    A week is evicted whole: all of its ``(bucket_path, week_iso)`` rows AND
    its ``_PROJECTS_ENV_WEEK_TOTALS`` entry. The totals dictionary is the hit
    registry (``projects_env_week_get``), so deleting the affected bucket rows
    alone would leave a HIT that silently lacks those rows. Weeks that hold no
    affected bucket, and ``_PROJECTS_ENV_LAST_SEEN``, are untouched, so an
    unaffected week stays a hit. Returns the number of weeks evicted.
    """
    _assert_owner()
    affected = frozenset(buckets)
    weeks = {wk for (bp, wk) in _PROJECTS_ENV_WEEK_CACHE if bp in affected}
    for wk in weeks:
        _PROJECTS_ENV_WEEK_TOTALS.pop(wk, None)
        for key in [k for k in _PROJECTS_ENV_WEEK_CACHE if k[1] == wk]:
            del _PROJECTS_ENV_WEEK_CACHE[key]
    return len(weeks)


def reset_projects_env_current_if_holds(buckets) -> bool:
    """Reset the CURRENT-week slot iff its retained ``mut`` has a key in
    ``buckets`` (#1059); return whether it did. The slot's ``mut`` is keyed by
    ``bucket_path`` (the dashboard's ``_fold_projects_entry`` shape), which is
    the one fact this module reads from it."""
    _assert_owner()
    state = _PROJECTS_ENV_CURRENT["state"]
    if not isinstance(state, dict):
        return False
    mut = state.get("mut")
    if not isinstance(mut, dict) or not any(bp in mut for bp in buckets):
        return False
    reset_projects_env_current_state()
    return True


# === #1059 — warm project regrouping: observation registry + cadence sweep ===
#
# Every warm consumer keeps its own resolver memo with today's semantics (so
# labels and `first_key` values never change on an unchanged filesystem). In
# owner builds those memos are `ObservedProjectMemo`s, which report each raw
# spelling's resolutions to the owner-held registry below. The registry keeps
# the SET of identities observed per spelling since the last successful sweep:
# a consumer can resolve a spelling under an intermediate identity between two
# sweeps and retain the result, and the filesystem can then move on or return,
# so comparing only the first or the latest observation would miss retained
# state. A cadence-gated sweep re-resolves every registered spelling with one
# fresh plain memo; a spelling flips when its set holds any identity other than
# the fresh one. The orchestration (`bin/_cctally_tui.py::
# _tui_revalidate_project_identities`) invalidates exactly the state built from
# the stale buckets and bumps the generation once.
#
# `_PROJECT_IDENTITY_STATE` is deliberately a PLAIN dict, not an
# `_ObservedSnapshotDict`, and is never one of `_snapshot_accelerator_roots`:
# filesystem identity does not depend on database contents, so neither memory
# enforcement, nor the orphan-prune site, nor a cold or accounting reset may
# clear it — observation coverage never shrinks. Its size is O(distinct
# spellings the process resolves in owner builds) and it is reported
# separately (`project_identity_stats`), never under the accelerator budget.
# The resolver and the clock are injected, keeping this module free of
# dashboard imports.

#: The revalidation interval (operator decision Q-OP1): a change is detected
#: within about 70 s at the default 10 s sync interval.
PROJECT_IDENTITY_SWEEP_INTERVAL_S: float = 60.0
_PROJECT_IDENTITY_RING_CAPACITY = 64
_PROJECT_IDENTITY_FAILURES = (OSError, RuntimeError, ValueError)

_PROJECT_IDENTITY_STATE: dict = {
    "observed": {},
    "next_due": None,
    "regroup_generation": None,
    "codex_requalify_all": False,
    "codex_requalify_sets": 0,
}
_PROJECT_IDENTITY_STATS_LOCK = threading.Lock()


def _new_project_identity_stats() -> dict:
    return {
        "sweepAttempts": 0,
        "sweepSuccesses": 0,
        "sweepFailures": 0,
        "spellingsVisited": 0,
        "flips": 0,
        "flipBatches": 0,
        "retryBumps": 0,
        "lastSweepMs": 0.0,
        "totalSweepMs": 0.0,
    }


_PROJECT_IDENTITY_STATS: dict = _new_project_identity_stats()
_PROJECT_IDENTITY_RECENT: "collections.deque[dict]" = collections.deque(
    maxlen=_PROJECT_IDENTITY_RING_CAPACITY)
#: Never rewound, not even by the test reset: a sweep record's `id` names one
#: attempt for the life of the process.
_PROJECT_IDENTITY_SWEEP_IDS = itertools.count(1)


def project_identity_fields(key) -> tuple:
    """The compared identity of a resolved ``ProjectKey``.

    ``display_key`` is excluded: it depends on the order in which one memo saw
    aliases of a directory and carries no filesystem information beyond
    ``bucket_path`` and ``git_root``. ``ProjectKey`` equality is never used,
    because it compares ``bucket_path`` only and would miss a same-bucket
    metadata change (a ``git init`` in a no-git directory).
    """
    return (
        key.bucket_path,
        key.git_root,
        bool(key.is_unknown),
        bool(key.is_no_git),
    )


def _record_project_observation(spelling: str, key) -> None:
    _assert_owner()
    fields = project_identity_fields(key)
    observed = _PROJECT_IDENTITY_STATE["observed"]
    seen = observed.get(spelling)
    if seen is None:
        observed[spelling] = {fields}
    else:
        seen.add(fields)


class ObservedProjectMemo(dict):
    """A resolver memo that reports every raw-spelling resolution (#1059).

    ``_resolve_project_key`` writes its memo only by subscript assignment, so
    overriding ``__setitem__`` sees every write without a resolver change.
    Only ``("raw", spelling)`` keys are recorded; the normalized string keys
    are the resolver's internal entries. Reads behave exactly like a plain
    dict, so a consumer's labels are the ones its own memo would produce.
    """

    def __setitem__(self, key, value):
        super().__setitem__(key, value)
        if (
            isinstance(key, tuple)
            and len(key) == 2
            and key[0] == "raw"
            and isinstance(key[1], str)
        ):
            _record_project_observation(key[1], value)


def observing_project_memo(initial=None) -> ObservedProjectMemo:
    """A new observing memo, copied from ``initial`` when given.

    Owner-asserted: only an owner build may feed the registry. Copying never
    calls ``__setitem__``, and every copied raw entry was recorded when it was
    first written by the memo it came from.
    """
    if _route_codex_state() is not None:
        # #862 FIX5: a route's resolutions never feed the owner's registry.
        return {} if initial is None else dict(initial)
    _assert_owner()
    if initial is None:
        return ObservedProjectMemo()
    return ObservedProjectMemo(initial)


@dataclass(frozen=True)
class ProjectIdentityFlip:
    """One spelling whose observed identities differ from its fresh one."""

    spelling: str
    stale: frozenset
    fresh: tuple


@dataclass(frozen=True)
class ProjectIdentitySweep:
    """The result of one successful due sweep (possibly with no flips)."""

    flips: tuple

    @property
    def old_buckets(self) -> frozenset:
        """The ``bucket_path`` of every stale identity of every flip."""
        return frozenset(
            stale[0] for flip in self.flips for stale in flip.stale)


def _note_project_identity_sweep(*, ms: float, spellings: int, flips: int,
                                 ok: bool) -> None:
    with _PROJECT_IDENTITY_STATS_LOCK:
        stats = _PROJECT_IDENTITY_STATS
        stats["sweepAttempts"] += 1
        stats["sweepSuccesses" if ok else "sweepFailures"] += 1
        stats["spellingsVisited"] += int(spellings)
        stats["flips"] += int(flips)
        if ok and flips:
            stats["flipBatches"] += 1
        stats["lastSweepMs"] = float(ms)
        stats["totalSweepMs"] += float(ms)
        _PROJECT_IDENTITY_RECENT.append({
            "id": next(_PROJECT_IDENTITY_SWEEP_IDS),
            "at": dt.datetime.now(dt.timezone.utc).isoformat(),
            "ms": float(ms),
            "spellings": int(spellings),
            "flips": int(flips),
            "outcome": "ok" if ok else "failed",
            "retryBump": False,
        })


def revalidate_project_identities(
    *,
    resolve: "Callable[[str, str, dict], object]",
    now_monotonic: float,
    interval: float = PROJECT_IDENTITY_SWEEP_INTERVAL_S,
) -> "ProjectIdentitySweep | None":
    """Run the cadence-gated identity sweep when it is due.

    Not due (or the very first call, which only arms the deadline): ``None``.
    Due: every registered spelling is re-resolved through
    ``resolve(spelling, "git-root", fresh)`` with ONE fresh plain dictionary
    (alias sharing inside it cannot change a compared field, because all of
    them derive from the normalized path). On success each spelling's set is
    replaced by ``{fresh}``, the deadline moves to ``now + interval``, and the
    sweep is returned with every spelling whose set held another identity. A
    failed resolution (``OSError`` / ``RuntimeError`` / ``ValueError``) keeps
    the registry AND the deadline, so the next build retries, and returns
    ``None``.
    """
    _assert_owner()
    state = _PROJECT_IDENTITY_STATE
    next_due = state["next_due"]
    if next_due is None:
        state["next_due"] = now_monotonic + interval
        return None
    if now_monotonic < next_due:
        return None
    observed = state["observed"]
    spellings = sorted(observed)
    fresh_memo: dict = {}
    fresh: dict = {}
    started = time.perf_counter()
    try:
        for spelling in spellings:
            fresh[spelling] = project_identity_fields(
                resolve(spelling, "git-root", fresh_memo))
    except _PROJECT_IDENTITY_FAILURES:
        _note_project_identity_sweep(
            ms=(time.perf_counter() - started) * 1000.0,
            spellings=len(fresh), flips=0, ok=False)
        return None
    flips = []
    for spelling in spellings:
        now_fields = fresh[spelling]
        stale = frozenset(
            fields for fields in observed[spelling] if fields != now_fields)
        if stale:
            flips.append(ProjectIdentityFlip(spelling, stale, now_fields))
    state["observed"] = {
        spelling: {fields} for spelling, fields in fresh.items()}
    state["next_due"] = now_monotonic + interval
    _note_project_identity_sweep(
        ms=(time.perf_counter() - started) * 1000.0,
        spellings=len(spellings), flips=len(flips), ok=True)
    return ProjectIdentitySweep(tuple(flips))


def restore_project_identity_flips(sweep: ProjectIdentitySweep) -> None:
    """Put a sweep's stale identities back after its flip steps failed.

    A successful sweep replaces every set with ``{fresh}`` before the caller
    applies the flips; if one of those steps raises, nothing else remembers
    the stale identity and the next sweep would see no flip. Unioning each
    flip's ``stale`` set back into its spelling's set makes the next due
    sweep detect the same flip again. The deadline is untouched, so the retry
    happens at the next interval rather than on every build, and the sweep's
    counters and ring record keep describing the sweep as it ran.
    """
    _assert_owner()
    observed = _PROJECT_IDENTITY_STATE["observed"]
    for flip in sweep.flips:
        observed.setdefault(flip.spelling, set()).update(flip.stale)


def mark_project_regroup_pending(generation: int) -> None:
    """Record ``generation`` as the pending regroup generation ``G``."""
    _assert_owner()
    _PROJECT_IDENTITY_STATE["regroup_generation"] = int(generation)


def project_regroup_pending() -> "int | None":
    """The pending regroup generation, or ``None`` when nothing is pending."""
    return _PROJECT_IDENTITY_STATE["regroup_generation"]


def acknowledge_project_regroup() -> None:
    """Clear the pending regroup generation once a build republished it."""
    _assert_owner()
    _PROJECT_IDENTITY_STATE["regroup_generation"] = None


def note_project_identity_retry_bump() -> None:
    """Count one cadence retry bump and mark it on the latest sweep record."""
    with _PROJECT_IDENTITY_STATS_LOCK:
        _PROJECT_IDENTITY_STATS["retryBumps"] += 1
        if _PROJECT_IDENTITY_RECENT:
            _PROJECT_IDENTITY_RECENT[-1]["retryBump"] = True


def project_identity_stats() -> dict:
    """The ``projectIdentity`` diagnostic block (spec section 7)."""
    with _PROJECT_IDENTITY_STATS_LOCK:
        stats = dict(_PROJECT_IDENTITY_STATS)
        recent = [dict(record) for record in _PROJECT_IDENTITY_RECENT]
    state = _PROJECT_IDENTITY_STATE
    regroup = state["regroup_generation"]
    forced = _CODEX_ACCOUNTING_CACHE_STATE.get("forced_paths") or ()
    return {
        "sweepAttempts": int(stats["sweepAttempts"]),
        "sweepSuccesses": int(stats["sweepSuccesses"]),
        "sweepFailures": int(stats["sweepFailures"]),
        "spellingsVisited": int(stats["spellingsVisited"]),
        "flips": int(stats["flips"]),
        "flipBatches": int(stats["flipBatches"]),
        "retryBumps": int(stats["retryBumps"]),
        "lastSweepMs": float(stats["lastSweepMs"]),
        "totalSweepMs": float(stats["totalSweepMs"]),
        "observedSpellings": len(state["observed"]),
        "regroupGeneration": None if regroup is None else int(regroup),
        "forcedCodexPathsPending": len(forced),
        "codexRequalifyAll": bool(state["codex_requalify_all"]),
        "recentSweeps": recent,
    }


def reset_project_identity_state() -> None:
    """Drop the registry, deadline, markers and counters (test hook only).

    Not owner-asserted, so the per-test autouse reset works even after an
    earlier test armed the owner on a thread that has since exited.
    """
    _PROJECT_IDENTITY_STATE["observed"] = {}
    _PROJECT_IDENTITY_STATE["next_due"] = None
    _PROJECT_IDENTITY_STATE["regroup_generation"] = None
    _PROJECT_IDENTITY_STATE["codex_requalify_all"] = False
    with _PROJECT_IDENTITY_STATS_LOCK:
        _PROJECT_IDENTITY_STATS.clear()
        _PROJECT_IDENTITY_STATS.update(_new_project_identity_stats())
        _PROJECT_IDENTITY_RECENT.clear()


# === #272 — cache-report per-day cache =====================================
#
# A per-day cache in front of the dashboard's `build_cache_report_snapshot`
# warm-tick leg. Each closed day's raw aggregate + per-project partials is
# an immutable `CachedCacheReportDay` (bin/_lib_cache_report.py §5); the
# reconcile below invalidates it on the #270/#271 `mutation_seq` / `max_id`
# / `reset_sig` / `sf_sig` / display-tz signals, mirroring
# `reconcile_weekref_cache` + the projects-env `session_files_sig` leg.

_CACHE_REPORT_DAY_CACHE: dict = _ObservedSnapshotDict()
_CACHE_REPORT_LAST_SEEN: dict = _ObservedSnapshotDict()


# #684: one admission owner for every cross-build accelerator in this module.
# The opaque last-published snapshot is deliberately not in this set: it is the
# product state shared with the SSE hub, not an accelerator, and counting it
# here would double-count the same object.  All historical bucket/session/
# accounting/doctor caches and their invalidation watermarks are included.
_SNAPSHOT_ACCELERATOR_MAX_BYTES = 384 * 1024 * 1024
_SNAPSHOT_ACCELERATOR_MAX_ENTRIES = 500_000
_SNAPSHOT_ACCELERATOR_STATS_LOCK = threading.Lock()
_SNAPSHOT_ACCELERATOR_ESTIMATED_BYTES = 0
_SNAPSHOT_ACCELERATOR_ENTRY_COUNT = 0
_SNAPSHOT_ACCELERATOR_EVICTIONS = 0
_SNAPSHOT_ACCELERATOR_FALLBACKS = 0
_SNAPSHOT_ACCELERATOR_MEASUREMENT_ERRORS = 0
_SNAPSHOT_ACCELERATOR_MEASURED_GENERATION = -1
_SNAPSHOT_ACCELERATOR_LAST_MEASURED_MONOTONIC = 0.0
_SNAPSHOT_ACCELERATOR_REMEASURE_SECONDS = 300.0
_SNAPSHOT_MEMORY_COMPLETION_LOCK = None


class _SnapshotMemoryWorker:
    """One cooperative latest-generation retained-size walk."""

    def __init__(self) -> None:
        self._condition = threading.Condition()
        self._pending: tuple[int, tuple[dict, ...], int] | None = None
        self._result: tuple[int, int | None, str | None] | None = None
        self._latest_generation = -1
        self._active_generation: int | None = None
        self._stop = False
        self._thread: threading.Thread | None = None
        self._duty_wall = 0.0
        self._duty_cpu = 0.0

    def submit(
        self, generation: int, roots: tuple[dict, ...], entry_count: int,
    ) -> None:
        with self._condition:
            if self._stop:
                return
            self._latest_generation = int(generation)
            self._pending = (int(generation), roots, int(entry_count))
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(
                    target=self._run,
                    name="cctally-snapshot-memory",
                    daemon=True,
                )
                self._thread.start()
            self._condition.notify()

    def take_result(self) -> tuple[int, int | None, str | None] | None:
        with self._condition:
            result = self._result
            self._result = None
            return result

    def _cooperate(self) -> bool:
        with self._condition:
            cancelled = (
                self._stop
                or self._active_generation != self._latest_generation
            )
        if cancelled:
            return True
        cpu_elapsed = time.thread_time() - self._duty_cpu
        wall_elapsed = time.monotonic() - self._duty_wall
        delay = (cpu_elapsed / RETAINED_SIZE_WORKER_DUTY) - wall_elapsed
        if delay > 0:
            time.sleep(min(delay, 0.01))
        with self._condition:
            return (
                self._stop
                or self._active_generation != self._latest_generation
            )

    def _run(self) -> None:
        while True:
            with self._condition:
                while self._pending is None and not self._stop:
                    self._condition.wait()
                if self._stop:
                    return
                generation, roots, entry_count = self._pending
                self._pending = None
                self._active_generation = generation
            estimated: int | None = None
            error: str | None = None
            try:
                while not RETAINED_SIZE_WORK_LOCK.acquire(timeout=0.05):
                    if self._cooperate():
                        raise RetainedSizeCancelled()
                try:
                    self._duty_wall = time.monotonic()
                    self._duty_cpu = time.thread_time()
                    estimated = retained_size_bytes(
                        roots,
                        stop_after=_SNAPSHOT_ACCELERATOR_MAX_BYTES,
                        cancelled=self._cooperate,
                    )
                finally:
                    RETAINED_SIZE_WORK_LOCK.release()
            except RetainedSizeCancelled:
                continue
            except Exception as exc:  # noqa: BLE001 - keep the sole worker alive
                error = f"{type(exc).__name__}: {exc}"
            finally:
                roots = ()
            published = (
                error is None
                and estimated is not None
                and _publish_snapshot_measurement(
                    generation, int(estimated), entry_count)
            )
            enforced = False
            completion_lock = _SNAPSHOT_MEMORY_COMPLETION_LOCK
            if not published and completion_lock is not None:
                with completion_lock:
                    previous_owner = _OWNER_THREAD_IDENT
                    mark_owner_thread()
                    try:
                        enforced = _enforce_snapshot_unsafe_completion(
                            generation,
                            None if estimated is None else int(estimated),
                            error,
                        )
                    finally:
                        _restore_owner_thread(previous_owner)
            with self._condition:
                self._active_generation = None
                if (
                    not published and not enforced
                    and not self._stop
                    and generation == self._latest_generation
                ):
                    self._result = (
                        generation,
                        None if estimated is None else int(estimated),
                        error,
                    )

    def shutdown(self) -> bool:
        with self._condition:
            self._stop = True
            self._pending = None
            thread = self._thread
            self._condition.notify_all()
        if thread is not None:
            thread.join(timeout=1.0)
        return thread is None or not thread.is_alive()

    def is_alive(self) -> bool:
        with self._condition:
            return self._thread is not None and self._thread.is_alive()


_SNAPSHOT_MEMORY_WORKER = _SnapshotMemoryWorker()


def set_snapshot_memory_completion_lock(lock) -> None:
    """Bind unsafe verifier completions to the dashboard publisher lock."""
    global _SNAPSHOT_MEMORY_COMPLETION_LOCK
    _SNAPSHOT_MEMORY_COMPLETION_LOCK = lock


def _enforce_snapshot_unsafe_completion(
    generation: int, estimated: int | None, error: str | None,
) -> bool:
    """Evict a current over-cap/error result without awaiting another tick."""
    if error is None and (
        estimated is None or estimated <= _SNAPSHOT_ACCELERATOR_MAX_BYTES
    ):
        return False
    with _SNAPSHOT_ACCELERATOR_DIRTY_LOCK:
        if (
            _SNAPSHOT_ACCELERATOR_DIRTY
            or generation != _SNAPSHOT_ACCELERATOR_GENERATION
        ):
            return False
    entry_count = _snapshot_accelerator_entry_count()
    global _SNAPSHOT_ACCELERATOR_ESTIMATED_BYTES
    global _SNAPSHOT_ACCELERATOR_ENTRY_COUNT
    global _SNAPSHOT_ACCELERATOR_EVICTIONS
    global _SNAPSHOT_ACCELERATOR_FALLBACKS
    global _SNAPSHOT_ACCELERATOR_MEASUREMENT_ERRORS
    with _SNAPSHOT_ACCELERATOR_STATS_LOCK:
        _clear_snapshot_accelerators()
        _SNAPSHOT_ACCELERATOR_EVICTIONS += entry_count
        _SNAPSHOT_ACCELERATOR_FALLBACKS += 1
        if error is not None:
            _SNAPSHOT_ACCELERATOR_MEASUREMENT_ERRORS += 1
        _SNAPSHOT_ACCELERATOR_ESTIMATED_BYTES = 0
        _SNAPSHOT_ACCELERATOR_ENTRY_COUNT = _snapshot_accelerator_entry_count()
    return True


def _publish_snapshot_measurement(
    generation: int, estimated: int, entry_count: int,
) -> bool:
    """Publish a safe under-cap result immediately, between publisher ticks."""
    if estimated > _SNAPSHOT_ACCELERATOR_MAX_BYTES:
        return False
    with _SNAPSHOT_ACCELERATOR_DIRTY_LOCK:
        if (
            _SNAPSHOT_ACCELERATOR_DIRTY
            or generation != _SNAPSHOT_ACCELERATOR_GENERATION
        ):
            return False
    global _SNAPSHOT_ACCELERATOR_ESTIMATED_BYTES
    global _SNAPSHOT_ACCELERATOR_ENTRY_COUNT
    global _SNAPSHOT_ACCELERATOR_MEASURED_GENERATION
    global _SNAPSHOT_ACCELERATOR_LAST_MEASURED_MONOTONIC
    with _SNAPSHOT_ACCELERATOR_STATS_LOCK:
        _SNAPSHOT_ACCELERATOR_ESTIMATED_BYTES = int(estimated)
        _SNAPSHOT_ACCELERATOR_ENTRY_COUNT = int(entry_count)
        _SNAPSHOT_ACCELERATOR_MEASURED_GENERATION = int(generation)
        _SNAPSHOT_ACCELERATOR_LAST_MEASURED_MONOTONIC = time.monotonic()
    return True


def _snapshot_accelerator_roots() -> tuple[object, ...]:
    """Every cross-build retained accelerator, in one drift-resistant list."""
    return (
        _GROUP_A_CACHE._store,
        _GROUP_A_LAST_SEEN,
        _GROUP_A_CURRENT,
        _SESSION_CACHE._store,
        _SESSION_LAST_SEEN,
        _CODEX_ACCOUNTING_CACHE_STATE,
        _DOCTOR_MEMO,
        _WEEKREF_COST_CACHE,
        _WEEKREF_COST_LAST_SEEN,
        _PROJECTS_ENV_WEEK_CACHE,
        _PROJECTS_ENV_WEEK_TOTALS,
        _PROJECTS_ENV_LAST_SEEN,
        _PROJECTS_ENV_CURRENT,
        _CACHE_REPORT_DAY_CACHE,
        _CACHE_REPORT_LAST_SEEN,
    )


def _snapshot_accelerator_entry_count() -> int:
    return sum(len(root) for root in _snapshot_accelerator_roots())


def _clear_snapshot_accelerators(*, keep_doctor: bool = False) -> None:
    """Response-preserving overflow fallback: the next tick recomputes cold.
    ``keep_doctor``: keep the Doctor memo (an arithmetic switch, which changes
    no value that carries no money)."""
    # #1059 §6.4: eviction discards the Codex population too; pending forced
    # paths survive it as the requalify-all marker.
    _collapse_codex_forced_paths()
    for root in _snapshot_accelerator_roots():
        if keep_doctor and root is _DOCTOR_MEMO:
            continue
        root.clear()
    # Preserve the single-slot mapping shape expected by its callers.
    _PROJECTS_ENV_CURRENT["state"] = None


def enforce_snapshot_accelerator_bounds(*, data_version: str) -> None:
    """Admit the completed accelerator estate or discard it as one unit.

    Called after a complete source build, when the just-built public snapshot
    no longer depends on these mutable stores.  Overflow therefore changes only
    next-tick reuse, never the response that triggered admission.
    """
    _assert_owner()
    del data_version  # mutation generations, not render identity, own admission
    entry_count = _snapshot_accelerator_entry_count()
    global _SNAPSHOT_ACCELERATOR_ESTIMATED_BYTES
    global _SNAPSHOT_ACCELERATOR_ENTRY_COUNT
    global _SNAPSHOT_ACCELERATOR_EVICTIONS
    global _SNAPSHOT_ACCELERATOR_FALLBACKS
    global _SNAPSHOT_ACCELERATOR_MEASUREMENT_ERRORS
    global _SNAPSHOT_ACCELERATOR_GENERATION
    global _SNAPSHOT_ACCELERATOR_MEASURED_GENERATION
    global _SNAPSHOT_ACCELERATOR_LAST_MEASURED_MONOTONIC
    completed = _SNAPSHOT_MEMORY_WORKER.take_result()
    with _SNAPSHOT_ACCELERATOR_STATS_LOCK:
        last_measured = _SNAPSHOT_ACCELERATOR_LAST_MEASURED_MONOTONIC
        last_measured_generation = _SNAPSHOT_ACCELERATOR_MEASURED_GENERATION
    if (
        last_measured > 0
        and last_measured_generation == _SNAPSHOT_ACCELERATOR_GENERATION
        and time.monotonic() - last_measured
        >= _SNAPSHOT_ACCELERATOR_REMEASURE_SECONDS
    ):
        _mark_snapshot_accelerators_dirty()
    with _SNAPSHOT_ACCELERATOR_DIRTY_LOCK:
        current_generation = int(_SNAPSHOT_ACCELERATOR_GENERATION)
        currently_dirty = bool(_SNAPSHOT_ACCELERATOR_DIRTY)
    with _SNAPSHOT_ACCELERATOR_STATS_LOCK:
        measured = (
            None if completed is None or completed[1] is None
            else int(completed[1])
        )
        measured_generation = -1 if completed is None else int(completed[0])
        measurement_error = None if completed is None else completed[2]
        result_is_current = (
            measured_generation == current_generation and not currently_dirty)

        if entry_count > _SNAPSHOT_ACCELERATOR_MAX_ENTRIES:
            _clear_snapshot_accelerators()
            _SNAPSHOT_ACCELERATOR_EVICTIONS += entry_count
            _SNAPSHOT_ACCELERATOR_FALLBACKS += 1
            _SNAPSHOT_ACCELERATOR_ESTIMATED_BYTES = 0
            _SNAPSHOT_ACCELERATOR_ENTRY_COUNT = _snapshot_accelerator_entry_count()
        elif result_is_current and measurement_error is not None:
            _clear_snapshot_accelerators()
            _SNAPSHOT_ACCELERATOR_EVICTIONS += entry_count
            _SNAPSHOT_ACCELERATOR_FALLBACKS += 1
            _SNAPSHOT_ACCELERATOR_MEASUREMENT_ERRORS += 1
            _SNAPSHOT_ACCELERATOR_ESTIMATED_BYTES = 0
            _SNAPSHOT_ACCELERATOR_ENTRY_COUNT = _snapshot_accelerator_entry_count()
        elif (
            result_is_current
            and measured is not None
            and measured > _SNAPSHOT_ACCELERATOR_MAX_BYTES
        ):
            _clear_snapshot_accelerators()
            _SNAPSHOT_ACCELERATOR_EVICTIONS += entry_count
            _SNAPSHOT_ACCELERATOR_FALLBACKS += 1
            _SNAPSHOT_ACCELERATOR_ESTIMATED_BYTES = 0
            _SNAPSHOT_ACCELERATOR_ENTRY_COUNT = _snapshot_accelerator_entry_count()
        elif result_is_current and measured is not None:
            _SNAPSHOT_ACCELERATOR_ESTIMATED_BYTES = measured
            _SNAPSHOT_ACCELERATOR_ENTRY_COUNT = int(entry_count)
            _SNAPSHOT_ACCELERATOR_MEASURED_GENERATION = measured_generation
            _SNAPSHOT_ACCELERATOR_LAST_MEASURED_MONOTONIC = time.monotonic()
        else:
            _SNAPSHOT_ACCELERATOR_ENTRY_COUNT = int(entry_count)

    generation = _take_snapshot_accelerator_dirty()
    if generation is not None:
        measured_entry_count = _snapshot_accelerator_entry_count()
        _SNAPSHOT_MEMORY_WORKER.submit(
            generation,
            tuple(dict(root) for root in _snapshot_accelerator_roots()),
            measured_entry_count,
        )


def snapshot_accelerator_memory_stats():
    """Safe numeric diagnostics for the complete snapshot accelerator owner."""
    with _SNAPSHOT_ACCELERATOR_STATS_LOCK:
        return {
            "estimatedBytes": int(_SNAPSHOT_ACCELERATOR_ESTIMATED_BYTES),
            "maxBytes": int(_SNAPSHOT_ACCELERATOR_MAX_BYTES),
            "entryCount": int(_SNAPSHOT_ACCELERATOR_ENTRY_COUNT),
            "maxEntries": int(_SNAPSHOT_ACCELERATOR_MAX_ENTRIES),
            "evictionCount": int(_SNAPSHOT_ACCELERATOR_EVICTIONS),
            "fallbackCount": int(_SNAPSHOT_ACCELERATOR_FALLBACKS),
            "measurementErrorCount": int(
                _SNAPSHOT_ACCELERATOR_MEASUREMENT_ERRORS),
            "measuredGeneration": int(
                _SNAPSHOT_ACCELERATOR_MEASURED_GENERATION),
            "currentGeneration": int(_SNAPSHOT_ACCELERATOR_GENERATION),
            "measurementPending": int(
                _SNAPSHOT_ACCELERATOR_MEASURED_GENERATION
                != _SNAPSHOT_ACCELERATOR_GENERATION
            ),
            "workerAlive": int(
                getattr(_SNAPSHOT_MEMORY_WORKER, "is_alive", lambda: False)()
            ),
        }


def shutdown_snapshot_memory_worker() -> None:
    """Cancel and join retained-size traversal before replacing its owner."""
    global _SNAPSHOT_MEMORY_WORKER
    worker = _SNAPSHOT_MEMORY_WORKER
    if not worker.shutdown():
        raise RuntimeError("snapshot memory verifier did not stop")
    _SNAPSHOT_MEMORY_WORKER = _SnapshotMemoryWorker()


def reset_cache_report_state():
    """Clear the cache-report per-day cache + its watermark (full invalidation).

    Called from the orphan-prune site (a prune can delete ``session_entries``
    WITHOUT lowering ``MAX(id)`` / advancing ``mutation_seq``, which the
    reconcile's regression check cannot catch — the explicit clear must) and
    as a test hook. Mirrors ``reset_projects_env_state``.
    """
    _assert_owner()
    _CACHE_REPORT_DAY_CACHE.clear()
    _CACHE_REPORT_LAST_SEEN.clear()


def cache_report_day_get(date_key):
    """Return the cached ``CachedCacheReportDay`` for ``date_key``, or ``None``."""
    return _CACHE_REPORT_DAY_CACHE.get(date_key)


def cache_report_day_store(date_key, value) -> None:
    """Store one CLOSED day's immutable ``CachedCacheReportDay`` (never mutated)."""
    _assert_owner()
    _CACHE_REPORT_DAY_CACHE[date_key] = value


def cache_report_day_evict_before(oldest_key) -> None:
    """Drop cached days strictly older than ``oldest_key`` — the window-rolloff
    tail (#275).

    ``reconcile_cache_report_cache`` only evicts CLOSED days that CHANGED (``>=``
    the seq-gated change watermark); a day that simply rolls off the trailing edge
    of the ``[since, now]`` window is never touched by it and would linger in the
    module dict until a reset / tz-change / ``sf_sig`` / regression full-clear or
    ``reset_cache_report_state()``. On a long-uptime dashboard that accretes ~1
    frozen ``CachedCacheReportDay`` per day. ``build_cache_report_snapshot`` calls
    this on its rare cold/rollover store tick with the window's oldest still-needed
    closed date, keeping the dict bounded to the live window. Over-eviction is
    byte-safe (a re-needed day just re-populates on the next cold tick), so the
    predicate is a plain lexical ``<`` on the ``YYYY-MM-DD`` keys.
    """
    _assert_owner()
    for date_key in [d for d in _CACHE_REPORT_DAY_CACHE if d < oldest_key]:
        del _CACHE_REPORT_DAY_CACHE[date_key]


def reconcile_cache_report_cache(
    cache_conn, *, max_entry_id, max_mutation_seq, reset_sig, sf_sig, bucket_tz,
    tz_key,
):
    """Once-per-non-idle-rebuild invalidation for the cache-report cache (#272 §5).

    The canonical four-step shape (mirrors ``reconcile_weekref_cache``,
    plus the projects-env cache's
    ``session_files_sig`` leg and a display-tz leg):

    1. **Cold** (empty last-seen) → record
       ``{max_id, max_seq, reset_sig, sf_sig, tz_key}``, return, no eviction.
    2. **Full-clear** on any of: ``reset_sig`` changed, ``sf_sig`` changed
       (Codex-1 — lazy ``session_files.project_path`` backfill can re-attribute
       a CLOSED day's by_project rows with no ``session_entries`` / seq change).
       INHERITED LIMITATION (accepted; matches the projects-env cache, same
       ``sf_sig`` leg): ``sf_sig`` is ``(COUNT(*), MAX(rowid))``, so an in-place
       ``ON CONFLICT(path) DO UPDATE SET project_path = COALESCE(...)`` backfill
       (rowid + count both stable — the actual lazy-backfill shape) does NOT
       move it. Such an UPDATE is only watermark-covered via the co-ingested new
       ``session_entries`` rows, which carry the NEW day — so the seq-gated
       eviction reaches only ``>= that day`` and a re-attributed CLOSED day can
       stale-serve ``(unknown)`` until it rolls out of the window (or a reset
       full-clears). A framework-wide fix belongs with the shared ``sf_sig``
       leg, not #272.
       ``tz_key`` changed (a display-tz change shifts every calendar-day
       boundary → all cached day keys invalid), ``max_entry_id`` regressed, or
       ``max_mutation_seq`` regressed (cache.db rebuilt out-of-process) →
       ``clear()``, update last-seen, return.
    3. **Seq-gated eviction** (``max_mutation_seq > last_seen_seq`` — the #270
       §7c seq gate, so an id-stable in-place finalization with a flat
       ``max_entry_id`` still evicts): ``wm = changed_min_timestamp(cache_conn,
       last_seen_seq)`` (the one query on this branch; #270
       ``min(old_ts, new_ts)`` change-time). Evict every cached day whose
       ``date_key >= wm.astimezone(bucket_tz).strftime("%Y-%m-%d")``. The bound
       is ``>=`` (INCLUSIVE), NOT ``>`` — a day bucket is the CLOSED interval
       ``[start, end]``, so a changed row landing anywhere on ``wm_day`` (or a
       later day) is inside that day and must evict it; and a cross-day
       finalization pulls ``mutation_min_ts`` back to ``min(old, new)``, i.e.
       the OLD day, so the OLD day (exactly at the watermark) evicts too.
       Over-eviction is byte-safe. Update last-seen.
    4. **Idempotent within a tick**: after the first call updates last-seen, a
       same-signature second call sees ``max_mutation_seq == last_seen_seq`` and
       no sig delta → no watermark re-query, no eviction.
    """
    money_arithmetic_guard()
    _assert_owner()
    ls = _CACHE_REPORT_LAST_SEEN
    if not ls:  # cold
        ls.update(
            max_id=max_entry_id, max_seq=max_mutation_seq,
            reset_sig=reset_sig, sf_sig=sf_sig, tz_key=tz_key,
        )
        return
    if (
        reset_sig != ls["reset_sig"]
        or sf_sig != ls["sf_sig"]
        or tz_key != ls["tz_key"]
        or max_entry_id < ls["max_id"]
        or max_mutation_seq < ls["max_seq"]
    ):
        _CACHE_REPORT_DAY_CACHE.clear()
        ls.update(
            max_id=max_entry_id, max_seq=max_mutation_seq,
            reset_sig=reset_sig, sf_sig=sf_sig, tz_key=tz_key,
        )
        return
    if max_mutation_seq > ls["max_seq"]:
        wm = changed_min_timestamp(cache_conn, ls["max_seq"])
        if wm is not None:
            wm_day = wm.astimezone(bucket_tz).strftime("%Y-%m-%d")
            for date_key in list(_CACHE_REPORT_DAY_CACHE):
                # Inclusive [start, end] day bucket: a changed row on wm_day (or
                # any later day) falls inside that day, so evict date_key >= wm_day.
                if date_key >= wm_day:
                    del _CACHE_REPORT_DAY_CACHE[date_key]
        ls.update(
            max_id=max_entry_id, max_seq=max_mutation_seq,
            reset_sig=reset_sig, sf_sig=sf_sig, tz_key=tz_key,
        )
