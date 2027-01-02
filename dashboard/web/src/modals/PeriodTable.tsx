import { Fragment, useSyncExternalStore } from 'react';
import { fmt } from '../lib/fmt';
import { SortableHeader } from '../components/SortableHeader';
import { applyTableSort } from '../lib/tableSort';
import { byLimit, severalLimits, usedText } from '../lib/antigravityWeeks';
import { historyColumns, type HistoryTableRow } from '../lib/historyColumns';
import { decorateHistoryRows } from './historyData';
import { dispatch, getState, subscribeStore } from '../store/store';
import type { ModelCostRow, PeriodRow } from '../types/envelope';
import { PeriodAccountChips } from '../components/PeriodAccountChips';
import { CostFigure } from '../components/AntigravityFigures';
import { PROVIDER_LABEL, PROVIDERS } from '../lib/providers';
import { modelChipClass, modelChipStyle } from '../lib/model';
import { logicalModelKey } from '../lib/modelColor';

interface Props {
  rows: PeriodRow[];
  variant: 'weekly' | 'monthly';
  // #264 S2: the Weekly modal passes cyan, Monthly pink (Daily renders no
  // table). 'accent-indigo' stays in the union but is unused on the table now.
  accentClass: 'accent-cyan' | 'accent-pink' | 'accent-indigo';
  // WM-1 / S8: selection is key-based (keyOf) so it survives header
  // re-sorting and SSE churn; the row order in the DOM is the sorted
  // order, not the envelope order.
  selectedKey: string | null;
  onSelect: (key: string) => void;
  showSource?: boolean;
  periodLabel?: string;
}

function deltaCellCls(d: number | null): string {
  if (d == null || d === 0) return 'num';
  return d > 0 ? 'num delta-up' : 'num delta-down';
}

interface ModelChip {
  key: string;
  cls: string;
  label: string;
  model: string;
}

type NamedModel = Pick<ModelCostRow, 'model' | 'display' | 'chip'>;

// A third-party week has no model with a cost, and its models are still known.
function namedModels(row: HistoryTableRow): NamedModel[] {
  if (row.week == null) return row.models;
  const unpriced = (row.antigravity?.models ?? []).filter((item) => item.cost_usd == null);
  return [...row.models, ...unpriced.map(({ model }) => ({
    model, display: model, chip: modelChipClass(model),
  }))];
}

// Collapse build/capacity aliases of one logical release, but preserve
// same-family releases such as Opus 4.8 and Opus 5 as separate colored chips.
function uniqueModelChips(models: NamedModel[]): ModelChip[] {
  const seen = new Set<string>();
  const chips: ModelChip[] = [];
  for (const m of models) {
    const key = logicalModelKey(m.model);
    if (!key) continue;
    if (!seen.has(key)) {
      seen.add(key);
      chips.push({ key, cls: m.chip, label: m.display, model: m.model });
    }
  }
  return chips;
}

function ModelsCell({ models }: { models: NamedModel[] }) {
  const chips = uniqueModelChips(models);
  const top = chips.slice(0, 3);
  const extra = chips.length > 3 ? chips.length - 3 : 0;
  return (
    <span className="models-chips">
      {top.map((chip) => (
        <span
          key={chip.key}
          className={`chip ${chip.cls}`}
          style={modelChipStyle(chip.model)}
        >
          {chip.label}
        </span>
      ))}
      {extra > 0 && <span className="models-chips-more">…+{extra}</span>}
    </span>
  );
}

export function PeriodTable({
  rows, variant, accentClass, selectedKey, onSelect, showSource = false, periodLabel,
}: Props) {
  const hv = variant === 'weekly' ? 'week' : 'month';
  const columns = historyColumns(hv, showSource, periodLabel);
  // #556 S2 §5.3 — the override is scoped to THIS period kind. Weekly and
  // monthly expose different columns, so a sort chosen on one table cannot
  // apply to the other.
  const sortOverride = useSyncExternalStore(
    subscribeStore,
    () => getState().prefs.historySortOverrides[hv],
  );

  // Decorate PeriodRow[] → HistoryTableRow[] (keyed via keyOf), then apply
  // the persisted sort. A null override leaves rows in envelope order
  // (today's default) — applyTableSort returns the input unchanged. Shared
  // with PeriodModal via decorateHistoryRows so the ↑/↓ ordered key list
  // and the rendered row order never drift.
  const decorated = decorateHistoryRows(rows, hv);
  // #556 S2 §5.3 — under All the ordering applies INDEPENDENTLY INSIDE each
  // provider section. Sorting the union would interleave two providers'
  // independent histories into one ranked list, which is exactly the blend the
  // unmerge exists to prevent; the provider column would then be the only
  // thing telling a reader that adjacent rows come from different reset axes.
  //
  // #1267 — Antigravity's weekly limits are independent in the same way, so its
  // weeks are ordered inside their limit. On its own tab each limit has a
  // heading; under All the row says it.
  const groups = (showSource
    ? PROVIDERS.map((source) => decorated.filter((row) => row.source === source))
    : [decorated]).flatMap(byLimit)
    .map((group) => applyTableSort(group, columns, sortOverride));
  const headed = !showSource && decorated.some((row) => row.week != null);
  const several = severalLimits(decorated);
  let rowIndex = 0;

  return (
    <table
      className={`history-table history-table--${variant}${showSource ? ' history-table--sourced' : ''} ${accentClass}`}
      role="grid"
      aria-rowcount={decorated.length + (headed ? groups.length : 0)}
    >
      <SortableHeader
        columns={columns}
        override={sortOverride}
        onChange={(next) =>
          dispatch({
            type: 'SET_TABLE_SORT', table: 'history', periodKind: hv,
            override: next,
          })
        }
        accentVar={`--${accentClass}`}
      />
      <tbody>
        {groups.map((group) => (
          <Fragment key={group[0]!.week?.limit_key ?? group[0]!.source ?? ''}>
            {headed && (
              <tr className="history-group" aria-rowindex={++rowIndex}>
                <th scope="rowgroup" colSpan={columns.length}>{group[0]!.limit_label}</th>
              </tr>
            )}
            {group.map((r) => {
              const isSelected = r.key === selectedKey;
              return (
                <tr
                  key={r.key}
                  className={[r.week && 'quota-week', isSelected && 'selected'].filter(Boolean).join(' ') || undefined}
                  aria-rowindex={++rowIndex}
                  aria-selected={isSelected}
                  tabIndex={0}
                  onClick={() => onSelect(r.key)}
                  onKeyDown={(e) => {
                    // SH-3: keep the native table `row` role but make the row
                    // operable — Enter/Space selects, same as a click.
                    if (e.key === 'Enter' || e.key === ' ') {
                      e.preventDefault();
                      e.stopPropagation();
                      onSelect(r.key);
                    }
                  }}
                >
                  <td>
                    <PeriodAccountChips labels={r.account_labels} />
                    {several && r.week && (
                      <><span className={showSource ? 'period-limit' : 'sr-only'}>{r.limit_label}</span>{' '}</>
                    )}
                    {r.label}{isSelected ? ' ▶' : ''}
                  </td>
                  {showSource && (
                    <td>
                      <span className={`source-chip source-chip--${r.source ?? 'all'}`}>
                        {r.source == null || r.source === 'all' ? 'Combined' : PROVIDER_LABEL[r.source]}
                      </span>
                    </td>
                  )}
                  <td><ModelsCell models={namedModels(r)} /></td>
                  <td className="num"><CostFigure cost={r.cost_usd} antigravity={r.antigravity} /></td>
                  {variant === 'weekly' && <td className="num quota-cell" data-label="Used %">{usedText(r)}</td>}
                  {variant === 'weekly' && <td className="num quota-cell" data-label="$/1%">{fmt.usd2(r.dollar_per_pct)}</td>}
                  <td className={deltaCellCls(r.delta_cost_pct)}>{fmt.deltaPct(r.delta_cost_pct)}</td>
                </tr>
              );
            })}
          </Fragment>
        ))}
      </tbody>
    </table>
  );
}
