import { beforeEach, describe, expect, it } from 'vitest';
import { act, render, screen, within } from '@testing-library/react';
import { DailyPanel } from './DailyPanel';
import { WeeklyPanel } from './WeeklyPanel';
import { MonthlyPanel } from './MonthlyPanel';
import { SessionsPanel } from './SessionsPanel';
import { ProjectsPanel } from './ProjectsPanel';
import { BlocksPanel } from './BlocksPanel';
import { TrendPanel } from './TrendPanel';
import { ForecastPanel } from './ForecastPanel';
import { _resetForTests, dispatch, updateSnapshot } from '../store/store';
import { FALSE_EMPTY, makeSourceEnvelope, readerText } from '../test-utils/sourceEnvelope';
import fixture from '../../__tests__/fixtures/envelope.json';
import type { DashboardSelection, Envelope, PanelReadFailures } from '../types/envelope';

beforeEach(() => {
  localStorage.clear();
  _resetForTests();
});

function codexEnv(mut?: (b: ReturnType<typeof makeSourceEnvelope>) => void): Envelope {
  const slice = makeSourceEnvelope();
  mut?.(slice);
  return slice as unknown as Envelope;
}

describe('Codex-native panel rendering (§6.2-§6.5)', () => {
  beforeEach(() => {
    updateSnapshot(fixture as unknown as Envelope);
    dispatch({ type: 'SET_ACTIVE_SOURCE', source: 'codex' });
  });

  it('Daily renders the canonical heatmap with Codex-adapted values', () => {
    const { container } = render(<DailyPanel />);
    expect(container.querySelector('.daily-cal-grid')).toBeInTheDocument();
    expect(screen.getAllByText('$12.30').length).toBeGreaterThan(0);
    expect(container.querySelector('.codex-period-table')).toBeNull();
  });

  it('Sessions renders provider-native rows with native vocabulary', () => {
    render(<SessionsPanel />);
    const table = screen.getByTestId('codex-sessions-table');
    expect(table).toHaveTextContent('Session 1');
    expect(table).toHaveTextContent('Session 2');
    expect(table).toHaveTextContent('gpt-5-codex');
  });

  it('Projects renders the canonical leaderboard', () => {
    const { container } = render(<ProjectsPanel />);
    expect(container.querySelector('.projects-row')).toHaveTextContent('alpha');
    expect(container.querySelector('.codex-projects-table')).toBeNull();
  });

  it('Blocks renders native 5-hour activity with model-split canonical gauges', () => {
    const env = structuredClone(fixture) as unknown as Envelope;
    env.sources!.codex.data!.quota.blocks[0] = {
      ...env.sources!.codex.data!.quota.blocks[0],
      window_minutes: 300,
      start_at: '2026-04-24T13:00:00Z',
      cost_usd: 12.3,
      model_breakdowns: [
        { modelName: 'gpt-5.6-sol', cost: 8 },
        { modelName: 'gpt-5.6-terra', cost: 4.3 },
      ],
    };
    updateSnapshot(env);
    const { container } = render(<BlocksPanel />);
    expect(container.querySelector('.blocks-row')).toHaveTextContent('gpt-5.6-sol');
    expect(container.querySelector('.blocks-row')).toHaveTextContent('gpt-5.6-terra');
    expect(container.querySelector('.gauge-track')).toBeInTheDocument();
    expect(container.querySelector('.panel-foot')).toHaveTextContent('$12.30');
  });

  it('Blocks uses the canonical empty state when Codex has no 5-hour blocks', () => {
    const env = structuredClone(fixture) as unknown as Envelope;
    env.sources!.codex.data!.quota.blocks = [{
      key: 'block:weekly-only', source: 'codex', label: '7-day limit',
      window_minutes: 10_080, start_at: '2026-04-23T00:00:00Z',
      end_at: '2026-04-30T00:00:00Z', resets_at: '2026-04-30T00:00:00Z',
      current_percent: 61, orphaned: false, is_active: true,
      cost_usd: 0, model_breakdowns: [],
    }];
    updateSnapshot(env);

    const { container } = render(<BlocksPanel />);
    expect(container.querySelector('.blocks-row')).toBeNull();
    expect(container.querySelector('.panel-empty')).toHaveTextContent(
      'No 5-hour activity blocks in the current Codex cycle.',
    );
  });

  it.each([
    ['daily', DailyPanel],
    ['weekly', WeeklyPanel],
    ['monthly', MonthlyPanel],
    ['projects', ProjectsPanel],
    ['blocks', BlocksPanel],
  ] as const)('renders %s in one canonical panel frame', (_kind, Panel) => {
    const { container, unmount } = render(<Panel />);
    const frame = container.querySelector('.panel');
    expect(frame).toBeInTheDocument();
    expect(frame?.querySelector('.panel-header h2')).toBeInTheDocument();
    expect(frame?.querySelector('.panel-header .panel-grip')).toBeInTheDocument();
    expect(frame?.querySelector(':scope > .panel-body')).toBeInTheDocument();
    expect(container.querySelector('.panel-source-codex')).toBeNull();
    unmount();
  });
});

describe('All-mode provider-labeled sections (§5.5 Layer 2)', () => {
  beforeEach(() => {
    updateSnapshot(fixture as unknown as Envelope);
    dispatch({ type: 'SET_ACTIVE_SOURCE', source: 'all' });
  });

  it('Daily renders one canonical shell with combined provider values', () => {
    const { container } = render(<DailyPanel />);
    expect(container.querySelectorAll('.panel')).toHaveLength(1);
    expect(container.querySelector('.daily-cal-grid')).toBeInTheDocument();
    expect(container.querySelector('.source-provider-section')).toBeNull();
    expect(container.querySelector('.panel .panel')).toBeNull();
  });
});

describe('availability chrome (§5.5 Layer 3)', () => {
  it('Codex hydrating → skeleton', () => {
    updateSnapshot(
      codexEnv((b) => {
        b.sources.codex = {
          ...b.sources.codex,
          availability: 'partial',
          data: null,
          capabilities: {},
          warnings: [],
          last_success_at: null,
        };
      }),
    );
    dispatch({ type: 'SET_ACTIVE_SOURCE', source: 'codex' });
    render(<DailyPanel />);
    expect(document.querySelector('.panel-skeleton')).toBeInTheDocument();
  });

  it('Codex partial/stale → degraded chip beside retained data', () => {
    updateSnapshot(
      codexEnv((b) => {
        b.sources.codex = {
          ...b.sources.codex,
          availability: 'partial',
          freshness: 'stale',
          warnings: [{ code: 'source_ingest_contended', message: 'Source ingest is in progress.' }],
        };
      }),
    );
    dispatch({ type: 'SET_ACTIVE_SOURCE', source: 'codex' });
    render(<DailyPanel />);
    expect(screen.getByRole('status', { name: /Source ingest is in progress/ })).toHaveTextContent('partial');
    // retained data still renders
    expect(document.querySelector('.daily-cal-grid')).toBeInTheDocument();
  });

  it.each([
    ['missing', undefined],
    ['ingest', 'ingest'],
    ['read_model', 'read_model'],
    ['unknown', 'future-domain'],
  ] as const)(
    'shows a %s source-wide warning on Daily and Projects',
    (label, domain) => {
      updateSnapshot(
        codexEnv((b) => {
          b.sources.codex = {
            ...b.sources.codex,
            availability: 'partial',
            freshness: 'fresh',
            warnings: [{
              code: `source_${label}`,
              message: `Source-wide ${label} warning.`,
              ...(domain === undefined ? {} : { domain }),
            }],
          };
        }),
      );
      dispatch({ type: 'SET_ACTIVE_SOURCE', source: 'codex' });

      const daily = render(<DailyPanel />);
      const projects = render(<ProjectsPanel />);

      expect(daily.container.querySelector('.panel-degraded-chip')).toHaveAccessibleName(
        `Degraded: Source-wide ${label} warning.`,
      );
      expect(projects.container.querySelector('.panel-degraded-chip')).toHaveAccessibleName(
        `Degraded: Source-wide ${label} warning.`,
      );
    },
  );

  it('keeps a projects-only warning scoped to Projects', () => {
    updateSnapshot(
      codexEnv((b) => {
        b.sources.codex = {
          ...b.sources.codex,
          availability: 'partial',
          freshness: 'fresh',
          warnings: [{
            code: 'codex_metadata_incomplete',
            message: 'Project metadata is incomplete.',
            domain: 'projects',
          }],
        };
      }),
    );
    dispatch({ type: 'SET_ACTIVE_SOURCE', source: 'codex' });

    const daily = render(<DailyPanel />);
    const projects = render(<ProjectsPanel />);

    expect(daily.container.querySelector('.panel-degraded-chip')).toBeNull();
    expect(projects.container.querySelector('.panel-degraded-chip')).toHaveAccessibleName(
      'Degraded: Project metadata is incomplete.',
    );
  });
});

// #1179 — each case renders a list the server could not read and proves the
// reader is not told it is empty.
describe('a panel whose read failed (#1179)', () => {
  function show(
    source: DashboardSelection,
    failures: PanelReadFailures | undefined,
    mut: (env: Envelope) => void,
  ) {
    const env = structuredClone(fixture) as unknown as Envelope;
    env.panel_read_failures = failures;
    mut(env);
    act(() => {
      updateSnapshot(env);
      dispatch({ type: 'SET_ACTIVE_SOURCE', source });
    });
  }
  const failure = (root: Element) => root.querySelector('[data-read-failure]');

  // Detects the All footer summing one provider and calling it the combined cost.
  it('states a failed provider inside its own Weekly group and marks the total partial', () => {
    show('all', { claude: { retrying: true, source: ['weekly'] } }, (env) => {
      env.sources!.claude.data!.periods.weekly.rows = [];
    });
    const { container } = render(<WeeklyPanel />);
    const claude = container.querySelector('[data-provider-section="claude"]')!;
    const codex = container.querySelector('[data-provider-section="codex"]')!;
    expect(failure(claude)).toHaveTextContent(
      "Couldn't read Claude weekly usage. Retrying automatically.",
    );
    expect(claude).toHaveTextContent('unavailable');
    expect(failure(codex)).toBeNull();
    expect(codex.querySelector('.period')).not.toBeNull();
    const foot = container.querySelector('.panel-foot')!;
    expect(foot).toHaveTextContent('Claude unavailable');
    expect(foot).toHaveTextContent('partial cost');
    expect(foot).not.toHaveTextContent('combined cost');
    expect(readerText(container)).not.toMatch(FALSE_EMPTY);
  });

  // Detects a skeleton outranking a failure, and a failure outliving its frame.
  it('shows the failure while hydrating and the empty copy once the read recovers', () => {
    const empty = (hydrating: boolean) => (env: Envelope) => {
      env.monthly!.rows = [];
      env.hydrating = hydrating;
    };
    show('claude', { claude: { retrying: false, legacy: ['monthly'] } }, empty(true));
    const { container } = render(<MonthlyPanel />);
    expect(failure(container)).toHaveTextContent(
      "Couldn't read Claude monthly usage. Press Sync now (r) to try again.",
    );
    show('claude', undefined, empty(false));
    expect(failure(container)).toBeNull();
    expect(container).toHaveTextContent('No usage history yet.');
  });

  // Detects Weekly rows shown under the Trend heading, and a zero cycle count.
  it('gives a failed Claude Trend no count, no chart and no substitute rows', () => {
    show('all', { claude: { retrying: true, legacy: ['trend', 'trend-history'] } }, (env) => {
      env.trend = null;
    });
    const { container } = render(<TrendPanel />);
    expect(container.querySelector('.panel-range-note'))
      .toHaveTextContent(/Claude unavailable · Codex \d+c/);
    const claude = container.querySelector('[data-provider-section="claude"]')!;
    expect(failure(claude)).toHaveTextContent("Couldn't read Claude $/1% trend.");
    expect(claude.querySelector('tbody tr')).toBeNull();
    expect(readerText(container)).not.toMatch(FALSE_EMPTY);
  });

  // Detects "(0 total)", "0 / 0" and "nothing to open yet" for an unread list.
  it('gives a failed Sessions list no zero count, search count or empty button', () => {
    show('claude', { claude: { retrying: true, legacy: ['sessions'] } }, (env) => {
      env.sessions = { ...env.sessions!, total: 0, rows: [] };
    });
    act(() => { dispatch({ type: 'SET_SEARCH', text: 'x' }); });
    const { container } = render(<SessionsPanel />);
    expect(container.querySelector('h2')).toHaveTextContent('(unavailable)');
    expect(failure(container)).toHaveTextContent("Couldn't read Claude sessions.");
    expect(readerText(container)).not.toMatch(FALSE_EMPTY);
  });

  // Detects a filter that hides every row being mistaken for an unread list.
  it('calls a failed Sessions refresh a refresh when a filter hides the rows', () => {
    show('claude', { claude: { retrying: true, legacy: ['sessions'] } }, () => {});
    act(() => { dispatch({ type: 'SET_FILTER', text: 'matches-no-session' }); });
    const { container } = render(<SessionsPanel />);
    expect(failure(container)).toHaveTextContent("Couldn't refresh Claude sessions.");
    expect(container).not.toHaveTextContent('No sessions yet.');
  });

  // Detects an interleaved list that drops the failure because rows exist.
  it('states a failed provider above the other provider\'s Blocks', () => {
    show('all', { claude: { retrying: true, source: ['blocks'] } }, (env) => {
      env.sources!.claude.data!.quota.blocks = [];
      env.sources!.codex.data!.quota.blocks[0] = {
        ...env.sources!.codex.data!.quota.blocks[0],
        window_minutes: 300, cost_usd: 12.3,
      };
    });
    const { container } = render(<BlocksPanel />);
    const line = failure(container)!;
    const row = container.querySelector('.blocks-row')!;
    expect(line).toHaveTextContent("Couldn't read Claude activity blocks.");
    expect(line.compareDocumentPosition(row) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(container.querySelector('.panel-foot')).toHaveTextContent(/partial cost.*Claude unavailable/);
    expect(readerText(container)).not.toMatch(FALSE_EMPTY);
  });

  // Detects a calendar of $0 days, or "No usage history yet.", for a dead source.
  it('states a failed Codex source in Daily', () => {
    show('codex', undefined, (env) => {
      env.sources!.codex = {
        ...env.sources!.codex, availability: 'unavailable', data: null,
        warnings: [{ code: 'source_build_failed', message: 'Source data could not be built.' }],
      };
    });
    const { container } = render(<DailyPanel />);
    expect(failure(container)).toHaveTextContent("Couldn't read Codex daily usage.");
    expect(container.querySelector('.daily-cal-grid')).toBeNull();
    expect(readerText(container)).not.toMatch(FALSE_EMPTY);
  });

  // Detects "Claude forecast is unavailable." standing for both an empty and a
  // failed forecast, and a retained projection losing its refresh line.
  it('tells a failed Forecast from an absent and from a retained one', () => {
    const drop = (env: Envelope) => { env.forecast = null; };
    show('all', { claude: { retrying: true, legacy: ['forecast'] } }, drop);
    const { container } = render(<ForecastPanel />);
    const claude = container.querySelector('[data-provider-section="claude"]') as HTMLElement;
    expect(within(claude).getByRole('status')).toHaveTextContent("Couldn't read Claude forecast.");
    expect(claude).not.toHaveTextContent('Claude forecast is unavailable.');

    show('claude', { claude: { retrying: true, legacy: ['forecast'] } }, (env) => {
      env.sources!.claude.data!.hero.forecast = env.forecast!;
      env.forecast = null;
    });
    expect(failure(container)).toHaveTextContent("Couldn't refresh Claude forecast.");

    show('claude', undefined, drop);
    expect(failure(container)).toBeNull();
    expect(container).toHaveTextContent('Claude forecast is unavailable.');
  });
});
