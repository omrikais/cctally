# `antigravity`

Antigravity usage, analytics and quota commands under one group. `daily`, `monthly`, `weekly` and `session` are drop-ins for `ccusage antigravity <cmd>`: paste a `ccusage antigravity …` command and it runs offline over the conversation stores the official Antigravity clients keep on this machine; `weekly` shows quota weeks unless you add `--calendar-weeks`. `project`, `diff`, `range-cost`, `cache-report`, `report` and `explain` are the shared analytics commands fixed to Antigravity.

> **Cost coverage:** Antigravity totals count only calls retained locally (a lower bound). Cost is a dated API-equivalent list price, not a subscription charge. See [Antigravity cost coverage](../antigravity-cost-coverage.md).

There are no flat `antigravity-*` names. Reach the provider through this group, or with `--source antigravity` (or `all`) on `project`, `diff`, `range-cost`, `cache-report`, `report`, `explain` and `cache-sync`.

## Synopsis

```
cctally antigravity <command> [flags]

<command> ∈ { daily, monthly, weekly, session,
              project, diff, range-cost, cache-report, report, explain,
              percent-breakdown,
              quota {forecast, blocks, breakdown, history, statusline, reset} }
```

## Subcommands

| Subcommand | Groups by | Equivalent |
| --- | --- | --- |
| `cctally antigravity daily` | display-zone calendar day | `ccusage antigravity daily` |
| `cctally antigravity weekly` | [7-day quota week](#weeks) of each weekly limit | `ccusage antigravity weekly` with `--calendar-weeks` |
| `cctally antigravity monthly` | display-zone calendar month | `ccusage antigravity monthly` |
| `cctally antigravity session` | one row per conversation | `ccusage antigravity session` |
| `cctally antigravity project` | qualified project | `cctally project --source antigravity` ([project.md](project.md)) |
| `cctally antigravity diff` | two windows | `cctally diff --source antigravity` ([diff.md](diff.md)) |
| `cctally antigravity range-cost` | an absolute time range | `cctally range-cost --source antigravity` ([range-cost.md](range-cost.md)) |
| `cctally antigravity cache-report` | date or session | `cctally cache-report --source antigravity` ([cache-report.md](cache-report.md)) |
| `cctally antigravity report` | quota cycle, beside the spend of the same time | `cctally report --source antigravity` ([report.md](report.md#antigravity)) |
| `cctally antigravity explain` | ranked cost contributors over a window | `cctally explain --source antigravity` ([explain.md](explain.md#antigravity)) |
| `cctally antigravity quota …` | quota bucket and reset cycle, with `quota reset` to correct a reset inside a window | cctally-only ([antigravity-quota.md](antigravity-quota.md)) |
| `cctally antigravity percent-breakdown` | integer-percent crossings of one cycle, or of one part of it after a reset | cctally-only ([antigravity-percent-breakdown.md](antigravity-percent-breakdown.md)) |

The analytics commands are the flat ones with the provider fixed. They have no `--source` and leave out the options that have no meaning for Antigravity. The `quota` commands read the quota the `agy` CLI reports to its status line once [`cctally setup --antigravity`](setup.md#antigravity-status-line---antigravity) is installed, and so does `report`. The budget is `cctally budget --vendor antigravity` (or `--source antigravity`; [budget](budget.md#antigravity-budget)).

## Report leaf options

`daily`, `weekly`, `monthly` and `session` take the options of the Codex reports, without `--speed`, and `--no-sync`. An option that only some of them have is marked:

| Flag | Default | Meaning |
| --- | --- | --- |
| `-s, --since YYYY-MM-DD` | none | Filter from date (inclusive; accepts `YYYY-MM-DD` or `YYYYMMDD`). |
| `-u, --until YYYY-MM-DD` | none | Filter until date (inclusive). |
| `--calendar-weeks` | off | `weekly`: show [calendar weeks](#calendar-weeks) instead of quota weeks. Can't be combined with the three flags below. |
| `--bucket {gemini-weekly,3p-weekly}` | both | `weekly`: show one weekly limit. |
| `--profile KEY` | all | `weekly`: show the profile whose key starts with `KEY`, as `quota --json` gives it. |
| `--account REF` | all | `weekly`: show one account (label, email or unique key prefix). |
| `-b, --breakdown` | off | A row per model under each row of the table. |
| `-i, --id ID` | none | `session`: show only this session, by its full `sessionId` or `conversationKey` of `--json`. An id without a match gives an empty report and exit 0. |
| `--top-n N` | no limit | `session`, with `--format`: keep the N sessions that cost most. Sessions of unknown cost come last, and totals cover the rows shown. |
| `-o, --order {asc,desc}` | `asc` | Sort direction by the leaf's bucket. |
| `-z, --timezone TZ` | config | IANA timezone for bucketing and the Date/Last Activity cells. |
| `--tz TZ` | config | Display timezone (`local`, `utc` or an IANA name); overrides `display.tz` and wins over `--timezone`. |
| `--no-sync` | off | Skip the sync and report what `cache.db` already holds. |
| `-O, --offline` | off | The ccusage spelling; does the same as `--no-sync`. |
| `--json` | off | Machine-readable output (see [JSON](#json)). |
| `--compact` | off | Force the compact table layout. |
| `--no-color`, `--noColor` | off | Print without ANSI color. Wins over `FORCE_COLOR`. `--noColor` is the ccusage spelling. |
| `-l, --locale`, `--color` | — | Accepted for drop-in compatibility; no effect. |
| `--config PATH` | — | Read configuration from `PATH` without writing it. |
| share flags | — | `--format {md,html,svg}` and the rest of the [share](share.md) surface. |

Without `--no-sync` each report first syncs Antigravity into `cache.db`, as a Codex leaf syncs Codex. When another cctally process holds the cache lock, that sync waits about one second in total and then the leaf reports what `cache.db` already holds, with coverage marked incomplete; `cctally cache-sync --source antigravity` waits longer.

## Columns

`Date | Models | Input | Output | Cache Create | Cache Read | Total Tokens | Cost (USD)`. Weekly and monthly reports use `Week` and `Month`; the session report adds `Directory`, `Session` and `Last Activity`, and quota weeks add `Used %` and `$/1%`. Tables are titled "Antigravity Token Usage Report - Daily" (and `Weekly`, `Monthly`, `Sessions`).

- **Native lanes.** Input is uncached input, exclusive of cache read. Output includes thinking; thinking is never added on top of output.
- **Three cell states.** A lane cell shows the sum over the calls that present the lane, `—` when no call in the row presents it (as for cache write today), and `0` for a measured zero.
- **Total Tokens** is input + output + cache create + cache read over calls whose token relation is verified (see [cost coverage](../antigravity-cost-coverage.md#verified-token-relation)). Unverified calls keep their raw lanes but are excluded from Total Tokens and Cost.
- **Models.** The call that compacts a long conversation can be stored with a model number and no name. It takes the name that the other calls of the same conversation give that number. A call without a name shows `(unresolved)`, for example when its conversation does not name the number, when it gives the number two names, or when the call's own records disagree (see [calls without a model name](../antigravity-cost-coverage.md#calls-without-a-model-name)).

## Weeks

`cctally antigravity weekly` shows each week from one quota reset to the next. Antigravity has two weekly limits, one for Gemini models and one for third-party models. Each has its own table, because they reset at different times and their percents can't be added. A last line gives the total of both.

- **Which limit a call belongs to** follows from its model: `gemini-…` models use the Gemini limit, Claude and GPT-OSS models the third-party one. A call of any other model is in neither table; a line under them gives its amount and the reason.
- **A reset inside a week divides it.** When Google gave quota back before the week ended, the time before and after the reset are two rows, as in [`antigravity quota`](antigravity-quota.md#resets-inside-a-window). A new window that starts early ends the earlier week there.
- **Usage between two weeks is in the row `No week`.** It appears only when there is such usage, and `Total` includes it.
- **Before the first recorded week**, weeks are 7-day steps back from it. They have no percent.
- **`Used %`** is the last percent recorded in the week. **`$/1%`** is the week's cost divided by the percent used in it. It is blank below 1%, when a call in the week could not be priced, and for third-party models, which have no price.
- **Several profiles or accounts.** Local usage does not name its profile or account. With one account the usage is counted once, in the profile with the newest reading, and the other tables show weeks and percents without figures. With more than one account it is counted in no table, and a line gives its amount.
- **`--since` and `--until`** keep the first overlapping week whole and end the last one at `--until`, with the percent and the resets known by then. `--bucket`, `--profile` and `--account` choose tables; they never move usage from one to another.

The command looks for new resets before it prints. While stored readings are still being checked for one, it shows the usage without weeks and says so; run it again in a moment. A limit without quota history is shown in calendar weeks, with a note. Quota is recorded once [`cctally setup --antigravity`](setup.md#antigravity-status-line---antigravity) is installed.

### Calendar weeks

`cctally antigravity weekly --calendar-weeks` groups all usage by calendar week in one table, as `weekly` did by default before quota weeks. A week starts on `collector.week_start` (default `monday`) in the display timezone. It needs no quota history.

## No usage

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

`--json` emits a `schemaVersion: 1` envelope, apart from [quota weeks](#json-of-quota-weeks):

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

### JSON of quota weeks

`weekly` without `--calendar-weeks` is `schemaVersion: 2` with `"weekBasis": "reset"`. `weekly` is one flat list. Each row keeps the keys above and adds `section`, `weekStartAt`, `weekEndAt` (the end of the time the row counts), `resetsAt` (the recorded reset), `weekSource` (`reset`, `extrapolated` or `calendar`), `usedPct`, `dollarsPerPercent`, `dollarsPerPercentWithheldReason` (`third_party_pricing_unverified`, `below_one_point` or `unpriced_calls`) and `figuresWithheldReason`. A row is identified by `(section, weekStartAt)`.

- **`sections`** has one entry per table: `key`, `label`, `state` (`ok`, `pending`, or `no_history` for calendar weeks), `withheldReason` (`quotaResetsPending` while readings are checked), `pool`, `bucketId`, `profileKey`, `totals`, `outside` (the usage of `No week`), `withheld` (recorded windows that can't be told apart from another one) and `otherLimits` (always empty here). `accountKey` is present when Antigravity has more than one real account.
- **`unassigned`** lists usage that no table counts, per limit and `reason`: `unidentified_model`, `multiple_accounts_spend_unattributed` or `profiles_without_account`.
- **`totals`** counts every row, everything outside them and `unassigned`, each call once. An unknown value is `null`.

With `--calendar-weeks` the output stays at `schemaVersion: 1` and adds `"weekBasis": "calendar"` and `"weekStartDay"` after the other keys.

## Where the data comes from

cctally reads the conversation stores under `~/.gemini/antigravity` (the App and the standalone IDE), `~/.gemini/antigravity-cli`, `~/.gemini/antigravity-ide` and `~/.gemini/antigravity-backup`. Set `ANTIGRAVITY_DATA_DIR` to a comma-separated list of roots to replace that default walk.

- **Read-safe.** Each store is copied, with its write-ahead log, by an isolated child process and read from the copy; the source tree's bytes, sizes and modification times are left as they were.
- **Counted once.** A retry, a separate child conversation and a backup copy of the same call count once.
- **Retained.** A call stays counted after Antigravity deletes or moves its store: `cache.db` keeps it, which is why `cache.db` is re-derivable except for Antigravity calls whose source Antigravity has deleted.

When the cctally data directory is inside an Antigravity data directory, every Antigravity request exits 2 with "<cmd>: Antigravity data is not read because the cctally data directory is inside an Antigravity data directory." Until migration `059_antigravity_accounting` is applied, an Antigravity read exits 3 with "<cmd>: Antigravity accounting is unavailable until migration 059_antigravity_accounting is applied (see `cctally db status`)."

## Analytics leaves

`project`, `diff`, `range-cost`, `cache-report`, `report` and `explain` behave as their flat pages describe for `--source antigravity`:

- The options that Antigravity cannot use are not offered and exit 2 as unrecognized: `--speed` on all six, `--account` on all but `report`, `--mode` and `--total-only` on `range-cost`, the anomaly options on `cache-report`, and `--detail` and `--sync-current` on `report`. The flat command with `--source antigravity` still accepts neutral defaults such as `--speed auto` and `--account unattributed`, and refuses unsupported values with its own message, such as "project: --speed is not supported for Antigravity."
- `report` takes `--account REF`, because a quota reading names its account. Spend does not, so `$ / 1%` stays withheld.
- Windows and `project --weeks` use configured calendar weeks, as Codex does.
- `cache-report` reports the cache read share and cache read savings over verified calls ([Cache Report vocabulary](../codex-parity.md#cache-report-vocabulary)).

## Exit codes

| Code | Meaning |
| --- | --- |
| 0 | Report printed, including the empty and absent cases. |
| 1 | A `--since` or `--until` of `daily`, `weekly`, `monthly` or `session` that is not a date, as in ccusage. The same for a bad date, week count or window on `project`, `diff`, `range-cost` and `cache-report`. |
| 2 | Any other usage error, an option that the command does not have, an unknown `--tz`, a `weekly` selector that matches no limit or is combined with `--calendar-weeks`, or the data-directory overlap refusal. |
| 3 | Antigravity accounting unavailable (migration 059 not applied), or the quota history for `weekly` could not be read; `--calendar-weeks` needs none. |

## Examples

```bash
cctally antigravity daily --since 20261101
cctally antigravity session --json
cctally antigravity weekly
cctally antigravity weekly --calendar-weeks --no-sync
cctally antigravity project --weeks 4
cctally antigravity cache-report --by-session
cctally antigravity report --weeks 4
```

## See also

- [Antigravity cost coverage](../antigravity-cost-coverage.md)
- [`codex`](codex.md) and [`claude`](claude.md), the other provider groups, and [the commands and options they share](../cli-contract.md#provider-commands)
- [`cache-sync`](cache-sync.md) for `--source antigravity`
- [`pricing-check`](pricing-check.md) for the Antigravity pricing leg
- [`antigravity quota`](antigravity-quota.md) and [`setup --antigravity`](setup.md#antigravity-status-line---antigravity) for quota
- [`antigravity percent-breakdown`](antigravity-percent-breakdown.md) and [`setup --antigravity-hooks`](setup.md#antigravity-appide-quota-hooks---antigravity-hooks) for per-percent cost milestones across CLI, App and IDE
