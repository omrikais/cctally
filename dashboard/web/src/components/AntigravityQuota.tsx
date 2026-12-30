import { useDisplayTz } from '../hooks/useDisplayTz';
import {
  countdown, forecastOf, forecastProblem, identityLabel, POOL_LABEL, POOLS, quotaNote, resetText, windowOf,
  windowProblem,
} from '../lib/antigravity';
import { fmt, type FmtCtx } from '../lib/fmt';
import type { AntigravityMilestoneSet, AntigravityQuotaDomain, AntigravityQuotaForecast } from '../types/envelope';

// #1146 — Antigravity's quota, drawn once for the panel, the modals and the All
// view. One row is one pool's one window of one account. No row is ever added
// to, averaged with or compared against another.

function useCtx(): FmtCtx {
  const display = useDisplayTz();
  return { tz: display.resolvedTz, offsetLabel: display.offsetLabel };
}

export function windowName(minutes: 300 | 10080): string {
  return minutes === 300 ? '5-hour' : 'week';
}

function projectionClass(forecast: AntigravityQuotaForecast): string {
  const projected = forecast.projected_percent ?? 0;
  return projected >= 100 ? 'is-over' : projected >= 90 ? 'is-warn' : 'is-good';
}

/** The panel's figures: each pool's week, with its 5-hour window under it. */
export function QuotaForecasts({ quota, nowMs }: { quota: AntigravityQuotaDomain; nowMs: number }) {
  const note = quotaNote(quota, nowMs);
  return (
    <>
      {quota.sets.map((set) => (
        <div key={set.key}>
          {quota.sets.length > 1 && set.label != null && <div className="provider-summary-label">{set.label}</div>}
          <div className="provider-summary-kpis">
            {POOLS.map((pool) => {
              const week = forecastOf(quota, windowOf(set, pool, 10080));
              const fiveHour = forecastOf(quota, windowOf(set, pool, 300));
              const problem = forecastProblem(week);
              return (
                <div key={pool}>
                  <span className="provider-summary-label">{POOL_LABEL[pool]} · week @ reset</span>
                  {problem == null
                    ? (
                      <strong className={`provider-summary-value ${projectionClass(week!)}`}>
                        {fmt.pct1(week!.projected_percent)}
                      </strong>
                    )
                    : <strong className="provider-summary-value ag-problem">{problem}</strong>}
                  {fiveHour != null && forecastProblem(fiveHour) == null && (
                    <span className="provider-summary-label">
                      5-hour {fmt.pct1(fiveHour.projected_percent)}
                    </span>
                  )}
                </div>
              );
            })}
          </div>
        </div>
      ))}
      {note != null && <div className="provider-section-reason">{note}</div>}
    </>
  );
}

export function ForecastTable({ quota, nowMs }: { quota: AntigravityQuotaDomain; nowMs: number }) {
  if (quota.forecasts.length === 0) return null;
  return (
    <div className="ag-table-wrap">
      <table className="ag-table ag-table--stack" aria-label="Quota forecasts">
        <thead>
          <tr>
            <th>Quota pool</th><th className="num">Now</th><th className="num">At reset</th>
            <th className="num">Per hour</th><th className="num">Resets in</th><th>Confidence</th>
          </tr>
        </thead>
        <tbody>
          {quota.forecasts.map((row) => {
            const problem = forecastProblem(row);
            const label = identityLabel(quota, row);
            return (
              <tr key={`${row.key}:${row.account_key ?? ''}`}>
                <td>{POOL_LABEL[row.pool_id]} · {windowName(row.window_minutes)}{label && ` · ${label}`}</td>
                <td className="num" data-label="Now">{fmt.pct1(row.current_percent)}</td>
                <td className={problem == null ? `num ${projectionClass(row)}` : 'num'} data-label="At reset">
                  {problem == null ? fmt.pct1(row.projected_percent) : '—'}
                </td>
                <td className="num" data-label="Per hour">
                  {problem == null && row.rate_percent_per_hour != null
                    ? `${row.rate_percent_per_hour.toFixed(2)}%` : '—'}
                </td>
                <td className="num" data-label="Resets in">
                  {row.resets_at == null ? '—'
                    : countdown(Math.max(0, (Date.parse(row.resets_at) - nowMs) / 1000))}
                </td>
                <td data-label="Confidence">{problem ?? row.confidence ?? '—'}</td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}

/** Every window with its current value and the last reading behind it. An ended
 *  cycle has no current value; its reading stays, with the time it was taken. */
export function WindowsTable({ quota, nowMs }: { quota: AntigravityQuotaDomain; nowMs: number }) {
  const ctx = useCtx();
  const note = quotaNote(quota, nowMs);
  return (
    <>
      {note != null && <p className="provider-section-reason">{note}</p>}
      {quota.sets.length > 0 && (
        <div className="ag-table-wrap">
          <table className="ag-table ag-table--stack" aria-label="Quota windows">
            <thead>
              <tr>
                <th>Quota pool</th><th className="num">Used</th><th className="num">Resets</th>
                <th>Last reading</th>
              </tr>
            </thead>
            <tbody>
              {quota.sets.flatMap((set) => set.windows.map((window) => {
                const problem = windowProblem(window);
                const reset = resetText(window, nowMs);
                const reading = window.reading;
                return (
                  <tr key={`${set.key}:${window.key}`}>
                    <td>
                      {POOL_LABEL[window.pool_id]} · {windowName(window.window_minutes)}
                      {quota.sets.length > 1 && set.label != null && ` · ${set.label}`}
                    </td>
                    <td className="num" data-label="Used">{fmt.pct1(window.used_percent)}</td>
                    <td className="num" data-label="Resets">
                      {problem ?? (window.resets_at == null
                        ? 'Unclear' : `${fmt.datetimeShort(window.resets_at, ctx)} (${reset!.value})`)}
                    </td>
                    <td data-label="Last reading">
                      {reading == null ? '—'
                        : `${fmt.pct1(reading.used_percent)} at ${fmt.datetimeShort(reading.captured_at, ctx)}`}
                    </td>
                  </tr>
                );
              }))}
            </tbody>
          </table>
        </div>
      )}
    </>
  );
}

/** When each percent was reached in the current cycles. There is no cost beside
 *  a crossing: spend can't be matched to a quota pool. */
export function Milestones({ quota }: { quota: AntigravityQuotaDomain }) {
  const ctx = useCtx();
  const sets = quota.milestones.filter((set) => set.milestones.length > 0);
  if (sets.length === 0) return <p className="ag-note">No percent milestones in the current cycles yet.</p>;
  return (
    <div className="ag-columns">
      {sets.map((set) => {
        const label = identityLabel(quota, set);
        const name = `${POOL_LABEL[set.pool_id]} · ${windowName(set.window_minutes)}${label ? ` · ${label}` : ''}`;
        return (
          <MilestoneTable key={`${set.key}:${set.account_key ?? ''}`} name={name}
            rows={set.milestones} credits={set.credits} ctx={ctx} />
        );
      })}
    </div>
  );
}

/** Newest first. A credit's row sits between the crossings after it and those
 *  before it, so a percent that is reached again reads in order. */
export function MilestoneTable({ name, rows, credits = [], ctx }: {
  name: string;
  rows: AntigravityMilestoneSet['milestones'];
  credits?: AntigravityMilestoneSet['credits'];
  ctx: FmtCtx;
}) {
  const crossings = (segment: number) => rows
    .filter((row) => (row.segment ?? 0) === segment)
    .map((row) => (
      <tr key={`${segment}:${row.percent}`}>
        <td>{row.percent}%</td>
        <td className="num">{fmt.datetimeShort(row.captured_at, ctx)}</td>
      </tr>
    ));
  const oldestFirst = [
    ...crossings(0),
    ...credits.flatMap((credit, index) => {
      const change = credit.post_percent - credit.prior_percent;
      return [
        <tr key={`credit:${index + 1}`} className="mcw-5h-credit-row">
          <td colSpan={2} className="mcw-5h-credit-cell">
            {`⚡ CREDIT ${change > 0 ? '+' : '−'}${Math.abs(change).toFixed(1)}pp @ ${fmt.datetimeShort(credit.credited_at, ctx)}`}
          </td>
        </tr>,
        ...crossings(index + 1),
      ];
    }),
  ];
  return (
    <div className="ag-table-wrap">
      <table className="ag-table" aria-label={`${name} percent milestones`}>
        <thead><tr><th>{name}</th><th className="num">Reached</th></tr></thead>
        <tbody>{oldestFirst.reverse()}</tbody>
      </table>
    </div>
  );
}
