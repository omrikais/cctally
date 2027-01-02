import { fmt } from '../lib/fmt';
import { stepPeriod } from './periodNav';

// PeriodMiniBars — the shared mini-bar navigator for the History modal
// (S8, issue #254, WM-2). Generalized from the former Daily mini-bar strip
// so Day, Week, and Month all get a bar-strip navigator. Reuses the existing
// `.daily-modal-bars*` / `.bar` CSS so it renders byte-identically to that
// former strip.
//
// Behavior ported from the former Daily mini-bar strip:
//   - rows arrive newest-first (envelope order); reversed internally so
//     the strip reads oldest-left → newest-right.
//   - bar height is linear in cost/max(cost); zero-cost ("empty") bars get
//     a 4% floor track and are non-clickable (disabled).
//   - the current period gets the dashed `today` outline; the selected
//     period gets `sel` + aria-pressed.
//   - ‹/› step buttons and the parent modal's ↑/↓ share stepPeriod.
//
// Axis labels route through lib/fmt (day → fmt.calDate on the date key;
// week/month use the server-formatted `label`), replacing the hand-rolled
// formatAxis.
//
// DA-1 fix: the axis renders first / current / last spans. When the
// current period IS the last (newest, rightmost) bar — the normal case —
// drop the duplicate centre label and suffix the RIGHT label with
// `· today` (day) / `· now` (week/month). When the current period is an
// interior bar, keep the three-span layout with a suffixed centre label.
// A strip with groups (#1267) has one label for each of them and for each other
// provider beside them, in the order of the bars.

export interface PeriodNavRow {
  key: string;
  label: string;
  cost: number | null;
  isCurrent: boolean;
  isEmpty: boolean;
  /** Which of several independent histories the bar belongs to (#1267). */
  group?: string;
  /** What ``label`` says before the date. */
  name?: string;
}

// The grid's own columns, one for each day of the daily strip.
const GRID_COLUMNS = 30;

interface Props {
  /** Newest-first, as the envelope ships them. Reversed internally. */
  rows: PeriodNavRow[];
  selectedKey: string | null;
  /** Fired on bar click / step. NOT fired for zero-cost (empty) bars. */
  onSelect: (key: string) => void;
  /** Drives axis-label formatting + the "· today"/"· now" suffix copy. */
  unit: 'day' | 'week' | 'month';
  /** Provider-native or neutral noun for accessible navigator copy. */
  displayUnit?: 'cycle' | 'week' | 'provider period';
}

function axisLabel(row: PeriodNavRow, unit: Props['unit']): string {
  // Day keys are calendar dates (YYYY-MM-DD) — route through lib/fmt for
  // the "Apr 26" form; fall back to the pre-formatted label when the key
  // isn't a bare date. Week/month rows carry a server-formatted label.
  if (unit === 'day') return fmt.calDate(row.key) ?? row.label;
  return row.label;
}

/** One label for each group: its name, its dates and whether it is open. */
function groupLabels(ordered: PeriodNavRow[], suffix: string): string[] {
  const groups: PeriodNavRow[][] = [];
  for (const row of ordered) {
    const last = groups[groups.length - 1];
    if (last && last[0]!.group === row.group && last[0]!.name === row.name) last.push(row);
    else groups.push([row]);
  }
  if (groups.length < 2 || !ordered.some((row) => row.group != null)) return [];
  return groups.map((group) => {
    const first = group[0]!;
    const last = group[group.length - 1]!;
    const end = first.name ? last.label.slice(first.name.length + ' · '.length) : last.label;
    return `${first.label}${last === first ? '' : ` – ${end}`}${last.isCurrent ? ` ${suffix}` : ''}`;
  });
}

export function PeriodMiniBars({ rows, selectedKey, onSelect, unit, displayUnit }: Props) {
  const accessibleUnit = displayUnit ?? unit;
  // Render order: oldest-left → newest-right. Envelope is newest-first, so
  // copy + reverse rather than mutating the prop.
  const ordered = [...rows].reverse();
  const maxCost = ordered.reduce((m, r) => Math.max(m, r.cost ?? 0), 0);

  const selectedRow = rows.find((r) => r.key === selectedKey) ?? null;
  const selectedLabel = selectedRow ? axisLabel(selectedRow, unit) : null;

  const suffix = unit === 'day' ? '· today' : '· now';
  const firstLabel = ordered.length > 0 ? axisLabel(ordered[0], unit) : '';
  const lastRow = ordered.length > 0 ? ordered[ordered.length - 1] : null;
  const lastLabel = lastRow ? axisLabel(lastRow, unit) : '';
  const currentRow = ordered.find((r) => r.isCurrent) ?? null;
  const currentIsLast =
    currentRow != null && lastRow != null && currentRow.key === lastRow.key;
  const grouped = groupLabels(ordered, suffix);

  const olderKey = stepPeriod(rows, selectedKey, 'older');
  const newerKey = stepPeriod(rows, selectedKey, 'newer');

  return (
    <section className="daily-modal-bars" aria-label={`Cost by ${accessibleUnit}`}>
      <div className="daily-modal-bars-head">
        <span className="daily-bars-nav">
          <button
            type="button"
            className="daily-step-btn"
            aria-label={`Step to older ${displayUnit ?? 'period'}`}
            disabled={olderKey === null}
            onClick={() => { if (olderKey) onSelect(olderKey); }}
          >
            ‹
          </button>
          <span>selected: {selectedLabel ?? '—'}</span>
          <button
            type="button"
            className="daily-step-btn"
            aria-label={`Step to newer ${displayUnit ?? 'period'}`}
            disabled={newerKey === null}
            onClick={() => { if (newerKey) onSelect(newerKey); }}
          >
            ›
          </button>
        </span>
        <span className="hint hint-desktop">↑↓ navigate · click any bar</span>
        <span className="hint hint-mobile">‹ › to step · tap a bar</span>
      </div>
      <div
        className={`daily-modal-bars-grid${ordered.length > GRID_COLUMNS ? ' dense' : ''}`}
        style={ordered.length > GRID_COLUMNS
          ? { gridTemplateColumns: `repeat(${ordered.length}, minmax(0, 1fr))` } : undefined}
        role="img"
        aria-label={`Cost by ${accessibleUnit} histogram`}
      >
        {ordered.map((r, index) => {
          const isSelected = r.key === selectedKey;
          // 4% floor so empty bars are still visible as a track.
          const heightPct = r.isEmpty || r.cost == null
            ? 4
            : maxCost > 0 ? ((r.cost ?? 0) / maxCost) * 100 : 0;
          const cls = [
            'bar',
            r.isEmpty ? 'zero' : '',
            isSelected ? 'sel' : '',
            r.isCurrent ? 'today' : '',
            index > 0 && r.group !== ordered[index - 1]!.group ? 'group-start' : '',
          ].filter(Boolean).join(' ');
          return (
            <button
              key={r.key}
              data-key={r.key}
              className={cls}
              style={{ height: `${heightPct}%` }}
              disabled={r.isEmpty}
              aria-pressed={isSelected}
              aria-label={`${r.label} cost ${r.cost != null && r.cost > 0 ? fmt.usd2(r.cost)
                : r.isEmpty ? 'no usage' : 'not known'}`}
              title={r.cost != null && r.cost > 0 ? `${r.label} · ${fmt.usd2(r.cost)}` : `${r.label} · —`}
              onClick={() => { if (!r.isEmpty) onSelect(r.key); }}
            />
          );
        })}
      </div>
      {grouped.length > 0 ? (
        <div className="daily-modal-bars-axis grouped">
          {grouped.map((label) => <span key={label}>{label}</span>)}
        </div>
      ) : ordered.length > 0 && (
        <div className="daily-modal-bars-axis">
          <span>{firstLabel}</span>
          {currentRow && !currentIsLast && (
            <span>{axisLabel(currentRow, unit)} {suffix}</span>
          )}
          <span>{currentIsLast ? `${lastLabel} ${suffix}` : lastLabel}</span>
        </div>
      )}
    </section>
  );
}
