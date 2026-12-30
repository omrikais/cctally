import { PROVIDER_LABEL, isSourceName } from './providers';
import type { ForecastEnvelope } from '../types/envelope';
import type { AggregateWithheld } from './dashboardPresentation';

// #556 S2 §3.7 — copy for a withheld aggregate.
//
// A withheld outcome must render as ITS OWN state, distinct from both "no
// activity yet" and "restart the dashboard", and the copy must name which fact
// is missing. Reporting a range problem as emptiness is the failure this whole
// section exists to remove; reporting it as a broken instance sends the user to
// fix something that is not broken.
//
// The switch has a REQUIRED fallback branch. The code union is closed for the
// server and for tests and deliberately OPEN here: the in-place update path
// lets an old client meet a newer server without reloading the JavaScript, so
// an unheard-of code must render generic copy rather than nothing.

function providerName(provider: string | undefined): string {
  return isSourceName(provider) ? PROVIDER_LABEL[provider] : 'A provider';
}

/**
 * `noun` names the thing being withheld, e.g. "ranking" or "history", so one
 * message works for both aggregates without either panel inventing its own.
 */
export function withheldMessage(result: AggregateWithheld, noun: string): string {
  switch (result.code) {
    case 'range_unresolved':
      return `The shared range could not be resolved, so the combined ${noun} is withheld.`;
    case 'provider_unavailable':
      return `${providerName(result.provider)} data is unavailable, so the combined ${noun} is withheld.`;
    case 'provider_incoherent':
      return `${providerName(result.provider)} data is out of date, so the combined ${noun} is withheld.`;
    case 'claude_fold_failed':
      return `Claude's totals for the shared range could not be computed, so the combined ${noun} is withheld.`;
    case 'retained_range_mismatch':
      return `The providers describe different ranges, so the combined ${noun} is withheld.`;
    case 'rows_absent':
      return `This page is talking to a server that does not publish the combined ${noun}. Reload to pick up the current one.`;
    default:
      // An unknown code from a newer server. Say what is true — the figure is
      // withheld — and carry the code so a bug report can name it.
      return `The combined ${noun} is withheld (${result.code}).`;
  }
}

// #620 S1 D5 (F10) — why the forecast's `$ / 1%` rate is withheld.
//
// The server emits `dollars_per_percent: null` together with a companion
// `dollars_per_percent_source` code; it owns a closed cause set, and today
// `no_usage_observed` is the only member that accompanies a withheld value.
// The client types the code as a bare `string` and carries a REQUIRED fallback
// branch for the same reason `withheldMessage` does: the in-place update path
// lets an old client meet a newer server without reloading the JavaScript, so
// an unheard-of code must render generic copy rather than nothing.
// #661 S2 (Stage C review, F11) — why a PUBLISHED `$ / 1%` rate carries
// reduced confidence.
//
// Spec section 4.2's third clause: the trailing-median rate is qualified when
// the historical population has drifted outside the calibration's support, and
// separately when the comparability test could not run at all. Both
// qualifications ride on the same companion source field as the withheld
// causes, so the rate is NON-NULL and `dollarsPerPercentReason` — which only
// fires on a null rate — never saw them. A dashboard user was shown a
// drift-reduced or unverified rate with no qualification at all.
//
// Returns null for every source that carries no qualification, which is the
// common case, so the caller renders nothing rather than a reassurance.
export function dollarsPerPercentQualification(
  code: string | null | undefined,
): string | null {
  switch (code) {
    case 'trailing_4wk_median_drifted':
      return 'One or more prior weeks were dropped from this median because '
        + 'their model mix sits outside the calibration\u2019s support, so the '
        + 'rate is measured over a reduced population.';
    case 'trailing_4wk_median_unverified':
      return 'The comparability test could not read the entry store, so the '
        + 'prior weeks in this median were not checked against the current '
        + 'metering rate.';
    default:
      return null;
  }
}

// #690 — why the calibration behind a metering-rate transition was withheld.
//
// #688 records a transition whenever the detector qualifies, INCLUDING when
// `cctally quota` withheld its own verdict, so the surface could no longer
// promise a fitted budget that may not exist. The server stamps the status it
// was withheld under onto the row; this turns that machine code into the one
// sentence a person can act on, mirroring the server's own `_LONG_FORM`
// wording for the same code (`bin/_lib_quota_copy.py`) so the dashboard and
// `cctally quota` describe one withholding the same way.
//
// The desktop notification is NOT that surface and must not be assumed to be.
// `_cctally_alerts.py`'s rate-change body reads the raw status code into one
// fixed sentence for every code and never consults `_LONG_FORM`, so it stays
// generic where this file is specific. Making the two agree would mean
// changing the notifier, which is a server change and is not what this file
// does.
//
// Returns null when there is NOTHING to disclose, and reading that null
// correctly is the whole contract. A null `withholding_status` does not mean
// "no evidence": the server stamps the status only on #688's detection-keyed
// withheld path and stamps the other three evidence fields whenever the
// analysis publishes them, so an ORDINARY confirmed transition arrives with a
// null status beside three populated fields. Both cases render the unchanged
// ordinary copy, which is what spec §4.1 requires; the caller must never read
// a null status alone as missing evidence.
//
// The switch carries a REQUIRED fallback branch for the same reason
// `withheldMessage` does: the in-place update path lets an old client meet a
// newer server without reloading the JavaScript, and today exactly one
// `CalibrationStatus` member is admissible here
// (`TRANSITION_PERSISTENCE_PERMITTED_BLOCKING_STATUSES`), so a second one
// really will arrive before this file is next edited. An unheard-of code
// renders generic copy CARRYING the code, never nothing.
export function rateChangeWithheldCopy(
  status: string | null | undefined,
): string | null {
  switch (status) {
    case null:
    case undefined:
    case '':
      return null;
    case 'unsupported-model-mix':
      return 'The calibration was withheld because the models in use sit '
        + 'outside the mix it was fitted over, so there is no fitted budget '
        + 'behind this change.';
    default:
      return `The calibration was withheld (${status}), so there is no `
        + 'fitted budget behind this change.';
  }
}

export function dollarsPerPercentReason(code: string | null | undefined): string {
  switch (code) {
    case 'no_usage_observed':
      return 'No quota usage has been observed in this window, so there is no rate to measure.';
    case null:
    case undefined:
    case '':
      return 'The $ / 1% rate is unavailable for this window.';
    default:
      // An unknown code from a newer server. Say what is true — the rate is
      // withheld — and carry the code so a bug report can name it.
      return `The $ / 1% rate is unavailable for this window (${code}).`;
  }
}

// The focused week can support one estimate without a second pace or a
// dollar rate. The server omits a duplicate projection even at zero pace.
export function focusedForecastNotes(fc: ForecastEnvelope) {
  const detail = fc.explain as {
    current?: { snapshot_count?: number };
    forecast?: { low_confidence_reasons?: string[] };
    rates?: {
      recent_24h_pct_per_hour?: number | null;
      dollars_per_percent?: number | null;
      dollars_per_percent_source?: string | null;
    };
    week?: { remaining_hours?: number };
  } | null;
  const rates = detail?.rates;
  const reasons = detail?.forecast?.low_confidence_reasons;
  const capped = fc.quota?.right_censored;
  let projectionNote: string | undefined;
  if (fc.week_avg_projection_pct == null) {
    // The quota basis row and modal carry the server's specific cause.
    projectionNote = capped
      ? 'Projection withheld because the meter is at its cap.'
      : 'Projection withheld for this cycle.';
  } else if (fc.recent_24h_projection_pct == null) {
    if (capped) {
      projectionNote = 'The meter is at its cap, so recent pace is unavailable.';
    } else if (rates?.recent_24h_pct_per_hour != null) {
      projectionNote = 'The 24h estimate matches the reset projection.';
    } else if (detail?.current?.snapshot_count === 1 || reasons?.includes('no_sample_ge_24h')
      || reasons?.includes('elapsed_hours<24')) {
      projectionNote = 'The 24h estimate needs more history.';
    } else {
      projectionNote = 'No recent pace is available for this cycle.';
    }
  }

  let budgetNote: string | undefined;
  if (fc.budget_100_per_day_usd == null || fc.budget_90_per_day_usd == null) {
    if (capped) {
      budgetNote = 'Daily budgets stop at the quota cap.';
    } else if (rates?.dollars_per_percent == null) {
      budgetNote = rates?.dollars_per_percent_source === 'no_usage_observed'
        ? 'No quota usage yet to calculate a dollar rate.'
        : dollarsPerPercentReason(rates?.dollars_per_percent_source);
    } else if (detail?.week?.remaining_hours === 0) {
      budgetNote = 'No time left in this cycle for a daily budget.';
    } else if (fc.budget_100_per_day_usd != null) {
      budgetNote = 'No headroom left under the 90% cap.';
    }
  }
  return { projectionNote, budgetNote };
}
