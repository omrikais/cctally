# `five-hour-breakdown`

Per-percent cumulative + marginal cost milestones inside a single
API-anchored 5-hour block. Mirror of `percent-breakdown` for the 5h axis.

> **Cost coverage:** Stored Claude milestone costs are
> [transcript-derived lower bounds](../claude-cost-coverage.md), not exact
> `/usage` billing totals.

> **Which 5h command?** [`blocks`](blocks.md) is the ccusage-compatible per-window view (includes `~`-prefixed heuristic rows when no recorded reset covers a window); [`five-hour-blocks`](five-hour-blocks.md) is the API-anchored analytics view with model/project rollups and 7d drift; `five-hour-breakdown` (this page) drills into per-percent milestones inside one block.

> Also [`cctally claude quota breakdown`](claude.md): the same command under the provider group.

## Synopsis

```
cctally five-hour-breakdown
    [--block-start ISO8601 | --ago N]
    [--json] [--no-color] [--tz TZ]
```

## Purpose

When `record-usage` sees a 5h-window snapshot crossing an integer percent
threshold, it writes a row to `five_hour_milestones`. This command renders
those rows for one block so you can see exactly when each percent was
reached and what it cost incrementally — the same lens as
`percent-breakdown`, but scoped to a 5h window instead of a week.

## Block selector

| Flag | Behavior |
| --- | --- |
| _(none — default)_ | Current/most-recent API-anchored block (active or last-closed). |
| `--block-start <iso>` | Explicit. Accepts ISO 8601 with offset (`2026-04-30T19:30:00Z`, `2026-04-30T22:30:00+03:00`) or naive (`2026-04-30T19:30`). **Naive selectors are interpreted as UTC.** Date-only inputs (`2026-04-30`) are rejected with exit 2. |
| `--ago N` | Relative; `0` = current, `1` = previous, …. Mutually exclusive with `--block-start`. |

`--tz` affects display only; it does NOT shift selector parsing.

The selector resolves through `_canonical_5h_window_key`, so any
timestamp within the same 10-minute floor as the actual block matches
correctly.

## Options

| Flag | Description |
| --- | --- |
| `--block-start ISO8601` | Explicit selector (see above). |
| `--ago N` | Relative selector (see above). |
| `--json` | Emit camelCase JSON (`schemaVersion: 1`). |
| `--no-color` | Print without ANSI color. Wins over `FORCE_COLOR`. |
| `--tz TZ` | Display timezone for this call (`local`, `utc`, or IANA, e.g. `America/New_York`). Overrides config `display.tz`. See [Display timezone](config.md#how-displaytz-interacts-with-subcommands) for the full contract (parsing scope, JSON UTC invariant). Note: `--block-start` selector parsing is **not** display-tz-shifted (see callout in "Block selector" above). |

## Header line

```
Block: 2026-04-30 19:30 UTC (active, 4h 06m elapsed) · 5h%: 66.7% · 7d% 62.5→66.7 (Δ +4.2pp)
```

- Closed blocks: `(closed, ended HH:MM)`.
- Blocks whose final cost is not settled yet: `(pending, ended HH:MM)`, or `(pending, ends HH:MM)` when a new window replaced the block before its reset.
- Crossed-reset blocks: append ` ⚡ crossed weekly reset` and Δ renders as `—`.
- The header's `7d%` range renders `—`, with `(—)` for the delta, when an in-place weekly credit retired the value either end of the range was observed at. That applies to closed blocks as well as to the active one, and `--json` follows: the block object's `sevenDayPctAtBlockStart`, `sevenDayPctAtBlockEnd` and `sevenDayPctDeltaPp` are `null` in the same case. A block observed only before the credit is unchanged, because its stored figures are historical truth rather than a retired value. `cctally five-hour-blocks` applies the same rule to its `7d % range` and `Δ7d` columns; see [`five-hour-blocks.md`](five-hour-blocks.md) for the full statement, including the one condition that applies on a multi-account install.

When the block's cost does not cover its whole window, one line follows the header and names the last usage reading. It appears with or without milestones:

```
Final cost not settled yet; last usage reading 23:36.
Cost counted only up to the last usage reading, 23:36.
```

The first is a pending block: it is no longer the current one and has not closed yet, so its cost can still rise. The second is a closed block whose cost stops before its window's reset, usually because an earlier cctally version closed it. [What a block's cost covers](five-hour-blocks.md#what-a-blocks-cost-covers) explains both. A closed block's cost can be higher than the cumulative cost of its last crossing, because usage after that crossing counts too.

## Default columns

| # | Threshold | Cumulative Cost | Marginal Cost | 7d at crossing |

- **#** — 1-indexed row number.
- **Threshold** — `percent_threshold` formatted `1%`, `2%`, ….
- **Cumulative Cost** — `block_cost_usd`.
- **Marginal Cost** — `marginal_cost_usd`: the cumulative cost at this crossing minus the cumulative cost at the previous crossing in the same credit segment. It is `n/a` for the first crossing in each credit segment, and for a threshold crossed on the same tick as a lower one. After `cctally db rederive` it can be negative, when a crossing that replay corrected or added is priced at today's rate card next to frozen crossings that keep their recorded cost. A negative amount prints with its sign before the dollar sign, for example `-$71.207516`.
- **7d at crossing** — the **effective** weekly percentage at the crossing, `effectiveSevenDayPctAtCrossing`, formatted as an integer percent; `—` when it is null. It is not `sevenDayPctAtCrossing`. That field is the raw reading the crossing tick reported, and on a tick whose weekly axis was clamped or whose weekly value a credit has since retired, the raw reading is a number no reader ever saw. The column never falls back to it: when the effective value is unavailable the marker says so.

### A crossing above the block's frozen close

A crossing keeps the amount that was counted when the threshold was reached, and a closed block keeps the total it was closed with. Neither is adjusted to fit the other, so a crossing can be above its own block's total. Such a crossing carries `‡`, and two lines under the table name the block's total and what the two amounts are:

```
│ 13 │       13% │    $133.605845‡ │    $12.718764 │            14% │
└────┴───────────┴─────────────────┴───────────────┴────────────────┘

‡ = recorded above the block's frozen close, $133.419621
The milestone is the amount observed at the crossing; the close is the frozen total at its last observation.
```

- **The crossing** counts the usage that cctally had read at that moment. A request that was still running can later count under a later time, outside the total. `cctally db rederive` or a rebuild of `stats.db` can correct a crossing afterwards; the table then shows the corrected amount, and the line under it does not say so.
- **The close** of a block that an earlier cctally version closed counts usage up to the last usage reading recorded for it, which can be earlier than some of its crossings. A block that was closed at `$0.000000` has every crossing with a cost above its total. A block closed since then, apart from a few that were open during the upgrade, counts usage through the window's end, and the second line then ends `the close is the frozen total at the window's end.` When cctally does not know how far a total reaches, the line ends `the close is the block's frozen total.` [What a block's cost covers](five-hour-blocks.md#what-a-blocks-cost-covers) explains both.

The mark compares the two amounts as stored, before rounding, and needs a difference of more than `1e-9` USD, so two amounts that print alike can still differ. A block that has no final cost yet carries no mark. The mark explains recorded amounts; it changes none of them.

## Empty case

If the selected block recorded zero milestones (block stayed under 1%),
the header line prints followed by:

```
No milestones recorded — block did not cross 1%.
```

Exit 0.

## Examples

```bash
cctally five-hour-breakdown
cctally five-hour-breakdown --block-start 2026-04-30T19:30
cctally five-hour-breakdown --ago 1
cctally five-hour-breakdown --json
```

## JSON shape

```jsonc
{
  "schemaVersion": 1,
  "block": {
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
    "crossedSevenDayReset":     false
  },
  "milestones": [
    {
      "percentThreshold":       1,
      "capturedAt":             "2026-04-30T19:42:11Z",
      "blockCostUSD":           5.67,
      "marginalCostUSD":        null,
      "sevenDayPctAtCrossing":  4.0,
      "effectiveSevenDayPctAtCrossing": 4.0,
      "resetEventId":           0,
      "exceedsFrozenClose":     false
    }
  ],
  "credits": [],
  "frozenCloseExplanation":     null
}
```

`costBasis` says what `totalCost` counts: `openLastObservation` marks the cost as provisional, `windowEnd` as final and complete through the reset, and `lastObservation` as final but only up to the last reading. `status` reads `closed` for a block that is still waiting for its final cost, so check `costBasis` first. The values are the same as in [`five-hour-blocks`](five-hour-blocks.md#json-shape).

`exceedsFrozenClose` is `true` for a crossing that the table marks with `‡`: its recorded amount is more than `1e-9` USD above the closed block's `totalCost`, both compared as stored. `frozenCloseExplanation` is the sentence printed under the table, or `null` when no crossing is marked.

`sevenDayPctAtCrossing` is the raw stored reading and keeps its type and meaning.
`effectiveSevenDayPctAtCrossing` is the weekly percentage a reader actually saw,
and it is nullable: it is `null` when the snapshot row the milestone refers to is
gone, and when the weekly value that row carries is one an in-place weekly credit
retired. The two fields differ on exactly those ticks. The human table renders the
effective one, so a consumer that wants to match what the table prints should read
`effectiveSevenDayPctAtCrossing` and render `—` for a `null`.

`marginalCostUSD` carries the Marginal Cost column's value, sign included, rounded to 9 decimal places, and it is `null` where the table prints `n/a`.

## One condition, on a multi-account install only

Everything above about withholding a retired weekly percentage — the header's `7d%` range and the `7d at crossing` column alike — holds unconditionally when the machine has a single Claude account. With more than one it is conditional on open issue #837: `cctally record-credit` builds its whole credit plan from reads that name no account and resolves the account it stamps only afterwards, so a manual credit's floor can be recorded under an account other than the one whose value it retired. Both of this command's filters are correctly scoped to the account the value belongs to, because a credit under one account must not retire another account's observations, so when the floor lands under the wrong account the filter finds no credit for the right one and the retired value is still shown. `cctally account list` reports how many accounts a store holds.

## Credit divider rows

When the selected 5h block has in-place credit events, the per-percent
table interleaves `⚡ CREDIT  −Xpp @ HH:MM` divider rows between
pre-credit and post-credit milestones (merged stream ordered by
`captured_at_utc` for milestones and `effective_reset_at_utc` for the
divider). Post-credit thresholds may repeat pre-credit threshold numbers
— distinguished by the per-milestone `resetEventId` field in JSON
(sentinel `0` = pre-credit segment, positive integer = the
`five_hour_reset_events.id` of the post-credit segment).

JSON envelope gains a sibling `credits[]` array parallel to
`milestones[]`:

```jsonc
{
  "schemaVersion": 1,
  "block":        { /* same shape as five-hour-blocks */ },
  "milestones": [
    { "percentThreshold": 10, "resetEventId": 0, /* … */ },
    { "percentThreshold": 25, "resetEventId": 0, /* … */ },
    { "percentThreshold": 1,  "resetEventId": 5, /* … */ },
    { "percentThreshold": 5,  "resetEventId": 5, /* … */ }
  ],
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

The `credits` field is omitted (or empty `[]`) on uncredited blocks. The
breakdown's per-percent table renders the full merged stream regardless
of segment (a "read all segments" reader; see CLAUDE.md "5-hour windows"
gotcha for the three-bucket filter scope).

## Notes

- Forward-only / write-once. A block opened on a pre-schema DB shows
  milestones from the percent floor at first observation onward only —
  earlier crossings are not synthesized (matches `percent-breakdown`).
- Selector mismatch (`--block-start` doesn't resolve to any block) prints
  `cctally five-hour-breakdown: no block matches '…' (closest: <ts>)`
  and exits 2.

## See also

- [`five-hour-blocks`](five-hour-blocks.md) — list view of all blocks
- [`percent-breakdown`](percent-breakdown.md) — same lens, weekly axis
- [`record-usage`](record-usage.md) — writes the milestones rendered here
