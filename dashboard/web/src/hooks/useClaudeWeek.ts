import { useMemo, useSyncExternalStore } from 'react';
import type { DisplayedClaudeWeek } from '../lib/alertScope';
import {
  displayedClaudeWeek,
  selectClaudeWeek,
  type ClaudeWeekSelection,
} from '../store/claudeWeek';
import { getState, subscribeStore } from '../store/store';
import type { DashboardSelection, Envelope } from '../types/envelope';

// #960 — the Claude cycle a view shows, resolved live against that view's own
// focus slot. Memoized because the selection is a fresh object on every call.
export function useClaudeWeek(view: DashboardSelection): ClaudeWeekSelection {
  const env = useSyncExternalStore(subscribeStore, () => getState().snapshot);
  const focus = useSyncExternalStore(subscribeStore, () => getState().accountFocus);
  return useMemo(() => selectClaudeWeek(env, view, focus), [env, view, focus]);
}

// The week an alert, budget or forecast link would open, for `alertNavigation`.
export function useDisplayedClaudeWeek(env: Envelope | null): DisplayedClaudeWeek {
  const focus = useSyncExternalStore(subscribeStore, () => getState().accountFocus);
  return useMemo(() => displayedClaudeWeek(env, focus), [env, focus]);
}
