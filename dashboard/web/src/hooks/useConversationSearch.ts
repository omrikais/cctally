import { useCallback, useEffect, useRef, useState, useSyncExternalStore } from 'react';
import { fetchJson, isAbortError } from '../lib/fetchJson';
import { getState, subscribeStore } from '../store/store';
import { useDebouncedValue } from './useDebouncedValue';
import { filterParams } from './conversationFilterParams';
import { adaptQualifiedSearch } from '../lib/conversationAdapters';
import { indexingShare } from '../lib/transcriptState';
import { conversationDegradedNotice, conversationDegradedReason, qualifiedSearchUrl, type ConversationDegradedNotice, type QualifiedSearchEnvelope } from '../lib/conversationTransport';
import type { ConversationSearchResult, ConversationSource, SearchHit, SearchKind } from '../types/conversation';

// Debounced cross-session search. Empty/whitespace needle -> no fetch, empty
// hits. 200ms debounce (even on the first keystroke: the rail mounts this hook
// with a non-empty needle, so useDebouncedValue is seeded with '' to defer it).
// `mode` (fts | like) lets the rail show a "· basic search" count-line suffix.
//
// #177 S6 — `kind` joins the fetch (a chip facet: all|prompts|assistant|tools|
// thinking) AND the debounced-needle effect deps: a kind change aborts any
// in-flight fetch and refetches from offset 0, REPLACING hits. `loadMore()`
// fetches offset=hits.length and APPENDS, guarded `!loadingMore && hits.length
// < total`. A loadMore response that lands after a needle/kind change is
// discarded by the same `ctlRef` abort discipline the offset-0 fetch uses.
//
// #217 S4 / I-2.5 — the SHARED `conversationFilters` state (the same set the
// browse rail uses) auto-applies to search: the six filter params thread into
// the URL, and a filter change is folded into the `url` callback's deps so it
// joins the reset/abort key (offset → 0, in-flight loadMore aborted via ctlRef)
// exactly like a needle/kind change.
export interface UseConversationSearch {
  hits: SearchHit[];
  mode: 'fts' | 'like' | null;
  total: number;
  loading: boolean;
  loadingMore: boolean;
  error: string | null;
  loadMore: () => void;
  pending: boolean;
  // #769 S6 / #802 browser QA P1 — the transcript store answered 200 with a
  // typed degraded envelope, which carries `results` and never `hits`. Reading
  // hits out of it threw and the rail printed "Search failed." over a store
  // that had answered successfully.
  degraded: ConversationDegradedNotice | null;
  // #945 — set while the search stopped before the oldest transcript, with how
  // far back it got. `loadMore()` then searches older ones, also when no hit is
  // shown yet.
  partial: { searchedToUtc: string | null } | null;
  // Conversations that could not be searched, or not in full.
  incomplete: number;
  // The share of the transcripts read so far, while they are first read.
  indexing: number | null;
}

type SearchPage = ConversationSearchResult & { cursor: string | null; pending: boolean };

const DEBOUNCE_MS = 200;

export function useConversationSearch(
  query: string,
  kind: SearchKind = 'all',
  source: ConversationSource = 'claude',
  options: { qualified?: boolean; accountKey?: string } = {},
): UseConversationSearch {
  const qualified = options.qualified === true || source === 'codex';
  const accountKey = options.accountKey;
  const [hits, setHits] = useState<SearchHit[]>([]);
  const [mode, setMode] = useState<'fts' | 'like' | null>(null);
  const [total, setTotal] = useState(0);
  const [fetching, setFetching] = useState(false);
  const [loadingMore, setLoadingMore] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [cursor, setCursor] = useState<string | null>(null);
  const [pending, setPending] = useState(false);
  const [degraded, setDegraded] = useState<ConversationDegradedNotice | null>(null);
  const [partial, setPartial] = useState<{ searchedToUtc: string | null } | null>(null);
  const [incomplete, setIncomplete] = useState(0);
  const [indexing, setIndexing] = useState<number | null>(null);
  const q = query.trim();
  // #217 S4 / I-2.5 — the shared browse filters (auto-applied to search). A
  // stable JSON key folds into the `url` callback's deps so a filter change
  // re-keys the page-0 effect (reset/abort) the same way a needle/kind change
  // does. `filtersRef` lets loadMore read the LATEST filters without re-creating
  // the callback on every filter edit.
  const filters = useSyncExternalStore(subscribeStore, () => getState().conversationFilters);
  const filterKey = JSON.stringify(filters);
  const filtersRef = useRef(filters);
  filtersRef.current = filters;
  const debouncedQ = useDebouncedValue(q, DEBOUNCE_MS, '');
  // ONE controller ref shared by the offset-0 fetch AND loadMore: any
  // needle/kind change (or a fresh page-0 fetch) aborts whatever it points at,
  // so a stale append can never commit over the newer query's state.
  const ctlRef = useRef<AbortController | null>(null);
  const degradedRef = useRef(false);
  // Latest hits length, read by loadMore without re-creating the callback on
  // every page (so the rail's button identity stays stable).
  const hitsLenRef = useRef(0);
  hitsLenRef.current = hits.length;
  const totalRef = useRef(0);
  totalRef.current = total;
  const partialRef = useRef(partial);
  partialRef.current = partial;
  const loadingMoreRef = useRef(false);
  loadingMoreRef.current = loadingMore;

  const url = useCallback(
    (offset: number, nextCursor?: string | null) => qualified
      ? qualifiedSearchUrl(source, { accountKey, query: debouncedQ, kind, limit: 50, cursor: nextCursor ?? undefined })
      : `/api/conversation/search?q=${encodeURIComponent(debouncedQ)}&limit=50&offset=${offset}&kind=${kind}${filterParams(filtersRef.current)}${accountKey ? `&account=${encodeURIComponent(accountKey)}` : ''}${nextCursor ? `&cursor=${encodeURIComponent(nextCursor)}` : ''}`,
    // filterKey is in the deps so a filter change re-creates `url` → re-fires the
    // keyed page-0 effect (reset/abort), even though the body reads filtersRef.
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [debouncedQ, kind, filterKey, source, qualified, accountKey],
  );

  const decode = useCallback((raw: unknown): SearchPage => {
    if (qualified) return adaptQualifiedSearch(source, raw as QualifiedSearchEnvelope, accountKey);
    const body = raw as ConversationSearchResult;
    return {
      ...body,
      hits: accountKey
        ? body.hits.map((hit) => ({
            ...hit,
            conversation_ref: { source, key: hit.session_id, account_key: accountKey },
          }))
        : body.hits,
      cursor: body.partial?.next_cursor ?? null,
      pending: false,
    };
  }, [source, qualified, accountKey]);

  const showLimits = useCallback((body: SearchPage, append: boolean) => {
    setPartial(body.partial ? { searchedToUtc: body.partial.searched_to_utc } : null);
    setIncomplete((prev) => Math.max(append ? prev : 0, body.incomplete ?? 0));
    setIndexing(indexingShare(body));
  }, []);

  // Reset on an empty needle, and abort any in-flight fetch the instant the raw
  // needle OR kind OR filter set changes — so a prior response can never commit
  // late over the newer query's state.
  useEffect(() => {
    if (!q) { setHits([]); setMode(null); setTotal(0); setError(null); setDegraded(null); setPartial(null); setIncomplete(0); setIndexing(null); }
    return () => { ctlRef.current?.abort(); };
  }, [q, kind, filterKey, source, qualified, accountKey]);

  // Page-0 fetch, keyed on the settled needle + the kind facet. REPLACES hits.
  useEffect(() => {
    // #177 S6 M2 — clear BOTH in-flight flags on the empty-needle early return.
    // `loadingMore` was previously left set here: unreachable as a live bug
    // (an empty needle unmounts SearchList, discarding this hook's state) but
    // defensive symmetry with the `fetching` reset.
    if (!debouncedQ) { setFetching(false); setLoadingMore(false); return; }
    const ctl = new AbortController();
    ctlRef.current = ctl;
    setHits([]);
    setTotal(0);
    setCursor(null);
    setPartial(null);
    setIncomplete(0);
    degradedRef.current = false;
    setDegraded(null);
    setFetching(true);
    setLoadingMore(false);
    fetchJson<ConversationSearchResult | QualifiedSearchEnvelope>(url(0), ctl.signal)
      .then((raw) => {
        if (ctlRef.current !== ctl || ctl.signal.aborted) return;
        // Before either branch reads `hits` off the body — the degraded
        // envelope has none.
        const degradedReason = conversationDegradedReason(raw);
        if (degradedReason != null) {
          setHits([]); setTotal(0); setCursor(null); setPending(false);
          degradedRef.current = true;
          setDegraded(conversationDegradedNotice(degradedReason));
          setError(null); setFetching(false);
          return;
        }
        setDegraded(null);
        const body = decode(raw);
        setHits(body.hits);
        showLimits(body, false);
        setMode(body.mode);
        setTotal(body.total);
        setCursor(body.cursor);
        setPending(body.pending);
        setError(null);
        setFetching(false);
      })
      .catch((e) => {
        if (isAbortError(e) || ctlRef.current !== ctl || ctl.signal.aborted) return;
        setError('Search failed.'); setFetching(false);
      });
    return () => ctl.abort();
  }, [debouncedQ, kind, url]);

  // Append the next page. Guarded so it can't fire while a load is in flight or
  // once everything is loaded. Shares ctlRef, so a needle/kind change aborts an
  // in-flight append and its response is discarded.
  const loadMore = useCallback(() => {
    if (degradedRef.current || loadingMoreRef.current) return;
    if (partialRef.current == null && hitsLenRef.current >= totalRef.current) return;
    const offset = hitsLenRef.current;
    const ctl = new AbortController();
    ctlRef.current = ctl;
    setLoadingMore(true);
    const ownsRequest = () => ctlRef.current === ctl && !ctl.signal.aborted;
    fetchJson<ConversationSearchResult | QualifiedSearchEnvelope>(url(offset, cursor), ctl.signal)
      .then((raw) => {
        // A degraded 200 has the route's EMPTY shape, not a hits array. Check
        // it before either adapter or the legacy branch reads the page body;
        // keep the already-rendered page and stop the cursor so repeated
        // scrolling cannot turn an actionable store state into "Search failed."
        if (!ownsRequest()) return;
        const degradedReason = conversationDegradedReason(raw);
        if (degradedReason != null) {
          degradedRef.current = true;
          setCursor(null);
          setPartial(null);
          setPending(false);
          setDegraded(conversationDegradedNotice(degradedReason));
          setError(null);
          setLoadingMore(false);
          return;
        }
        setDegraded(null);
        const body = decode(raw);
        setHits((prev) => [...prev, ...body.hits]);
        showLimits(body, true);
        setTotal(body.total);
        setMode(body.mode);
        setCursor(body.cursor);
        setPending(body.pending);
        setError(null);
        setLoadingMore(false);
      })
      .catch((e) => {
        if (isAbortError(e) || !ownsRequest()) return;   // stale append discarded on needle/kind change
        setError('Search failed.'); setLoadingMore(false);
      });
  }, [url, cursor, decode, showLimits]);

  // `loading` is DERIVED, not imperatively set: true while a non-empty needle's
  // results aren't ready — either the debounce hasn't caught up to the typed
  // needle (q !== debouncedQ, the immediate-feedback case) or the settled-needle
  // fetch is in flight. Deriving it avoids a stuck-true state when the needle
  // oscillates back to an already-settled value within the debounce window
  // (debouncedQ never changes, so no fetch re-fires to clear an imperative flag).
  const loading = q !== '' && (q !== debouncedQ || fetching);

  return { hits, mode, total, loading, loadingMore, error, loadMore, pending, degraded, partial, incomplete, indexing };
}
