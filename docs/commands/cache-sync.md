# `cache-sync`

Prime or rebuild the compact accounting cache (`cache.db`) and independent transcript/search store (`conversations.db`).

## Synopsis

```
cctally cache-sync
    [--rebuild]
    [--prune-orphans]
    [--prune-conversations]
    [--source {claude,codex,antigravity,all}]
```

## Purpose

Most commands trigger an incremental delta-ingest implicitly when they
run. Use `cache-sync` when you want to:

- Force the cache up-to-date *now* (so the next interactive command is fast).
- Rebuild from scratch after deleting `cache.db`, schema changes, or
  pricing-dict edits where you want a clean re-derivation (note:
  pricing edits don't actually require a rebuild — cost is computed at
  query time, not stored).
- Recover a corrupt `cache.db` or `conversations.db` without moving or
  unlinking SQLite files by hand. Positively confirmed corruption is preserved
  for forensics, the complete main/WAL/SHM family is quarantined after live
  readers drain, and the requested source scope is re-ingested. The default
  `--source all` recovery rebuilds both transcript providers.
- Prune cache rows left behind by session directories that were removed from disk (for example a deleted git worktree), without paying for a full rebuild — see `--prune-orphans` below.
- Limit work to one source (Claude, Codex or Antigravity) when another is large.

## Codex tier history after an upgrade

Run `cctally cache-sync --source codex` to fill in tier history for an
existing cache. The first full Codex sync reads retained rollouts, including
compressed history, and updates the existing usage rows. Later syncs resume
from the recorded cursor. This upgrade does not require `--rebuild`.

A report that reads only the cache can refuse automatic pricing while this
work is pending. Run the command above and retry the report. After the sync,
requests without usable tier evidence use the Standard estimate. Changing
the current Fast setting never supplies evidence for an earlier request.

If a missing Zstandard decoder prevents a legacy replay, cctally keeps
the previously readable cache. That can include plain files waiting for
the same replay. Requests with no recorded tier in that cache use the
Standard estimate. Once decoding is available again, sync before relying
on automatic costs for that history.

## Options

| Flag | Description |
| --- | --- |
| `--rebuild` | Drop all cached entries and re-ingest from scratch. It first checks an existing transcript store and safely recovers confirmed corruption. Waits up to 30s for each provider lock; each transcript-provider phase has a 30-minute no-progress ceiling and exits non-zero if incomplete (see Notes). |
| `--prune-orphans` | Remove cache rows for source files no longer on disk, without a full rebuild (Claude cache only; Codex orphans are pruned after every Codex sync, see [Compressed Codex rollouts](#compressed-codex-rollouts)). |
| `--prune-conversations` | Prune conversation transcripts older than `conversation.retention_days` (default 90) right now, without a full rebuild. Reports the rows removed per provider. See `--prune-conversations` below. |
| `--source {claude,codex,antigravity,all}` | Which provider to sync/rebuild. Default `all`. `antigravity` syncs only Antigravity and touches no Claude or Codex state; `all` runs the Antigravity leg after a legacy sync that exited 0. See [Antigravity](#antigravity). |

## Antigravity

`--source antigravity` reads the conversation stores of the official Antigravity clients (see [`antigravity`](antigravity.md#where-the-data-comes-from)) into `cache.db`, then runs its read-model projection. It prints, on stderr:

```
Antigravity: N stores read, M unchanged, K new calls.
```

followed by one line for each coverage gap that applies, such as "N stores could not be read (unsupported format) and are not counted." With no Antigravity store on this machine the direct form prints "No Antigravity data found (no Antigravity store on this machine)." and the default `all` prints nothing for Antigravity, so its output is unchanged.

- **Never pruned.** Antigravity calls stay in `cache.db` after their store is deleted. `--source antigravity` with `--prune-orphans` or `--prune-conversations` exits 2 with "cache-sync: --prune-orphans does not apply to Antigravity; Antigravity history is never pruned." Under `all` the prune runs for Claude and Codex, and "Antigravity: skipped (never pruned)." is printed when an Antigravity store or retained call exists.
- **`--rebuild`** rescans every Antigravity store without deleting a retained call.
- **Exit status.** 0 after a completed sync, whatever stores it could not read; 2 for the data-directory overlap refusal; 3 when the leg raised an error (`cache-sync: <error>`) or migration 059 is not applied.

## `--prune-orphans`

When Claude Code sessions run inside a git worktree (or any directory) that is later removed, Claude Code deletes that directory's `~/.claude/projects/<encoded-dir>/` transcripts — but `cache.db` keeps tracking their derived accounting rows while `conversations.db` retains their transcript rows. `--prune-orphans` safely cleans both stores directly, far faster than re-ingesting everything with `--rebuild`.

The prune is deliberately conservative. It removes an orphaned file's rows only when it can prove the removal is safe under three gates: the orphan's session is not shared by any surviving on-disk file; every one of the orphan's billable turns has full conversation evidence under its own path; and none of those turns is physically held by a surviving file (so a deduped cost row a survivor still owns is never dropped). Anything it cannot prove safe is left in place and reported as a residual — the command tells you how many orphans it left and points you at `cache-sync --rebuild`, which re-derives the whole cache and clears everything unconditionally.

After it deletes an orphan's rows, the prune re-derives the `conversation_sessions` rollup for the affected sessions. That re-derive is refused in any of three states, and the stderr line names the one that actually occurred rather than assuming a version difference. The ordinary state is a running process holding an older embedded pricing table than the one the store recorded, which happens most often when an older binary runs against a store a newer one has already written. The second is a recorded fingerprint that is not a date cctally can order against its own. The third is a fingerprint cctally could not read at all, where it has no evidence about what the store's cost needed protecting from and refuses rather than assuming there was nothing to protect. In every one of them the deletions themselves still commit and the rollup backfill is armed for the next authorized process, but the store is left partially derived, so the command reports the refusal, names the number of affected files, and **exits 3** — a staged failure under `docs/cli-contract.md`, not a usage error. `cctally doctor pricing.conversation_rollup_writer` names the step that clears each state; run the prune again once an authorized process can complete it.

Three outcomes, in precedence order:

| Outcome | Exit | Why it ranks here |
|---|---|---|
| The cache lock is held by another process | 1 | Reported first because nothing was attempted at all. |
| The cctally journal could not be written | 1 | Nothing was pruned: an orphan's cost rows are deleted only after their account decisions are recorded in the journal. The command prints `[cache-sync] prune-orphans skipped: the cctally journal could not be written. Check that the cctally journal directory is writable.` |
| The rollup re-derive was refused | 3 | Outranks a residual report: committed deletions were not followed by an authorized re-derive. |
| Orphans left in place as residuals, or a clean prune | 0 | A residual is work deliberately not done, and `cache-sync --rebuild` clears it. |

## `--prune-conversations`

Conversation transcripts (`conversations.db`'s `conversation_messages` and Codex `codex_conversation_events`, plus their FTS indexes) grow without bound — a normal sync only ever adds. `--prune-conversations` removes transcripts older than `conversation.retention_days` (default 90; set `cctally config set conversation.retention_days off` to disable, or a positive integer to change the window) right now, so you don't have to wait for the dashboard's automatic once-a-day pass.

Eligibility is decided per conversation from the authoritative message rows, never a rollup: a session (Claude) or conversation (Codex) is pruned only when **every** one of its messages is older than the cutoff — a conversation with any recent activity is kept whole. Only transcript rows are removed; cost/usage history (`daily`/`weekly`/`report`/…) and compact Codex analytics metadata are untouched, and everything pruned is re-derivable from the underlying JSONL. Each whole conversation is committed separately while the conversation-store maintenance and provider locks remain held for the full pass, bounding WAL growth without exposing a partially deleted conversation. Deleting rows frees pages inside `conversations.db`; run `cctally db vacuum --db conversations` when a legacy non-incremental store needs explicit compaction.

The command reports the number of sessions/messages (Claude) and conversations/events (Codex) removed. Each conversation's deletion draws on the same 4 MiB/min transcript maintenance allowance a running dashboard's automatic pass uses, so a large backlog can take more than one run: when the allowance is spent the command still exits 0 and adds a `stopped early` line beside its counts, and the remaining expired transcripts are pruned on later runs or by a running dashboard. It skips (exit 1) if a sync or another maintenance operation is holding the conversation-store locks — retry shortly.

You rarely need to run this by hand: the dashboard self-heals these orphans automatically (once at startup and periodically while running), so `--prune-orphans` is mainly for headless or one-off cleanup. Codex orphans need no flag: a Codex sync records them as pending maintenance, and `cache-sync` (or, after a hook-driven sync, a background worker) removes them one rollout at a time, after re-checking that the rollout is really gone.

## Claude cost attribution

Each Claude cost row is attributed to the account that was active when Claude Code wrote it, not the account active when cctally happens to ingest it. cctally decides the account from the active-account readings it recorded around the row's timestamp (the status line and hooks record them) and records each decision in its journal before it stores the row. When no reading on either side identifies one account, the row takes the account active at ingest; `cctally doctor` reports how many recent rows were attributed that way under `accounts.claude_cost_attribution`. Recorded decisions are never re-decided: `--rebuild`, a truncated or recreated transcript, and `--prune-orphans` keep them, and existing rows keep the account they already had when cctally is upgraded.

Because the journal records every decision first, a Claude sync that cannot write the journal does not store a file whose decisions it could not record (files it already stored stay stored, and it moves on to the next file), and exits 1 with one of these lines:

- `[cache-sync] claude sync deferred: the cctally journal could not be written. Check that the cctally journal directory is writable.`
- `[cache-sync] rebuild skipped (claude): the cctally journal could not be written. Check that the cctally journal directory is writable.` The cache was not cleared.

If the journal fails only after a `--rebuild` has cleared the cache, the rebuild has re-ingested every other file, so it reports the files it could not ingest through the usual `[cache-sync] rebuild incomplete (claude): N file(s) failed` line and exits 1; the next sync ingests them. Hooks and other commands defer the same way, silently, and retry on their next run.

When the journal holds a later decision that disagrees with the first one for the same record, the first one is kept and `cache-sync` reports `[cache-sync] N Claude cost attribution conflict(s) recorded: the journal holds a later decision that disagrees with the first one for the same record; the first decision is kept.`

## Compressed Codex rollouts

Codex compresses older rollouts to `rollout-….jsonl.zst`. `cache-sync` reads them as the same rollout they were before compression, so totals, offsets, conversation history and account attribution stay exactly as they were. Reading them needs Python 3.14 or newer (its `compression.zstd`) or the `backports.zstd` package in the Python environment that runs cctally (`pip install backports.zstd`).

Without a decoder nothing already cached is lost: rollouts cctally read before they were compressed keep their history, and rollouts it has never read are counted by `cctally doctor` (`data.codex_compressed_rollouts`). An explicit command prints this once (the Codex hook never does):

    Some compressed Codex rollouts could not be read. Cached history was kept. Use Python 3.14+ or install `backports.zstd` in the Python environment running cctally (`pip install backports.zstd`).

`--rebuild` for Codex history (`--source codex` or `--source all`) refuses before it clears anything when a compressed rollout it would have to re-read cannot be decoded or fails its integrity check. It prints `Codex rebuild refused: compressed rollouts could not be decoded. Existing Codex data was kept.` and exits `3`; the same refusal protects a pending Codex replay that an ordinary sync would otherwise run.

Slow Codex history maintenance runs off the Codex hook: removing the rows of rollouts that no longer exist on disk, and verifying a rollout that changed from plain to compressed before its cached rows are trusted. `cache-sync` performs that maintenance itself after syncing. When a background worker is already doing it, `cache-sync` prints `Codex history maintenance is continuing in the background.` and exits normally.

## Examples

```bash
cctally cache-sync
cctally cache-sync --rebuild
cctally cache-sync --prune-orphans
cctally cache-sync --source codex --rebuild
cctally cache-sync --source claude
```

## Notes

- `cache.db` lives at `~/.local/share/cctally/cache.db`.
- `conversations.db` lives beside it and has independent Claude/Codex cursors and locks.
- Core accounting/quota commits before transcript ingestion. If the transcript
  store is unavailable, a routine sync reports that degradation but retains a
  successful core result; an explicit `--rebuild` exits non-zero because the
  requested full rebuild was incomplete.
- `--rebuild` also exits non-zero when cctally cannot prove its embedded pricing table is at least the one recorded in the conversation store. cctally refuses to rewrite materialized conversation cost from a pricing table it cannot order against the store's, and a rebuild is exactly that write, so it declines the whole operation rather than emptying the rollup and then being refused the re-derive. Three states produce this, and only the first is about a pricing version. The ordinary one is a recorded fingerprint **newer** than this cctally's; run the newer cctally, or restart the process that recorded the newer table. The second is a recorded value that is **not an ISO date**, which no version can order — an upgrade or a restart reaches nothing there, and neither does another `--rebuild`. The third is a fingerprint the pre-check could **not read at all**, because the `cache_meta` SELECT raised: the pre-check uses the fail-closed predicate, so a read that did not happen refuses rather than being treated as a store with nothing to protect, and the step is to release whatever is holding the store and try again. All three name `phase=pricing`, and `cctally doctor` separates them under `pricing.conversation_rollup_writer`, whose remediation names the step that clears each one. A routine (non-`--rebuild`) sync still reports success in any of those states, because message ingestion did succeed there and only the rollup re-derive was declined.
- Large histories can spend much longer rebuilding transcript/search rows than
  compact accounting rows. Explicit rebuilds report the active transcript
  provider and phase (`open`, `sync-start`, `lock`, `prepare`, `ingest`,
  `rollup`/`finalize`, `checkpoint`, `retention`, `close`) with monotonic
  elapsed time, plus file progress every 200 files.
- Each explicit Claude or Codex transcript rebuild runs in its own process with
  a 30-minute no-progress ceiling. Each phase transition or completed/skipped
  source file refreshes that bound, so a large rebuild that is still advancing
  is not stopped by an arbitrary total wall-clock limit. If a phase emits no
  progress for 30 minutes, cctally terminates the worker, exits non-zero, and names
  `provider=… store=conversations.db phase=…`. Already-committed core
  accounting/quota rows remain intact. SQLite rolls back only the active
  transcript transaction and previously committed transcript files remain
  integrity-clean. If the clean full walk/finalization had not completed, its
  durable provider rebuild marker also keeps the partial store retry-required.
  In every phase, re-run the provider-specific command printed in the diagnostic.
- An interrupted Codex `--rebuild` (a crash, Ctrl-C or a killed process after it cleared the Codex cache) is finished by the next Codex sync, which reads the rollouts again from the start and keeps the history recorded before cctally tracked accounts unattributed rather than giving it to the account now in `auth.json`. A Codex `--rebuild` whose walk fails a file or defers one on a changing `auth.json` stays pending the same way until that file reads cleanly; until then Codex transcript ingest waits, and `cctally doctor` reports the pending or stalled replay under `data.codex_replay`. While a Codex transcript pass is held back — by a pending replay, by pending Codex cache maintenance, or because the Codex publication views could not be opened — the transcript step prints a deferral line naming the reason and the command to run again (`[cache-sync] codex transcripts deferred: …`, or `[cache-sync] transcript rebuild deferred: provider=codex …` under `--rebuild`, which names `cctally cache-sync --source codex --rebuild`) instead of `codex transcripts done:`, and the exit status is unchanged.
- Concurrent ingests are serialized by `fcntl.flock` on
  `cache.db.lock` / `cache.db.codex.lock` for accounting and
  `conversations.db.lock` / `conversations.db.codex.lock` for transcripts.
  Routine auto-syncs that lose the race read the existing store without blocking.
- `--rebuild` is different: it waits up to 30 seconds for each cache or
  transcript provider lock, then exits non-zero if it still can't acquire one
  (for example while a dashboard is actively syncing), instead of silently
  doing nothing and reporting success. Re-run it once the other process
  releases the lock. `--prune-orphans` behaves the same way for the cache lock.
- Corrupt-file recovery is classifier-gated for both derived stores: lock
  contention, permissions, disk-full errors, and SQL mistakes are never
  destructive recovery signals. Recovery writes a forensics bundle with the
  precise trigger origin, then quarantines the complete SQLite family only
  after the store maintenance lock, every relevant provider lock, and the
  open-handle drain checks pass **and** `integrity_check` confirms corruption.
  An `ok`, unavailable, or unwritable probe preserves the family and propagates
  the original failure. Confirmed recovery recreates the affected store and
  retries the requested provider plan once. If
  corruption occurs in the Codex leg of `--source all`, Claude is re-ingested
  again on the replacement family; a failed or contended provider walk remains
  non-zero.
- `cache.db.repairing` records a repair PID, kernel process-start identity, and unique claim token. It is a file, or, on a volume without hard links (exFAT), a directory holding that record as `owner`. A live matching owner blocks new opens. Dead, malformed, or PID-reused ownership is reclaimed under the maintenance lock and the marker's own `cache.db.repairing.lock`; platforms that cannot re-read a process-start identity use a bounded 30-minute lease. If a repair is killed at any phase, the next opener or `cache-sync --rebuild` resumes from the surviving corrupt/quarantined/fresh state without manual marker deletion.
- `conversations.db.repairing` uses the same process-start-qualified ownership, in the same file or directory form, while `conversations.db.recovery.json` durably records every transcript provider that must be rebuilt after whole-family quarantine. A killed recovery reclaims stale ownership and finishes the recorded provider set on the next `cache-sync --rebuild`, even when that retry names only one source; the recovery record clears only after all pending provider markers clear. Public transcript readers, bounded title decoration, and Doctor decline the store while that record exists, so an empty or one-provider intermediate rebuild is never published as healthy.
- Transcript integrity probes use a same-volume copy-on-write clone of the
  locked main/WAL family: `clonefile(2)` on macOS, and `cp --reflink=always`
  bounded to five seconds per member on Linux. The clone never falls back to a
  full byte copy. On a volume that cannot clone (HFS+, exFAT, network, ext4),
  the check runs read-only on the live main file when no write-ahead log is
  pending, with the same automatic recovery on confirmed corruption. When
  the write-ahead log or rollback journal holds data, or the store changes
  during the in-place check, the check is skipped with a stderr note and the
  rebuild continues. Stale private probe directories from a killed owner are
  removed under the same exclusion locks.
- Whole-family quarantine publishes
  `<store>.quarantine-pending.json` before its first rename. The next
  maintenance-exclusive opener completes the same incident after a killed
  owner or move failure; it does not create a fresh DB until every snapshotted
  main/WAL/SHM member is accounted for in quarantine.
- Both stores are fully re-derivable from JSONL (except Antigravity calls whose source Antigravity has deleted). Prefer
  `cctally cache-sync --rebuild`; never unlink a SQLite main/WAL/SHM family
  while any cctally process may still have it open.
- Cost is **not** stored in the cache; pricing-dict updates are visible
  on the next read with no rebuild required.
- After the transcript sync (or `--rebuild`'s transcript rebuild), `cache-sync` checks the conversation search indexes against their messages when they have not been verified with this SQLite's tokenizer (after an upgrade, or after a write by a build that splits text into words differently) or were last verified more than 30 days ago, at most one attempt a day, and rebuilds only an index that disagrees; the check never changes the exit code, and [`cctally db reindex-search`](db.md#cctally-db-reindex-search---check---json) runs it on demand.

## See also

- [Architecture · cache.db](../architecture.md#the-session-entry-cache-cachedb)
- [Runtime data · cache.db schema](../runtime-data.md#cachedb-schema)
