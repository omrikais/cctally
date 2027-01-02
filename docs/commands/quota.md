# `cctally quota`

Reports how much of your weekly Claude quota your usage consumes, computed from your own token history against a budget fitted from that same history, and reports whether the provider has changed the metering rate.

> Also [`cctally claude quota rate`](claude.md#quota): the same command under the provider group. `cctally claude quota` itself only groups the commands about Claude's limits. For Codex and Antigravity limits see [`cctally codex quota`](codex-quota.md) and [`cctally antigravity quota`](antigravity-quota.md).

```bash
cctally quota
cctally quota --json
cctally quota --since 2026-08-01
cctally quota --account work@example.com
cctally quota --reset-calibration
```

## What the fitted value is, and what it is not

The command fits one number: the **effective blended weighted units per general-weekly point**. Weighted units are token counts scaled by four fixed token-class coefficients, and the fitted value is the total weighted units your history spent divided by the total meter movement it produced. The coefficients belong to a **coefficient era**, a date range they were calibrated for:

| Era | Dates (UTC) | Fresh input | Output | One-hour cache writes | Cache reads |
| --- | --- | --- | --- | --- | --- |
| `opus-5` | 2026-07-25 to 2026-09-22 | 1.0 | 4.73 | 1.03 | 0.0031 |
| `opus-5-5` | from 2026-09-22 | 1.0 | 0.64 | 1.0 | 0.0148 |

The `opus-5-5` output coefficient is weakly identified: its 95% interval runs from 0.23 to 1.13, because output is a small share of the units the refit saw. Its cache-read coefficient is sharp (0.0128 to 0.0168). Five-minute cache writes are weighted as fresh input in both eras.

Four disclosures follow from how that value was obtained, and none of them is a caveat you can safely skip.

**It is not a provider budget.** It is one blended exchange rate, valid for the mixture of models and token classes your own retained history shows. It says nothing about any individual model family and it is not an Opus budget, a Sonnet budget or a plan allowance.

**It is the provider's budget minus an unmeasured, workload-dependent amount.** Your quota is charged for work this machine cannot see — usage from claude.ai, the desktop app, another machine, and the summarisation call a compaction makes, which carries no `usage` block and never reaches local session data. Every one of those raises the meter without raising the local token total, so the fitted units-per-point comes out lower than the provider's own figure by however much of that you do.

**No per-family multiplier is applied to units.** Every family known to drain the general weekly meter contributes through the same four token-class coefficients of the era in force. The Opus 5.5, Sonnet 5.5, Haiku 5.5, Opus 5.6 and Sonnet 5.6 families are recognised and drain the general weekly meter, which the operator confirmed rather than an API price card. The research prototype carried a `MODEL_WEIGHT_DEFAULT` of 0.70 for anything it did not recognise; nothing like it ships, and an unrecognised family withholds the day instead. The `opus-5-5` era does carry one piece of per-family metadata, a meter-evidence rate bound for Sonnet 5.5 (see *Two radii, plus an evidence-bounded family test for forecasts* below). It is support metadata, not a multiplier: it decides whether a forecast's family mix is supported, no weighting path reads it, and it never changes anyone's units or the fitted rate.

**One era per analysis, selected by the clock.** The command analyses only the era that contains the current time, so today that is `opus-5-5` and the analysis starts at 2026-09-22 whatever `--since` you pass. `--since` and `--watch-from` narrow the window and never cross into an earlier era: days from two eras weigh the same tokens differently, so they are never summed or fitted together, and the change of coefficients on 2026-09-22 is never reported as a metering-rate change. A `--watch-from` earlier than the era's start evaluates the first in-era day with an empty baseline, which cannot confirm a change. History before 2026-07-25 is covered by no validated era and stays unvalidated. If your entire retained history predates the selected era the command reports `unvalidated-coefficient-era` and withholds at exit `3`; with only a few days in the era it reports `insufficient-history` or `unstable-fit` at exit `4`.

**A subscription week that spans an era boundary is not modelled.** Its units would come from two eras, and the in-era part is not the whole week, so the week's modelled consumption, observed-minus-modelled, headroom and projection are withheld with the code `unvalidated-coefficient-era`. The observed reading and the fitted calibration are still published when they are independently valid. The terminal report's `(supported composition: …)` line names the selected era's dates, for example `2026-09-22 onward`.

**Fast mode is paid outside the subscription quota.** Anthropic's [Fast mode documentation](https://code.claude.com/docs/en/fast-mode) says subscription fast-mode requests draw directly from usage credits even while plan quota remains, so rows recorded with `speed = fast` are excluded from the weekly-plan fit and counted in `health.fastModeEntriesExcluded`. Standard and unmarked rows keep their existing treatment.

## Flags

| Flag | Effect |
| --- | --- |
| `--since DATE` | Ignore data before this ISO date or timestamp. It narrows the window and never widens it past the start of the selected coefficient era. |
| `--watch-from DATE` | Evaluate this split date instead of scanning for one. It bypasses the scan and the multiplicity correction, never the health or fit gates. A run passing it persists nothing. |
| `--account REF` | Scope to one account. The reference resolves case-insensitively as a label, an email or a unique key prefix. |
| `--json` | Emit the machine-readable payload described below (`schemaVersion: 1`). |
| `--no-color` | Accepted on every provider command. This output has no color. |
| `--reset-calibration` | Discard the stored calibration for the selected account. Idempotent: resetting an absent calibration succeeds and says nothing was stored. |

`--since` and `--watch-from` both change what the command measures, so both can change the verdict. A narrower window means fewer days in the rank-sum population, a different Holm family and different interval widths. That is the point of the flags, and it is why a run passing `--watch-from` writes nothing durable.

## Exit codes

| Code | Meaning |
| --- | --- |
| `0` | A trustworthy calibration and no rate change. |
| `1` | A rate change is confirmed. Following `pricing-check`, `1` here means an actionable finding rather than bad input. |
| `2` | An argument or validation error, and nothing else. |
| `3` | Judgment withheld: the data is unhealthy, a store is unavailable, or a reason blocks the verdict. |
| `4` | The evidence is healthy but too thin, too fragmented or too unstable to fit. |

**Detection and prediction are gated separately, so the status and the exit code are not the same axis.** Confirming a rate change needs at least fourteen baseline days at 10% interval width, at least three consecutive watch days at 15%, strictly disjoint intervals and a Holm-corrected p inside 0.01. Predicting from a calibration needs five eligible days at 15%. A change confirmed at three watch days therefore reports `insufficient-history` and exit `1` at the same time: the detector has independently cleared its own stricter gates while the successor regime is still two days short of being predictable from. In that window the fitted value, the consumption, the projection and the headroom are all withheld and the two regimes' fits are published as evidence instead.

**A withheld verdict is not a finding of no rate change.** When the command withholds, it says so in as many words, because "the evidence needed to decide is missing" and "your metering is unchanged" are different claims and conflating them is the failure this wording exists to prevent.

## What a successful run publishes

For the current subscription week: the modelled consumption in weekly points with its interval, the observed meter reading, the difference between them, the headroom to 100%, and the projection to the week's end. Each is either available with a value, an interval and its population, or withheld with a typed cause — never zeroed. Alongside them: the fitted units-per-point, the baseline and current family-share and token-class-share vectors, both support radii, and an explicit marker that Fable 5 and Mythos also drain dedicated pools this model does not cover.

A mid-week credit does not re-anchor the week when it comes from `record-credit`, so the week's units are counted from the post-credit slice rather than from the week anchor. Counting from the anchor would divide a whole week's tokens by a meter that was reset partway through.

### Two radii, plus an evidence-bounded family test for forecasts

The command publishes two composition-support radii, one over the family shares and one over the raw token-class shares, and a day is supported only when it lies inside both. The current week's forecast population gets one more chance on the family axis, described under *The evidence-bounded family test* below; the token-class radius always applies.

#### The radii are effective, not observed

**Each published radius is the effective one: `max(observed spread, materiality floor)`.** The observed spread is published separately.

This matters because the two can differ by everything. A single-model user's observed family spread is exactly `0.0`, and the effective radius is then the `0.03` family floor. Reading `0.03` as a measurement of that user's variation would be wrong in both directions: the observed variation is zero, and the number that decides support is not a measurement at all. The floor is the smallest clean bound above the corrected supported maximum of `0.0274`; the corrected empirical radius is `0.0934`, so the measured store's own outlier decision is unchanged. The floor exists precisely so that a user who adds a small share of a second model is not locked out of their own calibration by a radius that collapsed to zero.

The terminal report prints both, labelled. The JSON publishes `composition.familyRadiusEffective` and `composition.familyRadiusEmpirical`, and the same pair for the token-class axis.

#### The evidence-bounded family test

A forecast whose family shares fall outside the family radius is still supported when meter evidence bounds the worst-case effect of that shift on the forecast within 5%, the same materiality the token-class axis uses. The token-class radius is never relaxed, and the per-day test on a confirmed rate change's decisive watch days is unchanged: this test applies only to the population a forecast is made for.

The evidence is a rate bound per family, relative to the era's reference family. For `opus-5-5` the reference is Opus 5.5, and one family is bounded: **Sonnet 5.5 is metered at 0.09–0.61 of Opus 5.5 per kernel unit** (nominal simultaneous 95%, meter evidence from one store). Equal rate lies outside that interval, so the evidence shows Sonnet 5.5 draining the meter more slowly than Opus 5.5 per unit, but how much more slowly is known only to that range. The bound decides support only. It is never applied as a multiplier, so it cannot move the fitted rate, the consumption or the projection; it can only decide whether they are published.

The effect bound compares the forecast's family shares with the fit-weighted family shares of the days the published fit was taken over (`fitFamilyShares`), because that is the blend the fitted rate describes. For each family it takes the share change times the largest distance of its rate bound from 1, and divides the sum by the fit's units at each family's lowest admissible rate. A 5% Sonnet 5.5 shift over a pure Opus 5.5 fit gives 0.05 × 0.91 = 0.0455, inside the limit, so it is published; a 10% shift gives 0.091 and stays withheld. For a fit with no unbounded family, that admits a Sonnet-only shift of up to about 5.5 points of share, against the 0.03 family floor alone.

**Opus 5.6, Sonnet 5.6, Haiku 5.5 and the legacy families carry no bound.** The 5.6 models were released on 2026-12-21 and their rates have not been measured against Opus 5.5 yet, so a forecast is withheld once a move to them takes the mix outside the family radius, until the published fit covers enough of the new mix. Haiku 5.5 appears in too few of the measured store's segments for its rate to be bounded at that coverage: its estimate moved from 0.25 to 1.15 of Opus 5.5 between two captures of the same store, and its simultaneous upper bound does not exist. Sonnet 5 and Haiku 4.5 appear in too few of the era's segments for any bound at all. A family without a bound contributes nothing while its share is unchanged, but when its share changes at all the effect cannot be bounded, and the forecast is supported only if it is inside the family radius. That is the conservative direction: an unmeasured family never counts as harmless.

When the test withholds a forecast, the withheld values name which family failure did it, in their `qualifications`:

| Code | Meaning |
| --- | --- |
| `forecast-family-effect-over-limit` | The shift is bounded, but its bound exceeds 5%. |
| `forecast-family-unbounded` | A family without a rate bound changed share, so the effect could not be bounded. |

The terminal report shows them on the withheld lines, for example `withheld: unsupported-model-mix  (forecast-family-unbounded)`, and adds two lines under the radii: `forecast family distance` (the forecast's total-variation distance from the reference centre, and whether it is inside the family radius) and `forecast family effect` (the bound and whether it admitted the forecast, or the families whose change could not be bounded). A withholding caused by the token-class axis alone carries neither code.

## The day a new Claude family ships

**Every eligible day containing a model this build does not recognise is withheld, and it stays withheld until the family catalogue is updated.** Fast-mode rows are excluded before classification, so only non-fast usage counts. Such a day carries the daily cause `unsupported-composition`, subject to cause precedence (a day already withheld for another reason keeps that reason). The run-level status is selected separately from the daily causes, and it can be `unsupported-model-mix` at exit `3`. A family's participation in the general weekly quota is not derivable from token counts, so an unrecognised name is treated as unknown rather than assumed. That is deliberate — assuming a new family drains the general meter at the shared exchange rate is exactly the kind of silent, wrong answer this command exists to avoid — but the consequence is worth stating plainly: on the day Anthropic ships a new family, this command stops answering for anyone using it, and stays stopped until a release adds the family to the catalogue.

Updating the catalogue changes the constants payload, so `QUOTA_MODEL_CONSTANTS_FINGERPRINT` must be re-pinned in the same change. **Re-pinning it marks every persisted calibration stale**, on every machine, because each stored regime records the fingerprint it was fitted under and a mismatch means the stored value was fitted under constants that no longer apply. The command does not act on a stale regime; it fits a fresh one, appends it, and leaves the old value untouched, because that value was true under its own constants. When the fresh analysis is not OK — thin, unstable or unsupported evidence, not only thin — the old-fingerprint regime contributes `stale` to the run's status, although `unavailable` and `future` still take precedence over it; `calibration.recorded.fingerprintMatchesCurrent` reports the mismatch either way. Otherwise the calibration self-heals on the first successful automatic fit under the new build.

The same rule holds for a change of coefficient era. Each stored regime also records the era it was fitted in, and a regime from another era is reported `stale` and replaced on the next successful automatic fit, exactly as a fingerprint change is. A stored rate from one era is never applied to a week or to entries outside that era: `forecast`, `project` and projected alerts fall back to their uncalibrated basis for such a week instead. A run whose clock is set inside an earlier era than the stored regime's persists nothing, so a historical run never overwrites the present calibration. Two adjacent regimes from different eras are never compared as a metering-rate transition.

## When the metering rate changes

A metering-rate transition is **recorded as a durable event when the detector confirms it**, whatever your alert configuration says. That is deliberate: the history exists from the first upgrade, so `cctally doctor`'s Quota category and this command both report the change with no configuration at all, and a user who later turns notification on finds the history already there rather than starting empty.

Recording keys off the **detector**, not off this command's verdict, for one class of withholding reason. A transition is recorded even when `quota` withholds its own verdict, provided the reason concerns predicting forward rather than the trustworthiness of the detector's own inputs — concretely, when the current week's composition sits outside the support of the calibration it is measured against. It is **not** recorded when a day inside the **published window the successor era was classified over** was itself withheld for a reason that removes it from that population — a day whose model family does not participate in the weekly pool, a decisive watch day whose own composition is unsupported, or a day whose token split could not be computed. That check reads the successor window and nothing earlier, so a withheld day falling **before** the detected split does not refuse recording, even though the detector drops it from its rank-sum population too. Every other blocking condition refuses, including a blocking reason that withholds the verdict while the status stays healthy.

So `doctor` reporting a rate change while `quota` withholds its verdict is not a contradiction. The two answer different questions: `doctor` reports durable history the detector qualified for, and `quota` refuses a **current predictive** verdict it cannot stand behind. A run in that state persists both regimes, stamps the successor with the withholding status, and keeps reporting the same status, verdict and exit code it reported before.

The desktop **notification** is opt-in and off by default, like every other alert toggle, so an upgrade never produces a surprise popup. It needs two booleans in `~/.local/share/cctally/config.json`:

```json
{"alerts": {"enabled": true, "rate_change_enabled": true}}
```

`alerts.rate_change_enabled` alone does nothing, and neither does `alerts.enabled` alone — the same two-switch rule the Codex quota axis uses. Both are validated on read, and a non-boolean is a configuration error rather than a silently truthy value.

The event is keyed on `(provider, account, effective instant)` and each key gets **one dispatch opportunity**. That promise is stated at exactly that precision: a revised detector can pick a different effective instant for the same underlying provider transition, and a store that grows a second account can turn a formerly merged identity into a real account key. Either produces a new key for a change you would call the same one.

"One dispatch opportunity" is weaker than "notifies exactly once", and the difference is worth stating because it is what you can actually rely on. A recording interrupted **before** its durable decision is marked — the ingest cycle rolling back after it appended, the process dying between the commit and the mark — is retried on the next `cctally quota` run, which is what a delivery record buys. An interruption **after** the mark is not retried: the mark is written before the notifier is reached, exactly as `alerted_at` is written before the notifier `Popen` for every other alert axis, so a notifier that fails or a process that dies during dispatch loses that one notification permanently. Two cases are not recovered at all: a notification owed before this feature shipped, because nothing in the store distinguishes a historical row that notified from one that did not, and a notification owed at the moment the delivery record is re-initialized (see below).

The retry covers the accounts the run analysed plus the unattributed bucket, which is always retried whatever `--account` you gave, because that bucket records the absence of an account rather than a second one.

You can rehearse this notification without waiting for a real transition: `cctally alerts test --axis meter-rate-change` builds a synthetic change and sends it through the same payload builder and dispatch path a real one uses. It takes no `--threshold` — this family has no percentage threshold — and supplying one exits 2. `cctally alerts test --axis quota --threshold 90` does the same for the Codex quota notification below.

On an install with more than one real account the notification's **title names the account** whose rate changed, using the same `[label]` prefix every other cctally alert carries. A transition recorded against the merged view — the bucket an install below the decoration threshold is analysed under — is named `Unattributed`, because that bucket records the absence of an account rather than a second one. On an install with one account, or none, the notification is exactly what it was before: no prefix, and every word unchanged.

Two things never fire it: the first regime a new install fits, which has no predecessor to have changed from, and a recalculation under new pricing constants, which closes the old regime as stale rather than recording a rate transition.

Set the toggle with `cctally config set alerts.rate_change_enabled true`, or from the dashboard's Settings overlay under Alerts. It needs `alerts.enabled` as well, because it decides only whether a recorded transition ALSO notifies.

## Multiple accounts

With one Claude account, or a lone unattributed bucket, the output is undecorated and the command analyses one population. Above one real account each account is analysed and reported **separately**, because two accounts have independent weekly meters and one budget fitted across both describes neither. The invocation's exit code is the most severe across the accounts, where a confirmed finding outranks a degraded or thin one.

`--reset-calibration` is selected-account-only. Without `--account` on an install with more than one Claude account it refuses with a usage error naming the candidates rather than clearing every regime.

## Where the calibration is stored

`~/.local/share/cctally/quota-calibrations.json`, serialized by a sibling lock file, both at mode `0600`. It lives in neither database on purpose: `cache.db` is declared fully re-derivable and `cache-sync --rebuild` clears keys there, and a `stats.db` table is re-materialized from the journal on `db rebuild --db stats`. A calibration in either would be silently discarded by an ordinary maintenance command.

The file is machine-owned internal state. It is not in `config get`/`config set` and never will be; you read it through this command and clear it with `--reset-calibration`.

A file this build cannot parse, or one stamped with a schema version from a newer build, is **renamed aside with a timestamped suffix and reported** rather than overwritten. It may be the only surviving record of budgets whose source rows have since been pruned.

### Where the notification-delivery record is stored

`~/.local/share/cctally/quota-rate-change-notification-decisions.json`, with its own sibling lock. It records which `(provider, account, effective instant)` keys have already had a dispatch opportunity claimed, and it is a separate file from the calibration for the same reason the calibration is separate from both databases: a `stats.db` rebuild replays the journal, so a delivery record derived from journal events would come back empty and replay your whole notification history.

It exists because a rate-change row can reach the store with no notification. An ingest cycle that appends its journal line and then rolls back leaves that line behind, and the next replay recreates the row with no way to notify from. `cctally quota` compares the recorded transitions against this record and delivers the ones that were never offered. On the first run after this feature ships the file is seeded with every transition already recorded, so upgrading does not announce your whole history at once.

Deleting it is safe: the next `cctally quota` re-seeds it from the recorded transitions, at the cost named earlier — a notification that was genuinely still owed at the moment you deleted the file is seeded as already decided and is not delivered.

Unlike the calibration, a delivery record this build cannot read is **left exactly as it is**, neither renamed aside nor overwritten, because the file is the only record of what has already been announced and both discarding it and reading it as empty would announce everything again. The run reports the file on stderr and skips the retry pass for that invocation. Rate changes are still recorded and still notified while it is unusable; only the retry of an earlier missed one waits until you repair or remove it.

## JSON

Stamped through the shared envelope, camelCase, `schemaVersion: 1`. Top-level keys, with one analysed population:

```
schemaVersion, generatedAt, status, verdict, exitCode,
scope       — accountKey, accountLabel, merged, analysisStart, invocation
calibration — recorded (the durable prior, or null), fitted
analysis    — baseline.fit, watch.fit
currentWeek — start, end, observedPercent, observedMinusModelled,
              consumption, projection, headroom
composition — baseline/current share vectors, both effective radii,
              both empirical radii, radiusRule, familyMateriality,
              forecastProbe
health      — entriesThrough, day counts, the eligibility fence,
              unattributed units and entries, the excluded in-progress day,
              excluded fast-mode entries,
              unrecognised snapshot sources, any quarantine path
method      — algorithmRevision, constantsFingerprint, verifiedAt,
              supportedCompositionFrom, coefficientSupport, coefficientEras, detector,
              dedicatedPoolScope
blocking    — the closed set of reasons that withheld the verdict
```

Above one real account the per-account payloads appear under `accounts`, and the top level carries the worst status, verdict and exit code across them.

Every calibration value takes the same evidence shape: `state` is `available` or `withheld`; an available value carries `value`, `interval`, `support` and `population`; a withheld one carries a typed `code` and no value at all. There is no confidence field on any of them, because the design never defined what a confidence would mean here.

The coefficient-era fields are additive. `method.supportedCompositionFrom` is the selected era's start. `method.coefficientSupport` carries `supportedCompositionFrom`, `supportedCompositionUntil` (the era's exclusive end, or `null` for the open era), `coefficientEra` (the selected era's id) and `fastModeParticipation`. `method.coefficientEras` lists the whole catalogue in order: the unvalidated record before 2026-07-25 (`id: null`, no weights), then `opus-5` and `opus-5-5`, each with `id`, `from`, `until`, `state`, `provenance` and `tokenClassWeights`. Every record also carries `referenceFamily` and `familyRateBounds` (each bound with `family`, `low`, `high` and `provenance`); the unvalidated record has `referenceFamily: null` and an empty list.

The two `composition` objects are additive:

- **`familyMateriality`** carries the evidence test's inputs: `reference` (`fit-weighted`), `fitFamilyShares` (the published fit's family composition, or `null`), `referenceFamily`, `familyRateBounds` and `maxRelativeEffect` (0.05).
- **`forecastProbe`** carries the forecast population's test. `state` is `probed`, `not-probed` (no forecast population), `unaggregatable` (a population whose entries contribute no units) or `no-reference` (no reference composition to compare with). `familyShares` and `classShares` are the forecast population's own vectors, present for `probed` and `no-reference` and `null` otherwise. The measurements are `null` unless `state` is `probed`: `familyDistance` (against `familyDistanceReference`, `baseline-family-shares`), `familyWithinRadius`, `familyEffectBound` (against `familyEffectReference`, `fit-family-shares`), `familyEffectUnavailable` (`null` when a bound was computed, otherwise a `reason` such as `unevidenced-family-change` and the sorted `families` involved), `familyAdmittedBy` (`radius`, `materiality` or `null`), `classDistance` and `classWithinRadius`. `supported` is set in every state. The effect bound is computed even when the distance is inside the radius, as a diagnostic.

**A correction to a calibration's inputs.** A stored calibration records which observations and which completed corrections it was fitted from. When a reviewed `cctally db rederive` correction (a hold or retract) later changes an observation inside that fit's window, for that account, the calibration stops steering anything: `cctally forecast`, the dashboard Forecast panel and `cctally project` withhold their calibrated figures with the cause `recalibration-needed` until a `cctally quota` run fits a replacement. The terminal report appends to the `recorded prior` line: the stored calibration was fitted before a correction to its inputs; run cctally quota to recalibrate. A metering-rate change fitted from such inputs is superseded: its status-line, TUI and doctor marker stops showing, a notification still owed for it is not sent, and the dashboard's Recent Alerts keeps the row labelled `Status: superseded by a correction`. A correction outside the fit's window, or for another account, changes nothing. A calibration recorded before this shipped has no recorded inputs, so any correction up to its fit date counts.

`calibration.recorded.lineage` states that assessment: `{state, corrections}`, where `state` is `clean`, `recalibration-needed` or `unavailable` (the correction facts could not be read, so the calibration is neither trusted nor refused), and `corrections` lists the corrections that tainted it as `{opId, observations}`. It is additive, and the status and exit code are unchanged by it.

A stored calibration also records its fit's `fitFamilyShares`, so `calibration.recorded` shows it. A calibration fitted before this test shipped is reported `stale`, and the consumers that apply a stored calibration fall back as they do for any stale one until the next successful `cctally quota` run records a current one.

These fields can be `null` when the clock selects no era. That happens only for a clock before 2026-07-25, which no real run has and which is reachable only through the test harnesses' fixed clock. Such a run reads nothing, so `scope.analysisStart`, `method.supportedCompositionFrom`, and `supportedCompositionFrom`, `supportedCompositionUntil` and `coefficientEra` inside `method.coefficientSupport` are all `null`. The run reports status `unvalidated-coefficient-era` with `health.storeCause` `history-predates-supported-composition` and exits `3`. `method.coefficientEras` still lists the whole catalogue. Under any real clock `scope.analysisStart` and `method.supportedCompositionFrom` are strings, and only `supportedCompositionUntil` is `null`, for the open era.

Every JSON timestamp is RFC 3339 UTC with a trailing `Z`, including timestamps read back from an older calibration file that used an explicit `+00:00` offset.

`verdict` is the closed set `rate-change-detected | no-rate-change | withheld`. `status` is the closed set `ok`, `insufficient-history`, `fragmented-history`, `unstable-fit`, `local-history-incomplete`, `unsupported-model-mix`, `unvalidated-coefficient-era`, `token-split-unknown`, `stale`, `future`, `unavailable`.

**Stable:** the top-level keys, the enum meanings, the evidence shape, the interval semantics and the account-scoping semantics. **Additive:** per-day diagnostics, health counters and method metadata. Consumers must tolerate unknown keys.

### The detector block discloses its own bound

`method.detector` carries `inputEligibleDays`, `scannedEligibleDays`, `truncatedEligibleDays`, `scanStartDate`, `maxAutoScanDays` and `historyTruncated`. The automatic scan is bounded to the most recent 64 eligible days, and that retained set is the complete rank-sum population — the mid-ranks, every admissible split and the Holm correction are all computed inside it. The bound exists because the exact conditional test costs roughly the fifth power of the population size: measured on the maintainer's host, 30 days took 0.011 seconds and 201 days took 373 seconds.

A bounded exact scan is still valid evidence, so truncation is **not** a status and does not mark the calibration unhealthy. It is disclosed instead: when `historyTruncated` is true the terminal report states that only the most recent 64 of N eligible days were scanned and where the scan started.

The two date bounds compose in a fixed order. The start of the selected coefficient era (2026-09-22 for `opus-5-5`) first removes history from other eras; the detector then takes at most the most recent 64 eligible days from what remains. The eligibility fence, including the baseline side of a confirmed split, is computed from that same bounded population, so pre-horizon volume cannot change which scanned days qualify.

## What is out of scope

The five-hour meter. The dedicated pools of Fable 5, 5.1 and 5.2 and of Mythos 5, 5.1 and 5.2 (with Mythos Preview, which pools into Mythos 5) — every one of those families drains the general weekly meter as well, and only that draining is modelled. Any estimate of an individual family's exchange rate: the Sonnet 5.5 rate bound above is evidence for the support test, not a rate the command fits, reports per user or applies. Named budget or promotional hypotheses, which are not reported at any support level.

## Related

- `docs/cli-contract.md` — the exit-code taxonomy and the JSON envelope convention.
- `docs/claude-cost-coverage.md` — why local cost is a lower bound, and why that refusal is scoped to cost surfaces rather than to this one.
- `docs/commands/account.md` — account references and the decoration gate.
