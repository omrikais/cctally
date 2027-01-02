"""Unified SQLite store opener — one connect+PRAGMA policy, one version gate.

Design spec docs/superpowers/specs/2026-07-22-db-journal-redesign-design.md
§6 (access layer). This module is the single chokepoint every SQLite
connection for the two disposable indexes stats.db and cache.db routes through
for its **connection policy** and its **schema-apply version gate** (the
transcript stores have their own, `_lib_transcript_store`). ``open_db`` /
``open_cache_db`` stay thin wrappers whose public signatures are unchanged; they call in here for PRAGMAs and ask ``schema_current`` whether the
full DDL/migration apply may be skipped.

Two responsibilities live here (spec §6.1 / §6.2):

- ``open_index(store)`` — connect to the store's DB path (URI mode per policy),
  install the row factory, and (test-only) install a trace hook. Corruption
  handling stays in each opener (Task 8 moves it to the classifier-gated
  ``HEAL_HOOK`` seam below), so ``open_index`` never probes or recreates.
- ``apply_policy(conn, store)`` — apply the §6.1 PRAGMA policy
  (journal_mode / synchronous / busy_timeout / journal_size_limit /
  auto_vacuum). ``auto_vacuum`` is emitted **before** ``journal_mode`` because
  it only takes on a DB whose first page has not been written yet.
- ``schema_current(conn, store)`` — the §6.2 version gate: one
  ``PRAGMA user_version`` read compared to the store's registry head. When it
  returns ``True`` the opener skips the full schema executescript +
  ``add_column_if_missing`` probes + FTS branch, so the steady-state open is
  connect → PRAGMAs → one ``user_version`` read → done.

**Contract change (Task 2, spec §6.2):** cache schema changes must ride a
migration-registry bump; a bare ``add_column_if_missing`` in
``_apply_cache_schema`` no longer reaches version-current DBs, because the whole schema apply is version-gated and skipped
once ``user_version == registry head``. Add the column via a registered
migration (which bumps the head and re-triggers the apply) instead.

**Lock-order law** (spec §5.2 / §6.4; asserted here as documentation, exercised
by the storm test): maintenance flocks → ``journal.ingest.lock`` → the global
``cache.db.lock`` writer flock → the cache Codex provider flock → conversation
provider flocks (Claude → Codex) → SQLite transactions → ``journal.lock``
(leaf). Never acquire the ingest lock while holding a cache writer/provider
flock; no SQLite write transaction ever spans a flock acquisition.

**Raw-connect escape hatches stay OUT of this module by design** (spec §6.1):
the cache checkpoint's ``mode=rw`` connect and ``db vacuum``'s exclusive
connect deliberately bypass ``open_index``/``open_db`` so they carry no
schema-apply / migration side effects on maintenance paths. The retired stats
checkpoint returns before any raw connect.

**#386 narrowed that carve-out for stats.** Skipping the *schema apply* is not
the same as skipping the *opener protocol*: spec §3.1's third clause requires
every opener of the live stats family to observe the repair marker and the
quarantine-pending record under maintenance-SHARED across connect. Doctor's
read-write probes (``bin/_cctally_doctor.py``), ``db backup --db stats``'s
``mode=ro`` source, and ``_db_status_for``'s status connect therefore all route
through ``stats_open_guarded`` with their OWN ``connect`` callable — they keep
their open mode and their freedom from schema side effects while still
participating. The claim that doctor's gather "bypasses the opener" is no longer
true and must not be restored.
"""
from __future__ import annotations

import contextlib
import contextvars
import datetime as dt
import fcntl
import json
import os
import pathlib
import re
import signal
import sqlite3
import stat
import sys
import time
from dataclasses import dataclass

import _cctally_core
import _cctally_db


# --------------------------------------------------------------------------
# §6.1 policy table
# --------------------------------------------------------------------------

# Journal size limits (spec §6.1). The stats setting applies to rollback
# journaling (DELETE removes the transient journal after a clean transaction);
# the cache value remains a persistent WAL cap.
# Duplicated here so the store module does not import _cctally_cache (which
# loads this module — that would be a cycle).
_STATS_JOURNAL_SIZE_LIMIT_BYTES = 16 * 1024 * 1024   # 16 MiB
_CACHE_WAL_SIZE_LIMIT_BYTES = 128 * 1024 * 1024  # 128 MiB


@dataclass(frozen=True)
class StorePolicy:
    """The §6.1 connection policy for one store."""

    journal_mode: str            # "DELETE" | "WAL"
    synchronous: str             # "FULL" | "NORMAL"
    busy_timeout: int            # milliseconds
    journal_size_limit: int      # bytes
    auto_vacuum: str | None      # "INCREMENTAL", or None to leave unset
    row_factory: str             # "row" (sqlite3.Row) | "tuple"
    uri: bool                    # connect with uri=True (RO ATTACH support)


STORE_POLICY: dict[str, StorePolicy] = {
    # stats.db: auto_vacuum stays unset on normal opens. §6.1: INCREMENTAL only
    # from the first epoch rebuild — a populated DB needs a full VACUUM to
    # change modes, so it is deliberately NOT applied at in-place cutover.
    "stats": StorePolicy(
        journal_mode="DELETE", synchronous="FULL", busy_timeout=15000,
        journal_size_limit=_STATS_JOURNAL_SIZE_LIMIT_BYTES, auto_vacuum=None,
        row_factory="row", uri=False,
    ),
    "cache": StorePolicy(
        journal_mode="WAL", synchronous="NORMAL", busy_timeout=15000,
        journal_size_limit=_CACHE_WAL_SIZE_LIMIT_BYTES, auto_vacuum="INCREMENTAL",
        row_factory="tuple", uri=False,
    ),
}


# Test-only tracing seam (spec §10 / §6.5 hot-path guards). When non-None it is
# installed via ``conn.set_trace_callback`` on every connection ``open_index``
# hands out, so a test can count the DDL statements a steady-state open runs
# (must be zero once the version gate holds). Production leaves it None.
_TRACE_HOOK = None

# Task 8 seam (spec §6.3): classifier-gated corruption auto-heal. Wired to
# ``_stats_heal_hook`` at the bottom of the module. ``open_db`` calls
# ``HEAL_HOOK("stats", exc)`` from its corruption boundary; a True return means
# "healed — retry the open once".
HEAL_HOOK = None


def _store_path(store: str):
    if store == "stats":
        return _cctally_core.DB_PATH
    if store == "cache":
        return _cctally_core.CACHE_DB_PATH
    raise ValueError(f"unknown store {store!r}")


def _apply_row_factory(conn: sqlite3.Connection, policy: StorePolicy) -> None:
    conn.row_factory = sqlite3.Row if policy.row_factory == "row" else None


def open_index(store: str) -> sqlite3.Connection:
    """Connect to ``store``'s DB (URI mode per policy) + install the row factory.

    Does NOT apply PRAGMAs, probe, or recreate — corruption handling is the
    opener's job (Task 8 moves it to ``HEAL_HOOK``). The test trace hook, when
    armed, is installed here so it captures every statement the opener then runs
    (the gated schema apply included). Callers apply the PRAGMA policy with
    ``apply_policy`` once the connection is confirmed usable.
    """
    policy = STORE_POLICY[store]
    conn = sqlite3.connect(_store_path(store), uri=policy.uri)
    if _TRACE_HOOK is not None:
        conn.set_trace_callback(_TRACE_HOOK)
    _apply_row_factory(conn, policy)
    return conn


#: `PRAGMA auto_vacuum`'s numeric report for each policy value.
_AUTO_VACUUM_MODES = {"NONE": 0, "FULL": 1, "INCREMENTAL": 2}


def apply_policy(
    conn: sqlite3.Connection, store: str, *, memory_temp_store: bool = True,
) -> None:
    """Apply the §6.1 PRAGMA policy for ``store`` to an open connection.

    ``auto_vacuum`` (when set) is emitted first: it only takes effect before the
    first page is written, so it must precede ``journal_mode`` / any DDL.
    ``memory_temp_store`` is forwarded to ``apply_connection_policy``.

    #901 W9 (Q14): the pragma is emitted only when the database does not
    already report the policy's mode. Setting INCREMENTAL or FULL rewrites
    page 1 (a write transaction) even when the value is unchanged.
    Creation (an empty file reports 0) and a database in another mode still
    receive it, the latter so a later ``VACUUM`` on that connection converts.
    """
    policy = STORE_POLICY[store]
    if policy.auto_vacuum is not None:
        wanted = _AUTO_VACUUM_MODES[policy.auto_vacuum.upper()]
        current = conn.execute("PRAGMA auto_vacuum").fetchone()[0]
        if int(current) != wanted:
            conn.execute(f"PRAGMA auto_vacuum={policy.auto_vacuum}")
    conn.execute(f"PRAGMA journal_mode={policy.journal_mode}")
    apply_connection_policy(conn, store, memory_temp_store=memory_temp_store)


def apply_connection_policy(
    conn: sqlite3.Connection, store: str, *, memory_temp_store: bool = True,
) -> None:
    """Apply non-schema connection settings without changing journal mode.

    Every ordinary writable opener calls this once at open, before any
    transaction, so it also carries the #901 writer temp-store policy
    (``apply_writer_temp_store``). ``memory_temp_store=False`` is for a
    writer §4.7 does not enumerate, which keeps SQLite's default.
    """
    policy = STORE_POLICY[store]
    conn.execute(f"PRAGMA synchronous={policy.synchronous}")
    conn.execute(f"PRAGMA busy_timeout={policy.busy_timeout}")
    conn.execute(f"PRAGMA journal_size_limit={policy.journal_size_limit}")
    if memory_temp_store:
        apply_writer_temp_store(conn)


# #901 §5.3a (Q11, design answer dc7 D1): the sync and ingest writers keep
# their statement journals in memory. A statement that dirties more than 64 KiB
# of pages that existed when it started (an FTS5 segment write behind the
# conversation-message trigger, a quota insert maintaining eight indexes and
# two trigger tables) otherwise spills its journal to an `etilqs_*` file, which
# SQLite unlinks at creation, so nothing in the data directory shows it.
# Measured on the revision-5 candidate: 3.7-10 MB of such files per dashboard
# window and per Codex hook.
#
# Set once per connection at open, never toggled per pass. The bound is per
# statement (the original images of the pages that one statement dirties), not
# a fixed cap; the cache size is unchanged. It is NOT a licence for sorts:
# G1 (tests/test_901_sql_plan_guard.py) judges every recurring plan regardless
# of this setting, so moving a history-sized sort into memory never satisfies
# I1. Openers outside spec §4.7 keep SQLite's default: read-only, state,
# backup, checkpoint and vacuum connections (VACUUM builds its copy in the temp
# store, so MEMORY there would hold the whole database in memory), and the
# stats publication connection.
#
#: The temp store every ordinary writable opener selects. A test sets "FILE"
#: or "DEFAULT" for the file-temp control (tests/test_901_connection_policy.py).
WRITER_TEMP_STORE = "MEMORY"


def apply_writer_temp_store(conn: sqlite3.Connection) -> None:
    """Select ``WRITER_TEMP_STORE`` on a writable connection, outside any
    transaction (SQLite ignores the change inside one)."""
    conn.execute(f"PRAGMA temp_store = {WRITER_TEMP_STORE}")


# #997 (spec D1, D6): a full replay's DISPOSABLE scratch. Derivation
# completion's replay copies and predecessor base, and `db rederive`'s
# `stats.rederive.db`, are written, read once and discarded: nothing publishes
# or trusts them, and a crash abandons the whole scratch directory. Under the
# stats policy (`journal_mode=DELETE`, `synchronous=FULL`) every commit
# created, wrote, fsynced and unlinked a rollback journal and fsynced the
# database, which on a full replay was the incident's multi-gigabyte burst.
#
# `MEMORY`, never `OFF`: the replay rolls a failed batch back, and `ROLLBACK`
# under `journal_mode=OFF` is undefined. The three partial indexes serve the
# replay's per-input "latest prior row" lookups and the reset-crossing sweep;
# their predicates restrict them to statements carrying the same terms (the
# order-sensitivity audit is in the #997 plan's appendix). They never reach a
# published index: `.rebuilding-*` and the live index keep the stats policy
# and `_REBUILD_SCHEMA_FINGERPRINT`.
_REPLAY_SCRATCH_INDEXES = (
    "CREATE INDEX IF NOT EXISTS replay_usage_latest_weekly "
    "ON weekly_usage_snapshots(account_key, captured_at_utc DESC, id DESC) "
    "WHERE week_end_at IS NOT NULL AND weekly_observation_held = 0",
    "CREATE INDEX IF NOT EXISTS replay_usage_latest_five_hour "
    "ON weekly_usage_snapshots(account_key, captured_at_utc DESC, id DESC) "
    "WHERE five_hour_window_key IS NOT NULL AND five_hour_percent IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS replay_usage_week_start "
    "ON weekly_usage_snapshots(account_key, unixepoch(week_start_at)) "
    "WHERE week_start_at IS NOT NULL",
)


#: #1003 D2: the page cache (KiB) of a full replay's disposable scratch. A
#: replay batch dirties more distinct pages than SQLite's 2 MiB default holds,
#: so each overflow spilled pages the batch kept re-dirtying and wrote them
#: again; 64 MiB removes every spill (256 MiB writes the same bytes). SQLite
#: allocates cache pages only as a transaction touches them, and completion
#: closes each replay copy before opening the next.
DISPOSABLE_SCRATCH_CACHE_SIZE_KIB = 65536


def apply_disposable_scratch_policy(conn: sqlite3.Connection) -> None:
    """Put a full replay's disposable scratch connection on the #997 policy:
    rollback journal in memory, no fsync, a 64 MiB page cache (#1003 D2), and
    the replay indexes when `weekly_usage_snapshots` exists. Called right
    after the scratch is opened, outside any transaction; commits before
    returning. The live rebuild's `.rebuilding-*` scratch never comes here."""
    if conn.in_transaction:
        conn.commit()
    conn.execute("PRAGMA journal_mode=MEMORY")
    conn.execute("PRAGMA synchronous=OFF")
    conn.execute(
        f"PRAGMA cache_size=-{int(DISPOSABLE_SCRATCH_CACHE_SIZE_KIB)}")
    has_usage = conn.execute(
        "SELECT 1 FROM sqlite_schema WHERE type = 'table' "
        "AND name = 'weekly_usage_snapshots'").fetchone()
    if has_usage is not None:
        for statement in _REPLAY_SCRATCH_INDEXES:
            conn.execute(statement)
    conn.commit()


#: PR-3: the temp store an opener selects for the duration of PENDING schema
#: and migration work (a first open, an upgrade, a cutover), then restores
#: ``WRITER_TEMP_STORE``. A one-time index build or a migration over a
#: history-sized table sorts and journals in the temp store, which under MEMORY
#: is a RAM spike as large as that table; before #901 no temp store was
#: selected, so this is the base behaviour for that work. A current-schema open
#: never selects it, so the steady state is unchanged.
SCHEMA_WORK_TEMP_STORE = "FILE"


def apply_schema_work_temp_store(conn: sqlite3.Connection) -> None:
    """Select ``SCHEMA_WORK_TEMP_STORE`` before pending schema work, outside
    any transaction; the opener selects the writer temp store again after."""
    conn.execute(f"PRAGMA temp_store = {SCHEMA_WORK_TEMP_STORE}")


# --------------------------------------------------------------------------
# §9.2 — the stats family is published privately (#496 S6 F23)
# --------------------------------------------------------------------------

#: The at-rest mode of `stats.db` and its sidecars. `cache.db`,
#: `conversations.db` and their sidecars are already published this way; the
#: stats family was created at the process umask, which is `022` on the
#: maintainer's machine, so a bare create landed at `0644`.
STATS_FAMILY_MODE = 0o600


def _harden_stats_family(path) -> None:
    """Best-effort `0600` on a stats database and SQLite sidecars.

    **This closes a defense-in-depth inconsistency, not a live exposure**
    (§9.1). `ensure_dirs()` chmods the data directory to `0700`, so no other
    local user can traverse to the file. It is corrected because a copied file
    carries its own mode, a data directory created outside `ensure_dirs()` need
    not be `0700`, and an inconsistent layer becomes a real hole when the layer
    above changes.

    **Every invocation checks the mode; there is no path memo.** A memo that
    skipped the check after one success would leave a long-lived dashboard
    process unable to repair an external `chmod`, and a same-path `os.replace`
    installs a new inode behind a memoized path. The comparison is what avoids
    the repeated `chmod`: an `lstat` is cheap, and a `chmod` on an
    already-correct file is the cost being avoided. The statusline opens the
    index at three sites, so the steady state is twelve family-member `lstat`
    calls per render and zero `chmod` calls.

    The `lstat` does not follow symlinks, and a member that IS a symlink is
    left alone rather than chmod'd through. This function never unlinks and
    never renames (§9.3): `chmod` changes metadata on an existing inode and
    does not invalidate an open descriptor, which is categorically different
    from removing a live sidecar — the defect that closed as #516. A sidecar
    SQLite removes between the `lstat` and the `chmod` surfaces as a swallowed
    `ENOENT`.
    """
    base = str(path)
    for member in (base, base + "-journal", base + "-wal", base + "-shm"):
        try:
            info = os.lstat(member)
        except OSError:
            continue
        if stat.S_ISLNK(info.st_mode):
            continue
        if stat.S_IMODE(info.st_mode) == STATS_FAMILY_MODE:
            continue
        try:
            os.chmod(member, STATS_FAMILY_MODE)
        except OSError as exc:
            print(
                f"[store] could not chmod {member} 0600 ({exc}); continuing",
                file=sys.stderr,
            )


# --------------------------------------------------------------------------
# §6.2 version gate
# --------------------------------------------------------------------------

def _expected_head(store: str) -> int:
    """The store's schema head to compare ``user_version`` against.

    cache gates on its migration-registry length (read live off
    ``_cctally_db`` so a test that mutates the registry is honored). stats
    returns -1 — a value ``user_version`` can never equal — so ``schema_current``
    is always False for it; ``open_db`` keeps its own schema-apply until Task 9
    flips it to the ``STATS_INDEX_EPOCH`` gate.
    """
    if store == "cache":
        return len(_cctally_db._CACHE_MIGRATIONS)
    return -1  # stats: never gated in Task 2


def schema_current(conn: sqlite3.Connection, store: str) -> bool:
    """True when ``store``'s stamped ``user_version`` equals its registry head.

    When True the opener may skip the full DDL executescript +
    ``add_column_if_missing`` probes + FTS branch entirely (spec §6.2). A head
    of ``<= 0`` (a store with no registry yet, e.g. conversations pre-Task-10)
    always returns False so the schema keeps being applied every open.
    """
    head = _expected_head(store)
    if head <= 0:
        return False
    user_version = conn.execute("PRAGMA user_version").fetchone()[0]
    return user_version == head


def schema_state(conn: sqlite3.Connection, store: str, *,
                 schema: str = "main") -> str:
    """``"current"`` / ``"behind"`` / ``"ahead"`` for ``store`` under ``schema``.

    The read-only conversation opener (#780) needs two things ``schema_current``
    structurally cannot give it. It must address an ATTACHED store, and
    ``schema_current`` always runs an unqualified ``PRAGMA user_version``, which
    reports ``main`` however the attachment is stamped. And it must tell BEHIND
    from AHEAD, because the two have opposite remedies: behind wakes a writer
    and fails soft, while ahead fails closed with no recovery attempt, matching
    the existing version-ahead posture. A bare boolean collapses both into
    "not current".

    ``schema`` is a SQLite schema name, not user input — it is a literal at
    every call site, and it is validated against the connection's own
    ``database_list`` before being interpolated, because ``PRAGMA`` does not
    take a bound parameter for its schema qualifier.

    A store with no registry head to gate on reports ``"behind"``: the soft
    direction, and the same conservative answer ``schema_current`` gives with
    its bare ``False``. The opener never migrates from a request thread
    whichever answer it gets.
    """
    if schema != "main":
        attached = {
            row[1] for row in conn.execute("PRAGMA database_list")
        }
        if schema not in attached:
            raise ValueError(f"schema {schema!r} is not attached")
    head = _expected_head(store)
    if head <= 0:
        return "behind"
    user_version = conn.execute(f"PRAGMA {schema}.user_version").fetchone()[0]
    if user_version == head:
        return "current"
    return "behind" if user_version < head else "ahead"


# --------------------------------------------------------------------------
# §7.1 stats.db epoch gate (Task 9)
# --------------------------------------------------------------------------

def stats_epoch_enabled() -> bool:
    """True when the stats epoch/cutover machinery should engage (spec §7.1/§8).

    It engages ONLY against the FROZEN production stats registry
    (``len(_STATS_MIGRATIONS) == LEGACY_STATS_HEAD``). Under
    ``CCTALLY_MIGRATION_TEST_MODE`` the injected 14th stats migration lifts the
    count, so this returns False and ``open_db`` keeps the legacy dispatcher
    behavior (no epoch gate, no cutover) — which is exactly what the
    migration-framework golden harness exercises."""
    return len(_cctally_db._STATS_MIGRATIONS) == _cctally_core.LEGACY_STATS_HEAD


def would_block_prod_stats_cutover(path) -> bool:
    """A dev/worktree binary must refuse to CUT OVER a stats.db physically in the
    real prod dir (spec §8, mirrors #146): the epoch stamp would brick the
    installed release via ``DowngradeDetected``. Reuses the path-based prod-guard
    predicate; ``CCTALLY_ALLOW_PROD_MIGRATION=1`` is the escape hatch."""
    return _cctally_db._would_block_prod_stats(path)


# --------------------------------------------------------------------------
# #1270: a store from before accounts is never current
# --------------------------------------------------------------------------

#: The tables whose unique key got the account in v1.81.0. All of them, not
#: one: the open-time schema creates a table that the store did not have yet
#: with the new key, and v1.69 and older had no quota tables.
_ACCOUNT_KEYED_TABLES = (
    "budget_milestones", "five_hour_block_models", "five_hour_block_projects",
    "five_hour_blocks", "five_hour_milestones", "five_hour_reset_events",
    "percent_milestones", "project_budget_milestones", "projected_milestones",
    "quota_alert_arming", "quota_percent_milestones", "quota_window_blocks",
    "weekly_credit_floors",
)


def stats_index_predates_accounts(conn: sqlite3.Connection) -> bool:
    """Whether a unique key of the store ``conn`` reads still lacks the
    account. Every current write to such a table fails, so the store has to
    be rebuilt. One schema read."""
    return conn.execute(
        "SELECT 1 FROM sqlite_master AS t, pragma_index_list(t.name) AS i "
        "WHERE t.type = 'table' AND i.origin = 'u' AND t.name IN ("
        + ", ".join("?" * len(_ACCOUNT_KEYED_TABLES)) + ") "
        "AND NOT EXISTS (SELECT 1 FROM pragma_index_info(i.name) "
        "WHERE name = 'account_key') LIMIT 1", _ACCOUNT_KEYED_TABLES,
    ).fetchone() is not None


def live_stats_predate_accounts() -> bool:
    """`stats_index_predates_accounts` for the live file, without a lock or a
    change: also true for every epoch before the account one. Later epochs can
    have old keys too, because each release converted in place under its own.
    A missing or unreadable file proves nothing and answers False, and so does
    an unproven WAL family, which no reader may open before its evidence is
    kept."""
    import _cctally_journal

    path = pathlib.Path(os.path.abspath(_cctally_core.DB_PATH))
    version = _stats_user_version_hint(path)
    if version is None or version <= 0:  # -1: no readable store
        return False
    if version < _cctally_core.FIRST_ACCOUNT_STATS_EPOCH:
        return True
    if not _cctally_journal._derivation_family_readable(path):
        return False
    try:
        with contextlib.closing(sqlite3.connect(
                path.as_uri() + "?mode=ro", uri=True)) as conn:
            return stats_index_predates_accounts(conn)
    except sqlite3.Error:
        return False


def retire_pre_account_index() -> str:
    """Mark a store that an earlier release converted in place, with its old
    unique keys, for the epoch rebuild.

    ``"retired"``: the store is not at the current epoch (now, or already),
    so the rebuild takes it. ``"current"``: its keys name the account.
    ``"held"``: this process holds a lock that comes after the guard, or may
    not change this store; a later open does it. ``"export-missing"``: the
    journal does not hold what the store was converted from, so a rebuild
    would lose it and the store is left alone."""
    _cctally_core.require_capability("STARTUP", entry="retire_pre_account_index")
    import _cctally_journal

    path = pathlib.Path(_cctally_core.DB_PATH)
    if not live_stats_predate_accounts():
        return "current"
    if _stats_user_version_hint(path) != _cctally_core.STATS_INDEX_EPOCH:
        return "retired"
    if (_cctally_core.holds_stats_maintenance() or holds_ingest_lock()
            or would_block_prod_stats_cutover(path)):
        return "held"
    if not _cctally_journal._journal_rebuild_snapshot()[1]:
        return "export-missing"  # asked at every open, so without the guard
    with stats_open_time_guard():
        _cctally_db.refuse_active_stats_controls(path)
        with contextlib.closing(stats_open_guarded(path)) as conn:
            conn.row_factory = sqlite3.Row
            apply_policy(conn, "stats")
            conn.execute("BEGIN IMMEDIATE")
            try:
                version = conn.execute("PRAGMA user_version").fetchone()[0]
                if version != _cctally_core.STATS_INDEX_EPOCH:
                    return "retired"
                if not stats_index_predates_accounts(conn):
                    return "current"
                if not _cctally_journal.journal_backs_bootstrap_rows(conn):
                    return "export-missing"
                # Before the mark: this store has the only copy of them.
                openings = _cctally_journal.unjournaled_block_openings(conn)
                if openings:
                    _cctally_journal.append_records(openings)
                conn.execute("PRAGMA user_version = "
                             f"{_cctally_core.PRE_ACCOUNT_STATS_EPOCH}")
                conn.commit()
                return "retired"
            finally:
                if conn.in_transaction:
                    conn.rollback()


# --------------------------------------------------------------------------
# #1268: the rebuild upgrades cache.db first
# --------------------------------------------------------------------------

#: The decline reason of a rebuild that needs an upgrade step of cache.db.
CACHE_NOT_UPGRADED = "cache-not-upgraded"


def prepare_stats_rebuild() -> None:
    """Upgrade cache.db before a rebuild of stats.db takes its first lock.

    An owner open of cache.db can take its maintenance lock, which comes
    before the stats.db and ingest locks. A failed open is named on stderr
    and decides nothing: most rebuilds do not need the cache. Migration 050
    exports a bounded part per open, so the open is repeated while that
    moves on.

    Raises `QuotaCacheNotUpgraded` while the old costs of a store from before
    accounts wait for their account (migration 029): the rebuild would store
    the readings it catches up on at $0.00 for good."""
    import _cctally_journal
    import _cctally_quota

    position = _cctally_db.claude_cost_export_position()
    while True:
        _cctally_quota.admit_codex_quota_store()
        reached = _cctally_db.claude_cost_export_position()
        if reached is None or reached == position:
            break
        position = reached
    if (live_stats_predate_accounts()
            and _cctally_db.claude_account_backfill_pending()):
        raise _cctally_journal.QuotaCacheNotUpgraded()


def stats_rebuild_waits_for_cache() -> bool:
    """Whether the latest epoch run stopped because of cache.db, and the
    upgrade it needs is still not in effect."""
    run = (read_worker_state("epoch")["state"] or {}).get("run") or {}
    return (run.get("status") == "finished"
            and run.get("declineReason") == CACHE_NOT_UPGRADED
            and _cctally_db.rebuild_cache_upgrade_pending())


# --------------------------------------------------------------------------
# §6.2 one-shot gate for open_db's three open-time backfills (Task 8)
# --------------------------------------------------------------------------
#
# stats.db is NOT epoch-gated until Task 9 (which flips the whole schema+
# migration+backfill region onto ``user_version == STATS_INDEX_EPOCH``). Until
# then, three self-extinguishing open-time writers still run — the
# five_hour_window_key backfill probe, the durable quota-projection schema apply,
# and the historical five_hour_blocks rollup backfill (+ its migration-003
# re-invocation). Each is cheap-but-nonzero per open (probe SELECTs / an
# executescript), and under a multi-agent hook storm that cost recurs many times
# a second (spec §1.3). §6.2 requires the steady-state open to do ZERO
# probe/DDL/backfill work.
#
# We gate all three on a single DB-RESIDENT marker (``stats_open_fixups``) — a
# marker must travel WITH the DB, not a file in APP_DIR, because a fresh index
# built by ``rebuild_stats_index`` (which quarantines the old file) needs the
# quota-projection SCHEMA applied; a stale file marker would leave the fresh DB
# missing those tables. A single-row table is the same framework-untracked
# additive posture as ``journal_cursor`` / ``weekly_credit_floors``. Steady state:
# one guarded SELECT, no DDL. Task 9's epoch gate SUBSUMES this (the whole region
# is skipped once the DB is epoch-current); the marker + these helpers then become
# a harmless inner short-circuit that Task 9 may retire.
#
# Bump ``_STATS_OPEN_FIXUPS_VERSION`` when a NEW open-time backfill is added, so
# existing installs re-run the fixups once to pick it up.
#
# 1 -> 2 (public #5): the quota-projection schema gained
# ``quota_window_blocks.physical_group_key`` / ``physical_group_digest`` and the
# ``quota_projection_ledger_state`` row. An epoch-mismatched index resolves that
# by REBUILD, but a LEGACY index (``user_version <= LEGACY_STATS_HEAD``) takes
# the in-place cutover instead, and the cutover relies on this open-time schema
# apply — which a stamped marker skips outright. Without the bump such a DB is
# stamped at the new epoch while still missing the columns, and every subsequent
# open returns at the steady-state gate before any schema work could add them:
# a permanent `no such column: physical_group_key`.
#
# 2 -> 3 (public #5, I2 review): the same seam, one column later. The periodic
# verification adds `quota_projection_ledger_state.last_full_pass_at`, and a
# legacy index that already ran the fixups at version 2 would skip the schema
# apply that adds it.
#
# 3 -> 4 (#460): scheduled boundary ownership adds
# `quota_projection_ledger_state.next_evaluation_by_root_json` through the same
# in-place legacy cutover seam.
#
# 4 -> 5 (#1260): `quota_threshold_events` gets a new unique key with
# `segment_key`, which that cutover can only do in the same schema apply.
_STATS_OPEN_FIXUPS_VERSION = 5


def stats_open_fixups_current(conn: sqlite3.Connection) -> bool:
    """True when open_db's three open-time backfills have already run for this
    stats.db and need not run (or probe) again (spec §6.2, Task 8).

    A missing ``stats_open_fixups`` table (fresh / pre-gate DB) or a stamped
    version below the binary's expectation returns False, so the fixups run once
    and re-stamp. Guarded so the read is safe before any schema exists — the only
    steady-state cost is this one SELECT."""
    try:
        row = conn.execute(
            "SELECT version FROM stats_open_fixups WHERE id = 1"
        ).fetchone()
    except sqlite3.OperationalError:
        return False
    return row is not None and int(row[0]) >= _STATS_OPEN_FIXUPS_VERSION


def mark_stats_open_fixups_done(conn: sqlite3.Connection) -> None:
    """Stamp the ``stats_open_fixups`` marker after the three open-time backfills
    ran (spec §6.2). Creates the single-row marker table on demand — this DDL
    runs ONLY when the fixups run (first open / upgrade / rebuild), never on the
    steady-state open — then upserts the current version."""
    conn.execute(
        "CREATE TABLE IF NOT EXISTS stats_open_fixups ("
        "id INTEGER PRIMARY KEY CHECK (id = 1), version INTEGER NOT NULL)"
    )
    conn.execute(
        "INSERT INTO stats_open_fixups (id, version) VALUES (1, ?) "
        "ON CONFLICT(id) DO UPDATE SET version = excluded.version",
        (_STATS_OPEN_FIXUPS_VERSION,),
    )


# --------------------------------------------------------------------------
# §6.3 classifier-gated corruption auto-heal (Task 8 Item 3)
# --------------------------------------------------------------------------
#
# The sequence on a POSITIVELY classified stats.db corruption (spec §6.3):
#   classify (SQLITE_CORRUPT / NOTADB / "malformed" — NEVER busy/locked/perm)
#   → dev-checkout-on-prod guard → acquire the MAINTENANCE lock (top of the
#   lock-order law) → locked RE-CHECK (a sibling process may have healed already)
#   → FORENSICS-FIRST (bundle written before evidence is disturbed) → acquire the
#   ingest lock (bounded — the serialized stats writer) → QUARANTINE the damaged
#   family into a timestamped incident dir (never delete evidence) → REBUILD a
#   fresh index from the journal → return True so ``open_db`` retries the open
#   once. A second failure surfaces loudly.
#
# The ingest-lock acquire is BOUNDED (not indefinite): a corruption surfacing
# from *inside* a ``run_stats_ingest`` cycle already holds the ingest lock, so an
# indefinite wait would self-deadlock. The bounded wait proceeds without the lock
# on timeout — correctness does not depend on it, because the rebuild writes a
# scratch index and ATOMICALLY swaps it in while the damaged family is already
# quarantined out of the way (a concurrent writer's writes land on the
# quarantined inode and are discarded).
#
# ``_HEAL_ACTIVE`` is a re-entrancy guard: the rebuild's own ``open_db`` calls use
# ``_target_path`` (auto-heal disarmed) and the post-heal retry opens the FRESH
# index, so this is belt-and-suspenders against any nested corruption looping.

_HEAL_ACTIVE = False


# --------------------------------------------------------------------------
# #386 sanctioned-write context
# --------------------------------------------------------------------------
#
# A stats.db mutation is legal only inside this scope, entered by the ingester
# while it holds ``journal.ingest.lock`` and by maintenance paths while they hold
# ``stats.db.maintenance.lock`` (spec section 3.1's three regimes).
#
# A ``ContextVar``, NOT a module global. The dashboard is threaded, so a
# process-global boolean would let one sanctioned thread authorize an unrelated
# one — precisely the false-positive the review rejected the trace-callback
# design over. ``ContextVar`` values do not propagate into a ``threading.Thread``
# started from inside the scope, which is the property under test in
# ``tests/test_stats_writer_guard_386.py::test_scope_does_not_leak_across_threads``.
#
# ``holds_ingest_lock()`` is deliberately NARROWER than ``in_stats_write_scope()``
# and is not implied by it: maintenance paths are sanctioned writers that do NOT
# hold the ingest lock. The heal path keys its self-deadlock avoidance on the
# narrow fact (see ``_heal_flock_bounded``), so conflating the two would let a
# maintenance caller skip an ingest acquire it never made.

# The two ContextVars live in `_cctally_core` (see the block beside
# `holds_stats_maintenance`): `tests/conftest.py`'s `load_script()` reloads
# every `_cctally_*` sibling but never the kernel, so state kept here would be
# silently reset mid-test and a sanctioned write would then be denied.
_STATS_WRITE_SCOPE = _cctally_core._STATS_WRITE_SCOPE
_INGEST_LOCK_HELD = _cctally_core._STATS_INGEST_LOCK_HELD
_INTERRUPTED_RECOVERY_SUPPRESSED = (
    _cctally_core._STATS_INTERRUPTED_RECOVERY_SUPPRESSED
)
_DIAGNOSTIC_ALLOWANCE = _cctally_core._STATS_DIAGNOSTIC_WAIT_ALLOWANCE


def in_stats_write_scope() -> bool:
    """True when THIS execution context is inside a sanctioned stats-write scope."""
    return _STATS_WRITE_SCOPE.get() > 0


def holds_ingest_lock() -> bool:
    """True when THIS execution context already holds ``journal.ingest.lock``.

    Used by the heal path to distinguish "I am the serialized writer" from
    "someone else holds it": a corruption surfacing from inside a
    ``run_stats_ingest`` cycle already owns the lock, so waiting for it would
    self-deadlock, while any other caller must genuinely wait or decline.
    """
    return _INGEST_LOCK_HELD.get() > 0


@dataclass
class _DiagnosticWaitAllowance:
    """The one mutable record a ``bounded_diagnostic_waits`` scope shares.
    ``cache_gate_remaining_s`` is None when the scope gave the cache gate no
    time of its own (#1219)."""

    remaining_s: float
    cache_gate_remaining_s: "float | None" = None


@contextlib.contextmanager
def bounded_diagnostic_waits(allowance_s: float,
                             cache_gate_s: "float | None" = None):
    """Bound every maintenance-lock wait in this context by one allowance (#1005).

    Doctor's gather opens stats.db through several independent guarded opens,
    and each one used to pay the opener's full 5 s wait while maintenance held
    the lock: 8 × 5 s ≈ 40 s for one report. Inside this scope every wait made
    through ``diagnostic_flock`` (the opener's shared, re-acquisition and
    exclusive-upgrade waits, and ``stats_open_time_guard``'s loop) draws from
    ONE cumulative allowance. Elapsed acquisition time is charged on success,
    expiry and exception and never replenished; once it is spent each acquisition still makes exactly one
    non-blocking attempt, so a released lock is still taken and nothing latches.

    ``cache_gate_s`` gives Doctor's own cache-maintenance admission a second,
    independent allowance under the same rules (#1219): neither wait can spend
    the other's time. Without it that admission draws on the shared one.

    Nested scopes share the outer record rather than minting a fresh one, and
    exit restores the prior context, also on an exception. Outside any scope
    every caller keeps its own timeout, byte for byte.
    """
    if _DIAGNOSTIC_ALLOWANCE.get() is not None:
        yield
        return
    token = _DIAGNOSTIC_ALLOWANCE.set(
        _DiagnosticWaitAllowance(
            max(0.0, float(allowance_s)),
            None if cache_gate_s is None else max(0.0, float(cache_gate_s))))
    try:
        yield
    finally:
        _DIAGNOSTIC_ALLOWANCE.reset(token)


@contextlib.contextmanager
def suppress_interrupted_stats_recovery():
    """Keep every nested Doctor stats opener read-only in this context."""
    token = _INTERRUPTED_RECOVERY_SUPPRESSED.set(
        _INTERRUPTED_RECOVERY_SUPPRESSED.get() + 1
    )
    try:
        yield
    finally:
        _INTERRUPTED_RECOVERY_SUPPRESSED.reset(token)


@contextlib.contextmanager
def stats_write_scope(reason: str, *, ingest_lock: bool = False):
    """Mark the enclosed block as a sanctioned stats.db writer.

    ``reason`` is diagnostic only (it names the regime for the Stage 3 guard log).
    ``ingest_lock=True`` additionally asserts that the caller holds
    ``journal.ingest.lock`` for the duration. Nests; restored on exception via
    the ``ContextVar`` tokens, so an unwinding error never leaves the process
    permanently sanctioned.
    """
    depth = _STATS_WRITE_SCOPE.set(_STATS_WRITE_SCOPE.get() + 1)
    held = _INGEST_LOCK_HELD.set(
        _INGEST_LOCK_HELD.get() + (1 if ingest_lock else 0)
    )
    try:
        yield reason
    finally:
        _INGEST_LOCK_HELD.reset(held)
        _STATS_WRITE_SCOPE.reset(depth)


# --------------------------------------------------------------------------
# #386 enforcement — the stats sole-writer authorizer (spec §6.1)
# --------------------------------------------------------------------------
#
# The mechanism is ``Connection.set_authorizer``, NOT ``set_trace_callback``.
# Two independent reasons, both verified rather than assumed:
#
#   1. Python SUPPRESSES exceptions raised inside a trace callback. A trace hook
#      that raises on INSERT does NOT prevent the write — the row commits and
#      `SELECT count(*)` returns 1. An authorizer returning SQLITE_DENY blocks it
#      (count 0). A mechanism that cannot stop the write is diagnostics, not
#      enforcement.
#   2. `_TRACE_HOOK` is only installed by `open_index`, which the stats openers
#      do not go through.
#
# Action CODES, never SQL text. A text classifier mishandles DDL, dynamic table
# names (`UPDATE {table}` in cutover and in eight journal folds), CTEs, and
# comments — and the mutation inventory found 15 dynamic-SQL sites a lexical
# scan cannot resolve at all.
#
# Scoped to the ``main`` schema. Stats connections legitimately create TEMP
# VIEWs outside any write scope (`bin/_cctally_tui.py`), and the dashboard/TUI
# build TEMP views over an ATTACHed cache.db. Those report `temp`/the attach
# alias as `db_name` and are none of this guard's business.
#
# NOT covered, and deliberately so: `PRAGMA user_version = …`, `VACUUM`,
# `os.replace`/`rename`/`unlink`. The first two would require guarding
# SQLITE_PRAGMA (which every `apply_policy` call trips) and the last three are
# invisible to every SQLite hook. 12 of the 14 physical mutation sites are in
# that last class — they are covered by the opener protocol and the lock
# corrections instead. Enforcement and serialization do different jobs here and
# neither substitutes for the other.

_GUARD_MUTATIONS = frozenset({
    sqlite3.SQLITE_INSERT,
    sqlite3.SQLITE_UPDATE,
    sqlite3.SQLITE_DELETE,
    sqlite3.SQLITE_CREATE_TABLE,
    sqlite3.SQLITE_CREATE_INDEX,
    sqlite3.SQLITE_DROP_TABLE,
    sqlite3.SQLITE_DROP_INDEX,
    sqlite3.SQLITE_ALTER_TABLE,
})

#: One line per throttle window across all processes. Rotation is still the
#: hard disk-growth bound if the marker is removed or the throttle is disabled.
_GUARD_THROTTLE_S = 60.0
_GUARD_LOG_ROTATE_BYTES = 1024 * 1024
_guard_last_logged = 0.0


def _guard_log_path() -> pathlib.Path:
    """``logs/stats-writer-guard.log`` — the doctor leg's input (spec §6.4)."""
    return pathlib.Path(_cctally_core.HOOK_TICK_LOG_DIR) / "stats-writer-guard.log"


def _guard_rotated_log_path() -> pathlib.Path:
    path = _guard_log_path()
    return path.with_name(path.name + ".1")


def _guard_log_lock_path() -> pathlib.Path:
    path = _guard_log_path()
    return path.with_name(path.name + ".lock")


def _guard_throttle_path() -> pathlib.Path:
    path = _guard_log_path()
    return path.with_name(path.name + ".last")


def _guard_rotate_if_needed(path: pathlib.Path) -> bool:
    """Keep one rotated generation; return False when rotation cannot proceed."""
    try:
        size = path.stat().st_size
    except FileNotFoundError:
        return True
    except OSError:
        return False
    if size < _GUARD_LOG_ROTATE_BYTES:
        return True
    try:
        os.replace(path, _guard_rotated_log_path())
    except OSError:
        return False
    return True


def _log_unsanctioned_write(action, table) -> None:
    global _guard_last_logged
    now_monotonic = time.monotonic()
    if (
        _GUARD_THROTTLE_S > 0
        and _guard_last_logged
        and now_monotonic - _guard_last_logged < _GUARD_THROTTLE_S
    ):
        return
    lock_fd = None
    try:
        path = _guard_log_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        lock_fd = os.open(
            _guard_log_lock_path(), os.O_RDWR | os.O_CREAT, 0o600)
        # This diagnostic must never park the command whose write triggered it.
        # One storm participant records the incident; contenders fail soft.
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

        marker = _guard_throttle_path()
        if _GUARD_THROTTLE_S > 0:
            try:
                marker_age = time.time() - marker.stat().st_mtime
            except FileNotFoundError:
                marker_age = _GUARD_THROTTLE_S
            if 0 <= marker_age < _GUARD_THROTTLE_S:
                _guard_last_logged = now_monotonic
                return

        if not _guard_rotate_if_needed(path):
            return
        line = (
            f"{_cctally_core.now_utc_iso()}\tunsanctioned stats write\t"
            f"action={action}\ttable={table}\n"
        ).encode("utf-8", errors="replace")
        log_fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(log_fd, line)
        finally:
            os.close(log_fd)
        marker.touch(mode=0o600, exist_ok=True)
        _guard_last_logged = now_monotonic
    except OSError:
        pass
    finally:
        if lock_fd is not None:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            except OSError:
                pass
            os.close(lock_fd)


def _guard_should_raise() -> bool:
    """Raise on a dev checkout or under pytest; log-only on installed builds.

    ``_is_dev_checkout()``, deliberately NOT ``DEV_MODE`` — CLAUDE.md forbids
    collapsing those two predicates, and this is the checkout question, not the
    verbosity one.
    """
    return bool(
        _cctally_core._is_dev_checkout()
        or os.environ.get("PYTEST_CURRENT_TEST")
    )


def arm_stats_authorizer(conn: sqlite3.Connection) -> None:
    """Deny mutations of the stats ``main`` schema outside a sanctioned scope."""

    def _auth(action, arg1, arg2, db_name, trigger):
        if action not in _GUARD_MUTATIONS:
            return sqlite3.SQLITE_OK
        if db_name not in (None, "main"):
            return sqlite3.SQLITE_OK
        if in_stats_write_scope():
            return sqlite3.SQLITE_OK
        if _guard_should_raise():
            return sqlite3.SQLITE_DENY
        _log_unsanctioned_write(action, arg1)
        return sqlite3.SQLITE_OK

    conn.set_authorizer(_auth)


# --------------------------------------------------------------------------
# #386 the open-time mutation regime (spec §3.1's second clause, Gaps C/GAP-1..4)
# --------------------------------------------------------------------------
#
# `open_db`'s post-gate body runs the full schema DDL, the quota-projection
# schema, the migration dispatcher, two backfills, the fixups marker and the
# in-place cutover. Every one of those is a mutation, and before #386 they ran
# under NO lock whatever command reached them — 57 production `open_db` call
# sites, any of which could be racing another. Spec §3.1: "First-open, legacy,
# epoch and administrative mutation … must acquire stats.db.maintenance.lock
# (exclusive) BEFORE mutating, regardless of the command that reached them."
#
# Re-entrant on the same signal the opener uses, because the common case is
# reaching here from a caller that ALREADY holds the lock (`run_stats_ingest`'s
# legacy branch takes it exclusive before `open_db()`; `rebuild_stats_index`
# opens its scratch under the rebuild's hold).

#: Open-time mutation is a one-shot path (first open / legacy / post-rebuild),
#: not the steady-state hot path — the epoch gate returns before it. So the wait
#: is generous where the opener's is short. On expiry we DECLINE; proceeding
#: unlocked would be the "described itself as serialized while running
#: unserialized" defect this session removed from the heal path.
_STATS_OPEN_TIME_MAINTENANCE_WAIT_S = 30.0


@contextlib.contextmanager
def stats_open_time_guard(
    *, live: bool = True, wait_seconds: "float | None" = None,
):
    """Hold maintenance-exclusive + the sanctioned scope across open-time DDL.

    ``wait_seconds`` overrides the generous default wait. #496 S5b's
    quota-projection reconciliation passes ``0.0``: that path is optional work
    on the open path, and waiting thirty seconds for a competitor to finish its
    own maintenance is strictly worse than leaving the flag set for the next
    armed open, which is the fail-closed direction anyway.

    ``live=False`` marks a ``_target_path`` (scratch) build: it enters the
    sanctioned scope but takes NO flock, mirroring the divergence
    ``stats_open_guarded`` already documents. Two reasons, both concrete:

      1. A scratch index is not the live family, so serializing it against live
         maintenance buys nothing — and every scratch build already runs under a
         HELD maintenance exclusive (rebuild, rederive) or against a private
         temp copy (`db rederive`'s preview snapshot). Taking the LIVE lock on a
         second fd from inside a held exclusive is the self-deadlock
         `holds_stats_maintenance` exists to prevent.
      2. Creating `stats.db.maintenance.lock` is itself a persistent side
         effect. `db rederive`'s preview has a literal zero-persistent-write
         contract ("without creating any coordination files"), pinned by
         `tests/test_rederive_command.py::test_preview_is_write_free_…`, and its
         snapshot open would otherwise mint that file in the real APP_DIR.
    """
    if not live or _cctally_core.holds_stats_maintenance():
        with stats_write_scope("open-time"):
            yield
        return
    _cctally_core.APP_DIR.mkdir(parents=True, exist_ok=True)
    fd = os.open(
        str(_cctally_core.STATS_LOCK_MAINTENANCE_PATH),
        os.O_RDWR | os.O_CREAT, 0o600,
    )
    acquired = False
    try:
        # #1005: the same poll as before outside a Doctor scope; inside one,
        # `diagnostic_flock` caps it by the remaining allowance (the smaller
        # of that and any `wait_seconds` override) and charges it.
        if not diagnostic_flock(
            fd, fcntl.LOCK_EX,
            _STATS_OPEN_TIME_MAINTENANCE_WAIT_S if wait_seconds is None
            else float(wait_seconds),
        ):
            raise _maintenance_busy_error("exclusive")
        acquired = True
        _cctally_core.note_stats_maintenance_acquired()
        try:
            with stats_write_scope("open-time"):
                yield
        finally:
            _cctally_core.note_stats_maintenance_released()
    finally:
        if acquired:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        os.close(fd)


# --------------------------------------------------------------------------
# #386 opener half of the physical-replacement protocol
# --------------------------------------------------------------------------
#
# Spec section 3.1, third clause: EVERY opener of the live stats family --
# read-only consumers included -- observes the repair marker and the
# quarantine-pending record under maintenance-SHARED, held across the marker
# checks AND the connect. That is what makes the pending record's claim to
# "block every opener" true, and it is the half stats never had: `open_db`
# checked `stats.db.repairing` three times around a bare `sqlite3.connect` and
# consulted no pending record at all, so a destructive maintenance path could
# publish its record, scan for handles, and still have a brand-new opener arrive
# in the window before the first rename (spec section 1.1 Gap A's TOCTOU).
#
# Modelled directly on `bin/_cctally_cache.py::_cache_open_guarded`. Two
# deliberate divergences from the cache version, both narrowing:
#
#   1. Repair-marker STALENESS reclaim is NOT ported. The cache upgrades to
#      exclusive, asks `_repair_marker_is_live`, and reclaims a dead owner's
#      marker. Stats has always simply raised, and every existing stats
#      regression asserts that. Changing it is a behaviour change with its own
#      test surface and belongs to whoever owns `db repair`, not to a
#      corruption-prevention pass. Consequence, recorded rather than fixed: a
#      SIGKILLed `db repair --db stats` still strands its marker.
#   2. `_target_path` (scratch) opens skip the flock entirely and keep the
#      pre-#386 marker-only behaviour. A scratch index is not the live family,
#      and every scratch open happens under a HELD maintenance exclusive
#      (rebuild, rederive) -- taking shared on a second fd there is the
#      self-deadlock described in `_cctally_core.holds_stats_maintenance`.


#: Bounded wait for ``stats.db.maintenance.lock`` on the OPENER path (#386).
#
# Stage 2 took this flock UNTIMED, on the path every command uses — every
# `statusline` render and every detached `hook-tick`. Stage 2 also made the
# exclusive holders long: `db rebuild` replays the whole journal, `db vacuum`
# rewrites the file, `db rederive --yes` runs a full scratch replay, `db repair`
# shells out to `sqlite3 .recover`. During any of them EVERY stats open parked
# forever — the #297-class `database is locked` stall that spec §5.2 ground 4
# rejected the checkpoint policy over, reintroduced by the corruption fix.
#
# Bounding it is strictly safe: the TOCTOU guarantee is "you cannot open WHILE
# exclusive is held", and failing after a timeout preserves it — we simply
# decline instead of waiting. Every caller already handles the exception
# (`main()` maps it to exit 3, `doctor` degrades, `cmd_db_status` reports
# `_open_error`).
#
# 5 s is chosen against the two failure directions: it is well under the 15 s
# `busy_timeout` the DB already tolerates (so the opener is never the slowest
# thing on the hot path), and it is orders of magnitude above the handshake it
# must NOT trip — marker publish + drain scan + rename is milliseconds.
_STATS_OPEN_MAINTENANCE_WAIT_S = 5.0

#: How long the opener will wait to UPGRADE to exclusive to resume a pending
#: quarantine. Same reasoning; kept separate so the two can diverge.
_STATS_OPEN_RESUME_WAIT_S = 5.0

_STATS_OPEN_MAINTENANCE_TIMEOUT_MSG = (
    "stats.db maintenance is in progress; retry after the maintenance command "
    "exits"
)


def _confirmed_stats_heal_active() -> bool:
    """A confirmed corruption heal whose detached worker may be running."""
    request = _read_stats_heal_request()
    return bool(
        request
        and request.get("forensicsDisposition") == "confirmed"
        and _stats_heal_worker_active()
    )


def _stats_open_maintenance_timeout_message() -> str:
    """Name a confirmed detached rebuild when it owns the maintenance wait."""
    if _confirmed_stats_heal_active():
        return str(_cctally_db.StatsHealDeferred("pending"))
    return _STATS_OPEN_MAINTENANCE_TIMEOUT_MSG


def active_stats_recovery_deferral() -> "_cctally_db.StatsRebuildDeferred | None":
    """The pending deferral a running detached stats recovery stands for (#932).

    Both detached recoveries hold the maintenance lock EXCLUSIVE for their
    whole rebuild, so an open during one times out with a plain
    `StatsDbMaintenanceError` rather than a deferral. A caller that already
    holds an explicit deferral frame uses this to tell "the recovery is still
    running" from a genuine maintenance conflict: a confirmed heal with a live
    worker is ``StatsHealDeferred("pending")``, else a positively owned epoch
    rebuild is ``StatsEpochRebuildDeferred("pending")``, else ``None``. Reads
    the workers' records only; takes no lock, writes nothing, never raises.
    """
    try:
        if _confirmed_stats_heal_active():
            return _cctally_db.StatsHealDeferred("pending")
        if _stats_epoch_rebuild_worker_active():
            if journal_tail_recovery_pending():
                return _cctally_db.StatsRebuildDeferred(
                    "pending", "Journal tail recovery is pending. Retry shortly.")
            return _cctally_db.StatsEpochRebuildDeferred("pending")
    except Exception:  # noqa: BLE001 — unknown recovery state is no recovery
        return None
    return None


#: Why this context's most recent bounded maintenance wait expired
#: (#825/#832 Codex fix-round-4 Q3): ``contention`` when the lock stayed
#: held, ``error`` for an OS error no holder caused.
_GUARD_FAILURE = contextvars.ContextVar("stats_guard_failure", default=None)
#: The OS error behind an ``error`` expiry (#787 spec AD18): its ``str()`` is
#: what ``_maintenance_busy_error`` names instead of claiming maintenance.
_GUARD_OS_ERROR = contextvars.ContextVar("stats_guard_os_error", default=None)


def _maintenance_busy_error(mode: str) -> "_cctally_db.StatsDbMaintenanceError":
    """The store guard's bounded-wait expiry, carrying the lock identity the
    failed acquisition lost to (``blocked_by``: a `_cctally_journal.LockBlock`
    for ``maintenance`` in the requested ``mode``) so a deferred statusline
    reduction can leave an obligation for exactly that release (Q3). An
    expiry an I/O error caused is not contention and wakes nobody, and its
    message names that error rather than claiming maintenance (spec AD18)."""
    import _cctally_journal

    os_error = _GUARD_OS_ERROR.get() if _GUARD_FAILURE.get() == "error" else None
    exc = _cctally_db.StatsDbMaintenanceError(
        _stats_open_maintenance_timeout_message() if os_error is None
        else f"stats.db maintenance lock could not be acquired: {os_error}")
    exc.blocked_by = _cctally_journal.LockBlock(
        "maintenance", mode, _GUARD_FAILURE.get() != "error")
    return exc


def diagnostic_flock(fh, operation: int, timeout_s: float, *,
                     allowance: str = "shared") -> bool:
    """Poll for ``operation`` on ``fh`` (a file object or fd), bounded (#1005).

    ``True`` when the lock is held, ``False`` on expiry (nothing acquired, so
    the caller must not release). Outside a ``bounded_diagnostic_waits`` scope
    this is the opener's historical loop unchanged: poll every 0.02 s until
    ``timeout_s``. Inside one it is the single place an allowance is charged,
    the scope's cache-gate one for ``allowance="cache_gate"`` when it has one
    and the shared one otherwise: the deadline is ``now + min(timeout_s, remaining)``, no sleep
    passes that deadline or follows the last attempt, and the call's elapsed
    time is subtracted (floored at 0) however it ends. With nothing left it
    makes exactly one ``LOCK_NB`` attempt.

    ``_GUARD_FAILURE`` is set exactly as before, so ``_maintenance_busy_error``
    still tells contention from an OS error; ``_GUARD_OS_ERROR`` keeps the
    last OS error it saw (AD18).
    """
    record = _DIAGNOSTIC_ALLOWANCE.get()
    _GUARD_FAILURE.set(None)
    _GUARD_OS_ERROR.set(None)
    if record is None:
        deadline = time.monotonic() + timeout_s
        while True:
            try:
                fcntl.flock(fh, operation | fcntl.LOCK_NB)
                return True
            except (BlockingIOError, OSError) as exc:
                if time.monotonic() >= deadline:
                    _GUARD_FAILURE.set(
                        "contention" if isinstance(exc, BlockingIOError)
                        else "error")
                    _GUARD_OS_ERROR.set(exc)
                    return False
                time.sleep(0.02)
    budget = ("cache_gate_remaining_s"
              if allowance == "cache_gate"
              and record.cache_gate_remaining_s is not None
              else "remaining_s")
    start = time.monotonic()
    deadline = start + min(float(timeout_s), getattr(record, budget))
    try:
        while True:
            try:
                fcntl.flock(fh, operation | fcntl.LOCK_NB)
                return True
            except (BlockingIOError, OSError) as exc:
                now = time.monotonic()
                if now >= deadline:
                    _GUARD_FAILURE.set(
                        "contention" if isinstance(exc, BlockingIOError)
                        else "error")
                    _GUARD_OS_ERROR.set(exc)
                    return False
                time.sleep(min(0.02, deadline - now))
    finally:
        elapsed = max(0.0, time.monotonic() - start)
        setattr(record, budget, max(0.0, getattr(record, budget) - elapsed))


def admission_flock(fh, operation: int,
                    deadline: float) -> "BlockingIOError | None":
    """Poll for ``operation`` on ``fh`` until the absolute monotonic
    ``deadline`` (#787 spec AD7, the CLI owner admission bound).

    ``None`` once the lock is held. On contention that outlasts the deadline
    it returns the final attempt's ``BlockingIOError`` (nothing acquired), and
    the caller translates it into the store's sentence, chained from it.
    Only ``BlockingIOError`` and ``InterruptedError`` are retried: any other
    ``OSError`` propagates unchanged at once, as today's blocking ``flock``
    raises it, so an I/O failure is never reported as maintenance. When
    interruption outlasts the deadline the last ``InterruptedError`` is
    raised. Polls are at most 0.02 s apart, no sleep passes the deadline,
    and a deadline already passed makes exactly one ``LOCK_NB`` attempt.

    Inside a ``bounded_diagnostic_waits`` scope the effective deadline is the
    earlier of ``deadline`` and the remaining allowance, and the elapsed time
    is charged in ``finally`` however the call ends, as in
    ``diagnostic_flock``.
    """
    allowance = _DIAGNOSTIC_ALLOWANCE.get()
    start = time.monotonic()
    effective = float(deadline)
    if allowance is not None:
        effective = min(effective, start + max(0.0, allowance.remaining_s))
    try:
        while True:
            try:
                fcntl.flock(fh, operation | fcntl.LOCK_NB)
                return None
            except BlockingIOError as exc:
                last: "BaseException" = exc
            except InterruptedError as exc:
                last = exc
            now = time.monotonic()
            if now >= effective:
                if isinstance(last, BlockingIOError):
                    return last
                raise last
            time.sleep(min(0.02, effective - now))
    finally:
        if allowance is not None:
            elapsed = max(0.0, time.monotonic() - start)
            allowance.remaining_s = max(0.0, allowance.remaining_s - elapsed)


def _flock_bounded(lock_fh, operation: int, timeout_s: float) -> bool:
    """Poll for ``operation`` on ``lock_fh`` until ``timeout_s`` expires.

    ``True`` when the lock is held, ``False`` on expiry (nothing acquired, so
    the caller must not release). Same shape as ``_heal_flock_bounded``, but it
    operates on an already-open file object rather than minting an fd, because
    the opener holds one file object across its whole marker/pending/connect
    sequence. Delegates to ``diagnostic_flock`` so a Doctor scope bounds it.
    """
    return diagnostic_flock(lock_fh, operation, timeout_s)


def _stats_repair_marker(db_path) -> pathlib.Path:
    """The live stats repair marker, whatever `db_path` is.

    Deliberately `with_name`, not `<db_path>.repairing`: a scratch/rebuild
    target sitting beside the live DB must still observe the LIVE marker, which
    is the pre-#386 behaviour this preserves byte for byte.
    """
    return pathlib.Path(db_path).with_name("stats.db.repairing")


def _stats_publication_marker(db_path) -> pathlib.Path:
    """The durable publication marker for ``db_path`` (#496 S1 F1)."""
    return pathlib.Path(str(db_path) + ".publication")


def _remove_stats_publication_marker(db_path) -> None:
    import _cctally_journal

    try:
        _stats_publication_marker(db_path).unlink()
    except FileNotFoundError:
        pass
    _cctally_journal._fsync_dir(pathlib.Path(db_path).parent)


def _read_stats_publication_marker(db_path) -> "dict | None":
    """The marker's state as a MAPPING, or None when no marker exists.

    A marker that is present but unreadable, or whose bytes are valid JSON that
    is not an object (`null`, `[]`), reads as an empty mapping: it exists, and
    it records nothing. `json.loads` returns whatever the bytes decode to, so
    calling `.get(...)` on the raw result raises `AttributeError` on those
    shapes — which, from `_raise_settled_publication_failure`, escapes the heal
    hook's `except Exception` and surfaces as a raw traceback from `open_db`.
    """
    try:
        state = json.loads(_stats_publication_marker(db_path).read_text())
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return {}
    return state if isinstance(state, dict) else {}


def _discard_pending_stats_publication_marker(db_path) -> None:
    """Drop a PENDING marker whose own publication never replaced anything.

    Such a marker's pinned high-water describes an index that was never
    published, so validating the live destination against it would condemn a
    healthy index (measured: destination cursor 303 against a pinned
    high-water of 2852).

    Callers must establish that fact first — see
    `_pending_stats_publication_never_replaced`. **The maintenance lock does
    NOT establish it.** A rebuild that dies releases its flock, so a scratch on
    disk can belong to a strictly later run than the marker beside it, and the
    two are then unrelated.

    A `priorFailure` block is restored rather than dropped. It records a verdict
    a PREVIOUS publication owed on bytes that are still live, carried forward by
    the run whose marker this is; because that run never replaced the
    destination, those bytes are exactly what a later opener would connect to.

    A `failed` marker is a settled verdict about the CURRENT destination and is
    never discarded here.
    """
    state = _read_stats_publication_marker(db_path)
    if state is None or str(state.get("status") or "") != "pending":
        return
    prior = state.get("priorFailure")
    if isinstance(prior, dict) and prior:
        import _cctally_journal

        _cctally_db._atomic_write_private_json(
            _stats_publication_marker(db_path), prior
        )
        _cctally_journal._fsync_dir(pathlib.Path(db_path).parent)
        return
    _remove_stats_publication_marker(db_path)


def _pending_stats_publication_never_replaced(db_path) -> bool:
    """Whether a PENDING marker's own publication never became live.

    The marker STATES which protocol it belongs to, so the discriminator is
    selected rather than inferred (#496 S3 §5), and the two never generalize
    over each other.

    **Physical replacement** answers with the scratch. `os.replace` is the only
    thing that consumes ANOTHER run's scratch, so a marker still naming a live
    scratch pathname proves that run never reached publication: the live
    destination is the untouched predecessor and the marker is stale. When the
    scratch is gone the replacement DID happen and the verdict on the published
    bytes is still owed, so the marker must be resolved rather than discarded.

    The stronger form of that claim — that `os.replace` is the only consumer of
    any scratch — is false, and the difference is confined to the run's OWN
    process. `_cctally_journal._cleanup_new_correction_scratches` removes the
    scratch this run just created when `_recover_completed_correction`'s
    rebuild raises, so a failing `os.replace` in that path leaves the marker
    naming a scratch that its own process then deleted, and this predicate
    reads that as "replaced". The proxy is used only across processes, where
    that cleanup cannot reach, so the weaker property is the one it needs.

    A marker carrying no `scratchPath` proves neither outcome and therefore
    still owes a verdict. No released binary has ever written one — the marker
    and this field ship together — but failing closed keeps that malformed
    state from silently accepting unvalidated live bytes.

    **In-place publication** answers with the publication's own stamp, because
    it attaches the scratch read-only and the scratch survives commit and
    rollback identically. Only `PROVEN_PREDECESSOR` discards; `INDETERMINATE`
    fails closed and the marker is resolved instead.

    Must be consulted BEFORE stale-artifact cleanup removes the scratch. It is
    also what makes artifact-first recovery stamp-aware: a scratch surviving a
    COMMITTED in-place publish is a spent artifact beside an owed verdict, not
    an interrupted rebuild.
    """
    state = _read_stats_publication_marker(db_path)
    if not state:
        return True
    if str(state.get("status") or "") != "pending":
        return False
    import _cctally_journal

    return _cctally_journal._pending_publication_owes_nothing(db_path, state)


def _stats_publication_failed_error(
    db_path, record_path, mechanism=None,
) -> _cctally_db.StatsPublicationFailedError:
    """The guided error for a settled publication failure.

    The wording is selected by the mechanism the marker RECORDS, because the two
    mechanisms leave different things on disk: physical replacement preserves
    the damaged predecessor under `quarantine/`, and an in-place publication
    preserves nothing at all. A marker written before the field existed reads as
    `replace`, which is what those markers describe.
    """
    template = (
        _cctally_core.STATS_PUBLICATION_FAILED_IN_PLACE_MSG
        if str(mechanism or "replace") == "in_place"
        else _cctally_core.STATS_PUBLICATION_FAILED_MSG
    )
    return _cctally_db.StatsPublicationFailedError(
        template.format(path=db_path, record=record_path or "<unrecorded>")
    )


def _raise_settled_publication_failure(db_path) -> None:
    """Re-raise a `failed` publication verdict the caller's `except` swallowed.

    Only a marker already written as `failed` reaches this; every other state
    returns and leaves the caller's behaviour unchanged.
    """
    state = _read_stats_publication_marker(db_path)
    if not state:
        return
    if str(state.get("status") or "") == "failed":
        raise _stats_publication_failed_error(
            db_path, state.get("recordPath"), state.get("mechanism")
        )


def _resolve_stats_publication_marker(db_path: pathlib.Path) -> None:
    """Honour a durable publication marker (#496 S1 F1).

    Caller holds maintenance EXCLUSIVE, which is what makes the pending case
    safe: a rebuild that is still in flight owns the lock, so reaching here
    proves its outcome is settled.

    Order of precedence is established by the caller: a `.rebuilding-*` scratch
    artifact is classified FIRST, so the existing interrupted-rebuild recovery
    keeps taking precedence and clears any stale marker when it republishes.

    This function refuses and reports. It never decides to rebuild — choosing
    when to rebuild is firing policy.
    """
    import _cctally_journal

    marker = _stats_publication_marker(db_path)
    state = _read_stats_publication_marker(db_path)
    if state is None:
        return
    status = str(state.get("status") or "")
    record_path = state.get("recordPath")
    mechanism = state.get("mechanism")

    if status == "failed":
        raise _stats_publication_failed_error(db_path, record_path, mechanism)
    if status != "pending":
        _remove_stats_publication_marker(db_path)
        return

    # The discriminator runs on EVERY path into this function, not only the
    # one the opener reaches with a surviving `.rebuilding-*` family beside
    # the marker. For a `replace` marker the two agree — a missing scratch
    # proves `os.replace` ran, so this returns False and resolution proceeds
    # exactly as before. For an `in_place` marker scratch absence proves
    # NOTHING, and without this the record's pinned high-water would be
    # validated against a generation that was never published: a publication
    # the stamp shows never committed would condemn its own healthy
    # predecessor and refuse every ordinary open. `INDETERMINATE` still fails
    # closed, so an unreadable stamp resolves rather than discards.
    if _pending_stats_publication_never_replaced(db_path):
        _discard_pending_stats_publication_marker(db_path)
        return

    record = None
    if isinstance(record_path, str):
        try:
            record = json.loads(pathlib.Path(record_path).read_text())
        except (OSError, ValueError):
            record = None
    if not isinstance(record, dict) or "highWater" not in record:
        # Without its record the marker cannot be judged, and validating
        # against a guessed high-water would condemn a healthy index. This
        # marker is diagnostic scaffolding; it must not wedge every open.
        print(
            "[stats] discarding an unresolvable stats.db publication marker "
            f"(rebuild record: {record_path!r})",
            file=sys.stderr,
        )
        _remove_stats_publication_marker(db_path)
        return

    raw = record.get("highWater")
    high_water = (
        (str(raw[0]), int(raw[1]))
        if isinstance(raw, (list, tuple)) and len(raw) == 2
        else None
    )
    error = _cctally_journal.validate_published_stats_index(db_path, high_water)
    if error is None:
        _remove_stats_publication_marker(db_path)
        return

    state.update({"status": "failed", "error": error})
    try:
        _cctally_db._atomic_write_private_json(marker, state)
        record["status"] = "failed"
        record["postPublicationValidation"] = {"ok": False, "error": error}
        _cctally_db._atomic_write_private_json(
            pathlib.Path(record_path), record
        )
    except OSError:
        pass
    raise _stats_publication_failed_error(db_path, record_path, mechanism)


def _resume_pending_quarantine(db_path: pathlib.Path) -> None:
    """Finish a strict quarantine that a previous owner did not complete.

    Caller holds maintenance EXCLUSIVE. Fails closed: if any handle on the
    family is still open -- or the platform cannot tell us -- we refuse rather
    than rename files out from under a live mapping, which is precisely the
    "cctally performs file-family surgery with live mappings" class that spec
    section 1.2 identifies as where SQLite's crash guarantees stop applying.
    """
    try:
        open_pids = _cctally_db._db_family_open_pids(db_path)
        if open_pids is None:
            raise OSError(
                "could not verify that the database family has no open handles"
            )
        if open_pids:
            raise OSError(
                "database family is still open in process(es) "
                + ", ".join(str(pid) for pid in sorted(open_pids))
            )
        # Resumes the SAME incident from the pending record -- never a second
        # incident dir, never a recreation. #496 S6 §5.3: held SHARED across
        # the resume, because the final manifest is published here.
        import _cctally_retention

        with _cctally_retention.retention_shared(
            label="stats quarantine resume"
        ):
            _cctally_db.quarantine_db_family(db_path, strict=True)
    except OSError as exc:
        raise sqlite3.OperationalError(
            f"stats.db pending quarantine could not resume: {exc}"
        ) from exc


_STATS_REBUILD_ARTIFACT_RE = re.compile(
    r"^(?P<base>stats\.db\.rebuilding-\d{8}T\d{6}_\d{6})"
    r"(?P<sidecar>-journal|-wal|-shm)?$"
)
_STATS_QUARANTINE_INCIDENT_RE = re.compile(
    r"^stats\.db-(?:\d{8}T\d{6}Z|\d{8}T\d{6}_\d{6})$"
)


def _stats_rebuild_artifact_bases(db_path: pathlib.Path) -> tuple[pathlib.Path, ...]:
    """Return only Task A's exact scratch-family bases beside ``db_path``."""
    bases: set[pathlib.Path] = set()
    for candidate in db_path.parent.glob(f"{db_path.name}.rebuilding-*"):
        match = _STATS_REBUILD_ARTIFACT_RE.fullmatch(candidate.name)
        if match is not None:
            bases.add(db_path.parent / match.group("base"))
    return tuple(sorted(bases))


def _rebuild_artifact_time(path: pathlib.Path) -> "dt.datetime | None":
    match = _STATS_REBUILD_ARTIFACT_RE.fullmatch(path.name)
    if match is None:
        return None
    try:
        return dt.datetime.strptime(
            match.group("base").removeprefix("stats.db.rebuilding-"),
            "%Y%m%dT%H%M%S_%f",
        ).replace(tzinfo=dt.timezone.utc)
    except ValueError:
        return None


def _quarantine_incident_time(path: pathlib.Path) -> "dt.datetime | None":
    timestamp = path.name.removeprefix("stats.db-")
    try:
        if timestamp.endswith("Z"):
            return dt.datetime.strptime(timestamp, "%Y%m%dT%H%M%SZ").replace(
                tzinfo=dt.timezone.utc
            )
        return dt.datetime.strptime(timestamp, "%Y%m%dT%H%M%S_%f").replace(
            tzinfo=dt.timezone.utc
        )
    except ValueError:
        return None


def _has_completed_stats_quarantine_incident(
    db_path: pathlib.Path, artifacts: tuple[pathlib.Path, ...]
) -> bool:
    """Positive evidence that the same legacy rebuild removed the live family."""
    root = _cctally_core.APP_DIR / "quarantine"
    if not root.is_dir():
        return False
    artifact_times = tuple(
        timestamp
        for path in artifacts
        if (timestamp := _rebuild_artifact_time(path)) is not None
    )
    if not artifact_times:
        return False
    for manifest_path in sorted(root.glob(f"{db_path.name}-*/manifest.json")):
        if _STATS_QUARANTINE_INCIDENT_RE.fullmatch(
            manifest_path.parent.name
        ) is None:
            continue
        incident_time = _quarantine_incident_time(manifest_path.parent)
        if incident_time is None or not any(
            dt.timedelta(0) <= artifact_time - incident_time <= dt.timedelta(minutes=5)
            for artifact_time in artifact_times
        ):
            continue
        try:
            manifest = json.loads(manifest_path.read_text())
        except (OSError, json.JSONDecodeError):
            continue
        if (
            manifest.get("complete") is True
            and manifest.get("originalPath") == str(db_path)
            and db_path.name in (manifest.get("movedFiles") or ())
        ):
            return True
    return False


def _lock_free_journal_high_water() -> "tuple[str, int] | None":
    """``(latest segment, size)`` read without ``journal.lock`` (#1005).

    The value ``journal_high_water()`` returns, but with no leaf lock and no
    created file, as ``_cctally_rederive._read_only_journal_high_water`` does.
    A writer may remove an empty future segment under ``journal.lock``
    between the listing and the size read, so a ``FileNotFoundError`` there
    re-lists once; a second failure, or any other ``OSError``, propagates.
    """
    import _cctally_journal

    for attempt in range(2):
        segments = _cctally_journal.list_segments()
        if not segments:
            return None
        latest = segments[-1]
        try:
            return (
                latest,
                os.path.getsize(_cctally_core.JOURNAL_DIR / latest),
            )
        except FileNotFoundError:
            if attempt:
                raise
    raise AssertionError("unreachable")


def stats_interrupted_rebuild_evidence(
    db_path: pathlib.Path,
) -> "dict | None":
    """Read-only classification for Doctor; never creates or reclaims files."""
    db_path = pathlib.Path(db_path)
    artifacts = _stats_rebuild_artifact_bases(db_path)
    lock_path = pathlib.Path(_cctally_core.STATS_LOCK_MAINTENANCE_PATH)
    if (
        not artifacts
        or not lock_path.exists()
        or not _has_completed_stats_quarantine_incident(db_path, artifacts)
    ):
        return None
    high_water = _lock_free_journal_high_water()
    if high_water is None or high_water[1] == 0:
        return None
    lock_fh = open(lock_path, "r+")
    acquired = False
    try:
        try:
            fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            acquired = True
        except (BlockingIOError, OSError):
            return {
                "live": True,
                "artifacts": [path.name for path in artifacts],
                "journalHighWater": [high_water[0], high_water[1]],
            }
        return {
            "live": False,
            "artifacts": [path.name for path in artifacts],
            "journalHighWater": [high_water[0], high_water[1]],
            "destinationExists": db_path.exists(),
        }
    finally:
        if acquired:
            fcntl.flock(lock_fh, fcntl.LOCK_UN)
        lock_fh.close()


def _remove_stale_stats_rebuild_artifacts(
    artifacts: tuple[pathlib.Path, ...],
) -> None:
    """Remove only exact scratch families, failing loudly on incomplete cleanup."""
    for artifact in artifacts:
        for suffix in ("", "-journal", "-wal", "-shm"):
            candidate = pathlib.Path(f"{artifact}{suffix}")
            try:
                candidate.unlink()
            except FileNotFoundError:
                pass
    _cctally_journal = __import__("_cctally_journal")
    _cctally_journal._fsync_dir(artifacts[0].parent)
    leftovers = [
        str(pathlib.Path(f"{artifact}{suffix}"))
        for artifact in artifacts
        for suffix in ("", "-journal", "-wal", "-shm")
        if pathlib.Path(f"{artifact}{suffix}").exists()
    ]
    if leftovers:
        raise OSError(
            "stale stats rebuild artifacts remain after cleanup: "
            + ", ".join(leftovers)
        )


def _recover_or_reclaim_interrupted_stats_rebuild(
    db_path: pathlib.Path, artifacts: tuple[pathlib.Path, ...]
) -> bool:
    """Recover the legacy crash shape or reclaim a proven-stale scratch.

    Caller holds maintenance EXCLUSIVE. A fully journal-consistent destination
    proves every exact scratch family stale and needs cleanup only. Rebuilding
    an absent or inconsistent destination additionally requires the completed
    prebuild-quarantine incident that distinguishes the legacy interruption
    from an unrelated file.
    """
    # #787 spec 5.1: owner entry, guarded in its own frame.
    _cctally_core.require_capability("MAINTENANCE", entry="_recover_or_reclaim_interrupted_stats_rebuild")
    if not artifacts:
        return False
    import _cctally_journal

    if _cctally_db._would_block_prod_stats(db_path):
        raise _cctally_db.ProdMigrationRefused(
            "stats.db", "interrupted-rebuild-recovery"
        )
    high_water = _cctally_journal.journal_high_water()
    matching_incident = _has_completed_stats_quarantine_incident(
        db_path, artifacts
    )
    if not matching_incident:
        # Task A never removes the old destination before publication. With no
        # matching legacy prebuild-quarantine incident, exact scratch names are
        # unpublished Task A artifacts and are safe to reclaim under the
        # caller's maintenance EXCLUSIVE hold.
        #
        # The marker beside them is a separate question, decided BEFORE the
        # cleanup destroys the evidence: a scratch here need not belong to the
        # marker's run at all, because a crashed rebuild releases its flock and
        # a later run can leave its own scratch behind.
        stale_marker = _pending_stats_publication_never_replaced(db_path)
        _remove_stale_stats_rebuild_artifacts(artifacts)
        if stale_marker:
            _discard_pending_stats_publication_marker(db_path)
        else:
            _resolve_stats_publication_marker(db_path)
        return True
    if db_path.exists() and _cctally_journal.stats_index_matches_journal_prefix(
        db_path, high_water
    ):
        _remove_stale_stats_rebuild_artifacts(artifacts)
        # This branch just PROVED the destination is a fully valid
        # materialization of the journal prefix, which is strictly stronger
        # than any publication marker's own check, so the proof supersedes
        # whatever the marker recorded.
        _remove_stats_publication_marker(db_path)
        return True
    if high_water is None or high_water[1] == 0:
        return False
    ingest_fd = _cctally_journal._acquire_ingest_lock("authoritative", 10.0)
    if ingest_fd is None:
        raise _cctally_db.StatsDbMaintenanceError(
            "stats.db interrupted-rebuild recovery timed out waiting for "
            "journal ingest serialization; retry after active cctally commands exit"
        )
    import _cctally_completion

    obligation_failure = None
    try:
        with stats_write_scope("maintenance-interrupted-rebuild"):
            try:
                _cctally_journal.rebuild_stats_index(
                    context=_cctally_journal.RebuildContext(
                        trigger="interrupted-rebuild-recovery"
                    ),
                    high_water=high_water,
                    complete_derivation=True,
                )
            except _cctally_completion.ResidualObligationNotDurable as exc:
                # Fix round K12 (K11R-1): the recovered index IS published;
                # only its residual obligation was lost. The recovery is
                # complete, so its cleanup runs and the open continues; the
                # caller posts the publication wake once its locks are gone.
                obligation_failure = exc
        _remove_stale_stats_rebuild_artifacts(artifacts)
        _discard_pending_stats_publication_marker(db_path)
    finally:
        _cctally_journal._release_ingest_lock(ingest_fd)
    if obligation_failure is not None:
        print(
            "cctally: stats.db was recovered from an interrupted rebuild, but "
            "the record that the inputs written during it still need deriving "
            f"could not be saved ({obligation_failure}). Those inputs stay in "
            "the journal and the next ingest derives them; check that the "
            "data directory is writable.",
            file=sys.stderr,
        )
    return True


#: #778 — every guarded stats connection is built with the statement cache OFF.
#:
#: `set_authorizer` installs a callback SQLite invokes while it COMPILES a
#: statement, never while it runs one, and Python's `sqlite3` caches 128
#: compiled statements per connection. `arm_stats_authorizer` answers from the
#: `stats_write_scope` `ContextVar`, so a statement first prepared inside a
#: sanctioned scope is re-used verbatim afterwards and the guard is never
#: consulted again — the same SQL executed after the scope exits, or from a
#: thread whose `ContextVar` was never set, wrote unchallenged. With no cache
#: every `execute()` re-prepares, so authorization is decided per execution.
#:
#: Passed to the caller-supplied `connect` callable as a MANDATORY keyword. A
#: connector that cannot accept it raises `TypeError`, and that call is never
#: retried without the keyword: the loud failure is what makes a future
#: connection factory that forgets to forward `**kwargs` a test failure rather
#: than a silently unguarded connection.
_STATS_CONNECT_KWARGS = {"cached_statements": 0}


def stats_open_guarded(
    db_path=None, *, connect=None, recover_interruptions: bool = True
) -> sqlite3.Connection:
    """Open stats.db while excluding a destructive maintenance handshake (#386).

    The shared maintenance flock covers the marker/pending checks AND the
    connect. A destructive maintenance path owns the exclusive side; after it
    publishes its marker/pending record, no new opener can escape into the live
    family while it verifies that pre-marker handles have drained.

    ``connect`` lets a caller keep its own open mode (``mode=ro`` for
    ``db backup``, ``mode=rw`` for ``db status``) while still participating; it
    receives the path and ``cached_statements=0`` (see ``_STATS_CONNECT_KWARGS``)
    and returns the connection. Defaults to ``sqlite3.connect``.
    """
    # #787 spec 5.1: owner entry, guarded in its own frame.
    if recover_interruptions:
        _cctally_core.require_capability("MAINTENANCE", entry="stats_open_guarded")
    db_path = pathlib.Path(
        db_path if db_path is not None else _cctally_core.DB_PATH
    )
    marker = _stats_repair_marker(db_path)
    # The stats.db that marker belongs to, for a scratch target too.
    stats_path = marker.with_suffix("")
    _connect = connect if connect is not None else sqlite3.connect

    live = db_path == pathlib.Path(_cctally_core.DB_PATH)
    if not live or _cctally_core.holds_stats_maintenance():
        # Scratch target, or this context already owns the exclusive side.
        # Pre-#386 behaviour, except that `db unblock`'s own rebuild works
        # behind the marker (#1220).
        if marker.exists() and not _cctally_db.stats_marker_owned():
            raise _cctally_db.stats_control_error(
                path=stats_path, kinds=("repair_marker",))
        conn = _connect(db_path, **_STATS_CONNECT_KWARGS)
        arm_stats_authorizer(conn)
        return conn

    pending = _cctally_db._quarantine_pending_path(db_path)
    lock_path = pathlib.Path(_cctally_core.STATS_LOCK_MAINTENANCE_PATH)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_fh = open(lock_path, "a+")
    try:
        for _attempt in range(2):
            conn = None
            # BOUNDED, never blocking (#386 Stage 2 review P1-1) — see
            # _STATS_OPEN_MAINTENANCE_WAIT_S.
            if not _flock_bounded(
                lock_fh, fcntl.LOCK_SH, _STATS_OPEN_MAINTENANCE_WAIT_S
            ):
                raise _maintenance_busy_error("shared")
            if marker.exists():
                fcntl.flock(lock_fh, fcntl.LOCK_UN)
                raise _cctally_db.stats_control_error(
                    path=stats_path, kinds=("repair_marker",))
            if pending.exists():
                # Drop shared BEFORE taking exclusive so two resumers cannot
                # deadlock while upgrading; recheck under exclusive because a
                # live owner may have completed it in the gap.
                fcntl.flock(lock_fh, fcntl.LOCK_UN)
                # #1157: a bulk child never resumes; its parent does.
                _cctally_core.refuse_recovery("stats", "a pending quarantine")
                if _DIAGNOSTIC_ALLOWANCE.get() is not None:
                    # #1005 C3: a diagnostic (Doctor) open never resumes a
                    # pending quarantine — handle discovery and the family
                    # quarantine are mutations. Report maintenance instead,
                    # with no fabricated `blocked_by`: nothing was contended.
                    raise _cctally_db.StatsDbMaintenanceError(
                        _stats_open_maintenance_timeout_message())
                if not _flock_bounded(
                    lock_fh, fcntl.LOCK_EX, _STATS_OPEN_RESUME_WAIT_S
                ):
                    raise _maintenance_busy_error("exclusive")
                try:
                    if marker.exists():
                        raise _cctally_db.stats_control_error(
                            path=stats_path, kinds=("repair_marker",))
                    if pending.exists():
                        # #1220: judge the whole record before the first
                        # member moves; a later refusal would leave the
                        # family split between two folders.
                        state = _cctally_db.inspect_pending_quarantine(
                            db_path).state
                        if state not in ("resumable", "absent"):
                            raise _cctally_db.stats_control_error(
                                path=stats_path,
                                kinds=("pending_quarantine",))
                        if state == "resumable":
                            _resume_pending_quarantine(db_path)
                finally:
                    fcntl.flock(lock_fh, fcntl.LOCK_UN)
                continue
            artifacts = _stats_rebuild_artifact_bases(db_path)
            if (
                artifacts
                and recover_interruptions
                and _INTERRUPTED_RECOVERY_SUPPRESSED.get() == 0
            ):
                if _cctally_core.RECOVERY_DISABLED:
                    fcntl.flock(lock_fh, fcntl.LOCK_UN)
                    _cctally_core.refuse_recovery(
                        "stats", "an interrupted rebuild")
                # A live rebuild owns maintenance EXCLUSIVE, so reaching this
                # shared hold proves the owner is gone. Upgrade without holding
                # shared, then re-check every fact under exclusive before any
                # file-family mutation or live connect.
                fcntl.flock(lock_fh, fcntl.LOCK_UN)
                if not _flock_bounded(
                    lock_fh, fcntl.LOCK_EX, _STATS_OPEN_RESUME_WAIT_S
                ):
                    raise _maintenance_busy_error("exclusive")
                # Recovery calls `rebuild_stats_index`, whose in-place publisher
                # reopens the live destination through `stats_open_guarded`.
                # `flock` conflicts are per open-file-DESCRIPTION and apply
                # WITHIN a process, so without this the nested SHARED request
                # would conflict with the EXCLUSIVE hold taken on the line
                # above and time out against the branch's own lock.
                _cctally_core.note_stats_maintenance_acquired()
                recovered = False
                try:
                    current_artifacts = _stats_rebuild_artifact_bases(db_path)
                    try:
                        recovered = (
                            _recover_or_reclaim_interrupted_stats_rebuild(
                                db_path, current_artifacts
                            )
                        )
                    except (
                        _cctally_db.ProdMigrationRefused,
                        _cctally_db.StatsDbMaintenanceError,
                        # Recovery may resolve a publication marker whose run
                        # DID replace the destination; that verdict carries its
                        # own guided wording and must not be reworded into a
                        # maintenance-in-progress error.
                        _cctally_db.StatsPublicationFailedError,
                        # #1100: a publication that could not read the
                        # destination's header keeps its typed refusal; no
                        # journal problem exists to resolve.
                        _cctally_core.StoreUnavailable,
                    ):
                        raise
                    except Exception as exc:
                        raise _cctally_db.StatsDbMaintenanceError(
                            "stats.db interrupted-rebuild recovery failed: "
                            f"{exc}. The best usable index was preserved; stale "
                            "artifact cleanup may be incomplete. Run "
                            "`cctally doctor`, resolve "
                            "the reported journal problem, then run "
                            "`cctally db rebuild --db stats`."
                        ) from exc
                finally:
                    _cctally_core.note_stats_maintenance_released()
                    fcntl.flock(lock_fh, fcntl.LOCK_UN)
                if recovered:
                    # #825/#832 spec 4.3 revision 2: interrupted-rebuild
                    # recovery is a live index publication; its wake is
                    # deferred past any lock the caller of this open holds.
                    import _cctally_completion
                    _cctally_completion.post_publication_wake()
                    continue
                if not _flock_bounded(
                    lock_fh, fcntl.LOCK_SH, _STATS_OPEN_MAINTENANCE_WAIT_S
                ):
                    raise _maintenance_busy_error("shared")
                if marker.exists() or pending.exists():
                    fcntl.flock(lock_fh, fcntl.LOCK_UN)
                    continue
            # #496 S1 F1: a durable publication marker, honoured AFTER the
            # scratch-artifact classification above so that path keeps
            # precedence. Steady state costs one stat() on a file that does not
            # exist. Suppressed exactly where interrupted recovery is, so
            # doctor's read-only gather stays read-only.
            if (
                recover_interruptions
                and _INTERRUPTED_RECOVERY_SUPPRESSED.get() == 0
                and _stats_publication_marker(db_path).exists()
            ):
                fcntl.flock(lock_fh, fcntl.LOCK_UN)
                if not _flock_bounded(
                    lock_fh, fcntl.LOCK_EX, _STATS_OPEN_RESUME_WAIT_S
                ):
                    raise _maintenance_busy_error("exclusive")
                try:
                    _resolve_stats_publication_marker(db_path)
                finally:
                    fcntl.flock(lock_fh, fcntl.LOCK_UN)
                if not _flock_bounded(
                    lock_fh, fcntl.LOCK_SH, _STATS_OPEN_MAINTENANCE_WAIT_S
                ):
                    raise _maintenance_busy_error("shared")
                if marker.exists() or pending.exists():
                    fcntl.flock(lock_fh, fcntl.LOCK_UN)
                    continue
            try:
                conn = _connect(db_path, **_STATS_CONNECT_KWARGS)
                # Re-check inside the same shared hold: cheap, and it closes the
                # window between the checks above and a slow connect.
                if marker.exists() or pending.exists():
                    conn.close()
                    conn = None
                    raise _cctally_db.stats_control_error(path=stats_path)
                # #386 enforcement: EVERY stats connection this module hands out
                # carries the authorizer. Arming HERE and nowhere else is what
                # keeps raw `sqlite3.connect` escape hatches (such as the storm
                # suite's legacy `_grow_wal`) unaffected — a
                # broader arming point would make their writes unsanctioned and
                # the correct fix would then be to narrow the arming, never to
                # weaken the guard.
                arm_stats_authorizer(conn)
                return conn
            except BaseException:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
                raise
            finally:
                fcntl.flock(lock_fh, fcntl.LOCK_UN)
        raise _cctally_db.stats_control_error(path=stats_path)
    finally:
        lock_fh.close()


#: #1015 spec 5.3: the fail-fast reader's SQLite busy timeout, in
#: milliseconds — a contended read is "unavailable", never a wait.
_STATS_FAILFAST_BUSY_TIMEOUT_MS = 50


def _stats_failfast_epoch_probe(db_path: pathlib.Path) -> "int | None":
    """``PRAGMA user_version`` of the main file, read without locks or the
    wal-index (see `stats_open_readonly_failfast`); None on any error."""
    try:
        probe = sqlite3.connect(
            db_path.as_uri() + "?mode=ro&immutable=1", uri=True,
            **_STATS_CONNECT_KWARGS)
    except sqlite3.Error:
        return None
    try:
        return int(probe.execute("PRAGMA user_version").fetchone()[0])
    except (sqlite3.Error, TypeError, ValueError):
        return None
    finally:
        probe.close()


def stats_open_readonly_failfast() -> "sqlite3.Connection | None":
    """A read-only connection to the PUBLISHED stats index, or None at once.

    #1015 spec 5.3 (review findings R1-P1-4, R2-P1-4, R3-P1-1, R4-P2-3). For a
    reader that must never change, recover or wait on the stats family — the
    calibration lineage facts a forecast or the status line consults. It
    never calls `stats_open_guarded` (which resumes, resolves and recovers),
    `open_db`, a migration, ingest, a rebuild or a recovery callback.

    1. The maintenance flock is tried SHARED and NON-blocking; busy -> None.
    2. None, touching nothing, when the repair marker, a pending quarantine
       record, an interrupted-rebuild artifact, the durable publication
       marker (pending or failed), or a ``-wal`` / ``-shm`` side file exists.
       Side files are found by ``stat`` only: no raw descriptor is ever opened
       on the database file, so this process's SQLite POSIX locks are never
       released by closing one, and the maintenance drain scanner never sees
       a descriptor this reader left open.
    3. ``file:<path>?mode=ro`` as a URI, ``PRAGMA query_only = 1`` and a
       ``busy_timeout`` of `_STATS_FAILFAST_BUSY_TIMEOUT_MS`; None when
       ``PRAGMA user_version`` is not the current stats epoch, or on any
       SQLite error (a hot rollback journal surfaces as one).
    4. The shared flock covers the checks and the connect and is released
       exactly as the guarded opener releases it, so the reader joins the
       #386 handshake: a destructive maintenance owner drains pre-marker
       handles.

    R10 (a store last closed by a pre-#538 release keeps a WAL header with no
    side files) is narrowed by an epoch probe before the real connect: an
    ``immutable=1`` SQLite connection reads ``user_version`` from the main
    file without the wal-index, so an old-epoch store is refused before a
    read-only WAL open could create ``-shm`` (32 KiB) and ``-wal``. The probe
    is a fast reject only; the locked connection re-checks the epoch. It is
    an SQLite connection, not a raw descriptor: the unix VFS defers closing
    its descriptor while another connection of this process holds a lock on
    the same inode, so it releases no lock (the lock-preservation test pins
    this)."""
    db_path = pathlib.Path(_cctally_core.DB_PATH)
    lock_path = pathlib.Path(_cctally_core.STATS_LOCK_MAINTENANCE_PATH)
    # #787 spec 5.4 (X13): the lock is opened O_RDONLY and never created; a
    # missing lock (or data directory) means no owner has established the
    # store, which this reader reports as unavailable rather than creating.
    try:
        lock_fh = open(lock_path, "r")
    except OSError:
        return None
    try:
        try:
            fcntl.flock(lock_fh, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except OSError:
            return None
        try:
            if (_stats_repair_marker(db_path).exists()
                    or _cctally_db._quarantine_pending_path(db_path).exists()
                    or _stats_rebuild_artifact_bases(db_path)
                    or _stats_publication_marker(db_path).exists()
                    or pathlib.Path(str(db_path) + "-wal").exists()
                    or pathlib.Path(str(db_path) + "-shm").exists()
                    or not db_path.exists()):
                return None
            conn = None
            try:
                epoch = int(_cctally_core.STATS_INDEX_EPOCH)
                if _stats_failfast_epoch_probe(db_path) != epoch:
                    return None
                conn = sqlite3.connect(
                    db_path.as_uri() + "?mode=ro", uri=True,
                    timeout=_STATS_FAILFAST_BUSY_TIMEOUT_MS / 1000.0,
                    **_STATS_CONNECT_KWARGS)
                conn.execute("PRAGMA query_only = 1")
                # Literal SQL: `_STATS_FAILFAST_BUSY_TIMEOUT_MS` (50).
                conn.execute("PRAGMA busy_timeout = 50")
                version = conn.execute("PRAGMA user_version").fetchone()[0]
                if int(version) != epoch:
                    conn.close()
                    return None
                return conn
            except (sqlite3.Error, ValueError):
                if conn is not None:
                    try:
                        conn.close()
                    except sqlite3.Error:
                        pass
                return None
        finally:
            fcntl.flock(lock_fh, fcntl.LOCK_UN)
    finally:
        lock_fh.close()


def _acquire_stats_maintenance_reentrant(path) -> "int | None":
    """Take ``stats.db.maintenance.lock`` EXCLUSIVE unless we already hold it.

    Returns the held fd, or ``None`` when THIS execution context already owns the
    lock (in which case the caller must not release anything).

    #386 Stage 2 review P1-2. ``flock`` conflicts are per open-file-DESCRIPTION
    and apply WITHIN a process: holding SHARED on one fd and then requesting
    EXCLUSIVE on a second fd of the same file blocks the process against itself,
    indefinitely. ``run_stats_ingest`` holds maintenance SHARED across its entire
    cycle, and this helper's caller — the epoch resolver — is reachable from a
    nested ``open_db()`` inside that cycle. Without this check that nested open
    is an unconditional self-deadlock. The corruption detector no longer
    acquires maintenance; its detached worker starts in a fresh process.

    Proceeding on a shared hold is a deliberate, narrow weakening: the caller
    still runs ``_stats_family_drained`` before any physical replacement, which
    is a WHOLE-SYSTEM handle scan and therefore catches any sibling that could
    be harmed. The alternative — hanging forever — is strictly worse.
    """
    if _cctally_core.holds_stats_maintenance():
        return None
    return _heal_flock_blocking(path)


def _release_stats_maintenance_reentrant(fd: "int | None") -> None:
    """Release what ``_acquire_stats_maintenance_reentrant`` took, if anything."""
    if fd is not None:
        _heal_release_maintenance_flock(fd)


def _heal_flock_blocking(path) -> int:
    """Blocking EX flock. Both call sites target STATS_LOCK_MAINTENANCE_PATH, so
    a successful acquire also records the #386 maintenance hold — pair it with
    ``_heal_release_maintenance_flock``, never the plain release.

    Callers must reach this through ``_acquire_stats_maintenance_reentrant``, so
    a context that already owns the lock never requests it a second time.
    """
    _cctally_core.APP_DIR.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            # #997 D9: contended, so the blocking wait is reported as its own
            # phase (a no-op unless a worker installed a progress sink).
            import _lib_rebuild_progress
            with _lib_rebuild_progress.waiting("maintenance-lock"):
                fcntl.flock(fd, fcntl.LOCK_EX)
    except BaseException:
        os.close(fd)
        raise
    if str(path) == str(_cctally_core.STATS_LOCK_MAINTENANCE_PATH):
        _cctally_core.note_stats_maintenance_acquired()
    return fd


def _heal_release_maintenance_flock(fd: int) -> None:
    """Release a stats maintenance flock taken by ``_heal_flock_blocking``.

    Distinct from ``_heal_release_flock`` because that helper is also used for
    the INGEST fd, which carries no maintenance hold to unwind.
    """
    try:
        _cctally_core.note_stats_maintenance_released()
    finally:
        _heal_release_flock(fd)


def _heal_flock_bounded(path, timeout_s: float) -> "int | None":
    """Bounded EX flock. Returns the HELD fd, or ``None`` on timeout.

    #386: this previously returned the OPEN fd *without* the lock held and let
    the caller proceed "best-effort", which meant the heal path described itself
    as serialized while running unserialized — and no caller could tell the two
    outcomes apart, because both were an ``int``.

    The re-entrancy case that motivated the old behaviour is real and is NOT
    solved by simply aborting on timeout: a corruption surfacing from INSIDE a
    ``run_stats_ingest`` cycle already holds ``journal.ingest.lock``, so an
    indefinite (or fail-closed) wait would deadlock the process against itself.
    That case is now detected EXPLICITLY at the call sites via
    ``holds_ingest_lock()`` — the ingester enters ``stats_write_scope(...,
    ingest_lock=True)`` around its cycle — so a timeout here means some OTHER
    holder has it, and failing soft is correct: decline the heal and let a later
    open retry.

    Spec §5.1 says "a timeout aborts the operation rather than continuing
    unlocked". Read literally that would reintroduce the self-deadlock; the
    plan's Stage 2 correction (and this docstring) is the operative version.
    """
    _cctally_core.APP_DIR.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_RDWR | os.O_CREAT, 0o600)
    deadline = time.monotonic() + timeout_s
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return fd
            except (BlockingIOError, OSError):
                if time.monotonic() >= deadline:
                    os.close(fd)
                    return None
                time.sleep(0.02)
    except BaseException:
        os.close(fd)
        raise


def _stats_storm_test_pause(point: str) -> None:
    """Private process-control seam for the #386 stats writer-storm harness.

    Production is a zero-cost string comparison. A test arms one exact point plus
    a marker path, waits for the marker, and then drives the SIGSTOPped child
    from the parent. Mirrors `_cctally_cache._cache_storm_test_pause`, which has
    carried the cache half of this since #344.

    This is the ONLY way to hit spec section 1.1 Gap A's window deterministically:
    the instant after the handle scan says "drained" and before the first rename,
    which is exactly where a new opener must not be able to arrive.
    """
    if os.environ.get("CCTALLY_TEST_STATS_STORM_PAUSE_AT") != point:
        return
    marker = os.environ.get("CCTALLY_TEST_STATS_STORM_MARKER")
    if not marker:
        return
    pathlib.Path(marker).write_text(f"{os.getpid()}\n")
    os.kill(os.getpid(), signal.SIGSTOP)


def _stats_family_drained(path) -> "str | None":
    """``None`` when no handle is open on the stats family; else why not.

    Physical replacement renames files out from under whatever has them mapped.
    SQLite's crash guarantees stop applying at that point (spec §1.2), so the
    drain check is a precondition, not a nicety — and "the platform could not
    tell us" is a refusal, not a pass.
    """
    open_pids = _cctally_db._db_family_open_pids(path)
    if open_pids is None:
        return "could not verify that the database family has no open handles"
    if open_pids:
        return (
            "family is still open in process(es) "
            + ", ".join(str(pid) for pid in sorted(open_pids))
        )
    return None


def _stats_header_unreadable():
    """The typed refusal for a stats.db header that could not be read (#1100):
    AD19's ``unavailable`` refusal, rendering as the existing sentence."""
    import _cctally_store_access
    return _cctally_store_access._unavailable(
        "stats", "unavailable", "stats.db could not be read")


def _stats_header_declares_wal(path) -> bool:
    """Whether the on-disk SQLite header declares WAL read/write versions.

    This deliberately never opens SQLite.  Opening a previous-epoch WAL
    family is already enough to materialize SHM, and the #538 transition
    must prove every old handle is gone before it asks SQLite to convert that
    family to rollback journaling.

    #1100: it never opens the file in this process either.  Closing any
    descriptor on stats.db releases every POSIX lock this process holds on it,
    including another connection's SQLite lock, so the header is read by the
    AD19 child (`_cctally_store_access._stats_header_kind`) in its fresh mode,
    which bypasses cached verdicts.  A positively missing file is not WAL;
    any other stat error, or a header the child could not read from a file
    that still exists, raises AD19's typed refusal: neither proves a
    rollback index.
    """
    import _cctally_store_access
    try:
        os.stat(path)
    except FileNotFoundError:
        return False
    except OSError:
        raise _stats_header_unreadable() from None
    kind = _cctally_store_access._stats_header_kind(
        pathlib.Path(path), fresh=True)
    if kind is None:
        try:
            os.stat(path)
        except FileNotFoundError:
            return False
        except OSError:
            pass
        raise _stats_header_unreadable()
    return kind == "wal"


def _stats_legacy_wal_family_present(path) -> bool:
    """Whether `path` still carries any part of the retired stats WAL mode.

    The sidecars are checked first: either one already proves the legacy
    family, so the header child is spawned only when neither exists."""
    path = pathlib.Path(path)
    return (
        pathlib.Path(f"{path}-wal").exists()
        or pathlib.Path(f"{path}-shm").exists()
        or _stats_header_declares_wal(path)
    )


def _require_stats_legacy_wal_cold(path) -> None:
    """Fail before opening/converting a previous-epoch stats WAL family."""
    if not _stats_legacy_wal_family_present(path):
        return
    blocked = _stats_family_drained(path)
    if blocked is None:
        return
    raise _cctally_db.StatsEpochMismatchError(
        "stats.db still uses the retired WAL format and cannot cross the "
        f"rollback-journal epoch while its old family is live ({blocked}). "
        "Stop and restart the dashboard and every older cctally process, then "
        "retry; the existing stats.db/WAL/SHM bytes were left untouched."
    )


def _heal_release_flock(fd: int) -> None:
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _probe_stats_ok(path) -> bool:
    """Raw read-only probe (NEVER ``open_db`` — no schema/heal side effects) of
    whether stats.db opens cleanly. Used for the locked re-check."""
    if not path.exists():
        return False
    try:
        c = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            # Force SQLite to read the database header.  A constant-only
            # ``SELECT 1`` can succeed on Linux without touching a corrupt file,
            # falsely reporting that a sibling already healed the index.
            c.execute("PRAGMA schema_version").fetchone()
        finally:
            c.close()
        return True
    except sqlite3.DatabaseError:
        return False


def _probe_stats_integrity_ok(path) -> bool:
    """Positive whole-index re-check for a post-query corruption report.

    The ordinary locked probe intentionally stays cheap because it serves the
    open-time boundary.  A dashboard leg has already observed a corruption
    error after that boundary, so its sibling-healed re-check must exercise the
    index B-trees rather than repeat ``PRAGMA schema_version``.
    """

    if not path.exists():
        return False
    try:
        c = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            rows = c.execute("PRAGMA quick_check").fetchall()
        finally:
            c.close()
        return rows == [("ok",)]
    except sqlite3.DatabaseError:
        return False


def _stats_heal_hook(
    store: str,
    exc: Exception,
    *,
    post_query: bool = False,
) -> bool:
    """Admit classifier-gated stats corruption recovery without maintenance.

    False means the trigger is ineligible before admission: a non-corruption
    ``DatabaseError`` (BUSY / disk-full / permission), the dev-on-prod guard,
    re-entrancy, or no journal. An eligible trigger durably elects or coalesces
    onto one detached worker and raises ``StatsHealDeferred`` immediately. The
    worker owns the maintenance wait, authoritative probe, forensics and
    classifier confirmation before any rebuild.

    It can also RAISE ``_cctally_db.StatsPublicationFailedError`` (#496 S1 F1),
    and both callers depend on that: ``_cctally_tui._tui_heal_post_query_stats``
    catches it and degrades, while ``_cctally_core.open_db`` deliberately lets
    it propagate. The heal that replaced the index and then failed to validate
    it must report that itself, because ``open_db``'s decline branch would tell
    the user the database "is never auto-recreated" — false once replacement
    has occurred."""
    global _HEAL_ACTIVE
    # #787 spec 5.1: owner entry, guarded in its own frame.
    _cctally_core.require_capability("MAINTENANCE", entry="_stats_heal_hook")
    if store != "stats":
        return False
    if not _cctally_db._is_sqlite_corruption_error(exc):
        return False  # BUSY / disk-full / permission / SQL error — never heal
    if _HEAL_ACTIVE:
        return False
    path = _cctally_core.DB_PATH
    if _cctally_db._would_block_prod_stats(path):
        print(
            "[heal] refusing to auto-heal the prod stats.db from a dev checkout; "
            "run the installed binary or `cctally db repair --db stats --yes`.",
            file=sys.stderr,
        )
        return False
    # No journal content ⇒ nothing to rebuild FROM. A rebuild would produce an
    # EMPTY index — data loss for a pre-cutover corrupt DB whose legacy history
    # was never journaled (spec §9: `db repair` is the transitional path there).
    # Decline so open_db raises its guided StatsDbCorruptError → `db repair`.
    import _cctally_journal
    hw = _cctally_journal.journal_high_water()
    if hw is None or hw[1] == 0:
        return False
    import _lib_bulk_pass
    if _lib_bulk_pass.capture_active():
        # #1157 §3.3: a `_bulk-pass` child records the structured request
        # for the parent, before the private reservation election (the
        # parent's replay elects and launches, `replay_captured_stats_heal`).
        request = _build_stats_heal_request(
            exc, None, post_query=post_query, high_water=hw,
        )
        _lib_bulk_pass.capture_launch("stats-corruption-heal", {
            "request": request,
            "probe": "post_query" if post_query else "open",
        })
        raise _cctally_db.StatsHealDeferred(
            "captured", heal_id=str(request["healId"]), forensics_path=None)
    _HEAL_ACTIVE = True
    try:
        # #530: admission is the FIRST contended operation. The detector never
        # asks for maintenance — even non-blockingly — because a rotating set of
        # shared hook owners can otherwise make every caller lose before a
        # durable request exists. The elected fresh worker owns the authoritative
        # maintenance wait, classifier probe, forensics and rebuild.
        request = _build_stats_heal_request(
            exc, None, post_query=post_query, high_water=hw,
        )
        outcome, active_request = _elect_and_launch_stats_heal(request)
        # F15 (#496 S3 §7). Detachment supplies the timing for free: report at
        # admission, naming the elected heal id. Forensics now belongs to the
        # detached owner so it can capture evidence only after maintenance has
        # drained and before any publication mutation.
        bundle = active_request.get("forensicsPath")
        if outcome in ("failed", "deferred"):
            print(
                f"[heal] stats.db is corrupt ({exc}); nothing was replaced by "
                "this command. Recovery could not be durably admitted; a "
                "later open will retry.",
                file=sys.stderr,
            )
        else:
            evidence = (
                f"Forensics: {bundle}."
                if bundle
                else "Forensics will be captured by that owner before recovery."
            )
            print(
                f"[heal] stats.db is corrupt ({exc}); nothing was replaced by "
                f"this command. Recovery was admitted to run in the background "
                f"as heal {active_request.get('healId') or request['healId']}. "
                f"{evidence}",
                file=sys.stderr,
            )
        # Escalation is REPORT-ONLY: no halt, and no throttle beyond the
        # admission marker's existing retry interval. Halting auto-heal after
        # N occurrences was considered and rejected (§3 Q4).
        recurrence = stats_heal_recurrence()
        if recurrence >= _STATS_HEAL_RECURRENCE_THRESHOLD:
            days = int(_STATS_HEAL_RECURRENCE_WINDOW_S // 86400)
            print(
                f"[heal] this is a recurring stats.db corruption: "
                f"{recurrence} heals in the last {days} days. The heal still "
                f"runs; the bundles in {_cctally_core.LOG_DIR} and the events "
                f"in {_stats_heal_ring_path()} are the evidence to report.",
                file=sys.stderr,
            )
        # The heal no longer runs on the caller's thread, so it no longer has
        # a boolean to return. The signal derives from `BaseException` for the
        # reason `StatsRebuildDeferred` records: a broad `except Exception`
        # fallback would turn "the index is being rebuilt" into a misleading
        # partial report.
        raise _cctally_db.StatsHealDeferred(
            outcome,
            heal_id=str(active_request.get("healId") or request["healId"]),
            forensics_path=active_request.get("forensicsPath"),
        )
    except Exception as heal_exc:
        print(f"[heal] stats.db auto-heal failed: {heal_exc}", file=sys.stderr)
        # A post-publication validation failure has ALREADY replaced the index.
        # Declining here sends `open_db` to its pre-existing branch, which tells
        # the user the database "is never auto-recreated" and to run
        # `db repair --db stats --yes` — both false once replacement occurred.
        # The durable marker makes the NEXT process say the right thing; the
        # process that caused the failure must say it too (#496 S1 F1).
        # Narrow by construction: it fires only on a `failed` marker, so every
        # other heal failure keeps its existing behaviour.
        _raise_settled_publication_failure(path)
        return False
    finally:
        _HEAL_ACTIVE = False


HEAL_HOOK = _stats_heal_hook


def _elect_and_launch_stats_heal(request: dict) -> "tuple[str, dict]":
    """Elect (or coalesce onto) one detached heal for ``request`` and launch
    it under no lock: ``(outcome, active_request)``. Shared by the hook and
    the parent's replay of a `_bulk-pass` child's captured heal (#1157).

    #1157 §3.5: in a dashboard the heal worker takes the high-memory
    admission slot first; while another such child is live the request is
    ``deferred`` with nothing filed, and the next detection asks again."""
    import _lib_child_admission
    with _lib_child_admission.launch_slot(
            "stats-corruption-heal",
            coalesce_key=STATS_CORRUPTION_HEAL_COMMAND) as slot:
        if slot is None:
            return "deferred", request
        return _elect_and_launch_admitted_stats_heal(request)


def _elect_and_launch_admitted_stats_heal(
        request: dict) -> "tuple[str, dict]":
    admission_event = {
        **build_stats_heal_event(request, "pending-classification"),
        "outcome": "admitted",
        "coalescedDetections": 0,
    }
    reservation, elected_request = _reserve_stats_corruption_heal(
        request, admission_event=admission_event,
    )
    if reservation == "reserved":
        active_request = elected_request or request
    elif reservation in ("pending", "retry-elected"):
        # The elected request and coalesced count were read and updated
        # while admission was still held. Never reconstruct identity from
        # a marker that the worker may not have written yet or may already
        # have removed. `retry-elected` (#1012) keeps that request too: it
        # only adds a same-request contender.
        active_request = elected_request or request
    else:
        active_request = request
    # Spawn under no lock. A worker is launched only for the elected
    # request; pending callers coalesce and failed admission stays retryable.
    return complete_stats_corruption_heal(reservation), active_request


def replay_captured_stats_heal(payload: dict) -> str:
    """#1157 §3.3: the parent's launch of a heal a `_bulk-pass` child
    captured: the same eligibility, election and launch as the hook, from
    the child's structured request. Returns the launch outcome."""
    global _HEAL_ACTIVE
    _cctally_core.require_capability(
        "MAINTENANCE", entry="replay_captured_stats_heal")
    request = dict(payload.get("request") or {})
    if not request.get("healId"):
        return "failed"
    if _cctally_db._would_block_prod_stats(_cctally_core.DB_PATH):
        return "refused"
    if _HEAL_ACTIVE:
        return "pending"
    _HEAL_ACTIVE = True
    try:
        outcome, _active = _elect_and_launch_stats_heal(request)
        return outcome
    finally:
        _HEAL_ACTIVE = False


# --------------------------------------------------------------------------
# #496 S3 §6 — the detached corruption heal
# --------------------------------------------------------------------------
#
# The hook files a preliminary REQUEST; a detached worker captures forensics
# and does the rebuild. Admission copies the three layers of
# `defer_stats_epoch_rebuild` — a
# non-blocking admission flock whose loser returns immediately, a pending
# marker with a retry window, and a worker-active probe that refreshes the
# marker instead of spawning a duplicate — over its OWN files, so the two
# deferrals can never suppress each other.
#
# The epoch path's marker is an empty touched file. This one is a durable JSON
# document, because the worker runs later and in another process and needs
# facts the hook established at detection: the heal id that correlates the
# durable event record, the trigger evidence, the journal information to
# revalidate, and — load-bearing — WHICH PROBE to run. The elected worker
# enriches that same marker with its forensics bundle before publication.
# A `post_query` detection was established by a failed `quick_check` against a
# file SQLite opens happily, so a worker that always used the cheap readability
# probe would exit on exactly the readable-but-corrupt population this
# architecture exists to serve.

STATS_CORRUPTION_HEAL_COMMAND = "_stats-corruption-heal"
_STATS_HEAL_RETRY_SECONDS = 60.0
_STATS_HEAL_WORKER_MAINTENANCE_WAIT_S = 120.0
_STATS_HEAL_ADMISSION_WAIT_S = 0.75
_STATS_HEAL_ADMISSION_RING_WAIT_S = 0.25
_STATS_HEAL_PROBE_INTEGRITY = "integrity"
_STATS_HEAL_PROBE_READABILITY = "readability"


def _stats_heal_path(name: str) -> pathlib.Path:
    return pathlib.Path(_cctally_core.APP_DIR) / name


def _stats_heal_marker_path() -> pathlib.Path:
    return _stats_heal_path("stats-corruption-heal.pending")


def _stats_heal_admission_path() -> pathlib.Path:
    return _stats_heal_path("stats-corruption-heal.admission.lock")


def _stats_heal_worker_path() -> pathlib.Path:
    return _stats_heal_path("stats-corruption-heal.worker.lock")


def _stats_heal_claim_path() -> pathlib.Path:
    """#1012: taken only by heal workers, before the worker lock."""
    return _stats_heal_path("stats-corruption-heal.claim.lock")


def _stats_heal_log_path() -> pathlib.Path:
    return pathlib.Path(_cctally_core.LOG_DIR) / "stats-corruption-heal.log"


def _new_heal_id() -> str:
    """A collision-free correlation id readable in a log line."""
    return (
        dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        + "-"
        + os.urandom(4).hex()
    )


def _build_stats_heal_request(
    exc: BaseException,
    forensics,
    *,
    post_query: bool,
    high_water,
) -> dict:
    """The durable request the worker acts on (#496 S3 §6)."""
    return {
        "schemaVersion": 1,
        "healId": _new_heal_id(),
        "detectedAtUtc": _cctally_core.now_utc_iso(),
        "postQuery": bool(post_query),
        "probeKind": (
            _STATS_HEAL_PROBE_INTEGRITY
            if post_query
            else _STATS_HEAL_PROBE_READABILITY
        ),
        "triggerError": _cctally_db._bounded_forensics_text(
            exc, _cctally_db._FORENSICS_EXCEPTION_MESSAGE_MAX
        ),
        "triggerType": type(exc).__name__,
        "triggerSqliteErrorCode": getattr(exc, "sqlite_errorcode", None),
        "triggerSqliteErrorName": getattr(exc, "sqlite_errorname", None),
        "forensicsPath": (
            str(forensics.path)
            if forensics is not None and forensics.path is not None
            else None
        ),
        "forensicsDisposition": (
            forensics.disposition.value if forensics is not None else None
        ),
        "journalHighWater": (
            [str(high_water[0]), int(high_water[1])]
            if high_water is not None
            else None
        ),
    }


def _stats_heal_trigger_exception(request: dict) -> BaseException:
    """Reconstitute the classified SQLite trigger for worker-side forensics."""
    exc_type = getattr(
        sqlite3, str(request.get("triggerType") or "DatabaseError"),
        sqlite3.DatabaseError,
    )
    if not isinstance(exc_type, type) or not issubclass(
        exc_type, sqlite3.DatabaseError
    ):
        exc_type = sqlite3.DatabaseError
    exc = exc_type(str(request.get("triggerError") or "database is malformed"))
    for attr, key in (
        ("sqlite_errorcode", "triggerSqliteErrorCode"),
        ("sqlite_errorname", "triggerSqliteErrorName"),
    ):
        value = request.get(key)
        if value is not None:
            try:
                setattr(exc, attr, value)
            except (AttributeError, TypeError):
                pass
    return exc


def _persist_stats_heal_request(request: dict) -> bool:
    """Durably enrich the elected request without changing its identity.

    The worker calls this while holding maintenance, ingest and retention
    SHARED, after forensics and before any publication mutation. A crash after
    the write therefore leaves the durable marker naming the evidence bundle;
    a failed write declines recovery rather than stranding an unreferenced
    bundle and proceeding destructively.
    """
    fd = _heal_flock_bounded(_stats_heal_admission_path(), 10.0)
    if fd is None:
        return False
    try:
        current = _read_stats_heal_request()
        if not current or current.get("healId") != request.get("healId"):
            return False
        # Coalescers update the preliminary marker under admission. Preserve
        # their newest count when the worker enriches its older in-memory copy.
        request["coalescedDetections"] = int(
            current.get("coalescedDetections") or 0
        )
        try:
            _cctally_db._atomic_write_private_json(
                _stats_heal_marker_path(), request
            )
        except OSError:
            return False
        return True
    finally:
        _heal_release_flock(fd)


def _read_stats_heal_request() -> "dict | None":
    try:
        payload = json.loads(_stats_heal_marker_path().read_text())
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _unlink_stats_heal_marker() -> None:
    try:
        _stats_heal_marker_path().unlink()
    except FileNotFoundError:
        pass


def _stats_heal_worker_active() -> bool:
    """Whether a heal worker may be running, decided from its records.

    #1012: true unless ownership is positively ``absent``, so a live heal
    whose identity cannot be confirmed keeps the maintenance-timeout message
    it had under the old lock probe. It takes no lock (neither the worker lock
    nor the claim lock) and writes nothing: the old try-lock, landing at a
    worker's claim instant, made that worker exit ``busy``.
    """
    return _rebuild_worker_ownership("heal") != "absent"


def _log_stats_heal(
    outcome: str, *, heal_id: "str | None" = None,
    error: BaseException | None = None,
) -> None:
    """Append one path-safe worker result line.

    Follows `stats-epoch-rebuild.log`'s restraint for exception text: the class
    plus a numeric SQLite/OS code, never free-form message text that may carry
    private paths. The heal id is our own generated token and carries nothing.
    """
    try:
        log_path = _stats_heal_log_path()
        log_path.parent.mkdir(parents=True, exist_ok=True)
        detail = ""
        if heal_id:
            detail += f" heal={heal_id}"
        if error is not None:
            code = getattr(error, "sqlite_errorcode", None)
            if code is None:
                code = getattr(error, "errno", None)
            detail += f" error={type(error).__name__}"
            if code is not None:
                detail += f" code={int(code)}"
        line = (
            f"{_cctally_core.now_utc_iso()} worker=stats-corruption-heal "
            f"result={outcome}{detail}\n"
        ).encode("utf-8")
        fd = os.open(log_path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, line)
        finally:
            os.close(fd)
    except Exception:
        pass


def _reserve_stats_corruption_heal(
    request: dict, *, admission_event: "dict | None" = None,
) -> "tuple[str, dict | None]":
    """Elect one recovery owner before any maintenance acquisition.

    The preliminary marker bridges detector to worker and contains no
    forensics path yet. When supplied, ``admission_event`` is appended before
    the admission flock is released, so a coalescer cannot observe the marker
    before the one occurrence event it increments exists. The worker later
    captures forensics under maintenance/ingest/retention and durably enriches
    the same marker before any publication mutation.

    Returns ``(status, elected_request)``. The elected identity is read and any
    coalesced count is persisted while this function still owns admission; a
    caller never has to race a later marker read. Admission is bounded well
    below the old five-second maintenance wait. It succeeds only when both the
    marker and its required occurrence event are durable.
    """
    try:
        pathlib.Path(_cctally_core.APP_DIR).mkdir(parents=True, exist_ok=True)
        admission_fd = _heal_flock_bounded(
            _stats_heal_admission_path(), _STATS_HEAL_ADMISSION_WAIT_S
        )
    except OSError:
        return ("failed", None)
    if admission_fd is None:
        return ("failed", None)
    try:
        marker = _stats_heal_marker_path()
        try:
            age = time.time() - marker.stat().st_mtime
        except FileNotFoundError:
            age = None
        except OSError:
            return ("failed", None)
        if age is not None and age < _STATS_HEAL_RETRY_SECONDS:
            elected = _read_stats_heal_request()
            if not elected:
                return ("failed", None)
            elected = dict(elected)
            elected["coalescedDetections"] = int(
                elected.get("coalescedDetections") or 0
            ) + 1
            try:
                _cctally_db._atomic_write_private_json(marker, elected)
            except OSError:
                return ("failed", None)
            # The marker is the eventual source of truth for this count. Keep
            # the in-flight event current when its short prompt-safe ring bound
            # is available; the worker reconciles it before marker removal.
            update_stats_heal_event(
                str(elected.get("healId") or ""),
                wait_s=_STATS_HEAL_ADMISSION_RING_WAIT_S,
                coalescedDetections=elected["coalescedDetections"],
            )
            return ("pending", elected)
        ownership = _rebuild_worker_ownership("heal")
        kept = (_read_stats_heal_request()
                if ownership == "owned" or (ownership == "uncertain"
                                            and age is not None) else None)
        if ownership == "owned" or kept:
            # `owned`: a real rebuild outlives the marker retry interval.
            # Refresh the admission stamp instead of launching a process that
            # can only lose the claim and exit. `uncertain` (#1012): the heal
            # may still be live (a null recorded birth, a `ps` failure), and
            # replacing its request would make that worker's persist and
            # finalize refuse it. Keep the elected request, coalesce onto it,
            # and launch a same-request contender (`retry-elected`): the claim
            # protocol makes it hand off to a live owner or take over from a
            # dead one. With no marker, or an unreadable one, there is no
            # request to keep (a corrupt marker carries no healId a live
            # worker could still persist or finalize against), so an
            # uncertain record admits a new one below (its worker hands off
            # the same way); otherwise an unreadable state or marker would
            # fail every admission and nothing would ever launch the worker
            # that archives it. `owned` keeps failing on an unreadable
            # marker: its live worker still holds the request.
            if not kept:
                return ("failed", None)
            elected = dict(kept)
            elected["coalescedDetections"] = int(
                elected.get("coalescedDetections") or 0
            ) + 1
            try:
                _cctally_db._atomic_write_private_json(marker, elected)
            except OSError:
                return ("failed", None)
            update_stats_heal_event(
                str(elected.get("healId") or ""),
                wait_s=_STATS_HEAL_ADMISSION_RING_WAIT_S,
                coalescedDetections=elected["coalescedDetections"],
            )
            return ("pending" if ownership == "owned" else "retry-elected",
                    elected)
        stale_request = _read_stats_heal_request() if age is not None else None
        if stale_request:
            if not update_stats_heal_event(
                str(stale_request.get("healId") or ""),
                wait_s=_STATS_HEAL_ADMISSION_RING_WAIT_S,
                outcome="stale-retried",
                coalescedDetections=int(
                    stale_request.get("coalescedDetections") or 0
                ),
            ):
                return ("failed", None)
        admitted = dict(request)
        admitted["coalescedDetections"] = 0
        # #997 D8: date the unresolved condition, not this request. A stale
        # request replaced as `stale-retried` hands its date on, so the
        # pending age never restarts across retries.
        admitted["firstUnresolvedAt"] = (
            (stale_request.get("firstUnresolvedAt")
             or stale_request.get("detectedAtUtc"))
            if stale_request else None
        ) or request.get("firstUnresolvedAt") or request.get(
            "detectedAtUtc") or _cctally_core.now_utc_iso()
        try:
            _cctally_db._atomic_write_private_json(marker, admitted)
        except OSError:
            return ("failed", None)
        # Keep the marker and its one occurrence event inside the same
        # admission critical section. A coalescing detector cannot observe the
        # marker before the event it must increment exists.
        event = admission_event or {
            **build_stats_heal_event(admitted, "pending-classification"),
            "outcome": "admitted",
            "coalescedDetections": 0,
        }
        if not append_stats_heal_event(
            event, wait_s=_STATS_HEAL_ADMISSION_RING_WAIT_S
        ):
            _unlink_stats_heal_marker()
            return ("failed", None)
        return ("reserved", admitted)
    finally:
        _heal_release_flock(admission_fd)


def reserve_stats_corruption_heal(
    request: dict, *, admission_event: "dict | None" = None,
) -> str:
    """Compatibility wrapper returning only the admission status."""
    # #787 spec 5.1: owner entry, guarded in its own frame.
    _cctally_core.require_capability("LAUNCH", entry="reserve_stats_corruption_heal")
    status, _elected = _reserve_stats_corruption_heal(
        request, admission_event=admission_event,
    )
    return status


def complete_stats_corruption_heal(reservation: str) -> str:
    """Phase 3 of the deferral: spawn the worker a reservation admitted.

    Takes no lock: the spawn need not occur under any, and the maintenance hold
    must already have been released so the worker can take it exclusive. A
    reservation other than `reserved` or `retry-elected` is returned
    unchanged, so a coalesced or failed admission reports exactly what it
    reported before the split.

    `retry-elected` (#1012) launches a contender for the EXISTING request of
    an owner whose identity could not be confirmed. It differs from
    `reserved` only on failure: the marker may belong to a live worker, so a
    failed spawn is recorded in the ledger but the marker is kept, and the
    result is `pending` (as is a withheld launch: launch capacity, or a
    contender already waiting on the same owner).
    """
    if reservation not in ("reserved", "retry-elected"):
        return reservation
    # #997 D8 launch: the reservation is persisted under the admission flock
    # before the spawn, and the child's identity filled under it after. The
    # spawn itself stays outside the flock, as before, so a detection racing
    # it can still coalesce; the ledger is keyed by launch id, so the child
    # acknowledging first is harmless. Without the flock the worker's own
    # acknowledgement records the launch.
    launch_id = _new_launch_id()
    reserve = []
    _with_heal_admission(lambda: reserve.append(_spawner_reserve(
        "heal", launch_id, _cctally_core.now_utc_iso())))
    if reserve == ["withheld"]:
        # Launch capacity, or (#1012) a contender that has not started
        # already waits on an owner not proven gone: the admitted request
        # stays pending (its marker is kept) and nothing is spawned; a later
        # detection retries it.
        return "pending"
    pid = _spawn_rebuild_worker(STATS_CORRUPTION_HEAL_COMMAND, launch_id)
    if pid is not None:
        _with_heal_admission(lambda: _spawner_fill(
            "heal", launch_id, pid, _cctally_core.now_utc_iso()))
        return "spawned"
    if reservation == "retry-elected":
        # The elected request may still belong to a live worker: record the
        # failed start, keep its marker, and leave the request pending.
        _with_heal_admission(lambda: _spawner_fill(
            "heal", launch_id, None, _cctally_core.now_utc_iso()))
        return "pending"
    # Drop our own marker so the next detection is admitted immediately rather
    # than waiting out the retry window. Done under the admission flock, as it
    # was before the split, so no concurrent caller can coalesce onto a marker
    # that is about to disappear. If the flock is unavailable the marker stays
    # and the retry window clears it — the retryable direction.
    _unlink_stats_heal_marker_under_admission(launch_id=launch_id)
    return "failed"


def _with_heal_admission(action):
    """Run ``action`` under the heal admission flock (bounded); ``None``
    when the flock could not be had."""
    try:
        fd = _heal_flock_bounded(
            _stats_heal_admission_path(), _STATS_HEAL_ADMISSION_WAIT_S)
    except OSError:
        return None
    if fd is None:
        return None
    try:
        action()
        return True
    finally:
        _heal_release_flock(fd)


def _unlink_stats_heal_marker_under_admission(
    launch_id: "str | None" = None,
) -> bool:
    """Settle a spawn failure with the final count before allowing retry."""
    admission_fd = _heal_flock_bounded(
        _stats_heal_admission_path(), _STATS_HEAL_ADMISSION_WAIT_S
    )
    if admission_fd is None:
        return False
    try:
        if launch_id is not None:
            # #997 D8: a confirmed spawn failure is a recorded failed start.
            _spawner_fill("heal", launch_id, None, _cctally_core.now_utc_iso())
        current = _read_stats_heal_request()
        if current:
            heal_id = str(current.get("healId") or "")
            if not update_stats_heal_event(
                heal_id,
                wait_s=_STATS_HEAL_ADMISSION_RING_WAIT_S,
                outcome="spawn-failed",
                coalescedDetections=int(
                    current.get("coalescedDetections") or 0
                ),
            ):
                return False
        _unlink_stats_heal_marker()
        return True
    finally:
        _heal_release_flock(admission_fd)


def _finalize_stats_heal_request(heal_id: str) -> bool:
    """Reconcile the elected count and remove its marker atomically.

    A coalescer may update the marker after the worker's in-memory request was
    read. The worker therefore takes admission once more, copies the final
    count into the already-durable occurrence event, and only then unlinks the
    marker. If the event cannot be updated, the marker stays retryable.
    """
    fd = _heal_flock_bounded(_stats_heal_admission_path(), 10.0)
    if fd is None:
        return False
    try:
        current = _read_stats_heal_request()
        if not current:
            return True
        if str(current.get("healId") or "") != heal_id:
            return False
        if not update_stats_heal_event(
            heal_id,
            coalescedDetections=int(
                current.get("coalescedDetections") or 0
            ),
        ):
            return False
        _unlink_stats_heal_marker()
        return True
    finally:
        _heal_release_flock(fd)


def defer_stats_corruption_heal(request: dict) -> str:
    """Schedule one retryable detached corruption heal without blocking.

    The composed form of the two phases above, kept for direct callers. The
    auto-heal hook calls the phases separately so it can attach the admission
    event and report the elected occurrence.
    """
    return complete_stats_corruption_heal(
        reserve_stats_corruption_heal(request)
    )


#: #997 D10: why the last `_run_stats_corruption_heal` in this process
#: declined an unconfirmed heal (its forensics reason), for the run state;
#: only `integrity_check_ok` classifies clean. Reset by the worker per run.
_last_heal_decline_reason: "str | None" = None


def _run_stats_corruption_heal(request: dict) -> str:
    """The worker's body, under its own maintenance-EXCLUSIVE hold.

    Three orderings here are load-bearing (#496 S3 §6):

    * the authoritative probe runs UNDER exclusive, not before it, because
      epoch rebuilds, operator rebuilds and other maintenance classes hold
      distinct worker flocks and would otherwise race it;
    * the no-journal guard is re-checked under the lock, because the hook
      checked it before spawning and `rebuild_stats_index` accepts a `None`
      high-water and would build an EMPTY scratch — rebuilding a pre-cutover
      index to empty is exactly the silent data loss that guard exists to
      prevent;
    * the probe is the one the DETECTION established, carried in the request.
    """
    global _last_heal_decline_reason
    import _cctally_journal

    path = _cctally_core.DB_PATH
    heal_id = str(request.get("healId") or "")
    if _cctally_db._would_block_prod_stats(path):
        return "prod-refused"
    maint_fd = _heal_flock_bounded(
        _cctally_core.STATS_LOCK_MAINTENANCE_PATH,
        _STATS_HEAL_WORKER_MAINTENANCE_WAIT_S,
    )
    if maint_fd is None:
        return "maintenance-busy"
    _cctally_core.note_stats_maintenance_acquired()
    try:
        probe = (
            _probe_stats_integrity_ok
            if str(request.get("probeKind") or "")
            == _STATS_HEAL_PROBE_INTEGRITY
            else _probe_stats_ok
        )
        if probe(path):
            # F4's second point: a re-probe under a lock the hook never held
            # finds the index intact, so nothing is replaced.
            return "declined-readable"
        high_water = _cctally_journal.journal_high_water()
        if high_water is None or high_water[1] == 0:
            return "declined-no-journal"
        if holds_ingest_lock():
            ingest_fd = None
        else:
            ingest_fd = _heal_flock_bounded(
                _cctally_core.JOURNAL_INGEST_LOCK_PATH, 10.0
            )
            if ingest_fd is None:
                return "ingest-busy"
        # #530 moves the complete evidence/classification phase into the elected
        # worker. It owns maintenance -> ingest -> retention before capturing
        # forensics, then durably enriches the request marker before any
        # publication mutation. The marker is cleared last by the caller.
        import _cctally_retention

        try:
            with _cctally_retention.retention_shared(label="stats heal worker"):
                trigger_exc = _stats_heal_trigger_exception(request)
                forensics = _cctally_db.write_corruption_forensics(
                    path,
                    db_label="stats",
                    trigger_origin="corruption-heal",
                    trigger_exception=trigger_exc,
                    return_result=True,
                )
                enriched = dict(request)
                enriched["forensicsPath"] = (
                    str(forensics.path)
                    if forensics is not None and forensics.path is not None
                    else None
                )
                enriched["forensicsDisposition"] = (
                    forensics.disposition.value
                    if forensics is not None else None
                )
                confirmed = (
                    forensics is not None
                    and forensics.disposition
                    is _cctally_db.CorruptionProbeDisposition.CONFIRMED
                    and forensics.path is not None
                )
                disposition = "confirmed" if confirmed else "unconfirmed"
                reason = (
                    forensics.reason if forensics is not None else "unavailable"
                )
                if not _persist_stats_heal_request(enriched):
                    update_stats_heal_event(
                        heal_id,
                        disposition=disposition,
                        forensicsPath=enriched.get("forensicsPath"),
                        outcome="request-persist-failed",
                        declineReason="request marker could not be enriched",
                    )
                    return "request-persist-failed"
                request = enriched
                update_stats_heal_event(
                    heal_id,
                    disposition=disposition,
                    forensicsPath=request.get("forensicsPath"),
                    coalescedDetections=int(
                        request.get("coalescedDetections") or 0
                    ),
                    outcome=("confirmed" if confirmed else "declined-unconfirmed"),
                    declineReason=(None if confirmed else reason),
                )
                if not confirmed:
                    _last_heal_decline_reason = reason
                    return "declined-unconfirmed"
                import _cctally_completion
                obligation_failure = None
                with stats_write_scope("maintenance-heal"):
                    try:
                        result = _cctally_journal.rebuild_stats_index(
                            context=_cctally_journal.RebuildContext(
                                trigger="corruption-heal",
                                trigger_error=str(
                                    request.get("triggerError") or ""),
                                forensics_path=request.get("forensicsPath"),
                            ),
                            high_water=high_water,
                            complete_derivation=True,
                        )
                    except _cctally_completion.ResidualObligationNotDurable \
                            as exc:
                        # Fix round K11 (K9K10-R7): the healed index IS
                        # published; only its residual obligation is lost.
                        obligation_failure = exc
                        result = getattr(exc, "result", None)
        finally:
            if ingest_fd is not None:
                _heal_release_flock(ingest_fd)
        _record_stats_heal_outcome(heal_id, "rebuilt", result=result,
                                   error=obligation_failure)
        if obligation_failure is not None:
            return STATS_HEAL_RESIDUAL_NOT_DURABLE
        return "success"
    finally:
        _heal_release_maintenance_flock(maint_fd)


def _stats_heal_worker_body(result: dict) -> bool:
    """The heal worker's work under its flock, after its run is recorded.

    Fills ``result`` with the run's primary ``outcome``, its separate
    ``finalization`` (``done`` | ``pending``; #997 D10) and, for a declined
    unconfirmed heal, the ``declineReason``. Returns whether it published.
    """
    global _last_heal_decline_reason
    request = _read_stats_heal_request()
    if not request:
        _unlink_stats_heal_marker()
        _log_stats_heal("no-request")
        result.update(outcome="no-request", finalization="done")
        return False
    heal_id = str(request.get("healId") or "")
    _last_heal_decline_reason = None
    try:
        prepare_stats_rebuild()
        outcome = _run_stats_corruption_heal(request)
    except (_cctally_db.StatsRebuildDeferred, Exception) as exc:
        # Retryable: the marker stays so a later detection is admitted
        # once its retry window expires.
        _record_stats_heal_outcome(heal_id, "failed", error=exc)
        _log_stats_heal("error", heal_id=heal_id, error=exc)
        result.update(outcome="failed")
        return False
    result.update(outcome=outcome, declineReason=(
        _last_heal_decline_reason if outcome == "declined-unconfirmed"
        else None))
    if outcome in ("maintenance-busy", "ingest-busy"):
        _log_stats_heal(outcome, heal_id=heal_id)
        return False
    # Fix round K11 (K9K10-R7): a heal that published but lost its
    # residual obligation is a heal; its ring outcome is already
    # recorded (with the obligation error) and it wakes like a success.
    published = outcome in ("success", STATS_HEAL_RESIDUAL_NOT_DURABLE)
    if not published:
        _record_stats_heal_outcome(heal_id, outcome)
    if not _finalize_stats_heal_request(heal_id):
        _log_stats_heal("finalization-pending", heal_id=heal_id)
        result.update(finalization="pending")
        return False
    result.update(finalization="done")
    _log_stats_heal(outcome, heal_id=heal_id)
    return published


#: Fix round K11 (K9K10-R7): the heal published the rebuilt index, but its
#: residual-derivation obligation could not be made durable. The heal is
#: done (the request is finalized and the publication wake posted); the ring
#: records the rebuild with the obligation error, and the worker log says so.
STATS_HEAL_RESIDUAL_NOT_DURABLE = "rebuilt-residual-not-durable"


def cmd_stats_corruption_heal_internal(args) -> int:
    """Hidden detached worker: heal one corrupt stats index exactly once."""
    del args
    healed = False
    # #1012: the claim lock, then the worker lock; a loser records `busy`
    # only against a live started owner (spec 5.3).
    claim = _claim_rebuild_worker("heal")
    if isinstance(claim, str):
        return 0
    try:
        # #997 D8: record the run (and any dead predecessor) before any work;
        # a run that cannot be recorded does none.
        run = _WorkerRun("heal")
        if not run.begin():
            return 0
        result = {"outcome": "failed", "finalization": None,
                  "declineReason": None}
        try:
            healed = _stats_heal_worker_body(result)
            return 0
        finally:
            run.finish(result["outcome"],
                       finalization=result["finalization"],
                       decline_reason=result["declineReason"])
    finally:
        _release_rebuild_worker_claim(claim)
        if healed:
            # #825/#832 spec 4.3 revision 2: the healed index posts its
            # completion wake, with the worker and claim locks released.
            import _cctally_completion
            _cctally_completion.post_publication_wake()


# --------------------------------------------------------------------------
# F6 — the bounded durable heal ring (#496 S3 §7)
# --------------------------------------------------------------------------
#
# Stderr alone does not work as the accountability channel: the statusline's
# background writer forks with stderr at `/dev/null` and wraps its body in
# `except BaseException: pass`, so a heal firing from there is invisible. The
# ring is the durable channel; the stderr line remains for interactive callers.
#
# **A non-blocking flock is wrong here and would defeat the guarantee.** The
# writer-guard log may drop a line under contention because it is advisory;
# this ring is the only durable notification that a heal happened, so a loser
# that silently discarded its event would make the accountability claim false.
# The acquire is therefore a BOUNDED WAIT, and an expiry is reported rather
# than swallowed.
#
# It holds absolute paths because F15 requires the user be told them, so it
# stays a private `0600` file in the user's own data directory, like the
# incident `manifest.json` beside it. Bounded by COUNT so it cannot grow, which
# is also what makes it survive S6's retention by construction.

_STATS_HEAL_RING_CAPACITY = 50
_STATS_HEAL_RING_WAIT_S = 10.0
_STATS_HEAL_RECURRENCE_THRESHOLD = 3
_STATS_HEAL_RECURRENCE_WINDOW_S = 7 * 86400.0


def _stats_heal_ring_path() -> pathlib.Path:
    return pathlib.Path(_cctally_core.LOG_DIR) / "stats-heal-events.json"


def _stats_heal_ring_lock_path() -> pathlib.Path:
    return pathlib.Path(_cctally_core.LOG_DIR) / "stats-heal-events.lock"


def build_stats_heal_event(request: dict, disposition: str) -> dict:
    """One ring entry, as the DETECTION knows it.

    `changed` is `unknown` and stays that way. `RebuildResult` carries row
    counts and replay diagnostics but no comparison against the index it
    replaced, and `conflicts` / `protocol_violations` report replay ambiguity
    and omitted correction batches — which is not "the rebuilt index differs
    from the live one". Recording them is still required, because a user is
    entitled to know a rebuild reported conflicts.

    `incidentPath` is `None` here and can only be `None` here: the quarantine
    directory is allocated during preservation, after the worker has chosen
    physical fallback and begun it (#496 S3 §7 F15).
    """
    return {
        "schemaVersion": 1,
        "healId": str(request.get("healId") or ""),
        "detectedAtUtc": str(
            request.get("detectedAtUtc") or _cctally_core.now_utc_iso()
        ),
        "updatedAtUtc": _cctally_core.now_utc_iso(),
        "trigger": {
            "origin": "corruption-heal",
            "type": request.get("triggerType"),
            "error": request.get("triggerError"),
            "postQuery": bool(request.get("postQuery")),
        },
        "disposition": disposition,
        "forensicsPath": request.get("forensicsPath"),
        "incidentPath": None,
        "publicationMechanism": None,
        "outcome": "detected",
        "changed": "unknown",
    }


def _report_unreadable_stats_heal_ring(reason: str) -> None:
    """Report a ring file that exists but cannot be read as a ring.

    A ring that reads as empty is indistinguishable from a ring that never
    recorded anything, and the next writer overwrites it — so without this the
    accountability history would disappear with nothing said. Both channels are
    used because neither reaches every caller: the worker's streams are
    `/dev/null`, and an interactive caller does not read the heal log.
    """
    _log_stats_heal(f"ring-unreadable-{reason}")
    print(
        f"[heal] the stats.db heal event log at {_stats_heal_ring_path()} "
        f"could not be read ({reason}) and reports no history; the next "
        "recorded heal replaces it.",
        file=sys.stderr,
    )


def _read_stats_heal_ring() -> list:
    try:
        payload = json.loads(_stats_heal_ring_path().read_text())
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as exc:
        _report_unreadable_stats_heal_ring(type(exc).__name__)
        return []
    events = payload.get("events") if isinstance(payload, dict) else None
    if not isinstance(events, list):
        _report_unreadable_stats_heal_ring("NoEventList")
        return []
    return [e for e in events if isinstance(e, dict)]


def read_stats_heal_events() -> list:
    """Every retained heal event, oldest first. Public: S6's F14 reads this."""
    return _read_stats_heal_ring()


def _write_stats_heal_ring(events: list) -> None:
    _cctally_db._atomic_write_private_json(
        _stats_heal_ring_path(),
        {"schemaVersion": 1, "events": events[-_STATS_HEAL_RING_CAPACITY:]},
    )


def _mutate_stats_heal_ring(
    mutate, *, wait_s: float = _STATS_HEAL_RING_WAIT_S,
) -> bool:
    """Read-modify-write the ring under a BOUNDED wait for its lock."""
    try:
        pathlib.Path(_cctally_core.LOG_DIR).mkdir(parents=True, exist_ok=True)
    except OSError:
        return False
    fd = _heal_flock_bounded(
        _stats_heal_ring_lock_path(), wait_s
    )
    if fd is None:
        # Loud, never silent: the ring is the accountability guarantee, so a
        # writer that could not take the lock says so rather than discarding
        # its event.
        print(
            "[heal] could not record a stats.db heal event: the heal event "
            "log stayed locked; the heal itself is unaffected.",
            file=sys.stderr,
        )
        return False
    try:
        events = _read_stats_heal_ring()
        mutated = mutate(events)
        if mutated is None:
            return False
        _write_stats_heal_ring(mutated)
        return True
    except OSError:
        return False
    finally:
        _heal_release_flock(fd)


def append_stats_heal_event(
    entry: dict, *, wait_s: float = _STATS_HEAL_RING_WAIT_S,
) -> bool:
    """Append one detection entry. Bounded by count, oldest dropped first."""
    def mutate(events):
        events.append(entry)
        return events

    return _mutate_stats_heal_ring(mutate, wait_s=wait_s)


def update_stats_heal_event(
    heal_id: str, *, wait_s: float = _STATS_HEAL_RING_WAIT_S, **fields,
) -> bool:
    """Update the entry MATCHING ``heal_id``, and no other.

    Admission coalesces several detections into one run, so an update keyed by
    anything else (position, recency) would settle a heal whose worker never
    ran and hide the one that died.
    """
    if not heal_id:
        return False

    def mutate(events):
        for event in events:
            if event.get("healId") == heal_id:
                event.update(fields)
                event["updatedAtUtc"] = _cctally_core.now_utc_iso()
                return events
        return None

    return _mutate_stats_heal_ring(mutate, wait_s=wait_s)


def record_stats_heal_coalesced(heal_id: str) -> bool:
    """Count one losing detector on the elected occurrence's single event."""
    if not heal_id:
        return False

    def mutate(events):
        for event in events:
            if event.get("healId") == heal_id:
                event["coalescedDetections"] = (
                    int(event.get("coalescedDetections") or 0) + 1
                )
                event["updatedAtUtc"] = _cctally_core.now_utc_iso()
                return events
        return None

    return _mutate_stats_heal_ring(mutate)


def stats_heal_recurrence(
    window_s: float = _STATS_HEAL_RECURRENCE_WINDOW_S,
) -> int:
    """How many heals were detected inside the trailing window."""
    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=window_s)
    count = 0
    for event in _read_stats_heal_ring():
        try:
            detected = dt.datetime.fromisoformat(
                str(event.get("detectedAtUtc") or "").replace("Z", "+00:00")
            )
        except ValueError:
            continue
        if detected.tzinfo is None:
            detected = detected.replace(tzinfo=dt.timezone.utc)
        if detected >= cutoff:
            count += 1
    return count


def _record_stats_heal_outcome(
    heal_id: str, outcome: str, *, result=None, error: BaseException | None = None,
) -> None:
    """Settle the durable heal event this worker owns."""
    fields: dict = {"outcome": outcome}
    if result is not None:
        incident = getattr(result, "quarantine_dir", None)
        fields["incidentPath"] = str(incident) if incident is not None else None
        # An in-place publish never preserves, so `quarantine_dir is None` is
        # an exact discriminator for which mechanism published (#496 S3 §4.1).
        fields["publicationMechanism"] = (
            "replace" if incident is not None else "in_place"
        )
        fields["conflicts"] = len(getattr(result, "conflicts", ()) or ())
        fields["protocolViolations"] = len(
            getattr(result, "protocol_violations", ()) or ()
        )
        fields["rowsTotal"] = sum(
            int(v) for v in (getattr(result, "rows_by_table", {}) or {}).values()
        )
    if error is not None:
        # Structural only, like `stats-epoch-rebuild.log`: never free-form
        # exception text, which can carry private paths.
        fields["error"] = type(error).__name__
    if not update_stats_heal_event(heal_id, **fields):
        # The ring is the accountability record this session added, so a
        # verdict that never reached it must not vanish silently. The durable
        # log is the channel that works here: this runs only in the detached
        # worker, whose stdout and stderr are `/dev/null`.
        _log_stats_heal(f"ring-update-lost-{outcome}", heal_id=heal_id)


# --------------------------------------------------------------------------
# §7.1 stats.db epoch-mismatch resolution (Task 9)
# --------------------------------------------------------------------------
#
# A stats.db whose ``user_version`` is neither legacy (<= LEGACY_STATS_HEAD) nor
# the current ``STATS_INDEX_EPOCH`` — a future epoch written by a newer binary,
# or any stray value > 13 — resolves by journal REBUILD (spec §7.1). This is
# DISJOINT from the corruption heal path: the DB is readable, only its version is
# wrong. The version-ahead DB is quarantined (nothing deleted), then a fresh
# index is rebuilt from the journal and swapped in. A mismatch with NO journal is
# a HARD ERROR (``StatsEpochMismatchError``) — never a silent rebuild-to-empty.

_EPOCH_MISMATCH_ACTIVE = False
STATS_EPOCH_REBUILD_COMMAND = "_stats-epoch-rebuild"
_STATS_EPOCH_REBUILD_RETRY_SECONDS = 60.0


def _stats_epoch_rebuild_path(name: str) -> pathlib.Path:
    return pathlib.Path(_cctally_core.APP_DIR) / name


def _stats_epoch_rebuild_marker_path() -> pathlib.Path:
    return _stats_epoch_rebuild_path("stats-epoch-rebuild.pending")


def _stats_epoch_rebuild_admission_path() -> pathlib.Path:
    return _stats_epoch_rebuild_path("stats-epoch-rebuild.admission.lock")


def _stats_epoch_rebuild_worker_path() -> pathlib.Path:
    return _stats_epoch_rebuild_path("stats-epoch-rebuild.worker.lock")


def _stats_epoch_rebuild_claim_path() -> pathlib.Path:
    """#1012: taken only by epoch workers, before the worker lock."""
    return _stats_epoch_rebuild_path("stats-epoch-rebuild.claim.lock")


def _stats_epoch_rebuild_log_path() -> pathlib.Path:
    return pathlib.Path(_cctally_core.LOG_DIR) / "stats-epoch-rebuild.log"


def _unlink_stats_epoch_marker() -> None:
    try:
        _stats_epoch_rebuild_marker_path().unlink()
    except FileNotFoundError:
        pass


def _stats_epoch_rebuild_worker_active() -> bool:
    """Whether a positively identified epoch worker owns the rebuild.

    #1012: decided from the run state, launch ledger and process identity
    (``_rebuild_worker_ownership == "owned"``); an uncertain owner reads as
    inactive, so its caller launches a contender that the claim protocol makes
    hand off to a live owner. It takes no lock and writes nothing: the old
    try-lock of the worker flock, landing at a worker's claim instant, made
    that worker exit ``busy`` and left the pending rebuild unowned.
    """
    return _rebuild_worker_ownership("epoch") == "owned"


def _log_stats_epoch_rebuild(outcome: str, *, error: Exception | None = None) -> None:
    """Append one path-safe worker result line.

    Detached worker streams are `/dev/null`; this small log is its only
    diagnostic. Error detail is deliberately structural (class plus numeric
    SQLite/OS code), never free-form exception text that may carry private
    paths or `key=value` fragments.
    """
    try:
        log_path = _stats_epoch_rebuild_log_path()
        log_path.parent.mkdir(parents=True, exist_ok=True)
        detail = ""
        if error is not None:
            code = getattr(error, "sqlite_errorcode", None)
            if code is None:
                code = getattr(error, "errno", None)
            detail = f" error={type(error).__name__}"
            if code is not None:
                detail += f" code={int(code)}"
        line = (
            f"{_cctally_core.now_utc_iso()} worker=stats-epoch-rebuild "
            f"result={outcome}{detail}\n"
        ).encode("utf-8")
        fd = os.open(log_path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, line)
        finally:
            os.close(fd)
    except Exception:
        pass


# --------------------------------------------------------------------------
# #997 D8 — the detached rebuild workers' run state and launch ledger
# --------------------------------------------------------------------------
#
# Both detached workers (the epoch rebuild and the corruption heal) keep two
# private JSON records in APP_DIR, written only through
# `_cctally_db._atomic_write_private_json`:
#
# * the RUN STATE (`<worker>.state.json`), written only by the holder of that
#   worker's flock: the current or last run, its phase and progress, and the
#   five most recent in-run deaths;
# * the LAUNCH LEDGER (`<worker>.launches.json`), written only under that
#   worker's admission flock: every launch and what became of it, classified
#   by the pure kernel `_lib_worker_launches`.
#
# Lock order: worker flock, then admission flock (bounded wait). Spawners hold
# admission and only probe the worker flock non-blockingly. `doctor` and
# `db status` read both records and take neither lock. A death is settled by
# evidence (a finished run state, or a process confirmed gone by identity),
# never by elapsed time.

import _lib_worker_launches as _wl  # noqa: E402 — stdlib-only kernel

REBUILD_LAUNCH_ENV = "CCTALLY_REBUILD_LAUNCH_ID"
#: The workers' bounded wait for their admission flock (spec D8 step 1).
_WORKER_ADMISSION_WAIT_S = 30.0
_WORKER_DEATHS_KEEP = 5
_WORKER_RECORD_SCHEMA = 1
_WORKER_FILES = {
    "epoch": ("stats-epoch-rebuild.state.json",
              "stats-epoch-rebuild.launches.json"),
    "heal": ("stats-heal.state.json", "stats-heal.launches.json"),
}


def _worker_state_path(worker: str) -> pathlib.Path:
    return pathlib.Path(_cctally_core.APP_DIR) / _WORKER_FILES[worker][0]


def _worker_ledger_path(worker: str) -> pathlib.Path:
    return pathlib.Path(_cctally_core.APP_DIR) / _WORKER_FILES[worker][1]


def _worker_admission_path(worker: str) -> pathlib.Path:
    if worker == "epoch":
        return _stats_epoch_rebuild_admission_path()
    return _stats_heal_admission_path()


def _worker_claim_path(worker: str) -> pathlib.Path:
    if worker == "epoch":
        return _stats_epoch_rebuild_claim_path()
    return _stats_heal_claim_path()


def _worker_lock_path(worker: str) -> pathlib.Path:
    if worker == "epoch":
        return _stats_epoch_rebuild_worker_path()
    return _stats_heal_worker_path()


def _read_private_record(path: pathlib.Path):
    """``(payload | None, unreadable, raw bytes | None)`` for one record.

    A missing file is ``(None, False, None)``. Anything present that is not a
    JSON object at ``schemaVersion`` 1 is unreadable; ``raw`` carries its
    bytes for the archive when they could be read at all.
    """
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return None, False, None
    except OSError:
        return None, True, None
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None, True, raw
    if (not isinstance(payload, dict)
            or payload.get("schemaVersion") != _WORKER_RECORD_SCHEMA):
        return None, True, raw
    return payload, False, raw


def _validated_worker_state(payload):
    """The run state when it has the expected shape, else ``None``."""
    if payload is None:
        return None
    run = payload.get("run")
    deaths = payload.get("deaths", [])
    if run is not None and not isinstance(run, dict):
        return None
    # The run's launch id keys its ledger entry and every prune's protected
    # set: a list id is unhashable (the prune raised before the state was
    # rewritten, so every later launch failed the same way) and an int id
    # makes the next ledger normalization reject the whole ledger.
    launch_id = (run or {}).get("launchId")
    if launch_id is not None and not isinstance(launch_id, str):
        return None
    if not isinstance(deaths, list) or not all(
            isinstance(d, dict) for d in deaths):
        return None
    return payload


def read_worker_state(worker: str) -> dict:
    """``{"state": dict | None, "unreadable": bool}``; never writes."""
    payload, unreadable, _raw = _read_private_record(
        _worker_state_path(worker))
    if payload is not None and _validated_worker_state(payload) is None:
        payload, unreadable = None, True
    return {"state": payload, "unreadable": unreadable}


def read_launch_ledger(worker: str) -> dict:
    """``{"ledger": dict | None, "unreadable": bool}``; never writes."""
    payload, unreadable, _raw = _read_private_record(
        _worker_ledger_path(worker))
    if payload is not None:
        try:
            payload = _wl.normalize(payload)
        except ValueError:
            payload, unreadable = None, True
    return {"ledger": payload, "unreadable": unreadable}


def _mtime_iso(path: pathlib.Path) -> "str | None":
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return None
    return _cctally_core.now_utc_iso(
        dt.datetime.fromtimestamp(mtime, dt.timezone.utc))


def read_epoch_marker() -> dict:
    """The pending epoch marker: ``{"present", "firstPendingAt", "legacy"}``.

    The marker carries ``{schemaVersion: 1, firstPendingAt}``; an empty marker
    from an older binary reads as ``firstPendingAt`` = its mtime. Never writes.
    """
    marker = _stats_epoch_rebuild_marker_path()
    try:
        raw = marker.read_bytes()
    except FileNotFoundError:
        return {"present": False, "firstPendingAt": None, "legacy": False}
    except OSError:
        return {"present": True, "firstPendingAt": _mtime_iso(marker),
                "legacy": True}
    try:
        payload = json.loads(raw.decode("utf-8")) if raw.strip() else None
    except (UnicodeDecodeError, ValueError):
        payload = None
    first = payload.get("firstPendingAt") if isinstance(payload, dict) else None
    if isinstance(first, str) and first:
        return {"present": True, "firstPendingAt": first, "legacy": False}
    return {"present": True, "firstPendingAt": _mtime_iso(marker),
            "legacy": True}


def _write_epoch_marker(first_pending_at: str) -> None:
    """Publish the marker (under the epoch admission flock). The write also
    refreshes its mtime, which stays the retry throttle."""
    _cctally_db._atomic_write_private_json(
        _stats_epoch_rebuild_marker_path(),
        {"schemaVersion": 1, "firstPendingAt": first_pending_at})


def read_stats_heal_request_snapshot() -> "dict | None":
    """``{"present", "healId", "firstUnresolvedAt"}`` or ``None``; never
    writes. ``firstUnresolvedAt`` falls back to the request's detection time,
    and an unreadable request to the marker's mtime."""
    request = _read_stats_heal_request()
    if request is None:
        return None
    if not request:
        return {"present": True, "healId": None,
                "firstUnresolvedAt": _mtime_iso(_stats_heal_marker_path())}
    return {
        "present": True,
        "healId": request.get("healId"),
        "firstUnresolvedAt": (request.get("firstUnresolvedAt")
                              or request.get("detectedAtUtc")),
    }


def process_identity(pid, *, timeout: float = 10) -> dict:
    """``{"status": "alive"|"gone"|"unknown", "birth": str | None}``.

    From ``ps -o stat=,lstart= -p <pid>`` under ``LC_ALL=C``: no such process
    (``ps`` exits 1 with no output) or a zombie (``Z`` in ``stat``) is
    ``gone``; ``ps`` failing in any other way, including running past
    ``timeout`` seconds, is ``unknown``. ``birth`` is the
    one-second-resolution start time, whitespace-normalized.
    """
    import subprocess

    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return {"status": "unknown", "birth": None}
    try:
        out = subprocess.run(
            ["ps", "-o", "stat=,lstart=", "-p", str(pid)],
            capture_output=True, text=True, timeout=timeout, check=False,
            env={**os.environ, "LC_ALL": "C"})
    except (OSError, subprocess.SubprocessError):
        return {"status": "unknown", "birth": None}
    line = out.stdout.strip()
    if not line:
        if out.returncode == 1 and not out.stderr.strip():
            return {"status": "gone", "birth": None}
        return {"status": "unknown", "birth": None}
    stat_field, _sep, rest = line.partition(" ")
    birth = " ".join(rest.split()) or None
    if "Z" in stat_field:
        return {"status": "gone", "birth": birth}
    return {"status": "alive", "birth": birth}


#: #1012: the ownership check's own bound on its ``ps`` call, well below the
#: diagnostics' 10 s. An identity that times out is ``unknown``, so the answer
#: is ``uncertain``; an admission never stalls on ``ps``.
_OWNERSHIP_IDENTITY_TIMEOUT_S = 2.0

#: Run fields a live worker rewrites as it progresses. A change to these alone
#: between an ownership check's two reads is not a change of owner.
_RUN_PROGRESS_FIELDS = frozenset({
    "phase", "phaseStartedAt", "progressAt", "counters", "residentBytes",
    "peakResidentBytes",
})


def _ownership_records(worker: str):
    """One read of the run state, then the ledger, for an ownership check.

    ``(verdict, run, entry)``: ``verdict`` is ``"absent"`` or ``"uncertain"``
    when the records alone settle the answer, else ``None`` for a well-formed
    running run whose unresolved ledger entry acknowledges ``started`` with
    its ``runId``. Never writes.
    """
    state = read_worker_state(worker)
    if state["unreadable"]:
        return "uncertain", None, None
    run = (state["state"] or {}).get("run")
    if run is None or run.get("status") == "finished":
        return "absent", None, None
    pid = run.get("pid")
    if (run.get("status") != "running"
            or not isinstance(run.get("runId"), str)
            or not isinstance(run.get("launchId"), str)
            or not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0):
        return "uncertain", run, None
    ledger = read_launch_ledger(worker)
    if ledger["unreadable"]:
        return "uncertain", run, None
    entry = _wl.find(ledger["ledger"] or {}, run["launchId"])
    if entry is not None and entry.get("outcome"):
        # A recorded terminal is authoritative, as in `_reconcile_prior_run`.
        return "absent", run, entry
    ack = (entry or {}).get("ack")
    if (not isinstance(ack, dict) or ack.get("kind") != "started"
            or ack.get("runId") != run["runId"]):
        return "uncertain", run, entry
    return None, run, entry


def _rebuild_worker_ownership(worker: str) -> str:
    """Who owns the worker's slot, from records alone (#1012).

    ``"owned"`` only on positive evidence: a running run, its unresolved
    ledger entry acknowledging ``started`` with that ``runId``, and the run's
    pid alive with the recorded birth, confirmed by a second read of both
    records after the identity probe (progress-only updates are ignored).
    ``"absent"`` when no run is running, its entry is terminal, or its process
    is confirmed gone. ``"uncertain"`` otherwise: unreadable or malformed
    records, an entry that is missing or acknowledges another run, a null
    recorded birth, a ``ps`` failure or timeout, or a run that changed under
    the probe without finishing.

    It never opens a lock file and never writes, so no check can make a
    starting worker lose its claim. Callers map the three answers (spec 5.2):
    an uncertain owner may never authorize a ``busy`` exit, and the heal
    admission never replaces an uncertain owner's request.
    """
    verdict, run, entry = _ownership_records(worker)
    if verdict is not None:
        return verdict
    pid = run["pid"]
    identity = process_identity(pid, timeout=_OWNERSHIP_IDENTITY_TIMEOUT_S)
    liveness = _wl.liveness(run, {pid: identity})
    if liveness == "gone":
        return "absent"
    if liveness != "alive":
        return "uncertain"
    again, run_again, entry_again = _ownership_records(worker)
    if again is not None:
        return again
    unchanged = (
        {k: v for k, v in run_again.items() if k not in _RUN_PROGRESS_FIELDS}
        == {k: v for k, v in run.items() if k not in _RUN_PROGRESS_FIELDS}
        and entry_again.get("ack") == entry.get("ack"))
    return "owned" if unchanged else "uncertain"


def _archive_unreadable_record(path: pathlib.Path, raw) -> "str | None":
    """Copy an unreadable record's bytes to ``<name>.unreadable-<UTC stamp>``
    (a new private file, ``fsync``ed); the original stays in place until its
    replacement is published. ``None`` when its bytes could not be read."""
    if raw is None:
        return None
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    archive = path.with_name(f"{path.name}.unreadable-{stamp}")
    fd = os.open(archive, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        view = memoryview(raw)
        while view:
            written = os.write(fd, view)
            if written <= 0:
                raise OSError("short write while archiving an unreadable record")
            view = view[written:]
        os.fsync(fd)
    finally:
        os.close(fd)
    _cctally_db._fsync_directory(path.parent)
    return str(archive)


def _load_ledger_for_update(worker: str) -> dict:
    """The ledger to update under the admission flock. An unreadable one is
    archived first and replaced by an empty ledger (raises ``OSError`` when
    the archive cannot be written)."""
    path = _worker_ledger_path(worker)
    payload, unreadable, raw = _read_private_record(path)
    if payload is not None:
        try:
            return _wl.normalize(payload)
        except ValueError:
            unreadable = True
    if unreadable:
        _archive_unreadable_record(path, raw)
    return _wl.empty_ledger()


def _write_ledger(worker: str, ledger: dict) -> None:
    _cctally_db._atomic_write_private_json(_worker_ledger_path(worker), ledger)


def _probe_unresolved(ledger: dict, *, skip: "str | None" = None) -> dict:
    """``process_identity`` for each unresolved entry's pid."""
    identities: dict = {}
    for entry in _wl.unresolved(ledger):
        pid = entry.get("pid")
        if entry.get("launchId") == skip or pid in identities:
            continue
        if isinstance(pid, int) and pid > 0:
            identities[pid] = process_identity(pid)
    return identities


def _current_run_launch_id(state) -> "str | None":
    run = state.get("run") if isinstance(state, dict) else None
    launch_id = run.get("launchId") if isinstance(run, dict) else None
    return launch_id if isinstance(launch_id, str) else None


def _spawner_classify(worker: str, ledger: dict, now: str) -> dict:
    """The spawner's classification under the admission flock: probe the
    unresolved pids, THEN read the run state (a run that finished before the
    probe is then visible), and settle what that evidence settles."""
    identities = _probe_unresolved(ledger)
    state = read_worker_state(worker)["state"]
    return _wl.classify(ledger, state, identities, now=now)["ledger"]


def _contender_on_standby(ledger: dict, state, now: str) -> bool:
    """#1012: whether a contender already waits on an unsettled owner.

    True when the run state's run is ``running`` and its launch is not
    settled in the classified ``ledger`` (an absent entry, or one with no
    outcome: the owner is not proven gone or finished), AND another
    unresolved launch has no acknowledgement (it has not started) and was
    reserved within ``_CONTENDER_STANDBY_S`` before ``now``. An
    unparseable reservation time never withholds."""
    run = state.get("run") if isinstance(state, dict) else None
    if not isinstance(run, dict) or run.get("status") != "running":
        return False
    own = run.get("launchId")
    entry = _wl.find(ledger, own) if isinstance(own, str) else None
    if entry is not None and entry.get("outcome"):
        return False
    now_at = _parse_utc_instant(now)
    if now_at is None:
        return False
    for other in _wl.unresolved(ledger):
        if other.get("launchId") == own or other.get("ack") is not None:
            continue
        at = _parse_utc_instant(other.get("at"))
        if at is not None and (0 <= (now_at - at).total_seconds()
                               < _CONTENDER_STANDBY_S):
            return True
    return False


def _spawner_reserve(worker: str, launch_id: str, now: str) -> str:
    """Classify the ledger and persist this launch's reservation (caller
    holds the admission flock).

    ``"reserved"`` when the reservation is durable; ``"withheld"`` when the
    caller must not spawn (the settlements are written, no reservation is,
    and the request stays pending), for either of two reasons:
    ``LAUNCH_CAPACITY`` entries are still unresolved after classification
    (`doctor` reports ``details.admission = "launch-capacity"``), or (#1012)
    a contender that has not started already waits on a recorded owner that
    is not proven gone or finished (``_contender_on_standby``), so a further
    one would only wait beside it; ``"unwritten"`` when the ledger could not
    be written, in which case the caller still spawns and the worker's
    acknowledgement records the launch."""
    try:
        ledger = _load_ledger_for_update(worker)
        ledger = _spawner_classify(worker, ledger, now)
        state = read_worker_state(worker)["state"]
        protected = _current_run_launch_id(state)
        if (not _wl.has_launch_capacity(ledger)
                or _contender_on_standby(ledger, state, now)):
            _write_ledger(worker, _wl.prune(ledger, protected))
            return "withheld"
        ledger = _wl.reserve(ledger, launch_id=launch_id, at=now)
        _write_ledger(worker, _wl.prune(ledger, protected))
        return "reserved"
    except (OSError, ValueError):
        return "unwritten"


def _spawner_fill(worker: str, launch_id: str, pid, now: str) -> None:
    """Complete the reservation with the spawn's result (caller holds the
    admission flock). ``pid is None`` records a failed spawn."""
    try:
        ledger = _load_ledger_for_update(worker)
        if pid is None:
            ledger = _wl.fill_spawn(ledger, launch_id, pid=None, birth=None,
                                    at=now, spawn="failed")
        else:
            birth = process_identity(pid).get("birth")
            ledger = _wl.fill_spawn(ledger, launch_id, pid=pid, birth=birth,
                                    at=now)
        state = read_worker_state(worker)["state"]
        _write_ledger(worker, _wl.prune(ledger, _current_run_launch_id(state)))
    except (OSError, ValueError):
        pass


def _spawn_rebuild_worker(command: str, launch_id: str) -> "int | None":
    from _cctally_update import _spawn_detached_with_pid
    return _spawn_detached_with_pid(
        command, env={**os.environ, REBUILD_LAUNCH_ENV: launch_id})


def _new_launch_id() -> str:
    import uuid
    return str(uuid.uuid4())


def _take_launch_id() -> str:
    """This worker's launch id, consumed from its environment so a later
    worker started by the same process never reuses it; a worker nobody
    launched through a spawner gets a fresh one."""
    return os.environ.pop(REBUILD_LAUNCH_ENV, None) or _new_launch_id()


def _worker_log(worker: str, line: str) -> None:
    """Append one structural line to the worker's own log."""
    try:
        path = (_stats_epoch_rebuild_log_path() if worker == "epoch"
                else _stats_heal_log_path())
        path.parent.mkdir(parents=True, exist_ok=True)
        name = ("stats-epoch-rebuild" if worker == "epoch"
                else "stats-corruption-heal")
        data = (f"{_cctally_core.now_utc_iso()} worker={name} {line}\n"
                ).encode("utf-8")
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, data)
        finally:
            os.close(fd)
    except Exception:
        pass


def _worker_log_error(worker: str, stage: str, error=None) -> None:
    detail = ""
    if error is not None:
        detail = f" error={type(error).__name__}"
        code = getattr(error, "errno", None)
        if code is not None:
            detail += f" code={int(code)}"
    _worker_log(worker, f"result=error stage={stage}{detail}")


def _json_counters(counters) -> dict:
    """Counters a state file can carry: JSON scalars only."""
    return {str(k): v for k, v in (counters or {}).items()
            if isinstance(v, (int, float, str, bool)) or v is None}


def _record_worker_busy(worker: str) -> None:
    """A flock loser is not a run: under the admission flock it writes only
    its ``busy`` acknowledgement, which is also its entry's terminal."""
    launch_id = _take_launch_id()
    pid = os.getpid()

    def unrecorded(stage: str) -> None:
        # Without the acknowledgement the entry later reads as a pre-start
        # death; the log keeps what really happened.
        _worker_log(worker, (f"result=busy-unrecorded launch={launch_id} "
                             f"pid={pid} stage={stage}"))

    try:
        fd = _heal_flock_bounded(_worker_admission_path(worker),
                                 _WORKER_ADMISSION_WAIT_S)
    except OSError:
        unrecorded("admission")
        return
    if fd is None:
        unrecorded("admission")
        return
    try:
        now = _cctally_core.now_utc_iso()
        ledger = _load_ledger_for_update(worker)
        ledger = _wl.acknowledge(ledger, launch_id, "busy", at=now, pid=pid,
                                 birth=process_identity(pid).get("birth"))
        state = read_worker_state(worker)["state"]
        _write_ledger(worker, _wl.prune(ledger, _current_run_launch_id(state)))
    except (OSError, ValueError):
        unrecorded("ledger")
    finally:
        _heal_release_flock(fd)


# --------------------------------------------------------------------------
# #1012 — the claim protocol (spec 5.3)
# --------------------------------------------------------------------------
#
# Only the two worker entry points take a claim lock: no probe, observer or
# diagnostic may, or a check would again be able to defeat a starting worker.
# A worker holds its claim lock for as long as it holds its worker lock, so a
# claimant that finds the worker lock busy is looking at an observer (waited
# out) or an older binary's worker (identified by its records: `busy`). The
# one other owner its records can identify is a current worker after a double
# fault: its `finish()` failed both the state write and the ledger settle,
# and its process still lives.
# Lock order: claim lock -> worker lock -> the admission / maintenance /
# ingest order of docs/journal-gotchas.md.

#: A claimant retries a contended worker lock this often, with no elapsed-time
#: bound: a non-owner hold delays the claimant and never defeats it.
_CLAIM_RETRY_S = 0.02
#: An admission launches no further contender while one that has not started
#: (no acknowledgement) was reserved this recently for an owner not proven
#: gone or finished (``_contender_on_standby``). That waiting contender's
#: body starts after the current obligation and serves it, so a second would
#: only wait beside it; a dead contender of unknown liveness delays a new
#: launch by at most this long.
_CONTENDER_STANDBY_S = 1800.0
#: ...re-evaluating that lock's ownership at most this often (and at once on
#: its first refusal). A claim loser's ownership check starts at this period.
_CLAIM_OWNER_RECHECK_S = 1.0
#: A claim loser sleeps a jittered first interval in this range, doubling to
#: the cap; its ownership check backs off to once per the recheck cap.
_HANDOFF_FIRST_SLEEP_S = (0.01, 0.03)
_HANDOFF_SLEEP_CAP_S = 1.0
_HANDOFF_RECHECK_CAP_S = 30.0


def _unlock_close(fd: int) -> None:
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass
    finally:
        os.close(fd)


def _hand_off_rebuild_worker_claim(worker: str, claim_fd: int) -> "str | None":
    """A claim loser's wait (spec 5.3 step 1): ``None`` once ``claim_fd``
    holds the claim; ``"busy"`` (after ``_record_worker_busy``) once a live
    worker that has started holds the worker lock; ``"error"`` on an I/O
    error that is not contention.

    Only positive ownership authorizes ``busy``: a holder between its two
    flocks or before ``begin()``, a stale record and an unconfirmable
    identity all keep the loser waiting, so the pending work never loses its
    last claimant. Its worker-lock try is released at once, it holds no lock
    while it sleeps, and nothing bounds the wait but the holder's release.
    """
    import random

    sleep_s = random.uniform(*_HANDOFF_FIRST_SLEEP_S)
    recheck_s = _CLAIM_OWNER_RECHECK_S
    next_check = None
    while True:
        try:
            worker_fd = os.open(_worker_lock_path(worker),
                                os.O_WRONLY | os.O_CREAT, 0o600)
        except OSError as exc:
            _worker_log_error(worker, "claim", exc)
            return "error"
        try:
            try:
                fcntl.flock(worker_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                contended = True
            except OSError as exc:
                _worker_log_error(worker, "claim", exc)
                return "error"
            else:
                contended = False
                # Closing the descriptor releases the try anyway; an unlock
                # error must not escape the worker.
                try:
                    fcntl.flock(worker_fd, fcntl.LOCK_UN)
                except OSError:
                    pass
        finally:
            os.close(worker_fd)
        if contended:
            now = time.monotonic()
            if next_check is None or now >= next_check:
                if _rebuild_worker_ownership(worker) == "owned":
                    _record_worker_busy(worker)
                    return "busy"
                next_check = now + recheck_s
                recheck_s = min(recheck_s * 2, _HANDOFF_RECHECK_CAP_S)
        time.sleep(sleep_s)
        sleep_s = min(sleep_s * 2, _HANDOFF_SLEEP_CAP_S)
        try:
            fcntl.flock(claim_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            continue
        except OSError as exc:
            _worker_log_error(worker, "claim", exc)
            return "error"
        return None


def _claim_rebuild_worker(worker: str) -> "tuple[int, int] | str":
    """Take the worker's claim lock, then its worker lock (spec 5.3).

    Returns the held ``(claim_fd, worker_fd)`` for
    ``_release_rebuild_worker_claim``, or ``"busy"`` (recorded through
    ``_record_worker_busy``) or ``"error"`` (logged ``stage=claim``, with no
    acknowledgement). A claim loser hands off before any ``busy``; a claimant
    waits out any hold of the worker lock except a positively identified
    owner. While this process holds the claim that owner is an older
    binary's worker, or, after a double fault, a current one whose
    ``finish()`` failed both its state write and its ledger settle while its
    process lives on: its stale ``running`` record then names a live pid.
    """
    fds: list = []  # open descriptors not handed to the caller, claim first

    def release_all() -> None:
        while fds:
            _unlock_close(fds.pop())  # the worker lock first, then the claim

    def failed(exc) -> str:
        release_all()
        _worker_log_error(worker, "claim", exc)
        return "error"

    try:
        try:
            pathlib.Path(_cctally_core.APP_DIR).mkdir(parents=True,
                                                     exist_ok=True)
            fds.append(os.open(_worker_claim_path(worker),
                               os.O_WRONLY | os.O_CREAT, 0o600))
        except OSError as exc:
            return failed(exc)
        claim_fd = fds[0]
        try:
            fcntl.flock(claim_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            handed = _hand_off_rebuild_worker_claim(worker, claim_fd)
            if handed is not None:
                return handed
        except OSError as exc:
            return failed(exc)
        try:
            fds.append(os.open(_worker_lock_path(worker),
                               os.O_WRONLY | os.O_CREAT, 0o600))
        except OSError as exc:
            return failed(exc)
        worker_fd = fds[1]
        next_check = None
        while True:
            try:
                fcntl.flock(worker_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                pass
            except OSError as exc:
                return failed(exc)
            else:
                fds.clear()
                return (claim_fd, worker_fd)
            now = time.monotonic()
            if next_check is None or now >= next_check:
                next_check = now + _CLAIM_OWNER_RECHECK_S
                if _rebuild_worker_ownership(worker) == "owned":
                    release_all()
                    _record_worker_busy(worker)
                    return "busy"
            time.sleep(_CLAIM_RETRY_S)
    finally:
        release_all()


def _release_rebuild_worker_claim(claim: "tuple[int, int]") -> None:
    """Release a held claim: the worker lock first, then the claim lock, and
    both before any completion wake. Releasing the claim first would let a
    second claimant hold it while this process still held the worker lock,
    and misread this process as an older binary's owner."""
    claim_fd, worker_fd = claim
    try:
        _unlock_close(worker_fd)
    finally:
        _unlock_close(claim_fd)


def rebuild_worker_snapshot(worker: str) -> dict:
    """What `doctor` and `db status` classify, gathered without any lock
    and without writing (spec D8 "Liveness without the flock").

    Reads the run state then the ledger, probes the identity of a running
    run's pid and of each unresolved entry's pid, then re-reads both files in
    the same order: a run that finished, an acknowledgement or outcome that
    appeared, or a run that started in between is classified from the fresh
    files, so a death is reported only when the process was confirmed gone
    BEFORE a read that still shows it unfinished. (A ledger write precedes the
    state write that replaces a run slot, so reading the state first never
    pairs a replaced slot with a ledger that lacks the transfer.)
    """
    first_state = read_worker_state(worker)
    first_ledger = read_launch_ledger(worker)
    pids = set()
    run = (first_state["state"] or {}).get("run")
    if isinstance(run, dict) and run.get("status") == "running":
        pids.add(run.get("pid"))
    for entry in _wl.unresolved(first_ledger["ledger"] or {}):
        pids.add(entry.get("pid"))
    identities = {pid: process_identity(pid) for pid in pids
                  if isinstance(pid, int) and not isinstance(pid, bool)
                  and pid > 0}
    state = read_worker_state(worker)
    ledger = read_launch_ledger(worker)
    if worker == "epoch":
        marker = read_epoch_marker()
        pending = {
            "present": marker["present"],
            "since": marker["firstPendingAt"],
            # #1100: None when the header could not be read, so doctor's
            # overdue-marker check keeps warning (it tests `is not False`).
            "indexPending": (stats_epoch_rebuild_pending(if_unknown=None)
                             if marker["present"] else False),
        }
        if journal_tail_recovery_pending():
            pending.update(
                present=True, journalTail=True, indexPending=True,
                since=(pending["since"] or _mtime_iso(_tail_request_path(claimed=True))
                       or _mtime_iso(_tail_request_path())))
    else:
        request = read_stats_heal_request_snapshot()
        pending = {
            "present": request is not None,
            "since": (request or {}).get("firstUnresolvedAt"),
            "indexPending": None,
        }
    return {
        "worker": worker,
        "state": state["state"],
        "stateUnreadable": state["unreadable"],
        "ledger": ledger["ledger"],
        "ledgerUnreadable": ledger["unreadable"],
        "identities": identities,
        "pending": pending,
        "reread": (first_state != state or first_ledger != ledger),
    }


def _parse_utc_instant(value) -> "dt.datetime | None":
    """An ISO-8601 instant as an aware UTC datetime (``Z`` or an offset; a
    naive value is UTC), or ``None`` when it is not one."""
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def _launches_before_start(entries, launch_id, pending_since) -> int:
    """How many other launches the ledger records since ``pending_since``,
    compared as UTC instants (``Z`` and ``+00:00`` forms are one clock; a
    value that does not parse is never counted)."""
    since = _parse_utc_instant(pending_since)
    if since is None:
        return 0
    count = 0
    for e in entries:
        if e.get("launchId") == launch_id:
            continue
        at = _parse_utc_instant(e.get("at"))
        if at is not None and at >= since:
            count += 1
    return count


class _WorkerRun:
    """One detached worker run, entered immediately after the worker flock is
    won (spec D8 steps 1–5). ``begin()`` returns ``False`` when the run could
    not be recorded, and the worker then returns without doing any work."""

    def __init__(self, worker: str):
        self.worker = worker
        self.launch_id = _take_launch_id()
        self.run_id = _new_heal_id()
        self.pid = os.getpid()
        self.birth = None
        self.state: "dict | None" = None
        self._started = None
        self._ack_written = False

    # -- step 1–3 ----------------------------------------------------------
    def _pending_since(self) -> "str | None":
        if self.worker == "epoch":
            return read_epoch_marker().get("firstPendingAt")
        snapshot = read_stats_heal_request_snapshot()
        return snapshot.get("firstUnresolvedAt") if snapshot else None

    def begin(self) -> bool:
        import _lib_rebuild_progress

        worker = self.worker
        now = _cctally_core.now_utc_iso()
        self._started = time.monotonic()
        self.birth = process_identity(self.pid).get("birth")
        state_path = _worker_state_path(worker)
        prior, unreadable, raw = _read_private_record(state_path)
        if prior is not None and _validated_worker_state(prior) is None:
            prior, unreadable = None, True
        previous_unreadable = (prior or {}).get("previousUnreadable")
        if unreadable:
            try:
                archive = _archive_unreadable_record(state_path, raw)
            except OSError as exc:
                _worker_log_error(worker, "state", exc)
                return False
            previous_unreadable = {"detectedAt": now, "archive": archive}
            prior = None
        deaths = [dict(d) for d in (prior or {}).get("deaths") or []]
        prior_run = (prior or {}).get("run")
        prior_run = dict(prior_run) if isinstance(prior_run, dict) else None
        new_deaths: list = []
        # Until this worker's state write lands, the slot still names the
        # prior run: its entry is protected from every prune made before then
        # with this launch's own, or a worker that dies (or fails) before its
        # state write would let the next one account the prior death twice.
        protected = (self.launch_id, _current_run_launch_id(prior))
        try:
            fd = _heal_flock_bounded(_worker_admission_path(worker),
                                     _WORKER_ADMISSION_WAIT_S)
        except OSError as exc:
            _worker_log_error(worker, "ledger", exc)
            return False
        if fd is None:
            _worker_log_error(worker, "ledger")
            return False
        try:
            try:
                ledger = _load_ledger_for_update(worker)
            except OSError as exc:
                _worker_log_error(worker, "ledger", exc)
                return False
            ledger, prior_run = self._reconcile_prior_run(
                ledger, prior_run, deaths, new_deaths, now)
            identities = _probe_unresolved(ledger, skip=self.launch_id)
            classified = _wl.classify(
                ledger, {"run": prior_run, "deaths": deaths}, identities,
                now=now)
            ledger = classified["ledger"]
            pre_start = [e for e in classified["settled"]
                         if e.get("outcome") in _wl.DEATHS]
            ledger = _wl.acknowledge(
                ledger, self.launch_id, "started", self.run_id, at=now,
                pid=self.pid, birth=self.birth)
            pending_since = self._pending_since()
            before = _launches_before_start(
                ledger["entries"], self.launch_id, pending_since)
            try:
                _write_ledger(worker, _wl.prune(ledger, protected))
            except OSError as exc:
                _worker_log_error(worker, "ledger", exc)
                return False
            self._ack_written = True
            run = {
                "runId": self.run_id, "launchId": self.launch_id,
                "pid": self.pid, "birth": self.birth,
                "version": _worker_version(),
                "binaryEpoch": _cctally_core.STATS_INDEX_EPOCH,
                "indexEpoch": _raw_user_version(_cctally_core.DB_PATH),
                "pendingSince": pending_since,
                "launchesBeforeStart": before,
                "status": "running", "phase": "starting",
                "phaseStartedAt": now, "progressAt": now, "counters": {},
                "residentBytes": _lib_rebuild_progress.current_resident_bytes(),
                "peakResidentBytes":
                    _lib_rebuild_progress.peak_resident_bytes(),
                "outcome": None, "startedAt": now, "finishedAt": None,
                "wallSeconds": None,
            }
            if worker == "heal":
                run["finalization"] = None
            elif journal_tail_recovery_pending():
                run["journalTail"] = True
            self.state = {
                "schemaVersion": _WORKER_RECORD_SCHEMA,
                "run": run,
                "deaths": deaths[-_WORKER_DEATHS_KEEP:],
                "previousUnreadable": previous_unreadable,
            }
            try:
                _cctally_db._atomic_write_private_json(state_path, self.state)
            except OSError as exc:
                self.state = None
                try:
                    _write_ledger(worker, _wl.prune(_wl.settle(
                        ledger, self.launch_id, "finished:error", at=now),
                        protected))
                except OSError:
                    pass
                _worker_log_error(worker, "state", exc)
                return False
        finally:
            _heal_release_flock(fd)
        # Step 3: state first, log second.
        for death in new_deaths:
            _worker_log(worker, (
                f"result=died run={death.get('runId')} pid={death.get('pid')}"
                f" phase={death.get('lastPhase')}"))
        for entry in pre_start:
            if entry.get("outcome") == "died-pre-start":
                _worker_log(worker, (
                    f"result=died run=none launch={entry.get('launchId')} "
                    f"pid={entry.get('pid')} phase=pre-start"))
        _lib_rebuild_progress.install(self._sink)
        return True

    def _reconcile_prior_run(self, ledger, prior_run, deaths, new_deaths,
                             now):
        """Step 1 before the run slot is overwritten: transfer a finished
        run's outcome; account a stale ``running`` run exactly once."""
        if not prior_run or not prior_run.get("launchId"):
            return ledger, prior_run
        launch_id = prior_run["launchId"]
        if prior_run.get("status") == "finished":
            return (_wl.settle(ledger, launch_id,
                               f"finished:{prior_run.get('outcome')}",
                               at=now), prior_run)
        if prior_run.get("status") != "running":
            return ledger, prior_run
        entry = _wl.find(ledger, launch_id)
        terminal = (entry or {}).get("outcome")
        if terminal and terminal not in _wl.DEATHS:
            # A recorded terminal is authoritative (revision 6): the state
            # write that raised had taken effect. Repair the run, no death.
            outcome = (terminal[len("finished:"):]
                       if terminal.startswith("finished:") else terminal)
            prior_run.update(status="finished", outcome=outcome)
            return ledger, prior_run
        if not any(d.get("launchId") == launch_id for d in deaths):
            death = {
                "runId": prior_run.get("runId"), "launchId": launch_id,
                "pid": prior_run.get("pid"), "birth": prior_run.get("birth"),
                "startedAt": prior_run.get("startedAt"),
                "lastPhase": prior_run.get("phase"),
                "lastProgressAt": prior_run.get("progressAt"),
                "detectedAt": now,
            }
            deaths.append(death)
            new_deaths.append(death)
        if entry is None:
            ledger = _wl.acknowledge(
                ledger, launch_id, "started", prior_run.get("runId"),
                at=prior_run.get("startedAt") or now,
                pid=prior_run.get("pid"), birth=prior_run.get("birth"))
        ledger = _wl.settle(ledger, launch_id, "died-in-run", at=now)
        return ledger, prior_run

    # -- progress ----------------------------------------------------------
    def _sink(self, phase, counters, forced) -> None:
        import _lib_rebuild_progress

        del forced
        if self.state is None:
            return
        run = self.state["run"]
        now = _cctally_core.now_utc_iso()
        if phase is not None and phase != run.get("phase"):
            run["phase"] = phase
            run["phaseStartedAt"] = now
        run["progressAt"] = now
        run["counters"] = _json_counters(counters)
        run["residentBytes"] = _lib_rebuild_progress.current_resident_bytes()
        run["peakResidentBytes"] = _lib_rebuild_progress.peak_resident_bytes()
        _cctally_db._atomic_write_private_json(
            _worker_state_path(self.worker), self.state)

    # -- step 5 ------------------------------------------------------------
    def finish(self, outcome: str, *, finalization: "str | None" = None,
               decline_reason: "str | None" = None) -> None:
        """The state first, then the entry's terminal in the ledger."""
        import _lib_rebuild_progress

        _lib_rebuild_progress.uninstall()
        if self.state is None:
            return
        worker = self.worker
        now = _cctally_core.now_utc_iso()
        run = self.state["run"]
        run.update(
            status="finished", outcome=outcome, finishedAt=now,
            wallSeconds=round(time.monotonic() - (self._started or
                                                  time.monotonic()), 3),
            residentBytes=_lib_rebuild_progress.current_resident_bytes(),
            peakResidentBytes=_lib_rebuild_progress.peak_resident_bytes(),
        )
        if worker == "heal":
            run["finalization"] = finalization
        if decline_reason is not None:
            run["declineReason"] = decline_reason
        try:
            _cctally_db._atomic_write_private_json(
                _worker_state_path(worker), self.state)
        except OSError as exc:
            _worker_log_error(worker, "state", exc)
        try:
            fd = _heal_flock_bounded(_worker_admission_path(worker),
                                     _WORKER_ADMISSION_WAIT_S)
        except OSError:
            return
        if fd is None:
            return
        try:
            ledger = _load_ledger_for_update(worker)
            ledger = _wl.settle(ledger, self.launch_id,
                                f"finished:{outcome}", at=now)
            _write_ledger(worker, _wl.prune(ledger, self.launch_id))
        except (OSError, ValueError):
            # Rule (a) transfers the outcome from the state later.
            pass
        finally:
            _heal_release_flock(fd)


def _worker_version() -> "str | None":
    try:
        import _lib_changelog
        found = _lib_changelog._read_latest_changelog_version()
    except Exception:
        return None
    return found[0] if found else None


def _tail_request_path(*, claimed=False):
    return _stats_epoch_rebuild_path(
        "journal-tail-recovery.claimed" if claimed else "journal-tail-recovery.pending")


def journal_tail_recovery_pending() -> bool:
    """A durable request, including one whose worker died after claiming it.

    Probe in rename order. A concurrent claim must not produce two misses.
    A failed probe withholds trust until the marker is readable again.
    """
    for claimed in (False, True):
        try:
            _tail_request_path(claimed=claimed).stat()
        except FileNotFoundError:
            continue
        except OSError:
            return True
        return True
    return False


def defer_journal_tail_recovery() -> str:
    """Persist the reason before asking the existing worker for a launch.

    Its own marker only throttles launches. Failed spawns, bulk-pass handoff
    and a refused child slot all leave this separate obligation retryable.
    """
    _cctally_core.require_capability("LAUNCH", entry="defer_journal_tail_recovery")
    if _cctally_db._would_block_prod_stats(_cctally_core.DB_PATH):
        return "failed"
    marker = _tail_request_path()
    try:
        if not marker.exists():
            _cctally_db._atomic_write_private_json(marker, {
                "schemaVersion": 1, "detectedAt": int(time.time())})
    except OSError:
        return "failed"
    return defer_stats_epoch_rebuild()


def journal_tail_repaired_at() -> "int | None":
    """Through which second journal enrollment coordinates are unproven.

    An unreadable cutoff cannot justify trusting an old ordering bound.
    """
    path = _stats_epoch_rebuild_path("journal-tail-recovery.cutoff")
    try:
        record = json.loads(path.read_bytes())
    except FileNotFoundError:
        return None
    except ValueError as exc:
        raise OSError("invalid journal recovery cutoff") from exc
    if (not isinstance(record, dict) or record.get("schemaVersion") != 1
            or type(record.get("through")) is not int or record["through"] < 0):
        raise OSError("invalid journal recovery cutoff")
    return record["through"]


def _record_tail_cutoff() -> None:
    through = max(journal_tail_repaired_at() or 0, int(time.time()))
    _cctally_db._atomic_write_private_json(
        _stats_epoch_rebuild_path("journal-tail-recovery.cutoff"),
        {"schemaVersion": 1, "through": through})


@contextlib.contextmanager
def _journal_tail_claim(*, detected=False):
    """Serialize under maintenance EX and ingest, including an owner
    discovering the loss during another live rebuild (e.g. an upgrade).

    The claim survives a crash even after publication, until the cutoff
    covers captures made while the owner worked. A new detector can fill
    the pending slot at any time after this claim without losing its wake.
    """
    import _cctally_completion

    claimed = _tail_request_path(claimed=True)
    try:
        os.replace(_tail_request_path(), claimed)
    except FileNotFoundError:
        if detected:
            _cctally_db._atomic_write_private_json(claimed, {
                "schemaVersion": 1, "detectedAt": int(time.time())})
        else:
            claimed.stat()  # retry of an interrupted owner
    _cctally_db._fsync_directory(claimed.parent)
    _record_tail_cutoff()
    try:
        yield
    except _cctally_completion.ResidualObligationNotDurable as exc:
        # The new index was published. The caller still owes its wake and
        # must report residual failure separately from a failed rebuild.
        residual = exc
    else:
        residual = None
    _record_tail_cutoff()
    claimed.unlink()
    _cctally_db._fsync_directory(claimed.parent)
    if residual is not None:
        raise residual


def _recover_requested_journal_tail() -> None:
    """Run once under the detached worker claim. Only retire the request
    claimed before the locked recheck. A new detector can still fill the
    pending slot while the owner works, including after publication.
    """
    import _cctally_journal

    _cctally_core.require_capability("MAINTENANCE", entry="_recover_requested_journal_tail")
    path = _cctally_core.DB_PATH
    if _cctally_db._would_block_prod_stats(path):
        raise _cctally_db.ProdMigrationRefused("stats.db", "journal-tail-recovery")
    if _cctally_core.holds_stats_maintenance() or holds_ingest_lock():
        raise RuntimeError("journal tail recovery requires a fresh maintenance owner")
    with stats_open_time_guard():
        _cctally_db.refuse_active_stats_controls(path)
        _require_stats_legacy_wal_cold(path)
        ingest_fd = _cctally_journal._acquire_ingest_lock("authoritative", 10.0)
        if ingest_fd is None:
            raise TimeoutError("journal tail recovery could not acquire ingest")
        try:
            with _journal_tail_claim(), stats_write_scope(
                    "maintenance-journal-tail", ingest_lock=True):
                _cctally_journal.recover_journal_tail()
        finally:
            _cctally_journal._release_ingest_lock(ingest_fd)


def defer_stats_epoch_rebuild() -> str:
    """Schedule one retryable detached epoch worker without blocking callers."""
    # #787 spec 5.1: owner entry, guarded in its own frame.
    _cctally_core.require_capability("LAUNCH", entry="defer_stats_epoch_rebuild")
    import _lib_bulk_pass
    if _lib_bulk_pass.capture_active():
        # #1157 §3.3: a `_bulk-pass` child records the launch (before the
        # admission flock and the marker); the caller raises its
        # `StatsEpochRebuildDeferred` as for any pending request.
        _lib_bulk_pass.capture_launch("stats-epoch-rebuild", {})
        return "pending"
    import _lib_child_admission
    # #1157 §3.5: one high-memory child at a time in a dashboard; a request
    # that cannot be admitted now stays pending, unstamped (the epoch gate
    # asks again at the next open).
    with _lib_child_admission.launch_slot(
            "stats-epoch-rebuild",
            coalesce_key=STATS_EPOCH_REBUILD_COMMAND) as slot:
        if slot is None:
            return "pending"
        return _defer_admitted_stats_epoch_rebuild()


def _defer_admitted_stats_epoch_rebuild() -> str:
    """`defer_stats_epoch_rebuild` once its admission slot is held."""
    try:
        pathlib.Path(_cctally_core.APP_DIR).mkdir(parents=True, exist_ok=True)
        admission_fd = os.open(
            _stats_epoch_rebuild_admission_path(),
            os.O_WRONLY | os.O_CREAT,
            0o600,
        )
    except OSError:
        return "failed"
    try:
        try:
            fcntl.flock(admission_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return "pending"
        marker = _stats_epoch_rebuild_marker_path()
        try:
            age = time.time() - marker.stat().st_mtime
        except FileNotFoundError:
            age = None
        except OSError:
            return "failed"
        if age is not None and age < _STATS_EPOCH_REBUILD_RETRY_SECONDS:
            return "pending"
        # #997 D8: the marker dates the pending condition. `firstPendingAt`
        # is set when it is created and preserved by every retry; an empty
        # marker from an older binary is converted with its mtime first, so
        # refreshing the throttle never loses when the epoch went pending.
        now = _cctally_core.now_utc_iso()
        first_pending_at = (read_epoch_marker().get("firstPendingAt")
                            if age is not None else None) or now
        if _stats_epoch_rebuild_worker_active():
            # A representative replay outlives the marker retry interval.
            # Refresh the admission stamp instead of launching a process that
            # can only lose the worker flock and exit.
            if age is not None:
                try:
                    _write_epoch_marker(first_pending_at)
                except OSError:
                    pass
            return "pending"
        try:
            _write_epoch_marker(first_pending_at)
        except OSError:
            return "failed"
        # #997 D8 launch: classify, persist the reservation, spawn with the
        # launch id, then fill the child's identity (or record the failure).
        launch_id = _new_launch_id()
        if _spawner_reserve("epoch", launch_id, now) == "withheld":
            # Launch capacity, or (#1012) a contender that has not started
            # already waits on an owner not proven gone: the marker (just
            # refreshed, so the retry throttle holds) keeps the request
            # pending; nothing is spawned.
            return "pending"
        pid = _spawn_rebuild_worker(STATS_EPOCH_REBUILD_COMMAND, launch_id)
        _spawner_fill("epoch", launch_id, pid, _cctally_core.now_utc_iso())
        if pid is not None:
            return "spawned"
        _unlink_stats_epoch_marker()
        return "failed"
    finally:
        try:
            fcntl.flock(admission_fd, fcntl.LOCK_UN)
        except OSError:
            pass
        os.close(admission_fd)


def stats_rebuild_worker_blocks() -> tuple:
    """#825/#832 Codex fix-round-4 Q3: one failed try-lock per detached
    rebuild worker lock (the epoch worker's and the heal worker's), each a
    `_cctally_journal.LockBlock` naming the worker lock that refused it,
    whether it was held (contention) or the probe hit an I/O error. A worker
    lock that is free, or whose file does not exist, yields nothing: an
    unlocked probe proves no release.

    #1012: this stays lock-based, unlike the ownership probes, which never
    acquire a worker lock. Actual contention (including the window before a
    worker's run record exists) is what chooses between a release obligation
    and an inline rebuild, and a stale record must not invent an obligation.
    This function and the statusline dependency observers take only the
    worker (compatibility) lock, never a claim lock; the claim protocol keeps
    their brief holds from defeating a claimant, and a claim loser returns
    `busy` only while a positively identified live worker holds the worker
    lock this function observes (a holder may still release between that
    `busy` and this probe: spec residual R5)."""
    import _cctally_journal

    blocks = []
    for name, path in (("epoch-worker", _stats_epoch_rebuild_worker_path()),
                       ("heal-worker", _stats_heal_worker_path())):
        try:
            fd = os.open(path, os.O_RDONLY)
        except FileNotFoundError:
            continue
        except OSError:
            blocks.append(_cctally_journal.LockBlock(name, "exclusive", False))
            continue
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                blocks.append(_cctally_journal.LockBlock(
                    name, "exclusive", isinstance(exc, BlockingIOError)))
                continue
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        finally:
            os.close(fd)
    return tuple(blocks)


def cmd_stats_epoch_rebuild_internal(args) -> int:
    """Hidden detached worker: converge a pending stats epoch or journal tail,
    then — with the worker flock released — post the completion wake that
    resumes deferred statusline work (#825/#832 spec 4.3 revision 2). Only a
    publication wakes: a failed rebuild manufactures no wake."""
    if _stats_epoch_rebuild_worker(args) in (
            "success", "current", STATS_EPOCH_RESIDUAL_NOT_DURABLE):
        import _cctally_completion
        _cctally_completion.post_publication_wake()
    return 0


#: Fix round K11 (K9K10-R7): the epoch rebuild published a current index, but
#: its residual-derivation obligation could not be made durable. The epoch
#: converged (the marker is removed and the publication wake posted); the
#: worker log records the obligation failure.
STATS_EPOCH_RESIDUAL_NOT_DURABLE = "success-residual-not-durable"


def _stats_epoch_rebuild_worker(args) -> str:
    """The worker body; returns its outcome."""
    del args
    # #1012: the claim lock, then the worker lock; `busy` only against a live
    # started owner, `error` for a lock I/O failure (spec 5.3).
    claim = _claim_rebuild_worker("epoch")
    if isinstance(claim, str):
        return claim
    try:
        # #997 D8: record the run (and any dead predecessor) before any work;
        # a run that cannot be recorded does none.
        run = _WorkerRun("epoch")
        if not run.begin():
            return "error"
        outcome = "error"
        try:
            outcome = _stats_epoch_rebuild_body()
            return outcome
        finally:
            run.finish(outcome, decline_reason=_last_epoch_decline_reason)
    finally:
        _release_rebuild_worker_claim(claim)


#: Why the last `_stats_epoch_rebuild_body` of this process stopped, when the
#: user can do something about it (#1268).
_last_epoch_decline_reason: "str | None" = None


def _stats_epoch_rebuild_body() -> str:
    """Service an epoch mismatch or a distinct tail request under the worker flock."""
    global _last_epoch_decline_reason
    _last_epoch_decline_reason = None
    pending = stats_epoch_rebuild_pending(if_unknown=None)
    if pending is None:
        # #1100: a header it could not read is never "current". The marker
        # stays, so the next deferral retries.
        _log_stats_epoch_rebuild("error", error=_stats_header_unreadable())
        return "error"
    tail = journal_tail_recovery_pending()
    if not pending and not tail:
        _unlink_stats_epoch_marker()
        _log_stats_epoch_rebuild("current")
        return "current"
    import _cctally_completion
    import _cctally_journal
    try:
        prepare_stats_rebuild()
        if tail:
            # A simultaneous epoch mismatch also needs strict source
            # validation. Tail completion publishes at the current epoch.
            _recover_requested_journal_tail()
        else:
            conn = resolve_stats_epoch_mismatch()
            conn.close()
    except _cctally_completion.ResidualObligationNotDurable as exc:
        _unlink_stats_epoch_marker()
        _log_stats_epoch_rebuild(STATS_EPOCH_RESIDUAL_NOT_DURABLE,
                                 error=exc)
        return STATS_EPOCH_RESIDUAL_NOT_DURABLE
    except (Exception, _cctally_db.StatsRebuildDeferred) as exc:
        if isinstance(exc, _cctally_journal.QuotaCacheNotUpgraded):
            _last_epoch_decline_reason = CACHE_NOT_UPGRADED
        _log_stats_epoch_rebuild("error", error=exc)
        return "error"
    _unlink_stats_epoch_marker()
    _log_stats_epoch_rebuild("success")
    return "success"


def _immutable_user_version(path) -> int:
    """`PRAGMA user_version` through a transient immutable read-only
    connection, normalized to the header's unsigned value; raises
    `sqlite3.Error` when SQLite rejects the file (#1100).

    ``immutable=1`` takes no lock, writes nothing, never reads or rolls back
    a ``-journal``, never opens a WAL and creates no sidecar. Its close goes
    through SQLite's unix VFS, which defers the descriptor close while this
    process holds a lock on the inode through another connection of the same
    library, so it never drops that lock. This is a narrow exception for a
    main-file epoch hint, not a general immutable reader of a live store: the
    guarded opener and the post-open epoch gate stay authoritative."""
    uri = pathlib.Path(os.path.abspath(path)).as_uri() + "?mode=ro&immutable=1"
    conn = sqlite3.connect(uri, uri=True)
    try:
        return int(conn.execute("PRAGMA user_version").fetchone()[0]) & 0xFFFFFFFF
    finally:
        conn.close()


def _stats_user_version_hint(path) -> "int | None":
    """The header's user_version as the raw header reader classified it, read
    without a descriptor of this process's own; None when it is unknown
    (#1100).

    A raw read-only SQLite connection is not side-effect-free for a WAL
    database (it can create SHM/WAL paths) and it bypasses the
    maintenance-shared opener fence, and a raw ``open()``/close of stats.db
    releases every POSIX lock this process holds on it, another connection's
    SQLite lock included. So the hint reads through `_immutable_user_version`
    and, when SQLite rejects the file, through the 64-byte AD19 child, which
    reads the same bytes the raw reader read and applies the same magic
    check. -1 for a missing, non-regular, permission-denied, short or
    non-SQLite file, as the raw reader returned; None only when SQLite rejects
    a readable file AND the child cannot read it (a transient failure, such as
    a child that cannot start within its deadline or descriptor exhaustion)."""
    try:
        st = os.stat(path)
    except OSError:
        return -1                      # missing or unreadable, as before
    if not stat.S_ISREG(st.st_mode) or not os.access(path, os.R_OK):
        # A directory or a permission-denied file: the raw reader's `open()`
        # raised for it, deterministically, so it was -1. Neither check opens
        # a descriptor. Only a transient failure below is unknown.
        return -1
    if st.st_size < 64:
        return -1                      # short or empty, as before
    try:
        return _immutable_user_version(path)
    except sqlite3.Error:
        pass                           # SQLite rejected the file: read its bytes
    import _cctally_store_access
    out = _cctally_store_access._run_header_probe(path, length=64)
    if out is None:
        try:
            os.stat(path)
        except FileNotFoundError:
            return -1                  # removed meanwhile: missing, as before
        except OSError:
            pass
        return None                    # unknown: rejected AND unreadable
    if len(out) < 64 or out[:16] != b"SQLite format 3\x00":
        return -1
    return int.from_bytes(out[60:64], "big", signed=False)


def _raw_user_version(path) -> int:
    """The SQLite header's user_version (see `_stats_user_version_hint`), or
    -1 when it is missing, unreadable, invalid or unknown."""
    hint = _stats_user_version_hint(path)
    return -1 if hint is None else hint


def stats_epoch_rebuild_pending(path=None, *, if_unknown=False):
    """Whether an ordinary live open would require whole-journal replay.

    Missing indexes are cheap fresh installs. Invalid headers belong to the
    corruption classifier, and legacy indexes take the one-time cutover path.
    Only a post-legacy main-file header at a non-current epoch is deferrable.
    A header whose epoch is unknown (#1100) answers IF_UNKNOWN: False for the
    callers that go on to a guarded open, where the opener and the post-open
    epoch gate decide; None for the epoch worker and its diagnostics.
    """
    candidate = pathlib.Path(
        _cctally_core.DB_PATH if path is None else path
    )
    try:
        if not candidate.exists():
            return False
    except OSError:
        return False
    version = _stats_user_version_hint(candidate)
    if version is None:
        return if_unknown
    if version < 0 or version <= _cctally_core.LEGACY_STATS_HEAD:
        return False
    return version != _cctally_core.STATS_INDEX_EPOCH


def resolve_stats_epoch_mismatch():
    """Resolve a version-mismatched stats.db by journal rebuild (spec §7.1).
    Called by the detached epoch worker (``_stats_epoch_rebuild_worker``);
    an ordinary ``open_db`` defers the epoch to that worker instead of
    rebuilding inline. Returns a fresh steady-state ``open_db()`` connection
    over the rebuilt index."""
    global _EPOCH_MISMATCH_ACTIVE
    import _cctally_journal

    path = _cctally_core.DB_PATH
    if _cctally_db._would_block_prod_stats(path):
        # A dev/worktree binary must not rebuild the real prod stats.db (#146).
        raise _cctally_db.ProdMigrationRefused("stats.db", "epoch-rebuild")
    if _EPOCH_MISMATCH_ACTIVE:
        raise _cctally_db.StatsEpochMismatchError(
            "stats.db epoch rebuild did not converge to epoch "
            f"{_cctally_core.STATS_INDEX_EPOCH}; refusing to loop. Inspect the "
            "journal and run `cctally db rebuild --db stats`.")
    _EPOCH_MISMATCH_ACTIVE = True
    try:
        maint_fd = _acquire_stats_maintenance_reentrant(
            _cctally_core.STATS_LOCK_MAINTENANCE_PATH)
        try:
            # #538: this is the first operation after maintenance-exclusive
            # ownership and it performs no SQLite open.  A previous-epoch
            # dashboard may still hold the WAL/SHM mapping; applying the new
            # DELETE policy before proving a cold family would attempt an
            # in-place journal-mode conversion under that old handle.
            _require_stats_legacy_wal_cold(path)
            # Locked re-check: a sibling process may have already rebuilt it.
            # #1100: an epoch it could not read refuses (the finally below
            # releases maintenance first); it is never taken as a mismatch.
            version = _stats_user_version_hint(path)
            if version is None:
                raise _stats_header_unreadable()
            if version != _cctally_core.STATS_INDEX_EPOCH:
                hw, journal_has_bytes = (
                    _cctally_journal._journal_rebuild_snapshot()
                )
                if hw is None or not journal_has_bytes:
                    raise _cctally_db.StatsEpochMismatchError(
                        f"stats.db is at index epoch {version}, "
                        f"but this cctally builds epoch "
                        f"{_cctally_core.STATS_INDEX_EPOCH} and no journal is "
                        "present to rebuild from. The journal/ directory is the "
                        "durable source — restore it from backup, then run "
                        "`cctally db rebuild --db stats`.")
                # Total lock order is maintenance -> ingest. The epoch bump can
                # be discovered by an ordinary open or an ingest caller, so it
                # must take the ingest lock here before building and publishing
                # the replacement; callers must never enter this resolver while
                # already holding that later lock. #386: if this context DOES
                # already hold it, say so rather than deadlocking against
                # ourselves.
                if holds_ingest_lock():
                    ingest_fd = None
                else:
                    ingest_fd = _cctally_journal._acquire_ingest_lock(
                        "authoritative", 10.0
                    )
                    if ingest_fd is None:
                        raise _cctally_db.StatsEpochMismatchError(
                            "timed out waiting for journal ingest serialization "
                            "during stats.db epoch rebuild"
                        )
                try:
                    # Append the idempotent account coordinator input, then let
                    # the common rebuild cutover preserve the version-ahead
                    # family and atomically publish the current epoch.
                    #
                    # #825/#832 (spec C3/F1; Codex fix-round-1 Q1): the
                    # rebuild runs the shared derivation-completion step, which
                    # journals the decisions of every admitted reading no
                    # current binary derived — including the observation of
                    # the very tick whose open deferred here, and a reading a
                    # previous-release ingest derived unstamped. The replaced
                    # index's applied cursor is never trusted as proof that
                    # derivation completed.
                    with stats_write_scope("maintenance-epoch"):
                        _cctally_journal.run_epoch_transition()
                finally:
                    if ingest_fd is not None:
                        _cctally_journal._release_ingest_lock(ingest_fd)
        finally:
            _release_stats_maintenance_reentrant(maint_fd)
        return _cctally_core.open_db()
    finally:
        _EPOCH_MISMATCH_ACTIVE = False


# --------------------------------------------------------------------------
# #825/#832 validated read snapshots (spec section 6)
# --------------------------------------------------------------------------

#: The index object whose presence identifies the account-bound protocol's
#: interpretation of the journal. A previous-release generation (epoch 1017)
#: publishes no such table, so an index an old binary republished fails this
#: check even if its `user_version` were somehow current.
PROTOCOL_MARKER_TABLE = "journal_admission_summary"


class StatsIndexNotCurrent(RuntimeError):
    """The stats index this snapshot reads is not the current interpretation
    of the journal (another epoch, or no protocol marker): typically a
    previous-release process republished it. Nothing read from it may be
    persisted or decided on.

    Deliberately NOT an `sqlite3.DatabaseError`: a sound index at another epoch
    is not corruption, and the corruption classifier must never see it so."""


def validate_stats_identity(conn: sqlite3.Connection, *, expected_epoch: int,
                            expected_protocol: "str | None") -> None:
    """Check epoch and protocol identity on the caller's CURRENT snapshot.

    Inside a transaction both reads come from that transaction's snapshot, so
    the check and the caller's own queries describe one database state."""
    epoch = int(conn.execute("PRAGMA user_version").fetchone()[0])
    if (epoch <= _cctally_core.LEGACY_STATS_HEAD
            and int(expected_epoch) == _cctally_core.STATS_INDEX_EPOCH):
        # A legacy PRE-JOURNAL index (#825/#832 Task 4 regression fix): the
        # one-time journal cutover has not converted it yet — typically a
        # gated recompute migration is still deferred — so it was never
        # materialized from the journal and is not "another interpretation"
        # of it. No account-bound boundary exists before that cutover
        # (`AccountBoundCutoverDeferred`), so admission excludes nothing. The
        # ingest's own open admits exactly this range (`epoch_ok` in
        # `_run_stats_ingest_once`); rejecting it here made every recording
        # on such a store exit 1. A previous release's index is at 1017, far
        # above the legacy head, and stays rejected.
        return
    if epoch != int(expected_epoch):
        raise StatsIndexNotCurrent(
            f"stats index epoch {epoch} is not the current {expected_epoch}")
    if expected_protocol is not None:
        row = conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = ?",
            (PROTOCOL_MARKER_TABLE,),
        ).fetchone()
        if row is None:
            raise StatsIndexNotCurrent(
                f"stats index lacks the {expected_protocol} protocol marker")


@contextlib.contextmanager
def validated_read_snapshot(conn: sqlite3.Connection, *, expected_epoch: int,
                            expected_protocol: "str | None"):
    """ONE read snapshot whose identity is proven first.

    Joins a transaction the caller already holds; otherwise opens a deferred
    read transaction and rolls it back afterwards (the `one_read_snapshot`
    discipline). The epoch and protocol identity are read INSIDE the snapshot
    the enclosed queries use, so a reader that validated its connection at open
    cannot read an index a previous-release process republished afterwards.
    Raises `StatsIndexNotCurrent` before the block runs."""
    own = not conn.in_transaction
    if own:
        conn.execute("BEGIN")
    try:
        validate_stats_identity(conn, expected_epoch=expected_epoch,
                                expected_protocol=expected_protocol)
        yield
    finally:
        if own:
            try:
                conn.rollback()
            except sqlite3.Error:
                pass


def current_stats_snapshot(conn: sqlite3.Connection):
    """`validated_read_snapshot` at `STATS_INDEX_EPOCH` and the account-bound
    protocol: the read scope every persisted-decision owner uses."""
    import _lib_account_protocol
    return validated_read_snapshot(
        conn, expected_epoch=_cctally_core.STATS_INDEX_EPOCH,
        expected_protocol=_lib_account_protocol.PROTOCOL_GENERATION)


def require_current_stats_identity(conn: sqlite3.Connection) -> None:
    """The same check on the caller's own (write) transaction."""
    import _lib_account_protocol
    validate_stats_identity(
        conn, expected_epoch=_cctally_core.STATS_INDEX_EPOCH,
        expected_protocol=_lib_account_protocol.PROTOCOL_GENERATION)
