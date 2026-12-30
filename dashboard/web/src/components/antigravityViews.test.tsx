// #1146 — the failure detected: a view that knows only Claude and Codex falls
// through to one of them, so the Antigravity tab shows another provider's
// figures, or a request for another provider's data leaves from it.
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { HeroStrip } from './HeroStrip';
import { PanelGridDnd } from './PanelGridDnd';
import { PanelHost } from './PanelHost';
import { ConversationRail } from '../conversations/ConversationRail';
import { cacheReadPercent } from '../lib/antigravity';
import { DEFAULT_PANEL_ORDER } from '../lib/panelIds';
import { ModalRoot } from '../modals/ModalRoot';
import { SourceDetailModal } from '../modals/SourceDetailModal';
import { _resetForTests, dispatch, getState, updateSnapshot } from '../store/store';
import {
  makeAntigravityEntry, makeAntigravityEnvelope, makeAntigravityWindow, makeParticipatingAllEntry,
  makeRecordedAntigravityData, makeSourceEnvelope, makeSourcesMap, readerText,
  type AntigravityFixtureState,
} from '../test-utils/sourceEnvelope';
import type { ModalKind } from '../store/store';
import type { Envelope } from '../types/envelope';
import fixture from '../../__tests__/fixtures/envelope.json';

const STATES: AntigravityFixtureState[] = [
  'neutral', 'participating', 'partial', 'unavailable', 'unread',
];
const OTHERS = /Claude|Codex|subscription week|17\.4/;
let requests: ReturnType<typeof vi.fn>;

function open(
  state: AntigravityFixtureState, source: 'antigravity' | 'all' = 'antigravity', recorded = false,
): void {
  updateSnapshot({
    ...fixture,
    ...makeAntigravityEnvelope(state, recorded ? { data: makeRecordedAntigravityData() } : undefined),
  } as unknown as Envelope);
  dispatch({ type: 'SET_ACTIVE_SOURCE', source });
}

function board() {
  return render(
    <>
      <HeroStrip />
      <PanelGridDnd items={[...DEFAULT_PANEL_ORDER]}>
        {DEFAULT_PANEL_ORDER.map((id, index) => (
          <PanelHost key={id} id={id} index={index} mode="bento" />
        ))}
      </PanelGridDnd>
    </>,
  );
}

function modal(kind: ModalKind): HTMLElement {
  dispatch({ type: 'OPEN_MODAL', kind });
  render(<ModalRoot />);
  const card = document.querySelector<HTMLElement>('.modal-card');
  expect(card).not.toBeNull();
  return card!;
}

const MODALS = [
  'current-week', 'forecast', 'trend', 'daily', 'weekly', 'monthly', 'projects',
  'alerts', 'cache-report',
] as const;

beforeEach(() => {
  localStorage.clear();
  _resetForTests();
  requests = vi.fn().mockRejectedValue(new Error('no request expected'));
  vi.stubGlobal('fetch', requests);
});

describe('the Antigravity tab', () => {
  it.each(STATES)('shows no other provider on the board (%s)', (state) => {
    open(state);
    const { container } = board();
    expect(container.querySelectorAll('[data-panel-kind]')).toHaveLength(DEFAULT_PANEL_ORDER.length);
    expect(readerText(container)).not.toMatch(OTHERS);
    // An unknown figure is a dash, never a measured zero.
    expect(readerText(container)).not.toMatch(/\$0\.00/);
  });

  // What each panel is for: a panel that only says "not available" passes the
  // test above.
  it.each([
    ['weekly', /2\.50/], ['monthly', /2\.50/], ['daily', /2\.50/], ['sessions', /alpha/],
    ['projects', /alpha/], ['blocks', /Gemini/], ['forecast', /61/],
    ['alerts', /50%/], ['cache-report', /25\.0%/],
    ['trend', /can't be matched to one account and quota pool/],
  ] as const)('shows its own %s', (kind, expected) => {
    open('partial', 'antigravity', true);
    const { container } = board();
    const panel = container.querySelector(`[data-panel-kind="${kind}"]`)!;
    expect(readerText(panel)).toMatch(expected);
  });

  it.each(MODALS)('opens %s without another provider in it', (kind) => {
    open('partial', 'antigravity', true);
    const text = readerText(modal(kind));
    expect(text).not.toMatch(OTHERS);
    expect(text).not.toMatch(/\$0\.00/);
    expect(requests).not.toHaveBeenCalled();
  });

  it('gives both pools their own peers in the hero, and marks a partial cost', () => {
    open('partial', 'antigravity', true);
    const { container } = render(<HeroStrip />);
    expect(container.querySelector('[data-pool="gemini"]')).toHaveTextContent('34%');
    expect(container.querySelector('[data-pool="third-party"]')).toHaveTextContent('12%');
    expect(container).toHaveTextContent(/at least/i);
    expect(container).toHaveTextContent('claude-sonnet-4-6');
    expect(container).toHaveTextContent('not available');
  });

  // An old window whose reset is unclear says nothing about the current one.
  it.each([[false, 0], [true, 1]] as const)(
    'says that the current 5-hour window is unclear only while it is (%s)', (unclear, lines) => {
      const data = makeRecordedAntigravityData();
      const old = makeAntigravityWindow('gemini-5h');
      data.quota.blocks.withheld = [old, old, old];
      if (unclear) {
        const [set] = data.quota.sets;
        set!.windows = set!.windows.map((window) => window.bucket_id === 'gemini-5h'
          ? { ...window, state: 'reset_ambiguous', resets_at: null } : window);
      }
      updateSnapshot({ ...fixture, ...makeAntigravityEnvelope('partial', { data }) } as unknown as Envelope);
      dispatch({ type: 'SET_ACTIVE_SOURCE', source: 'antigravity' });
      const { container } = board();
      const text = readerText(container.querySelector('[data-panel-kind="blocks"]')!);
      expect(text.match(/reset time unclear/g) ?? []).toHaveLength(lines);
    });

  // A promise of alerts that cannot come is worse than none.
  it.each([
    [{}, /fire when its spend crosses 50% \/ 90%/],
    [{ alerts_enabled: false }, /alerts are off.*Settings/],
    [{ alert_thresholds: [] }, /no alert thresholds/],
    [null, /Set an Antigravity budget/],
    ['invalid', /settings could not be read/],
  ] as const)('says what an empty alerts list is waiting for (%#)', (change, expected) => {
    const data = makeRecordedAntigravityData();
    data.alerts.rows = [];
    data.budget = change == null || change === 'invalid'
      ? { status: null, not_configured: change == null, status_unavailable: change === 'invalid' }
      : { ...data.budget, status: { ...data.budget.status!, ...change, alert_thresholds: [
        ...('alert_thresholds' in change ? change.alert_thresholds : data.budget.status!.alert_thresholds)] } };
    data.alerts.actual_thresholds = data.budget.status?.alert_thresholds ?? [];
    updateSnapshot({ ...fixture, ...makeAntigravityEnvelope('partial', { data }) } as unknown as Envelope);
    dispatch({ type: 'SET_ACTIVE_SOURCE', source: 'antigravity' });
    const { container } = board();
    const panel = readerText(container.querySelector('[data-panel-kind="alerts"]')!);
    expect(panel).toMatch(expected);
    expect(readerText(modal('alerts'))).toMatch(expected);
  });

  // Its counts would read as a measured zero, and its share as a real one.
  it('gives no cache figures for a day without a verified call', () => {
    const data = makeRecordedAntigravityData();
    const row = data.cache_report!.rows[0]!;
    row.measures = {
      ...row.measures, verified_calls: 0, cache_read_percent: null, cache_read_tokens: 0,
      input_tokens: 0, cache_read_savings_usd: null, cache_read_savings_priced_calls: 0,
    };
    updateSnapshot({ ...fixture, ...makeAntigravityEnvelope('partial', { data }) } as unknown as Envelope);
    dispatch({ type: 'SET_ACTIVE_SOURCE', source: 'antigravity' });
    const cells = [...modal('cache-report').querySelectorAll('tbody td.num')].map((cell) => cell.textContent);
    expect(cells).toEqual(['—', '—', '—', expect.stringContaining('—')]);
    expect(cacheReadPercent({ ...data.periods!.daily.rows[0]!, unverified_calls: 1 })).toBeNull();
    expect(cacheReadPercent({ ...data.periods!.daily.rows[0]!, unverified_calls: 0 })).toBeGreaterThan(0);
  });

  it.each(['antigravity', 'all'] as const)('says how old a stale reading is (%s)', (source) => {
    const data = makeRecordedAntigravityData();
    const week = data.quota!.sets[0]!.windows.find(
      (item) => item.pool_id === 'third-party' && item.window_minutes === 10080)!;
    const envelope = makeAntigravityEnvelope('partial', { data });
    const now = Date.parse((envelope as { generated_at?: string }).generated_at ?? fixture.generated_at);
    week.freshness = {
      state: 'stale', captured_at: new Date(now - 95 * 60_000).toISOString(), stale_after_seconds: 3600,
    };
    updateSnapshot({ ...fixture, ...envelope } as unknown as Envelope);
    dispatch({ type: 'SET_ACTIVE_SOURCE', source });
    const { container } = render(<HeroStrip />);
    expect(container.querySelector('[data-pool="third-party"]')).toHaveTextContent('read 1h 35m ago');
    expect(container.querySelector('[data-pool="gemini"]')).not.toHaveTextContent('ago');
  });

  // #1256 — one real account and `unattributed` share a profile and carry no
  // account: a window matched by those fields shows the other one's forecast.
  it('shows each window its own forecast when two sets carry no account', () => {
    const data = makeRecordedAntigravityData();
    const [set] = data.quota.sets;
    const [gemini] = data.quota.forecasts;
    const own = (name: string) => ({
      ...set!, key: name, label: name,
      windows: set!.windows.map((window) => ({ ...window, key: `${name}:${window.bucket_id}` })),
    });
    data.quota.sets = [own('first'), own('second')];
    data.quota.forecasts = ([['first', 12.4], ['second', 92]] as const).map(([name, projected]) => ({
      ...gemini!, key: `${name}:gemini-weekly`, projected_percent: projected,
    }));
    updateSnapshot({ ...fixture, ...makeAntigravityEnvelope('partial', { data }) } as unknown as Envelope);
    dispatch({ type: 'SET_ACTIVE_SOURCE', source: 'antigravity' });
    const { container } = board();
    const figures = (selector: string) =>
      [...container.querySelectorAll(selector)].map((figure) => figure.textContent);
    expect({
      panel: figures('[data-panel-kind="forecast"] .provider-summary-value:not(.ag-problem)'),
      hero: figures('.hero-support .sup-v:not(.hu-absent)'),
    }).toEqual({ panel: ['12.4%', '92.0%'], hero: ['12%', '92%'] });
  });

  // #1253 — a percent reached again after a credit, and a credit that no
  // crossing follows yet: a dropped or misplaced row hides either one.
  const milestoneRows = (scope: ParentNode) =>
    [...scope.querySelectorAll('table[aria-label$="percent milestones"] tbody tr')]
      .map((row) => (row.querySelector('.mcw-5h-credit-cell') ?? row.querySelector('td'))!.textContent);
  const milestone = (percent: number, captured_at: string, segment: number) => ({
    percent, captured_at, used_percent: percent + 0.1, segment,
  });

  it('puts a credit between the two times one percent was reached', () => {
    const errors = vi.spyOn(console, 'error').mockImplementation(() => {});
    const data = makeRecordedAntigravityData();
    data.quota.milestones[0] = {
      ...data.quota.milestones[0]!,
      milestones: [
        milestone(1, '2026-04-21T09:00:00Z', 0), milestone(1, '2026-04-23T09:00:00Z', 1),
        milestone(2, '2026-04-23T10:00:00Z', 1),
      ],
      credits: [
        { credited_at: '2026-04-22T09:00:00Z', prior_percent: 0.8287, post_percent: 0.0002 },
        { credited_at: '2026-04-24T09:00:00Z', prior_percent: 2.4, post_percent: 0 },
      ],
    };
    updateSnapshot({ ...fixture, ...makeAntigravityEnvelope('partial', { data }) } as unknown as Envelope);
    dispatch({ type: 'SET_ACTIVE_SOURCE', source: 'antigravity' });
    expect(milestoneRows(modal('current-week'))).toEqual([
      expect.stringMatching(/^⚡ CREDIT −2\.4pp @ Apr 24 /), '2%', '1%',
      expect.stringMatching(/^⚡ CREDIT −0\.8pp @ Apr 22 /), '1%',
    ]);
    expect(errors.mock.calls.filter(([text]) => /same key|unique "key"/.test(String(text)))).toEqual([]);
    errors.mockRestore();
  });

  it('shows the credit of a 5-hour window in its detail', async () => {
    const data = makeRecordedAntigravityData();
    const [row] = data.quota.blocks.rows;
    requests.mockResolvedValue({
      ok: true, status: 200, json: () => Promise.resolve({ source: 'antigravity', resource: 'block', data: {
        ...row, detail_kind: 'antigravity_block',
        cycle: { reset_at: row!.reset_at, nominal_start_at: row!.nominal_start_at, ends_at: row!.ends_at },
        milestones: [milestone(1, '2026-04-24T11:40:00Z', 0), milestone(2, '2026-04-24T11:50:00Z', 0)],
        credits: [{ credited_at: '2026-04-24T12:10:00Z', prior_percent: 2.1, post_percent: 0 }],
      } }),
    });
    dispatch({ type: 'OPEN_SOURCE_DETAIL', source: 'antigravity', resource: 'block', key: row!.key });
    render(<SourceDetailModal />);
    await waitFor(() => expect(screen.getByTestId('antigravity-block-detail')).toBeInTheDocument());
    expect(milestoneRows(screen.getByTestId('antigravity-block-detail'))).toEqual([
      expect.stringMatching(/^⚡ CREDIT −2\.1pp @ Apr 24 /), '2%', '1%',
    ]);
  });

  it('lists and requests no conversation', () => {
    open('participating');
    const { container } = render(<ConversationRail />);
    expect(container).toHaveTextContent("Antigravity conversations aren't available here yet.");
    expect(container.querySelector('input')).toBeNull();
    expect(requests).not.toHaveBeenCalled();
  });

  // Otherwise a Claude conversation stays open beside the Codex list, which
  // is searched for words typed for Claude.
  it('leaves the last provider behind when another one is picked in the rail', () => {
    open('participating');
    dispatch({ type: 'SELECT_CONVERSATION', conversationRef: { source: 'claude', key: 'a' } });
    dispatch({ type: 'SET_CONVERSATION_SEARCH', text: 'flock' });
    render(<ConversationRail />);
    fireEvent.click(screen.getByRole('button', { name: 'Codex' }));
    expect(getState()).toMatchObject({
      activeSource: 'codex', selectedConversationRef: null, conversationSearch: '',
    });
  });
});

describe('the All view', () => {
  it('gives Antigravity its part of every panel once it takes part', () => {
    open('partial', 'all', true);
    const { container } = board();
    for (const kind of [...DEFAULT_PANEL_ORDER]) {
      // The day cells are one sum; its parts are in the day's detail.
      const panel = container.querySelector(`[data-panel-kind="${kind}"]`)!;
      expect(readerText(panel), kind).toMatch(kind === 'daily' ? /3 providers/ : /Antigravity/);
    }
    expect(container.querySelector('#hero-strip, .hero-strip')).toHaveTextContent('Antigravity');
  });

  it.each(MODALS)('gives Antigravity its part of the %s modal', (kind) => {
    open('partial', 'all', true);
    expect(readerText(modal(kind))).toMatch(/Antigravity/);
  });

  it('keeps the other providers\' own spend while Antigravity withholds the total', () => {
    const antigravity = makeAntigravityEntry('partial', { freshness: 'stale' });
    updateSnapshot({ ...fixture, ...makeSourceEnvelope({ sources: makeSourcesMap({
      antigravity,
      all: makeParticipatingAllEntry(antigravity, {
        combined: null,
        combined_unavailable: {
          code: 'provider_incoherent', message: 'Antigravity data is not current, so a combined total is withheld.',
          causes: [{ provider: 'antigravity', code: 'provider_incoherent' }],
        },
      }),
    }) }) } as unknown as Envelope);
    dispatch({ type: 'SET_ACTIVE_SOURCE', source: 'all' });
    const { container } = render(<HeroStrip />);
    expect(container).toHaveTextContent('so a combined total is withheld');
    for (const row of ['claude', 'codex']) {
      expect(container.querySelector(`[data-testid="hero-leg-${row}"]`)).toHaveTextContent(/\$\d/);
    }
  });

  // Its quota is known and its history is not: a count or a cost of zero would
  // be a measurement nobody made.
  it('says Antigravity was not read instead of counting it as zero', () => {
    open('unread', 'all');
    const { container } = board();
    for (const kind of ['sessions', 'daily', 'projects', 'weekly', 'monthly']) {
      const text = readerText(container.querySelector(`[data-panel-kind="${kind}"]`)!);
      expect(text, kind).toMatch(/not read/);
      expect(text, kind).not.toMatch(/3 providers|Antigravity \$0\.00|\b0 (?:weeks|months)\b/);
    }
    const day = modal('daily').querySelector('[data-provider-leg="antigravity"]');
    expect(day).toHaveTextContent('Not read');
  });

  it.each(['neutral', 'unavailable'] as const)('stays a view of two providers while %s', (state) => {
    open(state, 'all');
    const { container } = board();
    for (const kind of [...DEFAULT_PANEL_ORDER]) {
      const panel = container.querySelector(`[data-panel-kind="${kind}"]`)!;
      expect(readerText(panel), kind).not.toMatch(/Antigravity|3 providers/);
    }
  });
});
