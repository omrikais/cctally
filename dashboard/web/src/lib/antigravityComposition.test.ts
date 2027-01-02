// #1146 — the failure detected: a total under All that the rows on screen do
// not add up to, or an unknown Antigravity figure that is printed or sorted as
// a measured zero.
import { describe, expect, it } from 'vitest';
import fixture from '../../__tests__/fixtures/envelope.json';
import {
  blocksFooterLegs, presentationBlocks, presentationDailyLegs, presentationDailyRows,
  panelReadState, presentationPeriodRows, presentationProjects,
} from './dashboardPresentation';
import { providerLegs } from './periodFooter';
import {
  makeAntigravityEntry, makeAntigravityEnvelope, makeAntigravityWeek, makeAntigravityWeekly,
  makeRecordedAntigravityData, makeThirdPartyWeek, quotaWeeks, withheldWeek,
  type AntigravityFixtureState,
} from '../test-utils/sourceEnvelope';
import type { AntigravityWeekly, AntigravityWeekRow, Envelope } from '../types/envelope';

function env(state: AntigravityFixtureState, unpriced = false): Envelope {
  const data = makeRecordedAntigravityData();
  if (unpriced) {
    const nothingPriced = { cost_usd: null, priced_calls: 0, unpriced_calls: 4 };
    for (const view of Object.values(data.periods!)) {
      view.rows = view.rows.map((row) => ({ ...row, ...nothingPriced }));
    }
    data.weekly!.rows = data.weekly!.rows.map((row) => ({ ...row, ...nothingPriced }));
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

// #1267 — the failures detected: a week of the wrong limit or with guessed
// bounds, a change against a week that is not the one before, and weeks that
// disappear from All because their calls are older than its other panels.
describe('the quota weeks', () => {
  function withWeeks(
    weekly: AntigravityWeekly, state: AntigravityFixtureState = 'partial',
  ): Envelope {
    const data = { ...makeAntigravityEntry(state).data!, weekly };
    return {
      ...structuredClone(fixture), ...makeAntigravityEnvelope(state, { data }),
    } as unknown as Envelope;
  }
  const rowsOf = (weeks: AntigravityWeekRow[]) =>
    presentationPeriodRows(withWeeks(makeAntigravityWeekly(weeks)), 'antigravity', 'weekly');

  it('takes bounds, percent, rate and the open week from the wire', () => {
    const [row] = rowsOf([makeAntigravityWeek({ is_current: false })]);
    expect(row).toMatchObject({
      label: '04-20', limit_label: 'Gemini weekly', cost_usd: 2.5, used_pct: 34,
      dollar_per_pct: 0.0735, is_current: false,
      week_start_at: '2026-04-20T16:00:00Z', week_end_at: '2026-04-27T16:00:00Z',
    });
  });

  it.each([
    ['the week before', {}, 1],
    ['a gap between them', { end_at: '2026-04-20T15:00:00Z' }, null],
    ['a week of the other limit', { limit_key: 'limit:3p' }, null],
    ['a cost that leaves calls out', { unpriced_calls: 1 }, null],
  ] as const)('compares a cost only with a complete one right before it: %s', (_name, change, delta) => {
    const [newest, older] = quotaWeeks(2, makeAntigravityWeek);
    const rows = rowsOf([{ ...newest!, cost_usd: 5 }, { ...older!, ...change }]);
    expect(rows[0]!.delta_cost_pct).toBe(delta);
  });

  it('tells two weeks that start on one day apart by their time', () => {
    const rows = rowsOf([
      makeAntigravityWeek({ key: 'b', start_at: '2026-04-20T22:12:10Z' }),
      makeAntigravityWeek({ key: 'a', end_at: '2026-04-20T22:12:10Z', is_current: false }),
      makeThirdPartyWeek(),
    ]);
    expect(rows.map((row) => row.label)).toEqual(['04-20 22:12', '04-20 16:00', '04-20']);
  });

  it.each(['antigravity', 'all'] as const)('keeps twelve weeks of each limit (%s)', (view) => {
    const value = withWeeks(makeAntigravityWeekly([
      ...quotaWeeks(13, makeAntigravityWeek), ...quotaWeeks(13, makeThirdPartyWeek)]));
    const rows = presentationPeriodRows(value, view, 'weekly').filter((row) => row.week != null);
    for (const limit of ['limit:gemini', 'limit:3p']) {
      expect(rows.filter((row) => row.week!.limit_key === limit)).toHaveLength(12);
    }
  });

  it('puts the model with the highest cost first, which every bar is measured against', () => {
    const model = makeAntigravityWeek().models![0]!;
    const [row] = rowsOf([makeAntigravityWeek({ cost_usd: 10, models: [
      { ...model, model: 'gemini-a', cost_usd: 1 }, { ...model, model: 'gemini-b', cost_usd: null },
      { ...model, model: 'gemini-c', cost_usd: 9 }] })]);
    expect(row!.models.map((item) => item.model)).toEqual(['gemini-c', 'gemini-a']);
  });

  it('never turns withheld figures into zeros', () => {
    const [row] = rowsOf([makeAntigravityWeek(withheldWeek('counted_in_another_section'))]);
    expect(row).toMatchObject({ cost_usd: null, total_tokens: null, used_pct: 34, models: [] });
    expect(row!.antigravity).toBeUndefined();
  });

  const pending = { state: 'pending', message: 'Being checked.' } as const;
  const unreadable = { state: 'unreadable', message: 'Could not be read.' } as const;
  const usage = { cost_usd: 1, total_tokens: 10, calls: 2 };
  it.each([
    ['weeks of old calls', makeAntigravityWeekly([makeAntigravityWeek()]), true],
    ['a limit that is being checked', makeAntigravityWeekly(
      [], { coverage: makeAntigravityWeekly([makeAntigravityWeek()]).coverage },
      { 'gemini-weekly': pending }), true],
    ['only usage without an owner', makeAntigravityWeekly([], {
      coverage: makeAntigravityWeekly([makeAntigravityWeek()]).coverage,
      unassigned: [{ ...usage, pool_id: null, reason: 'unidentified_model' }],
    }), true],
    ['nothing to show', makeAntigravityWeekly([]), false],
    ['no Antigravity on this Mac, and a quota index that cannot be read', makeAntigravityWeekly(
      [], {}, { 'gemini-weekly': unreadable, '3p-weekly': unreadable }), false],
  ] as const)('decides on its own whether All\'s Weekly has Antigravity: %s', (_name, weekly, shown) => {
    const value = withWeeks(weekly, 'neutral');
    const sources = (panel: 'weekly' | 'monthly') =>
      panelReadState(value, 'all', panel).map((read) => read.source);
    expect(sources('weekly').includes('antigravity')).toBe(shown);
    expect(presentationPeriodRows(value, 'all', 'weekly').some((row) => row.week != null))
      .toBe(shown && weekly.rows.length > 0);
    expect(sources('monthly')).not.toContain('antigravity');
    expect(presentationPeriodRows(value, 'all', 'monthly')
      .some((row) => row.source === 'antigravity')).toBe(false);
  });
});
