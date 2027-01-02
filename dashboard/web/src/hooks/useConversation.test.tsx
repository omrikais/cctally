import { act, renderHook, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { useConversation } from './useConversation';
import { VIRTUAL_INDEX_BASE } from '../conversations/virtuosoFirstIndex';
import { adaptQualifiedOutline, buildQualifiedOutlinePositions } from '../lib/conversationAdapters';
import type { OutlineTurn } from '../types/conversation';

// #278: the per-conversation EventSource was lifted OUT of useConversation into
// useConversationLiveTail (tested separately). useConversation now consumes a
// shared { growthNonce, live } signal, so this test only drives `generated_at`
// (the global-tick fallback) plus the two new props.
// #303 — also expose `data_version` (the real change signal the fallback poll
// now keys on). `undefined` (the default) makes `revalToken` fall back to
// `generated_at`, so the pre-#303 tick tests keep exercising the every-tick path.
let mockGeneratedAt = 't0';
let mockDataVersion: string | undefined = undefined;
// #1154 — the real `useSnapshot()` returns the store's snapshot object, whose
// identity changes once per ACCEPTED envelope (`updateSnapshot`), and never on
// a plain re-render. The mock keeps that contract: it hands back the same object
// until generated_at / data_version / the accepted-envelope epoch changes, so a
// test can deliver an envelope that repeats both scalars (a pinned
// CCTALLY_AS_OF, a republished held snapshot) by bumping `mockEnvEpoch`.
let mockEnvEpoch = 0;
let mockEnvCache: { key: string; env: { generated_at: string; data_version: string | undefined } } | null = null;
vi.mock('./useSnapshot', () => ({
  useSnapshot: () => {
    const key = `${mockGeneratedAt}|${mockDataVersion ?? ''}|${mockEnvEpoch}`;
    if (mockEnvCache?.key !== key) {
      mockEnvCache = { key, env: { generated_at: mockGeneratedAt, data_version: mockDataVersion } };
    }
    return mockEnvCache.env;
  },
}));

function detail(items: unknown[], next_after: number | null, over: Record<string, unknown> = {}) {
  return {
    session_id: 's', project_label: 'p', git_branch: null,
    started_utc: '2026-01-01T00:00:00Z', last_activity_utc: '2026-01-01T02:00:00Z',
    cost_usd: 3, models: ['opus'], items, page: { next_after, has_more: next_after != null },
    ...over,
  };
}
const it1 = { kind: 'human', anchor: { session_id: 's', uuid: 'u1', id: 1 }, member_uuids: ['u1'], ts: 't', text: 'hi', blocks: [], is_sidechain: false };
const it2 = { kind: 'assistant', anchor: { session_id: 's', uuid: 'u2', id: 2 }, member_uuids: ['u2', 'u2b'], ts: 't', text: 'yo', blocks: [], model: 'opus', is_sidechain: false, cost_usd: 1 };
const it3 = { kind: 'assistant', anchor: { session_id: 's', uuid: 'u3', id: 3 }, member_uuids: ['u3'], ts: 't', text: 'live', blocks: [], model: 'opus', is_sidechain: false, cost_usd: 1 };
const it4 = { kind: 'human', anchor: { session_id: 's', uuid: 'u4', id: 4 }, member_uuids: ['u4'], ts: 't', text: 'more', blocks: [], is_sidechain: false };

function mockOnce(body: unknown, status = 200) {
  (globalThis.fetch as ReturnType<typeof vi.fn>).mockResolvedValueOnce({ ok: status < 400, status, json: async () => body } as Response);
}
beforeEach(() => {
  globalThis.fetch = vi.fn();
  mockGeneratedAt = 't0';
  mockDataVersion = undefined;
  mockEnvEpoch = 0;
  mockEnvCache = null;
});
afterEach(() => vi.restoreAllMocks());

// Bump generated_at + re-render to simulate one SSE tick reaching the hook.
function bumpTick(rerender: () => void, tag: string) {
  mockGeneratedAt = tag;
  rerender();
}

describe('useConversation', () => {
  it('adapts a qualified Claude detail envelope instead of treating it as the legacy shape', async () => {
    mockOnce({
      status: 'ok', conversation_key: 'v1.claude', title: 'Claude collision',
      items: [
        {
          item_key: 'cliv1_user', kind: 'human', timestamp_utc: '2026-07-14T12:00:00Z', model: null,
          blocks: [{ kind: 'text', text: 'Claude prompt' }], cost_usd: null, tokens: null,
        },
        {
          item_key: 'cliv1_assistant', kind: 'assistant', timestamp_utc: '2026-07-14T12:00:05Z', model: 'claude-opus-4-8',
          blocks: [{ kind: 'text', text: 'Claude reply' }], cost_usd: 0.5,
          tokens: { source: 'claude', input: 10, output: 20, cache_create: 3, cache_read: 4 },
        },
      ],
      page: { total: 2, returned: 2, before: null, after: null, has_before: false, has_after: false },
      children: [], parent: null, total_cost_usd: 0.5,
      tokens: { source: 'claude', input: 10, output: 20, cache_create: 3, cache_read: 4 },
    });
    const ref = { source: 'claude' as const, key: 'v1.claude' };
    const { result } = renderHook(() => useConversation(ref));

    await waitFor(() => expect(result.current.detail?.items).toHaveLength(2));
    expect(result.current.detail?.items.map((item) => [item.kind, item.anchor.uuid, item.text])).toEqual([
      ['human', 'cliv1_user', 'Claude prompt'],
      ['assistant', 'cliv1_assistant', 'Claude reply'],
    ]);
    expect(result.current.detail?.provider_meta?.source).toBe('claude');
    expect((globalThis.fetch as ReturnType<typeof vi.fn>).mock.calls[0][0]).toContain('/api/conversation/v1.claude');
  });

  // #463 S1, finding 15 — the paginator now returns an EMPTY page for an
  // unresolvable `after` cursor, where the old Codex kernel silently re-served
  // the head. Spec section 4 sanctions that, and the Claude kernel has always
  // behaved this way, but the Codex `fetchNext` path has never received one.
  // Verified here on the qualified Codex envelope rather than assumed to
  // transfer from the Claude-side handling.
  it('ends forward paging on an empty stale-cursor page rather than re-serving the head', async () => {
    const codexItem = (key: string, text: string) => ({
      item_key: key, kind: 'assistant', timestamp_utc: '2026-07-14T12:00:00Z',
      model: 'gpt-5.6-codex', blocks: [{ kind: 'assistant', text }],
      turn_item_key: key, segment_ordinal: 0, cost_usd: 0.1, tokens: null,
    });
    mockOnce({
      status: 'ok', conversation_key: 'v1.codex', title: 'Codex thread',
      items: [codexItem('civ1.a', 'first'), codexItem('civ1.b', 'second')],
      page: { total: 9, returned: 2, before: null, after: 'civ1.b', has_before: false, has_after: true },
      children: [], parent: null, total_cost_usd: 0.2, unattributed_cost_usd: 0,
    });
    const ref = { source: 'codex' as const, key: 'v1.codex' };
    const { result } = renderHook(() => useConversation(ref));
    await waitFor(() => expect(result.current.detail?.items).toHaveLength(2));
    expect(result.current.hasMore).toBe(true);

    // The stale-cursor page: zero items, both edge flags false, both cursors
    // null. This is `_stale_codex_page` on the wire.
    mockOnce({
      status: 'ok', conversation_key: 'v1.codex', title: 'Codex thread',
      items: [],
      page: { total: 9, returned: 0, before: null, after: null, has_before: false, has_after: false },
      children: [], parent: null, total_cost_usd: 0.2, unattributed_cost_usd: 0,
    });
    let op: unknown;
    await act(async () => { op = await result.current.loadMore(); });

    // The window is untouched — no duplicate head re-appended, nothing dropped.
    await waitFor(() => expect(result.current.detail?.items.map((item) => item.anchor.uuid))
      .toEqual(['civ1.a', 'civ1.b']));
    // Forward paging ends rather than looping on a cursor that cannot resolve.
    expect(result.current.hasMore).toBe(false);
    // An op is still emitted (addedBottom 0) so a follow-up trim tick fires.
    expect(op).toMatchObject({ op: 'append', addedBottom: 0, droppedTop: 0, droppedBottom: 0 });
    // A second call is a no-op: the cursor is null, so no further request goes out.
    const calls = (globalThis.fetch as ReturnType<typeof vi.fn>).mock.calls.length;
    await act(async () => { expect(await result.current.loadMore()).toBeNull(); });
    expect((globalThis.fetch as ReturnType<typeof vi.fn>).mock.calls).toHaveLength(calls);
  });

  it('loads page 1 for a session', async () => {
    mockOnce(detail([it1], 2));
    const { result } = renderHook(() => useConversation('s'));
    await waitFor(() => expect(result.current.detail?.items).toHaveLength(1));
    expect(result.current.detail?.cost_usd).toBe(3);
    expect((globalThis.fetch as ReturnType<typeof vi.fn>).mock.calls[0][0]).toContain('/api/conversation/s?limit=500');
  });

  it('appends pages via the after cursor', async () => {
    mockOnce(detail([it1], 2));
    const { result } = renderHook(() => useConversation('s'));
    await waitFor(() => expect(result.current.detail?.items).toHaveLength(1));
    mockOnce(detail([it2], null));
    await act(async () => { await result.current.loadMore(); });
    await waitFor(() => expect(result.current.detail?.items).toHaveLength(2));
    expect((globalThis.fetch as ReturnType<typeof vi.fn>).mock.calls[1][0]).toContain('after=2');
    expect(result.current.hasMore).toBe(false);
  });

  it('tail-polls after a generated_at tick once fully paged, appending new turns + fresh header (#175 F4)', async () => {
    // Page 1: two items, next_after null -> fully paged (hasMore false).
    mockOnce(detail([it1, it2], null, { cost_usd: 1 }));
    const { result, rerender } = renderHook(() => useConversation('s'));
    await waitFor(() => expect(result.current.detail?.items).toHaveLength(2));
    expect(result.current.hasMore).toBe(false);

    // Next tick: the §6 overlap window re-returns it1+it2 (cursor null, the
    // whole 2-item accumulator fits TAIL_WINDOW) plus one genuinely-new turn +
    // a fresh whole-session cost. Stays fully-paged (next_after null), single fetch.
    mockOnce(detail([it1, it2, it3], null, { cost_usd: 2 }));
    await act(async () => { bumpTick(rerender, 't1'); await Promise.resolve(); });
    await waitFor(() => expect(result.current.detail?.items).toHaveLength(3));
    expect(result.current.detail?.items.map((i) => i.anchor.id)).toEqual([1, 2, 3]);

    // The overlap poll keyed off the window cursor — null here (2 items ≤ window),
    // so NO `after=` is sent and the server re-returns the full window.
    expect(String((globalThis.fetch as ReturnType<typeof vi.fn>).mock.calls.at(-1)![0])).not.toContain('after=');
    // Header totals refreshed from the tail response.
    expect(result.current.detail?.cost_usd).toBe(2);
    // Still fully paged after a live append.
    expect(result.current.hasMore).toBe(false);
  });

  it('reports typed store degradation from a later detail page rather than silently failing', async () => {
    mockOnce(detail([it1], 1));
    const { result } = renderHook(() => useConversation('s'));
    await waitFor(() => expect(result.current.detail?.items).toHaveLength(1));
    mockOnce({ status: 'degraded', degraded_reason: 'schema_behind', items: [] });
    await act(async () => { await result.current.loadMore(); });
    expect(result.current.degraded).toMatchObject({ reason: 'schema_behind' });
    expect(result.current.error).toBeNull();
  });

  it('reports typed degradation from a tail refresh while retaining the already-read page', async () => {
    mockOnce(detail([it1], null));
    const { result, rerender } = renderHook(() => useConversation('s'));
    await waitFor(() => expect(result.current.detail?.items).toHaveLength(1));
    mockOnce({ status: 'degraded', degraded_reason: 'maintenance', items: [] });
    await act(async () => { bumpTick(rerender, 't1'); await Promise.resolve(); });
    await waitFor(() => expect(result.current.degraded?.reason).toBe('maintenance'));
    expect(result.current.detail?.items).toHaveLength(1);
  });

  it('does not show a stale degraded detail response after the conversation changes', async () => {
    let resolveOld!: (response: Response) => void;
    (globalThis.fetch as ReturnType<typeof vi.fn>).mockImplementationOnce(() => new Promise<Response>((resolve) => { resolveOld = resolve; }));
    mockOnce(detail([it2], null, { session_id: 'new' }));
    const { result, rerender } = renderHook(({ sid }) => useConversation(sid), { initialProps: { sid: 'old' } });
    rerender({ sid: 'new' });
    await waitFor(() => expect(result.current.detail?.session_id).toBe('new'));
    await act(async () => {
      resolveOld({ ok: true, status: 200, json: async () => ({ status: 'degraded', degraded_reason: 'maintenance' }) } as Response);
      await Promise.resolve(); await Promise.resolve();
    });
    expect(result.current.detail?.session_id).toBe('new');
    expect(result.current.degraded).toBeNull();
  });

  it('exposes a monotonic tailRevision bumped on each successful pollTail merge — including an overlap-window mutation that does NOT change items.length (#217 S4 / I-1.6 Codex P1)', async () => {
    // Page 1: it1+it2 fully paged.
    mockOnce(detail([it1, it2], null, { cost_usd: 1 }));
    const { result, rerender } = renderHook(() => useConversation('s'));
    await waitFor(() => expect(result.current.detail?.items).toHaveLength(2));
    const rev0 = result.current.tailRevision;

    // A live tail re-returns the SAME two ids but with it2 REPLACED in place
    // (a fold/update into an already-delivered turn — its text changed). The
    // length is UNCHANGED (2 → 2), yet the find corpus changed: tailRevision
    // MUST still bump. (items.length as the signal would miss this — the P1 trap.)
    const it2mut = { ...it2, text: 'yo (folded skill body added)', cost_usd: 2 };
    mockOnce(detail([it1, it2mut], null, { cost_usd: 2 }));
    await act(async () => { bumpTick(rerender, 't1'); await Promise.resolve(); });
    await waitFor(() => expect(result.current.detail?.items[1].text).toBe('yo (folded skill body added)'));
    expect(result.current.detail?.items).toHaveLength(2);             // length unchanged
    expect(result.current.tailRevision).toBeGreaterThan(rev0);        // but revision bumped

    // A genuinely-new append also bumps it (monotonic).
    const rev1 = result.current.tailRevision;
    mockOnce(detail([it1, it2mut, it3], null, { cost_usd: 3 }));
    await act(async () => { bumpTick(rerender, 't2'); await Promise.resolve(); });
    await waitFor(() => expect(result.current.detail?.items).toHaveLength(3));
    expect(result.current.tailRevision).toBeGreaterThan(rev1);
  });

  it('does NOT bump tailRevision when a poll changes nothing, so an idle find bar stays quiet (#217 S4 / I-1 fixup, #1123)', async () => {
    // Page 1: it1+it2 fully paged.
    mockOnce(detail([it1, it2], null, { cost_usd: 1 }));
    const { result, rerender } = renderHook(() => useConversation('s'));
    await waitFor(() => expect(result.current.detail?.items).toHaveLength(2));
    const rev0 = result.current.tailRevision;
    const op0 = result.current.lastOp;

    // #1123: what the server really sends for an unchanged conversation is the
    // overlap window again (here the whole two-item accumulator, as new JSON
    // objects), never an empty list. Nothing in the find corpus changed, so
    // tailRevision MUST stay put and no append op is emitted; otherwise every
    // live-tail `ready` (and, with live-tail off, every data change) makes an
    // open find bar abort its in-flight /find and re-run it, which can drop a
    // Next/Previous step across a page boundary.
    mockOnce(detail([structuredClone(it1), structuredClone(it2)], null, { cost_usd: 1.5 }));
    await act(async () => { bumpTick(rerender, 't-quiet'); await Promise.resolve(); });
    await waitFor(() => expect(result.current.detail?.cost_usd).toBe(1.5));   // header refresh still applies
    await act(async () => { await Promise.resolve(); });
    expect(result.current.tailRevision).toBe(rev0);
    expect(result.current.lastOp).toBe(op0);

    // An empty overlap response is a no-op too. (Header refresh still applies;
    // it is not gated.)
    mockOnce(detail([], null, { cost_usd: 1 }));
    await act(async () => { bumpTick(rerender, 't1'); await Promise.resolve(); });
    // Let any (erroneous) state update settle before asserting no bump.
    await act(async () => { await Promise.resolve(); });
    expect(result.current.detail?.items).toHaveLength(2);              // unchanged
    expect(result.current.tailRevision).toBe(rev0);                    // NO bump on a no-op poll

    // Sanity: a subsequent NON-empty poll still bumps (proves the gate isn't
    // wedged off — the no-op suppression is path-specific, not global).
    mockOnce(detail([it1, it2, it3], null, { cost_usd: 2 }));
    await act(async () => { bumpTick(rerender, 't2'); await Promise.resolve(); });
    await waitFor(() => expect(result.current.detail?.items).toHaveLength(3));
    expect(result.current.tailRevision).toBeGreaterThan(rev0);
  });

  it('refreshes last_anchor when a live tail append adds a new final turn (jump-to-latest staleness)', async () => {
    // REGRESSION (jump-to-latest stale anchor): the "Latest ↓" control jumps to
    // detail.last_anchor. pollTail's partial merge refreshed items/cost/models/
    // title but DROPPED last_anchor, so after a live append the anchor stayed at
    // the page-1 (entry-time) final turn — clicking "Latest" landed on a stale
    // message, never the genuinely-newest one.
    //
    // Page 1: it1+it2 fully paged; last_anchor = it2 (the final turn at load).
    mockOnce(detail([it1, it2], null, { last_anchor: { session_id: 's', uuid: 'u2', id: 2 } }));
    const { result, rerender } = renderHook(() => useConversation('s'));
    await waitFor(() => expect(result.current.detail?.items).toHaveLength(2));
    expect(result.current.detail?.last_anchor?.id).toBe(2);

    // A live tail append adds it3 — now the genuinely-final turn. The server's
    // response carries a FRESH last_anchor (id 3, computed from the whole-session
    // tail). The merge must adopt it so jump-to-latest targets the newest turn.
    mockOnce(detail([it1, it2, it3], null, { last_anchor: { session_id: 's', uuid: 'u3', id: 3 } }));
    await act(async () => { bumpTick(rerender, 't1'); await Promise.resolve(); });
    await waitFor(() => expect(result.current.detail?.items).toHaveLength(3));

    // RED before fix: last_anchor stuck at id 2 (page-1 value). GREEN after: id 3.
    expect(result.current.detail?.last_anchor?.id).toBe(3);
    expect(result.current.detail?.last_anchor?.uuid).toBe('u3');
  });

  it('refreshes last_activity_utc on a live tail append (same dropped-field class as last_anchor)', async () => {
    // last_activity_utc grows with each new turn too; pollTail dropped it for the
    // same reason it dropped last_anchor. Lock it so the merge keeps carrying the
    // whole-session-fresh value forward.
    mockOnce(detail([it1, it2], null, { last_activity_utc: '2026-01-01T02:00:00Z' }));
    const { result, rerender } = renderHook(() => useConversation('s'));
    await waitFor(() => expect(result.current.detail?.items).toHaveLength(2));
    expect(result.current.detail?.last_activity_utc).toBe('2026-01-01T02:00:00Z');

    mockOnce(detail([it1, it2, it3], null, { last_activity_utc: '2026-01-01T03:30:00Z' }));
    await act(async () => { bumpTick(rerender, 't1'); await Promise.resolve(); });
    await waitFor(() => expect(result.current.detail?.last_activity_utc).toBe('2026-01-01T03:30:00Z'));
  });

  it('drains a >PAGE tail burst within one tick (#175 F4, §6 overlap)', async () => {
    // Page 1: fully paged with a single item (well inside TAIL_WINDOW=10, so the
    // overlap fetches carry no `after=` cursor — the whole accumulator IS the
    // window and the server re-returns it each page).
    mockOnce(detail([it1], null));
    const { result, rerender } = renderHook(() => useConversation('s'));
    await waitFor(() => expect(result.current.detail?.items).toHaveLength(1));

    // One tick, two overlap pages. Each page re-returns the current window plus a
    // genuinely-new turn. Page A appends it3 and signals next_after != null so the
    // bounded drain loops again in the SAME tick; page B re-returns the grown
    // window + it4 then exhausts (next_after null).
    mockOnce(detail([it1, it3], 3));       // tail page A: window + it3, more to come
    mockOnce(detail([it1, it3, it4], null)); // tail page B: window + it4, exhausted
    await act(async () => { bumpTick(rerender, 't1'); await Promise.resolve(); });
    await waitFor(() => expect(result.current.detail?.items).toHaveLength(3));

    // The two new turns appended in order — no duplication despite the window
    // being re-returned each page.
    expect(result.current.detail?.items.map((i) => i.anchor.id)).toEqual([1, 3, 4]);
    // Both overlap fetches keyed off the window cursor (null → no `after=`),
    // never the strict last item.
    const calls = (globalThis.fetch as ReturnType<typeof vi.fn>).mock.calls;
    expect(String(calls[calls.length - 2][0])).not.toContain('after=');
    expect(String(calls[calls.length - 1][0])).not.toContain('after=');
    // The stored cursor stays null while live-tailing (still fully paged).
    expect(result.current.hasMore).toBe(false);
  });

  it('replays a tick that arrives mid-fetch exactly once (coalesce, #175 F4)', async () => {
    // Fully paged (hasMore false). The FIRST tail fetch is held pending via a
    // deferred resolver while two more ticks arrive. pollTail sees pollingRef
    // set on each and records pendingTickRef (coalesced — multiple ticks collapse
    // into one pending flag). When the first fetch resolves, the `finally` replays
    // exactly ONE additional `?after=` fetch — not zero, not two.
    // NOTE §6 overlap: page 1 holds 2 items (≤ TAIL_WINDOW=10), so the tail
    // fetches carry NO `after=` cursor — the whole accumulator is the window and
    // the server re-returns it. We distinguish the page-1 load from tail fetches
    // by call ORDER (the first request is page 1), not by an `after=` substring.
    let resolveFirst!: (body: unknown) => void;
    let calls = 0;
    let tailCount = 0;
    (globalThis.fetch as ReturnType<typeof vi.fn>).mockImplementation(() => {
      calls += 1;
      if (calls === 1) {
        // page-1 load resolves immediately (fully paged).
        return Promise.resolve({ ok: true, status: 200, json: async () => detail([it1, it2], null) } as Response);
      }
      // Tail fetches. Hold the FIRST one pending; resolve later ones immediately.
      tailCount += 1;
      if (tailCount === 1) {
        return new Promise((resolve) => {
          resolveFirst = (body: unknown) => resolve({ ok: true, status: 200, json: async () => body } as Response);
        });
      }
      // The replay re-returns the (grown) window with nothing new → no append.
      return Promise.resolve({ ok: true, status: 200, json: async () => detail([it1, it2, it3], null) } as Response);
    });

    const { result, rerender } = renderHook(() => useConversation('s'));
    await waitFor(() => expect(result.current.detail?.items).toHaveLength(2));
    expect(result.current.hasMore).toBe(false);

    // Tick 1 kicks off the first tail fetch (held pending via resolveFirst).
    await act(async () => { bumpTick(rerender, 't1'); await Promise.resolve(); });
    await waitFor(() => expect(tailCount).toBe(1));

    // Ticks 2 and 3 arrive while the first fetch is still pending. pollTail sees
    // pollingRef set both times and only records pendingTickRef — no new fetch yet.
    await act(async () => { bumpTick(rerender, 't2'); await Promise.resolve(); });
    await act(async () => { bumpTick(rerender, 't3'); await Promise.resolve(); });
    expect(tailCount).toBe(1); // still only the in-flight fetch

    // Resolve the first fetch with the overlap window + the new it3; the
    // `finally` replays the single coalesced tick.
    await act(async () => { resolveFirst(detail([it1, it2, it3], null)); for (let i = 0; i < 6; i++) await Promise.resolve(); });
    await waitFor(() => expect(tailCount).toBe(2));

    // Exactly ONE replay fetch — the two coalesced ticks did NOT each spawn one.
    expect(tailCount).toBe(2);
    // The first fetch's overlap merge appended it3 exactly once (no dup from the
    // re-returned window); the replay re-returned the same window and appended
    // nothing further.
    expect(result.current.detail?.items.map((i) => i.anchor.id)).toEqual([1, 2, 3]);
  });

  it('does not tail-poll while hasMore is true (#175 F4)', async () => {
    mockOnce(detail([it1], 2));            // page 1 has a cursor -> hasMore true
    const { result, rerender } = renderHook(() => useConversation('s'));
    await waitFor(() => expect(result.current.hasMore).toBe(true));
    (globalThis.fetch as ReturnType<typeof vi.fn>).mockClear();
    await act(async () => { bumpTick(rerender, 't1'); await Promise.resolve(); });
    // The tick fired but the tail poll is suppressed while still paginating.
    expect(globalThis.fetch).not.toHaveBeenCalled();
  });

  it('refreshes the whole-session header even when the tail response is empty (#175 F4)', async () => {
    mockOnce(detail([it1, it2], null, { cost_usd: 1, models: ['opus'] }));
    const { result, rerender } = renderHook(() => useConversation('s'));
    await waitFor(() => expect(result.current.detail?.items).toHaveLength(2));

    // Empty tail (no new turns) but fresh header totals (e.g. a re-priced turn).
    mockOnce(detail([], null, { cost_usd: 5, models: ['opus', 'sonnet'] }));
    await act(async () => { bumpTick(rerender, 't1'); await Promise.resolve(); });
    await waitFor(() => expect(result.current.detail?.cost_usd).toBe(5));

    // No item growth, header merged.
    expect(result.current.detail?.items).toHaveLength(2);
    expect(result.current.detail?.models).toEqual(['opus', 'sonnet']);
  });

  it('#193: live tail updates a rewritten title (P1-4)', async () => {
    // Page 1 carries the initial ai-title.
    mockOnce(detail([it1, it2], null, { title: 'Old' }));
    const { result, rerender } = renderHook(() => useConversation('s'));
    await waitFor(() => expect(result.current.detail?.items).toHaveLength(2));
    expect(result.current.detail?.title).toBe('Old');

    // Empty tail (no new turns) but the ai-title was rewritten mid-session. The
    // merge must propagate body.title so an OPEN reader's header re-titles.
    mockOnce(detail([], null, { title: 'New' }));
    await act(async () => { bumpTick(rerender, 't1'); await Promise.resolve(); });
    await waitFor(() => expect(result.current.detail?.title).toBe('New'));
    expect(result.current.detail?.items).toHaveLength(2);
  });

  // ── §6 overlap upsert (Bug 1) ──────────────────────────────────────────
  // The tail poll re-fetches a small recent WINDOW (TAIL_WINDOW=10) from the
  // cursor just BEFORE that window, so the window is re-returned and a later
  // fold/update into an already-delivered item reaches the live client. Items
  // outside the window are untouched; in-window items are replaced in place if
  // still returned, deleted if absent; genuinely-new items append.

  it('§6: a fold into a recently-delivered window item updates it in place (no dup)', async () => {
    // Page 1: two items, fully paged. it2 carries an EMPTY blocks list (a Skill
    // chip whose body hasn't folded yet).
    const it2chip = { ...it2, blocks: [{ kind: 'tool_call', tool_use_id: 'tu1', name: 'Skill' }] };
    mockOnce(detail([it1, it2chip], null));
    const { result, rerender } = renderHook(() => useConversation('s'));
    await waitFor(() => expect(result.current.detail?.items).toHaveLength(2));
    expect(result.current.detail?.items[1].blocks).toHaveLength(1);

    // Tick: the overlap window re-returns it1 + it2 (cursor is null since the
    // total ≤ TAIL_WINDOW). it2's blocks now carry the folded skill body. The
    // server returns the SAME anchor.id for it2 → replace in place, not append.
    const it2folded = { ...it2, blocks: [{ kind: 'tool_call', tool_use_id: 'tu1', name: 'Skill' }, { kind: 'text', text: 'folded skill body' }] };
    mockOnce(detail([it1, it2folded], null));
    await act(async () => { bumpTick(rerender, 't1'); await Promise.resolve(); });
    await waitFor(() => expect(result.current.detail?.items[1].blocks).toHaveLength(2));

    // Replaced in place — exactly two items, no duplicate it2.
    expect(result.current.detail?.items).toHaveLength(2);
    expect(result.current.detail?.items.map((i) => i.anchor.id)).toEqual([1, 2]);
    // The pre-window page (it1) is byte-untouched.
    expect(result.current.detail?.items[0]).toBe(it1);
    // No `after=` cursor on this fetch — the whole accumulator is the window.
    const last = (globalThis.fetch as ReturnType<typeof vi.fn>).mock.calls.at(-1)![0] as string;
    expect(last).not.toContain('after=');
  });

  it('§6 P1-E: an item folded AWAY (absent from the refreshed window) is deleted', async () => {
    // Page 1: three items, fully paged. it2 is a standalone skill body the
    // kernel will later DROP (Phase-4b) once it folds into it1's chip.
    mockOnce(detail([it1, it2, it3], null));
    const { result, rerender } = renderHook(() => useConversation('s'));
    await waitFor(() => expect(result.current.detail?.items).toHaveLength(3));

    // Tick: the refreshed window omits it2 (id 2) — it folded away. Within the
    // window, the locally-held it2 must be DELETED, not preserved or duplicated.
    mockOnce(detail([it1, it3], null));
    await act(async () => { bumpTick(rerender, 't1'); await Promise.resolve(); });
    await waitFor(() => expect(result.current.detail?.items).toHaveLength(2));
    expect(result.current.detail?.items.map((i) => i.anchor.id)).toEqual([1, 3]);
  });

  it('§6 P1-E: a fold-distance BEYOND the window is NOT picked up (documents the bound)', async () => {
    // Build 12 items; the fold targets item id 1 — that is 11 items back from
    // the last item, beyond TAIL_WINDOW=10. The cursor on the tick is
    // items[splitIdx-1].anchor.id where splitIdx = 12-10 = 2 → after=2. So the
    // server's `after=2` window starts at id 3 and NEVER re-returns id 1; the
    // stale id-1 item is left as-is. This asserts the documented window bound.
    const many = Array.from({ length: 12 }, (_, i) => ({
      kind: 'assistant', anchor: { session_id: 's', uuid: `m${i + 1}`, id: i + 1 },
      member_uuids: [`m${i + 1}`], ts: 't', text: `t${i + 1}`,
      blocks: [{ kind: 'text', text: `orig${i + 1}` }], model: 'opus', is_sidechain: false, cost_usd: 0,
    }));
    mockOnce(detail(many, null));
    const { result, rerender } = renderHook(() => useConversation('s'));
    await waitFor(() => expect(result.current.detail?.items).toHaveLength(12));

    // Tick: the window (after=2) re-returns ids 3..12 only, with id 1's content
    // CHANGED on the server. Because id 1 is outside the window, the client never
    // sees the change.
    const refreshed = many.slice(2).map((m) => ({ ...m }));
    mockOnce(detail(refreshed, null));
    await act(async () => { bumpTick(rerender, 't1'); await Promise.resolve(); });
    // Give the merge a tick to settle.
    await waitFor(() => {
      const last = (globalThis.fetch as ReturnType<typeof vi.fn>).mock.calls.at(-1)![0] as string;
      expect(last).toContain('after=2');
    });

    // id 1's stale content is unchanged (folds beyond the window are not seen).
    const head = result.current.detail?.items[0];
    expect(head?.anchor.id).toBe(1);
    expect(head?.blocks[0]).toMatchObject({ text: 'orig1' });
    expect(result.current.detail?.items).toHaveLength(12);
  });

  it('§6: genuinely-new turns still append past the window', async () => {
    mockOnce(detail([it1, it2], null));
    const { result, rerender } = renderHook(() => useConversation('s'));
    await waitFor(() => expect(result.current.detail?.items).toHaveLength(2));

    // Tick: window re-returns it1+it2 (unchanged) plus a genuinely-new it3.
    mockOnce(detail([it1, it2, it3], null));
    await act(async () => { bumpTick(rerender, 't1'); await Promise.resolve(); });
    await waitFor(() => expect(result.current.detail?.items).toHaveLength(3));
    expect(result.current.detail?.items.map((i) => i.anchor.id)).toEqual([1, 2, 3]);
  });

  it('surfaces a not-found error on 404 and leaves detail null', async () => {
    mockOnce({}, 404);
    const { result } = renderHook(() => useConversation('missing'));
    await waitFor(() => expect(result.current.error).toBe('Conversation not found.'));
    expect(result.current.detail).toBeNull();
    expect(result.current.loading).toBe(false);
  });

  it('surfaces a degraded qualified detail as an actionable state', async () => {
    mockOnce({
      status: 'degraded', conversation_key: 'v1.codex-deep-link',
      degraded_reason: 'maintenance',
    });
    const { result } = renderHook(() => useConversation({ source: 'codex', key: 'v1.codex-deep-link' }));

    await waitFor(() => expect(result.current.degraded).not.toBeNull());
    expect(result.current.detail).toBeNull();
    expect(result.current.error).toBeNull();
    expect(result.current.loading).toBe(false);
    expect(result.current.degraded).toMatchObject({ reason: 'maintenance', retryable: true });
    expect(result.current.degraded!.message).toContain('maintenance');
  });

  it('retries a recoverable degraded detail and clears the notice on success', async () => {
    mockOnce({ status: 'degraded', conversation_key: 'v1.retry', degraded_reason: 'maintenance' });
    const { result } = renderHook(() => useConversation({ source: 'codex', key: 'v1.retry' }));
    await waitFor(() => expect(result.current.degraded).not.toBeNull());

    mockOnce({
      status: 'ok', conversation_key: 'v1.retry', title: 'Recovered',
      items: [], page: { total: 0, returned: 0, before: null, after: null, has_before: false, has_after: false },
      children: [], parent: null, total_cost_usd: 0, unattributed_cost_usd: 0,
    });
    await act(async () => { result.current.retry(); });
    await waitFor(() => expect(result.current.detail?.title).toBe('Recovered'));
    expect(result.current.degraded).toBeNull();
    expect(result.current.error).toBeNull();
  });

  // #217 S3 E2 — loadToTarget (replaces loadUntil + loadToEnd) forward-paging.
  // Outline turns for direction resolution (u1 at index 0, u2 at index 1).
  const fwdOutline = [
    { uuid: 'u1', kind: 'human', member_uuids: ['u1'], subagent_key: null, parent_uuid: null, is_sidechain: false, ts: null, label: '' },
    { uuid: 'u2', kind: 'assistant', member_uuids: ['u2', 'u2b'], subagent_key: null, parent_uuid: null, is_sidechain: false, ts: null, label: '' },
  ] as OutlineTurn[];

  it('loadToTarget pages forward until the target uuid is loaded (replaces loadUntil)', async () => {
    mockOnce(detail([it1], 2));
    const { result } = renderHook(() => useConversation('s', { outlineTurns: fwdOutline }));
    await waitFor(() => expect(result.current.detail?.items).toHaveLength(1));
    mockOnce(detail([it2], null));         // u2b is a member of it2 (outline turn u2, index 1, below)
    await act(async () => { await result.current.loadToTarget('u2b'); });
    await waitFor(() => expect(result.current.detail?.items).toHaveLength(2));
  });

  it('loadToTarget terminates at exhaustion when the target never appears in the window', async () => {
    // The target IS an outline turn (so direction resolves) but its page never
    // arrives before the forward cursor exhausts — loadToTarget must resolve, not
    // hang, once next_after goes null.
    const exhaustOutline = [
      ...fwdOutline,
      { uuid: 'u9', kind: 'human', member_uuids: ['u9'], subagent_key: null, parent_uuid: null, is_sidechain: false, ts: null, label: '' },
    ] as OutlineTurn[];
    mockOnce(detail([it1], 2));            // page 1, more to come
    const { result } = renderHook(() => useConversation('s', { outlineTurns: exhaustOutline }));
    await waitFor(() => expect(result.current.detail?.items).toHaveLength(1));
    mockOnce(detail([it2], null));         // page 2 exhausts; u9 never arrives
    await act(async () => { await result.current.loadToTarget('u9'); });
    // Exactly 2 fetches: the page-1 effect + one forward page that exhausted.
    expect((globalThis.fetch as ReturnType<typeof vi.fn>).mock.calls).toHaveLength(2);
  });

  it('loadToTarget backs off after a transient page failure and still reaches the target (#480)', async () => {
    mockOnce(detail([it1], 2));
    const { result } = renderHook(() => useConversation('s', { outlineTurns: fwdOutline }));
    await waitFor(() => expect(result.current.detail?.items).toHaveLength(1));

    (globalThis.fetch as ReturnType<typeof vi.fn>).mockRejectedValueOnce(new Error('transient page failure'));
    mockOnce(detail([it2], null));

    const started = performance.now();
    let drain: unknown;
    await act(async () => { drain = await result.current.loadToTarget('u2b'); });

    expect(performance.now() - started, 'retry must not be an immediate hot loop').toBeGreaterThanOrEqual(80);
    expect((globalThis.fetch as ReturnType<typeof vi.fn>).mock.calls).toHaveLength(3);
    expect(drain).toMatchObject({ failed: false });
    expect(result.current.detail?.items.some((item) => item.member_uuids.includes('u2b'))).toBe(true);
  });

  it('loadToTarget stops after three failed page attempts instead of draining forever (#480)', async () => {
    mockOnce(detail([it1], 2));
    const { result } = renderHook(() => useConversation('s', { outlineTurns: fwdOutline }));
    await waitFor(() => expect(result.current.detail?.items).toHaveLength(1));

    // Six failures plus a rescue response keep the RED run bounded on current
    // main: the buggy loop burns through all six immediately and reaches the
    // rescue page, while the fixed drain must stop before that response.
    for (let i = 0; i < 6; i++) {
      (globalThis.fetch as ReturnType<typeof vi.fn>).mockRejectedValueOnce(new Error(`persistent page failure ${i}`));
    }
    mockOnce(detail([], null));

    let drain: unknown;
    await act(async () => { drain = await result.current.loadToTarget('u2b'); });

    expect((globalThis.fetch as ReturnType<typeof vi.fn>).mock.calls).toHaveLength(4); // open + 3 attempts
    expect(drain).toMatchObject({ found: false, exhausted: false, failed: true });
    expect(result.current.hasMore).toBe(true); // cursor stays retryable; failure is not exhaustion
  });

  it('loadToTarget drains an unbounded number of forward pages (no 20-page cap; jump-to-latest spec §5)', async () => {
    // A conversation whose pages exceed the old 20-cap: page 1 + 25 subsequent
    // pages, each carrying ONE item. loadToTarget(last) must drain ALL pages so
    // the final turn lands — no cap (paging strictly advances toward the target).
    const longOutline = Array.from({ length: 26 }, (_, i) => ({
      uuid: `u${i + 1}`, kind: 'human', member_uuids: [`u${i + 1}`],
      subagent_key: null, parent_uuid: null, is_sidechain: false, ts: null, label: '',
    })) as OutlineTurn[];
    const page = (id: number, more: boolean) => {
      const item = {
        kind: 'human', anchor: { session_id: 'sess-long', uuid: `u${id}`, id },
        member_uuids: [`u${id}`], ts: 't', text: `m${id}`, blocks: [], is_sidechain: false,
      };
      return detail([item], more ? id + 1 : null, { session_id: 'sess-long' });
    };
    mockOnce(page(1, true));                       // page 1 (effect-loaded)
    const { result } = renderHook(() => useConversation('sess-long', { outlineTurns: longOutline }));
    await waitFor(() => expect(result.current.detail).not.toBeNull());
    for (let id = 2; id <= 26; id++) mockOnce(page(id, id < 26));
    await act(async () => { await result.current.loadToTarget('u26'); });
    expect(result.current.detail!.items.length).toBe(26);
    expect(result.current.hasMore).toBe(false);
    expect(result.current.detail!.items.at(-1)!.anchor.id).toBe(26);
  });

  it('never exposes the previous session\'s detail under the new sid on switch (#183 stale-media 404)', async () => {
    // REGRESSION (cross-session stale-media 404, useConversation.ts derive guard):
    // The fetch effect clears `detail` only in the POST-commit passive phase, so
    // the render right after `sessionId` changes used to return the previous
    // session's `detail` for one commit — while TranscriptContext already carried
    // the new sid, so an auto-fetching MediaFigure built /<newSid>/media?tool_use_id
    // =<oldId> → 404. A setState-in-render reset does NOT fix it (the first render
    // of the new session still returns the stale value); the fix DERIVES the
    // exposed detail in the same render pass (only surface it when the
    // REQUESTED loadedSessionId === sessionId — keyed on the requested sid,
    // not the body's self-reported session_id).
    //
    // We trace EVERY render the hook produces and assert no render that requested
    // s2 ever carried a detail belonging to s1. The new session's fetch is
    // deferred (never resolves) so ONLY a stale-detail leak — not fresh data —
    // could populate detail under s2. RED without the guard: a render with
    // {sid:'s2', detail:<s1>} appears.
    const renders: Array<{ sid: string; detailSid: string | null }> = [];
    (globalThis.fetch as ReturnType<typeof vi.fn>).mockImplementation((url: string) => {
      if (url.includes('/api/conversation/s1')) {
        return Promise.resolve({ ok: true, status: 200, json: async () => detail([it1], null) } as Response);
      }
      return new Promise(() => {}); // s2 page-1 never resolves
    });
    const { result, rerender } = renderHook(
      ({ sid }) => {
        const r = useConversation(sid);
        renders.push({ sid, detailSid: r.detail?.session_id ?? null });
        return r;
      },
      { initialProps: { sid: 's1' } },
    );
    await waitFor(() => expect(result.current.detail?.session_id).toBe('s'));

    // Switch to s2. Across every render the hook produces for s2, detail must be
    // null (loading) — never s1's detail. The fix's derive guard makes this hold
    // in the SAME render pass, not one commit later.
    act(() => { rerender({ sid: 's2' }); });
    const s2Renders = renders.filter((r) => r.sid === 's2');
    expect(s2Renders.length).toBeGreaterThan(0);
    expect(s2Renders.every((r) => r.detailSid === null)).toBe(true);
    expect(result.current.detail).toBeNull();
    expect(result.current.loading).toBe(true);
  });

  it('drops a stale cross-session page that resolves after the session changed', async () => {
    // REGRESSION (cross-session clobber guard, useConversation.ts ~L76):
    //   if (sessionRef.current !== sid) return false;
    // Scenario: s1 page-1 loads (has a cursor). A loadMore() kicks off s1's
    // page-2 fetch but we hold its resolver. We then switch the hook to s2,
    // let s2's page-1 resolve, and ONLY THEN resolve s1's slow page-2. The
    // late s1 page must NOT be appended onto s2's detail — the guard drops it.
    //
    // We drive fetch with per-URL deferred resolvers so the s1 page-2 promise
    // stays pending across the session swap, deterministically.
    const deferred: Record<string, { resolve: (body: unknown) => void }> = {};
    const sN1 = { ...it1, anchor: { ...it1.anchor, session_id: 's2' }, member_uuids: ['s2-u1'] };
    (globalThis.fetch as ReturnType<typeof vi.fn>).mockImplementation((url: string) => {
      // Page-1 loads (no `after=`) resolve immediately; the s1 page-2 load
      // (`after=`) is deferred so we control exactly when it lands.
      if (url.includes('/api/conversation/s1') && !url.includes('after=')) {
        return Promise.resolve({ ok: true, status: 200, json: async () => detail([it1], 2) } as Response);
      }
      if (url.includes('/api/conversation/s2')) {
        return Promise.resolve({ ok: true, status: 200, json: async () => detail([sN1], null) } as Response);
      }
      // s1 page-2 (the slow one) — return a promise we resolve by hand.
      return new Promise((resolve) => {
        deferred[url] = { resolve: (body: unknown) => resolve({ ok: true, status: 200, json: async () => body } as Response) };
      });
    });

    const { result, rerender } = renderHook(({ sid }) => useConversation(sid), { initialProps: { sid: 's1' } });
    await waitFor(() => expect(result.current.detail?.items).toHaveLength(1));
    expect(result.current.detail?.items[0].anchor.session_id).toBe('s');

    // Kick off s1's page-2 (deferred — promise registered, not yet resolved).
    let morePromise!: Promise<unknown>;
    act(() => { morePromise = result.current.loadMore(); });
    await waitFor(() => expect(Object.keys(deferred).some((u) => u.includes('after='))).toBe(true));

    // Switch session to s2 while s1 page-2 is still in flight; let s2 page-1 land.
    rerender({ sid: 's2' });
    await waitFor(() => expect(result.current.detail?.items[0]?.anchor.session_id).toBe('s2'));
    expect(result.current.detail?.items).toHaveLength(1);

    // NOW resolve the stale s1 page-2. Without the guard this would append
    // s1's items onto s2's detail; with it, the page is dropped.
    const staleUrl = Object.keys(deferred).find((u) => u.includes('after='))!;
    await act(async () => { deferred[staleUrl].resolve(detail([it2], null)); await morePromise; });

    // s2's detail is untouched: still exactly s2's page-1, no s1 items appended.
    expect(result.current.detail?.items).toHaveLength(1);
    expect(result.current.detail?.items.map((i) => i.anchor.session_id)).toEqual(['s2']);
  });
});

// #278 Theme B — the reader consumes a shared { growthNonce, live } signal
// (from useConversationLiveTail via ConversationsView/ConversationReader) instead
// of owning its own EventSource. The global-tick refetch is a FALLBACK gated on
// !live; a growthNonce bump is the genuine-growth trigger (still bottom-edge
// gated by pollTail's hasMore guard, unchanged).
describe('useConversation — #278 live-tail gate', () => {
  it('with live=true, a global tick does NOT pollTail', async () => {
    mockOnce(detail([it1, it2], null));   // fully paged (next_after null)
    const { result, rerender } = renderHook(
      ({ nonce, live }) => useConversation('s', { growthNonce: nonce, live }),
      { initialProps: { nonce: 0, live: true } });
    await waitFor(() => expect(result.current.detail?.items).toHaveLength(2));
    const before = (globalThis.fetch as ReturnType<typeof vi.fn>).mock.calls.length;
    // Advance the global tick: no refetch — the live-tail push owns growth.
    mockGeneratedAt = 't1';
    await act(async () => { rerender({ nonce: 0, live: true }); await Promise.resolve(); });
    expect((globalThis.fetch as ReturnType<typeof vi.fn>).mock.calls.length).toBe(before);
  });

  it('a growthNonce bump pollTails and appends the new turn (fully paged, live=true)', async () => {
    mockOnce(detail([it1, it2], null));
    const { result, rerender } = renderHook(
      ({ nonce, live }) => useConversation('s', { growthNonce: nonce, live }),
      { initialProps: { nonce: 0, live: true } });
    await waitFor(() => expect(result.current.detail?.items).toHaveLength(2));
    // Bump the nonce: pollTail fetches the §6 overlap window (cursor null — 2 ≤
    // TAIL_WINDOW) and appends the genuinely-new turn.
    mockOnce(detail([it1, it2, it3], null));
    await act(async () => { rerender({ nonce: 1, live: true }); await Promise.resolve(); });
    await waitFor(() => expect(result.current.detail?.items).toHaveLength(3));
    expect(result.current.detail?.items.map((i) => i.anchor.id)).toEqual([1, 2, 3]);
    expect(String((globalThis.fetch as ReturnType<typeof vi.fn>).mock.calls.at(-1)![0])).not.toContain('after=');
  });

  it('with live=false, the global tick still pollTails (memo-backed fallback)', async () => {
    mockOnce(detail([it1, it2], null));
    const { result, rerender } = renderHook(
      ({ nonce, live }) => useConversation('s', { growthNonce: nonce, live }),
      { initialProps: { nonce: 0, live: false } });
    await waitFor(() => expect(result.current.detail?.items).toHaveLength(2));
    // Global tick fires pollTail because live-tail is off.
    mockOnce(detail([it1, it2, it3], null));
    mockGeneratedAt = 't1';
    await act(async () => { rerender({ nonce: 0, live: false }); await Promise.resolve(); });
    await waitFor(() => expect(result.current.detail?.items).toHaveLength(3));
  });
});

// #217 S3 E2 — the bidirectional windowed pager: open-at-bottom (?tail=1),
// reverse paging (loadPrev → ?before=), a unified loadToTarget(uuid) with
// nearest-edge direction + member-uuid resolution, and jump-to-latest = ?tail=1.
// The hook now takes an `openIntent` (so the FIRST fetch is precedence-correct,
// Codex P1) and `outlineTurns` (for loadToTarget's direction decision).
describe('useConversation — bidirectional windowed pager (#217 S3 E2)', () => {
  // A detail with explicit top + bottom edge keys.
  function pageDetail(
    items: unknown[],
    edges: { next_after?: number | null; has_more?: boolean; prev_before?: number | null; has_prev?: boolean },
    over: Record<string, unknown> = {},
  ) {
    return {
      session_id: 's', project_label: 'p', git_branch: null,
      started_utc: '2026-01-01T00:00:00Z', last_activity_utc: '2026-01-01T02:00:00Z',
      cost_usd: 3, models: ['opus'], items,
      page: {
        next_after: edges.next_after ?? null,
        has_more: edges.has_more ?? (edges.next_after != null),
        prev_before: edges.prev_before ?? null,
        has_prev: edges.has_prev ?? false,
      },
      ...over,
    };
  }
  // Outline turns the hook uses for loadToTarget direction decisions. Each turn's
  // own uuid + member uuids (it2 folds 'u2b').
  const outlineTurns: OutlineTurn[] = [
    { uuid: 'u1', kind: 'human', member_uuids: ['u1'], subagent_key: null, parent_uuid: null, is_sidechain: false, ts: null, label: '' },
    { uuid: 'u2', kind: 'assistant', member_uuids: ['u2', 'u2b'], subagent_key: null, parent_uuid: null, is_sidechain: false, ts: null, label: '' },
    { uuid: 'u3', kind: 'assistant', member_uuids: ['u3'], subagent_key: null, parent_uuid: null, is_sidechain: false, ts: null, label: '' },
    { uuid: 'u4', kind: 'human', member_uuids: ['u4'], subagent_key: null, parent_uuid: null, is_sidechain: false, ts: null, label: '' },
  ];

  function lastUrl(): string {
    return String((globalThis.fetch as ReturnType<typeof vi.fn>).mock.calls.at(-1)![0]);
  }

  it('open-at-bottom: a multi-page session fetches ?tail=1 and lands on the tail window (bottom edge)', async () => {
    // tail page: the LAST window. has_prev:true (multi-page) so the top edge is
    // armed; the bottom edge has nothing more (it IS the tail).
    mockOnce(pageDetail([it3, it4], { next_after: null, has_more: false, prev_before: 3, has_prev: true }));
    const { result } = renderHook(() => useConversation('s', { outlineTurns, openIntent: { kind: 'tail' } }));
    await waitFor(() => expect(result.current.detail?.items).toHaveLength(2));
    // FIRST request is ?tail=1 (no head-fetch first).
    expect((globalThis.fetch as ReturnType<typeof vi.fn>).mock.calls[0][0]).toContain('tail=1');
    expect((globalThis.fetch as ReturnType<typeof vi.fn>).mock.calls[0][0]).not.toContain('after=');
    // Bottom edge: nothing more (live-tail eligible). Top edge: armed.
    expect(result.current.hasMore).toBe(false);
    expect(result.current.hasPrev).toBe(true);
    expect(result.current.prevBefore).toBe(3);
    // Multi-page (has_prev) ⇒ land at the bottom.
    expect(result.current.openScrollIntent).toBe('bottom');
  });

  it('open-at-bottom: a single-page session (?tail=1 → has_prev:false) keeps all items and reports "top"', async () => {
    mockOnce(pageDetail([it1, it2, it3], { next_after: null, has_more: false, prev_before: null, has_prev: false }));
    const { result } = renderHook(() => useConversation('s', { outlineTurns, openIntent: { kind: 'tail' } }));
    await waitFor(() => expect(result.current.detail?.items).toHaveLength(3));
    expect((globalThis.fetch as ReturnType<typeof vi.fn>).mock.calls[0][0]).toContain('tail=1');
    expect(result.current.hasMore).toBe(false);
    expect(result.current.hasPrev).toBe(false);
    // Single page (everything fits) ⇒ read from the start.
    expect(result.current.openScrollIntent).toBe('top');
  });

  it.each([
    ['an unchanged', [] as number[]],
    ['a growing', [15]],
  ])('keeps a prepend that lands while %s live-tail poll is in flight (#1123)', async (_label, grown) => {
    const mk = (id: number) => ({
      kind: 'assistant', anchor: { session_id: 's', uuid: `u${id}`, id }, member_uuids: [`u${id}`],
      ts: 't', text: `turn ${id}`, blocks: [], model: 'opus', is_sidechain: false, cost_usd: 1,
    });
    const range = (from: number, to: number) => Array.from({ length: to - from + 1 }, (_, k) => mk(from + k));
    // Tail open on a multi-page conversation: window 3..14 (more than
    // TAIL_WINDOW, so the poll sends a cursor), top edge armed.
    mockOnce(pageDetail(range(3, 14), { next_after: null, has_more: false, prev_before: 3, has_prev: true }));
    const { result, rerender } = renderHook(() => useConversation('s', { outlineTurns, openIntent: { kind: 'tail' } }));
    await waitFor(() => expect(result.current.detail?.items).toHaveLength(12));

    // A tick starts a tail poll; its response is held.
    let resolvePoll: ((r: Response) => void) | undefined;
    (globalThis.fetch as ReturnType<typeof vi.fn>).mockImplementationOnce(
      () => new Promise<Response>((resolve) => { resolvePoll = resolve; }));
    await act(async () => { bumpTick(rerender, 't1'); await Promise.resolve(); });
    await waitFor(() => expect(resolvePoll).toBeDefined());
    expect(lastUrl()).toContain('after=4');

    // Meanwhile the user reaches the top and the reverse page lands.
    mockOnce(pageDetail(range(1, 2), { next_after: 99, has_more: true, prev_before: null, has_prev: false }));
    await act(async () => { await result.current.loadPrev(); });
    await waitFor(() => expect(result.current.detail?.items).toHaveLength(14));

    // The held poll answers with the window after its cursor (fresh objects),
    // plus any growth. The prepended page must survive the write.
    await act(async () => {
      resolvePoll!({ ok: true, status: 200, json: async () => pageDetail(
        [...range(5, 14), ...grown.map(mk)], { next_after: null }) } as Response);
      await Promise.resolve(); await Promise.resolve();
    });
    await act(async () => { await Promise.resolve(); });
    expect(result.current.detail?.items.map((i: { anchor: { id: number } }) => i.anchor.id))
      .toEqual([...range(1, 14), ...grown.map(mk)].map((i) => i.anchor.id));
  });

  it('runs the cap trim that an unchanged live-tail poll held back (#1123)', async () => {
    // Each item carries blocks so a prepended page pushes the window over the
    // block cap (WINDOW_CAP_BLOCKS 4000): 12 x 200 + 2 x 1000 = 4400.
    const mk = (id: number, n: number) => ({
      kind: 'assistant', anchor: { session_id: 's', uuid: `u${id}`, id }, member_uuids: [`u${id}`],
      ts: 't', text: `turn ${id}`, model: 'opus', is_sidechain: false, cost_usd: 1,
      blocks: Array.from({ length: n }, (_, k) => ({ type: 'text', text: `b${k}` })),
    });
    const tail = () => Array.from({ length: 12 }, (_, k) => mk(3 + k, 200));
    mockOnce(pageDetail(tail(), { next_after: null, has_more: false, prev_before: 3, has_prev: true }));
    const { result, rerender } = renderHook(() => useConversation('s', { outlineTurns, openIntent: { kind: 'tail' } }));
    await waitFor(() => expect(result.current.detail?.items).toHaveLength(12));

    // A tail poll is in flight while the reverse page lands, so the prepend's
    // trim is skipped.
    let resolvePoll: ((r: Response) => void) | undefined;
    (globalThis.fetch as ReturnType<typeof vi.fn>).mockImplementationOnce(
      () => new Promise<Response>((resolve) => { resolvePoll = resolve; }));
    await act(async () => { bumpTick(rerender, 't1'); await Promise.resolve(); });
    await waitFor(() => expect(resolvePoll).toBeDefined());
    mockOnce(pageDetail([mk(1, 1000), mk(2, 1000)], { next_after: 99, has_more: true, prev_before: null, has_prev: false }));
    await act(async () => { await result.current.loadPrev(); });
    await waitFor(() => expect(result.current.detail?.items).toHaveLength(14));
    expect(result.current.hasMore).toBe(false);

    // The poll answers unchanged and emits no op; the held-back trim must still
    // drop the bottom edge back under the cap.
    await act(async () => {
      resolvePoll!({ ok: true, status: 200, json: async () => pageDetail(tail().slice(2), { next_after: null }) } as Response);
      await Promise.resolve(); await Promise.resolve();
    });
    await waitFor(() => expect(result.current.hasMore).toBe(true));
    const ids = result.current.detail!.items.map((i: { anchor: { id: number } }) => i.anchor.id);
    expect(ids.slice(0, 2)).toEqual([1, 2]);
    expect(ids.length).toBeLessThan(14);
  });

  it('loadPrev prepends and never disturbs the bottom edge / live-tail gate (Codex P1)', async () => {
    // tail open: window = [it3, it4]; top edge armed (prev_before 3), bottom edge done.
    mockOnce(pageDetail([it3, it4], { next_after: null, has_more: false, prev_before: 3, has_prev: true }));
    const { result } = renderHook(() => useConversation('s', { outlineTurns, openIntent: { kind: 'tail' } }));
    await waitFor(() => expect(result.current.detail?.items).toHaveLength(2));
    expect(result.current.hasMore).toBe(false);

    // The before-page response carries a NON-NULL next_after / has_more:true for
    // the items AFTER it (already loaded). Storing it wholesale would flip the
    // reader to "not at tail" and kill live-tail. loadPrev must update ONLY the
    // top edge.
    mockOnce(pageDetail([it1, it2], { next_after: 99, has_more: true, prev_before: 1, has_prev: true }));
    await act(async () => { await result.current.loadPrev(); });
    await waitFor(() => expect(result.current.detail?.items).toHaveLength(4));

    // ?before=<prev_before of the tail page> = before=3.
    expect(lastUrl()).toContain('before=3');
    // Prepended in order: [it1, it2, it3, it4].
    expect(result.current.detail?.items.map((i: { anchor: { id: number } }) => i.anchor.id)).toEqual([1, 2, 3, 4]);
    // Bottom edge UNTOUCHED despite the before-page's next_after:99 / has_more:true.
    expect(result.current.hasMore).toBe(false);
    // Top edge advanced to the before-page's prev_before.
    expect(result.current.prevBefore).toBe(1);
    expect(result.current.hasPrev).toBe(true);
  });

  it('deduplicates a stale overlapping before page by qualified turn identity', async () => {
    mockOnce(detail([it2, it3], null, {
      page: { next_after: null, has_more: false, prev_before: 2, has_prev: true },
    }));
    const { result } = renderHook(() => useConversation('s'));
    await waitFor(() => expect(result.current.detail?.items).toHaveLength(2));

    // A raced/stale qualified edge can include the cursor-owned turn already in
    // the window. It must replace no history and must never duplicate the turn.
    mockOnce(detail([it1, it2], null, {
      page: { next_after: 2, has_more: true, prev_before: null, has_prev: false },
    }));
    await act(async () => { await result.current.loadPrev(); });

    expect(result.current.detail?.items.map((i) => i.anchor.uuid)).toEqual(['u1', 'u2', 'u3']);
    expect(result.current.virtualFirstItemIndex).toBe(VIRTUAL_INDEX_BASE - 1);
  });

  it('loadPrev stops at the top edge when has_prev is false', async () => {
    mockOnce(pageDetail([it3, it4], { prev_before: 3, has_prev: true }));
    const { result } = renderHook(() => useConversation('s', { outlineTurns, openIntent: { kind: 'tail' } }));
    await waitFor(() => expect(result.current.detail?.items).toHaveLength(2));
    // The before-page reaches the head: has_prev:false, prev_before:null.
    mockOnce(pageDetail([it1, it2], { prev_before: null, has_prev: false }));
    await act(async () => { await result.current.loadPrev(); });
    await waitFor(() => expect(result.current.detail?.items).toHaveLength(4));
    expect(result.current.hasPrev).toBe(false);
    // A further loadPrev is a no-op (no cursor) — no new fetch.
    const before = (globalThis.fetch as ReturnType<typeof vi.fn>).mock.calls.length;
    await act(async () => { await result.current.loadPrev(); });
    expect((globalThis.fetch as ReturnType<typeof vi.fn>).mock.calls.length).toBe(before);
  });

  it('loadToTarget pages HEAD-WARD (before) for an early target from a tail window', async () => {
    // Open at the tail with only the last 2 items loaded ([it3,it4]); the target
    // is u1 (outline index 0 — earliest), above the window → page via ?before=.
    mockOnce(pageDetail([it3, it4], { prev_before: 3, has_prev: true }));
    const { result } = renderHook(() => useConversation('s', { outlineTurns, openIntent: { kind: 'tail' } }));
    await waitFor(() => expect(result.current.detail?.items).toHaveLength(2));

    mockOnce(pageDetail([it1, it2], { prev_before: null, has_prev: false }));
    await act(async () => { await result.current.loadToTarget('u1'); });
    await waitFor(() => expect(result.current.detail?.items).toHaveLength(4));
    // The direction was HEAD-WARD: a ?before= request, never ?after=.
    expect(lastUrl()).toContain('before=3');
    expect(result.current.detail?.items.some((i: { anchor: { uuid: string } }) => i.anchor.uuid === 'u1')).toBe(true);
  });

  it('loadToTarget keeps the mounted window BOUNDED while draining backward to a near-head target (#231 cold-load balloon)', async () => {
    // The #231 regression: a cold deep-link to a near-head turn in a >cap
    // conversation paged the WHOLE transcript into one React commit (the mounted
    // window ballooned toward the full item count) and blocked the main thread.
    // The drain now caps the window IN-PLACE inside each page's `setState`
    // updater, so the committed window never accumulates past the cap. We capture
    // the window length on EVERY commit and assert the PEAK stays bounded — without
    // the in-updater cap every backward prepend collapses into one commit reaching
    // 2500 (this assertion fails); with it, each page's prepend+trim collapse to
    // ≤cap. (JSDOM can't reproduce the browser paint freeze, but it proves this
    // data-model invariant, which is the freeze's root cause.)
    const PAGE = 500;
    const CAP = 1000;
    const N = 2500;
    const mk = (idx: number) => ({
      kind: idx % 2 ? 'assistant' : 'human',
      anchor: { session_id: 's', uuid: `m${idx}`, id: idx + 1 },
      member_uuids: [`m${idx}`], ts: 't', text: `t${idx}`, blocks: [], is_sidechain: false,
    });
    const all = Array.from({ length: N }, (_, i) => mk(i));
    const turns: OutlineTurn[] = all.map((_it, i) => ({
      uuid: `m${i}`, kind: (i % 2 ? 'assistant' : 'human') as OutlineTurn['kind'], member_uuids: [`m${i}`],
      subagent_key: null, parent_uuid: null, is_sidechain: false, ts: null, label: '',
    }));
    const slice = (lo: number, hi: number, edges: Parameters<typeof pageDetail>[1]) =>
      pageDetail(all.slice(lo, hi), edges);

    // Cold tail open = last 500 (idx 2000..2499); top edge armed, bottom done.
    mockOnce(slice(2000, 2500, { next_after: null, has_more: false, prev_before: 2000, has_prev: true }));

    const lengths: number[] = [];
    const { result } = renderHook(() => {
      const r = useConversation('s', { outlineTurns: turns, openIntent: { kind: 'tail' } });
      lengths.push(r.detail?.items.length ?? 0);  // record EVERY committed window size
      return r;
    });
    await waitFor(() => expect(result.current.detail?.items).toHaveLength(PAGE));

    // Four backward pages walk head-ward toward the near-head target m50. The
    // before-page envelopes carry a non-null next_after/has_more (for the already-
    // loaded items after them) which the top-edge prepend must ignore.
    mockOnce(slice(1500, 2000, { prev_before: 1500, has_prev: true, next_after: 9, has_more: true }));
    mockOnce(slice(1000, 1500, { prev_before: 1000, has_prev: true, next_after: 9, has_more: true }));
    mockOnce(slice(500, 1000, { prev_before: 500, has_prev: true, next_after: 9, has_more: true }));
    mockOnce(slice(0, 500, { prev_before: null, has_prev: false, next_after: 9, has_more: true }));

    await act(async () => { await result.current.loadToTarget('m50'); });

    // The near-head target is loaded…
    await waitFor(() =>
      expect(result.current.detail?.items.some((i: { anchor: { uuid: string } }) => i.anchor.uuid === 'm50')).toBe(true),
    );
    // …and the mounted window never ballooned: bounded at ≤ cap+1 page on every
    // committed render (the #231 invariant — peak would be 2500 without the cap).
    expect(Math.max(...lengths)).toBeLessThanOrEqual(CAP + PAGE);
    expect(result.current.detail!.items.length).toBeLessThanOrEqual(CAP + PAGE);
    // The backward drain trimmed the BOTTOM → the bottom cursor was re-armed so
    // the dropped tail is re-fetchable (proof the in-place cap ran).
    expect(result.current.hasMore).toBe(true);
  });

  it('loadToTarget resolves a MEMBER (folded-fragment) uuid to its owning turn (Codex P1)', async () => {
    // u2b is a folded fragment of turn u2 (outline index 1). It is NOT an outline
    // turn's own uuid — only resolvable via member_uuids. Targeting it from the
    // tail must still page head-ward toward turn u2.
    mockOnce(pageDetail([it3, it4], { prev_before: 3, has_prev: true }));
    const { result } = renderHook(() => useConversation('s', { outlineTurns, openIntent: { kind: 'tail' } }));
    await waitFor(() => expect(result.current.detail?.items).toHaveLength(2));

    mockOnce(pageDetail([it1, it2], { prev_before: null, has_prev: false }));
    await act(async () => { await result.current.loadToTarget('u2b'); });
    await waitFor(() => expect(result.current.detail?.items).toHaveLength(4));
    expect(lastUrl()).toContain('before=');
    // The owning turn u2 is now loaded (its member u2b is reachable).
    expect(result.current.detail?.items.some((i: { member_uuids: string[] }) => i.member_uuids.includes('u2b'))).toBe(true);
  });

  // #463 S1 P0 — the navigation outline is NOT a positional index. `adaptQualified
  // Outline` drops every turn that carries a lifecycle `event` row and is not a
  // compaction, which on real Codex data removes every heavy assistant response —
  // and those are exactly the turns segmentation splits. A deep link naming one of
  // their segments resolved to no outline turn, so the drain returned before its
  // first page and the reader sat on the tail window forever. Measured on the
  // profiled 128-segment conversation: 13 of 78 wire turns were dropped, and all
  // 50 segments with ordinal >= 1 belonged to a dropped turn.
  it('loadToTarget pages toward a target whose owning turn the navigation outline dropped', async () => {
    const segItem = {
      kind: 'assistant', anchor: { session_id: 's', uuid: 'x2', id: 2 },
      member_uuids: ['x2'], ts: 't', text: 'segment 2', blocks: [],
      model: 'opus', is_sidechain: false, cost_usd: 1,
    };
    // Document order over EVERY wire turn, dropped ones included: the three
    // segments of the dropped turn sit between u2 and u3.
    const positions = new Map<string, number>([
      ['u1', 0], ['u2', 1], ['x0', 2], ['x1', 3], ['x2', 4], ['u3', 5], ['u4', 6],
    ]);
    mockOnce(pageDetail([it3, it4], { prev_before: 3, has_prev: true }));
    const { result } = renderHook(() => useConversation('s', {
      outlineTurns, outlinePositions: positions, openIntent: { kind: 'tail' },
    }));
    await waitFor(() => expect(result.current.detail?.items).toHaveLength(2));

    mockOnce(pageDetail([segItem], { prev_before: null, has_prev: false }));
    await act(async () => { await result.current.loadToTarget('x2'); });
    await waitFor(() => expect(result.current.detail?.items).toHaveLength(3));
    // The drain ran, and it ran HEAD-WARD: x2 sits above the tail window.
    expect(lastUrl()).toContain('before=3');
    expect(result.current.detail?.items.some((i: { anchor: { uuid: string } }) => i.anchor.uuid === 'x2')).toBe(true);
  });

  // #463 S1 — the case segment granularity exists for, and the one place where a
  // turn-granular index looks identical to a correct one until you put the
  // target and the window edge in the SAME turn. Both `T.s2` and `T.s5` belong
  // to turn `T`, so a turn-granular position gives them the same number, the
  // "strictly above the window" test is false, and the drain pages tail-ward —
  // away from the target — until the bottom cursor exhausts. The positions are
  // built by the real `buildQualifiedOutlinePositions`, so this pins the builder
  // and the direction decision together rather than a hand-written map.
  it('loadToTarget drains head-ward between two segments of ONE turn', async () => {
    const seg = (uuid: string, id: number) => ({
      kind: 'assistant', anchor: { session_id: 's', uuid, id },
      member_uuids: [uuid], ts: 't', text: uuid, blocks: [],
      model: 'opus', is_sidechain: false, cost_usd: 1,
    });
    const positions = buildQualifiedOutlinePositions([
      { item_key: 'u1' },
      { item_key: 'T', segment_item_keys: ['T', 'T.s1', 'T.s2', 'T.s3', 'T.s4', 'T.s5'] },
      { item_key: 'u9' },
    ]);
    // The window holds segment 5 of the turn and nothing else.
    mockOnce(pageDetail([seg('T.s5', 6)], { prev_before: 6, has_prev: true }));
    const { result } = renderHook(() => useConversation('s', {
      outlinePositions: positions, openIntent: { kind: 'tail' },
    }));
    await waitFor(() => expect(result.current.detail?.items).toHaveLength(1));

    mockOnce(pageDetail([seg('T.s2', 3)], { prev_before: null, has_prev: false }));
    await act(async () => { await result.current.loadToTarget('T.s2'); });
    await waitFor(() => expect(result.current.detail?.items).toHaveLength(2));
    expect(lastUrl()).toContain('before=6');
    expect(lastUrl()).not.toContain('after=');
    // The premise, stated after the behaviour so a turn-granular index fails on
    // the DIRECTION rather than short-circuiting here: the two keys carry
    // different positions, which a turn-granular index would collapse to one.
    expect(positions.get('T.s2')).toBe(3);
    expect(positions.get('T.s5')).toBe(6);
  });

  // #463 S1 — the position index is published for EVERY qualified conversation,
  // Claude included, and `loadToTarget` uses it there too. `adaptQualifiedOutline`
  // drops meta turns on Claude exactly as it does on Codex, so a jump into one of
  // them used to resolve to no turn and return without issuing a page. This is a
  // deliberate widening of the fix beyond Codex, so it carries its own test.
  it('loadToTarget drains toward a meta turn the Claude navigation outline dropped', async () => {
    const claudeRef = { source: 'claude' as const, key: 'v1.claudepos' };
    const outline = adaptQualifiedOutline(claudeRef, {
      status: 'ok', conversation_key: claudeRef.key,
      turns: [
        { item_key: 'cl_ask', label: 'Ask', timestamp_utc: null, kinds: { user: 1 } },
        // Dropped from `turns`: a meta turn is never navigation.
        { item_key: 'cl_meta', label: 'system note', timestamp_utc: null, kinds: { meta: 1 } },
        { item_key: 'cl_tail', label: 'Tail', timestamp_utc: null, kinds: { assistant: 1 } },
      ],
      files: [], children: [],
    }, {}, new Set(['cl_ask']));
    expect(outline.turns.map((turn) => turn.uuid)).toEqual(['cl_ask', 'cl_tail']);
    expect(outline.positionByKey?.get('cl_meta')).toBe(1);

    const qualified = (keys: string[], hasBefore: boolean, before: string | null) => ({
      status: 'ok', conversation_key: claudeRef.key,
      items: keys.map((key) => ({
        item_key: key, kind: 'assistant', timestamp_utc: '2026-07-14T12:00:00Z',
        model: 'claude-opus-4-8', blocks: [{ kind: 'text', text: key }],
        cost_usd: null, tokens: null,
      })),
      page: { total: 3, returned: keys.length, before, after: null, has_before: hasBefore, has_after: false },
      children: [], parent: null, total_cost_usd: 0,
    });

    mockOnce(qualified(['cl_tail'], true, 'cl_tail'));
    const { result } = renderHook(() => useConversation(claudeRef, {
      outlineTurns: outline.turns, outlinePositions: outline.positionByKey,
      openIntent: { kind: 'tail' },
    }));
    await waitFor(() => expect(result.current.detail?.items).toHaveLength(1));

    mockOnce(qualified(['cl_meta'], false, null));
    await act(async () => { await result.current.loadToTarget('cl_meta'); });
    await waitFor(() => expect(result.current.detail?.items).toHaveLength(2));
    expect(lastUrl()).toContain('before=cl_tail');
  });

  it('loadToTarget is a no-op when the target is already in the window', async () => {
    mockOnce(pageDetail([it3, it4], { prev_before: 3, has_prev: true }));
    const { result } = renderHook(() => useConversation('s', { outlineTurns, openIntent: { kind: 'tail' } }));
    await waitFor(() => expect(result.current.detail?.items).toHaveLength(2));
    const before = (globalThis.fetch as ReturnType<typeof vi.fn>).mock.calls.length;
    // u3 is already loaded → no paging.
    await act(async () => { await result.current.loadToTarget('u3'); });
    expect((globalThis.fetch as ReturnType<typeof vi.fn>).mock.calls.length).toBe(before);
  });

  it('loadToTarget is a graceful no-op when the uuid resolves to no outline turn', async () => {
    mockOnce(pageDetail([it3, it4], { prev_before: 3, has_prev: true }));
    const { result } = renderHook(() => useConversation('s', { outlineTurns, openIntent: { kind: 'tail' } }));
    await waitFor(() => expect(result.current.detail?.items).toHaveLength(2));
    const before = (globalThis.fetch as ReturnType<typeof vi.fn>).mock.calls.length;
    await act(async () => { await result.current.loadToTarget('not-in-outline'); });
    expect((globalThis.fetch as ReturnType<typeof vi.fn>).mock.calls.length).toBe(before);
  });

  it('loadToTarget pages FORWARD (after) for a late target below the window', async () => {
    // Open at the HEAD (anchor intent on u1) with a forward cursor; the target u4
    // is below the window → page via ?after=.
    mockOnce(pageDetail([it1, it2], { next_after: 2, has_more: true, prev_before: null, has_prev: false }));
    const { result } = renderHook(() => useConversation('s', { outlineTurns, openIntent: { kind: 'anchor', uuid: 'u1' } }));
    await waitFor(() => expect(result.current.detail?.items).toHaveLength(2));

    mockOnce(pageDetail([it3, it4], { next_after: null, has_more: false, prev_before: null, has_prev: false }));
    await act(async () => { await result.current.loadToTarget('u4'); });
    await waitFor(() => expect(result.current.detail?.items).toHaveLength(4));
    expect(lastUrl()).toContain('after=2');
    expect(lastUrl()).not.toContain('before=');
  });

  it('jump-to-latest issues ?tail=1 (a reset, not a forward drain)', async () => {
    // Open at the head, partially paged (bottom edge has more).
    mockOnce(pageDetail([it1, it2], { next_after: 2, has_more: true, prev_before: null, has_prev: false }));
    const { result } = renderHook(() => useConversation('s', { outlineTurns, openIntent: { kind: 'anchor', uuid: 'u1' } }));
    await waitFor(() => expect(result.current.detail?.items).toHaveLength(2));

    // jumpToLatest replaces the window with the tail page in ONE request.
    mockOnce(pageDetail([it3, it4], { next_after: null, has_more: false, prev_before: 3, has_prev: true }));
    await act(async () => { await result.current.jumpToLatest(); });
    await waitFor(() => expect(result.current.detail?.items.map((i: { anchor: { id: number } }) => i.anchor.id)).toEqual([3, 4]));
    // It was a ?tail=1 reset — NOT an ?after= forward drain.
    expect(lastUrl()).toContain('tail=1');
    expect(lastUrl()).not.toContain('after=');
    // Landed at the bottom with live-tail eligible.
    expect(result.current.hasMore).toBe(false);
  });

  it('refuses a Latest jump when the tail read is degraded', async () => {
    mockOnce(pageDetail([it1], { next_after: null, has_more: false, prev_before: null, has_prev: false }));
    const { result } = renderHook(() => useConversation('s'));
    await waitFor(() => expect(result.current.detail?.items).toHaveLength(1));
    mockOnce({ status: 'degraded', degraded_reason: 'schema_behind' });
    let jumped = true;
    await act(async () => { jumped = await result.current.jumpToLatest(); });
    expect(jumped).toBe(false);
    expect(result.current.degraded).toMatchObject({ reason: 'schema_behind' });
  });

  it('preserves the overlap-race disambiguation across edges (a loadToTarget mid-load awaits the in-flight load)', async () => {
    // Port of the loadToEnd overlap-race test to the unified pager. A forward
    // loadMore is in flight (loadingMoreRef set) when loadToTarget(lateUuid)
    // fires; loadToTarget must await the in-flight settle, not mistake the early
    // `false` for end-of-conversation.
    mockOnce(pageDetail([it1], { next_after: 1, has_more: true, prev_before: null, has_prev: false }));
    const { result } = renderHook(() => useConversation('s', { outlineTurns, openIntent: { kind: 'anchor', uuid: 'u1' } }));
    await waitFor(() => expect(result.current.detail?.items).toHaveLength(1));

    // Arm a controllable page for the OVERLAPPING loadMore (resolves on command).
    let resolveInflight!: () => void;
    (globalThis.fetch as ReturnType<typeof vi.fn>).mockImplementationOnce(
      () => new Promise((res) => { resolveInflight = () => res({ ok: true, status: 200, json: async () => pageDetail([it2], { next_after: 2, has_more: true }) } as Response); }),
    );
    // Queue the pages loadToTarget will drain after the overlap (it3 then it4 exhausts).
    mockOnce(pageDetail([it3], { next_after: 3, has_more: true }));
    mockOnce(pageDetail([it4], { next_after: null, has_more: false }));

    await act(async () => {
      const inflight = result.current.loadMore();          // loadingMoreRef set, not awaited
      const toTarget = result.current.loadToTarget('u4');  // fires mid-load (the race)
      resolveInflight();
      await inflight;
      await toTarget;
    });

    // loadToTarget drained every forward page (2,3,4 appended to 1) despite the
    // overlap — it did NOT conclude "exhausted" at page 1.
    expect(result.current.detail?.items.map((i: { anchor: { id: number } }) => i.anchor.id)).toEqual([1, 2, 3, 4]);
    expect(result.current.hasMore).toBe(false);
  });
});

describe('useConversation — windowed DOM cap (#228 S3 B3)', () => {
  // The cap is WINDOW_CAP_ITEMS = 2 * PAGE = 1000 items. Build oversize windows to
  // drive the trim. Each item's anchor.id == its uuid index, so the reset cursor
  // assertions read the new edge item's id directly.
  function bigItems(start: number, count: number, over: (i: number) => Record<string, unknown> = () => ({})) {
    const out: unknown[] = [];
    for (let i = start; i < start + count; i++) {
      out.push({
        kind: 'human', anchor: { session_id: 's', uuid: `u${i}`, id: i },
        member_uuids: [`u${i}`], ts: 't', text: `t${i}`, blocks: [], is_sidechain: false,
        ...over(i),
      });
    }
    return out;
  }
  function pageDetail(items: unknown[], edges: { next_after?: number | null; has_more?: boolean; prev_before?: number | null; has_prev?: boolean }) {
    return {
      session_id: 's', project_label: 'p', git_branch: null,
      started_utc: '2026-01-01T00:00:00Z', last_activity_utc: '2026-01-01T02:00:00Z',
      cost_usd: 3, models: ['opus'], items,
      page: {
        next_after: edges.next_after ?? null, has_more: edges.has_more ?? (edges.next_after != null),
        prev_before: edges.prev_before ?? null, has_prev: edges.has_prev ?? false,
      },
    };
  }
  const ids = (result: { current: { detail: { items: { anchor: { id: number } }[] } | null } }) =>
    (result.current.detail?.items ?? []).map((i) => i.anchor.id);

  it('an over-cap PREPEND trims the far BOTTOM and flips hasMore (bottom cursor re-armed)', async () => {
    // Tail window: ids 600..1199 (600 items), at the bottom (next_after null), top
    // armed (prev_before 599).
    mockOnce(pageDetail(bigItems(600, 600), { next_after: null, has_more: false, prev_before: 599, has_prev: true }));
    const { result } = renderHook(() => useConversation('s', { openIntent: { kind: 'tail' } }));
    await waitFor(() => expect(result.current.detail?.items).toHaveLength(600));
    expect(result.current.hasMore).toBe(false);

    // Reverse page: ids 0..599 (600 items) prepended → 1200-item window → over the
    // 1000 cap → drop the far bottom 200 → keep ids 0..999.
    mockOnce(pageDetail(bigItems(0, 600), { prev_before: null, has_prev: false }));
    await act(async () => {
      await result.current.loadPrev();
      // let the decoupled trim (passive effect keyed on lastOp.rev) run + commit
      for (let i = 0; i < 6; i++) await Promise.resolve();
    });
    await waitFor(() => expect(result.current.detail?.items).toHaveLength(1000));

    const got = ids(result);
    expect(got[0]).toBe(0);           // top (just-prepended) preserved
    expect(got[got.length - 1]).toBe(999);  // far bottom dropped back to the cap
    // The bottom edge re-armed so scroll-down re-fetches the dropped tail.
    expect(result.current.hasMore).toBe(true);
    // The trim WindowOp carries the drop counts.
    expect(result.current.lastOp?.droppedBottom).toBe(200);
    expect(result.current.lastOp?.droppedTop).toBe(0);
  });

  it('an over-cap APPEND trims the far TOP and flips hasPrev (top cursor re-armed)', async () => {
    // Head window: ids 0..599 (600 items), forward armed (next_after 599), top
    // exhausted (has_prev false) — a legacy head open.
    mockOnce(pageDetail(bigItems(0, 600), { next_after: 599, has_more: true, prev_before: null, has_prev: false }));
    const { result } = renderHook(() => useConversation('s'));
    await waitFor(() => expect(result.current.detail?.items).toHaveLength(600));
    expect(result.current.hasPrev).toBe(false);

    // Forward page: ids 600..1199 (600 items) appended → 1200 → drop the far top
    // 200 → keep ids 200..1199.
    mockOnce(pageDetail(bigItems(600, 600), { next_after: null, has_more: false }));
    await act(async () => {
      await result.current.loadMore();
      for (let i = 0; i < 6; i++) await Promise.resolve();
    });
    await waitFor(() => expect(result.current.detail?.items).toHaveLength(1000));

    const got = ids(result);
    expect(got[0]).toBe(200);          // far top dropped back to the cap
    expect(got[got.length - 1]).toBe(1199);  // bottom (just-appended) preserved
    // The top edge re-armed so scroll-up re-fetches the dropped head.
    expect(result.current.hasPrev).toBe(true);
    expect(result.current.lastOp?.droppedTop).toBe(200);
    expect(result.current.lastOp?.droppedBottom).toBe(0);
  });

  it('a PROTECTED uuid is never dropped — the trim stops short (trims less that round)', async () => {
    // Same prepend-over-cap setup, but protect a uuid that the unguarded trim
    // WOULD drop (id 1100, deep in the far-bottom drop zone). The trim must keep
    // through it → keep ids 0..1100 (1101 items, only 99 dropped).
    const protectedSet = new Set(['u1100']);
    mockOnce(pageDetail(bigItems(600, 600), { next_after: null, has_more: false, prev_before: 599, has_prev: true }));
    const { result } = renderHook(() => useConversation('s', { openIntent: { kind: 'tail' }, protectedUuids: protectedSet }));
    await waitFor(() => expect(result.current.detail?.items).toHaveLength(600));

    mockOnce(pageDetail(bigItems(0, 600), { prev_before: null, has_prev: false }));
    await act(async () => {
      await result.current.loadPrev();
      for (let i = 0; i < 6; i++) await Promise.resolve();
    });
    await waitFor(() => expect(result.current.detail?.items).toHaveLength(1101));

    const got = ids(result);
    expect(got).toContain(1100);                 // the protected uuid survived
    expect(got[got.length - 1]).toBe(1100);      // trim stopped exactly at it
    expect(result.current.lastOp?.droppedBottom).toBe(99);
  });

  it('does NOT trim while a fetch is in flight (the trim waits for the window to settle)', async () => {
    // Open over-cap directly (1200 items in ONE page would already exceed the cap,
    // but the trim only fires on append/prepend, not reset — so seed a 600 tail).
    mockOnce(pageDetail(bigItems(600, 600), { next_after: null, has_more: false, prev_before: 599, has_prev: true }));
    const { result } = renderHook(() => useConversation('s', { openIntent: { kind: 'tail' } }));
    await waitFor(() => expect(result.current.detail?.items).toHaveLength(600));

    // Arm a SLOW reverse page (resolves on command) and, while it's in flight, a
    // forward page so loadingPrevRef is set when an op would fire. We assert that
    // mid-flight the window is NOT trimmed (it grows to 1200 only after settle,
    // then trims). The guard is the in-flight ref, proven by no early trim op.
    let resolvePrev!: () => void;
    (globalThis.fetch as ReturnType<typeof vi.fn>).mockImplementationOnce(
      () => new Promise((res) => { resolvePrev = () => res({ ok: true, status: 200, json: async () => pageDetail(bigItems(0, 600), { prev_before: null, has_prev: false }) } as Response); }),
    );
    await act(async () => {
      const p = result.current.loadPrev();
      // While in flight: no commit yet, window still 600, no trim op fired.
      expect(result.current.detail?.items).toHaveLength(600);
      resolvePrev();
      await p;
      for (let i = 0; i < 6; i++) await Promise.resolve();
    });
    // After settle the trim runs once (1200 → 1000).
    await waitFor(() => expect(result.current.detail?.items).toHaveLength(1000));
    expect(result.current.lastOp?.droppedBottom).toBe(200);
  });

  it('stays a no-op below the cap (a normal small window is never trimmed)', async () => {
    mockOnce(pageDetail(bigItems(0, 2), { next_after: 1, has_more: true, prev_before: null, has_prev: false }));
    const { result } = renderHook(() => useConversation('s'));
    await waitFor(() => expect(result.current.detail?.items).toHaveLength(2));
    mockOnce(pageDetail(bigItems(2, 2), { next_after: null, has_more: false }));
    await act(async () => {
      await result.current.loadMore();
      for (let i = 0; i < 6; i++) await Promise.resolve();
    });
    await waitFor(() => expect(result.current.detail?.items).toHaveLength(4));
    // No drop — the op is the plain append, not a trim.
    expect(result.current.lastOp?.op).toBe('append');
    expect(result.current.lastOp?.droppedTop).toBe(0);
    expect(result.current.lastOp?.droppedBottom).toBe(0);
    expect(result.current.hasPrev).toBe(false);
  });
});

describe('useConversation — virtualFirstItemIndex (#232)', () => {
  // The hook owns the Virtuoso `firstItemIndex` in combined window state so the
  // reader can pin the viewport across head mutations. data[0] keeps a stable
  // virtual index: a prepend DROPS the index by the count prepended; a head-trim
  // RAISES it by the count trimmed; appends / tail-trims leave it fixed.
  function bigItems(start: number, count: number) {
    const out: unknown[] = [];
    for (let i = start; i < start + count; i++) {
      out.push({
        kind: 'human', anchor: { session_id: 's', uuid: `u${i}`, id: i },
        member_uuids: [`u${i}`], ts: 't', text: `t${i}`, blocks: [], is_sidechain: false,
      });
    }
    return out;
  }
  function pageDetail(items: unknown[], edges: { next_after?: number | null; has_more?: boolean; prev_before?: number | null; has_prev?: boolean }) {
    return {
      session_id: 's', project_label: 'p', git_branch: null,
      started_utc: '2026-01-01T00:00:00Z', last_activity_utc: '2026-01-01T02:00:00Z',
      cost_usd: 3, models: ['opus'], items,
      page: {
        next_after: edges.next_after ?? null, has_more: edges.has_more ?? (edges.next_after != null),
        prev_before: edges.prev_before ?? null, has_prev: edges.has_prev ?? false,
      },
    };
  }

  it('starts at VIRTUAL_INDEX_BASE on a fresh open', async () => {
    mockOnce(pageDetail(bigItems(0, 3), { next_after: null, has_more: false, prev_before: null, has_prev: false }));
    const { result } = renderHook(() => useConversation('s', { openIntent: { kind: 'tail' } }));
    await waitFor(() => expect(result.current.detail?.items).toHaveLength(3));
    expect(result.current.virtualFirstItemIndex).toBe(VIRTUAL_INDEX_BASE);
  });

  it('decrements virtualFirstItemIndex by the prepended count on loadPrev (#232)', async () => {
    // tail open: window = [u3, u4]; top edge armed (prev_before 3).
    mockOnce(pageDetail(bigItems(3, 2), { next_after: null, has_more: false, prev_before: 3, has_prev: true }));
    const { result } = renderHook(() => useConversation('s', { openIntent: { kind: 'tail' } }));
    await waitFor(() => expect(result.current.detail?.items).toHaveLength(2));
    const before = result.current.virtualFirstItemIndex;
    expect(before).toBe(VIRTUAL_INDEX_BASE);

    // Reverse page prepends N=2 items (u1, u2) at the head.
    const N = 2;
    mockOnce(pageDetail(bigItems(1, N), { prev_before: null, has_prev: false }));
    await act(async () => { await result.current.loadPrev(); });
    await waitFor(() => expect(result.current.detail?.items).toHaveLength(4));
    // data[0] moved earlier by N → firstItemIndex drops by N to keep it stable.
    expect(result.current.virtualFirstItemIndex).toBe(before - N);
  });

  it('raises virtualFirstItemIndex by droppedTop when an over-cap append trims the head (#232)', async () => {
    // Head window: ids 0..599 (600 items), forward armed — a legacy head open.
    mockOnce(pageDetail(bigItems(0, 600), { next_after: 599, has_more: true, prev_before: null, has_prev: false }));
    const { result } = renderHook(() => useConversation('s'));
    await waitFor(() => expect(result.current.detail?.items).toHaveLength(600));
    expect(result.current.virtualFirstItemIndex).toBe(VIRTUAL_INDEX_BASE);

    // Append 600 → 1200 → over the 1000 cap → head trimmed by 200 (capWindow/trim
    // effect). The append itself leaves the head fixed; only the head-trim moves
    // firstItemIndex, by +droppedTop.
    mockOnce(pageDetail(bigItems(600, 600), { next_after: null, has_more: false }));
    await act(async () => {
      await result.current.loadMore();
      for (let i = 0; i < 6; i++) await Promise.resolve();
    });
    await waitFor(() => expect(result.current.detail?.items).toHaveLength(1000));
    expect(result.current.lastOp?.droppedTop).toBe(200);
    expect(result.current.virtualFirstItemIndex).toBe(VIRTUAL_INDEX_BASE + 200);
  });
});

// #303 — the non-live body tail-poll must gate on the change signal
// (data_version), not the 5s generated_at heartbeat: a finished/static
// conversation open in the reader (live-tail off) tail-polls once and is not
// re-GET every tick. (Human-turn-only / title-only growth that bumps no
// signature leg is a DOCUMENTED residual — deliberately not asserted here.)
describe('useConversation — #303 body-poll data_version gate', () => {
  it('with data_version present, a generated_at-only tick does NOT tail-poll', async () => {
    mockDataVersion = 'v1';
    // Fully paged (next_after null) → hasMore false → the fallback poll is armed.
    mockOnce(detail([it1, it2], null));
    const { result, rerender } = renderHook(() => useConversation('s'));
    await waitFor(() => expect(result.current.detail?.items).toHaveLength(2));
    const callsAfterLoad = (globalThis.fetch as ReturnType<typeof vi.fn>).mock.calls.length;
    // generated_at advances twice, data_version stays flat → no tail-poll GET.
    await act(async () => { bumpTick(rerender, 't1'); await Promise.resolve(); });
    await act(async () => { bumpTick(rerender, 't2'); await Promise.resolve(); });
    expect((globalThis.fetch as ReturnType<typeof vi.fn>).mock.calls.length).toBe(callsAfterLoad);
  });

  it('a data_version change tail-polls and appends the new turn (generated_at unchanged)', async () => {
    mockDataVersion = 'v1';
    mockOnce(detail([it1, it2], null));
    const { result, rerender } = renderHook(() => useConversation('s'));
    await waitFor(() => expect(result.current.detail?.items).toHaveLength(2));
    // The tail poll (cursor null — 2 ≤ TAIL_WINDOW) re-returns the window plus it3.
    mockOnce(detail([it1, it2, it3], null));
    // generated_at is left at 't0'; only the change signal advances → tail-poll.
    await act(async () => { mockDataVersion = 'v2'; rerender(); await Promise.resolve(); });
    await waitFor(() => expect(result.current.detail?.items).toHaveLength(3));
  });
});

// #1154 — a viewer opened before its transcript exists. The initial GET answers
// 404 (or normalization_pending); the hook must keep retrying that load on every
// live-tail signal and every accepted dashboard envelope until it succeeds, under
// an open generation that also owns pollTail, and then stay current.
describe('useConversation — absent open recovery (#1154)', () => {
  type Responder = () => Promise<Response>;
  const fetchMock = () => globalThis.fetch as ReturnType<typeof vi.fn>;
  function respond(body: unknown, status = 200): Promise<Response> {
    return Promise.resolve({ ok: status < 400, status, json: async () => body } as Response);
  }
  function held() {
    let release!: (body: unknown, status?: number) => void;
    const promise = new Promise<Response>((resolve) => {
      release = (body, status = 200) => resolve({ ok: status < 400, status, json: async () => body } as Response);
    });
    return { promise, release, responder: (() => promise) as Responder };
  }
  // Sequential responders: the Nth request gets the Nth responder; requests past
  // the queue fail loudly so an unexpected extra request is visible.
  function queue(...responders: Responder[]) {
    fetchMock().mockImplementation(() => {
      const next = responders.shift();
      return next ? next() : Promise.reject(new Error('unexpected request'));
    });
  }
  const r404: Responder = () => respond({}, 404);
  const ok = (body: unknown): Responder => () => respond(body);
  function urls(): string[] { return fetchMock().mock.calls.map((c) => String(c[0])); }
  function rows(r: { current: { detail: { items: { anchor: { id: number | string } }[] } | null } }) {
    return r.current.detail?.items.map((i) => i.anchor.id);
  }
  // Qualified items carry a hashed numeric anchor id; their identity is the uuid.
  function keys(r: { current: { detail: { items: { anchor: { uuid: string } }[] } | null } }) {
    return r.current.detail?.items.map((i) => i.anchor.uuid);
  }
  async function flush() { for (let i = 0; i < 8; i++) await Promise.resolve(); }
  function tailPage(items: unknown[], hasPrev: boolean) {
    return detail(items, null, { page: { next_after: null, has_more: false, prev_before: hasPrev ? 1 : null, has_prev: hasPrev } });
  }
  // Deliver an accepted envelope whose generated_at and data_version repeat.
  function acceptEnvelope(rerender: () => void) { mockEnvEpoch += 1; rerender(); }
  const qItem = (key: string, text: string) => ({
    item_key: key, kind: 'human', timestamp_utc: '2026-12-03T00:00:00Z', model: null,
    blocks: [{ kind: 'text', text }], cost_usd: null, tokens: null,
  });
  function qDetail(keys: string[]) {
    return {
      status: 'ok', conversation_key: 'v1.q', title: 'q',
      items: keys.map((k) => qItem(k, `text ${k}`)),
      page: { total: keys.length, returned: keys.length, before: null, after: null, has_before: false, has_after: false },
      children: [], parent: null, total_cost_usd: 0,
    };
  }

  // Detects: an early-opened viewer stays on "Conversation not found." forever,
  // or a late first load ignores the open intent's landing rule.
  it.each([
    ['no intent (legacy head)', undefined, false, 'limit=500', null],
    ['tail, single page', { kind: 'tail' as const }, false, 'tail=1', 'top'],
    ['tail, multi page', { kind: 'tail' as const }, true, 'tail=1', 'bottom'],
    ['anchor', { kind: 'anchor' as const, uuid: 'u1' }, true, 'tail=1', null],
    ['restore', { kind: 'restore' as const, uuid: 'u1' }, true, 'tail=1', null],
  ])('recovers an absent conversation on growthNonce: %s', async (_label, openIntent, hasPrev, urlPart, intent) => {
    queue(r404, ok(tailPage([it1, it2], hasPrev)));
    const seen: { loading: boolean; error: string | null }[] = [];
    const { result, rerender } = renderHook(({ nonce }) => {
      const r = useConversation('s', { growthNonce: nonce, live: true, openIntent });
      seen.push({ loading: r.loading, error: r.error });
      return r;
    }, { initialProps: { nonce: 0 } });
    await waitFor(() => expect(result.current.error).toBe('Conversation not found.'));
    const absentAt = seen.length - 1;
    await act(async () => { rerender({ nonce: 1 }); await flush(); });
    await waitFor(() => expect(rows(result)).toEqual([1, 2]));
    expect(result.current.error).toBeNull();
    expect(seen.slice(absentAt).every((s) => !s.loading)).toBe(true);
    expect(urls()).toHaveLength(2);
    expect(urls()[1]).toContain(urlPart);
    if (openIntent == null) expect(urls()[1]).not.toContain('tail=1');
    expect(result.current.openScrollIntent).toBe(intent);
  });

  // Detects: a retry keyed on generated_at / data_version, which a pinned
  // CCTALLY_AS_OF or a republished snapshot repeats, so it never fires.
  it('retries on a repeated accepted envelope while live', async () => {
    queue(r404, r404, ok(detail([it1], null)));
    const { result, rerender } = renderHook(() => useConversation('s', { growthNonce: 0, live: true }));
    await waitFor(() => expect(result.current.error).toBe('Conversation not found.'));
    await act(async () => { acceptEnvelope(rerender); await flush(); });
    await waitFor(() => expect(urls()).toHaveLength(2));
    expect(result.current.detail).toBeNull();
    await act(async () => { acceptEnvelope(rerender); await flush(); });
    await waitFor(() => expect(rows(result)).toEqual([1]));
    expect(urls()).toHaveLength(3);
  });

  // Detects: normalization_pending is treated as a terminal failure.
  it('recovers from normalization pending', async () => {
    queue(ok({ status: 'normalization_pending', conversation_key: 'v1.q' }), ok(qDetail(['q1'])));
    const ref = { source: 'claude' as const, key: 'v1.q' };
    const { result, rerender } = renderHook(({ nonce }) => useConversation(ref, { growthNonce: nonce }),
      { initialProps: { nonce: 0 } });
    await waitFor(() => expect(result.current.error).toBe('Conversation indexing is still finishing.'));
    await act(async () => { rerender({ nonce: 1 }); await flush(); });
    await waitFor(() => expect(keys(result)).toEqual(['q1']));
    expect(result.current.error).toBeNull();
  });

  // Detects: a reader opened while the first index is being made keeps that
  // notice for ever, also after the conversation is there or known to be absent.
  it.each([
    ['the conversation arrives', ok(detail([it1], null)), [1], null],
    ['the conversation does not exist', r404, undefined, 'Conversation not found.'],
  ])('retries an open that met no index yet: %s', async (_label, answer, items, error) => {
    queue(ok({ status: 'degraded', degraded_reason: 'unavailable', indexing: 0, items: [] }), answer);
    const { result, rerender } = renderHook(() => useConversation('s', { growthNonce: 0, live: true }));
    await waitFor(() => expect(result.current.degraded?.reason).toBe('indexing'));
    await act(async () => { acceptEnvelope(rerender); await flush(); });
    await waitFor(() => expect(result.current.degraded).toBeNull());
    expect(rows(result)).toEqual(items);
    expect(result.current.error).toBe(error);
  });

  // Detects: a still-absent retry resetting the shell (a loading flash, or the
  // absent text disappearing) on every signal.
  it('keeps the absent shell across a still-absent retry', async () => {
    queue(r404, r404, ok(detail([it1], null)));
    const seen: { loading: boolean; error: string | null }[] = [];
    const { result, rerender } = renderHook(({ nonce }) => {
      const r = useConversation('s', { growthNonce: nonce });
      seen.push({ loading: r.loading, error: r.error });
      return r;
    }, { initialProps: { nonce: 0 } });
    await waitFor(() => expect(result.current.error).toBe('Conversation not found.'));
    const absentAt = seen.length - 1;
    await act(async () => { rerender({ nonce: 1 }); await flush(); });
    await waitFor(() => expect(urls()).toHaveLength(2));
    expect(result.current.error).toBe('Conversation not found.');
    await act(async () => { rerender({ nonce: 2 }); await flush(); });
    await waitFor(() => expect(rows(result)).toEqual([1]));
    const beforeSuccess = seen.slice(absentAt).filter((s) => s.error != null);
    expect(beforeSuccess.every((s) => s.error === 'Conversation not found.' && !s.loading)).toBe(true);
    expect(seen.slice(absentAt).every((s) => !s.loading)).toBe(true);
  });

  // Detects: the only signal arriving before the first 404 settles is lost, so
  // the viewer waits for a later message that may never come.
  it('replays once when the sole signal arrives during the held first GET', async () => {
    const first = held();
    queue(first.responder, ok(detail([it1], null)));
    const { result, rerender } = renderHook(({ nonce }) => useConversation('s', { growthNonce: nonce }),
      { initialProps: { nonce: 0 } });
    await act(async () => { rerender({ nonce: 1 }); await flush(); });
    expect(urls()).toHaveLength(1);
    await act(async () => { first.release({}, 404); await flush(); });
    await waitFor(() => expect(rows(result)).toEqual([1]));
    await act(async () => { await flush(); });
    expect(urls()).toHaveLength(2);
  });

  // Detects: signals that arrive while a successful retry is in flight being
  // dropped, so a message committed after the retry's read never appears.
  it('catches up once after a held successful retry missing the last append', async () => {
    const retry = held();
    queue(r404, retry.responder, ok(tailPage([it1, it2, it3], false)));
    const { result, rerender } = renderHook(({ nonce }) => useConversation('s', { growthNonce: nonce, openIntent: { kind: 'tail' } }),
      { initialProps: { nonce: 0 } });
    await waitFor(() => expect(result.current.error).toBe('Conversation not found.'));
    await act(async () => { rerender({ nonce: 1 }); await flush(); });
    await act(async () => { rerender({ nonce: 2 }); await flush(); });
    await act(async () => { rerender({ nonce: 3 }); await flush(); });
    expect(urls()).toHaveLength(2);
    await act(async () => { retry.release(tailPage([it1, it2], false)); await flush(); });
    await waitFor(() => expect(rows(result)).toEqual([1, 2, 3]));
    await act(async () => { await flush(); });
    expect(urls()).toHaveLength(3);
    expect(urls()[2]).not.toContain('tail=1');
  });

  // Detects: an obsolete initial response for the same ref (A→B→A) replacing
  // the newer open's window.
  it('drops a stale initial response after A→B→A', async () => {
    const oldA = held();
    const itB = { ...it1, anchor: { session_id: 'b', uuid: 'b1', id: 91 }, member_uuids: ['b1'] };
    queue(oldA.responder, ok(detail([itB], null)), ok(detail([it1, it2], null)));
    const { result, rerender } = renderHook(({ sid }) => useConversation(sid), { initialProps: { sid: 'a' } });
    await act(async () => { rerender({ sid: 'b' }); await flush(); });
    await waitFor(() => expect(rows(result)).toEqual([91]));
    await act(async () => { rerender({ sid: 'a' }); await flush(); });
    await waitFor(() => expect(rows(result)).toEqual([1, 2]));
    await act(async () => { oldA.release(detail([it3], null)); await flush(); });
    expect(rows(result)).toEqual([1, 2]);
  });

  // Detects: a recovered viewer's held poll from an older open of the same ref
  // overwriting the newer window, or swallowing the newer open's only signal.
  it('a recovered poll released after A→B→A neither overwrites nor swallows the newer open', async () => {
    const oldPoll = held();
    const itB = { ...it1, anchor: { session_id: 'b', uuid: 'b1', id: 91 }, member_uuids: ['b1'] };
    const itX = { ...it2, anchor: { session_id: 's', uuid: 'ux', id: 77 }, member_uuids: ['ux'] };
    queue(
      r404,                                    // A, first open: absent
      ok(detail([it1], null)),                 // A recovers
      oldPoll.responder,                       // A's poll, held across the switches
      ok(detail([itB], null)),                 // B
      ok(detail([it1, it2], null)),            // A reopened: a newer window
      ok(detail([it1, it2, it3], null)),       // the newer open's poll: the final append
    );
    const { result, rerender } = renderHook(({ sid, nonce }) => useConversation(sid, { growthNonce: nonce, live: true }),
      { initialProps: { sid: 's', nonce: 0 } });
    await waitFor(() => expect(result.current.error).toBe('Conversation not found.'));
    await act(async () => { rerender({ sid: 's', nonce: 1 }); await flush(); });
    await waitFor(() => expect(rows(result)).toEqual([1]));
    await act(async () => { rerender({ sid: 's', nonce: 2 }); await flush(); });
    expect(urls()).toHaveLength(3);
    await act(async () => { rerender({ sid: 'b', nonce: 2 }); await flush(); });
    await waitFor(() => expect(rows(result)).toEqual([91]));
    await act(async () => { rerender({ sid: 's', nonce: 2 }); await flush(); });
    await waitFor(() => expect(rows(result)).toEqual([1, 2]));
    // The final append's signal arrives while the old poll is still held.
    await act(async () => { rerender({ sid: 's', nonce: 3 }); await flush(); });
    await waitFor(() => expect(rows(result)).toEqual([1, 2, 3]));
    await act(async () => { oldPoll.release(detail([it1, itX], null)); await flush(); });
    expect(rows(result)).toEqual([1, 2, 3]);
  });

  // Detects: an account-scoped live viewer never reading a message whose `tail`
  // its stream suppressed (another writer committed it first).
  it('reconciles an account-scoped live ref on a repeated envelope', async () => {
    const scoped = { source: 'claude' as const, key: 'v1.q', account_key: 'acct-1' };
    queue(ok(qDetail(['q1'])), ok(qDetail(['q1', 'q2'])), ok(qDetail(['q1', 'q2'])));
    const onReconciledGrowth = vi.fn();
    const { result, rerender } = renderHook(() => useConversation(scoped, { growthNonce: 0, live: true, onReconciledGrowth }));
    await waitFor(() => expect(keys(result)).toEqual(['q1']));
    expect(urls()).toHaveLength(1);
    await act(async () => { acceptEnvelope(rerender); await flush(); });
    await waitFor(() => expect(keys(result)).toEqual(['q1', 'q2']));
    expect(urls()).toHaveLength(2);
    expect(urls()[1]).toContain('account=acct-1');
    expect(onReconciledGrowth).toHaveBeenCalledTimes(1);
    // An unchanged reconciliation read merges nothing and reports no growth.
    await act(async () => { acceptEnvelope(rerender); await flush(); });
    await waitFor(() => expect(urls()).toHaveLength(3));
    expect(onReconciledGrowth).toHaveBeenCalledTimes(1);
  });

  // Detects: the reconciliation read leaking onto unscoped live viewers, whose
  // streams already emit on every clean ingest.
  it('does not reconcile an unscoped live ref on an envelope', async () => {
    queue(ok(qDetail(['q1'])));
    const bare = { source: 'claude' as const, key: 'v1.q' };
    const { result, rerender } = renderHook(() => useConversation(bare, { growthNonce: 0, live: true }));
    await waitFor(() => expect(keys(result)).toEqual(['q1']));
    await act(async () => { acceptEnvelope(rerender); await flush(); });
    expect(urls()).toHaveLength(1);
  });

  // Detects: a poll-set degraded notice hiding rows a later healthy poll merged.
  it('clears a poll-set degraded notice on a healthy poll', async () => {
    queue(
      ok(detail([it1], null)),
      ok({ status: 'degraded', degraded_reason: 'maintenance', items: [] }),
      ok(detail([it1, it2], null)),
    );
    const { result, rerender } = renderHook(({ nonce }) => useConversation('s', { growthNonce: nonce, live: true }),
      { initialProps: { nonce: 0 } });
    await waitFor(() => expect(rows(result)).toEqual([1]));
    await act(async () => { rerender({ nonce: 1 }); await flush(); });
    await waitFor(() => expect(result.current.degraded?.reason).toBe('maintenance'));
    await act(async () => { rerender({ nonce: 2 }); await flush(); });
    await waitFor(() => expect(rows(result)).toEqual([1, 2]));
    expect(result.current.degraded).toBeNull();
  });

  // Detects: a paging-set degraded notice (with its Retry) silently dropped by
  // an unrelated healthy live-tail poll.
  it('keeps a paging-set degraded notice across a healthy poll', async () => {
    queue(
      ok(tailPage([it2], true)),
      ok({ status: 'degraded', degraded_reason: 'maintenance', items: [] }),
      ok(detail([it2, it3], null)),
    );
    const { result, rerender } = renderHook(({ nonce }) => useConversation('s', { growthNonce: nonce, live: true, openIntent: { kind: 'tail' } }),
      { initialProps: { nonce: 0 } });
    await waitFor(() => expect(rows(result)).toEqual([2]));
    await act(async () => { await result.current.loadPrev(); });
    expect(result.current.degraded?.reason).toBe('maintenance');
    await act(async () => { rerender({ nonce: 1 }); await flush(); });
    await waitFor(() => expect(rows(result)).toEqual([2, 3]));
    expect(result.current.degraded?.reason).toBe('maintenance');
  });

  // Detects: one transient server error during the absent phase ending
  // recovery, so the viewer stays on an error while messages arrive.
  it('keeps retrying after a transient failure once absence was observed', async () => {
    queue(r404, () => respond({}, 500), ok(detail([it1], null)));
    const { result, rerender } = renderHook(({ nonce }) => useConversation('s', { growthNonce: nonce }),
      { initialProps: { nonce: 0 } });
    await waitFor(() => expect(result.current.error).toBe('Conversation not found.'));
    await act(async () => { rerender({ nonce: 1 }); await flush(); });
    await waitFor(() => expect(result.current.error).toBe("Couldn't load the conversation."));
    await act(async () => { rerender({ nonce: 2 }); await flush(); });
    await waitFor(() => expect(rows(result)).toEqual([1]));
    expect(result.current.error).toBeNull();
    expect(urls()).toHaveLength(3);
  });

  // Detects: the absent-phase transient rule leaking onto a first request that
  // never saw absence, which must stay terminal as before.
  it('keeps a first-request transient failure terminal', async () => {
    queue(() => Promise.reject(new TypeError('Failed to fetch')));
    const { result, rerender } = renderHook(({ nonce }) => useConversation('s', { growthNonce: nonce }),
      { initialProps: { nonce: 0 } });
    await waitFor(() => expect(result.current.error).toBe("Couldn't load the conversation."));
    await act(async () => { rerender({ nonce: 1 }); await flush(); });
    expect(urls()).toHaveLength(1);
  });

  // Detects: an account-scoped viewer's outline missing a message the reader
  // delivered through a non-reconciliation read (the post-recovery catch-up).
  it.each([
    ['scoped', { source: 'claude' as const, key: 'v1.q', account_key: 'acct-1' }, 1],
    ['unscoped', { source: 'claude' as const, key: 'v1.q' }, 0],
  ])('reports catch-up growth to the outline only for a scoped live ref: %s', async (_label, ref, calls) => {
    const retry = held();
    queue(r404, retry.responder, ok(qDetail(['q1', 'q2'])));
    const onReconciledGrowth = vi.fn();
    const { result, rerender } = renderHook(({ nonce }) => useConversation(ref, { growthNonce: nonce, live: true, onReconciledGrowth }),
      { initialProps: { nonce: 0 } });
    await waitFor(() => expect(result.current.error).toBe('Conversation not found.'));
    await act(async () => { rerender({ nonce: 1 }); await flush(); });
    await act(async () => { rerender({ nonce: 2 }); await flush(); });
    await act(async () => { retry.release(qDetail(['q1'])); await flush(); });
    await waitFor(() => expect(keys(result)).toEqual(['q1', 'q2']));
    await act(async () => { await flush(); });
    expect(urls()).toHaveLength(3);
    expect(onReconciledGrowth).toHaveBeenCalledTimes(calls);
  });

  // Detects: a recovered viewer re-running the initial (window-resetting) load
  // on every later signal instead of appending through pollTail.
  it('routes growth through pollTail after success', async () => {
    queue(r404, ok(tailPage([it1], false)), ok(detail([it1, it2], null)));
    const { result, rerender } = renderHook(({ nonce }) => useConversation('s', { growthNonce: nonce, openIntent: { kind: 'tail' } }),
      { initialProps: { nonce: 0 } });
    await waitFor(() => expect(result.current.error).toBe('Conversation not found.'));
    await act(async () => { rerender({ nonce: 1 }); await flush(); });
    await waitFor(() => expect(rows(result)).toEqual([1]));
    await act(async () => { rerender({ nonce: 2 }); await flush(); });
    await waitFor(() => expect(rows(result)).toEqual([1, 2]));
    expect(urls()).toHaveLength(3);
    expect(urls()[2]).not.toContain('tail=1');
  });

  // Detects: a terminal failure (server error, store degradation) being
  // hammered with retries meant only for an absent conversation.
  it.each([
    ['a 500', () => respond({}, 500)],
    ['a degraded store', () => respond({ status: 'degraded', degraded_reason: 'maintenance', items: [] })],
  ])('never retries a terminal non-404 failure: %s', async (_label, failure) => {
    queue(failure);
    const { result, rerender } = renderHook(({ nonce }) => useConversation('s', { growthNonce: nonce }),
      { initialProps: { nonce: 0 } });
    await waitFor(() => expect(result.current.error != null || result.current.degraded != null).toBe(true));
    await act(async () => { rerender({ nonce: 1 }); await flush(); });
    await act(async () => { acceptEnvelope(() => rerender({ nonce: 1 })); await flush(); });
    expect(urls()).toHaveLength(1);
  });
});
