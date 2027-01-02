import { fmt } from '../lib/fmt';
import {
  costNote, isLowerBound, prose, reportedLanes, tokenNote, usd,
} from '../lib/antigravity';
import type { AntigravityFigures, AntigravityModelRow, AntigravityRow } from '../types/envelope';

// #1146 — how Antigravity's call figures look wherever they appear. Every
// surface uses these, so a lower bound is marked one way and an unknown figure
// never becomes a zero.

/** A cost. `antigravity` is the wire row behind it, absent for other providers. */
export function CostFigure({ cost, antigravity }: {
  cost: number | null;
  antigravity?: AntigravityFigures & { models?: AntigravityModelRow[] };
}) {
  if (antigravity == null) return <>{fmt.usd2(cost)}</>;
  const note = costNote(antigravity) ?? undefined;
  if (cost == null) {
    return <span title={note}>—<span className="sr-only"> no known cost</span></span>;
  }
  return (
    <span title={note}>
      {isLowerBound(antigravity) && (
        <><span className="sr-only">at least </span><span aria-hidden="true">≥</span></>
      )}
      {usd(cost)}
    </span>
  );
}

/** The models a cost leaves out, under the bar that cannot show them. */
export function UnpricedModels({ row }: { row: AntigravityRow | undefined }) {
  const names = (row?.models ?? []).filter((model) => model.unpriced_calls > 0)
    .map((model) => model.model);
  if (names.length === 0) return null;
  return <div className="ag-note" data-card-region-ignore>No price: {names.join(', ')}</div>;
}

export function TokenTiles({ row }: { row: AntigravityFigures }) {
  const note = tokenNote(row) ?? undefined;
  return (
    <>
      <div className="t"><span className="k">Calls</span><span className="v">{fmt.compact(row.calls)}</span></div>
      {reportedLanes(row).map(([label, value]) => (
        <div className="t" key={label}><span className="k">{label}</span><span className="v">{fmt.compact(value)}</span></div>
      ))}
      <div className="t" title={note}>
        <span className="k">Total</span>
        <span className="v">
          {row.total_tokens != null && row.unverified_calls > 0 ? '≥' : ''}{fmt.compact(row.total_tokens)}
        </span>
      </div>
    </>
  );
}

/** Every model of a row, priced or not. */
export function ModelsTable({ models }: { models: AntigravityModelRow[] }) {
  if (models.length === 0) return null;
  return (
    <div className="ag-table-wrap">
      <table className="ag-table" aria-label="Models">
        <thead>
          <tr><th>Model</th><th className="num">Calls</th><th className="num">Tokens</th><th className="num">Cost</th></tr>
        </thead>
        <tbody>
          {models.map((model) => (
            <tr key={model.model}>
              <td>{model.model}</td>
              <td className="num">{model.calls}</td>
              <td className="num" title={tokenNote(model) ?? undefined}>
                {model.total_tokens != null && model.unverified_calls > 0 ? '≥' : ''}{fmt.compact(model.total_tokens)}
              </td>
              <td className="num"><CostFigure cost={model.cost_usd} antigravity={model} /></td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

/** What the figures above leave out, in words. */
export function FigureNotes({ row, notes = [] }: { row: AntigravityRow | undefined; notes?: string[] }) {
  const lines = [...(row == null ? [] : [costNote(row), tokenNote(row)]), ...notes].filter((line): line is string => line != null);
  if (lines.length === 0) return null;
  return <ul className="ag-notes">{lines.map((line) => <li key={line}>{prose(line)}</li>)}</ul>;
}
