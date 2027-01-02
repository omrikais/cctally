# `codex-weekly`

Codex (OpenAI) usage grouped by 7-day quota week, from one reset to the next, with the percent of the limit used and the cost of one percent.

> Not a drop-in for upstream [`ccusage-codex`](../../README.md#acknowledgments)
> — upstream has no `codex weekly` command. This is an addition.

> Canonical form: [`cctally codex weekly`](codex.md) (this flat form remains as an alias).

## Config and sharing

By default `codex-weekly` shows [quota weeks](#how-week-boundaries-are-picked). [`--calendar-weeks`](#calendar-weeks) shows calendar weeks, and [`--current-window`](#current-reset-window) only the quota window you are in now. It accepts read-only `--config PATH` plus the common share flags. Those flags add a new artifact path only; without `--format`, the terminal and JSON output is unchanged. Shared artifacts label Codex, name accounts and Codex homes only by position (`Account 1`, `Root 2`), and should be reviewed before distribution; see [share.md](share.md).

## Synopsis

```
cctally codex-weekly
    [-s YYYY-MM-DD] [-u YYYY-MM-DD]
    [--calendar-weeks | --current-window]
    [--root-key KEY] [--limit-key KEY] [--account REF]
    [-b] [-o {asc,desc}]
    [--speed {auto,standard,fast}]
    [--json]
    [-z TZ] [-l LOCALE]
    [--compact] [--color] [--no-color | --noColor]
    [-O | --offline | --no-offline]
    [-d | --debug] [--debug-samples N]
```

## Options

| Flag | Description |
| --- | --- |
| `-s, --since YYYY-MM-DD` | Filter from date (inclusive). |
| `-u, --until YYYY-MM-DD` | Filter until date (inclusive). |
| `--calendar-weeks` | Show calendar weeks instead of quota weeks. Can't be combined with `--current-window`, `--root-key`, `--limit-key` or `--account`. See [Calendar weeks](#calendar-weeks). |
| `--current-window` | Report the current Codex 7-day quota window, from its start until now, instead of all weeks. Can't be combined with `--since` or `--until`. See [Current reset window](#current-reset-window). |
| `--root-key KEY` | Show only this Codex root. With `--current-window`: choose its window when more than one is active. |
| `--limit-key KEY` | Show only the weeks of this logical limit, with the usage it covers. With `--current-window`: choose its window when more than one is active. |
| `--account REF` | Show only this account. Takes a label, an email, a full account key or `unattributed`. |
| `-b, --breakdown` | Show per-model cost breakdown sub-rows. |
| `-o, --order {asc,desc}` | Sort direction by week (default `asc`). |
| `--speed {auto,standard,fast}` | `auto` (default) uses each request’s recorded session tier. `standard` or `fast` applies one tier to the whole report. |
| `--json` | Output JSON. |
| `-z, --timezone TZ` | IANA timezone for date bucketing. |
| `-l, --locale LOCALE` | No-op; accepted for drop-in compat. |
| `--compact` | Force compact table layout. |
| `--no-color`, `--noColor` | Print without ANSI color. Wins over `FORCE_COLOR`. `--noColor` is the ccusage spelling. |
| `--color` | Accepted for drop-in compatibility; has no effect. |
| `-O, --offline / --no-offline` | No-op; always offline. |
| `-d, --debug` | Emit a stderr "Codex Pricing Debug Report" (totals + top-N highest computed-cost entries). |
| `--debug-samples N` | Cap on top-entry sample rows (default 5; `N=0` suppresses the block). |

## Examples

```bash
cctally codex-weekly
cctally codex-weekly --since 20260301
cctally codex-weekly --breakdown
cctally codex-weekly --json
cctally codex-weekly --order desc
cctally codex-weekly --calendar-weeks
cctally codex-weekly --current-window
cctally codex weekly --current-window --json
```

## Pricing tier (`--speed`)

With `--speed auto` (the default), cctally uses the tier recorded in the
session when each request ran. If you turn Fast on for one request and then
turn it off, only that request gets the Fast multiplier. Other sessions and
earlier requests keep their own prices.

Codex records tier changes in `thread_settings_applied` events. cctally uses
the most recent matching event **before** each usage record. Older rollouts
can lack this evidence. Missing or unrecognized tiers use the Standard rate.
Current settings never fill gaps in history. These are estimates based on
recorded settings and the current price card.

Use `--speed standard` or `--speed fast` to compare the same usage at one
tier throughout. Fast multiplies each request’s cost by 2.5 for `gpt-5.5`
and its aliases, or 2 for other models. Token counts stay the same.

> `--speed` is a cctally extension on the flat `codex-*` form — the standalone
> `ccusage-codex` binary has no `--speed`. The canonical `cctally codex <cmd>`
> subgroup mirrors `ccusage codex <cmd>`, which does.

## Current reset window

`--current-window` replaces the weeks with one row: the Codex 7-day quota window you are in now, from its start until now. Codex records the window, its reset time and the percent used with each request, so the report needs no configuration.

- **The latest start picks the window.** When two 7-day windows for the same account, root and limit overlap, the one that started later stays current. The report shows the latest reading for that window, even if another session has since reported the old one.
- **The window starts 7 days before its reset.** Usage from that start until now counts, both ends included. When Codex reset the limit early and an older window still overlaps the new one, usage in the overlap counts once, for the current window.
- **Scope is strict.** The row counts only the chosen window's Codex root and, when the window belongs to an account, only that account's usage; unattributed usage is not added. A window for a separate model pool (such as GPT-5.3-Codex-Spark) counts only that model's usage, and a standard window never counts it.
- **More than one active window** (two Codex homes, two accounts, or two limits) is never summed. The command lists each candidate as a line of `--root-key`, `--limit-key` and, when the accounts differ, `--account` flags you can paste back to choose it.
- **The banner states the window**, for example `Window: Jul 13 09:00 → Jul 20 09:00 · 41% used`, and adds `(as of <time>)` when the percent comes from a reading older than the window's freshness limit. `--json` adds a `window` object (`startAt`, `resetsAt`, `asOf`, `usedPercent`, `capturedAt`, `freshness`, `identity`) after `totals`. Shared artifacts (`--format`) name the window and one time zone and carry no root, limit or account identifier.

The command reads only data that its own sync just finished writing. If Codex data is still being written or reconciled, it refuses rather than showing a partial total; run it again a moment later.

Exit codes with `--current-window`:

| Code | Meaning |
| --- | --- |
| `0` | The current window was reported (an active window with no usage yet is one zero row). |
| `1` | `-z, --timezone` is not a valid IANA zone. |
| `2` | No active 7-day window, more than one active window, a `--root-key` or `--limit-key` that matches no quota identity, an unknown `--account`, invalid share flags, or a flag conflict (`--since`/`--until` or `--calendar-weeks` with `--current-window`). |
| `3` | Codex data could not be read, it was still being written or reconciled (a concurrent ingest, an incomplete walk, pending account attribution), or the quota history is withheld while cctally restores it. These are retryable. |

## How week boundaries are picked

Codex records the reset time of its 7-day limit and the percent used with each request. Each recorded window is one week, from its start to its reset.

- **An early reset ends a week early.** When the next window starts before the recorded reset, the earlier week ends there. When Codex sets the percent back to zero inside a window and it stays low, that week is shown as two rows, before and after the reset. A short drop that returns is not counted as a reset.
- **Usage between two weeks is in the row `No week`.** When a window has ended and the next starts only with your next request, usage in between belongs to neither. The row appears only when there is such usage, and `Total` includes it.
- **Before the first recorded week**, weeks are 7-day steps back from it. They have no percent.
- **`Used %`** is the last percent recorded in the week, and **`$/1%`** is the week's cost divided by it. `$/1%` is blank when two quota weeks ran at the same time, because their usage can't be told apart, and in a week without usage here.
- **A week recorded without an account** still gives its dates to an account when all usage in it names that one account. `Used %` and `$/1%` stay blank there, because the usage does not prove whose percent it was. A week of several accounts, or with usage of no account, is shown under `no recorded account`.
- **`--since` and `--until`** keep the first overlapping week whole and end the last one at `--until`, with the percent recorded by then.

**Each limit has its own weeks.** When you have several Codex homes or accounts, use a separate model pool (such as GPT-5.3-Codex-Spark), or have usage without a recorded account, each gets its own table under its name, and a last line gives the total of all. Percents are never added up. Another weekly limit beside the standard one is named in a note with the `--root-key` and `--limit-key` that show all its weeks. Usage without any quota history is shown in calendar weeks, with a note.

The command reads only data that its own sync just finished writing. It waits up to 10 seconds for another command that is reading usage at that moment. If Codex data is still being written or reconciled after that, it refuses with exit code `3`; run it again a moment later, or use `--calendar-weeks`, which needs no quota history. A selector that matches nothing exits `2`.

## JSON

The default is `schemaVersion: 2` with `"weekBasis": "reset"`. `weekly` is one flat list. Each row keeps the keys of a calendar week and adds `section`, `weekStartAt`, `weekEndAt` (the end of the time the row counts), `resetsAt` (the recorded reset), `weekSource` (`reset`, `extrapolated` or `calendar`), `usedPct`, `dollarsPerPercent`, `dollarsPerPercentWithheldReason` (`overlapping_windows`, or `unattributed_window` for a recorded week that names no account) and `figuresWithheldReason`. A row is identified by `(section, weekStartAt)`.

`sections` has one entry per table: `key`, `label`, `state` (`ok`, or `no_history` for calendar weeks), `pool`, `sourceRootKey`, `logicalLimitKey` (`null` when the weeks come from more than one key), `totals`, `outside` (the usage of `No week`), `withheld` (recorded windows that are not shown, each with its `usedPercent` and a reason: `inside_current_window`, or `bounds_used_by_account` when another section shows the week), `otherLimits` and `currentWindow` (the whole present window when a reset divides it). `accountKey` is present when Codex has more than one real account. `totals` counts every row and everything outside them, and an unknown value is `null`.

With `--calendar-weeks` and `--current-window` the output stays at `schemaVersion: 1`.

## Calendar weeks

`cctally codex weekly --calendar-weeks` groups usage by calendar week, as this command did by default before quota weeks. A week starts on `collector.week_start` (default `monday`) in the display timezone. All accounts, Codex homes and models are in one table without `Used %` and `$/1%`. `--json` adds `"weekBasis": "calendar"` and `"weekStartDay"` after the other keys.

## Notes

Same dedup, token-semantics, and unknown-model behavior as
[`codex-daily`](codex-daily.md#notes--diverges-from-upstream-ccusage-codex-on-duplicate-events).
The `--debug` report shape is shared too — see
[Pricing debug report](codex-daily.md#pricing-debug-report---debug).

## See also

- [`weekly`](weekly.md) — Claude equivalent
- [`codex-daily`](codex-daily.md), [`codex-monthly`](codex-monthly.md), [`codex-session`](codex-session.md)
- [Configuration · week-start resolution](../configuration.md#week-start-resolution-order)
