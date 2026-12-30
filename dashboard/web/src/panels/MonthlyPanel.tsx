import { useContext, useLayoutEffect, useRef, useState, useSyncExternalStore } from 'react';
import { scopeProviderFor, useAccountScope, useScopedSnapshot } from '../hooks/useScopedSnapshot';
import { PanelGrip } from '../components/PanelGrip';
import { PanelSkeleton } from '../components/PanelSkeleton';
import { PanelReadFailure, PanelReadFailures } from '../components/PanelReadFailure';
import { ShareIcon } from '../components/ShareIcon';
import { ExpandButton } from '../components/ExpandButton';
import { CostFigure, UnpricedModels } from '../components/AntigravityFigures';
import { ModelLegend } from '../components/ModelLegend';
import { fmt } from '../lib/fmt';
import { dispatch, getState, subscribeStore } from '../store/store';
import { openShareModal } from '../store/shareSlice';
import { keyOf } from '../modals/periodNav';
import { useReducedMotion } from '../hooks/useReducedMotion';
import { BoardModeContext } from '../lib/boardModeContext';
import { summarize } from '../lib/summaryWindow';
import { cardRegionClick } from '../lib/cardRegion';
import {
  compositionSources,
  failedSources,
  panelReadState,
  presentationPeriodRows,
  presentationProviders,
} from '../lib/dashboardPresentation';
import type { PeriodRow } from '../types/envelope';
import { emptyCopy } from '../lib/antigravity';
import { modelChipStyle } from '../lib/model';
import { PROVIDER_LABEL } from '../lib/providers';
import { unreadProviders } from '../lib/allComposition';
import { costIsPartial, knownCost, legCost, monthLabelSpan, providerLegs } from '../lib/periodFooter';

// #264 S2 / #265 — the Monthly summary TILE (restored from the S8 collapse).
// #293 S3 — below 900px (stack mode) the card previews the newest
// SUMMARY_WINDOW_CAP months and defers the rest to the full-table monthly modal
// via an explicit "+N more" footer button; at >=900 it renders ALL months and
// the bento card scrolls internally (the #264 S4 A1 inner scroll) so every
// month stays reachable. The footer always summarizes the WHOLE window ($total
// is the envelope scalar, never the visible slice). S1 card chrome: the header
// right-side leaves live in a `.panel-header-actions` cluster with a ⤢
// ExpandButton.

function Row({ r, isFirstMount, reduced }: { r: PeriodRow; isFirstMount: boolean; reduced: boolean }) {
  const animate = isFirstMount && !reduced;
  const deltaCls =
    r.delta_cost_pct == null ? 'flat' :
    r.delta_cost_pct > 0 ? 'up' : r.delta_cost_pct < 0 ? 'down' : 'flat';
  return (
    <div className="period">
      <div className="meta">
        <span className="label">
          {r.label}
          {r.is_current && <span className="pill-current">Now</span>}
        </span>
        <span className="right">
          <span className="cost"><CostFigure cost={r.cost_usd} antigravity={r.antigravity} /></span>
          <span className={`delta ${deltaCls}`}>{fmt.deltaPct(r.delta_cost_pct)}</span>
        </span>
      </div>
      <div className="model-stack" role="presentation">
        {r.models.map((m) => (
          <span
            key={m.model}
            className={m.chip}
            style={{ ...modelChipStyle(m.model), width: animate ? '0%' : `${m.cost_pct}%` }}
            title={`${m.display} ${fmt.usd2(m.cost_usd)} (${m.cost_pct.toFixed(0)}%)`}
          />
        ))}
      </div>
      <ModelLegend models={r.models} />
      <UnpricedModels row={r.antigravity} />
    </div>
  );
}

// #294 S5 — source-aware wrapper. Claude = calendar-month tile (unchanged);
// Codex = native calendar-month period table; All = provider sections.
export function MonthlyPanel() {
  const env = useScopedSnapshot();
  const activeSource = useSyncExternalStore(subscribeStore, () => getState().activeSource);
  const allRows = presentationPeriodRows(env, activeSource, 'monthly');
  const { accountKey } = useAccountScope(activeSource, scopeProviderFor(activeSource));
  const reads = panelReadState(env, activeSource, 'monthly', accountKey);
  const failed = failedSources(reads);
  const unread = activeSource === 'all' ? unreadProviders(env) : [];
  const mode = useContext(BoardModeContext);
  // #556 S2 §5.1 — Monthly is unmerged, so under All it renders one section
  // per provider, the treatment `WeeklyPanel` already implements. Kept LOCAL
  // rather than extracted: the two panels' rows, columns and footers differ,
  // and Monthly has no `used_pct` / `$/1%` axis at all.
  const providerGroups = activeSource === 'all'
    ? compositionSources(env, 'all').map((source) => {
        const rows = allRows.filter((row) => row.source === source);
        return {
          source, rows, read: reads.find((read) => read.source === source)!, ...summarize(rows, mode),
        };
      })
    : null;
  const singleSummary = summarize(allRows, mode);
  const visible = providerGroups?.flatMap((group) => group.visible)
    ?? singleSummary.visible;
  const hiddenCount = providerGroups?.reduce(
    (sum, group) => sum + group.hiddenCount, 0,
  ) ?? singleSummary.hiddenCount;
  const total = knownCost(allRows);
  const hydrating = presentationProviders(env, activeSource).hydrating;
  const reduced = useReducedMotion();
  // §5.2 — the combined figure gains its span and its provider split. The span
  // is a MONTH-LABEL span, not exact dates: monthly rows carry no bounds and
  // the current-month read ends at `now_utc` rather than at the month's end,
  // so exact dates would assert a boundary the data does not carry. The
  // difference from Weekly is deliberate.
  const legs = activeSource === 'all' ? providerLegs(allRows, compositionSources(env, 'all'), failed, unread) : null;
  // A failed provider without rows, or a call without a price, leaves the sum
  // short of the whole cost.
  const partial = (legs?.some((leg) => leg.partial) ?? false) || allRows.some(costIsPartial);
  const span = activeSource === 'all' ? monthLabelSpan(allRows) : null;
  // Under All the row count is PROVIDER-months, not calendar months: Monthly
  // is unmerged, so one calendar month contributes a row per provider. "10mo
  // total" beside a span of "2026-01 – 2026-08" invited the reader to check
  // 8 calendar months against 10 and find the panel wrong. Weekly already says
  // "provider periods" for the same reason.
  const totalLabel = activeSource === 'all'
    ? `${allRows.length} provider ${allRows.length === 1 ? 'month' : 'months'}`
    : `${allRows.length}mo`;

  const seen = useRef<Set<string>>(new Set());
  const [, forceRender] = useState(0);
  useLayoutEffect(() => {
    const fresh = visible.filter((r) => !seen.current.has(keyOf(r, 'month')));
    if (fresh.length === 0) return;
    fresh.forEach((r) => seen.current.add(keyOf(r, 'month')));
    const id = requestAnimationFrame(() => forceRender((n) => n + 1));
    return () => cancelAnimationFrame(id);
  }, [visible]);

  return (
    <section
      className="panel accent-pink"
      id="panel-monthly"
      role="region"
      aria-label="Monthly usage panel"
      data-panel-kind="monthly"
      data-source={activeSource}
      onClick={cardRegionClick(() => dispatch({ type: 'OPEN_MODAL', kind: 'monthly' }))}
    >
      <div className="panel-header">
        <svg className="icon" aria-hidden="true">
          <use href="/static/icons.svg#calendar" />
        </svg>
        <h2>
          Monthly{' '}
          {/* Same treatment as Weekly, for the same measured reason: at 390px
              the joined form had clientWidth 178 against scrollWidth 254 and
              truncated the composition away. The descriptor stays here; the
              composition renders on `.panel-range-note` below. */}
          <span className="sub">(model split)</span>
        </h2>
        <div className="panel-header-actions">
          <ShareIcon
            panel="monthly"
            placement="panel"
            triggerId="monthly-panel"
            onClick={() => dispatch(openShareModal('monthly', 'monthly-panel'))}
          />
          <ExpandButton
            label="Monthly"
            onOpen={() => dispatch({ type: 'OPEN_MODAL', kind: 'monthly' })}
          />
          <PanelGrip />
        </div>
      </div>
      {/* §7.1 — same composition statement as Weekly; §5.1 gave Monthly the
          same per-provider sections. */}
      {activeSource === 'all' && (
        <div className="panel-range-note">by provider</div>
      )}
      <div className="panel-body">
        {!providerGroups && <PanelReadFailures reads={reads} noun="monthly usage" rows={allRows} />}
        {allRows.length === 0 && failed.length === 0 ? (
          hydrating || reads.some((read) => read.status === 'loading') ? (
            <PanelSkeleton />
          ) : (
            <div className="panel-empty">{emptyCopy(env, activeSource, 'No usage history yet.')}</div>
          )
        ) : providerGroups ? (
          <div className="source-all-sections provider-composition provider-composition--panel">
            {providerGroups.map((group) => (
              <section
                key={group.source}
                className="provider-summary-card source-provider-section monthly-provider-section"
                data-provider-section={group.source}
                aria-labelledby={`monthly-panel-${group.source}-heading`}
              >
                <div className="source-provider-head provider-composition-head" data-card-region-ignore>
                  {/* #556 S4 F8 — see WeeklyPanel: named by a real heading, not
                      a competing `aria-label`; sr-only, so nothing moves. */}
                  <h3 className="sr-only" id={`monthly-panel-${group.source}-heading`}>
                    {PROVIDER_LABEL[group.source]} monthly history
                  </h3>
                  <span className={`source-chip source-chip--${group.source}`}>
                    {PROVIDER_LABEL[group.source]}
                  </span>
                  <span className="provider-summary-label">
                    {group.rows.length === 0 && (group.read.status !== 'ok' || unread.includes(group.source))
                      ? group.read.status === 'failed' ? 'unavailable'
                        : group.read.status === 'ok' ? 'not read' : 'loading'
                      : `${group.rows.length} ${group.rows.length === 1 ? 'month' : 'months'}`}
                  </span>
                </div>
                {group.read.status === 'failed' && (
                  <PanelReadFailure
                    source={group.source}
                    noun="monthly usage"
                    retrying={group.read.retrying}
                    hasRows={group.rows.length > 0}
                    className="panel-source-empty"
                  />
                )}
                {group.visible.length === 0 ? (
                  group.read.status === 'failed' ? null
                    : group.read.status === 'loading' ? <PanelSkeleton lines={2} />
                      : <div className="panel-source-empty">No monthly history yet.</div>
                ) : group.visible.map((r) => (
                  <Row
                    key={keyOf(r, 'month')}
                    r={r}
                    isFirstMount={!seen.current.has(keyOf(r, 'month'))}
                    reduced={reduced}
                  />
                ))}
              </section>
            ))}
          </div>
        ) : (
          visible.map((r) => (
            <Row
              key={keyOf(r, 'month')}
              r={r}
              isFirstMount={!seen.current.has(keyOf(r, 'month'))}
              reduced={reduced}
            />
          ))
        )}
      </div>
      {allRows.length > 0 && (
        <div className="panel-foot period-foot">
          {hiddenCount > 0 ? (
            <span>
              <button
                type="button"
                className="period-foot-more"
                aria-label={`Show all ${allRows.length} months`}
                onClick={(e) => {
                  e.stopPropagation();
                  dispatch({ type: 'OPEN_MODAL', kind: 'monthly' });
                }}
                onKeyDown={(e) => {
                  // Enter/Space-scoped guard: block ONLY the region's Enter/Space
                  // handler from also opening; the native button click does the
                  // single dispatch. A blanket stopPropagation would swallow
                  // PanelHost's Shift+Arrow reorder (#293 S3, Codex F6).
                  if (e.key === 'Enter' || e.key === ' ') e.stopPropagation();
                }}
              >
                +{hiddenCount} more
              </button>
              <span className="sep" aria-hidden="true"> · </span>
              <span className="total">{fmt.usd2(total)}{partial ? ' partial cost' : ''}</span>
            </span>
          ) : (
            <span>
              {totalLabel} total
              <span className="sep" aria-hidden="true"> · </span>
              <span className="total">
                {fmt.usd2(total)}{partial ? ' partial cost' : activeSource === 'all' ? ' combined cost' : ''}
              </span>
            </span>
          )}
          {legs && (
            <span className="period-foot-attribution">
              {span && (
                <>
                  <span className="period-foot-span">{span}</span>
                  <span className="sep" aria-hidden="true"> · </span>
                </>
              )}
              {legs.map((leg, index) => (
                <span key={leg.source} className="period-foot-leg">
                  {index > 0 && <span className="sep" aria-hidden="true"> · </span>}
                  {leg.label} {legCost(leg)}
                </span>
              ))}
            </span>
          )}
        </div>
      )}
    </section>
  );
}
