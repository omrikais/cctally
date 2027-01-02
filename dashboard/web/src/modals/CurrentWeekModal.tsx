import { FigureNotes, ModelsTable, TokenTiles } from '../components/AntigravityFigures';
import { Milestones, MilestoneTable, WindowsTable, windowName } from '../components/AntigravityQuota';
import { envelopeNow } from '../lib/alertScope';
import { allProviders } from '../lib/allComposition';
import {
  LOCAL_HISTORY, partText, POOL_LABEL, unreadCopy, weekSpend, windowProblem,
} from '../lib/antigravity';
import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  useSyncExternalStore,
  type ReactNode,
} from 'react';
import { scopeProviderFor, useAccountScope, useScopedSnapshot } from '../hooks/useScopedSnapshot';
import { useClaudeWeek } from '../hooks/useClaudeWeek';
import { useDisplayTz } from '../hooks/useDisplayTz';
import { useKeymap } from '../hooks/useKeymap';
import { Modal } from './Modal';
import { ShareIcon } from '../components/ShareIcon';
import { PanelReadFailure } from '../components/PanelReadFailure';
import { PanelSkeleton } from '../components/PanelSkeleton';
import {
  CODEX_STALE_CYCLE_NOTE,
  CODEX_HERO_RECONCILING_NOTE,
  CURRENT_WEEK_HERO_TRIGGER_ID,
  codexIngestBacklogNote,
} from '../components/HeroStrip';
import { fmt, spendWindowLabel, type FmtCtx } from '../lib/fmt';
import { dispatch, getState, subscribeStore, topmostStoreFocusLayer } from '../store/store';
import type { Binding } from '../store/keymap';
import {
  NO_CURRENT_READING_LABEL,
  claudeWeekReason,
  type ClaudeWeekSelection,
} from '../store/claudeWeek';
import { openShareModal } from '../store/shareSlice';
import { resolveSourceView } from '../store/sourceView';
import { shouldShowMilestoneTicks } from '../lib/milestoneTicks';
import {
  codexCurrentWeekly,
  codexDollarsPerPercent,
  codexLiveQuotaKeys,
  panelReadState,
  type ProviderReadState,
} from '../lib/dashboardPresentation';
import { combinedPresentation, warningForDomain } from '../lib/sourceGating';
import { SourceChip } from '../panels/sourcePanel';
import { fetchWeekDetail, stepWeek } from './milestoneHistory';
import type {
  AntigravityMilestoneEntry,
  AntigravityMilestoneSet,
  AntigravityQuotaDomain,
  AntigravityQuotaWindow,
  CodexQuotaDomain,
  CodexQuotaMilestoneRow,
  CodexSourceData,
  AllCombinedLeg,
  AllSourceData,
  DashboardSelection,
  Envelope,
  Milestone,
  FiveHourMilestone,
  FiveHourCredit,
  PanelReadId,
  SourceEntry,
  SourceName,
  WeekDetailBlock,
  ObservationGapRun,
  WeekDetailPayload,
  WeekIndexEntry,
} from '../types/envelope';

const EMPTY_BINDINGS: Binding[] = [];

function clamp0_100(v: number | null | undefined): number {
  if (v == null || !isFinite(v)) return 0;
  return Math.max(0, Math.min(100, v));
}

function formatWeekWindow(
  weekLabel: string | null | undefined,
  resetIso: string | null | undefined,
  ctx: FmtCtx,
): string {
  // F1: literal " UTC" suffixes are gone — `fmt.datetimeShortZ` (used for
  // the reset cell below) carries the offset itself, and the week-label
  // pill is a pure date range, so no offset-tail is appropriate here.
  const endShort = fmt.dateShort(resetIso, ctx);
  if (weekLabel) return weekLabel;
  if (endShort) return `Resets ${endShort}`;
  return '—';
}

function formatCycleRange(entry: WeekIndexEntry, ctx: FmtCtx): string {
  const start = fmt.dateShort(entry.start_at_utc, ctx);
  const end = fmt.dateShort(entry.end_at_utc, ctx);
  return start && end ? `${start}–${end}` : entry.label;
}

// #620 S1 — a week whose exact bounds were never recorded.
//
// An install carrying a `week_start_at IS NULL` milestone with no matching
// snapshot row produces an index entry with both bounds null. That row is now
// reachable (the ValueError that used to empty the whole index for those
// installs was fixed in this session), and every consumer below tolerates the
// null — but tolerating it silently left the pill showing a bare date and the
// reset cell showing a dash, with nothing saying why either was short. It
// carries real milestones, so it must render them AND state what is missing.
export const BOUNDS_MISSING_NOTE =
  'This cycle\u2019s exact start and reset were never recorded, so its range and '
  + 'reset time cannot be shown. The milestones below are unaffected.';

export function hasNoRecordedBounds(entry: WeekIndexEntry | null): boolean {
  return entry != null && entry.start_at_utc == null && entry.end_at_utc == null;
}

function hasDistinctNominalReset(entry: WeekIndexEntry): boolean {
  const effectiveEnd = entry.end_at_utc ? Date.parse(entry.end_at_utc) : Number.NaN;
  const nominalReset = entry.resets_at_utc ? Date.parse(entry.resets_at_utc) : Number.NaN;
  return Number.isFinite(effectiveEnd)
    && Number.isFinite(nominalReset)
    && nominalReset > effectiveEnd;
}

// Split a percent float into integer and ".decimal%" tail so the modal
// can style them as two spans (<span class="int">17</span><span
// class="unit">.4%</span>).
function splitBigNum(pct: number | null | undefined): [string, string] {
  if (pct == null || !isFinite(pct)) return ['—', ''];
  const s = (+pct).toFixed(1);
  const dot = s.indexOf('.');
  if (dot === -1) return [s, '.0%'];
  return [s.slice(0, dot), s.slice(dot) + '%'];
}

// Dedup milestones < 3% apart; keep first, drop near follow-ups.
function dedupeTicks<T extends { percent: number | null | undefined }>(ms: T[]): T[] {
  const kept: T[] = [];
  const sorted = [...ms].sort((a, b) => (a.percent ?? 0) - (b.percent ?? 0));
  for (const m of sorted) {
    if (m.percent == null) continue;
    if (kept.length && m.percent - (kept[kept.length - 1].percent ?? 0) < 3) continue;
    kept.push(m);
  }
  return kept;
}

function msSub(ms: Milestone[]): string | null {
  if (!Array.isArray(ms) || ms.length < 2) return null;
  const marg = ms.map((m) => m.marginal_usd).filter((v): v is number => v != null && isFinite(v));
  const avg = marg.length ? marg.reduce((a, b) => a + b, 0) / marg.length : null;
  const latestPct = ms[ms.length - 1].percent;
  const parts: string[] = [];
  if (avg != null) parts.push('avg marginal ' + fmt.usd2Accounting(avg));
  if (latestPct != null) parts.push('latest at ' + latestPct + '%');
  return parts.length ? parts.join(' · ') : null;
}

// Spec §5.3 — entry kinds for the merged 5h milestone stream. Credits
// and milestones interleave chronologically; the rendered row varies
// per ``kind``.
type FhStreamEntry =
  | { kind: 'milestone'; ts: string; data: FiveHourMilestone }
  | { kind: 'credit'; ts: string; data: FiveHourCredit };

function buildFhStream(
  milestones: FiveHourMilestone[],
  credits: FiveHourCredit[],
): FhStreamEntry[] {
  const entries: FhStreamEntry[] = [];
  for (const m of milestones) {
    entries.push({ kind: 'milestone', ts: m.captured_at_utc, data: m });
  }
  for (const c of credits) {
    entries.push({ kind: 'credit', ts: c.effective_reset_at_utc, data: c });
  }
  // Lexicographic compare is chronological on ISO-8601 UTC-Z strings.
  entries.sort((a, b) => a.ts.localeCompare(b.ts));
  return entries;
}

function milestoneFiveHourPercent(
  weekly: CodexQuotaMilestoneRow,
  fiveHour: CodexQuotaMilestoneRow[],
): number | null {
  if (weekly.five_hour_percent != null) return weekly.five_hour_percent;
  const crossedAt = Date.parse(weekly.captured_at);
  const eligible = fiveHour.filter((row) => {
    const capturedAt = Date.parse(row.captured_at);
    const resetsAt = row.resets_at ? Date.parse(row.resets_at) : Number.POSITIVE_INFINITY;
    return capturedAt <= crossedAt && crossedAt < resetsAt;
  });
  eligible.sort((a, b) => Date.parse(b.captured_at) - Date.parse(a.captured_at));
  return eligible[0]?.percent ?? null;
}

// ── Hero-modal historical-milestone navigation (spec §4) ───────────────
//
// Shared per-provider navigation state: which week/cycle is selected (null
// == the live current week), whether a block-step wants the current week's
// full payload, the fetched detail (or fetch error), and the selected block.
// Selection is modal-local and resets on (re)mount — `ModalRoot` unmounts
// the modal on close, so a fresh open always starts on the current week.

interface MilestoneNav<T = WeekDetailPayload> {
  index: WeekIndexEntry[];
  // #960 — false when `weekKey: null` is an account without a current cycle
  // rather than a live one, which changes what the older step opens.
  hasCurrent: boolean;
  weekKey: string | null;              // null == current week
  setWeekKey: (k: string | null) => void;
  selectedEntry: WeekIndexEntry | null;
  currentEntry: WeekIndexEntry | null;
  detail: T | null;
  // The current cycle's previous detail while a newer one loads; `heldBlocks`
  // decides whether its blocks may still be shown.
  heldDetail: T | null;
  loading: boolean;
  error: { status?: number; code?: string } | null;
  vanished: boolean;
  wantDetail: boolean;
  blockRequested: boolean;
  pendingBlockStep: -1 | 1 | null;
  requestCurrentDetail: (dir: -1 | 1) => void;
  clearPendingBlockStep: () => void;
  retry: () => void;
  blockSel: string | number | null;
  setBlockSel: (b: string | number | null) => void;
}

interface NavSelection {
  // The view, focus mode and account this selection was made in.
  scope: string;
  weekKey: string | null;
  blockSel: string | number | null;
  wantDetail: boolean;
  pendingBlockStep: -1 | 1 | null;
}

function initialSelection(scope: string): NavSelection {
  return { scope, weekKey: null, blockSel: null, wantDetail: false, pendingBlockStep: null };
}

interface NavResult<T> {
  // The request identity (`fetchKey`) this outcome answers.
  key: string;
  // The same identity without the stamp: which cycle it describes.
  cycle: string | null;
  payload?: T;
  error?: { status?: number; code?: string };
}

// #1179 — the reads behind one provider's cycle section.
interface CycleReads {
  cycle: ProviderReadState;
  milestones: ProviderReadState;
  fiveHour: ProviderReadState;
  index: ProviderReadState;
}

function cycleReads(
  env: Envelope | null, source: SourceName, accountKey: string | null,
): CycleReads {
  const read = (panel: PanelReadId) => panelReadState(env, source, panel, accountKey)[0];
  return {
    cycle: read('current-week'),
    milestones: read('milestones'),
    fiveHour: read('five-hour-milestones'),
    index: read('week-index'),
  };
}

function CycleReadFailure({
  read, noun, hasRows, sentence,
}: { read: ProviderReadState; noun: string; hasRows: boolean; sentence?: string | null }) {
  return (
    <PanelReadFailure
      source={read.source} noun={noun} retrying={read.retrying} hasRows={hasRows}
      className="empty-state" sentence={sentence}
    />
  );
}

function useMilestoneNav<T = WeekDetailPayload>(
  source: SourceName,
  index: WeekIndexEntry[],
  // #416 — the account whose `cycle_index` produced `index`, or null for "All
  // accounts". It rides the detail fetch as `?account=` and is part of the
  // fetch key, so switching the chip re-fetches instead of re-showing the
  // previous account's cycle. #836: Claude passes the displayed account on a
  // decorated store (`current_week.account_key`) and null otherwise.
  accountKey: string | null = null,
  // A decorated Claude block can be first or last among the account-owned
  // rows for the same window. Fetch to know its actual position before nav.
  // #1224 — so does a current cycle whose latest block has closed
  // (`latestBlockClosed`): only the detail still describes that block.
  eagerCurrentBlocks = false,
  // #960 — what the selection belongs to. An account alone does not name it:
  // "All accounts" and a focus on the owner show the same account, and moving
  // between them is a switch like any other.
  scope = accountKey ?? '',
  hasCurrent = true,
  // #1179 — `index` could not be read, so a cycle missing from it is not gone.
  indexFailed = false,
): MilestoneNav<T> {
  // #836 §5.8 — scope-owned navigation state. Every selection belongs to the
  // scope it was made in, and is derived from that identity
  // during render: on the render where the account changes, the selection is
  // already the new account's current cycle, with no selected block, no
  // pending step, no stale error and no stale detail. Resetting in an effect
  // instead would commit one frame of the previous account's cycle under the
  // new account's label — and since cycle keys and stamps can be identical
  // across accounts, that cycle may even resolve in the new index. Switching
  // the Codex account chip replaces the whole cycle index the same way.
  const [selection, setSelection] = useState<NavSelection>(() => initialSelection(scope));
  // Adopt the new scope in state too (React re-renders before committing), so
  // flipping back to an earlier account cannot revive its old selection.
  if (selection.scope !== scope) setSelection(initialSelection(scope));
  const sel = selection.scope === scope ? selection : initialSelection(scope);
  const { weekKey, blockSel, wantDetail, pendingBlockStep } = sel;
  // Fetched/error state is tagged with the request identity (`fetchKey`,
  // which carries the account) and its cycle. An error is only ever read back
  // for the exact request that produced it, a payload also for a later request
  // of the same cycle and scope.
  const [result, setResult] = useState<NavResult<T> | null>(null);
  const reqSeq = useRef(0);

  const currentEntry = useMemo(() => index.find((e) => e.is_current) ?? null, [index]);
  const listedEntry = useMemo(
    () => (weekKey == null ? currentEntry : index.find((e) => e.key === weekKey) ?? null),
    [weekKey, index, currentEntry],
  );
  // The selected past cycle as the last readable index listed it. It names the
  // same request while the index is unreadable, so the loaded detail stays.
  const [lastListed, setLastListed] = useState<WeekIndexEntry | null>(null);
  if (weekKey != null && listedEntry != null && listedEntry !== lastListed) {
    setLastListed(listedEntry);
  }
  const selectedEntry = listedEntry
    ?? (indexFailed && weekKey != null && lastListed?.key === weekKey ? lastListed : null);
  const vanished = weekKey != null && listedEntry == null && !indexFailed;

  // Updates from a stale scope (an effect or handler of the previous account)
  // land on a selection the current scope ignores and replaces.
  const updateSelection = useCallback(
    (fn: (prev: NavSelection) => NavSelection) =>
      setSelection((prev) => fn(prev.scope === scope ? prev : initialSelection(scope))),
    [scope],
  );
  // A block-step / week-step resets the selected block back to the default.
  const setWeekKey = useCallback(
    (k: string | null) => updateSelection(() => ({ ...initialSelection(scope), weekKey: k })),
    [scope, updateSelection],
  );
  const setBlockSel = useCallback(
    (b: string | number | null) => updateSelection((prev) => ({ ...prev, blockSel: b })),
    [updateSelection],
  );
  const clearPendingBlockStep = useCallback(
    () => updateSelection((prev) => ({ ...prev, pendingBlockStep: null })),
    [updateSelection],
  );

  // #1224 — a block chosen on the current cycle, or a step still waiting for the
  // detail. It keeps the detail once the reason it was loaded for has passed:
  // a new live block must not take the reader off the block they stepped to.
  const blockRequested = weekKey == null && (blockSel != null || pendingBlockStep != null);

  // Fetch policy (spec §4): historic selection always fetches; the current
  // week fetches when its entry is multi-segment (envelope is
  // active-segment-only) OR once a block-step asks for the full payload.
  const shouldFetch =
    selectedEntry != null && !vanished && (
      weekKey != null ||
      (selectedEntry.segment_count ?? 0) > 1 ||
      // #750 S4 §5.3: a current single-segment cycle with an observation gap
      // has a reason to fetch, because the disclosure lives on the detail
      // payload and the envelope's active-segment rows carry no runs.
      selectedEntry.has_observation_gap === true ||
      eagerCurrentBlocks ||
      blockRequested ||
      wantDetail
    );
  const fetchCycle = shouldFetch && selectedEntry ? `${scope}|${selectedEntry.key}` : null;
  const fetchKey = fetchCycle != null ? `${fetchCycle}|${selectedEntry!.detail_stamp}` : null;
  // A prior response remains in state until the new fetch settles. Never
  // expose another cycle's as the selected cycle's facts during that interval
  // (or on error).
  const settled = fetchKey != null && result?.key === fetchKey ? result : null;
  const earlierDetail = settled == null && fetchCycle != null
    && result?.cycle === fetchCycle ? result.payload ?? null : null;
  // #1255 — the same past cycle's earlier detail stays while a newer one loads.
  // Every Codex ingest moves the stamp of every cycle, so without it an open
  // past cycle would collapse to its Loading line again and again.
  const detail = settled?.payload ?? (weekKey != null ? earlierDetail : null);
  const error = settled?.error ?? null;
  // The current cycle's figures come from the envelope, so its earlier detail
  // is offered separately, for its blocks alone (`heldBlocks`).
  const heldDetail = weekKey == null ? earlierDetail : null;
  // Derived, not set by the effect: the render that first names a request is
  // already loading, unless this past cycle still has its earlier detail.
  const loading = fetchKey != null && settled == null && detail == null;

  const doFetch = useCallback(() => {
    if (!selectedEntry || fetchKey == null) return;
    const seq = ++reqSeq.current;
    const key = fetchKey;
    const cycle = fetchCycle;
    // A retry drops its own failed attempt so the request reads as loading.
    setResult((prev) => (prev?.key === key ? null : prev));
    fetchWeekDetail<T>(source, selectedEntry, accountKey)
      .then((payload) => {
        if (seq !== reqSeq.current) return; // only the latest live request resolves
        setResult({ key, cycle, payload });
      })
      .catch((e: { status?: number; code?: string }) => {
        if (seq !== reqSeq.current) return;
        setResult({ key, cycle, error: { status: e?.status, code: e?.code } });
      });
  }, [source, selectedEntry, accountKey, fetchKey, fetchCycle]);

  useEffect(() => {
    // Current week rendered purely from the envelope — nothing to fetch.
    if (fetchKey == null) return undefined;
    doFetch();
    // A changed request (another cycle, stamp or account) and unmount both
    // invalidate whatever this one still has outstanding.
    return () => { reqSeq.current++; };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [fetchKey]);

  const retry = useCallback(() => doFetch(), [doFetch]);
  const requestCurrentDetail = (dir: -1 | 1) => {
    updateSelection((prev) => ({
      ...prev,
      pendingBlockStep: dir,
      // A detail loaded for its blocks is not one the milestones wait for: a
      // step must not let its loading or failure hide them.
      wantDetail: prev.wantDetail || !(eagerCurrentBlocks || blockRequested),
    }));
    if (error) doFetch();
  };

  return {
    index, hasCurrent, weekKey, setWeekKey, selectedEntry, currentEntry, detail, heldDetail,
    loading, error, vanished, wantDetail, blockRequested, pendingBlockStep, requestCurrentDetail,
    clearPendingBlockStep, retry, blockSel, setBlockSel,
  };
}

function WeekNavChip({
  nav,
  pillText,
  accentClass,
  singleId,
  unitNoun,
  accountLabel,
}: {
  nav: Pick<MilestoneNav, 'index' | 'hasCurrent' | 'weekKey' | 'setWeekKey'>;
  pillText: string;
  accentClass: string;
  singleId: (v: string) => string | undefined;
  // #556 S4 — the unit this navigator steps through, used verbatim in the two
  // buttons' accessible names. #750 S4: both providers step CYCLES. Claude's
  // index comes from `build_claude_week_index`, which emits one entry per
  // effective reset-defined cycle, so on a credited week two adjacent steps
  // stay inside one subscription week. Required rather than defaulted, so a
  // new call site has to state which unit it steps, and passed explicitly
  // rather than derived from the accent class or the provider string.
  unitNoun: string;
  // #836 U2 — the displayed account's existing label, beside the pill in the
  // block row's quiet sub-text style. Present only on a decorated store.
  accountLabel?: string;
}) {
  const { index, hasCurrent, weekKey, setWeekKey } = nav;
  const olderTarget = stepWeek(index, weekKey, 1, hasCurrent);
  const newerTarget = weekKey == null
    ? null
    : (stepWeek(index, weekKey, -1, hasCurrent) ?? null);
  const canOlder = olderTarget != null;
  // Newer than the current week is impossible; from a historic week, the
  // "newer" step can land back on the current week (represented as null).
  const canNewer = weekKey != null;
  return (
    <div className={`m-chipstrip mcw-weeknav`} id={singleId('mcw-badges')}>
      <button
        type="button"
        className={`m-pill ${accentClass} mcw-weeknav-btn`}
        aria-label={`Older ${unitNoun}`}
        disabled={!canOlder}
        onClick={() => { if (olderTarget != null) setWeekKey(olderTarget); }}
      >
        ‹
      </button>
      <span className={`m-pill ${accentClass}`} id={singleId('mcw-week-pill')}>{pillText}</span>
      {accountLabel != null && <span className="mcw-ms-sub">{accountLabel}</span>}
      <button
        type="button"
        className={`m-pill ${accentClass} mcw-weeknav-btn`}
        aria-label={`Newer ${unitNoun}`}
        disabled={!canNewer}
        onClick={() => { if (weekKey != null) setWeekKey(newerTarget); }}
      >
        ›
      </button>
    </div>
  );
}

// #882 — what the two amounts are where a crossing was recorded above its
// block's frozen close. The CLI's `five-hour-breakdown` says the same.
function frozenCloseExplanation(basis: WeekDetailBlock['cost_basis']): string {
  const close = basis === 'lastObservation' ? 'the frozen total at its last observation'
    : basis === 'windowEnd' ? "the frozen total at the window's end"
      : "the block's frozen total";
  return `The milestone is the amount observed at the crossing; the close is ${close}.`;
}

interface BlockNavWindow {
  block_start_at?: string | null;
  five_hour_resets_at?: string | null;
  crossed_seven_day_reset?: boolean;
  account_key?: string;
  account_label?: string;
}

function BlockNavHeaderFrame({
  blockCount,
  selectedIndex,
  block,
  onStep,
  ctx,
  singleId,
  accentClass,
}: {
  blockCount: number;
  selectedIndex: number;
  block: BlockNavWindow | null;
  onStep: (dir: -1 | 1) => void;
  ctx: FmtCtx;
  singleId: (v: string) => string | undefined;
  accentClass: string;
}) {
  const crossed = !!block?.crossed_seven_day_reset;
  const startShort = fmt.startedShort(block?.block_start_at, ctx, { noSuffix: true });
  const endShort = fmt.startedShort(block?.five_hour_resets_at, ctx, { noSuffix: true });
  return (
    <div className="mcw-mshead mcw-blocknav" id={singleId('mcw-blocknav')}>
      <button
        type="button"
        className={`m-pill ${accentClass} mcw-blocknav-btn`}
        aria-label="Older block"
        disabled={selectedIndex <= 0}
        onClick={() => onStep(-1)}
      >
        ‹
      </button>
      <span className={`m-pill ${accentClass}`}>
        {crossed ? '⚡ ' : ''}Block {selectedIndex + 1} of {blockCount}
      </span>
      {block != null && <span className="mcw-ms-sub">{startShort} → {endShort}</span>}
      {block?.account_key != null && (
        <span className="mcw-ms-sub">{block.account_label ?? block.account_key}</span>
      )}
      <button
        type="button"
        className={`m-pill ${accentClass} mcw-blocknav-btn`}
        aria-label="Newer block"
        disabled={selectedIndex >= blockCount - 1}
        onClick={() => onStep(1)}
      >
        ›
      </button>
    </div>
  );
}

function BlockNavHeader({
  blocks,
  selectedIndex,
  onStep,
  ctx,
  singleId,
  accentClass,
}: {
  blocks: WeekDetailBlock[];
  selectedIndex: number;
  onStep: (dir: -1 | 1) => void;
  ctx: FmtCtx;
  singleId: (v: string) => string | undefined;
  accentClass: string;
}) {
  return (
    <BlockNavHeaderFrame
      blockCount={blocks.length}
      selectedIndex={selectedIndex}
      block={blocks[selectedIndex] ?? null}
      onStep={onStep}
      ctx={ctx}
      singleId={singleId}
      accentClass={accentClass}
    />
  );
}

function CurrentBlockNavHeader({
  blockCount,
  block,
  onStep,
  ctx,
  singleId,
  accentClass,
}: {
  blockCount: number;
  block: BlockNavWindow | null;
  onStep: (dir: -1 | 1) => void;
  ctx: FmtCtx;
  singleId: (v: string) => string | undefined;
  accentClass: string;
}) {
  return (
    <BlockNavHeaderFrame
      blockCount={blockCount}
      selectedIndex={blockCount - 1}
      block={block}
      onStep={onStep}
      ctx={ctx}
      singleId={singleId}
      accentClass={accentClass}
    />
  );
}

function PendingAccountBlockNavHeader({
  block, ctx, singleId, accentClass,
}: {
  block: BlockNavWindow | null;
  ctx: FmtCtx;
  singleId: (v: string) => string | undefined;
  accentClass: string;
}) {
  // The live account's position among same-window rows is unknowable until
  // detail arrives. Keep the known live block visible without claiming it is
  // the last of N or enabling a direction that may not exist.
  return (
    <div className="mcw-mshead mcw-blocknav" id={singleId('mcw-blocknav')}>
      <button type="button" className={`m-pill ${accentClass} mcw-blocknav-btn`}
        aria-label="Older block" disabled>‹</button>
      <span className={`m-pill ${accentClass}`}>Current block</span>
      {block != null && (
        <span className="mcw-ms-sub">
          {fmt.startedShort(block.block_start_at, ctx, { noSuffix: true })}
          {' → '}
          {fmt.startedShort(block.five_hour_resets_at, ctx, { noSuffix: true })}
        </span>
      )}
      <button type="button" className={`m-pill ${accentClass} mcw-blocknav-btn`}
        aria-label="Newer block" disabled>›</button>
    </div>
  );
}

function BlockDetailLoading({ id }: { id?: string }) {
  return (
    <p className="empty-state" id={id} role="status">
      Loading block detail…
    </p>
  );
}

function BlockDetailFailed({ accentClass, onRetry }: { accentClass: string; onRetry: () => void }) {
  return (
    <p className="empty-state">
      Couldn’t load this block.{' '}
      <button type="button" className={`m-pill ${accentClass}`} onClick={onRetry}>Retry</button>
    </p>
  );
}

// #1224 — the current cycle has blocks and none of them is live. Claude's
// envelope then describes no block at all, and Codex's list leaves out a window
// without activity that `block_count` counts, so its newest row need not be
// block N. The latest block's times and crossings come from the cycle detail.
function latestBlockHasClosed(index: WeekIndexEntry[], liveBlock: unknown): boolean {
  return liveBlock == null && (index.find((e) => e.is_current)?.block_count ?? 0) > 0;
}

// #1224 — any new entry moves the detail stamp, and the block on screen would
// blank on each one. An earlier detail may stand in only for what the reader is
// already looking at: the block they chose, or the latest closed block while the
// cycle still counts the same blocks. A new block makes the old list wrong.
function heldBlocks(
  nav: MilestoneNav, latestBlockClosed: boolean, isChosen: (b: WeekDetailBlock) => boolean,
): WeekDetailBlock[] | null {
  const blocks = nav.heldDetail?.blocks;
  if (blocks == null) return null;
  const holds = nav.blockSel != null
    ? blocks.some(isChosen)
    : latestBlockClosed && blocks.length === nav.currentEntry?.block_count;
  return holds ? blocks : null;
}

function fiveHoursAfter(startAt: string | null | undefined): string | null {
  const startMs = Date.parse(startAt ?? '');
  return Number.isFinite(startMs)
    ? new Date(startMs + 5 * 60 * 60 * 1000).toISOString()
    : null;
}

function VanishedState({ onBack }: { onBack: () => void }) {
  return (
    <section className="modal-current-week">
      <p className="empty-state">This cycle is no longer available.</p>
      <p className="empty-state">
        <button type="button" className="m-pill accent-green" onClick={onBack}>
          Back to current
        </button>
      </p>
    </section>
  );
}

function CurrentWeekShell({
  embedded,
  title,
  accentClass,
  headerExtras,
  children,
}: {
  embedded: boolean;
  title: string;
  accentClass: string;
  headerExtras: ReactNode;
  children: ReactNode;
}) {
  if (embedded) return <>{children}</>;
  return (
    <Modal
      title={title}
      accentClass={accentClass}
      headerExtras={headerExtras}
      triggerId={CURRENT_WEEK_HERO_TRIGGER_ID}
    >
      {children}
    </Modal>
  );
}

// Flatten a Claude week-detail payload into weekly-table rows with a
// full-width credit divider between consecutive segments (spec §4, Q4).
type WeeklyRow =
  | { kind: 'ms'; m: Milestone; key: string }
  | { kind: 'divider'; effectiveAt: string; priorPercent: number | null; key: string };

// #750 S4 §5.2. The note the milestone table needs about its own gaps,
// composed HERE from the route's structured runs rather than received as a
// rendered sentence. Every instant goes through `fmt`, the browser's
// display-timezone chokepoint; a server-rendered sentence would carry the
// server's idea of the viewer's zone.
//
// It matches the CLI's sentence except for the trailing `(observation_gap)`
// token, which that surface needs because its cell prints the bare token
// while this one reads `observation gap` in words.
// The elapsed span between the previous crossing and this run's observation,
// in the CLI's own words. It mirrors `_observation_gap_span`
// (bin/_cctally_percent_breakdown.py) branch for branch — seconds below a
// minute, whole truncated minutes below an hour, one-decimal hours above it —
// rather than reusing `fmt.gapDuration`, which abbreviates to "min" / "h" and
// would make the two sentences differ in more than the trailing token.
// A non-positive or unparseable span yields null and the clause is dropped,
// which is also what a run that opens the ladder produces.
function observationGapSpan(
  startIso: string | null | undefined,
  endIso: string | null | undefined,
): string | null {
  if (!startIso || !endIso) return null;
  const start = Date.parse(startIso);
  const end = Date.parse(endIso);
  if (!isFinite(start) || !isFinite(end)) return null;
  const seconds = (end - start) / 1000;
  if (!(seconds > 0)) return null;
  if (seconds < 60) {
    const whole = Math.max(1, Math.trunc(seconds));
    return `${whole} ${whole === 1 ? 'second' : 'seconds'}`;
  }
  if (seconds < 3600) {
    const minutes = Math.floor(seconds / 60);
    return `${minutes} ${minutes === 1 ? 'minute' : 'minutes'}`;
  }
  return `${toFixed1HalfEven(seconds / 3600)} hours`;
}

// Python's `f"{x:.1f}"` breaks a tie to EVEN; `Number.toFixed(1)` breaks it
// upward, so a 4500-second gap read "1.2 hours" in the CLI and "1.3 hours"
// here. `captured_at_utc` is stamped at whole seconds, so exact ties are
// reachable — the ties are the gaps of 4500, 6300, 8100, 9900 … seconds,
// every 1800 rather than every 3600.
//
// A double lies exactly on a one-decimal midpoint only when it is an odd
// multiple of a quarter, and multiplying by 4 is exact, so `quarters` admits no
// near-miss. A one-decimal midpoint is an odd multiple of 1/20, and that is
// exactly representable only when it is also an odd multiple of 1/4, so the
// test is an exact characterisation rather than a heuristic: 1.05 is not
// representable, `1.05 * 4` is not an integer, and it correctly falls through
// to `toFixed`, which already rounds the exact binary value the way Python does
// everywhere except at a tie.
function toFixed1HalfEven(value: number): string {
  const quarters = value * 4;
  if (Number.isInteger(quarters) && quarters % 2 !== 0) {
    const lower = Math.floor(value * 10);
    const even = lower % 2 === 0 ? lower : lower + 1;
    return (even / 10).toFixed(1);
  }
  return value.toFixed(1);
}

function observationGapNotes(
  runs: ObservationGapRun[] | null | undefined,
  ctx: Parameters<typeof fmt.startedShort>[1],
): string[] {
  if (!runs || runs.length === 0) return [];
  return runs.map((run) => {
    // `noSuffix`, deliberately, though the CLI's twin appends an offset
    // (§5.2). The milestone table this note sits directly above carries the
    // timezone in its `Crossed (<offsetLabel>)` header, and `observed_at_utc`
    // is a value in that very column.
    // Appending the offset here would print the timezone twice within one line
    // of vertical space and would leave the note the only datetime in the
    // dialog carrying one.
    const observed = fmt.startedShort(run.observed_at_utc, ctx, { noSuffix: true });
    let head = `Observation gap: ${run.first_percent}%-${run.last_percent}% `
      + `were all recorded from one observation at ${observed}`;
    const span = observationGapSpan(run.previous_crossed_at_utc, run.observed_at_utc);
    if (span !== null) head += `, ${span} after the previous crossing`;
    return `${head}. Their marginal costs are not separable.`;
  });
}


function flattenClaudeWeekly(detail: WeekDetailPayload): { rows: WeeklyRow[]; count: number } {
  const rows: WeeklyRow[] = [];
  detail.segments.forEach((seg, si) => {
    if (si > 0) {
      const d = detail.dividers[si - 1];
      if (d) {
        rows.push({
          kind: 'divider', effectiveAt: d.effective_at_utc,
          priorPercent: d.prior_percent, key: `div-${si}`,
        });
      }
    }
    (seg.milestones as Milestone[]).forEach((m) => {
      rows.push({ kind: 'ms', m, key: `ms-${seg.key}-${m.percent}` });
    });
  });
  const count = detail.segments.reduce((n, s) => n + s.milestones.length, 0);
  return { rows, count };
}

// The choices these two views made before the server published its own (#1222).
// Reached only for `legacy`: an older server, or no live weekly window.
// #373: a separate model pool stays listed but is never the account's week.
function legacyLiveWeeklies(quota: CodexQuotaDomain | null | undefined) {
  const liveKeys = codexLiveQuotaKeys(quota);
  return (quota?.histories ?? []).filter((row) => (
    row.window_minutes === 10_080 && !row.model_scoped && liveKeys.has(row.key)
  ));
}

function legacyActiveWeekly(quota: CodexQuotaDomain | null | undefined) {
  const first = legacyLiveWeeklies(quota)[0];
  return quota?.summary.active.find((row) => row.key === first?.key);
}

function legacyWeeklyHistory(quota: CodexQuotaDomain | null | undefined) {
  return legacyLiveWeeklies(quota).sort((a, b) => (
    (b.current_percent ?? -1) - (a.current_percent ?? -1)
      || (b.captured_at ?? '').localeCompare(a.captured_at ?? '')
  ))[0];
}

// #416 QA P0-B — the honest "All accounts" cycle state.
//
// The hero that opens this modal already blanks percent and reset under All
// accounts precisely because independent quota allowances are never blended
// (D6). The modal was nonetheless rendering ONE representative account's
// ladder — pill, big number, $/1%, "N crossed" and every milestone row — with
// no account named anywhere in the dialog. Blending the crossings instead would
// violate D6 outright (a merged percentage ladder is not a quantity that
// exists), so the honest and more useful state is the per-account strip in
// table form. Spend and tokens come from the same `accounts[]` cards the hero
// renders; percentage and reset come from that card's own
// `account_scopes` child, through `codexCurrentWeekly`.
// `accounts[].weeklyPercent` is deliberately null for a totals-only
// unattributed card even when its retained weekly window is live, so the card
// field cannot serve as liveness. Nothing is summed or averaged.
function CodexPerAccountCycleTable({
  accounts,
  codex,
  ctx,
}: {
  accounts: NonNullable<CodexSourceData['accounts']>;
  codex: CodexSourceData;
  ctx: FmtCtx;
}) {
  return (
    <div data-testid="codex-cycle-per-account">
      <p className="mcw-ms-sub" data-testid="codex-cycle-per-account-note">
        Each account has its own quota cycle, so there is no single merged
        percentage ladder. Spend and tokens below are each account&rsquo;s own —
        pick an account chip to open its milestones.
      </p>
      <table className="m-histable mcw-table mcw-per-account-table">
        <thead>
          <tr>
            <th>Account</th>
            <th className="num">Used %</th>
            <th>Resets ({ctx.offsetLabel})</th>
            <th className="num">Spent</th>
            <th className="num">Tokens</th>
          </tr>
        </thead>
        <tbody>
          {accounts.map((card) => {
            const quota = codex.account_scopes?.[card.accountKey]?.quota;
            const selection = codexCurrentWeekly(quota);
            const activeWeekly = selection.kind === 'live'
              ? selection.active
              : selection.kind === 'legacy' ? legacyActiveWeekly(quota) : undefined;
            return (
              <tr
                key={card.accountKey}
                data-account-key={card.accountKey}
                className={card.unattributed ? 'is-unattributed' : undefined}
              >
                <td>{card.label}</td>
                <td className="num">{fmt.pct1(activeWeekly?.current_percent)}</td>
                <td className="d">{fmt.datetimeShortZ(activeWeekly?.resets_at, ctx)}</td>
                <td className="num">
                  {fmt.usd2(card.spendUsd)}
                  {/* #564 — this row's total covers the bounded fallback
                      window, not the "native 7-day quota" the chip above the
                      table claims. A compact qualifier rather than a sentence:
                      the row already carries a label and two figures. */}
                  {card.spendWindow != null && (
                    <span
                      className="mcw-spend-window"
                      data-testid="cycle-row-window"
                    >
                      {spendWindowLabel(card.spendWindow)}
                    </span>
                  )}
                </td>
                <td className="num">{fmt.tokens(card.totalTokens)}</td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}

function CodexIngestBacklogDisclosure({ note }: { note: string | null }) {
  if (note == null) return null;
  return (
    <p className="mcw-ms-sub" data-testid="codex-ingest-backlog-note">
      {note}
    </p>
  );
}

function CodexCurrentCycleModal({
  env,
  ctx,
  embedded = false,
}: {
  env: Envelope | null;
  ctx: FmtCtx;
  embedded?: boolean;
}) {
  const codex = env?.sources?.codex?.data as CodexSourceData | undefined;
  const hero = codex?.hero;
  const cycle = hero?.cycle;
  // #456 — unlike the stale-cycle note below, ingest backlog has no account or
  // source-tab scope. It qualifies every current Codex total derived from this
  // store, including the per-account landing table and the embedded All modal.
  const ingestBacklogNote = codexIngestBacklogNote(codex?.ingest_backlog);
  // #556 S5 §5.4 — under All the Codex focus slot is what qualifies this
  // route, so a focused account reaches its own cycle detail from the
  // combined tab exactly as it does from the Codex tab.
  // `embedded` is the All-providers variant of this same component, so the
  // view it belongs to is All and the slot it reads is the All Codex one.
  const selection: DashboardSelection = embedded ? 'all' : 'codex';
  const accountScope = useAccountScope(selection, scopeProviderFor(selection));
  const accountKey = accountScope.accountKey;
  // #564 — under focus this modal reads `hero.cost_usd`, which for an account
  // with no live cycle is that card's bounded fallback total. The "spent" key
  // below names the window so the figure is not read as the 7-day quota the
  // chipstrip announces.
  const focusedSpendWindow = accountScope.card?.spendWindow ?? null;
  // #416 QA P0-B — "All accounts" on a decorated Codex provider. `accounts` is
  // emitted ONLY above one real account (R8), so a single-account install can
  // never take this branch and its modal is byte-identical. `accountKey` is
  // also null for the EMBEDDED All-providers variant, which carries the same
  // defect and gets the same honest state.
  const perAccountCycles = accountKey == null
    && Array.isArray(codex?.accounts)
    && codex!.accounts!.length > 0;
  // #416 — under account focus `env` is already the scoped envelope, so this is
  // that ACCOUNT's own cycle index (built from its own cluster representative).
  // It is never interchangeable with the parent's or a sibling's: reusing the
  // parent index here would render account A's milestone history on B's hero.
  // An account with no cycle emits `()` — an honest empty history.
  const cycleIndex: WeekIndexEntry[] = Array.isArray(codex?.quota.cycle_index)
    ? codex!.quota.cycle_index!
    : [];
  const reads = cycleReads(env, 'codex', accountKey);
  const cycleUnread = reads.cycle.status === 'failed';
  const indexFailed = reads.index.status === 'failed';
  // #373: the account's 5h window, not merely the first 300-minute row. The
  // retained foreign-pool 5h rows sit on the PRIMARY slot and Codex stopped
  // emitting standard 300-minute windows on 2026-07-12, so an unfiltered
  // `.find` resolves to the foreign pool whenever the standard history is
  // absent — which then anchors the current block and the 5h milestone filter.
  const fiveHourHistory = codex?.quota.histories.find(
    (row) => row.window_minutes === 300 && !row.model_scoped,
  );
  const currentFiveHourBlock = codex?.quota.blocks.find((row) =>
    row.window_minutes === 300
    && !row.model_scoped
    && row.is_active
    && !row.orphaned
    && (
      fiveHourHistory?.forecast.resets_at == null
      || row.resets_at === fiveHourHistory.forecast.resets_at
    )
  ) ?? null;
  const latestBlockClosed = !perAccountCycles
    && latestBlockHasClosed(cycleIndex, currentFiveHourBlock);
  const nav = useMilestoneNav(
    'codex', cycleIndex, accountKey, latestBlockClosed, accountKey ?? '', true, indexFailed,
  );
  const {
    weekKey, setWeekKey, selectedEntry, detail, loading, error, vanished,
    blockSel, setBlockSel, requestCurrentDetail, wantDetail, pendingBlockStep,
    clearPendingBlockStep,
  } = nav;
  const isHistoric = weekKey != null;
  // #564 review P3: the trailing window describes `hero.cost_usd` only. Once a
  // historic cycle is selected the figure below becomes that CYCLE's last
  // milestone, so the window would name a period the number does not cover.
  // Reachable for the unattributed sentinel, which can own a cycle index (a
  // boundary with no quota identity is filed under `unattributed`) while still
  // taking the bounded fallback branch that publishes `spendWindow`.
  const spentWindow = isHistoric ? null : focusedSpendWindow;

  // #1222 — the weekly window the server resolved, so this view shows the one
  // the account card shows. With `none` both rows stay empty and the percent
  // blanks; only `legacy` chooses for itself.
  const weeklySelection = codexCurrentWeekly(codex?.quota);
  const history = weeklySelection.kind === 'live'
    ? weeklySelection.history
    : weeklySelection.kind === 'legacy' ? legacyWeeklyHistory(codex?.quota) : undefined;
  const activeHistory = weeklySelection.kind === 'live'
    ? weeklySelection.active
    : codex?.quota.summary.active.find((row) => row.key === history?.key);
  const envCurrentPercent = history?.current_percent
    ?? activeHistory?.current_percent
    ?? null;
  const cycleStart = cycle?.start_at ? Date.parse(cycle.start_at) : Number.NaN;
  const cycleEnd = cycle?.resets_at ? Date.parse(cycle.resets_at) : Number.NaN;
  const allMilestones = codex?.quota.milestones ?? [];
  const inCycle = (row: CodexQuotaMilestoneRow) => {
    const capturedAt = Date.parse(row.captured_at);
    return Number.isFinite(cycleStart) && Number.isFinite(cycleEnd)
      ? cycleStart <= capturedAt && capturedAt < cycleEnd
      : true;
  };
  const envWeeklyMilestones = allMilestones
    // A crossing without a `quota_key` must not match "no current window".
    .filter((row) => weeklySelection.kind !== 'none'
      && row.window_minutes === 10_080
      && row.quota_key === history?.key
      && row.resets_at === cycle?.resets_at
      && inCycle(row))
    .sort((a, b) => a.percent - b.percent || a.captured_at.localeCompare(b.captured_at));
  const currentBlockPreview: BlockNavWindow | null = currentFiveHourBlock
    ? {
      block_start_at: currentFiveHourBlock.start_at,
      five_hour_resets_at: currentFiveHourBlock.end_at,
      crossed_seven_day_reset: false,
    }
    : null;
  const envFiveHourMilestones = allMilestones
    .filter((row) => row.window_minutes === 300
      && row.quota_key === fiveHourHistory?.key
      && inCycle(row));

  // Historic cycles read their figures from the fetched payload's single
  // segment; the current cycle stays envelope-driven. The navigator moves
  // before that payload arrives, and until then (or after a failed request) the
  // CURRENT envelope has no authority over the selected cycle (#1255).
  const hasSelectedCycleFacts = !isHistoric || detail != null;
  // The reader asked for this detail, so its Loading and error lines take the
  // milestones' place. One loaded only for a closed block must not hide them.
  const detailRequested = isHistoric || wantDetail;
  const weeklyMilestones = isHistoric
    ? ((detail?.segments[0]?.milestones ?? []) as CodexQuotaMilestoneRow[])
    : envWeeklyMilestones;
  const fiveHourMilestones = isHistoric
    ? (detail?.blocks ?? []).flatMap((b) => (b.milestones as CodexQuotaMilestoneRow[]))
    : envFiveHourMilestones;
  // A past cycle's ledger comes from its own fetch, not from this frame.
  const milestonesFailed = !isHistoric && reads.milestones.status === 'failed';
  const weeklyUnread = milestonesFailed && weeklyMilestones.length === 0;
  const weeklyPending = !isHistoric && reads.milestones.status === 'loading'
    && weeklyMilestones.length === 0;
  const lastMilestone = weeklyMilestones[weeklyMilestones.length - 1];
  const currentPercent = isHistoric
    ? (detail ? lastMilestone?.percent ?? 0 : null)
    : envCurrentPercent;

  const pct = clamp0_100(currentPercent);
  const [bigInt, bigUnit] = splitBigNum(currentPercent);
  const spent = isHistoric
    ? lastMilestone?.cumulative_usd ?? null
    : hero?.cost_usd ?? null;
  const dpp = !isHistoric
    ? codexDollarsPerPercent(codex, currentPercent, activeHistory)
    : spent != null && currentPercent != null && currentPercent > 0
      ? spent / currentPercent
      : null;
  const weeklyTicks = dedupeTicks(
    weeklyMilestones.map((r) => ({ ...r, percent: r.percent })),
  );

  // Block navigator over the fetched cycle's 5h blocks. Codex carries no
  // per-block envelope stream, so the block view is fully detail-driven for
  // BOTH historic cycles and the current cycle (spec Q2-A): the current
  // cycle's first block-step, or a latest block that has closed (#1224),
  // fetches the cycle detail, then blocks render from the payload (default =
  // last block). The herobar + weekly table stay envelope-driven for the
  // current cycle, so the fetch never disturbs the live big number.
  const currentHasBlocks = !isHistoric && (selectedEntry?.block_count ?? 0) > 0;
  const readyBlocks = detail != null
    ? (detailRequested || latestBlockClosed || nav.blockRequested ? detail.blocks : null)
    : heldBlocks(nav, latestBlockClosed, (b) => (b.key ?? b.five_hour_window_key) === blockSel);
  const blocksReady = readyBlocks != null;
  const blocks: WeekDetailBlock[] = readyBlocks ?? [];
  const hasBlocks = blocks.length > 0;
  const activeBlockIndex = !isHistoric
    ? blocks.reduce((found, block, index) => (!block.is_closed ? index : found), -1)
    : -1;
  const defaultBlockIndex = activeBlockIndex >= 0
    ? activeBlockIndex
    : (hasBlocks ? blocks.length - 1 : -1);
  const selectedBlockIndex = (() => {
    if (!hasBlocks) return -1;
    if (blockSel != null) {
      const i = blocks.findIndex((b) => (b.key ?? b.five_hour_window_key) === blockSel);
      if (i >= 0) return i;
    }
    return defaultBlockIndex;
  })();
  useEffect(() => {
    if (pendingBlockStep == null || detail == null || !blocksReady) return;
    if (hasBlocks) {
      const next = selectedBlockIndex + pendingBlockStep;
      if (next >= 0 && next < blocks.length) {
        const b = blocks[next];
        setBlockSel(b.key ?? b.five_hour_window_key ?? null);
      }
    }
    clearPendingBlockStep();
  }, [
    blocks, blocksReady, clearPendingBlockStep, detail, hasBlocks,
    pendingBlockStep, selectedBlockIndex, setBlockSel,
  ]);
  const stepBlock = (dir: -1 | 1) => {
    // The current cycle's first block-step fetches the cycle payload once; the
    // effect then re-renders with the nav (spec Q2-A).
    if (!isHistoric && !blocksReady) { requestCurrentDetail(dir); return; }
    if (!hasBlocks) return;
    const next = selectedBlockIndex + dir;
    if (next < 0 || next >= blocks.length) return;
    const b = blocks[next];
    setBlockSel(b.key ?? b.five_hour_window_key ?? null);
  };

  const pill = isHistoric && selectedEntry
    ? formatCycleRange(selectedEntry, ctx)
    : (cycle
      ? `${fmt.dateShort(cycle.start_at, ctx)} → ${fmt.dateShort(cycle.resets_at, ctx)}`
      : 'Native 7-day cycle unavailable');
  const resetCell = isHistoric && selectedEntry
    ? selectedEntry.resets_at_utc ?? selectedEntry.end_at_utc
    : cycle?.resets_at;
  const resetLabel = isHistoric && selectedEntry && hasDistinctNominalReset(selectedEntry)
    ? 'nominal reset'
    : 'reset';
  const singleId = (value: string) => embedded ? undefined : value;

  // #556 S4 F8 - when this presenter is embedded under a provider heading in
  // the All modal, its own section headings drop one level. Left at h3 they
  // would be apparent PEERS of the provider section that contains them, which
  // is a worse hierarchy than no heading at all.
  const SecTag = embedded ? 'h4' : 'h3';

  // Keyboard (single-provider variants only; embedded registers nothing).
  const bindings = useMemo<Binding[]>(() => {
    const isTopmost = () =>
      topmostStoreFocusLayer(getState()) === 'panel' && getState().openModal === 'current-week';
    return [
      { key: 'ArrowDown', scope: 'modal', when: isTopmost, action: () => { const t = stepWeek(cycleIndex, weekKey, 1); if (t != null) setWeekKey(t); } },
      { key: 'ArrowUp', scope: 'modal', when: isTopmost, action: () => { if (weekKey != null) setWeekKey(stepWeek(cycleIndex, weekKey, -1)); } },
      { key: 'ArrowLeft', scope: 'modal', when: isTopmost, action: () => stepBlock(-1) },
      { key: 'ArrowRight', scope: 'modal', when: isTopmost, action: () => stepBlock(1) },
    ];
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [cycleIndex, weekKey, selectedBlockIndex, blocks.length, blocksReady, error]);
  // The per-account state offers no cycle navigator, so it registers no
  // cycle-step bindings either — an arrow press must not silently fetch the
  // representative account's historic cycle behind a table that never shows it.
  useKeymap(embedded || perAccountCycles ? EMPTY_BINDINGS : bindings);

  const showShare = weekKey == null;
  const headerExtras = showShare ? (
    <ShareIcon
      panel="current-week"
      placement="modal"
      triggerId="current-week-modal"
      onClick={() => dispatch(openShareModal('current-week', 'current-week-modal'))}
    />
  ) : null;

  if (vanished) {
    return (
      <CurrentWeekShell embedded={embedded} title="Cycle — per-percent milestones" accentClass="accent-orange" headerExtras={headerExtras}>
        <VanishedState onBack={() => setWeekKey(null)} />
      </CurrentWeekShell>
    );
  }

  if (perAccountCycles) {
    return (
      <CurrentWeekShell
        embedded={embedded}
        title="Current Cycle — per-account quota"
        accentClass="accent-orange"
        headerExtras={headerExtras}
      >
        <section className="modal-current-week" data-source="codex" data-per-account="">
          <div className="m-chipstrip" id={singleId('mcw-badges')}>
            <span className="m-pill accent-orange" id={singleId('mcw-week-pill')}>All accounts</span>
            <span className="m-pill accent-orange">native 7-day quota</span>
          </div>
          <CodexIngestBacklogDisclosure note={ingestBacklogNote} />
          <CodexPerAccountCycleTable accounts={codex!.accounts!} codex={codex!} ctx={ctx} />
        </section>
      </CurrentWeekShell>
    );
  }

  return (
    <CurrentWeekShell
      embedded={embedded}
      title={isHistoric ? 'Cycle — per-percent milestones' : 'Current Cycle — per-percent milestones'}
      accentClass="accent-orange"
      headerExtras={headerExtras}
    >
      <section className="modal-current-week" data-source="codex">
        {cycleIndex.length > 0 || isHistoric ? (
          <WeekNavChip nav={nav} pillText={pill} accentClass="accent-orange" singleId={singleId} unitNoun="cycle" />
        ) : (
          <div className="m-chipstrip" id={singleId('mcw-badges')}>
            <span className="m-pill accent-orange" id={singleId('mcw-week-pill')}>{pill}</span>
            <span className="m-pill accent-orange">native 7-day quota</span>
          </div>
        )}
        {cycleUnread && !isHistoric ? (
          <CycleReadFailure read={reads.cycle} noun="current cycle" hasRows={false} />
        ) : indexFailed && (
          <CycleReadFailure read={reads.index} noun="cycle history" hasRows={cycleIndex.length > 0} />
        )}
        {/* #350 — this modal renders cost, percent and cycle bounds without
            consulting freshness, and `providerReason` checks only warnings and
            cycle nullity, so a stale-but-valid cycle is otherwise invisible
            here. Disclosure only: nothing above is gated on it. Suppressed for
            a historic cycle (evidence age is irrelevant there) and for the
            EMBEDDED All variant, which per spec §3.7 shows the All-local §3.5
            reason and nothing more; a visible All-tab stale marker is a
            deliberate §4 follow-up. */}
        {/* #769 S6 / #753 QA P2 — the Codex-only view surfaced no qualification
            at all during a projection gap, because `providerReason` is read
            only on the combined All path: the drill-down silently dropped the
            caveat the hero had just made. Suppressed when `embedded` for the
            same reason the stale note is — the All section already prints the
            reason above this component, and printing it twice is noise. */}
        {!embedded && !isHistoric && hero?.update_state === 'updating' ? (
          <p className="mcw-ms-sub" data-testid="codex-hero-reconciling-note">
            {CODEX_HERO_RECONCILING_NOTE}
          </p>
        ) : null}
        {/* #1222 — not beside the reconciling note: "this spend is current" is
            untrue while the spend is retained. */}
        {!embedded && !isHistoric && hero?.cycle_freshness === 'stale'
          && hero.update_state !== 'updating' ? (
          <p className="mcw-ms-sub" data-testid="codex-cycle-stale-note">
            {CODEX_STALE_CYCLE_NOTE}
          </p>
        ) : null}
        {!isHistoric ? (
          <CodexIngestBacklogDisclosure note={ingestBacklogNote} />
        ) : null}

        {/* The index supplies the historic dates, but not the figures: an
            outstanding or failed detail request is not 0% or 0 crossed. */}
        {hasSelectedCycleFacts && <>
        <div className="mcw-herobar">
          <div className="mcw-bignum" id={singleId('mcw-bignum')}>
            <span className="int">{bigInt}</span>
            <span className="unit">{bigUnit}</span>
          </div>
          <div className="mcw-pbar-wrap">
            <div className="mcw-pbar">
              <div className="fill" id={singleId('mcw-fill')} style={{ width: pct + '%' }} />
              {shouldShowMilestoneTicks(pct) && (
                <div className="ticks" id={singleId('mcw-ticks')}>
                  {weeklyTicks.map((row) => (
                    <div key={row.key} className="tick" data-p={String(row.percent)} style={{ left: clamp0_100(row.percent) + '%' }} />
                  ))}
                </div>
              )}
              <div className="marker" id={singleId('mcw-marker')} style={{ left: pct + '%' }} />
            </div>
            <div className="mcw-pscale">
              <span>0%</span><span>25%</span><span>50%</span><span>75%</span><span>100%</span>
            </div>
          </div>
          <div className="mcw-mini" id={singleId('mcw-mini')}>
            <div className="s">
              <span className="k">
                {spentWindow == null
                  ? 'spent'
                  : `spent · ${spendWindowLabel(spentWindow)}`}
              </span>
              <span className="v v-magenta">{fmt.usd2(spent)}</span>
            </div>
            <div className="s"><span className="k">$ / 1%</span><span className="v v-cyan">{fmt.usd3(dpp)}</span></div>
            <div className="s"><span className="k">{resetLabel}</span><span className="v">{fmt.datetimeShortZ(resetCell, ctx)}</span></div>
          </div>
          {/* Outside `.mcw-mini`, matching the Claude leg. That element is a
              wrapping flex row of stat cells, so a paragraph nested in it is
              laid out as a fourth flex ITEM — beside the reset cell at wide
              widths, on a second flex line at narrow ones, and taking the
              row's 18px gap on top of its own margin. */}
          {isHistoric && hasNoRecordedBounds(selectedEntry) && (
            <p className="mcw-bounds-missing">{BOUNDS_MISSING_NOTE}</p>
          )}
        </div>

        <SecTag className="m-sec sec-ms">
          <svg className="icon" aria-hidden="true"><use href="/static/icons.svg#hash" /></svg>
          Milestones
        </SecTag>
        <div className="mcw-mshead">
          <span className="m-pill accent-orange" id={singleId('mcw-ms-count')}>{weeklyUnread ? 'unavailable'
            : weeklyPending ? 'loading' : `${weeklyMilestones.length} crossed`}</span>
          <span className="mcw-ms-sub">Derived from retained OpenAI quota observations</span>
        </div>
        {milestonesFailed && !cycleUnread && (
          <CycleReadFailure read={reads.milestones} noun="milestones" hasRows={!weeklyUnread} />
        )}
        </>}
        {weeklyUnread ? null : weeklyPending ? <PanelSkeleton /> : (loading && detailRequested)
          || (!hasSelectedCycleFacts && !error) ? (
          <p className="empty-state">Loading…</p>
        ) : error && detailRequested ? (
          <p className="empty-state">
            Couldn’t load this cycle.{' '}
            <button type="button" className="m-pill accent-orange" onClick={() => nav.retry()}>Retry</button>
          </p>
        ) : (
        <table className="m-histable mcw-table" id={singleId('mcw-table')}>
          <thead>
            <tr>
              <th>%</th>
              <th>Crossed ({ctx.offsetLabel})</th>
              <th className="num">Cumulative $</th>
              <th className="num">Marginal $</th>
              <th className="num">5h %</th>
            </tr>
          </thead>
          <tbody id={singleId('mcw-rows')}>
            {weeklyMilestones.length === 0 ? (
              <tr><td colSpan={5} className="empty-state">No integer-percent crossing has been retained in this cycle yet.</td></tr>
            ) : weeklyMilestones.map((row) => (
              <tr key={row.key}>
                <td><span className="m-pill accent-orange pct-cell">{row.percent}</span></td>
                <td className="d">{fmt.startedShort(row.captured_at, ctx, { noSuffix: true })}</td>
                <td className="num">{fmt.usd2(row.cumulative_usd)}</td>
                <td className="num"><span className="m-marginal">{fmt.usd2(row.marginal_usd)}</span></td>
                <td className="num"><span className="m-fh">{fmt.pct0(milestoneFiveHourPercent(row, fiveHourMilestones))}</span></td>
              </tr>
            ))}
          </tbody>
        </table>
        )}

        {hasSelectedCycleFacts && (!error || !detailRequested) && (
          hasBlocks ? (
            <>
              <SecTag className="m-sec sec-ms sec-5h">
                <svg className="icon" aria-hidden="true"><use href="/static/icons.svg#activity" /></svg>
                5h blocks
              </SecTag>
              <BlockNavHeader
                blocks={blocks}
                selectedIndex={selectedBlockIndex}
                onStep={stepBlock}
                ctx={ctx}
                singleId={singleId}
                accentClass="accent-orange"
              />
            </>
          ) : currentHasBlocks ? (
            // Current cycle with retained blocks but no fetched payload yet:
            // render the same complete navigator as historic cycles from the
            // compact index + active-block envelope. The first older step
            // still lazily fetches detail before applying its direction; with
            // no active block that fetch is already under way.
            <>
              <SecTag className="m-sec sec-ms sec-5h">
                <svg className="icon" aria-hidden="true"><use href="/static/icons.svg#activity" /></svg>
                5h blocks
              </SecTag>
              <CurrentBlockNavHeader
                blockCount={selectedEntry?.block_count ?? 0}
                block={currentBlockPreview}
                onStep={stepBlock}
                ctx={ctx}
                singleId={singleId}
                accentClass="accent-orange"
              />
              {loading ? <BlockDetailLoading id={singleId('mcw-block-loading')} />
                : error ? <BlockDetailFailed accentClass="accent-amber" onRetry={nav.retry} /> : null}
            </>
          ) : !isHistoric && (milestonesFailed || indexFailed) ? null : (
            <p className="mcw-ms-sub">No 5h data retained for this cycle.</p>
          )
        )}
      </section>
    </CurrentWeekShell>
  );
}

function ClaudeCurrentWeekModal({
  selection,
  reads,
  view,
  hydrating,
  ctx,
  display,
  embedded = false,
}: {
  // #1179 — the outcome of the reads behind `selection`, from the same caller.
  reads: CycleReads;
  // #960 — the cycle to show, already resolved for `view`: the focused
  // account's own, or the owner's when nothing is focused. This component
  // never reads the envelope, so it cannot show another account's figures.
  selection: ClaudeWeekSelection;
  view: DashboardSelection;
  // The page is still assembling its first full frame.
  hydrating: boolean;
  ctx: FmtCtx;
  display: ReturnType<typeof useDisplayTz>;
  embedded?: boolean;
}) {
  const cw = selection.currentWeek;
  // The focused account has no current cycle to stand on, for whatever reason.
  const absent = selection.focused && selection.state !== 'available';
  // The cycle carries its own milestones and history, so without it neither has
  // a line of its own.
  const cycleFailed = reads.cycle.status === 'failed';
  const cycleUnread = cycleFailed && cw == null;
  const indexFailed = cycleUnread || reads.index.status === 'failed';
  const index: WeekIndexEntry[] = absent
    ? selection.pastIndex
    : Array.isArray(cw?.week_index) ? cw!.week_index! : [];
  // #836 §5.8: the displayed account, published only on a decorated store.
  // It scopes the navigator and every detail fetch (U1) and labels the cycle
  // pill (U2); a decorated current week fetches its detail eagerly to learn the
  // account's real block order.
  // While the week is unreadable the last card still names the account, so the
  // open past cycle stays open.
  const [lastCard, setLastCard] = useState(cw);
  if (cw != null && cw !== lastCard) setLastCard(cw);
  const owner = cw ?? (cycleUnread ? lastCard : null);
  const activeAccountKey = selection.focused ? selection.accountKey : owner?.account_key;
  const accountLabel = selection.focused ? selection.accountLabel : owner?.account_label;
  const latestBlockClosed = cw != null && latestBlockHasClosed(index, cw.five_hour_block);
  const nav = useMilestoneNav(
    'claude', index, activeAccountKey ?? null, activeAccountKey != null || latestBlockClosed,
    `${view}|${selection.focused ? 'focused' : 'all'}|${activeAccountKey ?? ''}`,
    !absent,
    indexFailed,
  );
  const {
    weekKey, setWeekKey, selectedEntry, detail, loading, error, vanished,
    blockSel, setBlockSel, requestCurrentDetail, wantDetail, pendingBlockStep,
    clearPendingBlockStep,
  } = nav;
  const isHistoric = weekKey != null;

  const envMs = Array.isArray(cw?.milestones) ? cw!.milestones : [];
  const fhMs: FiveHourMilestone[] = Array.isArray(cw?.five_hour_milestones)
    ? cw!.five_hour_milestones!
    : [];
  const fhCredits: FiveHourCredit[] = Array.isArray(cw?.five_hour_block?.credits)
    ? cw!.five_hour_block!.credits!
    : [];
  const fhStream = buildFhStream(fhMs, fhCredits);
  const activeWindowKey = cw?.five_hour_block?.five_hour_window_key ?? null;
  // The live block's own identity is `(account_key, five_hour_window_key)` on a
  // decorated payload and the bare window key on a legacy one; it alone may
  // borrow the envelope's live stream or be the default block.
  const liveBlockAccountKey = cw?.five_hour_block?.account_key;

  // Legacy single-account payloads have no account field. A decorated
  // payload's account must match before its block can borrow the live stream.
  const blockIdentity = (b: WeekDetailBlock): string | number | null => {
    if (b.five_hour_window_key == null) return null;
    return b.account_key == null
      ? b.five_hour_window_key
      : JSON.stringify([b.account_key, b.five_hour_window_key]);
  };

  // Render from the fetched payload for a historic week, a multi-segment
  // current week, or once a block-step asked for the current week's payload.
  // The hint reaches BOTH predicates. Wired into `shouldFetch` alone it would
  // produce a successful request whose rows and note never render — a network
  // assertion would pass and a visual one would fail (#750 S4 §5.3).
  // `weeklyFromDetail` also gates the weekly Loading line: a decorated current
  // week fetches eagerly for its block order, but its weekly rows stay the
  // envelope's, so they stay visible while that detail loads (#836 §5.8).
  const weeklyFromDetail = isHistoric
    || (selectedEntry?.segment_count ?? 0) > 1
    || selectedEntry?.has_observation_gap === true
    || wantDetail;
  const useDetail = detail != null && weeklyFromDetail;

  const flat = useDetail && detail ? flattenClaudeWeekly(detail) : null;
  // #750 S4 §5.2: the note is driven by the payload's classified runs, so it
  // renders exactly where the rows it describes come from.
  const gapNotes = useDetail && detail
    ? observationGapNotes(detail.observation_gap_runs, ctx)
    : [];
  const weeklyRows: WeeklyRow[] = flat
    ? flat.rows
    : isHistoric ? [] : envMs.map((m) => ({ kind: 'ms', m, key: `ms-${m.percent}` }));
  const weeklyCount = flat ? flat.count : isHistoric ? 0 : envMs.length;
  // The envelope's own rows are on screen, so their read decides.
  const weeklyFailed = !isHistoric && flat == null
    && (cycleUnread || reads.milestones.status === 'failed');
  const weeklyUnread = weeklyFailed && weeklyCount === 0;
  const weeklyPending = !isHistoric && flat == null && weeklyCount === 0
    && reads.milestones.status === 'loading';

  // Hero numbers: current → envelope; historic → last segment's last
  // milestone. The override is HISTORIC-only (spec §4): the current week's
  // herobar must stay envelope-driven (live fractional `used_pct` /
  // `spent_usd` / reset) even when its tables render from a fetched detail
  // payload (a credit-split fetch-on-open, or after a block-step) — the
  // fetched payload is active-segment-only-blind and would otherwise clobber
  // the live big number with a stale last-milestone threshold.
  let heroPct: number | null | undefined = cw?.used_pct;
  let spent: number | null | undefined = cw?.spent_usd;
  let dpp: number | null | undefined = cw?.dollar_per_pct;
  let resetCell = cw?.reset_at_utc;
  if (isHistoric) {
    // The navigator moves before its detail arrives. Until that payload is
    // present (including after a failed request), the CURRENT envelope has no
    // authority over this historic cycle's percentage, spend, or reset.
    const lastSeg = detail?.segments[detail.segments.length - 1];
    const lastMs = (lastSeg?.milestones as Milestone[] | undefined)?.slice(-1)[0];
    heroPct = detail ? lastMs?.percent ?? 0 : null;
    spent = detail ? lastMs?.cumulative_usd ?? null : null;
    dpp = detail && spent != null && (heroPct ?? 0) > 0 ? spent / (heroPct as number) : null;
    resetCell = detail?.end_at_utc ?? null;
  }
  const pct = clamp0_100(heroPct);
  const [bigInt, bigUnit] = splitBigNum(heroPct);
  const hasSelectedCycleFacts = !isHistoric || detail != null;
  const weekPillText = isHistoric && selectedEntry
    ? formatCycleRange(selectedEntry, ctx)
    : (cw ? formatWeekWindow(selection.weekLabel, cw.reset_at_utc, ctx) : '—');
  const ticks = dedupeTicks(
    weeklyRows.filter((r): r is Extract<WeeklyRow, { kind: 'ms' }> => r.kind === 'ms').map((r) => r.m),
  );
  const subText = useDetail || isHistoric ? null : msSub(envMs);
  const singleId = (value: string) => embedded ? undefined : value;

  // #556 S4 F8 - when this presenter is embedded under a provider heading in
  // the All modal, its own section headings drop one level. Left at h3 they
  // would be apparent PEERS of the provider section that contains them, which
  // is a worse hierarchy than no heading at all.
  const SecTag = embedded ? 'h4' : 'h3';

  // Block list: undecorated current-default → the envelope active block;
  // decorated current and historic weeks, and a current week whose latest block
  // has closed (#1224) → the fetched account-owned blocks.
  // Fetching decorated blocks must not replace the envelope's live weekly
  // rows with the merged historic weekly detail on a single-segment cycle.
  const readyBlocks = detail != null
    ? (weeklyFromDetail || activeAccountKey != null || latestBlockClosed || nav.blockRequested
      ? detail.blocks : null)
    : heldBlocks(nav, latestBlockClosed, (b) => blockIdentity(b) === blockSel);
  const blocksReady = readyBlocks != null;
  const payloadBlocks: WeekDetailBlock[] = readyBlocks ?? [];
  const hasPayloadBlocks = payloadBlocks.length > 0;
  const defaultBlockIndex = (() => {
    if (!hasPayloadBlocks) return -1;
    if (!isHistoric && activeWindowKey != null) {
      const i = payloadBlocks.findIndex((b) =>
        b.five_hour_window_key === activeWindowKey
        && b.account_key === liveBlockAccountKey);
      if (i >= 0) return i;
    }
    return payloadBlocks.length - 1; // historic default: last block
  })();
  const selectedBlockIndex = (() => {
    if (!hasPayloadBlocks) return -1;
    if (blockSel != null) {
      const i = payloadBlocks.findIndex((b) => blockIdentity(b) === blockSel);
      if (i >= 0) return i;
    }
    return defaultBlockIndex;
  })();
  useEffect(() => {
    if (pendingBlockStep == null || detail == null || !blocksReady) return;
    if (hasPayloadBlocks) {
      const next = selectedBlockIndex + pendingBlockStep;
      if (next >= 0 && next < payloadBlocks.length) {
        setBlockSel(blockIdentity(payloadBlocks[next]));
      }
    }
    clearPendingBlockStep();
  }, [
    clearPendingBlockStep, detail, hasPayloadBlocks, selectedBlockIndex,
    payloadBlocks, pendingBlockStep, setBlockSel, blocksReady,
  ]);
  const selectedBlock = selectedBlockIndex >= 0 ? payloadBlocks[selectedBlockIndex] : null;
  // Until its detail arrives nothing is known about a closed or chosen block's
  // crossings, so the section must not say that there were none.
  const blockUnread = !isHistoric && selectedBlock == null
    && (latestBlockClosed || nav.blockRequested);
  const stepBlock = (dir: -1 | 1) => {
    // No cycle is selected, so there is no block to step and nothing to fetch.
    if (!isHistoric && absent) return;
    // On the current week before the payload is fetched, the first block-step
    // fetches the full week payload; the effect then re-renders with the nav.
    if (!isHistoric && !blocksReady) { requestCurrentDetail(dir); return; }
    if (!hasPayloadBlocks) return;
    const next = selectedBlockIndex + dir;
    if (next < 0 || next >= payloadBlocks.length) return;
    setBlockSel(blockIdentity(payloadBlocks[next]));
  };

  // The selected block's stream: live overlay from the envelope when it IS the
  // active block, otherwise from the fetched block's rows.
  const selectedIsActive = !isHistoric && selectedBlock != null
    && selectedBlock.five_hour_window_key === activeWindowKey
    && selectedBlock.account_key === liveBlockAccountKey;
  const selectedBlockStream = selectedBlock
    ? (selectedIsActive
      ? fhStream
      : buildFhStream(
        (selectedBlock.milestones as FiveHourMilestone[]) ?? [],
        selectedBlock.credits ?? [],
      ))
    : isHistoric ? [] : fhStream;
  // #882 — both amounts stay as recorded, so a crossing can be above its
  // block's total. Compared as stored, before rounding; only a closed block has
  // a frozen total.
  const frozenClose = selectedBlock?.is_closed ? selectedBlock.total_cost_usd : null;
  const exceedsFrozenClose = (m: FiveHourMilestone) =>
    frozenClose != null && m.block_cost_usd - frozenClose > 1e-9;
  const marksFrozenClose = selectedBlockStream.some((ev) =>
    ev.kind === 'milestone' && exceedsFrozenClose(ev.data));

  const fiveHourFailed = !isHistoric && !cycleUnread && reads.fiveHour.status === 'failed'
    && (selectedBlock == null || selectedIsActive);

  // Show the full navigator from compact facts only when the account is
  // unambiguous; decorated current weeks fetch to learn the real row order.
  const showBlockNav = hasPayloadBlocks;
  const currentBlockCount = !isHistoric && !blocksReady
    ? (selectedEntry?.block_count ?? 0)
    : 0;
  const currentHasBlocks = currentBlockCount > 0;
  const waitingForAccountBlockOrder = currentHasBlocks && activeAccountKey != null;
  const currentBlockPreview: BlockNavWindow | null = cw?.five_hour_block
    ? {
      block_start_at: cw.five_hour_block.block_start_at,
      five_hour_resets_at: fiveHoursAfter(cw.five_hour_block.block_start_at),
      crossed_seven_day_reset: cw.five_hour_block.crossed_seven_day_reset,
    }
    : null;

  const bindings = useMemo<Binding[]>(() => {
    const isTopmost = () =>
      topmostStoreFocusLayer(getState()) === 'panel' && getState().openModal === 'current-week';
    return [
      { key: 'ArrowDown', scope: 'modal', when: isTopmost, action: () => { const t = stepWeek(index, weekKey, 1, !absent); if (t != null) setWeekKey(t); } },
      { key: 'ArrowUp', scope: 'modal', when: isTopmost, action: () => { if (weekKey != null) setWeekKey(stepWeek(index, weekKey, -1, !absent)); } },
      { key: 'ArrowLeft', scope: 'modal', when: isTopmost, action: () => stepBlock(-1) },
      { key: 'ArrowRight', scope: 'modal', when: isTopmost, action: () => stepBlock(1) },
    ];
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [index, weekKey, setWeekKey, absent, selectedBlockIndex, payloadBlocks.length, blocksReady, error]);
  useKeymap(embedded ? EMPTY_BINDINGS : bindings);

  // A focused account without a current cycle has no report to share.
  const showShare = weekKey == null && !absent;
  const headerExtras = showShare ? (
    <ShareIcon
      panel="current-week"
      placement="modal"
      triggerId="current-week-modal"
      onClick={() => dispatch(openShareModal('current-week', 'current-week-modal'))}
    />
  ) : null;

  // #960 — the focused account and why it has no cycle on screen. A reading that
  // is merely absent keeps the navigator, so the finished cycles stay one step
  // away; the other states name no cycle at all, and are shown even from inside
  // the history because the index they arrived with is empty. The selection
  // itself survives, so a later frame returns to the cycle that was open.
  if (absent && (!isHistoric || selection.state !== 'no_current_reading')) {
    return (
      <CurrentWeekShell embedded={embedded} title="Current Cycle — per-percent milestones" accentClass="accent-green" headerExtras={headerExtras}>
        <section className="modal-current-week" data-source="claude">
          {index.length > 0 ? (
            <WeekNavChip nav={nav} pillText={NO_CURRENT_READING_LABEL} accentClass="accent-green" singleId={singleId} unitNoun="cycle" accountLabel={accountLabel} />
          ) : (
            <div className="m-chipstrip" id={singleId('mcw-badges')}>
              {selection.state === 'no_current_reading' && (
                <span className="m-pill accent-green" id={singleId('mcw-week-pill')}>{NO_CURRENT_READING_LABEL}</span>
              )}
              <span className="mcw-ms-sub">{accountLabel}</span>
            </div>
          )}
          {cycleFailed ? (
            <CycleReadFailure
              read={reads.cycle} noun="current cycle" hasRows={false}
              sentence={claudeWeekReason(selection)}
            />
          ) : (
            <p className="empty-state">
              {selection.state === 'missing' && hydrating ? 'Loading…' : claudeWeekReason(selection)}
            </p>
          )}
        </section>
      </CurrentWeekShell>
    );
  }

  if (vanished) {
    return (
      <CurrentWeekShell embedded={embedded} title="Cycle — per-percent milestones" accentClass="accent-green" headerExtras={headerExtras}>
        <VanishedState onBack={() => setWeekKey(null)} />
      </CurrentWeekShell>
    );
  }

  return (
    <CurrentWeekShell
      embedded={embedded}
      title={isHistoric ? 'Cycle — per-percent milestones' : 'Current Cycle — per-percent milestones'}
      accentClass="accent-green"
      headerExtras={headerExtras}
    >
      <section className="modal-current-week" data-source="claude">
        {index.length > 0 || isHistoric ? (
          <WeekNavChip nav={nav} pillText={weekPillText} accentClass="accent-green" singleId={singleId} unitNoun="cycle" accountLabel={accountLabel} />
        ) : (
          <div className="m-chipstrip" id={singleId('mcw-badges')}>
            <span className="m-pill accent-green" id={singleId('mcw-week-pill')}>{weekPillText}</span>
            {accountLabel != null && <span className="mcw-ms-sub">{accountLabel}</span>}
          </div>
        )}

        {cycleFailed && !isHistoric && (
          <CycleReadFailure read={reads.cycle} noun="current cycle" hasRows={cw != null} />
        )}
        {indexFailed && (isHistoric || !cycleUnread) && (
          <CycleReadFailure read={reads.index} noun="cycle history" hasRows={index.length > 0} />
        )}

        {/* The index supplies the historic date, but not its figures. An
            outstanding/failed detail request cannot mean 0% or 0 crossed. */}
        {hasSelectedCycleFacts && <>
        <div className="mcw-herobar">
          <div className="mcw-bignum" id={singleId('mcw-bignum')}>
            <span className="int">{bigInt}</span>
            <span className="unit">{bigUnit}</span>
          </div>
          <div className="mcw-pbar-wrap">
            <div className="mcw-pbar">
              <div className="fill" id={singleId('mcw-fill')} style={{ width: pct + '%' }} />
              {shouldShowMilestoneTicks(pct) && (
                <div className="ticks" id={singleId('mcw-ticks')}>
                  {ticks.map((m) => (
                    <div
                      key={m.percent}
                      className="tick"
                      data-p={String(m.percent)}
                      style={{ left: clamp0_100(m.percent) + '%' }}
                    />
                  ))}
                </div>
              )}
              <div className="marker" id={singleId('mcw-marker')} style={{ left: pct + '%' }} />
            </div>
            <div className="mcw-pscale">
              <span>0%</span>
              <span>25%</span>
              <span>50%</span>
              <span>75%</span>
              <span>100%</span>
            </div>
          </div>
          <div className="mcw-mini" id={singleId('mcw-mini')}>
            <div className="s">
              <span className="k">spent</span>
              <span className="v v-magenta" id={singleId('mcw-spent')}>{fmt.usd2(spent)}</span>
            </div>
            <div className="s">
              <span className="k">$ / 1%</span>
              <span className="v v-cyan" id={singleId('mcw-dpp')}>{fmt.usd3(dpp)}</span>
            </div>
            <div className="s">
              <span className="k">reset</span>
              <span className="v" id={singleId('mcw-reset')}>{fmt.datetimeShortZ(resetCell, ctx)}</span>
            </div>
            {/* #960 — the hero prints the focused account's live 5h percentage,
                which need not have crossed an integer in the retained rows. */}
            {selection.focused && !isHistoric && cw?.five_hour_pct != null && (
              <div className="s">
                <span className="k">5-hour</span>
                <span className="v" id={singleId('mcw-five-hour')}>{fmt.pct0(cw.five_hour_pct)}</span>
              </div>
            )}
          </div>
          {isHistoric && hasNoRecordedBounds(selectedEntry) && (
            <p className="mcw-bounds-missing">{BOUNDS_MISSING_NOTE}</p>
          )}
        </div>

        <SecTag className="m-sec sec-ms">
          <svg className="icon" aria-hidden="true">
            <use href="/static/icons.svg#hash" />
          </svg>
          Milestones
        </SecTag>
        <div className="mcw-mshead">
          <span className="m-pill accent-purple" id={singleId('mcw-ms-count')}>
            {weeklyUnread ? 'unavailable' : weeklyPending ? 'loading' : `${weeklyCount} crossed`}
          </span>
          <span className="mcw-ms-sub" id={singleId('mcw-ms-sub')} hidden={!subText}>
            {subText ?? ''}
          </span>
        </div>
        {gapNotes.length > 0 && (
          <ul className="mcw-gap-notes" id={singleId('mcw-gap-notes')}>
            {gapNotes.map((note, i) => (
              <li key={`gap-${i}`}>{note}</li>
            ))}
          </ul>
        )}
        {weeklyFailed && !cycleUnread && (
          <CycleReadFailure read={reads.milestones} noun="milestones" hasRows={!weeklyUnread} />
        )}
        </>}
        {((loading && weeklyFromDetail) || (isHistoric && detail == null && !error)) ? (
          <p className="empty-state">Loading…</p>
        ) : (error && weeklyFromDetail) ? (
          // Gated like Loading: when the weekly rows are the envelope's, a
          // failed eager decorated detail (a network error, or a one-tick 404
          // as a reset takes effect) must not hide them (#836 review F4).
          <p className="empty-state" id={singleId('mcw-error')}>
            Couldn’t load this cycle.{' '}
            <button type="button" className="m-pill accent-green" onClick={() => nav.retry()}>Retry</button>
          </p>
        ) : weeklyUnread ? null : weeklyPending ? <PanelSkeleton /> : weeklyCount === 0 ? (
          <p className="empty-state" id={singleId('mcw-empty')}>
            {isHistoric ? 'No milestones recorded this cycle' : 'No milestones yet — earliest crosses at 1 %.'}
          </p>
        ) : (
          <table className="m-histable mcw-table" id={singleId('mcw-table')}>
            <thead>
              <tr>
                <th>%</th>
                <th>Crossed ({display.offsetLabel})</th>
                <th className="num">Cumulative $</th>
                <th className="num">Marginal $</th>
                <th className="num">5h %</th>
              </tr>
            </thead>
            <tbody id={singleId('mcw-rows')}>
              {weeklyRows.map((row) => row.kind === 'divider' ? (
                <tr key={row.key} className="mcw-5h-credit-row">
                  <td colSpan={5} className="mcw-5h-credit-cell">
                    ⚡ CREDIT&nbsp;@{' '}
                    {fmt.startedShort(row.effectiveAt, ctx, { noSuffix: true })}
                    {row.priorPercent != null ? ` · from ${row.priorPercent}%` : ''}
                  </td>
                </tr>
              ) : (
                <tr key={row.key}>
                  <td>
                    <span className="m-pill accent-purple pct-cell">
                      {row.m.percent ?? '—'}
                    </span>
                  </td>
                  <td className="d">
                    {fmt.startedShort(row.m.crossed_at_utc, ctx, { noSuffix: true })}
                  </td>
                  <td className="num">
                    {row.m.cumulative_usd != null ? fmt.usd2Accounting(row.m.cumulative_usd) : '—'}
                  </td>
                  <td className="num">
                    <span className="m-marginal">
                      {row.m.marginal_usd != null
                        ? fmt.usd2Accounting(row.m.marginal_usd)
                        : (row.m.marginal_usd_withheld_cause
                          // #750 S4 §5.1: name the cause instead of a bare em
                          // dash. In words, not the CLI's bare token — that
                          // surface prints the token because its cell has no
                          // room for the wrapper.
                          ? 'observation gap'
                          : '—')}
                    </span>
                  </td>
                  <td className="num">
                    <span className="m-fh">
                      {row.m.five_hour_pct_at_cross != null
                        ? Math.round(row.m.five_hour_pct_at_cross) + '%'
                        : '—'}
                    </span>
                    {row.m.five_hour_pct_at_cross_retired && (
                      <span className="m-fh-retired"> · retired reading</span>
                    )}
                    {row.m.effective_five_hour_pct_at_cross != null && (
                      <span className="m-fh-retired effective">
                        {Math.round(row.m.effective_five_hour_pct_at_cross)}% effective
                      </span>
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        )}

        {/* 5h milestone timeline. Current-default keeps the live active-block
            stream (spec §5.3); historic / fetched weeks add a block navigator
            over the fetched block list and render the selected block's stream.
            The section stays mounted whenever the effective block list has ≥1
            block (`showBlockNav`) — so stepping onto a milestone-less block (a
            cross-reset straddler) never unmounts the navigator — and equally
            for the current-default navigator (`currentHasBlocks`) or a
            non-empty live stream; only the TABLE below varies (spec §4). */}
        {(!error || (!isHistoric && activeAccountKey != null)
          || (blockUnread && !weeklyFromDetail))
          && (showBlockNav || currentHasBlocks || fiveHourFailed || selectedBlockStream.length > 0) && (
          <>
            <SecTag className="m-sec sec-ms sec-5h">
              <svg className="icon" aria-hidden="true">
                <use href="/static/icons.svg#activity" />
              </svg>
              5h milestones
            </SecTag>
            {showBlockNav ? (
              <BlockNavHeader
                blocks={payloadBlocks}
                selectedIndex={selectedBlockIndex}
                onStep={stepBlock}
                ctx={ctx}
                singleId={singleId}
                accentClass="accent-purple"
              />
            ) : waitingForAccountBlockOrder ? (
              <PendingAccountBlockNavHeader
                block={currentBlockPreview}
                ctx={ctx}
                singleId={singleId}
                accentClass="accent-purple"
              />
            ) : currentHasBlocks ? (
              <CurrentBlockNavHeader
                blockCount={currentBlockCount}
                block={currentBlockPreview}
                onStep={stepBlock}
                ctx={ctx}
                singleId={singleId}
                accentClass="accent-purple"
              />
            ) : (
              <div className="mcw-mshead">
                <span className="m-pill accent-purple" id={singleId('mcw-5h-count')}>
                  {fiveHourFailed && fhMs.length === 0 ? 'unavailable' : `${fhMs.length} crossed`}
                </span>
              </div>
            )}
            {fiveHourFailed && (
              <CycleReadFailure read={reads.fiveHour} noun="milestones" hasRows={fhMs.length > 0} />
            )}
            {loading && selectedBlock == null && (isHistoric || activeAccountKey == null
              || latestBlockClosed || blockSel != null) ? (
              <BlockDetailLoading id={singleId('mcw-5h-loading')} />
            ) : error && blockUnread ? (
              <BlockDetailFailed accentClass="accent-green" onRetry={nav.retry} />
            ) : selectedBlockStream.length === 0 ? fiveHourFailed ? null : (
              <p className="empty-state" id={singleId('mcw-5h-empty')}>
                No integer-percent crossings in this block.
              </p>
            ) : (
              <table
                className="m-histable mcw-5h-table"
                id={singleId('mcw-5h-table')}
                aria-describedby={marksFrozenClose ? 'mcw-5h-cost-note' : undefined}
              >
                <thead>
                  <tr>
                    <th>%</th>
                    <th>When ({display.offsetLabel})</th>
                    <th className="num">Block $</th>
                    <th className="num">Marginal $</th>
                    <th className="num">7d %</th>
                  </tr>
                </thead>
                <tbody>
                  {selectedBlockStream.map((ev, i) => {
                    if (ev.kind === 'credit') {
                      return (
                        <tr key={`credit-${i}-${ev.ts}`} className="mcw-5h-credit-row">
                          <td colSpan={5} className="mcw-5h-credit-cell">
                            ⚡ CREDIT&nbsp;{' '}
                            {ev.data.delta_pp > 0 ? '+' : ''}
                            {ev.data.delta_pp.toFixed(0)}pp&nbsp;@{' '}
                            {fmt.startedShort(ev.ts, ctx, { noSuffix: true })}
                          </td>
                        </tr>
                      );
                    }
                    const m = ev.data;
                    return (
                      <tr key={`fhms-${m.percent_threshold}-${m.reset_event_id}`}>
                        <td>
                          <span className="m-pill accent-purple pct-cell">
                            {m.percent_threshold}
                          </span>
                        </td>
                        <td className="d">
                          {fmt.startedShort(m.captured_at_utc, ctx, { noSuffix: true })}
                        </td>
                        <td className="num">
                          {fmt.usd2Accounting(m.block_cost_usd)}
                          {exceedsFrozenClose(m) && <span className="cost-mark">‡</span>}
                        </td>
                        <td className="num">
                          <span className="m-marginal">
                            {m.marginal_cost_usd != null
                              ? fmt.usd2Accounting(m.marginal_cost_usd)
                              : '—'}
                          </span>
                        </td>
                        <td className="num">
                          {/* #834 S1 (#836): the EFFECTIVE weekly value only. A
                              weekly-clamped tick stores a reading nobody saw, so
                              `seven_day_pct_at_crossing` must not reach the
                              screen — not even as a fallback, which would show
                              the wrong number exactly in the case nobody checks.
                              A null effective value means the joined snapshot row
                              is gone, and the em-dash says so. */}
                          <span className="m-fh">
                            {m.effective_seven_day_pct_at_crossing != null
                              ? Math.round(m.effective_seven_day_pct_at_crossing) + '%'
                              : '—'}
                          </span>
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            )}
            {marksFrozenClose && (
              <p className="mcw-cost-note" id="mcw-5h-cost-note">
                ‡ = recorded above the block's frozen close, {fmt.usd2Accounting(frozenClose)}.
                {' '}{frozenCloseExplanation(selectedBlock?.cost_basis)}
              </p>
            )}
          </>
        )}
      </section>
    </CurrentWeekShell>
  );
}

function providerReason(env: Envelope | null, source: 'claude' | 'codex'): string | null {
  const entry = env?.sources?.[source];
  // #769 S6 / #753 QA P2 — the projection gap first. During it the server
  // publishes the last coherent hero AND repeats the `projection_incoherent`
  // warning, so returning the warning here printed "Codex quota projection is
  // unavailable." immediately above the retained SPENT figure, the $/1% value,
  // the percentage and the reset time. The figure is real and is being
  // refreshed, which is what the hero says, so this says the same.
  if (source === 'codex' && codexHeroUpdating(entry)) return CODEX_HERO_RECONCILING_NOTE;
  const warning = warningForDomain(entry?.warnings, 'hero');
  if (warning != null) return warning.message;
  if (entry?.availability === 'unavailable') {
    return `${source === 'claude' ? 'Claude' : 'Codex'} source data is unavailable.`;
  }
  if (entry?.capabilities?.hero?.status === 'unavailable') {
    return source === 'claude'
      ? 'Claude current-week usage is unavailable.'
      : 'Codex native reset cycle is unavailable.';
  }
  if (source === 'claude' && env?.current_week == null) {
    return 'Claude current-week usage is unavailable.';
  }
  const codex = entry?.data as CodexSourceData | null | undefined;
  if (source === 'codex' && codex?.hero?.cycle == null) {
    return 'Codex native reset cycle is unavailable.';
  }
  return null;
}

/** Whether the Codex hero is showing a retained figure while the projection
 * reconciles. Read from the published `update_state`, which is the same field
 * `HeroStrip` reads, so the two surfaces cannot disagree about the state. */
function codexHeroUpdating(entry: SourceEntry<unknown> | undefined): boolean {
  const codex = entry?.data as CodexSourceData | null | undefined;
  return codex?.hero?.update_state === 'updating';
}

function accountCycleRanges(
  legs: { claude: AllCombinedLeg; codex: AllCombinedLeg } | null,
) {
  const ranges: Array<{
    key: string;
    provider: 'Claude' | 'Codex';
    periodLabel: string;
    startAt: string;
    endAt: string;
    count: number;
  }> = [];
  if (legs == null) return ranges;
  for (const provider of ['claude', 'codex'] as const) {
    const leg = legs[provider];
    if (leg.scope !== 'account_cycles') continue;
    const grouped = new Map<string, typeof ranges[number]>();
    for (const account of leg.accounts ?? []) {
      const period = account.period;
      const key = `${period.kind}\0${period.start_at}\0${period.end_at}`;
      const prior = grouped.get(key);
      if (prior != null) {
        prior.count += 1;
        continue;
      }
      grouped.set(key, {
        key: `${provider}\0${key}`,
        provider: provider === 'claude' ? 'Claude' : 'Codex',
        periodLabel: period.kind === 'subscription_week'
          ? 'subscription week'
          : period.kind === 'native_7_day_cycle'
            ? 'native 7-day cycle'
            : 'trailing 7-day cycle',
        startAt: period.start_at,
        endAt: period.end_at,
        count: 1,
      });
    }
    ranges.push(...grouped.values());
  }
  return ranges;
}

// #1260 — when each percent of a pool's week was reached. It opens on what
// counts now; the parts before a reset, and the weeks before, are one step away.
function AntigravityMilestones({ quota, stamp, ctx }: {
  quota: AntigravityQuotaDomain; stamp: string; ctx: FmtCtx;
}) {
  const weeks = quota.sets.flatMap((set) => set.windows
    .map((window) => ({
      window, label: quota.sets.length > 1 ? set.label : null,
      entries: (quota.milestone_index ?? []).filter((row) => row.window_key === window.key),
    }))
    .filter((week) => week.entries.length > 0));
  if (weeks.length === 0) return <Milestones quota={quota} />;
  return (
    <div className="ag-columns">
      {weeks.map((week) => (
        <AntigravityPoolWeeks key={week.window.key} {...week} stamp={stamp} ctx={ctx}
          current={quota.milestones.find(
            (set) => week.entries.some((row) => row.current && row.key === set.key)) ?? null} />
      ))}
    </div>
  );
}

function AntigravityPoolWeeks({ window, label, entries, current, stamp, ctx }: {
  window: AntigravityQuotaWindow;
  label: string | null;
  entries: AntigravityMilestoneEntry[];
  current: AntigravityMilestoneSet | null;
  // Moves when a reading, a reset or a correction arrives, so an open earlier
  // part is read again then.
  stamp: string;
  ctx: FmtCtx;
}) {
  const index = useMemo<WeekIndexEntry[]>(() => entries.map((row) => ({
    key: row.key, start_at_utc: row.start_at, end_at_utc: row.end_at,
    resets_at_utc: row.reset_at, label: row.key, is_current: row.current,
    milestone_count: 0, block_count: 0, detail_stamp: stamp,
  })).reverse(), [entries, stamp]);
  const nav = useMilestoneNav<AntigravityMilestoneSet>(
    'antigravity', index, null, false, window.key, current != null);
  const { weekKey, selectedEntry, detail, loading, error, vanished } = nav;
  const shown = weekKey == null ? current : detail;
  const row = entries.find((item) => item.key === selectedEntry?.key);
  const part = row == null ? null : partText(row, ctx);
  const pool = POOL_LABEL[window.pool_id];
  const name = `${pool} · ${windowName(window.window_minutes)}${label == null ? '' : ` · ${label}`}`;
  return (
    <div className="ag-weeks">
      <WeekNavChip
        nav={nav} accentClass="accent-blue" singleId={() => undefined}
        pillText={selectedEntry == null ? NO_CURRENT_READING_LABEL : formatCycleRange(selectedEntry, ctx)}
        unitNoun={`${pool} cycle${label == null ? '' : ` (${label})`}`}
      />
      {part != null && <p className="ag-note">{part}</p>}
      {vanished ? <VanishedState onBack={() => nav.setWeekKey(null)} />
        : loading ? <p className="empty-state">{name}: loading…</p>
        : error ? (
          <p className="empty-state">
            {name}: couldn&apos;t load this cycle.{' '}
            <button type="button" className="m-pill accent-blue" onClick={nav.retry}>Retry</button>
          </p>
        ) : shown == null
          ? <p className="ag-note">{name}: {windowProblem(window) ?? 'Reset time unclear'}</p>
          : shown.milestones.length === 0
            ? <p className="ag-note">{name}: no percent milestones in this cycle{weekKey == null && ' yet'}.</p>
            : <MilestoneTable name={name} rows={shown.milestones} ctx={ctx} />}
    </div>
  );
}

// #1146 — every quota window with the reading behind it, when each percent was
// reached, and what this calendar week's calls add up to.
function AntigravityCurrentWeek({ env, ctx, embedded = false }: {
  env: Envelope | null; ctx: FmtCtx; embedded?: boolean;
}) {
  const Heading = embedded ? 'h4' : 'h3';
  const entry = env?.sources?.antigravity;
  const quota = entry?.data?.quota;
  const hero = entry?.data?.hero;
  const spend = weekSpend(entry);
  return (
    <div className="ag-modal">
      <Heading className="m-sec">Quota</Heading>
      {quota == null ? <p className="ag-note">{unreadCopy(entry)}</p>
        : <WindowsTable quota={quota} nowMs={envelopeNow(env).getTime()} />}
      {quota != null && quota.sets.length > 0 && (
        <>
          <Heading className="m-sec">Percent milestones</Heading>
          <AntigravityMilestones quota={quota} stamp={entry!.data_version} ctx={ctx} />
          <p className="ag-note">Spend can&apos;t be matched to a quota pool, so a milestone has no cost.</p>
        </>
      )}
      <Heading className="m-sec">
        This calendar week
        {hero != null && ` · ${fmt.dateShort(hero.period.start_at, ctx)} – ${
          fmt.dateShort(new Date(Date.parse(hero.period.end_at) - 1000).toISOString(), ctx)}`}
      </Heading>
      <div className="ag-spend">
        {spend.kind === 'figure' && spend.lowerBound && 'at least '}
        <strong>{spend.text}</strong>
      </div>
      {hero == null || hero.calls === 0 ? spend.note != null && <p className="ag-note">{spend.note}</p> : (
        <>
          <div className="ag-tiles"><TokenTiles row={hero} /></div>
          <ModelsTable models={hero.models} />
          <FigureNotes row={hero} notes={[...hero.coverage.notes, LOCAL_HISTORY]} />
        </>
      )}
    </div>
  );
}

function AntigravityCurrentWeekModal({ env, ctx }: { env: Envelope | null; ctx: FmtCtx }) {
  return (
    <Modal
      title="Current Usage"
      accentClass="accent-blue"
      wide
      dataSource="antigravity"
      triggerId={CURRENT_WEEK_HERO_TRIGGER_ID}
      headerExtras={(
        <ShareIcon
          panel="current-week"
          placement="modal"
          triggerId="current-week-modal"
          onClick={() => dispatch(openShareModal('current-week', 'current-week-modal'))}
        />
      )}
    >
      <AntigravityCurrentWeek env={env} ctx={ctx} />
    </Modal>
  );
}

function AllCurrentWeekModal({
  env,
  ctx,
  display,
}: {
  env: Envelope | null;
  ctx: FmtCtx;
  display: ReturnType<typeof useDisplayTz>;
}) {
  // #960 — under a Claude focus the section answers for that account and states
  // its own reason; the owner's card cannot explain another account.
  const claudeWeek = useClaudeWeek('all');
  const claudeReads = cycleReads(
    env, 'claude', claudeWeek.focused ? claudeWeek.accountKey : null,
  );
  // A failed cycle is stated once, with its remedy, inside the section.
  const claudeReason = claudeWeek.focused || claudeReads.cycle.status === 'failed'
    ? null : providerReason(env, 'claude');
  const codexReason = panelReadState(env, 'codex', 'current-week')[0].status === 'failed'
    ? null : providerReason(env, 'codex');
  // #556 S1 §4.4 — the combined figure's disclosure comes from ONE predicate,
  // shared with `HeroStrip` and `SourceStatusChip`, so the three cannot
  // disagree. This modal previously derived it from
  // `sourceDomainFreshness(allEntry, 'hero')`, which is an aggregate over both
  // providers' accounting resolvability: with `combined_totals_stale` retired
  // that expression would have printed "Combined totals are unavailable" beside
  // a published figure on any install whose Claude week failed to resolve.
  const allEntry = env?.sources?.all as SourceEntry<AllSourceData> | undefined;
  const combined = combinedPresentation(allEntry ?? null);
  const certifiedRanges = accountCycleRanges(combined.legs);
  return (
    <Modal
      title="Current Usage — provider cycles"
      accentClass="accent-blue"
      cardClassName="current-usage-modal"
      wide
      triggerId={CURRENT_WEEK_HERO_TRIGGER_ID}
      headerExtras={claudeWeek.focused && claudeWeek.state !== 'available' ? null : (
        <ShareIcon
          panel="current-week"
          placement="modal"
          triggerId="current-week-modal"
          onClick={() => dispatch(openShareModal('current-week', 'current-week-modal'))}
        />
      )}
    >
      {combined.unavailable != null && (
        <p
          className="provider-section-reason"
          data-testid="all-current-week-reason"
        >
          <span
            className="panel-degraded-chip"
            data-testid="all-current-week-withheld-marker"
            title={combined.unavailable.message}
            aria-label={combined.unavailable.message}
          >
            Combined withheld
          </span>
          <span>{combined.unavailable.message}</span>
        </p>
      )}
      {combined.qualifications.map((qualification) => (
        <p
          className="provider-section-reason"
          data-testid="all-current-week-qualification"
          data-code={qualification.code}
          key={qualification.code + (qualification.provider ?? '')}
        >
          <span>{qualification.message}</span>
        </p>
      ))}
      {certifiedRanges.length > 0 && (
        <section
          className="provider-section-reason all-account-cycle-ranges"
          data-testid="all-account-cycle-ranges"
          aria-labelledby="all-account-cycle-ranges-heading"
        >
          <h3 id="all-account-cycle-ranges-heading">Account cycles</h3>
          <ul>
            {certifiedRanges.map((range) => (
              <li key={range.key}>
                <strong>
                  {range.provider} {range.periodLabel} · {range.count}{' '}
                  {range.count === 1 ? 'account' : 'accounts'}
                </strong>{' '}
                <time dateTime={range.startAt}>{fmt.startedShort(range.startAt, ctx)}</time>
                {' – '}
                <time dateTime={range.endAt}>{fmt.startedShort(range.endAt, ctx)}</time>
              </li>
            ))}
          </ul>
        </section>
      )}
      <div className="provider-composition provider-composition--modal current-week-provider-composition">
        <section
          className="source-provider-section provider-composition-section current-week-provider-section"
          data-provider-section="claude"
          aria-labelledby="current-usage-claude-heading"
        >
          <div className="source-provider-head provider-composition-head">
            {/* #556 S4 F8 — this section had no accessible name at all. The
                heading supplies one; sr-only, so nothing moves. */}
            <h3 className="sr-only" id="current-usage-claude-heading">Claude subscription week</h3>
            <SourceChip source="claude" />
            <span>subscription week</span>
          </div>
          {claudeReason && <p className="provider-section-reason">{claudeReason}</p>}
          <ClaudeCurrentWeekModal
            selection={claudeWeek}
            reads={claudeReads}
            view="all"
            hydrating={isClaudeHydrating(env)}
            ctx={ctx}
            display={display}
            embedded
          />
        </section>
        <section
          className="source-provider-section provider-composition-section current-week-provider-section"
          data-provider-section="codex"
          aria-labelledby="current-usage-codex-heading"
        >
          <div className="source-provider-head provider-composition-head">
            <h3 className="sr-only" id="current-usage-codex-heading">Codex native 7-day quota</h3>
            <SourceChip source="codex" />
            <span>native 7-day quota</span>
          </div>
          {codexReason && <p className="provider-section-reason">{codexReason}</p>}
          <CodexCurrentCycleModal env={env} ctx={ctx} embedded />
        </section>
        {allProviders(env).includes('antigravity') && (
          <section
            className="source-provider-section provider-composition-section current-week-provider-section"
            data-provider-section="antigravity"
            aria-labelledby="current-usage-antigravity-heading"
          >
            <div className="source-provider-head provider-composition-head">
              <h3 className="sr-only" id="current-usage-antigravity-heading">Antigravity calendar week</h3>
              <SourceChip source="antigravity" />
              <span>calendar week</span>
            </div>
            <AntigravityCurrentWeek env={env} ctx={ctx} embedded />
          </section>
        )}
      </div>
    </Modal>
  );
}

function isClaudeHydrating(env: Envelope | null): boolean {
  return env?.hydrating === true || resolveSourceView(env, 'claude').hydrating;
}

export function CurrentWeekModal() {
  // The view is captured when the modal opens; the account inside it is live.
  // Every scoped read therefore takes the captured view, never the tab under it.
  const source = useSyncExternalStore(
    subscribeStore,
    () => getState().openModalSource ?? getState().activeSource,
  );
  const env = useScopedSnapshot(source);
  const claudeWeek = useClaudeWeek(source);
  const display = useDisplayTz();
  const ctx: FmtCtx = { tz: display.resolvedTz, offsetLabel: display.offsetLabel };
  if (source === 'antigravity') return <AntigravityCurrentWeekModal env={env} ctx={ctx} />;
  if (source === 'codex') return <CodexCurrentCycleModal env={env} ctx={ctx} />;
  if (source === 'all') return <AllCurrentWeekModal env={env} ctx={ctx} display={display} />;
  return (
    <ClaudeCurrentWeekModal
      selection={claudeWeek}
      reads={cycleReads(env, 'claude', claudeWeek.focused ? claudeWeek.accountKey : null)}
      view="claude"
      hydrating={isClaudeHydrating(env)}
      ctx={ctx}
      display={display}
    />
  );
}
