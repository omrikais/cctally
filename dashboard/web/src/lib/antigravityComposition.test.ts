// #1146 — the failure detected: a total under All that the rows on screen do
// not add up to, or an unknown Antigravity figure that is printed or sorted as
// a measured zero.
import { describe, expect, it } from 'vitest';
import fixture from '../../__tests__/fixtures/envelope.json';
import {
  blocksFooterLegs, presentationBlocks, presentationDailyLegs, presentationDailyRows,
  presentationPeriodRows, presentationProjects,
} from './dashboardPresentation';
import { providerLegs } from './periodFooter';
import {
  makeAntigravityEnvelope, makeRecordedAntigravityData, type AntigravityFixtureState,
} from '../test-utils/sourceEnvelope';
import type { Envelope } from '../types/envelope';

function env(state: AntigravityFixtureState, unpriced = false): Envelope {
  const data = makeRecordedAntigravityData();
  if (unpriced) {
    const nothingPriced = { cost_usd: null, priced_calls: 0, unpriced_calls: 4 };
    for (const view of Object.values(data.periods!)) {
      view.rows = view.rows.map((row) => ({ ...row, ...nothingPriced }));
    }
    data.projects!.rows = data.projects!.rows.map((row) => ({ ...row, ...nothingPriced }));
  }
  const out = {
    ...structuredClone(fixture),
    ...makeAntigravityEnvelope(state, state === 'partial' ? { data } : undefined),
  } as unknown as Envelope;
  // One shared day, so the merged row has all three parts.
  const claude = out.sources!.claude.data!;
  const day = { ...structuredClone(fixture).daily.rows[0], date: '2026-04-24', label: '04-24' };
  claude.periods.daily_aggregate = { rows: [{ ...day, cost_usd: 3, total_tokens: 100 }] } as never;
  return out;
}

const sum = (values: Array<number | null>) =>
  values.reduce<number>((total, value) => total + (value ?? 0), 0);

type Case = { rows: Array<{ cost: number | null; source?: string }>; legs: Array<number | null> };
const VIEWS: Record<string, (value: Envelope) => Case> = {
  weekly: (value) => {
    const rows = presentationPeriodRows(value, 'all', 'weekly');
    return {
      rows: rows.map((row) => ({ cost: row.cost_usd, source: row.source })),
      legs: providerLegs(rows, ['claude', 'codex', 'antigravity']).map((leg) => leg.cost),
    };
  },
  monthly: (value) => {
    const rows = presentationPeriodRows(value, 'all', 'monthly');
    return {
      rows: rows.map((row) => ({ cost: row.cost_usd, source: row.source })),
      legs: providerLegs(rows, ['claude', 'codex', 'antigravity']).map((leg) => leg.cost),
    };
  },
  daily: (value) => {
    const daily = presentationDailyRows(value, 'all');
    if (daily.state !== 'available') throw new Error(daily.code);
    const legs = presentationDailyLegs(value, '2026-04-24');
    return {
      rows: daily.rows.filter((row) => row.date === '2026-04-24')
        .map((row) => ({ cost: row.cost_usd })),
      legs: legs.map((leg) => leg.row?.cost_usd ?? null),
    };
  },
};

describe('the three-provider sums', () => {
  it.each(Object.entries(VIEWS))('%s rows add up to the parts named beside them', (_name, view) => {
    const { rows, legs } = view(env('partial'));
    expect(legs).toHaveLength(3);
    expect(legs[2]).toBe(2.5);
    expect(sum(rows.map((row) => row.cost))).toBeCloseTo(sum(legs), 9);
  });

  it.each(Object.entries(VIEWS))('%s keeps an unknown cost unknown', (_name, view) => {
    const { legs } = view(env('partial', true));
    expect(legs[2]).toBeNull();
  });

  it('withholds a merged day\'s tokens when a part is not verified', () => {
    const daily = presentationDailyRows(env('partial'), 'all');
    if (daily.state !== 'available') throw new Error(daily.code);
    const row = daily.rows.find((item) => item.date === '2026-04-24')!;
    expect(row.total_tokens).toBeNull();
    expect(row.cost_partial).toBe(true);
  });

  it('ranks a project with no known cost after the priced ones', () => {
    const projects = presentationProjects(env('partial', true), 'all');
    if (projects.state !== 'available') throw new Error(projects.state);
    expect(projects.rows.at(-1)).toMatchObject({ source: 'antigravity', cost: null, pct: null });
    expect(sum(projects.rows.map((row) => row.pct))).toBeCloseTo(100, 6);
  });

  it('never gives a pool window a cost', () => {
    const blocks = presentationBlocks(env('partial'), 'all');
    const own = blocks.find((row) => row.source === 'antigravity')!;
    expect(own.cost_usd).toBeNull();
    expect(own.usedPct).toBe(27.5);
    const legs = blocksFooterLegs(blocks, ['claude', 'codex', 'antigravity']);
    expect(legs[2]).toMatchObject({ source: 'antigravity', count: 1, cost: null });
  });

  it.each(['neutral', 'unavailable'] as const)('leaves Antigravity out while %s', (state) => {
    const value = env(state);
    for (const period of ['weekly', 'monthly'] as const) {
      expect(presentationPeriodRows(value, 'all', period)
        .some((row) => row.source === 'antigravity')).toBe(false);
    }
    expect(presentationDailyLegs(value, '2026-04-24')).toHaveLength(2);
    expect(presentationBlocks(value, 'all').some((row) => row.source === 'antigravity')).toBe(false);
  });
});
