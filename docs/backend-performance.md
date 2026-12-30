# Backend performance: the read model, hot paths, and invariants

This is the qualitative contract for cctally's backend read model — what owns which data, where request time goes, and which invariants must never break. It is deliberately a public architectural doc (a contract, not secrets), consolidating knowledge that previously lived only in scattered gotchas docs and session memory. It cross-links to [architecture.md](architecture.md) and the private `docs/*-gotchas.md` files rather than duplicating them.

Quantitative budgets (how many milliseconds a warm rebuild "should" take) are **not** here — versioned acceptance contracts and benchmark receipts carry them. Historical M3 microbenchmarks remain historical evidence, with their original policy limits. This doc is the shape; the numbers live with the benchmarks. For live introspection, use the opt-in instrumentation described in [Introspection](#introspection-cctally_perf_trace--apidebugbackend).

## 1. Read-model ownership

cctally separates durable authority, disposable indexes and process accelerators. Knowing which tier owns a fact tells you whether it is authoritative, re-derivable, or a per-process accelerator — and therefore what you may safely rebuild.

| Tier | Store | Owns | Re-derivable? |
| --- | --- | --- | --- |
| Authoritative | Append-only observation journal | Observations, operator decisions, committed derived events and completed corrections. Provider JSONL separately owns reconstructible token/transcript records. | **No** — preserve the journal and its provenance. |
| Journal-derived index | `stats.db` | Weekly usage, milestones, reset/credit/account state and applied journal prefix. | **Yes** — epoch-versioned replay/rebuild, preserving journal-first commit and alert rules. |
| Core derived read model | `cache.db` | Compact Claude/Codex accounting entries and cursors, quota observations, Codex thread identity, and the `mutation_seq` change-signal counters. | **Yes** — re-derived from local JSONL by `cache-sync --rebuild`; direct readers may fall back to JSONL where documented. |
| Transcript derived read model | `conversations.db` | Claude prose, Codex physical/normalized events, browse rollups, file-touch axes, AI titles, and FTS indexes. | **Yes** — independently re-derived from the same JSONL without blocking the core cache. |
| Per-process accelerators | dashboard in-memory caches | Signature-keyed rebuild state in `bin/_lib_snapshot_cache.py`: the reconcile caches, bucket/session caches, the Codex dirty-path accounting population, and the idle-dispatch `(signature, snapshot)` memo. | **Yes** — dropped on process exit; re-warmed on the next rebuild. Never persisted. |

Above those stores sit the **endpoint groups** the dashboard serves: the snapshot/SSE spine (`/api/data`, `/api/events`); the conversation viewer (browse/search/reader/find/live-tail under `/api/conversation*`); share/export; and doctor/update. Product openers can perform schema, recovery and maintenance work, so a GET is not itself proof of a persistent-write-free call graph. See [architecture.md](architecture.md#authority-connections-and-service-boundaries) for the current and target connection contracts.

## 2. Hot-path map

The map below is written in the **same phase vocabulary as the instrumentation** (section 2 of the Session A spec), so this doc and `/api/debug/backend` name things identically. A phase wraps a structural seam, never a per-row loop; row volume is captured as a `count`, not as N timed phases.

### The snapshot spine (`_tui_build_snapshot`)

Every dashboard rebuild is a three-path dispatch keyed on a cheap composite `signature` (MAX-id descents over `cache.db` + `stats.db`, the reset-event change-signal, and a generation counter):

- **Idle** — signature unchanged and no wall-clock day/week/month boundary rolled over ⇒ reuse the prior snapshot's heavy rows, re-patch only time-derived fields, and return. This cheap builder path does not establish whole-process idle CPU: discovery, transcript maintenance and other workers must be measured in the same phase. Phase: `idle-decision`.
- **Warm/cold rebuild** — signature moved ⇒ run the builders. Under the `snapshot` root the phases are: `sync` (the once-per-rebuild ingest, which nests the `sync_cache` seams below), `signature`, the three `reconcile.{weekref, projects_env, cache_report}` phases (each carrying its `use_*_cache` hit boolean as meta — the only place those build-time locals are observable), the builders `build.{current_week, forecast, trend, sessions, milestones, weekly_periods, monthly_periods, projects_envelope}`, then `doctor` and `envelope.precompute`.

The reconciles run **once per rebuild** (not once per SSE client): they refresh the signature-keyed accelerator caches so each builder can opt into an incremental read instead of a full-window walk. A failed or absent reconcile always falls back to direct compute — byte-identical output, just slower.

For a Codex-active warm rebuild, cache migration 044's durable accounting
change ledger identifies the dirty `(source_root_key, source_path)` pairs. The
source builder reloads those paths, replaces their prior immutable entries,
and updates only the affected daily/monthly/weekly/session/project/account
groups. A cursor gap, whole-store clear, range regression, or semantic-key
change takes the cold path. The ledger is an invalidation index, never an
authoritative store: `codex_session_entries` remains the re-derivable source
population.

### Ingest (`sync_cache`)

Ingest is the other hot path, shared by every JSONL-reading command through the read-through delta cache. Under the `sync_cache` root, the core path acquires only `cache.db.lock`, discovers files, and writes compact accounting/cursor state. Transcript parsing, file touches, FTS triggers, and browse-rollup recompute run later through `sync_claude_conversations` / `sync_codex_conversations` on `conversations.db` and their independent locks. The core commit therefore remains available even when transcript work is slow or unavailable.

As of #279 S2, `cctally cache-sync` traces one shared `cache-sync` root with `sync_cache` (the Claude ingest) and `sync_codex_cache` (the Codex ingest) as children, so a single flushed tree carries both vendors. The Codex sync now carries the same coarse `flock`/`discover`/`walk` seams as the Claude sync (its `walk` counts `files_processed`, never per-row).

The dashboard adds a writer-fed fast-negative in front of those plans. An
exhaustive, clean provider sync may mint a process-local certificate only when
its durable full-walk sentinel is present and the installed hook configuration
contains the exact executable handler shape for every supported activity
event. The journal cutoff is captured before that sync; activity appended while
the walk runs therefore belongs to the following tick rather than being
silently consumed by the new certificate. Later ticks consume the private
bounded activity journal, compare the cache inode and schema, maintenance
markers, hook-config identities, and the saved directory set, and inspect only
ticketed cursors. A clean negative calls neither provider sync and performs no
source-path query, glob, or whole-estate file stat. A ticket targets the named
provider path on that same tick only after strict resolution proves it is an
existing JSONL below a configured provider root.

The certificate is deliberately fail-closed. A missing or malformed journal,
journal replacement/truncation, an untrusted hook setup, schema or maintenance
change, directory add/delete/rename, cursor gap, same-path database replacement,
an incomplete full-walk sentinel, or recovery ambiguity takes the existing full
path. A hook ticket-write failure removes the marker before the hook returns, so
the next ordinary tick cannot reuse a caught-up certificate. A failed pre-walk
cutoff remains a distinct non-certifiable result rather than being recaptured
after the walk, and marker identity plus bytes are read from one descriptor so
atomic replacement cannot splice two generations. Because `cache.db` is one
physical family, a corruption recovery promotes both providers to full and
restarts them against the replacement store in the same refresh. Publication
stays on the last complete snapshot if either replacement-store result is
contended, deferred, torn, failed, maintenance-failed, or otherwise
non-certifiable. The journal paths and certificate identities are never
published.

Every guard above compares evidence that some writer must produce. A provider
whose hooks are absent, disabled, or untrusted by its host application appends
to files the store already tracks without moving any of them, so its
certificate would otherwise stand for the life of the process. A certificate
therefore also expires on elapsed time alone, after
`FRONTIER_CERTIFICATE_MAX_AGE_SECONDS` (120 monotonic seconds) measured from the
exhaustive walk it rests on. The expiry is checked before any database or
filesystem work and reports the `certificate_expired` reason. This bounds
eventual reconciliation after expiry, at a cost of a full walk per expired
consumer/provider certificate. It does not bound source-to-visible latency to
120 seconds: in-flight walks, cooldown, independent consumer timing and later
publication also contribute. Only an exhaustive walk restarts that
clock: committing a caught-up or targeted plan advances the journal cursor
without reading any source the tickets did not name, so neither a steady tick
rate nor a steady ticket stream over one busy file can defer the walk.

While Codex sessions are active, the accounting and the transcript certificate
would expire together. The dashboard's periodic loop then replaces the
accounting one early, with one extra walk (`certificate_separated`, #1218), so
that the two walks do not share one CPU burst. An idle dashboard adds no walk,
and its two walks can still coincide.

`bin/cctally-bench` registers `frontier.caught_up` over a full-seeded two-
provider store and reports the total tracked provider-file count beside the
timing. This is the reproducible scaling discriminator: the baseline and
tiny/small runs show whether the validator remains proportional to roots and
tickets rather than silently returning to all retained rows.

When tracing is armed, the standalone ingest tree is retained separately from
the final snapshot tree instead of being overwritten by it. Its bounded seams
are `ingest.store_open`, per-provider `frontier`/`flock`/`walk`, `accounting`,
`projector`, and `recovery`. `build.source_bundle` separately attributes
`source.store_open`, signature, quota, projection, accounting, accounts,
models, serialization, and reconciliation. No phase is emitted per row.

### Cache-state diagnostics

Core signature legs and accounting row counts are queryable from `cache.db`; transcript row counts and rebuild flags belong to `conversations.db`. They are **not** timed phases. `/api/debug/backend` computes the available diagnostics at request time even when tracing is off.

## 3. Invariants that cannot be broken

These hold regardless of performance work; a change that violates one is a bug even if it is faster.

- **Privacy gate.** The `/api/debug/backend` diagnostic is loopback-only, always — its primary check is the unspoofable loopback TCP peer, with an IP-literal loopback `Host` as anti-DNS-rebinding defense-in-depth. It never consults `dashboard.expose_transcripts`. (The transcript endpoints have their own, deliberately more permissive, gate.)
- **No transcript text in diagnostics.** The diagnostic surfaces leak only timings, counts, flag names, signature legs, and already-safe cache-table names — never prompt/prose/paths.
- **Doctor never changes your data.** `doctor` gathers and reports; it never heals or migrates, and it is read-only except its disposable journal-scan cache (`journal/.doctor-scan-index`).
- **Both derived stores are re-derivable.** `--rebuild` may reconstruct them from JSONL, but code must never unlink a live SQLite main/WAL/SHM family.
- **Byte-identical CLI stdout.** Instrumentation and diagnostics change no command's stdout or `--json` output. `CCTALLY_PERF_TRACE` writes only to stderr. No golden moves.
- **`mutation_seq` change-stamp correctness.** An id-stable in-place finalization UPSERT still advances the per-file `mutation_seq` leg, so the dashboard leaves the idle path and recomputes exactly the affected bucket. A signature that fails to move on a real data change silently serves stale rows.
- **Leading-and-trailing-edge cache eviction.** Signature-keyed accelerator caches must evict at both edges of their window — a leading-edge-only eviction leaves stale trailing buckets that a later read wrongly reuses.
- **Codex dirty-path completeness.** Every accounting insert, semantic update, delete, and project-identity metadata change must advance migration 044's accounting sequence and retain both old and new path identities where they differ. A destructive clear emits one full marker. If a consumer cannot prove an unbroken sequence, it must rebuild cold.
- **The sync loop's duty bound.** The background rebuild loop rests at least as long as its preceding wall-clock work. This bounds that loop's wall-clock duty, not aggregate process-tree CPU; independent workers and child processes must be charged separately. See below.
- **The conversation loop's duty bound.** The transcript ingest thread carries the same 50% property, measured over its whole pass — open, both syncs, retention prune and close. Both loops are bounded; neither bound may be expressed through the other's helper. See below.

### The sync loop's duty bound (#313, extended by #583 S2)

The dashboard's background loop rebuilds the snapshot, then cools down before the next rebuild. The cooldown is `max(interval, work)`, where `interval` is `--sync-interval` and `work` is the duration of the rebuild that just finished. So the next rebuild starts at:

```
next_start = (t0 + work) + max(interval, work)
```

which makes the period `work + max(interval, work)`, and therefore never less
than `2 * work`. This is a wall-time scheduling rule, not proof of a 50% CPU
ceiling across threads or a freshness guarantee. Consequently `--sync-interval`
is a floor on cooldown, not the publication period: raising it slows
publication, and lowering it below `work` has no effect.

#583 S2 added a request-driven start, so a queued manual refresh no longer waits out a full interval. It is bounded by the same rule: the earliest a queued request can begin is `t0 + 2 * work`. That floor is never later than the automatic deadline — when `work >= interval` the two coincide, and when `work < interval` the deadline is strictly later — so a queued request is always served at or before the tick it would otherwise have waited for, and never earlier than the duty bound allows.

### The conversation loop's duty bound (#583 S4)

The dashboard runs a **second** work loop, on its own thread and its own SQLite file: transcript ingest into `conversations.db`. Until #583 S4 it had no scale-independent bound. It computed `interval = max(5.0, --sync-interval)` once and ended every pass with a fixed sleep of that length, which prevents literal 100% duty for finite work but caps nothing below it: a pass costing 30 seconds ran 30-on/5-off, about 86% duty, and that share grew with the store. Measured on a live instance against an 8.28 GB store, the thread was 15.5% of process CPU and system-time dominated (476 s system against 190 s user).

It now uses `_conversation_next_deadline(t0, interval, work)`, which carries the same algebra as `_next_deadline` above, so once `work >= interval` the period is `2 * work` and the loop's wall-clock duty is at most 50%; aggregate process-tree CPU still requires measurement. The helper is deliberately a **separate function** rather than a call into `_next_deadline`: the two loops' bounds are independent regressions, and sharing one helper would let a later change to the main loop's scheduling silently remove this one. A test asserts the two currently agree, so a divergence has to be a deliberate act.

`work` charges the **whole** pass — the store open, both provider syncs, the retention prune and the close. Anything measured outside it would be work outside the duty denominator, which is the defect this bound exists to fix. The prune is attempted on every pass whose store OPENED, including one whose sync then failed, and is skipped when the open itself failed: the prune opens its own connection to the same store and would otherwise retry an unopenable open every pass forever.

The cost is published on `/api/debug/backend` under `tick.conversation_sync` and rendered by `cctally dashboard-perf`, which reports the measured one-core share as `sum(cpu_ns) / sum(period_ns)` over the passes carrying a forward period. `period_ns` is the interval from a pass's own start to the **next** pass's start, stamped onto that pass when its successor records, so the newest retained pass carries none and contributes to neither sum. Reading the interval backwards instead — the gap that preceded the pass — pairs each pass's CPU with someone else's interval, and that ratio has no upper bound: a long pass after short ones renders above 100%, so it does not represent that pass's measured duty.

The per-pass outcome (`ok`, `store_unavailable`, `error`) describes the store open and the two provider syncs. The retention prune runs after them and swallows its own failures, so a pass that ingested successfully and then failed only in the prune is still recorded as `ok`.

The user-visible consequence, on a store large enough for a pass to exceed the interval, is that transcript backfill lands up to about twice as late. An open conversation is unaffected while its live-tail stream is working; with `dashboard.live_tail` set to `false`, or the stream unavailable, the periodic tick is that conversation's documented fallback and it inherits the same increase.

## 4. Introspection (`CCTALLY_PERF_TRACE` + `/api/debug/backend`)

The read model is instrumented by an opt-in, off-by-default phase collector (`bin/_lib_perf.py`). With `CCTALLY_PERF_TRACE` unset it is invisible — no allocation, no timing, no output. Two surfaces render the same nested phase tree:

- **CLI stderr trace.** `CCTALLY_PERF_TRACE=1 cctally cache-sync` prints an indented `backend-perf:` tree (the `sync_cache` seams) to **stderr**; stdout stays byte-identical. The hidden `tui --render-once` path flushes the `snapshot` tree the same way, for profiling a single build without running the server.
- **Loopback dashboard endpoint.** `GET /api/debug/backend` returns the **last completed** traced build's timing tree (present only if the dashboard was started with `CCTALLY_PERF_TRACE=1`; otherwise `null` with a `tracing_disabled` note) plus on-demand cache-state and dataset row counts. As of M5 the last-completed tree can be a **conversation** trace as well as the `/api/data` snapshot: the assembly-relevant conversation routes (list, search, outline, find, export, prompts, detail) stash their `endpoint.conversation_*` tree on exit (the long-lived `/events` SSE and the `/payload`/`/media` binary routes deliberately do **not**, so they can't clobber the last useful assembly trace). Distinguish which build you're looking at by the root phase name.

The endpoint ships `schemaVersion: 1` for basic tooling but is **documented unstable**: phase names, nesting, and fields may change without a version bump. It is a diagnostic, not a consumer API — treat it structurally, never byte-golden its phase names or timings.

### The always-on tick record (#583 S1)

The phase collector answers a deep question and answers it only when the process was started under `CCTALLY_PERF_TRACE`. That is the wrong shape for the first question an operator on a slow install asks — *how long is a tick, and where does the time go* — because restarting to get an answer discards both the accumulated memos and the condition being diagnosed.

So a second, always-on instrument sits beside it: `bin/_lib_tick_stats.py`, a stdlib-only leaf module holding an immutable, lock-guarded record of the last 64 ticks. Every update takes one module-level lock, constructs the complete replacement state under it, and rebinds a single global; readers take no lock. It deliberately does **not** copy `_LAST_BACKEND_PERF`'s bare rebind, which is safe only because that slot is written by whole replacement — a counter update is read-modify-write and would lose increments. The whole state is bounded at 64 records and 72 KiB, both asserted.

Each record carries the tick's total duration, its own thread CPU time, its **mutually exclusive** ingest and builder halves, its dispatch path (`full` / `idle` / `degraded`), its Codex regime (`active` / `idle` / `not_observed`), whether it was cold, and the instant it published. The two halves are exclusive in *both* directions: an A2 progress build runs synchronously inside `sync_cache`, so its time is subtracted from the enclosing ingest. Without that, `ingest_ns + builder_ns` can exceed the whole tick and the orchestration remainder means nothing. `cctally dashboard-perf` reports main-loop CPU duty as the sum of the measured tick-thread CPU divided by the same records' backward publish periods; the first record has no period and contributes to neither sum.

Both classifications are **aggregated over the outer refresh**, not taken from the last build in it. Several builds can run inside one refresh and disagree, and last-write classification would file an expensive tick as an idle one. The Codex regime reads the realised source-leg decision at the `codex is None` predicate, never `CodexIngestStats.rows_changed` — a quota-only batch leaves `rows_changed` at zero while advancing `codex_physical_mutation_seq`, which forces a genuinely expensive rebuild that `rows_changed` would stamp as idle.

The record also counts the silent Group A cache-open failures. `_group_a_daily_buckets`, `_group_a_weekly_buckets` and `_group_a_monthly_buckets` each fall back to a wide from-scratch fetch when they cannot open the cache, with byte-identical output — so a persistent failure is invisible everywhere else and explains a slow tick that looks healthy. The count is taken in a wrapper around `open_cache_db`, matching the caller by `__code__` identity and failing open, so the three helpers stay byte-unchanged and the original exception is never replaced.

### Arming the trace at runtime (#583 S1)

`POST /api/debug/backend/trace` with `{"enabled": true|false}` arms or disarms the deep phase trace on a **running** process. The request goes into an atomic mailbox and the flip is applied at the next authoritative build, after the ingest's cache connection closes — so a request landing mid-ingest cannot split one ingest across two tracing states. `requested`, `applied` and `applies_at` are reported separately, because otherwise `off` appears to succeed while tracing is still on.

`_ENABLED` is process-global and HTTP handlers open their own roots concurrently, so deferring the flip bounds only the rebuild thread. A root therefore captures the armed state at its own creation and every phase beneath it consults that captured value; a thread with no root scope open falls back to the global. Every root is wholly traced or wholly untraced whatever happens mid-flight.

Arming no longer suppresses A2 progressive fill. The partial build runs inside `_lib_perf.isolated_thread_state()`, which saves the exact `_tls.stack` and `_tls.root` object references and restores them in `finally` — by identity, because each open `Phase` holds that same list — so the partial's unconditional `reset_thread()` cannot reach the enclosing `sync_cache` trace.

`cctally dashboard-perf` reads all of this and drives the arm; see `docs/commands/dashboard-perf.md`.

### Where the numbers live

This doc is the qualitative contract. Versioned acceptance contracts bind numerical budgets to hardware, workload and policy. Historical M3 microbenchmarks retain their original limited scope. Live `CCTALLY_PERF_TRACE` and `/api/debug/backend` observations explain work on the current machine; they do not independently certify an end-to-end budget.

## 5. Historical conversation assembly measurement and materialization decision

The following v1.64.0 measurements preserve the original pre-materialization
decision. They do not describe current reader behavior: current versions
retain rendered turns/generations and invalidate them using semantic revisions.
Use current source and fresh measurements for present-day cost claims.

The conversation reader assembles a whole session from `conversations.db`'s `conversation_messages` on **every** call — `_assemble_session` runs the full dedup → turn-grouping → fold → sweep → meta-classify → cost/usage-stamp pipeline over the entire session, and `get_conversation` (each page), `get_conversation_outline`, `get_conversation_export`, `get_conversation_prompts`, and `find_in_conversation` (after a non-empty match probe) all funnel through it. Nothing is materialized or cached across calls. M5's mandate was measurement-first: instrument that path (deep `assemble.*` seams, §4), sweep its cost across a synthetic size ladder, find the threshold where whole-session assembly becomes human-perceptible, and only then decide whether to materialize rendered turns in `conversations.db`.

### The measurement

`cctally-bench --assembly-scan --assembly-ladder-scale large` builds an isolated `assembly` fixture — one synthetic session per turn-count rung — and times each rung against it. The committed evidence run below is `bench/baselines/assembly.json` (darwin-arm64, cctally 1.64.0, median-of-5, warmup discarded). Structural columns (counts, bytes) are deterministic and goldenable; the `*_ms` timings are machine-variant and advisory — never asserted by a test. `assembled_items_bytes` is the whole assembled item list serialized (a **materialization-footprint proxy**, not an HTTP payload — the reader caps `limit` at 1000 items); `page_bytes@1000` is the real reader payload at the largest page.

| Rung (turns) | Messages | Items | `assemble_ms` | `outline_ms` | `find_hit_ms` | `open_pair_ms` | `assembled_items_bytes` | `page_bytes@1000` |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 250 | 500 | 500 | 3.0 | 3.9 | 9.4 | 7.2 | 270,840 | 273,389 |
| 500 | 1,000 | 1,000 | 6.0 | 7.6 | 11.5 | 13.8 | 537,632 | 542,129 |
| 1,000 | 2,000 | 2,000 | 12.1 | 15.8 | 19.1 | 28.6 | 1,084,699 | 550,529 |
| 2,000 | 4,000 | 4,000 | 25.0 | 33.7 | 34.7 | 60.6 | 2,161,237 | 547,421 |
| 4,000 | 8,000 | 8,000 | 53.5 | 67.9 | 65.0 | 125.1 | 4,326,104 | 547,112 |
| 8,000 | 16,000 | 16,000 | 131.4 | 161.2 | 146.9 | 294.4 | 8,742,068 | 552,662 |

`open_pair_ms` is `detail_tail_ms + outline_ms` — the two assembly-backed reads a reader fires to open a conversation (the detail page and the outline rail), each of which re-assembles the whole session independently.

### Threshold analysis

Assembly cost scales approximately **linearly** with message count, at roughly **8.2 µs per message** for a bare `_assemble_session` (a mild super-linear tail appears at the top rung — doubling 8,000→16,000 messages costs 2.46×, not 2×, from the growing per-item dict/JSON work). Fitting each timing against `msg_count` and solving for the `ASSEMBLY_VISIBLE_MS` = **100 ms** visibility budget (a human-perceptible fraction of interactive response):

- **`_assemble_session` alone** crosses 100 ms at ≈ **12,700 messages (~6,350 turns)**.
- **A reader "open"** (`open_pair` = detail page + outline, ~18.5 µs/msg) crosses 100 ms at ≈ **5,900 messages (~2,950 turns)** — the earliest crossing, because it pays assembly twice.
- **`find` on a matching token** (assembly + its own walk) crosses at ≈ **11,100 messages (~5,570 turns)**; **`outline`** at ≈ **10,400 messages (~5,180 turns)**.

The scan surfaces the decisive shape: **`page_bytes@1000` plateaus at ~550 KB** across every rung (the reader caps `limit` at 1000 items, so payload bytes are bounded regardless of session size), while **`assembled_items_bytes` grows without bound** to 8.3 MB at 16,000 items. Pagination caps the *wire* cost but **not the assembly cost** — every reader page, plus each outline and each non-empty find, re-pays the full whole-session `_assemble_session`. That repeated re-assembly, not payload size, is the only thing a `conversation_turns` materialization would remove.

### Ruling: DEFER the materialization (no-go for now)

Per the design's Q1 the default is to **defer** building a materialized turn store unless the numbers clearly demand it, and they do not. Every crossing above sits **far past** the size of a typical Claude Code session: a reader open stays under the 100 ms budget until ~2,950 turns, and a bare assemble until ~6,350 turns, whereas ordinary sessions run in the tens-to-low-hundreds of turns and even a heavy resumed session rarely reaches a few thousand. For the overwhelming majority of real sessions, assembly is **invisible** (single-digit-to-low-tens of milliseconds), and the reader already bounds the network cost at ~550 KB/page. Materializing rendered turns is a substantial, risk-bearing build (parity-tested against the live assembler, `flock`-gated, kept re-derivable) whose marginal benefit only accrues to the rare multi-thousand-turn session — a classic premature optimization at today's data shape.

**Decision: no `conversation_turns` table, no schema migration.** The trigger to revisit is empirical, not architectural: if real-session data shows a **meaningful fraction** of sessions above ~3,000 turns (~6,000 messages, where a reader open crosses the visibility budget), re-open materialization as a **gated follow-up session** (mirroring M4's leash) — parity-tested, `flock`-gated, re-derivable turns — grounded in that measured distribution rather than a synthetic ladder. Until then the standing advice for a pathologically large session is the cheap lever already in place: the reader's page cap bounds payload, and `--assembly-scan` is the harness to re-measure the day the distribution shifts. Re-run it with `cctally-bench --assembly-scan --assembly-ladder-scale large` and compare against `bench/baselines/assembly.json`.

## 6. Dashboard startup: bind-before-build & the A3 persistence decision (#278 Theme A)

Before #278, `cmd_dashboard` was a strict sequential chain: `_dashboard_initial_snapshot` ran a **full** `_tui_build_snapshot` *before* `_QuietThreadingHTTPServer` was even constructed, and `socketserver.TCPServer.__init__` binds+listens synchronously in that constructor — so on a heavy-history instance the entire ~2 s cold aggregation sat in front of the socket bind, and the port could not accept a TCP connection until aggregation finished. #179 had deferred the *ingest* half of cold start (`skip_sync=True` moved `sync_cache` to the background thread), but the *aggregation* half still ran synchronously pre-bind.

**A1 — bind before build.** On a normal launch `_dashboard_initial_snapshot` now builds a **cheap partial** seed: only the two sub-ms headline panels (`current_week` + `forecast`, via the individual builders with `skip_sync=True`) plus the real doctor + envelope-config precompute, `hydrating=True`. It is built via the individual builders, **not** `_tui_build_snapshot`, so it never writes dispatch state or touches the accelerator caches (the first background tick therefore sees `prior_key=None` → a full cold build; idle-reuse can never serve the partial). The heavy panels hydrate over SSE from the background thread's first full build; the client renders a per-panel loading skeleton while `hydrating && <panel empty>`. Under `--no-sync` the seed stays the full pre-bind build (no background thread would ever fill a partial).

**A2 — progressive first-run fill.** The dashboard's locked rebuild closure decouples the ingest from the build on the `skip_sync=False` path: it runs `sync_cache` **standalone** with a throttled progress callback (`T = 2 s`, completion-measured, suppressed under `CCTALLY_PERF_TRACE`), then builds the final snapshot with `skip_sync=True`. The partials republish over the latest-wins SSE hub as files land, so a first-run / long-gap dashboard fills progressively instead of empty-then-jump. Self-limiting: a warm returning user's sync finishes under `T`, so the throttle never fires (exactly one publish).

### Historical startup measurement

The following #278 measurements and A3 decision describe that original
fixture and product version. Their startup timings and statements about
"today" are historical; current-size Architecture A measurements separately
record bind, populated snapshot and browser readiness.

Instrumentation first (§0): the six previously-unwrapped `_tui_build_snapshot` builders are now `_perf.phase`-instrumented, so a `--trace` cold build attributes them instead of dropping ~370 ms into "unattributed". A traced large-fixture cold build (`cctally-bench --scale large --trace`) confirms all six: `build.daily` ≈ 274 ms and `build.cache_report` ≈ 94 ms were the bulk of the previously-lost time; `build.weekly_history` / `build.blocks` / `build.alerts` / `build.five_hour_milestones` are sub-ms.

`snapshot.cold` is **~unchanged** — A1 *moves* the build off the pre-bind path, it does not make the builders faster. `cctally-bench --scale large --compare` reads 2060.6 ms baseline → 2124.4 ms current (+63.8 ms, status **OK**, within tolerance); the `_perf.phase` wraps are a near-noop off-trace.

Process-level startup on the heavy `large` bench fixture (295 K entries / ~720 MB `cache.db`; fresh-process subprocess launch → time-to-first-TCP-accept and time-to-first-full-data SSE frame; both `CCTALLY_DATA_DIR` + `CLAUDE_CONFIG_DIR` isolated to a fresh copy):

| Metric | Pre-change (full pre-bind build) | Post-change (A1 cheap seed) |
|---|---:|---:|
| time-to-accept (TCP bind) | ≈ 5.0–5.2 s | ≈ 1.9–2.2 s |
| time-to-first-data (headline panels) | ≈ 5.0–5.2 s (same as accept) | ≈ 2.0 s (SSE seeds the partial on connect) |
| time-to-full-data (heavy panels via SSE) | ≈ 5.0–5.2 s | ≈ 4.9–5.2 s |

A1 cut time-to-accept from ~5.1 s to ~2.0 s (~60 %), and the headline panels now paint ~3 s before the heavy panels. The pre-change figure is measured via `--no-sync` (which always builds the full snapshot before the bind — the same "aggregation-before-bind" shape the normal launch had). The residual ~2 s time-to-accept is **fixed process overhead** — Python module import, the startup self-heal, and the one-time SQLite migration-open of the 720 MB fixture `cache.db` — **not** aggregation (which A1 moved to the background). The bind-timing regression test (`tests/test_dashboard_responsive_startup.py`) asserts the robust, machine-independent property directly: the socket accepts **well before** the full-data SSE frame arrives (bind precedes full data by ≥ 1 s), which is naturally RED under the pre-change full-seed (time-to-accept ≈ time-to-full-data).

### Ruling: DEFER A3 (durable snapshot persistence — no-go for now)

A3 would persist the full snapshot across restarts (keyed by `SnapshotSignature`, with the process-local `generation` leg treated as provisional-pending-one-revalidation-pass since it resets to 0 on a fresh process), so the ~2 s background aggregation is skipped on the next launch and time-to-full-data collapses toward time-to-accept.

**It is not justified today.** The headline panels are instant (~2 s time-to-accept, dominated by fixed process overhead A3 would not touch), and the heavy panels hydrate progressively (A2) ~3 s later while the user is still orienting — not an empty-then-jump. Crucially, of the ~5 s time-to-full-data on the heaviest synthetic fixture, only the ~2.1 s `snapshot.cold` aggregation is what A3 targets; the rest is the same fixed import + one-time 720 MB migration-open that persisting a snapshot cannot remove. A3 is a substantial, risk-bearing build (a durable snapshot store that must stay parity-correct with the live builder, invalidate exactly on signature change, and revalidate the reset-to-0 `generation` leg once per fresh process) whose marginal benefit — shaving a background ~2 s that lands *behind* an already-interactive first paint — does not clear that bar. Classic premature optimization at today's data shape.

**Decision: no durable snapshot store, no schema change.** The trigger to revisit is empirical: if real-instance evidence shows the **background full build** (`snapshot.cold`) growing beyond **~5 s** — the point where the ~2 s-to-headline + progressive-hydration UX starts to read as broken because the *aggregation itself* (not fixed startup overhead) is the wait — re-open A3 as a gated follow-up (mirroring the M4/M5 leashes), grounded in that measured build time. Until then, re-measure with `cctally-bench --scale large --compare` (build time) and the `tests/test_dashboard_responsive_startup.py` subprocess timing (startup); the standing levers are A1 (headline-first paint) + A2 (progressive fill).

## 7. Incremental Codex aggregation (#582)

Issue #566 removed repeated per-row lookups but left one full-population Codex
aggregation on every dirty tick. Migration 044 and the process-local caches
described above close that remaining path without changing the published data
version or the #313 cooldown formula.

The acceptance copy held 429,035 Claude entries, 154,600 Codex entries in
2,376 rollout files, and 267,503 quota observations. A frozen two-row dirty
tick measured 10.04 s before the change, including 7.88 s in
`build.source_bundle`. The final frozen dirty build measured 4.47 s. A
caught-up live Codex-active iteration that ingested two new JSONL rows completed
in 4.767 s: 2.204 s ingest and 2.151 s source construction. Under the unchanged
#313 formula (`work + max(5 s, work)`), that is a 9.767 s publish period. The
frozen output remained exactly 3,083,774 bytes with SHA-256
`564af30f87bd7afce8580ad038410dc862e162cf2e168a66cf15457d1ace1074`.

The regression gate is structural as well as temporal: tests require a warm
dirty build to request only the changed physical path, reuse precomputed costs,
and reproduce the cold builder's full `SourceDashboardState` exactly. A mutant
that forces the accounting cache cold must fail the bounded-path assertion.

### Current-scale source composition

The next increment keeps the immutable visible Codex population and its
per-account partitions across source generations. The durable accounting path
delta adapts and replaces only changed rows; a quota-only generation reuses the
population unchanged. Account-card totals use the same per-account generation,
while a changed account still runs the shipped period, session, project, cache,
weekly and budget builders. Encounter order stays authoritative, so the
optimization changes reuse boundaries rather than arithmetic. The cache admits
at most 128 MiB by a conservative retained-reference estimate; an over-budget
population, a row without a durable id, a cursor/full invalidation, an
unqualified-metadata fallback, or a same-path `cache.db` replacement takes a
complete cold path. Account-card totals have an independent 256 KiB admission
cap and include the population file identity, account generation, window and
row membership in their key; a refusal computes the card cold without retaining
it. The established cold reset clears both generations.

The acceptance corpus was the generated `large`, seed 42 fixture at fingerprint
`7e4e38229503050ed1804ac4669efd3d25e7759e1261f915336d1caa5e74b931`:
295,942 Claude entries, 150,000 Codex entries in 1,200 files, 2,402 quota rows
and 5,000 sessions. Five fresh process runs on the pinned remote runner reported
these advisory wall-clock distributions; p95 is nearest-rank and is therefore
the maximum of five samples.

| Dirty snapshot generation | Current main p50 / p95 / max | Incremental p50 / p95 / max | Publish period at p50 / p95 |
|---|---:|---:|---:|
| mixed Claude + one-row Codex append | 3.59 / 3.65 / 3.65 s | 3.41 / 3.53 / 3.53 s | 8.41 / 8.53 s |
| quota-only | 2.92 / 2.95 / 2.95 s | 2.55 / 2.71 / 2.71 s | 7.55 / 7.71 s |
| attribution-only path move | 5.11 / 5.14 / 5.14 s | 5.14 / 5.27 / 5.27 s | 10.14 / 10.27 s |

The split rows use the same current benchmark driver against exact pre-change
main and the implementation, with one generator-owned comparison root and the
same fingerprint. Attribution moves one path between two existing accounts, so
both account scopes are genuinely dirty; it is a correctness/invalidation
split rather than a claimed speedup and remains within run variance of main.
The issue's source-construction target is still met: matched attribution traces
measured `build.source_bundle` at 3.915 s on main and 3.948 s after the change.
The surrounding full-snapshot total is about 5.3 s because the independent
doctor leg costs about 1.3 s. A traced mixed append measured 3.159 s in
`build.source_bundle`, including 0.475 s accounting capture and 2.209 s post-pin
source serialization. The publish periods above apply the unchanged #313
formula `work + max(5 s, work)` rather than relaxing cadence.

On the matched split corpus the warmed visible cache held 150,000 rows at an
estimated 19,206,144 bytes against its 134,217,728-byte cap. The account-card
totals cache held two entries at an estimated 2,048 bytes against its
262,144-byte cap. Both reported zero fallbacks; each cache exposes its admitted
bytes, entry count, cap and fallback count through the benchmark's observation
surface.

The exact-output gate remained the generated-corpus oracle: 168,401 bytes and
stable SHA-256
`709ca8cc2b2ec7e263b7342fcf28992a6b51fce76bdb1d6d4cd385c48c4db7a8`.
Warm-versus-forced-cold tests cover one-path updates, full markers, cursor gaps,
quota insert/update/delete/group moves, attribution revision, account registry
changes, active-window transitions, rollback and same-path database
replacement. The cache-pin bound continues to count captured change rows rather
than the retained population. Finally, an isolated live dashboard changed its
Codex Projects heading from `0 projects` to `1 projects` after an in-place row
mutation arrived through the background build and SSE publication, with no
browser warning or error.

## 8. The corpus envelope oracle (#583 S1)

The two envelope references recorded above and in `docs/dashboard-gotchas.md`
were taken against the maintainer's private store. They differ from each other
because the capture is per-store rather than because either is wrong, and
neither can be reproduced by anyone who does not have that store. The #566
figure is recorded in `docs/dashboard-gotchas.md` and the #582 figure in §7
above; this section deliberately does not restate the #566 one, because that
document is private and this one is published to the public mirror. #583 S1 adds a
third, separately named artifact rather than replacing them: a byte reference
over the GENERATED bench corpus, which anyone can rebuild from the generator and
its seed. **Hashes are corpus-specific.** A value from this section is never
comparable with a value from §7 or from `docs/dashboard-gotchas.md`, and this
oracle does not re-take, reconcile or supersede either of them.

Capture it with `bin/cctally-snapshot-measure --corpus small --envelope <path>`,
and **verify a tree against it with `bin/cctally-snapshot-measure --corpus small
--verify`**, which re-captures, compares `stable_sha256`, the byte count and the
corpus fingerprint, reports all three axes, and exits 3 on any mismatch. A
fingerprint mismatch is reported first and separately, because it means the two
captures describe different corpora and their hashes were never comparable — the
generator changed, not the envelope. Pytest deliberately does not own this
check: the corpus root is part of the capture contract, so a pytest temporary
directory reproduces a different hash by construction. Run the canonical-root
verification by hand (`bin/cctally-snapshot-measure --corpus small --verify`)
when a change must keep the envelope byte-identical.
The full record, including the corpus fingerprint the hashes are keyed to, lives
in `bench/baselines/envelope-oracle.json`. The current capture is 168,401 bytes
— read the sidecar for the exact figure — with rebuild-stable SHA-256
`709ca8cc2b2ec7e263b7342fcf28992a6b51fce76bdb1d6d4cd385c48c4db7a8` over corpus
fingerprint `237c5c48ea10ab69f822c0aff5666a071382418d78e6467aed7adc4e0f5e0aa2`
at generator version 10. #683 added Claude meta/tool-result and Codex subagent
discriminators: the corpus fingerprint and counts moved while the envelope byte
count and stable digest did not. #634 added the server-deduplicated
`session_counts_by_window` map to the three Claude Projects rows (and their
provider-scoped mirrors); the corpus fingerprint stayed fixed, and a normalized
structural diff contained exactly those six additions. #631 expanded the corpus
with real Claude sidechains and materialized Codex conversation rows, so this
fingerprint intentionally supersedes the version-6 corpus rather than comparing
its envelope hashes.
#565 moved an earlier capture from 164,743 bytes and
`ca63029af9bae0ce50072c0d9bef8d899b01422633ca889d30b0784e90181ad2`:
the source schema moved from 10 to 11, and the generated corpus's decorated
Codex provider no longer contributes the obsolete `multi_account_unsupported`
cause. Claude's cycle is unresolved in this corpus, so the fail-closed result
now reports only `claude_cycle_unresolved`. A normalized structural diff found
exactly those changes, while the corpus fingerprint stayed fixed. #583 S3 had
moved the earlier capture from 300,411 bytes and
`e733e922d30942f9eb0a1b4cde798f69a4903879eb6686f276e0a33186369421`; the corpus
fingerprint did not move, which is what makes the two figures comparable, and
the structural difference between the two captures contains exactly three
entries — `source_schema_version` going 9 to 10 and the two provider members
under `sources.all.data.providers` becoming null. Almost the whole 135,668-byte
reduction is that one removal, which is why the reduced figure is not a
surprise.

Read the two figures in the previous paragraph carefully: the pre-change capture
was 300,411 bytes, and the value this section and the sidecar carried before the
#583 S3 re-take was 299,863. Those disagree by 548 bytes, so the oracle had
already drifted against `main` before S3 touched it. Nothing in the
authoritative suite runs `--verify` — the corpus root is part of the capture
contract, so a pytest temporary directory reproduces a different hash by
construction — and a session between #583 S1 and S3 therefore moved the envelope
without re-taking the oracle. The figures recorded here are measured against the
current tree. #583 S2 had moved the capture from 299,702 bytes and
`83da0f3d462b3cc92fca08c7fb8d07936c60e0a25cb00077c03b2dee96277ada` by the 161
bytes of the additive `sync_activity` object, and that entry is retained above
as history. Earlier captures in this session read 154,915, 232,328 and 306,026 bytes;
all are history, superseded as the corpus was rescaled, its Codex cycle made
resolvable, and the tool's environment handling settled. Every capture is now
refused unless the Codex leg renders fully, so a recorded envelope can never be
the degraded short branch.

Four properties of that capture were established by measurement. The first
three are why the record carries a rebuild-stable hash rather than a plain one;
the fourth is why the corpus root is part of the capture contract.

First, a plain SHA-256 over the whole envelope is deliberately NOT committed. It
is stable for one BUILT corpus and moves across a rebuild, and it also differs
between machines. Two captures against a corpus already on disk are
byte-identical; after deleting and rebuilding the same corpus at the same root
the only field that moves is `data_version`, at the top level and inside each
`sources[*]` entry — the snapshot signature, which folds in the wall-clock
metadata production ingest stamps.

Second, the envelope carries a machine-derived `doctor` object whose `counts`
summarise 62 host checks and whose `fingerprint` is a fixed-length SHA-1 digest.
Fixed length is exactly why a second machine reproduces the corpus fingerprint
and the byte count exactly while disagreeing on a hash over the bytes. The
Third, since #583 S2 the envelope carries a `sync_activity` object whose
`server_epoch` is minted fresh per server process. Unlike the first two, this one
moves on every run rather than across a rebuild or between machines, so leaving
it in would break the oracle continuously instead of moving it once. The token is
a fixed 16 characters, so the byte count stays a meaningful comparison and only
the digest excludes it. The other six `sync_activity` fields are real published
content and are NOT excluded.

The stable digest therefore excludes exactly three things: the top-level
`data_version` and `doctor`, and the nested `sync_activity.server_epoch`. All
three exclusion sets are pinned against literals by test, and a unit test proves
the digest ignores exactly those while still discriminating other content —
including each of the six remaining `sync_activity` fields, so that a trim which
quietly dropped the whole subtree would fail rather than pass.

Fourth, the timezone is load-bearing and is now pinned by the tool. `display.tz`
defaults to `local` and every date-bucketed panel buckets in it; the same
command under Asia/Jerusalem once produced a different byte count entirely.
`bin/cctally-snapshot-measure` sets `TZ=Etc/UTC` itself, so a capture no longer
depends on where it ran.

Fourth, the corpus root is load-bearing. Codex identity is derived from the
absolute canonical provider-root path: `source_root_key` hashes it, and every
Codex session key, project key, quota key and history key in the envelope
derives from that in turn. A corpus built under a different root therefore
publishes an envelope of identical LENGTH whose every Codex opaque key differs.
`cctally-snapshot-measure` defaults `--corpus-root` to the literal
`/tmp/cctally-oracle-<scale>-seed<seed>` rather than to
`tempfile.gettempdir()`, which resolves per machine. On macOS `/tmp` resolves to
`/private/tmp`, so a capture is comparable within an OS family and not across
one.

## 9. What every tick ships (#583 S3)

Three separate quantities changed, and they are measured apart because they are
not the same thing.

**The projection.** `_serve_api_events` used to call `snapshot_to_envelope` and
then `encode_dashboard_json` inside its per-connection loop, so N connected
clients projected and encoded the same data N times per tick. `SSEHub.publish`
now wraps each publication in one immutable `_SSEDelivery` that pins `now_utc`
and `monotonic_now` once and caches the complete byte-ready SSE frame per
variant — prefix, encoded JSON and terminating blank line. The variant key is
`(transcripts_visible, canonical oauth cfg, display_tz_pref_override,
runtime_bind)`; only the first two can differ between two connections in one
process today, and the two process constants stay in the key so a later change
making either per-connection cannot silently serve one client another client's
payload. The cache lock is per delivery with a double-checked lookup, because
the hub's own lock must never be held across a multi-megabyte projection and
because two clients racing on the same missing variant would otherwise both
project or UTF-8 encode, which is the entire cost being removed.

A delivery is shared only when its snapshot carries `envelope_precompute`.
Without it `snapshot_to_envelope` reads configuration inline and runs the real
doctor gather per call, so the result is not a function of the key. The
per-connection seed from `SSEHub.subscribe` is deliberately a fresh delivery
with the clock sampled at subscription, so a client connecting between ticks
does not render ages frozen at the previous publication.

**The structure.** `sources.all.data.providers` stopped carrying the two
provider data objects and publishes null for both. On the maintainer's
production-scale store that mirror was 1,562,096 bytes of a 3,248,564-byte
recompacted envelope. It is the half compression cannot touch: it is what the
browser decodes and allocates, not merely what it downloads.

**The wire.** Each SSE connection gets one `zlib.compressobj(level=6, wbits=16 +
MAX_WBITS)`, and `/api/data` compresses the same way, both negotiated by a
parsed `Accept-Encoding` rather than a substring test.

Measured over the pinned small corpus, the three compose rather than overlap:
the legacy v9-shaped frame is 305,466 bytes, the v10 frame is 166,877, and
gzipping the v10 frame gives 26,155 — 11.68 times smaller than the legacy frame,
of which gzip alone accounts for 6.38. They multiply because the two copies of
the provider data sat about 1.5 MB apart in the serialized envelope and zlib's
window at `MAX_WBITS` is 32 KiB, so the compressor could never have encoded the
second as a back-reference to the first.

Compression costs CPU on the publish path, and `bin/cctally-snapshot-measure
--compression` is the receipt. Over the same corpus, one client costs a median
1.76 ms of CPU per frame (compressor initialisation 0.001 ms, `compress()`
1.72 ms, `flush(Z_SYNC_FLUSH)` 0.047 ms); two clients cost 3.51 ms and four cost
6.92 ms, so the per-client cost is linear. That linearity is exactly what a
future multi-member design would have to beat, and it is why the deferral is
recorded rather than assumed: compressing once per tick and sharing the bytes
requires each frame to be an independent gzip member, cross-browser support for
incrementally decoding a concatenated multi-member stream under
`Content-Encoding` is not established, and the saving is proportional to
connected clients minus one — exactly zero at one open tab.

The frame encoding is now separate from that per-connection compression cost.
On the pinned large corpus (1,689,163 JSON bytes), directly replaying the old
frame-assembly path cost a median 0.519 ms for one client, 1.081 ms for two and
2.088 ms for four. Building the shared byte frame once cost 0.041–0.048 ms
independent of client count. A same-corpus before/after compression rerun stayed
within measurement noise (12.90 → 12.64 ms at one client, 25.70 → 24.41 ms at
two and 49.62 → 51.34 ms at four), as expected: this change shares UTF-8 frame
bytes, not compressor state.

**Memory is the other side of the same trade, and it is a real one.** A delivery
retains one complete frame byte string per variant for the whole publish period,
where the previous code retained the JSON string but built and encoded the frame
again for every connection write. On the maintainer's production-scale store
the version 10 envelope serializes to about 1.9 MB, so the retained object stays
roughly that size for the one variant a normal install produces; the frame
prefix and terminator add only 22 bytes. The retention is bounded three ways:
the key differs between two connections only by
`transcripts_visible` and the resolved `oauth_usage` block, so a single-user
dashboard has one variant; each delivery is dropped when the next publication
replaces `_last`; and a snapshot without `envelope_precompute` is never shared
and therefore never cached at all. The current exchange is one held byte frame
for N avoided per-connection frame assemblies and UTF-8 encodes.

**The hidden-tab suspend no longer necessarily reconnects the server stream.**
Tabs in one browser/origin share a `SharedWorker` that retains the newest parsed
snapshot and its delivery generation. Suspending one tab only stops deliveries
to that port while another tab remains active; returning receives the retained
seed without a new `SSEHub.subscribe` projection. A server reconnect and its
dedicated projection happen only when all worker ports were suspended (so the
worker closed its `EventSource`) or when the browser is using the direct
fallback. The older worst-case calculation still applies to that all-suspended
or fallback case: at most two dedicated projections per minute for repeated
thirty-second hide/return cycles, versus roughly nine frames per minute avoided
at the measured 6.5-second publish period. The ordinary multi-tab case is
cheaper: one server stream, one JSON parse per frame, and structured clones to
the active tabs.

## 10. Retained-memory and combined-work ceilings

The dashboard's process-local accelerators are bounded by both entry count and
retained size. Retained size is measured cycle-safely with shared objects
counted once; a measurement stops at `cap + 1`, so rejecting an oversize value
does not require walking an arbitrarily large object graph. The production-size
walker's exact visited-object index uses sparse pointer-aligned bitmap pages,
rather than retaining one Python integer per object. Its allocation is measured
separately and stops the walk above one quarter of the owner cap (with a 256 KiB
floor for small focused callers), so adversarially sparse addresses cannot make
admission itself escape the whole-process memory ceiling or weaken cache-byte
accounting.
The production-size Codex and snapshot-cache aggregates are shallow-copied at
successful build boundaries and verified by one cancellable worker per owner.
Each worker has
one active generation and one latest-wins pending slot. A new retained-cache
mutation cancels an active older generation as well as replacing the pending
one; unchanged publisher ticks do not mint generations. The walker checks
cancellation every 1,024 objects. Both owners share one process-wide traversal
gate, and the active walker sleeps as needed to hold its measured thread CPU to
25% of one core, leaving the publisher and conversation worker headroom.
Snapshot-cache replacements use a cheap retained-shape signal and a five-minute
full remeasurement backstop, so routine same-shaped current-bucket replacement
cannot starve admission while same-key growth is still noticed. Successful
under-cap measurements publish their numeric generation between ticks;
overflow and traversal errors acquire the same publisher lock at completion,
recheck that their generation is still current, and discard the accelerator
estate immediately. They never depend on another publisher tick, including
under `--no-sync`; stale completions cannot evict a newer generation. Shutdown
cancels and proves both workers joined before replacing either owner. This keeps
the multi-second heap
traversals out of the five-second publisher while preserving
complete-generation admission. Eviction is LRU.
An object larger than its owner's byte budget is still returned to the caller
but is not retained, preserving response semantics and live-tail correctness.

| Owner | Entry ceiling | Byte ceiling |
| --- | ---: | ---: |
| Codex source accelerators (all 11 stores, including quota/visible/account adapters) | 500,000 total | 768 MiB total |
| Snapshot accelerators (bucket/session/accounting/doctor/history caches) | 500,000 total | 384 MiB total |
| Claude conversation assembly | 4 | 64 MiB |
| Codex outline | 4 | 64 MiB |
| Codex outline derivation | 4 | 32 MiB |
| Progressive outline transfers | 128 | 64 MiB total; 32 MiB per body |
| SSE delivery variants | 4 | 32 MiB |
| Main ingest frontier | 2 provider states | 16 MiB |
| Conversation ingest frontier | 2 provider states | 16 MiB |

The aggregate Codex owner contains all eleven dictionaries a source build can
reuse, including the quota memo's 64 MiB sub-cap, the visible population's
128 MiB sub-cap, account-card decoration, and the entry adapter. The aggregate
snapshot owner contains every history-proportional accelerator in
`_lib_snapshot_cache`; on overflow the completed response is preserved and the
next tick rebuilds cold. The loopback debug endpoint publishes the complete
numeric owner inventory, measured/current generations, pending/error/worker
state, its summed ceiling, server thread count, and a 1.5 GiB whole-process RSS
ceiling. Keys, account values, source paths, and transcript content never enter
those counters.

SSE queues are latest-wins with one queued shared delivery per subscriber.
Published and fresh-clock seed deliveries all admit frames through one hub-wide
4-entry/32 MiB cache, so reconnects cannot multiply the cap per subscriber.
Publication drains every older entry before enqueueing the new one; shutdown
clears `_last`, every queue, and the subscriber registry. A disconnected
browser is observable only when the next write reaches its dead socket, so the
browser soak requires the subscriber count to settle to one within a bounded
publish window rather than pretending that disconnect notification is
synchronous.

Cache invalidation remains exact: signature and watermark changes replace the
relevant LRU entry; full rebuild and root/account changes re-key or discard the
old population; an authoritative deletion-only Codex attribution pass advances
its revision in the same transaction. Conversation assembly, outline, and the
nested Codex event-derivation cache key the physical SQLite device/inode as well
as the logical watermark, so a new database published at the same pathname
cannot reuse the previous incarnation. Neither byte admission nor eviction may
weaken those invalidations.

`dashboard-perf` reports a conservative combined duty by adding the
independently measured main and conversation-loop duties. The ceiling is 75%
of one core. No cadence, freshness threshold, publication schedule, or
live-tail interval was changed to meet it. The production-shaped acceptance
harness is `bench/dashboard-soak.py`; the real-browser heap, DOM, and connection
harness is `dashboard/web/e2e/memory-soak.spec.ts`.
The backend soak's post-warm RSS gate uses the one-sided 95% upper confidence
bound for the ordinary least-squares slope, not the raw fitted sign. It remains
bounded by the unchanged `+4 MiB/min` ceiling and fails closed when the sample
set cannot support the bound; growing, flat, and noisy-flat synthetic receipts
pin the statistical contract.
