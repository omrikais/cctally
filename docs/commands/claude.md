# `claude`

Claude usage, analytics and quota commands under one group. `daily`, `monthly`, `weekly`, `session`, `blocks` and `statusline` are drop-ins for `ccusage claude <cmd>`: paste a `ccusage claude …` command and it runs offline.

> **Cost coverage:** Claude dollar and token totals are
> [transcript-derived lower bounds](../claude-cost-coverage.md), not exact
> `/usage` billing totals.

> Every command here also has a flat name, such as `cctally daily`. Both names run the same code, so the output, the JSON and the exit code are identical. The flat names stay supported and are not deprecated.

## Synopsis

```
cctally claude <command> [flags]

<command> ∈ { daily, monthly, weekly, session,
              project, diff, range-cost, cache-report, report, explain,
              percent-breakdown,
              quota {forecast, blocks, breakdown, reset, rate},
              blocks, statusline }
```

## Subcommands

| Subcommand | Same command as | Page |
| --- | --- | --- |
| `cctally claude daily` | `cctally daily` | [daily.md](daily.md) |
| `cctally claude monthly` | `cctally monthly` | [monthly.md](monthly.md) |
| `cctally claude weekly` | `cctally weekly` | [weekly.md](weekly.md) |
| `cctally claude session` | `cctally session` | [session.md](session.md) |
| `cctally claude project` | `cctally project --source claude` | [project.md](project.md) |
| `cctally claude diff` | `cctally diff --source claude` | [diff.md](diff.md) |
| `cctally claude range-cost` | `cctally range-cost --source claude` | [range-cost.md](range-cost.md) |
| `cctally claude cache-report` | `cctally cache-report --source claude` | [cache-report.md](cache-report.md) |
| `cctally claude report` | `cctally report --source claude` | [report.md](report.md) |
| `cctally claude explain` | `cctally explain --source claude` | [explain.md](explain.md) |
| `cctally claude percent-breakdown` | `cctally percent-breakdown` | [percent-breakdown.md](percent-breakdown.md) |
| `cctally claude quota forecast` | `cctally forecast` | [forecast.md](forecast.md) |
| `cctally claude quota blocks` | `cctally five-hour-blocks` | [five-hour-blocks.md](five-hour-blocks.md) |
| `cctally claude quota breakdown` | `cctally five-hour-breakdown` | [five-hour-breakdown.md](five-hour-breakdown.md) |
| `cctally claude quota reset` | `cctally record-credit` | [record-credit.md](record-credit.md) |
| `cctally claude quota rate` | `cctally quota` | [quota.md](quota.md) |
| `cctally claude blocks` | `cctally blocks` | [blocks.md](blocks.md) |
| `cctally claude statusline` | `cctally statusline` | [statusline.md](statusline.md) |

The linked page has the options, the output and the exit codes. The six analytics commands (`project`, `diff`, `range-cost`, `cache-report`, `report` and `explain`) are fixed to Claude, so they take neither `--source` nor `--speed`, which has a meaning only for Codex.

## Quota

`cctally claude quota` groups the commands about Claude's own limits, as `quota` does for Codex and Antigravity. It needs one of its commands; alone it is a usage error (exit `2`).

- **`quota rate` and `cctally quota`** are the same command: how much quota a token uses, and whether that rate has changed. `cctally quota` without a provider keeps this meaning.
- **`quota blocks` and `blocks`** differ. `quota blocks` lists the 5-hour windows that Claude reported, with their percentages. `blocks` is the ccusage view, which groups activity into 5-hour blocks.
- **`quota reset`** records a weekly credit that cctally did not detect. Like `record-credit`, it shows a preview first and writes only after you confirm.
- **No `history` or `statusline`.** cctally has no list of single Claude readings to show, and the status line is `cctally claude statusline`.

## Examples

```bash
cctally claude daily --since 2026-05-01
cctally claude blocks
cctally claude weekly --json
cctally claude session --breakdown
cctally claude percent-breakdown
cctally claude quota forecast
cctally claude quota blocks --tz Asia/Tokyo
```

## Notes

- `cctally claude` without a command is a usage error (exit `2`).
- `budget`, `refresh-usage`, `record-usage` and `sync-week` have no grouped form.
- The three providers share one set of commands and options. [Provider commands](../cli-contract.md#provider-commands) lists it, with the reason for each difference.

## See also

- [`codex`](codex.md) — the Codex-source subgroup (`ccusage codex …`)
- [`antigravity`](antigravity.md) — the Antigravity-source subgroup (`ccusage antigravity …`)
- The flat aliases: [`daily`](daily.md), [`monthly`](monthly.md),
  [`weekly`](weekly.md), [`session`](session.md), [`blocks`](blocks.md),
  [`statusline`](statusline.md), [`percent-breakdown`](percent-breakdown.md),
  [`forecast`](forecast.md), [`five-hour-blocks`](five-hour-blocks.md),
  [`five-hour-breakdown`](five-hour-breakdown.md),
  [`record-credit`](record-credit.md), [`quota`](quota.md)
