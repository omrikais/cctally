# `cctally codex percent-breakdown`

Per-percent cumulative and marginal Codex cost milestones for one native
seven-day quota cycle. Its terminal output uses the same week header, section
label, boxed table, columns, alignment, and number formatting as
[`cctally percent-breakdown`](percent-breakdown.md).

## Synopsis

```text
cctally codex percent-breakdown
    [--reset-at ISO-8601]
    [--speed {auto,standard,fast}]
    [--root-key FULL_SOURCE_ROOT_KEY]
    [--limit-key FULL_LOGICAL_LIMIT_KEY]
    [--account REF]
    [--sync]
    [--config PATH]
    [--tz TZ]
    [--no-color]
    [--json]
```

If tier history is pending after an upgrade, run
`cctally cache-sync --source codex` or use `--sync` before reading costs.

## Cycle selection

Without `--reset-at`, the command shows the native seven-day cycle that is open at the current time, however long ago Codex was last used. Where two cycles of one account, root and limit overlap, the one that started later is the open one. A standard cycle goes before the cycle of a separate model pool, and the current Codex home before one you no longer use.

When several cycles are open (two accounts, two Codex homes or two limits), the command shows the only one used within the last hour. If none or more than one was used in that hour, it lists them and exits `2`. Independent percentages are never summed, averaged, or merged.

`--reset-at` selects a retained cycle by its exact reset timestamp; date-only input is rejected, a naive timestamp means UTC, and an offset-aware timestamp is normalized to UTC. `--root-key` and `--limit-key` are exact and case-sensitive. `--account` takes a full account key first, then a label, an email or a unique key prefix.

When no cycle is open, the message names the last reset and the `--reset-at` option that shows that cycle. When several cycles match, each one is listed with its reset (and its account, when you have more than one) and, on the next line, the options to paste back.

## Age of the last reading

Codex reports its quota only while you use it, so the percentages can be older than the open cycle. When the last reading is more than an hour old, the terminal prints its time and age under the week:

```text
Week: 2026-07-13 09:00 UTC -> 2026-07-20 09:00 UTC
Last quota reading: 2026-07-15 11:00 UTC (6h 0m ago)
```

In `--json`, `freshness` gives the same facts for an open cycle, whether or not the reading is old.

## Cost and five-hour correlation

The command reads the same durable `quota_percent_milestones` projection used
by the dashboard hero modal. Token and cost totals are correlated to the
selected source root and physical observation tuple, then repriced at query
time. `--speed auto` uses the tier recorded for each request in that session,
with Standard as the fallback. `--speed standard` and `--speed fast` apply a
single tier to all requests in the breakdown.

The `5h at crossing` column uses the latest matching native five-hour
observation for the same source root, observed slot, and provider limit at the
crossing time. If that evidence is genuinely absent, the cell is `n/a`.

Like the Claude equivalent, the command reads the already-materialized durable
projection by default. This keeps the normal report path fast and does not scan
rollout files. `--sync` explicitly refreshes retained Codex rollout data and
reconciles the projection before rendering.

## Options

| Flag | Description |
| --- | --- |
| `--reset-at ISO-8601` | Exact retained seven-day reset. Defaults to the open cycle. |
| `--speed {auto,standard,fast}` | Query-time Codex pricing tier. |
| `--root-key FULL_SOURCE_ROOT_KEY` | Exact source-root selector. |
| `--limit-key FULL_LOGICAL_LIMIT_KEY` | Exact logical-limit selector. |
| `--account REF` | Show this account's cycle, cost and 5-hour percentages. Takes a full account key, a label, an email, a unique key prefix or `unattributed`. |
| `--sync` | Refresh retained Codex evidence and its projection before rendering. |
| `--config PATH` | Read display settings from another config file for this invocation. |
| `--tz TZ` | Display timezone (`local`, `utc`, or an IANA name). |
| `--json` | Emit a stamped machine-readable envelope. |

## JSON contract

JSON is stamped first with `schemaVersion: 1` and includes `source: "codex"`,
the selected root-qualified `identity`, `weekStartDate`, `weekEndDate`,
`weekStartAt`, `weekEndAt`, `generatedAt`, and:

```text
milestones: [{
  percentThreshold,
  cumulativeCostUSD,
  marginalCostUSD,
  capturedAt,
  fiveHourPercentAtCrossing
}]
```

For a cycle that is open now, `freshness` describes its last reading: `state` (`fresh` or `stale`), `source`, `capturedAt`, `ageSeconds` and `staleAfterSeconds`. A closed cycle, also one that an early reset replaced, has no such key.

This is the existing `percent-breakdown` milestone vocabulary with an additive
provider marker. Consumers must tolerate additive fields. JSON timestamps are
UTC with a `Z` suffix.

## Exit codes

| Code | Meaning |
| --- | --- |
| `0` | The cycle was shown. |
| `2` | No cycle is open, several match, an exact selector matches nothing, or an option is invalid. |
| `3` | The quota history is withheld while cctally restores it, or `cache.db` stayed busy during `--sync`. Run the command again later. |

## Examples

```bash
cctally codex percent-breakdown
cctally codex percent-breakdown --root-key <full-root-key> --limit-key <full-limit-key>
cctally codex percent-breakdown --reset-at 2026-07-15T15:00:00Z --speed standard
cctally codex percent-breakdown --json
```

## See also

- [`percent-breakdown`](percent-breakdown.md) — the Claude weekly equivalent
- [`codex quota breakdown`](codex-quota.md#breakdown) — the lower-level
  arbitrary-duration native block view
- [`codex`](codex.md) — all Codex reporting commands
