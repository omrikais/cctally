# `cctally antigravity quota`

Antigravity quota history, current status, forecasts, reset cycles and percent-crossing breakdowns, read from the quota the `agy` CLI shows in its status line. This is a nested-only cctally extension with no flat alias and no `ccusage` counterpart.

Each result stays qualified by profile, account, pool and window. cctally never sums, averages or relabels the Gemini and third-party pools, or the 5-hour and weekly windows, as one quota.

> **Where the readings come from.** Only the `agy` CLI hands quota to a status-line command. The Antigravity App and IDE do not, so a machine with only those reports `Antigravity quota comes only from the agy CLI status line; the App and IDE do not provide it.` Recording starts once you run [`cctally setup --antigravity`](setup.md#antigravity-status-line---antigravity).

## Synopsis

```text
cctally antigravity quota history [--since DATE_OR_ISO] [--until DATE_OR_ISO] [COMMON]
cctally antigravity quota statusline [--as-of ISO-8601] [COMMON]
cctally antigravity quota forecast [--as-of ISO-8601] [COMMON]
cctally antigravity quota blocks [--since DATE_OR_ISO] [--until DATE_OR_ISO] [COMMON]
cctally antigravity quota breakdown --bucket ID --reset-at ISO-8601 [COMMON]

COMMON = [--profile KEY_PREFIX] [--bucket ID] [--account REF]
         [--no-sync] [--config PATH] [--json]
```

## Buckets

`agy` reports four buckets. Each maps to one pool and one window:

| `--bucket` | Pool | Window |
| --- | --- | --- |
| `gemini-5h` | Gemini | 5 hours |
| `gemini-weekly` | Gemini | 7 days |
| `3p-5h` | Third-party | 5 hours |
| `3p-weekly` | Third-party | 7 days |

A bucket reports `used = 100 × (1 − remaining_fraction)` when its fraction and its reset time are both valid. Otherwise it carries a reason: `disabled`, `malformed_reset`, `malformed_fraction`, `amount_only` or `malformed_bucket`. On a `free` or `plus` plan a 5-hour bucket with no reading shows `n/a — this plan has no 5-hour window`; a usable reading always wins over the plan. The countdown `agy` prints is never used in place of a reset time.

Just after a credit, `agy` can report slightly more than a full quota, such as `1.00196`. A fraction above 1 and up to 1.01 reads as exactly 0% used. Anything higher is `malformed_fraction`.

`--bucket` narrows the selection; it never combines buckets.

## Data and freshness

The leaves read stored readings. By default each leaf first drains receipts the status line has published but cctally has not yet recorded, waiting at most 2 seconds for a worker that holds the quota lease; `--no-sync` reads what is already stored.

`freshnessSource` is always `"status-line"`: a reading is what `agy` last showed, not a live provider call. A reading is `stale` 30 minutes after its capture for a 5-hour bucket and 60 minutes after for a weekly one, and the line then shows `Last reading <age> ago`. A capture later than `--as-of` is `future` and never becomes the current value.

When the newest frame for a bucket is unusable while an older usable reading exists, views show the older reading with `latest reading unusable: <reason>`. When the newest frame makes a bucket `not_applicable` or `disabled`, that is its current state, older readings stay in history only, and the forecast is withheld.

Each profile also has an installation state, rendered even with no readings:

| State | Text |
| --- | --- |
| `app_ide_only` | `Antigravity quota comes only from the agy CLI status line; the App and IDE do not provide it.` |
| `integration_not_installed` | `Run cctally setup --antigravity to record quota from the agy status line.` |
| `awaiting_first_reading` | `Waiting for the first agy status-line reading.` |
| `stale` | `Last reading <age> ago` |
| `current` | (no note) |

With no readings at all a leaf prints `No Antigravity quota history.` and the installation state's text, and exits 0.

## Cycles and reset times

Readings are grouped into cycles by their reset time. `agy`'s reset times jitter between captures, so resets within 600 seconds of each other join one cycle; the cycle is named by the reset seen first (`resetAt`) and ends at its latest member reset (`endsAt`). The grouping always reflects exactly the retained readings at or before the as-of instant, so a later reading can never change an earlier as-of result.

A cycle whose resets cannot be separated (the members span almost a whole window, or two cycles sit closer than one window) is marked `Reset times in this window could not be separated into cycles.` Its readings stay in `history`; `blocks`, `breakdown`, `forecast` and alerts withhold it.

## Selectors

- `--profile KEY_PREFIX` selects one `agy` profile by a prefix of its `profileKey`. A profile is one `~/.gemini/antigravity-cli` root.
- `--account REF` takes an Antigravity account reference: a label, a unique account-key prefix, or `unattributed` (see [account.md](account.md)). An ambiguous or unknown reference exits 2.
- `--bucket ID` takes one of the four bucket IDs.
- `--since` is inclusive and `--until` exclusive. A date-only bound is read in `display.tz`; an ISO datetime carries its own offset.
- `--as-of` reads stored readings at that instant; a naive value is UTC.
- `breakdown --reset-at` must name a member reset of the cycle, or a reset within 600 seconds of one. A date-only value is rejected and a naive one is UTC. No match, or more than one, exits 2 with the candidates.

JSON timestamps are UTC with millisecond precision and a `Z` suffix.

## Commands

### `history`

Lists usable readings per profile, account and bucket: captured time, used percent, the raw reset time and the cycle it belongs to.

```bash
cctally antigravity quota history --bucket gemini-weekly --since 2026-12-01
cctally antigravity quota history --json
```

### `statusline`

One line per bucket from stored readings: used percent and reset time, or the bucket's state and reason. This is a read-only view of what was recorded; the line `agy` itself shows comes from the status-line receiver (see [statusline.md](statusline.md#antigravity-status-line-receipts)).

```bash
cctally antigravity quota statusline
cctally antigravity quota statusline --as-of 2026-12-10T12:00:00Z --json
```

### `forecast`

Projects each bucket's current cycle to its reset, using the readings since the cycle's last gap longer than the freshness bound. The status is the shared quota forecast's (`ok`, `insufficient-history`, `stale`, `future`, `unavailable`), or `withheld` with its reason when the bucket is not usable, not applicable or its cycle is reset-ambiguous.

Once a [credit](#credits-inside-a-window) is recognised, the pace and the confidence are measured from the first lower reading, the time that the credit line shows. Google may have given the credit earlier. For a given reading the pace can therefore be too high because of that, never too low. Confidence can be lower than before the credit, because the period is shorter. `agy` alternates between two views of the meter, which moves the projection most just after a credit. An old value that `agy` shows again for a moment makes the projection too high until the next reading.

Once the reset time of its latest reading has passed, a window with a credit is `withheld` with the reason `cycle_ended` and the text `No reading for this cycle yet.`, until a newer reading arrives.

```bash
cctally antigravity quota forecast --bucket 3p-weekly
```

### `blocks`

One row per credible cycle: nominal start (`resetAt` minus the window), first and current percent, first and last reading, and the `breakdown` command that selects it. Reset-ambiguous cycles are listed separately with their reason.

```bash
cctally antigravity quota blocks --since 2026-11-01
```

### `breakdown`

The integer-percent crossings of one cycle: the first reading at or above each percent. `--bucket` and `--reset-at` are required.

```bash
cctally antigravity quota breakdown --bucket gemini-weekly --reset-at 2026-12-14T11:32:43Z
```

## Credits inside a window

Google can give quota back inside a window without moving its reset time. The meter then falls to below 1% and climbs again, so the same percent can be reached a second time. Both breakdowns, and the milestone lists in the dashboard, show a line between the two climbs:

```text
  1%  2026-12-08T09:00:00Z  1.1%
⚡ CREDIT  0.8% → 0.0%  2026-12-08T10:05:00Z
  1%  2026-12-09T09:00:00Z  1.1%
```

The line gives the last reading before the fall, the first lower reading, and the time of that lower reading. Google does not report when the credit was given.

A fall counts as a credit when all of these hold:

- the readings are below 1%, and the first is at least 1.05 percentage points below the highest reading since the window or the last credit began;
- at least 3 readings at different times stay that low, over at least 15 minutes;
- each of them was taken before its own reset time.

A reading at or above 1%, or back at the level before the fall, cancels it. After a credit, a percent at or below the earlier high counts once another reading supports it, because `agy` sometimes shows an old value again for a moment. It is then listed at the time it was first seen. A cycle without a credit is listed as before.

Limits:

- A credit that leaves the meter at 1% or more is not recognised. Neither is one after which the meter reaches 1% before 3 low readings over 15 minutes were taken. The [forecast](#forecast) then still measures its pace from the start of the window and can be too low.
- When the first low reading is less than 1.05 points below the highest one, such as 0.03% after a high of 1.06%, the credit is missed or is marked at a later reading.
- `agy` sometimes shows an older value for a while. If that value stays below 1% for 15 minutes, at least 1.05 points under the real one, it is taken for a credit, and the forecast that measures from it is too high. After a credit, an old value is taken as real when it is above the highest reading before the credit, when a different value supports it, or when it stays for 15 minutes.
- A quota alert still fires once for each window and threshold.
- Readings that an earlier cctally version stored as `malformed_fraction` have no value and stay unusable. A view at a time when one was the newest still says so.

## Labels and accounts

Labels name the pool and window (`Gemini weekly`, `Third-party 5h`). The profile appears only when there is more than one. Accounts follow the per-provider [R8 rule](account.md): one real Antigravity account (with or without `unattributed`) stays undecorated, and two or more add the account to each label, alert and next command. Readings with no usable email are `unattributed`.

## JSON

`--json` emits a `schemaVersion: 1` envelope with `"source": "antigravity"`, `"freshnessSource": "status-line"`, `generatedAt` and `installationState`, plus the leaf's list (`history`, `windows`, `forecast`, `blocks` or `breakdown`). Each entry carries `profileKey`, `poolId`, `bucketId`, `windowMinutes`, `state`, `reason` and `freshness` (`state`, `capturedAt`, `ageSeconds`, `staleAfterSeconds`), and the account fields when R8 decorates.

When the cycle has a [credit](#credits-inside-a-window), `breakdown` adds a top-level `credits: [{creditedAt, priorPercent, postPercent, deltaPp}]` and a `segment` number on every milestone: 0 before the first credit, 1 after it, and so on. `creditedAt` is the time of the first lower reading. The same `percent` can then appear once in each segment, so a milestone is identified by `(segment, percent)`. A cycle without a credit has neither key.

## Alerts

Quota alerts for Antigravity use the shared `alerts.quota` rules with `"source": "antigravity"` and fire through the configured notifier when a reading crosses a threshold. An alert title reads `Antigravity <Pool> <window> quota <n>%`, and its next command is the matching `breakdown`. Thresholds already crossed when alerts were turned on are recorded as backfill and do not fire. See [`alerts`](alerts.md#antigravity) and, for spend, [`budget`](budget.md#antigravity-budget).

## Exit codes

| Code | Meaning |
| --- | --- |
| 0 | Output printed, including the empty and not-installed cases. |
| 2 | Usage error: a bad selector, timestamp, account reference, or a `--reset-at` with no single match. |

Other failures exit 3 or above, as for [`codex quota`](codex-quota.md).

## See also

- [`antigravity`](antigravity.md), the Antigravity subgroup
- [`setup --antigravity`](setup.md#antigravity-status-line---antigravity)
- [`statusline`](statusline.md#antigravity-status-line-receipts) for the receipt schema
- [`codex quota`](codex-quota.md), the Codex counterpart
- [`doctor`](doctor.md) for `hooks.antigravity_statusline` and `data.antigravity_quota`
