// #1146 — the provider vocabulary: every list of providers, and every name,
// colour and period noun that belongs to one. Each table is a full `Record`, so
// a provider missing from it is a compile error. A `switch` over a provider ends
// in `assertNever` for the same reason: a two-way test (`=== 'codex' ? … : …`)
// silently answers for a third provider with another one's data.
//
// It imports nothing from the store or the wire types, so any module may use it.

export const PROVIDERS = ['claude', 'codex', 'antigravity'] as const;
export type SourceName = (typeof PROVIDERS)[number];
export type SourceSelection = SourceName | 'all';

/** The selector's segments and the `v` key's cycle, in order. */
export const SELECTIONS: readonly SourceSelection[] = [...PROVIDERS, 'all'];

export const PROVIDER_LABEL: Record<SourceName, string> = {
  claude: 'Claude',
  codex: 'Codex',
  antigravity: 'Antigravity',
};

export const SELECTION_LABEL: Record<SourceSelection, string> = {
  ...PROVIDER_LABEL,
  all: 'All',
};

/** The provider's identity colour, as a CSS value. Never a state colour. */
export const PROVIDER_ACCENT: Record<SourceName, string> = {
  claude: 'var(--accent-purple)',
  codex: 'var(--accent-codex)',
  antigravity: 'var(--accent-antigravity)',
};

/** The class that colours a `.source-chip`. */
export const PROVIDER_CHIP: Record<SourceName, string> = {
  claude: 'source-chip--claude',
  codex: 'source-chip--codex',
  antigravity: 'source-chip--antigravity',
};

/** What the provider's current accounting period is called in a sentence. */
export const PROVIDER_PERIOD: Record<SourceName, string> = {
  claude: 'subscription week',
  codex: 'quota cycle',
  antigravity: 'calendar week',
};

export function isSourceName(value: unknown): value is SourceName {
  return (PROVIDERS as readonly unknown[]).includes(value);
}

export function isSelection(value: unknown): value is SourceSelection {
  return value === 'all' || isSourceName(value);
}

/** The unreachable end of a `switch` over a closed union. */
export function assertNever(value: never): never {
  throw new Error(`Unhandled provider: ${String(value)}`);
}
