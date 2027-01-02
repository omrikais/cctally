import { Fragment, useEffect, useRef, useSyncExternalStore } from 'react';
import { dispatch, getState, subscribeStore } from '../store/store';
import { useDisplayTz } from '../hooks/useDisplayTz';
import { useConversations, type UseConversations } from '../hooks/useConversations';
import { useConversationSearch, type UseConversationSearch } from '../hooks/useConversationSearch';
import { renderSnippet } from '../lib/snippet';
import { railSectionLabel } from './railDateBucket';
import { ConversationFiltersPopover } from './ConversationFiltersPopover';
import { pickBannerLabel } from './pickBannerLabel';
import { allOneProject, visibleBadges } from './railDiscovery';
import { modelChipStyle, modelChipSummary } from '../lib/model';
import { fmt } from '../lib/fmt';
import { SELECTION_LABEL } from '../lib/providers';
import { gapCause, gapLabel, indexingNote } from '../lib/transcriptState';
import { mergeConversationRows, mergeSearchHits } from './conversationComposition';
import type { ConversationDegradedNotice } from '../lib/conversationTransport';
import { ALL_ACCOUNTS, resolveAccountFocus } from '../store/accountFocus';
import {
  buildConversationJump,
  conversationRefKey,
  conversationSummaryRef,
  sameConversationRef,
  searchHitConversationRef,
  type ConversationFilters,
  type ConversationRef,
  type ConversationSource,
  type ConversationSummary,
  type RailSortKey,
  type SearchHit,
  type SearchKind,
  type TranscriptStateFields,
} from '../types/conversation';

// #217 S4 / I-2.4 — rail sort options, 1:1 with the backend `_SORTS` keys.
const SORT_OPTIONS: { key: RailSortKey; label: string }[] = [
  { key: 'recent', label: 'Recent' },
  { key: 'oldest', label: 'Oldest' },
  { key: 'cost', label: 'Cost' },
  { key: 'messages', label: 'Messages' },
  { key: 'project', label: 'Project' },
];

// #177 S6 — kind chip facets. Order matches the Q7 mock (All · Prompts ·
// Assistant · Tools · Thinking).
//
// #217 S4 / I-3.2 — the two cross-session STRUCTURAL facets (Title / Files) join
// the row, visually grouped after a subtle separator so they read as distinct
// from the content kinds. `group` drives the in-row separator (§5f): the divider
// renders where it changes from 'content' to 'structural'.
const KIND_CHIPS: {
  kind: SearchKind;
  label: string;
  group: 'content' | 'structural';
}[] = [
  { kind: 'all', label: 'All', group: 'content' },
  { kind: 'prompts', label: 'Prompts', group: 'content' },
  { kind: 'assistant', label: 'Assistant', group: 'content' },
  { kind: 'tools', label: 'Tools', group: 'content' },
  { kind: 'thinking', label: 'Thinking', group: 'content' },
  { kind: 'title', label: 'Title', group: 'structural' },
  { kind: 'files', label: 'Files', group: 'structural' },
];

// #217 S4 / I-3.3 / #223 — match-kind badge labels. Exported + `satisfies`-typed
// against the SearchHit['match_kinds'] union so a NEW union member without a
// label entry fails `tsc` (a runtime test alone can't catch that). Any unmapped
// value still falls back to itself in KindBadges.
export const MATCH_KIND_LABELS = {
  tool: 'tool',
  thinking: 'thinking',
  title: 'title',
  file: 'file',
} satisfies Record<NonNullable<SearchHit['match_kinds']>[number], string>;

// Human label for a stored datePreset KEY (the popover stores the key; the chip
// shows the label). Falls back to the from→to range for a raw range (preset key
// null).
const DATE_PRESET_LABELS: Record<string, string> = {
  'this-month': 'This month',
  'last-month': 'Last month',
  'last-7d': 'Last 7d',
};

// One active-filter chip: a label + the patch that removes that axis (filters
// spec §4 — removable chips under the search box). `projects` produces one chip
// PER selected project so each is individually removable.
interface FilterChip { key: string; label: string; remove: () => void }

// True when any browse-filter axis is active (non-empty projects / non-null
// date / cost / rebuild). Drives the distinct filtered-to-zero empty state
// (spec §4 — "No conversations match these filters" + Clear filters), so a
// genuinely empty install keeps the generic "No conversations." copy.
function anyFilterActive(f: ConversationFilters): boolean {
  return (
    f.dateFrom != null ||
    f.dateTo != null ||
    f.projects.length > 0 ||
    f.models.length > 0 ||
    f.costMin != null ||
    f.costMax != null ||
    f.rebuildMin != null
  );
}

function activeFilterChips(f: ConversationFilters, source: ConversationSource): FilterChip[] {
  const chips: FilterChip[] = [];
  if (f.dateFrom || f.dateTo) {
    const label = f.datePreset
      ? DATE_PRESET_LABELS[f.datePreset] ?? f.datePreset
      : f.dateFrom && f.dateTo
        ? `${f.dateFrom} → ${f.dateTo}`
        : f.dateFrom
          ? `from ${f.dateFrom}`
          : `to ${f.dateTo}`;
    chips.push({
      key: 'date', label,
      remove: () => dispatch({ type: 'SET_CONVERSATION_FILTERS', patch: { dateFrom: null, dateTo: null, datePreset: null } }),
    });
  }
  for (const proj of f.projects) {
    chips.push({
      // Codex project filters are opaque resource keys on the wire. The
      // popover shows their retained labels; never leak the key in a chip.
      key: `proj:${proj}`, label: source === 'codex' ? 'Project' : proj,
      remove: () => dispatch({
        type: 'SET_CONVERSATION_FILTERS',
        patch: { projects: f.projects.filter((p) => p !== proj) },
      }),
    });
  }
  // #278 Theme C — one removable chip per selected model family; each removes
  // only its own family (mirroring the project chips).
  for (const fam of f.models) {
    chips.push({
      key: `model:${fam}`, label: fam,
      remove: () => dispatch({
        type: 'SET_CONVERSATION_FILTERS',
        patch: { models: f.models.filter((m) => m !== fam) },
      }),
    });
  }
  if (f.costMin != null) {
    chips.push({
      key: 'costMin', label: `≥$${f.costMin}`,
      remove: () => dispatch({ type: 'SET_CONVERSATION_FILTERS', patch: { costMin: null } }),
    });
  }
  if (f.costMax != null) {
    chips.push({
      key: 'costMax', label: `≤$${f.costMax}`,
      remove: () => dispatch({ type: 'SET_CONVERSATION_FILTERS', patch: { costMax: null } }),
    });
  }
  if (f.rebuildMin != null) {
    chips.push({
      key: 'rebuildMin', label: `≥${f.rebuildMin} ♻`,
      remove: () => dispatch({ type: 'SET_CONVERSATION_FILTERS', patch: { rebuildMin: null } }),
    });
  }
  return chips;
}

// Browse/search rail for the Conversations workspace (spec §4). When the
// needle is empty we browse the recent-conversations list (useConversations);
// otherwise we run the debounced cross-session search (useConversationSearch).
// The search input mirrors SessionsControls' input-mode discipline so global
// hotkeys stay suppressed while typing. The container carries the
// `conv-rail-search` class the view shell's '/' binding focuses.
export function ConversationRail() {
  const source = useSyncExternalStore(subscribeStore, () => getState().activeSource);
  return source === 'antigravity' ? <AntigravityRail /> : <ProviderRail source={source} />;
}

// #1146 — the viewer reads no Antigravity conversation yet, and the server
// answers every such request with a refusal. So nothing is requested, and the
// buttons stay as the way to the others.
function AntigravityRail() {
  return (
    <aside className="conv-rail">
      <div className="conv-rail-search">
        <RailSourceButtons source={null} onSelect={switchRailSource} />
      </div>
      <p className="conv-rail-empty">Antigravity conversations aren't available here yet.</p>
    </aside>
  );
}

/** Another provider's list starts clean. */
function switchRailSource(next: ConversationSource | 'all'): void {
  dispatch({ type: 'SET_ACTIVE_SOURCE', source: next });
  // During comparison pick, the selected conversation is the anchor. Keep it
  // mounted while switching sources so a Claude↔Codex pair can be chosen.
  if (!getState().comparePick) dispatch({ type: 'SELECT_CONVERSATION', conversationRef: null });
  dispatch({ type: 'CLEAR_CONVERSATION_FILTERS' });
  dispatch({ type: 'SET_CONVERSATION_SEARCH', text: '' });
}

function RailSourceButtons({ source, onSelect }: {
  source: ConversationSource | 'all' | null;
  onSelect: (next: ConversationSource | 'all') => void;
}) {
  return (
    <div className="conv-rail-source" role="group" aria-label="Conversation source">
      {(['claude', 'codex', 'all'] as const).map((item) => (
        <button
          key={item}
          type="button"
          aria-pressed={source === item}
          className={`conv-rail-source-btn${source === item ? ' is-on' : ''}`}
          onClick={() => onSelect(item)}
        >{SELECTION_LABEL[item]}</button>
      ))}
    </div>
  );
}

function ProviderRail({ source }: { source: ConversationSource | 'all' }) {
  const snapshot = useSyncExternalStore(subscribeStore, () => getState().snapshot);
  // #556 S5 §5.4 — the rail is the ONE deliberate exclusion from All's account
  // focus, carried over from the multi-account design's R4 decision: a
  // conversation is not account-scoped evidence, so the All path stays
  // EXPLICITLY unqualified and reads neither All slot. Only a provider tab
  // qualifies, and only from that provider's own slot.
  const storedAccount = useSyncExternalStore(
    subscribeStore,
    () => source === 'all' ? ALL_ACCOUNTS : getState().accountFocus.provider[source],
  );
  const accountKey = resolveAccountFocus(snapshot, source, storedAccount);
  const search = useSyncExternalStore(subscribeStore, () => getState().conversationSearch);
  const kind = useSyncExternalStore(subscribeStore, () => getState().conversationSearchKind);
  const selected = useSyncExternalStore(subscribeStore, () => getState().selectedConversationRef);
  const filtersOpen = useSyncExternalStore(subscribeStore, () => getState().convFiltersOpen);
  const filters = useSyncExternalStore(subscribeStore, () => getState().conversationFilters);
  const railSort = useSyncExternalStore(subscribeStore, () => getState().conversationRailSort);
  // #217 S7 F10 — comparison pick-mode. When `comparePick` is set (the reader's
  // "Compare with…" affordance fired START_COMPARE_PICK), the rail shows a banner
  // and rows PICK the second session (OPEN_COMPARE) instead of opening it. Esc
  // cancels.
  const comparePick = useSyncExternalStore(subscribeStore, () => getState().comparePick);
  // #228 S5 E5 — the shared rail title cache, so the pick banner names the
  // anchor session instead of echoing an opaque short hash.
  const titles = useSyncExternalStore(subscribeStore, () => getState().conversationTitles);
  const display = useDisplayTz();
  const ctx = { tz: display.resolvedTz, offsetLabel: display.offsetLabel };
  const inputRef = useRef<HTMLInputElement>(null);

  // Esc cancels pick-mode from anywhere in the rail (the banner's Cancel button
  // is the visible affordance; this is the keyboard parity). Bound only while
  // pick-mode is active so it never competes with the view-level Esc otherwise.
  // #304 S2 (Codex F1) — layered: while the search input owns focus (inputMode)
  // or the filters popover is open, THEIR Escape handlers must run (clear+blur /
  // close) — and on compact, stealing their Esc would unmount the rail with
  // `inputMode`/`convFiltersOpen` stranded (React fires no onBlur on unmount),
  // deadening the view keymap via inView. The next Escape cancels the pick.
  useEffect(() => {
    if (!comparePick) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== 'Escape') return;
      const s = getState();
      if (s.inputMode !== null || s.convFiltersOpen) return;
      e.stopPropagation();
      dispatch({ type: 'CANCEL_COMPARE_PICK' });
    };
    window.addEventListener('keydown', onKey, true);
    return () => window.removeEventListener('keydown', onKey, true);
  }, [comparePick]);

  // #304 S2 (Codex F5) — on compact the rail MOUNTS with pick already active
  // (the view-layer gate swaps the reader out), which strands focus on <body>
  // after the ⋯ trigger unmounts. Keyed on comparePick (not a previous-value
  // ref) so mount-with-active-pick counts as entry; the stranded-focus guard
  // keeps desktop entry (focus still on #conv-compare-with) untouched.
  useEffect(() => {
    if (!comparePick) return;
    const ae = document.activeElement;
    if (ae === null || ae === document.body) {
      document.querySelector<HTMLElement>('.conv-rail-pickcancel')?.focus();
    }
  }, [comparePick]);

  const isSearching = search.trim() !== '';
  const chips = source === 'all' ? [] : activeFilterChips(filters, source);
  // #228 S5 E5 — the cached title (truncated) when known, else the short hash.
  const pickLabel = comparePick ? pickBannerLabel(comparePick.anchor, titles) : null;
  const selectSource = (next: ConversationSource | 'all'): void => {
    if (next !== source) switchRailSource(next);
  };

  return (
    <aside className={`conv-rail${comparePick ? ' conv-rail--picking' : ''}`}>
      {comparePick && (
        <div className="conv-rail-pickbanner" role="status" aria-live="polite">
          <span className="conv-rail-pickbanner-text">
            Comparing with{' '}
            {pickLabel?.kind === 'title'
              ? <strong className="conv-rail-pickbanner-title">“{pickLabel.text}”</strong>
              : <code>{pickLabel?.text}</code>}
            {' '}— pick a session
          </span>
          <button
            type="button"
            className="conv-rail-pickcancel"
            aria-label="Cancel comparison pick"
            onClick={() => dispatch({ type: 'CANCEL_COMPARE_PICK' })}
          >
            Cancel
          </button>
        </div>
      )}
      <div className="conv-rail-search">
        <RailSourceButtons source={source} onSelect={selectSource} />
        {/* #228 S4 C4 — the search header is now two rows: a full-width input row
            (with a leading magnifier glyph) over a controls row (Filters + Sort).
            The single-row layout starved the input so even its placeholder
            truncated. The input keeps its class so the '/'/'f' focus selector
            (.conv-rail-search input) and the mobile 16px/44px override keep
            matching. */}
        <div className="conv-rail-search-bar">
          <div className="conv-rail-search-inputwrap">
            <span className="conv-rail-search-mag" aria-hidden="true">⌕</span>
            <input
              ref={inputRef}
              type="search"
              className="conv-rail-search-input"
              placeholder={`search ${source === 'all' ? 'all' : source === 'codex' ? 'Codex' : 'Claude'} conversations…`}
              value={search}
              onChange={(e) => dispatch({ type: 'SET_CONVERSATION_SEARCH', text: e.target.value })}
              onFocus={() => dispatch({ type: 'SET_INPUT_MODE', mode: 'search' })}
              onBlur={() => dispatch({ type: 'SET_INPUT_MODE', mode: null })}
              onKeyDown={(e) => {
                if (e.key === 'Escape') {
                  // #228 S4 D1 — the input owns its own Esc: clear the needle +
                  // blur, and stopPropagation so the Esc never reaches the document
                  // keydown listener (the in-house idiom FindBar already uses). The
                  // view-level Escape binding additionally gates on `inView`, so
                  // this is consistency, not redundant defense.
                  e.stopPropagation();
                  dispatch({ type: 'SET_CONVERSATION_SEARCH', text: '' });
                  inputRef.current?.blur();
                }
              }}
            />
          </div>
          <div className="conv-rail-search-controls">
            {/* #217 S4 / I-2.5 — filters apply to BOTH browse and search (the
                shared-filter decision), so the button stays enabled in search mode
                and the popover/chips render in both modes. */}
            <button
              type="button"
              className={`conv-rail-filters-btn${filtersOpen ? ' is-on' : ''}`}
              aria-expanded={filtersOpen}
              disabled={source === 'all'}
              title={source === 'all' ? 'Filters are source-specific' : 'Filter conversations'}
              onClick={() => dispatch({ type: 'TOGGLE_CONV_FILTERS' })}
              // The popover's own Esc-to-close only fires when focus is INSIDE
              // it; right after a click focus sits on this toggle (a sibling
              // outside the dialog), so close from here too — the natural Esc.
              onKeyDown={(e) => {
                if (filtersOpen && e.key === 'Escape') {
                  e.stopPropagation();
                  dispatch({ type: 'TOGGLE_CONV_FILTERS' });
                }
              }}
            >
              Filters ▾
            </button>
            {/* #217 S4 / I-2.4 — rail sort control. Always visible; the active key
                threads into the browse `sort` param via useConversations. */}
            <label className="conv-rail-sort">
              <span className="conv-rail-sort-label">Sort</span>
              <select
                className="conv-rail-sort-select"
                aria-label="Sort conversations"
                value={source === 'claude' ? railSort : 'recent'}
                disabled={source !== 'claude'}
                onChange={(e) => dispatch({
                  type: 'SET_CONVERSATION_RAIL_SORT',
                  sort: e.target.value as RailSortKey,
                })}
              >
                {SORT_OPTIONS.map((o) => (
                  <option key={o.key} value={o.key}>{o.label}</option>
                ))}
              </select>
            </label>
          </div>
        </div>
        {filtersOpen && source !== 'all' && (
          <ConversationFiltersPopover key={`${source}:${accountKey ?? 'all'}`} source={source} accountKey={accountKey ?? undefined} />
        )}
        {source === 'all' && <div className="conv-rail-composed-note">Merged locally · source-specific filters and sort</div>}
        {accountKey && <div className="conv-rail-composed-note">Scoped to the selected account</div>}
        {/* #620 S1 D3 (F8) — the message count on each row counts EVERY message
            in the session, subagent sidechains included, and a row's last
            activity can be a subagent outlasting the main thread. Stated
            unconditionally, because that is unconditionally what the number
            is. No second count is added: a main-thread count needs an
            envelope field, and the complete predicate for a main-thread turn
            is recorded in docs/dashboard-gotchas.md so S2 need not
            re-derive it. */}
        <div className="conv-rail-composed-note conv-rail-population-note">
          Message counts include subagent sidechains.
        </div>
        {chips.length > 0 && (
          <div className="conv-rail-filters-active">
            {chips.map((c) => (
              <button
                key={c.key}
                type="button"
                className="conv-rail-filters-activechip"
                title={`Remove ${c.label}`}
                aria-label={`Remove ${c.label}`}
                onClick={c.remove}
              >
                {c.label}<span className="conv-rail-filters-x" aria-hidden="true">✕</span>
              </button>
            ))}
            <button
              type="button"
              className="conv-rail-filters-clearall"
              onClick={() => dispatch({ type: 'CLEAR_CONVERSATION_FILTERS' })}
            >
              Clear all
            </button>
          </div>
        )}
      </div>
      {isSearching
        ? source === 'all'
          ? <AllSearchList needle={search} kind={kind} ctx={ctx} selectedId={selected} pickAnchor={comparePick?.anchor ?? null} />
          : <SearchList key={`${source}:${accountKey ?? 'all'}`} source={source} accountKey={accountKey ?? undefined} needle={search} kind={kind} ctx={ctx} selectedId={selected} pickAnchor={comparePick?.anchor ?? null} />
        : source === 'all'
          ? <AllBrowseList selectedId={selected} ctx={ctx} pickAnchor={comparePick?.anchor ?? null} />
          : <BrowseList key={`${source}:${accountKey ?? 'all'}`} source={source} accountKey={accountKey ?? undefined} selectedId={selected} ctx={ctx} pickAnchor={comparePick?.anchor ?? null} />}
    </aside>
  );
}

// #217 S7 F10 — the click action for a rail row, shared by browse + search rows.
// In pick-mode (`pickAnchor` set) a click on a NON-anchor row dispatches
// OPEN_COMPARE { a: anchor, b: row }; otherwise it falls back to the row's normal
// open/select action. The anchor row is rendered disabled, so its click never
// reaches here.
function pickOr(
  pickAnchor: ConversationRef | null,
  rowRef: ConversationRef,
  fallback: () => void,
): () => void {
  if (pickAnchor && !sameConversationRef(pickAnchor, rowRef)) {
    return () => dispatch({ type: 'OPEN_COMPARE', aRef: pickAnchor, bRef: rowRef });
  }
  return fallback;
}

interface RailCtx { tz: string; offsetLabel: string }

// #945 — one line per provider whose transcripts are read for the first time.
// Before the first of them is read the degraded notice says it instead.
function railIndexingNotes(
  data: Pick<UseConversations, 'indexing' | 'degraded'>, source: ConversationSource,
): string[] {
  const note = data.degraded ? null : indexingNote(SELECTION_LABEL[source], data.indexing);
  return note ? [note] : [];
}

// #945 — a row whose originals cannot all be read. The cause stands in the
// notice above the open conversation; the title only repeats it.
function GapChip({ state }: { state: TranscriptStateFields }) {
  const label = gapLabel(state);
  return label && <span className="conv-rail-kindb" title={gapCause(state)}>{label}</span>;
}

// #769 S6 / #802 browser QA P1 — the one rendering of a typed degraded read,
// shared by the browse rail and the search rail so the two cannot describe the
// same store state differently. It says what is happening and what clears it;
// the Retry affordance appears ONLY when re-issuing the read can plausibly
// change the answer, because a button that can never succeed is worse than no
// button at all.
function DegradedNotice({ notice, onRetry }: {
  notice: ConversationDegradedNotice;
  onRetry?: () => void;
}) {
  return (
    <div
      className="conv-rail-empty conv-rail-empty--degraded"
      role="status"
      data-testid="conv-rail-degraded"
      data-degraded-reason={notice.reason}
    >
      <div>{notice.message}</div>
      {notice.retryable && onRetry && (
        <button type="button" className="conv-rail-retry" onClick={() => onRetry()}>Retry</button>
      )}
    </div>
  );
}

function BrowseList({ source, accountKey, selectedId, ctx, pickAnchor }: { source: ConversationSource; accountKey?: string; selectedId: ConversationRef | null; ctx: RailCtx; pickAnchor: ConversationRef | null }) {
  const data = useConversations(source, { accountKey, selectedRef: selectedId });
  return <BrowseResults data={data} selectedId={selectedId} ctx={ctx} pickAnchor={pickAnchor} indexingNotes={railIndexingNotes(data, source)} />;
}

function AllBrowseList({ selectedId, ctx, pickAnchor }: { selectedId: ConversationRef | null; ctx: RailCtx; pickAnchor: ConversationRef | null }) {
  // Both requests are qualified. S7 deliberately has no source=all route.
  const claude = useConversations('claude', { qualified: true, selectedRef: selectedId });
  const codex = useConversations('codex', { qualified: true, selectedRef: selectedId });
  const data: UseConversations = {
    rows: mergeConversationRows(claude.rows, codex.rows),
    loading: claude.loading || codex.loading,
    error: claude.error && codex.error ? "Couldn't load either conversation source." : null,
    hasMore: claude.hasMore || codex.hasMore,
    loadMore: async () => { await Promise.all([claude.hasMore ? claude.loadMore() : undefined, codex.hasMore ? codex.loadMore() : undefined]); },
    loadingMore: claude.loadingMore || codex.loadingMore,
    retry: () => { claude.retry(); codex.retry(); },
    pending: claude.pending && codex.pending,
    // Only when BOTH sources degrade does the combined rail have nothing to
    // show. One degraded source leaves the other's rows on screen with a note,
    // the same way one failing source already does.
    degraded: claude.degraded && codex.degraded ? claude.degraded : null,
    indexing: null,
  };
  // When BOTH sources degrade the notice below already carries the sentence, so
  // the partial note must not repeat it — the rail printed it twice before this
  // guard. The note is for the genuinely PARTIAL case, where the other source's
  // rows are on screen and nothing else would say why one source is missing.
  const onlyOneDegraded = (claude.degraded == null) !== (codex.degraded == null);
  const partialNote = claude.error || codex.error
    ? 'One source is temporarily unavailable.'
    : onlyOneDegraded
      ? (claude.degraded ?? codex.degraded)!.message
      : claude.pending || codex.pending
        ? 'One source is still indexing.'
        : null;
  return <BrowseResults data={data} selectedId={selectedId} ctx={ctx} pickAnchor={pickAnchor} forcedRecent partialNote={partialNote} indexingNotes={[...railIndexingNotes(claude, 'claude'), ...railIndexingNotes(codex, 'codex')]} />;
}

function BrowseResults({ data, selectedId, ctx, pickAnchor, forcedRecent = false, partialNote = null, indexingNotes = [] }: {
  data: UseConversations;
  selectedId: ConversationRef | null;
  ctx: RailCtx;
  pickAnchor: ConversationRef | null;
  forcedRecent?: boolean;
  partialNote?: string | null;
  indexingNotes?: string[];
}) {
  const { rows, loading, error, hasMore, loadMore, loadingMore, retry, pending, degraded } = data;
  const filters = useSyncExternalStore(subscribeStore, () => getState().conversationFilters);
  const railSort = useSyncExternalStore(subscribeStore, () => getState().conversationRailSort);
  // One-line muted notes. Rendered above the list so they show even on an empty
  // or degraded result.
  const degradedNote = (
    <>
      {partialNote && <div className="conv-rail-filters-degraded">{partialNote}</div>}
      {indexingNotes.map((note) => <div key={note} className="conv-rail-filters-degraded">{note}</div>)}
    </>
  );
  // #769 S6 / #802 browser QA P1 — a degraded read is a STORE state, not a
  // load failure, so it takes the `pending` treatment (a `role="status"`
  // message) rather than the error treatment, and it offers Retry only where a
  // re-read can actually clear it. Placed above the error branch because the
  // two are mutually exclusive by construction in both hooks; the order states
  // that the named state wins over a generic one if that ever stops holding.
  if (degraded) return (
    <div className="conv-rail-list">{degradedNote}
      <DegradedNotice notice={degraded} onRetry={retry} />
    </div>
  );
  if (error) return (
    <div className="conv-rail-list">{degradedNote}
      <div className="conv-rail-empty">
        {error}
        <button type="button" className="conv-rail-retry" onClick={() => retry()}>Retry</button>
      </div>
    </div>
  );
  if (pending) return <div className="conv-rail-list"><div className="conv-rail-empty" role="status">Codex conversations are still indexing.</div></div>;
  if (loading && rows.length === 0) return <div className="conv-rail-list">{degradedNote}<div className="conv-rail-empty">Loading…</div></div>;
  if (rows.length === 0) {
    // spec §4 Empty state — filtered-to-zero is DISTINCT from no-conversations-
    // at-all: the former offers a one-click escape (Clear filters) so the user
    // isn't stranded behind an over-narrow filter set.
    if (anyFilterActive(filters)) {
      return (
        <div className="conv-rail-list">
          {degradedNote}
          <div className="conv-rail-empty conv-rail-empty--filtered">
            <div>No conversations match these filters.</div>
            <button
              type="button"
              className="conv-rail-empty-clear"
              onClick={() => dispatch({ type: 'CLEAR_CONVERSATION_FILTERS' })}
            >
              Clear filters
            </button>
          </div>
        </div>
      );
    }
    return <div className="conv-rail-list">{degradedNote}<div className="conv-rail-empty">No conversations.</div></div>;
  }
  // #238 S2 D1 — section off the EFFECTIVE sort: a list that is always in recent
  // order gets DATE headers (not repeating project headers over its rows).
  const effectiveSort = forcedRecent ? 'recent' : railSort;
  const isProjectSort = effectiveSort === 'project';
  // boundary key is case-insensitive (backend orders project labels COLLATE
  // NOCASE, so 'App'/'app' sort adjacent and must coalesce under one header).
  let lastKey: string | null = null;
  const now = Date.now();
  // #228 S4 D2 — suppress the per-row project label on single-project installs;
  // #238 S2 D1 — and under Project sort, where the section header already names
  // the project (so the row meta doesn't echo it).
  const hideProject = allOneProject(rows) || isProjectSort;
  return (
    <div className="conv-rail-list">
      {degradedNote}
      {rows.map((r) => {
        const label = railSectionLabel(effectiveSort, r, ctx.tz, now);
        const key = label === null ? null : label.toLowerCase();
        const showHeader = label !== null && key !== lastKey;
        if (key !== null) lastKey = key;
        return (
          <Fragment key={conversationRefKey(conversationSummaryRef(r))}>
            {showHeader && (
              <div
                className={`conv-rail-sec${isProjectSort ? ' conv-rail-sec--project' : ''}`}
                title={isProjectSort ? (label ?? undefined) : undefined}
              >
                {label}
              </div>
            )}
            <BrowseRow row={r} ctx={ctx} active={sameConversationRef(conversationSummaryRef(r), selectedId)} pickAnchor={pickAnchor} hideProject={hideProject} />
          </Fragment>
        );
      })}
      {hasMore && (
        // #217 S3 E10#7 — match SearchList's disabled-while-loading affordance
        // (decision d; no sentinel-ization). The button greys + shows a loading
        // label while a page is in flight so a second click can't re-fire.
        <button
          type="button"
          className="conv-rail-more"
          disabled={loadingMore}
          onClick={() => void loadMore()}
        >
          {loadingMore ? 'Loading…' : 'Load more'}
        </button>
      )}
    </div>
  );
}

function BrowseRow({ row, ctx, active, pickAnchor, hideProject }: {
  row: ConversationSummary; ctx: RailCtx; active: boolean; pickAnchor: ConversationRef | null; hideProject: boolean;
}) {
  const rowRef = conversationSummaryRef(row);
  const isAnchor = sameConversationRef(pickAnchor, rowRef);
  // #228 S4 D2 — the model chip from row.models (browse-only; search hits carry
  // no models). Empty models → no chip. #243: cap=1 — show ONLY the PRIMARY
  // model chip (row.models is now main-session-first, so this is opus, not a
  // haiku subagent) + a "+N" counter for the rest. One chip keeps the group
  // narrow enough to stay rigid (never clipped); the full list lives in the
  // reader header. #244: each chip carries its own colour class (cls) AND a
  // text label — a `fable` model renders a fable chip, an unrecognized model an
  // `other` chip labelled by its abbreviation, neither borrowing sonnet's id.
  const models = modelChipSummary(row.models, 1);
  return (
    <button
      type="button"
      className={`conv-rail-row${active ? ' is-active' : ''}${pickAnchor ? ' conv-rail-row--pick' : ''}${isAnchor ? ' conv-rail-row--anchor' : ''}`}
      disabled={isAnchor}
      aria-disabled={isAnchor || undefined}
      title={isAnchor ? 'This is the anchor session' : undefined}
      onClick={pickOr(pickAnchor, rowRef, () => dispatch({ type: 'SELECT_CONVERSATION', conversationRef: rowRef }))}
    >
      <div className="conv-rail-row-title">{row.title}</div>
      <span className={`conv-source-badge conv-source-badge--${rowRef.source}`}>{rowRef.source === 'codex' ? 'Codex' : 'Claude'}</span>
      {/* #304 S3 §2 — TWO-LINE meta contract. Line 1 = IDENTITY: [project ·]
          branch (ellipsize inside the overflow-hidden metaleft) + when (a rigid
          protected sibling, #238 S2 D4). Line 2 = STATS: the model chip + $cost +
          msg count, all rigid. Splitting the dense one-line meta lands the #243
          rigid-chip guarantee trivially (line-2 min-content ≈130px vs the 280px
          worst-case rail), so cost/msgs can never be pushed off. */}
      <div className="conv-rail-row-meta">
        <span className="conv-rail-row-metaleft">
          {!hideProject && <span className="conv-rail-row-project">{row.project_label || '—'}</span>}
          <span className="conv-rail-row-branch">{row.git_branch ?? '—'}</span>
        </span>
        {/* #238 S2 D4 — timestamp is a protected sibling (flex:0 0 auto), OUTSIDE
            the overflow-hidden metaleft, so project/branch ellipsize first and the
            time is never clipped. */}
        <span className="conv-rail-row-when">{fmt.startedShort(row.last_activity_utc, ctx, { noSuffix: true })}</span>
      </div>
      <div className="conv-rail-row-stats">
        {/* #243 — the #243 cap=1 rigid chip (+ optional "+N"). #304 S3 (Codex F4)
            — an `other` chip's DISPLAY label is bounded (Task 1); the untruncated
            id rides on `c.full` and is surfaced as the chip's title + accessible
            name only when it differs (a known family's text IS its name). The pill
            stays rigid — the bound lives in the label text, honoring #243 (never
            clip a chip mid-glyph). */}
        {models.chips.length > 0 && (
          <span className="conv-rail-row-model">
            {models.chips.map((c) => (
              <span
                key={c.model}
                className={`chip ${c.cls}`}
                style={modelChipStyle(c.model)}
                title={c.full !== c.label ? c.full : undefined}
                aria-label={c.full !== c.label ? c.full : undefined}
              >{c.label}</span>
            ))}
            {models.extra > 0 && <span className="conv-rail-row-model-more">+{models.extra}</span>}
          </span>
        )}
        <GapChip state={row} />
        <span className="conv-rail-row-cluster">
          <span className="conv-rail-row-cost">{fmt.usd2(row.cost_usd)}</span>
          <span className="conv-rail-row-msgs">{row.msg_count}</span>
        </span>
      </div>
    </button>
  );
}

// #177 S6 — single-select kind chip row, shown only while a needle is active.
// #217 S4 / I-3.2 — a subtle separator divides the content kinds (All …
// Thinking) from the two structural facets (Title / Files); the row still wraps
// to a second line on narrow widths (#205) and every chip keeps the ≥44px touch
// target via `.conv-rail-chip`.
function KindChips({ kind }: { kind: SearchKind }) {
  let prevGroup: 'content' | 'structural' | null = null;
  return (
    <div className="conv-rail-chips" role="radiogroup" aria-label="Search kind">
      {KIND_CHIPS.map((c) => {
        const checked = kind === c.kind;
        const needsSep = prevGroup !== null && c.group !== prevGroup;
        prevGroup = c.group;
        return (
          <Fragment key={c.kind}>
            {/* #228 S4 D7 — a deterministic full-width flex break before the
                first structural chip (Title), replacing the vertical separator
                rule. The break is a zero-height `flex-basis:100%` element (CSS),
                so Title/Files always begin their own line and there's no dangling
                rule on wrap. */}
            {needsSep && <span className="conv-rail-chips-break" aria-hidden="true" />}
            <button
              type="button"
              role="radio"
              aria-checked={checked}
              className={`conv-rail-chip${checked ? ' is-on' : ''}`}
              onClick={() => dispatch({ type: 'SET_CONVERSATION_SEARCH_KIND', kind: c.kind })}
            >
              {c.label}
            </button>
          </Fragment>
        );
      })}
    </div>
  );
}

function SearchList({ source, accountKey, needle, kind, ctx, selectedId, pickAnchor }: { source: ConversationSource; accountKey?: string; needle: string; kind: SearchKind; ctx: RailCtx; selectedId: ConversationRef | null; pickAnchor: ConversationRef | null }) {
  const data = useConversationSearch(needle, kind, source, { accountKey });
  return <SearchResults data={data} needle={needle} kind={kind} ctx={ctx} selectedId={selectedId} pickAnchor={pickAnchor} indexingNotes={railIndexingNotes(data, source)} />;
}

function AllSearchList({ needle, kind, ctx, selectedId, pickAnchor }: { needle: string; kind: SearchKind; ctx: RailCtx; selectedId: ConversationRef | null; pickAnchor: ConversationRef | null }) {
  const claude = useConversationSearch(needle, kind, 'claude', { qualified: true });
  const codex = useConversationSearch(needle, kind, 'codex', { qualified: true });
  const data: UseConversationSearch = {
    hits: mergeSearchHits(claude.hits, codex.hits),
    mode: claude.mode === 'like' || codex.mode === 'like' ? 'like' : claude.mode ?? codex.mode,
    total: claude.total + codex.total,
    loading: claude.loading || codex.loading,
    loadingMore: claude.loadingMore || codex.loadingMore,
    error: claude.error && codex.error ? 'Search failed for both sources.' : null,
    // Each hook knows by itself whether it has anything left.
    loadMore: () => { claude.loadMore(); codex.loadMore(); },
    pending: claude.pending && codex.pending,
    degraded: claude.degraded && codex.degraded ? claude.degraded : null,
    partial: furthestLimit(claude.partial, codex.partial),
    incomplete: claude.incomplete + codex.incomplete,
    indexing: null,
  };
  const onlyOneDegraded = (claude.degraded == null) !== (codex.degraded == null);
  const partialNote = claude.error || codex.error
    ? 'One source search is temporarily unavailable.'
    : onlyOneDegraded
      ? (claude.degraded ?? codex.degraded)!.message
      : claude.pending || codex.pending
        ? 'One source is still indexing.'
        : null;
  return <SearchResults data={data} needle={needle} kind={kind} ctx={ctx} selectedId={selectedId} pickAnchor={pickAnchor} partialNote={partialNote} indexingNotes={[...railIndexingNotes(claude, 'claude'), ...railIndexingNotes(codex, 'codex')]} />;
}

// Two searches that stopped early are complete only back to the nearer point.
function furthestLimit(
  a: UseConversationSearch['partial'], b: UseConversationSearch['partial'],
): UseConversationSearch['partial'] {
  if (!a || !b) return a ?? b;
  if (!a.searchedToUtc || !b.searchedToUtc) return { searchedToUtc: null };
  return a.searchedToUtc > b.searchedToUtc ? a : b;
}

function SearchResults({ data, needle, kind, ctx, selectedId, pickAnchor, partialNote = null, indexingNotes = [] }: {
  data: UseConversationSearch;
  needle: string;
  kind: SearchKind;
  ctx: RailCtx;
  selectedId: ConversationRef | null;
  pickAnchor: ConversationRef | null;
  partialNote?: string | null;
  indexingNotes?: string[];
}) {
  const { hits, mode, total, loading, loadingMore, error, loadMore, pending, degraded, partial, incomplete } = data;
  const remaining = total - hits.length;
  // Count line: "No results" / "{total} results" / "{total} results · basic
  // search".
  const countText = total === 0
    ? 'No results'
    : `${total} results${partial ? ' so far' : ''}${mode === 'like' ? ' · basic search' : ''}`;
  // #228 S4 D4 — a zero-result search shows a richer state block: it echoes the
  // (truncated) query, offers "Search all conversations" when a narrow facet is
  // active (no speculative second query for an All count — YAGNI), and a "Clear
  // search" action.
  const isEmpty = total === 0 && !loading && !error;
  // #945 — a search without an index stops after a while. It says how far it
  // got and goes on from there, also when it has found nothing yet.
  const older = partial && (
    <>
      <div className="conv-rail-search-filters-degraded" role="status">
        {partial.searchedToUtc
          ? `Searched back to ${fmt.startedShort(partial.searchedToUtc, ctx)}. Older conversations are not searched yet.`
          : 'Older conversations are not searched yet.'}
      </div>
      <button type="button" className="conv-rail-more" disabled={loadingMore} onClick={() => loadMore()}>
        {loadingMore ? 'Searching…' : 'Search older'}
      </button>
    </>
  );
  return (
    <div className="conv-rail-list">
      <KindChips kind={kind} />
      {partialNote && <div className="conv-rail-search-filters-degraded">{partialNote}</div>}
      {indexingNotes.map((note) => <div key={note} className="conv-rail-search-filters-degraded">{note}</div>)}
      {incomplete > 0 && !loading && (
        <div className="conv-rail-search-filters-degraded">
          {incomplete} {incomplete === 1 ? 'conversation' : 'conversations'} could not be searched in full.
        </div>
      )}
      {degraded && hits.length === 0
        ? <DegradedNotice notice={degraded} />
        : error
        ? <div className="conv-rail-empty" role="alert">{error}</div>
        : pending
          ? <div className="conv-rail-empty" role="status">Codex conversations are still indexing.</div>
        : loading && hits.length === 0
          ? <div className="conv-rail-empty" role="status">Searching…</div>
          : isEmpty
            ? (
              <>
              <div className="conv-rail-noresults" role="status">
                <div className="conv-rail-noresults-q">
                  No results {partial ? 'yet ' : ''}for “{needle.length > 40 ? needle.slice(0, 40) + '…' : needle}”
                </div>
                {kind !== 'all' && (
                  <button
                    type="button"
                    className="conv-rail-noresults-action"
                    onClick={() => dispatch({ type: 'SET_CONVERSATION_SEARCH_KIND', kind: 'all' })}
                  >
                    Search all conversations
                  </button>
                )}
                <button
                  type="button"
                  className="conv-rail-noresults-action"
                  onClick={() => dispatch({ type: 'SET_CONVERSATION_SEARCH', text: '' })}
                >
                  Clear search
                </button>
              </div>
              {older}
              </>
            )
            : (
              <>
                {degraded && <DegradedNotice notice={degraded} />}
                <div className="conv-rail-count" aria-live="polite">{countText}</div>
                {hits.map((h, i) => (
                  <SearchRow key={`${conversationRefKey(searchHitConversationRef(h))}-${h.uuid}-${i}`} hit={h} ctx={ctx} kind={kind} selectedId={selectedId} pickAnchor={pickAnchor} />
                ))}
                {older}
                {!degraded && !partial && hits.length < total && (
                  <button
                    type="button"
                    className="conv-rail-more"
                    disabled={loadingMore}
                    onClick={() => loadMore()}
                  >
                    Load {Math.min(50, remaining)} more ({remaining} remaining)
                  </button>
                )}
              </>
            )}
    </div>
  );
}

function SearchRow({ hit, ctx, kind, selectedId, pickAnchor }: { hit: SearchHit; ctx: RailCtx; kind: SearchKind; selectedId: ConversationRef | null; pickAnchor: ConversationRef | null }) {
  // #228 S4 D5 (Codex gate P1-1) — keep the RAW match_kinds for behavioral checks
  // (the file-hit layout switch), and feed only the DISPLAYED badge group through
  // visibleBadges (which drops the badge that merely echoes a single-kind facet).
  // Suppressing the 'file' badge in the Files facet must NOT strip the file-path
  // layout, so isFileHit reads rawBadges.
  const rawBadges = hit.match_kinds ?? [];
  const isFileHit = rawBadges.includes('file');
  const shownBadges = visibleBadges(rawBadges, kind);
  const hitRef = searchHitConversationRef(hit);
  const isAnchor = sameConversationRef(pickAnchor, hitRef);
  // #228 S4 D3 — you-are-here: a hit from the open conversation is highlighted
  // (multiple hits from the same session all highlight — they're all "in the
  // conversation you're reading").
  const active = sameConversationRef(hitRef, selectedId);
  // #217 S4 / I-3.3 — a kind=files hit renders the FILE PATH prominently (primary
  // line, file styling) with the session title secondary; its snippet IS the
  // plain path. Every other hit keeps the #177 S6 title-prominent layout. Click
  // navigates to `hit.uuid` for both — the first-turn anchor for a title hit, the
  // most-recent-touch anchor for a file hit — same as content hits.
  return (
    <button
      type="button"
      className={`conv-rail-row conv-rail-row--hit${active ? ' is-active' : ''}${isFileHit ? ' conv-rail-row--filehit' : ''}${pickAnchor ? ' conv-rail-row--pick' : ''}${isAnchor ? ' conv-rail-row--anchor' : ''}`}
      disabled={isAnchor}
      aria-disabled={isAnchor || undefined}
      title={isAnchor ? 'This is the anchor session' : undefined}
      onClick={pickOr(pickAnchor, hitRef, () =>
        dispatch({
          type: 'OPEN_CONVERSATION',
          conversationRef: hitRef,
          jump: buildConversationJump(hitRef, hit.uuid, true),
        }),
      )}
    >
      {isFileHit ? (
        // File hit: the path leads (file styling), the session title trails as a
        // muted secondary line, the badge group rides top-right OUTSIDE the
        // clamp box (same flex discipline as the title row).
        <>
          <div className="conv-rail-row-title conv-rail-row-title--hit">
            <span className="conv-rail-row-filepath conv-rail-row-title-text">{hit.snippet}</span>
            <span className={`conv-source-badge conv-source-badge--${hitRef.source}`}>{hitRef.source === 'codex' ? 'Codex' : 'Claude'}</span>
            {shownBadges.length > 0 && <KindBadges badges={shownBadges} />}
            <GapChip state={hit} />
          </div>
          <div className="conv-rail-row-filetitle">{hit.title}</div>
        </>
      ) : (
        // #177 S6 — title row is a flex line: the 2-line-clamped title TEXT as a
        // min-width:0 child, the badge group trailing and flex-shrink:0 OUTSIDE
        // the clamp box so a long title can never clip it off as a third line.
        <div className="conv-rail-row-title conv-rail-row-title--hit">
          <span className="conv-rail-row-title-text">{hit.title}</span>
          <span className={`conv-source-badge conv-source-badge--${hitRef.source}`}>{hitRef.source === 'codex' ? 'Codex' : 'Claude'}</span>
          {shownBadges.length > 0 && <KindBadges badges={shownBadges} />}
          <GapChip state={hit} />
        </div>
      )}
      {/* #228 S4 D5 — the per-hit $cost is dropped from search rows (it read
          $0.00 on most hits and the browse list + open reader already carry
          cost). Search-row meta is now project · when. */}
      <div className="conv-rail-row-meta">
        {/* #238 S2 D2 — project ellipsizes inside metaleft; #238 S2 D4 — the
            timestamp is the protected sibling so a long project label can't push
            it off the rail edge (no clip, no horizontal scrollbar). */}
        <span className="conv-rail-row-metaleft">
          <span className="conv-rail-row-project">{hit.project_label || '—'}</span>
        </span>
        <span className="conv-rail-row-when">{fmt.startedShort(hit.ts, ctx, { noSuffix: true })}</span>
      </div>
      {/* #217 S4 QA fix — suppress the bottom snippet row for a file hit: its
          `snippet` IS the path, already shown prominently on the filepath line
          above, so rendering it here too duplicates the path (and would wrap a
          plain path in a snippet highlight). Every other kind
          (prose/title/tool/thinking) keeps its snippet row; #1036 — the
          highlight comes only from the server's structured parts. */}
      {!isFileHit && hit.snippet !== null && <div className="conv-rail-row-snippet">{renderSnippet(hit.snippet, hit.snippet_parts)}</div>}
    </button>
  );
}

// #217 S4 / I-3.3 — the match-kind badge group, factored out so the title and
// file-hit layouts share one renderer. Labels route through MATCH_KIND_LABELS
// (title→"title", file→"file"; tool/thinking identity).
function KindBadges({ badges }: { badges: NonNullable<SearchHit['match_kinds']> }) {
  return (
    <span className="conv-rail-kindbs">
      {badges.map((b) => (
        <span key={b} className="conv-rail-kindb">{MATCH_KIND_LABELS[b] ?? b}</span>
      ))}
    </span>
  );
}
