# `report`

Trend table of dollars per 1% weekly usage. The headline command of this
project.

> **Claude cost coverage:** Claude dollar and token totals are
> [transcript-derived lower bounds](../claude-cost-coverage.md), not exact
> `/usage` billing totals. Codex accounting is unaffected.

## Provider-aware report routing

`cctally report` and `cctally report --source claude` preserve the existing
Claude subscription-week trend. The flat command also accepts `--source
{claude,codex,antigravity,all}` (default `claude`). `cctally claude report`,
`cctally codex report` and `cctally antigravity report` fix the provider; they do
not accept `--source` and leave out the options that their provider cannot use
(see [Provider commands](../cli-contract.md#provider-commands)).

Codex report is quota-window-native, not a calendar or Claude subscription
week report. It emits one source/root/logical-limit series, using each selected
native reset block's `[reset - window, min(as-of, reset))` accounting interval.
The `--weeks N` value selects the newest N S2 reset blocks within every logical
limit series, including the current block. Cost per percent is null/unavailable
when the selected percent or quota/cost evidence is insufficient; it is never
fabricated as zero.

`--source all` keeps Claude subscription-week rows and every Codex logical-limit
series in separate source sections. It has **no** `combined` trend, average,
USD, token total, used percent, reset, or dollars-per-percent field: one Codex
accounting interval can overlap multiple logical limits, so adding per-limit
series would double count physical usage. That refusal is specifically about
**overlapping logical-limit series**, not about combining providers as such:
the dashboard does publish a combined USD figure over one shared absolute range
for its cross-provider rankings, which carry no per-limit series to overlap. `--speed` applies to Codex/all;
`--week-start-name`, `--mode`, `--offline`, and `--project` are Claude-only
options (they affect only the Claude leg of `all`); `--detail` remains
source-native in both sections.

The fixed `cctally codex report` parser accepts only its native surface: it
does not expose the Claude-only `--week-start-name`, `--mode`, `--offline`, or
`--project` flags. Its `--sync-current` syncs Codex accounting and reconciles
native quota state; it does not invoke `sync-week`.

Direct Codex JSON uses `schemaVersion, source, status, data, warnings`; the
quota-series section can be `ok`, `empty`, or `unavailable`. An all-source JSON
envelope still orders `sources` as Claude then Codex but deliberately omits
`combined`.

`empty` means that no Codex quota is stored. `unavailable` means that it cannot be shown now. Usually a later run shows it:

- Another process is using the cache or reading the Codex history for the first time.
- The cache cannot be opened or upgraded. The report upgrades the cache itself after an update; a large cache from an old version can take several runs.
- The quota is withheld while its history is restored, after an update or after the cache was rebuilt. The warning says so, and the report starts the restoration in the background.

When the cache could not be opened or synced, stderr says why.

### Antigravity

`cctally antigravity report`, or `report --source antigravity`, lists one row per profile, account, pool, window and quota cycle recorded from the `agy` status line (see [`antigravity quota`](antigravity-quota.md)): the cycle's nominal start, the latest used percent and when it was read, and its state and freshness. `--weeks N` keeps the newest N cycles of each bucket.

When Google gave quota back inside a cycle, the row keeps the whole cycle with its current percent, and a line follows for each segment with its times and its last percent. `--json` has the same in `segments`. See [Resets inside a window](antigravity-quota.md#resets-inside-a-window). While stored readings are still being checked for earlier resets, one row says so instead.

`$ / 1%` is always `—` for Antigravity, with the reasons that apply:

- `spend not attributed to an account` — Antigravity spend carries no account evidence, so it cannot be divided by one account's quota (always);
- `credit overage unknown` — spend beyond the plan's quota may be billed as credits that cctally cannot see (always);
- `third-party pricing unverified` — for the Third-party pool;
- `quota unavailable` — no usable reading for the window.

The spend is shown once, at its real scope, under the rows: `All Antigravity spend (App, CLI and IDE; not attributed to an account)` with its coverage, over the interval from the earliest cycle shown to now. It is never repeated per row and never used as a numerator. With no cycle it reads `spend context unavailable (no quota cycle)`. A machine without the status-line registration, or with only the App or IDE, gets one row stating that.

`--detail` and `--sync-current` are refused with `--source antigravity` (`--detail and --sync-current do not apply to --source antigravity.`, exit 2), and `cctally antigravity report` does not offer them. `--account` takes an Antigravity account reference, and is refused with `--source all`. Under `--source all` an Antigravity section follows Claude and Codex only when Antigravity quota or stores exist, so the output of a machine without Antigravity is unchanged. Default shares replace profile and account keys with `profile 1`, `account 1`.

Times are in `--tz`, else in `display.tz` when the configuration sets it, else in UTC. UTC ends in `Z`, and any other zone prints its offset, such as `2026-12-08T04:00:00+09:00`. A shared report states the same zone. Without `--tz` and without a configured zone, the date in the coverage line is in the computer's zone.

JSON uses `schemaVersion, source, status, data, warnings`; `data` carries `asOf`, `weeks`, `freshnessSource` (`status-line`), `installationState`, `rows` (each with `dollarPerPercent: null` and `dollarPerPercentReasons`), `spendContext` and `reasonText`.

As of v1.12.0, historical `weekly_cost_snapshots` rows are recomputed
under the corrected dedup logic (per stats migration
`008_recompute_weekly_cost_snapshots_dedup_fix`). `report` and `weekly`
agree on historical cost for rows with `mode='auto' AND project IS NULL`.
Rows with `mode='display'` (user-supplied costs) and per-project scoped
snapshots are left untouched. Very old rows without `range_start_iso` /
`range_end_iso` populated are skipped — their pre-fix value persists; if
you need them corrected, delete the row and re-run `sync-week`.

## Synopsis

```
cctally report
    [--weeks N] [--sync-current]
    [--week-start-name {monday,…,sunday}]
    [--mode {auto,calculate,display}]
    [--offline] [--project PROJECT]
    [--source {claude,codex,antigravity,all}] [--speed {auto,standard,fast}]
    [--json] [--detail]

cctally codex report
    [--weeks N] [--sync-current]
    [--speed {auto,standard,fast}]
    [--json] [--detail]

cctally antigravity report
    [--weeks N] [--account REF]
    [--tz TZ] [--json]
```

## Purpose

For Claude, each recent subscription week joins the latest usage % snapshot with
the latest cost snapshot, divide cost by percent, and render a trend.

**`$ / 1%` is dollars over METER POINTS, and that has a consequence worth stating plainly (#661 S2 §11).** When the provider charges more points for the same tokens, the denominator grows while the numerator does not, so the metric FALLS — and a falling `$ / 1%` reads as improved efficiency. It is the same number a genuinely cheaper week produces. The metric also cannot separate a metering-rate change from a shift in your model mix or your cache ratio, because all three move the same ratio in the same direction.

So `$ / 1%` is a trend line, not a detector. [`cctally quota`](quota.md) is the detector: it fits the weighted units behind one meter point, records a confirmed rate transition with its effective instant, and states the evidence for both. `$ / 1%` itself stays exactly as it is — it answers a different and still useful question, which is what a week of work cost against the quota it consumed.

## Options

| Flag | Description |
| --- | --- |
| `--weeks N` | Claude: recent subscription weeks; Codex: recent native quota windows (default `8`). |
| `--sync-current` | Claude: run `sync-week` first. Codex: sync Codex accounting and reconcile native quota state first. |
| `--week-start-name` | Claude-only: week-start day used if report falls back to date-only logic. Not accepted by fixed Codex. |
| `--mode {auto,calculate,display}` | Claude-only mode passed to `sync-week`; not accepted by fixed Codex. |
| `--offline` | Claude-only forwarding to `sync-week`; not accepted by fixed Codex. |
| `--project PROJECT` | Claude-only forwarding to `sync-week`; not accepted by fixed Codex. |
| `--source {claude,codex,antigravity,all}` | Analytics provider; default `claude`. `antigravity` is described under [Antigravity](#antigravity). The three grouped forms fix the source and omit this flag. |
| `--speed {auto,standard,fast}` | Codex pricing tier; default `auto`. Applies to the Codex leg of a Codex or all-source request; non-`auto` is rejected for Claude-only. `cctally claude report` and `cctally antigravity report` do not offer it. |
| `--tz TZ` | Display timezone for this call (`local`, `utc`, or IANA, e.g. `America/New_York`). Overrides config `display.tz`. See [Display timezone](config.md#how-displaytz-interacts-with-subcommands) for the full contract (parsing scope, JSON UTC invariant). |
| `--no-color` | Print without ANSI color. Wins over `FORCE_COLOR`. |
| `--json` | Machine-readable JSON output. |
| `--detail` | Include per-percent cost milestones for the current week. |

## Examples

```bash
cctally report
cctally report --sync-current
cctally report --weeks 12 --json
cctally report --sync-current --detail
cctally codex report --weeks 4 --detail
cctally antigravity report --weeks 4
cctally report --source all --weeks 4 --json
```

The `cctally-dollar-per-percent` wrapper exists for the muscle-memory
shortcut — it's exactly `report --sync-current "$@"`.

## Notes

- Joining uses `WeekRef`: prefers exact `week_start_at` (ISO timestamp),
  falls back to `week_start_date` (date-only) for older snapshots that
  predate the hour-accurate column.
- `$/1%` is meaningful only when both usage % and cost are non-zero. Weeks
  with one but not the other render as `—` for the joined column.
- For Claude, `--detail` adds the `percent-breakdown` view for the *current*
  week only; for an older week, call `percent-breakdown --week-start <date>`
  directly. Codex `--detail` emits native quota-window attribution detail.
- `--detail` states an observation gap the same way `percent-breakdown` does:
  a run of thresholds recorded from one observation is named above the table,
  and those rows print `observation_gap` in the `Marginal Cost` column. See
  [`percent-breakdown`](percent-breakdown.md#a-back-filled-run-says-so).
- `--detail` also marks an unusually cheap percent when Claude sessions without a transcript were active at the time, with the same line and the same JSON keys as `percent-breakdown`. It is a hint: some of those sessions leave no sign, a session that was never prompted can be counted, and their cost and account are unknown. See [`percent-breakdown`](percent-breakdown.md#sessions-without-a-transcript). With `--source all` only the JSON carries it, and a shared report (`--format`) does not.
- **`--source all` renders the same Claude report as `report` on its own.**
  It previously reduced the Claude section to the literal `Data available.` —
  no current-week table, no trend table, no `$ / 1%` column — because the
  all-source path read a compatible-totals object the report payload does not
  have. Both paths now call one renderer, so they cannot diverge. The two
  sections stay separate and are still never summed, for the reason given
  under [Provider-aware report routing](#provider-aware-report-routing).
- **A week shorter than seven days is marked `~` in the `#` column.** An early
  reset ends a cycle before its scheduled boundary, and a `$ / 1%` computed
  over five days is not directly comparable with one computed over seven. A
  row is marked when its span falls short of seven days by more than an hour;
  the hour of tolerance absorbs the boundary normalisation applied to reset
  jitter, so an ordinary week is never marked. A legend line explaining the
  marker renders only when at least one row carries it, so a table of full
  weeks is unchanged. A row that does not carry both exact bounds is not
  marked, because its span is unknown. Weeks with no data at all stay omitted,
  as before.

## See also

- [`sync-week`](sync-week.md) — produces the Claude cost half of the join
- [`record-usage`](record-usage.md) — produces the usage half of the join
- [`percent-breakdown`](percent-breakdown.md) — same milestones `--detail` shows
- [`cctally-dollar-per-percent`](../../bin/cctally-dollar-per-percent) — wrapper


## Shareable output

`cctally report` accepts `--format {md,html,svg}` and related flags for shareable artifacts. See [share.md](share.md) for the full flag reference.
