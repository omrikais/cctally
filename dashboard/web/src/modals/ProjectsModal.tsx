// ProjectsModal — the full Projects panel modal (spec §3, plan Task 5
// Step 6). Layout (top → bottom):
//   1. Header — title "Projects · last Nw" + ShareIcon (passes
//      `{ windowWeeks }` to the share modal state per spec §7.3).
//   2. Window pills (1 / 4 / 8 / 12 cycles) + Y-axis radios (share % vs.
//      $ absolute).
//   3. Optional "Showing N cycles" notice when the snapshot has less
//      history than the requested window.
//   4. Stacked-area trend chart (top-5 + (other) bucket).
//   5. Full 7-column projects table (Project / Sessions / First seen /
//      Last seen / Cost / Used % / % of week) sorted desc by window cost.
//   6. Per-project drill panel — appears below the selected row.
//
// Cross-nav (spec §4.1): when the modal opens with a `projectKey` set
// (e.g. from clicking a row in ProjectsPanel or a project cell in
// SessionsPanel), that row is pre-selected. Otherwise the leader
// (top-1 by current-week cost) is pre-selected. The user can toggle the
// selection on/off by clicking the same row twice.
//
// Drill session row click → `OPEN_MODAL { kind: 'session', sessionId }`
// replaces the Projects modal (no modal stack); same behavior as the
// existing per-panel modals.
import { Fragment, useEffect, useMemo, useState, useSyncExternalStore } from 'react';
import { Modal } from './Modal';
import { ProjectsTrendChart } from './ProjectsTrendChart';
import { ProjectsRankedBars } from './ProjectsRankedBars';
import { ProjectLabel } from '../components/ProjectLabel';
import { ProjectsDrillPanel } from './ProjectsDrillPanel';
import { useProjectDetail } from '../hooks/useProjectDetail';
import { ShareIcon } from '../components/ShareIcon';
import { SortableHeader } from '../components/SortableHeader';
import { KeyHintFooter } from '../components/KeyHintFooter';
import { useScopedSnapshot } from '../hooks/useScopedSnapshot';
import { useDisplayTz } from '../hooks/useDisplayTz';
import { useIsMobile } from '../hooks/useIsMobile';
import { useKeymap } from '../hooks/useKeymap';
import { dispatch, getState, subscribeStore } from '../store/store';
import { openShareModal } from '../store/shareSlice';
import { fmt } from '../lib/fmt';
import { costClass } from '../lib/cost';
import { applyTableSort } from '../lib/tableSort';
import {
  PROJECTS_COLUMNS,
  PROJECTS_MERGED_ACCOUNTS_NOTE,
  PROJECTS_WINDOW_CAPTION,
  type ProjectsTableRow,
} from '../lib/projectsColumns';
import { providerIsDecorated } from '../store/accountFocus';
import { CostFigure } from '../components/AntigravityFigures';
import { emptyCopy, LOCAL_HISTORY } from '../lib/antigravity';
import { presentationProjects, type ProjectPresentationRow } from '../lib/dashboardPresentation';
import { formatSpan } from '../lib/projectWindow';
import { PROVIDER_LABEL } from '../lib/providers';
import { withheldMessage } from '../lib/withheldCopy';
import type { DashboardSelection } from '../types/envelope';

// Mobile sort-cycle pill (≤640w). Mirrors PROJECTS_COLUMNS ids and
// their `defaultDirection`s (see lib/projectsColumns.ts) so:
//   (a) applyTableSort + persisted override (`prefs.projectsSortOverride`)
//       route through the same path as the desktop SortableHeader, and
//   (b) a persisted desktop sort (e.g. first_seen asc) is representable
//       in the mobile cycle's `findIndex` lookup — without this, a row
//       persisted with the column's default direction would silently
//       fall back to cost-desc on the first tap on mobile.
// Order matches spec §1.4: cost desc → sessions desc → used desc →
// share desc → first asc → last desc → project asc → cost desc.
const PROJECTS_MOBILE_SORT_CYCLE = [
  { column: 'cost',            direction: 'desc', label: 'cost',     arrow: '↓' },
  { column: 'sessions',        direction: 'desc', label: 'sessions', arrow: '↓' },
  { column: 'used_pct',        direction: 'desc', label: 'used',     arrow: '↓' },
  { column: 'share_of_window', direction: 'desc', label: 'share',    arrow: '↓' },
  { column: 'first_seen',      direction: 'asc',  label: 'first',    arrow: '↑' },
  { column: 'last_seen',       direction: 'desc', label: 'last',     arrow: '↓' },
  { column: 'project',         direction: 'asc',  label: 'project',  arrow: '↑' },
] as const;

type WindowPill = 1 | 4 | 8 | 12;
const WINDOW_PILLS: readonly WindowPill[] = [1, 4, 8, 12];

function CanonicalProjectsModal({ source }: { source: DashboardSelection }) {
  // #416 — the expansion of a scoped panel stays scoped (see `useScopedSnapshot`).
  const env = useScopedSnapshot(source);
  const isClaude = source === 'claude';
  // Its rows are calendar totals of calls, so nothing here is about a billing
  // cycle or a share of quota.
  const isAntigravity = source === 'antigravity';
  // #556 S2 §3.7 — the adapter returns a discriminated outcome, and this modal
  // renders all three states: `available` supplies rows, `withheld` gets its
  // own copy naming the missing fact (see `withheldCopy` below and the ranked-
  // bars fallback), and `unavailable` keeps the existing copy.
  const sourceResult = useMemo(
    () => (isClaude ? null : presentationProjects(env, source)),
    [env, isClaude, source],
  );
  const sourceRows = sourceResult != null && sourceResult.state === 'available'
    ? sourceResult.rows
    : null;
  // §3.7 — a withheld aggregate names the missing fact instead of falling to
  // the generic "attribution unavailable" copy, which reads as a broken
  // instance.
  const withheldCopy = sourceResult != null && sourceResult.state === 'withheld'
    ? withheldMessage(sourceResult, 'ranking')
    : null;
  // A bar is a cost, so a project without one is only in the table.
  const rankedRows = (sourceRows ?? []).flatMap(
    (row) => row.cost == null ? [] : [{ ...row, cost: row.cost }]);
  const display = useDisplayTz();
  const ctx = { tz: display.resolvedTz, offsetLabel: display.offsetLabel };
  const range = sourceResult?.state === 'available' ? sourceResult.range : null;
  const span = formatSpan(range && { startAt: range.start_at, endAt: range.end_at }, ctx);
  const projectKey = useSyncExternalStore(subscribeStore, () => getState().openProjectKey);
  const windowWeeks = useSyncExternalStore(
    subscribeStore,
    () => getState().prefs.projectsWindowWeeks,
  );
  const yMode = useSyncExternalStore(
    subscribeStore,
    () => getState().prefs.projectsTrendYMode,
  );
  const sortOverride = useSyncExternalStore(
    subscribeStore,
    () => getState().prefs.projectsSortOverride,
  );
  const [selectedKey, setSelectedKey] = useState<string | null>(projectKey ?? null);
  // Collapse the projects table to the top-N active projects by default;
  // a real cache can carry 30+ historical projects, most of which are
  // $0.00 in any given window — dumping all of them into the modal makes
  // it tall and noisy. Expand reveals the rest (inactive + tail).
  const [tableExpanded, setTableExpanded] = useState(false);

  // Re-bind selected key when the modal opens with a different
  // `openProjectKey` (cross-nav from panel/sessions) or when the
  // snapshot's leader changes and no cross-nav target is set.
  useEffect(() => {
    if (projectKey) {
      setSelectedKey(projectKey);
      return;
    }
    if (selectedKey) return;
    const leader = isClaude
      ? env?.projects?.current_week?.rows?.[0]?.key ?? null
      : sourceRows?.[0]?.key ?? null;
    setSelectedKey(leader);
    // We intentionally depend on the rows reference rather than
    // selectedKey: re-running on every selectedKey change would clobber
    // the user's manual click-to-toggle interaction.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [projectKey, env?.projects?.current_week?.rows, isClaude, sourceRows]);

  // Visible-set fallback: when the persisted `selectedKey` references a
  // project that is no longer in the current trend rows (cross-nav from
  // an older Sessions row, or narrowing the window after selecting an
  // older project), the drill would render against a row that doesn't
  // exist — endpoint 404s on desktop, blank inline anchor on mobile.
  // Re-fall back to the leader (or clear) so the drill always points at
  // a real row. Cross-nav (`projectKey` set) takes priority above and
  // returns early before this branch runs.
  useEffect(() => {
    if (projectKey) return;
    if (!selectedKey) return;
    const presentInTrend = isClaude
      ? (env?.projects?.trend?.projects ?? []).some((p) => p.key === selectedKey)
      : (sourceRows ?? []).some((p) => p.key === selectedKey);
    if (presentInTrend) return;
    const leader = isClaude
      ? env?.projects?.current_week?.rows?.[0]?.key ?? null
      : sourceRows?.[0]?.key ?? null;
    setSelectedKey(leader);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [
    projectKey,
    selectedKey,
    env?.projects?.trend?.projects,
    env?.projects?.current_week?.rows,
    isClaude,
    sourceRows,
  ]);

  const trend = isClaude ? env?.projects?.trend ?? null : null;
  const requested = windowWeeks;
  const actual = trend?.window_weeks ?? 0;

  const savePref = <K extends 'projectsWindowWeeks' | 'projectsTrendYMode'>(
    key: K,
    value: K extends 'projectsWindowWeeks' ? WindowPill : 'share' | 'absolute',
  ): void => {
    dispatch({ type: 'SAVE_PREFS', patch: { [key]: value } });
  };

  const onRowClick = (key: string) => {
    if (!isClaude) {
      const row = sourceRows?.find((candidate) => candidate.key === key);
      if (row) dispatch({ type: 'OPEN_SOURCE_DETAIL', source: row.source, resource: 'project', key: row.key });
      return;
    }
    setSelectedKey((prev) => (prev === key ? null : key));
  };

  // Window-aware project rows: window-summed cost + window-summed
  // attributed pct + window-deduplicated sessions + window min/max of
  // first/last seen + derived % of week. Default sort is desc by window
  // cost (spec §3.4); a click on any `SortableHeader` cell persists an
  // override at `prefs.projectsSortOverride` and routes through
  // `applyTableSort`. % of week = `windowCost / sum(windowCost)` over
  // the active window — the per-row differential signal that replaces
  // the degenerate v1 `$/1%` column (issue #72).
  // Top-N active projects shown by default; rest behind an expand toggle.
  // "Active" = nonzero window cost. The default cost-desc sort means the
  // top-N active are simply the leading rows after filtering out
  // zero-cost entries; under an override the user-chosen order is
  // applied AFTER the active-filter so they still only see the top
  // ACTIVE_COLLAPSE_LIMIT rows when collapsed.
  const ACTIVE_COLLAPSE_LIMIT = 10;
  const legacyRows: ProjectsTableRow[] = (trend?.projects ?? [])
    .map((p) => {
      const weeklyCost = p.weekly_cost.slice(-windowWeeks);
      const weeklyPct = p.weekly_pct.slice(-windowWeeks);
      const weeklySessions = p.sessions_per_week.slice(-windowWeeks);
      const weeklyFirstSeen = p.first_seen_per_week.slice(-windowWeeks);
      const weeklyLastSeen = p.last_seen_per_week.slice(-windowWeeks);
      const windowCost = weeklyCost.reduce((s, c) => s + c, 0);
      const windowPct = weeklyPct.reduce<number | null>(
        (s, c) => (c == null ? s : (s ?? 0) + c),
        null,
      );
      // The server owns cross-bucket identity: a session active on both
      // sides of a reset is still one session in the selected window.
      // Fall back to the historical sum for stored/older envelopes.
      const sessionsCount = p.session_counts_by_window?.[String(windowWeeks) as '1' | '4' | '8' | '12']
        ?? weeklySessions.reduce((s, c) => s + c, 0);
      const firstSeenAt = weeklyFirstSeen.reduce<string | null>(
        (acc, ts) => (ts == null ? acc : acc == null || ts < acc ? ts : acc),
        null,
      );
      const lastSeenAt = weeklyLastSeen.reduce<string | null>(
        (acc, ts) => (ts == null ? acc : acc == null || ts > acc ? ts : acc),
        null,
      );
      return {
        key: p.key,
        sessionsCount,
        firstSeenAt,
        lastSeenAt,
        windowCost,
        windowPct,
        // shareOfWindow filled in a second pass below — needs the
        // total across all rows first.
        shareOfWindow: null as number | null,
      };
    });
  type TableRow = ProjectsTableRow & Pick<Partial<ProjectPresentationRow>, 'source' | 'antigravity'>;
  const baseRows: TableRow[] = isClaude
    ? legacyRows
    : (sourceRows ?? []).map((row) => ({
        key: row.key,
        displayKey: row.label,
        source: row.source,
        sessionsCount: row.sessionsCount,
        firstSeenAt: row.firstSeenAt,
        lastSeenAt: row.lastSeenAt,
        windowCost: row.cost,
        antigravity: row.antigravity,
        windowPct: null,
        shareOfWindow: row.pct,
      }));
  // Second pass: fill shareOfWindow now that totalWindowCost is known.
  // Stored as 0–100 so `fmt.pct0` renders directly (matches `windowPct`).
  const totalWindowCost = baseRows.reduce((s, r) => s + (r.windowCost ?? 0), 0);
  for (const r of baseRows) {
    r.shareOfWindow =
      totalWindowCost > 0 && r.windowCost != null ? (r.windowCost / totalWindowCost) * 100 : null;
  }

  // Apply override when set; otherwise fall back to cost-desc (spec §3.4
  // "Default sort: cost desc"). `applyTableSort` does NOT mutate its
  // input — slice() inside.
  const columns = isAntigravity
    ? PROJECTS_COLUMNS.filter((column) => column.id !== 'used_pct') : PROJECTS_COLUMNS;
  const tableRows: TableRow[] = sortOverride
    ? applyTableSort(baseRows, PROJECTS_COLUMNS, sortOverride)
    : applyTableSort(baseRows, PROJECTS_COLUMNS, {
        column: 'cost',
        direction: 'desc',
      });

  const activeRows = tableRows.filter((r) => r.windowCost == null || r.windowCost > 0);
  const collapsedRows = activeRows.slice(0, ACTIVE_COLLAPSE_LIMIT);
  const hiddenWhenCollapsed = tableRows.length - collapsedRows.length;
  const visibleRows = tableExpanded ? tableRows : collapsedRows;
  const canExpand = hiddenWhenCollapsed > 0;

  // Mobile (≤640w) — drives the sort-cycle pill + inline drill anchor.
  // Issue #73.
  const isMobile = useIsMobile();

  // #834 S2 (#775) — the ONE owner of the project-detail request, hoisted
  // ABOVE the mobile/desktop branch below. Both mount points render this same
  // state, so crossing the breakpoint moves where the drill appears and
  // nothing else: no unmount, no reset to `data == null`, no second request.
  //
  // The hook's contract is preserved exactly as it was inside the panel. Its
  // dependency array stays `[projectKey, windowWeeks, token]`; none of those
  // is viewport-derived, which is why the refetch came from REMOUNTING rather
  // than from a changing dependency. Passing `null` when the drill is not
  // shown is the hook's own documented idle state — it clears its data, its
  // 404 arm and its in-flight guard — so hoisting does not start a request the
  // two mounts would not have made.
  const projectDetail = useProjectDetail(
    isClaude ? selectedKey : null, windowWeeks,
  );

  // Resolve the current cycle position from the persisted sort override
  // — when none is set we're on cost-desc (the table's default), which
  // is index 0 of the cycle. Unknown overrides (e.g. legacy values) fall
  // back to index 0 too so the next tap snaps to a known position.
  const currentMobileSortIdx = (() => {
    if (!sortOverride) return 0;
    const i = PROJECTS_MOBILE_SORT_CYCLE.findIndex(
      (s) =>
        s.column === sortOverride.column && s.direction === sortOverride.direction,
    );
    return i === -1 ? 0 : i;
  })();
  const cycleMobileSort = (): void => {
    const next =
      PROJECTS_MOBILE_SORT_CYCLE[
        (currentMobileSortIdx + 1) % PROJECTS_MOBILE_SORT_CYCLE.length
      ];
    dispatch({
      type: 'SET_TABLE_SORT',
      table: 'projects',
      override: { column: next.column, direction: next.direction },
    });
  };
  const mobileSortLabel = PROJECTS_MOBILE_SORT_CYCLE[currentMobileSortIdx];

  // Spec §3.7 keyboard bindings. Bindings re-register each render so the
  // closures capture the latest selectedKey / visibleRows / windowWeeks
  // / yMode — useKeymap accepts the re-registration cost in exchange
  // for not needing refs for every captured value (its docstring
  // explicitly allows this trade-off). `0` maps to 12w by convention
  // (`0` reads as "max").
  //
  // Every binding gates on `isProjectsTopmost()` — when the share /
  // composer overlay is layered above ProjectsModal, those surfaces only
  // register Escape at `overlay` scope, so single-char keys (1/4/8/0/s)
  // and named keys (ArrowUp/ArrowDown/Enter) would otherwise fall
  // through to these `modal`-scope bindings and silently mutate the
  // hidden Projects state under the overlay. The gate keeps the user's
  // share-view stable until they dismiss the overlay.
  //
  // We deliberately do NOT add `openModal === 'projects'` here because
  // ProjectsModal mounts only via ModalRoot when `openModal` is already
  // `'projects'`, so the component's mount-lifetime guarantees that;
  // adding the check would also break component-in-isolation unit tests
  // that render <ProjectsModal /> without dispatching OPEN_MODAL.
  const isProjectsTopmost = (): boolean =>
    getState().shareModal === null && getState().composerModal === null;
  useKeymap([
    {
      key: '1',
      scope: 'modal',
      when: isProjectsTopmost,
      action: () => savePref('projectsWindowWeeks', 1),
    },
    {
      key: '4',
      scope: 'modal',
      when: isProjectsTopmost,
      action: () => savePref('projectsWindowWeeks', 4),
    },
    {
      key: '8',
      scope: 'modal',
      when: isProjectsTopmost,
      action: () => savePref('projectsWindowWeeks', 8),
    },
    {
      key: '0',
      scope: 'modal',
      when: isProjectsTopmost,
      action: () => savePref('projectsWindowWeeks', 12),
    },
    {
      key: 's',
      scope: 'modal',
      when: isProjectsTopmost,
      action: () =>
        savePref('projectsTrendYMode', yMode === 'share' ? 'absolute' : 'share'),
    },
    {
      key: 'ArrowUp',
      scope: 'modal',
      when: isProjectsTopmost,
      action: () => {
        if (visibleRows.length === 0) return;
        const idx = visibleRows.findIndex((r) => r.key === selectedKey);
        const next = idx <= 0 ? visibleRows.length - 1 : idx - 1;
        setSelectedKey(visibleRows[next].key);
      },
    },
    {
      key: 'ArrowDown',
      scope: 'modal',
      when: isProjectsTopmost,
      action: () => {
        if (visibleRows.length === 0) return;
        const idx = visibleRows.findIndex((r) => r.key === selectedKey);
        const next = idx === -1 || idx === visibleRows.length - 1 ? 0 : idx + 1;
        setSelectedKey(visibleRows[next].key);
      },
    },
    {
      key: 'Enter',
      scope: 'modal',
      when: isProjectsTopmost,
      action: () => {
        if (selectedKey) {
          if (isClaude) setSelectedKey(null);
          else onRowClick(selectedKey);
        } else if (visibleRows.length > 0) {
          setSelectedKey(visibleRows[0].key);
        }
      },
    },
  ]);

  return (
    <Modal
      // #750 S4 D2/D6: the buckets are billing CYCLES. `windowWeeks` is a
      // frozen wire name; only the rendered noun changes.
      title={isAntigravity ? 'Projects'
        : `Projects · last ${windowWeeks} ${windowWeeks === 1 ? 'cycle' : 'cycles'}`}
      accentClass="accent-magenta"
      headerExtras={
        <ShareIcon
          panel="projects"
          placement="modal"
          triggerId="projects-modal"
          dataTestId="share-icon-projects-modal"
          onClick={() =>
            dispatch(openShareModal('projects', 'projects-modal', { windowWeeks }))
          }
        />
      }
    >
      <div className="projects-modal-body">
        {!isAntigravity && <div className="projects-controls">
          <div className="projects-control-group" role="radiogroup" aria-label="Window">
            {WINDOW_PILLS.map((w) => (
              <button
                key={`window-${w}`}
                type="button"
                role="radio"
                aria-checked={windowWeeks === w}
                aria-label={`${w} ${w === 1 ? 'cycle' : 'cycles'}`}
                className={`pill ${windowWeeks === w ? 'on' : ''}`}
                disabled={!isClaude}
                title={!isClaude ? 'Provider-native project history is unavailable' : undefined}
                onClick={() => savePref('projectsWindowWeeks', w)}
              >
                {w}
              </button>
            ))}
            {/* Bare-number pills keep the unit visible; each radio includes
                it in its accessible name. `0` still selects 12 cycles. */}
            <span className="projects-window-unit" aria-hidden="true">cycles</span>
          </div>
          <span className="sep" aria-hidden="true">|</span>
          <div className="projects-control-group" role="radiogroup" aria-label="Y-axis">
            <button
              type="button"
              role="radio"
              aria-checked={yMode === 'share'}
              className={`pill ${yMode === 'share' ? 'on' : ''}`}
              onClick={() => savePref('projectsTrendYMode', 'share')}
            >
              share %
            </button>
            <button
              type="button"
              role="radio"
              aria-checked={yMode === 'absolute'}
              className={`pill ${yMode === 'absolute' ? 'on' : ''}`}
              onClick={() => savePref('projectsTrendYMode', 'absolute')}
            >
              $ absolute
            </button>
          </div>
        </div>}

        {/* #620 S1 D2/D13 — the definitions in rendered text, under the
            selector whose window both of them are relative to. */}
        {!isAntigravity && <p className="projects-caption">{PROJECTS_WINDOW_CAPTION}</p>}
        {/* #620 S1 D1 — the merged-fold clause, gated on the SELECTION as well
            as on the R8 decoration signal. The sentence names a Claude fold,
            so on the Codex tab it would describe a population this table's
            figures are not computed over. Under All the ranking does fold
            every Claude account into one row set, so it stays there. */}
        {(isClaude || source === 'all') && providerIsDecorated(env, 'claude') && (
          <p className="projects-caption projects-merged-note">
            {PROJECTS_MERGED_ACCOUNTS_NOTE}
          </p>
        )}

        {actual > 0 && actual < requested && (
          <div className="projects-notice">
            Showing {actual} cycle{actual === 1 ? '' : 's'} (need more history for the full window).
          </div>
        )}

        {!isClaude && (
          <div className="projects-notice m-unavailable">
            {isAntigravity ? sourceRows == null
              ? emptyCopy(env, source, 'Project totals are unavailable.')
              : span == null ? LOCAL_HISTORY : `${span}. ${LOCAL_HISTORY}`
              : sourceRows == null
              ? 'Project metadata is unavailable; accounting remains current.'
              : 'Provider-native project totals are available for the current source window; historical window controls are unavailable.'}
          </div>
        )}

        {isClaude && trend ? (
          <ProjectsTrendChart
            trend={trend}
            yMode={yMode}
            windowWeeks={windowWeeks}
            onProjectSelect={(key) => setSelectedKey(key)}
          />
        ) : !isClaude && rankedRows.length > 0 ? (
          <ProjectsRankedBars
            total={totalWindowCost}
            series={rankedRows.slice(0, 6).map((row) => ({
              key: row.key,
              bucket_path: row.label,
              label: row.label,
              weekly: [row.cost],
              cost: row.cost,
            }))}
            onProjectSelect={onRowClick}
          />
        ) : (
          <div className="projects-ranked panel-empty m-unavailable" data-testid="projects-ranked-bars">
            {withheldCopy ?? (sourceRows == null
              ? 'Project attribution unavailable.'
              : 'No project activity in this source window.')}
          </div>
        )}

        {isMobile && (
          <button
            type="button"
            className="projects-mobile-sort"
            data-testid="projects-mobile-sort"
            onClick={cycleMobileSort}
            aria-label="Cycle sort column"
          >
            Sort: {mobileSortLabel.label} {mobileSortLabel.arrow}
          </button>
        )}

        <table className="projects-table">
          <SortableHeader
            columns={columns}
            override={sortOverride}
            onChange={(next) =>
              dispatch({ type: 'SET_TABLE_SORT', table: 'projects', override: next })
            }
            accentVar="--accent-magenta"
          />
          <tbody>
            {visibleRows.map((r) => (
              <Fragment key={r.key}>
                <tr
                  data-testid="projects-table-row"
                  data-cost={r.windowCost}
                  data-sessions={r.sessionsCount}
                  aria-expanded={isClaude && selectedKey === r.key}
                  className={isClaude && selectedKey === r.key ? 'selected' : ''}
                  tabIndex={0}
                  onClick={() => onRowClick(r.key)}
                  onKeyDown={(e) => {
                    // SH-3: keep the native table `row` role but make the row
                    // operable — Enter/Space selects, same as a click.
                    if (e.key === 'Enter' || e.key === ' ') {
                      e.preventDefault();
                      e.stopPropagation();
                      onRowClick(r.key);
                    }
                  }}
                >
                  <td className="project">
                    <ProjectLabel label={r.displayKey ?? r.key} />
                    {r.source && <span className={`source-chip source-chip--${r.source}`}>{PROVIDER_LABEL[r.source]}</span>}
                  </td>
                  <td>{r.sessionsCount}</td>
                  <td className={`started first-seen${!isClaude && r.firstSeenAt == null ? ' m-unavailable' : ''}`}>
                    {fmt.dateShort(r.firstSeenAt, ctx) ?? (isClaude ? '—' : 'Unavailable')}
                  </td>
                  <td className={`started last-seen${!isClaude && r.lastSeenAt == null ? ' m-unavailable' : ''}`}>
                    {fmt.dateShort(r.lastSeenAt, ctx) ?? (isClaude ? '—' : 'Unavailable')}
                  </td>
                  <td className={costClass(r.windowCost)}><CostFigure cost={r.windowCost} antigravity={r.antigravity} /></td>
                  {!isAntigravity && <td className={!isClaude && r.windowPct == null ? 'm-unavailable' : undefined}>{r.windowPct == null ? (isClaude ? '—' : 'Unavailable') : fmt.pct0(r.windowPct)}</td>}
                  <td>{r.shareOfWindow == null ? '—' : fmt.pct0(r.shareOfWindow)}</td>
                </tr>
                {isClaude && isMobile && selectedKey === r.key && (
                  <tr className="projects-drill-row" aria-hidden="false">
                    <td colSpan={7}>
                      <ProjectsDrillPanel
                        projectKey={r.key}
                        windowWeeks={windowWeeks}
                        detail={projectDetail}
                      />
                    </td>
                  </tr>
                )}
              </Fragment>
            ))}
          </tbody>
        </table>

        {canExpand && (
          <button
            type="button"
            className="projects-table-toggle"
            data-testid="projects-table-toggle"
            aria-expanded={tableExpanded}
            onClick={() => setTableExpanded((v) => !v)}
          >
            {tableExpanded
              ? `Show top ${ACTIVE_COLLAPSE_LIMIT} active`
              : `Show all ${tableRows.length} projects (+${hiddenWhenCollapsed})`}
          </button>
        )}

        {isClaude && !isMobile && selectedKey && (
          <ProjectsDrillPanel
            projectKey={selectedKey}
            windowWeeks={windowWeeks}
            detail={projectDetail}
          />
        )}

        <KeyHintFooter
          className="projects-modal-footer-hint"
          data-testid="projects-modal-footer-hint"
          hints={[
            ...(isAntigravity ? [] : [{ keys: <><kbd>1</kbd>/<kbd>4</kbd>/<kbd>8</kbd>/<kbd>0</kbd></>, label: 'window' }]),
            { keys: <kbd>↑↓</kbd>, label: 'row' },
            { keys: <kbd>Enter</kbd>, label: 'drill' },
            ...(isAntigravity ? [] : [{ keys: <kbd>s</kbd>, label: 'share/$' }]),
            { keys: <kbd>Esc</kbd>, label: 'close' },
          ]}
        />
      </div>
    </Modal>
  );
}

export function ProjectsModal() {
  const source = useSyncExternalStore(
    subscribeStore,
    () => getState().openModalSource ?? getState().activeSource,
  );
  return <CanonicalProjectsModal source={source} />;
}
