import { act, fireEvent, render, screen } from '@testing-library/react';
import { beforeEach, describe, it, expect, vi } from 'vitest';
import { BlocksPanel } from './BlocksPanel';
import { _resetForTests, dispatch, getState, updateSnapshot } from '../store/store';
import type { BlocksPanelRow, Envelope } from '../types/envelope';
import fixture from '../../__tests__/fixtures/envelope.json';
import {
  ACCOUNT_A,
  ACCOUNT_B,
  makeDecoratedCodexSourceData,
} from '../test-utils/sourceEnvelope';
import { openActiveOrNewestBlockModal } from '../store/actions';
import { openPanelByPosition } from '../lib/openPanelByPosition';

beforeEach(() => {
  localStorage.clear();
  _resetForTests();
});

function baseEnvelope(): Envelope {
  return {
    envelope_version: 2,
    generated_at: '2026-07-01T10:00:00Z',
    last_sync_at: null, sync_age_s: null, last_sync_error: null,
    header: {
      week_label: 'wk Jul 1', used_pct: 0, five_hour_pct: null,
      dollar_per_pct: null, forecast_pct: null, forecast_verdict: 'ok',
      vs_last_week_delta: null,
    },
    current_week: null, forecast: null, trend: null,
    weekly: { rows: [] }, monthly: { rows: [] }, blocks: { rows: [] },
    daily: { rows: [], quantile_thresholds: [], peak: null },
    sessions: { total: 0, sort_key: 'started_desc', rows: [] },
    projects: null,
    display: { tz: 'local', resolved_tz: 'Etc/UTC', offset_label: 'UTC', offset_seconds: 0 },
    alerts: [],
    alerts_settings: { enabled: true, weekly_thresholds: [], five_hour_thresholds: [], budget_thresholds: [] },
  };
}

function blockRow(over: Partial<BlocksPanelRow>): BlocksPanelRow {
  return {
    start_at: '2026-07-01T00:00:00Z', end_at: '2026-07-01T05:00:00Z',
    anchor: 'recorded', is_active: false, cost_usd: 2.0, models: [],
    label: 'Block', ...over,
  };
}

describe('BlocksPanel uncap (#264 S4 A2)', () => {
  it('renders every block row (no 3-cap) so all are reachable via scroll', () => {
    const rows = Array.from({ length: 6 }, (_, i) => blockRow({
      start_at: `2026-07-0${i + 1}T00:00:00Z`,
      end_at: `2026-07-0${i + 1}T05:00:00Z`,
      label: `Block ${i}`,
      cost_usd: (i + 1) * 2,
    }));
    const env = baseEnvelope();
    env.blocks = { rows, total_cost_usd: 42 };
    updateSnapshot(env);
    render(<BlocksPanel />);
    expect(screen.getAllByText(/Block \d/)).toHaveLength(6);
  });

  it('names the resolved IANA zone beside a block label that only has an abbreviation', () => {
    const env = baseEnvelope();
    env.display = {
      tz: 'Asia/Jerusalem', resolved_tz: 'Asia/Jerusalem',
      offset_label: 'IDT', offset_seconds: 10800,
    };
    env.blocks = {
      rows: [blockRow({ label: '18:00 Aug 20 IDT' })],
      total_cost_usd: 2,
    };
    updateSnapshot(env);

    render(<BlocksPanel />);

    expect(screen.getByText('[Asia/Jerusalem]')).toBeInTheDocument();
    expect(screen.getByRole('button', {
      name: 'Open detail for block starting 18:00 Aug 20 IDT [Asia/Jerusalem]',
    })).toBeInTheDocument();
  });
});

describe('BlocksPanel empty-week ⤢ (#265 D)', () => {
  it('disables the expand button when there are no blocks this week', () => {
    updateSnapshot(baseEnvelope()); // blocks.rows === []
    const { container } = render(<BlocksPanel />);
    const expand = container.querySelector('.panel-expand') as HTMLButtonElement;
    expect(expand).not.toBeNull();
    expect(expand.disabled).toBe(true);
  });

  it('leaves the expand button enabled when the week has blocks', () => {
    const env = baseEnvelope();
    env.blocks = { rows: [blockRow({})], total_cost_usd: 2 };
    updateSnapshot(env);
    const { container } = render(<BlocksPanel />);
    expect((container.querySelector('.panel-expand') as HTMLButtonElement).disabled).toBe(false);
  });

  it('keeps Codex Blocks truthfully disabled when no retained 300-minute block exists', () => {
    const env = structuredClone(fixture) as unknown as Envelope;
    env.sources!.codex.data!.quota.histories = env.sources!.codex.data!.quota.histories
      .filter((row) => row.window_minutes !== 300);
    env.sources!.codex.data!.quota.blocks = [];
    updateSnapshot(env);
    dispatch({ type: 'SET_ACTIVE_SOURCE', source: 'codex' });

    const { container } = render(<BlocksPanel />);

    expect(container.querySelector('[data-source="codex"]')).not.toBeNull();
    expect((container.querySelector('.panel-expand') as HTMLButtonElement).disabled).toBe(true);
    // The scope statement is unchanged; it moved from the h2 onto the
    // wrapping sub-line, because inside the h2 it truncated at 390px.
    expect(container.querySelector('.panel-range-note')!.textContent)
      .toBe('optional 5h · current cycle');
    expect(screen.getByText('No native 5-hour window is currently reported; the 7-day Codex cycle remains available.')).toBeInTheDocument();
  });

  it('keeps native 5-hour framing when Codex reports a 300-minute window', () => {
    const env = structuredClone(fixture) as unknown as Envelope;
    env.sources!.codex.data!.quota.blocks = [];
    updateSnapshot(env);
    dispatch({ type: 'SET_ACTIVE_SOURCE', source: 'codex' });

    const { container } = render(<BlocksPanel />);

    expect(container.querySelector('.panel-range-note')!.textContent)
      .toBe('5h · current cycle');
    expect(container.querySelector('.panel-range-note')!.textContent)
      .not.toContain('optional');
    expect(screen.getByText('No 5-hour activity blocks in the current Codex cycle.')).toBeInTheDocument();
  });
});

describe('BlocksPanel source-bound detail routing (#319 Task 1)', () => {
  it('All labels each retained five-hour row with its provider owner', () => {
    const env = structuredClone(fixture) as unknown as Envelope;
    env.sources!.claude.data!.quota.blocks = [{
      key: 'opaque:server-issued-block-key',
      source: 'claude',
      start_at: '2026-04-24T08:00:00Z',
      end_at: '2026-04-24T13:00:00Z',
      anchor: 'recorded',
      is_active: true,
      cost_usd: 4.2,
      models: [],
      label: '08:00 Apr 24 UTC',
    }];
    updateSnapshot(env);
    dispatch({ type: 'SET_ACTIVE_SOURCE', source: 'all' });
    const { container } = render(<BlocksPanel />);

    expect(container.querySelector('.source-chip--claude')).toHaveTextContent('Claude');
    expect(container.querySelector('.source-chip--codex')).toHaveTextContent('Codex');
  });

  it('All names the Codex account in both the chip and accessible row name', () => {
    const env = structuredClone(fixture) as unknown as Envelope;
    const codex = makeDecoratedCodexSourceData();
    codex.quota.blocks = [{
      ...codex.quota.blocks[0],
      account_key: ACCOUNT_A,
    }];
    // #583 S3 §4: physical entry only — the All mirror publishes null.
    env.sources!.codex.data = codex;
    updateSnapshot(env);
    dispatch({ type: 'SET_ACTIVE_SOURCE', source: 'all' });

    render(<BlocksPanel />);

    expect(screen.getByTestId('block-account-chip'))
      .toHaveTextContent('work@example.com');
    expect(screen.getByRole('button', {
      name: 'Open detail for work@example.com block starting 13:00 Apr 24 UTC [Etc/UTC], 42% used',
    })).toBeInTheDocument();
  });

  it('All keeps a Claude block when the optional Codex five-hour window is absent', () => {
    const env = structuredClone(fixture) as unknown as Envelope;
    env.sources!.codex.data!.quota.histories = env.sources!.codex.data!.quota.histories
      .filter((row) => row.window_minutes !== 300);
    env.sources!.codex.data!.quota.blocks = [];
    env.sources!.claude.data!.quota.blocks = [{
      key: 'opaque:server-issued-block-key',
      source: 'claude',
      start_at: '2026-04-24T08:00:00Z',
      end_at: '2026-04-24T13:00:00Z',
      anchor: 'recorded',
      is_active: true,
      cost_usd: 4.2,
      models: [],
      label: '08:00 Apr 24 UTC',
    }];
    updateSnapshot(env);
    dispatch({ type: 'SET_ACTIVE_SOURCE', source: 'all' });
    const { container } = render(<BlocksPanel />);

    expect(screen.getByRole('button', { name: 'Open detail for block starting 08:00 Apr 24 UTC [Etc/UTC]' })).toBeInTheDocument();
    expect(container.querySelector('.source-chip--claude')).toHaveTextContent('Claude');
    expect(container.querySelector('.source-chip--codex')).toBeNull();
  });

  it('All routes a Claude-backed row through the canonical Block modal', () => {
    const env = structuredClone(fixture) as unknown as Envelope;
    env.sources!.claude.data!.quota.blocks = [{
      key: 'opaque:server-issued-block-key',
      source: 'claude',
      start_at: '2026-04-24T08:00:00Z',
      end_at: '2026-04-24T13:00:00Z',
      anchor: 'recorded',
      is_active: true,
      cost_usd: 4.2,
      models: [],
      label: '08:00 Apr 24 UTC',
    }];
    updateSnapshot(env);
    dispatch({ type: 'SET_ACTIVE_SOURCE', source: 'all' });
    render(<BlocksPanel />);

    fireEvent.click(screen.getByRole('button', {
      name: 'Open detail for block starting 08:00 Apr 24 UTC [Etc/UTC]',
    }));

    expect(getState().openModal).toBe('block');
    expect(getState().openBlockStartAt).toBe('2026-04-24T08:00:00Z');
    expect(getState().openSourceDetail).toBeNull();
  });

  it('All expand uses the canonical Block modal for its active Claude row', () => {
      // #556 S2 §6.4 — the blocks list interleaves chronologically now, and
      // the "open the active block" affordance takes the FIRST DISPLAYED
      // active row. The fixture's Codex five-hour window starts 13:00, so the
      // Claude block under test starts later than it: this case is about
      // ROUTING a Claude-backed row through the canonical modal, and it must
      // not silently become a test of which provider happens to sort first.
    const env = structuredClone(fixture) as unknown as Envelope;
    env.sources!.claude.data!.quota.blocks = [{
      key: 'opaque:server-issued-block-key',
      source: 'claude',
      start_at: '2026-04-24T18:00:00Z',
      end_at: '2026-04-24T23:00:00Z',
      anchor: 'recorded',
      is_active: true,
      cost_usd: 4.2,
      models: [],
      label: '18:00 Apr 24 UTC',
    }];
    updateSnapshot(env);
    dispatch({ type: 'SET_ACTIVE_SOURCE', source: 'all' });
    render(<BlocksPanel />);

    fireEvent.click(screen.getByRole('button', { name: 'Open Blocks' }));

    expect(getState().openModal).toBe('block');
    expect(getState().openBlockStartAt).toBe('2026-04-24T18:00:00Z');
    expect(getState().openSourceDetail).toBeNull();
  });
});

// #1168 — the All view can show an older Claude listing than the Claude view,
// both with a block at one start. Without the row's key the modal opened the
// other listing's block and its cost.
describe('BlocksPanel names the listing it opens from (#1168)', () => {
  const start_at = '2026-04-24T18:00:00Z';
  const row = (label: string) => blockRow({ start_at, end_at: '2026-04-24T23:00:00Z', label });

  it('All sends the clicked row\'s key and the Claude view none', () => {
    const env = structuredClone(fixture) as unknown as Envelope;
    env.sources!.claude.data!.quota.blocks = [
      { ...row('first'), key: 'opaque:first', source: 'claude' },
      { ...row('second'), key: 'opaque:second', source: 'claude' },
    ];
    env.blocks = { rows: [row('current')], total_cost_usd: 2 };
    updateSnapshot(env);
    render(<BlocksPanel />);

    for (const [source, label, key] of [
      ['all', 'first', 'opaque:first'],
      ['all', 'second', 'opaque:second'],
      ['claude', 'current', null],
    ] as const) {
      act(() => dispatch({ type: 'SET_ACTIVE_SOURCE', source }));
      fireEvent.click(screen.getByRole('button', {
        name: `Open detail for block starting ${label} [Etc/UTC]`,
      }));
      expect(getState().openBlockStartAt).toBe(start_at);
      expect(getState().openBlockKey).toBe(key);
    }
  });
});

// #798 — the row must identify the same retained-facts decision that supplied
// its displayed totals. This is deliberately independent of `is_active`: the
// retained fixture is active by the wall clock even though its block is closed.
describe('#798 — Blocks row facts provenance', () => {
  it('marks retained active totals while leaving computed rows unmarked', () => {
    const env = baseEnvelope();
    const retainedModel = {
      model: 'claude-opus-4-1', display: 'opus-4-1', chip: 'opus' as const,
      cost_usd: 27.5, cost_pct: (27.5 / 41.5) * 100,
    };
    env.blocks = {
      rows: [
        Object.assign(blockRow({
          start_at: '2026-07-01T10:00:00Z',
          end_at: '2026-07-01T15:00:00Z',
          label: 'Retained active', is_active: true, cost_usd: 41.5,
          models: [retainedModel],
        }), { facts_source: 'retained' as const }),
        Object.assign(blockRow({
          start_at: '2026-07-01T05:00:00Z',
          end_at: '2026-07-01T10:00:00Z',
          label: 'Computed', is_active: false, cost_usd: 18.6,
        }), { facts_source: 'computed' as const }),
      ],
      total_cost_usd: 60.1,
    };
    updateSnapshot(env);

    const { container } = render(<BlocksPanel />);
    const rows = [...container.querySelectorAll('.blocks-row')];
    expect(rows).toHaveLength(2);
    expect(rows[0]).toHaveTextContent('$41.50');
    expect(rows[0]).toHaveTextContent('opus-4-1');
    expect(rows[0].querySelector('[data-testid="block-facts-chip"]'))
      .toHaveTextContent('Retained');
    expect(rows[0]).toHaveAccessibleName(/retained totals from block close/i);
    expect(rows[1].querySelector('[data-testid="block-facts-chip"]')).toBeNull();
  });

  it('carries the Claude cue into All rows without labelling Codex rows', () => {
    const env = structuredClone(fixture) as unknown as Envelope;
    env.sources!.claude.data!.quota.blocks = [
      {
        key: 'block:claude-retained', source: 'claude',
        start_at: '2026-04-24T08:00:00Z', end_at: '2026-04-24T13:00:00Z',
        anchor: 'recorded', is_active: true, cost_usd: 41.5, models: [],
        label: '08:00 Apr 24 UTC', facts_source: 'retained' as const,
      },
    ];
    updateSnapshot(env);
    dispatch({ type: 'SET_ACTIVE_SOURCE', source: 'all' });

    const { container } = render(<BlocksPanel />);
    const claudeRow = container.querySelector('.source-chip--claude')!
      .closest('.blocks-row')!;
    const codexRow = container.querySelector('.source-chip--codex')!
      .closest('.blocks-row')!;
    expect(claudeRow.querySelector('[data-testid="block-facts-chip"]'))
      .toHaveTextContent('Retained');
    expect(codexRow.querySelector('[data-testid="block-facts-chip"]')).toBeNull();
  });
});

// #876 — a cost that stops at the last usage reading reads as the window's whole
// cost unless the row and a visible footer line say otherwise.
describe('BlocksPanel partial costs (#876)', () => {
  const RETAINED = {
    start_at: '2026-07-01T05:00:00Z', end_at: '2026-07-01T10:00:00Z',
    facts_source: 'retained' as const, cost_usd: 41.5,
  };
  function costs(over: Partial<BlocksPanelRow>) {
    const env = baseEnvelope();
    env.blocks = { rows: [blockRow({ ...RETAINED, ...over }), blockRow({})] };
    updateSnapshot(env);
    const { container } = render(<BlocksPanel />);
    return {
      cells: [...container.querySelectorAll('.blocks-row .cost')]
        .map((cell) => cell.textContent),
      foot: container.querySelector('.panel-foot')!.textContent,
      name: container.querySelector('.blocks-row')!.getAttribute('aria-label'),
    };
  }

  it('marks a cost that stops before the reset and explains the mark in the footer', () => {
    const { cells, foot, name } = costs({
      cost_basis: 'lastObservation', last_observed_at: '2026-07-01T08:12:00Z',
    });
    expect(cells).toEqual(['$41.50†', '$2.00']);
    expect(foot).toContain('† = cost counted only up to the last usage reading');
    expect(name).toContain('cost counted only up to the last usage reading');
  });

  it.each([
    ['a cost through the window’s end', 'windowEnd', '2026-07-01T08:12:00Z'],
    ['a last reading at the reset', 'lastObservation', '2026-07-01T10:00:00Z'],
    ['an unknown basis', null, '2026-07-01T08:12:00Z'],
    ['an older server', undefined, undefined],
  ] as const)('leaves %s unmarked', (_case, cost_basis, last_observed_at) => {
    const { cells, foot, name } = costs({ cost_basis, last_observed_at });
    expect(cells).toEqual(['$41.50', '$2.00']);
    expect(foot).not.toContain('†');
    expect(name).not.toContain('last usage reading');
  });
});

// #556 S2 §6.4 — the footer keeps its sum and says what the sum is made of.
describe('#556 S2 — the All blocks footer', () => {
  function allBlocksEnvelope(): Envelope {
    const env = structuredClone(fixture) as unknown as Envelope;
    env.sources!.claude.data!.quota.blocks = [{
      key: 'block:claude-a', source: 'claude',
      start_at: '2026-04-24T08:00:00Z', end_at: '2026-04-24T13:00:00Z',
      anchor: 'recorded', is_active: true, cost_usd: 4, models: [],
      label: '08:00 Apr 24 UTC',
    }];
    env.sources!.codex.data!.quota.blocks = [{
      key: 'block:codex-a', source: 'codex', label: '13:00 Apr 24 UTC',
      window_minutes: 300, start_at: '2026-04-24T13:00:00Z',
      end_at: '2026-04-24T18:00:00Z', resets_at: '2026-04-24T18:00:00Z',
      current_percent: 20, orphaned: false, is_active: true, cost_usd: 6,
      model_breakdowns: [],
    }];
    return env;
  }

  beforeEach(() => {
    updateSnapshot(allBlocksEnvelope());
    dispatch({ type: 'SET_ACTIVE_SOURCE', source: 'all' });
  });

  it('keeps the summed total and names the per-provider counts and costs', () => {
    // The blocks contract requires the footer to equal the sum of the
    // DISPLAYED rows, so the total stays. What was missing beside it is the
    // attribution, and a statement of what the interleaved list actually spans.
    const { container } = render(<BlocksPanel />);
    const foot = container.querySelector('.panel-foot');
    expect(foot!.textContent).toContain('$10.00');
    expect(foot!.textContent).toContain('Claude 1 block $4.00');
    expect(foot!.textContent).toContain('Codex 1 block $6.00');
  });

  it('states coverage as the displayed interval, never as a shared cycle', () => {
    const { container } = render(<BlocksPanel />);
    const foot = container.querySelector('.panel-foot');
    expect(foot!.textContent).toContain('Apr 24');
    // Two independent five-hour clocks. The footer must not imply the rows
    // form one continuous run or share a reset.
    expect(foot!.textContent).not.toMatch(/continuous|shared cycle|combined cycle/i);
  });

  it('leaves the single-provider footer alone', () => {
    dispatch({ type: 'SET_ACTIVE_SOURCE', source: 'claude' });
    const { container } = render(<BlocksPanel />);
    expect(container.querySelector('.panel-foot')!.textContent)
      .not.toContain('Claude 1 block');
  });
});


// #556 S2 QA P2-11 — the expand affordance's target changed, and nothing
// pinned it.
//
// `const row = allRows.find((item) => item.is_active) ?? allRows[0]` is
// byte-identical to `main`. What changed underneath it is `presentationBlocks`:
// `[...claude, ...codex]` became a chronological merge, so "the first displayed
// active row" is now the NEWEST active window rather than always a Claude one.
// That is the correct behaviour for a time-ordered list — the affordance opens
// what the eye lands on first — but it is a real routing change on a rule the
// plan listed as unchanged, so it gets a test.
describe('#556 S2 — which block the expand affordance opens under All', () => {
  function withActiveBlocks(claudeStart: string, codexStart: string): Envelope {
    const env = structuredClone(fixture) as unknown as Envelope;
    env.sources!.claude.data!.quota.blocks = [{
      key: 'block:claude-active', source: 'claude',
      start_at: claudeStart, end_at: '2026-04-24T23:00:00Z',
      anchor: 'recorded', is_active: true, cost_usd: 4, models: [],
      label: 'Claude active',
    }];
    env.sources!.codex.data!.quota.blocks = [{
      key: 'block:codex-active', source: 'codex', label: 'Codex active',
      window_minutes: 300, start_at: codexStart,
      end_at: '2026-04-24T23:00:00Z', resets_at: '2026-04-24T23:00:00Z',
      current_percent: 20, orphaned: false, is_active: true, cost_usd: 6,
      model_breakdowns: [],
    }];
    return env;
  }

  it('opens the NEWEST active window, which can be the Codex one', () => {
    // Under `[...claude, ...codex]` this opened the Claude block regardless of
    // when either started. Under the time-ordered list the newer Codex window
    // sorts first and is what the affordance targets.
    updateSnapshot(withActiveBlocks('2026-04-24T08:00:00Z', '2026-04-24T18:00:00Z'));
    dispatch({ type: 'SET_ACTIVE_SOURCE', source: 'all' });
    render(<BlocksPanel />);

    fireEvent.click(screen.getByRole('button', { name: 'Open Blocks' }));

    expect(getState().openSourceDetail).toEqual({
      source: 'codex', resource: 'block', key: 'block:codex-active',
      // #769 S9: the undecorated fixture publishes no `account_key`, so the
      // opener records null rather than synthesising `unattributed`.
      accountKey: null,
    });
    expect(getState().openModal).not.toBe('block');
  });

  it('opens the Claude one when IT is the newest, through the canonical modal', () => {
    updateSnapshot(withActiveBlocks('2026-04-24T18:00:00Z', '2026-04-24T08:00:00Z'));
    dispatch({ type: 'SET_ACTIVE_SOURCE', source: 'all' });
    render(<BlocksPanel />);

    fireEvent.click(screen.getByRole('button', { name: 'Open Blocks' }));

    expect(getState().openModal).toBe('block');
    expect(getState().openBlockStartAt).toBe('2026-04-24T18:00:00Z');
    expect(getState().openSourceDetail).toBeNull();
  });

  it('leaves the 7-key shortcut on the legacy Claude blocks collection', () => {
    // `openActiveOrNewestBlockModal` reads `snapshot.blocks.rows`, the
    // top-level Claude panel, NOT `presentationBlocks`. The ordering change
    // cannot reach it, so the digit shortcut still opens a Claude block under
    // every selection.
    const env = withActiveBlocks('2026-04-24T08:00:00Z', '2026-04-24T18:00:00Z');
    env.blocks = { rows: [{
      start_at: '2026-04-24T08:00:00Z', end_at: '2026-04-24T13:00:00Z',
      anchor: 'recorded', is_active: true, cost_usd: 4, models: [],
      label: '08:00 Apr 24 UTC',
    }] } as never;
    updateSnapshot(env);
    dispatch({ type: 'SET_ACTIVE_SOURCE', source: 'all' });

    openActiveOrNewestBlockModal();

    expect(getState().openModal).toBe('block');
    expect(getState().openBlockStartAt).toBe('2026-04-24T08:00:00Z');
    expect(getState().openSourceDetail).toBeNull();
  });
});


// #556 S2 QA — Blocks was the worst-truncated header on the board. Measured at
// 390px before this change: clientWidth 126 against scrollWidth 267, 47%
// visible, so `Blocks (5h · current provider cycles)` rendered as "Blocks (5h ·
// curren…" and the composition — which cycles the rows come from — was the
// part cut away. The whole scope statement moves, unshortened, onto
// `.panel-range-note`, the wrapping full-width sub-line Projects introduced.
// It moves WHOLE rather than splitting unit-in-h2 / cycle-on-the-note, because
// `Blocks (optional 5h)` alone still measured 161px against the 126px the
// actions cluster leaves — 78%, clipping the unit.
describe('#556 S2 QA — the Blocks composition is off the h2', () => {
  it('states the provider cycles on the sub-line under All, not in the h2', () => {
    const env = structuredClone(fixture) as unknown as Envelope;
    updateSnapshot(env);
    dispatch({ type: 'SET_ACTIVE_SOURCE', source: 'all' });

    const { container } = render(<BlocksPanel />);

    expect(container.querySelector('.panel-header h2')!.textContent!.trim())
      .toBe('Blocks');
    expect(container.querySelector('.panel-range-note')!.textContent)
      .toBe('5h · current provider cycles');
  });

  it('states the Claude week on the sub-line too, so one panel has one pattern', () => {
    const env = structuredClone(fixture) as unknown as Envelope;
    updateSnapshot(env);
    dispatch({ type: 'SET_ACTIVE_SOURCE', source: 'claude' });

    const { container } = render(<BlocksPanel />);

    expect(container.querySelector('.panel-header h2')!.textContent!.trim())
      .toBe('Blocks');
    expect(container.querySelector('.panel-range-note')!.textContent)
      .toBe('5h · current week');
  });

  it('renders the sub-line as a SIBLING of the header, which is what lets it wrap', () => {
    updateSnapshot(structuredClone(fixture) as unknown as Envelope);
    dispatch({ type: 'SET_ACTIVE_SOURCE', source: 'all' });
    const { container } = render(<BlocksPanel />);
    expect(container.querySelector('.panel-header .panel-range-note')).toBeNull();
    const note = container.querySelector('.panel-range-note')!;
    expect(note.parentElement!.querySelector(':scope > .panel-header')).not.toBeNull();
  });
});

// #769 S9 QA P2 — the row that opened a block detail names its own account.
//
// Two Codex accounts that observed one physical quota window publish two
// separately labelled rows carrying ONE opaque resource key, because
// `dashboard_resource_key("block", "codex", …)` is built from root, logical
// limit key, observed slot, window minutes and reset — and never the account.
// Under "All accounts" the modal resolved no qualifier, both rows issued the
// identical unqualified URL, and `source_detail_lookup` answered both from the
// first published row: one of the two rows opened the other account's block.
//
// The row already carries its own `accountKey` (`row.account_key ?? null`),
// so the opener forwards it regardless of the focus control's setting.
describe('#769 S9 — a block row opens its OWN account detail', () => {
  const SHARED_KEY = 'block:one-physical-window';

  function twoAccountBlocks(): Envelope {
    const env = structuredClone(fixture) as unknown as Envelope;
    const codex = makeDecoratedCodexSourceData();
    const base = codex.quota.blocks[0];
    // One physical window observed by both accounts: identical opaque key,
    // different owners. This is the shape that produced the mismatch.
    codex.quota.blocks = [
      { ...base, key: SHARED_KEY, account_key: ACCOUNT_A },
      { ...base, key: SHARED_KEY, account_key: ACCOUNT_B },
    ];
    env.sources!.codex.data = codex;
    return env;
  }

  it('forwards each row account while focus is on All accounts', () => {
    updateSnapshot(twoAccountBlocks());
    dispatch({ type: 'SET_ACTIVE_SOURCE', source: 'codex' });
    render(<BlocksPanel />);

    const rows = screen.getAllByRole('button', { name: /^Open detail for / });
    const blockRows = rows.filter((el) => el.classList.contains('blocks-row'));
    expect(blockRows).toHaveLength(2);

    fireEvent.click(blockRows[0]);
    expect(getState().openSourceDetail).toEqual({
      source: 'codex', resource: 'block', key: SHARED_KEY, accountKey: ACCOUNT_A,
    });

    dispatch({ type: 'CLOSE_SOURCE_DETAIL' });
    fireEvent.click(blockRows[1]);
    expect(getState().openSourceDetail).toEqual({
      source: 'codex', resource: 'block', key: SHARED_KEY, accountKey: ACCOUNT_B,
    });
  });

  it('forwards no account when the wire published none', () => {
    const env = structuredClone(fixture) as unknown as Envelope;
    updateSnapshot(env);
    dispatch({ type: 'SET_ACTIVE_SOURCE', source: 'codex' });
    render(<BlocksPanel />);

    const row = screen.getAllByRole('button', { name: /^Open detail for / })
      .filter((el) => el.classList.contains('blocks-row'))[0];
    fireEvent.click(row);
    // `null`, never the `unattributed` sentinel: the wire published nothing.
    expect(getState().openSourceDetail!.accountKey).toBeNull();
  });
});

// #1074 — a Codex 5-hour window can belong to one model's separate limit. The
// row says whose percentage it shows, and a model's limit never reads as the
// account's usage.
describe('#1074 — a Codex row states its usage and its limit', () => {
  const POOL = 'gpt-5.3-codex-spark';

  /** An active Spark-only row above the account's own finished one. */
  function poolFirst(): Envelope {
    const env = structuredClone(fixture) as unknown as Envelope;
    const quota = env.sources!.codex.data!.quota;
    const base = quota.blocks[0];
    quota.blocks = [
      {
        ...base, key: 'block:pool', label: '06:30 Jul 14 UTC', current_percent: 41,
        is_active: true, model_scoped: true, model_pool: POOL,
      },
      {
        ...base, key: 'block:account', label: '04:00 Jul 14 UTC', current_percent: 9,
        is_active: false, model_pools: [{ model_pool: POOL, current_percent: 36 }],
      },
    ];
    return env;
  }

  function renderRows(env: Envelope): HTMLElement[] {
    updateSnapshot(env);
    dispatch({ type: 'SET_ACTIVE_SOURCE', source: 'codex' });
    const { container } = render(<BlocksPanel />);
    return [...container.querySelectorAll<HTMLElement>('.blocks-row')];
  }

  it('shows each percentage, and names the pool on the model-only row alone', () => {
    const [pool, account] = renderRows(poolFirst());

    expect(account).toHaveTextContent('9% used');
    expect(account).not.toHaveTextContent('36%');
    expect(account.querySelector('[data-testid="block-pool-chip"]')).toBeNull();
    expect(account).toHaveAccessibleName(/9% used/);
    expect(account).not.toHaveAccessibleName(/not account usage/);

    expect(pool).toHaveTextContent('41% used');
    const chip = pool.querySelector('[data-testid="block-pool-chip"]')!;
    expect(chip.textContent).not.toBe('');
    expect(chip.getAttribute('title')).toContain(POOL);
    expect(pool).toHaveAccessibleName(new RegExp(`${POOL} limit only, not account usage`));
    expect(pool).toHaveAccessibleName(/41% used/);
    expect(pool).toHaveAccessibleName(/cost is Codex activity in the window/);
  });

  it.each([
    ['a click', (rows: HTMLElement[]) => fireEvent.click(rows[1]), 'block:account'],
    ['Enter', (rows: HTMLElement[]) => fireEvent.keyDown(rows[1], { key: 'Enter' }), 'block:account'],
    ['the expand button', () => fireEvent.click(document.querySelector('.panel-expand')!), 'block:pool'],
    ['the panel digit', () => openPanelByPosition(
      getState().prefs.panelOrder.indexOf('blocks') + 1), 'block:pool'],
  ])('%s opens the row it stands for', (_name, open, key) => {
    open(renderRows(poolFirst()));
    expect(getState().openSourceDetail).toEqual({
      source: 'codex', resource: 'block', key, accountKey: null,
    });
  });

  it('keeps two accounts under one block key as two rows across an update', () => {
    const twoAccounts = (percents: [number, number]): Envelope => {
      const env = structuredClone(fixture) as unknown as Envelope;
      const codex = makeDecoratedCodexSourceData();
      const base = codex.quota.blocks[0];
      codex.quota.blocks = [ACCOUNT_A, ACCOUNT_B].map((account_key, index) => ({
        ...base, key: 'block:shared', account_key, current_percent: percents[index],
      }));
      env.sources!.codex.data = codex;
      return env;
    };
    const errors = vi.spyOn(console, 'error').mockImplementation(() => {});
    const rows = renderRows(twoAccounts([9, 17]));
    expect(rows.map((row) => row.querySelector('.blocks-used')?.textContent))
      .toEqual(['9% used', '17% used']);
    act(() => { updateSnapshot(twoAccounts([10, 18])); });
    expect([...document.querySelectorAll('.blocks-row .blocks-used')]
      .map((node) => node.textContent)).toEqual(['10% used', '18% used']);
    // React reports two children under one key, and may then drop or repeat one.
    expect(errors.mock.calls.filter(([message]) => /same key/.test(String(message)))).toEqual([]);
    errors.mockRestore();
  });

  it('leaves a Claude row without a percentage', () => {
    const env = baseEnvelope();
    env.blocks = { rows: [blockRow({})], total_cost_usd: 2 };
    updateSnapshot(env);
    const { container } = render(<BlocksPanel />);
    const row = container.querySelector('.blocks-row')!;
    expect(row.querySelector('.blocks-used')).toBeNull();
    expect(row).toHaveAccessibleName('Open detail for block starting Block [Etc/UTC]');
  });
});
