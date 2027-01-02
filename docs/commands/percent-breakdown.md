# `percent-breakdown`

Per-percent cumulative and marginal cost milestones for a single week.

> **Cost coverage:** Stored Claude milestone costs are
> [transcript-derived lower bounds](../claude-cost-coverage.md), not exact
> `/usage` billing totals.

> Also [`cctally claude percent-breakdown`](claude.md): the same command under the provider group.

## Synopsis

```
cctally percent-breakdown
    [--week-start YYYY-MM-DD]
    [--week-start-name {monday,…,sunday}]
    [--tz TZ] [--no-color] [--json]
```

## Purpose

When `record-usage` sees a snapshot crossing an integer percent threshold,
it writes a row to `percent_milestones`. This command renders those rows
for a chosen week so you can see exactly when each percent was reached and
what it cost incrementally.

## Options

| Flag | Description |
| --- | --- |
| `--week-start YYYY-MM-DD` | Week start date. Defaults to the current week. |
| `--week-start-name` | Week-start day used when no explicit date or usage data is available. |
| `--tz TZ` | Display timezone for this call (`local`, `utc`, or IANA, e.g. `America/New_York`). Overrides config `display.tz`. See [Display timezone](config.md#how-displaytz-interacts-with-subcommands) for the full contract (parsing scope, JSON UTC invariant). |
| `--no-color` | Print without ANSI color. Wins over `FORCE_COLOR`. |
| `--json` | Machine-readable JSON output. |

## Examples

```bash
cctally percent-breakdown
cctally percent-breakdown --week-start 2026-03-20
cctally percent-breakdown --json
```

## Notes

- Output includes the 5-hour percent at the moment of each crossing
  (added by A1 — the `five_hour_percent_at_crossing` column on
  `percent_milestones`). Useful for correlating big cost jumps with
  short-window usage spikes.
- Only milestones recorded by `record-usage` show up — if your status
  line wasn't running for part of the week, you'll see gaps, and they
  cannot be retroactively reconstructed.
- `report --detail` renders the same milestones for the *current* week in its
  own table, with a narrower column set and no 5-hour column. Both tables
  disclose an observation gap the same way.
- **After an in-place weekly credit, this view has a gap it cannot fill
  (issue #213).** A partial credit lowers the reported weekly percentage
  without re-anchoring the week, and `percent_milestones` is forward-only: no
  new row is recorded until usage climbs back above the pre-credit peak. So
  every percent between the post-credit level and that peak is missing here,
  and so is the spend attributed to it. The rows that are present are correct;
  the ones that are absent were never recorded, and no command reconstructs
  them. Anything built on these rows — the alert next step that offers
  `percent-breakdown`, `report --detail`, and the dashboard's per-percent
  view — inherits the same gap. `cctally record-credit` documents the credit
  model itself.

## A back-filled run says so

When observation stops for long enough that the next reading crosses several
integer percents at once, one snapshot records all of them. The whole
accumulated cost lands on the first threshold of the run and every threshold
after it has no separable marginal cost of its own — those crossings were
never observed apart from each other.

The run is named once above the table, giving its threshold range, the instant
of the single observation that recorded it, and how long it had been since the
previous crossing:

```
Observation gap: 19%-35% were all recorded from one observation at 2026-09-04 04:03 UTC, 17.4 hours after the previous crossing. Their marginal costs are not separable (observation_gap).
```

Inside the table those rows print `observation_gap` in the `Marginal Cost`
column instead of a bare `n/a`, which read as "this crossing cost nothing
measurable". The run's first row keeps its real marginal cost, and a week with
several runs gets one line per run.

A bare `n/a` still appears, and still means what it always did: a threshold
whose marginal cost is unknown because no earlier milestone exists to subtract
from. That is the ordinary shape of the first crossing of a week or of a
post-credit cycle.

In `--json`, `marginalCostUSD` stays a number or `null` exactly as before, and
a classified row gains a sibling `marginalCostWithheldCause` whose value is
`observation_gap`. The key is present only on a classified row, `schemaVersion`
is unchanged, and a consumer that ignores unknown keys needs no change. The
JSON does not expose the snapshot identity, so a consumer reconstructs a run
from consecutive rows that share `capturedAt` and carry the cause.

## A retired 5-hour reading says so

A milestone keeps the 5-hour percentage of the reading that crossed it. When Anthropic lowers the 5-hour meter inside a window, cctally records a 5-hour credit and retires the readings that still carried the old level. A crossing recorded from one of those readings keeps its number, and the `5h at crossing` cell says `70% · retired reading` (`70% - retired reading` when the output is not Unicode). Retired means that the later credit named that exact reading; it does not mean that the number was certainly wrong when it was read.

Lines above the table name the affected rows by their `#` number, and give the effective 5-hour percentage where one is proven:

```
Retired 5h reading: a later 5h credit retired the reading recorded in rows 3 and 4.
Effective 5h reading: 20% in row 3.
```

The effective percentage is known only when the crossing was recorded from the same reading that first showed the lower level. Other retired crossings show no effective value, because the level at that moment is not known. A crossing with no 5-hour reading still shows `n/a`.

In `--json`, `fiveHourPercentAtCrossing` is unchanged, and a retired row gains `fiveHourPercentRetired` (`true`) and `effectiveFiveHourPercentAtCrossing` (a number or `null`). Both keys are present only on a retired row, and `schemaVersion` is unchanged.

## Sessions without a transcript

Claude Code can use quota without writing a transcript, for example with `claude -p --no-session-persistence`, or in a sandbox that cannot write to `~/.claude/projects`. cctally reads cost from transcripts, so it cannot see what such a session cost, and the percent looks cheap. When a percent cost unusually little and such sessions were active at the time, a line above the table says so:

```
Low cost at 81%: $44.02, against a median of $57.27 per 1% this week. 10 Claude Code sessions that left no transcript seem to have been active before this crossing. If they used this quota, their cost is missing here. 4 of them seem to have continued after it, so the next percent can be low too.
```

cctally finds these sessions by a folder that Claude Code leaves in `session-env/` for some of them. The line is a hint and no proof:

- A run that only prints text and has no hooks leaves no folder. A session that you resume with `--no-session-persistence` leaves only the folder of the session that it resumed. cctally cannot see those at all.
- A session that you opened and never prompted, or one that failed, leaves the same folder and can be counted. A session in which you typed only slash commands is not counted.
- A session whose transcript you deleted is not counted, because cctally keeps its cost. When `cctally cache-sync --prune-orphans` has removed it, cctally no longer knows the session and counts it, although the costs in this table were recorded earlier and can still include it.
- The folder does not say which account was used or what the session cost. cctally does not estimate the cost, and no figure changes.
- The time comes from the folder. If you copied the folder without its original times, the time is wrong.

A percent counts as unusually cheap when it is under 85% of the median of the other percents of its cycle and also far outside their usual spread. At least five other percents are needed. The first percent of a cycle is never marked, and neither are percents that were recorded from one observation. When a table shows a percent twice, as `cctally report --detail` can after a quota credit, the line also names the row number. When cctally cannot check, it prints `Sessions without a transcript: could not check, because …` with the reason.

In `--json`, a row gains `sessionsWithoutTranscript` (the number of such sessions, only when there are any), and a marked row also gains `marginalCostLowSignal` with the value `sessions_without_transcript`. When at least two percents were recorded at different times, the top level gains `sessionsWithoutTranscript`: an object with `state`, `value`, `population` and `qualifications`, which counts each session once. When cctally could not check, `state` is `withheld` and `value` is `null`. A `value` of 0 means that cctally found no such session, not that none ran. `schemaVersion` is unchanged.

## See also

- [`record-usage`](record-usage.md) — writes the milestones rendered here
- [`report`](report.md) — `--detail` includes this view inline
- [`cctally codex percent-breakdown`](codex-percent-breakdown.md) — the Codex
  native seven-day equivalent with the same terminal design
- [`cctally antigravity percent-breakdown`](antigravity-percent-breakdown.md) — the
  Antigravity equivalent, which also shows the last segment after a mid-week reset
