# Commands

One page per subcommand. Pages follow a consistent shape:

> Synopsis · Purpose · When to use · Options · Examples · Notes · See also

## Setup, recording, and reporting

| Command | Page |
| --- | --- |
| `setup` | [setup.md](setup.md) — install cctally into Claude Code (hooks + symlinks) |
| `data-dir` | [data-dir.md](data-dir.md) — show where the data is, or move it to another folder or disk |
| `hook-tick` | [hook-tick.md](hook-tick.md) — internal per-fire runtime (invoked by hooks) |
| `record-usage` | [record-usage.md](record-usage.md) |
| `refresh-usage` | [refresh-usage.md](refresh-usage.md) — manual OAuth usage-API refresh |
| `sync-week` | [sync-week.md](sync-week.md) |
| `report` | [report.md](report.md) |
| `percent-breakdown` | [percent-breakdown.md](percent-breakdown.md) |
| `forecast` | [forecast.md](forecast.md) |
| `five-hour-blocks` | [five-hour-blocks.md](five-hour-blocks.md) |
| `five-hour-breakdown` | [five-hour-breakdown.md](five-hour-breakdown.md) |
| `record-credit` | [record-credit.md](record-credit.md) |
| `quota` | [quota.md](quota.md) |
| `project` | [project.md](project.md) |

## Diagnostics

| Command | Page |
| --- | --- |
| `cache-report` | [cache-report.md](cache-report.md) |
| `cache-sync` | [cache-sync.md](cache-sync.md) |
| `doctor` | [doctor.md](doctor.md) — health report (read-only except its disposable journal-scan cache) (install / hooks / OAuth / DB / freshness / pricing / safety) |
| `explain` | [explain.md](explain.md) — which subjects account for the window's locally retained cost, over seven contributor classes: four accounting-native and three conversation-derived |
| `pricing-check` | [pricing-check.md](pricing-check.md) — detect stale/missing embedded model pricing (coverage / LiteLLM drift / `/v1/models` existence) |
| `range-cost` | [range-cost.md](range-cost.md) |

## Provider groups

The three groups share one set of commands and options; see [Provider commands](../cli-contract.md#provider-commands).

| Command | Page |
| --- | --- |
| `claude <cmd>` | [claude.md](claude.md) — drop-in for `ccusage claude …`; every Claude report and quota command, each also under a flat name |
| `codex <cmd>` | [codex.md](codex.md) — drop-in for `ccusage codex …`; also the analytics and [`quota`](codex-quota.md) of Codex; the four accounting reports also have the flat `codex-*` names |
| `antigravity <cmd>` | [antigravity.md](antigravity.md) — drop-in for `ccusage antigravity …`, with the analytics and [`quota`](antigravity-quota.md) of Antigravity |

## Claude usage rollups

Claude dollar and token totals follow the shared
[Claude cost coverage contract](../claude-cost-coverage.md): they are
transcript-derived lower bounds, not exact `/usage` billing totals.

| Command | Page |
| --- | --- |
| `daily` | [daily.md](daily.md) |
| `monthly` | [monthly.md](monthly.md) |
| `weekly` | [weekly.md](weekly.md) |
| `blocks` | [blocks.md](blocks.md) |
| `session` | [session.md](session.md) |

## Codex usage rollups

| Command | Page |
| --- | --- |
| `codex-daily` | [codex-daily.md](codex-daily.md) |
| `codex-monthly` | [codex-monthly.md](codex-monthly.md) |
| `codex-weekly` | [codex-weekly.md](codex-weekly.md) |
| `codex-session` | [codex-session.md](codex-session.md) |
| `cctally codex percent-breakdown` | [codex-percent-breakdown.md](codex-percent-breakdown.md) |

## Wrappers

The bash wrappers in `bin/` exist for muscle-memory shortcuts:

- `cctally-dollar-per-percent` ≡ `cctally report --sync-current`
- `cctally-sync-week` ≡ `cctally sync-week`
- `cctally-explain` ≡ `cctally explain`
- `cctally-forecast` ≡ `cctally forecast`
- `cctally-project` ≡ `cctally project`

Each forwards `"$@"`, so all flags from the underlying command work.
