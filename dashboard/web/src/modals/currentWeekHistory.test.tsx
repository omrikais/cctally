// Hero-modal week/cycle history navigation — JSDOM-scoped behaviour
// (stepping, fetch policy, credit divider, embedded keymap suppression,
// Share visibility, vanish). Focus/real-keyboard/scroll are the browser gate.
import { Profiler } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { CurrentWeekModal } from './CurrentWeekModal';
import { _resetForTests, dispatch, updateSnapshot } from '../store/store';
import { installGlobalKeydown, registeredBindings, uninstallGlobalKeydown } from '../store/keymap';
import { clearMilestoneHistoryCacheForTests } from './milestoneHistory';
import codexFixture from '../../__tests__/fixtures/envelope.json';
import { makeHydratingEntry, makeSourceEnvelope, makeSourcesMap } from '../test-utils/sourceEnvelope';
import type { ClaudeAccountWeekEnvelope, Envelope, WeekIndexEntry } from '../types/envelope';

function idxEntry(key: string, opts: Partial<WeekIndexEntry> = {}): WeekIndexEntry {
  return {
    key,
    start_at_utc: null,
    end_at_utc: null,
    label: `Wk ${key}`,
    is_current: false,
    milestone_count: 1,
    block_count: 1,
    segment_count: 1,
    detail_stamp: `st-${key}`,
    ...opts,
  };
}

const INDEX: WeekIndexEntry[] = [
  idxEntry('milestone_cycle:current', { is_current: true, label: 'Jul 18–Jul 25' }),
  idxEntry('milestone_cycle:post-reset', {
    start_at_utc: '2026-07-16T05:00:00Z', end_at_utc: '2026-07-18T05:00:00Z',
    label: 'Jul 15–Jul 17',
  }),
  idxEntry('milestone_cycle:pre-reset', {
    start_at_utc: '2026-07-11T05:00:00Z', end_at_utc: '2026-07-16T05:00:00Z',
    label: 'Jul 10–Jul 15',
  }),
];

function makeEnv(weekIndex: WeekIndexEntry[], generatedAt = '2026-05-18T12:00:00Z'): Envelope {
  return {
    generated_at: generatedAt,
    header: { week_label: 'May 15–22' },
    current_week: {
      used_pct: 20,
      five_hour_pct: null,
      five_hour_resets_in_sec: null,
      spent_usd: 3,
      dollar_per_pct: 0.15,
      reset_at_utc: '2026-05-22T00:00:00Z',
      reset_in_sec: null,
      last_snapshot_age_sec: null,
      milestones: [
        { percent: 1, crossed_at_utc: '2026-05-16T10:00:00Z', cumulative_usd: 1, marginal_usd: 1, five_hour_pct_at_cross: null },
      ],
      freshness: null,
      five_hour_block: null,
      five_hour_milestones: [],
      week_index: weekIndex,
    },
  } as unknown as Envelope;
}

// `makeEnv` publishes no live block, so a current cycle that counts one has a
// CLOSED block, whose detail is fetched on open (#1224). This one has none.
const INDEX_WITHOUT_BLOCKS = INDEX.map((e) => (e.is_current ? { ...e, block_count: 0 } : e));

const HISTORIC_CYCLE_PAYLOAD = {
  source: 'claude',
  key: 'milestone_cycle:post-reset',
  label: 'Jul 16–Jul 18',
  start_at_utc: '2026-07-16T05:00:00Z',
  end_at_utc: '2026-07-18T05:00:00Z',
  is_current: false,
  detail_stamp: 'st-milestone_cycle:post-reset',
  segments: [
    { key: 'milestone_segment:post-reset', milestones: [{ percent: 1, crossed_at_utc: '2026-07-16T10:00:00Z', cumulative_usd: 1, marginal_usd: 1, five_hour_pct_at_cross: null }] },
  ],
  dividers: [],
  blocks: [],
};

const HISTORIC_EMPTY_CYCLE_PAYLOAD = {
  ...HISTORIC_CYCLE_PAYLOAD,
  segments: [],
  blocks: [],
};

function mockFetch(payload: unknown) {
  const spy = vi.fn(async () => ({ ok: true, json: async () => payload }));
  global.fetch = spy as unknown as typeof fetch;
  return spy;
}

beforeEach(() => {
  // An account focus is persisted, so one test's would seed the next.
  localStorage.clear();
  _resetForTests();
  clearMilestoneHistoryCacheForTests();
  dispatch({ type: 'SET_ACTIVE_SOURCE', source: 'claude' });
  dispatch({ type: 'OPEN_MODAL', kind: 'current-week' });
});

afterEach(() => {
  uninstallGlobalKeydown();
  vi.restoreAllMocks();
});

describe('week nav chip', () => {
  it('renders ‹/› and disables the newer step on the current week', () => {
    updateSnapshot(makeEnv(INDEX));
    render(<CurrentWeekModal />);
    const older = screen.getByLabelText('Older cycle') as HTMLButtonElement;
    const newer = screen.getByLabelText('Newer cycle') as HTMLButtonElement;
    expect(older.disabled).toBe(false);
    expect(newer.disabled).toBe(true);
  });
});

describe('fetch policy + reset-defined cycle wire', () => {
  it('fetches one opaque historic cycle and renders only its ledger', async () => {
    const spy = mockFetch(HISTORIC_CYCLE_PAYLOAD);
    updateSnapshot(makeEnv(INDEX));
    render(<CurrentWeekModal />);
    fireEvent.click(screen.getByLabelText('Older cycle'));
    await screen.findByText('Jul 16–Jul 18');
    expect(spy).toHaveBeenCalledWith('/api/milestones/claude/week/milestone_cycle%3Apost-reset');
    expect(screen.queryByText(/CREDIT/)).toBeNull();
  });

  it('uses cycle vocabulary for a historic cycle with no milestones', async () => {
    const spy = mockFetch(HISTORIC_EMPTY_CYCLE_PAYLOAD);
    updateSnapshot(makeEnv(INDEX));
    render(<CurrentWeekModal />);
    fireEvent.click(screen.getByLabelText('Older cycle'));
    await screen.findByText('Jul 16–Jul 18');
    expect(screen.getByText('No milestones recorded this cycle')).toBeTruthy();
    expect(spy).toHaveBeenCalledWith('/api/milestones/claude/week/milestone_cycle%3Apost-reset');
  });

  it('uses cycle vocabulary when a historic cycle cannot load', async () => {
    global.fetch = vi.fn(async () => ({ ok: false, json: async () => ({}) })) as unknown as typeof fetch;
    updateSnapshot(makeEnv(INDEX));
    render(<CurrentWeekModal />);
    fireEvent.click(screen.getByLabelText('Older cycle'));
    expect(await screen.findByText(/Couldn’t load this cycle/)).toBeTruthy();
    expect(screen.queryByText(/Couldn’t load this week/)).toBeNull();
    // The history pill has moved, but the current envelope has not. No
    // percentage, spend, reset, progress or count belongs to the failed cycle.
    for (const id of ['mcw-bignum', 'mcw-spent', 'mcw-dpp', 'mcw-reset', 'mcw-pbar', 'mcw-ms-count']) {
      expect(document.querySelector(`#${id}`)).toBeNull();
    }
  });

  it('does not carry one fetched cycle into the next pending historic cycle', async () => {
    let rejectOlder: ((error: Error) => void) | undefined;
    global.fetch = vi.fn((url: string) => url.includes('pre-reset')
      ? new Promise((_resolve, reject) => { rejectOlder = reject; })
      : Promise.resolve({ ok: true, json: async () => HISTORIC_CYCLE_PAYLOAD })) as unknown as typeof fetch;
    updateSnapshot(makeEnv(INDEX_WITHOUT_BLOCKS));
    render(<CurrentWeekModal />);
    fireEvent.click(screen.getByLabelText('Older cycle'));
    await screen.findByText('Jul 16–Jul 18');
    expect(document.querySelector('#mcw-bignum')).toHaveTextContent('1.0%');

    fireEvent.click(screen.getByLabelText('Older cycle'));
    await waitFor(() => expect(global.fetch).toHaveBeenCalledTimes(2));
    expect(screen.getByText('Loading…')).toBeTruthy();
    expect(document.querySelector('#mcw-bignum')).toBeNull();
    expect(document.querySelector('#mcw-ms-count')).toBeNull();

    await act(async () => { rejectOlder?.(new Error('unavailable')); });
    expect(await screen.findByText(/Couldn’t load this cycle/)).toBeTruthy();
    expect(document.querySelector('#mcw-bignum')).toBeNull();
  });

  it('does NOT fetch on mount for a single-segment current week', () => {
    const spy = mockFetch(HISTORIC_CYCLE_PAYLOAD);
    updateSnapshot(makeEnv(INDEX_WITHOUT_BLOCKS));
    render(<CurrentWeekModal />);
    expect(spy).not.toHaveBeenCalled();
  });
});

describe('keyboard registration (embedded suppression)', () => {
  it('registers arrow bindings in the single-provider variant', () => {
    updateSnapshot(makeEnv(INDEX));
    render(<CurrentWeekModal />);
    const keys = registeredBindings().map((b) => b.key);
    expect(keys).toContain('ArrowUp');
    expect(keys).toContain('ArrowDown');
    expect(keys).toContain('ArrowLeft');
    expect(keys).toContain('ArrowRight');
  });

  it('registers NO arrow bindings in the embedded All variant', () => {
    dispatch({ type: 'SET_ACTIVE_SOURCE', source: 'all' });
    dispatch({ type: 'OPEN_MODAL', kind: 'current-week' });
    updateSnapshot(makeEnv(INDEX));
    render(<CurrentWeekModal />);
    const keys = registeredBindings().map((b) => b.key);
    expect(keys).not.toContain('ArrowLeft');
    expect(keys).not.toContain('ArrowRight');
  });
});

describe('Share visibility + vanish', () => {
  it('hides the Share icon on a historic week', async () => {
    mockFetch(HISTORIC_CYCLE_PAYLOAD);
    updateSnapshot(makeEnv(INDEX));
    render(<CurrentWeekModal />);
    expect(screen.queryByLabelText('Share Current week report')).toBeTruthy();
    fireEvent.click(screen.getByLabelText('Older cycle'));
    await waitFor(() => expect(screen.queryByLabelText('Share Current week report')).toBeNull());
    expect(screen.queryByLabelText('Share Current week report')).toBeNull();
  });

  it('shows a vanished state with return-to-current when the selected key disappears', async () => {
    mockFetch(HISTORIC_CYCLE_PAYLOAD);
    updateSnapshot(makeEnv(INDEX));
    render(<CurrentWeekModal />);
    fireEvent.click(screen.getByLabelText('Older cycle'));
    await screen.findByText('Jul 16–Jul 18');
    // A later snapshot drops the selected cycle from the index.
    const shrunk = [idxEntry('milestone_cycle:current', { is_current: true })];
    act(() => updateSnapshot(makeEnv(shrunk, '2026-05-18T12:05:00Z')));
    await screen.findByText(/no longer available/i);
    fireEvent.click(screen.getByText('Back to current'));
    await waitFor(() => expect(screen.queryByText(/no longer available/i)).toBeNull());
    expect(screen.getByLabelText('Newer cycle')).toBeTruthy();
  });
});

// P1-A — the herobar override (big number / spent / $-per-% / reset) is
// spec §4 tied to HISTORIC weeks only; the CURRENT week's herobar must stay
// envelope-driven (live fractional `used_pct` / `spent_usd`) even while its
// tables render from a fetched detail payload after a block-step.
describe('current-week herobar stays envelope-driven (P1-A)', () => {
  function withHero(env: Envelope, usedPct: number, spentUsd: number): Envelope {
    const cw = env.current_week as unknown as { used_pct: number; spent_usd: number };
    cw.used_pct = usedPct;
    cw.spent_usd = spentUsd;
    return env;
  }

  it('keeps the herobar envelope-driven after a first block-step on a single-segment current week', async () => {
    const payload = {
      source: 'claude', key: 'milestone_cycle:current', label: 'Jul 18–Jul 25',
      start_at_utc: '2026-05-15T00:00:00Z', end_at_utc: '2026-05-22T00:00:00Z',
      is_current: true, detail_stamp: 'st-milestone_cycle:current',
      segments: [{ key: 'milestone_segment:current', milestones: [
        { percent: 5, crossed_at_utc: '2026-05-16T10:00:00Z', cumulative_usd: 2, marginal_usd: 1, five_hour_pct_at_cross: null },
      ] }],
      dividers: [],
      blocks: [
        { five_hour_window_key: 900, block_start_at: '2026-05-16T00:00:00Z', five_hour_resets_at: '2026-05-16T05:00:00Z', final_five_hour_percent: 10, total_cost_usd: 1, crossed_seven_day_reset: false, is_closed: true, milestones: [], credits: [] },
        { five_hour_window_key: 901, block_start_at: '2026-05-16T05:00:00Z', five_hour_resets_at: '2026-05-16T10:00:00Z', final_five_hour_percent: 20, total_cost_usd: 1, crossed_seven_day_reset: false, is_closed: true, milestones: [
          { percent_threshold: 15, reset_event_id: 0, captured_at_utc: '2026-05-16T06:00:00Z', block_cost_usd: 0.5, marginal_cost_usd: 0.5, seven_day_pct_at_crossing: 42 },
        ], credits: [] },
      ],
    };
    mockFetch(payload);
    updateSnapshot(withHero(
      makeEnv([idxEntry('milestone_cycle:current', { is_current: true, segment_count: 1, block_count: 2 }), INDEX[1]]),
      42.7, 3,
    ));
    render(<CurrentWeekModal />);
    fireEvent.click(screen.getByLabelText('Older block'));
    // One action both hydrates the cycle detail and applies the requested
    // direction from the active/default last block.
    await screen.findByText(/Block 1 of 2/);
    // … while the herobar stays envelope-driven.
    expect(document.querySelector('#mcw-bignum .int')?.textContent).toBe('42');
    expect(document.querySelector('#mcw-spent')?.textContent).toContain('3.00');
  });
});

describe('current-period block navigator is immediately complete', () => {
  it('shows the active Claude block position and both boundary controls before fetching detail', () => {
    const spy = mockFetch({});
    const env = makeEnv([
      idxEntry('milestone_cycle:current', {
        is_current: true,
        segment_count: 1,
        block_count: 2,
      }),
      INDEX[1],
    ]);
    env.current_week!.five_hour_block = {
      block_start_at: '2026-05-16T05:00:00Z',
      five_hour_window_key: 901,
      seven_day_pct_at_block_start: 19,
      seven_day_pct_delta_pp: 1,
      crossed_seven_day_reset: false,
      credits: [],
    };
    updateSnapshot(env);
    render(<CurrentWeekModal />);

    expect(screen.getByText('Block 2 of 2')).toBeTruthy();
    expect((screen.getByLabelText('Older block') as HTMLButtonElement).disabled).toBe(false);
    expect((screen.getByLabelText('Newer block') as HTMLButtonElement).disabled).toBe(true);
    expect(spy).not.toHaveBeenCalled();
  });
});

describe('Claude account-owned five-hour navigation (#839)', () => {
  const currentEntry = idxEntry('milestone_cycle:current', {
    is_current: true, segment_count: 2, block_count: 2,
  });
  const makeBlock = (account: 'alice' | 'bob') => ({
    five_hour_window_key: 901,
    account_key: account,
    account_label: account === 'alice' ? 'Alice' : 'Bob',
    block_start_at: '2026-05-16T05:00:00Z',
    five_hour_resets_at: '2026-05-16T10:00:00Z',
    final_five_hour_percent: account === 'alice' ? 7 : 19,
    total_cost_usd: 1,
    crossed_seven_day_reset: false,
    is_closed: false,
    milestones: [{
      percent_threshold: account === 'alice' ? 7 : 19,
      reset_event_id: 0,
      captured_at_utc: '2026-05-16T06:00:00Z',
      block_cost_usd: 1,
      marginal_cost_usd: 1,
      seven_day_pct_at_crossing: 23,
      effective_seven_day_pct_at_crossing: 23,
    }],
    credits: [{
      effective_reset_at_utc: '2026-05-16T06:30:00Z',
      prior_percent: 1,
      post_percent: account === 'alice' ? 5 : 18,
      delta_pp: account === 'alice' ? 4 : 17,
    }],
  });

  // #836 (U1): a scoped detail's `blocks[]` holds only the displayed
  // account's blocks — its own earlier block in the cycle, never another
  // account's block in the same window.
  const makeOlderBlock = (account: 'alice' | 'bob') => ({
    ...makeBlock(account),
    five_hour_window_key: 900,
    block_start_at: '2026-05-16T00:00:00Z',
    five_hour_resets_at: '2026-05-16T05:00:00Z',
    is_closed: true,
    milestones: [{
      percent_threshold: 11,
      reset_event_id: 0,
      captured_at_utc: '2026-05-16T01:00:00Z',
      block_cost_usd: 1,
      marginal_cost_usd: 1,
      seven_day_pct_at_crossing: 12,
      effective_seven_day_pct_at_crossing: 12,
    }],
    credits: [{
      effective_reset_at_utc: '2026-05-16T02:00:00Z',
      prior_percent: 1,
      post_percent: 7,
      delta_pp: 6,
    }],
  });

  it('retains the live block and stream while decorated history loads or fails', async () => {
    let rejectDetail!: (error: Error) => void;
    global.fetch = vi.fn(() => new Promise<Response>((_resolve, reject) => {
      rejectDetail = reject;
    })) as unknown as typeof fetch;
    const env = makeEnv([idxEntry('milestone_cycle:current', {
      is_current: true, segment_count: 1, block_count: 2,
    })]);
    env.current_week!.five_hour_block = {
      five_hour_window_key: 901,
      account_key: 'bob',
      block_start_at: '2026-05-16T05:00:00Z',
      seven_day_pct_at_block_start: 20,
      seven_day_pct_delta_pp: 3,
      crossed_seven_day_reset: false,
      credits: makeBlock('bob').credits,
    };
    env.current_week!.five_hour_milestones = makeBlock('bob').milestones;
    env.current_week!.account_key = 'bob';
    env.current_week!.account_label = 'Bob';
    updateSnapshot(env);
    render(<CurrentWeekModal />);

    // #836 §5.8: the current envelope's weekly rows stay visible while the
    // decorated cycle detail loads; only the block order waits for it.
    expect(document.querySelector('#mcw-table')?.textContent).toContain('1.00');
    expect(screen.queryByText('Loading…')).toBeNull();
    expect(document.querySelector('#mcw-blocknav')?.textContent).toContain('Current block');
    expect(document.querySelector('#mcw-5h-table')?.textContent).toContain('+17pp');
    expect(document.querySelector('#mcw-5h-table')?.textContent).toContain('19');
    await act(async () => rejectDetail(new Error('detail unavailable')));
    // Review F4: the weekly rows come from the envelope, so a failed eager
    // fetch neither hides them nor reports a cycle that did not fail to load.
    await waitFor(() => expect(global.fetch).toHaveBeenCalledTimes(1));
    expect(document.querySelector('#mcw-table')?.textContent).toContain('1.00');
    expect(screen.queryByText(/Couldn’t load this cycle/)).toBeNull();
    expect(document.querySelector('#mcw-blocknav')?.textContent).toContain('Current block');
    expect(document.querySelector('#mcw-5h-table')?.textContent).toContain('+17pp');
    expect(document.querySelector('#mcw-5h-table')?.textContent).toContain('19');
  });

  // Review F4. Every decorated current cycle fetches its detail eagerly. A
  // failed fetch (a network error, or a one-tick 404 when a reset takes effect
  // between the envelope and the request) must not hide weekly rows that come
  // from the envelope; when the rows come from the detail the error stands.
  it.each([
    ['a network error', 1, false],
    ['a one-tick 404', 1, false],
    ['a network error', 2, true],
    ['a one-tick 404', 2, true],
  ] as const)(
    'a failed eager decorated detail (%s, %i segments) shows the error only when the rows come from it',
    async (failure, segments, expectError) => {
      global.fetch = vi.fn(async () => {
        if (failure === 'a network error') throw new Error('detail unavailable');
        return { ok: false, status: 404, json: async () => ({ error: 'unknown_key' }) };
      }) as unknown as typeof fetch;
      const env = makeEnv([idxEntry('milestone_cycle:current', {
        is_current: true, segment_count: segments, block_count: 1,
      })]);
      env.current_week!.account_key = 'bob';
      env.current_week!.account_label = 'Bob';
      updateSnapshot(env);
      render(<CurrentWeekModal />);
      await waitFor(() => expect(global.fetch).toHaveBeenCalledTimes(1));
      // Let the failed request settle into the navigator's state.
      await act(async () => { await new Promise((r) => setTimeout(r, 20)); });
      if (expectError) {
        await waitFor(() => expect(screen.getByText(/Couldn’t load this cycle/)).toBeTruthy());
        expect(document.querySelector('#mcw-table')).toBeNull();
      } else {
        await waitFor(() => expect(screen.queryByText('Loading…')).toBeNull());
        expect(screen.queryByText(/Couldn’t load this cycle/)).toBeNull();
        expect(document.querySelector('#mcw-table')?.textContent).toContain('1.00');
      }
    },
  );

  it('fetches a decorated single-segment cycle for the displayed account before assuming the live block is last', async () => {
    const entry = idxEntry('milestone_cycle:current', {
      is_current: true, segment_count: 1, block_count: 2,
    });
    const fetchSpy = mockFetch({
      source: 'claude', key: entry.key, label: 'May 15–22',
      start_at_utc: '2026-05-15T00:00:00Z', end_at_utc: '2026-05-22T00:00:00Z',
      is_current: true, detail_stamp: entry.detail_stamp,
      segments: [], dividers: [], blocks: [makeOlderBlock('bob'), makeBlock('bob')],
    });
    const env = makeEnv([entry]);
    env.current_week!.account_key = 'bob';
    env.current_week!.account_label = 'Bob';
    env.current_week!.five_hour_block = {
      five_hour_window_key: 901,
      account_key: 'bob',
      block_start_at: '2026-05-16T05:00:00Z',
      seven_day_pct_at_block_start: 20,
      seven_day_pct_delta_pp: 3,
      crossed_seven_day_reset: false,
      credits: makeBlock('bob').credits,
    };
    updateSnapshot(env);
    render(<CurrentWeekModal />);

    await waitFor(() => expect(screen.getByText('Block 2 of 2')).toBeTruthy());
    expect(fetchSpy).toHaveBeenCalledTimes(1);
    expect(fetchSpy).toHaveBeenCalledWith('/api/milestones/claude/week/milestone_cycle%3Acurrent?account=bob');
    expect((screen.getByLabelText('Older block') as HTMLButtonElement).disabled).toBe(false);
    expect((screen.getByLabelText('Newer block') as HTMLButtonElement).disabled).toBe(true);
    fireEvent.click(screen.getByLabelText('Older block'));
    await waitFor(() => expect(screen.getByText('Block 1 of 2')).toBeTruthy());
    expect(document.querySelector('#mcw-5h-table')?.textContent).toContain('+6pp');
  });

  // #836 spec §3 "Consequence": under U1 the scoped detail holds only the
  // displayed account's blocks, so the navigator no longer steps into another
  // account's block in the same window (#839 had exercised that step). It
  // walks the account's own blocks, borrows the live stream only for the live
  // block, and renders every other block from its own rows.
  it('steps only the displayed account’s blocks from the scoped detail', async () => {
    const fetchSpy = mockFetch({
      source: 'claude', key: currentEntry.key, label: 'May 15–22',
      start_at_utc: '2026-05-15T00:00:00Z', end_at_utc: '2026-05-22T00:00:00Z',
      is_current: true, detail_stamp: currentEntry.detail_stamp,
      segments: [], dividers: [], blocks: [makeOlderBlock('bob'), makeBlock('bob')],
    });
    const env = makeEnv([currentEntry]);
    env.current_week!.account_key = 'bob';
    env.current_week!.account_label = 'Bob';
    env.current_week!.five_hour_block = {
      five_hour_window_key: 901,
      account_key: 'bob',
      block_start_at: '2026-05-16T05:00:00Z',
      seven_day_pct_at_block_start: 20,
      seven_day_pct_delta_pp: 3,
      crossed_seven_day_reset: false,
      credits: makeBlock('bob').credits,
    };
    env.current_week!.five_hour_milestones = makeBlock('bob').milestones;
    updateSnapshot(env);
    render(<CurrentWeekModal />);

    await waitFor(() => expect(screen.getByText('Block 2 of 2')).toBeTruthy());
    expect(fetchSpy).toHaveBeenCalledWith('/api/milestones/claude/week/milestone_cycle%3Acurrent?account=bob');
    expect(document.querySelector('#mcw-5h-table')?.textContent).toContain('+17pp');
    fireEvent.click(screen.getByLabelText('Older block'));
    await waitFor(() => expect(screen.getByText('Block 1 of 2')).toBeTruthy());
    const olderTable = document.querySelector('#mcw-5h-table')!;
    expect(olderTable.textContent).toContain('+6pp');
    expect(olderTable.textContent).toContain('11');
    expect(olderTable.textContent).not.toContain('+17pp');
    expect((screen.getByLabelText('Older block') as HTMLButtonElement).disabled).toBe(true);
    expect(screen.queryByText('Alice')).toBeNull();
  });

  it('does not substitute an unqualified legacy live stream into a qualified block', async () => {
    mockFetch({
      source: 'claude', key: currentEntry.key, label: 'May 15–22',
      start_at_utc: '2026-05-15T00:00:00Z', end_at_utc: '2026-05-22T00:00:00Z',
      is_current: true, detail_stamp: currentEntry.detail_stamp,
      segments: [], dividers: [], blocks: [makeBlock('bob')],
    });
    const env = makeEnv([currentEntry]);
    env.current_week!.five_hour_block = {
      five_hour_window_key: 901,
      block_start_at: '2026-05-16T05:00:00Z',
      seven_day_pct_at_block_start: 20,
      seven_day_pct_delta_pp: 3,
      crossed_seven_day_reset: false,
      credits: [{ ...makeBlock('bob').credits[0], delta_pp: 88 }],
    };
    updateSnapshot(env);
    render(<CurrentWeekModal />);
    await waitFor(() => expect(screen.getByText('Bob')).toBeTruthy());
    expect(document.querySelector('#mcw-5h-table')?.textContent).toContain('+17pp');
    expect(document.querySelector('#mcw-5h-table')?.textContent).not.toContain('88pp');
  });
});

// #836 — on a decorated store (two or more real Claude accounts) the envelope
// names the displayed account (`current_week.account_key/account_label`), and
// the modal's navigator, every cycle detail and the weekly section belong to
// that account alone (U1, U2). Cycle keys and stamps can be identical across
// accounts — shared subscription-week boundaries — so nothing keyed on the
// cycle alone may carry one account's detail into the other's view.
describe('#836 — the decorated Claude navigator is the displayed account’s', () => {
  const ALICE = 'a'.repeat(32);
  const BOB = 'b'.repeat(32);
  const qualified = (key: string, account: string) =>
    `/api/milestones/claude/week/${encodeURIComponent(key)}?account=${account}`;

  function accountEnv(
    account: string | null,
    label: string | null,
    opts: { index?: WeekIndexEntry[]; liveBlock?: boolean; weeklyUsd?: number } = {},
  ): Envelope {
    const env = makeEnv(opts.index ?? INDEX);
    const cw = env.current_week!;
    if (account != null) cw.account_key = account;
    if (label != null) cw.account_label = label;
    const usd = opts.weeklyUsd ?? 1;
    cw.milestones = [
      { percent: 1, crossed_at_utc: '2026-05-16T10:00:00Z', cumulative_usd: usd, marginal_usd: usd, five_hour_pct_at_cross: null },
    ];
    if (opts.liveBlock ?? true) {
      cw.five_hour_block = {
        five_hour_window_key: 901,
        ...(account != null ? { account_key: account, account_label: label ?? undefined } : {}),
        block_start_at: '2026-05-16T05:00:00Z',
        seven_day_pct_at_block_start: 20,
        seven_day_pct_delta_pp: 3,
        crossed_seven_day_reset: false,
        credits: [],
      };
    }
    return env;
  }

  function cyclePayload(
    key: string,
    account: string,
    label: string,
    opts: { usd?: number; stamp?: string; effective?: number | null } = {},
  ) {
    const usd = opts.usd ?? 5;
    return {
      source: 'claude', key, label: 'Jul 16–Jul 18',
      start_at_utc: '2026-07-16T05:00:00Z', end_at_utc: '2026-07-18T05:00:00Z',
      is_current: key === 'milestone_cycle:current',
      detail_stamp: opts.stamp ?? `st-${key}`,
      segments: [{ key: `seg-${key}`, milestones: [
        { percent: 9, crossed_at_utc: '2026-07-16T10:00:00Z', cumulative_usd: usd, marginal_usd: usd, five_hour_pct_at_cross: null },
      ] }],
      dividers: [],
      blocks: [{
        five_hour_window_key: 901,
        account_key: account,
        account_label: label,
        block_start_at: '2026-05-16T05:00:00Z',
        five_hour_resets_at: '2026-05-16T10:00:00Z',
        final_five_hour_percent: 30,
        total_cost_usd: 2,
        crossed_seven_day_reset: false,
        is_closed: false,
        milestones: [{
          percent_threshold: 30,
          reset_event_id: 0,
          captured_at_utc: '2026-05-16T06:00:00Z',
          block_cost_usd: 2,
          marginal_cost_usd: 1,
          seven_day_pct_at_crossing: 42,
          effective_seven_day_pct_at_crossing: opts.effective === undefined ? 31 : opts.effective,
        }],
        credits: [],
      }],
    };
  }

  // Requests that settle only when the test says so, so a response can be made
  // to arrive after the account it was asked for is no longer displayed.
  function deferredFetch() {
    const pending: Array<{
      url: string;
      succeed: (payload: unknown) => void;
      fail: (status: number) => void;
    }> = [];
    const spy = vi.fn((url: string) => new Promise((resolve) => {
      pending.push({
        url,
        succeed: (payload) => resolve({ ok: true, json: async () => payload }),
        fail: (status) => resolve({ ok: false, status, json: async () => ({ code: 'unknown_key' }) }),
      });
    }));
    global.fetch = spy as unknown as typeof fetch;
    return { spy, pending };
  }

  const badgeLabels = () => Array.from(
    document.querySelectorAll('#mcw-badges .mcw-ms-sub'),
  ).map((n) => n.textContent);

  // U2: the existing display label beside the cycle pill, in the block row's
  // quiet sub-text style — with or without a live block, and on the no-index
  // pill path; absent on an undecorated payload.
  for (const c of [
    { name: 'with a live block', liveBlock: true, index: INDEX },
    { name: 'without a live block', liveBlock: false, index: INDEX },
    { name: 'on the no-index pill path', liveBlock: false, index: [] as WeekIndexEntry[] },
  ]) {
    it(`names the displayed account beside the cycle pill ${c.name}`, () => {
      mockFetch(cyclePayload('milestone_cycle:current', ALICE, 'Alice'));
      updateSnapshot(accountEnv(ALICE, 'Alice', { liveBlock: c.liveBlock, index: c.index }));
      render(<CurrentWeekModal />);
      expect(document.querySelector('#mcw-week-pill')).not.toBeNull();
      expect(badgeLabels()).toEqual(['Alice']);
    });
  }

  it('adds no account label on an undecorated payload', () => {
    mockFetch(HISTORIC_CYCLE_PAYLOAD);
    updateSnapshot(accountEnv(null, null));
    render(<CurrentWeekModal />);
    expect(badgeLabels()).toEqual([]);
  });

  it('walks older and newer through the displayed account’s cycles only', async () => {
    const spy = vi.fn(async (url: string) => {
      const key = decodeURIComponent(url.split('/week/')[1].split('?')[0]);
      return { ok: true, json: async () => cyclePayload(key, ALICE, 'Alice', { usd: key.includes('pre') ? 7.77 : 5.55 }) };
    });
    global.fetch = spy as unknown as typeof fetch;
    updateSnapshot(accountEnv(ALICE, 'Alice'));
    render(<CurrentWeekModal />);
    await waitFor(() => expect(spy).toHaveBeenCalledWith(qualified('milestone_cycle:current', ALICE)));

    fireEvent.click(screen.getByLabelText('Older cycle'));
    await waitFor(() => expect(document.querySelector('#mcw-table')?.textContent).toContain('5.55'));
    expect(spy).toHaveBeenLastCalledWith(qualified('milestone_cycle:post-reset', ALICE));
    fireEvent.click(screen.getByLabelText('Older cycle'));
    await waitFor(() => expect(document.querySelector('#mcw-table')?.textContent).toContain('7.77'));
    expect(spy).toHaveBeenLastCalledWith(qualified('milestone_cycle:pre-reset', ALICE));
    fireEvent.click(screen.getByLabelText('Newer cycle'));
    await waitFor(() => expect(document.querySelector('#mcw-table')?.textContent).toContain('5.55'));
    for (const [url] of spy.mock.calls) expect(url).toMatch(new RegExp(`\\?account=${ALICE}$`));
    expect(badgeLabels()).toEqual(['Alice']);
  });

  it('renders a current observation-gap cycle from the displayed account’s detail', async () => {
    const spy = mockFetch({
      ...HISTORIC_GAP_PAYLOAD,
      key: 'milestone_cycle:current',
      is_current: true,
      detail_stamp: 'st-milestone_cycle:current',
    });
    updateSnapshot(accountEnv(BOB, 'Bob', {
      liveBlock: false,
      index: [
        idxEntry('milestone_cycle:current', { is_current: true, segment_count: 1, has_observation_gap: true }),
        INDEX[1],
      ],
    }));
    render(<CurrentWeekModal />);
    await waitFor(() => expect(document.getElementById('mcw-gap-notes')).not.toBeNull());
    expect(spy).toHaveBeenCalledWith(qualified('milestone_cycle:current', BOB));
    const cells = Array.from(document.querySelectorAll('#mcw-table .m-marginal'))
      .map((el) => (el.textContent ?? '').trim());
    expect(cells.filter((cell) => cell === 'observation gap')).toHaveLength(3);
  });

  it('shows the new account’s current cycle on the first render after an account flip', async () => {
    const { spy, pending } = deferredFetch();
    updateSnapshot(accountEnv(ALICE, 'Alice', { weeklyUsd: 1.11 }));
    const commits: string[] = [];
    render(
      <Profiler id="cw" onRender={() => { commits.push(document.body.textContent ?? ''); }}>
        <CurrentWeekModal />
      </Profiler>,
    );
    await waitFor(() => expect(pending).toHaveLength(1));
    await act(async () => pending[0].succeed(cyclePayload('milestone_cycle:current', ALICE, 'Alice')));
    fireEvent.click(screen.getByLabelText('Older cycle'));
    await waitFor(() => expect(pending).toHaveLength(2));
    expect(pending[1].url).toBe(qualified('milestone_cycle:post-reset', ALICE));
    await act(async () => pending[1].succeed(cyclePayload('milestone_cycle:post-reset', ALICE, 'Alice', { usd: 9.99 })));
    await waitFor(() => expect(document.querySelector('#mcw-table')?.textContent).toContain('9.99'));

    // Bob's index carries the very same keys and stamps as Alice's.
    commits.length = 0;
    act(() => { updateSnapshot(accountEnv(BOB, 'Bob', { weeklyUsd: 2.22 })); });
    expect(commits.length).toBeGreaterThan(0);
    for (const text of commits) {
      expect(text).toContain('Current Cycle — per-percent milestones');
      expect(text).not.toContain('9.99');
      expect(text).not.toContain('Alice');
      expect(text).not.toContain('Couldn’t load this cycle');
    }
    // Bob's envelope rows are visible while his own detail loads.
    expect(document.querySelector('#mcw-table')?.textContent).toContain('2.22');
    expect(badgeLabels()).toEqual(['Bob']);
    await waitFor(() => expect(spy).toHaveBeenLastCalledWith(qualified('milestone_cycle:current', BOB)));
  });

  it('keeps the selection when only the account label changes', async () => {
    const spy = vi.fn(async (url: string) => {
      const key = decodeURIComponent(url.split('/week/')[1].split('?')[0]);
      return { ok: true, json: async () => cyclePayload(key, ALICE, 'Alice', { usd: 5.55 }) };
    });
    global.fetch = spy as unknown as typeof fetch;
    updateSnapshot(accountEnv(ALICE, 'Alice'));
    render(<CurrentWeekModal />);
    fireEvent.click(screen.getByLabelText('Older cycle'));
    await waitFor(() => expect(document.querySelector('#mcw-table')?.textContent).toContain('5.55'));
    const calls = spy.mock.calls.length;
    act(() => { updateSnapshot(accountEnv(ALICE, 'Alice (work)')); });
    expect(document.querySelector('#mcw-table')?.textContent).toContain('5.55');
    expect(document.body.textContent).toContain('Cycle — per-percent milestones');
    expect(document.body.textContent).not.toContain('Current Cycle — per-percent milestones');
    expect(badgeLabels()).toEqual(['Alice (work)']);
    expect(spy.mock.calls.length).toBe(calls);
  });

  for (const outcome of ['success', 'error'] as const) {
    it(`ignores a late ${outcome} for the account that is no longer displayed`, async () => {
      const { pending } = deferredFetch();
      updateSnapshot(accountEnv(ALICE, 'Alice', { weeklyUsd: 1.11 }));
      render(<CurrentWeekModal />);
      await waitFor(() => expect(pending).toHaveLength(1));
      expect(pending[0].url).toBe(qualified('milestone_cycle:current', ALICE));

      act(() => { updateSnapshot(accountEnv(BOB, 'Bob', { weeklyUsd: 2.22 })); });
      await act(async () => {
        if (outcome === 'success') pending[0].succeed(cyclePayload('milestone_cycle:current', ALICE, 'Alice'));
        else pending[0].fail(404);
      });
      expect(screen.queryByText('Alice')).toBeNull();
      expect(screen.queryByText(/Couldn’t load this cycle/)).toBeNull();
      expect(document.querySelector('#mcw-blocknav')?.textContent).toContain('Current block');
      expect(document.querySelector('#mcw-table')?.textContent).toContain('2.22');

      await waitFor(() => expect(pending).toHaveLength(2));
      expect(pending[1].url).toBe(qualified('milestone_cycle:current', BOB));
      await act(async () => pending[1].succeed(cyclePayload('milestone_cycle:current', BOB, 'Bob')));
      await waitFor(() => expect(screen.getByText('Block 1 of 1')).toBeTruthy());
      expect(document.querySelector('#mcw-blocknav')?.textContent).toContain('Bob');
      expect(screen.queryByText('Alice')).toBeNull();
    });
  }

  // S1 (#834) stays effective-only on the scoped detail, and a stamp change
  // refetches: a crossing whose weekly join became unavailable renders `—`,
  // never the earlier effective value and never the raw one.
  it('refetches on a stamp change and renders — for a now-unavailable crossing', async () => {
    let effective: number | null = 31;
    const spy = vi.fn(async (url: string) => {
      const key = decodeURIComponent(url.split('/week/')[1].split('?')[0]);
      return { ok: true, json: async () => cyclePayload(key, ALICE, 'Alice', { effective }) };
    });
    global.fetch = spy as unknown as typeof fetch;
    updateSnapshot(accountEnv(ALICE, 'Alice'));
    render(<CurrentWeekModal />);
    fireEvent.click(screen.getByLabelText('Older cycle'));
    await waitFor(() => expect(document.querySelector('#mcw-5h-table')).not.toBeNull());
    const cellsOf = () => Array.from(document.querySelectorAll('#mcw-5h-table .m-fh')).map((n) => n.textContent);
    expect(cellsOf()).toEqual(['31%']);
    expect(document.querySelector('#mcw-5h-table')?.textContent).not.toContain('42%');

    effective = null;
    const restamped = INDEX.map((e) => e.key === 'milestone_cycle:post-reset' ? { ...e, detail_stamp: 'st-moved' } : e);
    act(() => { updateSnapshot(accountEnv(ALICE, 'Alice', { index: restamped })); });
    await waitFor(() => expect(cellsOf()).toEqual(['—']));
    expect(document.querySelector('#mcw-5h-table')?.textContent).not.toContain('42%');
    expect(spy).toHaveBeenLastCalledWith(qualified('milestone_cycle:post-reset', ALICE));
  });

  // #960 — the same navigator under an account FOCUS. The owner's envelope is
  // Alice's in every frame and never moves: only the focus does. A modal that
  // reads `env.current_week` therefore shows Alice's 20% / $1.11 for Bob.
  describe('under an account focus (#960)', () => {
    const PAST = INDEX.slice(1);

    const child = (
      account: string, label: string, over: Record<string, unknown>,
    ): ClaudeAccountWeekEnvelope => ({
      state: 'available',
      account_label: label,
      week_label: `${label} week`,
      current_week: {
        ...accountEnv(account, label, { weeklyUsd: over.weeklyUsd as number }).current_week!,
        ...over,
      },
    });
    const ended = (label: string, week_index: WeekIndexEntry[]): ClaudeAccountWeekEnvelope => ({
      state: 'no_current_reading', account_label: label, week_label: null, current_week: null, week_index,
    });

    function twoAccountEnv(
      bob: ClaudeAccountWeekEnvelope = child(BOB, 'Bob', {
        used_pct: 47, spent_usd: 9, five_hour_pct: 50, weeklyUsd: 2.22,
      }),
    ): Envelope {
      const slice = makeSourceEnvelope();
      (slice.sources.claude.data as unknown as { accounts: unknown }).accounts = [
        { accountKey: ALICE, label: 'Alice' }, { accountKey: BOB, label: 'Bob' },
      ];
      return {
        ...accountEnv(ALICE, 'Alice', { weeklyUsd: 1.11 }),
        claude_current_weeks: {
          [ALICE]: child(ALICE, 'Alice', { used_pct: 20, weeklyUsd: 1.11 }),
          [BOB]: bob,
        },
        ...slice,
      } as Envelope;
    }

    const focus = (account: string) => act(() => dispatch({
      type: 'SET_ACCOUNT_FOCUS', source: 'claude', slot: 'provider', account,
    }));
    const text = () => document.body.textContent ?? '';
    const shareButton = () => screen.queryByRole('button', { name: /share/i });

    it('shows the focused account’s cycle, its live 5h percent and its history', async () => {
      const { spy } = deferredFetch();
      updateSnapshot(twoAccountEnv());
      focus(BOB);
      render(<CurrentWeekModal />);
      expect(document.querySelector('#mcw-week-pill')?.textContent).toBe('Bob week');
      expect(badgeLabels()).toEqual(['Bob']);
      expect(document.querySelector('#mcw-bignum')?.textContent).toBe('47.0%');
      expect(document.querySelector('#mcw-spent')?.textContent).toBe('$9.00');
      // 50% need not have crossed an integer threshold in the retained rows.
      expect(document.querySelector('#mcw-five-hour')?.textContent).toBe('50%');
      expect(document.querySelector('#mcw-table')?.textContent).toContain('2.22');
      expect(shareButton()).not.toBeNull();
      await waitFor(() => expect(spy).toHaveBeenCalledWith(qualified('milestone_cycle:current', BOB)));
      // Under All accounts the owner's labelled card stays, without the 5h.
      focus('all');
      expect(badgeLabels()).toEqual(['Alice']);
      expect(document.querySelector('#mcw-bignum')?.textContent).toBe('20.0%');
      expect(document.querySelector('#mcw-five-hour')).toBeNull();
    });

    it('starts the switched-to account on its own current cycle in the same render', async () => {
      const { pending } = deferredFetch();
      updateSnapshot(twoAccountEnv());
      focus(ALICE);
      const commits: string[] = [];
      render(
        <Profiler id="cw" onRender={() => { commits.push(text()); }}>
          <CurrentWeekModal />
        </Profiler>,
      );
      await waitFor(() => expect(pending).toHaveLength(1));
      fireEvent.click(screen.getByLabelText('Older cycle'));
      await waitFor(() => expect(pending).toHaveLength(2));
      await act(async () => pending[1].succeed(
        cyclePayload('milestone_cycle:post-reset', ALICE, 'Alice', { usd: 9.99 })));
      await waitFor(() => expect(text()).toContain('9.99'));

      // Bob's index carries the very same keys and stamps as Alice's.
      commits.length = 0;
      focus(BOB);
      expect(commits.length).toBeGreaterThan(0);
      for (const commit of commits) {
        expect(commit).toContain('Current Cycle — per-percent milestones');
        expect(commit).toContain('47.0%');
        expect(commit).not.toContain('9.99');
        expect(commit).not.toContain('Alice');
      }
      // Returning to Alice does not revive the cycle she was left on.
      focus(ALICE);
      expect(document.querySelector('#mcw-bignum')?.textContent).toBe('20.0%');
      expect(text()).not.toContain('9.99');
    });

    // All accounts shows the owner, Alice. Focusing Alice names the same
    // account in another mode, and must not inherit where that mode was left.
    it('resets when only the focus mode changes', async () => {
      const { pending } = deferredFetch();
      updateSnapshot(twoAccountEnv());
      render(<CurrentWeekModal />);
      fireEvent.click(screen.getByLabelText('Older cycle'));
      expect(text()).not.toContain('Current Cycle');
      await waitFor(() => expect(pending.length).toBeGreaterThan(0));
      focus(ALICE);
      expect(text()).toContain('Current Cycle — per-percent milestones');
    });

    for (const outcome of ['success', 'error'] as const) {
      it(`discards a late ${outcome} for the account that lost the focus`, async () => {
        const { pending } = deferredFetch();
        updateSnapshot(twoAccountEnv());
        focus(ALICE);
        render(<CurrentWeekModal />);
        await waitFor(() => expect(pending).toHaveLength(1));
        expect(pending[0].url).toBe(qualified('milestone_cycle:current', ALICE));
        focus(BOB);
        await act(async () => {
          if (outcome === 'success') pending[0].succeed(cyclePayload('milestone_cycle:current', ALICE, 'Alice'));
          else pending[0].fail(404);
        });
        expect(text()).not.toContain('Alice');
        expect(text()).not.toContain('Couldn’t load');
        expect(document.querySelector('#mcw-blocknav')?.textContent).toContain('Current block');
        expect(pending[1].url).toBe(qualified('milestone_cycle:current', BOB));
        await act(async () => pending[1].succeed(cyclePayload('milestone_cycle:current', BOB, 'Bob')));
        await waitFor(() => expect(screen.getByText('Block 1 of 1')).toBeTruthy());
        expect(document.querySelector('#mcw-blocknav')?.textContent).toContain('Bob');
      });
    }

    it('keeps the selected cycle when only the focused label changes', () => {
      deferredFetch();
      updateSnapshot(twoAccountEnv());
      focus(BOB);
      render(<CurrentWeekModal />);
      fireEvent.click(screen.getByLabelText('Older cycle'));
      act(() => updateSnapshot(twoAccountEnv(child(BOB, 'Bob (home)', { used_pct: 47, weeklyUsd: 2.22 }))));
      expect(badgeLabels()).toEqual(['Bob (home)']);
      expect(text()).not.toContain('Current Cycle');
    });

    // The failure detected: an account whose week ended either shows a figure
    // (the ended week's or Alice's) as current, or strands its history.
    it('steps from the unavailable position into the past cycles and back', async () => {
      const { pending } = deferredFetch();
      installGlobalKeydown();
      updateSnapshot(twoAccountEnv(ended('Bob', PAST)));
      focus(BOB);
      render(<CurrentWeekModal />);
      const atUnavailable = () => {
        expect(document.querySelector('#mcw-week-pill')?.textContent).toBe('no current reading');
        expect(badgeLabels()).toEqual(['Bob']);
        expect(screen.getByText('No current reading for Bob. Past cycles are still available.')).toBeTruthy();
        for (const id of ['mcw-bignum', 'mcw-spent', 'mcw-table', 'mcw-empty', 'mcw-blocknav', 'mcw-5h-table']) {
          expect(document.querySelector(`#${id}`)).toBeNull();
        }
        expect(shareButton()).toBeNull();
        expect(screen.getByLabelText<HTMLButtonElement>('Newer cycle').disabled).toBe(true);
      };
      atUnavailable();
      expect(pending).toHaveLength(0);

      fireEvent.click(screen.getByLabelText('Older cycle'));
      await waitFor(() => expect(pending).toHaveLength(1));
      // The NEWEST past cycle, not the one before it.
      expect(pending[0].url).toBe(qualified('milestone_cycle:post-reset', BOB));
      await act(async () => pending[0].succeed(cyclePayload('milestone_cycle:post-reset', BOB, 'Bob', { usd: 4.44 })));
      await waitFor(() => expect(text()).toContain('4.44'));
      expect(text()).not.toContain('No current reading');
      fireEvent.click(screen.getByLabelText('Newer cycle'));
      atUnavailable();

      fireEvent.keyDown(document, { key: 'ArrowLeft' });
      fireEvent.keyDown(document, { key: 'ArrowDown' });
      await waitFor(() => expect(text()).toContain('4.44'));
      fireEvent.keyDown(document, { key: 'ArrowUp' });
      atUnavailable();
    });

    it.each<[string, ClaudeAccountWeekEnvelope, string]>([
      ['no reading and no history', ended('Bob', []), 'No current reading for Bob.'],
      ['a failed build', { ...ended('Bob', []), state: 'build_failed' },
        "Couldn't load Bob's current cycle. Press Sync now (r) to try again."],
      ['no quota cycle', { ...ended('Bob', []), state: 'unattributed' }, 'Unattributed usage has no quota cycle.'],
    ])('states %s and offers no figure, history or share', (_name, bob, statement) => {
      const { spy } = deferredFetch();
      updateSnapshot(twoAccountEnv(bob));
      focus(BOB);
      render(<CurrentWeekModal />);
      expect(screen.getByText(statement)).toBeTruthy();
      expect(screen.queryByText(/Couldn't read/)).toBeNull();
      expect(badgeLabels()).toEqual(['Bob']);
      expect(document.querySelector('#mcw-bignum')).toBeNull();
      expect(screen.queryByLabelText('Older cycle')).toBeNull();
      expect(shareButton()).toBeNull();
      expect(spy).not.toHaveBeenCalled();
    });

    // A frame without a roster says nothing about Bob; Alice's card in it is
    // the most tempting wrong answer.
    const rosterless = (over: Record<string, unknown>): Envelope => ({
      ...accountEnv(ALICE, 'Alice', { weeklyUsd: 1.11 }), ...makeSourceEnvelope(), ...over,
    } as unknown as Envelope);
    it.each<[string, () => Envelope, string]>([
      ['a hydrating frame', () => rosterless({ hydrating: true }), 'Loading…'],
      ['an unavailable Claude source', () => rosterless(makeSourceEnvelope({
        sources: makeSourcesMap({
          claude: { ...makeHydratingEntry(), availability: 'unavailable', last_success_at: '2026-05-18T11:00:00Z' } as never,
        }),
      }) as unknown as Record<string, unknown>), "the selected account's current cycle isn't available yet."],
      ['a null card', () => rosterless({ current_week: null }), "the selected account's current cycle isn't available yet."],
    ])('waits for the focused account through %s', (_name, frame, statement) => {
      deferredFetch();
      updateSnapshot(frame());
      focus(BOB);
      render(<CurrentWeekModal />);
      expect(screen.getByText(statement)).toBeTruthy();
      expect(text()).not.toContain('Alice');
      expect(text()).not.toContain('1.11');
      expect(document.querySelector('#mcw-bignum')).toBeNull();
      expect(shareButton()).toBeNull();
      act(() => updateSnapshot(twoAccountEnv()));
      expect(document.querySelector('#mcw-bignum')?.textContent).toBe('47.0%');
      expect(badgeLabels()).toEqual(['Bob']);
    });

    it('keeps the opened past cycle across a frame that lost the account', async () => {
      const { pending } = deferredFetch();
      updateSnapshot(twoAccountEnv());
      focus(BOB);
      render(<CurrentWeekModal />);
      fireEvent.click(screen.getByLabelText('Older cycle'));
      await waitFor(() => expect(pending.length).toBeGreaterThan(1));
      act(() => updateSnapshot(rosterless({ hydrating: true })));
      expect(text()).not.toContain('no longer available');
      expect(screen.getByText('Loading…')).toBeTruthy();
      act(() => updateSnapshot(twoAccountEnv()));
      expect(text()).not.toContain('Current Cycle');
      expect(badgeLabels()).toEqual(['Bob']);
    });

    it('drops a stored focus on a proven single-account store', () => {
      mockFetch(HISTORIC_CYCLE_PAYLOAD);
      const env = { ...accountEnv(null, null), ...makeSourceEnvelope() } as Envelope;
      updateSnapshot(env);
      focus(BOB);
      render(<CurrentWeekModal />);
      expect(document.querySelector('#mcw-bignum')?.textContent).toBe('20.0%');
      expect(badgeLabels()).toEqual([]);
      expect(shareButton()).not.toBeNull();
    });
  });
});

// P1 (spec §4) — the 5h block navigator (heading + BlockNavHeader) must stay
// mounted whenever the selected week's effective block list has ≥1 block; only
// the milestone TABLE varies. A selected block whose stream is empty (e.g. a
// cross-reset straddler with no integer-percent crossing) renders a compact
// empty-state line in place of the table, and the ⚡ position marker stays
// visible. Previously the outer guard gated the whole section on
// `selectedBlockStream.length > 0 || currentHasBlocks`, which unmounted the
// navigator on empty-stream blocks (trapping mouse users) and dropped the
// section entirely on a historic week whose only block had no milestones.
describe('empty-stream block keeps the navigator mounted (P1)', () => {
  const HISTORIC_EMPTY_BLOCK = {
    source: 'claude', key: 'milestone_cycle:post-reset', label: 'Jul 16–Jul 18',
    start_at_utc: '2026-07-16T05:00:00Z', end_at_utc: '2026-07-18T05:00:00Z',
    is_current: false, detail_stamp: 'st-milestone_cycle:post-reset',
    segments: [{ key: 'milestone_segment:historic-empty', milestones: [
      { percent: 1, crossed_at_utc: '2026-05-09T10:00:00Z', cumulative_usd: 1, marginal_usd: 1, five_hour_pct_at_cross: null },
    ] }],
    dividers: [],
    blocks: [
      { five_hour_window_key: 700, block_start_at: '2026-05-09T00:00:00Z', five_hour_resets_at: '2026-05-09T05:00:00Z', final_five_hour_percent: 5, total_cost_usd: 1, crossed_seven_day_reset: true, is_closed: true, milestones: [], credits: [] },
    ],
  };

  it('renders the block-nav header (with ⚡) and an empty-state line for a historic week whose only block has no milestones', async () => {
    mockFetch(HISTORIC_EMPTY_BLOCK);
    updateSnapshot(makeEnv(INDEX));
    render(<CurrentWeekModal />);
    fireEvent.click(screen.getByLabelText('Older cycle'));
    // The navigator stays mounted even though the block's stream is empty …
    const label = await screen.findByText(/Block 1 of 1/);
    expect(label.textContent).toContain('⚡'); // cross-reset straddler marker
    // … the milestone table is replaced by the compact empty-state line …
    expect(screen.getByText('No integer-percent crossings in this block.')).toBeTruthy();
    // … and no 5h table is rendered.
    expect(document.querySelector('#mcw-5h-table')).toBeNull();
  });

  it('keeps the navigator mounted after stepping onto an empty-stream block on the current week, and can step back', async () => {
    const payload = {
      source: 'claude', key: 'milestone_cycle:current', label: 'Jul 18–Jul 25',
      start_at_utc: '2026-05-15T00:00:00Z', end_at_utc: '2026-05-22T00:00:00Z',
      is_current: true, detail_stamp: 'st-milestone_cycle:current',
      segments: [{ key: 'milestone_segment:current', milestones: [
        { percent: 5, crossed_at_utc: '2026-05-16T10:00:00Z', cumulative_usd: 2, marginal_usd: 1, five_hour_pct_at_cross: null },
      ] }],
      dividers: [],
      blocks: [
        { five_hour_window_key: 900, block_start_at: '2026-05-16T00:00:00Z', five_hour_resets_at: '2026-05-16T05:00:00Z', final_five_hour_percent: 10, total_cost_usd: 1, crossed_seven_day_reset: false, is_closed: true, milestones: [
          { percent_threshold: 15, reset_event_id: 0, captured_at_utc: '2026-05-16T02:00:00Z', block_cost_usd: 0.5, marginal_cost_usd: 0.5, seven_day_pct_at_crossing: 42 },
        ], credits: [] },
        { five_hour_window_key: 901, block_start_at: '2026-05-16T05:00:00Z', five_hour_resets_at: '2026-05-16T10:00:00Z', final_five_hour_percent: 20, total_cost_usd: 1, crossed_seven_day_reset: true, is_closed: true, milestones: [], credits: [] },
      ],
    };
    mockFetch(payload);
    updateSnapshot(makeEnv([idxEntry('milestone_cycle:current', { is_current: true, segment_count: 1, block_count: 2 }), INDEX[1]]));
    render(<CurrentWeekModal />);
    // The complete navigator is present from the compact current-week facts;
    // its first older step lazily fetches detail AND moves one position from
    // the active/default last block.
    fireEvent.click(screen.getByLabelText('Older block'));
    await screen.findByText(/Block 1 of 2/);
    expect(document.querySelector('#mcw-5h-table')).toBeTruthy();
    expect(screen.queryByText('No integer-percent crossings in this block.')).toBeNull();
    // Stepping newer reaches the empty straddler without unmounting nav.
    fireEvent.click(screen.getByLabelText('Newer block'));
    const label = await screen.findByText(/Block 2 of 2/);
    expect(label.textContent).toContain('⚡');
    expect(screen.getByText('No integer-percent crossings in this block.')).toBeTruthy();
    expect(document.querySelector('#mcw-5h-table')).toBeNull();
    fireEvent.click(screen.getByLabelText('Older block'));
    await screen.findByText(/Block 1 of 2/);
  });

  it('keeps the current block navigator mounted while lazy detail is loading', async () => {
    let resolveDetail!: (value: unknown) => void;
    const pendingDetail = new Promise<unknown>((resolve) => { resolveDetail = resolve; });
    global.fetch = vi.fn(async () => ({
      ok: true,
      json: async () => pendingDetail,
    })) as unknown as typeof fetch;

    const env = makeEnv([
      idxEntry('milestone_cycle:current', {
        is_current: true,
        segment_count: 1,
        block_count: 2,
      }),
      INDEX[1],
    ]);
    env.current_week!.five_hour_block = {
      block_start_at: '2026-05-16T05:00:00Z',
      five_hour_window_key: 901,
      seven_day_pct_at_block_start: 40,
      seven_day_pct_delta_pp: 2,
      crossed_seven_day_reset: false,
      credits: [],
    };
    env.current_week!.five_hour_milestones = [{
      percent_threshold: 20,
      reset_event_id: 0,
      captured_at_utc: '2026-05-16T06:00:00Z',
      block_cost_usd: 1,
      marginal_cost_usd: 1,
      seven_day_pct_at_crossing: 42,
    }];
    updateSnapshot(env);
    render(<CurrentWeekModal />);

    expect(screen.getByText(/Block 2 of 2/)).toBeTruthy();
    expect(document.querySelector('#mcw-5h-table')).toBeTruthy();
    fireEvent.click(screen.getByLabelText('Older block'));

    expect(screen.getByText(/Block 2 of 2/)).toBeTruthy();
    expect(screen.getByLabelText('Older block')).toBeTruthy();
    expect(screen.getByRole('status')).toHaveTextContent('Loading block detail…');
    expect(document.querySelector('#mcw-5h-table')).toBeNull();

    resolveDetail({
      source: 'claude', key: 'milestone_cycle:current', label: 'Jul 18–Jul 25',
      start_at_utc: '2026-05-15T00:00:00Z', end_at_utc: '2026-05-22T00:00:00Z',
      is_current: true, detail_stamp: 'st-milestone_cycle:current',
      segments: [{ key: 'milestone_segment:current', milestones: [] }],
      dividers: [],
      blocks: [
        { five_hour_window_key: 900, block_start_at: '2026-05-16T00:00:00Z', five_hour_resets_at: '2026-05-16T05:00:00Z', final_five_hour_percent: 10, total_cost_usd: 1, crossed_seven_day_reset: false, is_closed: true, milestones: [], credits: [] },
        { five_hour_window_key: 901, block_start_at: '2026-05-16T05:00:00Z', five_hour_resets_at: '2026-05-16T10:00:00Z', final_five_hour_percent: 20, total_cost_usd: 1, crossed_seven_day_reset: false, is_closed: false, milestones: [], credits: [] },
      ],
    });
    await screen.findByText(/Block 1 of 2/);
  });
});

// P2-A (spec Q2-A) — every week view, current included, gets a block
// navigator whenever the selected entry has `block_count > 0`. The Codex
// current cycle carries no per-block envelope stream, so its block view is
// fully detail-driven: the first block-step lazily fetches the cycle detail.
const CODEX_IDX: WeekIndexEntry[] = [
  { key: 'milestone_cycle:codex-current', start_at_utc: '2026-04-23T00:00:00Z', end_at_utc: '2026-04-30T00:00:00Z', resets_at_utc: '2026-04-30T00:00:00Z', label: 'Cyc current', is_current: true, milestone_count: 1, block_count: 3, detail_stamp: 'st-cur' },
  { key: 'milestone_cycle:codex-prev', start_at_utc: '2026-04-16T00:00:00Z', end_at_utc: '2026-04-23T00:00:00Z', resets_at_utc: '2026-04-23T00:00:00Z', label: 'Cyc prev', is_current: false, milestone_count: 1, block_count: 3, detail_stamp: 'st-prev' },
];

function codexEnvWithIndex(cycleIndex: WeekIndexEntry[]): Envelope {
  const env = structuredClone(codexFixture) as unknown as Envelope;
  (env.sources!.codex!.data as unknown as { quota: { cycle_index: WeekIndexEntry[] } })
    .quota.cycle_index = cycleIndex;
  return env;
}

describe('Codex current-cycle block navigator (P2-A)', () => {
  function openCodex() {
    dispatch({ type: 'SET_ACTIVE_SOURCE', source: 'codex' });
    dispatch({ type: 'OPEN_MODAL', kind: 'current-week' });
  }

  it('keeps the compact navigator mounted while lazy block detail is loading', async () => {
    let resolveDetail!: (value: unknown) => void;
    const pendingDetail = new Promise<unknown>((resolve) => { resolveDetail = resolve; });
    global.fetch = vi.fn(async () => ({
      ok: true,
      json: async () => pendingDetail,
    })) as unknown as typeof fetch;
    openCodex();
    updateSnapshot(codexEnvWithIndex(CODEX_IDX));
    render(<CurrentWeekModal />);

    fireEvent.click(screen.getByLabelText('Older block'));

    expect(screen.getByText(/Block 3 of 3/)).toBeTruthy();
    expect(screen.getByLabelText('Older block')).toBeTruthy();
    expect(screen.getByRole('status')).toHaveTextContent('Loading block detail…');

    resolveDetail({
      source: 'codex', key: 'milestone_cycle:codex-current', label: 'Cyc current',
      start_at_utc: '2026-04-23T00:00:00Z', end_at_utc: '2026-04-30T00:00:00Z',
      resets_at_utc: '2026-04-30T00:00:00Z', is_current: true, detail_stamp: 'st-cur',
      segments: [{ key: 'milestone_segment:codex-current', milestones: [] }],
      dividers: [],
      blocks: [
        { key: 'blk-1', block_start_at: '2026-04-24T00:00:00Z', five_hour_resets_at: '2026-04-24T05:00:00Z', final_five_hour_percent: 10, total_cost_usd: 1, crossed_seven_day_reset: false, is_closed: true, milestones: [] },
        { key: 'blk-2', block_start_at: '2026-04-24T05:00:00Z', five_hour_resets_at: '2026-04-24T10:00:00Z', final_five_hour_percent: 20, total_cost_usd: 1, crossed_seven_day_reset: false, is_closed: true, milestones: [] },
        { key: 'blk-3', block_start_at: '2026-04-24T10:00:00Z', five_hour_resets_at: '2026-04-24T15:00:00Z', final_five_hour_percent: 30, total_cost_usd: 1, crossed_seven_day_reset: false, is_closed: false, milestones: [] },
      ],
    });
    await screen.findByText(/Block 2 of 3/);
  });

  it('shows the block-nav affordance and one click fetches then lands on the immediately older block', async () => {
    const payload = {
      source: 'codex', key: 'milestone_cycle:codex-current', label: 'Cyc current',
      start_at_utc: '2026-04-23T00:00:00Z', end_at_utc: '2026-04-30T00:00:00Z',
      resets_at_utc: '2026-04-30T00:00:00Z', is_current: true, detail_stamp: 'st-cur',
      segments: [{ key: 'milestone_segment:codex-current', milestones: [] }],
      dividers: [],
      blocks: [
        { key: 'blk-1', block_start_at: '2026-04-24T00:00:00Z', five_hour_resets_at: '2026-04-24T05:00:00Z', final_five_hour_percent: 10, total_cost_usd: 1, crossed_seven_day_reset: false, is_closed: true, milestones: [] },
        { key: 'blk-2', block_start_at: '2026-04-24T05:00:00Z', five_hour_resets_at: '2026-04-24T10:00:00Z', final_five_hour_percent: 20, total_cost_usd: 1, crossed_seven_day_reset: false, is_closed: true, milestones: [] },
        { key: 'blk-3', block_start_at: '2026-04-24T10:00:00Z', five_hour_resets_at: '2026-04-24T15:00:00Z', final_five_hour_percent: 30, total_cost_usd: 1, crossed_seven_day_reset: false, is_closed: false, milestones: [] },
      ],
    };
    const spy = mockFetch(payload);
    openCodex();
    updateSnapshot(codexEnvWithIndex(CODEX_IDX));
    render(<CurrentWeekModal />);
    expect(screen.getByText('Block 3 of 3')).toBeTruthy();
    expect((screen.getByLabelText('Newer block') as HTMLButtonElement).disabled).toBe(true);
    expect(spy).not.toHaveBeenCalled();
    fireEvent.click(screen.getByLabelText('Older block'));
    await waitFor(() => expect(spy).toHaveBeenCalledWith('/api/milestones/codex/week/milestone_cycle%3Acodex-current'));
    await screen.findByText(/Block 2 of 3/);
    fireEvent.click(screen.getByLabelText('Older block'));
    await screen.findByText(/Block 1 of 3/);
    expect((screen.getByLabelText('Older block') as HTMLButtonElement).disabled).toBe(true);
    fireEvent.click(screen.getByLabelText('Newer block'));
    await screen.findByText(/Block 2 of 3/);
    fireEvent.click(screen.getByLabelText('Newer block'));
    await screen.findByText(/Block 3 of 3/);
    expect((screen.getByLabelText('Newer block') as HTMLButtonElement).disabled).toBe(true);
  });

  it('preserves an ArrowLeft step across lazy current-cycle detail fetch', async () => {
    const payload = {
      source: 'codex', key: 'milestone_cycle:codex-current', label: 'Cyc current',
      start_at_utc: '2026-04-23T00:00:00Z', end_at_utc: '2026-04-30T00:00:00Z',
      resets_at_utc: '2026-04-30T00:00:00Z', is_current: true, detail_stamp: 'st-cur',
      segments: [{ key: 'milestone_segment:codex-current', milestones: [] }],
      dividers: [],
      blocks: [
        { key: 'blk-1', block_start_at: '2026-04-24T00:00:00Z', five_hour_resets_at: '2026-04-24T05:00:00Z', final_five_hour_percent: 10, total_cost_usd: 1, crossed_seven_day_reset: false, is_closed: true, milestones: [] },
        { key: 'blk-2', block_start_at: '2026-04-24T05:00:00Z', five_hour_resets_at: '2026-04-24T10:00:00Z', final_five_hour_percent: 20, total_cost_usd: 1, crossed_seven_day_reset: false, is_closed: false, milestones: [] },
        { key: 'blk-3', block_start_at: '2026-04-24T10:00:00Z', five_hour_resets_at: '2026-04-24T15:00:00Z', final_five_hour_percent: 30, total_cost_usd: 1, crossed_seven_day_reset: false, is_closed: false, milestones: [] },
      ],
    };
    const spy = mockFetch(payload);
    openCodex();
    updateSnapshot(codexEnvWithIndex(CODEX_IDX));
    render(<CurrentWeekModal />);
    installGlobalKeydown();
    fireEvent.keyDown(document, { key: 'ArrowLeft' });
    await waitFor(() => expect(spy).toHaveBeenCalledWith('/api/milestones/codex/week/milestone_cycle%3Acodex-current'));
    await screen.findByText(/Block 2 of 3/);
  });

  it('defaults a historic retained-5h cycle to its last block and traverses the complete list', async () => {
    const payload = {
      source: 'codex', key: 'milestone_cycle:codex-prev', label: 'Cyc prev',
      start_at_utc: '2026-04-16T00:00:00Z', end_at_utc: '2026-04-23T00:00:00Z',
      resets_at_utc: '2026-04-23T00:00:00Z', is_current: false, detail_stamp: 'st-prev',
      segments: [{ key: 'milestone_segment:codex-prev', milestones: [] }],
      dividers: [],
      blocks: [
        { key: 'prev-1', block_start_at: '2026-04-17T00:00:00Z', five_hour_resets_at: '2026-04-17T05:00:00Z', final_five_hour_percent: 10, total_cost_usd: 1, crossed_seven_day_reset: true, is_closed: true, milestones: [] },
        { key: 'prev-2', block_start_at: '2026-04-17T05:00:00Z', five_hour_resets_at: '2026-04-17T10:00:00Z', final_five_hour_percent: 20, total_cost_usd: 1, crossed_seven_day_reset: false, is_closed: true, milestones: [] },
        { key: 'prev-3', block_start_at: '2026-04-17T10:00:00Z', five_hour_resets_at: '2026-04-17T15:00:00Z', final_five_hour_percent: 30, total_cost_usd: 1, crossed_seven_day_reset: false, is_closed: true, milestones: [] },
      ],
    };
    const spy = mockFetch(payload);
    openCodex();
    updateSnapshot(codexEnvWithIndex(CODEX_IDX));
    render(<CurrentWeekModal />);
    fireEvent.click(screen.getByLabelText('Older cycle'));
    await waitFor(() => expect(spy).toHaveBeenCalledWith('/api/milestones/codex/week/milestone_cycle%3Acodex-prev'));
    await screen.findByText(/Block 3 of 3/);
    fireEvent.click(screen.getByLabelText('Older block'));
    await screen.findByText(/Block 2 of 3/);
    fireEvent.click(screen.getByLabelText('Older block'));
    await screen.findByText(/Block 1 of 3/);
    expect((screen.getByLabelText('Older block') as HTMLButtonElement).disabled).toBe(true);
  });

  const codexPastPayload = (percent: number, stamp: string) => ({
    source: 'codex', key: 'milestone_cycle:codex-prev', label: 'Cyc prev',
    start_at_utc: '2026-04-16T00:00:00Z', end_at_utc: '2026-04-23T00:00:00Z',
    resets_at_utc: '2026-04-23T00:00:00Z', is_current: false, detail_stamp: stamp,
    segments: [{
      key: 'milestone_segment:codex-prev',
      milestones: [{ key: `prev-${percent}`, percent, captured_at: '2026-04-17T01:00:00Z', cumulative_usd: 2.3, marginal_usd: 0.1 }],
    }],
    dividers: [],
    blocks: [],
  });

  // #1255 — the navigator moves before the past cycle's detail arrives. Every
  // figure on screen until then would be the current cycle's.
  it('shows no figure of the current cycle while a past one loads or fails, and recovers on Retry', async () => {
    const answer: ((response: unknown) => void)[] = [];
    global.fetch = vi.fn(() => new Promise((resolve) => { answer.push(resolve); })) as unknown as typeof fetch;
    openCodex();
    updateSnapshot(codexEnvWithIndex(CODEX_IDX));
    render(<CurrentWeekModal />);
    const figures = () => ['mcw-bignum', 'mcw-fill', 'mcw-mini', 'mcw-ms-count', 'mcw-table']
      .filter((id) => document.getElementById(id) != null);
    const expectNoCycleFacts = () => {
      expect(figures()).toEqual([]);
      expect(screen.queryByText('No 5h data retained for this cycle.')).toBeNull();
    };
    expect(figures()).toHaveLength(5);

    fireEvent.click(screen.getByLabelText('Older cycle'));
    expect(screen.getByText('Loading…')).toBeTruthy();
    expectNoCycleFacts();

    await act(async () => { answer[0]({ ok: false, status: 500, json: async () => ({}) }); });
    expect(screen.getByText(/Couldn’t load this cycle/)).toBeTruthy();
    expectNoCycleFacts();

    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    expect(screen.getByText('Loading…')).toBeTruthy();
    expectNoCycleFacts();

    await act(async () => { answer[1]({ ok: true, json: async () => codexPastPayload(23, 'st-prev') }); });
    expect(document.getElementById('mcw-bignum')).toHaveTextContent('23.0%');
    expect(document.getElementById('mcw-mini')).toHaveTextContent('$2.30');
    expect(document.getElementById('mcw-mini')).toHaveTextContent('$0.100');
    expect(document.getElementById('mcw-ms-count')).toHaveTextContent('1 crossed');
    expect(screen.getByText('No 5h data retained for this cycle.')).toBeTruthy();
  });

  // Every Codex ingest moves the stamp of every cycle, so this runs again and
  // again under a reader who has a past cycle open while Codex is working.
  it('keeps a loaded past cycle on screen while its newer detail loads', async () => {
    const answer: ((response: unknown) => void)[] = [];
    global.fetch = vi.fn(() => new Promise((resolve) => { answer.push(resolve); })) as unknown as typeof fetch;
    openCodex();
    updateSnapshot(codexEnvWithIndex(CODEX_IDX));
    render(<CurrentWeekModal />);
    fireEvent.click(screen.getByLabelText('Older cycle'));
    await act(async () => { answer[0]({ ok: true, json: async () => codexPastPayload(23, 'st-prev') }); });

    act(() => { updateSnapshot(codexEnvWithIndex(CODEX_IDX.map((e) => ({ ...e, detail_stamp: `${e.detail_stamp}-2` })))); });
    expect(answer).toHaveLength(2);
    expect(document.getElementById('mcw-bignum')).toHaveTextContent('23.0%');
    expect(document.getElementById('mcw-table')).not.toBeNull();
    expect(screen.queryByText('Loading…')).toBeNull();

    await act(async () => { answer[1]({ ok: true, json: async () => codexPastPayload(24, 'st-prev-2') }); });
    expect(document.getElementById('mcw-bignum')).toHaveTextContent('24.0%');
  });

  it('hides the block navigator on the current cycle when block_count === 0', () => {
    mockFetch({});
    openCodex();
    updateSnapshot(codexEnvWithIndex([{ ...CODEX_IDX[0], block_count: 0 }, CODEX_IDX[1]]));
    render(<CurrentWeekModal />);
    expect(screen.queryByLabelText('Older block')).toBeNull();
    expect(screen.getByText('No 5h data retained for this cycle.')).toBeTruthy();
  });

  it('keeps Claude and Codex cycle selection independent in All', async () => {
    const codexHistoric = {
      source: 'codex', key: 'milestone_cycle:codex-prev', label: 'Cyc prev',
      start_at_utc: '2026-04-16T00:00:00Z', end_at_utc: '2026-04-23T00:00:00Z',
      resets_at_utc: '2026-04-23T00:00:00Z', is_current: false, detail_stamp: 'st-prev',
      segments: [{ key: 'milestone_segment:codex-prev', milestones: [] }],
      dividers: [], blocks: [],
    };
    global.fetch = vi.fn(async (input: RequestInfo | URL) => ({
      ok: true,
      json: async () => String(input).includes('/claude/')
        ? HISTORIC_CYCLE_PAYLOAD
        : codexHistoric,
    })) as unknown as typeof fetch;
    const env = codexEnvWithIndex(CODEX_IDX);
    env.current_week = makeEnv(INDEX).current_week;
    dispatch({ type: 'SET_ACTIVE_SOURCE', source: 'all' });
    dispatch({ type: 'OPEN_MODAL', kind: 'current-week' });
    updateSnapshot(env);
    const { container } = render(<CurrentWeekModal />);
    const claude = container.querySelector<HTMLElement>('[data-provider-section="claude"]')!;
    const codex = container.querySelector<HTMLElement>('[data-provider-section="codex"]')!;

    fireEvent.click(within(claude).getByLabelText('Older cycle'));
    await within(claude).findByText('Jul 16–Jul 18');
    expect(within(codex).queryByText('Cyc prev')).toBeNull();

    fireEvent.click(within(codex).getByLabelText('Older cycle'));
    await within(codex).findByText('Apr 16–Apr 23');
    expect(within(claude).getByText('Jul 16–Jul 18')).toBeTruthy();
  });
});

// #1224 — once the cycle's latest block has closed, the envelope names no live
// block, so the modal showed "Block 1 of 1  — → —" with both step buttons
// disabled: the block's times (and, on Claude, its crossings) were unreachable.
describe.each(['claude', 'codex'] as const)('a %s current cycle whose latest block has closed (#1224)', (source) => {
  const BLOCK = source === 'claude'
    ? { five_hour_window_key: 901, block_start_at: '2026-05-16T05:00:00Z', five_hour_resets_at: '2026-05-16T10:00:00Z' }
    : { key: 'blk-1', block_start_at: '2026-04-24T13:00:00Z', five_hour_resets_at: '2026-04-24T18:00:00Z' };
  const payload = {
    source, key: 'k', label: 'Cycle', start_at_utc: null, end_at_utc: null,
    is_current: true, detail_stamp: 'st', segments: [], dividers: [],
    blocks: [{
      ...BLOCK, final_five_hour_percent: 19, total_cost_usd: 1,
      crossed_seven_day_reset: false, is_closed: true, credits: [],
      milestones: source === 'claude' ? [{
        percent_threshold: 19, reset_event_id: 0, captured_at_utc: '2026-05-16T06:00:00Z',
        block_cost_usd: 1, marginal_cost_usd: 1, seven_day_pct_at_crossing: 23,
        effective_seven_day_pct_at_crossing: 23,
      }] : [],
    }],
  };

  function envelope(live: boolean, entry: Partial<WeekIndexEntry> = {}): Envelope {
    if (source === 'claude') {
      const env = makeEnv([idxEntry('milestone_cycle:current', { is_current: true, ...entry })]);
      if (live) {
        env.current_week!.five_hour_block = {
          block_start_at: BLOCK.block_start_at, five_hour_window_key: 901,
          seven_day_pct_at_block_start: 19, seven_day_pct_delta_pp: 1,
          crossed_seven_day_reset: false, credits: [],
        };
      }
      return env;
    }
    const env = codexEnvWithIndex([{ ...CODEX_IDX[0], block_count: 1, ...entry }]);
    const { blocks } = (env.sources!.codex!.data as unknown as {
      quota: { blocks: { is_active: boolean }[] };
    }).quota;
    blocks[0].is_active = live;
    return env;
  }

  const navText = () => document.querySelector('#mcw-blocknav')?.textContent ?? '';

  beforeEach(() => {
    dispatch({ type: 'SET_ACTIVE_SOURCE', source });
    dispatch({ type: 'OPEN_MODAL', kind: 'current-week' });
  });

  it('keeps the times it showed while the block was live', async () => {
    const spy = mockFetch(payload);
    updateSnapshot(envelope(true));
    render(<CurrentWeekModal />);
    const live = navText();
    expect(live).toMatch(/Block 1 of 1.*\d\d:\d\d → .*\d\d:\d\d/);
    expect(spy).not.toHaveBeenCalled();

    act(() => updateSnapshot({ ...envelope(false), generated_at: '2026-05-18T12:05:00Z' }));
    expect(navText()).not.toContain('—');
    expect(screen.queryByText('No integer-percent crossings in this block.')).toBeNull();
    await waitFor(() => expect(navText()).toBe(live));
    expect((screen.getByLabelText('Older block') as HTMLButtonElement).disabled).toBe(true);
    expect((screen.getByLabelText('Newer block') as HTMLButtonElement).disabled).toBe(true);
    if (source === 'claude') {
      expect(document.querySelector('#mcw-5h-table')?.textContent).toContain('19');
    }
  });

  it('says so when the block cannot load, keeps the weekly rows, and retries', async () => {
    global.fetch = vi.fn(async () => { throw new Error('offline'); }) as unknown as typeof fetch;
    updateSnapshot(envelope(false));
    render(<CurrentWeekModal />);
    const failure = await screen.findByText(/Couldn’t load this block/);
    expect(document.querySelector('#mcw-table')).toBeTruthy();
    expect(screen.queryByText(/Couldn’t load this cycle/)).toBeNull();
    expect(screen.queryByText('No integer-percent crossings in this block.')).toBeNull();
    expect(navText()).not.toContain('—');

    mockFetch(payload);
    fireEvent.click(within(failure).getByRole('button', { name: 'Retry' }));
    await waitFor(() => expect(navText()).toMatch(/\d\d:\d\d → .*\d\d:\d\d/));
  });

  it('retries when the reader steps after a failed load, and keeps the weekly rows', async () => {
    const spy = vi.fn(async () => { throw new Error('offline'); });
    global.fetch = spy as unknown as typeof fetch;
    updateSnapshot(envelope(false, { block_count: 2 }));
    render(<CurrentWeekModal />);
    await screen.findByText(/Couldn’t load this block/);
    fireEvent.click(screen.getByLabelText('Older block'));
    await waitFor(() => expect(spy).toHaveBeenCalledTimes(2));
    await screen.findByText(/Couldn’t load this block/);
    expect(document.querySelector('#mcw-table')).toBeTruthy();
    expect(screen.queryByText(/Couldn’t load this cycle/)).toBeNull();
  });

  it('keeps the block on screen while a newer detail loads', async () => {
    mockFetch(payload);
    updateSnapshot(envelope(false));
    render(<CurrentWeekModal />);
    await waitFor(() => expect(navText()).toMatch(/\d\d:\d\d → .*\d\d:\d\d/));
    const shown = document.querySelector('#mcw-blocknav')!.parentElement!.textContent;

    global.fetch = vi.fn(() => new Promise(() => {})) as unknown as typeof fetch;
    act(() => updateSnapshot({
      ...envelope(false, { detail_stamp: 'st-moved' }), generated_at: '2026-05-18T12:05:00Z',
    }));
    await waitFor(() => expect(global.fetch).toHaveBeenCalled());
    expect(document.querySelector('#mcw-blocknav')!.parentElement!.textContent).toBe(shown);
  });

  // Block n of the cycle, each with its own start; an open one is the live block.
  const nth = (n: number, open = false) => ({
    ...payload.blocks[0],
    ...(source === 'claude' ? { five_hour_window_key: open ? 901 : 890 + n } : { key: `blk-${n}` }),
    block_start_at: `${BLOCK.block_start_at.slice(0, 10)}T0${n}:00:00Z`,
    is_closed: !open,
  });
  const publish = (live: boolean, count: number, stamp: string) => act(() => updateSnapshot({
    ...envelope(live, { block_count: count, detail_stamp: stamp }),
    generated_at: `2026-05-18T12:0${count}:0${live ? 0 : 5}Z`,
  }));
  async function openWithClosedBlocks(count: number) {
    mockFetch({ ...payload, blocks: Array.from({ length: count }, (_, i) => nth(i + 1)) });
    updateSnapshot(envelope(false, { block_count: count }));
    render(<CurrentWeekModal />);
    await waitFor(() => expect(navText()).toMatch(new RegExp(`Block ${count} of ${count}.*→`)));
  }
  const pendingFetch = () => {
    global.fetch = vi.fn(() => new Promise(() => {})) as unknown as typeof fetch;
  };

  it('stays on the block the reader stepped to when a new block opens', async () => {
    await openWithClosedBlocks(2);
    fireEvent.click(screen.getByLabelText('Older block'));
    expect(navText()).toContain('Block 1 of 2');
    mockFetch({ ...payload, blocks: [nth(1), nth(2), nth(3, true)] });
    publish(true, 3, 'st-opened');
    await waitFor(() => expect(navText()).toContain('Block 1 of 3'));
  });

  it('steps from the new block, not from the earlier list, once one has opened', async () => {
    await openWithClosedBlocks(2);
    mockFetch({ ...payload, blocks: [nth(1), nth(2), nth(3, true)] });
    publish(true, 3, 'st-opened');
    fireEvent.click(screen.getByLabelText('Older block'));
    await waitFor(() => expect(navText()).toContain('Block 2 of 3'));
  });

  it('does not show the previous block when the next one closes', async () => {
    await openWithClosedBlocks(1);
    pendingFetch();
    publish(true, 2, 'st-opened');
    publish(false, 2, 'st-closed');
    expect(navText()).toContain('Block 2 of 2');
    expect(navText()).not.toContain('→');
  });

  it('keeps the weekly rows when the chosen block cannot load beside a live one, then steps from it', async () => {
    await openWithClosedBlocks(3);
    fireEvent.click(screen.getByLabelText('Older block'));
    global.fetch = vi.fn(async () => { throw new Error('offline'); }) as unknown as typeof fetch;
    publish(true, 4, 'st-opened');
    await screen.findByText(/Couldn’t load this block/);
    mockFetch({ ...payload, blocks: [nth(1), nth(2), nth(3), nth(4, true)] });
    fireEvent.click(screen.getByLabelText('Older block'));
    expect(document.querySelector('#mcw-table')).toBeTruthy();
    await waitFor(() => expect(navText()).toContain('Block 1 of 4'));
  });

  it.runIf(source === 'claude')('shows a decorated account’s new live block at once', async () => {
    const decorate = (env: Envelope) => {
      env.current_week!.account_key = 'bob';
      env.current_week!.account_label = 'Bob';
      if (env.current_week!.five_hour_block) env.current_week!.five_hour_block.account_key = 'bob';
      return env;
    };
    mockFetch({ ...payload, blocks: [{ ...nth(1), account_key: 'bob' }] });
    updateSnapshot(decorate(envelope(false)));
    render(<CurrentWeekModal />);
    await waitFor(() => expect(navText()).toMatch(/01:00 →/));
    pendingFetch();
    act(() => updateSnapshot({
      ...decorate(envelope(true, { block_count: 2, detail_stamp: 'st-opened' })),
      generated_at: '2026-05-18T12:05:00Z',
    }));
    expect(navText()).toMatch(/05:00 →/);
  });
});

describe('current-cycle range and reset semantics (#412 Task B)', () => {
  it('renders a complete Claude week label exactly once', () => {
    const env = makeEnv(INDEX);
    env.header.week_label = 'May 15–22';
    env.current_week!.reset_at_utc = '2026-05-22T00:00:00Z';
    updateSnapshot(env);

    render(<CurrentWeekModal />);

    expect(document.querySelector('#mcw-week-pill')).toHaveTextContent(/^May 15–22$/);
    expect(document.querySelector('#mcw-week-pill')).not.toHaveTextContent('→ May 22');
  });

  it('labels the reset-derived Claude fallback when the week label is absent', () => {
    const env = makeEnv(INDEX);
    env.header.week_label = null;
    env.current_week!.reset_at_utc = '2026-05-22T00:00:00Z';
    updateSnapshot(env);

    render(<CurrentWeekModal />);

    expect(document.querySelector('#mcw-week-pill')).toHaveTextContent(/^Resets May 22$/);
  });

  it('keeps the ordinary reset label when a Codex historic range ends at its nominal reset', async () => {
    const equal = {
      ...CODEX_IDX[1],
      start_at_utc: '2026-04-16T00:00:00Z',
      end_at_utc: '2026-04-23T00:00:00Z',
      resets_at_utc: '2026-04-23T00:00:00Z',
    };
    mockFetch({
      source: 'codex', ...equal, segments: [{ key: 'equal', milestones: [] }],
      dividers: [], blocks: [],
    });
    dispatch({ type: 'SET_ACTIVE_SOURCE', source: 'codex' });
    dispatch({ type: 'OPEN_MODAL', kind: 'current-week' });
    updateSnapshot(codexEnvWithIndex([CODEX_IDX[0], equal]));

    render(<CurrentWeekModal />);
    fireEvent.click(screen.getByLabelText('Older cycle'));

    await screen.findByText('Apr 16–Apr 23');
    const mini = document.querySelector<HTMLElement>('#mcw-mini')!;
    expect(within(mini).getByText(/^reset$/i)).toBeTruthy();
    expect(within(mini).queryByText(/nominal reset/i)).toBeNull();
  });

  it('labels a later nominal reset without rewriting the effective clipped Codex range', async () => {
    const clipped = {
      ...CODEX_IDX[1],
      start_at_utc: '2026-07-13T00:00:00Z',
      end_at_utc: '2026-07-20T00:00:00Z',
      resets_at_utc: '2026-07-27T00:00:00Z',
      label: 'Jul 13–20',
    };
    mockFetch({
      source: 'codex', ...clipped, segments: [{ key: 'clipped', milestones: [] }],
      dividers: [], blocks: [],
    });
    dispatch({ type: 'SET_ACTIVE_SOURCE', source: 'codex' });
    dispatch({ type: 'OPEN_MODAL', kind: 'current-week' });
    updateSnapshot(codexEnvWithIndex([CODEX_IDX[0], clipped]));

    render(<CurrentWeekModal />);
    fireEvent.click(screen.getByLabelText('Older cycle'));

    await screen.findByText('Jul 13–Jul 20');
    expect(document.querySelector('#mcw-week-pill')).toHaveTextContent(/^Jul 13–Jul 20$/);
    const mini = document.querySelector<HTMLElement>('#mcw-mini')!;
    expect(within(mini).getByText(/nominal reset/i)).toBeTruthy();
    expect(mini).toHaveTextContent('Jul 27');
  });
});

// #556 S4 F6, revised by #750 S4 — `WeekNavChip` is shared by both providers.
// It once hard-coded `Older week` / `Newer week`, which named a Claude concept
// on the Codex section. #556 S4 gave Codex its own noun; #750 S4 removes the
// remaining divergence, because Claude steps cycles too: its index comes from
// `build_claude_week_index`, one entry per effective reset-defined cycle, so
// on a credited week two adjacent steps stay inside one subscription week.
// Both sections must now name the same unit their visible labels do.
//
// This state is unreachable on a store with more than one Codex account: the
// Codex call site is gated behind `perAccountCycles === false`, and a decorated
// provider takes the "All accounts" shell, which contains no navigator at all.
// The fixture is therefore deliberately undecorated — it omits
// `sources.codex.data.accounts` rather than supplying an empty array, leaves
// `accountKey` unset, and carries two cycle-index entries so both directions
// and both enabled states exist. No realistic browser pass can reach this, so
// it is verified here and is deliberately absent from the acceptance criteria.
describe('provider-specific navigator vocabulary (#556 S4)', () => {
  it('names both providers\' navigators in cycle vocabulary', () => {
    const env = codexEnvWithIndex(CODEX_IDX);
    env.current_week = makeEnv(INDEX).current_week;
    dispatch({ type: 'SET_ACTIVE_SOURCE', source: 'all' });
    dispatch({ type: 'OPEN_MODAL', kind: 'current-week' });
    updateSnapshot(env);
    const { container } = render(<CurrentWeekModal />);

    const codex = container.querySelector<HTMLElement>('[data-provider-section="codex"]')!;
    // Non-vacuity: the undecorated branch really renders a navigator. If the
    // fixture were decorated this element would be absent and every assertion
    // below would pass or fail for the wrong reason.
    expect(codex.querySelector('.mcw-weeknav')).not.toBeNull();
    expect(within(codex).getByLabelText('Older cycle')).toBeInTheDocument();
    expect(within(codex).getByLabelText('Newer cycle')).toBeInTheDocument();
    expect(within(codex).queryByLabelText('Older week')).toBeNull();
    expect(within(codex).queryByLabelText('Newer week')).toBeNull();

    const claude = container.querySelector<HTMLElement>('[data-provider-section="claude"]')!;
    expect(claude.querySelector('.mcw-weeknav')).not.toBeNull();
    expect(within(claude).getByLabelText('Older cycle')).toBeInTheDocument();
    expect(within(claude).getByLabelText('Newer cycle')).toBeInTheDocument();
    expect(within(claude).queryByLabelText('Older week')).toBeNull();
    expect(within(claude).queryByLabelText('Newer week')).toBeNull();
  });
});

// #620 S1 — the boundary-less week row.
//
// An install carrying a `week_start_at IS NULL` milestone with no matching
// snapshot row produces an index entry whose `start_at_utc` and `end_at_utc`
// are both null. Block I2 fixed the ValueError that had been emptying the whole
// index for those installs, so the row is now REACHABLE — and its three client
// consumers (`formatCycleRange`, `hasDistinctNominalReset`, `fmtDateShort`) were
// null-tolerant only INCIDENTALLY, because `null` happens to be the default in
// this file's own `idxEntry` helper. These tests select the row and assert what
// it renders, which incidental coverage never did.
const BOUNDARYLESS_PAYLOAD = {
  source: 'claude',
  key: 'milestone_cycle:no-bounds',
  // `_week_label` falls back to `ref.week_start.strftime("%b %d")` for a
  // boundary-less ref, so the label is one bare date and not a range.
  label: 'Mar 01',
  start_at_utc: null,
  end_at_utc: null,
  is_current: false,
  detail_stamp: 'st-milestone_cycle:no-bounds',
  segments: [
    {
      key: 'milestone_segment:no-bounds',
      milestones: [{
        percent: 3,
        crossed_at_utc: '2026-03-01T10:00:00Z',
        cumulative_usd: 2,
        marginal_usd: 2,
        five_hour_pct_at_cross: null,
      }],
    },
  ],
  dividers: [],
  blocks: [],
};

const BOUNDARYLESS_INDEX: WeekIndexEntry[] = [
  idxEntry('milestone_cycle:current', {
    is_current: true,
    label: 'Jul 18–Jul 25',
    start_at_utc: '2026-07-18T05:00:00Z',
    end_at_utc: '2026-07-25T05:00:00Z',
  }),
  idxEntry('milestone_cycle:no-bounds', {
    start_at_utc: null,
    end_at_utc: null,
    resets_at_utc: null,
    label: 'Mar 01',
    block_count: 0,
    milestone_count: 1,
    segment_count: 1,
  }),
];

describe('#620 S1 — a week with no recorded boundaries', () => {
  it('is reachable in the index and selectable', async () => {
    mockFetch(BOUNDARYLESS_PAYLOAD);
    updateSnapshot(makeEnv(BOUNDARYLESS_INDEX));
    render(<CurrentWeekModal />);
    // Precondition asserted unconditionally: the current week DOES carry
    // bounds, so what follows is about this row and not about an index whose
    // every row is boundary-less.
    expect(BOUNDARYLESS_INDEX[0].start_at_utc).not.toBeNull();
    fireEvent.click(screen.getByLabelText('Older cycle'));
    await screen.findByText('Mar 01');
  });

  it('renders its label rather than an empty range, and says the bounds are missing', async () => {
    mockFetch(BOUNDARYLESS_PAYLOAD);
    updateSnapshot(makeEnv(BOUNDARYLESS_INDEX));
    const { container } = render(<CurrentWeekModal />);
    fireEvent.click(screen.getByLabelText('Older cycle'));
    await screen.findByText('Mar 01');

    // The pill falls back to the bare label — no `–` range, and certainly no
    // "Invalid Date".
    expect(container.textContent).not.toContain('Invalid');
    expect(container.textContent).not.toContain('NaN');

    // A dash where the reset should be states nothing. The row says why the
    // range and the reset are absent, in the same voice the rest of #620 uses.
    const note = container.querySelector('.mcw-bounds-missing');
    expect(note).not.toBeNull();
    expect(note).toHaveTextContent('This cycle’s exact start and reset were never recorded');
    expect((note?.textContent ?? '').toLowerCase()).toContain('reset');

    // `.mcw-mini` is a wrapping flex row of stat cells, so a paragraph placed
    // inside it becomes a flex ITEM: it sits beside the reset cell at wide
    // widths and takes `gap: 18px` on top of its own `margin-top`. The note is
    // a block sibling under the row instead, which is what the governing CSS
    // comment ("under the mini bar") describes.
    const mini = document.getElementById('mcw-mini');
    expect(mini).not.toBeNull();
    expect(mini!.contains(note!)).toBe(false);
  });

  it('still renders the milestones it does have', async () => {
    mockFetch(BOUNDARYLESS_PAYLOAD);
    updateSnapshot(makeEnv(BOUNDARYLESS_INDEX));
    render(<CurrentWeekModal />);
    fireEvent.click(screen.getByLabelText('Older cycle'));
    await screen.findByText('Mar 01');
    // The week has one 3% milestone; a missing boundary must not hide it.
    // `splitBigNum` renders the hero as two spans, so match the element rather
    // than a single text node.
    expect(document.getElementById('mcw-bignum')?.textContent).toBe('3.0%');
    expect(document.getElementById('mcw-ms-count')?.textContent).toContain('1 crossed');
  });

  it('places the note outside the stat row on the Codex leg too', async () => {
    const boundaryless = {
      ...CODEX_IDX[1],
      start_at_utc: null,
      end_at_utc: null,
      resets_at_utc: null,
      label: 'Cyc no-bounds',
    };
    mockFetch({
      source: 'codex',
      ...boundaryless,
      segments: [{ key: 'nb', milestones: [] }],
      dividers: [],
      blocks: [],
    });
    dispatch({ type: 'SET_ACTIVE_SOURCE', source: 'codex' });
    dispatch({ type: 'OPEN_MODAL', kind: 'current-week' });
    updateSnapshot(codexEnvWithIndex([CODEX_IDX[0], boundaryless]));

    const { container } = render(<CurrentWeekModal />);
    fireEvent.click(screen.getByLabelText('Older cycle'));
    await screen.findByText('Cyc no-bounds');

    const note = container.querySelector('.mcw-bounds-missing');
    expect(note).not.toBeNull();
    // Same placement rule as the Claude leg above, and for the same reason:
    // `.mcw-mini` is a wrapping flex row, so a child paragraph is laid out as
    // a flex item beside the stat cells rather than as a line beneath them.
    const mini = document.getElementById('mcw-mini');
    expect(mini).not.toBeNull();
    expect(mini!.contains(note!)).toBe(false);
  });

  it('a boundary-carrying week shows no such note', async () => {
    mockFetch(HISTORIC_CYCLE_PAYLOAD);
    updateSnapshot(makeEnv(INDEX));
    const { container } = render(<CurrentWeekModal />);
    fireEvent.click(screen.getByLabelText('Older cycle'));
    await screen.findByText('Jul 16–Jul 18');
    expect(container.querySelector('.mcw-bounds-missing')).toBeNull();
  });
});

// #750 S4 §5. The milestone modal must name an observation gap rather than
// render a bare em dash for a marginal the CLI names, and state each run once
// above the table.
const GAP_RUN = {
  first_percent: 12,
  last_percent: 15,
  observed_at_utc: '2026-07-17T09:00:00Z',
  previous_crossed_at_utc: '2026-07-16T10:00:00Z',
};

function gapMilestones() {
  return [
    { percent: 11, crossed_at_utc: '2026-07-16T10:00:00Z', cumulative_usd: 1, marginal_usd: 1, five_hour_pct_at_cross: null },
    { percent: 12, crossed_at_utc: '2026-07-17T09:00:00Z', cumulative_usd: 4, marginal_usd: 3, five_hour_pct_at_cross: null },
    { percent: 13, crossed_at_utc: '2026-07-17T09:00:00Z', cumulative_usd: 4, marginal_usd: null, five_hour_pct_at_cross: null, marginal_usd_withheld_cause: 'observation_gap' },
    { percent: 14, crossed_at_utc: '2026-07-17T09:00:00Z', cumulative_usd: 4, marginal_usd: null, five_hour_pct_at_cross: null, marginal_usd_withheld_cause: 'observation_gap' },
    { percent: 15, crossed_at_utc: '2026-07-17T09:00:00Z', cumulative_usd: 4, marginal_usd: null, five_hour_pct_at_cross: null, marginal_usd_withheld_cause: 'observation_gap' },
  ];
}

const HISTORIC_GAP_PAYLOAD = {
  ...HISTORIC_CYCLE_PAYLOAD,
  segments: [{ key: 'milestone_segment:post-reset', milestones: gapMilestones() }],
  observation_gap_runs: [GAP_RUN],
};

describe('#750 S4 §5 — the observation-gap disclosure', () => {
  it('names the cause on the affected rows instead of a bare em dash', async () => {
    mockFetch(HISTORIC_GAP_PAYLOAD);
    updateSnapshot(makeEnv(INDEX));
    render(<CurrentWeekModal />);
    fireEvent.click(screen.getByLabelText('Older cycle'));
    await screen.findByText('Jul 16–Jul 18');
    const cells = Array.from(document.querySelectorAll('#mcw-table .m-marginal'))
      .map((el) => (el.textContent ?? '').trim());
    // Rows 13/14/15 withhold; 11 and 12 carry a real figure.
    expect(cells.filter((c) => c === 'observation gap')).toHaveLength(3);
    expect(cells).not.toContain('—');
  });

  it('states each run once above the table', async () => {
    mockFetch(HISTORIC_GAP_PAYLOAD);
    updateSnapshot(makeEnv(INDEX));
    render(<CurrentWeekModal />);
    fireEvent.click(screen.getByLabelText('Older cycle'));
    await screen.findByText('Jul 16–Jul 18');
    const notes = document.getElementById('mcw-gap-notes');
    expect(notes).not.toBeNull();
    expect(notes?.querySelectorAll('li')).toHaveLength(1);
    expect(notes?.textContent).toMatch(/12%-15% were all recorded from one observation/);
    expect(notes?.textContent).toMatch(/not separable/);
    // The CLI's trailing `(observation_gap)` token is NOT repeated here: the
    // cell reads the cause in words, so the note does not need the code.
    expect(notes?.textContent).not.toContain('(observation_gap)');
  });

  it('names the span since the previous crossing, as the CLI does', async () => {
    // §5.2 requires the rendered sentence to match the CLI's except for the
    // trailing `(observation_gap)` token. `previous_crossed_at_utc` is what
    // that clause is composed from, and the field shipped unread.
    mockFetch(HISTORIC_GAP_PAYLOAD);
    updateSnapshot(makeEnv(INDEX));
    render(<CurrentWeekModal />);
    fireEvent.click(screen.getByLabelText('Older cycle'));
    await screen.findByText('Jul 16–Jul 18');
    const notes = document.getElementById('mcw-gap-notes');
    expect(notes?.textContent).toContain('23.0 hours after the previous crossing');
  });

  it('drops the clause for a run that opens the ladder', async () => {
    mockFetch({
      ...HISTORIC_GAP_PAYLOAD,
      observation_gap_runs: [{ ...GAP_RUN, previous_crossed_at_utc: null }],
    });
    updateSnapshot(makeEnv(INDEX));
    render(<CurrentWeekModal />);
    fireEvent.click(screen.getByLabelText('Older cycle'));
    await screen.findByText('Jul 16–Jul 18');
    const notes = document.getElementById('mcw-gap-notes');
    expect(notes?.textContent).toMatch(/12%-15% were all recorded from one observation/);
    expect(notes?.textContent).not.toContain('after the previous crossing');
  });

  // The CLI renders this span with Python's `f"{x:.1f}"`, which breaks a tie to
  // EVEN. `Number.toFixed(1)` breaks it upward, so before the fix this exact
  // 4500-second gap read "1.3 hours" here and "1.2 hours" in the CLI. Whole
  // seconds are what `captured_at_utc` carries, so the tie is reachable.
  it('breaks a rounding tie the way Python does', async () => {
    mockFetch({
      ...HISTORIC_GAP_PAYLOAD,
      observation_gap_runs: [{
        ...GAP_RUN,
        // 4500 seconds = 1.25 hours exactly.
        previous_crossed_at_utc: '2026-07-17T07:45:00Z',
        observed_at_utc: '2026-07-17T09:00:00Z',
      }],
    });
    updateSnapshot(makeEnv(INDEX));
    render(<CurrentWeekModal />);
    fireEvent.click(screen.getByLabelText('Older cycle'));
    await screen.findByText('Jul 16–Jul 18');
    const notes = document.getElementById('mcw-gap-notes');
    expect(notes?.textContent).toContain('1.2 hours after the previous crossing');
    expect(notes?.textContent).not.toContain('1.3 hours');
  });

  // The other side of the same tie: 6300 seconds is 1.75 hours, where rounding
  // to even and rounding upward agree. Without it a helper that always rounded
  // DOWN at a tie would pass the case above.
  it('rounds a tie upward when the even neighbour is the higher one', async () => {
    mockFetch({
      ...HISTORIC_GAP_PAYLOAD,
      observation_gap_runs: [{
        ...GAP_RUN,
        previous_crossed_at_utc: '2026-07-17T07:15:00Z',
        observed_at_utc: '2026-07-17T09:00:00Z',
      }],
    });
    updateSnapshot(makeEnv(INDEX));
    render(<CurrentWeekModal />);
    fireEvent.click(screen.getByLabelText('Older cycle'));
    await screen.findByText('Jul 16–Jul 18');
    const notes = document.getElementById('mcw-gap-notes');
    expect(notes?.textContent).toContain('1.8 hours after the previous crossing');
  });

  // A near-miss must NOT be treated as a tie: 3780 seconds is 1.05 hours, whose
  // nearest double sits just above the midpoint, and Python renders it "1.1".
  // A tie test written on the decimal literal rather than on the double would
  // round it to "1.0" here.
  it('leaves a near-midpoint span to ordinary rounding', async () => {
    mockFetch({
      ...HISTORIC_GAP_PAYLOAD,
      observation_gap_runs: [{
        ...GAP_RUN,
        previous_crossed_at_utc: '2026-07-17T07:57:00Z',
        observed_at_utc: '2026-07-17T09:00:00Z',
      }],
    });
    updateSnapshot(makeEnv(INDEX));
    render(<CurrentWeekModal />);
    fireEvent.click(screen.getByLabelText('Older cycle'));
    await screen.findByText('Jul 16–Jul 18');
    const notes = document.getElementById('mcw-gap-notes');
    expect(notes?.textContent).toContain('1.1 hours after the previous crossing');
  });

  it('renders nothing when the payload carries no runs', async () => {
    mockFetch(HISTORIC_CYCLE_PAYLOAD);
    updateSnapshot(makeEnv(INDEX));
    render(<CurrentWeekModal />);
    fireEvent.click(screen.getByLabelText('Older cycle'));
    await screen.findByText('Jul 16–Jul 18');
    expect(document.getElementById('mcw-gap-notes')).toBeNull();
  });

  // §5.3's probe, written BEFORE deciding whether the `has_observation_gap`
  // hint is needed. A CURRENT single-segment cycle neither fetches its detail
  // (`shouldFetch`) nor uses one that arrives (`useDetail`), so a gap in the
  // live cycle would stay invisible. If this passes, the hint must not be
  // written.
  it('renders the disclosure for a CURRENT single-segment cycle', async () => {
    mockFetch({
      ...HISTORIC_GAP_PAYLOAD,
      key: 'milestone_cycle:current',
      is_current: true,
      detail_stamp: 'st-milestone_cycle:current',
    });
    updateSnapshot(makeEnv([
      idxEntry('milestone_cycle:current', {
        is_current: true, label: 'Jul 18–Jul 25', segment_count: 1,
        has_observation_gap: true,
      }),
      INDEX[1],
    ]));
    render(<CurrentWeekModal />);
    await waitFor(() => {
      expect(document.getElementById('mcw-gap-notes')).not.toBeNull();
    });
  });
  // ── #834 S1 (#836): render the EFFECTIVE weekly value at a crossing ────

  it('renders the effective weekly value at a crossing, and the unavailable marker when the joined snapshot row is gone', () => {
    // `seven_day_pct_at_crossing` is the RAW reading a weekly-clamped tick
    // stored, which no reader ever saw. The modal must render
    // `effective_seven_day_pct_at_crossing` instead, and an em-dash when that is
    // null — never a fallback to the raw value, which would put the wrong number
    // on screen exactly in the case nobody checks.
    const env = makeEnv([idxEntry('milestone_cycle:current', { is_current: true })]);
    env.current_week!.five_hour_block = {
      block_start_at: '2026-05-16T05:00:00Z',
      five_hour_window_key: 901,
      seven_day_pct_at_block_start: 40,
      seven_day_pct_delta_pp: 2,
      crossed_seven_day_reset: false,
      credits: [],
    };
    env.current_week!.five_hour_milestones = [
      {
        percent_threshold: 20,
        reset_event_id: 0,
        captured_at_utc: '2026-05-16T06:00:00Z',
        block_cost_usd: 1,
        marginal_cost_usd: 1,
        seven_day_pct_at_crossing: 50,
        effective_seven_day_pct_at_crossing: 63,
      },
      {
        percent_threshold: 30,
        reset_event_id: 0,
        captured_at_utc: '2026-05-16T07:00:00Z',
        block_cost_usd: 2,
        marginal_cost_usd: 1,
        seven_day_pct_at_crossing: 50,
        effective_seven_day_pct_at_crossing: null,
      },
    ];
    updateSnapshot(env);
    render(<CurrentWeekModal />);

    const table = document.querySelector('#mcw-5h-table');
    expect(table).toBeTruthy();
    const cells = Array.from(table!.querySelectorAll('.m-fh')).map((n) => n.textContent);
    expect(cells).toEqual(['63%', '\u2014']);
    expect(table!.textContent).not.toContain('50%');
  });
});

describe('#882 — a crossing recorded above its block’s frozen close', () => {
  const AT_LAST_READING = 'the close is the frozen total at its last observation.';
  const block = (close: number, over: Record<string, unknown> = {}) => ({
    five_hour_window_key: 1789261800, block_start_at: '2026-05-09T00:00:00Z', five_hour_resets_at: '2026-05-09T05:00:00Z',
    final_five_hour_percent: 13, total_cost_usd: close, crossed_seven_day_reset: false, is_closed: true,
    cost_basis: 'lastObservation', credits: [],
    milestones: [[12, 120.887080], [13, 133.605844750]].map(([percent_threshold, block_cost_usd]) => ({
      percent_threshold, block_cost_usd, reset_event_id: 0, captured_at_utc: '2026-05-09T01:00:00Z', marginal_cost_usd: null, seven_day_pct_at_crossing: 14,
    })),
    ...over,
  });
  const costs = () => Array.from(document.querySelectorAll('#mcw-5h-table tbody tr'), (row) => (row as HTMLTableRowElement).cells[2].textContent);
  const note = () => document.getElementById('mcw-5h-cost-note')?.textContent ?? null;
  async function open(...blocks: ReturnType<typeof block>[]) {
    mockFetch({
      source: 'claude', key: INDEX[1].key, label: INDEX[1].label, start_at_utc: null, end_at_utc: null,
      is_current: false, detail_stamp: INDEX[1].detail_stamp, segments: [], dividers: [], blocks,
    });
    updateSnapshot(makeEnv(INDEX_WITHOUT_BLOCKS));
    render(<CurrentWeekModal />);
    fireEvent.click(screen.getByLabelText('Older cycle'));
    await screen.findByText(`Block ${blocks.length} of ${blocks.length}`);
  }

  it.each([
    ['a close at the last reading', block(133.41962125), ['$120.89', '$133.61‡'], '$133.42', AT_LAST_READING],
    ['a close at the window’s end', block(133.41962125, { cost_basis: 'windowEnd' }), ['$120.89', '$133.61‡'], '$133.42', "the close is the frozen total at the window's end."],
    ['a server that does not say', block(133.41962125, { cost_basis: undefined }), ['$120.89', '$133.61‡'], '$133.42', "the close is the block's frozen total."],
    ['a zero close', block(0), ['$120.89‡', '$133.61‡'], '$0.00', AT_LAST_READING],
  ])('marks the crossings above %s and says what each amount is', async (_name, shown, expected, close, closeIs) => {
    await open(shown);
    expect(costs()).toEqual(expected);
    expect(document.getElementById('mcw-5h-table')!.getAttribute('aria-describedby')).toBe('mcw-5h-cost-note');
    expect(note()).toBe(`‡ = recorded above the block's frozen close, ${close}. The milestone is the amount observed at the crossing; ${closeIs}`);
  });

  it.each([
    ['a difference within the tolerance', block(133.60584475 - 5e-10)],
    ['a block with no close yet', block(1, { is_closed: false })],
  ])('marks nothing for %s', async (_name, shown) => {
    await open(shown);
    expect(costs()).toEqual(['$120.89', '$133.61']);
    expect(note()).toBeNull();
  });

  // The default view of a current cycle: the live envelope names the block until
  // it closes, and its own crossings are then compared with the fetched close.
  it.each([['still names', true], ['no longer names', false]])('marks the current cycle’s closed block while the envelope %s it', async (_name, live) => {
    const shown = block(133.41962125);
    mockFetch({
      source: 'claude', key: INDEX[0].key, label: INDEX[0].label, start_at_utc: null, end_at_utc: null,
      is_current: true, detail_stamp: INDEX[0].detail_stamp, segments: [], dividers: [],
      blocks: [block(200, { five_hour_window_key: 1789243800, block_start_at: '2026-05-08T19:00:00Z', five_hour_resets_at: '2026-05-09T00:00:00Z' }), shown],
    });
    const env = makeEnv([{ ...INDEX[0], block_count: 2 }, INDEX[1]]);
    if (live) {
      env.current_week!.five_hour_block = {
        block_start_at: shown.block_start_at, five_hour_window_key: shown.five_hour_window_key,
        seven_day_pct_at_block_start: 14, seven_day_pct_delta_pp: 0, crossed_seven_day_reset: false, credits: [],
      };
      env.current_week!.five_hour_milestones = shown.milestones as unknown as NonNullable<Envelope['current_week']>['five_hour_milestones'];
    }
    updateSnapshot(env);
    render(<CurrentWeekModal />);
    if (live) {
      expect([costs(), note()]).toEqual([['$120.89', '$133.61'], null]);
      fireEvent.click(screen.getByLabelText('Older block'));
      await screen.findByText('Block 1 of 2');
      fireEvent.click(screen.getByLabelText('Newer block'));
    }
    await waitFor(() => expect(costs()).toEqual(['$120.89', '$133.61‡']));
    expect(note()).toContain(AT_LAST_READING);
  });

  it('compares a crossing only with its own account’s block in a shared window', async () => {
    await open(block(133.41962125, { account_key: 'alice', account_label: 'Alice' }), block(200, { account_key: 'bob', account_label: 'Bob' }));
    expect([costs(), note()]).toEqual([['$120.89', '$133.61'], null]);
    fireEvent.click(screen.getByLabelText('Older block'));
    await screen.findByText('Block 1 of 2');
    expect(costs()).toEqual(['$120.89', '$133.61‡']);
  });
});
