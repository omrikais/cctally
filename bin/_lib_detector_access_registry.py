"""The access-contract registry of the strict detector path (#825/#832,
spec 5.6 item 6).

Every transitive stats.db access reachable from the Claude usage pipeline's
roots has exactly one contract here: its function, its SQL fingerprint
(whitespace-collapsed literal SQL, or `dynamic:<function>#<n>` for SQL built at
run time), the table, key columns, predicate, ordering and selected values, its
write effect, and its class — period-keyed, range-keyed, cross-period or
singleton. A cross-period read must carry an `inert_rule`: the reason a
differing historical result cannot change a certified decision. While every
cross-period read has one, a deletion outcome leaves a recovery certificate in
place; an entry without one makes `non_inert_cross_period()` non-empty, and
then every deletion outcome revokes its account (`_cctally_quarantine`).

`tests/test_detector_access_registry.py` regenerates the reachable set from
the actual call graph (`tests/_detector_access_callgraph.py`) and fails on a
new, changed, removed or unclassified access. The entries below were generated
by that collector and classified by rule; the inert rules are the sentences a
reviewer checks against spec 5.6 items 4 and 5.

Cost-only families use the operator's Q7 residual; a field that feeds a strict
decision may not.

Reviewed re-pins (#825/#832 fix round R8, Codex fix-round-4 R8 option A). A
dynamic site's `sql_shape` covers its complete transitive closure, and that
closure deliberately includes the pricing tables: `_rebuild_stats_index_locked#1`
reaches `_lib_pricing.CLAUDE_MODEL_PRICING`, `CODEX_MODEL_PRICING`,
`PRICING_SNAPSHOT_DATE`, `_LIVE_PRICING_SNAPSHOT`, the pricing functions and
`_cctally_cache.CONVERSATION_ROLLUP_PRICING_FP_KEY` through `FOLD_APPLIERS`.
None of them is inert (the fingerprint key is a SQL lookup key, and the
snapshot date takes part in write authorization), so every pricing sync fails
the registry test until the affected pins are re-pinned. A re-pin is accepted
only through this review:

1. Print the before/after shape-line delta of every affected site with
   `bin/cctally-test-remote python3 tests/_detector_access_callgraph.py
   --base <rev>`, where `<rev>` is the full SHA of the commit the current
   pins were reviewed on (the merge base for a committed branch, the
   checkout's commit for an uncommitted change). Never pass `HEAD`: the runner
   snapshots the working tree into its own commit, so its `HEAD` already
   contains the change and the delta comes out empty.
   Read it beside the source diff (`git diff <rev> -- bin/`).
2. Explain every added (`+`), removed (`-`) and changed (`~`) dependency.
   "Only additions" is not an explanation.
3. Confirm that the site's table selection, keys, predicates, ordering,
   selected columns, parameter construction, execution conditions and write
   effects did not change, and say why each changed dependency leaves its
   contract and inert rule valid. A changed access needs a contract review
   (its `table`/`keys`/`predicate`/`ordering`/`selected`/`effects`/`classes`/
   `inert_rule`), not a new hash.
4. Update `sql_shape` only on the explained sites, to the `now` digest the
   command prints. The command must then end `guard: clean`: no missing, stale
   or unresolved access, and no pin mismatch.

Regenerating every pin in bulk is not acceptance: it would also accept an
access change hidden in the same closure, which the R8 tests in
`tests/test_detector_access_registry.py` prove the guard otherwise rejects.
"""
from __future__ import annotations

import dataclasses


@dataclasses.dataclass(frozen=True)
class AccessContract:
    function: str          # "module:qualified_name"
    sql_fingerprint: str   # normalized literal SQL, or "dynamic:<function>#<n>"
    table: str
    keys: "tuple[str, ...]"
    predicate: str
    ordering: str
    selected: "tuple[str, ...]"
    effects: str           # "read" | "write" | "delete" | "upsert"
    classes: "tuple[str, ...]"  # subset of CLASSES
    inert_rule: "str | None"
    # #825/#832 fix round C (CD2-003): a dynamic site's fingerprint names
    # only its function and ordinal, so its contract also carries the digest
    # of what it executes (`_detector_access_callgraph.CallGraph.
    # dynamic_shape`; since fix round E its producer's complete body, the
    # helpers its SQL is built from and their constants; since revision 2
    # the canonical AST of every binding they read, of any value type,
    # followed through imports, aliases and transitive dependencies; since
    # fix round R the definition of every function or class producing such
    # a value, transitively, however it is imported). A changed query under
    # an unchanged ordinal fails the guard, and a site depending on a name
    # nothing resolves fails it closed.
    sql_shape: "str | None" = None


CLASSES = frozenset({"period-keyed", "range-keyed", "cross-period", "singleton"})
EFFECTS = frozenset({"read", "write", "delete", "upsert"})

#: Milestone writers are reached through `_pipeline_claude_usage`.
ROOTS = (
    "_cctally_record:_pipeline_claude_usage",
    "_cctally_record:detect_reset_and_credit",
    "_cctally_record:_pipeline_record_credit",
    "_cctally_journal:_harvest",
    "_cctally_journal:emit_model_a",
)

# -- inert rules --------------------------------------------------------------

ACCOUNTS = (
    'Account registry metadata (labels, emails, last-seen): display and '
    'attribution of names, never a detector input.'
)

ANCHOR = (
    'Five-hour anchor selection: every prefix raw reset lies beyond both '
    "tolerances of the witness's (clause 2) and continuing validity keeps "
    'later raw resets at or after it, so no prefix anchor or block is ever '
    'selected.'
)

BASIS = (
    'Accepted weekly basis: with a date key it reads only the current, '
    'post-witness week (clause 1); without one it is reached only from a '
    'scratch reviewed hold, which is never a witness and whose reviewed op '
    'revokes every certificate.'
)

BLOCKS = (
    'Five-hour block rollup, ownership and cross-week flag: a Q7 '
    'cost/display family; the block existence that gates the rollover heal '
    'is read by exact key (period-keyed).'
)

CLOSE_RULE = (
    'Which five-hour close rule applies and which readings count for a block '
    'that is open past its reset (#876): one row, written once from the '
    "journal's first marked observation and read alike by live ingest and "
    'every replay, and the exact window of one account. It changes how a '
    'block is totalled and how a stored five-hour percent is clamped; the '
    'detectors read raw evidence, so no automatic credit, moved-end '
    'transition or drop-consensus decision depends on it.'
)

CODEX = (
    'Codex quota family: provider-codex rows only; nothing it reads feeds a '
    'Claude automatic credit, moved-end transition or drop-consensus '
    'decision.'
)

CODEX_WITNESS = (
    'Codex quota publication witness (#1069): read only to compare equal '
    'against the same read inside the ingest lock, which decides whether a '
    'Codex projection pass re-prepares; the value is never stored, returned '
    'or used by any Claude automatic credit, moved-end transition or '
    'drop-consensus decision.'
)

DEBOUNCE = (
    'Debounce singleton: one row per account whose stored date key and end '
    'are compared in Python with the incoming reading; a prefix state '
    "carries a date key below the witness's (clauses 1 and 6), so it never "
    'matches a forward reading.'
)

JOURNAL = (
    'Journal identity machinery: rows are matched by exact logical or '
    'physical identity (event id, journal id, cursor, selector generation); '
    'a fresh witness and its forward events share no identity with the '
    'prefix (clause 7), so a prefix row is never returned for a forward '
    'decision.'
)

MAINT = (
    'Maintenance only: runs at open, rebuild, publication or validation, '
    'never inside a live automatic decision.'
)

MANUAL = (
    "Manual record-credit path: the quarantine fold revokes the account's "
    'certificates before these effects run (spec 5.6 item 8), so no '
    'certified decision depends on what it reads.'
)

PRED_FIVE = (
    'Five-hour predecessor (latest five-hour row, any window): a prefix '
    "row's window key is below the witness's (clause 1) and continuing "
    'validity keeps keys forward, so same_window is false in every '
    'reference and the identical cancel/baseline branch is taken.'
)

PRED_WEEKLY = (
    'Weekly predecessor (latest non-held row of the account, any week): a '
    "prefix row's weekly end precedes the witness's detection clock (clause "
    '5) and continuing validity keeps the clock forward, so a prefix row '
    'takes neither the moved-end nor the in-place branch (both require '
    'prior_end > now) in any reference.'
)

Q7 = (
    'Q7 cost/alert family: its result sets milestone costs, budget or '
    'projected alerts and block rollups, never an automatic credit, '
    'moved-end transition or drop-consensus decision (operator Q7).'
)

QUARANTINE = (
    'Outcome-quarantine fold state (triggers, envelope, certificates): read '
    "whole to answer an account's quarantine status, a control input that "
    'gates or reports a decision; the rows carry no observation, window or '
    'week, so no prefix row is ever returned as a detector input.'
)

READ_IDX = (
    'Index-wide sample for a projection or diagnostic value, not a detector '
    'decision.'
)

WAIT = (
    'Statusline waiting-head dependency tokens (fix round K13): counted, '
    'hashed and compared only for equality with a wait descriptor to decide '
    'whether an activating event dispatches the reducer, which re-reads and '
    'reclassifies everything it publishes; never a detector input.'
)

LINEAGE = (
    'Correction-to-fit lineage projection (#1015): written for the '
    'calibration lineage readers (forecast, project, doctor, status line); '
    'no automatic credit, moved-end or drop-consensus decision reads it.'
)

CONVERSATION_FTS = (
    'Conversation search-index integrity (#1094): conversations.db '
    '`cache_meta` build and invalidation state rows, its FTS5 indexes and '
    'shadow tables, its `sqlite_temp_master` TEMP guard triggers, `dbstat` '
    'and content-table byte counts, or a private `:memory:` tokenizer probe; '
    'never stats.db, and no automatic credit, moved-end transition or '
    'drop-consensus decision reads any of it.'
)

READ_MODEL_FEED = (
    'Accounting read-model feed arming (#862): cache.db `schema_migrations` '
    'and `cache_meta` rows, read to decide whether the cache writer prunes '
    'the 054 change feed; never stats.db, and no automatic credit, moved-end '
    'transition or drop-consensus decision reads it.'
)

ANTIGRAVITY = (
    'Antigravity quota fold (#1145 S2): one frame and four readings per '
    'journaled receipt, keyed by receipt id, plus per-kind fold diagnostics '
    'and the derived pair and interval summaries it maintains in the same '
    'transaction (amendment A1); '
    'provider-antigravity rows only, so no Claude automatic credit, moved-end '
    'transition or drop-consensus decision reads any of it.'
)

REGISTRY: "tuple[AccessContract, ...]" = (
    # #1145 S2 T2 (spec 6.5, 6.6): the Antigravity quota fold. The epoch-1025
    # schema (three tables, three indexes) is MAINT; the fold's frame,
    # reading and diagnostic writes are the ANTIGRAVITY family; the
    # recovery shortcut's frame check is MAINT validation; and the
    # `account_observe` applier, now also reached through the fold's
    # registry upsert (never through a journaled op), is ACCOUNTS.
    # #1145 S2 amendment A1 (spec Appendix D): the derived quota cache.
    # Its schema (the pair and interval tables, the partial reading
    # indexes on `reset_ms`, the frame coordinate index) is MAINT; the
    # fold's summary maintenance is the ANTIGRAVITY family; the recovery
    # shortcut's two-way comparison against its file-backed TEMP relation
    # and SQL re-derivation is MAINT validation; and the rebuild's ordered
    # spill of outcome-quarantine trigger rows is QUARANTINE state.
    AccessContract(
        function='_cctally_core:open_db',
        sql_fingerprint='CREATE INDEX IF NOT EXISTS idx_antigravity_quota_frames_coordinate ON antigravity_quota_frames (journal_segment, journal_offset)',
        table='antigravity_quota_frames',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_core:open_db',
        sql_fingerprint='CREATE INDEX IF NOT EXISTS idx_antigravity_quota_intervals_end ON antigravity_quota_intervals (profile_key, account_key, bucket_id, hi_reset_ms)',
        table='antigravity_quota_intervals',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_core:open_db',
        sql_fingerprint="CREATE INDEX IF NOT EXISTS idx_antigravity_quota_readings_latest ON antigravity_quota_readings (profile_key, account_key, bucket_id, captured_at_utc, receipt_id) WHERE state = 'usable'",
        table='antigravity_quota_readings',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_core:open_db',
        sql_fingerprint="CREATE INDEX IF NOT EXISTS idx_antigravity_quota_readings_reset ON antigravity_quota_readings (profile_key, account_key, bucket_id, reset_ms, captured_at_utc) WHERE state = 'usable'",
        table='antigravity_quota_readings',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_core:open_db',
        sql_fingerprint='CREATE TABLE IF NOT EXISTS antigravity_quota_intervals (profile_key TEXT NOT NULL, account_key TEXT NOT NULL, bucket_id TEXT NOT NULL, lo_reset_ms INTEGER NOT NULL, hi_reset_ms INTEGER NOT NULL, anchor_reset_ms INTEGER NOT NULL, first_captured_at_utc TEXT NOT NULL, first_receipt_id TEXT NOT NULL, first_used_percent REAL NOT NULL, last_captured_at_utc TEXT NOT NULL, last_receipt_id TEXT NOT NULL, last_used_percent REAL NOT NULL, max_used_percent REAL NOT NULL, diff_captured_at_utc TEXT, diff_receipt_id TEXT, PRIMARY KEY (profile_key, account_key, bucket_id, lo_reset_ms))',
        table='antigravity_quota_intervals',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_core:open_db',
        sql_fingerprint='CREATE TABLE IF NOT EXISTS antigravity_quota_pairs (profile_key TEXT NOT NULL, account_key TEXT NOT NULL, first_captured_at_utc TEXT NOT NULL, last_captured_at_utc TEXT NOT NULL, PRIMARY KEY (profile_key, account_key))',
        table='antigravity_quota_pairs',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_core:open_db',
        sql_fingerprint='CREATE TABLE IF NOT EXISTS antigravity_quota_readings (receipt_id TEXT NOT NULL, bucket_id TEXT NOT NULL, profile_key TEXT NOT NULL, account_key TEXT NOT NULL, pool_id TEXT NOT NULL, window_minutes INTEGER NOT NULL, state TEXT NOT NULL, reason TEXT, used_percent REAL, reset_raw TEXT, resets_at_utc TEXT, captured_at_utc TEXT NOT NULL, reset_ms INTEGER, PRIMARY KEY (receipt_id, bucket_id))',
        table='antigravity_quota_readings',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_journal:_ag_expected_matches',
        sql_fingerprint='SELECT 1 FROM (SELECT * FROM main.antigravity_quota_frames EXCEPT SELECT * FROM temp.agx_frames) LIMIT 1',
        table='antigravity_quota_frames',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='read',
        classes=('cross-period',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_journal:_ag_expected_matches',
        sql_fingerprint='SELECT 1 FROM (SELECT * FROM main.antigravity_quota_intervals EXCEPT SELECT * FROM temp.agx_intervals) LIMIT 1',
        table='antigravity_quota_intervals',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='read',
        classes=('cross-period',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_journal:_ag_expected_matches',
        sql_fingerprint='SELECT 1 FROM (SELECT * FROM main.antigravity_quota_pairs EXCEPT SELECT * FROM temp.agx_pairs) LIMIT 1',
        table='antigravity_quota_pairs',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='read',
        classes=('cross-period',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_journal:_ag_expected_matches',
        sql_fingerprint='SELECT 1 FROM (SELECT * FROM main.antigravity_quota_readings EXCEPT SELECT * FROM temp.agx_readings) LIMIT 1',
        table='antigravity_quota_readings',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='read',
        classes=('cross-period',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_journal:_ag_expected_matches',
        sql_fingerprint='SELECT 1 FROM (SELECT * FROM temp.agx_frames EXCEPT SELECT * FROM main.antigravity_quota_frames) LIMIT 1',
        table='antigravity_quota_frames',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='read',
        classes=('cross-period',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_journal:_ag_expected_matches',
        sql_fingerprint='SELECT 1 FROM (SELECT * FROM temp.agx_intervals EXCEPT SELECT * FROM main.antigravity_quota_intervals) LIMIT 1',
        table='antigravity_quota_intervals',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='read',
        classes=('cross-period',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_journal:_ag_expected_matches',
        sql_fingerprint='SELECT 1 FROM (SELECT * FROM temp.agx_pairs EXCEPT SELECT * FROM main.antigravity_quota_pairs) LIMIT 1',
        table='antigravity_quota_pairs',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='read',
        classes=('cross-period',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_journal:_ag_expected_matches',
        sql_fingerprint='SELECT 1 FROM (SELECT * FROM temp.agx_readings EXCEPT SELECT * FROM main.antigravity_quota_readings) LIMIT 1',
        table='antigravity_quota_readings',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='read',
        classes=('cross-period',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_journal:_fold_antigravity_summaries',
        sql_fingerprint='DELETE FROM antigravity_quota_intervals WHERE profile_key = ? AND account_key = ? AND bucket_id = ? AND lo_reset_ms = ?',
        table='antigravity_quota_intervals',
        keys=('profile_key', 'account_key', 'bucket_id', 'lo_reset_ms'),
        predicate='profile_key = ? AND account_key = ? AND bucket_id = ? AND lo_reset_ms = ?',
        ordering='',
        selected=(),
        effects='delete',
        classes=('singleton',),
        inert_rule=ANTIGRAVITY,
    ),
    AccessContract(
        function='_cctally_journal:_fold_antigravity_summaries',
        sql_fingerprint='INSERT INTO antigravity_quota_intervals (profile_key, account_key, bucket_id, lo_reset_ms, hi_reset_ms, anchor_reset_ms, first_captured_at_utc, first_receipt_id, first_used_percent, last_captured_at_utc, last_receipt_id, last_used_percent, max_used_percent, diff_captured_at_utc, diff_receipt_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
        table='antigravity_quota_intervals',
        keys=('profile_key', 'account_key', 'bucket_id', 'lo_reset_ms'),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=ANTIGRAVITY,
    ),
    AccessContract(
        function='_cctally_journal:_fold_antigravity_summaries',
        sql_fingerprint='INSERT INTO antigravity_quota_pairs (profile_key, account_key, first_captured_at_utc, last_captured_at_utc) VALUES (?, ?, ?, ?) ON CONFLICT (profile_key, account_key) DO UPDATE SET first_captured_at_utc = min(first_captured_at_utc, excluded.first_captured_at_utc), last_captured_at_utc = max(last_captured_at_utc, excluded.last_captured_at_utc)',
        table='antigravity_quota_pairs',
        keys=('profile_key', 'account_key'),
        predicate='',
        ordering='',
        selected=(),
        effects='upsert',
        classes=('singleton',),
        inert_rule=ANTIGRAVITY,
    ),
    AccessContract(
        function='_cctally_journal:_fold_antigravity_summaries',
        sql_fingerprint='SELECT lo_reset_ms, hi_reset_ms, anchor_reset_ms, first_captured_at_utc, first_receipt_id, first_used_percent, last_captured_at_utc, last_receipt_id, last_used_percent, max_used_percent, diff_captured_at_utc, diff_receipt_id FROM antigravity_quota_intervals WHERE profile_key = ? AND account_key = ? AND bucket_id = ? AND hi_reset_ms >= ? ORDER BY hi_reset_ms',
        table='antigravity_quota_intervals',
        keys=('profile_key', 'account_key', 'bucket_id'),
        predicate='profile_key = ? AND account_key = ? AND bucket_id = ? AND hi_reset_ms >= ?',
        ordering='hi_reset_ms',
        selected=('lo_reset_ms', 'hi_reset_ms', 'anchor_reset_ms', 'first_captured_at_utc', 'first_receipt_id', 'first_used_percent', 'last_captured_at_utc', 'last_receipt_id', 'last_used_percent', 'max_used_percent', 'diff_captured_at_utc', 'diff_receipt_id'),
        effects='read',
        classes=('range-keyed',),
        inert_rule=ANTIGRAVITY,
    ),
    AccessContract(
        function='_cctally_journal:fold_antigravity_receipt',
        sql_fingerprint='INSERT INTO antigravity_quota_readings (receipt_id, bucket_id, profile_key, account_key, pool_id, window_minutes, state, reason, used_percent, reset_raw, resets_at_utc, captured_at_utc, reset_ms) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)',
        table='antigravity_quota_readings',
        keys=('receipt_id', 'bucket_id'),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=ANTIGRAVITY,
    ),
    AccessContract(
        function='_cctally_quarantine:_write_new_triggers',
        sql_fingerprint='INSERT INTO outcome_quarantine_triggers (seq, segment, byte_offset, kind, reason, at) VALUES (?, ?, ?, ?, ?, ?)',
        table='outcome_quarantine_triggers',
        keys=('seq',),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=QUARANTINE,
    ),
    AccessContract(
        function='_cctally_core:open_db',
        sql_fingerprint='CREATE INDEX IF NOT EXISTS idx_antigravity_quota_frames_identity ON antigravity_quota_frames (profile_key, account_key, captured_at_utc)',
        table='antigravity_quota_frames',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_core:open_db',
        sql_fingerprint='CREATE TABLE IF NOT EXISTS antigravity_quota_fold_diagnostics (kind TEXT PRIMARY KEY, count INTEGER NOT NULL, last_at_utc TEXT)',
        table='antigravity_quota_fold_diagnostics',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_core:open_db',
        sql_fingerprint='CREATE TABLE IF NOT EXISTS antigravity_quota_frames (receipt_id TEXT PRIMARY KEY, journal_segment TEXT NOT NULL, journal_offset INTEGER NOT NULL, captured_at_utc TEXT NOT NULL, profile_key TEXT NOT NULL, account_key TEXT NOT NULL, plan TEXT NOT NULL, alert_gates TEXT NOT NULL, alert_rules TEXT, agy_version TEXT, frame_state TEXT NOT NULL)',
        table='antigravity_quota_frames',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_journal:_apply_op_account_observe',
        sql_fingerprint="INSERT OR IGNORE INTO accounts (account_key, provider, label_source, first_seen_utc, last_seen_utc) VALUES (?, ?, 'auto', ?, ?)",
        table='accounts',
        keys=('account_key',),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=ACCOUNTS,
    ),
    AccessContract(
        function='_cctally_journal:_apply_op_account_observe',
        sql_fingerprint='SELECT label_source FROM accounts WHERE account_key = ?',
        table='accounts',
        keys=('account_key',),
        predicate='account_key = ?',
        ordering='',
        selected=('label_source',),
        effects='read',
        classes=('singleton',),
        inert_rule=ACCOUNTS,
    ),
    AccessContract(
        function='_cctally_journal:_apply_op_account_observe',
        sql_fingerprint='UPDATE accounts SET first_seen_utc = ? WHERE account_key = ? AND (first_seen_utc IS NULL OR ? < first_seen_utc)',
        table='accounts',
        keys=('account_key',),
        predicate='account_key = ? AND (first_seen_utc IS NULL OR ? < first_seen_utc)',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton', 'range-keyed'),
        inert_rule=ACCOUNTS,
    ),
    AccessContract(
        function='_cctally_journal:_apply_op_account_observe',
        sql_fingerprint='UPDATE accounts SET label = ?, label_source = ? WHERE account_key = ?',
        table='accounts',
        keys=('account_key',),
        predicate='account_key = ?',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=ACCOUNTS,
    ),
    AccessContract(
        function='_cctally_journal:_apply_op_account_observe',
        sql_fingerprint='UPDATE accounts SET last_seen_utc = ? WHERE account_key = ? AND (last_seen_utc IS NULL OR ? > last_seen_utc)',
        table='accounts',
        keys=('account_key',),
        predicate='account_key = ? AND (last_seen_utc IS NULL OR ? > last_seen_utc)',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton', 'range-keyed'),
        inert_rule=ACCOUNTS,
    ),
    AccessContract(
        function='_cctally_journal:_apply_op_account_observe',
        sql_fingerprint='UPDATE accounts SET provider = COALESCE(?, provider), natural_id = COALESCE(?, natural_id), email = COALESCE(?, email), plan_type = COALESCE(?, plan_type) WHERE account_key = ?',
        table='accounts',
        keys=('account_key',),
        predicate='account_key = ?',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=ACCOUNTS,
    ),
    AccessContract(
        function='_cctally_journal:_bump_antigravity_diagnostic',
        sql_fingerprint='INSERT INTO antigravity_quota_fold_diagnostics (kind, count, last_at_utc) VALUES (?, ?, ?) ON CONFLICT(kind) DO UPDATE SET count = count + excluded.count, last_at_utc = CASE WHEN excluded.last_at_utc IS NOT NULL AND (last_at_utc IS NULL OR excluded.last_at_utc > last_at_utc) THEN excluded.last_at_utc ELSE last_at_utc END',
        table='antigravity_quota_fold_diagnostics',
        keys=('kind',),
        predicate='',
        ordering='',
        selected=(),
        effects='upsert',
        classes=('singleton',),
        inert_rule=ANTIGRAVITY,
    ),
    AccessContract(
        function='_cctally_journal:fold_antigravity_receipt',
        sql_fingerprint='INSERT OR IGNORE INTO antigravity_quota_frames (receipt_id, journal_segment, journal_offset, captured_at_utc, profile_key, account_key, plan, alert_gates, alert_rules, agy_version, frame_state) VALUES (?,?,?,?,?,?,?,?,?,?,?)',
        table='antigravity_quota_frames',
        keys=('receipt_id',),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=ANTIGRAVITY,
    ),
    AccessContract(
        function='_cctally_account:account_label',
        sql_fingerprint='SELECT label, email FROM accounts WHERE account_key = ?',
        table='accounts',
        keys=('account_key',),
        predicate='account_key = ?',
        ordering='',
        selected=('label', 'email'),
        effects='read',
        classes=('cross-period',),
        inert_rule=ACCOUNTS,
    ),
    AccessContract(
        function='_cctally_account:display_account_label',
        sql_fingerprint='SELECT provider FROM accounts WHERE account_key = ?',
        table='accounts',
        keys=('account_key',),
        predicate='account_key = ?',
        ordering='',
        selected=('provider',),
        effects='read',
        classes=('cross-period',),
        inert_rule=ACCOUNTS,
    ),
    AccessContract(
        function='_cctally_account:load_accounts',
        sql_fingerprint='dynamic:_cctally_account:load_accounts#1',
        sql_shape='sha256:fb36e398466d6f61',
        table='dynamic',
        keys=(),
        predicate='dynamic SQL',
        ordering='',
        selected=(),
        effects='read',
        classes=('cross-period',),
        inert_rule=ACCOUNTS,
    ),
    AccessContract(
        function='_cctally_account:real_account_count',
        sql_fingerprint='SELECT COUNT(*) FROM accounts WHERE provider = ? AND account_key != ?',
        table='accounts',
        keys=('provider',),
        predicate='provider = ? AND account_key != ?',
        ordering='',
        selected=('COUNT(*)',),
        effects='read',
        classes=('cross-period',),
        inert_rule=ACCOUNTS,
    ),
    AccessContract(
        function='_cctally_cache:sync_cache',
        sql_fingerprint="SELECT 1 FROM schema_migrations WHERE name='001_dedup_highest_wins'",
        table='schema_migrations',
        keys=(),
        predicate="name='001_dedup_highest_wins'",
        ordering='',
        selected=('1',),
        effects='read',
        classes=('cross-period',),
        inert_rule=READ_IDX,
    ),
    # Reviewed re-fingerprint (#1015 T3, epoch 1022, spec 5.7). This one
    # executescript creates every quota projection table, and its literal
    # text changed in exactly two places: `meter_rate_change_events` gains the
    # NULLABLE `fit_lineage` column (the canonical JSON lineage of the fits a
    # transition compared, NULL on a row detected before #1015), and the
    # script now also creates `meter_rate_change_supersessions` (the terminal
    # supersession projection) with its explanatory comments outside the
    # statement. The statement stays a schema-only MAINT write run at open;
    # no detector decision reads either addition, so the contract stands.
    AccessContract(
        function='_cctally_core:_apply_quota_projection_schema',
        sql_fingerprint='CREATE TABLE IF NOT EXISTS quota_window_blocks ( id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT NOT NULL, source_root_key TEXT NOT NULL, logical_limit_key TEXT NOT NULL, observed_slot TEXT NOT NULL, window_minutes INTEGER NOT NULL CHECK(window_minutes > 0), limit_id TEXT, limit_name TEXT, resets_at_utc TEXT NOT NULL, nominal_start_at_utc TEXT NOT NULL, first_observed_at_utc TEXT NOT NULL, last_observed_at_utc TEXT NOT NULL, first_percent REAL NOT NULL, current_percent REAL NOT NULL, last_source_path TEXT NOT NULL, last_line_offset INTEGER NOT NULL, generation TEXT NOT NULL, orphaned_at TEXT, account_key TEXT NOT NULL DEFAULT \'unattributed\', -- public #5: the REVERSE MAP. `physical_group_key` records the -- physical window this block was materialized from, so the -- generation sweep can be scoped to the groups a bounded pass -- actually re-materialized instead of to whole roots. -- `physical_group_digest` is that group\'s contribution to its -- root\'s physical signature: the root value is a digest over the -- root\'s sorted (group key, group digest) pairs, which makes it -- ASSOCIATIVE. A bounded pass recomputes only the dirty groups\' -- digests and re-derives the root value from the stored set — -- O(groups), 608 on the real store, against O(observations) at -- 211K. Hanging it off the blocks is what makes it self-maintaining: -- a group swept to nothing loses its blocks and drops out of the -- composition with them. physical_group_key TEXT, physical_group_digest TEXT, UNIQUE(source, source_root_key, account_key, logical_limit_key, observed_slot, window_minutes, resets_at_utc) ); CREATE INDEX IF NOT EXISTS idx_quota_blocks_active ON quota_window_blocks(source, source_root_key, account_key, orphaned_at, logical_limit_key, observed_slot, window_minutes, resets_at_utc); CREATE TABLE IF NOT EXISTS quota_percent_milestones ( id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT NOT NULL, source_root_key TEXT NOT NULL, logical_limit_key TEXT NOT NULL, observed_slot TEXT NOT NULL, window_minutes INTEGER NOT NULL CHECK(window_minutes > 0), resets_at_utc TEXT NOT NULL, percent_threshold INTEGER NOT NULL CHECK(percent_threshold BETWEEN 1 AND 100), captured_at_utc TEXT NOT NULL, source_path TEXT NOT NULL, line_offset INTEGER NOT NULL, high_water_percent INTEGER NOT NULL CHECK(high_water_percent BETWEEN 1 AND 100), generation TEXT NOT NULL, orphaned_at TEXT, account_key TEXT NOT NULL DEFAULT \'unattributed\', UNIQUE(source, source_root_key, account_key, logical_limit_key, observed_slot, window_minutes, resets_at_utc, percent_threshold) ); CREATE INDEX IF NOT EXISTS idx_quota_milestones_active ON quota_percent_milestones(source, source_root_key, account_key, orphaned_at, logical_limit_key, observed_slot, window_minutes, resets_at_utc, percent_threshold); CREATE TABLE IF NOT EXISTS quota_threshold_events ( id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT NOT NULL, source_root_key TEXT NOT NULL, logical_limit_key TEXT NOT NULL, observed_slot TEXT NOT NULL, window_minutes INTEGER NOT NULL CHECK(window_minutes > 0), resets_at_utc TEXT NOT NULL, threshold INTEGER NOT NULL CHECK(threshold BETWEEN 1 AND 100), qualifying_kind TEXT NOT NULL CHECK(qualifying_kind IN (\'actual\',\'projected\')), qualifying_percent REAL, projected_percent REAL, severity TEXT NOT NULL, created_at_utc TEXT NOT NULL, disposition TEXT NOT NULL CHECK(disposition IN (\'alerted\',\'suppressed_backfill\')), alerted_at TEXT, suppressed_at TEXT, orphaned_at TEXT, account_key TEXT NOT NULL DEFAULT \'unattributed\', CHECK((disposition = \'alerted\' AND alerted_at IS NOT NULL AND suppressed_at IS NULL) OR (disposition = \'suppressed_backfill\' AND suppressed_at IS NOT NULL AND alerted_at IS NULL)), UNIQUE(source, source_root_key, account_key, logical_limit_key, observed_slot, window_minutes, resets_at_utc, threshold) ); CREATE INDEX IF NOT EXISTS idx_quota_threshold_events_active ON quota_threshold_events(source, source_root_key, account_key, orphaned_at, logical_limit_key, observed_slot, window_minutes, resets_at_utc, threshold); CREATE TABLE IF NOT EXISTS quota_projection_state ( source_root_key TEXT NOT NULL, account_key TEXT NOT NULL DEFAULT \'unattributed\', generation TEXT NOT NULL, physical_signature TEXT NOT NULL, completed_at_utc TEXT NOT NULL, PRIMARY KEY(source_root_key, account_key) ); -- public #5: everything the incremental projector needs to know about -- its own last pass, keyed by provider source. One row, read once per -- reconcile. -- -- `watermark_seq` is the highest `quota_window_change_log.seq` this -- index has consumed. It is written INSIDE the same stats transaction -- as the projection it describes, so the two commit or roll back -- together; a crash therefore replays a ledger range rather than -- skipping one, which is safe because re-materializing a group is -- idempotent. (Writing it after the commit would need a second stats -- transaction, and `run_stats_ingest` is the sole stats writer.) -- -- `interpretation_version` invalidates the mechanism itself: a -- classification change alters interpreted keys with no row mutation -- for the ledger to observe, so a bump queues one complete pass. -- -- `alerts_enabled` / `next_evaluation_at_utc` are the two alert axes -- that are not functions of window dirtiness — a delivery-gate -- transition, and a future-clocked observation that becomes eligible -- when wall time passes it with no row mutation at all. -- `next_evaluation_by_root_json` owns that scalar minimum: one earliest -- future capture per root, so a due hook tick can reconcile only the -- roots whose instants matured. -- -- `last_full_pass_at` is the periodic verification\'s deadline. Two -- cases a scoped sweep structurally cannot see — a block whose physical -- group is absent from the cache entirely, and a milestone on a historic -- root no longer active — are otherwise repairable only by an -- interpretation bump, a rebuild or a burst overflow, none of which -- happen on a normal install. Every full pass stamps it, whatever -- triggered it, so the deadline is satisfied by whichever caller reaches -- it first and the bound on staleness is one interval rather than -- forever. NULL means "never verified", which reads as due. CREATE TABLE IF NOT EXISTS quota_projection_ledger_state ( source TEXT NOT NULL, watermark_seq INTEGER NOT NULL DEFAULT 0, interpretation_version INTEGER NOT NULL DEFAULT 0, alerts_enabled INTEGER, next_evaluation_at_utc TEXT, last_full_pass_at TEXT, next_evaluation_by_root_json TEXT NOT NULL DEFAULT \'{}\', PRIMARY KEY(source) ); -- #661 S2 §6: a provider metering-rate transition, recorded from the -- first upgrade whether or not notification is enabled (§6.2). The -- row is the durable forward-only latch: its presence is what stops -- the same transition alerting twice, and it survives a stats.db -- rebuild because the journal event that created it carries a -- self-sufficient payload (§6.5). -- -- The identity is `(provider, account_key, effective_from)` and the -- promise is stated at exactly that precision — once per exact key, -- not "once per provider regime". `reduce_state` closes and -- re-creates regimes on a fingerprint change and a revised detector -- can select a different `effective_from` for the same underlying -- transition; separately, R8 can turn a formerly merged identity into -- a real account key. Both produce a new key for a transition a human -- would call the same one. The FINGERPRINT stays out of the key -- deliberately: including it would re-alert on our own algorithm -- revisions. -- #690 / #692 (epoch 1012) adds the last four columns: the disclosure -- evidence captured at DETECTION time, stored as four independent -- facts rather than one merged status taxonomy. Folding the baseline -- count into `withholding_status` would make an otherwise healthy -- successor read as currently withheld. -- -- NULL, an empty array and 0 are THREE distinct states and every -- consumer must preserve the distinction: NULL means legacy or -- unrecoverable evidence, an empty typed set means assessed with no -- such origin, 0 means a clean baseline, and a positive count means -- thin baseline evidence. The #689 regime-recovery route sees stored -- calibration regimes and no `QuotaAnalysis` at all, and all four -- values are analysis-derived, so on that route all four are NULL by -- construction — which is why every one of them is nullable. -- -- `detector_input_causes` and `composition_provenance` hold canonical -- JSON arrays of enum VALUES, never their `repr`, so a sixth -- `CompositionProvenance` origin added later cannot silently alias -- onto an existing one. `baseline_withheld_days` carries -- `baseline_fit.population["withheld"]` — the count of fenced -- observations carrying a cause that fall strictly BEFORE -- `window_start` — as a count rather than a boolean, so zero, one and -- many stay distinguishable and honest copy stays possible. -- -- These comments sit OUTSIDE the statement deliberately: SQLite -- stores the CREATE TABLE text verbatim, so a comment written inside -- it lands in `sqlite_schema.sql`, in every `iterdump()` golden and -- in `_REBUILD_SCHEMA_FINGERPRINT`. CREATE TABLE IF NOT EXISTS meter_rate_change_events ( id INTEGER PRIMARY KEY AUTOINCREMENT, provider TEXT NOT NULL, account_key TEXT NOT NULL DEFAULT \'unattributed\', effective_from TEXT NOT NULL, previous_units_per_point REAL NOT NULL, new_units_per_point REAL NOT NULL, severity TEXT NOT NULL, detected_at_utc TEXT NOT NULL, created_at_utc TEXT NOT NULL, notified_at TEXT, withholding_status TEXT, detector_input_causes TEXT, composition_provenance TEXT, baseline_withheld_days INTEGER, fit_lineage TEXT, UNIQUE(provider, account_key, effective_from) ); CREATE INDEX IF NOT EXISTS idx_meter_rate_change_events_key ON meter_rate_change_events(provider, account_key, effective_from); -- #1015 epoch 1022 (spec 5.7). `fit_lineage` above is the canonical -- JSON lineage of the fits a transition compared, NULL on a row -- detected before #1015. `meter_rate_change_supersessions` is the -- terminal, idempotent projection of the journalled -- `meter_rate_change_supersession` event: one row per superseded -- transition identity, `corrections` the canonical JSON op ids. CREATE TABLE IF NOT EXISTS meter_rate_change_supersessions ( provider TEXT NOT NULL, account_key TEXT NOT NULL, effective_from TEXT NOT NULL, reason TEXT NOT NULL, corrections TEXT NOT NULL, superseded_at_utc TEXT NOT NULL, created_at_utc TEXT NOT NULL, PRIMARY KEY (provider, account_key, effective_from) ); CREATE TABLE IF NOT EXISTS quota_alert_arming ( id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT NOT NULL, source_root_key TEXT NOT NULL, logical_limit_key TEXT NOT NULL, observed_slot TEXT NOT NULL, window_minutes INTEGER NOT NULL CHECK(window_minutes > 0), rule_fingerprint TEXT NOT NULL, activated_at_utc TEXT NOT NULL, account_key TEXT NOT NULL DEFAULT \'unattributed\', UNIQUE(source, source_root_key, account_key, logical_limit_key, observed_slot, window_minutes) );',
        table='quota_window_blocks',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_core:_apply_quota_projection_schema',
        sql_fingerprint="CREATE TABLE quota_projection_state ( source_root_key TEXT NOT NULL, account_key TEXT NOT NULL DEFAULT 'unattributed', generation TEXT NOT NULL, physical_signature TEXT NOT NULL, completed_at_utc TEXT NOT NULL, PRIMARY KEY(source_root_key, account_key) )",
        table='quota_projection_state',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_core:_apply_quota_projection_schema',
        sql_fingerprint='DROP TABLE quota_projection_state',
        table='quota_projection_state',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_core:_apply_quota_projection_schema',
        sql_fingerprint='PRAGMA table_info(quota_projection_state)',
        table='quota_projection_state',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='read',
        classes=('cross-period',),
        inert_rule=MAINT,
    ),
    # Reviewed re-pin (#1145 S2 T2, base 17459c721), for _cctally_core:_apply_stats_read_indexes#1.
    # Changed: only the binding `_STATS_READ_INDEX_DDL`, whose
    # `idx_budget_milestones_alert_digest` partial predicate becomes
    # `vendor = 'claude'` (was `vendor <> 'codex'`), so an Antigravity
    # budget latch is not indexed as Claude alert content. The site still
    # executes each read-index DDL once at open; its table selection, keys,
    # ordering, selected columns, execution condition and write effect are
    # unchanged, so the contract and its MAINT inert rule stand.
    AccessContract(
        function='_cctally_core:_apply_stats_read_indexes',
        sql_fingerprint='dynamic:_cctally_core:_apply_stats_read_indexes#1',
        sql_shape='sha256:35bb1626b8e53782',
        table='dynamic',
        keys=(),
        predicate='dynamic SQL',
        ordering='',
        selected=(),
        effects='read',
        classes=('cross-period',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_core:_get_latest_row_for_week',
        sql_fingerprint='dynamic:_cctally_core:_get_latest_row_for_week#1',
        sql_shape='sha256:8ab553bf203922bf',
        table='dynamic',
        keys=(),
        predicate='latest snapshot of ONE week date key (and account)',
        ordering='',
        selected=(),
        effects='read',
        classes=('period-keyed',),
        inert_rule=None,
    ),
    AccessContract(
        function='_cctally_core:_latest_reset_event_for_end',
        sql_fingerprint='dynamic:_cctally_core:_latest_reset_event_for_end#1',
        sql_shape='sha256:7e0f76eaaca68934',
        table='dynamic',
        keys=(),
        predicate='week_reset_events row for one new_week_end_at',
        ordering='',
        selected=(),
        effects='read',
        classes=('period-keyed',),
        inert_rule=None,
    ),
    AccessContract(
        function='_cctally_core:_rebuild_retired_week_reset_uniqueness',
        sql_fingerprint='ALTER TABLE week_reset_events__rebuild_1013 RENAME TO week_reset_events',
        table='week_reset_events',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_core:_rebuild_retired_week_reset_uniqueness',
        sql_fingerprint='DROP TABLE week_reset_events',
        table='week_reset_events',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_core:_rebuild_retired_week_reset_uniqueness',
        sql_fingerprint='PRAGMA index_list(week_reset_events)',
        table='week_reset_events',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='read',
        classes=('cross-period',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_core:_rebuild_retired_week_reset_uniqueness',
        sql_fingerprint='PRAGMA table_info(week_reset_events)',
        table='week_reset_events',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='read',
        classes=('cross-period',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_core:_rebuild_retired_week_reset_uniqueness',
        sql_fingerprint='dynamic:_cctally_core:_rebuild_retired_week_reset_uniqueness#1',
        sql_shape='sha256:a7e7c1e51534c5ea',
        table='dynamic',
        keys=(),
        predicate='dynamic SQL',
        ordering='',
        selected=(),
        effects='read',
        classes=('cross-period',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_core:_reset_aware_floor',
        sql_fingerprint='dynamic:_cctally_core:_reset_aware_floor#1',
        sql_shape='sha256:87c79958f961edbc',
        table='dynamic',
        keys=(),
        predicate='reset effective instant in [week_start_at, week_end_at); manual floor by account and date key',
        ordering='',
        selected=(),
        effects='read',
        classes=('range-keyed', 'period-keyed'),
        inert_rule=None,
    ),
    AccessContract(
        function='_cctally_core:open_db',
        sql_fingerprint='CREATE INDEX IF NOT EXISTS idx_claude_oauth_samples_five_hour ON claude_oauth_samples (account_key, five_hour_window_key, requested_at_utc)',
        table='claude_oauth_samples',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_core:open_db',
        sql_fingerprint='CREATE INDEX IF NOT EXISTS idx_claude_oauth_samples_weekly ON claude_oauth_samples (account_key, weekly_resets_at_utc, requested_at_utc)',
        table='claude_oauth_samples',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_core:open_db',
        sql_fingerprint='CREATE INDEX IF NOT EXISTS idx_cost_week_start_at_time ON weekly_cost_snapshots(week_start_at, captured_at_utc DESC, id DESC)',
        table='weekly_cost_snapshots',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_core:open_db',
        sql_fingerprint='CREATE INDEX IF NOT EXISTS idx_cost_week_time ON weekly_cost_snapshots(week_start_date, captured_at_utc DESC, id DESC)',
        table='weekly_cost_snapshots',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_core:open_db',
        sql_fingerprint='CREATE INDEX IF NOT EXISTS idx_five_hour_block_models_block ON five_hour_block_models(block_id)',
        table='five_hour_block_models',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_core:open_db',
        sql_fingerprint='CREATE INDEX IF NOT EXISTS idx_five_hour_block_models_window ON five_hour_block_models(five_hour_window_key)',
        table='five_hour_block_models',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_core:open_db',
        sql_fingerprint='CREATE INDEX IF NOT EXISTS idx_five_hour_block_projects_block ON five_hour_block_projects(block_id)',
        table='five_hour_block_projects',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_core:open_db',
        sql_fingerprint='CREATE INDEX IF NOT EXISTS idx_five_hour_block_projects_window ON five_hour_block_projects(five_hour_window_key)',
        table='five_hour_block_projects',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_core:open_db',
        sql_fingerprint='CREATE INDEX IF NOT EXISTS idx_five_hour_blocks_block_start ON five_hour_blocks(block_start_at DESC)',
        table='five_hour_blocks',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_core:open_db',
        sql_fingerprint='CREATE INDEX IF NOT EXISTS idx_five_hour_milestones_block ON five_hour_milestones(block_id)',
        table='five_hour_milestones',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_core:open_db',
        sql_fingerprint='CREATE INDEX IF NOT EXISTS idx_journal_protocol_violations_batch ON journal_protocol_violations(batch_id)',
        table='journal_protocol_violations',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_core:open_db',
        sql_fingerprint='CREATE INDEX IF NOT EXISTS idx_usage_week_start_at_time ON weekly_usage_snapshots(week_start_at, captured_at_utc DESC, id DESC)',
        table='weekly_usage_snapshots',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_core:open_db',
        sql_fingerprint='CREATE INDEX IF NOT EXISTS idx_usage_week_time ON weekly_usage_snapshots(week_start_date, captured_at_utc DESC, id DESC)',
        table='weekly_usage_snapshots',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_core:open_db',
        sql_fingerprint='CREATE INDEX IF NOT EXISTS idx_weekly_usage_snapshots_5h_window_key ON weekly_usage_snapshots(five_hour_window_key)',
        table='weekly_usage_snapshots',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_core:open_db',
        sql_fingerprint="CREATE TABLE IF NOT EXISTS accounts ( account_key TEXT PRIMARY KEY, provider TEXT NOT NULL, natural_id TEXT, email TEXT, label TEXT, plan_type TEXT, label_source TEXT NOT NULL DEFAULT 'auto', first_seen_utc TEXT, last_seen_utc TEXT )",
        table='accounts',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_core:open_db',
        sql_fingerprint="CREATE TABLE IF NOT EXISTS budget_milestones ( id INTEGER PRIMARY KEY AUTOINCREMENT, vendor TEXT NOT NULL, period_start_at TEXT NOT NULL, period TEXT, threshold INTEGER NOT NULL, budget_usd REAL NOT NULL, spent_usd REAL NOT NULL, consumption_pct REAL NOT NULL, crossed_at_utc TEXT NOT NULL, alerted_at TEXT, account_key TEXT NOT NULL DEFAULT '*', UNIQUE(vendor, account_key, period_start_at, period, threshold) )",
        table='budget_milestones',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_core:open_db',
        sql_fingerprint='CREATE TABLE IF NOT EXISTS claude_oauth_samples ( account_key TEXT NOT NULL, observation_id TEXT NOT NULL, requested_at_utc TEXT NOT NULL, captured_at_utc TEXT NOT NULL, weekly_percent REAL, weekly_resets_at_utc TEXT, five_hour_percent REAL, five_hour_resets_at_utc TEXT, five_hour_window_key INTEGER, PRIMARY KEY (account_key, observation_id) )',
        table='claude_oauth_samples',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_core:open_db',
        sql_fingerprint='CREATE TABLE IF NOT EXISTS claude_weekly_observation_decisions ( observation_id TEXT PRIMARY KEY, disposition TEXT NOT NULL, decision_op_id TEXT NOT NULL )',
        table='claude_weekly_observation_decisions',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    # #1015 epoch 1022 (spec 5.1): the correction-to-fit lineage
    # projections, created by open_db's schema block beside
    # `claude_weekly_observation_decisions`: the observation index and its
    # (account_key, captured_at_utc) index, the reviewed decision history,
    # the decision op coordinates, and the completed batch lineage with its
    # footprint. Schema-only statements run at open, so MAINT.
    AccessContract(
        function='_cctally_core:open_db',
        sql_fingerprint='CREATE INDEX IF NOT EXISTS idx_claude_weekly_observation_index_window ON claude_weekly_observation_index (account_key, captured_at_utc)',
        table='claude_weekly_observation_index',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_core:open_db',
        sql_fingerprint="CREATE TABLE IF NOT EXISTS claude_weekly_correction_history ( decision_op_id TEXT NOT NULL, observation_id TEXT NOT NULL, disposition TEXT NOT NULL CHECK(disposition IN ('hold','retract','accept')), PRIMARY KEY (decision_op_id, observation_id) )",
        table='claude_weekly_correction_history',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_core:open_db',
        sql_fingerprint='CREATE TABLE IF NOT EXISTS claude_weekly_correction_ops ( decision_op_id TEXT PRIMARY KEY, op_segment TEXT NOT NULL, op_offset INTEGER NOT NULL )',
        table='claude_weekly_correction_ops',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    # #1018 twin epoch 1024 (spec 5.1): the observation index gains its four
    # enriched columns and the partial freshness index. Schema-only, MAINT.
    AccessContract(
        function='_cctally_core:open_db',
        sql_fingerprint='CREATE INDEX IF NOT EXISTS idx_claude_weekly_observation_index_freshness ON claude_weekly_observation_index (account_key, weekly_resets_at_utc, weekly_percent, captured_at_utc DESC) WHERE weekly_freshness_eligible = 1',
        table='claude_weekly_observation_index',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_core:open_db',
        sql_fingerprint='CREATE TABLE IF NOT EXISTS claude_weekly_observation_index ( observation_id TEXT PRIMARY KEY, account_key TEXT NOT NULL, captured_at_utc TEXT NOT NULL, weekly_percent REAL, weekly_resets_at_utc TEXT, weekly_reading_genuine INTEGER NOT NULL DEFAULT 0, weekly_freshness_eligible INTEGER NOT NULL DEFAULT 0 )',
        table='claude_weekly_observation_index',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_core:open_db',
        sql_fingerprint='CREATE TABLE IF NOT EXISTS correction_batch_footprint ( batch_id TEXT NOT NULL, provider TEXT NOT NULL, account_key TEXT NOT NULL, PRIMARY KEY (batch_id, provider, account_key) )',
        table='correction_batch_footprint',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_core:open_db',
        sql_fingerprint='CREATE TABLE IF NOT EXISTS correction_batch_lineage ( batch_id TEXT PRIMARY KEY, commit_segment TEXT NOT NULL, commit_offset INTEGER NOT NULL )',
        table='correction_batch_lineage',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_core:open_db',
        sql_fingerprint="CREATE TABLE IF NOT EXISTS five_hour_block_models ( id INTEGER PRIMARY KEY AUTOINCREMENT, block_id INTEGER NOT NULL, five_hour_window_key INTEGER NOT NULL, model TEXT NOT NULL, input_tokens INTEGER NOT NULL DEFAULT 0, output_tokens INTEGER NOT NULL DEFAULT 0, cache_create_tokens INTEGER NOT NULL DEFAULT 0, cache_read_tokens INTEGER NOT NULL DEFAULT 0, cost_usd REAL NOT NULL DEFAULT 0, entry_count INTEGER NOT NULL DEFAULT 0, account_key TEXT NOT NULL DEFAULT 'unattributed', UNIQUE(account_key, five_hour_window_key, model), FOREIGN KEY (block_id) REFERENCES five_hour_blocks(id) )",
        table='five_hour_block_models',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_core:open_db',
        sql_fingerprint="CREATE TABLE IF NOT EXISTS five_hour_block_projects ( id INTEGER PRIMARY KEY AUTOINCREMENT, block_id INTEGER NOT NULL, five_hour_window_key INTEGER NOT NULL, project_path TEXT NOT NULL, input_tokens INTEGER NOT NULL DEFAULT 0, output_tokens INTEGER NOT NULL DEFAULT 0, cache_create_tokens INTEGER NOT NULL DEFAULT 0, cache_read_tokens INTEGER NOT NULL DEFAULT 0, cost_usd REAL NOT NULL DEFAULT 0, entry_count INTEGER NOT NULL DEFAULT 0, account_key TEXT NOT NULL DEFAULT 'unattributed', UNIQUE(account_key, five_hour_window_key, project_path), FOREIGN KEY (block_id) REFERENCES five_hour_blocks(id) )",
        table='five_hour_block_projects',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_core:open_db',
        sql_fingerprint="CREATE TABLE IF NOT EXISTS five_hour_blocks ( id INTEGER PRIMARY KEY AUTOINCREMENT, five_hour_window_key INTEGER NOT NULL, five_hour_resets_at TEXT NOT NULL, block_start_at TEXT NOT NULL, first_observed_at_utc TEXT NOT NULL, last_observed_at_utc TEXT NOT NULL, final_five_hour_percent REAL NOT NULL, seven_day_pct_at_block_start REAL, seven_day_pct_at_block_end REAL, crossed_seven_day_reset INTEGER NOT NULL DEFAULT 0, total_input_tokens INTEGER NOT NULL DEFAULT 0, total_output_tokens INTEGER NOT NULL DEFAULT 0, total_cache_create_tokens INTEGER NOT NULL DEFAULT 0, total_cache_read_tokens INTEGER NOT NULL DEFAULT 0, total_cost_usd REAL NOT NULL DEFAULT 0, pricing_provenance_json TEXT, is_closed INTEGER NOT NULL DEFAULT 0, created_at_utc TEXT NOT NULL, last_updated_at_utc TEXT NOT NULL, account_key TEXT NOT NULL DEFAULT 'unattributed', UNIQUE(account_key, five_hour_window_key) )",
        table='five_hour_blocks',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_core:open_db',
        sql_fingerprint='CREATE TABLE IF NOT EXISTS five_hour_credit_confirmation_state ( account_key TEXT NOT NULL, five_hour_window_key INTEGER NOT NULL, source TEXT NOT NULL, baseline_pct REAL NOT NULL, pending_low_pct REAL, pending_at_utc TEXT, pending_observation_id TEXT, baseline_observation_id TEXT, baseline_generation TEXT, pending_generation TEXT, pending_position TEXT, pending_captured_at_utc TEXT, PRIMARY KEY (account_key, five_hour_window_key, source) )',
        table='five_hour_credit_confirmation_state',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    # #943 T3 (spec 4.7): the exact-boundary companion of a five-hour credit,
    # a harvest family (prefix `fhcb`, order 29) keyed by the credit's
    # natural key. Schema creation only.
    AccessContract(
        function='_cctally_core:open_db',
        sql_fingerprint='CREATE TABLE IF NOT EXISTS five_hour_credit_boundaries ( id INTEGER PRIMARY KEY, account_key TEXT NOT NULL, five_hour_window_key INTEGER NOT NULL, effective_reset_at_utc TEXT NOT NULL, boundary_at_utc TEXT NOT NULL, arming_observation_id TEXT NOT NULL, credit_revision TEXT NOT NULL, detected_at_utc TEXT NOT NULL, journal_id TEXT, UNIQUE(account_key, five_hour_window_key, effective_reset_at_utc) )',
        table='five_hour_credit_boundaries',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    # #956 T5 (spec 4.6.3): the opening fact of a five-hour block, a harvest
    # family (prefix `fhbo`, order 35) keyed by the block's natural key.
    # Schema creation only.
    AccessContract(
        function='_cctally_core:open_db',
        sql_fingerprint='CREATE TABLE IF NOT EXISTS five_hour_block_openings ( id INTEGER PRIMARY KEY, account_key TEXT NOT NULL, five_hour_window_key INTEGER NOT NULL, five_hour_resets_at TEXT NOT NULL, block_start_at TEXT NOT NULL, first_observed_at_utc TEXT NOT NULL, created_at_utc TEXT NOT NULL, opening_record_id TEXT NOT NULL, creation_kind TEXT NOT NULL, five_hour_percent REAL NOT NULL, seven_day_pct_at_block_start REAL, weekly_observation_held INTEGER NOT NULL DEFAULT 0, weekly_basis_captured_at_utc TEXT, journal_id TEXT, UNIQUE(account_key, five_hour_window_key) )',
        table='five_hour_block_openings',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_core:open_db',
        sql_fingerprint="CREATE TABLE IF NOT EXISTS five_hour_milestones ( id INTEGER PRIMARY KEY AUTOINCREMENT, block_id INTEGER NOT NULL, five_hour_window_key INTEGER NOT NULL, percent_threshold INTEGER NOT NULL, captured_at_utc TEXT NOT NULL, usage_snapshot_id INTEGER NOT NULL, block_input_tokens INTEGER NOT NULL DEFAULT 0, block_output_tokens INTEGER NOT NULL DEFAULT 0, block_cache_create_tokens INTEGER NOT NULL DEFAULT 0, block_cache_read_tokens INTEGER NOT NULL DEFAULT 0, block_cost_usd REAL NOT NULL DEFAULT 0, marginal_cost_usd REAL, seven_day_pct_at_crossing REAL, reset_event_id INTEGER NOT NULL DEFAULT 0, account_key TEXT NOT NULL DEFAULT 'unattributed', UNIQUE(account_key, five_hour_window_key, percent_threshold, reset_event_id), FOREIGN KEY (block_id) REFERENCES five_hour_blocks(id) )",
        table='five_hour_milestones',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_core:open_db',
        sql_fingerprint="CREATE TABLE IF NOT EXISTS five_hour_reset_events ( id INTEGER PRIMARY KEY AUTOINCREMENT, detected_at_utc TEXT NOT NULL, five_hour_window_key INTEGER NOT NULL, prior_percent REAL NOT NULL, post_percent REAL NOT NULL, effective_reset_at_utc TEXT NOT NULL, account_key TEXT NOT NULL DEFAULT 'unattributed', UNIQUE(account_key, five_hour_window_key, effective_reset_at_utc) )",
        table='five_hour_reset_events',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_core:open_db',
        sql_fingerprint="CREATE TABLE IF NOT EXISTS journal_admission_summary (id INTEGER PRIMARY KEY CHECK (id = 1), cutover_id TEXT, scanned_high_water TEXT, excluded_total INTEGER NOT NULL DEFAULT 0, family_counts_json TEXT NOT NULL DEFAULT '{}', first_excluded_coordinate TEXT, latest_excluded_coordinate TEXT, coordinate_digest TEXT, complete_through TEXT, boundary_json TEXT)",
        table='journal_admission_summary',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_core:open_db',
        sql_fingerprint='CREATE TABLE IF NOT EXISTS journal_cursor (id INTEGER PRIMARY KEY CHECK (id = 1), segment TEXT NOT NULL, offset INTEGER NOT NULL, applied_segment TEXT, applied_offset INTEGER)',
        table='journal_cursor',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_core:open_db',
        sql_fingerprint="CREATE TABLE IF NOT EXISTS journal_effective_events (event_id TEXT PRIMARY KEY, rev INTEGER NOT NULL CHECK (rev >= 0), status TEXT NOT NULL CHECK (status IN ('active','tombstone')), content_hash TEXT NOT NULL, batch_id TEXT, event_json TEXT, winning_sequence INTEGER, conflict_hashes_json TEXT)",
        table='journal_effective_events',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_core:open_db',
        sql_fingerprint='CREATE TABLE IF NOT EXISTS journal_protocol_violations (fingerprint TEXT PRIMARY KEY, batch_id TEXT NOT NULL, kind TEXT NOT NULL, violation_json TEXT NOT NULL, available_after INTEGER)',
        table='journal_protocol_violations',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_core:open_db',
        sql_fingerprint="CREATE TABLE IF NOT EXISTS journal_selector_batch_records (batch_id TEXT NOT NULL, kind TEXT NOT NULL CHECK (kind IN ('marker','action')), key TEXT NOT NULL, record_digest TEXT NOT NULL, identity_digest TEXT, sequence INTEGER NOT NULL, action_core_json TEXT, PRIMARY KEY (batch_id, kind, key))",
        table='journal_selector_batch_records',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_core:open_db',
        sql_fingerprint="CREATE TABLE IF NOT EXISTS journal_selector_batches (batch_id TEXT PRIMARY KEY, status TEXT NOT NULL CHECK (status IN ('begin_only','completed','tainted')), action_count INTEGER, action_set_hash TEXT, begin_segment TEXT, begin_offset INTEGER, earliest_commit_segment TEXT, earliest_commit_offset INTEGER)",
        table='journal_selector_batches',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_core:open_db',
        sql_fingerprint='CREATE TABLE IF NOT EXISTS journal_selector_state (id INTEGER PRIMARY KEY CHECK (id = 1), generation_record_path TEXT, generation_stamped_at_utc TEXT, covered_segment TEXT, covered_offset INTEGER, next_sequence INTEGER NOT NULL DEFAULT 0, selector_version INTEGER NOT NULL, cutover_seen INTEGER NOT NULL DEFAULT 0, cutover_account_key TEXT)',
        table='journal_selector_state',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_core:open_db',
        sql_fingerprint='CREATE TABLE IF NOT EXISTS outcome_quarantine_axis_state (generation INTEGER NOT NULL, account_key TEXT NOT NULL, axis TEXT NOT NULL, state TEXT NOT NULL, waiting_for TEXT, coverage_id TEXT, witness_id TEXT, release_id TEXT, revocation TEXT, since TEXT, recovered_at TEXT, not_before INTEGER, witness_key TEXT, PRIMARY KEY (generation, account_key, axis))',
        table='outcome_quarantine_axis_state',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_core:open_db',
        sql_fingerprint='CREATE TABLE IF NOT EXISTS outcome_quarantine_bounds (scope TEXT NOT NULL, axis TEXT NOT NULL, bounds_json TEXT NOT NULL, PRIMARY KEY (scope, axis))',
        table='outcome_quarantine_bounds',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_core:open_db',
        sql_fingerprint='CREATE TABLE IF NOT EXISTS outcome_quarantine_episodes (opener_segment TEXT, opener_offset INTEGER, opened_at TEXT, closer_segment TEXT, closer_offset INTEGER, closed_at TEXT, PRIMARY KEY (opener_segment, opener_offset))',
        table='outcome_quarantine_episodes',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_core:open_db',
        sql_fingerprint='CREATE TABLE IF NOT EXISTS outcome_quarantine_triggers (seq INTEGER PRIMARY KEY, segment TEXT, byte_offset INTEGER, kind TEXT NOT NULL, reason TEXT NOT NULL, at TEXT)',
        table='outcome_quarantine_triggers',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_core:open_db',
        sql_fingerprint="CREATE TABLE IF NOT EXISTS percent_milestones ( id INTEGER PRIMARY KEY AUTOINCREMENT, captured_at_utc TEXT NOT NULL, week_start_date TEXT NOT NULL, week_end_date TEXT NOT NULL, week_start_at TEXT, week_end_at TEXT, percent_threshold INTEGER NOT NULL, cumulative_cost_usd REAL NOT NULL, marginal_cost_usd REAL, usage_snapshot_id INTEGER NOT NULL, cost_snapshot_id INTEGER NOT NULL, reset_event_id INTEGER NOT NULL DEFAULT 0, account_key TEXT NOT NULL DEFAULT 'unattributed', UNIQUE(account_key, week_start_date, percent_threshold, reset_event_id) )",
        table='percent_milestones',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_core:open_db',
        sql_fingerprint="CREATE TABLE IF NOT EXISTS project_budget_milestones ( id INTEGER PRIMARY KEY AUTOINCREMENT, week_start_at TEXT NOT NULL, project_key TEXT NOT NULL, -- canonical git-root (bucket_path) threshold INTEGER NOT NULL, budget_usd REAL NOT NULL, -- project's target snapshotted AT crossing spent_usd REAL NOT NULL, consumption_pct REAL NOT NULL, crossed_at_utc TEXT NOT NULL, alerted_at TEXT, account_key TEXT NOT NULL DEFAULT '*', -- account-blind this epic (spec §6): always '*' UNIQUE(account_key, week_start_at, project_key, threshold) )",
        table='project_budget_milestones',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_core:open_db',
        sql_fingerprint="CREATE TABLE IF NOT EXISTS projected_milestones ( id INTEGER PRIMARY KEY AUTOINCREMENT, week_start_at TEXT NOT NULL, -- period-start instant (subscription-week OR calendar period-start; back-compat name) period TEXT, -- configured period at crossing; NULL = pre-011 unknown (migration 011) metric TEXT NOT NULL, -- 'weekly_pct' | 'budget_usd' | 'codex_budget_usd' threshold INTEGER NOT NULL, -- 90 | 100 projected_value REAL NOT NULL, denominator REAL NOT NULL, -- target_usd (budget / codex_budget) | 100.0 (weekly) crossed_at_utc TEXT NOT NULL, alerted_at TEXT, account_key TEXT NOT NULL DEFAULT '*', -- '*' for vendor-budget metrics; real account for weekly_pct (Task 3) UNIQUE(account_key, week_start_at, period, metric, threshold) )",
        table='projected_milestones',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_core:open_db',
        sql_fingerprint='CREATE TABLE IF NOT EXISTS stats_publication_stamp (record_path TEXT NOT NULL, started_at_utc TEXT NOT NULL, stamped_at_utc TEXT NOT NULL)',
        table='stats_publication_stamp',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_core:open_db',
        sql_fingerprint='CREATE TABLE IF NOT EXISTS stats_quota_projection_state (id INTEGER PRIMARY KEY CHECK (id = 1), incomplete INTEGER NOT NULL DEFAULT 0, target_version INTEGER NOT NULL DEFAULT 0, recovery_target_json TEXT)',
        table='stats_quota_projection_state',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_core:open_db',
        sql_fingerprint='CREATE TABLE IF NOT EXISTS usage_snapshot_suppressions (journal_id TEXT PRIMARY KEY)',
        table='usage_snapshot_suppressions',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_core:open_db',
        sql_fingerprint="CREATE TABLE IF NOT EXISTS week_reset_events ( id INTEGER PRIMARY KEY AUTOINCREMENT, detected_at_utc TEXT NOT NULL, old_week_end_at TEXT NOT NULL, new_week_end_at TEXT NOT NULL, effective_reset_at_utc TEXT NOT NULL, observed_pre_credit_pct REAL, account_key TEXT NOT NULL DEFAULT 'unattributed', origin_observation_id TEXT )",
        table='week_reset_events',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_core:open_db',
        sql_fingerprint="CREATE TABLE IF NOT EXISTS weekly_cost_snapshots ( id INTEGER PRIMARY KEY AUTOINCREMENT, captured_at_utc TEXT NOT NULL, week_start_date TEXT NOT NULL, week_end_date TEXT NOT NULL, week_start_at TEXT, week_end_at TEXT, range_start_iso TEXT, range_end_iso TEXT, cost_usd REAL NOT NULL, source TEXT NOT NULL DEFAULT 'cctally-range-cost', mode TEXT NOT NULL DEFAULT 'auto', project TEXT, account_key TEXT NOT NULL DEFAULT 'unattributed' )",
        table='weekly_cost_snapshots',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_core:open_db',
        sql_fingerprint="CREATE TABLE IF NOT EXISTS weekly_credit_floors ( id INTEGER PRIMARY KEY AUTOINCREMENT, week_start_date TEXT NOT NULL, effective_at_utc TEXT NOT NULL, observed_pre_credit_pct REAL NOT NULL, applied_at_utc TEXT NOT NULL, account_key TEXT NOT NULL DEFAULT 'unattributed', UNIQUE(account_key, week_start_date, effective_at_utc) )",
        table='weekly_credit_floors',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_core:open_db',
        sql_fingerprint='CREATE TABLE IF NOT EXISTS weekly_reset_debounce_state ( account_key TEXT PRIMARY KEY, week_start_date TEXT NOT NULL, week_end_at TEXT NOT NULL, baseline_pct REAL NOT NULL, first_zero_at_utc TEXT NOT NULL, first_zero_observation_id TEXT )',
        table='weekly_reset_debounce_state',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_core:open_db',
        sql_fingerprint="CREATE TABLE IF NOT EXISTS weekly_usage_snapshots ( id INTEGER PRIMARY KEY AUTOINCREMENT, captured_at_utc TEXT NOT NULL, week_start_date TEXT NOT NULL, week_end_date TEXT NOT NULL, week_start_at TEXT, week_end_at TEXT, weekly_percent REAL NOT NULL, page_url TEXT, source TEXT NOT NULL DEFAULT 'userscript', payload_json TEXT NOT NULL, account_key TEXT NOT NULL DEFAULT 'unattributed', weekly_observation_held INTEGER NOT NULL DEFAULT 0 CHECK (weekly_observation_held IN (0, 1)) )",
        table='weekly_usage_snapshots',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_core:open_db',
        sql_fingerprint='CREATE TRIGGER IF NOT EXISTS trg_usage_snapshot_suppression AFTER DELETE ON weekly_usage_snapshots BEGIN INSERT OR IGNORE INTO usage_snapshot_suppressions (journal_id) SELECT OLD.journal_id WHERE OLD.journal_id IS NOT NULL; UPDATE percent_milestones SET usage_snapshot_id = 0 WHERE usage_snapshot_id = OLD.id; UPDATE five_hour_milestones SET usage_snapshot_id = 0 WHERE usage_snapshot_id = OLD.id; END',
        table='usage_snapshot_suppressions',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_core:open_db',
        sql_fingerprint='CREATE UNIQUE INDEX IF NOT EXISTS idx_week_reset_events_legacy_tuple ON week_reset_events(account_key, old_week_end_at, new_week_end_at) WHERE origin_observation_id IS NULL',
        table='week_reset_events',
        keys=(),
        predicate='origin_observation_id IS NULL',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_core:open_db',
        sql_fingerprint='CREATE UNIQUE INDEX IF NOT EXISTS idx_week_reset_events_origin ON week_reset_events(account_key, origin_observation_id) WHERE origin_observation_id IS NOT NULL',
        table='week_reset_events',
        keys=(),
        predicate='origin_observation_id IS NOT NULL',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_core:open_db',
        sql_fingerprint='SELECT 1 FROM five_hour_blocks LIMIT 1',
        table='five_hour_blocks',
        keys=(),
        predicate='',
        ordering='',
        selected=('1',),
        effects='read',
        classes=('cross-period',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_core:open_db',
        sql_fingerprint='SELECT 1 FROM weekly_usage_snapshots WHERE five_hour_resets_at IS NOT NULL AND five_hour_window_key IS NULL LIMIT 1',
        table='weekly_usage_snapshots',
        keys=(),
        predicate='five_hour_resets_at IS NOT NULL AND five_hour_window_key IS NULL',
        ordering='',
        selected=('1',),
        effects='read',
        classes=('cross-period',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_core:open_db',
        sql_fingerprint='SELECT 1 FROM weekly_usage_snapshots WHERE five_hour_window_key IS NOT NULL AND five_hour_percent IS NOT NULL LIMIT 1',
        table='weekly_usage_snapshots',
        keys=(),
        predicate='five_hour_window_key IS NOT NULL AND five_hour_percent IS NOT NULL',
        ordering='',
        selected=('1',),
        effects='read',
        classes=('cross-period',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_core:open_db',
        sql_fingerprint='SELECT id, five_hour_resets_at FROM weekly_usage_snapshots WHERE five_hour_resets_at IS NOT NULL AND five_hour_window_key IS NULL',
        table='weekly_usage_snapshots',
        keys=(),
        predicate='five_hour_resets_at IS NOT NULL AND five_hour_window_key IS NULL',
        ordering='',
        selected=('id', 'five_hour_resets_at'),
        effects='read',
        classes=('cross-period',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_core:open_db',
        sql_fingerprint='SELECT name FROM schema_migrations_skipped',
        table='schema_migrations_skipped',
        keys=(),
        predicate='',
        ordering='',
        selected=('name',),
        effects='read',
        classes=('cross-period',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_core:open_db',
        sql_fingerprint='UPDATE journal_cursor SET applied_segment = segment, applied_offset = offset WHERE applied_segment IS NULL AND applied_offset IS NULL',
        table='journal_cursor',
        keys=(),
        predicate='applied_segment IS NULL AND applied_offset IS NULL',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_core:open_db',
        sql_fingerprint='UPDATE weekly_usage_snapshots SET five_hour_window_key = ? WHERE id = ?',
        table='weekly_usage_snapshots',
        keys=('id',),
        predicate='id = ?',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    # Reviewed re-pin (#797/#823/#840 Task 2, base 5f3db4ddd), for open_db
    # #1, #2 and #3. Changed: only the producer `open_db` itself, whose
    # epoch-1019 schema block now also creates `claude_oauth_samples`, its
    # two indexes and `claude_weekly_observation_decisions`, and creates
    # `five_hour_credit_confirmation_state` with four more NULLABLE
    # columns. Those are literal statements, registered as their own MAINT
    # contracts above. No line of these three dynamic sites, their helpers
    # or the bindings they read changed, so each site's table selection,
    # predicates, ordering, selected columns, execution condition and
    # read-only effect are unchanged and the contract and its MAINT inert
    # rule stand.
    # Reviewed re-pin (#1019/#1014 Task A, base 5b15db929), for open_db #1,
    # #2 and #3. Changed: only bindings these sites read through `open_db`'s
    # closure — `STATS_INDEX_EPOCH` 1019 -> 1020 (spec 4.7 C6), and the
    # `_init_paths_from_env` assignments of APP_DIR, DB_PATH, LOG_DIR,
    # HOOK_TICK_LOG_DIR and STATUSLINE_ACCOUNT_BOUND_DIR, whose statements
    # changed because the same function now also assigns the retired v2 root
    # and the revision-3 cache path and names the v3 root. DB_PATH's value is
    # unchanged. No SQL, table selection, predicate, ordering, selected column,
    # execution condition or effect changed, so each contract and its MAINT
    # inert rule stand.
    # Reviewed re-pin (#943 T3, base c5419d209), for open_db #1. Changed: only
    # bindings this site reads — `STATS_INDEX_EPOCH` 1020 -> 1021 (spec 4.7)
    # and the producer `open_db` itself, whose epoch-1021 schema block now
    # also creates `five_hour_credit_boundaries` with its two journal-id
    # indexes and creates `five_hour_credit_confirmation_state` with the
    # NULLABLE `pending_captured_at_utc` column; those are literal statements,
    # registered as their own MAINT contracts. No SQL, table selection,
    # predicate, ordering, selected column, execution condition or effect of
    # this site changed, so the contract and its inert rule stand.
    # Reviewed re-pin (#956 T5, base af10118c7), for open_db #1. Changed: only
    # the producer `open_db` itself, whose epoch-1021 schema block now also
    # creates `five_hour_block_openings` (the #956 class-2 opening fact, spec
    # 4.6.3) and lists it in the two journal-id index loops; the CREATE TABLE is
    # a literal statement, registered as its own MAINT contract. No SQL, table
    # selection, predicate, ordering, selected column, execution condition or
    # effect of this site changed, so the contract and its inert rule stand.
    # Reviewed re-pin (#1015 T3, base 16b055cae), for open_db #1. Changed: the
    # binding `STATS_INDEX_EPOCH` 1021 -> 1022 (spec 5.1) and the producer
    # `open_db` itself, whose epoch-1022 schema block now also creates
    # `claude_weekly_observation_index` with its (account_key,
    # captured_at_utc) index, `claude_weekly_correction_history`,
    # `claude_weekly_correction_ops`, `correction_batch_lineage` and
    # `correction_batch_footprint`; those are literal statements, registered
    # as their own MAINT contracts. No SQL, table selection, predicate,
    # ordering, selected column, execution condition or effect of this site
    # changed, so the contract and its MAINT inert rule stand.
    # Reviewed re-pin (#948 T-A, base 7e2ea2411), for open_db #1, #2 and #3.
    # Changed: the binding `STATS_INDEX_EPOCH` 1022 -> 1023 and the producer
    # `open_db` itself, whose epoch-1023 schema block no longer creates
    # `outcome_quarantine_envelope` / `outcome_quarantine_certificates` and
    # now creates `outcome_quarantine_episodes`, `outcome_quarantine_bounds`
    # and `outcome_quarantine_axis_state`; those are literal statements,
    # registered as their own MAINT contracts. No SQL, table selection,
    # predicate, ordering, selected column, execution condition or effect of
    # these sites changed, so each contract and its MAINT inert rule stand.
    # Reviewed re-pin (#1018 twin T1, base d94a83792), for open_db #1.
    # Changed: the binding `STATS_INDEX_EPOCH` 1023 -> 1024 (spec 5.1) and the
    # producer `open_db` itself, whose epoch-1024 schema block creates
    # `claude_weekly_observation_index` with the four enriched columns
    # (`weekly_percent`, `weekly_resets_at_utc`, `weekly_reading_genuine`,
    # `weekly_freshness_eligible`) and the partial index
    # `idx_claude_weekly_observation_index_freshness`; those are literal
    # statements, registered as their own MAINT contracts. No SQL, table
    # selection, predicate, ordering, selected column, execution condition or
    # effect of this site changed, so the contract and its MAINT inert rule
    # stand.
    # Reviewed re-pin (#1050 T2, base a858a87ab), for open_db #1. Changed:
    # only the producer `open_db` itself, which now calls the new helper
    # `_ensure_stats_content_revision` before both current-epoch `return
    # conn` paths and after the epoch stamp of the fresh, scratch and cutover
    # schema apply (spec 4.3). That helper installs the content-revision
    # kernel's tables, triggers and index; its statements are registered as
    # their own MAINT contracts under `_lib_stats_content_revision`. No SQL,
    # table selection, predicate, ordering, selected column, execution
    # condition or effect of this site changed, so the contract and its MAINT
    # inert rule stand.
    # Reviewed re-pin (#787 / #861 Task 2, base d77d88bfa), for open_db #1.
    # Changed: only the producer `open_db` itself, which now checks its
    # capability per branch (spec 5.1): `full_open_branch_capability`
    # classifies the branch effect-free before `ensure_dirs()` or any connect,
    # and `require_capability` (STARTUP, WRITE, MAINTENANCE, LAUNCH) raises
    # `QueryAuthorityViolation` under a query authority and returns otherwise.
    # Neither issues a statement against stats.db. No SQL, table selection,
    # predicate, ordering, selected column, parameter, execution condition for
    # an owner caller or effect of this site changed, so the contract and its
    # MAINT inert rule stand.
    # Reviewed re-pin (#1144 S1 I4, base 66416ea4c), for _cctally_core:open_db#1.
    # Changed: only the producer `_cctally_core._init_paths_from_env`, which now
    # also assigns `CACHE_LOCK_ANTIGRAVITY_PATH` (I3, spec §6.7); every path it
    # already assigned (`APP_DIR`, `DB_PATH`, `LOG_DIR`, ...) is computed
    # exactly as before, so only the assigning function's body changed. No SQL,
    # table selection, key, predicate, ordering, selected column, parameter
    # construction, execution condition or write effect of this site changed, so
    # its contract and inert rule stand.
    # Reviewed re-pin (#1145 S2 T2, base 17459c721), for _cctally_core:open_db#1.
    # Changed: the binding `STATS_INDEX_EPOCH` 1024 -> 1025 (spec 6.6) and the producer
    # `open_db` itself, whose epoch-1025 schema block creates
    # `antigravity_quota_frames`, `antigravity_quota_readings`,
    # `antigravity_quota_fold_diagnostics` and their three indexes; those are
    # literal statements, registered as their own MAINT contracts. No SQL,
    # table selection, predicate, ordering, selected column, execution
    # condition or effect of this site changed, so the contract and its MAINT
    # inert rule stand.
    # Reviewed re-pin (#1145 S2 amendment A1, base 2fc0581d6), for _cctally_core:open_db#1.
    # Changed: only the producer `open_db`, whose epoch-1025 schema block now
    # adds `reset_ms` to `antigravity_quota_readings`, makes its two reading
    # indexes partial on usable readings, and creates the frame coordinate
    # index, `antigravity_quota_pairs`, `antigravity_quota_intervals` and
    # `idx_antigravity_quota_intervals_end`; each is a literal statement
    # registered as its own MAINT contract. No SQL, table selection,
    # predicate, ordering, selected column, parameter construction, execution
    # condition or effect of this site changed, so the contract and its MAINT
    # inert rule stand.
    # Reviewed re-pin (#1199 T3, base 69dfbc7eb), for _cctally_core:open_db#1.
    # Changed: only the producer `open_db`, which now raises `StatsDbBusyError`
    # when SQLite reports the store locked at the corruption probe, at the
    # probe after a heal, or at the live epoch read and reconciliation, in
    # place of the heal hook and the corruption guidance. It issues the same
    # statements on the same connection; only the exception a locked store
    # ends in differs. No SQL, table selection, predicate, ordering, selected
    # column, parameter construction or effect of this site changed, so the
    # contract and its MAINT inert rule stand.
    # Reviewed re-pin (#1199 T5; 15e336ebbf1d32c9 -> 6ca09d6f4ebff43b).
    # Changed: only the producer `open_db`, whose recheck of the epoch under
    # the open-time guard now raises `StatsDbBusyError` too for a locked store.
    # The same statements run on the same connection in the same order, so the
    # contract and its MAINT inert rule stand.
    AccessContract(
        function='_cctally_core:open_db',
        sql_fingerprint='dynamic:_cctally_core:open_db#1',
        sql_shape='sha256:b7e0806667713218',
        table='dynamic',
        keys=(),
        predicate='dynamic SQL',
        ordering='',
        selected=(),
        effects='read',
        classes=('cross-period',),
        inert_rule=MAINT,
    ),
    # Reviewed re-pin (#943 T3, base c5419d209), for open_db #2. Changed: only
    # bindings this site reads — `STATS_INDEX_EPOCH` 1020 -> 1021 (spec 4.7)
    # and the producer `open_db` itself, whose epoch-1021 schema block now
    # also creates `five_hour_credit_boundaries` with its two journal-id
    # indexes and creates `five_hour_credit_confirmation_state` with the
    # NULLABLE `pending_captured_at_utc` column; those are literal statements,
    # registered as their own MAINT contracts. No SQL, table selection,
    # predicate, ordering, selected column, execution condition or effect of
    # this site changed, so the contract and its inert rule stand.
    # Reviewed re-pin (#956 T5, base af10118c7), for open_db #2. Changed: only
    # the producer `open_db` itself, whose epoch-1021 schema block now also
    # creates `five_hour_block_openings` (the #956 class-2 opening fact, spec
    # 4.6.3) and lists it in the two journal-id index loops; the CREATE TABLE is
    # a literal statement, registered as its own MAINT contract. No SQL, table
    # selection, predicate, ordering, selected column, execution condition or
    # effect of this site changed, so the contract and its inert rule stand.
    # Reviewed re-pin (#1015 T3, base 16b055cae), for open_db #2. Changed: the
    # binding `STATS_INDEX_EPOCH` 1021 -> 1022 (spec 5.1) and the producer
    # `open_db` itself, whose epoch-1022 schema block now also creates
    # `claude_weekly_observation_index` with its (account_key,
    # captured_at_utc) index, `claude_weekly_correction_history`,
    # `claude_weekly_correction_ops`, `correction_batch_lineage` and
    # `correction_batch_footprint`; those are literal statements, registered
    # as their own MAINT contracts. No SQL, table selection, predicate,
    # ordering, selected column, execution condition or effect of this site
    # changed, so the contract and its MAINT inert rule stand.
    # Reviewed re-pin (#1018 twin T1, base d94a83792), for open_db #2.
    # Changed: the binding `STATS_INDEX_EPOCH` 1023 -> 1024 (spec 5.1) and the
    # producer `open_db` itself, whose epoch-1024 schema block creates
    # `claude_weekly_observation_index` with the four enriched columns
    # (`weekly_percent`, `weekly_resets_at_utc`, `weekly_reading_genuine`,
    # `weekly_freshness_eligible`) and the partial index
    # `idx_claude_weekly_observation_index_freshness`; those are literal
    # statements, registered as their own MAINT contracts. No SQL, table
    # selection, predicate, ordering, selected column, execution condition or
    # effect of this site changed, so the contract and its MAINT inert rule
    # stand.
    # Reviewed re-pin (#1050 T2, base a858a87ab), for open_db #2. Changed:
    # only the producer `open_db` itself, which now calls the new helper
    # `_ensure_stats_content_revision` before both current-epoch `return
    # conn` paths and after the epoch stamp of the fresh, scratch and cutover
    # schema apply (spec 4.3). That helper installs the content-revision
    # kernel's tables, triggers and index; its statements are registered as
    # their own MAINT contracts under `_lib_stats_content_revision`. No SQL,
    # table selection, predicate, ordering, selected column, execution
    # condition or effect of this site changed, so the contract and its MAINT
    # inert rule stand.
    # Reviewed re-pin (#787 / #861 Task 2, base d77d88bfa), for open_db #2.
    # Changed: only the producer `open_db` itself, which now checks its
    # capability per branch (spec 5.1): `full_open_branch_capability`
    # classifies the branch effect-free before `ensure_dirs()` or any connect,
    # and `require_capability` (STARTUP, WRITE, MAINTENANCE, LAUNCH) raises
    # `QueryAuthorityViolation` under a query authority and returns otherwise.
    # Neither issues a statement against stats.db. No SQL, table selection,
    # predicate, ordering, selected column, parameter, execution condition for
    # an owner caller or effect of this site changed, so the contract and its
    # MAINT inert rule stand.
    # Reviewed re-pin (#1144 S1 I4, base 66416ea4c), for _cctally_core:open_db#2.
    # Changed: only the producer `_cctally_core._init_paths_from_env`, which now
    # also assigns `CACHE_LOCK_ANTIGRAVITY_PATH` (I3, spec §6.7); every path it
    # already assigned (`APP_DIR`, `DB_PATH`, `LOG_DIR`, ...) is computed
    # exactly as before, so only the assigning function's body changed. No SQL,
    # table selection, key, predicate, ordering, selected column, parameter
    # construction, execution condition or write effect of this site changed, so
    # its contract and inert rule stand.
    # Reviewed re-pin (#1145 S2 T2, base 17459c721), for _cctally_core:open_db#2.
    # Changed: the binding `STATS_INDEX_EPOCH` 1024 -> 1025 (spec 6.6) and the producer
    # `open_db` itself, whose epoch-1025 schema block creates
    # `antigravity_quota_frames`, `antigravity_quota_readings`,
    # `antigravity_quota_fold_diagnostics` and their three indexes; those are
    # literal statements, registered as their own MAINT contracts. No SQL,
    # table selection, predicate, ordering, selected column, execution
    # condition or effect of this site changed, so the contract and its MAINT
    # inert rule stand.
    # Reviewed re-pin (#1145 S2 amendment A1, base 2fc0581d6), for _cctally_core:open_db#2.
    # Changed: only the producer `open_db`, whose epoch-1025 schema block now
    # adds `reset_ms` to `antigravity_quota_readings`, makes its two reading
    # indexes partial on usable readings, and creates the frame coordinate
    # index, `antigravity_quota_pairs`, `antigravity_quota_intervals` and
    # `idx_antigravity_quota_intervals_end`; each is a literal statement
    # registered as its own MAINT contract. No SQL, table selection,
    # predicate, ordering, selected column, parameter construction, execution
    # condition or effect of this site changed, so the contract and its MAINT
    # inert rule stand.
    # Reviewed re-pin (#1199 T3, base 69dfbc7eb), for _cctally_core:open_db#2.
    # Changed: only the producer `open_db`, which now raises `StatsDbBusyError`
    # when SQLite reports the store locked at the corruption probe, at the
    # probe after a heal, or at the live epoch read and reconciliation, in
    # place of the heal hook and the corruption guidance. It issues the same
    # statements on the same connection; only the exception a locked store
    # ends in differs. No SQL, table selection, predicate, ordering, selected
    # column, parameter construction or effect of this site changed, so the
    # contract and its MAINT inert rule stand.
    # Reviewed re-pin (#1199 T5; afc0fbecb5b9fbbc -> 222229a697c79485).
    # Changed: only the producer `open_db`, whose recheck of the epoch under
    # the open-time guard now raises `StatsDbBusyError` too for a locked store.
    # The same statements run on the same connection in the same order, so the
    # contract and its MAINT inert rule stand.
    AccessContract(
        function='_cctally_core:open_db',
        sql_fingerprint='dynamic:_cctally_core:open_db#2',
        sql_shape='sha256:7d8ef9fe55f53993',
        table='dynamic',
        keys=(),
        predicate='dynamic SQL',
        ordering='',
        selected=(),
        effects='read',
        classes=('cross-period',),
        inert_rule=MAINT,
    ),
    # Reviewed re-pin (#943 T3, base c5419d209), for open_db #3. Changed: only
    # bindings this site reads — `STATS_INDEX_EPOCH` 1020 -> 1021 (spec 4.7)
    # and the producer `open_db` itself, whose epoch-1021 schema block now
    # also creates `five_hour_credit_boundaries` with its two journal-id
    # indexes and creates `five_hour_credit_confirmation_state` with the
    # NULLABLE `pending_captured_at_utc` column; those are literal statements,
    # registered as their own MAINT contracts. No SQL, table selection,
    # predicate, ordering, selected column, execution condition or effect of
    # this site changed, so the contract and its inert rule stand.
    # Reviewed re-pin (#956 T5, base af10118c7), for open_db #3. Changed: only
    # the producer `open_db` itself, whose epoch-1021 schema block now also
    # creates `five_hour_block_openings` (the #956 class-2 opening fact, spec
    # 4.6.3) and lists it in the two journal-id index loops; the CREATE TABLE is
    # a literal statement, registered as its own MAINT contract. No SQL, table
    # selection, predicate, ordering, selected column, execution condition or
    # effect of this site changed, so the contract and its inert rule stand.
    # Reviewed re-pin (#1015 T3, base 16b055cae), for open_db #3. Changed: the
    # binding `STATS_INDEX_EPOCH` 1021 -> 1022 (spec 5.1) and the producer
    # `open_db` itself, whose epoch-1022 schema block now also creates
    # `claude_weekly_observation_index` with its (account_key,
    # captured_at_utc) index, `claude_weekly_correction_history`,
    # `claude_weekly_correction_ops`, `correction_batch_lineage` and
    # `correction_batch_footprint`; those are literal statements, registered
    # as their own MAINT contracts. No SQL, table selection, predicate,
    # ordering, selected column, execution condition or effect of this site
    # changed, so the contract and its MAINT inert rule stand.
    # Reviewed re-pin (#1018 twin T1, base d94a83792), for open_db #3.
    # Changed: the binding `STATS_INDEX_EPOCH` 1023 -> 1024 (spec 5.1) and the
    # producer `open_db` itself, whose epoch-1024 schema block creates
    # `claude_weekly_observation_index` with the four enriched columns
    # (`weekly_percent`, `weekly_resets_at_utc`, `weekly_reading_genuine`,
    # `weekly_freshness_eligible`) and the partial index
    # `idx_claude_weekly_observation_index_freshness`; those are literal
    # statements, registered as their own MAINT contracts. No SQL, table
    # selection, predicate, ordering, selected column, execution condition or
    # effect of this site changed, so the contract and its MAINT inert rule
    # stand.
    # Reviewed re-pin (#1050 T2, base a858a87ab), for open_db #3. Changed:
    # only the producer `open_db` itself, which now calls the new helper
    # `_ensure_stats_content_revision` before both current-epoch `return
    # conn` paths and after the epoch stamp of the fresh, scratch and cutover
    # schema apply (spec 4.3). That helper installs the content-revision
    # kernel's tables, triggers and index; its statements are registered as
    # their own MAINT contracts under `_lib_stats_content_revision`. No SQL,
    # table selection, predicate, ordering, selected column, execution
    # condition or effect of this site changed, so the contract and its MAINT
    # inert rule stand.
    # Reviewed re-pin (#787 / #861 Task 2, base d77d88bfa), for open_db #3.
    # Changed: only the producer `open_db` itself, which now checks its
    # capability per branch (spec 5.1): `full_open_branch_capability`
    # classifies the branch effect-free before `ensure_dirs()` or any connect,
    # and `require_capability` (STARTUP, WRITE, MAINTENANCE, LAUNCH) raises
    # `QueryAuthorityViolation` under a query authority and returns otherwise.
    # Neither issues a statement against stats.db. No SQL, table selection,
    # predicate, ordering, selected column, parameter, execution condition for
    # an owner caller or effect of this site changed, so the contract and its
    # MAINT inert rule stand.
    # Reviewed re-pin (#1144 S1 I4, base 66416ea4c), for _cctally_core:open_db#3.
    # Changed: only the producer `_cctally_core._init_paths_from_env`, which now
    # also assigns `CACHE_LOCK_ANTIGRAVITY_PATH` (I3, spec §6.7); every path it
    # already assigned (`APP_DIR`, `DB_PATH`, `LOG_DIR`, ...) is computed
    # exactly as before, so only the assigning function's body changed. No SQL,
    # table selection, key, predicate, ordering, selected column, parameter
    # construction, execution condition or write effect of this site changed, so
    # its contract and inert rule stand.
    # Reviewed re-pin (#1145 S2 T2, base 17459c721), for _cctally_core:open_db#3.
    # Changed: the binding `STATS_INDEX_EPOCH` 1024 -> 1025 (spec 6.6) and the producer
    # `open_db` itself, whose epoch-1025 schema block creates
    # `antigravity_quota_frames`, `antigravity_quota_readings`,
    # `antigravity_quota_fold_diagnostics` and their three indexes; those are
    # literal statements, registered as their own MAINT contracts. No SQL,
    # table selection, predicate, ordering, selected column, execution
    # condition or effect of this site changed, so the contract and its MAINT
    # inert rule stand.
    # Reviewed re-pin (#1145 S2 amendment A1, base 2fc0581d6), for _cctally_core:open_db#3.
    # Changed: only the producer `open_db`, whose epoch-1025 schema block now
    # adds `reset_ms` to `antigravity_quota_readings`, makes its two reading
    # indexes partial on usable readings, and creates the frame coordinate
    # index, `antigravity_quota_pairs`, `antigravity_quota_intervals` and
    # `idx_antigravity_quota_intervals_end`; each is a literal statement
    # registered as its own MAINT contract. No SQL, table selection,
    # predicate, ordering, selected column, parameter construction, execution
    # condition or effect of this site changed, so the contract and its MAINT
    # inert rule stand.
    # Reviewed re-pin (#1199 T3, base 69dfbc7eb), for _cctally_core:open_db#3.
    # Changed: only the producer `open_db`, which now raises `StatsDbBusyError`
    # when SQLite reports the store locked at the corruption probe, at the
    # probe after a heal, or at the live epoch read and reconciliation, in
    # place of the heal hook and the corruption guidance. It issues the same
    # statements on the same connection; only the exception a locked store
    # ends in differs. No SQL, table selection, predicate, ordering, selected
    # column, parameter construction or effect of this site changed, so the
    # contract and its MAINT inert rule stand.
    # Reviewed re-pin (#1199 T5; 0522dc0e5dd28d03 -> 05943b35a3061deb).
    # Changed: only the producer `open_db`, whose recheck of the epoch under
    # the open-time guard now raises `StatsDbBusyError` too for a locked store.
    # The same statements run on the same connection in the same order, so the
    # contract and its MAINT inert rule stand.
    AccessContract(
        function='_cctally_core:open_db',
        sql_fingerprint='dynamic:_cctally_core:open_db#3',
        sql_shape='sha256:77ce9693e3a9eecd',
        table='dynamic',
        keys=(),
        predicate='dynamic SQL',
        ordering='',
        selected=(),
        effects='read',
        classes=('cross-period',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_core:weekly_held_exclusion',
        sql_fingerprint='PRAGMA table_info(weekly_usage_snapshots)',
        table='weekly_usage_snapshots',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='read',
        classes=('cross-period',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_forecast:_apply_midweek_reset_override',
        sql_fingerprint='SELECT effective_reset_at_utc FROM week_reset_events WHERE new_week_end_at = ? AND datetime(detected_at_utc) <= datetime(?) ORDER BY datetime(detected_at_utc) DESC LIMIT 1',
        table='week_reset_events',
        keys=('new_week_end_at',),
        predicate='new_week_end_at = ? AND datetime(detected_at_utc) <= datetime(?)',
        ordering='datetime(detected_at_utc) DESC',
        selected=('effective_reset_at_utc',),
        effects='read',
        classes=('period-keyed', 'range-keyed'),
        inert_rule=Q7,
    ),
    AccessContract(
        function='_cctally_forecast:_fetch_current_week_snapshots',
        sql_fingerprint='dynamic:_cctally_forecast:_fetch_current_week_snapshots#1',
        # Reviewed re-pin (#1018 twin T3, base 90dc7562c): the opt-in
        # `include_journal_id` binding appends `, journal_id` to the selected
        # columns (after the optional account, before the trailing row id).
        # Read-only; no predicate, ordering or account scope changed, and
        # every existing caller's selected columns are unchanged.
        sql_shape='sha256:9e126e751be4da6b',
        table='dynamic',
        keys=(),
        predicate='dynamic SQL',
        ordering='',
        selected=(),
        effects='read',
        classes=('cross-period',),
        inert_rule=Q7,
    ),
    AccessContract(
        function='_cctally_forecast:_fetch_current_week_snapshots',
        sql_fingerprint='dynamic:_cctally_forecast:_fetch_current_week_snapshots#2',
        # Reviewed re-pin (#1018 twin T3, base 90dc7562c): the opt-in
        # `include_journal_id` binding appends `, journal_id` to the selected
        # columns (after the optional account, before the trailing row id).
        # Read-only; no predicate, ordering or account scope changed, and
        # every existing caller's selected columns are unchanged.
        sql_shape='sha256:144e218d4af90f27',
        table='dynamic',
        keys=(),
        predicate='dynamic SQL',
        ordering='',
        selected=(),
        effects='read',
        classes=('cross-period',),
        inert_rule=Q7,
    ),
    AccessContract(
        function='_cctally_forecast:_fetch_current_week_snapshots',
        sql_fingerprint='dynamic:_cctally_forecast:_fetch_current_week_snapshots#3',
        # Reviewed re-pin (#1018 twin T3, base 90dc7562c): the opt-in
        # `include_journal_id` binding appends `, journal_id` to the selected
        # columns (after the optional account, before the trailing row id).
        # Read-only; no predicate, ordering or account scope changed, and
        # every existing caller's selected columns are unchanged.
        sql_shape='sha256:210baccc777fcd1e',
        table='dynamic',
        keys=(),
        predicate='dynamic SQL',
        ordering='',
        selected=(),
        effects='read',
        classes=('cross-period',),
        inert_rule=Q7,
    ),
    AccessContract(
        function='_cctally_forecast:_fetch_current_week_snapshots',
        sql_fingerprint='dynamic:_cctally_forecast:_fetch_current_week_snapshots#4',
        # Reviewed re-pin (#1018 twin T3, base 90dc7562c): the opt-in
        # `include_journal_id` binding appends `, journal_id` to the selected
        # columns (after the optional account, before the trailing row id).
        # Read-only; no predicate, ordering or account scope changed, and
        # every existing caller's selected columns are unchanged.
        sql_shape='sha256:fe11d3e5ad616f9f',
        table='dynamic',
        keys=(),
        predicate='dynamic SQL',
        ordering='',
        selected=(),
        effects='read',
        classes=('cross-period',),
        inert_rule=Q7,
    ),
    AccessContract(
        function='_cctally_journal:_apply_account_last_seen',
        sql_fingerprint='UPDATE accounts SET last_seen_utc = ? WHERE account_key = ? AND (last_seen_utc IS NULL OR ? > last_seen_utc)',
        table='accounts',
        keys=('account_key',),
        predicate='account_key = ? AND (last_seen_utc IS NULL OR ? > last_seen_utc)',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton', 'range-keyed'),
        inert_rule=ACCOUNTS,
    ),
    # Reviewed re-pin (#980 D3, base 5b021b820), for _apply_quota_records #1
    # and #2. Changed (`~ producer`): only the producer's bookkeeping around
    # its two dynamic statements. It now compares `cache.total_changes`
    # before and after the batch, collects each executed record's root,
    # raw reset and canonical anchor into in-memory spans, and, when the
    # batch changed rows, calls `_cctally_cache.add_codex_finalization_debt`
    # (a `cache_meta` read and write) with `model` from
    # `_codex_unresolved_quota_model_exists` (one indexed probe of
    # `quota_window_snapshots`), all on the same cache.db connection and
    # transaction. The natural-key read and the INSERT/UPSERT this pin
    # covers keep their table selection, predicate, ordering, selected
    # columns, parameter construction, execution conditions and effects, so
    # the contract and its inert rule stand.
    #
    # Reviewed re-pin (#982 #975 T1, base 3d3e759da), for #1 and #2.
    # Changed (`~ producer`): only the producer's choice of reset-anchor
    # resolver. It gains an optional `anchors=` argument; when given, it is
    # used in place of the per-call `_codex_anchor_resolver(cache)` (the
    # history provenance drain passes a resolver seeded from copies of its
    # committed-evidence base), and it is ignored when the cache lacks the
    # anchor column, exactly as the per-call resolver was. Every other caller
    # omits it and is unchanged. The resolver only computes the
    # `canonical_resets_at_utc` value the INSERT/UPSERT binds, as before; the
    # natural-key read and the INSERT/UPSERT keep their table selection,
    # predicate, ordering, selected columns, parameter construction,
    # execution conditions and effects, so the contract and its inert rule
    # stand.
    # Reviewed re-pin (#973 T2, base 15c040680), for #1 and #2. Changed
    # (`~ producer`): `_apply_quota_records` gains an optional `coordinates=`
    # argument and an early branch. When cache migration 062 is applied
    # (`_cctally_db.codex_quota_placement_active`, two exact-name marker
    # reads registered below) it returns `_apply_placed_quota_records`
    # instead, which places the batch through `_lib_codex_quota_store`
    # (cache.db `codex_quota_occurrences` and `quota_window_snapshots` on the
    # same connection and transaction; its one dynamic read is registered
    # below). Otherwise it drops any `codex_quota_occurrence` record from the
    # batch and runs exactly the previous body: the conflict comparison now
    # reads the stamp through `_normalized_quota_stamp` (the `unattributed`
    # sentinel compares as None, spec 5.12), which only suppresses a stderr
    # line. The natural-key read and the INSERT/UPSERT this pin covers keep
    # their table selection, predicate, ordering, selected columns, parameter
    # construction, execution conditions and effects, and every access stays
    # provider-codex quota state, so the contract and its inert rule stand.
    # Reviewed re-pin (#973 A3-2, base c1cdc9876; #1 28b2f5329c12269f ->
    # 75b8f9b6d0dd7206, #2 c4c07479898c228f -> 053380a965aee41e). Changed:
    # only the producer's body. `_apply_quota_records` gains an optional
    # `budget` (the outer transaction's C8 `TransactionBudget`) that it passes
    # to `_apply_placed_quota_records` and `_place_decided_domains`, so a
    # placement that does not fit is owed in the cache instead of arming the
    # recovery obligation. No added or removed dependency; both statements'
    # SQL, table selection, keys, predicate, ordering, selected columns,
    # parameters, execution conditions and read-only effect are unchanged,
    # and every access stays provider-codex quota state, so the contracts and
    # their CODEX inert rule stand.
    AccessContract(
        function='_cctally_journal:_apply_quota_records',
        sql_fingerprint='dynamic:_cctally_journal:_apply_quota_records#1',
        sql_shape='sha256:75b8f9b6d0dd7206',
        table='dynamic',
        keys=(),
        predicate='dynamic SQL',
        ordering='',
        selected=(),
        effects='read',
        classes=('cross-period',),
        inert_rule=CODEX,
    ),
    AccessContract(
        function='_cctally_journal:_apply_quota_records',
        sql_fingerprint='dynamic:_cctally_journal:_apply_quota_records#2',
        sql_shape='sha256:053380a965aee41e',
        table='dynamic',
        keys=(),
        predicate='dynamic SQL',
        ordering='',
        selected=(),
        effects='read',
        classes=('cross-period',),
        inert_rule=CODEX,
    ),
    # #973 T2: the placement gate. Two exact-name reads of the cache.db
    # migration markers decide whether quota records place through the
    # occurrence store; neither is a Claude input.
    AccessContract(
        function='_cctally_db:codex_quota_placement_active',
        sql_fingerprint='SELECT 1 FROM schema_migrations WHERE name = ?',
        table='schema_migrations',
        keys=('name',),
        predicate='name = ?',
        ordering='',
        selected=('1',),
        effects='read',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_db:codex_quota_placement_active',
        sql_fingerprint='SELECT 1 FROM schema_migrations_skipped WHERE name = ?',
        table='schema_migrations_skipped',
        keys=('name',),
        predicate='name = ?',
        ordering='',
        selected=('1',),
        effects='read',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    # #1244: tail repair binds migration 062 once for both cache.db
    # ledgers. Either an applied or a skipped stamp rules out an upgrade
    # obligation left by a downgrade. Neither lookup reads detector input.
    AccessContract(
        function='_cctally_journal:_legacy_tail_quota_upgrade',
        sql_fingerprint=('SELECT 1 FROM schema_migrations WHERE name = ?1 '
                         'UNION ALL SELECT 1 FROM schema_migrations_skipped WHERE name = ?1'),
        table='schema_migrations',
        keys=('name',),
        predicate='name = ?1',
        ordering='',
        selected=('1',),
        effects='read',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    # #1015 T7 contract review: the evidence backfill also fills the
    # nullable `fit_lineage` column (spec 5.6) with COALESCE, so a lineage
    # already folded is never erased. Same table, natural-key predicate and
    # write effect; the column is read only by the calibration lineage
    # readers, never by a detector decision.
    AccessContract(
        function='_cctally_journal:_backfill_meter_rate_change_evidence',
        sql_fingerprint='UPDATE meter_rate_change_events SET withholding_status = COALESCE(withholding_status, ?), detector_input_causes = COALESCE(detector_input_causes, ?), composition_provenance = COALESCE(composition_provenance, ?), baseline_withheld_days = COALESCE(baseline_withheld_days, ?), fit_lineage = COALESCE(fit_lineage, ?) WHERE provider = ? AND account_key = ? AND effective_from = ?',
        table='meter_rate_change_events',
        keys=('provider', 'account_key', 'effective_from'),
        predicate='provider = ? AND account_key = ? AND effective_from = ?',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=JOURNAL,
    ),
    AccessContract(
        function='_cctally_journal:_build_harvest_evt',
        sql_fingerprint='dynamic:_cctally_journal:_build_harvest_evt#1',
        sql_shape='sha256:3fbdfb012d609e28',
        table='dynamic',
        keys=(),
        predicate='dynamic SQL',
        ordering='',
        selected=(),
        effects='read',
        classes=('cross-period',),
        inert_rule=JOURNAL,
    ),
    AccessContract(
        function='_cctally_journal:_keep_five_hour_retirement',
        sql_fingerprint='SELECT five_hour_percent, five_hour_resets_at, five_hour_window_key, weekly_observation_held FROM weekly_usage_snapshots WHERE id = ?',
        table='weekly_usage_snapshots',
        keys=('id',),
        predicate='id = ?',
        ordering='',
        selected=('five_hour_percent', 'five_hour_resets_at', 'five_hour_window_key', 'weekly_observation_held'),
        effects='read',
        classes=('period-keyed',),
        inert_rule=JOURNAL,
    ),
    AccessContract(
        function='_cctally_journal:_keep_weekly_retirement',
        sql_fingerprint='SELECT weekly_observation_held, five_hour_percent, five_hour_resets_at FROM weekly_usage_snapshots WHERE id = ?',
        table='weekly_usage_snapshots',
        keys=('id',),
        predicate='id = ?',
        ordering='',
        selected=('weekly_observation_held', 'five_hour_percent', 'five_hour_resets_at'),
        effects='read',
        classes=('period-keyed',),
        inert_rule=JOURNAL,
    ),
    # #840 (spec section 4.8): the convergence keepers keep a retirement only
    # through exact effective suppression membership. The candidates are the
    # active effective decisions whose retained record names the snapshot id;
    # membership is decided on the decoded payload's exact `suppression` list,
    # so a row is matched by exact logical identity, never by a percentage band.
    AccessContract(
        function='_cctally_journal:_suppression_retires',
        sql_fingerprint="SELECT event_id, event_json FROM journal_effective_events WHERE status = 'active' AND event_json LIKE ?",
        table='journal_effective_events',
        keys=(),
        predicate="status = 'active' AND event_json LIKE ?",
        ordering='',
        selected=('event_id', 'event_json'),
        effects='read',
        classes=('cross-period',),
        inert_rule=JOURNAL,
    ),
    AccessContract(
        function='_cctally_journal:_converge_row_from_effective',
        sql_fingerprint='SELECT account_key, five_hour_window_key FROM five_hour_blocks WHERE id = ?',
        table='five_hour_blocks',
        keys=('id',),
        predicate='id = ?',
        ordering='',
        selected=('account_key', 'five_hour_window_key'),
        effects='read',
        classes=('period-keyed',),
        inert_rule=JOURNAL,
    ),
    # Reviewed re-pin (#797/#823/#840 Task 6 Part B, base 79847ac5a). Changed:
    # the producer `_converge_row_from_effective` takes a `suppressors`
    # keyword and passes it, with the converged event id, to
    # `_keep_five_hour_retirement` and `_keep_weekly_retirement`, which now
    # keep a retirement only through exact effective suppression membership
    # (`_suppression_retires`, its own contract above) instead of the removed
    # credit-band and five-hour-credit reads (their three contracts are
    # removed). Both sites' target-table `SELECT id ... WHERE journal_id = ?`
    # and `UPDATE ... WHERE id = ?`, their keys, predicates, execution
    # conditions and effects are unchanged, so the contracts and their inert
    # rules stand.
    # Reviewed re-pin (#1019/#1014 Task A, base 5b15db929), for both sites.
    # Changed: `_lib_account_protocol.strip_stamp` now also strips `wpx`
    # (new bindings SUCCESSOR_REVISION_KEY and _STAMP_KEYS), the semantic
    # comparison of a converged event, and the `_init_paths_from_env` path
    # assignments (see open_db above). The target-table SELECT/UPDATE, keys,
    # predicates, execution conditions and effects are unchanged, so the
    # contracts and inert rules stand.
    # Reviewed re-pin (#956 T5, base af10118c7), for
    # _converge_row_from_effective #1. Changed: the producer, which now ends
    # with the opening fact's coupled convergence (`_converge_opened_block`, its
    # statements registered as their own contracts) when the target is
    # `five_hour_block_openings`; and the `_EVT_SPECS` binding, whose
    # `five_hour_block_open` spec carries the applier
    # `_apply_five_hour_block_open`, so the closure now follows it into
    # `_apply_generic_evt` (and from there `_insert_or_ignore`,
    # `_resolve_fold_ref`, `_resolve_ref`, `_derived_fk_value`,
    # `_report_unresolved_fold_reference`, `_SUPPRESSIBLE_FOLD_REFS`,
    # `JournalError`, `UnresolvedFoldReference`), `_block_opening_row` and
    # `_materialize_opened_block`. This site still reads `spec.table` from the
    # spec, never its applier, and the dynamic statement it executes is
    # unchanged. No SQL, table selection, predicate, ordering, selected column,
    # execution condition or effect of this site changed, so the contract and
    # its inert rule stand.
    # Reviewed re-pin (#1015 T7, base 7455ca434), for _converge_row_from_effective #1. Changed: only the
    # fold machinery this site reaches through bindings: `_EVT_SPECS` gained
    # the table-less `meter_rate_change_supersession` spec (order 46), whose
    # applier `_apply_meter_rate_change_supersession` calls
    # `_insert_meter_rate_change_supersession` (a literal INSERT OR IGNORE,
    # registered as its own contract) and reads `MRC_SUPERSESSION_REASON`
    # and `_canonical_json_or_none`; `_MeterRateChangeRow` gained the
    # nullable `fit_lineage` field, which `_meter_rate_change_row` fills
    # through `_canonical_json_or_none` and
    # `_backfill_meter_rate_change_evidence` COALESCEs (its literal UPDATE is
    # reviewed beside its own contract). A table-less spec returns
    # `CONVERGE_DROPPED` before this site's statement, which still names the
    # spec's table. No SQL, table selection, predicate, ordering, selected
    # column, execution condition or effect of this site changed, so the
    # contract and its inert rule stand.
    # Reviewed re-pin (#1144 S1 I4, base 66416ea4c), for
    # _cctally_journal:_converge_row_from_effective#1. Changed: only the
    # producer `_cctally_core._init_paths_from_env`, which now also assigns
    # `CACHE_LOCK_ANTIGRAVITY_PATH` (I3, spec §6.7); every path it already
    # assigned (`APP_DIR`, `DB_PATH`, `LOG_DIR`, ...) is computed exactly as
    # before, so only the assigning function's body changed. No SQL, table
    # selection, key, predicate, ordering, selected column, parameter
    # construction, execution condition or write effect of this site changed, so
    # its contract and inert rule stand.
    AccessContract(
        function='_cctally_journal:_converge_row_from_effective',
        sql_fingerprint='dynamic:_cctally_journal:_converge_row_from_effective#1',
        # #1145 S2 T9 reviewed re-pin (base 511d11dd0): the only changed
        # dependency is the computed-by `_apply_quota_threshold_event`, which now
        # inserts an `antigravity`-sourced terminal event with the same `INSERT OR
        # IGNORE` statement and returns before the Codex conflict handling (the
        # first committed decision of a natural key stands, spec 6.12). A Codex or
        # legacy event takes exactly the previous path. This site's SQL, table
        # selection, predicate, ordering, selected columns, execution condition and
        # effect are unchanged, so the contract and its inert rule stand.
        sql_shape='sha256:cbc970039d5efdc8',
        table='dynamic',
        keys=(),
        predicate='dynamic SQL',
        ordering='',
        selected=(),
        effects='read',
        classes=('cross-period',),
        inert_rule=JOURNAL,
    ),
    # Reviewed re-pin (#956 T5, base af10118c7), for
    # _converge_row_from_effective #2. Changed: the producer, which now ends
    # with the opening fact's coupled convergence (`_converge_opened_block`, its
    # statements registered as their own contracts) when the target is
    # `five_hour_block_openings`; and the `_EVT_SPECS` binding, whose
    # `five_hour_block_open` spec carries the applier
    # `_apply_five_hour_block_open`, so the closure now follows it into
    # `_apply_generic_evt` (and from there `_insert_or_ignore`,
    # `_resolve_fold_ref`, `_resolve_ref`, `_derived_fk_value`,
    # `_report_unresolved_fold_reference`, `_SUPPRESSIBLE_FOLD_REFS`,
    # `JournalError`, `UnresolvedFoldReference`), `_block_opening_row` and
    # `_materialize_opened_block`. This site still reads `spec.table` from the
    # spec, never its applier, and the dynamic statement it executes is
    # unchanged. No SQL, table selection, predicate, ordering, selected column,
    # execution condition or effect of this site changed, so the contract and
    # its inert rule stand.
    # Reviewed re-pin (#1015 T7, base 7455ca434), for _converge_row_from_effective #2. Changed: only the
    # fold machinery this site reaches through bindings: `_EVT_SPECS` gained
    # the table-less `meter_rate_change_supersession` spec (order 46), whose
    # applier `_apply_meter_rate_change_supersession` calls
    # `_insert_meter_rate_change_supersession` (a literal INSERT OR IGNORE,
    # registered as its own contract) and reads `MRC_SUPERSESSION_REASON`
    # and `_canonical_json_or_none`; `_MeterRateChangeRow` gained the
    # nullable `fit_lineage` field, which `_meter_rate_change_row` fills
    # through `_canonical_json_or_none` and
    # `_backfill_meter_rate_change_evidence` COALESCEs (its literal UPDATE is
    # reviewed beside its own contract). A table-less spec returns
    # `CONVERGE_DROPPED` before this site's statement, which still names the
    # spec's table. No SQL, table selection, predicate, ordering, selected
    # column, execution condition or effect of this site changed, so the
    # contract and its inert rule stand.
    # Reviewed re-pin (#1144 S1 I4, base 66416ea4c), for
    # _cctally_journal:_converge_row_from_effective#2. Changed: only the
    # producer `_cctally_core._init_paths_from_env`, which now also assigns
    # `CACHE_LOCK_ANTIGRAVITY_PATH` (I3, spec §6.7); every path it already
    # assigned (`APP_DIR`, `DB_PATH`, `LOG_DIR`, ...) is computed exactly as
    # before, so only the assigning function's body changed. No SQL, table
    # selection, key, predicate, ordering, selected column, parameter
    # construction, execution condition or write effect of this site changed, so
    # its contract and inert rule stand.
    AccessContract(
        function='_cctally_journal:_converge_row_from_effective',
        sql_fingerprint='dynamic:_cctally_journal:_converge_row_from_effective#2',
        # #1145 S2 T9 reviewed re-pin (base 511d11dd0): the only changed
        # dependency is the computed-by `_apply_quota_threshold_event`, which now
        # inserts an `antigravity`-sourced terminal event with the same `INSERT OR
        # IGNORE` statement and returns before the Codex conflict handling (the
        # first committed decision of a natural key stands, spec 6.12). A Codex or
        # legacy event takes exactly the previous path. This site's SQL, table
        # selection, predicate, ordering, selected columns, execution condition and
        # effect are unchanged, so the contract and its inert rule stand.
        sql_shape='sha256:dd18bb2ab633e885',
        table='dynamic',
        keys=(),
        predicate='dynamic SQL',
        ordering='',
        selected=(),
        effects='read',
        classes=('cross-period',),
        inert_rule=JOURNAL,
    ),
    AccessContract(
        function='_cctally_journal:_correction_index_converged',
        sql_fingerprint='SELECT rev, status, content_hash, batch_id FROM journal_effective_events WHERE event_id = ?',
        table='journal_effective_events',
        keys=('event_id',),
        predicate='event_id = ?',
        ordering='',
        selected=('rev', 'status', 'content_hash', 'batch_id'),
        effects='read',
        classes=('period-keyed',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_journal:_derived_fk_value',
        sql_fingerprint='dynamic:_cctally_journal:_derived_fk_value#1',
        sql_shape='sha256:5ddb375652a6e6e8',
        table='dynamic',
        keys=(),
        predicate='dynamic SQL',
        ordering='',
        selected=(),
        effects='read',
        classes=('cross-period',),
        inert_rule=JOURNAL,
    ),
    AccessContract(
        function='_cctally_journal:_derived_fk_value',
        sql_fingerprint='dynamic:_cctally_journal:_derived_fk_value#2',
        sql_shape='sha256:876b10f37733a663',
        table='dynamic',
        keys=(),
        predicate='dynamic SQL',
        ordering='',
        selected=(),
        effects='read',
        classes=('cross-period',),
        inert_rule=JOURNAL,
    ),
    AccessContract(
        function='_cctally_journal:_effective_event_for_convergence',
        sql_fingerprint='SELECT rev, status, content_hash, event_json FROM journal_effective_events WHERE event_id = ?',
        table='journal_effective_events',
        keys=('event_id',),
        predicate='event_id = ?',
        ordering='',
        selected=('rev', 'status', 'content_hash', 'event_json'),
        effects='read',
        classes=('period-keyed',),
        inert_rule=JOURNAL,
    ),
    # Reviewed re-pin (#797/#823/#840 Task 6 Part B, base 79847ac5a). Changed:
    # the producer `_emit_harvest_row`'s derivation-completion branch passes
    # its retention's applied decisions (`applied_records`) to
    # `_converge_row_from_effective` as `suppressors` (#840 exact suppression
    # membership). The harvested table, keys, predicates, ordering, execution
    # conditions and effects are unchanged, so the contracts and their inert
    # rules stand.
    AccessContract(
        function='_cctally_journal:_emit_harvest_row',
        sql_fingerprint='dynamic:_cctally_journal:_emit_harvest_row#1',
        sql_shape='sha256:7840aa1cdeb8e4b2',
        table='dynamic',
        keys=(),
        predicate='dynamic SQL',
        ordering='',
        selected=(),
        effects='read',
        classes=('cross-period',),
        inert_rule=JOURNAL,
    ),
    AccessContract(
        function='_cctally_journal:_emit_harvest_row',
        sql_fingerprint='dynamic:_cctally_journal:_emit_harvest_row#2',
        sql_shape='sha256:7840aa1cdeb8e4b2',
        table='dynamic',
        keys=(),
        predicate='dynamic SQL',
        ordering='',
        selected=(),
        effects='read',
        classes=('cross-period',),
        inert_rule=JOURNAL,
    ),
    # Reviewed re-pin (#956 T5, base af10118c7), for _delete_scratch_row #1.
    # Changed: only the producer, which now first calls `_remove_opened_block`
    # (its statements registered as their own contracts) when the table is
    # `five_hour_block_openings`, so a tombstoned opening takes the open block
    # it materialized with it (spec 4.6.3). The `DELETE FROM {table} WHERE id =
    # ?` this pin covers is unchanged. No SQL, table selection, predicate,
    # ordering, selected column, execution condition or effect of this site
    # changed, so the contract and its inert rule stand.
    AccessContract(
        # #825/#832 fix round E: a derivation-completion scratch replay
        # removes the one row a retained tombstone says does not exist, on
        # the replay's PRIVATE projection, by its physical id; the table is
        # a journal family's own (`_HARVEST_SPECS`/`_EVT_SPECS`).
        function='_cctally_journal:_delete_scratch_row',
        sql_fingerprint='dynamic:_cctally_journal:_delete_scratch_row#1',
        sql_shape='sha256:d67f66066510121b',
        table='dynamic',
        keys=('id',),
        predicate='id = ? on a scratch projection (a journal family table)',
        ordering='',
        selected=(),
        effects='delete',
        classes=('singleton',),
        inert_rule=JOURNAL,
    ),
    AccessContract(
        function='_cctally_journal:_full_taint_transition',
        sql_fingerprint='SELECT DISTINCT batch_id FROM journal_effective_events WHERE batch_id IS NOT NULL',
        table='journal_effective_events',
        keys=(),
        predicate='batch_id IS NOT NULL',
        ordering='',
        selected=('DISTINCT batch_id',),
        effects='read',
        classes=('cross-period',),
        inert_rule=MAINT,
    ),
    # Reviewed re-pin (#943 T3, base c5419d209), for _harvest #1. Changed:
    # only bindings this site reads — `_HARVEST_SPECS`, which gains the
    # `five_hour_credit_boundary` spec (table `five_hour_credit_boundaries`,
    # prefix `fhcb`, order 29). The site iterates the specs generically, so
    # the new family is harvested by the same statement shapes as every other
    # harvest family. No SQL, table selection, predicate, ordering, selected
    # column, execution condition or effect of this site changed, so the
    # contract and its inert rule stand.
    # Reviewed re-pin (#956 T5, base af10118c7), for _harvest #1. Changed: only
    # the `_HARVEST_SPECS` binding, which gains the `five_hour_block_open` spec
    # (table `five_hour_block_openings`, prefix `fhbo`, order 35). The site
    # iterates the specs generically, so the new family is harvested by the same
    # statement shapes as every other harvest family. No SQL, table selection,
    # predicate, ordering, selected column, execution condition or effect of
    # this site changed, so the contract and its inert rule stand.
    AccessContract(
        function='_cctally_journal:_harvest',
        sql_fingerprint='dynamic:_cctally_journal:_harvest#1',
        sql_shape='sha256:eeb08bab185c5989',
        table='dynamic',
        keys=(),
        predicate='dynamic SQL',
        ordering='',
        selected=(),
        effects='read',
        classes=('cross-period',),
        inert_rule=JOURNAL,
    ),
    AccessContract(
        function='_cctally_journal:_insert_effective_metadata',
        sql_fingerprint='INSERT INTO journal_effective_events (event_id, rev, status, content_hash, batch_id, event_json) VALUES (?, ?, ?, ?, ?, ?)',
        table='journal_effective_events',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=JOURNAL,
    ),
    # Reviewed re-pin (#1015 T7, base 7455ca434), for _insert_meter_rate_change #1. Changed: only the
    # binding `_MeterRateChangeRow`, which gained the nullable `fit_lineage`
    # field (spec 5.6), so the row-driven INSERT OR IGNORE column list also
    # writes `fit_lineage`. Same table, natural-key conflict target, parameter
    # construction and execution condition; the added column is read only
    # by the calibration lineage readers, never by a detector decision, so
    # the contract and its inert rule stand.
    AccessContract(
        function='_cctally_journal:_insert_meter_rate_change',
        sql_fingerprint='dynamic:_cctally_journal:_insert_meter_rate_change#1',
        sql_shape='sha256:2c2d27ca4dddd598',
        table='dynamic',
        keys=(),
        predicate='dynamic SQL',
        ordering='',
        selected=(),
        effects='read',
        classes=('cross-period',),
        inert_rule=JOURNAL,
    ),
    # #1015 T7: the `meter_rate_change_supersession` evt applier folds one
    # explicit supersession by its natural key with INSERT OR IGNORE, so a
    # replay or a duplicate repeats to the same row.
    AccessContract(
        function='_cctally_journal:_insert_meter_rate_change_supersession',
        sql_fingerprint='INSERT OR IGNORE INTO meter_rate_change_supersessions (provider, account_key, effective_from, reason, corrections, superseded_at_utc, created_at_utc) VALUES (?,?,?,?,?,?,?)',
        table='meter_rate_change_supersessions',
        keys=('provider', 'account_key', 'effective_from'),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=LINEAGE,
    ),
    AccessContract(
        function='_cctally_journal:_insert_or_ignore',
        sql_fingerprint='dynamic:_cctally_journal:_insert_or_ignore#1',
        sql_shape='sha256:ddf39d7c6c26c825',
        table='dynamic',
        keys=(),
        predicate='dynamic SQL',
        ordering='',
        selected=(),
        effects='read',
        classes=('cross-period',),
        inert_rule=JOURNAL,
    ),
    AccessContract(
        function='_cctally_journal:_latest_weekly_basis',
        sql_fingerprint='dynamic:_cctally_journal:_latest_weekly_basis#1',
        sql_shape='sha256:de026ae7c7c1f17e',
        table='dynamic',
        keys=(),
        predicate='dynamic SQL',
        ordering='',
        selected=(),
        effects='read',
        classes=('cross-period',),
        inert_rule=BASIS,
    ),
    AccessContract(
        function='_cctally_journal:_metadata_event_record',
        sql_fingerprint='SELECT event_json FROM journal_effective_events WHERE event_id = ?',
        table='journal_effective_events',
        keys=('event_id',),
        predicate='event_id = ?',
        ordering='',
        selected=('event_json',),
        effects='read',
        classes=('period-keyed',),
        inert_rule=JOURNAL,
    ),
    AccessContract(
        function='_cctally_journal:_metadata_row',
        sql_fingerprint='SELECT rev, status, content_hash, batch_id FROM journal_effective_events WHERE event_id = ?',
        table='journal_effective_events',
        keys=('event_id',),
        predicate='event_id = ?',
        ordering='',
        selected=('rev', 'status', 'content_hash', 'batch_id'),
        effects='read',
        classes=('period-keyed',),
        inert_rule=JOURNAL,
    ),
    AccessContract(
        function='_cctally_journal:_prior_meter_rate_change_event',
        sql_fingerprint='SELECT status FROM journal_effective_events WHERE event_id = ?',
        table='journal_effective_events',
        keys=('event_id',),
        predicate='event_id = ?',
        ordering='',
        selected=('status',),
        effects='read',
        classes=('period-keyed',),
        inert_rule=JOURNAL,
    ),
    AccessContract(
        function='_cctally_journal:_publish_generation_in_place',
        sql_fingerprint='DELETE FROM main.stats_publication_stamp',
        table='stats_publication_stamp',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='delete',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_journal:_publish_generation_in_place',
        sql_fingerprint='INSERT INTO main.stats_publication_stamp (record_path, started_at_utc, stamped_at_utc) VALUES (?, ?, ?)',
        table='stats_publication_stamp',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_journal:_publish_generation_in_place',
        sql_fingerprint="SELECT 1 FROM main.sqlite_schema WHERE type='table' AND name='journal_selector_state'",
        table='journal_selector_state',
        keys=(),
        predicate="type='table' AND name='journal_selector_state'",
        ordering='',
        selected=('1',),
        effects='read',
        classes=('cross-period',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_journal:_publish_generation_in_place',
        sql_fingerprint='UPDATE main.journal_selector_state SET generation_record_path = ?, generation_stamped_at_utc = ?',
        table='journal_selector_state',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    # #949: the replace mechanism's twin of the four sites above. It stamps
    # the closed scratch on the scratch's own connection before `os.replace`,
    # under the regime of the publishing rebuild.
    AccessContract(
        function='_cctally_journal:_stamp_replace_scratch',
        sql_fingerprint='DELETE FROM stats_publication_stamp',
        table='stats_publication_stamp',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='delete',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_journal:_stamp_replace_scratch',
        sql_fingerprint='INSERT INTO stats_publication_stamp (record_path, started_at_utc, stamped_at_utc) VALUES (?, ?, ?)',
        table='stats_publication_stamp',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_journal:_stamp_replace_scratch',
        sql_fingerprint="SELECT 1 FROM sqlite_schema WHERE type='table' AND name='journal_selector_state'",
        table='journal_selector_state',
        keys=(),
        predicate="type='table' AND name='journal_selector_state'",
        ordering='',
        selected=('1',),
        effects='read',
        classes=('cross-period',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_journal:_stamp_replace_scratch',
        sql_fingerprint='UPDATE journal_selector_state SET generation_record_path = ?, generation_stamped_at_utc = ?',
        table='journal_selector_state',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    # Reviewed re-pin (#1019/#1014 Task A, base 5b15db929), for all five
    # `_publish_generation_in_place` sites. Changed: only the
    # `STATS_INDEX_EPOCH` binding (1019 -> 1020) the publication stamps; the
    # statements, tables, predicates and effects are unchanged.
    # Reviewed re-pin (#943 T3, base c5419d209), for
    # _publish_generation_in_place #1. Changed: only bindings this site reads
    # — `STATS_INDEX_EPOCH` 1020 -> 1021 (spec 4.7). No SQL, table selection,
    # predicate, ordering, selected column, execution condition or effect of
    # this site changed, so the contract and its inert rule stand.
    # Reviewed re-pin (#1015 T3, base 16b055cae), for _publish_generation_in_place #1. Changed: only
    # the binding `STATS_INDEX_EPOCH` 1021 -> 1022 (spec 5.1). No SQL, table
    # selection, predicate, ordering, selected column, execution condition or
    # effect of this site changed, so the contract and its inert rule stand.
    # Reviewed re-pin (#948 T-A, base 7e2ea2411), for
    # _publish_generation_in_place #1-#5, _rebuild_stats_index_locked #1 and
    # stats_index_matches_journal_prefix #1. Changed: only the binding
    # `STATS_INDEX_EPOCH` 1022 -> 1023 (and, for the rebuild site, its helper
    # `open_db`, whose schema block changed as described at open_db #1). No
    # SQL, table selection, predicate, ordering, selected column, execution
    # condition or effect of these sites changed, so each contract and its
    # inert rule stand.
    # Reviewed re-pin (#1018 twin T1, base d94a83792), for _publish_generation_in_place #1. Changed:
    # only the binding `STATS_INDEX_EPOCH` 1023 -> 1024 (spec 5.1). No SQL,
    # table selection, predicate, ordering, selected column, execution
    # condition or effect of this site changed, so the contract and its
    # inert rule stand.
    # Reviewed re-pin (#1145 S2 T2, base 17459c721), for _cctally_journal:_publish_generation_in_place#1.
    # Changed: only the binding `STATS_INDEX_EPOCH` 1024 -> 1025 (spec 6.6). No
    # SQL, table selection, predicate, ordering, selected column, execution
    # condition or effect of this site changed, so the contract and its MAINT
    # inert rule stand.
    AccessContract(
        function='_cctally_journal:_publish_generation_in_place',
        sql_fingerprint='dynamic:_cctally_journal:_publish_generation_in_place#1',
        sql_shape='sha256:c01b2b06419c3e4d',
        table='dynamic',
        keys=(),
        predicate='dynamic SQL',
        ordering='',
        selected=(),
        effects='read',
        classes=('cross-period',),
        inert_rule=MAINT,
    ),
    # Reviewed re-pin (#943 T3, base c5419d209), for
    # _publish_generation_in_place #2/#3/#5. Changed: only bindings this site
    # reads — `STATS_INDEX_EPOCH` 1020 -> 1021 (spec 4.7). No SQL, table
    # selection, predicate, ordering, selected column, execution condition or
    # effect of this site changed, so the contract and its inert rule stand.
    # Reviewed re-pin (#1015 T3, base 16b055cae), for _publish_generation_in_place #2. Changed: only
    # the binding `STATS_INDEX_EPOCH` 1021 -> 1022 (spec 5.1). No SQL, table
    # selection, predicate, ordering, selected column, execution condition or
    # effect of this site changed, so the contract and its inert rule stand.
    # Reviewed re-pin (#1018 twin T1, base d94a83792), for _publish_generation_in_place #2. Changed:
    # only the binding `STATS_INDEX_EPOCH` 1023 -> 1024 (spec 5.1). No SQL,
    # table selection, predicate, ordering, selected column, execution
    # condition or effect of this site changed, so the contract and its
    # inert rule stand.
    # Reviewed re-pin (#1145 S2 T2, base 17459c721), for _cctally_journal:_publish_generation_in_place#2.
    # Changed: only the binding `STATS_INDEX_EPOCH` 1024 -> 1025 (spec 6.6). No
    # SQL, table selection, predicate, ordering, selected column, execution
    # condition or effect of this site changed, so the contract and its MAINT
    # inert rule stand.
    AccessContract(
        function='_cctally_journal:_publish_generation_in_place',
        sql_fingerprint='dynamic:_cctally_journal:_publish_generation_in_place#2',
        sql_shape='sha256:2968570fd7142be0',
        table='dynamic',
        keys=(),
        predicate='dynamic SQL',
        ordering='',
        selected=(),
        effects='read',
        classes=('cross-period',),
        inert_rule=MAINT,
    ),
    # Reviewed re-pin (#943 T3, base c5419d209), for
    # _publish_generation_in_place #2/#3/#5. Changed: only bindings this site
    # reads — `STATS_INDEX_EPOCH` 1020 -> 1021 (spec 4.7). No SQL, table
    # selection, predicate, ordering, selected column, execution condition or
    # effect of this site changed, so the contract and its inert rule stand.
    # Reviewed re-pin (#1015 T3, base 16b055cae), for _publish_generation_in_place #3. Changed: only
    # the binding `STATS_INDEX_EPOCH` 1021 -> 1022 (spec 5.1). No SQL, table
    # selection, predicate, ordering, selected column, execution condition or
    # effect of this site changed, so the contract and its inert rule stand.
    # Reviewed re-pin (#1018 twin T1, base d94a83792), for _publish_generation_in_place #3. Changed:
    # only the binding `STATS_INDEX_EPOCH` 1023 -> 1024 (spec 5.1). No SQL,
    # table selection, predicate, ordering, selected column, execution
    # condition or effect of this site changed, so the contract and its
    # inert rule stand.
    # Reviewed re-pin (#1145 S2 T2, base 17459c721), for _cctally_journal:_publish_generation_in_place#3.
    # Changed: only the binding `STATS_INDEX_EPOCH` 1024 -> 1025 (spec 6.6). No
    # SQL, table selection, predicate, ordering, selected column, execution
    # condition or effect of this site changed, so the contract and its MAINT
    # inert rule stand.
    AccessContract(
        function='_cctally_journal:_publish_generation_in_place',
        sql_fingerprint='dynamic:_cctally_journal:_publish_generation_in_place#3',
        sql_shape='sha256:2968570fd7142be0',
        table='dynamic',
        keys=(),
        predicate='dynamic SQL',
        ordering='',
        selected=(),
        effects='read',
        classes=('cross-period',),
        inert_rule=MAINT,
    ),
    # Reviewed re-pin (#943 T3, base c5419d209), for
    # _publish_generation_in_place #4. Changed: only bindings this site reads
    # — `STATS_INDEX_EPOCH` 1020 -> 1021 (spec 4.7). No SQL, table selection,
    # predicate, ordering, selected column, execution condition or effect of
    # this site changed, so the contract and its inert rule stand.
    # Reviewed re-pin (#1015 T3, base 16b055cae), for _publish_generation_in_place #4. Changed: only
    # the binding `STATS_INDEX_EPOCH` 1021 -> 1022 (spec 5.1). No SQL, table
    # selection, predicate, ordering, selected column, execution condition or
    # effect of this site changed, so the contract and its inert rule stand.
    # Reviewed re-pin (#1018 twin T1, base d94a83792), for _publish_generation_in_place #4. Changed:
    # only the binding `STATS_INDEX_EPOCH` 1023 -> 1024 (spec 5.1). No SQL,
    # table selection, predicate, ordering, selected column, execution
    # condition or effect of this site changed, so the contract and its
    # inert rule stand.
    # Reviewed re-pin (#1145 S2 T2, base 17459c721), for _cctally_journal:_publish_generation_in_place#4.
    # Changed: only the binding `STATS_INDEX_EPOCH` 1024 -> 1025 (spec 6.6). No
    # SQL, table selection, predicate, ordering, selected column, execution
    # condition or effect of this site changed, so the contract and its MAINT
    # inert rule stand.
    AccessContract(
        function='_cctally_journal:_publish_generation_in_place',
        sql_fingerprint='dynamic:_cctally_journal:_publish_generation_in_place#4',
        sql_shape='sha256:8239e30eed916de0',
        table='dynamic',
        keys=(),
        predicate='dynamic SQL',
        ordering='',
        selected=(),
        effects='read',
        classes=('cross-period',),
        inert_rule=MAINT,
    ),
    # Reviewed re-pin (#943 T3, base c5419d209), for
    # _publish_generation_in_place #2/#3/#5. Changed: only bindings this site
    # reads — `STATS_INDEX_EPOCH` 1020 -> 1021 (spec 4.7). No SQL, table
    # selection, predicate, ordering, selected column, execution condition or
    # effect of this site changed, so the contract and its inert rule stand.
    # Reviewed re-pin (#1015 T3, base 16b055cae), for _publish_generation_in_place #5. Changed: only
    # the binding `STATS_INDEX_EPOCH` 1021 -> 1022 (spec 5.1). No SQL, table
    # selection, predicate, ordering, selected column, execution condition or
    # effect of this site changed, so the contract and its inert rule stand.
    # Reviewed re-pin (#1018 twin T1, base d94a83792), for _publish_generation_in_place #5. Changed:
    # only the binding `STATS_INDEX_EPOCH` 1023 -> 1024 (spec 5.1). No SQL,
    # table selection, predicate, ordering, selected column, execution
    # condition or effect of this site changed, so the contract and its
    # inert rule stand.
    # Reviewed re-pin (#1145 S2 T2, base 17459c721), for _cctally_journal:_publish_generation_in_place#5.
    # Changed: only the binding `STATS_INDEX_EPOCH` 1024 -> 1025 (spec 6.6). No
    # SQL, table selection, predicate, ordering, selected column, execution
    # condition or effect of this site changed, so the contract and its MAINT
    # inert rule stand.
    AccessContract(
        function='_cctally_journal:_publish_generation_in_place',
        sql_fingerprint='dynamic:_cctally_journal:_publish_generation_in_place#5',
        sql_shape='sha256:2968570fd7142be0',
        table='dynamic',
        keys=(),
        predicate='dynamic SQL',
        ordering='',
        selected=(),
        effects='read',
        classes=('cross-period',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_journal:_read_admission_summary',
        sql_fingerprint='SELECT cutover_id, scanned_high_water, excluded_total, family_counts_json, first_excluded_coordinate, latest_excluded_coordinate, coordinate_digest, complete_through, boundary_json FROM journal_admission_summary WHERE id = 1',
        table='journal_admission_summary',
        keys=(),
        predicate='id = 1',
        ordering='',
        selected=('cutover_id', 'scanned_high_water', 'excluded_total', 'family_counts_json', 'first_excluded_coordinate', 'latest_excluded_coordinate', 'coordinate_digest', 'complete_through', 'boundary_json'),
        effects='read',
        classes=('cross-period',),
        inert_rule=JOURNAL,
    ),
    AccessContract(
        function='_cctally_journal:_read_cursor',
        sql_fingerprint='SELECT segment, offset, applied_segment, applied_offset FROM journal_cursor WHERE id = 1',
        table='journal_cursor',
        keys=(),
        predicate='id = 1',
        ordering='',
        selected=('segment', 'offset', 'applied_segment', 'applied_offset'),
        effects='read',
        classes=('cross-period',),
        inert_rule=JOURNAL,
    ),
    AccessContract(
        function='_cctally_journal:_read_selector_state',
        sql_fingerprint='SELECT generation_record_path, generation_stamped_at_utc, covered_segment, covered_offset, next_sequence, selector_version, cutover_seen, cutover_account_key FROM journal_selector_state',
        table='journal_selector_state',
        keys=(),
        predicate='',
        ordering='',
        selected=('generation_record_path', 'generation_stamped_at_utc', 'covered_segment', 'covered_offset', 'next_sequence', 'selector_version', 'cutover_seen', 'cutover_account_key'),
        effects='read',
        classes=('cross-period',),
        inert_rule=JOURNAL,
    ),
    # Reviewed re-pin (#825/#832 fix round J4, #954): the closure's imported
    # producer `_backfill_five_hour_blocks` now takes the open block's boundary
    # row from a shared helper (the same MIN-captured SELECT, now also used by
    # the ownership pre-pass, which selects two more columns of the same row)
    # overridden by the producer's journaled first observation (pure Python,
    # `journaled_block_first_observations`), and its INSERT also writes
    # `pricing_provenance_json` through the new pure dependency
    # `_block_pricing_provenance_json` (the pricing snapshot date the closure
    # already reaches). The producer only passes that mapping. Table, keys,
    # predicates, ordering and effects of this maintenance rebuild site are
    # unchanged, so the contract and its MAINT inert rule stand.
    # Reviewed re-pin (#825/#832 fix round J5, 825-832-CD4-V01): the boundary
    # row helper now returns the producer's first-writer mapping whenever it
    # holds the window, and runs the same MIN-captured SELECT (text, table,
    # predicate and ordering unchanged) only as the fallback; the producer now
    # passes the decoded prefix and its effective `by_id` to the pure helper,
    # which orders decisions by first appearance. No SQL was added or changed,
    # so the contract and its MAINT inert rule stand.
    # Reviewed re-pin (#997 T-A5/T-A6, base b193e984e). Added: the
    # `_lib_rebuild_progress` bindings (`_sink`, `_phase`, `_counters`,
    # `_last_write`, `THROTTLE_SECONDS`) and its `phase`, `tick` and `_emit`,
    # which the producer now calls to report progress to a detached worker's
    # state file; they hold process-local progress state, execute no SQL and
    # are no-ops unless a worker installed a sink. Changed: the producer (the
    # phase and tick calls, the Codex quota observations retained as
    # `QuotaLineSource` coordinates for the cache leg, and the record's
    # `peakResidentBytes` and `quotaLockMaxHoldSeconds`) and
    # `_backfill_five_hour_blocks` (a throttled tick every 1,024 blocks in its
    # insert loop). This site's `SELECT COUNT(*) FROM {tbl}` over
    # `_REBUILD_COUNT_TABLES`, its execution condition and its read-only
    # effect are unchanged, so the contract and its MAINT inert rule stand.
    # Reviewed re-pin (#997 T-C1/T-C3 and the revision-10 fix round, base
    # 9282d8b73). Changed: the producer builds its prefix hasher through
    # `_new_prefix_hasher` (the streamed accumulator with its segment opener),
    # compacts retained records with `_lib_journal.compact_retained` right
    # after decode, computes the open-block projection's first observations
    # and the late `effective` fields before releasing the read-pass state,
    # and reads the quota bundle after that release. None of these executes
    # SQL; this site's `SELECT COUNT(*) FROM {tbl}` over
    # `_REBUILD_COUNT_TABLES`, its execution condition and its read-only
    # effect are unchanged, so the contract and its MAINT inert rule stand.
    # Reviewed re-pin (#997 D19, base 0bfc75475). Changed: the closure's
    # imported producer `_backfill_five_hour_blocks`, whose `only_missing`
    # key query now takes each account's latest qualifying snapshot from one
    # `ROW_NUMBER()` ranking pass instead of a correlated subquery per row.
    # The selected keys are identical (T19 holds the old query as its oracle);
    # the producer's own execute sites are not registered accesses, and this
    # site's `SELECT COUNT(*) FROM {tbl}` over `_REBUILD_COUNT_TABLES`, its
    # execution condition and its read-only effect are unchanged, so the
    # contract and its MAINT inert rule stand.
    # Reviewed re-pin (#797/#823/#840 Task 2, base 5f3db4ddd). Added: the
    # fold applier `_cctally_journal._apply_op_weekly_observation_decision`
    # and the function it calls,
    # `_cctally_oauth_samples.apply_weekly_observation_decision_op`, with
    # its bindings `_DECISION_LISTS`, `_DISPOSITIONS` and `_UPSERT_DECISION`
    # (the reviewed weekly decision projection, upserting
    # `claude_weekly_observation_decisions` by observation id). Changed:
    # `FOLD_APPLIERS` (the two reviewed decision kinds now map to that
    # applier), the helper `open_db` (the epoch-1019 schema statements, see
    # the open_db re-pin) and the producer (its read pass offers each
    # admitted record to `_cctally_oauth_samples.RebuildProjector`, which
    # projects provider samples in bounded batches). This site's
    # `SELECT COUNT(*) FROM {tbl}` over `_REBUILD_COUNT_TABLES` (left
    # unchanged, so `db rebuild --json` keeps its counts), its execution
    # condition and its read-only effect are unchanged, so the contract and
    # its MAINT inert rule stand.
    # Reviewed re-pin (#797/#823/#840 Task 6, base 31bb25621). Changed: the
    # binding `_cctally_oauth_samples._DECISION_LISTS`, which now maps the
    # reviewed decision payload schema 3 (the `retract` disposition) to its
    # `weekly_axis_decisions` list, the hold projection schema 2 already
    # used, so a retraction folds into `claude_weekly_observation_decisions`
    # as the `hold` it projects. The applier's upsert, its table and its key
    # are unchanged; this site's `SELECT COUNT(*) FROM {tbl}` over
    # `_REBUILD_COUNT_TABLES`, its execution condition and its read-only
    # effect are unchanged, so the contract and its MAINT inert rule stand.
    # Reviewed re-pin (#1019/#1014 Task A, base 5b15db929). Changed:
    # `STATS_INDEX_EPOCH` 1019 -> 1020, `_lib_journal.PROTOCOL_RESOLUTION_KINDS`
    # gaining `journal_protocol_resolution_v4` (new PROTOCOL_RESOLUTION_V4_KIND
    # bindings in both modules: the v4 repair acknowledgement, spec 4.7 C5)
    # and the `_init_paths_from_env` path assignments (see open_db). The
    # fold's SQL, tables, predicates and effects are unchanged, so the
    # contract and its inert rule stand.
    # Reviewed re-pin (#943 T3, base c5419d209), for
    # _rebuild_stats_index_locked #1. Changed: only bindings this site reads —
    # `STATS_INDEX_EPOCH` 1020 -> 1021 (spec 4.7) and the producer `open_db`
    # itself, whose epoch-1021 schema block now also creates
    # `five_hour_credit_boundaries` with its two journal-id indexes and
    # creates `five_hour_credit_confirmation_state` with the NULLABLE
    # `pending_captured_at_utc` column; those are literal statements,
    # registered as their own MAINT contracts. No SQL, table selection,
    # predicate, ordering, selected column, execution condition or effect of
    # this site changed, so the contract and its inert rule stand.
    # Reviewed re-pin (#956 T4, base 6528383a7), for
    # _rebuild_stats_index_locked #1. Changed: only functions in the closure
    # it reaches through Phase 2a's `_backfill_five_hour_blocks` —
    # `_backfill_five_hour_blocks` (its open-candidate path now materializes
    # start columns and refreshes every open block, its candidate ranking
    # breaks ties by `journal_id`) and the new `OpenBlockEnd`,
    # `select_open_block_end`, `project_open_block_end`,
    # `_materialize_open_candidate` and `_refresh_every_open_block`, whose
    # literal statements write the rebuild's private scratch index. None of
    # them is the dynamic statement this pin covers; its table selection,
    # predicate, ordering, selected columns, execution condition and effect
    # are unchanged, so the contract and its inert rule stand.
    # Reviewed re-pin (#956 T5, base af10118c7), for _rebuild_stats_index_locked
    # #1. Changed: the producer, whose Phase 2a now computes
    # `retired_block_openings` beside `journaled_block_first_observations` and
    # passes it to the backfill; `_backfill_five_hour_blocks`, which drops a
    # tombstoned opening's window from the legacy open candidates;
    # `select_open_block_end` and the `OpenBlockEnd` docstring, which project an
    # opening's reading when the window has no readings (origin `opening`; the
    # new seed read is registered as its own BLOCKS contract); and the helper
    # `open_db` (see open_db above). None of them is the dynamic statement this
    # pin covers. No SQL, table selection, predicate, ordering, selected column,
    # execution condition or effect of this site changed, so the contract and
    # its inert rule stand.
    # Reviewed re-pin (#943 F-I1-1, base 63d4363dc), for
    # _rebuild_stats_index_locked #1. Changed (`~ computed-by`): only
    # `_apply_op_weekly_credit_floor`, reached through `FOLD_APPLIERS`, which
    # for a `forced` op now also UPDATEs the `weekly_credit_floors` row at the
    # same `(account_key, week_start_date, effective_at_utc)` slot to the
    # forced op's journal id, observed level and applied time (a same-second
    # `record-credit --force` takes the slot over instead of being IGNOREd).
    # The applier already wrote that table; the new statement is a literal
    # write the writer-surface freeze counts, not the dynamic statement this
    # pin covers. No SQL, table selection, predicate, ordering, selected
    # column, execution condition or effect of this site changed, so the
    # contract and its inert rule stand.
    # Reviewed re-pin (#980 D5, base 5b021b820), for
    # _rebuild_stats_index_locked #1. Changed (`~ computed-by`
    # `_maybe_truncate_wal`, `+ computed-by` `_cache_wal_truncate_due` and
    # `_cache_wal_trigger_bytes`): the cache.db WAL size gate moved out of
    # `_maybe_truncate_wal` into those two helpers so the budgeted Codex
    # sync can record the TRUNCATE as owed maintenance. The gate is the same
    # strict `-wal` size > `CACHE_WAL_CHECKPOINT_TRIGGER_BYTES` comparison
    # with the same test override, and the checkpoint is a literal cache.db
    # statement, not the dynamic statement this pin covers. No SQL, table
    # selection, predicate, ordering, selected column, execution condition
    # or effect of this site changed, so the contract and its inert rule
    # stand.
    # Reviewed re-pin (#1015 T3, base 16b055cae), for
    # _rebuild_stats_index_locked #1. Added: the bindings
    # `_cctally_oauth_samples.DECISION_OP_KINDS` (the two reviewed weekly
    # decision op kinds whose journal coordinates the read pass now records)
    # and `_cctally_oauth_samples._INSERT_HISTORY` (the literal history
    # insert). Changed: `STATS_INDEX_EPOCH` 1021 -> 1022; the fold applier
    # `apply_weekly_observation_decision_op` (`~ computed-by`), which beside
    # its unchanged decision upsert now writes one
    # `claude_weekly_correction_history` row per decided observation with its
    # decoded disposition (`retract` for a schema-3 retraction); the helpers
    # `open_db` (see the open_db re-pin) and `_apply_quota_projection_schema`
    # (the `fit_lineage` column and `meter_rate_change_supersessions`, see its
    # re-fingerprint); and the producer, whose read pass records decision op
    # coordinates, resolves staged cutover-attributed observations through
    # `attribute_staged_observations` after the cutover is known, writes the
    # completed batches' lineage in transaction A and records each decision
    # op's coordinate after the op folds, and whose inventories list the new
    # tables. Every new statement is a literal write registered as its own
    # contract. This site's `SELECT COUNT(*) FROM {tbl}` over the unchanged
    # `_REBUILD_COUNT_TABLES`, its execution condition and its read-only
    # effect are unchanged, so the contract and its MAINT inert rule stand.
    # Reviewed re-pin (#939 D5, base 81bbcde43), for
    # _rebuild_stats_index_locked #1. Changed (`~ computed-by`
    # `_cctally_cache.IngestStats`): the dataclass gains one field,
    # `failed_paths: set` (default empty), the paths behind `files_failed`
    # that a conversation sync records through `_record_failed_files` and
    # only the dashboard's writeIo admission hold compares between passes;
    # the transcript rebuild worker does not serialize it
    # (`_CONVERSATION_RESIDUAL_FIELDS`). It is Python state, never SQL: this
    # site's `SELECT COUNT(*) FROM {tbl}` over the unchanged
    # `_REBUILD_COUNT_TABLES`, its table selection, predicate, ordering,
    # selected column, parameters, execution condition and read-only effect
    # are unchanged, so the contract and its MAINT inert rule stand.
    # Reviewed re-pin (#948 merge of #939 part A, base f840dd69d), for
    # _rebuild_stats_index_locked #1: the shape combines the #939 change
    # above (`IngestStats.failed_paths`) with the #948 T-A change recorded at
    # _publish_generation_in_place #1 (`STATS_INDEX_EPOCH` 1022 -> 1023 and
    # the `open_db` schema block). Neither touches this site's SQL, table
    # selection, predicate, ordering, selected column, execution condition or
    # effect, so the contract and its MAINT inert rule stand.
    # Reviewed re-pin (#1020, base a781dec99), for
    # _rebuild_stats_index_locked #1. The closure reaches the owner-record
    # liveness helper `_cctally_db._repair_marker_is_live` through the W9
    # keeper fence (`_lib_wal_checkpoint._fence_at`). Changed
    # (`~ computed-by` `_repair_marker_is_live`, `- computed-by`
    # `_read_repair_owner`, `+ computed-by` `_read_repair_owner_record`,
    # `_read_owner_record_text`, `_owner_record_file`,
    # `_decode_repair_owner`, `+ binding` `_OWNER_RECORD_FILE_NAME`,
    # `_OWNER_RECORD_READ_ATTEMPTS`): the record reader now resolves
    # `<marker>/owner` for a directory-form record (a volume without hard
    # links) with a bounded re-read, the old decoding moved unchanged into
    # `_decode_repair_owner`, and the identity-unavailable lease is taken
    # from the record file actually read. A file-form record reads and
    # judges exactly as before. It is file-system Python state, never SQL:
    # this site's `SELECT COUNT(*) FROM {tbl}` over the unchanged
    # `_REBUILD_COUNT_TABLES`, its table selection, predicate, ordering,
    # selected column, parameters, execution condition and read-only effect
    # are unchanged, so the contract and its MAINT inert rule stand.
    # Reviewed re-pin (#1003/#1004, base bfc595fe9), for
    # _rebuild_stats_index_locked #1. Added: `binding` and `assigned`
    # `_cctally_record._BLOCK_TOTALS_ENGINE` (#1003 D1's engine slot, which
    # `_compute_block_totals` consults; only `_scratch_read_adapters` sets it,
    # never this rebuild), `computed-by _cctally_record._block_totals_reprice`
    # (today's full re-price body, moved unchanged out of
    # `_compute_block_totals`) and `binding
    # _lib_retained_records.MATERIALIZE_FOR_TESTS` (#1004 D4's test switch).
    # Changed: `BlockTotals` (gains `add_priced`, the one per-entry fold step
    # `fold_block_totals` and the engine share), `_compute_block_totals` and
    # `fold_block_totals` (the seam and the shared step, same additions in the
    # same order), and the producer, whose read pass keeps its retained
    # records as a coordinate-backed `RetainedRecords` and installs the legacy
    # account normalization as a decode-time hook instead of an in-place loop.
    # All of it is Python state, never SQL: this site's `SELECT COUNT(*) FROM
    # {tbl}` over the unchanged `_REBUILD_COUNT_TABLES`, its table selection,
    # predicate, ordering, selected column, parameters, execution condition
    # and read-only effect are unchanged, so the contract and its MAINT inert
    # rule stand.
    # Reviewed re-pin (#916, base 6807e4052), for
    # _rebuild_stats_index_locked #1. The closure reaches
    # `_cctally_cache.sync_cache`. Added: `binding _cctally_cache._ingest_frontier`
    # (the module's existing frontier handle, which sync_cache now reads for
    # the `claude_ingest_walk_orphan_residual` key) and `computed-by
    # _cctally_cache._clear_claude_walk_verdicts` (the rebuild and truncation
    # wipes' single DELETE of the walk-complete marker and that token).
    # Changed: `sync_cache` (an orphan-only walk now ends residual-only and
    # writes the token instead of the marker, the re-walk UPSERT is chosen per
    # file from its own -1 cursor, and `finally` withdraws both verdicts),
    # `IngestStats` (gains `full_walk_residual_only` and
    # `orphan_residual_count`), and `assigned _LAST_WARNED_ORPHAN_SET`, whose
    # assigning body is sync_cache; the warning throttle itself is unchanged.
    # All of it is cache.db Python state, never SQL: this site's
    # `SELECT COUNT(*) FROM {tbl}` over the unchanged `_REBUILD_COUNT_TABLES`,
    # its table selection, predicate, ordering, selected column, parameters,
    # execution condition and read-only effect are unchanged, so the contract
    # and its MAINT inert rule stand.
    # Reviewed re-pin (#1018 twin T1, base d94a83792), for
    # _rebuild_stats_index_locked #1. Added: the bindings
    # `_cctally_oauth_samples._HOLD_ELIGIBILITY`, `_READ_ELIGIBILITY_FACTS`
    # and `_SET_ELIGIBILITY` and `_lib_oauth_samples._CANONICAL_FORMAT`, and
    # `computed-by` `_cctally_oauth_samples._maintain_freshness_eligibility`,
    # `_before_reset`, `_lib_oauth_samples.canonical_instant`, `_parse_aware`
    # and `format_request_started`. Changed: `STATS_INDEX_EPOCH` 1023 -> 1024,
    # the helper `open_db` (see the open_db re-pin) and the fold applier
    # `apply_weekly_observation_decision_op` (`~ computed-by`), which beside
    # its unchanged decision upsert and history insert now keeps the decided
    # observation's `claude_weekly_observation_index.weekly_freshness_eligible`
    # current by primary key: a `hold` clears it, an `accept` reads that row's
    # stored genuine flag, weekly value, reset and capture and recomputes it
    # with the parsed pre-reset test (spec 5.1). Those are keyed writes to a
    # projection no detector decision reads. This site's `SELECT COUNT(*)
    # FROM {tbl}` over the unchanged `_REBUILD_COUNT_TABLES`, its execution
    # condition and its read-only effect are unchanged, so the contract and
    # its MAINT inert rule stand.
    # Reviewed re-pin (#1050 T2, base a858a87ab), for
    # _rebuild_stats_index_locked #1. Added: `helper
    # _cctally_core:_ensure_stats_content_revision` and the
    # `_lib_stats_content_revision` installer it calls (`helper`
    # `ensure_stats_content_revision`, `classify`, `_inspect`, `_install`,
    # `_default_guard`, `_contention_errors`, `_is_busy`), with every binding
    # and `computed-by` they read: the kernel's table/index/trigger SQL
    # (`REVISION_TABLE_SQL`, `SCOPE_TABLE_SQL`, `USAGE_SNAPSHOT_INDEX_SQL`,
    # `TRIGGER_SQL` built by `_trigger_sql`/`_body`/`_upsert`/`_owner`/
    # `_render`/`_scope_selects` over `TRACKED_TABLES`), its names, states
    # and `_SCHEMA_READ`. Changed: the helper `open_db` (see the open_db
    # re-pin). The rebuild reaches them only through the scratch's
    # `open_db(_target_path=...)` schema apply, which now installs the
    # kernel objects into the scratch (spec 4.3); each installer statement
    # is registered as its own MAINT contract. This site's `SELECT COUNT(*)
    # FROM {tbl}` over the unchanged `_REBUILD_COUNT_TABLES`, its execution
    # condition and its read-only effect are unchanged, so the contract and
    # its MAINT inert rule stand.
    # Reviewed re-pin (#1050 T3, base 737379aab), for
    # _rebuild_stats_index_locked #1. Added: `computed-by
    # _lib_stats_content_revision.child_set_unchanged` with its helper
    # `_default_value` and bindings `CHILD_TABLES`, `_CHILD_SELECTS`,
    # `_CHILD_COLUMNS` and `_UNDECIDABLE`, and `computed-by
    # _cctally_five_hour._open_block_child_rows`. Changed: `computed-by
    # _cctally_five_hour.project_open_block_end`, reached through
    # `_refresh_every_open_block` in the scratch rebuild: it now builds its
    # model and project rows with `_open_block_child_rows` and skips its
    # unchanged DELETE and INSERT statements when
    # `child_set_unchanged` finds the stored set equal to them (an
    # exact-key read of the same window and account the DELETE names). The
    # rows the projection leaves are identical either way. This site's
    # `SELECT COUNT(*) FROM {tbl}` over the unchanged `_REBUILD_COUNT_TABLES`,
    # its execution condition and its read-only effect are unchanged, so the
    # contract and its MAINT inert rule stand.
    # Reviewed re-pin (#1050 T3 fix, base 7602973ef), for
    # _rebuild_stats_index_locked #1. Changed: only the binding
    # `_lib_stats_content_revision._CHILD_COLUMNS`, which drops its
    # `ORDER BY cid` (the column order only has to agree between the two
    # tuple sets built from that one read, and the sort cost a temp B-tree on
    # the live record path). The column set it returns is unchanged, so the
    # contract and its MAINT inert rule stand.
    # Reviewed re-pin (#1055, base a2b64a5fb; the same delta on a merge
    # candidate over d2da6cd94), for _rebuild_stats_index_locked #1, reached
    # through `sync_cache`. Added: `computed-by
    # _cctally_cache._wait_behind_drain_unit` and the
    # `_lib_codex_drain_admission` helpers it calls (`ClaudeWaiter`,
    # `_waiter_path`, `lock_busy`), their bindings
    # (`CLAUDE_HOOK_DRAIN_POLL_SECONDS`, `CLAUDE_WAITER_FILE_NAME`,
    # `CLAUDE_WAITER_HOLD_ALLOWANCE_SECONDS`, `GATE_FILE_NAME`,
    # `_WAITER_MAGIC`, `_WAITER_VERSION`, `_monotonic_ns`) and `assigned
    # _cctally_core.CACHE_LOCK_CODEX_PATH`, the lock the wait probes.
    # Changed: `sync_cache` (its `drain_wait_seconds` keyword, the bounded
    # wait after a refused first attempt, and the nested cleanup that
    # unlocks before it releases the waiter), `_acquire_cache_flock` (its
    # `poll` and absolute `deadline` keywords; a `timeout`-only call keeps
    # the old loop) and `assigned _LAST_WARNED_ORPHAN_SET`, whose assigning
    # body is sync_cache. All of it is lock-file and waiter-record Python
    # state, never SQL, and only the hook-tick Claude leg passes
    # `drain_wait_seconds`, so the wait never runs on the rebuild path. This
    # site's `SELECT COUNT(*) FROM {tbl}` over the unchanged
    # `_REBUILD_COUNT_TABLES`, its execution condition and its read-only
    # effect are unchanged, so the contract and its MAINT inert rule stand.
    # Reviewed re-pin (#1068, base 4b75e59f8; the delta on the branch merged
    # with that main), for _rebuild_stats_index_locked #1, reached through
    # `sync_cache`. Added: `computed-by` `_cctally_cache` helpers
    # `_ensure_incarnation_id_committed`, `_conversation_rollup_epoch`,
    # `_rollup_certification_allowed`, `_rollup_row_seal`,
    # `_format_input_fingerprint`, `_session_max_message_ids` and
    # `_account_scoped_connection`, with the bindings
    # `_CONVERSATION_FINGERPRINT_FORMAT_VERSION`,
    # `_CONVERSATION_ROLLUP_DERIVATION_VERSION` and `_ROLLUP_SEAL_COLUMNS`.
    # Changed: `sync_cache` (it inserts the cache incarnation id under the
    # cache flock), `_fill_conversation_sessions_filter_columns` (it stamps a
    # certified row's `input_fingerprint`), `open_cache_db` (a fence row
    # sends a current store's open through the serialized branch, which
    # clears a dead run's fence rows) and `assigned _LAST_WARNED_ORPHAN_SET`,
    # whose assigning body is sync_cache. All of it reads or writes
    # cache.db `cache_meta` and conversations.db `conversation_sessions`,
    # never stats.db. This site's `SELECT COUNT(*) FROM {tbl}` over the
    # unchanged `_REBUILD_COUNT_TABLES`, its execution condition and its
    # read-only effect are unchanged, so the contract and its MAINT inert
    # rule stand.
    # Reviewed re-pin (#1072, base c43cfa068), for
    # _rebuild_stats_index_locked #1, reached through `sync_cache`. Added:
    # the bindings `CLAUDE_ACCOUNTING_GENERATION_KEY`, `ROLLUP_CURSOR_KEY`,
    # `ROLLUP_PENDING_KEY` and `_ROLLUP_PENDING_MAX_IDS`, and the
    # `computed-by` `_cctally_cache` helpers
    # `_delete_claude_session_entries` (every `session_entries` delete, which
    # rotates the accounting generation), `_ensure_claude_accounting_generation`
    # and its `_committed` twin (mint the generation in cache.db `cache_meta`),
    # `_read_rollup_meta`, `_delete_rollup_meta`, `_read_rollup_pending`,
    # `_write_rollup_pending`, `_merge_rollup_pending` (the rollup's pending
    # set and traversal cursor in conversations.db `cache_meta`) and
    # `_arm_rollup_backfill_restarting_traversal`. Changed: `sync_cache` (its
    # deletes go through the rotating helper), `_resumable_reingest_conversation_messages`
    # (records its deleted sessions and arms the rollup backfill in its own
    # completion commit), `_consume_promote_command_args` (records the
    # sessions a promote rewrote) and `assigned _LAST_WARNED_ORPHAN_SET`,
    # whose assigning body is sync_cache. All of it reads or writes cache.db
    # `session_entries` and `cache_meta` and conversations.db `cache_meta`,
    # never stats.db. This site's `SELECT COUNT(*) FROM {tbl}` over the
    # unchanged `_REBUILD_COUNT_TABLES`, its execution condition and its
    # read-only effect are unchanged, so the contract and its MAINT inert
    # rule stand.
    # Reviewed re-pin (#1042, base b957702e1), for
    # _rebuild_stats_index_locked #1, reached through `sync_cache`. Added:
    # the batch bounds `CLAUDE_ACCOUNTING_BATCH_FILES` and
    # `CLAUDE_ACCOUNTING_BATCH_BYTES`, the per-file savepoint statements
    # `_CLAUDE_ACCOUNTING_SAVEPOINT`, `_CLAUDE_ACCOUNTING_RELEASE` and
    # `_CLAUDE_ACCOUNTING_ROLLBACK_TO`, and the `computed-by` `_cctally_cache`
    # helpers `_rollback_claude_batch` (rolls back the open accounting batch)
    # and `_session_files_identity_missing` (whether a `session_files` row
    # needs its identity backfill). Changed: `sync_cache` (the Claude
    # accounting walk commits once per batch, with a savepoint per file),
    # `_ClaudeAttributionRun` (its `file_ops`, the ops the current file
    # appended), `_attribute_claude_rows` (passes `file_ops` to
    # `append_decisions`),
    # `_ensure_session_files_row` (its `commit` keyword) and `assigned
    # _LAST_WARNED_ORPHAN_SET`, whose assigning body is sync_cache. All of it
    # is cache.db transaction control and cache.db `session_files`,
    # `session_entries`, `claude_cost_decisions` and `cache_meta` writes,
    # never stats.db, and the journal records the walk appends are unchanged
    # (the same 141 items in 3 ops on the #939 copy as main). This site's
    # `SELECT COUNT(*) FROM {tbl}` over the unchanged
    # `_REBUILD_COUNT_TABLES`, its execution condition and its read-only
    # effect are unchanged, so the contract and its MAINT inert rule stand.
    # Reviewed re-pin (#1094, base 32c087be8), for
    # _rebuild_stats_index_locked #1, reached through `sync_cache`. Changed:
    # only `_cctally_cache._consume_title_fts`, whose title-index backfill
    # now sends its `'rebuild'` through
    # `_lib_conversation_fts_integrity.conversation_fts_command` instead of
    # executing the FTS command inline. Added, all from that new module and
    # reached only through that call: the `computed-by` helpers
    # `conversation_fts_command`, `write_locked`, `_rollback`,
    # `retract_unless_listed`, `_retraction_condition`, `_check_key`,
    # `_has_cache_meta`, `_table_exists`, `build_key` (the build key memoized
    # per process), `fts5_module_available`, `_probe_digest`, `_probe_rows`,
    # `_fts5_table_sql` and `_segment` (the sentinel tokenizer probe in a
    # private `:memory:` connection), with the bindings `BUILD_ROW_PREFIX`,
    # `_BUILD_ROW_UPPER`, `INVALIDATED_KEY`, `SENTINEL_CODE_POINTS`,
    # `_ANY_BUILD_ROW_SQL`, `_DELETE_BUILD_ROWS_SQL`, `_UTC_NOW_SQL`,
    # `_SEGMENTS_PER_ROW`, `_TRUNCATION_ROW`, `_BUILD_KEY_MEMO` and
    # `_FTS5_MEMO`. Nothing was removed. All of it reads or writes
    # conversations.db `cache_meta` build and invalidation rows and the
    # `conversation_title_fts` index (in one write transaction with the
    # command), or a `:memory:` probe, never stats.db. `_cctally_journal` is
    # unchanged on the branch, so this site's `SELECT COUNT(*) FROM {tbl}`,
    # its table selection (the unchanged `_REBUILD_COUNT_TABLES`, absent from
    # the delta), its predicate (none), ordering (none), selected column
    # (`COUNT(*)`), parameters (none), execution condition and read-only
    # effect are unchanged, so the contract and its MAINT inert rule stand.
    # Reviewed re-pin (#787 / #861 Task 2, base d77d88bfa), for
    # _rebuild_stats_index_locked #1. Added: the authority kernel of
    # `_cctally_core` (`Authority`, `authority_scope`, `operation_boundary`,
    # `operation_deadline`, `require_capability`, `has_capability`,
    # `current_authority`, the capability observers and violation latch, with
    # their bindings), the query service `_cctally_store_access` (sessions,
    # admission, the AD19 header probe, readiness reads, the composed
    # authorizer and `QUERY_TEMP_STORE`), reached through the cache facade
    # `_facade_session_read` / `_read_claude_session_entries` and through
    # `open_db`'s branch classification (`full_open_branch_capability`,
    # `_immutable_header_probe`); the AD20 access record
    # (`_record_data_dir_access`, `data_dir_access_ok`,
    # `data_dir_access_record_path`, `DATA_DIR_ACCESS_RECORD_NAME`,
    # `_DATA_DIR_ACCESS_FIELDS`); the readiness twins
    # `quota_projection_incomplete_flag` and the content-revision reader; and
    # the Codex metadata resolution cache bindings. Changed: the capability
    # checks in `open_db`, `open_cache_db`, `_cache_open_guarded`,
    # `_recover_corrupt_cache`, `sync_cache`, `get_claude_session_entries`,
    # `_reconcile_durable_applied_migration_errors` and
    # `_ensure_stats_content_revision`; `ensure_dirs`, which now writes or
    # removes the data directory's access record; and the producer
    # `_rebuild_stats_index_locked` itself, which leaves the stats maintenance
    # lock file beside a live publication (AD22: one `O_CREAT | O_APPEND`
    # open, no statement). All of it is capability checks, `mode=ro` query
    # sessions or file effects on the record and lock files. This site's
    # `SELECT COUNT(*) FROM {tbl}`, its table selection (the unchanged
    # `_REBUILD_COUNT_TABLES`, absent from the delta), its predicate (none),
    # ordering (none), selected column (`COUNT(*)`), parameters (none),
    # execution condition and read-only effect are unchanged, so the contract
    # and its MAINT inert rule stand.
    # Second delta on the same review: `_stats_journal_cleared`, the stats
    # query precheck's bounded wait for a live writer's transient
    # `-journal` (`journal_mode=DELETE`) to clear before a persistent one
    # is refused. It only tests the file's existence and sleeps; no
    # statement, so the contract and inert rule still stand.
    # Third delta on the same review (#787 / #861 Task 2 fix tranche I2d):
    # `ensure_dirs` now writes the access record only after a chmod that
    # returned success; `data_dir_access_ok` reads the record through an
    # `O_RDONLY | O_NOFOLLOW | O_NONBLOCK` descriptor checked with `fstat`;
    # the stats query precheck names its journal refusal through
    # `_STATS_JOURNAL_REFUSAL`, and `_build_session` maps SQLite's read-only
    # rollback error (`_hot_journal_refusal`, `_SQLITE_READONLY_ROLLBACK`)
    # to that same typed refusal; the header probe's `corrupt` refusal now
    # carries SQLite's own text ("file is not a database"). All of it is
    # file checks, exception mapping and a message literal on `mode=ro`
    # query sessions; no statement against stats.db changed, so the
    # contract and its MAINT inert rule stand.
    # Fourth delta (Task 2 fix tranche I2e): `ensure_dirs` decides the
    # access record through `_record_data_dir_access_after_chmod`, which
    # also mints it after a chmod that raised EPERM/ENOTSUP/EOPNOTSUPP (AD20
    # revision 20; `_DATA_DIR_MODE_REFUSED_ERRNOS`); `diagnostic_flock`
    # records the last OS error (`_GUARD_OS_ERROR`) and
    # `_maintenance_busy_error` names it (AD18); `_unavailable` marks its
    # refusals `query_refusal` / `sqlite_text` for the Q-W1 rendering. Each
    # is a file-mode decision, an error message or an exception attribute;
    # no statement against stats.db changed, so the contract and its MAINT
    # inert rule stand.
    # Fifth delta (Task 2 fix tranche I2f): the query admission `_admit`
    # maps an `OSError` other than contention from its shared `flock` to
    # the typed `unavailable` refusal, chained to the OS error, instead of
    # letting it propagate. Exception mapping and a message literal on the
    # admission lock; no statement against stats.db changed, so the
    # contract and its MAINT inert rule stand.
    # Sixth delta (#787 / #861 Task 3 fix tranche I3c, base eb04ac636):
    # `~ computed-by _cctally_store_access._QueryConnection`, which gains the
    # class attribute `query_session_snapshot = True` so a Codex
    # conversation envelope borrows a query session's read snapshot instead
    # of refusing it. A constant on the query connection class; no
    # statement against stats.db changed, so the contract and its MAINT
    # inert rule stand.
    # Seventh delta (#787 / #861 Task 4 I4a, base 04b5c7b33):
    # `~ computed-by _cctally_store_access._read_store`, whose stats
    # readiness probe now admits a malformed content-revision singleton
    # (no reusable revision, no obligation) instead of refusing the store
    # as corrupt, the semantics the owner opener already had. An admission
    # decision in the query-session probe; no statement against stats.db
    # changed, so the contract and its MAINT inert rule stand.
    # Eighth delta (#787 / #861 Task 4 I4a final enforcement):
    # `~ binding _cctally_core.UNSPECIFIED_AUTHORITY_RAISES`, flipped to
    # True so an owner entry reached with no established authority raises
    # (spec 5.1 / AD5). A guard flag, not SQL; no statement against
    # stats.db changed, so the contract and its MAINT inert rule stand.
    # Ninth delta (#787 / #861 Task 4 I4c, spec 5.9 W9 keeper row, base
    # d95706580): `~ computed-by _lib_wal_checkpoint._timer_main`, which
    # now runs its rounds inside the new
    # `+ computed-by _lib_wal_checkpoint._timer_authority` (the `process`
    # authority through `+ computed-by _cctally_core.establish_authority`,
    # imported lazily) and also catches `QueryAuthorityViolation` per
    # round. The closure reaches it through the W9 keeper's
    # `_start_timer_locked`. Thread authority, never SQL; no statement
    # against stats.db changed, so the contract and its MAINT inert rule
    # stand.
    # Tenth delta (#787 / #861 I5 review fix round, base 9defccd1b):
    # `+ computed-by _cctally_core._reset_scope_var` with
    # `+ binding _cctally_core.CROSS_CONTEXT_RESETS` and
    # `_CROSS_CONTEXT_RESETS_MAX`, and `~ computed-by` `_AuthorityScope`,
    # `_OperationBoundary` and `_OperationDeadline`, whose exit now leaves a
    # context variable unchanged (and records its name) when the scope was
    # entered in another context, instead of setting it to None (F5);
    # `+ binding _cctally_store_access.SCHEMA_MISMATCH_REASONS` and
    # `~ computed-by` `_check_admissible`, `_session` and `QueryService`,
    # whose `tolerate` argument lets a caller admit a schema-mismatched
    # store read-only (F4, the dashboard session-title read). Context
    # bookkeeping and a query-session admission decision; no statement
    # against stats.db changed, so the contract and its MAINT inert rule
    # stand.
    # Eleventh delta (#787 / #861 I5c' AD29, base 9556fdda8): `+ binding`
    # `_cctally_core._ADMISSION_BUDGET` and `_ADMISSION_ACTIVE`,
    # `+ computed-by` `AdmissionBudget`, `_ActiveAdmission`,
    # `_AdmissionScope`, `_OperationBudget`, `_owned_budget`, `_owned_here`,
    # `_policy_admission_s`, `admission_deadline`, `admission_scope` and
    # `operation_budget`, `- computed-by` `_OperationDeadline` and
    # `operation_deadline` (no longer reached from `_session`), and
    # `~ computed-by` `remaining_deadline`, `QueryService` and `_session`:
    # a query session's deadline is now the read unit's admission budget,
    # debited by admission time only, and each admission's effective
    # deadline. Admission bookkeeping; no statement against stats.db
    # changed, so the contract and its MAINT inert rule stand.
    # Twelfth delta (#787 / #861 I5d, base e9510b78f): `~ computed-by`
    # `_cctally_core.admission_deadline` (a caller deadline inside a running
    # admission now tightens it, K2), `_cctally_store_access._check_admissible`
    # (a tolerated schema reason still notifies the owner, N8) and
    # `_cctally_store_access._admit` and `_header_probe_deadline` (docstrings
    # restated for AD29, N5). Admission bookkeeping and owner notification;
    # no statement against stats.db changed, so the contract and its MAINT
    # inert rule stand.
    # Thirteenth delta (#787 / #861 I5g-I5h, base 322215e9e): `+ binding`
    # `_cctally_store_access._HEADER_PROBED` (the AD19 verdicts a process
    # probed itself, which a diagnosis worker returns, AD30 revision 29),
    # `+ computed-by _header_stat_key` (the AD19 cache key, extracted
    # unchanged for the AD30 handoff), `~ computed-by _stats_header_kind`
    # (reads that key and records its own probes) and `~ computed-by
    # _connect_ro` (an `uncached` flag for the AD31 held-session reader;
    # stats connections keep `cached_statements=0` as before). The AD19 key,
    # verdicts and probe are unchanged and no statement against stats.db
    # changed, so the contract and its MAINT inert rule stand.
    # Fourteenth delta (#787 / #861 Task C fix round, base 82b9c66d1):
    # `~ computed-by _cctally_store_access._precheck`, which now refuses a
    # stats header the AD19 probe could not read (`kind is None`) with its
    # own detail, "stats.db could not be read", instead of falling through
    # to the not-a-rollback-index detail. The same `unavailable` refusal,
    # raised at the same point before any connection opens; no statement
    # against stats.db changed, so the contract and its MAINT inert rule
    # stand.
    # Fifteenth delta (#787 / #861 fix round 5, base 82b9c66d1): `+ computed-by
    # _cctally_store_access._cache_repair_owner_alive` (R32-1: a cache.db
    # repair marker whose owner record decodes and names a live PID refuses a
    # query as `maintenance`, read without creating a process) with `~
    # computed-by _precheck` calling it for cache.db only, and a `notify`
    # flag threaded through `~ _check_admissible`, `~ _session` and `~
    # QueryService` (R32-V2: the AD12 outstanding-work probe reads readiness
    # without waking the owner). Cache classification and owner notification;
    # no statement against stats.db changed, so the contract and its MAINT
    # inert rule stand.
    # Sixteenth delta (#787 / #861 fix round 9, base 15adf32a0): `~
    # computed-by _cctally_db._pid_is_alive`, which now reads an
    # `OverflowError` from `os.kill` (a PID beyond a C int in a legacy or
    # corrupt owner record) as "not alive" instead of raising. A liveness
    # answer for a marker's owner; no statement against stats.db changed, so
    # the contract and its MAINT inert rule stand.
    # Seventeenth delta (#1100, base 01be5d771): the AD19 header probe in
    # `_cctally_store_access`. `+ computed-by` `_classify_header_bytes`,
    # `_header_verdict` and `_remember_header_verdict` (the classification,
    # empty/short-read rules and cache/AD30 writes, moved out of
    # `_stats_header_kind` unchanged) and `_header_probe_script` (the
    # interpreter program, now length-parameterized and byte-identical at
    # 20); `- binding _HEADER_PROBE_SCRIPT` (reached through that function
    # now; the constant stays); `~ _header_probe_argv`, `_run_header_probe`
    # and the `_HEAD_ARGV0` assignment (the length parameter; byte-identical
    # argv at 20) and `~ _stats_header_kind` (the fresh mode). They spawn a
    # child that reads header bytes and classify them; no statement against
    # stats.db changed, so the contract and its MAINT inert rule stand.
    # Reviewed re-pin (#862 Task B, base 528685e63), for
    # _rebuild_stats_index_locked #1, reached through `sync_cache`. Added: the
    # change-feed prune `_cctally_cache._prune_accounting_feed` with its bound
    # `_ACCOUNTING_PRUNE_SECONDS`, and through it the read-model owner's
    # `prune_feed` and its helpers `TxBudget`, `_begin`, `_rollback`, `_now`,
    # `_iso`, `_cutoff_seq`, `_feed_state`, `_prune_bound`, `_prune_due`,
    # `_leaked_writer_rows` and `_clear_leaked_writer_rows`, the bindings
    # `FEED_CUTOFF_EVENTS` and `FEED_CUTOFF_SECONDS`, and from `_cctally_db`
    # the arming probe `accounting_feed_armed` with `_RM_ARMED`,
    # `ACCOUNTING_READ_MODELS_MIGRATION`, `ACCOUNTING_FEED_ARMED_KEY`,
    # `ACCOUNTING_FEED_SUPPRESS_KEY` and `ACCOUNTING_WRITER_MARKER_KEY`.
    # Changed: `sync_cache` (it brackets its wipe, verdict and residual writes
    # with the transaction-local writer marker, runs the Claude rebuild
    # transition and readiness completion through the `_cctally_db` feed
    # primitives, and prunes the Claude feed when it is not a request
    # ingest), `_withdraw_cache_meta_marker` (the withdrawal carries the
    # writer marker and runs an optional same-transaction callback) and
    # `assigned _LAST_WARNED_ORPHAN_SET`, whose assigning body is sync_cache.
    # Nothing was removed. All of it reads or writes cache.db `cache_meta`,
    # `schema_migrations` and the 054 feed tables (`accounting_change_feed`,
    # `accounting_feed_state`, `accounting_provider_state`), never stats.db.
    # `_cctally_journal` is unchanged on the branch, so this site's `SELECT
    # COUNT(*) FROM {tbl}`, its table selection (the unchanged
    # `_REBUILD_COUNT_TABLES`, absent from the delta), its predicate (none),
    # ordering (none), selected column (`COUNT(*)`), parameters (none),
    # execution condition and read-only effect are unchanged, so the contract
    # and its MAINT inert rule stand.
    # Reviewed re-pin (#862 amendment 5a, base 314ee059a), for
    # _rebuild_stats_index_locked #1, reached through the closure's
    # `_cctally_store_access.QueryService`. Added: `computed-by`
    # `HeldQuerySnapshot` and the bindings `HELD_SNAPSHOT_CACHE_KIB`,
    # `HELD_SNAPSHOT_PURPOSES`, `_HELD_SNAPSHOTS` and `_HELD_SNAPSHOTS_LOCK`;
    # changed (`~ computed-by`): `QueryService`, which gains the
    # `held_snapshot` method a dashboard or TUI build opens its one cut
    # handle with (a read-only `query` session over cache.db on a 2 MiB page
    # cache, opened under its own `query` authority scope). Nothing was
    # removed, and no existing QueryService method
    # changed. The rebuild never opens a held snapshot: it is process-side
    # Python state over cache.db, never stats.db SQL. `_cctally_journal` is
    # unchanged, so this site's `SELECT COUNT(*) FROM {tbl}`, its table
    # selection (the unchanged `_REBUILD_COUNT_TABLES`), predicate (none),
    # ordering (none), selected column (`COUNT(*)`), parameters (none),
    # execution condition and read-only effect are unchanged, so the
    # contract and its MAINT inert rule stand.
    # Reviewed re-pin (#862 amendment 5a revisions 3 and 4, base ad4e6fa0d),
    # for the same site through the same `QueryService` closure. Added:
    # `computed-by` `_cctally_core.admission_budget`; changed
    # (`~ computed-by`): `HeldQuerySnapshot`, which is now admitted under the
    # interactive read budget, takes an optional `admit_by` caller deadline
    # and binds its read unit's admission budget for the holder thread, and
    # `QueryService`, whose `held_snapshot` defaults to `policy="interactive"`
    # and forwards `admit_by`. The rebuild still never opens a held snapshot,
    # and `_cctally_journal` is unchanged, so this site's SQL, table
    # selection, predicate, ordering, selected column, parameters, execution
    # condition and read-only effect are unchanged and the contract and its
    # MAINT inert rule stand.
    # Reviewed re-pin (#1111, base 434467dd9), for the same site through the
    # closure's `_cctally_store_access` stats precheck. Changed
    # (`~ computed-by`): `_header_probe_deadline` only, which now takes the
    # admission's absolute deadline (`admission_deadline()`) instead of
    # rebuilding it as `now` plus a remainder read later; nothing was added
    # or removed. It computes the AD19 header probe's deadline, Python state
    # that never reaches SQL. `_cctally_journal` is unchanged, so this site's
    # `SELECT COUNT(*) FROM {tbl}`, its table selection (the unchanged
    # `_REBUILD_COUNT_TABLES`), predicate (none), ordering (none), selected
    # column (`COUNT(*)`), parameters (none), execution condition and
    # read-only effect are unchanged, so the contract and its MAINT inert
    # rule stand.
    # Reviewed re-pin (#862 Task B I8e, base cec5fc0a6; recomputed by I8f on the
    # tree merged with #1111), for the same site through its `sync_cache`
    # closure. Added: the CPU pacer
    # (`_lib_cpu_pacer`: `CpuPacer`, `_UnitRecord`, the live-thread reading,
    # `pace`, `auto_pace`, `bounded`, `safe_region`, `outside_transaction`,
    # `progress_handler`, `PACER`, `_SAFE_PREDICATE` and its tuning constants)
    # and, in `_cctally_cache`, `_paced_discovery`, `_scan_jsonl_tree` and
    # `_DISCOVERY_PACE_DIRECTORIES`. Changed (`~`): `_iter_claude_jsonl_files`,
    # which lists the same `**/*.jsonl` regular files from one `os.scandir`
    # walk instead of `Path.glob`; `sync_cache`, whose discovery runs inside
    # `_paced_discovery`; `_run_cache_plan_with_recovery`, which may pause
    # between two legs only outside a transaction; `_connect_ro`, which sets
    # an SQLite progress handler (a pacing checkpoint that always returns 0,
    # never an abort) on a query-session connection when the dashboard armed
    # the pacer; and `_LAST_WARNED_ORPHAN_SET`, whose assignments sit in the
    # changed `sync_cache` body and are themselves unchanged. A pacer pause
    # is a sleep: it issues no SQL and never runs inside a writer transaction
    # or (beyond its 0.5 s bound) under a writer flock. `_cctally_journal` is
    # unchanged, so this site's SQL, table selection, predicate, ordering,
    # selected column, parameters, execution condition and read-only effect
    # are unchanged and the contract and its MAINT inert rule stand.
    # Reviewed re-pin (#862 Task B I8h, base 7159a62f1), for the same site.
    # Added: `_cctally_core._HEADER_PROBE_MEMO`, `_immutable_header_probe_read`
    # (the old probe body, moved unchanged) and `_main_file_identity` (one
    # `os.stat` tuple). Changed (`~`): `_immutable_header_probe`, which now
    # reuses an `ok` verdict while the main file's (device, inode, size,
    # mtime, ctime), stat'ed before and after the read, is unchanged, and
    # otherwise reads exactly as before; `_cctally_cache._harden_cache_sidecars`,
    # which applies a sidecar's mode only when `_path_mode_state` shows it
    # differs (the same final modes, without rewriting ctime); and
    # `_lib_cpu_pacer._darwin_live_thread_rate`, which loads libproc through
    # `ctypes.PyDLL` instead of `CDLL` (the GIL is held across the call; the
    # reading itself is unchanged). The verdict is read through an
    # `immutable=1` connection that never reaches stats.db, the modes are
    # file-system state, and the pacer reading is a thread-CPU figure: none
    # is SQL on this site. `_cctally_journal` is unchanged, so this site's
    # `SELECT COUNT(*) FROM {tbl}` over the unchanged `_REBUILD_COUNT_TABLES`,
    # its table selection, predicate, ordering, selected column, parameters,
    # execution condition and read-only effect are unchanged, and the
    # contract and its MAINT inert rule stand.
    # Reviewed re-pin (#862 Task B I8i, base bbd926da8), for the same site.
    # Added: `computed-by _cctally_cache._session_file_rows`, which reads
    # cache.db `session_files` either whole (a full walk, exactly the two
    # SELECTs `sync_cache` ran before) or, for a targeted pass, by
    # primary-key `path IN (...)` chunks of the pass's own paths. Changed
    # (`~`): `sync_cache`, whose `prior_sizes` and `existing` maps now come
    # from that helper, and `_LAST_WARNED_ORPHAN_SET`, whose assignments sit
    # in the changed `sync_cache` body and are themselves unchanged. Both
    # reads are cache.db accounting cursors, never stats.db. `_cctally_journal`
    # is unchanged, so this site's `SELECT COUNT(*) FROM {tbl}` over the
    # unchanged `_REBUILD_COUNT_TABLES`, its table selection, predicate,
    # ordering, selected column, parameters, execution condition and
    # read-only effect are unchanged, and the contract and its MAINT inert
    # rule stand.
    # Reviewed re-pin (#862 Task B I8i, base 9b13e7721), for the same site.
    # Added: `binding _lib_cpu_pacer._MAX_EXPONENT`, the cap on the
    # exponent `CpuPacer.reserve` hands `math.exp`; changed (`~`):
    # `computed-by _lib_cpu_pacer.CpuPacer`, whose `reserve` reads it. The
    # pacer issues no SQL and `_cctally_journal` is unchanged, so this
    # site's query, table selection, predicate, ordering, selected column,
    # parameters, execution condition and read-only effect are unchanged,
    # and the contract and its MAINT inert rule stand.
    # Reviewed re-pin (#862 Task B I8l, base facb01664), for the same site.
    # Added: `computed-by _cctally_store_access._busy_timeout_seconds`, the
    # query busy timeout moved out of `_connect_ro` unchanged (the same
    # min(policy cap, remaining admission deadline) value); changed (`~`):
    # `_connect_ro` (it calls that helper), and `QueryService`, `_session`
    # and `_build_session`, which gain a `keep` parameter, default None,
    # through which a `StatementReader(reuse_connection=True)` lends its
    # kept stats.db connection to its next read unit. Only the snapshot
    # build's reader passes it; this site's reads take the default, so they
    # open, admit, bind and tear down exactly as before. `_cctally_journal`
    # is unchanged, so this site's query, table selection, predicate,
    # ordering, selected column, parameters, execution condition and
    # read-only effect are unchanged, and the contract and its MAINT inert
    # rule stand.
    # Reviewed re-pin (#862 Task B I8r, base 9334a0d80), for the same site.
    # Changed (`~`): `computed-by _cctally_store_access._teardown`, which
    # now closes right after the ROLLBACK instead of listing and detaching
    # the attachments first (after a session that built TEMP views the
    # rollback resets every schema, so that listing re-parsed them all; the
    # close detaches them). This site's reads open, admit, bind and tear
    # down as before, and `_cctally_journal` is unchanged, so this site's
    # query, table selection, predicate, ordering, selected column,
    # parameters, execution condition and read-only effect are unchanged,
    # and the contract and its MAINT inert rule stand.
    # Reviewed re-pin (#862 Task B I8r, base 9334a0d80), for the same site.
    # Added: `computed-by _cctally_store_access._build_admitted` (the
    # admission scope and its one binding retry, moved out of `_session`
    # unchanged), `_connect_writer` and `_rw_uri` (the request writer's
    # `mode=rw` owner connection, which now carries its own admission);
    # changed (`~`): `_build_session` (a `writer` flag, default False,
    # selecting that connection and read-write attachments) and `_session`
    # (calls `_build_admitted`). This site's reads take the default
    # (`writer=False`) and open, admit, bind and tear down as before, and
    # `_cctally_journal` is unchanged, so this site's query, table
    # selection, predicate, ordering, selected column, parameters, execution
    # condition and read-only effect are unchanged, and the contract and its
    # MAINT inert rule stand.
    # Reviewed re-pin (#862 Task B I8u, base 6a7f852cb), for the same site.
    # Added: `binding _lib_cpu_pacer._EXTENSION_LOG` (how many extension
    # outcomes the pacer's diagnostics keep) and `computed-by
    # _lib_cpu_pacer._open_phase_path` (names the open `_lib_perf` phases
    # for that record); changed (`~`): `computed-by _lib_cpu_pacer.CpuPacer`
    # (the certificate walk's one-time pause extension, `extend`, and the
    # wait bookkeeping `_wait_limit`/`_charge` it shares between `_pause`
    # and `reserve`) and `_UnitRecord` (the extension's fields). The pacer
    # runs no SQL and opens no store: it decides only how long an enrolled
    # owner thread sleeps at a checkpoint outside writer regions (the
    # extension only lengthens that sleep in a granted refresh unit). The
    # Codex discovery change of the same branch does not reach this site.
    # `_cctally_journal` is unchanged, so this site's query, table
    # selection, predicate, ordering, selected column, parameters, execution
    # condition and read-only effect are unchanged, and the contract and its
    # MAINT inert rule stand.
    # Reviewed re-pin (#862 Task B I8x, base fd0bfd5dc), for the same site.
    # Added: the CPU admission arbiter's bindings
    # (`_lib_cpu_pacer.ADMISSION_DEADLINE_SECONDS`, `COLD_BURST_CPU_SECONDS`,
    # `OWNER`, `REQUEST`, `_COST_WEIGHT`, `_SCOPE_PREDICATE`) and its records
    # (`computed-by _lib_cpu_pacer._Booking`, `_Waiter`,
    # `_admission_counters`); removed: `binding
    # _lib_cpu_pacer.MAX_RESERVE_SECONDS`, which `CpuPacer.reserve` no longer
    # reads (a reservation now waits at most the admission deadline);
    # changed (`~`): `computed-by _lib_cpu_pacer.CpuPacer` (the arbiter:
    # bookings, the per-class queues, `admit`, `store_scope`, and `pace` /
    # `reserve` deciding on the estimate plus the booked credit) and
    # `_UnitRecord` (its `booking` field). The pacer runs no SQL and opens no
    # store: it decides only when a thread sleeps before or between its own
    # work. `_cctally_journal` is unchanged, so this site's query, table
    # selection, predicate, ordering, selected column, parameters, execution
    # condition and read-only effect are unchanged, and the contract and its
    # MAINT inert rule stand.
    # Reviewed re-pin (#862 Task B I8y, base 77c3b5405), for the same site.
    # Added: `computed-by _lib_cpu_pacer._darwin_thread_cpu` (a read of one
    # thread's CPU time by native id through libproc, so a booking owes what
    # its thread has not used yet); changed (`~`): `binding
    # _lib_cpu_pacer.PACER` (built with that reader), `computed-by
    # _lib_cpu_pacer.CpuPacer` (`admit_owner`, the in-scope consumption
    # report `_report`, the per-thread pricing `_shown`, and the wait-cause
    # diagnostics), `_Booking` (its thread id, CPU and admission fields) and
    # `_admission_counters` (the new diagnostic counters). The pacer runs no
    # SQL and opens no store: it decides only when a thread sleeps before or
    # between its own work. `_cctally_journal` is unchanged, so this site's
    # query, table selection, predicate, ordering, selected column,
    # parameters, execution condition and read-only effect are unchanged,
    # and the contract and its MAINT inert rule stand.
    # Reviewed re-pin (#862 Task B I8z, base 6cbe309ad), for the same site,
    # reached through `sync_cache`. Removed: `computed-by
    # _cctally_cache._session_files_identity_missing` (one `session_files`
    # SELECT per walked file); changed (`~`): `sync_cache`, whose existing
    # full `session_files` read now also selects whether each row carries
    # both identity columns, so the walk decides each file's identity
    # backfill from that set, and `assigned _LAST_WARNED_ORPHAN_SET`, whose
    # assigning body is sync_cache. All of it reads cache.db `session_files`,
    # never stats.db, and the walk writes what it wrote before. This site's
    # `SELECT COUNT(*) FROM {tbl}` over the unchanged `_REBUILD_COUNT_TABLES`,
    # its execution condition and its read-only effect are unchanged, so the
    # contract and its MAINT inert rule stand.
    # Reviewed re-pin (#862 Task B I8ac, base b53ecd9c5), for the same site.
    # Removed: `binding _lib_cpu_pacer._SCOPE_PREDICATE`, a store-scope
    # predicate nothing ever installed (F5), so `in_store_scope` counts only
    # the marked scopes, as it always did; changed (`~`): `computed-by
    # _lib_cpu_pacer.CpuPacer`, whose `stats` now copies its counters under
    # `_lock` and reads the admission figures under the arbiter after
    # releasing it (F1: the reverse nesting deadlocked against a head
    # waiter), whose `_shown` prices a booking by wall time when its
    # thread's CPU read fails instead of as fully shown (F6), and whose
    # `in_store_scope` drops the dead predicate branch (F5). The pacer runs
    # no SQL and opens no store: it decides only when a thread sleeps before
    # or between its own work. `_cctally_journal` is unchanged, so this
    # site's query, table selection, predicate, ordering, selected column,
    # parameters, execution condition and read-only effect are unchanged,
    # and the contract and its MAINT inert rule stand.
    # Reviewed re-pin (#862 F2.2, 88971ac3f; FIX5 item 7; base 92398e0dc,
    # delta run 363382d2dcccb5d9): + computed-by `_cctally_read_model_owner.
    # _arm_wal_checkpoints`, `_commit`, `_wal_after_commit`; ~ `_begin`,
    # `prune_feed`. The read-model owner's commits now go through `_commit`
    # (`conn.commit()` then the WAL policy's frame report) and its connection
    # is armed for writer-owned PASSIVE checkpoints. That is connection
    # housekeeping after each commit: no statement against the stats tables,
    # its keys, predicates, ordering, selected columns, parameters, execution
    # conditions or write effects changed, and a PASSIVE checkpoint moves no
    # row. The contract and MAINT stay valid. This was the one failure at
    # ce66eab7a (run f6a6f868181b08e8), introduced by this branch.
    # Reviewed re-pin (#862 FIX15, base 2dd110f9c; delta run
    # 7f1770b9f489c663): + binding `_cctally_store_access._PIN_STAMP`,
    # + computed-by `_lib_wal_checkpoint._keeper_attempt_locked`;
    # ~ computed-by `_cctally_store_access.HeldQuerySnapshot`, `QueryService`,
    # `_build_session`, `_lib_wal_checkpoint._timer_round`. The closure
    # reaches the store-access classes through `_cctally_cache`'s facade
    # session reads and the WAL timer through `_timer_main`. FIX12-B item 1
    # (efdf1f95e) adds the `_PIN_STAMP` context variable, which a held
    # snapshot sets around its session build and `_build_session` stamps with
    # `clock()` right after `BEGIN`; `HeldQuerySnapshot` and
    # `QueryService.held_snapshot` take an optional `clock` and expose
    # `pinned_at`. That is a monotonic timestamp read, no statement. FIX12-B
    # item 4 (0d74d8c81) moves the keeper's PASSIVE attempt out of
    # `_timer_round` into `_keeper_attempt_locked`, called with
    # `fenced=False`, so the timer's attempt is the same identity check and
    # `policy.attempt` as before (its fence check stays in `_timer_round`'s
    # earlier loop); a PASSIVE checkpoint moves no row. The producer, its
    # `sql` line and every helper line are byte-identical to the base, so this
    # site's `SELECT COUNT(*)` over `_REBUILD_COUNT_TABLES`, its table
    # selection, keys, predicate, ordering, selected column, parameters,
    # execution condition and read-only effect are unchanged, and the
    # contract and its MAINT inert rule stand.
    # Reviewed re-pin (#789 / #863 Task B T2, for T1's ae589dab3; base
    # a1849e374, delta run 4a53c55d2f54ad1f): + binding/computed-by/helper
    # `_lib_source_predicate` (`RootSpec`, `WalkReport`, `_OsStat`,
    # `_stat_backend`, the role constants and suffixes, `_name_rule`,
    # `_relative_parts`, `_walk`, `iter_sources`, `source_qualifies`),
    # `_lib_codex_rollout_container.archive_name_date` with its suffix and
    # archive-name bindings, `_lib_work_counters` (`bump` and its counter
    # bindings), `_cctally_cache._count_source_stats`, `_counted_cursor_rows`,
    # `_source_is_file`, `discovery_sync`, `DiscoverySyncResult` and the
    # `DISCOVERY_SYNC_ROLES` / `_DISCOVERY_SYNC_ENTRIES` / `_DISCOVERY_UNSET`
    # bindings; `_lib_cpu_pacer.auto_pace` moves from helper to computed-by;
    # ~ `_iter_claude_jsonl_files`, `_scan_jsonl_tree`, `_session_file_rows`,
    # `get_claude_session_entries`, `sync_cache`, `_LAST_WARNED_ORPHAN_SET`.
    # T1 factored the Claude walk onto the shared source predicate and walk
    # (the pacer is now passed in as the walk's `pace` callable rather than
    # called), counted directory enumerations, source stats and cursor rows in
    # the in-memory work counters, and added the discovery sync adapter. That
    # is file-system enumeration, a pure name and containment rule and
    # in-process counting: no statement against the stats tables, and none of
    # their keys, predicates, ordering, selected columns, parameters,
    # execution conditions or write effects. `_cctally_journal` is unchanged,
    # so this site's `SELECT COUNT(*)` over `_REBUILD_COUNT_TABLES` and its
    # read-only effect are unchanged, and the contract and its MAINT inert
    # rule stand. T2's own changes move no digest (the `now` digest is T1's).
    # Reviewed re-pin (#789 / #863 Task B T3, base b62ebb9f4, delta run
    # a36d337f2bf6f058, unchanged on rerun): the closure reaches the
    # discovery adapter through `sync_cache` and `discovery_sync`. Added:
    # `discovery_plan`, `discovery_complete`, `_discovery_sync_engaged`,
    # `_discovery_engaged`, `_discovery_mechanism_available`,
    # `_discovery_owner`, `_discovery_roots`, `_discovery_spellings`,
    # `_discovery_certifiable`, `_publish_walk_report`,
    # `collect_walk_report`, `_active_walk_report` with the
    # `_WALK_REPORT_SINK` and `_DISCOVERY_OWNER_CLASS` bindings, and through
    # `discovery_root_specs` the root resolvers it already used elsewhere
    # (`_claude_projects_candidates`, `_codex_provider_roots`,
    # `_codex_walk_role`, `CodexProviderRoot`, `_canonical_codex_path`,
    # `_codex_locations`, `cctally._codex_home_roots`,
    # `_cctally_core._resolve_claude_projects_dirs`,
    # `_lib_codex_rollout_container` `CodexLocations` / `home_locations` /
    # `release_walked_archives` and their directory-name bindings,
    # `_lib_source_identity` `source_root_key` / `identity_path` /
    # `_required_string` / `_IDENTITY_PATH_ALIAS`); and the D7 incarnation
    # helpers `_claude_source_evidence`, `_claude_evidence_matches`,
    # `_claude_prefix_hash`, `_claude_prefix_digest`,
    # `_resolve_claude_incarnation`. Changed: `discovery_sync` (the one-shot
    # and explicit roles), `DiscoverySyncResult`, `IngestStats` (two
    # frozenset fields), `_scan_jsonl_tree` (its report sink), `sync_cache`
    # (the evidence read, the resolver, the evidence columns in its cursor
    # upsert, the outstanding set), `open_cache_db` (the column-add heal
    # rotates the population token) and `_LAST_WARNED_ORPHAN_SET`. All of it
    # writes `cache.db` cursors, `cache_meta` keys, the discovery registry
    # files and in-process state; none of it issues a statement against the
    # stats tables. `_cctally_journal` is unchanged, so this site's
    # `SELECT COUNT(*) FROM {tbl}` over the unchanged `_REBUILD_COUNT_TABLES`,
    # its table selection, predicate, ordering, selected column, parameters,
    # execution condition and read-only effect are unchanged, and the
    # contract and its MAINT inert rule stand.
    # Reviewed re-pin (#789/#863 T4, base 4044c66a4), for
    # _rebuild_stats_index_locked #1. The closure reaches `discovery_plan`
    # and `_discovery_sync_engaged` (`~ computed-by`) through the adapter
    # T1-T3 already put in it. Added: `_discovery_pricing_plan` (one
    # `cache_meta` pricing-fingerprint read that may re-plan a covered
    # Claude transcript plan full), `_record_discovery_consumer` with the
    # `_DISCOVERY_CONSUMERS` / `_DISCOVERY_CONSUMERS_LOCK` bindings (the
    # diagnostics block's latest plan per store and provider, in process
    # memory, reading the store's own discovery acknowledgement), and
    # `_discovery_hook_active_target`, which qualifies a Codex hook's
    # active transcript through the existing `_qualify_codex_targets` and
    # so brings in its unchanged file-system resolvers
    # (`CodexDiscoveredFile`, `_canonical_codex_container`,
    # `_codex_archive_dir`, `_codex_container_is_contained`,
    # `_codex_identity_path`, `_select_codex_container` and the
    # `_lib_codex_rollout_container` container helpers and kind
    # bindings). All of it is `cache.db` reads, file-system stats and
    # in-process state; none of it issues a statement against the stats
    # tables. `_cctally_journal` is unchanged, so this site's `SELECT
    # COUNT(*) FROM {tbl}` over the unchanged `_REBUILD_COUNT_TABLES`, its
    # table selection, predicate, ordering, selected column, parameters,
    # execution condition and read-only effect are unchanged, and the
    # contract and its MAINT inert rule stand.
    # Reviewed re-pin (#789/#863 fix round 2, CR11, base 5adbfd8a2), for
    # _rebuild_stats_index_locked #1. Changed (`~ computed-by`): only
    # `_cctally_cache._discovery_engaged`, which now answers whether the
    # discovery mechanism is available instead of also reading the store's
    # durable acknowledgement and the discovery file's coverage (a one-shot
    # on an unseeded store now plans full once and seeds its baseline, spec
    # D11/M28). It reads no store at all; none of it issues a statement
    # against the stats tables. `_cctally_journal` is unchanged, so this
    # site's `SELECT COUNT(*) FROM {tbl}` over the unchanged
    # `_REBUILD_COUNT_TABLES`, its table selection, predicate, ordering,
    # selected column, parameters, execution condition and read-only effect
    # are unchanged, and the contract and its MAINT inert rule stand.
    # Reviewed re-pin (#789/#863 fix round 4, R-ALIAS, base ab1068078), for
    # _rebuild_stats_index_locked #1. Added (`+ computed-by`):
    # `_cctally_cache._walk_report_aliases` (a dict copy of a walk report's
    # alias map) and `_lib_source_predicate.alias_target_stat` (one counted
    # `os.stat` of a symlinked source's target). Changed (`~ computed-by`):
    # `_lib_source_predicate.WalkReport` (a non-compared `aliases` map) and
    # `iter_sources` (records each admitted alias's target stat instead of
    # stat-ing its mode inline); `_cctally_cache.discovery_complete` and
    # `_publish_walk_report` (a full walk's aliases become the ack's polled
    # set, and only a set past the cap, `too_many_aliases`, lists the
    # provider incomplete, instead of any alias); and
    # `_record_discovery_consumer` (adds the polled count to its in-memory
    # diagnostics entry). All of it is file-system stats, `cache.db` /
    # `conversations.db` acknowledgement writes through the unchanged
    # frontier writer, the discovery file and in-process state; none of it
    # issues a statement against the stats tables. `_cctally_journal` is
    # unchanged, so this site's `SELECT COUNT(*) FROM {tbl}` over the
    # unchanged `_REBUILD_COUNT_TABLES`, its table selection, predicate,
    # ordering, selected column, parameters, execution condition and
    # read-only effect are unchanged, and the contract and its MAINT inert
    # rule stand.
    # Reviewed re-pin (#789/#863 fix round 8, R-BARRIER, base b77544765), for
    # _rebuild_stats_index_locked #1. Added (`+ computed-by`):
    # `_cctally_cache._discovery_residual` (a transcripts result's per-file
    # residual paths, read from the stats object through
    # `_lib_ingest_frontier.conversation_residual_paths`). Changed
    # (`~ computed-by`): `_cctally_cache._discovery_certifiable` (a
    # transcripts result is certified for its ack by
    # `conversation_ack_certifiable`: a complete census with no pass-level
    # deferral; accounting is unchanged) and `discovery_complete` (passes
    # those residual paths to the unchanged frontier writer, which records
    # them as outstanding). All of it is in-process stats reads and
    # `conversations.db` acknowledgement writes; none of it issues a
    # statement against the stats tables. `_cctally_journal` is unchanged,
    # so this site's `SELECT COUNT(*) FROM {tbl}` over the unchanged
    # `_REBUILD_COUNT_TABLES`, its table selection, predicate, ordering,
    # selected column, parameters, execution condition and read-only effect
    # are unchanged, and the contract and its MAINT inert rule stand.
    # Reviewed re-pin (#789/#863 fix round 9, R-BARRIER (k) and R-REPLACED,
    # base c048c1199), for _rebuild_stats_index_locked #1. Added
    # (`+ binding`): `_cctally_cache._DISCOVERY_REFUSALS` (a process-local
    # dict of the closed reason of a refused transcripts pass, per store and
    # provider, read only by the diagnostics); (`+ computed-by`):
    # `_note_discovery_refusal` (sets or clears that dict entry under the
    # consumers lock from the result's pass-level deferral, through
    # `_lib_ingest_frontier.conversation_pass_refusal`). Changed
    # (`~ computed-by`): `discovery_complete` (calls that helper, and passes
    # the unchanged frontier writer `replaced` for a `source_replaced`
    # deferral, which arms an in-process escalation). All of it is
    # in-process state and `conversations.db` / `cache.db` acknowledgement
    # writes; none of it issues a statement against the stats tables.
    # `_cctally_journal` is unchanged, so this site's `SELECT COUNT(*) FROM
    # {tbl}` over the unchanged `_REBUILD_COUNT_TABLES`, its table
    # selection, predicate, ordering, selected column, parameters, execution
    # condition and read-only effect are unchanged, and the contract and its
    # MAINT inert rule stand.
    # Reviewed re-pin (#789/#863 fix round 12, Codex on the fallback
    # planner, base bf43a2d4b; it replaces fix rounds 10 and 11, whose sweep
    # machinery is removed), for _rebuild_stats_index_locked #1. Removed
    # (`- computed-by` / `- binding`): `_cctally_cache.
    # _discovery_hook_active_target` (the covered Codex hook leg) and the
    # Codex container closure only it reached here (`_qualify_codex_targets`,
    # `_select_codex_container`, `_canonical_codex_container`,
    # `_codex_archive_dir`, `_codex_container_is_contained`,
    # `_codex_identity_path`, `CodexDiscoveredFile` and the
    # `_lib_codex_rollout_container` selection helpers and kind constants).
    # Changed (`~ computed-by`): `_discovery_engaged` (False for Codex,
    # `_lib_ingest_frontier.discovery_covers`), `_discovery_sync_engaged`
    # (no longer adds a hook's active transcript to a covered plan) and
    # `discovery_complete` (returns at once for Codex); and
    # `_lib_source_predicate._walk` / `iter_sources` (fix round 11's kept
    # change: a listing that fails with any `OSError`, at the start or
    # partway, marks the walk unreadable, as `PermissionError` did). All of
    # it is in-process routing, file-system listing and `cache.db` /
    # `conversations.db` acknowledgement writes through the unchanged
    # frontier writer; none of it issues a statement against the stats
    # tables. `_cctally_journal` is unchanged, so this site's `SELECT
    # COUNT(*) FROM {tbl}` over the unchanged `_REBUILD_COUNT_TABLES`, its
    # table selection, predicate, ordering, selected column, parameters,
    # execution condition and read-only effect are unchanged, and the
    # contract and its MAINT inert rule stand.
    # Reviewed re-pin (#1152, base 3cb8bc34d; merged over main 025daacd0): the closure reaches the
    # read-model owner's `prune_feed` through `sync_cache` and
    # `_cctally_cache._prune_accounting_feed` (both unchanged), and #1152
    # rewrote that prune as elapsed-bounded slices of guarded autocommit
    # statements. Added: computed-by `PruneWrite`, `PruneResult`,
    # `_CarriedCut`, `_PrunePlan`, `_PruneSlice`, `_prune`, `_prune_write`,
    # `_prune_clock`, `_prune_params`, `_prune_cost`, `_set_busy_timeout`
    # (the lock-wait cap, a `PRAGMA busy_timeout`), `_plan_read`,
    # `_pending_cut`, `_count_cut`, `_age_cut`, `_store_identity` (the store
    # key of the carried state) and `_is_lock_error`; the bindings
    # `FEED_CUTOFF_RECHECK_SEQ`, `FEED_CUTOFF_RECHECK_SECONDS`, `PRUNE_SLICES`,
    # `PRUNE_REPLANS`, `PRUNE_START_ROWS`, `PAGE_TARGET_FRACTION` (the width
    # target), the SQL constants `_PRUNE_CAP`, `_PRUNE_LIMIT`, `_PRUNE_GUARD`,
    # `_PRUNE_PLAN_SQL`, `_PRUNE_LEAKED_SQL`, `_PRUNE_DRAIN_SQL`,
    # `_PRUNE_MARK_SQL`, `_PRUNE_CUT_RELEASE_SQL`, `_PRUNE_PACED_RELEASE_SQL`
    # and `_PRUNE_TERMS`, and the process state `_PRUNE_WIDTH`, `_PRUNE_EST`,
    # `_PRUNE_PLAN` and `_PRUNE_OWED`; and through `_prune_write`'s error
    # path the diagnostic logger `_diagnostic` with `_DIAG_LAST` and
    # `DIAGNOSTIC_INTERVAL_SECONDS`, which lazily imports `_cctally_record`'s
    # `_hook_tick_log_line`, `_hook_tick_log_rotate_if_needed`,
    # `_hook_log_safe_free_text`, `_hook_log_error_detail` and `_cctally`,
    # with their bindings `_HOOK_LOG_FIELD_SEPARATOR_SUBSTITUTE`,
    # `_HOOK_LOG_PATHISH`, `_HOOK_LOG_UUIDISH`, `cctally.
    # HOOK_TICK_LOG_ROTATE_BYTES` and the assigned `_cctally_core.
    # HOOK_TICK_LOG_PATH` / `HOOK_TICK_LOG_ROTATED_PATH` (it appends one
    # rate-limited line to `hook-tick.log`). Removed: `_begin`, `_commit`,
    # `_rollback` (no prune transaction remains), `_prune_bound` (unused),
    # `_cutoff_seq` and `_prune_due` (no longer called by the prune; the
    # first now composes `_count_cut` and `_age_cut`), `_feed_state`,
    # `_leaked_writer_rows` and `_clear_leaked_writer_rows` (the plan read
    # and the guarded `_PRUNE_LEAKED_SQL` replace them). Changed:
    # `prune_feed` (the slice loop). Every statement reads or writes
    # cache.db `cache_meta`, `schema_migrations`, `accounting_change_feed`,
    # `accounting_feed_state` and `accounting_feed_consumers`, never stats.db,
    # and the logger touches only a log file. `_cctally_journal` is unchanged,
    # so this site's `SELECT COUNT(*)` over `_REBUILD_COUNT_TABLES`, its table
    # selection, keys, predicate, ordering, selected column, parameters,
    # execution condition and read-only effect are unchanged, and the
    # contract and its MAINT inert rule stand. #1152 fix round 1 changes only
    # the body of computed-by `_PruneSlice.learn_delete` (a DELETE finished
    # under the width target grows the learned width by at least one row);
    # it adds, removes and changes no dependency or statement, so the
    # contract and its MAINT inert rule stand. #1152 fix round 2 adds the
    # binding `_PRUNE_MARKED` (process state: the plan identity and cut of a
    # mark phase completed by an earlier slice) and changes the body of
    # computed-by `_PruneSlice.run`, which reads it at entry and sets or
    # drops it beside its existing `marked_cut` updates, so a slice that
    # lacked the time for the cutoff release does not repeat the marks. No
    # statement, parameter or table changes, and nothing touches stats.db,
    # so the contract and its MAINT inert rule stand. #1152 fix round 3
    # renames computed-by `PruneResult` to `PruneSliceResult` (the same
    # three-field NamedTuple, so the cache module's own `PruneResult` is
    # not shadowed), and changes the bodies of computed-by
    # `_PruneSlice.refuse` (a refused unit's estimate terms are scaled so
    # its one-row cost is at most half the post-plan allowance, instead of
    # halved), `_prune` (a lock error before any work was found no longer
    # owes the pair; a clock comment) and `prune_feed` (its docstring). It
    # adds and removes no dependency and changes no statement, parameter or
    # table, and nothing touches stats.db, so the contract and its MAINT
    # inert rule stand. Merged over main 025daacd0, whose
    # #789 / #863 re-pin precedes this note: the pin below is recomputed over
    # the merged closure, which carries both changes, and neither side's
    # statements, tables or effects change.
    # Reviewed re-pin (#1157, base 2d062b4c8, the pre-implementation tree),
    # for _rebuild_stats_index_locked #1. Nothing removed. Added: the
    # streamed Claude fold (`_iter_claude_session_entries`,
    # `_fold_entry_stream`, `_reduce_entry_list`, the `_consume_aware`
    # marker), the bulk child's recovery refusal (`_cctally_core.
    # RECOVERY_DISABLED`, `refuse_recovery`, `RecoveryPendingRefusal`) and the
    # pacer's cancellation (`_lib_cpu_pacer._CANCEL_CHECK`, `PaceCancelled`).
    # Changed: `get_claude_session_entries`, `_read_claude_session_entries`
    # and `_facade_session_read` (the ``consume`` fold), `_cache_open_guarded`
    # and `_recover_corrupt_cache` (refuse recovery inside the child),
    # `IngestStats` (`rebuild_reason`), and `CpuPacer` / `_UnitRecord` /
    # `pace` (external pause and cancellation). All of it is in-process
    # folding, pacing and `cache.db` open policy; none of it issues a
    # statement against the stats tables, and `_cctally_journal` is
    # unchanged, so this site's SQL, predicate, ordering, parameters and
    # read-only effect stand. (The marker is a decorator because the call
    # graph reads a module-level `f.attr = ...` as a rebinding of `f`, which
    # had cut 654 dependencies from this closure.)
    # Merged over main 785af0e4a, whose #1152 re-pin precedes this note:
    # the pin below is recomputed over the merged closure, which carries
    # both changes, and neither side's statements, tables or effects
    # change.
    # Reviewed re-pin (#1157 fix round F2, base 9201690fc). Nothing removed.
    # Added: computed-by `_lib_cpu_pacer._cancel_point` (raises
    # `PaceCancelled` when a bulk child's cancel flag is set, outside a
    # writer region) and `_lib_cpu_pacer._may_pause_here` (reads the pacer's
    # thread-local unit / held / safe state and the safe predicate).
    # Changed: computed-by `_lib_cpu_pacer.auto_pace` (calls both before its
    # existing pacing) and the assigner of `_CANCEL_CHECK`
    # (`set_cancel_check`, docstring only). All of it is in-process pacing
    # and cancellation with no statement; `_cctally_journal` is unchanged,
    # so this site's `SELECT COUNT(*)` over `_REBUILD_COUNT_TABLES`, its
    # table selection, keys, predicate, ordering, selected column,
    # parameters, execution condition and read-only effect stand, and the
    # contract and its MAINT inert rule hold.
    # Reviewed re-pin (#1176 S2, base 7379c34db). The closure reaches the
    # cache.db end-of-sync shrink through `_maybe_truncate_wal` and the W9
    # policy through its timer and finalizer. Added: computed-by
    # `_cctally_cache._auto_wal_shrink` (the shrink helper `_maybe_truncate_wal`
    # now delegates to: a PASSIVE then one TRUNCATE on its own short-lived
    # cache.db/conversations.db connection), `AutoShrinkResult` (its result
    # tuple), `_wal_file_size_state` (an `os.stat` of the `-wal` sidecar), the
    # binding `_AUTO_SHRINK_FAILURES` (the outcomes that set the shrink
    # cooldown), and `_lib_wal_checkpoint.connect_for_checkpoint`,
    # `close_checkpoint_connection`, `AttemptToken` and the binding
    # `ATTEMPT_KINDS` (the checkpoint connection and W9's token admission).
    # Removed: the binding `CHECKPOINT_AUTO_BUSY_TIMEOUT_MS` (the caller's
    # connection no longer gets a 100 ms timeout) and computed-by
    # `_cache_wal_truncate_due` (the helper probes the size itself; the
    # budgeted hook still calls the gate, outside this closure). Changed:
    # `_maybe_truncate_wal` (now a thin wrapper), `_run_wal_truncate` (its
    # pragma qualified to `main.`), `WalCheckpointPolicy` (begin/finish/
    # release admission, `checkpoint_completed` removed), and
    # `_keeper_attempt_locked`, `_timer_round`, `after_commit`,
    # `at_boundary`, `finalize`, `_finalize_unkept_locked` (each names its
    # admission kind). All of it is WAL checkpoint housekeeping on cache.db
    # and conversations.db: a checkpoint moves no row and none of it issues
    # a statement against the stats tables. `_cctally_journal` is unchanged,
    # so this site's `SELECT COUNT(*)` over `_REBUILD_COUNT_TABLES`, its
    # table selection, keys, predicate, ordering, selected column,
    # parameters, execution condition and read-only effect are unchanged,
    # and the contract and its MAINT inert rule stand.
    # Reviewed re-pin (#1176 S2 review fix round, base 7379c34db; the same
    # dependency set as the re-pin above, 5431241a8f3bdf3b -> 2d31b5635bdf3b13).
    # Changed bodies only: `connect_for_checkpoint` now closes its connection
    # and re-raises on a BaseException in the close-control step;
    # `WalCheckpointPolicy.attempt` and `_auto_wal_shrink` take the W9 grant
    # inside the try that releases it. No statement, table or effect changed:
    # this site's SQL, keys, predicate, ordering, column, parameters,
    # execution condition and read-only effect stand.
    # Reviewed re-pin (#1144 S1 I4, base 66416ea4c), for
    # _cctally_journal:_rebuild_stats_index_locked#1. Changed: only the producer
    # `_cctally_core._init_paths_from_env`, which now also assigns
    # `CACHE_LOCK_ANTIGRAVITY_PATH` (I3, spec §6.7); every path it already
    # assigned (`APP_DIR`, `DB_PATH`, `LOG_DIR`, ...) is computed exactly as
    # before, so only the assigning function's body changed; `PricingSnapshot`
    # gains four Antigravity slots defaulting to the live `ANTIGRAVITY_*` tables
    # (I5, spec §6.9.1), which adds those tables, their card helpers and
    # `AntigravityCard` to the closure while no fold applier reads them (they
    # read the Claude and Codex fields only); and
    # `_cctally_cache._recover_corrupt_cache`'s startup message gains the U8(c)
    # re-derivable suffix (I4, spec §6.6.4), output text only. No SQL, table
    # selection, key, predicate, ordering, selected column, parameter
    # construction, execution condition or write effect of this site changed, so
    # its contract and inert rule stand.
    # Reviewed re-pin (#1144 S1 I9, base 66416ea4c; 8ffec5f1fdf8da5f ->
    # d82839e674cdea83). Changed beyond the I4 set above: only the hook's
    # waiting helper `_cctally_cache._wait_behind_drain_unit` (reached through
    # `sync_cache`), which now also probes `CACHE_LOCK_ANTIGRAVITY_PATH` and,
    # when it is busy, registers the #1055 Claude waiter and polls on the new
    # `_lib_codex_drain_admission.CLAUDE_HOOK_ANTIGRAVITY_POLL_SECONDS`
    # binding (the §11.3 F15 fix: the hook waits out an Antigravity write
    # transaction instead of skipping its ingest); `sync_cache`'s change is
    # its docstring only. Both are flock and waiter-file work outside every
    # SQLite statement: this site's `SELECT COUNT(*)` over
    # `_REBUILD_COUNT_TABLES`, its table selection, keys, predicate,
    # ordering, selected column, parameters, execution condition and
    # read-only effect are unchanged, so its contract and inert rule stand.
    # Reviewed re-pin (#1136, base 4c062367b; d82839e674cdea83 ->
    # 1601a84288c9bfbb). Changed: only the W9 frame counter reached through
    # the keeper fence. `_lib_wal_checkpoint.take_frames` now delegates its
    # one `sqlite3_db_status(SQLITE_DBSTATUS_CACHE_WRITE)` call to the new
    # `_status_call` (+), which resolves the handle through the new
    # `_handle_of` (+), the same `_connection_handle` with the same
    # ValueError/OverflowError -> None mapping; `take_frames` returns the same
    # count or None on the same conditions (rc != 0, a negative count, no
    # status function, no handle). Both helpers are ctypes calls on the
    # connection handle and issue no SQL statement. This site's `SELECT
    # COUNT(*)` over `_REBUILD_COUNT_TABLES`, its table selection, keys,
    # predicate, ordering, selected column, parameters, execution condition
    # and read-only effect are unchanged, so its contract and inert rule stand.
    # Reviewed re-pin (#1172 T5, base a12d5b185; 1601a84288c9bfbb ->
    # ba28122465c01bd5). The closure reaches `_cctally_cache.sync_cache`.
    # Added: the bindings `SESSION_ENTRY_UPSERT_SQL_BAND`,
    # `SESSION_ENTRY_UPSERT_SQL_BAND_LINKED` and `_SESSION_ENTRY_BAND_PHYSICAL`
    # (the session_entries UPSERT with a physical `DO NOTHING` clause, chosen
    # per file for an append into rows at or beyond the cursor),
    # `_CLAUDE_PLAN_CHUNK`, `_CLAUDE_SLOT_COLUMNS`, `_CLAUDE_SLOT_UPDATE` and
    # `_CLAUDE_SLOT_INSERT` (the displacement's keyed reads, in-place UPDATE by
    # id and relocation INSERT on session_entries), and `computed-by`
    # `_ClaudeDisplacementPlan`, `_plan_claude_displacements`,
    # `_apply_claude_displacements` (the planned read's displacement plan and
    # its application inside the file's savepoint), `_DigestingReader` (the
    # walk's own prefix digest) and `_rotate_claude_accounting_generation`
    # (the one cache_meta write of the accounting generation, factored out of
    # `_delete_claude_session_entries`). Changed: `sync_cache` (the
    # per-file walk plans and applies displacements, selects the band
    # statement and binds a planned read's digest and fstat),
    # `_delete_claude_session_entries` (its rotation now calls the helper; the
    # same key and value), and `assigned _LAST_WARNED_ORPHAN_SET`, whose
    # assigning body is sync_cache; the warning throttle itself is unchanged.
    # All of it is cache.db state, never a stats.db statement:
    # `_cctally_journal` is unchanged, so this site's `SELECT COUNT(*)` over
    # `_REBUILD_COUNT_TABLES`, its table selection, keys, predicate, ordering,
    # selected column, parameters, execution condition and read-only effect
    # are unchanged, and its contract and MAINT inert rule stand.
    # Reviewed re-pin (#1172 review fix round, base a12d5b185; the same
    # dependency set as the T5 re-pin above, ba28122465c01bd5 ->
    # 3ec0ae6e35044dda). Changed bodies only: `_ClaudeDisplacementPlan`
    # loses its unread `retired_ids` field and `_plan_claude_displacements`
    # no longer computes it (F3); `sync_cache` snapshots the parse-health
    # counters (`lines_seen`, `lines_malformed`, `assistant_lines_skipped`,
    # `skip_reasons`) before a planned read and restores them when the
    # post-walk fstat check skips the file (F6), in-memory IngestStats
    # fields only. No statement, table or effect changed: this site's
    # `SELECT COUNT(*)` over `_REBUILD_COUNT_TABLES`, its table selection,
    # keys, predicate, ordering, selected column, parameters, execution
    # condition and read-only effect stand, and its contract and MAINT inert
    # rule hold.
    # Reviewed re-pin (#1106, base 713df8b92; 3ec0ae6e35044dda ->
    # f4a1390c202e34a3). No dependency added or removed; changed (`~`) only
    # two cache.db helpers the closure reaches through `sync_cache`'s shared
    # parse-health stage: `_cctally_cache._open_codex_finalization_step`
    # opens its finalization transaction with `BEGIN IMMEDIATE` instead of
    # `BEGIN` (spec 6.1: the write lock is taken first, so the step waits
    # under the busy timeout instead of failing a read-then-write upgrade),
    # and `_cctally_cache._update_parse_health_meta`'s finalization-stage arm
    # re-raises an `SQLITE_BUSY`-coded error instead of swallowing it (spec
    # 6.5.6), every other `DatabaseError` still swallowed; the
    # `commit=True` (Claude) arm is unchanged. Both act on the cache.db
    # connection's transaction and exception flow only, never on a stats.db
    # statement: `_cctally_journal` is unchanged, so this site's `SELECT
    # COUNT(*)` over `_REBUILD_COUNT_TABLES`, its table selection, keys,
    # predicate, ordering, selected column, parameters, execution condition
    # and read-only effect are unchanged, and its contract and MAINT inert
    # rule stand.
    # Reviewed re-pin (#1145 S2 T2, base 17459c721), for _cctally_journal:_rebuild_stats_index_locked#1.
    # Changed: the binding `STATS_INDEX_EPOCH` 1024 -> 1025 (spec 6.6); the binding
    # `_STATS_READ_INDEX_DDL` (the Claude budget digest index predicate becomes
    # `vendor = 'claude'`); the binding `_REBUILD_COUNT_TABLES`, which gains
    # `antigravity_quota_frames` and `antigravity_quota_readings`, so this
    # site's read-only `SELECT COUNT(*) FROM {tbl}` also counts those two
    # journal-derived tables for the rebuild record; the binding
    # `_lib_stats_content_revision.TRACKED_TABLES` (the `budget_milestones`
    # owner predicate becomes `vendor = 'claude'`); the helper `open_db`
    # (its new schema, above); and the producer itself, whose pass now gives
    # a semantically contradictory record a `None` slot and folds Antigravity
    # receipts in bounded batches (`_AntigravityRebuildFold`, whose
    # statements are their own ANTIGRAVITY contracts). The site remains a
    # read-only row count over the registered tables at rebuild, never inside
    # a live decision: its predicate, ordering, selected columns, parameters
    # and effect are unchanged and the added tables carry no Claude detector
    # input, so the contract and its MAINT inert rule stand.
    # Reviewed re-pin (#1145 S2 amendment A1, base 2fc0581d6). Changed: the
    # binding `_REBUILD_COUNT_TABLES`, which now also lists
    # `antigravity_quota_pairs` and `antigravity_quota_intervals` (this
    # site's read-only `SELECT COUNT(*) FROM {tbl}` counts them for the
    # rebuild record); the helper `open_db` (the A1 schema above); and the
    # producer itself, which folds Antigravity receipts in batches of 512
    # with contradictions kept as a count and a maximum timestamp, and spills
    # stamp-excluded trigger rows through `spill_triggers` (its INSERT is its
    # own QUARANTINE contract). The site remains a read-only row count over
    # the registered tables at rebuild, never inside a live decision: its
    # predicate, ordering, selected columns, parameters and effect are
    # unchanged and the added tables carry no Claude detector input, so the
    # contract and its MAINT inert rule stand.
    # Reviewed re-pin (GPT-6.3 Astra pricing sync 2026-12-12, base 9979140e4;
    # f4a1390c202e34a3 -> 6260fd5039511b56). Changed: only two data bindings,
    # `_lib_pricing.CODEX_MODEL_PRICING` (the gpt-6.3-astra card added) and
    # `_lib_pricing.PRICING_SNAPSHOT_DATE` (2026-11-17 -> 2026-12-12, forward
    # only, as the ordered-write rule requires); nothing added or removed, no
    # function in `_lib_pricing.py` changed, and `_cctally_journal.py` is not
    # in the diff. The tables feed cost values the fold computes and the date
    # takes part in write authorization, so the SQL, table selection, keys,
    # predicate, ordering, selected columns, parameters, execution condition
    # and read-only effect stand, and the contract and MAINT inert rule stay
    # valid.
    # Reviewed re-pin (#1145 S2 merge of origin/main a7fad3f26). The two
    # re-pins above changed disjoint bindings of this one site: S2's epoch,
    # index DDL, count tables and rebuild fold, and main's pricing data and
    # snapshot date. The merged closure carries both changes and nothing
    # else (callgraph delta against the branch head 5371ccb78: only
    # `_lib_pricing.CODEX_MODEL_PRICING` and `PRICING_SNAPSHOT_DATE`), so
    # the SQL, table selection, keys, predicate, ordering, selected columns,
    # parameters, execution condition and read-only effect stand, and the
    # contract and its MAINT inert rule stay valid.
    # #1201, base 0267bd309. The two changed computed dependencies are
    # the cctally._codex_home_roots docstring and QueryService.codex_entries
    # passing the selector to cache reads. The schema-qualified checks read
    # only cache metadata. The rebuild's statement, parameters, execution
    # conditions and read-only effect are unchanged. MAINT still applies.
    # Reviewed re-pin (#1145 S2 merge of origin/main bf1441fdb). S2's
    # bindings (above) and #1201's computed dependencies (the
    # `_codex_home_roots` docstring and `QueryService.codex_entries`) are
    # disjoint; the merged closure carries both and nothing else, so the
    # statement, parameters, execution conditions and read-only effect stand
    # and the contract and its MAINT inert rule stay valid (callgraph delta
    # against the branch head 72a1305e7: only `computed-by
    # _cctally_store_access.QueryService` and `cctally._codex_home_roots`).
    # Reviewed re-pin (#1195, base 0272d81a4; 99de6c5bac43e169 ->
    # e8c81f3393929e54). The closure reaches `sync_cache`, which now types an
    # exhausted cache.db busy as `ClaudeCacheBusy` at its owner boundary. Added
    # dependencies: the binding `_cctally_db.CLAUDE_BUSY_SCOPE` and the helpers
    # `ClaudeCacheBusy`, `_raise_claude_cache_busy`, `_claude_busy_cleanup`,
    # `_zero_busy_timeout`, `_withdraw_claude_verdicts_returning`,
    # `_claude_verdict_keys`, `_append_interrupted_rescan`,
    # `_cctally_db._claude_busy_propagates` and `_is_sqlite_busy_error`. They
    # classify and re-raise a busy, run the busy exit's cleanup at a zero
    # timeout, and append a ledger record to the discovery file. Changed
    # dependencies (`sync_cache`, `discovery_sync`/`_plan`/`_complete`,
    # `_withdraw_cache_meta_marker`, the pricing latch, generation, title-FTS,
    # backfill-flag, source-evidence and `accounting_feed_armed` probes) only
    # re-raise a classified busy inside the Claude sync instead of degrading
    # it. None of them reads stats.db or runs inside this rebuild's statement,
    # so its SQL, table selection, keys, predicate, ordering, selected columns,
    # parameters, execution condition and read-only effect stand, and the
    # contract and its MAINT inert rule stay valid.
    # Reviewed re-pin (#1195 review corrections; e8c81f3393929e54 ->
    # 812d8751835e82a1). Three closure functions changed, and none of them
    # runs SQL against stats.db. `sync_cache`'s `finally` now exits a
    # manually entered perf phase only while it is still on its stack.
    # `_withdraw_claude_verdicts_returning` now logs, instead of raising, a
    # non-`OSError` failure of the ledger append. `_discovery_engaged` changed
    # only in its docstring. The rebuild's statement and contract stand as
    # stated above.
    # Reviewed re-pin (#1130, base 9f6d2d629; 812d8751835e82a1 ->
    # 486bf08018440570). The closure reaches the AD19 header probe through
    # the stats precheck. Changed (`~ computed-by`), nothing added or
    # removed: `_run_header_probe`, whose launch, communication and cleanup
    # now run inside one try/finally that reads `time.monotonic()` once at
    # exit and, when that read is past the probe's deadline, appends
    # ("stats_header_probe", read - deadline) to the admission's overrun
    # context list; `_reap_header_probe`, which no longer appends that
    # record itself; and `_record_admission_overrun`, its docstring only.
    # The deadline, the refusal, the child's argv and `Popen` arguments and
    # both computed timeouts are unchanged, and the overrun list is Python
    # state that never reaches SQL. So this site's SQL, table selection,
    # keys, predicate, ordering, selected columns, parameters, execution
    # condition and read-only effect stand, and the contract and its MAINT
    # inert rule stay valid (spec
    # docs/superpowers/specs/2026-12-15-1130-probe-deadline-load-design.md
    # §5.1).
    # Reviewed re-pin (#1193, base cb49f0dbc; 486bf08018440570 ->
    # b135d24d2038cc2b). The closure reaches `sync_cache`, which now defers
    # a torn first read of an in-place-rewritten Claude transcript behind a
    # `session_files.deferred_incarnation` marker (cache migration 061) and
    # classifies marked files in a pre-pass. Added (`+`): the bindings
    # `_CLAUDE_COMMITTED_COLUMNS` (the eight committed cursor columns a
    # marker is fenced by) and `_CLAUDE_MARKER_OBSERVED` (the five stat
    # fields of its observed stat), and the helpers `ClaudeDeferredClass`,
    # `_classify_claude_deferred`, `_claude_torn_refresh`,
    # `_claude_pread_exact`, `_claude_read_consistent`,
    # `_claude_deferred_column_present`, `_cache_store_incarnation`,
    # `_claude_committed_tuple`, `_claude_deferred_rows`,
    # `_encode_claude_deferred_marker`, `_decode_claude_deferred_marker` and
    # `_claude_marker_valid`: they probe and read the marker column and
    # `cache_meta.cache_incarnation_id` on the cache.db connection, encode
    # and decode the marker JSON, and read the source file through
    # `os.pread`. Changed (`~`): `sync_cache` (the pre-pass, the marker-only
    # write and its batch settlement, the marker clearing in the cursor
    # upsert and the truncation reset, the deferral decision and the
    # settlement of a raced read), `_resolve_claude_incarnation` (it also
    # returns its proof class), `_DigestingReader` (it remembers its last
    # line), `IngestStats` (the diagnostic `files_deferred_incomplete`) and
    # the `_LAST_WARNED_ORPHAN_SET` assignment, which lives in the changed
    # `sync_cache` body. Nothing was removed. None of them reads or writes
    # stats.db or runs inside this rebuild's statement, so its SQL, table
    # selection, keys, predicate, ordering, selected columns, parameters,
    # execution condition and read-only effect stand, and the contract and
    # its MAINT inert rule stay valid.
    # Reviewed re-pin (#1196, base 00656471b; b135d24d2038cc2b ->
    # 96e138954e0cf88f). The closure reaches `sync_cache`, whose walk now
    # sets the diagnostic `IngestStats.walk_aborted` when a failed restore
    # stops it or its closing batch commit is lost; the dashboard refresh
    # reads that field as a failed walk. Changed (`~`): `IngestStats` (the
    # new boolean field), `sync_cache` (the two assignments of that field)
    # and the `_LAST_WARNED_ORPHAN_SET` assignment, which lives in the
    # changed `sync_cache` body. Nothing was added or removed. The field is
    # Python state that never reaches SQL and runs nothing against stats.db
    # or inside this rebuild's statement, so its SQL, table selection, keys,
    # predicate, ordering, selected columns, parameters, execution condition
    # and read-only effect stand, and the contract and its MAINT inert rule
    # stay valid.
    # Reviewed re-pin (#973 T3, base b262766dc; 96e138954e0cf88f ->
    # c62c32cdf845f6f6). Changed (`~`): the producer
    # `_rebuild_stats_index_locked` alone. A cache-skipping rebuild
    # (`update_quota_cache=False`) now reads the replaced generation's Codex
    # quota projection gate before publication, through the separately
    # registered literal read `_read_quota_projection_state_at`, and passes
    # it, with a read-only probe of the cache.db recovery obligation, to
    # `_write_quota_projection_state` (C10: both obligations carried
    # forward). Nothing was added to or removed from the closure. Neither
    # value reaches this site's statement: its `SELECT COUNT(*) FROM {tbl}`
    # over the unchanged `_REBUILD_COUNT_TABLES`, table selection, keys,
    # predicate, ordering, selected columns, parameters, execution condition
    # and read-only effect stand, and the contract and its MAINT inert rule
    # stay valid.
    # Reviewed re-pin (#1216 T1, base 2e93a490d; 96e138954e0cf88f ->
    # b6fd80d69e5e784d). The closure reaches the query-session layer
    # (`_cctally_store_access`), which now lends a doctor gather's kept
    # cache.db and stats.db connections to its diagnostic units (spec §5.6).
    # Added (`+`): the bindings `DIAGNOSTIC_CACHE_KEEP`, `_COMPOSED_CURSORS`,
    # the six `_CURSOR_*` base-method aliases, `_NO_ATTRIBUTE`, and
    # `_READ_PRAGMAS` / `_READ_TABLE_PRAGMAS` (moved from `StatementReader`
    # to module level, gaining the argument-free `temp_store` read), and the
    # helpers `_OpenerState`, `_QueryCursor`, `_close_unit_cursors`,
    # `_query_cursor_class` and `pragma_reads_only`. Changed (`~`):
    # `QueryService` (the reader borrows the published cache keep),
    # `_AuthorizerState` (a unit's body, taint, failure and cursors),
    # `_QueryConnection` (its shortcuts run on a tracked cursor; connection
    # changes taint the unit), `_build_session`, `_cleanup_build`,
    # `_teardown` and `_session` (record the unit, close its cursors at
    # every exit, admit the published cache keep), `_connect_ro` (records
    # the opener's settings) and `_make_authorizer` (a TEMP write or a
    # non-read PRAGMA in a unit's body taints it; its denials are
    # unchanged). The authorizer still denies every write outside TEMP, and
    # none of these runs SQL against stats.db inside this rebuild's
    # statement, so its SQL, table selection, keys, predicate, ordering,
    # selected columns, parameters, execution condition and read-only effect
    # stand, and the contract and its MAINT inert rule stay valid.
    # Reviewed re-pin (#1216 T6, base 33a2b8f3f; b6fd80d69e5e784d ->
    # 087874a899007a60). The closure reaches `_cctally_core.ensure_dirs`,
    # which now creates and hardens nothing when one following `os.stat`
    # shows both the data and log directories private (a directory, mode
    # exactly 0700, owned by the effective user), and then only retires a
    # stale `data-dir-access.json` (spec §5.8). Added (`+`): the helpers
    # `_is_private_owned_dir` (that stat) and
    # `_retire_data_dir_access_record` (the record unlink, moved out of
    # `_record_data_dir_access`). Changed (`~`): `ensure_dirs` (the fast
    # path) and `_record_data_dir_access` (it calls the moved unlink).
    # Nothing was removed. They are file-system Python state that never
    # reaches SQL and run nothing against stats.db or inside this rebuild's
    # statement, so its SQL, table selection, keys, predicate, ordering,
    # selected columns, parameters, execution condition and read-only effect
    # stand, and the contract and its MAINT inert rule stay valid.
    # Reviewed re-pin (#1216 review fixes, base 3f6c7f533; 087874a899007a60
    # -> adc41288c2e6176b). Changed (`~`): `_QueryConnection`, whose
    # `cursor` now taints the unit when its factory is not a cursor class,
    # so a connection that served such a cursor is never kept (review
    # finding 5). Nothing was added or removed. The taint is Python state
    # that never reaches SQL and runs nothing against stats.db or inside this
    # rebuild's statement, so its SQL, table selection, keys, predicate,
    # ordering, selected columns, parameters, execution condition and
    # read-only effect stand, and the contract and its MAINT inert rule stay
    # valid.
    # Reviewed re-pin (#973 merge of main 4b91b1dd6; c62c32cdf845f6f6 and
    # adc41288c2e6176b -> b0fe1f3fd399ef6d). The merged closure is the union of
    # the two reviewed changes above: #973 T3's `_rebuild_stats_index_locked`
    # projection-gate carry-forward and #1216's query-session, `ensure_dirs`
    # and `_QueryConnection` changes. They touch disjoint helpers, and nothing
    # else was added, changed or removed by the merge, so this site's SQL,
    # table selection, keys, predicate, ordering, selected columns,
    # parameters, execution condition and read-only effect stand, and the
    # contract and its MAINT inert rule stay valid.
    # Reviewed re-pin (#973 A2-2/A2-3, base 494db5584; b0fe1f3fd399ef6d ->
    # ea0f0449183f2bba). Changed: only the producer's body, where the quota
    # cache leg call is now wrapped in the recovery admission
    # (`_quota_recovery_prologue`, then `_quota_recovery_settle`) and, for
    # adoptable progress, `_resume_quota_recovery` runs in its place. All of
    # that is cache.db work under the cache flocks, before any stats
    # transaction; no added, removed or changed dependency reaches this
    # site's statement. Its `SELECT COUNT(*)` over `_REBUILD_COUNT_TABLES`,
    # table selection, keys, predicate, ordering, selected column,
    # parameters, execution condition and read-only effect are unchanged, so
    # the contract and its MAINT inert rule stand.
    # Reviewed re-pin (#1053, base 83b622e76990ceb604aed7f1b3b0d8c7756236f8;
    # adc41288c2e6176b -> a843baf7425e29d5). Added (`+`):
    # `_cctally_store_access._evidence_identity`, which `lstat`s a stats
    # repair marker's owner-record file or the pending quarantine record and
    # returns `(st_dev, st_ino, st_mtime_ns)` or None; it spawns nothing and
    # executes no SQL. Changed (`~`): `_cctally_store_access._admit`, which
    # now remembers whether any attempt met a holder (`BlockingIOError`) and,
    # for stats, sets `maintenance_source`/`maintenance_identity` attributes
    # on the same `StoreUnavailable(reason="maintenance")` it already raised
    # (retry, deadline and OSError handling unchanged); and
    # `_cctally_store_access._precheck`, which evaluates `marker.exists()`
    # once into `marker_present` (the same predicate) and, for stats, sets
    # the same two attributes from the marker's owner-record file (via the
    # already-reachable `_owner_record_file`, an `lstat`) or the pending
    # record before raising the same refusal. Nothing was removed. The
    # attributes are Python state on an exception that never reaches SQL and
    # run nothing against stats.db or inside this rebuild's statement, so its
    # SQL, table selection, keys, predicate, ordering, selected columns,
    # parameters, execution condition and read-only effect stand, and the
    # contract and its MAINT inert rule stay valid.
    # Reviewed re-pin (Claude Opus 5.6 / Sonnet 5.6 pricing sync 2026-12-21,
    # base 3d98c9799; a843baf7425e29d5 -> cd2bbd901b5a8da0). Changed: only
    # three data bindings, `_lib_pricing.CLAUDE_MODEL_PRICING` (two flat cards
    # added), `_lib_pricing.CLAUDE_FAST_MULTIPLIER_OVERRIDES` (Opus 5.6 at
    # 2.0) and `_lib_pricing.PRICING_SNAPSHOT_DATE` (2026-12-12 -> 2026-12-21,
    # forward only, as the ordered-write rule requires); nothing added or
    # removed, no function in `_lib_pricing.py` changed, and
    # `_cctally_journal.py` is not in the diff. The tables feed cost values
    # the fold computes and the date takes part in write authorization, so the
    # SQL, table selection, keys, predicate, ordering, selected columns,
    # parameters, execution condition and read-only effect stand, and the
    # contract and its MAINT inert rule stay valid.
    # Reviewed re-pin (#973 FR1 merge of main 51f120fb4; ea0f0449183f2bba and
    # a843baf7425e29d5 -> e346e8d525932b9f). Against the branch parent the
    # delta is exactly #1053's reviewed change above (`+`
    # `_cctally_store_access._evidence_identity`, `~` `_admit` and
    # `_precheck`); against main it is exactly #973 A2-2/A2-3's reviewed
    # producer-body change (`~ producer`). The two touch disjoint code, and
    # nothing else was added, changed or removed by the merge, so this
    # site's SQL, table selection, keys, predicate, ordering, selected
    # columns, parameters, execution condition and read-only effect stand,
    # and the contract and its MAINT inert rule stay valid.
    # Reviewed re-pin (5.6 pricing-sync merge of main cbb3861f7;
    # cd2bbd901b5a8da0 and e346e8d525932b9f -> f1468e9583b78cb9). Against
    # the branch parent the delta at this site is exactly #973's reviewed
    # producer-body change (`~ producer`); against main it is exactly the
    # three pricing data bindings reviewed above. The two touch disjoint
    # code, and nothing else was added, changed or removed at this site by
    # the merge, so its SQL, table selection, keys, predicate, ordering,
    # selected columns, parameters, execution condition and read-only effect
    # stand, and the contract and its MAINT inert rule stay valid.
    # Reviewed re-pin (#1199 T1, base 69dfbc7eb; f1468e9583b78cb9 ->
    # cf00baf065ceb18f). The closure reaches the query-session admission,
    # which now lets a dashboard build or request read stats.db beside a live
    # writer. Added (`+`): `_cctally_core.StatsReadInterrupted` (the signal a
    # refused build read raises) and, in `_cctally_store_access`, the scope
    # variable `_BESIDE_WRITER` with its reader `_beside_writer`, the retry
    # helpers `_admit_beside_writer_once_more`, `_admit_within_allowance`,
    # `_ends_the_build`, `_tighter_limit_s` and `_writer_contention`, and
    # `_admit_once` (one admission with its binding retry, moved out of
    # `_build_admitted` unchanged). Changed (`~`): `_build_admitted` (repeats
    # a contended admission inside a scope), `_stats_journal_cleared` (no
    # existence wait inside one), `_busy_timeout_seconds` (clipped by a
    # build's allowance), `_precheck` and `_build_session` (mark an unread
    # header and a hot journal on the refusal) and
    # `_cctally_core.StoreUnavailable` (`rollback_required`). Nothing was
    # removed. All of it decides when an admission waits and what a refusal
    # carries, on `mode=ro` connections opened under the unchanged
    # authorizer; no scope is open around a rebuild, whose reads therefore
    # admit as before, and no statement changed, so this site's SQL, table
    # selection, keys, predicate, ordering, selected columns, parameters,
    # execution condition and read-only effect stand, and the contract and
    # its MAINT inert rule stay valid.
    # Reviewed re-pin (#1199 T3; cf00baf065ceb18f -> c6bc36f1c7fb5e33). Added:
    # `_cctally_db.StatsDbBusyError`. Changed: the helper `open_db`, which
    # raises it for a locked store where it reported corruption, as reviewed
    # at its own three sites. Nothing was removed and no statement changed, so
    # the contract and its MAINT inert rule stay valid.
    # Reviewed re-pin (#1199 T5; c6bc36f1c7fb5e33 -> 956ae91dee2648f1).
    # Changed: only the helper `open_db`, as reviewed at its own three sites;
    # the contract and its MAINT inert rule stay valid.
    # Reviewed re-pin (#1199 review; 956ae91dee2648f1 -> 8b6cb3a195323cdf).
    # Changed: only `_cctally_store_access._build_session`, which names the
    # attached store, not the primary, on the refusal of a lock met on that
    # store, and which reads one row of stats.db's `sqlite_master` before its
    # first ATTACH, so that a stats.db lock is met there and not inside the
    # ATTACH. Both concern a query session's open; this site's SQL, table
    # selection, keys, predicate, ordering, selected columns, parameters,
    # execution condition and read-only effect stand, and the contract and
    # its MAINT inert rule stay valid.
    # Reviewed re-pin (#930, base 12c0c722f; 8b6cb3a195323cdf ->
    # 8834c823fc8082f4). Every changed dependency is in `_lib_pricing.py`,
    # which holds no SQL. Changed data: `CLAUDE_MODEL_PRICING` (four Sonnet
    # 4/4.5 cards gain the 200,000 whole-request marker; no rate moves) and
    # `PRICING_SNAPSHOT_DATE` (2026-12-21 -> 2026-12-22, forward only, as the
    # ordered-write rule requires). Changed functions: the declaration check
    # and selector (`_is_whole_request_card`,
    # `_unrecognised_whole_request_fields`,
    # `claude_whole_request_declaration_problems`,
    # `_select_claude_request_card`) accept two tiers instead of one, and
    # `_calculate_entry_cost` and `_cache_create_cost` price every class at the
    # selected card instead of splitting it at 200,000
    # (`_whole_request_cache_create_cost`: docstring only). Added: the tier
    # map, its field sets and its direct-form threshold
    # (`CLAUDE_WHOLE_REQUEST_TIERS`, `CLAUDE_FLAT_CARD_FIELDS`,
    # `_CLAUDE_BASE_RATE_FIELDS`, `_CLAUDE_PREMIUM_RATE_FIELDS`,
    # `_CLAUDE_TIER_FIELD_MARK`, `_CLAUDE_DIRECT_BASE_CREATION_THRESHOLD`) and
    # three pure helpers of the declaration check
    # (`_whole_request_marker_tier`, `_declared_whole_request_tier`,
    # `_mixed_whole_request_fields`). Removed: the single-tier constants they
    # replace. All of it computes a cost value from token counts the fold has
    # already read, and the date takes part in write authorization, so the
    # SQL, table selection, keys, predicate, ordering, selected columns,
    # parameters, execution condition and read-only effect stand, and the
    # contract and its MAINT inert rule stay valid.
    # Reviewed re-pin (#1207, base 9056df996; ee7158f44b4bc1d7 ->
    # a847a28c2b28bc2c). Changed: only `_cctally_cache.open_cache_db`, which
    # reads cache.db's large upgrade b-trees before it takes its flocks when
    # that store is behind. It reads no stats.db table, writes nothing and
    # returns the same connection to the same upgraded store, so this site's
    # SQL, table selection, keys, predicate, ordering, selected columns,
    # parameters, execution condition and read-only effect stand, and the
    # contract and its MAINT inert rule stay valid.
    # Reviewed re-pin (2026-12-26 pricing sync, base 66c036013). Only
    # CODEX_MODEL_PRICING (costs computed from retained tokens) and
    # PRICING_SNAPSHOT_DATE (rollup write authorization) changed. This
    # stats read has the same SQL, table, keys, predicates, ordering,
    # columns, parameters and execution conditions. Its read-only effect
    # and MAINT rule still hold.
    # Reviewed re-pin (#1101, base b0a8946a7). Added: _darwin_pidinfo loads
    # libproc, _darwin_process_token reads a fresh kernel start time, and
    # _repair_owner_start reuses a verified ps match in _VERIFIED_REPAIR_STARTS
    # only for the same record, pid, claim, start and kernel token. Changed:
    # _repair_marker_is_live uses that lookup for the start comparison.
    # _cache_open_guarded raises the new _LiveCacheRepair DatabaseError
    # subclass at the same two live-marker refusals. Nothing was removed.
    # Neither process identity nor the refusal type supplies SQL. Rebuild
    # validation still reads COUNT(*) for each _REBUILD_COUNT_TABLES entry
    # after the fold commits, without keys, predicates, ordering, parameters
    # or writes. The read remains maintenance-only (MAINT).
    # Reviewed re-pin (#1215, base 495b115879c2cb36cd3308d4f043f0dc120c36ad).
    # Only _cctally_cache.open_cache_db changed in this closure. It withdraws
    # a stale 060 stamp before cache schema repair so the dispatcher retries
    # tier certification. Stats validation still reads COUNT(*) for each
    # _REBUILD_COUNT_TABLES entry after the fold commits, without keys,
    # predicates, ordering, parameters or writes. MAINT remains valid.
    # Reviewed re-pin (#1215, base bdf22a7a3d3c93886738db64ecd3d4fa5019bc6a).
    # Only _cctally_store_access.QuerySession changed in this closure. Its
    # cache_upgrade field holds dashboard progress. Rebuild validation still
    # reads COUNT(*) for each _REBUILD_COUNT_TABLES entry after the fold
    # commits, without keys, predicates, ordering, parameters or writes.
    # The read remains maintenance-only (MAINT).
    # Reviewed re-pin (#1244, base 7093a1fa44ba44347316bfa2cd1947ee40f61437).
    # _TAIL_RECOVERY disables segment elision in _rebuild_stats_index_locked,
    # adds quota reconciliation and its lock timings, and requires a prefix
    # check before publication. The producer also stores the frontier before
    # its admission witness. After a committed fold, validation still reads
    # COUNT(*) for every _REBUILD_COUNT_TABLES entry without keys, predicates,
    # ordering, parameters or writes. This remains maintenance only (MAINT).
    AccessContract(
        function='_cctally_journal:_rebuild_stats_index_locked',
        sql_fingerprint='dynamic:_cctally_journal:_rebuild_stats_index_locked#1',
        sql_shape='sha256:73d62d756a644d84',
        table='dynamic',
        keys=(),
        predicate='dynamic SQL',
        ordering='',
        selected=(),
        effects='read',
        classes=('cross-period',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_core:open_db',
        sql_fingerprint='CREATE TABLE IF NOT EXISTS journal_derivation_frontier (id INTEGER PRIMARY KEY CHECK (id = 1), segment TEXT NOT NULL, offset INTEGER NOT NULL, output_segment TEXT, output_offset INTEGER)',
        table='journal_derivation_frontier',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_core:open_db',
        sql_fingerprint='CREATE TABLE IF NOT EXISTS journal_excluded_event_revisions (event_id TEXT PRIMARY KEY, max_rev INTEGER NOT NULL)',
        table='journal_excluded_event_revisions',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    # Prefix validation before ingest or rebuild distinguishes an older or
    # malformed frontier from a witnessed absence. This singleton probe
    # supplies no reading to a detector (#1244).
    AccessContract(
        function='_cctally_journal:_bound_tail',
        sql_fingerprint='SELECT 1 FROM journal_derivation_frontier WHERE id = 1',
        table='journal_derivation_frontier',
        keys=('id',),
        predicate='id = 1',
        ordering='',
        selected=('1',),
        effects='read',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_journal:_read_derivation_state',
        sql_fingerprint='SELECT segment, offset, output_segment, output_offset, proof_generation FROM journal_derivation_frontier WHERE id = 1',
        table='journal_derivation_frontier',
        keys=('id',),
        predicate='id = 1',
        ordering='',
        selected=('segment', 'offset', 'output_segment', 'output_offset', 'proof_generation'),
        effects='read',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_journal:_record_excluded_revisions',
        sql_fingerprint='INSERT INTO journal_excluded_event_revisions (event_id, max_rev) VALUES (?, ?) ON CONFLICT(event_id) DO UPDATE SET max_rev = MAX(max_rev, excluded.max_rev)',
        table='journal_excluded_event_revisions',
        keys=('event_id',),
        predicate='event_id = ?',
        ordering='',
        selected=(),
        effects='upsert',
        classes=('period-keyed',),
        inert_rule=JOURNAL,
    ),
    AccessContract(
        function='_cctally_journal:_write_derivation_frontier',
        sql_fingerprint='DELETE FROM journal_derivation_frontier',
        table='journal_derivation_frontier',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='delete',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_journal:_write_derivation_frontier',
        sql_fingerprint='INSERT INTO journal_derivation_frontier (id, segment, offset, output_segment, output_offset, proof_generation) VALUES (1, ?, ?, ?, ?, ?)',
        table='journal_derivation_frontier',
        keys=('id',),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_journal:physical_excluded_revision',
        sql_fingerprint='SELECT max_rev FROM journal_excluded_event_revisions WHERE event_id = ?',
        table='journal_excluded_event_revisions',
        keys=('event_id',),
        predicate='event_id = ?',
        ordering='',
        selected=('max_rev',),
        effects='read',
        classes=('period-keyed',),
        inert_rule=JOURNAL,
    ),
    # Reviewed re-pin (#1003 D1, base bfc595fe9), for _joined_entries #1.
    # Changed: only the producer. The row-to-entry construction moved
    # unchanged into `_joined_entry_from_row`, which `BlockTotalsEngine`
    # shares so an engine entry equals a fresh query's field for field. The
    # SQL text, its cache.db `session_entries`/`session_files` tables,
    # predicate, ordering, selected columns, parameters and read-only effect
    # are unchanged, and it never reads stats.db, so the contract and its
    # MAINT inert rule stand.
    AccessContract(
        function='_cctally_rederive:_joined_entries',
        sql_fingerprint='dynamic:_cctally_rederive:_joined_entries#1',
        sql_shape='sha256:38883e63cfe6f19c',
        table='dynamic',
        keys=(),
        predicate='dynamic SQL over cache.db session entries only (the scratch derivation cost read), with request identities and an optional account filter (#876); never stats.db',
        ordering='',
        selected=(),
        effects='read',
        classes=('range-keyed',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_journal:_record_new_effective_event',
        sql_fingerprint='DELETE FROM journal_effective_events WHERE event_id = ?',
        table='journal_effective_events',
        keys=('event_id',),
        predicate='event_id = ?',
        ordering='',
        selected=(),
        effects='delete',
        classes=('period-keyed',),
        inert_rule=JOURNAL,
    ),
    # #943 T3 (spec 4.7): the post-credit floor is now bound from
    # `resolve_five_hour_axis_floor` (the exact companion boundary, else the
    # floored slot) instead of an inline COALESCE over the latest
    # `five_hour_reset_events` row, so the subquery and its ordering left
    # the statement. Same table, keys, `>=` band direction and read effect;
    # the older-policy fold branch now issues this identical statement and
    # is covered by the `_usage_snapshot_fold_decision` contract of the
    # same text.
    AccessContract(
        function='_cctally_journal:_rematerialize_five_hour_high_water',
        sql_fingerprint='SELECT MAX(five_hour_percent) FROM weekly_usage_snapshots WHERE five_hour_window_key = ? AND account_key = ? AND unixepoch(captured_at_utc) >= unixepoch(?)',
        table='weekly_usage_snapshots',
        keys=('five_hour_window_key', 'account_key'),
        predicate='five_hour_window_key = ? AND account_key = ? AND unixepoch(captured_at_utc) >= unixepoch(?)',
        ordering='',
        selected=('MAX(five_hour_percent)',),
        effects='read',
        classes=('period-keyed', 'range-keyed'),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_journal:_rematerialize_five_hour_high_water',
        sql_fingerprint='SELECT five_hour_window_key, account_key FROM weekly_usage_snapshots WHERE five_hour_window_key IS NOT NULL ORDER BY captured_at_utc DESC, id DESC LIMIT 1',
        table='weekly_usage_snapshots',
        keys=(),
        predicate='five_hour_window_key IS NOT NULL',
        ordering='captured_at_utc DESC, id DESC',
        selected=('five_hour_window_key', 'account_key'),
        effects='read',
        classes=('cross-period',),
        inert_rule=MAINT,
    ),
    # Reviewed re-pin (#1050 T3, base 737379aab), for
    # _replace_block_children #1. Changed: only the producer itself. It
    # builds each child set's rows first and calls
    # `_lib_stats_content_revision.child_set_unchanged` (its own contract
    # below) with the same window and account as this DELETE's predicate,
    # skipping the DELETE and the strict INSERTs when the stored set equals
    # them. The `DELETE FROM {child_table} WHERE {predicate}` over the
    # unchanged `_BLOCK_CHILDREN`, its predicate and parameter construction
    # and its effect are unchanged; it now runs only when the set differs,
    # and the rows left behind are identical either way, so the contract and
    # its JOURNAL inert rule stand.
    AccessContract(
        function='_cctally_journal:_replace_block_children',
        sql_fingerprint='dynamic:_cctally_journal:_replace_block_children#1',
        sql_shape='sha256:d8dee0c16168bf40',
        table='dynamic',
        keys=(),
        predicate='dynamic SQL',
        ordering='',
        selected=(),
        effects='read',
        classes=('cross-period',),
        inert_rule=JOURNAL,
    ),
    AccessContract(
        function='_cctally_journal:_replace_protocol_violations',
        sql_fingerprint='DELETE FROM journal_protocol_violations',
        table='journal_protocol_violations',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='delete',
        classes=('singleton',),
        inert_rule=JOURNAL,
    ),
    AccessContract(
        function='_cctally_journal:_replace_protocol_violations',
        sql_fingerprint='INSERT INTO journal_protocol_violations (fingerprint, batch_id, kind, violation_json, available_after) VALUES (?, ?, ?, ?, ?)',
        table='journal_protocol_violations',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=JOURNAL,
    ),
    AccessContract(
        function='_cctally_journal:_resolve_fold_ref',
        sql_fingerprint='SELECT 1 FROM usage_snapshot_suppressions WHERE journal_id = ?',
        table='usage_snapshot_suppressions',
        keys=('journal_id',),
        predicate='journal_id = ?',
        ordering='',
        selected=(),
        effects='read',
        classes=('cross-period',),
        inert_rule=JOURNAL,
    ),
    AccessContract(
        function='_cctally_journal:_resolve_ref',
        sql_fingerprint='dynamic:_cctally_journal:_resolve_ref#1',
        sql_shape='sha256:985085c93cb87555',
        table='dynamic',
        keys=(),
        predicate='dynamic SQL',
        ordering='',
        selected=(),
        effects='read',
        classes=('cross-period',),
        inert_rule=JOURNAL,
    ),
    AccessContract(
        function='_cctally_journal:_reverse_ref',
        sql_fingerprint='dynamic:_cctally_journal:_reverse_ref#1',
        sql_shape='sha256:4f71c4c1dd51392d',
        table='dynamic',
        keys=(),
        predicate='dynamic SQL',
        ordering='',
        selected=(),
        effects='read',
        classes=('cross-period',),
        inert_rule=JOURNAL,
    ),
    AccessContract(
        function='_cctally_journal:_scoped_query',
        sql_fingerprint='dynamic:_cctally_journal:_scoped_query#1',
        sql_shape='sha256:65fb6ece865bf93b',
        table='dynamic',
        keys=(),
        predicate='dynamic SQL',
        ordering='',
        selected=(),
        effects='read',
        classes=('cross-period',),
        inert_rule=JOURNAL,
    ),
    AccessContract(
        function='_cctally_journal:_scoped_query',
        sql_fingerprint='dynamic:_cctally_journal:_scoped_query#2',
        sql_shape='sha256:fea23067d238cbe7',
        table='dynamic',
        keys=(),
        predicate='dynamic SQL',
        ordering='',
        selected=(),
        effects='read',
        classes=('cross-period',),
        inert_rule=JOURNAL,
    ),
    AccessContract(
        function='_cctally_journal:_selector_generation_matches',
        sql_fingerprint='SELECT record_path, stamped_at_utc FROM stats_publication_stamp',
        table='stats_publication_stamp',
        keys=(),
        predicate='',
        ordering='',
        selected=('record_path', 'stamped_at_utc'),
        effects='read',
        classes=('cross-period',),
        inert_rule=JOURNAL,
    ),
    AccessContract(
        function='_cctally_journal:_first_post_floor_unchanged',
        sql_fingerprint='SELECT five_hour_percent, five_hour_window_key, five_hour_resets_at, captured_at_utc FROM weekly_usage_snapshots WHERE week_start_date = ? AND account_key = ? AND (? IS NULL OR unixepoch(captured_at_utc) < ?) ORDER BY captured_at_utc DESC, id DESC LIMIT 1',
        table='weekly_usage_snapshots',
        keys=('week_start_date', 'account_key'),
        predicate='week_start_date = ? AND account_key = ? AND (? IS NULL OR unixepoch(captured_at_utc) < ?)',
        ordering='captured_at_utc DESC, id DESC',
        selected=('five_hour_percent', 'five_hour_window_key', 'five_hour_resets_at', 'captured_at_utc'),
        effects='read',
        classes=('period-keyed', 'range-keyed'),
        inert_rule=JOURNAL,
    ),
    AccessContract(
        function='_cctally_journal:latest_post_floor_weekly_row',
        sql_fingerprint='SELECT weekly_percent, captured_at_utc FROM weekly_usage_snapshots WHERE week_start_date = ? AND account_key = ? AND weekly_observation_held = 0 AND weekly_percent IS NOT NULL AND unixepoch(week_end_at) = unixepoch(?) AND unixepoch(captured_at_utc) >= unixepoch(?) ORDER BY captured_at_utc DESC, id DESC LIMIT 1',
        table='weekly_usage_snapshots',
        keys=('week_start_date', 'account_key'),
        predicate='week_start_date = ? AND account_key = ? AND weekly_observation_held = 0 AND weekly_percent IS NOT NULL AND unixepoch(week_end_at) = unixepoch(?) AND unixepoch(captured_at_utc) >= unixepoch(?)',
        ordering='captured_at_utc DESC, id DESC',
        selected=('weekly_percent', 'captured_at_utc'),
        effects='read',
        classes=('period-keyed', 'range-keyed'),
        inert_rule=JOURNAL,
    ),
    AccessContract(
        function='_cctally_journal:_usage_snapshot_fold_decision',
        sql_fingerprint='SELECT MAX(five_hour_percent) FROM weekly_usage_snapshots WHERE five_hour_window_key = ? AND account_key = ? AND unixepoch(captured_at_utc) >= unixepoch(?) AND (? IS NULL OR unixepoch(captured_at_utc) < ?)',
        table='weekly_usage_snapshots',
        keys=('five_hour_window_key', 'account_key'),
        predicate='five_hour_window_key = ? AND account_key = ? AND unixepoch(captured_at_utc) >= unixepoch(?) AND (? IS NULL OR unixepoch(captured_at_utc) < ?)',
        ordering='',
        selected=('MAX(five_hour_percent)',),
        effects='read',
        classes=('period-keyed', 'range-keyed'),
        inert_rule=JOURNAL,
    ),
    AccessContract(
        function='_cctally_journal:_usage_snapshot_fold_decision',
        sql_fingerprint='SELECT 1 FROM five_hour_blocks WHERE five_hour_window_key = ? AND account_key = ? LIMIT 1',
        table='five_hour_blocks',
        keys=('five_hour_window_key', 'account_key'),
        predicate='five_hour_window_key = ? AND account_key = ?',
        ordering='',
        selected=('1',),
        effects='read',
        classes=('period-keyed',),
        inert_rule=JOURNAL,
    ),
    AccessContract(
        function='_cctally_journal:_usage_snapshot_fold_decision',
        sql_fingerprint='SELECT MAX(weekly_percent) FROM weekly_usage_snapshots WHERE week_start_date = ? AND account_key = ? AND weekly_observation_held = 0 AND unixepoch(captured_at_utc) >= unixepoch(?)',
        table='weekly_usage_snapshots',
        keys=('week_start_date', 'account_key'),
        predicate='week_start_date = ? AND account_key = ? AND weekly_observation_held = 0 AND unixepoch(captured_at_utc) >= unixepoch(?)',
        ordering='',
        selected=('MAX(weekly_percent)',),
        effects='read',
        classes=('period-keyed', 'range-keyed'),
        inert_rule=JOURNAL,
    ),
    AccessContract(
        function='_cctally_journal:_usage_snapshot_fold_decision',
        sql_fingerprint='SELECT weekly_percent, five_hour_percent, five_hour_window_key FROM weekly_usage_snapshots WHERE week_start_date = ? AND account_key = ? ORDER BY captured_at_utc DESC, id DESC LIMIT 1',
        table='weekly_usage_snapshots',
        keys=('week_start_date', 'account_key'),
        predicate='week_start_date = ? AND account_key = ?',
        ordering='captured_at_utc DESC, id DESC',
        selected=('weekly_percent', 'five_hour_percent', 'five_hour_window_key'),
        effects='read',
        classes=('period-keyed',),
        inert_rule=JOURNAL,
    ),
    AccessContract(
        function='_cctally_journal:_v1_rate_change_identity_exists',
        sql_fingerprint='SELECT 1 FROM journal_effective_events WHERE event_id = ?',
        table='journal_effective_events',
        keys=('event_id',),
        predicate='event_id = ?',
        ordering='',
        selected=('1',),
        effects='read',
        classes=('period-keyed',),
        inert_rule=JOURNAL,
    ),
    AccessContract(
        function='_cctally_journal:_validate_rebuilt_stats_index',
        sql_fingerprint='SELECT id, journal_id FROM weekly_usage_snapshots ORDER BY id DESC LIMIT 1',
        table='weekly_usage_snapshots',
        keys=(),
        predicate='',
        ordering='id DESC',
        selected=('id', 'journal_id'),
        effects='read',
        classes=('cross-period',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_journal:_validate_rebuilt_stats_index',
        sql_fingerprint='SELECT segment, offset, applied_segment, applied_offset FROM journal_cursor WHERE id = 1',
        table='journal_cursor',
        keys=(),
        predicate='id = 1',
        ordering='',
        selected=('segment', 'offset', 'applied_segment', 'applied_offset'),
        effects='read',
        classes=('cross-period',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_journal:_write_admission_summary',
        sql_fingerprint='INSERT OR REPLACE INTO journal_admission_summary (id, cutover_id, scanned_high_water, excluded_total, family_counts_json, first_excluded_coordinate, latest_excluded_coordinate, coordinate_digest, complete_through, boundary_json) VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
        table='journal_admission_summary',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='upsert',
        classes=('singleton',),
        inert_rule=JOURNAL,
    ),
    AccessContract(
        function='_cctally_journal:_write_cursor',
        sql_fingerprint='INSERT INTO journal_cursor (id, segment, offset, applied_segment, applied_offset) VALUES (1, ?, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET segment = excluded.segment, offset = excluded.offset, applied_segment = excluded.applied_segment, applied_offset = excluded.applied_offset',
        table='journal_cursor',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='upsert',
        classes=('singleton',),
        inert_rule=JOURNAL,
    ),
    AccessContract(
        function='_cctally_journal:_write_quota_projection_state',
        sql_fingerprint='INSERT INTO stats_quota_projection_state(id, incomplete, target_version, recovery_target_json) VALUES (1, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET incomplete = excluded.incomplete, target_version = excluded.target_version, recovery_target_json = excluded.recovery_target_json',
        table='stats_quota_projection_state',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='upsert',
        classes=('singleton',),
        inert_rule=CODEX,
    ),
    # #973 C10: a cache-skipping rebuild (`db rederive`, `db journal-repair`)
    # reads the Codex quota projection gate of the generation it replaces, so
    # it carries an outstanding flag and its target forward unchanged. Codex
    # quota projection state only, read from the index being replaced; never
    # a Claude detector input.
    AccessContract(
        function='_cctally_journal:_read_quota_projection_state_at',
        sql_fingerprint='SELECT incomplete, target_version, recovery_target_json FROM stats_quota_projection_state WHERE id = 1',
        table='stats_quota_projection_state',
        keys=(),
        predicate='id = 1',
        ordering='',
        selected=('incomplete', 'target_version', 'recovery_target_json'),
        effects='read',
        classes=('singleton',),
        inert_rule=CODEX,
    ),
    AccessContract(
        function='_cctally_journal:_write_selector_delta',
        sql_fingerprint='DELETE FROM journal_protocol_violations WHERE fingerprint = ?',
        table='journal_protocol_violations',
        keys=('fingerprint',),
        predicate='fingerprint = ?',
        ordering='',
        selected=(),
        effects='delete',
        classes=('singleton',),
        inert_rule=JOURNAL,
    ),
    AccessContract(
        function='_cctally_journal:_write_selector_delta',
        sql_fingerprint='INSERT INTO journal_selector_state (id, generation_record_path, generation_stamped_at_utc, covered_segment, covered_offset, next_sequence, selector_version, cutover_seen, cutover_account_key) VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET generation_record_path = excluded.generation_record_path, generation_stamped_at_utc = excluded.generation_stamped_at_utc, covered_segment = excluded.covered_segment, covered_offset = excluded.covered_offset, next_sequence = excluded.next_sequence, selector_version = excluded.selector_version, cutover_seen = excluded.cutover_seen, cutover_account_key = excluded.cutover_account_key',
        table='journal_selector_state',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='upsert',
        classes=('singleton',),
        inert_rule=JOURNAL,
    ),
    AccessContract(
        function='_cctally_journal:_write_selector_delta',
        sql_fingerprint='INSERT OR REPLACE INTO journal_effective_events (event_id, rev, status, content_hash, batch_id, event_json, winning_sequence, conflict_hashes_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
        table='journal_effective_events',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='upsert',
        classes=('singleton',),
        inert_rule=JOURNAL,
    ),
    AccessContract(
        function='_cctally_journal:_write_selector_delta',
        sql_fingerprint='INSERT OR REPLACE INTO journal_protocol_violations (fingerprint, batch_id, kind, violation_json, available_after) VALUES (?, ?, ?, ?, ?)',
        table='journal_protocol_violations',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='upsert',
        classes=('singleton',),
        inert_rule=JOURNAL,
    ),
    AccessContract(
        function='_cctally_journal:_write_selector_delta',
        sql_fingerprint='INSERT OR REPLACE INTO journal_selector_batch_records (batch_id, kind, key, record_digest, identity_digest, sequence, action_core_json) VALUES (?, ?, ?, ?, ?, ?, ?)',
        table='journal_selector_batch_records',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='upsert',
        classes=('singleton',),
        inert_rule=JOURNAL,
    ),
    AccessContract(
        function='_cctally_journal:_write_selector_delta',
        sql_fingerprint='INSERT OR REPLACE INTO journal_selector_batches (batch_id, status, action_count, action_set_hash, begin_segment, begin_offset, earliest_commit_segment, earliest_commit_offset) VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
        table='journal_selector_batches',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='upsert',
        classes=('singleton',),
        inert_rule=JOURNAL,
    ),
    AccessContract(
        function='_cctally_journal:_write_selector_state',
        sql_fingerprint='DELETE FROM journal_effective_events',
        table='journal_effective_events',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='delete',
        classes=('singleton',),
        inert_rule=JOURNAL,
    ),
    AccessContract(
        function='_cctally_journal:_write_selector_state',
        sql_fingerprint='DELETE FROM journal_selector_batch_records',
        table='journal_selector_batch_records',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='delete',
        classes=('singleton',),
        inert_rule=JOURNAL,
    ),
    AccessContract(
        function='_cctally_journal:_write_selector_state',
        sql_fingerprint='DELETE FROM journal_selector_batches',
        table='journal_selector_batches',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='delete',
        classes=('singleton',),
        inert_rule=JOURNAL,
    ),
    AccessContract(
        function='_cctally_journal:_write_selector_state',
        sql_fingerprint='DELETE FROM journal_selector_state',
        table='journal_selector_state',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='delete',
        classes=('singleton',),
        inert_rule=JOURNAL,
    ),
    AccessContract(
        function='_cctally_journal:_write_selector_state',
        sql_fingerprint='INSERT INTO journal_effective_events (event_id, rev, status, content_hash, batch_id, event_json, winning_sequence, conflict_hashes_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
        table='journal_effective_events',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=JOURNAL,
    ),
    AccessContract(
        function='_cctally_journal:_write_selector_state',
        sql_fingerprint='INSERT INTO journal_selector_batch_records (batch_id, kind, key, record_digest, identity_digest, sequence, action_core_json) VALUES (?, ?, ?, ?, ?, ?, ?)',
        table='journal_selector_batch_records',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=JOURNAL,
    ),
    AccessContract(
        function='_cctally_journal:_write_selector_state',
        sql_fingerprint='INSERT INTO journal_selector_batches (batch_id, status, action_count, action_set_hash, begin_segment, begin_offset, earliest_commit_segment, earliest_commit_offset) VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
        table='journal_selector_batches',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=JOURNAL,
    ),
    AccessContract(
        function='_cctally_journal:_write_selector_state',
        sql_fingerprint='INSERT INTO journal_selector_state (id, generation_record_path, generation_stamped_at_utc, covered_segment, covered_offset, next_sequence, selector_version, cutover_seen, cutover_account_key) VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?)',
        table='journal_selector_state',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=JOURNAL,
    ),
    # Reviewed re-pin (#956 T4, base 6528383a7), for emit_model_a #1. Changed:
    # the producer `emit_model_a` itself and one binding it now reads,
    # `_FIVE_HOUR_DIRTYING_KINDS`. The function gained two calls to
    # `five_hour_windows_touched_by_evt` (an exact `journal_id` read,
    # registered as its own JOURNAL contract) and one in-memory update of
    # `ctx.five_hour_dirty_windows`; the dynamic `SELECT id FROM {table} WHERE
    # journal_id = ?` this pin covers is unchanged: same table selection,
    # key, predicate, selected column, execution condition and effect, so
    # the contract and its inert rule stand.
    # Reviewed re-pin (#956 T5, base af10118c7), for emit_model_a #1. Changed:
    # only the binding `_FIVE_HOUR_DIRTYING_KINDS`, which gains
    # `five_hour_block_open`, so an applied opening marks its own window and its
    # account's open blocks dirty (the in-memory dirty set;
    # `five_hour_windows_touched_by_evt`'s new account-scoped read is registered
    # as its own BLOCKS contract). The dynamic `SELECT id FROM {table} WHERE
    # journal_id = ?` this pin covers is unchanged. No SQL, table selection,
    # predicate, ordering, selected column, execution condition or effect of
    # this site changed, so the contract and its inert rule stand.
    AccessContract(
        function='_cctally_journal:emit_model_a',
        sql_fingerprint='dynamic:_cctally_journal:emit_model_a#1',
        sql_shape='sha256:144ccdaf67cc34bb',
        table='dynamic',
        keys=(),
        predicate='dynamic SQL',
        ordering='',
        selected=(),
        effects='read',
        classes=('cross-period',),
        inert_rule=JOURNAL,
    ),
    AccessContract(
        function='_cctally_journal:freeze_five_hour_block_close',
        sql_fingerprint='SELECT * FROM five_hour_blocks WHERE id = ?',
        table='five_hour_blocks',
        keys=('id',),
        predicate='id = ?',
        ordering='',
        selected=('*',),
        effects='read',
        classes=('period-keyed',),
        inert_rule=JOURNAL,
    ),
    # Reviewed re-pin (#943 T3, base c5419d209), for
    # latch_crossing_was_retired #1. Changed: only bindings this site reads —
    # `_HARVEST_SPECS`, which gains the `five_hour_credit_boundary` spec
    # (table `five_hour_credit_boundaries`, prefix `fhcb`, order 29). No SQL,
    # table selection, predicate, ordering, selected column, execution
    # condition or effect of this site changed, so the contract and its inert
    # rule stand.
    # Reviewed re-pin (#956 T5, base af10118c7), for latch_crossing_was_retired
    # #1. Changed: only the `_HARVEST_SPECS` binding, which gains the
    # `five_hour_block_open` spec (prefix `fhbo`); the site looks up the latch's
    # own family spec, which is unchanged. No SQL, table selection, predicate,
    # ordering, selected column, execution condition or effect of this site
    # changed, so the contract and its inert rule stand.
    AccessContract(
        function='_cctally_journal:latch_crossing_was_retired',
        sql_fingerprint='dynamic:_cctally_journal:latch_crossing_was_retired#1',
        sql_shape='sha256:36fef39af242870b',
        table='dynamic',
        keys=(),
        predicate='dynamic SQL',
        ordering='',
        selected=(),
        effects='read',
        classes=('cross-period',),
        inert_rule=JOURNAL,
    ),
    AccessContract(
        function='_cctally_journal:read_publication_stamp',
        sql_fingerprint='SELECT record_path FROM stats_publication_stamp',
        table='stats_publication_stamp',
        keys=(),
        predicate='',
        ordering='',
        selected=('record_path',),
        effects='read',
        classes=('cross-period',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_journal:record_meter_rate_change',
        sql_fingerprint='SELECT provider, account_key, effective_from, previous_units_per_point, new_units_per_point, severity, withholding_status, detector_input_causes, composition_provenance, baseline_withheld_days FROM meter_rate_change_events WHERE provider = ? AND account_key = ? AND effective_from = ? LIMIT 1',
        table='meter_rate_change_events',
        keys=('provider', 'account_key', 'effective_from'),
        predicate='provider = ? AND account_key = ? AND effective_from = ?',
        ordering='',
        selected=('provider', 'account_key', 'effective_from', 'previous_units_per_point', 'new_units_per_point', 'severity', 'withholding_status', 'detector_input_causes', 'composition_provenance', 'baseline_withheld_days'),
        effects='read',
        classes=('cross-period',),
        inert_rule=JOURNAL,
    ),
    # #1015 T7: the supersession emitter's presence check returns early
    # when the explicit row for this natural key already exists.
    AccessContract(
        function='_cctally_journal:record_meter_rate_change_supersession',
        sql_fingerprint='SELECT 1 FROM meter_rate_change_supersessions WHERE provider = ? AND account_key = ? AND effective_from = ?',
        table='meter_rate_change_supersessions',
        keys=('provider', 'account_key', 'effective_from'),
        predicate='provider = ? AND account_key = ? AND effective_from = ?',
        ordering='',
        selected=('1',),
        effects='read',
        classes=('singleton',),
        inert_rule=LINEAGE,
    ),
    AccessContract(
        function='_cctally_journal:stats_index_matches_journal_prefix',
        sql_fingerprint='SELECT event_id, rev, status, content_hash, batch_id, event_json FROM journal_effective_events ORDER BY event_id',
        table='journal_effective_events',
        keys=(),
        predicate='',
        ordering='event_id',
        selected=('event_id', 'rev', 'status', 'content_hash', 'batch_id', 'event_json'),
        effects='read',
        classes=('cross-period',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_journal:stats_index_matches_journal_prefix',
        sql_fingerprint='SELECT violation_json FROM journal_protocol_violations ORDER BY batch_id, kind, fingerprint',
        table='journal_protocol_violations',
        keys=(),
        predicate='',
        ordering='batch_id, kind, fingerprint',
        selected=('violation_json',),
        effects='read',
        classes=('cross-period',),
        inert_rule=MAINT,
    ),
    # Reviewed re-pin (#997 T-C1 and the revision-10 fix round, base
    # 9282d8b73): the producer builds its prefix hasher through
    # `_new_prefix_hasher` and passes each segment's size to `begin_segment`
    # (the streamed accumulator, D12). The hasher executes no SQL; the SQL
    # text, its execution condition and its read-only effect are unchanged,
    # so the contract and its MAINT inert rule stand.
    # Reviewed re-pin (#1019/#1014 Task A, base 5b15db929), for #1 and #2.
    # Changed: `STATS_INDEX_EPOCH`, `PROTOCOL_RESOLUTION_KINDS` (+v4),
    # `_validate_protocol_resolution` accepting `wpx` in its key set and
    # identity core, `strip_stamp` stripping `wpx` (new `_WPX`,
    # SUCCESSOR_REVISION_KEY and _STAMP_KEYS bindings) and the path
    # assignments. The prefix-match reads, their tables, predicates and
    # read-only effect are unchanged, so the contracts stand.
    # Reviewed re-pin (#943 T3, base c5419d209), for
    # stats_index_matches_journal_prefix #1. Changed: only bindings this site
    # reads — `STATS_INDEX_EPOCH` 1020 -> 1021 (spec 4.7). No SQL, table
    # selection, predicate, ordering, selected column, execution condition or
    # effect of this site changed, so the contract and its inert rule stand.
    # Reviewed re-pin (#956 T5, base af10118c7), for
    # stats_index_matches_journal_prefix #1. Changed: only the `_EVT_SPECS`
    # binding, whose new `five_hour_block_open` spec carries the applier
    # `_apply_five_hour_block_open`; the closure follows it into
    # `_apply_generic_evt` and its helpers (`_insert_or_ignore`,
    # `_resolve_fold_ref`, `_resolve_ref`, `_derived_fk_value`,
    # `_report_unresolved_fold_reference`, `_SUPPRESSIBLE_FOLD_REFS`,
    # `JournalError`, `UnresolvedFoldReference`), `_block_opening_row` and
    # `_materialize_opened_block`. The site reads the family tables the specs
    # name, and the new family's table is read by the same statement shape as
    # every other. No SQL, table selection, predicate, ordering, selected
    # column, execution condition or effect of this site changed, so the
    # contract and its inert rule stand.
    # Reviewed re-pin (#1015 T3, base 16b055cae), for stats_index_matches_journal_prefix #1. Changed: only
    # the binding `STATS_INDEX_EPOCH` 1021 -> 1022 (spec 5.1). No SQL, table
    # selection, predicate, ordering, selected column, execution condition or
    # effect of this site changed, so the contract and its inert rule stand.
    # Reviewed re-pin (#1015 T7, base 7455ca434), for stats_index_matches_journal_prefix #1. Changed: only the
    # fold machinery this site reaches through bindings: `_EVT_SPECS` gained
    # the table-less `meter_rate_change_supersession` spec (order 46), whose
    # applier `_apply_meter_rate_change_supersession` calls
    # `_insert_meter_rate_change_supersession` (a literal INSERT OR IGNORE,
    # registered as its own contract) and reads `MRC_SUPERSESSION_REASON`
    # and `_canonical_json_or_none`; `_MeterRateChangeRow` gained the
    # nullable `fit_lineage` field, which `_meter_rate_change_row` fills
    # through `_canonical_json_or_none` and
    # `_backfill_meter_rate_change_evidence` COALESCEs (its literal UPDATE is
    # reviewed beside its own contract). The site skips a table-less spec
    # (`spec.table is None`) and reads the family tables the other specs
    # name with the same statement shape. No SQL, table selection,
    # predicate, ordering, selected column, execution condition or effect of
    # this site changed, so the contract and its inert rule stand.
    # Reviewed re-pin (#1018 twin T1, base d94a83792), for stats_index_matches_journal_prefix #1. Changed:
    # only the binding `STATS_INDEX_EPOCH` 1023 -> 1024 (spec 5.1). No SQL,
    # table selection, predicate, ordering, selected column, execution
    # condition or effect of this site changed, so the contract and its
    # inert rule stand.
    # Reviewed re-pin (#1144 S1 I4, base 66416ea4c), for
    # _cctally_journal:stats_index_matches_journal_prefix#1. Changed: only the
    # producer `_cctally_core._init_paths_from_env`, which now also assigns
    # `CACHE_LOCK_ANTIGRAVITY_PATH` (I3, spec §6.7); every path it already
    # assigned (`APP_DIR`, `DB_PATH`, `LOG_DIR`, ...) is computed exactly as
    # before, so only the assigning function's body changed. No SQL, table
    # selection, key, predicate, ordering, selected column, parameter
    # construction, execution condition or write effect of this site changed, so
    # its contract and inert rule stand.
    # Reviewed re-pin (#1145 S2 T2, base 17459c721), for _cctally_journal:stats_index_matches_journal_prefix#1.
    # Changed: the binding `STATS_INDEX_EPOCH` 1024 -> 1025 (spec 6.6) and the producer
    # itself, which now also excludes a contradictory record
    # (`_is_effective_input`), collects each admitted receipt's id and refuses
    # an index whose Antigravity frames or readings differ
    # (`_antigravity_frames_match`, its statements registered as MAINT
    # contracts). This site's SQL, table selection, predicate, ordering,
    # selected columns, execution condition and read effect are unchanged, so
    # the contract and its MAINT inert rule stand.
    # Reviewed re-pin (#1145 S2 amendment A1, base 2fc0581d6), for _cctally_journal:stats_index_matches_journal_prefix#1.
    # Changed: only the producer `stats_index_matches_journal_prefix`, whose
    # Antigravity check now queues each admitted receipt's expected frame
    # and readings into file-backed TEMP relations (`_ag_expected_offer`)
    # instead of a receipt-ID set, and compares them and an SQL re-derivation
    # of the derived summaries with the index both ways
    # (`_ag_expected_matches`, whose statements are their own MAINT
    # contracts). This site's SQL, table selection, predicate, ordering,
    # selected columns, parameter construction, execution condition and
    # effect are unchanged, so the contract and its MAINT inert rule stand.
    AccessContract(
        function='_cctally_journal:stats_index_matches_journal_prefix',
        sql_fingerprint='dynamic:_cctally_journal:stats_index_matches_journal_prefix#1',
        # #1145 S2 T9 reviewed re-pin (base 511d11dd0): the only changed
        # dependency is the computed-by `_apply_quota_threshold_event`, which now
        # inserts an `antigravity`-sourced terminal event with the same `INSERT OR
        # IGNORE` statement and returns before the Codex conflict handling (the
        # first committed decision of a natural key stands, spec 6.12). A Codex or
        # legacy event takes exactly the previous path. This site's SQL, table
        # selection, predicate, ordering, selected columns, execution condition and
        # effect are unchanged, so the contract and its inert rule stand.
        # Reviewed re-pin (#973 T2, base 15c040680): the only changed
        # dependency is the binding `_lib_cache_coverage.INTERPRETATION_VERSION`
        # 1 -> 2 (C16: quota rows are now placement's counted readings). This
        # site's SQL, table selection, predicate, ordering, selected columns,
        # execution condition and effect are unchanged, so the contract and
        # its inert rule stand.
        # Reviewed re-pin (#1244, base 7093a1fa44ba44347316bfa2cd1947ee40f61437).
        # With _PROVING_PREFIX set, _iter_range_with_segments rejects a
        # missing pinned segment, _iter_segment_lines rejects early EOF and
        # _safe_pinned_high_water propagates missing, shortened or unreadable
        # extents. _complete_line_offset detects short reads and in that mode
        # uses _TAIL_WINDOW to reject a missing complete line boundary.
        # These checks concern journal bytes. For each active evt with a
        # table-backed spec, validation still reads only id from spec.table
        # where journal_id = ?, binding record["id"] alone, without ordering
        # or writes. The read remains maintenance only (MAINT).
        sql_shape='sha256:22b56971f45f7621',
        table='dynamic',
        keys=(),
        predicate='dynamic SQL',
        ordering='',
        selected=(),
        effects='read',
        classes=('cross-period',),
        inert_rule=MAINT,
    ),
    # Same reviewed re-pin as #1 (#997 D12).
    # Reviewed re-pin (#956 T5, base af10118c7), for
    # stats_index_matches_journal_prefix #2. Changed: only the `_EVT_SPECS`
    # binding, whose new `five_hour_block_open` spec carries the applier
    # `_apply_five_hour_block_open`; the closure follows it into
    # `_apply_generic_evt` and its helpers (`_insert_or_ignore`,
    # `_resolve_fold_ref`, `_resolve_ref`, `_derived_fk_value`,
    # `_report_unresolved_fold_reference`, `_SUPPRESSIBLE_FOLD_REFS`,
    # `JournalError`, `UnresolvedFoldReference`), `_block_opening_row` and
    # `_materialize_opened_block`. The site reads the family tables the specs
    # name, and the new family's table is read by the same statement shape as
    # every other. No SQL, table selection, predicate, ordering, selected
    # column, execution condition or effect of this site changed, so the
    # contract and its inert rule stand.
    # Reviewed re-pin (#1015 T7, base 7455ca434), for stats_index_matches_journal_prefix #2. Changed: only the
    # fold machinery this site reaches through bindings: `_EVT_SPECS` gained
    # the table-less `meter_rate_change_supersession` spec (order 46), whose
    # applier `_apply_meter_rate_change_supersession` calls
    # `_insert_meter_rate_change_supersession` (a literal INSERT OR IGNORE,
    # registered as its own contract) and reads `MRC_SUPERSESSION_REASON`
    # and `_canonical_json_or_none`; `_MeterRateChangeRow` gained the
    # nullable `fit_lineage` field, which `_meter_rate_change_row` fills
    # through `_canonical_json_or_none` and
    # `_backfill_meter_rate_change_evidence` COALESCEs (its literal UPDATE is
    # reviewed beside its own contract). The site skips a table-less spec
    # (`spec.table is None`) and reads the family tables the other specs
    # name with the same statement shape. No SQL, table selection,
    # predicate, ordering, selected column, execution condition or effect of
    # this site changed, so the contract and its inert rule stand.
    # Reviewed re-pin (#1144 S1 I4, base 66416ea4c), for
    # _cctally_journal:stats_index_matches_journal_prefix#2. Changed: only the
    # producer `_cctally_core._init_paths_from_env`, which now also assigns
    # `CACHE_LOCK_ANTIGRAVITY_PATH` (I3, spec §6.7); every path it already
    # assigned (`APP_DIR`, `DB_PATH`, `LOG_DIR`, ...) is computed exactly as
    # before, so only the assigning function's body changed. No SQL, table
    # selection, key, predicate, ordering, selected column, parameter
    # construction, execution condition or write effect of this site changed, so
    # its contract and inert rule stand.
    # Reviewed re-pin (#1145 S2 T2, base 17459c721), for _cctally_journal:stats_index_matches_journal_prefix#2.
    # Changed: only the producer itself, as for #1 (the
    # contradictory-record exclusion and the Antigravity frame check). This
    # site's SQL, table selection, predicate, ordering, selected columns,
    # execution condition and read effect are unchanged, so the contract and
    # its MAINT inert rule stand.
    # Reviewed re-pin (#1145 S2 amendment A1, base 2fc0581d6), for _cctally_journal:stats_index_matches_journal_prefix#2.
    # Changed: only the producer `stats_index_matches_journal_prefix`, whose
    # Antigravity check now queues each admitted receipt's expected frame
    # and readings into file-backed TEMP relations (`_ag_expected_offer`)
    # instead of a receipt-ID set, and compares them and an SQL re-derivation
    # of the derived summaries with the index both ways
    # (`_ag_expected_matches`, whose statements are their own MAINT
    # contracts). This site's SQL, table selection, predicate, ordering,
    # selected columns, parameter construction, execution condition and
    # effect are unchanged, so the contract and its MAINT inert rule stand.
    AccessContract(
        function='_cctally_journal:stats_index_matches_journal_prefix',
        sql_fingerprint='dynamic:_cctally_journal:stats_index_matches_journal_prefix#2',
        # #1145 S2 T9 reviewed re-pin (base 511d11dd0): the only changed
        # dependency is the computed-by `_apply_quota_threshold_event`, which now
        # inserts an `antigravity`-sourced terminal event with the same `INSERT OR
        # IGNORE` statement and returns before the Codex conflict handling (the
        # first committed decision of a natural key stands, spec 6.12). A Codex or
        # legacy event takes exactly the previous path. This site's SQL, table
        # selection, predicate, ordering, selected columns, execution condition and
        # effect are unchanged, so the contract and its inert rule stand.
        sql_shape='sha256:f00cb088397dd4ba',
        table='dynamic',
        keys=(),
        predicate='dynamic SQL',
        ordering='',
        selected=(),
        effects='read',
        classes=('cross-period',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_milestones:_budget_crossings',
        sql_fingerprint='UPDATE budget_milestones SET alerted_at = ? WHERE vendor = ? AND account_key = ? AND period_start_at = ? AND period = ? AND threshold = ? AND alerted_at IS NULL',
        table='budget_milestones',
        keys=('vendor', 'account_key', 'period_start_at', 'period', 'threshold'),
        predicate='vendor = ? AND account_key = ? AND period_start_at = ? AND period = ? AND threshold = ? AND alerted_at IS NULL',
        ordering='',
        selected=(),
        effects='write',
        classes=('period-keyed',),
        inert_rule=Q7,
    ),
    AccessContract(
        function='_cctally_milestones:_projected_levels_already_latched',
        sql_fingerprint='SELECT threshold FROM projected_milestones WHERE week_start_at = ? AND (period = ? OR period IS NULL) AND metric = ?',
        table='projected_milestones',
        keys=('week_start_at', 'period', 'metric'),
        predicate='week_start_at = ? AND (period = ? OR period IS NULL) AND metric = ?',
        ordering='',
        selected=('threshold',),
        effects='read',
        classes=('period-keyed',),
        inert_rule=Q7,
    ),
    AccessContract(
        function='_cctally_milestones:get_max_milestone_for_week',
        sql_fingerprint='SELECT MAX(percent_threshold) AS max_pct FROM percent_milestones WHERE week_start_date = ? AND reset_event_id = ? AND account_key = ?',
        table='percent_milestones',
        keys=('week_start_date', 'reset_event_id', 'account_key'),
        predicate='week_start_date = ? AND reset_event_id = ? AND account_key = ?',
        ordering='',
        selected=('MAX(percent_threshold) AS max_pct',),
        effects='read',
        classes=('period-keyed',),
        inert_rule=Q7,
    ),
    AccessContract(
        function='_cctally_milestones:get_milestone_cost_for_week',
        sql_fingerprint='SELECT cumulative_cost_usd FROM percent_milestones WHERE week_start_date = ? AND percent_threshold = ? AND reset_event_id = ? AND account_key = ?',
        table='percent_milestones',
        keys=('week_start_date', 'percent_threshold', 'reset_event_id', 'account_key'),
        predicate='week_start_date = ? AND percent_threshold = ? AND reset_event_id = ? AND account_key = ?',
        ordering='',
        selected=('cumulative_cost_usd',),
        effects='read',
        classes=('period-keyed',),
        inert_rule=Q7,
    ),
    AccessContract(
        function='_cctally_milestones:insert_budget_milestone',
        sql_fingerprint='INSERT OR IGNORE INTO budget_milestones (vendor, account_key, period_start_at, period, threshold, budget_usd, spent_usd, consumption_pct, crossed_at_utc) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)',
        table='budget_milestones',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=Q7,
    ),
    AccessContract(
        function='_cctally_milestones:insert_cost_snapshot',
        sql_fingerprint='INSERT INTO weekly_cost_snapshots ( captured_at_utc, week_start_date, week_end_date, week_start_at, week_end_at, range_start_iso, range_end_iso, cost_usd, mode, project, account_key ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
        table='weekly_cost_snapshots',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=Q7,
    ),
    AccessContract(
        function='_cctally_milestones:insert_percent_milestone',
        sql_fingerprint='INSERT OR IGNORE INTO percent_milestones ( captured_at_utc, week_start_date, week_end_date, week_start_at, week_end_at, percent_threshold, cumulative_cost_usd, marginal_cost_usd, usage_snapshot_id, cost_snapshot_id, five_hour_percent_at_crossing, reset_event_id, account_key ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
        table='percent_milestones',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=Q7,
    ),
    AccessContract(
        function='_cctally_milestones:insert_project_budget_milestone',
        sql_fingerprint='INSERT OR IGNORE INTO project_budget_milestones (week_start_at, project_key, threshold, budget_usd, spent_usd, consumption_pct, crossed_at_utc) VALUES (?, ?, ?, ?, ?, ?, ?)',
        table='project_budget_milestones',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=Q7,
    ),
    AccessContract(
        function='_cctally_milestones:insert_projected_milestone',
        sql_fingerprint='INSERT OR IGNORE INTO projected_milestones (week_start_at, period, metric, threshold, projected_value, denominator, crossed_at_utc) VALUES (?, ?, ?, ?, ?, ?, ?)',
        table='projected_milestones',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=Q7,
    ),
    # #1015 epoch 1022 (spec 5.1): the correction-to-fit lineage writers.
    # `project_observation` indexes each admitted Claude weekly observation
    # by its attributed account on live ingest (reached from
    # `_pipeline_claude_usage` through `project_record`); the apply-only
    # rebuild stages a cutover-attributed observation and
    # `attribute_staged_observations` resolves it once the cutover is known.
    # `record_correction_op` records a reviewed decision op's journal
    # coordinate. `write_batch_lineage` records each completed correction
    # batch's commit coordinate (an authoritative upsert from the selector's
    # completion step, else INSERT OR IGNORE) and its footprint. All are
    # keyed writes that a replay repeats to the same rows, and no detector
    # decision reads them.
    # #1018 twin (spec 5.1): the two index writes also carry the enriched
    # columns, and their freshness eligibility consults the effective
    # reviewed decision of the same observation id (a decision folded before
    # its observation still applies). The read is keyed and feeds only the
    # written eligibility, which the current-week freshness reader alone
    # consumes; no detector decision reads it.
    AccessContract(
        function='_cctally_journal:write_batch_lineage',
        sql_fingerprint='INSERT INTO correction_batch_lineage (batch_id, commit_segment, commit_offset) VALUES (?, ?, ?) ON CONFLICT(batch_id) DO UPDATE SET commit_segment = excluded.commit_segment, commit_offset = excluded.commit_offset',
        table='correction_batch_lineage',
        keys=('batch_id',),
        predicate='',
        ordering='',
        selected=(),
        effects='upsert',
        classes=('singleton',),
        inert_rule=LINEAGE,
    ),
    AccessContract(
        function='_cctally_journal:write_batch_lineage',
        sql_fingerprint='INSERT OR IGNORE INTO correction_batch_footprint (batch_id, provider, account_key) VALUES (?, ?, ?)',
        table='correction_batch_footprint',
        keys=('batch_id', 'provider', 'account_key'),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=LINEAGE,
    ),
    AccessContract(
        function='_cctally_journal:write_batch_lineage',
        sql_fingerprint='INSERT OR IGNORE INTO correction_batch_lineage (batch_id, commit_segment, commit_offset) VALUES (?, ?, ?)',
        table='correction_batch_lineage',
        keys=('batch_id',),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=LINEAGE,
    ),
    AccessContract(
        function='_cctally_oauth_samples:attribute_staged_observations',
        sql_fingerprint="INSERT OR IGNORE INTO claude_weekly_observation_index (observation_id, account_key, captured_at_utc, weekly_percent, weekly_resets_at_utc, weekly_reading_genuine, weekly_freshness_eligible) SELECT s.observation_id, ?, s.captured_at_utc, s.weekly_percent, s.weekly_resets_at_utc, s.base_genuine AND (s.required_account IS NULL OR s.required_account = ?), s.base_genuine AND (s.required_account IS NULL OR s.required_account = ?) AND s.pre_reset AND NOT EXISTS (SELECT 1 FROM claude_weekly_observation_decisions AS d WHERE d.observation_id = s.observation_id AND d.disposition = 'hold') FROM rebuild_weekly_observation_unstamped AS s",
        table='claude_weekly_observation_index',
        keys=('observation_id',),
        predicate="eligibility reads claude_weekly_observation_decisions by observation_id (disposition = 'hold')",
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=LINEAGE,
    ),
    AccessContract(
        function='_cctally_oauth_samples:project_observation',
        sql_fingerprint="INSERT OR IGNORE INTO claude_weekly_observation_index (observation_id, account_key, captured_at_utc, weekly_percent, weekly_resets_at_utc, weekly_reading_genuine, weekly_freshness_eligible) VALUES (?, ?, ?, ?, ?, ?, ? AND NOT EXISTS (SELECT 1 FROM claude_weekly_observation_decisions AS d WHERE d.observation_id = ? AND d.disposition = 'hold'))",
        table='claude_weekly_observation_index',
        keys=('observation_id',),
        predicate="eligibility reads claude_weekly_observation_decisions by observation_id (disposition = 'hold')",
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=LINEAGE,
    ),
    AccessContract(
        function='_cctally_oauth_samples:record_correction_op',
        sql_fingerprint='INSERT OR IGNORE INTO claude_weekly_correction_ops (decision_op_id, op_segment, op_offset) VALUES (?, ?, ?)',
        table='claude_weekly_correction_ops',
        keys=('decision_op_id',),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=LINEAGE,
    ),
    # #797/#823/#840 epoch 1019 (spec 4.3 D8): the provider-sample
    # projection, reached from `_pipeline_claude_usage` through
    # `project_record`. One row per admitted keyed api observation, keyed by
    # account and observation id; INSERT OR IGNORE, so a replay of the same
    # record writes nothing. Not inert: the stale-contributor reducer reads
    # these rows as provider evidence.
    AccessContract(
        function='_cctally_oauth_samples:project_sample',
        sql_fingerprint='INSERT OR IGNORE INTO claude_oauth_samples (account_key, observation_id, requested_at_utc, captured_at_utc, weekly_percent, weekly_resets_at_utc, five_hour_percent, five_hour_resets_at_utc, five_hour_window_key) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)',
        table='claude_oauth_samples',
        keys=('account_key', 'observation_id'),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=None,
    ),
    AccessContract(
        function='_cctally_quarantine:load_state',
        sql_fingerprint='SELECT account_key, axis, state, waiting_for, coverage_id, witness_id, release_id, revocation, since, recovered_at, not_before, witness_key FROM outcome_quarantine_axis_state WHERE generation = ?',
        table='outcome_quarantine_axis_state',
        keys=('generation',),
        predicate='generation = ?',
        ordering='',
        selected=('account_key', 'axis', 'state', 'waiting_for', 'coverage_id', 'witness_id', 'release_id', 'revocation', 'since', 'recovered_at', 'not_before', 'witness_key'),
        effects='read',
        classes=('cross-period',),
        inert_rule=QUARANTINE,
    ),
    AccessContract(
        function='_cctally_quarantine:load_state',
        sql_fingerprint='SELECT opener_segment, opener_offset, opened_at, closer_segment, closer_offset, closed_at FROM outcome_quarantine_episodes ORDER BY rowid',
        table='outcome_quarantine_episodes',
        keys=(),
        predicate='',
        ordering='rowid',
        selected=('opener_segment', 'opener_offset', 'opened_at', 'closer_segment', 'closer_offset', 'closed_at'),
        effects='read',
        classes=('cross-period',),
        inert_rule=QUARANTINE,
    ),
    AccessContract(
        function='_cctally_quarantine:load_state',
        sql_fingerprint='SELECT scope, axis, bounds_json FROM outcome_quarantine_bounds',
        table='outcome_quarantine_bounds',
        keys=(),
        predicate='',
        ordering='',
        selected=('scope', 'axis', 'bounds_json'),
        effects='read',
        classes=('cross-period',),
        inert_rule=QUARANTINE,
    ),
    AccessContract(
        function='_cctally_quarantine:load_state',
        sql_fingerprint='SELECT seq, segment, byte_offset, kind, reason, at FROM outcome_quarantine_triggers ORDER BY seq DESC LIMIT 1',
        table='outcome_quarantine_triggers',
        keys=(),
        predicate='',
        ordering='seq DESC',
        selected=('seq', 'segment', 'byte_offset', 'kind', 'reason', 'at'),
        effects='read',
        classes=('cross-period',),
        inert_rule=QUARANTINE,
    ),
    AccessContract(
        function='_cctally_quota:_activate_quota_rule',
        sql_fingerprint='INSERT INTO quota_alert_arming (source, source_root_key, logical_limit_key, observed_slot, window_minutes, rule_fingerprint, activated_at_utc, account_key) VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(source, source_root_key, account_key, logical_limit_key, observed_slot, window_minutes) DO UPDATE SET rule_fingerprint=excluded.rule_fingerprint, activated_at_utc=excluded.activated_at_utc',
        table='quota_alert_arming',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='upsert',
        classes=('singleton',),
        inert_rule=CODEX,
    ),
    AccessContract(
        function='_cctally_quota:_apply_quota_projection_rows',
        sql_fingerprint='INSERT INTO quota_percent_milestones (source, source_root_key, logical_limit_key, observed_slot, window_minutes, resets_at_utc, percent_threshold, captured_at_utc, source_path, line_offset, high_water_percent, generation, orphaned_at, account_key) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,NULL,?) ON CONFLICT(source, source_root_key, account_key, logical_limit_key, observed_slot, window_minutes, resets_at_utc, percent_threshold) DO UPDATE SET captured_at_utc=excluded.captured_at_utc, source_path=excluded.source_path, line_offset=excluded.line_offset, high_water_percent=excluded.high_water_percent, generation=excluded.generation, orphaned_at=NULL',
        table='quota_percent_milestones',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='upsert',
        classes=('singleton',),
        inert_rule=CODEX,
    ),
    AccessContract(
        function='_cctally_quota:_apply_quota_projection_rows',
        sql_fingerprint='INSERT INTO quota_projection_state (source_root_key, account_key, generation, physical_signature, completed_at_utc) VALUES (?,?,?,?,?) ON CONFLICT(source_root_key, account_key) DO UPDATE SET generation=excluded.generation, physical_signature=excluded.physical_signature, completed_at_utc=excluded.completed_at_utc',
        table='quota_projection_state',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='upsert',
        classes=('singleton',),
        inert_rule=CODEX,
    ),
    AccessContract(
        function='_cctally_quota:_apply_quota_projection_rows',
        sql_fingerprint='INSERT INTO quota_window_blocks (source, source_root_key, logical_limit_key, observed_slot, window_minutes, limit_id, limit_name, resets_at_utc, nominal_start_at_utc, first_observed_at_utc, last_observed_at_utc, first_percent, current_percent, last_source_path, last_line_offset, generation, orphaned_at, account_key, physical_group_key, physical_group_digest) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,NULL,?,?,?) ON CONFLICT(source, source_root_key, account_key, logical_limit_key, observed_slot, window_minutes, resets_at_utc) DO UPDATE SET limit_id=excluded.limit_id, limit_name=excluded.limit_name, nominal_start_at_utc=excluded.nominal_start_at_utc, first_observed_at_utc=excluded.first_observed_at_utc, last_observed_at_utc=excluded.last_observed_at_utc, first_percent=excluded.first_percent, current_percent=excluded.current_percent, last_source_path=excluded.last_source_path, last_line_offset=excluded.last_line_offset, generation=excluded.generation, orphaned_at=NULL, physical_group_key=excluded.physical_group_key, physical_group_digest=excluded.physical_group_digest',
        table='quota_window_blocks',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='upsert',
        classes=('singleton',),
        inert_rule=CODEX,
    ),
    AccessContract(
        function='_cctally_quota:_apply_quota_projection_rows',
        sql_fingerprint='dynamic:_cctally_quota:_apply_quota_projection_rows#1',
        # #1069 reviewed re-pin: the producer's only change is the stamp set
        # (`roots_to_stamp = set(roots_to_reconcile)`, formerly intersected
        # with the active roots), so this `DELETE ... account_key NOT IN (...)`
        # now also runs for a reconciled historic root. Its table, key,
        # predicate, parameter construction and effect are unchanged, and the
        # rows stay provider-codex projection state, so CODEX still holds.
        # #1070 T11 reviewed re-pin (base 5b0297408): the only changed
        # dependency is the producer body, which gains an
        # `activation_cutoffs` parameter passed through to
        # `_evaluate_quota_alerts` and records `holder["disarmed"]` from the
        # evaluator's report after the call. Neither reaches this DELETE: its
        # table, key, predicate, parameter construction, execution condition
        # and effect are unchanged, so the contract and CODEX still hold.
        # #1069 fix round: the effect is the DELETE it executes (it was
        # recorded as a read); dynamic effects are not derived from the SQL,
        # so only this metadata changes.
        # #1145 S2 T9 reviewed re-pin (base 511d11dd0): the only changed
        # dependency is the helper `_historic_root_keys`, whose three
        # source-bearing reads (`quota_window_blocks`, `quota_percent_milestones`,
        # `quota_threshold_events`) now select `source = 'codex'` only, so an
        # Antigravity profile key never enters the Codex historic-root set. This
        # site's own statement, table, key, predicate, parameter construction and
        # effect are unchanged, so CODEX still holds.
        sql_shape='sha256:76fd1a0d9ed46923',
        table='dynamic',
        keys=(),
        predicate='dynamic SQL',
        ordering='',
        selected=(),
        effects='delete',
        classes=('cross-period',),
        inert_rule=CODEX,
    ),
    AccessContract(
        function='_cctally_quota:_armed_identities',
        sql_fingerprint="SELECT source, source_root_key, account_key, logical_limit_key, observed_slot, window_minutes, rule_fingerprint FROM quota_alert_arming WHERE source='codex'",
        table='quota_alert_arming',
        keys=(),
        predicate="source='codex'",
        ordering='',
        selected=('source', 'source_root_key', 'account_key', 'logical_limit_key', 'observed_slot', 'window_minutes', 'rule_fingerprint'),
        effects='read',
        classes=('cross-period',),
        inert_rule=CODEX,
    ),
    AccessContract(
        function='_cctally_quota:_arming_row',
        sql_fingerprint='SELECT rule_fingerprint, activated_at_utc FROM quota_alert_arming WHERE source=? AND source_root_key=? AND account_key=? AND logical_limit_key=? AND observed_slot=? AND window_minutes=?',
        table='quota_alert_arming',
        keys=('source', 'source_root_key', 'account_key', 'logical_limit_key', 'observed_slot', 'window_minutes'),
        predicate='source=? AND source_root_key=? AND account_key=? AND logical_limit_key=? AND observed_slot=? AND window_minutes=?',
        ordering='',
        selected=('rule_fingerprint', 'activated_at_utc'),
        effects='read',
        classes=('cross-period',),
        inert_rule=CODEX,
    ),
    # #1071 T12 (revision 6, Q19-Q20): the interleave closure reads every
    # Codex block's published interpreted span in the preparation's stats
    # snapshot, beside the witness. It only widens which cache rows a scoped
    # Codex projection pass loads; nothing is stored or returned from it.
    AccessContract(
        function='_cctally_quota:_codex_historical_block_spans',
        sql_fingerprint="SELECT physical_group_key, first_observed_at_utc, last_observed_at_utc FROM quota_window_blocks WHERE source='codex'",
        table='quota_window_blocks',
        keys=(),
        predicate="source='codex'",
        ordering='',
        selected=('physical_group_key', 'first_observed_at_utc', 'last_observed_at_utc'),
        effects='read',
        classes=('cross-period',),
        inert_rule=CODEX,
    ),
    AccessContract(
        function='_cctally_quota:_blocks_missing_reverse_map',
        sql_fingerprint="SELECT 1 FROM quota_window_blocks WHERE source='codex' AND physical_group_key IS NULL LIMIT 1",
        table='quota_window_blocks',
        keys=(),
        predicate="source='codex' AND physical_group_key IS NULL",
        ordering='',
        selected=('1',),
        effects='read',
        classes=('cross-period',),
        inert_rule=CODEX,
    ),
    AccessContract(
        function='_cctally_quota:_codex_quota_latest_rows',
        sql_fingerprint='dynamic:_cctally_quota:_codex_quota_latest_rows#1',
        sql_shape='sha256:303314c1c826d8b3',
        table='dynamic',
        keys=(),
        predicate='dynamic SQL',
        ordering='',
        selected=(),
        effects='read',
        classes=('cross-period',),
        inert_rule=CODEX,
    ),
    # Reviewed re-pin (#862 I8t, base 6a7f852cb): `_CODEX_QUOTA_READ_OBJECTS`
    # names one more object, cache migration 057's
    # `idx_qws_codex_anchor_capture`. The probe is the same read-only
    # `sqlite_master` lookup with one more bound name; it decides only which
    # read path the Codex quota loader takes, so the contract and its inert
    # rule stand.
    AccessContract(
        function='_cctally_quota:_codex_quota_read_objects',
        sql_fingerprint='dynamic:_cctally_quota:_codex_quota_read_objects#1',
        sql_shape='sha256:f51eb17b36950071',
        table='dynamic',
        keys=(),
        predicate='dynamic SQL',
        ordering='',
        selected=(),
        effects='read',
        classes=('cross-period',),
        inert_rule=CODEX,
    ),
    AccessContract(
        function='_cctally_quota:_codex_witness_anchors',
        sql_fingerprint='dynamic:_cctally_quota:_codex_witness_anchors#1',
        sql_shape='sha256:174522237238d2e7',
        table='dynamic',
        keys=(),
        predicate='dynamic SQL',
        ordering='',
        selected=(),
        effects='read',
        classes=('cross-period',),
        inert_rule=CODEX,
    ),
    AccessContract(
        function='_cctally_quota:_evaluate_quota_alerts',
        sql_fingerprint="DELETE FROM quota_alert_arming WHERE source='codex'",
        table='quota_alert_arming',
        keys=(),
        predicate="source='codex'",
        ordering='',
        selected=(),
        effects='delete',
        classes=('singleton',),
        inert_rule=CODEX,
    ),
    AccessContract(
        function='_cctally_quota:_evaluate_quota_alerts',
        sql_fingerprint="SELECT source, source_root_key, account_key, logical_limit_key, observed_slot, window_minutes FROM quota_alert_arming WHERE source='codex'",
        table='quota_alert_arming',
        keys=(),
        predicate="source='codex'",
        ordering='',
        selected=('source', 'source_root_key', 'account_key', 'logical_limit_key', 'observed_slot', 'window_minutes'),
        effects='read',
        classes=('cross-period',),
        inert_rule=CODEX,
    ),
    # #1241. The just-published overlapping Codex blocks date the end of
    # alert eligibility. Their timestamps cannot affect Claude decisions.
    AccessContract(
        function='_cctally_quota:_quota_superseded_at',
        sql_fingerprint='SELECT nominal_start_at_utc, first_observed_at_utc FROM quota_window_blocks WHERE source=? AND source_root_key=? AND account_key=? AND orphaned_at IS NULL AND logical_limit_key=? AND observed_slot=? AND window_minutes=? AND resets_at_utc>? AND resets_at_utc<?',
        table='quota_window_blocks',
        keys=('source', 'source_root_key', 'account_key', 'logical_limit_key',
              'observed_slot', 'window_minutes', 'resets_at_utc'),
        predicate='source=? AND source_root_key=? AND account_key=? AND orphaned_at IS NULL AND logical_limit_key=? AND observed_slot=? AND window_minutes=? AND resets_at_utc>? AND resets_at_utc<?',
        ordering='',
        selected=('nominal_start_at_utc', 'first_observed_at_utc'),
        effects='read',
        classes=('cross-period',),
        inert_rule=CODEX,
    ),
    AccessContract(
        function='_cctally_quota:_historic_root_keys',
        sql_fingerprint='dynamic:_cctally_quota:_historic_root_keys#1',
        # #1145 S2 T9 reviewed re-pin (base 511d11dd0): the producer's SQL gains
        # `WHERE source = 'codex'` on its `quota_window_blocks`,
        # `quota_percent_milestones` and `quota_threshold_events` branches (spec
        # 6.12 read boundaries: those tables now also hold Antigravity rows); the
        # `quota_projection_state` branch has no source column and is unchanged.
        # Contract review: still an unordered cross-period read of root keys from
        # the same tables, now restricted to the Codex rows it always meant (every
        # row was Codex before S2), so the dynamic contract and CODEX stand.
        sql_shape='sha256:96b7ccda47223d87',
        table='dynamic',
        keys=(),
        predicate='dynamic SQL',
        ordering='',
        selected=(),
        effects='read',
        classes=('cross-period',),
        inert_rule=CODEX,
    ),
    AccessContract(
        function='_cctally_quota:_insert_quota_terminal_event',
        sql_fingerprint='INSERT OR IGNORE INTO quota_threshold_events (source, source_root_key, logical_limit_key, observed_slot, window_minutes, resets_at_utc, threshold, qualifying_kind, qualifying_percent, projected_percent, severity, created_at_utc, disposition, alerted_at, suppressed_at, account_key) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
        table='quota_threshold_events',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=CODEX,
    ),
    # #862 Task B item 3: the bounded recent read's three ordered branches
    # (active, closed in window, unreadable reset in window), each built by
    # load_codex_quota_observations from the same filters over the same
    # Codex rows and run here with what is left of max_rows. Read-only.
    AccessContract(
        function='_cctally_quota:_iter_recent_branch_rows',
        sql_fingerprint='dynamic:_cctally_quota:_iter_recent_branch_rows#1',
        sql_shape='sha256:38ea9b6cb523821a',
        table='dynamic',
        keys=(),
        predicate='dynamic SQL',
        ordering='',
        selected=(),
        effects='read',
        classes=('cross-period',),
        inert_rule=CODEX,
    ),
    # Reviewed re-pin (#862 F2.4(b), d53569a9f; FIX5 item 7; base 92398e0dc,
    # delta run 363382d2dcccb5d9): + binding `_CODEX_QUOTA_STREAM_PAGE_ROWS`,
    # ~ producer. Inside an open read unit the same shard statement, with the
    # same parameters, is now read through `StatementReader.stream` a page at
    # a time from the unit's own snapshot instead of `execute`'s materialized
    # result. The page size is a fetch size, not SQL: the shards' tables,
    # keys, predicates, ordering, selected columns, execution conditions and
    # read effect are unchanged, so the contract and CODEX stay valid.
    AccessContract(
        function='_cctally_quota:_iter_shard_rows',
        sql_fingerprint='dynamic:_cctally_quota:_iter_shard_rows#1',
        sql_shape='sha256:14b53883c05248a6',
        table='dynamic',
        keys=(),
        predicate='dynamic SQL',
        ordering='',
        selected=(),
        effects='read',
        classes=('cross-period',),
        inert_rule=CODEX,
    ),
    # Reviewed re-pin (#862 F2.4(a), d53569a9f; FIX5 item 7; base 92398e0dc,
    # delta run 363382d2dcccb5d9): + binding `_CODEX_LEDGER_SCAN_PAGE_ROWS`,
    # ~ producer, ~ sql. The producer became a generator streamed a page at
    # a time (`StatementReader.stream`, or the raw cursor). The SQL TEXT is
    # identical: `"op"` moved into the joined column names, which renders
    # the same `SELECT op, old_..., new_... FROM quota_window_change_log
    # WHERE seq > ? AND seq <= ?`, with the same two parameters. Rows become
    # the same dicts through `zip(names, row)` instead of `sqlite3.Row`. Its
    # one caller (`_ledger_units_within`) maps a read error to the empty
    # unit set the old `[]` gave. Table, keys, predicate, ordering, selected
    # columns, execution conditions and read effect are unchanged, so the
    # contract and CODEX stay valid.
    AccessContract(
        function='_cctally_quota:_ledger_rows_after',
        sql_fingerprint='dynamic:_cctally_quota:_ledger_rows_after#1',
        sql_shape='sha256:c838add037a3666b',
        table='dynamic',
        keys=(),
        predicate='dynamic SQL',
        ordering='',
        selected=(),
        effects='read',
        classes=('cross-period',),
        inert_rule=CODEX,
    ),
    AccessContract(
        function='_cctally_quota:_ledger_state',
        sql_fingerprint="SELECT watermark_seq, interpretation_version, alerts_enabled, next_evaluation_at_utc, last_full_pass_at, next_evaluation_by_root_json FROM quota_projection_ledger_state WHERE source='codex'",
        table='quota_projection_ledger_state',
        keys=(),
        predicate="source='codex'",
        ordering='',
        selected=('watermark_seq', 'interpretation_version', 'alerts_enabled', 'next_evaluation_at_utc', 'last_full_pass_at', 'next_evaluation_by_root_json'),
        effects='read',
        classes=('cross-period',),
        inert_rule=CODEX,
    ),
    AccessContract(
        function='_cctally_quota:_load_codex_window_group_evidence',
        sql_fingerprint='dynamic:_cctally_quota:_load_codex_window_group_evidence#1',
        sql_shape='sha256:db969904c3774419',
        table='dynamic',
        keys=(),
        predicate='dynamic SQL',
        ordering='',
        selected=(),
        effects='read',
        classes=('cross-period',),
        inert_rule=CODEX,
    ),
    AccessContract(
        function='_cctally_quota:_orphan_unseen',
        sql_fingerprint='dynamic:_cctally_quota:_orphan_unseen#1',
        sql_shape='sha256:c7af562f46f3fbaa',
        table='dynamic',
        keys=(),
        predicate='dynamic SQL',
        ordering='',
        selected=(),
        effects='read',
        classes=('cross-period',),
        inert_rule=CODEX,
    ),
    AccessContract(
        function='_cctally_quota:_orphan_unseen',
        sql_fingerprint='dynamic:_cctally_quota:_orphan_unseen#2',
        sql_shape='sha256:9603ce362ea0ea86',
        table='dynamic',
        keys=(),
        predicate='dynamic SQL',
        ordering='',
        selected=(),
        effects='read',
        classes=('cross-period',),
        inert_rule=CODEX,
    ),
    AccessContract(
        function='_cctally_quota:_orphan_unseen',
        sql_fingerprint='dynamic:_cctally_quota:_orphan_unseen#3',
        sql_shape='sha256:43538e803b819a39',
        table='dynamic',
        keys=(),
        predicate='dynamic SQL',
        ordering='',
        selected=(),
        effects='read',
        classes=('cross-period',),
        inert_rule=CODEX,
    ),
    AccessContract(
        function='_cctally_quota:_orphan_unseen_scoped',
        sql_fingerprint='dynamic:_cctally_quota:_orphan_unseen_scoped#1',
        sql_shape='sha256:ccbdb93e0a0638bd',
        table='dynamic',
        keys=(),
        predicate='dynamic SQL',
        ordering='',
        selected=(),
        effects='read',
        classes=('cross-period',),
        inert_rule=CODEX,
    ),
    AccessContract(
        function='_cctally_quota:_orphan_unseen_scoped',
        sql_fingerprint='dynamic:_cctally_quota:_orphan_unseen_scoped#2',
        sql_shape='sha256:b6c101d59a0df239',
        table='dynamic',
        keys=(),
        predicate='dynamic SQL',
        ordering='',
        selected=(),
        effects='read',
        classes=('cross-period',),
        inert_rule=CODEX,
    ),
    AccessContract(
        function='_cctally_quota:_orphan_unseen_scoped',
        sql_fingerprint='dynamic:_cctally_quota:_orphan_unseen_scoped#3',
        sql_shape='sha256:7fdd1662b4fc9bab',
        table='dynamic',
        keys=(),
        predicate='dynamic SQL',
        ordering='',
        selected=(),
        effects='read',
        classes=('cross-period',),
        inert_rule=CODEX,
    ),
    AccessContract(
        function='_cctally_quota:_reanchor_terminal_events',
        sql_fingerprint='dynamic:_cctally_quota:_reanchor_terminal_events#1',
        sql_shape='sha256:c25bb9f7f3b70ee0',
        table='dynamic',
        keys=(),
        predicate='dynamic SQL',
        ordering='',
        selected=(),
        effects='read',
        classes=('cross-period',),
        inert_rule=CODEX,
    ),
    AccessContract(
        function='_cctally_quota:_root_accounts',
        sql_fingerprint="SELECT DISTINCT account_key FROM quota_window_blocks WHERE source='codex' AND source_root_key=? AND orphaned_at IS NULL",
        table='quota_window_blocks',
        keys=('source_root_key',),
        predicate="source='codex' AND source_root_key=? AND orphaned_at IS NULL",
        ordering='',
        selected=('DISTINCT account_key',),
        effects='read',
        classes=('cross-period',),
        inert_rule=CODEX,
    ),
    AccessContract(
        function='_cctally_quota:_root_group_pairs',
        sql_fingerprint="SELECT DISTINCT physical_group_key, physical_group_digest FROM quota_window_blocks WHERE source='codex' AND source_root_key=? AND orphaned_at IS NULL AND physical_group_key IS NOT NULL AND physical_group_digest IS NOT NULL",
        table='quota_window_blocks',
        keys=('source_root_key',),
        predicate="source='codex' AND source_root_key=? AND orphaned_at IS NULL AND physical_group_key IS NOT NULL AND physical_group_digest IS NOT NULL",
        ordering='',
        selected=('DISTINCT physical_group_key', 'physical_group_digest'),
        effects='read',
        classes=('cross-period',),
        inert_rule=CODEX,
    ),
    AccessContract(
        function='_cctally_quota:_stats_projection_signatures_match',
        sql_fingerprint='SELECT source_root_key, account_key, physical_signature FROM quota_projection_state',
        table='quota_projection_state',
        keys=(),
        predicate='',
        ordering='',
        selected=('source_root_key', 'account_key', 'physical_signature'),
        effects='read',
        classes=('cross-period',),
        inert_rule=CODEX,
    ),
    AccessContract(
        function='_cctally_quota:_store_ledger_state',
        sql_fingerprint="INSERT INTO quota_projection_ledger_state (source, watermark_seq, interpretation_version, alerts_enabled, next_evaluation_at_utc, last_full_pass_at, next_evaluation_by_root_json) VALUES ('codex',?,?,?,?,?,?) ON CONFLICT(source) DO UPDATE SET watermark_seq=excluded.watermark_seq, interpretation_version=excluded.interpretation_version, alerts_enabled=excluded.alerts_enabled, next_evaluation_at_utc=excluded.next_evaluation_at_utc, last_full_pass_at=excluded.last_full_pass_at, next_evaluation_by_root_json=excluded.next_evaluation_by_root_json",
        table='quota_projection_ledger_state',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='upsert',
        classes=('singleton',),
        inert_rule=CODEX,
    ),
    # Reviewed re-pin (#997 T-C4, base 9282d8b73): the producer shares
    # repeated text values, reset instants and `QuotaWindowIdentity` objects
    # within one call through `_QuotaLoadValues` (D17). That helper executes
    # no SQL and returns equal values in the same order; the SQL text, its
    # execution condition and its read-only effect are unchanged, so the
    # contract and its inert rule stand.
    # Reviewed re-pin (#862 I8t, base 6a7f852cb): with `canonical_resets_between`,
    # a root set and migration 057's index present, the producer bounds its
    # load-order walk on `captured_at_utc` by two uncorrelated scalar
    # subqueries over the same table with the same root and reset
    # predicates (`_CODEX_QUOTA_ANCHOR_INDEX` names the index they seek).
    # Every admitted row's capture lies in that span, so the rows, their
    # order and the read-only effect are unchanged; the contract and its
    # inert rule stand.
    # Reviewed re-pin (#973 A2-4, base 494db5584; 6a38bf7643388181 ->
    # 76596bdd25066f86). Changed: only the producer's body. It gains the
    # `withhold_during_recovery` parameter: an independent read brackets its
    # statements in one read unit (`BEGIN`), and while the cache holds the
    # Codex quota recovery obligation (`codex_quota_recovery_withheld`, a
    # `cache_meta` read) it returns no observation before executing the
    # dynamic statement; its own recursive call passes False. The statement's
    # SQL, table selection, keys, predicate, ordering, selected columns,
    # parameters and read-only effect are unchanged. Its execution condition
    # narrows only under a held Codex recovery obligation and only for
    # provider-codex rows, which feed no Claude decision, so the contract and
    # its CODEX inert rule stand.
    # Reviewed re-pin (#973 A3-3, base 362928189; 76596bdd25066f86 ->
    # 073063ee757b5ac9). Changed: only the producer's body. The withheld
    # gate now asks `codex_quota_withheld_reason` (the same `cache_meta`
    # obligation and placement predicate `codex_quota_recovery_withheld`
    # read, which now delegates to it) and, when the read is withheld,
    # appends that reason to the new optional `withheld_reason_out` list
    # before returning no observation. No added or removed dependency; the
    # statement's SQL, table selection, keys, predicate, ordering, selected
    # columns, parameters, execution condition and read-only effect are
    # unchanged, so the contract and its CODEX inert rule stand.
    # Reviewed re-pin (#973 A3-2, base c1cdc9876; 073063ee757b5ac9 ->
    # c10fb0e4b9a544f3). Changed: only the producer's body. The withheld
    # gate passes the read's materialized root set (`source_root_keys`) to
    # `codex_quota_withheld_reason`, which scopes `quotaPlacementPending` to
    # owed domains under those roots. No added or removed dependency; the
    # statement's SQL, table selection, keys, predicate, ordering, selected
    # columns, parameters and read-only effect are unchanged, and its
    # execution condition differs only for provider-codex rows while a Codex
    # quota placement is owed, so the contract and its CODEX inert rule
    # stand.
    # Reviewed re-pin (#888 S2, base 60e956dd7): the only changed dependency
    # is the producer itself (`~ producer`). With an optional
    # `selection_deadline` accumulator, the producer appends two computed
    # columns, `unixepoch(resets_at_utc)` and `unixepoch(captured_at_utc)`,
    # read from the same rows the query already selects, and reads
    # `unixepoch(?)` of its own two parameters through table-less scalar
    # SELECTs that also resolve fractional boundaries. Without an accumulator
    # the SQL text is unchanged. The table, root and reset predicates, the
    # ORDER BY, the LIMIT, the parameter construction, the admitted rows and
    # their order, and the read-only effect are all unchanged, so the
    # contract and its inert rule stand.
    # Reviewed re-pin (#973 FR1 merge of main 51f120fb4; c10fb0e4b9a544f3 and
    # 0ddbf3963037b11f -> 18ddff968e3fe630). Changed (`~ producer`) only: the
    # merged body is the union of #888 S2's optional `selection_deadline`
    # accumulator (its two computed columns and scalar `unixepoch(?)` reads,
    # SQL text unchanged without an accumulator) and #973's withheld gate
    # (`withhold_during_recovery`, `withheld_reason_out` and the root-scoped
    # `codex_quota_withheld_reason`), each reviewed above. A withheld read
    # returns before the statement runs, so it never consults the deadline.
    # Table, root and reset predicates, ORDER BY, LIMIT, parameter
    # construction, admitted rows and their order, and the read-only effect
    # are unchanged, so the contract and its CODEX inert rule stand.
    # Reviewed re-pin (#1222, base 9077b1dfa; 18ddff968e3fe630 ->
    # 7d7f6d6c6900f2ee). `~ producer`: the row interpretation and the
    # selection-deadline folding moved into `_interpret_codex_quota_row` and
    # `_QuotaSelectionExits`, and a saturated dashboard read (a capture bound,
    # `active_at` and `max_rows` together, with none of the other selectors)
    # adds up to three read-only cache.db statements in
    # `_codex_quota_witnesses`: the newest second of each recent partition of
    # `codex_quota_partition_latest`, and per-partition seeks below and above
    # it over the same `source='codex'` rows. They run through
    # `_iter_shard_rows`, whose own contract already covers any shard
    # statement. `- binding _lib_accounts.UNATTRIBUTED`: read only by the
    # moved interpretation, whose fallback is unchanged. The main statement's
    # table, predicates, ORDER BY, LIMIT and parameters are unchanged; its two
    # epoch columns are now also selected when a supplement is possible. No
    # Claude path makes the dashboard's call shape, so the contract and its
    # CODEX inert rule stand.
    AccessContract(
        function='_cctally_quota:load_codex_quota_observations',
        sql_fingerprint='dynamic:_cctally_quota:load_codex_quota_observations#1',
        # #1241, base 66c036013. Only the loader producer changed. Its
        # deadline now considers starts of windows already in the folded
        # dashboard rows. The read still runs under the same conditions
        # with the same tables, keys, columns, predicates, parameters,
        # ordering and limits. No additional SQL or Claude dependency.
        sql_shape='sha256:162dd6a42c390408',
        table='dynamic',
        keys=(),
        predicate='dynamic SQL',
        ordering='',
        selected=(),
        effects='read',
        classes=('cross-period',),
        inert_rule=CODEX,
    ),
    # #973 A3-2 (base c1cdc9876, new site): `quotaPlacementPending`'s scope.
    # A read-only cache.db probe for an owed Codex quota domain
    # (`codex_quota_dirty_domains`) with an identity under one of the read's
    # roots (`codex_quota_identities.source_root_key IN (...)`, one bound
    # parameter per root). It decides only whether a provider-codex quota
    # read is withheld, so no Claude decision depends on it.
    AccessContract(
        function='_cctally_quota:_placement_pending_for',
        sql_fingerprint='dynamic:_cctally_quota:_placement_pending_for#1',
        sql_shape='sha256:8abca49e12f5cbe1',
        table='dynamic',
        keys=(),
        predicate='dynamic SQL',
        ordering='',
        selected=(),
        effects='read',
        classes=('cross-period',),
        inert_rule=CODEX,
    ),
    # #1069: the arming probe moved unchanged from the reconcile into the
    # preparation routine, which runs optimistically and once more inside the
    # ingest lock; the witness reads below feed only its equality check.
    AccessContract(
        function='_cctally_quota:_prepare_codex_quota_pass',
        sql_fingerprint="SELECT 1 FROM quota_alert_arming WHERE source='codex' LIMIT 1",
        table='quota_alert_arming',
        keys=(),
        predicate="source='codex'",
        ordering='',
        selected=('1',),
        effects='read',
        classes=('cross-period',),
        inert_rule=CODEX,
    ),
    # #1069 Q4: the stats half of the hook pass's empty-store test, three
    # existence probes read beside the witness; any row (or a failed read)
    # keeps the pass on its ordinary route, so none can narrow Codex work.
    AccessContract(
        function='_cctally_quota:_codex_projected_rows_present',
        sql_fingerprint="SELECT 1 FROM quota_window_blocks WHERE source='codex' LIMIT 1",
        table='quota_window_blocks',
        keys=(),
        predicate="source='codex'",
        ordering='',
        selected=('1',),
        effects='read',
        classes=('cross-period',),
        inert_rule=CODEX,
    ),
    AccessContract(
        function='_cctally_quota:_codex_projected_rows_present',
        sql_fingerprint="SELECT 1 FROM quota_percent_milestones WHERE source='codex' LIMIT 1",
        table='quota_percent_milestones',
        keys=(),
        predicate="source='codex'",
        ordering='',
        selected=('1',),
        effects='read',
        classes=('cross-period',),
        inert_rule=CODEX,
    ),
    AccessContract(
        function='_cctally_quota:_codex_projected_rows_present',
        sql_fingerprint="SELECT 1 FROM quota_threshold_events WHERE source='codex' LIMIT 1",
        table='quota_threshold_events',
        keys=(),
        predicate="source='codex'",
        ordering='',
        selected=('1',),
        effects='read',
        classes=('cross-period',),
        inert_rule=CODEX,
    ),
    AccessContract(
        function='_cctally_quota:_codex_projection_witness',
        sql_fingerprint="SELECT * FROM quota_projection_ledger_state WHERE source='codex'",
        table='quota_projection_ledger_state',
        keys=(),
        predicate="source='codex'",
        ordering='',
        selected=('*',),
        effects='read',
        classes=('singleton',),
        inert_rule=CODEX_WITNESS,
    ),
    AccessContract(
        function='_cctally_quota:_codex_projection_witness',
        sql_fingerprint='SELECT record_path, started_at_utc, stamped_at_utc FROM stats_publication_stamp ORDER BY rowid',
        table='stats_publication_stamp',
        keys=(),
        predicate='',
        ordering='rowid',
        selected=('record_path', 'started_at_utc', 'stamped_at_utc'),
        effects='read',
        classes=('cross-period',),
        inert_rule=CODEX_WITNESS,
    ),
    AccessContract(
        function='_cctally_quota:_codex_projection_witness',
        sql_fingerprint='SELECT source_root_key, account_key, generation, physical_signature FROM quota_projection_state ORDER BY source_root_key, account_key',
        table='quota_projection_state',
        keys=(),
        predicate='',
        ordering='source_root_key, account_key',
        selected=('source_root_key', 'account_key', 'generation', 'physical_signature'),
        effects='read',
        classes=('cross-period',),
        inert_rule=CODEX_WITNESS,
    ),
    AccessContract(
        function='_cctally_quota:_codex_projection_witness',
        sql_fingerprint="SELECT source_root_key, account_key, logical_limit_key, observed_slot, window_minutes, rule_fingerprint, activated_at_utc FROM quota_alert_arming WHERE source='codex' ORDER BY source_root_key, account_key, logical_limit_key, observed_slot, window_minutes",
        table='quota_alert_arming',
        keys=(),
        predicate="source='codex'",
        ordering='source_root_key, account_key, logical_limit_key, observed_slot, window_minutes',
        selected=('source_root_key', 'account_key', 'logical_limit_key', 'observed_slot', 'window_minutes', 'rule_fingerprint', 'activated_at_utc'),
        effects='read',
        classes=('cross-period',),
        inert_rule=CODEX_WITNESS,
    ),
    # #1015 T5/T7 and R6: the calibration lineage readers. `_read_base`
    # reads the always-needed half of the correction facts (completed
    # batches, their footprint, each reviewed op's coordinate, the distinct
    # ops the history names by a loose primary-key scan, and a probe that the
    # observation index exists); `_read_rows` reads one op's history rows
    # joined to their observation, narrowed to what the assessed lineages
    # can be affected by; `rate_change_supersession` reads one transition's
    # explicit supersession and its stored lineage by natural key. They feed
    # the forecast, project, doctor, status-line and quota refusal and the
    # rate-change marker/notification suppression; no automatic credit,
    # moved-end or drop-consensus decision reads them.
    AccessContract(
        function='_cctally_quota_calibration:_read_base',
        sql_fingerprint='SELECT batch_id, commit_segment, commit_offset FROM correction_batch_lineage',
        table='correction_batch_lineage',
        keys=(),
        predicate='',
        ordering='',
        selected=('batch_id', 'commit_segment', 'commit_offset'),
        effects='read',
        classes=('cross-period',),
        inert_rule=LINEAGE,
    ),
    AccessContract(
        function='_cctally_quota_calibration:_read_base',
        sql_fingerprint='SELECT batch_id, provider, account_key FROM correction_batch_footprint',
        table='correction_batch_footprint',
        keys=(),
        predicate='',
        ordering='',
        selected=('batch_id', 'provider', 'account_key'),
        effects='read',
        classes=('cross-period',),
        inert_rule=LINEAGE,
    ),
    AccessContract(
        function='_cctally_quota_calibration:_read_base',
        sql_fingerprint='SELECT decision_op_id, op_segment, op_offset FROM claude_weekly_correction_ops',
        table='claude_weekly_correction_ops',
        keys=(),
        predicate='',
        ordering='',
        selected=('decision_op_id', 'op_segment', 'op_offset'),
        effects='read',
        classes=('cross-period',),
        inert_rule=LINEAGE,
    ),
    AccessContract(
        function='_cctally_quota_calibration:_read_base',
        sql_fingerprint='SELECT observation_id, account_key, captured_at_utc FROM claude_weekly_observation_index LIMIT 0',
        table='claude_weekly_observation_index',
        keys=(),
        predicate='LIMIT 0',
        ordering='',
        selected=('observation_id', 'account_key', 'captured_at_utc'),
        effects='read',
        classes=('cross-period',),
        inert_rule=LINEAGE,
    ),
    AccessContract(
        function='_cctally_quota_calibration:_read_base',
        sql_fingerprint='WITH RECURSIVE d(op) AS (SELECT MIN(decision_op_id) FROM claude_weekly_correction_history UNION ALL SELECT (SELECT MIN(decision_op_id) FROM claude_weekly_correction_history WHERE decision_op_id > d.op) FROM d WHERE d.op IS NOT NULL) SELECT op FROM d WHERE op IS NOT NULL',
        table='claude_weekly_correction_history',
        keys=('decision_op_id',),
        predicate='decision_op_id > d.op',
        ordering='',
        selected=('decision_op_id',),
        effects='read',
        classes=('cross-period',),
        inert_rule=LINEAGE,
    ),
    AccessContract(
        function='_cctally_quota_calibration:_read_rows',
        sql_fingerprint="SELECT h.observation_id, h.disposition, i.account_key, i.captured_at_utc FROM claude_weekly_correction_history h LEFT JOIN claude_weekly_observation_index i ON i.observation_id = h.observation_id WHERE h.decision_op_id = :op AND (i.observation_id IS NULL OR ((:scope = '*' OR i.account_key = :scope) AND (:account IS NULL OR i.account_key = :account) AND (:lo IS NULL OR i.captured_at_utc >= :lo) AND (:hi IS NULL OR i.captured_at_utc < :hi)) OR ((:scope = '*' OR i.account_key = :scope) AND NOT (substr(i.captured_at_utc, 1, 19) GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]' AND (substr(i.captured_at_utc, 20) IN ('Z', '+00:00') OR substr(i.captured_at_utc, 20) GLOB '.[0-9][0-9][0-9][0-9][0-9][0-9]Z' OR substr(i.captured_at_utc, 20) GLOB '.[0-9][0-9][0-9][0-9][0-9][0-9]+00:00' OR substr(i.captured_at_utc, 20) GLOB '.[0-9][0-9][0-9]Z' OR substr(i.captured_at_utc, 20) GLOB '.[0-9][0-9][0-9]+00:00') AND substr(i.captured_at_utc, 1, 4) <> '0000' AND datetime(substr(i.captured_at_utc, 1, 19)) = replace(substr(i.captured_at_utc, 1, 19), 'T', ' '))))",
        table='claude_weekly_correction_history',
        keys=('decision_op_id',),
        predicate='h.decision_op_id = :op AND (unresolved, or not a canonical UTC capture, or inside the account scope and the capture box)',
        ordering='',
        selected=('observation_id', 'disposition', 'account_key', 'captured_at_utc'),
        effects='read',
        classes=('cross-period',),
        inert_rule=LINEAGE,
    ),
    AccessContract(
        function='_cctally_quota_calibration:rate_change_supersession',
        sql_fingerprint='SELECT detected_at_utc, fit_lineage FROM meter_rate_change_events WHERE provider = ? AND account_key = ? AND effective_from = ?',
        table='meter_rate_change_events',
        keys=('provider', 'account_key', 'effective_from'),
        predicate='provider = ? AND account_key = ? AND effective_from = ?',
        ordering='',
        selected=('detected_at_utc', 'fit_lineage'),
        effects='read',
        classes=('singleton',),
        inert_rule=LINEAGE,
    ),
    AccessContract(
        function='_cctally_quota_calibration:rate_change_supersession',
        sql_fingerprint='SELECT reason, corrections, superseded_at_utc FROM meter_rate_change_supersessions WHERE provider = ? AND account_key = ? AND effective_from = ?',
        table='meter_rate_change_supersessions',
        keys=('provider', 'account_key', 'effective_from'),
        predicate='provider = ? AND account_key = ? AND effective_from = ?',
        ordering='',
        selected=('reason', 'corrections', 'superseded_at_utc'),
        effects='read',
        classes=('singleton',),
        inert_rule=LINEAGE,
    ),
    AccessContract(
        function='_cctally_record:_apply_credit',
        sql_fingerprint='INSERT OR IGNORE INTO weekly_credit_floors (week_start_date, effective_at_utc, observed_pre_credit_pct, applied_at_utc, account_key) VALUES (?, ?, ?, ?, ?)',
        table='weekly_credit_floors',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MANUAL,
    ),
    AccessContract(
        function='_cctally_record:_apply_credit',
        sql_fingerprint='SELECT journal_id FROM weekly_credit_floors WHERE week_start_date = ? AND account_key = ? AND journal_id IS NOT NULL AND journal_id != ?',
        table='weekly_credit_floors',
        keys=('week_start_date', 'account_key'),
        predicate='week_start_date = ? AND account_key = ? AND journal_id IS NOT NULL AND journal_id != ?',
        ordering='',
        selected=('journal_id',),
        effects='read',
        classes=('period-keyed',),
        inert_rule=MANUAL,
    ),
    AccessContract(
        function='_cctally_record:_apply_credit',
        sql_fingerprint="SELECT journal_id FROM weekly_usage_snapshots WHERE week_start_date = ? AND account_key = ? AND source = 'record-credit' AND journal_id IS NOT NULL AND journal_id NOT LIKE 'sa:' || ? || ':syn:%'",
        table='weekly_usage_snapshots',
        keys=('week_start_date', 'account_key'),
        predicate="week_start_date = ? AND account_key = ? AND source = 'record-credit' AND journal_id IS NOT NULL AND journal_id NOT LIKE 'sa:' || ? || ':syn:%'",
        ordering='',
        selected=('journal_id',),
        effects='read',
        classes=('period-keyed',),
        inert_rule=MANUAL,
    ),
    AccessContract(
        function='_cctally_record:_arm_reset_debounce_state',
        sql_fingerprint='INSERT INTO weekly_reset_debounce_state (account_key, week_start_date, week_end_at, baseline_pct, first_zero_at_utc, first_zero_observation_id) VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(account_key) DO UPDATE SET week_start_date = excluded.week_start_date, week_end_at = excluded.week_end_at, baseline_pct = excluded.baseline_pct, first_zero_at_utc = excluded.first_zero_at_utc, first_zero_observation_id = excluded.first_zero_observation_id',
        table='weekly_reset_debounce_state',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='upsert',
        classes=('singleton',),
        inert_rule=None,
    ),
    AccessContract(
        function='_cctally_record:_clear_reset_debounce_state',
        sql_fingerprint='DELETE FROM weekly_reset_debounce_state WHERE account_key = ?',
        table='weekly_reset_debounce_state',
        keys=('account_key',),
        predicate='account_key = ?',
        ordering='',
        selected=(),
        effects='delete',
        classes=('singleton',),
        inert_rule=None,
    ),
    AccessContract(
        function='_cctally_record:_delete_doomed_snapshot_rows',
        sql_fingerprint='dynamic:_cctally_record:_delete_doomed_snapshot_rows#1',
        sql_shape='sha256:029afc7add377117',
        table='dynamic',
        keys=(),
        predicate='stale-replica band: account, date key, capture >= effective, weekly band, carrying its own five-hour reading (spec 4.7 revision 7: kept weekly-held)',
        ordering='',
        selected=(),
        effects='write',
        classes=('period-keyed', 'range-keyed'),
        inert_rule=None,
    ),
    AccessContract(
        function='_cctally_record:_delete_doomed_snapshot_rows',
        sql_fingerprint='dynamic:_cctally_record:_delete_doomed_snapshot_rows#2',
        sql_shape='sha256:332a2909ac5f8963',
        table='dynamic',
        keys=(),
        predicate='stale-replica band: account, date key, capture >= effective, weekly band',
        ordering='',
        selected=(),
        effects='delete',
        classes=('period-keyed', 'range-keyed'),
        inert_rule=None,
    ),
    AccessContract(
        function='_cctally_record:_derive_5h_window_key',
        sql_fingerprint='SELECT five_hour_resets_at, five_hour_window_key FROM weekly_usage_snapshots WHERE five_hour_resets_at IS NOT NULL AND five_hour_window_key IS NOT NULL AND account_key = ? ORDER BY captured_at_utc DESC, id DESC LIMIT 1',
        table='weekly_usage_snapshots',
        keys=('account_key',),
        predicate='five_hour_resets_at IS NOT NULL AND five_hour_window_key IS NOT NULL AND account_key = ?',
        ordering='captured_at_utc DESC, id DESC',
        selected=('five_hour_resets_at', 'five_hour_window_key'),
        effects='read',
        classes=('cross-period',),
        inert_rule=ANCHOR,
    ),
    AccessContract(
        function='_cctally_record:_derive_5h_window_key',
        sql_fingerprint="SELECT five_hour_window_key, five_hour_resets_at FROM five_hour_blocks WHERE account_key = ? AND abs(? - CAST(strftime('%s', five_hour_resets_at) AS INTEGER)) <= ? ORDER BY abs(? - CAST(strftime('%s', five_hour_resets_at) AS INTEGER)) ASC LIMIT 1",
        table='five_hour_blocks',
        keys=('account_key',),
        predicate="account_key = ? AND abs(? - CAST(strftime('%s', five_hour_resets_at) AS INTEGER)) <= ?",
        ordering="abs(? - CAST(strftime('%s', five_hour_resets_at) AS INTEGER)) ASC",
        selected=('five_hour_window_key', 'five_hour_resets_at'),
        effects='read',
        classes=('range-keyed', 'cross-period'),
        inert_rule=ANCHOR,
    ),
    AccessContract(
        function='_cctally_record:_doomed_snapshot_rows',
        sql_fingerprint='dynamic:_cctally_record:_doomed_snapshot_rows#1',
        sql_shape='sha256:b5941392ff09fd6b',
        table='dynamic',
        keys=(),
        predicate='stale-replica band: account, date key, capture >= effective, weekly band',
        ordering='',
        selected=(),
        effects='read',
        classes=('period-keyed', 'range-keyed'),
        inert_rule=None,
    ),
    AccessContract(
        function='_cctally_record:_fire_in_place_credit',
        sql_fingerprint='INSERT OR IGNORE INTO week_reset_events (detected_at_utc, old_week_end_at, new_week_end_at, effective_reset_at_utc, observed_pre_credit_pct, account_key, origin_observation_id) VALUES (?, ?, ?, ?, ?, ?, ?)',
        table='week_reset_events',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=None,
    ),
    AccessContract(
        function='_cctally_record:_five_hour_ownership_windows',
        sql_fingerprint='SELECT five_hour_window_key, block_start_at, five_hour_resets_at FROM five_hour_blocks WHERE account_key = ? AND five_hour_window_key != ? AND unixepoch(five_hour_resets_at) > unixepoch(?) AND unixepoch(block_start_at) <= unixepoch(?)',
        table='five_hour_blocks',
        keys=('account_key',),
        predicate='account_key = ? AND five_hour_window_key != ? AND unixepoch(five_hour_resets_at) > unixepoch(?) AND unixepoch(block_start_at) <= unixepoch(?)',
        ordering='',
        selected=('five_hour_window_key', 'block_start_at', 'five_hour_resets_at'),
        effects='read',
        classes=('range-keyed', 'cross-period'),
        inert_rule=BLOCKS,
    ),
    AccessContract(
        function='_cctally_record:_insert_credit_snapshot',
        sql_fingerprint='dynamic:_cctally_record:_insert_credit_snapshot#1',
        sql_shape='sha256:93b68f833e86ea12',
        table='dynamic',
        keys=(),
        predicate='dynamic SQL',
        ordering='',
        selected=(),
        effects='read',
        classes=('cross-period',),
        inert_rule=MANUAL,
    ),
    AccessContract(
        function='_cctally_record:_pipeline_claude_usage',
        sql_fingerprint='SELECT * FROM weekly_usage_snapshots WHERE week_start_date = ? AND account_key = ? ORDER BY captured_at_utc DESC, id DESC LIMIT 1',
        table='weekly_usage_snapshots',
        keys=('week_start_date', 'account_key'),
        predicate='week_start_date = ? AND account_key = ?',
        ordering='captured_at_utc DESC, id DESC',
        selected=('*',),
        effects='read',
        classes=('period-keyed',),
        inert_rule=None,
    ),
    AccessContract(
        function='_cctally_record:_pipeline_claude_usage',
        sql_fingerprint='SELECT * FROM weekly_usage_snapshots WHERE id = ?',
        table='weekly_usage_snapshots',
        keys=('id',),
        predicate='id = ?',
        ordering='',
        selected=('*',),
        effects='read',
        classes=('period-keyed',),
        inert_rule=None,
    ),
    AccessContract(
        function='_cctally_record:_read_five_hour_source_state',
        sql_fingerprint='SELECT baseline_pct, pending_low_pct, pending_at_utc, pending_observation_id, baseline_observation_id, baseline_generation, pending_generation, pending_position, pending_captured_at_utc FROM five_hour_credit_confirmation_state WHERE account_key = ? AND five_hour_window_key = ? AND source = ?',
        table='five_hour_credit_confirmation_state',
        keys=('account_key', 'five_hour_window_key', 'source'),
        predicate='account_key = ? AND five_hour_window_key = ? AND source = ?',
        ordering='',
        selected=('baseline_pct', 'pending_low_pct', 'pending_at_utc', 'pending_observation_id', 'baseline_observation_id', 'baseline_generation', 'pending_generation', 'pending_position', 'pending_captured_at_utc'),
        effects='read',
        classes=('period-keyed',),
        inert_rule=None,
    ),
    # #797/#823/#840 spec 4.9 (D3, D11): the v2 detector's eager rebase of
    # the window's other contributors at a credit, the ordinal of a credit's
    # retained causal facts, and the selected credit's content for its
    # generation (the row `resolve_five_hour_reset_event` chose by logical
    # order; the id only fetches it). All three read one account and window.
    AccessContract(
        function='_cctally_record:_rebase_five_hour_sources',
        sql_fingerprint='SELECT source, baseline_pct, pending_low_pct, pending_at_utc, pending_observation_id, baseline_observation_id, baseline_generation, pending_generation, pending_position, pending_captured_at_utc FROM five_hour_credit_confirmation_state WHERE account_key = ? AND five_hour_window_key = ?',
        table='five_hour_credit_confirmation_state',
        keys=('account_key', 'five_hour_window_key'),
        predicate='account_key = ? AND five_hour_window_key = ?',
        ordering='',
        selected=('source', 'baseline_pct', 'pending_low_pct', 'pending_at_utc', 'pending_observation_id', 'baseline_observation_id', 'baseline_generation', 'pending_generation', 'pending_position', 'pending_captured_at_utc'),
        effects='read',
        classes=('period-keyed',),
        inert_rule=None,
    ),
    AccessContract(
        function='_cctally_record:_record_five_hour_credit_facts',
        sql_fingerprint="SELECT COUNT(*) FROM five_hour_credit_confirmation_state WHERE account_key = ? AND five_hour_window_key = ? AND source LIKE '#credit|%'",
        table='five_hour_credit_confirmation_state',
        keys=('account_key', 'five_hour_window_key'),
        predicate="account_key = ? AND five_hour_window_key = ? AND source LIKE '#credit|%'",
        ordering='',
        selected=('COUNT(*)',),
        effects='read',
        classes=('period-keyed',),
        inert_rule=None,
    ),
    AccessContract(
        function='_cctally_record:five_hour_credit_generation',
        sql_fingerprint='SELECT detected_at_utc, prior_percent, post_percent, effective_reset_at_utc FROM five_hour_reset_events WHERE id = ?',
        table='five_hour_reset_events',
        keys=('id',),
        predicate='id = ?',
        ordering='',
        selected=('detected_at_utc', 'prior_percent', 'post_percent', 'effective_reset_at_utc'),
        effects='read',
        classes=('period-keyed',),
        inert_rule=None,
    ),
    AccessContract(
        function='_cctally_record:_read_reset_debounce_state',
        sql_fingerprint='SELECT week_start_date, week_end_at, baseline_pct, first_zero_at_utc, first_zero_observation_id FROM weekly_reset_debounce_state WHERE account_key = ?',
        table='weekly_reset_debounce_state',
        keys=('account_key',),
        predicate='account_key = ?',
        ordering='',
        selected=('week_start_date', 'week_end_at', 'baseline_pct', 'first_zero_at_utc', 'first_zero_observation_id'),
        effects='read',
        classes=('cross-period',),
        inert_rule=DEBOUNCE,
    ),
    AccessContract(
        function='_cctally_record:_record_budget_milestone_for_vendor',
        sql_fingerprint='SELECT id FROM budget_milestones WHERE vendor=? AND account_key=? AND period_start_at=? AND period=? AND threshold=?',
        table='budget_milestones',
        keys=('vendor', 'account_key', 'period_start_at', 'period', 'threshold'),
        predicate='vendor=? AND account_key=? AND period_start_at=? AND period=? AND threshold=?',
        ordering='',
        selected=('id',),
        effects='read',
        classes=('period-keyed',),
        inert_rule=Q7,
    ),
    AccessContract(
        function='_cctally_record:_record_budget_milestone_for_vendor',
        sql_fingerprint='SELECT threshold FROM budget_milestones WHERE vendor = ? AND account_key = ? AND period_start_at = ? AND (period = ? OR period IS NULL)',
        table='budget_milestones',
        keys=('vendor', 'account_key', 'period_start_at', 'period'),
        predicate='vendor = ? AND account_key = ? AND period_start_at = ? AND (period = ? OR period IS NULL)',
        ordering='',
        selected=('threshold',),
        effects='read',
        classes=('period-keyed',),
        inert_rule=Q7,
    ),
    AccessContract(
        function='_cctally_record:_write_five_hour_source_state',
        sql_fingerprint='DELETE FROM five_hour_credit_confirmation_state WHERE account_key = ? AND source = ? AND five_hour_window_key < ?',
        table='five_hour_credit_confirmation_state',
        keys=('account_key', 'source'),
        predicate='account_key = ? AND source = ? AND five_hour_window_key < ?',
        ordering='',
        selected=(),
        effects='delete',
        classes=('singleton', 'range-keyed'),
        inert_rule=None,
    ),
    AccessContract(
        function='_cctally_record:_write_five_hour_source_state',
        sql_fingerprint='INSERT INTO five_hour_credit_confirmation_state (account_key, five_hour_window_key, source, baseline_pct, pending_low_pct, pending_at_utc, pending_observation_id, baseline_observation_id, baseline_generation, pending_generation, pending_position, pending_captured_at_utc) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(account_key, five_hour_window_key, source) DO UPDATE SET baseline_pct = excluded.baseline_pct, pending_low_pct = excluded.pending_low_pct, pending_at_utc = excluded.pending_at_utc, pending_observation_id = excluded.pending_observation_id, baseline_observation_id = excluded.baseline_observation_id, baseline_generation = excluded.baseline_generation, pending_generation = excluded.pending_generation, pending_position = excluded.pending_position, pending_captured_at_utc = excluded.pending_captured_at_utc',
        table='five_hour_credit_confirmation_state',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='upsert',
        classes=('singleton',),
        inert_rule=None,
    ),
    AccessContract(
        function='_cctally_record:detect_reset_and_credit',
        sql_fingerprint='DELETE FROM weekly_usage_snapshots WHERE five_hour_window_key = ? AND account_key = ? AND unixepoch(captured_at_utc) >= unixepoch(?) AND ABS(five_hour_percent - ?) < 1.0',
        table='weekly_usage_snapshots',
        keys=('five_hour_window_key', 'account_key'),
        predicate='five_hour_window_key = ? AND account_key = ? AND unixepoch(captured_at_utc) >= unixepoch(?) AND ABS(five_hour_percent - ?) < 1.0',
        ordering='',
        selected=(),
        effects='delete',
        classes=('period-keyed', 'range-keyed'),
        inert_rule=None,
    ),
    AccessContract(
        function='_cctally_record:detect_reset_and_credit',
        sql_fingerprint='INSERT OR IGNORE INTO five_hour_reset_events (detected_at_utc, five_hour_window_key, prior_percent, post_percent, effective_reset_at_utc, account_key) VALUES (?, ?, ?, ?, ?, ?)',
        table='five_hour_reset_events',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=None,
    ),
    # #943 T3 (spec 4.7): the credit's exact-boundary companion, written
    # only when the credit INSERT above inserted a row (rowcount 1), so a
    # replayed or colliding confirm never mints a second boundary.
    AccessContract(
        function='_cctally_record:detect_reset_and_credit',
        sql_fingerprint='INSERT OR IGNORE INTO five_hour_credit_boundaries (account_key, five_hour_window_key, effective_reset_at_utc, boundary_at_utc, arming_observation_id, credit_revision, detected_at_utc) VALUES (?, ?, ?, ?, ?, ?, ?)',
        table='five_hour_credit_boundaries',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=None,
    ),
    AccessContract(
        function='_cctally_record:detect_reset_and_credit',
        sql_fingerprint='INSERT OR IGNORE INTO week_reset_events (detected_at_utc, old_week_end_at, new_week_end_at, effective_reset_at_utc, account_key, origin_observation_id) VALUES (?, ?, ?, ?, ?, ?)',
        table='week_reset_events',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=None,
    ),
    # #943 T3 (spec 4.2.3 crash analysis): the detector's previous accepted
    # row now excludes the observation's own `sa:<observation id>` snapshot,
    # which step 4a can fold from a crashed cycle before the detector
    # re-runs. Same table, keys, ordering, selected columns, read effect and
    # inert rule; live the excluded row does not exist yet.
    AccessContract(
        function='_cctally_record:detect_reset_and_credit',
        sql_fingerprint='SELECT five_hour_window_key, five_hour_percent, five_hour_resets_at FROM weekly_usage_snapshots WHERE five_hour_window_key IS NOT NULL AND five_hour_percent IS NOT NULL AND account_key = ? AND (? IS NULL OR journal_id IS NOT ?) ORDER BY captured_at_utc DESC, id DESC LIMIT 1',
        table='weekly_usage_snapshots',
        keys=('account_key',),
        predicate='five_hour_window_key IS NOT NULL AND five_hour_percent IS NOT NULL AND account_key = ? AND (? IS NULL OR journal_id IS NOT ?)',
        ordering='captured_at_utc DESC, id DESC',
        selected=('five_hour_window_key', 'five_hour_percent', 'five_hour_resets_at'),
        effects='read',
        classes=('cross-period',),
        inert_rule=PRED_FIVE,
    ),
    AccessContract(
        function='_cctally_record:detect_reset_and_credit',
        sql_fingerprint='UPDATE weekly_usage_snapshots SET five_hour_percent = NULL, five_hour_resets_at = NULL, five_hour_window_key = NULL WHERE five_hour_window_key = ? AND account_key = ? AND unixepoch(captured_at_utc) >= unixepoch(?) AND ABS(five_hour_percent - ?) < 1.0',
        table='weekly_usage_snapshots',
        keys=('five_hour_window_key', 'account_key'),
        predicate='five_hour_window_key = ? AND account_key = ? AND unixepoch(captured_at_utc) >= unixepoch(?) AND ABS(five_hour_percent - ?) < 1.0',
        ordering='',
        selected=(),
        effects='write',
        classes=('period-keyed', 'range-keyed'),
        inert_rule=None,
    ),
    AccessContract(
        function='_cctally_record:detect_reset_and_credit',
        sql_fingerprint='UPDATE weekly_usage_snapshots SET five_hour_percent = NULL, five_hour_resets_at = NULL, five_hour_window_key = NULL WHERE five_hour_window_key = ? AND account_key = ? AND unixepoch(captured_at_utc) >= unixepoch(?) AND ABS(five_hour_percent - ?) < 1.0 AND weekly_observation_held = 0',
        table='weekly_usage_snapshots',
        keys=('five_hour_window_key', 'account_key'),
        predicate='five_hour_window_key = ? AND account_key = ? AND unixepoch(captured_at_utc) >= unixepoch(?) AND ABS(five_hour_percent - ?) < 1.0 AND weekly_observation_held = 0',
        ordering='',
        selected=(),
        effects='write',
        classes=('period-keyed', 'range-keyed'),
        inert_rule=None,
    ),
    AccessContract(
        function='_cctally_record:detect_reset_and_credit',
        sql_fingerprint='SELECT journal_id FROM weekly_usage_snapshots WHERE five_hour_window_key = ? AND account_key = ? AND unixepoch(captured_at_utc) >= unixepoch(?) AND ABS(five_hour_percent - ?) < 1.0',
        table='weekly_usage_snapshots',
        keys=('five_hour_window_key', 'account_key'),
        predicate='five_hour_window_key = ? AND account_key = ? AND unixepoch(captured_at_utc) >= unixepoch(?) AND ABS(five_hour_percent - ?) < 1.0',
        ordering='',
        selected=('journal_id',),
        effects='read',
        classes=('period-keyed', 'range-keyed'),
        inert_rule=None,
    ),
    AccessContract(
        function='_cctally_record:detect_reset_and_credit',
        sql_fingerprint='SELECT prior_percent, post_percent FROM five_hour_reset_events WHERE five_hour_window_key = ? AND account_key = ? ORDER BY id DESC LIMIT 1',
        table='five_hour_reset_events',
        keys=('five_hour_window_key', 'account_key'),
        predicate='five_hour_window_key = ? AND account_key = ?',
        ordering='id DESC',
        selected=('prior_percent', 'post_percent'),
        effects='read',
        classes=('period-keyed',),
        inert_rule=None,
    ),
    # #943 (the weekly twin of T3's spec 4.2.3 crash analysis): the weekly
    # previous accepted row also excludes the observation's own
    # `sa:<observation id>` snapshot, which step 4a can fold from a cycle
    # that crashed between the `snapshot_accept` and `wr` appends. Same
    # table, keys, ordering, selected columns, read effect and inert rule;
    # live the excluded row does not exist yet.
    AccessContract(
        function='_cctally_record:detect_reset_and_credit',
        sql_fingerprint='SELECT week_end_at, weekly_percent FROM weekly_usage_snapshots WHERE week_end_at IS NOT NULL AND account_key = ? AND weekly_observation_held = 0 AND (? IS NULL OR journal_id IS NOT ?) ORDER BY captured_at_utc DESC, id DESC LIMIT 1',
        table='weekly_usage_snapshots',
        keys=('account_key',),
        predicate='week_end_at IS NOT NULL AND account_key = ? AND weekly_observation_held = 0 AND (? IS NULL OR journal_id IS NOT ?)',
        ordering='captured_at_utc DESC, id DESC',
        selected=('week_end_at', 'weekly_percent'),
        effects='read',
        classes=('cross-period',),
        inert_rule=PRED_WEEKLY,
    ),
    AccessContract(
        function='_cctally_record:maybe_record_milestone',
        sql_fingerprint='SELECT MIN(weekly_percent) FROM weekly_usage_snapshots WHERE week_start_date = ? AND account_key = ? AND weekly_observation_held = 0 AND unixepoch(captured_at_utc) >= unixepoch(?) AND unixepoch(captured_at_utc) <= unixepoch(?)',
        table='weekly_usage_snapshots',
        keys=('week_start_date', 'account_key'),
        predicate='week_start_date = ? AND account_key = ? AND weekly_observation_held = 0 AND unixepoch(captured_at_utc) >= unixepoch(?) AND unixepoch(captured_at_utc) <= unixepoch(?)',
        ordering='',
        selected=('MIN(weekly_percent)',),
        effects='read',
        classes=('period-keyed', 'range-keyed'),
        inert_rule=Q7,
    ),
    AccessContract(
        function='_cctally_record:maybe_record_milestone',
        sql_fingerprint='SELECT cumulative_cost_usd, week_start_at FROM percent_milestones WHERE week_start_date = ? AND percent_threshold = ? AND reset_event_id = ? AND account_key = ?',
        table='percent_milestones',
        keys=('week_start_date', 'percent_threshold', 'reset_event_id', 'account_key'),
        predicate='week_start_date = ? AND percent_threshold = ? AND reset_event_id = ? AND account_key = ?',
        ordering='',
        selected=('cumulative_cost_usd', 'week_start_at'),
        effects='read',
        classes=('period-keyed',),
        inert_rule=Q7,
    ),
    AccessContract(
        function='_cctally_record:maybe_record_milestone',
        sql_fingerprint='UPDATE percent_milestones SET alerted_at = ? WHERE week_start_date = ? AND percent_threshold = ? AND reset_event_id = ? AND account_key = ? AND alerted_at IS NULL',
        table='percent_milestones',
        keys=('week_start_date', 'percent_threshold', 'reset_event_id', 'account_key'),
        predicate='week_start_date = ? AND percent_threshold = ? AND reset_event_id = ? AND account_key = ? AND alerted_at IS NULL',
        ordering='',
        selected=(),
        effects='write',
        classes=('period-keyed',),
        inert_rule=Q7,
    ),
    AccessContract(
        function='_cctally_record:maybe_record_project_budget_milestone',
        sql_fingerprint='SELECT project_key, threshold FROM project_budget_milestones WHERE week_start_at = ?',
        table='project_budget_milestones',
        keys=('week_start_at',),
        predicate='week_start_at = ?',
        ordering='',
        selected=('project_key', 'threshold'),
        effects='read',
        classes=('period-keyed',),
        inert_rule=Q7,
    ),
    AccessContract(
        function='_cctally_record:maybe_record_project_budget_milestone',
        sql_fingerprint='UPDATE project_budget_milestones SET alerted_at = ? WHERE week_start_at = ? AND project_key = ? AND threshold = ? AND alerted_at IS NULL',
        table='project_budget_milestones',
        keys=('week_start_at', 'project_key', 'threshold'),
        predicate='week_start_at = ? AND project_key = ? AND threshold = ? AND alerted_at IS NULL',
        ordering='',
        selected=(),
        effects='write',
        classes=('period-keyed',),
        inert_rule=Q7,
    ),
    AccessContract(
        function='_cctally_record:maybe_record_projected_alert',
        sql_fingerprint='UPDATE projected_milestones SET alerted_at = ? WHERE week_start_at = ? AND period = ? AND metric = ? AND threshold = ? AND alerted_at IS NULL',
        table='projected_milestones',
        keys=('week_start_at', 'period', 'metric', 'threshold'),
        predicate='week_start_at = ? AND period = ? AND metric = ? AND threshold = ? AND alerted_at IS NULL',
        ordering='',
        selected=(),
        effects='write',
        classes=('period-keyed',),
        inert_rule=Q7,
    ),
    AccessContract(
        function='_cctally_record:maybe_update_five_hour_block',
        sql_fingerprint='INSERT OR IGNORE INTO five_hour_milestones ( block_id, five_hour_window_key, percent_threshold, captured_at_utc, usage_snapshot_id, block_input_tokens, block_output_tokens, block_cache_create_tokens, block_cache_read_tokens, block_cost_usd, marginal_cost_usd, seven_day_pct_at_crossing, reset_event_id, account_key ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
        table='five_hour_milestones',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=BLOCKS,
    ),
    AccessContract(
        function='_cctally_record:maybe_update_five_hour_block',
        sql_fingerprint='SELECT COUNT(*) FROM five_hour_blocks WHERE account_key = ?',
        table='five_hour_blocks',
        keys=('account_key',),
        predicate='account_key = ?',
        ordering='',
        selected=('COUNT(*)',),
        effects='read',
        classes=('cross-period',),
        inert_rule=BLOCKS,
    ),
    AccessContract(
        function='_cctally_record:maybe_update_five_hour_block',
        sql_fingerprint='SELECT MAX(percent_threshold) AS m FROM five_hour_milestones WHERE five_hour_window_key = ? AND reset_event_id = ? AND account_key = ?',
        table='five_hour_milestones',
        keys=('five_hour_window_key', 'reset_event_id', 'account_key'),
        predicate='five_hour_window_key = ? AND reset_event_id = ? AND account_key = ?',
        ordering='',
        selected=('MAX(percent_threshold) AS m',),
        effects='read',
        classes=('period-keyed',),
        inert_rule=BLOCKS,
    ),
    AccessContract(
        function='_cctally_record:maybe_update_five_hour_block',
        sql_fingerprint='SELECT block_cost_usd FROM five_hour_milestones WHERE five_hour_window_key = ? AND percent_threshold = ? AND reset_event_id = ? AND account_key = ?',
        table='five_hour_milestones',
        keys=('five_hour_window_key', 'percent_threshold', 'reset_event_id', 'account_key'),
        predicate='five_hour_window_key = ? AND percent_threshold = ? AND reset_event_id = ? AND account_key = ?',
        ordering='',
        selected=('block_cost_usd',),
        effects='read',
        classes=('period-keyed',),
        inert_rule=BLOCKS,
    ),
    AccessContract(
        function='_cctally_record:maybe_update_five_hour_block',
        sql_fingerprint='SELECT block_start_at FROM five_hour_blocks WHERE five_hour_window_key = ? AND account_key = ?',
        table='five_hour_blocks',
        keys=('five_hour_window_key', 'account_key'),
        predicate='five_hour_window_key = ? AND account_key = ?',
        ordering='',
        selected=('block_start_at',),
        effects='read',
        classes=('period-keyed',),
        inert_rule=BLOCKS,
    ),
    AccessContract(
        function='_cctally_record:maybe_update_five_hour_block',
        sql_fingerprint='SELECT id AS prior_block_id, block_start_at AS block_start_at, five_hour_resets_at AS prior_resets_at, is_closed AS is_closed, journal_id AS journal_id, last_updated_at_utc AS last_updated_at_utc FROM five_hour_blocks WHERE five_hour_window_key = ? AND account_key = ?',
        table='five_hour_blocks',
        keys=('five_hour_window_key', 'account_key'),
        predicate='five_hour_window_key = ? AND account_key = ?',
        ordering='',
        selected=('id AS prior_block_id', 'block_start_at AS block_start_at', 'five_hour_resets_at AS prior_resets_at', 'is_closed AS is_closed', 'journal_id AS journal_id', 'last_updated_at_utc AS last_updated_at_utc'),
        effects='read',
        classes=('period-keyed',),
        inert_rule=BLOCKS,
    ),
    AccessContract(
        function='_cctally_record:maybe_update_five_hour_block',
        sql_fingerprint='SELECT id FROM five_hour_blocks WHERE five_hour_window_key = ? AND account_key = ?',
        table='five_hour_blocks',
        keys=('five_hour_window_key', 'account_key'),
        predicate='five_hour_window_key = ? AND account_key = ?',
        ordering='',
        selected=('id',),
        effects='read',
        classes=('period-keyed',),
        inert_rule=BLOCKS,
    ),
    AccessContract(
        function='_cctally_record:maybe_update_five_hour_block',
        sql_fingerprint='SELECT id FROM five_hour_blocks WHERE id = ? AND is_closed = 1 AND journal_id IS NULL',
        table='five_hour_blocks',
        keys=('id',),
        predicate='id = ? AND is_closed = 1 AND journal_id IS NULL',
        ordering='',
        selected=('id',),
        effects='read',
        classes=('period-keyed',),
        inert_rule=BLOCKS,
    ),
    AccessContract(
        function='_cctally_record:maybe_update_five_hour_block',
        sql_fingerprint='SELECT id FROM five_hour_blocks WHERE is_closed = 1 AND journal_id IS NOT NULL AND account_key = ? AND last_updated_at_utc = ? AND (five_hour_window_key < ? OR unixepoch(five_hour_resets_at) < unixepoch(?))',
        table='five_hour_blocks',
        keys=('account_key', 'last_updated_at_utc'),
        predicate='is_closed = 1 AND journal_id IS NOT NULL AND account_key = ? AND last_updated_at_utc = ? AND (five_hour_window_key < ? OR unixepoch(five_hour_resets_at) < unixepoch(?))',
        ordering='',
        selected=('id',),
        effects='read',
        classes=('range-keyed', 'cross-period'),
        inert_rule=BLOCKS,
    ),
    # #956 class 2 (spec 4.6.3): every block creation retains an opening fact
    # whose fold materializes the open block. The opening's writer and the
    # milestone re-link run inside the creating cycle by exact key; the seed
    # read projects a reading-less window; the coupled convergence and removal
    # run only on derivation-completion and correction convergence paths, by
    # exact physical id or natural key. All are the five-hour block rollup
    # (BLOCKS), a Q7 cost/display family.
    AccessContract(
        function='_cctally_five_hour:select_open_block_end',
        sql_fingerprint='SELECT first_observed_at_utc, five_hour_percent, seven_day_pct_at_block_start FROM five_hour_block_openings WHERE account_key = ? AND five_hour_window_key = ?',
        table='five_hour_block_openings',
        keys=('account_key', 'five_hour_window_key'),
        predicate='account_key = ? AND five_hour_window_key = ?',
        ordering='',
        selected=('first_observed_at_utc', 'five_hour_percent', 'seven_day_pct_at_block_start'),
        effects='read',
        classes=('period-keyed',),
        inert_rule=BLOCKS,
    ),
    AccessContract(
        function='_cctally_journal:_converge_opened_block',
        sql_fingerprint='SELECT * FROM five_hour_block_openings WHERE id = ?',
        table='five_hour_block_openings',
        keys=('id',),
        predicate='id = ?',
        ordering='',
        selected=('*',),
        effects='read',
        classes=('period-keyed',),
        inert_rule=BLOCKS,
    ),
    AccessContract(
        function='_cctally_journal:_converge_opened_block',
        sql_fingerprint='dynamic:_cctally_journal:_converge_opened_block#1',
        sql_shape='sha256:e37cbdd6ab3cc61d',
        table='five_hour_blocks',
        keys=('account_key', 'five_hour_window_key'),
        predicate='account_key = ? AND five_hour_window_key = ? AND is_closed = 0 AND journal_id IS NULL (SET the opening start columns)',
        ordering='',
        selected=(),
        effects='write',
        classes=('period-keyed',),
        inert_rule=BLOCKS,
    ),
    AccessContract(
        function='_cctally_journal:_remove_opened_block',
        sql_fingerprint='DELETE FROM five_hour_blocks WHERE id = ?',
        table='five_hour_blocks',
        keys=('id',),
        predicate='id = ?',
        ordering='',
        selected=(),
        effects='delete',
        classes=('period-keyed',),
        inert_rule=BLOCKS,
    ),
    AccessContract(
        function='_cctally_journal:_remove_opened_block',
        sql_fingerprint='SELECT account_key, five_hour_window_key FROM five_hour_block_openings WHERE id = ?',
        table='five_hour_block_openings',
        keys=('id',),
        predicate='id = ?',
        ordering='',
        selected=('account_key', 'five_hour_window_key'),
        effects='read',
        classes=('period-keyed',),
        inert_rule=BLOCKS,
    ),
    AccessContract(
        function='_cctally_journal:_remove_opened_block',
        sql_fingerprint='SELECT id FROM five_hour_blocks WHERE account_key = ? AND five_hour_window_key = ? AND is_closed = 0 AND journal_id IS NULL',
        table='five_hour_blocks',
        keys=('account_key', 'five_hour_window_key'),
        predicate='account_key = ? AND five_hour_window_key = ? AND is_closed = 0 AND journal_id IS NULL',
        ordering='',
        selected=('id',),
        effects='read',
        classes=('period-keyed',),
        inert_rule=BLOCKS,
    ),
    AccessContract(
        function='_cctally_journal:_remove_opened_block',
        sql_fingerprint='UPDATE five_hour_milestones SET block_id = 0 WHERE account_key = ? AND five_hour_window_key = ?',
        table='five_hour_milestones',
        keys=('account_key', 'five_hour_window_key'),
        predicate='account_key = ? AND five_hour_window_key = ?',
        ordering='',
        selected=(),
        effects='write',
        classes=('period-keyed',),
        inert_rule=BLOCKS,
    ),
    AccessContract(
        function='_cctally_journal:_remove_opened_block',
        sql_fingerprint='dynamic:_cctally_journal:_remove_opened_block#1',
        sql_shape='sha256:4412618cbf5c0995',
        table='dynamic',
        keys=('account_key', 'five_hour_window_key'),
        predicate='account_key = ? AND five_hour_window_key = ? on each `_BLOCK_CHILDREN` table',
        ordering='',
        selected=(),
        effects='delete',
        classes=('period-keyed',),
        inert_rule=BLOCKS,
    ),
    AccessContract(
        function='_cctally_journal:five_hour_windows_touched_by_evt',
        sql_fingerprint='SELECT five_hour_window_key FROM five_hour_blocks WHERE account_key = ? AND is_closed = 0',
        table='five_hour_blocks',
        keys=('account_key',),
        predicate='account_key = ? AND is_closed = 0',
        ordering='',
        selected=('five_hour_window_key',),
        effects='read',
        classes=('cross-period',),
        inert_rule=BLOCKS,
    ),
    AccessContract(
        function='_cctally_record:_insert_five_hour_block_opening',
        sql_fingerprint='INSERT OR IGNORE INTO five_hour_block_openings ( account_key, five_hour_window_key, five_hour_resets_at, block_start_at, first_observed_at_utc, created_at_utc, opening_record_id, creation_kind, five_hour_percent, seven_day_pct_at_block_start, weekly_observation_held, weekly_basis_captured_at_utc ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
        table='five_hour_block_openings',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=BLOCKS,
    ),
    AccessContract(
        function='_cctally_record:maybe_update_five_hour_block',
        sql_fingerprint='UPDATE five_hour_milestones SET block_id = ? WHERE account_key = ? AND five_hour_window_key = ? AND block_id = 0',
        table='five_hour_milestones',
        keys=('account_key', 'five_hour_window_key'),
        predicate='account_key = ? AND five_hour_window_key = ? AND block_id = 0',
        ordering='',
        selected=(),
        effects='write',
        classes=('period-keyed',),
        inert_rule=BLOCKS,
    ),
    # #956 class 1 (spec 4.5): the capture-order open-block end projection
    # and its dirty-window marking and flush. Every site is an exact-key or
    # account-scoped read or write of the five-hour block rollup (BLOCKS), or
    # an exact journal-id lookup (JOURNAL).
    AccessContract(
        function='_cctally_five_hour:store_open_block_accounting',
        sql_fingerprint='DELETE FROM five_hour_block_models WHERE five_hour_window_key = ? AND account_key = ?',
        table='five_hour_block_models',
        keys=('five_hour_window_key', 'account_key'),
        predicate='five_hour_window_key = ? AND account_key = ?',
        ordering='',
        selected=(),
        effects='delete',
        classes=('period-keyed',),
        inert_rule=BLOCKS,
    ),
    AccessContract(
        function='_cctally_five_hour:store_open_block_accounting',
        sql_fingerprint='DELETE FROM five_hour_block_projects WHERE five_hour_window_key = ? AND account_key = ?',
        table='five_hour_block_projects',
        keys=('five_hour_window_key', 'account_key'),
        predicate='five_hour_window_key = ? AND account_key = ?',
        ordering='',
        selected=(),
        effects='delete',
        classes=('period-keyed',),
        inert_rule=BLOCKS,
    ),
    AccessContract(
        function='_cctally_five_hour:store_open_block_accounting',
        sql_fingerprint='INSERT INTO five_hour_block_models ( block_id, five_hour_window_key, model, input_tokens, output_tokens, cache_create_tokens, cache_read_tokens, cost_usd, entry_count, account_key ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
        table='five_hour_block_models',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=BLOCKS,
    ),
    AccessContract(
        function='_cctally_five_hour:store_open_block_accounting',
        sql_fingerprint='INSERT INTO five_hour_block_projects ( block_id, five_hour_window_key, project_path, input_tokens, output_tokens, cache_create_tokens, cache_read_tokens, cost_usd, entry_count, account_key ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
        table='five_hour_block_projects',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=BLOCKS,
    ),
    AccessContract(
        function='_cctally_five_hour:project_open_block_end',
        sql_fingerprint='SELECT * FROM five_hour_blocks WHERE id = ?',
        table='five_hour_blocks',
        keys=('id',),
        predicate='id = ?',
        ordering='',
        selected=('*',),
        effects='read',
        classes=('period-keyed',),
        inert_rule=BLOCKS,
    ),
    AccessContract(
        function='_cctally_five_hour:project_open_block_end',
        sql_fingerprint='SELECT EXISTS ( SELECT 1 FROM week_reset_events WHERE account_key = ? AND unixepoch(effective_reset_at_utc) BETWEEN unixepoch(?) AND unixepoch(?) ) OR EXISTS ( SELECT 1 FROM weekly_usage_snapshots WHERE week_start_at IS NOT NULL AND account_key = ? AND unixepoch(week_start_at) > unixepoch(?) AND unixepoch(week_start_at) <= unixepoch(?) )',
        table='week_reset_events',
        keys=('account_key',),
        predicate='account_key = ? AND unixepoch(effective_reset_at_utc) BETWEEN unixepoch(?) AND unixepoch(?) ) OR EXISTS ( SELECT 1 FROM weekly_usage_snapshots WHERE week_start_at IS NOT NULL AND account_key = ? AND unixepoch(week_start_at) > unixepoch(?) AND unixepoch(week_start_at) <= unixepoch(?) )',
        ordering='',
        selected=('EXISTS ( SELECT 1',),
        effects='read',
        classes=('range-keyed', 'cross-period'),
        inert_rule=BLOCKS,
    ),
    AccessContract(
        function='_cctally_five_hour:project_open_block_end',
        sql_fingerprint='UPDATE five_hour_blocks SET last_observed_at_utc = ?, final_five_hour_percent = ?, seven_day_pct_at_block_end = ?, crossed_seven_day_reset = ?, last_updated_at_utc = ? WHERE id = ? AND is_closed = 0',
        table='five_hour_blocks',
        keys=('id',),
        predicate='id = ? AND is_closed = 0',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=BLOCKS,
    ),
    AccessContract(
        function='_cctally_five_hour:select_open_block_end',
        sql_fingerprint='SELECT unixepoch(captured_at_utc) AS captured_epoch, journal_id, captured_at_utc, five_hour_percent, weekly_percent FROM weekly_usage_snapshots WHERE account_key = ? AND five_hour_window_key = ? AND five_hour_percent IS NOT NULL',
        table='weekly_usage_snapshots',
        keys=('account_key', 'five_hour_window_key'),
        predicate='account_key = ? AND five_hour_window_key = ? AND five_hour_percent IS NOT NULL',
        ordering='',
        selected=('unixepoch(captured_at_utc) AS captured_epoch', 'journal_id', 'captured_at_utc', 'five_hour_percent', 'weekly_percent'),
        effects='read',
        classes=('period-keyed',),
        inert_rule=BLOCKS,
    ),
    AccessContract(
        function='_cctally_journal:five_hour_windows_touched_by_evt',
        sql_fingerprint='SELECT account_key, five_hour_window_key FROM weekly_usage_snapshots WHERE journal_id = ?',
        table='weekly_usage_snapshots',
        keys=('journal_id',),
        predicate='journal_id = ?',
        ordering='',
        selected=('account_key', 'five_hour_window_key'),
        effects='read',
        classes=('period-keyed',),
        inert_rule=JOURNAL,
    ),
    AccessContract(
        function='_cctally_record:_refresh_open_five_hour_block',
        sql_fingerprint='SELECT id, block_start_at, five_hour_resets_at, last_observed_at_utc FROM five_hour_blocks WHERE account_key = ? AND five_hour_window_key = ? AND is_closed = 0',
        table='five_hour_blocks',
        keys=('account_key', 'five_hour_window_key'),
        predicate='account_key = ? AND five_hour_window_key = ? AND is_closed = 0',
        ordering='',
        selected=('id', 'block_start_at', 'five_hour_resets_at', 'last_observed_at_utc'),
        effects='read',
        classes=('period-keyed',),
        inert_rule=BLOCKS,
    ),
    AccessContract(
        function='_cctally_record:mark_account_open_blocks_dirty',
        sql_fingerprint='SELECT five_hour_window_key FROM five_hour_blocks WHERE account_key = ? AND is_closed = 0',
        table='five_hour_blocks',
        keys=('account_key',),
        predicate='account_key = ? AND is_closed = 0',
        ordering='',
        selected=('five_hour_window_key',),
        effects='read',
        classes=('cross-period',),
        inert_rule=BLOCKS,
    ),
    AccessContract(
        function='_cctally_record:maybe_update_five_hour_block',
        sql_fingerprint='INSERT INTO five_hour_blocks ( five_hour_window_key, five_hour_resets_at, block_start_at, first_observed_at_utc, last_observed_at_utc, final_five_hour_percent, seven_day_pct_at_block_start, seven_day_pct_at_block_end, crossed_seven_day_reset, total_input_tokens, total_output_tokens, total_cache_create_tokens, total_cache_read_tokens, total_cost_usd, pricing_provenance_json, is_closed, created_at_utc, last_updated_at_utc, account_key ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?) ON CONFLICT(account_key, five_hour_window_key) DO NOTHING',
        table='five_hour_blocks',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='upsert',
        classes=('singleton',),
        inert_rule=BLOCKS,
    ),
    AccessContract(
        function='_cctally_record:maybe_update_five_hour_block',
        sql_fingerprint='SELECT id, five_hour_window_key FROM five_hour_blocks WHERE is_closed = 0 AND account_key = ? AND (five_hour_window_key < ? OR unixepoch(five_hour_resets_at) < unixepoch(?))',
        table='five_hour_blocks',
        keys=('account_key',),
        predicate='is_closed = 0 AND account_key = ? AND (five_hour_window_key < ? OR unixepoch(five_hour_resets_at) < unixepoch(?))',
        ordering='',
        selected=('id', 'five_hour_window_key'),
        effects='read',
        classes=('range-keyed', 'cross-period'),
        inert_rule=BLOCKS,
    ),
    AccessContract(
        function='_cctally_record:_flag_blocks_spanning_week_resets',
        sql_fingerprint='UPDATE five_hour_blocks SET crossed_seven_day_reset = 1 WHERE crossed_seven_day_reset = 0 AND account_key = ? AND (is_closed = 0 OR journal_id IS NULL) AND ( EXISTS ( SELECT 1 FROM week_reset_events e WHERE e.account_key = five_hour_blocks.account_key AND unixepoch(e.effective_reset_at_utc) BETWEEN unixepoch(five_hour_blocks.block_start_at) AND unixepoch(five_hour_blocks.last_observed_at_utc) ) OR EXISTS ( SELECT 1 FROM weekly_usage_snapshots ws WHERE ws.week_start_at IS NOT NULL AND ws.account_key = five_hour_blocks.account_key AND unixepoch(ws.week_start_at) > unixepoch(five_hour_blocks.block_start_at) AND unixepoch(ws.week_start_at) <= unixepoch(five_hour_blocks.last_observed_at_utc) ) )',
        table='five_hour_blocks',
        keys=('account_key',),
        predicate='crossed_seven_day_reset = 0 AND account_key = ? AND (is_closed = 0 OR journal_id IS NULL) AND ( EXISTS ( SELECT 1 FROM week_reset_events e WHERE e.account_key = five_hour_blocks.account_key AND unixepoch(e.effective_reset_at_utc) BETWEEN unixepoch(five_hour_blocks.block_start_at) AND unixepoch(five_hour_blocks.last_observed_at_utc) ) OR EXISTS ( SELECT 1 FROM weekly_usage_snapshots ws WHERE ws.week_start_at IS NOT NULL AND ws.account_key = five_hour_blocks.account_key AND unixepoch(ws.week_start_at) > unixepoch(five_hour_blocks.block_start_at) AND unixepoch(ws.week_start_at) <= unixepoch(five_hour_blocks.last_observed_at_utc) ) )',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton', 'range-keyed'),
        inert_rule=BLOCKS,
    ),
    AccessContract(
        function='_cctally_record:maybe_update_five_hour_block',
        sql_fingerprint='UPDATE five_hour_blocks SET is_closed = 1, last_updated_at_utc = ? WHERE five_hour_window_key = ? AND account_key = ? AND is_closed = 0 AND unixepoch(five_hour_resets_at) < unixepoch(?)',
        table='five_hour_blocks',
        keys=('five_hour_window_key', 'account_key'),
        predicate='five_hour_window_key = ? AND account_key = ? AND is_closed = 0 AND unixepoch(five_hour_resets_at) < unixepoch(?)',
        ordering='',
        selected=(),
        effects='write',
        classes=('period-keyed', 'range-keyed'),
        inert_rule=BLOCKS,
    ),
    AccessContract(
        function='_cctally_record:maybe_update_five_hour_block',
        sql_fingerprint='UPDATE five_hour_blocks SET is_closed = 1, last_updated_at_utc = ? WHERE id = ? AND is_closed = 0',
        table='five_hour_blocks',
        keys=('id',),
        predicate='id = ? AND is_closed = 0',
        ordering='',
        selected=(),
        effects='write',
        classes=('period-keyed',),
        inert_rule=BLOCKS,
    ),
    AccessContract(
        function='_cctally_record:maybe_update_five_hour_block',
        sql_fingerprint='UPDATE five_hour_milestones SET alerted_at = ? WHERE five_hour_window_key = ? AND percent_threshold = ? AND reset_event_id = ? AND account_key = ? AND alerted_at IS NULL',
        table='five_hour_milestones',
        keys=('five_hour_window_key', 'percent_threshold', 'reset_event_id', 'account_key'),
        predicate='five_hour_window_key = ? AND percent_threshold = ? AND reset_event_id = ? AND account_key = ? AND alerted_at IS NULL',
        ordering='',
        selected=(),
        effects='write',
        classes=('period-keyed',),
        inert_rule=BLOCKS,
    ),
    AccessContract(
        function='_cctally_record:resolve_five_hour_reset_event',
        sql_fingerprint='SELECT detected_at_utc, effective_reset_at_utc, id, prior_percent, post_percent FROM five_hour_reset_events WHERE five_hour_window_key = ? AND account_key = ?',
        table='five_hour_reset_events',
        keys=('five_hour_window_key', 'account_key'),
        predicate='five_hour_window_key = ? AND account_key = ?',
        ordering='',
        selected=('detected_at_utc', 'effective_reset_at_utc', 'id', 'prior_percent', 'post_percent'),
        effects='read',
        classes=('period-keyed',),
        inert_rule=None,
    ),
    # #943 T3 (spec 4.7): the boundary resolver's companion lookup, by the
    # selected credit's natural key; the caller accepts the boundary only
    # when its `credit_revision` equals the credit's revision.
    AccessContract(
        function='_cctally_record:_five_hour_credit_companion',
        sql_fingerprint='SELECT boundary_at_utc, credit_revision FROM five_hour_credit_boundaries WHERE account_key = ? AND five_hour_window_key = ? AND effective_reset_at_utc = ?',
        table='five_hour_credit_boundaries',
        keys=('account_key', 'five_hour_window_key', 'effective_reset_at_utc'),
        predicate='account_key = ? AND five_hour_window_key = ? AND effective_reset_at_utc = ?',
        ordering='',
        selected=('boundary_at_utc', 'credit_revision'),
        effects='read',
        classes=('period-keyed',),
        inert_rule=None,
    ),
    # #1232 (spec 3.1): the coverage wait's own token and the index identity
    # every token starts with, both split out of `_tokens_from` with their SQL
    # unchanged.
    AccessContract(
        function='_cctally_statusline:_coverage_token',
        sql_fingerprint='SELECT segment, offset, applied_segment, applied_offset FROM journal_cursor WHERE id = 1',
        table='journal_cursor',
        keys=(),
        predicate='id = 1',
        ordering='',
        selected=('segment', 'offset', 'applied_segment', 'applied_offset'),
        effects='read',
        classes=('cross-period',),
        inert_rule=WAIT,
    ),
    AccessContract(
        function='_cctally_statusline:_index_identity',
        sql_fingerprint='SELECT record_path, started_at_utc, stamped_at_utc FROM stats_publication_stamp ORDER BY rowid',
        table='stats_publication_stamp',
        keys=(),
        predicate='',
        ordering='rowid',
        selected=('record_path', 'started_at_utc', 'stamped_at_utc'),
        effects='read',
        classes=('cross-period',),
        inert_rule=WAIT,
    ),
    AccessContract(
        function='_cctally_statusline:_tokens_from',
        sql_fingerprint='SELECT segment, offset, applied_segment, applied_offset FROM journal_cursor WHERE id = 1',
        table='journal_cursor',
        keys=(),
        predicate='id = 1',
        ordering='',
        selected=('segment', 'offset', 'applied_segment', 'applied_offset'),
        effects='read',
        classes=('cross-period',),
        inert_rule=WAIT,
    ),
    AccessContract(
        function='_cctally_statusline:_tokens_from',
        sql_fingerprint='dynamic:_cctally_statusline:_tokens_from#1',
        # #1232 re-pin, reviewed: only the producer's own body changed. The
        # index identity and the digest moved to helpers and a coverage wait
        # returns before this site, so it now runs for fewer reasons; its
        # tables, predicate, columns and parameter are unchanged.
        sql_shape='sha256:407ce9ba344d9643',
        table='dynamic',
        keys=(),
        predicate='dynamic SQL',
        ordering='',
        selected=(),
        effects='read',
        classes=('cross-period',),
        inert_rule=WAIT,
    ),
    AccessContract(
        function='_cctally_store:apply_connection_policy',
        sql_fingerprint='dynamic:_cctally_store:apply_connection_policy#1',
        sql_shape='sha256:1c25e1344c04db44',
        table='dynamic',
        keys=(),
        predicate='dynamic SQL',
        ordering='',
        selected=(),
        effects='read',
        classes=('cross-period',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_store:apply_connection_policy',
        sql_fingerprint='dynamic:_cctally_store:apply_connection_policy#2',
        sql_shape='sha256:32c028acaaf363ab',
        table='dynamic',
        keys=(),
        predicate='dynamic SQL',
        ordering='',
        selected=(),
        effects='read',
        classes=('cross-period',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_store:apply_connection_policy',
        sql_fingerprint='dynamic:_cctally_store:apply_connection_policy#3',
        sql_shape='sha256:2f23eec2c9c63bb2',
        table='dynamic',
        keys=(),
        predicate='dynamic SQL',
        ordering='',
        selected=(),
        effects='read',
        classes=('cross-period',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_store:apply_policy',
        sql_fingerprint='dynamic:_cctally_store:apply_policy#1',
        sql_shape='sha256:f14edcbecbaa2e1d',
        table='dynamic',
        keys=(),
        predicate='dynamic SQL',
        ordering='',
        selected=(),
        effects='read',
        classes=('cross-period',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_store:apply_policy',
        sql_fingerprint='dynamic:_cctally_store:apply_policy#2',
        sql_shape='sha256:492dde2a4628ee0f',
        table='dynamic',
        keys=(),
        predicate='dynamic SQL',
        ordering='',
        selected=(),
        effects='read',
        classes=('cross-period',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_store:apply_writer_temp_store',
        sql_fingerprint='dynamic:_cctally_store:apply_writer_temp_store#1',
        sql_shape='sha256:37cd251c8e8e9040',
        table='dynamic',
        keys=(),
        predicate='dynamic SQL',
        ordering='',
        selected=(),
        effects='read',
        classes=('cross-period',),
        inert_rule=MAINT,
    ),
    # #997 T-A1 (spec D1, D6): the disposable scratch policy applied to the
    # completion replay copies, the owed-outputs predecessor and the rederive
    # scratch, never to a published index. It probes for the usage table and,
    # when present, creates the three partial `replay_usage_*` indexes on that
    # scratch (`_REPLAY_SCRATCH_INDEXES`, the dynamic site). Both run on a
    # private scratch before its replay, never inside a live automatic
    # decision; an index changes no result set, and the order-insensitivity of
    # every statement it can serve is audited in the #997 plan's appendix and
    # pinned by `tests/test_997_replay_indexes.py`.
    AccessContract(
        function='_cctally_store:apply_disposable_scratch_policy',
        sql_fingerprint="SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'weekly_usage_snapshots'",
        table='weekly_usage_snapshots',
        keys=(),
        predicate="type = 'table' AND name = 'weekly_usage_snapshots'",
        ordering='',
        selected=('1',),
        effects='read',
        classes=('cross-period',),
        inert_rule=MAINT,
    ),
    # #1003 D2 (base bfc595fe9): the policy's own page-cache pragma,
    # `PRAGMA cache_size=-{DISPOSABLE_SCRATCH_CACHE_SIZE_KIB}` (64 MiB), is
    # now the first dynamic site, so the replay-index loop moved to #2 with
    # its contract and shape unchanged apart from the producer (and the
    # constant the producer now names). The pragma sets the private scratch
    # connection's cache, before its replay, beside the static
    # `journal_mode=MEMORY` and `synchronous=OFF` pragmas of the same policy;
    # it reads and writes no table and changes no result set, and it never
    # runs on a published index or inside a live automatic decision.
    AccessContract(
        function='_cctally_store:apply_disposable_scratch_policy',
        sql_fingerprint='dynamic:_cctally_store:apply_disposable_scratch_policy#1',
        sql_shape='sha256:2260b6be0f086524',
        table='dynamic',
        keys=(),
        predicate='dynamic PRAGMA cache_size on the disposable scratch connection; no table',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_store:apply_disposable_scratch_policy',
        sql_fingerprint='dynamic:_cctally_store:apply_disposable_scratch_policy#2',
        sql_shape='sha256:94c0a37bd46dce8c',
        table='dynamic',
        keys=(),
        predicate='dynamic SQL',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_sync_week:_cmd_sync_week_via_ingest',
        sql_fingerprint='SELECT id, week_start_date, week_end_date, week_start_at, week_end_at, range_start_iso, range_end_iso, cost_usd, mode FROM weekly_cost_snapshots WHERE journal_id LIKE ? ORDER BY id DESC LIMIT 1',
        table='weekly_cost_snapshots',
        keys=(),
        predicate='journal_id LIKE ?',
        ordering='id DESC',
        selected=('id', 'week_start_date', 'week_end_date', 'week_start_at', 'week_end_at', 'range_start_iso', 'range_end_iso', 'cost_usd', 'mode'),
        effects='read',
        classes=('cross-period',),
        inert_rule=Q7,
    ),
    AccessContract(
        function='_cctally_weekrefs:_apply_reset_events_to_weekrefs',
        sql_fingerprint='dynamic:_cctally_weekrefs:_apply_reset_events_to_weekrefs#1',
        sql_shape='sha256:ef62f4486cc766b0',
        table='dynamic',
        keys=(),
        predicate='dynamic SQL',
        ordering='',
        selected=(),
        effects='read',
        classes=('cross-period',),
        inert_rule=Q7,
    ),
    AccessContract(
        # #825/#832 fix round C (CD2-003): the canonical weekly boundary is
        # NOT a cost-only read: `_usage_snapshot_columns` stamps the returned
        # `week_start_at`/`week_end_at` into the accepted usage snapshot a
        # strict decision reads. The account predicate is spliced in (an
        # `account_key` is always supplied on this path), so the site is
        # dynamic; its contract is the real one, held by `sql_shape`.
        function='_cctally_weekrefs:_get_canonical_boundary_for_date',
        sql_fingerprint='dynamic:_cctally_weekrefs:_get_canonical_boundary_for_date#1',
        sql_shape='sha256:8e47b9024179d8d0',
        table='weekly_usage_snapshots',
        keys=('week_start_date', 'account_key'),
        predicate="week_start_date = ? AND week_start_at IS NOT NULL AND week_start_at != '' AND week_end_at IS NOT NULL AND week_end_at != '' AND account_key = ?",
        ordering='captured_at_utc ASC, id ASC',
        selected=('week_start_at', 'week_end_at'),
        effects='read',
        classes=('period-keyed',),
        inert_rule=None,
    ),
    AccessContract(
        function='_cctally_weekrefs:_week_ref_has_reset_event',
        sql_fingerprint='dynamic:_cctally_weekrefs:_week_ref_has_reset_event#1',
        sql_shape='sha256:5087166fa6bd0e2e',
        table='dynamic',
        keys=(),
        predicate='dynamic SQL',
        ordering='',
        selected=(),
        effects='read',
        classes=('cross-period',),
        inert_rule=Q7,
    ),
    # #1094: the conversation FTS tokenizer-integrity kernel, reached from
    # `sync_cache` through `_cctally_cache._consume_title_fts` (its title-index
    # rebuild goes through `conversation_fts_command`). Every site works on
    # conversations.db or a private `:memory:` connection, never stats.db;
    # their literal statements (the `sqlite_temp_master` guard-trigger reads,
    # `dbstat` and content-table byte counts) name no stats table, so only
    # these dynamic sites carry contracts.
    AccessContract(
        function='_lib_conversation_fts_integrity:_probe_digest',
        sql_fingerprint='dynamic:_lib_conversation_fts_integrity:_probe_digest#1',
        sql_shape='sha256:f8af4ee2de69c5a7',
        table='dynamic',
        keys=(),
        predicate=('dynamic SQL: `CREATE VIRTUAL TABLE p USING fts5(...)` '
                   '(with the caller\'s tokenize argument) on a private '
                   '`:memory:` connection the probe opens and closes; never '
                   'stats.db'),
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=CONVERSATION_FTS,
    ),
    AccessContract(
        function='_lib_conversation_fts_integrity:conversation_fts_command',
        sql_fingerprint='dynamic:_lib_conversation_fts_integrity:conversation_fts_command#1',
        sql_shape='sha256:f48213bca1bb3b08',
        table='dynamic',
        keys=(),
        predicate=('dynamic SQL: `INSERT INTO {table}({table}) VALUES(?)`, an '
                   'FTS5 command (`rebuild` or `delete-all`) over a whole '
                   'conversations.db search index, in the write transaction '
                   'that first runs `retract_unless_listed`; never stats.db'),
        ordering='',
        selected=(),
        effects='write',
        classes=('cross-period',),
        inert_rule=CONVERSATION_FTS,
    ),
    AccessContract(
        function='_lib_conversation_fts_integrity:retract_unless_listed',
        sql_fingerprint='dynamic:_lib_conversation_fts_integrity:retract_unless_listed#1',
        sql_shape='sha256:71c41845a94ff913',
        table='dynamic',
        keys=('key',),
        predicate=('dynamic SQL: `SELECT <retraction condition>`, whether '
                   'conversations.db `cache_meta` lacks this build\'s row and '
                   'holds any build row (the key range after '
                   '`BUILD_ROW_PREFIX`); never stats.db'),
        ordering='',
        selected=('retraction condition',),
        effects='read',
        classes=('singleton',),
        inert_rule=CONVERSATION_FTS,
    ),
    AccessContract(
        function='_lib_conversation_fts_integrity:retract_unless_listed',
        sql_fingerprint='dynamic:_lib_conversation_fts_integrity:retract_unless_listed#2',
        sql_shape='sha256:9192368ef342e7a5',
        table='dynamic',
        keys=('key',),
        predicate=('dynamic SQL: `_DELETE_BUILD_ROWS_SQL`, deletes every '
                   'conversations.db `cache_meta` build row (the key range '
                   'after `BUILD_ROW_PREFIX`); never stats.db'),
        ordering='',
        selected=(),
        effects='delete',
        classes=('singleton',),
        inert_rule=CONVERSATION_FTS,
    ),
    AccessContract(
        function='_lib_conversation_fts_integrity:retract_unless_listed',
        sql_fingerprint='dynamic:_lib_conversation_fts_integrity:retract_unless_listed#3',
        sql_shape='sha256:55282268e7dac9b4',
        table='dynamic',
        keys=('key',),
        predicate=('dynamic SQL: `INSERT OR REPLACE INTO cache_meta(key, '
                   'value)`, the conversations.db invalidation row '
                   '(`INVALIDATED_KEY`, the build key and the UTC time); never '
                   'stats.db'),
        ordering='',
        selected=(),
        effects='upsert',
        classes=('singleton',),
        inert_rule=CONVERSATION_FTS,
    ),
    AccessContract(
        function='_lib_five_hour:latest_five_hour_reading',
        sql_fingerprint='dynamic:_lib_five_hour:latest_five_hour_reading#1',
        sql_shape='sha256:c61db33f7457ea09',
        table='weekly_usage_snapshots',
        keys=('week_start_date', 'account_key'),
        predicate=('latest five-hour reading of ONE week date key and account '
                   '(the no-change ingest derivation, #825/#832 spec 4.7 '
                   'revision 7)'),
        ordering='captured_at_utc DESC, id DESC',
        selected=('id', 'account_key', 'captured_at_utc', 'five_hour_percent',
                  'five_hour_resets_at', 'five_hour_window_key',
                  'weekly_observation_held'),
        effects='read',
        classes=('period-keyed',),
        inert_rule=None,
    ),
    # #1050 T2: the content-revision kernel's installer (spec 4.3), reached
    # from every `open_db` path. Each statement creates, seeds or repairs the
    # kernel's own objects under the open-time maintenance guard; none is read
    # by a detector decision.
    AccessContract(
        function='_lib_stats_content_revision:_inspect',
        sql_fingerprint='SELECT singleton, format_version, domain_generation, seq FROM stats_content_revision LIMIT 2',
        table='stats_content_revision',
        keys=('singleton',),
        predicate='',
        ordering='',
        selected=('singleton', 'format_version', 'domain_generation', 'seq'),
        effects='read',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_lib_stats_content_revision:_install',
        sql_fingerprint='CREATE INDEX idx_five_hour_milestones_usage_snapshot_id ON five_hour_milestones(usage_snapshot_id)',
        table='five_hour_milestones',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_lib_stats_content_revision:_install',
        sql_fingerprint='CREATE TABLE stats_content_revision (singleton INTEGER PRIMARY KEY CHECK (singleton = 1), format_version INTEGER NOT NULL CHECK (format_version >= 1), domain_generation INTEGER NOT NULL DEFAULT 0 CHECK (domain_generation >= 0), seq INTEGER NOT NULL DEFAULT 0 CHECK (seq >= 0))',
        table='stats_content_revision',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_lib_stats_content_revision:_install',
        sql_fingerprint="CREATE TABLE stats_content_revision_scopes (kind TEXT NOT NULL CHECK (kind IN ('cohort', 'bucket', 'block', 'reset_point')), account_key TEXT NOT NULL, scope_key TEXT NOT NULL, start_epoch INTEGER, end_epoch INTEGER, revision INTEGER NOT NULL, PRIMARY KEY (kind, account_key, scope_key))",
        table='stats_content_revision_scopes',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_lib_stats_content_revision:_install',
        sql_fingerprint='INSERT INTO stats_content_revision (singleton, format_version, domain_generation, seq) VALUES (1, ?, 0, 0)',
        table='stats_content_revision',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_lib_stats_content_revision:_install',
        sql_fingerprint='UPDATE stats_content_revision SET format_version = ?, domain_generation = ?, seq = ? WHERE singleton = 1',
        table='stats_content_revision',
        keys=('singleton',),
        predicate='singleton = 1',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    # Reviewed re-pin (#1145 S2 T2, base 17459c721), for _lib_stats_content_revision:_install#1.
    # Changed: only the binding `TRACKED_TABLES`, whose
    # `budget_milestones` owner predicate becomes `vendor = 'claude'` (was
    # `vendor <> 'codex'`), so the installed triggers stop treating an
    # Antigravity budget latch as Claude content. The site installs the same
    # kernel objects for the same tables at open, never inside a live
    # decision; its table selection, keys, ordering, selected columns,
    # execution condition and write effect are unchanged, so the contract and
    # its MAINT inert rule stand.
    AccessContract(
        function='_lib_stats_content_revision:_install',
        sql_fingerprint='dynamic:_lib_stats_content_revision:_install#1',
        sql_shape='sha256:d7dc41e3f427e86c',
        table='dynamic',
        keys=(),
        predicate='dynamic SQL',
        ordering='',
        selected=(),
        effects='read',
        classes=('cross-period',),
        inert_rule=MAINT,
    ),
    # Reviewed re-pin (#1145 S2 T2, base 17459c721), for _lib_stats_content_revision:_install#2.
    # Changed: only the binding `TRACKED_TABLES`, whose
    # `budget_milestones` owner predicate becomes `vendor = 'claude'` (was
    # `vendor <> 'codex'`), so the installed triggers stop treating an
    # Antigravity budget latch as Claude content. The site installs the same
    # kernel objects for the same tables at open, never inside a live
    # decision; its table selection, keys, ordering, selected columns,
    # execution condition and write effect are unchanged, so the contract and
    # its MAINT inert rule stand.
    AccessContract(
        function='_lib_stats_content_revision:_install',
        sql_fingerprint='dynamic:_lib_stats_content_revision:_install#2',
        sql_shape='sha256:d835e4f18fdea17c',
        table='dynamic',
        keys=(),
        predicate='dynamic SQL',
        ordering='',
        selected=(),
        effects='read',
        classes=('cross-period',),
        inert_rule=MAINT,
    ),
    # Reviewed re-pin (#1145 S2 T2, base 17459c721), for _lib_stats_content_revision:_install#3.
    # Changed: only the binding `TRACKED_TABLES`, whose
    # `budget_milestones` owner predicate becomes `vendor = 'claude'` (was
    # `vendor <> 'codex'`), so the installed triggers stop treating an
    # Antigravity budget latch as Claude content. The site installs the same
    # kernel objects for the same tables at open, never inside a live
    # decision; its table selection, keys, ordering, selected columns,
    # execution condition and write effect are unchanged, so the contract and
    # its MAINT inert rule stand.
    AccessContract(
        function='_lib_stats_content_revision:_install',
        sql_fingerprint='dynamic:_lib_stats_content_revision:_install#3',
        sql_shape='sha256:9d56eaba25d36e79',
        table='dynamic',
        keys=(),
        predicate='dynamic SQL',
        ordering='',
        selected=(),
        effects='read',
        classes=('cross-period',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_lib_stats_content_revision:ensure_stats_content_revision',
        sql_fingerprint='dynamic:_lib_stats_content_revision:ensure_stats_content_revision#1',
        sql_shape='sha256:7451a814fc141b51',
        table='dynamic',
        keys=(),
        predicate='dynamic SQL',
        ordering='',
        selected=(),
        effects='read',
        classes=('cross-period',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_lib_stats_content_revision:ensure_stats_content_revision',
        sql_fingerprint='dynamic:_lib_stats_content_revision:ensure_stats_content_revision#2',
        sql_shape='sha256:b312dbf76e573326',
        table='dynamic',
        keys=(),
        predicate='dynamic SQL',
        ordering='',
        selected=(),
        effects='read',
        classes=('cross-period',),
        inert_rule=MAINT,
    ),
    # #1050 T3: the identical child-set check of the open-block projection
    # and the block-close fold/convergence. `SELECT * FROM {table}` over
    # `CHILD_TABLES` (the two five-hour block child tables) by the exact
    # window, and account when the caller's DELETE names one: the same
    # period-keyed rows the caller would replace, read only to skip a
    # rewrite that would store identical rows (BLOCKS).
    # Reviewed re-pin (#1050 T3 fix, base 7602973ef): only the binding
    # `_CHILD_COLUMNS` changed, dropping its `ORDER BY cid` as above; this
    # site's table set, keys, predicate and read-only effect are unchanged.
    AccessContract(
        function='_lib_stats_content_revision:child_set_unchanged',
        sql_fingerprint='dynamic:_lib_stats_content_revision:child_set_unchanged#1',
        sql_shape='sha256:2ff8bd5b011e00b5',
        table='dynamic',
        keys=('five_hour_window_key', 'account_key'),
        predicate='dynamic SQL',
        ordering='',
        selected=(),
        effects='read',
        classes=('period-keyed',),
        inert_rule=BLOCKS,
    ),
    # #862: the read-model arming probe, reached from `sync_cache` through
    # `_cctally_cache._prune_accounting_feed` and the owner's `prune_feed`.
    # `SELECT {_RM_ARMED}` is the module constant `EXISTS (SELECT 1 FROM
    # schema_migrations WHERE name = '054_accounting_read_models') AND EXISTS
    # (SELECT 1 FROM cache_meta WHERE key = 'accounting_feed_armed')`, run on
    # the cache.db connection the writer holds; it is dynamic only because
    # the statement is built from that constant. It reads two singleton
    # existence facts and never stats.db.
    # Reviewed re-pin (#1195, base 0272d81a4; ee1ea5f76476f3f0 ->
    # 3ee918551edcb318). Only the producer changed: its
    # `sqlite3.OperationalError` handler now re-raises a classified busy while
    # `_cctally_db.CLAUDE_BUSY_SCOPE` is set, because inside the Claude sync a
    # busy store is not a disarmed one. The handler still returns False for
    # every other error and outside the sync. The statement, its two existence
    # facts, the connection, the parameters and the read-only effect are
    # unchanged.
    AccessContract(
        function='_cctally_db:accounting_feed_armed',
        sql_fingerprint='dynamic:_cctally_db:accounting_feed_armed#1',
        sql_shape='sha256:3ee918551edcb318',
        table='dynamic',
        keys=(),
        predicate=('dynamic SQL: `SELECT EXISTS (SELECT 1 FROM '
                   "schema_migrations WHERE name = '054_accounting_read_models')"
                   ' AND EXISTS (SELECT 1 FROM cache_meta WHERE key = '
                   "'accounting_feed_armed')` on a cache.db connection; never "
                   'stats.db'),
        ordering='',
        selected=(),
        effects='read',
        classes=('singleton',),
        inert_rule=READ_MODEL_FEED,
    ),
    # #876: the five-hour window-end close. Its reads are account-scoped or
    # exact-key reads of the block rollup, its openings and the two new
    # tables; none of them reaches a detector (CLOSE_RULE, BLOCKS).
    AccessContract(
        function='_cctally_core:open_db',
        sql_fingerprint='CREATE TABLE IF NOT EXISTS five_hour_close_rule ( id INTEGER PRIMARY KEY CHECK (id = 1), observation_id TEXT NOT NULL )',
        table='five_hour_close_rule',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_core:open_db',
        sql_fingerprint='CREATE TABLE IF NOT EXISTS five_hour_block_members ( block_id INTEGER PRIMARY KEY, width INTEGER NOT NULL, count INTEGER NOT NULL, fingerprint BLOB NOT NULL, requests BLOB NOT NULL )',
        table='five_hour_block_members',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=MAINT,
    ),
    AccessContract(
        function='_cctally_five_hour_close:project_close_rule',
        sql_fingerprint='INSERT OR IGNORE INTO five_hour_close_rule (id, observation_id) VALUES (1, ?)',
        table='five_hour_close_rule',
        keys=(),
        predicate='',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=CLOSE_RULE,
    ),
    AccessContract(
        function='_cctally_five_hour_close:close_rule_active',
        sql_fingerprint='SELECT 1 FROM five_hour_close_rule',
        table='five_hour_close_rule',
        keys=(),
        predicate='',
        ordering='',
        selected=('1',),
        effects='read',
        classes=('singleton',),
        inert_rule=CLOSE_RULE,
    ),
    AccessContract(
        function='_cctally_five_hour_close:reading_boundary',
        sql_fingerprint='SELECT unixepoch(five_hour_resets_at) FROM five_hour_blocks WHERE account_key = ? AND five_hour_window_key = ?',
        table='five_hour_blocks',
        keys=('account_key', 'five_hour_window_key'),
        predicate='account_key = ? AND five_hour_window_key = ?',
        ordering='',
        selected=('unixepoch(five_hour_resets_at)',),
        effects='read',
        classes=('period-keyed',),
        inert_rule=CLOSE_RULE,
    ),
    AccessContract(
        function='_cctally_five_hour_close:reading_boundary',
        sql_fingerprint='SELECT MIN(unixepoch(first_observed_at_utc)) FROM five_hour_block_openings WHERE account_key = ? AND five_hour_window_key > ?',
        table='five_hour_block_openings',
        keys=('account_key',),
        predicate='account_key = ? AND five_hour_window_key > ?',
        ordering='',
        selected=('MIN(unixepoch(first_observed_at_utc))',),
        effects='read',
        classes=('range-keyed',),
        inert_rule=CLOSE_RULE,
    ),
    AccessContract(
        function='_cctally_journal:_usage_snapshot_fold_decision',
        sql_fingerprint='SELECT five_hour_percent FROM weekly_usage_snapshots WHERE week_start_date = ? AND account_key = ? AND unixepoch(captured_at_utc) < ? ORDER BY captured_at_utc DESC, id DESC LIMIT 1',
        table='weekly_usage_snapshots',
        keys=('week_start_date', 'account_key'),
        predicate='week_start_date = ? AND account_key = ? AND unixepoch(captured_at_utc) < ?',
        ordering='captured_at_utc DESC, id DESC',
        selected=('five_hour_percent',),
        effects='read',
        classes=('period-keyed', 'range-keyed'),
        inert_rule=JOURNAL,
    ),
    AccessContract(
        function='_cctally_five_hour_close:held_requests',
        sql_fingerprint='SELECT b.id, b.five_hour_window_key, m.width, m.fingerprint, CASE WHEN m.block_id IS NULL THEN b.pricing_provenance_json END FROM five_hour_blocks b LEFT JOIN five_hour_block_members m ON m.block_id = b.id WHERE b.account_key = ? AND b.is_closed = 1 AND b.five_hour_window_key != ? AND b.five_hour_window_key >= ? AND (? IS NULL OR unixepoch(b.five_hour_resets_at) >= ?) AND (m.block_id IS NOT NULL OR instr(b.pricing_provenance_json, ?) > 0)',
        table='five_hour_blocks',
        keys=('account_key',),
        predicate='b.account_key = ? AND b.is_closed = 1 AND b.five_hour_window_key != ? AND b.five_hour_window_key >= ? AND (? IS NULL OR unixepoch(b.five_hour_resets_at) >= ?) AND (m.block_id IS NOT NULL OR instr(b.pricing_provenance_json, ?) > 0)',
        ordering='',
        selected=('b.id', 'b.five_hour_window_key', 'm.width', 'm.fingerprint', 'CASE WHEN m.block_id IS NULL THEN b.pricing_provenance_json END'),
        effects='read',
        classes=('range-keyed', 'cross-period'),
        inert_rule=BLOCKS,
    ),
    AccessContract(
        function='_cctally_five_hour_close:held_requests',
        sql_fingerprint='SELECT requests FROM five_hour_block_members WHERE block_id = ?',
        table='five_hour_block_members',
        keys=('block_id',),
        predicate='block_id = ?',
        ordering='',
        selected=('requests',),
        effects='read',
        classes=('period-keyed',),
        inert_rule=BLOCKS,
    ),
    AccessContract(
        function='_cctally_five_hour_close:replace_block_members',
        sql_fingerprint='DELETE FROM five_hour_block_members WHERE block_id = ?',
        table='five_hour_block_members',
        keys=('block_id',),
        predicate='block_id = ?',
        ordering='',
        selected=(),
        effects='delete',
        classes=('period-keyed',),
        inert_rule=BLOCKS,
    ),
    AccessContract(
        function='_cctally_five_hour_close:replace_block_members',
        sql_fingerprint='INSERT INTO five_hour_block_members (block_id, width, count, fingerprint, requests) VALUES (?, ?, ?, ?, ?) ON CONFLICT(block_id) DO UPDATE SET width = excluded.width, count = excluded.count, fingerprint = excluded.fingerprint, requests = excluded.requests',
        table='five_hour_block_members',
        keys=('block_id',),
        predicate='',
        ordering='',
        selected=(),
        effects='upsert',
        classes=('period-keyed',),
        inert_rule=BLOCKS,
    ),
    # #876 T5: a retained window-end close landing in a rederive's or a
    # completion's private scratch, on the one block its record names.
    AccessContract(
        function='_cctally_five_hour_close:apply_retained_close',
        sql_fingerprint='SELECT id FROM five_hour_blocks WHERE account_key = ? AND five_hour_window_key = ? AND is_closed = 0',
        table='five_hour_blocks',
        keys=('account_key', 'five_hour_window_key'),
        predicate='account_key = ? AND five_hour_window_key = ? AND is_closed = 0',
        ordering='',
        selected=('id',),
        effects='read',
        classes=('period-keyed',),
        inert_rule=BLOCKS,
    ),
    AccessContract(
        function='_cctally_five_hour_close:apply_retained_close',
        sql_fingerprint='UPDATE five_hour_blocks SET is_closed = 1, last_updated_at_utc = ?, total_input_tokens = ?, total_output_tokens = ?, total_cache_create_tokens = ?, total_cache_read_tokens = ?, total_cost_usd = ?, pricing_provenance_json = ? WHERE id = ?',
        table='five_hour_blocks',
        keys=('id',),
        predicate='id = ?',
        ordering='',
        selected=(),
        effects='write',
        classes=('period-keyed',),
        inert_rule=BLOCKS,
    ),
    AccessContract(
        function='_cctally_five_hour_close:_close_owed_through',
        sql_fingerprint='SELECT DISTINCT account_key FROM five_hour_blocks WHERE is_closed = 0 AND unixepoch(five_hour_resets_at) + ? <= ?',
        table='five_hour_blocks',
        keys=(),
        predicate='is_closed = 0 AND unixepoch(five_hour_resets_at) + ? <= ?',
        ordering='',
        selected=('DISTINCT account_key',),
        effects='read',
        classes=('range-keyed', 'cross-period'),
        inert_rule=BLOCKS,
    ),
    AccessContract(
        function='_cctally_record:maybe_update_five_hour_block',
        sql_fingerprint='SELECT id, five_hour_window_key FROM five_hour_blocks WHERE is_closed = 0 AND account_key = ? AND five_hour_window_key < ? AND NOT EXISTS ( SELECT 1 FROM five_hour_block_openings AS o WHERE o.account_key = five_hour_blocks.account_key AND o.five_hour_window_key = five_hour_blocks.five_hour_window_key)',
        table='five_hour_blocks',
        keys=('account_key',),
        predicate='is_closed = 0 AND account_key = ? AND five_hour_window_key < ? AND NOT EXISTS ( SELECT 1 FROM five_hour_block_openings AS o WHERE o.account_key = five_hour_blocks.account_key AND o.five_hour_window_key = five_hour_blocks.five_hour_window_key)',
        ordering='',
        selected=('id', 'five_hour_window_key'),
        effects='read',
        classes=('range-keyed', 'cross-period'),
        inert_rule=BLOCKS,
    ),
    AccessContract(
        function='_cctally_five_hour:store_open_block_accounting',
        sql_fingerprint='UPDATE five_hour_blocks SET total_input_tokens = ?, total_output_tokens = ?, total_cache_create_tokens = ?, total_cache_read_tokens = ?, total_cost_usd = ?, pricing_provenance_json = ? WHERE id = ? AND is_closed = 0',
        table='five_hour_blocks',
        keys=('id',),
        predicate='id = ? AND is_closed = 0',
        ordering='',
        selected=(),
        effects='write',
        classes=('singleton',),
        inert_rule=BLOCKS,
    ),
)


def non_inert_cross_period(registry=None) -> "tuple[AccessContract, ...]":
    """Every registered cross-period READ without an inert rule."""
    entries = REGISTRY if registry is None else registry
    return tuple(c for c in entries
                 if "cross-period" in c.classes and c.effects == "read"
                 and c.inert_rule is None)
