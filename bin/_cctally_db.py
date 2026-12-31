"""Stats.db / cache.db migration framework, dispatcher, error-banner render, `cctally db` subcommands.

Eager I/O sibling: bin/cctally loads this at startup. The framework
registers its three production stats.db migration handlers
(`001_five_hour_block_models_backfill_v1`,
`002_five_hour_block_projects_backfill_v1`,
`003_merge_5h_block_duplicates_v1`) and the conditional test-only
migrations (gated on `CCTALLY_MIGRATION_TEST_MODE=1` +
`HARNESS_FAKE_HOME_BASE`) at module-load time. Subsequent imports
through `_load_sibling` hit `sys.modules` cache and reuse the
populated registry — re-imports under SourceFileLoader DO NOT
re-execute the decorator chain, which preserves the
"registry length == NNN" invariant per-DB.

Holds:
- ``_MIGRATION_IDENT_RE``, ``add_column_if_missing`` — idempotent
  column-shape guard. Used by ``open_db`` / ``open_cache_db`` from
  bin/cctally via the eager re-export.
- ``_MIGRATION_NAME_RE``, ``Migration`` (frozen dataclass),
  ``DowngradeDetected`` exception, ``_STATS_MIGRATIONS`` /
  ``_CACHE_MIGRATIONS`` registries, ``_make_migration_decorator``,
  ``stats_migration`` / ``cache_migration`` decorator factories,
  ``_LEGACY_MARKER_ALIASES_BY_DB`` + ``_bootstrap_rename_legacy_markers``,
  ``_run_pending_migrations`` (the dispatcher).
- The three production migration handlers + the test-only
  migration-registration block.
- ``_log_migration_error``, ``_clear_migration_error_log_entries``,
  ``_render_migration_error_banner``,
  ``_print_migration_error_banner_if_needed`` — the migration-error
  sentinel surface (single source of truth per CLAUDE.md gotcha).
- ``cmd_db_status`` / ``cmd_db_skip`` / ``cmd_db_unskip`` plus
  helpers (``_db_status_for``, ``_db_status_failed_names_from_log``,
  ``_db_status_format_row``, ``_db_resolve_migration_name``,
  ``_db_path_for_label``).

What stays in bin/cctally (reached via the ``_cctally()`` accessor):
- ``open_db`` / ``open_cache_db`` — DB-open primitives that CALL
  the dispatcher; they're the boundary owners, not internal to the
  migration system.
- ``_compute_block_totals`` — Z-high callable consumed by migration
  handlers; reached via the back-ref shim at the top of this module.

Path constants reached via ``_cctally_core.X`` at call time:
``DB_PATH`` / ``CACHE_DB_PATH`` / ``LOG_DIR`` /
``MIGRATION_ERROR_LOG_PATH``. After the data-globals promotion
(2026-05-22, issue #84) ``_cctally_core`` is the single source of
truth and the only legal monkeypatch target; tests redirecting
``HOME`` via ``redirect_paths`` propagate without a sibling-side
seed block in ``bin/cctally``.

Kernel helpers (``now_utc_iso``, ``parse_iso_datetime``, ``eprint``)
are direct-imported from ``_cctally_core`` per spec §3.3.

§5.6 audit: zero monkeypatch sites on any moved symbol — the
extraction is pure-mechanical. No Option C call-site rewrites
required for test propagation.

Spec: docs/superpowers/specs/2026-05-13-bin-cctally-split-design.md
"""
from __future__ import annotations

import argparse
import contextlib
import contextvars
import datetime as dt
import enum
import errno
import fcntl
import functools
import json
import os
import pathlib
import re
import shlex
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import traceback
import uuid
from dataclasses import dataclass, field as dataclass_field
from typing import Any, Callable, Iterator, NamedTuple


def _cctally():
    """Resolve the current `cctally` module at call-time (spec §5.5)."""
    return sys.modules["cctally"]


# === Honest imports from extracted homes ===================================
# Spec 2026-05-17-cctally-core-kernel-extraction.md §3.3: kernel symbols
# import from _cctally_core. The legacy shim functions for these names
# are deleted.
import _cctally_core
from _cctally_core import (
    eprint,
    now_utc_iso,
    parse_iso_datetime,
)

# #279 S2 F2: demonstration adopter of the stdlib-logging chokepoint —
# the migration gate-defer diagnostic routes through _lib_log so
# CCTALLY_DEBUG verbosity is decided in one place.
import _lib_log
from _lib_codex_find_projection import CODEX_FIND_PROJECTION_VERSION
# #1094: the conversation FTS write guard and the direct-FTS-command
# chokepoint. Stdlib-only, imports only _cctally_core at module top.
import _lib_conversation_fts_integrity as _fts_integrity


# Production cache dispatchers hold maintenance-exclusive + the global cache
# writer flock across schema apply, every migration handler, and ledger/version
# stamps.  Older destructive handlers still acquire the global flock when
# invoked directly by their unit/golden tests; this context flag prevents those
# handlers from trying to re-lock the same flock through a second descriptor
# during a production dispatcher walk.
_CACHE_DISPATCH_WRITER_LOCK_HELD = contextvars.ContextVar(
    "_CACHE_DISPATCH_WRITER_LOCK_HELD",
    default=False,
)

# Stats migration 008 needs the same per-entry cost computation used by
# the live cost-report path. Direct import keeps the kernel single-sourced
# (no shim drift); _lib_pricing is a stdlib-only leaf module so no cycle
# risk. Other siblings (_cctally_record, _cctally_dashboard) follow the
# same direct-import pattern.
from _lib_pricing import _calculate_entry_cost, claude_usage_dict


# Module-level back-ref shim for the one Z-high callable that STAYS in
# bin/cctally. Resolves `sys.modules['cctally'].X` at CALL TIME (not
# bind time), so monkeypatches on cctally's namespace propagate into the
# moved code unchanged. `_compute_block_totals` is Z-high (reaches into
# _cctally_cache via get_claude_session_entries) and is explicitly listed
# in spec §3.7's stays-on-shim allowlist.
#
# Path constants (`MIGRATION_ERROR_LOG_PATH`, `LOG_DIR`, `DB_PATH`,
# `CACHE_DB_PATH`) are accessed via `_cctally_core.X` at call time —
# the canonical sibling pattern after the data-globals promotion
# (2026-05-22, issue #84). `_cctally_core` is the single source of
# truth and the only legal monkeypatch target; bin/cctally no longer
# seeds duplicates into this module's namespace.
def _compute_block_totals(*args, **kwargs):
    return sys.modules["cctally"]._compute_block_totals(*args, **kwargs)


def _ownership_windows_by_account(rows):
    """Group `five_hour_blocks` rows into per-account ownership contexts.

    The two child backfills walk every block row, so the row set they
    already hold IS the competing-window context each of those blocks
    needs (issue #751a). Returns ``{account_key: [OwnedWindow, ...]}``.

    A row this function cannot interpret is REPORTED rather than skipped.
    It used to be skipped, on the reasoning that defaulting to an interval
    would silently reassign entries between two windows — which is right,
    but skipping it silently is not the alternative. The caller goes on to
    price that same row and `_compute_block_totals` then raises `owner_key
    ... is absent from the competing-window context`, a diagnostic that
    names the wrong cause: the window is absent because this row could not
    be read, not because the caller asked about a window nobody declared
    (#769 S2 review P3-1). Both call sites already fail on an unparseable
    `block_start_at` of their own, so this fails no run that previously
    succeeded; it only says why.
    """
    import _lib_blocks

    def _field(row, name):
        try:
            return row[name]
        except (KeyError, IndexError):
            return None

    grouped: dict = {}
    for row in rows:
        row_id = _field(row, "id")
        parsed = {}
        for field in ("block_start_at", "five_hour_resets_at"):
            raw = _field(row, field)
            try:
                parsed[field] = parse_iso_datetime(
                    raw, f"five_hour_blocks.{field}",
                ).astimezone(dt.timezone.utc)
            except (ValueError, TypeError) as exc:
                raise ValueError(
                    f"_ownership_windows_by_account: five_hour_blocks row "
                    f"id={row_id!r} has an unusable {field}: {raw!r}"
                ) from exc
        try:
            window_key = int(_field(row, "five_hour_window_key"))
        except (ValueError, TypeError) as exc:
            raise ValueError(
                f"_ownership_windows_by_account: five_hour_blocks row "
                f"id={row_id!r} has an unusable five_hour_window_key: "
                f"{_field(row, 'five_hour_window_key')!r}"
            ) from exc
        grouped.setdefault(_field(row, "account_key"), []).append(
            _lib_blocks.OwnedWindow(
                key=window_key,
                start=parsed["block_start_at"],
                reset=parsed["five_hour_resets_at"],
            )
        )
    return grouped


# === BEGIN MOVED REGIONS ===
# Regions below are inserted verbatim from bin/cctally. Bare-name
# references to `now_utc_iso(...)`, `parse_iso_datetime(...)`,
# `_compute_block_totals(...)`, and `eprint(...)` resolve to the shims
# / direct imports above. Path-constant references
# (`MIGRATION_ERROR_LOG_PATH`, `LOG_DIR`, `DB_PATH`, `CACHE_DB_PATH`)
# are read as `_cctally_core.X` at call time (post-#84 canonical
# sibling pattern; no `c = _cctally()` binding required for path
# reads, since `_cctally_core` is direct-imported above).

# === Region 1: add_column_if_missing (was bin/cctally:8584-8621) ===

_MIGRATION_IDENT_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")


def add_column_if_missing(
    conn: sqlite3.Connection,
    table: str,
    column: str,
    decl: str,
) -> bool:
    """Add a column iff it doesn't already exist. Returns True if added.

    Idempotent guard for column-shape evolution; NOT a migration. Use this
    when the new column is nullable / has a sensible default and there is
    no data backfill required (or the backfill is a separate
    @stats_migration / @cache_migration). For data-shape changes (backfill,
    dedup, rename), write a real registered migration instead — see
    _STATS_MIGRATIONS / _CACHE_MIGRATIONS in this file.

    f-string SQL is safe because `table` and `column` come from in-script
    literals only; the regex check rejects names that don't match
    ^[a-zA-Z_][a-zA-Z0-9_]*$ as belt-and-suspenders against future misuse.
    """
    if not _MIGRATION_IDENT_RE.match(table):
        raise ValueError(f"invalid identifier (table): {table!r}")
    if not _MIGRATION_IDENT_RE.match(column):
        raise ValueError(f"invalid identifier (column): {column!r}")
    # PRAGMA table_info column 1 is `name`. Index by position (r[1]) so
    # the helper works whether the caller's connection set
    # row_factory=sqlite3.Row (open_db) or left it as the default tuple
    # factory (open_cache_db).
    cols = {
        str(r[1])
        for r in conn.execute(f"PRAGMA table_info({table})").fetchall()
    }
    if column in cols:
        return False
    conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
    return True


# === Region 2: Migration framework + dispatcher (was bin/cctally:10952-11229) ===

_MIGRATION_NAME_RE = re.compile(r"^\d{3}_[a-z0-9_]+$")


@dataclass(frozen=True)
class Migration:
    """A single registered migration.

    seq:     1-based; equals position in the registry at registration time.
    name:    "NNN_descriptive_name", written into schema_migrations.
    handler: callable(conn) that owns its own BEGIN/COMMIT/ROLLBACK.
    """
    seq: int
    name: str
    handler: Callable[[sqlite3.Connection], None]


_STATS_MIGRATIONS: list[Migration] = []
_CACHE_MIGRATIONS: list[Migration] = []
# conversations.db joins the framework (DB journal redesign spec §7.2). Shared
# list object — re-exported by ``bin/cctally`` + ``bin/_cctally_cache`` the same
# way as ``_CACHE_MIGRATIONS`` (mutate in place, never rebind).
_CONVERSATIONS_MIGRATIONS: list[Migration] = []


#: #1144 S1 U8(c): the suffix of every runtime message that claims cache.db is
#: re-derivable (Antigravity calls whose source Antigravity deleted survive
#: only in the cache).
ANTIGRAVITY_REDERIVABLE_EXCEPTION = (
    " (except Antigravity calls whose source Antigravity has deleted)")


class DowngradeDetected(Exception):
    """Raised by the dispatcher when PRAGMA user_version > len(registry).

    Means the DB was last touched by a newer cctally that has since been
    downgraded. The framework refuses to open because newer migrations
    may have written shapes the older code can't read.
    """

    def __init__(self, db_label: str, db_version: int, max_known: int):
        self.db_label = db_label
        self.db_version = db_version
        self.max_known = max_known
        db_key = "cache" if db_label.startswith("cache") else "stats"
        super().__init__(
            f"{db_label} is at version {db_version} but this cctally "
            f"only knows up to {max_known}. A newer/unreleased cctally likely "
            f"touched this data dir. Run `cctally db recover --db {db_key}` to "
            f"revert it to the known schema head (cache.db is re-derivable"
            f"{ANTIGRAVITY_REDERIVABLE_EXCEPTION} and "
            f"recovers without --yes; stats.db needs --yes and may require a "
            f"re-record afterward)."
        )


class ProdMigrationRefused(Exception):
    """Raised by the dispatcher when a git-checkout binary would forward-migrate
    the REAL prod data dir (~/.local/share/cctally), which would brick the
    installed release with DowngradeDetected (issue #142).

    Escape hatch: set CCTALLY_ALLOW_PROD_MIGRATION=1. The guard is
    connection-scoped + password-DB-resolved (see _would_block_prod_migration
    + _cctally_core._real_prod_data_dir) so it never fires on :memory:/temp/
    fake-HOME test connections. Spec:
    docs/superpowers/specs/2026-06-05-prod-migration-guard-design.md."""

    def __init__(self, db_label: str, next_migration: str):
        self.db_label = db_label
        self.next_migration = next_migration
        super().__init__(
            f"cctally: refusing to apply migration '{next_migration}' "
            f"({db_label}) to the prod data dir (~/.local/share/cctally) from "
            f"a dev checkout — a checkout may carry migrations your installed "
            f"cctally can't read, which would brick it (DowngradeDetected). "
            f"Point CCTALLY_DATA_DIR at a scratch/dev dir, or run the installed "
            f"binary. Override with CCTALLY_ALLOW_PROD_MIGRATION=1."
        )


class StatsDbCorruptError(sqlite3.DatabaseError):
    """stats.db failed the open-time probe (#279 S1 F4).

    Subclasses ``sqlite3.DatabaseError`` so graceful-degrade sites (doctor,
    dashboard/TUI background threads, the 5h-anchor fallback) keep treating it
    as a DB failure exactly as before — but command-level handlers that map DB
    errors to OTHER exit codes must re-raise it so the global staged diagnosis
    wins (``cmd_record_credit`` does; its documented DB-error exit is 3).

    stats.db is never auto-recreated the way cache.db is, and the reason is
    NOT that it is undrivable. With retained journal data it is a disposable
    index and the classifier-gated heal rebuilds it from the journal, losing
    nothing. The refusal exists for the pre-cutover install with no retained
    journal data, whose stats.db may be the only copy of its recorded history:
    an empty recreate there would destroy it silently, so the guided repair
    path runs instead.
    """


class StatsPublicationFailedError(StatsDbCorruptError):
    """A replacement stats index was published and then FAILED validation.

    Distinct from ``StatsDbCorruptError``'s ordinary case because replacement
    already occurred, so the inherited "never auto-recreated" wording would be
    false. Subclasses it deliberately: every graceful-degrade site and the CLI
    boundary's staged exit 3 keep applying unchanged (#496 S1 F1).
    """


class StatsDbMaintenanceError(sqlite3.OperationalError):
    """A guided repair owns stats.db; new cctally opens must stay out.

    ``reason`` is optional and defaults to the historical repair wording, which
    several regressions assert verbatim. #386 added a second cause — the
    opener's BOUNDED wait for ``stats.db.maintenance.lock`` expiring while some
    other maintenance command (rebuild / vacuum / rederive / skip / unskip)
    holds it exclusive — which is not a `db repair` and must not claim to be.

    ``guidance`` is set when waiting will not help (#1220): the message is
    then this sentence, which names the command that ends the block.
    """

    guidance: "str | None" = None

    def __init__(self, reason: "str | None" = None) -> None:
        super().__init__(
            reason
            or "stats.db repair is in progress; retry after the repair "
               "command exits"
        )


class StatsDbBusyError(sqlite3.OperationalError):
    """The owner's open of stats.db outlasted its wait for another
    connection's lock (#1199).

    Raised by ``open_db()`` from SQLite's own SQLITE_BUSY, which it used to
    report as corruption, with repair advice for a healthy file. Still a
    ``sqlite3.DatabaseError``, so graceful-degrade sites are unaffected; the
    CLI maps it to a staged exit 3. It carries no ``sqlite_errorcode``, so
    `_is_sqlite_busy_error` stays false for it and a cache.db writer's busy
    handling never claims a stats.db lock.
    """

    def __init__(self) -> None:
        super().__init__(
            "stats.db is busy: another process kept it locked; try again")


class StatsEpochMismatchError(sqlite3.DatabaseError):
    """A stats.db at a version-mismatched index epoch that CANNOT be rebuilt
    (DB journal redesign §7.1). Raised when ``user_version`` is neither legacy
    (<= 13) nor the current ``STATS_INDEX_EPOCH`` AND no journal is present to
    rebuild from — a hard error with guidance, never a silent rebuild-to-empty.
    Subclasses ``sqlite3.DatabaseError`` so graceful-degrade sites treat it as a
    DB failure; ``main()`` maps it to a staged exit 3."""


class StatsRebuildDeferred(BaseException):
    """A stats.db rebuild this caller must not perform inline runs detached.

    The shared parent of both deferral signals (#496 S3 §6), so every catch
    site is widened ONCE rather than growing a second name each time a rebuild
    class is detached. ``outcome`` records whether this caller spawned the
    worker, observed an existing attempt, or could not spawn it.

    This deliberately derives directly from ``BaseException``: reporting
    kernels contain many broad ``Exception`` / ``sqlite3.DatabaseError``
    fallbacks that turn missing optional data into ``n/a``. Swallowing this
    control signal there would publish a misleading partial report. The CLI
    boundary, dashboard, and statusline catch it explicitly; ``finally``
    cleanup still runs normally.

    The two subclasses are NOT interchangeable at the degrade sites: the epoch
    path describes a readable index at the wrong version and reports
    ``corruption=False``, while a deferred heal describes an index that could
    not be read and must report ``corruption=True``. Flattening them makes the
    dashboard name the wrong fault.
    """

    def __init__(self, outcome: str, message: str) -> None:
        self.outcome = str(outcome)
        super().__init__(message)


class StatsEpochRebuildDeferred(StatsRebuildDeferred):
    """A readable wrong-epoch stats index is rebuilding out of process.

    Ordinary callers must not read the schema-incompatible old index or pay
    whole-journal replay latency inline; ``main()`` maps every case to prompt
    retry guidance and exit 3.
    """

    def __init__(self, outcome: str) -> None:
        outcome = str(outcome)
        message = (
            "could not start the stats.db index epoch rebuild; retry this "
            "command shortly"
            if outcome == "failed"
            else "stats.db index epoch rebuild is running in the background; "
                 "retry shortly"
        )
        super().__init__(outcome, message)


class StatsHealDeferred(StatsRebuildDeferred):
    """A corrupt stats index is being rebuilt by the detached heal worker.

    Replaces the inline heal's return value on the path where it used to
    quarantine and rebuild while the caller waited (#496 S3 §6). The caller
    degrades where it already degrades; it never blocks on the rebuild.

    ``heal_id`` correlates this signal with the durable admitted occurrence.
    ``forensics_path`` is optional: since #530 the fresh worker captures and
    persists that bundle after maintenance drains, so the detector normally
    raises before a path exists. Both remain attributes rather than parsed
    message text.
    """

    def __init__(
        self,
        outcome: str,
        *,
        heal_id: "str | None" = None,
        forensics_path: "str | None" = None,
    ) -> None:
        outcome = str(outcome)
        self.heal_id = heal_id
        self.forensics_path = forensics_path
        message = (
            "could not start the stats.db corruption rebuild; retry this "
            "command shortly"
            if outcome == "failed"
            else "stats.db corruption rebuild is running in the background; "
                 "retry shortly"
        )
        super().__init__(outcome, message)


_SQLITE_CORRUPTION_MESSAGES = (
    "database disk image is malformed",
    "file is not a database",
    "malformed database schema",
)


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone() is not None


def _is_sqlite_corruption_error(value: object) -> bool:
    """Recognize SQLITE_CORRUPT / SQLITE_NOTADB, including string-only hops.

    Some orchestration layers intentionally serialize an inner DB failure into
    a structured ``reason`` string.  Prefer SQLite's numeric code when the
    exception still carries it, then use the narrow canonical messages for the
    string-only boundary (#314).
    """
    code = getattr(value, "sqlite_errorcode", None)
    if isinstance(code, int):
        primary = code & 0xFF
        if primary in {sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB}:
            return True
    text = str(value).casefold()
    return any(token in text for token in _SQLITE_CORRUPTION_MESSAGES)


def _is_sqlite_busy_error(value: object) -> bool:
    """Recognize an exhausted wait for another connection's lock (#1106 6.3).

    True only for an ``sqlite3.OperationalError`` whose integer
    ``sqlite_errorcode`` has primary code ``SQLITE_BUSY`` (BUSY,
    BUSY_RECOVERY, BUSY_SNAPSHOT, BUSY_TIMEOUT). There is deliberately no
    message fallback: ``SQLITE_LOCKED`` (a conflict inside this connection)
    and a codeless error built in Python keep their existing handling.
    """
    if not isinstance(value, sqlite3.OperationalError):
        return False
    code = getattr(value, "sqlite_errorcode", None)
    return isinstance(code, int) and (code & 0xFF) == sqlite3.SQLITE_BUSY


#: #1195 6.5: set while `sync_cache` (the Claude accounting sync) runs, so
#: the compatibility probes and latch reads it reaches propagate a classified
#: busy instead of reading it as an absent table, flag or schema. Every other
#: caller keeps the degrade. A scope rather than a keyword keeps each probe's
#: call shape unchanged for its other callers.
CLAUDE_BUSY_SCOPE: "contextvars.ContextVar[bool]" = contextvars.ContextVar(
    "cctally_claude_busy_scope", default=False)


def _claude_busy_propagates(exc: BaseException) -> bool:
    """Whether a probe inside the Claude accounting sync re-raises ``exc``:
    a classified busy while `CLAUDE_BUSY_SCOPE` is set (#1195 6.5)."""
    return CLAUDE_BUSY_SCOPE.get() and _is_sqlite_busy_error(exc)


def _stats_corruption_guidance() -> str:
    return (
        "stats.db is corrupt — run `cctally db repair --db stats --yes`. "
        "The repair command preserves the corrupt original before replacing "
        "anything; do not copy or restore the live DB by hand."
    )


# #195: the cache_meta flag cache migration 030 sets to arm the one-time
# cost-side re-walk that lands the cache-write TTL split on existing rows.
# `sync_cache` reads it to select SESSION_ENTRY_UPSERT_SQL_REWALK (the chained
# ON CONFLICT variant) and clears it at the end of a non-targeted full walk
# that is clean on disk (fully clean, or #916 residual-only: its only defect
# is orphan rows, and each orphan's own -1 cursor keeps selecting the chained
# variant per file if it reappears). Deliberately NOT `claude_ingest_walk_complete` — see the migration's
# docstring for why reusing that marker is both unnecessary and over-broad.
CACHE_CREATION_SPLIT_REWALK_KEY = "cache_creation_split_rewalk_pending"


class MigrationGateNotMet(Exception):
    """Migration cannot run yet because a cross-DB prerequisite is unsatisfied.

    Dispatcher treats this as transient: do NOT write to
    ``migration-errors.log``, do NOT mark the migration as skipped, do
    NOT render the error banner. Retry on the next open.

    Used by cross-DB migrations whose body needs to verify that a
    sibling DB's migration has applied AND that downstream ingest has
    repopulated the data the body depends on. The canonical use case
    is stats migration 008 (recompute weekly_cost_snapshots) which
    needs cache migration 001 (dedup wipe) AND a post-wipe
    ``sync_cache`` cycle before it can safely re-sum cost.

    Spec: docs/superpowers/specs/2026-05-22-ccusage-dedup-parity.md §D4.
    """


@dataclass(frozen=True)
class UpgradeGateInputs:
    """Frozen inputs to ``resolve_upgrade_gate`` (cctally-dev#93, spec D1).

    All fields are derived by the thin I/O shell ``_gate_001_post_ingest_completed``;
    the resolver itself does no I/O.
    """
    cache_001_state: str            # "applied" | "skipped" | "pending"
    walk_complete_since_001: bool   # cache_meta marker present; missing table -> False
    cache_has_entries: bool         # session_entries non-empty; missing table -> False
    caller_has_historical_rows: bool
    disk_state: str                 # "jsonl_present" | "pruned" | "absent" (REASON only)
    marker_state_readable: bool     # False -> schema_migrations missing OR any read transiently locked


class GateAction(enum.Enum):
    PROCEED = "proceed"   # run the recompute body
    DEFER = "defer"       # raise MigrationGateNotMet; stays pending, retried next open


@dataclass(frozen=True)
class GateResolution:
    action: GateAction
    reason: str


def resolve_upgrade_gate(inp: UpgradeGateInputs) -> GateResolution:
    """Pure decision function — the D3 truth table. First matching row wins.

    Spec: docs/superpowers/specs/2026-05-23-migration-gate-state-machine-design.md D1/D3.
    """
    # Row 1 — marker state unreadable (missing schema_migrations or transient lock).
    if not inp.marker_state_readable:
        return GateResolution(
            GateAction.DEFER,
            "cache.db migration state unreadable (no schema_migrations table yet, "
            "or transiently locked); retry on next open.",
        )
    # Row 2 — 001 not applied.
    if inp.cache_001_state == "pending":
        return GateResolution(
            GateAction.DEFER,
            "cache.db migration 001_dedup_highest_wins not yet applied; run any "
            "JSONL-reading command (e.g. `cctally weekly`) once, or "
            "`cctally db skip 001_dedup_highest_wins` to defer.",
        )
    # Rows 3/4 — 001 skipped.
    if inp.cache_001_state == "skipped":
        if inp.caller_has_historical_rows:
            return GateResolution(
                GateAction.DEFER,
                "cache.db migration 001_dedup_highest_wins is skipped while historical "
                "rows remain; deferring to avoid recomputing over stale pre-dedup "
                "session_entries. Run `cctally db unskip 001_dedup_highest_wins` then "
                "any JSONL-reading command once.",
            )
        return GateResolution(
            GateAction.PROCEED,
            "001 skipped and no historical rows to protect; proceed (body no-ops).",
        )
    # cache_001_state == "applied" below.
    # Row 5 — nothing to protect.
    if not inp.caller_has_historical_rows:
        return GateResolution(
            GateAction.PROCEED,
            "no historical rows to protect; proceed (body no-ops).",
        )
    # Row 6 — complete, non-empty post-001 cache.
    if inp.walk_complete_since_001 and inp.cache_has_entries:
        return GateResolution(
            GateAction.PROCEED,
            "complete, non-empty post-001 walk observed; proceed.",
        )
    # Row 7 — DEFER; reason branches on disk_state (decision is identical).
    if not inp.walk_complete_since_001:
        if inp.disk_state == "jsonl_present":
            reason = ("post-001 ingest walk not yet complete; run any JSONL-reading "
                      "command (e.g. `cctally weekly`) once and retry.")
        elif inp.disk_state == "pruned":
            reason = ("no complete post-001 walk and projects/ holds no JSONL; restore "
                      "the JSONL or `cctally db skip` this migration to accept stale "
                      "aggregates.")
        else:  # absent
            reason = ("no complete post-001 walk and no projects/ dir resolves; check "
                      "CLAUDE_CONFIG_DIR or `cctally db skip` this migration.")
    else:  # walk complete but cache empty (rebuild/truncation over pruned disk)
        reason = ("cache is empty after a rebuild over pruned disk; refusing to zero "
                  "historical aggregates. Restore the JSONL or `cctally db skip` this "
                  "migration.")
    return GateResolution(GateAction.DEFER, reason)


def _make_migration_decorator(registry: list[Migration], db_label: str, name: str):
    """Internal helper — builds the @stats_migration / @cache_migration decorators.

    Enforces three invariants at registration time. Checks run in this
    order so the developer sees the most actionable message first:
      1. Name matches ^\\d{3}_[a-z0-9_]+$ (well-formed) — typos beat
         contiguity errors.
      2. Name is unique within this registry — re-registration of an
         existing migration is a copy-paste bug, not a numbering bug.
      3. Numeric prefix matches len(registry) + 1 exactly (contiguity)
         — final defense against gaps / out-of-order edits.
    Failure of any → RuntimeError at script load (not silently mis-applied).
    """
    def deco(fn):
        if not _MIGRATION_NAME_RE.match(name):
            raise RuntimeError(
                f"{db_label} migration name '{name}' is invalid; "
                f"must match {_MIGRATION_NAME_RE.pattern}"
            )
        if any(m.name == name for m in registry):
            raise RuntimeError(
                f"{db_label} migration '{name}' duplicated"
            )
        seq = len(registry) + 1
        prefix = f"{seq:03d}_"
        if not name.startswith(prefix):
            raise RuntimeError(
                f"{db_label} migration #{seq} must be named '{prefix}…' "
                f"but got '{name}'"
            )
        registry.append(Migration(seq=seq, name=name, handler=fn))
        return fn
    return deco


def stats_migration(name: str):
    """Register a stats.db migration. Use as @stats_migration("NNN_descriptive_name").

    HANDLER CONTRACT — idempotency is MANDATORY, not best-effort. The
    dispatcher applies a handler and stamps its ``schema_migrations`` marker in
    a TWO-TRANSACTION window (``m.handler(conn)`` commits the data change, THEN
    ``_stamp_applied`` writes the marker in a separate transaction — see
    ``_run_pending_migrations``). A crash BETWEEN those two commits leaves the
    data change applied but unmarked, so the NEXT ``open_db()`` re-invokes the
    handler. A handler that is not idempotent (re-derives from already-migrated
    state, double-applies, or raises on a second run) corrupts or bricks the DB
    on that retry. Every handler MUST therefore be safe to run again on its own
    output: probe-then-return on the already-applied shape (a fast-path guard
    like ``if 'col' in cols(...): return``), or use ``INSERT OR IGNORE`` /
    ``UPDATE … WHERE not-yet-migrated`` / upsert idioms. The same contract
    covers a ``MigrationGateNotMet`` deferral: the dispatcher leaves the
    migration pending and re-runs it on a later open, which is just another
    handler retry. Carve-out: cache ``001_dedup_highest_wins`` stamps its marker
    ATOMICALLY inside its own ``BEGIN IMMEDIATE`` (the destructive wipe and the
    stamp must commit together), so it has no two-transaction window — but it is
    still idempotent (its in-txn ``already_applied`` re-check). Per-migration
    goldens (``tests/test_*_per_migration_goldens.py``) pin the second-invocation
    no-op; the registry-completeness guard enforces one per migration.
    """
    return _make_migration_decorator(_STATS_MIGRATIONS, "stats.db", name)


def cache_migration(name: str):
    """Register a cache.db migration. Use as @cache_migration("NNN_descriptive_name").

    HANDLER CONTRACT — idempotency is MANDATORY. See ``stats_migration`` above
    for the full statement: the dispatcher's handler-commit → marker-stamp
    two-transaction window means a crash (or a ``MigrationGateNotMet`` deferral)
    re-invokes the handler on its own output, so every handler must be safe to
    re-run (probe-then-return / ``INSERT OR IGNORE`` / not-yet-migrated guards).
    The flag-only re-ingest cache migrations (003-007, 009, 014, 017) satisfy it
    by ``_set_cache_meta`` upsert; ``001_dedup_highest_wins`` is the lone
    atomic-stamp carve-out.
    """
    return _make_migration_decorator(_CACHE_MIGRATIONS, "cache.db", name)


def conversations_migration(name: str):
    """Register a conversations.db migration (DB journal redesign spec §7.2).
    Use as @conversations_migration("NNN_descriptive_name").

    HANDLER CONTRACT — idempotency is MANDATORY. See ``stats_migration`` above
    for the full statement: the dispatcher's handler-commit → marker-stamp
    two-transaction window means a crash (or a ``MigrationGateNotMet`` deferral)
    re-invokes the handler on its own output, so every handler must be safe to
    re-run (probe-then-return / ``INSERT OR IGNORE`` / not-yet-migrated guards).
    conversations.db is re-derivable from provider JSONL, so ``open_conversations_db``
    runs the dispatcher with ``recover_version_ahead=True`` (like cache.db).
    """
    return _make_migration_decorator(
        _CONVERSATIONS_MIGRATIONS, "conversations.db", name)


# Pre-framework migration markers were stored under unprefixed names;
# the dispatcher's bootstrap rename rewrites them to NNN_ form on the
# first open_db() that runs the framework. Raw-sqlite3 db commands
# (cmd_db_status, cmd_db_skip) bypass open_db() by design and so don't
# benefit from that rename — they consult this map to recognize legacy
# rows as already-applied without mutating the DB.
_LEGACY_MARKER_ALIASES_BY_DB: dict[str, dict[str, str]] = {
    "stats.db": {
        "five_hour_block_models_backfill_v1":   "001_five_hour_block_models_backfill_v1",
        "five_hour_block_projects_backfill_v1": "002_five_hour_block_projects_backfill_v1",
        "merge_5h_block_duplicates_v1":         "003_merge_5h_block_duplicates_v1",
    },
    # cache.db has no pre-framework markers.
    "cache.db": {},
}


def _bootstrap_rename_legacy_markers(conn: sqlite3.Connection, db_label: str) -> None:
    """One-shot, idempotent: rename pre-framework marker rows to NNN_ form.

    Caller (the dispatcher, added in a later task) owns the BEGIN/COMMIT
    envelope; this fn just executes the DML inside the active transaction.
    Hardcoded against the three known stats.db markers — no-op everywhere
    else, including cache.db (which has no pre-framework markers).

    Also clears any pre-framework failure-log entries referencing the
    legacy unprefixed name, so a residual banner stops rendering once the
    rename succeeds. Without this clear, the dispatcher's success-side
    _clear_migration_error_log_entries(qualified_name) would match
    nothing and the legacy banner would persist forever (Codex P2 #5).

    Idempotent on subsequent opens: the UPDATEs find nothing to rename
    and the log clears find nothing to drop.

    Idempotent against the duplicate-marker case too: if BOTH the
    legacy (``old``) and the prefixed (``new``) rows already exist
    (e.g., a user briefly ran a dev build that prefixed the markers,
    then reverted to a pre-framework binary that re-applied the legacy
    unprefixed markers), the UPDATE would collide on the schema_migrations
    PRIMARY KEY (``name``) — observed in the wild as a recurring
    ``UNIQUE constraint failed: schema_migrations.name`` failure that
    permanently blocked the dispatcher from running ANY downstream
    migration. Resolution: DELETE the legacy row first when its
    prefixed counterpart already exists, then UPDATE the rest. The
    prefixed row wins because it carries the dispatcher-managed
    applied_at_utc that newer code reads for sequencing decisions.
    """
    aliases = _LEGACY_MARKER_ALIASES_BY_DB.get(db_label, {})
    if not aliases:
        return
    for old, new in aliases.items():
        # If the prefixed marker is already present, drop the legacy
        # duplicate (UPDATE would collide on PRIMARY KEY); keep the
        # prefixed row's applied_at_utc as authoritative.
        conn.execute(
            "DELETE FROM schema_migrations "
            " WHERE name = ? "
            "   AND EXISTS (SELECT 1 FROM schema_migrations WHERE name = ?)",
            (old, new),
        )
        conn.execute(
            "UPDATE schema_migrations SET name = ? WHERE name = ?",
            (new, old),
        )
        _clear_migration_error_log_entries(old)


def _conn_db_dir(conn: sqlite3.Connection) -> "pathlib.Path | None":
    """Resolved directory of the connection's `main` database file, or None for
    an in-memory / no-file connection (PRAGMA database_list returns '' there).
    Tuple-indexed so it works on the cache.db connection (no row_factory)."""
    for row in conn.execute("PRAGMA database_list").fetchall():
        if row[1] == "main":
            db_file = row[2]
            if not db_file:
                return None
            return pathlib.Path(db_file).resolve().parent
    return None


def _would_block_prod_migration(conn: sqlite3.Connection) -> bool:
    """True iff a git-checkout binary is about to migrate a DB that physically
    lives in the REAL prod data dir (issue #142).

    Connection-scoped (NOT global APP_DIR) so :memory:/temp/scratch connections
    never trip it; HOME-faking-immune via _real_prod_data_dir (password DB, not
    $HOME); suppressor-INDEPENDENT raw .git check so it still fires under the
    test-suite's CCTALLY_DISABLE_DEV_AUTODETECT. Escape: CCTALLY_ALLOW_PROD_MIGRATION."""
    if _cctally_core._truthy_env("CCTALLY_ALLOW_PROD_MIGRATION"):
        return False
    if not _cctally_core._has_git_checkout_marker():
        return False
    db_dir = _conn_db_dir(conn)
    if db_dir is None:
        return False
    return _cctally_core.is_protected_data_dir(db_dir)


def _refuse_prod_migration_before_schema_write(
    conn: sqlite3.Connection,
    registry: "list[Migration]",
    db_label: str,
) -> None:
    """Raise ``ProdMigrationRefused`` BEFORE the caller writes policy or DDL.

    The #142 guard lives inside ``_run_pending_migrations``, which both
    cache-open paths reach only AFTER ``apply_policy``, ``_apply_cache_schema``
    and the ``last_total_tokens`` ALTER-plus-purge. A dev-checkout binary
    pointed at the real prod dir therefore modified the production schema and
    only then refused (#566). This preflight is the same decision, evaluated
    where nothing has been written yet.

    The conditions are the dispatcher's, unchanged: there must be pending
    migrations that would advance ``user_version``
    (``cur_version < len(registry)``), and ``_would_block_prod_migration`` must
    hold — connection-scoped, password-DB-resolved, suppressor-independent,
    with ``CCTALLY_ALLOW_PROD_MIGRATION`` as the escape.

    A version-AHEAD store is deliberately NOT refused here. That is the #145
    self-heal case, which the dispatcher owns and which cache.db opts into.

    Callers must already hold cache maintenance exclusive and the global writer
    flock, so the version this reads is the one the upgrade would act on.
    """
    cur_version = conn.execute("PRAGMA user_version").fetchone()[0]
    if cur_version >= len(registry):
        return
    if not _would_block_prod_migration(conn):
        return
    raise ProdMigrationRefused(
        db_label, _first_pending_migration_name(conn, registry, cur_version)
    )


def _would_block_prod_stats(path: pathlib.Path) -> bool:
    """Path-based sibling of ``_would_block_prod_migration`` for the stats.db
    classifier-gated auto-heal + ``db rebuild --db stats`` (spec §6.3, issue
    #146): True iff a git-checkout binary would quarantine+rebuild a stats.db that
    physically lives in the REAL prod data dir. Password-DB-resolved (HOME-faking
    immune), suppressor-independent raw ``.git`` check. Escape:
    ``CCTALLY_ALLOW_PROD_MIGRATION``."""
    if _cctally_core._truthy_env("CCTALLY_ALLOW_PROD_MIGRATION"):
        return False
    if not _cctally_core._has_git_checkout_marker():
        return False
    try:
        folder = pathlib.Path(path).resolve().parent
    except OSError:
        return False
    return _cctally_core.is_protected_data_dir(folder)


# Known external cloud-sync / backup daemons that hold a DB file open and are the
# leading suspects for the region-shifting prod corruption (#336 defense 2). The
# forensics scan flags any running process whose name matches, so the auto-heal
# incident finally captures the culprit rather than only the damage.
_CORRUPTION_HOLDER_HINTS = (
    "backupd", "bird", "cloudd", "Dropbox", "GoogleDrive", "OneDrive",
    "FileProvider", "CloudDocs", "Box", "pCloud",
)


def _forensics_iso(epoch_or_now) -> str:
    if isinstance(epoch_or_now, (int, float)):
        d = dt.datetime.fromtimestamp(epoch_or_now, dt.timezone.utc)
    else:
        d = epoch_or_now
    return d.isoformat(timespec="seconds").replace("+00:00", "Z")


class CorruptionProbeDisposition(str, enum.Enum):
    """Whether the locked forensics probe confirmed physical corruption."""

    CONFIRMED = "confirmed"
    UNCONFIRMED = "unconfirmed"


@dataclass(frozen=True)
class CorruptionForensicsResult:
    """Typed result used by destructive recovery decision points."""

    path: "pathlib.Path | None"
    disposition: CorruptionProbeDisposition
    reason: str
    integrity_check: "tuple[str, ...] | str | None"


_FORENSICS_ORIGIN_MAX = 160
_FORENSICS_EXCEPTION_TYPE_MAX = 160
_FORENSICS_EXCEPTION_MESSAGE_MAX = 512
_FORENSICS_CALLSITE_TEXT_MAX = 160


def _bounded_forensics_text(value: object, limit: int) -> str:
    text = str(value)
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)] + "…"


def _corruption_trigger_record(
    origin: str, exc: BaseException,
) -> dict[str, object]:
    """Build bounded, caller-owned trigger metadata without parsing display text."""
    frames = traceback.extract_tb(exc.__traceback__, limit=32)
    call_site: dict[str, object] | None = None
    if frames:
        frame = frames[-1]
        call_site = {
            "file": _bounded_forensics_text(
                pathlib.Path(frame.filename).name,
                _FORENSICS_CALLSITE_TEXT_MAX,
            ),
            "function": _bounded_forensics_text(
                frame.name, _FORENSICS_CALLSITE_TEXT_MAX,
            ),
            "line": int(frame.lineno),
        }
    code = getattr(exc, "sqlite_errorcode", None)
    name = getattr(exc, "sqlite_errorname", None)
    exc_type = type(exc)
    return {
        "origin": _bounded_forensics_text(origin, _FORENSICS_ORIGIN_MAX),
        "exceptionType": _bounded_forensics_text(
            f"{exc_type.__module__}.{exc_type.__qualname__}",
            _FORENSICS_EXCEPTION_TYPE_MAX,
        ),
        "message": _bounded_forensics_text(
            exc, _FORENSICS_EXCEPTION_MESSAGE_MAX,
        ),
        "sqliteErrorCode": code if isinstance(code, int) else None,
        "sqliteErrorName": name if isinstance(name, str) else None,
        "tracebackCallSite": call_site,
    }


def _capture_corruption_wal_evidence(
    db_path: pathlib.Path, ts: str, *, db_label: str, trigger_exception,
) -> dict:
    """Copy the WAL/SHM bytes present at forensics time (#496 S1 F2).

    Scoped to stats.db. Retention for `logs/stats.db-corruption-forensics-<ts>/`
    is handed to S6 alongside the other new log families; nobody owns retention
    for a cache.db or conversations.db evidence directory, and those WALs are
    not bounded by stats.db's 16 MiB `journal_size_limit` — `cache.db-wal` has
    been observed above 256 MiB under a multi-agent hook storm (#297).
    Generalizing this stays available to a later session that brings its own
    retention story.

    This is a FORENSICS-TIME capture, not an exact detection-time one, and the
    difference is real: the connection whose failure classified the corruption
    is closed inside ``open_db`` before the heal hook runs, and the heal's
    locked re-check probe runs before this, so a clean close of that read-write
    connection could already have checkpointed the WAL if it was the last
    handle. Closing that residual gap means capturing at the ``open_db``
    corruption boundary, which is not this session's surface.

    Field evidence bounds the cost: 41 of the 74 retained production bundles
    recorded a non-empty WAL at exactly this point.

    Both the heal's re-check and the bundle's own integrity probe open
    read-only, and a read-only connection cannot checkpoint, so nothing between
    this capture and those probes can empty the WAL.
    """
    empty = {"disposition": None, "path": None, "bytes": {}, "reason": None}
    if db_label != "stats":
        # Recorded rather than omitted, so a cache bundle still says WHY it
        # carries no evidence.
        return {**empty, "disposition": "skipped_not_stats"}
    if trigger_exception is None or not _is_sqlite_corruption_error(
        trigger_exception
    ):
        # A deliberate `db rebuild` on a healthy index must not accumulate
        # evidence directories.
        return {**empty, "disposition": "skipped_not_corruption"}
    wal = pathlib.Path(str(db_path) + "-wal")
    try:
        wal_bytes = wal.stat().st_size
    except OSError:
        wal_bytes = 0
    if wal_bytes <= 0:
        return {**empty, "disposition": "skipped_empty"}
    try:
        evidence = (
            _cctally_core.LOG_DIR
            / f"{db_path.name}-corruption-forensics-{ts}"
        )
        evidence.mkdir(mode=0o700, parents=True, exist_ok=True)
        # The main file is deliberately NOT copied: it is tens of megabytes,
        # and the cutover's preservation retains it anyway.
        _copy_db_family(
            db_path, evidence / db_path.name, suffixes=("-wal", "-shm"),
        )
        copied: dict = {}
        for suffix in ("-wal", "-shm"):
            member = evidence / f"{db_path.name}{suffix}"
            try:
                copied[member.name] = member.stat().st_size
            except OSError:
                copied[member.name] = None
        return {
            "disposition": "captured",
            "path": str(evidence),
            "bytes": copied,
            "reason": None,
        }
    except Exception as exc:  # noqa: BLE001 — enrichment never breaks a heal
        # Deliberately broader than OSError. An escaping exception propagates
        # out of `write_corruption_forensics`, and in the cache path that
        # caller's own `except Exception` then DECLINES destructive recovery —
        # so a diagnostic copy failure would change what the heal does.
        return {
            **empty,
            "disposition": "failed",
            "reason": _bounded_forensics_text(
                exc, _FORENSICS_EXCEPTION_MESSAGE_MAX,
            ),
        }


def _describe_corruption_damage(integrity_rows, probe_db_path) -> dict:
    """Structured damage description, or a recorded reason it is unavailable.

    A forensics bundle must never fail to write because characterization
    failed, so every exception is captured rather than propagated (#496 S1 F8).
    """
    try:
        import _lib_stats_damage

        return _lib_stats_damage.describe_damage(
            integrity_rows=integrity_rows, path=probe_db_path,
        )
    except Exception as exc:
        return {
            "schemaVersion": 1,
            "method": "unavailable",
            "findings": [],
            "shapeToken": "none",
            "reason": _bounded_forensics_text(
                exc, _FORENSICS_EXCEPTION_MESSAGE_MAX,
            ),
        }


def write_corruption_forensics(
    db_path,
    *,
    probe_db_path: "pathlib.Path | None" = None,
    db_label: str = "stats",
    trigger_origin: "str | None" = None,
    trigger_exception: "BaseException | None" = None,
    return_result: bool = False,
    probe_immutable: bool = False,
    before_publish: "Callable[[], None] | None" = None,
) -> "pathlib.Path | None | CorruptionForensicsResult":
    """Write the #336-defense-2 corruption forensics bundle FIRST — before any
    quarantine/rebuild disturbs the evidence (spec §6.3). Captures the file family
    sizes+mtimes, a best-effort ``PRAGMA integrity_check``, an ``lsof`` of the
    family, and a scan of running processes for known cloud-sync/backup holders.
    Every leg degrades to a captured error string rather than raising.

    ``return_result=False`` preserves the historical path-or-None API for stats
    heal/rebuild callers. Cache recovery opts into the typed result: only a
    persisted bundle plus either a non-``ok`` integrity row or a positively
    classified corruption failure during the probe confirms destructive
    quarantine. ``probe_db_path`` lets a caller run integrity against an
    isolated family snapshot while the bundle still identifies the live
    ``db_path``. Probe/write unavailability is always unconfirmed. Confirmed
    bundles are atomically replaced and fsynced before this function returns.

    #1000: ``probe_immutable=True`` opens the integrity connection on
    ``probe_db_path`` as ``mode=ro&immutable=1`` through an escaped absolute
    URI, for a caller that checks a live main file in place: a plain
    ``mode=ro`` open of a WAL-mode store creates ``-wal``/``-shm`` beside it.
    ``before_publish``, when given, runs after the integrity probe and the
    damage scan and immediately before the bundle is published; an exception
    it raises propagates (it is outside every handler here) and nothing is
    published for that attempt.
    """
    if (trigger_origin is None) != (trigger_exception is None):
        raise ValueError(
            "trigger_origin and trigger_exception must be supplied together"
        )
    db_path = pathlib.Path(db_path)
    probe_db_path = (
        pathlib.Path(probe_db_path)
        if probe_db_path is not None
        else db_path
    )
    ts = _db_backup_timestamp()
    try:
        _cctally_core.LOG_DIR.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    out = _cctally_core.LOG_DIR / f"{db_path.name}-corruption-forensics-{ts}.json"
    bundle: dict = {
        "schemaVersion": 1,
        "capturedAtUtc": _forensics_iso(dt.datetime.now(dt.timezone.utc)),
        "sqliteRuntimeVersion": sqlite3.sqlite_version,
        "db": db_label,
        "path": str(db_path),
        "family": {},
        "integrityCheck": None,
        "probeDisposition": CorruptionProbeDisposition.UNCONFIRMED.value,
        "probeReason": "integrity_check_not_run",
        "lsof": None,
        "holders": [],
    }
    if trigger_origin is not None and trigger_exception is not None:
        bundle["trigger"] = _corruption_trigger_record(
            trigger_origin, trigger_exception,
        )
    # Capture the WAL before the integrity probe, and before anything else can
    # disturb it (#496 S1 F2). Shares the bundle's timestamp stem so the pair
    # is obvious.
    bundle["walEvidence"] = _capture_corruption_wal_evidence(
        db_path, ts, db_label=db_label, trigger_exception=trigger_exception,
    )
    try:
        import _lib_stats_wal

        bundle["walIndexEvidence"] = _lib_stats_wal.inspect_wal_index_family(
            db_path
        )
    except Exception as exc:  # noqa: BLE001 — enrichment never breaks a heal
        bundle["walIndexEvidence"] = {
            "schemaVersion": 1,
            "verdict": "unavailable",
            "captureStable": False,
            "reason": _bounded_forensics_text(
                exc, _FORENSICS_EXCEPTION_MESSAGE_MAX,
            ),
            "wal": None,
            "shm": None,
            "frameMapping": {
                "comparedCount": 0,
                "mismatchCount": 0,
                "mismatchSample": [],
                "truncated": False,
            },
        }
    for suffix in ("", "-journal", "-wal", "-shm"):
        p = pathlib.Path(str(db_path) + suffix)
        try:
            st = p.stat()
            bundle["family"][p.name] = {
                "bytes": st.st_size,
                "mtimeUtc": _forensics_iso(st.st_mtime),
                "inode": int(st.st_ino),
            }
        except OSError:
            bundle["family"][p.name] = None
    if probe_immutable:
        probe_uri = (
            pathlib.Path(os.path.abspath(probe_db_path)).as_uri()
            + "?mode=ro&immutable=1"
        )
    else:
        probe_uri = f"file:{probe_db_path}?mode=ro"
    try:
        c = sqlite3.connect(probe_uri, uri=True)
        try:
            c.execute("PRAGMA busy_timeout=2000")
            bundle["integrityCheck"] = [
                str(r[0]) for r in c.execute("PRAGMA integrity_check").fetchall()
            ]
        finally:
            c.close()
        rows = bundle["integrityCheck"]
        assert isinstance(rows, list)
        if any(row.strip().casefold() != "ok" for row in rows):
            disposition = CorruptionProbeDisposition.CONFIRMED
            reason = "integrity_check_non_ok"
        elif len(rows) == 1 and rows[0].strip().casefold() == "ok":
            disposition = CorruptionProbeDisposition.UNCONFIRMED
            reason = "integrity_check_ok"
        else:
            disposition = CorruptionProbeDisposition.UNCONFIRMED
            reason = "integrity_check_inconclusive"
    except Exception as exc:
        bundle["integrityCheck"] = (
            "error: "
            + _bounded_forensics_text(exc, _FORENSICS_EXCEPTION_MESSAGE_MAX)
        )
        if _is_sqlite_corruption_error(exc):
            disposition = CorruptionProbeDisposition.CONFIRMED
            reason = "integrity_check_corruption_error"
        else:
            disposition = CorruptionProbeDisposition.UNCONFIRMED
            reason = "integrity_check_unavailable"
    bundle["probeDisposition"] = disposition.value
    bundle["probeReason"] = reason
    # Scanned against `probe_db_path`, the same artifact `integrityCheck`
    # describes, so a `both` verdict never mixes two files.
    bundle["damage"] = _describe_corruption_damage(
        bundle["integrityCheck"], probe_db_path,
    )
    try:
        cp = subprocess.run(
            ["lsof", "--", str(db_path)],
            capture_output=True, text=True, timeout=5,
        )
        bundle["lsof"] = cp.stdout or cp.stderr or ""
    except Exception as exc:
        bundle["lsof"] = f"error: {exc}"
    try:
        cp = subprocess.run(
            ["ps", "-Axo", "pid=,comm="],
            capture_output=True, text=True, timeout=5,
        )
        for line in (cp.stdout or "").splitlines():
            low = line.lower()
            if any(h.lower() in low for h in _CORRUPTION_HOLDER_HINTS):
                bundle["holders"].append(line.strip())
    except Exception as exc:
        bundle["holders"] = [f"error: {exc}"]
    if before_publish is not None:
        before_publish()
    try:
        _atomic_write_private_json(out, bundle)
    except OSError:
        result = CorruptionForensicsResult(
            path=None,
            disposition=CorruptionProbeDisposition.UNCONFIRMED,
            reason="bundle_write_failed",
            integrity_check=(
                tuple(bundle["integrityCheck"])
                if isinstance(bundle["integrityCheck"], list)
                else bundle["integrityCheck"]
            ),
        )
        return result if return_result else None
    result = CorruptionForensicsResult(
        path=out,
        disposition=disposition,
        reason=reason,
        integrity_check=(
            tuple(bundle["integrityCheck"])
            if isinstance(bundle["integrityCheck"], list)
            else bundle["integrityCheck"]
        ),
    )
    return result if return_result else out


def _binary_version() -> "str | None":
    """The running binary's released version, or None when it cannot be read."""
    try:
        import _lib_changelog

        value = _lib_changelog._read_latest_changelog_version()
    except Exception:  # pragma: no cover — a missing CHANGELOG is not fatal
        return None
    return value[0] if value else None


@dataclass(frozen=True)
class QuarantineContext:
    """What a direct producer knows about the recovery it is quarantining for.

    #496 S6 §4.2. Supplied when a NEW pending record is created and persisted
    into it; the three resume call sites read it back from that record and pass
    none of their own, so a resuming process never invents a trigger it did not
    observe. An incident finalized without a context stays `schemaVersion: 1`,
    which the retention planner treats as unclassified and therefore protected
    — the safe direction.
    """

    trigger: str
    trigger_error: "str | None" = None
    forensics_path: "str | None" = None
    binary_version: "str | None" = None

    def to_record(self) -> "dict[str, object]":
        return {
            "trigger": self.trigger,
            "triggerError": self.trigger_error,
            "forensicsPath": self.forensics_path,
            "binaryVersion": self.binary_version,
        }


def quarantine_context(
    *,
    trigger: str,
    trigger_error: object = None,
    forensics_path: object = None,
) -> QuarantineContext:
    """Build a `QuarantineContext`, bounding the error text and stamping the
    binary version. `trigger_error` may be an exception; it is rendered and
    truncated to `_FORENSICS_EXCEPTION_MESSAGE_MAX` so a pathological SQLite
    message cannot bloat the incident manifest."""
    return QuarantineContext(
        trigger=_bounded_forensics_text(trigger, _FORENSICS_ORIGIN_MAX),
        trigger_error=(
            None
            if trigger_error is None
            else _bounded_forensics_text(
                trigger_error, _FORENSICS_EXCEPTION_MESSAGE_MAX
            )
        ),
        forensics_path=(
            None if forensics_path is None else str(forensics_path)
        ),
        binary_version=_binary_version(),
    )


def _context_from_record(raw: object) -> "QuarantineContext | None":
    """Read a persisted context back, or None when it cannot classify.

    Deliberately lenient about the optional fields and strict about `trigger`:
    a record whose trigger is missing or not a non-empty string cannot produce
    a self-classifying manifest, so the incident finalizes as v1 and stays
    protected rather than failing the resume outright. Refusing to resume over
    a metadata defect would turn a recoverable quarantine into an outage.
    """
    if not isinstance(raw, dict):
        return None
    trigger = raw.get("trigger")
    if not isinstance(trigger, str) or not trigger:
        return None

    def _text(value: object) -> "str | None":
        return value if isinstance(value, str) and value else None

    return QuarantineContext(
        trigger=trigger,
        trigger_error=_text(raw.get("triggerError")),
        forensics_path=_text(raw.get("forensicsPath")),
        binary_version=_text(raw.get("binaryVersion")),
    )


def _quarantine_pending_path(db_path: pathlib.Path) -> pathlib.Path:
    return db_path.with_name(f"{db_path.name}.quarantine-pending.json")


def _atomic_write_private_json(path: pathlib.Path, payload: dict) -> None:
    """Durably replace one private JSON control record."""
    token = f"{os.getpid()}-{time.time_ns()}-{os.urandom(8).hex()}"
    temp = path.with_name(f".{path.name}.{token}.tmp")
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        encoded = (
            json.dumps(payload, indent=2, sort_keys=True) + "\n"
        ).encode("utf-8")
        view = memoryview(encoded)
        while view:
            written = os.write(fd, view)
            if written <= 0:
                raise OSError("short write while publishing control record")
            view = view[written:]
        os.fsync(fd)
    finally:
        os.close(fd)
    try:
        os.replace(temp, path)
        _fsync_directory(path.parent)
    finally:
        try:
            temp.unlink()
        except FileNotFoundError:
            pass


def _load_pending_quarantine(db_path: pathlib.Path) -> "dict[str, Any] | None":
    pending = _quarantine_pending_path(db_path)
    if not pending.exists():
        return None
    try:
        state = json.loads(pending.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise OSError(f"invalid pending quarantine record {pending}: {exc}") from exc
    if (
        not isinstance(state, dict)
        or state.get("schemaVersion") != 1
        or state.get("originalPath") != str(db_path)
        or not isinstance(state.get("incidentPath"), str)
        or not isinstance(state.get("members"), list)
        or not all(
            isinstance(name, str)
            and name in {
                db_path.name,
                f"{db_path.name}-journal",
                f"{db_path.name}-wal",
                f"{db_path.name}-shm",
            }
            for name in state["members"]
        )
    ):
        raise OSError(f"invalid pending quarantine record {pending}")
    incident = pathlib.Path(state["incidentPath"])
    expected_root = _cctally_core.APP_DIR / "quarantine"
    try:
        if incident.parent.resolve() != expected_root.resolve():
            raise OSError(
                f"pending quarantine incident is outside {expected_root}: {incident}"
            )
    except OSError as exc:
        raise OSError(f"invalid pending quarantine incident {incident}: {exc}") from exc
    return state


_QUARANTINE_MISSING_CONTEXT_WARNED = False  # one-shot warn flag


def _reserve_quarantine_incident(
    root: pathlib.Path, db_name: str, timestamp: str
) -> pathlib.Path:
    """Atomically reserve a retention-compatible incident directory."""
    root.mkdir(parents=True, exist_ok=True)
    primary = root / f"{db_name}-{timestamp}"
    try:
        primary.mkdir()
        return primary
    except FileExistsError:
        pass

    match = re.fullmatch(r"(\d{8}T\d{6})(?:Z|_(\d{6}))", timestamp)
    if match is None:
        stem = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%S")
        first = 1
    else:
        stem = match.group(1)
        first = int(match.group(2) or "0") + 1
    for microsecond in range(first, 1_000_000):
        candidate = root / f"{db_name}-{stem}_{microsecond:06d}"
        try:
            candidate.mkdir()
            return candidate
        except FileExistsError:
            continue
    raise OSError(
        f"could not allocate a unique quarantine incident for {db_name}"
    )


def _warn_quarantine_created_without_context(incident: pathlib.Path) -> None:
    """Report a creation that supplied no `QuarantineContext` (#496 S6 §4.2).

    The incident is still finalized, as a v1 manifest. Raising instead would
    turn a metadata defect into a FAILED corruption recovery, which trades a
    permanently protected incident for lost evidence — the wrong direction. But
    the two adjacent programming errors (a context on a resume, a context with
    ``strict=False``) both raise, so this one must not be the single path that
    degrades with nothing said: a v1 incident is unclassifiable and therefore
    protected forever, and nothing else would ever explain why.
    """
    global _QUARANTINE_MISSING_CONTEXT_WARNED
    if _QUARANTINE_MISSING_CONTEXT_WARNED:
        return
    _QUARANTINE_MISSING_CONTEXT_WARNED = True
    eprint(
        f"[quarantine] created {incident} without a QuarantineContext; its "
        "manifest stays schemaVersion 1, which the retention planner treats "
        "as unclassified and never reclaims. Every production producer "
        "supplies one — report this."
    )


def _quarantine_db_family_strict(
    db_path: pathlib.Path,
    *,
    ts: "str | None" = None,
    context: "QuarantineContext | None" = None,
) -> pathlib.Path:
    """Resumably move every snapshotted family member or fail closed.

    The durable pending record is published before the first rename.  A killed
    owner or individual rename failure therefore leaves enough information for
    the next maintenance-exclusive opener to complete the exact same incident;
    recreation is forbidden until every member is present at its destination.

    ``context`` (#496 S6 §4.2) is supplied only when this call CREATES the
    pending record.  It is persisted into that record and read back on every
    resume, so the manifest describes what the process that observed the
    corruption knew rather than what a later resumer guessed.
    """
    db_path = pathlib.Path(db_path)
    pending = _quarantine_pending_path(db_path)
    state = _load_pending_quarantine(db_path)
    if state is not None and context is not None:
        raise ValueError(
            "a resume of a pending quarantine must not supply its own "
            f"context: {pending}"
        )
    if state is None:
        ts = ts or _db_backup_timestamp()
        root = _cctally_core.APP_DIR / "quarantine"
        incident = _reserve_quarantine_incident(root, db_path.name, ts)
        for directory in (root, incident):
            try:
                os.chmod(directory, 0o700)
            except OSError:
                pass
        # Move sidecars first and the main file last.  The pending record blocks
        # every opener throughout, but retaining the main file longest also
        # leaves the most useful evidence in place after an abrupt first move.
        members = [
            candidate.name
            for candidate in (
                pathlib.Path(f"{db_path}-journal"),
                pathlib.Path(f"{db_path}-wal"),
                pathlib.Path(f"{db_path}-shm"),
                db_path,
            )
            if candidate.exists()
        ]
        if not members:
            raise OSError(f"no database family exists to quarantine at {db_path}")
        state = {
            "schemaVersion": 1,
            "originalPath": str(db_path),
            "incidentPath": str(incident),
            "members": members,
            "createdAtUtc": _forensics_iso(dt.datetime.now(dt.timezone.utc)),
        }
        # Additive under the SAME record schemaVersion: an older binary reading
        # this record ignores the key and finalizes a v1 manifest rather than
        # refusing to resume, which a version bump would have caused.
        if context is not None:
            state["context"] = context.to_record()
        else:
            _warn_quarantine_created_without_context(incident)
        _atomic_write_private_json(pending, state)
    else:
        incident = pathlib.Path(state["incidentPath"])
        incident.mkdir(parents=True, exist_ok=True)

    moved: list[str] = []
    for name in state["members"]:
        src = db_path.parent / name
        dst = incident / name
        src_exists = src.exists()
        dst_exists = dst.exists()
        if src_exists and dst_exists:
            raise OSError(
                f"ambiguous quarantine member exists at source and destination: {name}"
            )
        if src_exists:
            os.replace(src, dst)
            _fsync_directory(src.parent)
            _fsync_directory(dst.parent)
        elif not dst_exists:
            raise OSError(
                f"pending quarantine member is missing at source and destination: {name}"
            )
        try:
            os.chmod(dst, 0o600)
        except OSError:
            pass
        moved.append(name)

    manifest: "dict[str, Any]" = {
        "schemaVersion": 1,
        "quarantinedAtUtc": _forensics_iso(dt.datetime.now(dt.timezone.utc)),
        "originalPath": str(db_path),
        "movedFiles": moved,
        "complete": True,
    }
    # #496 S6 §4.2: the additive v2 manifest. Every key above keeps its v1 name
    # and meaning; the bump only records that the four classification fields
    # are present. A manifest without a truthy trigger stays v1 and is treated
    # as unclassified — and therefore protected — by the retention planner.
    persisted = _context_from_record(state.get("context"))
    if persisted is not None:
        manifest.update({
            "schemaVersion": 2,
            "trigger": persisted.trigger,
            "triggerError": persisted.trigger_error,
            "forensicsPath": persisted.forensics_path,
            "binaryVersion": persisted.binary_version,
        })
    _atomic_write_private_json(incident / "manifest.json", manifest)
    _fsync_directory(incident)
    pending.unlink()
    _fsync_directory(pending.parent)
    return incident


def quarantine_db_family(
    db_path,
    *,
    ts: "str | None" = None,
    strict: bool = False,
    context: "QuarantineContext | None" = None,
) -> pathlib.Path:
    """Move a damaged DB and its SQLite journals into a single
    timestamped incident directory under ``quarantine/`` with a manifest (spec
    §6.3). NEVER deletes evidence — three renames under the caller's exclusion
    locks, not pretending to be one atomic op. ``0o700`` dir / ``0o600`` files.
    Returns the incident directory (which may be empty if nothing was present).

    ``context`` (#496 S6 §4.2) is required when CREATING a new pending record
    and must be omitted on a resume, where it is read back from that record.
    Only the strict path persists it; ``strict=False`` has no production caller.
    """
    db_path = pathlib.Path(db_path)
    if strict:
        return _quarantine_db_family_strict(db_path, ts=ts, context=context)
    if context is not None:
        raise ValueError(
            "quarantine_db_family(strict=False) does not persist a context"
        )
    ts = ts or _db_backup_timestamp()
    root = _cctally_core.APP_DIR / "quarantine"
    incident = root / f"{db_path.name}-{ts}"
    incident.mkdir(parents=True, exist_ok=True)
    for d in (root, incident):
        try:
            os.chmod(d, 0o700)
        except OSError:
            pass
    moved: list = []
    for suffix in ("", "-journal", "-wal", "-shm"):
        src = pathlib.Path(str(db_path) + suffix)
        if not src.exists():
            continue
        dst = incident / src.name
        try:
            os.replace(str(src), str(dst))
            try:
                os.chmod(dst, 0o600)
            except OSError:
                pass
            moved.append(src.name)
        except OSError as exc:
            eprint(f"[quarantine] could not move {src}: {exc}")
    manifest = {
        "schemaVersion": 1,
        "quarantinedAtUtc": _forensics_iso(dt.datetime.now(dt.timezone.utc)),
        "originalPath": str(db_path),
        "movedFiles": moved,
    }
    try:
        # The same durable private writer the strict path uses: a bare
        # write_text left the manifest at the process umask (0644 observed) and
        # unfsynced, so the incident could survive a crash while the record
        # describing it did not.
        _atomic_write_private_json(incident / "manifest.json", manifest)
    except OSError:
        pass
    return incident


#: How many quarantined same-revision groups `db rebuild` names in TEXT output
#: before summarising the rest (#374). `--json` always carries every group.
_REBUILD_CONFLICT_SAMPLE = 10


def _cache_recovery_payload(coverage) -> dict:
    """`db rebuild --json`'s `cacheRecovery` object (#496 S5b §4.7).

    `complete` is NORMALIZED here, and that is the point of the helper. The
    coverage record starts life as `{"status": "skipped", "reason": None,
    "replayedObservations": 0}` with no `complete` key at all, and a rebuild run
    with `update_quota_cache=False` never adds one — so a raw `.get("complete")`
    emitted `null`, while `_write_quota_projection_state` reads that same
    absence as COMPLETE. The JSON and the durable flag disagreed about exactly
    one state, and `if not payload["cacheRecovery"]["complete"]` got the wrong
    answer for it. The two now agree by construction: an absent key is an absent
    duty, which is complete, and `phase` says `notRun` so a consumer can still
    tell "the leg did not run" from "the leg ran and had nothing to do".
    """
    coverage = coverage or {}
    ran = "complete" in coverage
    return {
        "phase": coverage.get("status") if ran else "notRun",
        "complete": bool(coverage.get("complete")) if ran else True,
        "coveredHighWater": coverage.get("coveredHighWater"),
        "remainder": coverage.get("remainder"),
    }


class RebuildOutcome(NamedTuple):
    """What `_run_stats_rebuild_locked` did. ``declined`` is why it built
    nothing; ``obligation_failure`` a rebuild that published but could not
    record its residual obligation."""

    result: Any = None
    forensics: "pathlib.Path | None" = None
    obligation_failure: "OSError | None" = None
    declined: "str | None" = None


def _run_stats_rebuild_locked(
    *, trigger: str, forensics: bool,
) -> RebuildOutcome:
    """Replay the journal into the live stats.db, for `db rebuild` and
    `db unblock`.

    The caller holds stats maintenance EXCLUSIVE and has recorded the hold;
    this never takes it again (a second ``flock`` descriptor in one process
    conflicts with the first). The caller posts the completion wake once its
    locks are released. A failed rebuild raises. ``forensics`` writes the
    corruption bundle of an existing file first."""
    import _cctally_completion
    import _cctally_journal
    import _cctally_retention
    import _cctally_store
    # Symmetry with the auto-heal path (Task-8 P3-3): take the bounded ingest
    # lock so a concurrent ingest cycle can't write into the stats.db we are
    # about to quarantine + rebuild. Journal-is-truth makes this
    # correctness-neutral, but keeping the two rebuild paths identical avoids
    # a latent write-into-quarantined-inode surprise.
    # #386: the bounded acquire now returns None on timeout instead of an
    # UNLOCKED fd, so "we are serialized" is no longer a claim the code makes
    # about a lock it does not hold. A context that already holds the ingest
    # lock IS the serialized writer and must not wait on itself.
    if _cctally_store.holds_ingest_lock():
        ingest_fd = None
    else:
        ingest_fd = _cctally_store._heal_flock_bounded(
            _cctally_core.JOURNAL_INGEST_LOCK_PATH, 5.0)
        if ingest_fd is None:
            return RebuildOutcome(declined=(
                "another ingest holds journal.ingest.lock. Retry shortly."))
    # #496 S6 §5.3: SHARED from before the forensics bundle through the
    # final rebuild record. `rebuild_stats_index` takes it again for its own
    # preservation span; the hold is refcounted, so that is a no-op here.
    bundle = None
    try:
        with _cctally_retention.retention_shared(
                label=trigger.replace("-", " ")):
            if forensics and _cctally_core.DB_PATH.exists():
                # Forensics FIRST. The common cutover performs the final
                # drain check only after the scratch index is complete.
                bundle = write_corruption_forensics(
                    _cctally_core.DB_PATH, db_label="stats"
                )
            # #386: declare the sanctioned maintenance regime around the
            # replacement — the rebuild writes its scratch index through an
            # authorizer-armed `open_db(_target_path=...)` connection, and
            # the caller holds maintenance exclusive, which spec §3.1
            # sanctions.
            with _cctally_store.stats_write_scope("maintenance-rebuild"):
                result = _cctally_journal.rebuild_stats_index(
                    context=_cctally_journal.RebuildContext(
                        trigger=trigger,
                        trigger_error=None,
                        forensics_path=(
                            str(bundle) if bundle is not None else None
                        ),
                    ),
                    complete_derivation=True,
                )
    except _cctally_completion.ResidualObligationNotDurable as exc:
        return RebuildOutcome(forensics=bundle, obligation_failure=exc)
    finally:
        if ingest_fd is not None:
            _cctally_store._heal_release_flock(ingest_fd)
    return RebuildOutcome(result=result, forensics=bundle)


def _report_rebuild_obligation_lost(failure: OSError) -> None:
    """Report a rebuild that published but lost its residual obligation,
    after every lock is released.

    The rebuilt index IS published (spec 4.7), so its completion wake is
    posted as for any publication; only then is the obligation failure
    reported. The inputs past the rebuilt prefix stay in the journal for the
    next ingest."""
    import _cctally_completion
    _cctally_completion.post_publication_wake()
    eprint(
        "cctally: stats.db was rebuilt, but the record that the inputs "
        "written during the rebuild still need deriving could not be "
        f"saved ({failure}). Those inputs stay in the journal "
        "and the next ingest derives them; check that the data directory "
        "is writable.")


def _is_pre_journal_stats(path: pathlib.Path) -> bool:
    """Whether stats.db holds something and its header says it predates the
    journal, which then need not hold its rows (#1220 spec 6.7). A header
    that cannot be read proves nothing and answers False."""
    import _cctally_store
    if _stats_db_missing(path):
        return False
    hint = _cctally_store._stats_user_version_hint(path)
    return (hint is not None
            and 0 <= hint <= _cctally_core.LEGACY_STATS_HEAD)


def cmd_db_rebuild(args: argparse.Namespace) -> int:
    """``db rebuild --db stats`` — explicit journal replay into a fresh index
    (spec §9). Captures forensics first, builds and validates a fresh index while
    the old one remains available, then lets the common rebuild cutover preserve
    the old family and atomically publish the replacement. Held under the stats
    maintenance lock so it serializes with a concurrent auto-heal. #146 prod
    guard: a dev/worktree binary refuses to rebuild the real prod stats.db unless
    ``CCTALLY_ALLOW_PROD_MIGRATION=1``. #1220: it also refuses beside a repair
    marker or a pending quarantine record, and refuses a store from before the
    journal, which the next ordinary open imports. Exit 0 on success, 2 for the
    prod guard, 3 for a refusal or a rebuild failure."""
    from _lib_json_envelope import stamp_schema_version

    as_json = bool(getattr(args, "json", False))
    path = _cctally_core.DB_PATH
    if _would_block_prod_stats(path):
        eprint(
            "cctally: refusing to rebuild the prod stats.db "
            "(~/.local/share/cctally) from a dev checkout. Run the installed "
            "binary, or override with CCTALLY_ALLOW_PROD_MIGRATION=1."
        )
        return 2

    _cctally_core.APP_DIR.mkdir(parents=True, exist_ok=True)
    maint_fd = os.open(
        str(_cctally_core.STATS_LOCK_MAINTENANCE_PATH),
        os.O_RDWR | os.O_CREAT, 0o600,
    )
    import _cctally_completion
    try:
        fcntl.flock(maint_fd, fcntl.LOCK_EX)
        # #386: record the hold so a nested live `open_db()` does not request
        # SHARED on a second fd of this same file and self-deadlock.
        _cctally_core.note_stats_maintenance_acquired()
        try:
            refuse_active_stats_controls(path)
        except StatsDbMaintenanceError as exc:
            eprint(f"cctally: {exc}")
            return 3
        if _is_pre_journal_stats(path):
            eprint(
                "cctally: stats.db is from before the journal, so a rebuild "
                "could drop history. Run `cctally report` to import it first. "
                "If that reports a damaged database, run `cctally db repair "
                "--db stats --yes`."
            )
            return 3
        try:
            outcome = _run_stats_rebuild_locked(
                trigger="db-rebuild", forensics=True)
        except Exception as exc:
            eprint(f"cctally: stats.db rebuild failed: {exc}")
            return 3
    finally:
        try:
            _cctally_core.note_stats_maintenance_released()
            fcntl.flock(maint_fd, fcntl.LOCK_UN)
        finally:
            os.close(maint_fd)
    if outcome.declined is not None:
        eprint(f"cctally: stats.db rebuild declined: {outcome.declined}")
        return 3
    if outcome.obligation_failure is not None:
        # Fix round K11 (K9K10-R7): published, but the residual obligation
        # was not recorded; reported once every lock is released.
        _report_rebuild_obligation_lost(outcome.obligation_failure)
        return 3
    result, forensics = outcome.result, outcome.forensics
    incident = result.quarantine_dir

    total_rows = sum(result.rows_by_table.values())
    if as_json:
        payload = {
            "db": "stats",
            "segmentsRead": result.segments_read,
            "linesFolded": result.lines_folded,
            "malformed": result.malformed,
            "durationSeconds": round(result.duration_s, 3),
            "rowsByTable": result.rows_by_table,
            "totalRows": total_rows,
            "quarantineDir": str(incident) if incident else None,
            "forensicsPath": str(forensics) if forensics else None,
            # #374 — additive; DISTINCT from `db rederive --json`'s pre-existing
            # `conflicts` key (command-validation failures). Exit stays 0.
            "journalConflicts": [c.to_dict() for c in result.conflicts],
            # #402 Task A — the usable index omitted every action from these
            # whole tainted batches. Complete and deterministic in JSON.
            "journalProtocolViolations": [
                violation.to_dict()
                for violation in result.protocol_violations
            ],
            "journalAcknowledgedProtocolViolations": [
                violation.to_dict()
                for violation in result.acknowledged_protocol_violations
            ],
            # #496 S5b — the durable selector prefix of the index this rebuild
            # replaced, when it was behind that index's own applied cursor.
            # `null` in the healthy case. Reported here and in the rebuild
            # record only: the live path's own recovery is silent by §6.3.
            "selectorDesynchronized": result.selector_desynchronized,
            # #496 S5b F11 — what the quota cache leg did. `covered` is the
            # intact path: the coverage certificate proved every cache-relevant
            # journal record in the pinned prefix was already materialized, so
            # the leg took no cache writer flock and replayed nothing.
            "quotaCacheCoverage": result.quota_cache_coverage or None,
            # #496 S5b §4.7 — publication success and cache-recovery
            # completeness are DISTINCT, and a consumer must not be able to read
            # one as the other. Reaching this point means the index was built,
            # validated and published; whether the cache the quota projection
            # was materialized from had reached its pinned target is a separate
            # question with a separate answer.
            "publication": {
                "ok": True,
                "statsQuotaProjectionIncomplete": bool(
                    result.stats_quota_projection_incomplete),
            },
            "cacheRecovery": _cache_recovery_payload(
                result.quota_cache_coverage),
            # #496 S5b F12 — which journal segments the read pass skipped and,
            # per segment, why it refused the ones it read. Every refusal is a
            # silent full read by §6.3, so this and the rebuild record are the
            # only places that say which state it was.
            "segmentElision": (result.traversal or {}).get("elision"),
        }
        print(json.dumps(stamp_schema_version(payload, version=1)))
    else:
        print(
            f"cctally: rebuilt stats.db from {result.segments_read} journal "
            f"segment(s) — {result.lines_folded} lines folded, "
            f"{result.malformed} malformed, {total_rows} rows, "
            f"{result.duration_s:.2f}s."
        )
        for tbl, n in result.rows_by_table.items():
            if n:
                print(f"  {tbl}: {n}")
        if result.conflicts:
            print(
                f"  {len(result.conflicts)} quarantined same-revision "
                "group(s) — the first-written variant was used:"
            )
            # A real journal can carry hundreds of groups (292 on the maintainer's
            # own), so the text view lists a sample and points at `--json` for the
            # complete set, which is never truncated.
            for conflict in result.conflicts[:_REBUILD_CONFLICT_SAMPLE]:
                print(f"    {conflict.event_id} rev {conflict.rev} "
                      f"({len(conflict.content_hashes)} variants)")
            hidden = len(result.conflicts) - _REBUILD_CONFLICT_SAMPLE
            if hidden > 0:
                print(f"    ... and {hidden} more (see --json for all)")
            print("  Resolve with: cctally db rederive --family claude-usage")
        if result.protocol_violations:
            print(
                f"  {len(result.protocol_violations)} structural journal "
                "protocol violation(s) — affected correction batches were "
                "tainted and omitted:"
            )
            for violation in result.protocol_violations:
                print(f"    {violation.batch_id}: {violation.kind}")
        if result.acknowledged_protocol_violations:
            print(
                f"  {len(result.acknowledged_protocol_violations)} acknowledged "
                "structural journal protocol violation(s) — affected correction "
                "batches remain tainted and omitted:"
            )
            for violation in result.acknowledged_protocol_violations:
                print(
                    f"    {violation.batch_id}: {violation.kind} "
                    f"(audit {violation.audit_id})"
                )
        if incident is not None:
            print(f"  previous stats.db quarantined -> {incident}")
        if forensics is not None:
            print(f"  forensics -> {forensics}")
    # #825/#832 spec 4.3 revision 2: a completed rebuild is a live index
    # publication; its completion wake (posted with every lock released)
    # dispatches the detached continuation, so this command never waits on
    # it. A file-only no-op when nothing is pending.
    _cctally_completion.post_publication_wake()
    return 0


# --------------------------------------------------------------------------
# #1220: `db unblock` — clear stranded stats.db recovery evidence
# --------------------------------------------------------------------------

#: How long `db unblock` waits for a running maintenance command.
_STATS_UNBLOCK_WAIT_S = 15.0
_STATS_EVIDENCE_DIR_NAME = "stats-recovery-evidence"
#: The placeholder a refusal prints where the user chooses the folder.
_UNBLOCK_OTHER_FOLDER = "ANOTHER_FOLDER"

#: Set only around `db unblock`'s own rebuild: the marker beside stats.db is
#: the one that command works behind.
_STATS_MARKER_OWNED = contextvars.ContextVar(
    "_stats_marker_owned", default=False)


@contextlib.contextmanager
def owning_stats_controls() -> "Iterator[None]":
    """Let this context's rebuild pass the repair marker (#1220 spec 6.2).

    `db unblock` keeps the marker in place while it rebuilds a missing
    stats.db, so every other opener stays out until the new one is published.
    The caller holds stats maintenance EXCLUSIVE, so a marker that changes
    hands meanwhile belongs to a `db repair` waiting for that lock. Context
    local on purpose: another thread's open is still refused. A pending
    quarantine record is never excused."""
    token = _STATS_MARKER_OWNED.set(True)
    try:
        yield
    finally:
        _STATS_MARKER_OWNED.reset(token)


def stats_marker_owned() -> bool:
    """Whether this context works behind the repair marker itself."""
    return _STATS_MARKER_OWNED.get()


def _stats_db_missing(path: pathlib.Path) -> bool:
    """Whether stats.db holds nothing: absent, or a zero-byte placeholder.
    By ``stat`` only; a raw descriptor on stats.db would release this
    process's SQLite locks (#1100)."""
    try:
        return os.stat(path).st_size == 0
    except (FileNotFoundError, NotADirectoryError):
        return True


def _holds_bytes(path: pathlib.Path) -> bool:
    try:
        return os.stat(path).st_size > 0
    except (FileNotFoundError, NotADirectoryError):
        return False


def _stats_incidents(path: pathlib.Path) -> "list[pathlib.Path]":
    """The stats.db quarantine incidents, newest first (they are named by
    their time). A folder that cannot be listed raises: `glob` would answer
    "none", and a preserved copy would go unmentioned."""
    root = _cctally_core.APP_DIR / "quarantine"
    try:
        names = os.listdir(root)
    except FileNotFoundError:
        return []
    return [root / name for name in sorted(names, reverse=True)
            if name.startswith(f"{path.name}-") and (root / name).is_dir()]


def _preserved_stats_copies(path: pathlib.Path) -> "list[pathlib.Path]":
    """Every preserved stats.db main file: the quarantined ones, newest
    first, then the `stats.db.bak-*` ones, newest first."""
    quarantined = [incident / path.name for incident in _stats_incidents(path)
                   if _holds_bytes(incident / path.name)]
    backups = [path.with_name(name) for name in os.listdir(path.parent)
               if name.startswith(f"{path.name}.bak-")
               and not name.endswith(("-journal", "-wal", "-shm", ".json"))]
    backups = [entry for entry in backups
               if entry.is_file() and _holds_bytes(entry)]
    backups.sort(key=lambda entry: (entry.stat().st_mtime_ns, entry.name),
                 reverse=True)
    return quarantined + backups


def _journal_has_complete_line() -> bool:
    import _cctally_journal
    high_water = _cctally_journal.journal_safe_high_water()
    if high_water is None:
        return False
    return next(iter(_cctally_journal.iter_range(None, high_water)),
                None) is not None


def _journal_has_usage_reading() -> bool:
    """Whether any complete journal line carries usage history: an
    observation with a ``weekly_percent``, or a ``snapshot_accept`` decision
    (also what the pre-journal import writes for every old row). Stops at the
    first."""
    import _cctally_journal
    import _lib_journal
    high_water = _cctally_journal.journal_safe_high_water()
    if high_water is None:
        return False
    for _segment, _offset, raw in _cctally_journal.iter_range(
            None, high_water):
        if b"weekly_percent" not in raw and b"snapshot_accept" not in raw:
            continue
        record = _lib_journal.decode_line(raw)
        payload = record.get("payload") if record is not None else None
        if not isinstance(payload, dict):
            continue
        if (record["t"] == "obs"
                and payload.get("weekly_percent") is not None):
            return True
        if (record["t"] == "evt"
                and payload.get("kind") == "snapshot_accept"):
            return True
    return False


def _describe_file(path: pathlib.Path) -> str:
    """``path`` with its size and time, for a refusal that asks the user to
    tell files apart."""
    st = os.stat(path)
    changed = dt.datetime.fromtimestamp(st.st_mtime, dt.timezone.utc)
    return (f"{path} ({st.st_size} bytes, last changed "
            f"{changed:%Y-%m-%d %H:%M:%S} UTC)")


def _copy_back_command(source: pathlib.Path, target: pathlib.Path) -> str:
    # `-n` never overwrites; it is left out only where an empty placeholder
    # of that name is in the way and would make the copy a silent no-op.
    flag = "" if os.path.lexists(target) else "-n "
    return f"cp {flag}{shlex.quote(str(source))} {shlex.quote(str(target))}"


def _move_back_command(source: pathlib.Path, target: pathlib.Path) -> str:
    # As above; `-f` because the placeholder may be read-only.
    flag = "-f" if os.path.lexists(target) else "-n"
    return f"mv {flag} {shlex.quote(str(source))} {shlex.quote(str(target))}"


def _move_away_command(*sources: pathlib.Path) -> str:
    quoted = " ".join(shlex.quote(str(source)) for source in sources)
    return f"mv {quoted} {_UNBLOCK_OTHER_FOLDER}/"


def _stats_unblock_refusal(
    marker: StatsControl, pending: StatsControl, path: pathlib.Path,
) -> "str | None":
    """Why clearing these controls now would hide history, with the exact
    next step (#1220 spec 6.2 step 2), or None.

    Each printed step ends the state it answers: it puts the named file
    beside stats.db, or takes it away from the place that was checked."""
    import _lib_doctor
    again = f"Then run `{_lib_doctor.STATS_UNBLOCK_COMMAND}` again."
    folder = f"(replace {_UNBLOCK_OTHER_FOLDER} with an existing folder)"
    copies = _preserved_stats_copies(path)
    lines: "list[str]" = []
    if _stats_db_missing(path):
        # An ordinary open of a missing stats.db deletes such a file.
        orphans = [orphan for orphan in (
            path.with_name(f"{path.name}-wal"),
            path.with_name(f"{path.name}-journal")) if _holds_bytes(orphan)]
        if orphans:
            lines.append(
                "stats.db is missing, but a file that may be needed to "
                "recover its last changes is still there. Nothing was "
                "changed.")
            lines += [f"  {_describe_file(orphan)}" for orphan in orphans]
            if copies:
                lines.append(
                    "To keep those changes, copy the matching stats.db back "
                    "beside it. The preserved copies are:")
                lines += [f"    {_copy_back_command(copy, path)}"
                          for copy in copies]
            else:
                lines.append(
                    "To keep those changes, copy the matching stats.db back "
                    f"to {path}. No preserved copy was found in the cctally "
                    "data folder.")
            lines.append(
                "To rebuild from the journal without them, move the file to "
                f"another folder {folder}:")
            lines.append(f"    {_move_away_command(*orphans)}")
        elif copies and not _journal_has_usage_reading():
            newest = copies[0]
            family = [(newest, path)] + [
                (newest.with_name(f"{newest.name}{suffix}"),
                 path.with_name(f"{path.name}{suffix}"))
                for suffix in ("-wal", "-journal")
                if _holds_bytes(newest.with_name(f"{newest.name}{suffix}"))]
            lines.append(
                "stats.db is missing and the journal holds no usage reading, "
                "but a preserved copy exists. Nothing was changed.")
            lines.append(f"  {_describe_file(newest)}")
            lines.append("To use that copy, put it back:")
            lines += [f"    {_copy_back_command(source, target)}"
                      for source, target in family]
            lines.append(
                "To go on with what the journal has, move every preserved "
                f"copy to another folder {folder}:")
            for copy in copies:
                if copy.name == path.name:
                    lines.append(f"    {_move_away_command(copy.parent)}")
                else:
                    lines.append("    " + _move_away_command(*[
                        member for member in (
                            copy.with_name(f"{copy.name}{suffix}")
                            for suffix in ("", "-wal", "-journal", "-shm"))
                        if os.path.lexists(member)]))
    elif pending.state != "absent":
        if pending.record is not None:
            incident = pathlib.Path(pending.record["incidentPath"])
        else:
            incident = next(iter(_stats_incidents(path)), None)
        split = [] if incident is None or _entry_present(
            incident / path.name) else [
            incident / f"{path.name}{suffix}"
            for suffix in ("-wal", "-journal")
            if _holds_bytes(incident / f"{path.name}{suffix}")
            and not _holds_bytes(path.with_name(f"{path.name}{suffix}"))]
        if split:
            lines.append(
                "an interrupted recovery moved a file away that may hold the "
                "last changes of this stats.db. Nothing was changed.")
            lines += [f"  {_describe_file(member)}"
                      for member in (path, *split)]
            lines.append(
                "If the file was split from this stats.db, stop cctally and "
                "move it back:")
            lines += [
                "    " + _move_back_command(member, path.with_name(member.name))
                for member in split]
            lines.append(
                "If it was not, or if you are not sure, move it to another "
                f"folder and keep it {folder}:")
            lines.append(f"    {_move_away_command(*split)}")
    if not lines:
        return None
    return "\n".join([*lines, again])


@dataclass
class _StatsUnblock:
    """What one `db unblock` run has done so far."""

    evidence: "pathlib.Path | None" = None
    moved: "list[dict]" = dataclass_field(default_factory=list)
    missing: bool = False
    rebuilt: bool = False
    result: Any = None
    obligation_failure: "OSError | None" = None
    preserved: "pathlib.Path | None" = None
    missing_members: "list[str]" = dataclass_field(default_factory=list)

    def move(self, kind: str, source: pathlib.Path) -> None:
        """Move one file or directory aside: one rename, then the syncs."""
        target = self.evidence / source.name
        os.rename(source, target)
        _fsync_directory(self.evidence)
        _fsync_directory(source.parent)
        self.moved.append({"kind": kind, "path": str(target)})

    def drop_empty_evidence(self) -> None:
        """After a failure: nothing prunes the evidence folders, so one that
        received no file must not stay behind."""
        if self.evidence is None:
            return
        try:
            os.rmdir(self.evidence)
        except OSError:
            return  # it holds a file
        self.evidence = None


def _create_stats_evidence_dir() -> pathlib.Path:
    root = _cctally_core.APP_DIR / _STATS_EVIDENCE_DIR_NAME
    try:
        os.mkdir(root, 0o700)
        _fsync_directory(root.parent)
    except FileExistsError:
        pass
    target = root / f"{_db_backup_timestamp()}-{os.urandom(4).hex()}"
    os.mkdir(target, 0o700)
    _fsync_directory(root)
    return target


def _clear_stranded_stats_marker(
    path: pathlib.Path, run: _StatsUnblock,
) -> StatsControl:
    """Move the stranded marker aside, unless a `db repair` has taken it
    over; returns what the last inspection found.

    Under the removal lock, which every remover holds, so the record judged
    is the one moved. An empty directory-form marker holds nothing to keep,
    and only ``rmdir`` is safe for it: a new owner may publish onto an empty
    directory at any moment, and ``rmdir`` then fails."""
    marker = _repair_marker_path(path)
    with _owner_record_removal_lock(marker):
        for _attempt in range(_OWNER_RECORD_READ_ATTEMPTS):
            control = inspect_stats_repair_marker(path)
            if control.state != "stranded":
                return control
            if (stat.S_ISDIR(os.lstat(marker).st_mode)
                    and not os.listdir(marker)):
                try:
                    os.rmdir(marker)
                except OSError as exc:
                    if exc.errno in (errno.ENOTEMPTY, errno.EEXIST):
                        continue
                    raise
                _fsync_directory(marker.parent)
            else:
                run.move("repair_marker", marker)
            return control
    raise OSError(f"{marker} kept changing while it was being cleared")


def _unblock_stats_locked(path: pathlib.Path, run: _StatsUnblock) -> "str | None":
    """Clear the controls beside stats.db; the caller holds maintenance
    EXCLUSIVE. Returns why it did not finish, or None.

    From the first move until the last step `stats.db.repairing` exists
    without a gap, so an interruption at any point leaves a dead owner's
    marker: the state this command clears, which keeps every opener out
    meanwhile (#1220 spec 6.2 step 3)."""
    marker = inspect_stats_repair_marker(path)
    pending = inspect_pending_quarantine(path)
    if marker.state == pending.state == "absent":
        return None
    if marker.state == "live":
        return str(StatsDbMaintenanceError())
    for control in (marker, pending):
        if control.state == "unverifiable":
            return stats_control_message(control)
    refusal = _stats_unblock_refusal(marker, pending, path)
    if refusal is not None:
        return refusal
    run.missing = _stats_db_missing(path)
    if run.missing:
        run.preserved = next(iter(_preserved_stats_copies(path)), None)
    if pending.record is not None:
        incident = pathlib.Path(pending.record["incidentPath"])
        run.missing_members = [
            name for name in pending.record["members"]
            if not _entry_present(path.with_name(name))
            and not _entry_present(incident / name)]

    run.evidence = _create_stats_evidence_dir()
    claim = None
    if marker.state == "absent":
        # Never over a stranded marker: a claim removes it first and leaves a
        # moment in which nothing blocks an opener.
        claim, reason = _claim_repair_marker(path)
        if claim is None:
            return reason
    if pending.state != "absent":
        run.move("pending_quarantine", _quarantine_pending_path(path))
    failure = None
    if run.missing:
        for suffix in ("", "-journal", "-wal", "-shm"):
            member = path.with_name(f"{path.name}{suffix}")
            if os.path.lexists(member):
                run.move("family_member", member)
        if _journal_has_complete_line():
            failure = _rebuild_missing_stats(path, run)
            if _stats_db_missing(path):
                # Not published: the marker keeps an ordinary open from
                # creating an empty index in its place.
                return failure
    if claim is not None:
        _release_repair_marker(path, claim)
    else:
        last = _clear_stranded_stats_marker(path, run)
        if last.state == "live":
            return str(StatsDbMaintenanceError())
        if last.state == "unverifiable":
            return stats_control_message(last)
    return failure


def _rebuild_missing_stats(
    path: pathlib.Path, run: _StatsUnblock,
) -> "str | None":
    """Rebuild the missing stats.db behind the repair marker; returns the
    failure text."""
    import _lib_doctor
    eprint("cctally: rebuilding stats.db from the journal. With a long "
           "history this can take many minutes.")
    try:
        with owning_stats_controls():
            outcome = _run_stats_rebuild_locked(
                trigger="db-unblock", forensics=False)
        reason = outcome.declined
    except Exception as exc:  # noqa: BLE001 — reported, exit 3
        outcome, reason = None, str(exc)
    if outcome is not None and outcome.declined is None:
        run.rebuilt = True
        run.result = outcome.result
        run.obligation_failure = outcome.obligation_failure
        return None
    if not _stats_db_missing(path):
        return f"stats.db rebuild failed: {reason}"
    return (f"stats.db could not be rebuilt: {reason}\nIt stays blocked; "
            f"running `{_lib_doctor.STATS_UNBLOCK_COMMAND}` again retries.")


def cmd_db_unblock(args: argparse.Namespace) -> int:
    """``db unblock --db stats`` — move a stranded repair marker or pending
    quarantine record aside (#1220).

    It never opens, changes or replaces a stats.db that holds anything; it
    rebuilds a missing one from the journal before any opener can create an
    empty one. When clearing the block would hide history it changes nothing
    and prints the exact next step. Exit 0 when the block is cleared or there
    is none, 2 for the prod guard, 3 for every refusal or failure."""
    # #787 spec 5.1: owner entry, guarded in its own frame.
    _cctally_core.require_capability("MAINTENANCE", entry="cmd_db_unblock")
    from _lib_cache_writer_lock import (
        acquire_ordered_flocks,
        release_cache_writer_flocks,
    )
    from _lib_json_envelope import stamp_schema_version
    import _cctally_completion

    path = _cctally_core.DB_PATH
    if _would_block_prod_stats(path):
        eprint(
            "cctally: refusing to unblock the prod stats.db "
            "(~/.local/share/cctally) from a dev checkout. Run the installed "
            "binary, or override with CCTALLY_ALLOW_PROD_MIGRATION=1."
        )
        return 2
    _cctally_core.APP_DIR.mkdir(parents=True, exist_ok=True)
    held = acquire_ordered_flocks(
        [(_cctally_core.STATS_LOCK_MAINTENANCE_PATH, fcntl.LOCK_EX)],
        timeout=_STATS_UNBLOCK_WAIT_S,
    )
    if held is None:
        eprint(
            "cctally: db unblock declined: another maintenance operation "
            "holds stats.db.maintenance.lock. Retry shortly."
        )
        return 3
    run = _StatsUnblock()
    _cctally_core.note_stats_maintenance_acquired()
    try:
        failure = _unblock_stats_locked(path, run)
    except Exception as exc:  # noqa: BLE001 — every failure is exit 3
        failure = f"db unblock failed: {exc}"
    finally:
        _cctally_core.note_stats_maintenance_released()
        release_cache_writer_flocks(held)
    if run.obligation_failure is not None:
        _report_rebuild_obligation_lost(run.obligation_failure)
    elif run.rebuilt:
        _cctally_completion.post_publication_wake()
    if failure is not None:
        run.drop_empty_evidence()
        eprint(f"cctally: {failure}")
    if failure is not None or run.obligation_failure is not None:
        if run.evidence is not None:
            eprint(f"The files moved aside are in {run.evidence}.")
        return 3
    if getattr(args, "json", False):
        print(json.dumps(stamp_schema_version({
            "db": "stats",
            "status": "clear" if run.evidence is None else "unblocked",
            "evidenceDir": (
                None if run.evidence is None else str(run.evidence)),
            "moved": run.moved,
            "rebuilt": run.rebuilt,
            "preservedCopy": (
                None if run.preserved is None else str(run.preserved)),
            "missingMembers": run.missing_members,
        }, version=1)))
        return 0
    if run.evidence is None:
        print("cctally: nothing is blocking stats.db.")
        return 0
    print("cctally: stats.db is no longer blocked.")
    for item in run.moved:
        print(f"  moved aside -> {item['path']}")
    if not run.missing:
        print("  stats.db was left as it was.")
    elif run.rebuilt:
        print("  stats.db was missing and was rebuilt from the journal "
              f"({run.result.segments_read} segment(s), "
              f"{run.result.lines_folded} lines folded).")
    else:
        print("  stats.db is missing, the journal is empty and no preserved "
              "copy was found, so the next command starts with no history.")
    if run.missing_members:
        print("  recorded files that no longer exist anywhere: "
              + ", ".join(run.missing_members))
    if run.preserved is not None:
        print(f"  a preserved stats.db is kept at {run.preserved}; the "
              "rebuilt one comes from the journal, not from that copy.")
    return 0


def _first_pending_migration_name(
    conn: sqlite3.Connection, registry: "list[Migration]", cur_version: int
) -> str:
    """Best-effort name of the first not-yet-applied migration, for the refusal
    message. Marker-aware (handles skip-gaps + db-unskip's user_version=0) with
    a raw-index fallback. Legacy unprefixed markers are an accepted imperfection
    — the name is a human hint, not load-bearing."""
    try:
        applied = {r[0] for r in conn.execute(
            "SELECT name FROM schema_migrations").fetchall()}
    except sqlite3.OperationalError:
        applied = set()
    try:
        skipped = {r[0] for r in conn.execute(
            "SELECT name FROM schema_migrations_skipped").fetchall()}
    except sqlite3.OperationalError:
        skipped = set()
    for m in registry:
        if m.name not in applied and m.name not in skipped:
            return m.name
    return registry[cur_version].name


# #1068 D3 — the migration fence and the per-store incarnation id. A fence is
# one ``cache_meta`` row per dispatcher run, keyed ``migration_fence:<token>``;
# a store holding any such row is mid-migration, so a reader must not reuse a
# stored rollup row and a writer must not certify one. The fence lock
# ``<main database path>.fence.lock`` is held SHARED by every run for its whole
# lifetime (taken outside any SQLite transaction), and EXCLUSIVE, non-blocking,
# only by the one cleanup transaction that removes rows left by finished or
# dead runs. Every transaction that removes a fence row or deletes ledger rows
# replaces the store's incarnation id, so a fingerprint epoch recorded before a
# migration-state change never becomes current again.
_FENCED_DB_LABELS = ("cache.db", "conversations.db")
_MIGRATION_FENCE_PREFIX = "migration_fence:"
# The exclusive upper bound of the prefix range (':' + 1 == ';'), so the
# fence lookup is a primary-key range seek on ``cache_meta``.
_MIGRATION_FENCE_UPPER = "migration_fence;"
_INCARNATION_KEYS = {
    "cache.db": "cache_incarnation_id",
    "conversations.db": "conversations_incarnation_id",
}


def _ensure_store_incarnation_id(conn: sqlite3.Connection, db_label: str) -> None:
    """Insert the store's incarnation id when absent. Does not commit.

    Reads first, so a store that already carries its id opens no write
    transaction (this runs on every writer open and every ``sync_cache``)."""
    key = _INCARNATION_KEYS[db_label]
    try:
        if conn.execute(
            "SELECT 1 FROM cache_meta WHERE key=?", (key,)
        ).fetchone() is not None:
            return
    except sqlite3.OperationalError as exc:
        # #1195 6.5: inside the Claude accounting sync a busy cache.db is not
        # an absent table.
        if db_label == "cache.db" and _claude_busy_propagates(exc):
            raise
        pass  # cache_meta absent: created below
    conn.execute(
        "CREATE TABLE IF NOT EXISTS cache_meta (key TEXT PRIMARY KEY, value TEXT)")
    conn.execute(
        "INSERT OR IGNORE INTO cache_meta(key, value) VALUES(?, ?)",
        (key, uuid.uuid4().hex),
    )


def _rotate_store_incarnation_id(conn: sqlite3.Connection, db_label: str) -> None:
    """Replace the store's incarnation id with a fresh random value. Does not
    commit: the caller's transaction carries the change it accompanies."""
    _set_cache_meta(conn, _INCARNATION_KEYS[db_label], uuid.uuid4().hex)


def _fence_lock_path(conn: sqlite3.Connection) -> "pathlib.Path | None":
    """``<main database path>.fence.lock``, or None for a connection without a
    main file (in-memory or temporary), where the fence protocol is skipped."""
    for row in conn.execute("PRAGMA database_list").fetchall():
        if row[1] == "main":
            db_file = row[2]
            if not db_file:
                return None
            return pathlib.Path(f"{db_file}.fence.lock")
    return None


def _store_fence_rows_present(conn: sqlite3.Connection) -> bool:
    """True when ``main.cache_meta`` holds a fence row; False when it holds
    none or the table is absent (the dispatcher's own probe, not the reader's
    fail-closed ``migration_fence_present``)."""
    try:
        return conn.execute(
            "SELECT 1 FROM cache_meta WHERE key >= ? AND key < ? LIMIT 1",
            (_MIGRATION_FENCE_PREFIX, _MIGRATION_FENCE_UPPER),
        ).fetchone() is not None
    except sqlite3.OperationalError:
        return False


def migration_fence_present(conn: sqlite3.Connection, schema: str) -> bool:
    """True when ``<schema>.cache_meta`` holds any fence row, or when that
    store's ``cache_meta`` cannot be read (fail closed). False when the store
    has no ``cache_meta`` table at all."""
    if not _MIGRATION_IDENT_RE.match(schema):
        raise ValueError(f"invalid identifier: {schema!r}")
    try:
        if conn.execute(
            f"SELECT 1 FROM {schema}.sqlite_master "
            "WHERE type='table' AND name='cache_meta'"
        ).fetchone() is None:
            return False
        return conn.execute(
            f"SELECT 1 FROM {schema}.cache_meta "
            "WHERE key >= ? AND key < ? LIMIT 1",
            (_MIGRATION_FENCE_PREFIX, _MIGRATION_FENCE_UPPER),
        ).fetchone() is not None
    except sqlite3.Error:
        return True


def _open_fence_lock_fd(lock_path: pathlib.Path) -> int:
    return os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o600)


def _try_clear_inactive_migration_fences(
    conn: sqlite3.Connection, db_label: str,
) -> bool:
    """Remove every fence row when no dispatcher run is active (D3).

    Takes the fence lock EXCLUSIVE without waiting; holding it proves no run
    holds the shared side, so every remaining row belongs to a finished or dead
    run. Deletes them all and rotates the incarnation id in one transaction,
    acquiring no other lock. True only when it held the lock and removed rows.
    Skipped on a connection without a main file or one already inside a
    transaction (committing a caller's transaction is never this helper's
    call)."""
    # #787 spec 5.1: owner entry, guarded in its own frame.
    _cctally_core.require_capability("MAINTENANCE", entry="_try_clear_inactive_migration_fences")
    if db_label not in _FENCED_DB_LABELS:
        return False
    lock_path = _fence_lock_path(conn)
    if lock_path is None or conn.in_transaction:
        return False
    if not _store_fence_rows_present(conn):
        return False
    try:
        fd = _open_fence_lock_fd(lock_path)
    except OSError:
        return False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return False  # an active run holds it shared: its row stays
        try:
            cur = conn.execute(
                "DELETE FROM cache_meta WHERE key >= ? AND key < ?",
                (_MIGRATION_FENCE_PREFIX, _MIGRATION_FENCE_UPPER),
            )
            removed = max(cur.rowcount, 0)
            if removed:
                _rotate_store_incarnation_id(conn, db_label)
            conn.commit()
        except sqlite3.OperationalError:
            # Best effort: a busy store keeps its rows (still fenced, so
            # still safe) and the next entry retries.
            try:
                conn.rollback()
            except sqlite3.Error:
                pass
            return False
        except BaseException:
            try:
                conn.rollback()
            except sqlite3.Error:
                pass
            raise
        return removed > 0
    finally:
        os.close(fd)  # closing the descriptor releases the flock


class _MigrationFenceRun:
    """One dispatcher run's fence: its shared fence lock and its own row (D3).

    Inert for an unfenced label and for a connection without a main file."""

    def __init__(self, conn: sqlite3.Connection, db_label: str) -> None:
        self._conn = conn
        self._db_label = db_label
        self._fd: "int | None" = None
        self.token: "str | None" = None

    def begin(self) -> None:
        if self._db_label not in _FENCED_DB_LABELS:
            return
        lock_path = _fence_lock_path(self._conn)
        if lock_path is None:
            return
        try:
            self._fd = _open_fence_lock_fd(lock_path)
        except OSError:
            # No lock file can be made beside the store: the row is still
            # written, so readers and certifying writers are still fenced.
            self._fd = None
        try:
            if self._fd is not None:
                # Blocking: it waits only for an exclusive cleanup's single
                # transaction, and this connection holds no SQLite lock here.
                fcntl.flock(self._fd, fcntl.LOCK_SH)
            self.token = uuid.uuid4().hex
            _set_cache_meta(
                self._conn, _MIGRATION_FENCE_PREFIX + self.token, now_utc_iso())
            self._conn.commit()
        except BaseException:
            # #1068 review F2: the caller's release runs only after begin()
            # returns, so any setup failure once the descriptor is open (the
            # lock, the token, the row write or its commit) must release the
            # shared lock itself; held until process exit, it would block
            # every exclusive cleanup of leftover fence rows.
            self.token = None
            self.release()
            raise

    def retire_in_current_transaction(self) -> None:
        """Delete this run's row and rotate the incarnation id; the caller's
        ``user_version`` commit carries both."""
        if self.token is None:
            return
        self._conn.execute(
            "DELETE FROM cache_meta WHERE key=?",
            (_MIGRATION_FENCE_PREFIX + self.token,),
        )
        _rotate_store_incarnation_id(self._conn, self._db_label)
        self.token = None

    def release(self) -> None:
        if self._fd is not None:
            try:
                os.close(self._fd)
            finally:
                self._fd = None


def _recover_version_ahead(
    conn: sqlite3.Connection,
    registry: list[Migration],
    db_label: str,
) -> dict:
    """Reconcile a version-ahead DB down to this binary's known head (issue #145).

    A DB whose ``PRAGMA user_version`` exceeds ``len(registry)`` was last
    touched by a newer/unreleased cctally. cache.db is fully re-derivable
    (except Antigravity calls whose source Antigravity has deleted), so we heal in place instead of bricking: trim the unknown (ahead) markers from
    BOTH ledger tables, then reconcile ``user_version``.

    We DELIBERATELY do not blind-set ``user_version = len(registry)``: the
    dispatcher treats ``schema_migrations_skipped`` as authoritative and only
    advances ``user_version`` when every known migration is applied-or-skipped.
    So we trim unknown rows from both tables (Codex review P1 #1), then set
    ``user_version = len(registry)`` only if every known migration is
    applied-or-skipped; otherwise ``0`` so the dispatcher's normal walk re-runs
    the still-pending known migrations idempotently (Codex review P1 #2) — never
    cementing a fast-path past a genuinely-missing known migration.

    Extra tables/columns the unknown migration created are left inert (SQLite
    tolerates them; cache is re-derivable). Idempotent: no-op when not ahead.
    Tolerates absent ledger tables (Codex review P2).

    Returns ``{"reverted_from", "reverted_to", "trimmed"}`` for the caller's
    breadcrumb / ``db recover`` report.
    """
    cur_version = conn.execute("PRAGMA user_version").fetchone()[0]
    if cur_version <= len(registry):
        return {"reverted_from": cur_version, "reverted_to": cur_version, "trimmed": 0}

    aliases = _LEGACY_MARKER_ALIASES_BY_DB.get(db_label, {})
    known = {m.name for m in registry} | set(aliases.keys()) | set(aliases.values())
    placeholders = ",".join("?" for _ in known) if known else "''"
    params = tuple(known)

    trimmed = 0
    for table in ("schema_migrations", "schema_migrations_skipped"):
        try:
            cur = conn.execute(
                f"DELETE FROM {table} WHERE name NOT IN ({placeholders})", params
            )
            trimmed += max(cur.rowcount, 0)  # DELETE rowcount is always >= 0
        except sqlite3.OperationalError:
            pass  # table absent → nothing to trim there

    applied: set[str] = set()
    skipped: set[str] = set()
    for table, dest in (("schema_migrations", applied),
                        ("schema_migrations_skipped", skipped)):
        try:
            for row in conn.execute(f"SELECT name FROM {table}").fetchall():
                # Normalize legacy unprefixed markers to their canonical NNN_
                # name (issue #148). The alias union above keeps such a row from
                # being trimmed; without this normalization the membership test
                # below compares canonical m.name against the legacy alias and
                # falsely concludes the migration is missing, resetting
                # user_version to 0 and forcing a needless full re-walk. Mirrors
                # the alias-aware read in cmd_db_status.
                dest.add(aliases.get(row[0], row[0]))
        except sqlite3.OperationalError:
            pass

    all_known_done = all((m.name in applied or m.name in skipped) for m in registry)
    new_version = len(registry) if all_known_done else 0
    conn.execute(f"PRAGMA user_version = {new_version}")
    if db_label in _FENCED_DB_LABELS:
        # #1068 D3: the trim can restore an earlier ledger digest, so the
        # incarnation id changes in the same commit; a fingerprint certified
        # before the newer migration's untracked writes never becomes current.
        _rotate_store_incarnation_id(conn, db_label)
    conn.commit()
    # Fence rows go only through the exclusive protocol: a stranded row of a
    # finished or dead run is released here, an active run's row is kept.
    _try_clear_inactive_migration_fences(conn, db_label)
    return {"reverted_from": cur_version, "reverted_to": new_version, "trimmed": trimmed}


def _stamp_applied(conn, name, applied_at_utc=None):
    """Persist the schema_migrations marker for ``name``, then commit.

    Central stamp owned by the dispatcher (issue #140). Handlers no longer
    self-stamp — EXCEPT cache 001, whose stamp must stay atomic with its
    destructive wipe; for that one this call is an idempotent no-op.
    ``INSERT OR IGNORE`` so a pre-existing row (cache 001, or a concurrent
    winner) never raises.
    """
    conn.execute(
        "INSERT OR IGNORE INTO schema_migrations (name, applied_at_utc) VALUES (?, ?)",
        (name, applied_at_utc or now_utc_iso()),
    )
    conn.commit()


def _reconcile_durable_applied_migration_errors(
    conn: sqlite3.Connection,
    registry: list[Migration],
    db_label: str,
) -> None:
    """Retry stale-sentinel cleanup for every durably applied migration."""
    # #787 spec 5.1: owner entry, guarded in its own frame.
    _cctally_core.require_capability("STARTUP", entry="_reconcile_durable_applied_migration_errors")
    if not _cctally_core.MIGRATION_ERROR_LOG_PATH.exists():
        return
    try:
        applied = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM schema_migrations"
            ).fetchall()
        }
    except sqlite3.OperationalError:
        return
    for migration in registry:
        if migration.name in applied:
            _clear_migration_error_log_entries(
                f"{db_label}:{migration.name}"
            )


def _run_pending_migrations(
    conn: sqlite3.Connection,
    *,
    registry: list[Migration],
    db_label: str,
    recover_version_ahead: bool = False,
) -> None:
    """Apply pending migrations from ``registry`` against ``conn``.

    Spec: docs/superpowers/specs/2026-05-06-migration-framework-design.md
          §2.3 (full pseudocode), §3.1 (failure semantics).

    Behavior:
      - PRAGMA user_version > len(registry)  → raise DowngradeDetected.
      - PRAGMA user_version == len(registry) → fast-path return.
      - Bootstrap rename runs in its own BEGIN/COMMIT (Codex P1 #2 fix):
        closes the implicit transaction Python's sqlite3 module would
        auto-open on the UPDATE statements, so subsequent handler
        ``conn.execute("BEGIN")`` calls start cleanly.
      - Fresh install (schema_migrations just CREATE'd, zero rows
        post-bootstrap, AND the DB's primary data table is empty or
        absent) → stamp every migration applied without invoking
        handlers, commit the markers, then clear matching stale
        migration-error sentinel entries. The marker commit precedes
        sentinel cleanup so a failed commit preserves failure evidence;
        later slow and fast opens retry cleanup for every durable applied
        marker so an interruption after commit converges.
        The data-emptiness probe (D1) defends against the
        pre-framework upgrade case where cache.db was populated by
        a pre-v1.12.0 build that wrote ``session_entries`` without
        ever creating ``schema_migrations`` — pre-fix that landscape
        was falsely classified as fresh and stamped every migration
        applied without running its handler, indefinitely persisting
        the buggy summed-tokens dedup. Probe tables:
        ``stats.db → weekly_cost_snapshots``,
        ``cache.db → session_entries``.
      - Per migration: handler raises ``Exception`` → log + BREAK
        (Codex P1 #3 — the FIRST failure halts the registry walk so
        later migrations never see partial-prior state). ``BaseException``
        propagates uncaught (Codex P1 #4 — KeyboardInterrupt / SystemExit
        must not be swallowed).
      - Tuple-safe SELECTs (Codex P2 #7) — works against connections
        with or without ``row_factory = Row``; cache.db deliberately
        leaves the default tuple row factory.
      - PRAGMA user_version advances ONLY when every migration is
        applied OR skipped post-loop. A failure in the middle of the
        registry leaves user_version unchanged so the next open re-tries
        from the failed entry.
      - #1068 D3 fence (cache.db / conversations.db, file-backed only): every
        entry first releases fence rows left by finished or dead runs (the
        exclusive, non-blocking cleanup). A non-fresh walk with pending work
        takes the fence lock shared and commits its own fence row before the
        first handler, deletes that row and rotates the incarnation id in the
        commit that advances user_version, and releases the lock on return. A
        failing or deferred run keeps its row. The fresh-install branch writes
        none.
    """
    # #787 spec 5.1: owner entry, guarded in its own frame.
    _cctally_core.require_capability("STARTUP", entry="_run_pending_migrations")
    _try_clear_inactive_migration_fences(conn, db_label)
    cur_version = conn.execute("PRAGMA user_version").fetchone()[0]
    if cur_version > len(registry):
        if recover_version_ahead:
            # cache.db is re-derivable (except Antigravity calls whose source
            # Antigravity has deleted, which a trim keeps) — heal in place
            # instead of bricking (#145).
            info = _recover_version_ahead(conn, registry, db_label)
            eprint(
                f"cctally: {db_label} was ahead (v{info['reverted_from']} > "
                f"known v{len(registry)}); trimmed unknown migration state and "
                f"reconciled to the known head (cache is re-derivable"
                f"{ANTIGRAVITY_REDERIVABLE_EXCEPTION}). Run "
                f"'cctally cache-sync --rebuild' for a full rebuild."
            )
            cur_version = conn.execute("PRAGMA user_version").fetchone()[0]
            # common case: cur_version == len(registry) → fast-path below.
            # adversarial (a known marker was missing): cur_version == 0 →
            # falls through to the normal pending-loop, which reconciles.
            # NOTE: on that adversarial fall-through against a prod cache.db,
            # _recover_version_ahead has ALREADY committed user_version=0, so
            # the prod-migration guard below ("user_version provably unchanged")
            # is reached with user_version already lowered. That is acceptable
            # ONLY because heal opts in for cache.db, which is re-derivable — a
            # reset-to-0 then ProdMigrationRefused just makes the next legit
            # open re-walk. The guard's "unchanged" invariant holds for stats.db
            # (never heals) and for the non-heal path.
        else:
            raise DowngradeDetected(
                db_label, db_version=cur_version, max_known=len(registry),
            )
    if cur_version == len(registry):
        if db_label == "conversations.db":
            _ensure_codex_session_meta_provenance_index(conn)
        # When the registry is currently empty (today's cache.db case),
        # still leave the schema_migrations table behind so a later
        # transition to len(registry) >= 1 can distinguish populated
        # DBs from fresh installs. Without this, the fast-path returns
        # before any DDL, so the future first-cache-migration walk
        # finds no schema_migrations table, treats the populated DB as
        # fresh, and stamps the new migration applied without invoking
        # its handler.
        if len(registry) == 0:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(name TEXT PRIMARY KEY, applied_at_utc TEXT NOT NULL)"
            )
        # Clear stale bootstrap-rename failure entries. If user_version
        # reached len(registry), every migration is applied OR skipped
        # — by definition no pending failure remains. Any persisted
        # bootstrap-rename entry in the error log is from a PRIOR
        # buggy bootstrap (now repaired) and is stale; clear it so the
        # banner stops rendering. Cheap no-op when the log file
        # doesn't exist or doesn't contain a matching entry.
        _clear_migration_error_log_entries(
            f"{db_label}:_bootstrap_rename_legacy_markers"
        )
        _reconcile_durable_applied_migration_errors(
            conn, registry, db_label,
        )
        return  # fast path

    # Prod-migration guard (issue #142): a git-checkout binary must not
    # forward-migrate the real prod data dir — that bumps user_version past
    # what the installed release knows and bricks it with DowngradeDetected.
    # We are past the two early returns, so cur_version < len(registry): there
    # ARE pending migrations that would advance user_version. Refuse BEFORE
    # bootstrap-rename / fresh-install detection / any marker write, so
    # user_version is provably unchanged. Connection-scoped so it only fires
    # on the real prod DB files, never on :memory:/temp/scratch test conns.
    if _would_block_prod_migration(conn):
        raise ProdMigrationRefused(
            db_label, _first_pending_migration_name(conn, registry, cur_version)
        )

    if db_label == "conversations.db":
        _ensure_codex_session_meta_provenance_index(conn)

    # Track whether schema_migrations existed before this open so we can
    # detect the fresh-install path. After bootstrap, even a "first time
    # opened with framework code" DB might have rows from the legacy
    # rename — those count as already-applied, NOT as a fresh install.
    schema_migrations_existed = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_migrations'"
    ).fetchone() is not None

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
            name           TEXT PRIMARY KEY,
            applied_at_utc TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_migrations_skipped (
            name           TEXT PRIMARY KEY,
            skipped_at_utc TEXT NOT NULL,
            reason         TEXT
        )
        """
    )

    # Bootstrap rename in its own commit envelope (Codex P1 #2 fix).
    # Closes the implicit transaction Python's sqlite3 module would
    # auto-open on the UPDATE statements, so subsequent handler
    # conn.execute("BEGIN") starts cleanly.
    try:
        conn.execute("BEGIN")
        _bootstrap_rename_legacy_markers(conn, db_label)
        conn.commit()
        # On success, clear any persisted error from a PRIOR bootstrap-rename
        # failure (e.g., the duplicate-marker UNIQUE collision that was
        # observed in the wild and is now repaired by the DELETE-before-UPDATE
        # in _bootstrap_rename_legacy_markers). Without this clear, the
        # banner from the prior failed run would persist forever after the
        # repair, even though the dispatcher now completes cleanly.
        _clear_migration_error_log_entries(
            f"{db_label}:_bootstrap_rename_legacy_markers"
        )
    except Exception as exc:
        try:
            conn.rollback()
        except Exception:
            pass
        _log_migration_error(
            name=f"{db_label}:_bootstrap_rename_legacy_markers",
            exc=exc,
            tb=traceback.format_exc(),
        )
        eprint(
            f"[migration {db_label}:_bootstrap_rename_legacy_markers] "
            f"failed: {exc}"
        )
        return  # do not walk the registry this open

    # Tuple-safe SELECTs — cache.db connection does not set row_factory.
    applied = {
        row[0] for row in conn.execute("SELECT name FROM schema_migrations").fetchall()
    }
    skipped = {
        row[0] for row in conn.execute("SELECT name FROM schema_migrations_skipped").fetchall()
    }
    _reconcile_durable_applied_migration_errors(
        conn, registry, db_label,
    )

    # D1 — fresh install requires BOTH "schema_migrations table did not
    # exist" AND "the DB's primary data table is empty (or absent)".
    # Pre-fix this check was schema_migrations-only: a pre-v1.12.0
    # cache.db (populated session_entries but no schema_migrations
    # table — the framework didn't exist for cache.db before this
    # release) was falsely classified as a fresh install. The
    # fresh-install branch then stamped EVERY pending migration's
    # marker WITHOUT invoking its handler, so the cache 001
    # dedup-highest-wins migration silently skipped on every upgrading
    # user. The handler is the entire fix — skipping it leaves the
    # buggy summed-tokens data in place indefinitely.
    #
    # Probe tables per DB — ANY non-empty probe table means "not fresh":
    #   * stats.db → every table the recompute migrations (008/009/010)
    #     touch: ``weekly_cost_snapshots`` (008), ``five_hour_blocks``
    #     (009), ``percent_milestones`` (010). Probing ONLY
    #     ``weekly_cost_snapshots`` was a gap: a legacy stats.db with live
    #     5h history but no weekly snapshots (e.g. a user who only ever ran
    #     5h-window commands) was falsely classified as a fresh install,
    #     so 009 got stamped-without-running and its historical 5h totals
    #     stayed inflated forever — the exact bug this patch set exists to
    #     fix. Probe all three so non-emptiness in ANY recompute target
    #     forces the handlers to run.
    #   * cache.db → ``session_entries`` (the table 001 wipes; non-empty
    #     means real session history under the buggy old dedup rule).
    # Probe table absent → treat as empty (a brand-new DB hasn't run
    # the schema CREATEs yet, so the data table doesn't exist; that's a
    # genuine fresh install).
    fresh_install = (not schema_migrations_existed) and len(applied) == 0
    if fresh_install:
        probe_tables = {
            "stats.db": (
                "weekly_cost_snapshots",
                "five_hour_blocks",
                "percent_milestones",
                # budget milestone tables tracked by 011 (#137); empty on fresh
                # installs, so this only guards a hand-dropped schema_migrations DB.
                "budget_milestones",
                "projected_milestones",
                "codex_budget_milestones",
            ),
            # conversation_messages joins session_entries as a fresh-install
            # signal (#188): a transcript-populated cache whose cost rows are
            # absent must still be treated as non-fresh so a flag-only
            # conversation migration's consumer actually runs (e.g. 011's
            # command-args promotion) instead of being stamped without it.
            # codex_session_entries joins them (#312): an accounting-bearing
            # cache written before conversation-key enrichment but missing
            # schema_migrations must not be stamped fresh, or 026 would never
            # clear it for the required byte-zero Codex replay.
            # codex_conversation_events joins them (#294 S6): a Codex-bearing
            # cache written by S1's fused ingest but missing schema_migrations
            # would otherwise be classified fresh and stamp 025 WITHOUT replaying
            # normalization, leaving the read kernels authoritative over an empty
            # normalized corpus. Probing it forces 025's handler to run and derive
            # the normalized rows from the retained events.
            "cache.db": (
                "session_entries", "conversation_messages", "codex_session_entries",
                "codex_conversation_events",
            ),
            # conversations.db (spec §7.2): a transcript-bearing store written
            # before the framework existed carries the marker but no
            # schema_migrations. Probing its data tables classifies it NON-fresh
            # so migration 001's handler runs (adopts the marker) instead of
            # being stamped without it — the difference between adopt and skip.
            "conversations.db": (
                "conversation_messages", "conversation_source_files",
                "codex_conversation_source_files",
            ),
        }.get(db_label, ())
        for probe_table in probe_tables:
            # _probe_table_nonempty centralizes the "is there data here?"
            # probe (cctally-dev#93): a present-and-non-empty table means
            # data exists from a pre-framework write path, so the DB is
            # NOT a fresh install — run every handler normally so the
            # upgrading user gets the fix. A missing table contributes no
            # signal (genuine pre-CREATE fresh install); keep checking the
            # rest. Transient BUSY/LOCKED and any other OperationalError
            # propagate (corrupt DB / IO error).
            if _probe_table_nonempty(conn, probe_table):
                fresh_install = False
                break
        if (fresh_install and db_label == "cache.db"
                and _probe_codex_quota_rows(conn)):
            # #973 spec 5.10: a cache holding Codex quota rows and nothing
            # else (a quota-only store missing schema_migrations) is not
            # fresh, or 062 would be stamped without arming the upgrade
            # obligation and its rows would never be indexed.
            fresh_install = False

    # #973 C9: a cache.db created over a journal that holds Codex quota is a
    # re-creation (the file was deleted, or the corruption heal replaced it),
    # and it owes that history's recovery. The journal is probed before the
    # stamping transaction opens; the obligation commits with the stamps.
    recreation_owes_quota = (
        fresh_install and db_label == "cache.db"
        and any(m.name == CODEX_QUOTA_OCCURRENCES_MIGRATION for m in registry)
        and _journal_holds_codex_quota())

    now_iso = now_utc_iso()
    stamp_only_applied: list[str] = []
    fence = _MigrationFenceRun(conn, db_label)
    if not fresh_install and any(
        m.name not in applied and m.name not in skipped for m in registry
    ):
        # #1068 D3: the run's own fence row is durable before its first
        # handler, so every untracked handler write commits while it is
        # present. Taken outside any SQLite transaction (the bootstrap commit
        # above left the connection in autocommit).
        fence.begin()
    try:
        for m in registry:
            if m.name in applied or m.name in skipped:
                continue
            qualified_name = f"{db_label}:{m.name}"
            if fresh_install:
                conn.execute(
                    "INSERT OR IGNORE INTO schema_migrations (name, applied_at_utc) VALUES (?, ?)",
                    (m.name, now_iso),
                )
                applied.add(m.name)
                stamp_only_applied.append(qualified_name)
                continue
            try:
                m.handler(conn)
                _stamp_applied(conn, m.name, now_iso)      # central stamp (#140)
                _clear_migration_error_log_entries(qualified_name)
                applied.add(m.name)
            except MigrationGateNotMet as gate_exc:
                # Transient cross-DB gating: do NOT log to migration-errors.log,
                # do NOT mark as skipped, do NOT render the error banner. The
                # migration stays pending; the next open re-tries it. Spec
                # docs/superpowers/specs/2026-05-22-ccusage-dedup-parity.md §D4.
                #
                # P2 — defensive log-entry clear, symmetric with the success
                # branch above. A prior run may have logged a hard failure
                # for this migration; if the underlying state has since
                # shifted such that the migration now gate-defers (e.g. a
                # prereq vanished mid-cycle, or the handler was rewritten to
                # gate where it previously raised), the stale error log
                # entry would persist forever and the banner would mislead.
                # Clearing here keeps the contract crisp: any non-failure
                # outcome (apply OR gate-defer) clears any prior failure log
                # for this migration's qualified name.
                _clear_migration_error_log_entries(qualified_name)
                if _lib_log.debug_enabled():
                    _lib_log.get_logger("db").debug(
                        f"[migration {qualified_name}] deferred: {gate_exc}"
                    )
                # D2 — ``continue``, NOT ``break``. A gate-defer leaves the DB
                # in a fully-consistent prior state (the handler raised before
                # touching anything, or rolled back its own BEGIN); later
                # registry entries can legitimately attempt to run. The
                # all-applied predicate below uses ``applied | skipped``, so
                # this gated migration's absence from both sets keeps
                # ``user_version`` from advancing — a future open re-tries
                # the gated migration even if every later one succeeded.
                #
                # Contrast the Exception branch below, which DOES break: a
                # generic handler exception may have left a partial transaction
                # state, so later migrations should not see it.
                continue
            except Exception as exc:
                _log_migration_error(
                    name=qualified_name,
                    exc=exc,
                    tb=traceback.format_exc(),
                )
                eprint(f"[migration {qualified_name}] failed: {exc}")
                break  # stop on first failure (Codex P1 #3)

        if fresh_install:
            if recreation_owes_quota:
                _arm_recreated_cache_obligation(conn)
            conn.commit()  # commit fresh-install stamps so they're durable
            for qualified_name in stamp_only_applied:
                _clear_migration_error_log_entries(qualified_name)

        # Advance user_version only when every migration is applied OR skipped.
        if all((m.name in applied or m.name in skipped) for m in registry):
            # The owner removes its fence row and rotates the incarnation id
            # in the same commit that advances user_version (D3).
            fence.retire_in_current_transaction()
            conn.execute(f"PRAGMA user_version = {len(registry)}")
            conn.commit()
    finally:
        fence.release()


def _accounts_cutover_value_or_defer(what: str):
    """`find_accounts_cutover_op` for an account backfill migration.

    #825/#832 fix round K11 (K9K10-R9): a journal the lookup cannot list,
    size or read — including the account-bound boundary lookup it applies,
    `AccountBoundCutoverUnavailable` — proves neither the op nor its
    absence. That is transient, so the migration defers
    (`MigrationGateNotMet`: no error log, no banner, retried on the next
    open) instead of failing hard and stopping the registry."""
    import _cctally_journal
    try:
        return _cctally_journal.find_accounts_cutover_op()
    except OSError as exc:
        raise MigrationGateNotMet(
            f"the journal could not be read to find the accounts cutover op "
            f"({exc}); deferring the {what}") from exc


# === Region 3: 001 handler (was bin/cctally:11232-11344) ===

@stats_migration("001_five_hour_block_models_backfill_v1")
def _backfill_five_hour_block_models(conn: sqlite3.Connection) -> None:
    """Upgrade-user backfill of five_hour_block_models.

    Fires when schema_migrations has no row for
    '001_five_hour_block_models_backfill_v1' AND five_hour_blocks is
    non-empty.

    Iterates parent rows, re-walks session_entries per block via
    _compute_block_totals(..., skip_sync=False), and INSERT OR IGNORE's
    child rows. skip_sync=False is intentional: cache.db can be empty
    or stale at open_db() time (deleted, imported, restored from
    backup), and querying it as-is would close the gate forever with
    zero children even though JSONL exists on disk. sync_cache only
    touches cache.db; no open_db() recursion.

    Defensively cleans up orphan child rows (block_id referencing a
    parent that no longer exists) before re-backfilling, so manual
    `DELETE FROM five_hour_blocks` followed by re-backfill doesn't
    leave duplicates.

    The gate closes regardless of how many child rows were written —
    empty `session_entries` for a block (real users with API/web-only
    blocks) yields zero child rows but MUST still be marked applied
    (regression scenario Q2). The dispatcher central-stamps the
    schema_migrations marker on this handler's clean return (#140).
    """
    # Empty-table fast path: with no parent five_hour_blocks rows, this
    # backfill has nothing to do. Return cleanly so the dispatcher
    # central-stamps us as applied (#140) — replaces the prior
    # `has_blocks` outer gate from the pre-framework era.
    if not conn.execute("SELECT 1 FROM five_hour_blocks LIMIT 1").fetchone():
        return
    conn.execute("BEGIN")
    try:
        # Defensive: clean up any orphans from a prior parent rebuild.
        conn.execute(
            "DELETE FROM five_hour_block_models "
            "WHERE block_id NOT IN (SELECT id FROM five_hour_blocks)"
        )

        rows = conn.execute(
            "SELECT id, five_hour_window_key, block_start_at, "
            "       five_hour_resets_at, last_observed_at_utc, account_key "
            "  FROM five_hour_blocks"
        ).fetchall()
        # #751a: the row set is the competing-window context. Without it
        # each block re-sums its own raw interval and prices an adjacent
        # window's overlap entries a second time.
        ownership = _ownership_windows_by_account(rows)
        for row in rows:
            block_start_dt = parse_iso_datetime(
                row["block_start_at"],
                "five_hour_blocks.block_start_at",
            )
            last_obs_dt = parse_iso_datetime(
                row["last_observed_at_utc"],
                "five_hour_blocks.last_observed_at_utc",
            )
            # skip_sync=False: ingest JSONL deltas before walking
            # entries. If the user's cache.db is empty/stale at the
            # moment open_db() fires this gate (e.g., cache.db deleted,
            # stats.db imported from another machine), querying the
            # cache as-is would return zero entries and we'd close the
            # gate forever with empty children. sync_cache(conn)
            # operates on cache.db only — it does NOT call open_db(),
            # so there is no recursion risk.
            totals = _compute_block_totals(
                block_start_dt, last_obs_dt, skip_sync=False,
                population="historical",
                owner_key=int(row["five_hour_window_key"]),
                windows=ownership.get(row["account_key"], []),
            )
            if totals.get("by_model"):
                conn.executemany(
                    """
                    INSERT OR IGNORE INTO five_hour_block_models (
                      block_id, five_hour_window_key, model,
                      input_tokens, output_tokens,
                      cache_create_tokens, cache_read_tokens,
                      cost_usd, entry_count
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            int(row["id"]),
                            int(row["five_hour_window_key"]),
                            model,
                            b["input_tokens"],
                            b["output_tokens"],
                            b["cache_create_tokens"],
                            b["cache_read_tokens"],
                            b["cost_usd"],
                            b["entry_count"],
                        )
                        for model, b in totals["by_model"].items()
                    ],
                )

        conn.commit()
    except Exception:
        conn.rollback()
        raise


# === Region 4: 002 handler (was bin/cctally:11347-11437) ===

@stats_migration("002_five_hour_block_projects_backfill_v1")
def _backfill_five_hour_block_projects(conn: sqlite3.Connection) -> None:
    """Upgrade-user backfill of five_hour_block_projects.

    Mirror of _backfill_five_hour_block_models but writes by_project
    buckets. Cleans up orphan child rows defensively before the main
    loop. The dispatcher central-stamps the projects-side
    schema_migrations marker on clean return (#140), so the gate closes
    for empty-row backfills too.
    """
    # Empty-table fast path: with no parent five_hour_blocks rows, this
    # backfill has nothing to do. Return cleanly so the dispatcher
    # central-stamps us as applied (#140) — replaces the prior
    # `has_blocks` outer gate from the pre-framework era.
    if not conn.execute("SELECT 1 FROM five_hour_blocks LIMIT 1").fetchone():
        return
    conn.execute("BEGIN")
    try:
        conn.execute(
            "DELETE FROM five_hour_block_projects "
            "WHERE block_id NOT IN (SELECT id FROM five_hour_blocks)"
        )

        rows = conn.execute(
            "SELECT id, five_hour_window_key, block_start_at, "
            "       five_hour_resets_at, last_observed_at_utc, account_key "
            "  FROM five_hour_blocks"
        ).fetchall()
        # #751a: the row set is the competing-window context. Without it
        # each block re-sums its own raw interval and prices an adjacent
        # window's overlap entries a second time.
        ownership = _ownership_windows_by_account(rows)
        for row in rows:
            block_start_dt = parse_iso_datetime(
                row["block_start_at"],
                "five_hour_blocks.block_start_at",
            )
            last_obs_dt = parse_iso_datetime(
                row["last_observed_at_utc"],
                "five_hour_blocks.last_observed_at_utc",
            )
            # See _backfill_five_hour_block_models for the same
            # skip_sync=False rationale: ingest JSONL deltas first so
            # an empty/stale cache.db doesn't permanently close the
            # gate with zero rows. sync_cache only touches cache.db,
            # so there is no open_db() recursion risk.
            totals = _compute_block_totals(
                block_start_dt, last_obs_dt, skip_sync=False,
                population="historical",
                owner_key=int(row["five_hour_window_key"]),
                windows=ownership.get(row["account_key"], []),
            )
            if totals.get("by_project"):
                conn.executemany(
                    """
                    INSERT OR IGNORE INTO five_hour_block_projects (
                      block_id, five_hour_window_key, project_path,
                      input_tokens, output_tokens,
                      cache_create_tokens, cache_read_tokens,
                      cost_usd, entry_count
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            int(row["id"]),
                            int(row["five_hour_window_key"]),
                            project_path,
                            b["input_tokens"],
                            b["output_tokens"],
                            b["cache_create_tokens"],
                            b["cache_read_tokens"],
                            b["cost_usd"],
                            b["entry_count"],
                        )
                        for project_path, b in totals["by_project"].items()
                    ],
                )

        conn.commit()
    except Exception:
        conn.rollback()
        raise



# === Region 5: Error sentinel (was bin/cctally:11439-11717) ===

def _log_migration_error(*, name: str, exc: BaseException, tb: str) -> None:
    """Append a migration failure record to MIGRATION_ERROR_LOG_PATH.

    Failure-tolerant: any IO error here is logged via eprint and swallowed
    so a logging-side failure doesn't shadow the original migration error.
    """
    # POSIX append() is atomic per write() syscall up to PIPE_BUF (~4 KiB).
    # A multi-line traceback exceeding that can interleave with a concurrent
    # appender, producing a corrupt block. _render_migration_error_banner's
    # parser handles malformed entries via the generic-copy fallback (no
    # crash). Acceptable per "best effort" design — concurrent migration
    # failures are vanishingly rare since open_db() serializes via WAL.
    try:
        _cctally_core.LOG_DIR.mkdir(parents=True, exist_ok=True)
        ts = now_utc_iso()
        one_line_err = str(exc).replace("\n", " ").strip() or exc.__class__.__name__
        indented_tb = "\n".join("  " + line for line in tb.rstrip().splitlines())
        block = f"[{ts}] {name}\n  {one_line_err}\n{indented_tb}\n\n"
        with open(_cctally_core.MIGRATION_ERROR_LOG_PATH, "a") as fh:
            fh.write(block)
    except Exception as log_exc:
        eprint(f"[migration-error-log] failed to write: {log_exc}")


def _clear_migration_error_log_entries(name: str) -> None:
    """Remove all entries tagged with ``name`` from the migration error log.

    If the resulting file is empty (or doesn't exist to begin with), unlink
    it. Failure-tolerant: any IO error is swallowed; the log file is
    best-effort.
    """
    # Race: read → filter → write is non-atomic. Concurrent writers (rare —
    # usually only happens if a manual cctally cmd races a status-line tick)
    # can lose one log entry or briefly resurrect a stale banner. Acceptable
    # per "best effort" design (see Q1=A in design discussion); the next
    # successful migration auto-clears, and worst case the user sees one
    # extra banner cycle. Not worth fcntl.flock complexity for failure-rare
    # code path.
    try:
        if not _cctally_core.MIGRATION_ERROR_LOG_PATH.exists():
            return
        content = _cctally_core.MIGRATION_ERROR_LOG_PATH.read_text()
        # Entries are separated by "\n\n". Each entry's first line is
        # "[ts] <name>".
        blocks = [b for b in content.split("\n\n") if b.strip()]
        kept = []
        for block in blocks:
            first_line = block.splitlines()[0] if block.splitlines() else ""
            # Match: line ends with " <name>" (after the timestamp prefix).
            if first_line.endswith(f" {name}"):
                continue
            kept.append(block)
        if not kept:
            _cctally_core.MIGRATION_ERROR_LOG_PATH.unlink()
            return
        _cctally_core.MIGRATION_ERROR_LOG_PATH.write_text("\n\n".join(kept) + "\n\n")
    except Exception as exc:
        eprint(
            f"[migration-error-log] failed to clear entries for {name}: {exc}"
        )


def _render_migration_error_banner() -> str | None:
    """Return a one-line banner string from the migration error log, or
    ``None`` if there is nothing to surface.

    Parses the most recent entry's first line for the migration name and
    timestamp. Falls back to a generic message on parse failure.
    """
    if not _cctally_core.MIGRATION_ERROR_LOG_PATH.exists():
        return None
    try:
        content = _cctally_core.MIGRATION_ERROR_LOG_PATH.read_text()
    except Exception:
        return None
    if not content.strip():
        return None
    blocks = [b for b in content.split("\n\n") if b.strip()]
    if not blocks:
        return None
    most_recent = blocks[-1].splitlines()[0]
    # most_recent format: "[2026-05-01T12:34:56Z] merge_5h_block_duplicates_v1"
    if most_recent.startswith("[") and "] " in most_recent:
        try:
            ts_part, _, name_part = most_recent[1:].partition("] ")
            ts = ts_part.strip()
            name = name_part.strip()
            if ts and name:
                return (
                    f"⚠ cctally: migration `{name}` failed at {ts}. "
                    f"See {_cctally_core.MIGRATION_ERROR_LOG_PATH}"
                )
        except Exception:
            pass
    return (
        f"⚠ cctally: migration error logged. "
        f"See {_cctally_core.MIGRATION_ERROR_LOG_PATH}"
    )


# Suppression list — silent / background / internal commands. The banner
# would either pollute machine-readable output (record-usage / hook-tick /
# refresh-usage when consumed by status-line shells, sync-week / cache-sync
# when scripted) or have nowhere to land (tui's full-screen rich render).
# `setup` is special-cased (banner shown only with --status); `dashboard`
# is also special-cased so cmd_dashboard can print at server startup
# instead of swallowing into early stdout.
_BANNER_SUPPRESSED_COMMANDS = frozenset({
    "record-usage",    # invoked every status-line tick + hook fire; banner would spam
    "hook-tick",       # background; CC hook fire, log-only output
    "sync-week",       # background; called from refresh-usage path
    "cache-sync",      # background; bulk operation, no banner needed
    "refresh-usage",   # background; OAuth fetch + record-usage chain
    "tui",             # rich Live mode takes over the screen; banner would be clobbered
    "db",              # `db status` shows failure state in its own output;
                       # `db skip` / `db unskip` are mid-fix — banner would be redundant.
    "doctor",          # consolidates migration + update banner state into its
                       # own report; double-printing the banner would duplicate
                       # findings doctor already surfaces structurally.
    "pricing-check",   # read-only diagnostic emitting structured (often JSON)
                       # output; banner noise pollutes the report + scripted
                       # `--json` pipelines. Same posture as doctor.
    "repair-symlinks", # invoked by npm postinstall; no banner during install
    "blocks",          # stdout-formatted table replacing `ccusage blocks`;
                       # stderr noise pollutes the visually-aligned report and
                       # confuses scripted pipelines piping via `2>&1`.
                       # Banner still lands on the next interactive non-report
                       # command (`report`, `weekly`, `percent-breakdown`, etc.).
    # Note: `setup` carve-out handled separately (only suppressed w/o --status).
    # Note: `dashboard` carve-out handled separately (banner printed in cmd_dashboard).
})


# === Region 6: _print_migration_error_banner_if_needed (was bin/cctally:11719-11760) ===

def _migration_banner_reserves_stdout(args: argparse.Namespace) -> bool:
    """True when this command's stdout is an artifact or a scripted value.

    The migration-error banner then goes to stderr (as it does for JSON) so
    it never lands inside a documented exact or one-line stdout (#1178):

      - any share ``--format`` run: the rendered md/html/svg artifact
        (``docs/commands/share.md``; md defaults to stdout, ``--output -``
        too);
      - ``transcript export``: "Emission is byte-exact", and with ``-o``
        "nothing else is printed on stdout" (``docs/commands/transcript.md``);
      - keyed ``config get``: "Pass a key to print just that one"
        (``docs/commands/config.md``);
      - ``range-cost --total-only``: "a single bare number suitable for
        ``$(...)`` capture" (``docs/commands/range-cost.md``);
      - ``alerts test``: "The first stdout line reports the resolved
        notifier" (``docs/commands/alerts.md``).

    Human report output, unkeyed ``config get``, ``statusline`` (its stdout
    is the only place a Claude Code status-bar user sees a pending migration
    failure) and every other command keep the banner on stdout.
    """
    cmd = getattr(args, "command", None)
    if getattr(args, "format", None) is not None:
        return True
    if cmd == "transcript" and getattr(args, "transcript_action", None) == "export":
        return True
    if cmd == "config" and getattr(args, "action", None) == "get" and getattr(args, "key", None):
        return True
    if getattr(args, "total_only", False):
        return True
    if cmd == "alerts" and getattr(args, "alerts_command", None) == "test":
        return True
    return False


def _print_migration_error_banner_if_needed(args) -> None:
    """Print a one-line warning banner if the migration error log has
    entries.

    Suppression rules:
      - Sentinel file doesn't exist or is empty -> no banner.
      - Command in ``_BANNER_SUPPRESSED_COMMANDS`` -> no banner.
      - ``setup`` without --status -> no banner. ``setup --status`` -> banner.
      - ``dashboard`` -> handled inside cmd_dashboard, skipped here.
      - Machine-stdout modes (--status-line and similar single-line shell-
        substituted integrations) -> no banner anywhere; both stdout AND
        stderr are unsafe surfaces (status-line integration is
        `$(cmd 2>/dev/null)`). User sees banner on next interactive cmd.
      - --json mode (any command exposing it, including diff's
        dest="emit_json") -> banner goes to STDERR instead of stdout to
        keep stdout JSON parsable.
      - Artifact or scripted-value stdout (``_migration_banner_reserves_stdout``:
        share ``--format``, ``transcript export``, keyed ``config get``,
        ``range-cost --total-only``, ``alerts test``) ->
        banner goes to STDERR (#1178).
    """
    c = _cctally()
    cmd = getattr(args, "command", None)
    if cmd is None or cmd in _BANNER_SUPPRESSED_COMMANDS:
        return
    # args.status is meaningful only for cmd == "setup" (--status flag);
    # any future subcommand adding --status with default dest="status"
    # would inherit show-banner behavior unintentionally. Audit at that time.
    if cmd == "setup" and not getattr(args, "status", False):
        return
    if cmd == "dashboard":
        return  # cmd_dashboard handles its own banner at server startup

    # Machine-stdout suppression: status-line and similar single-line scripted
    # integrations swallow both stdout and stderr — banner has no safe surface,
    # so skip entirely. User will see the banner on their next interactive cmd.
    # _args_emit_machine_stdout / _args_emit_json stay in bin/cctally
    # (shared with the update-banner gate); reach via the call-time accessor.
    if c._args_emit_machine_stdout(args):
        return

    banner_msg = _render_migration_error_banner()
    if banner_msg is None:
        return

    # JSON mode: banner goes to STDERR to keep stdout JSON parseable. The
    # same holds for an artifact or scripted-value stdout (#1178).
    to_stderr = c._args_emit_json(args) or _migration_banner_reserves_stdout(args)
    print(banner_msg, file=sys.stderr if to_stderr else sys.stdout)



# === Region 7: 003 handler (was bin/cctally:11762-12084) ===

@stats_migration("003_merge_5h_block_duplicates_v1")
def _migration_merge_5h_block_duplicates_v1(conn: sqlite3.Connection) -> None:
    """One-shot migration: merge ``five_hour_blocks`` rows that represent
    the same physical 5h window but have different ``five_hour_window_key``
    values (boundary-jitter forks; F4-incident class).

    Algorithm
    ─────────
    1. Load every parent row ordered by ``five_hour_resets_at``.
    2. Greedy-group: a new row joins the current group iff
       ``epoch - group_anchor_epoch <= 1800`` (3 × the 600 s floor); else
       flush and start a new group at this row's epoch.
    3. For each group of size ≥ 2:
       a. Canonical = the row with the earliest ``first_observed_at_utc``
          (write-once anchor — same precedence the 5h-block live-write
          path treats as immutable).
       b. ``weekly_usage_snapshots.five_hour_window_key`` IN (dropped) →
          rewritten to canonical so the latest-snapshot lookup returns
          one canonical key.
       c. ``five_hour_milestones`` are write-once per
          (canonical_block, percent_threshold). For each threshold seen
          across the group, KEEP the row with the earliest
          ``captured_at_utc`` and re-FK it onto the canonical block;
          DELETE the rest. (Earliest-captured guards the spec invariant
          [Write-once milestones]: never overwrite a historical milestone
          with a later — and therefore higher-cost — observation.)
       d. ``five_hour_block_models`` / ``five_hour_block_projects`` for
          dropped windows → DELETE outright. They're recompute-every-tick
          rollup-children (CLAUDE.md spec); the next ``record-usage`` will
          repopulate the canonical block's rows from
          ``session_entries`` via ``_compute_block_totals``.
       e. MERGE group-wide aggregates into canonical: ``last_observed_at_utc``,
          ``final_five_hour_percent``, ``seven_day_pct_at_block_end``,
          ``crossed_seven_day_reset``, ``is_closed``, and the five
          ``total_*`` columns. Rationale: each duplicate row received
          ticks only while ITS specific (jittered) ``five_hour_window_key``
          was current, so the rows hold complementary slices of the same
          physical 5h window. Without this merge, canonical (= earliest
          ``first_observed_at_utc``) would freeze at the earliest slice,
          and CLOSED blocks (no future tick) would permanently
          under-report. Read-only access to the rows already in memory —
          no ``cache.db`` open, honoring the migration's external-state
          constraint.
       f. DELETE the dropped parent ``five_hour_blocks`` rows.

    Single ``BEGIN`` / ``COMMIT`` envelope. On any exception the whole
    migration ROLLBACKs and re-raises; the missing ``schema_migrations``
    row makes the next ``open_db`` call retry idempotently.

    FK on ``five_hour_milestones.block_id`` is documentation-only (no
    SQLite cascade — see CLAUDE.md), so all FK rewrites are explicit
    ``UPDATE``s here.
    """
    conn.execute("BEGIN")
    try:
        blocks = conn.execute(
            """
            SELECT id, five_hour_window_key, five_hour_resets_at,
                   first_observed_at_utc, last_observed_at_utc,
                   final_five_hour_percent,
                   seven_day_pct_at_block_end,
                   crossed_seven_day_reset, is_closed,
                   total_input_tokens, total_output_tokens,
                   total_cache_create_tokens, total_cache_read_tokens,
                   total_cost_usd
              FROM five_hour_blocks
             ORDER BY five_hour_resets_at ASC
            """
        ).fetchall()

        # Convert resets_at to epoch for distance math. A row whose
        # five_hour_resets_at fails to parse is left alone in its own
        # singleton group (defensive — should not happen on data
        # written by record-usage, but better to skip than raise).
        rows: list[tuple[int, dict]] = []
        for b in blocks:
            try:
                ep = int(parse_iso_datetime(
                    b["five_hour_resets_at"],
                    "five_hour_blocks.five_hour_resets_at",
                ).timestamp())
            except (ValueError, TypeError):
                continue
            rows.append((ep, dict(b)))

        # Defensive: SQL ORDER BY is lex-ordered. For the columns we
        # read today (consistently +00:00 form), lex == chronological.
        # Re-sort by parsed epoch in Python so a future code path
        # accidentally writing `Z` form into five_hour_resets_at can't
        # mis-group across format boundaries.
        rows.sort(key=lambda r: r[0])

        # Greedy-group by proximity to the group's anchor epoch.
        groups: list[list[tuple[int, dict]]] = []
        cur_group: list[tuple[int, dict]] = []
        cur_anchor: int | None = None
        for ep, row in rows:
            if (
                cur_anchor is None
                or (ep - cur_anchor) <= _cctally()._FIVE_HOUR_JITTER_FLOOR_SECONDS * 3
            ):
                cur_group.append((ep, row))
                if cur_anchor is None:
                    cur_anchor = ep
            else:
                groups.append(cur_group)
                cur_group = [(ep, row)]
                cur_anchor = ep
        if cur_group:
            groups.append(cur_group)

        for group in groups:
            if len(group) < 2:
                continue

            # Canonical wins by earliest first_observed_at_utc — same
            # write-once precedence as the live upsert path.
            # NULL first_observed_at_utc shouldn't happen post-schema-
            # NOT-NULL, but defensive against legacy rows; NULL rows
            # lose canonical-pick tiebreak (sort LAST via True>False).
            # Empty-string fallback in the second tuple element keeps
            # SQLite NULLs comparable; a NULL row only becomes
            # canonical if EVERY row in the group is NULL.
            group_sorted = sorted(
                group,
                key=lambda g: (
                    g[1]["first_observed_at_utc"] is None,
                    g[1]["first_observed_at_utc"] or "",
                ),
            )
            canonical = group_sorted[0][1]
            dropped = [g[1] for g in group_sorted[1:]]
            dropped_keys = [d["five_hour_window_key"] for d in dropped]
            dropped_ids = [d["id"] for d in dropped]

            # (b) Re-key snapshots so latest-snapshot lookup returns
            # the canonical key.
            placeholders_keys = ",".join("?" * len(dropped_keys))
            conn.execute(
                f"UPDATE weekly_usage_snapshots "
                f"   SET five_hour_window_key = ? "
                f" WHERE five_hour_window_key IN ({placeholders_keys})",
                [canonical["five_hour_window_key"], *dropped_keys],
            )

            # (c) Milestones: per-threshold dedup, keep earliest
            # captured_at_utc, re-FK keepers to canonical.
            #
            # Defensive widening (Codex r2 finding 1, spec §3.4): if
            # migration 006 has already landed and added ``reset_event_id``,
            # key the dedup on ``(percent_threshold, reset_event_id)`` so
            # we don't silently collapse legitimately distinct pre/post-
            # credit rows at the same physical threshold. On the legacy
            # upgrade path (column doesn't exist yet because 003 runs
            # before 006 in migration order), ``has_seg`` is False and the
            # dedup key collapses to ``(threshold, 0)`` — byte-identical
            # to the original threshold-only shape. PRAGMA probe rather
            # than version-detect so the path also covers operator
            # re-runs (e.g. ``cctally db unskip 003_*``) post-006.
            ms_cols = {
                str(r[1])
                for r in conn.execute(
                    "PRAGMA table_info(five_hour_milestones)"
                ).fetchall()
            }
            has_seg = "reset_event_id" in ms_cols
            ms_id_placeholders = ",".join(
                "?" * (len(dropped_ids) + 1)
            )
            if has_seg:
                all_milestones = conn.execute(
                    f"SELECT id, percent_threshold, captured_at_utc, "
                    f"       reset_event_id "
                    f"  FROM five_hour_milestones "
                    f" WHERE block_id IN ({ms_id_placeholders})",
                    [canonical["id"], *dropped_ids],
                ).fetchall()
            else:
                all_milestones = conn.execute(
                    f"SELECT id, percent_threshold, captured_at_utc "
                    f"  FROM five_hour_milestones "
                    f" WHERE block_id IN ({ms_id_placeholders})",
                    [canonical["id"], *dropped_ids],
                ).fetchall()
            by_key: dict[tuple[int, int], dict] = {}
            for m in all_milestones:
                seg = int(m["reset_event_id"]) if has_seg else 0
                key = (int(m["percent_threshold"]), seg)
                md = dict(m)
                if (
                    key not in by_key
                    or md["captured_at_utc"]
                    < by_key[key]["captured_at_utc"]
                ):
                    by_key[key] = md
            keep_ids = {m["id"] for m in by_key.values()}
            # DELETE non-keepers BEFORE rekeying keepers. Otherwise, when
            # both canonical and a dropped block hold a milestone for the
            # same physical key and the dropped row's milestone is the
            # earlier keeper, UPDATEing it to the canonical key collides
            # with canonical's still-present non-keeper on UNIQUE
            # (either the 2-col legacy shape or the 3-col post-006 shape),
            # rolling back the migration. After this DELETE the only
            # milestones referencing dropped_keys are the keepers
            # themselves (one per dedup key), so the UPDATE loop below is
            # collision-free.
            non_keep_ids = [
                m["id"] for m in all_milestones if m["id"] not in keep_ids
            ]
            if non_keep_ids:
                nk_placeholders = ",".join("?" * len(non_keep_ids))
                conn.execute(
                    f"DELETE FROM five_hour_milestones "
                    f" WHERE id IN ({nk_placeholders})",
                    non_keep_ids,
                )
            for m in by_key.values():
                conn.execute(
                    "UPDATE five_hour_milestones "
                    "   SET block_id = ?, "
                    "       five_hour_window_key = ? "
                    " WHERE id = ?",
                    (
                        canonical["id"],
                        canonical["five_hour_window_key"],
                        m["id"],
                    ),
                )

            # (d) Children rollup tables — delete dropped rows'
            # children. Recompute on next record-usage tick repopulates
            # canonical's rows.
            for tbl in (
                "five_hour_block_models",
                "five_hour_block_projects",
            ):
                conn.execute(
                    f"DELETE FROM {tbl} "
                    f" WHERE five_hour_window_key IN ({placeholders_keys})",
                    dropped_keys,
                )

            # (e) Merge group-wide aggregates into canonical BEFORE
            # deleting the dropped rows. Each duplicate row received
            # record-usage ticks for the slice of the 5h window during
            # which its specific (jittered) five_hour_window_key was
            # current — so their last_observed_at_utc / final_pct /
            # totals are complementary, not redundant. For closed /
            # historical blocks no future tick will fire, so without
            # this merge the canonical row would be permanently
            # frozen at the earliest-observation slice. Reads no
            # external state (still no cache.db open) — all values
            # come from rows we already SELECT'd above.
            #
            # Rules:
            #   - last_observed_at_utc → group MAX (lexicographic on
            #     canonical UTC-Z form == chronological).
            #   - final_five_hour_percent / seven_day_pct_at_block_end
            #     → values from the group row whose
            #     last_observed_at_utc is MAX (preserves the
            #     latest-observation snapshot rather than blindly
            #     taking MAX(percent), which could pick a glitched
            #     spike from a non-latest row).
            #   - crossed_seven_day_reset / is_closed → group MAX
            #     (any row flagged ⇒ canonical flagged).
            #   - total_*_tokens / total_cost_usd → group MAX.
            #     _compute_block_totals always recomputes over
            #     [block_start_at, captured_at_utc], so the row with
            #     the latest captured_at has the strict-superset
            #     totals; MAX picks that row's values without needing
            #     to track which row "wins".
            group_rows = [g[1] for g in group_sorted]
            latest = max(
                group_rows,
                key=lambda r: r["last_observed_at_utc"] or "",
            )
            merged_crossed = max(
                int(r["crossed_seven_day_reset"] or 0)
                for r in group_rows
            )
            merged_is_closed = max(
                int(r["is_closed"] or 0) for r in group_rows
            )
            merged_in = max(
                int(r["total_input_tokens"] or 0) for r in group_rows
            )
            merged_out = max(
                int(r["total_output_tokens"] or 0) for r in group_rows
            )
            merged_cc = max(
                int(r["total_cache_create_tokens"] or 0)
                for r in group_rows
            )
            merged_cr = max(
                int(r["total_cache_read_tokens"] or 0)
                for r in group_rows
            )
            merged_cost = max(
                float(r["total_cost_usd"] or 0.0) for r in group_rows
            )
            conn.execute(
                """
                UPDATE five_hour_blocks
                   SET last_observed_at_utc       = ?,
                       final_five_hour_percent    = ?,
                       seven_day_pct_at_block_end = ?,
                       crossed_seven_day_reset    = ?,
                       is_closed                  = ?,
                       total_input_tokens         = ?,
                       total_output_tokens        = ?,
                       total_cache_create_tokens  = ?,
                       total_cache_read_tokens    = ?,
                       total_cost_usd             = ?,
                       last_updated_at_utc        = ?
                 WHERE id = ?
                """,
                (
                    latest["last_observed_at_utc"],
                    latest["final_five_hour_percent"],
                    latest["seven_day_pct_at_block_end"],
                    merged_crossed,
                    merged_is_closed,
                    merged_in,
                    merged_out,
                    merged_cc,
                    merged_cr,
                    merged_cost,
                    now_utc_iso(),
                    canonical["id"],
                ),
            )

            # (f) Delete dropped parent block rows.
            id_placeholders = ",".join("?" * len(dropped_ids))
            conn.execute(
                f"DELETE FROM five_hour_blocks "
                f" WHERE id IN ({id_placeholders})",
                dropped_ids,
            )

        conn.commit()
    except Exception:
        conn.rollback()
        raise


# === Region 7b: 004 handler — self-heal forked week_start_date buckets ===

@stats_migration("004_heal_forked_week_start_date_buckets")
def _migration_heal_forked_week_start_date_buckets(conn: sqlite3.Connection) -> None:
    """One-shot self-heal: merge rows whose ``week_start_date`` was forked
    by a host-TZ contamination at insert time (pre-fix
    ``_derive_week_from_payload`` / ``pick_week_selection`` took ``.date()``
    of a host-local-TZ datetime instead of the canonical UTC ISO).

    Defense-in-depth pairing with commit ``6def75f8`` (UTC-anchor the
    bucket-key date at the writer). The writer fix prevents NEW ghost
    rows on the FIXED binary, but a still-deployed older binary (e.g.,
    npm v1.7.0 on the user's machine) can keep writing ghosts every
    time the host process inherits a non-UTC ``TZ``. This migration
    auto-merges any such ghost rows on the next ``open_db()``, so the
    in-place corruption gets cleaned up regardless of which binary
    happened to write it.

    Invariant: for every row with ``week_start_at IS NOT NULL``,
    ``week_start_date`` MUST equal ``substr(week_start_at, 1, 10)`` (the
    canonical UTC calendar day of the subscription-week boundary).

    Per-table action when the invariant is violated:

      * ``weekly_usage_snapshots`` / ``weekly_cost_snapshots`` — no
        UNIQUE constraint on ``(week_start_date, ...)``, so simply
        UPDATE both date columns to ``substr(week_start_at, 1, 10)`` /
        ``substr(week_end_at, 1, 10)``. The ghost rows merge into the
        canonical bucket as additional samples on the same physical
        week.

      * ``percent_milestones`` — UNIQUE(week_start_date,
        percent_threshold). For each ghost row: if a canonical-keyed
        row at the same threshold already exists, DELETE the ghost
        (canonical preserves the original alerted_at and the genuine
        crossing's cumulative cost). Otherwise UPDATE.

    Idempotent: a second invocation finds zero forked rows and is a
    no-op. Forward-only — never regresses canonical rows. Reads no
    external state (no ``cache.db`` open, no JSONL walk).

    Empty-table fast path: when none of the three tables has a forked
    row, return without opening a transaction (the dispatcher
    central-stamps the marker on clean return, #140).

    Spec hook: paired regression test in
    ``tests/test_heal_forked_week_start_date_buckets.py``.
    """
    # Empty-fork fast path. UNION ALL across the three tables; one
    # SELECT 1 / LIMIT 1 short-circuits on the first violator. When
    # zero rows are forked, skip the BEGIN/UPDATE block entirely and
    # return (the dispatcher central-stamps the marker, #140).
    has_fork_row = conn.execute(
        """
        SELECT 1 FROM (
          SELECT 1 FROM weekly_usage_snapshots
           WHERE week_start_at IS NOT NULL
             AND week_start_date != substr(week_start_at, 1, 10)
          UNION ALL
          SELECT 1 FROM weekly_cost_snapshots
           WHERE week_start_at IS NOT NULL
             AND week_start_date != substr(week_start_at, 1, 10)
          UNION ALL
          SELECT 1 FROM percent_milestones
           WHERE week_start_at IS NOT NULL
             AND week_start_date != substr(week_start_at, 1, 10)
        ) LIMIT 1
        """
    ).fetchone()
    if not has_fork_row:
        return

    conn.execute("BEGIN")
    try:
        # (a) weekly_usage_snapshots — no UNIQUE; straight UPDATE.
        conn.execute(
            """
            UPDATE weekly_usage_snapshots
               SET week_start_date = substr(week_start_at, 1, 10),
                   week_end_date   = substr(week_end_at,   1, 10)
             WHERE week_start_at IS NOT NULL
               AND week_start_date != substr(week_start_at, 1, 10)
            """
        )

        # (b) weekly_cost_snapshots — same.
        conn.execute(
            """
            UPDATE weekly_cost_snapshots
               SET week_start_date = substr(week_start_at, 1, 10),
                   week_end_date   = substr(week_end_at,   1, 10)
             WHERE week_start_at IS NOT NULL
               AND week_start_date != substr(week_start_at, 1, 10)
            """
        )

        # (c) percent_milestones — UNIQUE(week_start_date,
        # percent_threshold). DELETE ghosts whose canonical-keyed
        # counterpart already exists at the same threshold BEFORE
        # UPDATEing the rest, otherwise the UPDATE collides on UNIQUE
        # and rolls back the migration.
        conn.execute(
            """
            DELETE FROM percent_milestones
             WHERE week_start_at IS NOT NULL
               AND week_start_date != substr(week_start_at, 1, 10)
               AND EXISTS (
                     SELECT 1 FROM percent_milestones canon
                      WHERE canon.week_start_date
                            = substr(percent_milestones.week_start_at, 1, 10)
                        AND canon.percent_threshold
                            = percent_milestones.percent_threshold
                   )
            """
        )
        conn.execute(
            """
            UPDATE percent_milestones
               SET week_start_date = substr(week_start_at, 1, 10),
                   week_end_date   = substr(week_end_at,   1, 10)
             WHERE week_start_at IS NOT NULL
               AND week_start_date != substr(week_start_at, 1, 10)
            """
        )

        conn.commit()
    except Exception:
        conn.rollback()
        raise


@stats_migration("005_percent_milestones_reset_event_id")
def _migration_percent_milestones_reset_event_id(conn: sqlite3.Connection) -> None:
    """Add ``reset_event_id`` to ``percent_milestones`` so post-credit
    threshold crossings can coexist with pre-credit ones for the same
    ``(week_start_date, percent_threshold)``.

    Sentinel: ``0`` = pre-credit / no event. Existing rows backfill to
    ``0`` via the ``DEFAULT 0`` clause on the new column.

    The new UNIQUE constraint is
    ``UNIQUE(week_start_date, percent_threshold, reset_event_id)`` so the
    same (week, threshold) pair can land twice if a goodwill credit
    re-opens the segment under a fresh ``week_reset_events.id``. SQLite
    can't ALTER a UNIQUE constraint in place — we use the
    rename-recreate-copy idiom.

    Companion live-path edits: ``cmd_record_usage`` now stamps the
    active segment (the latest ``week_reset_events.id`` for the
    current ``new_week_end_at``, else 0) into ``reset_event_id``; the
    in-place credit detection branch can re-fire the same threshold
    after a credit.

    Idempotent: a second invocation finds the column already present
    and returns. Empty-table fast path: when the column is already
    present this handler is a no-op — no schema edit needed (the
    dispatcher central-stamps the marker on clean return, #140).
    """
    # Fast-path probe: column already present means a prior run of this
    # migration (or a fresh-install fast-stamp from the dispatcher that
    # already picked up the new live-schema CREATE TABLE) has done the
    # work. Return; the dispatcher central-stamps the marker (#140).
    cols = {
        str(r[1])
        for r in conn.execute("PRAGMA table_info(percent_milestones)").fetchall()
    }
    if "reset_event_id" in cols:
        return

    conn.execute("BEGIN")
    try:
        # Add the column with sentinel 0 default (covers existing rows).
        conn.execute(
            "ALTER TABLE percent_milestones "
            "ADD COLUMN reset_event_id INTEGER NOT NULL DEFAULT 0"
        )
        # SQLite can't ALTER a UNIQUE constraint in place; rename, recreate
        # with the new 3-column UNIQUE, copy, drop. Preserves ids and every
        # existing column (including those added by add_column_if_missing:
        # five_hour_percent_at_crossing, alerted_at).
        conn.execute(
            "ALTER TABLE percent_milestones RENAME TO percent_milestones_old_005"
        )
        conn.execute(
            """
            CREATE TABLE percent_milestones (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                captured_at_utc TEXT NOT NULL,
                week_start_date TEXT NOT NULL,
                week_end_date TEXT NOT NULL,
                week_start_at TEXT,
                week_end_at TEXT,
                percent_threshold INTEGER NOT NULL,
                cumulative_cost_usd REAL NOT NULL,
                marginal_cost_usd REAL,
                usage_snapshot_id INTEGER NOT NULL,
                cost_snapshot_id INTEGER NOT NULL,
                five_hour_percent_at_crossing REAL,
                alerted_at TEXT,
                reset_event_id INTEGER NOT NULL DEFAULT 0,
                UNIQUE(week_start_date, percent_threshold, reset_event_id)
            )
            """
        )
        conn.execute(
            """
            INSERT INTO percent_milestones (
                id, captured_at_utc, week_start_date, week_end_date,
                week_start_at, week_end_at, percent_threshold,
                cumulative_cost_usd, marginal_cost_usd,
                usage_snapshot_id, cost_snapshot_id,
                five_hour_percent_at_crossing, alerted_at, reset_event_id
            )
            SELECT id, captured_at_utc, week_start_date, week_end_date,
                   week_start_at, week_end_at, percent_threshold,
                   cumulative_cost_usd, marginal_cost_usd,
                   usage_snapshot_id, cost_snapshot_id,
                   five_hour_percent_at_crossing, alerted_at,
                   reset_event_id
              FROM percent_milestones_old_005
            """
        )
        conn.execute("DROP TABLE percent_milestones_old_005")
        conn.commit()
    except Exception:
        conn.rollback()
        raise


@stats_migration("006_five_hour_milestones_reset_event_id")
def _migration_five_hour_milestones_reset_event_id(conn: sqlite3.Connection) -> None:
    """Add ``reset_event_id`` to ``five_hour_milestones`` so post-credit
    threshold crossings can coexist with pre-credit ones for the same
    ``(five_hour_window_key, percent_threshold)``.

    Sentinel: ``0`` = pre-credit / no event. Existing rows backfill to
    ``0`` via the ``DEFAULT 0`` clause on the new column.

    The new UNIQUE constraint is
    ``UNIQUE(five_hour_window_key, percent_threshold, reset_event_id)`` so
    the same (window_key, threshold) pair can land twice if a goodwill
    credit re-opens the segment under a fresh ``five_hour_reset_events.id``.
    SQLite can't ALTER a UNIQUE constraint in place — we use the
    rename-recreate-copy idiom (same as migration 005 did for
    ``percent_milestones``).

    Companion live-path edits land at (Task 2 of issue #43):
      - bin/_cctally_record.py — 5h milestone INSERT + alert paths
        (Sites A-E in spec §3.3); grep ``active_reset_event_id`` to
        locate (line numbers drift per ``gotcha_cited_line_numbers_stale``)
      - bin/_cctally_dashboard.py — alerts list row-identity widening
        (Site F in spec §3.3 — bucket C per spec §3.2's three-bucket model);
        grep ``reset_event_id`` near the 5h alerts SELECT

    Idempotent: a second invocation finds the column already present and
    returns. Empty-table fast path: when the column is already present
    (fresh-install fast-stamp from the dispatcher because the live
    ``CREATE TABLE IF NOT EXISTS five_hour_milestones`` already carries
    the new shape — REQUIRED for fresh-install correctness per spec §3.2),
    this handler is a no-op — no schema edit needed (the dispatcher
    central-stamps the marker on clean return, #140).
    """
    # Fast-path probe: column already present means a prior run of this
    # migration (or a fresh-install fast-stamp from the dispatcher that
    # already picked up the new live-schema CREATE TABLE) has done the
    # work. Return; the dispatcher central-stamps the marker (#140).
    cols = {
        str(r[1])
        for r in conn.execute("PRAGMA table_info(five_hour_milestones)").fetchall()
    }
    if "reset_event_id" in cols:
        return

    conn.execute("BEGIN")
    try:
        # Add the column with sentinel 0 default (covers existing rows).
        conn.execute(
            "ALTER TABLE five_hour_milestones "
            "ADD COLUMN reset_event_id INTEGER NOT NULL DEFAULT 0"
        )
        # SQLite can't ALTER a UNIQUE constraint in place; rename, recreate
        # with the new 3-column UNIQUE, copy, drop. Preserves ids and every
        # existing column (including those added by add_column_if_missing:
        # alerted_at).
        conn.execute(
            "ALTER TABLE five_hour_milestones "
            "RENAME TO five_hour_milestones_old_006"
        )
        conn.execute(
            """
            CREATE TABLE five_hour_milestones (
                id                          INTEGER PRIMARY KEY AUTOINCREMENT,
                block_id                    INTEGER NOT NULL,
                five_hour_window_key        INTEGER NOT NULL,
                percent_threshold           INTEGER NOT NULL,
                captured_at_utc             TEXT    NOT NULL,
                usage_snapshot_id           INTEGER NOT NULL,
                block_input_tokens          INTEGER NOT NULL DEFAULT 0,
                block_output_tokens         INTEGER NOT NULL DEFAULT 0,
                block_cache_create_tokens   INTEGER NOT NULL DEFAULT 0,
                block_cache_read_tokens     INTEGER NOT NULL DEFAULT 0,
                block_cost_usd              REAL    NOT NULL DEFAULT 0,
                marginal_cost_usd           REAL,
                seven_day_pct_at_crossing   REAL,
                alerted_at                  TEXT,
                reset_event_id              INTEGER NOT NULL DEFAULT 0,
                UNIQUE(five_hour_window_key, percent_threshold, reset_event_id),
                FOREIGN KEY (block_id) REFERENCES five_hour_blocks(id)
            )
            """
        )
        conn.execute(
            """
            INSERT INTO five_hour_milestones (
                id, block_id, five_hour_window_key, percent_threshold,
                captured_at_utc, usage_snapshot_id,
                block_input_tokens, block_output_tokens,
                block_cache_create_tokens, block_cache_read_tokens,
                block_cost_usd, marginal_cost_usd,
                seven_day_pct_at_crossing, alerted_at, reset_event_id
            )
            SELECT id, block_id, five_hour_window_key, percent_threshold,
                   captured_at_utc, usage_snapshot_id,
                   block_input_tokens, block_output_tokens,
                   block_cache_create_tokens, block_cache_read_tokens,
                   block_cost_usd, marginal_cost_usd,
                   seven_day_pct_at_crossing, alerted_at, reset_event_id
              FROM five_hour_milestones_old_006
            """
        )
        # Recreate the block_id index that was attached to the original
        # table; the rename carried index metadata with the table, but
        # the new table needs its own index entry. Safe under
        # IF NOT EXISTS if the rename preserved it (it does in practice,
        # but the explicit recreate is defensive).
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_five_hour_milestones_block
            ON five_hour_milestones(block_id)
            """
        )
        conn.execute("DROP TABLE five_hour_milestones_old_006")
        conn.commit()
    except Exception:
        conn.rollback()
        raise


@stats_migration("007_observed_pre_credit_pct")
def _migration_observed_pre_credit_pct(conn: sqlite3.Connection) -> None:
    """Add ``observed_pre_credit_pct`` to ``week_reset_events`` so the
    race-defensive cleanup DELETE in the in-place weekly credit branch
    has a durable record of the pre-credit baseline we observed at
    write time — independent of how the upstream claude-statusline
    tool rounds replays.

    Today statusline replays cctally's ``hwm-7d`` value byte-identically,
    so the existing strict ``round(.,1)`` equality predicate is sound.
    Future-proofs against rounding drift: if Anthropic ever rounds the
    ``--percent`` payload differently from the OAuth API used by
    record-usage, or if statusline grows its own coarser rounding, a
    replay at e.g. 67.5 against a stored prior_pct = 67.4 would slip
    past strict equality and then dominate the reset-aware clamp's
    MAX over the post-credit segment. With the value stamped on the
    event row, the cleanup predicate widens to a 1.0pp tolerance band
    (issue #45) — wide enough to absorb single-digit drift, narrow
    enough that legitimate post-credit observations (≥25pp away by
    the in-place credit detection threshold's hypothesis) stay.

    Backfill: NULL on existing rows. NULL is legacy / never-stamped;
    the live cleanup's bind still uses the current tick's in-scope
    ``prior_pct`` (the value we just observed and would have stamped),
    so the cleanup remains correct on the very tick that writes the
    row. The stored value matters for future tooling that may re-run
    cleanup against an already-written event row.

    Companion live-path edits land in:
      - bin/cctally — CREATE TABLE adds the column for fresh installs.
      - bin/_cctally_record.py — in-place credit INSERT stamps
        ``observed_pre_credit_pct = prior_pct``; race-defensive DELETE
        switches from ``round(weekly_percent,1) = round(?,1)`` to
        ``ABS(weekly_percent - ?) < 1.0``.

    Idempotent: a second invocation finds the column already present
    and returns. Empty-column fast path: when the live CREATE TABLE
    already carries the column (fresh install), return without an ALTER
    (the dispatcher central-stamps the marker on clean return, #140).
    Simple ADD COLUMN — no UNIQUE constraint change, so no
    rename-recreate-copy needed (contrast migrations 005 / 006).
    """
    cols = {
        str(r[1])
        for r in conn.execute("PRAGMA table_info(week_reset_events)").fetchall()
    }
    if "observed_pre_credit_pct" in cols:
        return

    conn.execute("BEGIN")
    try:
        conn.execute(
            "ALTER TABLE week_reset_events "
            "ADD COLUMN observed_pre_credit_pct REAL"
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise


# === Region 7b: Cross-DB migration gate helper (ccusage-parity prep) ===

def _gate_001_post_ingest_completed(
    cache_ro: sqlite3.Connection,
    claude_projects_dirs: pathlib.Path | list[pathlib.Path],
    *,
    data_present: bool = False,
) -> None:
    """Thin I/O shell over the pure ``resolve_upgrade_gate`` resolver.

    Derives the six ``UpgradeGateInputs`` from cache.db reads + the
    on-disk JSONL state, calls the resolver (the D3 truth table), and
    raises ``MigrationGateNotMet(reason)`` when the resolution is
    ``DEFER``. All decision logic lives in the resolver; this function
    does only I/O. (cctally-dev#93, spec D1/D3.)

    Input derivation
    ----------------
      * ``cache_001_state`` — ``"applied"`` if ``schema_migrations``
        carries ``001_dedup_highest_wins``; else ``"skipped"`` if
        ``schema_migrations_skipped`` carries it; else ``"pending"``.
      * ``walk_complete_since_001`` — the ``cache_meta``
        ``claude_ingest_walk_complete`` marker is present. ``sync_cache``
        writes it only after a clean full walk that began with 001 already
        applied, and cache 001 / rebuild / truncation clear it atomically
        (spec D5). This REPLACES the old ``session_files.last_ingested_at
        >= 001.applied_at_utc`` proof — the marker is the single
        ingest-completeness signal now. A missing ``cache_meta`` table
        composes as ``False`` (not a hard defer).
      * ``cache_has_entries`` — ``session_entries`` is non-empty, read
        via an inline ``SELECT 1 FROM session_entries LIMIT 1``
        (deliberately NOT ``_probe_table_nonempty``, which propagates
        transient errors by design — the shell must CATCH a transient
        BUSY/LOCKED here and flip ``marker_state_readable=False`` so the
        resolver DEFERs at row 1; the helper cannot do that). Together
        with ``walk_complete`` this closes the round-3 partial-walk
        false-pass and the P1 empty-cache rebuild-over-pruned-disk case
        (spec D3): row 6 requires BOTH.
      * ``caller_has_historical_rows`` — caller-supplied ``data_present``;
        each migration passes its OWN scoped row set (008
        ``bool(snapshot_rows)``, etc.) so a no-op upgrade isn't wedged.
      * ``disk_state`` — ``"absent"`` (no projects dirs resolve),
        ``"jsonl_present"`` (≥1 ``*.jsonl`` under any root), or
        ``"pruned"`` (dirs resolve but hold no JSONL). REASON-only — it
        never changes the decision, only the row-7 operator guidance text.
      * ``marker_state_readable`` — ``False`` only when the
        ``schema_migrations`` read is missing-table (cache.db never ran
        the dispatcher) OR any of the reads is transiently
        ``BUSY``/``LOCKED``/``CANTOPEN`` (per-read split, spec P2#1). The
        resolver maps this to row 1 DEFER (retry next open).

    Parameters
    ----------
    cache_ro
        Read-only sqlite3 connection to ``cache.db``. Cross-DB migrations
        open the sibling DB read-only inside their handler body via
        ``sqlite3.connect(f"file:{path}?mode=ro", uri=True)``. Exposed as
        an explicit parameter so tests can inject a tmp-path connection
        without touching ``HOME``.
    claude_projects_dirs
        Either a single ``pathlib.Path`` (legacy single-rooted form) or a
        ``list[pathlib.Path]`` of projects/ directories. The disk-state
        classification ORs across every root. Production callers resolve
        this via ``_resolve_projects_dirs_for_gate`` (env-aware); an empty
        list is the legitimate ``disk_state="absent"`` topology and is
        handled by the resolver (no per-migration default-dir fallback).
    data_present
        Keyword-only (defaults ``False`` for the 2-arg test callers).
        Whether the caller still holds historical rows it is about to
        recompute from ``session_entries``.

    Spec: docs/superpowers/specs/2026-05-23-migration-gate-state-machine-design.md D1/D3.
    """
    # Normalize to list so the disk-state classification can OR across
    # roots. Accepting a bare Path keeps the legacy test signature working.
    if isinstance(claude_projects_dirs, pathlib.Path):
        projects_dirs = [claude_projects_dirs]
    else:
        projects_dirs = list(claude_projects_dirs)

    marker_state_readable = True

    # --- cache 001 state (schema_migrations / schema_migrations_skipped) ---
    # "applied" wins; else "skipped"; else "pending". A missing
    # ``schema_migrations`` table (cache.db never ran the dispatcher) or a
    # transient BUSY/LOCKED on the read flips ``marker_state_readable`` so
    # the resolver defers at row 1 instead of guessing.
    cache_001_state = "pending"
    try:
        if cache_ro.execute(
            "SELECT 1 FROM schema_migrations WHERE name=?",
            ("001_dedup_highest_wins",),
        ).fetchone() is not None:
            cache_001_state = "applied"
        else:
            try:
                if cache_ro.execute(
                    "SELECT 1 FROM schema_migrations_skipped WHERE name=?",
                    ("001_dedup_highest_wins",),
                ).fetchone() is not None:
                    cache_001_state = "skipped"
            except sqlite3.OperationalError as exc:
                if _is_transient_sqlite_error(exc):
                    marker_state_readable = False
                elif not _is_no_such_table_error(exc):
                    raise
                # no_such_table on _skipped -> treat as "not skipped" (pending)
    except sqlite3.OperationalError as exc:
        if _is_transient_sqlite_error(exc) or _is_no_such_table_error(exc):
            marker_state_readable = False
        else:
            raise

    # --- walk_complete (cache_meta marker presence) ---
    # The single ingest-completeness signal (spec D5). ``sync_cache`` writes
    # it only after a clean full walk begun with 001 applied; cache 001 /
    # rebuild / truncation clear it atomically. Missing table -> walk✗.
    walk_complete = False
    if marker_state_readable:
        try:
            walk_complete = cache_ro.execute(
                "SELECT 1 FROM cache_meta WHERE key='claude_ingest_walk_complete'"
            ).fetchone() is not None
        except sqlite3.OperationalError as exc:
            if _is_transient_sqlite_error(exc):
                marker_state_readable = False
            elif not _is_no_such_table_error(exc):
                raise

    # --- cache_has_entries (session_entries non-empty) ---
    cache_has_entries = False
    if marker_state_readable:
        try:
            cache_has_entries = cache_ro.execute(
                "SELECT 1 FROM session_entries LIMIT 1"
            ).fetchone() is not None
        except sqlite3.OperationalError as exc:
            if _is_transient_sqlite_error(exc):
                marker_state_readable = False
            elif not _is_no_such_table_error(exc):
                raise

    # --- disk_state (REASON-only; never changes the decision) ---
    if not projects_dirs:
        disk_state = "absent"
    elif any(any(p.glob("**/*.jsonl")) for p in projects_dirs):
        disk_state = "jsonl_present"
    else:
        disk_state = "pruned"

    resolution = resolve_upgrade_gate(UpgradeGateInputs(
        cache_001_state=cache_001_state,
        walk_complete_since_001=walk_complete,
        cache_has_entries=cache_has_entries,
        caller_has_historical_rows=bool(data_present),
        disk_state=disk_state,
        marker_state_readable=marker_state_readable,
    ))
    if resolution.action is GateAction.DEFER:
        raise MigrationGateNotMet(resolution.reason)


def _is_no_such_table_error(exc: sqlite3.OperationalError) -> bool:
    """Return True iff ``exc`` is SQLite's "no such table" error.

    Two-signal predicate to defend against future SQLite version drift
    in the error-message format:

      * Substring match on the lowercased message (stable for ~20 years).
      * ``exc.sqlite_errorcode == SQLITE_ERROR (1)`` (Python 3.11+;
        cctally's floor is 3.11 per ``__min_python_version__``). The
        ``getattr(..., None) in (None, 1)`` form degrades gracefully if
        the attribute is ever missing — substring-only on legacy Python.

    Centralized so the gate shell's cache-state reads and the migration
    table-existence checks share the same "table missing" predicate.
    """
    return (
        "no such table" in str(exc).lower()
        and getattr(exc, "sqlite_errorcode", None) in (None, 1)
    )


def _probe_codex_quota_rows(conn: sqlite3.Connection) -> bool:
    """True iff ``quota_window_snapshots`` exists and holds a Codex row
    (#973). Missing table -> False; BUSY/LOCKED propagates, as for
    `_probe_table_nonempty`."""
    try:
        return conn.execute(
            "SELECT 1 FROM quota_window_snapshots WHERE source = 'codex' "
            "LIMIT 1").fetchone() is not None
    except sqlite3.OperationalError as exc:
        if _is_no_such_table_error(exc):
            return False
        raise


def _probe_table_nonempty(conn: sqlite3.Connection, table: str) -> bool:
    """True iff ``table`` exists and has at least one row. Missing table -> False.

    Single source for the 'is there data here?' probe shared by the dispatcher
    fresh-install fast-path and the gate shell's cache_has_entries input
    (cctally-dev#93). Transient BUSY/LOCKED propagates to the caller.
    """
    try:
        return conn.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone() is not None
    except sqlite3.OperationalError as exc:
        if _is_no_such_table_error(exc):
            return False
        raise


def _is_transient_sqlite_error(exc: sqlite3.OperationalError) -> bool:
    """Return True iff ``exc`` is a transient SQLite condition the gate
    can legitimately defer on.

    Covers:

      * ``SQLITE_BUSY``    (errorcode 5)  — another writer holds the DB.
      * ``SQLITE_LOCKED``  (errorcode 6)  — a table within the DB is locked.
      * ``SQLITE_CANTOPEN``(errorcode 14) — the DB file doesn't exist /
        can't be opened (e.g. unlinked mid-flight between an ``exists()``
        probe and ``sqlite3.connect``, or never created yet).

    Gate-defer semantics (G4 + G5): a transient error means the gate
    state is genuinely unknown at this instant, NOT that the migration
    has failed. The dispatcher should translate to ``MigrationGateNotMet``
    rather than logging to ``migration-errors.log`` (which would render
    a misleading error banner for a self-healing condition).

    Belt-and-suspenders predicate: matches on ``sqlite_errorcode`` first
    (stable Python 3.11+ API), with a substring fallback for the rare
    case where the attribute is missing (legacy Python builds; the
    ``getattr(..., None) in (...)`` form degrades to substring-only).
    """
    code = getattr(exc, "sqlite_errorcode", None)
    if code in (5, 6, 14):
        return True
    if code is None:
        msg = str(exc).lower()
        # Stable SQLite error-message fragments for the three transient
        # codes; substring-only fallback when sqlite_errorcode is absent.
        if (
            "database is locked" in msg
            or "database table is locked" in msg
            or "unable to open database" in msg
        ):
            return True
    return False


# Public #5: every column of ``quota_window_snapshots`` that feeds INTERPRETATION.
# The UPDATE trigger fires ``AFTER UPDATE OF`` exactly this list, and the list is
# the mechanism's one silent-skip hazard: a column omitted here lets its mutation
# commit while the ledger stays quiet, so the projector never learns the window
# is dirty and the stale block survives indefinitely.
#
# ``source`` is included because it is the trigger's own scope predicate — a row
# flipped from 'claude' to 'codex' mints a Codex observation, and without this
# entry no trigger would fire for it.
#
# ``source_path`` / ``line_offset`` are included even though no writer SETs them
# today (ingest INSERTs OR IGNOREs; requalification DELETEs and re-INSERTs, both
# ledgered; the migrations that UPDATE this table touch only ``observed_model``
# and ``canonical_resets_at_utc``). They feed
# ``quota_window_blocks.last_source_path``/``last_line_offset``, milestone
# provenance and the per-group digest, so a future in-place rewrite of either
# would be a silent skip. ``AFTER UPDATE OF`` fires on the statement's SET list,
# so listing a column nobody sets costs exactly zero ledger rows — this buys the
# removal of a whole hazard class for nothing.
#
# The one column NOT here is ``id``: the AUTOINCREMENT surrogate key, which no
# interpretation reads.
_QUOTA_WINDOW_SEMANTIC_COLUMNS = (
    "source",
    "source_root_key",
    "source_path",
    "line_offset",
    "logical_limit_key",
    "observed_slot",
    "window_minutes",
    "resets_at_utc",
    "canonical_resets_at_utc",
    "captured_at_utc",
    "used_percent",
    "limit_id",
    "limit_name",
    "plan_type",
    "individual_limit_json",
    "reached_type",
    "observed_model",
    "account_key",
)

# The physical group coordinates a ledger entry records, in row-image order.
_QUOTA_WINDOW_GROUP_COLUMNS = (
    "source_root_key",
    "logical_limit_key",
    "observed_slot",
    "window_minutes",
    "resets_at_utc",
    "canonical_resets_at_utc",
)


def _codex_quota_ledger_ddl() -> tuple[str, ...]:
    """DDL for the Codex quota change ledger and its three triggers.

    Public #5 spec §1. The ledger records, per mutation, the RAW physical group
    coordinates of the affected rows — for the old row image, the new one, or
    both. The projector expands those coordinates to the group's complete
    current membership and re-interprets it through the existing Python read
    path.

    The triggers must NEVER compute an interpreted key. Interpretation snaps a
    jittered ``window_minutes``, rewrites ``logical_limit_key`` from
    ``observed_model``, and folds the account over the window's whole
    population — the last of which is population-dependent and cannot be
    expressed per-row in SQL at all. Keeping exactly one implementation of the
    interpretation rules, in Python, is the point of recording raw scope.

    Triggers rather than writer discipline is also the point: the entry commits
    in the same transaction as the mutation, so ordinary migration DML and
    manual repair are captured automatically, with no rule for a future author
    to remember.

    ``seq`` is AUTOINCREMENT, not a bare rowid alias: the projector's watermark
    needs a value that is never reused, or a pruned ledger could reissue a seq
    at or below the watermark and that entry would be skipped forever.

    The three triggers are DROPped before they are created, while the table
    keeps ``IF NOT EXISTS``. A trigger is stateless, so re-creating it costs
    nothing and loses nothing; ``CREATE TRIGGER IF NOT EXISTS`` alone would
    silently keep an older body after ``_QUOTA_WINDOW_SEMANTIC_COLUMNS`` grows,
    and a stale ``UPDATE OF`` list is exactly the silent-skip this mechanism
    exists to remove. The ledger ROWS are never dropped.
    """
    old_cols = ", ".join(f"old_{name}" for name in _QUOTA_WINDOW_GROUP_COLUMNS)
    new_cols = ", ".join(f"new_{name}" for name in _QUOTA_WINDOW_GROUP_COLUMNS)
    old_vals = ", ".join(f"OLD.{name}" for name in _QUOTA_WINDOW_GROUP_COLUMNS)
    new_vals = ", ".join(f"NEW.{name}" for name in _QUOTA_WINDOW_GROUP_COLUMNS)
    update_of = ", ".join(_QUOTA_WINDOW_SEMANTIC_COLUMNS)
    return (
        """
        CREATE TABLE IF NOT EXISTS quota_window_change_log (
            seq                         INTEGER PRIMARY KEY AUTOINCREMENT,
            op                          TEXT NOT NULL
                CHECK(op IN ('insert','delete','update')),
            old_source_root_key         TEXT,
            old_logical_limit_key       TEXT,
            old_observed_slot           TEXT,
            old_window_minutes          INTEGER,
            old_resets_at_utc           TEXT,
            old_canonical_resets_at_utc TEXT,
            new_source_root_key         TEXT,
            new_logical_limit_key       TEXT,
            new_observed_slot           TEXT,
            new_window_minutes          INTEGER,
            new_resets_at_utc           TEXT,
            new_canonical_resets_at_utc TEXT
        )
        """,
        "DROP TRIGGER IF EXISTS trg_qws_ledger_ins",
        f"""
        CREATE TRIGGER trg_qws_ledger_ins
        AFTER INSERT ON quota_window_snapshots
        WHEN NEW.source = 'codex'
        BEGIN
            INSERT INTO quota_window_change_log (op, {new_cols})
            VALUES ('insert', {new_vals});
        END
        """,
        "DROP TRIGGER IF EXISTS trg_qws_ledger_del",
        f"""
        CREATE TRIGGER trg_qws_ledger_del
        AFTER DELETE ON quota_window_snapshots
        WHEN OLD.source = 'codex'
        BEGIN
            INSERT INTO quota_window_change_log (op, {old_cols})
            VALUES ('delete', {old_vals});
        END
        """,
        "DROP TRIGGER IF EXISTS trg_qws_ledger_upd",
        f"""
        CREATE TRIGGER trg_qws_ledger_upd
        AFTER UPDATE OF {update_of} ON quota_window_snapshots
        WHEN OLD.source = 'codex' OR NEW.source = 'codex'
        BEGIN
            INSERT INTO quota_window_change_log (op, {old_cols}, {new_cols})
            VALUES ('update', {old_vals}, {new_vals});
        END
        """,
    )


#: The physical group's five members, in seek order, plus the expression the
#: reader actually matches on. ``unixepoch(COALESCE(...))`` is indexed VERBATIM
#: because SQLite only uses an expression index when the query's expression
#: matches the indexed one — indexing the bare ``COALESCE`` while the reader
#: wraps it in ``unixepoch`` silently buys nothing.
#:
#: #901 Q11 (spec §5.3a, 901-PA-001 a; cache migration 048): the four order
#: columns after the five equality members are the loader's ``ORDER BY
#: source_root_key, captured_at_utc, resets_at_utc, source_path, line_offset``
#: minus its constant first term, so each physical-group shard streams from the
#: seek. Without them every shard re-sorted its group's whole history ("USE TEMP
#: B-TREE FOR LAST 4 TERMS OF ORDER BY"; 3.3, 12.5 and 5.4 MB of temp in three
#: measured calls), and one window group is a week of activity, not a bound.
_QUOTA_GROUP_INDEX_DDL = (
    "CREATE INDEX IF NOT EXISTS idx_qws_physical_group "
    "ON quota_window_snapshots("
    "  source_root_key, logical_limit_key, observed_slot, window_minutes,"
    "  unixepoch(COALESCE(canonical_resets_at_utc, resets_at_utc)),"
    "  captured_at_utc, resets_at_utc, source_path, line_offset)"
    " WHERE source='codex'"
)
#: The key columns ``PRAGMA index_xinfo`` reports for the current definition
#: (``None`` is the expression member). An index of the same name with any
#: other key list is a pre-048 definition and is replaced.
_QUOTA_GROUP_INDEX_KEY_COLUMNS = (
    "source_root_key", "logical_limit_key", "observed_slot", "window_minutes",
    None, "captured_at_utc", "resets_at_utc", "source_path", "line_offset",
)


def _apply_codex_quota_group_index(conn: sqlite3.Connection) -> None:
    """Create the physical-group seek index, idempotently.

    Public #5 Task 5. This REPLACES ``idx_qws_window_ident``, which Task 1 built
    to the plan's prescribed column list and which measurement then disqualified
    on both counts it was meant to serve. Against a 211K-row / 608-group store:

    * The group filter's reset member is ``unixepoch(COALESCE(
      canonical_resets_at_utc, resets_at_utc))``, and a b-tree over the two raw
      reset columns cannot seek an equality on that expression. Only the
      five-column prefix was usable, so one group's query still walked every
      reset under its limit key — 19.7ms. With this expression index the same
      query seeks all five members: 0.60ms, a 33x difference that is the
      difference between "proportional to the change" and "proportional to
      history".
    * The full-sweep load reads nine columns the identity index does not carry
      (``source_path``, ``line_offset``, ``limit_id``, ``limit_name``,
      ``plan_type``, ``individual_limit_json``, ``reached_type``,
      ``observed_model``, ``account_key``), so it was never covering and the
      planner scanned anyway — 451ms with the index present, 451ms without it.
      It also did not change the plan for ``_first_block_physical_tuple``
      (28.2ms scanning either way). It earned nothing and charged ten columns of
      write cost on every ingested observation.

    The partial ``WHERE source='codex'`` keeps Claude quota rows out of it, and
    makes the four leading members sufficient on their own for a Codex-scoped
    identity read.

    Guarded on ``canonical_resets_at_utc`` for the same reason the ledger is: a
    legacy-shape cache whose schema apply took the FTS early-return before that
    column add would raise ``no such column`` here.

    #901 Q11 (cache migration 048) extends the key list with the loader's order
    columns (see ``_QUOTA_GROUP_INDEX_DDL``). ``CREATE INDEX IF NOT EXISTS``
    never reshapes an existing index, so an index of this name with any other
    key list is dropped and recreated, and the two statements commit together
    (its own ``BEGIN IMMEDIATE``, or a savepoint inside a caller's
    transaction): the loader probes for the index by name and then pins it with
    ``INDEXED BY``, so a reader must never find it missing in between. A
    current index is left alone, so the helper is idempotent and costs one
    ``PRAGMA`` on a current store.
    """
    cols = {
        str(row[1]) for row in conn.execute(
            "PRAGMA table_info(quota_window_snapshots)")
    }
    if not cols or "canonical_resets_at_utc" not in cols:
        return
    current = tuple(
        row[2] for row in conn.execute(
            "PRAGMA index_xinfo(idx_qws_physical_group)") if row[5])
    retired = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='index'"
        " AND name='idx_qws_window_ident'").fetchone() is not None
    if current == _QUOTA_GROUP_INDEX_KEY_COLUMNS and not retired:
        return
    own_transaction = not conn.in_transaction
    conn.execute(
        "BEGIN IMMEDIATE" if own_transaction
        else "SAVEPOINT codex_quota_group_index")
    try:
        if current and current != _QUOTA_GROUP_INDEX_KEY_COLUMNS:
            conn.execute("DROP INDEX IF EXISTS idx_qws_physical_group")
        conn.execute(_QUOTA_GROUP_INDEX_DDL)
        conn.execute("DROP INDEX IF EXISTS idx_qws_window_ident")
    except BaseException:
        if own_transaction:
            conn.rollback()
        else:
            conn.execute("ROLLBACK TO codex_quota_group_index")
            conn.execute("RELEASE codex_quota_group_index")
        raise
    if own_transaction:
        conn.commit()
    else:
        conn.execute("RELEASE codex_quota_group_index")


#: Partial index over the rows the standing `observed_model` resolution can
#: still change. Public #5 Task 10a Step 14: the resolution runs at the tail of
#: EVERY Codex sync (that is what closes the #373 Spark-pool hole on a
#: `db skip 039` install and on a cache repopulated from the journal), and its
#: `WHERE source='codex' AND observed_model IS NULL` had only the
#: `source`-leading unique index to work with — measured at 39.8ms per tick on a
#: 212K-row store that has NOTHING left to resolve, against a 264ms steady-state
#: tick. The index body holds only unresolved rows (6 on that store), so it
#: costs essentially nothing to maintain and turns the recurring scan into a
#: seek. Gating the call behind a completion marker was the alternative and is
#: strictly worse: a marker cannot see a raw `observed_model` rewrite, which is
#: exactly the case migration 028 performs.
_QUOTA_UNRESOLVED_MODEL_INDEX_DDL = (
    "CREATE INDEX IF NOT EXISTS idx_qws_unresolved_model"
    " ON quota_window_snapshots(source)"
    " WHERE observed_model IS NULL"
)


def _apply_codex_quota_unresolved_model_index(conn: sqlite3.Connection) -> None:
    """Create the unresolved-model partial index, idempotently.

    Guarded on the column for the same reason the ledger and the group index
    are: a legacy-shape cache whose schema apply took the FTS early-return
    before `observed_model` existed would raise `no such column` here.
    """
    cols = {
        str(row[1]) for row in conn.execute(
            "PRAGMA table_info(quota_window_snapshots)")
    }
    if not cols or "observed_model" not in cols:
        return
    conn.execute(_QUOTA_UNRESOLVED_MODEL_INDEX_DDL)


def _apply_codex_entries_root_path_index(conn: sqlite3.Connection) -> None:
    """Create the per-file alias join index (#566).

    ``_codex_conversation_metadata`` matches on (source_root_key, source_path).
    ``idx_codex_entries_source_root`` cannot serve it: a machine normally has
    ONE provider root, so a root-only search visits every entry row for every
    file and the join costs files x entries on every dashboard snapshot build.
    Measured on a real store, the alias query alone went 57.20s -> 0.208s.

    Called from BOTH ``_apply_cache_schema`` and cache migration 042 so the two
    delivery paths cannot drift. Creating it on a 153K-row store costs 0.23s;
    re-running is free.
    """
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_codex_entries_root_path "
        "ON codex_session_entries(source_root_key, source_path)"
    )


def _apply_codex_quota_change_ledger(conn: sqlite3.Connection) -> None:
    """Create the Codex quota change ledger + triggers, idempotently.

    Guarded on ``canonical_resets_at_utc``: a legacy-shape cache whose schema
    apply took the FTS early-return before that column add would make every
    trigger body fail to resolve. Such a cache keeps today's whole-history
    sweep, which is correct, just not incremental.
    """
    cols = {
        str(row[1]) for row in conn.execute(
            "PRAGMA table_info(quota_window_snapshots)")
    }
    if not cols or "canonical_resets_at_utc" not in cols:
        return
    for statement in _codex_quota_ledger_ddl():
        conn.execute(statement)


_CODEX_ACCOUNTING_SEMANTIC_COLUMNS = (
    "source_path",
    "source_root_key",
    "timestamp_utc",
    "session_id",
    "model",
    "input_tokens",
    "cached_input_tokens",
    "output_tokens",
    "reasoning_output_tokens",
    "total_tokens",
    "account_key",
    "conversation_key",
    "service_tier",
)


def _codex_accounting_ledger_ddl() -> tuple[str, ...]:
    """DDL for #582's path-granular Codex accounting dirty signal.

    The counter is independent of ``codex_physical_mutation_seq``: the latter
    covers quota, cursors and metadata too, while this sequence advances only
    when an accounting row's rendered semantics move.  UPDATE records both row
    images under one sequence; the UNIQUE constraint collapses them when the
    physical path itself did not change (the ordinary account-adoption case).
    """
    update_of = ", ".join(_CODEX_ACCOUNTING_SEMANTIC_COLUMNS)
    changed = " OR ".join(
        f"OLD.{name} IS NOT NEW.{name}"
        for name in _CODEX_ACCOUNTING_SEMANTIC_COLUMNS
    )
    # The row is installed before every trigger below. Use a plain UPDATE:
    # SQLite propagates an outer statement's conflict policy into trigger-body
    # INSERT/UPSERT statements, so a thread `INSERT ... ON CONFLICT DO UPDATE`
    # could suppress this bump and make the following ledger insert collide
    # with the prior sequence. UPDATE has no conflict branch for the outer
    # policy to override.
    bump = (
        "UPDATE cache_meta SET value=CAST(value AS INTEGER) + 1 "
        "WHERE key='codex_accounting_mutation_seq';"
    )
    # #971 spec D1: the paths a thread row names, as an index-backed UNION.
    # Arm 1 is the conversation arm; arm 2 is the alias arm, which only ever
    # matched through a real entry join, so it is the matching files that have
    # at least one entry. UNION supplies the DISTINCT, and every comparison
    # stays ``=``, so a NULL matches nothing in either arm. The unary ``+`` on
    # arm 1's root term is load-bearing: without it the planner seeks
    # idx_codex_entries_root_path inside the INSERT's join with cache_meta and
    # walks the whole root's history. Arm 2 seeks idx_codex_files_root_thread.
    def thread_paths(image: str) -> str:
        return f"""
            SELECT entries.source_root_key, entries.source_path
              FROM codex_session_entries AS entries
             WHERE +entries.source_root_key = {image}.source_root_key
               AND entries.conversation_key = {image}.conversation_key
            UNION
            SELECT files.source_root_key, files.path
              FROM codex_session_files AS files
             WHERE files.source_root_key = {image}.source_root_key
               AND files.last_native_thread_id = {image}.native_thread_id
               AND EXISTS (
                    SELECT 1 FROM codex_session_entries AS present
                     WHERE present.source_root_key = files.source_root_key
                       AND present.source_path = files.path)
        """
    old_thread_paths = thread_paths("OLD")
    new_thread_paths = thread_paths("NEW")
    thread_changed = " OR ".join(
        f"OLD.{name} IS NOT NEW.{name}"
        for name in (
            "conversation_key", "source_root_key", "native_thread_id", "cwd",
            "git_json", "last_seen_utc",
        )
    )
    def file_has_entries(image: str) -> str:
        return f"""
            SELECT 1 FROM codex_session_entries AS entries
             WHERE entries.source_root_key = {image}.source_root_key
               AND entries.source_path = {image}.path
        """
    old_file_entries = file_has_entries("OLD")
    new_file_entries = file_has_entries("NEW")
    file_changed = " OR ".join(
        f"OLD.{name} IS NOT NEW.{name}"
        for name in ("path", "source_root_key", "last_native_thread_id")
    )
    return (
        """
        CREATE TABLE IF NOT EXISTS codex_accounting_change_log (
            seq             INTEGER PRIMARY KEY AUTOINCREMENT,
            mutation_seq    INTEGER NOT NULL,
            change_kind     TEXT NOT NULL
                CHECK(change_kind IN ('path','full')),
            source_root_key TEXT,
            source_path     TEXT,
            UNIQUE(mutation_seq, change_kind, source_root_key, source_path)
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_codex_accounting_change_mutation "
        "ON codex_accounting_change_log(mutation_seq, seq)",
        "INSERT OR IGNORE INTO cache_meta(key, value) VALUES "
        "('codex_accounting_mutation_seq', '0')",
        "DROP TRIGGER IF EXISTS trg_codex_accounting_ins",
        f"""
        CREATE TRIGGER trg_codex_accounting_ins
        AFTER INSERT ON codex_session_entries
        WHEN NOT EXISTS (
            SELECT 1 FROM cache_meta
             WHERE key='codex_accounting_bulk_clear'
        )
        BEGIN
            {bump}
            INSERT OR IGNORE INTO codex_accounting_change_log
                (mutation_seq, change_kind, source_root_key, source_path)
            SELECT CAST(value AS INTEGER), 'path',
                   COALESCE(NEW.source_root_key, ''), NEW.source_path
              FROM cache_meta
             WHERE key='codex_accounting_mutation_seq';
        END
        """,
        "DROP TRIGGER IF EXISTS trg_codex_accounting_del",
        f"""
        CREATE TRIGGER trg_codex_accounting_del
        AFTER DELETE ON codex_session_entries
        WHEN NOT EXISTS (
            SELECT 1 FROM cache_meta
             WHERE key='codex_accounting_bulk_clear'
        )
        BEGIN
            {bump}
            INSERT OR IGNORE INTO codex_accounting_change_log
                (mutation_seq, change_kind, source_root_key, source_path)
            SELECT CAST(value AS INTEGER), 'path',
                   COALESCE(OLD.source_root_key, ''), OLD.source_path
              FROM cache_meta
             WHERE key='codex_accounting_mutation_seq';
        END
        """,
        "DROP TRIGGER IF EXISTS trg_codex_accounting_upd",
        f"""
        CREATE TRIGGER trg_codex_accounting_upd
        AFTER UPDATE OF {update_of} ON codex_session_entries
        WHEN ({changed}) AND NOT EXISTS (
            SELECT 1 FROM cache_meta
             WHERE key='codex_accounting_bulk_clear'
        )
        BEGIN
            {bump}
            INSERT OR IGNORE INTO codex_accounting_change_log
                (mutation_seq, change_kind, source_root_key, source_path)
            SELECT CAST(value AS INTEGER), 'path',
                   COALESCE(OLD.source_root_key, ''), OLD.source_path
              FROM cache_meta
             WHERE key='codex_accounting_mutation_seq'
            UNION
            SELECT CAST(value AS INTEGER), 'path',
                   COALESCE(NEW.source_root_key, ''), NEW.source_path
              FROM cache_meta
             WHERE key='codex_accounting_mutation_seq';
        END
        """,
        # #971 spec D1: the alias arm of thread_paths() seeks this index.
        "CREATE INDEX IF NOT EXISTS idx_codex_files_root_thread "
        "ON codex_session_files(source_root_key, last_native_thread_id)",
        "DROP TRIGGER IF EXISTS trg_codex_accounting_thread_ins",
        f"""
        CREATE TRIGGER trg_codex_accounting_thread_ins
        AFTER INSERT ON codex_conversation_threads
        WHEN EXISTS ({new_thread_paths})
        BEGIN
            {bump}
            INSERT OR IGNORE INTO codex_accounting_change_log
                (mutation_seq, change_kind, source_root_key, source_path)
            SELECT CAST(meta.value AS INTEGER), 'path', paths.source_root_key,
                   paths.source_path
              FROM ({new_thread_paths}) AS paths
              JOIN cache_meta AS meta
                ON meta.key='codex_accounting_mutation_seq';
        END
        """,
        "DROP TRIGGER IF EXISTS trg_codex_accounting_thread_del",
        f"""
        CREATE TRIGGER trg_codex_accounting_thread_del
        AFTER DELETE ON codex_conversation_threads
        WHEN EXISTS ({old_thread_paths})
        BEGIN
            {bump}
            INSERT OR IGNORE INTO codex_accounting_change_log
                (mutation_seq, change_kind, source_root_key, source_path)
            SELECT CAST(meta.value AS INTEGER), 'path', paths.source_root_key,
                   paths.source_path
              FROM ({old_thread_paths}) AS paths
              JOIN cache_meta AS meta
                ON meta.key='codex_accounting_mutation_seq';
        END
        """,
        "DROP TRIGGER IF EXISTS trg_codex_accounting_thread_upd",
        f"""
        CREATE TRIGGER trg_codex_accounting_thread_upd
        AFTER UPDATE OF conversation_key, source_root_key, native_thread_id,
                        cwd, git_json, last_seen_utc
          ON codex_conversation_threads
        WHEN ({thread_changed})
         AND (EXISTS ({old_thread_paths}) OR EXISTS ({new_thread_paths}))
        BEGIN
            {bump}
            INSERT OR IGNORE INTO codex_accounting_change_log
                (mutation_seq, change_kind, source_root_key, source_path)
            SELECT CAST(meta.value AS INTEGER), 'path', paths.source_root_key,
                   paths.source_path
              FROM ({old_thread_paths}) AS paths
              JOIN cache_meta AS meta
                ON meta.key='codex_accounting_mutation_seq'
            UNION
            SELECT CAST(meta.value AS INTEGER), 'path', paths.source_root_key,
                   paths.source_path
              FROM ({new_thread_paths}) AS paths
              JOIN cache_meta AS meta
                ON meta.key='codex_accounting_mutation_seq';
        END
        """,
        "DROP TRIGGER IF EXISTS trg_codex_accounting_file_ins",
        f"""
        CREATE TRIGGER trg_codex_accounting_file_ins
        AFTER INSERT ON codex_session_files
        WHEN EXISTS ({new_file_entries})
        BEGIN
            {bump}
            INSERT OR IGNORE INTO codex_accounting_change_log
                (mutation_seq, change_kind, source_root_key, source_path)
            SELECT CAST(value AS INTEGER), 'path',
                   COALESCE(NEW.source_root_key, ''), NEW.path
              FROM cache_meta
             WHERE key='codex_accounting_mutation_seq';
        END
        """,
        "DROP TRIGGER IF EXISTS trg_codex_accounting_file_del",
        f"""
        CREATE TRIGGER trg_codex_accounting_file_del
        AFTER DELETE ON codex_session_files
        WHEN EXISTS ({old_file_entries})
        BEGIN
            {bump}
            INSERT OR IGNORE INTO codex_accounting_change_log
                (mutation_seq, change_kind, source_root_key, source_path)
            SELECT CAST(value AS INTEGER), 'path',
                   COALESCE(OLD.source_root_key, ''), OLD.path
              FROM cache_meta
             WHERE key='codex_accounting_mutation_seq';
        END
        """,
        "DROP TRIGGER IF EXISTS trg_codex_accounting_file_upd",
        f"""
        CREATE TRIGGER trg_codex_accounting_file_upd
        AFTER UPDATE OF path, source_root_key, last_native_thread_id
          ON codex_session_files
        WHEN ({file_changed})
         AND (EXISTS ({old_file_entries}) OR EXISTS ({new_file_entries}))
        BEGIN
            {bump}
            INSERT OR IGNORE INTO codex_accounting_change_log
                (mutation_seq, change_kind, source_root_key, source_path)
            SELECT CAST(meta.value AS INTEGER), 'path',
                   COALESCE(OLD.source_root_key, ''), OLD.path
              FROM cache_meta AS meta
             WHERE meta.key='codex_accounting_mutation_seq'
               AND EXISTS ({old_file_entries})
            UNION
            SELECT CAST(meta.value AS INTEGER), 'path',
                   COALESCE(NEW.source_root_key, ''), NEW.path
              FROM cache_meta AS meta
             WHERE meta.key='codex_accounting_mutation_seq'
               AND EXISTS ({new_file_entries});
        END
        """,
    )


def _apply_codex_accounting_change_ledger(conn: sqlite3.Connection) -> None:
    """Install #582's accounting ledger on every schema delivery path."""
    entry_cols = {
        str(row[1]) for row in conn.execute(
            "PRAGMA table_info(codex_session_entries)")
    }
    file_cols = {
        str(row[1]) for row in conn.execute(
            "PRAGMA table_info(codex_session_files)")
    }
    if (
        not set(_CODEX_ACCOUNTING_SEMANTIC_COLUMNS) <= entry_cols
        or not {"path", "source_root_key", "last_native_thread_id"} <= file_cols
    ):
        return
    for statement in _codex_accounting_ledger_ddl():
        conn.execute(statement)


# ── #927 (#981 Part B): the retained-identity inventory (spec §4.2 B1) ───────
#
# The pre-walk prune inventory used to read every retained Codex source
# identity from four history-sized families on every hook (13.2-13.5 s cold on
# the measured store). This table holds each distinct ``(source_path,
# source_root_key)`` those families have carried, maintained by INSERT and
# identity-UPDATE triggers in the same transaction as the write. There are no
# DELETE triggers: deletion owners reconcile the table themselves, and every
# other deletion leaves a SUPERSET, which the planner confirms with indexed
# existence probes before an identity becomes protection evidence.
#
# A NULL root is distinct from every non-NULL root, and ``''`` from NULL, so
# the uniqueness is an expression index rather than a plain UNIQUE. Each
# trigger body inserts only when the identity is absent: an outer
# statement's conflict policy propagates into trigger-body INSERTs (the #582
# ledger note above), so the ``NOT EXISTS`` keeps a conflict from ever being
# raised whatever that policy is.
#
# ``cache_meta.codex_identity_inventory`` is ``ready`` or
# ``bootstrap:<family>:<last_rowid>``; any other value reads as
# ``bootstrap:files:0``. Only ``ready`` lets the planner read the table.

CODEX_IDENTITY_INVENTORY_KEY = "codex_identity_inventory"
CODEX_IDENTITY_INVENTORY_READY = "ready"
#: The bootstrap's fixed family order, each with its rowid source query.
CODEX_IDENTITY_INVENTORY_FAMILIES: "tuple[tuple[str, str, str, str], ...]" = (
    # (state token, table, path column, extra WHERE)
    ("files", "codex_session_files", "path", ""),
    ("entries", "codex_session_entries", "source_path", ""),
    ("quota", "quota_window_snapshots", "source_path", " AND source = 'codex'"),
    ("threads", "codex_conversation_threads", "source_path", ""),
)

_CODEX_RETAINED_IDENTITY_OBJECTS = (
    ("table", "codex_retained_identities"),
    ("index", "idx_codex_retained_identities_key"),
    ("trigger", "trg_codex_identity_files_ins"),
    ("trigger", "trg_codex_identity_files_upd"),
    ("trigger", "trg_codex_identity_entries_ins"),
    ("trigger", "trg_codex_identity_entries_upd"),
    ("trigger", "trg_codex_identity_quota_ins"),
    ("trigger", "trg_codex_identity_quota_upd"),
    ("trigger", "trg_codex_identity_threads_ins"),
    ("trigger", "trg_codex_identity_threads_upd"),
)


def _codex_retained_identity_ddl() -> "tuple[str, ...]":
    def add(path: str) -> str:
        return f"""
            INSERT OR IGNORE INTO codex_retained_identities
                (source_path, source_root_key)
            SELECT NEW.{path}, NEW.source_root_key
             WHERE NOT EXISTS (
                SELECT 1 FROM codex_retained_identities
                 WHERE source_path = NEW.{path}
                   AND IFNULL(source_root_key, char(0))
                       = IFNULL(NEW.source_root_key, char(0))
             );
        """
    files, entries = add("path"), add("source_path")
    return (
        """
        CREATE TABLE IF NOT EXISTS codex_retained_identities (
            source_path     TEXT NOT NULL,
            source_root_key TEXT
        )
        """,
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_codex_retained_identities_key "
        "ON codex_retained_identities"
        "(source_path, IFNULL(source_root_key, char(0)))",
        "DROP TRIGGER IF EXISTS trg_codex_identity_files_ins",
        f"""
        CREATE TRIGGER trg_codex_identity_files_ins
        AFTER INSERT ON codex_session_files
        BEGIN {files} END
        """,
        "DROP TRIGGER IF EXISTS trg_codex_identity_files_upd",
        f"""
        CREATE TRIGGER trg_codex_identity_files_upd
        AFTER UPDATE OF path, source_root_key ON codex_session_files
        BEGIN {files} END
        """,
        "DROP TRIGGER IF EXISTS trg_codex_identity_entries_ins",
        f"""
        CREATE TRIGGER trg_codex_identity_entries_ins
        AFTER INSERT ON codex_session_entries
        BEGIN {entries} END
        """,
        "DROP TRIGGER IF EXISTS trg_codex_identity_entries_upd",
        f"""
        CREATE TRIGGER trg_codex_identity_entries_upd
        AFTER UPDATE OF source_path, source_root_key ON codex_session_entries
        BEGIN {entries} END
        """,
        "DROP TRIGGER IF EXISTS trg_codex_identity_quota_ins",
        f"""
        CREATE TRIGGER trg_codex_identity_quota_ins
        AFTER INSERT ON quota_window_snapshots
        WHEN NEW.source = 'codex'
        BEGIN {entries} END
        """,
        "DROP TRIGGER IF EXISTS trg_codex_identity_quota_upd",
        f"""
        CREATE TRIGGER trg_codex_identity_quota_upd
        AFTER UPDATE OF source, source_path, source_root_key
          ON quota_window_snapshots
        WHEN NEW.source = 'codex'
        BEGIN {entries} END
        """,
        "DROP TRIGGER IF EXISTS trg_codex_identity_threads_ins",
        f"""
        CREATE TRIGGER trg_codex_identity_threads_ins
        AFTER INSERT ON codex_conversation_threads
        BEGIN {entries} END
        """,
        "DROP TRIGGER IF EXISTS trg_codex_identity_threads_upd",
        f"""
        CREATE TRIGGER trg_codex_identity_threads_upd
        AFTER UPDATE OF source_path, source_root_key
          ON codex_conversation_threads
        BEGIN {entries} END
        """,
    )


def _codex_identity_families_empty(conn: sqlite3.Connection) -> bool:
    """True when none of the four families holds a Codex row (O(1) each)."""
    return not any(
        conn.execute(
            f"SELECT 1 FROM {table} WHERE 1{extra} LIMIT 1").fetchone()
        for _token, table, _path, extra in CODEX_IDENTITY_INVENTORY_FAMILIES
    )


def _apply_codex_retained_identity_inventory(conn: sqlite3.Connection) -> None:
    """Install the retained-identity inventory on every delivery path (B1).

    Shared by ``_apply_cache_schema`` and migration 051 so fresh and upgraded
    stores converge. Atomic like the #901 latest summary: the table, its
    index, the eight triggers and the state key commit together, as a
    savepoint inside the caller's transaction or as an IMMEDIATE transaction
    of their own. Triggers come first, so no write can land between the
    state decision and the maintenance that keeps it true.

    The state key is decided only when any of the ten objects was missing
    before this call (a store carrying all ten has been maintained since they
    were created, so its recorded state stands): ``ready`` when the four
    families hold no Codex row, else ``bootstrap:files:0`` for the off-hook
    backfill. A history scan never runs here. Guarded on the identity columns,
    which a legacy-shape cache whose schema apply returned early can lack.
    """
    def _columns(table: str) -> "set[str]":
        return {
            str(row[0]) for row in conn.execute(
                "SELECT name FROM pragma_table_info(?)", (table,))
        }

    if not (
        {"path", "source_root_key"} <= _columns("codex_session_files")
        and {"source_path", "source_root_key"} <= _columns(
            "codex_session_entries")
        and {"source", "source_path", "source_root_key"} <= _columns(
            "quota_window_snapshots")
        and {"source_path", "source_root_key"} <= _columns(
            "codex_conversation_threads")
    ):
        return
    own_transaction = not conn.in_transaction
    conn.execute(
        "BEGIN IMMEDIATE" if own_transaction
        else "SAVEPOINT codex_retained_identity_apply")
    try:
        present = {
            (str(row[0]), str(row[1])) for row in conn.execute(
                "SELECT type, name FROM sqlite_master "
                "WHERE type IN ('table', 'index', 'trigger')")
        }
        complete = all(
            item in present for item in _CODEX_RETAINED_IDENTITY_OBJECTS)
        for statement in _codex_retained_identity_ddl():
            conn.execute(statement)
        if not complete:
            state = (
                CODEX_IDENTITY_INVENTORY_READY
                if _codex_identity_families_empty(conn)
                else "bootstrap:files:0")
            conn.execute(
                "INSERT INTO cache_meta(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (CODEX_IDENTITY_INVENTORY_KEY, state))
    except BaseException:
        if own_transaction:
            conn.rollback()
        else:
            conn.execute("ROLLBACK TO codex_retained_identity_apply")
            conn.execute("RELEASE codex_retained_identity_apply")
        raise
    if own_transaction:
        conn.commit()
    else:
        conn.execute("RELEASE codex_retained_identity_apply")


# ── #901 W1: the maintained raw-partition maxima (spec §5.1, T1) ─────────────
#
# `load_codex_quota_observations(latest_per_identity=True)` computed
# `MAX(unixepoch(captured_at_utc)) OVER (PARTITION BY <nine raw columns>)` across
# every retained Codex quota row on every doctor refresh; on the measured store
# that sorted 565K rows through ~1.1 GB of temp files per call (spec §1.2). The
# table below holds exactly that window's per-partition maximum, maintained by
# triggers in the same transaction as every mutation, so the latest read becomes
# a scan of ~10^3 summary rows plus one index seek per partition for the rows
# tied at its maximum second (tests/test_901_partition_latest_maintenance.py
# holds it to the frozen window query after every writer class).
#
# Keys are `quote(<raw column>)`: NOT NULL, collision-free across NULL, '' and
# storage classes, and equal exactly when the window's PARTITION BY puts two
# rows in one partition (no collation on these columns; TEXT affinity stores
# numbers as text and INTEGER affinity integral reals as integers, so value
# equality and quote() equality coincide). The key columns are declared BLOB on
# purpose: a TEXT key column gives `quote(q.col) = s.key` TEXT comparison
# affinity, and SQLite then refuses the expression index (measured: the tie
# fetch fell back to walking the whole `source` autoindex). The seek index leads
# with `source` for the same measured reason.
#
# The triggers use built-in functions only (quote, trim, coalesce, unixepoch),
# so an older binary that opens the store keeps them firing. They never upsert:
# an outer statement's conflict policy propagates into trigger-body statements,
# so every repair is a DELETE followed by an INSERT that cannot conflict. A
# REPLACE against the snapshots table would delete rows without firing the
# delete trigger (recursive_triggers is off); no writer issues one, and
# test_no_writer_replaces_quota_rows fails if one appears.
#
# `unixepoch()` in an index expression throws on the literal 'now', so the seek
# index refuses a Codex row whose capture is 'now' — the same property
# idx_qws_physical_group already has for the reset. Ingest writes only
# `_utc_iso` instants.

#: Must equal `_cctally_quota._CODEX_QUOTA_REQUIRED_TEXT` (#500: the loader and
#: every population derived for it agree on one required-text set);
#: tests/test_901_partition_latest_maintenance.py pins the equality.
_CODEX_QUOTA_LATEST_REQUIRED_TEXT = (
    "source", "source_root_key", "source_path", "captured_at_utc",
    "observed_slot", "logical_limit_key", "resets_at_utc",
)

#: (summary key column, raw column; None means the coalesced reset anchor), in
#: the window query's PARTITION BY order.
_CODEX_QUOTA_LATEST_KEYS = (
    ("k_source_root_key", "source_root_key"),
    ("k_logical_limit_key", "logical_limit_key"),
    ("k_observed_slot", "observed_slot"),
    ("k_window_minutes", "window_minutes"),
    ("k_limit_id", "limit_id"),
    ("k_limit_name", "limit_name"),
    ("k_observed_model", "observed_model"),
    ("k_account_key", "account_key"),
    ("k_reset_anchor", None),
)
_CODEX_QUOTA_LATEST_KEY_COLUMNS = tuple(
    key for key, _column in _CODEX_QUOTA_LATEST_KEYS)

#: Every column a partition key or a validity predicate reads.
_CODEX_QUOTA_LATEST_UPDATE_OF = (
    "source", "source_root_key", "source_path", "captured_at_utc",
    "observed_slot", "logical_limit_key", "resets_at_utc",
    "canonical_resets_at_utc", "window_minutes", "limit_id", "limit_name",
    "observed_model", "account_key",
)

#: The five objects whose joint presence means the summary has been maintained
#: since it was bootstrapped. The reader uses it only when all five exist.
_CODEX_QUOTA_LATEST_OBJECTS = (
    ("table", "codex_quota_partition_latest"),
    ("index", "idx_qws_partition_capture"),
    ("trigger", "trg_qws_latest_ins"),
    ("trigger", "trg_qws_latest_del"),
    ("trigger", "trg_qws_latest_upd"),
)


def _codex_quota_latest_raw(column, prefix: str) -> str:
    if column is None:
        return (f"COALESCE({prefix}canonical_resets_at_utc, "
                f"{prefix}resets_at_utc)")
    return f"{prefix}{column}"


def _codex_quota_latest_validity_sql(prefix: str = "") -> str:
    """The loader's SQL-statable validity predicates, for one row image."""
    terms = [f"{prefix}source='codex'", f"{prefix}source_root_key IS NOT NULL"]
    terms += [f"trim(coalesce({prefix}{column}, '')) <> ''"
              for column in _CODEX_QUOTA_LATEST_REQUIRED_TEXT]
    terms += [f"unixepoch({prefix}captured_at_utc) IS NOT NULL",
              f"unixepoch({prefix}resets_at_utc) IS NOT NULL"]
    return " AND ".join(terms)


def _codex_quota_latest_key_exprs(prefix: str = "") -> "tuple[str, ...]":
    return tuple(
        f"quote({_codex_quota_latest_raw(column, prefix)})"
        for _key, column in _CODEX_QUOTA_LATEST_KEYS)


def _codex_quota_latest_summary_match(image: str) -> str:
    return " AND ".join(
        f"{key} = {expr}" for key, expr in zip(
            _CODEX_QUOTA_LATEST_KEY_COLUMNS,
            _codex_quota_latest_key_exprs(f"{image}.")))


def _codex_quota_latest_base_match(image: str) -> str:
    return " AND ".join(
        f"{base} = {expr}" for base, expr in zip(
            _codex_quota_latest_key_exprs(""),
            _codex_quota_latest_key_exprs(f"{image}.")))


def _codex_quota_latest_recompute_sql(image: str, *, only_if_absent: bool) -> str:
    """Re-derive one partition's maximum through bounded index probes.

    #971 spec D2: the maximum is a SCALAR subquery, which SQLite answers with
    the min/max short-circuit on idx_qws_partition_capture; the earlier
    FROM-subquery form filtered on ``latest IS NOT NULL`` read the whole
    partition instead. With ``only_if_absent`` the CASE evaluates the
    aggregate only when no summary row survives, which for a deleted
    non-latest row is never.
    """
    aggregate = (
        "(SELECT MAX(unixepoch(captured_at_utc)) FROM quota_window_snapshots"
        f" WHERE {_codex_quota_latest_validity_sql('')}"
        f" AND {_codex_quota_latest_base_match(image)})"
    )
    latest = (
        "CASE WHEN EXISTS (SELECT 1 FROM codex_quota_partition_latest"
        f" WHERE {_codex_quota_latest_summary_match(image)})"
        f" THEN NULL ELSE {aggregate} END"
        if only_if_absent else aggregate
    )
    return (
        "INSERT INTO codex_quota_partition_latest ("
        + ", ".join(_CODEX_QUOTA_LATEST_KEY_COLUMNS)
        + ", latest_capture_epoch)"
        f" SELECT {', '.join(_codex_quota_latest_key_exprs(image + '.'))},"
        f" latest FROM (SELECT {latest} AS latest)"
        " WHERE latest IS NOT NULL"
    )


def _codex_quota_latest_bootstrap_select() -> str:
    """Every valid raw partition's maximum second, streamed off the seek index."""
    keys = ", ".join(_codex_quota_latest_key_exprs(""))
    return (
        f"SELECT {keys}, MAX(unixepoch(captured_at_utc))"
        " FROM quota_window_snapshots INDEXED BY idx_qws_partition_capture"
        f" WHERE {_codex_quota_latest_validity_sql('')}"
        f" GROUP BY source, {keys}"
    )


def _codex_quota_latest_bootstrap_sql() -> str:
    return (
        "INSERT INTO codex_quota_partition_latest ("
        + ", ".join(_CODEX_QUOTA_LATEST_KEY_COLUMNS)
        + ", latest_capture_epoch) "
        + _codex_quota_latest_bootstrap_select()
    )


def _codex_quota_latest_ddl() -> "tuple[str, ...]":
    """DDL for the summary, its seek index and its three triggers.

    The triggers are dropped and re-created on every apply, like the change
    ledger's, so a definition change never leaves an older body behind; the
    table keeps IF NOT EXISTS and its rows survive.
    """
    columns = ",\n".join(
        f"            {key} BLOB NOT NULL"
        for key in _CODEX_QUOTA_LATEST_KEY_COLUMNS)
    keys = ", ".join(_CODEX_QUOTA_LATEST_KEY_COLUMNS)
    index_columns = ", ".join((
        "source", *_codex_quota_latest_key_exprs(""),
        "unixepoch(captured_at_utc)"))
    insert_new = (
        f"INSERT INTO codex_quota_partition_latest ({keys}, latest_capture_epoch)"
        f" SELECT {', '.join(_codex_quota_latest_key_exprs('NEW.'))},"
        " unixepoch(NEW.captured_at_utc)"
        " WHERE NOT EXISTS (SELECT 1 FROM codex_quota_partition_latest"
        f" WHERE {_codex_quota_latest_summary_match('NEW')})"
    )
    return (
        "CREATE TABLE IF NOT EXISTS codex_quota_partition_latest (\n"
        f"{columns},\n"
        "            latest_capture_epoch BLOB NOT NULL,\n"
        f"            PRIMARY KEY ({keys})\n"
        "        ) WITHOUT ROWID",
        "CREATE INDEX IF NOT EXISTS idx_qws_partition_capture "
        f"ON quota_window_snapshots({index_columns}) "
        f"WHERE {_codex_quota_latest_validity_sql('')}",
        "DROP TRIGGER IF EXISTS trg_qws_latest_ins",
        "CREATE TRIGGER trg_qws_latest_ins\n"
        "        AFTER INSERT ON quota_window_snapshots\n"
        f"        WHEN {_codex_quota_latest_validity_sql('NEW.')}\n"
        "        BEGIN\n"
        "            DELETE FROM codex_quota_partition_latest"
        f" WHERE {_codex_quota_latest_summary_match('NEW')}"
        " AND latest_capture_epoch < unixepoch(NEW.captured_at_utc);\n"
        f"            {insert_new};\n"
        "        END",
        "DROP TRIGGER IF EXISTS trg_qws_latest_del",
        "CREATE TRIGGER trg_qws_latest_del\n"
        "        AFTER DELETE ON quota_window_snapshots\n"
        f"        WHEN {_codex_quota_latest_validity_sql('OLD.')}\n"
        "        BEGIN\n"
        "            DELETE FROM codex_quota_partition_latest"
        f" WHERE {_codex_quota_latest_summary_match('OLD')}"
        " AND latest_capture_epoch = unixepoch(OLD.captured_at_utc);\n"
        "            "
        f"{_codex_quota_latest_recompute_sql('OLD', only_if_absent=True)};\n"
        "        END",
        "DROP TRIGGER IF EXISTS trg_qws_latest_upd",
        "CREATE TRIGGER trg_qws_latest_upd\n"
        f"        AFTER UPDATE OF {', '.join(_CODEX_QUOTA_LATEST_UPDATE_OF)}"
        " ON quota_window_snapshots\n"
        "        WHEN OLD.source = 'codex' OR NEW.source = 'codex'\n"
        "        BEGIN\n"
        "            DELETE FROM codex_quota_partition_latest"
        f" WHERE {_codex_quota_latest_summary_match('OLD')};\n"
        "            "
        f"{_codex_quota_latest_recompute_sql('OLD', only_if_absent=False)};\n"
        "            DELETE FROM codex_quota_partition_latest"
        f" WHERE {_codex_quota_latest_summary_match('NEW')};\n"
        "            "
        f"{_codex_quota_latest_recompute_sql('NEW', only_if_absent=False)};\n"
        "        END",
    )


def _apply_codex_quota_latest_summary(
    conn: sqlite3.Connection, *, rebootstrap: bool = False,
) -> None:
    """Install the latest-capture summary and keep it equal to the physical rows.

    Atomic: the table, its seek index, the three triggers and, when needed, the
    bootstrap commit together — as a savepoint inside the caller's open
    transaction, or as an IMMEDIATE transaction of their own. The bootstrap runs
    when any of the five objects was missing before this call (so a store that
    carries all five has been maintained by the triggers since they were
    created) or when ``rebootstrap`` asks for it, which migration 047 always
    does, so a re-upgrade after an older binary trimmed its marker re-derives
    the summary from the physical rows.

    Guarded on the three columns the partition reads: a legacy-shape cache whose
    schema apply took the FTS early-return before they existed keeps the
    window-query fallback, which is correct, just not spill-free.
    """
    columns = {
        str(row[1]) for row in conn.execute(
            "PRAGMA table_info(quota_window_snapshots)")
    }
    if not {"canonical_resets_at_utc", "observed_model", "account_key"} <= columns:
        return
    own_transaction = not conn.in_transaction
    conn.execute(
        "BEGIN IMMEDIATE" if own_transaction
        else "SAVEPOINT codex_quota_latest_apply")
    try:
        present = {
            (str(row[0]), str(row[1])) for row in conn.execute(
                "SELECT type, name FROM sqlite_master "
                "WHERE type IN ('table', 'index', 'trigger')")
        }
        complete = all(item in present for item in _CODEX_QUOTA_LATEST_OBJECTS)
        for statement in _codex_quota_latest_ddl():
            conn.execute(statement)
        if rebootstrap or not complete:
            conn.execute("DELETE FROM codex_quota_partition_latest")
            conn.execute(_codex_quota_latest_bootstrap_sql())
    except BaseException:
        if own_transaction:
            conn.rollback()
        else:
            conn.execute("ROLLBACK TO codex_quota_latest_apply")
            conn.execute("RELEASE codex_quota_latest_apply")
        raise
    if own_transaction:
        conn.commit()
    else:
        conn.execute("RELEASE codex_quota_latest_apply")


# ── #1033 §5.1: the exact reset-anchor evidence summary ─────────────────────
#
# `CodexResetAnchorResolver._components_for` seeded every anchor group by
# reading the group's whole quota history (328,727 rows for the measured weekly
# group) on every appended Codex hook, twice (walk and journal applier). The
# components depend only on each distinct raw reset's minimum order key and the
# row count, so this table holds exactly that per in-scope
# (root, slot, limit key, raw reset) bucket: `row_count`, the lexicographic
# minimum `(source_path, line_offset, id)` (never independently minimized
# columns) and `stale`. A stale row's stored minimum is the deleted minimum, a
# strict lower bound of every survivor; the seed never reads a stale group and
# the drain's repair unit re-derives it.
#
# Membership is `source = 'codex' AND observed_slot IS NOT NULL`; the raw TEXT
# spelling is the key and the seed folds spellings and skips unparseable raws.
#
# The triggers use built-in functions only, so a head-52 binary opening this
# store keeps them firing, and they never upsert (an outer INSERT OR IGNORE
# propagates its conflict policy into trigger bodies): an UPDATE, then an
# INSERT ... WHERE NOT EXISTS. Insert and delete maintenance runs only while
# the state is `ready`; every statement is a primary-key operation, and the
# delete trigger never searches quota_window_snapshots for a replacement
# minimum (#971). An insert whose (source_path, line_offset) is at or below a
# stale minimum's is the exact minimum (that pair is unique within a bucket),
# so a heal's same-line reinsert clears the staleness its delete caused. An
# UPDATE of any key or order column flips the state to `bootstrap` and
# advances the generation, which the drain's publication token reads (the
# change ledger excludes `id`). A REPLACE against the snapshots table would
# delete without firing the delete trigger; test_no_writer_replaces_quota_rows
# refuses one.

CODEX_RESET_ANCHOR_EVIDENCE_STATE_KEY = "codex_reset_anchor_evidence"
CODEX_RESET_ANCHOR_EVIDENCE_GENERATION_KEY = (
    "codex_reset_anchor_evidence_generation")
CODEX_RESET_ANCHOR_EVIDENCE_READY = "ready"
CODEX_RESET_ANCHOR_EVIDENCE_BOOTSTRAP = "bootstrap"
CODEX_RESET_ANCHOR_EVIDENCE_TABLE = "codex_reset_anchor_evidence"

#: The five objects whose joint presence (with a valid state) means the summary
#: has been maintained since it was last published.
CODEX_RESET_ANCHOR_EVIDENCE_OBJECTS = (
    ("table", "codex_reset_anchor_evidence"),
    ("index", "idx_codex_reset_anchor_evidence_stale"),
    ("trigger", "trg_qws_anchor_evidence_ins"),
    ("trigger", "trg_qws_anchor_evidence_del"),
    ("trigger", "trg_qws_anchor_evidence_upd"),
)

#: Every key or order column; an UPDATE of any of them invalidates readiness.
_CODEX_RESET_ANCHOR_EVIDENCE_UPDATE_OF = (
    "source", "source_root_key", "observed_slot", "logical_limit_key",
    "resets_at_utc", "source_path", "line_offset", "id",
)


def _codex_reset_anchor_evidence_ddl() -> "tuple[str, ...]":
    """DDL for the summary, its stale index and its three triggers.

    Triggers are dropped and re-created on every apply, like the latest
    summary's, so a definition change never leaves an older body behind; the
    table keeps IF NOT EXISTS and its rows survive.
    """
    state = CODEX_RESET_ANCHOR_EVIDENCE_STATE_KEY
    generation = CODEX_RESET_ANCHOR_EVIDENCE_GENERATION_KEY
    ready = (f"(SELECT value FROM cache_meta WHERE key = '{state}')"
             f" = '{CODEX_RESET_ANCHOR_EVIDENCE_READY}'")

    def bucket(image: str) -> str:
        return (f"source_root_key = {image}.source_root_key"
                f" AND observed_slot = {image}.observed_slot"
                f" AND logical_limit_key = {image}.logical_limit_key"
                f" AND resets_at_utc = {image}.resets_at_utc")

    def in_scope(image: str) -> str:
        return (f"{image}.source = 'codex'"
                f" AND {image}.observed_slot IS NOT NULL")

    takes = (
        "((stale = 0 AND (NEW.source_path, NEW.line_offset, NEW.id)"
        " < (min_source_path, min_line_offset, min_id))"
        " OR (stale = 1 AND (NEW.source_path, NEW.line_offset)"
        " <= (min_source_path, min_line_offset)))")
    differs = " OR ".join(
        f"OLD.{column} IS NOT NEW.{column}"
        for column in _CODEX_RESET_ANCHOR_EVIDENCE_UPDATE_OF)
    return (
        "CREATE TABLE IF NOT EXISTS codex_reset_anchor_evidence (\n"
        "            source_root_key   TEXT    NOT NULL,\n"
        "            observed_slot     TEXT    NOT NULL,\n"
        "            logical_limit_key TEXT    NOT NULL,\n"
        "            resets_at_utc     TEXT    NOT NULL,\n"
        "            row_count         INTEGER NOT NULL CHECK (row_count > 0),\n"
        "            min_source_path   TEXT    NOT NULL,\n"
        "            min_line_offset   INTEGER NOT NULL,\n"
        "            min_id            INTEGER NOT NULL,\n"
        "            stale             INTEGER NOT NULL DEFAULT 0"
        " CHECK (stale IN (0, 1)),\n"
        "            PRIMARY KEY (source_root_key, observed_slot,"
        " logical_limit_key, resets_at_utc)\n"
        "        ) WITHOUT ROWID",
        "CREATE INDEX IF NOT EXISTS idx_codex_reset_anchor_evidence_stale"
        " ON codex_reset_anchor_evidence"
        " (source_root_key, observed_slot, logical_limit_key)"
        " WHERE stale = 1",
        "DROP TRIGGER IF EXISTS trg_qws_anchor_evidence_ins",
        "CREATE TRIGGER trg_qws_anchor_evidence_ins\n"
        "        AFTER INSERT ON quota_window_snapshots\n"
        f"        WHEN {in_scope('NEW')} AND {ready}\n"
        "        BEGIN\n"
        "            UPDATE codex_reset_anchor_evidence"
        " SET row_count = row_count + 1,"
        f" min_source_path = CASE WHEN {takes} THEN NEW.source_path"
        " ELSE min_source_path END,"
        f" min_line_offset = CASE WHEN {takes} THEN NEW.line_offset"
        " ELSE min_line_offset END,"
        f" min_id = CASE WHEN {takes} THEN NEW.id ELSE min_id END,"
        f" stale = CASE WHEN {takes} THEN 0 ELSE stale END"
        f" WHERE {bucket('NEW')};\n"
        "            INSERT INTO codex_reset_anchor_evidence"
        " (source_root_key, observed_slot, logical_limit_key, resets_at_utc,"
        " row_count, min_source_path, min_line_offset, min_id, stale)"
        " SELECT NEW.source_root_key, NEW.observed_slot,"
        " NEW.logical_limit_key, NEW.resets_at_utc, 1, NEW.source_path,"
        " NEW.line_offset, NEW.id, 0"
        " WHERE NOT EXISTS (SELECT 1 FROM codex_reset_anchor_evidence"
        f" WHERE {bucket('NEW')});\n"
        "        END",
        "DROP TRIGGER IF EXISTS trg_qws_anchor_evidence_del",
        "CREATE TRIGGER trg_qws_anchor_evidence_del\n"
        "        AFTER DELETE ON quota_window_snapshots\n"
        f"        WHEN {in_scope('OLD')} AND {ready}\n"
        "        BEGIN\n"
        "            UPDATE cache_meta"
        f" SET value = '{CODEX_RESET_ANCHOR_EVIDENCE_BOOTSTRAP}'"
        f" WHERE key = '{state}'"
        " AND NOT EXISTS (SELECT 1 FROM codex_reset_anchor_evidence"
        f" WHERE {bucket('OLD')});\n"
        "            DELETE FROM codex_reset_anchor_evidence"
        f" WHERE {bucket('OLD')} AND row_count = 1;\n"
        "            UPDATE codex_reset_anchor_evidence"
        " SET row_count = row_count - 1,"
        " stale = CASE WHEN (min_source_path, min_line_offset, min_id)"
        " = (OLD.source_path, OLD.line_offset, OLD.id) THEN 1 ELSE stale END"
        f" WHERE {bucket('OLD')};\n"
        "        END",
        "DROP TRIGGER IF EXISTS trg_qws_anchor_evidence_upd",
        "CREATE TRIGGER trg_qws_anchor_evidence_upd\n"
        "        AFTER UPDATE OF "
        f"{', '.join(_CODEX_RESET_ANCHOR_EVIDENCE_UPDATE_OF)}"
        " ON quota_window_snapshots\n"
        f"        WHEN (({in_scope('OLD')}) OR ({in_scope('NEW')}))"
        f" AND ({differs})\n"
        "        BEGIN\n"
        "            UPDATE cache_meta"
        " SET value = CAST(CAST(value AS INTEGER) + 1 AS TEXT)"
        f" WHERE key = '{generation}';\n"
        "            INSERT INTO cache_meta (key, value)"
        f" SELECT '{generation}', '1' WHERE NOT EXISTS"
        f" (SELECT 1 FROM cache_meta WHERE key = '{generation}');\n"
        "            UPDATE cache_meta"
        f" SET value = '{CODEX_RESET_ANCHOR_EVIDENCE_BOOTSTRAP}'"
        f" WHERE key = '{state}'"
        f" AND value = '{CODEX_RESET_ANCHOR_EVIDENCE_READY}';\n"
        "        END",
    )


def _advance_codex_reset_anchor_evidence_generation(
    conn: sqlite3.Connection,
) -> None:
    """Advance (or initialize) the invalidation generation in the caller's
    transaction. A malformed stored value restarts from it parsed as 0."""
    row = conn.execute(
        "SELECT value FROM cache_meta WHERE key = ?",
        (CODEX_RESET_ANCHOR_EVIDENCE_GENERATION_KEY,)).fetchone()
    try:
        current = int(row[0]) if row is not None else 0
    except (TypeError, ValueError):
        current = 0
    conn.execute(
        "INSERT INTO cache_meta(key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (CODEX_RESET_ANCHOR_EVIDENCE_GENERATION_KEY, str(current + 1)))


def _set_codex_reset_anchor_evidence_state(
    conn: sqlite3.Connection, state: str,
) -> None:
    conn.execute(
        "INSERT INTO cache_meta(key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (CODEX_RESET_ANCHOR_EVIDENCE_STATE_KEY, state))


def _apply_codex_reset_anchor_evidence(conn: sqlite3.Connection) -> None:
    """Install the reset-anchor evidence summary on every delivery path.

    Shared by ``_apply_cache_schema`` and migration 053 so fresh and upgraded
    stores converge. Atomic like ``_apply_codex_retained_identity_inventory``:
    the table, its stale index, the three triggers and the state commit
    together, as a savepoint inside the caller's transaction or as an
    IMMEDIATE transaction of their own.

    The state is decided only when any of the five objects was missing before
    this call, or the state key is missing or malformed: every summary row is
    deleted, the generation advances and the state becomes ``ready`` when no
    in-scope Codex quota row exists, else ``bootstrap`` for the drain's
    off-hook bootstrap unit. A store carrying all five objects and a valid
    state has been maintained since they were created, so its recorded state
    stands (a markerless retry changes nothing). A history scan never runs
    here: the population check is one LIMIT 1 probe. Guarded on the columns
    the triggers read, which a legacy-shape cache whose schema apply returned
    early can lack, and on ``cache_meta``.
    """
    columns = {
        str(row[0]) for row in conn.execute(
            "SELECT name FROM pragma_table_info('quota_window_snapshots')")
    }
    if not ({"id", *_CODEX_RESET_ANCHOR_EVIDENCE_UPDATE_OF} <= columns
            and _table_exists(conn, "cache_meta")):
        return
    own_transaction = not conn.in_transaction
    conn.execute(
        "BEGIN IMMEDIATE" if own_transaction
        else "SAVEPOINT codex_reset_anchor_evidence_apply")
    try:
        present = {
            (str(row[0]), str(row[1])) for row in conn.execute(
                "SELECT type, name FROM sqlite_master "
                "WHERE type IN ('table', 'index', 'trigger')")
        }
        complete = all(
            item in present for item in CODEX_RESET_ANCHOR_EVIDENCE_OBJECTS)
        state_row = conn.execute(
            "SELECT value FROM cache_meta WHERE key = ?",
            (CODEX_RESET_ANCHOR_EVIDENCE_STATE_KEY,)).fetchone()
        valid_state = state_row is not None and state_row[0] in (
            CODEX_RESET_ANCHOR_EVIDENCE_READY,
            CODEX_RESET_ANCHOR_EVIDENCE_BOOTSTRAP)
        for statement in _codex_reset_anchor_evidence_ddl():
            conn.execute(statement)
        if not (complete and valid_state):
            conn.execute("DELETE FROM codex_reset_anchor_evidence")
            _advance_codex_reset_anchor_evidence_generation(conn)
            populated = conn.execute(
                "SELECT 1 FROM quota_window_snapshots WHERE source = 'codex' "
                "AND observed_slot IS NOT NULL LIMIT 1").fetchone()
            _set_codex_reset_anchor_evidence_state(
                conn, CODEX_RESET_ANCHOR_EVIDENCE_BOOTSTRAP if populated
                else CODEX_RESET_ANCHOR_EVIDENCE_READY)
    except BaseException:
        if own_transaction:
            conn.rollback()
        else:
            conn.execute("ROLLBACK TO codex_reset_anchor_evidence_apply")
            conn.execute("RELEASE codex_reset_anchor_evidence_apply")
        raise
    if own_transaction:
        conn.commit()
    else:
        conn.execute("RELEASE codex_reset_anchor_evidence_apply")


# === #862 §5.1-§5.2: migration 054 accounting read models ===
#
# DDL only (spec §5.13): the transactional multi-consumer change feed, its
# readiness state, the leased consumers and generations, every projection
# table (each carrying ``v_from``/``v_to`` version columns), and the triggers
# that feed them. Nothing here scans or seeds: the 054 owner phase arms the
# feed (``accounting_feed_armed``) in its own transaction once
# ``user_version >= 54`` is committed, sets each provider's readiness, mints
# epochs and seeds counts. Until then every trigger is inert.
#
# Arming (spec §5.1). Feed, scope and count triggers fire only when (a) the
# marker row ``054_accounting_read_models`` is in ``schema_migrations``, (b)
# the ``cache_meta`` row ``accounting_feed_armed`` exists, and (d) the
# transaction-local suppression row ``accounting_feed_suppress`` is absent;
# feed statements of the two entry tables additionally require (c) their
# provider's ``accounting_provider_state.state = 'ready'``. Readiness triggers
# on ``cache_meta`` require only (a) and (b), so a bulk operation's
# suppression never hides its own readiness transition. Every condition is an
# indexed read of a built-in table, so an older binary's writes keep the
# triggers working, and a downgrade (which trims the marker) disarms them.
#
# Every trigger-body statement is a DELETE, a constraint-free INSERT (the
# feed's only key is its AUTOINCREMENT ``seq``; the probe scratch table has
# none) or an UPDATE that changes no key column, because an outer
# ``OR IGNORE``/``OR REPLACE`` propagates into trigger bodies. Every body
# statement reads base tables through an index only (the static plan test in
# ``tests/test_cache_migration_054_accounting_read_models.py``). The one
# exception to "constraint-free" is the DELETE-then-INSERT repair of
# ``codex_cursor_facts``, whose INSERT cannot conflict after its DELETE.
#
# The triggers reference ``schema_migrations``. A trigger whose program names
# a missing table makes every write to its table fail at prepare time, and a
# fresh store runs ``_apply_cache_schema`` BEFORE the dispatcher creates
# ``schema_migrations``, so the triggers are created only once that table
# exists: by the schema apply of an existing store, by the 054 handler, and by
# ``_run_pending_cache_migrations_under_writer_lock`` after every dispatch
# (which is how a fresh install, stamped without running 054, gets them).

ACCOUNTING_READ_MODELS_MIGRATION = "054_accounting_read_models"
ACCOUNTING_FEED_ARMED_KEY = "accounting_feed_armed"
#: #1144 S1 spec §6.6.2: the read-model DDL is parameterized by its provider
#: set. ``accounting_shape`` records the set of the delivered objects, written
#: in the transaction that delivers them; an absent key means the legacy pair.
#: Admission (``accounting_admits_antigravity``) needs the 059 marker, a
#: committed ``user_version`` at 059's position or later, and the full shape.
ANTIGRAVITY_ACCOUNTING_MIGRATION = "059_antigravity_accounting"
ACCOUNTING_SHAPE_KEY = "accounting_shape"
ACCOUNTING_LEGACY_PROVIDERS: "tuple[str, ...]" = ("claude", "codex")
ACCOUNTING_ALL_PROVIDERS: "tuple[str, ...]" = ("claude", "codex", "antigravity")
ACCOUNTING_FEED_SUPPRESS_KEY = "accounting_feed_suppress"
ACCOUNTING_WRITER_MARKER_KEY = "accounting_writer_054"
ACCOUNTING_CODEX_CLEAR_KEY = "codex_accounting_bulk_clear"
ACCOUNTING_CODEX_COMPLETION_KEY = "dashboard_codex_full_walk_complete"
CODEX_SERVICE_TIER_PENDING_KEY = "codex_service_tier_pending"
ACCOUNTING_CLAUDE_VERDICT_KEYS = (
    "claude_ingest_walk_complete", "claude_ingest_walk_orphan_residual")
#: The feed and the probe carry one positional, untyped column pair per
#: operand (``o<i>``/``n<i>`` and ``c<i>``): untyped columns keep each value's
#: own storage class, so a REAL cost, an INTEGER count and every NULL survive
#: bit-exactly. ``ACCOUNTING_FED_TABLES[...].operands`` names the slots.
ACCOUNTING_FEED_OPERAND_SLOTS = 16
ACCOUNTING_FEED_FORMAT = 2
#: ``accounting_provider_state.rebuild_origin`` values. ``fence`` marks a
#: rebuild the conservative Claude fence started (an older writer's verdict
#: deletion), which only the older-writer completion trigger may end.
ACCOUNTING_REBUILD_ORIGINS = ("owner", "writer", "clear", "fence")
#: The rebuild origins whose base rows are being refilled (§5.1): while one is
#: outstanding, a reader must not take the provider's base tables as whole.
REBUILD_ORIGINS = frozenset({"writer", "clear", "fence"})


class AccountingFedTable(NamedTuple):
    """One base table the 054 triggers feed (spec §5.1).

    ``kind`` is ``entry`` (row events ``insert``/``update``/``delete``, gated
    on provider readiness, counted in ``retraction_seq``) or ``scope``
    (``op='scope'`` rows with old/new identity, value-change guarded).
    ``operands`` names the feed slots in order; ``unique_keys`` are the
    table's unique keys besides the rowid, each probed for SQLite's implicit
    REPLACE deletion; ``id_key`` says the rowid is an explicit INTEGER
    PRIMARY KEY ``id`` a statement may bind. ``count_key`` names its
    ``read_model_counts`` row; ``image_filter`` restricts the table to one
    provider's rows (``{img}`` is ``NEW``/``OLD``/a probe-free alias).
    """

    table: str
    provider: str
    kind: str
    stem: str
    operands: "tuple[str, ...]"
    unique_keys: "tuple[tuple[str, ...], ...]"
    id_key: bool
    count_key: "str | None"
    image_filter: "str | None"


ACCOUNTING_FED_TABLES: "tuple[AccountingFedTable, ...]" = (
    AccountingFedTable(
        "session_entries", "claude", "entry", "claude_entries",
        ("source_path", "line_offset", "timestamp_utc", "msg_id", "req_id",
         "model", "account_key", "input_tokens", "output_tokens",
         "cache_read_tokens", "cache_create_tokens", "cache_create_5m_tokens",
         "cache_create_1h_tokens", "speed", "cost_usd_raw"),
        (("source_path", "line_offset"), ("msg_id", "req_id")),
        True, "session_entries", None),
    AccountingFedTable(
        "codex_session_entries", "codex", "entry", "codex_entries",
        ("source_root_key", "source_path", "line_offset", "conversation_key",
         "session_id", "account_key", "timestamp_utc", "model",
         "input_tokens", "cached_input_tokens", "output_tokens",
         "reasoning_output_tokens", "total_tokens", "service_tier"),
        (("source_path", "line_offset"),),
        True, "codex_session_entries", None),
    AccountingFedTable(
        "session_files", "claude", "scope", "claude_files",
        ("path", "session_id", "project_path", "account_key"),
        (("path",),), False, "session_files", None),
    AccountingFedTable(
        "codex_session_files", "codex", "scope", "codex_files",
        ("path", "source_root_key", "last_session_id",
         "last_native_thread_id", "last_root_thread_id",
         "last_parent_thread_id", "last_conversation_key", "account_key",
         "device_id", "inode", "container_kind", "container_path"),
        (("path",),), False, "codex_session_files", None),
    AccountingFedTable(
        "codex_conversation_threads", "codex", "scope", "codex_threads",
        ("conversation_key", "source_root_key", "native_thread_id",
         "root_thread_id", "parent_thread_id", "source_path", "cwd",
         "git_json"),
        (("conversation_key",),
         ("source_root_key", "root_thread_id", "native_thread_id")),
        False, None, None),
    AccountingFedTable(
        "codex_source_roots", "codex", "scope", "codex_roots",
        ("source_root_key", "canonical_root_path"),
        (("source_root_key",), ("canonical_root_path",)),
        False, "codex_source_roots", None),
    AccountingFedTable(
        "codex_file_incarnations", "codex", "scope", "codex_incarnations",
        ("file_identity", "incarnation"),
        (("file_identity",),), False, None, None),
    AccountingFedTable(
        "codex_file_accounts", "codex", "scope", "codex_file_accounts",
        ("file_identity", "incarnation", "from_offset", "root_scope",
         "account_key"),
        (("file_identity", "incarnation", "from_offset"),),
        False, None, None),
    AccountingFedTable(
        "codex_window_attributions", "codex", "scope", "codex_window_attr",
        ("op_id", "account_key", "source_root_key", "logical_limit_key",
         "observed_slot", "window_minutes", "raw_resets_at_utc",
         "canonical_resets_at_utc", "retracted_by_op_id"),
        (("op_id",),), False, None, None),
    AccountingFedTable(
        "quota_window_snapshots", "codex", "scope", "codex_quota",
        ("source", "source_root_key", "source_path", "line_offset",
         "captured_at_utc", "observed_slot", "logical_limit_key", "limit_id",
         "window_minutes", "used_percent", "resets_at_utc",
         "canonical_resets_at_utc", "account_key", "observed_model"),
        (("source", "source_path", "line_offset", "logical_limit_key"),),
        True, "quota_window_snapshots:codex", "{img}.source = 'codex'"),
    # #1144 S1 spec §6.6.3: the Antigravity attempt ledger. Its triggers are
    # delivered only to a three-provider shape (``_apply_accounting_read_
    # models(..., providers=)``); cost is not an operand (the applier prices
    # each attempt through ``pricing_digest('antigravity')``).
    AccountingFedTable(
        "antigravity_attempts", "antigravity", "entry", "antigravity_attempts",
        ("lineage_root_key", "timestamp_utc", "conversation_key", "model",
         "vector_state", "conflict", "input_tokens", "output_tokens",
         "cache_write_tokens", "cache_read_tokens", "thinking_tokens",
         "visible_output_tokens", "lane_presence", "lane_conflict",
         "account_key"),
        (("lineage_root_key", "native_conversation_id", "response_id"),),
        True, "antigravity_attempts", None),
)

_RM_NOW = "strftime('%Y-%m-%dT%H:%M:%fZ', 'now')"
_RM_TOKEN = "lower(hex(randomblob(16)))"
_RM_ARMED = (
    "EXISTS (SELECT 1 FROM schema_migrations"
    f" WHERE name = '{ACCOUNTING_READ_MODELS_MIGRATION}')"
    " AND EXISTS (SELECT 1 FROM cache_meta"
    f" WHERE key = '{ACCOUNTING_FEED_ARMED_KEY}')")
_RM_UNSUPPRESSED = (
    "NOT EXISTS (SELECT 1 FROM cache_meta"
    f" WHERE key = '{ACCOUNTING_FEED_SUPPRESS_KEY}')")
_RM_NO_WRITER_MARKER = (
    "NOT EXISTS (SELECT 1 FROM cache_meta"
    f" WHERE key = '{ACCOUNTING_WRITER_MARKER_KEY}')")


def _rm_ready(provider: str) -> str:
    return ("(SELECT state FROM accounting_provider_state"
            f" WHERE provider = '{provider}') = 'ready'")


def _rm_slots(prefix: str, count: int) -> str:
    return ", ".join(f"{prefix}{i}" for i in range(count))


def _rm_image(image: str, columns: "tuple[str, ...]") -> str:
    return ", ".join(f"{image}.{column}" for column in columns)


_ACCOUNTING_FEED_COLUMNS_DDL = ", ".join(
    f"o{i}, n{i}" for i in range(ACCOUNTING_FEED_OPERAND_SLOTS))
_ACCOUNTING_PROBE_COLUMNS_DDL = ", ".join(
    f"c{i}" for i in range(ACCOUNTING_FEED_OPERAND_SLOTS))

#: Contribution measures, shared by every table that carries a group's
#: measures (``_lib_read_models.Measures``): entry count, first/last
#: ``(ts_us, id)`` witnesses, integer token lanes (a lane reaching ``2**62``
#: is stored as a BLOB-encoded integer for that row), raw-cost and fallback
#: counts, and the exact money lanes as one ``encode_lanes`` BLOB.
_RM_MEASURE_COLUMNS = (
    " n INTEGER NOT NULL,"
    " first_ts INTEGER NOT NULL, first_id INTEGER NOT NULL,"
    " last_ts INTEGER NOT NULL, last_id INTEGER NOT NULL,"
    " input_tokens INTEGER NOT NULL DEFAULT 0,"
    " output_tokens INTEGER NOT NULL DEFAULT 0,"
    " cache_read_tokens INTEGER NOT NULL DEFAULT 0,"
    " cache_create_tokens INTEGER NOT NULL DEFAULT 0,"
    " cache_create_5m_tokens INTEGER NOT NULL DEFAULT 0,"
    " cache_create_1h_tokens INTEGER NOT NULL DEFAULT 0,"
    " cached_input_tokens INTEGER NOT NULL DEFAULT 0,"
    " reasoning_output_tokens INTEGER NOT NULL DEFAULT 0,"
    " reported_total_tokens INTEGER NOT NULL DEFAULT 0,"
    " cached_clamped_tokens INTEGER NOT NULL DEFAULT 0,"
    " uncached_tokens INTEGER NOT NULL DEFAULT 0,"
    " raw_cost_count INTEGER NOT NULL DEFAULT 0,"
    " fallback_priced INTEGER NOT NULL DEFAULT 0,"
    " money BLOB NOT NULL,")
_RM_VERSION_COLUMNS = " v_from INTEGER NOT NULL, v_to INTEGER,"

#: Tables and indexes, in creation order (drops run in reverse).
_ACCOUNTING_READ_MODEL_TABLE_DDL: "tuple[str, ...]" = (
    # ── the feed (§5.1) ──
    "CREATE TABLE IF NOT EXISTS accounting_feed_state ("
    " provider TEXT PRIMARY KEY CHECK (provider IN ('claude', 'codex')),"
    " format INTEGER NOT NULL,"
    " feed_epoch TEXT NOT NULL,"
    " head_seq INTEGER NOT NULL DEFAULT 0,"
    " floor_seq INTEGER NOT NULL DEFAULT 0,"
    " retraction_seq INTEGER NOT NULL DEFAULT 0,"
    " pruned_at TEXT)",
    "CREATE TABLE IF NOT EXISTS accounting_provider_state ("
    " provider TEXT PRIMARY KEY CHECK (provider IN ('claude', 'codex')),"
    " state TEXT NOT NULL CHECK (state IN ('ready', 'rebuilding')),"
    " rebuild_token TEXT,"
    " rebuild_origin TEXT"
    " CHECK (rebuild_origin IS NULL"
    " OR rebuild_origin IN ('owner', 'writer', 'clear', 'fence')),"
    " changed_at TEXT NOT NULL)",
    # Constraint-free by design (trigger bodies insert into it): op is one of
    # insert/update/delete/scope/full; row_id/old_row_id are the base rowids.
    "CREATE TABLE IF NOT EXISTS accounting_change_feed ("
    " seq INTEGER PRIMARY KEY AUTOINCREMENT,"
    " captured_at, provider, source_table, op, row_id, old_row_id, "
    + _ACCOUNTING_FEED_COLUMNS_DDL + ")",
    "CREATE INDEX IF NOT EXISTS idx_accounting_change_feed_provider"
    " ON accounting_change_feed (provider, seq)",
    # Keyless scratch: old images an in-flight INSERT or key UPDATE conflicts
    # with, read only by the same statement's AFTER trigger.
    "CREATE TABLE IF NOT EXISTS accounting_insert_probe ("
    " source_table, kind, subject, row_id, "
    + _ACCOUNTING_PROBE_COLUMNS_DDL + ")",
    "CREATE TABLE IF NOT EXISTS accounting_feed_consumers ("
    " name TEXT PRIMARY KEY,"
    " provider TEXT NOT NULL CHECK (provider IN ('claude', 'codex')),"
    " format INTEGER NOT NULL,"
    " kernel_version INTEGER NOT NULL,"
    " store_incarnation TEXT NOT NULL,"
    " feed_epoch TEXT NOT NULL,"
    " acknowledged_seq INTEGER NOT NULL DEFAULT 0,"
    " staged_through_seq INTEGER NOT NULL DEFAULT 0,"
    " page_seq INTEGER NOT NULL DEFAULT 0,"
    " lease_owner TEXT,"
    " lease_token TEXT,"
    " lease_until TEXT,"
    " state TEXT NOT NULL CHECK (state IN ('live', 'rebuild_required')),"
    # A persistent applier failure (§5.5): the rebuild token it happened
    # under, the failing feed sequence and the reason. While the token is the
    # provider's current one the consumer neither projects nor re-bootstraps
    # (the consumer row outlives its generations, keyed by digest, format and
    # kernel); a new token, digest or kernel clears it.
    " failed_token TEXT,"
    " failed_seq INTEGER,"
    " failed_reason TEXT)",
    # ── generations (§5.6) ──
    "CREATE TABLE IF NOT EXISTS read_model_generations ("
    " generation INTEGER PRIMARY KEY AUTOINCREMENT,"
    " provider TEXT NOT NULL CHECK (provider IN ('claude', 'codex')),"
    " projection_format INTEGER NOT NULL,"
    " feed_format INTEGER NOT NULL,"
    " kernel_version INTEGER NOT NULL,"
    " pricing_digest TEXT NOT NULL,"
    " speed_policy_version INTEGER NOT NULL,"
    " store_identity TEXT NOT NULL,"
    " store_incarnation TEXT NOT NULL,"
    " feed_epoch TEXT NOT NULL,"
    " producer_version TEXT NOT NULL,"
    " parent_generation INTEGER,"
    " target_seq INTEGER NOT NULL DEFAULT 0,"
    " applied_seq INTEGER NOT NULL DEFAULT 0,"
    " state TEXT NOT NULL CHECK (state IN ('bootstrap_pending', 'building',"
    " 'active', 'superseded', 'retiring', 'failed')),"
    " page_progress TEXT,"
    " created_at TEXT NOT NULL,"
    " updated_at TEXT NOT NULL)",
    # The active pointer: one active generation per (incarnation, format,
    # kernel, provider, pricing digest).
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_read_model_generations_active"
    " ON read_model_generations (store_incarnation, projection_format,"
    " kernel_version, provider, pricing_digest) WHERE state = 'active'",
    "CREATE TABLE IF NOT EXISTS read_model_generation_leases ("
    " generation INTEGER NOT NULL,"
    " holder TEXT NOT NULL,"
    " pid INTEGER NOT NULL,"
    " process_start_time TEXT NOT NULL,"
    " purpose TEXT NOT NULL CHECK (purpose IN ('reader', 'builder')),"
    " lease_until TEXT NOT NULL,"
    " PRIMARY KEY (generation, holder)) WITHOUT ROWID",
    # ── projections (§5.2) ──
    "CREATE TABLE IF NOT EXISTS accounting_contrib ("
    " generation INTEGER NOT NULL, provider TEXT NOT NULL,"
    " root_key TEXT NOT NULL, path_absolute INTEGER NOT NULL,"
    " source_path TEXT NOT NULL, conversation_key TEXT NOT NULL,"
    " slot INTEGER NOT NULL, account_key TEXT NOT NULL,"
    " model TEXT NOT NULL, speed TEXT NOT NULL,"
    + _RM_VERSION_COLUMNS + _RM_MEASURE_COLUMNS +
    " PRIMARY KEY (generation, provider, root_key, path_absolute,"
    " source_path, conversation_key, slot, account_key, model, speed,"
    " v_from)) WITHOUT ROWID",
    "CREATE INDEX IF NOT EXISTS idx_accounting_contrib_first"
    " ON accounting_contrib (generation, provider, account_key, slot, model,"
    " speed, root_key, path_absolute, first_ts, first_id)",
    "CREATE INDEX IF NOT EXISTS idx_accounting_contrib_last"
    " ON accounting_contrib (generation, provider, account_key, slot, model,"
    " speed, root_key, path_absolute, last_ts, last_id)",
    "CREATE TABLE IF NOT EXISTS accounting_rollup ("
    " generation INTEGER NOT NULL, provider TEXT NOT NULL,"
    " account_key TEXT NOT NULL, slot INTEGER NOT NULL,"
    " model TEXT NOT NULL, speed TEXT NOT NULL,"
    " root_key TEXT NOT NULL, path_absolute INTEGER NOT NULL,"
    + _RM_VERSION_COLUMNS + _RM_MEASURE_COLUMNS +
    " PRIMARY KEY (generation, provider, account_key, slot, model, speed,"
    " root_key, path_absolute, v_from)) WITHOUT ROWID",
    "CREATE TABLE IF NOT EXISTS claude_entry_order ("
    " generation INTEGER NOT NULL, source_path TEXT NOT NULL,"
    " account_key TEXT NOT NULL, model TEXT NOT NULL, speed TEXT NOT NULL,"
    " ts_us INTEGER NOT NULL, id INTEGER NOT NULL,"
    " v_from INTEGER NOT NULL, v_to INTEGER,"
    " PRIMARY KEY (generation, source_path, account_key, model, speed,"
    " ts_us, id, v_from)) WITHOUT ROWID",
    "CREATE TABLE IF NOT EXISTS codex_entry_order ("
    " generation INTEGER NOT NULL, root_key TEXT NOT NULL,"
    " source_path TEXT NOT NULL, conversation_key TEXT NOT NULL,"
    " account_key TEXT NOT NULL, model TEXT NOT NULL, speed TEXT NOT NULL,"
    " ts_us INTEGER NOT NULL, line_offset INTEGER NOT NULL,"
    " id INTEGER NOT NULL,"
    " v_from INTEGER NOT NULL, v_to INTEGER,"
    " PRIMARY KEY (generation, root_key, source_path, conversation_key,"
    " account_key, model, speed, ts_us, line_offset, id, v_from))"
    " WITHOUT ROWID",
    "CREATE INDEX IF NOT EXISTS idx_codex_entry_order_root_time"
    " ON codex_entry_order (generation, root_key, ts_us, source_path,"
    " line_offset, id)",
    "CREATE INDEX IF NOT EXISTS idx_codex_entry_order_account_time"
    " ON codex_entry_order (generation, root_key, account_key, ts_us,"
    " source_path, line_offset, id)",
    "CREATE TABLE IF NOT EXISTS claude_session_proj ("
    " generation INTEGER NOT NULL, session_key TEXT NOT NULL,"
    " project_path TEXT, project_ts INTEGER,"
    + _RM_VERSION_COLUMNS + _RM_MEASURE_COLUMNS +
    " PRIMARY KEY (generation, session_key, v_from)) WITHOUT ROWID",
    "CREATE INDEX IF NOT EXISTS idx_claude_session_proj_last"
    " ON claude_session_proj (generation, last_ts)",
    "CREATE TABLE IF NOT EXISTS codex_session_proj ("
    " generation INTEGER NOT NULL, root_key TEXT NOT NULL,"
    " source_path TEXT NOT NULL, native_session_id TEXT,"
    " conversation_key TEXT, last_activity INTEGER NOT NULL,"
    + _RM_VERSION_COLUMNS + _RM_MEASURE_COLUMNS +
    " PRIMARY KEY (generation, root_key, source_path, v_from))"
    " WITHOUT ROWID",
    "CREATE INDEX IF NOT EXISTS idx_codex_session_proj_last"
    " ON codex_session_proj (generation, last_activity)",
    # One row per Claude source path with entries (#862 T6): the attribution
    # under which the path's contributions are applied to the derived
    # session, project, membership and orphan projections (``session_key`` is
    # ``session_files.session_id`` or the filename stem, ``project_path`` the
    # file's project, ``has_file`` whether a ``session_files`` row exists),
    # the path's entry count ``n_all``, and its non-synthetic count and
    # ``(ts_us, id)`` extremes, which serve the session and project witness
    # re-seeks through the two pairs of indexes below.
    "CREATE TABLE IF NOT EXISTS claude_path_state ("
    " generation INTEGER NOT NULL, source_path TEXT NOT NULL,"
    " session_key TEXT NOT NULL, project_path TEXT,"
    " has_file INTEGER NOT NULL, n_all INTEGER NOT NULL,"
    " n INTEGER NOT NULL,"
    " first_ts INTEGER NOT NULL, first_id INTEGER NOT NULL,"
    " last_ts INTEGER NOT NULL, last_id INTEGER NOT NULL,"
    " v_from INTEGER NOT NULL, v_to INTEGER,"
    " PRIMARY KEY (generation, source_path, v_from)) WITHOUT ROWID",
    "CREATE INDEX IF NOT EXISTS idx_claude_path_state_session_first"
    " ON claude_path_state (generation, session_key, first_ts, first_id)",
    "CREATE INDEX IF NOT EXISTS idx_claude_path_state_session_last"
    " ON claude_path_state (generation, session_key, last_ts, last_id)",
    "CREATE INDEX IF NOT EXISTS idx_claude_path_state_project_first"
    " ON claude_path_state (generation, project_path, first_ts)",
    "CREATE INDEX IF NOT EXISTS idx_claude_path_state_project_last"
    " ON claude_path_state (generation, project_path, last_ts)",
    "CREATE TABLE IF NOT EXISTS accounting_membership ("
    " generation INTEGER NOT NULL, kind TEXT NOT NULL,"
    " scope_key TEXT NOT NULL, member_key TEXT NOT NULL,"
    " v_from INTEGER NOT NULL, v_to INTEGER,"
    " n INTEGER NOT NULL,"
    " PRIMARY KEY (generation, kind, scope_key, member_key, v_from))"
    " WITHOUT ROWID",
    # Written by the project-identity sweep, not by a generation.
    "CREATE TABLE IF NOT EXISTS claude_path_bucket ("
    " project_path TEXT PRIMARY KEY, bucket_path TEXT NOT NULL,"
    " resolver_revision TEXT NOT NULL) WITHOUT ROWID",
    "CREATE INDEX IF NOT EXISTS idx_claude_path_bucket_reverse"
    " ON claude_path_bucket (bucket_path, project_path)",
    "CREATE TABLE IF NOT EXISTS claude_project_activity ("
    " generation INTEGER NOT NULL, bucket_path TEXT NOT NULL,"
    " project_path TEXT NOT NULL,"
    " first_ts_us INTEGER NOT NULL, last_ts_us INTEGER NOT NULL,"
    " v_from INTEGER NOT NULL, v_to INTEGER,"
    " PRIMARY KEY (generation, bucket_path, project_path, v_from))"
    " WITHOUT ROWID",
    "CREATE INDEX IF NOT EXISTS idx_claude_project_activity_window"
    " ON claude_project_activity (generation, bucket_path, last_ts_us,"
    " first_ts_us, project_path)",
    "CREATE INDEX IF NOT EXISTS idx_claude_project_activity_path"
    " ON claude_project_activity (generation, project_path)",
    "CREATE TABLE IF NOT EXISTS claude_orphan_paths ("
    " generation INTEGER NOT NULL, source_path TEXT NOT NULL,"
    " v_from INTEGER NOT NULL, v_to INTEGER,"
    " n INTEGER NOT NULL,"
    " PRIMARY KEY (generation, source_path, v_from)) WITHOUT ROWID",
    "CREATE TABLE IF NOT EXISTS codex_metadata_class ("
    " generation INTEGER NOT NULL, root_key TEXT NOT NULL,"
    " conversation_key TEXT NOT NULL, source_path TEXT NOT NULL,"
    " health_class TEXT NOT NULL CHECK (health_class IN ('healthy',"
    " 'partial', 'malformed', 'missing', 'inherited')),"
    " project_key TEXT NOT NULL, label_inputs BLOB,"
    " first_ts_us INTEGER NOT NULL, last_ts_us INTEGER NOT NULL,"
    " v_from INTEGER NOT NULL, v_to INTEGER,"
    " PRIMARY KEY (generation, root_key, conversation_key, source_path,"
    " v_from)) WITHOUT ROWID",
    "CREATE INDEX IF NOT EXISTS idx_codex_metadata_class_project"
    " ON codex_metadata_class (generation, project_key, last_ts_us,"
    " first_ts_us, root_key, conversation_key)",
    # How many aliases share each (root, native id): thread aliases from
    # ``codex_conversation_threads`` and file aliases from
    # ``codex_session_files`` (ruling 1 of #862 I3). The alias-recency
    # triggers probe it by primary key (``n > 1``) instead of seeking the
    # base table by root. Maintained by the scope triggers of both tables
    # (implicit-REPLACE displacement included) and seeded by the owner phase
    # in the arming transaction.
    "CREATE TABLE IF NOT EXISTS codex_alias_count ("
    " kind TEXT NOT NULL CHECK (kind IN ('thread', 'file')),"
    " root_key TEXT NOT NULL, native_id TEXT NOT NULL,"
    " n INTEGER NOT NULL,"
    " PRIMARY KEY (kind, root_key, native_id)) WITHOUT ROWID",
    "CREATE TABLE IF NOT EXISTS codex_alias_winner ("
    " generation INTEGER NOT NULL, root_key TEXT NOT NULL,"
    " native_id TEXT NOT NULL,"
    " qualification_thread TEXT, presentation_thread TEXT, file_path TEXT,"
    " v_from INTEGER NOT NULL, v_to INTEGER,"
    " PRIMARY KEY (generation, root_key, native_id, v_from)) WITHOUT ROWID",
    # One row per retired-root cursor whose basename the read-scope verdict
    # compares (§5.4); the per-basename maximum is read over these rows.
    "CREATE TABLE IF NOT EXISTS codex_retired_copies ("
    " generation INTEGER NOT NULL, basename TEXT NOT NULL,"
    " path TEXT NOT NULL, root_key TEXT,"
    " last_byte_offset INTEGER NOT NULL,"
    " v_from INTEGER NOT NULL DEFAULT 0, v_to INTEGER,"
    " PRIMARY KEY (generation, basename, path)) WITHOUT ROWID",
    "CREATE INDEX IF NOT EXISTS idx_codex_retired_copies_basename"
    " ON codex_retired_copies (basename)",
    "CREATE INDEX IF NOT EXISTS idx_codex_retired_copies_path"
    " ON codex_retired_copies (path)",
    "CREATE TABLE IF NOT EXISTS codex_cursor_facts ("
    " generation INTEGER NOT NULL, basename TEXT NOT NULL,"
    " path TEXT NOT NULL, root_key TEXT,"
    " last_byte_offset INTEGER NOT NULL,"
    " v_from INTEGER NOT NULL DEFAULT 0, v_to INTEGER,"
    " PRIMARY KEY (generation, basename, path)) WITHOUT ROWID",
    "CREATE INDEX IF NOT EXISTS idx_codex_cursor_facts_path"
    " ON codex_cursor_facts (basename, path)",
    "CREATE TABLE IF NOT EXISTS codex_crossing_marginals ("
    " generation INTEGER NOT NULL, block_key TEXT NOT NULL,"
    " partition_key TEXT NOT NULL, crossing_key TEXT NOT NULL,"
    " end_ts_us INTEGER NOT NULL, end_source_path TEXT NOT NULL,"
    " end_line_offset INTEGER NOT NULL,"
    " input_tokens INTEGER NOT NULL DEFAULT 0,"
    " cached_input_tokens INTEGER NOT NULL DEFAULT 0,"
    " output_tokens INTEGER NOT NULL DEFAULT 0,"
    " reasoning_output_tokens INTEGER NOT NULL DEFAULT 0,"
    " reported_total_tokens INTEGER NOT NULL DEFAULT 0,"
    " money BLOB NOT NULL,"
    " v_from INTEGER NOT NULL, v_to INTEGER,"
    " PRIMARY KEY (generation, block_key, partition_key, crossing_key,"
    " v_from)) WITHOUT ROWID",
    # The interval containing a physical tuple (§5.4): the first crossing of
    # a block and partition whose end tuple is at or after it.
    "CREATE INDEX IF NOT EXISTS idx_codex_crossing_marginals_end"
    " ON codex_crossing_marginals (generation, block_key, partition_key,"
    " end_ts_us, end_source_path, end_line_offset)",
    # The blocks an entry can fall in (P2-4): a canonical block spans at most
    # 10,080 minutes from its opening tuple, so an entry seeks the open
    # ``OPENING`` rows whose opening lies in ``[t - span, t]`` instead of
    # enumerating every block of its root.
    "CREATE INDEX IF NOT EXISTS idx_codex_crossing_marginals_open"
    " ON codex_crossing_marginals (generation, crossing_key, end_ts_us,"
    " block_key, partition_key) WHERE v_to IS NULL",
    "CREATE TABLE IF NOT EXISTS read_model_scope_revisions ("
    " generation INTEGER NOT NULL, scope_kind TEXT NOT NULL,"
    " scope_key TEXT NOT NULL, last_seq INTEGER NOT NULL,"
    " v_from INTEGER NOT NULL, v_to INTEGER,"
    " PRIMARY KEY (generation, scope_kind, scope_key, v_from))"
    " WITHOUT ROWID",
    "CREATE TABLE IF NOT EXISTS read_model_fences ("
    " generation INTEGER NOT NULL, provider TEXT NOT NULL,"
    " kind TEXT NOT NULL CHECK (kind IN ('page', 'scope')),"
    " fence_key TEXT NOT NULL, lo_id INTEGER NOT NULL, hi_id INTEGER NOT NULL,"
    " fence_seq INTEGER NOT NULL,"
    " PRIMARY KEY (generation, provider, kind, fence_key, lo_id))"
    " WITHOUT ROWID",
    "CREATE TABLE IF NOT EXISTS read_model_frozen_publication ("
    " store_incarnation TEXT NOT NULL,"
    " provider TEXT NOT NULL CHECK (provider IN ('claude', 'codex')),"
    " rebuild_token TEXT NOT NULL, projection_format INTEGER NOT NULL,"
    " kernel_version INTEGER NOT NULL, pricing_digest TEXT NOT NULL,"
    " payload BLOB NOT NULL, observed_at TEXT NOT NULL,"
    " persisted_at TEXT NOT NULL,"
    " PRIMARY KEY (store_incarnation, provider, rebuild_token,"
    " projection_format, kernel_version, pricing_digest)) WITHOUT ROWID",
    # §5.10 debug counts. A row exists only once seeded by the owner phase;
    # ``seeded = 0`` (a clear) makes the reader fall back to a live COUNT(*).
    "CREATE TABLE IF NOT EXISTS read_model_counts ("
    " count_key TEXT PRIMARY KEY,"
    " provider TEXT NOT NULL CHECK (provider IN ('claude', 'codex')),"
    " n INTEGER NOT NULL,"
    " seeded INTEGER NOT NULL CHECK (seeded IN (0, 1)),"
    " seeded_at TEXT) WITHOUT ROWID",
)


#: The versioned projection tables (``v_from``/``v_to``). Closed versions
#: are collected every owner tick (§5.6), so each carries a partial index on
#: its closed rows: the probe for "anything to collect" and the delete are
#: seeks, however large the generation's open rows grow.
ACCOUNTING_VERSIONED_TABLES: "tuple[str, ...]" = (
    "accounting_contrib", "accounting_rollup", "claude_entry_order",
    "codex_entry_order", "claude_session_proj", "codex_session_proj",
    "claude_path_state", "accounting_membership", "claude_project_activity",
    "claude_orphan_paths", "codex_metadata_class", "codex_alias_winner",
    "codex_crossing_marginals", "read_model_scope_revisions")
_ACCOUNTING_READ_MODEL_TABLE_DDL += tuple(
    f"CREATE INDEX IF NOT EXISTS idx_{table}_closed ON {table}"
    " (generation, v_to) WHERE v_to IS NOT NULL"
    for table in ACCOUNTING_VERSIONED_TABLES)

_RM_LEGACY_PROVIDER_CHECK = "CHECK (provider IN ('claude', 'codex'))"
_RM_ALL_PROVIDER_CHECK = "CHECK (provider IN ('claude', 'codex', 'antigravity'))"
#: #1144 S1 spec §6.6.2: the same tables and indexes for the three-provider
#: shape. Only the six provider CHECKs differ; the legacy tuple above stays
#: byte-identical, so 054's replay and golden do not move.
_ACCOUNTING_READ_MODEL_TABLE_DDL_ALL: "tuple[str, ...]" = tuple(
    statement.replace(_RM_LEGACY_PROVIDER_CHECK, _RM_ALL_PROVIDER_CHECK)
    for statement in _ACCOUNTING_READ_MODEL_TABLE_DDL)


def _rm_feed_insert(table: AccountingFedTable, *, op: str,
                    old: "str | None", new: "str | None",
                    row_id: str, old_row_id: str, where: str) -> str:
    """One feed row from the OLD/NEW images (``old``/``new`` are images)."""
    n = len(table.operands)
    columns = ["captured_at", "provider", "source_table", "op", "row_id",
               "old_row_id"]
    values = [_RM_NOW, f"'{table.provider}'", f"'{table.table}'", f"'{op}'",
              row_id, old_row_id]
    if old is not None:
        columns.append(_rm_slots("o", n))
        values.append(_rm_image(old, table.operands))
    if new is not None:
        columns.append(_rm_slots("n", n))
        values.append(_rm_image(new, table.operands))
    return (f"INSERT INTO accounting_change_feed ({', '.join(columns)})"
            f" SELECT {', '.join(values)} WHERE {where};")


def _rm_displaced(table: AccountingFedTable, kind: str,
                  extra: str) -> str:
    """Probe rows of this statement that SQLite's implicit REPLACE removed.

    A probed row was displaced when its id no longer exists or equals
    ``NEW.rowid`` (an ``UPDATE OR REPLACE`` that takes another row's id).
    """
    subject = " AND probe.subject = OLD.rowid" if kind == "update" else ""
    return (
        f"probe.kind = '{kind}' AND probe.source_table = '{table.table}'"
        f"{subject}"
        " AND (probe.row_id = NEW.rowid OR NOT EXISTS (SELECT 1 FROM"
        f" {table.table} AS live WHERE live.rowid = probe.row_id))"
        f"{extra}")


def _rm_probe_filter(table: AccountingFedTable) -> str:
    """``image_filter`` evaluated on a probe row's operand slots."""
    if table.image_filter is None:
        return ""
    index = table.operands.index("source")
    return " AND probe.c%d = 'codex'" % index


def _rm_after_body(table: AccountingFedTable, kind: str) -> "list[str]":
    """Displacement statements shared by the AFTER INSERT/UPDATE bodies."""
    n = len(table.operands)
    entry = table.kind == "entry"
    ready = _rm_ready(table.provider) if entry else "1"
    key_changed = ""
    if kind == "update":
        changed = [f"OLD.{c} IS NOT NEW.{c}" for key in table.unique_keys
                   for c in key]
        if table.id_key:
            changed.append("OLD.id IS NOT NEW.id")
        key_changed = f" AND ({' OR '.join(dict.fromkeys(changed))})"
    displaced = _rm_displaced(table, kind,
                              key_changed + _rm_probe_filter(table))
    op = "delete" if entry else "scope"
    body = [
        "INSERT INTO accounting_change_feed (captured_at, provider,"
        f" source_table, op, row_id, old_row_id, {_rm_slots('o', n)})"
        f" SELECT {_RM_NOW}, '{table.provider}', '{table.table}', '{op}',"
        f" probe.row_id, probe.row_id, {_rm_slots('probe.c', n)}"
        f" FROM accounting_insert_probe AS probe WHERE {displaced}"
        f" AND {ready};",
    ]
    if entry:
        body.append(
            "UPDATE accounting_feed_state SET retraction_seq ="
            " retraction_seq + (SELECT COUNT(*) FROM accounting_insert_probe"
            f" AS probe WHERE {displaced})"
            f" WHERE provider = '{table.provider}' AND {ready}"
            " AND EXISTS (SELECT 1 FROM accounting_insert_probe AS probe"
            f" WHERE {displaced});")
    if table.count_key is not None:
        counted = displaced
        body.append(
            "UPDATE read_model_counts SET n = n - (SELECT COUNT(*) FROM"
            f" accounting_insert_probe AS probe WHERE {counted})"
            f" WHERE count_key = '{table.count_key}' AND seeded = 1"
            " AND EXISTS (SELECT 1 FROM accounting_insert_probe AS probe"
            f" WHERE {counted});")
    return body


def _rm_filter(table: AccountingFedTable, *images: str) -> str:
    if table.image_filter is None:
        return ""
    clauses = " OR ".join(
        table.image_filter.format(img=image) for image in images)
    return f" AND ({clauses})"


def _rm_head(table: AccountingFedTable, where: str) -> str:
    return ("UPDATE accounting_feed_state SET head_seq = last_insert_rowid()"
            f" WHERE provider = '{table.provider}' AND {where};")


def _rm_trigger(name: str, head: str, when: str,
                body: "list[str]") -> "list[str]":
    """DROP IF EXISTS then CREATE one per-table trigger. ``name`` is always
    ``trg_rm_<ACCOUNTING_FED_TABLES stem>_<suffix>``, never caller input."""
    return [f"DROP TRIGGER IF EXISTS {name}",
            f"CREATE TRIGGER {name}\n {head}\n WHEN {when}\n BEGIN\n "
            + "\n ".join(body) + "\n END"]


#: The alias groups ``codex_alias_count`` keeps: (fed table stem, kind, root
#: operand, native-id operand).
_RM_ALIAS_GROUPS = {
    "codex_threads": ("thread", "source_root_key", "native_thread_id"),
    "codex_files": ("file", "source_root_key", "last_native_thread_id"),
}


def _rm_alias_key(kind: str, root: str, native: str) -> str:
    return (f"kind = '{kind}' AND root_key = {root}"
            f" AND native_id = {native}")


def _rm_alias_inc(table: AccountingFedTable, image: str) -> "list[str]":
    """Count ``image``'s alias group up by one (a guarded insert that cannot
    conflict, then an update of a non-key column)."""
    kind, root_col, native_col = _RM_ALIAS_GROUPS[table.stem]
    root, native = f"{image}.{root_col}", f"{image}.{native_col}"
    valid = (f"{root} IS NOT NULL AND {native} IS NOT NULL"
             f" AND {native} != ''")
    key = _rm_alias_key(kind, root, native)
    return [
        "INSERT INTO codex_alias_count (kind, root_key, native_id, n)"
        f" SELECT '{kind}', {root}, {native}, 0 WHERE {valid}"
        f" AND NOT EXISTS (SELECT 1 FROM codex_alias_count WHERE {key});",
        f"UPDATE codex_alias_count SET n = n + 1 WHERE {key};",
    ]


def _rm_alias_dec(table: AccountingFedTable, image: str) -> "list[str]":
    kind, root_col, native_col = _RM_ALIAS_GROUPS[table.stem]
    key = _rm_alias_key(kind, f"{image}.{root_col}", f"{image}.{native_col}")
    return [f"UPDATE codex_alias_count SET n = n - 1 WHERE {key};",
            f"DELETE FROM codex_alias_count WHERE {key} AND n <= 0;"]


def _rm_alias_displaced(table: AccountingFedTable, kind: str) -> "list[str]":
    """Count down the alias groups of rows this statement's implicit REPLACE
    displaced (the probe rows ``_rm_after_body`` retracts)."""
    group, root_col, native_col = _RM_ALIAS_GROUPS[table.stem]
    root = f"probe.c{table.operands.index(root_col)}"
    native = f"probe.c{table.operands.index(native_col)}"
    key_changed = ""
    if kind == "update":
        changed = [f"OLD.{c} IS NOT NEW.{c}" for key in table.unique_keys
                   for c in key]
        key_changed = f" AND ({' OR '.join(dict.fromkeys(changed))})"
    displaced = _rm_displaced(table, kind, key_changed)
    members = (f"SELECT '{group}', {root}, {native} FROM accounting_insert_probe"
               f" AS probe WHERE {displaced}")
    return [
        "UPDATE codex_alias_count SET n = n - (SELECT COUNT(*) FROM"
        f" accounting_insert_probe AS probe WHERE {displaced}"
        f" AND {root} = codex_alias_count.root_key"
        f" AND {native} = codex_alias_count.native_id)"
        f" WHERE (kind, root_key, native_id) IN ({members});",
        "DELETE FROM codex_alias_count WHERE n <= 0"
        f" AND (kind, root_key, native_id) IN ({members});",
    ]


def _rm_entry_triggers(table: AccountingFedTable) -> "list[str]":
    """The five triggers of one fed table (spec §5.1 "Entry triggers")."""
    t = table.table
    n = len(table.operands)
    gate = f"{_RM_ARMED} AND {_RM_UNSUPPRESSED}"
    entry = table.kind == "entry"
    ready = _rm_ready(table.provider) if entry else "1"
    event = (lambda op: op) if entry else (lambda _op: "scope")
    count = table.count_key
    key_columns = tuple(dict.fromkeys(
        (*(("id",) if table.id_key else ()),
         *(c for key in table.unique_keys for c in key))))
    stem = f"trg_rm_{table.stem}"

    def probe_select(kind: str, where: str) -> str:
        subject = "OLD.rowid" if kind == "update" else "NULL"
        return (f"SELECT '{t}', '{kind}', {subject}, cand.rowid,"
                f" {_rm_image('cand', table.operands)} FROM {t} AS cand"
                f" WHERE {where}")

    def probes(kind: str) -> str:
        image = "NEW"
        other = " AND cand.rowid IS NOT OLD.rowid" if kind == "update" else ""
        arms = []
        if table.id_key:
            changed = " AND OLD.id IS NOT NEW.id" if kind == "update" else ""
            arms.append(probe_select(
                kind, f"cand.id = {image}.id AND {image}.id > 0"
                f"{other}{changed}"))
        for key in table.unique_keys:
            match = " AND ".join(f"cand.{c} = {image}.{c}" for c in key)
            changed = ""
            if kind == "update":
                changed = " AND (" + " OR ".join(
                    f"OLD.{c} IS NOT NEW.{c}" for c in key) + ")"
            arms.append(probe_select(kind, f"{match}{other}{changed}"))
        return (f"INSERT INTO accounting_insert_probe (source_table, kind,"
                f" subject, row_id, {_rm_slots('c', n)}) "
                + " UNION ".join(arms) + ";")

    statements = []
    # BEFORE INSERT: probe every unique key the new row holds.
    statements += _rm_trigger(
        f"{stem}_bi", f"BEFORE INSERT ON {t}",
        f"{gate}{_rm_filter(table, 'NEW')}",
        ["DELETE FROM accounting_insert_probe;", probes("insert")])
    # AFTER INSERT: displaced images, counts, the insert event.
    body = _rm_after_body(table, "insert")
    alias = table.stem in _RM_ALIAS_GROUPS
    if alias:
        body += _rm_alias_displaced(table, "insert")
        body += _rm_alias_inc(table, "NEW")
    if count is not None:
        body.append(
            "UPDATE read_model_counts SET n = n + 1"
            f" WHERE count_key = '{count}' AND seeded = 1"
            f"{_rm_filter(table, 'NEW')};")
    body.append(_rm_feed_insert(
        table, op=event("insert"), old=None, new="NEW", row_id="NEW.rowid",
        old_row_id="NULL", where=f"{ready}{_rm_filter(table, 'NEW')}"))
    body.append(_rm_head(table, f"{ready}{_rm_filter(table, 'NEW')}"))
    body.append("DELETE FROM accounting_insert_probe;")
    statements += _rm_trigger(
        f"{stem}_ai", f"AFTER INSERT ON {t}",
        f"{gate}{_rm_filter(table, 'NEW')}", body)
    # AFTER DELETE.
    body = [_rm_feed_insert(
        table, op=event("delete"), old="OLD", new=None, row_id="OLD.rowid",
        old_row_id="OLD.rowid", where=ready)]
    if entry:
        body.append(
            "UPDATE accounting_feed_state SET head_seq = last_insert_rowid(),"
            " retraction_seq = retraction_seq + 1"
            f" WHERE provider = '{table.provider}' AND {ready};")
    else:
        body.append(_rm_head(table, "1"))
    if alias:
        body += _rm_alias_dec(table, "OLD")
    if count is not None:
        body.append(
            "UPDATE read_model_counts SET n = n - 1"
            f" WHERE count_key = '{count}' AND seeded = 1;")
    statements += _rm_trigger(
        f"{stem}_ad", f"AFTER DELETE ON {t}",
        f"{gate}{_rm_filter(table, 'OLD')}", body)
    # BEFORE UPDATE OF a unique key: probe NEW's changed key values held by
    # another row (the subject is never its own victim).
    key_changed = " OR ".join(f"OLD.{c} IS NOT NEW.{c}" for c in key_columns)
    statements += _rm_trigger(
        f"{stem}_bu", f"BEFORE UPDATE OF {', '.join(key_columns)} ON {t}",
        f"{gate} AND ({key_changed}){_rm_filter(table, 'OLD', 'NEW')}",
        ["DELETE FROM accounting_insert_probe;", probes("update")])
    # AFTER UPDATE OF an operand, value-change guarded (a stamp-only or an
    # unchanged identity rewrite writes nothing).
    update_of = tuple(dict.fromkeys(
        (*(("id",) if table.id_key else ()), *table.operands)))
    changed = " OR ".join(f"OLD.{c} IS NOT NEW.{c}" for c in update_of)
    body = _rm_after_body(table, "update")
    if alias:
        kind_, root_col, native_col = _RM_ALIAS_GROUPS[table.stem]
        moved = (f"OLD.{root_col} IS NOT NEW.{root_col}"
                 f" OR OLD.{native_col} IS NOT NEW.{native_col}")
        body += _rm_alias_displaced(table, "update")
        body += [statement.replace(" WHERE ", f" WHERE ({moved}) AND ", 1)
                 for statement in _rm_alias_dec(table, "OLD")]
        body += [statement.replace(" WHERE ", f" WHERE ({moved}) AND ", 1)
                 for statement in _rm_alias_inc(table, "NEW")]
    if count is not None and table.image_filter is not None:
        body.append(
            "UPDATE read_model_counts SET n = n + (NEW.source = 'codex')"
            " - (OLD.source = 'codex')"
            f" WHERE count_key = '{count}' AND seeded = 1"
            " AND OLD.source IS NOT NEW.source;")
    body.append(_rm_feed_insert(
        table, op=event("update"), old="OLD", new="NEW", row_id="NEW.rowid",
        old_row_id="OLD.rowid", where=ready))
    body.append(_rm_head(table, ready))
    body.append("DELETE FROM accounting_insert_probe;")
    statements += _rm_trigger(
        f"{stem}_au", f"AFTER UPDATE OF {', '.join(update_of)} ON {t}",
        f"{gate} AND ({changed}){_rm_filter(table, 'OLD', 'NEW')}", body)
    return statements


def _rm_basename(image: str) -> str:
    """The text after the last ``/`` of ``{image}.path``, in SQL."""
    return (f"substr({image}.path, length(rtrim({image}.path,"
            f" replace({image}.path, '/', ''))) + 1)")


def _rm_rebuild_transition(provider: str, origin: str) -> str:
    """Set ``rebuilding`` with a fresh token, re-mint the epoch, write one
    ``full`` row, count the bulk clear once and unseed the counts."""
    keys = ", ".join(
        f"'{table.count_key}'" for table in ACCOUNTING_FED_TABLES
        if table.provider == provider and table.count_key is not None)
    return (
        "UPDATE accounting_provider_state SET state = 'rebuilding',"
        f" rebuild_token = {_RM_TOKEN}, rebuild_origin = '{origin}',"
        f" changed_at = {_RM_NOW} WHERE provider = '{provider}';\n"
        f" UPDATE accounting_feed_state SET feed_epoch = {_RM_TOKEN},"
        " retraction_seq = retraction_seq + 1"
        f" WHERE provider = '{provider}';\n"
        " INSERT INTO accounting_change_feed (captured_at, provider,"
        f" source_table, op) SELECT {_RM_NOW}, '{provider}', 'cache_meta',"
        " 'full';\n"
        " UPDATE accounting_feed_state SET head_seq = last_insert_rowid()"
        f" WHERE provider = '{provider}';\n"
        " UPDATE read_model_counts SET seeded = 0"
        f" WHERE count_key IN ({keys});")


def _rm_readiness_triggers() -> "list[str]":
    """Codex clear/completion and the conservative Claude fence (§5.1)."""
    verdicts = ", ".join(f"'{key}'" for key in ACCOUNTING_CLAUDE_VERDICT_KEYS)
    claude_fenced = (
        "(SELECT state FROM accounting_provider_state"
        " WHERE provider = 'claude') = 'rebuilding'"
        " AND (SELECT rebuild_origin FROM accounting_provider_state"
        " WHERE provider = 'claude') = 'fence'")
    claude_ready = (
        "UPDATE accounting_provider_state SET state = 'ready',"
        f" changed_at = {_RM_NOW} WHERE provider = 'claude';")
    statements = []
    for suffix, event in (("ins", "INSERT"), ("upd", "UPDATE")):
        statements.append(f"DROP TRIGGER IF EXISTS trg_rm_codex_clear_{suffix}")
        statements.append(
            f"CREATE TRIGGER trg_rm_codex_clear_{suffix}\n"
            f" AFTER {event} ON cache_meta\n"
            f" WHEN NEW.key = '{ACCOUNTING_CODEX_CLEAR_KEY}' AND {_RM_ARMED}\n"
            f" BEGIN\n {_rm_rebuild_transition('codex', 'clear')}\n END")
    statements.append("DROP TRIGGER IF EXISTS trg_rm_codex_complete")
    statements.append(
        "CREATE TRIGGER trg_rm_codex_complete\n AFTER INSERT ON cache_meta\n"
        f" WHEN NEW.key = '{ACCOUNTING_CODEX_COMPLETION_KEY}' AND {_RM_ARMED}"
        " AND (SELECT state FROM accounting_provider_state"
        " WHERE provider = 'codex') = 'rebuilding'\n BEGIN\n"
        " UPDATE accounting_provider_state SET state = 'ready',"
        f" changed_at = {_RM_NOW} WHERE provider = 'codex';\n END")
    statements.append("DROP TRIGGER IF EXISTS trg_rm_claude_fence")
    statements.append(
        "CREATE TRIGGER trg_rm_claude_fence\n AFTER DELETE ON cache_meta\n"
        f" WHEN OLD.key IN ({verdicts}) AND {_RM_ARMED}"
        f" AND {_RM_NO_WRITER_MARKER}\n"
        f" BEGIN\n {_rm_rebuild_transition('claude', 'fence')}\n END")
    for suffix, event in (("ins", "INSERT"), ("upd", "UPDATE")):
        statements.append(
            f"DROP TRIGGER IF EXISTS trg_rm_claude_fence_complete_{suffix}")
        statements.append(
            f"CREATE TRIGGER trg_rm_claude_fence_complete_{suffix}\n"
            f" AFTER {event} ON cache_meta\n"
            f" WHEN NEW.key IN ({verdicts}) AND {_RM_ARMED}"
            f" AND {_RM_NO_WRITER_MARKER} AND {claude_fenced}\n"
            f" BEGIN\n {claude_ready}\n END")
    return statements


def _rm_guarded_triggers() -> "list[str]":
    """Alias-recency and cursor-fact triggers (spec §5.1 "two bounded
    exceptions"). Each costs one indexed probe when it has nothing to do."""
    gate = f"{_RM_ARMED} AND {_RM_UNSUPPRESSED}"
    head = ("UPDATE accounting_feed_state SET head_seq = last_insert_rowid()"
            " WHERE provider = 'codex';")
    basename = _rm_basename("NEW")
    return [
        # A thread with more than one alias changed recency: its two winners
        # may change, which the projector recomputes (the presentation order
        # decodes project metadata, which SQL cannot). "More than one alias"
        # is one primary-key probe of ``codex_alias_count`` (ruling 1).
        "DROP TRIGGER IF EXISTS trg_rm_codex_thread_alias",
        "CREATE TRIGGER trg_rm_codex_thread_alias\n"
        " AFTER UPDATE OF last_seen_utc ON codex_conversation_threads\n"
        f" WHEN {gate} AND OLD.last_seen_utc IS NOT NEW.last_seen_utc"
        " AND (SELECT n FROM codex_alias_count WHERE kind = 'thread'"
        " AND root_key = NEW.source_root_key"
        " AND native_id = NEW.native_thread_id) > 1\n BEGIN\n"
        " INSERT INTO accounting_change_feed (captured_at, provider,"
        " source_table, op, row_id, n0, n1, n2)"
        f" SELECT {_RM_NOW}, 'codex', 'codex_alias_winner', 'scope',"
        " NEW.rowid, NEW.source_root_key, NEW.native_thread_id,"
        " NEW.conversation_key;\n"
        f" {head}\n END",
        "DROP TRIGGER IF EXISTS trg_rm_codex_file_alias",
        "CREATE TRIGGER trg_rm_codex_file_alias\n"
        " AFTER UPDATE OF last_ingested_at ON codex_session_files\n"
        f" WHEN {gate} AND OLD.last_ingested_at IS NOT NEW.last_ingested_at"
        " AND NEW.last_native_thread_id IS NOT NULL"
        " AND NEW.last_native_thread_id != ''"
        " AND (SELECT n FROM codex_alias_count WHERE kind = 'file'"
        " AND root_key = NEW.source_root_key"
        " AND native_id = NEW.last_native_thread_id) > 1\n BEGIN\n"
        " INSERT INTO accounting_change_feed (captured_at, provider,"
        " source_table, op, row_id, n0, n1, n2)"
        f" SELECT {_RM_NOW}, 'codex', 'codex_alias_winner', 'scope',"
        " NEW.rowid, NEW.source_root_key, NEW.last_native_thread_id,"
        " NEW.path;\n"
        f" {head}\n END",
        # A cursor whose basename has a retired copy advanced: refresh the
        # stored facts in place and name the basename in a scope row.
        "DROP TRIGGER IF EXISTS trg_rm_codex_cursor_facts",
        "CREATE TRIGGER trg_rm_codex_cursor_facts\n"
        " AFTER UPDATE OF last_byte_offset ON codex_session_files\n"
        f" WHEN {gate} AND OLD.last_byte_offset IS NOT NEW.last_byte_offset"
        " AND EXISTS (SELECT 1 FROM codex_retired_copies AS retired"
        f" WHERE retired.basename = {basename})\n BEGIN\n"
        " UPDATE codex_retired_copies SET last_byte_offset ="
        " NEW.last_byte_offset WHERE path = NEW.path;\n"
        " DELETE FROM codex_cursor_facts"
        f" WHERE basename = {basename} AND path = NEW.path;\n"
        " INSERT INTO codex_cursor_facts (generation, basename, path,"
        " root_key, last_byte_offset)"
        f" SELECT DISTINCT retired.generation, {basename}, NEW.path,"
        " NEW.source_root_key, NEW.last_byte_offset"
        " FROM codex_retired_copies AS retired"
        f" WHERE retired.basename = {basename}"
        " AND NOT EXISTS (SELECT 1 FROM codex_retired_copies AS self"
        " WHERE self.path = NEW.path"
        " AND self.generation = retired.generation);\n"
        " INSERT INTO accounting_change_feed (captured_at, provider,"
        " source_table, op, row_id, o0, o1, o2, n0, n1, n2)"
        f" SELECT {_RM_NOW}, 'codex', 'codex_cursor_facts', 'scope',"
        f" NEW.rowid, {basename}, OLD.path, OLD.last_byte_offset,"
        f" {basename}, NEW.path, NEW.last_byte_offset;\n"
        f" {head}\n END",
    ]


def _rm_all_triggers() -> "tuple[tuple[str, tuple, str | None], ...]":
    """Every 054 trigger statement with the base columns it needs and the
    provider it serves (``None``: every shape carries it)."""
    out = []
    for table in ACCOUNTING_FED_TABLES:
        needs = frozenset(table.operands) | frozenset(
            c for key in table.unique_keys for c in key)
        for statement in _rm_entry_triggers(table):
            out.append((statement, (table.table, needs), table.provider))
    for statement in _rm_readiness_triggers():
        out.append((statement, ("cache_meta", frozenset({"key"})), None))
    guarded = _rm_guarded_triggers()
    for statement in guarded[:2]:
        out.append((statement, ("codex_conversation_threads", frozenset(
            {"last_seen_utc", "source_root_key", "native_thread_id",
             "conversation_key"})), None))
    for statement in guarded[2:]:
        out.append((statement, ("codex_session_files", frozenset(
            {"last_ingested_at", "last_native_thread_id", "source_root_key",
             "path", "last_byte_offset"})), None))
    return tuple(out)


_ACCOUNTING_READ_MODEL_TRIGGER_PLAN = _rm_all_triggers()
#: Every trigger statement (DROP IF EXISTS then CREATE), discoverable by the
#: schema-delivery scanner as module-level literal strings.
_ACCOUNTING_READ_MODEL_TRIGGER_DDL: "tuple[str, ...]" = tuple(
    statement for statement, _needs, _provider
    in _ACCOUNTING_READ_MODEL_TRIGGER_PLAN)
_ACCOUNTING_READ_MODEL_TRIGGER_NEEDS: "tuple[tuple[str, frozenset], ...]" = (
    tuple(needs for _statement, needs, _provider
          in _ACCOUNTING_READ_MODEL_TRIGGER_PLAN))
#: #1144 S1 spec §6.6.3: the provider each trigger statement serves, or
#: ``None`` for a trigger every shape carries. A statement whose provider is
#: outside the delivered shape runs only its ``DROP TRIGGER IF EXISTS``.
_ACCOUNTING_READ_MODEL_TRIGGER_PROVIDERS: "tuple[str | None, ...]" = tuple(
    provider for _statement, _needs, provider
    in _ACCOUNTING_READ_MODEL_TRIGGER_PLAN)

_RM_OBJECT_NAME = re.compile(
    r"CREATE\s+(TABLE|UNIQUE\s+INDEX|INDEX|TRIGGER)\s+(?:IF\s+NOT\s+EXISTS\s+)?"
    r"(\w+)")


def _rm_objects() -> "tuple[tuple[str, str], ...]":
    out = []
    for statement in (*_ACCOUNTING_READ_MODEL_TABLE_DDL,
                      *_ACCOUNTING_READ_MODEL_TRIGGER_DDL):
        match = _RM_OBJECT_NAME.match(statement)
        if match is None:
            continue
        kind = match.group(1).split()[-1].lower()
        out.append((kind, match.group(2)))
    return tuple(out)


#: Every table, index and trigger migration 054 delivers, in creation order.
ACCOUNTING_READ_MODEL_OBJECTS: "tuple[tuple[str, str], ...]" = _rm_objects()
ACCOUNTING_READ_MODEL_TABLES: "tuple[str, ...]" = tuple(
    name for kind, name in ACCOUNTING_READ_MODEL_OBJECTS if kind == "table")
ACCOUNTING_READ_MODEL_TRIGGERS: "tuple[str, ...]" = tuple(
    name for kind, name in ACCOUNTING_READ_MODEL_OBJECTS if kind == "trigger")
#: Which provider each fed-table trigger serves (absent: every shape).
_ACCOUNTING_READ_MODEL_TRIGGER_PROVIDER_BY_NAME: "dict[str, str]" = {
    _RM_OBJECT_NAME.match(statement).group(2): provider
    for statement, provider in zip(_ACCOUNTING_READ_MODEL_TRIGGER_DDL,
                                   _ACCOUNTING_READ_MODEL_TRIGGER_PROVIDERS)
    if provider is not None and statement.startswith("CREATE")
}

#: #1144 S1 spec §6.6.2: the frozen inventory migration 054 delivered (its
#: tables, indexes and triggers, in creation order), never the live registry.
#: 054's golden, its replay and the arm-time completeness check read it, so
#: a later provider's objects cannot make a legacy store look incomplete.
_054_OBJECT_NAMES: "tuple[str, ...]" = (
    "accounting_feed_state", "accounting_provider_state",
    "accounting_change_feed", "idx_accounting_change_feed_provider",
    "accounting_insert_probe", "accounting_feed_consumers",
    "read_model_generations", "idx_read_model_generations_active",
    "read_model_generation_leases", "accounting_contrib",
    "idx_accounting_contrib_first", "idx_accounting_contrib_last",
    "accounting_rollup", "claude_entry_order", "codex_entry_order",
    "idx_codex_entry_order_root_time", "idx_codex_entry_order_account_time",
    "claude_session_proj", "idx_claude_session_proj_last",
    "codex_session_proj", "idx_codex_session_proj_last", "claude_path_state",
    "idx_claude_path_state_session_first",
    "idx_claude_path_state_session_last",
    "idx_claude_path_state_project_first",
    "idx_claude_path_state_project_last", "accounting_membership",
    "claude_path_bucket", "idx_claude_path_bucket_reverse",
    "claude_project_activity", "idx_claude_project_activity_window",
    "idx_claude_project_activity_path", "claude_orphan_paths",
    "codex_metadata_class", "idx_codex_metadata_class_project",
    "codex_alias_count", "codex_alias_winner", "codex_retired_copies",
    "idx_codex_retired_copies_basename", "idx_codex_retired_copies_path",
    "codex_cursor_facts", "idx_codex_cursor_facts_path",
    "codex_crossing_marginals", "idx_codex_crossing_marginals_end",
    "idx_codex_crossing_marginals_open", "read_model_scope_revisions",
    "read_model_fences", "read_model_frozen_publication", "read_model_counts",
    "idx_accounting_contrib_closed", "idx_accounting_rollup_closed",
    "idx_claude_entry_order_closed", "idx_codex_entry_order_closed",
    "idx_claude_session_proj_closed", "idx_codex_session_proj_closed",
    "idx_claude_path_state_closed", "idx_accounting_membership_closed",
    "idx_claude_project_activity_closed", "idx_claude_orphan_paths_closed",
    "idx_codex_metadata_class_closed", "idx_codex_alias_winner_closed",
    "idx_codex_crossing_marginals_closed",
    "idx_read_model_scope_revisions_closed", "trg_rm_claude_entries_bi",
    "trg_rm_claude_entries_ai", "trg_rm_claude_entries_ad",
    "trg_rm_claude_entries_bu", "trg_rm_claude_entries_au",
    "trg_rm_codex_entries_bi", "trg_rm_codex_entries_ai",
    "trg_rm_codex_entries_ad", "trg_rm_codex_entries_bu",
    "trg_rm_codex_entries_au", "trg_rm_claude_files_bi",
    "trg_rm_claude_files_ai", "trg_rm_claude_files_ad",
    "trg_rm_claude_files_bu", "trg_rm_claude_files_au",
    "trg_rm_codex_files_bi", "trg_rm_codex_files_ai", "trg_rm_codex_files_ad",
    "trg_rm_codex_files_bu", "trg_rm_codex_files_au",
    "trg_rm_codex_threads_bi", "trg_rm_codex_threads_ai",
    "trg_rm_codex_threads_ad", "trg_rm_codex_threads_bu",
    "trg_rm_codex_threads_au", "trg_rm_codex_roots_bi",
    "trg_rm_codex_roots_ai", "trg_rm_codex_roots_ad", "trg_rm_codex_roots_bu",
    "trg_rm_codex_roots_au", "trg_rm_codex_incarnations_bi",
    "trg_rm_codex_incarnations_ai", "trg_rm_codex_incarnations_ad",
    "trg_rm_codex_incarnations_bu", "trg_rm_codex_incarnations_au",
    "trg_rm_codex_file_accounts_bi", "trg_rm_codex_file_accounts_ai",
    "trg_rm_codex_file_accounts_ad", "trg_rm_codex_file_accounts_bu",
    "trg_rm_codex_file_accounts_au", "trg_rm_codex_window_attr_bi",
    "trg_rm_codex_window_attr_ai", "trg_rm_codex_window_attr_ad",
    "trg_rm_codex_window_attr_bu", "trg_rm_codex_window_attr_au",
    "trg_rm_codex_quota_bi", "trg_rm_codex_quota_ai", "trg_rm_codex_quota_ad",
    "trg_rm_codex_quota_bu", "trg_rm_codex_quota_au", "trg_rm_codex_clear_ins",
    "trg_rm_codex_clear_upd", "trg_rm_codex_complete", "trg_rm_claude_fence",
    "trg_rm_claude_fence_complete_ins", "trg_rm_claude_fence_complete_upd",
    "trg_rm_codex_thread_alias", "trg_rm_codex_file_alias",
    "trg_rm_codex_cursor_facts",
)


def accounting_read_model_object_names(
    providers: "tuple[str, ...]",
) -> "tuple[str, ...]":
    """The read-model objects a store of shape ``providers`` holds: every
    table and index, every shape-wide trigger, and the fed-table triggers of
    the providers in the shape."""
    return tuple(
        name for kind, name in ACCOUNTING_READ_MODEL_OBJECTS
        if kind != "trigger"
        or _ACCOUNTING_READ_MODEL_TRIGGER_PROVIDER_BY_NAME.get(
            name, providers[0]) in providers)


def _apply_accounting_read_models(
    conn: sqlite3.Connection, *, recreate: bool = False,
    providers: "tuple[str, ...]",
) -> None:
    """Install migration 054's tables, indexes and triggers (spec §5.1-§5.2).

    #1144 S1 spec §6.6.2: ``providers`` is the DDL target, required and
    explicit (``ACCOUNTING_LEGACY_PROVIDERS`` or ``ACCOUNTING_ALL_PROVIDERS``);
    it never looks at migration markers. It picks the provider CHECKs of the
    tables it creates and the fed-table triggers it creates; a trigger of a
    provider outside the target is dropped, never created. It does not write
    ``accounting_shape``: the caller that changes the shape does, in the same
    transaction (``deliver_accounting_shape``, the 054 and 059 handlers).

    Shared by ``_apply_cache_schema``, the 054 handler and the cache
    dispatcher's post-dispatch step, so fresh and upgraded stores converge.
    Tables keep ``IF NOT EXISTS`` (their rows survive an ordinary schema
    apply); triggers are dropped and re-created so a definition change never
    leaves an older body behind. ``recreate=True`` (the handler) first drops
    every 054 table and trigger: a markerless re-upgrade cannot trust a feed
    or projections written while disarmed. Triggers are created only once
    ``schema_migrations`` exists (see the region comment), and a trigger is
    skipped when its table lacks a column it reads (a legacy shape whose
    schema apply returned early). Atomic: a savepoint inside the caller's
    transaction, else an IMMEDIATE transaction of its own. Scans nothing.
    """
    if providers == ACCOUNTING_ALL_PROVIDERS:
        table_ddl = _ACCOUNTING_READ_MODEL_TABLE_DDL_ALL
    elif providers == ACCOUNTING_LEGACY_PROVIDERS:
        table_ddl = _ACCOUNTING_READ_MODEL_TABLE_DDL
    else:
        raise ValueError(f"unsupported accounting shape {providers!r}")
    if not _table_exists(conn, "cache_meta"):
        return
    own_transaction = not conn.in_transaction
    conn.execute(
        "BEGIN IMMEDIATE" if own_transaction
        else "SAVEPOINT accounting_read_models_apply")
    try:
        if recreate:
            for name in reversed(ACCOUNTING_READ_MODEL_TRIGGERS):
                conn.execute(f"DROP TRIGGER IF EXISTS {name}")
            for name in reversed(ACCOUNTING_READ_MODEL_TABLES):
                conn.execute(f"DROP TABLE IF EXISTS {name}")
        for statement in table_ddl:
            conn.execute(statement)
        # Columns added to a 054 table after an earlier 054 shape could
        # already be applied (the Part 1 fix round's consumer failure
        # record): an idempotent column guard, never a migration.
        for column, decl in (("failed_token", "TEXT"),
                             ("failed_seq", "INTEGER"),
                             ("failed_reason", "TEXT")):
            add_column_if_missing(
                conn, "accounting_feed_consumers", column, decl)
        if _table_exists(conn, "schema_migrations"):
            columns: "dict[str, set[str]]" = {}
            for statement, (table, needs), provider in zip(
                    _ACCOUNTING_READ_MODEL_TRIGGER_DDL,
                    _ACCOUNTING_READ_MODEL_TRIGGER_NEEDS,
                    _ACCOUNTING_READ_MODEL_TRIGGER_PROVIDERS):
                if provider is not None and provider not in providers:
                    if statement.startswith("DROP TRIGGER IF EXISTS "):
                        conn.execute(statement)
                    continue
                if table not in columns:
                    columns[table] = {
                        str(row[0]) for row in conn.execute(
                            "SELECT name FROM pragma_table_info(?)",
                            (table,))
                    }
                if needs <= columns[table]:
                    conn.execute(statement)
    except BaseException:
        if own_transaction:
            conn.rollback()
        else:
            conn.execute("ROLLBACK TO accounting_read_models_apply")
            conn.execute("RELEASE accounting_read_models_apply")
        raise
    if own_transaction:
        conn.commit()
    else:
        conn.execute("RELEASE accounting_read_models_apply")


def accounting_shape(conn: sqlite3.Connection) -> "tuple[str, ...]":
    """The provider set of the delivered read-model objects (#1144 S1 spec
    §6.6.2): the ``accounting_shape`` key, or the legacy pair when the key
    (or ``cache_meta`` itself) is absent."""
    try:
        row = conn.execute(
            "SELECT value FROM cache_meta WHERE key = ?",
            (ACCOUNTING_SHAPE_KEY,)).fetchone()
    except sqlite3.OperationalError:
        return ACCOUNTING_LEGACY_PROVIDERS
    if row is None or row[0] is None:
        return ACCOUNTING_LEGACY_PROVIDERS
    shape = tuple(str(row[0]).split(","))
    return (ACCOUNTING_ALL_PROVIDERS if shape == ACCOUNTING_ALL_PROVIDERS
            else ACCOUNTING_LEGACY_PROVIDERS)


def _antigravity_accounting_stamped(conn: sqlite3.Connection) -> bool:
    """The 059 marker is applied (not skipped) and ``user_version`` has
    reached 059's registry position. Read outside a write transaction, the
    version is the committed one."""
    try:
        marker = conn.execute(
            "SELECT 1 FROM schema_migrations WHERE name = ?",
            (ANTIGRAVITY_ACCOUNTING_MIGRATION,)).fetchone()
    except sqlite3.OperationalError:
        return False
    if marker is None:
        return False
    position = next(
        index for index, migration in enumerate(_CACHE_MIGRATIONS, start=1)
        if migration.name == ANTIGRAVITY_ACCOUNTING_MIGRATION)
    version = int(conn.execute("PRAGMA user_version").fetchone()[0])
    return version >= position


def accounting_admits_antigravity(conn: sqlite3.Connection) -> bool:
    """#1144 S1 spec §6.6.2: the single Antigravity admission predicate.

    True only when ``schema_migrations`` records 059 as applied, the
    committed ``user_version`` is at least 59, and ``accounting_shape`` is
    ``claude,codex,antigravity``. Trigger emission, count seeding, arming,
    ingest and query admission all use it; when it is false Antigravity is
    ``unavailable`` and Claude and Codex arm as before.
    """
    return (accounting_shape(conn) == ACCOUNTING_ALL_PROVIDERS
            and _antigravity_accounting_stamped(conn))


def _write_accounting_shape(
    conn: sqlite3.Connection, providers: "tuple[str, ...]",
) -> None:
    conn.execute(
        "INSERT INTO cache_meta (key, value) VALUES (?, ?)"
        " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (ACCOUNTING_SHAPE_KEY, ",".join(providers)))


def deliver_accounting_shape(conn: sqlite3.Connection) -> None:
    """Post-dispatch read-model delivery (#1144 S1 spec §6.6.2).

    The target is the three providers when the 059 marker is applied and
    ``user_version`` has reached it, else the legacy pair. When the recorded
    shape equals the target, missing objects are created and the triggers
    refreshed, as before. When they differ (a fresh store, whose schema
    apply ran before the dispatcher stamped 059, or an interrupted upgrade),
    the derived read-model state is reset with the target exactly as the 059
    handler's step 2 does, and the key written, in one transaction. Physical
    ledgers are untouched.
    """
    if not _table_exists(conn, "cache_meta"):
        return
    target = (ACCOUNTING_ALL_PROVIDERS if _antigravity_accounting_stamped(conn)
              else ACCOUNTING_LEGACY_PROVIDERS)
    own_transaction = not conn.in_transaction
    conn.execute(
        "BEGIN IMMEDIATE" if own_transaction
        else "SAVEPOINT accounting_shape_delivery")
    try:
        if target == ACCOUNTING_ALL_PROVIDERS:
            # The fed ledger must exist before its triggers can be created.
            _apply_antigravity_accounting_schema(conn)
        if accounting_shape(conn) == target:
            _apply_accounting_read_models(conn, providers=target)
        else:
            conn.execute("DELETE FROM cache_meta WHERE key = ?",
                         (ACCOUNTING_FEED_ARMED_KEY,))
            _apply_accounting_read_models(
                conn, recreate=True, providers=target)
            _write_accounting_shape(conn, target)
    except BaseException:
        if own_transaction:
            conn.rollback()
        else:
            conn.execute("ROLLBACK TO accounting_shape_delivery")
            conn.execute("RELEASE accounting_shape_delivery")
        raise
    if own_transaction:
        conn.commit()
    else:
        conn.execute("RELEASE accounting_shape_delivery")


# ── #1144 S1 spec §6.6.1: the Antigravity physical tables ──
#
# The attempt ledger and its evidence, delivered by ``_apply_cache_schema``
# and by migration 059 through ``_apply_antigravity_accounting_schema``. Every
# statement is ``IF NOT EXISTS``, so a re-upgrade after a version-ahead revert
# keeps every existing row. Times are UTC ``…Z`` text; a counter is NULL where
# its absence is meaningful; ``pop`` is the population revision of a row's
# last change (§6.0). Physical ledgers: no read-model reset ever touches them.
ANTIGRAVITY_ACCOUNTING_DDL: "tuple[str, ...]" = (
    "CREATE TABLE IF NOT EXISTS antigravity_lineages ("
    " lineage_root_key TEXT PRIMARY KEY,"
    " origin_path TEXT NOT NULL,"
    " origin_n INTEGER NOT NULL,"
    " created_utc TEXT,"
    " UNIQUE (origin_path, origin_n))",
    "CREATE TABLE IF NOT EXISTS antigravity_profiles ("
    " profile_id INTEGER PRIMARY KEY,"
    " canonical_path TEXT NOT NULL,"
    " state TEXT CHECK (state IN ('active', 'retired')),"
    " lineage_root_key TEXT,"
    " lineage_evidence TEXT,"
    " present INTEGER NOT NULL,"
    " last_walk_seq INTEGER NOT NULL,"
    " pop INTEGER NOT NULL,"
    " first_seen_utc TEXT,"
    " last_seen_utc TEXT)",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_antigravity_profiles_active_path"
    " ON antigravity_profiles (canonical_path) WHERE state = 'active'",
    "CREATE TABLE IF NOT EXISTS antigravity_roots ("
    " root_path TEXT PRIMARY KEY,"
    " profile_id INTEGER,"
    " role TEXT CHECK (role IN ('app', 'cli', 'ide', 'backup', 'override')),"
    " last_walk_seq INTEGER,"
    " last_outcome TEXT"
    " CHECK (last_outcome IN ('ok', 'absent', 'store_unreadable')),"
    " store_count INTEGER,"
    " pop INTEGER)",
    "CREATE TABLE IF NOT EXISTS antigravity_root_aliases ("
    " alias_path TEXT PRIMARY KEY,"
    " source_id INTEGER NULL,"
    " root_path TEXT NULL,"
    " evidence TEXT,"
    " recorded_utc TEXT)",
    "CREATE TABLE IF NOT EXISTS antigravity_sources ("
    " source_id INTEGER PRIMARY KEY,"
    " profile_id INTEGER NOT NULL,"
    " root_path TEXT,"
    " kind TEXT CHECK (kind IN ('conversation_db', 'planner_mirror')),"
    " canonical_path TEXT UNIQUE,"
    " native_conversation_id TEXT,"
    " current_image_seq INTEGER,"
    " current_fingerprint TEXT,"
    " decoder_revision INTEGER,"
    " present INTEGER NOT NULL DEFAULT 1,"
    " last_walk_seq INTEGER NOT NULL,"
    " last_probe_outcome TEXT,"
    " last_probe_walk_seq INTEGER,"
    " last_probe_utc TEXT,"
    " pop INTEGER)",
    "CREATE TABLE IF NOT EXISTS antigravity_images ("
    " source_id INTEGER NOT NULL,"
    " image_seq INTEGER NOT NULL,"
    " walk_seq INTEGER NOT NULL,"
    " superseded INTEGER NOT NULL DEFAULT 0,"
    " fingerprint TEXT,"
    " endpoint_kind TEXT"
    " CHECK (endpoint_kind IN ('empty', 'published', 'main_only')),"
    " installed_utc TEXT,"
    " PRIMARY KEY (source_id, image_seq))",
    "CREATE TABLE IF NOT EXISTS antigravity_image_members ("
    " source_id INTEGER NOT NULL,"
    " image_seq INTEGER NOT NULL,"
    " observation_id INTEGER NOT NULL,"
    " role TEXT,"
    " PRIMARY KEY (source_id, image_seq, observation_id))",
    # #1144 S1 F-5: deliberately single-column. A composite
    # (observation_id, image_seq) index removes the newest-membership
    # sort, but measured on the §11.3 workload it regressed hook latency
    # (pair-1 max +253/+260 ms over A, past the 250 ms limit) and produced
    # 121-206 ms install/drain holds. Bounding the membership set that
    # sort reads is ANTIGRAVITY-S3's pruning residual.
    "CREATE INDEX IF NOT EXISTS idx_antigravity_image_members_observation"
    " ON antigravity_image_members (observation_id)",
    "CREATE TABLE IF NOT EXISTS antigravity_conversations ("
    " conversation_key TEXT PRIMARY KEY,"
    " lineage_root_key TEXT NOT NULL,"
    " native_conversation_id TEXT NOT NULL,"
    " workspace_folder TEXT,"
    " git_root TEXT,"
    " branch TEXT,"
    " parent_native_id TEXT,"
    " parent_conversation_key TEXT,"
    " parent_edge TEXT CHECK (parent_edge IN ('verified', 'unverified')),"
    " evidence_observation_id INTEGER,"
    " pop INTEGER,"
    " first_seen_utc TEXT,"
    " UNIQUE (lineage_root_key, native_conversation_id))",
    "CREATE TABLE IF NOT EXISTS antigravity_attempts ("
    " id INTEGER PRIMARY KEY,"
    " lineage_root_key TEXT NOT NULL,"
    " native_conversation_id TEXT NOT NULL,"
    " response_id TEXT NOT NULL CHECK (response_id <> ''),"
    " conversation_key TEXT,"
    " timestamp_utc TEXT NULL,"
    " time_state TEXT"
    " CHECK (time_state IN ('resolved', 'ambiguous', 'missing')),"
    " timestamp_provenance TEXT,"
    " model TEXT,"
    " model_enum TEXT,"
    " input_tokens INTEGER,"
    " output_tokens INTEGER,"
    " cache_write_tokens INTEGER,"
    " cache_read_tokens INTEGER,"
    " thinking_tokens INTEGER,"
    " visible_output_tokens INTEGER,"
    " lane_presence INTEGER NOT NULL,"
    " lane_conflict INTEGER NOT NULL,"
    " vector_state TEXT CHECK (vector_state IN ('supported', 'incompatible')),"
    " origin TEXT CHECK (origin IN ('generation', 'retry', 'step')),"
    " selected_observation_id INTEGER,"
    " conflict INTEGER NOT NULL DEFAULT 0,"
    " account_key TEXT NOT NULL DEFAULT 'unattributed',"
    " first_seen_utc TEXT,"
    " UNIQUE (lineage_root_key, native_conversation_id, response_id))",
    "CREATE INDEX IF NOT EXISTS idx_antigravity_attempts_time"
    " ON antigravity_attempts (timestamp_utc)",
    "CREATE INDEX IF NOT EXISTS idx_antigravity_attempts_conversation"
    " ON antigravity_attempts (conversation_key)",
    "CREATE INDEX IF NOT EXISTS idx_antigravity_attempts_lineage_time"
    " ON antigravity_attempts (lineage_root_key, timestamp_utc)",
    # The observation identity columns are NOT NULL so the UNIQUE identity
    # holds (SQLite's UNIQUE admits any number of NULL-bearing rows).
    "CREATE TABLE IF NOT EXISTS antigravity_observations ("
    " id INTEGER PRIMARY KEY,"
    " source_id INTEGER NOT NULL,"
    " record_kind TEXT NOT NULL"
    " CHECK (record_kind IN ('generation', 'step', 'mirror')),"
    " record_position INTEGER NOT NULL,"
    " usage_slot TEXT NOT NULL,"
    " evidence TEXT NOT NULL,"
    " code TEXT,"
    " attempt_id INTEGER,"
    " kind_rank INTEGER,"
    " timestamp_utc TEXT,"
    " timestamp_provenance TEXT,"
    " model TEXT,"
    " model_enum TEXT,"
    " input_tokens INTEGER,"
    " output_tokens INTEGER,"
    " cache_write_tokens INTEGER,"
    " cache_read_tokens INTEGER,"
    " thinking_tokens INTEGER,"
    " visible_output_tokens INTEGER,"
    " lane_presence INTEGER,"
    " vector_state TEXT,"
    " first_walk_seq INTEGER,"
    " UNIQUE (source_id, record_kind, record_position, usage_slot,"
    " evidence))",
    # #1144 S1 F15: an attempt's retained observations are re-read on every
    # recompute under the install locks; without this every recompute of an
    # existing attempt scanned the whole table.
    "CREATE INDEX IF NOT EXISTS idx_antigravity_observations_attempt"
    " ON antigravity_observations (attempt_id)",
    "CREATE TABLE IF NOT EXISTS antigravity_walks ("
    " walk_seq INTEGER PRIMARY KEY,"
    " selection_digest TEXT NOT NULL,"
    " roots_digest TEXT,"
    " cache_incarnation TEXT NOT NULL,"
    " rebuild_token TEXT,"
    " state TEXT"
    " CHECK (state IN ('running', 'complete', 'incomplete', 'superseded')),"
    " incomplete_reason TEXT,"
    " population_seq_at_finish INTEGER,"
    " feed_head_at_finish INTEGER,"
    " started_utc TEXT,"
    " finished_utc TEXT)",
    "CREATE INDEX IF NOT EXISTS idx_antigravity_walks_selection"
    " ON antigravity_walks (selection_digest, state, walk_seq)",
)
#: Every §6.6.1 object, for the schema-delivery registry.
ANTIGRAVITY_ACCOUNTING_OBJECTS: "tuple[tuple[str, str], ...]" = tuple(
    (match.group(1).split()[-1].lower(), match.group(2))
    for match in (_RM_OBJECT_NAME.match(statement)
                  for statement in ANTIGRAVITY_ACCOUNTING_DDL))


def _apply_antigravity_accounting_schema(conn: sqlite3.Connection) -> None:
    """Create every §6.6.1 Antigravity table and index (``IF NOT EXISTS``).

    Shared by ``_apply_cache_schema`` and migration 059. Runs inside the
    caller's transaction and never commits; existing rows survive.
    """
    for statement in ANTIGRAVITY_ACCOUNTING_DDL:
        conn.execute(statement)


#: #1261: a source of the conversation belongs to an earlier profile of
#: another lineage at the path of one of this lineage's profiles.
_ANTIGRAVITY_TAKEN_OVER_SQL = (
    "SELECT 1 FROM antigravity_sources s JOIN antigravity_profiles earlier"
    " ON earlier.profile_id = s.profile_id JOIN antigravity_profiles mine"
    " ON mine.canonical_path = earlier.canonical_path"
    " AND mine.profile_id > earlier.profile_id"
    " WHERE s.native_conversation_id = ? AND mine.lineage_root_key = ?"
    " AND earlier.lineage_root_key <> mine.lineage_root_key LIMIT 1")

#: #1261: every (number, name) pair of the conversation in the lineage's own
#: sources, and whether a counted call's own primary usage carries it. The
#: join order is fixed: the sources are few, and each one's observations are
#: a prefix of their unique index.
_ANTIGRAVITY_NAME_EVIDENCE_SQL = (
    "SELECT o.model_enum, o.model,"
    " MAX(o.kind_rank = 3 AND o.attempt_id IS NOT NULL)"
    " FROM antigravity_sources s CROSS JOIN antigravity_profiles p"
    " ON p.profile_id = s.profile_id CROSS JOIN antigravity_observations o"
    " ON o.source_id = s.source_id"
    " WHERE s.native_conversation_id = ? AND p.lineage_root_key = ?"
    " AND o.model_enum IS NOT NULL AND o.model IS NOT NULL"
    " GROUP BY o.model_enum, o.model")


def name_antigravity_step_calls(
    conn: sqlite3.Connection, lineage_root_key: str,
    native_conversation_id: str,
) -> int:
    """Name the calls of one conversation that only step records show, and
    return how many rows changed (#1261 spec D2, D3). Never commits.

    A step record has the model's number and no name. The conversation's own
    records name the number when all of them that carry it agree on the exact
    text and one is a counted call's own primary usage. Records are found
    through their source, never through their call: one outside every call
    can still contradict a name. Another lineage's records never count, and a
    lineage that took over the folder of an earlier one names nothing in a
    conversation the earlier one had there, because its calls may miss
    records that stay attached to the earlier lineage's.

    The evidence is read once per call of this function, not once per step
    call, so a store with many of them keeps the caller's lock hold linear.
    """
    calls = conn.execute(
        "SELECT id, model, model_enum FROM antigravity_attempts"
        " WHERE lineage_root_key = ? AND native_conversation_id = ?"
        " AND origin = 'step'",
        (lineage_root_key, native_conversation_id)).fetchall()
    if not calls:
        return 0
    scope = (native_conversation_id, lineage_root_key)
    names: "dict[str, str | None]" = {}
    if conn.execute(_ANTIGRAVITY_TAKEN_OVER_SQL, scope).fetchone() is None:
        found: "dict[str, list[tuple[str, int]]]" = {}
        for number, name, primary in conn.execute(
                _ANTIGRAVITY_NAME_EVIDENCE_SQL, scope):
            found.setdefault(number, []).append((name, primary))
        names = {number: pairs[0][0] for number, pairs in found.items()
                 if len(pairs) == 1 and pairs[0][1]}
    changes = [(names.get(number), call_id) for call_id, model, number in calls
               if names.get(number) != model]
    conn.executemany(
        "UPDATE antigravity_attempts SET model = ? WHERE id = ?", changes)
    return len(changes)


# ── #862 T4: the writer side of the 054 protocol (spec §5.1) ──
#
# Primitives the cache writers (``_cctally_cache``) call inside their OWN
# transactions; none of them commits. They are SQL against the 054 tables
# only, so they live beside the triggers whose conditions they mirror.
#
# * The writer marker ``accounting_writer_054`` and the suppression row
#   ``accounting_feed_suppress`` are transaction-local: ``accounting_writer_
#   begin`` inserts them and ``accounting_writer_end`` deletes them, with no
#   commit in between, so no other connection ever sees either row. The
#   marker keeps the conservative Claude fence (an AFTER DELETE trigger on the
#   verdict keys) for older writers only; the suppression row silences the
#   feed, scope and count triggers during an owner bulk operation, which then
#   writes its own ``full`` row through ``accounting_rebuild_transition``.
# * Every primitive is inert on a disarmed store (no 054 marker or no arm
#   key): the feed is not trusted there, and the owner phase decides
#   readiness from completion evidence when it arms.

def accounting_feed_armed(conn: sqlite3.Connection) -> bool:
    """True when the 054 marker and the arm key are both present (arming
    conditions (a) and (b)); False on any store without the 054 tables."""
    try:
        row = conn.execute(f"SELECT {_RM_ARMED}").fetchone()
    except sqlite3.OperationalError as exc:
        # #1195 6.5: inside the Claude accounting sync a busy store is not a
        # disarmed one (readiness, the rebuild transition and its completion
        # all read through here).
        if _claude_busy_propagates(exc):
            raise
        return False
    return bool(row and row[0])


def accounting_writer_begin(conn: sqlite3.Connection, *,
                            suppress: bool = False) -> None:
    """Insert the writer marker (and, for a bulk operation, the suppression
    row) inside the caller's open or implicit transaction. Never commits; the
    caller runs ``accounting_writer_end`` before its commit."""
    keys = [ACCOUNTING_WRITER_MARKER_KEY]
    if suppress:
        keys.append(ACCOUNTING_FEED_SUPPRESS_KEY)
    for key in keys:
        conn.execute(
            "INSERT INTO cache_meta(key, value) VALUES(?, '1') "
            "ON CONFLICT(key) DO NOTHING", (key,))


def accounting_writer_end(conn: sqlite3.Connection) -> None:
    """Delete the writer marker and the suppression row. Never commits."""
    conn.execute(
        "DELETE FROM cache_meta WHERE key IN (?, ?)",
        (ACCOUNTING_WRITER_MARKER_KEY, ACCOUNTING_FEED_SUPPRESS_KEY))


def accounting_provider_readiness(
    conn: sqlite3.Connection, provider: str,
) -> "tuple[str, str | None, str | None] | None":
    """``(state, rebuild_token, rebuild_origin)`` of an armed provider, or
    None when the store is disarmed or the provider has no state row."""
    if not accounting_feed_armed(conn):
        return None
    row = conn.execute(
        "SELECT state, rebuild_token, rebuild_origin"
        " FROM accounting_provider_state WHERE provider = ?",
        (provider,)).fetchone()
    return None if row is None else (row[0], row[1], row[2])


def accounting_rebuild_transition(conn: sqlite3.Connection, provider: str,
                                  origin: str = "writer") -> "str | None":
    """Perform a provider's rebuild transition in the caller's transaction:
    state ``rebuilding`` with a fresh token, a re-minted feed epoch, one
    ``full`` row, ``retraction_seq`` + 1 and the provider's counts unseeded
    (the same statements the Codex clear trigger runs). Returns the new
    token, or None on a disarmed store (nothing is written). Never commits."""
    if origin not in ACCOUNTING_REBUILD_ORIGINS:
        raise ValueError(f"unknown rebuild origin {origin!r}")
    if accounting_provider_readiness(conn, provider) is None:
        return None
    for statement in _rm_rebuild_transition(provider, origin).split(";\n"):
        if statement.strip():
            conn.execute(statement)
    row = conn.execute(
        "SELECT rebuild_token FROM accounting_provider_state"
        " WHERE provider = ?", (provider,)).fetchone()
    return None if row is None else row[0]


def accounting_complete_rebuild(conn: sqlite3.Connection, provider: str,
                                token: "str | None") -> bool:
    """Set ``ready`` when the provider is still ``rebuilding`` under
    ``token`` (the token the completing walk started under). Returns whether
    it changed the state. Never commits."""
    if token is None or not accounting_feed_armed(conn):
        return False
    cursor = conn.execute(
        "UPDATE accounting_provider_state SET state = 'ready',"
        f" changed_at = {_RM_NOW}"
        " WHERE provider = ? AND state = 'rebuilding' AND rebuild_token = ?",
        (provider, token))
    return cursor.rowcount == 1


def accounting_revert_readiness(conn: sqlite3.Connection, provider: str,
                                token: "str | None") -> bool:
    """Return a provider this writer had just set ``ready`` under ``token``
    to ``rebuilding`` under the same token (a withdrawn completion). The feed
    epoch is re-minted and one ``full`` row written as well: a consumer that
    enrolled during the brief ``ready`` interval must not resume after the
    next completion as if no unfed write had happened in between. Never
    commits."""
    if token is None or not accounting_feed_armed(conn):
        return False
    cursor = conn.execute(
        "UPDATE accounting_provider_state SET state = 'rebuilding',"
        f" changed_at = {_RM_NOW}"
        " WHERE provider = ? AND state = 'ready' AND rebuild_token = ?",
        (provider, token))
    if cursor.rowcount != 1:
        return False
    # A withdrawal is a retraction like any other full transition: the
    # published ``data_version`` legs move with ``retraction_seq``.
    conn.execute(
        f"UPDATE accounting_feed_state SET feed_epoch = {_RM_TOKEN},"
        " retraction_seq = retraction_seq + 1 WHERE provider = ?",
        (provider,))
    conn.execute(
        "INSERT INTO accounting_change_feed (captured_at, provider,"
        f" source_table, op) SELECT {_RM_NOW}, ?, 'cache_meta', 'full'",
        (provider,))
    conn.execute(
        "UPDATE accounting_feed_state SET head_seq = last_insert_rowid()"
        " WHERE provider = ?", (provider,))
    return True


def _apply_codex_quota_load_order_index(conn: sqlite3.Connection) -> None:
    """The general loader's ORDER BY, served by an index (#901 §5.1, T1/T3).

    Adoption (W3a, every Codex ingest including the hook), breakdown evidence,
    the projection's root loads and the CLI commands all read complete
    populations in ``source_root_key, captured_at_utc, resets_at_utc,
    source_path, line_offset`` order; without this index each one sorted its
    whole population through a temp b-tree. ``canonical_resets_at_utc`` rides
    at the end so the adoption pass's canonical-reset bound is evaluated on the
    index entry before any table row is fetched. Guarded on that column like
    idx_qws_physical_group.
    """
    columns = {
        str(row[1]) for row in conn.execute(
            "PRAGMA table_info(quota_window_snapshots)")
    }
    if "canonical_resets_at_utc" not in columns:
        return
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_qws_codex_load_order "
        "ON quota_window_snapshots(source_root_key, captured_at_utc, "
        "resets_at_utc, source_path, line_offset, canonical_resets_at_utc) "
        "WHERE source='codex'"
    )


#: Cache migration 056's indexes (#862 Task B item 3), in creation order.
CODEX_QUOTA_RECENT_READ_INDEXES = (
    "idx_qws_codex_reset_epoch", "idx_qws_codex_capture_epoch",
)


def _apply_codex_quota_recent_read_indexes(conn: sqlite3.Connection) -> None:
    """The dashboard's bounded recent quota read, served by two indexes.

    ``source.quota`` (and the two other ``active_at`` + ``max_rows`` callers)
    selects the Codex rows active at ``now`` or captured since a cutoff,
    ordered active-first and capped. Without these, every tick filtered all
    retained Codex quota history through ``unixepoch`` and sorted the
    survivors. The loader now reads the active rows from
    ``idx_qws_codex_reset_epoch`` and the closed recent rows from
    ``idx_qws_codex_capture_epoch`` in (capture, reset) order, sorting only
    each run of rows tied on both seconds by the remaining terms, and
    stopping at the cap. The tie terms (path, offset, limit key) stay out of
    the index on purpose: measured on the full-size store (372,142 Codex
    rows), carrying them made the index about 125 MiB and its build 1.25 s
    of CPU and 130 MiB of WAL, against about 8.5 MiB, 0.15 s and 9 MiB
    without them. Both key on the
    very ``unixepoch`` expressions the loader's predicates and ORDER BY use,
    so an odd spelling or an unreadable instant (NULL) is ranked exactly as
    the single statement ranked it. Pure DDL: no row is read except by the
    index builds themselves.
    """
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_qws_codex_reset_epoch "
        "ON quota_window_snapshots(unixepoch(resets_at_utc)) "
        "WHERE source='codex'"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_qws_codex_capture_epoch "
        "ON quota_window_snapshots(unixepoch(captured_at_utc), "
        "unixepoch(resets_at_utc)) WHERE source='codex'"
    )


#: Cache migration 057's index (#862 I8t): the adoption read's anchor range.
CODEX_QUOTA_ANCHOR_CAPTURE_INDEX = "idx_qws_codex_anchor_capture"


def _apply_codex_quota_anchor_capture_index(conn: sqlite3.Connection) -> None:
    """The canonical-reset range read's capture span, served by one index.

    Window-spend adoption (every Codex ingest's finalization, the dashboard's
    and the live tail's included) loads one root's windows whose canonical
    reset ``unixepoch(COALESCE(canonical_resets_at_utc, resets_at_utc))`` falls
    in a range. It streams them from ``idx_qws_codex_load_order`` in the
    loader's order, which a reset range cannot seek, so every call visited
    every retained entry of the root (372,142 at full size). The loader now
    bounds that same walk on ``captured_at_utc`` by the MIN and MAX capture of
    the rows the range admits, two covering seeks of this index on the very
    expression the range predicate uses; the partial ``WHERE`` keeps Claude
    rows out. ``source`` is the LAST column, only so the seek is covering (the
    predicate names it). It must never lead: an index led by ``source`` matches
    every ``source='codex'`` probe, and the planner then took it over
    ``idx_qws_unresolved_model`` for the unresolved-model probe and the
    observed-model backfill that end every Codex ingest (a walk of every Codex
    row instead of a handful of NULL ones). Led by ``source_root_key`` and the
    expression, it changed no other recorded quota statement's plan at full
    size. Guarded on ``canonical_resets_at_utc`` like the load-order index.
    Pure DDL: no row is read except by the index build itself.
    """
    columns = {
        str(row[1]) for row in conn.execute(
            "PRAGMA table_info(quota_window_snapshots)")
    }
    if "canonical_resets_at_utc" not in columns:
        return
    conn.execute(
        # A literal, like its siblings (not a dynamic-SQL write site); the
        # name is CODEX_QUOTA_ANCHOR_CAPTURE_INDEX.
        "CREATE INDEX IF NOT EXISTS idx_qws_codex_anchor_capture "
        "ON quota_window_snapshots(source_root_key, "
        "unixepoch(COALESCE(canonical_resets_at_utc, resets_at_utc)), "
        "captured_at_utc, source) WHERE source='codex'"
    )


CODEX_CAPTURE_EXCEPTIONS_INDEX = "idx_qws_codex_capture_exceptions"


def _apply_codex_capture_exceptions(conn: sqlite3.Connection) -> None:
    """Index only Codex captures requiring complete span parsing (#1245).

    Keep the predicate identical to _CODEX_PREFIX_CAPTURE_PROBE_SQL. The
    closure forces this partial index, so SQLite checks that implication
    at prepare time. Older stores can still lack the canonical column.
    """
    if not any(row[1] == "canonical_resets_at_utc" for row in conn.execute(
            "PRAGMA table_info(quota_window_snapshots)")):
        return
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_qws_codex_capture_exceptions "
        "ON quota_window_snapshots("
        "  source_root_key, logical_limit_key, observed_slot, window_minutes,"
        "  unixepoch(COALESCE(canonical_resets_at_utc, resets_at_utc)))"
        " WHERE source='codex'"
        "      AND NOT (substr(captured_at_utc, 1, 19) GLOB"
        "        '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]'"
        "        AND (substr(captured_at_utc, 20) IN ('Z', '+00:00')"
        "          OR (substr(captured_at_utc, 20, 1) = '.'"
        "            AND ((substr(captured_at_utc, -1) = 'Z'"
        "                  AND length(captured_at_utc) > 21"
        "                  AND rtrim(substr(captured_at_utc, 21,"
        "                                   length(captured_at_utc) - 21),"
        "                            '0123456789') = '')"
        "              OR (substr(captured_at_utc, -6) = '+00:00'"
        "                  AND length(captured_at_utc) > 26"
        "                  AND rtrim(substr(captured_at_utc, 21,"
        "                                   length(captured_at_utc) - 26),"
        "                            '0123456789') = '')))))"
    )


CODEX_UNOWNED_ENTRIES_INDEX = "idx_codex_entries_unowned"
CODEX_BARRIER_OPEN_INDEX = "idx_codex_barrier_targets_open"


def _apply_codex_hook_probe_indexes(conn: sqlite3.Connection) -> None:
    """The two rare-row probes that end every Codex ingest (#1245).

    Window-spend adoption asks for the entries no account owns yet, the
    barrier status for the targets that are not ready. Without an index over
    just those rows, each tick fetched every entry in the window and every
    target. Keep both predicates the readers' own terms, literals included:
    SQLite uses a partial index only for a query it can match to them.
    """
    if any(row[1] == "account_key" for row in conn.execute(
            "PRAGMA table_info(codex_session_entries)")):
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_codex_entries_unowned "
            "ON codex_session_entries(timestamp_utc) "
            "WHERE account_key IS NULL OR account_key = '' "
            "OR account_key = 'unattributed'")
    if _table_exists(conn, "codex_barrier_targets"):
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_codex_barrier_targets_open "
            "ON codex_barrier_targets(source_path) WHERE state <> 'ready'")


def _apply_codex_metadata_lookup_indexes(conn: sqlite3.Connection) -> None:
    """The W2 correlated lookups' indexes (#901 §5.2, T2).

    ``idx_codex_entries_root_path_time`` answers each file's and each thread's
    first accounting instant with one covering seek (the existing
    ``idx_codex_entries_root_path`` keeps serving the minimum ``id``, because
    the rowid trails its two columns). ``idx_codex_files_alias_recent`` and
    ``idx_codex_threads_recent`` hold the two queries' final orders so neither
    sorts. Each is guarded on its columns, because a legacy-shape cache can
    lack the ALTER-added ones.
    """
    def _columns(table: str) -> "set[str]":
        return {
            str(row[0]) for row in conn.execute(
                "SELECT name FROM pragma_table_info(?)", (table,))
        }

    if {"source_root_key", "source_path", "timestamp_utc"} <= _columns(
            "codex_session_entries"):
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_codex_entries_root_path_time "
            "ON codex_session_entries(source_root_key, source_path, "
            "timestamp_utc)"
        )
    if {"last_ingested_at", "path", "last_native_thread_id"} <= _columns(
            "codex_session_files"):
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_codex_files_alias_recent "
            "ON codex_session_files(last_ingested_at, path) "
            "WHERE last_native_thread_id IS NOT NULL "
            "AND last_native_thread_id != ''"
        )
    if {"last_seen_utc", "conversation_key"} <= _columns(
            "codex_conversation_threads"):
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_codex_threads_recent "
            "ON codex_conversation_threads(last_seen_utc, conversation_key)"
        )


def _apply_pricing_model_indexes(conn: sqlite3.Connection) -> None:
    """Model-first covering indexes for ``_pricing_observed_models`` (#901 §5.3).

    Both of its modes — doctor's trailing 30 days and pricing-check's whole
    history — group by model over one entries table. Covering the token columns
    lets SQLite stream the GROUP BY off the index with the timestamp filter
    evaluated on the entry; a narrower ``(model, timestamp_utc)`` index streams
    too but pays one table lookup per row, a latency regression the §6.3
    per-call-site gate would catch.
    """
    def _columns(table: str) -> "set[str]":
        return {
            str(row[0]) for row in conn.execute(
                "SELECT name FROM pragma_table_info(?)", (table,))
        }

    if {"model", "timestamp_utc", "input_tokens", "output_tokens",
            "cache_create_tokens", "cache_read_tokens"} <= _columns(
            "session_entries"):
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_entries_model_time "
            "ON session_entries(model, timestamp_utc, input_tokens, "
            "output_tokens, cache_create_tokens, cache_read_tokens)"
        )
    if {"model", "timestamp_utc", "total_tokens"} <= _columns(
            "codex_session_entries"):
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_codex_entries_model_time "
            "ON codex_session_entries(model, timestamp_utc, total_tokens)"
        )


def _apply_codex_window_attribution_read_index(conn: sqlite3.Connection) -> None:
    """The window-attribution read's order, served by an index (#901 I1/G1).

    ``_cctally_cache.load_active_window_attributions`` (every Codex ingest's
    spend reconciliation, so the dashboard and the Codex hook, and the
    attribution overlay of every quota load) returns every asserted or
    retracted weekly attribution in ``asserted_at_utc, op_id`` order; without
    this index it sorted all of them through a temp b-tree, a population that
    grows by one assertion per attributed window. ``window_minutes`` leads
    because the read's one equality filter is on it; the root, retraction and
    account predicates are evaluated along the ordered scan. ``source_root_key``
    is deliberately NOT ahead of the ordering columns: several roots share one
    global assertion order (Amendment 1 item 1, ``c901-design-2``). Guarded on
    the table's columns, because the conversations store drops the table and a
    legacy-shape cache can predate it.
    """
    columns = {
        str(row[0]) for row in conn.execute(
            "SELECT name FROM pragma_table_info(?)",
            ("codex_window_attributions",))
    }
    if {"window_minutes", "asserted_at_utc", "op_id"} <= columns:
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_codex_window_attributions_read_order "
            "ON codex_window_attributions(window_minutes ASC, asserted_at_utc ASC, "
            "op_id ASC)"
        )


# === Region 7b2: Eager cache-migration trigger (V4 — same-invocation 008 apply) ===


# #968 spec 5.3: container evidence beside each Codex cursor row. Every
# persisted key stays the LOGICAL ``.jsonl`` path; these columns record which
# physical container's content the cursor accepted. Defaults describe what an
# existing row already is: a plain file whose content was accepted. No evidence
# column is backfilled by statting a file now, for the reason migration 046
# gives for device_id/inode.
_CODEX_CONTAINER_CURSOR_COLUMNS: "tuple[tuple[str, str], ...]" = (
    ("container_kind", "TEXT NOT NULL DEFAULT 'plain'"),
    ("container_path", "TEXT"),
    ("container_size_bytes", "INTEGER"),
    ("decoded_size_bytes", "INTEGER"),
    ("content_anchor_version", "INTEGER"),
    ("content_anchor", "BLOB"),
    ("content_anchor_offset", "INTEGER"),
    ("container_state", "TEXT NOT NULL DEFAULT 'accepted'"),
    ("container_state_reason", "TEXT"),
    ("pending_container_fingerprint", "TEXT"),
)
_CODEX_CONTAINER_CACHE_ONLY_COLUMNS: "tuple[tuple[str, str], ...]" = (
    ("container_resume_strikes", "INTEGER NOT NULL DEFAULT 0"),
)
#: #944 spec 5.1/5.4: the derived tables of write-time Claude cost
#: attribution. Both are journal-backed and disposable: the decisions replay
#: from `claude_cost_account` ops, the timeline from admitted Claude
#: `record-usage` observations.
_CLAUDE_ATTRIBUTION_CACHE_TABLES = (
    "claude_account_timeline", "claude_cost_decisions",
)
_CLAUDE_ATTRIBUTION_CACHE_DDL = (
    "CREATE TABLE IF NOT EXISTS claude_account_timeline ("
    " captured_at_utc TEXT NOT NULL,"
    " precision_us INTEGER NOT NULL,"
    " account_key TEXT NULL,"
    " journal_segment TEXT NOT NULL,"
    " journal_offset INTEGER NOT NULL)",
    "CREATE INDEX IF NOT EXISTS idx_claude_account_timeline_captured "
    "ON claude_account_timeline(captured_at_utc)",
    "CREATE TABLE IF NOT EXISTS claude_cost_decisions ("
    " decision_key TEXT PRIMARY KEY,"
    " form TEXT NOT NULL,"
    " msg_id TEXT,"
    " req_id TEXT,"
    " loc TEXT,"
    " byte_offset INTEGER,"
    " digest TEXT,"
    " account_key TEXT NULL,"
    " basis TEXT NOT NULL,"
    " reason TEXT NULL,"
    " rule INTEGER NOT NULL,"
    " decided_at_utc TEXT NOT NULL,"
    " record_ts_utc TEXT NULL,"
    " projection_json TEXT NULL,"
    " journal_segment TEXT NOT NULL,"
    " journal_offset INTEGER NOT NULL)",
    "CREATE INDEX IF NOT EXISTS idx_claude_cost_decisions_decided "
    "ON claude_cost_decisions(decided_at_utc)",
    "CREATE INDEX IF NOT EXISTS idx_claude_cost_decisions_loc "
    "ON claude_cost_decisions(loc, byte_offset)",
)

# === #862 I8k: the Claude cost-attribution revisions (cache 055) ===
#
# Doctor's `accounts.claude_cost_attribution` population (the evidence and
# fallback decisions a retained row links to) and its `preserved_history`
# count are functions of `claude_cost_decisions` and of the
# `attribution_decision_key`/`msg_id`/`req_id` links of `session_entries`.
# Six built-in-only triggers advance, in the writer's own transaction, a
# per-UTC-hour revision of every hour whose decisions such a write can
# change: the hour of the decision row written (OLD and NEW images), or, for
# a link write, the hour of the decision the OLD and NEW links name. A reader
# that kept an hour's aggregates under that hour's revision can therefore
# reuse them exactly while the revision stands, and re-reads only the hours
# that moved. The bucket is `substr(decided_at_utc, 1, 13)`
# (`YYYY-MM-DDTHH`) of a TEXT stamp: an hour, not a day, so a re-read under
# live ingest costs one hour's decisions, and the #944 export's burst (550K
# decisions over 37 hours on the M1 store) is never re-read whole. A stamp
# of any other storage class never qualifies under a TEXT window bound, so it
# carries no bucket. A link whose decision does not exist names no hour: the
# later insert of that decision advances its own hour.
#
# The generation (`cache_meta`) advances whenever any of the seven objects
# was missing when the shared helper ran (a fresh store, a re-upgrade, a
# rebuilt table that dropped its triggers), so a reader never matches
# revisions kept across a window in which no trigger maintained them. The full
# wipe of `session_entries` advances it for the same reason: it lifts the
# delete trigger (#1254). Every body statement is an UPDATE of the revision
# column or an INSERT ... WHERE NOT EXISTS, which no outer OR IGNORE/OR
# REPLACE can turn into a conflict. With `recursive_triggers` off an implicit
# REPLACE deletion fires no delete trigger, so no writer may REPLACE into
# either table
# (tests/test_cache_migration_055_per_migration_goldens.py refuses one).

CLAUDE_ATTRIBUTION_REVISION_TABLE = "claude_attribution_revisions"
CLAUDE_ATTRIBUTION_REVISION_GENERATION_KEY = (
    "claude_attribution_revision_generation")
CLAUDE_ATTRIBUTION_REVISION_TRIGGERS = (
    "trg_claude_attr_rev_decision_ins", "trg_claude_attr_rev_decision_del",
    "trg_claude_attr_rev_decision_upd", "trg_claude_attr_rev_entry_ins",
    "trg_claude_attr_rev_entry_del", "trg_claude_attr_rev_entry_upd",
)
#: The seven objects whose joint presence (with a valid generation) means
#: every revision has been maintained since the generation was minted.
CLAUDE_ATTRIBUTION_REVISION_OBJECTS = (
    ("table", CLAUDE_ATTRIBUTION_REVISION_TABLE),
    *(("trigger", name) for name in CLAUDE_ATTRIBUTION_REVISION_TRIGGERS),
)
#: Every decision column a doctor population or count reads.
_CLAUDE_ATTRIBUTION_REVISION_DECISION_COLUMNS = (
    "decision_key", "form", "msg_id", "req_id", "account_key", "basis",
    "reason", "decided_at_utc",
)
#: Every link column the population's two EXISTS probes read.
_CLAUDE_ATTRIBUTION_REVISION_LINK_COLUMNS = (
    "attribution_decision_key", "msg_id", "req_id",
)


_CLAUDE_ATTRIBUTION_REVISION_DROPS = (
    "DROP TRIGGER IF EXISTS trg_claude_attr_rev_decision_ins",
    "DROP TRIGGER IF EXISTS trg_claude_attr_rev_decision_del",
    "DROP TRIGGER IF EXISTS trg_claude_attr_rev_decision_upd",
    "DROP TRIGGER IF EXISTS trg_claude_attr_rev_entry_ins",
    "DROP TRIGGER IF EXISTS trg_claude_attr_rev_entry_del",
    "DROP TRIGGER IF EXISTS trg_claude_attr_rev_entry_upd",
)


def _claude_attribution_revision_ddl() -> "tuple[str, ...]":
    """DDL for the revision table and its six triggers.

    Triggers are dropped and re-created on every apply, so a definition
    change never leaves an older body behind; the table keeps IF NOT EXISTS
    and its rows survive (the caller decides whether they are trusted)."""
    # Every write names its table literally: the stats writer-surface freeze
    # (tests/test_stats_writer_surface_386.py) counts a `{...}` target as a
    # dynamic write site it cannot resolve.
    def bump_hour(hour: str, guard: str) -> "list[str]":
        """Advance (or start at 1) the revision of ``hour`` when ``guard``."""
        return [
            "UPDATE claude_attribution_revisions SET revision = revision + 1"
            f" WHERE bucket = {hour} AND {guard};",
            "INSERT INTO claude_attribution_revisions (bucket, revision)"
            f" SELECT {hour}, 1 WHERE {guard} AND NOT EXISTS (SELECT 1 FROM"
            f" claude_attribution_revisions WHERE bucket = {hour});",
        ]

    def stamp_hour(image: str) -> "list[str]":
        return bump_hour(
            f"substr({image}.decided_at_utc, 1, 13)",
            f"typeof({image}.decided_at_utc) = 'text'")

    def linked_hour(key: str) -> "list[str]":
        """Advance the hour of the decision ``key`` names, if it exists. One
        primary-key seek of `claude_cost_decisions` per statement."""
        hour = ("(SELECT substr(d.decided_at_utc, 1, 13)"
                " FROM claude_cost_decisions AS d"
                f" WHERE d.decision_key = {key}"
                " AND typeof(d.decided_at_utc) = 'text')")
        return bump_hour(hour, f"{hour} IS NOT NULL")

    def trigger(create: str, when: str, body) -> "list[str]":
        """``create`` is the literal ``CREATE TRIGGER <name> <event>`` head
        (literal, so the schema-delivery guard can discover the name); the
        drops are `_CLAUDE_ATTRIBUTION_REVISION_DROPS`."""
        return [f"{create}\n        WHEN {when}\n        BEGIN\n            "
                + "\n            ".join(body) + "\n        END"]

    decision_changed = " OR ".join(
        f"OLD.{column} IS NOT NEW.{column}"
        for column in _CLAUDE_ATTRIBUTION_REVISION_DECISION_COLUMNS)
    link_changed = " OR ".join(
        f"OLD.{column} IS NOT NEW.{column}"
        for column in _CLAUDE_ATTRIBUTION_REVISION_LINK_COLUMNS)
    return (
        *_CLAUDE_ATTRIBUTION_REVISION_DROPS,
        "CREATE TABLE IF NOT EXISTS claude_attribution_revisions ("
        " bucket TEXT NOT NULL PRIMARY KEY,"
        " revision INTEGER NOT NULL) WITHOUT ROWID",
        *trigger("CREATE TRIGGER trg_claude_attr_rev_decision_ins"
                 " AFTER INSERT ON claude_cost_decisions",
                 "typeof(NEW.decided_at_utc) = 'text'", stamp_hour("NEW")),
        *trigger("CREATE TRIGGER trg_claude_attr_rev_decision_del"
                 " AFTER DELETE ON claude_cost_decisions",
                 "typeof(OLD.decided_at_utc) = 'text'", stamp_hour("OLD")),
        *trigger("CREATE TRIGGER trg_claude_attr_rev_decision_upd"
                 " AFTER UPDATE ON claude_cost_decisions",
                 decision_changed, stamp_hour("OLD") + stamp_hour("NEW")),
        *trigger("CREATE TRIGGER trg_claude_attr_rev_entry_ins"
                 " AFTER INSERT ON session_entries",
                 "NEW.attribution_decision_key IS NOT NULL",
                 linked_hour("NEW.attribution_decision_key")),
        *trigger("CREATE TRIGGER trg_claude_attr_rev_entry_del"
                 " AFTER DELETE ON session_entries",
                 "OLD.attribution_decision_key IS NOT NULL",
                 linked_hour("OLD.attribution_decision_key")),
        *trigger("CREATE TRIGGER trg_claude_attr_rev_entry_upd"
                 " AFTER UPDATE OF attribution_decision_key, msg_id, req_id"
                 " ON session_entries",
                 f"({link_changed}) AND (OLD.attribution_decision_key"
                 " IS NOT NULL OR NEW.attribution_decision_key IS NOT NULL)",
                 linked_hour("OLD.attribution_decision_key")
                 + linked_hour("NEW.attribution_decision_key")),
    )


_CODEX_968_CACHE_TABLES = (
    "codex_prune_debt", "codex_barrier_membership", "codex_barrier_targets",
    "codex_barrier_population", "codex_barrier_certificates",
    "codex_barrier_repairs", "codex_barrier_entry_threads",
)
_CODEX_968_CONVERSATIONS_TABLES = (
    "codex_conversation_prune_debt", "codex_conversation_publications",
    "codex_conversation_published_threads",
)
#: The column list of `codex_conversation_threads`, shared by the two
#: byte-preserving thread snapshots the publication barrier keeps: a thread
#: row is copied with INSERT ... SELECT, never through JSON, so an undecodable
#: cwd/git_json (#845) survives exactly as stored.
_CODEX_THREAD_SNAPSHOT_COLUMNS_DDL = (
    " conversation_key TEXT NOT NULL PRIMARY KEY,"
    " source_root_key TEXT NOT NULL,"
    " native_thread_id TEXT NOT NULL,"
    " root_thread_id TEXT NOT NULL,"
    " parent_thread_id TEXT,"
    " source_path TEXT NOT NULL,"
    " cwd TEXT,"
    " git_json TEXT,"
    " source_kind TEXT,"
    " thread_source_json TEXT,"
    " model_provider TEXT,"
    " context_window INTEGER,"
    " first_seen_utc TEXT,"
    " last_seen_utc TEXT)"
)
_CODEX_968_CACHE_DDL = (
    "CREATE TABLE IF NOT EXISTS codex_prune_debt ("
    " source_path TEXT NOT NULL,"
    " source_root_key TEXT NOT NULL DEFAULT '',"
    " recorded_at_utc TEXT NOT NULL,"
    " PRIMARY KEY (source_path, source_root_key)) WITHOUT ROWID",
    "CREATE TABLE IF NOT EXISTS codex_barrier_membership ("
    " file_identity TEXT NOT NULL,"
    " generation_token TEXT NOT NULL,"
    " conversation_key TEXT NOT NULL,"
    " source_path TEXT NOT NULL,"
    " metadata_json TEXT,"
    " metadata_offset INTEGER,"
    " PRIMARY KEY (file_identity, generation_token, conversation_key))"
    " WITHOUT ROWID",
    "CREATE INDEX IF NOT EXISTS idx_codex_barrier_membership_conversation"
    " ON codex_barrier_membership(conversation_key)",
    "CREATE TABLE IF NOT EXISTS codex_barrier_targets ("
    " file_identity TEXT PRIMARY KEY,"
    " source_path TEXT NOT NULL,"
    " source_root_key TEXT,"
    " generation_token TEXT NOT NULL,"
    " scan_target INTEGER NOT NULL,"
    " complete_line_end INTEGER,"
    " state TEXT NOT NULL CHECK (state IN ('required','ready','suspended')),"
    " reason TEXT,"
    " accepted_generation_token TEXT,"
    " accepted_complete_line_end INTEGER)",
    # Keys are only added, or the whole table is dropped and created again, so
    # the rowids stay dense: `_codex_barrier_status` reads the last one as the
    # row count (#1245). A DELETE of single keys would break that.
    "CREATE TABLE IF NOT EXISTS codex_barrier_population ("
    " conversation_key TEXT PRIMARY KEY,"
    " required_revision INTEGER NOT NULL DEFAULT 1,"
    " entered_at_utc TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS codex_barrier_entry_threads ("
    + _CODEX_THREAD_SNAPSHOT_COLUMNS_DDL,
    "CREATE INDEX IF NOT EXISTS idx_codex_barrier_entry_threads_parent"
    " ON codex_barrier_entry_threads"
    "(source_root_key, native_thread_id, conversation_key)",
    "CREATE TABLE IF NOT EXISTS codex_barrier_certificates ("
    " conversation_key TEXT NOT NULL,"
    " revision INTEGER NOT NULL,"
    " certificate_json TEXT NOT NULL,"
    " sealed_at_utc TEXT NOT NULL,"
    " PRIMARY KEY (conversation_key, revision)) WITHOUT ROWID",
    "CREATE TABLE IF NOT EXISTS codex_barrier_repairs ("
    " conversation_key TEXT PRIMARY KEY,"
    " revision INTEGER NOT NULL,"
    " reason TEXT NOT NULL)",
)
_CODEX_968_CONVERSATIONS_DDL = (
    "CREATE TABLE IF NOT EXISTS codex_conversation_prune_debt ("
    " source_path TEXT NOT NULL,"
    " source_root_key TEXT NOT NULL DEFAULT '',"
    " recorded_at_utc TEXT NOT NULL,"
    " PRIMARY KEY (source_path, source_root_key)) WITHOUT ROWID",
    "CREATE TABLE IF NOT EXISTS codex_conversation_publications ("
    " conversation_key TEXT PRIMARY KEY,"
    " required_revision INTEGER NOT NULL DEFAULT 0,"
    " ready_certificate_revision INTEGER,"
    " published_revision INTEGER NOT NULL DEFAULT 0,"
    " legacy_uncertified INTEGER NOT NULL DEFAULT 0,"
    " updated_at_utc TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS codex_conversation_published_threads ("
    + _CODEX_THREAD_SNAPSHOT_COLUMNS_DDL,
    "CREATE INDEX IF NOT EXISTS idx_codex_published_threads_parent"
    " ON codex_conversation_published_threads"
    "(source_root_key, native_thread_id, conversation_key)",
)


class SchemaDeliveryObject(NamedTuple):
    """One re-derivable schema object declared by a version-gated apply.

    ``kind`` is one of ``table``, ``view``, ``trigger``, ``index`` or
    ``column``.  The two store registries and their structural tests cover
    every explicit object of those kinds, including virtual tables while
    excluding SQLite-created FTS shadow objects.

    A ``column`` record is named ``<table>.<column>`` and covers exactly the
    columns a schema apply declares with ``add_column_if_missing``.  Those
    are the columns whose delivery depends on the version gate, because a
    store created from scratch receives them from the CREATE TABLE body
    instead.  #682 added two such declarations with no companion migration,
    the head never moved, and every already-current store kept the old table
    shape while the shipped code assumed the new one.

    ``ensure_helper`` names the shared module-level function that owns the DDL,
    or is ``None`` when the statement is written inline in the schema body.
    ``introduced_by`` names the store migration whose handler delivers the
    object to a store already stamped at the previous head, or is ``None`` for
    the archaeologically audited frozen baseline described below.
    """

    kind: str
    name: str
    ensure_helper: "str | None"
    introduced_by: "str | None"


#: Every table, view, trigger and index ``_apply_cache_schema`` declares, and
#: how it reaches a store that is NOT newly created (#566, #580).
#:
#: The schema apply is version-gated: ``open_cache_db`` runs it only when the
#: store's ``user_version`` differs from ``len(_CACHE_MIGRATIONS)``. So an object
#: added to the schema body alone reaches new stores only — which is exactly
#: what happened to ``idx_codex_entries_root_path``, absent from a real install
#: running the release that shipped it. ``tests/test_cache_schema_delivery.py``
#: compares this registry against the schema body in both directions, so an
#: unregistered object fails a test instead of reaching users.
#:
#: THE BASELINE IS FROZEN. The ``introduced_by=None`` records are the objects
#: that predate this registry and have no index-delivery migration; requiring
#: provenance for them would mean fabricating history. A NEW object may never
#: join them: anything added from now on needs a migration, because that is the
#: only way an already-current store picks it up. The test pins every baseline
#: identity so even a same-kind remove-one/add-one substitution fails.
#: #973: the cache migration that delivers quota placement. Its applied
#: (not skipped) marker is the placement-active predicate's whole input.
CODEX_QUOTA_OCCURRENCES_MIGRATION = "062_codex_quota_occurrences"
#: #973 C9: the recovery obligation an upgraded store holds until the full
#: occurrence indexing and placement has run (cache_meta key; JSON value).
CODEX_QUOTA_OBLIGATION_KEY = "codex_quota_recovery_obligation"


#: #973 spec 5.3: the objects ``_apply_codex_quota_occurrence_schema`` owns.
CODEX_QUOTA_OCCURRENCE_OBJECTS: "tuple[tuple[str, str], ...]" = (
    ("table", "codex_quota_domains"),
    ("table", "codex_quota_identities"),
    ("table", "codex_quota_limit_keys"),
    ("table", "codex_quota_segments"),
    ("table", "codex_quota_file_identities"),
    ("table", "codex_quota_occurrences"),
    ("index", "idx_cqo_domain_key_id"),
    ("index", "idx_cqo_exceptional"),
    ("table", "codex_quota_placements"),
    ("index", "idx_cqp_transition"),
    ("index", "idx_cqp_conflict"),
    ("table", "codex_quota_dirty_domains"),
    ("table", "codex_quota_reread_debt"),
)


CACHE_REDERIVABLE_OBJECTS: "tuple[SchemaDeliveryObject, ...]" = (
    # ── frozen baseline: audited objects without handler-owned delivery DDL ──
    # Columns predating this registry's column kind. Every one was verified
    # present in a real production cache.db stamped at head 44, so the
    # baseline is an observation rather than an assumption. Several arrived
    # alongside a migration that backfilled their VALUES, but no handler owns
    # the ALTER itself, so naming one here would fail the delivery assertion.
    SchemaDeliveryObject("column", "codex_session_entries.account_key", None, None),
    SchemaDeliveryObject("column", "codex_session_entries.conversation_key", None, None),
    SchemaDeliveryObject("column", "codex_session_entries.source_root_key", None, None),
    SchemaDeliveryObject("column", "codex_session_files.account_key", None, None),
    SchemaDeliveryObject("column", "codex_session_files.last_conversation_key", None, None),
    SchemaDeliveryObject("column", "codex_session_files.last_native_thread_id", None, None),
    SchemaDeliveryObject("column", "codex_session_files.last_parent_thread_id", None, None),
    SchemaDeliveryObject("column", "codex_session_files.last_root_thread_id", None, None),
    SchemaDeliveryObject("column", "codex_session_files.last_turn_id", None, None),
    SchemaDeliveryObject("column", "codex_session_files.source_root_key", None, None),
    SchemaDeliveryObject("column", "conversation_messages.attribution_plugin", None, None),
    SchemaDeliveryObject("column", "conversation_messages.attribution_skill", None, None),
    SchemaDeliveryObject("column", "conversation_messages.search_thinking", None, None),
    SchemaDeliveryObject("column", "conversation_messages.search_tool", None, None),
    SchemaDeliveryObject("column", "conversation_messages.source_tool_use_id", None, None),
    SchemaDeliveryObject("column", "conversation_messages.stop_reason", None, None),
    SchemaDeliveryObject("column", "conversation_sessions.git_branch", None, None),
    SchemaDeliveryObject("column", "conversation_sessions.models_json", None, None),
    SchemaDeliveryObject("column", "conversation_sessions.title", None, None),
    SchemaDeliveryObject("column", "quota_window_snapshots.account_key", None, None),
    SchemaDeliveryObject("column", "quota_window_snapshots.canonical_resets_at_utc", None, None),
    SchemaDeliveryObject("column", "quota_window_snapshots.observed_model", None, None),
    SchemaDeliveryObject("column", "session_entries.account_key", None, None),
    SchemaDeliveryObject("column", "session_entries.cache_create_1h_tokens", None, None),
    SchemaDeliveryObject("column", "session_entries.cache_create_5m_tokens", None, None),
    SchemaDeliveryObject("column", "session_entries.mutation_min_ts", None, None),
    SchemaDeliveryObject("column", "session_entries.mutation_seq", None, None),
    SchemaDeliveryObject("column", "session_entries.speed", None, None),
    SchemaDeliveryObject("column", "session_files.account_key", None, None),
    SchemaDeliveryObject("column", "session_files.project_path", None, None),
    SchemaDeliveryObject("column", "session_files.session_id", None, None),
    SchemaDeliveryObject("index", "idx_codex_conv_msgs_conversation", None, None),
    SchemaDeliveryObject("index", "idx_codex_conv_msgs_source", None, None),
    SchemaDeliveryObject("index", "idx_codex_conv_rollups_recent", None, None),
    SchemaDeliveryObject("index", "idx_codex_conv_touches_source", None, None),
    SchemaDeliveryObject("index", "idx_codex_entries_conversation", None, None),
    SchemaDeliveryObject("index", "idx_codex_entries_session", None, None),
    SchemaDeliveryObject("index", "idx_codex_entries_source", None, None),
    SchemaDeliveryObject("index", "idx_codex_entries_source_root", None, None),
    SchemaDeliveryObject("index", "idx_codex_entries_timestamp", None, None),
    SchemaDeliveryObject("index", "idx_codex_entries_ts_root_conversation", None, None),
    SchemaDeliveryObject("index", "idx_codex_events_conversation", None, None),
    SchemaDeliveryObject("index", "idx_codex_events_timestamp", None, None),
    SchemaDeliveryObject("index", "idx_codex_files_conversation", None, None),
    SchemaDeliveryObject("index", "idx_codex_files_source_root", None, None),
    SchemaDeliveryObject("index", "idx_codex_threads_source_path", None, None),
    SchemaDeliveryObject("index", "idx_codex_threads_source_root", None, None),
    SchemaDeliveryObject("index", "idx_conv_session_ts", None, None),
    SchemaDeliveryObject("index", "idx_conv_session_uuid", None, None),
    SchemaDeliveryObject("index", "idx_conv_sessions_recent", None, None),
    SchemaDeliveryObject("index", "idx_conv_source", None, None),
    SchemaDeliveryObject("index", "idx_conv_turnkey", None, None),
    SchemaDeliveryObject("index", "idx_entries_dedup", None, None),
    SchemaDeliveryObject("index", "idx_entries_mutation_seq", None, None),
    SchemaDeliveryObject("index", "idx_entries_source", None, None),
    SchemaDeliveryObject("index", "idx_entries_timestamp", None, None),
    SchemaDeliveryObject("index", "idx_file_touches_path", None, None),
    SchemaDeliveryObject("index", "idx_quota_window_captured_at", None, None),
    SchemaDeliveryObject("index", "idx_quota_window_source_root", None, None),
    SchemaDeliveryObject("index", "idx_session_files_session_id", None, None),
    SchemaDeliveryObject("table", "cache_meta", None, None),
    SchemaDeliveryObject("table", "codex_conversation_events", None, None),
    SchemaDeliveryObject("table", "codex_conversation_file_touches", None, None),
    SchemaDeliveryObject("table", "codex_conversation_fts", None, None),
    SchemaDeliveryObject("table", "codex_conversation_messages", None, None),
    SchemaDeliveryObject("table", "codex_conversation_rollups", None, None),
    SchemaDeliveryObject("table", "codex_conversation_threads", None, None),
    SchemaDeliveryObject("table", "codex_session_entries", None, None),
    SchemaDeliveryObject("table", "codex_session_files", None, None),
    SchemaDeliveryObject("table", "codex_source_roots", None, None),
    SchemaDeliveryObject("table", "conversation_ai_titles", None, None),
    SchemaDeliveryObject("table", "conversation_file_touches", None, None),
    SchemaDeliveryObject("table", "conversation_fts", None, None),
    SchemaDeliveryObject("table", "conversation_messages", None, None),
    SchemaDeliveryObject("table", "conversation_sessions", None, None),
    SchemaDeliveryObject("table", "conversation_title_fts", None, None),
    SchemaDeliveryObject("table", "quota_window_snapshots", None, None),
    SchemaDeliveryObject("table", "session_entries", None, None),
    SchemaDeliveryObject("table", "session_files", None, None),
    SchemaDeliveryObject("trigger", "codex_conv_fts_ad", None, None),
    SchemaDeliveryObject("trigger", "codex_conv_fts_ai", None, None),
    SchemaDeliveryObject("trigger", "codex_conv_fts_au", None, None),
    SchemaDeliveryObject("trigger", "conv_fts_ad", None, None),
    SchemaDeliveryObject("trigger", "conv_fts_ai", None, None),
    SchemaDeliveryObject("trigger", "conv_fts_au", None, None),
    SchemaDeliveryObject("trigger", "conv_title_fts_ad", None, None),
    SchemaDeliveryObject("trigger", "conv_title_fts_ai", None, None),
    SchemaDeliveryObject("trigger", "conv_title_fts_au", None, None),
    # ── post-baseline: each migration owns the object's delivery DDL ──
    SchemaDeliveryObject(
        "column", "codex_session_files.ingest_complete", None,
        "038_codex_session_files_ingest_complete"),
    SchemaDeliveryObject(
        "column", "codex_conversation_rollups.render_revision", None,
        "045_conversation_render_revision_columns"),
    SchemaDeliveryObject(
        "column", "conversation_sessions.render_revision", None,
        "045_conversation_render_revision_columns"),
    SchemaDeliveryObject(
        "index", "idx_entries_physical", None,
        "020_session_entries_physical_unique"),
    SchemaDeliveryObject(
        "index", "idx_conversation_messages_cwd", None,
        "021_index_conversation_messages_cwd"),
    SchemaDeliveryObject(
        "index", "idx_conversation_messages_model_session", None,
        "022_index_conversation_messages_model"),
    SchemaDeliveryObject(
        "index", "idx_codex_file_accounts_root", None,
        "031_codex_file_account_map"),
    SchemaDeliveryObject(
        "index", "idx_qws_physical_group", "_apply_codex_quota_group_index",
        "048_codex_quota_physical_group_order"),
    SchemaDeliveryObject(
        "index", "idx_qws_unresolved_model",
        "_apply_codex_quota_unresolved_model_index",
        "041_codex_quota_unresolved_model_index"),
    SchemaDeliveryObject(
        "index", "idx_codex_entries_root_path",
        "_apply_codex_entries_root_path_index",
        "042_codex_entries_root_path_index"),
    SchemaDeliveryObject(
        "index", "idx_codex_window_attributions_root", None,
        "043_codex_window_attributions"),
    SchemaDeliveryObject(
        "column", "codex_session_files.device_id",
        "_apply_codex_session_file_identity",
        "046_codex_source_file_identity"),
    SchemaDeliveryObject(
        "column", "codex_session_files.inode",
        "_apply_codex_session_file_identity",
        "046_codex_source_file_identity"),
    *(SchemaDeliveryObject(
        "column", f"codex_session_files.{column}",
        "_apply_codex_container_cache_schema", "049_codex_rollout_containers")
      for column, _decl in (_CODEX_CONTAINER_CURSOR_COLUMNS
                            + _CODEX_CONTAINER_CACHE_ONLY_COLUMNS)),
    *(SchemaDeliveryObject(
        "table", table, "_apply_codex_container_cache_schema",
        "049_codex_rollout_containers")
      for table in _CODEX_968_CACHE_TABLES),
    SchemaDeliveryObject(
        "index", "idx_codex_barrier_membership_conversation",
        "_apply_codex_container_cache_schema", "049_codex_rollout_containers"),
    SchemaDeliveryObject(
        "index", "idx_codex_barrier_entry_threads_parent",
        "_apply_codex_container_cache_schema", "049_codex_rollout_containers"),
    SchemaDeliveryObject(
        "index", "idx_codex_accounting_change_mutation",
        "_apply_codex_accounting_change_ledger",
        "044_codex_accounting_change_ledger"),
    SchemaDeliveryObject(
        "table", "codex_file_accounts", None,
        "031_codex_file_account_map"),
    SchemaDeliveryObject(
        "table", "codex_file_incarnations", None,
        "031_codex_file_account_map"),
    SchemaDeliveryObject(
        "table", "quota_window_change_log",
        "_apply_codex_quota_change_ledger",
        "037_codex_quota_change_ledger"),
    SchemaDeliveryObject(
        "table", "codex_window_attributions", None,
        "043_codex_window_attributions"),
    SchemaDeliveryObject(
        "table", "codex_accounting_change_log",
        "_apply_codex_accounting_change_ledger",
        "044_codex_accounting_change_ledger"),
    SchemaDeliveryObject(
        "trigger", "trg_qws_ledger_del", "_apply_codex_quota_change_ledger",
        "037_codex_quota_change_ledger"),
    SchemaDeliveryObject(
        "trigger", "trg_qws_ledger_ins", "_apply_codex_quota_change_ledger",
        "037_codex_quota_change_ledger"),
    SchemaDeliveryObject(
        "trigger", "trg_qws_ledger_upd", "_apply_codex_quota_change_ledger",
        "037_codex_quota_change_ledger"),
    SchemaDeliveryObject(
        "trigger", "trg_codex_accounting_del",
        "_apply_codex_accounting_change_ledger",
        "044_codex_accounting_change_ledger"),
    SchemaDeliveryObject(
        "trigger", "trg_codex_accounting_file_del",
        "_apply_codex_accounting_change_ledger",
        "044_codex_accounting_change_ledger"),
    SchemaDeliveryObject(
        "trigger", "trg_codex_accounting_file_ins",
        "_apply_codex_accounting_change_ledger",
        "044_codex_accounting_change_ledger"),
    SchemaDeliveryObject(
        "trigger", "trg_codex_accounting_file_upd",
        "_apply_codex_accounting_change_ledger",
        "044_codex_accounting_change_ledger"),
    SchemaDeliveryObject(
        "trigger", "trg_codex_accounting_ins",
        "_apply_codex_accounting_change_ledger",
        "044_codex_accounting_change_ledger"),
    SchemaDeliveryObject(
        "trigger", "trg_codex_accounting_thread_del",
        "_apply_codex_accounting_change_ledger",
        "044_codex_accounting_change_ledger"),
    SchemaDeliveryObject(
        "trigger", "trg_codex_accounting_thread_ins",
        "_apply_codex_accounting_change_ledger",
        "044_codex_accounting_change_ledger"),
    SchemaDeliveryObject(
        "trigger", "trg_codex_accounting_thread_upd",
        "_apply_codex_accounting_change_ledger",
        "044_codex_accounting_change_ledger"),
    SchemaDeliveryObject(
        "trigger", "trg_codex_accounting_upd",
        "_apply_codex_accounting_change_ledger",
        "044_codex_accounting_change_ledger"),
    SchemaDeliveryObject(
        "table", "codex_quota_partition_latest",
        "_apply_codex_quota_latest_summary", "047_spill_free_read_paths"),
    SchemaDeliveryObject(
        "index", "idx_qws_partition_capture",
        "_apply_codex_quota_latest_summary", "047_spill_free_read_paths"),
    SchemaDeliveryObject(
        "trigger", "trg_qws_latest_del",
        "_apply_codex_quota_latest_summary", "047_spill_free_read_paths"),
    SchemaDeliveryObject(
        "trigger", "trg_qws_latest_ins",
        "_apply_codex_quota_latest_summary", "047_spill_free_read_paths"),
    SchemaDeliveryObject(
        "trigger", "trg_qws_latest_upd",
        "_apply_codex_quota_latest_summary", "047_spill_free_read_paths"),
    SchemaDeliveryObject(
        "index", "idx_qws_codex_load_order",
        "_apply_codex_quota_load_order_index", "047_spill_free_read_paths"),
    *(SchemaDeliveryObject(
        "index", name, "_apply_codex_quota_recent_read_indexes",
        "056_codex_quota_recent_read_indexes")
      for name in CODEX_QUOTA_RECENT_READ_INDEXES),
    SchemaDeliveryObject(
        "index", CODEX_QUOTA_ANCHOR_CAPTURE_INDEX,
        "_apply_codex_quota_anchor_capture_index",
        "057_codex_quota_anchor_capture_index"),
    SchemaDeliveryObject(
        "index", CODEX_CAPTURE_EXCEPTIONS_INDEX,
        "_apply_codex_capture_exceptions", "063_codex_capture_exceptions"),
    *(SchemaDeliveryObject(
        "index", name, "_apply_codex_hook_probe_indexes",
        "064_codex_hook_probe_indexes")
      for name in (CODEX_UNOWNED_ENTRIES_INDEX, CODEX_BARRIER_OPEN_INDEX)),
    *(SchemaDeliveryObject(
        "column", name, "_apply_discovery_source_evidence",
        "058_discovery_source_evidence")
      for name in (
          "session_files.source_dev", "session_files.source_ino",
          "session_files.source_ctime_ns", "session_files.prefix_sha256",
          "session_files.prefix_offset",
          "codex_session_files.source_ctime_ns",
          "codex_session_files.head_sha256",
          "codex_session_files.tail_sha256")),
    SchemaDeliveryObject(
        "table", "discovery_orphan_candidates",
        "_apply_discovery_source_evidence", "058_discovery_source_evidence"),
    SchemaDeliveryObject(
        "index", "idx_codex_entries_root_path_time",
        "_apply_codex_metadata_lookup_indexes", "047_spill_free_read_paths"),
    SchemaDeliveryObject(
        "index", "idx_codex_files_alias_recent",
        "_apply_codex_metadata_lookup_indexes", "047_spill_free_read_paths"),
    SchemaDeliveryObject(
        "index", "idx_codex_threads_recent",
        "_apply_codex_metadata_lookup_indexes", "047_spill_free_read_paths"),
    SchemaDeliveryObject(
        "index", "idx_entries_model_time",
        "_apply_pricing_model_indexes", "047_spill_free_read_paths"),
    SchemaDeliveryObject(
        "index", "idx_codex_entries_model_time",
        "_apply_pricing_model_indexes", "047_spill_free_read_paths"),
    SchemaDeliveryObject(
        "index", "idx_codex_window_attributions_read_order",
        "_apply_codex_window_attribution_read_index",
        "047_spill_free_read_paths"),
    # #944 spec 5.7: migration 050's handler calls the shared ensure helper.
    *(SchemaDeliveryObject(
        "table", table, "_apply_claude_attribution_schema",
        "050_preserve_claude_cost_attribution")
      for table in _CLAUDE_ATTRIBUTION_CACHE_TABLES),
    SchemaDeliveryObject(
        "column", "session_entries.attribution_decision_key",
        "_apply_claude_attribution_schema",
        "050_preserve_claude_cost_attribution"),
    *(SchemaDeliveryObject(
        "index", index, "_apply_claude_attribution_schema",
        "050_preserve_claude_cost_attribution")
      for index in ("idx_claude_account_timeline_captured",
                    "idx_claude_cost_decisions_decided",
                    "idx_claude_cost_decisions_loc",
                    "idx_entries_attr_unlinked",
                    "idx_entries_attr_nonkeyed")),
    # #927 spec §4.2 B1: migration 051's handler calls the shared helper.
    *(SchemaDeliveryObject(
        kind, name, "_apply_codex_retained_identity_inventory",
        "051_codex_retained_identities")
      for kind, name in _CODEX_RETAINED_IDENTITY_OBJECTS),
    # #971 spec D4: migration 052's handler re-runs the accounting helper.
    SchemaDeliveryObject(
        "index", "idx_codex_files_root_thread",
        "_apply_codex_accounting_change_ledger",
        "052_codex_delete_trigger_plans"),
    # #1033 spec §5.5: migration 053's handler calls the shared helper.
    *(SchemaDeliveryObject(
        kind, name, "_apply_codex_reset_anchor_evidence",
        "053_codex_reset_anchor_evidence")
      for kind, name in CODEX_RESET_ANCHOR_EVIDENCE_OBJECTS),
    # #862 I8k: migration 055's handler calls the shared helper.
    *(SchemaDeliveryObject(
        kind, name, "_apply_claude_attribution_revisions",
        "055_claude_attribution_revisions")
      for kind, name in CLAUDE_ATTRIBUTION_REVISION_OBJECTS),
    # #862 spec §5.13: migration 054's handler calls the shared helper. Its
    # triggers are not registered: they wait for ``schema_migrations`` (see
    # the 054 region comment), so a bare schema apply never creates them, and
    # the helper's post-dispatch call is their delivery path to every store.
    *(SchemaDeliveryObject(
        kind, name, "_apply_accounting_read_models",
        "054_accounting_read_models")
      for kind, name in ACCOUNTING_READ_MODEL_OBJECTS if kind != "trigger"),
    # #1144 S1 spec §6.6.2: migration 059's handler calls the shared helper.
    *(SchemaDeliveryObject(
        kind, name, "_apply_antigravity_accounting_schema",
        "059_antigravity_accounting")
      for kind, name in ANTIGRAVITY_ACCOUNTING_OBJECTS),
    *(SchemaDeliveryObject(
        "column", name, "_apply_codex_service_tier", "060_codex_service_tier")
      for name in ("codex_session_entries.service_tier",
                   "codex_session_files.last_service_tier",
                   "codex_session_files.service_tier_state")),
    # #1193 spec 4.6: migration 061's handler calls the shared helper.
    SchemaDeliveryObject(
        "column", "session_files.deferred_incarnation",
        "_apply_claude_deferred_incarnation",
        "061_claude_deferred_incarnation"),
    # #973 spec 5.3: migration 062's handler calls the shared helper.
    *(SchemaDeliveryObject(
        kind, name, "_apply_codex_quota_occurrence_schema",
        CODEX_QUOTA_OCCURRENCES_MIGRATION)
      for kind, name in CODEX_QUOTA_OCCURRENCE_OBJECTS),
)


def _apply_codex_quota_occurrence_schema(conn: sqlite3.Connection) -> None:
    """#973 spec 5.3 (Amendment A2-5): the compact occurrence store and the
    re-read debt.

    ``codex_quota_occurrences`` holds one immutable row per retained
    occurrence of a reading (journal observation, evidence or transition
    record, legacy row or cache-only reading), keyed by an integer rowid and
    unique at its domain, key and id (A3-1). It keeps only what no other
    column or dictionary holds: the occurrence id
    encoded by kind, the interned domain, identity, logical limit key and
    journal segment, the raw evidence the placement kernel needs, the
    full-payload digest as its 32 bytes and a versioned tuple of the payload
    fields that are not columns (``_lib_codex_quota_store``). Every value
    decodes to exactly what was stored; ``captured_at_utc``,
    ``predecessor_class`` and ``raw_reason`` declare no type so none is
    converted. ``codex_quota_placements`` is each placed occurrence's final
    placement, a narrow ``WITHOUT ROWID`` table keyed by its domain, instant
    and class digests and its occurrence rowid, written once when the domain
    is placed. ``codex_quota_dirty_domains`` is the placement owed while the
    recovery obligation is held, one row per domain with a revision that a
    later arrival advances. ``quota_window_snapshots`` is materialized from
    these. ``codex_quota_reread_debt`` records the identities whose bytes must
    be re-read to settle their history; ``parked_generation`` names the exact
    container generation a requalification read found permanently
    incomplete, so it is not read again until the rollout changes (F2). All
    are re-derivable from the journal and the retained rollouts. Idempotent."""
    conn.execute(
        """CREATE TABLE IF NOT EXISTS codex_quota_domains (
             domain_id INTEGER PRIMARY KEY,
             domain TEXT NOT NULL UNIQUE
           )""")
    # An identity belongs to one domain (an archive spelling shares its dated
    # counterpart's), so a path lookup finds its domain without a scan.
    conn.execute(
        """CREATE TABLE IF NOT EXISTS codex_quota_identities (
             identity_id INTEGER PRIMARY KEY,
             source_path TEXT NOT NULL,
             source_root_key TEXT NOT NULL,
             domain_id INTEGER,
             UNIQUE (source_path, source_root_key)
           )""")
    conn.execute(
        """CREATE TABLE IF NOT EXISTS codex_quota_limit_keys (
             limit_id INTEGER PRIMARY KEY,
             logical_limit_key TEXT NOT NULL UNIQUE
           )""")
    conn.execute(
        """CREATE TABLE IF NOT EXISTS codex_quota_segments (
             segment_id INTEGER PRIMARY KEY,
             segment TEXT NOT NULL UNIQUE
           )""")
    # (file_identity, identity): a file-account decision's covered domains
    # (`domains_for_file_identities`, on the applier path) are a seek on its
    # prefix (#901 G1).
    conn.execute(
        """CREATE TABLE IF NOT EXISTS codex_quota_file_identities (
             file_identity TEXT NOT NULL,
             identity_id INTEGER NOT NULL,
             PRIMARY KEY (file_identity, identity_id)
           ) WITHOUT ROWID""")
    conn.execute(
        """CREATE TABLE IF NOT EXISTS codex_quota_occurrences (
             occurrence_rowid INTEGER PRIMARY KEY,
             occurrence_id BLOB NOT NULL,
             domain_id INTEGER NOT NULL,
             identity_id INTEGER NOT NULL,
             line_offset INTEGER NOT NULL,
             limit_id INTEGER NOT NULL,
             kind INTEGER NOT NULL,
             segment_id INTEGER,
             coord_offset INTEGER,
             captured_at_utc,
             predecessor_class,
             predecessor_id BLOB,
             raw_certificate INTEGER,
             raw_reason,
             payload_digest BLOB NOT NULL,
             payload TEXT NOT NULL,
             exceptional INTEGER
           )""")
    # #973 A3-1: an occurrence is unique at its domain and key, never by its
    # id alone. A digest-ordered unique id index put every arrival at a
    # random page, so each checkpoint generation rewrote most of it (45 % of
    # a production recovery's writes, 37x its final size); keyed by domain
    # and key, a batch's arrivals land beside each other. A valid id names
    # one domain and key (its identity-bearing inputs are hashed into it),
    # so the key-local lookup finds it. An id that cannot be verified that
    # way (the literal fallback, a content id that does not verify over its
    # record) is `exceptional` and also kept in a small global partial
    # index, the only place an id is looked up without its key. The literal
    # `1` keeps the partial index usable (never a bound parameter).
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_cqo_domain_key_id ON "
        "codex_quota_occurrences(domain_id, line_offset, limit_id, "
        "occurrence_id)")
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_cqo_exceptional ON "
        "codex_quota_occurrences(occurrence_id) WHERE exceptional = 1")
    # The placement key closes on the class digest and the occurrence, so the
    # fast path's probes (spec 5.7) are seeks rather than scans of an instant
    # group, which a rollout sharing one instant makes as large as its whole
    # domain. The transitions of an instant have a partial index of their
    # own, and Doctor's `conflicting_reading_count` and history's
    # `conflictCount` read the flagged disputes through another, so neither
    # costs an ordinary placement anything. Codes: kind 1 is `transition`,
    # placement 4 is `conflict` (`_lib_codex_quota_store`).
    conn.execute(
        """CREATE TABLE IF NOT EXISTS codex_quota_placements (
             domain_id INTEGER NOT NULL,
             instant_digest BLOB NOT NULL,
             class_digest BLOB NOT NULL,
             occurrence_rowid INTEGER NOT NULL,
             placement INTEGER NOT NULL,
             kind INTEGER NOT NULL,
             PRIMARY KEY (domain_id, instant_digest, class_digest,
                          occurrence_rowid)
           ) WITHOUT ROWID""")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_cqp_transition ON "
        "codex_quota_placements(domain_id, instant_digest) WHERE kind = 1")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_cqp_conflict ON "
        "codex_quota_placements(domain_id) WHERE placement = 4")
    conn.execute(
        """CREATE TABLE IF NOT EXISTS codex_quota_dirty_domains (
             domain_id INTEGER PRIMARY KEY,
             revision INTEGER NOT NULL
           )""")
    conn.execute(
        """CREATE TABLE IF NOT EXISTS codex_quota_reread_debt (
             source_root_key TEXT NOT NULL,
             source_path TEXT NOT NULL,
             reason TEXT NOT NULL,
             armed_at_utc TEXT NOT NULL,
             parked_generation TEXT,
             PRIMARY KEY (source_root_key, source_path)
           )""")


def codex_quota_placement_active(conn: sqlite3.Connection) -> bool:
    """#973 C12: migration 062 is applied (not pending, failed or skipped)
    and ``user_version`` has reached its registry position. While this is
    false every quota writer runs the pre-#973 path and never touches the
    occurrence tables."""
    try:
        marker = conn.execute(
            "SELECT 1 FROM schema_migrations WHERE name = ?",
            (CODEX_QUOTA_OCCURRENCES_MIGRATION,)).fetchone()
    except sqlite3.OperationalError:
        return False
    if marker is None:
        return False
    try:
        skipped = conn.execute(
            "SELECT 1 FROM schema_migrations_skipped WHERE name = ?",
            (CODEX_QUOTA_OCCURRENCES_MIGRATION,)).fetchone()
    except sqlite3.OperationalError:
        skipped = None
    if skipped is not None:
        return False
    position = next(
        index for index, migration in enumerate(_CACHE_MIGRATIONS, start=1)
        if migration.name == CODEX_QUOTA_OCCURRENCES_MIGRATION)
    version = int(conn.execute("PRAGMA user_version").fetchone()[0])
    return version >= position


def _apply_codex_service_tier(conn: sqlite3.Connection) -> None:
    if _table_exists(conn, "codex_session_entries"):
        add_column_if_missing(conn, "codex_session_entries", "service_tier", "TEXT")
    if _table_exists(conn, "codex_session_files"):
        add_column_if_missing(conn, "codex_session_files", "last_service_tier", "TEXT")
        add_column_if_missing(
            conn, "codex_session_files", "service_tier_state",
            "INTEGER NOT NULL DEFAULT 0")


def _apply_claude_deferred_incarnation(conn: sqlite3.Connection) -> None:
    """#1193 spec 4.3/4.6: the settled torn-read deferral marker.

    Nullable, no default and never backfilled: NULL means no deferral, so a
    store read by a binary without the column behaves exactly as before.
    """
    if _table_exists(conn, "session_files"):
        add_column_if_missing(
            conn, "session_files", "deferred_incarnation", "TEXT")


def _apply_codex_container_cache_schema(conn: sqlite3.Connection) -> None:
    """#968 spec 5.3: container columns and the cache-side maintenance state.

    Shared by ``_apply_cache_schema`` and migration 049 so both shapes
    converge. Columns go through ``add_column_if_missing``; the cursor table is
    checked first because that helper raises on a missing table, and a table
    created later is created by the schema apply that calls this helper anyway.
    """
    # Literal column names keep the schema-delivery AST guard complete.
    if _table_exists(conn, "codex_session_files"):
        add_column_if_missing(
            conn, "codex_session_files", "container_kind",
            "TEXT NOT NULL DEFAULT 'plain'")
        add_column_if_missing(
            conn, "codex_session_files", "container_path", "TEXT")
        add_column_if_missing(
            conn, "codex_session_files", "container_size_bytes", "INTEGER")
        add_column_if_missing(
            conn, "codex_session_files", "decoded_size_bytes", "INTEGER")
        add_column_if_missing(
            conn, "codex_session_files", "content_anchor_version", "INTEGER")
        add_column_if_missing(
            conn, "codex_session_files", "content_anchor", "BLOB")
        add_column_if_missing(
            conn, "codex_session_files", "content_anchor_offset", "INTEGER")
        add_column_if_missing(
            conn, "codex_session_files", "container_state",
            "TEXT NOT NULL DEFAULT 'accepted'")
        add_column_if_missing(
            conn, "codex_session_files", "container_state_reason", "TEXT")
        add_column_if_missing(
            conn, "codex_session_files", "pending_container_fingerprint", "TEXT")
        add_column_if_missing(
            conn, "codex_session_files", "container_resume_strikes",
            "INTEGER NOT NULL DEFAULT 0")
    for statement in _CODEX_968_CACHE_DDL:
        conn.execute(statement)


def _apply_claude_attribution_schema(conn: sqlite3.Connection) -> None:
    """#944 spec 5.1/5.4: deliver the write-time Claude cost attribution
    schema -- the two derived tables, the ``session_entries`` link column and
    its two partial indexes.

    Shared by ``_apply_cache_schema`` and the migration that delivers it to an
    already-current store, so both shapes converge. The link column goes
    through ``add_column_if_missing`` only, never the CREATE TABLE body
    (ALTER TABLE ADD COLUMN appends, so a column in both places sits at a
    different ordinal on a fresh store than on a migrated one -- the #195
    hazard). Idempotent.
    """
    for statement in _CLAUDE_ATTRIBUTION_CACHE_DDL:
        conn.execute(statement)
    if _table_exists(conn, "session_entries"):
        # Literal column name keeps the schema-delivery AST guard complete.
        add_column_if_missing(
            conn, "session_entries", "attribution_decision_key", "TEXT")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_entries_attr_unlinked "
            "ON session_entries(id) WHERE attribution_decision_key IS NULL")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_entries_attr_nonkeyed "
            "ON session_entries(attribution_decision_key) "
            "WHERE msg_id IS NULL OR req_id IS NULL")


def claude_attribution_schema_present(conn: sqlite3.Connection) -> bool:
    """Whether this store carries the #944 attribution schema (both tables
    and the link column). A direct handler call on a historical
    ``pre.sqlite`` lacks it; every production store has it, because schema
    delivery precedes every handler (spec 5.6)."""
    try:
        tables = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name IN "
            "('claude_account_timeline', 'claude_cost_decisions')")}
        if len(tables) != 2:
            return False
        columns = {row[1] for row in conn.execute(
            "PRAGMA table_info(session_entries)")}
    except sqlite3.Error as exc:
        # #1195 6.5: inside the Claude accounting sync a busy store is not an
        # absent schema.
        if _claude_busy_propagates(exc):
            raise
        return False
    return "attribution_decision_key" in columns


def _claude_attribution_revision_generation(
        conn: sqlite3.Connection) -> "int | None":
    """The stored generation, or None when it is absent or not a decimal
    integer."""
    row = conn.execute(
        "SELECT value FROM cache_meta WHERE key = ?",
        (CLAUDE_ATTRIBUTION_REVISION_GENERATION_KEY,)).fetchone()
    if row is not None and isinstance(row[0], str) and row[0].isdigit():
        return int(row[0])
    return None


def reset_claude_attribution_revisions(conn: sqlite3.Connection) -> None:
    """Delete every revision row and advance the generation, which tells
    every reader that no revision it holds is current. For a change the
    revision triggers did not count: an install that found one missing, and
    the full wipe of ``session_entries`` (#1254). Never commits."""
    generation = _claude_attribution_revision_generation(conn)
    conn.execute("DELETE FROM claude_attribution_revisions")
    conn.execute(
        "INSERT INTO cache_meta(key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (CLAUDE_ATTRIBUTION_REVISION_GENERATION_KEY,
         str((generation or 0) + 1)))


def _apply_claude_attribution_revisions(conn: sqlite3.Connection) -> None:
    """#862 I8k: install the cost-attribution revisions on every delivery
    path (``_apply_cache_schema`` and migration 055), atomically: the table,
    the six triggers and the generation commit together, as a savepoint
    inside the caller's transaction or as an IMMEDIATE transaction of their
    own.

    When any of the seven objects was missing before this call, or the
    generation is missing or not a decimal integer, every revision row is
    deleted and the generation advances: revisions kept while a trigger was
    absent certify nothing, and the new generation tells every reader so. A
    store carrying all seven and a valid generation keeps both (a re-run
    changes nothing). No history scan. Guarded on the two tables, the link
    column and ``cache_meta``, which a legacy-shape cache can lack."""
    if not (claude_attribution_schema_present(conn)
            and _table_exists(conn, "cache_meta")):
        return
    own_transaction = not conn.in_transaction
    conn.execute(
        "BEGIN IMMEDIATE" if own_transaction
        else "SAVEPOINT claude_attribution_revisions_apply")
    try:
        present = {
            (str(row[0]), str(row[1])) for row in conn.execute(
                "SELECT type, name FROM sqlite_master "
                "WHERE type IN ('table', 'trigger')")
        }
        complete = all(
            item in present for item in CLAUDE_ATTRIBUTION_REVISION_OBJECTS)
        complete = complete and (
            _claude_attribution_revision_generation(conn) is not None)
        for statement in _claude_attribution_revision_ddl():
            conn.execute(statement)
        if not complete:
            reset_claude_attribution_revisions(conn)
    except BaseException:
        if own_transaction:
            conn.rollback()
        else:
            conn.execute("ROLLBACK TO claude_attribution_revisions_apply")
            conn.execute("RELEASE claude_attribution_revisions_apply")
        raise
    if own_transaction:
        conn.commit()
    else:
        conn.execute("RELEASE claude_attribution_revisions_apply")


def _apply_codex_conversation_container_schema(conn: sqlite3.Connection) -> None:
    """#968 spec 5.3: the conversations twin of the container evidence.

    Shared by ``_apply_conversations_schema`` (fast path and full path) and
    conversations migration 012.
    """
    # Keep these in the same order as _CODEX_CONTAINER_CURSOR_COLUMNS.
    if _table_exists(conn, "codex_conversation_source_files"):
        add_column_if_missing(
            conn, "codex_conversation_source_files", "container_kind",
            "TEXT NOT NULL DEFAULT 'plain'")
        add_column_if_missing(
            conn, "codex_conversation_source_files", "container_path", "TEXT")
        add_column_if_missing(
            conn, "codex_conversation_source_files", "container_size_bytes", "INTEGER")
        add_column_if_missing(
            conn, "codex_conversation_source_files", "decoded_size_bytes", "INTEGER")
        add_column_if_missing(
            conn, "codex_conversation_source_files", "content_anchor_version", "INTEGER")
        add_column_if_missing(
            conn, "codex_conversation_source_files", "content_anchor", "BLOB")
        add_column_if_missing(
            conn, "codex_conversation_source_files", "content_anchor_offset", "INTEGER")
        add_column_if_missing(
            conn, "codex_conversation_source_files", "container_state",
            "TEXT NOT NULL DEFAULT 'accepted'")
        add_column_if_missing(
            conn, "codex_conversation_source_files", "container_state_reason", "TEXT")
        add_column_if_missing(
            conn, "codex_conversation_source_files", "pending_container_fingerprint", "TEXT")
    for statement in _CODEX_968_CONVERSATIONS_DDL:
        conn.execute(statement)


def _apply_codex_session_file_identity(conn: sqlite3.Connection) -> None:
    """Deliver the Codex accounting cursor's file identity (#769 S6, #716 A).

    ``codex_session_files`` records a size, an mtime and a byte offset but no
    file identity, so a replacement that lands at the same size and the same
    mtime leaves the retained cursor indistinguishable from a cursor into the
    file that now occupies the pathname. ``conversation_source_files`` carries
    exactly these two columns for the same reason (#777); this is the Codex
    half of that identity.

    NULLABLE with NO DEFAULT, and deliberately NOT backfilled. NULL is the
    "identity unknown" state an existing row produces for free, and a reader
    treats it as no evidence, which is the behavior that store already has.
    Stamping a CURRENT stat onto a cursor written by an earlier pass would
    assert that the pass read this inode, which the migration cannot know: the
    file may have been replaced between that pass and the upgrade. The value
    arrives on the next ingest of that path, which is the only moment the
    identity and the offset are observed together.

    ``add_column_if_missing`` ONLY, never in the CREATE TABLE body: ALTER TABLE
    ADD COLUMN appends, so a column in both places sits at a different ordinal
    on a fresh store than on a migrated one (the #195 hazard).
    """
    add_column_if_missing(conn, "codex_session_files", "device_id", "INTEGER")
    add_column_if_missing(conn, "codex_session_files", "inode", "INTEGER")


#: #789/#863 Task B (spec 5.5, D13): the accounting consumer's removed Claude
#: sources, which only the authorized prune paths may act on.
DISCOVERY_ORPHAN_CANDIDATES_DDL = (
    "CREATE TABLE IF NOT EXISTS discovery_orphan_candidates ("
    "path TEXT PRIMARY KEY, noted_at TEXT NOT NULL)"
)


def _apply_discovery_source_evidence(conn: sqlite3.Connection) -> None:
    """Deliver the accounting cursors' incarnation evidence (#789 spec 5.6, D7).

    ``session_files`` gains the source's device, inode and ctime, plus a
    SHA-256 digest of a committed prefix together with the offset that prefix
    ends at (an older binary may advance the cursor without updating the
    digest, which is why the digest names the offset it covers).
    ``codex_session_files`` gains the ctime and the head and tail anchors of a
    plain rollout's committed prefix. Every column is NULLABLE with no
    default and never backfilled: NULL is "no evidence", which a reader treats
    as today's rule, and the next read of the path records the evidence for
    the bytes it covers. Also creates ``discovery_orphan_candidates``.

    Called before 060 by the fresh-install schema apply, so a fresh store and an
    upgraded store append the columns in the same order, and by cache
    migration 058, which is how an already-current store receives them.
    Each table is checked for existence first: ``add_column_if_missing``
    raises on a missing table, and a table created later is created by the
    schema apply, which then runs this helper itself.
    """
    if _table_exists(conn, "session_files"):
        add_column_if_missing(conn, "session_files", "source_dev", "INTEGER")
        add_column_if_missing(conn, "session_files", "source_ino", "INTEGER")
        add_column_if_missing(
            conn, "session_files", "source_ctime_ns", "INTEGER")
        add_column_if_missing(conn, "session_files", "prefix_sha256", "TEXT")
        add_column_if_missing(
            conn, "session_files", "prefix_offset", "INTEGER")
    if _table_exists(conn, "codex_session_files"):
        add_column_if_missing(
            conn, "codex_session_files", "source_ctime_ns", "INTEGER")
        add_column_if_missing(
            conn, "codex_session_files", "head_sha256", "TEXT")
        add_column_if_missing(
            conn, "codex_session_files", "tail_sha256", "TEXT")
    conn.execute(DISCOVERY_ORPHAN_CANDIDATES_DDL)


def _apply_conversation_source_evidence(conn: sqlite3.Connection) -> None:
    """Deliver the transcript cursors' incarnation evidence (#789 spec 5.6).

    ``conversation_source_files`` already carries its device, inode and
    whole-prefix digest (#777) and gains only the ctime;
    ``codex_conversation_source_files`` gains the ctime and the head and tail
    anchors, as its accounting twin does. NULLABLE, no default, never
    backfilled (see `_apply_discovery_source_evidence`). Called by both
    branches of the conversations schema apply and by conversations
    migration 014.
    """
    if _table_exists(conn, "conversation_source_files"):
        add_column_if_missing(
            conn, "conversation_source_files", "source_ctime_ns", "INTEGER")
    if _table_exists(conn, "codex_conversation_source_files"):
        add_column_if_missing(
            conn, "codex_conversation_source_files", "source_ctime_ns",
            "INTEGER")
        add_column_if_missing(
            conn, "codex_conversation_source_files", "head_sha256", "TEXT")
        add_column_if_missing(
            conn, "codex_conversation_source_files", "tail_sha256", "TEXT")


def _apply_cache_schema(conn: sqlite3.Connection) -> None:
    """Single source of cache.db's schema (cctally-dev#93, spec D4).

    ``_cctally()``-free so both ``open_cache_db`` (in _cctally_cache.py, which
    already imports _cctally_db) and ``_eagerly_apply_cache_migrations`` (here)
    can call it without an import cycle. Idempotent (CREATE ... IF NOT EXISTS +
    ``add_column_if_missing``). Does NOT run the dispatcher and does NOT include
    the Codex ``last_total_tokens`` ALTER, which carries a one-time purge
    side-effect that stays in ``open_cache_db``. The eager dispatcher can run
    024 under the dispatcher's global writer flock; since #983 that handler
    only arms the guarded Codex byte-zero replay (one ``cache_meta`` row) and
    neither reads nor requires ``last_total_tokens``.
    Normal ``open_cache_db`` remains responsible for the ALTER and its historic
    purge, so leaving it outside this shared schema is safe.
    """
    # #787 spec 5.1: owner entry, guarded in its own frame.
    _cctally_core.require_capability("STARTUP", entry="_apply_cache_schema")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS session_files (
            path             TEXT PRIMARY KEY,
            size_bytes       INTEGER NOT NULL,
            mtime_ns         INTEGER NOT NULL,
            last_byte_offset INTEGER NOT NULL,
            last_ingested_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS session_entries (
            id                  INTEGER PRIMARY KEY AUTOINCREMENT,
            source_path         TEXT    NOT NULL,
            line_offset         INTEGER NOT NULL,
            timestamp_utc       TEXT    NOT NULL,
            model               TEXT    NOT NULL,
            msg_id              TEXT,
            req_id              TEXT,
            input_tokens        INTEGER NOT NULL DEFAULT 0,
            output_tokens       INTEGER NOT NULL DEFAULT 0,
            cache_create_tokens INTEGER NOT NULL DEFAULT 0,
            cache_read_tokens   INTEGER NOT NULL DEFAULT 0,
            usage_extra_json    TEXT,
            cost_usd_raw        REAL,
            speed               TEXT,
            mutation_seq        INTEGER NOT NULL DEFAULT 0,
            mutation_min_ts     TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_entries_timestamp
            ON session_entries(timestamp_utc);
        CREATE INDEX IF NOT EXISTS idx_entries_source
            ON session_entries(source_path);
        CREATE UNIQUE INDEX IF NOT EXISTS idx_entries_dedup
            ON session_entries(msg_id, req_id)
            WHERE msg_id IS NOT NULL AND req_id IS NOT NULL;

        CREATE TABLE IF NOT EXISTS conversation_messages (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id    TEXT,
            uuid          TEXT,
            parent_uuid   TEXT,
            source_path   TEXT    NOT NULL,
            byte_offset   INTEGER NOT NULL,
            timestamp_utc TEXT,
            entry_type    TEXT    NOT NULL,
            text          TEXT    NOT NULL DEFAULT '',
            blocks_json   TEXT    NOT NULL DEFAULT '[]',
            model         TEXT,
            msg_id        TEXT,
            req_id        TEXT,
            cwd           TEXT,
            git_branch    TEXT,
            is_sidechain  INTEGER NOT NULL DEFAULT 0,
            source_tool_use_id TEXT,
            UNIQUE(source_path, byte_offset)
        );
        CREATE INDEX IF NOT EXISTS idx_conv_session_ts
            ON conversation_messages(session_id, timestamp_utc, id);
        CREATE INDEX IF NOT EXISTS idx_conv_session_uuid
            ON conversation_messages(session_id, uuid);
        CREATE INDEX IF NOT EXISTS idx_conv_source
            ON conversation_messages(source_path);
        CREATE INDEX IF NOT EXISTS idx_conv_turnkey
            ON conversation_messages(msg_id, req_id);
        -- #289: partial covering index on cwd. build_anon_plan_for_db sources
        -- anonymization tokens with `SELECT DISTINCT cwd FROM conversation_messages
        -- WHERE cwd IS NOT NULL AND cwd != ''`; without this index that DISTINCT is
        -- a full scan of the whole (prose-heavy) table (~20s cold on a 5.5 GB
        -- cache). The partial `(cwd)` index matches the WHERE exactly so the
        -- DISTINCT is answered by an ordered index-only walk. MIRRORS migration 021
        -- (base schema here for fresh/rebuilt caches, migration for existing ones).
        CREATE INDEX IF NOT EXISTS idx_conversation_messages_cwd
            ON conversation_messages(cwd)
            WHERE cwd IS NOT NULL AND cwd != '';

        -- #301: partial covering index on (model, session_id). list_conversation_facets
        -- and _model_clause source model facets/filters with `SELECT DISTINCT ... model
        -- FROM conversation_messages WHERE model IS NOT NULL AND model != ''`; without
        -- this index those DISTINCTs do an index->heap walk of the whole table (~22s
        -- cold on a 5.5 GB cache). The partial (model, session_id) index answers all
        -- three model queries index-only: the facets DISTINCT and distinct-model
        -- enumeration as ordered index walks, and the ?models= filter as a model seek.
        -- MIRRORS migration 022 (base schema here for fresh/rebuilt caches, migration
        -- for existing ones) — same discipline as idx_conversation_messages_cwd (#289).
        CREATE INDEX IF NOT EXISTS idx_conversation_messages_model_session
            ON conversation_messages(model, session_id)
            WHERE model IS NOT NULL AND model != '';

        -- #193: per-session AI-generated title, isolated from the six places
        -- that iterate conversation_messages. The explicit NOT NULL on the
        -- non-INTEGER PRIMARY KEY matters (SQLite's legacy NULL-in-PK bug);
        -- _session_titles_map can only key on a concrete session_id.
        CREATE TABLE IF NOT EXISTS conversation_ai_titles (
            session_id  TEXT NOT NULL PRIMARY KEY,
            ai_title    TEXT NOT NULL,
            source_path TEXT,
            byte_offset INTEGER NOT NULL
        );

        -- Browse-rail rollup (conversation_sessions). Materializes the four
        -- structural aggregates the rail's old live GROUP BY produced
        -- (COUNT/MIN/MAX over conversation_messages per session_id) so
        -- GET /api/conversations no longer scans the whole message table to
        -- render a 50-row page, PLUS three filter columns
        -- (project_label/cost_usd/cache_rebuild_count, migration 015) so the
        -- Browse list's date/project/cost/cache-rebuild filters are pure-SQL
        -- predicates, PLUS three DISPLAYED-enrichment columns
        -- (git_branch/models_json/title, migration 023 / #302) so the rail's
        -- per-session enrichment (git branch, ordered model list, stable
        -- first-prompt title) is read straight off the rollup instead of
        -- re-scanning conversation_messages per session on every cold page.
        -- The structural columns are recomputed by a COUNT/MIN/MAX GROUP BY; the
        -- filter + enrichment columns are filled per-session by
        -- _fill_conversation_sessions_filter_columns in the same flock-held
        -- recompute (cost/models/title/branch via the query kernel's batch maps,
        -- cache_rebuild_count via a per-session assemble). The AI title is NOT
        -- stored here — it is volatile, so list_conversations overlays it live
        -- from conversation_ai_titles (#302 Q2-B). The explicit NOT NULL on the
        -- non-INTEGER PK matters (SQLite's legacy NULL-in-PK bug); the rail keys
        -- on a concrete session_id and the recompute's GROUP BY already filters
        -- nulls. The index lets the only paginated ordering (recent)
        -- early-terminate at LIMIT with no temp B-tree. Re-derivable like the
        -- rest of cache.db; sync_cache keeps it honest (scoped DELETE+INSERT
        -- re-derive + flag-gated full recompute) — migration 013 arms the
        -- one-time history backfill, 023 re-arms it for the enrichment columns.
        CREATE TABLE IF NOT EXISTS conversation_sessions (
            session_id          TEXT NOT NULL PRIMARY KEY,
            msg_count           INTEGER NOT NULL DEFAULT 0,
            started_utc         TEXT,
            last_activity_utc   TEXT,
            project_label       TEXT,
            cost_usd            REAL NOT NULL DEFAULT 0,
            cache_rebuild_count INTEGER NOT NULL DEFAULT 0,
            git_branch          TEXT,
            models_json         TEXT,
            title               TEXT,
            render_revision     INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS idx_conv_sessions_recent
            ON conversation_sessions(last_activity_utc DESC, session_id DESC);

        -- #217 S2 / I-3: file-path search axis. One row per WRITE-class file
        -- touch (Edit/MultiEdit/Write/NotebookEdit) inside a conversation message,
        -- derived from blocks_json by _derive_file_touches. message_id =
        -- conversation_messages.id (the turn anchor). Derived/re-derivable state:
        -- _fill_file_touches accumulates via INSERT OR IGNORE, the destructive
        -- message paths delete it (clear_conversation_messages / per-source
        -- reingest), and migration 019 arms a one-time history backfill.
        --
        -- CRITICAL: this is a PLAIN table with NO dependency on the FTS shape, and
        -- it is created HERE — inside the version-gated schema executescript,
        -- BEFORE the FTS5 ``legacy_present`` early-return below — so every
        -- schema application creates it regardless of FTS topology. Migration
        -- 019 supplies the head bump for existing stores. (The I-2 title-FTS
        -- bug created its vtable
        -- AFTER that early-return, so its consumer crashed on a legacy-shape +
        -- both-pending upgrade; the file-touches table must not repeat that class.)
        CREATE TABLE IF NOT EXISTS conversation_file_touches (
            message_id  INTEGER NOT NULL,
            session_id  TEXT NOT NULL,
            uuid        TEXT,
            file_path   TEXT NOT NULL,
            tool        TEXT NOT NULL,
            UNIQUE(message_id, file_path, tool)
        );
        -- COLLATE NOCASE keeps the index's case-folding identical to the default
        -- (case-insensitive) ``LIKE`` (#217 S2 / I-3 review Important #1): NOCASE folds
        -- A-Z/a-z the same way the LIKE built-in does, so matching semantics are
        -- byte-identical to a BINARY index. (#223: ``_search_files`` now substring-
        -- matches EVERY query (``file_path LIKE '%q%'``) — a deliberate scan over the
        -- modest touch table — so this index no longer drives a prefix probe; it is
        -- retained as-is with no schema change. NOCASE was originally load-bearing so a
        -- ``LIKE 'prefix%'`` could ride the btree, which SQLite only does when the index
        -- column folds the same way.)
        CREATE INDEX IF NOT EXISTS idx_file_touches_path
            ON conversation_file_touches(file_path COLLATE NOCASE);

        CREATE TABLE IF NOT EXISTS codex_session_files (
            path             TEXT PRIMARY KEY,
            size_bytes       INTEGER NOT NULL,
            mtime_ns         INTEGER NOT NULL,
            last_byte_offset INTEGER NOT NULL,
            last_ingested_at TEXT NOT NULL,
            last_session_id  TEXT,
            last_model       TEXT
        );
        CREATE TABLE IF NOT EXISTS codex_session_entries (
            id                       INTEGER PRIMARY KEY AUTOINCREMENT,
            source_path              TEXT    NOT NULL,
            line_offset              INTEGER NOT NULL,
            timestamp_utc            TEXT    NOT NULL,
            session_id               TEXT    NOT NULL,
            model                    TEXT    NOT NULL,
            input_tokens             INTEGER NOT NULL DEFAULT 0,
            cached_input_tokens      INTEGER NOT NULL DEFAULT 0,
            output_tokens            INTEGER NOT NULL DEFAULT 0,
            reasoning_output_tokens  INTEGER NOT NULL DEFAULT 0,
            total_tokens             INTEGER NOT NULL DEFAULT 0,
            UNIQUE(source_path, line_offset)
        );
        CREATE INDEX IF NOT EXISTS idx_codex_entries_timestamp
            ON codex_session_entries(timestamp_utc);
        CREATE INDEX IF NOT EXISTS idx_codex_entries_session
            ON codex_session_entries(session_id);
        CREATE INDEX IF NOT EXISTS idx_codex_entries_source
            ON codex_session_entries(source_path);

        -- #294 S1: physical Codex rollout retention. These tables deliberately
        -- live in the version-gated base-schema script, before the legacy-FTS
        -- topology checks below: when migration 024 bumps the head, an existing
        -- cache with an old FTS shape must still gain the S1 tables during that
        -- schema application, just as conversation_file_touches does above.
        CREATE TABLE IF NOT EXISTS codex_source_roots (
            source_root_key      TEXT NOT NULL PRIMARY KEY,
            canonical_root_path  TEXT NOT NULL UNIQUE,
            first_seen_utc       TEXT NOT NULL,
            last_seen_utc        TEXT NOT NULL
        );

        -- #416 spec §3.2/§3.3: the durable Codex attribution map. Two tables,
        -- one concept. `codex_file_incarnations` is the per-file incarnation
        -- counter (bumped when a truncation resets the file to offset zero, so
        -- reused offsets can never be covered by the previous incarnation's
        -- intervals); `codex_file_accounts` holds the decisions themselves, one
        -- row per (identity, incarnation, byte range).
        --
        -- `account_key` is NULLABLE on purpose: NULL is the stably-absent
        -- SENTINEL DECISION (no auth / api-key mode), matching the
        -- `NULL ≡ unattributed` cache-read rule used by every other family. The
        -- literal string "unattributed" is never stored. A torn auth read
        -- records NO ROW AT ALL — "undecided" and "decided: no account" are
        -- distinct states and readers must not collapse them.
        --
        -- Both live in the top-level executescript of the version-gated apply,
        -- BEFORE the FTS5
        -- `legacy_present` early-return below, because they are plain tables
        -- with no FTS-shape dependency and the ingest path needs them whenever
        -- that apply runs (the `_apply_cache_schema_legacy_early_return_before_new_table`
        -- class). Cache migration 031 exists only to bump the registry head so
        -- an existing install re-runs this schema apply.
        CREATE TABLE IF NOT EXISTS codex_file_incarnations (
            file_identity  TEXT    NOT NULL PRIMARY KEY,
            incarnation    INTEGER NOT NULL,
            updated_at_utc TEXT
        );
        CREATE TABLE IF NOT EXISTS codex_file_accounts (
            file_identity  TEXT    NOT NULL,
            incarnation    INTEGER NOT NULL,
            from_offset    INTEGER NOT NULL,
            root_scope     TEXT    NOT NULL,
            account_key    TEXT,
            decided_at_utc TEXT    NOT NULL,
            PRIMARY KEY (file_identity, incarnation, from_offset)
        );
        CREATE INDEX IF NOT EXISTS idx_codex_file_accounts_root
            ON codex_file_accounts(root_scope);

        -- #500 spec §6.1: the derived index over the operator's durable
        -- attribution assertions. One row per `codex_window_attribution` op,
        -- keyed by that op's ordinary content id; a
        -- `codex_window_attribution_retract` op stamps `retracted_by_op_id` on
        -- each assertion it names.
        --
        -- `account_key` is NOT NULL here, unlike `codex_file_accounts`: this is
        -- the SUBJECT of an operator assertion, and "the operator asserted no
        -- account" is not a fact. The builder refuses the `unattributed`
        -- sentinel outright.
        --
        -- `raw_resets_at_utc` stores the witness list as canonical JSON, the
        -- same spelling the journal payload carries. The group binding is the
        -- four normalized axes plus an INTERSECTION against those witnesses,
        -- and `canonical_resets_at_utc` is audit-only — it is
        -- population-dependent (a later bridging observation can union two
        -- components and retire the anchor), so it is never matched on.
        -- Cardinality is dozens of rows, so matching happens in Python.
        --
        -- Top-level version-gated executescript for the same reason
        -- `codex_file_accounts` is: cache migration 043 exists
        -- to bump the registry head and make an existing install re-run it.
        CREATE TABLE IF NOT EXISTS codex_window_attributions (
            op_id                   TEXT    PRIMARY KEY,
            account_key             TEXT    NOT NULL,
            source_root_key         TEXT    NOT NULL,
            logical_limit_key       TEXT    NOT NULL,
            observed_slot           TEXT    NOT NULL,
            window_minutes          INTEGER NOT NULL,
            raw_resets_at_utc       TEXT    NOT NULL,
            canonical_resets_at_utc TEXT,
            asserted_at_utc         TEXT    NOT NULL,
            retracted_by_op_id      TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_codex_window_attributions_root
            ON codex_window_attributions(source_root_key, window_minutes);

        CREATE TABLE IF NOT EXISTS codex_conversation_threads (
            conversation_key     TEXT NOT NULL PRIMARY KEY,
            source_root_key      TEXT NOT NULL,
            native_thread_id     TEXT NOT NULL,
            root_thread_id       TEXT NOT NULL,
            parent_thread_id     TEXT,
            source_path          TEXT NOT NULL,
            cwd                  TEXT,
            git_json             TEXT,
            source_kind          TEXT,
            thread_source_json   TEXT,
            model_provider       TEXT,
            context_window       INTEGER,
            first_seen_utc       TEXT,
            last_seen_utc        TEXT,
            UNIQUE(source_root_key, root_thread_id, native_thread_id)
        );
        CREATE INDEX IF NOT EXISTS idx_codex_threads_source_root
            ON codex_conversation_threads(source_root_key);
        CREATE INDEX IF NOT EXISTS idx_codex_threads_source_path
            ON codex_conversation_threads(source_path);

        CREATE TABLE IF NOT EXISTS quota_window_snapshots (
            id                    INTEGER PRIMARY KEY AUTOINCREMENT,
            source                TEXT NOT NULL CHECK(source IN ('claude','codex')),
            source_root_key       TEXT,
            source_path           TEXT NOT NULL,
            line_offset           INTEGER NOT NULL,
            captured_at_utc       TEXT NOT NULL,
            observed_slot         TEXT,
            logical_limit_key     TEXT NOT NULL,
            limit_id              TEXT,
            limit_name            TEXT,
            window_minutes        INTEGER NOT NULL CHECK(window_minutes > 0),
            used_percent          REAL NOT NULL CHECK(used_percent >= 0 AND used_percent <= 100),
            resets_at_utc         TEXT NOT NULL,
            plan_type             TEXT,
            individual_limit_json TEXT,
            reached_type          TEXT,
            observed_model        TEXT,
            UNIQUE(source, source_path, line_offset, logical_limit_key),
            CHECK(source != 'codex' OR source_root_key IS NOT NULL)
        );
        CREATE INDEX IF NOT EXISTS idx_quota_window_source_root
            ON quota_window_snapshots(source_root_key);
        CREATE INDEX IF NOT EXISTS idx_quota_window_captured_at
            ON quota_window_snapshots(captured_at_utc);

        CREATE TABLE IF NOT EXISTS codex_conversation_events (
            id                   INTEGER PRIMARY KEY AUTOINCREMENT,
            source_path          TEXT NOT NULL,
            line_offset          INTEGER NOT NULL,
            source_root_key      TEXT NOT NULL,
            conversation_key     TEXT,
            native_thread_id     TEXT,
            root_thread_id       TEXT,
            parent_thread_id     TEXT,
            timestamp_utc        TEXT,
            record_type          TEXT,
            event_type           TEXT,
            turn_id              TEXT,
            call_id              TEXT,
            payload_json         TEXT NOT NULL,
            UNIQUE(source_path, line_offset)
        );
        CREATE INDEX IF NOT EXISTS idx_codex_events_conversation
            ON codex_conversation_events(conversation_key);
        CREATE INDEX IF NOT EXISTS idx_codex_events_timestamp
            ON codex_conversation_events(timestamp_utc);

        -- #294 S6: normalized Codex conversation storage. Like the S1 tables
        -- above, these live before the legacy-FTS topology checks in the
        -- version-gated base schema; the S6 migration head bump makes existing
        -- caches run that apply once. The independent Codex FTS layer
        -- (_apply_codex_conversation_fts) stands up codex_conversation_fts + its
        -- own triggers separately, BEFORE the Claude legacy-FTS early-return, so
        -- a legacy-shape Claude cache still gets the Codex search index.
        --
        -- codex_conversation_messages: one normalized row per NORMALIZED physical
        -- event (§3.1). ``id`` is a PLAIN rowid alias (deliberately NOT
        -- AUTOINCREMENT): migration 025 replays inserts in deterministic
        -- (source_path ASC, line_offset ASC) order, so a repeated run is
        -- byte-idempotent (no sqlite_sequence drift), while fresh ingest inserts
        -- in discovery order — fresh-vs-migrated equality is asserted
        -- SEMANTICALLY (row content modulo id).
        CREATE TABLE IF NOT EXISTS codex_conversation_messages (
            id               INTEGER PRIMARY KEY,
            conversation_key TEXT NOT NULL,
            source_root_key  TEXT NOT NULL,
            source_path      TEXT NOT NULL,
            line_offset      INTEGER NOT NULL,
            timestamp_utc    TEXT,
            turn_id          TEXT,
            call_id          TEXT,
            kind             TEXT NOT NULL,
            event_type       TEXT,
            record_family    TEXT NOT NULL,
            model            TEXT,
            text             TEXT,
            content_digest   TEXT NOT NULL,
            content_len      INTEGER NOT NULL CHECK(content_len >= 0),
            detail_json      TEXT,
            search_tool      TEXT,
            search_thinking  TEXT,
            UNIQUE(source_path, line_offset)
        );
        CREATE INDEX IF NOT EXISTS idx_codex_conv_msgs_conversation
            ON codex_conversation_messages(conversation_key, timestamp_utc, id);
        CREATE INDEX IF NOT EXISTS idx_codex_conv_msgs_source
            ON codex_conversation_messages(source_path);

        -- codex_conversation_rollups: browse-rail materialization (§3.2). A pure
        -- function of surviving codex_conversation_messages (+ thread metadata),
        -- recomputed-affected-or-deleted after every write/delete path. item_count
        -- counts rendered LOGICAL items (mirror-paired), not physical rows.
        CREATE TABLE IF NOT EXISTS codex_conversation_rollups (
            conversation_key  TEXT NOT NULL PRIMARY KEY,
            source_root_key   TEXT NOT NULL,
            parent_thread_id  TEXT,
            item_count        INTEGER NOT NULL DEFAULT 0,
            started_utc       TEXT,
            last_activity_utc TEXT,
            project_key       TEXT,
            project_label     TEXT,
            models_json       TEXT,
            title             TEXT,
            render_revision   INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS idx_codex_conv_rollups_recent
            ON codex_conversation_rollups(last_activity_utc DESC, conversation_key DESC);

        -- codex_conversation_file_touches: write-class axis for the `files`
        -- search kind (§3.3). The richer outline file stats stay derived from
        -- retained event payloads at read time. source_path gives explicit
        -- lineage so the per-file delete/truncate/prune paths scope deletions
        -- exactly as they do for the other Codex families.
        CREATE TABLE IF NOT EXISTS codex_conversation_file_touches (
            message_id       INTEGER NOT NULL,
            conversation_key TEXT NOT NULL,
            source_path      TEXT NOT NULL,
            file_path        TEXT NOT NULL,
            tool             TEXT NOT NULL,
            UNIQUE(message_id, file_path, tool)
        );
        CREATE INDEX IF NOT EXISTS idx_codex_conv_touches_source
            ON codex_conversation_file_touches(source_path);

        CREATE TABLE IF NOT EXISTS cache_meta (
            key   TEXT PRIMARY KEY,
            value TEXT
        );
        """
    )
    # Inline migration: add session_id / project_path columns to session_files
    # if they're missing. These were added for A2 `session` subcommand metadata;
    # populated lazily in sync_cache() / _ensure_session_files_row().
    add_column_if_missing(conn, "session_files", "session_id", "TEXT")
    add_column_if_missing(conn, "session_files", "project_path", "TEXT")
    # #294 S1: old Codex accounting rows have no truthful provider-root or
    # conversation identity, so the linkage remains nullable until the guarded
    # byte-zero replay migration 024 arms re-derives them from source (#983).
    # Existing report selectors
    # intentionally keep selecting their shipped columns only.
    add_column_if_missing(conn, "codex_session_entries", "source_root_key", "TEXT")
    add_column_if_missing(conn, "codex_session_entries", "conversation_key", "TEXT")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_codex_entries_source_root "
        "ON codex_session_entries(source_root_key)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_codex_entries_conversation "
        "ON codex_session_entries(conversation_key)"
    )
    # #294 S3: the qualified accounting adapter is bounded by timestamp and
    # joins only through the S1 root-qualified conversation identity.  Keep
    # this re-derivable index in the version-gated schema path. Migration 024's
    # head bump delivered it to existing caches; future additions need their own
    # handler-owned delivery path.
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_codex_entries_ts_root_conversation "
        "ON codex_session_entries(timestamp_utc, source_root_key, conversation_key)"
    )
    # The per-file alias join in `_codex_conversation_metadata` matches on
    # (source_root_key, source_path). #566: this path is NOT unconditional —
    # `open_cache_db` runs the schema apply only when `user_version` differs
    # from the migration count — so the index also needs cache migration 042,
    # which delegates to the same helper.
    _apply_codex_entries_root_path_index(conn)
    # The per-file terminal thread facts seed a later append without rereading
    # the prefix. They are nullable for old cache rows; migration 024 never
    # fabricates these source facts and instead clears/rederives them.
    add_column_if_missing(conn, "codex_session_files", "source_root_key", "TEXT")
    add_column_if_missing(conn, "codex_session_files", "last_native_thread_id", "TEXT")
    add_column_if_missing(conn, "codex_session_files", "last_root_thread_id", "TEXT")
    add_column_if_missing(conn, "codex_session_files", "last_parent_thread_id", "TEXT")
    add_column_if_missing(conn, "codex_session_files", "last_conversation_key", "TEXT")
    # #294 S6: the terminal sticky-turn seed for delta resumes, alongside the
    # existing last_model/thread facts. A batch that ends after a turn_context
    # and resumes with a response_item stamps the correct effective turn.
    add_column_if_missing(conn, "codex_session_files", "last_turn_id", "TEXT")
    # account_key (#341, spec §2 cache.db): observe-and-stamp attribution rides a
    # NULLABLE column on every stamped-entry family — the read-side rule is
    # ``NULL ≡ unattributed`` (no NOT NULL, no default), so an unstamped legacy
    # row and a stably-unattributed ingest render identically. The Claude
    # families (session_entries/session_files) are backfilled from the cutover op
    # by cache migration 029; Codex families are stamped forward at ingest time
    # (per-root auth.json) and pre-feature Codex rows stay NULL per Q2. These
    # column-adds ride the migration-bumped head like every other cache column
    # addition (schema apply is version-gated, migrations-gotchas.md).
    add_column_if_missing(conn, "session_entries", "account_key", "TEXT")
    add_column_if_missing(conn, "session_files", "account_key", "TEXT")
    add_column_if_missing(conn, "codex_session_entries", "account_key", "TEXT")
    add_column_if_missing(conn, "codex_session_files", "account_key", "TEXT")
    # Public #5: whether ingestion actually reached the stored scan target.
    #
    # `_write_codex_file_batch` persists the file's full observed `st_size`
    # alongside whatever `final_offset` ingestion reached, and the delta
    # detector skips on `size == prev_size` without consulting the offset. A
    # hook-budgeted mid-file stop under that representation would make the
    # unread suffix permanently invisible on any rollout that never grows
    # again. This flag is what lets detection consult completeness first.
    #
    # DEFAULT 1 so every pre-existing row reads as complete, preserving today's
    # behaviour exactly — only a budgeted partial stop writes 0. NOT NULL with a
    # non-null default is a metadata-only ALTER in SQLite, so this does not
    # rewrite a large codex_session_files.
    #
    # It sits HERE, immediately after the last previously-added
    # codex_session_files column, and NOT beside last_turn_id where it reads
    # more naturally: ALTER TABLE ADD COLUMN appends, so an existing cache would
    # receive it after account_key while a fresh one built it before, and the
    # two would disagree on ordinal (the #195 hazard, stated there in the same
    # words).
    add_column_if_missing(
        conn, "codex_session_files", "ingest_complete",
        "INTEGER NOT NULL DEFAULT 1")
    _apply_codex_session_file_identity(conn)
    _apply_codex_container_cache_schema(conn)
    add_column_if_missing(conn, "quota_window_snapshots", "account_key", "TEXT")
    # #195: the cache-write TTL split. NULLable with NO DEFAULT — NULL is the
    # "split unknown" sentinel a pre-#195 row produces for free, and a real
    # zero (an all-5m turn) must stay distinguishable from it. Added via
    # add_column_if_missing ONLY, never in the CREATE TABLE DDL (the
    # account_key precedent): ALTER TABLE ADD COLUMN appends, so a column in
    # both places would sit at a different ordinal on fresh vs migrated DBs.
    add_column_if_missing(conn, "session_entries", "cache_create_1h_tokens", "INTEGER")
    add_column_if_missing(conn, "session_entries", "cache_create_5m_tokens", "INTEGER")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_codex_files_source_root "
        "ON codex_session_files(source_root_key)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_codex_files_conversation "
        "ON codex_session_files(last_conversation_key)"
    )
    # #181: materialize the only-ever-consumed extra `usage` key (`speed`) into
    # a real session_entries column so the hot cache read paths (iter_entries /
    # get_claude_session_entries) stop json.loads-ing the deeply-nested
    # usage_extra_json blob per row — that per-tick parse was pegging a core in
    # the dashboard. Idempotent column-add (no marker, no version), appended
    # after cost_usd_raw to match the CREATE TABLE order; cache migration 008
    # then backfills it from the legacy blob on existing rows.
    add_column_if_missing(conn, "session_entries", "speed", "TEXT")
    # #270: the durable per-row mutation signal. ``mutation_seq`` is a change
    # stamp bumped on every insert + every WHERE-passing in-place UPSERT (from a
    # cache_meta counter, ingest side); ``mutation_min_ts`` records the EARLIEST
    # event time the row has ever held, so a finalization that overwrites
    # ``timestamp_utc`` and moves the row across a bucket boundary still lets the
    # closed-bucket watermark reach the OLD bucket. Idempotent column-adds (no
    # marker, no version — a pure column+index add, not a framework migration);
    # ``INTEGER NOT NULL DEFAULT 0`` is a metadata-only add in SQLite (no table
    # rewrite on a large session_entries). The covering index
    # ``idx_entries_mutation_seq`` backs the one new query shape
    # ``MIN(mutation_min_ts) WHERE mutation_seq > ?`` (index-only range-min over
    # the delta) plus the ``WHERE mutation_seq > ?`` filters. Both the column
    # adds AND the index MUST run BEFORE the legacy FTS early-return below (the
    # ``_apply_cache_schema_legacy_early_return_before_new_table`` gotcha), so an
    # old cache.db that early-returns still receives them. The index create is
    # kept OUT of the top executescript on purpose: on an existing DB the CREATE
    # TABLE there is a no-op, so the columns do not exist yet and an index over
    # them would raise — it must follow the add_column_if_missing calls.
    add_column_if_missing(
        conn, "session_entries", "mutation_seq", "INTEGER NOT NULL DEFAULT 0")
    add_column_if_missing(conn, "session_entries", "mutation_min_ts", "TEXT")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_entries_mutation_seq "
        "ON session_entries(mutation_seq, mutation_min_ts)")
    # #279 S3 F3: DB-level idempotency backstop mirroring
    # codex_session_entries' UNIQUE(source_path, line_offset). Guarded and
    # OUTSIDE the top executescript: when the version gate opens, this function
    # runs BEFORE the migration dispatcher, so a legacy cache.db holding historical
    # physical-key duplicates must tolerate the index being ABSENT until cache
    # migration 020 dedups it — an unguarded CREATE UNIQUE INDEX here would
    # brick every open of such a DB before 020 could ever run. Fresh and clean
    # DBs get the index immediately; a dirty legacy one gets it from 020 (or the
    # first open after 020 dedups the duplicates). Kept after the
    # add_column_if_missing calls (like idx_entries_mutation_seq) so the columns
    # exist, and BEFORE the legacy-FTS early-return so an old-shape DB still
    # receives it.
    try:
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_entries_physical "
            "ON session_entries(source_path, line_offset)")
    except sqlite3.IntegrityError:
        pass
    # #944: write-time Claude cost attribution (derived tables, the link
    # column and its partial indexes). After the session_entries column adds
    # and BEFORE the legacy-FTS early return, like the indexes above.
    _apply_claude_attribution_schema(conn)
    # Existing-DB guard for the skill-content fold link (cctally-dev
    # skill-content-nesting): the message-level sourceToolUseID. Idempotent
    # column-add (no marker, no version); cache migration 006 then re-ingests
    # so the value actually lands on historical rows.
    add_column_if_missing(conn, "conversation_messages", "source_tool_use_id", "TEXT")
    # #177 Session 1: enriched data-contract columns. Idempotent column-adds (no
    # marker, no version — exactly like source_tool_use_id); cache migration 007
    # then re-ingests so the values actually land on historical rows.
    add_column_if_missing(conn, "conversation_messages", "stop_reason", "TEXT")
    add_column_if_missing(conn, "conversation_messages", "attribution_skill", "TEXT")
    add_column_if_missing(conn, "conversation_messages", "attribution_plugin", "TEXT")
    # #217 S1 / U7a: ``search_aux`` (the pre-#177-S6 non-prose FTS blob, always
    # '' since the split) is NO LONGER emitted here — a fresh install never
    # carries it, and cache migration ``016_drop_search_aux`` drops it from an
    # existing install once the migration-010 search split is consumed. The
    # legacy ``conversation_fts_aux`` test/fixture standup
    # (``_create_conversation_fts_aux_table``) adds the column locally itself.
    # #177 S6: the split non-prose search index — two columns so kind facets
    # (Tools / Thinking) are exact in SQL. The consolidated multi-column
    # conversation_fts(text, search_tool, search_thinking) indexes these.
    # Idempotent column-adds (no marker, no version); migration 010 backfills the
    # values onto existing history from blocks_json under the cache.db.lock flock.
    add_column_if_missing(
        conn, "conversation_messages", "search_tool", "TEXT NOT NULL DEFAULT ''")
    add_column_if_missing(
        conn, "conversation_messages", "search_thinking", "TEXT NOT NULL DEFAULT ''")
    # #302: the browse-rail DISPLAYED-enrichment columns on the conversation_sessions
    # rollup (git_branch / models_json / title). Idempotent column-adds (no marker,
    # no version — the repo's column-addition rule, NOT a raw ALTER in a migration
    # handler; Codex P1-2). They MUST land here — after the CREATE TABLE above (so
    # the table exists on a fresh DB) and BEFORE the legacy-FTS early-return below
    # (so an old-shape existing cache.db still receives them before any rail read
    # SELECTs them). Migration 023 arms the one-time full backfill that fills the
    # values on existing history; a fresh DB fills them at ingest.
    add_column_if_missing(conn, "conversation_sessions", "git_branch", "TEXT")
    add_column_if_missing(conn, "conversation_sessions", "models_json", "TEXT")
    add_column_if_missing(conn, "conversation_sessions", "title", "TEXT")
    # #682: one monotonic invalidation frontier per derived conversation.
    # Column additions remain in the idempotent schema path; the existing
    # rollup recompute chokepoints populate them on the first affected sync.
    add_column_if_missing(
        conn, "conversation_sessions", "render_revision",
        "INTEGER NOT NULL DEFAULT 0")
    add_column_if_missing(
        conn, "codex_conversation_rollups", "render_revision",
        "INTEGER NOT NULL DEFAULT 0")
    # #320: quota pool identity cannot depend on transcript events after the
    # store split. Stamp the active model directly on each compact physical
    # quota observation. Existing caches receive the nullable column here; 028
    # backfills it from the still-present legacy event corpus before dropping
    # that corpus.
    add_column_if_missing(conn, "quota_window_snapshots", "observed_model", "TEXT")
    # #416 spec §4.1/§4.2: the tolerance-anchored canonical reset, resolved at
    # INGEST over the complete population and stored beside the raw value (which
    # is retained unchanged as evidence). NULL means "not yet resolved" and every
    # reader falls back to the raw reset, i.e. exactly today's behaviour — so an
    # old binary reading a new cache, or a row written before migration 032's
    # backfill, degrades rather than breaking. Migration 032 arms the one-time
    # backfill over existing history.
    add_column_if_missing(
        conn, "quota_window_snapshots", "canonical_resets_at_utc", "TEXT")
    # Public #5: the index the exact physical-group filter seeks. Kept OUT of
    # the top executescript for the same reason as idx_entries_mutation_seq — on
    # an existing DB the CREATE TABLE there is a no-op, so observed_model /
    # canonical_resets_at_utc do not exist yet and an index over them would
    # raise; it must follow the add_column_if_missing calls above. Still BEFORE
    # the legacy-FTS early-return, so an old-shape cache.db receives it.
    _apply_codex_quota_group_index(conn)
    _apply_codex_quota_unresolved_model_index(conn)
    _apply_codex_quota_change_ledger(conn)
    # Keep additive columns in migration order before installing triggers.
    _apply_discovery_source_evidence(conn)
    _apply_codex_service_tier(conn)
    _apply_claude_deferred_incarnation(conn)
    _apply_codex_quota_occurrence_schema(conn)
    _apply_codex_accounting_change_ledger(conn)
    # #1207: end the transaction the ledger's cache_meta INSERT opened, or the
    # quota index builds below run inside it and hold the writer lock together.
    conn.commit()
    # #927: after cache_meta and the four families exist (spec §4.2 B1).
    _apply_codex_retained_identity_inventory(conn)
    # #901 (spec §5.1-§5.3): the latest-capture summary, the general loader's
    # ordering index, the W2 lookup indexes, the pricing model indexes and the
    # window-attribution read order (Amendment 1 item 1). BEFORE the
    # legacy-FTS early-return, so an old-shape cache.db gains them.
    _apply_codex_quota_latest_summary(conn)
    # #1033 §5.5: the reset-anchor evidence summary and its readiness state.
    _apply_codex_reset_anchor_evidence(conn)
    # #862 I8k: the cost-attribution revisions doctor's population memo reads.
    _apply_claude_attribution_revisions(conn)
    _apply_codex_quota_load_order_index(conn)
    # #862 Task B item 3: the bounded recent quota read's two indexes.
    _apply_codex_quota_recent_read_indexes(conn)
    # #862 I8t: the adoption read's canonical-reset range capture span.
    _apply_codex_quota_anchor_capture_index(conn)
    _apply_codex_capture_exceptions(conn)
    _apply_codex_hook_probe_indexes(conn)
    # #1207: each build above committed on its own; the rest of the schema
    # stays one transaction, ended by the commit on either exit below.
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
    _apply_codex_metadata_lookup_indexes(conn)
    _apply_pricing_model_indexes(conn)
    _apply_codex_window_attribution_read_index(conn)
    # #862 §5.1-§5.2: the accounting change feed and read models. After every
    # fed table and column above, BEFORE the legacy-FTS early return. Its
    # triggers wait for ``schema_migrations`` (absent on a brand-new store).
    # #1144 S1 §6.6.2: the Antigravity physical tables first (one of them is
    # fed), then the read models with the provider set the store records, so
    # a schema apply never widens a store and never narrows one.
    _apply_antigravity_accounting_schema(conn)
    _apply_accounting_read_models(conn, providers=accounting_shape(conn))
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_session_files_session_id "
        "ON session_files(session_id)"
    )
    # #294 S6: the independent Codex conversation FTS lifecycle. Run BEFORE (and
    # independent of) the Claude FTS branch below — the Claude branch early-returns
    # on a legacy conversation_fts(text) shape, so the Codex index must be stood up
    # here or a legacy-shape cache would never gain Codex search. Never touches any
    # Claude FTS object (conv_fts_* / conv_title_fts_*).
    _apply_codex_conversation_fts(conn)
    # FTS5 is optional in the sqlite build. Create the external-content index +
    # sync triggers as separate executes wrapped in one try; on failure create
    # NEITHER the table NOR the triggers (a trigger referencing a missing table
    # would itself error), set a persisted flag, and let search fall back to
    # LIKE. Spec §1. Idempotent (IF NOT EXISTS).
    if _fts5_available(conn):
        # #177 S6: if a LEGACY conversation_fts(text) shape is already present
        # (a pre-S6 install whose migration-010 backfill/swap has not yet run),
        # leave EVERYTHING untouched — the legacy table, the legacy aux table,
        # and the legacy triggers. The sync-side swap (_swap_conversation_fts_to_
        # split, under the cache.db.lock flock) owns the transition; re-applying
        # the schema must NOT race it or partially mutate the shape. A fresh
        # install (no conversation_fts) and an already-split shape both fall
        # through to the create/recover path below.
        legacy_present = (
            conn.execute(
                "SELECT 1 FROM sqlite_master "
                "WHERE type='table' AND name='conversation_fts'"
            ).fetchone() is not None
            and not _conversation_fts_is_split(conn))
        if legacy_present:
            conn.commit()
            return
        try:
            # Recovery (spec §1/P2): if a PRIOR run marked FTS unavailable,
            # conversation_messages rows were ingested (by sync_cache / the
            # backfill) WITHOUT the AFTER INSERT trigger ever indexing them —
            # or a prior downgrade dropped the index while leaving the base
            # rows. Detect that BEFORE clearing the flag so we can rebuild the
            # external-content index from conversation_messages below. A fresh
            # install never sets the flag, so this stays False and no rebuild
            # runs (the triggers index rows incrementally as they arrive). This
            # is ALSO the FTS5-unavailable migration-010 recovery seam: the
            # backfill ran the base-column UPDATEs but skipped the vtable DDL, so
            # the first FTS-capable open lands the split shape + rebuilds here.
            recovering = conn.execute(
                "SELECT 1 FROM cache_meta WHERE key='fts5_unavailable'"
            ).fetchone() is not None
            # #177 S6: the single consolidated multi-column external-content
            # table replaces the old prose + aux pair. Column names match the
            # content table BY NAME (external-content rule).
            conn.execute(_CONV_FTS_SPLIT_DDL)
            # Trigger DDL lives in ONE place (_CONV_FTS_TRIGGER_DDL) so this
            # initial create and the #138 storm-free full-clear
            # (clear_conversation_messages, which drops + recreates the trigger
            # set) can never drift.
            _create_conversation_fts_triggers(conn)
            # #217 S2 / E7: the external-content title FTS rides the SAME
            # FTS5-available envelope (P1-6). It is independent of the message
            # FTS (external-content over conversation_ai_titles, not
            # conversation_messages), so a failed message-FTS create above never
            # reaches here; but a failed title-FTS create must drop both message
            # and title triggers and mark unavailable, so the shared except below
            # owns the cleanup. Idempotent (IF NOT EXISTS).
            conn.execute(_CONV_TITLE_FTS_DDL)
            _create_conversation_title_fts_triggers(conn)
            if recovering:
                # Repopulate the freshly-(re)created index from the base table
                # so pre-recovery history is searchable. Cheap no-op when
                # conversation_messages is empty.
                _fts_integrity.conversation_fts_command(
                    conn, "conversation_fts", "rebuild")
                # The title FTS is external-content over conversation_ai_titles,
                # so a prior FTS5-unavailable run that ingested titles without the
                # AI trigger left the title index stale too — rebuild it the same
                # way (cheap no-op when conversation_ai_titles is empty).
                _fts_integrity.conversation_fts_command(
                    conn, "conversation_title_fts", "rebuild")
            conn.execute("DELETE FROM cache_meta WHERE key='fts5_unavailable'")
        except sqlite3.OperationalError:
            # partial create cleanup, then mark unavailable. _drop drops the
            # split trigger set (and any legacy aux trigger names, harmlessly)
            # plus the title trigger set, and we drop all three possible vtables,
            # so a failed create can't leave a live trigger over a missing table.
            _drop_conversation_fts_triggers(conn)
            _drop_conversation_title_fts_triggers(conn)
            try:
                conn.execute("DROP TABLE IF EXISTS conversation_fts")
                conn.execute("DROP TABLE IF EXISTS conversation_fts_aux")
                conn.execute("DROP TABLE IF EXISTS conversation_title_fts")
            except sqlite3.OperationalError:
                pass
            _set_cache_meta(conn, "fts5_unavailable", "1")
    else:
        # FTS5 is unavailable on THIS sqlite build. If a prior (FTS-capable)
        # run created the sync triggers, they now reference an unusable
        # conversation_fts and EVERY INSERT into conversation_messages would
        # raise "no such module: fts5". Because the conversation INSERT shares
        # sync_cache's per-file write transaction with session_entries, that
        # rollback would discard COST ingest too. Drop the orphan triggers so
        # writes succeed under the LIKE fallback. (The conversation_fts vtable
        # itself can't be DROPped without the fts5 module, but with no triggers
        # nothing writes to it.)
        _drop_conversation_fts_triggers(conn)
        # #217 S2 / E7 (P1-6): same hazard for the title FTS — a prior
        # FTS5-capable run may have left conv_title_fts_* triggers that now
        # reference an unusable conversation_title_fts. They fire inside the
        # SAME per-file ingest transaction (the conversation_ai_titles upsert),
        # so an orphan title trigger would roll back the cost ingest too. Drop
        # them under the LIKE fallback; kind=title degrades to a LIKE scan over
        # conversation_ai_titles.
        _drop_conversation_title_fts_triggers(conn)
        _set_cache_meta(conn, "fts5_unavailable", "1")
    # The FTS branch above issues DML (DELETE/INSERT on cache_meta) which opens
    # an implicit transaction under sqlite3's legacy autocommit mode. Close it
    # so the migration dispatcher's subsequent ``conn.execute("BEGIN")`` starts
    # cleanly (mirrors the bootstrap-rename commit envelope rationale).
    conn.commit()


def preread_pending_upgrade(conn: sqlite3.Connection) -> None:
    """Read the large b-trees that cache.db's pending quota and unowned-entry
    index builds and read-model resets will scan or drop, before the opener
    takes its exclusive flocks (#1207, #1203, #1245).

    On a large store those steps spend seconds reading cold pages, and inside
    a write transaction every other process waits for the disk. Reading the
    same pages first leaves them in the operating system's cache. It decides
    nothing and writes nothing: each step still checks its own conditions
    under the locks, so a skipped read costs time, never correctness. WAL
    only, because under a rollback journal a long read blocks writers. Each
    read is its own autocommitted statement, so no snapshot outlives one
    b-tree.
    """
    if str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower() != "wal":
        return
    objects = {
        str(name): (str(table), str(sql or ""))
        for name, table, sql in conn.execute(
            "SELECT name, tbl_name, sql FROM sqlite_master "
            "WHERE type IN ('table', 'index')")
    }
    if "schema_migrations" not in objects:
        return
    settled = {row[0] for row in conn.execute(
        "SELECT name FROM schema_migrations")}
    if "schema_migrations_skipped" in objects:
        settled.update(row[0] for row in conn.execute(
            "SELECT name FROM schema_migrations_skipped"))

    plan = []
    quota_indexes = {
        "idx_qws_codex_load_order", *CODEX_QUOTA_RECENT_READ_INDEXES,
        CODEX_QUOTA_ANCHOR_CAPTURE_INDEX, CODEX_CAPTURE_EXCEPTIONS_INDEX}
    if "quota_window_snapshots" in objects and quota_indexes - set(objects):
        plan.append("SELECT COUNT(*) FROM quota_window_snapshots NOT INDEXED")
    if ("codex_session_entries" in objects
            and CODEX_UNOWNED_ENTRIES_INDEX not in objects):
        plan.append("SELECT COUNT(*) FROM codex_session_entries NOT INDEXED")
    # The three migrations that drop every read model.
    if {ACCOUNTING_READ_MODELS_MIGRATION, ANTIGRAVITY_ACCOUNTING_MIGRATION,
            "060_codex_service_tier"} - settled:
        for kind, name in ACCOUNTING_READ_MODEL_OBJECTS:
            if kind == "trigger" or name not in objects:
                continue
            table, sql = objects[name]
            if kind == "table":
                plan.append(f"SELECT COUNT(*) FROM {name} NOT INDEXED")
                continue
            # SUM, because SQLite answers a bare COUNT(*) from the smallest
            # index, whichever one is named. A partial index serves only a
            # statement that repeats its WHERE.
            _, where, predicate = sql.partition(" WHERE ")
            plan.append(f"SELECT SUM(1) FROM {table} INDEXED BY {name}"
                        f"{where}{predicate}")
    if ("060_codex_service_tier" not in settled
            and "codex_session_files" in objects):
        plan.append("SELECT COUNT(*) FROM codex_session_files NOT INDEXED")

    for statement in plan:
        try:
            conn.execute(statement).fetchone()
        except sqlite3.DatabaseError:
            # Another opener may be upgrading this store right now, or a page
            # is damaged. The step that needs the b-tree meets that itself and
            # handles it as it always has: a failed migration is logged and
            # leaves the cache usable, so raising here would be worse.
            continue


def _apply_conversations_schema(conn: sqlite3.Connection) -> None:
    """Create the #320 transcript/search database schema.

    The historical cache schema remains the migration-fixture source of truth.
    Reuse it here, then remove the compact accounting families so conversation
    queries can resolve those names through the read-only ``cache_db``
    attachment. Empty compatibility tables may still exist in cache.db for old
    migration handlers, but all live transcript rows belong here.
    """
    # The first open projects the historical monolithic schema into the new
    # store. Avoid repeating that create-then-drop work on every conversation
    # endpoint: it writes sqlite_schema and WAL pages even when no transcript
    # data changed. Future conversation schema revisions must bump this marker.
    try:
        current = conn.execute(
            "SELECT value FROM cache_meta "
            "WHERE key='conversation_schema_version'"
        ).fetchone()
    except sqlite3.OperationalError:
        current = None
    if current is not None and current[0] == "2":
        _apply_codex_find_projection_schema(conn)
        _apply_conversation_generation_schema(conn)
        _apply_codex_conversation_source_identity(conn)
        _apply_conversation_latest_meta_indexes(conn)
        _apply_codex_conversation_container_schema(conn)
        _apply_conversation_source_evidence(conn)
        return

    _apply_cache_schema(conn)
    conn.executescript(
        """
        DROP TABLE IF EXISTS session_entries;
        DROP TABLE IF EXISTS session_files;
        DROP TABLE IF EXISTS codex_session_entries;
        DROP TABLE IF EXISTS codex_session_files;
        DROP TABLE IF EXISTS quota_window_snapshots;
        -- Public #5: the quota change ledger is an accounting concern that
        -- rides in via _apply_cache_schema above. Dropping the snapshots table
        -- already removed its triggers (SQLite drops a table's triggers with
        -- it), so this only clears the now-orphan ledger and keeps
        -- conversations.db transcripts-only.
        DROP TABLE IF EXISTS quota_window_change_log;
        -- #968: only the conversation twins belong in this store.
        DROP TABLE IF EXISTS codex_prune_debt;
        DROP TABLE IF EXISTS codex_barrier_membership;
        DROP TABLE IF EXISTS codex_barrier_targets;
        DROP TABLE IF EXISTS codex_barrier_population;
        DROP TABLE IF EXISTS codex_barrier_certificates;
        DROP TABLE IF EXISTS codex_barrier_repairs;
        DROP TABLE IF EXISTS codex_barrier_entry_threads;
        DROP TABLE IF EXISTS codex_accounting_change_log;
        DROP TABLE IF EXISTS codex_conversation_threads;
        DROP TABLE IF EXISTS codex_source_roots;
        -- #416: the Codex attribution map is a cache.db accounting concern; it
        -- rides in via _apply_cache_schema above and is dropped here with the
        -- rest of the accounting families so conversations.db stays transcripts-only.
        DROP TABLE IF EXISTS codex_file_accounts;
        DROP TABLE IF EXISTS codex_file_incarnations;
        -- #500: the operator's window-attribution index is the same kind of
        -- cache.db accounting concern and rides in the same way. Dropping the
        -- table also drops idx_codex_window_attributions_root, because SQLite
        -- drops a table's indexes with it. Guarded by
        -- tests/test_conversations_transcripts_only.py, which derives its
        -- expectation from COVERAGE_CACHE_FAMILIES rather than restating a list.
        DROP TABLE IF EXISTS codex_window_attributions;
        -- #901: the latest-capture summary is a cache.db read model over
        -- quota_window_snapshots, which was dropped above together with its
        -- triggers and seek index. Drop the table as well.
        DROP TABLE IF EXISTS codex_quota_partition_latest;
        -- #944: the Claude cost attribution tables are cache.db accounting
        -- state; conversation code reads them through the cache_db attachment.
        DROP TABLE IF EXISTS claude_account_timeline;
        DROP TABLE IF EXISTS claude_cost_decisions;
        -- #927: the retained-identity inventory is cache.db prune state. Its
        -- triggers went with the four family tables dropped above.
        DROP TABLE IF EXISTS codex_retained_identities;
        -- #1033: the reset-anchor evidence summary is a cache.db read model
        -- over quota_window_snapshots, whose drop above took its triggers;
        -- dropping the table takes its stale index.
        DROP TABLE IF EXISTS codex_reset_anchor_evidence;
        -- #973: the quota occurrence store (its occurrences, placements, owed
        -- domains and dictionaries) and its re-read debt are cache.db
        -- placement state; dropping a table takes its indexes.
        DROP TABLE IF EXISTS codex_quota_occurrences;
        DROP TABLE IF EXISTS codex_quota_placements;
        DROP TABLE IF EXISTS codex_quota_dirty_domains;
        DROP TABLE IF EXISTS codex_quota_domains;
        DROP TABLE IF EXISTS codex_quota_identities;
        DROP TABLE IF EXISTS codex_quota_limit_keys;
        DROP TABLE IF EXISTS codex_quota_segments;
        DROP TABLE IF EXISTS codex_quota_file_identities;
        DROP TABLE IF EXISTS codex_quota_reread_debt;
        -- #862 I8k: the cost-attribution revisions are cache.db state; their
        -- triggers went with session_entries and claude_cost_decisions.
        DROP TABLE IF EXISTS claude_attribution_revisions;
        -- #862: the accounting change feed and read models are cache.db
        -- state. The fed tables dropped above took their triggers; the
        -- readiness triggers live on cache_meta, which this store keeps, so
        -- they are dropped explicitly before their tables.
        DROP TRIGGER IF EXISTS trg_rm_codex_clear_ins;
        DROP TRIGGER IF EXISTS trg_rm_codex_clear_upd;
        DROP TRIGGER IF EXISTS trg_rm_codex_complete;
        DROP TRIGGER IF EXISTS trg_rm_claude_fence;
        DROP TRIGGER IF EXISTS trg_rm_claude_fence_complete_ins;
        DROP TRIGGER IF EXISTS trg_rm_claude_fence_complete_upd;
        DROP TABLE IF EXISTS accounting_feed_state;
        DROP TABLE IF EXISTS accounting_provider_state;
        DROP TABLE IF EXISTS accounting_change_feed;
        DROP TABLE IF EXISTS accounting_insert_probe;
        DROP TABLE IF EXISTS accounting_feed_consumers;
        DROP TABLE IF EXISTS read_model_generations;
        DROP TABLE IF EXISTS read_model_generation_leases;
        DROP TABLE IF EXISTS accounting_contrib;
        DROP TABLE IF EXISTS accounting_rollup;
        DROP TABLE IF EXISTS claude_entry_order;
        DROP TABLE IF EXISTS codex_entry_order;
        DROP TABLE IF EXISTS claude_session_proj;
        DROP TABLE IF EXISTS codex_session_proj;
        DROP TABLE IF EXISTS claude_path_state;
        DROP TABLE IF EXISTS accounting_membership;
        DROP TABLE IF EXISTS claude_path_bucket;
        DROP TABLE IF EXISTS claude_project_activity;
        DROP TABLE IF EXISTS claude_orphan_paths;
        DROP TABLE IF EXISTS codex_metadata_class;
        DROP TABLE IF EXISTS codex_alias_winner;
        DROP TABLE IF EXISTS codex_retired_copies;
        DROP TABLE IF EXISTS codex_cursor_facts;
        DROP TABLE IF EXISTS codex_crossing_marginals;
        DROP TABLE IF EXISTS read_model_scope_revisions;
        DROP TABLE IF EXISTS read_model_fences;
        DROP TABLE IF EXISTS read_model_frozen_publication;
        DROP TABLE IF EXISTS read_model_counts;
        DROP TABLE IF EXISTS codex_alias_count;
        DROP TABLE IF EXISTS discovery_orphan_candidates;
        -- #1144 S1: the Antigravity attempt ledger and its evidence are
        -- cache.db accounting state; dropping each table takes its indexes.
        DROP TABLE IF EXISTS antigravity_lineages;
        DROP TABLE IF EXISTS antigravity_profiles;
        DROP TABLE IF EXISTS antigravity_roots;
        DROP TABLE IF EXISTS antigravity_root_aliases;
        DROP TABLE IF EXISTS antigravity_sources;
        DROP TABLE IF EXISTS antigravity_images;
        DROP TABLE IF EXISTS antigravity_image_members;
        DROP TABLE IF EXISTS antigravity_conversations;
        DROP TABLE IF EXISTS antigravity_attempts;
        DROP TABLE IF EXISTS antigravity_observations;
        DROP TABLE IF EXISTS antigravity_walks;

        CREATE TABLE IF NOT EXISTS conversation_source_files (
            path             TEXT PRIMARY KEY,
            size_bytes       INTEGER NOT NULL,
            mtime_ns         INTEGER NOT NULL,
            last_byte_offset INTEGER NOT NULL,
            last_ingested_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS codex_conversation_source_files (
            path                         TEXT PRIMARY KEY,
            size_bytes                   INTEGER NOT NULL,
            mtime_ns                     INTEGER NOT NULL,
            last_byte_offset             INTEGER NOT NULL,
            last_ingested_at             TEXT NOT NULL,
            source_root_key              TEXT,
            last_session_id              TEXT,
            last_model                   TEXT,
            last_total_tokens            INTEGER,
            last_native_thread_id        TEXT,
            last_root_thread_id          TEXT,
            last_parent_thread_id        TEXT,
            last_conversation_key        TEXT,
            last_turn_id                 TEXT
        );
        """
    )
    # #347: transcript attribution belongs to the physical rows.  These are
    # pure column additions; migration 005 owns only the one-time legacy
    # backfill policy.  NULL is the stored spelling of the `unattributed`
    # sentinel, matching the accounting cache contract from #341.
    add_column_if_missing(conn, "conversation_messages", "account_key", "TEXT")
    add_column_if_missing(conn, "codex_conversation_events", "account_key", "TEXT")
    add_column_if_missing(conn, "codex_conversation_messages", "account_key", "TEXT")
    # #1068 D2: the rollup row's input fingerprint (NULL = uncertified). A
    # fresh install gets it here, because it stamps migration 013 without
    # running it; existing stores receive it from 013, since this branch runs
    # only for a store without the current schema marker.
    add_column_if_missing(
        conn, "conversation_sessions", "input_fingerprint", "TEXT")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_conv_messages_account_session "
        "ON conversation_messages(account_key, session_id, timestamp_utc, id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_codex_conv_messages_account_conversation "
        "ON codex_conversation_messages(account_key, conversation_key, timestamp_utc, id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_codex_events_account_conversation "
        "ON codex_conversation_events(account_key, conversation_key, line_offset)"
    )
    conn.execute(
        "INSERT INTO cache_meta(key,value) VALUES "
        "('conversation_schema_version','2') "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value"
    )
    _apply_codex_find_projection_schema(conn)
    _apply_conversation_generation_schema(conn)
    _apply_codex_conversation_source_identity(conn)
    _apply_conversation_latest_meta_indexes(conn)
    _apply_codex_conversation_container_schema(conn)
    _apply_conversation_source_evidence(conn)


def _ensure_codex_session_meta_provenance_index(
    conn: sqlite3.Connection,
) -> bool:
    """Ensure the account-scoped anonymization provenance index exists.

    ``codex_conversation_events`` is an append-only physical log and can be
    much larger than the normalized transcript.  The scoped anonymizer reads
    only ``session_meta`` payloads, so an index restricted to that record type
    makes the read proportional to the retained provenance rows rather than
    every event.  This is an idempotent, data-free schema ensure run by the
    conversations dispatcher on both its fast and pending paths; keeping the
    helper here also gives the schema migration layer one stable delivery
    point for fresh and already-current stores.

    A pre-conversations store may not have the event table yet.  That is a
    valid no-op; the schema apply creates it before the dispatcher runs.
    Other SQLite errors propagate so a damaged store cannot silently fall back
    to a full physical-event scan.
    """
    if conn.execute(
        "SELECT 1 FROM sqlite_master "
        "WHERE type='table' AND name='codex_conversation_events'"
    ).fetchone() is None:
        return False
    if conn.execute(
        "SELECT 1 FROM sqlite_master "
        "WHERE type='index' AND name='idx_codex_events_session_meta_provenance'"
    ).fetchone() is not None:
        return True
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_codex_events_session_meta_provenance "
        "ON codex_conversation_events("
        "source_root_key, account_key, conversation_key, payload_json) "
        "WHERE record_type='session_meta'"
    )
    conn.commit()
    return True


#: `cache_meta` keys the stamp backfill uses. The cursor is the durable resume
#: point (the last source path whose rows are fully stamped); the completion
#: marker is what a rebuild's publication gate reads. Both are values, not
#: schema, so a store that has finished the backfill carries only the marker.
CLAUDE_STAMP_BACKFILL_CURSOR_KEY = "claude_account_stamp_backfill_cursor"
CLAUDE_STAMP_COVERAGE_COMPLETE_KEY = "claude_account_stamp_coverage_complete"

#: Column shapes for the two staging tables, mirroring their live twins. Kept
#: as literals rather than derived from `PRAGMA table_info` at runtime: a
#: staging table whose shape is read off the live one at open time would follow
#: the live table silently through a future column addition, and the publish
#: `INSERT ... SELECT *` would then succeed against a shape nobody reviewed.
#: A future column addition must edit BOTH, which is the point.
_CONVERSATION_GENERATION_DDL = """
    CREATE TABLE IF NOT EXISTS conversation_ai_titles_staging (
        session_id  TEXT NOT NULL PRIMARY KEY,
        ai_title    TEXT NOT NULL,
        source_path TEXT,
        byte_offset INTEGER NOT NULL
    );
    CREATE TABLE IF NOT EXISTS conversation_sessions_staging (
        session_id          TEXT NOT NULL PRIMARY KEY,
        msg_count           INTEGER NOT NULL DEFAULT 0,
        started_utc         TEXT,
        last_activity_utc   TEXT,
        project_label       TEXT,
        cost_usd            REAL NOT NULL DEFAULT 0,
        cache_rebuild_count INTEGER NOT NULL DEFAULT 0,
        git_branch          TEXT,
        models_json         TEXT,
        title               TEXT,
        render_revision     INTEGER NOT NULL DEFAULT 0,
        input_fingerprint   TEXT
    );
    CREATE TABLE IF NOT EXISTS claude_conversation_account_stamps (
        canonical_source_path TEXT    NOT NULL,
        source_incarnation_id TEXT    NOT NULL,
        byte_offset           INTEGER NOT NULL,
        record_sha256         TEXT    NOT NULL,
        account_key           TEXT,
        PRIMARY KEY(canonical_source_path, source_incarnation_id,
                    byte_offset, record_sha256)
    ) WITHOUT ROWID;
    CREATE TABLE IF NOT EXISTS claude_conversation_account_stamp_gaps (
        source_path TEXT    NOT NULL,
        byte_offset INTEGER NOT NULL,
        cause       TEXT    NOT NULL,
        account_key TEXT,
        PRIMARY KEY(source_path, byte_offset)
    ) WITHOUT ROWID;
"""


def _apply_conversation_generation_schema(conn: sqlite3.Connection) -> None:
    """Create #752's staging tables and #777's durable account stamps.

    Called from BOTH branches of `_apply_conversations_schema` — the
    version-current early return and the full apply — exactly like
    `_apply_codex_find_projection_schema`, so migration 009 can deliver the
    objects to an existing store without replaying the much larger historical
    transcript schema.

    **The staging tables carry no FTS and no triggers.** `conversation_title_fts`
    is an external-content FTS5 index bound BY NAME to `conversation_ai_titles`,
    and it follows the live table through the existing `conv_title_fts_ai` /
    `_ad` / `_au` triggers. A staging table with its own index would have to be
    swapped too, which is the reader-routing problem the narrowed #752 design
    exists to avoid.

    **`claude_conversation_account_stamps` is the one table in this store that
    a replay cannot reconstruct.** Everything else in `conversations.db` can be
    rebuilt from provider JSONL; an observation-time account attribution cannot,
    because the transcript does not record which account was active when the
    bytes arrived.
    That is why a rebuild reads attribution back from here instead of stamping
    every replayed row with the currently active identity.

    All four identity columns are NOT NULL and form the primary key;
    `account_key` is nullable, and NULL is the stored spelling of
    `unattributed`, matching the rest of the store. `WITHOUT ROWID` because the
    table is all key and one small value, and every access is by the full key.

    `claude_conversation_account_stamp_gaps` is what "explicitly classified"
    means for a record whose bytes cannot be digested — a source file deleted
    since ingestion, or one truncated below the offset. Such a row still holds
    the attribution the pre-rebuild `conversation_messages` row carried, which
    is the same evidence a stamp holds, minus the digest that would let it
    survive the file being rewritten. Recording it is strictly better than
    discarding it: without the gaps table, every orphaned path's attribution
    would be lost at the first rebuild, which is the loss the backfill exists
    to prevent.
    """
    conn.executescript(_CONVERSATION_GENERATION_DDL)
    # #777: the source-incarnation identity. `size_bytes`/`mtime_ns` stay
    # observations; these four are identity. `_conversation_target_risk`
    # decides the size-preserving case on mtime and is defeated by a `touch`,
    # so the committed-prefix digest is what makes the promise absolute.
    add_column_if_missing(conn, "conversation_source_files", "device_id",
                          "INTEGER")
    add_column_if_missing(conn, "conversation_source_files", "inode",
                          "INTEGER")
    add_column_if_missing(conn, "conversation_source_files",
                          "source_incarnation_id", "TEXT")
    add_column_if_missing(conn, "conversation_source_files",
                          "committed_prefix_sha256", "TEXT")
    # A store with no retained messages has nothing to backfill, so its stamp
    # coverage is complete by construction and the rebuild gate must let it
    # through. Without this a FRESH install would be refused every rebuild,
    # because the completion marker is written only by migration 009 — which a
    # fresh install stamps without running. Same shape as the Codex find
    # projection's fresh-store completion beside it.
    if conn.execute(
        "SELECT 1 FROM cache_meta WHERE key=?",
        (CLAUDE_STAMP_COVERAGE_COMPLETE_KEY,),
    ).fetchone() is None and conn.execute(
        "SELECT 1 FROM conversation_messages LIMIT 1"
    ).fetchone() is None:
        _set_cache_meta(conn, CLAUDE_STAMP_COVERAGE_COMPLETE_KEY, "1")


def _apply_codex_conversation_source_identity(conn: sqlite3.Connection) -> None:
    """Deliver the Codex transcript cursor's file identity (#769 S6, #716 A).

    The twin of :func:`_apply_codex_session_file_identity` for
    ``codex_conversation_source_files``. Same nullable shape, same reason for
    not backfilling, same ``add_column_if_missing``-only delivery. The two
    tables are one frontier root set, so an identity added to only one half
    would let the accounting frontier and the conversation frontier disagree
    about whether the pathname still names the file each of them read.
    """
    add_column_if_missing(
        conn, "codex_conversation_source_files", "device_id", "INTEGER")
    add_column_if_missing(
        conn, "codex_conversation_source_files", "inode", "INTEGER")


def _apply_conversation_latest_meta_indexes(conn: sqlite3.Connection) -> None:
    """The latest-metadata lookups' partial indexes (#901 Q11, 901-PA-001 b).

    ``_lib_conversation_query._session_latest_meta_map`` resolves a session's
    latest non-NULL ``cwd`` and latest non-NULL ``git_branch`` with two
    ``LIMIT 1`` lookups ordered ``timestamp_utc DESC, id DESC``. Each partial
    index holds exactly the rows its lookup may return, in that order, so the
    lookup is one seek however long the session is and however sparse its
    metadata. The window query they replace sorted every touched session's
    whole history through temp b-trees on each conversation-sync pass (9.56 MB
    of temp in one measured call over a long session).

    Called by the fresh-install schema apply and by conversations migration
    011, so both shapes converge. Skipped when ``conversation_messages`` is
    absent (a reachable state, not a corrupt one).
    """
    if not _table_exists(conn, "conversation_messages"):
        return
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_conv_session_latest_cwd "
        "ON conversation_messages(session_id, timestamp_utc, id) "
        "WHERE cwd IS NOT NULL"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_conv_session_latest_git_branch "
        "ON conversation_messages(session_id, timestamp_utc, id) "
        "WHERE git_branch IS NOT NULL"
    )


def _apply_codex_find_projection_schema(conn: sqlite3.Connection) -> None:
    """Create #482's disposable visible-text projection tables.

    This helper is called even when the conversations base-schema marker is
    current: migration 004 must be able to add the derivation without bumping
    or replaying the much larger historical transcript schema.
    """
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS codex_find_projection (
            message_id          INTEGER NOT NULL,
            conversation_key    TEXT NOT NULL,
            item_key            TEXT NOT NULL,
            block_key           TEXT NOT NULL,
            container_block_key TEXT NOT NULL,
            surface             TEXT NOT NULL
                                CHECK(surface IN ('body','call','output','completion')),
            render_order        INTEGER NOT NULL,
            projected_text      TEXT NOT NULL,
            leaves_json         TEXT NOT NULL,
            disclosure_json     TEXT NOT NULL,
            projection_version  INTEGER NOT NULL,
            PRIMARY KEY(message_id, surface),
            FOREIGN KEY(message_id) REFERENCES codex_conversation_messages(id)
                ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS idx_codex_find_projection_conversation_order
            ON codex_find_projection(
                conversation_key, render_order, message_id, surface
            );
        CREATE TRIGGER IF NOT EXISTS codex_find_projection_message_ad
        AFTER DELETE ON codex_conversation_messages BEGIN
            DELETE FROM codex_find_projection WHERE message_id=old.id;
        END;
        """
    )
    # Fresh stores are complete without a backfill. Populated upgrades are
    # armed by migration 004 under the provider flock.
    has_state = conn.execute(
        "SELECT 1 FROM cache_meta WHERE key IN "
        "('codex_find_projection_complete_version',"
        " 'codex_find_projection_backfill_pending') LIMIT 1"
    ).fetchone()
    if has_state is None and conn.execute(
        "SELECT 1 FROM codex_conversation_messages LIMIT 1"
    ).fetchone() is None:
        _set_cache_meta(
            conn,
            "codex_find_projection_complete_version",
            str(CODEX_FIND_PROJECTION_VERSION),
        )
        _set_cache_meta(conn, "codex_find_projection_generation", "0")


#: Every surviving table, view, trigger and index declared by
#: ``_apply_conversations_schema``, and how it reaches an already-current
#: conversations.db (#580).  Most transcript objects predate this registry and
#: are therefore frozen baseline records.  In particular, the three account
#: indexes added by ``b3f859fec`` do NOT claim a migration: their DDL was not
#: owned by the migration handler and only reached existing stores because a
#: later registry-head bump happened to re-run the schema apply.  The Codex find
#: projection is the one audited family with handler-owned delivery DDL.
CONVERSATIONS_REDERIVABLE_OBJECTS: "tuple[SchemaDeliveryObject, ...]" = (
    # ── frozen baseline: audited objects without handler-owned delivery DDL ──
    # Same column-kind baseline rule as the cache registry above. This store is
    # projected from the cache schema, so most of these are the same physical
    # declarations scoped to the tables conversations.db actually carries; all
    # twelve were verified present in a real production conversations.db.
    SchemaDeliveryObject("column", "codex_conversation_events.account_key", None, None),
    SchemaDeliveryObject("column", "codex_conversation_messages.account_key", None, None),
    SchemaDeliveryObject("column", "conversation_messages.account_key", None, None),
    SchemaDeliveryObject("column", "conversation_messages.attribution_plugin", None, None),
    SchemaDeliveryObject("column", "conversation_messages.attribution_skill", None, None),
    SchemaDeliveryObject("column", "conversation_messages.search_thinking", None, None),
    SchemaDeliveryObject("column", "conversation_messages.search_tool", None, None),
    SchemaDeliveryObject("column", "conversation_messages.source_tool_use_id", None, None),
    SchemaDeliveryObject("column", "conversation_messages.stop_reason", None, None),
    SchemaDeliveryObject("column", "conversation_sessions.git_branch", None, None),
    SchemaDeliveryObject("column", "conversation_sessions.models_json", None, None),
    SchemaDeliveryObject("column", "conversation_sessions.title", None, None),
    SchemaDeliveryObject(
        "index", "idx_codex_conv_messages_account_conversation", None, None),
    SchemaDeliveryObject("index", "idx_codex_conv_msgs_conversation", None, None),
    SchemaDeliveryObject("index", "idx_codex_conv_msgs_source", None, None),
    SchemaDeliveryObject("index", "idx_codex_conv_rollups_recent", None, None),
    SchemaDeliveryObject("index", "idx_codex_conv_touches_source", None, None),
    SchemaDeliveryObject(
        "index", "idx_codex_events_account_conversation", None, None),
    SchemaDeliveryObject("index", "idx_codex_events_conversation", None, None),
    SchemaDeliveryObject("index", "idx_codex_events_timestamp", None, None),
    SchemaDeliveryObject("index", "idx_conv_messages_account_session", None, None),
    SchemaDeliveryObject("index", "idx_conv_session_ts", None, None),
    SchemaDeliveryObject("index", "idx_conv_session_uuid", None, None),
    SchemaDeliveryObject("index", "idx_conv_sessions_recent", None, None),
    SchemaDeliveryObject("index", "idx_conv_source", None, None),
    SchemaDeliveryObject("index", "idx_conv_turnkey", None, None),
    SchemaDeliveryObject("index", "idx_conversation_messages_cwd", None, None),
    SchemaDeliveryObject(
        "index", "idx_conversation_messages_model_session", None, None),
    SchemaDeliveryObject("index", "idx_file_touches_path", None, None),
    SchemaDeliveryObject("table", "cache_meta", None, None),
    SchemaDeliveryObject("table", "codex_conversation_events", None, None),
    SchemaDeliveryObject("table", "codex_conversation_file_touches", None, None),
    SchemaDeliveryObject("table", "codex_conversation_fts", None, None),
    SchemaDeliveryObject("table", "codex_conversation_messages", None, None),
    SchemaDeliveryObject("table", "codex_conversation_rollups", None, None),
    SchemaDeliveryObject("table", "codex_conversation_source_files", None, None),
    SchemaDeliveryObject("table", "conversation_ai_titles", None, None),
    SchemaDeliveryObject("table", "conversation_file_touches", None, None),
    SchemaDeliveryObject("table", "conversation_fts", None, None),
    SchemaDeliveryObject("table", "conversation_messages", None, None),
    SchemaDeliveryObject("table", "conversation_sessions", None, None),
    SchemaDeliveryObject("table", "conversation_source_files", None, None),
    SchemaDeliveryObject("table", "conversation_title_fts", None, None),
    SchemaDeliveryObject("trigger", "codex_conv_fts_ad", None, None),
    SchemaDeliveryObject("trigger", "codex_conv_fts_ai", None, None),
    SchemaDeliveryObject("trigger", "codex_conv_fts_au", None, None),
    SchemaDeliveryObject("trigger", "conv_fts_ad", None, None),
    SchemaDeliveryObject("trigger", "conv_fts_ai", None, None),
    SchemaDeliveryObject("trigger", "conv_fts_au", None, None),
    SchemaDeliveryObject("trigger", "conv_title_fts_ad", None, None),
    SchemaDeliveryObject("trigger", "conv_title_fts_ai", None, None),
    SchemaDeliveryObject("trigger", "conv_title_fts_au", None, None),
    # ── post-baseline: each migration owns the object's delivery DDL ──
    SchemaDeliveryObject(
        "column", "codex_conversation_rollups.render_revision", None,
        "008_conversation_render_revision"),
    SchemaDeliveryObject(
        "column", "conversation_sessions.render_revision", None,
        "008_conversation_render_revision"),
    SchemaDeliveryObject(
        "index", "idx_codex_find_projection_conversation_order",
        "_apply_codex_find_projection_schema", "004_codex_find_projection"),
    SchemaDeliveryObject(
        "table", "codex_find_projection",
        "_apply_codex_find_projection_schema", "004_codex_find_projection"),
    SchemaDeliveryObject(
        "trigger", "codex_find_projection_message_ad",
        "_apply_codex_find_projection_schema", "004_codex_find_projection"),
    SchemaDeliveryObject(
        "column", "conversation_source_files.committed_prefix_sha256",
        "_apply_conversation_generation_schema",
        "009_conversation_title_staging_and_account_stamps"),
    SchemaDeliveryObject(
        "column", "conversation_source_files.device_id",
        "_apply_conversation_generation_schema",
        "009_conversation_title_staging_and_account_stamps"),
    SchemaDeliveryObject(
        "column", "conversation_source_files.inode",
        "_apply_conversation_generation_schema",
        "009_conversation_title_staging_and_account_stamps"),
    SchemaDeliveryObject(
        "column", "conversation_source_files.source_incarnation_id",
        "_apply_conversation_generation_schema",
        "009_conversation_title_staging_and_account_stamps"),
    SchemaDeliveryObject(
        "column", "codex_conversation_source_files.device_id",
        "_apply_codex_conversation_source_identity",
        "010_codex_conversation_source_file_identity"),
    SchemaDeliveryObject(
        "column", "codex_conversation_source_files.inode",
        "_apply_codex_conversation_source_identity",
        "010_codex_conversation_source_file_identity"),
    SchemaDeliveryObject(
        "index", "idx_conv_session_latest_cwd",
        "_apply_conversation_latest_meta_indexes",
        "011_conversation_latest_meta_indexes"),
    SchemaDeliveryObject(
        "index", "idx_conv_session_latest_git_branch",
        "_apply_conversation_latest_meta_indexes",
        "011_conversation_latest_meta_indexes"),
    *(SchemaDeliveryObject(
        "column", f"codex_conversation_source_files.{column}",
        "_apply_codex_conversation_container_schema",
        "012_codex_conversation_containers")
      for column, _decl in _CODEX_CONTAINER_CURSOR_COLUMNS),
    *(SchemaDeliveryObject(
        "table", table, "_apply_codex_conversation_container_schema",
        "012_codex_conversation_containers")
      for table in _CODEX_968_CONVERSATIONS_TABLES),
    SchemaDeliveryObject(
        "index", "idx_codex_published_threads_parent",
        "_apply_codex_conversation_container_schema",
        "012_codex_conversation_containers"),
    SchemaDeliveryObject(
        "table", "claude_conversation_account_stamp_gaps",
        "_apply_conversation_generation_schema",
        "009_conversation_title_staging_and_account_stamps"),
    SchemaDeliveryObject(
        "column", "conversation_sessions.input_fingerprint", None,
        "013_conversation_sessions_input_fingerprint"),
    *(SchemaDeliveryObject(
        "column", name, "_apply_conversation_source_evidence",
        "014_discovery_source_evidence")
      for name in (
          "conversation_source_files.source_ctime_ns",
          "codex_conversation_source_files.source_ctime_ns",
          "codex_conversation_source_files.head_sha256",
          "codex_conversation_source_files.tail_sha256")),
    SchemaDeliveryObject(
        "table", "claude_conversation_account_stamps",
        "_apply_conversation_generation_schema",
        "009_conversation_title_staging_and_account_stamps"),
    SchemaDeliveryObject(
        "table", "conversation_ai_titles_staging",
        "_apply_conversation_generation_schema",
        "009_conversation_title_staging_and_account_stamps"),
    SchemaDeliveryObject(
        "table", "conversation_sessions_staging",
        "_apply_conversation_generation_schema",
        "009_conversation_title_staging_and_account_stamps"),
)


def _fts5_available(conn: sqlite3.Connection) -> bool:
    """True if this sqlite build can create an FTS5 table. Cheap probe on a
    temp table that is created then dropped. Hidden test seam: tests monkeypatch
    this to False to exercise the LIKE fallback."""
    try:
        conn.execute("CREATE VIRTUAL TABLE IF NOT EXISTS _fts5_probe USING fts5(x)")
        conn.execute("DROP TABLE IF EXISTS _fts5_probe")
        return True
    except sqlite3.OperationalError:
        return False


def _set_cache_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS cache_meta (key TEXT PRIMARY KEY, value TEXT)")
    conn.execute("INSERT INTO cache_meta(key, value) VALUES(?, ?) "
                 "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))


@conversations_migration("001_adopt_schema_version_marker")
def _conv_001_adopt_schema_version_marker(conn: sqlite3.Connection) -> None:
    """Bring conversations.db under the migration framework (spec §7.2).

    Adoption, not migration: ``_apply_conversations_schema`` (run before the
    dispatcher in ``open_conversations_db``) already owns the physical schema and
    the ``cache_meta['conversation_schema_version']`` marker. On an EXISTING
    populated DB the store's version gate keeps ``_apply_conversations_schema``
    from re-running the schema (its own marker short-circuit), and the
    dispatcher's data-emptiness probe (``conversation_messages`` /
    ``conversation_source_files``) classifies the DB as NON-fresh so this handler
    runs and the dispatcher stamps the marker + advances ``user_version`` to 1
    WITHOUT touching a single transcript row. On a FRESH DB the dispatcher's
    fresh-install path stamps the marker without invoking this handler at all.

    The handler is a self-contained, idempotent no-op-equivalent: it re-asserts
    the ``conversation_schema_version`` marker (an ``INSERT … ON CONFLICT`` upsert)
    so it is safe to re-run on its own output (handler-idempotency contract)."""
    _set_cache_meta(conn, "conversation_schema_version", "1")
    conn.commit()


@conversations_migration("002_codex_thread_source_inference_replay")
def _conv_002_codex_thread_source_inference_replay(
    conn: sqlite3.Connection,
) -> None:
    """Arm the conversations half of the byte-zero Codex replay.

    Spec:
    ``docs/superpowers/specs/2026-07-30-codex-thread-source-inference-design.md``
    §4.3.

    Writes a marker ONLY; it clears no table. ``sync_codex_conversations``
    consumes it, and DEFERS while the cache-side marker is still pending —
    ``_recompute_codex_rollups`` resolves project attribution from the cache-side
    thread row, and a missing one stamps a materialized ``"(unassigned)"`` the
    read path then prefers permanently.

    The key is DISTINCT from ``conversation_rebuild_codex_pending`` on purpose.
    ``_ensure_codex_conversation_contract`` consumes that one by replaying
    normalization over already-retained events — which preserves their NULL
    conversation keys — and then deletes it, so a ``dashboard --no-sync`` or
    qualified CLI read between this migration and the next real sync would
    silently discard the repair.

    Takes the Codex conversations provider flock first, the way cache migration
    ``028_split_conversation_store`` does, and DEFERS on contention. The
    conversations dispatcher runs inside ``_conversations_open_guarded``, which
    holds ``CONVERSATIONS_LOCK_MAINTENANCE_PATH`` only SHARED, while
    ``sync_codex_conversations`` serializes on ``CONVERSATIONS_LOCK_CODEX_PATH``
    — so without this lock the marker can be armed in the middle of a walk that
    already read it as absent, and that walk's finalize would clear a replay it
    never performed. Deferring leaves the migration pending, so it arms cleanly
    at the next open.

    Idempotent: re-running rewrites the same marker. NO self-stamp — the
    dispatcher central-stamps on a clean return (#140).
    """
    import _cctally_cache

    held = _acquire_conversations_db_codex_provider_flock(
        conn, migration="conversations 002 thread_source replay")
    try:
        _set_cache_meta(
            conn, _cctally_cache.CODEX_CONVERSATION_REPLAY_FROM_ZERO_KEY, "1")
        conn.commit()
    finally:
        _release_cache_db_writer_flocks(held)


@conversations_migration("003_background_mcp_result_replay")
def _conv_003_background_mcp_result_replay(conn: sqlite3.Connection) -> None:
    """Arm the byte-zero replay that recovers backgrounded-MCP results.

    Spec:
    ``docs/superpowers/specs/2026-07-31-background-mcp-result-recovery-design.md``
    §4.

    Claude Code moved MCP dispatch to the background after 120s, and the parser
    dropped the resulting attachment record — so every such response is missing
    from already-ingested history. The parser now promotes it, but only for
    bytes read AFTER the fix; this marker makes the next non-targeted
    ``sync_claude_conversations`` re-walk the Claude JSONL corpus from offset
    zero so existing sessions recover too.

    This belongs in conversations.db, NOT cache.db: transcript rows and their
    replay markers live here, and the Claude conversation synchronizer never
    writes cache.db — a cache migration would arm a flag the conversation walker
    never reads.

    Writes a marker ONLY; it clears no table. The key is DISTINCT from every
    existing reingest flag so a partially-completed replay stays recoverable —
    reusing one would conflate two enrichments.

    Takes the Claude provider flock first and DEFERS on contention, the way
    conversations 002 does for Codex. Idempotency comes from physical uniqueness
    on ``(source_path, byte_offset)`` plus the replay's delete-then-reinsert per
    source file; re-running this handler rewrites the same marker. NO self-stamp
    — the dispatcher central-stamps on a clean return (#140).

    A ``--no-sync`` reader stays pre-backfill until the next full conversation
    sync; the cost is one full re-walk of the Claude JSONL corpus.
    """
    import _cctally_cache

    held = _acquire_conversations_db_claude_provider_flock(
        conn, migration="conversations 003 background_mcp replay")
    try:
        _set_cache_meta(
            conn, _cctally_cache.CONVERSATION_BACKGROUND_MCP_REINGEST_KEY, "1")
        conn.commit()
    finally:
        _release_cache_db_writer_flocks(held)


@conversations_migration("004_codex_find_projection")
def _conv_004_codex_find_projection(conn: sqlite3.Connection) -> None:
    """Arm #482's bounded projection backfill for populated Codex stores.

    The projection is fully derivable from retained normalized messages and
    event payloads, so the migration never replays JSONL. The normal Codex
    conversation synchronizer consumes the marker under the same provider
    flock, in bounded batches. Fresh empty stores were certified by the schema
    helper and this handler becomes an idempotent no-op.
    """
    held = _acquire_conversations_db_codex_provider_flock(
        conn, migration="conversations 004 Codex find projection")
    try:
        _apply_codex_find_projection_schema(conn)
        complete = conn.execute(
            "SELECT 1 FROM cache_meta "
            "WHERE key='codex_find_projection_complete_version' AND value=?",
            (str(CODEX_FIND_PROJECTION_VERSION),),
        ).fetchone()
        if complete is None:
            _set_cache_meta(conn, "codex_find_projection_backfill_pending", "1")
            conn.execute(
                "INSERT OR IGNORE INTO cache_meta(key,value) VALUES"
                "('codex_find_projection_backfill_cursor','0')"
            )
            _set_cache_meta(
                conn,
                "codex_find_projection_backfill_version",
                str(CODEX_FIND_PROJECTION_VERSION),
            )
            _set_cache_meta(conn, "codex_find_projection_generation", "0")
        conn.commit()
    finally:
        _release_cache_db_writer_flocks(held)


@conversations_migration("005_conversation_account_dimension")
def _conv_005_conversation_account_dimension(conn: sqlite3.Connection) -> None:
    """Backfill the #347 transcript account dimension.

    Decision R4 from #341 is the compatibility rule: retained Claude history
    belongs to the journaled cutover account, while retained Codex history is
    genuinely unrecoverable and remains NULL/``unattributed``.  The physical
    columns are added by the base-schema helper before dispatch; this handler
    owns only the data-shape transition and is idempotent.
    """
    import _cctally_journal
    import _lib_accounts

    held = _acquire_conversations_db_claude_provider_flock(
        conn, migration="conversations 005 account dimension"
    )
    try:
        held += _acquire_conversations_db_codex_provider_flock(
            conn, migration="conversations 005 account dimension"
        )
        claude_key = _accounts_cutover_value_or_defer(
            "Claude conversation backfill")
        if claude_key is None:
            pending = conn.execute(
                "SELECT 1 FROM conversation_messages "
                "WHERE account_key IS NULL LIMIT 1"
            ).fetchone()
            if pending is not None:
                raise MigrationGateNotMet(
                    "accounts cutover op not yet appended; deferring Claude "
                    "conversation backfill until the epoch transition records it"
                )
            claude_key = _lib_accounts.UNATTRIBUTED
        stored_key = (
            None if claude_key == _lib_accounts.UNATTRIBUTED else claude_key
        )
        conn.execute(
            "UPDATE conversation_messages SET account_key=? "
            "WHERE account_key IS NULL",
            (stored_key,),
        )
        # Explicitly preserve the pre-feature Codex decision.  This UPDATE makes
        # the idempotent intent visible in the migration golden without guessing
        # from whichever auth.json is active during upgrade.
        conn.execute(
            "UPDATE codex_conversation_events SET account_key=NULL "
            "WHERE account_key IS NULL"
        )
        conn.execute(
            "UPDATE codex_conversation_messages SET account_key=NULL "
            "WHERE account_key IS NULL"
        )
        _set_cache_meta(conn, "conversation_account_dimension", "1")
        conn.commit()
    finally:
        _release_cache_db_writer_flocks(held)


@conversations_migration("006_backfill_codex_file_touches")
def _conv_006_backfill_codex_file_touches(conn: sqlite3.Connection) -> None:
    """Repair the file-search projection for retained dict-shaped patches.

    The normalized writer historically recognized only list-shaped ``changes``;
    real Codex patch completions use an object keyed by file path. The physical
    event payloads are retained unbounded, so rebuild the derived touch rows from
    those authoritative bytes and link only events that still have a normalized
    message. ``INSERT OR IGNORE`` preserves valid legacy-list rows and makes a
    markerless retry idempotent.
    """
    import _lib_codex_conversation as conversation

    held = _acquire_conversations_db_codex_provider_flock(
        conn, migration="conversations 006 Codex file touches")
    try:
        pending: list[tuple[int, str, str, str, str]] = []
        for message_id, conversation_key, source_path, payload_json in conn.execute(
            "SELECT m.id,m.conversation_key,m.source_path,e.payload_json "
            "FROM codex_conversation_events e "
            "JOIN codex_conversation_messages m "
            "ON m.source_path=e.source_path AND m.line_offset=e.line_offset "
            "WHERE e.event_type='patch_apply_end'"
        ).fetchall():
            try:
                decoded = json.loads(payload_json or "{}")
            except (json.JSONDecodeError, TypeError):
                continue
            payload = decoded.get("payload") if isinstance(decoded, dict) else None
            for file_path in conversation.codex_patch_file_paths(payload):
                pending.append((
                    message_id, conversation_key, source_path,
                    file_path, "apply_patch",
                ))
        if pending:
            conn.executemany(
                "INSERT OR IGNORE INTO codex_conversation_file_touches "
                "(message_id,conversation_key,source_path,file_path,tool) "
                "VALUES(?,?,?,?,?)",
                pending,
            )
        conn.commit()
    finally:
        _release_cache_db_writer_flocks(held)


@conversations_migration("007_codex_find_projection_v2_meta")
def _conv_007_codex_find_projection_v2_meta(conn: sqlite3.Connection) -> None:
    """Arm a bounded v2 rebuild so retained visible meta bodies become findable.

    The projection is disposable. Preserve a markerless retry's v2 cursor, but
    restart a v1/incompletely-versioned backfill at zero so no conversation
    already passed by that older walk keeps stale rows.
    """
    held = _acquire_conversations_db_codex_provider_flock(
        conn, migration="conversations 007 Codex find projection v2 meta")
    try:
        target = str(CODEX_FIND_PROJECTION_VERSION)
        complete = conn.execute(
            "SELECT 1 FROM cache_meta "
            "WHERE key='codex_find_projection_complete_version' AND value=?",
            (target,),
        ).fetchone()
        if complete is not None:
            return
        pending_version = conn.execute(
            "SELECT value FROM cache_meta "
            "WHERE key='codex_find_projection_backfill_version'"
        ).fetchone()
        _set_cache_meta(conn, "codex_find_projection_backfill_pending", "1")
        if pending_version is None or pending_version[0] != target:
            _set_cache_meta(conn, "codex_find_projection_backfill_cursor", "0")
        _set_cache_meta(conn, "codex_find_projection_backfill_version", target)
        conn.execute(
            "DELETE FROM cache_meta "
            "WHERE key='codex_find_projection_complete_version'"
        )
        conn.commit()
    finally:
        _release_cache_db_writer_flocks(held)


@conversations_migration("008_conversation_render_revision")
def _conv_008_conversation_render_revision(conn: sqlite3.Connection) -> None:
    """Add monotonic assembly-revision columns to existing transcript stores."""
    add_column_if_missing(
        conn, "conversation_sessions", "render_revision",
        "INTEGER NOT NULL DEFAULT 0",
    )
    add_column_if_missing(
        conn, "codex_conversation_rollups", "render_revision",
        "INTEGER NOT NULL DEFAULT 0",
    )
    conn.commit()


#: How many source paths one backfill transaction covers. Small enough that an
#: interrupted migration loses at most this much work, large enough that the
#: per-transaction overhead does not dominate a 12,000-file store.
_STAMP_BACKFILL_PATHS_PER_TXN = 25


def _stamp_backfill_read_records(path_str, offsets, committed_offset):
    """Read one source file's record spans AND the identity a stamp is keyed to.

    Returns ``(spans, cause, identity, offset_causes)`` — a
    ``{offset: raw_bytes}`` map, a classification string when the file could
    not be used at all, the ``(device_id, inode, committed_prefix_sha256)``
    triple for ``conversation_source_files``, and a per-offset cause for each
    offset that produced no span.

    THE IDENTITY IS NOT OPTIONAL, and leaving it out was a real defect this
    function's first version shipped. A stamp is keyed by the incarnation, and
    `_resolve_source_incarnation` only keeps an incarnation when the stored
    inode and committed-prefix digest still match (the device is recorded as
    corroborating evidence but does not decide — #814). A backfill that
    wrote the incarnation but none of those left every one of its stamps
    unreachable: the first rebuild rejected continuity, minted a fresh
    incarnation, missed every stamp and re-attributed the whole store to
    whichever account was active. Measured on a copy-on-write clone of the real
    store: 43,810 of 43,810 sampled messages restamped, with the coverage
    marker reporting complete throughout.

    Opens the file ONCE and slices it, because one open per offset would
    multiply a 334,239-row backfill by 334,239 syscalls. The `fstat` pair
    around the read is the same time-of-check/time-of-use guard the ingest
    boundary uses: a file replaced mid-read yields an identity that describes
    neither version, so the whole path is classified rather than stamped
    against bytes that are already gone.

    An offset past the end of the file, and an offset that does not begin a
    record, are both absent from the map and carry a per-offset cause the
    caller records as a gap. The record-start check is what makes the second of
    those true: without it a mid-record offset yields the tail of a record, and
    a stamp written over that partial span has a digest no record will ever
    reproduce, so it is written and then permanently unreachable. The backfill
    never guesses a digest.
    """
    import hashlib  # noqa: PLC0415 — stdlib, matching the kernel beside it
    try:
        with open(path_str, "rb") as fh:
            before = os.fstat(fh.fileno())
            data = fh.read()
            after = os.fstat(fh.fileno())
    except OSError:
        return {}, "source_unreadable", None, {}
    if (before.st_dev != after.st_dev or before.st_ino != after.st_ino
            or before.st_size != after.st_size
            or before.st_mtime_ns != after.st_mtime_ns):
        return {}, "source_changed_during_backfill", None, {}
    size = len(data)
    if committed_offset > size:
        # The cursor describes bytes the file no longer holds, so no identity
        # this backfill could record would survive the continuity check anyway.
        return {}, "source_shorter_than_cursor", None, {}
    identity = (
        after.st_dev,
        after.st_ino,
        hashlib.sha256(data[:max(0, committed_offset)]).hexdigest(),
    )
    strip = _lib_conversation_kernel().strip_record_terminator
    spans = {}
    offset_causes = {}
    for offset in offsets:
        if offset < 0 or offset >= size:
            offset_causes[offset] = "offset_past_end_of_file"
            continue
        if offset and data[offset - 1:offset] != b"\n":
            # Not a record start. The walker only ever records record-start
            # offsets, so this means the file's records moved without the
            # `fstat` pair or the identity check catching it. Slicing from here
            # would digest a record's tail and write a stamp nothing can find.
            offset_causes[offset] = "offset_not_a_record_start"
            continue
        end = data.find(b"\n", offset)
        # Include the terminator in the slice and let the shared kernel remove
        # it, so the `\r\n` rule lives in exactly one place. A last line with no
        # terminator takes the same path with nothing to strip.
        span = data[offset:] if end < 0 else data[offset:end + 1]
        spans[offset] = strip(span)
    return spans, None, identity, offset_causes


def _lib_conversation_kernel():
    """The pure conversation kernel, imported lazily.

    `_cctally_db` is loaded by every command, and this kernel is reached only
    by the transcript backfill, so a module-level import would add its cost to
    `statusline`.
    """
    import _lib_conversation  # noqa: PLC0415 — lazy sibling, like _lib_pricing
    return _lib_conversation


def backfill_claude_account_stamps(conn: sqlite3.Connection) -> bool:
    """Stamp every retained `conversation_messages` row with the account it was
    ingested under (#777). Resumable, chunked, and idempotent.

    THE ORDERING THIS PROTECTS. A rebuild replays every source file from byte
    zero and must decide, per record, which account it belongs to. The rule
    #777 introduces is that a record below the published high-water mark with
    no stamp is historical-and-unknown and gets NULL, never the currently
    active account. Production holds 334,239 attributed rows and zero NULLs
    against an empty stamps table, so shipping that rule without this backfill
    converts a latent defect into the immediate loss of every historical
    attribution. This runs INSIDE migration 009, before any rebuild can reach
    the new rule.

    RESUMABILITY. Progress is a durable cursor — the last source path whose
    rows are fully stamped — advanced and committed every
    `_STAMP_BACKFILL_PATHS_PER_TXN` paths. A killed migration re-runs the
    handler (the dispatcher stamps its marker in a separate transaction, so a
    crash between the two re-invokes the handler), and it resumes from the
    cursor rather than restarting. Paths are processed in sorted order, which
    is what makes a single scalar cursor sufficient.

    IDEMPOTENCE. Stamps and gaps are written with `INSERT OR IGNORE` against
    their full primary keys, and an incarnation is minted only for a source
    file that does not already carry one. A second run over the same store
    therefore reproduces the same rows, which the per-migration golden pins.

    GAPS ARE CLASSIFIED, NOT DISCARDED. A record whose source file has been
    deleted, or truncated below its offset, has no bytes to digest and cannot
    get a stamp. Its attribution is still real, and it is recorded in
    `claude_conversation_account_stamp_gaps` with the cause. Writing NULL there
    instead would lose exactly the attribution this function exists to keep,
    for the files most likely to be gone: orphans from removed worktrees.

    Returns True when coverage is complete.
    """
    kernel = _lib_conversation_kernel()
    if conn.execute(
        "SELECT 1 FROM cache_meta WHERE key=?",
        (CLAUDE_STAMP_COVERAGE_COMPLETE_KEY,),
    ).fetchone() is not None:
        return True
    row = conn.execute(
        "SELECT value FROM cache_meta WHERE key=?",
        (CLAUDE_STAMP_BACKFILL_CURSOR_KEY,),
    ).fetchone()
    cursor = row[0] if row and row[0] is not None else ""
    cursors = {
        r[0]: (r[1], int(r[2] or 0)) for r in conn.execute(
            "SELECT path,source_incarnation_id,last_byte_offset "
            "FROM conversation_source_files")
    }
    # Driven by the MESSAGE rows, not by `conversation_source_files`: a message
    # whose source-file row was pruned still carries an attribution worth
    # keeping, and the source-file table is the derived half of the pair.
    paths = [
        r[0] for r in conn.execute(
            "SELECT DISTINCT source_path FROM conversation_messages "
            "WHERE source_path IS NOT NULL AND source_path > ? "
            "ORDER BY source_path",
            (cursor,),
        )
    ]
    pending = 0
    for path_str in paths:
        rows = conn.execute(
            "SELECT byte_offset,account_key FROM conversation_messages "
            "WHERE source_path=? ORDER BY byte_offset",
            (path_str,),
        ).fetchall()
        attribution = {int(offset): key for offset, key in rows}
        incarnation, committed = cursors.get(path_str, (None, 0))
        spans, cause, identity, offset_causes = _stamp_backfill_read_records(
            path_str, sorted(attribution), committed)
        if identity is None:
            # Without a trustworthy identity a stamp cannot be found again, so
            # this path takes the classified-gap branch for every offset — its
            # attribution survives, keyed by path and offset alone.
            spans = {}
        elif path_str in cursors:
            # Record the WHOLE identity, not just the incarnation. Continuity
            # is checked on the inode and the committed-prefix digest together
            # — the device is recorded but does not decide (#814) — so writing
            # one of the four leaves the other three NULL and the first rebuild
            # rejects the incarnation it just minted.
            if incarnation is None:
                incarnation = kernel.new_source_incarnation_id()
            conn.execute(
                "UPDATE conversation_source_files "
                "SET source_incarnation_id=?, device_id=?, inode=?, "
                "committed_prefix_sha256=? WHERE path=?",
                (incarnation, identity[0], identity[1], identity[2], path_str),
            )
            cursors[path_str] = (incarnation, committed)
        elif spans:
            # A message whose source-file row was pruned. Its bytes are
            # readable, but no cursor row exists to carry an identity, so a
            # rebuild would have nothing to check continuity against. Keep the
            # attribution as a classified gap rather than as a stamp nothing
            # can reach.
            spans = {}
            cause = cause or "no_source_file_cursor"
        for offset, account_key in attribution.items():
            span = spans.get(offset)
            if span is None or incarnation is None:
                conn.execute(
                    "INSERT OR IGNORE INTO "
                    "claude_conversation_account_stamp_gaps"
                    "(source_path,byte_offset,cause,account_key) "
                    "VALUES(?,?,?,?)",
                    (path_str, offset,
                     cause or offset_causes.get(offset)
                     or "offset_past_end_of_file", account_key),
                )
                continue
            conn.execute(
                "INSERT OR IGNORE INTO claude_conversation_account_stamps"
                "(canonical_source_path,source_incarnation_id,byte_offset,"
                "record_sha256,account_key) VALUES(?,?,?,?,?)",
                (path_str, incarnation, offset,
                 kernel.record_sha256(span), account_key),
            )
        pending += 1
        if pending >= _STAMP_BACKFILL_PATHS_PER_TXN:
            _set_cache_meta(conn, CLAUDE_STAMP_BACKFILL_CURSOR_KEY, path_str)
            conn.commit()
            pending = 0
    _set_cache_meta(conn, CLAUDE_STAMP_COVERAGE_COMPLETE_KEY, "1")
    conn.execute(
        "DELETE FROM cache_meta WHERE key=?",
        (CLAUDE_STAMP_BACKFILL_CURSOR_KEY,),
    )
    conn.commit()
    return True


@conversations_migration("009_conversation_title_staging_and_account_stamps")
def _conv_009_conversation_title_staging_and_account_stamps(
    conn: sqlite3.Connection,
) -> None:
    """Deliver #752's staging tables and #777's durable stamps, then backfill.

    Takes the Claude provider flock and defers cleanly on contention, matching
    conversations migrations 003 and 005: the dispatcher holds only
    maintenance-shared admission, and this handler mutates staging, stamp and
    incarnation state that Claude ingestion writes concurrently.

    The DDL is owned by `_apply_conversation_generation_schema`, the same
    helper the fresh-install schema apply calls, so a fresh store and a
    migrated 008 store converge on one shape and the object's delivery path is
    declared rather than incidental (#580).

    It must not assume `conversation_title_fts` exists. Staging carries no FTS,
    so nothing here touches the index; the `fts5_unavailable` topology and the
    migration-018 pending-backfill window are therefore both no-ops for this
    handler rather than special cases.
    """
    held = _acquire_conversations_db_claude_provider_flock(
        conn, migration="conversations 009 title staging and account stamps"
    )
    try:
        _apply_conversation_generation_schema(conn)
        conn.commit()
        backfill_claude_account_stamps(conn)
    finally:
        _release_cache_db_writer_flocks(held)


@conversations_migration("010_codex_conversation_source_file_identity")
def _conv_010_codex_conversation_source_file_identity(
    conn: sqlite3.Connection,
) -> None:
    """Deliver ``codex_conversation_source_files.device_id``/``.inode``.

    #769 S6, #716 Task A. The conversations twin of cache migration
    ``046_codex_source_file_identity``, and the same three facts apply: the
    schema apply that declares the columns is version-gated, so only a
    registered migration bumps the head and reaches an already-current store;
    the DDL is owned by ``_apply_codex_conversation_source_identity``, the
    helper the fresh-install apply also calls, so both shapes converge; and
    there is deliberately NO backfill, because a stat taken now cannot prove it
    describes the file the last transcript pass read.

    Takes no provider flock. Unlike conversations 009 beside it, this handler
    only adds two columns, and ``ALTER TABLE ADD COLUMN`` with no default is a
    metadata-only change that rewrites no rows, so there is no window in which
    a concurrent Codex transcript writer could observe a partial rewrite.

    Re-running is a no-op. NO self-stamp — the dispatcher central-stamps on a
    clean return (#140).
    """
    if _table_exists(conn, "codex_conversation_source_files"):
        _apply_codex_conversation_source_identity(conn)
    conn.commit()


@conversations_migration("011_conversation_latest_meta_indexes")
def _conv_011_conversation_latest_meta_indexes(
    conn: sqlite3.Connection,
) -> None:
    """Deliver the latest-metadata partial indexes (#901 Q11, 901-PA-001 b).

    ``_session_latest_meta_map`` now resolves each touched session's latest
    ``cwd`` and ``git_branch`` with two index-served ``LIMIT 1`` lookups; the
    indexes and the reasoning live on ``_apply_conversation_latest_meta_indexes``,
    the helper the fresh-install apply also calls. The schema apply that would
    create them is version-gated, so this registration is what reaches an
    already-current store.

    Takes the Claude provider flock and defers cleanly on contention, like 009:
    building the indexes holds SQLite's write lock for a sort of the Claude
    transcript rows (one-time setup work), and a concurrent Claude transcript
    writer then reports contention instead of exhausting its busy timeout.

    Re-running is a no-op (``IF NOT EXISTS``). NO self-stamp — the dispatcher
    central-stamps on a clean return (#140).
    """
    held = _acquire_conversations_db_claude_provider_flock(
        conn, migration="conversations 011 latest metadata indexes")
    try:
        _apply_conversation_latest_meta_indexes(conn)
        conn.commit()
    finally:
        _release_cache_db_writer_flocks(held)


@conversations_migration("012_codex_conversation_containers")
def _conv_012_codex_conversation_containers(conn: sqlite3.Connection) -> None:
    """#968 spec 5.3: the conversations twin of cache migration 049.

    Delivers the transcript cursor's container columns, the conversation-side
    prune debt and the last-good publication records to an already-current
    store. Same version-gate reason and the same no-backfill rule as 049; no
    provider flock for the same reason as 010. Re-running is a no-op. NO
    self-stamp — the dispatcher central-stamps on a clean return (#140).
    """
    _apply_codex_conversation_container_schema(conn)
    conn.commit()


@conversations_migration("013_conversation_sessions_input_fingerprint")
def _conv_013_conversation_sessions_input_fingerprint(
    conn: sqlite3.Connection,
) -> None:
    """#1068 D2: deliver ``input_fingerprint TEXT`` to both rollup tables.

    The opener applies the conversations schema only to a store that is behind,
    and that apply returns early on an existing store's marker, so without this
    migration a current store would never receive the column. Pure column
    additions (``add_column_if_missing``): existing rows read NULL, which is
    "uncertified", and the steady pass's convergence refresh fills them.
    Re-running is a no-op. NO self-stamp (#140).
    """
    if _table_exists(conn, "conversation_sessions"):
        add_column_if_missing(
            conn, "conversation_sessions", "input_fingerprint", "TEXT")
    if _table_exists(conn, "conversation_sessions_staging"):
        add_column_if_missing(
            conn, "conversation_sessions_staging", "input_fingerprint", "TEXT")
    conn.commit()


@conversations_migration("014_discovery_source_evidence")
def _conv_014_discovery_source_evidence(conn: sqlite3.Connection) -> None:
    """#789/#863 Task B: deliver the transcript cursors' incarnation evidence
    (spec 5.6). The conversations schema apply returns early on an existing
    store's marker after running its idempotent helpers, and only a store
    that is behind reaches it, so this migration is how a current store
    receives the columns. Pure column additions; no row is written. Re-running
    is a no-op. NO self-stamp (#140).
    """
    _apply_conversation_source_evidence(conn)
    conn.commit()


# #177 S6: the consolidated multi-column external-content FTS5 table that
# replaces the old conversation_fts(text) + conversation_fts_aux(search_aux)
# pair. The three column names MUST match the conversation_messages columns BY
# NAME (external-content FTS5 resolves columns through the content table by
# name): a mismatch creates fine but breaks 'rebuild' + iterdump
# ("no such column"). Fresh installs create this directly; existing installs
# swap to it under the cache.db.lock flock via _swap_conversation_fts_to_split.
_CONV_FTS_SPLIT_DDL = (
    "CREATE VIRTUAL TABLE IF NOT EXISTS conversation_fts USING fts5("
    "text, search_tool, search_thinking, "
    "content='conversation_messages', content_rowid='id')"
)


def _conversation_fts_is_split(conn: sqlite3.Connection) -> bool:
    """True if conversation_fts is the #177 S6 multi-column shape (carries the
    ``search_tool`` column), False for the legacy single-column ``text`` shape or
    an absent table."""
    cols = [r[1] for r in conn.execute("PRAGMA table_info(conversation_fts)")]
    return "search_tool" in cols


def _create_conversation_fts_aux_table(conn: sqlite3.Connection) -> None:
    """Create the #177 aux external-content FTS5 index over the ``search_aux``
    blob. TEST/FIXTURE STANDUP ONLY — production code (``_apply_cache_schema``)
    builds the post-#177-S6 SPLIT index directly; this legacy single-aux-column
    shape is referenced solely by the migration-fixture builder + the swap tests
    (the migration's by-name DROP list still legitimately uses the trigger-name
    tuples, but never calls this helper). A standalone module-level seam (NOT
    inlined in ``_apply_cache_schema``)
    so the all-or-nothing regression test can monkeypatch it to raise
    ``OperationalError`` AFTER the prose ``conversation_fts`` create succeeded —
    proving the shared try-envelope drops BOTH indexes + BOTH trigger sets and a
    later ``conversation_messages`` INSERT still commits (the cost write txn is
    not rolled back). Must run inside that envelope; idempotent
    (``IF NOT EXISTS``)."""
    # The FTS column name MUST match the content table column (``search_aux``),
    # exactly as the prose ``conversation_fts`` uses ``text``. An external-content
    # FTS5 table resolves its columns through the content table by NAME, so a
    # mismatched column (e.g. ``aux`` against a ``search_aux`` content column)
    # leaves the index functional for MATCH but breaks any content-backed read of
    # the column — notably ``sqlite3.Connection.iterdump`` (the dump emits
    # ``SELECT quote(aux) FROM conversation_fts_aux`` → "no such column"). Aligning
    # the names keeps the index dumpable and is the documented FTS5 posture.
    #
    # #217 S1 / U7a: the live ``_apply_cache_schema`` no longer emits
    # ``search_aux`` (migration 016 drops it once the search split is consumed),
    # so this LEGACY standup adds the column LOCALLY here — it stands up the
    # pre-S6 aux shape and needs the content-table column to exist by NAME.
    # Idempotent (duplicate-column tolerated) so a DB that still carries the
    # column (pre-016 existing install) is a no-op.
    try:
        conn.execute(
            "ALTER TABLE conversation_messages "
            "ADD COLUMN search_aux TEXT NOT NULL DEFAULT ''")
    except sqlite3.OperationalError:
        pass  # column already present (pre-016 existing install)
    conn.execute(
        "CREATE VIRTUAL TABLE IF NOT EXISTS conversation_fts_aux "
        "USING fts5(search_aux, content='conversation_messages', content_rowid='id')")


# Conversation FTS sync triggers (external-content FTS5). Defined ONCE here so
# the initial create in _apply_cache_schema and the #138 storm-free full-clear
# in clear_conversation_messages (which drops + recreates them) can never drift.
# conv_fts_ad / conv_fts_au use the external-content `'delete'` idiom.
# #177 S6: three-column trigger set for the consolidated conversation_fts. Same
# trigger names (conv_fts_ai/ad/au) as the legacy single-column set so the swap
# reuses them; the AU trigger now fires AFTER UPDATE OF text, search_tool,
# search_thinking (the backfill UPDATEs search_tool/search_thinking, which the
# OLD text-only AU did NOT fire — that invisibility is load-bearing, see
# _consume_search_split, but it applies only while the legacy triggers are still
# installed; once swapped, these fire on all three columns).
_CONV_FTS_TRIGGER_DDL = (
    "CREATE TRIGGER IF NOT EXISTS conv_fts_ai AFTER INSERT ON conversation_messages "
    "BEGIN INSERT INTO conversation_fts(rowid, text, search_tool, search_thinking) "
    "VALUES (new.id, new.text, new.search_tool, new.search_thinking); END",
    "CREATE TRIGGER IF NOT EXISTS conv_fts_ad AFTER DELETE ON conversation_messages "
    "BEGIN INSERT INTO conversation_fts(conversation_fts, rowid, text, search_tool, search_thinking) "
    "VALUES('delete', old.id, old.text, old.search_tool, old.search_thinking); END",
    "CREATE TRIGGER IF NOT EXISTS conv_fts_au "
    "AFTER UPDATE OF text, search_tool, search_thinking ON conversation_messages "
    "BEGIN INSERT INTO conversation_fts(conversation_fts, rowid, text, search_tool, search_thinking) "
    "VALUES('delete', old.id, old.text, old.search_tool, old.search_thinking); "
    "INSERT INTO conversation_fts(rowid, text, search_tool, search_thinking) "
    "VALUES (new.id, new.text, new.search_tool, new.search_thinking); END",
)
# Drop by name (the body is irrelevant to DROP TRIGGER); reverse order is
# cosmetic — order doesn't matter for independent triggers.
_CONV_FTS_TRIGGER_NAMES = ("conv_fts_au", "conv_fts_ad", "conv_fts_ai")

# #177: the parallel aux index (conversation_fts_aux) over the search_aux blob.
# All-or-nothing with the prose FTS under the single fts5_unavailable flag — its
# DDL lives beside the prose set and the SAME create/drop chokepoints handle
# both, so the two trigger sets can never drift. The AU trigger is keyed on
# ``AFTER UPDATE OF search_aux`` (a text-only update doesn't fire it, and the
# prose AU's ``AFTER UPDATE OF text`` doesn't fire this one).
_CONV_FTS_AUX_TRIGGER_DDL = (
    "CREATE TRIGGER IF NOT EXISTS conv_fts_aux_ai AFTER INSERT ON conversation_messages "
    "BEGIN INSERT INTO conversation_fts_aux(rowid, search_aux) VALUES (new.id, new.search_aux); END",
    "CREATE TRIGGER IF NOT EXISTS conv_fts_aux_ad AFTER DELETE ON conversation_messages "
    "BEGIN INSERT INTO conversation_fts_aux(conversation_fts_aux, rowid, search_aux) "
    "VALUES('delete', old.id, old.search_aux); END",
    "CREATE TRIGGER IF NOT EXISTS conv_fts_aux_au AFTER UPDATE OF search_aux ON conversation_messages "
    "BEGIN INSERT INTO conversation_fts_aux(conversation_fts_aux, rowid, search_aux) "
    "VALUES('delete', old.id, old.search_aux); "
    "INSERT INTO conversation_fts_aux(rowid, search_aux) VALUES (new.id, new.search_aux); END",
)
_CONV_FTS_AUX_TRIGGER_NAMES = ("conv_fts_aux_au", "conv_fts_aux_ad", "conv_fts_aux_ai")

# #177 S6: the LEGACY single-column prose trigger set, retained ONLY so a
# pre-swap install (and the legacy-shape test fixture) can stand up the old
# conversation_fts(text) shape. Fresh installs + the post-swap shape use the
# three-column _CONV_FTS_TRIGGER_DDL above. Same trigger names, so the swap's
# DROP-by-name (_CONV_FTS_TRIGGER_NAMES) covers either generation.
_CONV_FTS_LEGACY_TRIGGER_DDL = (
    "CREATE TRIGGER IF NOT EXISTS conv_fts_ai AFTER INSERT ON conversation_messages "
    "BEGIN INSERT INTO conversation_fts(rowid, text) VALUES (new.id, new.text); END",
    "CREATE TRIGGER IF NOT EXISTS conv_fts_ad AFTER DELETE ON conversation_messages "
    "BEGIN INSERT INTO conversation_fts(conversation_fts, rowid, text) "
    "VALUES('delete', old.id, old.text); END",
    "CREATE TRIGGER IF NOT EXISTS conv_fts_au AFTER UPDATE OF text ON conversation_messages "
    "BEGIN INSERT INTO conversation_fts(conversation_fts, rowid, text) "
    "VALUES('delete', old.id, old.text); "
    "INSERT INTO conversation_fts(rowid, text) VALUES (new.id, new.text); END",
)


def _create_conversation_fts_triggers(conn: sqlite3.Connection) -> None:
    """Create the #177 S6 split conversation_fts(text, search_tool,
    search_thinking) sync trigger set — idempotent (each is ``IF NOT EXISTS``).
    Single source of truth for the trigger DDL, shared by ``_apply_cache_schema``
    and ``clear_conversation_messages`` (#138). The caller must have already
    created ``conversation_fts`` in the split shape (the consolidated table
    replaced the old prose+aux pair, so there is no separate aux trigger set to
    create). #1094: reinstalls this connection's TEMP write guard, which the
    matching drop helper removed for the truncate fast path."""
    for stmt in _CONV_FTS_TRIGGER_DDL:
        conn.execute(stmt)
    _fts_integrity.install_conversation_fts_guard(conn)


def _create_conversation_fts_legacy_triggers(conn: sqlite3.Connection) -> None:
    """Create the LEGACY single-column prose + aux trigger sets over the
    pre-#177-S6 conversation_fts(text) + conversation_fts_aux(search_aux) pair.
    TEST/FIXTURE STANDUP ONLY — referenced solely by the migration-fixture
    builder + the swap tests to materialize the legacy shape the migration then
    upgrades. Production never calls this (the swap drops these trigger sets BY
    NAME via the ``_CONV_FTS_*_TRIGGER_NAMES`` tuples and recreates the split
    set). The caller must have created both legacy tables."""
    for stmt in _CONV_FTS_LEGACY_TRIGGER_DDL:
        conn.execute(stmt)
    for stmt in _CONV_FTS_AUX_TRIGGER_DDL:
        conn.execute(stmt)


def _drop_conversation_fts_triggers(conn: sqlite3.Connection) -> None:
    """Drop BOTH FTS5 sync trigger sets — prose + aux (#177) — idempotent
    (``IF EXISTS``). Swallows ``OperationalError`` per statement so a
    partial/absent trigger set (e.g. an FTS-unavailable build) is tolerated. One
    call site drops both sets so a failed aux create can't strand a live aux
    trigger over a missing conversation_fts_aux.

    #1094: also drops this connection's TEMP write guard on
    conversation_messages (a TEMP trigger would defeat the truncate fast path
    the callers drop the triggers for), after running the guard's retraction
    in the caller's transaction, since writes while it is gone are unguarded.
    ``_create_conversation_fts_triggers`` reinstalls it."""
    _fts_integrity.retract_unless_listed(conn)
    _fts_integrity.drop_conversation_fts_guard(conn, "conversation_messages")
    for name in _CONV_FTS_TRIGGER_NAMES + _CONV_FTS_AUX_TRIGGER_NAMES:
        try:
            conn.execute(f"DROP TRIGGER IF EXISTS {name}")
        except sqlite3.OperationalError:
            pass


# #217 S2 / E7: external-content FTS5 over the per-session AI title
# (conversation_ai_titles). The single column name MUST match the content table
# column (``ai_title``) BY NAME (external-content FTS5 resolves columns through
# the content table by name — same rule the message FTS follows). Fresh installs
# create this directly inside ``_apply_cache_schema``'s FTS5-available branch;
# migration 018 creates it for existing installs. The content-table ``rowid`` is
# STABLE across title updates (``_AI_TITLE_UPSERT_SQL`` is ``ON CONFLICT(session_id)
# DO UPDATE``, not delete+reinsert), so the AU trigger covers the update path and
# the external-content choice is sound.
_CONV_TITLE_FTS_DDL = (
    "CREATE VIRTUAL TABLE IF NOT EXISTS conversation_title_fts USING fts5("
    "ai_title, content='conversation_ai_titles', content_rowid='rowid')"
)

# Title-FTS sync triggers (external-content FTS5). Mirror the message-FTS
# conv_fts_ai/ad/au idiom: AD/AU carry the OLD rowid via the ``'delete'``
# command. Defined ONCE here so every create/drop site stays in lockstep.
_CONV_TITLE_FTS_TRIGGER_DDL = (
    "CREATE TRIGGER IF NOT EXISTS conv_title_fts_ai "
    "AFTER INSERT ON conversation_ai_titles "
    "BEGIN INSERT INTO conversation_title_fts(rowid, ai_title) "
    "VALUES (new.rowid, new.ai_title); END",
    "CREATE TRIGGER IF NOT EXISTS conv_title_fts_ad "
    "AFTER DELETE ON conversation_ai_titles "
    "BEGIN INSERT INTO conversation_title_fts(conversation_title_fts, rowid, ai_title) "
    "VALUES('delete', old.rowid, old.ai_title); END",
    "CREATE TRIGGER IF NOT EXISTS conv_title_fts_au "
    "AFTER UPDATE OF ai_title ON conversation_ai_titles "
    "BEGIN INSERT INTO conversation_title_fts(conversation_title_fts, rowid, ai_title) "
    "VALUES('delete', old.rowid, old.ai_title); "
    "INSERT INTO conversation_title_fts(rowid, ai_title) "
    "VALUES (new.rowid, new.ai_title); END",
)
_CONV_TITLE_FTS_TRIGGER_NAMES = (
    "conv_title_fts_au", "conv_title_fts_ad", "conv_title_fts_ai")


def _create_conversation_title_fts_triggers(conn: sqlite3.Connection) -> None:
    """Create the #217 S2 title-FTS sync trigger set — idempotent (each is
    ``IF NOT EXISTS``). The caller must have already created
    ``conversation_title_fts`` (the triggers reference it). #1094: reinstalls
    this connection's TEMP write guard."""
    for stmt in _CONV_TITLE_FTS_TRIGGER_DDL:
        conn.execute(stmt)
    _fts_integrity.install_conversation_fts_guard(conn)


def _drop_conversation_title_fts_triggers(conn: sqlite3.Connection) -> None:
    """Drop the title-FTS sync trigger set — idempotent (``IF EXISTS``). Swallows
    ``OperationalError`` per statement so an absent set (FTS5-unavailable build)
    is tolerated. P1-6: dropping these on a no-FTS5 build is what keeps a
    ``conversation_ai_titles`` upsert from firing a trigger against the missing
    vtable and rolling back the shared per-file ingest transaction.

    #1094: retracts for an unlisted build first, then drops this connection's
    TEMP write guard on conversation_ai_titles (see
    ``_drop_conversation_fts_triggers``)."""
    _fts_integrity.retract_unless_listed(conn)
    _fts_integrity.drop_conversation_fts_guard(conn, "conversation_ai_titles")
    for name in _CONV_TITLE_FTS_TRIGGER_NAMES:
        try:
            conn.execute(f"DROP TRIGGER IF EXISTS {name}")
        except sqlite3.OperationalError:
            pass


def _clear_conversation_file_touches(conn: sqlite3.Connection) -> None:
    """#217 S2 / I-3 (P1-4): drop ALL file-touch rows on a full
    clear/rebuild/truncation. ``conversation_file_touches`` is derived state keyed
    by ``conversation_messages.id``, and a full clear recycles those rowids — so a
    surviving touch row would point at a future, unrelated message. Tolerates a
    missing table defensively (belt-and-suspenders; ``_apply_cache_schema`` always
    creates it before the FTS branch, so it should exist on any schema'd conn)."""
    try:
        conn.execute("DELETE FROM conversation_file_touches")
    except sqlite3.OperationalError:
        pass   # table not yet created (pre-schema conn); nothing to clear


def rotate_population(conn: sqlite3.Connection, provider: str) -> str:
    """#789/#863 spec 5.5: rotate ``discovery_population_<provider>`` inside
    the caller's reset transaction (`_lib_ingest_frontier.rotate_population`;
    a store that never registered a population is left untouched)."""
    import _lib_ingest_frontier
    return _lib_ingest_frontier.rotate_population(conn, provider)


def clear_conversation_messages(conn: sqlite3.Connection) -> None:
    """Full-clear ``conversation_messages`` + its FTS index WITHOUT firing the
    per-row delete trigger O(rows) (#138).

    A bulk ``DELETE FROM conversation_messages`` fires ``conv_fts_ad`` once per
    row — each an FTS5 ``'delete'`` shadow-write — AND forfeits SQLite's
    no-trigger truncate fast-path, stalling the held ``cache.db.lock`` far
    longer than the ``session_entries`` clear alone. We suppress the triggers:

        drop all 3 conv_fts triggers
          → DELETE FROM conversation_messages   (true truncate fast-path now)
          → INSERT INTO conversation_fts(conversation_fts) VALUES('delete-all')
                                                (resets the external-content index)
          → recreate all 3 triggers

    Ordering is load-bearing: clearing the FTS index while the per-row delete
    trigger is still live makes the base ``DELETE`` write ``'delete'`` postings
    against already-gone rows and CORRUPTS the index (``database disk image is
    malformed``; verified on SQLite 3.53.1). Dropping the triggers first makes
    the base ``DELETE`` not touch the index at all; the explicit ``'delete-all'``
    then resets it cleanly and ``integrity-check`` still passes.

    Runs inside the caller's open transaction (the held ``cache.db.lock``); the
    caller owns the commit. When FTS5 is unavailable
    (``cache_meta.fts5_unavailable`` set → no triggers, no usable vtable),
    falls back to a plain base ``DELETE`` — there are no triggers to storm and a
    ``'delete-all'`` would error on the absent vtable.

    #1094 (review F4, F8): the whole clear runs under the write lock taken
    before the guard's retraction check (``write_locked``: a no-op inside the
    caller's transaction), and both branches drop this connection's TEMP
    guard on ``conversation_messages`` around the ``DELETE`` (a TEMP trigger
    forfeits the truncate fast path too), then reinstall it."""
    with _fts_integrity.write_locked(conn):
        _clear_conversation_messages_locked(conn)


def _clear_conversation_messages_locked(conn: sqlite3.Connection) -> None:
    try:
        fts_unavailable = conn.execute(
            "SELECT 1 FROM cache_meta WHERE key='fts5_unavailable'"
        ).fetchone() is not None
    except sqlite3.OperationalError:
        # No cache_meta yet — only possible before the schema is applied, in
        # which case there is no FTS vtable/triggers either. Bias to the plain
        # DELETE: it can't storm what doesn't exist and won't touch a vtable.
        fts_unavailable = True

    if fts_unavailable:
        _fts_integrity.retract_unless_listed(conn)
        _fts_integrity.drop_conversation_fts_guard(
            conn, "conversation_messages")
        conn.execute("DELETE FROM conversation_messages")
        _clear_conversation_file_touches(conn)
        _fts_integrity.install_conversation_fts_guard(conn)
        return

    _drop_conversation_fts_triggers(conn)
    conn.execute("DELETE FROM conversation_messages")
    _clear_conversation_file_touches(conn)
    _fts_integrity.conversation_fts_command(conn, "conversation_fts", "delete-all")
    # #177 S6: the consolidated split table is the only FTS vtable on a swapped /
    # fresh DB. A pre-swap legacy install still carries conversation_fts_aux, so
    # reset it the same storm-free way ONLY when it physically exists (the swap
    # drops it; a fresh/split DB never had it). Triggers were dropped above, so
    # the base DELETE touched neither index.
    if conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='conversation_fts_aux'"
    ).fetchone() is not None:
        _fts_integrity.conversation_fts_command(
            conn, "conversation_fts_aux", "delete-all")
    _create_conversation_fts_triggers(conn)


# ── #294 S6: independent Codex conversation FTS lifecycle (§3.4) ──────────────
# The Codex normalized search index owns its OWN external-content FTS5 table +
# AI/AD/AU trigger trio, entirely separate from the Claude conversation_fts /
# conversation_title_fts objects. _apply_codex_conversation_fts runs from
# _apply_cache_schema BEFORE the Claude legacy-FTS early-return, so a legacy-shape
# Claude cache still gains it. The Codex-scoped `codex_fts_unavailable` cache_meta
# marker is INDEPENDENT of the Claude `fts5_unavailable` marker. Column names
# match codex_conversation_messages BY NAME (external-content FTS5 rule).
_CODEX_CONV_FTS_DDL = (
    "CREATE VIRTUAL TABLE IF NOT EXISTS codex_conversation_fts USING fts5("
    "text, search_tool, search_thinking, "
    "content='codex_conversation_messages', content_rowid='id')"
)
# Trigger DDL lives in ONE place so the initial create and the storm-free
# full-clear (which drops + recreates the trigger set) can never drift. AD/AU use
# the external-content `'delete'` idiom; AU fires AFTER UPDATE OF the three
# indexed columns.
_CODEX_CONV_FTS_TRIGGER_DDL = (
    "CREATE TRIGGER IF NOT EXISTS codex_conv_fts_ai AFTER INSERT ON codex_conversation_messages "
    "BEGIN INSERT INTO codex_conversation_fts(rowid, text, search_tool, search_thinking) "
    "VALUES (new.id, new.text, new.search_tool, new.search_thinking); END",
    "CREATE TRIGGER IF NOT EXISTS codex_conv_fts_ad AFTER DELETE ON codex_conversation_messages "
    "BEGIN INSERT INTO codex_conversation_fts(codex_conversation_fts, rowid, text, search_tool, search_thinking) "
    "VALUES('delete', old.id, old.text, old.search_tool, old.search_thinking); END",
    "CREATE TRIGGER IF NOT EXISTS codex_conv_fts_au "
    "AFTER UPDATE OF text, search_tool, search_thinking ON codex_conversation_messages "
    "BEGIN INSERT INTO codex_conversation_fts(codex_conversation_fts, rowid, text, search_tool, search_thinking) "
    "VALUES('delete', old.id, old.text, old.search_tool, old.search_thinking); "
    "INSERT INTO codex_conversation_fts(rowid, text, search_tool, search_thinking) "
    "VALUES (new.id, new.text, new.search_tool, new.search_thinking); END",
)
_CODEX_CONV_FTS_TRIGGER_NAMES = ("codex_conv_fts_au", "codex_conv_fts_ad", "codex_conv_fts_ai")


def _create_codex_conversation_fts_triggers(conn: sqlite3.Connection) -> None:
    """Create the Codex FTS sync trigger set — idempotent (each ``IF NOT EXISTS``).
    Single source of truth, shared by ``_apply_codex_conversation_fts`` and the
    storm-free full-clear. The caller must have already created the vtable.
    #1094: reinstalls this connection's TEMP write guard."""
    for stmt in _CODEX_CONV_FTS_TRIGGER_DDL:
        conn.execute(stmt)
    _fts_integrity.install_conversation_fts_guard(conn)


def _drop_codex_conversation_fts_triggers(conn: sqlite3.Connection) -> None:
    """Drop the Codex FTS sync trigger set — idempotent (``IF EXISTS``). Swallows
    ``OperationalError`` per statement so an absent set (FTS5-unavailable build) is
    tolerated. Dropping these on a no-FTS5 build is what keeps a normalized INSERT
    from firing a trigger against the missing vtable and rolling back the shared
    per-file ingest transaction. NEVER touches any Claude FTS trigger.

    #1094: retracts for an unlisted build first, then drops this connection's
    TEMP write guard on codex_conversation_messages (see
    ``_drop_conversation_fts_triggers``)."""
    _fts_integrity.retract_unless_listed(conn)
    _fts_integrity.drop_conversation_fts_guard(
        conn, "codex_conversation_messages")
    for name in _CODEX_CONV_FTS_TRIGGER_NAMES:
        try:
            conn.execute(f"DROP TRIGGER IF EXISTS {name}")
        except sqlite3.OperationalError:
            pass


def _apply_codex_conversation_fts(conn: sqlite3.Connection) -> None:
    """Stand up / recover / degrade the independent Codex conversation FTS (§3.4).

    Four states: create (FTS5 available, no marker) → codex_conversation_fts +
    triggers; unavailable-at-creation → set ``codex_fts_unavailable`` + skip DDL;
    capable→unavailable reopen → drop ONLY the Codex triggers + set the marker;
    recovery (FTS5 available again, marker set) → drop/recreate the vtable + its
    triggers, ``rebuild`` from the base rows, clear the marker. Never touches any
    Claude FTS object."""
    if _fts5_available(conn):
        recovering = conn.execute(
            "SELECT 1 FROM cache_meta WHERE key='codex_fts_unavailable'"
        ).fetchone() is not None
        try:
            if recovering:
                # A prior FTS5-unavailable run ingested normalized rows without a
                # live trigger (or a capable→unavailable→capable cycle left a stale
                # vtable). Drop + recreate the index and its triggers, then rebuild
                # from the base rows.
                _drop_codex_conversation_fts_triggers(conn)
                conn.execute("DROP TABLE IF EXISTS codex_conversation_fts")
            conn.execute(_CODEX_CONV_FTS_DDL)
            _create_codex_conversation_fts_triggers(conn)
            if recovering:
                _fts_integrity.conversation_fts_command(
                    conn, "codex_conversation_fts", "rebuild")
            conn.execute("DELETE FROM cache_meta WHERE key='codex_fts_unavailable'")
        except sqlite3.OperationalError:
            # Partial create cleanup, then mark unavailable so search uses LIKE.
            _drop_codex_conversation_fts_triggers(conn)
            try:
                conn.execute("DROP TABLE IF EXISTS codex_conversation_fts")
            except sqlite3.OperationalError:
                pass
            _set_cache_meta(conn, "codex_fts_unavailable", "1")
    else:
        # FTS5 unavailable on THIS build. If a prior capable run left the Codex
        # triggers, they now reference an unusable vtable and every normalized
        # INSERT would fail and roll back the shared per-file transaction — so
        # drop ONLY the Codex triggers (the vtable can't be dropped without fts5,
        # but with no triggers nothing writes to it) and mark unavailable.
        _drop_codex_conversation_fts_triggers(conn)
        _set_cache_meta(conn, "codex_fts_unavailable", "1")


def _codex_conversation_fts_full_clear(conn: sqlite3.Connection) -> None:
    """Storm-free FULL clear of every Codex normalized derived table (§3.4).

    Drops the Codex FTS triggers, truncates codex_conversation_messages (the
    no-trigger fast path), resets the external-content index via ``'delete-all'``,
    recreates the triggers, then clears file-touches + rollups. ``'delete-all'`` is
    valid here precisely because the WHOLE normalized corpus empties; the sequence
    makes repeated runs byte-idempotent at the FTS shadow-table level (migration
    025 re-run, cache-rebuild). Partial deletes (per-file truncation, root-set
    orphan prune) MUST NOT use this — they ride the per-row delete triggers so
    surviving conversations keep their postings. Falls back to a plain base DELETE
    when FTS5 is unavailable (no triggers, no usable vtable)."""
    try:
        fts_unavailable = conn.execute(
            "SELECT 1 FROM cache_meta WHERE key='codex_fts_unavailable'"
        ).fetchone() is not None
    except sqlite3.OperationalError:
        fts_unavailable = True
    # #1094 (review F4, F8): the write lock before the guard's retraction
    # check, and no TEMP guard trigger on the table during the DELETE.
    with _fts_integrity.write_locked(conn):
        if fts_unavailable:
            _fts_integrity.retract_unless_listed(conn)
            _fts_integrity.drop_conversation_fts_guard(
                conn, "codex_conversation_messages")
            conn.execute("DELETE FROM codex_conversation_messages")
            _fts_integrity.install_conversation_fts_guard(conn)
        else:
            _drop_codex_conversation_fts_triggers(conn)
            conn.execute("DELETE FROM codex_conversation_messages")
            _fts_integrity.conversation_fts_command(
                conn, "codex_conversation_fts", "delete-all")
            _create_codex_conversation_fts_triggers(conn)
    for stmt in (
        "DELETE FROM codex_find_projection",
        "DELETE FROM codex_conversation_file_touches",
        "DELETE FROM codex_conversation_rollups",
    ):
        try:
            conn.execute(stmt)
        except sqlite3.OperationalError:
            pass  # table not yet created (pre-schema conn); nothing to clear


def _invalidate_stale_codex_tier_stamp(conn: sqlite3.Connection) -> bool:
    """#1215: retry 060 through the dispatcher before resuming a stale cursor.

    Both cache owners hold maintenance and writer exclusion here. Inspect
    BEFORE additive DDL can mask a missing tier column. Versions 050–059
    cannot be a deferred 050 upgrade, and an older writer may have advanced
    a previously certified cursor. A normal 050 continuation and the zero
    version from db unskip keep their intact tier state.
    """
    name = "060_codex_service_tier"
    if (not _table_exists(conn, "schema_migrations") or conn.execute(
            "SELECT 1 FROM schema_migrations WHERE name=?", (name,)).fetchone() is None):
        return False
    if _table_exists(conn, "schema_migrations_skipped") and conn.execute(
            "SELECT 1 FROM schema_migrations_skipped WHERE name=?", (name,)).fetchone():
        return False
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if not 50 <= version < 60:
        try:
            conn.execute(
                "SELECT f.last_service_tier, f.service_tier_state, e.service_tier "
                "FROM codex_session_files f CROSS JOIN codex_session_entries e LIMIT 0")
            return False
        except sqlite3.OperationalError as exc:
            if not str(exc).startswith(("no such column:", "no such table:")):
                raise
    if _would_block_prod_migration(conn):
        raise ProdMigrationRefused("cache.db", name)
    # Commit the withdrawal before any repair. Even an interrupted open
    # must see 060 pending. As with unskip, rotate in the same transaction.
    with conn:
        conn.execute("DELETE FROM schema_migrations WHERE name=?", (name,))
        if version == len(_CACHE_MIGRATIONS):
            conn.execute("PRAGMA user_version = 0")
        _rotate_store_incarnation_id(conn, "cache.db")
    return True


def _run_pending_cache_migrations_under_writer_lock(
    conn: sqlite3.Connection,
) -> None:
    """Run the cache dispatcher while marking its global flock as owned."""
    # #787 spec 5.1: owner entry, guarded in its own frame.
    _cctally_core.require_capability("STARTUP", entry="_run_pending_cache_migrations_under_writer_lock")
    token = _CACHE_DISPATCH_WRITER_LOCK_HELD.set(True)
    try:
        _run_pending_migrations(
            conn,
            registry=_CACHE_MIGRATIONS,
            db_label="cache.db",
            recover_version_ahead=True,
        )
        # #862 §5.1: a fresh install is stamped without running 054 and its
        # schema apply ran before ``schema_migrations`` existed, so the 054
        # triggers are installed here, once the dispatcher has created it.
        # Idempotent for every other store (DROP + CREATE of the triggers).
        # #1144 S1 §6.6.2: delivered with the shape the dispatch reached; a
        # store whose recorded shape differs is reset to it atomically.
        deliver_accounting_shape(conn)
    finally:
        _CACHE_DISPATCH_WRITER_LOCK_HELD.reset(token)


def _eagerly_apply_cache_migrations() -> None:
    """Serialize the eager cache schema/migration path against all writers."""
    from _lib_cache_writer_lock import (
        acquire_ordered_flocks,
        release_cache_writer_flocks,
    )

    _cctally_core.APP_DIR.mkdir(parents=True, exist_ok=True)
    held = acquire_ordered_flocks(
        [
            (_cctally_core.CACHE_LOCK_MAINTENANCE_PATH, fcntl.LOCK_EX),
            (_cctally_core.CACHE_LOCK_PATH, fcntl.LOCK_EX),
        ]
    )
    if held is None:
        raise MigrationGateNotMet(
            "cache.db writer busy; deferring eager cache migrations"
        )
    try:
        _eagerly_apply_cache_migrations_under_writer_lock()
    finally:
        release_cache_writer_flocks(held)


def _eagerly_apply_cache_migrations_under_writer_lock() -> None:
    """Open cache.db so its pending migrations (notably
    ``001_dedup_highest_wins``) apply BEFORE stats migration 008's gate
    check.

    Why
    ---
    On the very first ``cctally`` invocation post-upgrade against a
    populated stats.db, the natural call order is:

      1. ``cmd_<reporting>`` opens stats.db via ``open_db()`` (runs the
         stats dispatcher → stats 008 fires).
      2. (Maybe) ``cmd_<jsonl-reader>`` opens cache.db via
         ``open_cache_db()`` (runs the cache dispatcher → cache 001
         fires).

    Step 1 happens BEFORE step 2 — and for commands that read stats.db
    only (e.g. ``cctally report`` without ``--sync-current``), step 2
    NEVER happens. So stats 008's gate finds no 001 marker in
    cache.db, raises ``MigrationGateNotMet``, the dispatcher defers,
    and ``report`` proceeds with stale ``weekly_cost_snapshots``
    forever (until the user happens to run a JSONL-reading command).

    This helper inverts the dependency: stats 008 itself triggers
    cache.db's dispatcher BEFORE checking the gate. After this returns,
    cache 001's marker is present (``cache_001_state="applied"``). But
    an eager-applied 001 WIPES the cache and clears the ``cache_meta``
    ``claude_ingest_walk_complete`` marker (spec D5) — and the gate
    (``_gate_001_post_ingest_completed`` → ``resolve_upgrade_gate``) now
    keys ingest-completeness on that walk-complete marker, not on a
    post-001 ``session_files`` row. So the gate DEFERs on this first
    invocation until a subsequent clean ``sync_cache`` re-walks the
    on-disk JSONL and re-establishes the marker. For users with no
    JSONL on disk (or no projects/ dir at all), ``disk_state="absent"``
    lets the resolver PROCEED (no data to lose) — 008 completes in the
    SAME invocation. For users with JSONL, the operator's next
    JSONL-reading command runs ``sync_cache``, which sets the
    walk-complete marker → the invocation after that runs 008
    successfully. That's worst-case one extra invocation instead of
    unbounded deferral.

    Lock ordering
    -------------
    Stats and cache are SEPARATE SQLite files with SEPARATE WAL locks.
    ``open_cache_db()`` does not touch stats.db. Stats.db is currently
    inside the migration dispatcher (the 008 handler hasn't started a
    ``BEGIN`` on the stats connection yet — that happens later in the
    body, AFTER this helper returns). No deadlock potential.

    Failure modes
    -------------
    If cache.db can't be opened (rare — disk full, permission denied,
    truly missing parent dir), let the exception propagate to the
    stats 008 body's ``try``, where the existing
    ``_is_transient_sqlite_error`` predicate translates it to
    ``MigrationGateNotMet``. The dispatcher then defers — symmetric
    with G4/G5 behavior on the read-only gate connection.

    Implementation note
    -------------------
    We open cache.db here directly (corruption-recovery connect + PRAGMAs +
    schema + dispatcher) rather than delegate to
    ``_cctally_cache.open_cache_db`` because the latter calls ``_cctally()``
    (a back-reference into ``sys.modules['cctally']``) which is set up by the
    bin/cctally entrypoint but absent in test harnesses that exercise the
    stats handler directly. The schema is applied via the shared
    ``_apply_cache_schema`` helper (cctally-dev#93, D4) — the SAME source
    ``open_cache_db`` uses — so the two paths can no longer drift (the prior
    hand-curated inline subset was the origin of the ``no such column:
    sf.project_path`` landmine). The only divergence from ``open_cache_db``
    is the Codex ``last_total_tokens`` ALTER + purge, which is deliberately
    Claude-irrelevant and provably never reached by this path (see
    ``_apply_cache_schema``'s docstring + spec D4/P1#3).
    """
    cache_db_path = _cctally_core.CACHE_DB_PATH
    _cctally_core.APP_DIR.mkdir(parents=True, exist_ok=True)
    try:
        conn = sqlite3.connect(cache_db_path)
        # The probe must read the file. `SELECT 1` touches no database page,
        # and older SQLite (3.45.1, Ubuntu 24.04's system library) prepares
        # it without reading the header, so a corrupt file passed the probe
        # and the #566 preflight's `PRAGMA user_version`
        # (`_refuse_prod_migration_before_schema_write`) raised a bare
        # DatabaseError outside this boundary instead of deferring. Reading
        # the schema table opens a read transaction on every version.
        conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
    except sqlite3.DatabaseError as exc:
        # #787 / #861 section 11: never unlink here. A bare unlink skipped
        # the guarded quarantine (repair marker, maintenance drain of live
        # handles, forensics, whole-family move) and left the -wal/-shm
        # sidecars beside the fresh file. This path also runs under the
        # maintenance flock, so it cannot call `_recover_corrupt_cache`
        # without self-deadlocking. Defer instead: the next
        # `open_cache_db` owns the recovery, and the stats migration
        # retries on a later invocation.
        try:
            conn.close()
        except (NameError, UnboundLocalError, sqlite3.Error):
            pass
        if _is_sqlite_corruption_error(exc):
            raise MigrationGateNotMet(
                "cache.db is corrupt; deferring until a JSONL-reading command "
                "(e.g. `cctally weekly`) recovers it"
            ) from exc
        raise
    try:
        # #566: the refusal must precede the DDL it exists to prevent. Both
        # cache-open paths used to reach the dispatcher's #142 guard only after
        # the schema apply had already run, so a dev-checkout binary pointed at
        # the real prod dir modified the production schema and only then
        # refused. `journal_mode` is itself a persistent write, so this comes
        # before it.
        _refuse_prod_migration_before_schema_write(
            conn, _CACHE_MIGRATIONS, "cache.db")
        _invalidate_stale_codex_tier_stamp(conn)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        # Apply the shared cache.db schema (cctally-dev#93, D4). This is the
        # SAME source ``open_cache_db`` uses, including ``session_id`` /
        # ``project_path`` on session_files (009 joins ``sf.project_path`` on
        # the RO gate connection bootstrapped here; column resolution happens
        # at prepare time even with zero rows, so an absent column would raise
        # ``no such column: sf.project_path``) and the new ``cache_meta``
        # table. The Codex ``last_total_tokens`` ALTER stays out of the shared
        # helper and is intentionally not applied here (Claude-only path; see
        # ``_apply_cache_schema``'s docstring + spec D4/P1#3).
        _apply_cache_schema(conn)
        # Dispatcher (cache.db side). Runs every pending cache
        # migration, including ``001_dedup_highest_wins``. Idempotent —
        # if 001 has already applied, this is a fast-path return.
        _run_pending_cache_migrations_under_writer_lock(conn)
    finally:
        # Close immediately so the WAL writer lock (if any) is
        # released before the stats 008 body opens its read-only
        # gate connection.
        conn.close()


# === Region 7c: Cache migration 001_dedup_highest_wins (ccusage-parity fix) ===


def _recompute_banner_should_emit(
    *,
    data_present: bool,
) -> bool:
    """Shared banner-suppression gate for recompute-style migrations
    (cache 001, stats 008, 009, 010). Combines two conditions:

      (a) ``data_present`` — caller checked that the migration has
          actual rows to recompute. Empty-data topologies (most
          fresh-install upgrades, every golden fixture without seed
          rows) make the migration body a marker-only no-op; the
          banner would announce work that isn't happening. Caller
          owns this check because each migration scopes "data" to a
          different table (``session_entries`` for 001,
          ``weekly_cost_snapshots`` for 008, ``five_hour_blocks`` for
          009, ``percent_milestones`` for 010).

      (b) ``sys.argv[1]`` NOT in ``_BANNER_SUPPRESSED_COMMANDS``. Hot
          paths (``record-usage``, ``hook-tick``, ``sync-week``,
          ``cache-sync``, ``refresh-usage``) machine-consume stderr;
          ``tui`` / ``dashboard`` take over the screen; ``db`` and
          ``doctor`` surface migration state in their own reports;
          ``blocks`` is a stdout-formatted table whose stderr noise
          confuses scripted pipelines. Banner still lands on the
          next interactive non-report command (``report``,
          ``weekly``, ``percent-breakdown``, etc.) once on upgrade.
          Subgroup forms (``cctally claude/codex <cmd>``, issue #86
          Session B) carry the source group in ``argv[1]`` and the
          leaf in ``argv[2]``; we resolve the leaf so suppression is
          byte-identical to the flat alias.

    Returns True iff the banner should be printed. Defensive: any
    error reading ``sys.argv`` falls back to "don't print" — silence
    is the safer side under uncertainty (worst case, a heavy user
    misses the one-line announcement; not a correctness regression).

    SW5-extended — replaces the per-migration ad-hoc banner gates
    that drifted between 001 (which checked argv1 in suppression
    list) and 008/009/010 (which only checked data-table emptiness).
    The asymmetry caused ``cctally blocks`` to emit 009's banner
    even when ``record-usage`` would not — surfaced by
    ``floor-band-trap`` golden-terminal.txt drift.
    """
    if not data_present:
        return False
    try:
        argv1 = sys.argv[1] if len(sys.argv) > 1 else None
        # Subgroup forms (`cctally claude <cmd>` / `cctally codex <cmd>`) carry
        # the source group in argv[1]; the suppression key is the leaf command
        # in argv[2]. Resolve it so the recompute banner suppresses identically
        # to the flat alias (issue #86 Session B; matches the args.command leaf
        # resolution used by the error-sentinel banner). Purely additive — flat
        # invocations (argv1 not in {claude,codex}) are byte-identical to before.
        if argv1 in ("claude", "codex") and len(sys.argv) > 2:
            argv1 = sys.argv[2]
    except Exception:
        argv1 = None
    if argv1 in _BANNER_SUPPRESSED_COMMANDS:
        return False
    return True


def _001_banner_should_emit(conn: sqlite3.Connection) -> bool:
    """SW5 — gate cache migration 001's banner. Thin shim around the
    shared ``_recompute_banner_should_emit`` helper: probes
    ``session_entries`` for non-emptiness, then defers to the shared
    suppression-argv1 check.

    Kept as a named function (rather than inlined at the call site)
    because cache migration 001's data check requires a defensive
    ``sqlite3.Error`` swallow — the migration runs early and the
    table may not yet exist on certain ALTER-mid-upgrade topologies.
    Stats 008/009/010 don't need this swallow because their gate
    runs after the schema is fully bootstrapped.
    """
    try:
        row = conn.execute(
            "SELECT 1 FROM session_entries LIMIT 1"
        ).fetchone()
    except sqlite3.Error:
        return False
    return _recompute_banner_should_emit(data_present=row is not None)


def _cache_db_lock_path_for_conn(conn: sqlite3.Connection) -> "pathlib.Path | None":
    """Return the fcntl lock-file path for the cache.db a connection is
    attached to — ``<main-db-file>.lock`` — or ``None`` for a path-less
    (``:memory:`` / temp) connection.

    Derived from the LIVE connection (``PRAGMA database_list``) rather than
    the ``CACHE_LOCK_PATH`` constant so it tracks whatever cache.db the
    handler was handed: production uses ``APP_DIR/cache.db`` whose sibling
    is exactly ``CACHE_LOCK_PATH`` (the lock ``sync_cache`` opens — the
    ``CACHE_LOCK_PATH == <CACHE_DB_PATH>.lock`` identity is asserted by
    ``tests/test_migration_gate_concurrency.py``), while tests follow their
    tmp cache.db so no real-home lock is ever touched. A path-less
    connection has no sibling lock file and no cross-process concurrency to
    guard, so the caller skips locking.
    """
    try:
        rows = conn.execute("PRAGMA database_list").fetchall()
    except sqlite3.DatabaseError:
        return None
    for row in rows:
        # cache.db connection has no row_factory -> tuple (seq, name, file).
        if row[1] == "main":
            db_file = row[2]
            if not db_file:
                return None  # :memory: / temp -> no sibling lock file
            return pathlib.Path(str(db_file) + ".lock")
    return None


def _cache_db_codex_lock_path_for_conn(
    conn: sqlite3.Connection,
) -> "pathlib.Path | None":
    """Return this connection's ``<cache.db>.codex.lock`` sibling.

    Codex ingest deliberately uses a separate fcntl lock from Claude ingest.
    Derive it from the connection rather than the global path constant so a
    migration test or recovery connection never contends on the caller's real
    cache lock. ``sync_codex_cache`` opens this exact sibling in production.
    """
    try:
        rows = conn.execute("PRAGMA database_list").fetchall()
    except sqlite3.DatabaseError:
        return None
    for row in rows:
        if row[1] == "main":
            db_file = row[2]
            if not db_file:
                return None
            return pathlib.Path(str(db_file) + ".codex.lock")
    return None


def _acquire_cache_db_codex_provider_flock(
    conn: sqlite3.Connection,
    *,
    migration: str,
) -> list[int]:
    """Take the Codex provider flock inside the dispatcher's global flock.

    Production dispatchers already hold the global cache writer flock. The
    provider-local lock remains inside the handlers that write Codex-derived
    tables (025, 034, 043, 047) so direct migration tests and provider-scoped
    coordination retain their fail-closed behavior. Since #983 the legacy
    024/026/027 handlers only arm the replay marker and take no lock.
    """
    provider_path = _cache_db_codex_lock_path_for_conn(conn)
    if provider_path is None:
        return []

    from _lib_cache_writer_lock import acquire_ordered_flocks

    try:
        held = acquire_ordered_flocks([(provider_path, fcntl.LOCK_EX)])
    except OSError as exc:
        raise MigrationGateNotMet(
            f"cache.db Codex lock unavailable; deferring cache {migration}"
        ) from exc
    if held is None:
        raise MigrationGateNotMet(
            f"cache.db Codex lock held by a concurrent Codex sync; "
            f"deferring cache {migration}"
        )
    return held


def _acquire_conversations_db_codex_provider_flock(
    conn: sqlite3.Connection,
    *,
    migration: str,
) -> list[int]:
    """Take the ``<conversations.db>.codex.lock`` sibling, or DEFER.

    The conversations dispatcher runs under a SHARED maintenance flock, so —
    unlike the cache dispatcher — it does not exclude the provider sync that
    owns the marker lifecycle. A conversations handler that writes a marker
    ``sync_codex_conversations`` consumes must therefore hold the same
    provider lock that sync holds, or it can arm mid-walk and have its marker
    swallowed by a walk that already read it as absent.

    Derived from the connection (the lock-path helper is store-agnostic: main DB
    file + ``.codex.lock``), so a migration test never contends on the caller's
    real conversations lock.
    """
    provider_path = _cache_db_codex_lock_path_for_conn(conn)
    if provider_path is None:
        return []

    from _lib_cache_writer_lock import acquire_ordered_flocks

    try:
        held = acquire_ordered_flocks([(provider_path, fcntl.LOCK_EX)])
    except OSError as exc:
        raise MigrationGateNotMet(
            f"conversations.db Codex lock unavailable; deferring {migration}"
        ) from exc
    if held is None:
        raise MigrationGateNotMet(
            f"conversations.db Codex lock held by a concurrent Codex "
            f"conversation sync; deferring {migration}"
        )
    return held


def _acquire_conversations_db_claude_provider_flock(
    conn: sqlite3.Connection,
    *,
    migration: str,
) -> list[int]:
    """Take the ``<conversations.db>.lock`` sibling, or DEFER.

    The CLAUDE analogue of ``_acquire_conversations_db_codex_provider_flock``.
    It derives ``<main-db-file>.lock`` (via ``_cache_db_lock_path_for_conn``,
    which is store-agnostic) rather than the ``.codex.lock`` sibling — for a
    conversations connection that resolves to exactly the path
    ``sync_claude_conversations`` serializes on
    (``_cctally_core.CONVERSATIONS_LOCK_PATH``).

    The conversations dispatcher runs inside ``_conversations_open_guarded``,
    which holds ``CONVERSATIONS_LOCK_MAINTENANCE_PATH`` only SHARED, so without
    this a marker can be armed in the middle of a walk that already read it as
    absent — and that walk's completion clears EVERY reingest flag, consuming a
    backfill it never performed. Deferring leaves the migration pending, so it
    arms cleanly at the next open.
    """
    provider_path = _cache_db_lock_path_for_conn(conn)
    if provider_path is None:
        return []

    from _lib_cache_writer_lock import acquire_ordered_flocks

    try:
        held = acquire_ordered_flocks([(provider_path, fcntl.LOCK_EX)])
    except OSError as exc:
        raise MigrationGateNotMet(
            f"conversations.db Claude lock unavailable; deferring {migration}"
        ) from exc
    if held is None:
        raise MigrationGateNotMet(
            f"conversations.db Claude lock held by a concurrent Claude "
            f"conversation sync; deferring {migration}"
        )
    return held


def _release_cache_db_writer_flocks(held: list[int]) -> None:
    from _lib_cache_writer_lock import release_cache_writer_flocks

    release_cache_writer_flocks(held)


@cache_migration("001_dedup_highest_wins")
def _001_dedup_highest_wins(conn: sqlite3.Connection) -> None:
    """One-time re-ingest of session_entries with corrected msg_id+req_id dedup.

    The previous INSERT OR IGNORE kept the streaming-intermediate row of each
    (msg_id, req_id) pair (output_tokens=1, no ``speed`` field) and rejected
    the post-stream finalization row (output_tokens=N, ``speed='standard'``).
    The winner's data is not recoverable from session_entries alone — it was
    never inserted under the old rule. We wipe ``session_entries`` +
    ``session_files`` so the next ``sync_cache`` re-reads JSONL under the new
    ON CONFLICT DO UPDATE clause (highest-token-total wins, ``speed`` set
    breaks ties).

    Codex tables (``codex_session_entries``, ``codex_session_files``) are NOT
    touched — the bug is Claude-side only.

    Spec: docs/superpowers/specs/2026-05-22-ccusage-dedup-parity.md §I2.

    Invariants:
      * Marker row INSERTed inside the same BEGIN/COMMIT as the DELETEs.
      * Empty session_entries (no JSONL ingested yet) still writes the
        marker — table-emptiness is not the sentinel (CLAUDE.md "Pricing
        & schema"). A truly fresh install short-circuits earlier via the
        dispatcher's ``fresh_install`` fast-path; this handler only sees
        the post-shipped-empty case where the cache.db schema and
        migration tables already exist but ``session_entries`` is empty.
      * Migration handler does NOT call ``_log_migration_error`` /
        ``_clear_migration_error_log_entries``; the dispatcher owns that
        surface (CLAUDE.md "Migration error sentinel is uniform").

    SW5 — Banner suppression. Two gates compose:

      (a) ``session_entries`` non-emptiness — if the table is empty (most
          fresh-install upgrade topologies + every golden fixture), the
          handler's body is a marker-only no-op and the banner has
          nothing to announce. Mirrors the snapshot-rows gate on
          migration 008's banner.

      (b) ``sys.argv[1]`` in ``_BANNER_SUPPRESSED_COMMANDS`` — the same
          set the dispatcher consults for its post-failure banner. Hot
          paths (record-usage, hook-tick, sync-week, cache-sync,
          refresh-usage, tui, dashboard, db, doctor) machine-consume
          stderr or take over the screen, so the banner has nowhere
          safe to land. Migration handlers don't receive ``args``, so
          we read ``sys.argv`` directly — `argparse` hasn't run yet at
          handler time anyway. Interactive surfaces (``report``,
          ``weekly``, ``percent-breakdown``, etc.) still see it once.
    """
    # #105 — mutual exclusion with ``sync_cache``. Production dispatchers
    # already hold the SAME ``cache.db.lock`` fcntl flock ``sync_cache`` holds
    # for its entire walk. Direct handler calls (unit/golden tests) acquire it
    # here before the ``BEGIN IMMEDIATE`` below. Both paths therefore
    # acquire fcntl -> SQLite write lock in ONE consistent order, so there
    # is no opposite-order deadlock (the hazard that deferred this fix:
    # SQLite-then-fcntl in 001 vs fcntl-then-SQLite in sync_cache). With
    # the lock held across the wipe, 001's destructive DELETEs can never
    # interleave a ``sync_cache`` walk: a sync runs entirely before 001
    # (then 001 wipes ``session_files`` so the next sync re-ingests from
    # offset 0) or entirely after (reading an empty post-wipe baseline).
    # That makes the compound straddle — a sync reading its ``existing``
    # baseline pre-wipe, then committing a full-size ``session_files`` row
    # whose pre-wipe prefix 001 just deleted — structurally impossible.
    #
    # On contention (a sync is mid-walk) we DEFER via ``MigrationGateNotMet``
    # BEFORE touching any data: the cache stays fully consistent, the
    # dispatcher records 001 as still-pending (no error log, no banner) and
    # retries it on the next open — matching ``sync_cache``'s own
    # non-blocking LOCK_NB-and-bail and the framework's "defer is the safe
    # side" contract. 008/009/010 already defer while 001 is pending, so the
    # system stays safe until a non-contended instant applies it.
    lock_path = (
        None
        if _CACHE_DISPATCH_WRITER_LOCK_HELD.get()
        else _cache_db_lock_path_for_conn(conn)
    )
    lock_fh = None
    if lock_path is not None:
        lock_fh = open(lock_path, "w")
        try:
            fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            lock_fh.close()
            raise MigrationGateNotMet(
                "cache.db.lock held by a concurrent sync_cache; deferring "
                "cache 001 dedup wipe (#105)"
            )
    try:
        _001_dedup_highest_wins_locked(conn)
    finally:
        if lock_fh is not None:
            try:
                fcntl.flock(lock_fh, fcntl.LOCK_UN)
            except OSError:
                pass
            lock_fh.close()


def _001_dedup_highest_wins_locked(conn: sqlite3.Connection) -> None:
    """Body of cache 001, run with the ``cache.db.lock`` flock already held
    (or skipped for a path-less connection). Split from the public handler
    so the lock acquire/release wraps the whole wipe (#105); see
    ``_001_dedup_highest_wins`` for the lock-ordering rationale."""
    if _001_banner_should_emit(conn):
        eprint(
            "[cctally] Re-ingesting Claude session history with "
            "corrected dedup (one-time; may take 10-30s depending on "
            "JSONL volume)..."
        )
    # #944 spec 5.6: no row is deleted before it is linked. Every unlinked
    # row's stamp (NULL included, whatever the population: a pending 029 is no
    # proof that NULLs predate account stamping) is aligned or exported first;
    # an unwritable journal defers 001 with nothing wiped.
    _link_claude_rows_before_001_wipe(conn)
    # D3 — BEGIN IMMEDIATE so the destructive DELETEs are race-guarded,
    # not just the marker insert. The dispatcher snapshots the applied
    # set ONCE before its registry walk (``_run_pending_migrations``),
    # so two concurrent openers (e.g. dashboard + CLI on the same
    # cache.db) can BOTH classify 001 as pending and BOTH enter this
    # handler. With a plain ``BEGIN`` (deferred), each acquires the
    # write lock only on its first DELETE: the loser would wait for the
    # winner's COMMIT, then DELETE — wiping the rows the winner's
    # subsequent ``sync_cache`` already reingested, leaving the cache
    # partially rebuilt until another full sync. ``BEGIN IMMEDIATE``
    # grabs the write lock up front, so the loser blocks here BEFORE
    # touching any data; once it acquires the lock the winner's marker
    # is already committed, and the in-transaction re-check below turns
    # the loser's body into a no-op. The marker INSERT stays
    # ``INSERT OR IGNORE`` as a belt-and-suspenders against an
    # IntegrityError banner.
    conn.execute("BEGIN IMMEDIATE")
    try:
        already_applied = conn.execute(
            "SELECT 1 FROM schema_migrations WHERE name = ? LIMIT 1",
            ("001_dedup_highest_wins",),
        ).fetchone() is not None
        if already_applied:
            # A concurrent opener won the race and already wiped +
            # stamped 001 (and may already be repopulating via
            # sync_cache). Re-running the DELETEs here would destroy that
            # reingested data. Commit the empty IMMEDIATE transaction
            # (releases the write lock) and return — the marker is
            # present, so the dispatcher records us as applied.
            conn.commit()
            return
        conn.execute("DELETE FROM session_entries")
        conn.execute("DELETE FROM session_files")
        rotate_population(conn, "claude")   # #789 spec 5.5
        # Clear the walk-complete sentinel atomically with the wipe
        # (cctally-dev#93, D5/D2): a wiped session_entries must never coexist
        # with a "complete walk" marker. The end-of-loop write in sync_cache
        # re-establishes it only after a subsequent clean walk. In production
        # ``_apply_cache_schema`` always creates ``cache_meta`` before the
        # dispatcher fires 001 (open_cache_db / _eagerly_apply_cache_migrations
        # both apply the schema first), so the table is present. Tolerate its
        # absence defensively (a pre-cache_meta cache.db invoked through the
        # handler directly, e.g. older per-migration goldens): a missing table
        # means there is no stale marker to clear, so the no-op is correct.
        # The "no such table" prepare-time error never opened a write, so the
        # enclosing BEGIN IMMEDIATE transaction stays intact for the stamp +
        # commit below.
        try:
            conn.execute("DELETE FROM cache_meta WHERE key='claude_ingest_walk_complete'")
        except sqlite3.OperationalError as exc:
            if not _is_no_such_table_error(exc):
                raise
        conn.execute(
            "INSERT OR IGNORE INTO schema_migrations (name, applied_at_utc) "
            "VALUES (?, ?)",
            ("001_dedup_highest_wins", now_utc_iso()),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise


#: #944 spec 5.7: unlinked rows one migration-050 invocation links (and the
#: round size migration 001's preserve-before-wipe commits per round).
_CLAUDE_PRESERVATION_CHUNK_ROWS = 50_000


def _link_claude_rows_before_001_wipe(conn: sqlite3.Connection) -> None:
    """Link every unlinked ``session_entries`` row before cache 001 wipes the
    table (#944 spec 5.6): replay pending decisions, then align or export in
    committed rounds. A store without the attribution schema (a direct handler
    call on a historical ``pre.sqlite``) holds no decisions and behaves
    exactly as before. ``MigrationGateNotMet`` when the journal cannot be read
    or written, so 001 stays pending with nothing wiped."""
    if not claude_attribution_schema_present(conn):
        return
    if conn.execute(
        "SELECT 1 FROM schema_migrations WHERE name = ? LIMIT 1",
        ("001_dedup_highest_wins",),
    ).fetchone() is not None:
        return  # a concurrent opener already wiped; nothing left to link
    import _cctally_claude_attribution as G
    try:
        hw = G.rehydrate_claude_attribution(conn, authoritative=False)
        if hw is None:
            raise G.AttributionJournalUnavailable(
                "the journal could not be read")
        conn.commit()
        after = 0
        while True:
            result = G.preserve_unlinked_rows(
                conn, journal_hw=hw, after_id=after,
                limit=_CLAUDE_PRESERVATION_CHUNK_ROWS)
            conn.commit()
            if not result.remaining:
                return
            after = result.last_id
    except G.AttributionJournalUnavailable as exc:
        conn.rollback()
        raise MigrationGateNotMet(
            f"Claude cost attribution could not be made durable before the "
            f"cache 001 wipe ({exc}); deferring") from exc


# === Region 7c: Cache migration 002_conversation_messages_backfill ===

@cache_migration("002_conversation_messages_backfill")
def _002_conversation_messages_backfill(conn: sqlite3.Connection) -> None:
    """Mark the ``conversation_messages`` backfill pending (Plan 1 Task 5; the
    deferral is issue #139).

    The table + indexes + FTS already live in ``_apply_cache_schema`` (so fresh
    installs have them and the dispatcher stamps THIS migration without running
    it — there is no history to populate). This handler runs only on an
    EXISTING install (``session_entries`` non-empty), which needs the message
    index populated from the full JSONL history.

    Rather than walk that history INLINE — which blocked the triggering command
    until the whole (potentially ~1M-line) backfill completed, including a
    stats-only ``cctally report`` that fires the cache dispatcher via
    ``_eagerly_apply_cache_migrations`` but never opens cache.db for reads
    (issue #139) — this handler just sets the ``conversation_backfill_pending``
    cache_meta flag and returns in microseconds. The actual offset-0 backfill
    runs on the next ``sync_cache``, which already holds the ``cache.db.lock``
    flock and owns the walker (see ``_cctally_cache.sync_cache``); a
    cache-consuming command — or, most often, the background ``hook-tick`` —
    absorbs the one-time walk where the latency is expected/invisible. Because
    the handler no longer touches JSONL it needs no flock and cannot contend
    with a concurrent sync, so the old non-blocking-flock +
    ``MigrationGateNotMet`` defer dance is gone.

    Does NOT self-stamp its ``schema_migrations`` marker: the dispatcher owns
    the central stamp on the existing-install success path (issue #140), calling
    ``_stamp_applied(conn, m.name)`` right after this handler returns cleanly —
    so the migration persists and is never re-walked (re-setting the flag) on a
    subsequent ``open_cache_db()``. This handler only commits the cache_meta
    flag. The flag itself is consumed + cleared by the first ``sync_cache`` that
    sees it (idempotent + crash-resumable there); a ``cache-sync --rebuild``
    clears it directly since its normal offset-0 walk repopulates the index."""
    _set_cache_meta(conn, "conversation_backfill_pending", "1")
    conn.commit()


@cache_migration("003_conversation_reingest_tool_ids")
def _003_conversation_reingest_tool_ids(conn: sqlite3.Connection) -> None:
    """Flag-only re-ingest of conversation_messages so tool_use.id /
    tool_result.tool_use_id / preview land on existing history (#164).

    The destructive clear + offset-0 backfill run in sync_cache UNDER the
    cache.db.lock flock — NOT here. Clearing in the handler would violate the
    lock discipline cache-001 follows and would empty the reader on
    stats-only / eager-migration opens or ``dashboard --no-sync``. A distinct
    flag from 002's conversation_backfill_pending: 002 = backfill-without-clear;
    003 = clear-then-backfill. The dispatcher stamps this migration centrally
    on the existing-install path (issue #140); a fresh install stamps it
    without running (empty table), and the flag — if ever set — is a harmless
    no-op there."""
    _set_cache_meta(conn, "conversation_reingest_pending", "1")
    conn.commit()


@cache_migration("004_conversation_reingest_subagent_kind")
def _004_conversation_reingest_subagent_kind(conn: sqlite3.Connection) -> None:
    """Flag-only re-ingest of conversation_messages so the spawn ``subagent_type``
    and the record-level ``toolUseResult`` agentId/meta land on existing history
    (#166). REUSES 003's ``conversation_reingest_pending`` flag — sync_cache
    already consumes it (clear + offset-0 backfill under the cache.db.lock flock),
    and the offset-0 walk re-parses every JSONL through the current parser, so the
    new fields land with zero new consumption code. A distinct ``schema_migrations``
    marker is what triggers this reingest on an existing install that already has
    003 applied; the flag is the generic 'conversation index needs a full
    clear+reingest' signal. Central stamp via the dispatcher (issue #140); a fresh
    install stamps it without running (empty table -> the flag, if ever set, is a
    harmless no-op)."""
    _set_cache_meta(conn, "conversation_reingest_pending", "1")
    conn.commit()


@cache_migration("005_conversation_reingest_meta")
def _005_conversation_reingest_meta(conn: sqlite3.Connection) -> None:
    """Flag-only re-ingest of conversation_messages so injected ``isMeta`` user
    lines (skill bodies, git-context, "Continue…", image placeholders,
    slash-command caveats) are reclassified from ``entry_type='human'`` to the
    new ``'meta'`` value and stop rendering as "YOU" prompts in the reader.
    REUSES 003's ``conversation_reingest_pending`` flag exactly like 004 — the
    offset-0 walk in sync_cache (clear + backfill under the cache.db.lock flock)
    re-parses every JSONL through the now-meta-aware parser, so the new
    classification lands with zero new consumption code. A distinct
    ``schema_migrations`` marker is what triggers this reingest on installs that
    already have 003/004 applied. Central stamp via the dispatcher (issue #140);
    a fresh install stamps it without running (empty table -> the flag, if ever
    set, is a harmless no-op)."""
    _set_cache_meta(conn, "conversation_reingest_pending", "1")
    conn.commit()


@cache_migration("006_conversation_reingest_source_tool_use_id")
def _006_conversation_reingest_source_tool_use_id(conn: sqlite3.Connection) -> None:
    """Flag-only re-ingest of conversation_messages so the message-level
    ``sourceToolUseID`` lands on existing history as the new
    ``source_tool_use_id`` column — the link the reader uses to fold a
    Skill-invoked skill body into its Skill tool chip.

    Sets a DISTINCT flag, ``conversation_source_tool_use_reingest_pending``,
    NOT the shared ``conversation_reingest_pending``. The shared flag also gates
    migration 005's read-time *human*-fallback (``_reingest_pending`` in the
    query kernel); re-arming it here would re-enable that fallback after it was
    consumed and could misclassify a genuine human prompt that happens to start
    with the skill preamble as a collapsed skill pill during 006's pre-reingest
    window. sync_cache consumes EITHER flag (clear + offset-0 backfill under the
    cache.db.lock flock) and the offset-0 walk re-parses every JSONL through the
    sourceToolUseID-aware parser, so the column lands with zero new consumption
    code. A distinct ``schema_migrations`` marker is what triggers this reingest
    on installs already at 005. Central stamp via the dispatcher (issue #140); a
    fresh install stamps it without running (empty table -> the flag, if ever
    set, is a harmless no-op)."""
    _set_cache_meta(conn, "conversation_source_tool_use_reingest_pending", "1")
    conn.commit()


@cache_migration("007_conversation_reingest_enrichment")
def _007_conversation_reingest_enrichment(conn: sqlite3.Connection) -> None:
    """Flag-only re-ingest so the enriched data contract — structured tool
    ``input`` + ``input_truncated``, the raised result cap + ``full_length``,
    ``stop_reason``/``attribution_skill``/``attribution_plugin``, and the
    ``search_aux`` FTS-aux blob — lands on existing history. Sets the DISTINCT
    ``conversation_reingest_enrichment_pending`` flag (NOT the shared
    ``conversation_reingest_pending``, which also gates migration 005's read-time
    human-fallback in the query kernel — re-arming it could misclassify a genuine
    human prompt during the pre-reingest window). sync_cache consumes the flag
    under the cache.db.lock flock (clear + offset-0 backfill); the offset-0 walk
    re-parses every JSONL through the enriched parser, so the new fields/columns
    land with zero new consumption code. Central stamp via the dispatcher (#140);
    a fresh install stamps it without running (empty table -> the flag, if ever
    set, is a harmless no-op)."""
    _set_cache_meta(conn, "conversation_reingest_enrichment_pending", "1")
    conn.commit()


@cache_migration("008_session_entries_speed_backfill")
def _008_session_entries_speed_backfill(conn: sqlite3.Connection) -> None:
    """Backfill the materialized ``session_entries.speed`` column from the
    legacy ``usage_extra_json`` blob (#181). ``speed`` is the ONLY non-token
    ``usage`` key any consumer reads (``<model>-fast`` rendering in
    _lib_aggregators + the _should_replace dedup tiebreak); materializing it
    lets the hot read paths (iter_entries / get_claude_session_entries) stop
    ``json.loads``-ing the deeply-nested blob per row — the per-tick dashboard
    rebuild was pegging a core on a ~261K-row cache.

    The column is added by _apply_cache_schema's add_column_if_missing (which
    runs before this dispatcher), so it always exists here. This handler only
    backfills existing rows; new ingests write the column directly and write
    NULL to usage_extra_json. ``WHERE speed IS NULL`` self-guards re-runs.
    We do NOT rewrite/NULL usage_extra_json on existing rows or VACUUM — the
    stale blob has no reader and is reclaimed on the next cache-sync --rebuild.
    json_extract returns NULL when '$.speed' is absent, so speed-less rows stay
    NULL. Central stamp via the dispatcher (#140); a fresh install stamps it
    without effect (empty table)."""
    conn.execute(
        "UPDATE session_entries "
        "SET speed = json_extract(usage_extra_json, '$.speed') "
        "WHERE speed IS NULL AND usage_extra_json IS NOT NULL"
    )
    conn.commit()


@cache_migration("009_conversation_media_reingest")
def _009_conversation_media_reingest(conn: sqlite3.Connection) -> None:
    """Flag-only re-ingest so the #177 S4 media/web enrichment — tool_result
    ``media[]`` placeholders (iter_media_items ordinals), user-content media
    ``index``, and the bounded ``web_search``/``web_fetch`` toolUseResult
    captures — lands on existing history. Sets the DISTINCT
    ``conversation_media_reingest_pending`` flag (NOT the shared
    ``conversation_reingest_pending``, which also gates migration 005's
    read-time human-fallback in the query kernel). Consumption rides the #179
    RESUMABLE per-file reingest (_resumable_reingest_conversation_messages) —
    the flag is wired into _REINGEST_FLAG_KEYS + both flag SELECTs + the two
    cleanup DELETE lists in _cctally_cache.py (all five sites; missing one
    either never triggers or re-arms forever). Central stamp via the
    dispatcher (#140); a fresh install stamps it without running."""
    _set_cache_meta(conn, "conversation_media_reingest_pending", "1")
    conn.commit()


@cache_migration("010_conversation_search_split")
def _010_conversation_search_split(conn: sqlite3.Connection) -> None:
    """Flag-only arm for the #177 S6 search-column split. Sets
    ``conversation_search_split_pending``; sync_cache consumes it under the
    cache.db.lock flock (cursor-resumable blocks_json backfill of
    search_tool/search_thinking, then an atomic legacy->split FTS swap+rebuild —
    see _cctally_cache._consume_search_split). The handler does NO data work so
    the dispatcher's central stamp (#140) marks a genuinely-complete handler; a
    fresh install stamps it WITHOUT running (its schema is already split via
    _apply_cache_schema, so the consumer finds no flag and no-ops). Mirrors the
    flag-only reingest pattern of 002/003/007/009."""
    _set_cache_meta(conn, "conversation_search_split_pending", "1")
    conn.commit()


def _swap_conversation_fts_to_split(conn: sqlite3.Connection) -> None:
    """Legacy two-table shape -> split multi-column shape, in one transaction.
    Explicit DROPs of BOTH old tables + triggers (an ``IF NOT EXISTS`` create
    would silently keep the old same-name single-column conversation_fts — spec
    F9), then create the split DDL + new triggers and rebuild the index from the
    base table. Runs under the caller's held cache.db.lock flock (the
    _consume_search_split end-transaction)."""
    _drop_conversation_fts_triggers(conn)
    conn.execute("DROP TABLE IF EXISTS conversation_fts")
    conn.execute("DROP TABLE IF EXISTS conversation_fts_aux")
    conn.execute(_CONV_FTS_SPLIT_DDL)
    _create_conversation_fts_triggers(conn)
    _fts_integrity.conversation_fts_command(conn, "conversation_fts", "rebuild")


def conversation_search_depth(conn: sqlite3.Connection) -> str:
    """'prose-only' while migration 010's backfill is pending, else 'full'.
    Surfaced additively on the search/find responses so the client can degrade
    the Tools/Thinking facets during the one-time index split. An
    OperationalError (no cache_meta table yet) degrades to 'full'."""
    try:
        pending = conn.execute(
            "SELECT 1 FROM cache_meta WHERE key='conversation_search_split_pending'"
        ).fetchone()
    except sqlite3.OperationalError:
        return "full"
    return "prose-only" if pending else "full"


@cache_migration("011_conversation_promote_command_args")
def _011_conversation_promote_command_args(conn: sqlite3.Connection) -> None:
    """Flag-only arm for #188 bug 4. Sets
    ``conversation_promote_command_args_pending``; sync_cache consumes it under
    the cache.db.lock flock (cursor-resumable: flip legacy ``entry_type='META'``
    command-marker rows whose ``<command-args>`` carry a real user prompt to
    ``entry_type='human'`` with ``text=args``, recomputing the split search
    columns so the args enter the entry_type='human' list-title/prompts facet and
    the FTS index — see _cctally_cache._consume_promote_command_args). The
    handler does NO data work so the dispatcher's central stamp (#140) marks a
    genuinely-complete handler; a fresh install stamps it WITHOUT running (its
    rows are already promoted at ingest, so the consumer finds nothing to flip).
    DISPLAY is already fixed read-time (no migration needed); the migration's
    sole job is FTS-searchability + the list-title facet on legacy data. Mirrors
    the flag-only pattern of 002/003/007/009/010."""
    _set_cache_meta(conn, "conversation_promote_command_args_pending", "1")
    conn.commit()


@cache_migration("012_create_conversation_ai_titles")
def _012_create_conversation_ai_titles(conn: sqlite3.Connection) -> None:
    """Flag-only arm for #193. The conversation_ai_titles table itself is created
    by _apply_cache_schema when the version gate opens; this migration's head
    bump makes existing installs take that path. This migration sets
    ``ai_titles_backfill_pending`` so sync_cache walks all history
    once via backfill_ai_titles under the cache.db.lock flock. No data work here
    -> the dispatcher's central stamp (#140) marks a complete handler; a fresh
    install stamps WITHOUT a populated history (its incremental walk fills the
    table as it ingests, and the consumed backfill no-ops). Mirrors 002/010/011."""
    _set_cache_meta(conn, "ai_titles_backfill_pending", "1")
    conn.commit()


@cache_migration("013_create_conversation_sessions")
def _013_create_conversation_sessions(conn: sqlite3.Connection) -> None:
    """Flag-only arm for the conversation_sessions browse-rail rollup. The table
    is created by _apply_cache_schema when the version gate opens; this
    migration's head bump makes existing installs take that path. It sets
    conversation_sessions_backfill_pending so sync_cache does the one-time full
    GROUP BY recompute under the cache.db.lock flock. No data work here — the
    dispatcher's central stamp (#140) marks a complete handler; a fresh install
    stamps WITHOUT running the handler, so the flag is NOT set there, which is
    correct (empty messages -> empty rollup; the incremental DELETE+INSERT
    re-derive fills both in lockstep). Mirrors 012."""
    _set_cache_meta(conn, "conversation_sessions_backfill_pending", "1")
    conn.commit()


@cache_migration("014_conversation_queued_prompt_reingest")
def _014_conversation_queued_prompt_reingest(conn: sqlite3.Connection) -> None:
    """Flag-only re-ingest so a message typed while the agent was busy — QUEUED
    and persisted as an ``attachment`` row (``attachment.type=="queued_command"``,
    ``commandMode=="prompt"``) rather than a ``type:"user"`` turn — lands on
    existing history. The parser (``_queued_prompt_row``) now promotes those to a
    synthetic HUMAN turn at ingest, so the offset-0 re-parse re-derives them with
    zero new consumption code. Sets the DISTINCT
    ``conversation_queued_prompt_reingest_pending`` flag (NOT the shared
    ``conversation_reingest_pending``, which also gates migration 005's read-time
    human-fallback in the query kernel). Consumption rides the #179 RESUMABLE
    per-file reingest (_resumable_reingest_conversation_messages) — the flag is
    wired into _TARGETED_DECLINE_FLAGS + _REINGEST_FLAG_KEYS + both flag SELECTs +
    the two cleanup DELETE lists in _cctally_cache.py (all five sites; missing one
    either never triggers or re-arms forever). Central stamp via the dispatcher
    (#140); a fresh install stamps it WITHOUT running (empty table -> the flag, if
    ever set, is a harmless no-op). Mirrors 007/009."""
    _set_cache_meta(conn, "conversation_queued_prompt_reingest_pending", "1")
    conn.commit()


@cache_migration("015_conversation_sessions_filter_columns")
def _015_conversation_sessions_filter_columns(conn: sqlite3.Connection) -> None:
    """Add the browse-filter columns to the conversation_sessions rollup
    (project_label, cost_usd, cache_rebuild_count) so the rail's date/project/
    cost/cache-rebuild filters are pure-SQL predicates (spec §1). ALTERs are
    idempotent (duplicate-column tolerated). Arms the SHARED
    conversation_sessions_backfill_pending flag so the next sync_cache full
    recompute fills the new columns via the augmented
    _recompute_conversation_sessions — keeping the heavy per-session assemble
    (cache_rebuild_count) off the migration's critical path, mirroring 013.
    Central stamp via the dispatcher (#140); handler does NOT self-stamp.

    A fresh install gets the three columns from _apply_cache_schema's CREATE
    TABLE and stamps 015 WITHOUT running this handler — the ALTERs no-op there
    (already present), and the empty rollup needs no backfill (the incremental
    DELETE+INSERT re-derive fills all columns in lockstep). Mirrors 013."""
    for ddl in (
        "ALTER TABLE conversation_sessions ADD COLUMN project_label TEXT",
        "ALTER TABLE conversation_sessions ADD COLUMN cost_usd REAL NOT NULL DEFAULT 0",
        "ALTER TABLE conversation_sessions ADD COLUMN cache_rebuild_count INTEGER NOT NULL DEFAULT 0",
    ):
        try:
            conn.execute(ddl)
        except sqlite3.OperationalError:
            pass  # idempotent: column already present
    _set_cache_meta(conn, "conversation_sessions_backfill_pending", "1")
    conn.commit()


def _conversation_messages_has_column(conn: sqlite3.Connection, column: str) -> bool:
    """True iff ``conversation_messages`` carries *column*. Tolerates a missing
    table (a path-less / schema-not-applied connection) -> False."""
    try:
        cols = [r[1] for r in conn.execute(
            "PRAGMA table_info(conversation_messages)")]
    except sqlite3.OperationalError:
        return False
    return column in cols


def _legacy_aux_fts_present(conn: sqlite3.Connection) -> bool:
    """True iff the pre-#177-S6 ``conversation_fts_aux`` external-content table
    OR any of its sync triggers (which reference ``search_aux``) still exist.

    While EITHER is live, an ``ALTER TABLE conversation_messages DROP COLUMN
    search_aux`` FAILS (the trigger/index body references the column). Migration
    010's state machine (``_consume_search_split`` in sync_cache) owns tearing
    these down; 016 only WAITS until they are gone. Tolerates a missing
    ``sqlite_master`` read -> False (no aux shape to block on)."""
    try:
        _trig_ph = ",".join("?" for _ in _CONV_FTS_AUX_TRIGGER_NAMES)
        row = conn.execute(
            "SELECT 1 FROM sqlite_master "
            "WHERE (type='table' AND name='conversation_fts_aux') "
            f"   OR (type='trigger' AND name IN ({_trig_ph})) "
            "LIMIT 1",
            _CONV_FTS_AUX_TRIGGER_NAMES,
        ).fetchone()
    except sqlite3.OperationalError:
        return False
    return row is not None


@cache_migration("016_drop_search_aux")
def _016_drop_search_aux(conn: sqlite3.Connection) -> None:
    """Drop the documented-dead ``conversation_messages.search_aux`` column
    (#217 S1 / U7a) — it has been ``''`` on every row since #177 S6 split the
    non-prose search index into ``search_tool``/``search_thinking`` and the live
    ``conversation_fts`` stopped referencing it.

    THREE guards, in order (the drop is the LAST thing that happens):

      1. Column-presence — idempotent skip-as-applied when ``search_aux`` is
         already gone. A fresh install never carries it (``_apply_cache_schema``
         no longer emits it post-#217), so the dispatcher stamps 016 without the
         column ever existing; an existing install drops it once.
      2. ``sqlite_version() >= 3.35`` — ``ALTER TABLE … DROP COLUMN`` did not
         exist before SQLite 3.35. On an older build we SKIP-as-applied, leaving
         the harmless dead column (never a hard fail; cache.db is re-derivable,
         and a later open on a newer SQLite still can't re-run a stamped
         migration — the column simply persists, which is benign).
      3. Search-split-consumed gate (Codex P1) — DEFER via ``MigrationGateNotMet``
         (retried next open) when migration 010's
         ``conversation_search_split_pending`` flag is set OR the legacy
         ``conversation_fts_aux`` table / its triggers still exist. ``DROP COLUMN``
         FAILS while a trigger references ``search_aux`` (confirmed in-memory), so
         016 must wait for ``_consume_search_split`` (sync_cache) to backfill the
         split columns + swap the FTS shape. 016 does NOT tear the aux table down
         itself — 010's state machine owns that. On a ``--no-sync``-forever DB the
         split never consumes and the column persists harmlessly (re-derivable).

    The handler does its own DDL only; the dispatcher central-stamps the marker
    (#140) on a clean return (the apply path) — it does NOT stamp on the
    ``MigrationGateNotMet`` defer path, so the migration stays pending and retries.
    """
    if not _conversation_messages_has_column(conn, "search_aux"):
        # Guard 1: already absent (fresh install, or a prior 016 run). The
        # dispatcher central-stamps on this clean return.
        return
    sqlite_version = tuple(
        int(p) for p in sqlite3.sqlite_version.split(".")[:3]
    )
    if sqlite_version < (3, 35, 0):
        # Guard 2: no DROP COLUMN on this build. Skip-as-applied (stamp on the
        # clean return) — the dead column stays, harmless.
        return
    try:
        split_pending = conn.execute(
            "SELECT 1 FROM cache_meta "
            "WHERE key='conversation_search_split_pending'"
        ).fetchone() is not None
    except sqlite3.OperationalError:
        # No cache_meta table (a bare / path-less connection) -> no pending
        # flag to honor; the legacy-aux probe below still guards the topology.
        split_pending = False
    if split_pending or _legacy_aux_fts_present(conn):
        # Guard 3: the search split is not yet consumed — the legacy aux FTS
        # may still reference search_aux, so DROP COLUMN would fail. DEFER; the
        # next sync's _consume_search_split clears the flag + drops the aux
        # shape, and a later open then drops the column.
        raise MigrationGateNotMet(
            "search_aux drop deferred: migration-010 search split not yet "
            "consumed (pending flag or legacy conversation_fts_aux still present)"
        )
    conn.execute(
        "ALTER TABLE conversation_messages DROP COLUMN search_aux")
    conn.commit()


@cache_migration("017_arm_nested_agent_reingest")
def _017_arm_nested_agent_reingest(conn: sqlite3.Connection) -> None:
    """Flag-only re-ingest so existing nested-subagent (grandchild) results whose
    ``agentId:`` trailer landed PAST the 16 KB ``_TOOL_RESULT_CAP`` clip re-link
    on existing history (#217 S1 / U6). The parser now stamps a structured
    ``block["agent_id"]`` (+ usage) at INGEST — over the FULL raw, before the clip
    — so the offset-0 re-parse re-derives the link with zero new consumption code
    (the kernel's existing ``b.pop("agent_id")`` consumer picks it up). Until
    consumed, old rows fall back to the read-time regex over the (clipped) text —
    today's behavior, no worse.

    Sets the DISTINCT ``conversation_reingest_nested_agent_pending`` flag (NOT the
    shared ``conversation_reingest_pending``, which also gates migration 005's
    read-time human-fallback in the query kernel — re-arming it could misclassify
    a genuine human prompt during the pre-reingest window). Consumption rides the
    #179 RESUMABLE per-file reingest (``_resumable_reingest_conversation_messages``)
    — the flag is wired into ``_TARGETED_DECLINE_FLAGS`` + ``_REINGEST_FLAG_KEYS``
    + the resumable-reingest flag SELECT + the two cleanup DELETE lists in
    ``_cctally_cache.py`` (all five sites; missing one either never triggers or
    re-arms forever). Central stamp via the dispatcher (#140); a fresh install
    stamps it WITHOUT running (empty table -> the flag, if ever set, is a harmless
    no-op). Mirrors 014/009/007."""
    _set_cache_meta(conn, "conversation_reingest_nested_agent_pending", "1")
    conn.commit()


@cache_migration("018_create_conversation_title_fts")
def _018_create_conversation_title_fts(conn: sqlite3.Connection) -> None:
    """#217 S2 / E7: arm the external-content title FTS over
    ``conversation_ai_titles`` so AI titles are findable via ``kind=title``.

    Flag-only arm. The ``conversation_title_fts`` virtual table + its
    conv_title_fts_ai/ad/au sync triggers are created by ``_apply_cache_schema``
    when the version gate opens (this migration bumps the head for existing
    installs) inside the SAME FTS5-available
    envelope as the message FTS (P1-6) — so on a no-FTS5 build the table+triggers
    are simply absent and a title upsert never rolls back the ingest. This handler
    does NO DDL (mirrors 012's flag-only pattern): it just arms the DISTINCT
    ``conversation_title_fts_backfill_pending`` flag (the "distinct reingest flag
    per enrichment" rule — its own flag, never the shared one) so the next
    flock-held full sync runs ``_consume_title_fts`` (an FTS5 ``'rebuild'``, P1-7)
    to populate the index from existing history.

    The flag joins ``_TARGETED_DECLINE_FLAGS`` ONLY — NEVER ``_REINGEST_FLAG_KEYS``
    (P1-2): that set means "run ``_resumable_reingest_conversation_messages``" (a
    full message delete/reinsert + rowid churn) which a title-FTS backfill must
    not trigger; the title index is external-content over conversation_ai_titles
    and a ``'rebuild'`` repopulates it without touching conversation_messages.

    No data work here -> the dispatcher's central stamp (#140) marks a complete
    handler; a fresh install stamps WITHOUT a populated history (its incremental
    walk fills the title FTS via the AI trigger as titles ingest, and the consumed
    backfill 'rebuild' no-ops). Mirrors 012's flag-only arm."""
    _set_cache_meta(conn, "conversation_title_fts_backfill_pending", "1")
    conn.commit()


@cache_migration("019_create_conversation_file_touches")
def _019_create_conversation_file_touches(conn: sqlite3.Connection) -> None:
    """#217 S2 / I-3: arm the file-path search axis backfill so existing history's
    WRITE-class file touches (Edit/MultiEdit/Write/NotebookEdit) are searchable via
    ``kind=files``.

    Flag-only arm (mirrors 018's pattern). The ``conversation_file_touches`` table
    + its ``COLLATE NOCASE`` path index (``idx_file_touches_path``) are created by
    ``_apply_cache_schema`` when the version gate opens (this migration bumps
    the head for existing installs) — and
    CRITICALLY before the FTS5 ``legacy_present`` early-return, since the table is
    plain and has NO dependency on the FTS shape (so a legacy-shape upgrade still
    gets it). The NOCASE collation is what lets the kind=files PREFIX search ride
    the index (default LIKE is case-insensitive; a BINARY index can't serve it —
    review Important #1). This handler does NO DDL: it just
    arms the DISTINCT ``conversation_reingest_file_touches_pending`` flag (the
    "distinct reingest flag per enrichment" rule — its own flag, never the shared
    one) so the next flock-held full sync runs ``_consume_file_touches`` to derive
    touches from existing ``blocks_json`` history.

    The flag joins ``_TARGETED_DECLINE_FLAGS`` ONLY — NEVER ``_REINGEST_FLAG_KEYS``
    (P1-2): that set means "run ``_resumable_reingest_conversation_messages``" (a
    full message delete/reinsert + rowid churn) which a file-touches backfill must
    not trigger; the backfill derives from the already-present ``blocks_json`` and
    INSERT-OR-IGNOREs into a separate table without touching conversation_messages.

    No data work here -> the dispatcher's central stamp (#140) marks a complete
    handler; a fresh install stamps WITHOUT a populated history (its incremental
    walk fills touches per ingested tick via _fill_file_touches, and the consumed
    backfill no-ops). Mirrors 018's flag-only arm."""
    _set_cache_meta(conn, "conversation_reingest_file_touches_pending", "1")
    conn.commit()


@cache_migration("020_session_entries_physical_unique")
def _020_session_entries_physical_unique(conn: sqlite3.Connection) -> None:
    """#279 S3 F3: dedup historical (source_path, line_offset) duplicates
    (keep-first-id) and ensure the physical-key UNIQUE backstop index exists.

    Duplicated physical keys are strictly ingest-bug artifacts (spec §4: correct
    offset bookkeeping cannot produce them) with no principled winner; MIN(id)
    keeps the first-ingested row, matching the pre-bug state. cache.db is
    re-derivable — `cache-sync --rebuild` remains the escape hatch. Mirrors
    cache 001's global-flock-then-BEGIN-IMMEDIATE pattern (#105): mutual
    exclusion with a mid-walk sync_cache. Production dispatchers already hold
    that flock; direct handler calls acquire it here and defer via
    MigrationGateNotMet on contention.

    Fresh installs never run this handler: the dispatcher stamps it WITHOUT
    running (the fresh-install branch), and `_apply_cache_schema` already created
    the index on the fresh DB. NO self-stamp — the dispatcher central-stamps on a
    clean return (#140). Run-twice safe: the DELETE is idempotent (no dupes left
    on a second run) and the index create is `IF NOT EXISTS`; safe on an empty
    table.
    """
    lock_path = (
        None
        if _CACHE_DISPATCH_WRITER_LOCK_HELD.get()
        else _cache_db_lock_path_for_conn(conn)
    )
    lock_fh = None
    if lock_path is not None:
        lock_fh = open(lock_path, "w")
        try:
            fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            lock_fh.close()
            raise MigrationGateNotMet(
                "cache.db.lock held by a concurrent sync_cache; deferring "
                "cache 020 physical-unique dedup (#279 S3)"
            )
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                "DELETE FROM session_entries WHERE id NOT IN ("
                "SELECT MIN(id) FROM session_entries "
                "GROUP BY source_path, line_offset)")
            conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_entries_physical "
                "ON session_entries(source_path, line_offset)")
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    finally:
        if lock_fh is not None:
            try:
                fcntl.flock(lock_fh, fcntl.LOCK_UN)
            except OSError:
                pass
            lock_fh.close()


@cache_migration("021_index_conversation_messages_cwd")
def _021_index_conversation_messages_cwd(conn: sqlite3.Connection) -> None:
    """#289: partial covering index on conversation_messages(cwd) to collapse the
    full-table `SELECT DISTINCT cwd` scan in build_anon_plan_for_db (~20s cold on
    a 5.5 GB cache) into an index-only search.

    Fresh installs never run this handler: the dispatcher stamps it WITHOUT
    running (the fresh-install branch), and `_apply_cache_schema` already created
    the index on the fresh DB. NO self-stamp — the dispatcher central-stamps on a
    clean return (#140). Run-twice safe: CREATE INDEX is IF NOT EXISTS. cache.db
    is re-derivable — `cache-sync --rebuild` is the escape hatch.

    No flock/BEGIN IMMEDIATE (unlike 020): a single CREATE INDEX IF NOT EXISTS is
    atomic and touches no rows, so it needs no mutual-exclusion scaffolding.
    """
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_conversation_messages_cwd "
        "ON conversation_messages(cwd) WHERE cwd IS NOT NULL AND cwd != ''"
    )


@cache_migration("022_index_conversation_messages_model")
def _022_index_conversation_messages_model(conn: sqlite3.Connection) -> None:
    """#301: partial covering index on conversation_messages(model, session_id) to
    collapse the full-table `SELECT DISTINCT ... model` walks in
    list_conversation_facets and _model_clause (~22s cold on a 5.5 GB cache) into
    index-only walks/seeks.

    Fresh installs never run this handler: the dispatcher stamps it WITHOUT running
    (the fresh-install branch), and `_apply_cache_schema` already created the index
    on the fresh DB. NO self-stamp — the dispatcher central-stamps on a clean return
    (#140). Run-twice safe: CREATE INDEX is IF NOT EXISTS. cache.db is re-derivable —
    `cache-sync --rebuild` is the escape hatch.

    No flock/BEGIN IMMEDIATE (like 021): a single CREATE INDEX IF NOT EXISTS performs
    no row mutations (it reads the table once to build the index but modifies no
    rows), so it needs no mutual-exclusion scaffolding.
    """
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_conversation_messages_model_session "
        "ON conversation_messages(model, session_id) "
        "WHERE model IS NOT NULL AND model != ''"
    )


@cache_migration("023_conversation_sessions_enrichment_columns")
def _023_conversation_sessions_enrichment_columns(conn: sqlite3.Connection) -> None:
    """Flag-only arm for the #302 browse-rail enrichment columns (git_branch,
    models_json, title). The columns themselves are added by _apply_cache_schema's
    CREATE TABLE + add_column_if_missing (the repo's column-addition rule, NOT an
    ALTER here); this migration only arms the SHARED
    conversation_sessions_backfill_pending flag so the next sync_cache full
    recompute fills the new (empty) columns via the augmented
    _fill_conversation_sessions_filter_columns. Central stamp via the dispatcher
    (#140); the handler does NOT self-stamp.

    A fresh install gets the columns from _apply_cache_schema's CREATE TABLE and
    stamps 023 WITHOUT running this handler; its empty rollup needs no backfill
    (the incremental DELETE+INSERT re-derive fills all columns in lockstep).
    Mirrors 013/015."""
    _set_cache_meta(conn, "conversation_sessions_backfill_pending", "1")
    conn.commit()


@cache_migration("024_codex_fused_ingest_rebuild")
def _024_codex_fused_ingest_rebuild(conn: sqlite3.Connection) -> None:
    """Arm the guarded byte-zero Codex replay for #294 S1's fused reingest.

    Originally this migration cleared the Codex accounting, file, quota,
    thread, event and root families directly, because pre-S1 rows lack
    provider-root identity, qualified conversation linkage, quota observations
    and physical event payloads, none of which the cache can recover on its
    own. The next Codex sync then rederived them from the rollouts.

    Since #983 that repair is the guarded byte-zero replay ``sync_codex_cache``
    performs: this handler arms ``CODEX_REPLAY_FROM_ZERO_KEY`` through
    ``arm_codex_replay_from_zero`` and nothing else, and the sync ORs the
    marker into its own ``rebuild``. (Over a replay heal record left by the
    #982 executor the helper also marks that record for a fresh clear, so a
    refill in progress cannot swallow the re-arm.) The clear then
    runs under the cache writer flocks after the #416 D1 identity snapshot
    (which also resolves pre-S1 NULL-root cursors to their configured root),
    the #485 root-evidence partition and the #968 compressed preflight. On a
    Python without a zstd decoder that preflight refuses and keeps every
    retained row and the marker, a recoverable state the next sync with a
    decoder replays. Clearing here instead destroyed retained compressed-only
    history and emptied the D1 snapshot.

    No provider flock, no DML on a Codex family, no sequence bump and no
    certificate change: one ``cache_meta`` row is all it writes, so a mid-walk
    sync has nothing to interleave with. Idempotent: re-running rewrites the
    same marker. NO self-stamp — the dispatcher central-stamps on a clean
    return (#140).
    """
    import _cctally_cache

    _cctally_cache.arm_codex_replay_from_zero(conn)
    conn.commit()


@cache_migration("025_codex_conversation_normalization")
def _025_codex_conversation_normalization(conn: sqlite3.Connection) -> None:
    """Derive S6 normalized conversation state for caches whose Codex events were
    ingested before S6 (#294 S6, §3.5).

    Clears the three derived tables (codex_conversation_messages,
    codex_conversation_file_touches, codex_conversation_rollups) via the §3.4
    storm-free full-clear helper, then replays the pure normalization kernel over
    the stored ``codex_conversation_events`` per file in
    ``(source_path ASC, line_offset ASC)`` order — rebuilding session_meta /
    turn_context sticky state as it goes. The physical event log and Codex
    accounting/thread/quota rows are the replay SOURCE and are never touched.

    The cache dispatcher holds maintenance + global writer exclusion; this
    handler then takes ``cache.db.codex.lock`` with the same
    fcntl-then-``BEGIN IMMEDIATE`` order as ``sync_codex_cache``, raising
    ``MigrationGateNotMet`` on contention (defer, never partially normalize)
    from both the ordinary and eager cache dispatch paths. Deterministic replay
    order + the non-AUTOINCREMENT ``id`` rowid alias + the storm-free full-clear
    make a re-run (handler success, crash before the central stamp)
    byte-idempotent INCLUDING the FTS shadow tables. Never self-stamps; the
    dispatcher owns ``schema_migrations`` and ``user_version``.
    """
    held = _acquire_cache_db_codex_provider_flock(
        conn, migration="025 conversation normalization (#294 S6)"
    )
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            # Full clear of only the DERIVED normalized tables (the event log
            # remains as the replay source), then re-derive from it.
            _codex_conversation_fts_full_clear(conn)
            import _cctally_cache
            _cctally_cache._replay_codex_normalization(
                conn, advance_render_revision=False,
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    finally:
        _release_cache_db_writer_flocks(held)


@cache_migration("026_codex_conversation_key_backfill")
def _026_codex_conversation_key_backfill(conn: sqlite3.Connection) -> None:
    """Arm the guarded byte-zero Codex replay for missing conversation keys (#312).

    Historical accounting rows predate the source-derived conversation-key
    enrichment, and the cache cannot truthfully recover those keys on its own.
    Originally this migration cleared every Codex-derived family itself so the
    next Codex sync replayed the retained rollouts from byte zero.

    Since #983 that repair is the guarded byte-zero replay ``sync_codex_cache``
    performs: this handler only arms ``CODEX_REPLAY_FROM_ZERO_KEY`` (through
    ``arm_codex_replay_from_zero``, like every arming site), and the
    sync's rebuild path clears and replays behind the #416 D1 identity
    snapshot, the #485 root-evidence partition and the #968 compressed
    preflight. Without a zstd decoder the preflight refuses and the retained
    rows stay (recoverable once a decoder exists) instead of being cleared out
    of band.

    No provider flock, no row change, no sequence bump, no certificate change.
    Idempotent: re-running rewrites the same marker. NO self-stamp — the
    dispatcher central-stamps on a clean return (#140).
    """
    import _cctally_cache

    _cctally_cache.arm_codex_replay_from_zero(conn)
    conn.commit()


@cache_migration("027_codex_fork_preamble_rebuild")
def _027_codex_fork_preamble_rebuild(conn: sqlite3.Connection) -> None:
    """Arm the guarded byte-zero Codex replay that drops copied fork-preamble
    accounting.

    Forked/subagent JSONL can retain parent ``token_count`` records before the
    child's first model-bearing ``turn_context``. Older ingest projected those
    copied records into ``codex_session_entries`` as ``model='unknown'``,
    double counting usage already present in the parent rollout. Originally
    this migration cleared every re-derivable Codex family itself so the
    corrected fused parser replayed the source from byte zero.

    Since #983 that repair is the guarded byte-zero replay ``sync_codex_cache``
    performs: this handler only arms ``CODEX_REPLAY_FROM_ZERO_KEY`` (through
    ``arm_codex_replay_from_zero``, like every arming site), and the
    sync's rebuild path clears and replays behind the identity snapshot, the
    root-evidence partition and the compressed preflight. Until it runs the
    copied rows remain what the previous binary showed; without a zstd decoder
    the state is kept and recoverable rather than cleared.

    No provider flock, no row change, no sequence bump, no certificate change.
    Idempotent: re-running rewrites the same marker. NO self-stamp — the
    dispatcher central-stamps on a clean return (#140).
    """
    import _cctally_cache

    _cctally_cache.arm_codex_replay_from_zero(conn)
    conn.commit()


#: Pages 028 returns per committed transaction when it reclaims the dropped
#: transcript store. The chunk bounds each transaction's WAL growth at roughly,
#: but more than, one SQLite WAL auto-checkpoint (1000 frames): each moved page
#: also writes its pointer-map page, its parent and the header page.
_028_VACUUM_CHUNK_PAGES = 1000


@cache_migration("028_split_conversation_store")
def _028_split_conversation_store(conn: sqlite3.Connection) -> None:
    """Move the re-derivable transcript corpus out of cache.db (#320).

    The upgrade deliberately does not copy gigabytes of prose/events. It creates
    the independent current-schema store, arms provider-local byte-zero replay,
    then drops the legacy transcript tables from the hot cache. Compact Codex
    thread metadata stays in cache.db because accounting/project attribution
    joins it directly. The dispatcher already holds cache maintenance exclusive
    + the global writer flock; this handler takes the remaining conversation
    maintenance and provider flocks in total lock order.
    """
    core = _cctally_core
    lock_paths = (
        core.CONVERSATIONS_LOCK_MAINTENANCE_PATH,
        core.CACHE_LOCK_CODEX_PATH,
        core.CONVERSATIONS_LOCK_PATH,
        core.CONVERSATIONS_LOCK_CODEX_PATH,
    )
    held = []
    try:
        core.APP_DIR.mkdir(parents=True, exist_ok=True)
        for path in lock_paths:
            fh = open(path, "w")
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                fh.close()
                raise MigrationGateNotMet(
                    "cache/conversation sync lock held; deferring cache 028 split"
                )
            held.append(fh)

        conv = sqlite3.connect(core.CONVERSATIONS_DB_PATH)
        try:
            conv.execute("PRAGMA auto_vacuum=INCREMENTAL")
            conv.execute("PRAGMA journal_mode=WAL")
            # #1094: a writable conversations connection carries the FTS
            # write guard (its schema apply can run a direct FTS command).
            _fts_integrity.install_conversation_fts_guard(conv)
            _apply_conversations_schema(conv)
            _set_cache_meta(conv, "conversation_rebuild_claude_pending", "1")
            _set_cache_meta(conv, "conversation_rebuild_codex_pending", "1")
            conv.commit()
        finally:
            conv.close()

        conn.execute("BEGIN IMMEDIATE")
        try:
            # Preserve exact model-scoped quota-pool identity before discarding
            # the legacy physical event corpus. The correlated lookup is the
            # same nearest-prior context rule the quota reader used pre-split.
            if conn.execute(
                "SELECT 1 FROM sqlite_master "
                "WHERE type='table' AND name='codex_conversation_events'"
            ).fetchone() is not None:
                model_lookup = (
                    " SELECT json_extract(e.payload_json, '$.payload.model')"
                    " FROM codex_conversation_events AS e"
                    " WHERE e.source_path=q.source_path"
                    "   AND e.line_offset<=q.line_offset"
                    "   AND e.record_type IN ('turn_context','session_meta')"
                    "   AND json_valid(e.payload_json)"
                    "   AND json_type(e.payload_json, '$.payload.model')='text'"
                    " ORDER BY e.line_offset DESC LIMIT 1"
                )
                changed = conn.execute(
                    "UPDATE quota_window_snapshots AS q SET observed_model=("
                    + model_lookup + ")"
                    " WHERE q.source='codex' AND q.observed_model IS NULL"
                    " AND (" + model_lookup + ") IS NOT NULL"
                )
                if changed.rowcount:
                    # #457: migration DML changes the same physical quota
                    # inputs as ordinary ingest, so invalidate every consumer
                    # in this transaction.  The IS NOT NULL guard keeps a
                    # markerless retry byte-idempotent, including this token.
                    import _cctally_cache
                    _cctally_cache._bump_codex_physical_mutation_seq(conn)
            for drop in (
                "DROP TRIGGER IF EXISTS conv_fts_ai",
                "DROP TRIGGER IF EXISTS conv_fts_ad",
                "DROP TRIGGER IF EXISTS conv_fts_au",
                "DROP TRIGGER IF EXISTS conv_fts_aux_ai",
                "DROP TRIGGER IF EXISTS conv_fts_aux_ad",
                "DROP TRIGGER IF EXISTS conv_fts_aux_au",
                "DROP TRIGGER IF EXISTS conv_title_fts_ai",
                "DROP TRIGGER IF EXISTS conv_title_fts_ad",
                "DROP TRIGGER IF EXISTS conv_title_fts_au",
                "DROP TRIGGER IF EXISTS codex_conv_fts_ai",
                "DROP TRIGGER IF EXISTS codex_conv_fts_ad",
                "DROP TRIGGER IF EXISTS codex_conv_fts_au",
                "DROP TABLE IF EXISTS conversation_fts_aux",
                "DROP TABLE IF EXISTS conversation_fts",
                "DROP TABLE IF EXISTS conversation_title_fts",
                "DROP TABLE IF EXISTS codex_conversation_fts",
                "DROP TABLE IF EXISTS conversation_file_touches",
                "DROP TABLE IF EXISTS conversation_sessions",
                "DROP TABLE IF EXISTS conversation_ai_titles",
                "DROP TABLE IF EXISTS conversation_messages",
                "DROP TABLE IF EXISTS codex_conversation_file_touches",
                "DROP TABLE IF EXISTS codex_conversation_rollups",
                "DROP TABLE IF EXISTS codex_conversation_messages",
                "DROP TABLE IF EXISTS codex_conversation_events",
            ):
                conn.execute(drop)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        try:
            if conn.execute("PRAGMA auto_vacuum").fetchone()[0] == 2:
                # Return the dropped tables' pages one page per statement. A
                # bare `PRAGMA incremental_vacuum` returns no columns, and
                # CPython 3.11's cursor steps such a statement exactly once,
                # fetchall() or not, so it frees ONE page (#998). A statement
                # capped at one page is complete after that first step on every
                # Python (the `_run_incremental_vacuum_chunk` pattern). Each
                # chunk commits so WAL auto-checkpoints run between chunks, and
                # the loop stops when a chunk frees nothing, so it is bounded.
                remaining = conn.execute("PRAGMA freelist_count").fetchone()[0]
                while remaining:
                    # Any failure inside a chunk, including a non-database
                    # error or an interrupt, rolls that chunk back before it
                    # propagates, so no write transaction outlives the
                    # conversation locks released below.
                    try:
                        conn.execute("BEGIN IMMEDIATE")
                        for _ in range(min(remaining, _028_VACUUM_CHUNK_PAGES)):
                            conn.execute("PRAGMA incremental_vacuum(1)").fetchall()
                        conn.commit()
                    except BaseException:
                        try:
                            conn.rollback()
                        except sqlite3.Error:
                            pass
                        raise
                    left = conn.execute("PRAGMA freelist_count").fetchone()[0]
                    if left >= remaining:
                        break
                    remaining = left
        except sqlite3.DatabaseError:
            # Intentional: the reclaim is best effort. Raising here would leave
            # 028 unapplied, and its next run would re-arm both conversation
            # store rebuild-from-scratch flags; free pages left behind are
            # harmless and `db vacuum` returns them. The guarded rollback keeps
            # a failing rollback from turning that into a handler failure.
            try:
                conn.rollback()
            except sqlite3.Error:
                pass
    finally:
        for fh in reversed(held):
            try:
                fcntl.flock(fh, fcntl.LOCK_UN)
            except OSError:
                pass
            fh.close()


@cache_migration("029_backfill_claude_account")
def _029_backfill_claude_account(conn: sqlite3.Connection) -> None:
    """Backfill Claude ``session_entries`` / ``session_files`` ``account_key``
    from the cutover op's recorded account (#341, spec §2 cache.db).

    The ``account_key`` columns themselves are added by ``_apply_cache_schema``
    (CREATE-time + ``add_column_if_missing`` — the repo's column-addition rule),
    so they are present in BOTH pre and post; this migration bumps the cache head
    so an existing install re-runs that schema apply AND performs the one-time
    Claude row backfill. It reads ONLY the journal cutover op (``never re-reads
    auth`` — spec §2 epoch transition): Claude legacy rows attribute to the op's
    recorded account; Codex rows stay NULL (Q2). ``NULL ≡ unattributed`` on the
    read path, so a single-account / no-identity install is byte-stable.

    Ordering: the cutover op is appended by the stats epoch transition, which may
    run AFTER this cache open. So when the op is ABSENT but legacy Claude rows
    exist, DEFER (``MigrationGateNotMet``) — the op appears on a later open and
    this backfill runs then. An op recording the ``unattributed`` sentinel is a
    resolved (not pending) outcome → no-op (leave NULL). Idempotent: only touches
    ``account_key IS NULL`` rows. Central stamp via the dispatcher (#140); the
    handler does NOT self-stamp.

    #944 spec 5.6: a row linked to a durable Claude cost decision (a decided
    NULL included) is never overwritten, whatever the skip/unskip order. A
    store without the attribution schema (a direct call on a historical
    ``pre.sqlite``) has no links, so the predicate is omitted there.
    """
    import _cctally_journal as _jr
    import _lib_accounts as _acc

    unlinked = (" AND attribution_decision_key IS NULL"
                if claude_attribution_schema_present(conn) else "")
    op_value = _accounts_cutover_value_or_defer("Claude account backfill")
    if op_value is None:
        # Cutover hasn't appended its op yet. Defer only if there is legacy Claude
        # history to attribute; a fresh install (no such rows) proceeds as a no-op.
        pending = conn.execute(
            "SELECT 1 FROM session_entries WHERE account_key IS NULL"
            + unlinked + " LIMIT 1"
        ).fetchone()
        if pending is not None:
            raise MigrationGateNotMet(
                "accounts cutover op not yet appended; deferring Claude account "
                "backfill until the epoch transition records it"
            )
        return
    if op_value == _acc.UNATTRIBUTED:
        return  # resolved unattributed — leave NULL (== unattributed)
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(
            "UPDATE session_entries SET account_key=? WHERE account_key IS NULL"
            + unlinked,
            (op_value,),
        )
        conn.execute(
            "UPDATE session_files SET account_key=? WHERE account_key IS NULL",
            (op_value,),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise


@cache_migration("030_session_entries_cache_creation_split")
def _030_session_entries_cache_creation_split(conn: sqlite3.Connection) -> None:
    """#195: arm a one-time cost-side re-walk so existing session_entries rows
    gain their cache-write TTL split.

    The columns themselves arrive via add_column_if_missing (the column-addition
    pattern); this migration exists only to arm the WALK. Note the lever: the
    six _REINGEST_FLAG_KEYS drive _resumable_reingest_conversation_messages,
    which re-walks conversation_messages and never touches session_entries. The
    COST store's re-walk lever is the per-file cursor reset below: invalidating
    ``size_bytes``/``last_byte_offset`` makes every file fail the
    ``size == prev_size`` early-exit and take the ``size > prev_size`` branch
    with ``start_offset = prev_offset == 0``, i.e. a full re-ingest from offset 0
    WITHOUT tripping the truncation escalation (which would wipe).

    Why ``-1`` and not ``0`` for the invalidated cursor
    --------------------------------------------------
    ``session_files.size_bytes`` is overloaded: it is the delta-resume cursor
    AND the "this path had ingested bytes" bit that BOTH orphan gates read —
    ``_prune_orphaned_cache_entries`` (``if sz and p not in on_disk``) and
    ``sync_cache``'s detect-only leg (``if size_bytes and p not in
    on_disk_paths``). A path no longer on disk is never revisited by the
    re-walk, so a blanket ``size_bytes = 0`` would pin that bit to false
    FOREVER and silently turn ``cache-sync --prune-orphans`` and the dashboard
    self-heal into no-ops for every orphan that predated the upgrade. (The
    truncation escalation in ``sync_cache`` may zero it because it DELETEs
    ``session_entries`` first, so there is no orphaned accounting left to
    reclaim; 030 deliberately preserves every row, so it may not.)

    ``-1`` satisfies both roles at once: it is never equal to a real
    ``st_size`` (so the early-exit misses), it is always LESS than one (so the
    truncation branch cannot fire), and it is truthy in Python (so both orphan
    gates still see the evidence). The ``CASE`` guard keeps genuine
    ``size_bytes = 0`` rows at 0 — a never-ingested row holds no
    ``session_entries``, so its absence from disk leaves no orphan, and
    fixtures seed exactly such rows to stay out of the orphan set. The next
    successful ingest of a surviving file overwrites the sentinel with its real
    size, so it is transient for everything still on disk. #916 added a third
    reader: ``sync_cache``'s per-file UPSERT selection treats a negative
    ``size_bytes`` as a file still owed its re-walk and replays it with the
    chained-conflict variant even after the flag below has retired (a pre-030
    orphan whose transcript reappears). Only these three readers exist; grep
    ``session_files`` before adding a fourth.

    Unlike the truncation path this does NOT wipe session_entries: rows are
    preserved and UPSERTed in place, which is why sync_cache must use the
    chained-conflict SQL variant while the walk is armed (see
    SESSION_ENTRY_UPSERT_SQL_REWALK).

    Why a DEDICATED flag rather than deleting ``claude_ingest_walk_complete``
    (the spec's explicitly-designated open design point, resolved here on
    measured evidence):

    * That marker is not the re-walk mechanism — the cursor reset above is. The
      truncation path deletes it because it WIPES the cache; this migration does
      not wipe, so there is nothing to invalidate.
    * The marker is the input to ``_gate_001_post_ingest_completed``, whose
      protective concern is a HALF-POPULATED ``session_entries`` causing the
      stats recomputes to zero out real dollars (spec D5). 030 preserves every
      row, so that hazard does not exist; clearing the marker would defer stats
      migrations 008/009/010 for a reason that is not real. Measured: deleting
      it failed 60 tests across 12 modules with ``MigrationGateNotMet``.
    * A dedicated flag is strictly TIGHTER as the ``rewalk_armed`` predicate.
      Marker-absence is also true on a fresh cache, after truncation, after
      orphan invalidation and after any unclean walk — all cases where the
      chained clause is unnecessary (rows are wiped or absent, so no physical-key
      conflict is possible). Scoping the flag to this migration keeps migration
      020's deliberately LOUD duplicate-physical-key backstop intact on every
      other ingest path, which is the resolution the spec states it prefers.

    ``sync_cache`` clears the flag at the end of a non-targeted full walk that
    is clean on disk: the condition under which it (re)writes
    ``claude_ingest_walk_complete``, and also a #916 residual-only walk (clean
    on disk, its only defect orphan rows), which writes the
    ``claude_ingest_walk_orphan_residual`` token instead. The only files still
    owed the re-walk after a residual-only walk are absent orphans, and each
    one's own ``-1`` cursor selects the chained variant if it reappears.

    Idempotent: re-running re-arms a walk that is already correct. NO self-stamp
    — the dispatcher central-stamps on a clean return (#140); the handler commits
    its own work first, per the cache-migration contract.
    """
    conn.execute(
        "INSERT INTO cache_meta(key, value) VALUES(?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (CACHE_CREATION_SPLIT_REWALK_KEY, "1"),
    )
    conn.execute(
        "UPDATE session_files "
        "SET size_bytes = CASE WHEN size_bytes > 0 THEN -1 ELSE size_bytes END, "
        "    last_byte_offset = 0"
    )
    rotate_population(conn, "claude")   # #789 spec 5.5
    conn.commit()


@cache_migration("031_codex_file_account_map")
def _031_codex_file_account_map(conn: sqlite3.Connection) -> None:
    """#416 spec §3.2/§3.3: land the durable Codex attribution map on an
    existing install.

    The two tables (``codex_file_incarnations``, ``codex_file_accounts``) are
    created by the top-level executescript in the version-gated
    ``_apply_cache_schema`` — the repo's table-addition rule, and specifically
    BEFORE the FTS5
    ``legacy_present`` early-return so a legacy-shape cache still receives them.
    This migration exists because that schema apply is VERSION-GATED: a
    steady-state open compares ``PRAGMA user_version`` against
    ``len(_CACHE_MIGRATIONS)`` and skips the whole DDL pass when they match
    (``_cctally_store.schema_current``). Registering here bumps the head, so an
    already-current install re-runs the schema apply and gains the tables. Same
    mechanism migration 029 relies on, stated there in the same words.

    There is deliberately NO BACKFILL (spec D1: history that was never durably
    stamped becomes ``unattributed``; nothing is inferred — heuristic backfill
    cannot distinguish two accounts that share an email). The map starts empty
    and fills forward from ingest decisions plus journal replay.

    The idempotent DDL below is a defensive re-assert, not the primary creation
    path: it keeps the handler self-contained if ``_apply_cache_schema``'s
    ordering ever drifts, and it is what the per-migration golden exercises
    (the golden's ``pre.sqlite`` is a genuine 030-head install that predates
    both tables). Re-running is a no-op. NO self-stamp — the dispatcher
    central-stamps on a clean return (#140).
    """
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS codex_file_incarnations (
            file_identity  TEXT    NOT NULL PRIMARY KEY,
            incarnation    INTEGER NOT NULL,
            updated_at_utc TEXT
        );
        CREATE TABLE IF NOT EXISTS codex_file_accounts (
            file_identity  TEXT    NOT NULL,
            incarnation    INTEGER NOT NULL,
            from_offset    INTEGER NOT NULL,
            root_scope     TEXT    NOT NULL,
            account_key    TEXT,
            decided_at_utc TEXT    NOT NULL,
            PRIMARY KEY (file_identity, incarnation, from_offset)
        );
        CREATE INDEX IF NOT EXISTS idx_codex_file_accounts_root
            ON codex_file_accounts(root_scope);
        """
    )
    conn.commit()


@cache_migration("032_codex_canonical_reset_anchor")
def _032_codex_canonical_reset_anchor(conn: sqlite3.Connection) -> None:
    """#416 spec §4.1/§4.2: backfill the tolerance-anchored canonical reset onto
    existing Codex quota history.

    ``canonical_resets_at_utc`` itself is a plain column addition, so it lands
    through ``add_column_if_missing`` in ``_apply_cache_schema`` (the idempotent
    guard pattern — no marker, no version). This migration exists for the
    BACKFILL, which is a data-shape change and therefore does go through the
    framework, and it bumps the registry head so a steady-state install re-runs
    the version-gated schema apply and actually gains the column (the same
    mechanism 029 and 031 rely on).

    Ordering is ``(source_path, line_offset)`` — the order the rollout walk
    itself visits bytes in — so the anchors this backfill establishes are the
    same ones a later ``cache-sync --rebuild`` re-derives, rather than a
    different-but-also-deterministic set.

    Idempotent by construction: only rows whose anchor is still NULL are
    considered, and rows already carrying an anchor SEED the resolver, so a
    re-run cannot move an established anchor.
    """
    import _cctally_cache as cache_mod

    cols = {
        str(row[1]) for row in conn.execute(
            "PRAGMA table_info(quota_window_snapshots)")
    }
    if "canonical_resets_at_utc" not in cols:
        # An older schema apply did not reach the column add (a legacy-shape
        # cache whose FTS early-return fires first). Nothing to backfill; the
        # readers' raw-reset fallback keeps behaviour identical.
        return
    resolver = cache_mod.CodexResetAnchorResolver(conn)
    updates: list[tuple[str, int]] = []
    for row in conn.execute(
        "SELECT id, source_root_key, observed_slot, logical_limit_key, "
        "       window_minutes, resets_at_utc, source_path, line_offset "
        "  FROM quota_window_snapshots "
        " WHERE source = 'codex' AND canonical_resets_at_utc IS NULL "
        "   AND source_root_key IS NOT NULL AND observed_slot IS NOT NULL "
        " ORDER BY source_path, line_offset, id"
    ).fetchall():
        anchor = resolver.resolve(
            source_root_key=row[1], observed_slot=row[2],
            logical_limit_key=row[3], window_minutes=row[4],
            resets_at_utc=row[5],
            source_path=row[6], line_offset=row[7],
        )
        if anchor is not None:
            updates.append((anchor, int(row[0])))
    if updates:
        conn.executemany(
            "UPDATE quota_window_snapshots SET canonical_resets_at_utc = ? "
            "WHERE id = ?",
            updates,
        )
    conn.commit()


@cache_migration("033_codex_reset_anchor_component_closure")
def _033_codex_reset_anchor_component_closure(
    conn: sqlite3.Connection,
) -> None:
    """#425: converge migration-032 chain-of-neighbours splits.

    Migration 032 compared each raw reset only with established anchors. Real
    production history contains tolerance-connected chains whose endpoints are
    more than 600 seconds apart, leaving one physical window under multiple
    anchors. Rebuild the component closure over the complete population while
    retaining the deterministic first observation as the winning anchor.

    Raw ``resets_at_utc`` evidence is never rewritten. Re-running computes the
    same full-population mapping and therefore changes no rows.
    """
    import _cctally_cache as cache_mod
    import _lib_quota

    cols = {
        str(row[1]) for row in conn.execute(
            "PRAGMA table_info(quota_window_snapshots)")
    }
    if "canonical_resets_at_utc" not in cols:
        return

    groups: dict[tuple, _lib_quota.ResetAnchorComponents] = {}
    evidence: list[
        tuple[int, dt.datetime, _lib_quota.ResetAnchorComponents, str | None]
    ] = []
    for row in conn.execute(
        "SELECT id, source_root_key, observed_slot, logical_limit_key, "
        "       window_minutes, resets_at_utc, canonical_resets_at_utc, "
        "       source_path, line_offset "
        "  FROM quota_window_snapshots "
        " WHERE source = 'codex' "
        "   AND source_root_key IS NOT NULL AND observed_slot IS NOT NULL "
        " ORDER BY source_path, line_offset, id"
    ).fetchall():
        raw = cache_mod._parse_anchor_iso(row[5])
        if raw is None:
            continue
        group = cache_mod.CodexResetAnchorResolver.group_key(
            row[1], row[2], row[3], row[4])
        components = groups.setdefault(
            group, _lib_quota.ResetAnchorComponents())
        components.add(
            raw,
            order_key=(str(row[7]), int(row[8]), int(row[0])),
        )
        evidence.append((int(row[0]), raw, components, row[6]))

    updates: list[tuple[str, int]] = []
    for row_id, raw, components, stored in evidence:
        canonical = cache_mod._codex_anchor_iso(components.canonical(raw))
        if canonical != stored:
            updates.append((canonical, row_id))
    if updates:
        conn.executemany(
            "UPDATE quota_window_snapshots SET canonical_resets_at_utc = ? "
            "WHERE id = ?",
            updates,
        )
    conn.commit()


@cache_migration("034_codex_window_spend_adoption")
def _034_codex_window_spend_adoption(conn: sqlite3.Connection) -> None:
    """One-time window-scoped spend adoption over existing Codex history.

    Spec:
    ``docs/superpowers/specs/2026-07-30-codex-window-scoped-spend-adoption.md``.

    Ingest stamps every window forward from here, but rollout bytes that were
    already walked keep whatever per-file attribution decided for them — and for
    history predating the durable attribution map that is nothing at all (#416
    spec D1). A cycle's milestone ladder then renders ``$0.00`` for a crossing
    whose spend is real, because the crossing came from the folded observation
    axis and the dollars from the per-file axis. This handler runs the SAME pass
    ingest now runs, unbounded, so existing history converges in one pass.

    The whole decision lives in ``_lib_codex_account_adoption`` and the read/write
    in ``_cctally_cache.apply_codex_window_spend_adoption``; re-implementing the
    rule here would let the migration and ingest drift.

    Idempotent by construction: only rows whose ``account_key`` is ``NULL`` or
    empty are candidates, so a re-run over its own output writes nothing. NO
    self-stamp — the dispatcher central-stamps on a clean return (#140).

    Takes the Codex provider flock like handler 025: this writes a
    Codex-derived table, so a mid-walk ``sync_codex_cache`` must not interleave.
    On contention it DEFERS (``MigrationGateNotMet``) before touching any data —
    the safe side, and free here because that same sync runs the identical pass
    at its own end anyway.

    ``BEGIN IMMEDIATE`` before the read, like handler 025: the pass reads the
    folded window evidence and then writes back a plan derived from it, so it
    must hold the write lock for the whole read-then-write rather than upgrade
    part way through it.
    """
    import _cctally_cache as cache_mod

    held = _acquire_cache_db_codex_provider_flock(
        conn, migration="034 window spend adoption")
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            cache_mod.apply_codex_window_spend_adoption(conn)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    finally:
        _release_cache_db_writer_flocks(held)


@cache_migration("035_codex_thread_source_inference_replay")
def _035_codex_thread_source_inference_replay(conn: sqlite3.Connection) -> None:
    """Arm a byte-zero Codex replay so rollouts whose ``session_meta`` omits
    ``thread_source`` gain a conversation identity.

    Spec:
    ``docs/superpowers/specs/2026-07-30-codex-thread-source-inference-design.md``
    §4.3.

    The repair must re-read the rollout bytes: the retained events carry NULL
    conversation keys and the in-place normalization replay preserves them.

    Writes a marker ONLY, through ``arm_codex_replay_from_zero`` (which, over
    a #982 replay heal record, also marks that record for a fresh clear).
    ``sync_codex_cache`` consumes it and ORs it into its
    own ``rebuild``, which is what makes the rebuild path capture
    ``rebuild_known_identities`` BEFORE the clear. Clearing here instead would
    delete ``codex_session_files`` out of band, leaving the next ordinary sync
    with an empty snapshot — every re-read rollout would fall through to the
    live-``auth.json`` branch and pre-mechanism Codex spend would be
    re-attributed to whoever is authenticated now (#416 spec D1). Migrations
    024, 026 and 027 used to clear out of band exactly that way, and a store
    still below them reaches them on its next upgrade, so since #983 they arm
    this same marker instead of clearing.

    No provider flock: unlike handlers 025 and 034 this writes one
    ``cache_meta`` row and touches no Codex-derived table, so a concurrent
    ``sync_codex_cache`` has nothing to interleave with — and if one is mid-walk,
    arming the marker simply defers the replay to the following sync.

    Idempotent: re-running rewrites the same marker. NO self-stamp — the
    dispatcher central-stamps on a clean return (#140).
    """
    import _cctally_cache

    _cctally_cache.arm_codex_replay_from_zero(conn)
    conn.commit()


@cache_migration("036_codex_quota_window_identity_index")
def _036_codex_quota_window_identity_index(conn: sqlite3.Connection) -> None:
    """Public #5: land the Codex quota window-identity covering index.

    The index itself is created by ``_apply_cache_schema`` (the repo's
    index-addition rule). This migration exists because that schema apply is
    VERSION-GATED: a steady-state open compares ``PRAGMA user_version`` against
    ``len(_CACHE_MIGRATIONS)`` and skips the whole DDL pass when they match
    (``_cctally_store.schema_current``). Registering here bumps the head, so an
    already-current install re-runs the schema apply and gains the index. Same
    mechanism migrations 029/031/032 rely on.

    The idempotent DDL below is the handler's self-contained copy, and it is
    what the per-migration golden exercises (the golden's ``pre.sqlite`` is a
    genuine 035-head install that predates the index).

    The two columns the index reaches beyond the original table DDL —
    ``observed_model`` and ``canonical_resets_at_utc`` — are guarded rather than
    assumed: a legacy-shape cache whose FTS early-return fired before those
    ``add_column_if_missing`` calls would otherwise raise ``no such column``
    here and fail the migration. Only ``canonical_resets_at_utc`` is in the
    index, so that is the one probed.

    SUPERSEDED by 040. Measurement against a real-scale store disqualified this
    index on both counts it was meant to serve — it cannot seek the group
    filter's ``unixepoch(COALESCE(...))`` reset member, and it is not covering
    for the full-sweep load either — so 040 replaces it with an expression index
    and drops it. The handler is kept verbatim because an install that has not
    yet reached 040 still runs it, and its golden pins that behaviour; the end
    state after 040 is what matters.

    Re-running is a no-op. NO self-stamp — the dispatcher central-stamps on a
    clean return (#140).
    """
    cols = {
        str(row[1]) for row in conn.execute(
            "PRAGMA table_info(quota_window_snapshots)")
    }
    if "canonical_resets_at_utc" not in cols:
        return
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_qws_window_ident "
        "ON quota_window_snapshots("
        "  source, source_root_key, logical_limit_key, observed_slot,"
        "  window_minutes, resets_at_utc, canonical_resets_at_utc,"
        "  captured_at_utc, used_percent, id)"
    )
    conn.commit()


@cache_migration("037_codex_quota_change_ledger")
def _037_codex_quota_change_ledger(conn: sqlite3.Connection) -> None:
    """Public #5: land the Codex quota change ledger and its triggers.

    Same version-gate reason as 036: ``_apply_cache_schema`` creates both, but a
    steady-state open at the registry head skips that whole DDL pass, so an
    install that never re-runs it would silently keep mutating
    ``quota_window_snapshots`` with no ledger behind it — and the projector
    would then believe nothing had changed. Registering here bumps the head and
    forces the apply.

    Delegates to the same ``_apply_codex_quota_change_ledger`` production uses;
    re-implementing the DDL here would let the migration and the schema drift,
    and a drifted trigger is a silent-skip, not an error.

    The ledger deliberately starts EMPTY. It is a change log, not a snapshot of
    existing state — an install whose watermark has never been set has no
    consumed range, and the projector's first pass on a fresh watermark is a
    full sweep anyway.

    Re-running is a no-op (every statement is IF NOT EXISTS). NO self-stamp —
    the dispatcher central-stamps on a clean return (#140).
    """
    _apply_codex_quota_change_ledger(conn)
    conn.commit()


@cache_migration("038_codex_session_files_ingest_complete")
def _038_codex_session_files_ingest_complete(conn: sqlite3.Connection) -> None:
    """Public #5: land ``codex_session_files.ingest_complete``.

    The column itself is a plain addition, so it lands through
    ``add_column_if_missing`` in ``_apply_cache_schema`` (the idempotent guard
    pattern — no marker, no version). This migration exists to bump the registry
    head so a steady-state install re-runs the version-gated schema apply and
    actually gains it, the same mechanism 029/031/032/036 rely on.

    There is deliberately NO backfill. ``DEFAULT 1`` already reads every
    pre-existing row as complete, which is exactly today's behaviour: before
    the budgeted ingest exists, every committed file WAS scanned to its stored
    target. Writing 0 anywhere here would strand real history behind a resume
    that never happens.

    Re-running is a no-op. NO self-stamp — the dispatcher central-stamps on a
    clean return (#140).
    """
    add_column_if_missing(
        conn, "codex_session_files", "ingest_complete",
        "INTEGER NOT NULL DEFAULT 1")
    conn.commit()


# The read-time fallback ``load_codex_quota_observations`` used before public #5:
# the nearest preceding accounting model at or before the snapshot's byte offset,
# within the SAME rollout. Reproduced here VERBATIM — the backfill is only
# provably equivalent to the behaviour it replaces if it computes the identical
# expression, so this string is the contract, not a paraphrase of it.
_QUOTA_OBSERVED_MODEL_LOOKUP_SQL = """
        (SELECT entries.model FROM codex_session_entries AS entries
          WHERE entries.source_path = quota_window_snapshots.source_path
            AND entries.line_offset <= quota_window_snapshots.line_offset
          ORDER BY entries.line_offset DESC LIMIT 1)
"""

# The ``IS NOT NULL`` guard repeats the same expression rather than widening the
# UPDATE to every unstamped row. Without it a row the lookup cannot resolve is
# "updated" from NULL to NULL: the result is identical, but the UPDATE trigger
# fires on it, so the handler dirties a window it did not change AND stops being
# a true no-op on re-run — it would append fresh ledger entries on every
# markerless retry. Equivalent by construction: a row skipped by the guard is
# exactly a row the SET would have written NULL to.
_QUOTA_OBSERVED_MODEL_BACKFILL_SQL = f"""
    UPDATE quota_window_snapshots
       SET observed_model = {_QUOTA_OBSERVED_MODEL_LOOKUP_SQL}
     WHERE source = 'codex' AND observed_model IS NULL
       AND {_QUOTA_OBSERVED_MODEL_LOOKUP_SQL} IS NOT NULL
"""


def backfill_codex_quota_observed_model(conn: sqlite3.Connection) -> int:
    """Resolve unstamped ``quota_window_snapshots.observed_model`` in place.

    Returns the number of rows the resolution actually changed, so a caller can
    decide whether the Codex physical mutation sequence has to advance.

    Shared by cache migration 039 and by the tail of ``sync_codex_cache``. The
    migration alone is not sufficient, because the #373 Spark-pool guarantee
    then holds only where 039 ran and two supported paths skip it:
    ``cctally db skip 039_…``, and a fresh cache repopulated from the journal
    (a fresh install fast-stamps every migration handler without invoking it,
    and the journal cache leg re-materializes rows carrying whatever
    ``observed_model`` was journaled — NULL for anything captured before the
    column existed). Running it at the end of every Codex sync closes both:
    the statement only considers rows that are still NULL AND whose lookup
    resolves, so on a healthy store it is a near-no-op.

    Does NOT commit — the caller owns the transaction boundary.
    """
    quota_cols = {
        str(row[1]) for row in conn.execute(
            "PRAGMA table_info(quota_window_snapshots)")
    }
    if "observed_model" not in quota_cols:
        # A legacy-shape cache whose schema apply never reached the column.
        # Nothing to backfill; the reader's unscoped default is unchanged.
        return 0
    entry_cols = {
        str(row[1]) for row in conn.execute(
            "PRAGMA table_info(codex_session_entries)")
    }
    if not {"source_path", "line_offset", "model"} <= entry_cols:
        # No accounting corpus to resolve against — the fallback could not have
        # resolved anything either, so leaving every row NULL IS the equivalent
        # result.
        return 0
    return int(conn.execute(_QUOTA_OBSERVED_MODEL_BACKFILL_SQL).rowcount)


@cache_migration("039_codex_quota_observed_model_backfill")
def _039_codex_quota_observed_model_backfill(conn: sqlite3.Connection) -> None:
    """Public #5: make ``quota_window_snapshots`` the complete dependency set.

    The change ledger records mutations of ``quota_window_snapshots``, which is
    sufficient only if nothing outside that table can change how a window is
    interpreted. Until now something could: with a NULL ``observed_model`` the
    loader fell back to the nearest preceding ``codex_session_entries.model`` at
    or before the snapshot's ``line_offset``, so an accounting row arriving
    later could move a window into a different model pool with no quota-row
    mutation to observe.

    The dependency is ELIMINATED rather than ledgered — extending the triggers
    to a second table would grow the mechanism's surface for one legacy case.
    This backfill materializes exactly what the fallback resolved, ingest
    already stamps the same sticky model forward onto every quota row it emits,
    and the read-time COALESCE is removed in the same change.

    A row with no determinable model stays NULL and reads as unscoped — which
    is today's behaviour when both sources are NULL. Nothing is fabricated.

    Idempotent by construction: only rows whose ``observed_model`` is still NULL
    AND whose lookup actually resolves are considered, so a re-run over its own
    output writes nothing at all — not even a NULL-to-NULL update, which would
    fire the ledger trigger and dirty a window that never changed. Its real DML
    IS ledgered, which is that mechanism working as designed: a migration that
    rewrites this column no longer has to remember a ledger-specific
    announcement. The independent physical mutation token still advances for
    the dashboard/certificate consumers that consult it before reconciliation.

    The migration is the ONE-TIME leg. It is not the whole guarantee: `db skip`
    and a fresh journal-repopulated cache both bypass it, so ``sync_codex_cache``
    runs the same helper on every Codex sync.

    NO self-stamp — the dispatcher central-stamps on a clean return (#140).
    """
    changed = backfill_codex_quota_observed_model(conn)
    if changed:
        # #457: the ledger invalidates the incremental projector, while this
        # shared token independently invalidates certificate/coherence and
        # dashboard/TUI snapshot consumers.  Both move in this transaction.
        import _cctally_cache
        _cctally_cache._bump_codex_physical_mutation_seq(conn)
    conn.commit()


@cache_migration("040_codex_quota_physical_group_index")
def _040_codex_quota_physical_group_index(conn: sqlite3.Connection) -> None:
    """Public #5: seek the physical group, and stop paying for what does not.

    Creates ``idx_qws_physical_group`` and drops 036's
    ``idx_qws_window_ident``. The reasoning and the numbers live on
    ``_apply_codex_quota_group_index``, which this delegates to so the migration
    and the schema apply cannot drift; in short, an expression index over
    ``unixepoch(COALESCE(canonical_resets_at_utc, resets_at_utc))`` takes one
    group's load from 19.7ms to 0.60ms on a 211K-row store, and the index it
    replaces changed no query plan at all while charging ten columns of write
    cost per ingested observation.

    Same version-gate reason as 036/037/038: the schema apply that creates the
    index is skipped outright by a steady-state open, so registering here is
    what makes an already-current install pick it up.

    Re-running is a no-op (``IF NOT EXISTS`` / ``IF EXISTS``). NO self-stamp —
    the dispatcher central-stamps on a clean return (#140).
    """
    _apply_codex_quota_group_index(conn)
    conn.commit()


@cache_migration("041_codex_quota_unresolved_model_index")
def _041_codex_quota_unresolved_model_index(conn: sqlite3.Connection) -> None:
    """Public #5: stop rescanning 212K rows for six unresolved ones.

    Creates ``idx_qws_unresolved_model``. The reasoning and the numbers live on
    ``_apply_codex_quota_unresolved_model_index``, which this delegates to so
    the migration and the schema apply cannot drift.

    Same version-gate reason as 036/037/038/040: the schema apply that creates
    the index is skipped outright by a steady-state open, so registering here is
    what makes an already-current install pick it up.

    Re-running is a no-op (``IF NOT EXISTS``). NO self-stamp — the dispatcher
    central-stamps on a clean return (#140).
    """
    _apply_codex_quota_unresolved_model_index(conn)
    conn.commit()


@cache_migration("042_codex_entries_root_path_index")
def _042_codex_entries_root_path_index(conn: sqlite3.Connection) -> None:
    """#566: deliver the per-file alias join index to already-current stores.

    ``d1f14fad3`` added this index to ``_apply_cache_schema`` believing that
    path was unconditional. ``open_cache_db`` runs the schema apply only under
    ``if not schema_current:``, and ``schema_current`` is true when
    ``user_version`` equals ``len(_CACHE_MIGRATIONS)``. Every existing install
    was already at head, so the index reached new stores only, and a real
    install measured a ~90s snapshot build and a 167-184s publish period while
    running the release that contained the fix.

    Same version-gate reason as 036/037/038/040/041: registering here is what
    makes an already-current install pick it up.

    Re-running is a no-op (``IF NOT EXISTS``). NO self-stamp — the dispatcher
    central-stamps on a clean return (#140).
    """
    _apply_codex_entries_root_path_index(conn)
    conn.commit()


@cache_migration("043_codex_window_attributions")
def _043_codex_window_attributions(conn: sqlite3.Connection) -> None:
    """Deliver the #500 operator-attribution index to already-current stores.

    Spec:
    ``docs/superpowers/specs/2026-08-14-500-codex-window-attribution-design.md``
    §6.1.

    ``codex_window_attributions`` lives in the top-level executescript of the
    version-gated ``_apply_cache_schema``, and ``open_cache_db`` runs that
    script only when ``schema_current(conn, store)`` is false — i.e. when
    ``user_version`` differs from ``len(_CACHE_MIGRATIONS)``. Every existing
    install is already at head, so the DDL alone would reach new stores only.
    Registering here is what bumps the head and makes an existing install
    re-run the schema apply, exactly as 031/036/037/038/040/041/042 do.

    The handler then materializes the table from the journal, which is its only
    source. That is a from-zero ADDITIVE replay rather than the authoritative
    clear-then-replay ``cache-sync --rebuild`` uses: the table has just been
    created empty, so an additive pass materializes it completely, and a
    clear here would delete a covered family while a coverage certificate may
    still stand — the invariant
    ``_cctally_journal._assert_coverage_already_invalidated`` exists to refuse.

    Idempotent by construction: assertions insert on the op-id primary key with
    ``OR IGNORE`` and a retraction stamps only an assertion that is not already
    retracted, so a re-run over its own output writes nothing but the cursor.
    NO self-stamp — the dispatcher central-stamps on a clean return (#140).

    Takes the Codex provider flock like handlers 025 and 034: this writes a
    Codex-derived table, so a mid-walk ``sync_codex_cache`` must not interleave.
    On contention it DEFERS (``MigrationGateNotMet``) before touching any data,
    which is free here because that same sync rehydrates this table at its own
    start anyway.
    """
    import _cctally_cache as cache_mod

    # Defensive re-assert, not the primary creation path — the same shape
    # migration 031 carries and for the same reason: it keeps the handler
    # self-contained if `_apply_cache_schema`'s ordering ever drifts, and it is
    # what the per-migration golden exercises, whose `pre.sqlite` is a genuine
    # 042-head install that predates the table. Re-running is a no-op.
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS codex_window_attributions (
            op_id                   TEXT    PRIMARY KEY,
            account_key             TEXT    NOT NULL,
            source_root_key         TEXT    NOT NULL,
            logical_limit_key       TEXT    NOT NULL,
            observed_slot           TEXT    NOT NULL,
            window_minutes          INTEGER NOT NULL,
            raw_resets_at_utc       TEXT    NOT NULL,
            canonical_resets_at_utc TEXT,
            asserted_at_utc         TEXT    NOT NULL,
            retracted_by_op_id      TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_codex_window_attributions_root
            ON codex_window_attributions(source_root_key, window_minutes);
        """
    )
    held = _acquire_cache_db_codex_provider_flock(
        conn, migration="043 window attributions")
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            _applied, skipped = cache_mod.rehydrate_codex_window_attributions(
                conn, authoritative=False)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        # AFTER the commit, the rule `_report_file_account_conflicts` states:
        # the `except` above rolls back, so a line printed before it would
        # describe a skip on work that was undone (review finding F2).
        import _cctally_journal as journal_mod
        journal_mod._report_window_attribution_skips(skipped)
    finally:
        _release_cache_db_writer_flocks(held)


@cache_migration("044_codex_accounting_change_ledger")
def _044_codex_accounting_change_ledger(conn: sqlite3.Connection) -> None:
    """Deliver #582's dirty-path ledger to already-current cache stores.

    The steady-state schema apply is version-gated, so adding the table and
    triggers there alone would leave every 043-head installation without the
    mutation stream the dashboard requires.  The shared helper keeps fresh and
    upgraded stores byte-identical.  Existing accounting rows need no backfill:
    the first dashboard build is deliberately cold and subsequent mutations
    advance the new sequence.

    The DDL is idempotent and the dispatcher owns the applied marker.
    """
    _apply_codex_accounting_change_ledger(conn)
    conn.commit()


@cache_migration("045_conversation_render_revision_columns")
def _045_conversation_render_revision_columns(conn: sqlite3.Connection) -> None:
    """Deliver #682's two ``render_revision`` columns to an existing store.

    ``_apply_cache_schema`` already declares both columns with
    ``add_column_if_missing``, so a store created from scratch has them. That
    schema pass is VERSION-GATED though: ``open_cache_db`` runs it only when
    ``PRAGMA user_version`` differs from ``len(_CACHE_MIGRATIONS)``. #682
    shipped the two declarations with no companion migration, so the head never
    moved, an already-current store never re-ran the apply, and the columns
    reached new installs only. Registering here bumps the head, which is the
    same mechanism migrations 029, 031 and 044 rely on and is stated there in
    the same words.

    The consequence on an unmigrated store was total rather than partial:
    ``_recompute_conversation_sessions`` runs
    ``UPDATE conversation_sessions SET render_revision=?`` on every sync, that
    statement cannot be prepared against the old shape, and so every
    ``sync_cache`` failed with ``no such column: render_revision`` while the
    dashboard showed a permanent ``server sync error``.

    No backfill is needed. ``render_revision`` is a monotonic invalidation
    frontier whose whole purpose is to force re-assembly, and the DEFAULT 0 the
    column arrives with is already the value that marks every existing row as
    needing one. The rollup recompute chokepoints advance it from there.

    Both tables are checked for existence first, because their absence is a
    reachable state rather than a corrupt one: cache migration 028 removes
    the legacy transcript objects, and ``open_cache_db`` recreates them only
    afterwards. ``add_column_if_missing`` raises on a missing table, so an
    unguarded ALTER here would turn that ordinary state into a migration
    failure with a rendered error banner. Skipping is correct rather than
    merely safe: a table created later is created by the schema apply, whose
    CREATE TABLE body already carries the column.

    The ``add_column_if_missing`` pair below is a defensive re-assert, not the
    primary delivery path, exactly as migration 031 re-asserts its two tables:
    it keeps the handler self-contained if the schema apply's ordering ever
    drifts, it is what the per-migration golden exercises, and it is what
    ``tests/test_cache_schema_delivery.py`` matches against this migration's
    two registry records. Re-running is a no-op. NO self-stamp — the dispatcher
    central-stamps on a clean return (#140).
    """
    if _table_exists(conn, "conversation_sessions"):
        add_column_if_missing(
            conn, "conversation_sessions", "render_revision",
            "INTEGER NOT NULL DEFAULT 0")
    if _table_exists(conn, "codex_conversation_rollups"):
        add_column_if_missing(
            conn, "codex_conversation_rollups", "render_revision",
            "INTEGER NOT NULL DEFAULT 0")
    conn.commit()


@cache_migration("046_codex_source_file_identity")
def _046_codex_source_file_identity(conn: sqlite3.Connection) -> None:
    """Deliver ``codex_session_files.device_id``/``.inode`` (#769 S6, #716 A).

    ``_apply_cache_schema`` declares both columns through
    ``_apply_codex_session_file_identity``, but that pass is VERSION-GATED:
    ``open_cache_db`` runs it only when ``PRAGMA user_version`` differs from
    ``len(_CACHE_MIGRATIONS)``. Registering here bumps the head, which is the
    mechanism migrations 029, 031, 044 and 045 rely on and is stated there in
    the same words. Without it an already-current store would never gain the
    two columns and the Codex ingest commit would fail on every tick.

    NO BACKFILL, and that is a decision rather than an omission. The identity
    means "the pass that wrote this offset read this inode". A migration
    running now can stat the pathname, but it cannot know that the file it
    stats is the file the last ingest read, so writing that stat here would
    assert something unverified. NULL is the honest value: it says the
    identity is unknown, which is exactly the evidence every existing store
    has today, and the real value arrives on the next ingest of that path,
    where identity and offset are observed together.

    ``codex_session_files`` is checked for existence first for the same reason
    migration 045 checks its two tables: ``add_column_if_missing`` raises on a
    missing table, and a table created later is created by the schema apply,
    whose own body already carries the columns. Re-running is a no-op. NO
    self-stamp — the dispatcher central-stamps on a clean return (#140).
    """
    if _table_exists(conn, "codex_session_files"):
        _apply_codex_session_file_identity(conn)
    conn.commit()


@cache_migration("047_spill_free_read_paths")
def _047_spill_free_read_paths(conn: sqlite3.Connection) -> None:
    """#901 (spec §5.1-§5.3): deliver the spill-free read paths to existing stores.

    ``_apply_cache_schema`` creates every object below for a new store, but that
    pass is VERSION-GATED: ``open_cache_db`` runs it only when ``user_version``
    differs from ``len(_CACHE_MIGRATIONS)``. Registering here bumps the head,
    the mechanism migrations 029, 031, 044, 045 and 046 rely on.

    The handler ALWAYS re-derives the latest-capture summary from the physical
    rows (``rebootstrap=True``), so a re-upgrade after an older binary trimmed
    this marker converges on the rows actually stored whatever happened to the
    summary meanwhile. On a first upgrade the schema apply has already
    bootstrapped it once; the second derivation is one ordered scan of the new
    seek index, paid once.

    It also delivers ``idx_codex_window_attributions_read_order`` (Amendment 1
    item 1, ``c901-design-2``), the window-attribution read's assertion order.

    Takes the Codex provider flock like handlers 025, 034 and 043, because
    the summary is Codex-derived, and DEFERS (``MigrationGateNotMet``) before
    any DDL when a Codex sync holds it. Idempotent: every object uses IF NOT
    EXISTS or drop-then-create, and a re-derivation over its own output writes
    the same rows. NO self-stamp — the dispatcher central-stamps on a clean
    return (#140).
    """
    held = _acquire_cache_db_codex_provider_flock(
        conn, migration="047 spill-free read paths")
    try:
        _apply_codex_quota_latest_summary(conn, rebootstrap=True)
        _apply_codex_quota_load_order_index(conn)
        _apply_codex_metadata_lookup_indexes(conn)
        _apply_pricing_model_indexes(conn)
        _apply_codex_window_attribution_read_index(conn)
        conn.commit()
    finally:
        _release_cache_db_writer_flocks(held)


@cache_migration("048_codex_quota_physical_group_order")
def _048_codex_quota_physical_group_order(conn: sqlite3.Connection) -> None:
    """#901 Q11 (spec §5.3a, 901-PA-001 a): stream every physical-group shard.

    Replaces ``idx_qws_physical_group``'s five-member definition with the same
    name, partial predicate and five equality members followed by the loader's
    order columns ``captured_at_utc, resets_at_utc, source_path,
    line_offset``. The shard SQL, its population and its order are unchanged;
    only the sorter goes. The reasoning lives on
    ``_apply_codex_quota_group_index``, which this delegates to so the
    migration and the schema apply cannot drift, and which replaces the index
    atomically.

    Same version-gate reason as 040: the schema apply that converges the index
    is skipped by a steady-state open, so registering here is what makes an
    already-current install pick it up. The rebuild is a one-time sort of the
    Codex quota rows (setup work, not a recurring path).

    Re-running is a no-op: a current index is left alone. NO self-stamp — the
    dispatcher central-stamps on a clean return (#140).
    """
    _apply_codex_quota_group_index(conn)
    conn.commit()


@cache_migration("049_codex_rollout_containers")
def _049_codex_rollout_containers(conn: sqlite3.Connection) -> None:
    """#968 spec 5.3: deliver container evidence and maintenance state.

    The schema apply that declares these objects is version-gated, so only a
    registered migration reaches an already-current store (the reason 046
    gives). Existing cursor rows read as plain and accepted, which is exactly
    what they are; no container evidence is backfilled from a stat taken now.
    The seven tables start empty: prune debt, verification state and the
    publication barrier are written only by the runtime paths that own them.

    Takes no provider flock: ADD COLUMN with a constant default and CREATE of
    an empty table rewrite no rows. Re-running is a no-op. NO self-stamp — the
    dispatcher central-stamps on a clean return (#140).
    """
    _apply_codex_container_cache_schema(conn)
    conn.commit()


@cache_migration("050_preserve_claude_cost_attribution")
def _050_preserve_claude_cost_attribution(conn: sqlite3.Connection) -> None:
    """#944 spec 5.7 (U1): make every existing Claude cost stamp durable.

    Delivers the attribution schema (the shared helper every fresh store
    gets through ``_apply_cache_schema``), then links up to
    ``_CLAUDE_PRESERVATION_CHUNK_ROWS`` unlinked ``session_entries`` rows per
    invocation, in ``id`` order past the recorded cursor: a row whose
    identity already holds a decision is aligned to it, every other row's
    CURRENT stamp (NULL included, orphan sources included) is exported as a
    ``preserved_history`` decision -- keyed form, or the legacy projection
    form for a row lacking an id. Never consults the kernel and never reads
    a transcript.

    Gate: migration 029 applied or skipped, because 029 backfills NULL stamps
    U1 then preserves as they stand. Each chunk appends (fsync) and then, in
    one transaction, inserts the decisions, sets the links and records
    ``claude_cost_preservation``; while an unlinked row remains past the
    cursor the handler raises ``MigrationGateNotMet`` so the migration stays
    pending with its committed chunks kept. An unwritable journal records
    ``lastError``/``lastErrorAt`` in a separate small transaction (doctor's
    stall WARN) and defers; nothing is wiped and nothing is stamped.

    Takes the cache writer flock on a direct call (the dispatcher already
    holds it). Re-running is a no-op once every row is linked. NO
    self-stamp -- the dispatcher central-stamps on a clean return (#140).
    """
    _apply_claude_attribution_schema(conn)
    conn.commit()
    gate = conn.execute(
        "SELECT 1 FROM schema_migrations WHERE name = ? UNION ALL "
        "SELECT 1 FROM schema_migrations_skipped WHERE name = ? LIMIT 1",
        ("029_backfill_claude_account", "029_backfill_claude_account"),
    ).fetchone() if _table_exists(conn, "schema_migrations_skipped") else (
        conn.execute(
            "SELECT 1 FROM schema_migrations WHERE name = ? LIMIT 1",
            ("029_backfill_claude_account",)).fetchone())
    if gate is None:
        raise MigrationGateNotMet(
            "cache 029 is neither applied nor skipped; deferring the Claude "
            "cost attribution export until its NULL backfill has run")
    lock_path = (
        None
        if _CACHE_DISPATCH_WRITER_LOCK_HELD.get()
        else _cache_db_lock_path_for_conn(conn)
    )
    lock_fh = None
    if lock_path is not None:
        lock_fh = open(lock_path, "w")
        try:
            fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            lock_fh.close()
            raise MigrationGateNotMet(
                "cache.db.lock held by a concurrent sync_cache; deferring "
                "cache 050 Claude cost attribution export (#944)")
    try:
        _050_export_one_chunk(conn)
    finally:
        if lock_fh is not None:
            try:
                fcntl.flock(lock_fh, fcntl.LOCK_UN)
            except OSError:
                pass
            lock_fh.close()


def _050_export_one_chunk(conn: sqlite3.Connection) -> None:
    import _cctally_claude_attribution as G

    def unlinked_count() -> int:
        return conn.execute(
            "SELECT COUNT(*) FROM session_entries "
            "WHERE attribution_decision_key IS NULL").fetchone()[0]

    progress = G.read_preservation(conn)
    if progress is None:
        progress = {"afterId": 0, "saved": 0, "total": unlinked_count(),
                    "lastError": None, "lastErrorAt": None,
                    "lastChunkAt": None}
    after = int(progress.get("afterId") or 0)
    try:
        hw = G.rehydrate_claude_attribution(conn, authoritative=False)
        if hw is None:
            raise G.AttributionJournalUnavailable(
                "the journal could not be read")
        conn.commit()
        result = G.preserve_unlinked_rows(
            conn, journal_hw=hw, after_id=after,
            limit=_CLAUDE_PRESERVATION_CHUNK_ROWS)
    except G.AttributionJournalUnavailable as exc:
        conn.rollback()
        if not exc.contended:
            progress["lastError"] = str(exc)
            progress["lastErrorAt"] = now_utc_iso()
            G.write_preservation(conn, progress)
            conn.commit()
        raise MigrationGateNotMet(
            f"Claude cost attribution export deferred: {exc}") from exc
    total = int(progress.get("total") or 0)
    progress.update({
        "afterId": max(after, result.last_id),
        # Aligned rows and rows ingest linked meanwhile count as saved.
        "saved": max(0, min(total, total - unlinked_count())),
        "lastError": None, "lastErrorAt": None,
        "lastChunkAt": now_utc_iso(),
    })
    G.write_preservation(conn, progress)
    conn.commit()
    if result.remaining:
        raise MigrationGateNotMet(
            f"Claude cost attribution export saved {progress['saved']} of "
            f"{total} rows; resuming on the next open")


@cache_migration("051_codex_retained_identities")
def _051_codex_retained_identities(conn: sqlite3.Connection) -> None:
    """#927 spec §4.2 B1: deliver the retained-identity inventory.

    The schema apply that declares the table, its expression unique index and
    the eight INSERT/identity-UPDATE triggers is version-gated, so only a
    registered migration reaches an already-current store (the reason 046
    gives). The shared helper creates the triggers first and then records
    ``ready`` when the four families hold no Codex row, else
    ``bootstrap:files:0``: an existing history is backfilled off the hook by
    ``_codex-inventory-bootstrap`` (or inline by ``cache-sync``), never here,
    so an ordinary open pays no history scan.

    Takes no provider flock: the helper's IMMEDIATE transaction makes the
    trigger creation and the state decision atomic against every writer.
    Re-running is a no-op once all ten objects exist (the recorded state, and
    any bootstrap progress, stand). NO self-stamp — the dispatcher
    central-stamps on a clean return (#140).
    """
    _apply_codex_retained_identity_inventory(conn)
    conn.commit()


@cache_migration("052_codex_delete_trigger_plans")
def _052_codex_delete_trigger_plans(conn: sqlite3.Connection) -> None:
    """#971 spec D4: deliver the bounded thread and partition-latest triggers.

    The schema apply is version-gated, so a store already at head 51 never
    receives the rewritten trigger bodies or ``idx_codex_files_root_thread``
    from ``_apply_cache_schema``; only a registered migration reaches it. The
    two shared helpers drop and re-create their triggers (the accounting one
    also creates the index). With all five summary objects present the
    partition-latest summary is NOT re-bootstrapped, so no history is scanned
    and no row changes.

    Downgrade: an older head-51 binary opening a head-52 store through
    ``open_cache_db`` sees the gate open (52 != 51), reinstalls its own
    slower but equivalent bodies, and the dispatcher's version-ahead recovery
    trims this marker; ``db recover --db cache`` on a raw connection keeps the
    new bodies, which name no index and stay correct. A re-upgrade opens the
    gate again and restores them.

    Takes no provider flock: the dispatcher runs it under the opener's
    maintenance-exclusive and global writer exclusion. The accounting
    helper's DROP/CREATE pairs ride the transaction its ``cache_meta`` INSERT
    opens implicitly, the summary helper joins it as a savepoint, and the
    closing commit publishes every replacement at once. Re-running is a
    no-op. NO self-stamp — the dispatcher central-stamps on a clean return
    (#140).
    """
    _apply_codex_accounting_change_ledger(conn)
    _apply_codex_quota_latest_summary(conn)
    conn.commit()


@cache_migration("053_codex_reset_anchor_evidence")
def _053_codex_reset_anchor_evidence(conn: sqlite3.Connection) -> None:
    """#1033 spec §5.5: deliver the reset-anchor evidence summary.

    The schema apply that declares the table, its stale index and its three
    triggers is version-gated, so only a registered migration reaches an
    already-current store. The shared helper records ``ready`` when no
    in-scope Codex quota row exists, else ``bootstrap``: the drain's
    ``reset_anchor_evidence_bootstrap`` unit (or ``cache-sync`` inline)
    aggregates an existing history off the hook, never here, so an ordinary
    open pays no history scan. Until then every seed falls back to the full
    read, which is today's behaviour.

    Downgrade: a head-52 binary opening a head-53 store never reads the
    summary, and the dispatcher's version-ahead recovery trims this marker.
    The built-in-only triggers keep maintaining a ``ready`` summary under its
    writes, including its row-by-row ``_clear_codex_derived_rows``, which
    empties the summary exactly; a ``bootstrap`` summary stays inert. A
    re-upgrade re-runs this handler, finds every object and a valid state, and
    changes nothing.

    Takes no provider flock: the helper's IMMEDIATE transaction (or savepoint)
    makes the trigger creation and the state decision atomic against every
    writer. Re-running is a no-op. NO self-stamp — the dispatcher
    central-stamps on a clean return (#140).
    """
    _apply_codex_reset_anchor_evidence(conn)
    conn.commit()


@cache_migration("054_accounting_read_models")
def _054_accounting_read_models(conn: sqlite3.Connection) -> None:
    """#862 spec §5.13: deliver the accounting change feed and read models.

    DDL plus one key deletion, in one IMMEDIATE transaction: any
    ``accounting_feed_armed`` row is deleted first, so a re-upgrade over a
    store that kept the key across a downgrade stays disarmed until the 054
    owner phase re-arms it after ``user_version >= 54`` is committed (the
    marker/version window); then every 054 table and trigger is dropped and
    re-created. A markerless re-upgrade cannot trust a feed or projections
    written while disarmed, so recreating them is the point; on a first
    upgrade the tables the schema apply just created are empty anyway. Scans
    and seeds nothing: provider readiness, epochs, counts and the bootstrap
    belong to the owner phase.

    Downgrade: an older binary's version-ahead recovery trims this marker,
    which disarms every 054 trigger (arming condition (a)); the tables stay
    and are recreated by the next re-upgrade. Re-running is idempotent. NO
    self-stamp -- the dispatcher central-stamps on a clean return (#140).
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(
            "DELETE FROM cache_meta WHERE key = 'accounting_feed_armed'")
        # #1144 S1 §6.6.2: frozen at the legacy pair; the recreated objects
        # carry two-provider CHECKs, so the recorded shape is cleared (an
        # absent key is the legacy pair). 059 widens it.
        conn.execute(
            "DELETE FROM cache_meta WHERE key = 'accounting_shape'")
        _apply_accounting_read_models(
            conn, recreate=True, providers=ACCOUNTING_LEGACY_PROVIDERS)
    except BaseException:
        conn.rollback()
        raise
    conn.commit()


@cache_migration("055_claude_attribution_revisions")
def _055_claude_attribution_revisions(conn: sqlite3.Connection) -> None:
    """#862 I8k: deliver the cost-attribution revisions doctor's
    ``accounts.claude_cost_attribution`` memo reads.

    The schema apply that declares the table and its six triggers is
    version-gated, so only a registered migration reaches an already-current
    store. DDL plus the generation, in the shared helper's IMMEDIATE
    transaction: no history scan, no row of either base table read, so the
    upgrade's cost does not grow with the store. Until it runs a doctor
    gather takes the cold queries, which is today's behaviour.

    Downgrade: a head-54 binary's version-ahead recovery trims this marker;
    the built-in-only triggers keep advancing the revisions under its writes,
    and it never reads them. A re-upgrade re-runs this handler, finds all
    seven objects and a valid generation, and changes nothing. Takes no
    provider flock: the IMMEDIATE transaction makes the trigger creation and
    the generation atomic against every writer. NO self-stamp -- the
    dispatcher central-stamps on a clean return (#140).
    """
    _apply_claude_attribution_revisions(conn)
    conn.commit()


@cache_migration("056_codex_quota_recent_read_indexes")
def _056_codex_quota_recent_read_indexes(conn: sqlite3.Connection) -> None:
    """#862 Task B item 3: deliver the bounded recent quota read's indexes.

    The schema apply that declares them is version-gated, so only a
    registered migration reaches an already-current store. Two ``CREATE
    INDEX IF NOT EXISTS`` statements and nothing else: the index builds read
    the Codex quota rows once, and no row is written. Until it runs (or on a
    store missing either index) the loader keeps the single statement, which
    selects the same rows in the same order.

    Downgrade: a head-55 binary's version-ahead recovery trims this marker;
    the indexes stay and are maintained by SQLite under its writes, and it
    never names them. A re-upgrade re-runs this handler and changes nothing.
    Takes no provider flock: each statement is atomic on its own and a
    partial delivery only keeps the fallback. NO self-stamp -- the dispatcher
    central-stamps on a clean return (#140).
    """
    _apply_codex_quota_recent_read_indexes(conn)
    conn.commit()


@cache_migration("057_codex_quota_anchor_capture_index")
def _057_codex_quota_anchor_capture_index(conn: sqlite3.Connection) -> None:
    """#862 I8t: deliver the adoption read's anchor-range capture index.

    The schema apply that declares it is version-gated, so only a registered
    migration reaches an already-current store. One ``CREATE INDEX IF NOT
    EXISTS`` and nothing else: the build reads the Codex quota rows once and
    no row is written. Until it runs (or on a store missing the index) the
    loader keeps the whole-root walk, which selects the same rows in the same
    order.

    Downgrade: a head-56 binary's version-ahead recovery trims this marker;
    the index stays and is maintained by SQLite under its writes, and it never
    names it. A re-upgrade re-runs this handler and changes nothing. Takes no
    provider flock: the statement is atomic on its own and an undelivered
    index only keeps the fallback. NO self-stamp -- the dispatcher
    central-stamps on a clean return (#140).
    """
    _apply_codex_quota_anchor_capture_index(conn)
    conn.commit()


@cache_migration("058_discovery_source_evidence")
def _058_discovery_source_evidence(conn: sqlite3.Connection) -> None:
    """#789/#863 Task B: deliver the accounting cursors' incarnation evidence
    and the orphan-candidate table (spec 5.5, 5.6).

    ``_apply_cache_schema`` declares both through
    ``_apply_discovery_source_evidence``, but that pass is version-gated, so
    only a registered migration reaches an already-current store. Pure column
    additions (NULL = no evidence, read as today's rule) and one
    ``CREATE TABLE IF NOT EXISTS``; no row is written or rewritten, so no
    cursor moves and no population token needs rotating. Re-running is a
    no-op. Downgrade: a head-57 binary's version-ahead heal trims this marker
    and leaves the columns and the table in place; it names none of them. NO
    self-stamp -- the dispatcher central-stamps on a clean return (#140).
    """
    _apply_discovery_source_evidence(conn)
    conn.commit()


@cache_migration("059_antigravity_accounting")
def _059_antigravity_accounting(conn: sqlite3.Connection) -> None:
    """#1144 S1 spec §6.6.2: deliver Antigravity accounting.

    One IMMEDIATE transaction: (1) every §6.6.1 table and index, ``IF NOT
    EXISTS``, so existing Antigravity rows survive a re-upgrade after a
    version-ahead revert; (2) a reset of all derived read-model state -- the
    arm key is deleted and every 054 table and trigger is dropped and
    re-created with three-provider CHECKs and the Antigravity triggers (the
    feed, its ``sqlite_sequence`` row, generations, counts and projections;
    physical ledgers are untouched); (3) ``accounting_shape`` records the
    three providers. Every generation is retired and Claude and Codex
    re-bootstrap, as for 055-058. Admission stays false until the dispatcher
    stamps the marker and commits ``user_version`` (the crash windows of
    §6.6.2), and the dispatcher's incarnation rotation refuses every cut
    captured before the upgrade.

    Downgrade: an older binary's version-ahead heal trims this marker; the
    Antigravity tables stay and are never read by it, and the read models
    keep their three-provider CHECKs, which admit every legacy row. Re-running
    is idempotent. NO self-stamp -- the dispatcher central-stamps on a clean
    return (#140).
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        _apply_antigravity_accounting_schema(conn)
        conn.execute(
            "DELETE FROM cache_meta WHERE key = 'accounting_feed_armed'")
        _apply_accounting_read_models(
            conn, recreate=True, providers=ACCOUNTING_ALL_PROVIDERS)
        _write_accounting_shape(conn, ACCOUNTING_ALL_PROVIDERS)
    except BaseException:
        conn.rollback()
        raise
    conn.commit()


@cache_migration("060_codex_service_tier")
def _060_codex_service_tier(conn: sqlite3.Connection) -> None:
    """Retire old operand layouts and mark accepted cursors for enrichment.

    An older writer may have advanced even a previously derived cursor.
    Never touch usage or open a rollout here. Reuse the recorded provider
    shape, including a skipped 059. Post-dispatch delivery checks admission.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        _apply_codex_service_tier(conn)
        _apply_codex_accounting_change_ledger(conn)
        if _table_exists(conn, "cache_meta"):
            conn.execute("DELETE FROM cache_meta WHERE key = ?",
                         (ACCOUNTING_FEED_ARMED_KEY,))
            has_cursors = _table_exists(conn, "codex_session_files") and conn.execute(
                "SELECT 1 FROM codex_session_files LIMIT 1").fetchone() is not None
            if has_cursors:
                conn.execute(
                    "UPDATE codex_session_files SET service_tier_state = 0, "
                    "last_service_tier = NULL WHERE service_tier_state != 0 "
                    "OR last_service_tier IS NOT NULL")
            # #970 N1 keeps accounting entries across cursor loss. Their
            # tiers need the same owner walk, even in an archive-only cache.
            if has_cursors or (_table_exists(conn, "codex_session_entries") and conn.execute(
                    "SELECT 1 FROM codex_session_entries LIMIT 1").fetchone() is not None):
                conn.execute(
                    "INSERT OR IGNORE INTO cache_meta(key, value) VALUES (?, '1')",
                    (CODEX_SERVICE_TIER_PENDING_KEY,))
                conn.execute(
                    "DELETE FROM cache_meta WHERE key = ?",
                    (ACCOUNTING_CODEX_COMPLETION_KEY,))
            _apply_accounting_read_models(
                conn, recreate=True, providers=accounting_shape(conn))
    except BaseException:
        conn.rollback()
        raise
    conn.commit()


@cache_migration("061_claude_deferred_incarnation")
def _061_claude_deferred_incarnation(conn: sqlite3.Connection) -> None:
    """#1193 spec 4.6: add the nullable torn-read deferral marker column.

    Purely additive: no row is written or rewritten, so no cursor moves and
    no population token rotates. Re-running is a no-op. The dispatcher
    stamps the marker (#140).
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        _apply_claude_deferred_incarnation(conn)
    except BaseException:
        conn.rollback()
        raise
    conn.commit()


@cache_migration("062_codex_quota_occurrences")
def _062_codex_quota_occurrences(conn: sqlite3.Connection) -> None:
    """#973 spec 5.3, C9: create the occurrence store and arm the recovery
    obligation.

    Runs only on an existing install (a fresh store stamps 062 without the
    handler, so it starts with placement active and nothing owed). The
    existing ``quota_window_snapshots`` rows have no occurrences yet, so
    placement cannot be trusted until the obligation's full indexing has run;
    arming it here, in the same transaction as the tables, is what stops the
    first journal application after upgrade from materializing over rows it
    does not know. No quota row is written or deleted. Re-running is a no-op
    (the obligation already armed is kept as it was). The dispatcher stamps
    the marker (#140).
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        _apply_codex_quota_occurrence_schema(conn)
        conn.execute(
            "INSERT OR IGNORE INTO cache_meta(key, value) VALUES (?, ?)",
            (CODEX_QUOTA_OBLIGATION_KEY, json.dumps(
                {"reason": "upgrade",
                 "armedAt": dt.datetime.now(dt.timezone.utc)
                 .isoformat(timespec="seconds").replace("+00:00", "Z")},
                sort_keys=True, separators=(",", ":"))))
    except BaseException:
        conn.rollback()
        raise
    conn.commit()


@cache_migration("063_codex_capture_exceptions")
def _063_codex_capture_exceptions(conn: sqlite3.Connection) -> None:
    """Deliver the interleave probe without changing quota rows or the ledger."""
    _apply_codex_capture_exceptions(conn)


@cache_migration("064_codex_hook_probe_indexes")
def _064_codex_hook_probe_indexes(conn: sqlite3.Connection) -> None:
    """#1245: deliver both probe indexes without changing a row."""
    _apply_codex_hook_probe_indexes(conn)


@cache_migration("065_antigravity_step_call_models")
def _065_antigravity_step_call_models(conn: sqlite3.Connection) -> None:
    """#1261 spec D5: name the stored calls that only step records show.

    Runs the installer's own rule over every conversation that has such a
    call. The stored observations already hold the numbers and the names, so
    no conversation file is opened, and a call whose file is gone is named
    too. It writes only ``antigravity_attempts.model`` (the feed trigger adds
    its row), and a second run finds nothing to change.

    Where 059 was skipped the tables can be missing (nothing to do) or still
    hold rows (they are named); 059's admission is not asked, because it is
    false during a dispatch. The dispatcher holds ``cache.db.lock``, which
    every Antigravity writer takes first, so no further lock is needed. NO
    self-stamp -- the dispatcher central-stamps on a clean return (#140).
    """
    if not all(_table_exists(conn, table) for table in (
            "antigravity_attempts", "antigravity_observations",
            "antigravity_sources", "antigravity_profiles")):
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        for lineage, native in conn.execute(
                "SELECT DISTINCT lineage_root_key, native_conversation_id"
                " FROM antigravity_attempts WHERE origin = 'step'").fetchall():
            name_antigravity_step_calls(conn, lineage, native)
    except BaseException:
        conn.rollback()
        raise
    conn.commit()


def _journal_holds_codex_quota() -> bool:
    """#973 C9's probe for a re-created cache (`journal_holds_codex_quota`).
    An unreadable journal arms nothing: the recovery leg could not replay
    it either, and the stats rebuild's own recovery stays available."""
    try:
        import _cctally_journal
        return _cctally_journal.journal_holds_codex_quota()
    except (OSError, ValueError):
        return False


def _arm_recreated_cache_obligation(conn: sqlite3.Connection) -> None:
    """#973 C9: arm the recovery obligation with reason ``cacheRecreated`` in
    the transaction that stamps a newly created cache.db. Its first driver (a
    hook tick's verify worker, an explicit `cache-sync --source codex` or the
    open-time reconciliation) then replays the journal's quota history, a
    retired root's included, without a stats rebuild. The spec names no
    reason for this event; ``cacheRecreated`` keeps it distinct from the
    destructive clear, which deletes rows a re-created store never had."""
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' "
                    "AND name = 'cache_meta'").fetchone() is None:
        return
    conn.execute(
        "INSERT OR IGNORE INTO cache_meta(key, value) VALUES (?, ?)",
        (CODEX_QUOTA_OBLIGATION_KEY, json.dumps(
            {"reason": "cacheRecreated",
             "armedAt": dt.datetime.now(dt.timezone.utc)
             .isoformat(timespec="seconds").replace("+00:00", "Z")},
            sort_keys=True, separators=(",", ":"))))


# === Region 7d: Stats migration 008_recompute_weekly_cost_snapshots_dedup_fix ===

@stats_migration("008_recompute_weekly_cost_snapshots_dedup_fix")
def _008_recompute_weekly_cost_snapshots_dedup_fix(
    conn: sqlite3.Connection,
) -> None:
    """Recompute ``weekly_cost_snapshots.cost_usd`` from the now-corrected
    ``session_entries``. Gated on cache migration 001 having applied AND
    ``sync_cache`` having repopulated ``session_entries`` since.

    Scope: only rows with ``mode='auto'`` AND ``project IS NULL``.
    ``mode='display'`` rows preserve a user-supplied cost from a prior
    ``calculate`` run (``docs/commands/sync-week.md``); per-project
    snapshots have aggregation boundaries this fix doesn't know about.
    Both are left untouched.

    Legacy rows with ``range_start_iso IS NULL`` or
    ``range_end_iso IS NULL`` are skipped (their pre-fix value stays);
    CHANGELOG calls this out as the one exception to "post-fix
    ``report`` matches ``weekly``."

    Cross-DB plumbing
    -----------------
    Opens ``cache.db`` read-only via the ``file:?mode=ro`` URI form. We
    do NOT ``ATTACH DATABASE`` — the existing transactional isolation
    (write side on ``conn`` inside ``BEGIN``/``COMMIT``, read side on a
    separate read-only connection) is the cleanest design and matches
    how Task 3's gate helper already wires it.

    Timestamp comparison
    --------------------
    ``range_start_iso`` and ``range_end_iso`` originate from
    ``insert_cost_snapshot`` → ``parse_iso_datetime(...).isoformat()``,
    which keeps the offset of whatever the caller passed (typically
    ``+00:00`` from ``week_start_at`` canonicalization, but
    ``parse_iso_datetime`` returns ``parsed.astimezone()`` so naive
    inputs end up host-local). ``session_entries.timestamp_utc`` is
    written via ``entry.timestamp.astimezone(dt.timezone.utc).isoformat()``
    in ``sync_cache`` — canonical UTC ISO with ``+00:00`` offset.
    Both sides are normalized at the Python boundary through
    ``_canonical_utc_iso_for_index`` so plain lex compare against
    ``timestamp_utc`` hits ``idx_entries_timestamp``. Mirrors the
    canonicalization that ``iter_entries`` /
    ``get_claude_session_entries`` apply to user-facing queries in
    ``bin/_cctally_cache.py``.

    Spec: docs/superpowers/specs/2026-05-22-ccusage-dedup-parity.md §I3.
    """
    # Banner is gated on "we actually have rows to recompute" via the
    # shared ``_recompute_banner_should_emit`` helper (composed below).
    # The all-empty no-op case (most upgrade-time fresh-install
    # topologies, and most goldens with no snapshot rows) skips the
    # banner so we don't pollute thousands of test goldens /
    # per-command stderr with a benign one-line announcement. Heavy
    # users with 52+ snapshots still see it once.
    #
    # ``_open_cache_ro_with_gate_defer`` (shared with 009/010) eagerly
    # applies cache.db's dispatcher (V4: ensures cache migration 001's
    # marker is in place even on stats-only invocations) then opens
    # cache.db RO with the G4/G5 transient-defer translation baked in.
    cache_ro = _open_cache_ro_with_gate_defer()
    try:
        # Resolve projects dirs via the shared helper (mirrors 009/010).
        # Empty list returned only when NO projects/ dir resolves under
        # any env-configured or default root; the resolver classifies
        # that as ``disk_state="absent"`` and decides accordingly.
        projects_dirs = _resolve_projects_dirs_for_gate()

        # F3 scope: only rows we have authority over (see docstring).
        snapshot_rows = conn.execute(
            "SELECT id, range_start_iso, range_end_iso "
            "FROM weekly_cost_snapshots "
            "WHERE mode = 'auto' AND project IS NULL"
        ).fetchall()

        # The gate is now a pure state machine (cctally-dev#93): the old
        # inline G3 fail-closed block and the defensive default-dir
        # fallback are gone. An empty ``projects_dirs`` is the legitimate
        # ``disk_state="absent"`` topology — the resolver DEFERS (row 7)
        # when ``data_present`` and PROCEEDS (row 5, body no-ops) when
        # there's nothing to protect, with the operator-guidance reason
        # text baked into the resolver. No body-level recompute guard
        # (spec D7): the recompute below computes every in-range value
        # from surviving ``session_entries``, INCLUDING to $0 — the
        # wholesale-zeroing protection lives entirely in the gate.
        _gate_001_post_ingest_completed(
            cache_ro, projects_dirs, data_present=bool(snapshot_rows),
        )

        # Banner gated on "we actually have eligible rows to recompute"
        # AND "active subcommand is not in _BANNER_SUPPRESSED_COMMANDS"
        # — composed via the shared ``_recompute_banner_should_emit``
        # helper that 001/008/009/010 all funnel through. Empty-
        # snapshot topologies (most goldens, fresh-install upgrades)
        # plus hot/scripted paths (`blocks`, `record-usage`, etc.)
        # stay quiet. Heavy users invoking interactive non-report
        # commands (52+ weekly snapshots) still see it once.
        if _recompute_banner_should_emit(data_present=bool(snapshot_rows)):
            eprint(
                "[cctally] Recomputing weekly_cost_snapshots from "
                "corrected session_entries (one-time; may take 30-60s "
                "on heavy histories)..."
            )

        conn.execute("BEGIN")
        try:
            for snap_id, range_start_iso, range_end_iso in snapshot_rows:
                if range_start_iso is None or range_end_iso is None:
                    # Legacy row written before range_*_iso columns
                    # existed. Skip (not crash) — leaves the snapshot at
                    # its pre-fix value; CHANGELOG calls this out.
                    continue
                # V1 — closed interval ``<=`` matches the production
                # writer (``iter_entries`` in bin/_cctally_cache.py: lex
                # ``timestamp_utc >= ? AND timestamp_utc <= ?``). The
                # migration's prior half-open ``<`` end silently excluded
                # any ``session_entries`` row whose ``timestamp_utc``
                # equalled the snapshot's ``range_end_iso`` boundary —
                # an edge with positive probability on subscription-week
                # boundaries where Claude Code's status-line tick can
                # land an entry exactly on the reset instant. After this
                # fix, the migration's recompute is byte-for-byte
                # symmetric with every subsequent ``sync-week`` row that
                # gets written through ``compute_week_cost`` →
                # ``iter_entries`` — so R-DEDUP2 in
                # ``bin/cctally-reconcile-test`` no longer needs to
                # caveat the divergence.
                # Canonicalize range bounds to the same UTC ISO shape
                # ``session_entries.timestamp_utc`` carries on disk so
                # lex compare hits ``idx_entries_timestamp`` instead of
                # SCANning. See ``_canonical_utc_iso_for_index`` for the
                # EXPLAIN QUERY PLAN rationale; mirrors
                # ``iter_entries`` in bin/_cctally_cache.py.
                entries = cache_ro.execute(
                    "SELECT model, input_tokens, output_tokens, "
                    "cache_create_tokens, cache_read_tokens, "
                    "usage_extra_json, cost_usd_raw, cache_create_1h_tokens, speed "
                    "FROM session_entries "
                    "WHERE timestamp_utc >= ? AND timestamp_utc <= ?",
                    (
                        _canonical_utc_iso_for_index(range_start_iso),
                        _canonical_utc_iso_for_index(range_end_iso),
                    ),
                ).fetchall()
                total = 0.0
                for model, i, o, cc, cr, extras_json, raw, cc1h, speed in entries:
                    if speed is None and extras_json:
                        speed = json.loads(extras_json).get("speed")
                    usage = claude_usage_dict(   # #195 chokepoint
                        input_tokens=i, output_tokens=o,
                        cache_creation_tokens=cc, cache_read_tokens=cr,
                        cache_1h_tokens=cc1h, speed=speed)
                    total += _calculate_entry_cost(
                        model, usage, mode="auto", cost_usd=raw,
                        # Unknown on purpose (#1231 spec §4.4): this released
                        # migration keeps the amounts it has always written.
                        request_at=None,
                    )
                conn.execute(
                    "UPDATE weekly_cost_snapshots "
                    "SET cost_usd = ? WHERE id = ?",
                    (total, snap_id),
                )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    finally:
        cache_ro.close()


# === Region 7e: Shared cross-DB gate setup for 008/009/010 ==================


def _open_cache_ro_with_gate_defer() -> sqlite3.Connection:
    """Shared bootstrap for stats migrations 008/009/010 that recompute
    from cache.db's ``session_entries``.

    Eagerly applies cache.db's dispatcher (so cache 001's marker is in
    place even on stats-only invocations), then opens cache.db read-only
    for the gate check. Either step's failure modes translate to
    ``MigrationGateNotMet`` so the dispatcher's defer machinery handles
    them cleanly (no migration-error banner). Mirrors the V4 + G4/G5
    fixes baked into 008's body.

    Returns the read-only cache.db connection. Caller is responsible for
    ``.close()``.
    """
    try:
        _eagerly_apply_cache_migrations()
    except sqlite3.OperationalError as exc:
        if _is_transient_sqlite_error(exc):
            raise MigrationGateNotMet(
                "cache.db not yet initialized or transiently locked; "
                "run any JSONL-reading command (e.g. `cctally weekly`) "
                "once and retry."
            ) from None
        raise

    cache_db_path = _cctally_core.CACHE_DB_PATH
    try:
        cache_ro = sqlite3.connect(
            f"file:{cache_db_path}?mode=ro", uri=True,
        )
    except sqlite3.OperationalError as exc:
        if _is_transient_sqlite_error(exc):
            raise MigrationGateNotMet(
                "cache.db not yet initialized or transiently locked; "
                "run any JSONL-reading command (e.g. `cctally weekly`) "
                "once and retry."
            ) from None
        raise

    # Pin a SINGLE consistent cache.db snapshot for the whole recompute
    # (cctally-dev#93 review). cache.db is WAL (bin/_cctally_cache.py:
    # `PRAGMA journal_mode=WAL`), and Python's sqlite3 only auto-BEGINs
    # before DML — every read on this RO connection would otherwise run
    # in autocommit, so each `cache_ro.execute(SELECT …)` could observe a
    # NEWER `session_entries` snapshot if `record-usage`/`hook-tick`/
    # `cache-sync` committed between loop iterations. That lets one
    # migration run recompute different rows from different cache states
    # and still stamp its schema marker (an internally-inconsistent
    # recompute). An explicit deferred BEGIN starts a read transaction
    # whose snapshot is locked at the first read (the gate's
    # schema_migrations probe) and held until COMMIT/ROLLBACK; in WAL the
    # reader never blocks the writer, so concurrent ingests still
    # proceed — they just land in a newer WAL frame this transaction
    # won't see. The caller's `finally: cache_ro.close()` ends the
    # transaction. The recompute writes target stats.db (`conn`), NOT
    # this connection, so a still-open read txn here never blocks them.
    try:
        cache_ro.execute("BEGIN")
    except sqlite3.OperationalError as exc:
        cache_ro.close()
        if _is_transient_sqlite_error(exc):
            raise MigrationGateNotMet(
                "cache.db not yet initialized or transiently locked; "
                "run any JSONL-reading command (e.g. `cctally weekly`) "
                "once and retry."
            ) from None
        raise
    return cache_ro


def _resolve_projects_dirs_for_gate() -> list[pathlib.Path]:
    """Shared resolver for stats migrations 008/009/010 gate checks.

    Returns the list of Claude projects/ dirs to feed to
    ``_gate_001_post_ingest_completed``. Mirrors 008's resolution chain:
    env-aware resolver first, defensive fallback to
    ``CLAUDE_PROJECTS_DIR`` when the resolver returns ``[]`` but the
    default exists on disk (covers test-time monkeypatch overrides).

    Empty list returned only when NO projects/ dir resolves under any
    env-configured or default root. An empty list is the legitimate
    ``disk_state="absent"`` topology — callers no longer fail-closed
    inline (Task 5 removed every caller's G3 block); they unconditionally
    delegate the empty-list decision to the resolver, which DEFERs at
    row 7 when historical rows remain and PROCEEDs at row 5 otherwise.
    """
    projects_dirs = _cctally_core._resolve_claude_projects_dirs()
    if not projects_dirs and _cctally_core.CLAUDE_PROJECTS_DIR.is_dir():
        projects_dirs = [_cctally_core.CLAUDE_PROJECTS_DIR]
    return projects_dirs


def _canonical_utc_iso_for_index(value: str) -> str:
    """Normalize an ISO-8601 timestamp string to the canonical UTC form
    that ``session_entries.timestamp_utc`` stores on disk, so a lex
    comparison against the indexed column hits ``idx_entries_timestamp``
    instead of degrading to a full SCAN.

    Why this exists
    ---------------
    ``session_entries.timestamp_utc`` is always written via
    ``entry.timestamp.astimezone(dt.timezone.utc).isoformat()`` in
    ``sync_cache`` (bin/_cctally_cache.py — the only writer). On disk
    every row therefore looks like ``2026-05-01T12:34:56.789012+00:00``.

    Migration 008/009/010's range bounds arrive in mixed shapes:

      * ``weekly_cost_snapshots.range_start_iso`` /
        ``range_end_iso`` — host-local-offset bytes if the writer's
        ``parse_iso_datetime`` saw a naive input (returns
        ``parsed.astimezone()``) or ``+00:00`` when fed canonical
        week-start instants.
      * ``five_hour_blocks.block_start_at`` — host-local-offset
        bytes (same ``parse_iso_datetime`` chokepoint).
      * ``five_hour_blocks.last_observed_at_utc`` — always
        ``Z``-suffixed (``now_utc_iso()``).
      * ``percent_milestones.week_start_at`` /
        ``captured_at_utc`` — same mix.

    The prior implementation wrapped both sides of the WHERE in
    ``unixepoch(...)`` to absorb the offset mix. That made the
    comparison correct but defeated ``idx_entries_timestamp`` —
    ``EXPLAIN QUERY PLAN`` rendered ``SCAN session_entries`` on every
    range slice. On a heavy user's cache.db (10k+ rows) that turned
    the one-time recompute from "30-60s" into multiple minutes.

    By canonicalizing at the Python boundary into the same shape the
    writer uses, both sides of ``WHERE timestamp_utc >= ? AND
    timestamp_utc <= ?`` carry the same offset notation and lex
    compare is correct. Index hit:
    ``SEARCH session_entries USING INDEX idx_entries_timestamp
    (timestamp_utc>? AND timestamp_utc<?)``.

    Matches the canonicalization pattern in
    ``bin/_cctally_cache.py``'s ``iter_entries`` /
    ``get_claude_session_entries`` (the production read paths).
    """
    return parse_iso_datetime(
        value, "migration-range-bound",
    ).astimezone(dt.timezone.utc).isoformat()


# === Region 7f: Stats migration 009_recompute_five_hour_blocks_dedup_fix ====

@stats_migration("009_recompute_five_hour_blocks_dedup_fix")
def _009_recompute_five_hour_blocks_dedup_fix(
    conn: sqlite3.Connection,
) -> None:
    """Recompute ``five_hour_blocks.total_*`` + rollup-children
    (``five_hour_block_models`` / ``five_hour_block_projects``) from the
    now-corrected ``session_entries``. Gated on cache migration 001
    having applied AND ``sync_cache`` having re-walked the on-disk JSONL
    since (the ``cache_meta`` ``claude_ingest_walk_complete`` marker is
    present) — the shared gate (``_gate_001_post_ingest_completed`` →
    ``resolve_upgrade_gate``), same as 008.

    Scope (B1)
    ----------
    The 5h block writer (``maybe_update_five_hour_block``) only recomputes
    totals for the CURRENTLY ACTIVE block — closed historical blocks
    keep their pre-dedup totals forever. ``five_hour_block_models`` /
    ``five_hour_block_projects`` are recompute-every-tick on the active
    block too. Without this migration, every historical 5h block + its
    rollup children stays at the inflated pre-dedup numbers.

    This migration walks EVERY row in ``five_hour_blocks`` (active and
    closed), recomputes ``total_*`` from the corrected
    ``session_entries`` over ``[block_start_at, last_observed_at_utc]``,
    and replace-alls the per-(window, model) and per-(window, project)
    rollup children. Mirrors the live writer's algorithm in
    ``maybe_update_five_hour_block`` byte-for-byte — same closed
    interval, same ``unixepoch()`` cross-offset normalization, same
    ``LEFT JOIN session_files`` for project attribution, same
    ``project_path or '(unknown)'`` sentinel.

    Timestamp comparison
    --------------------
    ``block_start_at`` is stored with the host's display offset
    (``parse_iso_datetime`` returns ``parsed.astimezone()``;
    ``+03:00`` on a non-UTC host); ``last_observed_at_utc`` is
    ``Z``-suffixed (``now_utc_iso()``); ``session_entries.timestamp_utc``
    is canonical UTC ISO (``+00:00``) on disk. Both range bounds
    normalize through ``_canonical_utc_iso_for_index`` at the Python
    boundary so plain lex compare against ``timestamp_utc`` hits
    ``idx_entries_timestamp`` — same shape as 008/010 and the
    user-facing read paths in ``bin/_cctally_cache.py``.

    Closed interval (V1)
    --------------------
    ``<=`` matches the live writer's ``get_claude_session_entries``
    predicate (``timestamp >= ? AND timestamp <= ?``). A pre-fix
    half-open ``<`` would silently exclude any session_entries row
    whose ``timestamp_utc`` exactly equalled a block's
    ``last_observed_at_utc`` — an edge with positive probability since
    ``last_observed_at_utc`` IS the timestamp of some session-line tick.

    Banner
    ------
    Gated on ``five_hour_blocks`` non-emptiness so test goldens and
    fresh-install upgrades stay quiet (mirrors 008's ``snapshot_rows``
    gate). Heavy users with dozens of historical blocks still see it
    once.

    Spec: docs/superpowers/specs/2026-05-22-ccusage-dedup-parity.md §I3 (B1).
    """
    cache_ro = _open_cache_ro_with_gate_defer()
    try:
        projects_dirs = _resolve_projects_dirs_for_gate()

        block_rows = conn.execute(
            "SELECT id, five_hour_window_key, block_start_at, "
            "last_observed_at_utc "
            "FROM five_hour_blocks"
        ).fetchall()

        # Pure state-machine gate (cctally-dev#93): the inline G3
        # fail-closed block and the default-dir fallback are gone; an
        # empty ``projects_dirs`` is the ``disk_state="absent"`` topology
        # the resolver handles (row 7 DEFER when data_present, row 5
        # PROCEED otherwise). No body-level recompute guard (spec D7) —
        # every in-range block recomputes from surviving
        # ``session_entries``, including to $0.
        _gate_001_post_ingest_completed(
            cache_ro, projects_dirs, data_present=bool(block_rows),
        )

        # SW5-style banner gating via the shared
        # ``_recompute_banner_should_emit`` helper: only print when
        # block_rows is non-empty AND the active subcommand is not in
        # ``_BANNER_SUPPRESSED_COMMANDS`` (notably ``blocks``, whose
        # stdout-formatted table would otherwise get prefixed by a
        # stderr announcement — surfaced by floor-band-trap fixture).
        if _recompute_banner_should_emit(data_present=bool(block_rows)):
            eprint(
                "[cctally] Recomputing closed 5h block totals after "
                "dedup fix (one-time; may take 30-60s on heavy "
                "histories)..."
            )

        conn.execute("BEGIN")
        try:
            for (
                block_id, window_key, block_start_at,
                last_observed_at_utc,
            ) in block_rows:
                # #751a exemption, recorded deliberately. This walk is a
                # raw interval and is NOT routed through
                # `resolve_owning_window`, unlike the live writer and the
                # two child backfills. It is a one-shot historical
                # migration whose per-migration goldens are committed, and
                # the spec's route for correcting history already written
                # under the raw-interval rule is `claude-usage`
                # rederivation, not a re-run of this handler. Its
                # `[block_start, last_observed]` bounds are also the
                # closed-interval contract
                # `tests/test_migration_009_boundary_inclusive.py` pins,
                # which the ownership change must leave alone.
                #
                # Walk session_entries over [block_start, last_observed]
                # joined to session_files for project_path attribution.
                # NULL session_files.project_path collapses to
                # '(unknown)' at the bucket layer — same sentinel as the
                # live writer (_compute_block_totals at
                # bin/_cctally_record.py).
                # Canonicalize range bounds to the same UTC ISO shape
                # ``session_entries.timestamp_utc`` carries on disk so
                # lex compare hits ``idx_entries_timestamp`` instead of
                # SCANning. See ``_canonical_utc_iso_for_index`` for the
                # EXPLAIN QUERY PLAN rationale; mirrors
                # ``get_claude_session_entries`` in
                # bin/_cctally_cache.py.
                entries = cache_ro.execute(
                    "SELECT se.model, se.input_tokens, se.output_tokens, "
                    "       se.cache_create_tokens, se.cache_read_tokens, "
                    "       se.usage_extra_json, se.cost_usd_raw, "
                    "       sf.project_path, se.cache_create_1h_tokens, se.speed "
                    "FROM session_entries se "
                    "LEFT JOIN session_files sf "
                    "  ON sf.path = se.source_path "
                    "WHERE se.timestamp_utc >= ? "
                    "  AND se.timestamp_utc <= ?",
                    (
                        _canonical_utc_iso_for_index(block_start_at),
                        _canonical_utc_iso_for_index(
                            last_observed_at_utc
                        ),
                    ),
                ).fetchall()

                total_in = 0
                total_out = 0
                total_cc = 0
                total_cr = 0
                total_cost = 0.0
                by_model: dict[str, dict[str, Any]] = {}
                by_project: dict[str, dict[str, Any]] = {}
                for (
                    model, in_t, out_t, cc_t, cr_t,
                    extras_json, raw_cost, project_path, cc1h, speed,
                ) in entries:
                    if speed is None and extras_json:
                        speed = json.loads(extras_json).get("speed")
                    usage = claude_usage_dict(   # #195 chokepoint
                        input_tokens=in_t, output_tokens=out_t,
                        cache_creation_tokens=cc_t, cache_read_tokens=cr_t,
                        cache_1h_tokens=cc1h, speed=speed)
                    cost = _calculate_entry_cost(
                        model, usage, mode="auto", cost_usd=raw_cost,
                        # Unknown on purpose (#1231 spec §4.4): this released
                        # migration keeps the amounts it has always written.
                        request_at=None,
                    )
                    total_in += int(in_t or 0)
                    total_out += int(out_t or 0)
                    total_cc += int(cc_t or 0)
                    total_cr += int(cr_t or 0)
                    total_cost += cost

                    proj_key = project_path or "(unknown)"
                    for bucket_key, bucket_dict in (
                        (model, by_model),
                        (proj_key, by_project),
                    ):
                        b = bucket_dict.setdefault(
                            bucket_key,
                            {
                                "input_tokens": 0,
                                "output_tokens": 0,
                                "cache_create_tokens": 0,
                                "cache_read_tokens": 0,
                                "cost_usd": 0.0,
                                "entry_count": 0,
                            },
                        )
                        b["input_tokens"] += int(in_t or 0)
                        b["output_tokens"] += int(out_t or 0)
                        b["cache_create_tokens"] += int(cc_t or 0)
                        b["cache_read_tokens"] += int(cr_t or 0)
                        b["cost_usd"] += cost
                        b["entry_count"] += 1

                conn.execute(
                    "UPDATE five_hour_blocks "
                    "SET total_input_tokens = ?, "
                    "    total_output_tokens = ?, "
                    "    total_cache_create_tokens = ?, "
                    "    total_cache_read_tokens = ?, "
                    "    total_cost_usd = ? "
                    "WHERE id = ?",
                    (
                        total_in, total_out, total_cc, total_cr,
                        total_cost, block_id,
                    ),
                )

                # Replace-all per-(window, model) and per-(window,
                # project) rollup-children. Same pattern as the live
                # writer (DELETE WHERE five_hour_window_key = ? +
                # bulk INSERT). DELETE keyed on window_key (NOT
                # block_id) so the replace-all sweeps any orphans from
                # earlier parent rebuilds.
                conn.execute(
                    "DELETE FROM five_hour_block_models "
                    "WHERE five_hour_window_key = ?",
                    (int(window_key),),
                )
                if by_model:
                    conn.executemany(
                        "INSERT INTO five_hour_block_models "
                        "(block_id, five_hour_window_key, model, "
                        " input_tokens, output_tokens, "
                        " cache_create_tokens, cache_read_tokens, "
                        " cost_usd, entry_count) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        [
                            (
                                int(block_id),
                                int(window_key),
                                model,
                                b["input_tokens"],
                                b["output_tokens"],
                                b["cache_create_tokens"],
                                b["cache_read_tokens"],
                                b["cost_usd"],
                                b["entry_count"],
                            )
                            for model, b in by_model.items()
                        ],
                    )

                conn.execute(
                    "DELETE FROM five_hour_block_projects "
                    "WHERE five_hour_window_key = ?",
                    (int(window_key),),
                )
                if by_project:
                    conn.executemany(
                        "INSERT INTO five_hour_block_projects "
                        "(block_id, five_hour_window_key, "
                        " project_path, "
                        " input_tokens, output_tokens, "
                        " cache_create_tokens, cache_read_tokens, "
                        " cost_usd, entry_count) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        [
                            (
                                int(block_id),
                                int(window_key),
                                proj,
                                b["input_tokens"],
                                b["output_tokens"],
                                b["cache_create_tokens"],
                                b["cache_read_tokens"],
                                b["cost_usd"],
                                b["entry_count"],
                            )
                            for proj, b in by_project.items()
                        ],
                    )

            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    finally:
        cache_ro.close()


# === Region 7g: Stats migration 010_recompute_percent_milestones_dedup_fix ==

@stats_migration("010_recompute_percent_milestones_dedup_fix")
def _010_recompute_percent_milestones_dedup_fix(
    conn: sqlite3.Connection,
) -> None:
    """Recompute ``percent_milestones.cumulative_cost_usd`` +
    ``marginal_cost_usd`` from the now-corrected ``session_entries``.
    Gated on cache migration 001 having applied AND ``sync_cache``
    having repopulated ``session_entries`` since.

    Scope (B2)
    ----------
    A ``percent_milestones`` natural key denotes one durable logical first
    crossing: its first captured cost, logical refs, and alert latch survive
    disposable-index replacement and replay. An explicit audited correction
    may supersede that fact at a higher journal revision. After the upstream
    dedup fix, every historical milestone's ``cumulative_cost_usd`` is
    inflated by the same factor that inflated
    ``weekly_cost_snapshots`` — keeping them as-recorded would leave
    ``percent-breakdown`` showing systematically higher numbers than
    the corrected weekly cost for the same window.

    This migration is the one-time scoped exception. For each row:

      * ``cumulative_cost_usd`` = SUM cost over
        ``[week_start_at_iso, captured_at_utc]`` from the corrected
        ``session_entries``. Sentinel for week_start: prefer
        ``week_start_at`` (ISO); fall back to ``week_start_date``
        normalized to midnight UTC if ``week_start_at IS NULL``
        (legacy rows; same shape as ``weekly_cost_snapshots``).
      * ``marginal_cost_usd`` = ``cumulative - prior.cumulative``,
        where ``prior`` is the immediately lower
        ``percent_threshold`` for the same ``(week_start_date,
        reset_event_id)``. First milestone of a week has
        ``marginal == cumulative``.

    Forward-going behavior is unchanged — new crossings keep their logical
    first-capture semantics. This pre-journal migration only rewrites the
    historical physical rows once.

    Timestamp comparison
    --------------------
    Range bounds normalize through ``_canonical_utc_iso_for_index``
    at the Python boundary so plain lex compare against
    ``timestamp_utc`` hits ``idx_entries_timestamp``. Same rule as
    008/009 and the user-facing read paths in
    ``bin/_cctally_cache.py``.

    Closed interval (V1)
    --------------------
    Same ``<=`` rule as 008/009 — matches the live writer's
    ``iter_entries`` predicate.

    Banner
    ------
    Gated on ``percent_milestones`` non-emptiness (symmetric with
    008's ``snapshot_rows`` and 009's ``block_rows`` gates).

    Spec: docs/superpowers/specs/2026-05-22-ccusage-dedup-parity.md §I3 (B2).
    """
    cache_ro = _open_cache_ro_with_gate_defer()
    try:
        projects_dirs = _resolve_projects_dirs_for_gate()

        milestone_rows = conn.execute(
            "SELECT id, week_start_date, week_start_at, captured_at_utc, "
            "       percent_threshold, reset_event_id "
            "FROM percent_milestones "
            "ORDER BY week_start_date ASC, reset_event_id ASC, "
            "         percent_threshold ASC, id ASC"
        ).fetchall()

        # Pure state-machine gate (cctally-dev#93): no inline G3 block, no
        # default-dir fallback. The resolver classifies an empty
        # ``projects_dirs`` as ``disk_state="absent"`` and decides (row 7
        # DEFER when data_present, row 5 PROCEED otherwise). No body-level
        # recompute guard and NO segment guard (spec D7): every milestone
        # recomputes from surviving ``session_entries`` — a zero-entry
        # segment correctly yields cumulative=0/marginal=0, kept isolated
        # by the ``seg_key`` partitioning of the marginal chain.
        _gate_001_post_ingest_completed(
            cache_ro, projects_dirs, data_present=bool(milestone_rows),
        )

        # SW5-style banner gating via the shared
        # ``_recompute_banner_should_emit`` helper: only print when
        # milestone_rows is non-empty AND the active subcommand is not
        # in ``_BANNER_SUPPRESSED_COMMANDS``. Mirrors 008/009.
        if _recompute_banner_should_emit(
            data_present=bool(milestone_rows)
        ):
            eprint(
                "[cctally] Recomputing percent milestone costs after "
                "dedup fix (one-time; may take 30-60s on heavy "
                "histories)..."
            )

        conn.execute("BEGIN")
        try:
            # Track per-(week_start_date, reset_event_id) the cumulative
            # cost of the immediately-prior threshold in the SAME segment
            # so we can derive marginal = cumulative - prior.cumulative.
            # The ORDER BY week_start_date, reset_event_id, threshold
            # above is what makes this single-pass safe.
            prev_cum_by_segment: dict[tuple[str, int], float] = {}

            for (
                mid, week_start_date, week_start_at, captured_at_utc,
                threshold, reset_event_id,
            ) in milestone_rows:
                # week_start_at preferred; legacy rows fall back to
                # week_start_date treated as midnight UTC (same shape
                # weekly_cost_snapshots writers use when week_start_at
                # is absent).
                if week_start_at:
                    range_start_iso = week_start_at
                elif week_start_date:
                    range_start_iso = f"{week_start_date}T00:00:00+00:00"
                else:
                    # Truly unrecoverable boundary — skip the row, leave
                    # cumulative_cost as-recorded. CHANGELOG notes
                    # parallel to 008's NULL range_*_iso skip.
                    continue

                # Canonicalize range bounds to the same UTC ISO shape
                # ``session_entries.timestamp_utc`` carries on disk so
                # lex compare hits ``idx_entries_timestamp`` instead of
                # SCANning. See ``_canonical_utc_iso_for_index`` for the
                # EXPLAIN QUERY PLAN rationale; mirrors 008/009.
                entries = cache_ro.execute(
                    "SELECT model, input_tokens, output_tokens, "
                    "       cache_create_tokens, cache_read_tokens, "
                    "       usage_extra_json, cost_usd_raw, cache_create_1h_tokens, "
                    "       speed "
                    "FROM session_entries "
                    "WHERE timestamp_utc >= ? AND timestamp_utc <= ?",
                    (
                        _canonical_utc_iso_for_index(range_start_iso),
                        _canonical_utc_iso_for_index(captured_at_utc),
                    ),
                ).fetchall()

                cumulative = 0.0
                for (
                    model, i, o, cc, cr, extras_json, raw, cc1h, speed,
                ) in entries:
                    if speed is None and extras_json:
                        speed = json.loads(extras_json).get("speed")
                    usage = claude_usage_dict(   # #195 chokepoint
                        input_tokens=i, output_tokens=o,
                        cache_creation_tokens=cc, cache_read_tokens=cr,
                        cache_1h_tokens=cc1h, speed=speed)
                    cumulative += _calculate_entry_cost(
                        model, usage, mode="auto", cost_usd=raw,
                        # Unknown on purpose (#1231 spec §4.4): this released
                        # migration keeps the amounts it has always written.
                        request_at=None,
                    )

                seg_key = (week_start_date, int(reset_event_id or 0))
                prior_cum = prev_cum_by_segment.get(seg_key)
                marginal = (
                    cumulative
                    if prior_cum is None
                    else cumulative - prior_cum
                )
                prev_cum_by_segment[seg_key] = cumulative

                conn.execute(
                    "UPDATE percent_milestones "
                    "SET cumulative_cost_usd = ?, "
                    "    marginal_cost_usd = ? "
                    "WHERE id = ?",
                    (cumulative, marginal, mid),
                )

            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    finally:
        cache_ro.close()


@stats_migration("011_budget_milestone_period_keys")
def _migration_budget_milestone_period_keys(conn: sqlite3.Connection) -> None:
    """Add a write-once ``period`` column to the three budget milestone tables
    and include it in each UNIQUE key (issue #137).

    ``budget_milestones``     -> UNIQUE(week_start_at, period, threshold)
    ``codex_budget_milestones`` -> UNIQUE(period_start_at, period, threshold)
    ``projected_milestones``  -> UNIQUE(week_start_at, period, metric, threshold)

    Fixes (1) stale dashboard period labels and (2) the calendar-week /
    calendar-month dedup collision when the 1st of the month lands on the
    configured week-start weekday.

    Historical rows are backfilled to ``period = NULL`` (the "pre-011 unknown
    period" sentinel) rather than a fabricated value, honoring write-once
    milestones. The firing pre-probe matches ``period = ? OR period IS NULL``
    so unknown-period rows never re-fire (no spurious upgrade alert), and the
    dashboard COALESCEs NULL to the vendor-default noun.

    SQLite cannot ALTER an inline UNIQUE in place -> rename-recreate-copy idiom
    (same as migration 005). Idempotent: a table that already has ``period``
    (fresh install where the live CREATE made the new shape, or a prior run) is
    skipped; when all three are present the handler returns and the dispatcher
    central-stamps the marker (#140).
    """
    specs = [
        (
            "budget_milestones",
            """
            CREATE TABLE budget_milestones (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                week_start_at   TEXT    NOT NULL,
                period          TEXT,
                threshold       INTEGER NOT NULL,
                budget_usd      REAL    NOT NULL,
                spent_usd       REAL    NOT NULL,
                consumption_pct REAL    NOT NULL,
                crossed_at_utc  TEXT    NOT NULL,
                alerted_at      TEXT,
                UNIQUE(week_start_at, period, threshold)
            )
            """,
            # (cols copied target<-source) — period omitted from source => NULL
            "id, week_start_at, threshold, budget_usd, spent_usd, "
            "consumption_pct, crossed_at_utc, alerted_at",
        ),
        (
            "codex_budget_milestones",
            """
            CREATE TABLE codex_budget_milestones (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                period_start_at TEXT    NOT NULL,
                period          TEXT,
                threshold       INTEGER NOT NULL,
                budget_usd      REAL    NOT NULL,
                spent_usd       REAL    NOT NULL,
                consumption_pct REAL    NOT NULL,
                crossed_at_utc  TEXT    NOT NULL,
                alerted_at      TEXT,
                UNIQUE(period_start_at, period, threshold)
            )
            """,
            "id, period_start_at, threshold, budget_usd, spent_usd, "
            "consumption_pct, crossed_at_utc, alerted_at",
        ),
        (
            "projected_milestones",
            """
            CREATE TABLE projected_milestones (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                week_start_at   TEXT    NOT NULL,
                period          TEXT,
                metric          TEXT    NOT NULL,
                threshold       INTEGER NOT NULL,
                projected_value REAL    NOT NULL,
                denominator     REAL    NOT NULL,
                crossed_at_utc  TEXT    NOT NULL,
                alerted_at      TEXT,
                UNIQUE(week_start_at, period, metric, threshold)
            )
            """,
            "id, week_start_at, metric, threshold, projected_value, "
            "denominator, crossed_at_utc, alerted_at",
        ),
    ]

    def _has_period(table: str) -> bool:
        cols = {
            str(r[1])
            for r in conn.execute(f"PRAGMA table_info({table})").fetchall()
        }
        return "period" in cols

    def _table_exists(table: str) -> bool:
        return conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
        ).fetchone() is not None

    # Compute needs-rebuild BEFORE any transaction (no deferred-BEGIN-then-read on
    # stats.db — SQLITE_BUSY_SNAPSHOT, migrations-gotchas.md). A spec table that
    # does not exist (e.g. codex_budget_milestones on a DB predating that feature,
    # now that v012 no longer live-creates it — #143) needs no period column.
    pending = [s for s in specs if _table_exists(s[0]) and not _has_period(s[0])]

    if not pending:
        # Fresh install (live CREATE already made the new shape) or prior run.
        return

    conn.execute("BEGIN IMMEDIATE")  # write-lock up front; DDL is first DML
    try:
        for table, create_sql, cols in pending:
            old = f"{table}_old_011"
            conn.execute(f"ALTER TABLE {table} RENAME TO {old}")
            conn.execute(create_sql)
            # period omitted from the SELECT => NULL for every historical row
            conn.execute(
                f"INSERT INTO {table} ({cols}) SELECT {cols} FROM {old}"
            )
            conn.execute(f"DROP TABLE {old}")
        conn.commit()
    except Exception:
        conn.rollback()
        raise


@stats_migration("012_unify_budget_milestones_vendor")
def _migration_unify_budget_milestones_vendor(conn: sqlite3.Connection) -> None:
    """Merge ``codex_budget_milestones`` into a vendor-tagged ``budget_milestones``
    (issue #143).

    ``budget_milestones`` (Claude, keyed ``week_start_at``) and
    ``codex_budget_milestones`` (Codex, keyed ``period_start_at``) are
    structurally identical modulo vendor + key-column name. This migration
    rebuilds ``budget_milestones`` with a ``vendor`` column and the renamed
    ``period_start_at`` key, copies Claude rows (``week_start_at``->``period_start_at``,
    ``vendor='claude'``) and Codex rows (``vendor='codex'``), and drops the Codex
    table. History + ``alerted_at`` + ``period`` are preserved verbatim; the
    write-once ``period`` NULL sentinel is carried as-is. ``id`` is NOT copied
    (AUTOINCREMENT reassigns — the envelope/dispatch ids are composite strings,
    never the row PK).

    State machine (idempotent / partial-state safe): the Claude rebuild and the
    Codex absorb are independently guarded, so a retry after a crash-before-stamp
    (table already unified, Codex maybe gone) is a clean no-op or a Codex-only
    absorb. Reads happen BEFORE BEGIN IMMEDIATE (SQLITE_BUSY_SNAPSHOT).
    """
    def _cols(table: str) -> set:
        return {str(r[1]) for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}

    def _table_exists(table: str) -> bool:
        return conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
        ).fetchone() is not None

    claude_needs_rebuild = "vendor" not in _cols("budget_milestones")
    codex_present = _table_exists("codex_budget_milestones")
    if not claude_needs_rebuild and not codex_present:
        return  # already unified, no Codex leftover -> dispatcher fast-stamps

    new_table = """
        CREATE TABLE budget_milestones (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            vendor          TEXT    NOT NULL,
            period_start_at TEXT    NOT NULL,
            period          TEXT,
            threshold       INTEGER NOT NULL,
            budget_usd      REAL    NOT NULL,
            spent_usd       REAL    NOT NULL,
            consumption_pct REAL    NOT NULL,
            crossed_at_utc  TEXT    NOT NULL,
            alerted_at      TEXT,
            UNIQUE(vendor, period_start_at, period, threshold)
        )
    """
    cols = ("vendor, period_start_at, period, threshold, budget_usd, spent_usd, "
            "consumption_pct, crossed_at_utc, alerted_at")
    conn.execute("BEGIN IMMEDIATE")
    try:
        if claude_needs_rebuild:
            conn.execute("ALTER TABLE budget_milestones RENAME TO budget_milestones_old_012")
            conn.execute(new_table)
            conn.execute(
                f"INSERT INTO budget_milestones ({cols}) "
                "SELECT 'claude', week_start_at, period, threshold, budget_usd, "
                "spent_usd, consumption_pct, crossed_at_utc, alerted_at "
                "FROM budget_milestones_old_012"
            )
            conn.execute("DROP TABLE budget_milestones_old_012")
        if codex_present:
            conn.execute(
                f"INSERT INTO budget_milestones ({cols}) "
                "SELECT 'codex', period_start_at, period, threshold, budget_usd, "
                "spent_usd, consumption_pct, crossed_at_utc, alerted_at "
                "FROM codex_budget_milestones"
            )
            conn.execute("DROP TABLE codex_budget_milestones")
        conn.commit()
    except Exception:
        conn.rollback()
        raise


@stats_migration("013_codex_quota_projection_state")
def _migration_codex_quota_projection_state(conn: sqlite3.Connection) -> None:
    """Create the durable provider-neutral quota projection tables.

    All physical evidence stays in cache.db's ``quota_window_snapshots``.  This
    migration deliberately performs no cache read or data backfill: a later
    full projector transaction creates the interpreted rows from the committed
    physical set.  The schema helper is safe after a crash before central
    stamping, so the dispatcher can retry without duplicate state.
    """
    _cctally_core._apply_quota_projection_schema(conn)


# ── Stats registry FROZEN at the legacy head (DB journal redesign §7.1) ──
# stats.db moved to epoch-rebuild versioning (STATS_INDEX_EPOCH); NO stats
# migration is ever written again — a schema change bumps the epoch instead. This
# module-load assertion fires if a 14th @stats_migration lands, mirroring the
# import-time contiguity check in `_make_migration_decorator`. It runs BEFORE the
# test-injection block below (which registers a 14th ONLY under
# CCTALLY_MIGRATION_TEST_MODE), so the production shape is asserted at exactly 13.
STATS_REGISTRY_FROZEN_HEAD = 13
assert len(_STATS_MIGRATIONS) == STATS_REGISTRY_FROZEN_HEAD, (
    f"stats registry is frozen at {STATS_REGISTRY_FROZEN_HEAD} (DB journal "
    f"redesign §7.1) but has {len(_STATS_MIGRATIONS)} migrations — a new "
    f"@stats_migration was added. Schema changes now bump STATS_INDEX_EPOCH; the "
    f"stats registry is frozen and must not grow."
)


# === Region 8: Test-only migration registration (was bin/cctally:12086-12140) ===

# ──────────────────────────────────────────────────────────────────────
# Test-only migrations — registered ONLY when CCTALLY_MIGRATION_TEST_MODE=1
# AND HARNESS_FAKE_HOME_BASE points at a fixture home. Production runs
# never register these. Numbering is dynamic so the test migrations
# always slot at len(registry)+1 — future-proof against the next real
# migration colliding on the prefix (Codex P2 #8).
# ──────────────────────────────────────────────────────────────────────
if os.environ.get("CCTALLY_MIGRATION_TEST_MODE") == "1":
    if not os.environ.get("HARNESS_FAKE_HOME_BASE"):
        eprint(
            "cctally: CCTALLY_MIGRATION_TEST_MODE=1 set but "
            "HARNESS_FAKE_HOME_BASE is empty; refusing to register "
            "test-only migrations against a non-fixture home."
        )
        sys.exit(2)

    _stats_test_seq = len(_STATS_MIGRATIONS) + 1
    _stats_test_name = f"{_stats_test_seq:03d}_test_failure_injection"

    @stats_migration(_stats_test_name)
    def _test_migration_failure_injection(conn):
        """Test-only migration: raises RuntimeError when test_failure_trigger
        table is non-empty; otherwise it is a no-op (the dispatcher stamps)."""
        if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='test_failure_trigger'"
        ).fetchone() and conn.execute(
            "SELECT 1 FROM test_failure_trigger LIMIT 1"
        ).fetchone():
            raise RuntimeError("test failure injected")
        return

    _cache_test_seq = len(_CACHE_MIGRATIONS) + 1
    _cache_test_name = f"{_cache_test_seq:03d}_test_cache_migration"

    @cache_migration(_cache_test_name)
    def _test_cache_migration(conn):
        """Test-only cache migration: no-op body; the dispatcher stamps."""
        return


# === Region 9: db CLI subcommands (was bin/cctally:19707-20043) ===

def cmd_db_status(args: argparse.Namespace) -> int:
    """Render migration status across both DBs.

    Spec: docs/superpowers/specs/2026-05-06-migration-framework-design.md §4.2.
    Glyphs: ✓ applied, ✗ failed, · pending, ~ skipped.
    """
    # #386: the stats leg now opens under the maintenance-shared replacement
    # protocol, so it can legitimately DECLINE while a repair / quarantine owns
    # the family. Report that the way doctor already reports the cache
    # equivalent (`_open_error`) instead of surfacing a traceback.
    # #787 / #861 D5: every leg reads through the restricted metadata reader
    # (spec 5.12): no recovery, no migration, no created file.
    try:
        stats_status = _db_status_for(
            _cctally_core.DB_PATH, _STATS_MIGRATIONS, "stats.db",
            recover_interrupted_stats=False, metadata_reader=True)
    except sqlite3.DatabaseError as exc:
        stats_status = {
            "path": str(_cctally_core.DB_PATH),
            "user_version": 0,
            "registry_size": len(_STATS_MIGRATIONS),
            "migrations": [],
            "_open_error": _cctally_core.store_refusal_text(exc),
        }
        _db_status_note_refusal(stats_status, exc)
    # #1000 §5.10: the conversations leg opens under the diagnostic read
    # admission and DECLINES while the probe, recovery or another maintenance
    # holder owns the family; report that the same way.
    try:
        conversations_status = _db_status_for(
            _cctally_core.CONVERSATIONS_DB_PATH, _CONVERSATIONS_MIGRATIONS,
            "conversations.db", metadata_reader=True,
        )
    # An admission whose lock file cannot be opened (an unwritable data
    # folder) is a decline as well, never a traceback.
    except (sqlite3.DatabaseError, OSError) as exc:
        conversations_status = {
            "path": str(_cctally_core.CONVERSATIONS_DB_PATH),
            "user_version": 0,
            "registry_size": len(_CONVERSATIONS_MIGRATIONS),
            "migrations": [],
            "_open_error": _cctally_core.store_refusal_text(exc),
        }
        _db_status_note_refusal(conversations_status, exc)
    try:
        cache_status = _db_status_for(
            _cctally_core.CACHE_DB_PATH, _CACHE_MIGRATIONS, "cache.db",
            metadata_reader=True)
    except (sqlite3.DatabaseError, OSError) as exc:
        # A maintenance-owned or refused cache is a decline, reported the way
        # the other legs report theirs, never a traceback.
        cache_status = {
            "path": str(_cctally_core.CACHE_DB_PATH),
            "user_version": 0,
            "registry_size": len(_CACHE_MIGRATIONS),
            "migrations": [],
            "_open_error": _cctally_core.store_refusal_text(exc),
        }
        _db_status_note_refusal(cache_status, exc)
    payload = {
        "schema_version": 1,
        "databases": {
            "stats.db": stats_status,
            "cache.db": cache_status,
            "conversations.db": conversations_status,
        },
    }
    # #997 D10: additive — each detached rebuild worker's state and its
    # read-only classification (the doctor `db.rebuild_worker` kernel).
    payload["rebuildWorkers"] = _db_status_rebuild_workers()
    if getattr(args, "json", False):
        print(json.dumps(payload, indent=2, sort_keys=True))
        return 0
    for db_label in ("stats.db", "cache.db", "conversations.db"):
        info = payload["databases"][db_label]
        skipped_count = sum(1 for m in info["migrations"] if m["status"] == "skipped")
        suffix = f" ({skipped_count} skipped)" if skipped_count else ""
        print(
            f"{db_label} ({info['path']})  "
            f"version {info['user_version']} / {info['registry_size']} known{suffix}"
        )
        if info.get("_open_error"):
            print(f"  (not readable: {info['_open_error']})")
        for m in info["migrations"]:
            line = _db_status_format_row(m)
            print(line)
        print()  # blank line between DBs
    for worker in ("epoch", "heal"):
        info = payload["rebuildWorkers"][worker]
        if info["classification"]["row"] != "idle":
            print(info["classification"]["summary"])
    return 0


def _db_status_note_refusal(status: dict, exc: BaseException) -> None:
    """#787 / #861 Q-W1: a query-layer refusal's reason and detail appear
    only in `--json`, as the additive ``openRefusal`` key; the text output
    prints ``_open_error``, the existing sentence."""
    record = _cctally_core.store_refusal_record(exc)
    if record is not None:
        status["openRefusal"] = record


def _db_status_rebuild_workers() -> dict:
    """``{"epoch": {...}, "heal": {...}}``: each worker's run state and its
    classification, gathered without any lock (#997 D8/D10)."""
    import _cctally_store
    import _lib_doctor

    now_utc = _cctally_core._command_as_of()
    out: dict = {}
    for worker in ("epoch", "heal"):
        try:
            snapshot = _cctally_store.rebuild_worker_snapshot(worker)
        except Exception:  # noqa: BLE001 — a diagnostic never fails status
            snapshot = None
        assessed = _lib_doctor.assess_rebuild_worker(worker, snapshot,
                                                     now_utc)
        details = assessed["details"]
        out[worker] = {
            "state": details["state"],
            "stateUnreadable": details["stateUnreadable"],
            "ledger": details["ledger"],
            "liveness": details["liveness"],
            "pending": details["pending"],
            "recoveredDeaths": details["recoveredDeaths"],
            "classification": {
                "severity": assessed["severity"],
                "row": assessed["row"],
                "summary": assessed["summary"],
                "warnings": assessed["warnings"],
            },
        }
    return out


def _db_status_for(
    db_path: pathlib.Path,
    registry: list[Migration],
    db_label: str,
    *,
    recover_interrupted_stats: bool = True,
    metadata_reader: bool = False,
    diagnostic_session: bool = False,
) -> dict:
    """Build per-DB status dict.

    Tolerates missing tables: cache.db never opened by the framework
    (registry empty in v1) won't have schema_migrations /
    schema_migrations_skipped, so each lookup is wrapped in a try /
    except sqlite3.OperationalError.

    ``metadata_reader`` (#787 / #861 spec 5.12, D5) reads every store
    through ``QueryService.metadata``: ``mode=ro`` under diagnostic
    admission with recovery suppressed, so `db status` never resumes a
    stats recovery, never migrates and never creates a file. A repair
    marker or a pending quarantine refuses before connect; the caller
    reports the refusal as the leg's ``_open_error``.

    ``diagnostic_session`` (spec 5.12, AD22) is Doctor's form: the same rows
    read through a diagnostic query session, which admits a behind, ahead,
    fenced or recovery-pending store read-only and refuses, before any
    connection, what the diagnostic contract cannot read without an effect
    (a WAL-header stats.db, a missing maintenance lock, a data directory
    not established as private).
    """
    if not db_path.exists():
        return _db_status_absent(db_path, registry)
    if metadata_reader or diagnostic_session:
        import _cctally_store_access
        store = {"stats.db": "stats", "cache.db": "cache",
                 "conversations.db": "conversations"}[db_label]
        service = _cctally_store_access.QueryService
        try:
            if metadata_reader:
                with service.metadata(store) as conn:
                    return _db_status_rows(conn, db_path, registry, db_label)
            # #1216 §5.6: a doctor gather's cache keep, when published.
            keep = (_cctally_store_access.DIAGNOSTIC_CACHE_KEEP.get()
                    if store == "cache" else None)
            with service.session(store, policy="diagnostic",
                                 keep=keep) as session:
                return _db_status_rows(session.conn, db_path, registry,
                                       db_label)
        except _cctally_core.StoreUnavailable as exc:
            if exc.reason == "absent" and not os.path.lexists(db_path):
                return _db_status_absent(db_path, registry)
            mapped = _cctally_store_access._command_unavailable(exc)
            if diagnostic_session and mapped is not None:
                # Today's stats maintenance error and text.
                raise mapped from exc
            if (db_label == "conversations.db"
                    and exc.reason in ("maintenance", "recovery_pending")):
                # Today's conversations decline text (#1000 5.10): a held
                # recovery names its remedy rather than "maintenance".
                import _cctally_cache
                raise sqlite3.DatabaseError(
                    _cctally_cache.conversation_ro_decline_reason()) from exc
            # Every other refusal, a not-yet-converted WAL-header stats.db
            # and a missing maintenance lock included (AD22), is this leg's
            # existing unreadable state; the next owner open converts it.
            raise
    if db_path == _cctally_core.DB_PATH:
        # #386: participate in the replacement protocol, and connect `mode=rw`
        # so this diagnostic can never MATERIALISE the very stats.db a
        # quarantine is trying to keep absent. The `exists()` check above is a
        # TOCTOU, not a guarantee: a plain read-write `sqlite3.connect` recreates
        # a file removed in the gap. Reached from `db status` and from
        # `doctor_gather_state`.
        import _cctally_store
        conn = _cctally_store.stats_open_guarded(
            db_path,
            # #778: forward the opener's `cached_statements=0`.
            connect=lambda p, **kw: sqlite3.connect(
                f"file:{p}?mode=rw", uri=True, **kw),
            recover_interruptions=recover_interrupted_stats,
        )
    elif db_label == "conversations.db":
        # #1000 §5.10: the diagnostic read admission (maintenance SHARED for
        # the connection's life, `mode=ro`), so this diagnostic can neither
        # open the family under the pre-rebuild probe's in-place read nor
        # recreate a main file a quarantine just renamed: the `exists()`
        # check above is a TOCTOU, and a plain `sqlite3.connect` recreates a
        # file removed in the gap. A decline raises `sqlite3.DatabaseError`
        # with the readers' existing text, which `cmd_db_status` renders as
        # this leg's `_open_error`.
        import _cctally_cache

        with _cctally_cache.conversation_ro_guarded(timeout=5.0) as conn:
            if conn is None:
                if not os.path.lexists(db_path):
                    return _db_status_absent(db_path, registry)
                raise sqlite3.DatabaseError(
                    _cctally_cache.conversation_ro_decline_reason())
            return _db_status_rows(conn, db_path, registry, db_label)
    else:
        conn = sqlite3.connect(db_path)
    try:
        return _db_status_rows(conn, db_path, registry, db_label)
    finally:
        conn.close()


def _db_status_absent(
    db_path: pathlib.Path, registry: list[Migration],
) -> dict:
    """The status dict for an absent store: every migration pending."""
    return {
        "path": str(db_path),
        "user_version": 0,
        "registry_size": len(registry),
        "migrations": [
            {"seq": m.seq, "name": m.name, "status": "pending"}
            for m in registry
        ],
    }


def _db_status_rows(
    conn: sqlite3.Connection,
    db_path: pathlib.Path,
    registry: list[Migration],
    db_label: str,
) -> dict:
    """The status dict for ``db_path`` read through the open ``conn``."""
    user_version = conn.execute("PRAGMA user_version").fetchone()[0]
    applied_rows, skipped_rows = _db_status_marker_rows(conn, db_label)

    failed_names = _db_status_failed_names_from_log(db_label)
    migrations_out: list[dict] = []
    for m in registry:
        if m.name in skipped_rows:
            ts, reason = skipped_rows[m.name]
            migrations_out.append({
                "seq": m.seq, "name": m.name,
                "status": "skipped",
                "skipped_at": ts,
                "reason": reason,
            })
        elif m.name in applied_rows:
            migrations_out.append({
                "seq": m.seq, "name": m.name,
                "status": "applied",
                "applied_at": applied_rows[m.name],
            })
        elif m.name in failed_names:
            migrations_out.append({
                "seq": m.seq, "name": m.name,
                "status": "failed",
                "last_failure_at": failed_names[m.name],
                "log_path": str(_cctally_core.MIGRATION_ERROR_LOG_PATH),
            })
        else:
            migrations_out.append({
                "seq": m.seq, "name": m.name,
                "status": "pending",
            })
    return {
        "path": str(db_path),
        "user_version": user_version,
        "registry_size": len(registry),
        "migrations": migrations_out,
    }


def _db_status_marker_rows(
    conn: sqlite3.Connection, db_label: str,
) -> "tuple[dict[str, str], dict[str, tuple[str, str | None]]]":
    """The applied (name -> applied_at) and skipped (name -> (skipped_at,
    reason)) migration markers ``conn`` reads, as `db status` names them.

    Tolerates missing tables (e.g., cache.db never opened by framework).
    Aliases legacy unprefixed names to their NNN_ equivalents so a `db
    status` that runs before any open_db()-via-bootstrap rename still
    reports legacy-marker DBs as applied, not pending. The doctor's entry
    census memos read completeness through this same logic (#1216 §5.1).
    """
    aliases = _LEGACY_MARKER_ALIASES_BY_DB.get(db_label, {})
    applied_rows: dict[str, str] = {}
    try:
        for row in conn.execute(
            "SELECT name, applied_at_utc FROM schema_migrations"
        ).fetchall():
            applied_rows[aliases.get(row[0], row[0])] = row[1]
    except sqlite3.OperationalError:
        pass
    skipped_rows: dict[str, tuple[str, str | None]] = {}
    try:
        for row in conn.execute(
            "SELECT name, skipped_at_utc, reason FROM schema_migrations_skipped"
        ).fetchall():
            skipped_rows[row[0]] = (row[1], row[2])
    except sqlite3.OperationalError:
        pass
    return applied_rows, skipped_rows


def _db_status_failed_names_from_log(db_label: str) -> dict[str, str]:
    """Parse migration-errors.log for the most-recent failure per qualified name.

    Returns {migration_name (unqualified): last_failure_iso}. Names whose
    log entries lack the db_label prefix (pre-framework legacy entries)
    are NOT included for cache.db; for stats.db, legacy names like
    `merge_5h_block_duplicates_v1` are bootstrap-renamed at next open
    (via Task 4) so they don't accumulate post-PR.
    """
    if not _cctally_core.MIGRATION_ERROR_LOG_PATH.exists():
        return {}
    out: dict[str, str] = {}
    try:
        content = _cctally_core.MIGRATION_ERROR_LOG_PATH.read_text()
    except Exception:
        return {}
    blocks = [b for b in content.split("\n\n") if b.strip()]
    for block in blocks:
        first_line = block.splitlines()[0] if block.splitlines() else ""
        if not first_line.startswith("[") or "] " not in first_line:
            continue
        ts_part, _, name_part = first_line[1:].partition("] ")
        ts = ts_part.strip()
        qualified = name_part.strip()
        if ":" not in qualified:
            continue
        prefix, _, name = qualified.partition(":")
        if prefix != db_label:
            continue
        out[name] = ts  # later block overrides earlier — most-recent wins
    return out


def _db_status_format_row(m: dict) -> str:
    name = m["name"]
    status = m["status"]
    if status == "applied":
        return f"  ✓ {name:<46} applied {m['applied_at']}"
    if status == "skipped":
        line = f"  ~ {name:<46} skipped {m['skipped_at']}"
        if m.get("reason"):
            line += f"\n                                                Reason: {m['reason']}"
        return line
    if status == "failed":
        return (
            f"  ✗ {name:<46} FAILED last at {m['last_failure_at']}\n"
            f"                                                See {m['log_path']}"
        )
    return f"  · {name:<46} pending"


def _db_resolve_migration_name(name_arg: str) -> tuple[str, str, list[Migration]]:
    """Resolve a name argument to (db_label, unqualified_name, registry).

    Spec §4.1 routing:
      - "stats.db:NNN_…" → stats registry only.
      - "cache.db:NNN_…" → cache registry only.
      - "NNN_…" (bare)  → both; ambiguous if matches both, exit 2.

    Raises:
      LookupError: name not found in any registry (caller exits 1).
      RuntimeError: ambiguous bare name (caller exits 2).
    """
    if name_arg.startswith("stats.db:"):
        unq = name_arg[len("stats.db:"):]
        if any(m.name == unq for m in _STATS_MIGRATIONS):
            return "stats.db", unq, _STATS_MIGRATIONS
        raise LookupError(name_arg)
    if name_arg.startswith("cache.db:"):
        unq = name_arg[len("cache.db:"):]
        if any(m.name == unq for m in _CACHE_MIGRATIONS):
            return "cache.db", unq, _CACHE_MIGRATIONS
        raise LookupError(name_arg)
    if name_arg.startswith("conversations.db:"):
        unq = name_arg[len("conversations.db:"):]
        if any(m.name == unq for m in _CONVERSATIONS_MIGRATIONS):
            return "conversations.db", unq, _CONVERSATIONS_MIGRATIONS
        raise LookupError(name_arg)
    in_stats = any(m.name == name_arg for m in _STATS_MIGRATIONS)
    in_cache = any(m.name == name_arg for m in _CACHE_MIGRATIONS)
    in_conv = any(m.name == name_arg for m in _CONVERSATIONS_MIGRATIONS)
    if (in_stats + in_cache + in_conv) > 1:
        raise RuntimeError(name_arg)
    if in_stats:
        return "stats.db", name_arg, _STATS_MIGRATIONS
    if in_cache:
        return "cache.db", name_arg, _CACHE_MIGRATIONS
    if in_conv:
        return "conversations.db", name_arg, _CONVERSATIONS_MIGRATIONS
    raise LookupError(name_arg)


def _db_path_for_label(db_label: str) -> pathlib.Path:
    if db_label == "stats.db":
        return _cctally_core.DB_PATH
    if db_label == "cache.db":
        return _cctally_core.CACHE_DB_PATH
    if db_label == "conversations.db":
        return _cctally_core.CONVERSATIONS_DB_PATH
    raise ValueError(f"unknown db_label: {db_label}")


def _acquire_db_admin_writer_flocks(
    db_label: str,
    *,
    timeout: float = 15.0,
) -> "list[int] | None":
    """Serialize raw admin mutations for ``db_label`` without affecting others.

    #386: this returned ``[]`` — no lock at all — for every non-cache DB, and
    `db skip` / `db unskip` then ran raw DDL, a raw INSERT/DELETE and
    ``PRAGMA user_version = 0`` against the live stats index. stats.db now takes
    its maintenance lock EXCLUSIVE, which is the regime spec section 3.1 puts
    administrative mutation in.

    #1000 §5.8: conversations.db takes, in the conversation-writer lock order
    (maintenance before the providers, Claude then Codex), its maintenance
    lock SHARED and both provider locks EXCLUSIVE, as every conversation
    writer does, so `db skip` / `db unskip` can neither write the store under
    the pre-rebuild probe's in-place read nor across recovery's quarantine.
    """
    from _lib_cache_writer_lock import acquire_ordered_flocks

    if db_label == "cache.db":
        return acquire_ordered_flocks(
            [
                (_cctally_core.CACHE_LOCK_MAINTENANCE_PATH, fcntl.LOCK_SH),
                (_cctally_core.CACHE_LOCK_PATH, fcntl.LOCK_EX),
            ],
            timeout=timeout,
        )
    if db_label == "stats.db":
        held = acquire_ordered_flocks(
            [(_cctally_core.STATS_LOCK_MAINTENANCE_PATH, fcntl.LOCK_EX)],
            timeout=timeout,
        )
        if held is not None:
            _cctally_core.note_stats_maintenance_acquired()
        return held
    if db_label == "conversations.db":
        return acquire_ordered_flocks(
            [
                (_cctally_core.CONVERSATIONS_LOCK_MAINTENANCE_PATH,
                 fcntl.LOCK_SH),
                (_cctally_core.CONVERSATIONS_LOCK_PATH, fcntl.LOCK_EX),
                (_cctally_core.CONVERSATIONS_LOCK_CODEX_PATH, fcntl.LOCK_EX),
            ],
            timeout=timeout,
        )
    return []


def _release_db_admin_writer_flocks(db_label: str, held: list[int]) -> None:
    if not held:
        return
    from _lib_cache_writer_lock import release_cache_writer_flocks

    if db_label == "stats.db":
        _cctally_core.note_stats_maintenance_released()
    release_cache_writer_flocks(held)


def cmd_db_skip(args: argparse.Namespace) -> int:
    """Mark a migration as skipped.

    Spec §4.3. Bypasses ``open_db()`` (raw ``sqlite3.connect``) so the
    pending migration cannot be triggered en route to recording the
    skip — that defeats the entire point.
    """
    name_arg = args.name
    try:
        db_label, name, _ = _db_resolve_migration_name(name_arg)
    except RuntimeError:
        eprint(
            f"cctally: ambiguous migration name '{name_arg}'; "
            f"qualify as 'stats.db:{name_arg}', 'cache.db:{name_arg}', or 'conversations.db:{name_arg}'"
        )
        return 2
    except LookupError:
        eprint(f"cctally: unknown migration '{name_arg}'.")
        return 1

    path = _db_path_for_label(db_label)
    # Ensure the parent dir exists — fresh-install HOME may not have
    # ~/.local/share/cctally/ yet, and sqlite3.connect() does NOT
    # create parent directories (only the DB file itself).
    path.parent.mkdir(parents=True, exist_ok=True)
    held = _acquire_db_admin_writer_flocks(db_label)
    if held is None:
        eprint(f"cctally: {db_label} is busy; could not record migration skip.")
        return 3
    try:
        if db_label == "stats.db":
            refuse_active_stats_controls(path)
        conn = sqlite3.connect(path)
    except StatsDbMaintenanceError as exc:
        _release_db_admin_writer_flocks(db_label, held)
        eprint(f"cctally: {exc}")
        return 3
    except BaseException:
        _release_db_admin_writer_flocks(db_label, held)
        raise
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_migrations_skipped (
                name           TEXT PRIMARY KEY,
                skipped_at_utc TEXT NOT NULL,
                reason         TEXT
            )
            """
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations "
            "(name TEXT PRIMARY KEY, applied_at_utc TEXT NOT NULL)"
        )
        # Reject if already applied. Also check the legacy unprefixed
        # alias: pre-framework DBs may store the marker under e.g.
        # `merge_5h_block_duplicates_v1` until the next open_db()
        # bootstrap rename. Without this, `db skip 003_…` succeeds
        # against an already-applied legacy-marker DB and leaves the
        # row in BOTH schema_migrations (post-rename) AND
        # schema_migrations_skipped — inconsistent state.
        applied_check_names = [name]
        for legacy, new in _LEGACY_MARKER_ALIASES_BY_DB.get(db_label, {}).items():
            if new == name:
                applied_check_names.append(legacy)
        placeholders = ",".join("?" * len(applied_check_names))
        if conn.execute(
            f"SELECT 1 FROM schema_migrations WHERE name IN ({placeholders})",
            applied_check_names,
        ).fetchone():
            eprint(f"cctally: {name} is already applied; nothing to skip.")
            return 1
        # Reject if already skipped.
        if conn.execute(
            "SELECT 1 FROM schema_migrations_skipped WHERE name = ?", (name,)
        ).fetchone():
            eprint(f"cctally: {name} is already skipped.")
            return 1
        conn.execute(
            "INSERT INTO schema_migrations_skipped "
            "(name, skipped_at_utc, reason) VALUES (?, ?, ?)",
            (name, now_utc_iso(), args.reason),
        )
        conn.commit()
    finally:
        conn.close()
        _release_db_admin_writer_flocks(db_label, held)
    print(f"Skipped: {name}")
    return 0


def cmd_db_unskip(args: argparse.Namespace) -> int:
    """Remove a skip mark.

    Spec §4.4. After deleting the row, writes ``PRAGMA user_version = 0``
    to invalidate the dispatcher's fast path (Codex P1 #1) — without
    this, the unskipped migration would silently never run because
    ``cur_version == len(registry)`` short-circuits on the next open.

    Bypasses ``open_db()`` so the migration about to be unskipped can
    actually run on the next legitimate open, not from inside this
    handler.
    """
    name_arg = args.name
    try:
        db_label, name, _ = _db_resolve_migration_name(name_arg)
    except RuntimeError:
        eprint(
            f"cctally: ambiguous migration name '{name_arg}'; "
            f"qualify as 'stats.db:{name_arg}', 'cache.db:{name_arg}', or 'conversations.db:{name_arg}'"
        )
        return 2
    except LookupError:
        eprint(f"cctally: unknown migration '{name_arg}'.")
        return 1

    path = _db_path_for_label(db_label)
    # If the DB file doesn't even exist, the migration cannot have been
    # skipped. Avoid creating an empty stats.db / cache.db just to print
    # the no-op message (sqlite3.connect would create the file
    # otherwise — leaving stale empty DBs around for fresh-install
    # users who poke at unskip).
    if not path.exists():
        print(f"cctally: {name} is not skipped; nothing to do.")
        return 0
    held = _acquire_db_admin_writer_flocks(db_label)
    if held is None:
        eprint(f"cctally: {db_label} is busy; could not remove migration skip.")
        return 3
    try:
        if db_label == "stats.db":
            refuse_active_stats_controls(path)
        conn = sqlite3.connect(path)
    except StatsDbMaintenanceError as exc:
        _release_db_admin_writer_flocks(db_label, held)
        eprint(f"cctally: {exc}")
        return 3
    except BaseException:
        _release_db_admin_writer_flocks(db_label, held)
        raise
    try:
        try:
            cur = conn.execute(
                "DELETE FROM schema_migrations_skipped WHERE name = ?", (name,)
            )
        except sqlite3.OperationalError:
            # Table doesn't exist → nothing was ever skipped.
            print(f"cctally: {name} is not skipped; nothing to do.")
            return 0
        if cur.rowcount == 0:
            print(f"cctally: {name} is not skipped; nothing to do.")
            return 0
        # Invalidate the fast path so the dispatcher re-walks (Codex P1 #1).
        conn.execute("PRAGMA user_version = 0")
        if db_label in _FENCED_DB_LABELS:
            # #1068 D3: the ledger lost a row, so a later digest can equal an
            # earlier one; the incarnation id changes in the same commit.
            _rotate_store_incarnation_id(conn, db_label)
        conn.commit()
    finally:
        conn.close()
        _release_db_admin_writer_flocks(db_label, held)
    print(f"Unskipped: {name} (will run on next open).")
    return 0


def cmd_db_recover(args: argparse.Namespace) -> int:
    """Revert a version-ahead cache.db to this binary's known schema head (#145).

    cache.db is fully re-derivable (except Antigravity calls whose source
    Antigravity has deleted, which the revert keeps), so `--db cache` heals
    without --yes.

    **`--db stats` is retired and this function never repairs it.** The body
    below exits 2 and points at `db rebuild --db stats`, so the two sentences
    this docstring used to carry — that stats.db holds rows nothing can
    re-derive, and that `--db stats` requires an explicit --yes and honors the
    #146 prod guard — described a code path that no longer exists. Both are
    replaced here rather than corrected, because neither is true of the
    shipped command: with retained journal data stats.db is a disposable
    index that a version mismatch self-heals by rebuilding from the journal,
    and on a pre-cutover install with no retained journal data — whose
    stats.db may be the only copy of its recorded history — trim-and-revert
    was never the safe answer either; `db repair --db stats --yes` is.

    Bypasses open_db()/open_cache_db() (raw connect) so it never re-triggers
    the dispatcher. Idempotent: a no-op when the DB is not ahead.
    """
    which = args.db  # "cache" | "stats"
    if which == "stats":
        # RETIRED (DB journal redesign §7.1). stats.db is now a disposable
        # journal index — a version mismatch resolves by rebuild, not by
        # trim-and-revert. The old trim path would mangle an epoch-stamped DB
        # (user_version 1000 > 13 looks "version-ahead" to the legacy registry).
        # Point the operator at the rebuild surface instead.
        eprint(
            "cctally: `db recover --db stats` is retired — stats.db is now a "
            "disposable index materialized from the append-only journal, so a "
            "version mismatch self-heals by rebuild rather than trim-and-revert. "
            "Run `cctally db rebuild --db stats` to rebuild it from the journal."
        )
        return 2
    path, registry, label = (
        _cctally_core.CACHE_DB_PATH, _CACHE_MIGRATIONS, "cache.db")

    # Absent file → nothing to recover; do NOT connect (sqlite3.connect would
    # create an empty DB file — mirrors cmd_db_unskip).
    if not path.exists():
        print(f"cctally: {label} not present; nothing to recover.")
        return 0

    held = _acquire_db_admin_writer_flocks(label)
    if held is None:
        eprint("cctally: cache.db writer busy; could not recover schema state.")
        return 3
    try:
        conn = sqlite3.connect(path)
    except BaseException:
        _release_db_admin_writer_flocks(label, held)
        raise
    try:
        cur_version = conn.execute("PRAGMA user_version").fetchone()[0]
        head = len(registry)
        if cur_version <= head:
            print(
                f"cctally: {label} is at version {cur_version} "
                f"(≤ known {head}); nothing to recover."
            )
            return 0
        # `--db stats` returned early above (retired, §7.1), so control only
        # reaches here for cache.db: re-derivable, healed in place with no --yes
        # and no #146 prod guard (the dispatcher's opt-in auto-heal already covers
        # it). The former `which == "stats"` prod-guard + --yes gates were dead
        # after the retirement and have been removed.
        info = _recover_version_ahead(conn, registry, label)
        print(
            f"cctally: reverted {label} v{info['reverted_from']} → "
            f"v{info['reverted_to']}, dropped {info['trimmed']} unknown marker(s)."
        )
        return 0
    finally:
        conn.close()
        _release_db_admin_writer_flocks(label, held)


def _db_backup_timestamp() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _repair_marker_path(path: pathlib.Path) -> pathlib.Path:
    return path.with_name(f"{path.name}.repairing")


def _keeper_yield_request_path(path: pathlib.Path) -> pathlib.Path:
    """#901 W9 (Q15): the store-scoped request that makes every process's
    idle checkpoint keeper (`_lib_wal_checkpoint`) close. Its owner record is
    the repair marker's, written, read and checked for liveness the same way."""
    return path.with_name(f"{path.name}.keeper-yield")


_REPAIR_OWNER_VERSION = 1
_REPAIR_OWNER_UNKNOWN_IDENTITY_LEASE_SECONDS = 30 * 60


@dataclass(frozen=True)
class RepairMarkerClaim:
    marker: pathlib.Path
    claim_id: str


def _pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except (ProcessLookupError, OverflowError):
        # OverflowError: a PID beyond a C int (a legacy or corrupt record)
        # names no process (#787 / #861 round 9 F9).
        return False
    except PermissionError:
        return True
    return True


def _process_start_identity(pid: int) -> "str | None":
    """Return a kernel-derived process-start identity for PID-reuse defense."""
    if pid <= 0:
        return None
    proc_stat = pathlib.Path(f"/proc/{pid}/stat")
    try:
        raw = proc_stat.read_text()
        # Field 2 is parenthesized and may contain spaces. Fields after the
        # final ')' begin at field 3; process starttime is field 22.
        tail = raw.rsplit(")", 1)[1].strip().split()
        if len(tail) >= 20:
            return f"proc:{tail[19]}"
    except (OSError, IndexError):
        pass
    try:
        result = subprocess.run(
            ["ps", "-o", "lstart=", "-p", str(pid)],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            check=False,
            env={**os.environ, "LC_ALL": "C", "TZ": "UTC"},
        )
    except OSError:
        return None
    started = " ".join(result.stdout.split())
    return f"ps:{started}" if result.returncode == 0 and started else None


def _encode_repair_owner(
    *,
    pid: int,
    process_start: str,
    claim_id: str,
    created_ns: "int | None" = None,
) -> str:
    return json.dumps(
        {
            "version": _REPAIR_OWNER_VERSION,
            "pid": pid,
            "process_start": process_start,
            "claim_id": claim_id,
            "created_ns": time.time_ns() if created_ns is None else created_ns,
        },
        sort_keys=True,
        separators=(",", ":"),
    ) + "\n"


#: #1020: the record file inside a directory-form owner record, and how many
#: times a reader resolves and reads it before reporting it unreadable.
_OWNER_RECORD_FILE_NAME = "owner"
_OWNER_RECORD_READ_ATTEMPTS = 3


def _owner_record_file(marker: pathlib.Path) -> pathlib.Path:
    """Return the file that holds ``marker``'s owner record (#1020).

    A marker published where hard links work is the record itself; one
    published on a volume without them is a directory holding ``owner``. A
    failed ``lstat`` resolves to the marker, so the read fails as before."""
    try:
        st = os.lstat(marker)
    except OSError:
        return marker
    if stat.S_ISDIR(st.st_mode):
        return marker / _OWNER_RECORD_FILE_NAME
    return marker


def _read_owner_record_text(
    marker: pathlib.Path,
) -> "tuple[str, pathlib.Path] | None":
    """Read ``marker``'s owner record; return its stripped text and the file
    read, or ``None`` when it cannot be read.

    A read that finds the other form (``IsADirectoryError`` /
    ``NotADirectoryError``) means one owner released the record and another
    published it in the other form between the ``lstat`` and the read, so the
    record is resolved and read again, a bounded number of times. Bytes that
    are not UTF-8 decode with replacement (#1220), so such a record is judged
    by its owner fields like any other instead of raising."""
    for _attempt in range(_OWNER_RECORD_READ_ATTEMPTS):
        record = _owner_record_file(marker)
        try:
            return record.read_text(
                encoding="utf-8", errors="replace").strip(), record
        except (IsADirectoryError, NotADirectoryError):
            continue
        except OSError:
            return None
    return None


def _decode_repair_owner(raw: str) -> "dict[str, Any] | None":
    def legacy_owner() -> "dict[str, Any] | None":
        # Legacy markers contained only a PID. They remain live for a bounded
        # lease when that PID exists, preventing a reused PID from wedging the
        # database forever.
        try:
            return {
                "version": 0,
                "pid": int(raw),
                "process_start": None,
                "claim_id": None,
            }
        except ValueError:
            return None
    try:
        decoded = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return legacy_owner()
    if not isinstance(decoded, dict):
        return legacy_owner()
    if (
        decoded.get("version") != _REPAIR_OWNER_VERSION
        or not isinstance(decoded.get("pid"), int)
        or not isinstance(decoded.get("process_start"), str)
        or not decoded["process_start"]
        or not isinstance(decoded.get("claim_id"), str)
        or not decoded["claim_id"]
    ):
        return None
    return decoded


def _read_repair_owner_record(
    marker: pathlib.Path,
) -> "tuple[dict[str, Any] | None, pathlib.Path | None]":
    read = _read_owner_record_text(marker)
    if read is None:
        return None, None
    raw, record = read
    return _decode_repair_owner(raw), record


def _read_repair_owner(marker: pathlib.Path) -> "dict[str, Any] | None":
    return _read_repair_owner_record(marker)[0]


@functools.lru_cache(maxsize=1)
def _darwin_pidinfo():
    """Load libproc only on the Darwin marker path."""
    import ctypes
    try:
        pidinfo = ctypes.CDLL("/usr/lib/libproc.dylib").proc_pidinfo
    except (AttributeError, OSError):
        return None
    pidinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64,
                        ctypes.c_void_p, ctypes.c_int]
    pidinfo.restype = ctypes.c_int
    return pidinfo


def _darwin_process_token(pid: int) -> tuple[int, int] | None:
    """Fresh kernel start time, used only to reuse a verified ps identity."""
    if sys.platform != "darwin":
        return None
    import ctypes
    import struct
    pidinfo = _darwin_pidinfo()
    if pidinfo is None:
        return None
    # <sys/proc_info.h> PROC_PIDTBSDINFO (3), struct proc_bsdinfo:
    # pbi_pid at byte 12, pbi_start_tvsec/tvusec the final two uint64s.
    info = ctypes.create_string_buffer(136)
    if pidinfo(pid, 3, 0, info, len(info)) != len(info):
        return None
    if struct.unpack_from("=I", info, 12)[0] != pid:
        return None
    seconds, micros = struct.unpack_from("=QQ", info, 120)
    return (seconds, micros) if seconds and micros < 1_000_000 else None


# #1101: only successful comparisons, never a cached liveness verdict.
# Concurrent probes can cost a redundant ps, but every hit must match the
# entire claim and a fresh kernel token, even after an unobserved exit.
_VERIFIED_REPAIR_STARTS: dict[pathlib.Path, tuple] = {}


def _repair_owner_start(record, owner, expected_start, pid):
    token = (_darwin_process_token(pid)
             if expected_start.startswith("ps:") else None)
    proof = (pid, owner["claim_id"], expected_start, token)
    if token is not None and _VERIFIED_REPAIR_STARTS.get(record) == proof:
        return expected_start
    actual = _process_start_identity(pid)
    if (token is not None and actual == expected_start
            and _darwin_process_token(pid) == token):
        # Bound retention even in a process opening many distinct stores.
        if len(_VERIFIED_REPAIR_STARTS) >= 16:
            _VERIFIED_REPAIR_STARTS.clear()
        _VERIFIED_REPAIR_STARTS[record] = proof
    return actual


def _repair_marker_is_live(marker: pathlib.Path) -> "tuple[bool, str]":
    owner, record = _read_repair_owner_record(marker)
    if owner is None:
        return False, "malformed owner record"
    pid = int(owner["pid"])
    if not _pid_is_alive(pid):
        return False, f"owner pid {pid} is not running"
    expected_start = owner.get("process_start")
    if expected_start:
        actual_start = _repair_owner_start(record, owner, expected_start, pid)
        if actual_start is not None:
            if actual_start == expected_start:
                return True, f"pid {pid}"
            return False, f"pid {pid} was reused"
    # #1020: the lease is the age of the record file that was read, never a
    # directory marker's own mtime (an AppleDouble companion moves it); a
    # record file gone since the read was released and is not live.
    try:
        age_seconds = max(0.0, time.time() - record.stat().st_mtime)
    except OSError:
        return False, "owner record disappeared"
    if age_seconds <= _REPAIR_OWNER_UNKNOWN_IDENTITY_LEASE_SECONDS:
        return True, f"pid {pid} (identity unavailable; bounded lease)"
    return False, f"pid {pid} owner identity lease expired"


# --------------------------------------------------------------------------
# #1220: what a stats.db control file means
# --------------------------------------------------------------------------

class StatsControl(NamedTuple):
    """One stats.db control file as its inspector read it (#1220 spec 6.1).

    ``state`` is ``absent``, ``live`` (a marker's owner is running),
    ``resumable`` (a record an ordinary open can finish), ``stranded``
    (nothing will ever clear it; for a record ``reason`` is ``invalid`` or
    ``unresumable``) or ``unverifiable`` (an `OSError` that proves nothing).
    ``record`` is the decoded pending record when it loads."""

    kind: str
    state: str
    reason: "str | None" = None
    record: "dict | None" = None


def _entry_present(path: pathlib.Path) -> bool:
    """`Path.exists()`, except that a lookup which fails with anything but
    "not found" raises: such an answer is never "absent" (#1220)."""
    try:
        os.stat(path)
    except (FileNotFoundError, NotADirectoryError):
        return False
    return True


def _entry_identity(path: pathlib.Path) -> "tuple[int, int, int] | None":
    try:
        st = os.lstat(path)
    except OSError:
        return None
    return st.st_dev, st.st_ino, st.st_mtime_ns


def inspect_stats_repair_marker(path=None) -> StatsControl:
    """What the repair marker beside stats.db (``path``, default the live
    one) means. Takes no lock, writes nothing, never raises. Liveness may
    start ``ps``.

    The record is read strictly first, because the shared reader reports an
    unreadable record as a malformed one. A verdict other than ``live`` holds
    only for the record that was read, so one replaced meanwhile is judged
    again."""
    kind = "repair_marker"
    marker = _repair_marker_path(
        pathlib.Path(_cctally_core.DB_PATH if path is None else path))
    try:
        for _attempt in range(_OWNER_RECORD_READ_ATTEMPTS):
            if not _entry_present(marker):
                return StatsControl(kind, "absent")
            record = _owner_record_file(marker)
            identity = _entry_identity(record)
            try:
                record.read_bytes()
            except (FileNotFoundError, IsADirectoryError, NotADirectoryError):
                pass  # no owner file, or replaced meanwhile: decided below
            if _repair_marker_is_live(marker)[0]:
                return StatsControl(kind, "live")
            if (_entry_present(marker)
                    and _owner_record_file(marker) == record
                    and _entry_identity(record) == identity):
                return StatsControl(kind, "stranded")
    except Exception:  # noqa: BLE001 — an inspector never raises
        pass
    return StatsControl(kind, "unverifiable")


def inspect_pending_quarantine(path=None) -> StatsControl:
    """What the pending quarantine record beside stats.db means. Takes no
    lock, writes nothing, never raises.

    ``resumable`` is what `_quarantine_db_family_strict` can finish: every
    recorded member is at exactly one of source and incident. An empty member
    list and an incident directory that does not exist yet qualify."""
    kind = "pending_quarantine"
    path = pathlib.Path(_cctally_core.DB_PATH if path is None else path)
    pending = _quarantine_pending_path(path)
    try:
        if not _entry_present(pending):
            return StatsControl(kind, "absent")
        pending.read_bytes()
    except FileNotFoundError:
        return StatsControl(kind, "absent")
    except OSError:
        return StatsControl(kind, "unverifiable")
    try:
        record = _load_pending_quarantine(path)
    except Exception as exc:  # noqa: BLE001 — see `invalid`
        cause = exc.__cause__
        if isinstance(cause, OSError) and cause.errno is not None:
            return StatsControl(kind, "unverifiable")
        return StatsControl(kind, "stranded", "invalid")
    if record is None:
        return StatsControl(kind, "absent")
    incident = pathlib.Path(record["incidentPath"])
    try:
        resumable = all(
            _entry_present(path.with_name(name))
            != _entry_present(incident / name)
            for name in record["members"])
    except OSError:
        return StatsControl(kind, "unverifiable", record=record)
    if resumable:
        return StatsControl(kind, "resumable", record=record)
    return StatsControl(kind, "stranded", "unresumable", record)


def stats_maintenance_lock_refused() -> bool:
    """True when ``stats.db.maintenance.lock`` exists and a non-blocking
    shared probe is refused. Read-only: no ``O_CREAT``, never waits."""
    try:
        fd = os.open(str(_cctally_core.STATS_LOCK_MAINTENANCE_PATH), os.O_RDONLY)
    except OSError:
        return False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        except OSError:
            return False
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


def stats_maintenance_held_elsewhere() -> bool:
    """True when another command holds stats.db maintenance now. A recovery
    file seen then belongs to that command: `db unblock` keeps the leftover in
    place through its whole rebuild (#1220)."""
    return (not _cctally_core.holds_stats_maintenance()
            and stats_maintenance_lock_refused())


def stats_control_message(control: StatsControl) -> "str | None":
    """What a command says when ``control`` keeps it out of stats.db and
    waiting will not help (#1220 spec 6.6); None for an absent control and
    for a running repair, which keeps the maintenance text."""
    if control.state not in ("stranded", "unverifiable", "resumable"):
        return None
    import _lib_doctor
    if control.state == "unverifiable":
        name = pathlib.Path(_cctally_core.DB_PATH)
        name = (_repair_marker_path(name) if control.kind == "repair_marker"
                else _quarantine_pending_path(name)).name
        return ("a stats.db recovery file could not be read. "
                + _lib_doctor.stats_control_unreadable_advice(name))
    if control.state == "resumable":
        summary = "an interrupted stats.db recovery is pending."
    elif control.kind == "repair_marker":
        summary = "stats.db is blocked by an interrupted repair."
    else:
        summary = "stats.db is blocked by an interrupted recovery."
    return f"{summary} {_lib_doctor.STATS_UNBLOCK_ADVICE}"


def _guided_stats_error(control: StatsControl) -> StatsDbMaintenanceError:
    """The typed error for a present ``control``: today's repair text for a
    live marker, `stats_control_message` otherwise."""
    message = stats_control_message(control)
    error = StatsDbMaintenanceError(message)
    error.guidance = message
    return error


_STATS_CONTROL_INSPECTORS = {
    "repair_marker": lambda path: inspect_stats_repair_marker(path),
    "pending_quarantine": lambda path: inspect_pending_quarantine(path),
}


def stats_control_error(
    default: "str | None" = None, *, path=None,
    kinds: "tuple[str, ...]" = ("repair_marker", "pending_quarantine"),
) -> StatsDbMaintenanceError:
    """The error for an open that a control of ``kinds`` refused (#1220 spec
    6.4): the guidance when the first one present is stranded or could not be
    read, else ``default`` (None is the repair text).

    A marker's liveness may start ``ps``, so an authority without LAUNCH (a
    dashboard request) always gets ``default``."""
    if _cctally_core.has_capability("LAUNCH"):
        for kind in kinds:
            control = _STATS_CONTROL_INSPECTORS[kind](path)
            if control.state in ("stranded", "unverifiable"):
                return _guided_stats_error(control)
            if control.state != "absent":
                break
    return StatsDbMaintenanceError(default)


def refuse_active_stats_controls(path=None) -> None:
    """Raise when a repair marker or a pending quarantine record is beside
    stats.db (#1220 spec 6.3), in any state.

    For a caller that would build or create a stats.db: the old main file may
    already be in the record's incident, and with a new one beside it the
    record can never resume. Only `db unblock`'s own rebuild passes its
    marker (`owning_stats_controls`). Some callers hold no maintenance lock;
    while another command holds it, they are told to wait for that one."""
    controls = [] if stats_marker_owned() else [
        inspect_stats_repair_marker(path)]
    controls.append(inspect_pending_quarantine(path))
    for control in controls:
        if control.state == "absent":
            continue
        if control.state != "live" and stats_maintenance_held_elsewhere():
            import _cctally_store
            raise StatsDbMaintenanceError(
                _cctally_store._stats_open_maintenance_timeout_message())
        raise _guided_stats_error(control)


def _remove_owner_record(marker: pathlib.Path) -> None:
    """Remove ``marker``'s owner record in either form (#1020).

    A file (by ``lstat``, so a symlink is never followed) is unlinked. A
    directory is renamed to a unique private tomb, the one step readers
    observe; the parent is fsynced; only then is the tomb deleted, best effort.
    An already-absent marker is not an error. An error at the parent fsync
    propagates after the name is gone and leaves the tomb, so cleanup never
    precedes the barrier."""
    try:
        st = os.lstat(marker)
    except (FileNotFoundError, NotADirectoryError):
        return
    tomb = None
    try:
        if stat.S_ISDIR(st.st_mode):
            tomb = marker.with_name(
                f".{marker.name}.{os.getpid()}-{time.time_ns()}-"
                f"{os.urandom(4).hex()}.removed"
            )
            os.rename(marker, tomb)
        else:
            os.unlink(marker)
    except FileNotFoundError:
        return
    _fsync_directory(marker.parent)
    if tomb is not None:
        shutil.rmtree(tomb, ignore_errors=True)


def _open_owner_record_lock_fd(marker: pathlib.Path) -> int:
    """Open (creating) ``<marker>.lock``, the removal lock's file (#1020),
    with the maintenance-lock idiom of
    ``_cctally_cache._open_maintenance_lock_fd``; the caller owns the fd."""
    lock_path = marker.with_name(f"{marker.name}.lock")
    flags = os.O_RDWR | os.O_CREAT | os.O_APPEND | getattr(os, "O_CLOEXEC", 0)
    try:
        return os.open(lock_path, flags, 0o666)
    except FileNotFoundError:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        return os.open(lock_path, flags, 0o666)


@contextlib.contextmanager
def _owner_record_removal_lock(marker: pathlib.Path) -> "Iterator[None]":
    """Hold ``<marker>.lock`` exclusive for one removal of ``marker`` (#1020).

    Every remover (both stale reclaimers, both releases) holds it across its
    absence check, read, judgment and removal, so the record it judged is the
    one it removes: while a record is present only a removal (which waits
    here) or nothing can change it, because publication needs the name
    absent. Publication never takes it. It is a leaf: nothing is acquired
    under it, and no caller holding it calls anything that takes it again
    (``flock`` conflicts between two descriptors of one process). Opened with
    the maintenance-lock idiom of ``_cctally_cache._open_maintenance_lock_fd``,
    on its own descriptor per acquisition."""
    fd = _open_owner_record_lock_fd(marker)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _owner_record_absent(marker: pathlib.Path) -> bool:
    """Whether ``marker``'s name is absent, by ``lstat`` (a dangling symlink
    is present). Only ``FileNotFoundError`` / ``NotADirectoryError`` prove
    absence; every other lookup error propagates, never read as absence."""
    try:
        os.lstat(marker)
    except (FileNotFoundError, NotADirectoryError):
        return True
    return False


def _remove_stale_repair_marker(path: pathlib.Path) -> "tuple[bool, str]":
    """Remove a provably stale marker; the caller owns maintenance-exclusive."""
    marker = _repair_marker_path(path)
    try:
        with _owner_record_removal_lock(marker):
            if _owner_record_absent(marker):
                return True, ""
            live, reason = _repair_marker_is_live(marker)
            if live:
                return False, f"another {path.name} repair owns {marker} ({reason})"
            _remove_owner_record(marker)
    except OSError as exc:
        return False, f"could not remove stale repair marker {marker}: {exc}"
    return True, reason


def _claim_repair_marker(
    path: pathlib.Path,
) -> "tuple[RepairMarkerClaim | None, str]":
    """Atomically publish a complete owner record; reclaim stale ownership."""
    return _claim_owner_record(
        _repair_marker_path(path),
        lambda: _remove_stale_repair_marker(path),
        owner="repair-owner",
        record="repair marker",
    )


def _publish_owner_record_link(temp: pathlib.Path, marker: pathlib.Path) -> None:
    """Hard-link the private record ``temp`` onto ``marker`` (#1020).

    While ``PYTEST_CURRENT_TEST`` is set, ``CCTALLY_TEST_OWNER_RECORD_LINK_ERRNO``
    names an errno the link raises instead, so a child-process test can stand
    in for a volume without hard links through the same classification a real
    ``link(2)`` refusal takes. Production never reads it."""
    if os.environ.get("PYTEST_CURRENT_TEST"):
        name = os.environ.get("CCTALLY_TEST_OWNER_RECORD_LINK_ERRNO")
        if name:
            code = getattr(errno, name)
            raise OSError(code, os.strerror(code), str(temp), None, str(marker))
    os.link(temp, marker)


def _trace_owner_record_publication(marker: pathlib.Path, form: str) -> None:
    """Test-only (#1020): record which form (``file`` or ``directory``)
    published ``marker``, as ``<marker name> <form>`` lines appended to the
    file ``CCTALLY_TEST_OWNER_RECORD_TRACE`` names, only while
    ``PYTEST_CURRENT_TEST`` is set."""
    if not os.environ.get("PYTEST_CURRENT_TEST"):
        return
    trace = os.environ.get("CCTALLY_TEST_OWNER_RECORD_TRACE")
    if not trace:
        return
    with open(trace, "a", encoding="utf-8") as fh:
        fh.write(f"{marker.name} {form}\n")


#: #1020: a directory-form publication whose rename finds the marker name
#: taken — a populated directory (``EEXIST`` / ``ENOTEMPTY``) or a file
#: (``ENOTDIR``) — is contention, handled as ``FileExistsError`` on a link.
_OWNER_RECORD_RENAME_CONTENTION = frozenset({
    errno.EEXIST, errno.ENOTEMPTY, errno.ENOTDIR,
})


def _owner_record_link_unsupported(exc: OSError) -> bool:
    """Whether a link failed because the volume has no hard links (#1020;
    #1048 asks it for ``db backup`` too): ``ENOTSUP`` / ``EOPNOTSUPP``
    anywhere, ``ENOSYS`` from a FUSE filesystem that implements no link
    (Linux before 6.15), and ``EPERM`` on Linux, where ``link(2)`` documents
    it for filesystems without hard links (vfat, exfat). Every other errno,
    macOS ``EPERM`` included, is a real failure."""
    if exc.errno in (errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS):
        return True
    return exc.errno == errno.EPERM and sys.platform.startswith("linux")


def _publish_owner_record_directory(
    marker: pathlib.Path, payload: bytes, claim_id: str,
) -> bool:
    """Publish ``payload`` at ``marker`` as a directory holding ``owner``
    (#1020), for a volume without hard links; ``False`` when the name is taken.

    The record is written and fsynced inside a private directory, which is
    fsynced and renamed onto the marker: rename(2) never replaces a populated
    directory, so the record is complete or absent and exactly one claimant
    wins, as with the hard link. The private directory never outlives the
    attempt."""
    private = marker.with_name(f".{marker.name}.{claim_id}.d")
    os.mkdir(private, 0o700)
    try:
        fd = os.open(
            private / _OWNER_RECORD_FILE_NAME,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL,
            0o600,
        )
        try:
            os.write(fd, payload)
            os.fsync(fd)
        finally:
            os.close(fd)
        _fsync_directory(private)
        try:
            os.rename(private, marker)
        except OSError as exc:
            if exc.errno in _OWNER_RECORD_RENAME_CONTENTION:
                return False
            raise
        _fsync_directory(marker.parent)
        return True
    finally:
        try:
            os.lstat(private)
        except OSError:
            pass
        else:
            shutil.rmtree(private, ignore_errors=True)


def _claim_owner_record(
    marker: pathlib.Path,
    remove_stale: "Callable[[], tuple[bool, str]]",
    *,
    owner: str,
    record: str,
) -> "tuple[RepairMarkerClaim | None, str]":
    """Publish ``marker`` with a complete owner record by exclusive create.

    The repair marker's discipline, shared with #901's keeper-yield request:
    the record is written and fsynced under a private name and linked into
    place, so it is complete or absent; an existing record is replaced only
    when ``remove_stale`` proves its owner dead or its pid reused. Where the
    volume has no hard links (#1020) the same record is published as a
    directory holding it (`_publish_owner_record_directory`); the hard link
    is tried first on every claim."""
    process_start = _process_start_identity(os.getpid())
    if process_start is None:
        raise OSError(f"could not establish {owner} process identity")
    # #1020: the removal lock's file exists before the record does, so this
    # claim's release never needs a new directory entry (a full disk would
    # otherwise leave this process's own record behind). Creating it is not
    # taking the lock; publication never takes it.
    os.close(_open_owner_record_lock_fd(marker))
    for _attempt in range(3):
        claim_id = f"{os.getpid()}-{time.time_ns()}-{os.urandom(8).hex()}"
        temp = marker.with_name(f".{marker.name}.{claim_id}.tmp")
        payload = _encode_repair_owner(
            pid=os.getpid(),
            process_start=process_start,
            claim_id=claim_id,
        )
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.write(fd, payload.encode("utf-8"))
            os.fsync(fd)
        finally:
            os.close(fd)
        try:
            link_unsupported = False
            try:
                _publish_owner_record_link(temp, marker)
            except FileExistsError:
                removed, reason = remove_stale()
                if not removed:
                    return None, reason
                continue
            except OSError as exc:
                if not _owner_record_link_unsupported(exc):
                    raise
                link_unsupported = True
            if link_unsupported:
                # #1020: no hard links here (exFAT); publish the same
                # complete record as a directory, by an exclusive rename.
                if not _publish_owner_record_directory(
                    marker, payload.encode("utf-8"), claim_id,
                ):
                    removed, reason = remove_stale()
                    if not removed:
                        return None, reason
                    continue
                _trace_owner_record_publication(marker, "directory")
            else:
                _fsync_directory(marker.parent)
                _trace_owner_record_publication(marker, "file")
            return RepairMarkerClaim(marker=marker, claim_id=claim_id), ""
        finally:
            try:
                temp.unlink()
            except FileNotFoundError:
                pass
    return None, f"could not claim {record} {marker}"


def _release_repair_marker(path: pathlib.Path, claim: RepairMarkerClaim) -> None:
    marker = _repair_marker_path(path)
    with _owner_record_removal_lock(marker):
        # #1020: an absent name was already reclaimed; a newer owner may
        # publish there at any moment, so it is neither read nor removed.
        if _owner_record_absent(marker):
            return
        owner = _read_repair_owner(marker)
        if owner is not None and owner.get("claim_id") != claim.claim_id:
            raise OSError(f"repair marker ownership changed before cleanup: {marker}")
        _remove_owner_record(marker)


#: #901 W9 (Q15): the one monotonic deadline a process that needs a
#: cache.db or conversations.db family exclusive or drained waits for the
#: other processes' idle checkpoint keepers to close, per store: twice the
#: keepers' 10 s timer interval. Never renewed per keeper, scan or retry.
_KEEPER_YIELD_DEADLINE_SECONDS = 20.0
#: The pause between two handle checks, or two exclusive acquisitions, while
#: a requester waits under that deadline.
_KEEPER_YIELD_RETRY_SECONDS = 0.25


def _remove_stale_keeper_yield_request(
    path: pathlib.Path,
) -> "tuple[bool, str]":
    """Remove a provably stale keeper-yield request (dead or reused-pid
    owner), as `_remove_stale_repair_marker` does for the repair marker."""
    request = _keeper_yield_request_path(path)
    try:
        with _owner_record_removal_lock(request):
            if _owner_record_absent(request):
                return True, ""
            live, reason = _repair_marker_is_live(request)
            if live:
                return False, f"another {path.name} keeper-yield request owns {request} ({reason})"
            _remove_owner_record(request)
    except OSError as exc:
        return False, f"could not remove stale keeper-yield request {request}: {exc}"
    return True, reason


def _claim_keeper_yield_request(
    path: pathlib.Path,
) -> "tuple[RepairMarkerClaim | None, str]":
    """Publish ``<store>.keeper-yield`` with this process as its owner."""
    return _claim_owner_record(
        _keeper_yield_request_path(path),
        lambda: _remove_stale_keeper_yield_request(path),
        owner="keeper-yield-owner",
        record="keeper-yield request",
    )


def _release_keeper_yield_request(
    path: pathlib.Path, claim: RepairMarkerClaim,
) -> None:
    """Remove the request; only its owner does, and a record someone else now
    owns is left alone. Best effort: a request left behind fences keepers
    only while this process lives, and it is stale once the process exits."""
    request = _keeper_yield_request_path(path)
    try:
        with _owner_record_removal_lock(request):
            if _owner_record_absent(request):
                return
            owner = _read_repair_owner(request)
            if owner is not None and owner.get("claim_id") != claim.claim_id:
                return
            _remove_owner_record(request)
    except OSError:
        return


@contextlib.contextmanager
def _keeper_yield_request(path) -> "Iterator[float]":
    """Ask every process's idle checkpoint keeper on the store to close (#901
    W9, Q15) and yield the one monotonic deadline to wait for them.

    The caller already holds its maintenance and provider locks, taken as
    before and failing as promptly as before; the request grants no authority
    of its own. It is published with the repair marker's owner record, this
    process's own keeper is closed at once, and the request is removed when
    the caller finishes or fails. The other processes observe it at their next
    `arm`, timer round or exit and close their keepers without a checkpoint.
    When it cannot be published the caller still waits, because a sync or a
    reader may close in time; it then refuses at the deadline as before."""
    path = pathlib.Path(path)
    try:
        claim, _reason = _claim_keeper_yield_request(path)
    except OSError:
        claim = None
    try:
        try:
            import _lib_wal_checkpoint

            _lib_wal_checkpoint.release(path)
        except Exception:  # noqa: BLE001 — the drain check below decides
            pass
        yield time.monotonic() + _KEEPER_YIELD_DEADLINE_SECONDS
    finally:
        if claim is not None:
            _release_keeper_yield_request(path, claim)


def _await_family_drained(
    path: pathlib.Path, deadline: float,
) -> "set[int] | None":
    """Repeat the family's handle check until it finds no open handle or the
    deadline passes (#901 W9, Q15); return the last answer.

    ``None`` (unknown) returns at once, as a refusal. Nothing is killed,
    ignored or exempted: at the deadline the caller refuses with today's
    message for whatever handle remains — a keeper that did not yield, a sync
    in progress, a reader."""
    while True:
        open_pids = _db_family_open_pids(path)
        if not open_pids:
            return open_pids
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return open_pids
        time.sleep(min(_KEEPER_YIELD_RETRY_SECONDS, remaining))


def _db_family_open_pids(path: pathlib.Path) -> "set[int] | None":
    """Return processes with any SQLite family member open; None if unknown.

    #901 W9 (Q14): this process's idle keeper for the store is released first,
    without a checkpoint. It exists only to defer checkpoints, and every
    caller asks this question before replacing or quarantining the family, so
    the keeper must never be the handle that refuses this process's own store
    recovery; the next sync's arm reopens it on whatever file is then there.
    """
    try:
        import _lib_wal_checkpoint

        _lib_wal_checkpoint.release(path)
    except Exception:  # noqa: BLE001 — the drain check below still decides
        pass
    family = [
        pathlib.Path(str(path) + suffix)
        for suffix in ("", "-journal", "-wal", "-shm")
        if pathlib.Path(str(path) + suffix).exists()
    ]
    if not family:
        # #386: an ABSENT family cannot be open — and this guard is load-bearing,
        # not defensive. `lsof -F p --` with no path operands lists EVERY open
        # file on the machine, so without it this returns essentially every PID
        # on the host and any caller gated on "is the family drained?" refuses
        # forever. Surfaced by the stats drain gate; the cache callers only ever
        # reached here with an existing family, which is why it lay dormant.
        return set()
    lsof = shutil.which("lsof")
    if lsof:
        try:
            result = subprocess.run(
                [lsof, "-F", "p", "--", *(str(item) for item in family)],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                check=False,
            )
        except OSError:
            return None
        if result.returncode not in (0, 1):
            return None
        return {
            int(line[1:])
            for line in result.stdout.splitlines()
            if line.startswith("p") and line[1:].isdigit()
        }

    proc = pathlib.Path("/proc")
    if not proc.is_dir():
        return None
    try:
        identities = {(item.stat().st_dev, item.stat().st_ino) for item in family}
    except OSError:
        return None
    pids: set[int] = set()
    for process in proc.iterdir():
        if not process.name.isdigit():
            continue
        try:
            descriptors = (process / "fd").iterdir()
            for descriptor in descriptors:
                try:
                    st = descriptor.stat()
                except OSError:
                    continue
                if (st.st_dev, st.st_ino) in identities:
                    pids.add(int(process.name))
                    break
        except (OSError, PermissionError):
            continue
    return pids


def _unique_sibling_path(path: pathlib.Path) -> pathlib.Path:
    """Return ``path`` or a numbered sibling without overwriting owner data."""
    def family_exists(candidate: pathlib.Path) -> bool:
        return any(
            pathlib.Path(str(candidate) + suffix).exists()
            for suffix in ("", "-journal", "-wal", "-shm")
        )

    if not family_exists(path):
        return path
    for number in range(2, 10_000):
        candidate = path.with_name(f"{path.name}-{number}")
        if not family_exists(candidate):
            return candidate
    raise OSError(f"could not allocate a unique backup path beside {path}")


def _fsync_file(path: pathlib.Path) -> None:
    with path.open("rb") as fh:
        os.fsync(fh.fileno())


def _fsync_directory(path: pathlib.Path) -> None:
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _copy_db_family(
    source: pathlib.Path,
    destination: pathlib.Path,
    *,
    suffixes: "tuple[str, ...]" = ("", "-journal", "-wal", "-shm"),
) -> None:
    """Copy main and journal bytes while the caller owns the family."""
    for suffix in suffixes:
        src = pathlib.Path(str(source) + suffix)
        if not src.exists():
            continue
        dst = pathlib.Path(str(destination) + suffix)
        shutil.copyfile(src, dst)
        os.chmod(dst, 0o600)
        _fsync_file(dst)


def _reserve_post_drain_evidence_path(
    backup: pathlib.Path, suffix: str
) -> pathlib.Path:
    """Reserve a unique sibling without ever overwriting retained evidence."""
    for number in range(1, 10_000):
        infix = ".post-drain" if number == 1 else f".post-drain-{number}"
        candidate = pathlib.Path(f"{backup}{infix}{suffix}")
        try:
            fd = os.open(
                candidate,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                0o600,
            )
        except FileExistsError:
            continue
        os.close(fd)
        return candidate
    raise OSError(f"could not allocate post-drain evidence beside {backup}")


def _preserve_post_drain_sidecars(
    source: pathlib.Path, backup: pathlib.Path
) -> "tuple[pathlib.Path, ...]":
    """Move late sidecars aside without changing the classified backup."""
    moved = []
    for suffix in ("-journal", "-wal", "-shm"):
        member = pathlib.Path(str(source) + suffix)
        if not member.exists():
            continue
        destination = _reserve_post_drain_evidence_path(backup, suffix)
        try:
            # The O_EXCL reservation owns this pathname, so replace cannot
            # destroy pre-existing user or pre-checkpoint evidence.
            os.replace(member, destination)
        except OSError:
            try:
                os.unlink(destination)
            except OSError:
                pass
            raise
        os.chmod(destination, 0o600)
        _fsync_file(destination)
        _fsync_directory(destination.parent)
        moved.append(destination)
    return tuple(moved)


#: The classification sidecar's own schema version, matching the incident
#: `classification.json` the correlator writes.
_BACKUP_CLASSIFICATION_SCHEMA_VERSION = 1


def _backup_classification_path(stem: pathlib.Path) -> pathlib.Path:
    return stem.with_name(f"{stem.name}.classification.json")


def _write_backup_classification_sidecar(
    stem: pathlib.Path,
    *,
    trigger: str = "db-repair",
    method: str = "db-repair",
    forensics_path: "str | None" = None,
) -> pathlib.Path:
    """Classify a machine-written backup family for retention (#496 S6 §3.7).

    A `.bak-*` family has no incident manifest, so §3.3 classifies it by this
    sidecar instead — and only while the member identities it records still
    match the family on disk. Recording device and inode is what stops a
    REPLACEMENT family written at the same machine-shaped stem from inheriting
    this `exact` verdict and becoming deletable without ever having been
    classified.

    The caller writes this only AFTER the copied family and its directory are
    durable, and before it releases the shared retention lock. A crash in that
    window leaves the backup unclassified and therefore protected, which is the
    safe direction.
    """
    members = []
    for suffix in ("", "-journal", "-wal", "-shm"):
        member = pathlib.Path(str(stem) + suffix)
        try:
            info = member.stat()
        except OSError:
            continue
        members.append({
            "name": member.name,
            "size": int(info.st_size),
            "mtime": float(info.st_mtime),
            "device": int(info.st_dev),
            "inode": int(info.st_ino),
        })
    payload = {
        "schemaVersion": _BACKUP_CLASSIFICATION_SCHEMA_VERSION,
        "method": method,
        "confidence": "exact",
        "trigger": trigger,
        "binaryVersion": _binary_version(),
        "backupStem": stem.name,
        "members": members,
        "forensicsPath": forensics_path,
        "classifiedAtUtc": _forensics_iso(dt.datetime.now(dt.timezone.utc)),
    }
    path = _backup_classification_path(stem)
    _atomic_write_private_json(path, payload)
    return path


def _read_user_version_header(path: pathlib.Path) -> "int | None":
    """Read SQLite's big-endian user_version field without opening pages."""
    try:
        with path.open("rb") as fh:
            header = fh.read(100)
    except OSError:
        return None
    if len(header) < 64 or header[:16] != b"SQLite format 3\x00":
        return None
    return int.from_bytes(header[60:64], "big", signed=False)


def _table_counts_best_effort(conn: sqlite3.Connection) -> dict[str, "int | None"]:
    try:
        names = [
            str(row[0])
            for row in conn.execute(
                "SELECT name FROM sqlite_schema "
                "WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
            ).fetchall()
        ]
    except sqlite3.DatabaseError:
        return {}
    counts: dict[str, int | None] = {}
    for name in names:
        quoted = '"' + name.replace('"', '""') + '"'
        try:
            counts[name] = int(conn.execute(f"SELECT COUNT(*) FROM {quoted}").fetchone()[0])
        except sqlite3.DatabaseError:
            counts[name] = None
    return counts


def _run_sqlite_recover(
    sqlite_binary: str,
    source: pathlib.Path,
    destination: pathlib.Path,
    scratch: pathlib.Path,
) -> "tuple[bool, str]":
    """Stream sqlite3 ``.recover`` through a SQL file into a fresh database."""
    sql_path = scratch / "recover.sql"
    try:
        with sql_path.open("wb") as sql_out:
            recovered = subprocess.run(
                [sqlite_binary, str(source), ".recover"],
                stdout=sql_out,
                stderr=subprocess.PIPE,
                check=False,
            )
    except OSError as exc:
        return False, str(exc)
    if recovered.returncode != 0:
        reason = recovered.stderr.decode("utf-8", "replace").strip()
        return False, reason or f"sqlite3 .recover exited {recovered.returncode}"
    try:
        with sql_path.open("rb") as sql_in:
            imported = subprocess.run(
                [sqlite_binary, str(destination)],
                stdin=sql_in,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
            )
    except OSError as exc:
        return False, str(exc)
    if imported.returncode != 0:
        reason = imported.stderr.decode("utf-8", "replace").strip()
        return False, reason or f"sqlite3 import exited {imported.returncode}"
    return True, ""


def _probe_sqlite_recover(sqlite_binary: str) -> "tuple[bool, str]":
    """Prove the selected shell has a functional ``.recover`` command."""
    try:
        probe = subprocess.run(
            [sqlite_binary, ":memory:", ".recover"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
    except OSError as exc:
        return False, str(exc)
    stderr = probe.stderr.decode("utf-8", "replace").strip()
    if probe.returncode != 0:
        return False, stderr or f"sqlite3 .recover probe exited {probe.returncode}"
    if b"BEGIN;" not in probe.stdout or b"COMMIT;" not in probe.stdout:
        return False, stderr or "sqlite3 .recover probe produced incomplete SQL"
    return True, ""


def _repair_preflight_and_copy(
    path: pathlib.Path,
    backup: pathlib.Path,
    snapshot: pathlib.Path,
    *,
    timeout_ms: int,
) -> "tuple[int, dict[str, int | None], int | None, sqlite3.Connection | None, str]":
    """Preserve bytes, drain only proven-coherent legacy WAL, and hold writer."""
    import _lib_stats_wal

    wal_evidence = _lib_stats_wal.inspect_wal_index_family(path)
    wal_verdict = wal_evidence.get("verdict")
    if _lib_stats_wal.is_incoherent_wal_index(wal_evidence):
        return (
            3, {}, None, None,
            "incoherent legacy WAL family; refusing to open or checkpoint it",
        )
    if wal_verdict not in {"coherent", "wal_absent", "wal_empty"}:
        return (
            3, {}, None, None,
            "could not prove the legacy WAL family coherent "
            f"({wal_verdict or 'unknown'}); refusing repair",
        )
    checkpoint_legacy_wal = wal_verdict == "coherent"
    conn = sqlite3.connect(
        f"file:{path}?mode=rw", uri=True, timeout=max(timeout_ms, 0) / 1000
    )
    try:
        if _would_block_prod_migration(conn):
            conn.close()
            return 2, {}, None, None, "prod guard"
        conn.execute(f"PRAGMA busy_timeout={max(timeout_ms, 0)}")
        try:
            conn.execute("BEGIN IMMEDIATE")
        except sqlite3.DatabaseError as exc:
            conn.close()
            return 3, {}, None, None, str(exc)
        try:
            quick = conn.execute("PRAGMA quick_check(1)").fetchone()
        except sqlite3.DatabaseError:
            quick = None
        if quick is not None and quick[0] == "ok":
            conn.rollback()
            conn.close()
            return 4, {}, None, None, "quick_check ok"

        # Preserve the exact corrupt family before checkpointing mutates the
        # main/WAL representation. No other cctally process can open after the
        # repair marker, and the caller has already proved no old handle exists.
        _copy_db_family(path, backup)
        _fsync_directory(path.parent)
        # #496 S6 §3.7. Written here, immediately after the family and its
        # directory are durable, so EVERY backup this function creates is
        # classified — including one left behind by a repair that then fails
        # its WAL checkpoint. `_atomic_write_private_json` fsyncs the file and
        # the directory entry, and the caller still holds the shared retention
        # lock (§5.3), so the sidecar is durable before reclamation can see it.
        _write_backup_classification_sidecar(backup)
        conn.rollback()

        if checkpoint_legacy_wal:
            try:
                checkpoint = conn.execute(
                    "PRAGMA wal_checkpoint(TRUNCATE)"
                ).fetchone()
            except sqlite3.DatabaseError as exc:
                conn.close()
                return 3, {}, None, None, f"WAL checkpoint failed: {exc}"
            wal_path = pathlib.Path(str(path) + "-wal")
            wal_bytes = wal_path.stat().st_size if wal_path.exists() else 0
            if checkpoint is None or int(checkpoint[0]) != 0 or wal_bytes != 0:
                conn.close()
                return 3, {}, None, None, "WAL could not be fully checkpointed"

        # Hold this write exclusion through source capture and `.recover`.
        # Final replacement releases it only to perform the mandatory second
        # whole-family drain under the repair marker + maintenance fence.
        try:
            conn.execute("BEGIN IMMEDIATE")
        except sqlite3.DatabaseError as exc:
            conn.close()
            return 3, {}, None, None, str(exc)
        try:
            source_version = int(
                conn.execute("PRAGMA user_version").fetchone()[0]
            )
        except sqlite3.DatabaseError:
            source_version = None
        counts = _table_counts_best_effort(conn)
        _copy_db_family(path, snapshot, suffixes=("",))
        return 0, counts, source_version, conn, ""
    except Exception:
        try:
            conn.rollback()
        except sqlite3.DatabaseError:
            pass
        conn.close()
        raise


def cmd_db_repair(args: argparse.Namespace) -> int:
    """Claim exclusive maintenance ownership, then repair stats.db (#314)."""
    path = _cctally_core.DB_PATH
    if _stats_db_missing(path):
        # #1220: nothing to repair here, but a leftover control keeps every
        # command out until `db unblock` clears it.
        try:
            refuse_active_stats_controls(path)
        except StatsDbMaintenanceError as exc:
            eprint(f"cctally: {exc}")
            return 3
    if not path.exists():
        print("cctally: stats.db not present; nothing to repair.")
        return 0
    if not getattr(args, "yes", False):
        eprint(
            "cctally: repairing stats.db replaces the live database after "
            "preserving the corrupt original. This command is for a "
            "pre-cutover install with no retained journal data, whose stats.db "
            "may be the only copy of its recorded history; with retained "
            "journal data stats.db is a disposable index and `cctally db "
            "rebuild --db stats` is the command to use. Re-run with --yes "
            "after stopping the dashboard and other cctally processes."
        )
        return 2

    try:
        claim, reason = _claim_repair_marker(path)
    except OSError as exc:
        eprint(f"cctally: could not create stats.db repair marker: {exc}")
        return 3
    if claim is None:
        eprint(f"cctally: {reason}")
        return 3
    try:
        rc = _cmd_db_repair_exclusive(args, path)
    except (OSError, sqlite3.DatabaseError) as exc:
        eprint(f"cctally: stats.db repair failed before completion: {exc}")
        rc = 3
    except Exception as exc:  # defensive: marker cleanup still must run
        eprint(f"cctally: unexpected stats.db repair failure: {exc}")
        rc = 3
    try:
        _release_repair_marker(path, claim)
    except OSError as exc:
        eprint(
            f"cctally: stats.db repair marker cleanup failed ({exc}); "
            f"remove {_repair_marker_path(path)} after confirming no repair runs."
        )
        return 3
    return rc


def _cmd_db_repair_exclusive(args: argparse.Namespace, path: pathlib.Path) -> int:
    """Take maintenance exclusive, verify no pre-marker handle remains, then
    enter the repair body.

    #386: repair used to rely on its marker plus the lsof scan alone, so it
    could race a command that honours `stats.db.maintenance.lock` and ignores
    the marker (`db rebuild`, auto-heal, the epoch resolver, `db rederive`) —
    two processes replacing the same file family at once. The ordering is
    deliberate and unchanged: the MARKER is claimed first (in `cmd_db_repair`,
    which fences new openers), THEN the lock, THEN the lsof drain check. Marker
    before lsof is what lets repair succeed under a live storm; adding the lock
    between them adds mutual exclusion against the lock-honouring paths without
    disturbing that.
    """
    from _lib_cache_writer_lock import (
        acquire_ordered_flocks,
        release_cache_writer_flocks,
    )

    _cctally_core.APP_DIR.mkdir(parents=True, exist_ok=True)
    held = acquire_ordered_flocks(
        [(_cctally_core.STATS_LOCK_MAINTENANCE_PATH, fcntl.LOCK_EX)],
        timeout=15.0,
    )
    if held is None:
        eprint(
            "cctally: stats.db repair declined: another maintenance operation "
            "holds stats.db.maintenance.lock. Retry shortly."
        )
        return 3
    _cctally_core.note_stats_maintenance_acquired()
    try:
        return _cmd_db_repair_locked(args, path)
    finally:
        _cctally_core.note_stats_maintenance_released()
        release_cache_writer_flocks(held)


def _cmd_db_repair_locked(args: argparse.Namespace, path: pathlib.Path) -> int:
    """Verify no pre-marker handle remains, then enter the repair body."""
    open_pids = _db_family_open_pids(path)
    if open_pids is None:
        eprint(
            "cctally: cannot verify that stats.db has no open handles on "
            "this platform; refusing the destructive repair."
        )
        return 3
    if open_pids:
        eprint(
            "cctally: stats.db is still open in process(es) "
            + ", ".join(str(pid) for pid in sorted(open_pids))
            + ". The usual holder is a running `cctally dashboard` — stop it "
            "first (and any `cctally tui`), then retry."
        )
        return 3
    return _cmd_db_repair_claimed(args, path)


def _cmd_db_repair_claimed(args: argparse.Namespace, path: pathlib.Path) -> int:
    """Repair body; caller owns the marker and has proved no old handles.

    #496 S6 §5.3: the shared retention hold is taken HERE — after the
    maintenance flock its caller holds, and above `_repair_preflight_and_copy`,
    whose `_copy_db_family` runs inside a `BEGIN IMMEDIATE`. Acquiring around
    the copy instead would put a lock acquisition inside a SQLite transaction
    and invert the lock order. It is released after the classification sidecar
    for the backup family is durable.
    """
    import _cctally_retention

    with _cctally_retention.retention_shared(label="db repair"):
        return _cmd_db_repair_under_retention(args, path)


def _cmd_db_repair_under_retention(
    args: argparse.Namespace, path: pathlib.Path,
) -> int:
    timeout_ms = int(getattr(args, "busy_timeout_ms", 250) or 250)
    sqlite_binary = (
        getattr(args, "sqlite3_binary", None) or shutil.which("sqlite3")
    )
    if not sqlite_binary:
        eprint(
            "cctally: db repair requires the sqlite3 command-line tool for "
            'its corruption-tolerant ".recover" operation. The live DB is '
            "untouched and no corrupt backup was created."
        )
        return 3
    recover_supported, recover_reason = _probe_sqlite_recover(
        str(sqlite_binary)
    )
    if not recover_supported:
        eprint(
            "cctally: the selected sqlite3 build does not support SQLite "
            f".recover ({recover_reason}). Install the official sqlite.org "
            "CLI built with SQLITE_ENABLE_DBPAGE_VTAB. The live DB is "
            "untouched and no corrupt backup was created."
        )
        return 3

    stamp = _db_backup_timestamp()
    backup = _unique_sibling_path(
        path.with_name(f"{path.name}.bak-corrupt-malformed-{stamp}")
    )
    with tempfile.TemporaryDirectory(
        prefix=".cctally-repair-", dir=path.parent
    ) as scratch_raw:
        scratch = pathlib.Path(scratch_raw)
        snapshot = scratch / path.name
        recovered_path = scratch / "recovered.db"
        try:
            (
                preflight_rc,
                source_counts,
                source_version,
                guard,
                preflight_reason,
            ) = _repair_preflight_and_copy(
                path, backup, snapshot, timeout_ms=timeout_ms
            )
        except (OSError, sqlite3.DatabaseError) as exc:
            eprint(f"cctally: could not preserve stats.db before repair: {exc}")
            return 3
        if preflight_rc == 2:
            eprint(
                "cctally: refusing to repair stats.db in the prod data dir "
                "(~/.local/share/cctally) from a dev checkout. Run the "
                "installed binary, or override with "
                "CCTALLY_ALLOW_PROD_MIGRATION=1."
            )
            return 2
        if preflight_rc == 3:
            eprint(
                "cctally: could not establish a quiescent stats.db writer "
                f"guard ({preflight_reason}). The DB is still in use or too "
                "damaged to lock safely. "
                "The usual holder is a running `cctally dashboard` — stop it "
                "first (and any `cctally tui`), then retry; "
                "nothing was changed."
            )
            return 3
        if preflight_rc == 4:
            eprint(
                "cctally: stats.db quick_check is ok; refusing a destructive "
                "repair. Use `cctally db backup --db stats` for a safe backup."
            )
            return 2

        assert guard is not None

        def close_guard() -> None:
            nonlocal guard
            if guard is None:
                return
            try:
                guard.rollback()
            except sqlite3.DatabaseError:
                pass
            guard.close()
            guard = None

        # PRAGMA user_version above is WAL-aware. The WAL was then checkpointed
        # before the snapshot; use its main header only if the pragma itself was
        # unreadable rather than inventing a version (#148).
        if source_version is None:
            source_version = _read_user_version_header(snapshot)
        if source_version is None:
            eprint(
                "cctally: the SQLite header is too damaged to preserve "
                "PRAGMA user_version safely; refusing the automated swap. "
                f"The live DB is untouched and the corrupt backup is {backup}."
            )
            close_guard()
            return 3

        ok, reason = _run_sqlite_recover(
            str(sqlite_binary), snapshot, recovered_path, scratch
        )
        if not ok:
            eprint(
                f"cctally: sqlite3 recovery failed: {reason}. The corrupt "
                f"original was preserved at {backup}."
            )
            close_guard()
            return 3

        try:
            recovered_conn = sqlite3.connect(recovered_path)
            try:
                if source_version is not None:
                    recovered_conn.execute(
                        f"PRAGMA user_version={int(source_version)}"
                    )
                    recovered_conn.commit()
                recovered_version = int(
                    recovered_conn.execute("PRAGMA user_version").fetchone()[0]
                )
                integrity_rows = recovered_conn.execute(
                    "PRAGMA integrity_check"
                ).fetchall()
                recovered_counts = _table_counts_best_effort(recovered_conn)
            finally:
                recovered_conn.close()
        except sqlite3.DatabaseError as exc:
            eprint(
                f"cctally: recovered stats.db could not be verified ({exc}); "
                f"the live DB is untouched and the corrupt backup is {backup}."
            )
            close_guard()
            return 3

        if integrity_rows != [("ok",)]:
            eprint(
                "cctally: recovered stats.db failed integrity_check; the live "
                f"DB is untouched and the corrupt backup is {backup}."
            )
            close_guard()
            return 3
        recovered_usage = recovered_counts.get("weekly_usage_snapshots")
        if recovered_usage is None:
            eprint(
                "cctally: recovered stats.db has no readable "
                "weekly_usage_snapshots table; refusing to replace the live DB. "
                f"The corrupt backup is {backup}."
            )
            close_guard()
            return 3
        source_usage = source_counts.get("weekly_usage_snapshots")
        if source_usage is None:
            eprint(
                "cctally: source weekly_usage_snapshots count is unreadable; "
                "refusing an automated swap that cannot prove preservation. "
                f"The live DB is untouched and the corrupt backup is {backup}."
            )
            close_guard()
            return 3
        if recovered_usage != source_usage:
            eprint(
                "cctally: recovered weekly_usage_snapshots count changed "
                f"({source_usage} -> {recovered_usage}); refusing the swap. "
                f"The corrupt backup is {backup}."
            )
            close_guard()
            return 3

        try:
            os.chmod(recovered_path, 0o600)
            _fsync_file(recovered_path)
            # Release our own SQLite handle before the destructive-edge drain.
            # The repair marker and maintenance-exclusive hold still fence every
            # normal cctally opener. A second whole-family scan closes the gap
            # between the admission scan and this physical replacement.
            close_guard()
            open_pids = _db_family_open_pids(path)
            if open_pids is None:
                eprint(
                    "cctally: final stats.db repair declined: the second cold "
                    "drain could not verify open handles. Nothing was moved."
                )
                return 3
            if open_pids:
                eprint(
                    "cctally: final stats.db repair declined after a new reader "
                    "appeared in process(es) "
                    + ", ".join(str(pid) for pid in sorted(open_pids))
                    + ". Stop the dashboard and older cctally processes, then "
                    "retry; nothing was moved."
                )
                return 3

            # The old family was copied, fsync'd, and classified before
            # recovery. Preserve any later survivors under unique post-drain
            # names; overwriting the exact pre-checkpoint members would destroy
            # evidence and make their inode/size classification stale.
            _preserve_post_drain_sidecars(path, backup)
            os.replace(recovered_path, path)
            _fsync_directory(path.parent)
        except OSError as exc:
            close_guard()
            eprint(
                f"cctally: final stats.db swap failed ({exc}); the corrupt "
                f"original remains preserved at {backup}."
            )
            return 3

    print(f"cctally: repaired stats.db; integrity_check ok; user_version {recovered_version}.")
    print(
        "cctally: weekly_usage_snapshots: "
        f"{source_usage} -> {recovered_usage}."
    )
    differences = []
    for name in sorted(set(source_counts) | set(recovered_counts)):
        before = source_counts.get(name)
        after = recovered_counts.get(name)
        if name == "weekly_usage_snapshots" or before == after:
            continue
        before_label = (
            "missing" if name not in source_counts
            else ("source unreadable" if before is None else str(before))
        )
        after_label = (
            "missing" if name not in recovered_counts
            else ("unreadable" if after is None else str(after))
        )
        differences.append(f"{name}: {before_label} -> {after_label}")
    if differences:
        print("cctally: recovered row differences: " + "; ".join(differences))
    print(f"cctally: corrupt original preserved at {backup}")
    return 0


def _backup_volume_lacks_hard_links(scratch: pathlib.Path, name: str) -> bool:
    """Whether the volume holding ``scratch`` has no hard links (#1048).

    Asked in the backup's private directory before the store is copied, so a
    large store is never copied to a volume that cannot publish it. Any other
    link failure is left for the publishing link to report."""
    probe = scratch / f"{name}.probe"
    probe.touch()
    try:
        os.link(probe, scratch / f"{name}.probe-link")
    except OSError as exc:
        return _owner_record_link_unsupported(exc)
    return False


def _refuse_backup_destination(which: str, label: str, output: pathlib.Path) -> int:
    """Refuse a destination volume without hard links (#1048), the only
    publication cctally uses that never replaces a file created meanwhile."""
    eprint(
        f"cctally: cannot back up {label} to {output.parent.resolve()}: its filesystem "
        "does not support hard links, which cctally needs to publish a "
        "complete backup without overwriting another file. No backup was "
        "created. Choose a destination on a filesystem that supports them, "
        f"such as APFS or ext4: cctally db backup --db {which} --output <path>"
    )
    return 2


def cmd_db_backup(args: argparse.Namespace) -> int:
    """Create one consistent SQLite online-backup snapshot (#314)."""
    which = args.db
    if which == "cache":
        path, label = _cctally_core.CACHE_DB_PATH, "cache.db"
    else:
        path, label = _cctally_core.DB_PATH, "stats.db"
    if not path.exists():
        print(f"cctally: {label} not present; nothing to back up.")
        return 0

    raw_output = (
        getattr(args, "backup_output", None)
        or getattr(args, "output", None)  # direct-call compatibility
    )
    if raw_output:
        output = pathlib.Path(raw_output).expanduser()
    else:
        output = _unique_sibling_path(
            path.with_name(f"{path.name}.bak-{_db_backup_timestamp()}")
        )
    if output.exists():
        eprint(f"cctally: backup destination already exists: {output}")
        return 2
    if not output.parent.exists():
        eprint(f"cctally: backup destination directory does not exist: {output.parent}")
        return 2

    timeout_ms = int(getattr(args, "busy_timeout_ms", 15_000) or 15_000)
    try:
        with tempfile.TemporaryDirectory(
            prefix=f".{output.name}.tmp-", dir=output.parent
        ) as scratch_raw:
            temp_path = pathlib.Path(scratch_raw) / output.name
            if _backup_volume_lacks_hard_links(temp_path.parent, output.name):
                return _refuse_backup_destination(which, label, output)
            # #386/#538: `db backup --db stats` holds this handle across the
            # entire `source.backup(destination)` loop. In rollback mode that is
            # a long-lived reader, so it participates in the replacement
            # protocol. The `mode=ro` open is preserved verbatim through the
            # `connect` seam.
            # #778: `**kw` carries the opener's `cached_statements=0`.
            def _backup_source_connect(_p, _timeout_ms=timeout_ms, **kw):
                return sqlite3.connect(
                    f"file:{_p}?mode=ro", uri=True,
                    timeout=max(_timeout_ms, 0) / 1000, **kw,
                )

            if which == "stats":
                import _cctally_store
                source = _cctally_store.stats_open_guarded(
                    path, connect=_backup_source_connect)
            else:
                source = _backup_source_connect(path)
            destination = sqlite3.connect(temp_path)
            try:
                source.execute(f"PRAGMA busy_timeout={max(timeout_ms, 0)}")
                source.backup(destination)
                destination.commit()
                rows = destination.execute("PRAGMA integrity_check").fetchall()
            finally:
                destination.close()
                source.close()
            if rows != [("ok",)]:
                eprint(f"cctally: backup integrity_check failed for {label}")
                return 3
            os.chmod(temp_path, 0o600)
            _fsync_file(temp_path)
            try:
                # Hard-link publication is same-filesystem and fails atomically
                # if another process created the destination after validation.
                # TemporaryDirectory then removes only its original link.
                os.link(temp_path, output)
            except FileExistsError:
                eprint(f"cctally: backup destination already exists: {output}")
                return 2
            _fsync_directory(output.parent)
    except sqlite3.DatabaseError as exc:
        if which == "stats" and _is_sqlite_corruption_error(exc):
            eprint(f"cctally: {_stats_corruption_guidance()}")
        else:
            eprint(f"cctally: could not back up {label}: {exc}")
        return 3
    except OSError as exc:
        eprint(f"cctally: could not back up {label}: {exc}")
        return 3

    print(f"cctally: backed up {label} to {output} (integrity_check ok).")
    return 0


def cmd_db_checkpoint(args: argparse.Namespace) -> int:
    """Fast, non-destructive WAL drain (TRUNCATE checkpoint) for a WAL store.

    Opens a RAW existing-file-only connection — NOT open_cache_db()/open_db(),
    which apply schema, run the migration dispatcher, can DELETE Codex rows on a
    column-add, and CREATE a missing DB; a checkpoint may do none of those.
    Precedent: cmd_db_recover's raw connect above. It flushes WAL frames into
    the main DB and truncates the -wal file — it changes no data, no schema, no
    user_version — so there is no prod guard and no --yes.

    A cache checkpoint takes the same global writer flock as both provider
    syncs, using the command's timeout as one bounded wait, so it cannot overlap
    a cache write or another cache checkpoint. A conversations checkpoint takes
    a THREE-lock plan instead, because that store has two independently writable
    provider domains rather than cache.db's single global writer flock (#583
    S4). Exit 0 when drained / already-small / the DB is absent; 3 (staged) if
    the target stayed busy or was not fully truncated through the timeout — an
    actionable "something is still holding it" signal.
    """
    from _lib_json_envelope import stamp_schema_version

    which = args.db  # "cache" | "conversations" | "stats"
    as_json = bool(getattr(args, "json", False))
    if which == "stats":
        reason = (
            "stats.db uses rollback journaling; no WAL checkpoint is applicable"
        )
        if as_json:
            print(json.dumps(stamp_schema_version({
                "db": "stats.db",
                "status": "notApplicable",
                "reason": reason,
            }, version=1)))
        else:
            eprint(f"cctally: {reason}.")
        return 2

    import _cctally_cache

    if which == "conversations":
        path, label = _cctally_core.CONVERSATIONS_DB_PATH, "conversations.db"
        # conversations.db has TWO independently writable provider domains,
        # unlike cache.db's single global writer flock, so a checkpoint must
        # exclude both. The order is the documented lock-order law: maintenance
        # flocks before the conversation provider flocks (Claude, then Codex),
        # and checkpoint work takes maintenance SHARED — only mutating
        # maintenance takes it exclusive, and retention's exclusive hold is an
        # admission gate it downgrades to shared for the mutating pass itself.
        lock_plan = [
            (_cctally_core.CONVERSATIONS_LOCK_MAINTENANCE_PATH, fcntl.LOCK_SH),
            (_cctally_core.CONVERSATIONS_LOCK_PATH, fcntl.LOCK_EX),
            (_cctally_core.CONVERSATIONS_LOCK_CODEX_PATH, fcntl.LOCK_EX),
        ]
    else:
        path, label = _cctally_core.CACHE_DB_PATH, "cache.db"
        lock_plan = [
            (_cctally_core.CACHE_LOCK_MAINTENANCE_PATH, fcntl.LOCK_SH),
            (_cctally_core.CACHE_LOCK_PATH, fcntl.LOCK_EX),
        ]
    timeout = int(getattr(args, "busy_timeout_ms", None)
                  or _cctally_cache.CHECKPOINT_CMD_BUSY_TIMEOUT_MS)

    # Absent file → nothing to drain; a missing re-derivable cache is not an
    # error (mirrors cmd_db_recover / cmd_db_unskip). Do NOT connect — mode=rw
    # would refuse to create it, but skip it entirely for a clean message.
    if not path.exists():
        if as_json:
            payload = {"db": label, "walBytesBefore": 0, "walBytesAfter": 0,
                       "framesCheckpointed": 0, "busy": False, "truncated": True,
                       "present": False}
            print(json.dumps(stamp_schema_version(payload, version=1)))
        else:
            print(f"cctally: no {label} database file present; nothing to drain.")
        return 0

    import _lib_cache_writer_lock

    held: list[int] = []
    try:
        acquired = _lib_cache_writer_lock.acquire_ordered_flocks(
            lock_plan, timeout=max(timeout, 0) / 1000
        )
        if acquired is None:
            wal_bytes = _cctally_cache._wal_file_size(path)
            result = _cctally_cache.CheckpointResult(
                label, wal_bytes, wal_bytes, 0, True, False
            )
        else:
            held = acquired
            conn = sqlite3.connect(f"file:{path}?mode=rw", uri=True)
            try:
                conn.execute(f"PRAGMA busy_timeout={timeout}")
                result = _cctally_cache._run_wal_truncate(
                    conn, path, db_label=label
                )
            finally:
                conn.close()
    finally:
        if held:
            from _lib_cache_writer_lock import release_cache_writer_flocks

            release_cache_writer_flocks(held)

    if as_json:
        payload = {"db": result.db, "walBytesBefore": result.wal_bytes_before,
                   "walBytesAfter": result.wal_bytes_after,
                   "framesCheckpointed": result.frames_checkpointed,
                   "busy": result.busy, "truncated": result.truncated,
                   "present": True}
        print(json.dumps(stamp_schema_version(payload, version=1)))
    else:
        mb_b = result.wal_bytes_before / (1024 * 1024)
        mb_a = result.wal_bytes_after / (1024 * 1024)
        state = "drained" if result.truncated else ("still busy" if result.busy else "partial")
        print(f"cctally: {result.db} WAL {mb_b:.1f} MB -> {mb_a:.1f} MB "
              f"({result.frames_checkpointed} frames; {state}).")
    return 0 if result.truncated else 3


# VACUUM writes a full fresh copy of the database into a temporary file and then
# swaps it in, so it transiently needs roughly the DB's own size on top of the
# existing file, plus room for any WAL on WAL-backed stores. A short busy_timeout keeps a
# contended VACUUM from hanging (F13).
_VACUUM_BUSY_TIMEOUT_MS = 250


def _free_disk_bytes(directory) -> int:
    """Free bytes on the filesystem holding ``directory`` (mockable in tests)."""
    import shutil
    return shutil.disk_usage(str(directory)).free


def _vacuum_required_free_bytes(path) -> int:
    """Conservative free-space floor to VACUUM ``path``: ~2x the DB file plus its
    current WAL sidecar (F13 — the VACUUM temp copy + a WAL/temp margin)."""
    try:
        db_bytes = path.stat().st_size
    except OSError:
        db_bytes = 0
    wal = path.parent / (path.name + "-wal")
    try:
        wal_bytes = wal.stat().st_size
    except OSError:
        wal_bytes = 0
    return 2 * db_bytes + wal_bytes


def _acquire_vacuum_exclusion(
    conn: sqlite3.Connection, deadline: "float | None",
) -> None:
    """Take a WAL store's EXCLUSIVE lock and keep it (#901 W9, Q15).

    Under ``locking_mode=EXCLUSIVE`` a write transaction takes the database
    file's EXCLUSIVE lock and the connection keeps it after the transaction
    ends, so ``BEGIN IMMEDIATE`` then ``ROLLBACK`` acquires the exclusion
    without writing anything, and the checkpoint and VACUUM that follow run
    under one continuous hold (#386). Only this acquisition is retried — each
    attempt under the existing busy timeout, a short pause between attempts —
    until ``deadline``, the keepers' drain grace; the VACUUM is never retried.
    ``deadline=None`` makes one attempt. The last busy error is raised at the
    deadline, so the caller's refusal is today's."""
    while True:
        try:
            conn.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            text = str(exc).lower()
            if (
                deadline is None
                or ("lock" not in text and "busy" not in text)
                or time.monotonic() >= deadline
            ):
                raise
            time.sleep(max(0.0, min(_KEEPER_YIELD_RETRY_SECONDS,
                                    deadline - time.monotonic())))
            continue
        conn.execute("ROLLBACK")
        return


def _run_vacuum_exclusive(
    path, label: str, *, deadline: "float | None" = None,
) -> int:
    """VACUUM ``path`` under EXCLUSIVE; checkpoint WAL-backed stores first.

    ``locking_mode=EXCLUSIVE`` + a short ``busy_timeout`` make a concurrent
    reader/writer fail rather than hang (no TOCTOU gap — the exclusion is the
    DB's own lock, which the advisory flocks do not provide against dashboard
    readers). On a WAL store (#901 W9, Q15) the exclusive acquisition comes
    first and is retried until ``deadline`` while other processes' idle
    checkpoint keepers yield to the caller's request; the checkpoint and the
    VACUUM then run under that one hold. Exit 0 on success, 3 when the DB is
    in use."""
    conn = sqlite3.connect(f"file:{path}?mode=rw", uri=True)
    try:
        conn.execute(f"PRAGMA busy_timeout={_VACUUM_BUSY_TIMEOUT_MS}")
        page_size = conn.execute("PRAGMA page_size").fetchone()[0]
        before = conn.execute("PRAGMA page_count").fetchone()[0]
        try:
            conn.execute("PRAGMA locking_mode=EXCLUSIVE")
            if label != "stats.db":
                _acquire_vacuum_exclusion(conn, deadline)
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            conn.execute("VACUUM")
        except sqlite3.OperationalError as exc:
            if "lock" in str(exc).lower() or "busy" in str(exc).lower():
                eprint(
                    f"cctally: {label} is in use — VACUUM needs exclusive access. "
                    f"Stop the dashboard and any other cctally process holding "
                    f"{label}, then retry."
                )
                return 3
            raise
        after = conn.execute("PRAGMA page_count").fetchone()[0]
        freed_mb = max(0, (before - after)) * page_size / (1024 * 1024)
        print(
            f"cctally: {label} reclaimed {freed_mb:.1f} MB "
            f"({before} -> {after} pages)."
        )
        return 0
    finally:
        conn.close()


def _vacuum_one_db(path, label: str, provider_locked: bool) -> int:
    if not path.exists():
        print(f"cctally: no {label} database file present; nothing to reclaim.")
        return 0
    needed = _vacuum_required_free_bytes(path)
    free = _free_disk_bytes(path.parent)
    if free < needed:
        eprint(
            f"cctally: not enough free disk to VACUUM {label}: need ~"
            f"{needed // (1024 * 1024)} MB free, have {free // (1024 * 1024)} MB. "
            f"Free up space and retry."
        )
        return 3
    core = _cctally_core
    try:
        core.APP_DIR.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    # Serialize against the retention prune and concurrent vacuums via the
    # dedicated maintenance flock (F13/F7), then the provider flocks for
    # cache.db. All non-blocking: fail promptly rather than hang.
    conversation_store = path == core.CONVERSATIONS_DB_PATH
    stats_store = path == core.DB_PATH
    if conversation_store:
        maintenance_path = core.CONVERSATIONS_LOCK_MAINTENANCE_PATH
    elif stats_store:
        # #386: a stats VACUUM rewrites the ENTIRE database file under
        # `locking_mode=EXCLUSIVE`. The two-way selection below sent every
        # non-conversations DB — stats included — to the CACHE maintenance lock,
        # so it serialized against the wrong database and not at all against
        # stats ingest / auto-heal / rebuild / rederive. Standalone corruption
        # vector; spec section 1.1 Gap D calls it the headline defect.
        maintenance_path = core.STATS_LOCK_MAINTENANCE_PATH
    else:
        maintenance_path = core.CACHE_LOCK_MAINTENANCE_PATH
    maint_fh = open(maintenance_path, "w")
    noted = False
    try:
        try:
            fcntl.flock(maint_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (BlockingIOError, OSError):
            eprint(
                f"cctally: {label} VACUUM skipped: another maintenance operation "
                f"is running. Retry shortly."
            )
            return 3
        if stats_store:
            _cctally_core.note_stats_maintenance_acquired()
            noted = True
        held = []
        try:
            if provider_locked:
                provider_locks = (
                    (
                        (core.CONVERSATIONS_LOCK_PATH, "claude conversations"),
                        (core.CONVERSATIONS_LOCK_CODEX_PATH, "codex conversations"),
                    )
                    if conversation_store else
                    (
                        (core.CACHE_LOCK_PATH, "claude"),
                        (core.CACHE_LOCK_CODEX_PATH, "codex"),
                    )
                )
                for lock_path, lname in provider_locks:
                    fh = open(lock_path, "w")
                    try:
                        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except (BlockingIOError, OSError):
                        fh.close()
                        eprint(
                            f"cctally: {label} VACUUM skipped: a {lname} sync is in "
                            f"progress. Stop the dashboard / other cctally "
                            f"processes and retry."
                        )
                        return 3
                    held.append(fh)
            if stats_store:
                import _cctally_store

                try:
                    # #1220: a journal of this file may have been moved away.
                    refuse_active_stats_controls(path)
                except StatsDbMaintenanceError as exc:
                    eprint(f"cctally: {exc}")
                    return 3
                try:
                    legacy_wal = (
                        _cctally_store._stats_legacy_wal_family_present(path))
                except _cctally_core.StoreUnavailable as exc:
                    # #1100: the header child could not read stats.db, so its
                    # format is unknown; refuse without opening it.
                    eprint("Error: " + _cctally_core.store_refusal_text(exc))
                    return 3
                if legacy_wal:
                    eprint(
                        "cctally: stats.db VACUUM declined: the index still uses "
                        "legacy WAL. Stop and restart older cctally processes, "
                        "then run a normal command to complete the epoch rebuild "
                        "before retrying VACUUM."
                    )
                    return 3
                # stats.db has no checkpoint keeper: one attempt, as before.
                return _run_vacuum_exclusive(path, label)
            # #901 W9 (Q15): with both locks held, ask the other processes'
            # idle checkpoint keepers to close, close this process's own, and
            # retry only the exclusive acquisition within the drain grace.
            with _keeper_yield_request(path) as deadline:
                return _run_vacuum_exclusive(path, label, deadline=deadline)
        finally:
            for fh in held:
                try:
                    fcntl.flock(fh, fcntl.LOCK_UN)
                except OSError:
                    pass
                fh.close()
    finally:
        try:
            if noted:
                _cctally_core.note_stats_maintenance_released()
            fcntl.flock(maint_fh, fcntl.LOCK_UN)
        except OSError:
            pass
        maint_fh.close()


def cmd_db_vacuum(args: argparse.Namespace) -> int:
    """Reclaim disk space via VACUUM after a transcript prune (#313 P3, F13).

    NEVER automatic. Holds the maintenance flock + (for cache.db) the provider
    flocks, then runs a checkpoint + VACUUM under a real SQLite EXCLUSIVE lock so
    a concurrent dashboard reader makes it refuse instead of racing. For
    cache.db and conversations.db it first asks other processes' idle
    checkpoint keepers to close (#901 W9, Q15) and retries the exclusive
    acquisition for at most 20 s; a handle still open then gets the same
    refusal. Refuses when free disk is below ~2x the file + WAL. Exit 0 on
    success, 3 when a target is in use or disk is short, when a recovery file
    is beside stats.db (#1220), or when its header could not be read to rule
    out a legacy WAL family (#1100)."""
    # #787 spec 5.1: owner entry, guarded in its own frame.
    _cctally_core.require_capability("MAINTENANCE", entry="cmd_db_vacuum")
    which = getattr(args, "db", "cache")
    targets = []
    if which in ("cache", "all"):
        targets.append((_cctally_core.CACHE_DB_PATH, "cache.db", True))
    if which in ("conversations", "all"):
        targets.append((
            _cctally_core.CONVERSATIONS_DB_PATH, "conversations.db", True,
        ))
    if which in ("stats", "all"):
        targets.append((_cctally_core.DB_PATH, "stats.db", False))
    overall = 0
    for path, label, provider_locked in targets:
        rc = _vacuum_one_db(path, label, provider_locked)
        if rc != 0:
            overall = rc
    return overall


def cmd_db_reindex_search(args: argparse.Namespace) -> int:
    """``cctally db reindex-search [--check] [--json]`` (#1094 D8).

    Runs the conversation FTS verification step: ``force`` (rank 1 over every
    required index, rebuilding each one that disagrees with its messages,
    then certifying), or ``check`` under ``--check`` (rank 1 only; a finding
    retracts the stored verification but rebuilds nothing). Exit 0 when every
    required index is consistent (after any rebuild); 1 when ``--check``
    found one that disagrees; 2 usage (argparse); 3 when the step is busy,
    unavailable, deferred, failed its repair or was refused by the disk
    guard, or the store could not be opened.
    """
    from _lib_json_envelope import stamp_schema_version

    fts = _fts_integrity
    as_json = bool(getattr(args, "json", False))
    mode = "check" if getattr(args, "check", False) else "force"
    def error_payload(outcome: str, exc: BaseException) -> int:
        if as_json:
            # The envelope holds on an error payload too: every key the
            # normal envelope carries, with nothing measured.
            print(json.dumps(stamp_schema_version({
                "outcome": outcome,
                "error": str(exc),
                "indexes": [],
                "deferredBy": None,
                "sqliteVersion": sqlite3.sqlite_version,
                "fingerprint": None,
                "state": None,
                "needBytes": None,
                "availBytes": None,
            }, version=1), indent=2))
        return 3

    try:
        result = fts.verify_conversation_fts(mode=mode)
    except fts.StoreOpenError as exc:
        # Only a store that could not be opened; every lock or I/O failure
        # on a write after it opened is an outcome (#1094 review F6).
        eprint(fts.TEXT_OPEN_FAILED.format(error=exc))
        return error_payload("store-unavailable", exc)
    except sqlite3.DatabaseError as exc:
        # A database error from the step's own reads after the store opened
        # (a malformed store, an I/O error): exit 3 like every other failure,
        # never a traceback (#1094 review FR2 verification).
        eprint(fts.TEXT_CHECK_FAILED.format(kind=type(exc).__name__,
                                            error=exc))
        return error_payload("error", exc)
    code = {"verified": 0, "mismatch": 1}.get(result.outcome, 3)
    state = result.state
    if as_json:
        print(json.dumps(stamp_schema_version({
            "outcome": result.outcome,
            "indexes": [
                {"name": ix.name, "before": ix.before, "action": ix.action,
                 "after": ix.after, "seconds": round(ix.seconds, 3)}
                for ix in result.indexes],
            "deferredBy": result.deferred_by,
            "sqliteVersion": result.sqlite_version,
            "fingerprint": result.fingerprint,
            "state": {
                "verified": "verified" if state.verified else "unverified",
                "reason": None if state.verified else state.reason,
                "verifiedAt": state.meta.get("verifiedAt"),
                "lastAttemptAt": state.meta.get("lastAttemptAt"),
            },
            "needBytes": result.need_bytes,
            "availBytes": result.avail_bytes,
        }, version=1), indent=2))
        return code
    for ix in result.indexes:
        if ix.action == "rebuilt":
            dur = fts.format_duration(ix.seconds)
            if ix.after == "consistent":
                print(fts.TEXT_REBUILT.format(name=ix.name, dur=dur))
            elif ix.after == "error":
                print(fts.TEXT_REBUILT_NOT_RECHECKED.format(
                    name=ix.name, dur=dur, error=ix.error))
            else:
                print(fts.TEXT_REBUILT_STILL_BAD.format(name=ix.name,
                                                        dur=dur))
        elif ix.action == "refused":
            print(fts.TEXT_DISK_REFUSED.format(
                name=ix.name,
                need=fts.format_bytes(result.need_bytes or 0),
                avail=fts.format_bytes(result.avail_bytes or 0)))
        elif ix.before == "consistent":
            print(fts.TEXT_CONSISTENT.format(
                name=ix.name, secs=fts.format_secs(ix.seconds)))
        elif ix.before == "mismatch":
            print(fts.TEXT_CHECK_MISMATCH.format(name=ix.name))
        elif ix.before == "error":
            print(fts.TEXT_CHECK_ERROR.format(name=ix.name, error=ix.error))
    if result.outcome == "verified":
        print(fts.TEXT_SUMMARY_OK.format(sqlite_version=result.sqlite_version))
    elif result.outcome == "mismatch":
        print(fts.TEXT_SUMMARY_CHECK_MISMATCH)
    elif result.outcome == "deferred":
        eprint(fts.TEXT_DEFERRED.format(marker=result.deferred_by))
    elif result.outcome == "busy":
        eprint(fts.TEXT_BUSY)
    elif result.outcome == "unavailable":
        eprint(fts.TEXT_UNAVAILABLE)
    elif result.outcome == "disk":
        eprint(fts.TEXT_SUMMARY_DISK)
    elif result.outcome == "repair-failed":
        eprint(fts.TEXT_SUMMARY_REPAIR_FAILED)
    return code
