import { fmt, plural } from './fmt';
import { usd } from './antigravity';
import type {
  AntigravityAmounts,
  AntigravityRow,
  AntigravityWeekLimit,
  AntigravityWeekly,
  AntigravityWeeklyPool,
  AntigravityWeekRow,
  PeriodRow,
} from '../types/envelope';

// #1267 — Antigravity's two weekly limits reset at different times, and nothing
// about one is added to the other. What the Weekly view says about a limit
// beside its weeks is here, in the words of `cctally antigravity weekly`.

const POOL_NAME: Record<AntigravityWeeklyPool, string> = {
  'gemini-weekly': 'Gemini weekly',
  '3p-weekly': 'Third-party weekly',
};

const COUNTED_ELSEWHERE = 'counted_in_another_section';

// The server's reasons. A newer server can send one that is not here, and a
// reader must never see the code itself.
const NO_OWNER: Record<string, string> = {
  unidentified_model: 'no weekly limit names their model',
  multiple_accounts_spend_unattributed:
    'more than one Antigravity account is recorded and local usage does not name its account',
  profiles_without_account:
    'several profiles without an account are recorded and local usage does not name its profile',
  quota_unreadable: 'Antigravity quota could not be read',
};
const NO_RATE: Record<string, string> = {
  third_party_pricing_unverified: '$/1% is blank because third-party calls have no price.',
  below_one_point: '$/1% is blank because less than 1% was used.',
  unpriced_calls: '$/1% is blank because some calls have no price.',
};
const ELSEWHERE =
  "Local usage is counted in another profile's weeks, because it does not name its profile.";

/** The week's own figures, or null when its usage is not counted in it. */
export function weekFigures(week: AntigravityWeekRow): AntigravityRow | null {
  return week.calls == null || week.models == null ? null : week as AntigravityRow;
}

/** The usage is in no total because of this row: another row has it. */
export function isCountedElsewhere(week: AntigravityWeekRow | undefined): boolean {
  return week?.figures_withheld_reason === COUNTED_ELSEWHERE;
}

/** The percent used. A quota week has a decimal, because 0.8% must not read as
 *  the 1% below which it has no cost of 1%. */
export function usedText(row: Pick<PeriodRow, 'used_pct' | 'week'>): string {
  return row.week == null ? fmt.pct0(row.used_pct) : fmt.pct1(row.used_pct);
}

/** What a week's blank figures mean, one sentence each. */
export function weekNotes(week: AntigravityWeekRow): string[] {
  const notes = [];
  if (isCountedElsewhere(week)) {
    notes.push(ELSEWHERE);
  } else if (weekFigures(week) == null) {
    const reason = NO_OWNER[week.figures_withheld_reason ?? ''];
    notes.push(reason == null
      ? 'The usage of this week is not known.' : `Local usage is in no week, because ${reason}.`);
  }
  const rate = NO_RATE[week.dollars_per_percent_withheld_reason ?? ''];
  return rate == null ? notes : [...notes, rate];
}

/** The rows of each limit, in the order they come in. Rows without a limit
 *  stay together. */
export function byLimit<T extends { week?: AntigravityWeekRow }>(rows: readonly T[]): T[][] {
  const limits = new Map<string | undefined, T[]>();
  for (const row of rows) {
    const own = limits.get(row.week?.limit_key);
    if (own == null) limits.set(row.week?.limit_key, [row]);
    else own.push(row);
  }
  return [...limits.values()];
}

/** A week's start does not identify it here, so its name needs its limit. */
export function severalLimits(rows: readonly { week?: AntigravityWeekRow }[]): boolean {
  return byLimit(rows.filter((row) => row.week != null)).length > 1;
}

function amount(usage: AntigravityAmounts): string {
  return [
    plural(usage.calls, 'call'),
    ...(usage.total_tokens ? [`${fmt.compact(usage.total_tokens)} tokens`] : []),
    ...(usage.cost_usd == null ? [] : [usd(usage.cost_usd)]),
  ].join(' · ');
}

function limitNotes(limit: AntigravityWeekLimit, rows: readonly PeriodRow[]): string[] {
  const unclear = limit.withheld.length;
  return [
    ...(limit.message == null ? [] : [limit.message]),
    ...(limit.outside == null ? [] : [`${amount(limit.outside)} in no week.`]),
    ...(unclear === 0 ? [] : [
      `${plural(unclear, 'quota week')} with an unclear reset time ${unclear === 1 ? 'is' : 'are'} not listed.`]),
    ...(rows.some((row) => isCountedElsewhere(row.week)) ? [ELSEWHERE] : []),
  ];
}

export interface LimitWeeks {
  key: string;
  label: string;
  rows: PeriodRow[];
  notes: string[];
}

/** Each limit with its rows and what they leave out. A limit with neither is
 *  named only with `unused`. */
export function weeksByLimit(
  weekly: AntigravityWeekly | null, rows: readonly PeriodRow[], { unused }: { unused: boolean },
): LimitWeeks[] {
  return (weekly?.limits ?? []).flatMap((limit) => {
    const own = rows.filter((row) => row.week?.limit_key === limit.key);
    const notes = limitNotes(limit, own);
    if (own.length === 0 && notes.length === 0) {
      if (!unused) return [];
      notes.push(limit.state === 'no_history'
        ? 'No quota history and no usage.' : 'No weeks in the last twelve weeks.');
    }
    return [{ key: limit.key, label: limit.label, rows: own, notes }];
  });
}

/** Usage that no limit has. */
export function unassignedNotes(weekly: AntigravityWeekly | null): string[] {
  return (weekly?.unassigned ?? []).map((usage) => {
    const reason = NO_OWNER[usage.reason];
    return `${usage.pool_id == null ? '' : `${POOL_NAME[usage.pool_id]}: `}${amount(usage)} in no week${
      reason == null ? '' : `, because ${reason}`}.`;
  });
}

/** There is a week, or a reason to give for having none. */
export function hasWeeksToShow(weekly: AntigravityWeekly | null): boolean {
  return weekly != null && (weekly.rows.length > 0 || weekly.unassigned.length > 0
    || weeksByLimit(weekly, [], { unused: false }).length > 0);
}
