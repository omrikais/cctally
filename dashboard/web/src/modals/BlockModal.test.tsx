// BlockModal — BL-1 (#251): the projected KV label spells out "min" so that,
// under the KV label's text-transform:uppercase, "191 MIN LEFT" reads
// unambiguously (not "191M LEFT" which looked like mega/million directly under
// the total-tokens count). Mirrors SessionModal.test.tsx's fetch-stub +
// OPEN_MODAL pattern.
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, render, screen, waitFor } from '@testing-library/react';
import { BlockModal } from './BlockModal';
import { _resetForTests, dispatch, updateSnapshot } from '../store/store';
import type { BlockDetail, Envelope } from '../types/envelope';

const BLOCK_DETAIL: BlockDetail = {
  start_at: '2026-06-01T00:00:00Z',
  end_at: '2026-06-01T05:00:00Z',
  actual_end_at: null,
  anchor: 'recorded',
  is_active: true,
  label: 'Jun 01 00:00 → 05:00',
  entries_count: 12,
  cost_usd: 12.34,
  total_tokens: 30_777_045,
  input_tokens: 1_000_000,
  output_tokens: 2_000_000,
  cache_creation_tokens: 500_000,
  cache_read_tokens: 300_000,
  cache_hit_pct: 50,
  facts_source: 'computed',
  models: [],
  burn_rate: { tokens_per_minute: 100, cost_per_hour: 5 },
  projection: { total_tokens: 40_000_000, total_cost_usd: 20, remaining_minutes: 191 },
  samples: [],
};

beforeEach(() => {
  _resetForTests();
  dispatch({ type: 'OPEN_MODAL', kind: 'block', blockStartAt: BLOCK_DETAIL.start_at });
  global.fetch = vi.fn(async () => (
    { ok: true, status: 200, json: async () => BLOCK_DETAIL } as Response
  )) as never;
});
afterEach(() => { vi.restoreAllMocks(); });

describe('BlockModal projection unit suffix (BL-1)', () => {
  it('spells out the projection remaining minutes as "191 min left"', async () => {
    render(<BlockModal />);
    const kv = await screen.findByText(/min left/);
    expect(kv.textContent).toContain('191 min left');
    expect(kv.textContent).not.toContain('191m left');
  });

  it('names the resolved IANA zone in both the title and the window bounds', async () => {
    updateSnapshot({
      generated_at: '2026-06-01T00:30:00Z',
      display: {
        tz: 'Asia/Jerusalem', resolved_tz: 'Asia/Jerusalem',
        offset_label: 'IDT', offset_seconds: 10800,
      },
    } as Envelope);
    global.fetch = vi.fn(async () => ({
      ok: true,
      status: 200,
      json: async () => ({ ...BLOCK_DETAIL, label: '03:00 Jun 01 IDT' }),
    } as Response)) as never;

    render(<BlockModal />);

    await screen.findByText(/03:00 Jun 01 IDT/);
    expect(screen.getAllByText('[Asia/Jerusalem]')).toHaveLength(2);
    expect(screen.getByRole('dialog')).toHaveAccessibleName(
      'Block · 03:00 Jun 01 IDT [Asia/Jerusalem]',
    );
  });
});

// #260 — the block detail "Cost by model" section reuses the shared
// `ModelCostBars` (History / Session / Projects parity), replacing the former
// bespoke segmented bar + legend (`.msess-costm`).
describe('BlockModal cost-by-model uses shared ModelCostBars (#260)', () => {
  it('renders ModelCostBars rows (not the bespoke segmented bar) for a multi-model block', async () => {
    global.fetch = vi.fn(async () => ({
      ok: true,
      status: 200,
      json: async () => ({
        ...BLOCK_DETAIL,
        models: [
          { model: 'claude-opus-4-5-20251101', display: 'opus-4-5', chip: 'opus', cost_usd: 12.3, cost_pct: 85 },
          { model: 'claude-haiku-4-5-20251001', display: 'haiku-4-5', chip: 'haiku', cost_usd: 2.1, cost_pct: 15 },
        ],
      }),
    } as Response)) as never;
    render(<BlockModal />);
    await screen.findByText('Cost by model');
    // The bespoke segmented bar + legend are gone.
    expect(document.querySelector('.msess-costm')).toBeNull();
    // ModelCostBars rendered one drill-bar row per model with the server
    // `display` label + fmt.usd2 cost, relative to the top model.
    const rows = document.querySelectorAll('.drill-bar-row');
    expect(rows).toHaveLength(2);
    expect(screen.getByText('opus-4-5')).toBeTruthy();
    expect(screen.getByText('haiku-4-5')).toBeTruthy();
    expect(screen.getByText('$12.30')).toBeTruthy();
    expect(screen.getByText('$2.10')).toBeTruthy();
    const bars = document.querySelectorAll('.drill-bar');
    expect((bars[0] as HTMLElement).style.getPropertyValue('--w')).toBe('100%');
  });
});

// #769 S2 P2-5: a frozen five-hour block serves its headline from the facts
// retained when it closed, while the trajectory below it is drawn from whatever
// entries the local cache holds now. Measured on a seeded store, one retained
// block served a $41.50 headline over seven entries above a four-sample
// trajectory ending at $18.60, and nothing on the page said the two figures
// came from different evidence. That divergence is what these cases pin.
//
// The two empty-`samples` cases pin the component against a payload shape the
// SERVER DOES NOT CURRENTLY PRODUCE: a block exists only where entries grouped
// into it, so a window with no cached entries yields no block and `/api/block`
// answers 404. They are here so the arm cannot start lying if that changes.
describe('BlockModal frozen-block evidence disclosure (#769 S2)', () => {
  const FROZEN: BlockDetail = {
    ...BLOCK_DETAIL,
    is_active: false,
    burn_rate: null,
    projection: null,
    facts_source: 'retained',
    samples: [],
  };

  function serve(detail: BlockDetail) {
    global.fetch = vi.fn(async () => (
      { ok: true, status: 200, json: async () => detail } as Response
    )) as never;
  }

  it('would not claim a retained block with an empty cache recorded no spend', async () => {
    serve(FROZEN);
    render(<BlockModal />);
    await screen.findByText(/retained when this block closed/);
    expect(screen.queryByText(/No spend recorded yet in this block/)).toBeNull();
  });

  it('would say why a retained block has no trajectory to draw', async () => {
    serve(FROZEN);
    render(<BlockModal />);
    const note = await screen.findByText(/retained when this block closed/);
    expect(note.textContent).toContain('no longer in the local cache');
    expect(note.textContent).toContain('no trajectory to draw');
  });

  it('warns that a retained block’s trajectory can differ from its headline', async () => {
    serve({
      ...FROZEN,
      samples: [
        { t: '2026-06-01T01:00:00Z', cum: 1.5 },
        { t: '2026-06-01T02:00:00Z', cum: 3.0 },
      ],
    });
    render(<BlockModal />);
    const note = await screen.findByText(/retained when this block closed/);
    expect(note.textContent).toContain('drawn from the entries currently in the local cache');
    expect(note.textContent).toContain('can differ');
    // The gap is the point: the headline is $12.34 and the trajectory ends at
    // $3.00, so the note names the second figure rather than leaving the reader
    // to infer it from the chart's vertical scale.
    expect(note.textContent).toContain('totals $3.00');
  });

  it('associates one retained-facts note with every retained figure, including an active block', async () => {
    serve({
      ...BLOCK_DETAIL,
      is_active: true,
      entries_count: 7,
      cost_usd: 41.5,
      total_tokens: 12_150_000,
      input_tokens: 7_000_000,
      output_tokens: 900_000,
      cache_creation_tokens: 250_000,
      cache_read_tokens: 4_000_000,
      cache_hit_pct: 4_000_000 / (7_000_000 + 250_000 + 4_000_000) * 100,
      facts_source: 'retained',
      samples: [
        { t: '2026-04-20T10:30:00Z', cum: 6.0 },
        { t: '2026-04-20T11:15:00Z', cum: 9.0 },
        { t: '2026-04-20T12:00:00Z', cum: 13.0 },
        { t: '2026-04-20T13:45:00Z', cum: 18.6 },
      ],
    });
    render(<BlockModal />);

    const note = await screen.findByText(/retained when this block closed/);
    expect(note).toHaveAttribute('id', 'block-retained-facts-note');

    const noteId = note.id;
    const figures = [
      ['Total cost: $41.50', '.kv-cost'],
      ['Total tokens: 12,150,000', '.m-hero .m-kv:nth-of-type(3)'],
      ['Input: 7,000,000', '.msess-tok-tile:nth-of-type(1)'],
      ['Output: 900,000', '.msess-tok-tile:nth-of-type(2)'],
      ['Cache create: 250,000', '.msess-tok-tile:nth-of-type(3)'],
      ['Cache read: 4,000,000', '.msess-tok-tile:nth-of-type(4)'],
      ['Cache hit %: 35.6%', '.msess-tok-tile.cache-hit'],
    ] as const;

    for (const [accessibleName, selector] of figures) {
      const figure = screen.getByRole('group', { name: accessibleName });
      expect(figure.matches(selector)).toBe(true);
      expect(figure).toHaveAttribute('aria-describedby', noteId);
      expect(figure).toHaveAccessibleDescription(note.textContent ?? '');
    }

    // The active block's projection remains computed detail, not retained
    // facts, so it must not inherit the retained-facts qualification.
    const projection = screen.getByText(/Projected ·/).closest('.m-kv');
    expect(projection).not.toBeNull();
    expect(projection).not.toHaveAttribute('aria-describedby');
  });

  it('does not point computed figures at a retained-facts note', async () => {
    serve({ ...BLOCK_DETAIL, facts_source: 'computed' });
    render(<BlockModal />);

    await screen.findByText('Total cost');
    expect(document.getElementById('block-retained-facts-note')).toBeNull();
    expect(document.querySelectorAll('[aria-describedby]')).toHaveLength(0);
  });

  it('keeps the computed empty state, and adds no note, when nothing is retained', async () => {
    serve({ ...FROZEN, facts_source: 'computed', cost_usd: 0, entries_count: 0 });
    render(<BlockModal />);
    await screen.findByText(/No spend recorded yet in this block/);
    expect(screen.queryByText(/retained when this block closed/)).toBeNull();
  });

  // #876 — the retained cost says how much of the window it covers.
  it.each([
    ['lastObservation', 'Counts usage up to the last reading, 03:42 UTC'],
    ['windowEnd', "Counts usage through the window's end"],
  ] as const)('says in view what a %s cost covers', async (cost_basis, text) => {
    serve({ ...FROZEN, cost_basis, last_observed_at: '2026-06-01T03:42:00Z' });
    render(<BlockModal />);
    const note = await screen.findByText(text);
    expect(screen.getByRole('group', { name: 'Total cost: $12.34' }))
      .toHaveAccessibleDescription(expect.stringContaining(note.textContent!));
  });

  // A last reading at the reset left nothing out, so the cost is the window's
  // whole cost, as the panel, the CLI and the shared report already say.
  it.each(['2026-06-01T05:00:00Z', '2026-06-01T05:00:01Z'])(
    'makes no cutoff claim when the last reading is %s', async (last_observed_at) => {
      serve({
        ...FROZEN, end_at: '2026-06-01T05:00:00+00:00',
        cost_basis: 'lastObservation', last_observed_at,
      });
      render(<BlockModal />);
      await screen.findByText('Total cost');
      expect(screen.queryByText(/Counts usage/)).toBeNull();
    });

  it.each([null, undefined])('claims no coverage for a %s basis', async (cost_basis) => {
    serve({ ...FROZEN, cost_basis, last_observed_at: '2026-06-01T03:42:00Z' });
    render(<BlockModal />);
    await screen.findByText('Total cost');
    expect(screen.queryByText(/Counts usage/)).toBeNull();
  });
});

// #1168 — a row of the All view belongs to a listing the server can have moved
// on from. The modal names that listing, and when the block no longer matches
// it, says so instead of showing another block or a live-looking old one.
describe('BlockModal for a listed block (#1168)', () => {
  const STALE = "This block's details no longer match the listing. Check the updated Blocks panel.";
  const REFUSED = {
    ok: false, status: 409, json: async () => ({ code: 'block_stale' }),
  } as Response;
  const served = (detail: BlockDetail) => (
    { ok: true, status: 200, json: async () => detail } as Response);
  let answer: Response;

  const tick = (generated_at: string) => act(async () => {
    updateSnapshot({ generated_at } as Envelope);
  });
  const open = (blockKey: string) => dispatch({
    type: 'OPEN_MODAL', kind: 'block', blockStartAt: BLOCK_DETAIL.start_at, blockKey,
  });

  beforeEach(() => {
    updateSnapshot({ generated_at: '2026-06-01T01:30:00Z' } as Envelope);
    open('v1:block/a');
    answer = served(BLOCK_DETAIL);
    global.fetch = vi.fn(async () => answer) as never;
  });

  it('asks for the listed row and drops its data when another row is opened', async () => {
    render(<BlockModal />);
    await screen.findByText('$12.34');
    const start = encodeURIComponent(BLOCK_DETAIL.start_at);
    expect(vi.mocked(global.fetch).mock.calls.map(([url]) => url))
      .toEqual([`/api/block/${start}?key=v1%3Ablock%2Fa`]);

    answer = REFUSED;
    await act(async () => { open('v1:block/b'); });
    expect(vi.mocked(global.fetch).mock.lastCall?.[0])
      .toBe(`/api/block/${start}?key=v1%3Ablock%2Fb`);
    expect(await screen.findByText(STALE)).toHaveClass('modal-error');
    expect(screen.queryByText('$12.34')).toBeNull();
  });

  it('keeps a loaded block without its live parts until an answer replaces it', async () => {
    render(<BlockModal />);
    await screen.findByText('● Active');
    expect(screen.getByText('1h 30m')).toBeInTheDocument();

    answer = REFUSED;
    await tick('2026-06-01T02:00:00Z');
    await tick('2026-06-01T02:30:00Z');
    expect(await screen.findByRole('status')).toHaveTextContent(STALE);
    expect(screen.getByText('$12.34')).toBeInTheDocument();
    expect(screen.getByText('1h 30m')).toBeInTheDocument();
    expect(screen.queryByText('● Active')).toBeNull();
    expect(screen.queryByText(/project/i)).toBeNull();
    expect(screen.queryByText(/^proj /)).toBeNull();

    answer = served({ ...BLOCK_DETAIL, cost_usd: 15 });
    await tick('2026-06-01T03:00:00Z');
    await waitFor(() => expect(screen.getByText('$15.00')).toBeInTheDocument());
    expect(screen.queryByRole('status')).toBeNull();
    expect(screen.getByText('● Active')).toBeInTheDocument();
    expect(screen.getByText('3h 00m')).toBeInTheDocument();
  });
});
