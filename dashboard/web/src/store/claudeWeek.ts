import { ALL_ACCOUNTS, sourceAccounts, storedFocusFor, type AccountFocusState } from './accountFocus';
import type { DisplayedClaudeWeek } from '../lib/alertScope';
import type {
  CurrentWeekEnvelope,
  DashboardSelection,
  Envelope,
  SourceEntry,
  WeekIndexEntry,
} from '../types/envelope';

// #960 — the ONE place that decides which Claude cycle a view shows.
//
// `env.current_week` and `header.used_pct` describe the account that reported
// last, whatever the viewer focused. Every surface that answers for a FOCUSED
// account (hero, modal, chips, card strip, mobile readout, alert gauges, alert
// links, share) therefore reads this selection instead, and a focused account
// whose cycle is not known is reported as such: another account's value is
// never substituted, and `currentWeek` is non-null exactly when the state is
// `available`. Zero is a value, never an absence.
//
// The React hook is `hooks/useClaudeWeek.ts`; this module stays free of store
// imports because the reducer itself reads it when it opens a share.

export type ClaudeWeekState =
  | 'available'
  | 'no_current_reading'
  | 'failed'
  | 'unattributed'
  | 'missing';

export type FocusedClaudeWeek = {
  focused: true;
  accountKey: string;
  accountLabel: string;
  state: ClaudeWeekState;
  currentWeek: CurrentWeekEnvelope | null;
  weekLabel: string | null;
  // Finished cycles that can still be opened. Filled only for
  // `no_current_reading`; an available card carries its own `week_index`.
  pastIndex: WeekIndexEntry[];
};

export type ClaudeWeekSelection =
  | { focused: false; currentWeek: CurrentWeekEnvelope | null; weekLabel: string | null }
  | FocusedClaudeWeek;

const UNNAMED_ACCOUNT = 'the selected account';

function claudeRoster(env: Envelope | null) {
  return sourceAccounts(
    (env?.sources?.claude ?? null) as SourceEntry<unknown> | null,
  );
}

// A store with at most one real account publishes neither a roster nor the map,
// but so does a frame that is still loading or whose Claude source failed. Only
// a card without an account key tells the two apart; a null card says nothing.
function provesUndecorated(env: Envelope | null): boolean {
  if (env == null) return false;
  // A server without `sources` predates account focus altogether.
  if (env.sources == null) return true;
  return env.hydrating !== true
    && env.sources.claude?.data != null
    && env.claude_current_weeks == null
    && env.current_week != null
    && env.current_week.account_key == null;
}

// One account's own current cycle, whoever is focused.
export function selectClaudeAccountWeek(
  env: Envelope | null, accountKey: string,
): FocusedClaudeWeek {
  const entry = env?.claude_current_weeks?.[accountKey];
  const base = {
    focused: true as const,
    accountKey,
    accountLabel: entry?.account_label
      || claudeRoster(env)?.find((card) => card.accountKey === accountKey)?.label
      || UNNAMED_ACCOUNT,
    currentWeek: null,
    weekLabel: null,
    pastIndex: [],
  };
  const card = entry?.current_week ?? null;
  switch (entry?.state) {
    case 'available':
      return card == null || (card.account_key != null && card.account_key !== accountKey)
        ? { ...base, state: 'missing' }
        : { ...base, state: 'available', currentWeek: card, weekLabel: entry.week_label };
    case 'no_current_reading':
      return { ...base, state: 'no_current_reading', pastIndex: entry.week_index ?? [] };
    case 'build_failed':
      return { ...base, state: 'failed' };
    case 'unattributed':
      return { ...base, state: 'unattributed' };
    default:
      // #1179 — a frame without the map read no account's cycle, so the week's
      // own outcome answers for each of them.
      return {
        ...base,
        state: env?.claude_current_weeks == null
          && env?.panel_read_failures?.claude?.legacy?.includes('current-week')
          ? 'failed' : 'missing',
      };
  }
}

export function selectClaudeWeek(
  env: Envelope | null,
  view: DashboardSelection,
  focus: AccountFocusState,
): ClaudeWeekSelection {
  const stored = storedFocusFor(focus, view, 'claude');
  const roster = claudeRoster(env);
  const focused = stored !== ALL_ACCOUNTS && stored !== '' && (roster != null
    ? roster.some((card) => card.accountKey === stored)
    // Lack of evidence never drops a stored focus: showing the owner's cycle
    // for a frame would print another account's figures under this one's name.
    : !provesUndecorated(env));
  return focused
    ? selectClaudeAccountWeek(env, stored)
    : {
      focused: false,
      currentWeek: env?.current_week ?? null,
      weekLabel: env?.header?.week_label ?? null,
    };
}

// The week a followed Claude link will show. Such a link always lands on the
// Claude tab, so it is that tab's slot that decides, whatever view offers it.
export function displayedClaudeWeek(
  env: Envelope | null, focus: AccountFocusState,
): DisplayedClaudeWeek {
  const sel = selectClaudeWeek(env, 'claude', focus);
  return {
    // Without several accounts an absent card is no evidence against the link,
    // and the modal it opens explains itself.
    available: sel.currentWeek != null || (!sel.focused && claudeRoster(env) == null),
    endAtUtc: sel.currentWeek?.reset_at_utc ?? null,
    accountKey: sel.focused ? sel.accountKey : sel.currentWeek?.account_key ?? null,
  };
}

// The sentence that explains a focused account without a current cycle, or
// null when there is nothing to explain.
export function claudeWeekReason(sel: ClaudeWeekSelection): string | null {
  if (!sel.focused) return null;
  switch (sel.state) {
    case 'available':
      return null;
    case 'no_current_reading':
      return `No current reading for ${sel.accountLabel}.${
        sel.pastIndex.length > 0 ? ' Past cycles are still available.' : ''
      }`;
    case 'failed':
      return `Couldn't load ${sel.accountLabel}'s current cycle.`;
    case 'unattributed':
      return 'Unattributed usage has no quota cycle.';
    case 'missing':
      return `${sel.accountLabel}'s current cycle isn't available yet.`;
  }
}

export const NO_CURRENT_READING_LABEL = 'no current reading';

// The same explanation where a countdown would otherwise stand (hero reset
// slot, mobile readout): the chip beside it already names the account.
export function claudeWeekShortReason(sel: ClaudeWeekSelection): string | null {
  return sel.focused && sel.state === 'no_current_reading'
    ? NO_CURRENT_READING_LABEL
    : claudeWeekReason(sel);
}
