"""Task 9 — in-place cutover to the epoch-gated stats index (spec §7.1/§8).

A REAL pre-journal install (stats.db at legacy migration head 13, no journal)
must upgrade automatically, in place, with zero loss: on the first new-binary
open, ``open_db`` runs the legacy dispatcher to head 13, then ``run_cutover``
exports every journal-covered row into a ``bootstrap-<ts>.jsonl`` segment,
stamps ``journal_id = b:<table>:<rowid>`` on every exported row, advances the
ingest cursor past the bootstrap, and stamps ``user_version = STATS_INDEX_EPOCH``
— all crash-safe. Thereafter the steady-state open is zero-DDL; the frozen
legacy dispatcher fences old binaries via ``DowngradeDetected``.

These tests cover ITEM 1 (the cutover), ITEM 2 (the epoch gate + registry
freeze), and ITEM 3 (invariant tests): round-trip determinism, no-NULL
survivors, byte-identical reader output pre/post, retry-safety at each crash
point, fencing / version-mismatch, steady-state zero-DDL, and the prod guard.

Isolation mirrors tests/test_rebuild_heal.py: load_script() drops cached
_cctally_* siblings; fresh modules are imported AFTER; redirect_paths pins the
data dir. Cutover runs OUTSIDE CCTALLY_MIGRATION_TEST_MODE, so the epoch gate is
engaged (len(_STATS_MIGRATIONS) == 13).
"""
from __future__ import annotations
import sys
import types

import argparse
import contextlib
import datetime as dt
import hashlib
import json
import pathlib
import sqlite3

import pytest

from conftest import load_script, redirect_paths


@pytest.fixture
def ns(monkeypatch, tmp_path):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    return ns


def _core():
    import _cctally_core
    return _cctally_core


def _jr():
    import _cctally_journal
    return _cctally_journal


def _lib_journal():
    """The pure journal kernel, imported the way `_core()` and `_jr()` do."""
    import _lib_journal as module
    return module


class _TrackedConnection(sqlite3.Connection):
    closed = False

    def close(self):
        self.closed = True
        super().close()


def _track_connections(monkeypatch):
    store = sys.modules["_cctally_store"]
    real_connect = store.sqlite3.connect
    opened = []

    def tracked_connect(*args, **kwargs):
        kwargs.setdefault("factory", _TrackedConnection)
        conn = real_connect(*args, **kwargs)
        opened.append(conn)
        return conn

    # #630 S2: rebind the module name on the IMPORTING module. Every
    # store open — cache, conversations and stats alike — connects
    # through `_cctally_store`, so a rebind there is the whole
    # chokepoint, and `sqlite3.connect` itself is never mutated, so no
    # unrelated caller of the stdlib module sees this at all. The residual
    # is stated rather than implied: `_cctally_store.sqlite3` is shared by
    # every thread in this worker, so a concurrent STORE open inside the
    # window still reaches this trap. Narrower than patching
    # `sqlite3.connect`, not closure.
    _iso_sqlite3 = types.SimpleNamespace(**vars(store.sqlite3))
    _iso_sqlite3.connect = tracked_connect
    monkeypatch.setattr(store, "sqlite3", _iso_sqlite3)
    return opened


# --- canonical logical dump (spec §10; ORDER BY natural key; drop rowid FKs) ---

_DUMP_TABLES = (
    "weekly_usage_snapshots", "weekly_cost_snapshots", "week_reset_events",
    "five_hour_reset_events", "weekly_credit_floors", "percent_milestones",
    "five_hour_milestones", "budget_milestones", "projected_milestones",
    "project_budget_milestones",
    # quota_alert_arming (§5.3 "state") — folded by natural-key upsert; carries
    # no journal_id, so it never appears in the no-NULL-survivors invariant, but
    # its forward-only activation boundary IS part of the canonical logical dump.
    "quota_alert_arming",
)
_DROP_COLS = {"id", "usage_snapshot_id", "cost_snapshot_id", "reset_event_id",
              "block_id"}


def _table_rows(conn, table, where=""):
    cols = [d[1] for d in conn.execute(f"PRAGMA table_info({table})")]
    keep = [c for c in cols if c not in _DROP_COLS]
    rows = [tuple(r) for r in conn.execute(
        f"SELECT {', '.join(keep)} FROM {table} {where}")]
    return sorted(rows, key=lambda x: tuple(str(v) for v in x))


def _canonical_dump(conn):
    return {t: _table_rows(conn, t) for t in _DUMP_TABLES}


def _block_map(conn, where=""):
    cols = [d[1] for d in conn.execute("PRAGMA table_info(five_hour_blocks)")]
    keep = [c for c in cols if c not in _DROP_COLS]
    return {
        row[keep.index("five_hour_window_key")]: tuple(row)
        for row in conn.execute(
            f"SELECT {', '.join(keep)} FROM five_hour_blocks {where}")
    }


def _assert_blocks_converge(live, rb):
    """CLOSED blocks are journal-covered (block_close evts) and must match live
    EXACTLY; the rebuild may additionally RE-MATERIALIZE extra projection blocks
    from snapshots whose window key the live cutover's gated backfill never
    materialized (a §5.3 documented projection edge). So require every closed-in-
    live block to exist unchanged in the rebuild, and tolerate rebuild extras."""
    live_closed = _block_map(live, "WHERE is_closed = 1")
    rb_all = _block_map(rb)
    for key, row in live_closed.items():
        assert rb_all.get(key) == row, (
            f"closed block {key} diverged: live={row!r} rb={rb_all.get(key)!r}")
    for child in ("five_hour_block_models", "five_hour_block_projects"):
        keys = ", ".join(str(int(k)) for k in live_closed) or "NULL"
        lr = _table_rows(live, child, f"WHERE five_hour_window_key IN ({keys})")
        rr = _table_rows(rb, child, f"WHERE five_hour_window_key IN ({keys})")
        assert lr == rr, f"{child} for closed blocks diverged: {lr!r} vs {rr!r}"


# --- realistic legacy-head-13 fixture (populated, NO journal, journal_id NULL) --

_JOURNAL_TABLES = (
    "weekly_usage_snapshots", "weekly_cost_snapshots", "week_reset_events",
    "five_hour_reset_events", "five_hour_blocks", "weekly_credit_floors",
    "percent_milestones", "five_hour_milestones", "budget_milestones",
    "projected_milestones", "project_budget_milestones",
)

_WSA = "2026-01-01T00:00:00+00:00"
_WEA = "2026-01-07T23:59:59+00:00"


def _seed_stats(conn, *, with_open_block=False, with_arming=False,
                with_terminal=False):
    """Seed one realistic row per journal-covered stats table, with valid FK
    links (percent milestone -> snapshot/cost/reset; 5h milestone -> snapshot/
    block-by-window-key). All journal_id left NULL (pre-cutover)."""
    ex = conn.execute
    # snapshots (rowid 1 = weekly milestone anchor, rowid 2 = 5h milestone anchor)
    ex("INSERT INTO weekly_usage_snapshots (captured_at_utc, week_start_date, "
       "week_end_date, week_start_at, week_end_at, weekly_percent, page_url, "
       "source, payload_json, five_hour_percent, five_hour_resets_at, "
       "five_hour_window_key) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
       ("2026-01-04T09:00:00Z", "2026-01-01", "2026-01-08", _WSA, _WEA, 40.0,
        None, "statusline", "{}", 55.0, "2026-01-04T14:00:00Z", 111))
    ex("INSERT INTO weekly_usage_snapshots (captured_at_utc, week_start_date, "
       "week_end_date, week_start_at, week_end_at, weekly_percent, page_url, "
       "source, payload_json, five_hour_percent, five_hour_resets_at, "
       "five_hour_window_key) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
       ("2026-01-04T13:00:00Z", "2026-01-01", "2026-01-08", _WSA, _WEA, 60.0,
        None, "statusline", "{}", 80.0, "2026-01-04T14:00:00Z", 222))
    # cost snapshot (rowid 1)
    ex("INSERT INTO weekly_cost_snapshots (captured_at_utc, week_start_date, "
       "week_end_date, week_start_at, week_end_at, range_start_iso, "
       "range_end_iso, cost_usd, source, mode, project) "
       "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
       ("2026-01-04T09:00:00Z", "2026-01-01", "2026-01-08", _WSA, _WEA,
        _WSA, "2026-01-04T09:00:00+00:00", 12.5, "cctally-range-cost", "auto",
        None))
    # week reset event (rowid 1)
    ex("INSERT INTO week_reset_events (detected_at_utc, old_week_end_at, "
       "new_week_end_at, effective_reset_at_utc, observed_pre_credit_pct) "
       "VALUES (?,?,?,?,?)",
       ("2026-01-04T11:00:00Z", _WEA, "2026-01-14T23:59:59+00:00",
        "2026-01-04T11:00:00+00:00", 40.0))
    # five hour reset event (rowid 1)
    ex("INSERT INTO five_hour_reset_events (detected_at_utc, "
       "five_hour_window_key, prior_percent, post_percent, "
       "effective_reset_at_utc) VALUES (?,?,?,?,?)",
       ("2026-01-04T12:00:00Z", 222, 80.0, 20.0, "2026-01-04T12:00:00+00:00"))
    # closed five hour block (rowid 1) + children
    ex("INSERT INTO five_hour_blocks (five_hour_window_key, five_hour_resets_at, "
       "block_start_at, first_observed_at_utc, last_observed_at_utc, "
       "final_five_hour_percent, seven_day_pct_at_block_start, "
       "seven_day_pct_at_block_end, crossed_seven_day_reset, total_input_tokens, "
       "total_output_tokens, total_cache_create_tokens, total_cache_read_tokens, "
       "total_cost_usd, is_closed, created_at_utc, last_updated_at_utc) "
       "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
       (111, "2026-01-04T14:00:00Z", "2026-01-04T09:00:00Z",
        "2026-01-04T09:00:00Z", "2026-01-04T13:59:00Z", 90.0, 40.0, 60.0, 0,
        1000, 2000, 500, 300, 8.75, 1, "2026-01-04T09:00:00Z",
        "2026-01-04T13:59:00Z"))
    ex("INSERT INTO five_hour_block_models (block_id, five_hour_window_key, "
       "model, input_tokens, output_tokens, cache_create_tokens, "
       "cache_read_tokens, cost_usd, entry_count) VALUES (?,?,?,?,?,?,?,?,?)",
       (1, 111, "claude-opus-4", 1000, 2000, 500, 300, 8.75, 4))
    ex("INSERT INTO five_hour_block_projects (block_id, five_hour_window_key, "
       "project_path, input_tokens, output_tokens, cache_create_tokens, "
       "cache_read_tokens, cost_usd, entry_count) VALUES (?,?,?,?,?,?,?,?,?)",
       (1, 111, "/repo/app", 1000, 2000, 500, 300, 8.75, 4))
    # weekly credit floor (rowid 1)
    ex("INSERT INTO weekly_credit_floors (week_start_date, effective_at_utc, "
       "observed_pre_credit_pct, applied_at_utc) VALUES (?,?,?,?)",
       ("2026-01-01", "2026-01-04T10:00:00+00:00", 46.0,
        "2026-01-04T10:00:05Z"))
    # percent milestone (rowid 1): usage->1, cost->1, reset->1
    ex("INSERT INTO percent_milestones (captured_at_utc, week_start_date, "
       "week_end_date, week_start_at, week_end_at, percent_threshold, "
       "cumulative_cost_usd, marginal_cost_usd, usage_snapshot_id, "
       "cost_snapshot_id, reset_event_id, five_hour_percent_at_crossing, "
       "alerted_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
       ("2026-01-04T09:00:00Z", "2026-01-01", "2026-01-08", _WSA, _WEA, 40,
        12.5, 3.0, 1, 1, 1, 55.0, None))
    # 5h milestone (rowid 1): usage->2, block->1 (window key 111), reset->0
    ex("INSERT INTO five_hour_milestones (block_id, five_hour_window_key, "
       "percent_threshold, captured_at_utc, usage_snapshot_id, "
       "block_input_tokens, block_output_tokens, block_cache_create_tokens, "
       "block_cache_read_tokens, block_cost_usd, marginal_cost_usd, "
       "seven_day_pct_at_crossing, reset_event_id) "
       "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
       (1, 111, 80, "2026-01-04T13:00:00Z", 2, 1000, 2000, 500, 300, 8.75,
        1.5, 60.0, 0))
    # budget / projected / project milestones
    ex("INSERT INTO budget_milestones (vendor, period_start_at, period, "
       "threshold, budget_usd, spent_usd, consumption_pct, crossed_at_utc, "
       "alerted_at) VALUES (?,?,?,?,?,?,?,?,?)",
       ("claude", _WSA, "week", 90, 300.0, 275.0, 91.6,
        "2026-01-04T09:00:00Z", None))
    ex("INSERT INTO projected_milestones (week_start_at, period, metric, "
       "threshold, projected_value, denominator, crossed_at_utc, alerted_at) "
       "VALUES (?,?,?,?,?,?,?,?)",
       (_WSA, "week", "weekly_pct", 90, 95.0, 100.0,
        "2026-01-04T09:00:00Z", None))
    ex("INSERT INTO project_budget_milestones (week_start_at, project_key, "
       "threshold, budget_usd, spent_usd, consumption_pct, crossed_at_utc, "
       "alerted_at) VALUES (?,?,?,?,?,?,?,?)",
       (_WSA, "/repo/app", 90, 25.0, 24.0, 96.0, "2026-01-04T09:00:00Z", None))
    if with_arming:
        # A quota_alert_arming row — the §5.3 "state" family. Its
        # activated_at_utc is a FORWARD-ONLY alert boundary that must survive
        # cutover→rebuild VERBATIM (not re-armed at `now`). Distinct root key
        # (`root-arm`) so no seeded quota observation / reconcile ever touches
        # it: the reconcile only re-arms identities it builds a history for.
        ex("INSERT INTO quota_alert_arming (source, source_root_key, "
           "logical_limit_key, observed_slot, window_minutes, rule_fingerprint, "
           "activated_at_utc) VALUES (?,?,?,?,?,?,?)",
           ("codex", "root-arm", "5h", "primary", 300, "fp-arm-1",
            "2026-01-04T10:30:00+00:00"))
    if with_terminal:
        # A quota_threshold_events row — TERMINAL alert evidence (#416 §7.2).
        # `disposition`, `alerted_at` and `created_at_utc` must survive
        # cutover -> rebuild VERBATIM, or the rebuild forgets the alert already
        # fired and the next reconcile is free to fire it again. Distinct root
        # key (`root-term`) so no seeded observation / reconcile re-derives it.
        ex("INSERT INTO quota_threshold_events (source, source_root_key, "
           "logical_limit_key, observed_slot, window_minutes, resets_at_utc, "
           "threshold, qualifying_kind, qualifying_percent, projected_percent, "
           "severity, created_at_utc, disposition, alerted_at, suppressed_at) "
           "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
           ("codex", "root-term", "5h", "primary", 300,
            "2026-01-04T14:00:00+00:00", 90, "actual", 92.5, None, "warn",
            "2026-01-04T11:15:00+00:00", "alerted", "2026-01-04T11:15:00+00:00",
            None))
    if with_open_block:
        _seed_open_block(conn)


def _seed_open_block(conn):
    """An open block whose window has no reading."""
    conn.execute("INSERT INTO five_hour_blocks (five_hour_window_key, "
       "five_hour_resets_at, block_start_at, first_observed_at_utc, "
       "last_observed_at_utc, final_five_hour_percent, "
       "seven_day_pct_at_block_start, seven_day_pct_at_block_end, "
       "crossed_seven_day_reset, total_input_tokens, total_output_tokens, "
       "total_cache_create_tokens, total_cache_read_tokens, total_cost_usd, "
       "is_closed, created_at_utc, last_updated_at_utc) "
       "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
       (999, "2026-01-04T19:00:00Z", "2026-01-04T14:00:00Z",
        "2026-01-04T14:00:00Z", "2026-01-04T15:00:00Z", 30.0, 60.0, 65.0,
        0, 100, 200, 50, 30, 1.0, 0, "2026-01-04T14:00:00Z",
        "2026-01-04T15:00:00Z"))


def _seed_quota(core):
    """Seed one cache.db quota_window_snapshot (rowid 1) via a RAW connection.

    Deliberately NOT via ``open_cache_db()``: on a fresh cache.db that opener
    runs the migration dispatcher, which arms + fires a Codex re-ingest — a
    heavyweight side effect that also drives a stats reconcile through
    ``open_db``. We only need one quota row for the cutover to export, so we
    apply the cache schema, stamp every migration applied (so any later
    ``open_cache_db`` fast-paths with no re-ingest), and insert the row."""
    import _cctally_db as db
    cache = sqlite3.connect(core.CACHE_DB_PATH)
    try:
        db._apply_cache_schema(cache)
        cache.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations "
            "(name TEXT PRIMARY KEY, applied_at_utc TEXT NOT NULL)")
        for m in db._CACHE_MIGRATIONS:
            cache.execute(
                "INSERT OR IGNORE INTO schema_migrations VALUES (?, 't')",
                (m.name,))
        cache.execute(f"PRAGMA user_version = {len(db._CACHE_MIGRATIONS)}")
        cache.execute(
            "INSERT INTO quota_window_snapshots (source, source_root_key, "
            "source_path, line_offset, captured_at_utc, observed_slot, "
            "logical_limit_key, limit_id, limit_name, window_minutes, "
            "used_percent, resets_at_utc, plan_type, individual_limit_json, "
            "reached_type, observed_model) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("codex", "root-a", "/x/rollout.jsonl", 10, "2026-01-04T09:00:00Z",
             "primary", "5h", "L1", "5h", 300, 42.0, "2026-01-04T14:00:00Z",
             "pro", None, None, "gpt-5"))
        cache.commit()
    finally:
        cache.close()


def _build_legacy_install(ns, *, with_open_block=False, with_quota=False,
                          with_arming=False, with_terminal=False):
    """Build a legacy-head-13 stats.db (no journal, journal_id NULL, uv=13)."""
    core = _core()
    conn = core.open_db()  # fresh -> empty cutover to epoch (no bootstrap)
    try:
        _seed_stats(conn, with_open_block=with_open_block,
                    with_arming=with_arming, with_terminal=with_terminal)
        for t in _JOURNAL_TABLES:
            conn.execute(f"UPDATE {t} SET journal_id = NULL")
        conn.execute("DROP TABLE IF EXISTS stats_open_fixups")
        conn.execute("PRAGMA user_version = 13")
        conn.commit()
    finally:
        conn.close()
    if with_quota:
        _seed_quota(core)


# ==========================================================================
# ITEM 2 — registry freeze + epoch constants
# ==========================================================================

def test_stats_registry_is_frozen_at_13(ns):
    import _cctally_db as db
    assert db.STATS_REGISTRY_FROZEN_HEAD == 13
    assert len(db._STATS_MIGRATIONS) == 13, (
        "stats registry must stay frozen at 13 (spec §7.1) — the module-load "
        "assertion in _cctally_db enforces this")


def test_the_legacy_stats_head_constant_stays_13(ns):
    core = _core()
    # This module's subject, the cutover, introduced the epoch model at epoch
    # 1000. The legacy stats registry stays frozen at head 13: a stats schema
    # change is an epoch bump. The epoch value itself is pinned once, in
    # tests/test_stats_index_epoch_pin.py; its history is the comment above
    # `STATS_INDEX_EPOCH` in `bin/_cctally_core.py`.
    assert core.LEGACY_STATS_HEAD == 13


# ==========================================================================
# ITEM 1 — the cutover: trigger, export, stamp, epoch
# ==========================================================================

def test_cutover_fires_on_legacy_open_and_stamps_epoch(ns):
    _build_legacy_install(ns)
    core = _core()
    conn = core.open_db()  # uv<=13 -> cutover
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == \
            core.STATS_INDEX_EPOCH
        # a bootstrap segment now exists
        segs = _jr().list_segments()
        assert any(s.startswith("bootstrap-") for s in segs), segs
    finally:
        conn.close()


def test_no_null_journal_id_survivors(ns):
    # Includes an OPEN block: it is a re-materialized projection, so it stays
    # journal_id NULL (never harvested until it closes) — every OTHER journal-
    # covered row, and every CLOSED block, must carry a stamped journal_id.
    _build_legacy_install(ns, with_open_block=True)
    core = _core()
    conn = core.open_db()
    try:
        for t in (
            "weekly_usage_snapshots", "weekly_cost_snapshots",
            "week_reset_events", "five_hour_reset_events", "weekly_credit_floors",
            "percent_milestones", "five_hour_milestones", "budget_milestones",
            "projected_milestones", "project_budget_milestones",
        ):
            n = conn.execute(
                f"SELECT COUNT(*) FROM {t} WHERE journal_id IS NULL").fetchone()[0]
            assert n == 0, f"{t} has {n} NULL journal_id rows post-cutover"
        # closed blocks stamped, open block(s) left NULL (projection)
        closed_null = conn.execute(
            "SELECT COUNT(*) FROM five_hour_blocks "
            "WHERE is_closed = 1 AND journal_id IS NULL").fetchone()[0]
        assert closed_null == 0, "closed blocks must carry journal_id"
        open_null = conn.execute(
            "SELECT COUNT(*) FROM five_hour_blocks "
            "WHERE is_closed = 0 AND journal_id IS NULL").fetchone()[0]
        assert open_null == 1, "the open block stays a NULL-journal_id projection"
    finally:
        conn.close()


def test_bootstrap_ids_are_rowid_stable(ns):
    _build_legacy_install(ns)
    core = _core()
    conn = core.open_db()
    try:
        # every journal_id is the b:<table>:<rowid> cutover scheme
        for t in ("weekly_usage_snapshots", "percent_milestones",
                  "weekly_credit_floors"):
            for row in conn.execute(f"SELECT id, journal_id FROM {t}"):
                assert row["journal_id"] == f"b:{t}:{row['id']}"
    finally:
        conn.close()


# ==========================================================================
# ITEM 3.1 — cutover round-trip: rebuild from the bootstrap reproduces the DB
# ==========================================================================

def test_rebuild_from_bootstrap_reproduces_cutover_db(ns, tmp_path):
    _build_legacy_install(ns)
    core, jr = _core(), _jr()
    live = core.open_db()  # cutover
    live_dump = _canonical_dump(live)

    target = tmp_path / "rebuilt.db"
    jr.rebuild_stats_index(
        context=jr.RebuildContext(trigger="test-fixture"),
        target_path=str(target),
    )
    rb = core.open_db(_target_path=str(target))
    try:
        rb_dump = _canonical_dump(rb)
        for tbl in live_dump:
            assert live_dump[tbl] == rb_dump[tbl], (
                f"{tbl} diverged:\nlive={live_dump[tbl]!r}\nrb  ={rb_dump[tbl]!r}")
        _assert_blocks_converge(live, rb)
        # FK remap: the rebuilt percent milestone's usage_snapshot_id resolves to
        # the rebuilt snapshot carrying the equivalent logical id.
        mrow = rb.execute(
            "SELECT usage_snapshot_id FROM percent_milestones").fetchone()
        srow = rb.execute(
            "SELECT journal_id FROM weekly_usage_snapshots WHERE id = ?",
            (mrow[0],)).fetchone()
        assert srow[0] == "b:weekly_usage_snapshots:1", (
            "milestone FK did not remap to the equivalent snapshot")
    finally:
        rb.close()
        live.close()


def test_cutover_rematerializes_quota_from_bootstrap(ns, tmp_path):
    _build_legacy_install(ns, with_quota=True)
    core, jr = _core(), _jr()
    core.open_db().close()  # cutover exports the quota obs into the bootstrap
    import _cctally_cache
    cache = _cctally_cache.open_cache_db()
    try:
        cache.execute("DELETE FROM quota_window_snapshots")
        cache.commit()
    finally:
        cache.close()
    jr.rebuild_stats_index(
        context=jr.RebuildContext(trigger="test-fixture"),
        target_path=str(tmp_path / "rb.db"),
    )
    cache = _cctally_cache.open_cache_db()
    try:
        n = cache.execute(
            "SELECT COUNT(*) FROM quota_window_snapshots "
            "WHERE source_root_key = 'root-a'").fetchone()[0]
    finally:
        cache.close()
    assert n == 1, "cutover-journaled quota obs must re-materialize the cache"


def test_cutover_arming_boundary_survives_rebuild_verbatim(ns, tmp_path):
    # Task-9 P2 / Task-11 Item 0: the quota_alert_arming activation boundary is a
    # forward-only alert clock that MUST survive cutover → rebuild-from-bootstrap
    # VERBATIM — never re-armed at `now`. quota_alert_arming carries NO journal_id
    # column: the fold applier upserts by natural key, so cutover exports it as a
    # `qaa:` evt STATE record and does NOT stamp it (hence its exclusion from the
    # no-NULL-journal_id-survivors invariant).
    _build_legacy_install(ns, with_arming=True)
    core, jr = _core(), _jr()
    live = core.open_db()  # cutover exports the arming row as a qaa: evt
    try:
        live_boundary = live.execute(
            "SELECT activated_at_utc FROM quota_alert_arming "
            "WHERE source_root_key = 'root-arm'").fetchone()
        assert live_boundary is not None, "cutover dropped the arming row"
        assert live_boundary[0] == "2026-01-04T10:30:00+00:00"
    finally:
        live.close()
    # Rebuild from the bootstrap segment ALONE (no live reconcile) — the boundary
    # must be byte-verbatim, proving replay of the journaled state, not a re-arm.
    target = tmp_path / "rb.db"
    jr.rebuild_stats_index(
        context=jr.RebuildContext(trigger="test-fixture"),
        target_path=str(target),
    )
    rb = core.open_db(_target_path=str(target))
    try:
        row = rb.execute(
            "SELECT activated_at_utc, rule_fingerprint FROM quota_alert_arming "
            "WHERE source_root_key = 'root-arm'").fetchone()
        assert row is not None, "rebuild lost the arming boundary"
        assert row[0] == "2026-01-04T10:30:00+00:00", (
            f"arming boundary re-armed instead of replayed verbatim: {row[0]!r}")
        assert row[1] == "fp-arm-1"
    finally:
        rb.close()


# ==========================================================================
# ITEM 3.3 — byte-identical reader output pre/post cutover
# ==========================================================================

def _percent_breakdown_json(ns, capsys):
    args = argparse.Namespace(week_start=None, week_start_name=None,
                              json=True, tz=None)
    rc = ns["cmd_percent_breakdown"](args)
    assert rc == 0
    return capsys.readouterr().out


def test_reader_output_byte_identical_pre_post_cutover(ns, capsys, monkeypatch):
    import _cctally_percent_breakdown as pb
    import _cctally_store as st
    # percent-breakdown calls now_utc_iso() directly, so CCTALLY_AS_OF does not
    # reach its generatedAt field. Pin that clock seam across both renders.
    monkeypatch.setattr(pb, "now_utc_iso", lambda: "2026-01-10T00:00:00Z")
    # A mutable toggle drives the epoch gate WITHOUT monkeypatch.undo() (which
    # would reset the redirect_paths patches back to the real prod dir — the
    # documented gotcha). BEFORE: gate OFF, so open_db reads the uv=13 fixture
    # without cutting over. AFTER: gate ON, so the read cuts over first.
    gate = {"on": False}
    monkeypatch.setattr(st, "stats_epoch_enabled", lambda: gate["on"])
    _build_legacy_install(ns, with_quota=False)  # ONE uv=13 fixture
    before = _percent_breakdown_json(ns, capsys)  # gate OFF -> reads uv=13, no cutover
    gate["on"] = True
    after = _percent_breakdown_json(ns, capsys)   # gate ON -> cuts over the SAME fixture
    assert before == after, "cutover changed reader output"


# ==========================================================================
# Bootstrap retry naming and #496 S5 exact-equivalent reuse predicates
# ==========================================================================

def test_cutover_segment_name_advances_past_every_published_bootstrap(ns):
    jr = _jr()
    now = dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)
    current = "bootstrap-20260101T000000_000000.jsonl"
    newer = "bootstrap-20260102T030405_000006.jsonl"

    assert jr._cutover_segment_name(now) == current
    assert jr._cutover_segment_name(
        now, existing=["observations-2026-01.jsonl"]
    ) == current
    assert jr._cutover_segment_name(
        now, existing=[current]
    ) == "bootstrap-20260101T000000_000001.jsonl"
    assert jr._cutover_segment_name(
        now, existing=[current, newer]
    ) == "bootstrap-20260102T030405_000007.jsonl"


@pytest.mark.parametrize(
    "newest",
    [
        "bootstrap-not-a-timestamp.jsonl",
        "bootstrap-99991231T235959_999999.jsonl",
    ],
)
def test_cutover_segment_name_fails_closed_when_newest_cannot_advance(
    ns, newest
):
    jr = _jr()
    now = dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)
    with pytest.raises(jr.JournalError, match="cannot mint a cutover bootstrap"):
        jr._cutover_segment_name(now, existing=[newest])


def test_reusable_bootstrap_name_returns_none_without_an_exact_match():
    jl = _lib_journal()
    existing = [
        ("bootstrap-20260101T000000_000000.jsonl", 100, "a" * 64),
        ("bootstrap-20260102T000000_000000.jsonl", 200, "b" * 64),
    ]
    # Only the newest entry is ever considered, so each refusal below is decided
    # against the 200-byte "b" segment and never against the older "a" one.
    assert jl.reusable_bootstrap_name("c" * 64, 100, existing) is None
    # the newest length differs, so the digest is never reached
    assert jl.reusable_bootstrap_name("b" * 64, 100, existing) is None
    # the newest length agrees and the digest does not
    assert jl.reusable_bootstrap_name("a" * 64, 200, existing) is None


def test_reusable_bootstrap_name_returns_the_newest_bootstrap_when_it_matches():
    jl = _lib_journal()
    existing = [
        ("bootstrap-20260101T000000_000000.jsonl", 100, "a" * 64),
        ("bootstrap-20260103T000000_000000.jsonl", 100, "a" * 64),
        ("bootstrap-20260102T000000_000000.jsonl", 100, "a" * 64),
    ]
    assert jl.reusable_bootstrap_name("a" * 64, 100, existing) == (
        "bootstrap-20260103T000000_000000.jsonl"
    )


def test_reusable_bootstrap_name_ignores_non_bootstrap_entries():
    jl = _lib_journal()
    existing = [("observations-2026-01.jsonl", 100, "a" * 64)]
    assert jl.reusable_bootstrap_name("a" * 64, 100, existing) is None


def test_reusable_bootstrap_name_refuses_a_match_behind_a_newer_bootstrap():
    """Reuse is refused unless the match is also the canonically NEWEST
    bootstrap on disk.

    Stamping the cursor at an older match would leave the newer bootstrap
    outside the cursor, and the next ingest would then fold that stale
    bootstrap's records into stats.db. Writing a fresh segment instead restores
    the pre-reuse invariant, where the minted name always sorted last.

    The caller reports EVERY published bootstrap, using `None` as the digest for
    one it did not read because the length already differed.
    """
    jl = _lib_journal()
    older = "bootstrap-20260101T000000_000000.jsonl"
    newer = "bootstrap-20260102T000000_000000.jsonl"
    existing = [(older, 100, "a" * 64), (newer, 55, None)]
    assert jl.reusable_bootstrap_name("a" * 64, 100, existing) is None
    # The identical older segment IS reused once it is the newest on disk, so
    # the refusal above is about the ordering and not about the match itself.
    assert jl.reusable_bootstrap_name("a" * 64, 100, existing[:1]) == older
    # A newer bootstrap that DOES match is reused, digest and length agreeing.
    assert jl.reusable_bootstrap_name(
        "b" * 64, 55, [(older, 100, "a" * 64), (newer, 55, "b" * 64)]
    ) == newer
    # A newer bootstrap the caller could not stat carries a `None` length, and
    # refuses reuse for the same reason: it is unknown, not absent.
    assert jl.reusable_bootstrap_name(
        "a" * 64, 100, [(older, 100, "a" * 64), (newer, None, None)]
    ) is None


# ==========================================================================
# ITEM 3.4 — retry-safety at each crash point
# ==========================================================================

def _legacy_still_functional(core):
    """A crashed cutover leaves uv<=13; the FROZEN legacy dispatcher fast-paths
    it (old binary fully functional)."""
    import _cctally_db as db
    conn = sqlite3.connect(core.DB_PATH)
    try:
        uv = conn.execute("PRAGMA user_version").fetchone()[0]
        assert uv <= 13, f"crashed cutover left uv={uv} (should stay legacy)"
        db._run_pending_migrations(conn, registry=db._STATS_MIGRATIONS,
                                   db_label="stats.db")  # must not raise
    finally:
        conn.close()


def test_crash_before_rename_retries_clean(ns, monkeypatch):
    _build_legacy_install(ns)
    core, jr = _core(), _jr()
    real_wbs = jr._write_bootstrap_segment
    monkeypatch.setattr(jr, "_write_bootstrap_segment",
                        lambda *a, **k: (_ for _ in ()).throw(
                            RuntimeError("crash before rename")))
    with pytest.raises(RuntimeError):
        core.open_db()
    _legacy_still_functional(core)
    # Restore ONLY the crashed function (never monkeypatch.undo() — that would
    # reset the redirect_paths patches back to the real prod dir, the gotcha).
    monkeypatch.setattr(jr, "_write_bootstrap_segment", real_wbs)
    conn = core.open_db()  # retry succeeds
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == \
            core.STATS_INDEX_EPOCH
        n = conn.execute(
            "SELECT COUNT(*) FROM weekly_usage_snapshots "
            "WHERE journal_id IS NULL").fetchone()[0]
        assert n == 0
    finally:
        conn.close()


def test_cutover_failure_closes_every_opened_connection(ns, monkeypatch):
    _build_legacy_install(ns)
    core, jr = _core(), _jr()
    opened = _track_connections(monkeypatch)
    monkeypatch.setattr(
        jr,
        "_write_bootstrap_segment",
        lambda *_a, **_k: (_ for _ in ()).throw(
            RuntimeError("simulated bootstrap publication failure")
        ),
    )

    with pytest.raises(RuntimeError, match="bootstrap publication"):
        core.open_db()

    assert opened
    assert all(conn.closed for conn in opened)


def test_crash_after_rename_mid_txn_rolls_back_and_retries(ns, monkeypatch):
    _build_legacy_install(ns)
    core, jr = _core(), _jr()
    real_write_cursor = jr._write_cursor

    def boom(*a, **k):
        raise RuntimeError("crash after rename, mid-txn")

    monkeypatch.setattr(jr, "_write_cursor", boom)
    with pytest.raises(RuntimeError):
        core.open_db()
    # the bootstrap file was renamed into place (a harmless orphan), but the
    # journal_id stamps + epoch bump rolled back.
    orphans = [s for s in jr.list_segments() if s.startswith("bootstrap-")]
    assert len(orphans) == 1, orphans
    _legacy_still_functional(core)
    monkeypatch.setattr(jr, "_write_cursor", real_write_cursor)
    conn = core.open_db()  # retry -> reuses the orphan, writes no second file
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == \
            core.STATS_INDEX_EPOCH
        assert conn.execute(
            "SELECT COUNT(*) FROM percent_milestones "
            "WHERE journal_id IS NULL").fetchone()[0] == 0
        # #496 S5 §3: the retry re-exports the same rows byte for byte, so it
        # adopts the orphan rather than publishing a byte-identical twin. The
        # cursor it stamps therefore names that same segment.
        assert [
            s for s in jr.list_segments() if s.startswith("bootstrap-")
        ] == orphans
        cursor = conn.execute(
            "SELECT segment, offset FROM journal_cursor WHERE id = 1"
        ).fetchone()
        assert cursor[0] == orphans[0]
        assert cursor[1] == (core.JOURNAL_DIR / orphans[0]).stat().st_size
        assert not list(core.JOURNAL_DIR.glob("*.partial"))
    finally:
        conn.close()


def test_double_cutover_is_idempotent(ns, tmp_path):
    _build_legacy_install(ns)
    core, jr = _core(), _jr()
    core.open_db().close()  # cutover #1
    _c1 = core.open_db()
    try:
        d1 = _canonical_dump(_c1)
    finally:
        _c1.close()
    first = [s for s in jr.list_segments() if s.startswith("bootstrap-")]
    assert len(first) == 1, first
    # force a SECOND cutover by reverting the epoch stamp (simulates a stray
    # re-trigger); bootstrap ids are stable so the second export is idempotent.
    conn = sqlite3.connect(core.DB_PATH)
    conn.execute("PRAGMA user_version = 13")
    conn.commit()
    conn.close()
    live = core.open_db()  # cutover #2
    try:
        d2 = _canonical_dump(live)
        assert d1 == d2, "second cutover changed the logical state"
    finally:
        live.close()
    # #496 S5 §3: idempotent on disk too — the identical export reuses the
    # segment cutover #1 published instead of adding a second one.
    assert [
        s for s in jr.list_segments() if s.startswith("bootstrap-")
    ] == first
    # a rebuild over the single bootstrap segment still reproduces the DB.
    jr.rebuild_stats_index(
        context=jr.RebuildContext(trigger="test-fixture"),
        target_path=str(tmp_path / "rb.db"),
    )
    rb = core.open_db(_target_path=str(tmp_path / "rb.db"))
    try:
        assert _canonical_dump(rb) == d1
    finally:
        rb.close()


def test_the_reused_segment_is_made_durable_before_the_cursor_names_it(
    ns, monkeypatch
):
    """Reuse must not stamp a cursor at a segment it never made durable.

    `_write_bootstrap_segment` fsyncs the file, fsyncs the directory, renames,
    and fsyncs the directory again, so the segment a fresh cutover names is on
    disk before the transaction that names it commits. The reuse branch adopts a
    file some OTHER attempt renamed, and that rename can still be only in the
    page cache: the retry would commit, SQLite's commit would make the cursor and
    the epoch stamp durable, and a power loss before the kernel flushed the
    directory entry would leave a cursor naming a bootstrap that does not exist.

    The ordering is not visible in any output, so this asserts it structurally:
    the reused segment's inode must be fsynced and the journal directory must be
    fsynced, both before `_write_cursor` runs.
    """
    _build_legacy_install(ns)
    core, jr = _core(), _jr()
    real_write_cursor = jr._write_cursor
    monkeypatch.setattr(
        jr, "_write_cursor",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("crash mid-txn")))
    with pytest.raises(RuntimeError):
        core.open_db()
    orphans = [s for s in jr.list_segments() if s.startswith("bootstrap-")]
    assert len(orphans) == 1, orphans
    orphan_inode = (core.JOURNAL_DIR / orphans[0]).stat().st_ino

    events = []
    real_fsync = jr.os.fsync
    real_fsync_dir = jr._fsync_dir

    def fsync(fd):
        try:
            events.append(("fsync", jr.os.fstat(fd).st_ino))
        except OSError:  # pragma: no cover — a closed fd would raise below too
            pass
        return real_fsync(fd)

    def fsync_dir(path):
        events.append(("fsync_dir", str(path)))
        return real_fsync_dir(path)

    def write_cursor(*a, **k):
        events.append(("write_cursor", None))
        return real_write_cursor(*a, **k)

    # #630 S2: patch the IMPORTER's reference, never the shared
    # stdlib module object, which every other importer and every
    # concurrent thread resolves through.
    _iso_os = types.SimpleNamespace(**vars(jr.os))
    _iso_os.fsync = fsync
    monkeypatch.setattr(jr, "os", _iso_os)
    monkeypatch.setattr(jr, "_fsync_dir", fsync_dir)
    monkeypatch.setattr(jr, "_write_cursor", write_cursor)
    core.open_db().close()  # the retry, which reuses the orphan

    assert [
        s for s in jr.list_segments() if s.startswith("bootstrap-")
    ] == orphans, "the retry wrote a segment instead of reusing the orphan"
    stamps = [i for i, (kind, _v) in enumerate(events) if kind == "write_cursor"]
    assert stamps, events
    before = events[: stamps[0]]
    assert ("fsync", orphan_inode) in before, (
        "the reused segment must be fsynced before the cursor names it; "
        f"events before the cursor stamp were {before!r}"
    )
    assert ("fsync_dir", str(core.JOURNAL_DIR)) in before, (
        "the journal directory entry must be fsynced before the cursor names "
        f"the segment; events before the cursor stamp were {before!r}"
    )


def test_a_genuinely_differing_retry_writes_a_new_segment(ns, monkeypatch):
    """Reuse is exact-equivalence only. An export that actually changed between
    the attempts must still publish its own segment, or the cursor would name a
    file that does not contain the rows just stamped."""
    _build_legacy_install(ns)
    core, jr = _core(), _jr()
    real_write_cursor = jr._write_cursor
    monkeypatch.setattr(
        jr, "_write_cursor",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("crash mid-txn")))
    with pytest.raises(RuntimeError):
        core.open_db()
    first = [s for s in jr.list_segments() if s.startswith("bootstrap-")]
    assert len(first) == 1, first

    conn = sqlite3.connect(core.DB_PATH)
    try:
        conn.execute(
            "INSERT INTO weekly_usage_snapshots (captured_at_utc, "
            "week_start_date, week_end_date, week_start_at, week_end_at, "
            "weekly_percent, page_url, source, payload_json, "
            "five_hour_percent, five_hour_resets_at, five_hour_window_key) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            ("2026-01-05T09:00:00Z", "2026-01-01", "2026-01-08", _WSA, _WEA,
             70.0, None, "statusline", "{}", 30.0, "2026-01-05T14:00:00Z",
             333))
        conn.execute("UPDATE weekly_usage_snapshots SET journal_id = NULL")
        conn.commit()
    finally:
        conn.close()

    monkeypatch.setattr(jr, "_write_cursor", real_write_cursor)
    core.open_db().close()
    after = [s for s in jr.list_segments() if s.startswith("bootstrap-")]
    assert len(after) == 2, after
    assert first[0] in after


def test_backward_clock_retry_stamps_past_the_crash_orphan(
    ns, monkeypatch, tmp_path
):
    """A fresh retry segment must cover every published bootstrap (#509).

    Attempt one publishes under T2 and crashes before the cursor commit.  An
    old-binary write then changes the retry export while the wall clock steps
    back to T1.  The retry therefore cannot reuse the orphan and must mint its
    fresh segment *after* T2 in canonical order.  That makes the next ingest a
    no-op over the bootstrap prefix and preserves byte-zero rebuild parity.
    """
    _build_legacy_install(ns)
    core, jr = _core(), _jr()
    t1 = dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)
    t2 = dt.datetime(2026, 1, 2, tzinfo=dt.timezone.utc)
    t2_name = jr._cutover_segment_name(t2)
    real_write_cursor = jr._write_cursor

    crashed = sqlite3.connect(core.DB_PATH)
    crashed.row_factory = sqlite3.Row
    monkeypatch.setattr(
        jr,
        "_write_cursor",
        lambda *_a, **_k: (_ for _ in ()).throw(
            RuntimeError("crash after bootstrap rename")
        ),
    )
    try:
        with pytest.raises(RuntimeError, match="crash after bootstrap rename"):
            jr.run_cutover(crashed, now_utc=t2)
    finally:
        crashed.close()
    assert jr.list_segments() == [t2_name]
    _legacy_still_functional(core)

    # A reachable differing export: the legacy binary appended one more usage
    # snapshot before the new binary retried the cutover.
    legacy = sqlite3.connect(core.DB_PATH)
    try:
        legacy.execute(
            "INSERT INTO weekly_usage_snapshots (captured_at_utc, "
            "week_start_date, week_end_date, week_start_at, week_end_at, "
            "weekly_percent, page_url, source, payload_json, "
            "five_hour_percent, five_hour_resets_at, five_hour_window_key) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            ("2026-01-05T09:00:00Z", "2026-01-01", "2026-01-08", _WSA, _WEA,
             70.0, None, "statusline", "{}", 30.0,
             "2026-01-05T14:00:00Z", 333),
        )
        legacy.commit()
    finally:
        legacy.close()

    monkeypatch.setattr(jr, "_write_cursor", real_write_cursor)
    retry = sqlite3.connect(core.DB_PATH)
    retry.row_factory = sqlite3.Row
    try:
        retry_name = jr.run_cutover(retry, now_utc=t1)
        segments = jr.list_segments()
        assert segments == [t2_name, retry_name]
        cursor = retry.execute(
            "SELECT segment, offset FROM journal_cursor WHERE id = 1"
        ).fetchone()
        assert tuple(cursor) == (
            retry_name,
            (core.JOURNAL_DIR / retry_name).stat().st_size,
        )

        ingest = jr.run_stats_ingest(mode="authoritative", conn=retry)
        assert ingest.ran and ingest.consumed == 0, ingest
        live_dump = _canonical_dump(retry)
    finally:
        retry.close()

    jr.rebuild_stats_index(
        context=jr.RebuildContext(trigger="test-fixture"),
        target_path=str(tmp_path / "backward-clock-rebuild.db"),
    )
    rebuilt = core.open_db(
        _target_path=str(tmp_path / "backward-clock-rebuild.db")
    )
    try:
        assert _canonical_dump(rebuilt) == live_dump
    finally:
        rebuilt.close()


def test_a_size_matching_but_byte_differing_segment_is_never_reused(ns):
    core, jr = _core(), _jr()
    core.JOURNAL_DIR.mkdir(parents=True, exist_ok=True)
    name = "bootstrap-20260101T000000_000000.jsonl"
    candidate = b'{"a":1}\n'
    published = b'{"a":2}\n'
    assert len(candidate) == len(published)
    (core.JOURNAL_DIR / name).write_bytes(published)
    assert jr._reusable_bootstrap(
        hashlib.sha256(candidate).hexdigest(), len(candidate)) is None
    # The same call with the PUBLISHED bytes does match, so the refusal above
    # is about the digest and not about the lookup finding nothing.
    assert jr._reusable_bootstrap(
        hashlib.sha256(published).hexdigest(), len(published)
    ) == (name, len(published))


def test_a_newer_non_matching_bootstrap_refuses_reuse(ns):
    """The scan must report every published bootstrap, not only the same-size
    ones, or the pure predicate cannot see that its match is stale.

    Reading is still bounded to the same-size candidates: a segment whose length
    already differs is reported with no digest.
    """
    core, jr = _core(), _jr()
    core.JOURNAL_DIR.mkdir(parents=True, exist_ok=True)
    blob = b'{"a":1}\n'
    digest = hashlib.sha256(blob).hexdigest()
    older = "bootstrap-20260101T000000_000000.jsonl"
    newer = "bootstrap-20260102T000000_000000.jsonl"
    (core.JOURNAL_DIR / older).write_bytes(blob)
    assert jr._reusable_bootstrap(digest, len(blob)) == (older, len(blob))
    (core.JOURNAL_DIR / newer).write_bytes(b'{"different":true,"bb":2}\n')
    assert jr._reusable_bootstrap(digest, len(blob)) is None


def test_an_unreadable_newest_bootstrap_refuses_reuse(ns, monkeypatch):
    """A bootstrap whose length cannot be read must be REPORTED, not dropped.

    Dropping it promotes the older byte-identical segment to canonically newest,
    and reuse then stamps a cursor that does not cover the newer bootstrap —
    the exact divergence the newest-only rule exists to refuse.
    """
    import os.path

    core, jr = _core(), _jr()
    core.JOURNAL_DIR.mkdir(parents=True, exist_ok=True)
    blob = b'{"a":1}\n'
    digest = hashlib.sha256(blob).hexdigest()
    older = "bootstrap-20260101T000000_000000.jsonl"
    newer = "bootstrap-20260102T000000_000000.jsonl"
    (core.JOURNAL_DIR / older).write_bytes(blob)
    assert jr._reusable_bootstrap(digest, len(blob)) == (older, len(blob))
    (core.JOURNAL_DIR / newer).write_bytes(b'{"different":true,"bb":2}\n')

    real_getsize = os.path.getsize

    def _getsize(path):
        if str(path).endswith(newer):
            raise OSError(13, "Permission denied")
        return real_getsize(path)

    monkeypatch.setattr(os.path, "getsize", _getsize)
    assert jr._reusable_bootstrap(digest, len(blob)) is None


def test_a_partial_cutover_file_is_never_a_reuse_candidate(ns):
    core, jr = _core(), _jr()
    core.JOURNAL_DIR.mkdir(parents=True, exist_ok=True)
    name = "bootstrap-20260101T000000_000000.jsonl"
    blob = b'{"a":1}\n'
    digest = hashlib.sha256(blob).hexdigest()
    (core.JOURNAL_DIR / (name + ".partial")).write_bytes(blob)
    assert jr._reusable_bootstrap(digest, len(blob)) is None
    # Once the same bytes are published under the final name, they ARE reused.
    (core.JOURNAL_DIR / name).write_bytes(blob)
    assert jr._reusable_bootstrap(digest, len(blob)) == (name, len(blob))


def test_two_bootstrap_segments_fold_idempotently(ns, tmp_path):
    """The two-bootstrap fold property, constructed directly.

    Reuse means the natural path no longer produces two bootstrap segments, so
    `test_double_cutover_is_idempotent` no longer covers this. Real installs
    still carry duplicate bootstraps a pre-reuse binary wrote — the journal is
    append-only and nothing removes them — so a rebuild must keep folding both
    to the same state (#496 S5 §5 criterion 3).
    """
    _build_legacy_install(ns)
    core, jr = _core(), _jr()
    live = core.open_db()  # cutover
    try:
        d1 = _canonical_dump(live)
    finally:
        live.close()
    single = jr.rebuild_stats_index(
        context=jr.RebuildContext(trigger="test-fixture"),
        target_path=str(tmp_path / "one.db"),
    )
    assert single.segments_read >= 1
    one = core.open_db(_target_path=str(tmp_path / "one.db"))
    try:
        d_single = _canonical_dump(one)
    finally:
        one.close()
    # The comparison below is against the SINGLE-bootstrap rebuild, which is
    # what makes the two-bootstrap fold idempotent rather than merely
    # self-consistent. It is non-vacuous only if that dump carries rows.
    assert any(d_single.values()), d_single
    assert d_single == d1, "the single-bootstrap rebuild did not reproduce the DB"

    bootstraps = [s for s in jr.list_segments() if s.startswith("bootstrap-")]
    assert len(bootstraps) == 1, bootstraps
    twin = "bootstrap-29991231T235959_999999.jsonl"
    (core.JOURNAL_DIR / twin).write_bytes(
        (core.JOURNAL_DIR / bootstraps[0]).read_bytes())
    assert jr.list_segments()[:2] == [bootstraps[0], twin]

    jr.rebuild_stats_index(
        context=jr.RebuildContext(trigger="test-fixture"),
        target_path=str(tmp_path / "two.db"),
    )
    rb = core.open_db(_target_path=str(tmp_path / "two.db"))
    try:
        assert _canonical_dump(rb) == d_single, (
            "folding a duplicated bootstrap segment changed the logical state")
    finally:
        rb.close()


# ==========================================================================
# ITEM 3.5 — fencing + version mismatch
# ==========================================================================

def test_old_binary_frozen_dispatcher_fences_epoch_db(ns):
    _build_legacy_install(ns)
    core = _core()
    core.open_db().close()  # cutover -> uv=1000
    import _cctally_db as db
    conn = sqlite3.connect(core.DB_PATH)
    try:
        # The FROZEN legacy registry IS what an OLD binary runs: uv 1000 > 13.
        with pytest.raises(db.DowngradeDetected):
            db._run_pending_migrations(conn, registry=db._STATS_MIGRATIONS,
                                       db_label="stats.db")
    finally:
        conn.close()


def test_epoch_mismatch_with_journal_rebuilds(ns):
    _build_legacy_install(ns)
    core = _core()
    live = core.open_db()  # cutover -> uv=1000, bootstrap exists
    before = _canonical_dump(live)
    live.close()
    # A writer can create its segment before its first append lands. Replayable
    # bytes in the older bootstrap still make the journal a valid rebuild source
    # even though journal_high_water() ends at offset zero.
    #
    # Reproduce #512's externally restored clock-anomaly state exactly. Before
    # bounded empty-tail recovery, this synthetic far-future segment made the
    # cutover-op append refuse permanently under #511's physical-order guard.
    empty_latest = core.JOURNAL_DIR / "observations-9999-12.jsonl"
    assert not empty_latest.exists()
    empty_latest.touch()
    assert _jr().journal_high_water() == (empty_latest.name, 0)
    # bump to a FUTURE epoch (a newer binary touched it) — a mismatch on THIS
    # binary that must resolve by journal rebuild, NOT by corruption heal.
    conn = sqlite3.connect(core.DB_PATH)
    conn.execute(f"PRAGMA user_version = {core.STATS_INDEX_EPOCH + 1}")
    conn.commit()
    conn.close()
    inode_before = pathlib.Path(core.DB_PATH).stat().st_ino
    import _cctally_store as store
    healed = store.resolve_stats_epoch_mismatch()
    try:
        assert healed.execute("PRAGMA user_version").fetchone()[0] == \
            core.STATS_INDEX_EPOCH
        assert _canonical_dump(healed) == before, "rebuild lost data"
    finally:
        healed.close()
    assert not empty_latest.exists(), "empty future segment was not recovered"
    # #496 S3: the version-ahead index is READABLE, so it is republished
    # transactionally into the same file rather than preserved and replaced.
    # Preservation is a consequence of destroying a file, and nothing is
    # destroyed; `db backup --db stats` is the supported snapshot command.
    assert pathlib.Path(core.DB_PATH).stat().st_ino == inode_before
    quarantine = core.APP_DIR / "quarantine"
    assert not quarantine.exists() or list(quarantine.iterdir()) == []


def test_epoch_mismatch_without_journal_hard_errors(ns):
    core = _core()
    core.open_db().close()  # fresh empty install -> uv=1000, NO journal
    # remove any journal dir and bump to a future epoch with no journal to
    # rebuild from -> hard error, never a silent rebuild-to-empty.
    import shutil
    if core.JOURNAL_DIR.exists():
        shutil.rmtree(core.JOURNAL_DIR)
    conn = sqlite3.connect(core.DB_PATH)
    conn.execute(f"PRAGMA user_version = {core.STATS_INDEX_EPOCH + 1}")
    conn.commit()
    conn.close()
    import _cctally_db as db
    import _cctally_store as store
    with pytest.raises(db.StatsEpochMismatchError):
        store.resolve_stats_epoch_mismatch()


# ==========================================================================
# ITEM 3.6 — steady-state zero-DDL
# ==========================================================================

def _trace_open(ns, monkeypatch, **kw):
    seen: list[str] = []
    store = sys.modules["_cctally_store"]
    real_sqlite3 = store.sqlite3
    real_connect = real_sqlite3.connect

    def traced(*a, **k):
        conn = real_connect(*a, **k)
        conn.set_trace_callback(seen.append)
        return conn

    # #630 S2: rebind the module name on the IMPORTING module. Every
    # store open — cache, conversations and stats alike — connects
    # through `_cctally_store`, so a rebind there is the whole
    # chokepoint, and `sqlite3.connect` itself is never mutated, so no
    # unrelated caller of the stdlib module sees this at all. The residual
    # is stated rather than implied: `_cctally_store.sqlite3` is shared by
    # every thread in this worker, so a concurrent STORE open inside the
    # window still reaches this trap. Narrower than patching
    # `sqlite3.connect`, not closure.
    _iso_sqlite3 = types.SimpleNamespace(**vars(real_sqlite3))
    _iso_sqlite3.connect = traced
    monkeypatch.setattr(store, "sqlite3", _iso_sqlite3)
    conn = ns["open_db"](**kw)
    conn.close()
    monkeypatch.setattr(store, "sqlite3", real_sqlite3)
    # A missed rebind returns an empty list, and every assertion built on this
    # helper is about a statement being ABSENT, so it would pass vacuously.
    assert seen, "the traced connect never fired; the rebind missed the opener"
    return seen


def test_steady_state_open_runs_zero_ddl(ns, monkeypatch):
    _build_legacy_install(ns)
    core = _core()
    core.open_db().close()  # cutover -> uv=1000 steady state
    seen = _trace_open(ns, monkeypatch)
    offenders = [
        s for s in seen
        if any(tok in s.upper() for tok in (
            "CREATE TABLE", "CREATE INDEX", "ALTER TABLE"))
        or "schema_migrations" in s
        or s.strip().upper().startswith(("INSERT", "UPDATE"))
        or "PRAGMA USER_VERSION =" in s.upper()
    ]
    assert offenders == [], f"steady-state open ran schema work: {offenders}"


# ==========================================================================
# ITEM 3.7 — prod guard: a dev checkout must refuse to cut over a prod DB
# ==========================================================================

def _wire_prod_guard(core, tmp_path, monkeypatch):
    monkeypatch.setattr(core, "_real_prod_data_dir", lambda: core.DB_PATH.parent)
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    monkeypatch.setattr(core, "_repo_root", lambda: repo)
    monkeypatch.delenv("CCTALLY_ALLOW_PROD_MIGRATION", raising=False)


def test_cutover_refuses_prod_from_dev_checkout(ns, tmp_path, monkeypatch):
    _build_legacy_install(ns, with_quota=False)
    core = _core()
    import _cctally_db as db
    _wire_prod_guard(core, tmp_path, monkeypatch)
    with pytest.raises(db.ProdMigrationRefused):
        core.open_db()
    # DB left at legacy head, untouched
    conn = sqlite3.connect(core.DB_PATH)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 13
    finally:
        conn.close()


def test_cutover_prod_override_allows(ns, tmp_path, monkeypatch):
    _build_legacy_install(ns, with_quota=False)
    core = _core()
    _wire_prod_guard(core, tmp_path, monkeypatch)
    monkeypatch.setenv("CCTALLY_ALLOW_PROD_MIGRATION", "1")
    conn = core.open_db()
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == \
            core.STATS_INDEX_EPOCH
    finally:
        conn.close()


# ==========================================================================
# db recover --db stats retirement (spec §7.1)
# ==========================================================================

def test_db_recover_stats_is_retired(ns, capsys):
    import _cctally_db as db
    _build_legacy_install(ns, with_quota=False)
    core = _core()
    core.open_db().close()  # uv=1000
    rc = db.cmd_db_recover(argparse.Namespace(db="stats", yes=True))
    err = capsys.readouterr().err
    assert rc == 2
    assert "db rebuild --db stats" in err
    # the DB is untouched by the retired command
    conn = sqlite3.connect(core.DB_PATH)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == \
            core.STATS_INDEX_EPOCH
    finally:
        conn.close()


# ==========================================================================
# #416 Task 10 — terminal quota alert evidence must survive a rebuild
#
# `quota_threshold_events` is in NEITHER `_HARVEST_SPECS` (eight families,
# none of them this one) nor — before #416 — `_CUTOVER_SPECS`, and
# `rematerialize_quota_projection_for_rebuild` runs with
# `alert_eligible_roots=frozenset()`, so a rebuild could not recreate an
# `alerted` row at all. Every rebuild silently discarded the evidence that an
# alert had already fired — which is exactly what would let it fire again.
# ==========================================================================

def _terminal_row(conn, root="root-term"):
    return conn.execute(
        "SELECT disposition, alerted_at, suppressed_at, created_at_utc, "
        "       severity, qualifying_kind, qualifying_percent, threshold "
        "  FROM quota_threshold_events WHERE source_root_key = ?", (root,),
    ).fetchone()


def test_terminal_quota_events_survive_rebuild_verbatim(ns, tmp_path):
    _build_legacy_install(ns, with_terminal=True)
    core, jr = _core(), _jr()
    live = core.open_db()  # cutover exports the terminal row as a qte: evt
    try:
        before = _terminal_row(live)
        assert before is not None, "cutover dropped the terminal event"
        assert before[0] == "alerted"
    finally:
        live.close()

    target = tmp_path / "rb.db"
    jr.rebuild_stats_index(
        context=jr.RebuildContext(trigger="test-fixture"),
        target_path=str(target),
    )
    rb = core.open_db(_target_path=str(target))
    try:
        after = _terminal_row(rb)
        assert after is not None, "rebuild lost the terminal alert evidence"
        assert after == before, (
            f"rebuild did not preserve the terminal event verbatim: "
            f"{after!r} != {before!r}")
        assert after[1] == "2026-01-04T11:15:00+00:00", (
            "alerted_at was re-stamped at rebuild time instead of replayed")
    finally:
        rb.close()


def test_rebuild_fires_no_alerts_for_a_replayed_terminal_event(ns, tmp_path):
    """Acceptance criterion 8's second half. Replaying terminal evidence must
    RECORD that an alert fired, never dispatch one."""
    _build_legacy_install(ns, with_terminal=True)
    core, jr = _core(), _jr()
    core.open_db().close()

    dispatched = []
    import _cctally_journal as journal
    saved = getattr(journal, "ALERT_DISPATCHER", None)
    journal.ALERT_DISPATCHER = lambda *a, **k: dispatched.append((a, k))
    try:
        target = tmp_path / "rb.db"
        jr.rebuild_stats_index(
            context=jr.RebuildContext(trigger="test-fixture"),
            target_path=str(target),
        )
    finally:
        if saved is None:
            delattr(journal, "ALERT_DISPATCHER")
        else:
            journal.ALERT_DISPATCHER = saved
    assert dispatched == [], f"rebuild dispatched {len(dispatched)} alert(s)"

    rb = core.open_db(_target_path=str(target))
    try:
        assert _terminal_row(rb) is not None
    finally:
        rb.close()


def test_the_terminal_event_kind_is_registered_in_both_registries(ns):
    jr = _jr()
    assert "quota_threshold_event" in jr._EVT_SPECS
    assert any(spec.table == "quota_threshold_events"
               for spec in jr._CUTOVER_SPECS), (
        "quota_threshold_events has no _CutoverSpec, so a legacy install's "
        "terminal alert evidence is dropped at cutover")


def test_the_terminal_fold_applier_converges_rather_than_duplicating(ns):
    """The table has no `journal_id` column, so idempotence cannot ride an
    `INSERT OR IGNORE` on the journal id — it has to be the natural-key
    upsert, exactly like `quota_alert_arming`."""
    _build_legacy_install(ns, with_terminal=True)
    core, jr = _core(), _jr()
    conn = core.open_db()
    try:
        evt = {
            "id": "qte:x", "kind": "quota_threshold_event",
            "at": "2026-01-04T11:15:00+00:00",
            "payload": {
                "source": "codex", "source_root_key": "root-term",
                "account_key": "unattributed", "logical_limit_key": "5h",
                "observed_slot": "primary", "window_minutes": 300,
                "resets_at_utc": "2026-01-04T14:00:00+00:00", "threshold": 90,
                "qualifying_kind": "actual", "qualifying_percent": 92.5,
                "projected_percent": None, "severity": "warn",
                "created_at_utc": "2026-01-04T11:15:00+00:00",
                "disposition": "alerted",
                "alerted_at": "2026-01-04T11:15:00+00:00",
                "suppressed_at": None,
            },
        }
        jr._apply_quota_threshold_event(conn, evt)
        jr._apply_quota_threshold_event(conn, evt)
        conn.commit()
        assert conn.execute(
            "SELECT COUNT(*) FROM quota_threshold_events "
            "WHERE source_root_key='root-term'").fetchone()[0] == 1
        assert _terminal_row(conn)[0] == "alerted"
    finally:
        conn.close()


def test_the_fold_applier_restores_an_alerted_row_over_a_rederived_suppression(ns):
    """Ordering safety. The rebuild's re-materialization can legitimately
    re-derive the same crossing as a fresh `suppressed_backfill` row. Whichever
    of the two runs second, the JOURNALED terminal fact is what stands — so the
    applier upserts rather than `INSERT OR IGNORE`-ing."""
    _build_legacy_install(ns)
    core, jr = _core(), _jr()
    conn = core.open_db()
    try:
        conn.execute(
            "INSERT INTO quota_threshold_events (source, source_root_key, "
            "logical_limit_key, observed_slot, window_minutes, resets_at_utc, "
            "threshold, qualifying_kind, qualifying_percent, projected_percent, "
            "severity, created_at_utc, disposition, alerted_at, suppressed_at, "
            "account_key) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("codex", "root-x", "5h", "primary", 300,
             "2026-01-04T14:00:00+00:00", 90, "actual", 92.5, None, "warn",
             "2026-02-01T00:00:00+00:00", "suppressed_backfill", None,
             "2026-02-01T00:00:00+00:00", "unattributed"))
        jr._apply_quota_threshold_event(conn, {
            "id": "qte:y", "kind": "quota_threshold_event",
            "at": "2026-01-04T11:15:00+00:00",
            "payload": {
                "source": "codex", "source_root_key": "root-x",
                "account_key": "unattributed", "logical_limit_key": "5h",
                "observed_slot": "primary", "window_minutes": 300,
                "resets_at_utc": "2026-01-04T14:00:00+00:00", "threshold": 90,
                "qualifying_kind": "actual", "qualifying_percent": 92.5,
                "projected_percent": None, "severity": "warn",
                "created_at_utc": "2026-01-04T11:15:00+00:00",
                "disposition": "alerted",
                "alerted_at": "2026-01-04T11:15:00+00:00",
                "suppressed_at": None,
            },
        })
        conn.commit()
        row = _terminal_row(conn, "root-x")
        assert row[0] == "alerted"
        assert row[1] == "2026-01-04T11:15:00+00:00"
        assert row[2] is None
    finally:
        conn.close()


# ==========================================================================
# #1270 — a store from before accounts (v1.79.2 and older) is never current
# ==========================================================================

_PRE_ACCOUNT_SQL = (pathlib.Path(__file__).parent
                    / "fixtures" / "cutover" / "pre-account-v13.sql")


def _store():
    import _cctally_store
    return _cctally_store


def _db():
    import _cctally_db
    return _cctally_db


@contextlib.contextmanager
def _raw_stats():
    with contextlib.closing(sqlite3.connect(_core().DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        yield conn
        conn.commit()


def _version():
    with _raw_stats() as conn:
        return conn.execute("PRAGMA user_version").fetchone()[0]


@pytest.fixture
def old(ns, monkeypatch):
    """A v1.79.2 stats.db at version 13, and no worker process."""
    store = _store()
    monkeypatch.setattr(store, "defer_stats_epoch_rebuild", lambda: "pending")
    _core().APP_DIR.mkdir(parents=True, exist_ok=True)
    with _raw_stats() as conn:
        conn.executescript(_PRE_ACCOUNT_SQL.read_text())
    return ns


def _seed_old(**kw):
    with _raw_stats() as conn:
        _seed_stats(conn, with_arming=True, with_terminal=True, **kw)


def _open_defers():
    with pytest.raises(_db().StatsEpochRebuildDeferred):
        _core().open_db()


def _convert_as_v1_130():
    """Leave the store as v1.130.0 did: exported, its old unique keys kept,
    and stamped with the current epoch."""
    try:
        _core().open_db().close()
    except _db().StatsEpochRebuildDeferred:
        pass
    with _raw_stats() as conn:
        conn.execute(f"PRAGMA user_version = {_core().STATS_INDEX_EPOCH}")


def _old_facts(conn, columns=None):
    """Every seeded row over the columns that the old store has."""
    tables = (*_DUMP_TABLES, "five_hour_block_models",
              "five_hour_block_projects")
    if columns is None:
        columns = {t: [c[1] for c in conn.execute(f"PRAGMA table_info({t})")
                       if c[1] not in _DROP_COLS] for t in tables}
    return columns, {
        t: sorted((tuple(r) for r in conn.execute(
            f"SELECT {', '.join(columns[t])} FROM {t}")), key=str)
        for t in tables}


def _unique_keys_without_account(conn):
    return [t for t in (*_DUMP_TABLES, "five_hour_blocks",
                        "quota_window_blocks", "quota_percent_milestones")
            for i in conn.execute(f"PRAGMA index_list({t})").fetchall()
            if i[3] == "u" and "account_key" not in [
                c[2] for c in conn.execute(f"PRAGMA index_info({i[1]})")]]


def _claude_reading(percent):
    at = "2026-08-02T12:00:00Z"
    resets = int(dt.datetime(2026, 8, 6, tzinfo=dt.timezone.utc).timestamp())
    return _lib_journal().make_obs(
        at=at, src="statusline", provider="claude",
        payload={"weekly_percent": percent, "resets_at": resets,
                 "source": "statusline", "captured_at": at})


def _db_rebuild(ns):
    args = ns["build_parser"]().parse_args(["db", "rebuild", "--db", "stats"])
    return args.func(args)


@pytest.mark.parametrize("converted, by_hand", [
    (False, False), (True, False), (True, True)],
    ids=["version-13", "converted-by-v1.130", "db-rebuild-first"])
def test_a_store_from_before_accounts_is_rebuilt_with_its_history(
        old, monkeypatch, converted, by_hand):
    """After an update from v1.79.2 every new Claude reading, `cache-sync` and
    `codex quota blocks` failed for good, because the store kept unique keys
    without an account. The first open exports the history and hands the store
    to the ordinary rebuild, which must lose no saved row: no milestone or
    cost, no open block that has no reading of its own, no arming, and not
    that an alert already fired. `db rebuild` as the first command does the
    same. Each route records the login as the owner of that history; without
    it the week's later readings and its costs end in two accounts."""
    import _lib_accounts
    core, jr = _core(), _jr()
    core.CLAUDE_JSON_PATH.write_text(json.dumps(
        {"oauthAccount": {"accountUuid": "A"}}))
    _seed_old(with_open_block=not converted)
    with _raw_stats() as conn:
        columns, before = _old_facts(conn)
        alert = tuple(_terminal_row(conn))
    if converted:
        _convert_as_v1_130()
        with _raw_stats() as conn:
            _seed_open_block(conn)
    dispatched = []
    monkeypatch.setattr(jr, "ALERT_DISPATCHER",
                        lambda *a, **k: dispatched.append(a), raising=False)
    if by_hand:
        assert _db_rebuild(old) == 0
        conn = core.open_db()
    else:
        _open_defers()
        assert _version() < 1001
        _open_defers()
        conn = _store().resolve_stats_epoch_mismatch()
    assert jr.find_accounts_cutover_op() == _lib_accounts.account_key(
        "claude", "A")
    try:
        assert _unique_keys_without_account(conn) == []
        assert _old_facts(conn, columns)[1] == before
        assert tuple(_terminal_row(conn)) == alert
        block = conn.execute(
            "SELECT is_closed, block_start_at, first_observed_at_utc, "
            "final_five_hour_percent, seven_day_pct_at_block_start "
            "FROM five_hour_blocks WHERE five_hour_window_key = 999"
        ).fetchone()
        assert block is not None and tuple(block) == (
            0, "2026-01-04T14:00:00Z", "2026-01-04T14:00:00Z", 30.0, 60.0)
    finally:
        conn.close()
    assert dispatched == []

    jr.append_record(_claude_reading(12.0))
    jr.run_stats_ingest(mode="authoritative")
    with _raw_stats() as conn:
        assert conn.execute("SELECT COUNT(*) FROM weekly_usage_snapshots "
                            "WHERE weekly_percent = 12.0").fetchone()[0] == 1


def test_a_relative_data_folder_does_not_stop_a_rebuild(old, monkeypatch):
    """With `CCTALLY_DATA_DIR=./data`, `cctally db rebuild --db stats` ended
    with "relative paths can't be expressed as file URIs"."""
    core = _core()
    with _raw_stats() as conn:
        conn.execute("PRAGMA user_version = 1024")
    core.CACHE_DB_PATH.touch()
    monkeypatch.chdir(core.APP_DIR)
    for name in ("DB_PATH", "CACHE_DB_PATH"):
        monkeypatch.setattr(core, name, pathlib.Path(getattr(core, name).name))
    assert _store().live_stats_predate_accounts()
    assert _db().rebuild_cache_upgrade_pending()


def test_a_store_older_than_the_codex_quota_tables_is_rebuilt_as_well(old):
    """v1.69 and older had no Codex quota tables, so the first open creates
    them with the new keys. The other tables still have the old ones: a store
    judged by the quota tables alone would fail on every new reading."""
    with _raw_stats() as conn:
        for table in ("quota_window_blocks", "quota_percent_milestones",
                      "quota_threshold_events", "quota_alert_arming",
                      "quota_projection_state"):
            conn.execute(f"DROP TABLE {table}")
        _seed_stats(conn)
    _open_defers()
    _store().resolve_stats_epoch_mismatch().close()
    with _raw_stats() as conn:
        assert _unique_keys_without_account(conn) == []


@pytest.mark.parametrize("loss", ["cut", "gone"])
def test_a_converted_store_without_its_export_is_left_alone(
        old, capsys, loss):
    """A rebuild can only bring back what the journal holds. When the export
    is missing, stats.db has the only copy of the history, so neither an open
    nor `db rebuild` may replace it."""
    core = _core()
    _seed_old()
    _convert_as_v1_130()
    bootstrap, = core.JOURNAL_DIR.glob("bootstrap-*.jsonl")
    if loss == "gone":
        bootstrap.unlink()
    else:
        lines = bootstrap.read_bytes().splitlines(keepends=True)
        bootstrap.write_bytes(b"".join(
            line for line in lines if b'"b:percent_milestones:1"' not in line))
    with _raw_stats() as conn:
        before = _old_facts(conn)[1]
    core.open_db().close()
    capsys.readouterr()
    assert _db_rebuild(old) == 3
    assert "the journal does not have" in capsys.readouterr().err
    assert _version() == core.STATS_INDEX_EPOCH
    with _raw_stats() as conn:
        assert _old_facts(conn)[1] == before


def test_a_milestone_behind_a_credit_keeps_its_cost_and_alert(old):
    """Old releases deleted the readings before a credit. The milestones that
    name one were dropped by the rebuild, with their cost and the time of
    their alert, which could then fire again. A record that is not from the
    export has no such excuse and stays an error."""
    jr = _jr()
    _seed_old()
    with _raw_stats() as conn:
        conn.execute("UPDATE percent_milestones SET alerted_at = "
                     "'2026-01-04T09:00:01Z'")
        conn.execute("DELETE FROM weekly_usage_snapshots WHERE id = 1")
    _open_defers()
    conn = _store().resolve_stats_epoch_mismatch()
    try:
        row = conn.execute(
            "SELECT percent_threshold, cumulative_cost_usd, alerted_at, "
            "usage_snapshot_id FROM percent_milestones").fetchone()
        assert row is not None and tuple(row) == (
            40, 12.5, "2026-01-04T09:00:01Z", 0)
        with pytest.raises(jr.UnresolvedFoldReference):
            jr._resolve_fold_ref(
                conn, {"id": "pm:unattributed:2026-01-01:0:40"},
                "usage_snapshot_id", "weekly_usage_snapshots",
                "b:weekly_usage_snapshots:1")
    finally:
        conn.close()


def test_an_empty_old_store_takes_its_first_reading(old):
    """An installation that never recorded anything has nothing to rebuild
    from. It must open, and its first reading must not fail for good."""
    core, jr = _core(), _jr()
    core.open_db().close()
    core.open_db().close()
    jr.append_record(_claude_reading(12.0))
    with pytest.raises(_db().StatsEpochRebuildDeferred):
        jr.run_stats_ingest(mode="authoritative")
    _store().resolve_stats_epoch_mismatch().close()
    with _raw_stats() as conn:
        assert [r[0] for r in conn.execute(
            "SELECT weekly_percent FROM weekly_usage_snapshots")] == [12.0]


def test_a_busy_cache_stops_the_conversion(old, monkeypatch):
    """A cache.db that another process had locked was exported as "no Codex
    readings", and the saved ones were lost with the next rebuild."""
    core, jr = _core(), _jr()
    _seed_old()
    _seed_quota(core)
    export = jr._export_quota_obs
    no_wait = types.SimpleNamespace(**vars(sqlite3))
    no_wait.connect = lambda *a, **kw: sqlite3.connect(*a, timeout=0, **kw)

    def busy():
        with pytest.MonkeyPatch.context() as m, contextlib.closing(
                sqlite3.connect(core.CACHE_DB_PATH)) as writer:
            writer.execute("BEGIN EXCLUSIVE")
            m.setattr(jr, "sqlite3", no_wait)
            return export()
    monkeypatch.setattr(jr, "_export_quota_obs", busy)
    with pytest.raises(sqlite3.OperationalError):
        core.open_db()
    assert _version() == core.LEGACY_STATS_HEAD
    monkeypatch.setattr(jr, "_export_quota_obs", export)
    _open_defers()
    bootstrap, = core.JOURNAL_DIR.glob("bootstrap-*.jsonl")
    assert b'"b:quota_window_snapshots:1"' in bootstrap.read_bytes()


def test_the_codex_readings_of_an_older_cache_are_exported(old):
    """cache.db had no `observed_model` before v1.79. Its readings were then
    left out of the export without a word."""
    core = _core()
    with contextlib.closing(sqlite3.connect(core.CACHE_DB_PATH)) as cache:
        cache.execute(
            "CREATE TABLE quota_window_snapshots (id INTEGER PRIMARY KEY, "
            "source TEXT, source_root_key TEXT, source_path TEXT, "
            "line_offset INTEGER, captured_at_utc TEXT, observed_slot TEXT, "
            "logical_limit_key TEXT, limit_id TEXT, limit_name TEXT, "
            "window_minutes INTEGER, used_percent REAL, resets_at_utc TEXT, "
            "plan_type TEXT, individual_limit_json TEXT, reached_type TEXT)")
        cache.execute(
            "INSERT INTO quota_window_snapshots (source, source_root_key, "
            "source_path, line_offset, captured_at_utc, observed_slot, "
            "logical_limit_key, window_minutes, used_percent, resets_at_utc) "
            "VALUES ('codex', 'root-a', '/x/r.jsonl', 10, "
            "'2026-01-04T09:00:00Z', 'primary', '5h', 300, 42.0, "
            "'2026-01-04T14:00:00Z')")
        cache.commit()
    record, = _jr()._export_quota_obs()
    assert record["payload"]["used_percent"] == 42.0
    assert record["payload"]["observed_model"] is None


@pytest.mark.parametrize("converted", [False, True],
                         ids=["conversion", "marking"])
def test_a_second_opener_behind_the_first_defers(old, monkeypatch, converted):
    """Two commands start after the update. The second waits for the first
    one's lock and then finds its mark; it must wait for the rebuild as well,
    and not report that the store comes from a newer version."""
    store = _store()
    _seed_old()
    if converted:
        _convert_as_v1_130()
    guard = store.stats_open_time_guard

    @contextlib.contextmanager
    def behind_the_first(**kw):
        monkeypatch.setattr(store, "stats_open_time_guard", guard)
        _open_defers()
        with guard(**kw):
            yield
    monkeypatch.setattr(store, "stats_open_time_guard", behind_the_first)
    _open_defers()
    assert _version() < 1001


@pytest.mark.parametrize("converted", [False, True],
                         ids=["version-13", "converted-by-v1.130"])
def test_an_opener_that_holds_the_maintenance_lock(old, converted):
    """`record-usage` opens a version 13 store under the maintenance lock. It
    must not stamp it as current either. A converted store is opened before
    that lock, so there the open changes nothing."""
    core = _core()
    _seed_old()
    if converted:
        _convert_as_v1_130()
    with _store().stats_open_time_guard():
        if converted:
            core.open_db().close()
        else:
            _open_defers()
    assert (_version() == core.STATS_INDEX_EPOCH) is converted


def test_a_rebuild_waits_until_the_old_costs_have_their_account(old, capsys):
    """While the cache upgrade that gives the old costs to their account has
    not run, a rebuild would store the readings it catches up on at $0.00 for
    good. It stops instead, and says what to run."""
    core, db = _core(), _db()
    _seed_old()
    _open_defers()
    _seed_quota(core)
    with contextlib.closing(sqlite3.connect(core.CACHE_DB_PATH)) as cache:
        cache.execute("DELETE FROM schema_migrations WHERE name = "
                      "'029_backfill_claude_account'")
        cache.commit()
    with pytest.MonkeyPatch.context() as m:
        import _cctally_quota
        m.setattr(_cctally_quota, "admit_codex_quota_store", lambda: None)
        assert _db_rebuild(old) == 3
        assert "cctally cache-sync" in capsys.readouterr().err
        assert _store()._stats_epoch_rebuild_body() == "error"
    assert _version() < 1001
    assert db.claude_account_backfill_pending()
