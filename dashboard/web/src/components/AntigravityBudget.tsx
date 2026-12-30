import { useDisplayTz } from '../hooks/useDisplayTz';
import { NOT_AVAILABLE, unreadCopy } from '../lib/antigravity';
import { fmt } from '../lib/fmt';
import { SourceChip } from '../panels/sourcePanel';
import type { AntigravityBudgetStatus, Envelope } from '../types/envelope';

// #1146 — Antigravity's configured budget. Its spend is the priced part of the
// calls recorded on this Mac, so it is a lower bound, and there is no pace or
// projection to give beside it.

const VERDICT_CLASS: Record<AntigravityBudgetStatus['verdict'], string> = {
  ok: 'good', warn: 'warn', over: 'over', unknown: 'good',
};
const PERIOD: Record<AntigravityBudgetStatus['period'], string> = {
  'calendar-week': 'calendar week', 'calendar-month': 'calendar month',
};
// The wire's reason is an internal code, so the state speaks for it.
const COVERAGE: Record<AntigravityBudgetStatus['coverage']['state'], string | null> = {
  complete: null,
  partial: 'Some calls have no price or could not be counted, so the real spend is higher.',
  unproven: 'Antigravity spend could not be read completely.',
};

function Figures({ status, detailed }: { status: AntigravityBudgetStatus; detailed: boolean }) {
  const display = useDisplayTz();
  const ctx = { tz: display.resolvedTz, offsetLabel: display.offsetLabel };
  const cls = VERDICT_CLASS[status.verdict];
  const spent = status.priced_lower_bound_usd;
  return (
    <>
      <div className="budget-figures">
        <span className="budget-spend">
          {spent != null && status.coverage.state !== 'complete' && (
            <><span className="sr-only">at least </span><span aria-hidden="true">≥</span></>
          )}
          {fmt.usd2(spent)}
        </span>
        <span className="budget-of">of</span>
        <span className="budget-target">{fmt.usd2(status.amount_usd)}</span>
        <span className="budget-period-chip">{PERIOD[status.period]}</span>
      </div>
      <div className={`budget-bar is-${cls}`} role="presentation">
        <div className="budget-bar-fill" style={{ width: `${Math.min(100, Math.max(0, status.consumption_pct ?? 0))}%` }} />
      </div>
      <div className="budget-verdict-line">
        <span className="budget-consumption">{fmt.pct0(status.consumption_pct)}</span>
        {status.verdict !== 'unknown' && (
          <span className={`budget-verdict-chip is-${cls}`}>{status.verdict}</span>
        )}
      </div>
      {COVERAGE[status.coverage.state] != null && (
        <div className="provider-section-reason">{COVERAGE[status.coverage.state]}</div>
      )}
      <div className="fc-budget-foot budget-foot">
        <div className="fc-foot-line">
          <span className="fc-foot-k">Alerts</span>
          <span className="fc-foot-v">
            {!status.alerts_enabled ? 'off'
              : status.alert_thresholds.map((threshold) => `${threshold}%`).join(' · ') || '—'}
          </span>
        </div>
        {detailed && (
          <>
            <div className="fc-foot-line">
              <span className="fc-foot-k">Period</span>
              <span className="fc-foot-v">
                {fmt.datetimeShort(status.period_start_at, ctx)} → {fmt.datetimeShort(status.period_end_at, ctx)}
              </span>
            </div>
            <div className="fc-foot-line">
              <span className="fc-foot-k">Last 24 hours, pace and projection</span>
              <span className="fc-foot-v">{NOT_AVAILABLE}</span>
            </div>
          </>
        )}
      </div>
    </>
  );
}

export function AntigravityBudget({ env, detailed = false }: { env: Envelope | null; detailed?: boolean }) {
  const entry = env?.sources?.antigravity;
  const budget = entry?.data?.budget;
  const heading = `budget-${detailed ? 'modal' : 'panel'}-antigravity-heading`;
  return (
    <div
      className="source-provider-section provider-summary-card budget-provider-summary"
      data-budget-section="antigravity"
      data-surface={detailed ? 'modal' : 'panel'}
      role="region"
      aria-labelledby={heading}
    >
      <div className="source-provider-head">
        <h3 className="sr-only" id={heading}>Antigravity budget</h3>
        <SourceChip source="antigravity" />
        <strong className="budget-block-title">Budget</strong>
      </div>
      {budget?.status != null ? <Figures status={budget.status} detailed={detailed} />
        : budget?.not_configured ? (
          <div className="budget-empty">
            <p className="budget-empty-copy">No budget set.</p>
            <p className="budget-empty-hint">
              <code className="budget-empty-cmd">cctally budget set &lt;amount&gt; --vendor antigravity</code>
            </p>
          </div>
        ) : (
          <div className="provider-section-reason">
            {entry?.data?.hero == null ? unreadCopy(entry) : 'Budget status is unavailable.'}
          </div>
        )}
    </div>
  );
}
