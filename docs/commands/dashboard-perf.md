# `cctally dashboard-perf`

Read a running dashboard's tick cost, and arm or disarm its deep phase trace.
Answers the question "why is my dashboard slow, and how slow is it?" from the
running process — no restart, and no `CCTALLY_PERF_TRACE=1` at launch.

Restarting to answer that question does not work: it discards both the
accumulated memos and the condition being diagnosed. So the counters this
command reads are always on, and the deeper phase trace is armed at runtime.

## Modes

| Mode | What it does |
|---|---|
| `cctally dashboard-perf` | Human-readable report from a running dashboard |
| `cctally dashboard-perf --json` | Machine-readable JSON to stdout (`schemaVersion: 1`) |
| `cctally dashboard-perf --trace on` | Arm the deep phase trace, then report |
| `cctally dashboard-perf --trace off` | Disarm the deep phase trace, then report |

## Flags

| Flag | Default | Meaning |
|---|---|---|
| `--host HOST` | `127.0.0.1` | Loopback **IP literal** of the running dashboard |
| `--port PORT` | the `cctally dashboard` default | Port of the running dashboard |
| `--token TOKEN` | none | Bearer token, when the dashboard minted one for LAN access |
| `--trace {on,off}` | none | Arm or disarm the deep phase trace on the running process |
| `--json` | off | Emit the stamped JSON envelope instead of the report |

`--host` accepts only an IP literal in `127/8` or `::1`. A hostname is refused
at argument validation, `localhost` included, and the command exits 2 without
opening a connection.

**This is stricter than the server, deliberately.** The endpoint's
anti-rebinding gate treats `localhost` and `::1` as loopback names before it
tries to parse an IP literal, so `Host: localhost:8789` is served with 200. The
command refuses a name anyway: a name is resolved by the operating system, the
CLI cannot verify that the resolver's answer is this machine, and an
unambiguous target is worth more here than the convenience. A hostname that is
not a loopback name, such as `evil.example.com`, is refused by the server too.
The command never contacts a LAN address.

An instance on a non-default port needs `--port`; the default is resolved the
same way `cctally dashboard` resolves its own.

## Exit codes

| Code | Meaning |
|---|---|
| 0 | A decoded HTTP 200 |
| 2 | Argument validation — a non-loopback target, or a port outside 1–65535 |
| 3 | Connection, HTTP, authentication, timeout, or malformed response — including "no dashboard is running" |

## What the report says

**Publish period.** Three rows. The first, `all ticks`, is the period over
every retained tick whatever its Codex regime — the flagship number, and it is
always available when the process has published twice.

Beneath it the same period is stated separately for Codex-active and
Codex-idle ticks, because those are different populations: an idle tick reuses
the whole Codex source bundle and never executes the Codex leg, so a single
averaged period describes neither. The regime rows **refine** the first row;
they do not gate it. That distinction is not cosmetic — a dispatch-`idle` tick
returns before the Codex source build, so no build reaches the Codex decision
and the tick is `not_observed`, which the regime partition discards. On a
mostly-idle install both regime rows can read `no samples yet` while every
tick after the first has a perfectly good measured period.

Each row reports its sample count, the median, and the observed range. The
median rather than the mean, because one startup or recovery outlier otherwise
dominates a 64-sample window; the range keeps that outlier visible.

A row with no qualifying sample reads **`no samples yet`** with its count —
never a zero, a dash, or an omitted row. Telling "measured and fast" apart
from "not measured" is the point of the surface, and a zero cannot do it.

**Tick cost.** The mean ingest time, the mean builder time, and the mean whole
tick, the mean refresh-thread CPU time, its measured one-core duty, plus the
newest tick in full. The two halves are **mutually exclusive**:
nested time is subtracted in both directions, so a progressive-fill build that
runs inside the ingest is counted once, as builder time, and subtracted from
the ingest that contains it. `ingest_ns + builder_ns` is therefore always at
most `duration_ns`, and the remainder is orchestration and publish overhead
rather than being forced into either bucket.

A tick that did not ingest — a `--no-sync` dashboard — reports `ingest_ran`
false and zero, rather than null, because a null is indistinguishable from a
missing measurement.

Main-loop CPU duty is `sum(cpu_ns + catch_up_cpu_ns) / sum(period_ns)` over retained tick records
that carry both values. `cpu_ns` comes from `time.thread_time_ns()` on the
refresh thread, and `catch_up_cpu_ns` is the thread CPU of the read-model catch-up steps that ran between the previous publication and this one, so each step is charged once, to the record whose period spans it (zero, or absent on an older dashboard, when no step ran); `period_ns` is the backward interval from the prior publication
to this one, so that tick's CPU falls inside the period it is charged against.
The process's first tick has no predecessor and contributes to neither sum.
An older dashboard that publishes no CPU scalar reads `no samples yet`.

**Cache pin.** The `cache.db` read transaction that the source build holds,
stamped at its own `BEGIN` and `ROLLBACK` boundaries. It is reported as held
**inside** the builder rather than as a third exclusive half, because it is a
subset of builder time and not a sibling of it — so it is *not* subtracted from
anything and `ingest_ns + builder_ns <= duration_ns` is unaffected. Measuring
it at the boundaries is deliberate: the enclosing function's own duration also
counts the work before `BEGIN` and after `ROLLBACK`, which makes that figure an
upper bound on the hold rather than the hold. A tick whose source bundle was
reused never opens the pin and reports zero. Within one refresh the figure is
the **sum** of holds rather than the longest single one, because a progressive
fill can run several builds and each opens its own pin.

**Conversation sync loop.** The dashboard's second work loop — transcript
ingest into `conversations.db` — reported beside the first. The rows are the
mean wall cost of a pass, the mean thread CPU time it consumed, the pass period
as a median with its observed range, the measured one-core share, and a count
per outcome (`ok`, `store_unavailable`, `error`). It also reports each
provider's pass modes (`caught_up`, `targeted`, `full`, `not_observed`) and the
number of source files handed to its transcript ingester.

The outcome describes the **store open and the two provider syncs** and nothing
else. The retention prune runs after them and swallows its own failures, so a
pass that succeeded at ingest and then failed only in the prune is still
counted as `ok`. A row whose status is missing, empty, or not a string is
counted as `malformed`, so a field set this reader does not understand cannot
appear as though it were an outcome name. An unrecognised outcome *name* is a
different case and is rendered verbatim: a newer server that publishes a fourth
status shows it as written rather than as `malformed`.

The share is `sum(cpu_ns) / sum(period_ns)`, taken from `time.thread_time_ns()`
over the loop's own thread. Both sums cover the **same** passes: a pass
contributes only when it carries a forward period, which is the gap from its
own start to the **next** pass's start. The newest retained pass therefore has
none — its successor has not started yet — and excluding it from both sums is
what keeps the ratio honest. Over the passes that do pair, the periods add up
to the interval from the oldest retained start to the newest one, and each
pass's CPU falls inside its own period, so the figure is the loop's true duty
over that span. Because numerator and denominator come from the same process,
it is a measurement rather than a claim about machine speed.

**Combined background work.** The report adds the main refresh duty and the
conversation-sync duty over their retained populations. This is deliberately a
conservative bound: the two rings are independent, so their exact sample spans
need not align. The shipped ceiling is 75% of one core. A missing leg renders
`not jointly sampled` rather than treating the absent measurement as zero.
The cadence itself is unchanged; the number is evidence about work inside the
existing periods, not permission to lengthen either period.

`work >= interval` bounds that share at 50%; see the conversation loop's duty
bound in [`backend-performance.md`](../backend-performance.md). An empty ring
reads **`no samples yet`**, never a zero — and under `--no-sync` the thread is
never started, so that is the correct and permanent reading in that mode.

**Disk writes.** Six rows report the dashboard process's kernel-accounted disk writes (macOS `proc_pid_rusage` `ri_diskio_byteswritten`, Linux `/proc/self/io` `write_bytes`; process writes, not SSD NAND writes): `Disk writes (process)` is the rate over the trailing five minutes, `Per publication` the mean over completed publications in that window, `Newest tick` the newest tick's own interval, `Write budget` the verdict against the versioned limits (never above 16 MiB/min and 8 MiB per publication), `Excluded deletions` the expired-transcript deletion operations whose bytes are reported here instead of counted against the budget (the last one's time in your `display.tz` zone), and `Maintenance charged` the transcript-maintenance charges of the current UTC hour and the 24 before it against their allowance. A platform without the counter reads `Disk writes  unavailable (unsupported platform)`, and a window shorter than five minutes reads `Disk writes  no samples yet (needs 5 minutes)`, never a zero; a window that has no rate for another reason names it instead, for example `Disk writes  the last 5 minutes were not fully sampled` or `Disk writes  the write counter went backwards; measuring again`. Under `--no-sync` the dashboard takes no regular samples, so `Disk writes` and `Per publication` both read `not measured in --no-sync mode` for as long as it runs, even after a refresh by hand; `budget.reasons` is then `["sync_disabled"]`. A dashboard that predates this telemetry shows no rows.

**Retained memory.** A numeric owner table reports estimated bytes, hard byte
and entry ceilings, evictions, and oversize fallbacks for the process-local
source/snapshot accelerators, conversation, outline-transfer, ingest-frontier,
hub-wide SSE delivery and read-model closed-window (`closedWindows`, 32 MiB and
512 entries, charged when a result is admitted) owners, and the retained legacy
source graph (`legacySourceGraph`: what a published source state built without
a read-model projection retains, charged when it is published and released
when the last snapshot holding it is gone; it states no ceiling of its own,
because it is a publication rather than a cache). It also reports the sum of those explicit
ceilings, current server thread count, and the 1.5 GiB whole-process RSS
ceiling. The values contain no cache keys, account identity, paths, or
transcript content. An owner can serve an oversize response while declining to
retain it, and the requested result is preserved rather than truncated either
way. Two different counters say which happened: `fallbackCount` counts an
admission pass that found an oversized entry already resident, and also
the last-resort branch that clears an owner outright because the total
stayed over the budget for a reason the pass could not see, and
`admissionRefusalCount` — reported for `codexSourceAccelerators` — counts an
entry refused by the write that would have retained it, so it was never
resident at all. The `--json` diagnostic also carries, beside the owners and
never in place of a process-tree measurement, `allocationHighWater` (macOS: the
process's current and lifetime-maximum physical footprint from
`proc_pid_rusage`; `null` elsewhere) and `childLifecycle` (the most recent 32
child processes the dashboard ran, such as the transcript-reclaim planner,
each with its spawn and exit instants on the process monotonic clock, its
return code and its peak RSS read when it was reaped).

**Dispatch mix.** Lifetime counts of `full`, `idle` and `degraded` ticks. The
three sum to the number of completed refresh ticks. Both this and the Codex
regime are aggregated over the whole outer refresh rather than taken from the
last build inside it: several builds can run in one refresh and disagree, and
last-write classification would file an expensive tick as an idle one.

**Group A cache-open failures.** Counts for the daily, weekly and monthly
bucket builders. Each of those falls back to a wide from-scratch fetch when it
cannot open the cache, with byte-identical output — so the failure is
otherwise invisible, and a persistent count here explains a slow tick that
looks healthy everywhere else.

**Antigravity reader.** One line, for a dashboard that reads Antigravity data: how many times it checked the stores for changes (`sweeps`), how many short checks of an unfinished write it started (`probes`), how many reads it ran (`syncs`), how many write transactions those reads made on `cache.db`, the CPU time of all of it, how the last read ended, and `pending` while there is something left to read. A quiet Mac shows sweeps that grow and reads that do not. A dashboard started with `--no-sync` has no reader and prints no line. The `--json` diagnostic carries the same counts under `antigravity_ingest`, with the last 64 reads.

**Store reads.** The endpoint, `/api/debug/backend/write-io` included, reads
each database read-only through the dashboard's diagnostic sessions. It never
creates, migrates or repairs a database, so when one is missing, older than
this version or being repaired, its table counts are left out and its cache
state reads `unavailable`. The dashboard's own background work resolves that
state, and the next read reports the store again. The endpoint runs at the `diagnostic` ceiling and never gathers Doctor; only `GET /api/doctor` does, at `process`, while `/api/data` and `/api/events` run at `query`.

**Phase trace state.** The applied state, the requested state, and when a
pending request takes effect. They are reported separately because
`--trace off` returns before the flip happens: the change is applied at the
dashboard's next authoritative build, so a request landing mid-ingest cannot
split one ingest across two tracing states.

## Arming the deep phase trace

`--trace on` requests the phase trace and returns immediately. The report it
then prints shows `requested on`, `applied off` and
`applies_at next_authoritative_build`. After the dashboard's next rebuild the
same command reports `applied on`, and the diagnostic carries a phase tree.

Arming the trace does not suppress the dashboard's progressive first-paint
publications. It used to; a diagnostic silently changing product behaviour was
the wrong trade, and the thread-state hazard behind it is now handled by
isolating the nested build instead.

`--trace off` disarms it the same way. The stored phase tree is not cleared by
disarming, so the report states the instant that tree was generated — a stale
tree reads as stale rather than as the last tick.

The dashboard retains the standalone ingest tree separately from the final
snapshot tree. The report names both generation instants, so the final build
cannot overwrite the discovery/walk/accounting evidence that preceded it.

## JSON output

```json
{
  "schemaVersion": 1,
  "status": "ok",
  "diagnostic": { "...": "the server payload, verbatim" }
}
```

`schemaVersion` is stamped first and the wrapper (`status`, `diagnostic`) is
the stable part a script may key on. **`diagnostic` is explicitly opaque**: it
passes `/api/debug/backend` through unchanged, and that surface is a
diagnostic rather than a consumer contract — phase names, nesting and fields
may change without a version bump. On a failure the same envelope is emitted
with `"status": "error"`, an `error` message, and a null `diagnostic`.

The diagnostic carries a camelCase `writeIo` object (`status`, `reason`, `source`, `scope`, `instanceId`, `sampledAt`, `windowSeconds`, `bytesWritten`, `bytesPerMinute`, `tickCount`, `meanBytesPerTick`, `excludedDeletions`, `excludedIndexMaintenance`, `exclusionEvictions`, `coldStartup`, `maintenance`, `reclaimRefusal`, `budget`), and every tick and conversation-pass record carries `process_write_bytes`, `write_status` and `write_overlap`. An unavailable counter is `null` with a typed `reason` (`unsupported_platform`, `counter_error`, `counter_reset`). `excludedDeletions` (`operations`, `rows`, `bytes`, `lastEndedAt`) counts expired-transcript deletions only; `excludedIndexMaintenance` (`operations`, `bytes`, `lastEndedAt`) counts the conversation search-index checks and rebuilds the dashboard ran. Both are subtracted from `bytesWritten`, and their time counts toward the 20% excluded-time limit. `exclusionEvictions` counts, since the dashboard started, the excluded operations its 16-entry record dropped while a five-minute window could still see them; transcript deletion stops before it would have to, so it stays 0. `reclaimRefusal` is `null` until this dashboard's transcript reclaim planner refuses an attempt, then `{reason, at}` until a later chunk runs; a refusal is kept in memory only, never written to the store. Each maintenance record's `started_at` is its own operation's start, to the microsecond: the instant the operation was admitted and its charge booked, which is the retention visit's start plus the time the visit had already run, so the operations of one visit carry successive starts. Each maintenance record in the diagnostic's tick block also carries its operation's charge inputs: a deletion's `page_count`, `usable_size`, `page_size`, `pointer_map_cap` and `reservation_version`, and a reclaim chunk's plan (`planner_version`, `sqlite_source_id`, `freelist_count`, `steps`, `kind_free`, `kind_overflow`, `kind_leaf`, `kind_interior`, `identified_pages`, `unidentified_pages`, `fixed_bytes`, `plan_digest`, `reader_status`, `inspected_bytes`, `inspection_ms`) with its outcome (`freelist_reduction`, `page_count_reduction`) or its `skip_reason`. A deletion record with `reservation_version` 3 also carries its settlement to measured writes: `reserved_bytes` (the reservation R its first transaction charged), `charged_bytes` (the durable charge after the settlement, `null` when the settlement left it unknown), `interval_write_bytes` (X, the process's writes inside the deletion's transaction, `null` when the counter could not measure them), `frames_written` (the pages SQLite wrote for it), `t1_ns` (that transaction's duration, like `duration_ns`), `excluded_bytes` (the bytes subtracted from the write statistic for it, `null` when none were), `charge_basis` (`measured`, `bounded` or `reserved`), `settlement` (`settled`, `unchanged`, `record_changed`, `settle_failed` or `unresolved`) and `settlement_reason` (the first check that kept the measured bound from applying: `fallback`, `unaudited_sqlite`, `counter_unavailable`, `counter_owned`, `unaudited_vfs`, `sync_mode`, `attached`, `temp_not_memory` or `counter_range`; `null` when none did). A value outside those sets reads `unknown`, and an older record reads `null` for each of these fields. Byte fields are exact 64-bit integers, so a reservation above 3 GB and a negative balance are served as stored. The same object is served alone at `/api/debug/backend/write-io` behind the same loopback gate and bearer, which is how `cctally doctor` reads a running dashboard.

**Startup admission hold.** A dashboard that syncs (not under `--no-sync`) holds warm admission through its startup catch-up, so the transcript catch-up after a gap is not judged as steady-state disk writes. While the hold is placed the statistic stays `warming_up` and the report keeps printing "no samples yet (needs 5 minutes)". It has no deadline. It is released by evidence that the catch-up has stopped writing, or by the end of the conversation loop: `drained` (a pass that covered its whole census, could advance both providers' certificates, owes no unpublished Codex deferral and follows an accounting tick with nothing left unfinished), `settled` (the second of two consecutive passes, each covering its census with no detached Codex worker in progress, that leave the same non-empty residual, with no accounting progress between them), or `loopExit`. Only passes that start after the first accounting tick that covered its census count. `coldStartup` reports the hold in additive keys: `releasedBy` (`drained`, `settled`, `loopExit`, or `null` while held or when no hold was placed), `held`, `accountingCaughtUp` (an accounting tick covered its census), `residual` (the latest counted pass's unfinished work by kind: `failed`, `unpublishedDeferred`, `obligations`, `containerPending`, `keysDeferred`; `null` before one) and `lastPass` (`seq`, `censusComplete`, `counted` and a short `residualDigest` of the latest pass the hold evaluated). The tick block's `conversation_sync_clock` (`monotonic_ns`, `unix_ns`, sampled together in the response) places the conversation records' `started_ns`/`ended_ns` on wall time.

## Privacy

The endpoint this reads is loopback-only and always has been: the unspoofable
TCP peer is the primary check, a loopback `Host` authority is the
anti-rebinding defence, and `dashboard.expose_transcripts` is never consulted.
"Loopback authority" means an IP literal in `127/8` or `::1`, or the names
`localhost` and `::1` — so a rebinding attempt through an attacker-controlled
hostname is refused while `Host: localhost` is served. The tick record
contains only timings, counts and enum names — no filesystem path and no
transcript text.

`--trace on/off` is a write, so it is gated by three layers in order: the
bearer token when the dashboard minted one, the loopback and anti-rebinding
check, and Origin/Host parity. The command sends an `Origin` matching the
`Host` it calls, which is what the third layer requires.

## Implementation

The record itself is always on and lives in a pure kernel, `bin/_lib_tick_stats.py`: two 64-record rings — one for the main snapshot ticks and one for the conversation sync loop — behind a single lock and inside a 72 KiB budget, so an unbounded run never grows the dashboard's memory on account of measurement. The command glue is `bin/_cctally_dashboard_perf.py`.

## See also

- `docs/commands/dashboard.md` — the dashboard itself
- `docs/backend-performance.md` — the measured backend performance record
- `cctally doctor` — the health report (read-only except its disposable journal-scan cache)
