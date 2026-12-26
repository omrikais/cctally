import { beforeEach, describe, expect, it } from 'vitest';
import { cleanup, render, screen } from '@testing-library/react';
import { RecentAlertsPanel } from './RecentAlertsPanel';
import { RecentAlertsModal } from './RecentAlertsModal';
import { _resetForTests, dispatch, updateSnapshot } from '../store/store';
import { makeClaudeWeek, makeSourceEnvelope } from '../test-utils/sourceEnvelope';
import type { AccountCard, AlertEntry, Envelope } from '../types/envelope';

const WORK = 'a'.repeat(32);
const PERSONAL = 'b'.repeat(32);

function card(accountKey: string, label: string): AccountCard {
  return {
    accountKey, label, plan: 'pro', active: false, weeklyPercent: 10,
    fiveHourPercent: null, resetsAt: null, spendUsd: 0, inputTokens: 0,
    cachedInputTokens: 0, outputTokens: 0, reasoningOutputTokens: 0, totalTokens: 0,
  };
}

function alert(
  threshold: number,
  accountKey?: string,
  accountLabel?: string,
): AlertEntry {
  return {
    id: `weekly:2026-07-13:${threshold}:0`,
    axis: 'weekly',
    threshold,
    crossed_at: `2026-07-15T13:0${threshold % 10}:00Z`,
    alerted_at: `2026-07-15T13:0${threshold % 10}:00Z`,
    context: { week_start_date: '2026-07-13' },
    ...(accountKey == null ? {} : { accountKey, accountLabel }),
  } as AlertEntry;
}

function decoratedClaudeEnv(): Envelope {
  const env = makeSourceEnvelope() as unknown as Envelope & {
    sources: {
      claude: {
        data: {
          accounts?: AccountCard[];
          alerts: { rows: Record<string, unknown>[] };
        };
      };
    };
  };
  env.sources.claude.data.accounts = [card(WORK, 'work'), card(PERSONAL, 'personal')];
  env.alerts = [
    alert(91, WORK, 'work'),
    alert(92, PERSONAL, 'personal'),
    alert(93, '*', 'All accounts'),
  ];
  // #556 S3 §3.1 — a bundle is present, so the panel and the modal read the
  // Claude PROJECTION rather than the legacy array. The projection is that
  // array filtered by ownership and preserves every field of the rows it keeps
  // (§3.2), which is exactly what account scoping depends on, so the two carry
  // identical rows here.
  env.sources.claude.data.alerts = {
    rows: env.alerts.map((a) => ({
      ...a, source: 'claude', key: (a as { id: string }).id,
    })) as Record<string, unknown>[],
  };
  return env;
}

function focusWork(): void {
  const env = decoratedClaudeEnv();
  updateSnapshot(env);
  dispatch({
    type: 'INGEST_SNAPSHOT_ALERTS',
    alerts: env.alerts,
    alertsSettings: {
      enabled: true,
      weekly_thresholds: [90, 95],
      five_hour_thresholds: [90, 95],
      budget_thresholds: [90, 95],
    },
    isFirstTick: true,
  });
  dispatch({ type: 'SET_ACTIVE_SOURCE', source: 'claude' });
  dispatch({ type: 'SET_ACCOUNT_FOCUS', source: 'claude', slot: 'provider', account: WORK });
}

beforeEach(() => {
  cleanup();
  localStorage.clear();
  _resetForTests();
});

describe('Recent alerts account decoration (#345)', () => {
  it('filters a focused Claude panel while retaining the vendor-wide row', () => {
    focusWork();
    const { container } = render(<RecentAlertsPanel />);
    expect(container.querySelector('[data-testid="alerts-unfiltered-note"]')).toBeNull();
    expect(screen.getByTestId('alerts-account-note').textContent).toContain('work');
    expect(screen.getByText('work')).toBeTruthy();
    expect(screen.getByText('All accounts')).toBeTruthy();
    expect(screen.queryByText('personal')).toBeNull();
    expect(container.querySelectorAll('.alert-row')).toHaveLength(2);
  });

  it('shows the conditional Account column and chips in the focused modal', () => {
    focusWork();
    const { container } = render(<RecentAlertsModal />);
    expect(screen.getByRole('columnheader', { name: 'Account' })).toBeTruthy();
    expect(screen.getByText('work')).toBeTruthy();
    expect(screen.getByText('All accounts')).toBeTruthy();
    expect(screen.queryByText('personal')).toBeNull();
    expect(container.querySelectorAll('.alert-modal-row')).toHaveLength(2);
  });

  it('keeps an undecorated single-account row free of account UI', () => {
    const env = makeSourceEnvelope() as unknown as Envelope & {
      sources: { claude: { data: { accounts?: AccountCard[] } } };
    };
    env.sources.claude.data.accounts = [card(WORK, 'work')];
    env.alerts = [alert(91)];
    updateSnapshot(env);
    dispatch({
      type: 'INGEST_SNAPSHOT_ALERTS',
      alerts: env.alerts,
      alertsSettings: {
        enabled: true,
        weekly_thresholds: [90, 95],
        five_hour_thresholds: [90, 95],
        budget_thresholds: [90, 95],
      },
      isFirstTick: true,
    });
    dispatch({ type: 'SET_ACTIVE_SOURCE', source: 'claude' });
    const { container } = render(<RecentAlertsModal />);
    expect(screen.queryByRole('columnheader', { name: 'Account' })).toBeNull();
    expect(container.querySelector('.alert-account-chip')).toBeNull();
  });
});

// #960 — `header.used_pct` is the account that reported last. The list above
// the gauge is already filtered to the focused account, so printing the other
// one's percent there states a distance to the threshold that is not theirs.
describe('Empty alerts gauge under an account focus (#960)', () => {
  function seedEmpty(weeks: Envelope['claude_current_weeks'], focus: string | null): void {
    const env = decoratedClaudeEnv();
    env.alerts = [];
    (env.sources as unknown as { claude: { data: { alerts: unknown } } })
      .claude.data.alerts = { rows: [] };
    env.header = { used_pct: 88 } as Envelope['header'];
    env.claude_current_weeks = weeks;
    updateSnapshot(env);
    dispatch({ type: 'SET_ACTIVE_SOURCE', source: 'claude' });
    if (focus != null) {
      dispatch({ type: 'SET_ACCOUNT_FOCUS', source: 'claude', slot: 'provider', account: focus });
    }
  }
  const zero = {
    [WORK]: makeClaudeWeek({ account_key: WORK, account_label: 'work', used_pct: 0 }),
  };

  it.each([
    ['the panel', RecentAlertsPanel], ['the modal', RecentAlertsModal],
  ])('%s reads the focused account, and dashes when it has no reading', (_name, Surface) => {
    const hero = (weeks: Envelope['claude_current_weeks'], focus: string | null) => {
      cleanup();
      _resetForTests();
      localStorage.clear();
      seedEmpty(weeks, focus);
      return render(<Surface />).container.querySelector('.ra-gauge-hero')?.textContent;
    };
    expect(hero(zero, WORK)).toBe('0%');
    expect(hero({
      [WORK]: { state: 'no_current_reading', account_label: 'work', week_label: null, current_week: null },
    } as Envelope['claude_current_weeks'], WORK)).toBe('\u2014');
    expect(hero(zero, null)).toBe('88%');
  });
});
