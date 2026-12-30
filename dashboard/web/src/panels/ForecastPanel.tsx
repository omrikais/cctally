import { useSyncExternalStore } from 'react';
import { useForecastView } from '../hooks/useClaudeWeek';
import type { FocusedClaudeWeek } from '../store/claudeWeek';
import { sourceAccounts } from '../store/accountFocus';
import { PanelGrip } from '../components/PanelGrip';
import { PanelSkeleton } from '../components/PanelSkeleton';
import { PanelReadFailure } from '../components/PanelReadFailure';
import { ShareIcon } from '../components/ShareIcon';
import { ExpandButton } from '../components/ExpandButton';
import { resolveVerdict } from '../lib/verdict';
import { cardRegionClick } from '../lib/cardRegion';
import { fmt } from '../lib/fmt';
import { dispatch, getState, subscribeStore } from '../store/store';
import { openShareModal } from '../store/shareSlice';
import {
  presentationForecast,
  type ProviderPresentationSection,
  type ForecastPresentation,
  type ProviderReadState,
} from '../lib/dashboardPresentation';
import { SourceChip } from './sourcePanel';
import { BudgetComposition } from '../components/BudgetBlock';
import { basisShort, causeShort } from '../lib/quotaCopy';
import { AntigravityBudget } from '../components/AntigravityBudget';
import { AntigravityPanel, AntigravitySection } from '../components/AntigravityPanel';
import { QuotaForecasts } from '../components/AntigravityQuota';
import { useScopedSnapshot } from '../hooks/useScopedSnapshot';
import { envelopeNow } from '../lib/alertScope';
import { allProviders } from '../lib/allComposition';
import { unreadCopy } from '../lib/antigravity';
import type { Envelope } from '../types/envelope';

/**
 * The one line the panel adds: which measurement produced the projection, or
 * the short-register cause when it was withheld.
 *
 * Returns null when the server published no quota object at all, which is
 * every server predating this session — so the panel keeps exactly the shape
 * it had rather than growing an empty row. The object is Claude's: a Codex
 * view must not call this.
 */
export function forecastBasisLine(
  env: Pick<Envelope, 'forecast'> | null,
): { label: string; value: string } | null {
  const quota = env?.forecast?.quota ?? null;
  if (quota == null || quota.basis == null) return null;
  if (quota.basis === 'withheld') {
    return {
      label: 'Basis',
      value: causeShort(quota.code_presentation, quota.code) || 'withheld',
    };
  }
  return {
    label: 'Basis',
    value: basisShort(quota.basis_presentation, quota.basis),
  };
}

// #416 QA P0 — the shared blank. A forecast is a claim about ONE quota
// allowance, and a decorated Codex provider has several; no summary statistic
// over them is the quantity this slot holds (D6). The pointer reuses the hero's
// `hero-per-account-value` italic-caption vocabulary so the blanked slots on
// the hero and the panel read as one deliberate treatment rather than two
// unrelated absences.
export function ForecastPerAccountValue(): JSX.Element {
  return (
    <span
      className="hero-per-account-value"
      data-testid="forecast-per-account"
      title="Each Codex account has its own quota cycle — independent forecasts are never blended."
    >
      per account
    </span>
  );
}

// #1179 — the line under the projection. A failed read replaces the "is
// unavailable" copy, which the absent forecast keeps, and joins the reason of a
// projection that is still on screen.
function ForecastReason({
  section,
  read,
}: {
  section: ProviderPresentationSection<ForecastPresentation> | null;
  read: ProviderReadState | undefined;
}) {
  const shown = section?.value != null;
  if (!shown && read?.status === 'loading') return <PanelSkeleton lines={1} />;
  return (
    <>
      {read?.status === 'failed' && (
        <PanelReadFailure
          source={read.source}
          noun="forecast"
          retrying={read.retrying}
          hasRows={shown}
          className="provider-section-reason"
        />
      )}
      {section?.reason && (shown || read?.status !== 'failed') && (
        <div className="provider-section-reason">{section.reason}</div>
      )}
    </>
  );
}

function ForecastProviderSummary({
  section,
  read,
  perAccount,
  focused,
  env,
}: {
  read: ProviderReadState | undefined;
  section: ProviderPresentationSection<ForecastPresentation>;
  perAccount: boolean;
  focused: FocusedClaudeWeek | null;
  env: Envelope | null;
}) {
  // #556 S4 — a section with no forecast used to collapse to a bare reason
  // line beneath a literal `unavailable` status chip, where that provider's
  // own tab renders a labelled dash structure. The substitute is derived from
  // the canonical presenter rather than assembled here, so the labels and the
  // dashes come from one place; `presentationForecastComposition` calls the
  // same function over the same envelope.
  const substituted = section.value == null;
  const value = section.value ?? presentationForecast(env, section.source === 'codex' ? 'codex' : 'claude', focused);
  const basis = forecastBasisLine(focused);
  const verdict = perAccount || substituted ? null : resolveVerdict(value.verdict);
  const verdictClass = verdict?.cls ?? 'good';
  const foot = perAccount
    // Under decoration `presentationForecast` still derives Confidence from
    // the FIRST eligible weekly history — one arbitrarily chosen account — so
    // publishing it as the provider's would reconcile against no account card
    // and no tab. The canonical per-account panel already filters it out; this
    // is that same rule.
    ? value.foot.filter((line) => line.label !== 'Confidence')
    : value.foot;
  return (
    <div
      className="source-provider-section provider-summary-card forecast-provider-summary"
      data-provider-section={section.source}
      // #556 S4 F8 — a plain `<div>` takes no accessible name, so the region
      // role is what makes the heading below name a landmark.
      role="region"
      aria-labelledby={`forecast-panel-${section.source}-heading`}
    >
      <div className="source-provider-head">
        <h3 className="sr-only" id={`forecast-panel-${section.source}-heading`}>
          {section.label} forecast
        </h3>
        <SourceChip source={section.source} />
        {/* docs/dashboard-gotchas.md:730 — the status chip describes
            `section.value`, so a surface rendering a substitute renders no
            chip. The reason below is a different claim and survives. */}
        {section.status !== 'available' && !perAccount && !substituted && (
          <span className="provider-section-status">{section.status}</span>
        )}
      </div>
      <div className="provider-summary-kpis">
        <div>
          <span className="provider-summary-label">{value.primaryLabel}</span>
          <strong className={`provider-summary-value is-${verdictClass}`}>
            {perAccount
              ? <ForecastPerAccountValue />
              : !focused && verdictClass === 'over' && value.projected != null
                ? '≥100%'
                : fmt.pct1(value.projected)}
          </strong>
        </div>
        <div>
          <span className="provider-summary-label">
            {perAccount ? 'Current quota' : value.recentLabel}
          </span>
          <strong className="provider-summary-value">
            {perAccount ? <ForecastPerAccountValue /> : fmt.pct1(value.recent)}
          </strong>
        </div>
      </div>
      {value.projectionNote && <div className="provider-section-reason">{value.projectionNote}</div>}
      {verdict && (
        <span className={`fc-verdict-chip is-${verdictClass}`}>
          <span className="fc-verdict-glyph" aria-hidden="true">{verdict.glyph}</span>
          {' '}{verdict.label}
        </span>
      )}
      {focused?.forecast?.quota?.rate_change?.active && (
        <span className="fc-rate-chip">Δ rate</span>
      )}
      {!perAccount && <ForecastReason section={section} read={read} />}
      {/* #556 S4 — the panel dropped every foot line although the composition
          already handed it one, so both providers lost their footers. Same
          markup as the single-provider card's footer below. (S4's footers are
          described here in general terms because S5 moved `Budget pace` out of
          this footer into the budget block; naming it would describe a line
          that is no longer here.) */}
      {foot.length > 0 && (
        <div className="fc-budget-foot">
          {(basis ? [...foot, basis] : foot).map((line) => (
            <div className="fc-foot-line" key={line.label}>
              <span className="fc-foot-k">{line.label}</span>
              <span className="fc-foot-v">{line.value}</span>
            </div>
          ))}
          {value.budgetNote && <div className="provider-section-reason">{value.budgetNote}</div>}
        </div>
      )}
    </div>
  );
}

// ForecastPanel (#248 §4) — a calm-when-healthy uniform TILE. The projected %
// at reset is the dominant number; the verdict chip's glyph comes straight from
// `resolveVerdict(...).glyph` (✓ / ⚠ / ⛔) — this is the panel side of C2,
// replacing the old `#fc-banner` that hardcoded `icons.svg#warn-triangle`.
// Escalation: `ok` stays calm (neutral tile, outlined green chip, no accent
// edge); `cap` (WARN) draws a 4px amber accent edge + a filled amber chip +
// amber number tint; `capped` (OVER) is red. The recent-24h projection + the
// two per-day budgets render muted at the foot; the full breakdown lives in the
// (out-of-scope) Forecast modal the tile opens.
// #294 S5 / #324 Task A — source-aware wrapper. Single-provider selections
// keep the canonical tile, while All composes independent Claude and Codex
// summaries inside one shell. The adapter keeps the legacy top-level Claude
// forecast from leaking into the Codex section.
export function ForecastPanel() {
  const source = useSyncExternalStore(subscribeStore, () => getState().activeSource);
  return source === 'antigravity' ? <AntigravityForecastPanel /> : <ProviderForecastPanel />;
}

function AntigravityForecastPanel() {
  const env = useScopedSnapshot('antigravity');
  return (
    <AntigravityPanel kind="forecast" title="Forecast" icon="crystal-ball" accent="accent-purple" share>
      <AntigravityForecast env={env} />
      <AntigravityBudget env={env} />
    </AntigravityPanel>
  );
}

function AntigravityForecast({ env }: { env: Envelope | null }) {
  const quota = env?.sources?.antigravity?.data?.quota;
  return quota == null
    ? <div className="panel-empty">{unreadCopy(env?.sources?.antigravity)}</div>
    : <QuotaForecasts quota={quota} nowMs={envelopeNow(env).getTime()} />;
}

function ProviderForecastPanel() {
  const activeSource = useSyncExternalStore(subscribeStore, () => getState().activeSource);
  const { env, scope, focused, composition, reads, canShare } = useForecastView(activeSource);
  const share = canShare && (
    <ShareIcon
      panel="forecast"
      placement="panel"
      triggerId="forecast-panel"
      onClick={() => dispatch(openShareModal('forecast', 'forecast-panel'))}
    />
  );
  // #416 QA P0. On the Codex tab the gate is the scope chokepoint's own answer
  // (decorated AND unfocused), the same predicate the hero uses. On the
  // combined tab there is no Codex chip to focus, so the gate is simply whether
  // the provider ships `accounts[]` — matching `SharedHero`'s `all` branch.
  // #556 S5 §5.8 — a Codex focus under All un-blanks the forecast, exactly as
  // it does on the Codex tab: the scoped envelope has already replaced the
  // Codex subtree with that account's child, so the tile is a claim about ONE
  // allowance again and the D6 blank no longer applies.
  const codexPerAccount = activeSource === 'all'
    ? sourceAccounts(env?.sources?.codex ?? null) != null && scope.accountKey == null
    : scope.scopesSupported && scope.accountKey == null;
  if (activeSource === 'all') {
    const antigravity = allProviders(env).includes('antigravity');
    return (
      <section
        className="panel accent-purple fc-tile"
        id="panel-forecast"
        role="region"
        aria-label={`Forecast panel · ${antigravity ? 'Claude, Codex and Antigravity' : 'Claude and Codex'}`}
        data-panel-kind="forecast"
        data-source="all"
        onClick={cardRegionClick(() => dispatch({ type: 'OPEN_MODAL', kind: 'forecast' }))}
      >
        <div className="panel-header">
          <svg className="icon" aria-hidden="true">
            <use href="/static/icons.svg#crystal-ball" />
          </svg>
          <h2>Forecast <span className="sub">by provider</span></h2>
          <div className="panel-header-actions">
            {share}
            <ExpandButton
              label="Forecast"
              onOpen={() => dispatch({ type: 'OPEN_MODAL', kind: 'forecast' })}
            />
            <PanelGrip />
          </div>
        </div>
        {/* #556 S5 §4.2 — the two forecast provider sections first, then the
            two budget sections, in ONE grid. At desktop widths that puts the
            budget cards adjacent on their own row; at `max-width: 640px` the
            shipped `.provider-composition--panel` rule collapses to one
            column, so the mobile shape is ordered stacked cards with Claude
            first. That existing rule is reused rather than fought. */}
        <div className="panel-body source-all-sections provider-composition provider-composition--panel">
          {composition.sections.map((section) => (
            <ForecastProviderSummary
              key={section.source}
              section={section}
              read={reads.find((read) => read.source === section.source)}
              env={env}
              focused={section.source === 'claude' ? focused : null}
              perAccount={section.source === 'codex' && codexPerAccount}
            />
          ))}
          <BudgetComposition env={env} selection="all" surface="panel" />
          {antigravity && (
            <>
              <AntigravitySection id="forecast-panel" title="forecast"><AntigravityForecast env={env} /></AntigravitySection>
              <AntigravityBudget env={env} />
            </>
          )}
        </div>
      </section>
    );
  }
  if (activeSource === 'antigravity') return null;
  const fc = presentationForecast(env, activeSource, focused);
  // #620 S1 D4 (F9) — the provider section for THIS tab. `compositionSources`
  // returns exactly one source for a single-provider selection, so this is the
  // same section object the All tab renders for that provider, folded by the
  // same `providerSection` over the same source entry. The panel already
  // computed the composition above and then used it only under All, so a stale
  // or capability-limited provider disclosed nothing on its own tab while the
  // All tab stated it — the two surfaces disagreeing about one source.
  //
  // The gating below is copied from `ForecastProviderSummary` rather than
  // reinvented, so A14's field-for-field comparison holds: a section with no
  // value renders a SUBSTITUTE derived from the canonical presenter, and the
  // status chip describes `section.value`, so a substituted surface renders no
  // chip while its reason survives.
  const section = composition.sections[0] ?? null;
  const sectionSubstituted = section == null || section.value == null;
  // #416 QA P0 — under "All accounts" the tile blanks: the verdict, the accent
  // edge and the escalation tint all describe ONE account's allowance, and this
  // tile sat ~40px under a hero that already reads `Forecast @ reset —
  // per account`, contradicting it in a single glance. The expansion carries
  // the per-account disclosure.
  const perAccount = activeSource === 'codex' && codexPerAccount;
  const v = perAccount ? null : resolveVerdict(fc.verdict);
  // `v.cls` is 'good' | 'warn' | 'over'. The accent edge escalates on any
  // non-OK verdict (cap/capped both set `warn: true`).
  const esc = v?.cls ?? 'good';
  const hasEdge = !!v?.warn;
  // A quota cannot report more than 100%, so capped forecasts deliberately
  // retain the backend's physical cap.  Mark it as a lower bound instead of
  // presenting 100% as a suspiciously exact repeated estimate.
  // A focused, calibrated estimate can exceed the physical meter. Its
  // verdict still states the cap, independently of this selected estimate.
  const projectedLabel = !focused && esc === 'over' && fc.projected != null
    ? '≥100%'
    : fmt.pct1(fc.projected);
  // #661 S2 sections 9, 10 and 6.6. Both are null on every server predating
  // this session, so the panel keeps its committed shape there rather than
  // growing an empty row and an empty chip. `env.forecast` is Claude's on every
  // source, so the Codex panel must not read it (#1222).
  const claude = activeSource === 'claude' ? focused ?? env : null;
  const claudeQuota = claude?.forecast?.quota;
  const basisLine = forecastBasisLine(claude);
  const rateChange = claudeQuota?.rate_change ?? null;
  const rateChangeActive = rateChange?.active === true;
  return (
    <section
      className={`panel accent-purple fc-tile fc-esc-${esc}${hasEdge ? ' fc-accent-edge' : ''}`}
      id="panel-forecast"
      role="region"
      aria-label="Forecast panel"
      data-panel-kind="forecast"
      data-source={activeSource}
      onClick={cardRegionClick(() => dispatch({ type: 'OPEN_MODAL', kind: 'forecast' }))}
    >
      <div className="panel-header">
        <svg className="icon" aria-hidden="true">
          <use href="/static/icons.svg#crystal-ball" />
        </svg>
        <h2>Forecast</h2>
        <div className="panel-header-actions">
          {share}
          <ExpandButton
            label="Forecast"
            onOpen={() => dispatch({ type: 'OPEN_MODAL', kind: 'forecast' })}
          />
          <PanelGrip />
        </div>
      </div>
      <div className="panel-body fc-body">
        <div className="fc-hero">
          <div className="fc-eyebrow">{fc.primaryLabel}</div>
          <div className={`fc-num is-${esc}${perAccount ? ' is-blank' : ''}`}>
            {perAccount ? <ForecastPerAccountValue /> : projectedLabel}
          </div>
          {/* One wrapping row for every chip the hero carries, so the verdict,
              the source status and the rate-change marker read as one line
              rather than as a stack of unrelated badges. `.fc-hero` is a
              column flex, so before this wrapper each chip took a row of its
              own and the pinned region grew by one row per chip — which the
              panel can least afford in the degraded state, where all three
              are present. */}
          {(v
            || (section != null && section.status !== 'available' && !perAccount && !sectionSubstituted)
            || rateChangeActive) && (
            <div className="fc-chiprow">
              {v && (
                <span className={`fc-verdict-chip is-${esc}`}>
                  <span className="fc-verdict-glyph" aria-hidden="true">{v.glyph}</span>
                  {' '}
                  {v.label}
                </span>
              )}
              {section != null && section.status !== 'available' && !perAccount && !sectionSubstituted && (
                <span className="provider-section-status">{section.status}</span>
              )}
              {/* Section 6.6's DERIVED marker: the active open regime has a
                  confirmed predecessor. It shows for the whole of that
                  successor regime and clears on its own when the regime
                  closes, so it needs no durable state. */}
              {rateChangeActive && (
                <span
                  className={`fc-rate-chip severity-${rateChange?.severity ?? 'warn'}`}
                  data-testid="fc-rate-change-chip"
                  title="The provider changed how much work one meter point buys. Open this panel for the detail."
                >
                  Δ rate
                </span>
              )}
            </div>
          )}
        </div>
        {!perAccount && <ForecastReason section={section} read={reads[0]} />}
        {/* #264 S1 (VOID-1) — pace bar: projection toward the 100% cap, sized
            to week_avg_projection_pct (clamped 0..100) and verdict-tinted, so
            the short-row tile fills its matched height instead of leaving a
            void. Decorative (role="presentation") — the number + verdict chip
            above already carry the value + status for AT. */}
        <div className={`fc-pace is-${esc}`} role="presentation">
          <div
            className="fc-pace-fill"
            style={{ width: `${perAccount ? 0 : Math.min(100, Math.max(0, fc.projected ?? 0))}%` }}
          />
        </div>
        {/* #661 S2 section 10.2, defect 1. The hero, the reason sentence and
            the pace bar stay pinned; everything below them scrolls inside
            this bounded region, so the panel body's own `scrollHeight`
            equals its `clientHeight` instead of overflowing the shared
            368px row by 35px whenever the source publishes a degradation. */}
        <div className="fc-scroll">
        <div className="fc-budget-foot">
          <div className="fc-foot-line">
            <span className="fc-foot-k">{perAccount ? 'Current quota' : fc.recentLabel}</span>
            <span className="fc-foot-v">
              {perAccount ? <ForecastPerAccountValue /> : fmt.pct1(fc.recent)}
            </span>
          </div>
          {fc.projectionNote && <div className="provider-section-reason">{fc.projectionNote}</div>}
          {/* `Confidence` describes one account's sample history, so it blanks
              with the projection it qualifies. */}
          {(perAccount ? fc.foot.filter((l) => l.label !== 'Confidence') : fc.foot).map((line) => (
            <div className="fc-foot-line" key={line.label}>
              <span className="fc-foot-k">{line.label}</span>
              <span className="fc-foot-v">{line.value}</span>
            </div>
          ))}
          {/* Section 9's wording, on this surface too: the panel is
              basis-aware rather than always model-backed, and it states which
              measurement produced the number above. */}
          {basisLine && !perAccount && (
            <div className="fc-foot-line" data-testid="fc-basis-line">
              <span className="fc-foot-k">{basisLine.label}</span>
              <span className="fc-foot-v">{basisLine.value}</span>
            </div>
          )}
          {fc.budgetNote && <div className="provider-section-reason">{fc.budgetNote}</div>}
        </div>
        {/* #556 S5 §1.3 / decision 4 — the same block ships on both provider
            tabs, not only under All: once the status is on the wire and the
            component exists, rendering it here is nearly free, and otherwise
            All would state more about a provider's budget than that provider's
            own tab does. */}
        <div className="fc-budget-block">
          <BudgetComposition env={env} selection={activeSource} surface="panel" />
        </div>
        </div>
      </div>
    </section>
  );
}
