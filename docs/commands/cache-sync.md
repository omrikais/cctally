# `cache-sync`

Prime or rebuild the accounting cache (`cache.db`) and the index of your conversations.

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
- Recover a corrupt `cache.db` without moving or unlinking SQLite files by hand. Positively confirmed corruption is preserved for forensics, the complete main/WAL/SHM family is quarantined after live readers drain, and the requested source scope is re-ingested. A broken conversation index is replaced by a new one, also without your help.
- Remove the costs of transcripts that you deleted. Nothing else does: a sync and a rebuild keep them. See `--prune-orphans` below.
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
| `--rebuild` | Read every transcript on disk again from its start. What is found replaces what is stored; the costs of transcripts that are gone, and of turns no longer in their transcript, stay. An interrupted rebuild loses nothing, and the next `cache-sync` goes on where it stopped. Waits up to 30 s for each provider lock and exits non-zero if it could not finish (see Notes). |
| `--prune-orphans` | Remove the costs of Claude transcripts that are no longer on disk. The costs of missing Codex rollouts always stay. |
| `--prune-conversations` | Take conversations older than `conversation.retention_days` (default 90) out of the list and the search index right now. Your transcript files stay. See `--prune-conversations` below. |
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

When Claude Code sessions run inside a git worktree (or any directory) that is later removed, Claude Code deletes that directory's `~/.claude/projects/<encoded-dir>/` transcripts — but the turns were spent, so cctally keeps counting them: no sync, rebuild or dashboard removes them. `--prune-orphans` is the one way to remove them. It removes costs only: the conversations stay in the list, shown as unavailable, until they leave the retention window.

The prune is deliberately conservative. It removes an orphaned file's rows only when it can prove the removal is safe under three gates: the orphan's session is not shared by any surviving on-disk file; cctally's transcript index held every one of the orphan's billable turns as a record of that same file; and none of those turns is physically held by a surviving file (so a deduped cost row a survivor still owns is never dropped). A file whose disk or folder cannot be read now is not an orphan: it is left alone until it can be. Anything that is left in place is reported with its reason, one line per reason:

| Reason in the message | Meaning |
|---|---|
| `their disk or folder cannot be read now` | The volume is not mounted, or a folder above the file cannot be read. Run the command again when it can. |
| `their session goes on in another transcript` | A transcript on disk continues the same session. |
| `nothing shows that they are all of their own file` | The file was gone before cctally indexed its records, or a stored turn is not among them. |
| `another transcript still has some of them` | A transcript on disk holds one of the same turns, or is the same file at another place. |
| `another transcript could not be read` | So it could not be asked. |

Three outcomes, in precedence order:

| Outcome | Exit | Why it ranks here |
|---|---|---|
| The cache lock is held by another process | 1 | Reported first because nothing was attempted at all. |
| The cctally journal could not be written | 1 | Nothing was pruned: an orphan's cost rows are deleted only after their account decisions are recorded in the journal. The command prints `[cache-sync] prune-orphans skipped: the cctally journal could not be written. Check that the cctally journal directory is writable.` |
| Orphans left in place as residuals, or a clean prune | 0 | A residual is work deliberately not done. |

A running dashboard shows the new totals within about a minute after `--prune-orphans` removed something.

## `--prune-conversations`

cctally shows and indexes the conversations that had a message in the last `conversation.retention_days` days (default 90; `cctally config set conversation.retention_days off` keeps all). A running dashboard applies that by itself. `--prune-conversations` applies it now.

A conversation expires as a whole: one recent message keeps all of it. An expired conversation leaves the list at once, and its records leave the index step by step. Nothing else is touched: your transcript files, the costs and all reports stay. With a longer window the next sync reads the files again and the conversations are back, as far as the files are still there.

The command reports the conversations and records per provider. Removing shares an allowance of 4 MiB a minute with the rest of cctally's background writing, so a large backlog can take more than one run: the command then exits 0 with a `stopped early` line, and later runs or a running dashboard do the rest. It skips with exit 1 when another process writes the index; try again shortly.

## Claude cost attribution

Each Claude cost row is attributed to the account that was active when Claude Code wrote it, not the account active when cctally happens to ingest it. cctally decides the account from the active-account readings it recorded around the row's timestamp (the status line and hooks record them) and records each decision in its journal before it stores the row. When no reading on either side identifies one account, the row takes the account active at ingest; `cctally doctor` reports how many recent rows were attributed that way under `accounts.claude_cost_attribution`. Recorded decisions are never re-decided: `--rebuild`, a shortened or recreated transcript, and `--prune-orphans` keep them, and existing rows keep the account they already had when cctally is upgraded.

Because the journal records every decision first, a Claude sync that cannot write the journal does not store a file whose decisions it could not record (files it already stored stay stored, and it moves on to the next file), and exits 1 with one of these lines:

- `[cache-sync] claude sync deferred: the cctally journal could not be written. Check that the cctally journal directory is writable.`
- `[cache-sync] rebuild skipped (claude): the cctally journal could not be written. Check that the cctally journal directory is writable.` No transcript was read again.

If the journal cannot be written while a `--rebuild` reads, the files whose decisions it could not record keep what they had, every other file is read again, and the rebuild reports the files it could not ingest through the usual `[cache-sync] rebuild incomplete (claude): N file(s) failed` line and exits 1; the next sync ingests them. Hooks and other commands defer the same way, silently, and retry on their next run.

When the journal holds a later decision that disagrees with the first one for the same record, the first one is kept and `cache-sync` reports `[cache-sync] N Claude cost attribution conflict(s) recorded: the journal holds a later decision that disagrees with the first one for the same record; the first decision is kept.`

## Compressed Codex rollouts

Codex compresses older rollouts to `rollout-….jsonl.zst`. `cache-sync` reads them as the same rollout they were before compression, so totals, offsets, conversation history and account attribution stay exactly as they were. Reading them needs Python 3.14 or newer (its `compression.zstd`) or the `backports.zstd` package in the Python environment that runs cctally (`pip install backports.zstd`).

Without a decoder nothing already cached is lost: rollouts cctally read before they were compressed keep their history, and rollouts it has never read are counted by `cctally doctor` (`data.codex_compressed_rollouts`). An explicit command prints this once (the Codex hook never does):

    Some compressed Codex rollouts could not be read. Cached history was kept. Use Python 3.14+ or install `backports.zstd` in the Python environment running cctally (`pip install backports.zstd`).

`--rebuild` for Codex history (`--source codex` or `--source all`) refuses before it changes anything when a compressed rollout it would have to re-read cannot be decoded or fails its integrity check. It prints `Codex rebuild refused: compressed rollouts could not be decoded. Existing Codex data was kept.` and exits `3`; the same refusal protects a pending Codex replay that an ordinary sync would otherwise run.

A rollout that moved, to another `$CODEX_HOME` or to another folder, is counted once and keeps its accounts: cctally recognizes it when its file name and everything that was counted of it are the same. Two older copies that both match prove nothing, and then the rollout is counted as a new one.

Slow Codex history maintenance runs off the Codex hook: removing the rows of a moved rollout's old place, and verifying a rollout that changed from plain to compressed before its cached rows are trusted. `cache-sync` performs that maintenance itself after syncing. When a background worker is already doing it, `cache-sync` prints `Codex history maintenance is continuing in the background.` and exits normally.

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
- The conversation index lives beside it, in one file for each provider (`transcripts-claude-<n>.db`, `transcripts-codex-<n>.db`). It holds where each message is and which words it has. The text itself stays in your transcript files.
- Costs and quota are complete before the conversations are read. When the index cannot be finished, a sync says so (`[cache-sync] claude transcript index incomplete: …; core accounting/quota sync is complete`) and still exits 0; with `--rebuild` it exits 1. A copy of a deleted transcript that does not read back from `transcripts-kept.db` is counted in a line of its own and costs nothing else.
- `--rebuild` builds a new conversation index beside the present one and changes over when it is complete, so conversations can be read and searched the whole time. It needs the space of a second index while it runs. A long rebuild prints its share every ten seconds.
- A rebuild that is stopped (Ctrl-C, a crash, a restart) goes on at the next `cache-sync` or in a running dashboard: what was read is kept. When the costs were finished already, the command says so and continues with the conversations.
- After an update from an older version the first `cache-sync`, or a running dashboard, builds the index and takes over what only the old store holds. `cctally doctor` says how far that is. See [Runtime data](../runtime-data.md#transcript-files).
- An interrupted Codex `--rebuild` (a crash, Ctrl-C or a killed process) keeps the costs of what it had not read yet and is finished by the next Codex sync, which reads the rollouts again from the start and keeps the history recorded before cctally tracked accounts unattributed rather than giving it to the account now in `auth.json`. A Codex `--rebuild` whose walk fails a file or defers one on a changing `auth.json` stays pending the same way until that file reads cleanly; until then `cctally doctor` reports the pending or stalled replay under `data.codex_replay`.
- Concurrent ingests are serialized by `fcntl.flock` on
  `cache.db.lock` / `cache.db.codex.lock` for accounting and
  `conversations.db.lock` / `conversations.db.codex.lock` for transcripts.
  Routine auto-syncs that lose the race read the existing store without blocking.
- `--rebuild` is different: it waits up to 30 seconds for each cache or
  transcript provider lock, then exits non-zero if it still can't acquire one
  (for example while a dashboard is actively syncing), instead of silently
  doing nothing and reporting success. Re-run it once the other process
  releases the lock. `--prune-orphans` behaves the same way for the cache lock.
- Corrupt-file recovery of `cache.db` is classifier-gated: lock
  contention, permissions, disk-full errors, and SQL mistakes are never
  destructive recovery signals. Recovery writes a forensics bundle with the
  precise trigger origin, then quarantines the complete SQLite family only
  after the store maintenance lock, every relevant provider lock, and the
  open-handle drain checks pass **and** `integrity_check` confirms corruption.
  An `ok`, unavailable, or unwritable probe preserves the family and propagates
  the original failure. Confirmed recovery recreates the store and
  retries the requested provider plan once. If
  corruption occurs in the Codex leg of `--source all`, Claude is re-ingested
  again on the replacement family; a failed or contended provider walk remains
  non-zero.
- `cache.db.repairing` records a repair PID, kernel process-start identity, and unique claim token. It is a file, or, on a volume without hard links (exFAT), a directory holding that record as `owner`. A live matching owner blocks new opens. Dead, malformed, or PID-reused ownership is reclaimed under the maintenance lock and the marker's own `cache.db.repairing.lock`; platforms that cannot re-read a process-start identity use a bounded 30-minute lease. If a repair is killed at any phase, the next opener or `cache-sync --rebuild` resumes from the surviving corrupt/quarantined/fresh state without manual marker deletion.
- Whole-family quarantine publishes
  `cache.db.quarantine-pending.json` before its first rename. The next
  maintenance-exclusive opener completes the same incident after a killed
  owner or move failure; it does not create a fresh DB until every snapshotted
  main/WAL/SHM member is accounted for in quarantine.
- The costs of a transcript that is gone exist only in `cache.db`, and so do Antigravity calls whose source Antigravity has deleted. Use
  `cctally cache-sync --rebuild`; never unlink a SQLite main/WAL/SHM family
  while any cctally process may still have it open.
- Cost is **not** stored in the cache; pricing-dict updates are visible
  on the next read with no rebuild required.
- A search index that was written by another version of the word splitter (after an upgrade of Python or SQLite) is replaced by itself. [`cctally db reindex-search`](db.md#cctally-db-reindex-search---check---json) checks it on demand.

## See also

- [Architecture · cache.db](../architecture.md#the-session-entry-cache-cachedb)
- [Runtime data · cache.db schema](../runtime-data.md#cachedb-schema)
