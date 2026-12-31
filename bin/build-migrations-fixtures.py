#!/usr/bin/env python3
"""Builder: tests/fixtures/migrations/<scenario>/input.{stats,cache}.db.

Deterministic, WAL-mode, TZ=Etc/UTC. Emits the fixtures consumed by
bin/cctally-migrations-test:
  - 02-upgrade-with-some-applied/  — stats has 001+002 applied; cache empty
  - 03-migration-raises-banner-renders/  — stats has 001 applied + test_failure_trigger seeded
  - 07-downgrade-detected-exit-2/  — stats with PRAGMA user_version = 99
  - 09-cache-db-and-stats-db/  — both DBs in distinct mid-states
  - 10-legacy-marker-recognized-by-db-status/  — stats has unprefixed (pre-framework) markers
  - 11-five-hour-dedup-after-backfill/  — stats has jitter-forked snapshot keys, no five_hour_blocks
  - 12-skipped-dedup-not-rerun-after-backfill/  — like 11, but 003 is in schema_migrations_skipped

Per-migration goldens (lazy-adopted; one pair per migration that ships them):
  - per-migration/001_dedup_highest_wins/{pre,post}.sqlite — cache.db pre/post for
    the ccusage-parity dedup migration. Loaded by tests/test_migration_001_per_migration_goldens.py.
  - per-migration/002_conversation_messages_backfill/{pre,post}.sqlite — cache.db
    pre/post for the conversation-viewer backfill (Plan 1). pre = existing install
    with empty conversation_messages; post = backfilled from a synthetic JSONL
    history (pointed at via CLAUDE_CONFIG_DIR; source_path normalized to a stable
    synthetic prefix so the committed golden is portable). Loaded by
    tests/test_migration_002_per_migration_goldens.py.
  - per-migration/003_conversation_reingest_tool_ids/{pre,post}.sqlite — cache.db
    pre/post for the #164 id-aware re-ingest. pre = existing install with an
    id-less conversation_messages row; post = the row UNCHANGED plus the
    conversation_reingest_pending flag + the 003 marker (flag-only handler — the
    clear+backfill run later in sync_cache under the flock). Loaded by
    tests/test_migration_003_per_migration_goldens.py.
  - per-migration/004_conversation_reingest_subagent_kind/{pre,post}.sqlite —
    cache.db pre/post for the #166 subagent-kind re-ingest. pre = existing
    install with 003 applied and an id-aware-but-kind-less conversation_messages
    row; post = the row UNCHANGED plus the conversation_reingest_pending flag
    (reused from 003) + the 004 marker (flag-only handler — the clear+backfill
    run later in sync_cache under the flock). Loaded by
    tests/test_migration_004_per_migration_goldens.py.
  - per-migration/008_recompute_weekly_cost_snapshots_dedup_fix/{pre,pre-cache,post}.sqlite
    — paired stats+cache fixture for the ccusage-parity historical recompute.
    Loaded by tests/test_migration_008_per_migration_goldens.py.
  - per-migration/{001_five_hour_block_models_backfill_v1,
    002_five_hour_block_projects_backfill_v1, 003_merge_5h_block_duplicates_v1,
    004_heal_forked_week_start_date_buckets, 007_observed_pre_credit_pct}/{pre,post}.sqlite
    — the STATS-five backfill goldens (#279 S7 W3). Pre reuses create_stats_db
    except 007 (hardcoded pre-007 week_reset_events sans observed_pre_credit_pct);
    001/002 isolate the backfill cache read to a throwaway work cache.
  - per-migration/{005_conversation_reingest_meta,
    006_conversation_reingest_source_tool_use_id}/{pre,post}.sqlite — the two
    flag-only CACHE re-ingest goldens (#279 S7 W3), same shape as 003/004.

Builder-less goldens: only STATS 005/006 (percent/five-hour reset_event_id) are
hand-built frozen artifacts with NO build_per_migration_* function — they are
intentionally outside the #197 content-idempotency guard (see
tests/test_build_migrations_fixtures_stamps_markers.py).
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
from pathlib import Path

# Make _fixture_builders importable when run directly (bin/ is not on sys.path).
sys.path.insert(0, str(Path(__file__).resolve().parent))

from _fixture_builders import register_fixture_db, create_stats_db  # noqa: E402


def _own_script_thread() -> None:
    """#787 / #861 spec 5.1: once a builder has loaded the cctally namespace,
    this script's thread is a process owner, like the CLI main thread."""
    core = sys.modules.get("_cctally_core")
    if core is not None:
        core.establish_script_owner()


FIXTURES_ROOT = Path(__file__).resolve().parent.parent / "tests" / "fixtures" / "migrations"

# Pinned instant for the stats-five per-migration goldens (W3 backfill, #279 S7).
# Deterministic — never wall-clock — so a builder regen reproduces the same
# content, which the #197 content-idempotency guard asserts
# (tests/test_build_migrations_fixtures_stamps_markers.py; contract per #1030).
TS_STATS_FIVE_APPLIED = "2026-04-30T12:00:00Z"


def _load_db_module():
    """Load the FULL ``bin/cctally`` module so the production stats/cache
    migration handlers can be called directly, then return its
    ``_cctally_db`` sibling.

    Loading ``cctally`` (not just ``_cctally_db``) is required because the
    handlers reach back into the main module via the ``_cctally()`` accessor
    (e.g. ``_compute_block_totals`` / ``_FIVE_HOUR_JITTER_FLOOR_SECONDS``),
    which resolves ``sys.modules["cctally"]`` — unset when the #197 guard
    invokes a builder in isolation. Returns the ``_cctally_db`` module;
    ``mod._cctally_core`` / ``mod.now_utc_iso`` / ``mod._apply_cache_schema``
    / ``mod._STATS_MIGRATIONS`` are the handles the builders patch/read."""
    import importlib.util as ilu
    from importlib.machinery import SourceFileLoader
    bin_dir = Path(__file__).resolve().parent
    loader = SourceFileLoader("cctally", str(bin_dir / "cctally"))
    spec = ilu.spec_from_loader("cctally", loader)
    mod = ilu.module_from_spec(spec)
    sys.modules["cctally"] = mod
    loader.exec_module(mod)
    _own_script_thread()
    return sys.modules["_cctally_db"]


def _stats_handler(mod, name: str):
    for m in mod._STATS_MIGRATIONS:
        if m.name == name:
            return m.handler
    raise SystemExit(f"stats migration {name} not registered")

# Stable timestamps — never use "now"; use these.
TS_001_APPLIED = "2026-04-30T12:00:00Z"
TS_002_APPLIED = "2026-04-30T12:00:00Z"
TS_003_APPLIED = "2026-05-04T08:12:11Z"

# cctally-dev#93: cache.db carries a cache_meta KV table whose
# ``claude_ingest_walk_complete`` row is the migration upgrade-gate's
# ingest-completeness sentinel. The gate PROCEEDs (rows 4/5/6) only when
# this marker is present (walk✓) AND session_entries is non-empty
# (entries✓) — or there's nothing to protect. Every cache.db the builders
# construct now creates the table (production-shape parity via
# _apply_cache_schema); gate-PASSING goldens seed the marker.
WALK_COMPLETE_MARKER = "claude_ingest_walk_complete"
CACHE_META_DDL = """
        CREATE TABLE cache_meta (
            key   TEXT PRIMARY KEY,
            value TEXT
        );
"""


def _new_stats_db(path: Path) -> sqlite3.Connection:
    if path.exists():
        path.unlink()
    register_fixture_db(path)
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(
        "CREATE TABLE schema_migrations (name TEXT PRIMARY KEY, applied_at_utc TEXT NOT NULL)"
    )
    return conn


def _new_cache_db(path: Path) -> sqlite3.Connection:
    if path.exists():
        path.unlink()
    register_fixture_db(path)
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def build_02_upgrade(scenario_dir: Path) -> None:
    scenario_dir.mkdir(parents=True, exist_ok=True)
    stats = scenario_dir / "input.stats.db"
    conn = _new_stats_db(stats)
    conn.execute(
        "INSERT INTO schema_migrations VALUES ('001_five_hour_block_models_backfill_v1', ?)",
        (TS_001_APPLIED,),
    )
    conn.execute(
        "INSERT INTO schema_migrations VALUES ('002_five_hour_block_projects_backfill_v1', ?)",
        (TS_002_APPLIED,),
    )
    # user_version = 0 forces the dispatcher to walk the registry; missing
    # marker for 003_ + dispatcher's test-injection 004_ will be applied.
    conn.commit()
    conn.close()
    cache = scenario_dir / "input.cache.db"
    _new_cache_db(cache).close()


def build_03_failure(scenario_dir: Path) -> None:
    scenario_dir.mkdir(parents=True, exist_ok=True)
    stats = scenario_dir / "input.stats.db"
    conn = _new_stats_db(stats)
    conn.execute(
        "INSERT INTO schema_migrations VALUES ('001_five_hour_block_models_backfill_v1', ?)",
        (TS_001_APPLIED,),
    )
    conn.execute(
        "INSERT INTO schema_migrations VALUES ('002_five_hour_block_projects_backfill_v1', ?)",
        (TS_002_APPLIED,),
    )
    conn.execute(
        "INSERT INTO schema_migrations VALUES ('003_merge_5h_block_duplicates_v1', ?)",
        (TS_003_APPLIED,),
    )
    # Seed the failure trigger so the test-injection migration raises.
    conn.execute("CREATE TABLE test_failure_trigger (sentinel INTEGER)")
    conn.execute("INSERT INTO test_failure_trigger VALUES (1)")
    conn.commit()
    conn.close()
    # Cache.db: pre-bootstrap with the 001 cache migration marker + the
    # cache_meta walk-complete marker (cctally-dev#93) so stats migration
    # 008's cross-DB gate is satisfied by the new ingest-completeness
    # signal during the stats walk. (008's stats.db here holds no
    # weekly_cost_snapshots rows, so data_present=False → the resolver
    # PROCEEDs at row 5 even absent the marker; we still seed the marker
    # for production-shape parity so this golden keeps exercising the
    # PROCEED path the way a real upgraded cache.db would.) Without 008
    # proceeding, it would defer (no error logged) and break BEFORE the
    # test-injection migration runs — silently neutering scenarios
    # 03/04/05/06/08 that depend on the test-injection failure firing.
    # Cache schema mirrors production (_apply_cache_schema) incl. the
    # cache_meta table.
    cache = scenario_dir / "input.cache.db"
    cache_conn = _new_cache_db(cache)
    cache_conn.executescript(
        """
        CREATE TABLE schema_migrations (
            name           TEXT PRIMARY KEY,
            applied_at_utc TEXT NOT NULL
        );
        CREATE TABLE session_files (
            path             TEXT PRIMARY KEY,
            size_bytes       INTEGER NOT NULL,
            mtime_ns         INTEGER NOT NULL,
            last_byte_offset INTEGER NOT NULL,
            last_ingested_at TEXT NOT NULL,
            session_id       TEXT,
            project_path     TEXT
        );
        CREATE TABLE session_entries (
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
            speed               TEXT
        );
        """
        + CACHE_META_DDL
    )
    # 001 cache marker — stamped at TS_003_APPLIED (production-shape).
    cache_conn.execute(
        "INSERT INTO schema_migrations VALUES (?, ?)",
        ("001_dedup_highest_wins", TS_003_APPLIED),
    )
    # cache_meta walk-complete marker — the new gate's walk✓ signal
    # (cctally-dev#93). Replaces the old "post-001 session_files row" proof.
    cache_conn.execute(
        "INSERT INTO cache_meta(key, value) VALUES (?, ?)",
        (WALK_COMPLETE_MARKER, "2026-05-04T08:13:00Z"),
    )
    # session_files row retained for production-shape parity (no longer
    # the gate signal post-cctally-dev#93).
    cache_conn.execute(
        "INSERT INTO session_files "
        "(path, size_bytes, mtime_ns, last_byte_offset, last_ingested_at, "
        " session_id, project_path) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            "/fake/.claude/projects/p1/sess-a.jsonl",
            100, 1_700_000_000_000_000_000, 100,
            "2026-05-04T08:13:00Z",
            "sess-a", "p1",
        ),
    )
    cache_conn.commit()
    cache_conn.close()


def build_07_downgrade(scenario_dir: Path) -> None:
    scenario_dir.mkdir(parents=True, exist_ok=True)
    stats = scenario_dir / "input.stats.db"
    conn = _new_stats_db(stats)
    # Pre-stamp three real markers so the registry-walk would fast-path,
    # then overwrite user_version = 99 to trigger DowngradeDetected.
    conn.execute(
        "INSERT INTO schema_migrations VALUES ('001_five_hour_block_models_backfill_v1', ?)",
        (TS_001_APPLIED,),
    )
    conn.execute(
        "INSERT INTO schema_migrations VALUES ('002_five_hour_block_projects_backfill_v1', ?)",
        (TS_002_APPLIED,),
    )
    conn.execute(
        "INSERT INTO schema_migrations VALUES ('003_merge_5h_block_duplicates_v1', ?)",
        (TS_003_APPLIED,),
    )
    conn.commit()
    conn.execute("PRAGMA user_version = 99")
    conn.commit()
    conn.close()


def build_09_both(scenario_dir: Path) -> None:
    scenario_dir.mkdir(parents=True, exist_ok=True)
    # Stats: all three real markers applied, no failure trigger.
    stats = scenario_dir / "input.stats.db"
    conn = _new_stats_db(stats)
    for name, ts in [
        ("001_five_hour_block_models_backfill_v1", TS_001_APPLIED),
        ("002_five_hour_block_projects_backfill_v1", TS_002_APPLIED),
        ("003_merge_5h_block_duplicates_v1", TS_003_APPLIED),
    ]:
        conn.execute("INSERT INTO schema_migrations VALUES (?, ?)", (name, ts))
    conn.commit()
    conn.close()
    # Cache: empty (fresh-install path on next open).
    cache = scenario_dir / "input.cache.db"
    _new_cache_db(cache).close()


def build_10_legacy_markers(scenario_dir: Path) -> None:
    """Stats.db carrying pre-framework unprefixed marker rows. Validates
    that cmd_db_status (raw sqlite3, bypasses open_db()) treats legacy
    names as already-applied via the alias map — fix for the review
    finding where the first `cctally db status` after upgrade reports
    legacy-marker DBs as pending."""
    scenario_dir.mkdir(parents=True, exist_ok=True)
    stats = scenario_dir / "input.stats.db"
    conn = _new_stats_db(stats)
    for legacy_name, ts in [
        ("five_hour_block_models_backfill_v1",   TS_001_APPLIED),
        ("five_hour_block_projects_backfill_v1", TS_002_APPLIED),
        ("merge_5h_block_duplicates_v1",         TS_003_APPLIED),
    ]:
        conn.execute(
            "INSERT INTO schema_migrations VALUES (?, ?)", (legacy_name, ts)
        )
    conn.commit()
    conn.close()


def build_11_five_hour_dedup_after_backfill(scenario_dir: Path) -> None:
    """Stats.db with jitter-forked five_hour_window_key values across two
    weekly_usage_snapshots rows that represent the same physical 5h
    window — and an empty five_hour_blocks. Validates that open_db()
    re-runs the dedup migration after the historical backfill creates
    duplicates from those forked snapshot keys.

    Two snapshots seeded with five_hour_window_key=1730000000 and
    1730000600 (600s apart, i.e. one canonical-floor bucket apart but
    well within the dedup migration's 1800s grouping window). Without
    the fix, backfill creates 2 parent rows that the already-stamped
    dedup marker prevents from ever being merged.
    """
    scenario_dir.mkdir(parents=True, exist_ok=True)
    stats = scenario_dir / "input.stats.db"
    if stats.exists():
        stats.unlink()
    conn = sqlite3.connect(stats)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(
        "CREATE TABLE schema_migrations "
        "(name TEXT PRIMARY KEY, applied_at_utc TEXT NOT NULL)"
    )
    # Seed weekly_usage_snapshots with the columns open_db() would create
    # plus the columns it adds via add_column_if_missing — pre-populating
    # five_hour_window_key bypasses the canonicalization backfill (which
    # only fills NULL keys) and lets us preserve the forked values.
    conn.execute(
        """
        CREATE TABLE weekly_usage_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            captured_at_utc TEXT NOT NULL,
            week_start_date TEXT NOT NULL,
            week_end_date TEXT NOT NULL,
            week_start_at TEXT,
            week_end_at TEXT,
            weekly_percent REAL NOT NULL,
            page_url TEXT,
            source TEXT NOT NULL DEFAULT 'userscript',
            payload_json TEXT NOT NULL,
            five_hour_percent REAL,
            five_hour_resets_at TEXT,
            five_hour_window_key INTEGER
        )
        """
    )
    rows = [
        # epoch 1730000000 = 2024-10-27T01:13:20Z; window_key = epoch.
        # (Both epochs are exact multiples of 600 so canonical floor == epoch.)
        ("2024-10-26T22:00:00+00:00", "2024-10-21", "2024-10-27",
         "2024-10-21T00:00:00+00:00", "2024-10-28T00:00:00+00:00",
         12.0, "{}", 50.0, "2024-10-27T01:13:20+00:00", 1730000000),
        # epoch 1730000600 = 2024-10-27T01:23:20Z; one canonical bucket later.
        ("2024-10-26T22:05:00+00:00", "2024-10-21", "2024-10-27",
         "2024-10-21T00:00:00+00:00", "2024-10-28T00:00:00+00:00",
         13.0, "{}", 60.0, "2024-10-27T01:23:20+00:00", 1730000600),
    ]
    conn.executemany(
        "INSERT INTO weekly_usage_snapshots ("
        "captured_at_utc, week_start_date, week_end_date, "
        "week_start_at, week_end_at, weekly_percent, payload_json, "
        "five_hour_percent, five_hour_resets_at, five_hour_window_key"
        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        rows,
    )
    # Seed 001+002 markers so the only stats-side migration that would
    # walk against five_hour_blocks is 003 (then the test-injection 004
    # fires harmlessly per CCTALLY_MIGRATION_TEST_MODE).
    conn.execute(
        "INSERT INTO schema_migrations VALUES ('001_five_hour_block_models_backfill_v1', ?)",
        (TS_001_APPLIED,),
    )
    conn.execute(
        "INSERT INTO schema_migrations VALUES ('002_five_hour_block_projects_backfill_v1', ?)",
        (TS_002_APPLIED,),
    )
    conn.commit()
    conn.close()


def build_12_skipped_dedup_not_rerun(scenario_dir: Path) -> None:
    """Same forked-snapshot topology as scenario 11, but the operator has
    marked 003_merge_5h_block_duplicates_v1 as skipped via `cctally db
    skip`. Validates that open_db()'s post-backfill rerun honors the
    skip and does NOT back-door run the handler. Expected post-state:
    five_hour_blocks count == 2 (forked rows kept un-merged), and
    schema_migrations_skipped still carries 003 (operator's choice
    intact).
    """
    scenario_dir.mkdir(parents=True, exist_ok=True)
    stats = scenario_dir / "input.stats.db"
    if stats.exists():
        stats.unlink()
    conn = sqlite3.connect(stats)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(
        "CREATE TABLE schema_migrations "
        "(name TEXT PRIMARY KEY, applied_at_utc TEXT NOT NULL)"
    )
    # Mirror cmd_db_skip's table shape (created lazily by that command).
    conn.execute(
        "CREATE TABLE schema_migrations_skipped ("
        "name TEXT PRIMARY KEY, "
        "skipped_at_utc TEXT NOT NULL, "
        "reason TEXT)"
    )
    conn.execute(
        """
        CREATE TABLE weekly_usage_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            captured_at_utc TEXT NOT NULL,
            week_start_date TEXT NOT NULL,
            week_end_date TEXT NOT NULL,
            week_start_at TEXT,
            week_end_at TEXT,
            weekly_percent REAL NOT NULL,
            page_url TEXT,
            source TEXT NOT NULL DEFAULT 'userscript',
            payload_json TEXT NOT NULL,
            five_hour_percent REAL,
            five_hour_resets_at TEXT,
            five_hour_window_key INTEGER
        )
        """
    )
    rows = [
        ("2024-10-26T22:00:00+00:00", "2024-10-21", "2024-10-27",
         "2024-10-21T00:00:00+00:00", "2024-10-28T00:00:00+00:00",
         12.0, "{}", 50.0, "2024-10-27T01:13:20+00:00", 1730000000),
        ("2024-10-26T22:05:00+00:00", "2024-10-21", "2024-10-27",
         "2024-10-21T00:00:00+00:00", "2024-10-28T00:00:00+00:00",
         13.0, "{}", 60.0, "2024-10-27T01:23:20+00:00", 1730000600),
    ]
    conn.executemany(
        "INSERT INTO weekly_usage_snapshots ("
        "captured_at_utc, week_start_date, week_end_date, "
        "week_start_at, week_end_at, weekly_percent, payload_json, "
        "five_hour_percent, five_hour_resets_at, five_hour_window_key"
        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        rows,
    )
    # Mark 001+002 applied (same as scenario 11), and seed the skip
    # marker for 003. The dispatcher will honor the skip and advance
    # user_version when all migrations are applied OR skipped — so the
    # post-backfill rerun is the only path that could back-door the
    # handler. This scenario verifies it doesn't.
    conn.execute(
        "INSERT INTO schema_migrations VALUES ('001_five_hour_block_models_backfill_v1', ?)",
        (TS_001_APPLIED,),
    )
    conn.execute(
        "INSERT INTO schema_migrations VALUES ('002_five_hour_block_projects_backfill_v1', ?)",
        (TS_002_APPLIED,),
    )
    conn.execute(
        "INSERT INTO schema_migrations_skipped VALUES "
        "('003_merge_5h_block_duplicates_v1', ?, ?)",
        (TS_003_APPLIED, "harness skip"),
    )
    conn.commit()
    conn.close()


def build_per_migration_001_dedup_highest_wins(scenario_dir: Path) -> None:
    """Per-migration goldens for cache migration ``001_dedup_highest_wins``.

    Emits two cache.db files:
      * pre.sqlite  — cache schema + 2 ``session_files`` rows + 3 synthetic
        ``session_entries`` "loser" rows (the streaming-intermediate shape:
        ``output_tokens=1``, no ``speed`` field) + a ``cache_meta``
        ``claude_ingest_walk_complete`` marker (a stale pre-dedup walk-complete
        sentinel that 001 must clear, cctally-dev#93 D5). schema_migrations
        is empty.
      * post.sqlite — same DB after running the production migration handler.
        Both seeded tables are empty; the ``cache_meta`` marker is CLEARED
        (001 DELETEs it atomically with the wipe); ``schema_migrations`` has
        one row ``(001_dedup_highest_wins, <iso>)``.

    Loaded by ``tests/test_migration_001_per_migration_goldens.py``.
    Spec: docs/superpowers/specs/2026-05-22-ccusage-dedup-parity.md §I4.
    """
    # Note: cache 001 is the #140 "lone carve-out" — its handler self-stamps the
    # schema_migrations marker (atomic with the destructive wipe) using a
    # wall-clock now_utc_iso(). Left as-is that made post.sqlite the ONLY
    # non-deterministic per-migration golden (a rebuild churned the applied_at_utc
    # bytes). Issue #197: _build_post overwrites that stamp with a PINNED value
    # after the handler returns, so the committed golden is byte-idempotent like
    # every other per-migration golden. The production carve-out is untouched —
    # only the fixture's stamp is pinned. The per-migration goldens test does NOT
    # assert applied_at_utc's value (only its presence).
    TS_001_APPLIED_PIN = "2026-04-15T16:00:00Z"
    scenario_dir.mkdir(parents=True, exist_ok=True)
    pre = scenario_dir / "pre.sqlite"
    post = scenario_dir / "post.sqlite"

    def _build_pre(path: Path) -> None:
        if path.exists():
            path.unlink()
        register_fixture_db(path)
        conn = sqlite3.connect(path)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            # Cache schema (mirror of bin/_fixture_builders.create_cache_db,
            # minus the codex side which is unaffected by this migration).
            conn.executescript(
                """
                CREATE TABLE session_files (
                    path             TEXT PRIMARY KEY,
                    size_bytes       INTEGER NOT NULL,
                    mtime_ns         INTEGER NOT NULL,
                    last_byte_offset INTEGER NOT NULL,
                    last_ingested_at TEXT NOT NULL,
                    session_id       TEXT,
                    project_path     TEXT
                );
                CREATE INDEX idx_session_files_session_id
                    ON session_files(session_id);

                CREATE TABLE session_entries (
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
                    speed               TEXT
                );
                CREATE INDEX idx_entries_timestamp
                    ON session_entries(timestamp_utc);
                CREATE INDEX idx_entries_source
                    ON session_entries(source_path);
                CREATE UNIQUE INDEX idx_entries_dedup
                    ON session_entries(msg_id, req_id)
                    WHERE msg_id IS NOT NULL AND req_id IS NOT NULL;

                CREATE TABLE schema_migrations (
                    name           TEXT PRIMARY KEY,
                    applied_at_utc TEXT NOT NULL
                );

                CREATE TABLE cache_meta (
                    key   TEXT PRIMARY KEY,
                    value TEXT
                );
                """
            )
            # Seed a stale walk-complete marker so post.sqlite can
            # demonstrate 001's atomic marker-CLEAR (cctally-dev#93 D5):
            # a wiped session_entries must never coexist with a "complete
            # walk" marker.
            conn.execute(
                "INSERT INTO cache_meta(key, value) VALUES (?, ?)",
                ("claude_ingest_walk_complete", "2026-04-15T16:00:00Z"),
            )
            # Seed 2 session_files rows.
            conn.executemany(
                "INSERT INTO session_files "
                "(path, size_bytes, mtime_ns, last_byte_offset, last_ingested_at, "
                " session_id, project_path) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                [
                    ("/fake/.claude/projects/p1/sess-a.jsonl", 1024,
                     1_700_000_000_000_000_000, 1024,
                     "2026-04-15T15:00:00Z", "sess-a", "p1"),
                    ("/fake/.claude/projects/p1/sess-b.jsonl", 2048,
                     1_700_000_001_000_000_000, 2048,
                     "2026-04-15T15:00:00Z", "sess-b", "p1"),
                ],
            )
            # Seed 3 "loser" session_entries — streaming-intermediate rows
            # (output_tokens=1, no speed). These represent the bug state
            # the migration is designed to wipe.
            conn.executemany(
                "INSERT INTO session_entries "
                "(source_path, line_offset, timestamp_utc, model, msg_id, "
                " req_id, input_tokens, output_tokens, cache_create_tokens, "
                " cache_read_tokens, usage_extra_json, cost_usd_raw) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    ("/fake/.claude/projects/p1/sess-a.jsonl", 100,
                     "2026-04-15T15:00:00Z", "claude-opus-4-7",
                     "m1", "r1", 100, 1, 0, 50, None, None),
                    ("/fake/.claude/projects/p1/sess-a.jsonl", 200,
                     "2026-04-15T15:00:10Z", "claude-opus-4-7",
                     "m2", "r2", 100, 2, 0, 50, None, None),
                    ("/fake/.claude/projects/p1/sess-b.jsonl", 100,
                     "2026-04-15T15:00:20Z", "claude-opus-4-7",
                     "m3", "r3", 100, 3, 0, 50, None, None),
                ],
            )
            conn.commit()
        finally:
            conn.close()

    def _build_post(src: Path, dst: Path) -> None:
        # Copy pre -> post, then run the handler against the copy.
        if dst.exists():
            dst.unlink()
        import shutil
        shutil.copy(src, dst)
        register_fixture_db(dst)
        # Load _cctally_db so we can call the registered handler.
        # Use SourceFileLoader-style import so the production handler is
        # the exact thing we exercise (no copy-paste drift).
        import importlib.util as ilu
        bin_dir = Path(__file__).resolve().parent
        spec = ilu.spec_from_file_location(
            "_cctally_db", bin_dir / "_cctally_db.py",
        )
        mod = ilu.module_from_spec(spec)
        # _cctally_db imports `_cctally_core`, which is on sys.path because
        # bin/ was prepended at the top of this script. Register in
        # sys.modules BEFORE exec_module so the @dataclass decorator can
        # look the module up (dataclasses.py walks cls.__module__ via
        # sys.modules during _process_class).
        sys.modules["_cctally_db"] = mod
        spec.loader.exec_module(mod)
        _own_script_thread()
        handler = None
        for m in mod._CACHE_MIGRATIONS:
            if m.name == "001_dedup_highest_wins":
                handler = m.handler
                break
        if handler is None:
            raise SystemExit("001_dedup_highest_wins not registered")
        conn = sqlite3.connect(dst)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            handler(conn)
            # #197: the handler self-stamped the 001 marker with a wall-clock
            # now_utc_iso() (the #140 cache-001 carve-out). Overwrite it with a
            # pinned value so the committed golden is byte-idempotent across
            # rebuilds. Production behavior is unchanged — only this fixture's
            # stamp is pinned; the per-migration test asserts the marker's
            # PRESENCE, not its applied_at_utc value.
            conn.execute(
                "UPDATE schema_migrations SET applied_at_utc = ? "
                "WHERE name = '001_dedup_highest_wins'",
                (TS_001_APPLIED_PIN,),
            )
            conn.commit()
        finally:
            conn.close()

    _build_pre(pre)
    _build_post(pre, post)


def build_per_migration_011_budget_milestone_period_keys(
    scenario_dir: Path,
) -> None:
    """Per-migration goldens for stats migration
    ``011_budget_milestone_period_keys`` (#137).

    Emits two stats.db files:
      * pre.sqlite  — OLD-shape ``budget_milestones`` / ``codex_budget_milestones``
        / ``projected_milestones`` (no ``period`` column, narrow UNIQUE) +
        one seeded crossing each + ``schema_migrations`` rows for every
        production migration THROUGH 010 (so the fixture represents a
        fully-migrated pre-011 stats.db). 011's marker is absent.
      * post.sqlite — same DB after running the production 011 handler:
        each table gains a nullable ``period`` (historical rows -> NULL), the
        period-inclusive UNIQUE is in place, and the 011 marker is stamped.

    Loaded by ``tests/test_migration_011_per_migration_goldens.py``.
    Spec: docs/superpowers/specs/2026-06-05-budget-milestone-period-column-design.md.
    """
    # Note: post.sqlite's schema_migrations.applied_at_utc is a wall-clock
    # now_utc_iso() stamped by the real migration handler, so a rebuild churns
    # a few bytes there. The per-migration goldens test deliberately does NOT
    # assert applied_at_utc — this is expected, not a phantom dirty fixture.
    scenario_dir.mkdir(parents=True, exist_ok=True)
    pre = scenario_dir / "pre.sqlite"
    post = scenario_dir / "post.sqlite"

    def _build_pre(path: Path) -> None:
        if path.exists():
            path.unlink()
        register_fixture_db(path)
        conn = sqlite3.connect(path)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(
                """
                CREATE TABLE schema_migrations (
                    name           TEXT PRIMARY KEY,
                    applied_at_utc TEXT NOT NULL
                );
                CREATE TABLE budget_milestones (
                    id              INTEGER PRIMARY KEY AUTOINCREMENT,
                    week_start_at   TEXT    NOT NULL,
                    threshold       INTEGER NOT NULL,
                    budget_usd      REAL    NOT NULL,
                    spent_usd       REAL    NOT NULL,
                    consumption_pct REAL    NOT NULL,
                    crossed_at_utc  TEXT    NOT NULL,
                    alerted_at      TEXT,
                    UNIQUE(week_start_at, threshold)
                );
                CREATE TABLE codex_budget_milestones (
                    id              INTEGER PRIMARY KEY AUTOINCREMENT,
                    period_start_at TEXT    NOT NULL,
                    threshold       INTEGER NOT NULL,
                    budget_usd      REAL    NOT NULL,
                    spent_usd       REAL    NOT NULL,
                    consumption_pct REAL    NOT NULL,
                    crossed_at_utc  TEXT    NOT NULL,
                    alerted_at      TEXT,
                    UNIQUE(period_start_at, threshold)
                );
                CREATE TABLE projected_milestones (
                    id              INTEGER PRIMARY KEY AUTOINCREMENT,
                    week_start_at   TEXT    NOT NULL,
                    metric          TEXT    NOT NULL,
                    threshold       INTEGER NOT NULL,
                    projected_value REAL    NOT NULL,
                    denominator     REAL    NOT NULL,
                    crossed_at_utc  TEXT    NOT NULL,
                    alerted_at      TEXT,
                    UNIQUE(week_start_at, metric, threshold)
                );
                """
            )
            # Seed schema_migrations with every production migration THROUGH
            # 010 (011 absent), so the pre.sqlite is a fully-migrated pre-011
            # stats.db. Imported from the real registry to avoid drift.
            for name in _PRE_011_PRODUCTION_MIGRATION_NAMES():
                conn.execute(
                    "INSERT OR IGNORE INTO schema_migrations "
                    "(name, applied_at_utc) VALUES (?, ?)",
                    (name, "2026-05-22T00:00:00Z"),
                )
            conn.execute("PRAGMA user_version = 10")
            conn.execute(
                "INSERT INTO budget_milestones (week_start_at, threshold, "
                "budget_usd, spent_usd, consumption_pct, crossed_at_utc, "
                "alerted_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("2026-06-01T00:00:00+00:00", 90, 300.0, 271.0, 90.3,
                 "2026-06-05T00:00:00Z", "2026-06-05T00:00:00Z"),
            )
            conn.execute(
                "INSERT INTO codex_budget_milestones (period_start_at, "
                "threshold, budget_usd, spent_usd, consumption_pct, "
                "crossed_at_utc, alerted_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("2026-06-01T00:00:00+00:00", 100, 200.0, 210.0, 105.0,
                 "2026-06-05T00:00:00Z", "2026-06-05T00:00:00Z"),
            )
            conn.execute(
                "INSERT INTO projected_milestones (week_start_at, metric, "
                "threshold, projected_value, denominator, crossed_at_utc, "
                "alerted_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("2026-06-01T00:00:00+00:00", "codex_budget_usd", 90, 195.0,
                 200.0, "2026-06-05T00:00:00Z", "2026-06-05T00:00:00Z"),
            )
            conn.commit()
        finally:
            conn.close()

    def _build_post(src: Path, dst: Path) -> None:
        if dst.exists():
            dst.unlink()
        import shutil
        shutil.copy(src, dst)
        register_fixture_db(dst)
        handler = None
        for m in _load_cctally_db_module()._STATS_MIGRATIONS:
            if m.name == "011_budget_milestone_period_keys":
                handler = m.handler
                break
        if handler is None:
            raise SystemExit("011_budget_milestone_period_keys not registered")
        conn = sqlite3.connect(dst)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            handler(conn)
        finally:
            conn.close()

    _build_pre(pre)
    _build_post(pre, post)


def build_per_migration_012_unify_budget_milestones_vendor(
    scenario_dir: Path,
) -> None:
    """Per-migration goldens for stats migration
    ``012_unify_budget_milestones_vendor`` (#143).

    Emits two stats.db files:
      * pre.sqlite  — through-011 stats.db: v011-shape ``budget_milestones`` +
        ``codex_budget_milestones`` (period column, period-inclusive UNIQUE) +
        ``projected_milestones``, one seeded crossing in budget (vendor-to-be
        'claude'), one in codex (vendor-to-be 'codex'), and one projected row.
        ``schema_migrations`` carries every production migration THROUGH 011
        (012 absent), so the fixture represents a fully-migrated pre-012
        stats.db.
      * post.sqlite — same DB after running the production 012 handler: unified
        vendor-tagged ``budget_milestones`` (claude+codex rows), the Codex table
        dropped. (The 012 marker is NOT stamped by the handler — the dispatcher
        owns the central stamp per #140; the per-migration test does not assert
        it, matching the 011 golden.)

    Loaded by ``tests/test_migration_012_per_migration_goldens.py``.
    Spec: docs/superpowers/specs/2026-06-06-unify-budget-milestones-vendor-design.md.
    """
    # Note: like the 011 builder, post.sqlite's schema_migrations.applied_at_utc
    # is a wall-clock stamp on rebuild and SQLite stamps a writer-version in
    # bytes 96-99 on every write — register_fixture_db() zeroes the latter at
    # exit; the per-migration test deliberately does not assert applied_at_utc.
    scenario_dir.mkdir(parents=True, exist_ok=True)
    pre = scenario_dir / "pre.sqlite"
    post = scenario_dir / "post.sqlite"

    def _build_pre(path: Path) -> None:
        if path.exists():
            path.unlink()
        register_fixture_db(path)
        conn = sqlite3.connect(path)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(
                """
                CREATE TABLE schema_migrations (
                    name           TEXT PRIMARY KEY,
                    applied_at_utc TEXT NOT NULL
                );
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
                );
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
                );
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
                );
                """
            )
            # Seed schema_migrations with every production migration THROUGH
            # 011 (012 absent), so the pre.sqlite is a fully-migrated pre-012
            # stats.db. Imported from the real registry to avoid drift.
            for name in _THROUGH_011_PRODUCTION_MIGRATION_NAMES():
                conn.execute(
                    "INSERT OR IGNORE INTO schema_migrations "
                    "(name, applied_at_utc) VALUES (?, ?)",
                    (name, "2026-06-06T00:00:00Z"),
                )
            conn.execute(
                "INSERT INTO budget_milestones (week_start_at, period, "
                "threshold, budget_usd, spent_usd, consumption_pct, "
                "crossed_at_utc, alerted_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                ("2026-06-01T00:00:00+00:00", "subscription-week", 90, 100.0,
                 95.0, 95.0, "2026-06-02T00:00:00Z", "2026-06-02T00:00:00Z"),
            )
            conn.execute(
                "INSERT INTO codex_budget_milestones (period_start_at, period, "
                "threshold, budget_usd, spent_usd, consumption_pct, "
                "crossed_at_utc, alerted_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                ("2026-06-01T00:00:00+00:00", "calendar-month", 100, 200.0,
                 210.0, 105.0, "2026-06-03T00:00:00Z", "2026-06-03T00:00:00Z"),
            )
            conn.execute(
                "INSERT INTO projected_milestones (week_start_at, period, "
                "metric, threshold, projected_value, denominator, "
                "crossed_at_utc, alerted_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                ("2026-06-01T00:00:00+00:00", "subscription-week",
                 "codex_budget_usd", 90, 195.0, 200.0, "2026-06-03T00:00:00Z",
                 "2026-06-03T00:00:00Z"),
            )
            conn.commit()
        finally:
            conn.close()

    def _build_post(src: Path, dst: Path) -> None:
        if dst.exists():
            dst.unlink()
        import shutil
        shutil.copy(src, dst)
        register_fixture_db(dst)
        handler = None
        for m in _load_cctally_db_module()._STATS_MIGRATIONS:
            if m.name == "012_unify_budget_milestones_vendor":
                handler = m.handler
                break
        if handler is None:
            raise SystemExit("012_unify_budget_milestones_vendor not registered")
        conn = sqlite3.connect(dst)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            handler(conn)
        finally:
            conn.close()

    _build_pre(pre)
    _build_post(pre, post)


def _load_cctally_db_module():
    """Import the real ``_cctally_db`` module so fixture builders exercise the
    exact production migration handlers (no copy-paste drift)."""
    import importlib.util as ilu

    bin_dir = Path(__file__).resolve().parent
    spec = ilu.spec_from_file_location("_cctally_db", bin_dir / "_cctally_db.py")
    mod = ilu.module_from_spec(spec)
    # Register in sys.modules BEFORE exec_module so the @dataclass decorator can
    # resolve the module via cls.__module__ during _process_class.
    sys.modules["_cctally_db"] = mod
    spec.loader.exec_module(mod)
    _own_script_thread()
    return mod


def _PRE_011_PRODUCTION_MIGRATION_NAMES():
    """Names of every production stats migration through 010 (011 excluded) —
    read from the real registry to stay drift-free."""
    return [
        m.name
        for m in _load_cctally_db_module()._STATS_MIGRATIONS
        if m.seq <= 10
        and not m.name.endswith("_test_failure_injection")
    ]


def _THROUGH_011_PRODUCTION_MIGRATION_NAMES():
    """Names of every production stats migration through 011 (012 excluded) —
    read from the real registry to stay drift-free. Used to seed the 012
    per-migration pre.sqlite as a fully-migrated pre-012 stats.db (#143)."""
    return [
        m.name
        for m in _load_cctally_db_module()._STATS_MIGRATIONS
        if m.seq <= 11 and not m.name.endswith("_test_failure_injection")
    ]


def _THROUGH_012_PRODUCTION_MIGRATION_NAMES():
    """Names that a pre-013 stats golden has already applied."""
    return [
        m.name
        for m in _load_cctally_db_module()._STATS_MIGRATIONS
        if m.seq <= 12 and not m.name.endswith("_test_failure_injection")
    ]


def build_per_migration_013_codex_quota_projection_state(
    scenario_dir: Path,
) -> None:
    """Generate pre/post stats fixtures for the idempotent 013 schema arm."""
    scenario_dir.mkdir(parents=True, exist_ok=True)
    pre = scenario_dir / "pre.sqlite"
    post = scenario_dir / "post.sqlite"
    if pre.exists():
        pre.unlink()
    register_fixture_db(pre)
    conn = sqlite3.connect(pre)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(
            "CREATE TABLE schema_migrations "
            "(name TEXT PRIMARY KEY, applied_at_utc TEXT NOT NULL)"
        )
        conn.executemany(
            "INSERT INTO schema_migrations(name, applied_at_utc) VALUES (?, ?)",
            [(name, TS_STATS_FIVE_APPLIED) for name in _THROUGH_012_PRODUCTION_MIGRATION_NAMES()],
        )
        conn.execute("PRAGMA user_version = 12")
        conn.commit()
    finally:
        conn.close()
    if post.exists():
        post.unlink()
    import shutil
    shutil.copy(pre, post)
    register_fixture_db(post)
    db = _load_cctally_db_module()
    handler = next(
        migration.handler for migration in db._STATS_MIGRATIONS
        if migration.name == "013_codex_quota_projection_state"
    )
    conn = sqlite3.connect(post)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        handler(conn)
        conn.commit()
    finally:
        conn.close()


def build_per_migration_008_recompute_weekly_cost_snapshots_dedup_fix(
    scenario_dir: Path,
) -> None:
    """Per-migration goldens for stats migration
    ``008_recompute_weekly_cost_snapshots_dedup_fix``.

    Emits THREE SQLite files (paired-DB pattern — first per-migration
    scenario to need it):
      * ``pre.sqlite``  — stats.db with 3 ``weekly_cost_snapshots`` rows:
        one ``(mode='auto', project=NULL)`` with a stale pre-fix cost
        (should be recomputed), one ``(mode='display', …)`` (must NOT
        change), one ``(mode='auto', project='myproj')`` (must NOT
        change). ``schema_migrations`` is empty for 008.
      * ``pre-cache.sqlite`` — cache.db sidecar with the 001 marker, the
        ``cache_meta`` ``claude_ingest_walk_complete`` marker (the new
        gate's walk✓ PROCEED signal, cctally-dev#93), a ``session_files``
        row (production-shape parity), and ONE ``session_entries`` row
        whose ``model='claude-opus-4-7'`` and ``output_tokens=1000``
        falls inside the auto-row's
        ``[range_start_iso, range_end_iso)`` window — recomputed cost
        is $0.025 at the embedded $25/Mtok opus output rate.
      * ``post.sqlite`` — same as pre.sqlite after running the
        production handler against the paired cache: row 1 updated to
        $0.025, rows 2 & 3 unchanged, ``schema_migrations`` carries the
        008 row.

    Loaded by ``tests/test_migration_008_per_migration_goldens.py``.
    Spec: docs/superpowers/specs/2026-05-22-ccusage-dedup-parity.md §I3.
    """
    # Note: #140 moved the schema_migrations marker stamp out of the handler and
    # into the dispatcher's central _stamp_applied. Builders bypass the
    # dispatcher, so _build_post applies that stamp itself with a pinned
    # applied_at_utc (TS_008_APPLIED) — the marker is present (the per-migration
    # test asserts it) and the committed golden stays rebuild-deterministic
    # (issue #194). The test deliberately does not assert applied_at_utc's value.
    scenario_dir.mkdir(parents=True, exist_ok=True)
    pre_stats = scenario_dir / "pre.sqlite"
    pre_cache = scenario_dir / "pre-cache.sqlite"
    post_stats = scenario_dir / "post.sqlite"

    # Stable timestamp used by the seeded post-001 ingest row so the
    # gate's Layer B (last_ingested_at > applied_at_utc) passes
    # deterministically.
    TS_001_APPLIED = "2026-05-22T00:00:00Z"
    TS_POST_001_INGEST = "2026-05-22T01:00:00Z"
    # Pinned marker stamp for 008 (applied after the post-001 ingest). The
    # dispatcher owns the central stamp post-#140; _build_post applies it
    # explicitly with this fixed value so the committed golden carries the
    # marker AND stays rebuild-deterministic (issue #194).
    TS_008_APPLIED = "2026-05-22T02:00:00Z"
    RANGE_START = "2026-05-15T00:00:00+00:00"
    RANGE_END = "2026-05-22T00:00:00+00:00"
    ENTRY_TS = "2026-05-18T00:00:00Z"

    def _build_pre_stats(path: Path) -> None:
        if path.exists():
            path.unlink()
        register_fixture_db(path)
        conn = sqlite3.connect(path)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(
                """
                CREATE TABLE schema_migrations (
                    name           TEXT PRIMARY KEY,
                    applied_at_utc TEXT NOT NULL
                );
                CREATE TABLE weekly_cost_snapshots (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    captured_at_utc TEXT NOT NULL,
                    week_start_date TEXT NOT NULL,
                    week_end_date   TEXT NOT NULL,
                    week_start_at   TEXT,
                    week_end_at     TEXT,
                    range_start_iso TEXT,
                    range_end_iso   TEXT,
                    cost_usd        REAL NOT NULL,
                    source          TEXT NOT NULL DEFAULT 'cctally-range-cost',
                    mode            TEXT NOT NULL DEFAULT 'auto',
                    project         TEXT
                );
                """
            )
            conn.executemany(
                "INSERT INTO weekly_cost_snapshots "
                "(captured_at_utc, week_start_date, week_end_date, "
                " range_start_iso, range_end_iso, cost_usd, mode, project) "
                "VALUES (?,?,?,?,?,?,?,?)",
                [
                    # row 1 — auto/no-project: 100.0 is the pre-fix stale value.
                    (
                        "2026-05-22T00:00:00Z",
                        "2026-05-15", "2026-05-22",
                        RANGE_START, RANGE_END,
                        100.0, "auto", None,
                    ),
                    # row 2 — mode='display': 999.0 is user-supplied; preserve.
                    (
                        "2026-05-22T00:00:00Z",
                        "2026-05-15", "2026-05-22",
                        RANGE_START, RANGE_END,
                        999.0, "display", None,
                    ),
                    # row 3 — auto + project='myproj': per-project scope; preserve.
                    (
                        "2026-05-22T00:00:00Z",
                        "2026-05-15", "2026-05-22",
                        RANGE_START, RANGE_END,
                        50.0, "auto", "myproj",
                    ),
                ],
            )
            conn.commit()
        finally:
            conn.close()

    def _build_pre_cache(path: Path) -> None:
        if path.exists():
            path.unlink()
        register_fixture_db(path)
        conn = sqlite3.connect(path)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(
                """
                CREATE TABLE schema_migrations (
                    name           TEXT PRIMARY KEY,
                    applied_at_utc TEXT NOT NULL
                );
                CREATE TABLE session_files (
                    path             TEXT PRIMARY KEY,
                    size_bytes       INTEGER NOT NULL,
                    mtime_ns         INTEGER NOT NULL,
                    last_byte_offset INTEGER NOT NULL,
                    last_ingested_at TEXT NOT NULL,
                    session_id       TEXT,
                    project_path     TEXT
                );
                CREATE TABLE session_entries (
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
                    speed               TEXT
                );
                """
                + CACHE_META_DDL
            )
            conn.execute(
                "INSERT INTO schema_migrations VALUES (?, ?)",
                ("001_dedup_highest_wins", TS_001_APPLIED),
            )
            # cache_meta walk-complete marker — the new gate's walk✓ PROCEED
            # signal (cctally-dev#93). Paired with the non-empty
            # session_entries seeded below, this is the row-6 PROCEED
            # topology. Replaces the old "post-001 session_files row" proof.
            conn.execute(
                "INSERT INTO cache_meta(key, value) VALUES (?, ?)",
                (WALK_COMPLETE_MARKER, TS_POST_001_INGEST),
            )
            # session_files row retained for production-shape parity (no
            # longer the gate signal post-cctally-dev#93).
            conn.execute(
                "INSERT INTO session_files "
                "(path, size_bytes, mtime_ns, last_byte_offset, "
                " last_ingested_at, session_id, project_path) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    "/fake/.claude/projects/p1/sess-a.jsonl",
                    100, 1_700_000_000_000_000_000, 100,
                    TS_POST_001_INGEST, "sess-a", "p1",
                ),
            )
            # One entry inside [range_start, range_end): opus-4-7,
            # 1000 output tokens → $25/Mtok * 1000 = $0.025.
            conn.execute(
                "INSERT INTO session_entries "
                "(source_path, line_offset, timestamp_utc, model, "
                " msg_id, req_id, input_tokens, output_tokens, "
                " cache_create_tokens, cache_read_tokens, "
                " usage_extra_json, cost_usd_raw) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "/fake/.claude/projects/p1/sess-a.jsonl", 0,
                    ENTRY_TS, "claude-opus-4-7",
                    "m1", "r1", 0, 1000, 0, 0, "{}", None,
                ),
            )
            conn.commit()
        finally:
            conn.close()

    def _build_post(pre_stats_path: Path, pre_cache_path: Path, dst: Path) -> None:
        # Copy pre_stats → post, then run the production handler against
        # the post.sqlite copy with the cache sidecar in place via
        # _cctally_core.CACHE_DB_PATH / CLAUDE_PROJECTS_DIR overrides.
        if dst.exists():
            dst.unlink()
        import shutil
        shutil.copy(pre_stats_path, dst)
        register_fixture_db(dst)
        # Load _cctally_db so we can call the registered handler. The
        # SourceFileLoader-style import ensures we exercise the production
        # handler (no copy-paste drift).
        import importlib.util as ilu
        bin_dir = Path(__file__).resolve().parent
        spec = ilu.spec_from_file_location(
            "_cctally_db", bin_dir / "_cctally_db.py",
        )
        mod = ilu.module_from_spec(spec)
        sys.modules["_cctally_db"] = mod
        spec.loader.exec_module(mod)
        _own_script_thread()

        # Override the path constants on the SAME _cctally_core module
        # instance that _cctally_db is using (mod._cctally_core), so the
        # migration's lookups find our fixtures. Save + restore so other
        # builders aren't affected.
        core = mod._cctally_core
        orig_cache_path = core.CACHE_DB_PATH
        orig_projects_dir = core.CLAUDE_PROJECTS_DIR
        # Synthetic JSONL on disk so the gate's empty-disk fallback
        # doesn't short-circuit before checking Layer B.
        projects_dir = scenario_dir / "_fake_projects"
        projects_dir.mkdir(parents=True, exist_ok=True)
        (projects_dir / "session1.jsonl").write_text("{}\n")

        # The 008 handler eagerly opens cache.db for WRITE (cache 001's
        # dispatcher runs via _eagerly_apply_cache_migrations before the gate
        # check), so point CACHE_DB_PATH at a throwaway COPY — pointing it at the
        # in-tree pre-cache.sqlite would mutate that committed fixture (it would
        # gain every downstream cache marker plus wall-clock applied_at_utc
        # stamps), dirtying it on every rebuild (issue #194). Mirrors the
        # writable-copy pattern in
        # tests/test_migration_008_per_migration_goldens.py.
        work_cache = scenario_dir / "_work_cache.db"
        if work_cache.exists():
            work_cache.unlink()
        shutil.copy(pre_cache_path, work_cache)

        handler = None
        for m in mod._STATS_MIGRATIONS:
            if m.name == "008_recompute_weekly_cost_snapshots_dedup_fix":
                handler = m.handler
                break
        if handler is None:
            raise SystemExit(
                "008_recompute_weekly_cost_snapshots_dedup_fix not registered"
            )
        try:
            core.CACHE_DB_PATH = work_cache
            core.CLAUDE_PROJECTS_DIR = projects_dir
            conn = sqlite3.connect(dst)
            try:
                conn.execute("PRAGMA journal_mode=WAL")
                handler(conn)
                # #140: the handler no longer self-stamps its marker — the
                # dispatcher owns the central stamp via _stamp_applied. Builders
                # call the handler directly (bypassing the dispatcher), so apply
                # that same stamp here, mirroring
                # tests/test_migration_008_per_migration_goldens.py. Without it a
                # full rebuild produced a markerless post.sqlite and broke the
                # test (issue #194). The pinned applied_at_utc keeps the committed
                # golden rebuild-deterministic. _stamp_applied commits.
                mod._stamp_applied(
                    conn,
                    "008_recompute_weekly_cost_snapshots_dedup_fix",
                    TS_008_APPLIED,
                )
            finally:
                conn.close()
        finally:
            core.CACHE_DB_PATH = orig_cache_path
            core.CLAUDE_PROJECTS_DIR = orig_projects_dir
            # Clean up the synthetic projects dir — fixture stays
            # byte-stable across runs (no stray sibling tree).
            import shutil as _sh
            _sh.rmtree(projects_dir, ignore_errors=True)
            # Drop the throwaway cache copy (+ any WAL/SHM sidecars) so the
            # committed fixture dir holds only pre/pre-cache/post .sqlite.
            for _suffix in ("", "-wal", "-shm"):
                _p = Path(str(work_cache) + _suffix)
                if _p.exists():
                    _p.unlink()

    _build_pre_stats(pre_stats)
    _build_pre_cache(pre_cache)
    _build_post(pre_stats, pre_cache, post_stats)


def build_per_migration_002_conversation_messages_backfill(
    scenario_dir: Path,
) -> None:
    """Per-migration goldens for cache migration
    ``002_conversation_messages_backfill`` (Plan 1 Task 5).

    Emits two cache.db files:
      * ``pre.sqlite``  — full production cache schema (via
        ``_apply_cache_schema``, so it carries ``conversation_messages`` +
        ``conversation_fts`` + triggers + indexes), 2 ``session_files`` rows at
        EOF, 2 ``session_entries`` cost rows, the ``claude_ingest_walk_complete``
        marker — but an EMPTY ``conversation_messages``. This is the
        pre-feature shape of an existing install (cost already cached, no
        message index yet). ``schema_migrations`` does NOT contain 002.
      * ``post.sqlite`` — same DB after running the production 002 handler.
        Issue #139 deferred the JSONL walk to ``sync_cache``, so the handler now
        only sets the ``conversation_backfill_pending`` cache_meta flag and
        stamps the ``002_conversation_messages_backfill`` marker:
        ``conversation_messages`` stays EMPTY, the flag is set, the marker is
        present. (The flag-consume / actual backfill is covered by
        ``tests/test_conversation_ingest.py``, not this golden.)

    Loaded by ``tests/test_migration_002_per_migration_goldens.py``.
    """
    import importlib.util as ilu

    scenario_dir.mkdir(parents=True, exist_ok=True)
    pre = scenario_dir / "pre.sqlite"
    post = scenario_dir / "post.sqlite"
    bin_dir = Path(__file__).resolve().parent

    # Synthetic JSONL history. Two assistant turns + a human prompt across two
    # files. Since issue #139 the 002 handler no longer walks JSONL, so these
    # files only seed pre.sqlite's session_files ``size_bytes`` (their on-disk
    # sizes) — the post.sqlite handler run does not read them.
    import json as _json
    a_line = _json.dumps({
        "type": "assistant", "uuid": "a1", "sessionId": "s1",
        "requestId": "r1", "timestamp": "2026-04-15T15:00:00Z",
        "message": {"role": "assistant", "id": "m1",
                    "model": "claude-opus-4-7",
                    "content": [{"type": "text", "text": "answer one"}],
                    "usage": {"input_tokens": 10, "output_tokens": 5,
                              "cache_creation_input_tokens": 0,
                              "cache_read_input_tokens": 0}},
    }) + "\n"
    u_line = _json.dumps({
        "type": "user", "uuid": "u2", "sessionId": "s1",
        "timestamp": "2026-04-15T15:01:00Z",
        "message": {"role": "user", "content": "next question"},
    }) + "\n"
    b_line = _json.dumps({
        "type": "assistant", "uuid": "b1", "sessionId": "s2",
        "requestId": "rb", "timestamp": "2026-04-15T15:02:00Z",
        "message": {"role": "assistant", "id": "mb",
                    "model": "claude-opus-4-7",
                    "content": [{"type": "text", "text": "second session"}],
                    "usage": {"input_tokens": 8, "output_tokens": 4,
                              "cache_creation_input_tokens": 0,
                              "cache_read_input_tokens": 0}},
    }) + "\n"

    # The synthetic Claude tree; only its file sizes feed pre.sqlite now (the
    # handler no longer walks it — issue #139). Cleaned up after the build.
    claude_dir = scenario_dir / "_fake_claude"
    proj = claude_dir / "projects" / "-Users-u-proj"
    proj.mkdir(parents=True, exist_ok=True)
    file_a = proj / "sess-a.jsonl"
    file_b = proj / "sess-b.jsonl"
    file_a.write_text(a_line + u_line)
    file_b.write_text(b_line)

    # Stable synthetic source_path prefix written into the committed golden
    # (the real build-time path embeds this checkout's absolute location, which
    # is neither machine- nor rebuild-stable). The cost rows seeded in
    # pre.sqlite and the message rows normalized in post.sqlite both use it.
    _SYNTH_PROJ_PREFIX = "/fake/.claude/projects/-Users-u-proj/"

    def _load_cctally():
        """Load bin/cctally so sys.modules['cctally'] is populated (the
        backfill's _get_claude_data_dirs delegates to it) and return the
        cctally module + its _cctally_db sibling. bin/cctally has no .py
        suffix, so an explicit SourceFileLoader is required."""
        from importlib.machinery import SourceFileLoader
        loader = SourceFileLoader("cctally", str(bin_dir / "cctally"))
        spec = ilu.spec_from_loader("cctally", loader)
        mod = ilu.module_from_spec(spec)
        sys.modules["cctally"] = mod
        loader.exec_module(mod)
        _own_script_thread()
        return mod, sys.modules["_cctally_db"]

    def _build_pre(path: Path) -> None:
        if path.exists():
            path.unlink()
        register_fixture_db(path)
        _cctally, db = _load_cctally()
        conn = sqlite3.connect(path)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            # Production-parity cache schema (conversation_messages + FTS +
            # indexes + session_* + cache_meta + codex tables).
            db._apply_cache_schema(conn)
            # The migration framework's schema_migrations table (normally
            # created by the dispatcher). pre.sqlite must carry it (empty of
            # 002) so the handler's marker stamp lands on a real table — same
            # convention as the 001 golden.
            conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(name TEXT PRIMARY KEY, applied_at_utc TEXT NOT NULL)"
            )
            # Seed cost state at EOF — the pre-feature shape (cost ingested,
            # message index empty). Paths use the stable synthetic prefix (NOT
            # the absolute build path) so the committed golden is portable.
            # (Since issue #139 the 002 handler doesn't walk JSONL at all, so
            # these rows' paths never feed any walker.)
            size_a = file_a.stat().st_size
            size_b = file_b.stat().st_size
            synth_a = _SYNTH_PROJ_PREFIX + "sess-a.jsonl"
            synth_b = _SYNTH_PROJ_PREFIX + "sess-b.jsonl"
            conn.executemany(
                "INSERT INTO session_files "
                "(path, size_bytes, mtime_ns, last_byte_offset, "
                " last_ingested_at, session_id, project_path) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                [
                    (synth_a, size_a, 1_700_000_000_000_000_000, size_a,
                     "2026-04-15T15:05:00Z", "s1", "-Users-u-proj"),
                    (synth_b, size_b, 1_700_000_001_000_000_000, size_b,
                     "2026-04-15T15:05:00Z", "s2", "-Users-u-proj"),
                ],
            )
            conn.executemany(
                "INSERT INTO session_entries "
                "(source_path, line_offset, timestamp_utc, model, msg_id, "
                " req_id, input_tokens, output_tokens, cache_create_tokens, "
                " cache_read_tokens, usage_extra_json, cost_usd_raw) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (synth_a, 0, "2026-04-15T15:00:00Z",
                     "claude-opus-4-7", "m1", "r1", 10, 5, 0, 0, None, None),
                    (synth_b, 0, "2026-04-15T15:02:00Z",
                     "claude-opus-4-7", "mb", "rb", 8, 4, 0, 0, None, None),
                ],
            )
            # Walk-complete marker present (a normal cached install).
            conn.execute(
                "INSERT INTO cache_meta(key, value) VALUES (?, ?)",
                (WALK_COMPLETE_MARKER, "2026-04-15T15:05:00Z"),
            )
            conn.commit()
        finally:
            conn.close()

    def _build_post(src: Path, dst: Path) -> None:
        if dst.exists():
            dst.unlink()
        import shutil
        shutil.copy(src, dst)
        register_fixture_db(dst)
        _cctally, db = _load_cctally()
        handler = None
        for m in db._CACHE_MIGRATIONS:
            if m.name == "002_conversation_messages_backfill":
                handler = m.handler
                break
        if handler is None:
            raise SystemExit("002_conversation_messages_backfill not registered")
        conn = sqlite3.connect(dst)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            # Issue #139: the handler no longer walks JSONL inline — it sets the
            # ``conversation_backfill_pending`` cache_meta flag + self-stamps its
            # marker, deferring the offset-0 walk to sync_cache. So post.sqlite
            # carries an EMPTY conversation_messages + the flag + the marker
            # (no CLAUDE_CONFIG_DIR / no JSONL needed by the handler anymore).
            handler(conn)
            # #140: the handler no longer self-stamps its schema_migrations
            # marker — the dispatcher owns the central stamp via _stamp_applied,
            # which it calls right after the handler returns cleanly. Fixture
            # builders bypass the dispatcher (they invoke the handler directly),
            # so we apply that same central stamp here, mirroring
            # tests/test_migration_002_per_migration_goldens.py. Before this, the
            # stamp was an UPDATE that silently matched zero rows post-#140, so a
            # full rebuild produced a markerless post.sqlite and broke the test
            # (issue #194). The pinned applied_at_utc makes the stamp itself
            # deterministic and matches the value HEAD's committed 002 golden
            # already carries, so a regen reproduces the marker exactly. (The
            # wider _apply_cache_schema schema drift — newer tables landing in
            # this golden as later migrations add them — was out of scope for
            # #194 and is resolved by #197: the committed goldens are refreshed
            # to the current schema and a content-idempotency guard
            # [test_build_migrations_fixtures_stamps_markers.py] keeps them
            # current.) _stamp_applied commits.
            db._stamp_applied(
                conn, "002_conversation_messages_backfill",
                "2026-04-30T12:00:00Z",
            )
        finally:
            conn.close()

    _build_pre(pre)
    _build_post(pre, post)
    # Clean up the synthetic Claude tree so the committed fixture dir holds only
    # pre.sqlite / post.sqlite. (Since issue #139 the 002 handler no longer
    # opens a flock sidecar, so there is no <post>.lock to remove.)
    import shutil as _sh
    _sh.rmtree(claude_dir, ignore_errors=True)


def build_per_migration_003_conversation_reingest_tool_ids(
    scenario_dir: Path,
) -> None:
    """Per-migration goldens for cache migration
    ``003_conversation_reingest_tool_ids`` (#164).

    Emits two cache.db files:
      * ``pre.sqlite``  — full production cache schema (via
        ``_apply_cache_schema``), a ``schema_migrations`` table WITHOUT 003,
        and a single id-LESS ``conversation_messages`` row (the pre-#164
        shape: a tool_use block whose blocks_json carries no ``id`` /
        ``preview``). This is the existing-install shape before the re-ingest.
      * ``post.sqlite`` — same DB after running the production 003 handler.
        Because 003 is FLAG-ONLY (the destructive clear + offset-0 re-ingest
        run later in ``sync_cache`` under the ``cache.db.lock`` flock, NOT in
        the handler), post.sqlite carries the row UNCHANGED, plus
        ``cache_meta('conversation_reingest_pending','1')`` and the 003
        marker stamped. The flag-consume / actual re-ingest is covered by
        ``tests/test_migration_003_reingest.py``, not this golden.

    Loaded by ``tests/test_migration_003_per_migration_goldens.py``. Mirrors
    the 002 per-migration builder (flag-only handler, marker pinned).
    """
    import importlib.util as ilu

    scenario_dir.mkdir(parents=True, exist_ok=True)
    pre = scenario_dir / "pre.sqlite"
    post = scenario_dir / "post.sqlite"
    bin_dir = Path(__file__).resolve().parent

    # An id-LESS tool_use block — the pre-#164 stored shape (no "id"/"preview").
    import json as _json
    _IDLESS_BLOCKS = _json.dumps(
        [{"kind": "tool_use", "name": "Read", "input_summary": "{}"}],
        separators=(",", ":"),
    )

    def _load_cctally():
        from importlib.machinery import SourceFileLoader
        loader = SourceFileLoader("cctally", str(bin_dir / "cctally"))
        spec = ilu.spec_from_loader("cctally", loader)
        mod = ilu.module_from_spec(spec)
        sys.modules["cctally"] = mod
        loader.exec_module(mod)
        _own_script_thread()
        return mod, sys.modules["_cctally_db"]

    def _build_pre(path: Path) -> None:
        if path.exists():
            path.unlink()
        register_fixture_db(path)
        _cctally, db = _load_cctally()
        conn = sqlite3.connect(path)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            db._apply_cache_schema(conn)
            conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(name TEXT PRIMARY KEY, applied_at_utc TEXT NOT NULL)"
            )
            # One existing id-less conversation row (the pre-#164 shape).
            conn.execute(
                "INSERT INTO conversation_messages "
                "(session_id,uuid,source_path,byte_offset,timestamp_utc,"
                " entry_type,text,blocks_json,model,msg_id,req_id,is_sidechain) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                ("s1", "a1", "/fake/.claude/projects/-Users-u-proj/sess.jsonl",
                 0, "2026-04-15T15:00:00Z", "assistant", "",
                 _IDLESS_BLOCKS, "claude-opus-4-7", "m1", "r1", 0),
            )
            conn.commit()
        finally:
            conn.close()

    def _build_post(src: Path, dst: Path) -> None:
        if dst.exists():
            dst.unlink()
        import shutil
        shutil.copy(src, dst)
        register_fixture_db(dst)
        _cctally, db = _load_cctally()
        handler = None
        for m in db._CACHE_MIGRATIONS:
            if m.name == "003_conversation_reingest_tool_ids":
                handler = m.handler
                break
        if handler is None:
            raise SystemExit("003_conversation_reingest_tool_ids not registered")
        conn = sqlite3.connect(dst)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            # Flag-only handler: sets conversation_reingest_pending, leaves the
            # conversation_messages row UNCHANGED (the clear is deferred to
            # sync_cache). Then stamp the marker centrally (the dispatcher owns
            # the stamp per #140) with a PINNED timestamp so the committed
            # golden is rebuild-deterministic.
            handler(conn)
            conn.execute(
                "INSERT OR IGNORE INTO schema_migrations(name, applied_at_utc) "
                "VALUES (?, ?)",
                ("003_conversation_reingest_tool_ids", "2026-04-30T12:00:00Z"),
            )
            conn.commit()
        finally:
            conn.close()

    _build_pre(pre)
    _build_post(pre, post)


def build_per_migration_004_conversation_reingest_subagent_kind(
    scenario_dir: Path,
) -> None:
    """Per-migration goldens for cache migration
    ``004_conversation_reingest_subagent_kind`` (#166).

    Emits two cache.db files:
      * ``pre.sqlite``  — full production cache schema (via
        ``_apply_cache_schema``), a ``schema_migrations`` table carrying the
        ``003_conversation_reingest_tool_ids`` marker (003 already applied) but
        NOT 004, and a single ``conversation_messages`` row carrying an id-aware
        tool_use block but WITHOUT the #166 ``subagent_type`` field (the
        post-#164/pre-#166 shape of an existing install). This is the
        existing-install shape before the subagent-kind re-ingest.
      * ``post.sqlite`` — same DB after running the production 004 handler.
        Because 004 is FLAG-ONLY (it reuses 003's ``conversation_reingest_pending``
        flag; the destructive clear + offset-0 re-ingest run later in
        ``sync_cache`` under the ``cache.db.lock`` flock, NOT in the handler),
        post.sqlite carries the row UNCHANGED, plus
        ``cache_meta('conversation_reingest_pending','1')`` and the 004 marker
        stamped.

    Loaded by ``tests/test_migration_004_per_migration_goldens.py``. Mirrors
    the 003 per-migration builder (flag-only handler, marker pinned).
    """
    import importlib.util as ilu

    scenario_dir.mkdir(parents=True, exist_ok=True)
    pre = scenario_dir / "pre.sqlite"
    post = scenario_dir / "post.sqlite"
    bin_dir = Path(__file__).resolve().parent

    # An id-aware tool_use block carrying NO subagent_type — the
    # post-#164/pre-#166 stored shape (has "id"/"preview", lacks the #166 field).
    import json as _json
    _PRE166_BLOCKS = _json.dumps(
        [{"kind": "tool_use", "name": "Read", "input_summary": "{}",
          "id": "toolu_x", "preview": "/a/b.py"}],
        separators=(",", ":"),
    )

    def _load_cctally():
        from importlib.machinery import SourceFileLoader
        loader = SourceFileLoader("cctally", str(bin_dir / "cctally"))
        spec = ilu.spec_from_loader("cctally", loader)
        mod = ilu.module_from_spec(spec)
        sys.modules["cctally"] = mod
        loader.exec_module(mod)
        _own_script_thread()
        return mod, sys.modules["_cctally_db"]

    def _build_pre(path: Path) -> None:
        if path.exists():
            path.unlink()
        register_fixture_db(path)
        _cctally, db = _load_cctally()
        conn = sqlite3.connect(path)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            db._apply_cache_schema(conn)
            conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(name TEXT PRIMARY KEY, applied_at_utc TEXT NOT NULL)"
            )
            # 003 already applied — this is an existing install that has the
            # id-aware re-ingest but not yet the #166 subagent-kind one.
            conn.execute(
                "INSERT INTO schema_migrations(name, applied_at_utc) VALUES (?, ?)",
                ("003_conversation_reingest_tool_ids", "2026-04-30T12:00:00Z"),
            )
            # One existing id-aware-but-kind-less conversation row.
            conn.execute(
                "INSERT INTO conversation_messages "
                "(session_id,uuid,source_path,byte_offset,timestamp_utc,"
                " entry_type,text,blocks_json,model,msg_id,req_id,is_sidechain) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                ("s1", "a1", "/fake/.claude/projects/-Users-u-proj/sess.jsonl",
                 0, "2026-04-15T15:00:00Z", "assistant", "",
                 _PRE166_BLOCKS, "claude-opus-4-7", "m1", "r1", 0),
            )
            conn.commit()
        finally:
            conn.close()

    def _build_post(src: Path, dst: Path) -> None:
        if dst.exists():
            dst.unlink()
        import shutil
        shutil.copy(src, dst)
        register_fixture_db(dst)
        _cctally, db = _load_cctally()
        handler = None
        for m in db._CACHE_MIGRATIONS:
            if m.name == "004_conversation_reingest_subagent_kind":
                handler = m.handler
                break
        if handler is None:
            raise SystemExit("004_conversation_reingest_subagent_kind not registered")
        conn = sqlite3.connect(dst)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            # Flag-only handler: sets conversation_reingest_pending, leaves the
            # conversation_messages row UNCHANGED (the clear is deferred to
            # sync_cache). Then stamp the marker centrally (the dispatcher owns
            # the stamp per #140) with a PINNED timestamp so the committed
            # golden is rebuild-deterministic.
            handler(conn)
            conn.execute(
                "INSERT OR IGNORE INTO schema_migrations(name, applied_at_utc) "
                "VALUES (?, ?)",
                ("004_conversation_reingest_subagent_kind", "2026-04-30T12:00:00Z"),
            )
            conn.commit()
        finally:
            conn.close()

    _build_pre(pre)
    _build_post(pre, post)


def build_per_migration_007_conversation_reingest_enrichment(
    scenario_dir: Path,
) -> None:
    """Per-migration goldens for cache migration
    ``007_conversation_reingest_enrichment`` (#177).

    Emits two cache.db files:
      * ``pre.sqlite``  — full production cache schema (via
        ``_apply_cache_schema``, which already ALTER-adds the four enrichment
        columns), a ``schema_migrations`` table carrying 001-006 (an existing
        install at the 006 head) but NOT 007, the
        ``conversation_reingest_enrichment_pending`` flag UNSET, and a single
        conversation_messages row whose enrichment columns are at their default
        state (``stop_reason``/``attribution_*`` NULL) and
        whose blocks_json carries the post-#166 shape WITHOUT the #177 keys
        (no ``input``/``input_truncated`` on the tool_use, no ``full_length``
        on the tool_result) — the existing-install shape before the enrichment
        re-ingest.
      * ``post.sqlite`` — same DB after running the production 007 handler.
        Because 007 is FLAG-ONLY (it sets the DISTINCT
        ``conversation_reingest_enrichment_pending`` flag; the destructive
        clear + offset-0 re-ingest run later in ``sync_cache`` under the
        ``cache.db.lock`` flock, NOT in the handler), post.sqlite carries the
        row UNCHANGED, plus that flag SET and the 007 marker stamped (central
        dispatcher stamp, #140).

    Loaded by ``tests/test_migration_007_per_migration_goldens.py``. Mirrors
    the 003/004 per-migration builders (flag-only handler, marker pinned).
    """
    import importlib.util as ilu

    scenario_dir.mkdir(parents=True, exist_ok=True)
    pre = scenario_dir / "pre.sqlite"
    post = scenario_dir / "post.sqlite"
    bin_dir = Path(__file__).resolve().parent

    # A post-#166 / pre-#177 stored block shape: an id-aware tool_use WITHOUT
    # the #177 input/input_truncated keys, and a tool_result WITHOUT full_length.
    import json as _json
    _PRE177_BLOCKS = _json.dumps(
        [{"kind": "tool_use", "name": "Read", "input_summary": "{}",
          "id": "toolu_x", "preview": "/a/b.py"}],
        separators=(",", ":"),
    )

    # The 006-head prior chain stamped into pre.sqlite (an existing install that
    # has every prior conversation reingest but not yet the #177 enrichment one).
    _PRIOR_CHAIN = (
        "001_dedup_highest_wins",
        "002_conversation_messages_backfill",
        "003_conversation_reingest_tool_ids",
        "004_conversation_reingest_subagent_kind",
        "005_conversation_reingest_meta",
        "006_conversation_reingest_source_tool_use_id",
    )

    def _load_cctally():
        from importlib.machinery import SourceFileLoader
        loader = SourceFileLoader("cctally", str(bin_dir / "cctally"))
        spec = ilu.spec_from_loader("cctally", loader)
        mod = ilu.module_from_spec(spec)
        sys.modules["cctally"] = mod
        loader.exec_module(mod)
        _own_script_thread()
        return mod, sys.modules["_cctally_db"]

    def _build_pre(path: Path) -> None:
        if path.exists():
            path.unlink()
        register_fixture_db(path)
        _cctally, db = _load_cctally()
        conn = sqlite3.connect(path)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            db._apply_cache_schema(conn)
            conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(name TEXT PRIMARY KEY, applied_at_utc TEXT NOT NULL)"
            )
            for name in _PRIOR_CHAIN:
                conn.execute(
                    "INSERT INTO schema_migrations(name, applied_at_utc) "
                    "VALUES (?, ?)",
                    (name, "2026-04-30T12:00:00Z"),
                )
            # One existing pre-#177 conversation row: the enrichment columns are
            # at their default state (stop_reason/attribution NULL — populated
            # only by the deferred re-ingest), and the blocks_json lacks the
            # #177 keys. The explicit column list omits the enrichment columns so
            # they take their schema defaults.
            conn.execute(
                "INSERT INTO conversation_messages "
                "(session_id,uuid,source_path,byte_offset,timestamp_utc,"
                " entry_type,text,blocks_json,model,msg_id,req_id,is_sidechain) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                ("s1", "a1", "/fake/.claude/projects/-Users-u-proj/sess.jsonl",
                 0, "2026-04-15T15:00:00Z", "assistant", "",
                 _PRE177_BLOCKS, "claude-opus-4-7", "m1", "r1", 0),
            )
            conn.commit()
        finally:
            conn.close()

    def _build_post(src: Path, dst: Path) -> None:
        if dst.exists():
            dst.unlink()
        import shutil
        shutil.copy(src, dst)
        register_fixture_db(dst)
        _cctally, db = _load_cctally()
        handler = None
        for m in db._CACHE_MIGRATIONS:
            if m.name == "007_conversation_reingest_enrichment":
                handler = m.handler
                break
        if handler is None:
            raise SystemExit("007_conversation_reingest_enrichment not registered")
        conn = sqlite3.connect(dst)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            # Flag-only handler: sets conversation_reingest_enrichment_pending,
            # leaves the conversation_messages row UNCHANGED (the clear is
            # deferred to sync_cache). Then stamp the marker centrally (the
            # dispatcher owns the stamp per #140) with a PINNED timestamp so the
            # committed golden is rebuild-deterministic.
            handler(conn)
            conn.execute(
                "INSERT OR IGNORE INTO schema_migrations(name, applied_at_utc) "
                "VALUES (?, ?)",
                ("007_conversation_reingest_enrichment", "2026-04-30T12:00:00Z"),
            )
            conn.commit()
        finally:
            conn.close()

    _build_pre(pre)
    _build_post(pre, post)


def build_per_migration_008_session_entries_speed_backfill(
    scenario_dir: Path,
) -> None:
    """Per-migration goldens for cache migration
    ``008_session_entries_speed_backfill`` (#181).

    Emits two cache.db files:
      * ``pre.sqlite``  — full production cache schema (via
        ``_apply_cache_schema``, which ALTER-adds the ``speed`` column so it is
        PRESENT but NULL on every legacy row), a ``schema_migrations`` table
        carrying 001-007 (an existing install at the 007 head) but NOT 008, and
        a single ``session_entries`` row whose ``usage_extra_json`` still holds
        the legacy ``{"speed":"fast"}`` blob while its ``speed`` column is NULL —
        the existing-install shape before the materialize-speed backfill.
      * ``post.sqlite`` — same DB after running the production 008 handler. The
        handler runs ONE C-side ``UPDATE … SET speed = json_extract(...)`` over
        rows where ``speed IS NULL AND usage_extra_json IS NOT NULL``, so
        post.sqlite carries ``speed='fast'`` with ``usage_extra_json``
        UNCHANGED (the handler never NULLs/rewrites the blob or VACUUMs), plus
        the 008 marker stamped (central dispatcher stamp, #140).

    Loaded by ``tests/test_cache_migration_008_per_migration_goldens.py``.
    Because the handler calls the cache handler ALONE (no schema-apply), the
    ``speed`` column MUST already exist in pre.sqlite (else the backfill UPDATE
    hits ``no such column: speed``); ``_apply_cache_schema`` guarantees that.
    """
    import importlib.util as ilu

    scenario_dir.mkdir(parents=True, exist_ok=True)
    pre = scenario_dir / "pre.sqlite"
    post = scenario_dir / "post.sqlite"
    bin_dir = Path(__file__).resolve().parent

    # The 007-head prior chain stamped into pre.sqlite (an existing install that
    # has every prior cache migration but not yet the #181 speed backfill).
    _PRIOR_CHAIN = (
        "001_dedup_highest_wins",
        "002_conversation_messages_backfill",
        "003_conversation_reingest_tool_ids",
        "004_conversation_reingest_subagent_kind",
        "005_conversation_reingest_meta",
        "006_conversation_reingest_source_tool_use_id",
        "007_conversation_reingest_enrichment",
    )

    def _load_cctally():
        from importlib.machinery import SourceFileLoader
        loader = SourceFileLoader("cctally", str(bin_dir / "cctally"))
        spec = ilu.spec_from_loader("cctally", loader)
        mod = ilu.module_from_spec(spec)
        sys.modules["cctally"] = mod
        loader.exec_module(mod)
        _own_script_thread()
        return mod, sys.modules["_cctally_db"]

    def _build_pre(path: Path) -> None:
        if path.exists():
            path.unlink()
        register_fixture_db(path)
        _cctally, db = _load_cctally()
        conn = sqlite3.connect(path)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            db._apply_cache_schema(conn)
            conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(name TEXT PRIMARY KEY, applied_at_utc TEXT NOT NULL)"
            )
            for name in _PRIOR_CHAIN:
                conn.execute(
                    "INSERT INTO schema_migrations(name, applied_at_utc) "
                    "VALUES (?, ?)",
                    (name, "2026-06-12T12:00:00Z"),
                )
            # One legacy session_entries row: the speed column is NULL (the
            # materialize-speed migration had not yet run), while the legacy
            # usage_extra_json blob still carries {"speed":"fast"}. The explicit
            # column list omits `speed` so it takes its NULL schema default.
            conn.execute(
                "INSERT INTO session_entries "
                "(source_path, line_offset, timestamp_utc, model, "
                " msg_id, req_id, input_tokens, output_tokens, "
                " cache_create_tokens, cache_read_tokens, "
                " usage_extra_json, cost_usd_raw) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                ("/fake/.claude/projects/-Users-u-proj/sess.jsonl", 0,
                 "2026-04-15T15:00:00Z", "claude-haiku-4-5", "m1", "r1",
                 200_000, 40_000, 0, 0, '{"speed": "fast"}', None),
            )
            conn.commit()
        finally:
            conn.close()

    def _build_post(src: Path, dst: Path) -> None:
        if dst.exists():
            dst.unlink()
        import shutil
        shutil.copy(src, dst)
        register_fixture_db(dst)
        _cctally, db = _load_cctally()
        handler = None
        for m in db._CACHE_MIGRATIONS:
            if m.name == "008_session_entries_speed_backfill":
                handler = m.handler
                break
        if handler is None:
            raise SystemExit(
                "008_session_entries_speed_backfill not registered"
            )
        conn = sqlite3.connect(dst)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            # Backfill handler: one UPDATE … SET speed = json_extract(...) over
            # rows where speed IS NULL AND usage_extra_json IS NOT NULL; the
            # usage_extra_json blob is left UNCHANGED. Then stamp the marker
            # centrally (the dispatcher owns the stamp per #140) with a PINNED
            # timestamp so the committed golden is rebuild-deterministic.
            handler(conn)
            conn.execute(
                "INSERT OR IGNORE INTO schema_migrations(name, applied_at_utc) "
                "VALUES (?, ?)",
                ("008_session_entries_speed_backfill", "2026-06-12T12:00:00Z"),
            )
            conn.commit()
        finally:
            conn.close()

    _build_pre(pre)
    _build_post(pre, post)


def build_per_migration_009_conversation_media_reingest(
    scenario_dir: Path,
) -> None:
    """Per-migration goldens for cache migration
    ``009_conversation_media_reingest`` (#177 S4).

    Emits two cache.db files:
      * ``pre.sqlite``  — full production cache schema (via
        ``_apply_cache_schema``), a ``schema_migrations`` table carrying 001-008
        (an existing install at the 008 head) but NOT 009, and no
        ``conversation_media_reingest_pending`` flag — the existing-install shape
        before the media/web reingest is armed.
      * ``post.sqlite`` — same DB after running the production 009 handler. 009 is
        flag-only: it sets ``cache_meta['conversation_media_reingest_pending']='1'``
        (so the resumable reingest backfills tool_result media[] placeholders +
        user-content media index + web_search/web_fetch captures onto history) and
        the dispatcher central-stamps the 009 marker (#140).

    Loaded by ``tests/test_cache_migration_009_per_migration_goldens.py``.
    """
    import importlib.util as ilu

    scenario_dir.mkdir(parents=True, exist_ok=True)
    pre = scenario_dir / "pre.sqlite"
    post = scenario_dir / "post.sqlite"
    bin_dir = Path(__file__).resolve().parent

    # The 008-head prior chain stamped into pre.sqlite (an existing install that
    # has every prior cache migration but not yet the #177 S4 media reingest).
    _PRIOR_CHAIN = (
        "001_dedup_highest_wins",
        "002_conversation_messages_backfill",
        "003_conversation_reingest_tool_ids",
        "004_conversation_reingest_subagent_kind",
        "005_conversation_reingest_meta",
        "006_conversation_reingest_source_tool_use_id",
        "007_conversation_reingest_enrichment",
        "008_session_entries_speed_backfill",
    )

    def _load_cctally():
        from importlib.machinery import SourceFileLoader
        loader = SourceFileLoader("cctally", str(bin_dir / "cctally"))
        spec = ilu.spec_from_loader("cctally", loader)
        mod = ilu.module_from_spec(spec)
        sys.modules["cctally"] = mod
        loader.exec_module(mod)
        _own_script_thread()
        return mod, sys.modules["_cctally_db"]

    def _build_pre(path: Path) -> None:
        if path.exists():
            path.unlink()
        register_fixture_db(path)
        _cctally, db = _load_cctally()
        conn = sqlite3.connect(path)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            db._apply_cache_schema(conn)
            conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(name TEXT PRIMARY KEY, applied_at_utc TEXT NOT NULL)"
            )
            for name in _PRIOR_CHAIN:
                conn.execute(
                    "INSERT INTO schema_migrations(name, applied_at_utc) "
                    "VALUES (?, ?)",
                    (name, "2026-06-12T12:00:00Z"),
                )
            conn.commit()
        finally:
            conn.close()

    def _build_post(src: Path, dst: Path) -> None:
        if dst.exists():
            dst.unlink()
        import shutil
        shutil.copy(src, dst)
        register_fixture_db(dst)
        _cctally, db = _load_cctally()
        handler = None
        for m in db._CACHE_MIGRATIONS:
            if m.name == "009_conversation_media_reingest":
                handler = m.handler
                break
        if handler is None:
            raise SystemExit(
                "009_conversation_media_reingest not registered"
            )
        conn = sqlite3.connect(dst)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            # Flag-only handler: sets the conversation_media_reingest_pending
            # flag. Then stamp the marker centrally (the dispatcher owns the stamp
            # per #140) with a PINNED timestamp so the committed golden is
            # rebuild-deterministic.
            handler(conn)
            conn.execute(
                "INSERT OR IGNORE INTO schema_migrations(name, applied_at_utc) "
                "VALUES (?, ?)",
                ("009_conversation_media_reingest", "2026-06-12T12:00:00Z"),
            )
            conn.commit()
        finally:
            conn.close()

    _build_pre(pre)
    _build_post(pre, post)


def build_per_migration_010_conversation_search_split(
    scenario_dir: Path,
) -> None:
    """Per-migration goldens for cache migration
    ``010_conversation_search_split`` (#177 S6).

    Emits two cache.db files:
      * ``pre.sqlite``  — full production cache schema (via
        ``_apply_cache_schema``) torn down to the LEGACY FTS shape (single-column
        ``conversation_fts(text)`` + ``conversation_fts_aux`` + legacy triggers;
        the ``search_tool``/``search_thinking`` base columns exist but are empty),
        a ``schema_migrations`` table carrying 001-009 (an existing install at the
        009 head) but NOT 010, and no ``conversation_search_split_pending`` flag —
        the existing-install shape before the search-column split is armed.
      * ``post.sqlite`` — same DB after running the production 010 handler. 010 is
        flag-only: it sets ``cache_meta['conversation_search_split_pending']='1'``
        (so sync_cache backfills search_tool/search_thinking from blocks_json then
        swaps the legacy FTS to the split shape under the flock) and the dispatcher
        central-stamps the 010 marker (#140).

    Loaded by ``tests/test_cache_migration_010_per_migration_goldens.py``.
    """
    import importlib.util as ilu

    scenario_dir.mkdir(parents=True, exist_ok=True)
    pre = scenario_dir / "pre.sqlite"
    post = scenario_dir / "post.sqlite"
    bin_dir = Path(__file__).resolve().parent

    # The 009-head prior chain stamped into pre.sqlite (an existing install that
    # has every prior cache migration but not yet the #177 S6 search split).
    _PRIOR_CHAIN = (
        "001_dedup_highest_wins",
        "002_conversation_messages_backfill",
        "003_conversation_reingest_tool_ids",
        "004_conversation_reingest_subagent_kind",
        "005_conversation_reingest_meta",
        "006_conversation_reingest_source_tool_use_id",
        "007_conversation_reingest_enrichment",
        "008_session_entries_speed_backfill",
        "009_conversation_media_reingest",
    )

    def _load_cctally():
        from importlib.machinery import SourceFileLoader
        loader = SourceFileLoader("cctally", str(bin_dir / "cctally"))
        spec = ilu.spec_from_loader("cctally", loader)
        mod = ilu.module_from_spec(spec)
        sys.modules["cctally"] = mod
        loader.exec_module(mod)
        _own_script_thread()
        return mod, sys.modules["_cctally_db"]

    def _to_legacy_shape(conn, db) -> None:
        """Revert the fresh split FTS shape to the legacy prose+aux two-table
        shape (so 010's backfill/swap has work to do). FTS5-less builds: no-op
        (no vtable exists)."""
        if not db._fts5_available(conn):
            return
        db._drop_conversation_fts_triggers(conn)
        conn.execute("DROP TABLE IF EXISTS conversation_fts")
        conn.execute("DROP TABLE IF EXISTS conversation_fts_aux")
        conn.execute("CREATE VIRTUAL TABLE conversation_fts "
                     "USING fts5(text, content='conversation_messages', "
                     "content_rowid='id')")
        db._create_conversation_fts_aux_table(conn)
        db._create_conversation_fts_legacy_triggers(conn)

    def _build_pre(path: Path) -> None:
        if path.exists():
            path.unlink()
        register_fixture_db(path)
        _cctally, db = _load_cctally()
        conn = sqlite3.connect(path)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            db._apply_cache_schema(conn)
            _to_legacy_shape(conn, db)
            conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(name TEXT PRIMARY KEY, applied_at_utc TEXT NOT NULL)"
            )
            for name in _PRIOR_CHAIN:
                conn.execute(
                    "INSERT INTO schema_migrations(name, applied_at_utc) "
                    "VALUES (?, ?)",
                    (name, "2026-06-13T12:00:00Z"),
                )
            conn.commit()
        finally:
            conn.close()

    def _build_post(src: Path, dst: Path) -> None:
        if dst.exists():
            dst.unlink()
        import shutil
        shutil.copy(src, dst)
        register_fixture_db(dst)
        _cctally, db = _load_cctally()
        handler = None
        for m in db._CACHE_MIGRATIONS:
            if m.name == "010_conversation_search_split":
                handler = m.handler
                break
        if handler is None:
            raise SystemExit(
                "010_conversation_search_split not registered"
            )
        conn = sqlite3.connect(dst)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            # Flag-only handler: sets the conversation_search_split_pending flag.
            # Then stamp the marker centrally (the dispatcher owns the stamp per
            # #140) with a PINNED timestamp so the committed golden is rebuild-
            # deterministic.
            handler(conn)
            conn.execute(
                "INSERT OR IGNORE INTO schema_migrations(name, applied_at_utc) "
                "VALUES (?, ?)",
                ("010_conversation_search_split", "2026-06-13T12:00:00Z"),
            )
            conn.commit()
        finally:
            conn.close()

    _build_pre(pre)
    _build_post(pre, post)


def build_per_migration_011_conversation_promote_command_args(
    scenario_dir: Path,
) -> None:
    """Per-migration goldens for cache migration
    ``011_conversation_promote_command_args`` (#188 bug 4).

    Emits two cache.db files:
      * ``pre.sqlite``  — full production cache schema (via ``_apply_cache_schema``)
        with a ``schema_migrations`` table carrying cache migrations 001-010 (an
        existing install at the 010 head) but NOT 011, and no
        ``conversation_promote_command_args_pending`` flag — the existing-install
        shape before the command-args promotion is armed. Seeds ONE legacy
        ``entry_type='meta'`` conversation_messages row whose blocks_json is a
        promotable slash-command marker (non-empty ``<command-args>``), so the
        flock-held consumer has a real row to flip.
      * ``post.sqlite`` — same DB after running the production 011 handler. 011 is
        flag-only: it sets
        ``cache_meta['conversation_promote_command_args_pending']='1'`` (so
        sync_cache flips legacy meta command rows to entry_type='human' with
        text=args + recomputes split search columns under the flock) and the
        dispatcher central-stamps the 011 marker (#140). The flag-only handler
        does NOT touch the seeded data row (the swap is sync-side).

    Loaded by ``tests/test_cache_migration_011_per_migration_goldens.py``.
    """
    import importlib.util as ilu

    scenario_dir.mkdir(parents=True, exist_ok=True)
    pre = scenario_dir / "pre.sqlite"
    post = scenario_dir / "post.sqlite"
    bin_dir = Path(__file__).resolve().parent

    # The 010-head prior chain stamped into pre.sqlite (an existing install that
    # has every prior cache migration but not yet the #188 bug-4 promotion).
    _PRIOR_CHAIN = (
        "001_dedup_highest_wins",
        "002_conversation_messages_backfill",
        "003_conversation_reingest_tool_ids",
        "004_conversation_reingest_subagent_kind",
        "005_conversation_reingest_meta",
        "006_conversation_reingest_source_tool_use_id",
        "007_conversation_reingest_enrichment",
        "008_session_entries_speed_backfill",
        "009_conversation_media_reingest",
        "010_conversation_search_split",
    )

    # A legacy META command row whose <command-args> carry a real user prompt —
    # exactly the shape the consumer flips to entry_type='human' (text=args).
    _LEGACY_MARKER = (
        "<command-name>/review</command-name>"
        "<command-args>Review feat/x vs main.</command-args>"
    )
    _LEGACY_BLOCKS = json.dumps([{"kind": "text", "text": _LEGACY_MARKER}])

    def _load_cctally():
        from importlib.machinery import SourceFileLoader
        loader = SourceFileLoader("cctally", str(bin_dir / "cctally"))
        spec = ilu.spec_from_loader("cctally", loader)
        mod = ilu.module_from_spec(spec)
        sys.modules["cctally"] = mod
        loader.exec_module(mod)
        _own_script_thread()
        return mod, sys.modules["_cctally_db"]

    def _build_pre(path: Path) -> None:
        if path.exists():
            path.unlink()
        register_fixture_db(path)
        _cctally, db = _load_cctally()
        conn = sqlite3.connect(path)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            db._apply_cache_schema(conn)
            conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(name TEXT PRIMARY KEY, applied_at_utc TEXT NOT NULL)"
            )
            for name in _PRIOR_CHAIN:
                conn.execute(
                    "INSERT INTO schema_migrations(name, applied_at_utc) "
                    "VALUES (?, ?)",
                    (name, "2026-06-13T12:00:00Z"),
                )
            # One legacy META command row the consumer will later promote
            # (entry_type='meta', text='', blocks_json = the raw marker). The
            # flag-only 011 handler leaves it untouched; the flock-held
            # _consume_promote_command_args (sync-side) is what flips it.
            conn.execute(
                "INSERT INTO conversation_messages "
                "(uuid, session_id, source_path, byte_offset, timestamp_utc, "
                " entry_type, text, blocks_json) "
                "VALUES (?, ?, ?, ?, ?, 'meta', '', ?)",
                ("u1", "s1", "/x/agent-s1.jsonl", 0, "2026-06-13T00:00:00Z",
                 _LEGACY_BLOCKS),
            )
            conn.commit()
        finally:
            conn.close()

    def _build_post(src: Path, dst: Path) -> None:
        if dst.exists():
            dst.unlink()
        import shutil
        shutil.copy(src, dst)
        register_fixture_db(dst)
        _cctally, db = _load_cctally()
        handler = None
        for m in db._CACHE_MIGRATIONS:
            if m.name == "011_conversation_promote_command_args":
                handler = m.handler
                break
        if handler is None:
            raise SystemExit(
                "011_conversation_promote_command_args not registered"
            )
        conn = sqlite3.connect(dst)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            # Flag-only handler: sets conversation_promote_command_args_pending.
            # Then stamp the marker centrally (the dispatcher owns the stamp per
            # #140) with a PINNED timestamp so the committed golden is rebuild-
            # deterministic.
            handler(conn)
            conn.execute(
                "INSERT OR IGNORE INTO schema_migrations(name, applied_at_utc) "
                "VALUES (?, ?)",
                ("011_conversation_promote_command_args", "2026-06-13T12:00:00Z"),
            )
            conn.commit()
        finally:
            conn.close()

    _build_pre(pre)
    _build_post(pre, post)


def build_per_migration_012_create_conversation_ai_titles(
    scenario_dir: Path,
) -> None:
    """Per-migration goldens for cache migration
    ``012_create_conversation_ai_titles`` (#193).

    Emits two cache.db files:
      * ``pre.sqlite``  — full production cache schema (via ``_apply_cache_schema``)
        with a ``schema_migrations`` table carrying cache migrations 001-011 (an
        existing install at the 011 head) but NOT 012, and no
        ``ai_titles_backfill_pending`` flag — the existing-install shape before the
        ai-title backfill is armed.
      * ``post.sqlite`` — same DB after running the production 012 handler. 012 is
        flag-only: it sets ``cache_meta['ai_titles_backfill_pending']='1'`` (so
        sync_cache walks all history once via backfill_ai_titles under the flock)
        and the dispatcher central-stamps the 012 marker (#140). The flag-only
        handler does NO data work; the conversation_ai_titles table itself is
        created by _apply_cache_schema, so it is present in BOTH pre and post.

    Loaded by ``tests/test_cache_migration_012_per_migration_goldens.py``.
    """
    import importlib.util as ilu

    scenario_dir.mkdir(parents=True, exist_ok=True)
    pre = scenario_dir / "pre.sqlite"
    post = scenario_dir / "post.sqlite"
    bin_dir = Path(__file__).resolve().parent

    # The 011-head prior chain stamped into pre.sqlite (an existing install that
    # has every prior cache migration but not yet the #193 ai-title backfill).
    _PRIOR_CHAIN = (
        "001_dedup_highest_wins",
        "002_conversation_messages_backfill",
        "003_conversation_reingest_tool_ids",
        "004_conversation_reingest_subagent_kind",
        "005_conversation_reingest_meta",
        "006_conversation_reingest_source_tool_use_id",
        "007_conversation_reingest_enrichment",
        "008_session_entries_speed_backfill",
        "009_conversation_media_reingest",
        "010_conversation_search_split",
        "011_conversation_promote_command_args",
    )

    def _load_cctally():
        from importlib.machinery import SourceFileLoader
        loader = SourceFileLoader("cctally", str(bin_dir / "cctally"))
        spec = ilu.spec_from_loader("cctally", loader)
        mod = ilu.module_from_spec(spec)
        sys.modules["cctally"] = mod
        loader.exec_module(mod)
        _own_script_thread()
        return mod, sys.modules["_cctally_db"]

    def _build_pre(path: Path) -> None:
        if path.exists():
            path.unlink()
        register_fixture_db(path)
        _cctally, db = _load_cctally()
        conn = sqlite3.connect(path)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            db._apply_cache_schema(conn)
            conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(name TEXT PRIMARY KEY, applied_at_utc TEXT NOT NULL)"
            )
            for name in _PRIOR_CHAIN:
                conn.execute(
                    "INSERT INTO schema_migrations(name, applied_at_utc) "
                    "VALUES (?, ?)",
                    (name, "2026-06-14T12:00:00Z"),
                )
            conn.commit()
        finally:
            conn.close()

    def _build_post(src: Path, dst: Path) -> None:
        if dst.exists():
            dst.unlink()
        import shutil
        shutil.copy(src, dst)
        register_fixture_db(dst)
        _cctally, db = _load_cctally()
        handler = None
        for m in db._CACHE_MIGRATIONS:
            if m.name == "012_create_conversation_ai_titles":
                handler = m.handler
                break
        if handler is None:
            raise SystemExit(
                "012_create_conversation_ai_titles not registered"
            )
        conn = sqlite3.connect(dst)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            # Flag-only handler: sets ai_titles_backfill_pending. Then stamp the
            # marker centrally (#140) with a PINNED timestamp so the committed
            # golden is rebuild-deterministic.
            handler(conn)
            conn.execute(
                "INSERT OR IGNORE INTO schema_migrations(name, applied_at_utc) "
                "VALUES (?, ?)",
                ("012_create_conversation_ai_titles", "2026-06-14T12:00:00Z"),
            )
            conn.commit()
        finally:
            conn.close()

    _build_pre(pre)
    _build_post(pre, post)


def build_per_migration_013_create_conversation_sessions(
    scenario_dir: Path,
) -> None:
    """Per-migration goldens for cache migration
    ``013_create_conversation_sessions`` (browse-rail rollup).

    Emits two cache.db files:
      * ``pre.sqlite``  — full production cache schema (via ``_apply_cache_schema``)
        with a ``schema_migrations`` table carrying cache migrations 001-012 (an
        existing install at the 012 head) but NOT 013, and no
        ``conversation_sessions_backfill_pending`` flag — the existing-install
        shape before the rollup backfill is armed.
      * ``post.sqlite`` — same DB after running the production 013 handler. 013 is
        flag-only: it sets ``cache_meta['conversation_sessions_backfill_pending']
        ='1'`` (so sync_cache does the one-time full GROUP BY recompute under the
        flock) and the dispatcher central-stamps the 013 marker (#140). The
        flag-only handler does NO data work; the conversation_sessions table
        itself is created by _apply_cache_schema, so it is present in BOTH pre and
        post (and empty in both — the recompute is sync-side).

    Loaded by ``tests/test_cache_migration_013_per_migration_goldens.py``.
    """
    import importlib.util as ilu

    scenario_dir.mkdir(parents=True, exist_ok=True)
    pre = scenario_dir / "pre.sqlite"
    post = scenario_dir / "post.sqlite"
    bin_dir = Path(__file__).resolve().parent

    # The 012-head prior chain stamped into pre.sqlite (an existing install that
    # has every prior cache migration but not yet the browse-rail rollup).
    _PRIOR_CHAIN = (
        "001_dedup_highest_wins",
        "002_conversation_messages_backfill",
        "003_conversation_reingest_tool_ids",
        "004_conversation_reingest_subagent_kind",
        "005_conversation_reingest_meta",
        "006_conversation_reingest_source_tool_use_id",
        "007_conversation_reingest_enrichment",
        "008_session_entries_speed_backfill",
        "009_conversation_media_reingest",
        "010_conversation_search_split",
        "011_conversation_promote_command_args",
        "012_create_conversation_ai_titles",
    )

    def _load_cctally():
        from importlib.machinery import SourceFileLoader
        loader = SourceFileLoader("cctally", str(bin_dir / "cctally"))
        spec = ilu.spec_from_loader("cctally", loader)
        mod = ilu.module_from_spec(spec)
        sys.modules["cctally"] = mod
        loader.exec_module(mod)
        _own_script_thread()
        return mod, sys.modules["_cctally_db"]

    def _build_pre(path: Path) -> None:
        if path.exists():
            path.unlink()
        register_fixture_db(path)
        _cctally, db = _load_cctally()
        conn = sqlite3.connect(path)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            db._apply_cache_schema(conn)
            conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(name TEXT PRIMARY KEY, applied_at_utc TEXT NOT NULL)"
            )
            for name in _PRIOR_CHAIN:
                conn.execute(
                    "INSERT INTO schema_migrations(name, applied_at_utc) "
                    "VALUES (?, ?)",
                    (name, "2026-06-14T12:00:00Z"),
                )
            conn.commit()
        finally:
            conn.close()

    def _build_post(src: Path, dst: Path) -> None:
        if dst.exists():
            dst.unlink()
        import shutil
        shutil.copy(src, dst)
        register_fixture_db(dst)
        _cctally, db = _load_cctally()
        handler = None
        for m in db._CACHE_MIGRATIONS:
            if m.name == "013_create_conversation_sessions":
                handler = m.handler
                break
        if handler is None:
            raise SystemExit(
                "013_create_conversation_sessions not registered"
            )
        conn = sqlite3.connect(dst)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            # Flag-only handler: sets conversation_sessions_backfill_pending. Then
            # stamp the marker centrally (#140) with a PINNED timestamp so the
            # committed golden is rebuild-deterministic.
            handler(conn)
            conn.execute(
                "INSERT OR IGNORE INTO schema_migrations(name, applied_at_utc) "
                "VALUES (?, ?)",
                ("013_create_conversation_sessions", "2026-06-14T12:00:00Z"),
            )
            conn.commit()
        finally:
            conn.close()

    _build_pre(pre)
    _build_post(pre, post)


def build_per_migration_014_conversation_queued_prompt_reingest(
    scenario_dir: Path,
) -> None:
    """Per-migration goldens for cache migration
    ``014_conversation_queued_prompt_reingest`` (queued-while-busy user prompts).

    Emits two cache.db files:
      * ``pre.sqlite``  — full production cache schema (via ``_apply_cache_schema``)
        with ``schema_migrations`` carrying cache migrations 001-013 (an existing
        install at the 013 head) but NOT 014, and no
        ``conversation_queued_prompt_reingest_pending`` flag — the existing-install
        shape before the reingest is armed.
      * ``post.sqlite`` — same DB after running the production 014 handler. 014 is
        flag-only: it sets ``cache_meta['conversation_queued_prompt_reingest_pending']
        ='1'`` (so sync_cache does the #179 resumable per-file reingest, re-parsing
        every JSONL through the parser that now promotes queued_command prompts to
        HUMAN) and the dispatcher central-stamps the 014 marker (#140). The handler
        does NO data work.

    Loaded by ``tests/test_cache_migration_014_per_migration_goldens.py``.
    """
    import importlib.util as ilu

    scenario_dir.mkdir(parents=True, exist_ok=True)
    pre = scenario_dir / "pre.sqlite"
    post = scenario_dir / "post.sqlite"
    bin_dir = Path(__file__).resolve().parent

    # The 013-head prior chain stamped into pre.sqlite (an existing install that
    # has every prior cache migration but not yet the queued-prompt reingest).
    _PRIOR_CHAIN = (
        "001_dedup_highest_wins",
        "002_conversation_messages_backfill",
        "003_conversation_reingest_tool_ids",
        "004_conversation_reingest_subagent_kind",
        "005_conversation_reingest_meta",
        "006_conversation_reingest_source_tool_use_id",
        "007_conversation_reingest_enrichment",
        "008_session_entries_speed_backfill",
        "009_conversation_media_reingest",
        "010_conversation_search_split",
        "011_conversation_promote_command_args",
        "012_create_conversation_ai_titles",
        "013_create_conversation_sessions",
    )

    def _load_cctally():
        from importlib.machinery import SourceFileLoader
        loader = SourceFileLoader("cctally", str(bin_dir / "cctally"))
        spec = ilu.spec_from_loader("cctally", loader)
        mod = ilu.module_from_spec(spec)
        sys.modules["cctally"] = mod
        loader.exec_module(mod)
        _own_script_thread()
        return mod, sys.modules["_cctally_db"]

    def _build_pre(path: Path) -> None:
        if path.exists():
            path.unlink()
        register_fixture_db(path)
        _cctally, db = _load_cctally()
        conn = sqlite3.connect(path)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            db._apply_cache_schema(conn)
            conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(name TEXT PRIMARY KEY, applied_at_utc TEXT NOT NULL)"
            )
            for name in _PRIOR_CHAIN:
                conn.execute(
                    "INSERT INTO schema_migrations(name, applied_at_utc) "
                    "VALUES (?, ?)",
                    (name, "2026-06-14T12:00:00Z"),
                )
            conn.commit()
        finally:
            conn.close()

    def _build_post(src: Path, dst: Path) -> None:
        if dst.exists():
            dst.unlink()
        import shutil
        shutil.copy(src, dst)
        register_fixture_db(dst)
        _cctally, db = _load_cctally()
        handler = None
        for m in db._CACHE_MIGRATIONS:
            if m.name == "014_conversation_queued_prompt_reingest":
                handler = m.handler
                break
        if handler is None:
            raise SystemExit(
                "014_conversation_queued_prompt_reingest not registered"
            )
        conn = sqlite3.connect(dst)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            # Flag-only handler: sets conversation_queued_prompt_reingest_pending.
            # Then stamp the marker centrally (#140) with a PINNED timestamp so the
            # committed golden is rebuild-deterministic.
            handler(conn)
            conn.execute(
                "INSERT OR IGNORE INTO schema_migrations(name, applied_at_utc) "
                "VALUES (?, ?)",
                ("014_conversation_queued_prompt_reingest", "2026-06-14T12:00:00Z"),
            )
            conn.commit()
        finally:
            conn.close()

    _build_pre(pre)
    _build_post(pre, post)


def build_per_migration_015_conversation_sessions_filter_columns(
    scenario_dir: Path,
) -> None:
    """Per-migration goldens for cache migration
    ``015_conversation_sessions_filter_columns`` (browse-rail filter columns).

    Emits two cache.db files:
      * ``pre.sqlite``  — full production cache schema (via ``_apply_cache_schema``)
        with the ``conversation_sessions`` rollup TORN DOWN to its legacy
        four-column shape (session_id/msg_count/started_utc/last_activity_utc —
        WITHOUT the three filter columns ``_apply_cache_schema`` now emits), a
        ``schema_migrations`` table carrying cache migrations 001-014 (an existing
        install at the 014 head) but NOT 015, and no
        ``conversation_sessions_backfill_pending`` flag — the existing-install
        shape before the filter columns are added.
      * ``post.sqlite`` — same DB after running the production 015 handler. 015
        ALTER-adds ``project_label``/``cost_usd``/``cache_rebuild_count`` and sets
        ``cache_meta['conversation_sessions_backfill_pending']='1'`` (so the next
        sync_cache full recompute fills them) and the dispatcher central-stamps
        the 015 marker (#140). The handler does no per-session backfill — the
        heavy cache_rebuild_count derive rides the sync-side recompute (mirroring
        013).

    Loaded by ``tests/test_cache_migration_015_per_migration_goldens.py``.
    """
    import importlib.util as ilu

    scenario_dir.mkdir(parents=True, exist_ok=True)
    pre = scenario_dir / "pre.sqlite"
    post = scenario_dir / "post.sqlite"
    bin_dir = Path(__file__).resolve().parent

    # The 014-head prior chain stamped into pre.sqlite (an existing install that
    # has every prior cache migration but not yet the browse-rail filter columns).
    _PRIOR_CHAIN = (
        "001_dedup_highest_wins",
        "002_conversation_messages_backfill",
        "003_conversation_reingest_tool_ids",
        "004_conversation_reingest_subagent_kind",
        "005_conversation_reingest_meta",
        "006_conversation_reingest_source_tool_use_id",
        "007_conversation_reingest_enrichment",
        "008_session_entries_speed_backfill",
        "009_conversation_media_reingest",
        "010_conversation_search_split",
        "011_conversation_promote_command_args",
        "012_create_conversation_ai_titles",
        "013_create_conversation_sessions",
        "014_conversation_queued_prompt_reingest",
    )

    def _load_cctally():
        from importlib.machinery import SourceFileLoader
        loader = SourceFileLoader("cctally", str(bin_dir / "cctally"))
        spec = ilu.spec_from_loader("cctally", loader)
        mod = ilu.module_from_spec(spec)
        sys.modules["cctally"] = mod
        loader.exec_module(mod)
        _own_script_thread()
        return mod, sys.modules["_cctally_db"]

    def _to_legacy_conversation_sessions_shape(conn) -> None:
        """Revert the fresh seven-column rollup to its legacy four-column shape
        (so 015's ALTERs have columns to add). The index is recreated to match
        the production DDL (its definition is unchanged across 015)."""
        conn.execute("DROP TABLE IF EXISTS conversation_sessions")
        conn.execute(
            "CREATE TABLE conversation_sessions ("
            "session_id        TEXT NOT NULL PRIMARY KEY, "
            "msg_count         INTEGER NOT NULL DEFAULT 0, "
            "started_utc       TEXT, "
            "last_activity_utc TEXT)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_conv_sessions_recent "
            "ON conversation_sessions(last_activity_utc DESC, session_id DESC)"
        )

    def _build_pre(path: Path) -> None:
        if path.exists():
            path.unlink()
        register_fixture_db(path)
        _cctally, db = _load_cctally()
        conn = sqlite3.connect(path)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            db._apply_cache_schema(conn)
            _to_legacy_conversation_sessions_shape(conn)
            conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(name TEXT PRIMARY KEY, applied_at_utc TEXT NOT NULL)"
            )
            for name in _PRIOR_CHAIN:
                conn.execute(
                    "INSERT INTO schema_migrations(name, applied_at_utc) "
                    "VALUES (?, ?)",
                    (name, "2026-06-14T12:00:00Z"),
                )
            conn.commit()
        finally:
            conn.close()

    def _build_post(src: Path, dst: Path) -> None:
        if dst.exists():
            dst.unlink()
        import shutil
        shutil.copy(src, dst)
        register_fixture_db(dst)
        _cctally, db = _load_cctally()
        handler = None
        for m in db._CACHE_MIGRATIONS:
            if m.name == "015_conversation_sessions_filter_columns":
                handler = m.handler
                break
        if handler is None:
            raise SystemExit(
                "015_conversation_sessions_filter_columns not registered"
            )
        conn = sqlite3.connect(dst)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            # ALTER-adds the three filter columns + arms the backfill flag. Then
            # stamp the marker centrally (#140) with a PINNED timestamp so the
            # committed golden is rebuild-deterministic.
            handler(conn)
            conn.execute(
                "INSERT OR IGNORE INTO schema_migrations(name, applied_at_utc) "
                "VALUES (?, ?)",
                ("015_conversation_sessions_filter_columns",
                 "2026-06-14T12:00:00Z"),
            )
            conn.commit()
        finally:
            conn.close()

    _build_pre(pre)
    _build_post(pre, post)


def build_per_migration_016_drop_search_aux(scenario_dir: Path) -> None:
    """Per-migration goldens for cache migration ``016_drop_search_aux``
    (#217 S1 / U7a).

    Emits two cache.db files:
      * ``pre.sqlite``  — full production cache schema (via ``_apply_cache_schema``,
        which after #217 NO LONGER emits ``search_aux``), a ``schema_migrations``
        table carrying cache migrations 001-015 (an existing install at the 015
        head) but NOT 016 — the post-search-split, post-#217 install shape.
      * ``post.sqlite`` — same DB after running the production 016 handler. The
        builder golden is a CLEAN NO-OP (spec #197 note): ``pre.sqlite``'s schema
        already lacks ``search_aux`` (sourced from the current
        ``_apply_cache_schema``), so 016's column-presence guard skips-as-applied
        without dropping anything; the dispatcher central-stamps the 016 marker
        (#140). The ACTUAL drop on a column-carrying DB is proven by the dedicated
        unit test ``tests/test_migration_016_drop_search_aux.py`` (which manually
        ``ADD COLUMN search_aux`` rather than via ``_apply_cache_schema``), plus a
        defer-on-pending-split regression there.

    Loaded by ``tests/test_cache_migration_016_per_migration_goldens.py``.
    """
    import importlib.util as ilu

    scenario_dir.mkdir(parents=True, exist_ok=True)
    pre = scenario_dir / "pre.sqlite"
    post = scenario_dir / "post.sqlite"
    bin_dir = Path(__file__).resolve().parent

    # The 015-head prior chain stamped into pre.sqlite (an existing install that
    # has every prior cache migration but not yet the search_aux drop).
    _PRIOR_CHAIN = (
        "001_dedup_highest_wins",
        "002_conversation_messages_backfill",
        "003_conversation_reingest_tool_ids",
        "004_conversation_reingest_subagent_kind",
        "005_conversation_reingest_meta",
        "006_conversation_reingest_source_tool_use_id",
        "007_conversation_reingest_enrichment",
        "008_session_entries_speed_backfill",
        "009_conversation_media_reingest",
        "010_conversation_search_split",
        "011_conversation_promote_command_args",
        "012_create_conversation_ai_titles",
        "013_create_conversation_sessions",
        "014_conversation_queued_prompt_reingest",
        "015_conversation_sessions_filter_columns",
    )

    def _load_cctally():
        from importlib.machinery import SourceFileLoader
        loader = SourceFileLoader("cctally", str(bin_dir / "cctally"))
        spec = ilu.spec_from_loader("cctally", loader)
        mod = ilu.module_from_spec(spec)
        sys.modules["cctally"] = mod
        loader.exec_module(mod)
        _own_script_thread()
        return mod, sys.modules["_cctally_db"]

    def _build_pre(path: Path) -> None:
        if path.exists():
            path.unlink()
        register_fixture_db(path)
        _cctally, db = _load_cctally()
        conn = sqlite3.connect(path)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            db._apply_cache_schema(conn)
            conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(name TEXT PRIMARY KEY, applied_at_utc TEXT NOT NULL)"
            )
            for name in _PRIOR_CHAIN:
                conn.execute(
                    "INSERT INTO schema_migrations(name, applied_at_utc) "
                    "VALUES (?, ?)",
                    (name, "2026-06-20T12:00:00Z"),
                )
            conn.commit()
        finally:
            conn.close()

    def _build_post(src: Path, dst: Path) -> None:
        if dst.exists():
            dst.unlink()
        import shutil
        shutil.copy(src, dst)
        register_fixture_db(dst)
        _cctally, db = _load_cctally()
        handler = None
        for m in db._CACHE_MIGRATIONS:
            if m.name == "016_drop_search_aux":
                handler = m.handler
                break
        if handler is None:
            raise SystemExit("016_drop_search_aux not registered")
        conn = sqlite3.connect(dst)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            # Clean no-op handler (pre already lacks search_aux). Then stamp the
            # marker centrally (#140) with a PINNED timestamp so the committed
            # golden is rebuild-deterministic.
            handler(conn)
            conn.execute(
                "INSERT OR IGNORE INTO schema_migrations(name, applied_at_utc) "
                "VALUES (?, ?)",
                ("016_drop_search_aux", "2026-06-20T12:00:00Z"),
            )
            conn.commit()
        finally:
            conn.close()

    _build_pre(pre)
    _build_post(pre, post)


def build_per_migration_017_arm_nested_agent_reingest(scenario_dir: Path) -> None:
    """Per-migration goldens for cache migration ``017_arm_nested_agent_reingest``
    (#217 S1 / U6 — re-link >16 KB nested-subagent grandchildren).

    Emits two cache.db files:
      * ``pre.sqlite``  — full production cache schema (via ``_apply_cache_schema``)
        with ``schema_migrations`` carrying cache migrations 001-016 (an existing
        install at the 016 head) but NOT 017, and no
        ``conversation_reingest_nested_agent_pending`` flag — the existing-install
        shape before the nested-agent reingest is armed.
      * ``post.sqlite`` — same DB after running the production 017 handler. 017 is
        flag-only: it sets ``cache_meta['conversation_reingest_nested_agent_pending']
        ='1'`` (so the #179 resumable per-file reingest re-parses every JSONL
        through the parser that now stamps a structured agent_id at INGEST for
        nested grandchildren whose agentId: trailer was clipped past 16 KB) and the
        dispatcher central-stamps the 017 marker (#140). The handler does NO data
        work and NEVER re-arms the shared ``conversation_reingest_pending`` flag.

    Loaded by ``tests/test_cache_migration_017_per_migration_goldens.py``.
    """
    import importlib.util as ilu

    scenario_dir.mkdir(parents=True, exist_ok=True)
    pre = scenario_dir / "pre.sqlite"
    post = scenario_dir / "post.sqlite"
    bin_dir = Path(__file__).resolve().parent

    # The 016-head prior chain stamped into pre.sqlite (an existing install that
    # has every prior cache migration but not yet the nested-agent reingest).
    _PRIOR_CHAIN = (
        "001_dedup_highest_wins",
        "002_conversation_messages_backfill",
        "003_conversation_reingest_tool_ids",
        "004_conversation_reingest_subagent_kind",
        "005_conversation_reingest_meta",
        "006_conversation_reingest_source_tool_use_id",
        "007_conversation_reingest_enrichment",
        "008_session_entries_speed_backfill",
        "009_conversation_media_reingest",
        "010_conversation_search_split",
        "011_conversation_promote_command_args",
        "012_create_conversation_ai_titles",
        "013_create_conversation_sessions",
        "014_conversation_queued_prompt_reingest",
        "015_conversation_sessions_filter_columns",
        "016_drop_search_aux",
    )

    def _load_cctally():
        from importlib.machinery import SourceFileLoader
        loader = SourceFileLoader("cctally", str(bin_dir / "cctally"))
        spec = ilu.spec_from_loader("cctally", loader)
        mod = ilu.module_from_spec(spec)
        sys.modules["cctally"] = mod
        loader.exec_module(mod)
        _own_script_thread()
        return mod, sys.modules["_cctally_db"]

    def _build_pre(path: Path) -> None:
        if path.exists():
            path.unlink()
        register_fixture_db(path)
        _cctally, db = _load_cctally()
        conn = sqlite3.connect(path)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            db._apply_cache_schema(conn)
            conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(name TEXT PRIMARY KEY, applied_at_utc TEXT NOT NULL)"
            )
            for name in _PRIOR_CHAIN:
                conn.execute(
                    "INSERT INTO schema_migrations(name, applied_at_utc) "
                    "VALUES (?, ?)",
                    (name, "2026-06-20T12:00:00Z"),
                )
            conn.commit()
        finally:
            conn.close()

    def _build_post(src: Path, dst: Path) -> None:
        if dst.exists():
            dst.unlink()
        import shutil
        shutil.copy(src, dst)
        register_fixture_db(dst)
        _cctally, db = _load_cctally()
        handler = None
        for m in db._CACHE_MIGRATIONS:
            if m.name == "017_arm_nested_agent_reingest":
                handler = m.handler
                break
        if handler is None:
            raise SystemExit("017_arm_nested_agent_reingest not registered")
        conn = sqlite3.connect(dst)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            # Flag-only handler: sets conversation_reingest_nested_agent_pending.
            # Then stamp the marker centrally (#140) with a PINNED timestamp so the
            # committed golden is rebuild-deterministic.
            handler(conn)
            conn.execute(
                "INSERT OR IGNORE INTO schema_migrations(name, applied_at_utc) "
                "VALUES (?, ?)",
                ("017_arm_nested_agent_reingest", "2026-06-20T12:00:00Z"),
            )
            conn.commit()
        finally:
            conn.close()

    _build_pre(pre)
    _build_post(pre, post)


def build_per_migration_018_create_conversation_title_fts(scenario_dir: Path) -> None:
    """Per-migration goldens for cache migration ``018_create_conversation_title_fts``
    (#217 S2 / E7 — title FTS over conversation_ai_titles).

    Emits two cache.db files:
      * ``pre.sqlite``  — full production cache schema (via ``_apply_cache_schema``)
        with ``schema_migrations`` carrying cache migrations 001-017 (an existing
        install at the 017 head) but NOT 018, and no
        ``conversation_title_fts_backfill_pending`` flag — the existing-install
        shape before the title FTS is armed.
      * ``post.sqlite`` — same DB after running the production 018 handler. 018 is
        flag-only: it sets ``cache_meta['conversation_title_fts_backfill_pending']
        ='1'`` (so the next flock-held full sync runs ``_consume_title_fts`` — an
        FTS5 ``'rebuild'`` — to populate the external-content title index from
        existing history) and the dispatcher central-stamps the 018 marker (#140).
        The handler does NO data work and NEVER re-arms any reingest flag (P1-2:
        the title flag joins ``_TARGETED_DECLINE_FLAGS`` only).

    Loaded by ``tests/test_cache_migration_018_per_migration_goldens.py``.
    """
    import importlib.util as ilu

    scenario_dir.mkdir(parents=True, exist_ok=True)
    pre = scenario_dir / "pre.sqlite"
    post = scenario_dir / "post.sqlite"
    bin_dir = Path(__file__).resolve().parent

    # The 017-head prior chain stamped into pre.sqlite (an existing install that
    # has every prior cache migration but not yet the title FTS).
    _PRIOR_CHAIN = (
        "001_dedup_highest_wins",
        "002_conversation_messages_backfill",
        "003_conversation_reingest_tool_ids",
        "004_conversation_reingest_subagent_kind",
        "005_conversation_reingest_meta",
        "006_conversation_reingest_source_tool_use_id",
        "007_conversation_reingest_enrichment",
        "008_session_entries_speed_backfill",
        "009_conversation_media_reingest",
        "010_conversation_search_split",
        "011_conversation_promote_command_args",
        "012_create_conversation_ai_titles",
        "013_create_conversation_sessions",
        "014_conversation_queued_prompt_reingest",
        "015_conversation_sessions_filter_columns",
        "016_drop_search_aux",
        "017_arm_nested_agent_reingest",
    )

    def _load_cctally():
        from importlib.machinery import SourceFileLoader
        loader = SourceFileLoader("cctally", str(bin_dir / "cctally"))
        spec = ilu.spec_from_loader("cctally", loader)
        mod = ilu.module_from_spec(spec)
        sys.modules["cctally"] = mod
        loader.exec_module(mod)
        _own_script_thread()
        return mod, sys.modules["_cctally_db"]

    def _build_pre(path: Path) -> None:
        if path.exists():
            path.unlink()
        register_fixture_db(path)
        _cctally, db = _load_cctally()
        conn = sqlite3.connect(path)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            db._apply_cache_schema(conn)
            conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(name TEXT PRIMARY KEY, applied_at_utc TEXT NOT NULL)"
            )
            for name in _PRIOR_CHAIN:
                conn.execute(
                    "INSERT INTO schema_migrations(name, applied_at_utc) "
                    "VALUES (?, ?)",
                    (name, "2026-06-20T12:00:00Z"),
                )
            conn.commit()
        finally:
            conn.close()

    def _build_post(src: Path, dst: Path) -> None:
        if dst.exists():
            dst.unlink()
        import shutil
        shutil.copy(src, dst)
        register_fixture_db(dst)
        _cctally, db = _load_cctally()
        handler = None
        for m in db._CACHE_MIGRATIONS:
            if m.name == "018_create_conversation_title_fts":
                handler = m.handler
                break
        if handler is None:
            raise SystemExit("018_create_conversation_title_fts not registered")
        conn = sqlite3.connect(dst)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            # Flag-only handler: sets conversation_title_fts_backfill_pending. Then
            # stamp the marker centrally (#140) with a PINNED timestamp so the
            # committed golden is rebuild-deterministic.
            handler(conn)
            conn.execute(
                "INSERT OR IGNORE INTO schema_migrations(name, applied_at_utc) "
                "VALUES (?, ?)",
                ("018_create_conversation_title_fts", "2026-06-20T12:00:00Z"),
            )
            conn.commit()
        finally:
            conn.close()

    _build_pre(pre)
    _build_post(pre, post)


def build_per_migration_019_create_conversation_file_touches(scenario_dir: Path) -> None:
    """Per-migration goldens for cache migration ``019_create_conversation_file_touches``
    (#217 S2 / I-3 — file-path search axis over conversation_file_touches).

    Emits two cache.db files:
      * ``pre.sqlite``  — full production cache schema (via ``_apply_cache_schema``)
        with ``schema_migrations`` carrying cache migrations 001-018 (an existing
        install at the 018 head) but NOT 019, and no
        ``conversation_reingest_file_touches_pending`` flag — the existing-install
        shape before the file-path axis is armed.
      * ``post.sqlite`` — same DB after running the production 019 handler. 019 is
        flag-only: it sets
        ``cache_meta['conversation_reingest_file_touches_pending']='1'`` (so the
        next flock-held full sync runs ``_consume_file_touches`` to derive
        conversation_file_touches from existing blocks_json history) and the
        dispatcher central-stamps the 019 marker (#140). The handler does NO data
        work and NEVER arms any reingest flag (P1-2: the file-touch flag joins
        ``_TARGETED_DECLINE_FLAGS`` only).

    Loaded by ``tests/test_cache_migration_019_per_migration_goldens.py``.
    """
    import importlib.util as ilu

    scenario_dir.mkdir(parents=True, exist_ok=True)
    pre = scenario_dir / "pre.sqlite"
    post = scenario_dir / "post.sqlite"
    bin_dir = Path(__file__).resolve().parent

    # The 018-head prior chain stamped into pre.sqlite (an existing install that
    # has every prior cache migration but not yet the file-path axis).
    _PRIOR_CHAIN = (
        "001_dedup_highest_wins",
        "002_conversation_messages_backfill",
        "003_conversation_reingest_tool_ids",
        "004_conversation_reingest_subagent_kind",
        "005_conversation_reingest_meta",
        "006_conversation_reingest_source_tool_use_id",
        "007_conversation_reingest_enrichment",
        "008_session_entries_speed_backfill",
        "009_conversation_media_reingest",
        "010_conversation_search_split",
        "011_conversation_promote_command_args",
        "012_create_conversation_ai_titles",
        "013_create_conversation_sessions",
        "014_conversation_queued_prompt_reingest",
        "015_conversation_sessions_filter_columns",
        "016_drop_search_aux",
        "017_arm_nested_agent_reingest",
        "018_create_conversation_title_fts",
    )

    def _load_cctally():
        from importlib.machinery import SourceFileLoader
        loader = SourceFileLoader("cctally", str(bin_dir / "cctally"))
        spec = ilu.spec_from_loader("cctally", loader)
        mod = ilu.module_from_spec(spec)
        sys.modules["cctally"] = mod
        loader.exec_module(mod)
        _own_script_thread()
        return mod, sys.modules["_cctally_db"]

    def _build_pre(path: Path) -> None:
        if path.exists():
            path.unlink()
        register_fixture_db(path)
        _cctally, db = _load_cctally()
        conn = sqlite3.connect(path)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            db._apply_cache_schema(conn)
            conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(name TEXT PRIMARY KEY, applied_at_utc TEXT NOT NULL)"
            )
            for name in _PRIOR_CHAIN:
                conn.execute(
                    "INSERT INTO schema_migrations(name, applied_at_utc) "
                    "VALUES (?, ?)",
                    (name, "2026-06-20T12:00:00Z"),
                )
            conn.commit()
        finally:
            conn.close()

    def _build_post(src: Path, dst: Path) -> None:
        if dst.exists():
            dst.unlink()
        import shutil
        shutil.copy(src, dst)
        register_fixture_db(dst)
        _cctally, db = _load_cctally()
        handler = None
        for m in db._CACHE_MIGRATIONS:
            if m.name == "019_create_conversation_file_touches":
                handler = m.handler
                break
        if handler is None:
            raise SystemExit("019_create_conversation_file_touches not registered")
        conn = sqlite3.connect(dst)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            # Flag-only handler: sets conversation_reingest_file_touches_pending. Then
            # stamp the marker centrally (#140) with a PINNED timestamp so the
            # committed golden is rebuild-deterministic.
            handler(conn)
            conn.execute(
                "INSERT OR IGNORE INTO schema_migrations(name, applied_at_utc) "
                "VALUES (?, ?)",
                ("019_create_conversation_file_touches", "2026-06-20T12:00:00Z"),
            )
            conn.commit()
        finally:
            conn.close()

    _build_pre(pre)
    _build_post(pre, post)


def build_per_migration_020_session_entries_physical_unique(scenario_dir: Path) -> None:
    """Per-migration goldens for cache migration ``020_session_entries_physical_unique``
    (#279 S3 F3 — the physical-key UNIQUE backstop on session_entries).

    Emits two cache.db files:
      * ``pre.sqlite``  — full production cache schema (via ``_apply_cache_schema``)
        with the ``idx_entries_physical`` index DROPPED (a genuine pre-020 DB
        lacks it — that is what makes seeding physical-key duplicates possible),
        ``schema_migrations`` carrying cache migrations 001-019 (an existing
        install at the 019 head), and seeded session_entries: two NULL-keyed rows
        sharing ``(source_path, line_offset)`` (the audit's stated gap — NULL keys
        bypass the logical dedup index) + a keyed pair sharing the same physical
        slot but with DISTINCT ``(msg_id, req_id)`` (the content-rewrite/offset-
        regression class) + one clean row.
      * ``post.sqlite`` — same DB after running the production 020 handler:
        keep-first-id dedup (MIN(id) per physical key) collapses each dup group,
        the ``idx_entries_physical`` UNIQUE index is (re)created, and the
        dispatcher's 020 marker is stamped (reproduced here with a PINNED
        applied_at_utc so the committed golden is rebuild-deterministic, #197).

    Loaded by ``tests/test_cache_migration_020_per_migration_goldens.py``.
    """
    import importlib.util as ilu

    scenario_dir.mkdir(parents=True, exist_ok=True)
    pre = scenario_dir / "pre.sqlite"
    post = scenario_dir / "post.sqlite"
    bin_dir = Path(__file__).resolve().parent

    # The 019-head prior chain stamped into pre.sqlite (an existing install that
    # has every prior cache migration but not yet the physical-unique backstop).
    _PRIOR_CHAIN = (
        "001_dedup_highest_wins",
        "002_conversation_messages_backfill",
        "003_conversation_reingest_tool_ids",
        "004_conversation_reingest_subagent_kind",
        "005_conversation_reingest_meta",
        "006_conversation_reingest_source_tool_use_id",
        "007_conversation_reingest_enrichment",
        "008_session_entries_speed_backfill",
        "009_conversation_media_reingest",
        "010_conversation_search_split",
        "011_conversation_promote_command_args",
        "012_create_conversation_ai_titles",
        "013_create_conversation_sessions",
        "014_conversation_queued_prompt_reingest",
        "015_conversation_sessions_filter_columns",
        "016_drop_search_aux",
        "017_arm_nested_agent_reingest",
        "018_create_conversation_title_fts",
        "019_create_conversation_file_touches",
    )

    _SEED_INSERT = (
        "INSERT INTO session_entries "
        "(source_path, line_offset, timestamp_utc, model, msg_id, req_id, "
        " input_tokens, output_tokens, cache_create_tokens, cache_read_tokens, "
        " usage_extra_json, speed, cost_usd_raw) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)"
    )
    # (source_path, line_offset, ts, model, msg_id, req_id, in, out, cc, cr).
    # Insertion order fixes the AUTOINCREMENT ids so MIN(id) is deterministic.
    _SEED_ROWS = [
        # NULL-keyed physical dup (id 1 kept, id 2 dropped).
        ("/fake/.claude/projects/p1/nullkeyed.jsonl", 0, "2026-07-01T10:00:00Z",
         "claude-opus-4-8", None, None, 1, 1, 0, 0, None, None, None),
        ("/fake/.claude/projects/p1/nullkeyed.jsonl", 0, "2026-07-01T11:00:00Z",
         "claude-opus-4-8", None, None, 2, 2, 0, 0, None, None, None),
        # Keyed pair sharing the physical slot with DISTINCT logical keys
        # (id 3 kept, id 4 dropped).
        ("/fake/.claude/projects/p1/keyed.jsonl", 0, "2026-07-01T12:00:00Z",
         "claude-opus-4-8", "k1", "k1r", 3, 3, 0, 0, None, None, None),
        ("/fake/.claude/projects/p1/keyed.jsonl", 0, "2026-07-01T13:00:00Z",
         "claude-opus-4-8", "k2", "k2r", 4, 4, 0, 0, None, None, None),
        # Clean, uniquely-keyed row (id 5 kept).
        ("/fake/.claude/projects/p1/clean.jsonl", 0, "2026-07-01T14:00:00Z",
         "claude-opus-4-8", "c1", "c1r", 5, 5, 0, 0, None, None, None),
    ]

    TS_020_APPLIED_PIN = "2026-07-09T12:00:00Z"

    def _load_db():
        spec = ilu.spec_from_file_location("_cctally_db", bin_dir / "_cctally_db.py")
        mod = ilu.module_from_spec(spec)
        sys.modules["_cctally_db"] = mod
        spec.loader.exec_module(mod)
        _own_script_thread()
        return mod

    def _build_pre(path: Path) -> None:
        if path.exists():
            path.unlink()
        register_fixture_db(path)
        db = _load_db()
        conn = sqlite3.connect(path)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            db._apply_cache_schema(conn)
            # A genuine pre-020 DB lacks the physical index — drop it so we can
            # seed physical-key duplicates the migration then dedups.
            conn.execute("DROP INDEX IF EXISTS idx_entries_physical")
            conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(name TEXT PRIMARY KEY, applied_at_utc TEXT NOT NULL)"
            )
            for name in _PRIOR_CHAIN:
                conn.execute(
                    "INSERT INTO schema_migrations(name, applied_at_utc) "
                    "VALUES (?, ?)",
                    (name, "2026-07-09T11:00:00Z"),
                )
            conn.executemany(_SEED_INSERT, _SEED_ROWS)
            conn.commit()
        finally:
            conn.close()

    def _build_post(src: Path, dst: Path) -> None:
        if dst.exists():
            dst.unlink()
        import shutil
        shutil.copy(src, dst)
        register_fixture_db(dst)
        db = _load_db()
        handler = None
        for m in db._CACHE_MIGRATIONS:
            if m.name == "020_session_entries_physical_unique":
                handler = m.handler
                break
        if handler is None:
            raise SystemExit("020_session_entries_physical_unique not registered")
        conn = sqlite3.connect(dst)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            # Production handler: keep-first-id dedup + create the UNIQUE index.
            handler(conn)
            # Reproduce the dispatcher's central stamp (#140) with a PINNED
            # timestamp so the committed golden is rebuild-deterministic.
            conn.execute(
                "INSERT OR IGNORE INTO schema_migrations(name, applied_at_utc) "
                "VALUES (?, ?)",
                ("020_session_entries_physical_unique", TS_020_APPLIED_PIN),
            )
            conn.commit()
        finally:
            conn.close()

    _build_pre(pre)
    _build_post(pre, post)


def build_per_migration_021_index_conversation_messages_cwd(scenario_dir: Path) -> None:
    """Per-migration goldens for cache migration ``021_index_conversation_messages_cwd``
    (#289 — the partial covering index on ``conversation_messages(cwd)``).

    Emits two cache.db files:
      * ``pre.sqlite``  — full production cache schema (via ``_apply_cache_schema``)
        with the ``idx_conversation_messages_cwd`` index DROPPED (a genuine pre-021
        DB lacks it; the base schema now creates it, so we drop it exactly like 020
        drops ``idx_entries_physical``), ``schema_migrations`` carrying cache
        migrations 001-020 (an existing install at the 020 head), and a handful of
        seeded ``conversation_messages`` rows: two sharing ``cwd='/proj/a'``
        (a duplicate the DISTINCT collapses) + one ``cwd='/proj/b'`` + a NULL-cwd
        row + an empty-string-cwd row (both excluded by the partial WHERE).
      * ``post.sqlite`` — same DB after running the production 021 handler
        (``CREATE INDEX IF NOT EXISTS``) and stamping the dispatcher's 021 marker
        (reproduced here with a PINNED applied_at_utc so the committed golden is
        rebuild-deterministic, #197).

    Loaded by ``tests/test_cache_migration_021_index_conversation_messages_cwd.py``.
    """
    import importlib.util as ilu

    scenario_dir.mkdir(parents=True, exist_ok=True)
    pre = scenario_dir / "pre.sqlite"
    post = scenario_dir / "post.sqlite"
    bin_dir = Path(__file__).resolve().parent

    # The 020-head prior chain stamped into pre.sqlite (an existing install that
    # has every prior cache migration but not yet the cwd index).
    _PRIOR_CHAIN = (
        "001_dedup_highest_wins",
        "002_conversation_messages_backfill",
        "003_conversation_reingest_tool_ids",
        "004_conversation_reingest_subagent_kind",
        "005_conversation_reingest_meta",
        "006_conversation_reingest_source_tool_use_id",
        "007_conversation_reingest_enrichment",
        "008_session_entries_speed_backfill",
        "009_conversation_media_reingest",
        "010_conversation_search_split",
        "011_conversation_promote_command_args",
        "012_create_conversation_ai_titles",
        "013_create_conversation_sessions",
        "014_conversation_queued_prompt_reingest",
        "015_conversation_sessions_filter_columns",
        "016_drop_search_aux",
        "017_arm_nested_agent_reingest",
        "018_create_conversation_title_fts",
        "019_create_conversation_file_touches",
        "020_session_entries_physical_unique",
    )

    _SEED_INSERT = (
        "INSERT INTO conversation_messages "
        "(session_id, uuid, source_path, byte_offset, entry_type, cwd) "
        "VALUES (?,?,?,?,?,?)"
    )
    # (session_id, uuid, source_path, byte_offset, entry_type, cwd). Distinct +
    # duplicate cwds so the DISTINCT is meaningful, plus NULL/empty rows the
    # partial WHERE excludes. Each (source_path, byte_offset) is unique.
    _SEED_ROWS = [
        ("s1", "u1", "/fake/.claude/projects/p1/a.jsonl", 0, "user", "/proj/a"),
        ("s1", "u2", "/fake/.claude/projects/p1/a.jsonl", 100, "assistant", "/proj/a"),
        ("s2", "u3", "/fake/.claude/projects/p1/b.jsonl", 0, "user", "/proj/b"),
        ("s3", "u4", "/fake/.claude/projects/p1/c.jsonl", 0, "user", None),
        ("s4", "u5", "/fake/.claude/projects/p1/d.jsonl", 0, "user", ""),
    ]

    TS_021_APPLIED_PIN = "2026-07-11T12:00:00Z"

    def _load_db():
        spec = ilu.spec_from_file_location("_cctally_db", bin_dir / "_cctally_db.py")
        mod = ilu.module_from_spec(spec)
        sys.modules["_cctally_db"] = mod
        spec.loader.exec_module(mod)
        _own_script_thread()
        return mod

    def _build_pre(path: Path) -> None:
        if path.exists():
            path.unlink()
        register_fixture_db(path)
        db = _load_db()
        conn = sqlite3.connect(path)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            db._apply_cache_schema(conn)
            # A genuine pre-021 DB lacks the cwd index — drop it so pre's DISTINCT
            # plan is a full SCAN (the handler then creates it).
            conn.execute("DROP INDEX IF EXISTS idx_conversation_messages_cwd")
            conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(name TEXT PRIMARY KEY, applied_at_utc TEXT NOT NULL)"
            )
            for name in _PRIOR_CHAIN:
                conn.execute(
                    "INSERT INTO schema_migrations(name, applied_at_utc) "
                    "VALUES (?, ?)",
                    (name, "2026-07-11T11:00:00Z"),
                )
            conn.executemany(_SEED_INSERT, _SEED_ROWS)
            conn.commit()
        finally:
            conn.close()

    def _build_post(src: Path, dst: Path) -> None:
        if dst.exists():
            dst.unlink()
        import shutil
        shutil.copy(src, dst)
        register_fixture_db(dst)
        db = _load_db()
        handler = None
        for m in db._CACHE_MIGRATIONS:
            if m.name == "021_index_conversation_messages_cwd":
                handler = m.handler
                break
        if handler is None:
            raise SystemExit("021_index_conversation_messages_cwd not registered")
        conn = sqlite3.connect(dst)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            # Production handler: CREATE INDEX IF NOT EXISTS on cwd.
            handler(conn)
            # Reproduce the dispatcher's central stamp (#140) with a PINNED
            # timestamp so the committed golden is rebuild-deterministic.
            conn.execute(
                "INSERT OR IGNORE INTO schema_migrations(name, applied_at_utc) "
                "VALUES (?, ?)",
                ("021_index_conversation_messages_cwd", TS_021_APPLIED_PIN),
            )
            conn.commit()
        finally:
            conn.close()

    _build_pre(pre)
    _build_post(pre, post)


def build_per_migration_022_index_conversation_messages_model(scenario_dir: Path) -> None:
    """Per-migration goldens for cache migration ``022_index_conversation_messages_model``
    (#301 — the partial covering index on ``conversation_messages(model, session_id)``).

    Mirrors the 021 builder exactly, for the ``model`` column instead of ``cwd``.
    Emits two cache.db files:
      * ``pre.sqlite``  — full production cache schema (via ``_apply_cache_schema``)
        with the ``idx_conversation_messages_model_session`` index DROPPED (a genuine
        pre-022 DB lacks it; the base schema now creates it, so we drop it exactly
        like 021 drops the cwd index), ``schema_migrations`` carrying cache
        migrations 001-021 (an existing install at the **021 head**), and a handful
        of seeded ``conversation_messages`` rows spanning multiple model families —
        including a MULTI-MODEL session (opus + haiku, so fold-then-count counts it
        under BOTH families) with a repeated opus point-release (folds to one opus),
        plus NULL/'' model rows the partial WHERE excludes.
      * ``post.sqlite`` — same DB after running the production 022 handler
        (``CREATE INDEX IF NOT EXISTS``) and stamping the dispatcher's 022 marker
        (reproduced here with a PINNED applied_at_utc so the committed golden is
        rebuild-deterministic, #197).

    Loaded by ``tests/test_cache_migration_022_index_conversation_messages_model.py``.
    """
    import importlib.util as ilu

    scenario_dir.mkdir(parents=True, exist_ok=True)
    pre = scenario_dir / "pre.sqlite"
    post = scenario_dir / "post.sqlite"
    bin_dir = Path(__file__).resolve().parent

    # The 021-head prior chain stamped into pre.sqlite (an existing install that
    # has every prior cache migration including the cwd index but not yet the
    # model index).
    _PRIOR_CHAIN = (
        "001_dedup_highest_wins",
        "002_conversation_messages_backfill",
        "003_conversation_reingest_tool_ids",
        "004_conversation_reingest_subagent_kind",
        "005_conversation_reingest_meta",
        "006_conversation_reingest_source_tool_use_id",
        "007_conversation_reingest_enrichment",
        "008_session_entries_speed_backfill",
        "009_conversation_media_reingest",
        "010_conversation_search_split",
        "011_conversation_promote_command_args",
        "012_create_conversation_ai_titles",
        "013_create_conversation_sessions",
        "014_conversation_queued_prompt_reingest",
        "015_conversation_sessions_filter_columns",
        "016_drop_search_aux",
        "017_arm_nested_agent_reingest",
        "018_create_conversation_title_fts",
        "019_create_conversation_file_touches",
        "020_session_entries_physical_unique",
        "021_index_conversation_messages_cwd",
    )

    _SEED_INSERT = (
        "INSERT INTO conversation_messages "
        "(session_id, uuid, source_path, byte_offset, entry_type, model) "
        "VALUES (?,?,?,?,?,?)"
    )
    # (session_id, uuid, source_path, byte_offset, entry_type, model). s1 is a
    # MULTI-MODEL session (opus + haiku -> counts under BOTH families); s1 also
    # repeats an opus point-release (folds to one opus). s2 is sonnet. NULL/'' model
    # rows are excluded by the partial WHERE. Each (source_path, byte_offset) unique.
    _SEED_ROWS = [
        ("s1", "u1", "/fake/.claude/projects/p1/a.jsonl", 0,   "assistant", "claude-opus-4-8"),
        ("s1", "u2", "/fake/.claude/projects/p1/a.jsonl", 100, "assistant", "claude-opus-4-8-20260101"),
        ("s1", "u3", "/fake/.claude/projects/p1/a.jsonl", 200, "assistant", "claude-haiku-4-5"),
        ("s2", "u4", "/fake/.claude/projects/p1/b.jsonl", 0,   "assistant", "claude-sonnet-5"),
        ("s3", "u5", "/fake/.claude/projects/p1/c.jsonl", 0,   "user",      None),
        ("s4", "u6", "/fake/.claude/projects/p1/d.jsonl", 0,   "user",      ""),
    ]

    TS_022_APPLIED_PIN = "2026-07-15T12:00:00Z"

    def _load_db():
        spec = ilu.spec_from_file_location("_cctally_db", bin_dir / "_cctally_db.py")
        mod = ilu.module_from_spec(spec)
        sys.modules["_cctally_db"] = mod
        spec.loader.exec_module(mod)
        _own_script_thread()
        return mod

    def _build_pre(path: Path) -> None:
        if path.exists():
            path.unlink()
        register_fixture_db(path)
        db = _load_db()
        conn = sqlite3.connect(path)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            db._apply_cache_schema(conn)
            # A genuine pre-022 DB lacks the model index — drop it so pre's DISTINCT
            # plans do NOT use the covering index (the handler then creates it). The
            # cwd index (021) stays, matching an install at the 021 head.
            conn.execute("DROP INDEX IF EXISTS idx_conversation_messages_model_session")
            conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(name TEXT PRIMARY KEY, applied_at_utc TEXT NOT NULL)"
            )
            for name in _PRIOR_CHAIN:
                conn.execute(
                    "INSERT INTO schema_migrations(name, applied_at_utc) "
                    "VALUES (?, ?)",
                    (name, "2026-07-15T11:00:00Z"),
                )
            conn.executemany(_SEED_INSERT, _SEED_ROWS)
            conn.commit()
        finally:
            conn.close()

    def _build_post(src: Path, dst: Path) -> None:
        if dst.exists():
            dst.unlink()
        import shutil
        shutil.copy(src, dst)
        register_fixture_db(dst)
        db = _load_db()
        handler = None
        for m in db._CACHE_MIGRATIONS:
            if m.name == "022_index_conversation_messages_model":
                handler = m.handler
                break
        if handler is None:
            raise SystemExit("022_index_conversation_messages_model not registered")
        conn = sqlite3.connect(dst)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            # Production handler: CREATE INDEX IF NOT EXISTS on (model, session_id).
            handler(conn)
            # Reproduce the dispatcher's central stamp (#140) with a PINNED
            # timestamp so the committed golden is rebuild-deterministic.
            conn.execute(
                "INSERT OR IGNORE INTO schema_migrations(name, applied_at_utc) "
                "VALUES (?, ?)",
                ("022_index_conversation_messages_model", TS_022_APPLIED_PIN),
            )
            conn.commit()
        finally:
            conn.close()

    _build_pre(pre)
    _build_post(pre, post)


def build_per_migration_024_codex_fused_ingest_rebuild(scenario_dir: Path) -> None:
    """Build deterministic existing-cache goldens for cache migration 024.

    ``pre.sqlite`` is an existing cache at the 023 head with both Claude
    sentinels and every stale/partial Codex surface populated. ``post.sqlite``
    runs the production handler and reproduces only the dispatcher's central
    marker stamp. Since #983 the handler only arms the guarded byte-zero Codex
    replay, so post is pre plus ``codex_replay_from_zero_pending`` plus the
    stamp: every populated row surviving is what the contrast pins.
    """
    scenario_dir.mkdir(parents=True, exist_ok=True)
    pre = scenario_dir / "pre.sqlite"
    post = scenario_dir / "post.sqlite"
    prior_chain = (
        "001_dedup_highest_wins",
        "002_conversation_messages_backfill",
        "003_conversation_reingest_tool_ids",
        "004_conversation_reingest_subagent_kind",
        "005_conversation_reingest_meta",
        "006_conversation_reingest_source_tool_use_id",
        "007_conversation_reingest_enrichment",
        "008_session_entries_speed_backfill",
        "009_conversation_media_reingest",
        "010_conversation_search_split",
        "011_conversation_promote_command_args",
        "012_create_conversation_ai_titles",
        "013_create_conversation_sessions",
        "014_conversation_queued_prompt_reingest",
        "015_conversation_sessions_filter_columns",
        "016_drop_search_aux",
        "017_arm_nested_agent_reingest",
        "018_create_conversation_title_fts",
        "019_create_conversation_file_touches",
        "020_session_entries_physical_unique",
        "021_index_conversation_messages_cwd",
        "022_index_conversation_messages_model",
        "023_conversation_sessions_enrichment_columns",
    )
    applied_at = "2026-07-15T12:00:00Z"

    def _build_pre(path: Path) -> None:
        if path.exists():
            path.unlink()
        register_fixture_db(path)
        db = _load_db_module()
        conn = sqlite3.connect(path)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            db._apply_cache_schema(conn)
            # This is a live post-#279 Codex cache. The additive column remains
            # outside _apply_cache_schema because its first install purges
            # accounting, an unrelated historical migration the 024 pre-state
            # must not accidentally exercise.
            db.add_column_if_missing(
                conn, "codex_session_files", "last_total_tokens", "INTEGER"
            )
            conn.execute(
                "CREATE TABLE schema_migrations "
                "(name TEXT PRIMARY KEY, applied_at_utc TEXT NOT NULL)"
            )
            for name in prior_chain:
                conn.execute(
                    "INSERT INTO schema_migrations(name, applied_at_utc) VALUES (?, ?)",
                    (name, "2026-07-15T11:00:00Z"),
                )
            conn.execute("PRAGMA user_version = 23")
            conn.execute(
                "INSERT OR REPLACE INTO cache_meta(key, value) VALUES (?, ?)",
                ("conversation_sessions_backfill_pending", "1"),
            )

            conn.execute(
                """INSERT INTO session_entries
                   (source_path, line_offset, timestamp_utc, model, output_tokens)
                   VALUES ('/claude/source.jsonl', 1, '2026-07-15T00:00:00Z',
                           'claude-test', 7)"""
            )
            conn.execute(
                """INSERT INTO conversation_messages
                   (session_id, source_path, byte_offset, entry_type, text)
                   VALUES ('claude-session', '/claude/source.jsonl', 1,
                           'assistant', 'keep me')"""
            )
            conn.execute(
                """INSERT INTO quota_window_snapshots
                   (source, source_path, line_offset, captured_at_utc,
                    logical_limit_key, window_minutes, used_percent, resets_at_utc)
                   VALUES ('claude', '/claude/source.jsonl', 1,
                           '2026-07-15T00:00:00Z', 'claude-window', 60, 10,
                           '2026-07-15T01:00:00Z')"""
            )
            conn.execute(
                """INSERT INTO codex_session_entries
                   (source_path, line_offset, timestamp_utc, session_id, model,
                    input_tokens, cached_input_tokens, output_tokens,
                    reasoning_output_tokens, total_tokens)
                   VALUES ('/codex/source.jsonl', 2, '2026-07-15T00:00:00Z',
                           'legacy-session', 'gpt-test', 1, 2, 3, 4, 10)"""
            )
            conn.execute(
                """INSERT INTO codex_session_files
                   (path, size_bytes, mtime_ns, last_byte_offset, last_ingested_at,
                    last_session_id, last_model, last_total_tokens)
                   VALUES ('/codex/source.jsonl', 100, 1, 100,
                           '2026-07-15T00:00:00Z', 'legacy-session', 'gpt-test', 10)"""
            )
            conn.execute(
                """INSERT INTO codex_source_roots
                   (source_root_key, canonical_root_path, first_seen_utc, last_seen_utc)
                   VALUES ('root-a', '/codex', '2026-07-15T00:00:00Z',
                           '2026-07-15T00:00:00Z')"""
            )
            conn.execute(
                """INSERT INTO codex_conversation_threads
                   (conversation_key, source_root_key, native_thread_id,
                    root_thread_id, source_path, cwd, git_json)
                   VALUES ('conversation-a', 'root-a', 'native-a', 'root-a',
                           '/codex/source.jsonl', '/project', '{"branch":"main"}')"""
            )
            conn.execute(
                """INSERT INTO quota_window_snapshots
                   (source, source_root_key, source_path, line_offset, captured_at_utc,
                    logical_limit_key, window_minutes, used_percent, resets_at_utc)
                   VALUES ('codex', 'root-a', '/codex/source.jsonl', 2,
                           '2026-07-15T00:00:00Z', 'codex-window', 60, 42,
                           '2026-07-15T01:00:00Z')"""
            )
            conn.execute(
                """INSERT INTO codex_conversation_events
                   (source_path, line_offset, source_root_key, payload_json)
                   VALUES ('/codex/source.jsonl', 2, 'root-a', '{"legacy":true}')"""
            )
            conn.commit()
        finally:
            conn.close()

    def _build_post(src: Path, dst: Path) -> None:
        if dst.exists():
            dst.unlink()
        import shutil
        shutil.copy(src, dst)
        register_fixture_db(dst)
        db = _load_db_module()
        handler = None
        for migration in db._CACHE_MIGRATIONS:
            if migration.name == "024_codex_fused_ingest_rebuild":
                handler = migration.handler
                break
        if handler is None:
            raise SystemExit("024_codex_fused_ingest_rebuild not registered")
        conn = sqlite3.connect(dst)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            handler(conn)
            # Reproduce the dispatcher-owned marker separately from the handler
            # commit; this is the crash/retry boundary 024 must tolerate.
            db._stamp_applied(
                conn, "024_codex_fused_ingest_rebuild", applied_at
            )
            conn.commit()
        finally:
            conn.close()

    _build_pre(pre)
    _build_post(pre, post)


def build_per_migration_025_codex_conversation_normalization(scenario_dir: Path) -> None:
    """Build deterministic existing-cache goldens for cache migration 025.

    ``pre.sqlite`` is an existing post-S1 cache at the 024 head with a small
    stored Codex conversation (``codex_conversation_events`` + a thread row) but
    NO normalized rows. ``post.sqlite`` runs the production handler — which
    full-clears the derived tables and replays the pure normalization kernel over
    the stored events — and reproduces only the dispatcher's central marker stamp.
    A Claude sentinel proves the replay never touches Claude-derived state. The
    thread carries git metadata (not a cwd) so project attribution is a pure
    deterministic hash with no filesystem probing — byte-stable across the build
    machine and every CI platform.
    """
    scenario_dir.mkdir(parents=True, exist_ok=True)
    pre = scenario_dir / "pre.sqlite"
    post = scenario_dir / "post.sqlite"
    prior_chain = tuple(
        f"{seq:03d}_{name}" for seq, name in (
            (1, "dedup_highest_wins"),
            (2, "conversation_messages_backfill"),
            (3, "conversation_reingest_tool_ids"),
            (4, "conversation_reingest_subagent_kind"),
            (5, "conversation_reingest_meta"),
            (6, "conversation_reingest_source_tool_use_id"),
            (7, "conversation_reingest_enrichment"),
            (8, "session_entries_speed_backfill"),
            (9, "conversation_media_reingest"),
            (10, "conversation_search_split"),
            (11, "conversation_promote_command_args"),
            (12, "create_conversation_ai_titles"),
            (13, "create_conversation_sessions"),
            (14, "conversation_queued_prompt_reingest"),
            (15, "conversation_sessions_filter_columns"),
            (16, "drop_search_aux"),
            (17, "arm_nested_agent_reingest"),
            (18, "create_conversation_title_fts"),
            (19, "create_conversation_file_touches"),
            (20, "session_entries_physical_unique"),
            (21, "index_conversation_messages_cwd"),
            (22, "index_conversation_messages_model"),
            (23, "conversation_sessions_enrichment_columns"),
            (24, "codex_fused_ingest_rebuild"),
        )
    )
    applied_at = "2026-07-15T12:00:00Z"
    src = "/codex/golden.jsonl"
    root_key = "root-golden"
    ck = "conv-golden"
    git_json = '{"branch":"main","repository":"golden-repo"}'

    def rec(payload: dict, rtype: str, timestamp: str) -> str:
        return json.dumps(
            {"payload": payload, "type": rtype, "timestamp": timestamp},
            sort_keys=True, separators=(",", ":"), ensure_ascii=False)

    # (line_offset, record_type, event_type, turn_id, call_id, timestamp, payload_json)
    events = [
        (1, "session_meta", None, None, None, "2026-07-14T12:00:00Z",
         rec({"id": "native-golden", "session_id": "native-golden"},
             "session_meta", "2026-07-14T12:00:00Z")),
        (2, "turn_context", None, "turn-g", None, "2026-07-14T12:01:00Z",
         rec({"turn_id": "turn-g", "model": "gpt-golden"},
             "turn_context", "2026-07-14T12:01:00Z")),
        (3, "response_item", "message", None, None, "2026-07-14T12:02:00Z",
         rec({"type": "message", "role": "user",
              "content": [{"type": "input_text", "text": "golden prompt"}]},
             "response_item", "2026-07-14T12:02:00Z")),
        (4, "response_item", "message", None, None, "2026-07-14T12:03:00Z",
         rec({"type": "message", "role": "assistant",
              "content": [{"type": "output_text", "text": "golden reply"}]},
             "response_item", "2026-07-14T12:03:00Z")),
        (5, "event_msg", "patch_apply_end", "turn-g", "patch-1", "2026-07-14T12:04:00Z",
         rec({"type": "patch_apply_end", "changes": [{"path": "golden.txt"}]},
             "event_msg", "2026-07-14T12:04:00Z")),
    ]

    def _build_pre(path: Path) -> None:
        if path.exists():
            path.unlink()
        register_fixture_db(path)
        db = _load_db_module()
        conn = sqlite3.connect(path)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            db._apply_cache_schema(conn)
            db.add_column_if_missing(
                conn, "codex_session_files", "last_total_tokens", "INTEGER")
            conn.execute(
                "CREATE TABLE schema_migrations "
                "(name TEXT PRIMARY KEY, applied_at_utc TEXT NOT NULL)")
            for name in prior_chain:
                conn.execute(
                    "INSERT INTO schema_migrations(name, applied_at_utc) VALUES (?, ?)",
                    (name, "2026-07-15T11:00:00Z"))
            conn.execute("PRAGMA user_version = 24")
            # Claude sentinel — the replay must leave it untouched.
            conn.execute(
                "INSERT INTO conversation_messages "
                "(session_id, source_path, byte_offset, entry_type, text) "
                "VALUES ('claude-session', '/claude/source.jsonl', 1, 'assistant', 'keep me')")
            # The stored Codex conversation (replay source) + its thread facts.
            conn.execute(
                "INSERT INTO codex_source_roots "
                "(source_root_key, canonical_root_path, first_seen_utc, last_seen_utc) "
                "VALUES (?, '/codex', '2026-07-14T12:00:00Z', '2026-07-14T12:00:00Z')",
                (root_key,))
            conn.execute(
                "INSERT INTO codex_conversation_threads "
                "(conversation_key, source_root_key, native_thread_id, root_thread_id, "
                " parent_thread_id, source_path, cwd, git_json) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (ck, root_key, "native-golden", "native-golden", None, src, None, git_json))
            for offset, rtype, etype, turn_id, call_id, ts, payload_json in events:
                conn.execute(
                    "INSERT INTO codex_conversation_events "
                    "(source_path, line_offset, source_root_key, conversation_key, "
                    " native_thread_id, root_thread_id, parent_thread_id, timestamp_utc, "
                    " record_type, event_type, turn_id, call_id, payload_json) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (src, offset, root_key, ck, "native-golden", "native-golden", None,
                     ts, rtype, etype, turn_id, call_id, payload_json))
            conn.commit()
        finally:
            conn.close()

    def _build_post(source: Path, dest: Path) -> None:
        if dest.exists():
            dest.unlink()
        import shutil
        shutil.copy(source, dest)
        register_fixture_db(dest)
        db = _load_db_module()
        handler = None
        for migration in db._CACHE_MIGRATIONS:
            if migration.name == "025_codex_conversation_normalization":
                handler = migration.handler
                break
        if handler is None:
            raise SystemExit("025_codex_conversation_normalization not registered")
        conn = sqlite3.connect(dest)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            handler(conn)
            db._stamp_applied(conn, "025_codex_conversation_normalization", applied_at)
            conn.commit()
        finally:
            conn.close()
        # The handler opens a <db>.codex.lock sibling; drop it so the golden dir
        # holds only pre/post.sqlite.
        lock = Path(str(dest) + ".codex.lock")
        if lock.exists():
            lock.unlink()

    _build_pre(pre)
    _build_post(pre, post)


def build_per_migration_026_codex_conversation_key_backfill(
    scenario_dir: Path,
) -> None:
    """Build deterministic existing-cache goldens for cache migration 026.

    Reuse 024's current-schema physical-Codex corpus, then make it a 025-head
    cache by adding the normalized families, physical mutation sequence, and
    quota projection certificate.  Since #983 the production 026 handler only
    arms the guarded byte-zero Codex replay, so post is pre plus the replay
    marker plus the dispatcher's stamp; every Codex fact, the sequence and the
    certificate survive.
    """
    import shutil
    import tempfile

    scenario_dir.mkdir(parents=True, exist_ok=True)
    pre = scenario_dir / "pre.sqlite"
    post = scenario_dir / "post.sqlite"
    migration = "026_codex_conversation_key_backfill"

    with tempfile.TemporaryDirectory(prefix="cctally-migration-026-") as scratch:
        seed_dir = Path(scratch) / "024"
        build_per_migration_024_codex_fused_ingest_rebuild(seed_dir)
        if pre.exists():
            pre.unlink()
        shutil.copy(seed_dir / "pre.sqlite", pre)

    register_fixture_db(pre)
    conn = sqlite3.connect(pre)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executemany(
            "INSERT INTO schema_migrations(name, applied_at_utc) VALUES (?, ?)",
            (
                ("024_codex_fused_ingest_rebuild", "2026-07-18T11:00:00Z"),
                ("025_codex_conversation_normalization", "2026-07-18T11:00:00Z"),
            ),
        )
        conn.execute("PRAGMA user_version = 25")
        conn.execute(
            "INSERT INTO codex_conversation_messages(id, conversation_key, source_root_key, source_path, "
            "line_offset, kind, record_family, content_digest, content_len) "
            "VALUES (1, 'conversation-a', 'root-a', '/codex/source.jsonl', 2, 'assistant', "
            "'response_item', 'digest', 0)"
        )
        conn.execute(
            "INSERT INTO codex_conversation_file_touches(message_id, conversation_key, source_path, file_path, tool) "
            "VALUES (1, 'conversation-a', '/codex/source.jsonl', 'edited.py', 'apply_patch')"
        )
        conn.execute(
            "INSERT INTO codex_conversation_rollups(conversation_key, source_root_key, item_count) "
            "VALUES ('conversation-a', 'root-a', 1)"
        )
        conn.execute(
            "INSERT INTO cache_meta(key, value) VALUES ('codex_physical_mutation_seq', '7'), "
            "('codex_quota_projection_certificate', 'stale')"
        )
        conn.commit()
    finally:
        conn.close()

    if post.exists():
        post.unlink()
    shutil.copy(pre, post)
    register_fixture_db(post)
    db = _load_db_module()
    handler = next(
        (item.handler for item in db._CACHE_MIGRATIONS if item.name == migration),
        None,
    )
    if handler is None:
        raise SystemExit(f"{migration} not registered")
    conn = sqlite3.connect(post)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        handler(conn)
        db._stamp_applied(conn, migration, "2026-07-18T12:00:00Z")
    finally:
        conn.close()


def build_per_migration_027_codex_fork_preamble_rebuild(
    scenario_dir: Path,
) -> None:
    """Build deterministic replay-arm goldens for cache migration 027.

    Since #983 the handler only arms the guarded byte-zero Codex replay, so
    post is 026's populated pre-state stamped through 026, plus the replay
    marker and the 027 stamp. The 028 builder seeds from this post.
    """
    import shutil
    import tempfile

    scenario_dir.mkdir(parents=True, exist_ok=True)
    pre = scenario_dir / "pre.sqlite"
    post = scenario_dir / "post.sqlite"
    migration = "027_codex_fork_preamble_rebuild"

    with tempfile.TemporaryDirectory(prefix="cctally-migration-027-") as scratch:
        seed_dir = Path(scratch) / "026"
        build_per_migration_026_codex_conversation_key_backfill(seed_dir)
        if pre.exists():
            pre.unlink()
        # A real post-026 cache has already replayed and become populated again.
        # Reuse 026's populated pre-state, then stamp 026 as applied.
        shutil.copy(seed_dir / "pre.sqlite", pre)

    register_fixture_db(pre)
    conn = sqlite3.connect(pre)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(
            "INSERT INTO schema_migrations(name, applied_at_utc) VALUES (?, ?)",
            ("026_codex_conversation_key_backfill", "2026-07-19T11:00:00Z"),
        )
        conn.execute("PRAGMA user_version = 26")
        conn.commit()
    finally:
        conn.close()

    if post.exists():
        post.unlink()
    shutil.copy(pre, post)
    register_fixture_db(post)
    db = _load_db_module()
    handler = next(
        (item.handler for item in db._CACHE_MIGRATIONS if item.name == migration),
        None,
    )
    if handler is None:
        raise SystemExit(f"{migration} not registered")
    conn = sqlite3.connect(post)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        handler(conn)
        db._stamp_applied(conn, migration, "2026-07-19T12:00:00Z")
    finally:
        conn.close()


def build_per_migration_028_split_conversation_store(
    scenario_dir: Path,
) -> None:
    """Build deterministic core-cache goldens for the #320 store split."""
    import shutil
    import tempfile

    scenario_dir.mkdir(parents=True, exist_ok=True)
    pre = scenario_dir / "pre.sqlite"
    post = scenario_dir / "post.sqlite"
    migration = "028_split_conversation_store"

    with tempfile.TemporaryDirectory(prefix="cctally-migration-028-") as scratch:
        seed_dir = Path(scratch) / "027"
        build_per_migration_027_codex_fork_preamble_rebuild(seed_dir)
        pre.unlink(missing_ok=True)
        shutil.copy(seed_dir / "post.sqlite", pre)
    register_fixture_db(pre)

    post.unlink(missing_ok=True)
    shutil.copy(pre, post)
    register_fixture_db(post)
    db = _load_db_module()
    core = sys.modules["_cctally_core"]
    fixture_data = scenario_dir / "runtime"
    fixture_data.mkdir(parents=True, exist_ok=True)
    old_paths = {
        name: getattr(core, name)
        for name in (
            "APP_DIR", "CONVERSATIONS_DB_PATH", "CACHE_LOCK_PATH",
            "CACHE_LOCK_CODEX_PATH", "CACHE_LOCK_MAINTENANCE_PATH",
            "CONVERSATIONS_LOCK_PATH", "CONVERSATIONS_LOCK_CODEX_PATH",
            "CONVERSATIONS_LOCK_MAINTENANCE_PATH",
        )
    }
    core.APP_DIR = fixture_data
    core.CONVERSATIONS_DB_PATH = fixture_data / "conversations.db"
    core.CACHE_LOCK_PATH = fixture_data / "cache.db.lock"
    core.CACHE_LOCK_CODEX_PATH = fixture_data / "cache.db.codex.lock"
    core.CACHE_LOCK_MAINTENANCE_PATH = fixture_data / "cache.db.maintenance.lock"
    core.CONVERSATIONS_LOCK_PATH = fixture_data / "conversations.db.lock"
    core.CONVERSATIONS_LOCK_CODEX_PATH = fixture_data / "conversations.db.codex.lock"
    core.CONVERSATIONS_LOCK_MAINTENANCE_PATH = fixture_data / "conversations.db.maintenance.lock"
    try:
        handler = next(
            item.handler for item in db._CACHE_MIGRATIONS
            if item.name == migration
        )
        conn = sqlite3.connect(post)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            handler(conn)
            db._stamp_applied(conn, migration, "2026-07-20T12:00:00Z")
        finally:
            conn.close()
    finally:
        for name, value in old_paths.items():
            setattr(core, name, value)
        shutil.rmtree(fixture_data, ignore_errors=True)


def build_per_migration_023_conversation_sessions_enrichment_columns(
    scenario_dir: Path,
) -> None:
    """Per-migration goldens for cache migration
    ``023_conversation_sessions_enrichment_columns`` (#302 browse-rail enrichment).

    Emits two cache.db files (mirrors the 013 flag-only builder):
      * ``pre.sqlite``  — full production cache schema (via ``_apply_cache_schema``,
        so the conversation_sessions rollup already carries the git_branch /
        models_json / title columns — they are added by _apply_cache_schema, NOT
        by this migration) with a ``schema_migrations`` table carrying cache
        migrations 001-022 (an existing install at the 022 head) but NOT 023, and
        no ``conversation_sessions_backfill_pending`` flag.
      * ``post.sqlite`` — same DB after running the production 023 handler. 023 is
        flag-only: it sets ``cache_meta['conversation_sessions_backfill_pending']
        ='1'`` (so sync_cache does the one-time full recompute+fill that populates
        the new columns under the flock) and the dispatcher central-stamps the 023
        marker (#140). The handler does NO data work; the pre/post diff is exactly
        the armed flag (+ the marker).

    Loaded by ``tests/test_cache_migration_023_per_migration_goldens.py``.
    """
    import importlib.util as ilu

    scenario_dir.mkdir(parents=True, exist_ok=True)
    pre = scenario_dir / "pre.sqlite"
    post = scenario_dir / "post.sqlite"
    bin_dir = Path(__file__).resolve().parent

    # The 022-head prior chain stamped into pre.sqlite (an existing install that
    # has every prior cache migration but not yet the #302 enrichment arm).
    _PRIOR_CHAIN = (
        "001_dedup_highest_wins",
        "002_conversation_messages_backfill",
        "003_conversation_reingest_tool_ids",
        "004_conversation_reingest_subagent_kind",
        "005_conversation_reingest_meta",
        "006_conversation_reingest_source_tool_use_id",
        "007_conversation_reingest_enrichment",
        "008_session_entries_speed_backfill",
        "009_conversation_media_reingest",
        "010_conversation_search_split",
        "011_conversation_promote_command_args",
        "012_create_conversation_ai_titles",
        "013_create_conversation_sessions",
        "014_conversation_queued_prompt_reingest",
        "015_conversation_sessions_filter_columns",
        "016_drop_search_aux",
        "017_arm_nested_agent_reingest",
        "018_create_conversation_title_fts",
        "019_create_conversation_file_touches",
        "020_session_entries_physical_unique",
        "021_index_conversation_messages_cwd",
        "022_index_conversation_messages_model",
    )

    def _load_cctally():
        from importlib.machinery import SourceFileLoader
        loader = SourceFileLoader("cctally", str(bin_dir / "cctally"))
        spec = ilu.spec_from_loader("cctally", loader)
        mod = ilu.module_from_spec(spec)
        sys.modules["cctally"] = mod
        loader.exec_module(mod)
        _own_script_thread()
        return mod, sys.modules["_cctally_db"]

    def _build_pre(path: Path) -> None:
        if path.exists():
            path.unlink()
        register_fixture_db(path)
        _cctally, db = _load_cctally()
        conn = sqlite3.connect(path)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            db._apply_cache_schema(conn)
            conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(name TEXT PRIMARY KEY, applied_at_utc TEXT NOT NULL)"
            )
            for name in _PRIOR_CHAIN:
                conn.execute(
                    "INSERT INTO schema_migrations(name, applied_at_utc) "
                    "VALUES (?, ?)",
                    (name, "2026-07-15T12:00:00Z"),
                )
            conn.commit()
        finally:
            conn.close()

    def _build_post(src: Path, dst: Path) -> None:
        if dst.exists():
            dst.unlink()
        import shutil
        shutil.copy(src, dst)
        register_fixture_db(dst)
        _cctally, db = _load_cctally()
        handler = None
        for m in db._CACHE_MIGRATIONS:
            if m.name == "023_conversation_sessions_enrichment_columns":
                handler = m.handler
                break
        if handler is None:
            raise SystemExit(
                "023_conversation_sessions_enrichment_columns not registered"
            )
        conn = sqlite3.connect(dst)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            # Flag-only handler: arms conversation_sessions_backfill_pending. Then
            # stamp the marker centrally (#140) with a PINNED timestamp so the
            # committed golden is rebuild-deterministic.
            handler(conn)
            conn.execute(
                "INSERT OR IGNORE INTO schema_migrations(name, applied_at_utc) "
                "VALUES (?, ?)",
                ("023_conversation_sessions_enrichment_columns",
                 "2026-07-15T12:00:00Z"),
            )
            conn.commit()
        finally:
            conn.close()

    _build_pre(pre)
    _build_post(pre, post)
# ───────────────────────── W3 backfill: the 7 missing per-migration goldens ──
# STATS 001–004, 007 + CACHE 005–006 (#279 S7). The stats-five pre-fixtures
# reuse ``create_stats_db`` (the shared current-schema source, consistent with
# how the cache goldens reuse ``_apply_cache_schema``) EXCEPT 007, whose golden
# must show a week_reset_events WITHOUT ``observed_pre_credit_pct`` — so 007
# hardcodes the pre-007 historical shape. All builders pin every timestamp
# (``TS_STATS_FIVE_APPLIED``) so a regen stays content-idempotent under the #197
# guard; 001/002/003 discard a throwaway work cache and synthetic projects dir.


def _isolate_backfill_cache(mod, scenario_dir: Path):
    """Fully isolate a backfill handler's ``_compute_block_totals(skip_sync=
    False)`` cache read so it returns NOTHING (no child rows written) instead
    of ingesting the developer's real ``~/.claude/projects`` (~GB) into a work
    cache. Returns ``(restore_fn, work_cache)``; the caller runs the handler in
    a try/finally and calls ``restore_fn()``.

    Two levers, both required (mirrors the "isolate needs BOTH env vars"
    gotcha):
      * ``_cctally_core.{APP_DIR,CACHE_DB_PATH,CACHE_LOCK_PATH}`` → a fresh
        empty work cache under the scenario dir. The work cache is built via
        ``_apply_cache_schema`` ONLY (no ``schema_migrations``), so
        ``open_cache_db`` sees a fresh install and stamps every cache migration
        WITHOUT running a handler — no migration-errors.log writes.
      * ``CLAUDE_CONFIG_DIR`` env → a scratch dir with an EMPTY ``projects/``
        subtree, because ``sync_cache`` enumerates JSONL via
        ``_get_claude_data_dirs()`` (which reads that env var), NOT
        ``CLAUDE_PROJECTS_DIR``. Without this the walk hits real data.
    Everything (work cache, lock, scratch config dir) is discarded by
    ``restore_fn``."""
    core = mod._cctally_core
    orig_app_dir = core.APP_DIR
    orig_cache = core.CACHE_DB_PATH
    orig_lock = core.CACHE_LOCK_PATH
    orig_env = os.environ.get("CLAUDE_CONFIG_DIR")
    work_cache = scenario_dir / "_work_cache.db"

    def _clean() -> None:
        for p in sorted(scenario_dir.glob("_work_cache.db*")):
            p.unlink()
        import shutil as _sh
        _sh.rmtree(scenario_dir / "_fake_claude", ignore_errors=True)

    _clean()
    wc = sqlite3.connect(work_cache)
    try:
        wc.execute("PRAGMA journal_mode=WAL")
        mod._apply_cache_schema(wc)
        wc.commit()
    finally:
        wc.close()
    fake_claude = scenario_dir / "_fake_claude"
    (fake_claude / "projects").mkdir(parents=True, exist_ok=True)

    core.APP_DIR = scenario_dir
    core.CACHE_DB_PATH = work_cache
    core.CACHE_LOCK_PATH = scenario_dir / "_work_cache.db.lock"
    os.environ["CLAUDE_CONFIG_DIR"] = str(fake_claude)

    def _restore() -> None:
        core.APP_DIR = orig_app_dir
        core.CACHE_DB_PATH = orig_cache
        core.CACHE_LOCK_PATH = orig_lock
        if orig_env is None:
            os.environ.pop("CLAUDE_CONFIG_DIR", None)
        else:
            os.environ["CLAUDE_CONFIG_DIR"] = orig_env
        _clean()

    return _restore, work_cache


def build_per_migration_001_five_hour_block_models_backfill_v1(
    scenario_dir: Path,
) -> None:
    """Per-migration goldens for stats migration
    ``001_five_hour_block_models_backfill_v1`` (#279 S7 W3).

    pre.sqlite: full current stats schema (``create_stats_db``) with ONE
    ``five_hour_blocks`` parent (id=1) and ONE ORPHAN ``five_hour_block_models``
    row (block_id=999 → no such parent). post.sqlite: the handler's defensive
    orphan cleanup DELETEs the orphan, its per-block backfill loop writes zero
    child rows (the cache read is isolated to a fresh empty work cache, so
    ``_compute_block_totals`` returns no by_model buckets), and the 001 marker
    is stamped. The orphan DELETE is the non-vacuous, deterministic effect; the
    faithful child-row backfill is covered end-to-end by the ancient→head test
    (W2) and the migrations-test scenario 11.
    """
    scenario_dir.mkdir(parents=True, exist_ok=True)
    pre = scenario_dir / "pre.sqlite"
    post = scenario_dir / "post.sqlite"

    def _build_pre(path: Path) -> None:
        create_stats_db(path)
        conn = sqlite3.connect(path)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(
                "INSERT INTO five_hour_blocks "
                "(id, five_hour_window_key, five_hour_resets_at, block_start_at, "
                " first_observed_at_utc, last_observed_at_utc, "
                " final_five_hour_percent, created_at_utc, last_updated_at_utc) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (1, 1776600000, "2026-04-19T20:00:00Z", "2026-04-19T15:00:00Z",
                 "2026-04-19T15:05:00Z", "2026-04-19T19:55:00Z", 42.0,
                 "2026-04-19T15:05:00Z", "2026-04-19T19:55:00Z"),
            )
            conn.execute(
                "INSERT INTO five_hour_block_models "
                "(block_id, five_hour_window_key, model, input_tokens, "
                " output_tokens, cache_create_tokens, cache_read_tokens, "
                " cost_usd, entry_count) VALUES (?,?,?,?,?,?,?,?,?)",
                (999, 1776500000, "claude-opus-4-7", 10, 20, 0, 0, 0.001, 1),
            )
            conn.commit()
            # create_stats_db leaves an idle connection open (its `with` commits
            # but never closes), so the schema frames sit in the WAL and a plain
            # shutil.copy of the main file would miss them. FULL-checkpoint the
            # committed frames into the main file before the copy in _build_post.
            conn.execute("PRAGMA wal_checkpoint(FULL)")
        finally:
            conn.close()

    def _build_post(src: Path, dst: Path) -> None:
        if dst.exists():
            dst.unlink()
        import shutil
        shutil.copy(src, dst)
        register_fixture_db(dst)
        mod = _load_db_module()
        restore, _work_cache = _isolate_backfill_cache(mod, scenario_dir)
        handler = _stats_handler(mod, "001_five_hour_block_models_backfill_v1")
        try:
            conn = sqlite3.connect(dst)
            try:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.row_factory = sqlite3.Row  # handler reads rows by column name
                handler(conn)
                mod._stamp_applied(
                    conn, "001_five_hour_block_models_backfill_v1",
                    TS_STATS_FIVE_APPLIED,
                )
            finally:
                conn.close()
        finally:
            restore()

    _build_pre(pre)
    _build_post(pre, post)


# Fixed cutover Claude account_key baked into the 029 golden (deterministic;
# NOT derived from any machine state so the #197 content-idempotency guard holds).
_CACHE_029_CUTOVER_ACCOUNT = "cafef00dcafef00dcafef00dcafef00d"


def build_per_migration_029_backfill_claude_account(scenario_dir: Path) -> None:
    """Per-migration goldens for cache migration ``029_backfill_claude_account``
    (#341, spec §2 cache.db Claude backfill).

    Emits two cache.db files:
      * ``pre.sqlite``  — full production cache schema (via ``_apply_cache_schema``,
        so the ``account_key`` columns already exist on session_entries /
        session_files / codex_session_entries — they are added by
        ``_apply_cache_schema``, NOT this migration), a ``schema_migrations``
        table carrying cache 001-028 (an existing install at the 028 head), two
        Claude ``session_entries`` + one ``session_files`` + one
        ``codex_session_entries`` row, all with NULL ``account_key``.
      * ``post.sqlite`` — after running the production 029 handler against a
        temp journal carrying a cutover op that records a fixed real Claude
        account: the Claude rows attribute to that account, the Codex row stays
        NULL (Q2). The dispatcher central-stamps the 029 marker (#140).

    The handler reads ONLY the journal cutover op (never auth); the builder pins
    both the journal op's account and the row set so a regen is byte-idempotent.
    Loaded by ``tests/test_cache_migration_029_per_migration_goldens.py`` (which
    reproduces the same fixed journal op).
    """
    import importlib.util as ilu

    scenario_dir.mkdir(parents=True, exist_ok=True)
    pre = scenario_dir / "pre.sqlite"
    post = scenario_dir / "post.sqlite"
    bin_dir = Path(__file__).resolve().parent

    _PRIOR_CHAIN = tuple(
        f"{n:03d}_{s}" for n, s in [
            (1, "dedup_highest_wins"),
            (2, "conversation_messages_backfill"),
            (3, "conversation_reingest_tool_ids"),
            (4, "conversation_reingest_subagent_kind"),
            (5, "conversation_reingest_meta"),
            (6, "conversation_reingest_source_tool_use_id"),
            (7, "conversation_reingest_enrichment"),
            (8, "session_entries_speed_backfill"),
            (9, "conversation_media_reingest"),
            (10, "conversation_search_split"),
            (11, "conversation_promote_command_args"),
            (12, "create_conversation_ai_titles"),
            (13, "create_conversation_sessions"),
            (14, "conversation_queued_prompt_reingest"),
            (15, "conversation_sessions_filter_columns"),
            (16, "drop_search_aux"),
            (17, "arm_nested_agent_reingest"),
            (18, "create_conversation_title_fts"),
            (19, "create_conversation_file_touches"),
            (20, "session_entries_physical_unique"),
            (21, "index_conversation_messages_cwd"),
            (22, "index_conversation_messages_model"),
            (23, "conversation_sessions_enrichment_columns"),
            (24, "codex_fused_ingest_rebuild"),
            (25, "codex_conversation_normalization"),
            (26, "codex_conversation_key_backfill"),
            (27, "codex_fork_preamble_rebuild"),
            (28, "split_conversation_store"),
        ]
    )

    def _load_cctally():
        from importlib.machinery import SourceFileLoader
        loader = SourceFileLoader("cctally", str(bin_dir / "cctally"))
        spec = ilu.spec_from_loader("cctally", loader)
        mod = ilu.module_from_spec(spec)
        sys.modules["cctally"] = mod
        loader.exec_module(mod)
        _own_script_thread()
        return mod, sys.modules["_cctally_db"]

    def _build_pre(path: Path) -> None:
        if path.exists():
            path.unlink()
        register_fixture_db(path)
        _load_cctally()
        db = sys.modules["_cctally_db"]
        conn = sqlite3.connect(path)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            db._apply_cache_schema(conn)
            conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(name TEXT PRIMARY KEY, applied_at_utc TEXT NOT NULL)"
            )
            for name in _PRIOR_CHAIN:
                conn.execute(
                    "INSERT INTO schema_migrations(name, applied_at_utc) "
                    "VALUES (?, ?)",
                    (name, "2026-07-15T12:00:00Z"),
                )
            # Legacy (pre-#341) rows: NULL account_key on every family.
            conn.executemany(
                "INSERT INTO session_entries "
                "(source_path, line_offset, timestamp_utc, model) "
                "VALUES (?,?,?,?)",
                [("/p/a.jsonl", 0, "2026-07-01T10:00:00Z", "claude-sonnet-4"),
                 ("/p/a.jsonl", 120, "2026-07-01T10:05:00Z", "claude-sonnet-4")],
            )
            conn.execute(
                "INSERT INTO session_files "
                "(path, size_bytes, mtime_ns, last_byte_offset, last_ingested_at) "
                "VALUES (?,?,?,?,?)",
                ("/p/a.jsonl", 240, 0, 240, "2026-07-01T10:05:00Z"),
            )
            conn.execute(
                "INSERT INTO codex_session_entries "
                "(source_path, line_offset, timestamp_utc, session_id, model) "
                "VALUES (?,?,?,?,?)",
                ("/c/x.jsonl", 0, "2026-07-01T10:00:00Z", "sess", "gpt-5"),
            )
            conn.commit()
        finally:
            conn.close()

    def _build_post(src: Path, dst: Path) -> None:
        if dst.exists():
            dst.unlink()
        import shutil
        shutil.copy(src, dst)
        register_fixture_db(dst)
        _load_cctally()
        db = sys.modules["_cctally_db"]
        core = sys.modules["_cctally_core"]
        journal = sys.modules["_cctally_journal"]
        handler = None
        for m in db._CACHE_MIGRATIONS:
            if m.name == "029_backfill_claude_account":
                handler = m.handler
                break
        if handler is None:
            raise SystemExit("029_backfill_claude_account not registered")
        # Isolated temp journal with a cutover op recording the fixed account.
        jdir = scenario_dir / "_journal-tmp"
        if jdir.exists():
            import shutil as _sh
            _sh.rmtree(jdir)
        jdir.mkdir(parents=True)
        orig_journal_dir = core.JOURNAL_DIR
        orig_lock = core.JOURNAL_LOCK_PATH
        core.JOURNAL_DIR = jdir
        core.JOURNAL_LOCK_PATH = jdir / "journal.lock"
        try:
            journal.append_accounts_cutover_op(
                _CACHE_029_CUTOVER_ACCOUNT, at="2026-07-15T12:00:00Z")
            conn = sqlite3.connect(dst)
            try:
                conn.execute("PRAGMA journal_mode=WAL")
                handler(conn)
                conn.execute(
                    "INSERT OR IGNORE INTO schema_migrations(name, applied_at_utc) "
                    "VALUES (?, ?)",
                    ("029_backfill_claude_account", "2026-07-15T12:00:00Z"),
                )
                conn.commit()
            finally:
                conn.close()
        finally:
            core.JOURNAL_DIR = orig_journal_dir
            core.JOURNAL_LOCK_PATH = orig_lock
            import shutil as _sh
            _sh.rmtree(jdir, ignore_errors=True)

    _build_pre(pre)
    _build_post(pre, post)


def build_per_migration_030_session_entries_cache_creation_split(
    scenario_dir: Path,
) -> None:
    """Per-migration goldens for cache migration
    ``030_session_entries_cache_creation_split`` (#195).

    Emits two cache.db files:
      * ``pre.sqlite``  — full production cache schema (via ``_apply_cache_schema``,
        so ``session_entries.cache_create_1h_tokens`` / ``.cache_create_5m_tokens``
        already exist — they are added by ``add_column_if_missing``, NOT this
        migration), a ``schema_migrations`` table carrying cache 001-029 (an
        existing install at the 029 head), a ``claude_ingest_walk_complete``
        marker (which this migration must LEAVE ALONE), two ``session_files``
        rows with non-zero ``size_bytes``/``last_byte_offset`` plus one
        never-ingested ``size_bytes = 0`` row, and two ``session_entries`` rows
        whose split columns are NULL (pre-#195).
      * ``post.sqlite`` — after running the production 030 handler: the
        ``cache_creation_split_rewalk_pending`` flag is set, the two ingested
        file cursors are invalidated to the ``-1`` sentinel (which misses the
        ``size == prev_size`` early-exit while staying TRUTHY for the two
        orphan gates that read ``size_bytes`` as the had-ingested-bytes bit),
        the never-ingested row stays at 0 (it holds no ``session_entries``, so
        it must not be promoted into an orphan candidate),
        ``claude_ingest_walk_complete`` is UNCHANGED (it gates the stats
        recomputes and 030 preserves every row, so there is nothing to
        invalidate), and the entry rows are UNTOUCHED. The dispatcher
        central-stamps the 030 marker (#140).

    Every value is fixed (no machine state) so a regen is byte-idempotent (#197).
    Loaded by ``tests/test_migration_030_cache_creation_split.py``.
    """
    import importlib.util as ilu

    scenario_dir.mkdir(parents=True, exist_ok=True)
    pre = scenario_dir / "pre.sqlite"
    post = scenario_dir / "post.sqlite"
    bin_dir = Path(__file__).resolve().parent

    _PRIOR_CHAIN = tuple(
        f"{n:03d}_{s}" for n, s in [
            (1, "dedup_highest_wins"),
            (2, "conversation_messages_backfill"),
            (3, "conversation_reingest_tool_ids"),
            (4, "conversation_reingest_subagent_kind"),
            (5, "conversation_reingest_meta"),
            (6, "conversation_reingest_source_tool_use_id"),
            (7, "conversation_reingest_enrichment"),
            (8, "session_entries_speed_backfill"),
            (9, "conversation_media_reingest"),
            (10, "conversation_search_split"),
            (11, "conversation_promote_command_args"),
            (12, "create_conversation_ai_titles"),
            (13, "create_conversation_sessions"),
            (14, "conversation_queued_prompt_reingest"),
            (15, "conversation_sessions_filter_columns"),
            (16, "drop_search_aux"),
            (17, "arm_nested_agent_reingest"),
            (18, "create_conversation_title_fts"),
            (19, "create_conversation_file_touches"),
            (20, "session_entries_physical_unique"),
            (21, "index_conversation_messages_cwd"),
            (22, "index_conversation_messages_model"),
            (23, "conversation_sessions_enrichment_columns"),
            (24, "codex_fused_ingest_rebuild"),
            (25, "codex_conversation_normalization"),
            (26, "codex_conversation_key_backfill"),
            (27, "codex_fork_preamble_rebuild"),
            (28, "split_conversation_store"),
            (29, "backfill_claude_account"),
        ]
    )

    def _load_cctally():
        from importlib.machinery import SourceFileLoader
        loader = SourceFileLoader("cctally", str(bin_dir / "cctally"))
        spec = ilu.spec_from_loader("cctally", loader)
        mod = ilu.module_from_spec(spec)
        sys.modules["cctally"] = mod
        loader.exec_module(mod)
        _own_script_thread()
        return mod, sys.modules["_cctally_db"]

    def _build_pre(path: Path) -> None:
        if path.exists():
            path.unlink()
        register_fixture_db(path)
        _load_cctally()
        db = sys.modules["_cctally_db"]
        conn = sqlite3.connect(path)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            db._apply_cache_schema(conn)
            conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(name TEXT PRIMARY KEY, applied_at_utc TEXT NOT NULL)"
            )
            for name in _PRIOR_CHAIN:
                conn.execute(
                    "INSERT INTO schema_migrations(name, applied_at_utc) "
                    "VALUES (?, ?)",
                    (name, "2026-07-15T12:00:00Z"),
                )
            # A prior clean walk left the marker behind.
            conn.execute(
                "INSERT INTO cache_meta(key, value) VALUES(?, ?)",
                ("claude_ingest_walk_complete", "2026-07-15T12:00:00Z"),
            )
            # Two tracked files with advanced cursors — the walk lever the
            # handler must reset so `size == prev_size` stops short-circuiting.
            # `/p/c.jsonl` is the never-ingested control: `size_bytes = 0` is
            # the "holds no session_entries" bit both orphan gates read, so the
            # handler must leave it at 0 rather than promoting it to the
            # invalidation sentinel.
            conn.executemany(
                "INSERT INTO session_files "
                "(path, size_bytes, mtime_ns, last_byte_offset, last_ingested_at) "
                "VALUES (?,?,?,?,?)",
                [("/p/a.jsonl", 4096, 0, 4096, "2026-07-01T10:05:00Z"),
                 ("/p/b.jsonl", 8192, 0, 8192, "2026-07-01T10:06:00Z"),
                 ("/p/c.jsonl", 0, 0, 0, "2026-07-01T10:07:00Z")],
            )
            # Pre-#195 cost rows: the split columns exist but are NULL.
            conn.executemany(
                "INSERT INTO session_entries "
                "(source_path, line_offset, timestamp_utc, model, "
                " input_tokens, output_tokens, cache_create_tokens, cache_read_tokens) "
                "VALUES (?,?,?,?,?,?,?,?)",
                [("/p/a.jsonl", 0, "2026-07-01T10:00:00Z", "claude-opus-5",
                  10, 20, 1000, 5),
                 ("/p/b.jsonl", 0, "2026-07-01T10:01:00Z", "claude-opus-5",
                  11, 21, 2000, 6)],
            )
            conn.commit()
        finally:
            conn.close()

    def _build_post(src: Path, dst: Path) -> None:
        if dst.exists():
            dst.unlink()
        import shutil
        shutil.copy(src, dst)
        register_fixture_db(dst)
        _load_cctally()
        db = sys.modules["_cctally_db"]
        handler = None
        for m in db._CACHE_MIGRATIONS:
            if m.name == "030_session_entries_cache_creation_split":
                handler = m.handler
                break
        if handler is None:
            raise SystemExit("030_session_entries_cache_creation_split not registered")
        conn = sqlite3.connect(dst)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            handler(conn)
            conn.execute(
                "INSERT OR IGNORE INTO schema_migrations(name, applied_at_utc) "
                "VALUES (?, ?)",
                ("030_session_entries_cache_creation_split", "2026-07-15T12:00:00Z"),
            )
            conn.commit()
        finally:
            conn.close()

    _build_pre(pre)
    _build_post(pre, post)


_CACHE_031_TABLES = ("codex_file_incarnations", "codex_file_accounts")

# The cache-migration chain a pre-032 install carries, shared by the 032
# golden builder. Kept module-level because 032's `pre.sqlite` must sit at
# the 031 head, one entry further along than every earlier builder's chain.
_PRIOR_CHAIN_THROUGH_031 = tuple(
    f"{n:03d}_{s}" for n, s in [
        (1, "dedup_highest_wins"),
        (2, "conversation_messages_backfill"),
        (3, "conversation_reingest_tool_ids"),
        (4, "conversation_reingest_subagent_kind"),
        (5, "conversation_reingest_meta"),
        (6, "conversation_reingest_source_tool_use_id"),
        (7, "conversation_reingest_enrichment"),
        (8, "session_entries_speed_backfill"),
        (9, "conversation_media_reingest"),
        (10, "conversation_search_split"),
        (11, "conversation_promote_command_args"),
        (12, "create_conversation_ai_titles"),
        (13, "create_conversation_sessions"),
        (14, "conversation_queued_prompt_reingest"),
        (15, "conversation_sessions_filter_columns"),
        (16, "drop_search_aux"),
        (17, "arm_nested_agent_reingest"),
        (18, "create_conversation_title_fts"),
        (19, "create_conversation_file_touches"),
        (20, "session_entries_physical_unique"),
        (21, "index_conversation_messages_cwd"),
        (22, "index_conversation_messages_model"),
        (23, "conversation_sessions_enrichment_columns"),
        (24, "codex_fused_ingest_rebuild"),
        (25, "codex_conversation_normalization"),
        (26, "codex_conversation_key_backfill"),
        (27, "codex_fork_preamble_rebuild"),
        (28, "split_conversation_store"),
        (29, "backfill_claude_account"),
        (30, "session_entries_cache_creation_split"),
        (31, "codex_file_account_map"),
    ]
)


def build_per_migration_031_codex_file_account_map(scenario_dir: Path) -> None:
    """Per-migration goldens for cache migration ``031_codex_file_account_map``
    (#416 spec §3.2/§3.3).

    Emits two cache.db files:
      * ``pre.sqlite``  — a genuine existing install at the 030 head: the full
        production cache schema with ``schema_migrations`` carrying cache
        001-030, then the two #416 tables DROPPED, which is exactly the shape a
        pre-#416 install has on disk (its ``user_version`` already matched the
        registry head, so ``_apply_cache_schema`` was being skipped entirely on
        every steady-state open — that version gate is the whole reason this
        migration exists).
      * ``post.sqlite`` — after running the production 031 handler: both tables
        exist and are EMPTY. There is deliberately no backfill (spec D1:
        history that was never durably stamped becomes ``unattributed``;
        nothing is inferred). The dispatcher central-stamps the 031 marker
        (#140).

    Every value is fixed (no machine state) so a regen is byte-idempotent
    (#197). Loaded by
    ``tests/test_cache_migration_031_per_migration_goldens.py``.
    """
    import importlib.util as ilu

    scenario_dir.mkdir(parents=True, exist_ok=True)
    pre = scenario_dir / "pre.sqlite"
    post = scenario_dir / "post.sqlite"
    bin_dir = Path(__file__).resolve().parent

    _PRIOR_CHAIN = tuple(
        f"{n:03d}_{s}" for n, s in [
            (1, "dedup_highest_wins"),
            (2, "conversation_messages_backfill"),
            (3, "conversation_reingest_tool_ids"),
            (4, "conversation_reingest_subagent_kind"),
            (5, "conversation_reingest_meta"),
            (6, "conversation_reingest_source_tool_use_id"),
            (7, "conversation_reingest_enrichment"),
            (8, "session_entries_speed_backfill"),
            (9, "conversation_media_reingest"),
            (10, "conversation_search_split"),
            (11, "conversation_promote_command_args"),
            (12, "create_conversation_ai_titles"),
            (13, "create_conversation_sessions"),
            (14, "conversation_queued_prompt_reingest"),
            (15, "conversation_sessions_filter_columns"),
            (16, "drop_search_aux"),
            (17, "arm_nested_agent_reingest"),
            (18, "create_conversation_title_fts"),
            (19, "create_conversation_file_touches"),
            (20, "session_entries_physical_unique"),
            (21, "index_conversation_messages_cwd"),
            (22, "index_conversation_messages_model"),
            (23, "conversation_sessions_enrichment_columns"),
            (24, "codex_fused_ingest_rebuild"),
            (25, "codex_conversation_normalization"),
            (26, "codex_conversation_key_backfill"),
            (27, "codex_fork_preamble_rebuild"),
            (28, "split_conversation_store"),
            (29, "backfill_claude_account"),
            (30, "session_entries_cache_creation_split"),
        ]
    )

    def _load_cctally():
        from importlib.machinery import SourceFileLoader
        loader = SourceFileLoader("cctally", str(bin_dir / "cctally"))
        spec = ilu.spec_from_loader("cctally", loader)
        mod = ilu.module_from_spec(spec)
        sys.modules["cctally"] = mod
        loader.exec_module(mod)
        _own_script_thread()
        return mod, sys.modules["_cctally_db"]

    def _build_pre(path: Path) -> None:
        if path.exists():
            path.unlink()
        register_fixture_db(path)
        _load_cctally()
        db = sys.modules["_cctally_db"]
        conn = sqlite3.connect(path)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            db._apply_cache_schema(conn)
            conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(name TEXT PRIMARY KEY, applied_at_utc TEXT NOT NULL)"
            )
            for name in _PRIOR_CHAIN:
                conn.execute(
                    "INSERT INTO schema_migrations(name, applied_at_utc) "
                    "VALUES (?, ?)",
                    (name, "2026-07-15T12:00:00Z"),
                )
            # Reproduce the real pre-#416 on-disk shape: an install already at
            # the 030 head never re-ran _apply_cache_schema, so it does not
            # carry the attribution map.
            for table in _CACHE_031_TABLES:
                conn.execute(f"DROP TABLE IF EXISTS {table}")
            conn.commit()
        finally:
            conn.close()

    def _build_post(src: Path, dst: Path) -> None:
        if dst.exists():
            dst.unlink()
        import shutil
        shutil.copy(src, dst)
        register_fixture_db(dst)
        _load_cctally()
        db = sys.modules["_cctally_db"]
        handler = None
        for m in db._CACHE_MIGRATIONS:
            if m.name == "031_codex_file_account_map":
                handler = m.handler
                break
        if handler is None:
            raise SystemExit("031_codex_file_account_map not registered")
        conn = sqlite3.connect(dst)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            handler(conn)
            conn.execute(
                "INSERT OR IGNORE INTO schema_migrations(name, applied_at_utc) "
                "VALUES (?, ?)",
                ("031_codex_file_account_map", "2026-07-15T12:00:00Z"),
            )
            conn.commit()
        finally:
            conn.close()

    _build_pre(pre)
    _build_post(pre, post)


_CACHE_032_QUOTA_ROWS = (
    # (source_path, line_offset, resets_at_utc, window_minutes)
    # One jitter CLUSTER (three spellings of one physical weekly reset, plus the
    # stray 10081 length) and one genuinely later week, so the golden exercises
    # both the join and the establish branch. Byte offsets are the walk order
    # the backfill reproduces.
    ("/roots/rk/sessions/a.jsonl", 10, "2026-08-01T19:19:03Z", 10080),
    ("/roots/rk/sessions/a.jsonl", 20, "2026-08-01T19:19:06Z", 10080),
    ("/roots/rk/sessions/a.jsonl", 30, "2026-08-01T19:19:04Z", 10081),
    ("/roots/rk/sessions/b.jsonl", 10, "2026-08-08T19:19:00Z", 10080),
)


def build_per_migration_032_codex_canonical_reset_anchor(scenario_dir: Path) -> None:
    """Per-migration goldens for cache migration
    ``032_codex_canonical_reset_anchor`` (#416 spec §4.1/§4.2).

    Emits two cache.db files:
      * ``pre.sqlite``  — an install at the 031 head carrying four Codex quota
        observations and NO ``canonical_resets_at_utc`` column, which is exactly
        the pre-#416-slice-2 on-disk shape (the version gate meant
        ``_apply_cache_schema`` was skipped entirely on a steady-state open, so
        the column add never ran).
      * ``post.sqlite`` — after running the production 032 handler: the column
        exists and every row carries its cluster's anchor. Three rows form one
        jitter cluster (including the stray ``10081`` weekly length, which shares
        the cluster) and collapse onto ``…19:19:03Z``; the genuinely later week
        anchors itself.

    Every value is fixed (no machine state) so a regen is byte-idempotent
    (#197). Loaded by
    ``tests/test_cache_migration_032_per_migration_goldens.py``.
    """
    import importlib.util as ilu

    scenario_dir.mkdir(parents=True, exist_ok=True)
    pre = scenario_dir / "pre.sqlite"
    post = scenario_dir / "post.sqlite"
    bin_dir = Path(__file__).resolve().parent

    def _load_cctally():
        from importlib.machinery import SourceFileLoader
        loader = SourceFileLoader("cctally", str(bin_dir / "cctally"))
        spec = ilu.spec_from_loader("cctally", loader)
        mod = ilu.module_from_spec(spec)
        sys.modules["cctally"] = mod
        loader.exec_module(mod)
        _own_script_thread()
        return mod, sys.modules["_cctally_db"]

    def _build_pre(path: Path) -> None:
        if path.exists():
            path.unlink()
        register_fixture_db(path)
        _load_cctally()
        db = sys.modules["_cctally_db"]
        jsonl = sys.modules["_lib_jsonl"]
        conn = sqlite3.connect(path)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            db._apply_cache_schema(conn)
            conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(name TEXT PRIMARY KEY, applied_at_utc TEXT NOT NULL)"
            )
            for name in _PRIOR_CHAIN_THROUGH_031:
                conn.execute(
                    "INSERT INTO schema_migrations(name, applied_at_utc) "
                    "VALUES (?, ?)",
                    (name, "2026-07-15T12:00:00Z"),
                )
            for source_path, offset, resets, minutes in _CACHE_032_QUOTA_ROWS:
                conn.execute(
                    "INSERT INTO quota_window_snapshots "
                    "(source, source_root_key, source_path, line_offset, "
                    " captured_at_utc, observed_slot, logical_limit_key, "
                    " limit_id, limit_name, window_minutes, used_percent, "
                    " resets_at_utc, plan_type, individual_limit_json, "
                    " reached_type, observed_model, account_key) "
                    "VALUES ('codex','rk',?,?, '2026-07-28T00:00:00Z',"
                    " 'primary',?, 'codex', NULL, ?, 10.0, ?, NULL, NULL,"
                    " NULL, NULL, NULL)",
                    (source_path, offset,
                     jsonl._codex_logical_limit_key(
                         "rk", "codex", "primary", minutes, None),
                     minutes, resets),
                )
            # Reproduce the real pre-slice-2 on-disk shape: an install already at
            # the 031 head never re-ran _apply_cache_schema, so it does not carry
            # the anchor column. SQLite has no DROP COLUMN before 3.35 and the
            # table has a UNIQUE index, so rebuild it explicitly.
            conn.executescript(
                """
                CREATE TABLE quota_window_snapshots_pre032 (
                    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
                    source                TEXT NOT NULL
                        CHECK(source IN ('claude','codex')),
                    source_root_key       TEXT,
                    source_path           TEXT NOT NULL,
                    line_offset           INTEGER NOT NULL,
                    captured_at_utc       TEXT NOT NULL,
                    observed_slot         TEXT,
                    logical_limit_key     TEXT NOT NULL,
                    limit_id              TEXT,
                    limit_name            TEXT,
                    window_minutes        INTEGER NOT NULL
                        CHECK(window_minutes > 0),
                    used_percent          REAL NOT NULL
                        CHECK(used_percent >= 0 AND used_percent <= 100),
                    resets_at_utc         TEXT NOT NULL,
                    plan_type             TEXT,
                    individual_limit_json TEXT,
                    reached_type          TEXT,
                    observed_model        TEXT,
                    UNIQUE(source, source_path, line_offset, logical_limit_key),
                    CHECK(source != 'codex' OR source_root_key IS NOT NULL)
                );
                INSERT INTO quota_window_snapshots_pre032
                  SELECT id, source, source_root_key, source_path, line_offset,
                         captured_at_utc, observed_slot, logical_limit_key,
                         limit_id, limit_name, window_minutes, used_percent,
                         resets_at_utc, plan_type, individual_limit_json,
                         reached_type, observed_model
                    FROM quota_window_snapshots;
                DROP TABLE quota_window_snapshots;
                ALTER TABLE quota_window_snapshots_pre032
                  RENAME TO quota_window_snapshots;
                CREATE INDEX IF NOT EXISTS idx_quota_window_source_root
                    ON quota_window_snapshots(source_root_key);
                CREATE INDEX IF NOT EXISTS idx_quota_window_captured_at
                    ON quota_window_snapshots(captured_at_utc);
                """
            )
            conn.commit()
        finally:
            conn.close()

    def _build_post(src: Path, dst: Path) -> None:
        if dst.exists():
            dst.unlink()
        import shutil
        shutil.copy(src, dst)
        register_fixture_db(dst)
        _load_cctally()
        db = sys.modules["_cctally_db"]
        conn = sqlite3.connect(dst)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            # The column add lives in _apply_cache_schema (the idempotent-guard
            # pattern for a plain column); 032 owns only the backfill. The
            # dispatcher runs the schema apply first, so the golden does too.
            db._apply_cache_schema(conn)
            handler = None
            for m in db._CACHE_MIGRATIONS:
                if m.name == "032_codex_canonical_reset_anchor":
                    handler = m.handler
                    break
            if handler is None:
                raise SystemExit("032_codex_canonical_reset_anchor not registered")
            handler(conn)
            conn.execute(
                "INSERT OR IGNORE INTO schema_migrations(name, applied_at_utc) "
                "VALUES (?, ?)",
                ("032_codex_canonical_reset_anchor", "2026-07-15T12:00:00Z"),
            )
            conn.commit()
        finally:
            conn.close()

    _build_pre(pre)
    _build_post(pre, post)


_CACHE_033_QUOTA_ROWS = (
    # One tolerance-connected chain. Migration 032's established-anchor lookup
    # left the 19:20 endpoint split even though the 19:10 bridge is within 600s
    # of both endpoints.
    (
        "/roots/rk/sessions/a.jsonl", 10, "2026-08-01T19:00:00Z",
        "2026-08-01T19:00:00Z",
    ),
    (
        "/roots/rk/sessions/a.jsonl", 20, "2026-08-01T19:20:00Z",
        "2026-08-01T19:20:00Z",
    ),
    (
        "/roots/rk/sessions/a.jsonl", 30, "2026-08-01T19:10:00Z",
        "2026-08-01T19:00:00Z",
    ),
)


def build_per_migration_033_codex_reset_anchor_component_closure(
    scenario_dir: Path,
) -> None:
    """Per-migration goldens for the #425 chain-closure repair."""
    import importlib.util as ilu

    scenario_dir.mkdir(parents=True, exist_ok=True)
    pre = scenario_dir / "pre.sqlite"
    post = scenario_dir / "post.sqlite"
    bin_dir = Path(__file__).resolve().parent
    migration = "033_codex_reset_anchor_component_closure"

    def _load_cctally():
        from importlib.machinery import SourceFileLoader
        loader = SourceFileLoader("cctally", str(bin_dir / "cctally"))
        spec = ilu.spec_from_loader("cctally", loader)
        mod = ilu.module_from_spec(spec)
        sys.modules["cctally"] = mod
        loader.exec_module(mod)
        _own_script_thread()
        return mod, sys.modules["_cctally_db"]

    def _build_pre(path: Path) -> None:
        if path.exists():
            path.unlink()
        register_fixture_db(path)
        _load_cctally()
        db = sys.modules["_cctally_db"]
        jsonl = sys.modules["_lib_jsonl"]
        conn = sqlite3.connect(path)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            db._apply_cache_schema(conn)
            conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(name TEXT PRIMARY KEY, applied_at_utc TEXT NOT NULL)"
            )
            for name in (*_PRIOR_CHAIN_THROUGH_031,
                         "032_codex_canonical_reset_anchor"):
                conn.execute(
                    "INSERT INTO schema_migrations(name, applied_at_utc) "
                    "VALUES (?, ?)",
                    (name, "2026-07-29T12:00:00Z"),
                )
            key = jsonl._codex_logical_limit_key(
                "rk", "codex", "primary", 10080, None)
            for source_path, offset, raw, canonical in _CACHE_033_QUOTA_ROWS:
                conn.execute(
                    "INSERT INTO quota_window_snapshots "
                    "(source, source_root_key, source_path, line_offset, "
                    " captured_at_utc, observed_slot, logical_limit_key, "
                    " limit_id, limit_name, window_minutes, used_percent, "
                    " resets_at_utc, plan_type, individual_limit_json, "
                    " reached_type, observed_model, account_key, "
                    " canonical_resets_at_utc) "
                    "VALUES ('codex','rk',?,?, '2026-07-29T00:00:00Z', "
                    "'primary',?, 'codex', NULL, 10080, 10.0, ?, NULL, NULL, "
                    "NULL, NULL, NULL, ?)",
                    (source_path, offset, key, raw, canonical),
                )
            conn.execute("PRAGMA user_version=32")
            conn.commit()
        finally:
            conn.close()

    def _build_post(src: Path, dst: Path) -> None:
        if dst.exists():
            dst.unlink()
        import shutil
        shutil.copy(src, dst)
        register_fixture_db(dst)
        _load_cctally()
        db = sys.modules["_cctally_db"]
        conn = sqlite3.connect(dst)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            handler = next(
                (item.handler for item in db._CACHE_MIGRATIONS
                 if item.name == migration),
                None,
            )
            if handler is None:
                raise SystemExit(f"{migration} not registered")
            handler(conn)
            conn.execute(
                "INSERT INTO schema_migrations(name, applied_at_utc) "
                "VALUES (?, ?)",
                (migration, "2026-07-29T12:00:00Z"),
            )
            conn.execute("PRAGMA user_version=33")
            conn.commit()
        finally:
            conn.close()

    _build_pre(pre)
    _build_post(pre, post)


_CACHE_034_ROOT = "rk"
_CACHE_034_AMBIGUOUS_ROOT = "rk2"
_CACHE_034_ACCOUNT_A = "a" * 32
_CACHE_034_ACCOUNT_B = "b" * 32
# The live-store cycle the defect was reproduced against, transposed onto the
# fixture's synthetic root. Nominal start is 2026-07-29T04:35:06Z.
_CACHE_034_RESET = "2026-08-05T04:35:06Z"
_CACHE_034_ENTRIES = (
    # (source_path, offset, timestamp, account_key, expectation)
    ("/roots/rk/sessions/a.jsonl", 10, "2026-07-29T05:29:52.095000+00:00",
     None, _CACHE_034_ROOT),
    ("/roots/rk/sessions/a.jsonl", 20, "2026-08-01T00:00:00+00:00",
     "", _CACHE_034_ROOT),
    # Before the nominal window opened — no window covers it.
    ("/roots/rk/sessions/a.jsonl", 30, "2026-07-28T00:00:00+00:00",
     None, _CACHE_034_ROOT),
    # Already identified: never re-stamped, even though it sits in range.
    ("/roots/rk/sessions/a.jsonl", 40, "2026-07-30T00:00:00+00:00",
     _CACHE_034_ACCOUNT_B, _CACHE_034_ROOT),
    # A second root whose window names TWO accounts: ambiguity is never guessed.
    ("/roots/rk2/sessions/c.jsonl", 10, "2026-07-30T00:00:00+00:00",
     None, _CACHE_034_AMBIGUOUS_ROOT),
)


def build_per_migration_034_codex_window_spend_adoption(
    scenario_dir: Path,
) -> None:
    """Per-migration goldens for the window-scoped spend adoption repair.

    ``pre.sqlite`` is a 033-head install whose weekly window names exactly one
    account while the accounting rows inside it carry no attribution at all —
    the shape the live store was in when the milestone ladder rendered ``$0.00``.
    ``post.sqlite`` is that database after the production handler: the two
    unattributed in-range rows carry the window's account, the out-of-range row
    and the ambiguous root's row are untouched, and the already-identified row
    keeps its own account.
    """
    import importlib.util as ilu

    scenario_dir.mkdir(parents=True, exist_ok=True)
    pre = scenario_dir / "pre.sqlite"
    post = scenario_dir / "post.sqlite"
    bin_dir = Path(__file__).resolve().parent
    migration = "034_codex_window_spend_adoption"

    def _load_cctally():
        from importlib.machinery import SourceFileLoader
        loader = SourceFileLoader("cctally", str(bin_dir / "cctally"))
        spec = ilu.spec_from_loader("cctally", loader)
        mod = ilu.module_from_spec(spec)
        sys.modules["cctally"] = mod
        loader.exec_module(mod)
        _own_script_thread()
        return mod, sys.modules["_cctally_db"]

    def _snapshot(conn, *, root, key, source_path, offset, captured,
                  account_key):
        conn.execute(
            "INSERT INTO quota_window_snapshots "
            "(source, source_root_key, source_path, line_offset, "
            " captured_at_utc, observed_slot, logical_limit_key, limit_id, "
            " limit_name, window_minutes, used_percent, resets_at_utc, "
            " plan_type, individual_limit_json, reached_type, observed_model, "
            " account_key, canonical_resets_at_utc) "
            "VALUES ('codex',?,?,?,?,'primary',?,'codex','7-day limit',10080,"
            " 1.0,?,NULL,NULL,NULL,NULL,?,?)",
            (root, source_path, offset, captured, key, _CACHE_034_RESET,
             account_key, _CACHE_034_RESET),
        )

    def _build_pre(path: Path) -> None:
        if path.exists():
            path.unlink()
        register_fixture_db(path)
        _load_cctally()
        db = sys.modules["_cctally_db"]
        jsonl = sys.modules["_lib_jsonl"]
        conn = sqlite3.connect(path)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            db._apply_cache_schema(conn)
            conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(name TEXT PRIMARY KEY, applied_at_utc TEXT NOT NULL)"
            )
            for name in (*_PRIOR_CHAIN_THROUGH_031,
                         "032_codex_canonical_reset_anchor",
                         "033_codex_reset_anchor_component_closure"):
                conn.execute(
                    "INSERT INTO schema_migrations(name, applied_at_utc) "
                    "VALUES (?, ?)",
                    (name, "2026-07-30T12:00:00Z"),
                )
            _snapshot(
                conn, root=_CACHE_034_ROOT,
                key=jsonl._codex_logical_limit_key(
                    _CACHE_034_ROOT, "codex", "primary", 10080, None),
                source_path="/roots/rk/sessions/a.jsonl", offset=1,
                captured="2026-07-29T04:35:29.396000Z",
                account_key=_CACHE_034_ACCOUNT_A,
            )
            ambiguous_key = jsonl._codex_logical_limit_key(
                _CACHE_034_AMBIGUOUS_ROOT, "codex", "primary", 10080, None)
            for offset, account in ((1, _CACHE_034_ACCOUNT_A),
                                    (2, _CACHE_034_ACCOUNT_B)):
                _snapshot(
                    conn, root=_CACHE_034_AMBIGUOUS_ROOT, key=ambiguous_key,
                    source_path="/roots/rk2/sessions/c.jsonl", offset=offset,
                    captured="2026-07-29T04:35:29.396000Z",
                    account_key=account,
                )
            for source_path, offset, stamp, account, root in _CACHE_034_ENTRIES:
                conn.execute(
                    "INSERT INTO codex_session_entries "
                    "(source_path, line_offset, timestamp_utc, session_id, "
                    " model, input_tokens, cached_input_tokens, output_tokens, "
                    " reasoning_output_tokens, total_tokens, source_root_key, "
                    " conversation_key, account_key) "
                    "VALUES (?,?,?,'session','gpt-5',1000,0,0,0,1000,?,NULL,?)",
                    (source_path, offset, stamp, root, account),
                )
            conn.execute("PRAGMA user_version=33")
            conn.commit()
        finally:
            conn.close()

    def _build_post(src: Path, dst: Path) -> None:
        if dst.exists():
            dst.unlink()
        import shutil
        shutil.copy(src, dst)
        register_fixture_db(dst)
        _load_cctally()
        db = sys.modules["_cctally_db"]
        conn = sqlite3.connect(dst)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            handler = next(
                (item.handler for item in db._CACHE_MIGRATIONS
                 if item.name == migration),
                None,
            )
            if handler is None:
                raise SystemExit(f"{migration} not registered")
            handler(conn)
            conn.execute(
                "INSERT INTO schema_migrations(name, applied_at_utc) "
                "VALUES (?, ?)",
                (migration, "2026-07-30T12:00:00Z"),
            )
            conn.execute("PRAGMA user_version=34")
            conn.commit()
        finally:
            conn.close()
        # The handler takes the Codex provider flock (handler 025 does too),
        # which creates a sibling lock file next to the golden.
        lock = Path(str(dst) + ".codex.lock")
        if lock.exists():
            lock.unlink()

    _build_pre(pre)
    _build_post(pre, post)


def build_per_migration_035_codex_thread_source_inference_replay(
    scenario_dir: Path,
) -> None:
    """Per-migration goldens for the cache-side byte-zero replay arming.

    Spec:
    ``docs/superpowers/specs/2026-07-30-codex-thread-source-inference-design.md``
    §4.3.

    ``pre.sqlite`` is a 034-head install carrying one Codex accounting row and
    its file cursor, with no replay marker. ``post.sqlite`` is that database
    after the handler: the ``codex_replay_from_zero_pending`` marker is present
    and EVERY Codex row family is byte-identical. The handler arms a replay; it
    must never perform one, because clearing here would strand the next ordinary
    sync with an empty ``rebuild_known_identities`` snapshot.
    """
    import importlib.util as ilu

    scenario_dir.mkdir(parents=True, exist_ok=True)
    pre = scenario_dir / "pre.sqlite"
    post = scenario_dir / "post.sqlite"
    bin_dir = Path(__file__).resolve().parent
    migration = "035_codex_thread_source_inference_replay"

    def _load_cctally():
        from importlib.machinery import SourceFileLoader
        loader = SourceFileLoader("cctally", str(bin_dir / "cctally"))
        spec = ilu.spec_from_loader("cctally", loader)
        mod = ilu.module_from_spec(spec)
        sys.modules["cctally"] = mod
        loader.exec_module(mod)
        _own_script_thread()
        return mod, sys.modules["_cctally_db"]

    def _build_pre(path: Path) -> None:
        if path.exists():
            path.unlink()
        register_fixture_db(path)
        _load_cctally()
        db = sys.modules["_cctally_db"]
        conn = sqlite3.connect(path)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            db._apply_cache_schema(conn)
            conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(name TEXT PRIMARY KEY, applied_at_utc TEXT NOT NULL)"
            )
            for name in (*_PRIOR_CHAIN_THROUGH_031,
                         "032_codex_canonical_reset_anchor",
                         "033_codex_reset_anchor_component_closure",
                         "034_codex_window_spend_adoption"):
                conn.execute(
                    "INSERT INTO schema_migrations(name, applied_at_utc) "
                    "VALUES (?, ?)",
                    (name, "2026-07-30T12:00:00Z"),
                )
            conn.execute(
                "INSERT INTO codex_session_entries "
                "(source_path, line_offset, timestamp_utc, session_id, model, "
                " input_tokens, cached_input_tokens, output_tokens, "
                " reasoning_output_tokens, total_tokens, source_root_key, "
                " conversation_key, account_key) "
                "VALUES (?,?,?,'session','gpt-5',1000,0,0,0,1000,?,NULL,NULL)",
                ("/roots/rk/sessions/a.jsonl", 10, "2026-07-29T04:00:00Z",
                 "r" * 32),
            )
            conn.execute(
                "INSERT INTO codex_session_files "
                "(path, size_bytes, mtime_ns, last_byte_offset, "
                " last_ingested_at, source_root_key) VALUES (?,?,?,?,?,?)",
                ("/roots/rk/sessions/a.jsonl", 4096, 1, 4096,
                 "2026-07-29T04:00:00Z", "r" * 32),
            )
            conn.execute("PRAGMA user_version=34")
            conn.commit()
        finally:
            conn.close()

    def _build_post(src: Path, dst: Path) -> None:
        if dst.exists():
            dst.unlink()
        import shutil
        shutil.copy(src, dst)
        register_fixture_db(dst)
        _load_cctally()
        db = sys.modules["_cctally_db"]
        conn = sqlite3.connect(dst)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            handler = next(
                (item.handler for item in db._CACHE_MIGRATIONS
                 if item.name == migration),
                None,
            )
            if handler is None:
                raise SystemExit(f"{migration} not registered")
            handler(conn)
            conn.execute(
                "INSERT INTO schema_migrations(name, applied_at_utc) "
                "VALUES (?, ?)",
                (migration, "2026-07-30T12:00:00Z"),
            )
            conn.execute("PRAGMA user_version=35")
            conn.commit()
        finally:
            conn.close()

    _build_pre(pre)
    _build_post(pre, post)


_PRIOR_CHAIN_THROUGH_035 = (
    *_PRIOR_CHAIN_THROUGH_031,
    "032_codex_canonical_reset_anchor",
    "033_codex_reset_anchor_component_closure",
    "034_codex_window_spend_adoption",
    "035_codex_thread_source_inference_replay",
)

# Fixed stamp for the public-#5 chain, so a regen is byte-idempotent (#197).
_TS_PUBLIC_5 = "2026-07-31T12:00:00Z"

_QWS_IDENTITY_INDEX = "idx_qws_window_ident"


def _load_cctally_for_fixture():
    """Load ``bin/cctally`` and return the ``_cctally_db`` module.

    The public-#5 builders below share this instead of each redefining the
    same six-line loader.
    """
    import importlib.util as ilu
    from importlib.machinery import SourceFileLoader

    bin_dir = Path(__file__).resolve().parent
    loader = SourceFileLoader("cctally", str(bin_dir / "cctally"))
    spec = ilu.spec_from_loader("cctally", loader)
    mod = ilu.module_from_spec(spec)
    sys.modules["cctally"] = mod
    loader.exec_module(mod)
    _own_script_thread()
    return sys.modules["_cctally_db"]


def _cache_handler(db, name: str):
    for migration in db._CACHE_MIGRATIONS:
        if migration.name == name:
            return migration.handler
    raise SystemExit(f"{name} not registered")


def _seed_public5_quota_rows(conn) -> None:
    """Two Codex quota observations of ONE physical window, plus its root.

    Every public-#5 golden needs a non-empty ``quota_window_snapshots``: an
    index over an empty table, a ledger with nothing to record, and a backfill
    with nothing to backfill would all pass vacuously.
    """
    conn.execute(
        "INSERT INTO codex_source_roots "
        "(source_root_key, canonical_root_path, first_seen_utc, last_seen_utc) "
        "VALUES (?,?,?,?)",
        ("r" * 32, "/roots/rk", _TS_PUBLIC_5, _TS_PUBLIC_5),
    )
    rows = [
        (10, "2026-07-31T10:00:00Z", 11.0),
        (20, "2026-07-31T11:00:00Z", 12.0),
    ]
    conn.executemany(
        "INSERT INTO quota_window_snapshots "
        "(source, source_root_key, source_path, line_offset, captured_at_utc, "
        " observed_slot, logical_limit_key, limit_id, limit_name, "
        " window_minutes, used_percent, resets_at_utc, plan_type, "
        " individual_limit_json, reached_type, observed_model, account_key, "
        " canonical_resets_at_utc) "
        "VALUES ('codex',?,?,?,?,'primary','limit-primary','codex',NULL,300,?,"
        "        '2026-07-31T15:00:00Z','pro',NULL,NULL,NULL,NULL,"
        "        '2026-07-31T15:00:00Z')",
        [("r" * 32, "/roots/rk/sessions/a.jsonl", offset, captured, percent)
         for offset, captured, percent in rows],
    )


def build_per_migration_036_codex_quota_window_identity_index(
    scenario_dir: Path,
) -> None:
    """Per-migration goldens for the Codex quota window-identity index.

    ``pre.sqlite`` is a genuine 035-head install with the index DROPPED — the
    shape a pre-#5 install has on disk, because its ``user_version`` already
    matched the registry head and ``_apply_cache_schema`` was therefore skipped
    on every steady-state open. That version gate is the whole reason this
    migration exists. ``post.sqlite`` is that database after the handler: the
    index is present and no row moved.
    """
    scenario_dir.mkdir(parents=True, exist_ok=True)
    pre = scenario_dir / "pre.sqlite"
    post = scenario_dir / "post.sqlite"
    migration = "036_codex_quota_window_identity_index"

    def _build_pre(path: Path) -> None:
        if path.exists():
            path.unlink()
        register_fixture_db(path)
        db = _load_cctally_for_fixture()
        conn = sqlite3.connect(path)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            db._apply_cache_schema(conn)
            conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(name TEXT PRIMARY KEY, applied_at_utc TEXT NOT NULL)"
            )
            for name in _PRIOR_CHAIN_THROUGH_035:
                conn.execute(
                    "INSERT INTO schema_migrations(name, applied_at_utc) "
                    "VALUES (?, ?)",
                    (name, _TS_PUBLIC_5),
                )
            _seed_public5_quota_rows(conn)
            conn.execute(f"DROP INDEX IF EXISTS {_QWS_IDENTITY_INDEX}")
            conn.execute("PRAGMA user_version=35")
            conn.commit()
        finally:
            conn.close()

    def _build_post(src: Path, dst: Path) -> None:
        if dst.exists():
            dst.unlink()
        import shutil
        shutil.copy(src, dst)
        register_fixture_db(dst)
        db = _load_cctally_for_fixture()
        conn = sqlite3.connect(dst)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            _cache_handler(db, migration)(conn)
            conn.execute(
                "INSERT INTO schema_migrations(name, applied_at_utc) "
                "VALUES (?, ?)",
                (migration, _TS_PUBLIC_5),
            )
            conn.execute("PRAGMA user_version=36")
            conn.commit()
        finally:
            conn.close()

    _build_pre(pre)
    _build_post(pre, post)


_QWS_LEDGER_TRIGGERS = (
    "trg_qws_ledger_ins", "trg_qws_ledger_del", "trg_qws_ledger_upd")


def build_per_migration_037_codex_quota_change_ledger(
    scenario_dir: Path,
) -> None:
    """Per-migration goldens for the Codex quota change ledger.

    ``pre.sqlite`` is a genuine 036-head install with the ledger table and all
    three triggers dropped — the shape a pre-#5 install has on disk, because its
    ``user_version`` already matched the head and the version-gated schema apply
    never re-ran. ``post.sqlite`` is that database after the handler: table and
    triggers present, ledger EMPTY (it is a change log, not a snapshot of
    existing state), and no observation touched.
    """
    scenario_dir.mkdir(parents=True, exist_ok=True)
    pre = scenario_dir / "pre.sqlite"
    post = scenario_dir / "post.sqlite"
    migration = "037_codex_quota_change_ledger"

    def _build_pre(path: Path) -> None:
        if path.exists():
            path.unlink()
        register_fixture_db(path)
        db = _load_cctally_for_fixture()
        conn = sqlite3.connect(path)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            db._apply_cache_schema(conn)
            conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(name TEXT PRIMARY KEY, applied_at_utc TEXT NOT NULL)"
            )
            for name in (*_PRIOR_CHAIN_THROUGH_035,
                         "036_codex_quota_window_identity_index"):
                conn.execute(
                    "INSERT INTO schema_migrations(name, applied_at_utc) "
                    "VALUES (?, ?)",
                    (name, _TS_PUBLIC_5),
                )
            # Triggers first: a trigger whose body references a dropped table
            # raises when it next fires, so the seed below has to run with
            # neither present.
            for trigger in _QWS_LEDGER_TRIGGERS:
                conn.execute(f"DROP TRIGGER IF EXISTS {trigger}")
            conn.execute("DROP TABLE IF EXISTS quota_window_change_log")
            _seed_public5_quota_rows(conn)
            conn.execute("PRAGMA user_version=36")
            conn.commit()
        finally:
            conn.close()

    def _build_post(src: Path, dst: Path) -> None:
        if dst.exists():
            dst.unlink()
        import shutil
        shutil.copy(src, dst)
        register_fixture_db(dst)
        db = _load_cctally_for_fixture()
        conn = sqlite3.connect(dst)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            _cache_handler(db, migration)(conn)
            conn.execute(
                "INSERT INTO schema_migrations(name, applied_at_utc) "
                "VALUES (?, ?)",
                (migration, _TS_PUBLIC_5),
            )
            conn.execute("PRAGMA user_version=37")
            conn.commit()
        finally:
            conn.close()

    _build_pre(pre)
    _build_post(pre, post)


_CODEX_ACCOUNTING_TRIGGER_NAMES = (
    "trg_codex_accounting_ins",
    "trg_codex_accounting_del",
    "trg_codex_accounting_upd",
    "trg_codex_accounting_thread_ins",
    "trg_codex_accounting_thread_del",
    "trg_codex_accounting_thread_upd",
    "trg_codex_accounting_file_ins",
    "trg_codex_accounting_file_del",
    "trg_codex_accounting_file_upd",
)


def _drop_codex_accounting_triggers(conn: sqlite3.Connection) -> None:
    """Let historical fixture builders reshape ledger-watched tables."""
    for trigger in _CODEX_ACCOUNTING_TRIGGER_NAMES:
        conn.execute(f"DROP TRIGGER IF EXISTS {trigger}")


def build_per_migration_038_codex_session_files_ingest_complete(
    scenario_dir: Path,
) -> None:
    """Per-migration goldens for ``codex_session_files.ingest_complete``.

    ``pre.sqlite`` is a genuine 037-head install carrying two fully-ingested
    Codex file cursors and NO ``ingest_complete`` column — the shape a pre-#5
    install has on disk, since its ``user_version`` matched the head and the
    version-gated schema apply never re-ran. ``post.sqlite`` is that database
    after the handler: the column exists and BOTH pre-existing rows read 1,
    which is the whole point of the default. A row that read 0 would be a file
    the resumable ingest re-scans from its stored offset for no reason.

    SQLite has no ADD COLUMN inverse, so the pre shape is produced by rebuilding
    the table without the column rather than by dropping it.
    """
    scenario_dir.mkdir(parents=True, exist_ok=True)
    pre = scenario_dir / "pre.sqlite"
    post = scenario_dir / "post.sqlite"
    migration = "038_codex_session_files_ingest_complete"

    def _build_pre(path: Path) -> None:
        if path.exists():
            path.unlink()
        register_fixture_db(path)
        db = _load_cctally_for_fixture()
        conn = sqlite3.connect(path)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            db._apply_cache_schema(conn)
            conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(name TEXT PRIMARY KEY, applied_at_utc TEXT NOT NULL)"
            )
            for name in (*_PRIOR_CHAIN_THROUGH_035,
                         "036_codex_quota_window_identity_index",
                         "037_codex_quota_change_ledger"):
                conn.execute(
                    "INSERT INTO schema_migrations(name, applied_at_utc) "
                    "VALUES (?, ?)",
                    (name, _TS_PUBLIC_5),
                )
            columns = [
                str(row[1]) for row in conn.execute(
                    "PRAGMA table_info(codex_session_files)")
                if str(row[1]) != "ingest_complete"
            ]
            column_list = ", ".join(columns)
            _drop_codex_accounting_triggers(conn)
            conn.execute(
                "CREATE TABLE codex_session_files_pre038 AS "
                f"SELECT {column_list} FROM codex_session_files WHERE 0"
            )
            conn.execute("DROP TABLE codex_session_files")
            conn.execute(
                "ALTER TABLE codex_session_files_pre038 "
                "RENAME TO codex_session_files"
            )
            db._apply_codex_accounting_change_ledger(conn)
            conn.executemany(
                "INSERT INTO codex_session_files "
                "(path, size_bytes, mtime_ns, last_byte_offset, "
                " last_ingested_at, source_root_key) VALUES (?,?,?,?,?,?)",
                [
                    ("/roots/rk/sessions/a.jsonl", 4096, 1, 4096,
                     _TS_PUBLIC_5, "r" * 32),
                    ("/roots/rk/sessions/b.jsonl", 8192, 2, 8192,
                     _TS_PUBLIC_5, "r" * 32),
                ],
            )
            conn.execute("PRAGMA user_version=37")
            conn.commit()
        finally:
            conn.close()

    def _build_post(src: Path, dst: Path) -> None:
        if dst.exists():
            dst.unlink()
        import shutil
        shutil.copy(src, dst)
        register_fixture_db(dst)
        db = _load_cctally_for_fixture()
        conn = sqlite3.connect(dst)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            _cache_handler(db, migration)(conn)
            conn.execute(
                "INSERT INTO schema_migrations(name, applied_at_utc) "
                "VALUES (?, ?)",
                (migration, _TS_PUBLIC_5),
            )
            conn.execute("PRAGMA user_version=38")
            conn.commit()
        finally:
            conn.close()

    _build_pre(pre)
    _build_post(pre, post)


def build_per_migration_039_codex_quota_observed_model_backfill(
    scenario_dir: Path,
) -> None:
    """Per-migration goldens for the ``observed_model`` backfill.

    ``pre.sqlite`` is a genuine 038-head install whose Codex quota rows carry a
    NULL ``observed_model`` — the state a row written before that column existed
    is in — alongside the accounting rows the read-time fallback resolved
    against. The three quota rows cover the three outcomes: resolved from the
    nearest preceding entry, left NULL because nothing precedes it, and left
    alone because it already carries a stamp.

    ``post.sqlite`` is that database after the handler. Its ledger is NOT empty:
    the backfill's own DML is recorded by the triggers, which is the change
    ledger working as designed — migration 028 rewrote this same column and
    announced nothing.
    """
    scenario_dir.mkdir(parents=True, exist_ok=True)
    pre = scenario_dir / "pre.sqlite"
    post = scenario_dir / "post.sqlite"
    migration = "039_codex_quota_observed_model_backfill"
    rollout = "/roots/rk/sessions/a.jsonl"

    def _build_pre(path: Path) -> None:
        if path.exists():
            path.unlink()
        register_fixture_db(path)
        db = _load_cctally_for_fixture()
        conn = sqlite3.connect(path)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            db._apply_cache_schema(conn)
            conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(name TEXT PRIMARY KEY, applied_at_utc TEXT NOT NULL)"
            )
            for name in (*_PRIOR_CHAIN_THROUGH_035,
                         "036_codex_quota_window_identity_index",
                         "037_codex_quota_change_ledger",
                         "038_codex_session_files_ingest_complete"):
                conn.execute(
                    "INSERT INTO schema_migrations(name, applied_at_utc) "
                    "VALUES (?, ?)",
                    (name, _TS_PUBLIC_5),
                )
            conn.execute(
                "INSERT INTO codex_source_roots "
                "(source_root_key, canonical_root_path, first_seen_utc, "
                " last_seen_utc) VALUES (?,?,?,?)",
                ("r" * 32, "/roots/rk", _TS_PUBLIC_5, _TS_PUBLIC_5),
            )
            conn.execute(
                "INSERT INTO codex_session_entries "
                "(source_path, line_offset, timestamp_utc, session_id, model, "
                " input_tokens, cached_input_tokens, output_tokens, "
                " reasoning_output_tokens, total_tokens, source_root_key) "
                "VALUES (?,?,?,'sess','gpt-5.3-codex-spark',1,0,1,0,1,?)",
                (rollout, 20, "2026-07-31T09:00:00Z", "r" * 32),
            )
            rows = [
                # before any accounting context -> stays NULL
                (10, None),
                # after the Spark entry -> resolves to it
                (30, None),
                # already stamped -> untouched
                (40, "gpt-5"),
            ]
            conn.executemany(
                "INSERT INTO quota_window_snapshots "
                "(source, source_root_key, source_path, line_offset, "
                " captured_at_utc, observed_slot, logical_limit_key, limit_id, "
                " limit_name, window_minutes, used_percent, resets_at_utc, "
                " plan_type, individual_limit_json, reached_type, "
                " observed_model, account_key, canonical_resets_at_utc) "
                "VALUES ('codex',?,?,?,'2026-07-31T10:00:00Z','primary',"
                "        'limit-primary','codex',NULL,300,11.0,"
                "        '2026-07-31T15:00:00Z','pro',NULL,NULL,?,NULL,"
                "        '2026-07-31T15:00:00Z')",
                [("r" * 32, rollout, offset, model) for offset, model in rows],
            )
            # The ledger only exists to record what happens NEXT; the seed above
            # is fixture setup, not a mutation the projector should chase.
            conn.execute("DELETE FROM quota_window_change_log")
            conn.execute(
                "DELETE FROM sqlite_sequence WHERE name='quota_window_change_log'")
            conn.execute("PRAGMA user_version=38")
            conn.commit()
        finally:
            conn.close()

    def _build_post(src: Path, dst: Path) -> None:
        if dst.exists():
            dst.unlink()
        import shutil
        shutil.copy(src, dst)
        register_fixture_db(dst)
        db = _load_cctally_for_fixture()
        conn = sqlite3.connect(dst)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            _cache_handler(db, migration)(conn)
            conn.execute(
                "INSERT INTO schema_migrations(name, applied_at_utc) "
                "VALUES (?, ?)",
                (migration, _TS_PUBLIC_5),
            )
            conn.execute("PRAGMA user_version=39")
            conn.commit()
        finally:
            conn.close()

    _build_pre(pre)
    _build_post(pre, post)


def build_per_migration_040_codex_quota_physical_group_index(
    scenario_dir: Path,
) -> None:
    """Per-migration goldens for the physical-group seek index.

    ``pre.sqlite`` is a genuine 039-head install still carrying 036's
    ``idx_qws_window_ident`` and no expression index — the shape an install
    upgraded through the earlier public-#5 chain has on disk. ``post.sqlite`` is
    that database after the handler: ``idx_qws_physical_group`` present,
    ``idx_qws_window_ident`` gone, and every observation untouched.

    The seeded rows deliberately share one identity across two windows, so the
    golden shows the index being built over rows whose only distinguishing
    member is the canonical reset — the member the replaced index could not
    seek.
    """
    scenario_dir.mkdir(parents=True, exist_ok=True)
    pre = scenario_dir / "pre.sqlite"
    post = scenario_dir / "post.sqlite"
    migration = "040_codex_quota_physical_group_index"

    def _build_pre(path: Path) -> None:
        if path.exists():
            path.unlink()
        register_fixture_db(path)
        db = _load_cctally_for_fixture()
        conn = sqlite3.connect(path)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            db._apply_cache_schema(conn)
            conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(name TEXT PRIMARY KEY, applied_at_utc TEXT NOT NULL)"
            )
            for name in (*_PRIOR_CHAIN_THROUGH_035,
                         "036_codex_quota_window_identity_index",
                         "037_codex_quota_change_ledger",
                         "038_codex_session_files_ingest_complete",
                         "039_codex_quota_observed_model_backfill"):
                conn.execute(
                    "INSERT INTO schema_migrations(name, applied_at_utc) "
                    "VALUES (?, ?)",
                    (name, _TS_PUBLIC_5),
                )
            _seed_public5_quota_rows(conn)
            # The pre-040 shape: 036's index present, the expression index the
            # schema apply now also writes removed again.
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_qws_window_ident "
                "ON quota_window_snapshots("
                "  source, source_root_key, logical_limit_key, observed_slot,"
                "  window_minutes, resets_at_utc, canonical_resets_at_utc,"
                "  captured_at_utc, used_percent, id)"
            )
            conn.execute("DROP INDEX IF EXISTS idx_qws_physical_group")
            # Fixture setup is not a mutation the projector should chase.
            conn.execute("DELETE FROM quota_window_change_log")
            conn.execute(
                "DELETE FROM sqlite_sequence "
                "WHERE name='quota_window_change_log'")
            conn.execute("PRAGMA user_version=39")
            conn.commit()
        finally:
            conn.close()

    def _build_post(src: Path, dst: Path) -> None:
        if dst.exists():
            dst.unlink()
        import shutil
        shutil.copy(src, dst)
        register_fixture_db(dst)
        db = _load_cctally_for_fixture()
        conn = sqlite3.connect(dst)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            _cache_handler(db, migration)(conn)
            conn.execute(
                "INSERT INTO schema_migrations(name, applied_at_utc) "
                "VALUES (?, ?)",
                (migration, _TS_PUBLIC_5),
            )
            conn.execute("PRAGMA user_version=40")
            conn.commit()
        finally:
            conn.close()

    _build_pre(pre)
    _build_post(pre, post)


def build_per_migration_041_codex_quota_unresolved_model_index(
    scenario_dir: Path,
) -> None:
    """Per-migration goldens for the unresolved-model partial index.

    ``pre.sqlite`` is a genuine 040-head install with the index removed again —
    the shape an install upgraded through the earlier public-#5 chain has on
    disk. ``post.sqlite`` is that database after the handler:
    ``idx_qws_unresolved_model`` present and every observation untouched.

    The seeded rows all carry a resolved ``observed_model``, so the golden also
    shows the index body being EMPTY on a healthy store — which is the whole
    point of it: the scan it replaces was paying 212K rows of work to find
    nothing.
    """
    scenario_dir.mkdir(parents=True, exist_ok=True)
    pre = scenario_dir / "pre.sqlite"
    post = scenario_dir / "post.sqlite"
    migration = "041_codex_quota_unresolved_model_index"

    def _build_pre(path: Path) -> None:
        if path.exists():
            path.unlink()
        register_fixture_db(path)
        db = _load_cctally_for_fixture()
        conn = sqlite3.connect(path)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            db._apply_cache_schema(conn)
            conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(name TEXT PRIMARY KEY, applied_at_utc TEXT NOT NULL)"
            )
            for name in (*_PRIOR_CHAIN_THROUGH_035,
                         "036_codex_quota_window_identity_index",
                         "037_codex_quota_change_ledger",
                         "038_codex_session_files_ingest_complete",
                         "039_codex_quota_observed_model_backfill",
                         "040_codex_quota_physical_group_index"):
                conn.execute(
                    "INSERT INTO schema_migrations(name, applied_at_utc) "
                    "VALUES (?, ?)",
                    (name, _TS_PUBLIC_5),
                )
            _seed_public5_quota_rows(conn)
            # One of the two rows is RESOLVED, so the golden shows the partial
            # index covering strictly fewer rows than the table holds. With
            # both unresolved a full-width index would look identical and the
            # partial predicate would be untested.
            conn.execute(
                "UPDATE quota_window_snapshots SET observed_model='gpt-5' "
                " WHERE line_offset=10")
            conn.execute("DELETE FROM quota_window_change_log")
            conn.execute("DROP INDEX IF EXISTS idx_qws_unresolved_model")
            # Fixture setup is not a mutation the projector should chase.
            conn.execute("DELETE FROM quota_window_change_log")
            conn.execute(
                "DELETE FROM sqlite_sequence "
                "WHERE name='quota_window_change_log'")
            conn.execute("PRAGMA user_version=40")
            conn.commit()
        finally:
            conn.close()

    def _build_post(src: Path, dst: Path) -> None:
        if dst.exists():
            dst.unlink()
        import shutil
        shutil.copy(src, dst)
        register_fixture_db(dst)
        db = _load_cctally_for_fixture()
        conn = sqlite3.connect(dst)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            _cache_handler(db, migration)(conn)
            conn.execute(
                "INSERT INTO schema_migrations(name, applied_at_utc) "
                "VALUES (?, ?)",
                (migration, _TS_PUBLIC_5),
            )
            conn.execute("PRAGMA user_version=41")
            conn.commit()
        finally:
            conn.close()

    _build_pre(pre)
    _build_post(pre, post)


_ROOT_PATH_INDEX = "idx_codex_entries_root_path"


def _seed_566_codex_entries(conn) -> None:
    """One Codex root, two rollout files, two accounting rows each.

    An index over an empty table proves nothing, and one file per root would
    not show the population this index exists for: the alias join matches on
    (source_root_key, source_path), and a machine normally has ONE provider
    root, so a root-only search visits every entry row for every file.
    """
    conn.execute(
        "INSERT INTO codex_source_roots "
        "(source_root_key, canonical_root_path, first_seen_utc, last_seen_utc) "
        "VALUES (?,?,?,?)",
        ("r" * 32, "/roots/rk", _TS_PUBLIC_5, _TS_PUBLIC_5),
    )
    rows = [
        ("/roots/rk/sessions/a.jsonl", 10, "2026-07-31T10:00:00Z", "sess-a"),
        ("/roots/rk/sessions/a.jsonl", 20, "2026-07-31T10:05:00Z", "sess-a"),
        ("/roots/rk/sessions/b.jsonl", 10, "2026-07-31T11:00:00Z", "sess-b"),
        ("/roots/rk/sessions/b.jsonl", 20, "2026-07-31T11:05:00Z", "sess-b"),
    ]
    conn.executemany(
        "INSERT INTO codex_session_entries "
        "(source_path, line_offset, timestamp_utc, session_id, model, "
        " input_tokens, cached_input_tokens, output_tokens, "
        " reasoning_output_tokens, total_tokens, source_root_key, "
        " conversation_key) "
        "VALUES (?,?,?,?,'gpt-5',100,0,50,0,150,?,?)",
        [
            (path, offset, ts, session, "r" * 32, f"v1.{session}")
            for path, offset, ts, session in rows
        ],
    )


def build_per_migration_042_codex_entries_root_path_index(
    scenario_dir: Path,
) -> None:
    """Per-migration goldens for the per-file alias join index (#566).

    ``pre.sqlite`` is a genuine 041-head install with the index absent — the
    shape EVERY existing install had on disk, because ``d1f14fad3`` added the
    index to ``_apply_cache_schema`` and a steady-state open skips that path
    outright once ``user_version`` matches the registry head. That version gate
    is the whole reason this migration exists. ``post.sqlite`` is that database
    after the handler: ``idx_codex_entries_root_path`` present and every entry
    row untouched.
    """
    scenario_dir.mkdir(parents=True, exist_ok=True)
    pre = scenario_dir / "pre.sqlite"
    post = scenario_dir / "post.sqlite"
    migration = "042_codex_entries_root_path_index"

    def _build_pre(path: Path) -> None:
        if path.exists():
            path.unlink()
        register_fixture_db(path)
        db = _load_cctally_for_fixture()
        conn = sqlite3.connect(path)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            db._apply_cache_schema(conn)
            conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(name TEXT PRIMARY KEY, applied_at_utc TEXT NOT NULL)"
            )
            for name in (*_PRIOR_CHAIN_THROUGH_035,
                         "036_codex_quota_window_identity_index",
                         "037_codex_quota_change_ledger",
                         "038_codex_session_files_ingest_complete",
                         "039_codex_quota_observed_model_backfill",
                         "040_codex_quota_physical_group_index",
                         "041_codex_quota_unresolved_model_index"):
                conn.execute(
                    "INSERT INTO schema_migrations(name, applied_at_utc) "
                    "VALUES (?, ?)",
                    (name, _TS_PUBLIC_5),
                )
            _seed_566_codex_entries(conn)
            conn.execute(f"DROP INDEX IF EXISTS {_ROOT_PATH_INDEX}")
            conn.execute("PRAGMA user_version=41")
            conn.commit()
        finally:
            conn.close()

    def _build_post(src: Path, dst: Path) -> None:
        if dst.exists():
            dst.unlink()
        import shutil
        shutil.copy(src, dst)
        register_fixture_db(dst)
        db = _load_cctally_for_fixture()
        conn = sqlite3.connect(dst)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            _cache_handler(db, migration)(conn)
            conn.execute(
                "INSERT INTO schema_migrations(name, applied_at_utc) "
                "VALUES (?, ?)",
                (migration, _TS_PUBLIC_5),
            )
            conn.execute("PRAGMA user_version=42")
            conn.commit()
        finally:
            conn.close()

    _build_pre(pre)
    _build_post(pre, post)


_CACHE_043_TABLE = "codex_window_attributions"


def build_per_migration_043_codex_window_attributions(
    scenario_dir: Path,
) -> None:
    """Per-migration goldens for the #500 operator-attribution index.

    ``pre.sqlite`` is a genuine 042-head install with ``codex_window_attributions``
    ABSENT — the shape every existing install has on disk, because the table
    lives in ``_apply_cache_schema``'s version-gated executescript and a
    steady-state open skips that pass outright once ``user_version`` matches the
    registry head. That version gate is the whole reason this migration exists.

    ``post.sqlite`` is that database after the production handler: the table and
    its index exist and are EMPTY, and every seeded Codex accounting row is
    untouched. Empty is correct here for the same reason migration 031's map
    starts empty — the journal is the only source, and nothing is inferred. The
    replay itself is pinned by
    ``tests/test_codex_window_attributions_table.py`` against a real seeded
    journal, which a committed fixture cannot carry.

    ``JOURNAL_DIR`` is redirected to an empty scratch directory for the handler
    run. Without that the handler would read the BUILDING MACHINE's real
    journal, which would make the golden depend on the developer's own data and
    could copy real assertions into a committed fixture.
    """
    import tempfile

    scenario_dir.mkdir(parents=True, exist_ok=True)
    pre = scenario_dir / "pre.sqlite"
    post = scenario_dir / "post.sqlite"
    migration = "043_codex_window_attributions"

    def _build_pre(path: Path) -> None:
        if path.exists():
            path.unlink()
        register_fixture_db(path)
        db = _load_cctally_for_fixture()
        conn = sqlite3.connect(path)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            db._apply_cache_schema(conn)
            conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(name TEXT PRIMARY KEY, applied_at_utc TEXT NOT NULL)"
            )
            for name in (*_PRIOR_CHAIN_THROUGH_035,
                         "036_codex_quota_window_identity_index",
                         "037_codex_quota_change_ledger",
                         "038_codex_session_files_ingest_complete",
                         "039_codex_quota_observed_model_backfill",
                         "040_codex_quota_physical_group_index",
                         "041_codex_quota_unresolved_model_index",
                         "042_codex_entries_root_path_index"):
                conn.execute(
                    "INSERT INTO schema_migrations(name, applied_at_utc) "
                    "VALUES (?, ?)",
                    (name, _TS_PUBLIC_5),
                )
            # Non-vacuity: a table addition over an entirely empty cache proves
            # nothing about leaving the rest of the store alone.
            conn.execute(
                "INSERT INTO codex_session_entries "
                "(source_path, line_offset, timestamp_utc, session_id, model, "
                " input_tokens, cached_input_tokens, output_tokens, "
                " reasoning_output_tokens, total_tokens, source_root_key, "
                " conversation_key, account_key) "
                "VALUES (?,?,?,'session','gpt-5',1000,0,0,0,1000,'rk',NULL,NULL)",
                ("/roots/rk/sessions/a.jsonl", 1, "2026-08-01T00:00:00Z"),
            )
            conn.execute(f"DROP TABLE IF EXISTS {_CACHE_043_TABLE}")
            conn.execute("PRAGMA user_version=42")
            conn.commit()
        finally:
            conn.close()

    def _build_post(src: Path, dst: Path) -> None:
        if dst.exists():
            dst.unlink()
        import shutil
        shutil.copy(src, dst)
        register_fixture_db(dst)
        db = _load_cctally_for_fixture()
        core = sys.modules["_cctally_core"]
        conn = sqlite3.connect(dst)
        saved_journal_dir = core.JOURNAL_DIR
        scratch = tempfile.TemporaryDirectory(prefix="cctally-043-journal-")
        try:
            core.JOURNAL_DIR = Path(scratch.name)
            conn.execute("PRAGMA journal_mode=WAL")
            _cache_handler(db, migration)(conn)
            conn.execute(
                "INSERT INTO schema_migrations(name, applied_at_utc) "
                "VALUES (?, ?)",
                (migration, _TS_PUBLIC_5),
            )
            conn.execute("PRAGMA user_version=43")
            conn.commit()
        finally:
            core.JOURNAL_DIR = saved_journal_dir
            scratch.cleanup()
            conn.close()
        # The handler takes the Codex provider flock (025, 034 do too),
        # which creates a sibling lock file next to the golden.
        lock = Path(str(dst) + ".codex.lock")
        if lock.exists():
            lock.unlink()

    _build_pre(pre)
    _build_post(pre, post)


def build_per_migration_044_codex_accounting_change_ledger(
    scenario_dir: Path,
) -> None:
    """Per-migration goldens for #582's accounting dirty-path ledger."""
    scenario_dir.mkdir(parents=True, exist_ok=True)
    pre = scenario_dir / "pre.sqlite"
    post = scenario_dir / "post.sqlite"
    migration = "044_codex_accounting_change_ledger"

    def _build_pre(path: Path) -> None:
        if path.exists():
            path.unlink()
        register_fixture_db(path)
        db = _load_cctally_for_fixture()
        conn = sqlite3.connect(path)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            db._apply_cache_schema(conn)
            conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(name TEXT PRIMARY KEY, applied_at_utc TEXT NOT NULL)"
            )
            for name in (*_PRIOR_CHAIN_THROUGH_035,
                         "036_codex_quota_window_identity_index",
                         "037_codex_quota_change_ledger",
                         "038_codex_session_files_ingest_complete",
                         "039_codex_quota_observed_model_backfill",
                         "040_codex_quota_physical_group_index",
                         "041_codex_quota_unresolved_model_index",
                         "042_codex_entries_root_path_index",
                         "043_codex_window_attributions"):
                conn.execute(
                    "INSERT INTO schema_migrations(name, applied_at_utc) "
                    "VALUES (?, ?)",
                    (name, _TS_PUBLIC_5),
                )
            conn.execute(
                "INSERT INTO codex_session_entries "
                "(source_path, line_offset, timestamp_utc, session_id, model, "
                " input_tokens, cached_input_tokens, output_tokens, "
                " reasoning_output_tokens, total_tokens, source_root_key, "
                " conversation_key, account_key) "
                "VALUES (?,?,?,'session','gpt-5',1000,0,0,0,1000,'rk',NULL,NULL)",
                ("/roots/rk/sessions/a.jsonl", 1, "2026-08-01T00:00:00Z"),
            )
            _drop_codex_accounting_triggers(conn)
            conn.execute("DROP TABLE IF EXISTS codex_accounting_change_log")
            conn.execute(
                "DELETE FROM cache_meta "
                "WHERE key IN ('codex_accounting_mutation_seq', "
                "              'codex_accounting_bulk_clear')"
            )
            conn.execute("PRAGMA user_version=43")
            conn.commit()
        finally:
            conn.close()

    def _build_post(src: Path, dst: Path) -> None:
        if dst.exists():
            dst.unlink()
        import shutil
        shutil.copy(src, dst)
        register_fixture_db(dst)
        db = _load_cctally_for_fixture()
        conn = sqlite3.connect(dst)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            _cache_handler(db, migration)(conn)
            conn.execute(
                "INSERT INTO schema_migrations(name, applied_at_utc) "
                "VALUES (?, ?)",
                (migration, _TS_PUBLIC_5),
            )
            conn.execute("PRAGMA user_version=44")
            conn.commit()
        finally:
            conn.close()

    _build_pre(pre)
    _build_post(pre, post)


def build_per_migration_045_conversation_render_revision_columns(
    scenario_dir: Path,
) -> None:
    """Per-migration goldens for #682's render_revision column delivery.

    ``pre.sqlite`` is a genuine 044-head install: the schema apply that shipped
    in v1.105.0 declared both columns, but no migration bumped the head, so an
    already-current store kept the older table shape. Dropping the two columns
    after applying the current schema reproduces that shape exactly, and both
    tables carry a row so the golden shows the column arriving over existing
    data at its DEFAULT of 0.
    """
    scenario_dir.mkdir(parents=True, exist_ok=True)
    pre = scenario_dir / "pre.sqlite"
    post = scenario_dir / "post.sqlite"
    migration = "045_conversation_render_revision_columns"

    def _build_pre(path: Path) -> None:
        if path.exists():
            path.unlink()
        register_fixture_db(path)
        db = _load_cctally_for_fixture()
        conn = sqlite3.connect(path)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            db._apply_cache_schema(conn)
            conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(name TEXT PRIMARY KEY, applied_at_utc TEXT NOT NULL)"
            )
            for name in (*_PRIOR_CHAIN_THROUGH_035,
                         "036_codex_quota_window_identity_index",
                         "037_codex_quota_change_ledger",
                         "038_codex_session_files_ingest_complete",
                         "039_codex_quota_observed_model_backfill",
                         "040_codex_quota_physical_group_index",
                         "041_codex_quota_unresolved_model_index",
                         "042_codex_entries_root_path_index",
                         "043_codex_window_attributions",
                         "044_codex_accounting_change_ledger"):
                conn.execute(
                    "INSERT INTO schema_migrations(name, applied_at_utc) "
                    "VALUES (?, ?)",
                    (name, _TS_PUBLIC_5),
                )
            conn.execute(
                "INSERT INTO conversation_sessions "
                "(session_id, msg_count, started_utc, last_activity_utc) "
                "VALUES ('session-a', 3, ?, ?)",
                ("2026-08-01T00:00:00Z", "2026-08-01T01:00:00Z"),
            )
            conn.execute(
                "INSERT INTO codex_conversation_rollups "
                "(conversation_key, source_root_key, item_count, started_utc) "
                "VALUES ('v1.thread-a', 'rk', 2, ?)",
                ("2026-08-01T00:00:00Z",),
            )
            for table in ("conversation_sessions", "codex_conversation_rollups"):
                conn.execute(
                    f"ALTER TABLE {table} DROP COLUMN render_revision"
                )
            conn.execute("PRAGMA user_version=44")
            conn.commit()
        finally:
            conn.close()

    def _build_post(src: Path, dst: Path) -> None:
        if dst.exists():
            dst.unlink()
        import shutil
        shutil.copy(src, dst)
        register_fixture_db(dst)
        db = _load_cctally_for_fixture()
        conn = sqlite3.connect(dst)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            _cache_handler(db, migration)(conn)
            conn.execute(
                "INSERT INTO schema_migrations(name, applied_at_utc) "
                "VALUES (?, ?)",
                (migration, _TS_PUBLIC_5),
            )
            conn.execute("PRAGMA user_version=45")
            conn.commit()
        finally:
            conn.close()

    _build_pre(pre)
    _build_post(pre, post)


def _apply_conversations_schema_v1_fixture(mod, conn: sqlite3.Connection) -> None:
    """Build a historical conversations 001-004 schema-helper state.

    The live schema helper always projects the newest physical columns before
    migration dispatch.  These older migration goldens intentionally retain
    the version-1 marker that their handlers observed; conversations migration
    005 is the first fixture that owns the version-2 account-dimension marker.
    """
    mod._apply_conversations_schema(conn)
    conn.execute(
        "UPDATE cache_meta SET value='1' "
        "WHERE key='conversation_schema_version'"
    )


def build_per_migration_conversations_002_codex_thread_source_inference_replay(
    scenario_dir: Path,
) -> None:
    """Per-migration goldens for the conversations-side byte-zero replay arming.

    ``pre.sqlite`` is a conversations.db at 001-head (schema + the adoption
    marker + one source-file row). ``post.sqlite`` is that database after the
    handler: ``codex_conversation_replay_from_zero_pending`` present, the
    transcript row untouched, and ``conversation_rebuild_codex_pending``
    conspicuously ABSENT — the two markers are distinct precisely so the
    contract replay cannot consume this one.
    """
    scenario_dir.mkdir(parents=True, exist_ok=True)
    pre = scenario_dir / "pre.sqlite"
    post = scenario_dir / "post.sqlite"
    migration = "002_codex_thread_source_inference_replay"

    def _build_pre(path: Path) -> None:
        if path.exists():
            path.unlink()
        register_fixture_db(path)
        mod = _load_db_module()
        conn = sqlite3.connect(path)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            _apply_conversations_schema_v1_fixture(mod, conn)
            conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(name TEXT PRIMARY KEY, applied_at_utc TEXT NOT NULL)"
            )
            conn.execute(
                "INSERT INTO schema_migrations(name, applied_at_utc) "
                "VALUES (?, ?)",
                ("001_adopt_schema_version_marker", TS_STATS_FIVE_APPLIED),
            )
            conn.execute(
                "INSERT INTO conversation_source_files "
                "(path, size_bytes, mtime_ns, last_byte_offset, last_ingested_at) "
                "VALUES (?, ?, ?, ?, ?)",
                ("/fake/.claude/projects/-Users-u-proj/sess.jsonl",
                 128, 1, 128, "2026-04-15T15:00:00Z"),
            )
            conn.execute("PRAGMA user_version=1")
            conn.commit()
        finally:
            conn.close()

    def _build_post(src: Path, dst: Path) -> None:
        if dst.exists():
            dst.unlink()
        import shutil
        shutil.copy(src, dst)
        register_fixture_db(dst)
        mod = _load_db_module()
        handler = next(
            (m.handler for m in mod._CONVERSATIONS_MIGRATIONS
             if m.name == migration),
            None,
        )
        if handler is None:
            raise SystemExit(f"conversations migration {migration} not registered")
        conn = sqlite3.connect(dst)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            handler(conn)
            conn.execute(
                "INSERT OR IGNORE INTO schema_migrations(name, applied_at_utc) "
                "VALUES (?, ?)",
                (migration, TS_STATS_FIVE_APPLIED),
            )
            conn.execute("PRAGMA user_version=2")
            conn.commit()
        finally:
            conn.close()
        # The handler takes `<db>.codex.lock` (the provider flock that keeps it
        # from arming under a racing conversations sync), which lands beside the
        # golden. Not fixture output — remove it so a regen leaves no litter.
        lock = dst.with_name(dst.name + ".codex.lock")
        if lock.exists():
            lock.unlink()

    _build_pre(pre)
    _build_post(pre, post)


def build_per_migration_conversations_003_background_mcp_result_replay(
    scenario_dir: Path,
) -> None:
    """Per-migration goldens for the backgrounded-MCP byte-zero replay arming.

    ``pre.sqlite`` is a conversations.db at 002-head (schema + the adoption
    marker + the Codex replay marker 002 armed + one source-file row).
    ``post.sqlite`` is that database after the handler:
    ``conversation_background_mcp_reingest_pending`` present, the transcript row
    untouched, and the Codex marker still exactly where 002 left it — the two
    replay markers are DISTINCT precisely so a partially-completed replay of
    either stays recoverable.
    """
    scenario_dir.mkdir(parents=True, exist_ok=True)
    pre = scenario_dir / "pre.sqlite"
    post = scenario_dir / "post.sqlite"
    migration = "003_background_mcp_result_replay"

    def _build_pre(path: Path) -> None:
        if path.exists():
            path.unlink()
        register_fixture_db(path)
        mod = _load_db_module()
        conn = sqlite3.connect(path)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            _apply_conversations_schema_v1_fixture(mod, conn)
            conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(name TEXT PRIMARY KEY, applied_at_utc TEXT NOT NULL)"
            )
            for name in ("001_adopt_schema_version_marker",
                         "002_codex_thread_source_inference_replay"):
                conn.execute(
                    "INSERT INTO schema_migrations(name, applied_at_utc) "
                    "VALUES (?, ?)",
                    (name, TS_STATS_FIVE_APPLIED),
                )
            conn.execute(
                "INSERT INTO cache_meta(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                ("codex_conversation_replay_from_zero_pending", "1"),
            )
            conn.execute(
                "INSERT INTO conversation_source_files "
                "(path, size_bytes, mtime_ns, last_byte_offset, last_ingested_at) "
                "VALUES (?, ?, ?, ?, ?)",
                ("/fake/.claude/projects/-Users-u-proj/sess.jsonl",
                 128, 1, 128, "2026-04-15T15:00:00Z"),
            )
            conn.execute("PRAGMA user_version=2")
            conn.commit()
        finally:
            conn.close()

    def _build_post(src: Path, dst: Path) -> None:
        if dst.exists():
            dst.unlink()
        import shutil
        shutil.copy(src, dst)
        register_fixture_db(dst)
        mod = _load_db_module()
        handler = next(
            (m.handler for m in mod._CONVERSATIONS_MIGRATIONS
             if m.name == migration),
            None,
        )
        if handler is None:
            raise SystemExit(f"conversations migration {migration} not registered")
        conn = sqlite3.connect(dst)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            handler(conn)
            conn.execute(
                "INSERT OR IGNORE INTO schema_migrations(name, applied_at_utc) "
                "VALUES (?, ?)",
                (migration, TS_STATS_FIVE_APPLIED),
            )
            conn.execute("PRAGMA user_version=3")
            conn.commit()
        finally:
            conn.close()
        # The handler takes `<db>.lock` (the CLAUDE provider flock that keeps it
        # from arming under a racing conversations sync), which lands beside the
        # golden. Not fixture output — remove it so a regen leaves no litter.
        lock = dst.with_name(dst.name + ".lock")
        if lock.exists():
            lock.unlink()

    _build_pre(pre)
    _build_post(pre, post)


def build_per_migration_conversations_004_codex_find_projection(
    scenario_dir: Path,
) -> None:
    """Per-migration goldens for #482's disposable projection backfill.

    The pre-store is at conversations 003 with one retained normalized Codex
    row and no projection schema/state. The post-store adds only the empty
    projection table, pending/cursor/generation metadata, and the 004 stamp;
    the normal synchronizer performs the bounded data backfill later.
    """
    scenario_dir.mkdir(parents=True, exist_ok=True)
    pre = scenario_dir / "pre.sqlite"
    post = scenario_dir / "post.sqlite"
    migration = "004_codex_find_projection"

    def _build_pre(path: Path) -> None:
        if path.exists():
            path.unlink()
        register_fixture_db(path)
        mod = _load_db_module()
        conn = sqlite3.connect(path)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            _apply_conversations_schema_v1_fixture(mod, conn)
            conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(name TEXT PRIMARY KEY, applied_at_utc TEXT NOT NULL)"
            )
            for name in (
                "001_adopt_schema_version_marker",
                "002_codex_thread_source_inference_replay",
                "003_background_mcp_result_replay",
            ):
                conn.execute(
                    "INSERT INTO schema_migrations(name,applied_at_utc) VALUES(?,?)",
                    (name, TS_STATS_FIVE_APPLIED),
                )
            conn.execute(
                "INSERT INTO codex_conversation_messages "
                "(conversation_key,source_root_key,source_path,line_offset,"
                "timestamp_utc,turn_id,call_id,kind,event_type,record_family,"
                "model,text,content_digest,content_len,detail_json,search_tool,"
                "search_thinking) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "fixture-conversation", "fixture-root", "/fixture.jsonl", 1,
                    "2026-08-04T08:00:00Z", "fixture-turn", None, "user", None,
                    "response_item", "gpt-5", "fixture text", "fixture-digest",
                    12, "{}", None, None,
                ),
            )
            conn.execute("DROP TABLE IF EXISTS codex_find_projection")
            conn.execute("DROP INDEX IF EXISTS idx_codex_find_projection_conversation_order")
            conn.execute(
                "DELETE FROM cache_meta WHERE key LIKE 'codex_find_projection_%'"
            )
            conn.execute("PRAGMA user_version=3")
            conn.commit()
        finally:
            conn.close()

    def _build_post(src: Path, dst: Path) -> None:
        if dst.exists():
            dst.unlink()
        import shutil
        shutil.copy(src, dst)
        register_fixture_db(dst)
        mod = _load_db_module()
        handler = next(
            (m.handler for m in mod._CONVERSATIONS_MIGRATIONS if m.name == migration),
            None,
        )
        if handler is None:
            raise SystemExit(f"conversations migration {migration} not registered")
        conn = sqlite3.connect(dst)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            handler(conn)
            conn.execute(
                "INSERT OR IGNORE INTO schema_migrations(name,applied_at_utc) VALUES(?,?)",
                (migration, TS_STATS_FIVE_APPLIED),
            )
            conn.execute("PRAGMA user_version=4")
            conn.commit()
        finally:
            conn.close()
        lock = dst.with_name(dst.name + ".codex.lock")
        if lock.exists():
            lock.unlink()

    _build_pre(pre)
    _build_post(pre, post)


def build_per_migration_conversations_005_conversation_account_dimension(
    scenario_dir: Path,
) -> None:
    """Per-migration goldens for #347's transcript account backfill."""
    scenario_dir.mkdir(parents=True, exist_ok=True)
    pre = scenario_dir / "pre.sqlite"
    post = scenario_dir / "post.sqlite"
    migration = "005_conversation_account_dimension"
    fixture_account = "a" * 32

    if pre.exists():
        pre.unlink()
    register_fixture_db(pre)
    mod = _load_db_module()
    conn = sqlite3.connect(pre)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        mod._apply_conversations_schema(conn)
        conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations "
            "(name TEXT PRIMARY KEY, applied_at_utc TEXT NOT NULL)"
        )
        for name in (
            "001_adopt_schema_version_marker",
            "002_codex_thread_source_inference_replay",
            "003_background_mcp_result_replay",
            "004_codex_find_projection",
        ):
            conn.execute(
                "INSERT INTO schema_migrations(name,applied_at_utc) VALUES(?,?)",
                (name, TS_STATS_FIVE_APPLIED),
            )
        conn.execute(
            "INSERT INTO conversation_messages "
            "(session_id,uuid,source_path,byte_offset,entry_type,text,blocks_json) "
            "VALUES('claude-session','claude-uuid','/claude.jsonl',1,'human',"
            "'legacy Claude','[]')"
        )
        conn.execute(
            "INSERT INTO codex_conversation_events "
            "(source_path,line_offset,source_root_key,payload_json) "
            "VALUES('/codex.jsonl',1,'fixture-root','{}')"
        )
        conn.execute(
            "INSERT INTO codex_conversation_messages "
            "(conversation_key,source_root_key,source_path,line_offset,kind,"
            "record_family,text,content_digest,content_len) "
            "VALUES('codex-key','fixture-root','/codex.jsonl',1,'user',"
            "'response_item','legacy Codex','digest',12)"
        )
        conn.execute("PRAGMA user_version=4")
        conn.commit()
    finally:
        conn.close()

    if post.exists():
        post.unlink()
    import shutil
    shutil.copy(pre, post)
    register_fixture_db(post)
    handler = next(
        (m.handler for m in mod._CONVERSATIONS_MIGRATIONS if m.name == migration),
        None,
    )
    if handler is None:
        raise SystemExit(f"conversations migration {migration} not registered")
    import _cctally_journal
    original = _cctally_journal.find_accounts_cutover_op
    _cctally_journal.find_accounts_cutover_op = lambda: fixture_account
    try:
        conn = sqlite3.connect(post)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            handler(conn)
            conn.execute(
                "INSERT OR IGNORE INTO schema_migrations(name,applied_at_utc) "
                "VALUES(?,?)",
                (migration, TS_STATS_FIVE_APPLIED),
            )
            conn.execute("PRAGMA user_version=5")
            conn.commit()
        finally:
            conn.close()
    finally:
        _cctally_journal.find_accounts_cutover_op = original
    for suffix in (".lock", ".codex.lock"):
        lock = post.with_name(post.name + suffix)
        if lock.exists():
            lock.unlink()


def build_per_migration_conversations_006_backfill_codex_file_touches(
    scenario_dir: Path,
) -> None:
    """Per-migration goldens for #489's retained Codex patch backfill."""
    scenario_dir.mkdir(parents=True, exist_ok=True)
    pre = scenario_dir / "pre.sqlite"
    post = scenario_dir / "post.sqlite"
    migration = "006_backfill_codex_file_touches"

    if pre.exists():
        pre.unlink()
    register_fixture_db(pre)
    mod = _load_db_module()
    conn = sqlite3.connect(pre)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        mod._apply_conversations_schema(conn)
        conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations "
            "(name TEXT PRIMARY KEY, applied_at_utc TEXT NOT NULL)"
        )
        for name in (
            "001_adopt_schema_version_marker",
            "002_codex_thread_source_inference_replay",
            "003_background_mcp_result_replay",
            "004_codex_find_projection",
            "005_conversation_account_dimension",
        ):
            conn.execute(
                "INSERT INTO schema_migrations(name,applied_at_utc) VALUES(?,?)",
                (name, TS_STATS_FIVE_APPLIED),
            )
        payload_json = json.dumps({"payload": {
            "type": "patch_apply_end",
            "changes": {
                "src/legacy-alpha.py": {"type": "update"},
                "src/legacy-beta.py": {
                    "type": "delete", "content": "old\n",
                },
            },
        }}, separators=(",", ":"))
        conn.execute(
            "INSERT INTO codex_conversation_events "
            "(source_path,line_offset,source_root_key,conversation_key,event_type,payload_json) "
            "VALUES(?,?,?,?,?,?)",
            ("/codex.jsonl", 42, "fixture-root", "codex-key",
             "patch_apply_end", payload_json),
        )
        conn.execute(
            "INSERT INTO codex_conversation_messages "
            "(conversation_key,source_root_key,source_path,line_offset,kind,"
            "event_type,record_family,content_digest,content_len) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            ("codex-key", "fixture-root", "/codex.jsonl", 42, "event",
             "patch_apply_end", "event_msg", "digest", 0),
        )
        conn.execute("PRAGMA user_version=5")
        conn.commit()
    finally:
        conn.close()

    if post.exists():
        post.unlink()
    import shutil
    shutil.copy(pre, post)
    register_fixture_db(post)
    handler = next(
        (m.handler for m in mod._CONVERSATIONS_MIGRATIONS if m.name == migration),
        None,
    )
    if handler is None:
        raise SystemExit(f"conversations migration {migration} not registered")
    conn = sqlite3.connect(post)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        handler(conn)
        conn.execute(
            "INSERT OR IGNORE INTO schema_migrations(name,applied_at_utc) VALUES(?,?)",
            (migration, TS_STATS_FIVE_APPLIED),
        )
        conn.execute("PRAGMA user_version=6")
        conn.commit()
    finally:
        conn.close()
    for suffix in (".lock", ".codex.lock"):
        lock = post.with_name(post.name + suffix)
        if lock.exists():
            lock.unlink()


def build_per_migration_conversations_007_codex_find_projection_v2_meta(
    scenario_dir: Path,
) -> None:
    """Per-migration goldens for #499's visible-meta projection rebuild."""
    scenario_dir.mkdir(parents=True, exist_ok=True)
    pre = scenario_dir / "pre.sqlite"
    post = scenario_dir / "post.sqlite"
    migration = "007_codex_find_projection_v2_meta"

    if pre.exists():
        pre.unlink()
    register_fixture_db(pre)
    mod = _load_db_module()
    conn = sqlite3.connect(pre)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        mod._apply_conversations_schema(conn)
        conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations "
            "(name TEXT PRIMARY KEY, applied_at_utc TEXT NOT NULL)"
        )
        for name in (
            "001_adopt_schema_version_marker",
            "002_codex_thread_source_inference_replay",
            "003_background_mcp_result_replay",
            "004_codex_find_projection",
            "005_conversation_account_dimension",
            "006_backfill_codex_file_touches",
        ):
            conn.execute(
                "INSERT INTO schema_migrations(name,applied_at_utc) VALUES(?,?)",
                (name, TS_STATS_FIVE_APPLIED),
            )
        conn.execute(
            "INSERT INTO codex_conversation_messages "
            "(conversation_key,source_root_key,source_path,line_offset,kind,"
            "record_family,text,content_digest,content_len,detail_json) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                "codex-key", "fixture-root", "/codex.jsonl", 1, "user",
                "response_item", "legacy projected text", "user-digest", 21,
                "{}",
            ),
        )
        projected_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute(
            "INSERT INTO codex_conversation_messages "
            "(conversation_key,source_root_key,source_path,line_offset,kind,"
            "record_family,text,content_digest,content_len,detail_json) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                "codex-key", "fixture-root", "/codex.jsonl", 2, "meta",
                "response_item", "Synthetic agent instructions", "meta-digest",
                28, json.dumps({"meta_kind": "context"}, separators=(",", ":")),
            ),
        )
        conn.execute(
            "INSERT INTO codex_find_projection "
            "(message_id,conversation_key,item_key,block_key,container_block_key,"
            "surface,render_order,projected_text,leaves_json,disclosure_json,"
            "projection_version) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                projected_id, "codex-key", "item-user", "block-user",
                "block-user", "body", 1, "legacy projected text",
                '[{"key":"t0","start":0,"end":21}]', "[]", 1,
            ),
        )
        conn.execute(
            "DELETE FROM cache_meta WHERE key LIKE 'codex_find_projection_%'"
        )
        conn.executemany(
            "INSERT INTO cache_meta(key,value) VALUES(?,?)",
            (
                ("codex_find_projection_complete_version", "1"),
                ("codex_find_projection_generation", "9"),
            ),
        )
        conn.execute("PRAGMA user_version=6")
        conn.commit()
    finally:
        conn.close()

    if post.exists():
        post.unlink()
    import shutil
    shutil.copy(pre, post)
    register_fixture_db(post)
    handler = next(
        (m.handler for m in mod._CONVERSATIONS_MIGRATIONS if m.name == migration),
        None,
    )
    if handler is None:
        raise SystemExit(f"conversations migration {migration} not registered")
    conn = sqlite3.connect(post)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        handler(conn)
        conn.execute(
            "INSERT OR IGNORE INTO schema_migrations(name,applied_at_utc) VALUES(?,?)",
            (migration, TS_STATS_FIVE_APPLIED),
        )
        conn.execute("PRAGMA user_version=7")
        conn.commit()
    finally:
        conn.close()
    for suffix in (".lock", ".codex.lock"):
        lock = post.with_name(post.name + suffix)
        if lock.exists():
            lock.unlink()


def build_per_migration_conversations_008_conversation_render_revision(
    scenario_dir: Path,
) -> None:
    """Per-migration goldens for #682's assembly revision columns."""
    scenario_dir.mkdir(parents=True, exist_ok=True)
    pre = scenario_dir / "pre.sqlite"
    post = scenario_dir / "post.sqlite"
    migration = "008_conversation_render_revision"

    if pre.exists():
        pre.unlink()
    register_fixture_db(pre)
    mod = _load_db_module()
    conn = sqlite3.connect(pre)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        mod._apply_conversations_schema(conn)
        conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations "
            "(name TEXT PRIMARY KEY, applied_at_utc TEXT NOT NULL)"
        )
        for name in (
            "001_adopt_schema_version_marker",
            "002_codex_thread_source_inference_replay",
            "003_background_mcp_result_replay",
            "004_codex_find_projection",
            "005_conversation_account_dimension",
            "006_backfill_codex_file_touches",
            "007_codex_find_projection_v2_meta",
        ):
            conn.execute(
                "INSERT INTO schema_migrations(name,applied_at_utc) VALUES(?,?)",
                (name, TS_STATS_FIVE_APPLIED),
            )
        conn.execute(
            "INSERT INTO conversation_sessions "
            "(session_id,msg_count,started_utc,last_activity_utc,project_label,"
            "models_json,title,render_revision) "
            "VALUES ('claude-key',1,'2026-01-01T00:00:00Z',"
            "'2026-01-01T00:01:00Z','project','[]','Claude',41)"
        )
        conn.execute(
            "INSERT INTO codex_conversation_rollups "
            "(conversation_key,source_root_key,item_count,started_utc,"
            "last_activity_utc,project_key,project_label,models_json,title,"
            "render_revision) VALUES ('codex-key','root',1,"
            "'2026-01-01T00:00:00Z','2026-01-01T00:01:00Z','/project',"
            "'project','[]','Codex',42)"
        )
        conn.execute("ALTER TABLE conversation_sessions DROP COLUMN render_revision")
        conn.execute(
            "ALTER TABLE codex_conversation_rollups DROP COLUMN render_revision"
        )
        conn.execute("PRAGMA user_version=7")
        conn.commit()
    finally:
        conn.close()

    if post.exists():
        post.unlink()
    import shutil
    shutil.copy(pre, post)
    register_fixture_db(post)
    handler = next(
        (m.handler for m in mod._CONVERSATIONS_MIGRATIONS if m.name == migration),
        None,
    )
    if handler is None:
        raise SystemExit(f"conversations migration {migration} not registered")
    conn = sqlite3.connect(post)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        handler(conn)
        conn.execute(
            "INSERT OR IGNORE INTO schema_migrations(name,applied_at_utc) VALUES(?,?)",
            (migration, TS_STATS_FIVE_APPLIED),
        )
        conn.execute("PRAGMA user_version=8")
        conn.commit()
    finally:
        conn.close()
    for suffix in (".lock", ".codex.lock"):
        lock = post.with_name(post.name + suffix)
        if lock.exists():
            lock.unlink()



def build_per_migration_conversations_009_conversation_title_staging_and_account_stamps(
    scenario_dir: Path,
) -> None:
    """Per-migration goldens for #769 S3's staging tables and account stamps.

    The seeded `source_path` values are STABLE LITERALS that do not exist on
    any filesystem, so every message row takes the backfill's classified-gap
    branch. That is not a shortcut around the stamping branch — it is the only
    branch a content-idempotent golden can hold. A stamp carries a randomly minted
    incarnation id and the absolute path of a real file, and a regen into a
    different temporary directory would reproduce neither, so the #197
    content-idempotency guard would fail on every rebuild. The stamping branch is
    pinned against a live store in
    `tests/test_conversation_account_dimension.py`.
    """
    scenario_dir.mkdir(parents=True, exist_ok=True)
    pre = scenario_dir / "pre.sqlite"
    post = scenario_dir / "post.sqlite"
    migration = "009_conversation_title_staging_and_account_stamps"
    source_a = "/fixtures/claude/projects/-p-alpha/a.jsonl"
    source_b = "/fixtures/claude/projects/-p-beta/b.jsonl"

    if pre.exists():
        pre.unlink()
    register_fixture_db(pre)
    mod = _load_db_module()
    conn = sqlite3.connect(pre)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        mod._apply_conversations_schema(conn)
        conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations "
            "(name TEXT PRIMARY KEY, applied_at_utc TEXT NOT NULL)"
        )
        for name in (
            "001_adopt_schema_version_marker",
            "002_codex_thread_source_inference_replay",
            "003_background_mcp_result_replay",
            "004_codex_find_projection",
            "005_conversation_account_dimension",
            "006_backfill_codex_file_touches",
            "007_codex_find_projection_v2_meta",
            "008_conversation_render_revision",
        ):
            conn.execute(
                "INSERT INTO schema_migrations(name,applied_at_utc) VALUES(?,?)",
                (name, TS_STATS_FIVE_APPLIED),
            )
        for path_str, rows in (
            (source_a, ((0, "sess-a", "acct-alpha"),
                        (180, "sess-a", "acct-alpha"))),
            (source_b, ((0, "sess-b", None),
                        (140, "sess-b", "acct-beta"))),
        ):
            for offset, session_id, account_key in rows:
                conn.execute(
                    "INSERT INTO conversation_messages"
                    "(session_id,source_path,byte_offset,entry_type,"
                    "timestamp_utc,account_key) VALUES(?,?,?,?,?,?)",
                    (session_id, path_str, offset, "assistant",
                     "2026-01-01T00:00:00Z", account_key),
                )
            conn.execute(
                "INSERT INTO conversation_source_files"
                "(path,size_bytes,mtime_ns,last_byte_offset,last_ingested_at) "
                "VALUES(?,?,?,?,?)",
                (path_str, 320, 1700000000000000000, 320,
                 TS_STATS_FIVE_APPLIED),
            )
        # A real pre-009 store carries no coverage marker. The schema apply
        # above set one because it ran before the message rows were seeded and
        # therefore saw an empty store; leaving it would make the handler's
        # backfill fast-return and the golden would pin nothing.
        conn.execute(
            "DELETE FROM cache_meta "
            "WHERE key='claude_account_stamp_coverage_complete'")
        conn.execute("DROP TABLE IF EXISTS conversation_ai_titles_staging")
        conn.execute("DROP TABLE IF EXISTS conversation_sessions_staging")
        conn.execute("DROP TABLE IF EXISTS claude_conversation_account_stamps")
        conn.execute(
            "DROP TABLE IF EXISTS claude_conversation_account_stamp_gaps")
        for column in ("device_id", "inode", "source_incarnation_id",
                       "committed_prefix_sha256"):
            conn.execute(
                f"ALTER TABLE conversation_source_files DROP COLUMN {column}")
        conn.execute("PRAGMA user_version=8")
        conn.commit()
    finally:
        conn.close()

    if post.exists():
        post.unlink()
    import shutil
    shutil.copy(pre, post)
    register_fixture_db(post)
    handler = next(
        (m.handler for m in mod._CONVERSATIONS_MIGRATIONS if m.name == migration),
        None,
    )
    if handler is None:
        raise SystemExit(f"conversations migration {migration} not registered")
    conn = sqlite3.connect(post)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        handler(conn)
        conn.execute(
            "INSERT OR IGNORE INTO schema_migrations(name,applied_at_utc) VALUES(?,?)",
            (migration, TS_STATS_FIVE_APPLIED),
        )
        conn.execute("PRAGMA user_version=9")
        conn.commit()
    finally:
        conn.close()
    for suffix in (".lock", ".codex.lock"):
        lock = post.with_name(post.name + suffix)
        if lock.exists():
            lock.unlink()


def build_per_migration_046_codex_source_file_identity(
    scenario_dir: Path,
) -> None:
    """Per-migration goldens for #769 S6's Codex accounting file identity.

    ``pre.sqlite`` is a genuine 045-head install: the current schema apply
    declares ``device_id``/``inode`` on ``codex_session_files``, so the two
    columns are dropped after applying it to reproduce the shape an
    already-current store carries. The seeded row is what proves the columns
    arrive over existing data at NULL rather than at a fabricated stat.
    """
    scenario_dir.mkdir(parents=True, exist_ok=True)
    pre = scenario_dir / "pre.sqlite"
    post = scenario_dir / "post.sqlite"
    migration = "046_codex_source_file_identity"

    def _build_pre(path: Path) -> None:
        if path.exists():
            path.unlink()
        register_fixture_db(path)
        db = _load_cctally_for_fixture()
        conn = sqlite3.connect(path)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            db._apply_cache_schema(conn)
            conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(name TEXT PRIMARY KEY, applied_at_utc TEXT NOT NULL)"
            )
            for name in (*_PRIOR_CHAIN_THROUGH_035,
                         "036_codex_quota_window_identity_index",
                         "037_codex_quota_change_ledger",
                         "038_codex_session_files_ingest_complete",
                         "039_codex_quota_observed_model_backfill",
                         "040_codex_quota_physical_group_index",
                         "041_codex_quota_unresolved_model_index",
                         "042_codex_entries_root_path_index",
                         "043_codex_window_attributions",
                         "044_codex_accounting_change_ledger",
                         "045_conversation_render_revision_columns"):
                conn.execute(
                    "INSERT INTO schema_migrations(name, applied_at_utc) "
                    "VALUES (?, ?)",
                    (name, _TS_PUBLIC_5),
                )
            conn.execute(
                "INSERT INTO codex_session_files "
                "(path, size_bytes, mtime_ns, last_byte_offset, "
                " last_ingested_at) VALUES (?,?,?,?,?)",
                ("/fixtures/codex/sessions/2026/09/10/rollout.jsonl",
                 512, 1700000000000000000, 512, _TS_PUBLIC_5),
            )
            for column in ("device_id", "inode"):
                conn.execute(
                    f"ALTER TABLE codex_session_files DROP COLUMN {column}")
            conn.execute("PRAGMA user_version=45")
            conn.commit()
        finally:
            conn.close()

    def _build_post(src: Path, dst: Path) -> None:
        if dst.exists():
            dst.unlink()
        import shutil
        shutil.copy(src, dst)
        register_fixture_db(dst)
        db = _load_cctally_for_fixture()
        conn = sqlite3.connect(dst)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            _cache_handler(db, migration)(conn)
            conn.execute(
                "INSERT INTO schema_migrations(name, applied_at_utc) "
                "VALUES (?, ?)",
                (migration, _TS_PUBLIC_5),
            )
            conn.execute("PRAGMA user_version=46")
            conn.commit()
        finally:
            conn.close()

    _build_pre(pre)
    _build_post(pre, post)


def build_per_migration_047_spill_free_read_paths(scenario_dir: Path) -> None:
    """Per-migration goldens for #901's spill-free read paths.

    ``pre.sqlite`` is a genuine 046-head install: the current schema apply
    creates every 047 object, so they are dropped again after it to reproduce
    the shape an already-current store carries, and the quota rows are seeded
    afterwards so no trigger has seen them. Two raw partitions, a whole-second
    tie spelled two ways and one refused row (blank slot) make the post golden
    show the bootstrap keeping every tied winner, one maximum per partition,
    and nothing for the refused row.
    """
    scenario_dir.mkdir(parents=True, exist_ok=True)
    pre = scenario_dir / "pre.sqlite"
    post = scenario_dir / "post.sqlite"
    migration = "047_spill_free_read_paths"

    def _build_pre(path: Path) -> None:
        if path.exists():
            path.unlink()
        register_fixture_db(path)
        db = _load_cctally_for_fixture()
        conn = sqlite3.connect(path)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            db._apply_cache_schema(conn)
            conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(name TEXT PRIMARY KEY, applied_at_utc TEXT NOT NULL)"
            )
            for name in (*_PRIOR_CHAIN_THROUGH_035,
                         "036_codex_quota_window_identity_index",
                         "037_codex_quota_change_ledger",
                         "038_codex_session_files_ingest_complete",
                         "039_codex_quota_observed_model_backfill",
                         "040_codex_quota_physical_group_index",
                         "041_codex_quota_unresolved_model_index",
                         "042_codex_entries_root_path_index",
                         "043_codex_window_attributions",
                         "044_codex_accounting_change_ledger",
                         "045_conversation_render_revision_columns",
                         "046_codex_source_file_identity"):
                conn.execute(
                    "INSERT INTO schema_migrations(name, applied_at_utc) "
                    "VALUES (?, ?)",
                    (name, _TS_PUBLIC_5),
                )
            for statement in (
                "DROP TRIGGER IF EXISTS trg_qws_latest_ins",
                "DROP TRIGGER IF EXISTS trg_qws_latest_del",
                "DROP TRIGGER IF EXISTS trg_qws_latest_upd",
                "DROP INDEX IF EXISTS idx_qws_partition_capture",
                "DROP TABLE IF EXISTS codex_quota_partition_latest",
                "DROP INDEX IF EXISTS idx_qws_codex_load_order",
                "DROP INDEX IF EXISTS idx_codex_entries_root_path_time",
                "DROP INDEX IF EXISTS idx_codex_files_alias_recent",
                "DROP INDEX IF EXISTS idx_codex_threads_recent",
                "DROP INDEX IF EXISTS idx_entries_model_time",
                "DROP INDEX IF EXISTS idx_codex_entries_model_time",
                "DROP INDEX IF EXISTS idx_codex_window_attributions_read_order",
            ):
                conn.execute(statement)
            _seed_public5_quota_rows(conn)
            conn.executemany(
                "INSERT INTO quota_window_snapshots "
                "(source, source_root_key, source_path, line_offset, "
                " captured_at_utc, observed_slot, logical_limit_key, limit_id, "
                " limit_name, window_minutes, used_percent, resets_at_utc, "
                " plan_type, individual_limit_json, reached_type, "
                " observed_model, account_key, canonical_resets_at_utc) "
                "VALUES ('codex',?,?,?,?,?,?,'codex',NULL,?,?,?,'pro',NULL,NULL,"
                "        ?,?,?)",
                [
                    ("r" * 32, "/roots/rk/sessions/b.jsonl", 30,
                     "2026-07-31T11:00:00+00:00", "primary", "limit-primary",
                     300, 13.0, "2026-07-31T15:00:00Z", None, None,
                     "2026-07-31T15:00:00Z"),
                    ("r" * 32, "/roots/rk/sessions/b.jsonl", 40,
                     "2026-07-31T09:00:00Z", "secondary", "limit-secondary",
                     10080, 40.0, "2026-08-03T00:00:00Z", "gpt-5", "a" * 32,
                     "2026-08-03T00:00:00Z"),
                    ("r" * 32, "/roots/rk/sessions/b.jsonl", 50,
                     "2026-07-31T12:00:00Z", " ", "limit-primary", 300, 14.0,
                     "2026-07-31T15:00:00Z", None, None,
                     "2026-07-31T15:00:00Z"),
                ],
            )
            # Fixture setup is not a mutation the projector should chase.
            conn.execute("DELETE FROM quota_window_change_log")
            conn.execute(
                "DELETE FROM sqlite_sequence "
                "WHERE name='quota_window_change_log'")
            conn.execute("PRAGMA user_version=46")
            conn.commit()
        finally:
            conn.close()

    def _build_post(src: Path, dst: Path) -> None:
        if dst.exists():
            dst.unlink()
        import shutil
        shutil.copy(src, dst)
        register_fixture_db(dst)
        db = _load_cctally_for_fixture()
        conn = sqlite3.connect(dst)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            _cache_handler(db, migration)(conn)
            conn.execute(
                "INSERT INTO schema_migrations(name, applied_at_utc) "
                "VALUES (?, ?)",
                (migration, _TS_PUBLIC_5),
            )
            conn.execute("PRAGMA user_version=47")
            conn.commit()
        finally:
            conn.close()

    _build_pre(pre)
    _build_post(pre, post)


def build_per_migration_048_codex_quota_physical_group_order(
    scenario_dir: Path,
) -> None:
    """Per-migration goldens for #901 Q11's extended physical-group index.

    ``pre.sqlite`` is a genuine 047-head install whose ``idx_qws_physical_group``
    is the five-member definition 040 shipped (the current schema apply builds
    the extended one, so it is replaced again here). Two physical groups of the
    same root carry rows whose order needs every new key column: captures tied
    to the second in two spellings, a reset spelled ``Z`` and ``+00:00``, and
    two lines of one file. ``post.sqlite`` is that store after the handler.
    """
    scenario_dir.mkdir(parents=True, exist_ok=True)
    pre = scenario_dir / "pre.sqlite"
    post = scenario_dir / "post.sqlite"
    migration = "048_codex_quota_physical_group_order"

    def _build_pre(path: Path) -> None:
        if path.exists():
            path.unlink()
        register_fixture_db(path)
        db = _load_cctally_for_fixture()
        conn = sqlite3.connect(path)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            db._apply_cache_schema(conn)
            conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(name TEXT PRIMARY KEY, applied_at_utc TEXT NOT NULL)"
            )
            for name in (*_PRIOR_CHAIN_THROUGH_035,
                         "036_codex_quota_window_identity_index",
                         "037_codex_quota_change_ledger",
                         "038_codex_session_files_ingest_complete",
                         "039_codex_quota_observed_model_backfill",
                         "040_codex_quota_physical_group_index",
                         "041_codex_quota_unresolved_model_index",
                         "042_codex_entries_root_path_index",
                         "043_codex_window_attributions",
                         "044_codex_accounting_change_ledger",
                         "045_conversation_render_revision_columns",
                         "046_codex_source_file_identity",
                         "047_spill_free_read_paths"):
                conn.execute(
                    "INSERT INTO schema_migrations(name, applied_at_utc) "
                    "VALUES (?, ?)",
                    (name, _TS_PUBLIC_5),
                )
            # The 047-head shape: 040's five-member definition.
            conn.execute("DROP INDEX IF EXISTS idx_qws_physical_group")
            conn.execute(
                "CREATE INDEX idx_qws_physical_group "
                "ON quota_window_snapshots("
                "  source_root_key, logical_limit_key, observed_slot,"
                "  window_minutes,"
                "  unixepoch(COALESCE(canonical_resets_at_utc, resets_at_utc)))"
                " WHERE source='codex'"
            )
            _seed_public5_quota_rows(conn)
            conn.executemany(
                "INSERT INTO quota_window_snapshots "
                "(source, source_root_key, source_path, line_offset, "
                " captured_at_utc, observed_slot, logical_limit_key, limit_id, "
                " limit_name, window_minutes, used_percent, resets_at_utc, "
                " plan_type, individual_limit_json, reached_type, "
                " observed_model, account_key, canonical_resets_at_utc) "
                "VALUES ('codex',?,?,?,?,?,?,'codex',NULL,?,?,?,'pro',NULL,NULL,"
                "        NULL,NULL,?)",
                [
                    # Group 1 (the 5h window _seed_public5_quota_rows filled):
                    # a capture tied to the second in another spelling, from an
                    # earlier file, and a reset spelled +00:00.
                    ("r" * 32, "/roots/rk/sessions/0.jsonl", 70,
                     "2026-07-31T10:00:00+00:00", "primary", "limit-primary",
                     300, 11.5, "2026-07-31T15:00:00+00:00",
                     "2026-07-31T15:00:00+00:00"),
                    ("r" * 32, "/roots/rk/sessions/a.jsonl", 5,
                     "2026-07-31T10:30:00Z", "primary", "limit-primary",
                     300, 11.7, "2026-07-31T15:00:00Z",
                     "2026-07-31T15:00:00Z"),
                    # Group 2 (the weekly window): two lines of one file at one
                    # capture, inserted out of order.
                    ("r" * 32, "/roots/rk/sessions/b.jsonl", 60,
                     "2026-07-31T09:00:00Z", "secondary", "limit-secondary",
                     10080, 40.5, "2026-08-03T00:00:00Z",
                     "2026-08-03T00:00:00Z"),
                    ("r" * 32, "/roots/rk/sessions/b.jsonl", 40,
                     "2026-07-31T09:00:00Z", "secondary", "limit-secondary",
                     10080, 40.0, "2026-08-03T00:00:00Z",
                     "2026-08-03T00:00:00Z"),
                    ("r" * 32, "/roots/rk/sessions/b.jsonl", 50,
                     "2026-07-31T08:00:00Z", "secondary", "limit-secondary",
                     10080, 39.0, "2026-08-03T00:00:00+00:00",
                     "2026-08-03T00:00:00+00:00"),
                ],
            )
            # Fixture setup is not a mutation the projector should chase.
            conn.execute("DELETE FROM quota_window_change_log")
            conn.execute(
                "DELETE FROM sqlite_sequence "
                "WHERE name='quota_window_change_log'")
            conn.execute("PRAGMA user_version=47")
            conn.commit()
        finally:
            conn.close()

    def _build_post(src: Path, dst: Path) -> None:
        if dst.exists():
            dst.unlink()
        import shutil
        shutil.copy(src, dst)
        register_fixture_db(dst)
        db = _load_cctally_for_fixture()
        conn = sqlite3.connect(dst)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            _cache_handler(db, migration)(conn)
            conn.execute(
                "INSERT INTO schema_migrations(name, applied_at_utc) "
                "VALUES (?, ?)",
                (migration, _TS_PUBLIC_5),
            )
            conn.execute("PRAGMA user_version=48")
            conn.commit()
        finally:
            conn.close()

    _build_pre(pre)
    _build_post(pre, post)


def build_per_migration_049_codex_rollout_containers(scenario_dir: Path) -> None:
    """Per-migration goldens for #968's container evidence and maintenance state.

    ``pre.sqlite`` is a genuine 048-head install: the current schema apply
    declares the container columns and creates the seven #968 tables, so both
    are removed again. The seeded cursor row proves the columns arrive over
    existing data as plain/accepted with every evidence column NULL.
    """
    scenario_dir.mkdir(parents=True, exist_ok=True)
    pre = scenario_dir / "pre.sqlite"
    post = scenario_dir / "post.sqlite"
    migration = "049_codex_rollout_containers"

    def _build_pre(path: Path) -> None:
        if path.exists():
            path.unlink()
        register_fixture_db(path)
        db = _load_cctally_for_fixture()
        conn = sqlite3.connect(path)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            db._apply_cache_schema(conn)
            conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(name TEXT PRIMARY KEY, applied_at_utc TEXT NOT NULL)"
            )
            for name in (*_PRIOR_CHAIN_THROUGH_035,
                         "036_codex_quota_window_identity_index",
                         "037_codex_quota_change_ledger",
                         "038_codex_session_files_ingest_complete",
                         "039_codex_quota_observed_model_backfill",
                         "040_codex_quota_physical_group_index",
                         "041_codex_quota_unresolved_model_index",
                         "042_codex_entries_root_path_index",
                         "043_codex_window_attributions",
                         "044_codex_accounting_change_ledger",
                         "045_conversation_render_revision_columns",
                         "046_codex_source_file_identity",
                         "047_spill_free_read_paths",
                         "048_codex_quota_physical_group_order"):
                conn.execute(
                    "INSERT INTO schema_migrations(name, applied_at_utc) "
                    "VALUES (?, ?)",
                    (name, _TS_PUBLIC_5),
                )
            conn.execute(
                "INSERT INTO codex_session_files "
                "(path, size_bytes, mtime_ns, last_byte_offset, "
                " last_ingested_at) VALUES (?,?,?,?,?)",
                ("/fixtures/codex/sessions/2026/10/14/rollout.jsonl",
                 512, 1700000000000000000, 512, _TS_PUBLIC_5),
            )
            for table in db._CODEX_968_CACHE_TABLES:
                conn.execute(f"DROP TABLE IF EXISTS {table}")
            for column, _decl in reversed(
                    db._CODEX_CONTAINER_CURSOR_COLUMNS
                    + db._CODEX_CONTAINER_CACHE_ONLY_COLUMNS):
                conn.execute(
                    f"ALTER TABLE codex_session_files DROP COLUMN {column}")
            conn.execute("PRAGMA user_version=48")
            conn.commit()
        finally:
            conn.close()

    def _build_post(src: Path, dst: Path) -> None:
        if dst.exists():
            dst.unlink()
        import shutil
        shutil.copy(src, dst)
        register_fixture_db(dst)
        db = _load_cctally_for_fixture()
        conn = sqlite3.connect(dst)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            _cache_handler(db, migration)(conn)
            conn.execute(
                "INSERT INTO schema_migrations(name, applied_at_utc) "
                "VALUES (?, ?)",
                (migration, _TS_PUBLIC_5),
            )
            conn.execute("PRAGMA user_version=49")
            conn.commit()
        finally:
            conn.close()

    _build_pre(pre)
    _build_post(pre, post)


#: #944: the pinned instant of the 050 golden's export (decision time, chunk
#: time and the scratch journal's segment).
_TS_944 = "2026-10-29T12:00:00Z"


def build_per_migration_050_preserve_claude_cost_attribution(
        scenario_dir: Path) -> None:
    """Per-migration goldens for #944's U1 export of existing Claude stamps.

    ``pre.sqlite`` is a genuine 049-head install: the current schema apply
    delivers the attribution tables, the link column and its two partial
    indexes, so all are removed again. It holds three pre-upgrade rows -- a
    keyed row stamped with a real account, a keyed stably-absent (NULL) row,
    and a row lacking an id stamped with the real account (the legacy
    projection form). ``post.sqlite`` is that store after the handler, run
    against a scratch journal with every clock pinned: each row keeps its
    stamp and is linked to a ``preserved_history`` decision.
    """
    import contextlib
    import datetime as dt
    import os
    import shutil
    import tempfile

    scenario_dir.mkdir(parents=True, exist_ok=True)
    pre = scenario_dir / "pre.sqlite"
    post = scenario_dir / "post.sqlite"
    migration = "050_preserve_claude_cost_attribution"
    account = "a" * 32
    pinned = dt.datetime(2026, 10, 29, 12, 0, tzinfo=dt.timezone.utc)

    def _build_pre(path: Path) -> None:
        if path.exists():
            path.unlink()
        register_fixture_db(path)
        db = _load_cctally_for_fixture()
        conn = sqlite3.connect(path)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            db._apply_cache_schema(conn)
            conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(name TEXT PRIMARY KEY, applied_at_utc TEXT NOT NULL)"
            )
            for name in (*_PRIOR_CHAIN_THROUGH_035,
                         "036_codex_quota_window_identity_index",
                         "037_codex_quota_change_ledger",
                         "038_codex_session_files_ingest_complete",
                         "039_codex_quota_observed_model_backfill",
                         "040_codex_quota_physical_group_index",
                         "041_codex_quota_unresolved_model_index",
                         "042_codex_entries_root_path_index",
                         "043_codex_window_attributions",
                         "044_codex_accounting_change_ledger",
                         "045_conversation_render_revision_columns",
                         "046_codex_source_file_identity",
                         "047_spill_free_read_paths",
                         "048_codex_quota_physical_group_order",
                         "049_codex_rollout_containers"):
                conn.execute(
                    "INSERT INTO schema_migrations(name, applied_at_utc) "
                    "VALUES (?, ?)",
                    (name, _TS_PUBLIC_5),
                )
            # A pre-050 store predates 055's revisions too, and their link
            # triggers name the decisions table and the link column.
            for name in db.CLAUDE_ATTRIBUTION_REVISION_TRIGGERS:
                conn.execute(f"DROP TRIGGER IF EXISTS {name}")
            conn.execute(
                f"DROP TABLE IF EXISTS {db.CLAUDE_ATTRIBUTION_REVISION_TABLE}")
            conn.execute(
                "DELETE FROM cache_meta WHERE key = ?",
                (db.CLAUDE_ATTRIBUTION_REVISION_GENERATION_KEY,))
            conn.execute("DROP INDEX IF EXISTS idx_entries_attr_unlinked")
            conn.execute("DROP INDEX IF EXISTS idx_entries_attr_nonkeyed")
            for table in db._CLAUDE_ATTRIBUTION_CACHE_TABLES:
                conn.execute(f"DROP TABLE IF EXISTS {table}")
            conn.execute(
                "ALTER TABLE session_entries DROP COLUMN "
                "attribution_decision_key")
            conn.executemany(
                "INSERT INTO session_entries (source_path, line_offset,"
                " timestamp_utc, model, msg_id, req_id, input_tokens,"
                " output_tokens, cache_create_tokens, cache_read_tokens,"
                " speed, cost_usd_raw, cache_create_1h_tokens,"
                " cache_create_5m_tokens, account_key)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                [
                    ("/fixtures/claude/projects/p/s1.jsonl", 0,
                     "2026-10-01T10:00:00+00:00", "claude-sonnet-4-5",
                     "msg-1", "req-1", 1000, 500, 0, 0, "standard", None,
                     0, 0, account),
                    ("/fixtures/claude/projects/p/s1.jsonl", 600,
                     "2026-10-01T10:05:00+00:00", "claude-sonnet-4-5",
                     "msg-2", "req-2", 1000, 300, 0, 0, "standard", None,
                     0, 0, None),
                    ("/fixtures/claude/projects/p/s1.jsonl", 1200,
                     "2026-10-01T10:10:00+00:00", "claude-sonnet-4-5",
                     None, None, 1000, 200, 100, 0, None, None, None, None,
                     account),
                ],
            )
            conn.execute("PRAGMA user_version=49")
            conn.commit()
        finally:
            conn.close()

    @contextlib.contextmanager
    def _scratch_runtime():
        """Point every runtime path at a scratch data dir and pin the
        clocks, so the export journals into throwaway segments and the
        decisions it records are byte-stable."""
        import _cctally_core as core
        import _cctally_journal as jr
        scratch = Path(tempfile.mkdtemp(prefix="cctally-050-golden-"))
        saved_env = {k: os.environ.get(k) for k in (
            "CCTALLY_DATA_DIR", "HOME")}
        db = sys.modules["_cctally_db"]
        saved = (core.now_utc_iso, db.now_utc_iso, jr._utc_now)
        os.environ["CCTALLY_DATA_DIR"] = str(scratch / "data")
        os.environ["HOME"] = str(scratch / "home")
        (scratch / "home").mkdir()
        core._init_paths_from_env()
        core.now_utc_iso = db.now_utc_iso = lambda now_utc=None: _TS_944
        jr._utc_now = lambda: pinned
        try:
            yield
        finally:
            core.now_utc_iso, db.now_utc_iso, jr._utc_now = saved
            for key, value in saved_env.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
            core._init_paths_from_env()
            shutil.rmtree(scratch, ignore_errors=True)

    def _build_post(src: Path, dst: Path) -> None:
        if dst.exists():
            dst.unlink()
        shutil.copy(src, dst)
        register_fixture_db(dst)
        db = _load_cctally_for_fixture()
        with _scratch_runtime():
            conn = sqlite3.connect(dst)
            try:
                conn.execute("PRAGMA journal_mode=WAL")
                _cache_handler(db, migration)(conn)
                conn.execute(
                    "INSERT INTO schema_migrations(name, applied_at_utc) "
                    "VALUES (?, ?)",
                    (migration, _TS_PUBLIC_5),
                )
                conn.execute("PRAGMA user_version=50")
                conn.commit()
            finally:
                conn.close()

    _build_pre(pre)
    _build_post(pre, post)



def build_per_migration_051_codex_retained_identities(scenario_dir: Path) -> None:
    """Per-migration goldens for #927's retained-identity inventory.

    ``pre.sqlite`` is a genuine 050-head install: the current schema apply
    creates the inventory table, its expression index and its eight triggers,
    so all are removed again with the state key. It holds a Codex cursor row
    and one accounting row, so ``post.sqlite`` records ``bootstrap:files:0``
    over an empty table: the handler never scans history.
    """
    scenario_dir.mkdir(parents=True, exist_ok=True)
    pre = scenario_dir / "pre.sqlite"
    post = scenario_dir / "post.sqlite"
    migration = "051_codex_retained_identities"

    def _build_pre(path: Path) -> None:
        if path.exists():
            path.unlink()
        register_fixture_db(path)
        db = _load_cctally_for_fixture()
        conn = sqlite3.connect(path)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            db._apply_cache_schema(conn)
            conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(name TEXT PRIMARY KEY, applied_at_utc TEXT NOT NULL)"
            )
            for name in (*_PRIOR_CHAIN_THROUGH_035,
                         "036_codex_quota_window_identity_index",
                         "037_codex_quota_change_ledger",
                         "038_codex_session_files_ingest_complete",
                         "039_codex_quota_observed_model_backfill",
                         "040_codex_quota_physical_group_index",
                         "041_codex_quota_unresolved_model_index",
                         "042_codex_entries_root_path_index",
                         "043_codex_window_attributions",
                         "044_codex_accounting_change_ledger",
                         "045_conversation_render_revision_columns",
                         "046_codex_source_file_identity",
                         "047_spill_free_read_paths",
                         "048_codex_quota_physical_group_order",
                         "049_codex_rollout_containers",
                         "050_preserve_claude_cost_attribution"):
                conn.execute(
                    "INSERT INTO schema_migrations(name, applied_at_utc) "
                    "VALUES (?, ?)",
                    (name, _TS_PUBLIC_5),
                )
            for kind, name in reversed(db._CODEX_RETAINED_IDENTITY_OBJECTS):
                if kind == "trigger":
                    conn.execute(f"DROP TRIGGER IF EXISTS {name}")
            conn.execute("DROP TABLE IF EXISTS codex_retained_identities")
            conn.execute(
                "DELETE FROM cache_meta WHERE key='codex_identity_inventory'")
            conn.execute(
                "INSERT INTO codex_session_files "
                "(path, size_bytes, mtime_ns, last_byte_offset, "
                " last_ingested_at, source_root_key) VALUES (?,?,?,?,?,?)",
                ("/fixtures/codex/sessions/2026/10/31/rollout.jsonl",
                 512, 1700000000000000000, 512, _TS_PUBLIC_5, "rk-fixture"),
            )
            conn.execute(
                "INSERT INTO codex_session_entries "
                "(source_path, line_offset, timestamp_utc, session_id, model, "
                " source_root_key) VALUES (?,?,?,?,?,?)",
                ("/fixtures/codex/sessions/2026/10/31/rollout.jsonl", 0,
                 "2026-10-31T10:00:00+00:00", "session-fixture",
                 "gpt-5.3-codex", "rk-fixture"),
            )
            conn.execute("PRAGMA user_version=50")
            conn.commit()
        finally:
            conn.close()

    def _build_post(src: Path, dst: Path) -> None:
        if dst.exists():
            dst.unlink()
        import shutil
        shutil.copy(src, dst)
        register_fixture_db(dst)
        db = _load_cctally_for_fixture()
        conn = sqlite3.connect(dst)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            _cache_handler(db, migration)(conn)
            conn.execute(
                "INSERT INTO schema_migrations(name, applied_at_utc) "
                "VALUES (?, ?)",
                (migration, _TS_PUBLIC_5),
            )
            conn.execute("PRAGMA user_version=51")
            conn.commit()
        finally:
            conn.close()

    _build_pre(pre)
    _build_post(pre, post)


#: #971: the twelve trigger bodies a head-51 store carries, frozen from the
#: 051 golden as SQLite stored them. The 052 pre fixture installs them in
#: place of the current bodies; never regenerate them from the schema apply.
_HEAD_51_CODEX_TRIGGER_SQL: "dict[str, str]" = {
    "trg_codex_accounting_del": """CREATE TRIGGER trg_codex_accounting_del
        AFTER DELETE ON codex_session_entries
        WHEN NOT EXISTS (
            SELECT 1 FROM cache_meta
             WHERE key='codex_accounting_bulk_clear'
        )
        BEGIN
            UPDATE cache_meta SET value=CAST(value AS INTEGER) + 1 WHERE key='codex_accounting_mutation_seq';
            INSERT OR IGNORE INTO codex_accounting_change_log
                (mutation_seq, change_kind, source_root_key, source_path)
            SELECT CAST(value AS INTEGER), 'path',
                   COALESCE(OLD.source_root_key, ''), OLD.source_path
              FROM cache_meta
             WHERE key='codex_accounting_mutation_seq';
        END""",
    "trg_codex_accounting_file_del": """CREATE TRIGGER trg_codex_accounting_file_del
        AFTER DELETE ON codex_session_files
        WHEN EXISTS (
            SELECT 1 FROM codex_session_entries AS entries
             WHERE entries.source_root_key = OLD.source_root_key
               AND entries.source_path = OLD.path
        )
        BEGIN
            UPDATE cache_meta SET value=CAST(value AS INTEGER) + 1 WHERE key='codex_accounting_mutation_seq';
            INSERT OR IGNORE INTO codex_accounting_change_log
                (mutation_seq, change_kind, source_root_key, source_path)
            SELECT CAST(value AS INTEGER), 'path',
                   COALESCE(OLD.source_root_key, ''), OLD.path
              FROM cache_meta
             WHERE key='codex_accounting_mutation_seq';
        END""",
    "trg_codex_accounting_file_ins": """CREATE TRIGGER trg_codex_accounting_file_ins
        AFTER INSERT ON codex_session_files
        WHEN EXISTS (
            SELECT 1 FROM codex_session_entries AS entries
             WHERE entries.source_root_key = NEW.source_root_key
               AND entries.source_path = NEW.path
        )
        BEGIN
            UPDATE cache_meta SET value=CAST(value AS INTEGER) + 1 WHERE key='codex_accounting_mutation_seq';
            INSERT OR IGNORE INTO codex_accounting_change_log
                (mutation_seq, change_kind, source_root_key, source_path)
            SELECT CAST(value AS INTEGER), 'path',
                   COALESCE(NEW.source_root_key, ''), NEW.path
              FROM cache_meta
             WHERE key='codex_accounting_mutation_seq';
        END""",
    "trg_codex_accounting_file_upd": """CREATE TRIGGER trg_codex_accounting_file_upd
        AFTER UPDATE OF path, source_root_key, last_native_thread_id
          ON codex_session_files
        WHEN (OLD.path IS NOT NEW.path OR OLD.source_root_key IS NOT NEW.source_root_key OR OLD.last_native_thread_id IS NOT NEW.last_native_thread_id)
         AND (EXISTS (
            SELECT 1 FROM codex_session_entries AS entries
             WHERE entries.source_root_key = OLD.source_root_key
               AND entries.source_path = OLD.path
        ) OR EXISTS (
            SELECT 1 FROM codex_session_entries AS entries
             WHERE entries.source_root_key = NEW.source_root_key
               AND entries.source_path = NEW.path
        ))
        BEGIN
            UPDATE cache_meta SET value=CAST(value AS INTEGER) + 1 WHERE key='codex_accounting_mutation_seq';
            INSERT OR IGNORE INTO codex_accounting_change_log
                (mutation_seq, change_kind, source_root_key, source_path)
            SELECT CAST(meta.value AS INTEGER), 'path',
                   COALESCE(OLD.source_root_key, ''), OLD.path
              FROM cache_meta AS meta
             WHERE meta.key='codex_accounting_mutation_seq'
               AND EXISTS (
            SELECT 1 FROM codex_session_entries AS entries
             WHERE entries.source_root_key = OLD.source_root_key
               AND entries.source_path = OLD.path
        )
            UNION
            SELECT CAST(meta.value AS INTEGER), 'path',
                   COALESCE(NEW.source_root_key, ''), NEW.path
              FROM cache_meta AS meta
             WHERE meta.key='codex_accounting_mutation_seq'
               AND EXISTS (
            SELECT 1 FROM codex_session_entries AS entries
             WHERE entries.source_root_key = NEW.source_root_key
               AND entries.source_path = NEW.path
        );
        END""",
    "trg_codex_accounting_ins": """CREATE TRIGGER trg_codex_accounting_ins
        AFTER INSERT ON codex_session_entries
        WHEN NOT EXISTS (
            SELECT 1 FROM cache_meta
             WHERE key='codex_accounting_bulk_clear'
        )
        BEGIN
            UPDATE cache_meta SET value=CAST(value AS INTEGER) + 1 WHERE key='codex_accounting_mutation_seq';
            INSERT OR IGNORE INTO codex_accounting_change_log
                (mutation_seq, change_kind, source_root_key, source_path)
            SELECT CAST(value AS INTEGER), 'path',
                   COALESCE(NEW.source_root_key, ''), NEW.source_path
              FROM cache_meta
             WHERE key='codex_accounting_mutation_seq';
        END""",
    "trg_codex_accounting_thread_del": """CREATE TRIGGER trg_codex_accounting_thread_del
        AFTER DELETE ON codex_conversation_threads
        WHEN EXISTS (
            SELECT DISTINCT entries.source_root_key, entries.source_path
              FROM codex_session_entries AS entries
              LEFT JOIN codex_session_files AS files
                ON files.source_root_key = entries.source_root_key
               AND files.path = entries.source_path
             WHERE (
                    entries.source_root_key = OLD.source_root_key
                AND entries.conversation_key = OLD.conversation_key
             ) OR (
                    files.source_root_key = OLD.source_root_key
                AND files.last_native_thread_id = OLD.native_thread_id
             )
        )
        BEGIN
            UPDATE cache_meta SET value=CAST(value AS INTEGER) + 1 WHERE key='codex_accounting_mutation_seq';
            INSERT OR IGNORE INTO codex_accounting_change_log
                (mutation_seq, change_kind, source_root_key, source_path)
            SELECT CAST(meta.value AS INTEGER), 'path', paths.source_root_key,
                   paths.source_path
              FROM (
            SELECT DISTINCT entries.source_root_key, entries.source_path
              FROM codex_session_entries AS entries
              LEFT JOIN codex_session_files AS files
                ON files.source_root_key = entries.source_root_key
               AND files.path = entries.source_path
             WHERE (
                    entries.source_root_key = OLD.source_root_key
                AND entries.conversation_key = OLD.conversation_key
             ) OR (
                    files.source_root_key = OLD.source_root_key
                AND files.last_native_thread_id = OLD.native_thread_id
             )
        ) AS paths
              JOIN cache_meta AS meta
                ON meta.key='codex_accounting_mutation_seq';
        END""",
    "trg_codex_accounting_thread_ins": """CREATE TRIGGER trg_codex_accounting_thread_ins
        AFTER INSERT ON codex_conversation_threads
        WHEN EXISTS (
            SELECT DISTINCT entries.source_root_key, entries.source_path
              FROM codex_session_entries AS entries
              LEFT JOIN codex_session_files AS files
                ON files.source_root_key = entries.source_root_key
               AND files.path = entries.source_path
             WHERE (
                    entries.source_root_key = NEW.source_root_key
                AND entries.conversation_key = NEW.conversation_key
             ) OR (
                    files.source_root_key = NEW.source_root_key
                AND files.last_native_thread_id = NEW.native_thread_id
             )
        )
        BEGIN
            UPDATE cache_meta SET value=CAST(value AS INTEGER) + 1 WHERE key='codex_accounting_mutation_seq';
            INSERT OR IGNORE INTO codex_accounting_change_log
                (mutation_seq, change_kind, source_root_key, source_path)
            SELECT CAST(meta.value AS INTEGER), 'path', paths.source_root_key,
                   paths.source_path
              FROM (
            SELECT DISTINCT entries.source_root_key, entries.source_path
              FROM codex_session_entries AS entries
              LEFT JOIN codex_session_files AS files
                ON files.source_root_key = entries.source_root_key
               AND files.path = entries.source_path
             WHERE (
                    entries.source_root_key = NEW.source_root_key
                AND entries.conversation_key = NEW.conversation_key
             ) OR (
                    files.source_root_key = NEW.source_root_key
                AND files.last_native_thread_id = NEW.native_thread_id
             )
        ) AS paths
              JOIN cache_meta AS meta
                ON meta.key='codex_accounting_mutation_seq';
        END""",
    "trg_codex_accounting_thread_upd": """CREATE TRIGGER trg_codex_accounting_thread_upd
        AFTER UPDATE OF conversation_key, source_root_key, native_thread_id,
                        cwd, git_json, last_seen_utc
          ON codex_conversation_threads
        WHEN (OLD.conversation_key IS NOT NEW.conversation_key OR OLD.source_root_key IS NOT NEW.source_root_key OR OLD.native_thread_id IS NOT NEW.native_thread_id OR OLD.cwd IS NOT NEW.cwd OR OLD.git_json IS NOT NEW.git_json OR OLD.last_seen_utc IS NOT NEW.last_seen_utc)
         AND (EXISTS (
            SELECT DISTINCT entries.source_root_key, entries.source_path
              FROM codex_session_entries AS entries
              LEFT JOIN codex_session_files AS files
                ON files.source_root_key = entries.source_root_key
               AND files.path = entries.source_path
             WHERE (
                    entries.source_root_key = OLD.source_root_key
                AND entries.conversation_key = OLD.conversation_key
             ) OR (
                    files.source_root_key = OLD.source_root_key
                AND files.last_native_thread_id = OLD.native_thread_id
             )
        ) OR EXISTS (
            SELECT DISTINCT entries.source_root_key, entries.source_path
              FROM codex_session_entries AS entries
              LEFT JOIN codex_session_files AS files
                ON files.source_root_key = entries.source_root_key
               AND files.path = entries.source_path
             WHERE (
                    entries.source_root_key = NEW.source_root_key
                AND entries.conversation_key = NEW.conversation_key
             ) OR (
                    files.source_root_key = NEW.source_root_key
                AND files.last_native_thread_id = NEW.native_thread_id
             )
        ))
        BEGIN
            UPDATE cache_meta SET value=CAST(value AS INTEGER) + 1 WHERE key='codex_accounting_mutation_seq';
            INSERT OR IGNORE INTO codex_accounting_change_log
                (mutation_seq, change_kind, source_root_key, source_path)
            SELECT CAST(meta.value AS INTEGER), 'path', paths.source_root_key,
                   paths.source_path
              FROM (
            SELECT DISTINCT entries.source_root_key, entries.source_path
              FROM codex_session_entries AS entries
              LEFT JOIN codex_session_files AS files
                ON files.source_root_key = entries.source_root_key
               AND files.path = entries.source_path
             WHERE (
                    entries.source_root_key = OLD.source_root_key
                AND entries.conversation_key = OLD.conversation_key
             ) OR (
                    files.source_root_key = OLD.source_root_key
                AND files.last_native_thread_id = OLD.native_thread_id
             )
        ) AS paths
              JOIN cache_meta AS meta
                ON meta.key='codex_accounting_mutation_seq'
            UNION
            SELECT CAST(meta.value AS INTEGER), 'path', paths.source_root_key,
                   paths.source_path
              FROM (
            SELECT DISTINCT entries.source_root_key, entries.source_path
              FROM codex_session_entries AS entries
              LEFT JOIN codex_session_files AS files
                ON files.source_root_key = entries.source_root_key
               AND files.path = entries.source_path
             WHERE (
                    entries.source_root_key = NEW.source_root_key
                AND entries.conversation_key = NEW.conversation_key
             ) OR (
                    files.source_root_key = NEW.source_root_key
                AND files.last_native_thread_id = NEW.native_thread_id
             )
        ) AS paths
              JOIN cache_meta AS meta
                ON meta.key='codex_accounting_mutation_seq';
        END""",
    "trg_codex_accounting_upd": """CREATE TRIGGER trg_codex_accounting_upd
        AFTER UPDATE OF source_path, source_root_key, timestamp_utc, session_id, model, input_tokens, cached_input_tokens, output_tokens, reasoning_output_tokens, total_tokens, account_key, conversation_key ON codex_session_entries
        WHEN (OLD.source_path IS NOT NEW.source_path OR OLD.source_root_key IS NOT NEW.source_root_key OR OLD.timestamp_utc IS NOT NEW.timestamp_utc OR OLD.session_id IS NOT NEW.session_id OR OLD.model IS NOT NEW.model OR OLD.input_tokens IS NOT NEW.input_tokens OR OLD.cached_input_tokens IS NOT NEW.cached_input_tokens OR OLD.output_tokens IS NOT NEW.output_tokens OR OLD.reasoning_output_tokens IS NOT NEW.reasoning_output_tokens OR OLD.total_tokens IS NOT NEW.total_tokens OR OLD.account_key IS NOT NEW.account_key OR OLD.conversation_key IS NOT NEW.conversation_key) AND NOT EXISTS (
            SELECT 1 FROM cache_meta
             WHERE key='codex_accounting_bulk_clear'
        )
        BEGIN
            UPDATE cache_meta SET value=CAST(value AS INTEGER) + 1 WHERE key='codex_accounting_mutation_seq';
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
        END""",
    "trg_qws_latest_del": """CREATE TRIGGER trg_qws_latest_del
        AFTER DELETE ON quota_window_snapshots
        WHEN OLD.source='codex' AND OLD.source_root_key IS NOT NULL AND trim(coalesce(OLD.source, '')) <> '' AND trim(coalesce(OLD.source_root_key, '')) <> '' AND trim(coalesce(OLD.source_path, '')) <> '' AND trim(coalesce(OLD.captured_at_utc, '')) <> '' AND trim(coalesce(OLD.observed_slot, '')) <> '' AND trim(coalesce(OLD.logical_limit_key, '')) <> '' AND trim(coalesce(OLD.resets_at_utc, '')) <> '' AND unixepoch(OLD.captured_at_utc) IS NOT NULL AND unixepoch(OLD.resets_at_utc) IS NOT NULL
        BEGIN
            DELETE FROM codex_quota_partition_latest WHERE k_source_root_key = quote(OLD.source_root_key) AND k_logical_limit_key = quote(OLD.logical_limit_key) AND k_observed_slot = quote(OLD.observed_slot) AND k_window_minutes = quote(OLD.window_minutes) AND k_limit_id = quote(OLD.limit_id) AND k_limit_name = quote(OLD.limit_name) AND k_observed_model = quote(OLD.observed_model) AND k_account_key = quote(OLD.account_key) AND k_reset_anchor = quote(COALESCE(OLD.canonical_resets_at_utc, OLD.resets_at_utc)) AND latest_capture_epoch = unixepoch(OLD.captured_at_utc);
            INSERT INTO codex_quota_partition_latest (k_source_root_key, k_logical_limit_key, k_observed_slot, k_window_minutes, k_limit_id, k_limit_name, k_observed_model, k_account_key, k_reset_anchor, latest_capture_epoch) SELECT quote(OLD.source_root_key), quote(OLD.logical_limit_key), quote(OLD.observed_slot), quote(OLD.window_minutes), quote(OLD.limit_id), quote(OLD.limit_name), quote(OLD.observed_model), quote(OLD.account_key), quote(COALESCE(OLD.canonical_resets_at_utc, OLD.resets_at_utc)), latest FROM (SELECT MAX(unixepoch(captured_at_utc)) AS latest FROM quota_window_snapshots WHERE source='codex' AND source_root_key IS NOT NULL AND trim(coalesce(source, '')) <> '' AND trim(coalesce(source_root_key, '')) <> '' AND trim(coalesce(source_path, '')) <> '' AND trim(coalesce(captured_at_utc, '')) <> '' AND trim(coalesce(observed_slot, '')) <> '' AND trim(coalesce(logical_limit_key, '')) <> '' AND trim(coalesce(resets_at_utc, '')) <> '' AND unixepoch(captured_at_utc) IS NOT NULL AND unixepoch(resets_at_utc) IS NOT NULL AND quote(source_root_key) = quote(OLD.source_root_key) AND quote(logical_limit_key) = quote(OLD.logical_limit_key) AND quote(observed_slot) = quote(OLD.observed_slot) AND quote(window_minutes) = quote(OLD.window_minutes) AND quote(limit_id) = quote(OLD.limit_id) AND quote(limit_name) = quote(OLD.limit_name) AND quote(observed_model) = quote(OLD.observed_model) AND quote(account_key) = quote(OLD.account_key) AND quote(COALESCE(canonical_resets_at_utc, resets_at_utc)) = quote(COALESCE(OLD.canonical_resets_at_utc, OLD.resets_at_utc))) WHERE latest IS NOT NULL AND NOT EXISTS (SELECT 1 FROM codex_quota_partition_latest WHERE k_source_root_key = quote(OLD.source_root_key) AND k_logical_limit_key = quote(OLD.logical_limit_key) AND k_observed_slot = quote(OLD.observed_slot) AND k_window_minutes = quote(OLD.window_minutes) AND k_limit_id = quote(OLD.limit_id) AND k_limit_name = quote(OLD.limit_name) AND k_observed_model = quote(OLD.observed_model) AND k_account_key = quote(OLD.account_key) AND k_reset_anchor = quote(COALESCE(OLD.canonical_resets_at_utc, OLD.resets_at_utc)));
        END""",
    "trg_qws_latest_ins": """CREATE TRIGGER trg_qws_latest_ins
        AFTER INSERT ON quota_window_snapshots
        WHEN NEW.source='codex' AND NEW.source_root_key IS NOT NULL AND trim(coalesce(NEW.source, '')) <> '' AND trim(coalesce(NEW.source_root_key, '')) <> '' AND trim(coalesce(NEW.source_path, '')) <> '' AND trim(coalesce(NEW.captured_at_utc, '')) <> '' AND trim(coalesce(NEW.observed_slot, '')) <> '' AND trim(coalesce(NEW.logical_limit_key, '')) <> '' AND trim(coalesce(NEW.resets_at_utc, '')) <> '' AND unixepoch(NEW.captured_at_utc) IS NOT NULL AND unixepoch(NEW.resets_at_utc) IS NOT NULL
        BEGIN
            DELETE FROM codex_quota_partition_latest WHERE k_source_root_key = quote(NEW.source_root_key) AND k_logical_limit_key = quote(NEW.logical_limit_key) AND k_observed_slot = quote(NEW.observed_slot) AND k_window_minutes = quote(NEW.window_minutes) AND k_limit_id = quote(NEW.limit_id) AND k_limit_name = quote(NEW.limit_name) AND k_observed_model = quote(NEW.observed_model) AND k_account_key = quote(NEW.account_key) AND k_reset_anchor = quote(COALESCE(NEW.canonical_resets_at_utc, NEW.resets_at_utc)) AND latest_capture_epoch < unixepoch(NEW.captured_at_utc);
            INSERT INTO codex_quota_partition_latest (k_source_root_key, k_logical_limit_key, k_observed_slot, k_window_minutes, k_limit_id, k_limit_name, k_observed_model, k_account_key, k_reset_anchor, latest_capture_epoch) SELECT quote(NEW.source_root_key), quote(NEW.logical_limit_key), quote(NEW.observed_slot), quote(NEW.window_minutes), quote(NEW.limit_id), quote(NEW.limit_name), quote(NEW.observed_model), quote(NEW.account_key), quote(COALESCE(NEW.canonical_resets_at_utc, NEW.resets_at_utc)), unixepoch(NEW.captured_at_utc) WHERE NOT EXISTS (SELECT 1 FROM codex_quota_partition_latest WHERE k_source_root_key = quote(NEW.source_root_key) AND k_logical_limit_key = quote(NEW.logical_limit_key) AND k_observed_slot = quote(NEW.observed_slot) AND k_window_minutes = quote(NEW.window_minutes) AND k_limit_id = quote(NEW.limit_id) AND k_limit_name = quote(NEW.limit_name) AND k_observed_model = quote(NEW.observed_model) AND k_account_key = quote(NEW.account_key) AND k_reset_anchor = quote(COALESCE(NEW.canonical_resets_at_utc, NEW.resets_at_utc)));
        END""",
    "trg_qws_latest_upd": """CREATE TRIGGER trg_qws_latest_upd
        AFTER UPDATE OF source, source_root_key, source_path, captured_at_utc, observed_slot, logical_limit_key, resets_at_utc, canonical_resets_at_utc, window_minutes, limit_id, limit_name, observed_model, account_key ON quota_window_snapshots
        WHEN OLD.source = 'codex' OR NEW.source = 'codex'
        BEGIN
            DELETE FROM codex_quota_partition_latest WHERE k_source_root_key = quote(OLD.source_root_key) AND k_logical_limit_key = quote(OLD.logical_limit_key) AND k_observed_slot = quote(OLD.observed_slot) AND k_window_minutes = quote(OLD.window_minutes) AND k_limit_id = quote(OLD.limit_id) AND k_limit_name = quote(OLD.limit_name) AND k_observed_model = quote(OLD.observed_model) AND k_account_key = quote(OLD.account_key) AND k_reset_anchor = quote(COALESCE(OLD.canonical_resets_at_utc, OLD.resets_at_utc));
            INSERT INTO codex_quota_partition_latest (k_source_root_key, k_logical_limit_key, k_observed_slot, k_window_minutes, k_limit_id, k_limit_name, k_observed_model, k_account_key, k_reset_anchor, latest_capture_epoch) SELECT quote(OLD.source_root_key), quote(OLD.logical_limit_key), quote(OLD.observed_slot), quote(OLD.window_minutes), quote(OLD.limit_id), quote(OLD.limit_name), quote(OLD.observed_model), quote(OLD.account_key), quote(COALESCE(OLD.canonical_resets_at_utc, OLD.resets_at_utc)), latest FROM (SELECT MAX(unixepoch(captured_at_utc)) AS latest FROM quota_window_snapshots WHERE source='codex' AND source_root_key IS NOT NULL AND trim(coalesce(source, '')) <> '' AND trim(coalesce(source_root_key, '')) <> '' AND trim(coalesce(source_path, '')) <> '' AND trim(coalesce(captured_at_utc, '')) <> '' AND trim(coalesce(observed_slot, '')) <> '' AND trim(coalesce(logical_limit_key, '')) <> '' AND trim(coalesce(resets_at_utc, '')) <> '' AND unixepoch(captured_at_utc) IS NOT NULL AND unixepoch(resets_at_utc) IS NOT NULL AND quote(source_root_key) = quote(OLD.source_root_key) AND quote(logical_limit_key) = quote(OLD.logical_limit_key) AND quote(observed_slot) = quote(OLD.observed_slot) AND quote(window_minutes) = quote(OLD.window_minutes) AND quote(limit_id) = quote(OLD.limit_id) AND quote(limit_name) = quote(OLD.limit_name) AND quote(observed_model) = quote(OLD.observed_model) AND quote(account_key) = quote(OLD.account_key) AND quote(COALESCE(canonical_resets_at_utc, resets_at_utc)) = quote(COALESCE(OLD.canonical_resets_at_utc, OLD.resets_at_utc))) WHERE latest IS NOT NULL;
            DELETE FROM codex_quota_partition_latest WHERE k_source_root_key = quote(NEW.source_root_key) AND k_logical_limit_key = quote(NEW.logical_limit_key) AND k_observed_slot = quote(NEW.observed_slot) AND k_window_minutes = quote(NEW.window_minutes) AND k_limit_id = quote(NEW.limit_id) AND k_limit_name = quote(NEW.limit_name) AND k_observed_model = quote(NEW.observed_model) AND k_account_key = quote(NEW.account_key) AND k_reset_anchor = quote(COALESCE(NEW.canonical_resets_at_utc, NEW.resets_at_utc));
            INSERT INTO codex_quota_partition_latest (k_source_root_key, k_logical_limit_key, k_observed_slot, k_window_minutes, k_limit_id, k_limit_name, k_observed_model, k_account_key, k_reset_anchor, latest_capture_epoch) SELECT quote(NEW.source_root_key), quote(NEW.logical_limit_key), quote(NEW.observed_slot), quote(NEW.window_minutes), quote(NEW.limit_id), quote(NEW.limit_name), quote(NEW.observed_model), quote(NEW.account_key), quote(COALESCE(NEW.canonical_resets_at_utc, NEW.resets_at_utc)), latest FROM (SELECT MAX(unixepoch(captured_at_utc)) AS latest FROM quota_window_snapshots WHERE source='codex' AND source_root_key IS NOT NULL AND trim(coalesce(source, '')) <> '' AND trim(coalesce(source_root_key, '')) <> '' AND trim(coalesce(source_path, '')) <> '' AND trim(coalesce(captured_at_utc, '')) <> '' AND trim(coalesce(observed_slot, '')) <> '' AND trim(coalesce(logical_limit_key, '')) <> '' AND trim(coalesce(resets_at_utc, '')) <> '' AND unixepoch(captured_at_utc) IS NOT NULL AND unixepoch(resets_at_utc) IS NOT NULL AND quote(source_root_key) = quote(NEW.source_root_key) AND quote(logical_limit_key) = quote(NEW.logical_limit_key) AND quote(observed_slot) = quote(NEW.observed_slot) AND quote(window_minutes) = quote(NEW.window_minutes) AND quote(limit_id) = quote(NEW.limit_id) AND quote(limit_name) = quote(NEW.limit_name) AND quote(observed_model) = quote(NEW.observed_model) AND quote(account_key) = quote(NEW.account_key) AND quote(COALESCE(canonical_resets_at_utc, resets_at_utc)) = quote(COALESCE(NEW.canonical_resets_at_utc, NEW.resets_at_utc))) WHERE latest IS NOT NULL;
        END""",
}


def build_per_migration_052_codex_delete_trigger_plans(scenario_dir: Path) -> None:
    """Per-migration goldens for #971's bounded delete-trigger plans.

    ``pre.sqlite`` is a 051-head install: the current schema apply creates the
    rewritten trigger bodies and ``idx_codex_files_root_thread``, so the index
    is dropped and the twelve accounting-ledger and partition-latest triggers
    are replaced by their frozen head-51 bodies BEFORE any row is written, so
    every seeded row went through the shipped triggers. It holds one entry,
    one thread whose alias file carries that entry, and one quota partition of
    three rows; ``post.sqlite`` is the handler's result, with the same rows.
    """
    scenario_dir.mkdir(parents=True, exist_ok=True)
    pre = scenario_dir / "pre.sqlite"
    post = scenario_dir / "post.sqlite"
    migration = "052_codex_delete_trigger_plans"
    rollout = "/fixtures/codex/sessions/2026/11/05/rollout.jsonl"

    def _build_pre(path: Path) -> None:
        if path.exists():
            path.unlink()
        register_fixture_db(path)
        db = _load_cctally_for_fixture()
        conn = sqlite3.connect(path)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            db._apply_cache_schema(conn)
            conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(name TEXT PRIMARY KEY, applied_at_utc TEXT NOT NULL)"
            )
            for name in (*_PRIOR_CHAIN_THROUGH_035,
                         "036_codex_quota_window_identity_index",
                         "037_codex_quota_change_ledger",
                         "038_codex_session_files_ingest_complete",
                         "039_codex_quota_observed_model_backfill",
                         "040_codex_quota_physical_group_index",
                         "041_codex_quota_unresolved_model_index",
                         "042_codex_entries_root_path_index",
                         "043_codex_window_attributions",
                         "044_codex_accounting_change_ledger",
                         "045_conversation_render_revision_columns",
                         "046_codex_source_file_identity",
                         "047_spill_free_read_paths",
                         "048_codex_quota_physical_group_order",
                         "049_codex_rollout_containers",
                         "050_preserve_claude_cost_attribution",
                         "051_codex_retained_identities"):
                conn.execute(
                    "INSERT INTO schema_migrations(name, applied_at_utc) "
                    "VALUES (?, ?)",
                    (name, _TS_PUBLIC_5),
                )
            conn.execute("DROP INDEX IF EXISTS idx_codex_files_root_thread")
            for name, sql in _HEAD_51_CODEX_TRIGGER_SQL.items():
                conn.execute(f"DROP TRIGGER IF EXISTS {name}")
                conn.execute(sql)
            conn.execute(
                "INSERT INTO codex_session_files "
                "(path, size_bytes, mtime_ns, last_byte_offset, "
                " last_ingested_at, last_native_thread_id, source_root_key) "
                "VALUES (?,?,?,?,?,?,?)",
                (rollout, 512, 1700000000000000000, 512, _TS_PUBLIC_5,
                 "native-fixture", "rk-fixture"),
            )
            conn.execute(
                "INSERT INTO codex_session_entries "
                "(source_path, line_offset, timestamp_utc, session_id, model, "
                " source_root_key, conversation_key) VALUES (?,?,?,?,?,?,?)",
                (rollout, 0, "2026-11-05T10:00:00+00:00", "session-fixture",
                 "gpt-5.3-codex", "rk-fixture", "conversation-fixture"),
            )
            conn.execute(
                "INSERT INTO codex_conversation_threads "
                "(conversation_key, source_root_key, native_thread_id, "
                " root_thread_id, source_path, cwd, git_json) "
                "VALUES (?,?,?,?,?,?,?)",
                ("conversation-fixture", "rk-fixture", "native-fixture",
                 "native-fixture", rollout, "/fixtures/project", "{}"),
            )
            for offset, minute in ((0, 0), (1, 5), (2, 10)):
                conn.execute(
                    "INSERT INTO quota_window_snapshots (source, "
                    " source_root_key, source_path, line_offset, "
                    " captured_at_utc, observed_slot, logical_limit_key, "
                    " limit_id, window_minutes, used_percent, resets_at_utc) "
                    "VALUES ('codex', 'rk-fixture', ?, ?, ?, 'primary', "
                    " 'codex:primary', 'codex', 300, ?, "
                    " '2026-11-05T15:00:00Z')",
                    (rollout, offset, f"2026-11-05T10:{minute:02d}:00Z",
                     10.0 + offset),
                )
            conn.execute("PRAGMA user_version=51")
            conn.commit()
        finally:
            conn.close()

    def _build_post(src: Path, dst: Path) -> None:
        if dst.exists():
            dst.unlink()
        import shutil
        shutil.copy(src, dst)
        register_fixture_db(dst)
        db = _load_cctally_for_fixture()
        conn = sqlite3.connect(dst)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            _cache_handler(db, migration)(conn)
            conn.execute(
                "INSERT INTO schema_migrations(name, applied_at_utc) "
                "VALUES (?, ?)",
                (migration, _TS_PUBLIC_5),
            )
            conn.execute("PRAGMA user_version=52")
            conn.commit()
        finally:
            conn.close()

    _build_pre(pre)
    _build_post(pre, post)


def build_per_migration_053_codex_reset_anchor_evidence(scenario_dir: Path) -> None:
    """Per-migration goldens for #1033's reset-anchor evidence summary.

    ``pre.sqlite`` is a 052-head install: the current schema apply creates the
    summary table, its stale index and its three triggers, so they are
    removed again with the two ``cache_meta`` keys BEFORE any quota row is
    written, exactly as a head-52 store never maintained them. It holds three
    in-scope Codex quota rows over two raw resets and one NULL-slot row, so
    ``post.sqlite`` records ``bootstrap`` over an empty summary: the handler
    never scans history.
    """
    scenario_dir.mkdir(parents=True, exist_ok=True)
    pre = scenario_dir / "pre.sqlite"
    post = scenario_dir / "post.sqlite"
    migration = "053_codex_reset_anchor_evidence"
    rollout = "/fixtures/codex/sessions/2026/11/06/rollout.jsonl"

    def _build_pre(path: Path) -> None:
        if path.exists():
            path.unlink()
        register_fixture_db(path)
        db = _load_cctally_for_fixture()
        conn = sqlite3.connect(path)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            db._apply_cache_schema(conn)
            conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(name TEXT PRIMARY KEY, applied_at_utc TEXT NOT NULL)"
            )
            for name in (*_PRIOR_CHAIN_THROUGH_035,
                         "036_codex_quota_window_identity_index",
                         "037_codex_quota_change_ledger",
                         "038_codex_session_files_ingest_complete",
                         "039_codex_quota_observed_model_backfill",
                         "040_codex_quota_physical_group_index",
                         "041_codex_quota_unresolved_model_index",
                         "042_codex_entries_root_path_index",
                         "043_codex_window_attributions",
                         "044_codex_accounting_change_ledger",
                         "045_conversation_render_revision_columns",
                         "046_codex_source_file_identity",
                         "047_spill_free_read_paths",
                         "048_codex_quota_physical_group_order",
                         "049_codex_rollout_containers",
                         "050_preserve_claude_cost_attribution",
                         "051_codex_retained_identities",
                         "052_codex_delete_trigger_plans"):
                conn.execute(
                    "INSERT INTO schema_migrations(name, applied_at_utc) "
                    "VALUES (?, ?)",
                    (name, _TS_PUBLIC_5),
                )
            for kind, name in reversed(db.CODEX_RESET_ANCHOR_EVIDENCE_OBJECTS):
                if kind == "trigger":
                    conn.execute(f"DROP TRIGGER IF EXISTS {name}")
            conn.execute("DROP TABLE IF EXISTS codex_reset_anchor_evidence")
            conn.execute(
                "DELETE FROM cache_meta WHERE key IN (?, ?)",
                (db.CODEX_RESET_ANCHOR_EVIDENCE_STATE_KEY,
                 db.CODEX_RESET_ANCHOR_EVIDENCE_GENERATION_KEY))
            for offset, minute, slot, reset in (
                    (0, 0, "primary", "2026-11-06T15:00:00Z"),
                    (1, 5, "primary", "2026-11-06T15:00:00Z"),
                    (2, 10, "primary", "2026-11-06T15:00:04Z"),
                    (3, 15, None, "2026-11-06T15:00:00Z")):
                conn.execute(
                    "INSERT INTO quota_window_snapshots (source, "
                    " source_root_key, source_path, line_offset, "
                    " captured_at_utc, observed_slot, logical_limit_key, "
                    " limit_id, window_minutes, used_percent, resets_at_utc) "
                    "VALUES ('codex', 'rk-fixture', ?, ?, ?, ?, "
                    " 'codex:primary', 'codex', 300, ?, ?)",
                    (rollout, offset, f"2026-11-06T10:{minute:02d}:00Z",
                     slot, 10.0 + offset, reset),
                )
            conn.execute("PRAGMA user_version=52")
            conn.commit()
        finally:
            conn.close()

    def _build_post(src: Path, dst: Path) -> None:
        if dst.exists():
            dst.unlink()
        import shutil
        shutil.copy(src, dst)
        register_fixture_db(dst)
        db = _load_cctally_for_fixture()
        conn = sqlite3.connect(dst)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            _cache_handler(db, migration)(conn)
            conn.execute(
                "INSERT INTO schema_migrations(name, applied_at_utc) "
                "VALUES (?, ?)",
                (migration, _TS_PUBLIC_5),
            )
            conn.execute("PRAGMA user_version=53")
            conn.commit()
        finally:
            conn.close()

    _build_pre(pre)
    _build_post(pre, post)


def build_per_migration_054_accounting_read_models(scenario_dir: Path) -> None:
    """Per-migration goldens for #862's accounting change feed (cache 054).

    ``pre.sqlite`` is a 053-head install: the current schema apply creates
    every 054 table (its triggers wait for ``schema_migrations``), so they are
    dropped again. It holds one Claude entry, one Codex entry, their file
    rows and a stale ``accounting_feed_armed`` key, as a store re-upgraded
    after a downgrade would. ``post.sqlite`` is the handler's result: every
    054 object present and empty, the arm key gone, nothing seeded.
    """
    scenario_dir.mkdir(parents=True, exist_ok=True)
    pre = scenario_dir / "pre.sqlite"
    post = scenario_dir / "post.sqlite"
    migration = "054_accounting_read_models"

    def _build_pre(path: Path) -> None:
        if path.exists():
            path.unlink()
        register_fixture_db(path)
        db = _load_cctally_for_fixture()
        conn = sqlite3.connect(path)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            db._apply_cache_schema(conn)
            conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(name TEXT PRIMARY KEY, applied_at_utc TEXT NOT NULL)"
            )
            for name in (*_PRIOR_CHAIN_THROUGH_035,
                         "036_codex_quota_window_identity_index",
                         "037_codex_quota_change_ledger",
                         "038_codex_session_files_ingest_complete",
                         "039_codex_quota_observed_model_backfill",
                         "040_codex_quota_physical_group_index",
                         "041_codex_quota_unresolved_model_index",
                         "042_codex_entries_root_path_index",
                         "043_codex_window_attributions",
                         "044_codex_accounting_change_ledger",
                         "045_conversation_render_revision_columns",
                         "046_codex_source_file_identity",
                         "047_spill_free_read_paths",
                         "048_codex_quota_physical_group_order",
                         "049_codex_rollout_containers",
                         "050_preserve_claude_cost_attribution",
                         "051_codex_retained_identities",
                         "052_codex_delete_trigger_plans",
                         "053_codex_reset_anchor_evidence"):
                conn.execute(
                    "INSERT INTO schema_migrations(name, applied_at_utc) "
                    "VALUES (?, ?)",
                    (name, _TS_PUBLIC_5),
                )
            for name in reversed(db.ACCOUNTING_READ_MODEL_TRIGGERS):
                conn.execute(f"DROP TRIGGER IF EXISTS {name}")
            for name in reversed(db.ACCOUNTING_READ_MODEL_TABLES):
                conn.execute(f"DROP TABLE IF EXISTS {name}")
            conn.execute(
                "INSERT INTO session_files (path, size_bytes, mtime_ns,"
                " last_byte_offset, last_ingested_at, session_id,"
                " project_path) VALUES (?, 10, 1, 10, ?, 's-1', '/p')",
                ("/fixtures/claude/projects/p/s-1.jsonl", _TS_PUBLIC_5))
            conn.execute(
                "INSERT INTO session_entries (source_path, line_offset,"
                " timestamp_utc, model, msg_id, req_id, input_tokens,"
                " output_tokens, cost_usd_raw) VALUES (?, 0,"
                " '2026-11-17T10:00:00Z', 'claude-sonnet-4-5', 'm-1', 'r-1',"
                " 100, 20, 0.25)",
                ("/fixtures/claude/projects/p/s-1.jsonl",))
            conn.execute(
                "INSERT INTO codex_session_files (path, size_bytes, mtime_ns,"
                " last_byte_offset, last_ingested_at, source_root_key)"
                " VALUES (?, 10, 1, 10, ?, 'rk-fixture')",
                ("/fixtures/codex/sessions/2026/11/17/rollout.jsonl",
                 _TS_PUBLIC_5))
            conn.execute(
                "INSERT INTO codex_session_entries (source_path, line_offset,"
                " timestamp_utc, session_id, model, input_tokens,"
                " cached_input_tokens, output_tokens, source_root_key,"
                " conversation_key) VALUES (?, 0, '2026-11-17T10:05:00Z',"
                " 'cs-1', 'gpt-5', 150, 100, 10, 'rk-fixture', 'conv-1')",
                ("2026/11/17/rollout.jsonl",))
            conn.execute(
                "INSERT INTO cache_meta (key, value) VALUES"
                " ('accounting_feed_armed', '1')")
            conn.execute("PRAGMA user_version=53")
            conn.commit()
        finally:
            conn.close()

    def _build_post(src: Path, dst: Path) -> None:
        if dst.exists():
            dst.unlink()
        import shutil
        shutil.copy(src, dst)
        register_fixture_db(dst)
        db = _load_cctally_for_fixture()
        conn = sqlite3.connect(dst)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            _cache_handler(db, migration)(conn)
            conn.execute(
                "INSERT INTO schema_migrations(name, applied_at_utc) "
                "VALUES (?, ?)",
                (migration, _TS_PUBLIC_5),
            )
            conn.execute("PRAGMA user_version=54")
            conn.commit()
        finally:
            conn.close()

    _build_pre(pre)
    _build_post(pre, post)


def build_per_migration_055_claude_attribution_revisions(
        scenario_dir: Path) -> None:
    """Per-migration goldens for #862 I8k's cost-attribution revisions.

    ``pre.sqlite`` is a 054-head install: the current schema apply creates
    the revision table and its six triggers, so they are removed again with
    the generation key BEFORE any decision or row is written, exactly as a
    head-54 store never maintained them. It holds three decisions on two
    UTC days, two rows linking them and one unlinked row, so ``post.sqlite``
    shows the handler reading and changing none of them: the table empty,
    generation 1.
    """
    scenario_dir.mkdir(parents=True, exist_ok=True)
    pre = scenario_dir / "pre.sqlite"
    post = scenario_dir / "post.sqlite"
    migration = "055_claude_attribution_revisions"

    def _build_pre(path: Path) -> None:
        if path.exists():
            path.unlink()
        register_fixture_db(path)
        db = _load_cctally_for_fixture()
        conn = sqlite3.connect(path)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            db._apply_cache_schema(conn)
            conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(name TEXT PRIMARY KEY, applied_at_utc TEXT NOT NULL)"
            )
            for name in (*_PRIOR_CHAIN_THROUGH_035,
                         "036_codex_quota_window_identity_index",
                         "037_codex_quota_change_ledger",
                         "038_codex_session_files_ingest_complete",
                         "039_codex_quota_observed_model_backfill",
                         "040_codex_quota_physical_group_index",
                         "041_codex_quota_unresolved_model_index",
                         "042_codex_entries_root_path_index",
                         "043_codex_window_attributions",
                         "044_codex_accounting_change_ledger",
                         "045_conversation_render_revision_columns",
                         "046_codex_source_file_identity",
                         "047_spill_free_read_paths",
                         "048_codex_quota_physical_group_order",
                         "049_codex_rollout_containers",
                         "050_preserve_claude_cost_attribution",
                         "051_codex_retained_identities",
                         "052_codex_delete_trigger_plans",
                         "053_codex_reset_anchor_evidence",
                         "054_accounting_read_models"):
                conn.execute(
                    "INSERT INTO schema_migrations(name, applied_at_utc) "
                    "VALUES (?, ?)",
                    (name, _TS_PUBLIC_5),
                )
            # A head-54 store carries the 054 triggers (their delivery path
            # waits for schema_migrations); they stay disarmed.
            db._apply_accounting_read_models(
                conn, providers=db.ACCOUNTING_LEGACY_PROVIDERS)
            for name in reversed(db.CLAUDE_ATTRIBUTION_REVISION_TRIGGERS):
                conn.execute(f"DROP TRIGGER IF EXISTS {name}")
            conn.execute(
                f"DROP TABLE IF EXISTS {db.CLAUDE_ATTRIBUTION_REVISION_TABLE}")
            conn.execute(
                "DELETE FROM cache_meta WHERE key = ?",
                (db.CLAUDE_ATTRIBUTION_REVISION_GENERATION_KEY,))
            for key, msg, basis, decided in (
                    ("k-1", "m-1", "timeline_agreement",
                     "2026-11-19T10:00:00Z"),
                    ("k-2", "m-2", "fallback", "2026-11-20T09:00:00Z"),
                    ("k-3", "m-3", "preserved_history",
                     "2026-11-20T09:30:00Z")):
                conn.execute(
                    "INSERT INTO claude_cost_decisions (decision_key, form,"
                    " msg_id, req_id, account_key, basis, reason, rule,"
                    " decided_at_utc, journal_segment, journal_offset)"
                    " VALUES (?, 'k1', ?, ?, NULL, ?, NULL, 1, ?,"
                    " 'observations-2026-11.jsonl', 0)",
                    (key, msg, f"r{msg[1:]}", basis, decided))
            for offset, msg, link in ((0, "m-1", "k-1"), (1, "m-2", "k-2"),
                                      (2, "m-4", None)):
                conn.execute(
                    "INSERT INTO session_entries (source_path, line_offset,"
                    " timestamp_utc, model, msg_id, req_id, input_tokens,"
                    " output_tokens, cost_usd_raw, attribution_decision_key)"
                    " VALUES (?, ?, '2026-11-20T08:00:00Z',"
                    " 'claude-sonnet-4-5', ?, ?, 100, 20, 0.25, ?)",
                    ("/fixtures/claude/projects/p/s-1.jsonl", offset, msg,
                     f"r{msg[1:]}", link))
            conn.execute("PRAGMA user_version=54")
            conn.commit()
        finally:
            conn.close()

    def _build_post(src: Path, dst: Path) -> None:
        if dst.exists():
            dst.unlink()
        import shutil
        shutil.copy(src, dst)
        register_fixture_db(dst)
        db = _load_cctally_for_fixture()
        conn = sqlite3.connect(dst)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            _cache_handler(db, migration)(conn)
            conn.execute(
                "INSERT INTO schema_migrations(name, applied_at_utc) "
                "VALUES (?, ?)",
                (migration, _TS_PUBLIC_5),
            )
            conn.execute("PRAGMA user_version=55")
            conn.commit()
        finally:
            conn.close()

    _build_pre(pre)
    _build_post(pre, post)


def build_per_migration_056_codex_quota_recent_read_indexes(
        scenario_dir: Path) -> None:
    """Per-migration goldens for #862 Task B item 3's quota read indexes.

    ``pre.sqlite`` is a 055-head install: the current schema apply creates
    the two expression indexes, so they are dropped again BEFORE any quota
    row is written, exactly as a head-55 store never had them. It holds Codex
    rows that are active, closed, and one with an unreadable reset, plus a
    Claude row the partial indexes leave out, so ``post.sqlite`` shows the
    handler adding the two indexes and changing no row.
    """
    scenario_dir.mkdir(parents=True, exist_ok=True)
    pre = scenario_dir / "pre.sqlite"
    post = scenario_dir / "post.sqlite"
    migration = "056_codex_quota_recent_read_indexes"

    def _build_pre(path: Path) -> None:
        if path.exists():
            path.unlink()
        register_fixture_db(path)
        db = _load_cctally_for_fixture()
        conn = sqlite3.connect(path)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            db._apply_cache_schema(conn)
            conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(name TEXT PRIMARY KEY, applied_at_utc TEXT NOT NULL)"
            )
            for name in (*_PRIOR_CHAIN_THROUGH_035,
                         "036_codex_quota_window_identity_index",
                         "037_codex_quota_change_ledger",
                         "038_codex_session_files_ingest_complete",
                         "039_codex_quota_observed_model_backfill",
                         "040_codex_quota_physical_group_index",
                         "041_codex_quota_unresolved_model_index",
                         "042_codex_entries_root_path_index",
                         "043_codex_window_attributions",
                         "044_codex_accounting_change_ledger",
                         "045_conversation_render_revision_columns",
                         "046_codex_source_file_identity",
                         "047_spill_free_read_paths",
                         "048_codex_quota_physical_group_order",
                         "049_codex_rollout_containers",
                         "050_preserve_claude_cost_attribution",
                         "051_codex_retained_identities",
                         "052_codex_delete_trigger_plans",
                         "053_codex_reset_anchor_evidence",
                         "054_accounting_read_models",
                         "055_claude_attribution_revisions"):
                conn.execute(
                    "INSERT INTO schema_migrations(name, applied_at_utc) "
                    "VALUES (?, ?)",
                    (name, _TS_PUBLIC_5),
                )
            # A head-55 store carries the 054 triggers (their delivery path
            # waits for schema_migrations); they stay disarmed.
            db._apply_accounting_read_models(
                conn, providers=db.ACCOUNTING_LEGACY_PROVIDERS)
            for name in reversed(db.CODEX_QUOTA_RECENT_READ_INDEXES):
                conn.execute(f"DROP INDEX IF EXISTS {name}")
            conn.execute(
                "INSERT INTO codex_source_roots (source_root_key,"
                " canonical_root_path, first_seen_utc, last_seen_utc)"
                " VALUES (?, '/fixtures/codex', ?, ?)",
                ("f" * 32, "2026-11-01T00:00:00Z", "2026-11-20T00:00:00Z"))
            for source, root, offset, captured, resets in (
                    ("codex", "f" * 32, 0, "2026-11-13T09:00:00Z",
                     "2026-11-20T09:00:00Z"),
                    ("codex", "f" * 32, 1, "2026-11-20T08:00:00Z",
                     "2026-11-27T09:00:00Z"),
                    ("codex", "f" * 32, 2, "2026-11-20T08:30:00Z",
                     "not-a-time"),
                    ("claude", None, 0, "2026-11-20T08:00:00Z",
                     "2026-11-27T09:00:00Z")):
                conn.execute(
                    "INSERT INTO quota_window_snapshots (source,"
                    " source_root_key, source_path, line_offset,"
                    " captured_at_utc, observed_slot, logical_limit_key,"
                    " limit_id, window_minutes, used_percent, resets_at_utc)"
                    " VALUES (?, ?, ?, ?, ?, 'secondary', 'weekly', 'codex',"
                    " 10080, 42.0, ?)",
                    (source, root, f"/fixtures/{source}/rollout.jsonl",
                     offset, captured, resets))
            conn.execute("PRAGMA user_version=55")
            conn.commit()
        finally:
            conn.close()

    def _build_post(src: Path, dst: Path) -> None:
        if dst.exists():
            dst.unlink()
        import shutil
        shutil.copy(src, dst)
        register_fixture_db(dst)
        db = _load_cctally_for_fixture()
        conn = sqlite3.connect(dst)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            _cache_handler(db, migration)(conn)
            conn.execute(
                "INSERT INTO schema_migrations(name, applied_at_utc) "
                "VALUES (?, ?)",
                (migration, _TS_PUBLIC_5),
            )
            conn.execute("PRAGMA user_version=56")
            conn.commit()
        finally:
            conn.close()

    _build_pre(pre)
    _build_post(pre, post)


def build_per_migration_057_codex_quota_anchor_capture_index(
        scenario_dir: Path) -> None:
    """Per-migration goldens for #862 I8t's anchor-range capture index.

    ``pre.sqlite`` is a 056-head install: the current schema apply creates
    the index, so it is dropped again BEFORE any quota row is written,
    exactly as a head-56 store never had it. It holds Codex rows with a
    stored canonical anchor, with none (the raw reset decides), and with an
    unreadable reset, plus a Claude row the partial index leaves out, so
    ``post.sqlite`` shows the handler adding the index and changing no row.
    """
    scenario_dir.mkdir(parents=True, exist_ok=True)
    pre = scenario_dir / "pre.sqlite"
    post = scenario_dir / "post.sqlite"
    migration = "057_codex_quota_anchor_capture_index"

    def _build_pre(path: Path) -> None:
        if path.exists():
            path.unlink()
        register_fixture_db(path)
        db = _load_cctally_for_fixture()
        conn = sqlite3.connect(path)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            db._apply_cache_schema(conn)
            conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(name TEXT PRIMARY KEY, applied_at_utc TEXT NOT NULL)"
            )
            for name in (*_PRIOR_CHAIN_THROUGH_035,
                         "036_codex_quota_window_identity_index",
                         "037_codex_quota_change_ledger",
                         "038_codex_session_files_ingest_complete",
                         "039_codex_quota_observed_model_backfill",
                         "040_codex_quota_physical_group_index",
                         "041_codex_quota_unresolved_model_index",
                         "042_codex_entries_root_path_index",
                         "043_codex_window_attributions",
                         "044_codex_accounting_change_ledger",
                         "045_conversation_render_revision_columns",
                         "046_codex_source_file_identity",
                         "047_spill_free_read_paths",
                         "048_codex_quota_physical_group_order",
                         "049_codex_rollout_containers",
                         "050_preserve_claude_cost_attribution",
                         "051_codex_retained_identities",
                         "052_codex_delete_trigger_plans",
                         "053_codex_reset_anchor_evidence",
                         "054_accounting_read_models",
                         "055_claude_attribution_revisions",
                         "056_codex_quota_recent_read_indexes"):
                conn.execute(
                    "INSERT INTO schema_migrations(name, applied_at_utc) "
                    "VALUES (?, ?)",
                    (name, _TS_PUBLIC_5),
                )
            # A head-56 store carries the 054 triggers (their delivery path
            # waits for schema_migrations); they stay disarmed.
            db._apply_accounting_read_models(
                conn, providers=db.ACCOUNTING_LEGACY_PROVIDERS)
            conn.execute(
                f"DROP INDEX IF EXISTS {db.CODEX_QUOTA_ANCHOR_CAPTURE_INDEX}")
            conn.execute(
                "INSERT INTO codex_source_roots (source_root_key,"
                " canonical_root_path, first_seen_utc, last_seen_utc)"
                " VALUES (?, '/fixtures/codex', ?, ?)",
                ("f" * 32, "2026-11-01T00:00:00Z", "2026-11-20T00:00:00Z"))
            for source, root, offset, captured, resets, canonical in (
                    ("codex", "f" * 32, 0, "2026-11-13T09:00:00Z",
                     "2026-11-20T09:00:03Z", "2026-11-20T09:00:00Z"),
                    ("codex", "f" * 32, 1, "2026-11-20T08:00:00Z",
                     "2026-11-27T09:00:00+00:00", None),
                    ("codex", "f" * 32, 2, "2026-11-20T08:30:00Z",
                     "not-a-time", None),
                    ("claude", None, 0, "2026-11-20T08:00:00Z",
                     "2026-11-27T09:00:00Z", None)):
                conn.execute(
                    "INSERT INTO quota_window_snapshots (source,"
                    " source_root_key, source_path, line_offset,"
                    " captured_at_utc, observed_slot, logical_limit_key,"
                    " limit_id, window_minutes, used_percent, resets_at_utc,"
                    " canonical_resets_at_utc)"
                    " VALUES (?, ?, ?, ?, ?, 'secondary', 'weekly', 'codex',"
                    " 10080, 42.0, ?, ?)",
                    (source, root, f"/fixtures/{source}/rollout.jsonl",
                     offset, captured, resets, canonical))
            conn.execute("PRAGMA user_version=56")
            conn.commit()
        finally:
            conn.close()

    def _build_post(src: Path, dst: Path) -> None:
        if dst.exists():
            dst.unlink()
        import shutil
        shutil.copy(src, dst)
        register_fixture_db(dst)
        db = _load_cctally_for_fixture()
        conn = sqlite3.connect(dst)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            _cache_handler(db, migration)(conn)
            conn.execute(
                "INSERT INTO schema_migrations(name, applied_at_utc) "
                "VALUES (?, ?)",
                (migration, _TS_PUBLIC_5),
            )
            conn.execute("PRAGMA user_version=57")
            conn.commit()
        finally:
            conn.close()

    _build_pre(pre)
    _build_post(pre, post)


def build_per_migration_conversations_010_codex_conversation_source_file_identity(
    scenario_dir: Path,
) -> None:
    """Per-migration goldens for #769 S6's Codex transcript file identity.

    The conversations twin of the 046 builder, at the 009 head.
    """
    scenario_dir.mkdir(parents=True, exist_ok=True)
    pre = scenario_dir / "pre.sqlite"
    post = scenario_dir / "post.sqlite"
    migration = "010_codex_conversation_source_file_identity"

    if pre.exists():
        pre.unlink()
    register_fixture_db(pre)
    mod = _load_db_module()
    conn = sqlite3.connect(pre)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        mod._apply_conversations_schema(conn)
        conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations "
            "(name TEXT PRIMARY KEY, applied_at_utc TEXT NOT NULL)"
        )
        for name in (
            "001_adopt_schema_version_marker",
            "002_codex_thread_source_inference_replay",
            "003_background_mcp_result_replay",
            "004_codex_find_projection",
            "005_conversation_account_dimension",
            "006_backfill_codex_file_touches",
            "007_codex_find_projection_v2_meta",
            "008_conversation_render_revision",
            "009_conversation_title_staging_and_account_stamps",
        ):
            conn.execute(
                "INSERT INTO schema_migrations(name,applied_at_utc) VALUES(?,?)",
                (name, TS_STATS_FIVE_APPLIED),
            )
        conn.execute(
            "INSERT INTO codex_conversation_source_files"
            "(path,size_bytes,mtime_ns,last_byte_offset,last_ingested_at,"
            "source_root_key) VALUES(?,?,?,?,?,?)",
            ("/fixtures/codex/sessions/2026/09/10/rollout.jsonl",
             512, 1700000000000000000, 512, TS_STATS_FIVE_APPLIED, "rk"),
        )
        for column in ("device_id", "inode"):
            conn.execute(
                "ALTER TABLE codex_conversation_source_files "
                f"DROP COLUMN {column}")
        conn.execute("PRAGMA user_version=9")
        conn.commit()
    finally:
        conn.close()

    if post.exists():
        post.unlink()
    import shutil
    shutil.copy(pre, post)
    register_fixture_db(post)
    handler = next(
        (m.handler for m in mod._CONVERSATIONS_MIGRATIONS if m.name == migration),
        None,
    )
    if handler is None:
        raise SystemExit(f"conversations migration {migration} not registered")
    conn = sqlite3.connect(post)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        handler(conn)
        conn.execute(
            "INSERT OR IGNORE INTO schema_migrations(name,applied_at_utc) VALUES(?,?)",
            (migration, TS_STATS_FIVE_APPLIED),
        )
        conn.execute("PRAGMA user_version=10")
        conn.commit()
    finally:
        conn.close()
    for suffix in (".lock", ".codex.lock"):
        lock = post.with_name(post.name + suffix)
        if lock.exists():
            lock.unlink()


def build_per_migration_conversations_011_conversation_latest_meta_indexes(
    scenario_dir: Path,
) -> None:
    """Per-migration goldens for #901 Q11's latest-metadata partial indexes.

    ``pre.sqlite`` is a genuine 010-head conversations store (the current
    schema apply builds both indexes, so they are dropped again) holding one
    session whose metadata is sparse: cwd on its first rows only, a git branch
    on one middle row, the newest rows carrying neither. ``post.sqlite`` is
    that store after the handler.
    """
    scenario_dir.mkdir(parents=True, exist_ok=True)
    pre = scenario_dir / "pre.sqlite"
    post = scenario_dir / "post.sqlite"
    migration = "011_conversation_latest_meta_indexes"

    if pre.exists():
        pre.unlink()
    register_fixture_db(pre)
    mod = _load_db_module()
    conn = sqlite3.connect(pre)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        mod._apply_conversations_schema(conn)
        conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations "
            "(name TEXT PRIMARY KEY, applied_at_utc TEXT NOT NULL)"
        )
        for name in (
            "001_adopt_schema_version_marker",
            "002_codex_thread_source_inference_replay",
            "003_background_mcp_result_replay",
            "004_codex_find_projection",
            "005_conversation_account_dimension",
            "006_backfill_codex_file_touches",
            "007_codex_find_projection_v2_meta",
            "008_conversation_render_revision",
            "009_conversation_title_staging_and_account_stamps",
            "010_codex_conversation_source_file_identity",
        ):
            conn.execute(
                "INSERT INTO schema_migrations(name,applied_at_utc) VALUES(?,?)",
                (name, TS_STATS_FIVE_APPLIED),
            )
        conn.execute("DROP INDEX IF EXISTS idx_conv_session_latest_cwd")
        conn.execute("DROP INDEX IF EXISTS idx_conv_session_latest_git_branch")
        conn.executemany(
            "INSERT INTO conversation_messages (session_id, uuid, source_path,"
            " byte_offset, timestamp_utc, entry_type, cwd, git_branch)"
            " VALUES ('golden-session', ?, '/fixtures/claude/s.jsonl', ?, ?,"
            " 'human', ?, ?)",
            [
                (f"u{i}", i * 100, f"2026-09-10T00:00:{i:02d}.000Z",
                 "/early" if i < 2 else None,
                 "branch-mid" if i == 3 else None)
                for i in range(8)
            ],
        )
        conn.execute("PRAGMA user_version=10")
        conn.commit()
    finally:
        conn.close()

    if post.exists():
        post.unlink()
    import shutil
    shutil.copy(pre, post)
    register_fixture_db(post)
    handler = next(
        (m.handler for m in mod._CONVERSATIONS_MIGRATIONS if m.name == migration),
        None,
    )
    if handler is None:
        raise SystemExit(f"conversations migration {migration} not registered")
    conn = sqlite3.connect(post)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        handler(conn)
        conn.execute(
            "INSERT OR IGNORE INTO schema_migrations(name,applied_at_utc) VALUES(?,?)",
            (migration, TS_STATS_FIVE_APPLIED),
        )
        conn.execute("PRAGMA user_version=11")
        conn.commit()
    finally:
        conn.close()
    for suffix in (".lock", ".codex.lock"):
        lock = post.with_name(post.name + suffix)
        if lock.exists():
            lock.unlink()


def build_per_migration_conversations_012_codex_conversation_containers(
    scenario_dir: Path,
) -> None:
    """Build a genuine 011-head cursor and its additive 012-head successor.

    The existing logical path and NULL physical identity stay unchanged; the
    migration starts its debt and publication tables empty.
    """
    scenario_dir.mkdir(parents=True, exist_ok=True)
    pre = scenario_dir / "pre.sqlite"
    post = scenario_dir / "post.sqlite"
    migration = "012_codex_conversation_containers"

    if pre.exists():
        pre.unlink()
    register_fixture_db(pre)
    mod = _load_db_module()
    conn = sqlite3.connect(pre)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        mod._apply_conversations_schema(conn)
        conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations "
            "(name TEXT PRIMARY KEY, applied_at_utc TEXT NOT NULL)"
        )
        for name in (
            "001_adopt_schema_version_marker",
            "002_codex_thread_source_inference_replay",
            "003_background_mcp_result_replay",
            "004_codex_find_projection",
            "005_conversation_account_dimension",
            "006_backfill_codex_file_touches",
            "007_codex_find_projection_v2_meta",
            "008_conversation_render_revision",
            "009_conversation_title_staging_and_account_stamps",
            "010_codex_conversation_source_file_identity",
            "011_conversation_latest_meta_indexes",
        ):
            conn.execute(
                "INSERT INTO schema_migrations(name,applied_at_utc) VALUES(?,?)",
                (name, TS_STATS_FIVE_APPLIED),
            )
        conn.execute(
            "INSERT INTO codex_conversation_source_files "
            "(path, size_bytes, mtime_ns, last_byte_offset, last_ingested_at, "
            "source_root_key) VALUES (?,?,?,?,?,?)",
            ("/fixtures/codex/sessions/2026/10/14/rollout.jsonl",
             512, 1700000000000000000, 512, TS_STATS_FIVE_APPLIED, ""),
        )
        for table in mod._CODEX_968_CONVERSATIONS_TABLES:
            conn.execute(f"DROP TABLE IF EXISTS {table}")
        for column, _decl in reversed(mod._CODEX_CONTAINER_CURSOR_COLUMNS):
            conn.execute(
                f"ALTER TABLE codex_conversation_source_files DROP COLUMN {column}")
        conn.execute("PRAGMA user_version=11")
        conn.commit()
    finally:
        conn.close()

    if post.exists():
        post.unlink()
    import shutil
    shutil.copy(pre, post)
    register_fixture_db(post)
    handler = next(
        m.handler for m in mod._CONVERSATIONS_MIGRATIONS if m.name == migration
    )
    conn = sqlite3.connect(post)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        handler(conn)
        conn.execute(
            "INSERT INTO schema_migrations(name,applied_at_utc) VALUES(?,?)",
            (migration, TS_STATS_FIVE_APPLIED),
        )
        conn.execute("PRAGMA user_version=12")
        conn.commit()
    finally:
        conn.close()


def build_per_migration_conversations_013_conversation_sessions_input_fingerprint(
    scenario_dir: Path,
) -> None:
    """Per-migration goldens for #1068's rollup input-fingerprint column.

    ``pre.sqlite`` is a genuine 012-head conversations store whose two rollup
    tables lack ``input_fingerprint`` (the current schema apply creates it, so
    it is dropped again), holding one live and one staged rollup row.
    ``post.sqlite`` is that store after the handler: both columns present and
    both existing rows NULL (uncertified).
    """
    scenario_dir.mkdir(parents=True, exist_ok=True)
    pre = scenario_dir / "pre.sqlite"
    post = scenario_dir / "post.sqlite"
    migration = "013_conversation_sessions_input_fingerprint"

    if pre.exists():
        pre.unlink()
    register_fixture_db(pre)
    mod = _load_db_module()
    conn = sqlite3.connect(pre)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        mod._apply_conversations_schema(conn)
        conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations "
            "(name TEXT PRIMARY KEY, applied_at_utc TEXT NOT NULL)"
        )
        for m in mod._CONVERSATIONS_MIGRATIONS:
            if m.name == migration:
                break
            conn.execute(
                "INSERT INTO schema_migrations(name,applied_at_utc) VALUES(?,?)",
                (m.name, TS_STATS_FIVE_APPLIED),
            )
        for table in ("conversation_sessions", "conversation_sessions_staging"):
            conn.execute(f"ALTER TABLE {table} DROP COLUMN input_fingerprint")
            conn.execute(
                f"INSERT INTO {table} (session_id, msg_count, started_utc, "
                "last_activity_utc, project_label, cost_usd, "
                "cache_rebuild_count, git_branch, models_json, title, "
                "render_revision) VALUES (?, 3, '2026-11-01T00:00:00.000Z', "
                "'2026-11-01T00:05:00.000Z', 'golden', 1.25, 0, 'main', "
                "'[\"claude-opus-5-5\"]', 'Golden session', 2)",
                (f"golden-{table}",),
            )
        conn.execute("PRAGMA user_version=12")
        conn.commit()
    finally:
        conn.close()

    if post.exists():
        post.unlink()
    import shutil
    shutil.copy(pre, post)
    register_fixture_db(post)
    handler = next(
        m.handler for m in mod._CONVERSATIONS_MIGRATIONS if m.name == migration
    )
    conn = sqlite3.connect(post)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        handler(conn)
        conn.execute(
            "INSERT INTO schema_migrations(name,applied_at_utc) VALUES(?,?)",
            (migration, TS_STATS_FIVE_APPLIED),
        )
        conn.execute("PRAGMA user_version=13")
        conn.commit()
    finally:
        conn.close()


_DISCOVERY_EVIDENCE_COLUMNS = {
    "session_files": ("source_dev", "source_ino", "source_ctime_ns",
                      "prefix_sha256", "prefix_offset"),
    "codex_session_files": ("source_ctime_ns", "head_sha256", "tail_sha256"),
    "conversation_source_files": ("source_ctime_ns",),
    "codex_conversation_source_files": (
        "source_ctime_ns", "head_sha256", "tail_sha256"),
}


def _drop_discovery_evidence(conn, tables) -> None:
    """Return a current schema apply's cursor tables to their pre-evidence
    shape: the evidence columns are the last ones appended, so dropping them
    leaves the predecessor's column order."""
    for table in tables:
        for column in reversed(_DISCOVERY_EVIDENCE_COLUMNS[table]):
            conn.execute(f"ALTER TABLE {table} DROP COLUMN {column}")


def build_per_migration_058_discovery_source_evidence(
        scenario_dir: Path) -> None:
    """Per-migration goldens for #789/#863 Task B's source evidence.

    ``pre.sqlite`` is a 057-head install: the current schema apply creates
    the evidence columns and ``discovery_orphan_candidates``, so both are
    removed again before any cursor row is written. It holds a Claude cursor
    and a Codex cursor over synthetic paths, so ``post.sqlite`` shows the
    handler adding NULL evidence (no backfill) and changing no cursor.
    """
    scenario_dir.mkdir(parents=True, exist_ok=True)
    pre = scenario_dir / "pre.sqlite"
    post = scenario_dir / "post.sqlite"
    migration = "058_discovery_source_evidence"

    def _build_pre(path: Path) -> None:
        if path.exists():
            path.unlink()
        register_fixture_db(path)
        db = _load_cctally_for_fixture()
        conn = sqlite3.connect(path)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            db._apply_cache_schema(conn)
            conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(name TEXT PRIMARY KEY, applied_at_utc TEXT NOT NULL)"
            )
            for item in db._CACHE_MIGRATIONS:
                if item.name == migration:
                    break
                conn.execute(
                    "INSERT OR IGNORE INTO schema_migrations(name, "
                    "applied_at_utc) VALUES (?, ?)",
                    (item.name, _TS_PUBLIC_5),
                )
            db._apply_accounting_read_models(
                conn, providers=db.ACCOUNTING_LEGACY_PROVIDERS)
            # A 057 cursor predates both 058 and the later 060 tier fields.
            conn.execute("ALTER TABLE codex_session_files DROP COLUMN service_tier_state")
            conn.execute("ALTER TABLE codex_session_files DROP COLUMN last_service_tier")
            # ... and the 061 deferral marker.
            conn.execute("ALTER TABLE session_files DROP COLUMN deferred_incarnation")
            _drop_discovery_evidence(
                conn, ("session_files", "codex_session_files"))
            conn.execute("DROP TABLE discovery_orphan_candidates")
            conn.execute(
                "INSERT INTO session_files (path, size_bytes, mtime_ns,"
                " last_byte_offset, last_ingested_at) VALUES"
                " ('/fixtures/claude/projects/p/s.jsonl', 2048,"
                " 1764000000000000000, 2048, '2026-11-20T00:00:00Z')")
            conn.execute(
                "INSERT INTO codex_session_files (path, size_bytes, mtime_ns,"
                " last_byte_offset, last_ingested_at, last_session_id,"
                " last_model) VALUES"
                " ('/fixtures/codex/sessions/2026/11/20/rollout-a.jsonl',"
                " 4096, 1764000000000000000, 4096, '2026-11-20T00:00:00Z',"
                " 'session-a', 'gpt-5')")
            conn.execute("PRAGMA user_version=57")
            conn.commit()
        finally:
            conn.close()

    def _build_post(src: Path, dst: Path) -> None:
        if dst.exists():
            dst.unlink()
        import shutil
        shutil.copy(src, dst)
        register_fixture_db(dst)
        db = _load_cctally_for_fixture()
        conn = sqlite3.connect(dst)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            _cache_handler(db, migration)(conn)
            conn.execute(
                "INSERT INTO schema_migrations(name, applied_at_utc) "
                "VALUES (?, ?)",
                (migration, _TS_PUBLIC_5),
            )
            conn.execute("PRAGMA user_version=58")
            conn.commit()
        finally:
            conn.close()

    _build_pre(pre)
    _build_post(pre, post)


def build_per_migration_059_antigravity_accounting(scenario_dir: Path) -> None:
    """Per-migration goldens for #1144 S1's Antigravity accounting (cache 059).

    ``pre.sqlite`` is an armed 058-head install: the current schema apply
    creates the Antigravity tables, so they are dropped again, and its read
    models carry the legacy two-provider CHECKs with no ``accounting_shape``
    key. It holds one Claude entry, its file row and the feed arm key.
    ``post.sqlite`` is the handler's result: every Antigravity table and
    index present and empty, every read-model object re-created with the
    three-provider CHECKs and the Antigravity triggers, the arm key gone,
    ``accounting_shape`` recording the three providers, and the physical
    Claude rows untouched.
    """
    scenario_dir.mkdir(parents=True, exist_ok=True)
    pre = scenario_dir / "pre.sqlite"
    post = scenario_dir / "post.sqlite"
    migration = "059_antigravity_accounting"

    def _build_pre(path: Path) -> None:
        if path.exists():
            path.unlink()
        register_fixture_db(path)
        db = _load_cctally_for_fixture()
        conn = sqlite3.connect(path)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            db._apply_cache_schema(conn)
            conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(name TEXT PRIMARY KEY, applied_at_utc TEXT NOT NULL)"
            )
            for item in db._CACHE_MIGRATIONS:
                if item.name == migration:
                    break
                conn.execute(
                    "INSERT OR IGNORE INTO schema_migrations(name, "
                    "applied_at_utc) VALUES (?, ?)",
                    (item.name, _TS_PUBLIC_5),
                )
            db._apply_accounting_read_models(
                conn, providers=db.ACCOUNTING_LEGACY_PROVIDERS)
            for kind, name in reversed(db.ANTIGRAVITY_ACCOUNTING_OBJECTS):
                if kind == "table":
                    conn.execute(f"DROP TABLE IF EXISTS {name}")
            conn.execute(
                "INSERT INTO session_files (path, size_bytes, mtime_ns,"
                " last_byte_offset, last_ingested_at, session_id,"
                " project_path) VALUES (?, 10, 1, 10, ?, 's-1', '/p')",
                ("/fixtures/claude/projects/p/s-1.jsonl", _TS_PUBLIC_5))
            conn.execute(
                "INSERT INTO session_entries (source_path, line_offset,"
                " timestamp_utc, model, msg_id, req_id, input_tokens,"
                " output_tokens, cost_usd_raw) VALUES (?, 0,"
                " '2026-11-17T10:00:00Z', 'claude-sonnet-4-5', 'm-1', 'r-1',"
                " 100, 20, 0.25)",
                ("/fixtures/claude/projects/p/s-1.jsonl",))
            conn.execute(
                "INSERT INTO cache_meta (key, value) VALUES"
                " ('accounting_feed_armed', '1')")
            conn.execute("PRAGMA user_version=58")
            conn.commit()
        finally:
            conn.close()

    def _build_post(src: Path, dst: Path) -> None:
        if dst.exists():
            dst.unlink()
        import shutil
        shutil.copy(src, dst)
        register_fixture_db(dst)
        db = _load_cctally_for_fixture()
        conn = sqlite3.connect(dst)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            _cache_handler(db, migration)(conn)
            conn.execute(
                "INSERT INTO schema_migrations(name, applied_at_utc) "
                "VALUES (?, ?)",
                (migration, _TS_PUBLIC_5),
            )
            conn.execute("PRAGMA user_version=59")
            conn.commit()
        finally:
            conn.close()

    _build_pre(pre)
    _build_post(pre, post)


def build_per_migration_060_codex_service_tier(scenario_dir: Path) -> None:
    """An armed 059 cache with retained physical usage and no tier columns."""
    import shutil

    scenario_dir.mkdir(parents=True, exist_ok=True)
    pre, post = scenario_dir / "pre.sqlite", scenario_dir / "post.sqlite"
    migration = "060_codex_service_tier"
    db = _load_cctally_for_fixture()
    pre.unlink(missing_ok=True)
    register_fixture_db(pre)
    conn = sqlite3.connect(pre)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE schema_migrations "
                     "(name TEXT PRIMARY KEY, applied_at_utc TEXT NOT NULL)")
        db._apply_cache_schema(conn)
        for item in db._CACHE_MIGRATIONS:
            if item.name == migration:
                break
            conn.execute("INSERT INTO schema_migrations VALUES (?, ?)",
                         (item.name, _TS_PUBLIC_5))
        db._apply_accounting_read_models(
            conn, recreate=True, providers=db.ACCOUNTING_ALL_PROVIDERS)
        db._write_accounting_shape(conn, db.ACCOUNTING_ALL_PROVIDERS)
        # Remove definitions that require the new operand. The handler
        # must restore all affected triggers, even when entirely missing.
        for name, in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='trigger' "
                "AND instr(sql, 'service_tier') > 0").fetchall():
            conn.execute(f"DROP TRIGGER {name}")
        conn.execute("ALTER TABLE codex_session_entries DROP COLUMN service_tier")
        conn.execute("ALTER TABLE codex_session_files DROP COLUMN service_tier_state")
        conn.execute("ALTER TABLE codex_session_files DROP COLUMN last_service_tier")
        conn.execute("ALTER TABLE codex_session_files ADD COLUMN last_total_tokens INTEGER")
        # A 059 cursor also predates the 061 deferral marker.
        conn.execute("ALTER TABLE session_files DROP COLUMN deferred_incarnation")
        conn.execute(
            "INSERT INTO codex_session_files (path, size_bytes, mtime_ns, "
            "last_byte_offset, last_ingested_at, last_session_id, last_total_tokens) "
            "VALUES ('rollout-a.jsonl', 256, 1, 256, ?, 'a', 100)", (_TS_PUBLIC_5,))
        conn.execute(
            "INSERT INTO codex_session_entries (source_path, line_offset, "
            "timestamp_utc, session_id, model, input_tokens, total_tokens, "
            "account_key) VALUES ('rollout-a.jsonl', 100, ?, 'a', 'gpt-5', "
            "100, 100, 'owner')", (_TS_PUBLIC_5,))
        conn.executemany(
            "INSERT INTO cache_meta VALUES (?, '1')",
            [(db.ACCOUNTING_CODEX_COMPLETION_KEY,), (db.ACCOUNTING_FEED_ARMED_KEY,)])
        conn.execute("PRAGMA user_version=59")
        conn.commit()
    finally:
        conn.close()
    post.unlink(missing_ok=True)
    shutil.copyfile(pre, post)
    register_fixture_db(post)
    conn = sqlite3.connect(post)
    try:
        _cache_handler(db, migration)(conn)
        conn.execute("INSERT INTO schema_migrations VALUES (?, ?)",
                     (migration, _TS_PUBLIC_5))
        conn.execute("PRAGMA user_version=60")
        conn.commit()
    finally:
        conn.close()


def build_per_migration_061_claude_deferred_incarnation(
        scenario_dir: Path) -> None:
    """A 060-head cache whose Claude cursor carries full evidence (#1193).

    ``pre.sqlite`` is the current schema apply with every migration up to 060
    stamped and ``session_files.deferred_incarnation`` dropped again, holding
    one Claude cursor and one usage row. ``post.sqlite`` shows the handler
    appending the NULL marker column and changing nothing else.
    """
    import shutil

    scenario_dir.mkdir(parents=True, exist_ok=True)
    pre, post = scenario_dir / "pre.sqlite", scenario_dir / "post.sqlite"
    migration = "061_claude_deferred_incarnation"
    db = _load_cctally_for_fixture()
    pre.unlink(missing_ok=True)
    register_fixture_db(pre)
    conn = sqlite3.connect(pre)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE schema_migrations "
                     "(name TEXT PRIMARY KEY, applied_at_utc TEXT NOT NULL)")
        db._apply_cache_schema(conn)
        for item in db._CACHE_MIGRATIONS:
            if item.name == migration:
                break
            conn.execute("INSERT INTO schema_migrations VALUES (?, ?)",
                         (item.name, _TS_PUBLIC_5))
        conn.execute("ALTER TABLE session_files DROP COLUMN deferred_incarnation")
        conn.execute(
            "INSERT INTO session_files (path, size_bytes, mtime_ns, "
            "last_byte_offset, last_ingested_at, session_id, project_path, "
            "source_dev, source_ino, source_ctime_ns, prefix_sha256, "
            "prefix_offset) VALUES ('claude-a.jsonl', 564, 1, 564, ?, 'a', "
            "'/p', 16777220, 4242, 2, ?, 564)",
            (_TS_PUBLIC_5, "0" * 64))
        conn.execute(
            "INSERT INTO session_entries (source_path, line_offset, "
            "timestamp_utc, model, msg_id, req_id, input_tokens, "
            "output_tokens) VALUES ('claude-a.jsonl', 0, ?, "
            "'claude-sonnet-4-5', 'msg_a', 'req_a', 10, 900)",
            (_TS_PUBLIC_5,))
        conn.execute("PRAGMA user_version=60")
        conn.commit()
    finally:
        conn.close()
    post.unlink(missing_ok=True)
    shutil.copyfile(pre, post)
    register_fixture_db(post)
    conn = sqlite3.connect(post)
    try:
        _cache_handler(db, migration)(conn)
        conn.execute("INSERT INTO schema_migrations VALUES (?, ?)",
                     (migration, _TS_PUBLIC_5))
        conn.execute("PRAGMA user_version=61")
        conn.commit()
    finally:
        conn.close()


def build_per_migration_062_codex_quota_occurrences(
        scenario_dir: Path) -> None:
    """A 061-head cache holding Codex quota rows that predate placement (#973).

    ``pre.sqlite`` is the current schema apply with every migration up to 061
    stamped and the occurrence store's tables (A2-5: the occurrences, their
    placements, the owed domains and the dictionaries) and the re-read debt
    dropped again, holding two Codex quota rows. ``post.sqlite`` shows the
    handler creating the empty occurrence store and arming the recovery
    obligation, writing no quota row.
    """
    import shutil

    scenario_dir.mkdir(parents=True, exist_ok=True)
    pre, post = scenario_dir / "pre.sqlite", scenario_dir / "post.sqlite"
    migration = "062_codex_quota_occurrences"
    db = _load_cctally_for_fixture()
    pre.unlink(missing_ok=True)
    register_fixture_db(pre)
    conn = sqlite3.connect(pre)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE schema_migrations "
                     "(name TEXT PRIMARY KEY, applied_at_utc TEXT NOT NULL)")
        db._apply_cache_schema(conn)
        for item in db._CACHE_MIGRATIONS:
            if item.name == migration:
                break
            conn.execute("INSERT INTO schema_migrations VALUES (?, ?)",
                         (item.name, _TS_PUBLIC_5))
        for table in ("codex_quota_occurrences", "codex_quota_placements",
                      "codex_quota_dirty_domains", "codex_quota_domains",
                      "codex_quota_identities", "codex_quota_limit_keys",
                      "codex_quota_segments", "codex_quota_file_identities",
                      "codex_quota_reread_debt"):
            conn.execute(f"DROP TABLE {table}")
        conn.executemany(
            "INSERT INTO quota_window_snapshots (source, source_root_key, "
            "source_path, line_offset, captured_at_utc, observed_slot, "
            "logical_limit_key, limit_id, limit_name, window_minutes, "
            "used_percent, resets_at_utc, plan_type, account_key) "
            "VALUES ('codex', 'root-a', 'rollout-a.jsonl', ?, ?, 'primary', "
            "'limit-primary', 'codex', 'codex', 300, ?, "
            "'2026-07-15T15:00:00+00:00', 'pro', NULL)",
            [(180, "2026-07-15T10:00:00+00:00", 13.0),
             (241, "2026-07-15T10:05:00+00:00", 14.0)])
        conn.execute("PRAGMA user_version=61")
        conn.commit()
    finally:
        conn.close()
    post.unlink(missing_ok=True)
    shutil.copyfile(pre, post)
    register_fixture_db(post)
    conn = sqlite3.connect(post)
    try:
        _cache_handler(db, migration)(conn)
        conn.execute(
            "UPDATE cache_meta SET value = ? WHERE key = ?",
            ('{"armedAt":"' + _TS_PUBLIC_5 + '","reason":"upgrade"}',
             db.CODEX_QUOTA_OBLIGATION_KEY))
        conn.execute("INSERT INTO schema_migrations VALUES (?, ?)",
                     (migration, _TS_PUBLIC_5))
        conn.execute("PRAGMA user_version=62")
        conn.commit()
    finally:
        conn.close()


def build_per_migration_063_codex_capture_exceptions(
        scenario_dir: Path) -> None:
    """A 062 cache with a UTC capture and an offset that needs full parsing."""
    import shutil

    scenario_dir.mkdir(parents=True, exist_ok=True)
    pre, post = scenario_dir / "pre.sqlite", scenario_dir / "post.sqlite"
    migration = "063_codex_capture_exceptions"
    db = _load_cctally_for_fixture()
    pre.unlink(missing_ok=True)
    register_fixture_db(pre)
    conn = sqlite3.connect(pre)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE schema_migrations "
                     "(name TEXT PRIMARY KEY, applied_at_utc TEXT NOT NULL)")
        db._apply_cache_schema(conn)
        for item in db._CACHE_MIGRATIONS:
            if item.name == migration:
                break
            conn.execute("INSERT INTO schema_migrations VALUES (?, ?)",
                         (item.name, _TS_PUBLIC_5))
        conn.execute("DROP INDEX idx_qws_codex_capture_exceptions")
        _seed_public5_quota_rows(conn)
        conn.execute("UPDATE quota_window_snapshots "
                     "SET captured_at_utc='2026-07-31T10:05:00-02:00' "
                     "WHERE line_offset=20")
        conn.execute("PRAGMA user_version=62")
        conn.commit()
    finally:
        conn.close()
    post.unlink(missing_ok=True)
    shutil.copyfile(pre, post)
    register_fixture_db(post)
    conn = sqlite3.connect(post)
    try:
        _cache_handler(db, migration)(conn)
        conn.execute("INSERT INTO schema_migrations VALUES (?, ?)",
                     (migration, _TS_PUBLIC_5))
        conn.execute("PRAGMA user_version=63")
        conn.commit()
    finally:
        conn.close()


def build_per_migration_064_codex_hook_probe_indexes(
        scenario_dir: Path) -> None:
    """A 063 cache with entries inside and outside both partial indexes: one
    of every spelling without an owner, one owned, and a ready and an open
    barrier target."""
    import shutil

    scenario_dir.mkdir(parents=True, exist_ok=True)
    pre, post = scenario_dir / "pre.sqlite", scenario_dir / "post.sqlite"
    migration = "064_codex_hook_probe_indexes"
    db = _load_cctally_for_fixture()
    pre.unlink(missing_ok=True)
    register_fixture_db(pre)
    conn = sqlite3.connect(pre)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE schema_migrations "
                     "(name TEXT PRIMARY KEY, applied_at_utc TEXT NOT NULL)")
        db._apply_cache_schema(conn)
        for item in db._CACHE_MIGRATIONS:
            if item.name == migration:
                break
            conn.execute("INSERT INTO schema_migrations VALUES (?, ?)",
                         (item.name, _TS_PUBLIC_5))
        for name in (db.CODEX_UNOWNED_ENTRIES_INDEX,
                     db.CODEX_BARRIER_OPEN_INDEX):
            conn.execute(f"DROP INDEX {name}")
        conn.executemany(
            "INSERT INTO codex_session_entries (source_path, line_offset, "
            "timestamp_utc, session_id, model, input_tokens, "
            "cached_input_tokens, output_tokens, reasoning_output_tokens, "
            "total_tokens, source_root_key, account_key) "
            "VALUES ('/roots/rk/sessions/a.jsonl',?,?,'s','gpt-5',10,0,5,0,15,"
            "?,?)",
            [(offset, f"2026-07-31T1{offset}:00:00Z", "r" * 32, owner)
             for offset, owner in enumerate(
                 (None, "", "unattributed", "a" * 32))])
        conn.executemany(
            "INSERT INTO codex_barrier_targets (file_identity, source_path, "
            "generation_token, scan_target, state, reason) "
            "VALUES (?,?,'g',10,?,?)",
            [("f1", "/roots/rk/sessions/a.jsonl", "ready", None),
             ("f2", "/roots/rk/sessions/b.jsonl", "required",
              "accounting-incomplete")])
        conn.execute("PRAGMA user_version=63")
        conn.commit()
    finally:
        conn.close()
    post.unlink(missing_ok=True)
    shutil.copyfile(pre, post)
    register_fixture_db(post)
    conn = sqlite3.connect(post)
    try:
        _cache_handler(db, migration)(conn)
        conn.execute("INSERT INTO schema_migrations VALUES (?, ?)",
                     (migration, _TS_PUBLIC_5))
        conn.execute("PRAGMA user_version=64")
        conn.commit()
    finally:
        conn.close()


def build_per_migration_065_antigravity_step_call_models(
        scenario_dir: Path) -> None:
    """A 064 cache with one Antigravity lineage and four conversations. Each
    has an ordinary call ``g<n>`` that pairs 1532 with gemini-4-neon, and one
    call without a name: ``c1``, known only from a step record; ``c2``, the
    same with a second name for 1532 in a record outside any call; ``c3``,
    whose number 1777 no call carries; and ``u4``, a generation. The feed is
    not armed, because a feed row carries the time it was written."""
    import shutil

    scenario_dir.mkdir(parents=True, exist_ok=True)
    pre, post = scenario_dir / "pre.sqlite", scenario_dir / "post.sqlite"
    migration = "065_antigravity_step_call_models"
    lineage, profile = "a" * 32, "/fixtures/home/.gemini"
    neon, helium = "gemini-4-neon", "gemini-4-helium"
    db = _load_cctally_for_fixture()
    pre.unlink(missing_ok=True)
    register_fixture_db(pre)
    conn = sqlite3.connect(pre)

    def observe(source, kind, slot, rank, number, name, attempt, lanes):
        position = 478 if kind == "step" else 470
        stamp = "2026-12-13T12:00:00.000000Z" if attempt else None
        code = "replica" if attempt else "missing_response_id"
        cursor = conn.execute(
            "INSERT INTO antigravity_observations (source_id, record_kind,"
            " record_position, usage_slot, evidence, code, attempt_id,"
            " kind_rank, timestamp_utc, timestamp_provenance, model,"
            " model_enum, input_tokens, output_tokens, cache_read_tokens,"
            " thinking_tokens, visible_output_tokens, lane_presence,"
            " vector_state, first_walk_seq)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,59,?,1)",
            (source, kind, position, slot, f"{source}-{kind}-{number}-{name}",
             code, attempt, rank, stamp, "own_step" if attempt else "missing",
             name, number, *lanes, "supported" if attempt else None))
        return cursor.lastrowid

    def count(native, response, origin, number, name, lanes, source):
        conversation = f"fixture-{native}"
        attempt = conn.execute(
            "INSERT INTO antigravity_attempts (lineage_root_key,"
            " native_conversation_id, response_id, conversation_key,"
            " timestamp_utc, time_state, timestamp_provenance, model,"
            " model_enum, input_tokens, output_tokens, cache_read_tokens,"
            " thinking_tokens, visible_output_tokens, lane_presence,"
            " lane_conflict, vector_state, origin, first_seen_utc)"
            " VALUES (?,?,?,?,'2026-12-13T12:00:00.000000Z','resolved',"
            " 'own_step',?,?,?,?,?,?,?,59,0,'supported',?,?)",
            (lineage, native, response, conversation, name, number, *lanes,
             origin, _TS_PUBLIC_5)).lastrowid
        step = origin == "step"
        observed = observe(source, origin, "step:0" if step else "primary",
                           1 if step else 3, number, name, attempt, lanes)
        conn.execute("UPDATE antigravity_attempts SET"
                     " selected_observation_id = ? WHERE id = ?",
                     (observed, attempt))

    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE schema_migrations "
                     "(name TEXT PRIMARY KEY, applied_at_utc TEXT NOT NULL)")
        db._apply_cache_schema(conn)
        for item in db._CACHE_MIGRATIONS:
            if item.name == migration:
                break
            conn.execute("INSERT INTO schema_migrations VALUES (?, ?)",
                         (item.name, _TS_PUBLIC_5))
        db._apply_accounting_read_models(
            conn, recreate=True, providers=db.ACCOUNTING_ALL_PROVIDERS)
        db._write_accounting_shape(conn, db.ACCOUNTING_ALL_PROVIDERS)
        conn.execute("INSERT INTO antigravity_lineages VALUES (?,?,0,?)",
                     (lineage, profile, _TS_PUBLIC_5))
        conn.execute(
            "INSERT INTO antigravity_profiles (profile_id, canonical_path,"
            " state, lineage_root_key, present, last_walk_seq, pop)"
            " VALUES (1,?,'active',?,1,1,1)", (profile, lineage))
        ordinary = (2000, 10000, 490000, 1000, 9000)
        compaction = (12000, 6000, 500000, 100, 5900)
        for n, (response, origin, number) in enumerate((
                ("c1", "step", "1532"), ("c2", "step", "1532"),
                ("c3", "step", "1777"), ("u4", "generation", "1532")), 1):
            native = f"00000000-0000-4000-8000-{n:012d}"
            root = f"{profile}/antigravity"
            conn.execute(
                "INSERT INTO antigravity_sources (source_id, profile_id,"
                " root_path, kind, canonical_path, native_conversation_id,"
                " last_walk_seq) VALUES (?,1,?,'conversation_db',?,?,1)",
                (n, root, f"{root}/conversations/{native}.db", native))
            count(native, f"g{n}", "generation", "1532", neon, ordinary, n)
            count(native, response, origin, number, None, compaction, n)
            if response == "c2":
                observe(n, "generation", "primary", 3, "1532", helium, None,
                        ordinary)
        conn.execute("PRAGMA user_version=64")
        conn.commit()
    finally:
        conn.close()
    post.unlink(missing_ok=True)
    shutil.copyfile(pre, post)
    register_fixture_db(post)
    conn = sqlite3.connect(post)
    try:
        _cache_handler(db, migration)(conn)
        conn.execute("INSERT INTO schema_migrations VALUES (?, ?)",
                     (migration, _TS_PUBLIC_5))
        conn.execute("PRAGMA user_version=65")
        conn.commit()
    finally:
        conn.close()


def build_per_migration_conversations_014_discovery_source_evidence(
    scenario_dir: Path,
) -> None:
    """Per-migration goldens for #789/#863 Task B's transcript evidence.

    ``pre.sqlite`` is a 013-head conversations store whose Claude and Codex
    source cursors lack the evidence columns (the current schema apply
    creates them, so they are dropped again), each holding one synthetic
    cursor. ``post.sqlite`` is that store after the handler: the columns
    present and NULL on both rows.
    """
    scenario_dir.mkdir(parents=True, exist_ok=True)
    pre = scenario_dir / "pre.sqlite"
    post = scenario_dir / "post.sqlite"
    migration = "014_discovery_source_evidence"

    if pre.exists():
        pre.unlink()
    register_fixture_db(pre)
    mod = _load_db_module()
    conn = sqlite3.connect(pre)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        mod._apply_conversations_schema(conn)
        conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations "
            "(name TEXT PRIMARY KEY, applied_at_utc TEXT NOT NULL)"
        )
        for m in mod._CONVERSATIONS_MIGRATIONS:
            if m.name == migration:
                break
            conn.execute(
                "INSERT INTO schema_migrations(name,applied_at_utc) VALUES(?,?)",
                (m.name, TS_STATS_FIVE_APPLIED),
            )
        _drop_discovery_evidence(
            conn, ("conversation_source_files",
                   "codex_conversation_source_files"))
        conn.execute(
            "INSERT INTO conversation_source_files (path, size_bytes,"
            " mtime_ns, last_byte_offset, last_ingested_at) VALUES"
            " ('/fixtures/claude/projects/p/s.jsonl', 2048,"
            " 1764000000000000000, 2048, '2026-11-20T00:00:00Z')")
        conn.execute(
            "INSERT INTO codex_conversation_source_files (path, size_bytes,"
            " mtime_ns, last_byte_offset, last_ingested_at) VALUES"
            " ('/fixtures/codex/sessions/2026/11/20/rollout-a.jsonl', 4096,"
            " 1764000000000000000, 4096, '2026-11-20T00:00:00Z')")
        conn.execute("PRAGMA user_version=13")
        conn.commit()
    finally:
        conn.close()

    if post.exists():
        post.unlink()
    import shutil
    shutil.copy(pre, post)
    register_fixture_db(post)
    handler = next(
        m.handler for m in mod._CONVERSATIONS_MIGRATIONS if m.name == migration
    )
    conn = sqlite3.connect(post)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        handler(conn)
        conn.execute(
            "INSERT INTO schema_migrations(name,applied_at_utc) VALUES(?,?)",
            (migration, TS_STATS_FIVE_APPLIED),
        )
        conn.execute("PRAGMA user_version=14")
        conn.commit()
    finally:
        conn.close()


def build_per_migration_002_five_hour_block_projects_backfill_v1(
    scenario_dir: Path,
) -> None:
    """Per-migration goldens for stats migration
    ``002_five_hour_block_projects_backfill_v1`` (#279 S7 W3).

    Mirror of the 001 builder but for the by-project rollup child: pre.sqlite
    seeds a ``five_hour_blocks`` parent + an ORPHAN ``five_hour_block_projects``
    row; post.sqlite has the orphan DELETEd, no child rows written (isolated
    empty cache), and the 002 marker stamped.
    """
    scenario_dir.mkdir(parents=True, exist_ok=True)
    pre = scenario_dir / "pre.sqlite"
    post = scenario_dir / "post.sqlite"

    def _build_pre(path: Path) -> None:
        create_stats_db(path)
        conn = sqlite3.connect(path)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(
                "INSERT INTO five_hour_blocks "
                "(id, five_hour_window_key, five_hour_resets_at, block_start_at, "
                " first_observed_at_utc, last_observed_at_utc, "
                " final_five_hour_percent, created_at_utc, last_updated_at_utc) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (1, 1776600000, "2026-04-19T20:00:00Z", "2026-04-19T15:00:00Z",
                 "2026-04-19T15:05:00Z", "2026-04-19T19:55:00Z", 42.0,
                 "2026-04-19T15:05:00Z", "2026-04-19T19:55:00Z"),
            )
            conn.execute(
                "INSERT INTO five_hour_block_projects "
                "(block_id, five_hour_window_key, project_path, input_tokens, "
                " output_tokens, cache_create_tokens, cache_read_tokens, "
                " cost_usd, entry_count) VALUES (?,?,?,?,?,?,?,?,?)",
                (999, 1776500000, "/fake/proj", 10, 20, 0, 0, 0.001, 1),
            )
            conn.commit()
            conn.execute("PRAGMA wal_checkpoint(FULL)")  # see 001 builder note
        finally:
            conn.close()

    def _build_post(src: Path, dst: Path) -> None:
        if dst.exists():
            dst.unlink()
        import shutil
        shutil.copy(src, dst)
        register_fixture_db(dst)
        mod = _load_db_module()
        restore, _work_cache = _isolate_backfill_cache(mod, scenario_dir)
        handler = _stats_handler(mod, "002_five_hour_block_projects_backfill_v1")
        try:
            conn = sqlite3.connect(dst)
            try:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.row_factory = sqlite3.Row
                handler(conn)
                mod._stamp_applied(
                    conn, "002_five_hour_block_projects_backfill_v1",
                    TS_STATS_FIVE_APPLIED,
                )
            finally:
                conn.close()
        finally:
            restore()

    _build_pre(pre)
    _build_post(pre, post)


def build_per_migration_003_merge_5h_block_duplicates_v1(
    scenario_dir: Path,
) -> None:
    """Per-migration goldens for stats migration
    ``003_merge_5h_block_duplicates_v1`` (#279 S7 W3).

    pre.sqlite: full current stats schema with TWO ``five_hour_blocks`` rows
    that represent the same physical 5h window under jitter-forked
    ``five_hour_window_key`` values (their ``five_hour_resets_at`` fall within
    the 1800 s = 3×600 s grouping band), plus a ``weekly_usage_snapshots`` row
    keyed on the DROPPED block's window key. post.sqlite: the handler merges
    the pair into the canonical (earliest ``first_observed_at_utc``) block —
    group-wide MAX aggregates, the dropped parent DELETEd, and the snapshot's
    ``five_hour_window_key`` rewritten to canonical — with the 003 marker
    stamped. The handler writes ``now_utc_iso()`` into ``last_updated_at_utc``;
    the builder pins that clock so the golden is rebuild-deterministic (#197).
    Pure stats handler — no cache open.
    """
    scenario_dir.mkdir(parents=True, exist_ok=True)
    pre = scenario_dir / "pre.sqlite"
    post = scenario_dir / "post.sqlite"

    def _build_pre(path: Path) -> None:
        create_stats_db(path)
        conn = sqlite3.connect(path)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            # Canonical block (id=1): earliest first_observed; smaller totals.
            conn.execute(
                "INSERT INTO five_hour_blocks "
                "(id, five_hour_window_key, five_hour_resets_at, block_start_at, "
                " first_observed_at_utc, last_observed_at_utc, "
                " final_five_hour_percent, seven_day_pct_at_block_end, "
                " crossed_seven_day_reset, is_closed, "
                " total_input_tokens, total_output_tokens, "
                " total_cache_create_tokens, total_cache_read_tokens, "
                " total_cost_usd, created_at_utc, last_updated_at_utc) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (1, 1776600000, "2026-04-19T20:00:00Z", "2026-04-19T15:00:00Z",
                 "2026-04-19T15:05:00Z", "2026-04-19T17:00:00Z", 30.0, 40.0,
                 0, 0, 100, 200, 0, 0, 1.0,
                 "2026-04-19T15:05:00Z", "2026-04-19T17:00:00Z"),
            )
            # Dropped duplicate (id=2): later first_observed; jittered key
            # (+600 s), resets_at within 1800 s; larger totals + later
            # last_observed so the MERGE (group MAX / latest-observation) is
            # observable in canonical.
            conn.execute(
                "INSERT INTO five_hour_blocks "
                "(id, five_hour_window_key, five_hour_resets_at, block_start_at, "
                " first_observed_at_utc, last_observed_at_utc, "
                " final_five_hour_percent, seven_day_pct_at_block_end, "
                " crossed_seven_day_reset, is_closed, "
                " total_input_tokens, total_output_tokens, "
                " total_cache_create_tokens, total_cache_read_tokens, "
                " total_cost_usd, created_at_utc, last_updated_at_utc) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (2, 1776600600, "2026-04-19T20:05:00Z", "2026-04-19T15:00:00Z",
                 "2026-04-19T15:06:00Z", "2026-04-19T19:55:00Z", 55.0, 60.0,
                 1, 1, 150, 300, 0, 0, 2.5,
                 "2026-04-19T15:06:00Z", "2026-04-19T19:55:00Z"),
            )
            # Snapshot keyed on the DROPPED block's window key — must be
            # rewritten to canonical (1776600000).
            conn.execute(
                "INSERT INTO weekly_usage_snapshots "
                "(captured_at_utc, week_start_date, week_end_date, "
                " weekly_percent, source, payload_json, five_hour_window_key) "
                "VALUES (?,?,?,?,?,?,?)",
                ("2026-04-19T19:55:00Z", "2026-04-13", "2026-04-20", 22.0,
                 "userscript", "{}", 1776600600),
            )
            conn.commit()
            conn.execute("PRAGMA wal_checkpoint(FULL)")  # see 001 builder note
        finally:
            conn.close()

    def _build_post(src: Path, dst: Path) -> None:
        if dst.exists():
            dst.unlink()
        import shutil
        shutil.copy(src, dst)
        register_fixture_db(dst)
        mod = _load_db_module()
        orig_now = mod.now_utc_iso
        mod.now_utc_iso = lambda *a, **k: TS_STATS_FIVE_APPLIED  # pin the clock
        handler = _stats_handler(mod, "003_merge_5h_block_duplicates_v1")
        try:
            conn = sqlite3.connect(dst)
            try:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.row_factory = sqlite3.Row
                handler(conn)
                mod._stamp_applied(
                    conn, "003_merge_5h_block_duplicates_v1",
                    TS_STATS_FIVE_APPLIED,
                )
            finally:
                conn.close()
        finally:
            mod.now_utc_iso = orig_now

    _build_pre(pre)
    _build_post(pre, post)


def build_per_migration_004_heal_forked_week_start_date_buckets(
    scenario_dir: Path,
) -> None:
    """Per-migration goldens for stats migration
    ``004_heal_forked_week_start_date_buckets`` (#279 S7 W3).

    pre.sqlite: full current stats schema with a FORKED
    ``weekly_usage_snapshots`` row whose ``week_start_date`` disagrees with
    ``substr(week_start_at, 1, 10)`` (host-TZ contamination) plus a canonical
    row for the same physical week. post.sqlite: the fork is healed
    (``week_start_date`` / ``week_end_date`` rewritten from the ISO boundary)
    and the 004 marker stamped. Pure stats handler — no cache open, no clock.
    """
    scenario_dir.mkdir(parents=True, exist_ok=True)
    pre = scenario_dir / "pre.sqlite"
    post = scenario_dir / "post.sqlite"

    def _build_pre(path: Path) -> None:
        create_stats_db(path)
        conn = sqlite3.connect(path)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            # Forked ghost row: date bucket says 2026-04-12 but the ISO
            # boundary's UTC calendar day is 2026-04-13.
            conn.execute(
                "INSERT INTO weekly_usage_snapshots "
                "(captured_at_utc, week_start_date, week_end_date, "
                " week_start_at, week_end_at, weekly_percent, source, "
                " payload_json) VALUES (?,?,?,?,?,?,?,?)",
                ("2026-04-14T12:00:00Z", "2026-04-12", "2026-04-19",
                 "2026-04-13T15:00:00Z", "2026-04-20T15:00:00Z", 20.0,
                 "userscript", "{}"),
            )
            # Canonical row for the same physical week (already correct).
            conn.execute(
                "INSERT INTO weekly_usage_snapshots "
                "(captured_at_utc, week_start_date, week_end_date, "
                " week_start_at, week_end_at, weekly_percent, source, "
                " payload_json) VALUES (?,?,?,?,?,?,?,?)",
                ("2026-04-15T12:00:00Z", "2026-04-13", "2026-04-20",
                 "2026-04-13T15:00:00Z", "2026-04-20T15:00:00Z", 31.0,
                 "userscript", "{}"),
            )
            conn.commit()
            conn.execute("PRAGMA wal_checkpoint(FULL)")  # see 001 builder note
        finally:
            conn.close()

    def _build_post(src: Path, dst: Path) -> None:
        if dst.exists():
            dst.unlink()
        import shutil
        shutil.copy(src, dst)
        register_fixture_db(dst)
        mod = _load_db_module()
        handler = _stats_handler(mod, "004_heal_forked_week_start_date_buckets")
        conn = sqlite3.connect(dst)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            handler(conn)
            mod._stamp_applied(
                conn, "004_heal_forked_week_start_date_buckets",
                TS_STATS_FIVE_APPLIED,
            )
        finally:
            conn.close()

    _build_pre(pre)
    _build_post(pre, post)


def build_per_migration_007_observed_pre_credit_pct(
    scenario_dir: Path,
) -> None:
    """Per-migration goldens for stats migration ``007_observed_pre_credit_pct``
    (#279 S7 W3).

    pre.sqlite: HARDCODED pre-007 historical shape — a ``week_reset_events``
    table WITHOUT the ``observed_pre_credit_pct`` column (create_stats_db now
    carries it, so the pre must be hand-built to show the ADD COLUMN), plus one
    seeded reset event and an empty ``schema_migrations``. post.sqlite: the
    column is added (NULL on the existing row) and the 007 marker stamped. Pure
    stats handler — a simple ADD COLUMN, no cache, no clock.
    """
    scenario_dir.mkdir(parents=True, exist_ok=True)
    pre = scenario_dir / "pre.sqlite"
    post = scenario_dir / "post.sqlite"

    def _build_pre(path: Path) -> None:
        if path.exists():
            path.unlink()
        register_fixture_db(path)
        conn = sqlite3.connect(path)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(
                """
                CREATE TABLE schema_migrations (
                    name           TEXT PRIMARY KEY,
                    applied_at_utc TEXT NOT NULL
                );
                -- Pre-007 shape: NO observed_pre_credit_pct column.
                CREATE TABLE week_reset_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    detected_at_utc        TEXT NOT NULL,
                    old_week_end_at        TEXT NOT NULL,
                    new_week_end_at        TEXT NOT NULL,
                    effective_reset_at_utc TEXT NOT NULL,
                    UNIQUE(old_week_end_at, new_week_end_at)
                );
                """
            )
            conn.execute(
                "INSERT INTO week_reset_events "
                "(detected_at_utc, old_week_end_at, new_week_end_at, "
                " effective_reset_at_utc) VALUES (?,?,?,?)",
                ("2026-04-19T18:00:00Z", "2026-04-20T15:00:00Z",
                 "2026-04-19T18:00:00Z", "2026-04-19T18:00:00Z"),
            )
            conn.commit()
        finally:
            conn.close()

    def _build_post(src: Path, dst: Path) -> None:
        if dst.exists():
            dst.unlink()
        import shutil
        shutil.copy(src, dst)
        register_fixture_db(dst)
        mod = _load_db_module()
        handler = _stats_handler(mod, "007_observed_pre_credit_pct")
        conn = sqlite3.connect(dst)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            handler(conn)
            mod._stamp_applied(
                conn, "007_observed_pre_credit_pct", TS_STATS_FIVE_APPLIED,
            )
        finally:
            conn.close()

    _build_pre(pre)
    _build_post(pre, post)


def _build_flag_only_cache_golden(
    scenario_dir: Path,
    *,
    migration_name: str,
    predecessor_marker: str,
    flag_key: str,
) -> None:
    """Shared builder for the flag-only conversation re-ingest cache goldens
    (cache 005 / 006, #279 S7 W3). Mirrors the 003/004 cache builders: pre =
    full cache schema (``_apply_cache_schema``) + the predecessor marker + one
    ``conversation_messages`` row; post = the row UNCHANGED plus ``flag_key``
    set in ``cache_meta`` and the migration marker stamped (the flag-only
    handler defers the clear + offset-0 re-ingest to sync_cache under the
    ``cache.db.lock`` flock)."""
    import json as _json
    scenario_dir.mkdir(parents=True, exist_ok=True)
    pre = scenario_dir / "pre.sqlite"
    post = scenario_dir / "post.sqlite"
    _BLOCKS = _json.dumps(
        [{"kind": "tool_use", "name": "Read", "input_summary": "{}",
          "id": "toolu_x", "preview": "/a/b.py"}],
        separators=(",", ":"),
    )

    def _build_pre(path: Path) -> None:
        if path.exists():
            path.unlink()
        register_fixture_db(path)
        mod = _load_db_module()
        conn = sqlite3.connect(path)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            mod._apply_cache_schema(conn)
            conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(name TEXT PRIMARY KEY, applied_at_utc TEXT NOT NULL)"
            )
            conn.execute(
                "INSERT INTO schema_migrations(name, applied_at_utc) VALUES (?, ?)",
                (predecessor_marker, TS_STATS_FIVE_APPLIED),
            )
            conn.execute(
                "INSERT INTO conversation_messages "
                "(session_id,uuid,source_path,byte_offset,timestamp_utc,"
                " entry_type,text,blocks_json,model,msg_id,req_id,is_sidechain) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                ("s1", "a1", "/fake/.claude/projects/-Users-u-proj/sess.jsonl",
                 0, "2026-04-15T15:00:00Z", "assistant", "",
                 _BLOCKS, "claude-opus-4-7", "m1", "r1", 0),
            )
            conn.commit()
        finally:
            conn.close()

    def _build_post(src: Path, dst: Path) -> None:
        if dst.exists():
            dst.unlink()
        import shutil
        shutil.copy(src, dst)
        register_fixture_db(dst)
        mod = _load_db_module()
        handler = None
        for m in mod._CACHE_MIGRATIONS:
            if m.name == migration_name:
                handler = m.handler
                break
        if handler is None:
            raise SystemExit(f"cache migration {migration_name} not registered")
        conn = sqlite3.connect(dst)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            handler(conn)
            conn.execute(
                "INSERT OR IGNORE INTO schema_migrations(name, applied_at_utc) "
                "VALUES (?, ?)",
                (migration_name, TS_STATS_FIVE_APPLIED),
            )
            conn.commit()
        finally:
            conn.close()

    _build_pre(pre)
    _build_post(pre, post)


def build_per_migration_005_conversation_reingest_meta(
    scenario_dir: Path,
) -> None:
    """Per-migration goldens for cache migration ``005_conversation_reingest_meta``
    (#279 S7 W3). Flag-only handler — sets the shared
    ``conversation_reingest_pending`` flag (reused from 003/004) so sync_cache
    later reclassifies injected ``isMeta`` user lines. Loaded by
    ``tests/test_cache_migration_005_per_migration_goldens.py``."""
    _build_flag_only_cache_golden(
        scenario_dir,
        migration_name="005_conversation_reingest_meta",
        predecessor_marker="004_conversation_reingest_subagent_kind",
        flag_key="conversation_reingest_pending",
    )


def build_per_migration_006_conversation_reingest_source_tool_use_id(
    scenario_dir: Path,
) -> None:
    """Per-migration goldens for cache migration
    ``006_conversation_reingest_source_tool_use_id`` (#279 S7 W3). Flag-only
    handler — sets the DISTINCT ``conversation_source_tool_use_reingest_pending``
    flag (NOT the shared one) so sync_cache backfills ``source_tool_use_id``.
    Loaded by ``tests/test_cache_migration_006_per_migration_goldens.py``."""
    _build_flag_only_cache_golden(
        scenario_dir,
        migration_name="006_conversation_reingest_source_tool_use_id",
        predecessor_marker="005_conversation_reingest_meta",
        flag_key="conversation_source_tool_use_reingest_pending",
    )


def build_per_migration_conversations_001_adopt_schema_version_marker(
    scenario_dir: Path,
) -> None:
    """Per-migration goldens for conversations migration
    ``001_adopt_schema_version_marker`` (DB journal redesign spec §7.2).

    Adoption, not migration: the handler brings an existing populated
    conversations.db under the framework without touching its data. pre.sqlite =
    the conversations schema (``_apply_conversations_schema`` — creates the
    transcript tables + the ``conversation_schema_version='1'`` marker) + one
    ``conversation_source_files`` row + an EMPTY ``schema_migrations`` ledger
    (001 is the first conversations migration, no predecessor) + user_version 0.
    post.sqlite = the row UNCHANGED, the marker still '1', plus the 001 marker
    stamped. Loaded by
    ``tests/test_conversations_migration_001_per_migration_goldens.py``."""
    scenario_dir.mkdir(parents=True, exist_ok=True)
    pre = scenario_dir / "pre.sqlite"
    post = scenario_dir / "post.sqlite"

    def _build_pre(path: Path) -> None:
        if path.exists():
            path.unlink()
        register_fixture_db(path)
        mod = _load_db_module()
        conn = sqlite3.connect(path)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            _apply_conversations_schema_v1_fixture(mod, conn)
            conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(name TEXT PRIMARY KEY, applied_at_utc TEXT NOT NULL)"
            )
            conn.execute(
                "INSERT INTO conversation_source_files "
                "(path, size_bytes, mtime_ns, last_byte_offset, last_ingested_at) "
                "VALUES (?, ?, ?, ?, ?)",
                ("/fake/.claude/projects/-Users-u-proj/sess.jsonl",
                 128, 1, 128, "2026-04-15T15:00:00Z"),
            )
            conn.commit()
        finally:
            conn.close()

    def _build_post(src: Path, dst: Path) -> None:
        if dst.exists():
            dst.unlink()
        import shutil
        shutil.copy(src, dst)
        register_fixture_db(dst)
        mod = _load_db_module()
        handler = None
        for m in mod._CONVERSATIONS_MIGRATIONS:
            if m.name == "001_adopt_schema_version_marker":
                handler = m.handler
                break
        if handler is None:
            raise SystemExit(
                "conversations migration 001_adopt_schema_version_marker not registered"
            )
        conn = sqlite3.connect(dst)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            handler(conn)
            conn.execute(
                "INSERT OR IGNORE INTO schema_migrations(name, applied_at_utc) "
                "VALUES (?, ?)",
                ("001_adopt_schema_version_marker", TS_STATS_FIVE_APPLIED),
            )
            conn.commit()
        finally:
            conn.close()

    _build_pre(pre)
    _build_post(pre, post)


def main() -> int:
    os.environ["TZ"] = "Etc/UTC"
    FIXTURES_ROOT.mkdir(parents=True, exist_ok=True)
    build_02_upgrade(FIXTURES_ROOT / "02-upgrade-with-some-applied")
    build_03_failure(FIXTURES_ROOT / "03-migration-raises-banner-renders")
    build_07_downgrade(FIXTURES_ROOT / "07-downgrade-detected-exit-2")
    build_09_both(FIXTURES_ROOT / "09-cache-db-and-stats-db")
    build_10_legacy_markers(FIXTURES_ROOT / "10-legacy-marker-recognized-by-db-status")
    build_11_five_hour_dedup_after_backfill(
        FIXTURES_ROOT / "11-five-hour-dedup-after-backfill"
    )
    build_12_skipped_dedup_not_rerun(
        FIXTURES_ROOT / "12-skipped-dedup-not-rerun-after-backfill"
    )
    build_per_migration_001_dedup_highest_wins(
        FIXTURES_ROOT / "per-migration" / "001_dedup_highest_wins"
    )
    build_per_migration_002_conversation_messages_backfill(
        FIXTURES_ROOT / "per-migration" / "002_conversation_messages_backfill"
    )
    build_per_migration_003_conversation_reingest_tool_ids(
        FIXTURES_ROOT / "per-migration" / "003_conversation_reingest_tool_ids"
    )
    build_per_migration_004_conversation_reingest_subagent_kind(
        FIXTURES_ROOT / "per-migration" / "004_conversation_reingest_subagent_kind"
    )
    build_per_migration_007_conversation_reingest_enrichment(
        FIXTURES_ROOT / "per-migration" / "007_conversation_reingest_enrichment"
    )
    build_per_migration_008_session_entries_speed_backfill(
        FIXTURES_ROOT / "per-migration" / "008_session_entries_speed_backfill"
    )
    build_per_migration_009_conversation_media_reingest(
        FIXTURES_ROOT / "per-migration" / "009_conversation_media_reingest"
    )
    build_per_migration_010_conversation_search_split(
        FIXTURES_ROOT / "per-migration" / "010_conversation_search_split"
    )
    build_per_migration_011_conversation_promote_command_args(
        FIXTURES_ROOT / "per-migration"
        / "011_conversation_promote_command_args"
    )
    build_per_migration_012_create_conversation_ai_titles(
        FIXTURES_ROOT / "per-migration"
        / "012_create_conversation_ai_titles"
    )
    build_per_migration_013_create_conversation_sessions(
        FIXTURES_ROOT / "per-migration"
        / "013_create_conversation_sessions"
    )
    build_per_migration_014_conversation_queued_prompt_reingest(
        FIXTURES_ROOT / "per-migration"
        / "014_conversation_queued_prompt_reingest"
    )
    build_per_migration_015_conversation_sessions_filter_columns(
        FIXTURES_ROOT / "per-migration"
        / "015_conversation_sessions_filter_columns"
    )
    build_per_migration_016_drop_search_aux(
        FIXTURES_ROOT / "per-migration" / "016_drop_search_aux"
    )
    build_per_migration_017_arm_nested_agent_reingest(
        FIXTURES_ROOT / "per-migration" / "017_arm_nested_agent_reingest"
    )
    build_per_migration_018_create_conversation_title_fts(
        FIXTURES_ROOT / "per-migration" / "018_create_conversation_title_fts"
    )
    build_per_migration_019_create_conversation_file_touches(
        FIXTURES_ROOT / "per-migration" / "019_create_conversation_file_touches"
    )
    build_per_migration_020_session_entries_physical_unique(
        FIXTURES_ROOT / "per-migration" / "020_session_entries_physical_unique"
    )
    build_per_migration_021_index_conversation_messages_cwd(
        FIXTURES_ROOT / "per-migration" / "021_index_conversation_messages_cwd"
    )
    build_per_migration_022_index_conversation_messages_model(
        FIXTURES_ROOT / "per-migration" / "022_index_conversation_messages_model"
    )
    build_per_migration_023_conversation_sessions_enrichment_columns(
        FIXTURES_ROOT / "per-migration"
        / "023_conversation_sessions_enrichment_columns"
    )
    build_per_migration_024_codex_fused_ingest_rebuild(
        FIXTURES_ROOT / "per-migration" / "024_codex_fused_ingest_rebuild"
    )
    build_per_migration_025_codex_conversation_normalization(
        FIXTURES_ROOT / "per-migration" / "025_codex_conversation_normalization"
    )
    build_per_migration_026_codex_conversation_key_backfill(
        FIXTURES_ROOT / "per-migration" / "026_codex_conversation_key_backfill"
    )
    build_per_migration_027_codex_fork_preamble_rebuild(
        FIXTURES_ROOT / "per-migration" / "027_codex_fork_preamble_rebuild"
    )
    build_per_migration_028_split_conversation_store(
        FIXTURES_ROOT / "per-migration" / "028_split_conversation_store"
    )
    build_per_migration_029_backfill_claude_account(
        FIXTURES_ROOT / "per-migration" / "029_backfill_claude_account"
    )
    build_per_migration_030_session_entries_cache_creation_split(
        FIXTURES_ROOT / "per-migration"
        / "030_session_entries_cache_creation_split"
    )
    build_per_migration_031_codex_file_account_map(
        FIXTURES_ROOT / "per-migration" / "031_codex_file_account_map"
    )
    build_per_migration_032_codex_canonical_reset_anchor(
        FIXTURES_ROOT / "per-migration" / "032_codex_canonical_reset_anchor"
    )
    build_per_migration_033_codex_reset_anchor_component_closure(
        FIXTURES_ROOT / "per-migration"
        / "033_codex_reset_anchor_component_closure"
    )
    build_per_migration_034_codex_window_spend_adoption(
        FIXTURES_ROOT / "per-migration" / "034_codex_window_spend_adoption"
    )
    build_per_migration_008_recompute_weekly_cost_snapshots_dedup_fix(
        FIXTURES_ROOT / "per-migration"
        / "008_recompute_weekly_cost_snapshots_dedup_fix"
    )
    build_per_migration_011_budget_milestone_period_keys(
        FIXTURES_ROOT / "per-migration" / "011_budget_milestone_period_keys"
    )
    build_per_migration_012_unify_budget_milestones_vendor(
        FIXTURES_ROOT / "per-migration" / "012_unify_budget_milestones_vendor"
    )
    build_per_migration_013_codex_quota_projection_state(
        FIXTURES_ROOT / "per-migration" / "013_codex_quota_projection_state"
    )
    # W3 backfill (#279 S7): the 7 previously-missing per-migration goldens —
    # stats 001-004/007 + cache 005/006 (stats 005/006 remain the only
    # hand-built, builder-less goldens).
    build_per_migration_001_five_hour_block_models_backfill_v1(
        FIXTURES_ROOT / "per-migration"
        / "001_five_hour_block_models_backfill_v1"
    )
    build_per_migration_002_five_hour_block_projects_backfill_v1(
        FIXTURES_ROOT / "per-migration"
        / "002_five_hour_block_projects_backfill_v1"
    )
    build_per_migration_003_merge_5h_block_duplicates_v1(
        FIXTURES_ROOT / "per-migration" / "003_merge_5h_block_duplicates_v1"
    )
    build_per_migration_004_heal_forked_week_start_date_buckets(
        FIXTURES_ROOT / "per-migration"
        / "004_heal_forked_week_start_date_buckets"
    )
    build_per_migration_007_observed_pre_credit_pct(
        FIXTURES_ROOT / "per-migration" / "007_observed_pre_credit_pct"
    )
    build_per_migration_005_conversation_reingest_meta(
        FIXTURES_ROOT / "per-migration" / "005_conversation_reingest_meta"
    )
    build_per_migration_006_conversation_reingest_source_tool_use_id(
        FIXTURES_ROOT / "per-migration"
        / "006_conversation_reingest_source_tool_use_id"
    )
    build_per_migration_conversations_001_adopt_schema_version_marker(
        FIXTURES_ROOT / "per-migration"
        / "conversations_001_adopt_schema_version_marker"
    )
    build_per_migration_035_codex_thread_source_inference_replay(
        FIXTURES_ROOT / "per-migration"
        / "035_codex_thread_source_inference_replay"
    )
    build_per_migration_conversations_002_codex_thread_source_inference_replay(
        FIXTURES_ROOT / "per-migration"
        / "conversations_002_codex_thread_source_inference_replay"
    )
    build_per_migration_conversations_003_background_mcp_result_replay(
        FIXTURES_ROOT / "per-migration"
        / "conversations_003_background_mcp_result_replay"
    )
    build_per_migration_conversations_004_codex_find_projection(
        FIXTURES_ROOT / "per-migration"
        / "conversations_004_codex_find_projection"
    )
    build_per_migration_conversations_005_conversation_account_dimension(
        FIXTURES_ROOT / "per-migration"
        / "conversations_005_conversation_account_dimension"
    )
    build_per_migration_conversations_006_backfill_codex_file_touches(
        FIXTURES_ROOT / "per-migration"
        / "conversations_006_backfill_codex_file_touches"
    )
    build_per_migration_conversations_007_codex_find_projection_v2_meta(
        FIXTURES_ROOT / "per-migration"
        / "conversations_007_codex_find_projection_v2_meta"
    )
    build_per_migration_conversations_008_conversation_render_revision(
        FIXTURES_ROOT / "per-migration"
        / "conversations_008_conversation_render_revision"
    )
    build_per_migration_conversations_009_conversation_title_staging_and_account_stamps(
        FIXTURES_ROOT / "per-migration"
        / "conversations_009_conversation_title_staging_and_account_stamps"
    )
    build_per_migration_036_codex_quota_window_identity_index(
        FIXTURES_ROOT / "per-migration"
        / "036_codex_quota_window_identity_index"
    )
    build_per_migration_037_codex_quota_change_ledger(
        FIXTURES_ROOT / "per-migration" / "037_codex_quota_change_ledger"
    )
    build_per_migration_038_codex_session_files_ingest_complete(
        FIXTURES_ROOT / "per-migration"
        / "038_codex_session_files_ingest_complete"
    )
    build_per_migration_039_codex_quota_observed_model_backfill(
        FIXTURES_ROOT / "per-migration"
        / "039_codex_quota_observed_model_backfill"
    )
    build_per_migration_040_codex_quota_physical_group_index(
        FIXTURES_ROOT / "per-migration"
        / "040_codex_quota_physical_group_index"
    )
    build_per_migration_041_codex_quota_unresolved_model_index(
        FIXTURES_ROOT / "per-migration"
        / "041_codex_quota_unresolved_model_index"
    )
    build_per_migration_042_codex_entries_root_path_index(
        FIXTURES_ROOT / "per-migration"
        / "042_codex_entries_root_path_index"
    )
    build_per_migration_043_codex_window_attributions(
        FIXTURES_ROOT / "per-migration"
        / "043_codex_window_attributions"
    )
    build_per_migration_044_codex_accounting_change_ledger(
        FIXTURES_ROOT / "per-migration"
        / "044_codex_accounting_change_ledger"
    )
    build_per_migration_045_conversation_render_revision_columns(
        FIXTURES_ROOT / "per-migration"
        / "045_conversation_render_revision_columns"
    )
    build_per_migration_046_codex_source_file_identity(
        FIXTURES_ROOT / "per-migration"
        / "046_codex_source_file_identity"
    )
    build_per_migration_047_spill_free_read_paths(
        FIXTURES_ROOT / "per-migration"
        / "047_spill_free_read_paths"
    )
    build_per_migration_048_codex_quota_physical_group_order(
        FIXTURES_ROOT / "per-migration"
        / "048_codex_quota_physical_group_order"
    )
    build_per_migration_049_codex_rollout_containers(
        FIXTURES_ROOT / "per-migration" / "049_codex_rollout_containers"
    )
    build_per_migration_050_preserve_claude_cost_attribution(
        FIXTURES_ROOT / "per-migration" / "050_preserve_claude_cost_attribution"
    )
    build_per_migration_051_codex_retained_identities(
        FIXTURES_ROOT / "per-migration" / "051_codex_retained_identities"
    )
    build_per_migration_052_codex_delete_trigger_plans(
        FIXTURES_ROOT / "per-migration" / "052_codex_delete_trigger_plans"
    )
    build_per_migration_053_codex_reset_anchor_evidence(
        FIXTURES_ROOT / "per-migration" / "053_codex_reset_anchor_evidence"
    )
    build_per_migration_054_accounting_read_models(
        FIXTURES_ROOT / "per-migration" / "054_accounting_read_models"
    )
    build_per_migration_055_claude_attribution_revisions(
        FIXTURES_ROOT / "per-migration" / "055_claude_attribution_revisions"
    )
    build_per_migration_056_codex_quota_recent_read_indexes(
        FIXTURES_ROOT / "per-migration" / "056_codex_quota_recent_read_indexes"
    )
    build_per_migration_057_codex_quota_anchor_capture_index(
        FIXTURES_ROOT / "per-migration" / "057_codex_quota_anchor_capture_index"
    )
    build_per_migration_conversations_010_codex_conversation_source_file_identity(
        FIXTURES_ROOT / "per-migration"
        / "conversations_010_codex_conversation_source_file_identity"
    )
    build_per_migration_conversations_011_conversation_latest_meta_indexes(
        FIXTURES_ROOT / "per-migration"
        / "conversations_011_conversation_latest_meta_indexes"
    )
    build_per_migration_conversations_012_codex_conversation_containers(
        FIXTURES_ROOT / "per-migration"
        / "conversations_012_codex_conversation_containers"
    )
    build_per_migration_conversations_013_conversation_sessions_input_fingerprint(
        FIXTURES_ROOT / "per-migration"
        / "conversations_013_conversation_sessions_input_fingerprint"
    )
    build_per_migration_058_discovery_source_evidence(
        FIXTURES_ROOT / "per-migration" / "058_discovery_source_evidence"
    )
    build_per_migration_conversations_014_discovery_source_evidence(
        FIXTURES_ROOT / "per-migration"
        / "conversations_014_discovery_source_evidence"
    )
    build_per_migration_059_antigravity_accounting(
        FIXTURES_ROOT / "per-migration" / "059_antigravity_accounting"
    )
    build_per_migration_060_codex_service_tier(
        FIXTURES_ROOT / "per-migration" / "060_codex_service_tier"
    )
    build_per_migration_061_claude_deferred_incarnation(
        FIXTURES_ROOT / "per-migration" / "061_claude_deferred_incarnation"
    )
    build_per_migration_062_codex_quota_occurrences(
        FIXTURES_ROOT / "per-migration" / "062_codex_quota_occurrences"
    )
    build_per_migration_063_codex_capture_exceptions(
        FIXTURES_ROOT / "per-migration" / "063_codex_capture_exceptions"
    )
    build_per_migration_064_codex_hook_probe_indexes(
        FIXTURES_ROOT / "per-migration" / "064_codex_hook_probe_indexes"
    )
    build_per_migration_065_antigravity_step_call_models(
        FIXTURES_ROOT / "per-migration" / "065_antigravity_step_call_models"
    )
    print(f"Wrote fixtures to {FIXTURES_ROOT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
