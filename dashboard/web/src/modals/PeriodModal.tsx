import { useState, useSyncExternalStore } from 'react';
import { Modal } from './Modal';
import { PeriodMiniBars, type PeriodNavRow } from './PeriodMiniBars';
import { PeriodDetailCard } from './PeriodDetailCard';
import { PeriodTable } from './PeriodTable';
import { KeyHintFooter } from '../components/KeyHintFooter';
import { ShareIcon } from '../components/ShareIcon';
import { PanelReadFailures } from '../components/PanelReadFailure';
import { PanelSkeleton } from '../components/PanelSkeleton';
import { scopeProviderFor, useAccountScope, useScopedSnapshot } from '../hooks/useScopedSnapshot';
import { useKeymap } from '../hooks/useKeymap';
import { keyOf, stepPeriod, type PeriodVariant } from './periodNav';
import { dailyToPeriodRow } from './historyData';
import { dispatch, getState, subscribeStore, topmostStoreFocusLayer, type ModalKind } from '../store/store';
import { openShareModal } from '../store/shareSlice';
import {
  failedSources,
  panelReadState,
  presentationDailyLegs,
  presentationDailyRows,
  presentationPeriodRows,
  presentationWeekly,
  type AggregateWithheld,
} from '../lib/dashboardPresentation';
import { emptyCopy } from '../lib/antigravity';
import { hasWeeksToShow, severalLimits, unassignedNotes, weeksByLimit } from '../lib/antigravityWeeks';
import { SELECTION_LABEL } from '../lib/providers';
import { withheldMessage } from '../lib/withheldCopy';
import type { DashboardSelection, Envelope, PeriodRow } from '../types/envelope';
import type { SharePanelId } from '../share/types';

/**
 * PeriodModal (#264 S2) — the shared Daily / Weekly / Monthly detail modal.
 * Replaces the S8 HistoryModal: one variant, no Day·Week·Month toggle. Daily
 * renders navigator + detail only; Weekly/Monthly render a wide two-pane body
 * (navigator on top; detail LEFT, sortable table RIGHT). Every dataset already
 * ships in the SSE snapshot.
 */

type Variant = 'day' | 'week' | 'month';

interface Props {
  variant: Variant;
  accentClass: 'accent-indigo' | 'accent-cyan' | 'accent-pink';
  sharePanel: SharePanelId;   // 'daily' | 'weekly' | 'monthly'
  modalKind: ModalKind;       // 'daily' | 'weekly' | 'monthly'
  panelLabel: string;         // 'Daily' | 'Weekly' | 'Monthly'
  triggerId: string;          // '<panel>-modal'
  wide?: boolean;
  // #556 S4 — the >=1025px internal-pane scroll contract, separate from
  // `wide`. Weekly and Monthly render `.period-two-pane` and opt in; Daily
  // renders navigator + detail only and must not.
  paneScroll?: boolean;
}

const UNIT_PLURAL: Record<Variant, string> = { day: 'days', week: 'weeks', month: 'months' };
const DETAIL_VARIANT: Record<Variant, 'daily' | 'weekly' | 'monthly'> = { day: 'daily', week: 'weekly', month: 'monthly' };

function weeklyVocabulary(source: DashboardSelection) {
  if (source === 'antigravity') {
    return { plural: 'weeks', noun: 'week', window: 'Reset cycle', column: 'Week', nav: 'week' as const };
  }
  if (source === 'codex') {
    return { plural: 'cycles', noun: 'cycle', window: 'Reset cycle', column: 'Cycle', nav: 'cycle' as const };
  }
  if (source === 'all') {
    return {
      plural: 'provider periods', noun: 'provider period', window: 'Provider window',
      column: 'Provider period', nav: 'provider period' as const,
    };
  }
  // Claude counts in CYCLES for the same reason `WeeklyPanel` does: a quota
  // credit ends one billing cycle and begins another inside the same week, so
  // "last 12 weeks" would name twelve weeks over a shorter span. The column
  // counts in cycles too, because it shows each row's own start and the
  // second segment of a credited week starts at the credit, not at the week.
  //
  // #750 S4 D3: `window` is now `Reset cycle` here as well — the same string
  // the Codex branch above already uses. The earlier comment defended the
  // week-flavoured name on the grounds that a credit does not rename the
  // subscription window, which is true and beside the point: the field's
  // VALUE is the span the row covers, and on a credited week that span is one
  // cycle rather than the week. The value beside the label is unchanged.
  return { plural: 'cycles', noun: 'cycle', window: 'Reset cycle', column: 'Cycle', nav: 'cycle' as const };
}

interface Keyed { key: string; nav: PeriodNavRow; period: PeriodRow; }

// #556 S2 §3.7 — the modal renders the same three states its panel does.
//
// `buildKeyed` used to map a non-available daily outcome to `[]`, and the
// modal's empty branch then said "No usage history yet." — the honest-emptiness
// reading of a real fault, and the very copy the panel beside it had just
// stopped showing. Opening the modal one keystroke later contradicted the
// panel. The Projects modal already carried this state; Daily did not.
interface KeyedResult { rows: Keyed[]; withheld: AggregateWithheld | null; }

// A period with calls but no known cost is not an empty one.
function isEmpty(row: Pick<PeriodRow, 'cost_usd' | 'antigravity' | 'week' | 'cost_partial'>): boolean {
  return row.antigravity == null && row.week == null && !row.cost_partial && (row.cost_usd ?? 0) <= 0;
}

function buildKeyed(variant: Variant, env: Envelope | null, source: DashboardSelection): KeyedResult {
  if (variant === 'day') {
    const daily = presentationDailyRows(env, source);
    if (daily.state !== 'available') return { rows: [], withheld: daily };
    const rows = daily.rows;
    return { rows: rows.map((r, i) => ({
      key: r.date,
      nav: { key: r.date, label: r.label, cost: r.cost_usd, isCurrent: r.is_today, isEmpty: isEmpty(r) },
      period: dailyToPeriodRow(r, rows[i + 1]),
    })), withheld: null };
  }
  const rows = presentationPeriodRows(env, source, variant === 'week' ? 'weekly' : 'monthly');
  const v: PeriodVariant = variant;
  const several = severalLimits(rows);
  // #556 S2 §5.4 — the navigator qualifies BOTH period kinds now, for the
  // same reason the table does: unmerged monthly rows can share a label.
  const nameOf = (r: PeriodRow): string => [
    ...(source === 'all' && r.source != null ? [SELECTION_LABEL[r.source]] : []),
    ...(several && r.limit_label != null ? [r.limit_label] : []),
  ].join(' · ');
  return { withheld: null, rows: rows.map((r) => ({
    key: keyOf(r, v),
    nav: {
      key: keyOf(r, v),
      name: nameOf(r),
      label: [nameOf(r), r.label].filter(Boolean).join(' · '),
      group: r.week?.limit_key,
      cost: r.cost_usd,
      isCurrent: r.is_current,
      isEmpty: isEmpty(r),
    },
    period: r,
  })) };
}

export function PeriodModal({ variant, accentClass, sharePanel, modalKind, panelLabel, triggerId, wide, paneScroll }: Props) {
  // Bound when OPEN_MODAL fires. A source switch changes the board behind the
  // modal, never the period rows or share target already in front of the user.
  const source = useSyncExternalStore(
    subscribeStore,
    () => getState().openModalSource ?? getState().activeSource,
  );
  // #416 — the expansion of a scoped panel stays scoped. `DailyPanel` /
  // `WeeklyPanel` / `MonthlyPanel` all read `useScopedSnapshot()`, so reading
  // the unscoped snapshot here painted every account's rows under the focused
  // account's chip.
  const env = useScopedSnapshot(source);

  // Day seeds from a heatmap-cell deep-link (openDailyDate); week/month seed
  // null → effectiveKey clamps to the first (current) row.
  const [selectedKey, setSelectedKey] = useState<string | null>(
    () => (variant === 'day' ? getState().openDailyDate : null),
  );

  const { rows: keyed, withheld } = buildKeyed(variant, env, source);
  const { accountKey } = useAccountScope(source, scopeProviderFor(source));
  const reads = panelReadState(env, source, DETAIL_VARIANT[variant], accountKey);
  const navRows = keyed.map((k) => k.nav);
  const periodRows = keyed.map((k) => k.period);

  const keySet = new Set(keyed.map((k) => k.key));
  const firstKey = keyed[0]?.key ?? null;
  const effectiveKey = selectedKey != null && keySet.has(selectedKey) ? selectedKey : firstKey;
  const selectedRow = keyed.find((k) => k.key === effectiveKey)?.period ?? null;
  const vocabulary = weeklyVocabulary(source);
  // #1267 — what the weeks of Antigravity's limits leave out.
  const weekly = variant === 'week' ? presentationWeekly(env, source) : null;
  const weekNotes = [
    ...weeksByLimit(weekly, periodRows, { unused: source === 'antigravity' })
      .flatMap((limit) => limit.notes.map((note) => `${limit.label}: ${note}`)),
    ...unassignedNotes(weekly),
  ];
  const weekNoteList = weekNotes.length > 0 && hasWeeksToShow(weekly) && (
    <ul className="ag-notes">{weekNotes.map((note) => <li key={note}>{note}</li>)}</ul>
  );

  // ↑/↓ steps the navigator's chronological order (same order PeriodMiniBars'
  // ‹/› uses), so the two steppers always agree even under a table sort.
  const orderedKeys = navRows.map((n) => ({ key: n.key }));

  // Gate on the store focus layer (Codex finding 1): only when THIS panel modal
  // is the topmost store layer — so a header-chip-opened update/doctor modal or
  // a share/composer overlay above it suspends the arrows.
  const isTopmost = (): boolean =>
    topmostStoreFocusLayer(getState()) === 'panel' && getState().openModal === modalKind;
  useKeymap([
    {
      key: 'ArrowDown', scope: 'modal', when: isTopmost,
      action: () => { const t = stepPeriod(orderedKeys, effectiveKey, 'older'); if (t) setSelectedKey(t); },
    },
    {
      key: 'ArrowUp', scope: 'modal', when: isTopmost,
      action: () => { const t = stepPeriod(orderedKeys, effectiveKey, 'newer'); if (t) setSelectedKey(t); },
    },
  ]);

  const headerExtras = (
    <ShareIcon
      panel={sharePanel}
      placement="modal"
      triggerId={triggerId}
      onClick={() => dispatch(openShareModal(sharePanel, triggerId))}
    />
  );

  // Under All neither weekly nor monthly counts what its unit noun implies:
  // both are unmerged, so one calendar month or one wall-clock week
  // contributes a row per provider. Weekly already said "N provider periods";
  // monthly said "last 10 months" over a count of ten PROVIDER-months, which
  // the panel footer's span then contradicted (2026-01 – 2026-08 is eight).
  // Neither drops "last", because neither is a trailing-N-units window. The
  // weeks of two Antigravity limits run side by side, so they drop it (#1267).
  const monthlyPlural = navRows.length === 1 ? 'provider month' : 'provider months';
  const title = navRows.length > 0
    ? source === 'all' && variant === 'week'
      ? `${panelLabel} · ${navRows.length} ${navRows.length === 1 ? vocabulary.noun : vocabulary.plural}`
      : source === 'all' && variant === 'month'
        ? `${panelLabel} · ${navRows.length} ${monthlyPlural}`
        : `${panelLabel} · ${severalLimits(periodRows) ? '' : 'last '}${navRows.length} ${variant === 'week'
            ? (navRows.length === 1 ? vocabulary.noun : vocabulary.plural)
            : navRows.length === 1 ? variant : UNIT_PLURAL[variant]}`
    : panelLabel;

  // #556 S2 §6.3 — the modal owns SELECTION, so it resolves the legs for the
  // selected day and hands them to the card. Only under All and only for the
  // daily variant: the single-provider tabs have nothing to break down, and
  // weekly/monthly rows are never merged.
  const dailyLegs = variant === 'day' && source === 'all' && effectiveKey != null
    ? presentationDailyLegs(env, effectiveKey)
    : undefined;

  const detail = selectedRow && (
    <PeriodDetailCard
      row={selectedRow}
      variant={DETAIL_VARIANT[variant]}
      accentClass={accentClass}
      periodNoun={variant === 'week' ? vocabulary.noun : undefined}
      windowLabel={variant === 'week' ? vocabulary.window : undefined}
      providerLegs={dailyLegs}
    />
  );

  return (
    <Modal title={title} accentClass={accentClass} headerExtras={headerExtras} wide={wide} paneScroll={paneScroll} dataSource={source}>
      <PanelReadFailures
        reads={reads}
        noun={`${DETAIL_VARIANT[variant]} usage`}
        // Only the All view mixes providers, and its rows name theirs.
        rows={periodRows.map((row) => ({ source: row.source ?? source }))}
      />
      {withheld ? (
        <div className="panel-empty panel-withheld" data-withheld-code={withheld.code}>
          {withheldMessage(withheld, 'history')}
        </div>
      ) : navRows.length === 0 ? failedSources(reads).length > 0 ? null
        : reads.some((read) => read.status === 'loading') ? <PanelSkeleton /> : (
        weekNoteList || <div className="panel-empty">{emptyCopy(env, source, 'No usage history yet.')}</div>
      ) : (
        <>
          <PeriodMiniBars
            unit={variant}
            displayUnit={variant === 'week' ? vocabulary.nav : undefined}
            rows={navRows}
            selectedKey={effectiveKey}
            onSelect={setSelectedKey}
          />
          {variant === 'day' ? (
            detail
          ) : (
            <div className="period-two-pane">
              <div className="period-detail-pane">{detail}</div>
              <div className="period-table-pane">
                <PeriodTable
                  rows={periodRows}
                  variant={variant === 'week' ? 'weekly' : 'monthly'}
                  accentClass={accentClass}
                  selectedKey={effectiveKey}
                  onSelect={setSelectedKey}
                  // #556 S2 §5.4 — MONTHLY gets `showSource` too. Its rows
                  // are no longer merged into `source: 'all'`, so two rows can
                  // now share a label and the provider column is what tells
                  // them apart.
                  showSource={source === 'all'}
                  periodLabel={variant === 'week' ? vocabulary.column : undefined}
                />
                {weekNoteList}
              </div>
            </div>
          )}
        </>
      )}
      <KeyHintFooter
        hints={[
          { keys: <kbd>↑↓</kbd>, label: 'period' },
          { keys: <kbd>Esc</kbd>, label: 'close' },
        ]}
      />
    </Modal>
  );
}
