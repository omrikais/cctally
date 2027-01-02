# `codex-session`

Codex (OpenAI) usage grouped by session. Drop-in replacement for
`ccusage-codex session`, offline.

> Canonical form: [`cctally codex session`](codex.md) (this flat form remains as an alias).

## Config and sharing

`codex-session` keeps its established session accounting and inclusive
Codex-token semantics. `--config PATH` is a read-only alternate configuration
path. The common share flags (`--format`, `--theme`, `--reveal-projects`, `--no-branding`,
`--output`, `--copy`, `--open`) produce a visibly Codex-labelled artifact;
without `--format`, terminal, JSON, and empty output are unchanged. Review
share output before it leaves the machine; see [share.md](share.md).

## Synopsis

```
cctally codex-session
    [-s YYYY-MM-DD] [-u YYYY-MM-DD]
    [-b] [-i ID] [-o {asc,desc}] [--account REF] [--top-n N]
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
| `-s, --since YYYY-MM-DD` | Filter from date (inclusive). |
| `-u, --until YYYY-MM-DD` | Filter until date (inclusive). |
| `-b, --breakdown` | Show a row per model under each session. Only in the terminal table. |
| `-i, --id ID` | Show only this session: its UUID or the `sessionId` of `--json`, in full. An id without a match gives an empty report and exit `0`. |
| `--top-n N` | With `--format`: keep the N sessions that cost most. Totals cover the rows shown. |
| `-o, --order {asc,desc}` | Sort direction by last activity (default `asc` — earliest first). |
| `--account REF` | Count only this account. Takes a label, an email, a full account key, a unique key prefix or `unattributed`. `--json` then adds `accountKey` and `accountLabel`. When the cache cannot be read, the report exits `3` instead of counting other accounts. |
| `--speed {auto,standard,fast}` | `auto` (default) uses each request’s recorded session tier. `standard` or `fast` applies one tier to the whole report. |
| `--json` | Output JSON matching `ccusage-codex session` format. |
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
cctally codex-session
cctally codex-session --since 20260401
cctally codex-session --breakdown
cctally codex-session --id 01a2b3c4-0000-7000-8000-000000000000 --json
cctally codex-session --format md --top-n 5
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

- Sort defaults to **ascending** (earliest first) — matches upstream
  `ccusage-codex session` and pairs well with terminal scrollback.
- Each row corresponds to one Codex session file at `~/.codex/sessions/...`; a thread archived into `~/.codex/archived_sessions/` keeps its row and its original `sessions/` path. Codex doesn't have a Claude-style `--resume`-across-files concept, so no merging happens here.
- **Cross-root collisions** (multi-root `$CODEX_HOME`): two distinct session
  files sharing the same relative path under different roots stay separate
  rows (counts are never merged). Since `sessionId` is the upstream-compatible
  relative path, both rows would otherwise carry the same label — so cctally
  disambiguates *only* the colliding rows: `--json` adds a `codexRoot` field
  (the matched root) alongside the unchanged `sessionId`, and the table appends
  a short root segment to the Session column (e.g. `…1a2b… (rootA)`).
  Single-root output is unchanged.
- Same dedup, token-semantics, and unknown-model behavior as
  [`codex-daily`](codex-daily.md#notes--diverges-from-upstream-ccusage-codex-on-duplicate-events).
- `--debug` emits the same "Codex Pricing Debug Report" shape — see
  [Pricing debug report](codex-daily.md#pricing-debug-report---debug).

## See also

- [`session`](session.md) — Claude equivalent (does merge resumed sessions)
- [`codex-daily`](codex-daily.md), [`codex-monthly`](codex-monthly.md), [`codex-weekly`](codex-weekly.md)
