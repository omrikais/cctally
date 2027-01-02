# `codex-monthly`

Codex (OpenAI) usage grouped by calendar month. Drop-in replacement for
upstream [`ccusage-codex`](../../README.md#acknowledgments) `monthly`,
offline.

> Canonical form: [`cctally codex monthly`](codex.md) (this flat form remains as an alias).

## Config and sharing

`codex-monthly` retains its established calendar-month accounting semantics.
`--config PATH` reads an alternate config without writing it, and the standard
share flags (`--format`, `--theme`, `--reveal-projects`, `--no-branding`, `--output`, `--copy`, and
`--open`) create a visibly Codex-labelled artifact. The no-`--format` terminal,
JSON, and empty bytes remain the compatibility surface. Review every artifact
before sharing; details are in [share.md](share.md).

## Synopsis

```
cctally codex-monthly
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
| `-o, --order {asc,desc}` | Sort direction by month (default `asc`). |
| `--account REF` | Count only this account. Takes a label, an email, a full account key, a unique key prefix or `unattributed`. `--json` then adds `accountKey` and `accountLabel`. When the cache cannot be read, the report exits `3` instead of counting other accounts. |
| `--speed {auto,standard,fast}` | `auto` (default) uses each request’s recorded session tier. `standard` or `fast` applies one tier to the whole report. |
| `--json` | Output JSON matching `ccusage-codex monthly` format. |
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
cctally codex-monthly --since 20260101
cctally codex-monthly --breakdown
cctally codex-monthly --json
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

## Notes

Same dedup, token-semantics, and unknown-model behavior as
[`codex-daily`](codex-daily.md#notes--diverges-from-upstream-ccusage-codex-on-duplicate-events) —
read that page for the details. The `--debug` report shape is also
shared — see
[Pricing debug report](codex-daily.md#pricing-debug-report---debug).

## See also

- [`codex-daily`](codex-daily.md), [`codex-weekly`](codex-weekly.md), [`codex-session`](codex-session.md)
