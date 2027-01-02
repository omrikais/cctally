# `cctally antigravity percent-breakdown`

Per-percent cumulative and marginal Antigravity cost milestones for one quota
cycle. Its terminal output uses the same header, section label, boxed table,
columns, alignment, observation-gap disclosure, and number formatting as
[`cctally percent-breakdown`](percent-breakdown.md) and
[`cctally codex percent-breakdown`](codex-percent-breakdown.md).

> **Cost coverage:** Antigravity costs are dated API-equivalent list prices over
> locally retained Gemini calls (a lower bound), not subscription charges, and
> credit overages are not visible locally. See
> [Antigravity cost coverage](../antigravity-cost-coverage.md).

## Synopsis

```text
cctally antigravity percent-breakdown
    [--bucket {gemini-weekly,3p-weekly,gemini-5h,3p-5h}]
    [--reset-at ISO-8601]
    [--segment N|all]
    [--profile KEY_PREFIX]
    [--account REF]
    [--sync]
    [--config PATH]
    [--tz TZ]
    [--no-color]
    [--json]
```

## Where the percentages come from

Readings come from the same Antigravity quota store used by
[`cctally antigravity quota`](antigravity-quota.md):

- **Interactive `agy` CLI sessions** record quota via
  [`cctally setup --antigravity`](setup.md#antigravity-status-line---antigravity).
- **Antigravity App and IDE sessions** record quota via the opt-in global
  lifecycle hook
  [`cctally setup --antigravity-hooks`](setup.md#antigravity-appide-quota-hooks---antigravity-hooks),
  which spawns a detached, throttled (60 s) `agy --log-file /dev/null usage --json`
  and `agy --log-file /dev/null login --status` capture after turns. Both paths
  hash the same `agy` account email so CLI, App, and IDE readings merge into one
  quota cycle.
- **On-demand:** pass `--sync` to capture a fresh `agy usage --json` quota
  snapshot before rendering. Local Antigravity conversation stores are synced
  automatically on every run.

## Cycle selection

Without `--reset-at`, the command selects the active credible cycle for
`--bucket` (default `gemini-weekly`). `--reset-at` selects a retained cycle by
a member reset timestamp (or one within the 600 s anchor tolerance); date-only
input is rejected and naive timestamps are UTC. Zero or ambiguous matches exit
`2` with candidate selectors.

When Google gave quota back inside a weekly window, the command shows the last
segment. `--segment` selects another one; see
[Resets inside a window](#resets-inside-a-window).

## Cost and five-hour correlation

- **`5h at crossing`:** For weekly buckets (`gemini-weekly` / `3p-weekly`), the
  column reads the sibling five-hour bucket (`gemini-5h` / `3p-5h`) captured in
  the exact same frame.
- **Cost columns:** For Gemini buckets on a single-account install, cumulative
  and marginal costs sync local Antigravity conversation stores inline and sum
  priced local Gemini attempts over `[cycle nominal start, milestone capturedAt]`.
  When multiple integer percents cross in a single observation, thresholds after
  the first print `observation_gap` with an explanation above the table.
- **Cost withholding:** Cost is withheld (`n/a` and a typed
  `costWithheldReason` in JSON) for third-party buckets
  (`third_party_pricing_unverified`), when more than one real Antigravity
  account is recorded (`multiple_accounts_spend_unattributed`), or when
  migration `059_antigravity_accounting` is not applied
  (`accounting_unavailable`).

## Resets inside a window

When Google gives quota back before a window ends, the window is divided there into segments, numbered from 0. [Resets inside a window](antigravity-quota.md#resets-inside-a-window) says when cctally finds a reset and which limits apply. `cctally antigravity quota reset` adds one that was missed or takes back a wrong one.

**Weekly buckets.** The table shows the last segment, as Claude's does after a credit. Its header gives the segment's own times, and a line below the table names the other segments. `--segment N` shows one of them and `--segment all` shows each in its own table, oldest first. A segment without a crossing says `(post-credit segment, no milestones crossed yet)`.

**5-hour buckets.** The table shows the whole window, with a `⚡ CREDIT` row at each reset that gives the change in percentage points and the time of the first lower reading. A line above the table says that Google does not report when the quota was given back. `--segment` does not apply and exits `2`.

- **Cumulative Cost** of a weekly segment counts from its start. A 5-hour window keeps one total across its resets.
- **Marginal Cost** is `n/a` for the first percent after a reset, because the exact time of the reset is unknown.
- **`5h at crossing`** says `70% · retired reading` when a later 5-hour reset showed that this reading was an old value, as in [`percent-breakdown`](percent-breakdown.md). A line above the table gives the effective percentage.

## JSON contract

`--json` emits a `schemaVersion: 2` envelope with `source: "antigravity"`,
`identity`, `weekStartDate`, `weekEndDate`, `weekStartAt`, `weekEndAt`,
`costBasis`, `costWithheldReason`, `generatedAt`, and:

```text
segments: [{
  index,
  count,
  openedBy,
  startAt,
  endAt,
  peakPercent
}]
selectedSegment
milestones: [{
  percentThreshold,
  cumulativeCostUSD,
  marginalCostUSD,
  capturedAt,
  usedPercent,
  fiveHourPercentAtCrossing,
  fiveHourPercentRetired?,
  effectiveFiveHourPercentAtCrossing?,
  marginalCostWithheldCause?,
  segment?
}]
credits?: [{
  creditedAt,
  priorPercent,
  postPercent,
  deltaPp
}]
```

`openedBy` is `zero`, `partial`, `moved` or `null`. `selectedSegment` is the number of the segment shown, or `null` for `--segment all` and for a 5-hour bucket. `weekStartAt` and `weekEndAt` stay the bounds of the whole window.

`credits`, and `segment` on every milestone, are present only when a reset counts in the window. A milestone is identified by `(segment, percentThreshold)`. `creditedAt` is the time of the first lower reading. `fiveHourPercentRetired` (`true`) and `effectiveFiveHourPercentAtCrossing` (a number or `null`) are present only on a retired row.

Version 1 had no `segments` and no `selectedSegment`, listed the milestones of the whole window and counted their cost from the window's start.

## Exit codes

| Code | Meaning |
| --- | --- |
| 0 | Breakdown printed. |
| 2 | Usage error, bad `--reset-at` / `--account` / `--segment`, or zero/ambiguous cycle match. |
| 3 | `--sync` could not capture live quota via `agy usage --json`, or stored readings are still being checked for earlier resets. |

## See also

- [`percent-breakdown`](percent-breakdown.md) — Claude weekly equivalent
- [`codex percent-breakdown`](codex-percent-breakdown.md) — Codex native seven-day equivalent
- [`antigravity quota`](antigravity-quota.md) — lower-level quota views
- [`setup --antigravity-hooks`](setup.md#antigravity-appide-quota-hooks---antigravity-hooks) — App/IDE hook installation
