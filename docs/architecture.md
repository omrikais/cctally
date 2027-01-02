# Architecture

`bin/cctally` is the executable and re-export surface of a **stdlib-only** Python 3 CLI; it eagerly loads sibling command/glue modules (`bin/_cctally_*.py`) and reusable `_lib_*.py` modules from the same directory. Optional dependencies such as `rich` stay command-lazy. Thin bash wrappers exist for selected commands. The `dashboard/web/` Vite/React island is the one build-time surface; its built output is committed to `dashboard/static/` so the runtime stays zero-dep. This page maps out the major data flows so you can find the right subcommand for the right question.

## Data sources

| Source | Used by |
| --- | --- |
| Claude Code status-line JSON (`rate_limits`) | `record-usage` |
| Claude Code session JSONLs (`~/.claude/projects/**/*.jsonl`) | Claude usage/cost commands that read session data via `cache.db` (`report` without `--sync-current` is stats-only) |
| Codex CLI session JSONLs (`~/.codex/sessions/**/*.jsonl`) | every `codex-*` command via `cache.db` |
| Antigravity conversation stores (`~/.gemini/antigravity{,-cli,-ide,-backup}/**`, or the `ANTIGRAVITY_DATA_DIR` roots) | `cctally antigravity <cmd>` and `--source antigravity`/`all` on `project`, `diff`, `range-cost`, `cache-report`, `explain` and `cache-sync`, via `cache.db` (#1144 S1; see [Antigravity cost coverage](antigravity-cost-coverage.md)) |

## Storage layers

```text
Claude status line / OAuth / operator decisions ──► append-only journal
Codex rollout quota observations ─────────────────► append-only journal
                                                        │
                                 single-flight ingest / derivation
                                 journal derived events before commit
                                                        │
                                                        ▼
                                                   stats.db index
                                               (usage, cost snapshots,
                                                milestones, credits)
Provider JSONL ──► accounting cursor ──► cache.db ──► query-time priced reports
             ├──► transcript cursor ──► transcripts-<provider>-<g>.db ──► transcript readers
             └──► the text itself, read when somebody asks for it ──────► transcript readers

report joins usage × cost snapshots in stats.db by the documented WeekRef.
Dashboard resources compose these stores with explicit provenance and scope.
```

The journal preserves observations, operator decisions, derived events and
completed corrections. `stats.db` is its disposable, epoch-versioned index;
losing the journal loses durable history. Provider JSONL remains the source
for reconstructible accounting and transcript records, rather than being
duplicated wholesale into the journal. See [runtime-data.md](runtime-data.md)
for table details and the authority/connection contract below.

## Authority, connections and service boundaries

| State | Authority and owner | Connection and publication rule |
|---|---|---|
| Provider JSONL | Provider writes; discovery identifies root, physical file and incarnation | Accounting and transcript consumers retain independent byte cursors; advancing one never advances the other |
| Observation journal | Append-only observations, operations, committed derived facts and corrections | Append/fsync under the leaf journal lock; pin a high-water prefix before replay |
| `stats.db` | Disposable journal projection; live derivation goes through `run_stats_ingest` | DELETE/FULL policy; journal events precede the transaction commit; rows and applied-prefix pairs commit atomically; alerts dispatch afterward |
| `cache.db` | Accounting, quota and identity projections; the costs of a transcript that is gone exist only here | WAL/NORMAL; global writer flock before Codex provider flock; source/pricing revisions invalidate derived consumers |
| `transcripts-claude-<g>.db`, `transcripts-codex-<g>.db` | Reconstructible index of one provider's transcripts: where each record lies, what it belongs to, which words it holds, never its text | A rollback journal while it is filled, WAL/NORMAL in service; one generation is published at a time; readers attach accounting read-only and apply account-local TEMP views |
| `transcripts-kept.db` | What no transcript can give back: account ranges, copies of records whose original is gone, the optional archive | DELETE/FULL; registered migrations; never trimmed, never deleted, never replaced in silence |
| Process caches | Disposable accelerators, never durable truth | Generation and all semantic input revisions must agree; cold fallback preserves information |
| Published dashboard | Complete snapshot plus separately owned activity state | `_SnapshotRef` owns activity counters; `SSEHub` coalesces each subscriber to its latest complete delivery |

Product openers are not pure query APIs: `open_db` and `open_cache_db` can run
policy, schema, recovery or maintenance work.
Calling a handler GET therefore does not establish that its transitive path is
free of persistent writes. Raw read-only inspection uses SQLite `mode=ro`
without those openers. Account TEMP tables are connection-local scope, not
persistent writes, and must remain possible in a future query interface.

The target boundary is an initial **in-process Python query service**, followed
by explicit ingestion, projection, publication and maintenance interfaces.
This is a refactoring contract, not a claim those services already exist:

| Interface | Input and output | Invariant |
|---|---|---|
| Query | Provider/root/account scope, window, bounded page, expected generation → rows, provenance, continuation or typed degradation | No persistent mutation/recovery; preserve TEMP account isolation and complete useful fields |
| Discovery | Root identity and consumer position → scoped change batch and high-water | Separate acknowledgement per accounting/transcript consumer; gap/replacement forces explicit reconciliation |
| Ingestion | Source incarnation, byte range and prior cursor → committed changed identities and next cursor | Cursor advances with its own rows; id-stable updates and truncations are changes |
| Projection | Complete change sequence, pricing/account/window semantics → committed generation | Never mix generations; gaps rebuild from authority; old writer cannot publish over a newer generation |
| Publication | Complete projection generation, source watermarks, time deadline → versioned resource | Fresh publication time is not proof of fresh source data; partial hydration is identified |
| Maintenance | Store identity, policy, generation and bounded work budget → resumable progress/refusal | Respect writer/reader admission and preserve last-complete data; no live-family unlink shortcut |

The first proposed module is `bin/_lib_query_context.py`: bounded query
connection ownership, provider/account scope, generation checks and typed
readiness results. It delegates existing domain kernels and initially serves
one conversation reader. No module is added by this documentation change.
Start with query ownership because its transitive mutation is observable and
its interface can be adopted by one production reader before broad extraction.
Retain current Python/SQLite/React/SSE foundations. A process or native helper
requires measured benefit in CPU, memory, failure isolation and end-to-end
latency, including its own startup, serialization and shutdown costs.

Lock acquisition order is maintenance → journal ingest → global cache writer
→ Codex cache writer → transcript maintenance and transcript writers (Claude
then Codex) → artifact retention → SQLite transaction → journal append. Never acquire an earlier
lock while holding a later one. The existing rebuild preservation exception
holds artifact-retention **shared** under stats maintenance **exclusive** while
acquiring cache writers; it is a specific documented protocol, not permission
for a new inversion. A SQLite write transaction never spans a flock acquisition.

Durable identity includes provider, root key, physical source/incarnation,
logical session/message identity, account attribution/provenance, canonical
physical quota window, billing-cycle segments, pricing fingerprint and semantic
mutation/render revisions. Paths and directory basenames alone do not identify
accounts or sessions. A same-id finalization must advance the revision even
when row count and maximum id do not move.

Current publication gives atomic replacement within each retained snapshot;
it does not establish a common source frontier across independently ingested
stores. The target requires explicit per-consumer watermarks and a consistent
generation, with typed degradation when coherence cannot be proved. Never
infer that guarantee from `generated_at`, a content hash or SSE connectivity.

## Store authority services

Every store access runs under an **authority** that names what it may do:
`query` reads, `diagnostic` also reads metadata, `request_writer` also runs the
restricted current-file ingest entries, and `process` holds everything (write,
startup, maintenance, launch). Owner code calls `require_capability`; a refusal
is recorded on the operation's violation latch and raised as
`QueryAuthorityViolation`, a `BaseException`, so a broad `except Exception`
cannot hide it, and publication (`check_publishable`) refuses a latched
operation even when a handler swallowed the refusal. Readers open sessions
through `bin/_cctally_store_access.py` (`QueryService.session`,
`statement_reader`, `held_session`); a session lives for one read unit and
never across computation, because a held stats.db session blocks every
writer's commit.

The dashboard applies this per request and per thread:

| Surface | Ceiling | Notes |
|---|---|---|
| Ordinary GET/POST routes (detail, share, conversations, settings reads) | `query` | Sessions only; a not-ready store answers its typed degraded shape |
| `/api/data`, `/api/events` | `query` | In-memory snapshot. The Doctor block is owner work (AD28): a snapshot without one renders the deferred placeholder and notifies the owner, never gathers |
| `/api/debug/backend`, `/write-io`, `POST /api/alerts/test` | `diagnostic` | Diagnostic sessions; never create, migrate or recover |
| `/api/conversation/events` (live-tail) | `request_writer` | Read phase narrows to `query`; growth runs the request ingest entries |
| `/api/doctor` | `process` | The Doctor gather at `process`, its DB legs through diagnostic sessions, then an owner step |
| `POST /api/sync`, `POST /api/settings` | `process` | Today's refresh and persistence |
| Sync, conversation-sync, Antigravity-ingest, schema-wake, frozen-settle, update-check, obligation threads | `process` | Each pass in its own `operation_boundary`; a violation is logged and the pass's publication skipped |

**The Antigravity ingest worker (#1146).** One daemon thread of a syncing dashboard, `AntigravityIngestWorker` in `bin/_cctally_dashboard_antigravity.py`. It checks the stores' metadata, and reads them into `cache.db` with `sync_antigravity_cache` at most once for each rebuild that ingests; the grant comes from `_make_run_sync_now_locked` after the Claude and Codex operations. Decoding runs in the snapshot child, and writes take the global flock and then the Antigravity flock. Builds never start a read: they publish only a settled store and otherwise ask the worker for one. Under `--no-sync` the thread does not exist. Rules: `docs/antigravity-gotchas.md` § "The dashboard's ingest worker (#1146 S3)".

**The Doctor block (AD28).** Every caller gathers Doctor the same way: at `process`, with only its database legs narrowed to diagnostic sessions. The TUI and dashboard builds run their owner precomputes (Doctor and stats readiness) at `process` outside the build's narrowed reads, and every owner publication carries a Doctor block: the computed one, or a FAIL block when the gather fails (the memo is bypassed). The next build recomputes a FAIL block; under `--no-sync` the obligation thread does, replacing only `doctor_payload` and republishing, on its backoff.

**The read-model cut handle** is the one bounded exception to "a session lives for one read unit": a dashboard or TUI build holds one read-only `cache.db` query session across its consumer section, from the end of its owner phase to its release before installation and before any read of a provider its cut does not cover, under one absolute pin ceiling of 60 seconds from the pin, so that every projection and stamp input reads one snapshot (see *Incremental accounting read models* below). It is admitted once under the interactive read budget (500 ms cumulative per thread) with its typed refusals, and while it is held its read unit's budget is the build thread's, so every accounts, configuration or conversations session the build opens inside the interval draws on what the handle's admission left and keeps its own refusal; a stats.db session draws on the build's own allowance instead (next paragraph). It holds no stats.db session, runs no `process` step while open, and is never opened on a request thread.

**stats.db beside a writer (#1199).** `stats.db` keeps a rollback journal, so an ordinary writer's `stats.db-journal` says nothing about whether a reader may read. A build and a dashboard request therefore admit their interactive stats.db reads inside `stats_beside_writer()`, which skips the wait for that file and lets SQLite arbitrate; every other precheck stays, and `command` and `diagnostic` reads, and an interactive read outside the scope, keep the wait. A build opens the scope once with a 5.0 s allowance over all its attempts, never replenished, and releases every lock before it sleeps. A stats.db read still refused then (contention, an interrupted write to roll back, maintenance, an unreadable header) ends the build: `StatsReadInterrupted` is a `BaseException`, so no leg can record it as an empty panel, and the publisher keeps the frame it holds with the failure's status, or a frame that is still loading when it holds none. A request has no allowance: it retries once and then answers 503, never "not found". A database that is only locked is `StatsDbBusyError` (exit 3), never corruption, at every step of the live `open_db()` up to its schema work.

The ceiling is set inside a per-request `operation_boundary` in `_dispatch` and
cleared on exit, so a keep-alive request starts clean; `send_response` and
`_SnapshotRef`/`SSEHub` publication call `check_publishable`.

**Owner attention.** A query that meets a state only an owner resolves calls
`notify_owner(store, readiness)` (in memory, coalesced, a no-op outside the
dashboard). `_dashboard_owner_attention` routes it: a cache store that is not
readable wakes `_wake_schema_writer` (single-flight, on its own thread); a
transcript index that is not readable, or a file of it that cannot be read as
the index says, wakes the conversation loop; a stats state or a readable-store obligation sets the
owner-attention event, which starts the sync loop's next iteration early
(never before its duty floor) or, under `--no-sync`, wakes the obligation
thread. A request's Codex maintenance debt also wakes the conversations owner
in sync mode; under `--no-sync` it is recorded and left pending, because
draining it can ingest.

**`--no-sync` obligation thread** (`_make_dashboard_obligation_thread`). It
wakes on owner attention, or on a timer while an obligation it drains is
outstanding. The timer starts at the sync interval (at least 5 s) and doubles
after each timed pass that leaves an obligation outstanding, up to 300 s
(`_OBLIGATION_BACKOFF_CAP_S`); owner attention, or a pass that drains
everything, resets it to the sync interval. Each pass performs exactly the
owner opens a `--no-sync` request
thread performed before: owner `open_db()` and owner `open_cache_db()`. No
owner visits the transcript indexes under `--no-sync`. It never calls a `sync_*` or request entry and never starts a Codex worker.

## The session-entry cache (`cache.db`)

Every JSONL-reading command goes through a delta cache:

1. On invocation, `sync_cache()` walks `~/.claude/projects/` (Codex commands use the parallel `sync_codex_cache()` over `~/.codex/sessions/`, with its own `codex_session_files`/`codex_session_entries` tables and `cache.db.codex.lock`).
2. For each file, it reads `(size_bytes, mtime_ns)` and compares to the Claude-side `session_files.last_byte_offset`.
3. New bytes are tail-ingested into the Claude-side `session_entries`. A new incarnation of a transcript (rewritten in place or re-created at the same path, detected by inode and a prefix digest, #789) is re-read from zero instead; a complete, consistent re-read admits a different record that the rewrite put at an occupied offset by rewriting the displaced row in place (#1172).
4. Queries (`iter_entries()`) then run against `session_entries` instead of
   re-parsing JSONL.

**Torn rewrites (#1193):** a re-read of a proven new incarnation that ends on a half-written last line commits nothing but a `session_files.deferred_incarnation` marker (cache migration 061): canonical JSON fenced by the store's `cache_incarnation_id`, the file's committed cursor tuple and the frozen stat the sync observed. The file keeps its last complete incarnation until the line completes. A pre-pass before the up-front change check skips an unchanged marked file with no I/O, refreshes a still-torn one by reading only the committed prefix and the last byte, and hands every other one back to the planner, so the completing read is #1172's planned read of the final bytes. A deferral, a refresh and a #1193 read raced by a write are settled, not outstanding, a deliberate exception to #789's completion contract: until the line completes and a read lands, readiness consumers see the file's previous committed accounting state.

**Concurrency:** `cache.db.lock` is the global compact-cache writer/checkpoint
flock. Claude takes it directly; Codex takes it before its provider-specific
`cache.db.codex.lock`. Schema and recovery work first takes the maintenance
flock, preserving the total order
`maintenance → global cache → Codex provider → Antigravity provider → SQLite transaction`.
An Antigravity writer takes the global flock and then `cache.db.antigravity.lock`;
it skips the Codex slot and never holds it, and no path takes the Codex flock
after the Antigravity flock. A hook-tick Claude leg refused the global flock by
an Antigravity write transaction registers as the #1055 Claude waiter and
waits it out (1 ms polls, the 5 s bound), and every Antigravity writer yields
to a fresh waiter before taking its lock set. Transcript
writers use the independent `conversations.db.lock` (Claude),
`conversations.db.codex.lock` and `conversations.db.maintenance.lock`, so a
large fill never extends the core sync critical section.

**Pricing freshness:** raw tokens remain available for query-time calculation;
some derived costs and rollups are materialized and carry pricing provenance.
Changing an embedded table is not sufficient to certify every retained or
long-running reader. Preserve fingerprint ordering, invalidation and stale-writer
refusal when changing a pricing or query boundary.

**Resilience:** the derived stores can be derived again, with two exceptions.
A turn whose transcript is gone, for any provider, is counted only by the row
that `cache.db` still has: no sync, rebuild or automatic prune deletes it, and
`cache-sync --rebuild` replaces rows file by file instead of clearing them
first (#945). `transcripts-kept.db` is not derived at all. Use
`cache-sync --rebuild` rather than unlinking a live SQLite family. Classified
cache corruption converges through a single forensics-first, whole-family
quarantine contract at open time or during ingest, then retries once. An
`all`-provider recovery restarts the complete Claude→Codex plan because both
providers share the replaced physical family. A durable pending-quarantine
record makes individual main/WAL/SHM renames resumable and forbids recreation
after a partial move. Repair ownership uses PID plus process-start identity so
a dead owner or reused PID cannot permanently wedge readers. Non-corruption
failures never quarantine. If `cache.db` can't be opened (e.g. read-only fs),
`get_entries()` falls back to direct JSONL parse.

**JSONL dedup tiebreaker (v1.12.0+).** Two `type:assistant` rows in a
single `~/.claude/projects/**/*.jsonl` can share the same
`(message.id, requestId)` pair when Claude Code emits a streaming
intermediate (`output_tokens=1`, no `speed` field) followed by a
post-stream finalization (`output_tokens=N`, `speed="standard"`). Cache
ingest and direct-JSONL parse both pick the higher-token row, breaking
ties on `speed`-presence. This matches ccusage's
`should_replace_deduped_entry` (`claude_loader.rs:531`). The cache's
`session_entries` UNIQUE index on `(msg_id, req_id)` is partial
(`WHERE msg_id IS NOT NULL AND req_id IS NOT NULL`); the ingest INSERT
uses `ON CONFLICT(msg_id, req_id) WHERE msg_id IS NOT NULL AND req_id
IS NOT NULL DO UPDATE … WHERE …` to match it.

**Pauses under a writer flock.** A whole-tree Codex walk may pause for at most 0.5 s in total while it holds a writer flock, because every hook and command that writes waits behind it. `_paced_codex_walk` in `bin/_cctally_cache.py` gives the discovery half of that bound and the rest of the walk the other half plus what discovery left unused. The two halves are sibling regions, never nested ones: a nested region hands its remainder to the region around it, so a spent first half would leave the rest of the walk nothing. No pause falls inside a transaction. The second half serves only a whole-tree walk without a deadline: a pause between a hook's deadline check and its file would defeat that check. The full bulk estimate, which runs before the flock, has its own bound of 0.25 s and never spends the walk's.

## Incremental accounting read models (`cache.db`)

The dashboard and the TUI no longer re-walk retained history to publish a warm value. Cache migration 054 feeds every change to `session_entries`, `session_files` and the Codex accounting tables into an append-only change feed, and the read-model owner (`bin/_cctally_read_model_owner.py`) applies it, within fixed per-transaction and per-tick budgets, to versioned projections in `cache.db`: 15-minute slot contributions and rollups per provider, account, model and path, an entry order for partial slots, and session, path and project witnesses (`bin/_cctally_read_model_apply.py`, with the pure per-entry kernel in `bin/_lib_read_models.py`). Each projection generation records the feed sequence it reflects (`applied_seq`); a row is visible at sequence `A` when `v_from <= A < v_to`. Pruning (`prune_feed`, #1152) holds no multi-statement transaction: each prune batch first releases the floor to the highest sequence it will delete, in its own atomic write capped by the head and the lowest live acknowledgement, and then deletes the released events, each write a bounded autocommit statement admitted under an elapsed deadline. An ordinary release waits until 256 events can be released or the oldest of them is ten minutes old (`FEED_RELEASE_EVENTS`, `FEED_RELEASE_SECONDS`, #1271), so that not every sync writes for it; a cutoff, a lost consumer and events already released do not wait.

**The build's cut handle.** A dashboard or TUI build reads its cut and every projection and stamp input in one held, read-only `cache.db` query session, the *cut handle* (`open_build_cut` in `bin/_cctally_read_model_owner.py`, `CutHandle` in `bin/_cctally_read_model_query.py`, spec section 5.5 amendment 5a of #862, revisions 3 and 4). The build's owner phase runs first, at `process`: the ingest, the projector step, the serving decisions and, on the dashboard, the Doctor and envelope precomputes. The owner reads the cut on its own connection; a provider it does not cover, while this process projects, gets one projector step and then the bounded step-2 handoff (`_handoff_capture`). The handoff is admitted in #787's lock order (the maintenance lock shared, then the cache writer flock `CACHE_LOCK_PATH`); under the flock it decides eligibility and the pending tail of every provider the build reads again (not only the ones the earlier read found pending, so a Claude append that landed while Codex lagged is applied with Codex), applies them in one transaction within all four transaction limits and commits; it then pins the handle's snapshot (its admission and first read, `pin_cut_snapshot`) within the remaining D4 time, releases the flock at once, and only then verifies the whole provider set in the pinned snapshot (`verify_cut_handle`): no generation, feed or cut read runs under the flock after the commit. A refusal after the commit (a refused pin, or one past the remaining time) keeps the projector's progress, and the handle is opened after the flock, keeping the prior publication of any provider its snapshot does not cover. Every transition that can invalidate a cut between the commit and the pin either takes the writer flock or needs a lease the step-2 owner holds through the pin. Feed appends take the flock: Claude ingest (`sync_cache`, `_acquire_cache_flock` in `bin/_cctally_cache.py`), Codex ingest (`_sync_codex_cache_locked`, `acquire_cache_writer_flocks`), the rebuild transitions inside those walks (`accounting_rebuild_transition`) and the Codex clear trigger, and every other feed or generation writer (wipe, refill, migrations, db admin, quota finalisation, rederive). Projector application, promotion (`_promote`, the bootstrap's promotion in `bootstrap_step`), enrolment and a new shadow generation (`enrol`, `_start_shadow`), and an explicit `cache-sync` drain (`_cache_sync_drain_read_models` through `drain_through` and `run_projector`) all need the provider's projector lease: `enrol` refuses `leased` while another live holder has it, and every fenced write checks the lease token in `_FENCE_SQL`; the handoff captures every eligible provider, so `owner_phase_capture` checks this owner's fence for each one inside the capture's transaction. Retirement of a serving generation as a replaced pointer and its collection need no live lease on it (`_retire_reason`, `collect_step`), and the handoff captures only providers whose serving generation this owner holds a reader lease on (`_lease_serving`, then `serving.generation in leased`). The remaining unflocked writers cannot move a matched cut: a cut requires an armed feed, so first arming never meets one, and arming an armed store (the owner tick's or `cache-sync`'s `arm_owner_phase`) writes only leaked writer markers, count seeds and `bootstrap_pending` generations, none of which a cut reads; pruning only raises the floor, which a generation at its head is never below; version collection deletes only versions closed at or below the generation's `applied_seq`, invisible at that cut. Otherwise the handle opens once, after every owner step. It opens under its own `query` scope, only on a WAL-mode cache, admitted once under the interactive read budget, with its 2 MiB page cache and mmap off, and the build's cut is read in its snapshot: each provider whose serving generation's `applied_seq` equals its feed head there is covered. A provider still uncovered is kept at its last coherent publication when it has a compatible ready generation and this process has published it (`keep_uncovered`), and is otherwise built cold. A cut is never partial or mixed. No owner step runs while the handle is open (`forbid_owner_step` raises `HeldSnapshotViolation`, a `BaseException`). The handle is released at the last covered read that selects, stamps or authorizes reuse (spec section 1 Amendment F1, F1.2). On the dashboard's full path and on its idle adapter that is inside the source bundle (`_tui_build_source_bundle`): the covered reads are the dispatch stamps, the reuse decisions, the re-clocks of a reused, retained, degraded or kept provider state (their rolling budget day is read through the cut, so they run there), and each covered provider's capture (`_tui_capture_claude_aggregates`, `_tui_capture_claude_budget_domain`, `capture_codex_source_state`); the handle ends right after the last of them (`read_model.release_covered`). The folds (`build_codex_source_state_from_capture` and the Claude fold), the assembly (titles, account scopes, `compose_all_state`, `charge_legacy_source_states`) and the post-build bracket run after it: a state built there is clocked at its own instant and reads nothing, a prior one degraded after a failed fold reads its rolling day in its own short session (`_tui_clock_after_release`), and the bracket re-reads only its stats legs, never the cache legs the handle pinned (`_tui_stats_signature_legs`). Work after the release therefore cannot expire a completed capture. On the TUI the handle ends after the Claude panels, and on a pure-idle tick after the idle re-clock. Every installation-time revalidation (the generation lease, rebuild tokens, external dependencies) still runs immediately before installation. A projection or stamp read after the release raises `HeldSnapshotViolation`. A provider the cut does not cover is never captured inside it: when Codex has no serving generation (a successor still bootstrapping) the source bundle releases the handle right after the covered Claude capture, before any Codex SQL (`_tui_release_for_uncovered_codex`), and when Claude has none while Codex is covered (a Claude generation bootstrapping during an upgrade) it releases right after the covered Codex capture, before the Claude source captures (`_tui_release_for_uncovered_claude`); the uncovered capture reads its own session. That read is bound to the store file and its incarnation, the provider's readiness and generation state (rebuild token, serving generation, whether the cut would now cover it) and, for Codex, its #857 quota dependency's file binding (`_tui_uncovered_binding`), which must equal the ones the handle read; a difference installs nothing (`UncoveredReadMoved`). The provider's own data counters are not bound and may advance. An uncovered Codex state is stamped with the data legs its own snapshot read (its `data_version`, deletion count and quota-dependency stamp), and the build restamps the snapshot's `data_version`, its live legs and its dispatch key with them (`_TUI_UNCOVERED_READ`, `_tui_restamp_uncovered`), so a Codex hook write between the cut and the release never discards the covered providers' result. An uncovered Claude capture is stamped with the Claude entry legs and deletion count its own snapshot read (`_tui_with_claude_legs`); the Claude version and the dispatch key keep naming the dispatch read, which precedes every Claude value the build publishes, because the build's Claude panels were read before the release. Those panels' cold reads still run inside the handle when Claude is uncovered, because the Codex capture needs the shared range their daily panel resolves. Right after the release the generation lease is revalidated in a fresh read (`_tui_revalidate_cut_leases`, `reader_leases_held`): a build whose reader lease on a generation its cut read is gone (another owner collected or took it over during a long build) installs nothing (`GenerationLeaseLost`). Every pin has one absolute ceiling, `PIN_CEILING_SECONDS` (60 s from the pin, well inside the ten-minute generation lease). The pin is stamped inside `QueryService.held_snapshot()`, on the query module's clock, just before the session's first read after `BEGIN` (its readiness read, the one that pins the WAL; `HeldQuerySnapshot.pinned_at`), and `verify_cut_handle` builds the handle before its own reads, so the verification (`capture_cut`, the serving-generation reads) runs under the ceiling too and an expiry there names every provider the build asked for (FIX12). The ceiling is checked at every read boundary of the handle: before each statement, at each fetch boundary of the handle's cursor (`_HandleCursor`, every 256 rows of an iteration) and inside a long statement, where SQLite's one progress-handler slot carries the CPU pacer's checkpoint and the ceiling test as one callback (`combined_progress_handler` in `bin/_lib_cpu_pacer.py`), which interrupts the statement at the ceiling so the read raises `CutHandleExpired`, not `sqlite3.OperationalError`; work after the release cannot expire a completed capture, and the 10 s full-size build P95 is an acceptance limit, not a discard deadline. A read at the ceiling releases the handle and raises `CutHandleExpired`. When a build cannot install (`CutHandleExpired` and its subclasses) it is made once more without a handle, deciding each provider that handle covered on its own (`keep_uncovered`'s keep plan, F1.3): one with a live publication keeps it under its original stamps; a readable, `ready` one with none is built cold once and published with its actual values and no warning; a refilling one keeps section 5.6's freeze or `source_ingest_contended`. The same rule covers a provider the end-of-build readiness bracket finds `ready` at both ends under another rebuild token (a rebuild that started and completed while the build read): with a live publication it is served that publication; with none, a first attempt raises `RebuildStraddled` (another `CutHandleExpired` subclass) and the retry builds it cold, while a retry that straddles again serves it unavailable for one tick, which keeps the call bounded. A cold Codex leg the first attempt completed is reused by the retry only while its provenance still matches (`_TUI_COLD_LEGS`), so one coherent call folds the cold Codex leg at most once. `dashboard --no-sync` builds once with no next tick (`_tui_single_build`), so a pin past its ceiling falls back to its existing bounded cache-only initialization, the cold build with no handle. Every tick records the hold, the peak WAL size and the checkpoint catch-up since the previous handle (`cut_handle_ns`, `cut_handle_wal_peak_bytes`, `cut_handle_catchup_bytes` on `/api/debug/backend`, and the release phase's metadata). A build never projects at request authority, a `--no-sync` owner never projects (and so never runs the handoff), and request routes keep their own short verified reads.

**Bootstrap pages and owner connections.** A bootstrap page holds a number of base rows that adapts to the lock hold its relation's previous page measured (`_next_page_width`, aimed at `PAGE_TARGET_FRACTION` of D4's 50 ms), and the page after an owner-thread gap is sized separately (#862 fix round 2, D-TC1): when more than `PAGE_GAP_SECONDS` (100 ms) passed since the relation's previous page committed, the page runs `PAGE_POST_GAP_FRACTION` (a third) of the width, at least `PAGE_START_ROWS`, and its hold does not feed the width, so the next page gets the width an ordinary measurement gave. The gap is the CPU pacer's pause between two fenced transactions (`pace()` in `run_projector`, about 250 ms), an owner admission wait or a tick start; the page after it runs the same work 2.36 times more slowly, because macOS resumes the thread on an efficiency core or on a performance core not yet back at full clock, and in the dashboard it was 96-99 % of the pages that ran over 50 ms. The replay batches, the scope chunks and the promotions size nothing from an earlier measurement, so the rule is the bootstrap's alone. Every owner write connection owns its WAL checkpoints before its first write: `_begin` arms it (`_arm_wal_checkpoints`, #901 W9), `owner_tick`, `open_build_cut` and `arm_owner_phase` arm their connection before any write, and every owner commit reports its frames to the checkpoint policy (`_commit`, as `_Tx` does), whose size trigger runs the checkpoint after the commit returns. An unarmed owner connection kept SQLite's automatic checkpoint, which copies the backlog other writers left into the main file inside the committing statement, under the writer lock: `owner_tick`'s fresh connection ran the owner phase and the leases before `run_projector` armed it, and in D-TC1's U7j the arm's first commit copied 84,736 frames in 3,513 ms. The step-2 handoff's commit is reported only after its pin (FIX5): nothing runs between its commit and the pin, and `_handoff_capture` reports the commit's frames right after `verify_cut_handle`, the next safe owner point, so they reach the policy at once instead of waiting for the 90 s timer (a size-triggered checkpoint is PASSIVE and cannot move the pinned snapshot). Every committed exit reports them exactly once, in the `finally` that follows the flock's release (FIX7): a refused pin (no snapshot) and a verification that raises (`verify_cut_handle` releases the snapshot before it raises) report too, with no query handle live, and the commit stands while the build keeps its prior publication. The capture's fence memory (each provider's pricing digest and `_remember_fence`, which reads `PRAGMA database_list`) runs after the pin and the flock's release (`owner_phase_capture(defer_remember=True)`, FIX12), while the commit marker stays at the commit itself. The checkpoint the commit made due runs after the handle's release through the keeper's own path (`checkpoint_if_size_due`, `_keeper_attempt_locked` in `bin/_lib_wal_checkpoint.py`): a keeper-yield request, repair marker or pending quarantine published while the handle was live makes the keeper yield with no PASSIVE.

**Catch-up between refreshes.** While a projector backlog is pending, the dashboard's owner loop (`_dashboard_sync_loop` in `bin/_cctally_dashboard.py`, spec section 1 Amendment F1, F1.4 of #862) runs bounded catch-up steps between automatic refreshes. The first comes one spacing after the refresh actually returns, even when the refresh took longer than the interval, and each later one is spaced from the previous step's return. A due refresh, or a pending request, always runs first. A step is admitted only when it fits the slot left before that refresh, through the 250 ms owner tick, pacer admission before the nonblocking `sync_lock` and the 0.5 s pause cap, and only while the slot's combined-duty headroom (0.25 of the slot, less the refresh's thread CPU and the conversation loop's recent duty) can fund it; a busy lock skips the step without blocking. Each step's thread CPU is charged once, through `_lib_tick_stats.charge_catch_up_cpu`, to the next tick record as `catch_up_cpu_ns`, whose backward `period_ns` spans the step. A snapshot publication outside an open tick record on an owner thread (the activity, rebuilding, settle and capture-batch publishes) charges its one sizing walk (`_snapshot_wire_bound`, F1.1) the same way, through the same charge and field; a publication inside a tick is already in that tick's `cpu_ns`, and a request thread's is its route's `requestCpu`. Main-loop duty is therefore `sum(cpu_ns + catch_up_cpu_ns) / sum(period_ns)` in `dashboard-perf` and in the soak harness's receipt and raw-series validator alike.

**Split bootstrap pages and timed holds.** After the page sizing above, ordinary bootstrap pages still held the writer lock up to 66 ms in the production-shape upgrade (#862 M-FULL2), with the owner thread mostly off CPU while other dashboard threads held the interpreter, because the page's source reads and contribution preparation ran inside its `BEGIN IMMEDIATE`. So each page of an applier that names its `page_tables` (the real applier names every versioned projection table) is prepared outside the writer lock and installed in one short transaction (spec section 1 Amendment F1, F1.6). The preparation runs on a private connection (`_PagePreparer`) that attaches the store read-only and keeps one read transaction, so one snapshot gives the page's position, the feed head (the page fence `F_page`), the page's upper id and every read of the applier's `bootstrap_page`; the page tables are temp views over the store whose `INSTEAD OF` triggers record each written row's final image in a temp delta, so the page reads its own writes as it would in a transaction, and nothing it writes reaches the store. The delta becomes a ready-to-write plan per page table: the primary keys to delete, the rows to update grouped by the columns they change, and the rows to insert in order, so the installation does no source read and no contribution arithmetic. The installation, on the owner's connection, is one autocommit statement since #1175 (`_install`): `INSERT INTO temp."_cctally_rmi_install"`, whose generated `INSTEAD OF INSERT` trigger runs the fence's compare-and-set (lease, store incarnation, feed epoch, page position), the generation's compare-and-set on the page progress the preparation's snapshot read (still `building`, same relation position), each page table's deletes, keyed update groups and ordered inserts from the plan staged in TEMP, and the **captured** fence record, so SQLite takes and releases the writer lock inside one `sqlite3_step` and the connection never returns to Python while it holds the lock. A lost compare-and-set raises a designated `RAISE(ABORT)` that rolls the whole statement back and maps to `_FenceLost`. The pages-to-replay switch installs the same way. Before every installation the installer checks its connection: no transaction open and no live write statement (a `sqlite3_next_stmt` walk), `count_changes` off for the call, memory TEMP storage, no TEMP object shadowing a table it resolves unqualified, reserved `_cctally_rmi_` objects equal to their stored form (recreated otherwise, the user's TEMP objects untouched) and WAL journaling. A connection whose TEMP storage is not memory or whose journal is not WAL takes the explicit route instead, the earlier transaction with the same compare-and-set SQL as separate statements and one `read-model-page-install explicit` diagnostic line per connection; an unsafe connection raises `_InstallerInvariant`, which drops the cached fence and makes the caller discard the connection (explicit `cache-sync` reopens one before its next provider). A preparation whose snapshot already shows another position, store or state, and an installation whose fence or position no longer holds, raise `_FenceLost` and write nothing: only the consumer's lease holder writes a building generation's rows, and every page and scope transaction moves `page_seq`, so a fence that still holds means the rows the preparation read are unchanged. A base row committed after the capture is in the feed above the captured fence and is replayed once by the per-side rule. The page is sized from its whole time (preparation and installation), so a step stays within the tick as before. Every ordered read a page makes through the overlay names its ORDER BY columns in its result, so SQLite flattens it and each arm keeps the direct read's ordering index. The split keeps the inline page's bounds: a page is at most its width in rows (never above `PAGE_IDS`), and the tick's absolute deadline is carried through the preparation (checked before it starts, inside its statements by a progress handler, and when it ends) and through the install admission (before anything is written): a page that reaches it is yielded with its progress untouched (`BootstrapProgress.yielded`), the tick ends and a later tick prepares it. A preparation starts only when the tick can finish it (FIX13): each installed split page records its relation's cost per row (`_PAGE_ROW_MS`, its preparation and installation over its width), and a page whose predicted cost (that cost times its width) exceeds what is left of the tick ends the step unprepared, with its width unchanged and `prepare_ms` 0. A relation with no recorded cost is admitted, and so is a page alone in its tick (no split page started a preparation under the same deadline, `_PAGE_TICKS`), so the rule cannot stall bootstrap; the deadline interrupt stays as the backstop. A late yield's time is only a lower bound of the page's cost, so it never grows the width: it shrinks it when that bound alone is above the width's target (a preparation that outlasted the time it had), and a preparation interrupted a few milliseconds after a late start leaves the width as it was. In M-FULL3's production-shape upgrade 1,167 of 7,142 preparations had been started late, interrupted and discarded, and a 3 ms interruption doubled the width. The inline page had no operand-byte or dependent-write bound (its applier's write count was discarded), so the split adds none. A page whose preparation fails on the store's own error (a write outside `page_tables` reads as one) is yielded the same way and prepared again outside the lock on a later tick; only after `PAGE_PREPARE_ATTEMPTS` (3) consecutive failed preparations of the generation's pages is it prepared inside its transaction, with a `read-model-page-prepare` diagnostic line, so a persistent error cannot stall bootstrap. The preparer attaches the store only for the page it prepares and detaches it at the page's end, so between pages it holds no descriptor of the store and a repair or quarantine drain never waits on it. A transaction's hold runs from writer acquisition through commit or rollback, and a one-statement installation's hold is the wall time of its one call, recorded through the same `_Tx._record_hold`: an installation that loses its fence and rolls back records its hold and any overrun too, and the relation's page end (`_PAGE_ENDS`, the gap rule's origin) is the commit time itself, before the post-commit WAL work. The owner phase's `ArmReport.lock_holds_ms` is each step's transaction, from the writer lock's acquisition through its commit, and `ArmReport.post_commit_wal_ms` reports the checkpoint work the commit hands to the policy apart (it used to be counted in the hold: M-FULL2 saw a 3,480 ms post-commit checkpoint reported as a 3,513 ms arm hold). A page's `BootstrapProgress` carries its `prepare_ms` and `hold_ms`.

**Readers.** `bin/_cctally_read_model_query.py` holds the query side. Inside a build every reader reads in the cut handle (`reading`), where nothing can move, so nothing re-verifies the cut mid-build: a hook commit during the build is published by the next build. A cut read outside a build (a request route's own capture, tests: `using_cut`) is re-verified per read in a short query session (head, epoch, readiness and the generation's `applied_seq` unchanged), and a moved one raises `CutMoved`, which sends that consumer to its cold path. A window reads complete slots from the rollups and each partial slot from base rows, deciding a boundary row by its exact instant and by the cold reader's own text predicate, so it admits exactly what the cold kernel admits. Money comes back as exact sums that the consumer rounds once with the node's former semantics (`ieee` for a left fold, `fsum` for an `fsum`/`stable_sum` node). The Claude hero, the forecast's current and trailing weeks, the reset-event trend weeks, the budget spend, the sessions list and the calibrated projection read through it; the CLI commands keep their cold kernels. The calibration drops an entry whose cache-write split is unknown or malformed, which no summed token lane can undo, so each Claude contribution also carries lanes over the entries that filter keeps (their count, raw token-class quantities and weighted units under the covering coefficient era); the coefficient eras are part of the Claude pricing digest, so an era edit reprices like a card edit.

**What the handle covers.** Every cache read unit the build opens while the handle is open borrows its snapshot (`_tui_open_cache_read` returns the handle's connection, whose `rollback` and `close` leave the snapshot to the handle): the cut, every projection reader (the Codex chained readers included), the dispatch-signature legs, the retraction counts, the Codex read scope, the Codex quota dependency (bound to the file the handle opened), the provider versions and the source bundle, so the dispatch and idle keys a build publishes describe the state its projections read. The stats.db reads keep their per-statement sessions.

**Switched consumers.** On the Claude side the hero, the forecast's current and trailing weeks, the reset-event trend weeks, the budget spend and its rolling 24 hours, the sessions list, the projects envelope, the blocks panel and the calibrated projection read the cut's projections. On the Codex side the accounting capture reads them: the period, session, project and account-scope views, the cache report, the budget, the metadata-health partition, the detail-horizon verdict and the quota crossings, for every metadata generation (qualified, partial and unavailable). A projected contribution group stands as one entry whose money is an `ExactFloat` (`bin/_lib_exact_sum.py`): a float to every reader, which still carries the exact sum it was rounded from, so an exact node over groups equals the same node over their member entries bit for bit. An adapter between entry shapes keeps that carrier (`carried_float`). Every consumer whose provider is outside the cut (and not kept) takes its cold path for that build, and both paths publish the same bytes.

**Exact sums at every node.** Every dashboard and TUI money node that was a left fold, a builtin `sum` or a per-entry float fold is the exact sum of the same terms, rounded once at that node of the existing tree, and each parent is the exact sum of its rounded children (spec section 5.3a of #862). The switch is the `_EXACT_MONEY` context variable in `bin/_lib_exact_sum.py`, which `install_build_cut` and `using_cut` set for the whole build, the cold builder (`using_cut(None)`) included, so a cold and an incremental build round identically. The shared kernels accumulate through `money_zero`, `money_add` and `money_value`, and `stable_sum` routes through `node_fsum`; outside a build (every CLI command) these are the old left fold and `math.fsum`, so CLI output and goldens are byte-identical. Inside a build an `fsum` node whose intermediate partial sums overflow publishes its correctly rounded total instead of raising (spec 4.2 item 6). The dashboard's Codex crossing arithmetic is `DASHBOARD_CROSSING_ARITHMETIC = "exact"` in `bin/_cctally_quota.py`. Cross-build accelerators (the session cache, the weekref cost cache, the Group A accumulators, the Codex accounting cache and the projects envelope caches) are keyed to the arithmetic mode by `money_arithmetic_guard`, which clears them on a mode change, so a CLI call in a dashboard process never reuses an exact accumulator or the reverse. The publication oracles compare warm and cold bit for bit; `tests/test_d7_exact_sum_audit.py` audits every regenerated golden against an independent `Fraction` recomputation.

**Stamps.** The top-level `data_version` keeps its nine legs, the optional Codex digest and its fragments, and gains `.k<n>` after the digest and before `.a` once a source deletion has been recorded: `n` is the sum over providers of `accounting_feed_state.retraction_seq`, which the delete and probe triggers increment in the writer's own transaction, read at the build's published cut (`_tui_captured_retractions`; the dispatch signature's own read for a provider outside the cut). A non-maximum delete by any process moves no other leg, so the dispatch signature carries the counts (`SnapshotSignature.retraction_seq`) and an idle dispatch cannot reuse a snapshot taken before the deletion, and `SourceDashboardBundle.retractions` records the counts each bundle was built at, so the provider reuse and retention paths refuse a prior provider state built at another count. Provider versions keep their bytes. The share data digest version (`_SHARE_DATA_DIGEST_VERSION`) became 3 with the exact-sum change (4 since #960), so a basket item saved earlier reads `digest_comparable: false`.

**Leases.** The owner phase holds a `reader` lease on each serving generation before the handle opens (a provider whose generation turns out unleased is dropped from the cut). A lease follows the *installed* publication: a build that captures a replacement generation and is then rejected or kept leaves the installed publication's lease in place, however often that happens, and the lease moves only when the replacement is installed (`note_installed`, recorded by `finish`). The owner's lease maintenance releases only its own `builder` leases outside the generations it maintains, never a reader lease, so collection cannot retire a generation a published value still describes.

**Serving during a rebuild.** While a provider is `rebuilding` under a real refill origin (`writer`, `clear` or `fence`), its base rows are being refilled, so the dashboard build serves that provider's last coherent result instead (`bin/_cctally_read_model_serving.py`): its `SourceDashboardState` with every server-only carrier and, for Claude, the top-level panel inputs of the `DataSnapshot`, with their original stamps. The build's owner phase decides it before the cut handle opens (`owner_phase`), and the build then neither constructs that source nor runs the Claude panel builders, so nothing reads the refilling rows; `sources.all` is recomposed from the frozen and the live provider and titles are re-read and gated per request as before. The first owner phase that observes the rebuild persists the result once, title-free, to `read_model_frozen_publication` under its compatibility key (store incarnation, provider, rebuild token, format, kernel, pricing digest), so a compatible restart during the refill serves it; a process with neither a live nor a compatible persisted result publishes the provider unavailable with the existing `source_ingest_contended` reason. The end of the build re-reads readiness (`finish`, after the handle is released, in a fresh snapshot), so a rebuild that began while the build read is never published from its partial rows, and a build whose provider stayed `ready` records the live result the next freeze uses. The freeze identity enters the render key while one is served, so a frozen snapshot never idles past the completed rebuild, and the freeze is dropped in memory and on disk once the provider is ready again. An `owner` origin (armed without completion evidence) keeps the cold path. A tick that already surfaced a sync or store error runs no projector step, so its open cannot start a second cache recovery in the same tick.

**Retired whole-population owners.** A build the matching cut served to its end retains none of the cold accelerators the projections replaced: the Claude `SessionCache`, projects-envelope memos and shared range memo (T9), the Group A bucket cache and current-bucket accumulator (`_tui_drop_retired_claude_owners`), and the Codex accounting carrier (T10) and its ten derived view caches (`reset_codex_account_scope_cache(keep_counters=True)` at the end of `_tui_build_source_bundle`). The carrier and the Claude caches are dropped once per cold use (`_rm_drop_cold_cache`) and the Codex view caches at the end of every build the Codex cut served, so a later build with no matching cut (bootstrap, a capture the fallback could not make) cold-starts it within its existing budget instead of catching up from a watermark the projections left behind. The weekref cost cache is kept, because the reset-event trend and history weeks still read it on a warm build. A provider generation a cold leg built (its build's cut did not cover the provider: a successor still bootstrapping, the keep-plan retry, a process that does not project) carries the `cold_leg` marker in its `clock_data`, and the first owner build whose cut covers that provider rebuilds it once instead of reusing or idling it (`_tui_cold_leg_retires`), so the drop points above run even when no data moved. The top-level Claude panels are not part of a provider generation: an owner build with no covering Claude cut that reads them cold (a full build) or captures the Claude ranges cold (a full build or an idle tick's bounded adapter, before the capture) records it in a process flag (`_TUI_COLD_CLAUDE_OWED`, beside the owners it filled), and the first owner build whose cut covers Claude runs their drop points after its cut handle ends (the session cache, the projects-envelope memos, the cache-report days and the shared range-aggregate memo, `_tui_retire_cold_claude_owners`), whether it idled or built in full, without rebuilding a panel (#1135); a Codex generation built under a covering cut whose projected capture declined (no projected provenance key) is marked with a decline record instead, retried on the next build and then with a backoff (30 s doubling to 600 s), so a cold result is never reused as if it were the projection and a capture that keeps declining is not retried on every build. A request route's Codex fold serves only its request (section 5.8): `route_private_codex_fold` gives it a route-private accounting carrier seeded from the owner's, the fold gate (`_CODEX_SOURCE_FOLD_GATE`) opens its journal only while no owner section is active, and its generation is always restored, so it never publishes into, clears or checkpoints anything the owner holds. The CLI cold paths keep their kernels unchanged.

**Bounded maintenance children at startup.** The dashboard's Codex maintenance children count toward its process tree, so they are bounded and scheduled (#862 §1 Amendment F2, F2.4, revision 5). A dashboard started with sync defers every Codex maintenance spawn (the prune drain, the inventory bootstrap, the replay drain and the quota verify) from its first startup step until its first full build attempt has exited, whatever its outcome: `_StartupMaintenanceRelease` in `bin/_cctally_dashboard.py` starts the deferral (`_cctally_cache.defer_codex_maintenance_spawns`), and `_startup_maintenance_iteration` ends it in the sync iteration's `finally` (`release_codex_maintenance_spawns`). While deferred, a requester returns `deferred` and does nothing else: no spawn, no throttle or attempt marker, no kept or recorded request. Every requester is re-derived from durable state after the release (the cache's prune, replay and inventory debt by the next walk, or by the accounting tick or conversation pass whose frontier holds a debt-only store; the quota change ledger by the next reconcile that hands it to the verify, which on a dashboard is a drain's settlement, owed in `codex-quota-settlement.owed` when it declined for a transient reason and requested again by the next caught-up tick), so nothing needs to be remembered. A requester other than the walk asks for the prune drain only once the identity inventory is ready, and for the inventory bootstrap before that (`request_codex_prune_drain_in_order`), so the drain's settlement does not decline for a pending inventory. The 3,600 s safety cap from start (`CODEX_MAINTENANCE_DEFERRAL_CAP_SECONDS`) is evaluated when a request is made, so no timer runs. A `_codex-prune-drain` that asks for the verify spawns no second process: once its work is done, its locks released and its attempt record ended, it replaces itself with `_codex-quota-verify` through `os.execv` (`exec_codex_quota_verify_handoff` in `bin/_cctally_quota.py`), keeping its PID and parent; a verify the throttle says is not due is not run, and the drain exits with the ledger's debt intact. A `_codex-quota-verify` pass and a `_codex-prune-drain` still exclude each other in either arrival order: the verify holds `codex-quota-verify-pass.lock` for its pass and takes it only while no drain is alive, and a drain waits for that lock before its work (`_acquire_codex_quota_verify_pass` and `wait_for_codex_quota_verify_pass`). Every sync iteration reaps the dashboard's exited detached children (`_cctally_update.reap_detached_children`), and every detached spawn, in any process, first reaps the children that already exited. Both children read their large populations through `StatementReader.stream`, a page at a time from the unit's snapshot. Hooks and the CLI never defer; the mechanisms are in `docs/codex-gotchas.md` § "The bounded maintenance children (#862 F2.4)".

## The transcript store

Since #945 cctally keeps an index of the transcripts and no second copy of them. The text of a message is read from the provider's own file when somebody opens, searches or exports it.

**Files, all in the data folder.**

| File | Holds | Built again from |
|---|---|---|
| `transcripts-claude-<g>.db`, `transcripts-codex-<g>.db` | the index of one provider, generation `<g>` | the originals and `transcripts-kept.db` |
| `transcripts-active.json` | which generation of each provider is published | the newest finished generation, by an owner; a reader never chooses one |
| `transcripts-kept.db` | the account of every Claude record, copies of records whose original is gone, the archive (`conversation.archive`), metadata of conversations that cannot be read now, the state of old stores, the allowance of background writing | nothing |
| `transcripts-repairs.json` | when an index or the kept store was found broken, so that a bad disk gets two repairs a day | nothing; it may be lost |
| `conversations.db/` and `conversations.db.recovery.json` | an empty folder and a record, which keep older versions of cctally out | the owner |
| `conversations-old-<n>.db` | the store of an older version until everything only it knows is taken over | nothing |

**Modules.**

| Module | Its part |
|---|---|
| `bin/_lib_transcript_store.py` | one index file: schema, batches, search segments, the write-ahead log, the pointer |
| `bin/_lib_transcript_kept.py` | the kept store |
| `bin/_lib_transcript_sources.py` | one adapter per provider: finds sources, reads and parses records, says whether a missing file is gone |
| `bin/_lib_transcript_reader.py`, `bin/_lib_transcript_search.py` | conversations and searches for every reader: metadata from the index, text from the originals |
| `bin/_cctally_transcript_index.py` | ingest and derivation |
| `bin/_cctally_transcript_lifecycle.py` | generations: fill, publish, retire, repair; `owner_pass` is what every owner calls |
| `bin/_cctally_transcript_retention.py` | which conversations are shown and indexed |
| `bin/_cctally_transcript_migration.py`, `bin/_lib_transcript_import.py` | taking over the store of an older version |
| `bin/_cctally_transcript_commands.py` | what `db`, `doctor` and the bulk lane say and do |

**An index is appended to and never repaired in place.** Its records are unique by file and offset, and a record that goes leaves its postings behind. Everything that would rewrite an index (a first install, `cache-sync --rebuild`, a new epoch, parser or tokenizer, damage, a changed set of Codex roots, compaction) is one operation instead: fill the next generation and publish it. A fill commits in batches of at most 32 MiB of searchable text, 128 MiB of input or 2 s, releases its locks between them, and goes on from its committed cursors after a stop. It also merges the search segments that its batches leave (#1271): from 40 segments on, one step of about 4,000 pages after each batch until fewer than 16 are left, and before publication, one step at a time with the lock free between them, until fewer than eight are left. An index in service merges only on its own rules (`automerge` 16, and a step at 800 segments), which are cheap only when it starts with few segments. The generation before it serves until the pointer names the new one. Without one, readers look at the index that is being filled: `_Fill._list` derives what was read so far about every ten seconds, so the list grows from the newest conversation on. An index therefore has an epoch in `user_version` (`INDEX_EPOCH`) and no migrations.

**A read is checked, not trusted.** The index has the SHA-256 of every record. `fetch_records` shows a record only when the bytes at its place still have that digest, so a file that was edited, replaced or linked elsewhere gives a gap with a reason and never other text. A reader closes its store session before it opens an original, because a held session keeps the owner from writing.

**A missing file is not a deletion.** A source is `present`, `changed`, `missing_pending`, `unavailable`, `out_of_scope` or `deleted`. `deleted` needs two complete looks at least 24 hours apart, with the file's volume mounted, its root unchanged and the file found nowhere else. Until then, and after it, the conversation stays in the list with its costs until it leaves the retention window. The accounting side keeps the same states in `transcript_source_state` of `cache.db` (migration `066_transcript_source_state`).

**Who writes.** `owner_pass(provider)` does what is due and stops after its seconds: it takes over an old store, finishes what a stop left, fills, catches up, checks missing files, expires, compacts and repairs. The dashboard's conversation loop calls it (at every pass for the files that the accounting read, and for all folders every five minutes), and so do `cache-sync` and, when nothing is published yet, the `transcript` commands. A large fill of the dashboard runs in the bulk lane. A hook never opens an index. A dashboard request never calls it; the live tail alone adds the new records of the files it follows. A `--no-sync` dashboard never fills an index.

**Known limits (#945).** The copies of a Codex home that is not configured any more have no row in an index, so no time is known for them: `kept_wanted` hides them and `_drop_expired_copies` never drops them, not even after the retention window. A damaged page in the account table of an old store makes those accounts unknown, and the store still counts as readable and goes. A caller that already holds `cache.db.lock` (the full walk, `--prune-orphans`, the two that settle missing files) proves a move under it, so it reads the files of the same name while the lock is held.

**Free disk of an update.** Taking over the store of an older version never needs more free disk than the new store takes, journals and logs included. That store goes only when both providers serve and have taken it over, so a fill beside it leaves out `idx_record_turn_key`, and `_remove_old_sources` builds it once the old store is gone. Until then `_repriced` finds the conversations of a changed cost in one pass over the rows. For the same reason the fill empties the log of `cache.db` from 4 MiB on while the old store is there (`_Fill._make_room`): a log file keeps the length of its largest burst.

**Accounts.** The account belongs to the record. Claude's ranges are in the kept store and are committed before the rows that need them; Codex's are in `cache.db`. An index copies accounts and never decides one. Below the high-water mark of a file today's login is never written.

Core accounting connections never open an index, so it can be missing or in work without blanking the dashboard's accounting and quota panels. The contract for a third provider is in `docs/antigravity-gotchas.md` § "The transcript store's contract for a provider (#945, for #1142)".

## Shared source discovery (macOS)

On macOS the dashboard, the TUI, the hooks and the reporting commands learn which Claude transcripts changed from the operating system's file-change notifications (FSEvents, through `bin/_lib_fsevents.py`) instead of walking every transcript directory. Codex keeps its native discovery, walks and cadence: FSEvents reports the content changes of a file held open for writing only when it is closed, and Codex keeps its live rollout open, so its provider is always reported incomplete (`held_open_writers`) and takes the native planner. Other platforms, and a forced-off mechanism (`CCTALLY_DISCOVERY_MECHANISM=unavailable`), keep today's planner, walks and cadence for both providers.

- **Registry.** One producer at a time holds the lease (`discovery-producer.lock` in the data directory) and appends change and rescan records to a private journal there, with a discovery file carrying coverage (`live` or `released`, a generation, a heartbeat and each root's watermark). A root's watermark is published only with, or after, the records behind it. Only Claude roots are streamed. Each stream drops events that cannot concern its root (anything outside the root's subtree other than a directory event on one of its ancestors, and the data directory's own files) on the delivery callback, so an idle holder rewrites the discovery file once per minute (its upkeep) and an idle covered consumer writes no acknowledgement until a day has passed. A root on a volume that keeps no FSEvents history is never covered: it holds no stream, appends no record, and its provider takes today's planner until the volume gains history. `bin/_lib_discovery_producer.py` is the producer; `bin/_lib_ingest_frontier.py` owns the registry format, the slices and the per-store acknowledgements; `bin/_lib_source_predicate.py` decides which paths are sources.
- **Roles.** A dashboard started with sync runs the producer thread: it holds the lease when it can (`holder`), otherwise it observes (`observer`): wake-only streams over the roots and the registry, and a lease retry every 5 s. `--no-sync` runs no producer. A CLI report, the TUI tick and the hooks are one-shots: a 1 s catch-up, then a covered plan, falling back to today's full path in the same invocation when coverage is not proven or the covered result cannot be certified. A store with no acknowledgement yet (a CLI-only install included) plans full once and acknowledges that certified walk as its baseline, so the next invocation is covered. A one-shot that holds the lease publishes the discovery file once (at its release, within the catch-up budget), and one whose registry cannot be written (a full disk, or a file a privileged run left) takes today's full path.
- **Consumers.** Accounting (`cache.db`) acknowledges its Claude position; the transcript index is no consumer of the registry: it reads what the accounting read and looks through the folders every five minutes. A covered plan reads only the paths its slice names (`targeted`) or nothing (`caught_up`); a rescan, a lost or damaged journal, an unproven root or a rotated population token plans full. Every runtime sync goes through `_cctally_cache.discovery_sync`, which runs the Codex syncs unchanged (no catch-up, no covered plan, no acknowledgement).
- **Derived work.** Claude work that full walks used to trigger keeps its own trigger: the dashboard's look at missing files (`observe_orphan_candidates`), which takes the removals a covered scan recorded and every file whose second look is due, and deletes no cost (#945). Codex quota reconciliation stays on the native Codex passes.
- **Scheduling.** Between two iterations each owner loop of the dashboard sleeps on its own wake event until its next target, and looks at its flags again after at most 1 s (`_wait_for_wake`). That look reads no store and no source. A record wakes each consumer loop through that event, within the loop's existing duty floor; the first iteration that completes the initial population is not charged to the cooldown, and time-driven boundaries (resets, day and week ends, evidence maturity, freshness thresholds) schedule a republication at their instant.
- **Diagnostics.** `/api/debug/backend` carries a `discovery` block of closed enums, counts and durations only (`docs/commands/dashboard-perf.md` reads the endpoint).

## Week boundaries

The hardest part of the codebase. Subscription weeks are anchored to the
`--resets-at` epoch reported by the Claude Code status line — but Anthropic
jitters that timestamp, so the code normalizes to the nearest hour
boundary.

Resolution order (for commands that need a week start):

1. The most recent `weekly_usage_snapshots.week_start_at` (hour-accurate)
2. Explicit `--week-start-name` CLI flag
3. `config.json → collector.week_start`
4. Hard default `monday`

For the `weekly` command, weeks where snapshots exist use the snapshot
boundaries; weeks before the earliest snapshot extrapolate by 7-day
multiples from the earliest known anchor.

## Week matching (`WeekRef`)

`report` joins `weekly_usage_snapshots` × `weekly_cost_snapshots` per
week. The join key prefers exact `week_start_at` (ISO timestamp) and falls
back to `week_start_date` (date-only) for backward compatibility with older
rows that predate the hour-accurate column.

## Pricing

`CLAUDE_MODEL_PRICING` and `CODEX_MODEL_PRICING` are **hardcoded** dicts
in `bin/_lib_pricing.py`. When Anthropic / OpenAI ship a new model:

- Add an entry to the appropriate dict.
- Sessions using unrecognized Claude models log a warning and contribute
  zero cost.
- Sessions using unrecognized Codex models fall back to
  `CODEX_LEGACY_FALLBACK_MODEL = "gpt-5"` pricing with `isFallback: true`
  in JSON output (mirrors upstream
  [`ccusage-codex`](../README.md#acknowledgments) behavior). One stderr
  warning per unknown name per process.

## Codex token semantics

Codex `last_token_usage` follows the LiteLLM convention:

- `input_tokens` includes `cached_input_tokens`
- `output_tokens` includes `reasoning_output_tokens`

Cost formula:

```
(input - cached) * input_rate
+ cached * cache_read_rate
+ output * output_rate
```

Reasoning is **not** added separately.

The fused rollout reader tracks `thread_settings_applied` in file order.
It binds `payload.thread_id` to `session_meta.payload.id` and saves the
normalized `payload.thread_settings.service_tier` with each admitted usage
record. The cursor keeps the terminal tier for the next append.
`--speed auto` prices each entry from this evidence, using Standard when
unknown. An explicit `--speed standard` or `--speed fast` overrides the whole
selection. Fast multiplies the request cost by 2.5 for `gpt-5.5` and its
aliases, otherwise by 2. Incremental reads keep the sum of the selected
per-request amounts alongside the two whole-tier comparisons, including
cache savings. A later settings change leaves earlier sums intact.

## Intentional divergence from upstream `ccusage-codex`

Older Codex rollouts re-emit `event_msg.token_count` with the same
`last_token_usage` after UI/turn_context updates. Upstream
`ccusage-codex` sums every emission (~2× overcount on affected sessions).
This codebase dedups by tracking `info.total_token_usage.total_tokens` and
only yielding when the cumulative strictly advances. See
`_iter_codex_jsonl_entries_with_offsets`.

Result: ~50% lower numbers than upstream on historical data, but matches
the Codex CLI's own authoritative cumulative counter. Fresh Codex sessions
don't re-emit, so new data matches upstream byte-exactly. **Do not "fix"
this back to upstream parity.**

## Schema migrations

Two patterns, one rule each:

- **Column additions** use `add_column_if_missing(...)` — an idempotent guard that adds the column when absent. No marker row, no version bump.
- **Data-shape changes of `cache.db` and `transcripts-kept.db`** (backfills,
  dedups, renames, table rewrites) use their migration registry and schema
  version. A transcript index has none: a new `INDEX_EPOCH` fills a new
  generation. Current
  stats schema changes bump `STATS_INDEX_EPOCH` and rebuild from the journal;
  the stats migration registry describes the legacy, pre-cutover path.

Do **not** write inline `if "<col>" not in cols: ALTER TABLE …` blocks in `open_db()` — that is the anti-pattern the framework replaces.

The operator surface is `cctally db status`, `db skip` / `db unskip` for
registry migrations, `db recover --db cache` for a version-ahead cache, and
`db rebuild --db stats` for the journal index. `db recover --db stats` is
retired. A dev-checkout binary refuses production forward migrations by
default. A supported upgrade needs an explicit prior-package/schema fixture,
recovery evidence and an installed-path check; an old binary is not
automatically a safe rollback. Internal module or derived-schema changes must
preserve the public CLI JSON/exit contracts through adapters and migrations.

## Diagnostics

`cctally doctor` is a pure-function kernel (`bin/_lib_doctor.py`) wrapping read-only inspections of every diagnostic source — install symlinks, hook activity, OAuth state, migration markers, snapshot freshness, dashboard bind safety, update-state files. The kernel takes a `DoctorState` dataclass assembled by `doctor_gather_state` in `bin/_cctally_doctor.py` (the I/O layer reusing existing helpers like `_db_status_for`, `_setup_count_hook_entries`, `_load_update_state`). The same kernel powers the CLI report (text + JSON), the dashboard SSE envelope's aggregate `doctor` block, and the `GET /api/doctor` full-payload endpoint.

## Where to read next

- [runtime-data.md](runtime-data.md) — the files of the data folder and the tables in them
- [`commands/cache-report.md`](commands/cache-report.md) — most complex command, exercises most of the architecture
- [`commands/weekly.md`](commands/weekly.md) — anchor extrapolation and the `WeekRef` story end-to-end
