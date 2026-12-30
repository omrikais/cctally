import { PROVIDERS, type SourceName } from './providers';
import type { AllComposition, AllSourceData, Envelope, SourceEntry } from '../types/envelope';

export type AllSourceEntry = SourceEntry<AllSourceData>;

// #1146 — the ONE reader of what the All view sums and lists.
//
// Once Antigravity takes part, the server publishes the three-provider answer
// under `composed` and leaves the older keys to tabs loaded before it existed;
// those keys then say "reload this page". Without it the older keys ARE the
// answer. A reader that skips this function shows that notice to a tab that has
// nothing to reload.
const NOTHING: AllComposition = Object.freeze({ combined: null, alerts: { rows: [] } });

export function allComposition(entry: AllSourceEntry | null | undefined): AllComposition {
  const data = entry?.data;
  return data?.composed ?? data ?? NOTHING;
}

/** The providers All shows. Antigravity is one of them once it takes part, and
 *  the server says so by publishing the three-provider composition. */
export function allProviders(env: Envelope | null | undefined): readonly SourceName[] {
  return env?.sources?.all?.data?.composed != null
    ? PROVIDERS : PROVIDERS.filter((source) => source !== 'antigravity');
}

/** The providers All shows without their spend, because it was never read. Only
 *  Antigravity can be: its quota arrives without it. */
export function unreadProviders(env: Envelope | null | undefined): readonly SourceName[] {
  return allProviders(env).filter((source) =>
    source === 'antigravity' && env?.sources?.antigravity?.data?.periods == null);
}

/** Whose data a list or a sum is made of, and whose is missing from it. */
export function compositionText(env: Envelope | null | undefined): { made: string; missing: string | null } {
  if (unreadProviders(env).length > 0) {
    return { made: 'Claude and Codex', missing: 'Antigravity not read' };
  }
  return { made: allProviders(env).length === 2 ? 'both providers' : '3 providers', missing: null };
}
