"""Lexical freeze over the stats.db SQL write surface — issue #386, spec §6.3.

**This is explicitly NOT the AC1 proof.** §6.2's authorizer-backed runtime tests
(`tests/test_stats_writer_guard_386.py`) are, because only they can establish
caller lock state and only they can see dynamic SQL. This module is the
*supplementary* freeze: it detects a NEW SQL write site against a stats table
appearing in `bin/`, so an addition has to be a deliberate act that updates this
allowlist rather than a silent one.

Two things it deliberately cannot do, stated so nobody mistakes its green for
more than it is:

1. **It cannot resolve dynamic SQL.** 18 sites build the target from a variable
   (`UPDATE {table}` in the cutover stamp and eight journal folds, `INSERT INTO
   {table}` in `_insert_or_ignore`, migration 011's table rebuild). They are
   counted per file so a change in their number still trips the freeze, but the
   TABLE is invisible to any lexical scan.
2. **It cannot see physical mutation at all** — `os.replace`, `os.rename`,
   `unlink`, `VACUUM`, `PRAGMA user_version`. 12 of the 14 physical mutation
   sites are in that class; they are covered by the opener protocol and the lock
   corrections, not by any hook or scan.

**It MUST scan the extensionless `bin/cctally`.** A `bin/*.py` glob misses it,
and this repo has a recorded incident where exactly that hid a real undercount
into merge review. `test_the_scan_covers_the_extensionless_entry_point` pins it
directly, and `test_scan_would_catch_a_write_added_to_the_extensionless_entry`
proves the scanner reacts to a site placed there.
"""

from __future__ import annotations

import collections
import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parents[1]
BIN = ROOT / "bin"


#: The stats.db table set: the tables `open_db` /
#: `_apply_quota_projection_schema` create, plus the three framework/marker
#: tables. Frozen deliberately — `test_every_frozen_table_is_really_created`
#: fails if one is renamed or dropped, so this list cannot silently rot.
STATS_TABLES = frozenset({
    "weekly_usage_snapshots", "weekly_cost_snapshots", "week_reset_events",
    "five_hour_reset_events", "five_hour_blocks", "five_hour_block_models",
    "five_hour_block_projects", "five_hour_milestones", "percent_milestones",
    "budget_milestones", "projected_milestones", "project_budget_milestones",
    "weekly_credit_floors", "accounts", "journal_cursor",
    "journal_effective_events", "journal_protocol_violations",
    "stats_open_fixups", "schema_migrations",
    "schema_migrations_skipped", "quota_window_blocks",
    "quota_percent_milestones", "quota_threshold_events", "quota_alert_arming",
    "quota_projection_state", "quota_projection_ledger_state",
    # #496 S5b epoch 1009: durable selector state plus the reserved
    # incomplete-quota-projection gate.
    "journal_selector_state", "journal_selector_batches",
    "journal_selector_batch_records", "stats_quota_projection_state",
    # #750 S3 epoch 1013: the transactional reset-to-zero debounce state that
    # replaced the filesystem marker. Its writes are DML on a stats table and
    # therefore belong under this guard.
    "weekly_reset_debounce_state",
    # #769 S2 epoch 1014: the source-local five-hour credit confirmation
    # state. Same class as the debounce state above — disposable operational
    # state, but its writes are DML on a stats table and therefore belong
    # under this guard.
    "five_hour_credit_confirmation_state",
    # #661 S2 epoch 1011 created the table and #750 S2 taught the emitter its
    # identity, but neither added it here, so its three write sites sat
    # outside this freeze for two epochs (#768). It is an ordinary stats
    # table — `open_db` creates it and the journal fold writes it — and it
    # joins with NO exemption.
    "meter_rate_change_events",
    # #825/#832 epoch 1018: the disposable admission summary (spec section 8).
    # Ingest extends it inside `_run_cycle`'s BEGIN IMMEDIATE and the rebuild
    # writes it into its private scratch, so it joins the freeze from its
    # first epoch rather than repeating #768.
    "journal_admission_summary",
    # #956 class 2 (epoch 1021, spec 4.6.3): the five-hour block-opening fact,
    # a harvest family written by the creating cycle inside `_run_cycle`'s
    # BEGIN IMMEDIATE and by the fold into a rebuild's private scratch. It
    # joins the freeze from its first epoch, like the admission summary above.
    "five_hour_block_openings",
    # #943 epoch 1021 (spec 4.2.2): the five-hour credit boundary companion,
    # a harvest family the confirm leg writes inside `_run_cycle`'s BEGIN
    # IMMEDIATE and the generic fold writes into a rebuild's private scratch.
    # It shipped outside this freeze in its first epoch (I2) and joins here
    # with NO exemption.
    "five_hour_credit_boundaries",
    # #876 epoch 1026 (spec 4.1, 4.5): the close-rule row and the membership
    # of window-end closes, written inside `_run_cycle`'s BEGIN IMMEDIATE and
    # into a rebuild's or replay's private scratch.
    "five_hour_close_rule",
    "five_hour_block_members",
    # #825/#832 epoch 1018 (spec 5.6 item 9): the outcome quarantine — the
    # trigger log, the whole-prefix envelope and the per-account
    # certificates. Ingest writes them inside `_run_cycle`'s BEGIN IMMEDIATE
    # and the rebuild into its private scratch, so they join the freeze from
    # their first epoch.
    "outcome_quarantine_triggers",
    # #948 epoch 1023: the per-axis recovery barrier's tables replace the
    # envelope and the certificates.
    "outcome_quarantine_episodes",
    "outcome_quarantine_bounds",
    "outcome_quarantine_axis_state",
    # #825/#832 Task 4.0 (epoch 1018): the snapshot-suppression tombstone. Its
    # only writer is `trg_usage_snapshot_suppression`, so it is written inside
    # whatever DELETE fires the trigger — every one of which already runs in a
    # sanctioned scope — and created by `open_db` under the open-time guard.
    "usage_snapshot_suppressions",
    # #797/#823/#840 epoch 1019 (spec 4.3 D8): the provider-sample projection
    # and the reviewed weekly decision projection that resolves a sample's
    # weekly eligibility. Ingest writes both inside `_run_cycle`'s BEGIN
    # IMMEDIATE (the pipeline and the op fold), the rebuild into its private
    # scratch, so they join the freeze from their first epoch.
    "claude_oauth_samples",
    "claude_weekly_observation_decisions",
})

#: The SQL verb pattern. It matches the VERB alone and resolves the target from
#: a following window, because the plan's original `UPDATE [a-z_]+ +SET` form
#: requires the table and `SET` on one physical line and therefore MISSES three
#: of the four `UPDATE five_hour_blocks` statements in `bin/_cctally_record.py`.
_VERB = re.compile(
    r"\b(?:INSERT\s+(?:OR\s+(?:IGNORE|REPLACE|ABORT|FAIL|ROLLBACK)\s+)?INTO"
    r"|REPLACE\s+INTO"
    r"|UPDATE(?:\s+OR\s+\w+)?"
    r"|DELETE\s+FROM"
    r"|CREATE\s+(?:UNIQUE\s+)?(?:TEMP\s+|TEMPORARY\s+)?(?:TABLE|INDEX|VIEW|TRIGGER)"
    r"(?:\s+IF\s+NOT\s+EXISTS)?"
    r"|DROP\s+(?:TABLE|INDEX|VIEW|TRIGGER)(?:\s+IF\s+EXISTS)?"
    r"|ALTER\s+TABLE)\b",
    re.IGNORECASE,
)
#: The target, with an optional schema qualifier consumed rather than captured.
#: `_publish_generation_in_place` writes `main.`-qualified statements while its
#: scratch is attached as `src`, and without this the scan resolved every one of
#: them to the literal `main` — so a write to a FROZEN table was invisible
#: purely because it named its schema (#496 S5b: the generation-identity UPDATE
#: on `journal_selector_state` was the first such write to a frozen table).
#:
#: The qualifier alternatives are the schema NAMES this codebase attaches under,
#: and `cache_db` belongs there because `ATTACH DATABASE ? AS cache_db` creates
#: it — `bin/_cctally_cache.py` writes `INSERT OR IGNORE INTO cache_db.{table}`.
#: `re.IGNORECASE` matches `_VERB`, which has always had it: SQL keywords and
#: schema names are case-insensitive, so a `MAIN.`-qualified write would
#: otherwise resolve to the literal `MAIN`.
_NAME = re.compile(
    r"[\s\"']*(?:(?:main|temp|src|cache_db)\s*\.\s*[\s\"']*)?"
    r"([A-Za-z_][A-Za-z0-9_]*|\{[A-Za-z_][A-Za-z0-9_.\[\]']*\})",
    re.IGNORECASE,
)

#: The frozen surface: {source file: {stats table: number of write sites}}.
#: A new write site changes a count; a write against a stats table from a NEW
#: module adds a key. Counts, not line numbers, so ordinary refactoring does not
#: churn this file.
FROZEN_WRITE_SITES = {
    "_cctally_core.py": {
        "accounts": 1,
        "budget_milestones": 1,
        "five_hour_block_models": 1,
        "five_hour_block_projects": 1,
        # #956 class 2: the opening fact's CREATE TABLE.
        "five_hour_block_openings": 1,
        "five_hour_blocks": 1,
        # #943: the boundary companion's CREATE TABLE.
        "five_hour_credit_boundaries": 1,
        # #876: the two window-end tables' CREATE TABLE.
        "five_hour_close_rule": 1,
        "five_hour_block_members": 1,
        # #825/#832 Task 4.0: the CREATE TABLE plus the
        # `trg_usage_snapshot_suppression` body's UPDATE, which points a
        # milestone at the 0 "no snapshot row" sentinel when the snapshot it
        # names is deleted. The trigger fires only inside the stale-replica
        # removals and the suppression appliers, all of which already hold a
        # sanctioned scope.
        "five_hour_milestones": 2,
        "five_hour_reset_events": 1,
        "journal_admission_summary": 1,
        "journal_cursor": 2,
        "outcome_quarantine_axis_state": 1,
        "outcome_quarantine_bounds": 1,
        "outcome_quarantine_episodes": 1,
        "outcome_quarantine_triggers": 1,
        "journal_effective_events": 1,
        "journal_protocol_violations": 1,
        # #496 S5b epoch 1009: the four `CREATE TABLE IF NOT EXISTS` statements
        # in `open_db`'s stats schema block. They run under
        # `stats_open_time_guard` (maintenance EX + `stats_write_scope
        # ("open-time")`) like every other table there.
        "journal_selector_batch_records": 1,
        "journal_selector_batches": 1,
        "journal_selector_state": 1,
        "stats_quota_projection_state": 1,
        # #768: the `CREATE TABLE IF NOT EXISTS meter_rate_change_events`
        # in `_apply_quota_projection_schema`. Epoch 1011 created the table
        # and epoch 1012 widened it, but it never joined `STATS_TABLES`, so
        # this statement sat outside the freeze. Both callers are R2:
        # `open_db` runs it inside `stats_open_time_guard` (maintenance EX
        # + `stats_write_scope("open-time")`), and stats migration 013
        # reaches it through the dispatcher inside that same block.
        "meter_rate_change_events": 1,
        # #825/#832 Task 4.0: the CREATE TABLE plus the trigger body's UPDATE
        # (see `five_hour_milestones` above).
        "percent_milestones": 2,
        "project_budget_milestones": 1,
        "projected_milestones": 1,
        "quota_alert_arming": 1,
        "quota_percent_milestones": 1,
        # #825/#832 Task 4.0: the CREATE TABLE and the trigger body's
        # `INSERT OR IGNORE`, the tombstone's only writer.
        "usage_snapshot_suppressions": 2,
        # public #5: the `CREATE TABLE IF NOT EXISTS` for the incremental
        # projector's own state, inside `_apply_quota_projection_schema` — which
        # runs under `stats_open_time_guard` (maintenance EX +
        # `stats_write_scope("open-time")`), the sanctioned first-open scope.
        "quota_projection_ledger_state": 1,
        "quota_projection_state": 3,
        "quota_threshold_events": 1,
        "quota_window_blocks": 1,
        # #750 S3 epoch 1013: two. The `CREATE TABLE IF NOT EXISTS`, plus the
        # `DROP TABLE` inside `_rebuild_retired_week_reset_uniqueness`, which
        # rebuilds the one table without its retired table-level UNIQUE. It
        # runs inside `_apply_schema`'s `stats_open_time_guard` block — the R2
        # first-open / legacy / epoch regime, maintenance EXCLUSIVE plus
        # `stats_write_scope("open-time")` — like every other statement there.
        "week_reset_events": 2,
        # #750 S3 epoch 1013: the `CREATE TABLE IF NOT EXISTS` for the
        # debounce state, in the same guarded block.
        "weekly_reset_debounce_state": 1,
        # #769 S2 epoch 1014: the `CREATE TABLE IF NOT EXISTS` for the
        # source-local five-hour confirmation state, in that same guarded
        # block — `_apply_schema` under `stats_open_time_guard` (maintenance
        # EXCLUSIVE plus `stats_write_scope("open-time")`).
        "five_hour_credit_confirmation_state": 1,
        # #797/#823/#840 epoch 1019: the two projection tables' `CREATE TABLE
        # IF NOT EXISTS`, in the same guarded block (the samples indexes
        # resolve to their index names, not the table).
        "claude_oauth_samples": 1,
        "claude_weekly_observation_decisions": 1,
        "weekly_cost_snapshots": 1,
        "weekly_credit_floors": 1,
        "weekly_usage_snapshots": 2,
    },
    "_cctally_db.py": {
        "budget_milestones": 5,
        "five_hour_block_models": 4,
        "five_hour_block_projects": 4,
        "five_hour_blocks": 4,
        "five_hour_milestones": 7,
        "percent_milestones": 7,
        "projected_milestones": 1,
        # #1215 cache owners withdraw a stale 060 stamp before schema repair.
        "schema_migrations": 9,
        "schema_migrations_skipped": 4,
        "week_reset_events": 1,
        "weekly_cost_snapshots": 2,
        "weekly_usage_snapshots": 2,
    },
    # #956 class 1: `project_open_block_end` (one `UPDATE five_hour_blocks`
    # and a replace-all DELETE + INSERT per child table) and the rebuild's
    # `_materialize_open_candidate` INSERT join the legacy backfill's sites.
    # The projection is reached from `maybe_update_five_hour_block` (moved out
    # of `bin/_cctally_record.py`, which loses its child-table pair) inside
    # `_run_cycle`'s ingest scope, and from `_backfill_five_hour_blocks` in a
    # rebuild's or completion's private scratch under its maintenance scope.
    # #876: the projection's one UPDATE became two on the same connection, the
    # end columns and `store_open_block_accounting`, which a window-end close
    # also calls inside `_run_cycle`'s transaction.
    "_cctally_five_hour.py": {
        "five_hour_block_models": 3,
        "five_hour_block_projects": 3,
        "five_hour_blocks": 4,
        "schema_migrations": 1,
    },
    "_cctally_five_hour_close.py": {
        # #876: `project_close_rule`'s first-marked insert.
        "five_hour_close_rule": 1,
        # `_close_block`'s one UPDATE, on `ctx.conn` inside `_run_cycle`'s
        # BEGIN IMMEDIATE (R1), and `apply_retained_close`'s, which runs only
        # in a replay's private scratch database.
        "five_hour_blocks": 2,
        # `replace_block_members`: a DELETE and an upsert, called wherever a
        # close's child rows are replaced, in that caller's regime.
        "five_hour_block_members": 2,
    },
    # #496 S5b: `_write_selector_state` replaced `_write_effective_metadata`
    # outright — the rebuild was that function's only caller, so it was deleted
    # rather than left dead. The two legacy tables keep a DELETE+INSERT pair
    # (now the selector writer's) and the three selector tables arrive with one
    # pair apiece. All five run inside `rebuild_stats_index`'s phase-1
    # `BEGIN IMMEDIATE`, under whatever sanctioned scope the rebuild holds.
    # #496 S5b Stage 2 adds `_write_selector_delta`, which advances durable
    # selector state inside the ingest cycle's existing `BEGIN IMMEDIATE`. It
    # contributes one upsert per table rather than a whole-table replace:
    # `journal_effective_events` holds one row per event id, and rewriting all
    # of them on every status-line tick would trade the read this session
    # removes for a write of the same size. Only `journal_protocol_violations`
    # also gets a DELETE, because it is the only group whose fold WITHDRAWS
    # rows.
    "_cctally_journal.py": {
        "accounts": 8,
        # #956 class 2 adds three: `_materialize_opened_block`'s INSERT OR
        # IGNORE of the open block an opening describes (reached only through
        # the `five_hour_block_open` applier: live step 4a's crash replay in
        # the ingest transaction, a rebuild's or a scratch replay's fold), and
        # the opening's coupled convergence `UPDATE` and removal `DELETE`
        # (`_converge_opened_block` from `_converge_row_from_effective`, live
        # in the ingest transaction or on a completion scratch;
        # `_remove_opened_block` from `_delete_scratch_row`, scratch only).
        "five_hour_blocks": 4,
        # #956 class 2: `_remove_opened_block` points the removed block's
        # milestones at the `block_id = 0` sentinel, on a completion scratch.
        "five_hour_milestones": 1,
        # #825/#832: `_write_admission_summary`'s INSERT OR REPLACE, reached
        # from the ingest cycle transaction and the rebuild scratch.
        "journal_admission_summary": 1,
        "journal_cursor": 1,
        "journal_effective_events": 5,
        # Four: `_replace_protocol_violations`' DELETE + INSERT pair — the ONE
        # whole-set writer of this table, shared by the rebuild's
        # whole-generation write and the live path's full-prefix fallback — plus
        # the delta writer's upsert and its scoped per-fingerprint DELETE. Two
        # derivations of these rows is how the fallback ended up writing four
        # columns where the kernel writes five. The DELETE is this table's alone:
        # a phase-2 verdict is re-derived on every pass and a later record can
        # WITHDRAW one, and `_check_journal_protocol` FAILs `doctor` over
        # whatever the table holds.
        "journal_protocol_violations": 4,
        "journal_selector_batch_records": 3,
        "journal_selector_batches": 3,
        # Four: the selector writer's DELETE+INSERT pair, the delta writer's
        # upsert, and the UPDATE that stamps the generation identity inside
        # `_publish_generation_in_place`'s transaction — the same one that
        # installs the rows and writes `stats_publication_stamp`, so content
        # and identity commit together. The single-row table needs no removal.
        # #949 made it FIVE: `_stamp_replace_scratch` writes the same identity
        # into a replace publication's closed scratch, in the one transaction
        # that writes its `stats_publication_stamp`, before `os.replace` makes
        # it live — under the publishing rebuild's own scope.
        "journal_selector_state": 5,
        # Two, both #768 and both R1. `_insert_meter_rate_change`
        # contributes the `INSERT OR IGNORE` and
        # `_backfill_meter_rate_change_evidence` the COALESCE `UPDATE`,
        # which only that insert calls. Both are reached through the
        # `_apply_meter_rate_change` fold applier and through
        # `record_meter_rate_change` at the step-4b rate-change leg of
        # `_run_cycle`, so both run on `ctx.conn` inside the ingest
        # `BEGIN IMMEDIATE` under `stats_write_scope("ingest",
        # ingest_lock=True)`. The backfill stays a SEPARATE statement
        # rather than an `ON CONFLICT DO UPDATE` because the insert
        # returning `rowcount == 1` is the notification predicate;
        # folding them would re-fire a notification for every replayed
        # duplicate.
        "meter_rate_change_events": 2,
        "quota_alert_arming": 2,
        # Two, both in `_apply_quota_threshold_event`: the natural-key UPSERT
        # (#416 spec §7.2) and, since #1145 S2 §6.12, a plain `INSERT OR
        # IGNORE` taken only for `source = 'antigravity'`, so a later event
        # under the same key never rewrites the first, delivered decision.
        # The applier is reached only through `_apply_evt`: live, on
        # `ctx.conn` inside `_run_cycle`'s `BEGIN IMMEDIATE` under
        # `stats_write_scope("ingest", ingest_lock=True)`; on a rebuild or
        # rederive, against its private scratch index under that
        # maintenance scope. The second statement adds no call path.
        "quota_threshold_events": 2,
        # Two, both #496 S5b §4.7 and both sanctioned. `_write_quota_projection_
        # state`'s upsert runs in the rebuild's second stats transaction, under
        # the maintenance exclusive that rebuild already holds, in the SAME
        # transaction that materializes the projection the flag describes.
        # `_rematerialize_and_clear_projection_gate`'s UPDATE runs inside
        # `stats_open_time_guard(live=True)`, which is the maintenance-exclusive
        # regime, in the same transaction that re-materializes the projection —
        # so a crash between them cannot leave a cleared flag over a projection
        # that was never rewritten.
        "stats_quota_projection_state": 2,
        # Two: the `weekly_credit_effects` applier's floor-suppression DELETE,
        # and (#943 F-I1-1) `_apply_op_weekly_credit_floor`'s slot take-over
        # UPDATE, which lets a `--force` op at the replaced floor's own second
        # own that slot. Both are reached only through the fold appliers
        # (`_apply_evt` and the op fold), so live they run on `ctx.conn`
        # inside `_run_cycle`'s `BEGIN IMMEDIATE` under
        # `stats_write_scope("ingest", ingest_lock=True)`, and on rebuild and
        # rederive against their private scratch under the maintenance and
        # rederive scopes.
        "weekly_credit_floors": 2,
        # #825/#832 fix round K14b (spec 4.7 revision 6) added one; fix
        # round K15 made it TWO. `_apply_reset_with_suppression` applies a
        # five-hour credit's `suppression` list (the whole stale-replica
        # band) with an UPDATE that clears only the five-hour fields of an
        # UNHELD row and a DELETE that removes a HELD row, both by
        # `journal_id`; every other suppression kind keeps the dynamic
        # `DELETE FROM {supp_table}` beside them. Reached only through
        # `_apply_evt`, so live they run on `ctx.conn` inside `_run_cycle`'s
        # `BEGIN IMMEDIATE` under `stats_write_scope("ingest",
        # ingest_lock=True)`, and on rebuild and rederive against their
        # private scratch index under the maintenance and rederive scopes,
        # exactly as the suppression DELETE they replace for this kind.
        # Fix round K16b (spec 4.7 revision 7): TWO became FOUR.
        # `_retire_weekly_effects` replays a weekly stale-replica suppression
        # (`week_reset` through `_apply_reset_with_suppression`, and the
        # stale-replica effects of `weekly_credit_effects` through
        # `_apply_weekly_credit_effects`) with an UPDATE that makes a named
        # unheld row carrying its own five-hour reading weekly-held and a
        # DELETE that removes a row keeping no evidence on either axis, both
        # by `journal_id`, in place of the dynamic DELETE for those kinds.
        # Reached only through `_apply_evt`, in exactly the same scopes.
        "weekly_usage_snapshots": 4,
    },
    "_cctally_milestones.py": {
        "budget_milestones": 3,
        "percent_milestones": 1,
        "project_budget_milestones": 2,
        "projected_milestones": 1,
        "weekly_cost_snapshots": 1,
    },
    # public #5 raised four of these by one: the SCOPED sweep is a second
    # statement per child table alongside the whole-root one it did not replace,
    # and `quota_projection_state` gained the DELETE that retires an account
    # partition the projection no longer names.
    # #825/#832 spec 5.6 item 9: the outcome-quarantine fold's persistence.
    # #797/#823/#840 epoch 1019: `project_sample`'s INSERT OR IGNORE (live
    # ingest and the scratch replays through `_pipeline_claude_usage`, the
    # rebuild through `RebuildProjector`) and the reviewed weekly decision
    # fold applier's upsert.
    "_cctally_oauth_samples.py": {
        "claude_oauth_samples": 1,
        "claude_weekly_observation_decisions": 1,
    },
    # #948: episodes upsert, bounds (scope, meta and control rows, and the
    # control row's removal) and the current generation's axis state.
    "_cctally_quarantine.py": {
        "outcome_quarantine_axis_state": 1,
        "outcome_quarantine_bounds": 4,
        "outcome_quarantine_episodes": 1,
        "outcome_quarantine_triggers": 1,
    },
    "_cctally_quota.py": {
        "quota_alert_arming": 2,
        "quota_percent_milestones": 3,
        "quota_projection_ledger_state": 1,
        "quota_projection_state": 2,
        "quota_threshold_events": 4,
        "quota_window_blocks": 3,
    },
    "_cctally_record.py": {
        # #956 class 2: `_insert_five_hour_block_opening`, called by
        # `maybe_update_five_hour_block` when it creates a block, on `ctx.conn`
        # inside `_run_cycle`'s BEGIN IMMEDIATE (R1) or a scratch replay.
        "five_hour_block_openings": 1,
        # #876: `maybe_update_five_hour_block`'s two close sweeps became one
        # UPDATE over the transition set it already read.
        "five_hour_blocks": 4,
        # #943: the boundary companion's `INSERT OR IGNORE` in
        # `detect_reset_and_credit`'s five-hour confirm leg, run only when
        # the credit INSERT took effect, on `ctx.conn` inside `_run_cycle`'s
        # BEGIN IMMEDIATE (R1) or a scratch replay.
        "five_hour_credit_boundaries": 1,
        # #956 class 2 adds one: the creating cycle re-links the window's
        # `block_id = 0` milestones to the block it just created, in the same
        # regime as the opening above.
        "five_hour_milestones": 3,
        "five_hour_reset_events": 1,
        "percent_milestones": 1,
        "project_budget_milestones": 1,
        "projected_milestones": 1,
        "week_reset_events": 2,
        "weekly_credit_floors": 1,
        # #750 S3: the debounce ARM upsert and the CLEAR delete. Both run on
        # `ctx.conn` inside `_run_cycle`'s `BEGIN IMMEDIATE` while
        # `run_stats_ingest` holds maintenance-shared and `journal.ingest.lock`
        # — the R1 steady-state regime — reached through
        # `detect_reset_and_credit` and `_apply_credit`.
        "weekly_reset_debounce_state": 2,
        # #769 S2 epoch 1014: both inside `_write_five_hour_source_state` —
        # the upsert that advances one contributor's baseline or arms its
        # descent, and the DELETE that retires that contributor's rows for
        # earlier windows so the table stays proportional to live state. Both
        # run on `ctx.conn` inside `_run_cycle`'s `BEGIN IMMEDIATE` while
        # `run_stats_ingest` holds maintenance-shared and
        # `journal.ingest.lock` — the R1 steady-state regime — reached through
        # `detect_reset_and_credit`.
        "five_hour_credit_confirmation_state": 2,
        # #834 S1 (#835): SIX became FIVE. The stale-replica removal ran a
        # `DELETE ... WHERE id IN (...)` at two call sites —
        # `_fire_in_place_credit`'s pivot 2 and `_apply_credit`'s inline step 4c —
        # and both now call `_delete_doomed_snapshot_rows`, one statement over the
        # shared band predicate. The scope is unchanged, because the helper
        # executes on the CALLER's connection: pivot 2 still runs on `ctx.conn`
        # inside `_run_cycle`'s `BEGIN IMMEDIATE` under
        # `stats_write_scope("ingest", ingest_lock=True)`, and the inline path
        # still runs inside its caller's transaction. The collapse was made for
        # two reasons other than the count: a predicate deletion evaluates the
        # band at DELETION time, so a row entering it between classification and
        # deletion cannot escape, and it takes four parameters whatever the
        # population. See docs/journal-gotchas.md, R1 section.
        #
        # #825/#832 fix round K14b: FIVE became SIX. `detect_reset_and_credit`'s
        # five-hour credit retires the five-hour fields of every UNHELD stale
        # replica with one UPDATE before the unchanged DELETE removes the held
        # ones (fix round K15: under every fold policy, no longer only policy
        # 1). It runs on the caller's connection right beside that DELETE:
        # `ctx.conn` inside `_run_cycle`'s `BEGIN IMMEDIATE` under
        # `stats_write_scope("ingest", ingest_lock=True)`.
        #
        # Fix round K15: SIX became SEVEN. Because the retirement now runs for
        # historical stores too, it is two literal UPDATEs on one branch:
        # `AND weekly_observation_held = 0` where the column exists, and the
        # unfiltered band where a hand-built pre-1015 fixture store lacks it
        # (such a store holds no held row, so the populations are identical).
        # Same connection, same transaction, same scope as above.
        # Fix round K16b (spec 4.7 revision 7): SEVEN became EIGHT.
        # `_delete_doomed_snapshot_rows` (the weekly credit's stale-replica
        # cleanup, both the automatic pivot 2 and `record-credit`'s inline
        # step 4c) first runs one UPDATE over the same band that makes every
        # band row carrying its own five-hour reading weekly-held, so the
        # band DELETE beside it removes only rows keeping no evidence on
        # either axis. It executes on the caller's connection, in exactly the
        # regime of that DELETE.
        "weekly_usage_snapshots": 8,
    },
    "_cctally_store.py": {
        "stats_open_fixups": 2,
    },
    "_cctally_weekrefs.py": {
        "week_reset_events": 3,
    },
    # Fixture tooling. Spec §3.2 excludes it from the CALL-PATH enumeration on
    # target-path provenance (it only ever builds scratch DBs, never DB_PATH),
    # but it is kept in the LEXICAL freeze because keeping it costs nothing and
    # a new write here is still worth seeing.
    #
    # #620 S3 added `create_conversations_db`, a third scratch-DB builder
    # beside `create_stats_db` and `create_cache_db`. It contributes two
    # `schema_migrations` sites (the CREATE and the stamping INSERT) and one
    # `schema_migrations_skipped` site (the CREATE), all against a fixture
    # file it has just created — the same provenance §3.2 excludes.
    "_fixture_builders.py": {
        "accounts": 3,
        "budget_milestones": 1,
        "five_hour_block_models": 1,
        "five_hour_block_projects": 1,
        "five_hour_blocks": 1,
        "five_hour_milestones": 1,
        "five_hour_reset_events": 1,
        "percent_milestones": 1,
        "project_budget_milestones": 1,
        "projected_milestones": 1,
        "schema_migrations": 6,
        "schema_migrations_skipped": 3,
        "week_reset_events": 2,
        "weekly_cost_snapshots": 3,
        "weekly_credit_floors": 1,
        # #750 S3: 3 -> 2. `seed_weekly_usage_snapshot` used to branch on
        # `account_key` and carry one whole literal INSERT per branch; adding
        # `journal_id` would have made that four branches, so the two literals
        # collapsed into one statement whose COLUMN LIST is built in Python.
        # The count moves and nothing else does: the statement still names
        # `weekly_usage_snapshots` literally, so it stays a resolved site here
        # rather than becoming a dynamic one (`FROZEN_DYNAMIC_SITES` is
        # unchanged), and `_fixture_builders.py` is outside
        # `test_accounts_writer_audit.AUDITED_MODULES`, which reads column
        # lists and audits production writers only.
        "weekly_usage_snapshots": 2,
    },
}

#: Dynamic-SQL sites per file — the target is a variable, so only the COUNT can
#: be frozen. `bin/cctally` carries none.
#:
#: Two of these arrived with the schema-qualifier fix in `_NAME`, not with new
#: code: `_cctally_cache.py`'s `INSERT OR IGNORE INTO main.{table}` and
#: `_cctally_journal.py`'s `INSERT INTO main."{name}" SELECT * FROM src."{name}"`
#: were both resolving to the literal `main` and counting as neither a frozen
#: table nor a dynamic target.
#: #769 S3 raised `_cctally_cache.py` from 1 to 10. Nine of the new sites name
#: a TABLE this session parameterised on purpose: `_recompute_conversation_sessions`
#: and `_fill_conversation_sessions_filter_columns` gained a `target` so a
#: rebuild can derive its rollup into `conversation_sessions_staging` and leave
#: the live table alone until the publish (#752), `_ai_title_upsert_sql` builds
#: the same statement for the live table or its staging twin, and
#: `sync_claude_conversations` names the title table it is writing plus the
#: chunked stale-source-file cleanup. Every one of them substitutes a name from
#: a fixed pair chosen in this module, never a caller-supplied string, and the
#: staging names are declared in `CONVERSATIONS_REDERIVABLE_OBJECTS`.
#: #825/#832 fix round E raised `_cctally_journal.py` from 9 to 10:
#: `_delete_scratch_row` removes a tombstoned row from a derivation-completion
#: scratch projection (never the live index); its table is a journal family's
#: own, from `_HARVEST_SPECS`/`_EVT_SPECS`.
#: #956 class 2 raised it from 10 to 11: `_remove_opened_block` deletes a
#: tombstoned opening's open block's child rows from each `_BLOCK_CHILDREN`
#: table (the fixed `five_hour_block_models`/`five_hour_block_projects` pair
#: declared in that module), reached only from `_delete_scratch_row` on a
#: derivation-completion scratch projection.
# #968 adds four cursor UPDATE sites (_mark, _adopt, and _apply's
# unverified/accepted-EOF branches) and two fixed TEMP-view DROP/CREATE sites.
# The real-store authorizer regression in test_codex_container_transitions
# observes all six on both stores, restricts targets and proves zero stats-main
# writes; docs/journal-gotchas.md records the negative reachability audit.
# #970 adds one: `_adopt_codex_container_location`'s location-only
# `UPDATE {table} SET container_path=?` over the same `_VERIFY_TABLES` pair
# (any other table raises before SQL);
# test_location_adoption_writes_only_its_cursor_table observes it on both
# stores with an SQLite authorizer and proves zero stats-main writes.
# #1050 adds `_lib_stats_content_revision.py`'s five: the three `CREATE
# TRIGGER {TRIGGER_PREFIX}{table}_<op>` builders of `_trigger_sql` (the trigger
# names come from the kernel's fixed `TRACKED_TABLES`, never a caller) and the
# two `_install` drops, of the kernel's own prefixed triggers and of its one
# named index. They run only inside `ensure_stats_content_revision`, under
# `stats_open_time_guard` (the sanctioned open-time write scope), and
# `tests/test_stats_content_revision.py` reaches each through a real install
# and repair.
# #1068 adds three to `_cctally_cache.py`. `_fill_conversation_sessions_filter_columns`
# stamps a certified row's `UPDATE {target} SET input_fingerprint`, where
# `target` is the same fixed live/staging rollup pair as its other writes.
# `_rewrite_temp_rollup_in_key_order`'s `DELETE FROM temp.{table}` and
# `INSERT INTO temp.{table}` rewrite a fixed TEMP rollup table
# (`conversation_sessions` or `codex_conversation_rollups`) on the
# account-scoped reader connection, which is opened `mode=ro` with no stats.db
# attachment, so it can write TEMP objects only.
# test_conversation_account_dimension's scoped reuse tests reach both
# helpers. Neither can write stats main.
# #1041 adds one to `_cctally_cache.py`: `_write_conversation_fts_merge_options`'
# `INSERT INTO main.{table}({table}, rank)` writes an FTS5 option command
# (`automerge`, `crisismerge`) into one of the hardcoded
# `CONVERSATION_FTS_TABLES` on the conversation sync's connection, whose `main`
# is conversations.db, so it cannot write stats main.
# test_conversation_fts_merge_policy observes it with an SQLite authorizer: its
# only direct INSERTs are into those three tables.
# #1094 adds `_lib_conversation_fts_integrity.py`'s four: the guard install's
# `DROP TRIGGER IF EXISTS temp.{name}` and `CREATE TEMP TRIGGER IF NOT EXISTS
# {name}` (names from the fixed `cctally_fts_guard_` prefix and the hardcoded
# `CONTENT_TABLES`), `conversation_fts_command`'s `INSERT INTO
# {table}({table})` FTS5 command (`rebuild`, `delete-all`) and the rank-1
# check's `INSERT INTO {fts}({fts}, rank)` `integrity-check`, both over the
# three hardcoded conversation FTS tables. Every one runs on a conversations
# connection, whose `main` is conversations.db, or in its TEMP schema.
# test_seeded_stale_posting_is_detected_and_repaired observes the step's
# connection with an SQLite authorizer: no database is attached to it, and
# every write lands in `main` or `temp`.
# #862 adds four to `_cctally_db.py`, all migration 054 DDL: `_rm_trigger`'s
# `DROP TRIGGER IF EXISTS {name}` and `CREATE TRIGGER {name}` (names built
# from the fixed `ACCOUNTING_FED_TABLES` stems, each `ON` one of those base
# tables), and `_apply_accounting_read_models`' recreate loop's `DROP TRIGGER
# IF EXISTS {name}` / `DROP TABLE IF EXISTS {name}` over the fixed
# `ACCOUNTING_READ_MODEL_TRIGGERS` / `ACCOUNTING_READ_MODEL_TABLES`. All run
# on a cache.db connection. The trigger bodies write only 054 tables, which
# test_codex_container_transitions' authorizer tests observe by origin.
# #862 adds six more in the incremental read-model runtime, all on the owner's
# cache.db connection. `_cctally_read_model_apply.py`'s five: `Table`'s
# in-place `DELETE FROM {self.name}` and `UPDATE {self.name} SET …`, its
# versioned `UPDATE {self.name} SET v_to`, its `INSERT INTO {self.name}`
# (`name` is one of the module's fixed versioned projection tables) and
# `_collect_table`'s `DELETE FROM {table}` over `VERSIONED_TABLES`.
# `_cctally_read_model_owner.py`'s one: the retiring-generation collection's
# `DELETE FROM {table}` over the 054 `ACCOUNTING_READ_MODEL_TABLES`.
# test_read_model_oracle's
# test_owner_and_applier_write_only_cache_db_read_model_tables reaches all
# six under an SQLite authorizer: nothing is attached to the connection,
# and every write lands in a 054 table or `cache_meta` of cache.db.
# #862 §1 F3.9 Q8 replaced F1.6's TEMP overlay (five sites in
# `_PagePreparer._overlay`) with a direct page's pending map, adding three to
# `_cctally_read_model_owner.py`, all in `_table_shape` over one page table `T`
# of `ReadModelApplier.page_tables` (`ACCOUNTING_VERSIONED_TABLES`, the 054
# versioned read-model tables of cache.db): the installation statements
# `PageRows.plan` hands the owner's cache.db connection, `INSERT INTO main.T`
# (one row or a chunk), `DELETE FROM main.T WHERE <key> = ?` and the
# `UPDATE main.T SET` prefix of an update of the changed columns. The
# preparation connection writes nothing. None writes stats.db. The oracle
# world's bootstrap installs its pages this way, under
# test_owner_and_applier_write_only_cache_db_read_model_tables' authorizer.
# #1175 adds six to `_cctally_read_model_owner.py`, the one-statement page
# installation on the owner's cache.db connection. Three are the generated
# trigger's body statements (`_trigger_statements`): `DELETE FROM {target}`,
# `UPDATE {target} SET` and `INSERT INTO {target}`, where `target` is the
# unqualified `"T"` for a page table `T` of `ReadModelApplier.page_tables`
# (the 054 `ACCOUNTING_VERSIONED_TABLES`): a trigger body cannot qualify its
# write targets, so the installer refuses a TEMP object shadowing one
# (#1175 P4); only the trigger's reads say `main.`. Three are the TEMP
# staging writes
# (`_stage_plan`): `DELETE FROM {stage}` and the chunked and per-row
# `INSERT INTO {stage}`, where `stage` is a reserved
# `temp."_cctally_rmi_s_<table>_<digest>"` table. None writes stats.db; the
# extended authorizer test admits the TEMP writes by reserved name only and
# observes every `main` write inside an installation with the reserved
# trigger as its origin.
FROZEN_DYNAMIC_SITES = {
    "_cctally_cache.py": 21,
    "_cctally_db.py": 13,
    "_cctally_journal.py": 11,
    "_cctally_read_model_apply.py": 5,
    "_cctally_read_model_owner.py": 10,
    "_cctally_store.py": 1,
    "_lib_conversation_fts_integrity.py": 4,
    "_lib_stats_content_revision.py": 5,
}


def _runtime_sources():
    """Every runtime source the freeze covers.

    `bin/cctally` is yielded FIRST and explicitly: it is extensionless, so a
    `bin/*.py` glob does not match it. `bin/build-*` fixture builders are
    excluded per spec §3.2.
    """
    yield BIN / "cctally"          # extensionless — a bin/*.py glob MISSES this
    for p in sorted(BIN.glob("*.py")):
        if not p.name.startswith("build-") and not _is_sql_data_only(p):
            yield p


# #825/#832 spec 5.6 item 6: the access-contract registry holds the SQL TEXT
# of every registered strict-path access as DATA (its fingerprints), never
# executed. It is skipped only while it contains no `execute(` call at all;
# the moment it gains one, it is scanned like any other source.
def _is_sql_data_only(path) -> bool:
    return (path.name == "_lib_detector_access_registry.py"
            and "execute(" not in path.read_text(encoding="utf-8"))


def _scan_text(text: str):
    """(Counter of stats-table write sites, count of dynamic-target sites)."""
    counts: collections.Counter = collections.Counter()
    dynamic = 0
    for m in _VERB.finditer(text):
        tail = text[m.end():m.end() + 240]
        # Collapse a Python implicit string concatenation across lines so
        # `"UPDATE five_hour_blocks"\n"   SET …"` still resolves its target.
        tail = re.sub(r"\s*\+?\s*\n\s*[\"']", " ", tail)
        nm = _NAME.match(tail)
        if nm is None:
            continue
        target = nm.group(1)
        if target.startswith("{"):
            dynamic += 1
        elif target in STATS_TABLES:
            counts[target] += 1
    return counts, dynamic


def _observed():
    sites: dict = {}
    dynamic: dict = {}
    for path in _runtime_sources():
        counts, dyn = _scan_text(
            path.read_text(encoding="utf-8", errors="replace"))
        if counts:
            sites[path.name] = dict(sorted(counts.items()))
        if dyn:
            dynamic[path.name] = dyn
    return sites, dynamic


def test_stats_write_surface_is_frozen():
    observed, _dynamic = _observed()
    if observed == FROZEN_WRITE_SITES:
        return

    lines = []
    for name in sorted(set(observed) | set(FROZEN_WRITE_SITES)):
        want = FROZEN_WRITE_SITES.get(name, {})
        got = observed.get(name, {})
        for table in sorted(set(want) | set(got)):
            if want.get(table, 0) != got.get(table, 0):
                lines.append(
                    f"  bin/{name}: {table}: frozen={want.get(table, 0)} "
                    f"found={got.get(table, 0)}"
                )
    raise AssertionError(
        "the stats.db SQL write surface changed (#386 spec §6.3):\n"
        + "\n".join(lines)
        + "\n\nRequired action: a NEW write site must run inside a sanctioned "
          "scope — `_cctally_store.stats_write_scope(...)` while holding "
          "`journal.ingest.lock` (steady state) or `stats.db.maintenance.lock` "
          "(first-open / legacy / epoch / administrative), per spec §3.1. "
          "Confirm that, add the coverage-table row in docs/journal-gotchas.md, "
          "then update FROZEN_WRITE_SITES here. Do NOT update this allowlist to "
          "make the test pass without doing the first two."
    )


def test_dynamic_sql_site_count_is_frozen():
    """The freeze cannot resolve a `{table}` target, but it can still notice a
    NEW one appearing — which is the case most likely to escape review."""
    _sites, dynamic = _observed()
    assert dynamic == FROZEN_DYNAMIC_SITES, (
        f"dynamic-SQL write sites changed: frozen={FROZEN_DYNAMIC_SITES} "
        f"found={dynamic}. A dynamic target is invisible to this scan AND to "
        "any lexical review — it must be covered by §6.2's authorizer test."
    )


def test_the_scan_covers_the_extensionless_entry_point():
    """`bin/cctally` has no extension; a `bin/*.py` glob silently misses it."""
    sources = list(_runtime_sources())
    entry = BIN / "cctally"
    assert entry.exists()
    assert entry in sources, "the freeze does not scan bin/cctally"
    assert entry not in set(BIN.glob("*.py")), (
        "bin/cctally gained a .py extension — this assertion exists to prove "
        "the glob genuinely misses it, so the explicit yield is load-bearing"
    )


def test_scan_would_catch_a_write_added_to_the_extensionless_entry():
    """Non-vacuity for the claim above: the scanner reacts to a site placed in
    `bin/cctally`, which currently contains ZERO stats write sites."""
    entry_text = (BIN / "cctally").read_text(encoding="utf-8", errors="replace")
    counts, _dyn = _scan_text(entry_text)
    assert counts == {}, (
        f"bin/cctally gained stats write sites: {dict(counts)} — update "
        "FROZEN_WRITE_SITES and this test's premise together"
    )
    injected = entry_text + (
        '\n_ = "INSERT INTO weekly_usage_snapshots (weekly_percent) VALUES (1)"\n'
    )
    counts, _dyn = _scan_text(injected)
    assert counts == {"weekly_usage_snapshots": 1}, (
        "the scanner did not see a write site injected into the extensionless "
        f"entry point: {dict(counts)}"
    )


def test_scan_detects_a_multiline_update():
    """The plan's `UPDATE [a-z_]+ +SET` form misses this shape, and three of the
    four `UPDATE five_hour_blocks` statements are written exactly this way."""
    counts, _dyn = _scan_text(
        'conn.execute(\n'
        '    "UPDATE five_hour_blocks\\n"\n'
        '    "   SET is_closed = 1"\n'
        ')\n'
    )
    assert counts == {"five_hour_blocks": 1}, dict(counts)


def test_temp_views_over_attached_dbs_are_not_counted():
    """The dashboard and TUI build `CREATE TEMP VIEW`s over an ATTACHed
    cache.db. They are not stats `main` writes and must not enter the freeze —
    the same false-positive class §6.1 scopes the authorizer to `main` to
    avoid."""
    counts, _dyn = _scan_text(
        'conn.execute("CREATE TEMP VIEW session_entries AS SELECT * FROM c.x")'
    )
    assert counts == {}, dict(counts)


def test_every_frozen_table_is_really_created():
    """`STATS_TABLES` cannot silently rot: every name must still appear in a
    `CREATE TABLE` in `bin/`, so a renamed or dropped table fails here rather
    than quietly shrinking the freeze's coverage."""
    blob = "\n".join(
        p.read_text(encoding="utf-8", errors="replace")
        for p in _runtime_sources()
    )
    missing = sorted(
        t for t in STATS_TABLES
        if not re.search(
            r"CREATE\s+TABLE(?:\s+IF\s+NOT\s+EXISTS)?[\s\"']*" + t + r"\b",
            blob, re.IGNORECASE,
        )
    )
    assert missing == [], (
        f"frozen stats tables no longer created anywhere in bin/: {missing}"
    )
