"""Registry-completeness guard (#279 S7 W1).

Turns the former "per-migration goldens are lazy-adopted; not retroactively
backfilled" policy into an ENFORCED invariant, now that W3 has backfilled the
last 7 gaps:

  1. Registry counts are pinned (13 stats / 44 cache) with the test-injection
     env var (``CCTALLY_MIGRATION_TEST_MODE``) asserted ABSENT — when it is
     armed, ``bin/_cctally_db`` registers one REAL extra entry in each registry
     that has no golden, so the guard must run against the clean 13/43 shape.
  2. Bijection: the set of migration names in BOTH registries equals the set of
     ``per-migration/<name>/`` golden dirs — no migration missing a golden, and
     no orphan golden dir. Each dir carries both ``pre.sqlite`` + ``post.sqlite``.
  3. Every migration maps (via the explicit MANIFEST below) to a golden test
     module that declares ``IDEMPOTENCY_COVERED = True`` — a structural marker
     (imported + asserted, NOT a source-text grep), because the 27 registered
     golden modules use THREE different idempotency-test names
     (``test_migration_handler_idempotent_against_marker`` /
     ``test_handler_is_idempotent_on_rerun`` / an inline second invocation), so
     a single-name grep would be vacuous. Standardizing those names is out of
     scope (churn).

Adding a migration? Ship its ``build_per_migration_*`` (or hand-built) golden
dir AND its golden test module (with ``IDEMPOTENCY_COVERED = True``) AND a
MANIFEST row AND bump the pinned count below. The guard fails loudly on any
omission.
"""
from __future__ import annotations

import importlib
import os
from pathlib import Path

import pytest

from conftest import load_script


PER_MIGRATION_ROOT = (
    Path(__file__).resolve().parent
    / "fixtures" / "migrations" / "per-migration"
)

# Pinned registry sizes. Bump the matching one when a migration ships (see
# module docstring).
EXPECTED_STATS_COUNT = 13
EXPECTED_CACHE_COUNT = 65
EXPECTED_CONVERSATIONS_COUNT = 14

# migration name -> its per-migration golden TEST MODULE (stem). The module must
# declare ``IDEMPOTENCY_COVERED = True``. The historical mixed naming is why this
# is explicit rather than derived: cache 001-007 + stats 005/006/008-012 use
# ``test_migration_NNN_*``; cache 008-020 use ``test_cache_migration_NNN_*``; the
# W3 backfill uses ``test_stats_migration_NNN_*`` (stats 001-004/007) and
# ``test_cache_migration_00{5,6}_*`` (cache 005/006).
MANIFEST = {
    # ── stats registry ──
    "001_five_hour_block_models_backfill_v1": "test_stats_migration_001_per_migration_goldens",
    "002_five_hour_block_projects_backfill_v1": "test_stats_migration_002_per_migration_goldens",
    "003_merge_5h_block_duplicates_v1": "test_stats_migration_003_per_migration_goldens",
    "004_heal_forked_week_start_date_buckets": "test_stats_migration_004_per_migration_goldens",
    "005_percent_milestones_reset_event_id": "test_migration_005_per_migration_goldens",
    "006_five_hour_milestones_reset_event_id": "test_migration_006_per_migration_goldens",
    "007_observed_pre_credit_pct": "test_stats_migration_007_per_migration_goldens",
    "008_recompute_weekly_cost_snapshots_dedup_fix": "test_migration_008_per_migration_goldens",
    "009_recompute_five_hour_blocks_dedup_fix": "test_migration_009_per_migration_goldens",
    "010_recompute_percent_milestones_dedup_fix": "test_migration_010_per_migration_goldens",
    "011_budget_milestone_period_keys": "test_migration_011_per_migration_goldens",
    "012_unify_budget_milestones_vendor": "test_migration_012_per_migration_goldens",
    "013_codex_quota_projection_state": "test_migration_013_per_migration_goldens",
    # ── cache registry ──
    "001_dedup_highest_wins": "test_migration_001_per_migration_goldens",
    "002_conversation_messages_backfill": "test_migration_002_per_migration_goldens",
    "003_conversation_reingest_tool_ids": "test_migration_003_per_migration_goldens",
    "004_conversation_reingest_subagent_kind": "test_migration_004_per_migration_goldens",
    "005_conversation_reingest_meta": "test_cache_migration_005_per_migration_goldens",
    "006_conversation_reingest_source_tool_use_id": "test_cache_migration_006_per_migration_goldens",
    "007_conversation_reingest_enrichment": "test_migration_007_per_migration_goldens",
    "008_session_entries_speed_backfill": "test_cache_migration_008_per_migration_goldens",
    "009_conversation_media_reingest": "test_cache_migration_009_per_migration_goldens",
    "010_conversation_search_split": "test_cache_migration_010_per_migration_goldens",
    "011_conversation_promote_command_args": "test_cache_migration_011_per_migration_goldens",
    "012_create_conversation_ai_titles": "test_cache_migration_012_per_migration_goldens",
    "013_create_conversation_sessions": "test_cache_migration_013_per_migration_goldens",
    "014_conversation_queued_prompt_reingest": "test_cache_migration_014_per_migration_goldens",
    "015_conversation_sessions_filter_columns": "test_cache_migration_015_per_migration_goldens",
    "016_drop_search_aux": "test_cache_migration_016_per_migration_goldens",
    "017_arm_nested_agent_reingest": "test_cache_migration_017_per_migration_goldens",
    "018_create_conversation_title_fts": "test_cache_migration_018_per_migration_goldens",
    "019_create_conversation_file_touches": "test_cache_migration_019_per_migration_goldens",
    "020_session_entries_physical_unique": "test_cache_migration_020_per_migration_goldens",
    "021_index_conversation_messages_cwd": "test_cache_migration_021_index_conversation_messages_cwd",
    "022_index_conversation_messages_model": "test_cache_migration_022_index_conversation_messages_model",
    "023_conversation_sessions_enrichment_columns": "test_cache_migration_023_per_migration_goldens",
    "024_codex_fused_ingest_rebuild": "test_cache_migration_024_codex_fused_ingest_rebuild",
    "025_codex_conversation_normalization": "test_cache_migration_025_codex_conversation_normalization",
    "026_codex_conversation_key_backfill": "test_cache_migration_026_codex_conversation_key_backfill",
    "027_codex_fork_preamble_rebuild": "test_cache_migration_027_codex_fork_preamble_rebuild",
    "028_split_conversation_store": "test_cache_migration_028_split_conversation_store",
    "029_backfill_claude_account": "test_cache_migration_029_per_migration_goldens",
    "030_session_entries_cache_creation_split": "test_migration_030_cache_creation_split",
    "031_codex_file_account_map": "test_cache_migration_031_per_migration_goldens",
    "032_codex_canonical_reset_anchor": "test_cache_migration_032_per_migration_goldens",
    "033_codex_reset_anchor_component_closure": "test_cache_migration_033_per_migration_goldens",
    "034_codex_window_spend_adoption": "test_cache_migration_034_per_migration_goldens",
    "035_codex_thread_source_inference_replay": "test_cache_migration_035_per_migration_goldens",
    "036_codex_quota_window_identity_index": "test_cache_migration_036_per_migration_goldens",
    "037_codex_quota_change_ledger": "test_cache_migration_037_per_migration_goldens",
    "038_codex_session_files_ingest_complete": "test_cache_migration_038_per_migration_goldens",
    "039_codex_quota_observed_model_backfill": "test_cache_migration_039_per_migration_goldens",
    "040_codex_quota_physical_group_index": "test_cache_migration_040_per_migration_goldens",
    "041_codex_quota_unresolved_model_index": "test_cache_migration_041_per_migration_goldens",
    "042_codex_entries_root_path_index": "test_cache_migration_042_root_path_index",
    "043_codex_window_attributions": "test_cache_migration_043_per_migration_goldens",
    "044_codex_accounting_change_ledger": "test_cache_migration_044_per_migration_goldens",
    "045_conversation_render_revision_columns": "test_cache_migration_045_per_migration_goldens",
    "046_codex_source_file_identity": "test_cache_migration_046_per_migration_goldens",
    "047_spill_free_read_paths": "test_cache_migration_047_per_migration_goldens",
    "048_codex_quota_physical_group_order": "test_cache_migration_048_per_migration_goldens",
    "049_codex_rollout_containers": "test_cache_migration_049_per_migration_goldens",
    "050_preserve_claude_cost_attribution": "test_cache_migration_050_per_migration_goldens",
    "051_codex_retained_identities": "test_cache_migration_051_per_migration_goldens",
    "052_codex_delete_trigger_plans": "test_cache_migration_052_per_migration_goldens",
    "053_codex_reset_anchor_evidence": "test_cache_migration_053_per_migration_goldens",
    "054_accounting_read_models": "test_cache_migration_054_per_migration_goldens",
    "055_claude_attribution_revisions": "test_cache_migration_055_per_migration_goldens",
    "056_codex_quota_recent_read_indexes": "test_cache_migration_056_per_migration_goldens",
    "057_codex_quota_anchor_capture_index": "test_cache_migration_057_per_migration_goldens",
    "058_discovery_source_evidence": "test_cache_migration_058_per_migration_goldens",
    "059_antigravity_accounting": "test_cache_migration_059_per_migration_goldens",
    "060_codex_service_tier": "test_cache_migration_060_per_migration_goldens",
    "061_claude_deferred_incarnation": "test_cache_migration_061_per_migration_goldens",
    "062_codex_quota_occurrences": "test_cache_migration_062_per_migration_goldens",
    "063_codex_capture_exceptions": "test_cache_migration_063_per_migration_goldens",
    "064_codex_hook_probe_indexes": "test_cache_migration_064_per_migration_goldens",
    "065_antigravity_step_call_models": "test_cache_migration_065_per_migration_goldens",
    # ── conversations registry (DB journal redesign spec §7.2) ──
    "001_adopt_schema_version_marker": "test_conversations_migration_001_per_migration_goldens",
    "002_codex_thread_source_inference_replay": "test_conversations_migration_002_per_migration_goldens",
    "003_background_mcp_result_replay": "test_conversations_migration_003_per_migration_goldens",
    "004_codex_find_projection": "test_conversations_migration_004_per_migration_goldens",
    "005_conversation_account_dimension": "test_conversations_migration_005_per_migration_goldens",
    "006_backfill_codex_file_touches": "test_conversations_migration_006_per_migration_goldens",
    "007_codex_find_projection_v2_meta": "test_conversations_migration_007_per_migration_goldens",
    "008_conversation_render_revision": "test_conversations_migration_008_per_migration_goldens",
    "009_conversation_title_staging_and_account_stamps": "test_conversations_migration_009_per_migration_goldens",
    "010_codex_conversation_source_file_identity": "test_conversations_migration_010_per_migration_goldens",
    "011_conversation_latest_meta_indexes": "test_conversations_migration_011_per_migration_goldens",
    "012_codex_conversation_containers": "test_conversations_migration_012_per_migration_goldens",
    "013_conversation_sessions_input_fingerprint": "test_conversations_migration_013_per_migration_goldens",
    "014_discovery_source_evidence": "test_conversations_migration_014_per_migration_goldens",
}

# Golden dir names for conversations migrations carry a ``conversations_``
# prefix (the builder-function/auto-discovery convention uses underscores) so
# the three registries' goldens stay unambiguous in the shared per-migration
# namespace. stats/cache goldens use the bare migration name.
_CONVERSATIONS_GOLDEN_PREFIX = "conversations_"


def _registry_names():
    # The test-injection block registers one REAL extra stats/cache entry
    # when armed (bin/_cctally_db.py). Assert it is OFF so the registries hold
    # exactly the shippable 13/42 — else the guard would demand a golden for an
    # injected migration.
    assert os.environ.get("CCTALLY_MIGRATION_TEST_MODE") != "1", (
        "CCTALLY_MIGRATION_TEST_MODE must be unset for this guard — it injects "
        "extra, golden-less migrations into both registries."
    )
    ns = load_script()
    stats = [m.name for m in ns["_STATS_MIGRATIONS"]]
    cache = [m.name for m in ns["_CACHE_MIGRATIONS"]]
    conv = [m.name for m in ns["_CONVERSATIONS_MIGRATIONS"]]
    return stats, cache, conv


def _golden_dir_names(stats, cache, conv) -> set:
    """The expected per-migration golden dir name for every registered
    migration. stats/cache use the bare migration name; conversations use the
    ``conversations_`` prefix (see ``_CONVERSATIONS_GOLDEN_PREFIX``)."""
    return (
        set(stats)
        | set(cache)
        | {f"{_CONVERSATIONS_GOLDEN_PREFIX}{n}" for n in conv}
    )


def test_registry_counts_are_pinned():
    stats, cache, conv = _registry_names()
    assert len(stats) == EXPECTED_STATS_COUNT, (
        f"stats registry is {len(stats)}, expected {EXPECTED_STATS_COUNT}; a "
        f"new migration landed — bump EXPECTED_STATS_COUNT + add its golden + "
        f"MANIFEST row."
    )
    assert len(cache) == EXPECTED_CACHE_COUNT, (
        f"cache registry is {len(cache)}, expected {EXPECTED_CACHE_COUNT}; a "
        f"new migration landed — bump EXPECTED_CACHE_COUNT + add its golden + "
        f"MANIFEST row."
    )
    assert len(conv) == EXPECTED_CONVERSATIONS_COUNT, (
        f"conversations registry is {len(conv)}, expected "
        f"{EXPECTED_CONVERSATIONS_COUNT}; a new migration landed — bump "
        f"EXPECTED_CONVERSATIONS_COUNT + add its golden + MANIFEST row."
    )


def test_registry_golden_dir_bijection():
    """Every migration has a golden dir (pre+post); every golden dir maps back
    to a registered migration (no orphans)."""
    stats, cache, conv = _registry_names()
    expected_dirs = _golden_dir_names(stats, cache, conv)
    # names disjoint across the three registries (distinct descriptive suffixes,
    # plus the conversations dir prefix).
    assert len(expected_dirs) == len(stats) + len(cache) + len(conv), (
        "two migrations map to the same golden dir — unexpected collision"
    )
    golden_dirs = {p.name for p in PER_MIGRATION_ROOT.iterdir() if p.is_dir()}

    missing = expected_dirs - golden_dirs
    assert not missing, f"migrations without a per-migration golden dir: {sorted(missing)}"
    orphans = golden_dirs - expected_dirs
    assert not orphans, f"orphan golden dirs (no registered migration): {sorted(orphans)}"

    for dname in sorted(expected_dirs):
        d = PER_MIGRATION_ROOT / dname
        assert (d / "pre.sqlite").exists(), f"{dname}: missing pre.sqlite"
        assert (d / "post.sqlite").exists(), f"{dname}: missing post.sqlite"


def test_manifest_covers_every_migration():
    stats, cache, conv = _registry_names()
    registry_names = set(stats) | set(cache) | set(conv)
    assert set(MANIFEST) == registry_names, (
        "MANIFEST is out of sync with the registries — "
        f"missing rows: {sorted(registry_names - set(MANIFEST))}; "
        f"stale rows: {sorted(set(MANIFEST) - registry_names)}"
    )


@pytest.mark.parametrize("migration,module_stem", sorted(MANIFEST.items()))
def test_golden_module_declares_idempotency_covered(migration, module_stem):
    """Each golden test module declares ``IDEMPOTENCY_COVERED = True`` — the
    structural marker that it exercises the handler's second-invocation no-op
    (three different test names are in use across the 25 historical modules, so
    a single-name grep would be vacuous)."""
    mod = importlib.import_module(module_stem)
    assert getattr(mod, "IDEMPOTENCY_COVERED", None) is True, (
        f"{module_stem} (golden for {migration}) must declare "
        f"IDEMPOTENCY_COVERED = True at module level"
    )
