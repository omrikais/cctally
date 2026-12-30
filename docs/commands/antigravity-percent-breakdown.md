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
    [--profile KEY_PREFIX]
    [--account REF]
    [--sync]
    [--config PATH]
    [--tz TZ]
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
- **On-demand:** pass `--sync` to capture a fresh `agy usage --json` snapshot
  and sync local Antigravity conversation stores before rendering.

## Cycle selection

Without `--reset-at`, the command selects the active credible cycle for
`--bucket` (default `gemini-weekly`). `--reset-at` selects a retained cycle by
a member reset timestamp (or one within the 600 s anchor tolerance); date-only
input is rejected and naive timestamps are UTC. Zero or ambiguous matches exit
`2` with candidate selectors.

## Cost and five-hour correlation

- **`5h at crossing`:** For weekly buckets (`gemini-weekly` / `3p-weekly`), the
  column reads the sibling five-hour bucket (`gemini-5h` / `3p-5h`) captured in
  the exact same frame.
- **Cost columns:** For Gemini buckets on a single-account install, cumulative
  and marginal costs sum priced local Gemini attempts in `cache.db` over
  `[cycle nominal start, milestone capturedAt]`. When multiple integer percents
  cross in a single observation, thresholds after the first print
  `observation_gap` with an explanation above the table.
- **Cost withholding:** Cost is withheld (`n/a` and a typed
  `costWithheldReason` in JSON) for third-party buckets
  (`third_party_pricing_unverified`), when more than one real Antigravity
  account is recorded (`multiple_accounts_spend_unattributed`), or when
  migration `059_antigravity_accounting` is not applied
  (`accounting_unavailable`).

## Credits inside a window

When Google gives quota back inside the window, the same percent can be reached again. The table then has a `⚡ CREDIT` row between the two climbs, with the change in percentage points and the time of the first lower reading. The row has no `#`, and a line above the table says that Google does not report when the credit was given. [Credits inside a window](antigravity-quota.md#credits-inside-a-window) has the rule and its limits.

- **Cumulative Cost** keeps one total from the start of the window, across every credit.
- **Marginal Cost** is `n/a` for the first percent after a credit, because the time of the credit is unknown. Later ones are measured from the previous percent after the same credit.

## JSON contract

`--json` emits a `schemaVersion: 1` envelope with `source: "antigravity"`,
`identity`, `weekStartDate`, `weekEndDate`, `weekStartAt`, `weekEndAt`,
`costBasis`, `costWithheldReason`, `generatedAt`, and:

```text
milestones: [{
  percentThreshold,
  cumulativeCostUSD,
  marginalCostUSD,
  capturedAt,
  usedPercent,
  fiveHourPercentAtCrossing,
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

`credits`, and `segment` on every milestone, are present only when the cycle has a credit. `segment` is 0 before the first credit, 1 after it, and so on. A `percentThreshold` can appear once in each segment, so a milestone is identified by `(segment, percentThreshold)`. `creditedAt` is the time of the first lower reading.

## Exit codes

| Code | Meaning |
| --- | --- |
| 0 | Breakdown printed. |
| 2 | Usage error, bad `--reset-at` / `--account`, or zero/ambiguous cycle match. |
| 3 | `--sync` could not capture live quota via `agy usage --json`. |

## See also

- [`percent-breakdown`](percent-breakdown.md) — Claude weekly equivalent
- [`codex percent-breakdown`](codex-percent-breakdown.md) — Codex native seven-day equivalent
- [`antigravity quota`](antigravity-quota.md) — lower-level quota views
- [`setup --antigravity-hooks`](setup.md#antigravity-appide-quota-hooks---antigravity-hooks) — App/IDE hook installation
