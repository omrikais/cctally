import { Fragment, useState, useSyncExternalStore } from 'react';
import { scopeProviderFor, useAccountScope, useScopedSnapshot } from '../hooks/useScopedSnapshot';
import { Modal } from './Modal';
import { ShareIcon } from '../components/ShareIcon';
import { SortableHeader } from '../components/SortableHeader';
import { fmt } from '../lib/fmt';
import { applyTableSort, type SortOverride } from '../lib/tableSort';
import { trendColumns, type TrendTableRow } from '../lib/trendColumns';
import { buildTrendHistoryData, type TrendChartDatum } from '../store/selectors';
import {
  trendRelativeLabel,
  trendUnitCount,
  trendVocabulary,
  type TrendVocabulary,
} from '../lib/trendVocabulary';
import { PeriodAccountChips } from '../components/PeriodAccountChips';
import { dispatch, getState, subscribeStore } from '../store/store';
import { openShareModal } from '../store/shareSlice';
import { failedSources, panelReadState, presentationTrend } from '../lib/dashboardPresentation';
import { PanelReadFailure } from '../components/PanelReadFailure';
import { PanelSkeleton } from '../components/PanelSkeleton';
import { providerAccentClass } from '../lib/providerAccent';
import { AntigravitySection } from '../components/AntigravityPanel';
import { allProviders } from '../lib/allComposition';
import { TREND_UNAVAILABLE } from '../lib/antigravity';
import type { Envelope, SourceName } from '../types/envelope';

function formatPeriodPill(n: number, vocabulary: TrendVocabulary): string {
  if (vocabulary.unit === 'cycle') return trendUnitCount(n, vocabulary);
  const months = Math.max(1, Math.round(n / 4));
  return `${n} week${n === 1 ? '' : 's'} · ${months} month${months === 1 ? '' : 's'}`;
}

function findCurrentIndex(rows: TrendChartDatum[]): number {
  const i = rows.findIndex((r) => r && r.is_current);
  return i >= 0 ? i : rows.length - 1;
}

// Issue #59 client-side fallback for envelopes that omit
// `trend.history_median_dpp` (pre-v1.9 envelopes / fixture snapshots).
// Rule mirrors `build_trend_view`'s pre-computed
// `median_dpp_non_current_4w`: drop the current row, keep
// non-null/finite dpp values, sort the last 4 ascending, take the
// midpoint `(s[1]+s[2])/2`. Returns null when fewer than 4 valid
// samples remain.
function median4NonCurrentFallback(
  rows: TrendChartDatum[],
  curIdx: number,
): number | null {
  const nonCur = rows
    .filter((_, i) => i !== curIdx)
    .map((r) => r.dollar_per_pct)
    .filter((v): v is number => v != null && isFinite(v));
  if (nonCur.length < 4) return null;
  const last4 = nonCur.slice(-4).sort((a, b) => a - b);
  return (last4[1] + last4[2]) / 2;
}

function medianAll(vals: number[]): number | null {
  if (!vals.length) return null;
  const s = [...vals].sort((a, b) => a - b);
  const m = Math.floor(s.length / 2);
  return s.length % 2 ? s[m] : (s[m - 1] + s[m]) / 2;
}

interface SvgPrimitive {
  el: 'line' | 'polyline' | 'circle' | 'text';
  attrs: Record<string, string | number>;
  text?: string;
  key: string;
}

// Sparkline geometry — hoisted so the interactive hit-targets + tooltip
// anchors (TR-4) share the exact scale the primitives are drawn on.
// `PAD.right` reserves room for the right-hand used% second axis (TR-3).
const SPARK_W = 600;
const SPARK_H = 140;
const SPARK_PAD = { left: 44, right: 30, top: 12, bottom: 22 };
const SPARK_INNER_W = SPARK_W - SPARK_PAD.left - SPARK_PAD.right;
const SPARK_INNER_H = SPARK_H - SPARK_PAD.top - SPARK_PAD.bottom;
function sparkXi(i: number, n: number): number {
  return SPARK_PAD.left + (n === 1 ? SPARK_INNER_W : (i / (n - 1)) * SPARK_INNER_W);
}

function buildSparklinePrimitives(
  rows: TrendChartDatum[],
  curIdx: number,
  vocabulary: TrendVocabulary,
): SvgPrimitive[] {
  const out: SvgPrimitive[] = [];
  if (!rows.length) return out;
  const W = SPARK_W;
  const H = SPARK_H;
  const PAD = SPARK_PAD;
  const INNER_H = SPARK_INNER_H;
  const N = rows.length;
  const xi = (i: number) => sparkXi(i, N);

  // Primary scale — $/1%
  const yvalsDpp = rows.map((r) => r.dollar_per_pct).filter((v): v is number => v != null && isFinite(v));
  let ymin = yvalsDpp.length ? Math.min(...yvalsDpp) * 0.96 : 0;
  let ymax = yvalsDpp.length ? Math.max(...yvalsDpp) * 1.04 : 1;
  if (ymax - ymin < 1e-6) {
    ymin -= 0.01;
    ymax += 0.01;
  }
  const yDpp = (v: number) => PAD.top + INNER_H * (1 - (v - ymin) / (ymax - ymin));

  const yvalsUsed = rows.map((r) => r.used_pct).filter((v): v is number => v != null && isFinite(v));
  let umin = yvalsUsed.length ? Math.min(...yvalsUsed) * 0.96 : 0;
  let umax = yvalsUsed.length ? Math.max(...yvalsUsed) * 1.04 : 100;
  if (umax - umin < 1e-6) {
    umin -= 1;
    umax += 1;
  }
  const yUsed = (v: number) => PAD.top + INNER_H * (1 - (v - umin) / (umax - umin));

  // 1) Baseline axis
  out.push({
    el: 'line',
    attrs: {
      class: 'mtr-axis',
      x1: PAD.left,
      y1: PAD.top + INNER_H,
      x2: W - PAD.right,
      y2: PAD.top + INNER_H,
    },
    key: 'axis',
  });

  // 2) Median reference
  if (yvalsDpp.length) {
    const med = medianAll(yvalsDpp);
    if (med != null) {
      out.push({
        el: 'line',
        attrs: {
          class: 'mtr-hl',
          x1: PAD.left,
          y1: yDpp(med),
          x2: W - PAD.right,
          y2: yDpp(med),
        },
        key: 'med-line',
      });
      out.push({
        el: 'text',
        attrs: { class: 'mtr-medlabel', x: PAD.left + 2, y: yDpp(med) - 3 },
        // #750 S4 §4.1: one vocabulary, so there is no week branch left.
        text: `${N}-${vocabulary.unit} median $` + med.toFixed(2),
        key: 'med-label',
      });
    }
  }

  // 3) Secondary polyline (used_pct)
  {
    const pts: string[] = [];
    rows.forEach((r, i) => {
      if (r.used_pct != null && isFinite(r.used_pct)) pts.push(`${xi(i)},${yUsed(r.used_pct)}`);
    });
    if (pts.length >= 2) {
      out.push({
        el: 'polyline',
        attrs: { class: 'mtr-trendline-dim', points: pts.join(' ') },
        key: 'poly-used',
      });
    }
  }

  // 4) Primary polyline ($/1%)
  {
    const pts: string[] = [];
    rows.forEach((r, i) => {
      if (r.dollar_per_pct != null && isFinite(r.dollar_per_pct))
        pts.push(`${xi(i)},${yDpp(r.dollar_per_pct)}`);
    });
    if (pts.length >= 2) {
      out.push({
        el: 'polyline',
        attrs: { class: 'mtr-trendline', points: pts.join(' ') },
        key: 'poly-dpp',
      });
    }
  }

  // 5) Primary dots
  rows.forEach((r, i) => {
    if (r.dollar_per_pct == null || !isFinite(r.dollar_per_pct)) return;
    const isCur = i === curIdx;
    out.push({
      el: 'circle',
      attrs: {
        class: 'mtr-trenddot' + (isCur ? ' cur' : ''),
        cx: xi(i),
        cy: yDpp(r.dollar_per_pct),
        r: isCur ? 5 : 3,
      },
      key: `dot-${i}`,
    });
  });

  // 6) Y labels (primary $/1%)
  if (yvalsDpp.length) {
    out.push({
      el: 'text',
      attrs: { class: 'mtr-ylabel', x: 3, y: PAD.top + 8 },
      text: '$' + (ymax / 1.04).toFixed(2),
      key: 'ymax',
    });
    out.push({
      el: 'text',
      attrs: { class: 'mtr-ylabel', x: 3, y: PAD.top + INNER_H },
      text: '$' + (ymin / 0.96).toFixed(2),
      key: 'ymin',
    });
  }

  // 6b) Right second axis (used %). TR-3: label the ACTUAL extremes by
  // undoing the 0.96/1.04 domain padding — the same way the primary axis
  // above reports `ymax/1.04` / `ymin/0.96` — NOT the padded domain bounds.
  if (yvalsUsed.length) {
    out.push({
      el: 'text',
      attrs: { class: 'mtr-ylabel-right', x: W - PAD.right + 2, y: PAD.top + 8 },
      text: Math.round(umax / 1.04) + '%',
      key: 'umax',
    });
    out.push({
      el: 'text',
      attrs: { class: 'mtr-ylabel-right', x: W - PAD.right + 2, y: PAD.top + INNER_H },
      text: Math.round(umin / 0.96) + '%',
      key: 'umin',
    });
  }

  // 7) Current-value label next to the cyan dot
  const cur = rows[curIdx];
  if (cur && cur.dollar_per_pct != null && isFinite(cur.dollar_per_pct)) {
    out.push({
      el: 'text',
      attrs: {
        class: 'mtr-curlabel',
        x: Math.max(PAD.left + 4, xi(curIdx) - 22),
        y: Math.min(H - 2, yDpp(cur.dollar_per_pct) + 16),
      },
      text: '$' + cur.dollar_per_pct.toFixed(2),
      key: 'curlabel',
    });
  }

  return out;
}

function renderDelta(delta: number | null): { cls: string; text: string } {
  if (delta == null || !isFinite(delta)) return { cls: 'flat', text: '—' };
  if (delta > 0.0005) return { cls: 'up', text: '+' + delta.toFixed(2) };
  if (delta < -0.0005) return { cls: 'down', text: delta.toFixed(2) };
  return { cls: 'flat', text: '0.00' };
}

interface DeltaKv {
  cls: 'delta-up' | 'delta-down' | 'delta-flat';
  iconHref: string;
  text: string;
}

function deltaKv(delta: number | null): DeltaKv {
  if (delta == null || !isFinite(delta)) {
    return { cls: 'delta-flat', iconHref: '/static/icons.svg#minus', text: '—' };
  }
  if (delta < -0.0005) {
    return {
      cls: 'delta-down',
      iconHref: '/static/icons.svg#trending-down',
      text: '−$' + Math.abs(delta).toFixed(3),
    };
  }
  if (delta > 0.0005) {
    return {
      cls: 'delta-up',
      iconHref: '/static/icons.svg#trending-up',
      text: '+$' + delta.toFixed(3),
    };
  }
  return { cls: 'delta-flat', iconHref: '/static/icons.svg#minus', text: '$0.000' };
}

function CanonicalTrendModal({
  source,
  env,
  embedded = false,
}: {
  source: SourceName;
  // #416 — the expansion of a scoped panel stays scoped (see
  // `useScopedSnapshot`). The caller's own envelope, so an embedded body
  // describes the rows its section head counts.
  env: Envelope | null;
  embedded?: boolean;
}) {
  const isClaude = source === 'claude';
  const vocabulary = trendVocabulary(isClaude ? 'claude' : 'codex');
  const presentation = presentationTrend(env, source);
  const rows: TrendChartDatum[] = isClaude
    ? buildTrendHistoryData(env)
    // #620 S1 — no `?? 0`; see `Sparkline`'s withheld rule.
    : presentation.rows.map((row) => ({ ...row, spark_height: row.dollar_per_pct }));
  const view = embedded ? 'all' : source;
  const { accountKey } = useAccountScope(view, scopeProviderFor(view));
  const [read] = panelReadState(env, source, 'trend-history', isClaude ? null : accountKey);
  const unread = read.status === 'failed' && rows.length === 0;
  const pending = read.status === 'loading' && rows.length === 0;
  // TR-4: index of the week whose tooltip is showing (hover OR keyboard
  // focus). Declared before the empty-state early return to keep hook order
  // stable.
  const [hovered, setHovered] = useState<number | null>(null);
  // EPHEMERAL, modal-local sort override (decision 7 / finding 3). Reset to
  // null on each mount, so opening the modal never inherits or writes the
  // panel's persisted `prefs.trendSortOverride` — sorting this table by Cost
  // must NOT reorder the always-visible Trend panel underneath. Declared
  // before the empty-state early return to keep hook order stable.
  const [localSort, setLocalSort] = useState<SortOverride | null>(null);

  // Shared header extras (share-affordance) reused across the early
  // empty-state return and the main return below.
  const headerExtras = (
    <ShareIcon
      panel="trend"
      placement="modal"
      triggerId="trend-modal"
      onClick={() => dispatch(openShareModal('trend', 'trend-modal'))}
    />
  );

  const curIdx = findCurrentIndex(rows);
  const cur = rows[curIdx];
  // Issue #59: prefer the envelope's pre-computed median
  // (`trend.history_median_dpp`) so the rule lives in one place
  // (Python's `build_trend_view`). Falls back to the client-side
  // implementation when the field is missing — fixture snapshots and
  // pre-v1.9 envelopes don't carry it.
  const envMedian = isClaude ? env?.trend?.history_median_dpp : null;
  const med =
    envMedian != null && isFinite(envMedian)
      ? envMedian
      : median4NonCurrentFallback(rows, curIdx);
  const delta =
    cur && cur.dollar_per_pct != null && med != null ? cur.dollar_per_pct - med : null;
  const dkv = deltaKv(delta);

  const svgPrims = buildSparklinePrimitives(rows, curIdx, vocabulary);
  const hasUsed = rows.some((r) => r.used_pct != null && isFinite(r.used_pct));
  const N = rows.length;
  const idFor = (base: string): string => embedded ? `${base}-${source}` : base;

  // #556 S4 F8 - when this presenter is embedded under a provider heading, its
  // own section headings drop one level. Left at h3 they would be apparent
  // PEERS of the provider section that contains them, which is a worse
  // hierarchy than no heading at all.
  const SecTag = embedded ? 'h4' : 'h3';

  // Decorate rows with their chronological index (finding 2) BEFORE sorting,
  // so the "Now / W−1 / W−2" label and the `.cur` highlight follow the row's
  // identity through any sort — the map index over `tableRows` is the SORTED
  // position and would relabel rows when sorting by Cost/Used%. `applyTableSort`
  // returns the input untouched when `localSort` is null, so the default view
  // stays chronological.
  const decorated: TrendTableRow[] = rows.map((r, i) => ({ ...r, _chronoIdx: i }));
  const columns = trendColumns(vocabulary.unit);
  const tableRows = applyTableSort(decorated, columns, localSort);

  // Current $/1% hero tile — shared by the 3-tile (median present) and the
  // collapsed 2-tile (median unavailable) hero layouts.
  const heroCur = (
    <div className="m-kv kv-cur">
      <svg className="icon" aria-hidden="true">
        <use href="/static/icons.svg#dollar" />
      </svg>
      <div>
        <div className="v" id={idFor('mtr-cur')}>
          {cur && cur.dollar_per_pct != null
            ? '$' + cur.dollar_per_pct.toFixed(3)
            : <span className="m-unavailable">—</span>}
        </div>
                <div className="lbl">Current $ / 1%</div>
      </div>
    </div>
  );

  const content = (
      <section className="modal-trend" data-source={source}>
        <div className="m-chipstrip">
          <span className={`m-pill accent-amber${N === 0 ? ' m-unavailable' : ''}`} id={idFor('mtr-weeks-pill')}>
            {pending ? 'Loading history' : N === 0 ? 'History unavailable'
              : formatPeriodPill(N, vocabulary)}
          </span>
          {!isClaude && (
            <span className={`m-pill ${providerAccentClass('codex')}`}>
              Codex
            </span>
          )}
        </div>

        {read.status === 'failed' && (
          <PanelReadFailure
            source={source} noun="$/1% trend" retrying={read.retrying}
            hasRows={!unread} className="empty-state"
          />
        )}

        <div className="period-two-pane">
          <div className="period-detail-pane">
        {med != null ? (
          <div className="m-hero cols-3">
            {heroCur}
            <div className="m-kv kv-med">
              <svg className="icon" aria-hidden="true">
                <use href="/static/icons.svg#minus" />
              </svg>
              <div>
                <div className="v" id={idFor('mtr-med')}>
                  {'$' + med.toFixed(3)}
                </div>
                <div className="lbl">4-{vocabulary.unit} median</div>
              </div>
            </div>
            <div className={`m-kv kv-delta ${dkv.cls}`} id={idFor('mtr-delta-kv')}>
              <svg className="icon" aria-hidden="true">
                <use href={dkv.iconHref} />
              </svg>
              <div>
                <div className="v" id={idFor('mtr-delta')}>{dkv.text}</div>
                <div className="lbl">vs median</div>
              </div>
            </div>
          </div>
        ) : (
          /* TREND-KPI (decision 8): fewer than 4 valid non-current weeks →
             no median. Collapse cols-3 → cols-2 = [Current $/1%] + one muted
             hint tile that READS as informational ("needs 4 weeks" as the
             value, "Median" as the label) rather than an empty "—" KPI. */
          <div className="m-hero cols-2">
            {heroCur}
            <div className="m-kv kv-med kv-hint" id={idFor('mtr-med-hint')}>
              <svg className="icon" aria-hidden="true">
                <use href="/static/icons.svg#minus" />
              </svg>
              <div>
                <div className="v">{unread || pending ? '—' : `needs 4 ${vocabulary.plural}`}</div>
                <div className="lbl">Median</div>
              </div>
            </div>
          </div>
        )}

        <SecTag className="m-sec sec-spark">
          <svg className="icon" aria-hidden="true">
            <use href="/static/icons.svg#trending-down" />
          </svg>
          {N > 0 ? `${N}-${vocabulary.unit}` : vocabulary.detail} history · $/1%
          <span className={'mtr-legend' + (hasUsed ? '' : ' legend-no-used')} aria-hidden="true">
            <span className="sw sw-dpp" />
            <span className="sw-lbl">$/1%</span>
            <><span className="sw sw-used" /><span className="sw-lbl">used %</span></>
          </span>
        </SecTag>
        <div className="mtr-sparkhero">
          <svg
            id={idFor('mtr-svg')}
            viewBox="0 0 600 140"
            preserveAspectRatio="none"
            role="group"
            aria-label={unread || pending
              ? `$ per 1% history ${unread ? 'unavailable' : 'loading'}`
              : `$ per 1% over the last ${trendUnitCount(N, vocabulary)}, with the used % line overlaid`}
          >
            {svgPrims.map((p) => {
              const { el, attrs, text, key } = p;
              // Convert "class" to "className" for JSX
              const jsxAttrs: Record<string, string | number> = {};
              for (const k in attrs) {
                jsxAttrs[k === 'class' ? 'className' : k] = attrs[k];
              }
              if (el === 'line')
                return <line key={key} {...(jsxAttrs as React.SVGProps<SVGLineElement>)} />;
              if (el === 'polyline')
                return (
                  <polyline
                    key={key}
                    {...(jsxAttrs as React.SVGProps<SVGPolylineElement>)}
                  />
                );
              if (el === 'circle')
                return <circle key={key} {...(jsxAttrs as React.SVGProps<SVGCircleElement>)} />;
              return (
                <text key={key} {...(jsxAttrs as React.SVGProps<SVGTextElement>)}>
                  {text}
                </text>
              );
            })}
            {/* TR-4: one transparent per-week hit-target. Hover OR keyboard
                focus reveals that week's exact $/1% + used %. */}
            {rows.map((r, i) => {
              const hitW = N > 1 ? SPARK_INNER_W / (N - 1) : SPARK_INNER_W;
              const k = N - 1 - i;
              const usedTxt =
                r.used_pct != null && isFinite(r.used_pct)
                  ? Math.round(r.used_pct) + '% used'
                  : 'used —';
              const dppTxt =
                r.dollar_per_pct != null && isFinite(r.dollar_per_pct)
                  ? '$' + r.dollar_per_pct.toFixed(2) + ' / 1%'
                  : '$— / 1%';
              return (
                <rect
                  key={`hit-${i}`}
                  className="mtr-hit"
                  data-testid="mtr-hit"
                  x={sparkXi(i, N) - hitW / 2}
                  y={SPARK_PAD.top}
                  width={hitW}
                  height={SPARK_INNER_H}
                  tabIndex={0}
                  role="button"
                  aria-label={`${trendRelativeLabel(r.label, k, vocabulary)}: ${dppTxt}, ${usedTxt}`}
                  onMouseEnter={() => setHovered(i)}
                  onFocus={() => setHovered(i)}
                  onMouseLeave={() => setHovered(null)}
                  onBlur={() => setHovered(null)}
                />
              );
            })}
          </svg>
          {pending && <PanelSkeleton />}
          {N === 0 && !unread && !pending && <div className="empty-state m-unavailable" id={idFor('mtr-empty')}>No history data is available for this source yet.</div>}
          {hovered != null && rows[hovered]
            ? (() => {
                const r = rows[hovered];
                const k = N - 1 - hovered;
                const leftPct = Math.min(
                  92,
                  Math.max(8, (sparkXi(hovered, N) / SPARK_W) * 100),
                );
                const dppTxt =
                  r.dollar_per_pct != null && isFinite(r.dollar_per_pct)
                    ? '$' + r.dollar_per_pct.toFixed(2) + ' / 1%'
                    : '$— / 1%';
                const usedTxt =
                  r.used_pct != null && isFinite(r.used_pct)
                    ? Math.round(r.used_pct) + '% used'
                    : 'used —';
                return (
                  <div
                    className="mtr-tip"
                    role="status"
                    style={{ left: leftPct + '%' }}
                  >
                    <span className="mtr-tip-wk">{trendRelativeLabel(r.label, k, vocabulary)}</span>
                    <span className="mtr-tip-dpp">{dppTxt}</span>
                    <span className="mtr-tip-used">{usedTxt}</span>
                  </div>
                );
              })()
            : null}
          <div className="mtr-sparkaxis" id={idFor('mtr-sparkaxis')}>
            {N > 0 ? (
              <Fragment>
                <span>{vocabulary.relativePrefix}−{N - 1}</span>
                <span>{vocabulary.relativePrefix}−{Math.floor((N - 1) / 2)}</span>
                <span>Now</span>
              </Fragment>
            ) : null}
          </div>
        </div>
          </div>{/* /period-detail-pane */}

          <div className="period-table-pane">
        <SecTag className="m-sec sec-tbl">
          <svg className="icon" aria-hidden="true">
            <use href="/static/icons.svg#hash" />
          </svg>
          {vocabulary.detail} detail
        </SecTag>
        <div className="mtr-tbl-head">
          <span className="m-pill accent-purple" id={idFor('mtr-tbl-count')}>
            {unread ? 'unavailable' : pending ? 'loading' : trendUnitCount(N, vocabulary)}
          </span>
          <span className="mtr-tbl-sub">
            current row highlighted · negative Δ = $/1% down vs prior {vocabulary.unit}
          </span>
        </div>
        <table className="m-histable" id={idFor('mtr-table')}>
          {/* Sortable header off the shared TREND_COLUMNS (Week · Cost · Used%
              · $/1% · Δ). The override is the modal-local, ephemeral `localSort`
              — NOT the panel's persisted `prefs.trendSortOverride` (decision 7).
              The <tbody> stays hand-rendered so the modal keeps its week labels,
              `.cur` highlight, and delta formatting the panel lacks. */}
          <SortableHeader
            columns={columns}
            override={localSort}
            onChange={setLocalSort}
            accentVar="--accent-amber"
          />
          <tbody id={idFor('mtr-rows')}>
            {tableRows.map((r) => {
              // finding 2: the "Now / W−1 / W−2" label keys off the row's
              // chronological identity (`_chronoIdx`), NOT its (possibly
              // sorted) render position — so sorting by Cost/Used% never
              // relabels rows.
              const k = N - 1 - r._chronoIdx;
              const wlab = trendRelativeLabel(r.label, k, vocabulary);
              const usedTxt = r.used_pct != null ? Math.round(r.used_pct) + '%' : 'Unavailable';
              const dppTxt =
                r.dollar_per_pct != null ? '$' + r.dollar_per_pct.toFixed(2) : 'Unavailable';
              const d = renderDelta(r.delta);
              return (
                <tr
                  key={r.label + '|' + r._chronoIdx}
                  className={r.is_current ? 'cur' : undefined}
                >
                  <td>
                    <PeriodAccountChips labels={r.account_labels} />
                    <span className="wlab">{wlab}</span>
                  </td>
                  <td className="num c-cost">{fmt.usd2(r.cost_usd)}</td>
                  <td className={`num usedpct${r.used_pct == null ? ' m-unavailable' : ''}`}>{usedTxt}</td>
                  <td className={`num dpp${r.dollar_per_pct == null ? ' m-unavailable' : ''}`}>{dppTxt}</td>
                  <td className={`num delta ${d.cls}`}>{d.text}</td>
                </tr>
              );
            })}
          </tbody>
        </table>
          </div>{/* /period-table-pane */}
        </div>{/* /period-two-pane */}
      </section>
  );
  if (embedded) return content;
  return (
    <Modal
      title={N > 0 ? `Trend — last ${trendUnitCount(N, vocabulary)}` : 'Trend'}
      accentClass="accent-amber"
      headerExtras={headerExtras}
      wide
      paneScroll
    >
      {content}
    </Modal>
  );
}

export function TrendModal() {
  const source = useSyncExternalStore(
    subscribeStore,
    () => getState().openModalSource ?? getState().activeSource,
  );
  const env = useScopedSnapshot(source);
  const { accountKey } = useAccountScope(source, scopeProviderFor(source));
  if (source === 'antigravity') {
    return (
      <Modal title="$/1% Trend" accentClass="accent-amber" dataSource={source}>
        <p className="ag-note">{TREND_UNAVAILABLE}</p>
      </Modal>
    );
  }
  if (source !== 'all') return <CanonicalTrendModal source={source} env={env} />;
  const presentation = presentationTrend(env, 'all');
  const headerExtras = (
    <ShareIcon
      panel="trend"
      placement="modal"
      triggerId="trend-modal"
      onClick={() => dispatch(openShareModal('trend', 'trend-modal'))}
    />
  );
  const reads = panelReadState(env, 'all', 'trend-history', accountKey);
  const failed = failedSources(reads);
  // Routed through the vocabulary rather than branching on the provider,
  // exactly as the panel's sibling head does (#750 S4 §4.1).
  const countOf = (section: (typeof presentation.sections)[number]) => {
    if (section.historyRows.length === 0) {
      if (failed.includes(section.source)) return 'unavailable';
      if (reads.some((r) => r.source === section.source && r.status === 'loading')) return 'loading';
    }
    return trendUnitCount(section.historyRows.length, trendVocabulary(section.source));
  };
  return (
    <Modal
      // #750 S4 §4.1: the SECOND composed-header site. The first was routed
      // through the vocabulary and this one was missed, so All mode rendered
      // "Claude 1 weeks · Codex 1 cycles" beside its own section labels reading
      // "1 cycle". `trendUnitCount` also fixes the plural at n=1.
      title={['Trend', ...presentation.sections.map(
        (section) => `${section.label} ${countOf(section)}`,
      )].join(' · ')}
      accentClass="accent-amber"
      headerExtras={headerExtras}
      wide
      dataSource="all"
    >
      <div className="provider-composition provider-composition--modal trend-modal-composition">
        {presentation.sections.map((section) => (
          <section
            key={section.source}
            className="provider-composition-section"
            data-provider-section={section.source}
            aria-labelledby={`trend-modal-${section.source}-heading`}
          >
            <div className="source-provider-head provider-composition-head">
              {/* #556 S4 F8 — surface-qualified id; see CacheReportModal. */}
              <h3 className="sr-only" id={`trend-modal-${section.source}-heading`}>
                {section.label} $ per 1% trend history
              </h3>
              <span className={`source-chip source-chip--${section.source}`}>{section.label}</span>
              <span className="provider-summary-label">
                {countOf(section)}
              </span>
            </div>
            <CanonicalTrendModal source={section.source} env={env} embedded />
          </section>
        ))}
        {allProviders(env).includes('antigravity') && (
          <AntigravitySection id="trend-modal" title="$ per 1% trend" modal>
            <p className="ag-note">{TREND_UNAVAILABLE}</p>
          </AntigravitySection>
        )}
      </div>
    </Modal>
  );
}
