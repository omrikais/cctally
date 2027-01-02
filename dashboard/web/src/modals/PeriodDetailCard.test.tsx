import { describe, it, expect } from 'vitest';
import { render, screen } from '@testing-library/react';
import { PeriodDetailCard } from './PeriodDetailCard';
import type { AntigravityWeekRow, DailyPanelRow, PeriodRow, ModelCostRow } from '../types/envelope';
import { makeAntigravityWeek, withheldWeek } from '../test-utils/sourceEnvelope';

const models: ModelCostRow[] = [
  { model: 'claude-opus-4-8', display: 'opus-4-8', chip: 'opus', cost_usd: 10, cost_pct: 66.7 },
  { model: 'claude-haiku-4-5', display: 'haiku-4-5', chip: 'haiku', cost_usd: 5, cost_pct: 33.3 },
];

function periodRow(over: Partial<PeriodRow> = {}): PeriodRow {
  return {
    label: '2026-W26', cost_usd: 15, total_tokens: 100, input_tokens: 40,
    output_tokens: 30, cache_creation_tokens: 20, cache_read_tokens: 10,
    used_pct: 7, dollar_per_pct: 2.1, delta_cost_pct: 5, is_current: false,
    models, ...over,
  };
}

describe('PeriodDetailCard', () => {
  it('renders per-model cost bars via ModelCostBars (.drill-bar-row rows)', () => {
    render(<PeriodDetailCard row={periodRow()} variant="weekly" accentClass="accent-cyan" />);
    const rows = document.querySelectorAll('.drill-bar-row');
    expect(rows).toHaveLength(2);
    // Chip text is the friendly `display` name (not the raw canonical id),
    // so a dated id doesn't overflow the 110px chip column and the card
    // stays consistent with the table's short family key.
    expect(screen.getByText('opus-4-8')).toBeInTheDocument();
    expect(screen.getByText('haiku-4-5')).toBeInTheDocument();
    expect(screen.queryByText('claude-opus-4-8')).toBeNull();
    // The former thin .model-stack bar is gone (swapped for ModelCostBars).
    expect(document.querySelector('.model-stack')).toBeNull();
  });

  it('renders the weekly-only Used % / $/1% stats for the weekly variant', () => {
    render(<PeriodDetailCard row={periodRow()} variant="weekly" accentClass="accent-cyan" />);
    expect(screen.getByText('Used %')).toBeInTheDocument();
    expect(screen.getByText('$/1%')).toBeInTheDocument();
  });

  it('omits the Used % / $/1% stats for monthly', () => {
    render(<PeriodDetailCard row={periodRow({ label: '2026-04' })} variant="monthly" accentClass="accent-pink" />);
    expect(document.querySelectorAll('.drill-bar-row')).toHaveLength(2);
    expect(screen.queryByText('Used %')).toBeNull();
    expect(screen.queryByText('$/1%')).toBeNull();
  });

  it('omits the Used % / $/1% stats for daily', () => {
    render(<PeriodDetailCard row={periodRow({ label: '04-26' })} variant="daily" accentClass="accent-indigo" />);
    expect(document.querySelectorAll('.drill-bar-row')).toHaveLength(2);
    expect(screen.queryByText('Used %')).toBeNull();
  });

  it('shows one-provider All daily models once with their per-model costs and provider', () => {
    // The All adapter keeps a single provider row's models when the other
    // provider has no activity on this date. A legacy Claude row can carry
    // no source; the resolved legs still identify its provider.
    const claude: DailyPanelRow = {
      source: 'claude', date: '2026-04-16', label: '04-16', cost_usd: 15,
      is_today: true, intensity_bucket: 5, models,
      input_tokens: 40, output_tokens: 30, cache_creation_tokens: 20,
      cache_read_tokens: 10, total_tokens: 100, cache_hit_pct: null,
    };
    render(
      <PeriodDetailCard
        row={periodRow({ label: '04-16' })}
        variant="daily"
        accentClass="accent-indigo"
        providerLegs={[{ source: 'claude', row: claude }, { source: 'codex', row: null }]}
      />,
    );

    const bars = document.querySelectorAll('.drill-bar-row');
    expect(bars).toHaveLength(2);
    expect(bars[0]).toHaveTextContent('opus-4-8');
    expect(bars[0]).toHaveTextContent('$10.00');
    expect(bars[1]).toHaveTextContent('haiku-4-5');
    expect(bars[1]).toHaveTextContent('$5.00');
    expect(screen.getAllByText('opus-4-8')).toHaveLength(1);
    expect(screen.getAllByText('haiku-4-5')).toHaveLength(1);
    expect(screen.getAllByText('Claude')).toHaveLength(1);
    expect(screen.queryByTestId('daily-provider-legs')).toBeNull();
    expect(screen.queryByText('No activity')).toBeNull();
  });

  it('renders Codex native Input, Cached input, Output, Reasoning, and Total distinctly', () => {
    render(<PeriodDetailCard row={periodRow({
      source: 'codex',
      codex_tokens: {
        input_tokens: 1_200, cached_input_tokens: 300,
        output_tokens: 400, reasoning_output_tokens: 100, total_tokens: 1_600,
      },
    })} variant="weekly" accentClass="accent-cyan" periodNoun="cycle" windowLabel="Reset cycle" />);

    for (const label of ['Input', 'Cached input', 'Output', 'Reasoning', 'Total']) {
      expect(screen.getByText(label, { exact: true })).toBeInTheDocument();
    }
    expect(screen.queryByText('Cache+', { exact: true })).toBeNull();
    expect(screen.queryByText('Cache-read', { exact: true })).toBeNull();
    expect(screen.getByText('1.2k')).toBeInTheDocument();
    expect(screen.getByText('300')).toBeInTheDocument();
    expect(screen.getByText('400')).toBeInTheDocument();
    expect(screen.getByText('100')).toBeInTheDocument();
    expect(screen.getByText('1.6k')).toBeInTheDocument();
  });

  it('uses cycle copy for Codex weekly deltas and reset windows', () => {
    render(<PeriodDetailCard row={periodRow({
      source: 'codex', week_start_at: '2026-07-13T00:00:00Z',
      week_end_at: '2026-07-20T00:00:00Z',
    })} variant="weekly" accentClass="accent-cyan" periodNoun="cycle" windowLabel="Reset cycle" />);

    expect(screen.getByText(/vs prior cycle/)).toBeInTheDocument();
    expect(screen.getByText(/Reset cycle:/)).toBeInTheDocument();
    expect(screen.queryByText(/Subscription window:/)).toBeNull();
  });
});

// #1267 — the failures detected: a calendar week that passes for a quota week,
// a blank rate without its reason, a server code on the page, and figures that
// are counted elsewhere shown as an empty week.
describe('an Antigravity quota week', () => {
  function card(over: Partial<AntigravityWeekRow>) {
    const week = makeAntigravityWeek(over);
    return render(
      <PeriodDetailCard
        variant="weekly" accentClass="accent-cyan" windowLabel="Provider window"
        row={periodRow({
          source: 'antigravity', label: '04-20', limit_label: 'Gemini weekly', week,
          cost_usd: week.cost_usd, used_pct: week.used_percent,
          dollar_per_pct: week.dollars_per_percent, models: [],
          week_start_at: week.start_at, week_end_at: week.end_at,
          ...(week.calls == null ? {} : { antigravity: week as PeriodRow['antigravity'] }),
        })}
      />,
    ).container;
  }

  it.each([
    ['reset', 'Reset cycle'], ['extrapolated', 'Reset cycle'], ['calendar', 'Calendar week'],
  ] as const)('names its limit and what its time is (%s)', (week_source, label) => {
    const line = card({ week_source }).querySelector('.window')!;
    expect(line).toHaveTextContent('Gemini weekly');
    expect(line).toHaveTextContent(`${label}:`);
    expect(line).not.toHaveTextContent('Provider window');
  });

  it('shows the percent used and the cost of 1%', () => {
    const stats = card({ dollars_per_percent: 0.6 }).querySelector('.stats2')!;
    expect(stats).toHaveTextContent('34.0%');
    expect(stats).toHaveTextContent('$0.60');
  });

  it.each([
    ['third_party_pricing_unverified', /third-party calls have no price/],
    ['below_one_point', /less than 1% was used/],
    ['unpriced_calls', /some calls have no price/],
    ['a_reason_of_a_newer_server', null],
  ] as const)('says why it has no $/1% (%s)', (reason, expected) => {
    const container = card({ dollars_per_percent: null, dollars_per_percent_withheld_reason: reason });
    expect(container.querySelector('.stats2')).toHaveTextContent('—');
    if (expected != null) expect(container).toHaveTextContent(expected);
    expect(container.textContent).not.toMatch(/_/);
  });

  it('does not round a percent up to the 1% it says was not used', () => {
    const stats = card({ used_percent: 0.83 }).querySelector('.stats2')!;
    expect(stats).toHaveTextContent('0.8%');
  });

  it.each([
    ['counted_in_another_section', /counted in another profile's weeks/],
    ['multiple_accounts_spend_unattributed', /more than one Antigravity account/],
    ['a_reason_of_a_newer_server', /not known/],
  ] as const)('says where its usage is instead of showing none (%s)', (reason, expected) => {
    const container = card(withheldWeek(reason));
    expect(container).toHaveTextContent(expected);
    expect(container).toHaveTextContent('34.0%');
    expect(container.querySelector('.tokens-row')).toBeNull();
    expect(container.textContent).not.toMatch(/_|\$0/);
  });
});
