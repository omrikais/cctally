# `codex-weekly`

Codex (OpenAI) usage grouped by week (week-start day from `config.json`).

> Not a drop-in for upstream [`ccusage-codex`](../../README.md#acknowledgments)
> — upstream has no `codex weekly` command. This is an addition.

> Canonical form: [`cctally codex weekly`](codex.md) (this flat form remains as an alias).

## Config and sharing

By default `codex-weekly` is the calendar-week Codex accounting view (using the configured week-start day); with [`--current-window`](#current-reset-window) it reports the native Codex 7-day quota window instead. It accepts read-only `--config PATH` plus the common share flags. Those flags add a new artifact path only; without `--format`, its legacy terminal/JSON/empty output is unchanged. Shared artifacts label Codex and should be reviewed before distribution; see [share.md](share.md).

## Synopsis

```
cctally codex-weekly
    [-s YYYY-MM-DD] [-u YYYY-MM-DD]
    [--current-window [--root-key KEY] [--limit-key KEY] [--account REF]]
    [-b] [-o {asc,desc}]
    [--speed {auto,standard,fast}]
    [--json]
    [-z TZ] [-l LOCALE]
    [--compact] [--color] [--noColor]
    [-O | --offline | --no-offline]
    [-d | --debug] [--debug-samples N]
```

## Options

| Flag | Description |
| --- | --- |
| `-s, --since YYYY-MM-DD` | Filter from date (inclusive). |
| `-u, --until YYYY-MM-DD` | Filter until date (inclusive). |
| `--current-window` | Report the current Codex 7-day quota window, from its start until now, instead of calendar weeks. Can't be combined with `--since` or `--until`. See [Current reset window](#current-reset-window). |
| `--root-key KEY` | With `--current-window`: choose the window of this Codex root when more than one is active. |
| `--limit-key KEY` | With `--current-window`: choose the window of this logical limit when more than one is active. |
| `--account REF` | With `--current-window`: choose this account's window and count only its usage. Takes a label, an email, a full account key or `unattributed`. |
| `-b, --breakdown` | Show per-model cost breakdown sub-rows. |
| `-o, --order {asc,desc}` | Sort direction by week (default `asc`). |
| `--speed {auto,standard,fast}` | `auto` (default) uses each request’s recorded session tier. `standard` or `fast` applies one tier to the whole report. |
| `--json` | Output JSON. |
| `-z, --timezone TZ` | IANA timezone for date bucketing. |
| `-l, --locale LOCALE` | No-op; accepted for drop-in compat. |
| `--compact` | Force compact table layout. |
| `--color` / `--noColor` | No-op; accepted for drop-in compat. |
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

`--current-window` replaces the calendar weeks with one row: the Codex 7-day quota window you are in now, from its start until now. Codex records the window, its reset time and the percent used with each request, so the report needs no configuration.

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
| `2` | No active 7-day window, more than one active window, a `--root-key` or `--limit-key` that matches no quota identity, an unknown `--account`, invalid share flags, or a flag conflict (`--since`/`--until` with `--current-window`, or a selector without it). |
| `3` | Codex data could not be read, or it was still being written or reconciled (a concurrent ingest, an incomplete walk, pending account attribution). These are retryable. |

## How week boundaries are picked

Without `--current-window`, week boundaries come straight from `config.json → collector.week_start` (default `monday`): calendar weeks, not Codex quota windows. To see the 7-day window Codex actually counts against your limit, use [`--current-window`](#current-reset-window), which takes its boundaries from the reset times Codex records.

## Notes

Same dedup, token-semantics, and unknown-model behavior as
[`codex-daily`](codex-daily.md#notes--diverges-from-upstream-ccusage-codex-on-duplicate-events).
The `--debug` report shape is shared too — see
[Pricing debug report](codex-daily.md#pricing-debug-report---debug).

## See also

- [`weekly`](weekly.md) — Claude equivalent (uses snapshot anchor instead of config)
- [`codex-daily`](codex-daily.md), [`codex-monthly`](codex-monthly.md), [`codex-session`](codex-session.md)
- [Configuration · week-start resolution](../configuration.md#week-start-resolution-order)
