// #463 S5 (F24b) — the single source of truth for provider IDENTITY colour.
// Identity means "this is Codex" / "this is Claude". It is NOT for state
// colours: the Codex budget bar is orange, Codex errors are red and Codex
// pending is amber, and none of those names a provider.
import type { SourceName } from './providers';

export type ProviderSource = SourceName;

const ACCENT_CLASS: Record<SourceName, string> = {
  claude: 'accent-provider-claude',
  codex: 'accent-provider-codex',
  antigravity: 'accent-provider-antigravity',
};

export function providerAccentClass(source: ProviderSource): string {
  return ACCENT_CLASS[source];
}
