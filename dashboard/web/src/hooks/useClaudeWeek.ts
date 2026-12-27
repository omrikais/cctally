import { useMemo, useSyncExternalStore } from 'react';
import { panelReadState, presentationForecastComposition } from '../lib/dashboardPresentation';
import { useAccountScope, useScopedSnapshot } from './useScopedSnapshot';
import type { DisplayedClaudeWeek } from '../lib/alertScope';
import {
  canShareForecast,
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

// Both the tile and its expansion resolve each provider against the bound
// view. Under All the Claude cycle and Codex subtree have independent keys.
export function useForecastView(view: DashboardSelection) {
  const env = useScopedSnapshot(view);
  const week = useClaudeWeek(view);
  const focused = week.focused ? week : null;
  const scope = useAccountScope(view, 'codex');
  return {
    env, focused, scope,
    composition: presentationForecastComposition(env, view, focused),
    reads: panelReadState(env, view, 'forecast', scope.accountKey, focused?.accountKey ?? null),
    canShare: canShareForecast(env, week),
  };
}
