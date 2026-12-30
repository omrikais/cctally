import { Fragment, useSyncExternalStore } from 'react';
import { compositionText } from '../lib/allComposition';
import { useScopedSnapshot } from '../hooks/useScopedSnapshot';
import { useIsMobile } from '../hooks/useIsMobile';
import { useIsDesktopBento } from '../hooks/useIsDesktopBento';
import { PanelGrip } from '../components/PanelGrip';
import { PanelSkeleton } from '../components/PanelSkeleton';
import { PanelReadFailures } from '../components/PanelReadFailure';
import { ShareIcon } from '../components/ShareIcon';
import { ExpandButton } from '../components/ExpandButton';
import { fmt } from '../lib/fmt';
import { dispatch, getState, subscribeStore } from '../store/store';
import { openShareModal } from '../store/shareSlice';
import {
  failedSources,
  panelReadState,
  presentationDailyRows,
  presentationProviders,
} from '../lib/dashboardPresentation';
import { costNote, emptyCopy, usd } from '../lib/antigravity';
import { warningForDomain } from '../lib/sourceGating';
import { withheldMessage } from '../lib/withheldCopy';
import { DegradedChip } from './sourcePanel';
import type { DailyPanelRow } from '../types/envelope';

const MONTH_ABBR = [
  'Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun',
  'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec',
];

function chunkRows<T>(rows: T[], size: number): T[][] {
  const out: T[][] = [];
  for (let i = 0; i < rows.length; i += size) out.push(rows.slice(i, i + size));
  return out;
}

// Date strings are local-tz-applied already on the Python side, so splitting
// avoids the JS Date-string-tz pitfall.
function fmtPeakDate(iso: string): string {
  const parts = iso.split('-').map(Number);
  return `${MONTH_ABBR[parts[1] - 1]} ${parts[2]}`;
}

function fmtChunkRange(firstIso: string, lastIso: string): string {
  const a = firstIso.split('-').map(Number);
  const b = lastIso.split('-').map(Number);
  const m1 = a[1], d1 = a[2], m2 = b[1], d2 = b[2];
  return m1 === m2
    ? `${MONTH_ABBR[m1 - 1]} ${d1} - ${d2}`
    : `${MONTH_ABBR[m1 - 1]} ${d1} - ${MONTH_ABBR[m2 - 1]} ${d2}`;
}

// #264 S4 (A4): `compact` (was isMobile) = the ceil-int `$NN` form. True for the
// narrow mobile 7-col grid AND the desktop bento card (short cells → horizontal
// room), false only in the 640–900 tablet band where the full-detail stacked cell
// has vertical room and keeps full usd2 precision. The `$` keeps the magnitude
// unambiguous. (#214 M3-3 origin.)
// A cost with unpriced calls behind it is a lower bound: rounding it UP would
// claim more than is known, so it rounds down (#1146).
export function formatDailyCell(
  costUsd: number | null, compact: boolean, partial = false,
): string {
  if (costUsd == null || costUsd <= 0) return '—';
  if (partial) return `≥${compact && costUsd >= 1 ? `$${Math.floor(costUsd)}` : usd(costUsd)}`;
  return compact ? `$${Math.ceil(costUsd)}` : fmt.usd2(costUsd);
}

function Cell({
  r,
  staggerIndex,
  compact,
}: {
  r: DailyPanelRow;
  staggerIndex: number;
  compact: boolean;
}) {
  const dd = r.date.slice(8, 10);  // "YYYY-MM-DD" → "DD"
  // Compact (mobile 7-col grid OR the desktop bento card) rounds to the ceiling
  // integer (with a leading "$" so the magnitude stays unambiguous) so 6-char
  // "$50.27" collapses to "$51" and fits the narrow cell. The 640–900 tablet band
  // keeps the full "$NN.NN" precision. Tooltip stays usd2 — title attributes don't
  // fire on touch anyway, so the precise value is the only consumer.
  // Rounding a day under a dollar up to "$1" would say something else beside
  // Antigravity's exact lower bounds.
  const cellCost = r.antigravity != null && !r.cost_partial && r.cost_usd != null && r.cost_usd > 0 && r.cost_usd < 1
    ? fmt.usd0(r.cost_usd)
    : formatDailyCell(r.cost_usd, compact, r.cost_partial);
  const tooltip = [
    `${r.label} · ${r.cost_partial && r.cost_usd != null ? 'at least ' : ''}${
      r.cost_usd != null && r.cost_usd > 0 ? usd(r.cost_usd) : '—'}`,
    ...r.models.map((m) => `${m.display} ${m.cost_pct.toFixed(0)}%`),
    ...(r.antigravity ? [costNote(r.antigravity)].filter(Boolean)
      : r.cost_partial ? ['some Antigravity calls have no price'] : []),
  ].join(' · ');
  return (
    <button
      type="button"
      data-cell-date={r.date}
      className={`daily-cell h${r.intensity_bucket}${r.is_today ? ' is-today' : ''} first-mount`}
      title={tooltip}
      style={{ ['--daily-stagger' as string]: `${staggerIndex * 30}ms` }}
      onClick={() => dispatch({ type: 'OPEN_MODAL', kind: 'daily', dailyDate: r.date })}
    >
      <span className="d">{dd}</span>
      {/* --c-len feeds the cost-cell's auto-fit font-size formula (#208):
          the cell sizes the text to the largest font that fits its width
          given the string's length, so "$XXX.XX" no longer clips at narrow
          2-col widths. */}
      <span className="c" style={{ ['--c-len' as string]: cellCost.length }}>
        {cellCost}
      </span>
    </button>
  );
}

// #294 S5 — source-aware wrapper. Claude renders the existing heatmap panel
// unchanged; Codex renders the native calendar-day period table; All renders
// provider-labeled sections.
export function DailyPanel() {
  const env = useScopedSnapshot();
  const activeSource = useSyncExternalStore(subscribeStore, () => getState().activeSource);
  const isMobile = useIsMobile();
  const isDesktopBento = useIsDesktopBento();
  // #264 S4 (A4): the compact ceil-int cost renders on mobile (narrow 7-col grid)
  // AND the desktop bento card (short cells laid out day+cost inline); only the
  // 640–900 tablet band keeps the full-precision stacked cell.
  const compact = isMobile || isDesktopBento;
  const collapsed = useSyncExternalStore(
    subscribeStore,
    () => getState().prefs.dailyCollapsed,
  );
  const daily = presentationDailyRows(env, activeSource);
  const rows = daily.state === 'available' ? daily.rows : [];
  const { made, missing } = compositionText(env);
  // §3.7 — an empty array used to be the ONLY way this adapter could report a
  // failure, so a withheld aggregate read as "No usage history yet".
  const withheld = daily.state === 'withheld' ? daily : null;
  // Envelope rows are newest-first; the calendar grid renders oldest-first
  // (top-left → bottom-right).
  const orderedRows = [...rows].reverse();
  const chunks = chunkRows(orderedRows, 7);
  // View-model unification (spec §6.6a): consume the envelope's pre-
  // computed gap-free total instead of re-summing materialized rows
  // (which include zero-cost gap days). Falls back to 0 when the
  // sync hasn't published the field yet.
  const total = activeSource === 'claude'
    ? env?.daily?.total_cost_usd ?? 0
    : rows.some((row) => row.cost_usd != null)
      ? rows.reduce((sum, row) => sum + (row.cost_usd ?? 0), 0) : null;
  const totalIsPartial = activeSource !== 'claude' && rows.some((row) => row.cost_partial);
  const peak = activeSource === 'claude'
    ? env?.daily?.peak ?? null
    : rows.reduce<DailyPanelRow | null>((best, row) =>
        row.cost_usd == null || row.cost_usd <= 0
          ? best
          : best == null || row.cost_usd > (best.cost_usd ?? 0) ? row : best, null);
  const hydrating = presentationProviders(env, activeSource).hydrating;
  // #569 item 1 — ONE predicate for the sub-line and the body, so the two
  // cannot disagree about the same moment. The body already tested this first
  // and rendered a skeleton; the note was gated on `withheld` alone, so a cold
  // All-tab render — null snapshot, `presentationDailyRows` synthesizing
  // `rows_absent` for it — printed `withheld` over that skeleton. Panel-local
  // on purpose: `ProjectsPanel` demonstrates the same shape and no shared
  // helper is warranted for a two-line ordering rule.
  const reads = panelReadState(env, activeSource, 'daily');
  const failed = failedSources(reads);
  const showSkeleton = failed.length === 0 && rows.length === 0
    && (hydrating || reads.some((read) => read.status === 'loading'));
  const providerState = presentationProviders(env, activeSource);
  const warning = warningForDomain(providerState.warnings, 'daily');

  return (
    <section
      className={'panel accent-indigo' + (collapsed ? ' daily-collapsed' : '')}
      id="panel-daily"
      role="region"
      aria-label="Daily heatmap panel"
      data-panel-kind="daily"
      data-source={activeSource}
    >
      <div className="panel-header" style={{ justifyContent: 'space-between' }}>
        <div style={{ display: 'flex', alignItems: 'center', gap: '10px' }}>
          <svg className="icon" aria-hidden="true">
            <use href="/static/icons.svg#grid" />
          </svg>
          <h2>
            Daily{' '}
            {/* Only the descriptor word stays in the h2, and only it is what
                `#panel-daily .panel-header h2 .sub { display: none }` (#264
                S4) was ever about — "the card body already shows the heatmap
                + legend, so the descriptor is redundant". The window and the
                composition were inside that same span, so on phones they
                rendered NOWHERE: the h2 measured 100% visible at 390px
                reading "Daily", which looked like compliance and was
                absence. They now render on `.panel-range-note` below, which
                that rule does not touch. */}
            <span className="sub">heatmap</span>
          </h2>
          {warning && <DegradedChip gate={{ mode: 'degraded', warning, noSuccessYet: false }} />}
        </div>
        <div className="panel-header-actions">
          {/* The triggerId matches the S-key path
              (`${data-panel-kind}-panel` = daily-panel) so ShareModalRoot
              restores focus to this button on close. */}
          <ShareIcon
            panel="daily"
            placement="panel"
            triggerId="daily-panel"
            onClick={() => dispatch(openShareModal('daily', 'daily-panel'))}
          />
          <ExpandButton
            label="Daily"
            onOpen={() => dispatch({ type: 'OPEN_MODAL', kind: 'daily' })}
          />
          <button
            type="button"
            className="panel-collapse-toggle"
            aria-expanded={!collapsed}
            aria-controls="panel-daily-body"
            aria-label={collapsed ? 'Expand Daily' : 'Collapse Daily'}
            title={collapsed ? 'Expand' : 'Collapse'}
            onClick={(e) => {
              e.stopPropagation();
              dispatch({
                type: 'SAVE_PREFS',
                patch: { dailyCollapsed: !collapsed },
              });
            }}
          >
            <svg className="icon" aria-hidden="true">
              <use href={`/static/icons.svg#${collapsed ? 'chevron-down' : 'chevron-up'}`} />
            </svg>
          </button>
          <PanelGrip />
        </div>
      </div>
      {/* §7.1 — the All composition, stated. Deliberately "both providers"
          rather than the shipped "by provider" suffix: the cells are a SUM of
          the two providers' days, not one section each, and the per-provider
          split lives one level down in the drill-down (§6.3). Saying "by
          provider" over a summed heatmap would describe a layout this panel
          does not have.

          A withheld outcome degrades the whole line, the way Projects
          degrades to "(withheld)". Keeping "30 days · both providers" over a
          body saying the shared range could not be resolved asserts the very
          range the body withholds. */}
      <div className="panel-range-note">
        {showSkeleton
          ? 'loading'
          : withheld
            ? 'withheld'
            : failed.length > 0 && rows.length === 0 ? 'unavailable'
            : ['30 days', activeSource === 'all' ? made : null, activeSource === 'all' ? missing : null]
              .filter((part) => part != null).join(' · ')}
      </div>
      <div className="panel-body" id="panel-daily-body">
        {/* HYDRATING IS TESTED FIRST, ahead of `withheld`. The store's initial
            snapshot is null while `activeSource` is persisted, so a cold load
            of the All tab renders once before the bootstrap arrives and
            `presentationDailyRows(null, 'all')` synthesizes `rows_absent` for
            it. Reaching the withheld branch there told the user their page was
            talking to the wrong server. */}
        <PanelReadFailures
          reads={reads}
          noun="daily usage"
          rows={rows.map(() => ({ source: activeSource }))}
        />
        {showSkeleton ? (
          <PanelSkeleton />
        ) : withheld ? (
          <div className="panel-empty panel-withheld" data-withheld-code={withheld.code}>
            {withheldMessage(withheld, 'history')}
          </div>
        ) : rows.length === 0 ? failed.length > 0 ? null : (
          <div className="panel-empty">{emptyCopy(env, activeSource, 'No usage history yet.')}</div>
        ) : (
          <>
            <div className="daily-legend" aria-label="Color intensity legend">
              <span>Less</span>
              <span className="scale">
                <span className="h0" />
                <span className="h1" />
                <span className="h2" />
                <span className="h3" />
                <span className="h4" />
                <span className="h5" />
              </span>
              <span>More</span>
            </div>
            <div className="daily-cal-grid">
              {chunks.map((chunk, ci) => (
                <Fragment key={ci}>
                  <div className="daily-week-label">
                    <span className="wk">W{ci + 1}</span>
                    <span className="rng">
                      {fmtChunkRange(chunk[0].date, chunk[chunk.length - 1].date)}
                    </span>
                  </div>
                  {chunk.map((r, ri) => (
                    <Cell
                      key={r.date}
                      r={r}
                      staggerIndex={ci * 7 + ri}
                      compact={compact}
                    />
                  ))}
                  {chunk.length < 7 && (
                    <div
                      className="daily-month-continues"
                      style={{ gridColumn: `span ${7 - chunk.length}` }}
                      aria-hidden="true"
                    >
                      Month continues
                    </div>
                  )}
                </Fragment>
              ))}
            </div>
            <div className="daily-foot">
              <div className="daily-foot-col" data-total-cell>
                <svg className="daily-foot-icon icon-total" aria-hidden="true">
                  <use href="/static/icons.svg#pie-chart" />
                </svg>
                <div className="daily-foot-text">
                  <span className="lbl">
                    Total ({rows.length} {rows.length === 1 ? 'day' : 'days'})
                    {totalIsPartial ? ' · partial cost' : ''}
                  </span>
                  <span className="val">{fmt.usd2(total)}</span>
                </div>
              </div>
              {peak && (
                <button
                  type="button"
                  className="daily-foot-col daily-foot-peak"
                  data-peak-trigger
                  title="Click to open Daily modal at peak day"
                  onClick={() => dispatch({
                    type: 'OPEN_MODAL', kind: 'daily', dailyDate: peak.date,
                  })}
                >
                  <svg className="daily-foot-icon icon-peak" aria-hidden="true">
                    <use href="/static/icons.svg#trending-up" />
                  </svg>
                  <div className="daily-foot-text">
                    <span className="lbl">Peak day</span>
                    <span className="val">
                      <span className="d">{fmtPeakDate(peak.date)}</span>
                      <span className="a">
                        {'cost_partial' in peak && peak.cost_partial ? '≥' : ''}{fmt.usd2(peak.cost_usd)}
                      </span>
                    </span>
                  </div>
                </button>
              )}
            </div>
          </>
        )}
      </div>
    </section>
  );
}
