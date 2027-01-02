import { fmt } from './fmt';
import { isCountedElsewhere } from './antigravityWeeks';
import { exclusiveWindowSpan, type ResolvedSpan } from './projectWindow';
import { PROVIDER_LABEL } from './providers';
import type { PeriodRow, SourceName } from '../types/envelope';

// #556 S2 §5.2 — what a combined period footer may truthfully say.
//
// Under All, Weekly and Monthly both foot ONE combined cost across two
// providers' independent histories. That figure stays: it is a USD sum, which
// the anti-blend contract permits. What was missing beside it is the range it
// covers and the attribution it is made of — the Weekly footer stated a cost
// spanning twelve Claude subscription weeks plus twelve Codex native cycles
// with neither.
//
// The span is the UNION OF THE TWO DISPLAYED PROVIDER SECTIONS after their
// independent caps, not one provider's extent: the footer describes the rows
// on screen.

export interface ProviderLeg {
  source: SourceName;
  label: string;
  // Null when the provider's read failed and left no rows, or when none of its
  // calls has a price: the footer then has no figure for it, and a zero would
  // state one (#1179).
  cost: number | null;
  /** The cost leaves something out. */
  partial: boolean;
  count: number;
  /** Never read, so its count is not a zero either. */
  unread: boolean;
}

/** The leg's figure as the footers print it. */
export function legCost(leg: ProviderLeg): string {
  if (leg.unread) return 'not read';
  if (leg.cost == null) return leg.count > 0 ? 'no known cost' : 'unavailable';
  return `${leg.partial ? '≥' : ''}${fmt.usd2(leg.cost)}`;
}

type CostedRow = Pick<PeriodRow, 'cost_usd' | 'antigravity' | 'week'>;

/** Some of what this row covers is not in its cost. */
export function costIsPartial(row: CostedRow): boolean {
  // Nothing to price, or its usage is in another row (#1267).
  if (row.antigravity?.calls === 0 || isCountedElsewhere(row.week)) return false;
  return row.cost_usd == null || (row.antigravity?.unpriced_calls ?? 0) > 0;
}

/** The rows' cost, or null when not one of them has any. No rows cost nothing. */
export function knownCost(rows: readonly CostedRow[]): number | null {
  if (rows.length > 0 && rows.every((row) => row.cost_usd == null)) return null;
  return rows.reduce((sum, row) => sum + (row.cost_usd ?? 0), 0);
}

export function providerLegs(
  rows: PeriodRow[],
  sources: readonly SourceName[],
  failed: readonly SourceName[] = [],
  unread: readonly SourceName[] = [],
): ProviderLeg[] {
  return sources.map((source) => {
    const own = rows.filter((row) => row.source === source);
    const missing = failed.includes(source) || unread.includes(source);
    const cost = own.length === 0 && missing ? null : knownCost(own);
    return {
      source, label: PROVIDER_LABEL[source], cost,
      partial: cost == null || own.some(costIsPartial), count: own.length,
      unread: own.length === 0 && unread.includes(source),
    };
  });
}

/**
 * The exact-date span of a WEEKLY set, from the per-row bounds both providers
 * already carry — Claude's `week_start_at` / `week_end_at` and Codex's
 * `start_at` / `end_at`, which `codexPeriodRow` maps onto the same two fields.
 *
 * A row's end is exclusive, so the span ends at the last instant before the
 * latest one: a week that ends at midnight covers nothing of that day (#1267).
 *
 * Null when no displayed row carries both bounds, so a caller states no span
 * rather than half of one.
 */
export function weeklySpan(rows: PeriodRow[]): ResolvedSpan | null {
  let start: number | null = null;
  let end: number | null = null;
  let startIso = '';
  let endIso = '';
  for (const row of rows) {
    const from = row.week_start_at == null ? NaN : Date.parse(row.week_start_at);
    const to = row.week_end_at == null ? NaN : Date.parse(row.week_end_at);
    if (!Number.isNaN(from) && (start == null || from < start)) {
      start = from;
      startIso = row.week_start_at!;
    }
    if (!Number.isNaN(to) && (end == null || to > end)) {
      end = to;
      endIso = row.week_end_at!;
    }
  }
  return exclusiveWindowSpan(startIso, endIso);
}

/**
 * The MONTH-LABEL span of a monthly set — deliberately not exact dates.
 *
 * Monthly rows carry no bounds, and the server's current-month read ends at
 * `now_utc` rather than at the end of the labelled month, so month labels
 * cannot distinguish a partial current month from a complete one. Naming exact
 * dates would assert a boundary the data does not carry. The difference from
 * `weeklySpan` is deliberate and recorded in spec §5.2 so it does not read as
 * an oversight.
 */
export function monthLabelSpan(rows: PeriodRow[]): string | null {
  const labels = rows
    .map((row) => row.label)
    .filter((label): label is string => typeof label === 'string' && label !== '')
    .sort();
  if (labels.length === 0) return null;
  const first = labels[0];
  const last = labels[labels.length - 1];
  return first === last ? first : `${first} – ${last}`;
}
