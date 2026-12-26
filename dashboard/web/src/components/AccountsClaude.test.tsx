// #341 Task 4 (Ruling C) — the generic account chip row + hero cards are
// provider-neutral, so a DECORATED Claude source (`data.accounts[]` emitted by
// the Python `_claude_accounts_wire`) lights them up exactly like Codex. This
// proves the symmetry: the same components that render Codex accounts render
// Claude accounts, and an undecorated Claude source stays absent (R8).
import { beforeEach, describe, expect, it } from 'vitest';
import { act, render, screen, cleanup } from '@testing-library/react';
import { AccountChipRow } from './AccountChipRow';
import { AccountHeroCards } from './AccountHeroCards';
import { Header } from './Header';
import { HeroStrip } from './HeroStrip';
import { _resetForTests, dispatch, updateSnapshot } from '../store/store';
import {
  CLAUDE_ACCOUNT_ALT,
  CLAUDE_ACCOUNT_MAIN,
  makeAllSourceEntry,
  makeClaudeCurrentWeeks,
  makeClaudeWeek,
  makeDecoratedClaudeSourceData,
  makeSourceEnvelope,
} from '../test-utils/sourceEnvelope';
import type { AccountCard, ClaudeAccountWeekEnvelope, Envelope } from '../types/envelope';

const A = 'a'.repeat(32);
const B = 'b'.repeat(32);

function card(over: Partial<AccountCard> & { accountKey: string; label: string }): AccountCard {
  return {
    accountKey: over.accountKey, label: over.label, plan: over.plan ?? 'max',
    active: over.active ?? false, weeklyPercent: over.weeklyPercent ?? null,
    fiveHourPercent: over.fiveHourPercent ?? null, resetsAt: over.resetsAt ?? null,
    spendUsd: over.spendUsd ?? 0, inputTokens: 0, cachedInputTokens: 0,
    outputTokens: 0, reasoningOutputTokens: 0, totalTokens: 0,
    unattributed: over.unattributed,
  };
}

// Attach `data.accounts[]` to the CLAUDE source entry (symmetric with the Codex
// helper in AccountChipRow.test.tsx / AccountHeroCards.test.tsx).
function decoratedClaudeEnv(accounts: AccountCard[]): Envelope {
  const slice = makeSourceEnvelope() as unknown as {
    sources: { claude: { data: { accounts?: AccountCard[] } } };
  };
  slice.sources.claude.data.accounts = accounts;
  return {
    ...slice,
    claude_current_weeks: {
      [A]: makeClaudeWeek({ account_key: A, account_label: 'work', used_pct: 43 }),
      [B]: makeClaudeWeek({ account_key: B, account_label: 'personal', used_pct: 9 }),
    },
  } as unknown as Envelope;
}

function decoratedClaudeHeroEnv(
  weeks?: Record<string, ClaudeAccountWeekEnvelope>,
): Envelope {
  const slice = makeSourceEnvelope();
  const data = makeDecoratedClaudeSourceData();
  // Each latest cost row belongs to its own account window; these need not
  // share bounds, so a merged total must not claim one "this cycle".
  data.accounts![1] = {
    ...data.accounts![1],
    spendWindow: { kind: 'subscription-week', startAt: '2026-04-22T00:00:00Z', endAt: '2026-04-29T00:00:00Z' },
  };
  const claude = {
    ...slice.sources.claude,
    data,
  };
  return {
    header: {
      week_label: 'Jul 24–Jul 31',
      used_pct: 64,
      five_hour_pct: 37,
      dollar_per_pct: 1.38,
      forecast_pct: 95,
      forecast_verdict: 'cap',
      vs_last_week_delta: null,
    },
    current_week: {
      used_pct: 64,
      five_hour_pct: 37,
      five_hour_resets_in_sec: null,
      spent_usd: 88.2,
      dollar_per_pct: 1.38,
      reset_at_utc: '2026-04-30T00:00:00Z',
      reset_in_sec: 216000,
      last_snapshot_age_sec: 30,
      milestones: [],
      freshness: {
        label: 'fresh',
        captured_at: '2026-04-24T13:00:00Z',
        age_seconds: 30,
      },
      five_hour_block: null,
      account_key: CLAUDE_ACCOUNT_MAIN,
      account_label: 'claude-main',
    },
    claude_current_weeks: makeClaudeCurrentWeeks(weeks),
    ...slice,
    sources: {
      ...slice.sources,
      claude,
      all: makeAllSourceEntry(claude, slice.sources.codex),
    },
  } as unknown as Envelope;
}

beforeEach(() => {
  localStorage.clear();
  _resetForTests();
  cleanup();
});

describe('decorated Claude source lights up the generic account UI (Ruling C)', () => {
  it('chip row: undecorated Claude renders nothing (R8 byte-stable)', () => {
    updateSnapshot(makeSourceEnvelope() as unknown as Envelope);
    dispatch({ type: 'SET_ACTIVE_SOURCE', source: 'claude' });
    const { container } = render(<AccountChipRow />);
    expect(container.querySelector('[data-testid="account-chip-row"]')).toBeNull();
  });

  it('chip row: decorated Claude renders the radiogroup + one chip per account', () => {
    updateSnapshot(decoratedClaudeEnv([
      card({ accountKey: A, label: 'work', weeklyPercent: 42, active: true }),
      card({ accountKey: B, label: 'personal', weeklyPercent: 8 }),
    ]));
    dispatch({ type: 'SET_ACTIVE_SOURCE', source: 'claude' });
    render(<AccountChipRow />);
    expect(screen.getByRole('radiogroup', { name: 'Account focus' })).toBeTruthy();
    const radios = screen.getAllByRole('radio');
    expect(radios.map((r) => r.textContent)).toEqual(['All accounts', 'work43%', 'personal9%']);
  });

  it('hero cards: decorated Claude renders one per-account card with spend', () => {
    updateSnapshot(decoratedClaudeEnv([
      card({ accountKey: A, label: 'work', weeklyPercent: 42, fiveHourPercent: 60, spendUsd: 12.5, active: true }),
      card({ accountKey: B, label: 'personal', weeklyPercent: 8, fiveHourPercent: 3, spendUsd: 1.25 }),
    ]));
    dispatch({ type: 'SET_ACTIVE_SOURCE', source: 'claude' });
    render(<AccountHeroCards />);
    const cards = screen.getAllByTestId('account-hero-card');
    expect(cards.map((c) => c.getAttribute('data-account'))).toEqual([A, B]);
    expect(screen.getByText('work')).toBeTruthy();
    expect(screen.getByText('$12.50')).toBeTruthy();
    expect(screen.getByText('$1.25')).toBeTruthy();
  });

  it('hero cards: undecorated Claude renders nothing', () => {
    updateSnapshot(makeSourceEnvelope() as unknown as Envelope);
    dispatch({ type: 'SET_ACTIVE_SOURCE', source: 'claude' });
    const { container } = render(<AccountHeroCards />);
    expect(container.querySelector('[data-testid="account-hero-cards"]')).toBeNull();
  });
});

describe('decorated Claude hero disclosure (#423 items 15 and 21)', () => {
  it('blanks merged quota values and points to the per-account strip', () => {
    updateSnapshot(decoratedClaudeHeroEnv());
    dispatch({ type: 'SET_ACTIVE_SOURCE', source: 'claude' });
    const { container } = render(<HeroStrip />);

    const hero = container.querySelector('.hero-strip')!;
    expect(hero).not.toHaveTextContent('64.0%');
    expect(hero).not.toHaveTextContent('5-HOUR37%');
    expect(hero).not.toHaveTextContent('Forecast @ reset95%');
    expect(hero).toHaveTextContent('per account');
    expect(hero).toHaveTextContent('SPENT · ACCOUNT CYCLES$107.60');
    expect(hero.querySelector('.hero-spent')).toHaveAttribute('aria-label', 'Spent across latest account cycles');
    expect(screen.getAllByTestId('account-hero-card')).toHaveLength(2);
  });

  it('does not assert a cycle for a merged cost whose account period is unresolved', () => {
    const env = decoratedClaudeHeroEnv() as Envelope & {
      sources: { claude: { data: { accounts: AccountCard[] } } };
    };
    env.sources.claude.data.accounts[1] = {
      ...env.sources.claude.data.accounts[1],
      spendUsd: 19.4,
      spendWindow: undefined,
    };
    updateSnapshot(env);
    dispatch({ type: 'SET_ACTIVE_SOURCE', source: 'claude' });
    const { container } = render(<HeroStrip />);
    const spent = container.querySelector('.hero-spent')!;
    expect(spent).toHaveTextContent('SPENT · ACCOUNT TOTAL$107.60');
    expect(spent).toHaveAttribute('aria-label', 'Sum of available account costs');
  });

  function focusAlt(env: Envelope) {
    updateSnapshot(env);
    dispatch({ type: 'SET_ACTIVE_SOURCE', source: 'claude' });
    dispatch({
      type: 'SET_ACCOUNT_FOCUS', source: 'claude', slot: 'provider', account: CLAUDE_ACCOUNT_ALT,
    });
    return render(<HeroStrip />);
  }

  // #960 — the roster card (22% / 8% / $19.40) and the owner's card (64% / 37%
  // / $88.20) are both on the wire, and neither is the focused account's live
  // current cycle.
  it('reads a focused account from its own current cycle', () => {
    const { container } = focusAlt(decoratedClaudeHeroEnv());

    const hero = container.querySelector('.hero-strip')!;
    expect(hero.querySelector('.hero-usage')).toHaveTextContent('CYCLE USAGE · Apr 21–Apr 28');
    expect(hero).toHaveTextContent('23.0%');
    expect(hero).toHaveTextContent('5-HOUR9%');
    expect(hero.querySelector('.hu-reset')).toHaveTextContent('resets in 4d 10h');
    expect(hero).toHaveTextContent('SPENT THIS CYCLE$21.25');
    expect(hero.querySelector('.hero-spent')).toHaveAttribute('aria-label', 'Spent this cycle');
    expect(hero).toHaveTextContent('$0.92 / 1% used');
    // The freshness is the child's 2h, not the owner's 30s.
    expect(hero.querySelector('.sup-fresh')).toHaveAttribute('data-freshness', 'stale');
    expect(hero).not.toHaveTextContent('64.0%');
    expect(hero).not.toHaveTextContent('5-HOUR37%');
    expect(hero).not.toHaveTextContent('Forecast @ reset95%');
    // The strip under it agrees with it, including the period of its spend.
    const strip = screen.getByTestId('account-hero-card');
    expect(strip).toHaveTextContent('Weekly23%');
    expect(strip).toHaveTextContent('5h9%');
    expect(strip).toHaveTextContent('$21.25');
    expect(screen.getByTestId('account-card-window')).toHaveTextContent('subscription week');
  });

  it('keeps a zero as a value rather than a missing one', () => {
    const { container } = focusAlt(decoratedClaudeHeroEnv({
      [CLAUDE_ACCOUNT_ALT]: makeClaudeWeek({
        account_key: CLAUDE_ACCOUNT_ALT, account_label: 'claude-alt',
        used_pct: 0, five_hour_pct: 0, spent_usd: 0, reset_in_sec: 0,
      }),
    }));
    const hero = container.querySelector('.hero-strip')!;
    expect(hero.querySelector('.hu-num')!.textContent).toBe('0.0%');
    expect(hero).toHaveTextContent('5-HOUR0%');
    expect(hero.querySelector('.hs-big')!.textContent).toBe('$0');
    expect(hero.querySelector('.is-blank')).toBeNull();
    expect(screen.getByTestId('account-hero-card')).toHaveTextContent('$0.00');
  });

  // The failure detected: an account whose week ended is shown the week that
  // ended, or the owner's, as if it were current.
  it.each<[ClaudeAccountWeekEnvelope['state'], string]>([
    ['no_current_reading', 'no current reading'],
    // One line: the account, then the remedy (#1179).
    ['build_failed', "Couldn't load claude-alt's current cycle. Press Sync now (r) to try again."],
  ])('shows a dimmed blank and the visible reason for %s', (state, reason) => {
    const { container } = focusAlt(decoratedClaudeHeroEnv({
      [CLAUDE_ACCOUNT_ALT]: {
        state, account_label: 'claude-alt', week_label: null, current_week: null,
      },
    }));
    const hero = container.querySelector('.hero-strip')!;
    const pct = hero.querySelector('.hu-num')!;
    expect(pct.textContent).toBe('—');
    expect(pct.className).toContain('is-blank');
    const spent = hero.querySelector('.hs-big')!;
    expect(spent.textContent).toBe('—');
    expect(spent.className).toContain('is-blank');
    expect(hero.querySelector('.hu-reset')!.textContent).toBe(reason);
    expect(hero).not.toHaveTextContent("Couldn't read");
    expect(hero).not.toHaveTextContent('resets');
    const strip = screen.getByTestId('account-hero-card');
    expect(strip).toHaveTextContent('Weekly—');
    expect(strip.querySelector('.account-hero-card-spend')!.textContent).toBe('—');
    expect(screen.queryByTestId('account-card-window')).toBeNull();
  });

  it('keeps the unattributed bucket totals-only', () => {
    const env = decoratedClaudeHeroEnv({
      unattributed: {
        state: 'unattributed', account_label: 'Unattributed', week_label: null, current_week: null,
      },
    }) as unknown as { sources: { claude: { data: { accounts: AccountCard[] } } } };
    env.sources.claude.data.accounts.push(card({
      accountKey: 'unattributed', label: 'Unattributed', spendUsd: 3.5, unattributed: true,
    }));
    updateSnapshot(env as unknown as Envelope);
    dispatch({ type: 'SET_ACTIVE_SOURCE', source: 'claude' });
    dispatch({
      type: 'SET_ACCOUNT_FOCUS', source: 'claude', slot: 'provider', account: 'unattributed',
    });
    const { container } = render(<HeroStrip />);
    expect(container.querySelector('.hero-spent')).toHaveTextContent('SPENT · ACCOUNT$3.50');
    expect(container.querySelector('.hu-num')!.textContent).toBe('—');
    expect(screen.getByTestId('account-hero-card')).toHaveTextContent('$3.50');
  });

  // An unfocused strip prints each account's own live percentage, and keeps the
  // retained spend that the merged headline above it adds up.
  it('takes unfocused strip percentages from the current cycles', () => {
    updateSnapshot(decoratedClaudeHeroEnv({
      [CLAUDE_ACCOUNT_ALT]: {
        state: 'no_current_reading', account_label: 'claude-alt', week_label: null, current_week: null,
      },
    }));
    dispatch({ type: 'SET_ACTIVE_SOURCE', source: 'claude' });
    render(<HeroStrip />);
    const [main, alt] = screen.getAllByTestId('account-hero-card');
    expect(main).toHaveTextContent('Weekly51%');
    expect(main).toHaveTextContent('$88.20');
    expect(alt).toHaveTextContent('Weekly—');
    expect(alt).not.toHaveTextContent('resets');
    expect(alt).toHaveTextContent('$19.40');
  });

  it('moves the condensed mobile readout with the focus', () => {
    updateSnapshot(decoratedClaudeHeroEnv());
    dispatch({ type: 'SET_ACTIVE_SOURCE', source: 'claude' });
    dispatch({ type: 'SET_HERO_SCROLLED', scrolled: true });
    const { container } = render(<Header />);
    const readout = () => container.querySelector('.topbar-condensed')!.textContent;
    expect(readout()).toBe('64.0% · resets 2d 12h');
    const focus = (account: string) => act(() => dispatch({
      type: 'SET_ACCOUNT_FOCUS', source: 'claude', slot: 'provider', account,
    }));
    focus(CLAUDE_ACCOUNT_ALT);
    expect(readout()).toBe('23.0% · resets 4d 10h');
    act(() => updateSnapshot(decoratedClaudeHeroEnv({
      [CLAUDE_ACCOUNT_ALT]: {
        state: 'no_current_reading', account_label: 'claude-alt', week_label: null, current_week: null,
      },
    })));
    expect(readout()).toBe('— · no current reading');
  });

  it('blanks both Claude quota slots on All and keeps Claude cards visible', () => {
    updateSnapshot(decoratedClaudeHeroEnv());
    dispatch({ type: 'SET_ACTIVE_SOURCE', source: 'all' });
    render(<HeroStrip />);

    const usage = screen.getByTestId('shared-hero-usage');
    const support = screen.getByTestId('shared-hero-support');
    expect(usage).not.toHaveTextContent('64.0%');
    // #556 S1 §5 — the block label names the cycle it covers, and the support
    // zone's duplicated quota row became the provider's own spend leg. The
    // decoration contract itself is unchanged: both still blank to per account.
    expect(usage).toHaveTextContent('CLAUDE · WEEK · per account');
    expect(support).toHaveTextContent('Claude · account cycles$107.60 · 2 accounts');
    expect(screen.getByTestId('hero-claude-reset')).toHaveTextContent('per account');
    expect(screen.getByText(/Claude accounts — each has its own quota cycle/))
      .toBeInTheDocument();
    expect(screen.getByText('claude-main')).toBeInTheDocument();
    expect(screen.getByText('claude-alt')).toBeInTheDocument();
  });
});
