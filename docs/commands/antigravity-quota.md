# `cctally antigravity quota`

Antigravity quota history, current status, forecasts, reset cycles, percent-crossing breakdowns and resets inside a window, read from the quota the `agy` CLI shows in its status line. It has no flat name and no `ccusage` counterpart. Claude's own limits are under [`cctally claude quota`](claude.md#quota).

Each result stays qualified by profile, account, pool and window. cctally never sums, averages or relabels the Gemini and third-party pools, or the 5-hour and weekly windows, as one quota.

> **Where the readings come from.** Only the `agy` CLI hands quota to a status-line command. The Antigravity App and IDE do not, so a machine with only those reports `Antigravity quota comes only from the agy CLI status line; the App and IDE do not provide it.` Recording starts once you run [`cctally setup --antigravity`](setup.md#antigravity-status-line---antigravity).

## Synopsis

```text
cctally antigravity quota history [--since DATE_OR_ISO] [--until DATE_OR_ISO] [COMMON]
cctally antigravity quota statusline [--as-of ISO-8601] [COMMON]
cctally antigravity quota forecast [--as-of ISO-8601] [COMMON]
cctally antigravity quota blocks [--since DATE_OR_ISO] [--until DATE_OR_ISO] [COMMON]
cctally antigravity quota breakdown --bucket ID (--reset-at ISO-8601 | --ago N)
                                    [--segment N|all] [COMMON]
cctally antigravity quota reset [--bucket ID --at ISO-8601 | --remove ID | --restore ID]
                                [--yes | --dry-run] [COMMON]

COMMON = [--profile KEY_PREFIX] [--bucket ID] [--account REF]
         [--no-sync] [--config PATH] [--tz TZ] [--no-color] [--json]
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

Just after Google gives quota back, `agy` can report slightly more than a full quota, such as `1.00196`. A fraction above 1 and up to 1.01 reads as exactly 0% used. Anything higher is `malformed_fraction`.

`--bucket` narrows the selection; it never combines buckets.

## Data and freshness

The leaves read stored readings. By default each leaf first drains receipts the status line has published but cctally has not yet recorded, waiting at most 2 seconds for a worker that holds the quota lease; `--no-sync` reads what is already stored.

`freshnessSource` is always `"status-line"`: a reading is what `agy` last showed, not a live provider call. A reading is `stale` 30 minutes after its capture for a 5-hour bucket and 60 minutes after for a weekly one, and the line then shows `Last reading <age> ago`. A capture later than `--as-of` is `future` and never becomes the current value.

After Google gives quota back, `agy` can show an old value again for a while. Such a reading waits: it is not the current value until other readings support it. See [Resets inside a window](#resets-inside-a-window).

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

A cycle whose resets cannot be separated (the members span almost a whole window, or two cycles sit closer than one window) is marked `Reset times in this window could not be separated into cycles.` Its readings stay in `history`; `blocks`, `breakdown`, `forecast` and alerts withhold it. Two cycles that sit too close because Google moved the reset time are separated once that [reset](#resets-inside-a-window) is found or added.

## Selectors

- `--profile KEY_PREFIX` selects one `agy` profile by a prefix of its `profileKey`. A profile is one `~/.gemini/antigravity-cli` root.
- `--account REF` takes an Antigravity account reference: a label, a unique account-key prefix, or `unattributed` (see [account.md](account.md)). An ambiguous or unknown reference exits 2.
- `--bucket ID` takes one of the four bucket IDs.
- `--since` is inclusive and `--until` exclusive. A date-only bound is read in `--tz` when it is given, else in `display.tz`; an ISO datetime carries its own offset.
- `--as-of` reads stored readings at that instant; a naive value is UTC.
- `breakdown --reset-at` must name a member reset of the cycle, or a reset within 600 seconds of one. A date-only value is rejected and a naive one is UTC. No match, or more than one, exits 2 with the candidates. The reset that `blocks` prints can be pasted here in any zone.
- `breakdown --ago N` counts the cycles that `blocks` shows, newest first: `0` is the newest, `1` the one before it. A number past the oldest cycle exits 2 and says how many there are. It can't be combined with `--reset-at`.
- `--tz TZ` prints times in this zone (`local`, `utc` or an IANA name).
- `--config PATH` reads `display.tz` from this file instead of cctally's own configuration.

Times are printed in `--tz`, else in `display.tz` when the configuration sets it, else in UTC. UTC ends in `Z`; any other zone prints its offset, such as `2026-12-15T21:00:00+09:00`. JSON is always UTC. With another zone than UTC, `forecast` also prints the local reset time of each row, and the `breakdown` commands that a view suggests keep their UTC time.

JSON timestamps have millisecond precision and a `Z` suffix.

## Commands

### `history`

Lists usable readings per profile, account and bucket: captured time, used percent, the raw reset time and the cycle it belongs to. A line marks each [reset](#resets-inside-a-window). In `--json`, a reading that does not count has `"counted": false`.

```bash
cctally antigravity quota history --bucket gemini-weekly --since 2026-12-01
cctally antigravity quota history --json
```

### `statusline`

One line per bucket from stored readings: used percent and reset time, or the bucket's state and reason. When the newest reading waits after a reset, a second line shows it:

```text
Gemini weekly · 40.8% · resets 2026-12-21T14:00:00Z
  newest reading 61.0% at 2026-12-17T13:57:00Z is not counted yet: it may be from before the reset
```

This is a read-only view of what was recorded; the line `agy` itself shows comes from the status-line receiver (see [statusline.md](statusline.md#antigravity-status-line-receipts)).

```bash
cctally antigravity quota statusline
cctally antigravity quota statusline --as-of 2026-12-10T12:00:00Z --json
```

### `forecast`

Projects each bucket's current cycle to its reset, using the readings since the cycle's last gap longer than the freshness bound. The status is the shared quota forecast's (`ok`, `insufficient-history`, `stale`, `future`, `unavailable`), or `withheld` with its reason when the bucket is not usable, not applicable or its cycle is reset-ambiguous.

After a [reset](#resets-inside-a-window) the pace is what was used since the reset, over the time since its first lower reading. Google may have given the quota back earlier, so the pace can be too high because of that, never too low. Confidence can be lower than before the reset, because the period is shorter. `agy` alternates between two views of the meter, which moves the projection most just after a reset.

Once the reset time of its latest reading has passed, a window with a reset is `withheld` with the reason `cycle_ended` and the text `No reading for this cycle yet.`, until a newer reading arrives.

```bash
cctally antigravity quota forecast --bucket 3p-weekly
```

### `blocks`

One row per credible cycle: nominal start (`resetAt` minus the window), first and current percent, first and last reading, and the `breakdown` command that selects it. Reset-ambiguous cycles are listed separately with their reason.

When a [reset](#resets-inside-a-window) counts in a weekly window, a line follows for each segment, with its times, its last percent and the command that opens it. A 5-hour window shows `⚡ credited -34.0pp` instead. A `⚡` before a 5-hour window means that the pool's weekly quota started again during it.

```bash
cctally antigravity quota blocks --since 2026-11-01
```

### `breakdown`

The integer-percent crossings of one cycle: the first reading at or above each percent. `--bucket` is required, and one of `--reset-at` and `--ago`.

```bash
cctally antigravity quota breakdown --bucket gemini-weekly --ago 0
cctally antigravity quota breakdown --bucket gemini-weekly --reset-at 2026-12-14T11:32:43Z
```

When a [reset](#resets-inside-a-window) divides a weekly window, `breakdown` shows the last segment and names the others. `--segment N` shows another one, and `--segment all` shows each in turn, oldest first. A 5-hour window is always shown whole, with a `⚡ CREDIT` line at each reset, so `--segment` with a 5-hour bucket exits 2.

```text
Antigravity quota breakdown · Gemini weekly
reset 2026-12-21T14:00:00Z
segment 1 · since 2026-12-16T02:00:00Z
 21%  2026-12-16T04:20:00Z  21.4%
 22%  2026-12-16T05:40:00Z  22.1%
Other segments: 0. Show one with --segment 0, or all with --segment all.
```

### `reset`

Lists the [resets](#resets-inside-a-window) that cctally has stored, adds one that it could not prove, or takes one back. A change is only shown until you add `--yes`.

```bash
cctally antigravity quota reset                                                  # list them
cctally antigravity quota reset --bucket gemini-weekly --at 2026-12-16T02:00:00Z # preview an addition
cctally antigravity quota reset --remove ID --yes                                # take one back
cctally antigravity quota reset --restore ID --yes                               # and put it back
```

- **The list** has each reset's kind, percents, time, window, origin (`found`, `added`, or `both` when a found one was also added by hand) and state (`counted`, `removed`, or `unconfirmed` when an earlier `--as-of` is before the reading that proves it), and its id on the next line. Removed resets stay in the list.
- **`--at`** is the capture time of the first lower reading, as `history` prints it. It has to name one reading that is lower than the last one before it that counts, or the first reading of a window that is too near to another one. The limits below do not apply to it.
- **The preview** shows the window's segments before and after the change.
- **A change** corrects every quota view, also one with an earlier `--as-of`. It sends no alert for earlier readings and cannot take back one that was sent. It stays after `cctally db rebuild --db stats`.
- With `--json`, a change needs `--yes` or `--dry-run`.

The command exits 2 when there is nothing to change: no reading at that time (it names the nearest ones), a reading that is not lower, a time inside a reset that already counts, an unknown id, or a reset that is already in the wanted state. It exits 3 and writes nothing when the quota worker stays busy or stored readings are still being read. Try again a moment later.

## Resets inside a window

Google can give quota back before a window ends. cctally stores each such reset once and divides the window there. The parts are numbered from 0 and called segments. Percents, costs, the forecast and alerts then count in each segment on its own, so the same percent can be reached again.

| Kind | What happened |
| --- | --- |
| `zero` | The percent fell to below 1%; the reset time stayed. |
| `partial` | The percent fell, but not to zero; the reset time stayed. |
| `moved` | The percent fell and the window got a later reset time. |

A reset is dated at its first lower reading, because Google does not report when it gave the quota back.

**When cctally finds one.** `agy` alternates between two views of the same meter that can disagree, so a lower reading alone proves nothing. A `zero` or `partial` reset is found when all of these hold:

- The fall is large enough. To below 1%, that is at least 1.05 points below the highest reading. Otherwise it is at least 25 points below the current value in a weekly window, or 5 points in a 5-hour one.
- Before it, the readings had already come down from one level to a second one, both above the new value. Two views alone cannot show three levels in descending order.
- At least 3 readings at different times, over at least 15 minutes, stay low. None of them goes back more than halfway.

A `moved` reset needs a fall to below 1% or of at least 1.05 points, and 3 readings of the new window over at least 15 minutes with none of the old window between them.

**Old values after a reset.** A percent above the highest one of the current segment counts only after another reading supports it, because `agy` sometimes shows an old value again. In the first two hours after a reset, a reading at least 5 points higher that is nearer to the old level waits longer: until the two hours are over, or until 3 readings over 15 minutes lie above the old level.

**Limits.** `cctally antigravity quota reset` corrects the history in each of these cases, except where the list says otherwise.

- When `agy` showed only one view in a window, no fall is recognised as a reset, because nothing tells it from a late view.
- A smaller fall, a fall after which the percent climbs back more than halfway within 15 minutes, and a second reset within two hours of the first are not found.
- A reset time that moves earlier, or later without a fall, leaves both windows withheld as not separable.
- When a late view shows old values just after a reset, the reset is dated at a later reading. To correct the date, remove it and add the right one.
- A view that is late by more than two hours can cause a reset that did not happen, or an early alert. Such a delay has not been seen. Removing the reset corrects the history, but not an alert that was sent.
- An old value less than 5 points above the current level, or nearer to it than to the old level, can still count when another reading supports it. A percent or an alert can then come too early by that much. No command corrects this.
- Two accounts whose readings have no usable email share one history (`unattributed`). A change from one to the other can look like a `moved` reset. No command corrects this: after you remove the reset, both windows are withheld, because their readings cannot be told apart.
- Readings that an earlier cctally version stored as `malformed_fraction` have no value and stay unusable.

**After an update.** cctally looks for resets in all stored readings once. A running dashboard does this too, unless it was started with `--no-sync`. Until it has finished, the quota views show `Antigravity quota is being checked for earlier resets. Try again in a moment.` Resets found this way send no alert for earlier readings.

## Labels and accounts

Labels name the pool and window (`Gemini weekly`, `Third-party 5h`). The profile appears only when there is more than one. Accounts follow the per-provider [R8 rule](account.md): one real Antigravity account (with or without `unattributed`) stays undecorated, and two or more add the account to each label, alert and next command. Readings with no usable email are `unattributed`.

## JSON

`--json` emits a stamped envelope with `"source": "antigravity"`, `"freshnessSource": "status-line"`, `generatedAt` and `installationState`, plus the leaf's list (`windows` for `history` and `statusline`, `forecasts`, `blocks`, `milestones` for `breakdown`, `resets`). `schemaVersion` is 2 for `breakdown` and 1 for the others. Each entry carries `profileKey`, `poolId`, `bucketId` and `windowMinutes`, and the account fields when R8 decorates. Readings also carry `state`, `reason` and `freshness` (`state`, `capturedAt`, `ageSeconds`, `staleAfterSeconds`).

`breakdown` always has `segments` and `selectedSegment`. A segment is `{index, count, openedBy, startAt, endAt, peakPercent}`, where `openedBy` is `zero`, `partial`, `moved` or `null`. `selectedSegment` is the number of the one shown, or `null` for `--segment all` and for a 5-hour window. Version 1 had neither key and listed every milestone of the window; version 2 lists those of the selected segment.

The other keys appear only when a reset counts:

| Leaf | Keys |
| --- | --- |
| `history` | `resets` for each identity, and `"counted": false` on a reading that does not count |
| `statusline` | `segment`, and `waitingReading: {usedPercent, capturedAt}` while the newest reading waits |
| `forecast` | `segment` |
| `blocks` | weekly: `segments`, each with `usedPercent` and `breakdownCommand`; 5-hour: `credits`. `crossedSevenDayReset: true` when the pool's weekly quota started again during a 5-hour window, also without a reset |
| `breakdown` | `segment` on each milestone, and `credits: [{creditedAt, priorPercent, postPercent, deltaPp}]`. A milestone is identified by `(segment, percent)` |
| `reset` | `resets`; for a change `action`, `reset`, `applied`, `segmentsBefore` and `segmentsAfter` |

While stored readings are still being checked for resets, `history`, `statusline`, `forecast`, `blocks` and the bare `reset` have an empty list and `"withheldReason": "quotaResetsPending"`, and exit 0.

## Alerts

Quota alerts for Antigravity use the shared `alerts.quota` rules with `"source": "antigravity"` and fire through the configured notifier when a reading crosses a threshold. An alert title reads `Antigravity <Pool> <window> quota <n>%`, and its next command is the matching `breakdown`. After a [reset](#resets-inside-a-window) each threshold can fire once more, in the new segment. The dashboard lists the alerts that were sent. Thresholds already crossed when alerts were turned on are recorded as backfill and do not fire. See [`alerts`](alerts.md#antigravity) and, for spend, [`budget`](budget.md#antigravity-budget).

## Exit codes

| Code | Meaning |
| --- | --- |
| 0 | Output printed, including the empty and not-installed cases, and a list that waits for the check for resets. |
| 2 | Usage error: a bad selector, timestamp, account reference, a `--reset-at` with no single match, an `--ago` past the oldest cycle, an unknown `--tz`, a `--config` file that is missing or cannot be read, a `--segment` that does not exist, or a `reset` change that cannot be made. |
| 3 | `breakdown`, or a `reset` change, while stored readings are still being checked or the quota worker is busy. Nothing was written. |

Other failures also exit 3 or above, as for [`codex quota`](codex-quota.md).

## See also

- [`antigravity`](antigravity.md), the Antigravity subgroup
- [`setup --antigravity`](setup.md#antigravity-status-line---antigravity)
- [`statusline`](statusline.md#antigravity-status-line-receipts) for the receipt schema
- [`codex quota`](codex-quota.md), the Codex counterpart
- [`doctor`](doctor.md) for `hooks.antigravity_statusline` and `data.antigravity_quota`
