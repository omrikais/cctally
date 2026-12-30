import { useSyncExternalStore } from 'react';
import { getState, subscribeStore } from '../store/store';
import { useSnapshot } from '../hooks/useSnapshot';
import { useAccountScope } from '../hooks/useScopedSnapshot';
import { useClaudeWeek } from '../hooks/useClaudeWeek';
import { resolveSourceView } from '../store/sourceView';
import {
  combinedPresentation, isOrdinaryPartial, isOrdinaryWarning, warningForSource,
} from '../lib/sourceGating';
import { hasFailedRead } from '../lib/dashboardPresentation';
import type { AllSourceData, SourceEntry } from '../types/envelope';

// #294 S5 — the active-source status chip (§6.8). Distinct from the global
// `SyncChip` (which keeps its sync/disconnect/error meaning untouched): this
// surfaces the ACTIVE source's freshness / last-success (or "no successful
// snapshot yet"), and a degraded source's warning per D2. Dashboard workspace
// only. Renders nothing while hydrating or for a pre-S4 (no-entry) view — there
// is no honest per-source status to show yet.

export function SourceStatusChip() {
  const active = useSyncExternalStore(subscribeStore, () => getState().activeSource);
  const view = useSyncExternalStore(subscribeStore, () => getState().view);
  const env = useSnapshot();
  const claudeWeek = useClaudeWeek(active);
  const codexAccount = useAccountScope(active, 'codex').accountKey;
  if (view !== 'dashboard') return null;

  const sview = resolveSourceView(env, active);
  const entry = sview.entry;
  if (sview.hydrating || entry == null) return null;

  const noSuccessYet = entry.last_success_at == null;
  const degraded = !isOrdinaryPartial(env, active)
    && (entry.availability === 'partial' || entry.availability === 'unavailable');
  // A fault outranks a note that some calls have no price (#1146).
  const warning = warningForSource(entry.warnings.filter((w) => !isOrdinaryWarning(w)))
    ?? warningForSource(entry.warnings);
  const stale = entry.freshness === 'stale';
  // #556 S1 §4.4 — on the All selection the combined figure's own state comes
  // from the one authoritative predicate, never from `entry.freshness` (a
  // source-wide axis) and never from warning order (All flattens both
  // providers' warnings with no provenance field).
  const withheld = active === 'all'
    ? combinedPresentation(entry as SourceEntry<AllSourceData>).unavailable
    : null;

  // #1179 — some panel of this source holds a list the server could not read.
  const partial = hasFailedRead(env, active, {
    claude: claudeWeek.focused ? claudeWeek.accountKey : null, codex: codexAccount,
  });

  let label: string;
  let detail: string;
  // The withheld reason sits BELOW `degraded && warning`, not above it. It
  // describes one figure; a source-wide warning describes the whole source, and
  // the chip has room for one label. Multi-account decoration withholds the
  // combined figure permanently while leaving All `partial/fresh`, so ranking
  // the withheld reason first pinned "Combined withheld" on every decorated
  // install and masked every other warning behind it for good — a degraded
  // `codex_metadata_incomplete` would have stopped surfacing as "Projects
  // partial". The withheld reason is still reachable in `detail`, which is what
  // the tooltip and the accessible name read, and the hero states it in full.
  if (noSuccessYet) label = 'no successful snapshot yet';
  else if (degraded && warning) label = conciseWarningLabel(warning.domain, warning.code);
  else if (withheld != null) label = 'Combined withheld';
  else if (degraded) label = 'degraded';
  else if (partial) label = 'partial';
  else label = stale ? 'stale' : 'fresh';
  // The detail explains the LABEL, so it follows the same precedence. Pinning
  // it to the withheld reason while the label named a warning would put two
  // different subjects in one chip.
  detail = (degraded && warning ? warning.message : null)
    ?? withheld?.message ?? warning?.message
    ?? (label === 'partial' ? 'Some panels could not be read.' : label);
  const compactLabel = compactStatusLabel(label);

  const cls =
    'source-status-chip' +
    (degraded || partial ? ' is-degraded' : '') +
    (stale && !degraded && !partial ? ' is-stale' : '');

  return (
    <span
      className={cls}
      data-testid="source-status-chip"
      data-source={active}
      title={detail}
      aria-label={`${active} source status: ${detail}`}
    >
      <span className="source-status-label source-status-label--full" aria-hidden="true">{label}</span>
      <span className="source-status-label source-status-label--compact" aria-hidden="true">{compactLabel}</span>
    </span>
  );
}

const WARNING_DOMAIN_LABELS: Record<string, string> = {
  hero: 'Hero unavailable',
  daily: 'Daily unavailable',
  weekly: 'Weekly unavailable',
  monthly: 'Monthly unavailable',
  sessions: 'Sessions unavailable',
  projects: 'Projects unavailable',
  accounting: 'Usage unavailable',
  quota: 'Quota unavailable',
  budget: 'Budget unavailable',
  forensics: 'Forensics unavailable',
  alerts: 'Alerts unavailable',
  // #819. Without this entry the withheld account scope rendered the same
  // 'Source degraded' as `source_build_failed`, whose domain is also unlisted —
  // so the one surface a reader sees could not tell "the account registry could
  // not be read, everything else is real" from "this source could not be built
  // at all". The distinguishing sentence reached only `title` and the
  // accessible name, and a `title` is not a touch disclosure.
  accounts: 'Accounts unavailable',
};

function conciseWarningLabel(domain: string | undefined, code?: string): string {
  if (domain === 'projects' && code === 'codex_metadata_incomplete') return 'Projects partial';
  if (code === 'antigravity_not_read') return 'Not read yet';
  if (code === 'antigravity_coverage_incomplete') return 'Usage partial';
  // #556 S1 §4.2 — the `combined_totals_stale` mapping is gone with the code
  // itself. The server can no longer emit it, and the combined figure's state
  // now reaches this chip through `combinedPresentation` above.
  return domain != null ? (WARNING_DOMAIN_LABELS[domain] ?? 'Source degraded') : 'Source degraded';
}

function compactStatusLabel(label: string): string {
  if (label === 'no successful snapshot yet') return 'No snapshot';
  if (label === 'Source degraded' || label === 'degraded') return 'Degraded';
  // #831 — source selection identifies the provider, not the warning domain.
  // Keep both the domain and state visible on touch screens; the phone chip
  // wraps the words when necessary. This retains #563's explicit state word.
  if (label === 'Projects partial' || label.endsWith(' unavailable')) return label;
  // The combined figure is the one subject already visible in the All hero.
  if (label === 'Combined withheld') return 'Withheld';
  return label;
}
