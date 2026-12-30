// @vitest-environment jsdom
import { beforeEach, describe, expect, it, vi } from 'vitest';
import {
  ACCOUNT_STORAGE_PREFIX,
  ALL_ACCOUNTS,
  decoratedProvidersFor,
  focusSlotFor,
  loadAccountFocus,
  nextAccountFocus,
  providerIsDecorated,
  resolveAccountFocus,
  resolveViewAccountFocus,
  saveAccountFocus,
  seedAccountFocus,
  shortAccountLabel,
  sourceAccounts,
  sourceIsDecorated,
  storedFocusFor,
} from './accountFocus';
import { claudeWeekReason, selectClaudeAccountWeek, selectClaudeWeek } from './claudeWeek';
import {
  CLAUDE_ACCOUNT_ALT,
  CLAUDE_ACCOUNT_MAIN,
  makeClaudeCurrentWeeks,
  makeClaudeSourceEntry,
  makeClaudeWeek,
  makeDecoratedClaudeSourceData,
  makeHydratingEntry,
  makeSourceEnvelope,
  makeSourcesMap,
} from '../test-utils/sourceEnvelope';
import type {
  AccountCard,
  ClaudeAccountWeekEnvelope,
  CurrentWeekEnvelope,
  Envelope,
  SourceEntry,
} from '../types/envelope';

const A = 'a'.repeat(32);
const B = 'b'.repeat(32);

function card(over: Partial<AccountCard> & { accountKey: string }): AccountCard {
  return {
    accountKey: over.accountKey,
    label: over.label ?? over.accountKey.slice(0, 4),
    plan: over.plan ?? null,
    active: over.active ?? false,
    weeklyPercent: over.weeklyPercent ?? null,
    fiveHourPercent: over.fiveHourPercent ?? null,
    resetsAt: over.resetsAt ?? null,
    spendUsd: over.spendUsd ?? 0,
    inputTokens: 0,
    cachedInputTokens: 0,
    outputTokens: 0,
    reasoningOutputTokens: 0,
    totalTokens: 0,
    unattributed: over.unattributed,
  };
}

function envWith(accounts: AccountCard[] | null): Envelope {
  const codex = {
    availability: 'ok',
    freshness: 'fresh',
    warnings: [],
    data_version: 'v1',
    last_success_at: null,
    capabilities: {},
    data: accounts == null ? {} : { accounts },
  } as unknown as SourceEntry<unknown>;
  return { sources: { claude: null, codex, all: null } } as unknown as Envelope;
}

beforeEach(() => localStorage.clear());

describe('shortAccountLabel', () => {
  it('preserves short labels and both ends of long labels', () => {
    expect(shortAccountLabel('work')).toBe('work');
    expect(shortAccountLabel('client-acme-consulting-longname'))
      .toBe('client-acme-…longname');
  });
});

describe('accountFocus persistence (cctally:dashboard:account:<source>)', () => {
  it('defaults to All when absent, round-trips a stored key', () => {
    expect(loadAccountFocus('codex')).toBe(ALL_ACCOUNTS);
    saveAccountFocus('codex', A);
    expect(localStorage.getItem(`${ACCOUNT_STORAGE_PREFIX}codex`)).toBe(A);
    expect(loadAccountFocus('codex')).toBe(A);
  });

  it('seeds both persisted sources', () => {
    saveAccountFocus('claude', B);
    const seed = seedAccountFocus();
    expect(seed.provider.claude).toBe(B);
    expect(seed.provider.codex).toBe(ALL_ACCOUNTS);
  });
});

// #556 S5 §5.1/§5.2 — the two slots and their isolation.
describe('#556 S5 — the All focus slot', () => {
  it('an All focus does not write the provider slot', () => {
    saveAccountFocus('codex', A, 'all');
    expect(localStorage.getItem(`${ACCOUNT_STORAGE_PREFIX}all:codex`)).toBe(A);
    expect(localStorage.getItem(`${ACCOUNT_STORAGE_PREFIX}codex`)).toBeNull();
    const seed = seedAccountFocus();
    expect(seed.all.codex).toBe(A);
    expect(seed.provider.codex).toBe(ALL_ACCOUNTS);
  });

  it('a provider focus does not write the All slot', () => {
    saveAccountFocus('codex', B, 'provider');
    expect(localStorage.getItem(`${ACCOUNT_STORAGE_PREFIX}all:codex`)).toBeNull();
    const seed = seedAccountFocus();
    expect(seed.provider.codex).toBe(B);
    expect(seed.all.codex).toBe(ALL_ACCOUNTS);
  });

  it('focusSlotFor maps the view, not the provider', () => {
    expect(focusSlotFor('all')).toBe('all');
    expect(focusSlotFor('codex')).toBe('provider');
    expect(focusSlotFor('claude')).toBe('provider');
  });

  it('storedFocusFor reads the view slot and never a provider the view is not showing', () => {
    const focus = {
      provider: { claude: ALL_ACCOUNTS, codex: A },
      all: { claude: B, codex: B },
    };
    expect(storedFocusFor(focus, 'codex', 'codex')).toBe(A);
    expect(storedFocusFor(focus, 'all', 'codex')).toBe(B);
    // The Claude tab must not read the Codex slot at all.
    expect(storedFocusFor(focus, 'claude', 'codex')).toBe(ALL_ACCOUNTS);
  });
});

describe('#556 S5 — resolveViewAccountFocus (the one shared resolver)', () => {
  const env = envWith([card({ accountKey: A }), card({ accountKey: B })]);
  const focus = {
    provider: { claude: ALL_ACCOUNTS, codex: A },
    all: { claude: ALL_ACCOUNTS, codex: B },
  };

  it('selects the slot from the view and reconciles against the provider', () => {
    expect(resolveViewAccountFocus(env, 'codex', 'codex', focus)).toBe(A);
    expect(resolveViewAccountFocus(env, 'all', 'codex', focus)).toBe(B);
  });

  it('returns null for a provider the view does not show', () => {
    expect(resolveViewAccountFocus(env, 'claude', 'codex', focus)).toBeNull();
  });

  it('a vanished account resolves to All accounts without mutating storage', () => {
    const vanished = {
      provider: { claude: ALL_ACCOUNTS, codex: 'c'.repeat(32) },
      all: { claude: ALL_ACCOUNTS, codex: 'c'.repeat(32) },
    };
    const spy = vi.spyOn(Storage.prototype, 'setItem');
    expect(resolveViewAccountFocus(env, 'codex', 'codex', vanished)).toBeNull();
    expect(resolveViewAccountFocus(env, 'all', 'codex', vanished)).toBeNull();
    expect(spy).not.toHaveBeenCalled();
    spy.mockRestore();
  });
});

describe('#556 S5 — per-provider decoration under All', () => {
  it('names every decorated provider for All, and only the tab provider otherwise', () => {
    const env = envWith([card({ accountKey: A }), card({ accountKey: B })]);
    expect(providerIsDecorated(env, 'codex')).toBe(true);
    expect(providerIsDecorated(env, 'claude')).toBe(false);
    // `sourceIsDecorated` keeps its older, view-shaped answer for `all`.
    expect(sourceIsDecorated(env, 'all')).toBe(false);
    expect(decoratedProvidersFor(env, 'all')).toEqual(['codex']);
    expect(decoratedProvidersFor(env, 'codex')).toEqual(['codex']);
    expect(decoratedProvidersFor(env, 'claude')).toEqual([]);
    expect(decoratedProvidersFor(envWith(null), 'all')).toEqual([]);
  });
});

describe('sourceAccounts / sourceIsDecorated', () => {
  it('reads the accounts array off a decorated entry, null otherwise', () => {
    const env = envWith([card({ accountKey: A }), card({ accountKey: B })]);
    expect(sourceAccounts(env.sources!.codex)!.length).toBe(2);
    expect(sourceIsDecorated(env, 'codex')).toBe(true);
    // Undecorated: no accounts array → null / not decorated.
    expect(sourceIsDecorated(envWith(null), 'codex')).toBe(false);
    // Source `all` never has a selector.
    expect(sourceIsDecorated(env, 'all')).toBe(false);
  });
});

describe('resolveAccountFocus (stored-valid-else-All reconciliation)', () => {
  it('null for All / undecorated; the key when present; All when vanished', () => {
    const env = envWith([card({ accountKey: A }), card({ accountKey: B })]);
    expect(resolveAccountFocus(env, 'codex', ALL_ACCOUNTS)).toBeNull();
    expect(resolveAccountFocus(env, 'codex', A)).toBe(A);
    // A stored key not in the current envelope resets to All (no mutation).
    expect(resolveAccountFocus(env, 'codex', 'c'.repeat(32))).toBeNull();
    // Undecorated source always resolves to All.
    expect(resolveAccountFocus(envWith(null), 'codex', A)).toBeNull();
  });
});

describe('nextAccountFocus cycle order (All → a → b → All)', () => {
  it('cycles through the accounts and wraps back to All', () => {
    const accounts = [card({ accountKey: A }), card({ accountKey: B })];
    expect(nextAccountFocus(accounts, null)).toBe(A);
    expect(nextAccountFocus(accounts, A)).toBe(B);
    expect(nextAccountFocus(accounts, B)).toBe(ALL_ACCOUNTS);
    // No accounts → always All (a no-op cycle).
    expect(nextAccountFocus(null, A)).toBe(ALL_ACCOUNTS);
  });
});

// #960 §5.1. Each row names the failure it detects: a focused account shown
// another account's cycle (the owner's card below is always at 77%), or a
// stored focus dropped by a frame that says nothing about the account.
describe('selectClaudeWeek', () => {
  const FOCUS = {
    provider: { claude: CLAUDE_ACCOUNT_ALT, codex: ALL_ACCOUNTS },
    all: { claude: CLAUDE_ACCOUNT_MAIN, codex: ALL_ACCOUNTS },
  };
  const NO_FOCUS = {
    provider: { claude: ALL_ACCOUNTS, codex: ALL_ACCOUNTS },
    all: { claude: ALL_ACCOUNTS, codex: ALL_ACCOUNTS },
  };
  const owner = (decorated: boolean): CurrentWeekEnvelope => {
    const child = makeClaudeWeek({
      account_key: CLAUDE_ACCOUNT_MAIN, account_label: 'claude-main', used_pct: 77,
    }).current_week!;
    if (!decorated) {
      delete child.account_key;
      delete child.account_label;
    }
    return child;
  };
  function decorated(over: Record<string, unknown> = {}): Envelope {
    const claude = makeClaudeSourceEntry({ data: makeDecoratedClaudeSourceData() });
    return {
      header: { used_pct: 77, week_label: 'owner week' },
      current_week: owner(true),
      claude_current_weeks: makeClaudeCurrentWeeks(),
      ...makeSourceEnvelope({ sources: makeSourcesMap({ claude }) }),
      ...over,
    } as unknown as Envelope;
  }
  const single = (over: Record<string, unknown> = {}): Envelope => ({
    header: { used_pct: 77, week_label: 'owner week' },
    current_week: owner(false),
    ...makeSourceEnvelope(),
    ...over,
  } as unknown as Envelope);

  it('reads the owner card when nothing is focused', () => {
    const sel = selectClaudeWeek(decorated(), 'claude', NO_FOCUS);
    expect(sel).toMatchObject({ focused: false, weekLabel: 'owner week' });
    expect(sel.currentWeek?.used_pct).toBe(77);
  });

  it('reads each view from its own focus slot', () => {
    const env = decorated();
    expect(selectClaudeWeek(env, 'claude', FOCUS)).toMatchObject({
      focused: true, accountKey: CLAUDE_ACCOUNT_ALT, accountLabel: 'claude-alt',
      state: 'available', weekLabel: 'Apr 21–Apr 28', currentWeek: { used_pct: 23 },
    });
    expect(selectClaudeWeek(env, 'all', FOCUS)).toMatchObject({
      focused: true, accountKey: CLAUDE_ACCOUNT_MAIN, currentWeek: { used_pct: 51 },
    });
    expect(selectClaudeWeek(env, 'codex', FOCUS).focused).toBe(false);
  });

  it('drops a focus the roster no longer lists', () => {
    const gone = { ...FOCUS, provider: { ...FOCUS.provider, claude: 'f'.repeat(32) } };
    expect(selectClaudeWeek(decorated(), 'claude', gone).focused).toBe(false);
  });

  it.each<[string, () => Envelope]>([
    ['a proven single-account frame', () => single()],
    ['a server without sources', () => ({ header: {}, current_week: null } as unknown as Envelope)],
  ])('drops the focus on %s', (_name, env) => {
    expect(selectClaudeWeek(env(), 'claude', FOCUS).focused).toBe(false);
  });

  it.each<[string, () => Envelope | null]>([
    ['no frame at all', () => null],
    ['a hydrating frame', () => single({ hydrating: true })],
    ['an unavailable Claude source', () => single(makeSourceEnvelope({
      sources: makeSourcesMap({ claude: makeHydratingEntry() as never }),
    }) as unknown as Record<string, unknown>)],
    ['a null card', () => single({ current_week: null })],
    ['a decorated card without a roster', () => single({ current_week: owner(true) })],
  ])('keeps the focus as missing on %s', (_name, env) => {
    expect(selectClaudeWeek(env(), 'claude', FOCUS)).toMatchObject({
      focused: true, accountKey: CLAUDE_ACCOUNT_ALT, state: 'missing', currentWeek: null,
    });
  });

  it('answers from the map when only the roster is absent', () => {
    expect(selectClaudeWeek(
      single({ claude_current_weeks: makeClaudeCurrentWeeks() }), 'claude', FOCUS,
    )).toMatchObject({ focused: true, state: 'available', currentWeek: { used_pct: 23 } });
  });

  const past = [{ key: '2026-04-14', is_current: false }];
  it.each<[string, Partial<ClaudeAccountWeekEnvelope> | null, string]>([
    ['no current reading', { state: 'no_current_reading', current_week: null, week_index: past as never }, 'no_current_reading'],
    ['a failed build', { state: 'build_failed', current_week: null }, 'failed'],
    ['the unattributed bucket', { state: 'unattributed', current_week: null }, 'unattributed'],
    ['a state this client does not know', { state: 'paused' as never }, 'missing'],
    ['an available entry without a card', { current_week: null }, 'missing'],
    ['a card that names another account', { current_week: owner(true) }, 'missing'],
    ['an absent entry', null, 'missing'],
  ])('maps %s and never carries a card for it', (_name, over, state) => {
    const weeks = makeClaudeCurrentWeeks();
    if (over == null) delete weeks[CLAUDE_ACCOUNT_ALT];
    else weeks[CLAUDE_ACCOUNT_ALT] = { ...weeks[CLAUDE_ACCOUNT_ALT], ...over };
    const sel = selectClaudeWeek(decorated({ claude_current_weeks: weeks }), 'claude', FOCUS);
    expect(sel).toMatchObject({
      focused: true, state, currentWeek: null, accountLabel: 'claude-alt',
      pastIndex: state === 'no_current_reading' ? past : [],
    });
  });

  it('states why a focused account has no cycle to show', () => {
    const reason = (over: Partial<ClaudeAccountWeekEnvelope>): string | null =>
      claudeWeekReason(selectClaudeAccountWeek({
        claude_current_weeks: {
          x: { state: 'available', account_label: 'work', week_label: null, current_week: null, ...over },
        },
      } as unknown as Envelope, 'x'));
    expect(reason({ state: 'no_current_reading' })).toBe('No current reading for work.');
    expect(reason({ state: 'no_current_reading', week_index: past as never }))
      .toBe('No current reading for work. Past cycles are still available.');
    expect(reason({ state: 'build_failed' })).toBe("Couldn't load work's current cycle.");
    expect(reason({ state: 'unattributed' })).toBe('Unattributed usage has no quota cycle.');
    expect(reason({})).toBe("work's current cycle isn't available yet.");
    expect(claudeWeekReason(selectClaudeAccountWeek(null, 'x')))
      .toBe("the selected account's current cycle isn't available yet.");
    expect(claudeWeekReason(selectClaudeWeek(decorated(), 'claude', FOCUS))).toBeNull();
  });
});
