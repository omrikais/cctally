import { useLayoutEffect, useRef, useSyncExternalStore } from 'react';
import type { FocusedClaudeWeek } from '../store/claudeWeek';
import { revalToken } from '../lib/revalToken';
import { Modal } from './Modal';
import { ShareIcon } from '../components/ShareIcon';
import { PanelReadFailure } from '../components/PanelReadFailure';
import { PanelSkeleton } from '../components/PanelSkeleton';
import { resolveVerdict } from '../lib/verdict';
import { fmt } from '../lib/fmt';
import { dispatch, getState, subscribeStore } from '../store/store';
import { openShareModal } from '../store/shareSlice';
import { sourceAccounts } from '../store/accountFocus';
import { BudgetComposition } from '../components/BudgetBlock';
import {
  codexDollarsPerPercent,
  codexForecastWindow,
  presentationCodexAccountForecasts,
  presentationForecast,
  presentationPeriodRows,
  type CodexAccountForecastRow,
  type ForecastPresentation,
  type ProviderPresentationSection,
  type ProviderReadState,
} from '../lib/dashboardPresentation';
import { AntigravityBudget } from '../components/AntigravityBudget';
import { AntigravitySection } from '../components/AntigravityPanel';
import { ForecastTable } from '../components/AntigravityQuota';
import { allProviders } from '../lib/allComposition';
import { quotaNote, unreadCopy } from '../lib/antigravity';
import type { Envelope, ForecastEnvelope, SourceName } from '../types/envelope';
import { SourceChip } from '../panels/sourcePanel';
import { providerAccentClass } from '../lib/providerAccent';
import { dollarsPerPercentQualification, dollarsPerPercentReason } from '../lib/withheldCopy';
import { basisLong, causeLong, rateChangeSummary } from '../lib/quotaCopy';
import { useDisplayTz } from '../hooks/useDisplayTz';
import { useDisplayedClaudeWeek, useForecastView } from '../hooks/useClaudeWeek';
import { envelopeNow, forecastNavigation } from '../lib/alertScope';
import { useScopedSnapshot } from '../hooks/useScopedSnapshot';
import { followAlertTarget } from '../store/followAlertTarget';


// The range bar (pills + leaders + 3-zone track + bounds) is built via
// DOM-mutating layout in a ref effect; React manages only the container
// tree above that. Each pin measures its rendered width to resolve
// overlap so the two projection pills never visually collide.

interface ExplainWeek {
  elapsed_hours?: number | null;
  remaining_hours?: number | null;
}

// #620 S1 D12 — a `cap` or `capped` forecast is a live warning state, and the
// surface that explains the week it warns about is `CurrentWeekModal`. The
// route goes through the same kernel every alert row uses, over a weekly-axis
// context built from the provider's own live window, so the forecast modal
// cannot offer a week the alert rows would refuse.
//
// Claude's live window end is `current_week.reset_at_utc`; Codex's is its
// native quota cycle's reset. A provider publishing neither has no addressable
// week, and the affordance is simply absent — there is nothing to withhold a
// reason about, because no warning was routed anywhere.
function ForecastExplain({
  env,
  source,
  verdict,
  focused,
}: {
  focused: FocusedClaudeWeek | null;
  env: Envelope | null;
  source: SourceName;
  verdict: string | null | undefined;
}) {
  const displayed = useDisplayedClaudeWeek(env);
  if (verdict !== 'cap' && verdict !== 'capped') return null;
  const nav = forecastNavigation(env, source, displayed, focused);
  if (nav == null) return null;
  if (!nav.available || nav.target == null) {
    // #620 S2 — the sentence stays; the diagnosis of this week's own window is
    // offered beside it. See the same block in `AlertFollow.tsx`.
    const explain = nav.explainTarget;
    return (
      <span className="alert-row-unresolved">
        <span className="alert-row-withheld">{nav.withheldReason}</span>
        {explain != null ? (
          <button
            type="button"
            className="alert-row-explain"
            onClick={() => followAlertTarget(explain)}
          >
            {explain.label}
          </button>
        ) : null}
      </span>
    );
  }
  const target = nav.target;
  return (
    <button
      type="button"
      className="alert-row-open mfc-explain"
      onClick={() => followAlertTarget(target)}
    >
      {target.label}
    </button>
  );
}

function fmtWeekDone(wk: ExplainWeek | null | undefined): string {
  if (!wk) return '—';
  const el = wk.elapsed_hours;
  const rm = wk.remaining_hours;
  if (el == null || rm == null) return '—';
  const total = el + rm;
  if (total <= 0) return '—';
  const pct = (el / total) * 100;
  return Math.min(100, pct).toFixed(1) + '%';
}

function clamp0_110(v: number | null | undefined): number | null {
  if (v == null || !isFinite(v)) return null;
  if (v < 0) return 0;
  if (v > 110) return 110;
  return v;
}

function pillTextFor(raw: number | null | undefined): string {
  if (raw == null || !isFinite(raw)) return '—';
  if (raw < 0) return '~' + (+raw).toFixed(1) + '%';
  return (+raw).toFixed(1) + '%';
}

// FC-1 pill-layout model. Pure (px in, layout decision out) so the
// overlap/collapse math is unit-tested without a browser. Input pins carry
// the measured pill width; the resolver either returns per-pin resolved
// x-positions (a true hard min-gap in PIXEL space — the prior percent-space
// resolver under-corrected and let the two pills still touch) OR a collapse
// signal when the two pills plus the min-gap physically cannot fit the wrap,
// in which case the effect renders one centered range pill instead.
export interface PillPin {
  kind: 'wa' | 'r24';
  pos: number;           // clamped 0..110
  raw: number;           // raw projection for pill text
  pillWidthPx: number;
}

export interface ResolvedPillPin extends PillPin {
  trueXPct: number;      // un-adjusted position (leader anchor on the track)
  resolvedXPct: number;  // overlap-resolved pill center
}

// Flat (non-discriminated) shape so callers read `collapsed`, `pins`, and
// `rangeText` without narrowing: `pins` is set iff not collapsed,
// `rangeText` iff collapsed.
export interface PillLayout {
  collapsed: boolean;
  pins?: ResolvedPillPin[];
  rangeText?: string;
}

export function resolvePillLayout(
  pins: PillPin[],
  wrapWidthPx: number,
  minGapPx = 8,
): PillLayout {
  const resolved: ResolvedPillPin[] = pins.map((p) => ({
    ...p,
    trueXPct: (p.pos / 110) * 100,
    resolvedXPct: (p.pos / 110) * 100,
  }));

  if (wrapWidthPx <= 0) {
    return { collapsed: false, pins: resolved };
  }

  // The track anchors an edge projection at 0% or 100%, but the pill is
  // centered on that anchor. Pull every pill center inward by its own half
  // width before resolving pair overlap so a lone extreme label cannot escape
  // the wrapper (and the true anchor remains available for its leader).
  for (const pin of resolved) {
    const halfWidth = Math.min(pin.pillWidthPx / 2, wrapWidthPx / 2);
    const trueX = (pin.trueXPct / 100) * wrapWidthPx;
    const containedX = Math.max(halfWidth, Math.min(wrapWidthPx - halfWidth, trueX));
    pin.resolvedXPct = (containedX / wrapWidthPx) * 100;
  }

  if (resolved.length < 2) {
    return { collapsed: false, pins: resolved };
  }

  // Collapse when the two pills + the min-gap cannot physically fit.
  const p0 = pins[0];
  const p1 = pins[1];
  const needPx = p0.pillWidthPx + minGapPx + p1.pillWidthPx;
  if (needPx > wrapWidthPx) {
    const lo = Math.min(p0.raw, p1.raw);
    const hi = Math.max(p0.raw, p1.raw);
    return { collapsed: true, rangeText: `${lo.toFixed(1)}–${hi.toFixed(1)}%` };
  }

  // Resolve in pixel space with a true hard min-gap (edge-to-edge).
  const sorted = resolved.slice().sort((a, b) => a.trueXPct - b.trueXPct);
  const a = sorted[0];
  const b = sorted[1];
  const aHalf = a.pillWidthPx / 2;
  const bHalf = b.pillWidthPx / 2;
  const minCenterDist = aHalf + bHalf + minGapPx;
  let ax = (a.resolvedXPct / 100) * wrapWidthPx;
  let bx = (b.resolvedXPct / 100) * wrapWidthPx;
  if (bx - ax < minCenterDist) {
    const mid = (ax + bx) / 2;
    ax = mid - minCenterDist / 2;
    bx = mid + minCenterDist / 2;
    // Clamp within [aHalf, wrap - bHalf], preserving the min gap. `needPx`
    // <= wrap guarantees the pair fits inside these bounds.
    const aMin = aHalf;
    const bMax = wrapWidthPx - bHalf;
    if (ax < aMin) {
      ax = aMin;
      bx = Math.max(bx, ax + minCenterDist);
    }
    if (bx > bMax) {
      bx = bMax;
      ax = Math.min(ax, bx - minCenterDist);
    }
    if (ax < aMin) ax = aMin;
  }
  a.resolvedXPct = (ax / wrapWidthPx) * 100;
  b.resolvedXPct = (bx / wrapWidthPx) * 100;
  return { collapsed: false, pins: resolved };
}

interface WorkPin {
  kind: 'wa' | 'r24';
  pos: number;   // clamped 0..110
  raw: number;   // raw projection for pill text
  pillEl?: HTMLElement;
}

function useRangeBar(
  wrapRef: React.RefObject<HTMLDivElement>,
  trackRef: React.RefObject<HTMLDivElement>,
  fc: ForecastEnvelope | null,
  nowPct: number | null,
  generation: string,
): void {
  // Whether the last layout collapsed to a single range pill. Read at the
  // NEXT effect's kind-cleanup so the synthetic `.mfc-pill.range` (whose
  // `data-kind="range"` is not a live projection kind) is preserved rather
  // than swept away before applyLayout re-decides.
  const collapsedRef = useRef(false);
  useLayoutEffect(() => {
    const wrapEl = wrapRef.current;
    const trackEl = trackRef.current;
    if (!wrapEl || !trackEl || !fc) return;

    const pillsEl = wrapEl.querySelector<HTMLDivElement>('.mfc-pills');
    const leadersEl = wrapEl.querySelector<SVGSVGElement>('.mfc-leaders');
    const rangeBandEl = trackEl.querySelector<HTMLDivElement>('.mfc-rangeband');
    if (!pillsEl || !leadersEl) return;

    const waProj = fc.week_avg_projection_pct;
    const r24Proj = fc.recent_24h_projection_pct;
    const wa = clamp0_110(waProj);
    const r24 = clamp0_110(r24Proj);
    const rawPins: { kind: 'wa' | 'r24'; pos: number; raw: number }[] = [];
    if (wa != null && waProj != null) rawPins.push({ kind: 'wa', pos: wa, raw: waProj });
    if (r24 != null && r24Proj != null) rawPins.push({ kind: 'r24', pos: r24, raw: r24Proj });

    // Remove chevs/pills whose kind is no longer present. The collapsed
    // range pill (data-kind="range") is preserved while collapsed.
    const wantedKinds = new Set<string>(rawPins.map((p) => p.kind));
    if (collapsedRef.current) wantedKinds.add('range');
    trackEl.querySelectorAll<HTMLElement>('.mfc-chev').forEach((el) => {
      const k = el.dataset.kind;
      if (!k || !wantedKinds.has(k)) el.remove();
    });
    pillsEl.querySelectorAll<HTMLElement>('.mfc-pill').forEach((el) => {
      const k = el.dataset.kind;
      if (!k || !wantedKinds.has(k)) el.remove();
    });

    const pins: WorkPin[] = rawPins.map((p) => ({ ...p }));

    for (const p of pins) {
      const x = (p.pos / 110) * 100;
      let chev = trackEl.querySelector<HTMLElement>(`.mfc-chev[data-kind="${p.kind}"]`);
      if (!chev) {
        chev = document.createElement('div');
        chev.className = 'mfc-chev ' + p.kind;
        chev.dataset.kind = p.kind;
        trackEl.appendChild(chev);
      }
      chev.style.left = x + '%';

      let pill = pillsEl.querySelector<HTMLElement>(`.mfc-pill[data-kind="${p.kind}"]`);
      const newText = pillTextFor(p.raw);
      if (!pill) {
        pill = document.createElement('div');
        pill.className = 'mfc-pill ' + p.kind;
        pill.dataset.kind = p.kind;
        pill.textContent = newText;
        pillsEl.appendChild(pill);
      } else if (pill.textContent !== newText) {
        pill.textContent = newText;
      }
      p.pillEl = pill;
    }

    if (rangeBandEl) {
      let show = false;
      if (pins.length === 2) {
        const xa = (pins[0].pos / 110) * 100;
        const xb = (pins[1].pos / 110) * 100;
        const lo = Math.min(xa, xb);
        const hi = Math.max(xa, xb);
        const width = hi - lo;
        if (width >= 0.5) {
          rangeBandEl.style.left = lo + '%';
          rangeBandEl.style.width = width + '%';
          show = true;
        }
      }
      rangeBandEl.hidden = !show;
    }

    // "now" marker — the current weekly used %, on the same 0–110 scale as
    // the projections. Positioned independently of the pill overlap pass
    // (it never collides with the pills, which sit above the track).
    {
      let nowEl = trackEl.querySelector<HTMLElement>('.mfc-now');
      const nowClamped = clamp0_110(nowPct);
      if (nowClamped == null) {
        if (nowEl) nowEl.remove();
      } else {
        if (!nowEl) {
          nowEl = document.createElement('div');
          nowEl.className = 'mfc-now';
          const glyph = document.createElement('span');
          glyph.className = 'mfc-now-glyph';
          glyph.textContent = '▸';
          nowEl.appendChild(glyph);
          trackEl.appendChild(nowEl);
        }
        nowEl.style.left = (nowClamped / 110) * 100 + '%';
      }
    }

    let rafHandle: number | null = null;
    const applyLayout = (): void => {
      // Bail (and stop rescheduling) if the wrap has detached — e.g. the
      // modal unmounted or the effect re-ran while a 0-width rAF was still
      // pending. Without this the rAF below would self-perpetuate on stale
      // refs (a detached node keeps reporting clientWidth === 0).
      if (!wrapEl.isConnected) return;
      for (const p of pins) {
        if (!p.pillEl || !p.pillEl.isConnected) return;
      }
      const wrapWidthPx = wrapEl.clientWidth;
      if (wrapWidthPx <= 0) {
        schedule();
        return;
      }
      const pinInputs: PillPin[] = pins.map((p) => ({
        kind: p.kind,
        pos: p.pos,
        raw: p.raw,
        pillWidthPx: p.pillEl!.getBoundingClientRect().width,
      }));
      const layout = resolvePillLayout(pinInputs, wrapWidthPx);
      collapsedRef.current = layout.collapsed;

      const chevs = trackEl.querySelectorAll<HTMLElement>('.mfc-chev');

      if (layout.collapsed) {
        // One centered range pill; per-kind pills, chevrons + leaders hide.
        for (const p of pins) p.pillEl!.style.display = 'none';
        chevs.forEach((c) => {
          c.style.display = 'none';
        });
        while (leadersEl.firstChild) leadersEl.removeChild(leadersEl.firstChild);
        let range = pillsEl.querySelector<HTMLElement>('.mfc-pill.range');
        if (!range) {
          range = document.createElement('div');
          range.className = 'mfc-pill range';
          range.dataset.kind = 'range';
          pillsEl.appendChild(range);
        }
        const rangeText = layout.rangeText ?? '';
        if (range.textContent !== rangeText) range.textContent = rangeText;
        range.style.left = '50%';
        return;
      }

      // Not collapsed — drop any range pill, restore per-kind pills + chevs.
      pillsEl
        .querySelectorAll<HTMLElement>('.mfc-pill.range')
        .forEach((el) => el.remove());
      for (const p of pins) p.pillEl!.style.display = '';
      chevs.forEach((c) => {
        c.style.display = '';
      });

      const resolved = layout.pins ?? [];
      const byKind = new Map(resolved.map((r) => [r.kind, r]));
      for (const p of pins) {
        const r = byKind.get(p.kind);
        if (r) p.pillEl!.style.left = r.resolvedXPct + '%';
      }
      // Rebuild SVG leaders each tick.
      while (leadersEl.firstChild) leadersEl.removeChild(leadersEl.firstChild);
      const SVG_NS = 'http://www.w3.org/2000/svg';
      for (const r of resolved) {
        const path = document.createElementNS(SVG_NS, 'path');
        path.setAttribute('class', r.kind);
        path.setAttribute('vector-effect', 'non-scaling-stroke');
        path.setAttribute(
          'd',
          `M ${r.resolvedXPct} 0 C ${r.resolvedXPct} 10, ${r.trueXPct} 8, ${r.trueXPct} 18`,
        );
        leadersEl.appendChild(path);
      }
    };
    function schedule(): void {
      if (rafHandle != null) cancelAnimationFrame(rafHandle);
      rafHandle = requestAnimationFrame(() => {
        rafHandle = null;
        applyLayout();
      });
    }

    applyLayout();

    // Reflow immediately on an in-place resize of the open modal, instead of
    // waiting for the next snapshot tick to re-run the effect (#257). A
    // ResizeObserver on the wrap supersets a window-resize listener (it fires
    // on any width change of the wrap). Guarded for runtimes without RO; the
    // vitest harness polyfills it (__tests__/setup.ts).
    let ro: ResizeObserver | null = null;
    if (typeof ResizeObserver !== 'undefined') {
      ro = new ResizeObserver(() => schedule());
      ro.observe(wrapEl);
    }

    return () => {
      if (rafHandle != null) cancelAnimationFrame(rafHandle);
      if (ro) ro.disconnect();
    };
  }, [wrapRef, trackRef, fc, nowPct, generation]);
}

// #416 QA P0 — the per-account Codex forecast table.
//
// A forecast is a claim about ONE quota allowance. `presentationForecast`
// resolved a single weekly window out of a per-account list, so the "All
// accounts" modal published account A's cycle bounds beside a `$ / 1%` taken
// from the MERGED weekly rows — a rate belonging to no account that exists, and
// two daily budgets derived from it. Blending is not fixable by picking a
// better representative, so the modal discloses instead: one row per account,
// every value that account's OWN server-emitted projection, nothing summed or
// averaged. Same construction as `CodexPerAccountCycleTable` (the precedent
// this deliberately mirrors) and the per-account hero strip.
function CodexPerAccountForecastTable({
  rows,
}: {
  rows: CodexAccountForecastRow[];
}) {
  return (
    <div data-testid="codex-forecast-per-account">
      <p className="mcw-ms-sub" data-testid="codex-forecast-per-account-note">
        Each account has its own quota cycle, so there is no single merged
        projection, rate or daily budget. Every row below is that
        account&rsquo;s own — pick an account chip for its full forecast.
      </p>
      <table className="m-histable mcw-table mcw-per-account-table">
        <thead>
          <tr>
            <th>Account</th>
            <th className="num">Projected @ reset</th>
            <th className="num">Current quota</th>
            <th>Confidence</th>
            <th>Verdict</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((row) => {
            const verdict = resolveVerdict(row.verdict);
            return (
              <tr
                key={row.accountKey}
                data-testid="forecast-account-row"
                data-account-key={row.accountKey}
                className={row.unattributed ? 'is-unattributed' : undefined}
              >
                <td>{row.label}</td>
                <td className={`num${row.projected == null ? ' m-unavailable' : ''}`}>
                  {fmt.pct1(row.projected)}
                </td>
                <td className={`num${row.current == null ? ' m-unavailable' : ''}`}>
                  {fmt.pct1(row.current)}
                </td>
                <td className={row.confidence == null ? 'm-unavailable' : undefined}>
                  {row.confidence ?? '—'}
                </td>
                <td>
                  {verdict ? (
                    <span className={`fc-verdict-chip is-${verdict.cls}`}>
                      <span className="fc-verdict-glyph" aria-hidden="true">
                        {verdict.glyph}
                      </span>
                      {' '}{verdict.label}
                    </span>
                  ) : (
                    <span className="m-unavailable">—</span>
                  )}
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}

// The gate is the scope chokepoint on a provider tab (decorated AND unfocused)
// and plain decoration on the combined tab, where there is no Codex chip to
// focus — identical to `ForecastPanel` and `SharedHero`.
function codexPerAccountRows(
  env: Envelope | null,
  focusedAccountKey: string | null,
): CodexAccountForecastRow[] | null {
  if (focusedAccountKey != null) return null;
  if (sourceAccounts(env?.sources?.codex ?? null) == null) return null;
  return presentationCodexAccountForecasts(env);
}

function AllForecastSection({
  section,
  read,
  perAccountRows,
  env,
  focused,
}: {
  env: Envelope | null;
  focused: FocusedClaudeWeek | null;
  read: ProviderReadState | undefined;
  section: ProviderPresentationSection<ForecastPresentation>;
  perAccountRows: CodexAccountForecastRow[] | null;
}) {
  const value = section.value;
  // The provider's own status can be `empty`, which an unread forecast is not.
  const status = value != null || read == null || read.status === 'ok' ? section.status
    : read.status === 'failed' ? 'unavailable' : 'loading';
  const verdict = perAccountRows != null ? null : resolveVerdict(value?.verdict ?? null);
  return (
    <section
      className="modal-forecast provider-composition-section"
      data-source={section.source}
      data-provider-section={section.source}
      aria-labelledby={`forecast-modal-${section.source}-heading`}
    >
      <div className="source-provider-head provider-composition-head">
        {/* #556 S4 F8 — surface-qualified id; see CacheReportModal. */}
        <h3 className="sr-only" id={`forecast-modal-${section.source}-heading`}>
          {section.label} forecast detail
        </h3>
        <SourceChip source={section.source} />
        <strong>{section.label} forecast{focused ? ` · ${focused.accountLabel}` : ''}</strong>
        {status !== 'available' && perAccountRows == null && (
          <span className="provider-section-status">{status}</span>
        )}
      </div>
      {/* #556 S4 F8 - the subsection headings below render at h4, one level
          under this section's own provider heading. AllForecastSection has no
          standalone form: it is reached only from the All composition, so the
          level is unconditional here rather than gated on an `embedded` flag.
          Left at h3 they would be apparent PEERS of the provider that contains
          them, which is a worse hierarchy than no heading at all. */}
      {read?.status === 'failed' && (
        <PanelReadFailure
          source={read.source} noun="forecast" retrying={read.retrying}
          hasRows={value != null} className="provider-section-reason"
        />
      )}
      {perAccountRows != null ? (
        <CodexPerAccountForecastTable rows={perAccountRows} />
      ) : value == null ? read?.status === 'failed' ? null : read?.status === 'loading' ? (
        <PanelSkeleton />
      ) : (
        <div className="provider-section-reason m-unavailable">{section.reason}</div>
      ) : (
        <>
          <div className="m-chipstrip">
            <span className={verdict ? `m-pill ${verdict.accent}` : 'm-pill'}>
              {verdict ? `${verdict.glyph} ${verdict.label}` : '—'}
            </span>
            {focused && <ForecastExplain env={env} source="claude"
              verdict={value.verdict} focused={focused} />}
            {section.reason && <span className="m-pill m-unavailable">{section.reason}</span>}
          </div>
          <div className="m-hero cols-2">
            <div className="m-kv kv-wa">
              <svg className="icon" aria-hidden="true"><use href="/static/icons.svg#gauge" /></svg>
              <div>
                <div className={`v${value.projected == null ? ' m-unavailable' : ''}`}>{fmt.pct1(value.projected)}</div>
                <div className="lbl">{value.primaryLabel}</div>
              </div>
            </div>
            <div className="m-kv kv-r24">
              <svg className="icon" aria-hidden="true"><use href="/static/icons.svg#zap" /></svg>
              <div>
                <div className={`v${value.recent == null ? ' m-unavailable' : ''}`}>{fmt.pct1(value.recent)}</div>
                <div className="lbl">{value.recentLabel}</div>
              </div>
            </div>
          </div>
          {value.projectionNote && <p className="mfc-rate-note">{value.projectionNote}</p>}
          <h4 className="m-sec sec-range">Range vs. caps</h4>
          <div
            className="mfc-rangewrap provider-range-summary"
            // #578 — this visual range is a named, non-landmark composition.
            // `group` exposes that relationship without adding another region
            // inside the already-labelled provider detail region.
            role="group"
            aria-label={`${section.label} projected usage against caps`}
          >
            <div className="mfc-rangetrack">
              <div className="mfc-zone safe" />
              <div className="mfc-zone warn" />
              <div className="mfc-zone over" />
              {value.projected != null && (
                <div
                  className="provider-range-marker"
                  style={{ left: `${Math.min(focused ? 110 : 100, Math.max(0, value.projected)) / 1.1}%` }}
                />
              )}
              <div className="mfc-bound b0"><div className="lbl">0%</div></div>
              <div className="mfc-bound b90"><div className="lbl">90%</div></div>
              <div className="mfc-bound b100"><div className="lbl">100%</div></div>
              <div className="mfc-bound b110"><div className="lbl">110%</div></div>
            </div>
          </div>
          {focused && <QuotaSection env={focused} embedded />}
          <h4 className="m-sec sec-rates">Provider-native projection</h4>
          <div className="mfc-kvgrid">
            <div className="mfc-krow"><span className="l">Projected</span><span className="v v-cyan">{fmt.pct1(value.projected)}</span></div>
            <div className="mfc-krow"><span className="l">Current / recent</span><span className="v v-green">{fmt.pct1(value.recent)}</span></div>
          </div>
          {/* #556 S5 Unit 2 review F17 — named per provider, because each half
              of the old title named something the other provider's footer does
              not carry. Claude's footer is two per-day figures measured against
              the 100% and 90% QUOTA caps, which are a different quantity from
              the configured budget the block below now renders; Codex's only
              remaining line is `Confidence`, since §4.7 moved `Budget pace` to
              that block. */}
          <h4 className="m-sec sec-bud">
            {section.source === 'claude'
              ? 'Daily budgets to the quota caps'
              : 'Forecast confidence'}
          </h4>
          <div className="mfc-kvgrid mfc-kvgrid-single">
            {value.foot.map((line) => (
              <div className="mfc-krow" key={line.label}>
                <span className="l">{line.label}</span>
                <span className={`v${line.value === '—' || line.value === 'unavailable' ? ' m-unavailable' : ''}`}>{line.value}</span>
              </div>
            ))}
          </div>
          {value.budgetNote && <p className="mfc-rate-note">{value.budgetNote}</p>}
        </>
      )}
    </section>
  );
}

function AntigravityForecastDetail({ env }: { env: Envelope | null }) {
  const entry = env?.sources?.antigravity;
  const quota = entry?.data?.quota;
  if (quota == null) return <p className="ag-note">{unreadCopy(entry)}</p>;
  const nowMs = envelopeNow(env).getTime();
  const note = quotaNote(quota, nowMs);
  return (
    <>
      {note != null && <p className="provider-section-reason">{note}</p>}
      <ForecastTable quota={quota} nowMs={nowMs} />
      <p className="ag-note">Each pool and window is projected on its own. They are never added up.</p>
    </>
  );
}

function AntigravityForecastModal() {
  const env = useScopedSnapshot('antigravity');
  return (
    <Modal
      title="Forecast"
      accentClass="accent-purple"
      dataSource="antigravity"
      headerExtras={(
        <ShareIcon
          panel="forecast"
          placement="modal"
          triggerId="forecast-modal"
          onClick={() => dispatch(openShareModal('forecast', 'forecast-modal'))}
        />
      )}
    >
      <div className="ag-modal">
        <AntigravityForecastDetail env={env} />
        <AntigravityBudget env={env} detailed />
      </div>
    </Modal>
  );
}

function AllForecastModal() {
  const { env, composition, scope, reads, canShare, focused } = useForecastView('all');
  const antigravity = allProviders(env).includes('antigravity');
  // #556 S5 §5.8 — All DOES have a Codex account chip now, so the gate is the
  // same one the Codex tab uses: decorated AND unfocused. Under a focus the
  // per-account table gives way to that account's own canonical detail, which
  // is what the row's `filters every panel` qualifier states.
  const perAccountRows = codexPerAccountRows(env, scope.accountKey);
  const headerExtras = canShare && (
    <ShareIcon
      panel="forecast"
      placement="modal"
      triggerId="forecast-modal"
      onClick={() => dispatch(openShareModal('forecast', 'forecast-modal'))}
    />
  );
  return (
    <Modal title="Forecast — by provider" accentClass="accent-purple" headerExtras={headerExtras}>
      {/* #556 S5 §4.2 — forecast sections first, then the budget sections, so
          the two budget cards are adjacent. The modal body stays a plain block
          scroller: it renders no `.period-two-pane`, so it must NOT start
          passing `paneScroll`. */}
      <div className="provider-composition provider-composition--modal" aria-label={`${antigravity ? 'Claude, Codex and Antigravity' : 'Claude and Codex'} forecast reports`}>
        {composition.sections.map((section) => (
          <AllForecastSection
            key={section.source}
            section={section}
            env={env}
            focused={section.source === 'claude' ? focused : null}
            read={reads.find((read) => read.source === section.source)}
            perAccountRows={section.source === 'codex' ? perAccountRows : null}
          />
        ))}
        <BudgetComposition env={env} selection="all" surface="modal" />
        {antigravity && (
          <>
            <AntigravitySection id="forecast-modal" title="forecast" modal><AntigravityForecastDetail env={env} /></AntigravitySection>
            <AntigravityBudget env={env} detailed />
          </>
        )}
      </div>
    </Modal>
  );
}

// #661 S2 section 10 — the quota model's own view of this week, and the ONLY
// place the observed-minus-modelled difference appears.
//
// It stays out of the headline, the status line, `doctor`, project
// normalization and every dollar figure. Here it is labelled strictly as what
// it is: the observed meter minus the modelled local quota, with the sentence
// saying it does not identify or estimate usage from another machine.
//
// Renders nothing at all when the server published no quota object — every
// server predating this session. The object is Claude's on every source, so the
// Codex modal does not mount this (#1222).
export function QuotaSection({ env, embedded }: {
  env: Pick<Envelope, 'forecast'> | null;
  embedded?: boolean;
}): JSX.Element | null {
  const Heading = embedded ? 'h4' : 'h3';
  const display = useDisplayTz();
  const ctx = { tz: display.resolvedTz, offsetLabel: display.offsetLabel };
  const quota = env?.forecast?.quota ?? null;
  if (quota == null) return null;
  const basisLabel = basisLong(quota.basis_presentation, quota.basis);
  const rateChange = quota.rate_change;
  const rateSummary = rateChangeSummary(
    rateChange?.previous_units_per_point, rateChange?.new_units_per_point,
  );
  const residual = quota.observed_minus_modelled_pct;
  return (
    <>
      <Heading className="m-sec sec-quota">
        <svg className="icon" aria-hidden="true">
          <use href="/static/icons.svg#activity" />
        </svg>
        Quota model
      </Heading>
      <div className="mfc-kvgrid" data-testid="mfc-quota">
        <div className="mfc-krow">
          <span className="l">basis</span>
          <span className="v" id="mfc-quota-basis">{basisLabel}</span>
        </div>
        <div className="mfc-krow">
          <span className="l">modelled consumption</span>
          <span className={`v${quota.calibrated_consumption_pct == null ? ' m-unavailable' : ''}`}>
            {fmt.pct1(quota.calibrated_consumption_pct)}
          </span>
        </div>
        <div className="mfc-krow">
          <span className="l">modelled headroom</span>
          <span className={`v${quota.calibrated_headroom_pct == null ? ' m-unavailable' : ''}`}>
            {fmt.pct1(quota.calibrated_headroom_pct)}
          </span>
        </div>
        <div className="mfc-krow">
          <span className="l">meter reading covers</span>
          <span className="v">
            {quota.corrected_interval == null
              ? '—'
              : quota.corrected_interval.hi == null
                ? `${fmt.pct1(quota.corrected_interval.lo)} or more`
                : `${fmt.pct1(quota.corrected_interval.lo)} – ${fmt.pct1(quota.corrected_interval.hi)}`}
          </span>
        </div>
      </div>
      {/* Both cause fields, and they answer DIFFERENT questions: `code` is why
          a projection was withheld, `calibration_code` is why the calibrated
          basis was not reached. Falling back to the meter is not a
          withholding, so one line cannot carry both. */}
      {quota.code && (
        <p className="mfc-rate-note" data-testid="mfc-quota-code">
          {causeLong(quota.code_presentation, quota.code)}
        </p>
      )}
      {quota.calibration_code && (
        <p className="mfc-rate-note" data-testid="mfc-quota-calibration-code">
          The calibrated model was not used: {causeLong(
            quota.calibration_code_presentation, quota.calibration_code)}.
        </p>
      )}
      {rateChange?.active === true && (
        <p className="mfc-rate-note" data-testid="mfc-quota-rate-change">
          The provider changed its metering rate
          {rateChange.effective_from
            ? ` effective ${fmt.dateShort(rateChange.effective_from, ctx)}`
            : ''}
          {rateSummary ? `: ${rateSummary}` : ''}. This is the provider&rsquo;s
          behaviour, not a cctally malfunction.
        </p>
      )}
      {residual != null && (
        <p className="mfc-rate-note" data-testid="mfc-quota-residual">
          Observed meter minus modelled local quota:{' '}
          <span className="num">{residual >= 0 ? '+' : ''}{residual.toFixed(2)}</span>{' '}
          points, as measured. This is a difference between two quantities, not
          an identification or an estimate of usage from another machine.
        </p>
      )}
    </>
  );
}

function CanonicalForecastModal({ source }: { source: 'claude' | 'codex' }) {
  // #416 — the expansion of a scoped panel stays scoped (see `useScopedSnapshot`).
  const { env, focused, composition, scope, reads: [read], canShare } = useForecastView(source);
  const isClaude = source === 'claude';
  // #416 QA P0 — "All accounts" on a decorated Codex provider. Resolved BEFORE
  // any of the derivations below, all of which mix a single representative
  // window with merged weekly rows.
  const perAccountRows = isClaude
    ? null
    : codexPerAccountRows(env, scope.accountKey);
  const presented = presentationForecast(env, source, focused);
  const codexData = env?.sources?.codex?.data;
  const {
    selection: weeklySelection, history: nativeHistory, live: nativeLive,
  } = codexForecastWindow(codexData?.quota);
  const nativeForecast = nativeHistory?.forecast;
  // #416 QA P3-1 — the sibling read of the same already-reset window. The
  // retained `forecast.rate_percent_per_hour` is RENDERED twice (under the
  // projection and as the "Quota rate" row), so a dead-window account printed a
  // real %/h for a window that no longer exists, right beside a `—` current
  // quota. `nativeBudget100/90` already self-blank (`remaining_seconds` is 0),
  // so the rate was the only leak. `env` is the SCOPED envelope, so under focus
  // this reads the account's own child — the same subtree `nativeHistory` came
  // from, which is what keeps the shared-root collision (P2-1) out of here.
  const nativeRate = nativeLive ? nativeForecast?.rate_percent_per_hour ?? null : null;
  const nativeRemainingHours = nativeForecast?.remaining_seconds == null
    ? null
    : nativeForecast.remaining_seconds / 3600;
  const nativeElapsedHours = nativeHistory?.window_minutes == null || nativeRemainingHours == null
    ? null
    : Math.max(0, nativeHistory.window_minutes / 60 - nativeRemainingHours);
  const nativeCurrentPercent = nativeHistory?.current_percent ?? null;
  // #1222 — the first weekly period by label can belong to another window, so a
  // resolved window is priced the way the hero prices it.
  const nativeDollarsPerPercent = (() => {
    if (weeklySelection.kind === 'none') return null;
    if (weeklySelection.kind === 'legacy') {
      return presentationPeriodRows(env, 'codex', 'weekly')[0]?.dollar_per_pct ?? null;
    }
    const { active } = weeklySelection;
    return codexDollarsPerPercent(codexData, active.current_percent, active);
  })();
  const nativeRemainingDays = nativeRemainingHours == null ? null : nativeRemainingHours / 24;
  const nativeBudget100 = nativeDollarsPerPercent == null || nativeCurrentPercent == null || !nativeRemainingDays
    ? null
    : Math.max(0, 100 - nativeCurrentPercent) * nativeDollarsPerPercent / nativeRemainingDays;
  const nativeBudget90 = nativeDollarsPerPercent == null || nativeCurrentPercent == null || !nativeRemainingDays
    ? null
    : Math.max(0, 90 - nativeCurrentPercent) * nativeDollarsPerPercent / nativeRemainingDays;
  const fc: ForecastEnvelope | null = isClaude
    ? (focused ?? env)?.forecast ?? null
    : {
        verdict: presented.verdict ?? 'ok',
        week_avg_projection_pct: presented.projected,
        recent_24h_projection_pct: presented.recent,
        budget_100_per_day_usd: nativeBudget100,
        budget_90_per_day_usd: nativeBudget90,
        confidence: nativeForecast?.confidence === 'high' ? 'high' : 'unknown',
        confidence_score: 0,
        explain: {
          rates: {
            dollars_per_percent: nativeDollarsPerPercent,
            week_average_pct_per_hour: nativeRate,
            recent_24h_pct_per_hour: null,
          },
          week: { elapsed_hours: nativeElapsedHours, remaining_hours: nativeRemainingHours },
        },
      };
  const explain = (fc?.explain ?? null) as
    | {
        rates?: {
          dollars_per_percent?: number | null;
          // #620 S1 D5 — the companion cause code the server already publishes
          // beside a withheld rate. Typed as a bare `string`, per the #556
          // client contract: the server owns the closed set, the client renders
          // a known code specifically and everything else through a required
          // fallback.
          dollars_per_percent_source?: string | null;
          week_average_pct_per_hour?: number | null;
          recent_24h_pct_per_hour?: number | null;
        };
        week?: ExplainWeek;
      }
    | null;
  const wrapRef = useRef<HTMLDivElement>(null);
  const trackRef = useRef<HTMLDivElement>(null);
  // Only the unfocused Claude graph can use the owner's header.
  const nowPct = focused
    ? focused.currentWeek?.used_pct ?? null
    : isClaude ? env?.header?.used_pct ?? env?.current_week?.used_pct ?? null : presented.recent;
  // A new graph owns its imperative pills, markers and leaders. Replacing
  // the wrapper also removes them when the next frame has no forecast.
  const generation = focused
    ? JSON.stringify([focused.accountKey, revalToken(env), !!fc])
    : source;
  useRangeBar(wrapRef, trackRef, fc, nowPct, generation);

  const headerExtras = canShare && (
    <ShareIcon
      panel="forecast"
      placement="modal"
      triggerId="forecast-modal"
      onClick={() => dispatch(openShareModal('forecast', 'forecast-modal'))}
    />
  );

  const vinfo = resolveVerdict(isClaude ? fc?.verdict : presented.verdict);
  const verdictCls = vinfo ? `m-pill ${vinfo.accent}` : 'm-pill';
  const verdictText = vinfo ? `${vinfo.glyph} ${vinfo.label}` : '—';

  let confCls = 'm-pill';
  let confText = '—';
  let confHidden = true;
  if (fc?.confidence === 'high') {
    confCls = 'm-pill accent-blue';
    confText = 'high confidence';
    confHidden = false;
  } else if (fc?.confidence === 'low') {
    confCls = 'm-pill accent-red';
    confText = 'low confidence';
    confHidden = false;
  }

  const rates = explain?.rates;
  const week = explain?.week;

  // Every derivation above mixes ONE representative window with the MERGED
  // weekly rows, so under "All accounts" the whole canonical body is replaced
  // rather than selectively blanked: `$ / 1%`, `cycle done`, `elapsed`,
  // `remaining` and the two daily budgets were each a different account's fact
  // or a rate belonging to none. Hooks above stay unconditional; only the
  // rendered tree branches.
  if (perAccountRows != null) {
    return (
      <Modal
        title="Forecast — per account"
        accentClass="accent-purple"
        headerExtras={headerExtras}
      >
        <section
          className="modal-forecast"
          data-source={source}
          data-per-account=""
        >
          <div className="m-chipstrip" id="mfc-chips">
            <span className="m-pill accent-purple">All accounts</span>
            <span className={`m-pill ${providerAccentClass('codex')}`}>Codex native quota</span>
          </div>
          <CodexPerAccountForecastTable rows={perAccountRows} />
        </section>
        <div className="provider-composition provider-composition--modal">
          <BudgetComposition env={env} selection={source} surface="modal" />
        </div>
      </Modal>
    );
  }

  const absent = isClaude ? !fc : nativeForecast == null;
  return (
    <Modal
      title="Forecast — explain"
      accentClass="accent-purple"
      headerExtras={headerExtras}
    >
      <section className="modal-forecast" data-source={source}>
        <div className="m-chipstrip" id="mfc-chips">
          <span className={verdictCls} id="mfc-verdict">
            {verdictText}
          </span>
          <span className={confCls} id="mfc-confidence" hidden={confHidden}>
            {confText}
          </span>
          {focused && <span className="m-pill">{focused.accountLabel}</span>}
          <ForecastExplain
            env={env}
            focused={focused}
            source={source}
            verdict={isClaude ? fc?.verdict : presented.verdict}
          />
          {!isClaude && (
            <span className={`m-pill ${providerAccentClass('codex')}`}>
              Codex native quota
            </span>
          )}
          {absent && !focused && read.status === 'ok' && (
            <span className="m-pill m-unavailable">Forecast unavailable</span>
          )}
        </div>
        {read.status === 'failed' && (
          <PanelReadFailure
            source={source} noun="forecast" retrying={read.retrying}
            hasRows={!absent} className="provider-section-reason"
          />
        )}
        {focused && read.status === 'ok' && composition.sections[0]?.reason && (
          <div className="provider-section-reason">{composition.sections[0].reason}</div>
        )}
        {absent && read.status === 'loading' && <PanelSkeleton lines={1} />}

        <div className="m-hero cols-2">
          <div className="m-kv kv-wa">
            <svg className="icon" aria-hidden="true">
              <use href="/static/icons.svg#gauge" />
            </svg>
            <div>
              <div className={`v${fc?.week_avg_projection_pct == null && !isClaude ? ' m-unavailable' : ''}`} id="mfc-wa-pct">{fmt.pct1(fc?.week_avg_projection_pct)}</div>
              <div className="lbl">{isClaude && !focused ? 'Week-avg projection' : presented.primaryLabel}</div>
              <div className="sub" id="mfc-wa-sub">
                {fmt.ratePctPerHour(rates?.week_average_pct_per_hour)}
              </div>
            </div>
          </div>
          <div className="m-kv kv-r24">
            <svg className="icon" aria-hidden="true">
              <use href="/static/icons.svg#zap" />
            </svg>
            <div>
              <div className={`v${fc?.recent_24h_projection_pct == null && !isClaude ? ' m-unavailable' : ''}`} id="mfc-r24-pct">{fmt.pct1(fc?.recent_24h_projection_pct)}</div>
              <div className="lbl">{isClaude ? 'Recent-24h projection' : presented.recentLabel}</div>
              <div className="sub" id="mfc-r24-sub">
                {fmt.ratePctPerHour(rates?.recent_24h_pct_per_hour)}
              </div>
            </div>
          </div>
        </div>

        {presented.projectionNote && <p className="mfc-rate-note">{presented.projectionNote}</p>}
        {isClaude ? <QuotaSection env={focused ?? env} /> : null}

        <h3 className="m-sec sec-range">
          <svg className="icon" aria-hidden="true">
            <use href="/static/icons.svg#bar-chart" />
          </svg>
          Range vs. caps
        </h3>
        {/* Legend — swatch colors MUST match the rendered pill/chev colors
            (week-avg is blue, recent-24h is amber throughout the modal). */}
        <div className="mfc-legend" id="mfc-legend">
          <span className="mfc-leg-item">
            <span className="mfc-leg-sw wa" />
            {isClaude && !focused ? 'week-avg' : 'projected'}
          </span>
          <span className="mfc-leg-item">
            <span className="mfc-leg-sw r24" />
            {isClaude ? 'recent-24h' : 'current'}
          </span>
          <span className="mfc-leg-item">
            <span className="mfc-leg-now">▸</span>
            now
          </span>
        </div>
        <div className="mfc-rangewrap" id="mfc-rangewrap" key={generation} ref={wrapRef}>
          <div className="mfc-pills" id="mfc-pills" />
          <svg
            className="mfc-leaders"
            id="mfc-leaders"
            viewBox="0 0 100 18"
            preserveAspectRatio="none"
            aria-hidden="true"
          />
          <div className="mfc-rangetrack" id="mfc-rangetrack" ref={trackRef}>
            <div className="mfc-zone safe" />
            <div className="mfc-zone warn" />
            <div className="mfc-zone over" />
            <div className="mfc-rangeband" id="mfc-rangeband" hidden />
            <div className="mfc-bound b0">
              <div className="lbl">0%</div>
            </div>
            <div className="mfc-bound b90">
              <div className="lbl">90%</div>
            </div>
            <div className="mfc-bound b100">
              <div className="lbl">100%</div>
            </div>
            <div className="mfc-bound b110">
              <div className="lbl">110%</div>
            </div>
          </div>
        </div>

        <h3 className="m-sec sec-rates">
          <svg className="icon" aria-hidden="true">
            <use href="/static/icons.svg#activity" />
          </svg>
          Rates
        </h3>
        <div className="mfc-kvgrid">
          <div className="mfc-krow">
            <span className="l">$ / 1%</span>
            <span className={`v v-cyan${rates?.dollars_per_percent == null ? ' m-unavailable' : ''}`} id="mfc-dpp">
              {fmt.usd3(rates?.dollars_per_percent)}
            </span>
          </div>
          {!isClaude && <div className="mfc-krow">
            <span className="l">Quota rate</span>
            <span className={`v v-cyan${rates?.week_average_pct_per_hour == null ? ' m-unavailable' : ''}`}>
              {fmt.ratePctPerHour(rates?.week_average_pct_per_hour)}
            </span>
          </div>}
          <div className="mfc-krow">
            <span className="l">{isClaude ? 'week done' : 'cycle done'}</span>
            <span className="v v-green" id="mfc-wkdone">{fmtWeekDone(week)}</span>
          </div>
          <div className="mfc-krow">
            <span className="l">elapsed</span>
            <span className="v v-green" id="mfc-elapsed">{fmt.hours1(week?.elapsed_hours)}</span>
          </div>
          <div className="mfc-krow">
            <span className="l">remaining</span>
            <span className="v" id="mfc-remain">{fmt.hours1(week?.remaining_hours)}</span>
          </div>
        </div>
        {/* #620 S1 D5 — a withheld `$ / 1%` used to render as a bare dash, which
            reads the same as a transport failure. The rate's own cause code
            says why, so the modal states it. Outside the two-column
            `.mfc-kvgrid` deliberately: a note inside it would take a grid cell
            and shift every following row across the columns. */}
        {(!focused || fc) && rates?.dollars_per_percent == null && (
          <p className="mfc-rate-note">
            {dollarsPerPercentReason(rates?.dollars_per_percent_source)}
          </p>
        )}
        {/* #661 S2 (Stage C review, F11) — the same note slot for a rate that
            IS published but qualified. `dollarsPerPercentReason` fires only on
            a null rate, and both qualified source labels accompany a non-null
            one, so a drift-reduced or unverified rate reached this modal with
            no qualification at all. */}
        {rates?.dollars_per_percent != null
          && dollarsPerPercentQualification(rates?.dollars_per_percent_source) && (
          <p className="mfc-rate-note" data-testid="mfc-rate-qualification">
            {dollarsPerPercentQualification(rates?.dollars_per_percent_source)}
          </p>
        )}

        <h3 className="m-sec sec-bud">
          <svg className="icon" aria-hidden="true">
            <use href="/static/icons.svg#dollar" />
          </svg>
          Daily budgets to stay under
        </h3>
        <div className="mfc-kvgrid mfc-kvgrid-single">
          <div className="mfc-krow">
            <span className="l">@ 100% cap</span>
            <span className={`v v-magenta${fc?.budget_100_per_day_usd == null ? ' m-unavailable' : ''}`} id="mfc-bud100">
              {fmt.usd2PerDay(fc?.budget_100_per_day_usd)}
            </span>
          </div>
          <div className="mfc-krow">
            <span className="l">@ 90% cap</span>
            <span className={`v v-amber${fc?.budget_90_per_day_usd == null ? ' m-unavailable' : ''}`} id="mfc-bud90">
              {fmt.usd2PerDay(fc?.budget_90_per_day_usd)}
            </span>
          </div>
        </div>
        {presented.budgetNote && rates?.dollars_per_percent != null && (
          <p className="mfc-rate-note">{presented.budgetNote}</p>
        )}
      </section>
      {/* The two rows above are QUOTA-CEILING daily allowances derived from the
          projection; the block below is the CONFIGURED budget the user set.
          Different quantities, different verdict vocabularies (§4.5), so they
          are adjacent rather than merged. */}
      <div className="provider-composition provider-composition--modal">
        <BudgetComposition env={env} selection={source} surface="modal" />
      </div>
    </Modal>
  );
}

export function ForecastModal() {
  const source = useSyncExternalStore(
    subscribeStore,
    () => getState().openModalSource ?? getState().activeSource,
  );
  if (source === 'all') return <AllForecastModal />;
  if (source === 'antigravity') return <AntigravityForecastModal />;
  return <CanonicalForecastModal source={source} />;
}
