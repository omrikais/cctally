import { useContext, useLayoutEffect, useRef, useState, useSyncExternalStore, type ReactNode } from 'react';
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
  presentationWeekly,
} from '../lib/dashboardPresentation';
import type { PeriodRow, SourceName } from '../types/envelope';
import { emptyCopy } from '../lib/antigravity';
import {
  hasWeeksToShow, unassignedNotes, usedText, weeksByLimit, type LimitWeeks,
} from '../lib/antigravityWeeks';
import { modelChipStyle } from '../lib/model';
import { PROVIDER_LABEL } from '../lib/providers';
import { PeriodAccountChips } from '../components/PeriodAccountChips';
import { unreadProviders } from '../lib/allComposition';
import { costIsPartial, knownCost, legCost, providerLegs, weeklySpan } from '../lib/periodFooter';
import { formatSpan } from '../lib/projectWindow';
import { useDisplayTz } from '../hooks/useDisplayTz';

// #264 S2 / #265 — the Weekly summary TILE (restored from the S8 collapse).
// #293 S3 — below 900px (stack mode) the card previews the newest
// SUMMARY_WINDOW_CAP weeks and defers the rest to the full-table weekly modal
// via an explicit "+N more" footer button; at >=900 it renders ALL weeks and
// the bento card scrolls internally (the #264 S4 A1 inner scroll) so every
// week stays reachable. The footer always summarizes the WHOLE window ($total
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
          <PeriodAccountChips labels={r.account_labels} />
          {r.label}
          {r.is_current && <span className="pill-current">Now</span>}
        </span>
        <span className="right">
          {r.week != null && r.used_pct != null && (
            <span className="week-used">{usedText(r)} used</span>
          )}
          <span className="cost"><CostFigure cost={r.cost_usd} antigravity={r.antigravity} /></span>
          <span className={`delta ${deltaCls}`}>{fmt.deltaPct(r.delta_cost_pct)}</span>
        </span>
      </div>
      {/* No third-party model has a cost, so their weeks have no split to draw. */}
      {(r.week == null || r.models.length > 0) && (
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
      )}
      <ModelLegend models={r.models} />
      <UnpricedModels row={r.antigravity} />
    </div>
  );
}

// #1267 — one of Antigravity's weekly limits: its weeks, and what they leave
// out. A limit without weeks takes as few lines as its notes need.
function LimitSection({ limit, heading: Heading, children }: {
  limit: LimitWeeks;
  heading: 'h3' | 'h4';
  children: ReactNode;
}) {
  return (
    <section
      className={`week-limit${limit.rows.length === 0 ? ' week-limit--empty' : ''}`}
      data-limit={limit.key}
    >
      <Heading className="week-limit-name">{limit.label}</Heading>
      {children}
      {limit.notes.map((note) => (
        <p key={note} className="ag-note" data-card-region-ignore>{note}</p>
      ))}
    </section>
  );
}

// #294 S5 — source-aware wrapper. Claude = subscription-week summary tile;
// Codex = observed native reset-cycle summaries; All uses the same shared row
// anatomy for both providers without treating independent reset axes as one.
export function WeeklyPanel() {
  const env = useScopedSnapshot();
  const activeSource = useSyncExternalStore(subscribeStore, () => getState().activeSource);
  const allRows = presentationPeriodRows(env, activeSource, 'weekly');
  const { accountKey } = useAccountScope(activeSource, scopeProviderFor(activeSource));
  const reads = panelReadState(env, activeSource, 'weekly', accountKey);
  const failed = failedSources(reads);
  const unread = activeSource === 'all' ? unreadProviders(env) : [];
  const mode = useContext(BoardModeContext);
  const sources = compositionSources(env, activeSource, 'weekly');
  const weekly = presentationWeekly(env, activeSource);
  const limits = weeksByLimit(weekly, allRows, { unused: activeSource === 'antigravity' })
    .map((limit) => ({ ...limit, ...summarize(limit.rows, mode) }));
  const unassigned = unassignedNotes(weekly);
  // Antigravity has no week to show, and a reason for it.
  const explained = hasWeeksToShow(weekly) && !allRows.some((row) => row.source === 'antigravity');
  // The preview counts inside a limit, so neither hides the other's weeks.
  const preview = (source: SourceName, rows: PeriodRow[]) => source !== 'antigravity'
    ? summarize(rows, mode) : {
      visible: limits.flatMap((limit) => limit.visible),
      hiddenCount: limits.reduce((sum, limit) => sum + limit.hiddenCount, 0),
    };
  const providerGroups = activeSource === 'all'
    ? sources.map((source) => {
        const rows = allRows.filter((row) => row.source === source);
        return {
          source, rows, read: reads.find((read) => read.source === source)!, ...preview(source, rows),
        };
      })
    : null;
  const singleSummary = activeSource === 'all'
    ? { visible: [], hiddenCount: 0 } : preview(activeSource, allRows);
  const visible = providerGroups?.flatMap((group) => group.visible) ?? singleSummary.visible;
  const hiddenCount = providerGroups?.reduce((sum, group) => sum + group.hiddenCount, 0)
    ?? singleSummary.hiddenCount;
  const total = knownCost(allRows);
  // A row is a BILLING CYCLE, not a calendar week. An Anthropic quota credit
  // ends one cycle and begins another inside the same week, so a credited
  // week supplies two rows and "12w total" would name twelve weeks over a
  // span of nine. Claude therefore counts in the same noun Codex already
  // used, and the footer spells the count out rather than abbreviating it.
  // An Antigravity row is a week of one of its limits.
  const rowNoun = (activeSource === 'all' ? 'provider period'
    : activeSource === 'antigravity' ? 'week' : 'cycle') + (allRows.length === 1 ? '' : 's');
  const totalLabel = `${allRows.length} ${rowNoun}`;
  const hydrating = presentationProviders(env, activeSource).hydrating;
  const reduced = useReducedMotion();
  const display = useDisplayTz();
  // §5.2 — the combined figure keeps its place and gains the two things that
  // make it readable: the span it covers (exact dates, from the per-row bounds
  // both providers already carry) and the provider split it is made of.
  // Without a week, what Antigravity used is not zero: a note says where it is.
  const legs = activeSource === 'all' ? providerLegs(
    allRows, sources, explained ? [...failed, 'antigravity'] : failed, unread) : null;
  // A provider without a known cost, or a call without a price, leaves the sum
  // short of the whole cost.
  const partial = (legs?.some((leg) => leg.partial) ?? false) || allRows.some(costIsPartial);
  // The end is CLAMPED to the snapshot instant. The current row's
  // `week_end_at` is its reset, so the unclamped span named the coming
  // Sunday — a date that has not happened — beside a combined cost.
  const span = activeSource === 'all'
    ? formatSpan(
        weeklySpan(allRows),
        { tz: display.resolvedTz, offsetLabel: display.offsetLabel },
        { clampEndTo: env?.generated_at },
      )
    : null;

  const seen = useRef<Set<string>>(new Set());
  const [, forceRender] = useState(0);
  useLayoutEffect(() => {
    const fresh = visible.filter((r) => !seen.current.has(keyOf(r, 'week')));
    if (fresh.length === 0) return;
    fresh.forEach((r) => seen.current.add(keyOf(r, 'week')));
    const id = requestAnimationFrame(() => forceRender((n) => n + 1));
    return () => cancelAnimationFrame(id);
  }, [visible]);

  const renderRow = (r: PeriodRow) => (
    <Row
      key={keyOf(r, 'week')}
      r={r}
      isFirstMount={!seen.current.has(keyOf(r, 'week'))}
      reduced={reduced}
    />
  );
  const renderLimits = (heading: 'h3' | 'h4') => (
    <>
      {limits.map((limit) => (
        <LimitSection key={limit.key} limit={limit} heading={heading}>
          {limit.visible.map(renderRow)}
        </LimitSection>
      ))}
      {unassigned.map((note) => (
        <p key={note} className="ag-note" data-card-region-ignore>{note}</p>
      ))}
    </>
  );

  return (
    <section
      className="panel accent-cyan"
      id="panel-weekly"
      role="region"
      aria-label="Weekly usage panel"
      data-panel-kind="weekly"
      data-source={activeSource}
      onClick={cardRegionClick(() => dispatch({ type: 'OPEN_MODAL', kind: 'weekly' }))}
    >
      <div className="panel-header">
        <svg className="icon" aria-hidden="true">
          <use href="/static/icons.svg#bar-chart" />
        </svg>
        <h2>
          Weekly{' '}
          {/* The h2 keeps the short descriptor and nothing else. Measured at
              390px with the composition appended: clientWidth 178 against
              scrollWidth 246 under the mobile `white-space: nowrap` /
              `text-overflow: ellipsis` rule, so it rendered "Weekly (model
              split · by pro…" and cut away the composition — the one thing
              §7.1 requires the All title to state. The composition moved to
              `.panel-range-note` below, the wrapping full-width sub-line
              Projects introduced. */}
          <span className="sub">(model split)</span>
        </h2>
        <div className="panel-header-actions">
          <ShareIcon
            panel="weekly"
            placement="panel"
            triggerId="weekly-panel"
            onClick={() => dispatch(openShareModal('weekly', 'weekly-panel'))}
          />
          <ExpandButton
            label="Weekly"
            onOpen={() => dispatch({ type: 'OPEN_MODAL', kind: 'weekly' })}
          />
          <PanelGrip />
        </div>
      </div>
      {/* §7.1 — the All composition, in the shipped `by provider` vocabulary.
          Rows really are grouped into one section per provider here, so the
          phrase describes the layout. A single-provider tab composes nothing,
          so it gets no sub-line at all rather than an empty one. */}
      {activeSource === 'all' && (
        <div className="panel-range-note">by provider</div>
      )}
      <div className="panel-body">
        {!providerGroups && <PanelReadFailures reads={reads} noun="weekly usage" rows={allRows} />}
        {allRows.length === 0 && failed.length === 0 && !explained ? (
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
                className="provider-summary-card source-provider-section weekly-provider-section"
                data-provider-section={group.source}
                aria-labelledby={`weekly-panel-${group.source}-heading`}
              >
                <div className="source-provider-head provider-composition-head" data-card-region-ignore>
                  {/* #556 S4 F8 — the section is named by a real heading rather
                      than a competing `aria-label` string. Visually hidden, and
                      absolutely positioned, so it is out of flow and the head's
                      flex `gap` does not grow. */}
                  <h3 className="sr-only" id={`weekly-panel-${group.source}-heading`}>
                    {PROVIDER_LABEL[group.source]} {group.source === 'antigravity' ? 'weekly usage' : 'weekly quota history'}
                  </h3>
                  <span className={`source-chip source-chip--${group.source}`}>
                    {PROVIDER_LABEL[group.source]}
                  </span>
                  <span className="provider-summary-label">
                    {group.rows.length === 0 && (group.read.status !== 'ok' || unread.includes(group.source))
                      ? group.read.status === 'failed' ? 'unavailable'
                        : group.read.status === 'ok' ? 'not read' : 'loading'
                      : group.source === 'antigravity' && explained ? 'no weeks'
                      : `${group.rows.length} ${group.source === 'antigravity' ? 'week' : 'cycle'}${
                        group.rows.length === 1 ? '' : 's'}`}
                  </span>
                </div>
                {group.read.status === 'failed' && (
                  <PanelReadFailure
                    source={group.source}
                    noun="weekly usage"
                    retrying={group.read.retrying}
                    hasRows={group.rows.length > 0}
                    className="panel-source-empty"
                  />
                )}
                {group.source === 'antigravity' && (explained || group.rows.length > 0) ? (
                  renderLimits('h4')
                ) : group.visible.length === 0 ? (
                  group.read.status === 'failed' ? null
                    : group.read.status === 'loading' ? <PanelSkeleton lines={2} />
                      : <div className="panel-source-empty">
                        {group.source === 'antigravity' ? 'No calls in this range.' : 'No quota history yet.'}
                      </div>
                ) : group.visible.map(renderRow)}
              </section>
            ))}
          </div>
        ) : weekly != null ? renderLimits('h3') : visible.map(renderRow)}
      </div>
      {allRows.length > 0 && (
        <div className="panel-foot period-foot">
          {hiddenCount > 0 ? (
            <span>
              <button
                type="button"
                className="period-foot-more"
                aria-label={`Show all ${allRows.length} ${rowNoun}`}
                onClick={(e) => {
                  e.stopPropagation();
                  dispatch({ type: 'OPEN_MODAL', kind: 'weekly' });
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
              <span className="total">{fmt.usd2(total)}{partial ? ' partial cost' : activeSource === 'all' ? ' combined cost' : ''}</span>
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
