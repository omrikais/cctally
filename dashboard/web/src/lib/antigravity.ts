import { fmt, type FmtCtx } from './fmt';
import { isHydratingEntry } from '../store/sourceView';
import { isOrdinaryWarning } from './sourceGating';
import type {
  AntigravityCredit,
  AntigravityFigures,
  AntigravityHero,
  AntigravityMilestoneEntry,
  AntigravityModelRow,
  AntigravityPool,
  AntigravityQuotaDomain,
  AntigravityQuotaForecast,
  AntigravityQuotaIdentity,
  AntigravityQuotaSet,
  AntigravitySourceData,
  AntigravityQuotaWindow,
  AntigravitySourceEntry,
  DashboardSelection,
  Envelope,
} from '../types/envelope';

// #1146 — what Antigravity's figures may say. Its own rules, in one place: a
// null is unknown and never zero, a cost with unpriced calls behind it is a
// lower bound, and nothing about a quota pool is added to anything else.

export const POOLS: readonly AntigravityPool[] = ['gemini', 'third-party'];

export const POOL_LABEL: Record<AntigravityPool, string> = {
  gemini: 'Gemini',
  'third-party': 'Third-party',
};

export const TREND_UNAVAILABLE =
  "Not available for Antigravity: local spend can't be matched to one account and quota pool.";
export const NOT_ATTRIBUTED = 'Not attributed to a quota pool';
export const NOT_AVAILABLE = 'Not available for Antigravity';
export const LOCAL_HISTORY = 'Local history on this Mac only.';

type Costed = Pick<AntigravityFigures, 'calls' | 'cost_usd' | 'priced_calls' | 'unpriced_calls'>
  & { models?: readonly AntigravityModelRow[] };

/** Some calls behind this cost have no price, so the real one is higher. */
export function isLowerBound(row: Costed): boolean {
  return row.cost_usd != null && row.unpriced_calls > 0;
}

/** Dollars, with four decimals where two would print a known cost as zero. */
export function usd(value: number | null | undefined): string {
  return value != null && value > 0 && value < 0.005 ? `$${value.toFixed(4)}` : fmt.usd2(value);
}

export function costText(row: Costed): string {
  return `${isLowerBound(row) ? '≥' : ''}${usd(row.cost_usd)}`;
}

function names(
  models: readonly AntigravityModelRow[] | undefined,
  of: 'unpriced_calls' | 'unverified_calls',
): string {
  return (models ?? []).filter((model) => model[of] > 0).map((model) => model.model).join(', ');
}

/** What the cost leaves out, with both counts and the models. */
export function costNote(row: Costed): string | null {
  if (row.unpriced_calls === 0) return null;
  const models = names(row.models, 'unpriced_calls');
  if (row.cost_usd == null) return `No price is known for ${models || 'these calls'}.`;
  return `${row.priced_calls} of ${row.calls} calls have a price.${
    models ? ` Not in the cost: ${models}.` : ''}`;
}

/** What the token total leaves out. */
export function tokenNote(
  row: Pick<AntigravityFigures, 'calls' | 'unverified_calls'>
    & { models?: readonly AntigravityModelRow[] },
): string | null {
  if (row.unverified_calls === 0) return null;
  const models = names(row.models, 'unverified_calls');
  return `${row.calls - row.unverified_calls} of ${row.calls} calls have a verified token total.${
    models ? ` Not in the total: ${models}.` : ''}`;
}

const LANES: ReadonlyArray<[string, keyof AntigravityFigures]> = [
  ['Input', 'input_tokens'],
  ['Cache read', 'cache_read_tokens'],
  ['Cache write', 'cache_creation_tokens'],
  ['Output', 'output_tokens'],
  ['Thinking', 'thinking_tokens'],
  ['Visible output', 'visible_output_tokens'],
];

/** The lanes some call reported. An unreported one is left out, never shown as 0. */
export function reportedLanes(row: AntigravityFigures): Array<[string, number]> {
  return LANES.flatMap(([label, field]) => {
    const value = row[field];
    return value == null ? [] : [[label, value] as [string, number]];
  });
}

/** Known only when every call is verified: an unverified call may count its
 *  cache reads inside its input, so it has no share to give. */
export function cacheReadPercent(row: AntigravityFigures): number | null {
  if (row.unverified_calls > 0 || row.input_tokens == null || row.cache_read_tokens == null) return null;
  const base = row.input_tokens + row.cache_read_tokens + (row.cache_creation_tokens ?? 0);
  return base > 0 ? row.cache_read_tokens / base * 100 : null;
}

// ---- What a view says when there is no figure -----------------------------

/** The server marks commands with backticks, for the terminal. */
export function prose(text: string): string {
  return text.replace(/`/g, '');
}

/** Why the accounting domains are null. */
export function unreadCopy(entry: AntigravitySourceEntry | null | undefined): string {
  if (entry == null || isHydratingEntry(entry)) return 'Reading Antigravity data…';
  const warning = entry.warnings.find((item) => !isOrdinaryWarning(item) && item.domain !== 'quota');
  return warning == null ? 'Reading Antigravity data…' : prose(warning.message);
}

/** The change of a credit, in percentage points. */
export function creditText(credit: AntigravityCredit): string {
  const change = credit.post_percent - credit.prior_percent;
  return `${change > 0 ? '+' : '−'}${Math.abs(change).toFixed(1)}pp`;
}

/** Which part of its window a row is about, as the command line writes it, or
 *  null for a window that no reset split. */
export function partText(
  row: Pick<AntigravityMilestoneEntry, 'segment' | 'end_at' | 'reset_at'>, ctx: FmtCtx,
): string | null {
  const { index, count, opened_by, start_at } = row.segment;
  const cut = Date.parse(row.end_at) < Date.parse(row.reset_at);
  if (opened_by == null && count === 1 && !cut) return null;
  return [
    `segment ${index}`,
    ...(opened_by == null ? [] : [`since ${fmt.datetimeShort(start_at, ctx)}`]),
    ...(cut ? [`until ${fmt.datetimeShort(row.end_at, ctx)}`] : []),
  ].join(' · ');
}

/** An empty panel's sentence. Antigravity's says why, when it can. */
export function emptyCopy(
  env: Envelope | null, selection: DashboardSelection, fallback: string,
): string {
  if (selection !== 'antigravity') return fallback;
  const entry = env?.sources?.antigravity;
  if (entry?.data?.hero == null) return unreadCopy(entry);
  return entry.data.coverage?.state === 'absent'
    ? 'No Antigravity data was found on this Mac.' : fallback;
}

/** What an empty alerts list is waiting for. The page is not told whether the
 *  quota alerts are on. */
export function alertsCopy(budget: AntigravitySourceData['budget'] | null | undefined): string {
  return `Quota alerts, when turned on, appear here. ${budgetAlertsCopy(budget)}`;
}

/** The first thing in the way of a budget alert, or the thresholds it fires
 *  at. */
function budgetAlertsCopy(
  budget: AntigravitySourceData['budget'] | null | undefined,
): string {
  if (budget?.status_unavailable) {
    return 'The Antigravity budget settings could not be read, so no budget alerts fire: cctally budget --vendor antigravity says why.';
  }
  const status = budget?.status;
  if (status == null) {
    return 'Set an Antigravity budget to get budget alerts: cctally budget set <amount> --vendor antigravity';
  }
  if (status.alert_thresholds.length === 0) {
    return 'The Antigravity budget has no alert thresholds, so no budget alerts fire.';
  }
  if (!status.alerts_enabled) return 'Antigravity budget alerts are off. Turn them on in Settings.';
  return `Budget alerts fire when Antigravity's spend crosses ${
    status.alert_thresholds.map((value) => `${value}%`).join(' / ')} of the budget.`;
}

export type SpendState =
  | { kind: 'figure'; text: string; lowerBound: boolean; note: string }
  | { kind: 'withheld' | 'not-counted' | 'none' | 'unread'; text: string; note: string | null };

/** The week's spend. A missing cost says which of four things it means. */
export function weekSpend(entry: AntigravitySourceEntry | null | undefined): SpendState {
  const hero: AntigravityHero | null = entry?.data?.hero ?? null;
  if (hero == null) return { kind: 'unread', text: '—', note: unreadCopy(entry) };
  if (hero.calls === 0) {
    if (!hero.coverage.complete) {
      return {
        kind: 'not-counted', text: 'Not counted',
        note: prose(hero.coverage.notes[0] ?? 'Some local Antigravity data could not be counted.'),
      };
    }
    return {
      kind: 'none', text: '—',
      note: hero.coverage.state === 'absent'
        ? 'No Antigravity data was found on this Mac.'
        : 'No Antigravity activity this week.',
    };
  }
  if (hero.cost_usd == null) return { kind: 'withheld', text: '—', note: costNote(hero) };
  return {
    kind: 'figure', text: usd(hero.cost_usd), lowerBound: isLowerBound(hero),
    note: costNote(hero)
      ?? (hero.coverage.complete ? LOCAL_HISTORY : prose(hero.coverage.notes[0] ?? LOCAL_HISTORY)),
  };
}

// ---- Quota ----------------------------------------------------------------

export function windowOf(
  set: AntigravityQuotaSet, pool: AntigravityPool, minutes: 300 | 10080,
): AntigravityQuotaWindow | null {
  return set.windows.find(
    (item) => item.pool_id === pool && item.window_minutes === minutes) ?? null;
}

export function forecastOf(
  quota: AntigravityQuotaDomain, window: Pick<AntigravityQuotaWindow, 'key'> | null,
): AntigravityQuotaForecast | null {
  return window == null
    ? null : quota.forecasts.find((item) => item.key === window.key) ?? null;
}

/** Which identity a row belongs to; said only when more than one is known. */
export function identityLabel(
  quota: AntigravityQuotaDomain,
  identity: Pick<AntigravityQuotaIdentity, 'profile_key' | 'account_key' | 'account_label'>,
): string | null {
  if (quota.sets.length < 2) return null;
  const set = quota.sets.find((item) => item.profile_key === identity.profile_key
    && (item.account_key ?? null) === (identity.account_key ?? null));
  return set?.label ?? identity.account_label ?? null;
}

/** Why a window has no current percentage, or null when it has one. */
export function windowProblem(window: AntigravityQuotaWindow | null): string | null {
  if (window == null) return 'No reading';
  if (window.used_percent != null) return null;
  switch (window.state) {
    case 'not_applicable': return 'Not part of this plan';
    case 'disabled': return 'Turned off';
    case 'usable':
    case 'absent':
      return window.reading == null ? 'No reading' : 'No reading for this cycle yet';
    default: return "The last reading couldn't be used";
  }
}

/** How long ago a window was read, once that is too long to pass for now. */
export function staleReading(window: AntigravityQuotaWindow | null, nowMs: number): string | null {
  const at = window?.used_percent == null || window.freshness.state !== 'stale'
    ? null : window.freshness.captured_at;
  return at == null ? null : `read ${ageText(at, nowMs)} ago`;
}

/** A week counts in days; a 5-hour window, and a week's last day, in minutes. */
export function countdown(seconds: number): string {
  return seconds < 86_400 ? fmt.hhmm(seconds) : fmt.ddhh(seconds);
}

/** What stands where the countdown would. */
export function resetText(
  window: AntigravityQuotaWindow | null, nowMs: number,
): { lead: string; value: string } | null {
  if (window == null || window.used_percent == null) return null;
  if (window.resets_at == null) return { lead: 'reset time', value: 'unclear' };
  const seconds = Math.max(0, (Date.parse(window.resets_at) - nowMs) / 1000);
  return { lead: 'resets in', value: countdown(seconds) };
}

const FORECAST_PROBLEM: Partial<Record<AntigravityQuotaForecast['status'], string>> = {
  'insufficient-history': 'Needs more readings',
  stale: 'The last reading is too old',
};
const FORECAST_REASON: Record<string, string> = {
  cycle_ended: 'No reading for this cycle yet',
  absent: 'Not in the last reading',
  disabled: 'Turned off',
  not_applicable: 'Not part of this plan',
  reset_ambiguous: 'Reset time unclear',
};

export function forecastProblem(forecast: AntigravityQuotaForecast | null): string | null {
  if (forecast == null) return 'No reading';
  if (forecast.status === 'ok' && forecast.projected_percent != null) return null;
  return (forecast.reason == null ? undefined : FORECAST_REASON[forecast.reason])
    ?? FORECAST_PROBLEM[forecast.status] ?? 'Not available';
}

/** The installation state's own sentence, or how old the last reading is. */
export function quotaNote(quota: AntigravityQuotaDomain, nowMs: number): string | null {
  if (quota.message != null) return prose(quota.message);
  if (quota.installation_state !== 'stale' || quota.last_reading_at == null) return null;
  return `Last quota reading ${ageText(quota.last_reading_at, nowMs)} ago.`;
}

export function ageText(iso: string, nowMs: number): string {
  const minutes = Math.max(0, Math.round((nowMs - Date.parse(iso)) / 60_000));
  if (minutes < 60) return `${minutes}m`;
  const hours = Math.floor(minutes / 60);
  return hours < 48 ? `${hours}h ${minutes % 60}m` : `${Math.floor(hours / 24)}d ${hours % 24}h`;
}

// ---- Calendar dates --------------------------------------------------------

export function localDate(iso: string | null | undefined, tz: string): string {
  return fmt.calendarDateKey(iso, { tz, offsetLabel: '' }) ?? '';
}

export function addDays(date: string, days: number): string {
  const at = new Date(`${date}T00:00:00Z`);
  at.setUTCDate(at.getUTCDate() + days);
  return at.toISOString().slice(0, 10);
}

/** The instant a calendar date starts in `tz`, moved by `offsetMs`. The wire
 *  names a period by its date; everything that prints one reads an instant. */
export function zonedMidnight(date: string, tz: string, offsetMs = 0): string {
  // Midnight is at most 14 hours from UTC midnight, and zones move by quarters.
  const quarter = 900_000;
  const utc = Date.parse(`${date}T00:00:00Z`);
  let low = Math.floor((utc - 15 * 3_600_000) / quarter);
  let high = Math.ceil((utc + 15 * 3_600_000) / quarter);
  while (high - low > 1) {
    const middle = Math.floor((low + high) / 2);
    if (localDate(new Date(middle * quarter).toISOString(), tz) < date) low = middle;
    else high = middle;
  }
  return new Date(high * quarter + offsetMs).toISOString();
}
