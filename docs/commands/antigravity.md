# `antigravity`

Antigravity usage reports under a hierarchical subgroup. `daily`, `monthly`, `weekly` and `session` are drop-ins for `ccusage antigravity <cmd>`: paste a `ccusage antigravity …` command and it runs offline over the conversation stores the official Antigravity clients keep on this machine. The four analytics leaves pin the shared `project`, `diff`, `range-cost` and `cache-report` commands to Antigravity.

> **Cost coverage:** Antigravity totals count only calls retained locally (a lower bound). Cost is a dated API-equivalent list price, not a subscription charge. See [Antigravity cost coverage](../antigravity-cost-coverage.md).

There are no flat `antigravity-*` aliases. Reach the provider through this subgroup, or with `--source antigravity` (or `all`) on `project`, `diff`, `range-cost`, `cache-report`, `explain` and `cache-sync`.

## Synopsis

```
cctally antigravity <command> [flags]

<command> ∈ { daily, monthly, weekly, session, project, diff, range-cost, cache-report, quota, percent-breakdown }
```

## Subcommands

| Subcommand | Groups by | Equivalent |
| --- | --- | --- |
| `cctally antigravity daily` | display-zone calendar day | `ccusage antigravity daily` |
| `cctally antigravity weekly` | calendar week from the configured week start | `ccusage antigravity weekly` |
| `cctally antigravity monthly` | display-zone calendar month | `ccusage antigravity monthly` |
| `cctally antigravity session` | one row per conversation | `ccusage antigravity session` |
| `cctally antigravity project` | qualified project | `cctally project --source antigravity` ([project.md](project.md)) |
| `cctally antigravity diff` | two windows | `cctally diff --source antigravity` ([diff.md](diff.md)) |
| `cctally antigravity range-cost` | an absolute time range | `cctally range-cost --source antigravity` ([range-cost.md](range-cost.md)) |
| `cctally antigravity cache-report` | date or session | `cctally cache-report --source antigravity` ([cache-report.md](cache-report.md)) |
| `cctally antigravity quota …` | quota bucket and reset cycle, with `quota reset` to correct a reset inside a window | cctally-only ([antigravity-quota.md](antigravity-quota.md)) |
| `cctally antigravity percent-breakdown` | integer-percent crossings of one cycle, or of one part of it after a reset | cctally-only ([antigravity-percent-breakdown.md](antigravity-percent-breakdown.md)) |

The analytics leaves share the flat command's parser and handler with the source pinned, so they do not accept a `--source` flag. The `quota` leaves read the quota the `agy` CLI reports to its status line once [`cctally setup --antigravity`](setup.md#antigravity-status-line---antigravity) is installed; `report --source antigravity` and `budget --vendor antigravity` are the [report](report.md#antigravity) and [budget](budget.md#antigravity-budget) counterparts.

## Report leaf options

`daily`, `weekly`, `monthly` and `session` take the Codex leaves' flags, without `--speed`:

| Flag | Default | Meaning |
| --- | --- | --- |
| `-s, --since YYYY-MM-DD` | none | Filter from date (inclusive; accepts `YYYY-MM-DD` or `YYYYMMDD`). |
| `-u, --until YYYY-MM-DD` | none | Filter until date (inclusive). |
| `-b, --breakdown` | off | Per-model sub-rows (`daily`, `weekly`, `monthly`). |
| `-o, --order {asc,desc}` | `asc` | Sort direction by the leaf's bucket. |
| `-z, --timezone TZ` | config | IANA timezone for bucketing and the Date/Last Activity cells. |
| `--tz TZ` | config | Display timezone (`local`, `utc` or an IANA name); overrides `display.tz` and wins over `--timezone`. |
| `-O, --offline` | off | Skip the inline Antigravity sync and report what `cache.db` already holds. |
| `--json` | off | Machine-readable output (see [JSON](#json)). |
| `--compact` | off | Force the compact table layout. |
| `-l, --locale`, `--color`, `--noColor` | — | Accepted for drop-in compatibility; no-ops. |
| `--config PATH` | — | Read configuration from `PATH` without writing it. |
| share flags | — | `--format {md,html,svg}` and the rest of the [share](share.md) surface. |

Without `--offline` each leaf first syncs Antigravity into `cache.db`, as a Codex leaf syncs Codex. When another cctally process holds the cache lock, that sync waits about one second in total and then the leaf reports what `cache.db` already holds, with coverage marked incomplete; `cctally cache-sync --source antigravity` waits longer.

## Columns

`Date | Models | Input | Output | Cache Create | Cache Read | Total Tokens | Cost (USD)`. Weekly and monthly reports use `Week` and `Month`; the session report adds `Directory`, `Session` and `Last Activity`. Tables are titled "Antigravity Token Usage Report - Daily" (and `Weekly`, `Monthly`, `Sessions`).

- **Native lanes.** Input is uncached input, exclusive of cache read. Output includes thinking; thinking is never added on top of output.
- **Three cell states.** A lane cell shows the sum over the calls that present the lane, `—` when no call in the row presents it (as for cache write today), and `0` for a measured zero.
- **Total Tokens** is input + output + cache create + cache read over calls whose token relation is verified (see [cost coverage](../antigravity-cost-coverage.md#verified-token-relation)). Unverified calls keep their raw lanes but are excluded from Total Tokens and Cost.
- **Models.** The call that compacts a long conversation can be stored with a model number and no name. It takes the name that the other calls of the same conversation give that number. A call without a name shows `(unresolved)`, for example when its conversation does not name the number, when it gives the number two names, or when the call's own records disagree (see [calls without a model name](../antigravity-cost-coverage.md#calls-without-a-model-name)).

A window with no calls prints "No Antigravity usage data found." With no Antigravity store on this machine the leaf prints "No Antigravity data found (no Antigravity store on this machine)." and exits 0.

## Footer

Under each table the leaf prints the lines that apply, then the lower-bound line:

- "* N calls (models) could not be priced (reasons) and are excluded from Cost." The reasons are "unknown model", "no dated price", "unresolved model", "third-party model", "unverified token relation", "incomplete usage" and "cache-write price unavailable".
- "N calls (models) have unverified token relations and are excluded from Total Tokens."
- "N calls lack the identity or time needed to count them and are excluded."
- "N stores changed while being read or were not reached; their last accepted totals are shown."
- "N stores could not be read (unsupported format) and are not counted."
- "N stores could not be read (permission or I/O error) and are not counted."
- "Some Antigravity calls recorded before <date> were lost with an earlier cache.db and are not counted."
- "Antigravity totals count only calls retained locally (a lower bound)."

## JSON

`--json` emits a `schemaVersion: 1` envelope:

```json
{
  "schemaVersion": 1,
  "status": "ok",
  "daily": [{"date": "2026-11-28", "period": "date", "calls": 3, "inputTokens": 360, "...": "..."}],
  "totals": {"calls": 3, "...": "..."},
  "coverage": {"lowerBound": true, "priceBasis": "api-equivalent-list-price", "...": "..."}
}
```

- **List key and period.** `daily` (`date`), `weekly` (`week`), `monthly` (`month`), or `sessions`, whose rows carry `sessionId`, `conversationKey`, `projectPath`, `lastActivity` and `parentSessionId` instead.
- **`status`.** `ok` (also when coverage is partial), `empty` (no store, or no calls in the window) or `unavailable`.
- **Every row and `totals`.** `calls`; the lanes `inputTokens`, `outputTokens`, `cacheCreationTokens`, `cacheReadTokens`, `thinkingTokens` and `visibleOutputTokens`, each a sum or `null` when no call presents it; `totalTokens`; `costUSD` (`null` when no call is priced); `pricedCalls`, `unpricedCalls`, `unpricedByReason`, `unpricedModels`; `costComplete` and `totalTokensComplete`; `lanePresence` (calls presenting each lane); and `models`, per model with its lanes, `costUSD` and `unpricedReason`.
- **`coverage`.** `lowerBound` (always `true`), `stores` (`discovered`, `read`, `skippedUnchanged`, `unreadable`, `unsupported`, `notReached`, `unstable`, `changedDuringSync`), `observations`, `undatedObservations`, `retainedWithoutSource`, `lineageWarnings`, `ledgerLoss`, `priceBasis`, `pricingSnapshotDate`, `lastSyncUtc` and `warnings`.

`costComplete` and `totalTokensComplete` are `false` whenever coverage is incomplete or a counted call is unpriced or unverified.

## Where the data comes from

cctally reads the conversation stores under `~/.gemini/antigravity` (the App and the standalone IDE), `~/.gemini/antigravity-cli`, `~/.gemini/antigravity-ide` and `~/.gemini/antigravity-backup`. Set `ANTIGRAVITY_DATA_DIR` to a comma-separated list of roots to replace that default walk.

- **Read-safe.** Each store is copied, with its write-ahead log, by an isolated child process and read from the copy; the source tree's bytes, sizes and modification times are left as they were.
- **Counted once.** A retry, a separate child conversation and a backup copy of the same call count once.
- **Retained.** A call stays counted after Antigravity deletes or moves its store: `cache.db` keeps it, which is why `cache.db` is re-derivable except for Antigravity calls whose source Antigravity has deleted.

When the cctally data directory is inside an Antigravity data directory, every Antigravity request exits 2 with "<cmd>: Antigravity data is not read because the cctally data directory is inside an Antigravity data directory." Until migration `059_antigravity_accounting` is applied, an Antigravity read exits 3 with "<cmd>: Antigravity accounting is unavailable until migration 059_antigravity_accounting is applied (see `cctally db status`)."

## Analytics leaves

`project`, `diff`, `range-cost` and `cache-report` behave as their flat pages describe for `--source antigravity`:

- `--speed`, `--mode`, `--account` (other than `unattributed`) and `project --sort used` are refused with "<cmd>: --speed is not supported for Antigravity." and the same pattern for each flag.
- `range-cost --total-only` is refused: "range-cost: --total-only cannot show Antigravity's coverage; use --json or the table."
- Windows and `project --weeks` use configured calendar weeks, as Codex does.
- `cache-report` reports the cache read share and cache read savings over verified calls ([Cache Report vocabulary](../codex-parity.md#cache-report-vocabulary)).

## Exit codes

| Code | Meaning |
| --- | --- |
| 0 | Report printed, including the empty and absent cases. |
| 2 | Usage error, an unsupported flag, or the data-directory overlap refusal. |
| 3 | Antigravity accounting unavailable (migration 059 not applied). |

## Examples

```bash
cctally antigravity daily --since 20261101
cctally antigravity session --json
cctally antigravity weekly --offline
cctally antigravity project --weeks 4
cctally antigravity cache-report --by-session
```

## See also

- [Antigravity cost coverage](../antigravity-cost-coverage.md)
- [`codex`](codex.md) and [`claude`](claude.md), the other provider subgroups
- [`cache-sync`](cache-sync.md) for `--source antigravity`
- [`pricing-check`](pricing-check.md) for the Antigravity pricing leg
- [`antigravity quota`](antigravity-quota.md) and [`setup --antigravity`](setup.md#antigravity-status-line---antigravity) for quota
- [`antigravity percent-breakdown`](antigravity-percent-breakdown.md) and [`setup --antigravity-hooks`](setup.md#antigravity-appide-quota-hooks---antigravity-hooks) for per-percent cost milestones across CLI, App and IDE
