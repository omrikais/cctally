"""Durable Codex quota projection, recovery, and cost-correlation tests."""
from __future__ import annotations

import datetime as dt
import fcntl
import importlib
import json
import math
from pathlib import Path
import shutil
import sqlite3
import sys

import pytest

from conftest import load_script, redirect_paths


UTC = dt.timezone.utc
RESET = "2026-07-15T15:00:00+00:00"
CODEX_S1_FIXTURE = (
    Path(__file__).resolve().parent
    / "fixtures"
    / "codex-parity"
    / "v1"
    / "rollouts"
    / "modern-full.jsonl"
)


def _iso(hour: int, minute: int = 0) -> str:
    return dt.datetime(2026, 7, 15, hour, minute, tzinfo=UTC).isoformat()


def _load(tmp_path, monkeypatch):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    quota = importlib.import_module("_cctally_quota")
    return ns, quota


def _seed_quota(
    ns,
    *,
    root_key: str,
    source_path: str,
    observations: list[tuple[str, int, float]],
    logical_limit_key: str = "limit-primary",
    observed_slot: str = "primary",
    window_minutes: int = 300,
):
    conn = ns["open_cache_db"]()
    try:
        conn.execute(
            """INSERT INTO codex_source_roots
               (source_root_key, canonical_root_path, first_seen_utc, last_seen_utc)
               VALUES (?, ?, ?, ?)
               ON CONFLICT(source_root_key) DO UPDATE SET
                 canonical_root_path=excluded.canonical_root_path,
                 last_seen_utc=excluded.last_seen_utc""",
            (root_key, f"/codex/{root_key}", _iso(10), _iso(10)),
        )
        conn.executemany(
            """INSERT INTO quota_window_snapshots
               (source, source_root_key, source_path, line_offset,
                captured_at_utc, observed_slot, logical_limit_key, limit_id,
                limit_name, window_minutes, used_percent, resets_at_utc,
                plan_type, individual_limit_json, reached_type)
               VALUES ('codex', ?, ?, ?, ?, ?, ?, 'native-primary', 'Primary',
                       ?, ?, ?, 'pro', NULL, NULL)""",
            [
                (
                    root_key, source_path, offset, captured_at, observed_slot,
                    logical_limit_key, window_minutes, used_percent, RESET,
                )
                for captured_at, offset, used_percent in observations
            ],
        )
        # Every real Codex ingest that writes quota_window_snapshots bumps the
        # physical mutation sequence in the same commit (_write_codex_file_batch);
        # mirror that here so the reconcile short-circuit (#313) sees a faithful
        # physical-state change rather than an out-of-band row insert.
        conn.execute(
            "INSERT INTO cache_meta(key, value) VALUES "
            "('codex_physical_mutation_seq', '1') "
            "ON CONFLICT(key) DO UPDATE SET value=CAST(value AS INTEGER) + 1"
        )
        conn.commit()
    finally:
        conn.close()


def _bump_physical_seq(ns):
    """Simulate a real committed Codex prune advancing the physical sequence."""
    conn = ns["open_cache_db"]()
    try:
        conn.execute(
            "INSERT INTO cache_meta(key, value) VALUES "
            "('codex_physical_mutation_seq', '1') "
            "ON CONFLICT(key) DO UPDATE SET value=CAST(value AS INTEGER) + 1"
        )
        conn.commit()
    finally:
        conn.close()


def _projection_rows(ns, table: str):
    conn = ns["open_db"]()
    try:
        order = "source_root_key" if table == "quota_projection_state" else "id"
        return conn.execute(f"SELECT * FROM {table} ORDER BY {order}").fetchall()
    finally:
        conn.close()


@pytest.mark.parametrize("names", [
    (None, "GPT-5.3-Codex-Spark"), ("GPT-5.3-Codex-Spark", None)])
def test_1074_a_block_stores_the_name_its_latest_reading_carries(
    tmp_path, monkeypatch, names,
):
    """Detects one 5-hour window classified two ways: the stored block kept
    the first reading's label while the quota summary reads the latest one,
    so a pool named late was account usage in every stored-row reader."""
    import _fixture_builders
    import _lib_jsonl

    ns, _quota = _load(tmp_path, monkeypatch)
    conn = ns["open_cache_db"]()
    try:
        _fixture_builders.seed_codex_source_root(
            conn, source_root_key="root-a", canonical_root_path="/codex/root-a")
        for offset, name in enumerate(names):
            _fixture_builders.seed_codex_quota_snapshot(
                conn, source_root_key="root-a", source_path="/codex/root-a/r",
                line_offset=offset, captured_at_utc=_iso(11, offset),
                logical_limit_key=_lib_jsonl._codex_logical_limit_key(
                    "root-a", "codex_bengalfox", "primary", 300),
                limit_id="codex_bengalfox", limit_name=name,
                window_minutes=300, used_percent=36.0, resets_at_utc=RESET)
        _fixture_builders.bump_codex_physical_mutation_seq(conn)
        conn.commit()
    finally:
        conn.close()
    ns["reconcile_codex_quota_projection"](
        now=dt.datetime(2026, 7, 15, 12, tzinfo=UTC))
    stats = ns["open_db"]()
    try:
        stored = stats.execute(
            "SELECT limit_name, current_percent FROM quota_window_blocks"
        ).fetchall()
    finally:
        stats.close()
    assert [tuple(row) for row in stored] == [(names[-1], 36.0)]


def _stage_real_s1_codex_root(tmp_path, monkeypatch):
    provider_root = tmp_path / "fake-codex-home"
    rollout = provider_root / "sessions" / "2026" / "07" / "15" / "rollout-s1.jsonl"
    rollout.parent.mkdir(parents=True)
    shutil.copyfile(CODEX_S1_FIXTURE, rollout)
    monkeypatch.setenv("CODEX_HOME", str(provider_root))
    return provider_root


def test_legacy_spark_quota_rows_are_reinterpreted_as_a_separate_pool(
    tmp_path, monkeypatch,
):
    """#373: a Spark window must never be filed as account weekly quota.

    The evidence path changed with public #5. The loader used to COALESCE a
    NULL ``observed_model`` onto the nearest preceding
    ``codex_session_entries.model`` at read time; that made an accounting row
    able to change a window's interpretation with no quota-row mutation for the
    change ledger to observe, so the fallback was removed and cache migration
    039 materializes exactly what it resolved. The #373 guarantee is unchanged
    and is asserted here end-to-end through the new mechanism.
    """
    ns, quota = _load(tmp_path, monkeypatch)
    db = importlib.import_module("_cctally_db")
    root_key = "root-a"
    source_path = "/codex/root-a/spark.jsonl"
    legacy_key = json.dumps({
        "limitId": "codex",
        "observedSlot": "primary",
        "source": "codex",
        "sourceRootKey": root_key,
        "windowMinutes": 10_080,
    }, sort_keys=True, separators=(",", ":"))
    _seed_quota(
        ns,
        root_key=root_key,
        source_path=source_path,
        observations=[(_iso(10), 40, 1.0)],
        logical_limit_key=legacy_key,
        window_minutes=10_080,
    )
    cache = ns["open_cache_db"]()
    try:
        cache.execute(
            """INSERT INTO codex_session_entries
               (source_path, line_offset, timestamp_utc, session_id, model,
                source_root_key)
               VALUES (?, 9, ?, 'spark-session', 'gpt-5.3-codex-spark', ?)""",
            (source_path, _iso(9), root_key),
        )
        cache.commit()
        backfill = next(
            migration.handler for migration in db._CACHE_MIGRATIONS
            if migration.name == "039_codex_quota_observed_model_backfill"
        )
        backfill(cache)
        stamped = cache.execute(
            "SELECT observed_model FROM quota_window_snapshots "
            "WHERE source_path=?", (source_path,),
        ).fetchone()[0]
    finally:
        cache.close()

    assert stamped == "gpt-5.3-codex-spark"

    observations = quota.load_codex_quota_observations(
        source_root_keys=(root_key,),
    )

    assert len(observations) == 1
    decoded = json.loads(observations[0].identity.logical_limit_key)
    assert decoded["modelPool"] == "gpt-5.3-codex-spark"


def test_quota_only_legacy_cache_preserves_opaque_limit_identity(
    tmp_path, monkeypatch,
):
    ns, quota = _load(tmp_path, monkeypatch)
    _seed_quota(
        ns,
        root_key="root-a",
        source_path="/codex/root-a/legacy.jsonl",
        observations=[(_iso(10), 40, 1.0)],
        logical_limit_key="opaque-primary",
        window_minutes=10_080,
    )
    cache = ns["open_cache_db"]()
    try:
        cache.execute("DROP TABLE codex_conversation_events")
        cache.execute("DROP TABLE codex_session_entries")
        cache.execute(
            "CREATE TABLE codex_session_entries "
            "(id INTEGER PRIMARY KEY, timestamp_utc TEXT NOT NULL, model TEXT)"
        )
        cache.commit()
        observations = quota.load_codex_quota_observations(cache_conn=cache)
    finally:
        cache.close()

    assert len(observations) == 1
    assert observations[0].identity.logical_limit_key == "opaque-primary"


def test_reconciliation_materializes_root_qualified_blocks_milestones_and_state(
    tmp_path, monkeypatch
):
    ns, quota = _load(tmp_path, monkeypatch)
    _seed_quota(
        ns,
        root_key="root-a",
        source_path="/codex/root-a/rollout.jsonl",
        observations=[(_iso(10), 10, 10.2), (_iso(11), 20, 13.1)],
    )
    _seed_quota(
        ns,
        root_key="root-b",
        source_path="/codex/root-b/rollout.jsonl",
        observations=[(_iso(10), 10, 20.0), (_iso(11), 20, 21.0)],
    )

    result = quota.reconcile_codex_quota_projection(
        source_root_keys={"root-a", "root-b"}, now=dt.datetime(2026, 7, 15, 12, tzinfo=UTC)
    )

    assert result.blocks_upserted == 2
    blocks = _projection_rows(ns, "quota_window_blocks")
    assert [(row["source_root_key"], row["first_percent"], row["current_percent"])
            for row in blocks] == [("root-a", 10.2, 13.1), ("root-b", 20.0, 21.0)]
    milestones = _projection_rows(ns, "quota_percent_milestones")
    assert [(row["source_root_key"], row["percent_threshold"])
            for row in milestones] == [
                ("root-a", 11), ("root-a", 12), ("root-a", 13), ("root-b", 21),
            ]
    states = _projection_rows(ns, "quota_projection_state")
    assert [row["source_root_key"] for row in states] == ["root-a", "root-b"]
    assert all(len(row["generation"]) >= 32 for row in states)
    assert all(len(row["physical_signature"]) == 64 for row in states)


def test_partial_physical_window_is_skipped_without_hiding_valid_root(
    tmp_path, monkeypatch
):
    ns, quota = _load(tmp_path, monkeypatch)
    _seed_quota(
        ns,
        root_key="root-valid",
        source_path="/codex/root-valid/rollout.jsonl",
        observations=[(_iso(10), 10, 10.0)],
    )
    _seed_quota(
        ns,
        root_key="root-partial",
        source_path="/codex/root-partial/rollout.jsonl",
        observations=[],
    )
    cache = ns["open_cache_db"]()
    try:
        cache.execute(
            """INSERT INTO quota_window_snapshots
               (source, source_root_key, source_path, line_offset,
                captured_at_utc, observed_slot, logical_limit_key, limit_id,
                limit_name, window_minutes, used_percent, resets_at_utc)
               VALUES ('codex', 'root-partial', '/codex/root-partial/rollout.jsonl', 10,
                       ?, NULL, 'limit-primary', 'native-primary', 'Primary', 300, 10, ?)""",
            (_iso(10), RESET),
        )
        cache.commit()
    finally:
        cache.close()

    observations = quota.load_codex_quota_observations()

    assert [(item.identity.source_root_key, item.identity.observed_slot) for item in observations] == [
        ("root-valid", "primary"),
    ]


def test_codex_sync_reconciles_only_after_releasing_its_cache_lock(
    tmp_path, monkeypatch
):
    ns, quota = _load(tmp_path, monkeypatch)
    # Stage a real ingest so the sync advances the physical mutation sequence;
    # the F4 trigger gate only reconciles when the sequence changed (#313).
    _stage_real_s1_codex_root(tmp_path, monkeypatch)
    observed: list[bool] = []

    def reconcile_after_unlock():
        with open(ns["_cctally_core"].CACHE_LOCK_CODEX_PATH, "w") as lock_fh:
            fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            observed.append(True)
            fcntl.flock(lock_fh, fcntl.LOCK_UN)

    monkeypatch.setattr(quota, "reconcile_codex_quota_projection", reconcile_after_unlock)
    cache = ns["open_cache_db"]()
    try:
        result = ns["sync_codex_cache"](cache)
    finally:
        cache.close()

    assert result.lock_contended is False
    assert observed == [True]


def test_back_to_back_codex_sync_second_run_is_a_noop(tmp_path, monkeypatch):
    """Integration (#313 P1): first sync reconciles fully; the second, with no
    fresh codex data, neither loads observations nor mutates the projection."""
    ns, quota = _load(tmp_path, monkeypatch)
    _stage_real_s1_codex_root(tmp_path, monkeypatch)

    cache = ns["open_cache_db"]()
    try:
        ns["sync_codex_cache"](cache)
    finally:
        cache.close()
    projection_after_first = [
        tuple(r) for r in _projection_rows(ns, "quota_projection_state")
    ]
    assert projection_after_first, "first sync must materialize the projection"

    loader_calls = _spy_loader(quota, monkeypatch)
    cache = ns["open_cache_db"]()
    try:
        result = ns["sync_codex_cache"](cache)
    finally:
        cache.close()
    projection_after_second = [
        tuple(r) for r in _projection_rows(ns, "quota_projection_state")
    ]

    assert result.rows_changed == 0
    assert loader_calls == [], "second (unchanged) sync must not load observations"
    assert projection_after_second == projection_after_first, (
        "second sync must leave the stats projection byte-identical"
    )


def test_noop_codex_sync_does_not_reconcile(tmp_path, monkeypatch):
    """F4: a pure no-op sync (sequence unchanged) must skip even the O(1) call."""
    ns, quota = _load(tmp_path, monkeypatch)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "empty-codex-home"))
    calls: list[int] = []
    monkeypatch.setattr(
        quota, "reconcile_codex_quota_projection", lambda *a, **k: calls.append(1)
    )
    cache = ns["open_cache_db"]()
    try:
        result = ns["sync_codex_cache"](cache)
    finally:
        cache.close()

    assert result.lock_contended is False
    assert calls == [], "a pure no-op codex sync must not run the reconcile"


def test_quota_only_codex_delta_triggers_reconcile(tmp_path, monkeypatch):
    """F4: a quota-only batch has rows_changed==0 yet advances the sequence, so
    gating on rows_changed would wrongly skip it — the seq-advanced gate fires."""
    ns, quota = _load(tmp_path, monkeypatch)
    # Build a rollout whose token_count event carries rate_limits but NO
    # last_token_usage: a quota row + events, ZERO accounting rows.
    lines = [
        l.strip() for l in CODEX_S1_FIXTURE.with_name("modern-partial-quota.jsonl")
        .read_text().splitlines() if l.strip()
    ]
    import json as _json
    session_meta = lines[0]
    token_count = _json.loads(lines[1])
    del token_count["payload"]["info"]["last_token_usage"]
    provider_root = tmp_path / "quota-only-home"
    rollout = provider_root / "sessions" / "2026" / "07" / "15" / "rollout-quota.jsonl"
    rollout.parent.mkdir(parents=True)
    rollout.write_text(session_meta + "\n" + _json.dumps(token_count) + "\n")
    monkeypatch.setenv("CODEX_HOME", str(provider_root))

    calls: list[int] = []
    monkeypatch.setattr(
        quota, "reconcile_codex_quota_projection", lambda *a, **k: calls.append(1)
    )
    cache = ns["open_cache_db"]()
    try:
        result = ns["sync_codex_cache"](cache)
        codex_quota = cache.execute(
            "SELECT COUNT(*) FROM quota_window_snapshots WHERE source='codex'"
        ).fetchone()[0]
        accounting = cache.execute(
            "SELECT COUNT(*) FROM codex_session_entries"
        ).fetchone()[0]
    finally:
        cache.close()

    assert result.rows_changed == 0, "quota-only batch must not add accounting rows"
    assert codex_quota >= 1, "quota-only batch must persist a quota observation"
    assert accounting == 0
    assert calls == [1], "quota-only delta (seq advanced) must trigger the reconcile"


def test_noop_codex_sync_reconciles_when_stats_projection_wiped(tmp_path, monkeypatch):
    """#313 P1 review (F4/F1): sync_codex_cache's reconcile-trigger gate must
    skip iff reconcile itself would short-circuit. reconcile's short-circuit
    additionally requires the STATS-side quota_projection_state to still match
    the cache certificate (F1). So the gate must ALSO verify the stats-side
    signatures — otherwise, when the cache certificate is intact at the current
    sequence but stats.db's projection was wiped/recovered (this user has a
    documented stats.db corruption history) and no Codex physical change
    occurred, the gate would set project_after_unlock=False and never repair the
    wiped projection, leaving the dashboard's Codex source 'unavailable'.

    A pure no-op sync must therefore STILL fire the reconcile when the stats
    projection is gone even though the cache cert alone looks current."""
    ns, quota = _load(tmp_path, monkeypatch)
    _stage_real_s1_codex_root(tmp_path, monkeypatch)

    # First sync with the REAL reconcile: stamps the cache certificate AND the
    # stats-side quota_projection_state.
    cache = ns["open_cache_db"]()
    try:
        ns["sync_codex_cache"](cache)
    finally:
        cache.close()
    assert _projection_rows(ns, "quota_projection_state"), (
        "first sync must materialize the stats projection"
    )

    # Baseline (guards against over-firing): a second no-op sync with the cache
    # cert current AND the stats projection matching must NOT reconcile.
    calls: list[int] = []
    monkeypatch.setattr(
        quota, "reconcile_codex_quota_projection", lambda *a, **k: calls.append(1)
    )
    cache = ns["open_cache_db"]()
    try:
        ns["sync_codex_cache"](cache)
    finally:
        cache.close()
    assert calls == [], (
        "a no-op sync with a current cache cert AND matching stats projection "
        "must skip the reconcile"
    )

    # Wipe ONLY the stats-side projection; the cache certificate stays intact at
    # the current sequence and no Codex physical change occurs.
    stats = ns["open_db"]()
    try:
        stats.execute("DELETE FROM quota_projection_state")
        stats.commit()
    finally:
        stats.close()

    # Third no-op sync: cache cert still current, but the stats projection is
    # gone → the gate must fire the reconcile so the wiped projection self-heals.
    calls.clear()
    cache = ns["open_cache_db"]()
    try:
        ns["sync_codex_cache"](cache)
    finally:
        cache.close()
    assert calls == [1], (
        "a wiped stats projection (cache cert intact, no physical change) must "
        "force the reconcile from a no-op sync — the gate's skip-condition must "
        "match reconcile's own short-circuit-condition (F1)"
    )


def test_reconciliation_rolls_back_before_stats_commit_then_heals_orphans_and_reappearance(
    tmp_path, monkeypatch
):
    ns, quota = _load(tmp_path, monkeypatch)
    _seed_quota(
        ns,
        root_key="root-a",
        source_path="/codex/root-a/rollout.jsonl",
        observations=[(_iso(10), 10, 10.0), (_iso(11), 20, 12.0)],
    )
    quota.reconcile_codex_quota_projection(
        source_root_keys={"root-a"}, now=dt.datetime(2026, 7, 15, 12, tzinfo=UTC)
    )

    # Simulate a committed cache prune.  A projection failure must leave the
    # preceding complete stats generation visible; retry then marks rows orphaned.
    cache = ns["open_cache_db"]()
    try:
        cache.execute("DELETE FROM quota_window_snapshots WHERE source_root_key='root-a'")
        cache.commit()
    finally:
        cache.close()
    _bump_physical_seq(ns)  # a real committed prune advances the sequence (#313)

    with pytest.raises(RuntimeError, match="before commit"):
        quota.reconcile_codex_quota_projection(
            source_root_keys={"root-a"},
            now=dt.datetime(2026, 7, 15, 12, tzinfo=UTC),
            _before_stats_commit=lambda: (_ for _ in ()).throw(RuntimeError("before commit")),
        )
    assert all(row["orphaned_at"] is None for row in _projection_rows(ns, "quota_window_blocks"))

    quota.reconcile_codex_quota_projection(
        source_root_keys={"root-a"}, now=dt.datetime(2026, 7, 15, 12, tzinfo=UTC)
    )
    assert all(row["orphaned_at"] is not None for row in _projection_rows(ns, "quota_window_blocks"))

    # Same stable physical block reappearing clears the orphan marker instead
    # of duplicating milestones or terminal claims.
    _seed_quota(
        ns,
        root_key="root-a",
        source_path="/codex/root-a/rollout.jsonl",
        observations=[(_iso(10), 10, 10.0), (_iso(11), 20, 12.0)],
    )
    quota.reconcile_codex_quota_projection(
        source_root_keys={"root-a"}, now=dt.datetime(2026, 7, 15, 12, tzinfo=UTC)
    )
    assert len(_projection_rows(ns, "quota_window_blocks")) == 1
    assert len(_projection_rows(ns, "quota_percent_milestones")) == 2
    assert all(row["orphaned_at"] is None for row in _projection_rows(ns, "quota_window_blocks"))


def test_terminal_threshold_rows_survive_rebuild_and_after_commit_interruption(
    tmp_path, monkeypatch
):
    ns, quota = _load(tmp_path, monkeypatch)
    _seed_quota(
        ns,
        root_key="root-a",
        source_path="/codex/root-a/rollout.jsonl",
        observations=[(_iso(10), 10, 95.0)],
    )
    quota.reconcile_codex_quota_projection(
        source_root_keys={"root-a"}, now=dt.datetime(2026, 7, 15, 12, tzinfo=UTC)
    )
    stats = ns["open_db"]()
    try:
        stats.execute(
            """INSERT INTO quota_threshold_events
               (source, source_root_key, logical_limit_key, observed_slot,
                window_minutes, resets_at_utc, threshold, qualifying_kind,
                qualifying_percent, severity, created_at_utc, disposition, alerted_at)
               VALUES ('codex', 'root-a', 'limit-primary', 'primary', 300, ?, 90,
                       'actual', 95, 'warn', ?, 'alerted', ?)""",
            (RESET, _iso(10), _iso(10)),
        )
        stats.commit()
    finally:
        stats.close()

    cache = ns["open_cache_db"]()
    try:
        cache.execute("DELETE FROM quota_window_snapshots WHERE source_root_key='root-a'")
        cache.commit()
    finally:
        cache.close()
    _bump_physical_seq(ns)  # a real committed prune advances the sequence (#313)

    with pytest.raises(RuntimeError, match="after commit"):
        quota.reconcile_codex_quota_projection(
            source_root_keys={"root-a"},
            now=dt.datetime(2026, 7, 15, 12, tzinfo=UTC),
            _after_stats_commit=lambda: (_ for _ in ()).throw(RuntimeError("after commit")),
        )
    orphaned = _projection_rows(ns, "quota_threshold_events")
    assert len(orphaned) == 1
    assert orphaned[0]["orphaned_at"] is not None

    _seed_quota(
        ns,
        root_key="root-a",
        source_path="/codex/root-a/rollout.jsonl",
        observations=[(_iso(10), 10, 95.0)],
    )
    quota.reconcile_codex_quota_projection(
        source_root_keys={"root-a"}, now=dt.datetime(2026, 7, 15, 12, tzinfo=UTC)
    )
    events = _projection_rows(ns, "quota_threshold_events")
    assert len(events) == 1
    assert events[0]["disposition"] == "alerted"
    assert events[0]["orphaned_at"] is None


def test_real_s1_rebuild_recovery_preserves_generation_and_terminal_claims(
    tmp_path, monkeypatch
):
    """Use the real S1 ingest/rebuild path, never a direct cache-row delete."""
    ns, quota = _load(tmp_path, monkeypatch)
    provider_root = _stage_real_s1_codex_root(tmp_path, monkeypatch)
    cache = ns["open_cache_db"]()
    original_reconcile = quota.reconcile_codex_quota_projection
    try:
        ns["sync_codex_cache"](cache, rebuild=True)
        initial_state = _projection_rows(ns, "quota_projection_state")
        assert len(initial_state) == 1
        prior_generation = initial_state[0]["generation"]
        prior_signature = initial_state[0]["physical_signature"]

        def fail_before_stats_commit():
            def raise_before_commit():
                raise RuntimeError("before stats commit")

            return original_reconcile(_before_stats_commit=raise_before_commit)

        monkeypatch.setattr(
            quota, "reconcile_codex_quota_projection", fail_before_stats_commit
        )
        with pytest.raises(RuntimeError, match="before stats commit"):
            ns["sync_codex_cache"](cache, rebuild=True)

        after_pre_failure = _projection_rows(ns, "quota_projection_state")
        assert [
            (row["generation"], row["physical_signature"])
            for row in after_pre_failure
        ] == [(prior_generation, prior_signature)]

        monkeypatch.setattr(
            quota, "reconcile_codex_quota_projection", original_reconcile
        )
        ns["sync_codex_cache"](cache, rebuild=True)
        healed_state = _projection_rows(ns, "quota_projection_state")
        assert len(healed_state) == 1
        assert healed_state[0]["physical_signature"] == prior_signature
        assert healed_state[0]["generation"] != prior_generation

        block = _projection_rows(ns, "quota_window_blocks")[0]
        stats = ns["open_db"]()
        try:
            stats.execute(
                """INSERT INTO quota_threshold_events
                   (source, source_root_key, logical_limit_key, observed_slot,
                    window_minutes, resets_at_utc, threshold, qualifying_kind,
                    qualifying_percent, severity, created_at_utc, disposition, alerted_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    block["source"],
                    block["source_root_key"],
                    block["logical_limit_key"],
                    block["observed_slot"],
                    block["window_minutes"],
                    block["resets_at_utc"],
                    90,
                    "actual",
                    90.0,
                    "warn",
                    "2026-07-15T00:00:00Z",
                    "alerted",
                    "2026-07-15T00:01:00Z",
                ),
            )
            stats.commit()
        finally:
            stats.close()

        # #485: an empty configured root is not deletion evidence. The rebuild
        # refuses before clearing physical rows, so the terminal claim remains
        # current rather than being spuriously orphaned.
        monkeypatch.setenv("CODEX_HOME", str(tmp_path / "no-codex-sessions"))
        refused = ns["sync_codex_cache"](cache, rebuild=True)
        assert refused.prune_refused is True
        preserved_events = _projection_rows(ns, "quota_threshold_events")
        assert len(preserved_events) == 1
        assert preserved_events[0]["disposition"] == "alerted"
        assert preserved_events[0]["orphaned_at"] is None

        def fail_after_stats_commit():
            def raise_after_commit():
                raise RuntimeError("after stats commit")

            return original_reconcile(_after_stats_commit=raise_after_commit)

        monkeypatch.setenv("CODEX_HOME", str(provider_root))
        monkeypatch.setattr(
            quota, "reconcile_codex_quota_projection", fail_after_stats_commit
        )
        with pytest.raises(RuntimeError, match="after stats commit"):
            ns["sync_codex_cache"](cache, rebuild=True)

        retained_events = _projection_rows(ns, "quota_threshold_events")
        assert len(retained_events) == 1
        assert retained_events[0]["disposition"] == "alerted"
        assert retained_events[0]["orphaned_at"] is None

        monkeypatch.setattr(
            quota, "reconcile_codex_quota_projection", original_reconcile
        )
        ns["sync_codex_cache"](cache, rebuild=True)
        final_events = _projection_rows(ns, "quota_threshold_events")
        assert len(final_events) == 1
        assert final_events[0]["disposition"] == "alerted"
        assert final_events[0]["orphaned_at"] is None
    finally:
        cache.close()


def _seed_projection_state(ns, rows: list[tuple[str, str]]):
    """Seed quota_projection_state (source_root_key, physical_signature).

    account_key (#341) is part of the PK; these root-level fixtures land under the
    schema-default ``unattributed`` identity (one account per root), which the
    per-root ``_stats_projection_signatures_match`` collapses back to ``{root: sig}``.
    """
    conn = ns["open_db"]()
    try:
        conn.executemany(
            """INSERT INTO quota_projection_state
               (source_root_key, generation, physical_signature, completed_at_utc)
               VALUES (?, 'gen-x', ?, ?)
               ON CONFLICT(source_root_key, account_key) DO UPDATE SET
                 physical_signature=excluded.physical_signature""",
            [(root, sig, _iso(12)) for root, sig in rows],
        )
        conn.commit()
    finally:
        conn.close()


def _store_certificate(ns, sequence: int, signatures: dict[str, str]):
    conn = ns["open_cache_db"]()
    try:
        import json as _json
        conn.execute(
            "INSERT INTO cache_meta(key, value) VALUES "
            "('codex_quota_projection_certificate', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (_json.dumps({"sequence": sequence, "signatures": signatures}),),
        )
        conn.commit()
    finally:
        conn.close()


def _certificate_present(ns) -> bool:
    conn = ns["open_cache_db"]()
    try:
        return conn.execute(
            "SELECT COUNT(*) FROM cache_meta "
            "WHERE key='codex_quota_projection_certificate'"
        ).fetchone()[0] == 1
    finally:
        conn.close()


def _spy_loader(quota, monkeypatch):
    calls: list[int] = []
    orig = quota.load_codex_quota_observations

    def spy(*a, **k):
        calls.append(1)
        return orig(*a, **k)

    monkeypatch.setattr(quota, "load_codex_quota_observations", spy)
    return calls


def _establish_valid_certificate(ns, quota, now):
    """Run a full reconcile so the certificate + stats projection are current."""
    _seed_quota(
        ns,
        root_key="root-a",
        source_path="/codex/root-a/rollout.jsonl",
        observations=[(_iso(10), 10, 10.0), (_iso(11), 20, 12.0)],
    )
    quota.reconcile_codex_quota_projection(source_root_keys={"root-a"}, now=now)


def test_reconcile_short_circuits_when_physically_unchanged(tmp_path, monkeypatch):
    ns, quota = _load(tmp_path, monkeypatch)
    now = dt.datetime(2026, 7, 15, 12, tzinfo=UTC)
    _establish_valid_certificate(ns, quota, now)

    calls = _spy_loader(quota, monkeypatch)
    result = quota.reconcile_codex_quota_projection(
        source_root_keys={"root-a"}, now=now
    )
    assert calls == [], "observation loader must NOT run on the short-circuit path"
    assert result == quota.QuotaProjectionResult(
        None, 0, 0, 0, 0, 0, 0, status="current")


def test_reconcile_short_circuit_is_a_pure_no_op(tmp_path, monkeypatch):
    """F: a short-circuited call must leave stats.db byte-identical."""
    ns, quota = _load(tmp_path, monkeypatch)
    now = dt.datetime(2026, 7, 15, 12, tzinfo=UTC)
    _establish_valid_certificate(ns, quota, now)

    before = {
        table: _projection_rows(ns, table)
        for table in (
            "quota_window_blocks",
            "quota_percent_milestones",
            "quota_projection_state",
        )
    }
    quota.reconcile_codex_quota_projection(source_root_keys={"root-a"}, now=now)
    after = {
        table: _projection_rows(ns, table)
        for table in (
            "quota_window_blocks",
            "quota_percent_milestones",
            "quota_projection_state",
        )
    }
    for table in before:
        assert [tuple(r) for r in before[table]] == [tuple(r) for r in after[table]], (
            f"short-circuit mutated {table}"
        )


def test_reconcile_runs_full_when_certificate_absent(tmp_path, monkeypatch):
    ns, quota = _load(tmp_path, monkeypatch)
    now = dt.datetime(2026, 7, 15, 12, tzinfo=UTC)
    _establish_valid_certificate(ns, quota, now)
    # Wipe the certificate; the reconcile can no longer prove currency.
    conn = ns["open_cache_db"]()
    try:
        conn.execute(
            "DELETE FROM cache_meta WHERE key='codex_quota_projection_certificate'"
        )
        conn.commit()
    finally:
        conn.close()

    calls = _spy_loader(quota, monkeypatch)
    quota.reconcile_codex_quota_projection(source_root_keys={"root-a"}, now=now)
    assert calls != [], "absent certificate must force a full reconcile"


def test_reconcile_runs_full_when_interpretation_version_is_stale(
    tmp_path, monkeypatch,
):
    ns, quota = _load(tmp_path, monkeypatch)
    now = dt.datetime(2026, 7, 15, 12, tzinfo=UTC)
    _establish_valid_certificate(ns, quota, now)
    conn = ns["open_cache_db"]()
    try:
        row = conn.execute(
            "SELECT value FROM cache_meta "
            "WHERE key='codex_quota_projection_certificate'"
        ).fetchone()
        payload = json.loads(row[0])
        payload["interpretationVersion"] = 1
        conn.execute(
            "UPDATE cache_meta SET value=? "
            "WHERE key='codex_quota_projection_certificate'",
            (json.dumps(payload),),
        )
        conn.commit()
    finally:
        conn.close()

    calls = _spy_loader(quota, monkeypatch)
    quota.reconcile_codex_quota_projection(source_root_keys={"root-a"}, now=now)

    assert calls != [], "stale interpretation must force a full reconcile"


def test_reconcile_runs_full_when_sequence_advanced(tmp_path, monkeypatch):
    ns, quota = _load(tmp_path, monkeypatch)
    cache_mod = importlib.import_module("_cctally_cache")
    now = dt.datetime(2026, 7, 15, 12, tzinfo=UTC)
    _establish_valid_certificate(ns, quota, now)
    # Advance the physical sequence past the stamped certificate sequence.
    conn = ns["open_cache_db"]()
    try:
        cache_mod._bump_codex_physical_mutation_seq(conn)
        conn.commit()
    finally:
        conn.close()

    calls = _spy_loader(quota, monkeypatch)
    quota.reconcile_codex_quota_projection(source_root_keys={"root-a"}, now=now)
    assert calls != [], "advanced sequence must force a full reconcile"


def test_reconcile_runs_full_when_stats_projection_wiped(tmp_path, monkeypatch):
    """F1: a valid cache certificate does NOT prove stats.db still holds the
    projection; a wiped/recovered stats.db must force a full reconcile."""
    ns, quota = _load(tmp_path, monkeypatch)
    now = dt.datetime(2026, 7, 15, 12, tzinfo=UTC)
    _establish_valid_certificate(ns, quota, now)
    # Cache certificate intact, but stats.db projection wiped.
    stats = ns["open_db"]()
    try:
        stats.execute("DELETE FROM quota_projection_state")
        stats.commit()
    finally:
        stats.close()

    calls = _spy_loader(quota, monkeypatch)
    quota.reconcile_codex_quota_projection(source_root_keys={"root-a"}, now=now)
    assert calls != [], "wiped stats projection must force a full reconcile (F1)"


def test_reconcile_runs_full_when_alert_eligible_non_empty(tmp_path, monkeypatch):
    ns, quota = _load(tmp_path, monkeypatch)
    now = dt.datetime(2026, 7, 15, 12, tzinfo=UTC)
    _establish_valid_certificate(ns, quota, now)

    calls = _spy_loader(quota, monkeypatch)
    quota.reconcile_codex_quota_projection(
        source_root_keys={"root-a"},
        alert_eligible_root_keys={"root-a"},
        now=now,
    )
    assert calls != [], "alert-eligible roots must keep the full time-based path"


def test_clear_codex_derived_rows_invalidates_certificate(tmp_path, monkeypatch):
    """F3: the rebuild clear helper must not leave a stale-valid certificate."""
    ns, _quota = _load(tmp_path, monkeypatch)
    cache = importlib.import_module("_cctally_cache")
    _store_certificate(ns, 3, {"root-a": "a" * 64})
    assert _certificate_present(ns) is True
    conn = ns["open_cache_db"]()
    try:
        cache._clear_codex_derived_rows(conn)
        conn.commit()
    finally:
        conn.close()
    assert _certificate_present(ns) is False


def test_stats_projection_signatures_match_all_roots(tmp_path, monkeypatch):
    ns, quota = _load(tmp_path, monkeypatch)
    sig_a = "a" * 64
    sig_b = "b" * 64
    _seed_projection_state(ns, [("root-a", sig_a), ("root-b", sig_b)])
    stats = ns["open_db"]()
    try:
        assert quota._stats_projection_signatures_match(
            stats, {"root-a", "root-b"}, {"root-a": sig_a, "root-b": sig_b}
        ) is True
    finally:
        stats.close()


def test_stats_projection_signatures_missing_root_is_false(tmp_path, monkeypatch):
    ns, quota = _load(tmp_path, monkeypatch)
    sig_a = "a" * 64
    sig_b = "b" * 64
    _seed_projection_state(ns, [("root-a", sig_a)])
    stats = ns["open_db"]()
    try:
        assert quota._stats_projection_signatures_match(
            stats, {"root-a", "root-b"}, {"root-a": sig_a, "root-b": sig_b}
        ) is False
    finally:
        stats.close()


def test_stats_projection_signatures_mismatch_is_false(tmp_path, monkeypatch):
    ns, quota = _load(tmp_path, monkeypatch)
    sig_a = "a" * 64
    _seed_projection_state(ns, [("root-a", "c" * 64)])
    stats = ns["open_db"]()
    try:
        assert quota._stats_projection_signatures_match(
            stats, {"root-a"}, {"root-a": sig_a}
        ) is False
    finally:
        stats.close()


def test_stats_projection_signatures_wiped_stats_is_false(tmp_path, monkeypatch):
    ns, quota = _load(tmp_path, monkeypatch)
    # Empty quota_projection_state (simulates a wiped/recovered stats.db) with
    # a non-empty active-root set must fail the coherence check.
    stats = ns["open_db"]()
    try:
        assert quota._stats_projection_signatures_match(
            stats, {"root-a"}, {"root-a": "a" * 64}
        ) is False
    finally:
        stats.close()


def test_breakdown_correlates_root_qualified_physical_tuples_and_reprices_at_read_time(
    tmp_path, monkeypatch
):
    ns, quota = _load(tmp_path, monkeypatch)
    _seed_quota(
        ns,
        root_key="root-a",
        source_path="/codex/root-a/rollout.jsonl",
        observations=[(_iso(10), 10, 10.0), (_iso(10), 20, 12.0)],
    )
    _seed_quota(
        ns,
        root_key="root-b",
        source_path="/codex/root-b/rollout.jsonl",
        observations=[(_iso(10), 10, 10.0), (_iso(10), 20, 12.0)],
    )
    cache = ns["open_cache_db"]()
    try:
        cache.executemany(
            """INSERT INTO codex_session_entries
               (source_path, line_offset, timestamp_utc, session_id, model,
                input_tokens, cached_input_tokens, output_tokens,
                reasoning_output_tokens, total_tokens, source_root_key)
               VALUES (?, ?, ?, 'session', 'gpt-5', 1000, 0, 100, 0, 1100, ?)""",
            [
                ("/codex/root-a/rollout.jsonl", 15, _iso(10), "root-a"),
                ("/codex/root-a/rollout.jsonl", 20, _iso(10), "root-a"),
                ("/codex/root-b/rollout.jsonl", 15, _iso(10), "root-b"),
            ],
        )
        cache.execute("UPDATE codex_session_entries SET service_tier='fast' WHERE line_offset=15")
        cache.commit()
    finally:
        cache.close()
    quota.reconcile_codex_quota_projection(
        source_root_keys={"root-a", "root-b"}, now=dt.datetime(2026, 7, 15, 12, tzinfo=UTC)
    )

    identity = quota.QuotaWindowIdentity(
        source="codex", source_root_key="root-a", logical_limit_key="limit-primary",
        observed_slot="primary", window_minutes=300,
    )
    monkeypatch.setattr(
        quota,
        "load_codex_quota_observations",
        lambda **_kwargs: pytest.fail(
            "breakdown must use indexed cache rows, not deserialize quota history"
        ),
    )
    standard = quota.codex_quota_breakdown(identity, RESET, speed="standard")
    fast = quota.codex_quota_breakdown(identity, RESET, speed="fast")
    automatic = quota.codex_quota_breakdown(identity, RESET, speed="auto")

    assert [row.percent for row in standard] == [11, 12]
    assert standard[-1].total_tokens == 2200
    assert standard[-1].cost_usd > 0
    assert fast[-1].cost_usd != standard[-1].cost_usd
    assert automatic[-1].cost_usd == pytest.approx(0.00675)
    cache = ns["open_cache_db"]()
    try:
        cache.execute("INSERT INTO cache_meta VALUES ('codex_service_tier_pending','1')")
        with pytest.raises(ns["CodexHistoryUnavailable"]):
            quota.codex_quota_breakdown(identity, RESET, cache_conn=cache)
        assert quota.codex_quota_breakdown(
            identity, RESET, speed="fast", cache_conn=cache) == fast
    finally:
        cache.close()



#: The distinct-timestamp layout: one entry per crossing for the first three
#: crossings, and the fourth crossing's three entries at three instants.
DISTINCT_TIMESTAMP_ROWS = (
    (11, _iso(10, 10), 1), (21, _iso(11, 10), 2), (31, _iso(12, 10), 3),
    (41, _iso(13, 10), 4), (42, _iso(13, 20), 5), (43, _iso(13, 30), 6))
#: #862 §7.1 / §7.2: the same crossings with equal timestamps on both sides of
#: a crossing tuple. The 13% and 14% observations sit at offsets 13 and 14 of
#: the same rollout, so the physical tuple ``(timestamp, path, offset)``
#: decides: at 13:00 offset 3 belongs to the 13% crossing and offset 41 to the
#: 14% one; at 14:00 offsets 4 and 5 belong to the 14% crossing and offset 44
#: (cost 0.5) to none. The marginals and the fourth crossing's fold order are
#: the distinct layout's, so the expected values are the same.
EQUAL_TIMESTAMP_ROWS = (
    (11, _iso(10, 10), 1), (21, _iso(11, 10), 2), (3, _iso(13), 3),
    (41, _iso(13), 4), (4, _iso(14), 5), (5, _iso(14), 6), (44, _iso(14), 7))


def _seed_rounding_sensitive_crossings(ns, quota, monkeypatch,
                                       window_minutes=300,
                                       rows=DISTINCT_TIMESTAMP_ROWS):
    """Four crossings whose per-entry costs round differently under the
    builtin ``sum`` and float prefix than as exact sums: the first three
    marginals are single entries (0.1, 0.2, 0.3) whose float prefix is
    0.6000000000000001 at the third crossing, and the fourth marginal sums
    (1e16, 1.0, 2**-53), where the builtin sum (left fold or Neumaier)
    answers 1e16 and the exact sum 1.0000000000000002e16."""
    _seed_quota(
        ns, root_key="root-a", source_path="/codex/root-a/rollout.jsonl",
        observations=[(_iso(hour), hour, float(hour))
                      for hour in (10, 11, 12, 13, 14)],
        window_minutes=window_minutes,
    )
    cache = ns["open_cache_db"]()
    try:
        cache.executemany(
            """INSERT INTO codex_session_entries
               (source_path, line_offset, timestamp_utc, session_id, model,
                input_tokens, cached_input_tokens, output_tokens,
                reasoning_output_tokens, total_tokens, source_root_key)
               VALUES ('/codex/root-a/rollout.jsonl', ?, ?, 'session',
                       'gpt-5', ?, 0, 0, 0, ?, 'root-a')""",
            [(offset, stamp, tokens, tokens) for offset, stamp, tokens in rows],
        )
        cache.commit()
    finally:
        cache.close()
    quota.reconcile_codex_quota_projection(
        source_root_keys={"root-a"},
        now=dt.datetime(2026, 7, 15, 14, 30, tzinfo=UTC))
    monkeypatch.setattr(
        sys.modules["cctally"], "_calculate_codex_entry_cost",
        lambda model, input_tokens, *_a, **_k: ROUNDING_COSTS[input_tokens])
    return quota.QuotaWindowIdentity(
        source="codex", source_root_key="root-a",
        logical_limit_key="limit-primary", observed_slot="primary",
        window_minutes=window_minutes,
    )


ROUNDING_COSTS = {1: 0.1, 2: 0.2, 3: 0.3, 4: 1e16, 5: 1.0, 6: 2.0 ** -53,
                  7: 0.5}
TIMESTAMP_LAYOUTS = pytest.mark.parametrize(
    "rows", (DISTINCT_TIMESTAMP_ROWS, EQUAL_TIMESTAMP_ROWS),
    ids=("distinct-timestamps", "equal-timestamps"))
ROUNDING_CROSSINGS = ((0.1,), (0.2,), (0.3,), (1e16, 1.0, 2.0 ** -53))


def _expected_crossings(policy):
    marginals, cumulatives, prior = [], [], 0.0
    for costs in ROUNDING_CROSSINGS:
        marginal = math.fsum(costs) if policy == "exact" else sum(costs)
        marginals.append(marginal)
        prior = (math.fsum(marginals) if policy == "exact"
                 else prior + marginal)
        cumulatives.append(prior)
    return marginals, cumulatives


def test_breakdown_arithmetic_policy_cli_keeps_the_fold_exact_rounds_once(
    tmp_path, monkeypatch
):
    """#862 §4.2 item 1, §5.8: the crossing marginal is a builtin-``sum``
    node and its cumulative a float prefix. ``arithmetic="cli"`` (the
    default every CLI caller keeps) must stay today's bytes; ``"exact"``
    rounds each marginal's exact sum once and makes each cumulative the
    exact prefix over the rounded marginals. Detects: the CLI default
    drifting off its fold (a CLI golden change), or an exact policy that
    still folds (card and detail disagreeing with the exact card), or a
    cumulative accumulated in floats."""
    ns, quota = _load(tmp_path, monkeypatch)
    identity = _seed_rounding_sensitive_crossings(ns, quota, monkeypatch)
    default = quota.codex_quota_breakdown(identity, RESET, speed="standard")
    cli = quota.codex_quota_breakdown(
        identity, RESET, speed="standard", arithmetic="cli")
    exact = quota.codex_quota_breakdown(
        identity, RESET, speed="standard", arithmetic="exact")
    assert default == cli
    assert [row.percent for row in cli] == [11, 12, 13, 14]
    for rows, policy in ((cli, "cli"), (exact, "exact")):
        marginals, cumulatives = _expected_crossings(policy)
        assert [row.marginal_cost_usd for row in rows] == marginals, policy
        assert [row.cost_usd for row in rows] == cumulatives, policy
    assert cli[2].cost_usd != exact[2].cost_usd, (
        "non-vacuity: the float prefix is rounding-sensitive")
    assert cli[3].marginal_cost_usd != exact[3].marginal_cost_usd, (
        "non-vacuity: the builtin sum is rounding-sensitive")
    # Tokens are integer sums under both policies.
    assert [row.total_tokens for row in exact] == [
        row.total_tokens for row in cli] == [1, 3, 6, 21]
    with pytest.raises(ValueError):
        quota.codex_quota_breakdown(
            identity, RESET, speed="standard", arithmetic="fold")


@TIMESTAMP_LAYOUTS
@pytest.mark.parametrize("policy", ("cli", "exact"))
def test_card_detail_and_cli_agree_on_a_rounding_sensitive_crossing(
    tmp_path, monkeypatch, policy, rows
):
    """#862 §5.8 / §8.2 *Codex quota crossings*: the dashboard card's
    canonical rows and the cycle-detail route read one arithmetic policy
    (``DASHBOARD_CROSSING_ARITHMETIC``), so a card and its detail publish
    identical money for a rounding-sensitive crossing whichever policy is
    installed, while the CLI keeps its own fold. Detects: a card or a detail
    route that hard-codes its policy (they would disagree once the dashboard
    switches to exact sums) or a CLI caller dragged along by the switch.
    The equal-timestamp layout (§7.1) also detects a surface that orders or
    bounds same-instant entries by timestamp alone, filing an entry on the
    wrong side of a crossing tuple."""
    ns, quota = _load(tmp_path, monkeypatch)
    identity = _seed_rounding_sensitive_crossings(
        ns, quota, monkeypatch, window_minutes=10_080, rows=rows)
    monkeypatch.setattr(quota, "DASHBOARD_CROSSING_ARITHMETIC", policy)
    sources = sys.modules["_cctally_dashboard_sources"]
    history = sys.modules["_cctally_milestone_history"]
    now = dt.datetime(2026, 7, 15, 14, 30, tzinfo=UTC)
    cache, stats = ns["open_cache_db"](), ns["open_db"]()
    try:
        observations = quota.load_codex_quota_observations(
            source_root_keys={"root-a"}, cache_conn=cache)
        context = sources.DashboardReadContext(
            cache_conn=cache, stats_conn=stats,
            range_start=now - dt.timedelta(days=30), now_utc=now,
            display_tz_name="UTC", speed="standard")
        captured = sources._capture_quota_breakdown_evidence(
            context, observations)
        cards = [rows for key, (rows, _five) in captured.items()
                 if key[0] is None]
        assert len(cards) == 1, captured
        card = cards[0]
        reset = dt.datetime.fromisoformat(RESET)
        block_identity = next(
            block.identity for block in quota.build_blocks(observations)
            if block.identity.window_minutes == 10_080)
        detail = history._codex_breakdown_rows(
            block_identity, reset, "standard", cache, stats)
        cli = quota.codex_quota_breakdown(
            identity, RESET, speed="standard", cache_conn=cache,
            stats_conn=stats)
        expected = quota.codex_quota_breakdown(
            identity, RESET, speed="standard", cache_conn=cache,
            stats_conn=stats, arithmetic=policy)
    finally:
        cache.close()
        stats.close()
    assert [row.percent for row in card] == [11, 12, 13, 14]
    assert tuple(card) == tuple(detail) == expected
    assert ([row.cost_usd for row in cli], [
        row.marginal_cost_usd for row in cli]) == _expected_crossings(
            "cli")[::-1], "the CLI keeps its own fold"

def _arm_read_models(ns, monkeypatch, costs=None):
    """Arm the 054 feed over the seeded store and bootstrap the Codex
    projection with the real applier, its per-entry Codex price pinned to
    ``costs`` (by input tokens) as the cold path's is."""
    import dataclasses
    import _lib_read_models as rm
    import _cctally_read_model_apply as apply
    import _cctally_read_model_owner as owner
    import _cctally_read_model_query as query
    kernels = rm.default_pricing()
    if costs is not None:
        kernels = dataclasses.replace(
            kernels, codex_cost=lambda model, input_tokens, *_a: costs[
                input_tokens])
    monkeypatch.setattr(apply, "_PRICING", kernels)
    monkeypatch.setattr(query, "_PRICING", [kernels])
    monkeypatch.setattr(owner, "DEFAULT_APPLIER", apply.APPLIER)
    owner._FENCES.clear()
    owner._CROSSING_DEMANDS.clear()
    conn = ns["open_cache_db"]()
    conn.isolation_level = None
    conn.execute(
        "INSERT INTO cache_meta (key, value) VALUES"
        " ('claude_ingest_walk_complete', 't'),"
        " ('dashboard_codex_full_walk_complete', 't')"
        " ON CONFLICT(key) DO NOTHING")
    assert owner.arm_owner_phase(conn).armed
    drain_codex_projector(owner, conn)
    return conn


def drain_codex_projector(owner, conn):
    import time
    for _ in range(200):
        progress = owner.run_projector(
            conn, "codex", tick_deadline=time.monotonic() + 30)
        if progress.state != "working":
            break
    # ``now`` inside the seeded block (a wall-clock ``now`` expires it).
    now = dt.datetime(2026, 7, 15, 14, 30, tzinfo=UTC).timestamp()
    while owner.sync_crossing_ladders(
            conn, deadline=time.monotonic() + 30, current_at=now):
        pass


def _codex_cut(conn):
    import _cctally_read_model_query as query
    conn.execute("BEGIN")
    try:
        return query.capture_cut(conn, ("codex",))
    finally:
        conn.execute("ROLLBACK")


@TIMESTAMP_LAYOUTS
@pytest.mark.parametrize("ladder", ("computed", "stored"))
def test_warm_card_and_detail_read_the_crossing_projection(
    tmp_path, monkeypatch, ladder, rows
):
    """#862 §5.4 H9 / §8.2 *Codex quota crossings*, ruling 1: under a
    matching cut the card's canonical crossings and the cycle-detail route
    read the crossing projection, never ``codex_quota_breakdown``, and
    publish exact sums: equal bit for bit to the exact breakdown, whether
    the ladder was still computed from slots and edges (the first build) or
    served from its maintained marginals (after the owner stored the
    demanded ladder). Publication oracle against the cold path, which keeps
    the dashboard policy (``"exact"`` since the T11 switch): every field of
    every crossing bit for bit, the marginal and cumulative USD included (the
    H9 node, §4.2 item 1); the CLI keeps its own fold. Detects a warm path that still
    rescans the block, a warm value that is not the exact sum, a stored
    ladder that drifts from the computed one, and a card and its detail that
    disagree. The equal-timestamp layout (§7.2) also detects a projected
    crossing that files a same-instant entry on the wrong side of a crossing
    tuple."""
    ns, quota = _load(tmp_path, monkeypatch)
    identity = _seed_rounding_sensitive_crossings(
        ns, quota, monkeypatch, window_minutes=10_080, rows=rows)
    conn = _arm_read_models(ns, monkeypatch, costs=ROUNDING_COSTS)
    import _cctally_read_model_owner as owner
    import _cctally_read_model_query as query
    sources = sys.modules["_cctally_dashboard_sources"]
    history = sys.modules["_cctally_milestone_history"]
    now = dt.datetime(2026, 7, 15, 14, 30, tzinfo=UTC)
    reset = dt.datetime.fromisoformat(RESET)
    cache, stats = ns["open_cache_db"](), ns["open_db"]()
    try:
        observations = quota.load_codex_quota_observations(
            source_root_keys={"root-a"}, cache_conn=cache)
        context = sources.DashboardReadContext(
            cache_conn=cache, stats_conn=stats,
            range_start=now - dt.timedelta(days=30), now_utc=now,
            display_tz_name="UTC", speed="standard")
        block_identity = next(
            block.identity for block in quota.build_blocks(observations)
            if block.identity.window_minutes == 10_080)
        cold = sources._capture_quota_breakdown_evidence(context, observations)
        cold_detail = history._codex_breakdown_rows(
            block_identity, reset, "standard", cache, stats)
        if ladder == "stored":
            with query.using_cut(_codex_cut(conn)):
                sources._capture_quota_breakdown_evidence(
                    context, observations)
            assert any(owner._CROSSING_DEMANDS.values()), (
                "the computed ladder is demanded")
            drain_codex_projector(owner, conn)
            assert not any(owner._CROSSING_DEMANDS.values())
            assert conn.execute(
                "SELECT COUNT(*) FROM codex_crossing_marginals").fetchone()[0]
        calls = []
        real = quota.codex_quota_breakdown

        def counted(*args, **kwargs):
            calls.append(args)
            return real(*args, **kwargs)

        monkeypatch.setattr(sources, "codex_quota_breakdown", counted)
        monkeypatch.setattr(history, "codex_quota_breakdown", counted)
        cut = _codex_cut(conn)
        assert cut is not None
        with query.using_cut(cut):
            warm = sources._capture_quota_breakdown_evidence(
                context, observations)
        cache.execute("BEGIN")
        try:
            detail = history._codex_breakdown_rows(
                block_identity, reset, "standard", cache, stats)
        finally:
            cache.execute("ROLLBACK")
        assert calls == [], "the warm card and detail rescanned the block"
        monkeypatch.setattr(sources, "codex_quota_breakdown", real)
        monkeypatch.setattr(history, "codex_quota_breakdown", real)
        exact = quota.codex_quota_breakdown(
            identity, RESET, speed="standard", cache_conn=cache,
            stats_conn=stats, arithmetic="exact")
        cli = quota.codex_quota_breakdown(
            identity, RESET, speed="standard", cache_conn=cache,
            stats_conn=stats)
    finally:
        cache.close()
        stats.close()
        conn.close()
    assert list(warm) == list(cold)
    card = next(rows for key, (rows, _five) in warm.items() if key[0] is None)
    assert tuple(card) == tuple(detail) == exact
    assert [row.percent for row in card] == [11, 12, 13, 14]
    assert card[2].cost_usd != cli[2].cost_usd, "non-vacuity: rounding moves"
    for key, (rows, five) in warm.items():
        cold_rows, cold_five = cold[key]
        assert five == cold_five
        assert len(rows) == len(cold_rows)
        assert tuple(rows) == tuple(cold_rows), key
    assert tuple(cold_detail) == exact, "the cold detail keeps the policy"


# ── #980 D6: quota projection requires established model resolution ─────────


def cc_module():
    import _cctally_cache
    return _cctally_cache


class _ProducerStop(BaseException):
    """A process stopped between a committed batch and its finalization."""


def _stage_accounting_only_root(tmp_path, monkeypatch):
    """The S1 rollout without its quota payload: an accounting-only batch."""
    provider_root = tmp_path / "accounting-only-home"
    rollout = (provider_root / "sessions" / "2026" / "07" / "15"
               / "rollout-accounting.jsonl")
    rollout.parent.mkdir(parents=True)
    lines = []
    for line in CODEX_S1_FIXTURE.read_text().splitlines():
        if not line.strip():
            continue
        record = json.loads(line)
        info = (record.get("payload") or {}).get("info")
        if isinstance(info, dict):
            info.pop("rate_limits", None)
        lines.append(json.dumps(record))
    rollout.write_text("\n".join(lines) + "\n")
    monkeypatch.setenv("CODEX_HOME", str(provider_root))


def _unresolved_quota_row(ns):
    """A quota row whose ``observed_model`` is still NULL (no producer)."""
    _seed_quota(ns, root_key="root-null", source_path="/codex/null.jsonl",
                observations=[(_iso(10), 1, 5.0)])


def _fail_resolution(monkeypatch):
    import _cctally_cache as cc

    def fail(_conn):
        raise sqlite3.OperationalError("synthetic model resolution failure")

    monkeypatch.setattr(
        cc._cctally_db_sib, "backfill_codex_quota_observed_model", fail)


def _produce_core_failure(ns, tmp_path, monkeypatch):
    _unresolved_quota_row(ns)
    _stage_real_s1_codex_root(tmp_path, monkeypatch)
    with pytest.MonkeyPatch.context() as patch:
        _fail_resolution(patch)
        cache = ns["open_cache_db"]()
        try:
            assert ns["sync_codex_cache"](cache).maintenance_failed
        finally:
            cache.close()


def _produce_journal_only(ns, tmp_path, monkeypatch):
    import _cctally_journal as jr
    import _lib_journal as jl
    _unresolved_quota_row(ns)
    cache = ns["open_cache_db"]()
    try:
        assert not cc_module().codex_model_resolution_pending(cache)
    finally:
        cache.close()
    observation = jl.make_obs(
        at="2026-07-15T10:00:00Z", src="codex-quota", provider="codex",
        account=None,
        payload={
            "kind": "quota_window_snapshot", "source": "codex",
            "source_root_key": "root-j", "source_path": "/codex/j.jsonl",
            "line_offset": 10, "captured_at_utc": "2026-07-15T10:00:00Z",
            "observed_slot": "primary", "logical_limit_key": "limit-primary",
            "limit_id": "native-primary", "limit_name": "Primary",
            "window_minutes": 300, "used_percent": 42.0,
            "resets_at_utc": RESET, "plan_type": "pro",
            "individual_limit_json": None, "reached_type": None,
            "observed_model": None,
        })
    assert jr._cache_applier([(observation, "seg", 0)]) is None


def _produce_accounting_only_then_stop(ns, tmp_path, monkeypatch):
    import _cctally_cache as cc
    _unresolved_quota_row(ns)
    _stage_accounting_only_root(tmp_path, monkeypatch)

    def stop(*_args, **_kwargs):
        raise _ProducerStop()

    cache = ns["open_cache_db"]()
    try:
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(cc, "_codex_settle_finalization", stop)
            with pytest.raises(_ProducerStop):
                ns["sync_codex_cache"](cache, budget_seconds=5.0)
        cache.rollback()
        assert cache.execute(
            "SELECT COUNT(*) FROM codex_session_entries").fetchone()[0] > 0, (
            "non-vacuity: the accounting batch committed before the stop")
        assert cache.execute(
            "SELECT COUNT(*) FROM quota_window_snapshots "
            "WHERE source_path != '/codex/null.jsonl'").fetchone()[0] == 0
    finally:
        cache.close()


def _produce_unexpanded_full(ns, tmp_path, monkeypatch):
    import _cctally_cache as cc
    _unresolved_quota_row(ns)
    cache = ns["open_cache_db"]()
    try:
        cc.add_codex_finalization_debt(cache, full=True)
        cache.commit()
    finally:
        cache.close()


@pytest.mark.parametrize("producer", [
    _produce_core_failure,
    _produce_journal_only,
    _produce_accounting_only_then_stop,
    _produce_unexpanded_full,
], ids=["core-failure", "journal-only", "accounting-only-stop",
        "unexpanded-full"])
def test_model_fence_refuses_every_publisher(tmp_path, monkeypatch, producer):
    """Every quota projection publisher refuses while model resolution is
    owed (``model`` set or ``full`` unexpanded): it publishes neither rows nor
    a certificate and requests the executor, which resolves the models and
    then requests ``_codex-quota-verify``, whose pass republishes."""
    import argparse
    ns, quota = _load(tmp_path, monkeypatch)
    import _cctally_cache as cc               # the module ``_load`` just loaded
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "empty-codex-home"))
    spawned: list[str] = []
    monkeypatch.setattr(cc, "_request_codex_drain_worker",
                        lambda command: spawned.append(command) or "spawned")
    monkeypatch.setattr(
        quota, "_defer_codex_quota_verification",
        lambda: spawned.append(quota.CODEX_QUOTA_VERIFY_COMMAND) or "spawned")
    statuses: list[tuple[str, str]] = []
    real_reconcile = quota.reconcile_codex_quota_projection
    publisher = {"name": "producer"}

    def recording_reconcile(*args, **kwargs):
        result = real_reconcile(*args, **kwargs)
        statuses.append((publisher["name"], result.status))
        return result

    monkeypatch.setattr(quota, "reconcile_codex_quota_projection",
                        recording_reconcile)
    producer(ns, tmp_path, monkeypatch)
    cache = ns["open_cache_db"]()
    try:
        assert cc.codex_model_resolution_pending(cache), "the producer armed it"
    finally:
        cache.close()
    statuses.clear()
    state_before = _projection_rows(ns, "quota_projection_state")
    certificate_before = _certificate_present(ns)

    # 1. The hook's reconcile (alert-eligible, as the lifecycle runs it).
    publisher["name"] = "hook"
    result = quota.reconcile_codex_quota_projection(
        alert_eligible_root_keys=("root-null",))
    assert result.status == quota.PROJECTION_DEFERRED_MODEL
    # 2. ``sync_codex_cache``'s post-flock reconcile; the sync's own core
    # resolution keeps failing, so the flag survives into the publisher.
    publisher["name"] = "post-flock"
    with pytest.MonkeyPatch.context() as patch:
        _fail_resolution(patch)
        cache = ns["open_cache_db"]()
        try:
            ns["sync_codex_cache"](cache, quota_reconcile="auto")
        finally:
            cache.close()
    # 3. The detached ``_codex-quota-verify`` worker.
    publisher["name"] = "verify"
    assert quota.cmd_codex_quota_verify_internal(argparse.Namespace()) == 0
    refused = {name for name, status in statuses
               if status == quota.PROJECTION_DEFERRED_MODEL}
    assert {"hook", "post-flock", "verify"} <= refused, statuses
    assert all(status == quota.PROJECTION_DEFERRED_MODEL
               for _name, status in statuses), statuses
    assert _projection_rows(ns, "quota_projection_state") == state_before
    assert _certificate_present(ns) == certificate_before
    assert cc.CODEX_PRUNE_DRAIN_COMMAND in spawned, "the executor was requested"

    # The executor resolves the models, then requests the verify worker,
    # whose pass republishes.
    spawned.clear()
    drained = cc.run_codex_prune_drain(wait_for_requests=False)
    assert drained.finalization_units >= 1
    cache = ns["open_cache_db"]()
    try:
        assert not cc.codex_model_resolution_pending(cache)
    finally:
        cache.close()
    assert quota.CODEX_QUOTA_VERIFY_COMMAND in spawned
    statuses.clear()
    publisher["name"] = "republish"
    assert quota.cmd_codex_quota_verify_internal(argparse.Namespace()) == 0
    assert statuses == [("republish", "published")]
    assert _certificate_present(ns)


def test_hook_lifecycle_line_carries_the_deferred_projection_token():
    """The hook's lifecycle line names a refused projection (#980 D6)."""
    load_script()
    import _cctally_record as record
    line = record._codex_lifecycle_log_line(
        source_root_key="root", event="Stop", sync="ok", result="noop",
        blocks=0, milestones=0, alert_eligible_roots=0, quota_alerts=0,
        budget_alerts=0, dur_ms=1, projection="deferred")
    assert " projection=deferred" in line
    plain = record._codex_lifecycle_log_line(
        source_root_key="root", event="Stop", sync="ok", result="noop",
        blocks=0, milestones=0, alert_eligible_roots=0, quota_alerts=0,
        budget_alerts=0, dur_ms=1)
    assert "projection=" not in plain


# ── #1069: completion rows for every reconciled root, and fenced finalization ──

def _store_with_owed_work(tmp_path, monkeypatch, *, alerts=False):
    """A reconciled store (helpers' builder) plus one ledgered mutation."""
    from helpers.quota_projection_dump import (
        append_one_observation_to_live_window, build_codex_quota_store,
        enable_quota_alerts, store_as_of,
    )
    ns, quota = _load(tmp_path, monkeypatch)
    build_codex_quota_store(ns, closed_windows=3, observations_per_window=10)
    if alerts:
        enable_quota_alerts(ns, actual=(2, 25))
        now = store_as_of(ns, before_reset=dt.timedelta(minutes=20))
    else:
        now = store_as_of(ns)
    from helpers.quota_projection_dump import ROOT_KEY
    quota.reconcile_codex_quota_projection(
        now=now,
        alert_eligible_root_keys={ROOT_KEY} if alerts else ())
    if not alerts:
        append_one_observation_to_live_window(ns)
    return ns, quota, now


def _ledger_count(ns) -> int:
    conn = ns["open_cache_db"]()
    try:
        return int(conn.execute(
            "SELECT COUNT(*) FROM quota_window_change_log").fetchone()[0])
    finally:
        conn.close()


def _cache_write(ns, fn):
    conn = ns["open_cache_db"]()
    try:
        conn.execute("BEGIN IMMEDIATE")
        fn(conn)
        conn.commit()
    finally:
        conn.close()


def _flocks_free(ns) -> bool:
    import _cctally_core
    from _lib_cache_writer_lock import (
        acquire_ordered_flocks, release_cache_writer_flocks,
    )
    # The ordered primitive, not the wrapper a case may have replaced.
    held = acquire_ordered_flocks(
        [(_cctally_core.CACHE_LOCK_PATH, fcntl.LOCK_EX),
         (_cctally_core.CACHE_LOCK_CODEX_PATH, fcntl.LOCK_EX)],
        timeout=None)
    if held is None:
        return False
    release_cache_writer_flocks(held)
    return True


def test_historic_roots_get_completion_rows(tmp_path, monkeypatch):
    """Detects a publication the witness cannot see: a pass that reconciles a
    historic (inactive) root must restamp its completion generation too, or a
    historic-only publication changes nothing in ``quota_projection_state``.
    Active-root readers (the signature match) keep their verdict."""
    from helpers.quota_projection_dump import (
        ROOT_KEY, build_codex_quota_store, store_as_of,
    )
    ns, quota = _load(tmp_path, monkeypatch)
    build_codex_quota_store(ns, closed_windows=2, observations_per_window=5)
    build_codex_quota_store(
        ns, closed_windows=2, observations_per_window=5, root_key="root-gone")
    now = store_as_of(ns)
    quota.reconcile_codex_quota_projection(now=now)
    conn = ns["open_cache_db"]()
    try:
        conn.execute(
            "DELETE FROM codex_source_roots WHERE source_root_key='root-gone'")
        conn.commit()
    finally:
        conn.close()

    result = quota.reconcile_codex_quota_projection(
        now=now, alert_eligible_root_keys={ROOT_KEY})
    assert result.status == "published", result
    rows = {
        (str(row["source_root_key"]), str(row["generation"]))
        for row in _projection_rows(ns, "quota_projection_state")
    }
    assert rows == {(ROOT_KEY, result.generation),
                    ("root-gone", result.generation)}, rows
    cache = ns["open_cache_db"]()
    stats = ns["open_db"]()
    try:
        certificate = quota.load_codex_quota_projection_certificate(cache)
        assert certificate is not None
        # #973 C16: every projection writer projects the configured roots
        # plus the roots holding counted quota rows, so the certificate signs
        # the historic root too; active-root readers keep their verdict.
        assert set(certificate[1]) == {ROOT_KEY, "root-gone"}
        assert quota._stats_projection_signatures_match(
            stats, {ROOT_KEY}, certificate[1])
    finally:
        cache.close()
        stats.close()


def test_hook_and_sync_publish_one_certificate_root_set(tmp_path, monkeypatch):
    """#973 C16 (pass-3 P2): the hook's projector and an explicit sync use
    one root population, and a publication that changes nothing writes
    nothing. Detects the hook (scoped to its configured roots) rewriting
    `codex_quota_projection_certificate` without a retired root that still
    holds counted quota rows, an explicit sync restoring it, and both
    rewriting an identical value on every run: every hook tick then wrote
    cache.db, and the next sync's certificate gate saw a missing root and
    re-ran a whole projection pass."""
    from helpers.quota_projection_dump import (
        ROOT_KEY, build_codex_quota_store, store_as_of,
    )
    ns, quota = _load(tmp_path, monkeypatch)
    build_codex_quota_store(ns, closed_windows=2, observations_per_window=5)
    build_codex_quota_store(
        ns, closed_windows=2, observations_per_window=5, root_key="root-gone")
    now = store_as_of(ns)
    quota.reconcile_codex_quota_projection(now=now)
    conn = ns["open_cache_db"]()
    try:
        # The retired root: no longer registered, its counted rows retained.
        conn.execute(
            "DELETE FROM codex_source_roots WHERE source_root_key='root-gone'")
        conn.execute("CREATE TABLE test_cert_writes (n INTEGER)")
        for event in ("INSERT", "UPDATE"):
            conn.execute(
                f"CREATE TRIGGER test_cert_{event.lower()} AFTER {event} "
                "ON cache_meta "
                "WHEN new.key = 'codex_quota_projection_certificate' "
                "BEGIN INSERT INTO test_cert_writes VALUES (1); END")
        conn.commit()
    finally:
        conn.close()

    def hook():
        # The hook's shape: scoped to the configured roots, alert-eligible,
        # whole-history work deferred.
        return quota.reconcile_codex_quota_projection(
            source_root_keys={ROOT_KEY}, alert_eligible_root_keys={ROOT_KEY},
            now=now, full_pass="defer")

    def sync():
        return quota.reconcile_codex_quota_projection(now=now)

    def state():
        cache = ns["open_cache_db"]()
        try:
            certificate = quota.load_codex_quota_projection_certificate(cache)
            writes = cache.execute(
                "SELECT COUNT(*) FROM test_cert_writes").fetchone()[0]
            return (None if certificate is None else set(certificate[1]),
                    quota._projection_root_keys(cache), writes)
        finally:
            cache.close()

    for step in (hook, sync, hook):
        step()
        roots, population, writes = state()
        assert population == {ROOT_KEY, "root-gone"}
        assert roots == population, (step.__name__, roots)
        # The store is unchanged since the first publication, so no run
        # rewrites the certificate.
        assert writes == 0, (step.__name__, writes)


def _bump_attribution(conn):
    import _cctally_cache
    _cctally_cache.bump_codex_window_attribution_revision(conn)


def _owe_models(conn):
    import _cctally_cache
    _cctally_cache.add_codex_finalization_debt(conn, model=True)


def _advance_ledger_only(conn):
    """A ledgered row with NO physical-sequence bump (migration 028's shape)."""
    import _fixture_builders
    from helpers.quota_projection_dump import (
        ROOT_KEY, SOURCE_PATH, logical_limit_key,
    )
    _fixture_builders.seed_codex_quota_snapshot(
        conn, source_root_key=ROOT_KEY, source_path=SOURCE_PATH,
        line_offset=90_000, captured_at_utc="2026-07-01T00:01:00Z",
        logical_limit_key=logical_limit_key(), window_minutes=300,
        used_percent=1.0, resets_at_utc="2026-07-01T05:00:00Z",
        plan_type="pro")


@pytest.mark.parametrize("fence", [
    "sequence", "attribution", "ledger_head", "model_debt"])
def test_failed_fences_prune_nothing_and_delete_the_certificate(
    tmp_path, monkeypatch, fence,
):
    """Detects a prune or certificate over a state the publication does not
    describe: the cache moved after the stats commit (seam: the
    ``_after_stats_commit`` hook, which runs before finalization), so the
    committed publication keeps its rows but must prune nothing and delete the
    stored certificate instead of leaving an older one standing."""
    import _fixture_builders
    ns, quota, now = _store_with_owed_work(tmp_path, monkeypatch)
    assert _certificate_present(ns), "premise: an older certificate stands"
    owed = _ledger_count(ns)
    assert owed > 0, "premise: the pass has ledger entries to prune"
    mutate = {
        "sequence": _fixture_builders.bump_codex_physical_mutation_seq,
        "attribution": _bump_attribution,
        "ledger_head": _advance_ledger_only,
        "model_debt": _owe_models,
    }[fence]

    result = quota.reconcile_codex_quota_projection(
        now=now, _after_stats_commit=lambda: _cache_write(ns, mutate))
    assert result.status == "published", result
    assert _ledger_count(ns) == owed + (1 if fence == "ledger_head" else 0), (
        f"the {fence} fence failed but the ledger was pruned")
    assert not _certificate_present(ns), (
        f"the {fence} fence failed but a certificate survived")


@pytest.mark.parametrize("failure", [
    "busy_flock", "flock_oserror", "cache_sqlite_error"])
def test_a_finalization_failure_still_dispatches_the_committed_crossing(
    tmp_path, monkeypatch, failure,
):
    """Detects a notification lost to a certificate failure: finalization runs
    in ``post_commit``, before the cycle's alert dispatch, so it must never
    raise. A busy flock, a flock I/O error and a cache transaction error each
    skip finalization, keep the ledger, hold no flock afterwards, and the
    cycle's committed crossing still reaches the dispatch sink."""
    import fcntl as _fcntl
    import os as _os

    import _cctally_core
    import _lib_cache_writer_lock
    from helpers.quota_projection_dump import ROOT_KEY
    ns, quota, now = _store_with_owed_work(tmp_path, monkeypatch, alerts=True)
    jr = importlib.import_module("_cctally_journal")
    dispatched: list = []
    monkeypatch.setattr(jr, "ALERT_DISPATCHER", dispatched.extend)
    # A 30 % observation in the live window: a genuine 25 % crossing.
    conn = ns["open_cache_db"]()
    try:
        row = conn.execute(
            "SELECT logical_limit_key, resets_at_utc, "
            "       COALESCE(canonical_resets_at_utc, resets_at_utc) "
            "  FROM quota_window_snapshots WHERE source='codex' "
            " ORDER BY 3 DESC LIMIT 1").fetchone()
        import _fixture_builders
        from helpers.quota_projection_dump import SOURCE_PATH
        _fixture_builders.seed_codex_quota_snapshot(
            conn, source_root_key=ROOT_KEY, source_path=SOURCE_PATH,
            line_offset=10_000,
            captured_at_utc=(now + dt.timedelta(minutes=1)).strftime(
                "%Y-%m-%dT%H:%M:%SZ"),
            logical_limit_key=str(row[0]), window_minutes=300,
            used_percent=30.0, resets_at_utc=str(row[1]),
            canonical_resets_at_utc=str(row[2]), plan_type="pro")
        _fixture_builders.bump_codex_physical_mutation_seq(conn)
        conn.commit()
    finally:
        conn.close()
    owed = _ledger_count(ns)
    assert owed > 0
    held_fd = None
    after_commit = None
    if failure == "busy_flock":
        held_fd = _os.open(str(_cctally_core.CACHE_LOCK_PATH),
                           _os.O_RDWR | _os.O_CREAT, 0o600)
        _fcntl.flock(held_fd, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
    elif failure == "flock_oserror":
        def _raise_oserror(*_a, **_k):
            raise OSError("flock I/O error")
        monkeypatch.setattr(
            _lib_cache_writer_lock, "acquire_cache_writer_flocks",
            _raise_oserror)
    else:
        def after_commit():
            def _broken(_conn):
                raise sqlite3.OperationalError("disk I/O error")
            monkeypatch.setattr(quota, "codex_physical_mutation_seq", _broken)
    try:
        result = quota.reconcile_codex_quota_projection(
            now=now + dt.timedelta(minutes=2),
            alert_eligible_root_keys={ROOT_KEY},
            _after_stats_commit=after_commit)
    finally:
        if held_fd is not None:
            _fcntl.flock(held_fd, _fcntl.LOCK_UN)
            _os.close(held_fd)
    assert result.status == "published", result
    assert [alert.get("threshold") for alert in dispatched] == [25], dispatched
    assert _ledger_count(ns) == owed, "a failed finalization pruned the ledger"
    assert _flocks_free(ns), "finalization left a cache writer flock held"


def test_finalization_runs_after_the_commit_and_the_after_commit_seam(
    tmp_path, monkeypatch,
):
    """Preservation: the order is commit, then ``_after_stats_commit``, then
    the certificate finalization, then the alert dispatch; finalization sees
    the committed stats rows."""
    jr = importlib.import_module("_cctally_journal")
    ns, quota, now = _store_with_owed_work(tmp_path, monkeypatch)
    order: list = []
    original = quota._finalize_codex_quota_publication

    def finalize(prepared, **kwargs):
        stats = ns["open_db"]()
        try:
            watermark = stats.execute(
                "SELECT watermark_seq FROM quota_projection_ledger_state "
                " WHERE source='codex'").fetchone()[0]
        finally:
            stats.close()
        order.append(("finalize", watermark == prepared.watermark_target))
        return original(prepared, **kwargs)

    monkeypatch.setattr(quota, "_finalize_codex_quota_publication", finalize)
    monkeypatch.setattr(
        jr, "ALERT_DISPATCHER", lambda alerts: order.append(("dispatch",)))
    result = quota.reconcile_codex_quota_projection(
        now=now, _after_stats_commit=lambda: order.append(("after_commit",)))
    assert result.status == "published", result
    assert order[:2] == [("after_commit",), ("finalize", True)], order
    assert _certificate_present(ns)
    assert _ledger_count(ns) == 0


def test_the_certificate_commits_under_the_cache_store_policy(
    tmp_path, monkeypatch,
):
    """Detects a certificate writer that commits with SQLite's default
    ``synchronous=FULL`` instead of the cache.db store policy (#1187 S2
    AM-13). In WAL mode FULL syncs the WAL inside the commit, while the writer
    lock is held, so the certificate paid for every frame the bulk pass's
    NORMAL writers had left unsynced: on W-C t1187-wc-20261217T1834Z phase U
    it ran 3 ms of statements and a 98.7 ms commit holding the lock. The spy
    reads the setting at each commit of the certificate's own connection,
    reached through the real publication."""
    import _cctally_store
    ns, quota, now = _store_with_owed_work(tmp_path, monkeypatch)
    seen: list = []
    inside: list = []
    real_connect = sqlite3.connect

    class _Spy(sqlite3.Connection):
        def commit(self):
            seen.append(int(self.execute("PRAGMA synchronous").fetchone()[0]))
            return super().commit()

    def connect(*args, **kwargs):
        if inside:
            kwargs.setdefault("factory", _Spy)
        return real_connect(*args, **kwargs)

    original = quota._store_codex_quota_projection_certificate

    def store(**kwargs):
        inside.append(True)
        try:
            return original(**kwargs)
        finally:
            inside.pop()

    monkeypatch.setattr(sqlite3, "connect", connect)
    monkeypatch.setattr(
        quota, "_store_codex_quota_projection_certificate", store)
    result = quota.reconcile_codex_quota_projection(now=now)
    assert result.status == "published", result
    assert _certificate_present(ns)
    want = {"OFF": 0, "NORMAL": 1, "FULL": 2}[
        _cctally_store.STORE_POLICY["cache"].synchronous]
    assert seen and all(level == want for level in seen), (seen, want)


def test_a_pre_commit_failure_finalizes_nothing(tmp_path, monkeypatch):
    """Preservation: a raise before the stats commit rolls the publication
    back, so nothing is pruned or certified."""
    ns, quota, now = _store_with_owed_work(tmp_path, monkeypatch)
    calls: list = []
    monkeypatch.setattr(
        quota, "_finalize_codex_quota_publication",
        lambda prepared, **kwargs: calls.append(1) or "stored")
    owed = _ledger_count(ns)
    state_before = _projection_rows(ns, "quota_projection_state")

    with pytest.raises(RuntimeError, match="before commit"):
        quota.reconcile_codex_quota_projection(
            now=now,
            _before_stats_commit=lambda: (_ for _ in ()).throw(
                RuntimeError("before commit")))
    assert calls == []
    assert _ledger_count(ns) == owed
    assert [tuple(r) for r in _projection_rows(
        ns, "quota_projection_state")] == [tuple(r) for r in state_before]


def test_a_nested_reconcile_returns_contended_before_any_work(
    tmp_path, monkeypatch,
):
    """#1076 D4 (reconcile side, spec T5). Detects the self-wait coming back
    through any nested caller: a reconcile inside a held stats ingest that
    prepares a pass, opens stats.db or polls the ingest lock its own context
    holds (10 s, then `contended`). Detects as well a nested alert-authorized
    call silently accepted instead of refused."""
    ns, quota = _load(tmp_path, monkeypatch)
    import _cctally_core
    import _cctally_journal
    import _cctally_store
    calls: list = []
    for module, name in ((quota, "_prepare_codex_quota_pass"),
                         (_cctally_core, "open_db"),
                         (_cctally_journal, "_acquire_ingest_lock")):
        real = getattr(module, name)
        monkeypatch.setattr(
            module, name,
            lambda *a, _n=name, _r=real, **k: calls.append(_n) or _r(*a, **k))
    now = dt.datetime(2026, 7, 15, 12, tzinfo=UTC)
    with _cctally_store.stats_write_scope("ingest", ingest_lock=True):
        result = quota.reconcile_codex_quota_projection(now=now)
        assert result.status == quota.PROJECTION_CONTENDED
        assert result.alert_work_pending is False
        assert result.alert_work_issue == ""
        assert calls == [], calls
        with pytest.raises(RuntimeError):
            quota.reconcile_codex_quota_projection(
                now=now, alert_eligible_root_keys={"r"})
        with pytest.raises(RuntimeError):
            quota.reconcile_codex_quota_projection(
                now=now, _alert_activation_roots=frozenset())
    assert calls == [], calls


# ── #1218 §5.1: the quota roots are sought by name, never scanned ──────────


def _quota_root_store(ns, rows_per_root: int) -> list:
    """Codex rows under four roots, one of them empty, beside Claude rows
    under a root of their own and without a root."""
    roots = ["", "root-a", "root-b", "root-c"]
    rows = [("codex", root, f"/r/{root or 'empty'}.jsonl", offset)
            for root in roots for offset in range(rows_per_root)]
    rows += [("claude", "root-claude", "/r/claude.jsonl", 1),
             ("claude", None, "/r/claude-none.jsonl", 1)]
    conn = ns["open_cache_db"]()
    try:
        conn.executemany(
            "INSERT INTO quota_window_snapshots (source, source_root_key,"
            " source_path, line_offset, captured_at_utc, observed_slot,"
            " logical_limit_key, window_minutes, used_percent, resets_at_utc)"
            f" VALUES (?, ?, ?, ?, '{_iso(10)}', 'primary', 'limit-primary',"
            f" 300, 5.0, '{RESET}')", rows)
        conn.commit()
    finally:
        conn.close()
    return roots


def _quota_root_steps(ns, quota) -> "tuple[set, int, list]":
    """The roots, the SQLite VM steps the read took, and its query plan."""
    conn = ns["open_cache_db"]()
    steps, statements = [0], []

    def tick():
        steps[0] += 1
        return 0

    try:
        conn.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()
        conn.set_progress_handler(tick, 1)
        conn.set_trace_callback(statements.append)
        try:
            found = quota._counted_quota_root_keys(conn)
        finally:
            conn.set_progress_handler(None, 0)
            conn.set_trace_callback(None)
        plan = [str(row[3]) for sql in statements
                for row in conn.execute("EXPLAIN QUERY PLAN " + sql)]
    finally:
        conn.close()
    return found, steps[0], plan


def test_quota_roots_are_sought_and_never_scan_the_history(
        tmp_path, monkeypatch):
    """#1218. Detects the whole-history scan returning: without statistics
    the planner reads every Codex quota row once per root (3.1 s of CPU per
    exhaustive walk over 1.83 M rows, the dashboard's 113 % peak). And a
    dropped or invented root, against a plain DISTINCT."""
    steps = {}
    for rows in (20, 200):
        ns, quota = _load(tmp_path / str(rows), monkeypatch)
        roots = _quota_root_store(ns, rows)
        found, steps[rows], plan = _quota_root_steps(ns, quota)
        assert found == set(roots)
        reads = [line for line in plan if "quota_window_snapshots" in line]
        assert reads and all("idx_qws_physical_group" in line
                             for line in reads), plan
    # The same four roots: ten times the history costs no more work.
    assert steps[200] <= steps[20] + steps[20] // 10, steps


@pytest.mark.parametrize("index", ["absent", "unusable"])
def test_quota_roots_answer_without_a_usable_index(
        tmp_path, monkeypatch, index):
    """#1218. Guards an equality with the replaced statement: a store whose
    group index is missing, or is not the partial one the named statement
    needs, still names every root. Detects a root population read as empty
    there, whose dirty quota groups would then be swept unloaded."""
    ns, quota = _load(tmp_path, monkeypatch)
    roots = _quota_root_store(ns, 3)
    conn = ns["open_cache_db"]()
    try:
        conn.execute("DROP INDEX idx_qws_physical_group")
        if index == "unusable":
            conn.execute(
                "CREATE INDEX idx_qws_physical_group ON "
                "quota_window_snapshots(source_root_key) "
                "WHERE source='claude'")
        assert quota._counted_quota_root_keys(conn) == set(roots)
    finally:
        conn.close()


def test_an_unrelated_quota_root_failure_is_not_retried():
    """#1218. Guards an equality with the replaced code: a failure that is
    not about the index (a locked or damaged store) answers with the empty
    set at once. Detects a second, unhinted statement that would scan the
    whole history on a store that just refused the first."""
    load_script()
    quota = importlib.import_module("_cctally_quota")
    calls = []

    class _Locked:
        def execute(self, sql, *_params):
            calls.append(sql)
            raise sqlite3.OperationalError("database is locked")

    assert quota._counted_quota_root_keys(_Locked()) == set()
    assert len(calls) == 1
