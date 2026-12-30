import { emptyCopy, LOCAL_HISTORY, usd } from '../lib/antigravity';
import { fmt } from '../lib/fmt';
import type { AntigravityCacheMeasures, AntigravityCacheReport, Envelope } from '../types/envelope';

// #1146 — Antigravity's cache report. It records what was read from the cache
// and nothing about what writing to it cost, so there is no waste, no net and
// no anomaly to report, and none is shown as zero.

function Savings({ measures }: { measures: AntigravityCacheMeasures }) {
  const value = measures.cache_read_savings_usd;
  if (value == null) return <>—</>;
  const partial = measures.cache_read_savings_unpriced_calls > 0;
  const total = measures.cache_read_savings_priced_calls + measures.cache_read_savings_unpriced_calls;
  return (
    <span title={partial
      ? `${measures.cache_read_savings_priced_calls} of ${total} calls have a price.` : undefined}
    >
      {partial && <><span className="sr-only">at least </span><span aria-hidden="true">≥</span></>}
      {usd(value)}
    </span>
  );
}

const hasFigures = (report: AntigravityCacheReport | null): report is AntigravityCacheReport =>
  report != null && report.totals.measures.cache_read_percent != null;

export function cacheEmptyCopy(env: Envelope | null): string {
  return emptyCopy(env, 'antigravity', 'No cache reads recorded for Antigravity yet.');
}

export function CacheReadSummary({ env }: { env: Envelope | null }) {
  const report = env?.sources?.antigravity?.data?.cache_report ?? null;
  if (!hasFigures(report)) return <div className="panel-empty">{cacheEmptyCopy(env)}</div>;
  const { measures } = report.totals;
  return (
    <>
      <div className="provider-summary-kpis">
        <div>
          <span className="provider-summary-label">Input read from cache</span>
          <strong className="provider-summary-value">{fmt.pct1(measures.cache_read_percent)}</strong>
        </div>
        <div>
          <span className="provider-summary-label">Saved by cache reads</span>
          <strong className="provider-summary-value ok"><Savings measures={measures} /></strong>
        </div>
      </div>
      <div className="provider-summary-foot">
        <span>{fmt.compact(measures.cache_read_tokens)} of {fmt.compact(
          (measures.input_tokens ?? 0) + (measures.cache_read_tokens ?? 0)
          + (measures.cache_creation_tokens ?? 0))} input tokens</span>
        <span>{measures.verified_calls} of {report.totals.calls} calls verified</span>
      </div>
    </>
  );
}

export function CacheReadDetail({ env }: { env: Envelope | null }) {
  const report = env?.sources?.antigravity?.data?.cache_report ?? null;
  if (!hasFigures(report)) return <p className="ag-note">{cacheEmptyCopy(env)}</p>;
  return (
    <>
      <CacheReadSummary env={env} />
      <div className="ag-table-wrap">
        <table className="ag-table ag-table--stack" aria-label="Cache reads by day">
          <thead>
            <tr>
              <th>Day</th><th className="num">From cache</th><th className="num">Cache read</th>
              <th className="num">Input</th><th className="num">Saved</th>
            </tr>
          </thead>
          <tbody>
            {[...report.rows].reverse().map((row) => {
              // The two counts cover verified calls only: with none, they are unknown.
              const known = row.measures.verified_calls > 0;
              return (
              <tr key={row.date}>
                <td>{fmt.calDate(row.date)}</td>
                <td className="num" data-label="From cache">{fmt.pct1(row.measures.cache_read_percent)}</td>
                <td className="num" data-label="Cache read">{fmt.compact(known ? row.measures.cache_read_tokens : null)}</td>
                <td className="num" data-label="Input">{fmt.compact(known ? row.measures.input_tokens : null)}</td>
                <td className="num" data-label="Saved"><Savings measures={row.measures} /></td>
              </tr>
              );
            })}
          </tbody>
        </table>
      </div>
      <ul className="ag-notes">
        <li>Antigravity doesn't record what cache writes cost, so net savings, waste and anomalies are not available.</li>
        <li>{LOCAL_HISTORY}</li>
      </ul>
    </>
  );
}
