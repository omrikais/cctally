import { useSyncExternalStore } from 'react';
import { scopeProviderFor, useAccountScope, useScopedSnapshot } from '../hooks/useScopedSnapshot';
import { Sparkline } from '../components/Sparkline';
import { SortableHeader } from '../components/SortableHeader';
import { PanelGrip } from '../components/PanelGrip';
import { PanelSkeleton } from '../components/PanelSkeleton';
import { PanelReadFailure } from '../components/PanelReadFailure';
import { ShareIcon } from '../components/ShareIcon';
import { ExpandButton } from '../components/ExpandButton';
import { cardRegionClick } from '../lib/cardRegion';
import { fmt } from '../lib/fmt';
import { applyTableSort } from '../lib/tableSort';
import { trendColumns, type TrendTableRow } from '../lib/trendColumns';
import type { TrendChartDatum } from '../store/selectors';
import {
  trendRelativeLabel,
  trendUnitCount,
  trendVocabulary,
  type TrendVocabulary,
} from '../lib/trendVocabulary';
import { PeriodAccountChips } from '../components/PeriodAccountChips';
import { dispatch, getState, subscribeStore } from '../store/store';
import { openShareModal } from '../store/shareSlice';
import { AntigravityPanel, AntigravitySection } from '../components/AntigravityPanel';
import { allProviders } from '../lib/allComposition';
import { TREND_UNAVAILABLE } from '../lib/antigravity';
import {
  failedSources,
  panelReadState,
  presentationProviders,
  presentationTrend,
  type ProviderReadState,
  type TrendProviderSection,
} from '../lib/dashboardPresentation';

// Reads trend.weeks (8 rows) via buildTrendSparkData — CLAUDE.md
// gotcha: do NOT merge with trend.history (12 rows, modal-only).

// S3 (#264, finding 3): the panel renders — AND SORTS BY — a subset of
// TREND_COLUMNS that omits the modal-only Cost column, derived ONCE at module
// scope. Passing this same subset to both applyTableSort and SortableHeader
// means a stale persisted `trendSortOverride.column==='cost_usd'` (set from the
// modal in an older build, or hand-edited localStorage) can't sort the panel by
// a hidden column: applyTableSort returns rows unsorted when the override id
// isn't in the passed set (`columns.find(...) === undefined → return rows`).
const PANEL_TREND_COLUMNS = {
  week: trendColumns('week').filter((c) => c.id !== 'cost_usd'),
  cycle: trendColumns('cycle').filter((c) => c.id !== 'cost_usd'),
};

// A5 — accessible summary for the role="img" sparkline. Describes the
// series span, the latest $/1% value, and its direction vs the prior week
// (mirrors the table's delta read) without needing the visual bars.
function buildSparkLabel(data: TrendChartDatum[], vocabulary: TrendVocabulary): string {
  if (data.length === 0) return '$/1% trend: no data';
  const last = data[data.length - 1];
  const prev = data.length > 1 ? data[data.length - 2] : null;
  const latest =
    last.dollar_per_pct == null ? 'n/a' : fmt.usd2(last.dollar_per_pct);
  let dir = '';
  if (prev && last.dollar_per_pct != null && prev.dollar_per_pct != null) {
    const d = last.dollar_per_pct - prev.dollar_per_pct;
    dir =
      Math.abs(d) < 0.005
        ? `, flat vs prior ${vocabulary.unit}`
        : d > 0
          ? `, up vs prior ${vocabulary.unit}`
          : `, down vs prior ${vocabulary.unit}`;
  }
  const units = data.length === 1 ? vocabulary.unit : vocabulary.plural;
  return `$/1% trend over ${data.length} ${units}; latest ${latest}${dir}`;
}

function TrendSection({
  section,
  trendOverride,
  composed,
  read,
}: {
  section: TrendProviderSection;
  read: ProviderReadState | undefined;
  trendOverride: ReturnType<typeof getState>['prefs']['trendSortOverride'];
  composed: boolean;
}) {
  const failure = read?.status === 'failed' ? (
    <PanelReadFailure
      source={section.source}
      noun="$/1% trend"
      retrying={read.retrying}
      hasRows={section.rows.length > 0}
      // Half a column wide: the padded box would push the chart out of the card.
      className={composed ? 'provider-section-reason' : undefined}
    />
  ) : null;
  if (section.rows.length === 0) {
    if (failure) return failure;
    if (read?.status === 'loading') return <PanelSkeleton lines={composed ? 2 : 3} />;
  }
  const data: TrendChartDatum[] = section.rows.map((row) => ({
    ...row,
    // #620 S1 — no `?? 0`. A withheld rate has no height, and `Sparkline`
    // renders it as a gap; substituting zero drew a bar on the axis that read
    // as a measured collapse, which is the same defect
    // `_optional_chart_points` exists to avoid in the shared artifact.
    spark_height: row.dollar_per_pct,
  }));
  const vocabulary = trendVocabulary(section.source);
  const decorated: TrendTableRow[] = data.map((r, i) => ({ ...r, _chronoIdx: i }));
  const columns = PANEL_TREND_COLUMNS[vocabulary.unit];
  const tableData = trendOverride
    ? applyTableSort(decorated, columns, trendOverride)
    : decorated;
  // A5 — text summary for the sparkline (a multi-point series, so role="img"
  // on the grid wrapper, not progressbar). Covers the weeks span + the
  // latest $/1% value and its direction vs the prior week.
  const sparkLabel = buildSparkLabel(data, vocabulary);
  const sparkId = composed ? `trend-spark-${section.source}` : 'trend-spark';
  return (
    <>
        {failure}
        {/* #265 B — the chart leads and stays pinned; the table scrolls beneath
            it (`.trend-table-wrap`), so a thin history no longer pushes the
            sparkline + legend below the S4 in-card fold. */}
        <div className="trend-chart">
            <div className="trend-spark-title">$/1% trend:</div>
          <div
            className="trend-spark"
            id={sparkId}
            role="img"
            aria-label={`${section.label} ${sparkLabel}`}
            style={{ gridTemplateColumns: `repeat(${Math.max(1, data.length)}, 1fr)` }}
          >
            <Sparkline data={data} />
          </div>
          <div className="trend-spark-legend" data-card-region-ignore>
            <span>older</span>
            <span className="line"></span>
            <span>▶ newer</span>
          </div>
        </div>
        <div className="trend-table-wrap">
          <table className="trend-table">
            <SortableHeader
              columns={columns}
              override={trendOverride}
              onChange={(next) =>
                dispatch({ type: 'SET_TABLE_SORT', table: 'trend', override: next })
              }
              accentVar="--accent-amber"
            />
            <tbody id={composed ? `trend-rows-${section.source}` : 'trend-rows'}>
              {tableData.map((w) => (
                <tr key={`${section.source}:${w.week_start_at ?? w.label}`} className={w.is_current ? 'current' : undefined}>
                  <td>
                    <PeriodAccountChips labels={w.account_labels} />
                    {section.source === 'codex'
                      ? trendRelativeLabel(w.label, data.length - 1 - w._chronoIdx, vocabulary)
                      : w.label}
                  </td>
                  <td className="num">{fmt.pct0(w.used_pct)}</td>
                  <td className={'num' + (w.is_current ? '' : ' dollar')}>
                    {fmt.usd2(w.dollar_per_pct)}
                  </td>
                  <td className={'num ' + fmt.deltaCls(w.delta, w.is_current)}>
                    {fmt.delta(w.delta)}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
    </>
  );
}

// Source-aware wrapper. Claude and Codex retain their canonical series. All is
// a pair of source-owned charts/tables, never a chronology formed by sorting
// independent reset axes together.
export function TrendPanel() {
  const source = useSyncExternalStore(subscribeStore, () => getState().activeSource);
  if (source !== 'antigravity') return <ProviderTrendPanel />;
  return (
    <AntigravityPanel kind="trend" title="$/1% Trend" icon="bar-chart" accent="accent-amber">
      <div className="panel-empty">{TREND_UNAVAILABLE}</div>
    </AntigravityPanel>
  );
}

function ProviderTrendPanel() {
  const env = useScopedSnapshot();
  const activeSource = useSyncExternalStore(subscribeStore, () => getState().activeSource);
  const presentation = presentationTrend(env, activeSource);
  const trendOverride = useSyncExternalStore(
    subscribeStore,
    () => getState().prefs.trendSortOverride,
  );
  const totalRows = presentation.sections.reduce((sum, section) => sum + section.rows.length, 0);
  const { accountKey } = useAccountScope(activeSource, scopeProviderFor(activeSource));
  const reads = panelReadState(env, activeSource, 'trend', accountKey);
  const failed = failedSources(reads);
  const readOf = (section: TrendProviderSection) => reads.find((read) => read.source === section.source);
  const unread = (section: TrendProviderSection | undefined) =>
    section != null && section.rows.length === 0 && failed.includes(section.source);
  const hydratingEmpty = totalRows === 0 && failed.length === 0
    && (presentationProviders(env, activeSource).hydrating
      || reads.some((read) => read.status === 'loading'));
  const single = presentation.sections[0];
  const singleVocabulary = trendVocabulary(single?.source ?? 'claude');
  // #750 S4 §4.1: the composed subtitle goes through the vocabulary too. It
  // hardcoded `w` for Claude and `c` for Codex, which is the same
  // week-versus-cycle distinction that module no longer draws.
  const sub = activeSource === 'all'
    ? `(${presentation.sections
        .map((section) => `${section.label} ${unread(section) ? 'unavailable' : `${section.rows.length}c`}`)
        .join(' · ')})`
    : unread(single)
      ? '(unavailable)'
      : `(${trendUnitCount(single?.rows.length ?? 0, singleVocabulary)})`;

  return (
    <section
      className="panel accent-amber"
      id="panel-trend"
      role="region"
      aria-label="$/1% Trend panel"
      data-panel-kind="trend"
      data-source={activeSource}
      onClick={cardRegionClick(() => dispatch({ type: 'OPEN_MODAL', kind: 'trend' }))}
    >
      <div className="panel-header">
        <svg className="icon" aria-hidden="true">
          <use href="/static/icons.svg#bar-chart" />
        </svg>
        {/* #569 item 5 — the h2 carries the TITLE and nothing else.
            Measured at 390px on the All source with the composition inside
            it: `clientWidth` 178 against `scrollWidth` 258, so 80px — 31.0%
            of the title — was clipped under the mobile `white-space: nowrap`
            / `text-overflow: ellipsis` rule at `.panel-header h2`, rendering
            `$/1% Trend (Claude 10w…` and dropping `· Codex 12c)` entirely.
            The h2 is the only shrinkable item in a 328px header against an
            unshrinkable actions cluster, so nothing else could give. The
            composition moved to `.panel-range-note` below — a full-width
            line that wraps, and the reason Projects does not truncate. */}
        <h2>{presentation.title}</h2>
        <div className="panel-header-actions">
          <ShareIcon
            panel="trend"
            placement="panel"
            triggerId="trend-panel"
            onClick={() => dispatch(openShareModal('trend', 'trend-panel'))}
          />
          <ExpandButton
            label="Trend"
            onOpen={() => dispatch({ type: 'OPEN_MODAL', kind: 'trend' })}
          />
          <PanelGrip />
        </div>
      </div>
      {/* The `.sub` class stays on the span so the parenthetical keeps the
          register it has on every other card; only its PLACE changed. The
          `.panel-header h2 .sub` rule no longer reaches it, and it does not
          need to: `.panel-range-note` already sets the same dimmed 11px. */}
      <div className="panel-range-note">
        <span className="sub">{hydratingEmpty ? '(loading)' : sub}</span>
      </div>
      <div className="panel-body">
        {env?.hydrating && totalRows === 0 && failed.length === 0 ? (
          <PanelSkeleton />
        ) : activeSource === 'all' ? (
          <div className="source-all-sections provider-composition trend-provider-composition">
            {presentation.sections.map((section) => (
              <section
                key={section.source}
                className="provider-summary-card source-provider-section trend-provider-section"
                data-provider-section={section.source}
                aria-labelledby={`trend-panel-${section.source}-heading`}
              >
                <div className="source-provider-head provider-composition-head" data-card-region-ignore>
                  {/* #556 S4 F8 — see WeeklyPanel. */}
                  <h3 className="sr-only" id={`trend-panel-${section.source}-heading`}>
                    {section.label} $ per 1% trend
                  </h3>
                  <span className={`source-chip source-chip--${section.source}`}>{section.label}</span>
                  <span className="provider-summary-label">
                    {/* Routed through the vocabulary rather than branching on
                        the provider (#750 S4 §4.1). */}
                    {section.rows.length === 0 && readOf(section)?.status !== 'ok'
                      ? unread(section) ? 'unavailable' : 'loading'
                      : trendUnitCount(section.rows.length, trendVocabulary(section.source))}
                  </span>
                </div>
                <TrendSection section={section} trendOverride={trendOverride} composed read={readOf(section)} />
              </section>
            ))}
            {allProviders(env).includes('antigravity') && (
              <AntigravitySection id="trend-panel" title="$ per 1% trend">
                <div className="provider-section-reason">{TREND_UNAVAILABLE}</div>
              </AntigravitySection>
            )}
          </div>
        ) : single ? (
          <TrendSection section={single} trendOverride={trendOverride} composed={false} read={readOf(single)} />
        ) : null}
      </div>
    </section>
  );
}
