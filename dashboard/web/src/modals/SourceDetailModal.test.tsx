import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { SourceDetailModal } from './SourceDetailModal';
import { Modal } from './Modal';
import { SessionsPanel } from '../panels/SessionsPanel';
import { _resetForTests, dispatch, getState, updateSnapshot } from '../store/store';
import fixture from '../../__tests__/fixtures/envelope.json';
import type { Envelope } from '../types/envelope';
import {
  installGlobalKeydown,
  _resetForTests as _resetKeymap,
} from '../store/keymap';

beforeEach(() => {
  localStorage.clear();
  _resetForTests();
  _resetKeymap();
  installGlobalKeydown();
});
afterEach(() => {
  vi.unstubAllGlobals();
  _resetKeymap();
});

describe('Codex source rows open the qualified detail modal (§5.6)', () => {
  it('clicking a Codex session row dispatches OPEN_SOURCE_DETAIL under the codex source', () => {
    updateSnapshot(fixture as unknown as Envelope);
    dispatch({ type: 'SET_ACTIVE_SOURCE', source: 'codex' });
    render(<SessionsPanel />);
    const table = screen.getByTestId('codex-sessions-table');
    // #294 S5 §6.3 — the source Sessions grid's detail-open control carries a
    // descriptive aria-label ("Open <source> session details: <title>").
    fireEvent.click(
      within(table).getByRole('button', { name: 'Open codex session details: Session 1' }),
    );
    expect(getState().openSourceDetail).toEqual({
      source: 'codex',
      resource: 'session',
      key: 'session:codex-a',
      accountKey: null,
    });
  });
});

describe('SourceDetailModal — qualified fetch + native vocabulary (§5.6)', () => {
  it('fetches the qualified route, renders native token vocabulary, and calls NO legacy /api/session/ route', async () => {
    const fetchFn = vi.fn((_url: string) =>
      Promise.resolve({
        ok: true,
        status: 200,
        json: () =>
          Promise.resolve({
            source: 'codex',
            resource: 'session',
            data: {
              detail_kind: 'codex_session',
              key: 'session:codex-a',
              label: 'Fix modal parity',
              project: 'cctally-dev',
              started_at: '2026-04-24T12:00:00Z',
              last_activity: '2026-04-24T12:30:00Z',
              duration_min: 30,
              cost_usd: 6.4,
              input_tokens: 240000,
              cached_input_tokens: 60000,
              output_tokens: 32000,
              reasoning_output_tokens: 4000,
              total_tokens: 276000,
              models: ['gpt-5'],
              model_breakdowns: [{ modelName: 'gpt-5', cost: 6.4, totalTokens: 276000 }],
            },
          }),
      } as unknown as Response),
    );
    vi.stubGlobal('fetch', fetchFn);

    dispatch({ type: 'OPEN_SOURCE_DETAIL', source: 'codex', resource: 'session', key: 'session:codex-a' });
    render(<SourceDetailModal />);

    await waitFor(() => expect(screen.getByTestId('codex-session-detail')).toBeInTheDocument());
    // Qualified route only.
    expect(fetchFn).toHaveBeenCalledWith('/api/source/codex/session/session%3Acodex-a');
    const legacyCalls = fetchFn.mock.calls
      .map((c) => c[0] as string)
      .filter((u) => u.startsWith('/api/session/') && !u.startsWith('/api/source/'));
    expect(legacyCalls).toEqual([]);
    // Native token vocabulary.
    const detail = screen.getByTestId('codex-session-detail');
    expect(detail).toHaveTextContent('Reasoning');
    expect(detail).toHaveTextContent('Cached input');
    expect(detail).toHaveTextContent('Fix modal parity');
    expect(detail).toHaveTextContent('cctally-dev');
    expect(detail).toHaveTextContent('30 min');
    expect(detail.querySelector('.m-chipstrip')).not.toBeNull();
    expect(detail.querySelector('.m-hero.cols-3')).not.toBeNull();
    expect(detail.querySelector('.msess-ts')).not.toBeNull();
    expect(detail.querySelector('.msess-tok-grid')).not.toBeNull();
    expect(detail.querySelector('.msess-model-caption')).not.toBeNull();
    expect(screen.getByRole('heading', { name: 'Session detail' })).toBeInTheDocument();
    // The card publishes the provider it was opened for. #556 S4 F7 deleted
    // this attribute as unread; `e2e/period-vocabulary-convergence.spec.ts` read it,
    // and that Playwright lane went red on main. Provider-local `data-source`
    // attributes set by inner components are a different attribute on a
    // different element and are untouched.
    expect(screen.getByRole('dialog')).toHaveAttribute('data-source', 'codex');
    // No conversation-reader affordance — only the canonical Share and close
    // controls are present.
    const buttons = within(screen.getByRole('dialog')).getAllByRole('button');
    expect(buttons).toHaveLength(2);
    expect(buttons[1]).toHaveAttribute('aria-label', 'Close');
  });

  it('renders the friendly not-found variant for a 404 envelope', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(() =>
        Promise.resolve({ ok: false, status: 404, json: () => Promise.resolve({ code: 'source_resource_not_found' }) } as unknown as Response),
      ),
    );
    dispatch({ type: 'OPEN_SOURCE_DETAIL', source: 'codex', resource: 'block', key: 'block:gone' });
    render(<SourceDetailModal />);
    await waitFor(() => expect(screen.getByTestId('source-detail-error')).toBeInTheDocument());
    expect(screen.getByTestId('source-detail-error')).toHaveTextContent('no longer available');
  });

  it('#1196 — names a failed source ingest instead of a transient failure', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(() =>
        Promise.resolve({
          ok: false,
          status: 503,
          json: () => Promise.resolve({ code: 'source_ingest_failed', error: 'Source ingest failed.' }),
        } as unknown as Response),
      ),
    );
    dispatch({ type: 'OPEN_SOURCE_DETAIL', source: 'codex', resource: 'project', key: 'project:x' });
    render(<SourceDetailModal />);
    await waitFor(() => expect(screen.getByTestId('source-detail-error')).toBeInTheDocument());
    expect(screen.getByTestId('source-detail-error')).toHaveTextContent(
      'Source ingest failed. This detail returns after the next successful sync.',
    );
  });

  it('renders a qualified Claude session with canonical anatomy and safe project cross-navigation', async () => {
    const nativeSessionId = 'raw-session-id-must-stay-private';
    const nativeSourcePath = '/private/projects/project-red/raw-session.jsonl';
    const fetchFn = vi.fn(() =>
      Promise.resolve({
        ok: true,
        status: 200,
        json: () => Promise.resolve({
          source: 'claude',
          resource: 'session',
          data: {
            detail_kind: 'claude_session',
            key: 'session:opaque',
            label: 'Claude session',
            project_label: 'project-red',
            project_key: 'project:opaque',
            started_utc: '2026-07-14T12:00:00Z',
            last_activity_utc: '2026-07-14T12:30:00Z',
            duration_min: 30,
            models: [{ name: 'claude-opus-4-8', role: 'primary' }],
            input_tokens: 1000,
            cache_creation_tokens: 2000,
            cache_read_tokens: 7000,
            output_tokens: 500,
            cache_hit_pct: 70,
            cost_per_model: [{ model: 'claude-opus-4-8', cost_usd: 4.25 }],
            cost_total_usd: 4.25,
            privacy_note: 'Native session identity and source files are withheld to preserve opaque identity.',
          },
        }),
      } as unknown as Response),
    );
    vi.stubGlobal('fetch', fetchFn);

    dispatch({ type: 'SET_ACTIVE_SOURCE', source: 'all' });
    dispatch({ type: 'OPEN_SOURCE_DETAIL', source: 'claude', resource: 'session', key: 'session:opaque' });
    render(<SourceDetailModal />);

    const detail = await screen.findByTestId('claude-session-detail');
    expect(detail.querySelector('.m-chipstrip')).not.toBeNull();
    expect(detail.querySelector('.m-hero.cols-3')).not.toBeNull();
    expect(detail.querySelector('.msess-ts')).not.toBeNull();
    expect(detail.querySelector('.msess-tok-grid')).not.toBeNull();
    expect(detail.querySelector('.msess-model-caption')).not.toBeNull();
    expect(detail).toHaveTextContent('Claude session');
    expect(detail).toHaveTextContent('project-red');
    expect(detail).toHaveTextContent('Cache hit %');
    expect(detail).toHaveTextContent('70.0%');
    expect(detail).toHaveTextContent('withheld to preserve opaque identity');
    expect(detail).not.toHaveTextContent(nativeSessionId);
    expect(detail).not.toHaveTextContent(nativeSourcePath);

    fireEvent.click(screen.getByRole('button', { name: 'Open Claude project details: project-red' }));
    expect(getState().openSourceDetail).toEqual({
      source: 'claude',
      resource: 'project',
      key: 'project:opaque',
      accountKey: null,
    });
    expect(getState().openSourceDetailSelection).toBe('all');
  });

  it('renders a qualified Claude project at the saved 4w window with capped opaque session actions', async () => {
    const fetchFn = vi.fn(() =>
      Promise.resolve({
        ok: true,
        status: 200,
        json: () => Promise.resolve({
          source: 'claude',
          resource: 'project',
          data: {
            detail_kind: 'claude_project',
            key: 'project:opaque',
            label: 'project-red',
            window_weeks: 4,
            window_start_at: '2026-07-20T00:00:00Z',
            window_end_at: '2026-08-17T00:00:00Z',
            window_cost_usd: 8.5,
            window_attributed_pct: 23.5,
            models: [{ model: 'claude-opus-4-8', cost_usd: 8.5, sessions_count: 3, tokens_input: 1000, tokens_output: 500 }],
            sessions: [{ key: 'session:opaque-a', started_at: '2026-07-14T10:00:00Z', last_activity_at: '2026-07-14T10:30:00Z', primary_model: 'claude-opus-4-8', cost_usd: 4.5 }],
            models_total: 1,
            sessions_total: 3,
          },
        }),
      } as unknown as Response),
    );
    vi.stubGlobal('fetch', fetchFn);

    dispatch({ type: 'SET_ACTIVE_SOURCE', source: 'all' });
    act(() => dispatch({
      type: 'OPEN_SOURCE_DETAIL',
      source: 'claude',
      resource: 'project',
      key: 'project:opaque',
    }));
    render(<SourceDetailModal />);

    const detail = await screen.findByTestId('claude-project-detail');
    expect(fetchFn).toHaveBeenCalledWith(
      '/api/source/claude/project/project%3Aopaque?weeks=4',
    );
    // #571 — the detail's own authoritative half-open bounds state its span;
    // no retained or top-level projects anchor is needed on the client.
    // #750 S4 acceptance 11: the drill header names CYCLES on both branches.
    // `window_weeks` is still the wire name; only the rendered noun changed.
    expect(detail).toHaveTextContent(
      'project-red · 3 sessions · $8.50 · 4 cycles · Jul 20 – Aug 16',
    );
    expect(detail).toHaveTextContent('Models (this project)');
    expect(detail).toHaveTextContent('Recent sessions');
    expect(detail).toHaveTextContent('+2 more');

    const sessionButton = screen.getByTestId('qualified-project-session-0');
    sessionButton.focus();
    fireEvent.click(sessionButton);
    expect(getState().openSourceDetail).toEqual({
      source: 'claude',
      resource: 'session',
      key: 'session:opaque-a',
      accountKey: null,
    });
    expect(document.activeElement).toBe(screen.getByRole('heading', { name: 'Session detail' }));

    act(() => dispatch({
      type: 'OPEN_SOURCE_DETAIL',
      source: 'claude',
      resource: 'project',
      key: 'project:opaque',
    }));
    fireEvent.click(screen.getByTestId('qualified-project-show-in-sessions'));
    expect(getState().filterText).toBe('project-red');
    expect(getState().openSourceDetail).toBeNull();
  });

  // #556 S2 Task 0b — a widened window must SAY it was widened.
  //
  // `_project_window_weeks_for_key` widens an All-originated drill so it
  // reaches the shared range the row was ranked over. That widening is global:
  // one shared start resolves for the whole snapshot, so a row ranked over
  // thirty days opens an eight-week window and `window_cost_usd` is `>=` the
  // ranked figure with nothing reconciling them. Naming the resolved dates is
  // what stops the two numbers from implying each other.
  it('states the resolved dates of a widened All-originated drill window', async () => {
    const fetchFn = vi.fn(() =>
      Promise.resolve({
        ok: true,
        status: 200,
        json: () => Promise.resolve({
          source: 'claude',
          resource: 'project',
          data: {
            detail_kind: 'claude_project',
            key: 'project:opaque',
            label: 'project-red',
            // The SERVER's effective window, not the 4 the client requested.
            window_weeks: 8,
            window_start_at: '2026-03-03T00:00:00Z',
            window_end_at: '2026-04-28T00:00:00Z',
            window_cost_usd: 12.25,
            window_attributed_pct: null,
            models: [],
            sessions: [],
            models_total: 0,
            sessions_total: 0,
          },
        }),
      } as unknown as Response),
    );
    vi.stubGlobal('fetch', fetchFn);
    updateSnapshot(fixture as unknown as Envelope);

    dispatch({ type: 'SET_ACTIVE_SOURCE', source: 'all' });
    act(() => dispatch({
      type: 'OPEN_SOURCE_DETAIL',
      source: 'claude',
      resource: 'project',
      key: 'project:opaque',
    }));
    render(<SourceDetailModal />);

    const detail = await screen.findByTestId('claude-project-detail');
    // The server-published interval covers Mar 03 through Apr 27. The STATED
    // end is Apr 24, because the fixture's `generated_at` is
    // 2026-04-24T13:07 and a stated span never names a day that has not
    // happened. This case previously asserted Apr 27 — a future Sunday.
    expect(detail).toHaveTextContent('8 cycles · Mar 03 – Apr 24');
    // The response's window, never the request's — the whole point is that the
    // server widened it.
    expect(detail).not.toHaveTextContent('4 cycles');
  });

  it('uses the shared labelled modal lifecycle for focus, Escape, and return focus', async () => {
    vi.stubGlobal('fetch', vi.fn(() => new Promise<Response>(() => {})));
    const trigger = document.createElement('button');
    trigger.id = 'source-detail-trigger';
    document.body.appendChild(trigger);
    trigger.focus();

    dispatch({ type: 'OPEN_SOURCE_DETAIL', source: 'codex', resource: 'session', key: 'session:codex-a' });
    render(<SourceDetailModal />);

    const dialog = screen.getByRole('dialog');
    expect(dialog).toHaveAttribute('aria-labelledby', 'source-detail-title');
    expect(document.activeElement).toBe(screen.getByRole('heading', { name: 'Session detail' }));

    act(() => dispatch({
      type: 'OPEN_SOURCE_DETAIL',
      source: 'claude',
      resource: 'project',
      key: 'project:claude-a',
    }));
    expect(document.activeElement).toBe(screen.getByRole('heading', { name: 'Project detail' }));

    fireEvent.keyDown(document, { key: 'Escape' });
    await waitFor(() => expect(getState().openSourceDetail).toBeNull());
    expect(document.activeElement).toBe(trigger);
    trigger.remove();
  });

  it('closes only the topmost qualified detail before its underlying panel modal', () => {
    vi.stubGlobal('fetch', vi.fn(() => new Promise<Response>(() => {})));
    dispatch({ type: 'OPEN_MODAL', kind: 'projects' });
    dispatch({ type: 'OPEN_SOURCE_DETAIL', source: 'codex', resource: 'project', key: 'project:codex-a' });
    render(
      <>
        <Modal title="Projects" accentClass="accent-orange"><p>Projects body</p></Modal>
        <SourceDetailModal />
      </>,
    );

    fireEvent.keyDown(document, { key: 'Escape' });
    expect(getState().openSourceDetail).toBeNull();
    expect(getState().openModal).toBe('projects');

    fireEvent.keyDown(document, { key: 'Escape' });
    expect(getState().openModal).toBeNull();
  });

  it('clamps a long Codex prompt while exposing the full label through an accessible disclosure', async () => {
    const prompt = 'Investigate every retained Codex session fact without exposing native identity. '.repeat(12);
    vi.stubGlobal('fetch', vi.fn(() => Promise.resolve({
      ok: true,
      status: 200,
      json: () => Promise.resolve({
        source: 'codex',
        resource: 'session',
        data: {
          detail_kind: 'codex_session',
          key: 'session:long-prompt',
          label: prompt,
          project: 'cctally-dev',
          started_at: '2026-07-21T08:00:00.123456Z',
          last_activity: '2026-07-21T10:37:42.987654Z',
          duration_min: 158,
          cost_usd: 18.25,
          input_tokens: 450000,
          cached_input_tokens: 337500,
          output_tokens: 64000,
          reasoning_output_tokens: 12000,
          total_tokens: 514000,
          models: ['gpt-5-codex'],
          model_breakdowns: [{ modelName: 'gpt-5-codex', cost: 18.25, totalTokens: 514000 }],
        },
      }),
    } as Response)));

    dispatch({ type: 'OPEN_SOURCE_DETAIL', source: 'codex', resource: 'session', key: 'session:long-prompt' });
    render(<SourceDetailModal />);

    const detail = await screen.findByTestId('codex-session-detail');
    const clamp = detail.querySelector('.sd-prompt-clamp');
    expect(clamp).toHaveTextContent(prompt.trim());
    expect(screen.getByText('Show full prompt')).toBeInTheDocument();
    expect(detail.querySelector('.m-hero.cols-3')).not.toBeNull();

    fireEvent.click(screen.getByText('Show full prompt'));
    expect(detail.querySelector('.sd-prompt-full')).toHaveTextContent(prompt.trim());
  });

  it('localizes and bounds large Codex project model/session collections', async () => {
    updateSnapshot({
      ...(fixture as unknown as Envelope),
      display: {
        tz: 'America/Los_Angeles', resolved_tz: 'America/Los_Angeles',
        offset_label: 'PDT', offset_seconds: -25200,
      },
    });
    const models = Array.from({ length: 14 }, (_, index) => ({
      model: `gpt-5-codex-variant-${index + 1}`,
      cost_usd: 12 - index / 2,
      input_tokens: 1000,
      cached_input_tokens: 500,
      output_tokens: 100,
      reasoning_output_tokens: 20,
      total_tokens: 1100,
    }));
    const sessions = Array.from({ length: 18 }, (_, index) => ({
      label: `Session ${index + 1}`,
      last_activity: `2026-07-${String(21 - Math.min(index, 20)).padStart(2, '0')}T10:37:42.987654Z`,
      cost_usd: 10 - index / 4,
      input_tokens: 1000,
      cached_input_tokens: 500,
      output_tokens: 100,
      reasoning_output_tokens: 20,
      total_tokens: 1100,
    }));
    vi.stubGlobal('fetch', vi.fn(() => Promise.resolve({
      ok: true,
      status: 200,
      json: () => Promise.resolve({
        source: 'codex', resource: 'project', data: {
          detail_kind: 'codex_project', key: 'project:large', label: 'large-project',
          range_start: '2026-06-01T00:00:00.123456Z', range_end: '2026-07-21T11:00:00.654321Z',
          first_seen: '2026-06-01T00:00:00.123456Z', last_seen: '2026-07-21T10:37:42.987654Z',
          session_count: 18, cost_usd: 123.45, input_tokens: 3200000,
          cached_input_tokens: 2100000, output_tokens: 440000,
          reasoning_output_tokens: 88000, total_tokens: 3640000, models, sessions,
        },
      }),
    } as Response)));

    dispatch({ type: 'OPEN_SOURCE_DETAIL', source: 'codex', resource: 'project', key: 'project:large' });
    render(<SourceDetailModal />);

    const detail = await screen.findByTestId('codex-project-detail');
    expect(detail).toHaveTextContent('Native token totals');
    expect(detail).toHaveTextContent('Cached input');
    expect(detail).toHaveTextContent('Reasoning');
    expect(detail).toHaveTextContent('Jul 21 03:37 PDT');
    expect(detail.textContent).not.toMatch(/T\d{2}:\d{2}:\d{2}\.\d{6}Z/);
    expect(within(detail).getAllByTestId('codex-project-model-row')).toHaveLength(6);
    const firstModelSwatch = detail.querySelector(
      '[data-testid="codex-project-model-row"] .sw',
    ) as HTMLElement;
    expect(firstModelSwatch.style.backgroundColor).not.toBe('');
    expect(within(detail).getAllByTestId('codex-project-session-row')).toHaveLength(6);
    expect(within(detail).getByRole('button', { name: 'Show all 14 models' })).toHaveTextContent('+8 more');
    expect(within(detail).getByRole('button', { name: 'Show all 18 sessions' })).toHaveTextContent('+12 more');

    fireEvent.click(within(detail).getByRole('button', { name: 'Show all 14 models' }));
    expect(within(detail).getAllByTestId('codex-project-model-row')).toHaveLength(14);
    expect(detail.querySelector('.sd-bounded-collection')).not.toBeNull();

    // #1075 — collapsing runs the toggle's scroll-anchor path (the toggle sits
    // in `.modal-body`, so the anchor is recorded); a throw there would replace
    // the dialog with the error boundary instead of collapsing the list.
    const showLess = within(detail).getByRole('button', { name: 'Show first 6 models' });
    expect(showLess.closest('.modal-body')).not.toBeNull();
    fireEvent.click(showLess);
    expect(within(detail).getAllByTestId('codex-project-model-row')).toHaveLength(6);
    const collapsed = within(detail).getByRole('button', { name: 'Show all 14 models' });
    expect(collapsed).toHaveTextContent('+8 more');
    expect(collapsed).toHaveAttribute('aria-expanded', 'false');
  });

  it('renders a localized, bounded Codex quota progression from retained observations and milestones', async () => {
    updateSnapshot({
      ...(fixture as unknown as Envelope),
      display: {
        tz: 'America/Los_Angeles', resolved_tz: 'America/Los_Angeles',
        offset_label: 'PDT', offset_seconds: -25200,
      },
    });
    const modelBreakdowns = Array.from({ length: 14 }, (_, index) => ({
      modelName: `gpt-5-codex-variant-${index + 1}`,
      cost: 1 + index / 10,
    }));
    const observations = Array.from({ length: 36 }, (_, index) => ({
      captured_at: new Date(Date.parse('2026-07-21T08:00:00Z') + index * 8 * 60000).toISOString(),
      used_percent: 20 + index * 1.3,
      resets_at: '2026-07-21T13:00:00.654321Z',
    }));
    const milestones = Array.from({ length: 24 }, (_, index) => ({
      percent: 20 + index * 2,
      captured_at: new Date(Date.parse('2026-07-21T08:00:00Z') + index * 11 * 60000).toISOString(),
    }));
    vi.stubGlobal('fetch', vi.fn(() => Promise.resolve({
      ok: true,
      status: 200,
      json: () => Promise.resolve({
        source: 'codex', resource: 'block', data: {
          detail_kind: 'codex_block', key: 'block:large', label: 'Codex 5-hour limit',
          observed_slot: 0, window_minutes: 300,
          start_at: '2026-07-21T08:00:00.123456Z', end_at: '2026-07-21T13:00:00.654321Z',
          resets_at: '2026-07-21T13:00:00.654321Z', current_percent: 67,
          orphaned: false, is_active: true, cost_usd: 18.25, freshness: 'fresh',
          model_breakdowns: modelBreakdowns, observations, milestones,
          forecast: { status: 'ok', current_percent: 67, projected_percent: 89.4, resets_at: '2026-07-21T13:00:00.654321Z' },
        },
      }),
    } as Response)));

    dispatch({ type: 'OPEN_SOURCE_DETAIL', source: 'codex', resource: 'block', key: 'block:large' });
    render(<SourceDetailModal />);

    const detail = await screen.findByTestId('codex-block-detail');
    expect(detail).toHaveTextContent('Quota progression');
    expect(detail).toHaveTextContent('67%');
    expect(detail).toHaveTextContent('$18.25');
    expect(detail).toHaveTextContent('89.4%');
    expect(detail).toHaveTextContent('Jul 21 06:00 PDT');
    expect(detail.textContent).not.toMatch(/T\d{2}:\d{2}:\d{2}\.\d{6}Z/);
    expect(within(detail).getAllByTestId('codex-block-observation-row')).toHaveLength(8);
    expect(within(detail).getAllByTestId('codex-block-milestone-row')).toHaveLength(8);
    expect(within(detail).getByRole('button', { name: 'Show all 36 observations' })).toHaveTextContent('+28 more');
    expect(within(detail).getByRole('button', { name: 'Show all 24 milestones' })).toHaveTextContent('+16 more');
    expect(within(detail).getAllByTestId('codex-block-model-row')).toHaveLength(6);
    expect(within(detail).getByRole('button', { name: 'Show all 14 models' })).toHaveTextContent('+8 more');
    expect(detail).not.toHaveTextContent('Burn rate');
    expect(detail).not.toHaveTextContent('Token total');
  });

  it('states truthful empty and partial Codex project metadata instead of painting blank sections', async () => {
    vi.stubGlobal('fetch', vi.fn(() => Promise.resolve({
      ok: true,
      status: 200,
      json: () => Promise.resolve({
        source: 'codex', resource: 'project', data: {
          detail_kind: 'codex_project', key: 'project:partial', label: null,
          range_start: '2026-07-01T00:00:00Z', range_end: '2026-07-21T00:00:00Z',
          first_seen: '2026-07-01T00:00:00Z', last_seen: '2026-07-21T00:00:00Z',
          session_count: 0, cost_usd: 0, input_tokens: 0, cached_input_tokens: 0,
          output_tokens: 0, reasoning_output_tokens: 0, total_tokens: 0,
          models: [], sessions: [], metadata_availability: 'partial',
          metadata_reason: 'Project metadata is unavailable for this item.',
        },
      }),
    } as Response)));

    dispatch({ type: 'OPEN_SOURCE_DETAIL', source: 'codex', resource: 'project', key: 'project:partial' });
    render(<SourceDetailModal />);

    const detail = await screen.findByTestId('codex-project-detail');
    expect(detail).toHaveTextContent('Project metadata is unavailable for this item.');
    expect(detail).toHaveTextContent('No model breakdown is available.');
    expect(detail).toHaveTextContent('No retained sessions are available.');
  });

  it('keeps a sparse cache-only Codex block usable when progression arrays are unavailable', async () => {
    vi.stubGlobal('fetch', vi.fn(() => Promise.resolve({
      ok: true,
      status: 200,
      json: () => Promise.resolve({
        source: 'codex', resource: 'block', data: {
          detail_kind: 'codex_block', key: 'block:sparse', label: 'Codex quota',
          observed_slot: 0, window_minutes: 300,
          start_at: '2026-07-21T08:00:00Z', end_at: '2026-07-21T13:00:00Z',
          resets_at: '2026-07-21T13:00:00Z', current_percent: 42,
          orphaned: false, is_active: true, cost_usd: 1.25,
          model_breakdowns: [],
          forecast: { status: 'stale', current_percent: 42, projected_percent: null, resets_at: '2026-07-21T13:00:00Z' },
        },
      }),
    } as Response)));

    dispatch({ type: 'OPEN_SOURCE_DETAIL', source: 'codex', resource: 'block', key: 'block:sparse' });
    render(<SourceDetailModal />);

    const detail = await screen.findByTestId('codex-block-detail');
    expect(detail).toHaveTextContent('unavailable');
    expect(detail).toHaveTextContent('No model breakdown is available.');
    expect(detail).toHaveTextContent('No retained quota observations are available.');
    expect(detail).toHaveTextContent('No quota milestones were crossed in this window.');
  });
});

// #556 S2 QA P1-3 — the Codex drill must state what it actually reports.
//
// Observed: a ranked row said $6747.94 over the shared thirty-day range, and
// the drill it opened said $8307.56 / 957 sessions / FIRST SEEN Apr 28 — the
// server's own 365-day read — while stating no window at all. Two figures, one
// project, nothing labelling either, so each implied the other was wrong. This
// is the same untruthfulness the session removed for Claude (whose drill now
// reads "8w · Jun 22 – Aug 16") and left standing for Codex.
//
// The pre-existing RANGE defect is on the same surface. Its bounds are a full
// year apart, and `fmt.datetimeShort` carries no year, so both ends rendered
// as the same string.
describe('the Codex project drill states its reported window', () => {
  function stubYearLongProject(): void {
    vi.stubGlobal('fetch', vi.fn(() => Promise.resolve({
      ok: true,
      status: 200,
      json: () => Promise.resolve({
        source: 'codex', resource: 'project', data: {
          detail_kind: 'codex_project', key: 'project:year', label: 'year-project',
          // What `_codex_detail_inputs` actually passes: `now - 365 days` to
          // `now + 1µs`.
          range_start: '2025-08-14T00:55:00Z', range_end: '2026-08-14T00:55:00Z',
          first_seen: '2026-04-28T21:47:00Z', last_seen: '2026-08-14T00:55:00Z',
          session_count: 957, cost_usd: 8307.56, input_tokens: 10,
          cached_input_tokens: 5, output_tokens: 2, reasoning_output_tokens: 1,
          total_tokens: 12, models: [], sessions: [],
        },
      }),
    } as Response)));
  }

  it('labels its totals with the resolved window, in the Claude drill form', async () => {
    stubYearLongProject();
    dispatch({ type: 'OPEN_SOURCE_DETAIL', source: 'codex', resource: 'project', key: 'project:year' });
    render(<SourceDetailModal />);

    const window = await screen.findByTestId('codex-project-window');
    expect(window.textContent).toContain('Aug 14 2025 – Aug 14 2026');
    // It must say the totals are the window's, so the ranked figure beside it
    // is not read as a contradiction.
    expect(window.textContent).toMatch(/totals? cover/i);
  });

  it('renders the range as a real span, not two copies of one date', async () => {
    stubYearLongProject();
    dispatch({ type: 'OPEN_SOURCE_DETAIL', source: 'codex', resource: 'project', key: 'project:year' });
    render(<SourceDetailModal />);

    const detail = await screen.findByTestId('codex-project-detail');
    const range = detail.querySelector('[data-testid="codex-project-range"]')!;
    expect(range.textContent).toContain('Aug 14 2025 – Aug 14 2026');
    // The shipped form: "Aug 14 00:55 UTC → Aug 14 00:55 UTC", a year rendered
    // as a zero-width span directly below a FIRST SEEN of Apr 28.
    expect(range.textContent).not.toMatch(/Aug 14 \d{2}:\d{2}.*→.*Aug 14 \d{2}:\d{2}/);
  });
});

// #769 S9 QA P1 — the partial Codex BLOCK payload must render, not crash.
//
// `_codex_partial_source_detail` builds a block payload through
// `_source_safe_native_detail`, whose `block` allowlist intersects the
// published quota-block row. That row carries no `forecast`, no
// `observations`, no `milestones` and no `freshness`, so the partial payload
// is exactly these fourteen keys:
//
//   detail_kind, key, label, start_at, end_at, resets_at, current_percent,
//   orphaned, is_active, cost_usd, model_breakdowns, window_minutes,
//   metadata_availability, metadata_reason
//
// The client read `d.forecast.projected_percent` unguarded, so React threw
// `TypeError: Cannot read properties of undefined (reading
// 'projected_percent')`, no `role="dialog"` mounted, and the error boundary
// claimed the build had changed under the tab — which is untrue here.
//
// The project sibling on the same generation renders its real figures under a
// "Project metadata is unavailable for this item." banner. The block route
// gets the same disclosure rather than a blank panel or an error card.
describe('#769 S9 — a partial Codex block detail renders its partial fallback', () => {
  // Exactly what the server emits: no forecast, observations, milestones or
  // freshness key at all. Spelled as a literal object rather than built by
  // deletion so a future server change cannot silently widen it here.
  const PARTIAL_BLOCK_PAYLOAD = {
    detail_kind: 'codex_block',
    key: 'block:partial',
    label: '08:00 Jul 21 UTC',
    start_at: '2026-07-21T08:00:00Z',
    end_at: '2026-07-21T13:00:00Z',
    resets_at: '2026-07-21T13:00:00Z',
    current_percent: 42,
    orphaned: false,
    is_active: true,
    cost_usd: 1.25,
    model_breakdowns: [],
    window_minutes: 300,
    metadata_availability: 'partial',
    metadata_reason: 'Project metadata is unavailable for this item.',
  };

  function stubPartialBlock(): void {
    vi.stubGlobal('fetch', vi.fn(() => Promise.resolve({
      ok: true,
      status: 200,
      json: () => Promise.resolve({
        source: 'codex', resource: 'block', data: PARTIAL_BLOCK_PAYLOAD,
      }),
    } as Response)));
  }

  it('mounts the dialog instead of throwing on the absent forecast', async () => {
    stubPartialBlock();
    dispatch({ type: 'OPEN_SOURCE_DETAIL', source: 'codex', resource: 'block', key: 'block:partial' });
    render(<SourceDetailModal />);

    const detail = await screen.findByTestId('codex-block-detail');
    expect(screen.getByRole('dialog')).toBeInTheDocument();
    expect(screen.queryByTestId('source-detail-error')).not.toBeInTheDocument();
    // The figures the partial payload DOES carry are still reported.
    expect(detail).toHaveTextContent('$1.25');
    expect(detail).toHaveTextContent('42%');
  });

  it('discloses the partial metadata the way the project sibling does', async () => {
    stubPartialBlock();
    dispatch({ type: 'OPEN_SOURCE_DETAIL', source: 'codex', resource: 'block', key: 'block:partial' });
    render(<SourceDetailModal />);

    const detail = await screen.findByTestId('codex-block-detail');
    expect(detail).toHaveTextContent('Project metadata is unavailable for this item.');
  });

  it('renders each omitted progression field as its own empty state', async () => {
    stubPartialBlock();
    dispatch({ type: 'OPEN_SOURCE_DETAIL', source: 'codex', resource: 'block', key: 'block:partial' });
    render(<SourceDetailModal />);

    const detail = await screen.findByTestId('codex-block-detail');
    // forecast — the field that crashed.
    expect(detail).toHaveTextContent('Projected at reset');
    // freshness, observations, milestones — guarded already, pinned here so a
    // fix that guards only the forecast cannot pass this describe block.
    expect(detail).toHaveTextContent('unavailable');
    expect(detail).toHaveTextContent('No model breakdown is available.');
    expect(detail).toHaveTextContent('No retained quota observations are available.');
    expect(detail).toHaveTextContent('No quota milestones were crossed in this window.');
  });
});

// #769 S9 QA P2 — a block detail is fetched under the ROW's own account.
//
// Two Codex accounts that observed one physical quota window publish two
// separately labelled rows sharing one opaque resource key. With the Account
// focus control on "All accounts" the modal resolved no qualifier, both rows
// issued the identical unqualified URL, and `source_detail_lookup` answered
// both from the first published row — so the row labelled with one account
// opened the other account's block.
//
// The qualifier is the row's own `account_key`, which the wire publishes only
// under decoration. A row that carries none sends none; `unattributed` is
// never synthesised where the wire published nothing.
describe('#769 S9 — a block detail is qualified by the row that opened it', () => {
  function stubEcho(): ReturnType<typeof vi.fn> {
    const fetchFn = vi.fn((url: string) => Promise.resolve({
      ok: true,
      status: 200,
      json: () => Promise.resolve({
        source: 'codex', resource: 'block', data: {
          detail_kind: 'codex_block', key: 'block:shared', label: url,
          observed_slot: 0, window_minutes: 300,
          start_at: '2026-07-21T08:00:00Z', end_at: '2026-07-21T13:00:00Z',
          resets_at: '2026-07-21T13:00:00Z', current_percent: 42,
          orphaned: false, is_active: true, cost_usd: 1.25, model_breakdowns: [],
        },
      }),
    } as Response));
    vi.stubGlobal('fetch', fetchFn);
    return fetchFn;
  }

  it('sends the opening row account under All accounts', async () => {
    updateSnapshot(fixture as unknown as Envelope);
    const fetchFn = stubEcho();
    const rowAccount = 'b'.repeat(32);
    dispatch({
      type: 'OPEN_SOURCE_DETAIL',
      source: 'codex',
      resource: 'block',
      key: 'block:shared',
      accountKey: rowAccount,
    });
    render(<SourceDetailModal />);

    await waitFor(() => expect(fetchFn).toHaveBeenCalled());
    expect(fetchFn).toHaveBeenCalledWith(
      `/api/source/codex/block/block%3Ashared?account=${rowAccount}`,
    );
  });

  it('sends no qualifier when the row carries no account_key', async () => {
    updateSnapshot(fixture as unknown as Envelope);
    const fetchFn = stubEcho();
    dispatch({
      type: 'OPEN_SOURCE_DETAIL',
      source: 'codex',
      resource: 'block',
      key: 'block:shared',
      accountKey: null,
    });
    render(<SourceDetailModal />);

    await waitFor(() => expect(fetchFn).toHaveBeenCalled());
    expect(fetchFn).toHaveBeenCalledWith('/api/source/codex/block/block%3Ashared');
  });
});

// #1074 — a 5-hour window can hold a model's separate limit beside the
// account's, or be that limit alone. Neither may read as account usage.
describe('#1074 — a Codex block detail labels model-specific limits', () => {
  const POOL = 'gpt-5.3-codex-spark';

  async function openBlock(over: Record<string, unknown>): Promise<HTMLElement> {
    vi.stubGlobal('fetch', vi.fn(() => Promise.resolve({
      ok: true,
      status: 200,
      json: () => Promise.resolve({
        source: 'codex', resource: 'block', data: {
          detail_kind: 'codex_block', key: 'block:limits', label: 'Codex quota',
          observed_slot: 0, window_minutes: 300,
          start_at: '2026-07-14T13:00:00Z', end_at: '2026-07-14T18:00:00Z',
          resets_at: '2026-07-14T18:00:00Z', orphaned: false, is_active: true,
          cost_usd: 1.25, model_breakdowns: [], ...over,
        },
      }),
    } as Response)));
    dispatch({ type: 'OPEN_SOURCE_DETAIL', source: 'codex', resource: 'block', key: 'block:limits' });
    render(<SourceDetailModal />);
    return screen.findByTestId('codex-block-detail');
  }

  it('lists the other limits of an account window apart from its usage', async () => {
    const detail = await openBlock({
      current_percent: 9, model_pools: [{ model_pool: POOL, current_percent: 36 }],
    });
    expect(detail.querySelector('.kv-dur')).toHaveTextContent('9%Current usage');
    expect(within(detail).getByRole('heading', { name: 'Model-specific limits' })).toBeInTheDocument();
    expect(detail).toHaveTextContent(
      'Separate limits over the same window. They are not part of the usage above.');
    const rows = within(detail).getAllByTestId('codex-block-model-limit-row');
    expect(rows.map((row) => row.textContent)).toEqual([`${POOL}36%`]);
    expect(within(detail).queryByTestId('codex-block-pool-note')).toBeNull();
  });

  it('names the model on a window that is its limit only', async () => {
    const detail = await openBlock({
      current_percent: 41, model_scoped: true, model_pool: POOL,
    });
    const usage = detail.querySelector('.kv-dur')!;
    expect(usage).toHaveTextContent('41%');
    expect(usage).toHaveTextContent(POOL);
    expect(usage).not.toHaveTextContent('Current usage');
    const note = within(detail).getByTestId('codex-block-pool-note');
    expect(note).toHaveTextContent(`${POOL} limit only`);
    expect(note).toHaveTextContent('not account usage');
    expect(note).toHaveTextContent('Codex activity counted in this window');
    expect(within(detail).queryByRole('heading', { name: 'Model-specific limits' })).toBeNull();
  });

  it('leaves an ordinary block without either label', async () => {
    const detail = await openBlock({ current_percent: 9 });
    expect(detail).toHaveTextContent('Current usage');
    expect(detail).not.toHaveTextContent('Model-specific limits');
    expect(within(detail).queryByTestId('codex-block-pool-note')).toBeNull();
  });
});
