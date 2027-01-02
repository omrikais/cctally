# `five-hour-blocks`

List API-anchored 5-hour blocks with rollup totals plus 7d-drift columns.

> **Cost coverage:** Stored Claude block costs are
> [transcript-derived lower bounds](../claude-cost-coverage.md), not exact
> `/usage` billing totals.

> **Which 5h command?** [`blocks`](blocks.md) is the ccusage-compatible per-window view (includes `~`-prefixed heuristic rows when no recorded reset covers a window); `five-hour-blocks` (this page) is the API-anchored analytics view with model/project rollups and 7d drift; [`five-hour-breakdown`](five-hour-breakdown.md) drills into per-percent milestones inside one block.

> Also [`cctally claude quota blocks`](claude.md): the same command under the provider group. `cctally claude blocks` is the other view, [`blocks`](blocks.md).

## Synopsis

```
cctally five-hour-blocks
    [-s YYYYMMDD] [-u YYYYMMDD]
    [--breakdown {model,project}]
    [-m {auto,calculate,display}]
    [--json] [--no-color] [--tz TZ]
```

## Purpose

Analytics view on the `five_hour_blocks` table populated by `record-usage`
each tick. Distinct from `cctally blocks` (the upstream-parity drop-in that
also shows heuristic-anchored windows): `five-hour-blocks` is API-anchored
only, and adds 7d-drift columns plus a `⚡` reset-crossing marker.

## Options

| Flag | Description |
| --- | --- |
| `-s, --since YYYYMMDD` | Filter from date (inclusive). |
| `-u, --until YYYYMMDD` | Filter until date (inclusive). |
| `--breakdown {model,project}` | Add per-model OR per-project rollup-child rows under each parent block (single value, not multi). |
| `-m, --mode {auto,calculate,display}` | **Accepted as a no-op** for surface parity with the sibling `cctally blocks --mode`. Unlike `blocks`/`daily`/etc. — which recompute per-entry cost from `session_entries` at query time and so honor the mode — `five-hour-blocks` reports the **authoritative materialized** `five_hour_blocks.total_cost_usd`, computed at record-time (always `auto` semantics) by `_compute_block_totals`. There is no query-time per-entry cost path to re-source, so the flag changes nothing. Output is byte-identical across `auto`/`calculate`/`display`. |
| `--json` | Emit camelCase JSON (`schemaVersion: 1`). |
| `--no-color` | Print without ANSI color. Wins over `FORCE_COLOR`. |
| `--tz TZ` | Display timezone for this call (`local`, `utc`, or IANA, e.g. `America/New_York`). Overrides config `display.tz`. See [Display timezone](config.md#how-displaytz-interacts-with-subcommands) for the full contract (parsing scope, JSON UTC invariant). |

## Default columns

7-column table:

| Block Start | Status | 5h % | Cost | $/1% | 7d % range | Δ7d |

- **Block Start** — `block_start_at` formatted `YYYY-MM-DD HH:MM <zone>`. Crossed-reset rows render with a leading `⚡ ` prefix on this cell (mirroring the `~` heuristic-anchor convention in `cctally blocks`).
- **Status** — `ACTIVE` (the window is running), `pending` (the block is not the current one and its final cost is not settled yet) or `closed`. See [What a block's cost covers](#what-a-blocks-cost-covers).
- **5h %** — `final_five_hour_percent`; live for the active row.
- **Cost** — `total_cost_usd`. It is recomputed on every usage reading while the block is open, and final once the block closes. A `†` after it means the cost stops before the window's reset.
- **$/1%** — `cost / 5h%`. Renders `—` when 5h% < 0.5 (matches `report` $/1% clamp).
- **7d % range** — `seven_day_pct_at_block_start → seven_day_pct_at_block_end`, e.g. `62.5→66.7`. Right side is the latest live 7d% for the active row. Either side renders `—` when it is withheld; see below.
- **Δ7d** — signed pp delta (`end − start`); `—` when `crossed_seven_day_reset=1`, when `seven_day_pct_at_block_start` is null, or when either side is withheld.

### What a block's cost covers

A block closes about ten minutes after its window resets, at the next Claude usage reading of its account. Its cost then counts everything its account used from the start of the window to its reset, including work done after the last usage reading, and a request that continues past the reset is counted once.

- **`pending`** — the block is no longer the current one, and it has not closed yet. Usually its window has reset, and it is waiting for that reading or for a complete read of the local transcripts. A block also reads `pending` before its reset when a new window has already replaced it, or when you have switched to another account. Its cost is provisional and can still rise. The footer explains the status.
- **`†`** — the cost counts usage only up to the last usage reading before the reset. Blocks that an earlier cctally version closed look like this, and so can a few blocks that were open while you upgraded. They keep their recorded cost: `cctally db rederive` does not extend it to the reset.

Usage recorded while cctally could not tell which Claude account was active belongs to no known account, so a block of a known account does not include it.

`5h %`, the `7d % range` and `lastObservedAtUtc` always describe the last usage reading, not the reset. A block can therefore cost more than its percentage suggests when a lot was used after that reading, and its `$/1%` is higher for the same reason.

### A weekly percentage a credit retired is withheld, not shown

When an in-place weekly credit retires a weekly percentage, a block whose weekly start or weekly end was observed at that retired level no longer renders the number. The cell reads `—`, and `Δ7d` reads `—` with it, because a delta against a withheld value would state a burn nobody observed. This applies at both ends of the range, to closed blocks as well as to the active one, and to reset-crossing blocks. **A block observed only before the credit is unchanged** — that is historical truth, not a retired value, so its stored figures still render.

The rule is a read-time filter, so it applies to stores recorded before the behaviour existed as well as to new ones, and `--json` follows the table: `sevenDayPctAtBlockStart`, `sevenDayPctAtBlockEnd` and `sevenDayPctDeltaPp` are `null` where the table renders `—`. Read a `null` there as withheld, never as zero.

**One condition, on a multi-account install only.** The guarantee is unconditional when the machine has a single Claude account. With more than one, it is conditional on open issue #837: `cctally record-credit` builds its whole credit plan from reads that name no account and resolves the account it stamps only afterwards, so a manual credit's floor can be recorded under an account other than the one whose value it retired. This command's filter is correctly scoped to each block's own account — a credit under one account must not retire another account's observations — so when the floor lands under the wrong account the filter finds no credit for the right one and the retired value is still shown. `cctally account list` reports how many accounts a store holds.

## Default time window

No implicit date filter; capped at **last 50 rows** descending by `block_start_at` when neither `--since` nor `--until` is given. Either filter lifts the cap and returns all rows in the date range.

## Footer

```
<N> blocks · cost: $<sum>[ · ⚡ = block crossed weekly reset]
```

The `⚡` legend only appears when at least one row crossed. Two more lines follow when a listed block needs them:

```
† = cost counted only up to the last usage reading
pending = final cost not settled yet
```

Shared output (`--format md`, `html` or `svg`) carries one note instead when it includes such a block.

## Examples

```bash
cctally five-hour-blocks
cctally five-hour-blocks --since 20260420
cctally five-hour-blocks --breakdown model
cctally five-hour-blocks --breakdown project --json
```

## JSON shape

```jsonc
{
  "schemaVersion": 1,
  "window": { "since": "...", "until": "...", "limit": 50, "order": "desc",
              "count": 12, "truncated": false },
  "blocks": [
    {
      "blockStartAt":             "2026-04-30T19:30:00Z",
      "fiveHourWindowKey":        1777595400,
      "fiveHourResetsAt":         "2026-05-01T00:30:00Z",
      "lastObservedAtUtc":        "2026-04-30T23:36:11Z",
      "status":                   "active",
      "finalFiveHourPercent":     66.7,
      "totalCost":                81.45,
      "costBasis":                "openLastObservation",
      "dollarsPerPercent":        1.22,
      "inputTokens":              12345,
      "outputTokens":             67890,
      "cacheCreationTokens":      11111,
      "cacheReadTokens":          22222,
      "sevenDayPctAtBlockStart":  62.5,
      "sevenDayPctAtBlockEnd":    66.7,
      "sevenDayPctDeltaPp":       4.2,
      "crossedSevenDayReset":     false,
      "modelBreakdowns":   [ /* present iff --breakdown=model */ ],
      "projectBreakdowns": [ /* present iff --breakdown=project */ ]
    }
  ]
}
```

`costBasis` says what `totalCost` counts:

| Value | Meaning |
| --- | --- |
| `openLastObservation` | The block is open: usage up to the last reading. **The cost is provisional.** |
| `windowEnd` | Final, and complete through the window's reset. |
| `lastObservation` | Final, but only up to the last reading. |
| `null` | The block was closed by a version this one does not know. |

`status` is `active` or `closed` and has no value for a pending block, which reads `closed`. Check `costBasis` for `openLastObservation` before you treat a `closed` block's cost as final.

`modelBreakdowns` / `projectBreakdowns` are mutually exclusive: each is
present only under the matching `--breakdown` value, omitted otherwise.
The sentinel `"projectPath": "(unknown)"` covers entries with NULL
`session_files.project_path`.

## Credit annotations

When Anthropic issues an in-place 5h credit (utilization drops while
`rate_limits.5h.resets_at` stays unchanged), affected block rows render
with an inline `⚡ credited −Xpp @ HH:MM` chip beside the block-start
time. Multiple credits in the same block concatenate as `⚡ −Xpp, −Ypp`
(up to ~30 distinct 10-minute slots per block; same-slot collisions
absorb to the first observation by the underlying
`UNIQUE(five_hour_window_key, effective_reset_at_utc)` schema
constraint). The chip carries through `--format md` / `html` / `svg`
share output in the same `block_start` cell.

JSON envelopes carry the credit details per block. Each credit row
exposes the 10-min-floored effective moment plus the pre- and post-credit
percent values so downstream consumers can render the chip without
re-querying snapshots:

```jsonc
{
  "blockStartAt": "2026-05-16T19:30:00Z",
  "credits": [
    {
      "effectiveResetAtUtc": "2026-05-16T21:00:00Z",
      "priorPercent":         28.0,
      "postPercent":          8.0,
      "deltaPp":              -20.0
    }
  ]
}
```

The `credits` field is omitted (or empty `[]`) on uncredited blocks.

## Notes

- API-anchored only. Heuristic windows (no recorded `rate_limits.5h.resets_at`
  snapshot) never produce a `five_hour_blocks` row; they remain visible
  via `cctally blocks` with a `~` prefix.
- `total_cost_usd` and the four token columns are recomputed every tick
  from `session_entries`; pricing edits to `CLAUDE_MODEL_PRICING` take
  effect on the next `record-usage` tick with no invalidation.
- `--tz` affects display only. `--since` / `--until` accept `YYYYMMDD` and parse as the corresponding UTC date (this command's selectors are not display-tz-shifted; see [Display timezone](config.md#how-displaytz-interacts-with-subcommands)).

## See also

- [`blocks`](blocks.md) — upstream-parity drop-in including heuristic windows
- [`five-hour-breakdown`](five-hour-breakdown.md) — per-percent milestones inside one block
- [`record-usage`](record-usage.md) — populates `five_hour_blocks` each tick


## Shareable output

`cctally five-hour-blocks` accepts `--format {md,html,svg}` and related flags for shareable artifacts. See [share.md](share.md) for the full flag reference.
