# `cctally db`

Migration / DB-management subcommand. Fourteen actions: `status`, `skip`,
`unskip`, `unblock`, `rebuild`, `rederive`, `journal-repair`, `recover`, `repair`,
`backup`, `checkpoint`, `prune`, `vacuum`, and `reindex-search`.

## Synopsis

```
cctally db status [--json]
cctally db skip <migration-name> [--reason "<text>"]
cctally db unskip <migration-name>
cctally db unblock --db stats [--json]
cctally db rebuild --db stats [--json]
cctally db rederive --family claude-usage [--reviewed-weekly-decisions PATH] [--yes] [--json]
cctally db journal-repair [--violation <fingerprint> ...] [--yes] [--json]
cctally db recover --db cache [--yes]   # --db stats is retired (see below)
cctally db repair --db stats --yes
cctally db backup --db {cache,stats} [--output <path>]
cctally db checkpoint [--db {cache,conversations,stats}] [--json]
cctally db prune [--yes] [--include-backups] [--json]
cctally db vacuum [--db {cache,conversations,stats,all}]
cctally db reindex-search [--check] [--json]
```

## Description

`cctally` runs schema migrations on `open_cache_db()` (cache.db) and
`open_conversations_db()` (conversations.db) via a small in-process
framework. Migrations are numbered (`001_…`, `002_…`), per-DB, registered
via `@cache_migration` / `@conversations_migration` decorators in
`bin/cctally`. The `db` subcommand surfaces this state and offers a manual
poison-pill escape.

**`stats.db` is different since the journal redesign (§7.1):** it is a
disposable index materialized from the append-only journal, stamped at a
single `STATS_INDEX_EPOCH` (1004) rather than versioned by migrations.
Its 13-migration legacy registry is **frozen** — no new stats migration is
ever written; a schema change bumps the epoch, and any version mismatch
self-heals by **rebuild** (`db rebuild --db stats`), never by trim-and-revert.
`db status` still lists the frozen stats registry for provenance.

Spec: `docs/superpowers/specs/2026-05-06-migration-framework-design.md`,
`docs/superpowers/specs/2026-07-22-db-journal-redesign-design.md`.

## `cctally db status`

Renders applied / pending / failed / skipped state for every migration
in both DBs.

`db status` only reads. It opens each database read-only and changes
nothing: it does not resume an interrupted stats.db rebuild or a pending
recovery, does not create a missing database, and does not run a pending
migration. An interrupted rebuild is reported, and the next command that
opens stats.db for writing resumes it.

| Flag | Description |
| --- | --- |
| `--json` | Emit machine-readable JSON (`schema_version: 1`) instead of human-readable text. |

### Text output

```
$ cctally db status
stats.db (~/.local/share/cctally/stats.db)  version 4 / 4 known
  ✓ 001_five_hour_block_models_backfill_v1   applied 2026-04-30T12:34:56Z
  ✓ 002_five_hour_block_projects_backfill_v1 applied 2026-04-30T12:34:56Z
  ✓ 003_merge_5h_block_duplicates_v1         applied 2026-05-04T08:12:11Z
  ✓ 004_some_new_thing                       applied 2026-05-06T09:15:00Z

cache.db (~/.local/share/cctally/cache.db)  version 1 / 1 known
  ✓ 001_codex_total_tokens                   applied 2026-04-22T11:22:33Z
```

Glyphs: `✓` applied, `✗` failed, `·` pending, `~` skipped. The `version
N / M known` header reads `PRAGMA user_version` for `N` and the
in-memory registry length for `M`.

After the database blocks, `db status` prints one line for each detached stats.db worker that has left a record — the upgrade rebuild that runs after an update, and the corruption auto-heal — using the same sentence as `cctally doctor`'s `db.rebuild_worker` check, for example `the last stats.db upgrade rebuild died without finishing` or `a stats.db auto-heal has been running for 12 minutes`. A worker that has never run prints nothing, so the output is unchanged on an install that never needed either.

### JSON output

`--json` adds a top-level `rebuildWorkers` object with an `epoch` and a `heal` member. Each carries the worker's run state (`state`: start, phase, last progress, resident and peak memory, outcome; `null` when it has never run), `stateUnreadable`, a summary of its launch ledger (`ledger`: unresolved launches, per-outcome `counts`, `lastDeathAt`, the newest launch), the probed `liveness` of a running worker (`alive`, `gone`, `unknown` or `null`), the `pending` request (`present`, `since`), the deaths a later worker recovered in the last 7 days (`recoveredDeaths`), and a `classification` (`severity`, `row`, `summary`, `warnings`) identical to the doctor check. Like the rest of `db status`, it is gathered read-only: no lock is taken and nothing is written.

### Exit codes

`0` success.

## `cctally db skip <name>`

Marks a migration as skipped — the dispatcher will not invoke its
handler. For migrations that genuinely cannot succeed on a particular
machine.

| Flag | Description |
| --- | --- |
| `--reason "<text>"` | Free-text reason; surfaced in `db status`. Recommended. |

`<name>` accepts:
- Bare form (`003_merge_5h_block_duplicates_v1`) — looked up in both
  registries; ambiguous if it appears in both.
- Qualified form (`stats.db:003_…` or `cache.db:003_…`) — looked up
  only in the named registry.

### Exit codes

`0` success; `1` already applied / already skipped / unknown name; `2`
ambiguous bare name (must qualify); `3` the database is busy, or, for a
`stats.db` migration, a leftover recovery file keeps commands out of
`stats.db` (the message names [`cctally db unblock`](#cctally-db-unblock---db-stats)).

## `cctally db unskip <name>`

Removes a skip mark. The migration runs again on the next `open_db()` /
`open_cache_db()`.

This command also writes `PRAGMA user_version = 0` to invalidate the
dispatcher's fast-path cache. Without this invalidation, a DB whose
`user_version == len(registry)` (achieved when every migration is
applied OR skipped) would short-circuit the next open and never
re-check the now-empty skip set. The `0` value forces a full registry
walk.

### Exit codes

`0` success (including no-op when the migration wasn't skipped); `1`
unknown name; `2` ambiguous bare name; `3` as for `db skip`.

## `cctally db unblock --db stats`

Clears a leftover recovery file that keeps every command out of `stats.db`. While `db repair` works, a file named `stats.db.repairing` keeps other commands out; while a damaged `stats.db` is being set aside, `stats.db.quarantine-pending.json` lists the files that move. Both normally disappear at the end. When the process is killed at the wrong moment one of them can stay behind with nothing left to finish it, and every command then exits 3 with `stats.db is blocked by an interrupted repair.` or `stats.db is blocked by an interrupted recovery.` `cctally doctor` reports the same block and names this command.

The command deletes nothing you could need. It moves the leftover into a new folder under `~/.local/share/cctally/stats-recovery-evidence/`, and then:

- A `stats.db` that holds anything is not opened, changed or replaced. Whatever state it is in, the next command treats it as it treats any other `stats.db`.
- A `stats.db` that is missing or empty is rebuilt from the journal before any other command can open it. If a preserved copy of the old one exists, the command names it; the rebuilt file comes from the journal, not from that copy. With a long history the rebuild can take many minutes, and the command says so when it starts.
- With no journal data and no preserved copy there is nothing to rebuild, and the command says that the next one starts with no history.

If the rebuild fails, `stats.db` stays blocked, so that no command starts over with an empty one. Run the command again to retry. Running it when nothing is blocked changes nothing.

**When it refuses.** The command changes nothing and exits 3 when clearing the block could hide history. The message lists the files with their sizes and times and gives the exact step to take; then run the command again:

- `stats.db` is missing, but a `stats.db-wal` or `stats.db-journal` file with data is still there. The next command would delete that file, and it may hold the last changes of the missing `stats.db`.
- `stats.db` is missing, the journal holds no usage reading, and a preserved copy exists. A rebuild would show no history although a copy has it.
- `stats.db` is present, but the interrupted recovery moved a `-wal` or `-journal` file away that may hold its last changes. Nothing proves that the two files belong together, so the choice is yours.

It also exits 3 when a repair is still running, when another maintenance command holds `stats.db` for more than 15 seconds, and when a recovery file cannot be read; the last one names the file whose permissions to check.

| Flag | Description |
| --- | --- |
| `--db stats` | **Required.** Only `stats.db` has recovery files that need this command; `cache.db` and `conversations.db` recover through `cctally cache-sync --rebuild`. |
| `--json` | Emit a `schemaVersion: 1` object with the fields below instead of text. A refusal or failure prints its message on stderr and no JSON. |

### `--json` fields

`db` (`stats`), `status` (`clear` when nothing was blocked, `unblocked` otherwise), `evidenceDir` (the folder the files moved to, or `null`), `moved` (a list of `{kind, path}` with the new path of each file, where `kind` is `repair_marker`, `pending_quarantine` or `family_member`), `rebuilt` (`true` when a missing `stats.db` was rebuilt), `preservedCopy` (the newest preserved `stats.db` when the live one was missing, or `null`) and `missingMembers` (files the interrupted recovery had listed that no longer exist anywhere).

### Exit codes

`0` the block was cleared, or there was none; `2` the #146 prod guard refused a dev-checkout run on the real prod stats.db; `3` a refusal above, or a failed move or rebuild.

## `cctally db rebuild --db stats`

Rebuilds `stats.db` from the append-only journal (DB journal redesign
§9). Since the journal redesign, `stats.db` is a **disposable index**
materialized from `~/.local/share/cctally/journal/` — the durable truth
is the journal, not the SQLite file. `db rebuild` is the explicit
remediation surface: it replays the whole journal into a fresh scratch
index, validates it, and then **publishes it transactionally into the
live `stats.db`** (#496 S3), reporting per-table row counts, lines
folded, and duration.

Publication is chosen by whether the destination can be operated on, not
by what triggered the rebuild. The normal case is the in-place publish
above, and it **leaves no quarantined copy** — preservation is a
consequence of destroying a file, and an in-place publish destroys
nothing. Use `cctally db backup --db stats` when you want a snapshot
before rebuilding. Physical replacement is the fallback, taken only when
the destination is structurally unusable (`SQLITE_CORRUPT` /
`SQLITE_NOTADB`); that path still forensics-quarantines the old family
first, and only then does the command print the "previous stats.db
quarantined" line and fill in `quarantineDir`.

It is held under the stats **maintenance lock** and takes the bounded
**ingest lock**, so it serializes with a concurrent auto-heal and with a
live ingest cycle. Journal replay is side-effect-free — a rebuild
**never fires an alert**.

| Flag | Description |
| --- | --- |
| `--db stats` | **Required.** Only `stats.db` is journal-backed. cache.db / conversations.db rebuild from surviving provider JSONL — use `cctally cache-sync --rebuild`. |
| `--json` | Emit a `schemaVersion: 1` envelope (`segmentsRead`, `linesFolded`, `malformed`, `durationSeconds`, `rowsByTable`, `totalRows`, `quarantineDir`, `forensicsPath`, `journalConflicts`, `journalProtocolViolations`, `journalAcknowledgedProtocolViolations`, `selectorDesynchronized`, `quotaCacheCoverage`, `segmentElision`, `publication`, `cacheRecovery`) instead of text. `selectorDesynchronized` is `null` in the healthy case; when the replaced index's durable selector prefix sat behind its own applied journal cursor it carries `coveredSegment` / `coveredOffset` / `cursorSegment` / `cursorOffset` / `gapBytes` / `gapByteCap` / `gapExceedsCap`. An ingest pass that cannot validate the durable generation advances the cursor without advancing the selector, and the next pass re-folds the gap silently, so this is the only surface on which a repeatedly degrading generation check is visible. The re-fold is capped: `gapBytes` is the distance between the two coordinates (`null` when it could not be determined), `gapByteCap` is the cap, and `gapExceedsCap` is `true` when the gap is wide enough that the live path stops re-folding it and degrades to full selection on every tick until a rebuild realigns the two. `quotaCacheCoverage` reports what the Codex quota cache leg did: `status` is `covered` when the journal-to-cache coverage certificate proved the cache already held every cache-relevant record in the pinned prefix, in which case the leg took **no** cache writer flock and replayed nothing; `recovered` when it replayed; `skipped` when the journal carried nothing for it; and `failed` when the cache write did not commit. `reason` names the coverage verdict, `coveredHighWater` the boundary reached, and `replayedObservations` how many observations were re-materialized. `publication` and `cacheRecovery` state the rebuild's two outcomes separately, because publication success and cache-recovery completeness are different questions and a consumer must not be able to read one as the other. `publication` carries `ok` (reaching this payload at all means the index was built, validated and published, so it is always `true`) and `statsQuotaProjectionIncomplete` (whether the published generation carries the durable incomplete-quota-projection flag, which gates every quota-projection read until a later `cctally cache-sync` or dashboard start reconciles it). `cacheRecovery` carries `phase` (`covered`, `recovered`, `skipped`, `incomplete`, `failed`, or `notRun` when the leg did not run at all), `complete` (whether the covered prefix reached the pinned target — always a boolean, never `null`; a leg that never ran had no duty and reports `true`), `coveredHighWater` (the boundary reached, `null` when none was resolvable) and `remainder` (`null` when complete, otherwise `observations`, `chunksRemaining` and `reason`). A rebuild with an uncovered remainder still exits 0 and still prints the existing success line. `segmentElision` reports which journal segments the rebuild skipped instead of reading, and why it skipped or read each one. A rebuild may skip a segment only when the coverage certificate proves the cache already holds every record in it and the segment holds nothing else the stats index needs, so this block is how an operator sees whether that shortcut applied at all. It carries `elidedSegments`, `elidedLines` and `elidedBytes` (what was skipped), `scannedSegments` (how many were read instead), `coverage` (the certificate verdict the plan was made against, `ok` when it was usable), `resolutionSeen` (`true` once a `journal_protocol_resolution` operation was decoded, after which nothing further is skipped), and `refusals`, a `{segment: reason}` map naming the first condition each segment failed. Every refusal is a silent full read — there is no stderr line for one — so this block and the rebuild record are the only places a skipped or refused segment is reported. `elidedSegments: 0` with a populated `refusals` map is the ordinary state on an install that has not yet completed a rebuild, because the summaries a plan needs are written by the pass before it. `segmentsRead` is unrelated to this block and its meaning is unchanged: it counts the journal segments in the pinned prefix, which is what it counted before segment skipping existed. It is not a count of segments physically opened; `segmentElision.scannedSegments` is that number. |

When a mid-pass invalidation forces the segment-elision refill,
`quotaCacheCoverage.elisionRefill.failures` is an ordered list of
`{segment, error}` objects naming every segment that raised and its exception
class. An empty list means the refill caught no exception.

- **Prod guard (issue #146).** A **dev/worktree checkout** binary
  refuses to rebuild the real prod `stats.db` (`~/.local/share/cctally`)
  unless overridden with `CCTALLY_ALLOW_PROD_MIGRATION=1`. Run the
  installed binary instead.
- **A `stats.db` from before the journal.** The journal then need not hold its rows, so the rebuild refuses with exit 3 and changes nothing. Run `cctally report` to import that history first; if that reports a damaged database, run `cctally db repair --db stats --yes`.
- **A leftover recovery file.** The rebuild refuses with exit 3 beside one, and so do `db rederive --yes` and `db journal-repair --yes` before they write anything. The message names [`cctally db unblock --db stats`](#cctally-db-unblock---db-stats), or says that a repair or another maintenance command is still running.
- Auto-heal already runs this path automatically on positively-classified
  corruption (forensics → quarantine → rebuild → retry, no human step);
  `db rebuild` is the manual, on-demand form.

### Quarantined same-revision groups (#374)

A journal written by a pre-quarantine binary can contain two or more `evt`
lines sharing an `(id, rev)` with different content — a state the append-only
journal can never un-write. The rebuild no longer aborts on that: it selects the
**first-written** variant as a provisional winner and reports the group. The
text summary prints the count, up to ten event ids with their revision and
variant count (an `... and N more` line stands in for the rest), and the
`db rederive` remedy; `--json` carries every group in an additive
`journalConflicts` array of `{eventId, revision, contentHashes, selectedHash}`.

**Exit code stays `0`** — the index is complete and usable. `doctor` reports the
same groups at WARN under `journal.conflicts`, and
`cctally db rederive --family claude-usage` resolves them by superseding each
group at the next revision.

`journalConflicts` is deliberately a **different key** from the `conflicts` key
documented for `db rederive --json` below, which means command-validation
failures. The two are never interchangeable.

### Tainted structural correction batches (#402 Task A)

The selector recognizes seven structural classes: marker conflict, commit
without begin, begin/commit manifest mismatch, record-order violation, manifest
action-sequence mismatch, manifest actions-hash mismatch, and duplicate
action-sequence conflict. The affected correction batch is tainted as a whole;
none of its markers or actions enter the rebuilt index. Valid batches before or
after it still participate normally, so the highest valid revision wins.

The rebuild exits `0` with a usable index and names each omitted batch/kind in
text. `--json` carries unacknowledged omissions in the complete deterministic
`journalProtocolViolations` array. Acknowledged omissions remain visible in
`journalAcknowledgedProtocolViolations`, augmented with `auditId`,
`journalHighWater`, and `journalPrefixHash`. Acknowledgement never makes a
tainted batch effective. Invalid record field shapes still fail the selector
and the rebuild.

### Exit codes

`0` rebuilt — including when event groups were quarantined or structural
batches were tainted and omitted; `2` the #146 prod guard refused a
dev-checkout rebuild of the real prod stats.db; `3` the rebuild itself failed
or was refused as above.

## `cctally db journal-repair [--violation <fingerprint> ...] [--yes]`

Previews and records an operator decision to keep exact structurally invalid
correction batches quarantined. It is not generic SQLite recovery and does not
rederive or choose a correction action.

Preview is the default:

```
cctally db journal-repair
cctally db journal-repair --json
```

It reports the pinned journal high-water and prefix hash plus deterministic
unacknowledged and acknowledged violation arrays. Preview is strictly
read-only: it does not create a DB, SQLite sidecar, lock file, config/update
state, cursor/HWM file, journal line, or alert.

Mutation requires both an explicit fingerprint selection and `--yes`:

```
cctally db journal-repair \
  --violation sha256:<exact-fingerprint> \
  --yes
```

`--violation` is repeatable. A bare `--yes`, a duplicate or unknown
fingerprint, or a selection whose journal prefix changes before the repair
locks are acquired is rejected before append. Re-run the preview and select
the current exact fingerprints.

Apply takes the stats maintenance lock and journal ingest lock in the
repository order, revalidates the initial preview, and appends one
`journal_protocol_resolution` audit record. The audit names each exact
`{batch_id, kind, fingerprint}` and binds the decision to the reviewed raw
journal prefix. Existing segment bytes are never edited; they remain an exact
prefix followed by the single audit line. The command then rebuilds only
through that audit line via the common scratch build, validation, handle-drain,
and atomic cutover path.

The invalid batch remains wholly tainted after acknowledgement. A later
divergent marker/action or reused batch id produces a new fingerprint and
returns to the unacknowledged list. Repeating the same exact invocation appends
nothing (`already-resolved`). If the process dies after audit append or during
scratch rebuild, the next identical invocation reports `recovered` after
publishing one usable index from the one durable audit. A live stats reader
causes a safe refusal; stop the dashboard or other holder, then rerun the
identical command. If any post-audit rebuild stage fails, exit remains `3` and
JSON still reports the durable acknowledgement and audit id rather than the
stale pre-append state.

`--json` emits a `schemaVersion: 1` envelope with
`status`, `journalHighWater`, `journalPrefixHash`,
`unacknowledgedViolations`, `acknowledgedViolations`,
`selectedViolations`, `auditId`, `rebuild`, and `errors`. Successful apply also
includes the reviewed prefix fields. Keys evolve additively.

### Exit codes

`0` preview, applied, recovered, or already resolved; `2` selection,
locked-prefix revalidation, malformed-protocol, or prod-guard refusal; `3`
lock, append, live-handle, or rebuild failure.

## `cctally db rederive --family claude-usage [--reviewed-weekly-decisions PATH] [--yes]`

Re-runs the closed Claude-usage derivation family over retained raw Claude
observations and operator records using the current code, then compares that
result with the journal's effective decisions. It corrects derivation bugs; it
does not edit hand-entered account labels or other operator truth.

The command is **preview-only by default**. Preview fixes an append-only journal
prefix, copies a stable `cache.db`/WAL prefix to disposable scratch, opens that
copy in a read-only SQLite transaction, and reports the deterministic plan
without creating source lock/WAL files, appending journal records,
replacing `stats.db`, writing config/HWM files, refreshing a provider, or
dispatching alerts. Add `--yes` to append one manifest-checked correction batch
and atomically rebuild the disposable stats index.

The assembled plan has a fail-closed weekly-reset guard. It groups only new
(`add`) `week_reset` events with all three values present by exact
`(account_key, new_week_end_at, observed_pre_credit_pct)`. More than two
additions in one group refuse both preview and the locked `--yes` apply before
any journal append, with exit 2. Two distinct in-place reset events remain
admissible. There is no bypass flag. The guard contains a known re-derivation
burst hazard; it does not repair historical data or prove that every plan below
the limit is correct. Review the refused plan and its retained source before
any separate recovery action.

```
cctally db rederive --family claude-usage
cctally db rederive --family claude-usage --json
cctally db rederive --family claude-usage --yes
```

### Reviewed weekly observations

`--reviewed-weekly-decisions PATH` supplies an operator's exact historical
decision for Claude raw observation IDs. It holds only the weekly axis;
five-hour credit detection and block derivation still run. An `accept` entry
explicitly supersedes an earlier `hold` or `retract` for the same ID. Latest
journal order wins. No value, source, cadence, or reset-count rule chooses IDs automatically,
and the weekly-reset burst guard still refuses ambiguous plans.

If a held observation already anchors a retained five-hour or weekly milestone,
the reviewed graph keeps the milestone's whole historical payload. Any newly
derived milestone also closes its accepted usage/cost snapshot references with
the currently selected events or the matching reviewed dependency actions, so
one batch cannot add the milestone while omitting or tombstoning its
dependencies. A missing or unfamiliar dependency refuses. An identical
pre-existing missing reference remains outside the correction. An
explicit `accept` also authorizes one otherwise baseline-identical `week_reset`
action only when that action names the accepted raw observation as its exact
origin. It cannot admit another reset or any other baseline action.

**`retract` removes a stale reading and everything it caused** (manifest
schema 3). Use it for a weekly reading proven stale after it was recorded,
for example an idle session's cached value replayed after a credit. Its weekly
axis is suppressed exactly as a `hold`'s, but a `hold` keeps the outcomes that
already depend on the reading and a `retract` does not: the planner keeps,
supersedes or tombstones each outcome by what the corrected replay derives
without the retracted readings. Weekly resets and credits that only the
retracted readings caused are tombstoned, milestones that rested on them are
re-derived or removed, and every remaining milestone's snapshot references are
closed against the corrected selection without bringing back a tombstoned
reset. A reset the corrected replay still derives is kept. The weekly-reset
burst guard still refuses an ambiguous plan.
Preview counts retractions on their own (`reviewedWeeklyDecisionCounts`, and
the text line `reviewed decisions: hold=…, accept=…, retract=…`).

One reviewed decision is stored as a single journal line, which is limited to 65,536 bytes, so one manifest holds at most about 800 retractions (each adds about 81 bytes to the stored op; a long `reason` or other entries lower the limit slightly). Split a larger set into sequential manifests, each reviewed against a fresh journal prefix and applied before the next is prepared. Decisions combine per observation ID and the latest one wins, so each later manifest lists only the IDs that remain.

The UTF-8 JSON manifest has either the legacy v1 shape:

```json
{
  "schemaVersion": 1,
  "journalHighWater": {"segment": "observations-2026-07.jsonl", "offset": 12345},
  "journalPrefixHash": "sha256:<64 lowercase hex digits>",
  "reviewedAt": "2026-07-25T13:00:00Z",
  "reason": "Reviewed the named raw captures",
  "decisions": [
    {"observationId": "o:<exact raw ID>", "disposition": "hold"}
  ]
}
```

or the v2 shape used when a review also preserves or releases an exact
accepted/replay snapshot identity:

```json
{
  "schemaVersion": 2,
  "journalHighWater": {"segment": "observations-2026-08.jsonl", "offset": 12345},
  "journalPrefixHash": "sha256:<64 lowercase hex digits>",
  "reviewedAt": "2026-09-19T08:00:00Z",
  "reason": "Reviewed the named weekly axes and snapshot identity",
  "weeklyAxisDecisions": [
    {"observationId": "o:<exact raw ID>", "disposition": "hold"}
  ],
  "snapshotIdentityDecisions": [
    {
      "acceptedObservationId": "o:<retained accepted raw ID>",
      "replayObservationId": "o:<current replay candidate raw ID>",
      "disposition": "preserve"
    }
  ]
}
```

or the v3 shape, which is v2 with the `retract` disposition admitted in
`weeklyAxisDecisions`:

```json
{
  "schemaVersion": 3,
  "journalHighWater": {"segment": "observations-2026-10.jsonl", "offset": 12345},
  "journalPrefixHash": "sha256:<64 lowercase hex digits>",
  "reviewedAt": "2026-10-27T08:00:00Z",
  "reason": "Retract the replayed idle-session readings",
  "weeklyAxisDecisions": [
    {"observationId": "o:<exact raw ID>", "disposition": "retract"},
    {"observationId": "o:<another raw ID>", "disposition": "hold"}
  ],
  "snapshotIdentityDecisions": []
}
```

A v3 decision is stored as a schema-3 op that records each retraction both as
a weekly `hold` and in its own retraction list. A previous release reads the
hold projection when it finishes an interrupted derivation, and refuses
`db rederive` over a retained schema-3 op (exit 2), so apply a `retract` with
the release that wrote it.

The snapshot pair is still subject to the automatic account, window, weekly
axis, dependency, and uniqueness checks. `preserve` permits only the otherwise
ambiguous intervening-observation case. A later prefix-bound `rederive`
decision for the same pair releases that exception and restores automatic
identity selection.

Capture `journalHighWater` and `journalPrefixHash` from the same reviewed
journal prefix. The command checks both again before appending. Unknown IDs,
duplicate decisions, a missing accepted weekly basis, and prefix drift refuse
with exit 2. Preview includes the decision in `planHash` and writes no durable
decision. For a reviewed manifest, preview reports both the ordinary
`baselinePlanHash` and the operator-caused `decisionPlanHash`, with their
action counts and any baseline guard. The decision plan contains only actions
whose target differs between the same-prefix baseline and reviewed graphs;
identical baseline drift is disclosed but excluded from the correction batch.

Before applying either manifest version, copy both preview hashes into the
manifest as `expectedBaselinePlanHash` and `expectedDecisionPlanHash`. The
unpinned preview reports a provisional decision ID; adding the pins changes
the content-addressed durable decision ID, so preview the pinned manifest when
the final ID is needed. The pins do not change either plan hash because the
planner excludes them from its logical decision fingerprint. With `--yes`, the
command rechecks both hashes while holding the apply lock set, before any
journal append, then stores the pins in one deterministic
`claude_weekly_observation_decision` op, appends its dependent correction batch,
and rebuilds. `reviewedWeeklyDecisionId` in JSON names the op. A completed op
left by a crash can be finished with plain
`db rederive --family claude-usage --yes`; unfinished recovery rechecks the
durable hashes before appending corrections. Retrying the same manifest does
not append a second op when only its own
correction batch follows it. If new observations or other journal records
arrive after the op, the manifest retry refuses instead of changing the
reviewed correction actions. Use a fresh review for a changed journal prefix.
Review both the baseline disclosure and the complete causal decision graph
before using `--yes`.

To undo a mistaken hold or retraction, review a fresh prefix and submit a
later `accept` entry for that exact ID (a later `hold` turns a retraction
back into a hold). To undo a snapshot identity preservation, submit a
later v2 `rederive` entry for that exact pair.
The journal line size limit also applies to the whole decision op; oversized
manifests refuse before append.

The apply path:

1. Locks stats maintenance, cache maintenance, journal ingest, and the cache
   writer in the established total order.
2. Plans against one journal high-water and one stable read-only cache view.
3. Revalidates that high-water while holding the journal leaf lock, then
   appends the whole ordered batch without interleaving. A reviewed decision
   first appends its op under the same lock set, replans from that durable op,
   and appends the matching batch.
4. Rebuilds only through the batch commit high-water. A raw observation
   appended afterward remains unread for the next normal ingest cycle.

Original journal lines are never rewritten or deleted. A crash before the
commit leaves an ineffective incomplete batch; retry appends the same
deterministic batch to completion. A crash after commit but before/during the
stats swap leaves the correction durable; rerun the same command with `--yes`
to recover it without appending a divergent second batch. A successful rerun is
a clean no-op. Rebuild never dispatches historical alerts.

`stats.db` is disposable, so no automatic backup is required. If you want a
point-in-time copy for manual comparison, run `cctally db backup --db stats`
before apply. Back up `cache.db` separately if the retained cost source itself
needs archival; `db rederive` reads but never mutates it.

The `claude-usage` family covers accepted weekly usage, weekly cost, weekly and five-hour reset/credit decisions, closed five-hour blocks, and their dependent milestones. It also corrects a Codex budget crossing when that crossing carries retained fallback-pricing evidence, a direct card now exists for every fallback model, and the exact source population still matches. A crossing whose population changed, or one with a model whose direct card has since been removed, is kept as recorded and counted in `uncertainCostFactCount` rather than refusing the family. A crossing the direct card puts below its threshold is retired, and a later genuine crossing of the same threshold fires once under a new event identity. Historical budget/projected configuration is not retained, so stale Claude latches are retired and re-materialize from current config on later live activity; a latch that re-materializes in the same period is recorded as alerted without notifying again. Its recorded crossing and alert times, and its spend, are those of the tick that re-materialized it, because a retired event keeps no copy of the original instant; Recent Alerts therefore lists it at that later time. Codex quota and projected-alert state remain outside the correction. Missing cache tables/columns, account-specific cost inputs, or a known cache-write TTL split fail before mutation.

**Pre-cutover history is preserved, never re-derived (#426).** Observations are only journaled from the cutover onwards, so the rows the cutover exported as `b:<table>:<rowid>` lines are themselves the only durable truth for everything older — no replay can reproduce them, because the family's own derivation only ever mints natural keys (`sa:`, `wcs:`, `pm:`, …). Those events are held out of the diff entirely: never tombstoned, never rewritten from a re-derivation that does not cover them. The same protection covers every owned event when no Claude observation is retained at all, since a diff against an empty desired set can only be destructive. A Codex budget crossing is never held this way: its desired state comes from its own recorded pricing evidence, so a crossing retired below its threshold stays retired. `preservedEventCount` in the JSON reports how many events a plan protected. Everything the retained observations do cover still diffs normally, so an obsolete derivation still retires.

**Closed five-hour facts and accepted snapshot identities stay frozen.** A closed block keeps its journaled token, cost, model and project totals when replay reaches the same closure evidence, with one exception: a close whose zero cost is proven to come from a missing model card adopts that card once, through a correction batch. The proof is either the pricing evidence the close recorded when its cost was computed, or, for a close recorded before that evidence existed, its retained entries. A historical close qualifies only when its total and every model with tokens are exactly $0, every entry it owns belongs to the close's account and carries no provider-reported cost, and the current card prices every token class those entries used at a positive rate. A close that mixes a priced model with an unpriced one is never repriced. The replayed model and project token populations must still match; a close whose population changed is kept and counted in `uncertainCostFactCount`. Once corrected, a close records that basis and stays frozen through later card revisions. The same freeze holds when a rebuild completes derivations (`db rebuild --db stats`, the epoch rebuild an upgrade runs, the corrupt-index heal, and the rebuild after `db rederive --yes`): a card revision does not move a closed block's money or its five-hour milestones' money, a recovered input that changes only what a close records about its readings lands with the recorded money kept, and a change the recovered inputs make to the block's entries lands only together with its milestones. Completion lands no record that makes a milestone's restoration decision worse than the records the recovered inputs require alone (records with no earlier decision) already make it; a correction that would add such harm is not written. In an ordinary full-family rederive, a closed close whose total cost the rederive does not change freezes its block, whatever its pricing basis: one it keeps as it is, one it holds as preserved history (restoring it if an earlier rederive retired it), and one it corrects without changing its total cost, such as its weekly-usage readings. The five-hour milestones of such a block whose crossing is unchanged keep their recorded block cost through later card revisions, unless the journal proves an earlier rederive repriced it (below). Replay still corrects a milestone whose crossing changed, and still adds or retires crossings, at today's cards. Under a close the rederive replaces, one it adds or one it corrects in a way that changes its total cost or closes a block that was open, every milestone takes today's cards. Either way, whether a milestone has a marginal cost follows its recorded row for an unchanged crossing and replay otherwise; a present marginal becomes the difference from its predecessor's final block cost within the same credit segment, and with no predecessor the marginal keeps the value that same source gives it (the block cost is decided separately). The rederive does not claim that every milestone's cost stays at or below its close's total (#882). A rederive that applies a reviewed weekly decision applies only the causal subset of its plan. That subset keeps the card-edit guarantee and includes the monetary predecessors and successors needed by its changes within the same account, window and credit segment. Whenever it changes a milestone under a close the plan replaces, or changes that replacing close itself, it applies the reviewed corrections for that block together. Reviewed holds use the final snapshot dependencies: a close loses support in the same correction that removes its last held snapshot, and a proven historical pricing marker lands with a held close’s weekly-reading correction, so these sequences need no second correction on identical retained inputs. An unchanged crossing under such a frozen close whose block cost an earlier rederive repriced is restored: the rederive reads the milestone's journal history beside its block's close history and writes back, as an ordinary correction, the amount of the latest revision that legitimately set it (the crossing's first revision in its current life, a correction of its tokens, tick or time, or a price change made in the same correction that changes the close's total cost, closes a block that was open, or retires its closed close). Its successor's marginal follows the restored amount; with no predecessor its own marginal stays as recorded. When that history cannot be read unambiguously (a milestone revision written two different ways, a close revision written with two different blocks, closed states or total costs, a missing or hidden revision, two active closes for the block, a close change whose money cannot be compared, a price rewrite made while the block had no closed close, a change to the close's total cost that left the milestone alone while its amount differed, or a price rewrite made after a close correction that left the milestone alone, other than the block's first close written by the live writer), the rederive keeps the current amount and writes nothing for it. Each such block that had a differently priced earlier amount counts once in `uncertainCostFactCount` (not again beside a close of its own that already counts) and is listed in `withheldMilestoneRepairs`; the text output then prints one line after the status line naming how many blocks were withheld. A second rederive after a restoration is a no-op. A corrected milestone keeps the time its alert fired. Equivalent timezone spellings of the same block boundary do not make a new fact. Replay also keeps an already accepted snapshot and its milestone references when exact retained raw observations prove that a newer held-row rule only selected the preceding candidate for the same crossing. A changed boundary, reading or unknown dependency remains an explicit correction in the preview.

**Five-hour credit boundaries and block openings (#943, #956).** The plan re-derives each five-hour credit's exact boundary, the capture second of the reading that armed it, as a `five_hour_credit_boundary` fact beside the credit, and limits the credit's stale-replica suppression to readings captured at or after that second, so a genuine pre-credit peak is kept rather than retired. It also adds a `five_hour_block_open` fact for every five-hour block the replay creates, so a rebuild reproduces a block that no reading opened. Every five-hour milestone that resolves a block before the plan must still resolve one after it: a full-family plan whose block removal would leave a retained milestone without its block is refused as a conflict, and a reviewed-decision plan, which applies only its causal subset, includes that milestone's tombstone when the corrected replay no longer derives the milestone and is refused otherwise. A plain `db rebuild` replays retained suppressions as they were journaled; only this rederive narrows them.

If an earlier `claude-usage` batch already retired that history — a
`db rederive --yes` before this fix dropped every pre-cutover weekly usage and
cost snapshot, collapsing a 12-week `$/1%` trend to the weeks since the cutover
— the next plan **revives** it at `rev + 1` from the journal's own retained
lines. Run `cctally db rederive --family claude-usage` and apply it with `--yes`
to restore the history. A tombstone written by anything other than this family's
own re-derivation is a deliberate retirement and is left alone.

| Flag | Description |
| --- | --- |
| `--family claude-usage` | **Required.** The only supported family in this release. |
| `--reviewed-weekly-decisions PATH` | Preview or apply the exact, prefix-bound weekly observation manifest above. |
| `--yes` | Apply the previewed plan, or finish recovery of a completed batch. Without it, the command is read-only. |
| `--json` | Emit a stamped `schemaVersion: 1` object. |

JSON always includes `status`, `family`, `journalHighWater`, `batchId`, `planHash`, `actionCounts`, `actionCountsByEventKind`, `planGuard`, `preservedEventCount`, `conflicts`, `journalConflicts`, `dataGaps`, `errors`, `rebuild`, and `noOp`. If a readable journal exists, input and retained-source errors preserve the already-captured `journalHighWater`. `uncertainCostFactCount` appears when facts the plan leaves in place lack enough provenance for automatic repricing: a closed block with a zero-cost model that cannot be proven unpriced, a close or Codex budget crossing whose retained population changed, a Codex budget crossing with a model whose direct card has since been removed, a Codex budget crossing recorded without pricing evidence, every Codex projected alert, and every five-hour block listed in `withheldMilestoneRepairs`. A no-op plan with this count does not certify that those historical amounts are correct. `status` is `preview`, `applied`, `recovered`, `no-op`, `conflict`, `missing-source`, or `failed`. New optional keys may be added without a schema version bump. `reviewedWeeklyDecisionId` and `reviewedWeeklyDecisionCounts` (`hold`, `accept` and `retract` counts) are present when this invocation supplied a manifest. `orphanedFiveHourMilestoneCount` appears when five-hour milestones already resolved no block before the plan; that pre-existing damage is reported and never refused. `withheldMilestoneRepairs` appears when the plan kept the current block cost of a frozen block's milestone whose history it could not read unambiguously and which had a differently priced earlier amount: one entry per block, sorted by account and window key, with `accountKey`, `fiveHourWindowKey`, `closeEventIds` (the block's closes after the plan), and `milestones`, each with `eventId`, `currentRevision`, `candidateRevisions` (the revisions holding a differently priced amount for the same crossing) and `reasonCodes`. The reason codes are `hidden-revision`, `revision-gap`, `divergent-revision`, `invalid-payload`, `order-inversion` and `selection-mismatch` for the milestone's own history, and `close-lineage-uncertain`, `close-pairing-uncertain`, `rewrite-without-closed-boundary` and `unpaired-close-change` for its block's close history. The list is a diagnostic outside the plan hash; only the count it adds to `uncertainCostFactCount` changes the hash.

`actionCountsByEventKind` breaks the planner-owned `retain`, `supersede`,
`tombstone`, and `add` dispositions out for every classified event kind, with
zero values when absent (including `five_hour_credit`). Provider-owned events
outside this family remain excluded, as they are from `actionCounts`. On a
weekly-reset burst, `status` is `conflict` and
`planGuard` is `{code: "week-reset-add-burst", limit: 2, violations: [...]}`.
Each sorted violation reports `accountKey`, `newWeekEndAt`,
`observedPreCreditPct`, and `addCount`. The conflict retains the assembled
`planHash`, `batchId`, and action counts; `rebuild` is `null` and `noOp` is
`false`. Other outcomes have `planGuard: null`.

`conflicts` is a list of **command-validation failure messages** (unsupported
family, the prod guard, a structural journal protocol error).
`journalConflicts` (#374) is a different thing entirely: the quarantined
same-revision groups this plan will resolve, each
`{eventId, revision, contentHashes, selectedHash}`. A conflicted group is
superseded at the next revision **even when the provisional winner already
matches the desired re-derivation** — otherwise the plan would report `retain`
and the group would survive in the append-only journal forever.

The dev/worktree-to-production guard applies to `--yes`: use the installed
binary for the real `~/.local/share/cctally` data, or explicitly set
`CCTALLY_ALLOW_PROD_MIGRATION=1`. Preview remains safe from a checkout because
it does not mutate the target data.

### Exit codes

`0` preview, apply, recovery, or no-op; `2` unsupported input, a journal
protocol conflict, weekly-reset add burst, missing retained source data, or
the production guard; `3` lock contention, cache/SQLite I/O, append, or
rebuild failure.

## `cctally db recover --db cache [--yes]`

Reverts a **version-ahead** `cache.db` to this binary's known schema
head (issue #145). A cache.db whose `PRAGMA user_version` exceeds the
running binary's registry head was last touched by a newer/unreleased
cctally (e.g. a `main`/dev checkout that carries an unreleased migration
was run against the shared prod data dir). Without recovery every
cache-opening command errors with `DowngradeDetected` and bricks.

> **`--db stats` is RETIRED** (DB journal redesign §7.1). `stats.db` is
> now a disposable index stamped at a single `STATS_INDEX_EPOCH`, not a
> versioned migration target, so a version mismatch self-heals by
> **rebuild** rather than trim-and-revert. `cctally db recover --db
> stats` exits 2 with a pointer to `cctally db rebuild --db stats`.

`recover` trims the unknown (ahead) markers from both
`schema_migrations` and `schema_migrations_skipped`, then reconciles
`user_version` to the known head (or to `0` when a known marker is
missing, so the next open re-runs the still-pending known migrations
idempotently). Any extra tables/columns the unknown migration created
are left inert. It bypasses `open_cache_db()` (raw `sqlite3.connect`) so
it never re-triggers the dispatcher, and is a no-op when the DB is not
ahead.

| Flag | Description |
| --- | --- |
| `--db {cache,stats}` | **Required.** `cache` recovers; `stats` is retired (exits 2 → `db rebuild`). |
| `--yes` | Accepted but not required for `--db cache` (re-derivable). |

- **`--db cache`** heals **without** `--yes` — cache.db is fully
  re-derivable (except Antigravity calls whose source Antigravity has deleted) (`cctally cache-sync --rebuild` rebuilds it). In normal
  operation a version-ahead cache.db **auto-heals** on the next
  cache-opening command (the dispatcher opts cache.db into in-place
  recovery through `recover_version_ahead`, which is the opt-in that
  distinguishes it from stats.db); `db recover --db cache` is the
  explicit, on-demand path.

### Exit codes

`0` heal or no-op (not ahead / file absent); `2` `--db stats` (retired —
use `db rebuild`).

## `cctally db repair --db stats --yes`

Recovers a physically malformed `stats.db` through SQLite's
corruption-tolerant `.recover` operation (issue #314). This is distinct from
`db recover`, which only reconciles a database whose schema version is ahead of
the running binary.

Stop the dashboard and other cctally processes first. The command refuses when
another writer holds the database. It also requires `--yes`, honors the existing
dev-checkout-to-production guard, and requires a recovery-capable `sqlite3`
command-line shell. cctally probes `.recover` before copying or changing any
database bytes; a distro build without `SQLITE_ENABLE_DBPAGE_VTAB` is rejected
with an installation hint for the official sqlite.org CLI. There is deliberately
no `--force` race bypass, because this command exists for the pre-cutover case
in which `stats.db` may be the only copy of your recorded history. When cctally
has retained journal data for this installation, `stats.db` is instead a
disposable index derived from it, damage heals automatically, and
`cctally db rebuild --db stats` is the command to reach for — prefer it on any
current binary.

The repair sequence is fail-safe:

1. Create a crash-recoverable repair marker that blocks new cctally stats
   opens, then refuse unless all earlier main/journal/WAL/SHM handles are closed.
2. Inspect any legacy WAL/SHM pair before opening SQLite and refuse without
   mutation unless its mapping is proven coherent. Prove the database is
   malformed, acquire SQLite's writer lock, and preserve exact `stats.db`,
   `stats.db-journal`, `stats.db-wal`, and `stats.db-shm` bytes under a
   timestamped `stats.db.bak-corrupt-malformed-*` family before replacing
   anything.
3. For a proven-coherent legacy WAL only, checkpoint its committed frames into
   the old main file. Current rollback-journal stats performs no checkpoint.
   Hold one write exclusion through recovery and recover a private
   same-filesystem main-file copy.
4. Restore SQLite's WAL-aware effective `PRAGMA user_version`, run full
   `PRAGMA integrity_check`, and verify `weekly_usage_snapshots` remains
   readable and row-count equal. If the
   source count cannot be read, refuse the automated swap rather than claim
   preservation without proof. Report other table-count losses or unreadable
   source tables explicitly.
5. Close the writer guard, prove a second cold whole-family drain, move any
   remaining journal members to unique protected post-drain evidence names
   without overwriting the classified pre-checkpoint family, then atomically
   replace `stats.db` and fsync the parent directory. The recovered file is
   mode `0600`.

A failure before replacement leaves the live logical contents in place (a
proven-coherent legacy WAL checkpoint may have changed their physical
representation) and keeps the exact pre-checkpoint corrupt family for manual
analysis. Replacement failure leaves the coherent old main file in place; any
journal members remain preserved under separate post-drain evidence names. A
healthy database is refused before a backup or replacement is created.
`cache.db` is fully
re-derivable (except Antigravity calls whose source Antigravity has deleted) and is not a repair target; use `cctally cache-sync --rebuild`
instead.

### Exit codes

`0` repaired (or stats.db absent, with no recovery file beside it); `2` missing `--yes`, healthy-database
refusal, or dev-to-production guard refusal; `3` database still active,
`sqlite3` unavailable or missing `.recover` support, recovery/import failure,
verification failure, or a missing or empty `stats.db` with a recovery file
beside it. That last case has nothing to repair, and the message names
[`cctally db unblock --db stats`](#cctally-db-unblock---db-stats).

## `cctally db backup --db {cache,stats} [--output <path>]`

Creates a consistent, standalone SQLite backup. Without `--output`, the
destination is a timestamped sibling (`stats.db.bak-*` or `cache.db.bak-*`). An
existing destination is never overwritten.

The destination's filesystem must support hard links, which cctally uses to publish the finished backup without overwriting a file that appeared there meanwhile. APFS, HFS+ and ext4 support them; exFAT and FAT do not. On a filesystem without them, the command refuses before it copies anything and creates no backup. Only the destination matters: when your data folder is on an exFAT drive, point `--output` at a supported one.

```bash
cctally db backup --db cache --output ~/cache-backup.sqlite
```

This command uses SQLite's online backup API. It captures committed WAL content
into one verified database file while normal readers and writers may continue;
the result needs no `-wal` or `-shm` sidecar. This is the supported backup path.

**Never `cp`, restore, move, or replace a live `stats.db` or its sidecars while
cctally is running.** Copying `stats.db` plus whatever `-wal`/`-shm` files happen
to exist is not an atomic SQLite snapshot and can create the corruption this
command is designed to prevent. Stop cctally before restoring a backup.

### Exit codes

`0` verified backup created (or source absent); `2` destination exists, its
parent is absent or its filesystem has no hard links; `3` SQLite backup/integrity or filesystem failure. If stats.db
is already malformed, the error points to `cctally db repair --db stats --yes`.

## `cctally db checkpoint [--db {cache,conversations,stats}] [--json]`

Fast, non-destructive WAL drain (issue #297). Runs a single `PRAGMA
wal_checkpoint(TRUNCATE)` to flush the write-ahead-log frames into the
main DB and shrink the `-wal` file back to zero. It does **not** do a
full ingest walk (the distinction from `cache-sync`, and why it still
works when the syncs themselves are what's wedged), changes no data, no
schema, and no `user_version`.

The recurring symptom this fixes: during a heavy multi-agent session the
`cache.db-wal` file ratchets up to multi-GB and never shrinks, making
every write crawl past the busy timeout so `cctally` commands fail with
`Error: database is locked`. In normal operation the WAL cap
(`PRAGMA journal_size_limit`) plus a forced end-of-sync checkpoint keep
the WAL contained; this command is the manual escape hatch and the
`doctor` `cache.db WAL size` remediation for a pathological case.

`--db conversations` applies the same drain to the transcript store, and is
the `doctor` `conversations.db WAL size` remediation. Its lock plan differs
from cache's because that store has **two** independently writable provider
domains rather than one global writer flock: the checkpoint takes
`conversations.db.maintenance.lock` **shared**, then `conversations.db.lock`
**exclusive**, then `conversations.db.codex.lock` **exclusive**, in that order
and before SQLite is opened. Maintenance is shared because the lock-order law
assigns shared maintenance to routine, admin and checkpoint work; only mutating
maintenance takes it exclusive. Everything else — the raw connect, the
best-effort busy handling, the exit codes and the JSON shape — is identical to
the cache path.

`stats.db` no longer has a WAL to drain: it uses `DELETE` / `FULL` rollback
journaling. `--db stats` is retained only as an explicit retired-command
response and exits `2` without opening or creating a database. Text mode writes
`cctally: stats.db uses rollback journaling; no WAL checkpoint is applicable.`
to stderr. JSON mode emits `schemaVersion`, `db: "stats.db"`,
`status: "notApplicable"`, and `reason` on stdout, then exits `2`.

It opens the target via a **raw existing-file-only** connection
(`sqlite3.connect("file:<path>?mode=rw", uri=True)`, guarded by an
`exists()` check) — explicitly **not** `open_cache_db()` / `open_db()`,
which apply schema, run the migration dispatcher, can delete Codex rows,
and would create a missing DB. For `cache.db`, it first takes the same
shared side of `cache.db.maintenance.lock` and then the same global writer
flock as Claude/Codex sync, using the 15 s timeout as one bounded lock
wait. A manual checkpoint therefore cannot start during recovery's
drain/quarantine handshake or overlap a cache write/end-of-sync
checkpoint. SQLite's own locking still excludes readers. The command is
**best-effort** — if either layer stays busy it reports `busy` rather than
hanging. There is **no prod guard and no
`--yes`** — a checkpoint is safe from any instance (a dev checkout drains
the dev data dir; the installed binary drains prod).

| Flag | Description |
| --- | --- |
| `--db {cache,conversations,stats}` | Which target to request. Default **`cache`**. `conversations` drains the transcript store. `stats` is a retired target that returns exit 2; there is no `--db all`. |
| `--json` | Emit a `schemaVersion: 1` envelope instead of text. |

- **`truncated`** = the checkpoint reset the WAL (`busy=0`) **and** the
  `-wal` file is now zero-length/absent. A checkpoint can copy some
  frames yet still report `busy=1` (partial) — that is **not**
  `truncated`.
- **Missing target DB** → exit `0` with `no <db> database file present;
  nothing to drain` (a missing re-derivable cache is not an error). The
  raw connect never creates the file.

### `--json` fields

`schemaVersion` (always first), `db`, `walBytesBefore`, `walBytesAfter`,
`framesCheckpointed`, `busy`, `truncated`, `present`.

### Exit codes

`0` cache drained, already-small, or absent; `2` stats target is not applicable; `3` (staged) the cache target stayed
`busy` / the WAL was not fully truncated through the timeout — an
actionable "something is still holding it" signal.

## `cctally db prune [--yes] [--include-backups] [--json]`

Reclaim the corruption evidence cctally has retained — quarantine incident directories, forensics bundles, WAL-evidence directories, rebuild records and machine-written backup families — down to what the configured retention policy keeps. Issue #496.

**Preview by default.** A bare `cctally db prune` reads the store, plans the reclamation and prints what it would do. Nothing is deleted until you pass `--yes`.

Deletion is two-phase and crash-safe: every member is renamed to a `.reclaiming-*` tombstone inside its own parent under an exclusive lock, the mapping is fsynced to a `.reclaim-pending-<plan>.json` record, the lock is released, and only then is anything unlinked. An interrupted run is finished by the next one.

### What is never deleted

- **Evidence cctally cannot classify.** An incident whose cause it could not determine is protected, in both modes, forever, until something classifies it.
- **Evidence something is still using.** A live heal request, a pending publication, a rebuild record that has not reported an outcome, or a quarantine that did not finish.
- **The last surviving example of each distinct damage shape**, up to `max_shape_examples`. This is retention you asked for, so the report states it as an ordinary line and `cctally doctor` treats it as information rather than a problem.
- **Backups you made yourself.** `cctally db backup` families are excluded unless you pass `--include-backups`. A `.bak-*` file with a name cctally does not recognize is never deleted automatically, whatever flags you pass — this is the fail-safe for hand-made copies.

### Policy

`storage.artifact_retention` in `config.json`. See `docs/commands/config.md`. If the block is present but malformed, this command deletes nothing and exits `2` in **both** modes, and automatic reclamation is switched off until you fix or remove it. cctally does not fall back to the defaults, because a policy you never wrote must not arm a deletion.

### Text output

```
Policy: keep 30 days, 20 per family, 4096 MiB total; reclaim below 10240 MiB free;
        keep 8 damage-shape examples.

                          groups      on disk       delete         keep    protected
stats.db incidents           118     7.86 GiB     6.09 GiB     1.37 GiB     0.40 GiB
cache.db incidents            21    10.13 GiB     9.14 GiB     0.99 GiB           --
machine backups                3     1.20 GiB     0.80 GiB     0.40 GiB           --

Protected and never deleted (7 groups, 0.40 GiB):
  5  classification is unknown
  2  no classification recorded

Keeping 3 damage-shape examples that age and count would otherwise have removed.

Would free 16.03 GiB, leaving 3.16 GiB retained. Nothing was deleted — re-run with --yes.
```

Each row is one artifact family and kind. `groups` counts the units the policy ages and counts — an incident directory travels with the bundle and rebuild record it names, and a backup stem travels with its `-wal`, `-shm` and classification sidecar. Every byte is attributed to exactly one row. Figures render in whichever unit carries a real number, so a corpus of a few megabytes reads `3.24 MiB` rather than `0.00 GiB`.

### `--json` fields

`schemaVersion` is stamped first, then `status`, `policy`, `before`, `plan`, `protected`, `result`, `unsatisfiedRules`, `errors` and `stuckRecords`. Artifacts are named by a stable id relative to the data directory, never by absolute path. `status` is one of `preview`, `applied`, `no-op`, `partial`, `blocked`, `malformedPolicy` or `prodRefused`.

### Exit codes

`0` a successful preview, a no-op, or a complete apply; `2` argument or configuration validation — including a malformed retention policy, in **both** preview and apply, and the #146 prod-guard refusal (a development checkout will not prune the real data directory); `3` an apply that was partial, a deletion or lock that failed, or protected evidence that left a bound unsatisfied.

A **preview** that reports a blocked bound still exits `0` with `status: "blocked"`: it deleted nothing and nothing failed. The same condition on an apply exits `3`, because the apply is the operation that was meant to resolve it.

## `cctally db vacuum [--db {cache,conversations,stats,all}]`

Reclaim disk space by rewriting the database file compactly (SQLite `VACUUM`). Use `--db conversations` for space freed by transcript retention; `--db all` includes `cache.db`, `conversations.db`, and `stats.db`.
Deleting rows — for example the transcript retention prune (`cache-sync --prune-conversations`, or the dashboard's automatic daily pass) — frees pages *inside* the file. A running dashboard returns a large transcript backlog gradually: it starts only when more than 2 GiB and 20% of `conversations.db` is free, stops at 1 GiB or 10%, and spends at most 4 MiB of maintenance writes a minute, so up to about 1–2 GiB of reusable space is kept on purpose. Each chunk of that paced reclaim is charged from its own plan of the pages it will move, and an attempt whose store cannot be inspected safely reclaims nothing and says why in `cctally doctor`. `db vacuum` is the explicit, immediate full reclaim. `--db` selects `cache` (default), `conversations`, `stats`, or `all`.

This is **never automatic** and always explicit. VACUUM needs exclusive access: the command drains WAL for cache/conversations and rewrites the file under a real SQLite `PRAGMA locking_mode=EXCLUSIVE`, so it never races a running dashboard (or any other cctally process reading the DB). A `cache.db` or `conversations.db` vacuum started while a dashboard or another cctally process holds the store first asks that process to release it, and may wait up to 20 seconds before it runs or refuses. A process still using the store after that, such as a sync in progress or a reader, makes the command refuse with the same message as before rather than hang — stop the dashboard and retry. Current rollback-journal `stats.db` performs no checkpoint and does not wait. A legacy WAL stats family is refused without opening SQLite; complete the epoch rebuild first. Because VACUUM writes a full temporary copy of the database, the command also refuses up front when free disk is below roughly twice the file size plus any WAL. On success it reports the space reclaimed.

### Exit codes

`0` reclaimed (or the DB is absent — nothing to do); `3` (staged) the target is
in use (stop the dashboard / other cctally processes and retry), a maintenance
operation is already running, free disk is below the required margin, stats.db's header could not be read (retry), or a leftover recovery file is beside `stats.db` (the message names [`cctally db unblock --db stats`](#cctally-db-unblock---db-stats)).

## `cctally db reindex-search [--check] [--json]`

Check the conversation search indexes (`conversation_fts`, `codex_conversation_fts` and `conversation_title_fts` in `conversations.db`) against the messages they index, and rebuild any that disagree. An index disagrees with its messages when another SQLite build wrote some of its entries and that build split some text into words differently: SQLite 3.54.0, for example, treated U+FFFE and U+FFFF as letters. Transcript search then misses messages containing such text, and deleting those messages leaves orphaned index entries behind.

The check is FTS5's content-aware `integrity-check` (rank 1), which re-derives every index entry from the stored messages. It holds the conversation store's write lock while it runs, so conversation syncs skip meanwhile; on a store of a few million messages it takes several minutes. A rebuild re-indexes every message from the stored content with the running SQLite and changes no message: it rewrites only the index. Before a rebuild the command requires free space on the store's volume of twice the larger of the index's current size and its indexed text, plus 256 MiB, because the rebuild is one transaction and the WAL holds the whole new index until it commits; short of that, it rebuilds nothing.

When every index passes, the store records this SQLite build as verified. A later write by a build whose tokenizer differs withdraws that record in the same transaction, and the dashboard and `cache-sync` then repeat the check automatically (after an upgrade, after such a write, and every 30 days; at most one automatic attempt a day). This command runs the same check on demand, whatever that schedule says.

`--check` runs only the check: an index that disagrees is reported (exit 1) and the store is recorded as unverified, but nothing is rebuilt; when every index is consistent it records the store as verified, like the full command. A check that is interrupted or cannot finish leaves the store unverified, so the automatic check runs again a day later. The command does nothing and exits 3 while a conversation rebuild is pending (`conversation_rebuild_claude_pending`, `conversation_rebuild_codex_pending`, `conversation_search_split_pending`, `conversation_title_fts_backfill_pending`, or a required index missing), because that work clears or refills the indexes; run it again afterwards. It also exits 3 without checking when another cctally process holds the conversation store's maintenance or sync locks.

### Text output

One line per index, then a summary line:

```
conversation_fts        out of date → rebuilt in 6m 12s → consistent
codex_conversation_fts  consistent (checked in 58.3s)
conversation_title_fts  consistent (checked in 0.1s)
Search indexes match this SQLite's tokenizer (3.54.1).
```

An index the check could not read prints `not checked:` with SQLite's error, and a rebuilt index whose re-check failed prints `not re-checked:` with the error; a rebuilt index is always re-checked, even when another index was refused or failed. The summary goes to stdout when every index is consistent and for a `--check` finding; otherwise it goes to stderr: the pending-rebuild, busy and no-FTS5 lines, and, after a disk refusal or a rebuild that did not converge, a line saying the indexes are still out of date and to run the command again (after freeing space, for a refusal). A busy summary also covers a lock or I/O error on any write after the store opened; the per-index line names the actual error.

### `--json` fields

`schemaVersion` (always first, `1`), `outcome` (`verified`, `mismatch`, `repair-failed`, `disk`, `busy`, `deferred` or `unavailable`; `store-unavailable` when `conversations.db` could not be opened, `error` on a database error after it opened), `indexes[]` (`name`, `before` and `after` each `consistent`/`mismatch`/`error`, `action` `none`/`rebuilt`/`refused`, `seconds`), `deferredBy` (the pending marker or the missing index, when deferred), `sqliteVersion`, `fingerprint` (the tokenizer fingerprint this run recorded: null unless the outcome is `verified` and the certifying check took at least 2 seconds, since below that a re-check under a new SQLite costs less than computing the fingerprint), `state` (`verified` or `unverified`, with `reason`, `verifiedAt`, `lastAttemptAt`; `reason` is `verified`, or for an unverified store `legacy` or `new` (never verified; with or without messages), `checking` (a check started and did not certify: every check withdraws the verification when it starts and only a check that finds every index consistent restores it), `mismatch` (a check proved an index inconsistent) or `unlisted-build` (a write by a SQLite build whose tokenizer was not verified)), and `needBytes`/`availBytes` (whenever the disk guard ran: the largest free-space requirement it evaluated in this run and the free space measured at that evaluation, whether or not it refused; null when no rebuild was considered). When the store cannot be opened, `--json` still prints the envelope, with `outcome` `store-unavailable`, an `error` key holding the opener's error, an empty `indexes`, a null `state` and null `fingerprint`, `needBytes` and `availBytes`, and exits 3. A database error from the check's own reads after the store opened (a malformed store, an I/O error) prints the same envelope with `outcome` `error` and the error, and exits 3.

### Exit codes

`0` every index is consistent, after any rebuild; `1` `--check` found an index that disagrees with its messages; `2` usage; `3` (staged) busy, FTS5 unavailable, deferred to a pending conversation rebuild, a rebuild that did not converge, the disk guard's refusal, or the store could not be opened.

## Notes

- **Failure recovery.** A failed migration writes a block to
  `~/.local/share/cctally/logs/migration-errors.log` and renders a
  one-line banner on the next interactive command. Read the log; fix
  the root cause; the next `open_db()` retries automatically. If the
  failure is environment-specific (e.g., FK collision unique to your
  data), `cctally db skip` is the escape hatch.
- **No `down()`.** This framework does not support rollback / down
  migrations. Per-migration transactional safety inside `BEGIN`/`COMMIT`
  handles partial-failure rollback; full reversibility is not a goal.
- **Banner suppression.** All `db` actions self-suppress the migration-error banner
  (the whole `db` namespace shows failure state in its own output or is
  mid-fix). Other interactive commands continue to render the banner when
  failures are pending.
- **`db status` is read-only and uses raw `sqlite3.connect()`.** It
  does NOT go through `open_db()` / `open_cache_db()`, and therefore
  does NOT trigger the migration dispatcher on this invocation.
  Rationale: a poison-pill failed migration shouldn't re-fail every
  time you try to inspect state. Trade-off: if a fresh dispatcher run
  WOULD have advanced state on this open, `db status` won't observe
  that — re-run any other cctally subcommand first to drive the
  dispatcher, then re-run `db status`.
- **`db skip` on a virgin install converts subsequent `open_db()` from
  fresh-install to upgrade-user state.** The skip command creates
  `schema_migrations` / `schema_migrations_skipped` (and the marker
  rows it needs) before any `open_db()` has run, so the dispatcher's
  fresh-install detection — which checks whether `schema_migrations`
  existed before its own `CREATE TABLE IF NOT EXISTS` — returns False
  on the next open. Concrete impact: handlers run their bodies
  instead of being stamped via the fresh-install fast-path. The
  framework's existing handlers are empty-table fast-paths or no-ops
  on empty data, so behavior is preserved; this note exists so
  future-Claude doesn't get confused when a migration body executes
  on a brand-new machine after a `db skip`.

## See also

- `docs/superpowers/specs/2026-05-06-migration-framework-design.md` —
  the full design.
- `bin/cctally-migrations-test` — harness covering 9 framework
  mechanics scenarios + per-migration goldens loop.
