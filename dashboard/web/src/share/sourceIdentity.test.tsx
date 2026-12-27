// #294 S5 Task 9 — share source identity end-to-end (§7).
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import {
  _resetForTests,
  dispatch,
  getState,
  updateSnapshot,
} from '../store/store';
import { openComposer, openShareModal } from '../store/shareSlice';
import { shareReducer, initialShareState } from '../store/shareSlice';
import {
  loadBasketFromStorage,
  makeBasketItem,
  BASKET_STORAGE_KEY,
} from '../store/basketSlice';
import { buildComposeRequest, composeShare } from './composerApi';
import { ActionBar } from './ActionBar';
import { ComposerModal } from './ComposerModal';
import { ShareModalRoot } from './ShareModalRoot';
import { renderShare } from './api';
import {
  SHARE_PANEL_MATRIX,
  isSharePanelAllowed,
  SELECTION_LABEL,
} from './types';
import { buildShareKeyBinding } from './keyboardShare';
import type { ShareOptions } from './types';
import {
  ACCOUNT_A,
  CLAUDE_ACCOUNT_ALT,
  CLAUDE_ACCOUNT_MAIN,
  makeClaudeCurrentWeeks,
  makeDecoratedClaudeSourceData,
  makeSourceEnvelope,
} from '../test-utils/sourceEnvelope';
import type { ClaudeSourceData, Envelope } from '../types/envelope';

function opts(): ShareOptions {
  return {
    format: 'md', theme: 'light', reveal_projects: false, no_branding: false,
    top_n: 5, period: { kind: 'current' }, project_allowlist: null,
    show_chart: true, show_table: true,
  };
}

beforeEach(() => {
  localStorage.clear();
  _resetForTests();
});

describe('OPEN_SHARE source capture (§7)', () => {
  it('stamps the active source onto shareModal.source at OPEN_SHARE', () => {
    act(() => dispatch({ type: 'SET_ACTIVE_SOURCE', source: 'codex' }));
    act(() => dispatch(openShareModal('weekly', 'weekly-panel')));
    expect(getState().shareModal?.source).toBe('codex');
  });

  it('a mid-flow SET_ACTIVE_SOURCE does NOT restamp the open flow', () => {
    act(() => dispatch({ type: 'SET_ACTIVE_SOURCE', source: 'claude' }));
    act(() => dispatch(openShareModal('weekly', 'weekly-panel')));
    expect(getState().shareModal?.source).toBe('claude');
    // Switch the global selector while the share flow is open.
    act(() => dispatch({ type: 'SET_ACTIVE_SOURCE', source: 'codex' }));
    // The captured flow source is frozen.
    expect(getState().shareModal?.source).toBe('claude');
  });

  it('a panel modal and share launched from it keep the source captured at open', () => {
    act(() => dispatch({ type: 'SET_ACTIVE_SOURCE', source: 'codex' }));
    act(() => dispatch({ type: 'OPEN_MODAL', kind: 'weekly' }));
    expect(getState().openModalSource).toBe('codex');
    act(() => dispatch({ type: 'SET_ACTIVE_SOURCE', source: 'claude' }));
    expect(getState().openModal).toBe('weekly');
    expect(getState().openModalSource).toBe('codex');
    act(() => dispatch(openShareModal('weekly', 'weekly-modal')));
    expect(getState().shareModal?.source).toBe('codex');
  });

  it('a qualified detail remains bound to its physical source after a board switch', () => {
    act(() => dispatch({ type: 'SET_ACTIVE_SOURCE', source: 'codex' }));
    act(() => dispatch({ type: 'OPEN_SOURCE_DETAIL', source: 'codex', resource: 'session', key: 'v1.native' }));
    act(() => dispatch({ type: 'SET_ACTIVE_SOURCE', source: 'all' }));
    expect(getState().openSourceDetail).toEqual({
      source: 'codex', resource: 'session', key: 'v1.native',
      // #769 S9: sessions carry no row account (Decision R4).
      accountKey: null,
    });
  });

  it('shareReducer defaults source to claude for a bare dispatch', () => {
    const next = shareReducer(initialShareState, { type: 'OPEN_SHARE', panel: 'daily', triggerId: null });
    expect(next.shareModal?.source).toBe('claude');
  });
});

describe('renderShare / compose bodies stamp source (§7)', () => {
  afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals(); });

  it('renderShare POSTs an explicit source (including claude)', async () => {
    const fetchMock = vi.fn(async (_url: string, _init?: RequestInit) =>
      new Response(JSON.stringify({ body: 'x', content_type: 'text/markdown', snapshot: {} }), {
        status: 200, headers: { 'Content-Type': 'application/json' },
      }),
    );
    vi.stubGlobal('fetch', fetchMock);
    await renderShare({ panel: 'weekly', template_id: 'weekly-recap', options: opts(), source: 'claude' });
    const body = JSON.parse((fetchMock.mock.calls[0][1] as RequestInit).body as string);
    expect(body.source).toBe('claude');
  });

  it('buildComposeRequest carries each item source per section (mixed basket)', () => {
    const claudeItem = makeBasketItem({
      panel: 'weekly', template_id: 'weekly-recap', options: opts(),
      added_at: 'a', data_digest_at_add: 'd', kernel_version: 1, label_hint: 'Weekly', source: 'claude',
    });
    const codexItem = makeBasketItem({
      panel: 'daily', template_id: 'daily-recap', options: opts(),
      added_at: 'a', data_digest_at_add: 'd', kernel_version: 1, label_hint: 'Daily', source: 'codex',
    });
    const req = buildComposeRequest([claudeItem, codexItem], {
      title: 't', theme: 'light', format: 'md', no_branding: false, reveal_projects: false,
    });
    expect(req.sections.map((s) => s.snapshot.source)).toEqual(['claude', 'codex']);
  });

  it('render and compose carry a focused account but omit the field when agnostic', async () => {
    const fetchMock = vi.fn(async (_url: string, _init?: RequestInit) =>
      new Response(JSON.stringify({ body: 'x', content_type: 'text/markdown', snapshot: {} }), {
        status: 200, headers: { 'Content-Type': 'application/json' },
      }),
    );
    vi.stubGlobal('fetch', fetchMock);
    const account = 'b'.repeat(32);
    await renderShare({
      panel: 'weekly', template_id: 'weekly-recap', options: opts(),
      source: 'codex', account,
    });
    const renderBody = JSON.parse((fetchMock.mock.calls[0][1] as RequestInit).body as string);
    expect(renderBody.account).toBe(account);

    const focused = makeBasketItem({
      panel: 'weekly', template_id: 'weekly-recap', options: opts(),
      added_at: 'a', data_digest_at_add: 'd', kernel_version: 1,
      label_hint: 'Weekly', source: 'codex', account,
    });
    const agnostic = makeBasketItem({
      panel: 'daily', template_id: 'daily-recap', options: opts(),
      added_at: 'a', data_digest_at_add: 'd', kernel_version: 1,
      label_hint: 'Daily', source: 'codex', account: null,
    });
    const req = buildComposeRequest([focused, agnostic], {
      title: 't', theme: 'light', format: 'md', no_branding: false, reveal_projects: false,
    });
    expect(req.sections[0].snapshot.account).toBe(account);
    expect(req.sections[1].snapshot).not.toHaveProperty('account');
  });
});

describe('basket legacy-item load (§7)', () => {
  it('loads a legacy item (no source) as claude WITHOUT rewriting storage', () => {
    const legacy = [{
      id: 'x', panel: 'weekly', template_id: 'weekly-recap', options: opts(),
      added_at: 'a', data_digest_at_add: 'd', kernel_version: 1, label_hint: 'Weekly',
    }];
    const raw = JSON.stringify(legacy);
    localStorage.setItem(BASKET_STORAGE_KEY, raw);
    const loaded = loadBasketFromStorage();
    expect(loaded[0].source).toBe('claude');
    // Pure load — the stored bytes are byte-for-byte unchanged.
    expect(localStorage.getItem(BASKET_STORAGE_KEY)).toBe(raw);
  });
});

describe('SHARE_PANEL_MATRIX (§7)', () => {
  it('all three selections expose the same nine share-capable cards', () => {
    expect(SHARE_PANEL_MATRIX.claude.size).toBe(9);
    expect(SHARE_PANEL_MATRIX.claude.has('forecast')).toBe(true);
    expect(SHARE_PANEL_MATRIX.claude.has('trend')).toBe(true);
    expect(SHARE_PANEL_MATRIX.codex.size).toBe(9);
    expect(SHARE_PANEL_MATRIX.codex.has('forecast')).toBe(true);
    expect(SHARE_PANEL_MATRIX.codex.has('trend')).toBe(true);
    expect([...SHARE_PANEL_MATRIX.all].sort()).toEqual([...SHARE_PANEL_MATRIX.claude].sort());
  });

  it('isSharePanelAllowed keeps forecast/trend source-parity', () => {
    expect(isSharePanelAllowed('claude', 'forecast')).toBe(true);
    expect(isSharePanelAllowed('codex', 'forecast')).toBe(true);
    expect(isSharePanelAllowed('all', 'trend')).toBe(true);
  });

  it('SELECTION_LABEL covers all three selections', () => {
    expect(SELECTION_LABEL.claude).toBe('Claude');
    expect(SELECTION_LABEL.codex).toBe('Codex');
    expect(SELECTION_LABEL.all).toBe('All');
  });
});

describe('keyboardShare respects the matrix (§7)', () => {
  afterEach(() => { document.body.innerHTML = ''; });

  it('S on a forecast panel under Codex opens a source-bound share modal', () => {
    // Focus a forecast panel section.
    document.body.innerHTML = '<section data-panel-kind="forecast"><button id="f">x</button></section>';
    (document.getElementById('f') as HTMLButtonElement).focus();
    act(() => dispatch({ type: 'SET_ACTIVE_SOURCE', source: 'codex' }));
    const binding = buildShareKeyBinding();
    act(() => binding.action());
    expect(getState().shareModal?.panel).toBe('forecast');
    expect(getState().shareModal?.source).toBe('codex');
  });

  it('S on a weekly panel under Codex DOES open the share modal (in the matrix)', () => {
    document.body.innerHTML = '<section data-panel-kind="weekly"><button id="w">x</button></section>';
    (document.getElementById('w') as HTMLButtonElement).focus();
    act(() => dispatch({ type: 'SET_ACTIVE_SOURCE', source: 'codex' }));
    const binding = buildShareKeyBinding();
    act(() => binding.action());
    expect(getState().shareModal?.panel).toBe('weekly');
    expect(getState().shareModal?.source).toBe('codex');
  });
});

// #960 — the Current Week share is scoped by the server to one Claude account.
// Every failure below ends in the same way: a report under one account's name
// that holds the figures of the account that happened to report last.
describe('the focused Claude account through the share flow (#960)', () => {
  const ALT = CLAUDE_ACCOUNT_ALT;

  function decoratedEnv(over: Partial<Envelope> = {}): Envelope {
    const env = makeSourceEnvelope() as unknown as Envelope & {
      sources: { claude: { data: ClaudeSourceData | null } };
    };
    env.sources.claude.data = makeDecoratedClaudeSourceData();
    env.claude_current_weeks = makeClaudeCurrentWeeks();
    return { ...env, ...over };
  }
  const focusClaude = (slot: 'provider' | 'all', account: string) => dispatch({
    type: 'SET_ACCOUNT_FOCUS', source: 'claude', slot, account,
  });

  // Answers each share route the way a current server does; `echo: false` is an
  // older one, which ignores the unknown field and renders its own account.
  function stubServer({ echo }: { echo: boolean }) {
    const fetchMock = vi.fn(async (input: string, init?: RequestInit) => {
      const body = init?.body == null ? null : JSON.parse(init.body as string);
      const json = (value: unknown) => new Response(JSON.stringify(value), {
        status: 200, headers: { 'Content-Type': 'application/json' },
      });
      if (input.startsWith('/api/share/templates')) {
        return json({
          panel: 'x',
          templates: [{ id: 'recap', label: 'Recap', description: '', default_options: opts() }],
        });
      }
      if (input === '/api/share/render') {
        return json({
          body: 'REPORT', content_type: 'text/markdown',
          snapshot: {
            data_digest: 'sha256:x', data_digest_version: echo ? 4 : 3, kernel_version: 1,
            ...(echo && body.claude_account != null
              ? { source: body.source, account: body.account, claude_account: body.claude_account } : {}),
          },
        });
      }
      if (input === '/api/share/compose') {
        return json({
          body: 'COMPOSED', content_type: 'text/markdown',
          snapshot: {
            kernel_version: 1, composed_at: 't',
            section_results: body.sections.map(({ snapshot }: { snapshot: Record<string, unknown> }) => ({
              ...(echo && snapshot.panel === 'forecast' ? {
                account: snapshot.account, source: snapshot.source, claude_account: snapshot.claude_account,
              } : {}),
              snapshot_id: 's', drift_detected: false, data_digest_at_add: 'd',
              data_digest_now: 'd', data_digest_version: echo ? 4 : 3,
            })),
          },
        });
      }
      return json(input.startsWith('/api/share/presets') ? { presets: {} } : { history: [] });
    });
    vi.stubGlobal('fetch', fetchMock);
    const writeText = vi.fn(async (_text: string) => undefined);
    vi.stubGlobal('navigator', Object.assign(Object.create(navigator), { clipboard: { writeText } }));
    const bodies = (url: string) => fetchMock.mock.calls
      .filter(([u, init]) => u === url && init?.method === 'POST')
      .map(([, init]) => JSON.parse(init!.body as string) as Record<string, unknown>);
    return { bodies, writeText };
  }
  const item = (over: Parameters<typeof makeBasketItem>[0] | object = {}) => makeBasketItem({
    id: 'a', panel: 'current-week', template_id: 'recap', options: opts(),
    added_at: 'a', data_digest_at_add: 'd', data_digest_version_at_add: 4,
    kernel_version: 1, label_hint: 'Current week', source: 'claude', claude_account: ALT, ...over,
  });

  afterEach(() => { cleanup(); vi.restoreAllMocks(); vi.unstubAllGlobals(); });

  it.each([
    ['an available cycle', () => decoratedEnv()],
    ['no current reading', () => decoratedEnv({ claude_current_weeks: {} })],
    ['no roster while the server hydrates', () => decoratedEnv({
      hydrating: true, sources: makeSourceEnvelope().sources as never,
      claude_current_weeks: undefined,
    })],
    ['no snapshot at all', () => null],
  ])('OPEN_SHARE keeps the focused account with %s', (_name, build) => {
    const env = build();
    if (env != null) updateSnapshot(env);
    dispatch({ type: 'SET_ACTIVE_SOURCE', source: 'claude' });
    focusClaude('provider', ALT);
    dispatch(openShareModal('current-week', null));
    expect(getState().shareModal?.claude_account).toBe(ALT);
    // Frozen for the flow, like the source and the Codex account beside it.
    focusClaude('provider', CLAUDE_ACCOUNT_MAIN);
    expect(getState().shareModal?.claude_account).toBe(ALT);
  });

  it('captures the All slot\u2019s Claude focus, never the tab\u2019s, and nothing unfocused', () => {
    updateSnapshot(decoratedEnv());
    focusClaude('provider', CLAUDE_ACCOUNT_MAIN);
    dispatch({ type: 'SET_ACTIVE_SOURCE', source: 'all' });
    dispatch(openShareModal('current-week', null));
    expect(getState().shareModal).not.toHaveProperty('claude_account');
    focusClaude('all', ALT);
    dispatch(openShareModal('current-week', null));
    expect(getState().shareModal?.claude_account).toBe(ALT);
    dispatch({ type: 'SET_ACTIVE_SOURCE', source: 'codex' });
    dispatch(openShareModal('current-week', null));
    expect(getState().shareModal).not.toHaveProperty('claude_account');
  });

  it.each([
    ['current-week', ALT], ['forecast', ALT], ['weekly', undefined],
  ] as const)('the %s share sends claude_account = %s', async (panel, expected) => {
    const server = stubServer({ echo: true });
    const snapshot = decoratedEnv();
    snapshot.claude_current_weeks![ALT].forecast = {
      verdict: 'ok', week_avg_projection_pct: 64, recent_24h_projection_pct: null,
      budget_100_per_day_usd: 1, budget_90_per_day_usd: 0,
      confidence: 'high', confidence_score: 7, explain: {},
    };
    updateSnapshot(snapshot);
    dispatch({ type: 'SET_ACTIVE_SOURCE', source: 'claude' });
    focusClaude('provider', ALT);
    render(<ShareModalRoot />);
    act(() => dispatch(openShareModal(panel, null)));
    act(() => { focusClaude('provider', CLAUDE_ACCOUNT_MAIN); });
    await waitFor(() => expect(server.bodies('/api/share/render').length).toBeGreaterThan(0));
    for (const body of server.bodies('/api/share/render')) {
      // The server refuses the field on every other panel, so sending it there
      // would break a share that works today.
      expect(body.claude_account).toBe(expected);
      expect(body).not.toHaveProperty('account');
    }
  });

  it('a body without the matching echo reaches no preview, export or basket', async () => {
    const server = stubServer({ echo: false });
    updateSnapshot(decoratedEnv());
    dispatch({ type: 'SET_ACTIVE_SOURCE', source: 'claude' });
    focusClaude('provider', ALT);
    render(<ShareModalRoot />);
    act(() => dispatch(openShareModal('current-week', null)));
    await screen.findByText('Preview failed');
    expect(screen.queryByText('REPORT')).toBeNull();

    fireEvent.click(screen.getByRole('button', { name: /^copy$/i }));
    await screen.findByText(/^Copy failed: /);
    fireEvent.click(screen.getByRole('button', { name: /\+ basket/i }));
    await screen.findByText(/^Add to basket failed: /);
    expect(server.writeText).not.toHaveBeenCalled();
    expect(getState().basket.items).toEqual([]);
    expect(server.bodies('/api/share/history')).toEqual([]);
  });

  it('refuses another account\u2019s echo and leaves an unscoped render alone', async () => {
    const base = { panel: 'current-week' as const, template_id: 'recap', options: opts() };
    vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({
      body: 'x', content_type: 'text/markdown', snapshot: { claude_account: CLAUDE_ACCOUNT_MAIN },
    }))));
    await expect(renderShare({ ...base, claude_account: ALT }))
      .rejects.toMatchObject({ code: 'source_capability_unavailable' });
    await expect(renderShare({ ...base, claude_account: null })).resolves.toMatchObject({ body: 'x' });
  });

  it.each(['current-week', 'forecast'] as const)(
    'copy history and the basket keep both accounts of an All %s share', async (panel) => {
    const server = stubServer({ echo: true });
    render(
      <ActionBar
        panel={panel} source="all" account={ACCOUNT_A} claudeAccount={ALT}
        templateId="recap" options={opts()} onOptionsChange={() => {}}
      />,
    );
    fireEvent.click(screen.getByRole('button', { name: /^copy$/i }));
    await waitFor(() => expect(server.bodies('/api/share/history')).toHaveLength(1));
    expect(server.bodies('/api/share/history')[0])
      .toMatchObject({ account: ACCOUNT_A, claude_account: ALT });
    fireEvent.click(screen.getByRole('button', { name: /\+ basket/i }));
    await waitFor(() => expect(getState().basket.items).toHaveLength(1));
    expect(getState().basket.items[0]).toMatchObject({ account: ACCOUNT_A, claude_account: ALT });
    // The basket outlives the page.
    expect(loadBasketFromStorage()[0].claude_account).toBe(ALT);
    await expect(composeShare(buildComposeRequest(loadBasketFromStorage(), {
      title: 't', theme: 'light', format: 'md', no_branding: false, reveal_projects: false,
    }))).resolves.toMatchObject({ body: 'COMPOSED' });
  });

  it('a composed report keeps each section\u2019s account through refresh, export and history', async () => {
    const server = stubServer({ echo: true });
    dispatch({
      type: 'BASKET_HYDRATE', items: [item(), item({ id: 'b', panel: 'weekly', claude_account: null })],
    });
    dispatch(openComposer());
    render(<ComposerModal />);
    fireEvent.click(screen.getAllByRole('button', { name: /actions for/i })[0]);
    fireEvent.click(screen.getByRole('button', { name: /refresh from current data/i }));
    await waitFor(() => expect(getState().basket.items[0].data_digest_at_add).toBe('sha256:x'));
    expect(server.bodies('/api/share/render')[0].claude_account).toBe(ALT);
    expect(getState().basket.items.map((it) => it.claude_account)).toEqual([ALT, undefined]);

    fireEvent.click(screen.getByRole('button', { name: /^download$/i }));
    await waitFor(() => expect(server.bodies('/api/share/history')).toHaveLength(1));
    const sections = [
      ...server.bodies('/api/share/compose').slice(-1).flatMap((body) => (
        body.sections as { snapshot: Record<string, unknown> }[]).map((it) => it.snapshot)),
      ...(server.bodies('/api/share/history')[0].sections as Record<string, unknown>[]),
    ];
    expect(sections.map((it) => it.claude_account)).toEqual([ALT, undefined, ALT, undefined]);
    // The server rejects the key outright on a composed row's own level.
    expect(server.bodies('/api/share/history')[0]).not.toHaveProperty('claude_account');
  });

  it.each([
    { source: 'claude' }, { account: undefined }, { claude_account: CLAUDE_ACCOUNT_MAIN },
  ])('rejects drift in either captured Forecast scope, even on a new server (%o)', async (drift) => {
    const identity = { source: 'all' as const, account: ACCOUNT_A, claude_account: ALT };
    const recipe = { panel: 'forecast' as const, ...identity, template_id: 'recap', options: opts() };
    const req = buildComposeRequest([item(), item(recipe)], {
      title: 't', theme: 'light', format: 'md', no_branding: false, reveal_projects: false,
    });
    const echo = { ...identity, data_digest_version: 4 };
    const wrong = { ...echo, ...drift };
    vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({
      body: 'other', snapshot: { ...wrong, section_results: [echo, wrong] },
    }))));
    await expect(renderShare(recipe)).rejects.toMatchObject({ code: 'source_capability_unavailable' });
    await expect(composeShare(req)).rejects.toMatchObject({ code: 'source_capability_unavailable' });
  });

  it('refuses a composed body from a server that cannot scope a section', async () => {
    stubServer({ echo: false });
    const compose = (items: ReturnType<typeof item>[]) => composeShare(buildComposeRequest(items, {
      title: 't', theme: 'light', format: 'md', no_branding: false, reveal_projects: false,
    }));
    await expect(compose([item({ claude_account: null }), item()]))
      .rejects.toMatchObject({ code: 'source_capability_unavailable' });
    await expect(compose([item({ claude_account: null })])).resolves.toMatchObject({ body: 'COMPOSED' });
  });
});
