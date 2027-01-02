# `codex-daily`

Codex (OpenAI) usage grouped by date. Drop-in replacement for
upstream [`ccusage-codex`](../../README.md#acknowledgments) `daily`,
offline.

> Canonical form: [`cctally codex daily`](codex.md) (this flat form remains as an alias).

## Config and sharing

`codex-daily` keeps its established daily accounting output and accepts
`--config PATH` as a read-only per-invocation config path. It also accepts the
shared `--format {md,html,svg}`, `--theme`, `--reveal-projects`, `--no-branding`, `--output`,
`--copy`, and `--open` flags. Without `--format`, legacy terminal, JSON, and
empty output remain unchanged. A Codex share artifact visibly identifies Codex
and still requires a privacy review before distribution; see [share.md](share.md).

## Synopsis

```
cctally codex-daily
    [-s YYYY-MM-DD] [-u YYYY-MM-DD]
    [-b] [-o {asc,desc}] [--account REF]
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
| `-s, --since YYYY-MM-DD` | Filter from date (inclusive; `YYYY-MM-DD` or `YYYYMMDD`). |
| `-u, --until YYYY-MM-DD` | Filter until date (inclusive). |
| `-b, --breakdown` | Show per-model cost breakdown sub-rows. |
| `-o, --order {asc,desc}` | Sort direction (default `asc`). |
| `--account REF` | Count only this account. Takes a label, an email, a full account key, a unique key prefix or `unattributed`. `--json` then adds `accountKey` and `accountLabel`. When the cache cannot be read, the report exits `3` instead of counting other accounts. |
| `--speed {auto,standard,fast}` | `auto` (default) uses each request’s recorded session tier. `standard` or `fast` applies one tier to the whole report. |
| `--json` | Output JSON matching `ccusage-codex daily` format. |
| `-z, --timezone TZ` | IANA timezone for date bucketing and Date / Last Activity cells. |
| `-l, --locale LOCALE` | No-op; accepted for drop-in compat. |
| `--compact` | Force compact table layout regardless of terminal width. |
| `--no-color`, `--noColor` | Print without ANSI color. Wins over `FORCE_COLOR`. `--noColor` is the ccusage spelling. |
| `--color` | Accepted for drop-in compatibility; has no effect. |
| `-O, --offline / --no-offline` | No-op; accepted for drop-in compat (always offline). |
| `-d, --debug` | Emit a stderr "Codex Pricing Debug Report" (totals + the N highest computed-cost sample entries). See [Pricing debug report](#pricing-debug-report---debug). |
| `--debug-samples N` | Cap on top-entry sample rows in the `--debug` report (default 5; `N=0` suppresses the sample block; negatives rejected at parse time). |

## Examples

```bash
cctally codex-daily --since 20260401
cctally codex-daily --since 20260401 --breakdown
cctally codex-daily --since 20260401 --json
cctally codex-daily --order desc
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

## Notes — diverges from upstream `ccusage-codex` on duplicate events

**Older Codex rollouts re-emit `event_msg.token_count` with the same
`last_token_usage` after UI/turn_context updates.** Upstream
`ccusage-codex` sums every emission (~2× overcount on affected
sessions). This codebase dedups by tracking
`info.total_token_usage.total_tokens` and only yielding when the
cumulative strictly advances. Result: ~50% lower numbers than upstream
on historical data, but matches the Codex CLI's own authoritative
counter. Fresh sessions don't re-emit, so new data matches upstream
byte-exactly. **Don't "fix" this back to upstream parity.**

**Which tool is right? cctally.** Its totals reconstruct the Codex CLI's own
cumulative `total_token_usage.total_tokens` ledger to the token; `ccusage-codex`
over-reports by counting each re-emitted event again (up to ~2× on the oldest
sessions). The divergence is largest on old history and shrinks toward parity on
recent sessions as the re-emission was fixed in newer Codex releases — so a
per-month comparison trends from ~0.5× upstream on old months to ~1.0× on recent
ones. You can confirm it yourself: for any session, cctally's contribution
equals the final `total_token_usage.total_tokens` in that rollout's JSONL. A
regression test (the `codex_dedup_eq_codex_ground_truth` reconcile invariant)
locks cctally's totals to that ledger so the dedup can't silently regress.

### Token semantics (LiteLLM convention)

In Codex JSONL `last_token_usage`:

- `input_tokens` includes `cached_input_tokens`
- `output_tokens` includes `reasoning_output_tokens`

Cost formula:

```
(input - cached) * input_rate
+ cached * cache_read_rate
+ output * output_rate
```

Reasoning is **not** added separately.

### Table vs JSON divergence

Mirrors upstream: JSON `inputTokens` is inclusive of cached; the
rendered table's Input column shows non-cached (`input - cached`).

### Unknown models

`gpt-6.1-sol` uses its own [OpenAI Standard rate card](https://developers.openai.com/api/docs/models/gpt-6.1-sol): $2 input, $0.10 cached input and $10 output per million tokens. Prompts above 272,000 cache-inclusive input tokens use $4 / $0.20 / $15 for the full request; `--speed fast` doubles the applicable rates. `gpt-6-sol` retains its separate $0.20 cached-input rate.

`gpt-6.1-terra` costs $1 / $0.05 / $5 per million input / cached input / output tokens, or $2 / $0.10 / $7.50 above 272,000 cache-inclusive input tokens. `gpt-6-rosalind` and `gpt-6-astra-law` each cost $10 / $1 / $50, or $20 / $2 / $75 above that threshold. `gpt-5.5-cyber-preview` prices through the `gpt-5.5-cyber` card.

`gpt-6.2-astra`, `gpt-6.2-sol`, `gpt-6.2-astra-law` and `gpt-6-cyber` use their own rate cards from OpenAI's model and [pricing](https://developers.openai.com/api/docs/pricing) pages: $8 / $0.40 / $40, $2 / $0.10 / $10, $8 / $0.40 / $40 and $20 / $2 / $100 per million input / cached input / output tokens. Above 272,000 cache-inclusive input tokens they use $16 / $0.80 / $60, $4 / $0.20 / $15, $16 / $0.80 / $60 and $40 / $4 / $150 for the full request. `--speed fast` doubles the applicable rates; OpenAI publishes that 2x Fast rate for GPT-6.2 Astra and Sol; cctally applies the same 2x to Astra for Law and Cyber only for compatibility, since OpenAI publishes no Fast tier for them. Ultrafast, background-window and Batch rates are not priced.

`gpt-6.3-astra` uses its own rate card from OpenAI's [model](https://developers.openai.com/api/docs/models/gpt-6.3-astra) and [pricing](https://developers.openai.com/api/docs/pricing) pages, the same as `gpt-6.2-astra`'s: $8 / $0.40 / $40 per million input / cached input / output tokens, and $16 / $0.80 / $60 for the full request above 272,000 cache-inclusive input tokens. `--speed fast` doubles the applicable rates, as OpenAI publishes. Audio input is billed at the text input rate, and Codex rollouts do not separate it.

The following [specialized Standard rates](https://developers.openai.com/api/docs/pricing) are in dollars per million input / cached input / output tokens. A prompt above 272,000 tokens uses the long rates for the entire request.

| Model | Standard | Long |
| --- | --- | --- |
| `gpt-6.2-cyber` | 40 / 2 / 200 | 80 / 4 / 300 |
| `gpt-6.3-astra-law`, `gpt-6.3-astra-healthcare`, `gpt-6.2-astra-healthcare` | 8 / 0.40 / 40 | 16 / 0.80 / 60 |
| `gpt-6.2-sol-healthcare`, `gpt-6.1-sol-healthcare` | 2 / 0.10 / 10 | 4 / 0.20 / 15 |
| `gpt-6-astra-healthcare` | 10 / 1 / 50 | 20 / 2 / 75 |
| `gpt-6.1-terra-healthcare` | 1 / 0.05 / 5 | 2 / 0.10 / 7.50 |
| `gpt-6-luna-healthcare` | 0.10 / 0.01 / 0.50 | 0.20 / 0.02 / 0.75 |

OpenAI lists Fast at twice the applicable Healthcare rate. For Cyber, Law and Rosalind, forcing `--speed fast` applies the same multiplier for compatibility. OpenAI lists only Standard rates for these models. Reports recalculate earlier requests at the current embedded rates, including promotional rates.

Unknown Codex model names fall back to
`CODEX_LEGACY_FALLBACK_MODEL = "gpt-5"` pricing with `isFallback: true`
in JSON output. One stderr warning per unknown name per process.

### Pricing debug report (`--debug`)

`-d/--debug` writes a **Codex Pricing Debug Report** to stderr (stdout
keeps the normal table/JSON). Unlike the Claude-side `--debug` report,
Codex JSONL records no `costUSD`, so there is nothing to diff against —
the report instead lists the **N highest computed-cost entries**:

```
=== Codex Pricing Debug Report ===
Command: cctally codex-daily
Total entries processed: 1,234
Models seen: gpt-5-codex (1,200), gpt-5 (34)
Total computed cost: $12.345678

=== Sample Top Entries (first 5) ===
File: rollout-abc.jsonl
Timestamp: 2026-05-01T10:00:00+00:00
Model: gpt-5-codex
Recorded cost: (none)
Calculated cost: $0.842310
Tokens: {"input_tokens": 700, ...}
---
```

`--debug-samples N` caps the sample block (default 5; `N=0` prints only
the totals header). Models priced via the `gpt-5` fallback are tagged
`(fallback→gpt-5)` in both "Models seen" and the per-sample `Model:`
line.

## Environment

### `$CODEX_HOME`

Codex commands read session JSONL from `$CODEX_HOME` — a single directory or a **comma-separated** list (default `~/.codex`). Each entry with a `sessions/` or `archived_sessions/` subdirectory is treated as a Codex home (sessions under `<entry>/sessions`, archived threads under `<entry>/archived_sessions`); an entry with neither is read directly as a JSONL directory. Archived threads count like any other session. `--speed auto` keeps each session’s pricing independent across all roots.

## See also

- [`codex-monthly`](codex-monthly.md), [`codex-weekly`](codex-weekly.md), [`codex-session`](codex-session.md)
- [Architecture · Codex token semantics](../architecture.md#codex-token-semantics)
