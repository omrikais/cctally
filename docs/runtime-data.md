# Runtime data

All persistent state lives under `~/.local/share/cctally/` (a dev checkout uses `~/.local/share/cctally-dev/` instead). You can keep it in another folder or on another disk: that path is then a link to the folder, so every path on this page stays valid. See [data-dir](commands/data-dir.md). Nothing here is committed to the repo. Most of it re-derives on demand. When cctally has retained journal data for this installation, `stats.db` is a disposable index derived from the append-only journal under `journal/`: cctally rebuilds or heals it automatically, and deleting it loses nothing. On a pre-cutover installation with no retained journal data, `stats.db` may be the only copy of your recorded history — cctally preserves it, refuses to replace it with an empty rebuild, and points you at guarded repair instead. A few files (`config.json`, `install_id`) "regenerate" only to fresh defaults — the prior value is gone. The file map below is explicit about which is which.

## File map

| Path | Regenerated automatically? | What is lost if deleted? |
| --- | --- | --- |
| `stats.db` | Yes, when journal data is retained — automatically on damage, or on demand with `cctally db rebuild --db stats` | Nothing on an installation with retained journal data: it is a disposable index and every row in it — usage snapshots, cost snapshots, and the percent / 5-hour / budget milestones, reset events and credit floors derived from them — is rebuilt from the journal. On a pre-cutover installation with no retained journal data it may be the only copy of that history, so cctally preserves it, refuses to replace it with an empty rebuild, and points you at `cctally db repair --db stats --yes` instead. |
| `stats.db-journal` | Yes — SQLite auto-manages the transient rollback journal | Nothing after a clean commit or rollback. Never move or delete it while a process has `stats.db` open; physical recovery preserves it with the main file after proving the family is cold. |
| `stats.db-wal`, `stats.db-shm` | Legacy transition artifacts only | Current binaries never create these. If either exists, stop/restart older dashboards and cctally processes and retry the epoch rebuild; cctally leaves the family untouched until every legacy holder drains. |
| `cache.db-wal`, `cache.db-shm`, `transcripts-*.db-wal`, `transcripts-*.db-shm`, `transcripts-*.db-journal` | Yes — SQLite auto-manages them | Nothing once the owning DB is closed cleanly (they checkpoint back into the parent `.db`). Deleting them under a live writer can drop the most recent uncheckpointed writes. |
| `cache.db` | Yes — `cache-sync --rebuild`, or it rebuilds on the next read | Compact accounting, quota observations, source cursors, and Codex thread identity. Re-derived from your `~/.claude` / `~/.codex` transcripts, but the costs of a transcript that is no longer there exist only here: a rebuild keeps them, deleting the file loses them. |
| `transcripts-claude-<n>.db`, `transcripts-codex-<n>.db` | Yes — by the dashboard or `cache-sync` | The index of one provider's transcripts: which conversations there are, where each message lies, and the search index. No transcript text. Two numbers for one provider mean that a new index is being built, or that something still reads the old one. |
| `transcripts-active.json` | Yes — by the next sync | Nothing. It says which of these indexes is in use. |
| `transcripts-kept.db` | **No** | What no transcript file can give back: the account of each Claude message, transcripts whose original file is gone, and the archive if you switched on [`conversation.archive`](commands/config.md). Back it up with `cctally db backup --db conversations`. |
| `transcripts-kept-damaged-<n>.db` | **No** | A kept store that was found damaged and set aside. cctally never deletes it. `cctally doctor` names it. |
| `transcripts-repairs.json`, `transcripts-<provider>.owner.lock` | Yes | Nothing. When a transcript file was last found damaged, and the lock of the process that keeps an index up to date. |
| `conversations.db/`, `conversations.db.recovery.json` | Yes | An empty folder and a small record that keep older versions of cctally from building their large store again. See [Going back to an older version](#going-back-to-an-older-version). |
| `conversations-old-<n>.db` | No — deleted when it is no longer needed | The conversation store of an earlier version, until everything that only it holds is taken over. Leave it alone: `cctally doctor` says how far that is, and names a file that has to stay because a part of it cannot be read. |
| `cache.db.repairing` | Yes — normally removed when recovery finishes; a stale owner is reclaimed by the next cache open/rebuild | No user data. It is an atomic repair-owner record (PID + process-start identity + claim token), not a lock file to delete by hand: a file, or, on a volume without hard links (exFAT), a directory holding that record as `owner`. A directory marker is reclaimed the same way; removing one by hand, as `db repair`'s cleanup-failure message advises, takes `rm -r`. |
| `cache.db.quarantine-pending.json` | Yes — removed only after every snapshotted family member reaches one completed quarantine incident | No user data. Durable interruption state for a partially moved cache main/WAL/SHM family; leave it for the next opener/rebuild to resume. |
| `quarantine/cache.db-*`, `logs/cache.db-corruption-forensics-*` | No — retained incident evidence, bounded by `storage.artifact_retention` | A confirmed damaged SQLite family and its diagnostic metadata. An unconfirmed classified trigger creates only the forensics bundle and leaves the live family byte-for-byte in place; preserve either artifact when investigating recurring failures. Reclaim with `cctally db prune`, which **never deletes** evidence whose cause cctally could not determine. |
| `stats.db.repairing`, `stats.db.quarantine-pending.json` | Yes — normally removed when the repair or recovery that wrote it finishes | No user data, but do not delete one by hand: it keeps every command out of `stats.db` while its files are being moved. `stats.db.repairing` is the owner record of a running `cctally db repair`; the other lists the files a damaged `stats.db` is being set aside with. When the process that wrote it was killed, `cctally doctor` says so and `cctally db unblock --db stats` moves the leftover aside. |
| `stats-recovery-evidence/<timestamp>-<id>/` | No — written by `cctally db unblock`, one folder per run | The leftover recovery file that kept commands out of `stats.db`, and what was left of a missing `stats.db`'s own files. cctally never reads it again and never deletes it, and `cctally db prune` does not touch it. Safe to delete once `cctally doctor` no longer reports the block and your history looks right. |
| `quarantine/stats.db-*` | No — retained incident evidence, bounded by `storage.artifact_retention` (30 days / 20 per family / 4096 MiB by default) | The preserved `stats.db` family from one corruption incident, plus the `manifest.json` recording what triggered it and, once the classifier has run, a `classification.json` recording the cause. Nothing is lost by deleting one: the live index was already rebuilt from the journal. Reclaim with `cctally db prune`. An incident whose cause cctally could not determine, one something is still using, and the newest surviving example of each distinct kind of damage — one example per kind, for as many kinds as `max_shape_examples` allows (8 by default) — are **never deleted automatically**. |
| `logs/stats.db-corruption-forensics-*.json` and the matching `logs/stats.db-corruption-forensics-*/` directory | No — retained incident evidence, bounded by the same policy | The diagnostic bundle captured by the elected recovery owner after maintenance readers drain and before it may mutate the family, and — when there was a non-empty write-ahead log — a copy of the `-wal`/`-shm` sidecars as they stood. A bundle referenced by a rebuild record or a quarantine incident is reclaimed together with it; an unreferenced one is reclaimed on its own. |
| `logs/stats-rebuild-*.json` | No — retained incident evidence, bounded by the same policy | One record per stats index rebuild: why it ran, which mechanism published it, and the post-publication verdict. `cctally db prune` keeps a record whose rebuild has not reached a terminal status, because that is a rebuild still in flight. |
| `logs/stats-heal-events.json` | Yes — a fixed-size ring, capped at 50 entries at write time | The recent auto-heal occurrence history `cctally doctor`'s `journal.auto_heal` check reports. Each admitted occurrence counts its coalesced detectors in one entry and receives the background owner's terminal outcome. It needs no reclamation and is not part of the retention corpus. |
| `quarantine/stats.db-*/classification.json`, `*.bak-*.classification.json` | Yes — rewritten whenever the cause is re-determined | cctally's verdict about what caused one incident, or what wrote one machine-made backup. Deleting it does not lose the evidence, but it makes that evidence unclassified, and unclassified evidence is **never deleted automatically** — so it will be retained until you classify or remove it by hand. |
| `cache.db.lock`, `cache.db.codex.lock`, `conversations.db.lock`, `conversations.db.codex.lock`, `conversations.db.maintenance.lock`, `config.json.lock` | Yes — `fcntl.flock` files, re-created on demand | Nothing — they carry no data. |
| `<store>.repairing.lock`, `<store>.keeper-yield.lock` (for example `cache.db.repairing.lock`, `cache.db.keeper-yield.lock`) | Yes — `fcntl.flock` files, re-created on demand | Nothing — they carry no data. They serialize the removal of the matching repair marker or keeper-yield request. |
| `.<store>.repairing.*.d`, `.<store>.repairing.*.removed`, `.<store>.keeper-yield.*.d`, `.<store>.keeper-yield.*.removed` | Yes — never read by cctally | Nothing. On a volume without hard links, a `.d` directory is a repair marker or keeper-yield request a claim was still preparing when it was interrupted, and a `.removed` directory is one that was being deleted. Safe to remove with `rm -r` when no cctally process is running. |
| `config.json` | Yes, **but only to defaults** | Your saved settings (`display.tz`, the `dashboard.*` keys, `telemetry.enabled`, week-start, budget, alert config, …). It comes back empty/default — your preferences are not recovered. See [configuration.md](configuration.md). |
| `install_id` | Yes, **but as a new identity** | Your anonymous telemetry identity rotates — a fresh random id mints on the next beat, so the install count may count you once more. Equivalent to `cctally telemetry reset`. Never leaves your machine. |
| `hwm-7d`, `hwm-5h` | Yes — climbs back from snapshots | The 7-day / 5-hour high-water-mark floor used by the status line and reports. It re-derives from `weekly_usage_snapshots` and re-climbs on subsequent ticks. |
| `update-state.json`, `update-suppress.json`, `update-check.last-fetch`, `update.lock`, `update.log`(`.1`) | Yes | Update-check bookkeeping plus your "skip this version" suppression — regenerating loses a dismissed-version choice and the last-check time (a fresh check just fires sooner). No user data. |
| `hook-tick.last-fetch`(`.lock`), `logs/` (`hook-tick.log`(`.1`), `stats-writer-guard.log`(`.1`, `.lock`, `.last`), `migration-errors.log`, `record-usage` output) | Yes | Throttle timestamps and diagnostic logs only — no usage data. `logs/` re-creates on the next background call. The stats-writer guard log keeps one rotated 1 MiB generation. |
| `telemetry.last-beat`, `telemetry.notice-shown`, `telemetry.first-seen` | Yes | Telemetry cadence markers (last-beat time, the one-time first-run notice flag, the first-seen grace anchor). Regenerating them may re-show the notice or re-open the 24-hour opt-out grace. |
| `pricing-pack-v1.json`, `pricing-update-state.json`, `pricing-update.last-fetch`, `pricing-update.lock`, `pricing-notice.json` | Yes | The last downloaded [model prices](commands/config.md#model-price-updates), how and when that download went, and which price notice you dismissed. Without them cctally uses its built-in prices until the next download, and the notice can show once more. |
| `stats.db.bak-*` | **No** — a point-in-time snapshot, in three shapes: `stats.db.bak-<timestamp>` written by `cctally db backup`, `stats.db.bak-corrupt-malformed-<timestamp>` preserved by `cctally db repair`, and any copy saved by hand under a name of its own | The snapshot of `stats.db` it holds. On an installation with retained journal data that costs you nothing, because the disposable index it copied is rebuilt from the journal; on a pre-cutover installation it may be the only copy of history the journal cannot supply. Retention sweeps `db repair`'s own copies; `cctally db backup` families need `cctally db prune --include-backups`, and a name cctally does not recognize is **never deleted automatically**. |
| `.cctally-data-dir.json`, and `~/.local/share/cctally-location.json` beside the data folder | No | Written only when you choose or move the data folder. They record which folder is in use, so that cctally refuses a wrong or missing one instead of starting an empty history. Do not edit or delete them; [`cctally data-dir`](commands/data-dir.md) prints the right command for each case. |
| `data.db`, `usage.db` | n/a — legacy | Files from earlier iterations with no current writer. Safe to remove. |

## `stats.db` schema

A **disposable index** materialized from the append-only journal (`~/.local/share/cctally/journal/`), which is the durable truth since the DB journal redesign (§7.1). `stats.db` is stamped at a single `STATS_INDEX_EPOCH` (1013) rather than versioned by migrations; its 13-migration legacy registry is **frozen** (only used to bring a pre-cutover install to the export baseline). A version mismatch — newer or older binary — self-heals by **rebuild from the journal** (`cctally db rebuild --db stats`); `DowngradeDetected`-bricking no longer applies to `stats.db`, and `db recover --db stats` is retired. Corruption self-heals the same way, with no human step. Since #530 the detecting process first elects one durable background owner and returns; that owner waits for maintenance readers to drain, captures forensics, confirms the damage, and replays the journal. The healthy rebuild is **published transactionally into the existing file**, so it retains the inode and leaves no quarantined copy. Physical replacement is reserved for an absent destination or one proven structurally corrupt/unopenable before live mutation, after a cold second drain and preservation of the complete old family. A schema change bumps the epoch, never adds a stats migration.

The live schema includes the snapshot tables below plus the 5-hour, reset/credit, budget, account, journal-index, and framework-ledger tables added since.

| Table | Purpose |
| --- | --- |
| `weekly_usage_snapshots` | One row per `record-usage` tick — 7-day usage % and the optional 5-hour bucket (detailed below). |
| `weekly_cost_snapshots` | One row per `sync-week` — computed USD cost for a week window (detailed below). |
| `percent_milestones` | One row per integer weekly-percent crossing per week per reset segment (detailed below). |
| `five_hour_blocks` | One row per API-anchored 5-hour block, with materialized cost and token totals recomputed each tick. |
| `five_hour_block_models` | Per-model rollup child rows for a `five_hour_blocks` row. |
| `five_hour_block_projects` | Per-project rollup child rows for a `five_hour_blocks` row. |
| `five_hour_milestones` | Per-percent cost milestones inside a 5-hour block (the 5h analogue of `percent_milestones`). |
| `five_hour_reset_events` | Recorded 5-hour reset boundaries / in-place 5h credit segments. |
| `week_reset_events` | Recorded weekly re-anchor events (≥25pp / reset-to-zero auto-credit path). |
| `weekly_credit_floors` | In-place weekly partial-credit floors written by `record-credit` (framework-untracked table). |
| `budget_milestones` | Vendor-tagged budget-threshold crossings — `UNIQUE(vendor, period_start_at, period, threshold)`, `vendor ∈ {claude, codex}`. |
| `project_budget_milestones` | Per-project budget-threshold crossings. |
| `projected_milestones` | Projected-pace alert crossings (the forecast "on track to cap" axis). |
| `journal_effective_events` | Disposable highest-completed-revision summary for journal event ids; active rows carry canonical event JSON and tombstones carry no body. |
| `journal_protocol_violations` | Disposable bounded summary of unacknowledged and operator-acknowledged structural correction-batch omissions. Acknowledged rows retain their audit id and reviewed journal prefix so shallow Doctor surfaces can report WARN without rescanning segments. |
| `schema_migrations` | Migration-framework ledger — applied handlers (name + timestamp). |
| `schema_migrations_skipped` | Migration-framework ledger — skipped handlers (name + timestamp + reason). |

### `weekly_usage_snapshots`

One row per `record-usage` call. Tracks 7-day usage % and (optionally) the 5-hour bucket.

Key columns: `captured_at_utc`, `week_start_date`, `week_end_date`, `week_start_at` (hour-accurate ISO), `week_end_at`, `weekly_percent`, `five_hour_percent`, `five_hour_resets_at`, `payload_json` (raw rate_limits blob).

### `weekly_cost_snapshots`

One row per `sync-week` invocation. Stores the computed USD cost for a week window, plus the calculation `mode` (`auto` / `calculate` / `display`) and optional `project` filter.

### `percent_milestones`

`UNIQUE(week_start_date, percent_threshold, reset_event_id)` — one row per integer percent crossing per week **per reset segment** (the `reset_event_id` column, default `0`, segments a week that was re-anchored or credited mid-week). Written by `record-usage` when a snapshot crosses a new threshold. Stores `cumulative_cost_usd`, `marginal_cost_usd`, and (since A1) `five_hour_percent_at_crossing`.

**Never backfilled.** A milestone written today reflects reality at *that* moment; rewriting it later with current cost would erase the historical marginal-cost signal.

## `cache.db` schema

Re-derived from the transcripts through `cache-sync --rebuild`, except the costs
of transcripts that are gone, which a rebuild keeps. It carries the
compact Claude and Codex accounting/quota estates. The transcript indexes are
files of their own; do not unlink any SQLite family beneath a
live process. A classified corruption trigger reaches recovery only after the
maintenance handshake proves the main/WAL/SHM family has no live handles, then
quarantine is allowed only if the persisted forensics probe confirms corruption.
A sole `integrity_check` result of `ok`, an unavailable probe, an unrelated
probe error, or an unwritable bundle preserves the original family and
propagates the triggering failure. The failed open or ingest is retried once
against the recreated cache only after confirmation;
`--source claude|codex|all` still controls which provider rows are re-derived,
and `all` restarts both provider legs if either leg triggers family replacement.
An atomic pending-quarantine record makes the three family renames resumable;
recreation waits until the complete snapshotted family is present in one
incident directory.

### Claude side

- `session_files` — per-JSONL ingest checkpoint (`path`, `size_bytes`, `mtime_ns`, `last_byte_offset`, `last_ingested_at`, `session_id`, `project_path`)
- `session_entries` — one row per assistant message (`source_path`, `line_offset`, `timestamp_utc`, `model`, `msg_id`, `req_id`, token counts, `cost_usd_raw`)

`UNIQUE(msg_id, req_id)` partial index dedups across resumed sessions.

### Codex side

- `codex_session_files` — same shape plus `last_session_id`, `last_model`, `last_total_tokens`
- `codex_session_entries` — `UNIQUE(source_path, line_offset)` per `event_msg.token_count` event

### Missing transcripts

`transcript_source_state` has one row per transcript file that is missing, moved or not readable now, with the reason and the time of the next look. A file is only called deleted after two complete looks at least 24 hours apart. Costs stay in every state.

### Cost

Pricing-derived cost is **not stored**: it is computed at query time from `CLAUDE_MODEL_PRICING` / `CODEX_MODEL_PRICING`, so a pricing-dict edit takes effect on the next read with no invalidation. The one recorded-cost value that *is* cached is `session_entries.cost_usd_raw` — the raw `costUSD` from the JSONL line when the vendor supplied one (most modern Claude Code sessions omit it).

## Transcript files

cctally keeps an index of your transcripts and reads their text from the original files, so it needs a fraction of their size. The page [dashboard](commands/dashboard.md) describes the reader and its privacy gate.

`transcripts-claude-<n>.db` and `transcripts-codex-<n>.db` have one schema. `record` has one row per message or event with its file, place, length and checksum; `file`, `conversation`, `thread`, `turn`, `touch`, `word` and the title tables describe where they belong; `fts` and `conversation_title_fts` are the search indexes. The views `conversation_messages`, `conversation_sessions`, `codex_conversation_messages`, `codex_conversation_events` and their neighbours show the same rows under the names of the old store's tables, without the text. The schema has a version of its own (`user_version`) and no migrations: another version means another file, built from the transcripts.

`transcripts-kept.db` has registered migrations, which `cctally db status` lists. `account_range` and `exact_account` say which account a Claude message belongs to, `copy_source` and `copy_chunk` hold transcripts as compressed blocks, `carried_conversation` holds what is known of a conversation that cannot be read now, `progress` says how far the old store is taken over, and `allowance` limits background writing.

### Going back to an older version

Versions up to v1.83.1 cannot open the folder `conversations.db/`, and later ones refuse the record beside it, so by themselves they leave the new files alone and show no conversations. To use one of them with its own conversation store again:

1. Stop every cctally process, the dashboard included, and install the older version.
2. In the data folder, delete the file `conversations.db.recovery.json` and the empty folder `conversations.db/`.
3. Run `cctally cache-sync`. The older version copies all transcripts into a new `conversations.db`, which takes a long time and about as much space as the transcripts themselves.

The older version cannot see what is in `transcripts-kept.db`. Keep that file: when you update again, cctally takes over the store that the older version built and goes on with its own files. You can delete the other `transcripts-*` files.

## Safe destructive ops

```bash
rm ~/.local/share/cctally/hwm-7d            # high-water mark resets, re-climbs from snapshots
cctally cache-sync --rebuild                # explicit cache rebuild
cctally cache-sync --source codex --rebuild # Codex half only
```

Never unlink a `.db` file beneath a live dashboard or other cctally process: SQLite's main, `-wal`, `-shm` and `-journal` files are one family. Use `cctally cache-sync --rebuild`, which builds a new transcript index beside the one in use and leaves that one alone until the new one is ready.

Three files deserve a harder pause: `transcripts-kept.db` holds transcripts and accounts that nothing else has, `stats.db` (and
any `stats.db.bak-*` that is your only backup of it) holds weeks of history that
cannot be recovered, and `config.json` comes back only as empty defaults, so
deleting it discards your saved settings.
