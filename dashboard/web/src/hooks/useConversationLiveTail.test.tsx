import { act, renderHook, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { useConversationLiveTail } from './useConversationLiveTail';

// Minimal EventSource mock (copied from useConversation.test). The lifted
// live-tail hook opens one of these per conversation and fires on
// `ready`/`tail`/`error`.
class MockEventSource {
  static CONNECTING = 0;
  static OPEN = 1;
  static CLOSED = 2;
  static instances: MockEventSource[] = [];
  url: string;
  listeners: Record<string, ((ev: MessageEvent) => void)[]> = {};
  closed = false;
  readyState = MockEventSource.CONNECTING;
  constructor(url: string) { this.url = url; MockEventSource.instances.push(this); }
  addEventListener(name: string, fn: (ev: MessageEvent) => void): void {
    (this.listeners[name] ||= []).push(fn);
  }
  close(): void { this.closed = true; this.readyState = MockEventSource.CLOSED; }
  emit(name: string, data: unknown = {}): void {
    if (name === 'ready') this.readyState = MockEventSource.OPEN;
    (this.listeners[name] || []).forEach((fn) => fn({ data: JSON.stringify(data) } as MessageEvent));
  }
  // #1154 — a transport error, as the browser reports it: CONNECTING while it
  // reconnects on its own, CLOSED when it gave up (a refusal before headers).
  fail(state: number): void {
    this.readyState = state;
    this.emit('error');
  }
}

// Drive `transcriptsEnabled` (the useSnapshot gate) and `selectLiveTailEnabled`
// (the store gate) deterministically. Mirrors useConversation.test.
let mockTranscripts = true;
let mockLiveTail = true;
vi.mock('./useSnapshot', () => ({
  useSnapshot: () => ({ generated_at: 't0', transcriptsEnabled: mockTranscripts }),
}));
vi.mock('../store/store', async (orig) => ({
  ...(await orig<typeof import('../store/store')>()),
  selectLiveTailEnabled: () => mockLiveTail,
}));

beforeEach(() => {
  mockTranscripts = true;
  mockLiveTail = true;
  (globalThis as unknown as { EventSource: typeof MockEventSource }).EventSource = MockEventSource;
  MockEventSource.instances = [];
});
afterEach(() => vi.restoreAllMocks());

function es() {
  return MockEventSource.instances.find((e) => e.url.includes('/api/conversation/sid/events'));
}

describe('useConversationLiveTail', () => {
  it('live flips true only on ready; growthNonce bumps on ready and tail', async () => {
    const { result } = renderHook(() => useConversationLiveTail('sid'));
    await waitFor(() => expect(es()).toBeTruthy());
    // Socket open ≠ live: `live` stays false until the server sends `ready`.
    expect(result.current.live).toBe(false);
    expect(result.current.growthNonce).toBe(0);

    await act(async () => { es()!.emit('ready'); await Promise.resolve(); });
    expect(result.current.live).toBe(true);
    expect(result.current.growthNonce).toBe(1);

    await act(async () => { es()!.emit('tail', { sessionId: 'sid' }); await Promise.resolve(); });
    expect(result.current.live).toBe(true);
    expect(result.current.growthNonce).toBe(2);

    await act(async () => { es()!.emit('error'); await Promise.resolve(); });
    expect(result.current.live).toBe(false);
  });

  it('never subscribes when transcripts are disabled', async () => {
    mockTranscripts = false;
    const { result } = renderHook(() => useConversationLiveTail('sid'));
    await waitFor(() => expect(result.current.live).toBe(false));
    expect(MockEventSource.instances.every((e) => !e.url.includes('/events'))).toBe(true);
  });

  it('never subscribes when live-tail is disabled', async () => {
    mockLiveTail = false;
    const { result } = renderHook(() => useConversationLiveTail('sid'));
    await waitFor(() => expect(result.current.live).toBe(false));
    expect(MockEventSource.instances.every((e) => !e.url.includes('/events'))).toBe(true);
  });

  it('never subscribes when sessionId is null', async () => {
    renderHook(() => useConversationLiveTail(null));
    expect(MockEventSource.instances.every((e) => !e.url.includes('/events'))).toBe(true);
  });

  it('closes the EventSource and resets live on a session change', async () => {
    const { result, rerender } = renderHook(({ id }) => useConversationLiveTail(id),
      { initialProps: { id: 'sid' as string | null } });
    await waitFor(() => expect(es()).toBeTruthy());
    await act(async () => { es()!.emit('ready'); await Promise.resolve(); });
    expect(result.current.live).toBe(true);
    const first = es()!;
    act(() => { rerender({ id: 'sid2' }); });
    expect(first.closed).toBe(true);
    expect(result.current.live).toBe(false);   // reset on the new subscription
  });
});

// #1154 — `baselined` is the catch-up boundary of every connection, and a
// stream the server refused before `ready` (an absent conversation on an
// account-scoped or qualified route) gets one replacement once the reader is
// present.
describe('useConversationLiveTail — baselined catch-up and replacement (#1154)', () => {
  const sources = () => MockEventSource.instances.filter((e) => e.url.includes('/events'));
  const flush = async () => { await Promise.resolve(); };

  // Detects: a message committed between `ready` and `baselined` (the connect
  // ingest emits no `tail`) never being read, on first connect or a reconnect.
  it('bumps growthNonce on every baselined, including after a native reconnect', async () => {
    const { result } = renderHook(() => useConversationLiveTail('sid'));
    await waitFor(() => expect(es()).toBeTruthy());
    const source = es()!;
    await act(async () => { source.emit('ready'); await flush(); });
    const afterReady = result.current.growthNonce;
    await act(async () => { source.emit('baselined'); await flush(); });
    expect(result.current.growthNonce).toBe(afterReady + 1);
    expect(result.current.live).toBe(true);
    await act(async () => { source.fail(MockEventSource.CONNECTING); await flush(); });
    expect(result.current.live).toBe(false);
    await act(async () => { source.emit('ready'); await flush(); });
    expect(result.current.live).toBe(true);
    const afterReconnect = result.current.growthNonce;
    await act(async () => { source.emit('baselined'); await flush(); });
    expect(result.current.growthNonce).toBe(afterReconnect + 1);
    expect(sources()).toHaveLength(1);
  });

  // Detects: a refused stream staying dead for good, so a recovered viewer
  // never goes live and never hears another `tail`.
  it.each([
    ['closed, then present', true],
    ['present, then closed', false],
  ])('replaces a source closed before ready once present: %s', async (_label, closeFirst) => {
    const ref = { source: 'claude' as const, key: 'v1.sid', account_key: 'acct' };
    const { result, rerender } = renderHook(({ present }) => useConversationLiveTail(ref, { present }),
      { initialProps: { present: false } });
    await waitFor(() => expect(sources()).toHaveLength(1));
    const first = sources()[0];
    if (closeFirst) {
      await act(async () => { first.fail(MockEventSource.CLOSED); await flush(); });
      expect(sources()).toHaveLength(1);
      await act(async () => { rerender({ present: true }); await flush(); });
    } else {
      await act(async () => { rerender({ present: true }); await flush(); });
      expect(sources()).toHaveLength(1);
      await act(async () => { first.fail(MockEventSource.CLOSED); await flush(); });
    }
    expect(sources()).toHaveLength(2);
    const replacement = sources()[1];
    expect(replacement.url).toBe(first.url);
    expect(replacement.url).toContain('account=acct');
    await act(async () => { replacement.emit('ready'); await flush(); });
    expect(result.current.live).toBe(true);
  });

  // Detects: a replacement loop (replacing a reconnecting source, or replacing
  // the replacement on every presence flip).
  it('never replaces a CONNECTING source or a replacement', async () => {
    const { rerender } = renderHook(({ present }) => useConversationLiveTail('sid', { present }),
      { initialProps: { present: true } });
    await waitFor(() => expect(sources()).toHaveLength(1));
    await act(async () => { sources()[0].fail(MockEventSource.CONNECTING); await flush(); });
    expect(sources()).toHaveLength(1);
    await act(async () => { sources()[0].fail(MockEventSource.CLOSED); await flush(); });
    expect(sources()).toHaveLength(2);
    await act(async () => { sources()[1].fail(MockEventSource.CLOSED); await flush(); });
    await act(async () => { rerender({ present: false }); await flush(); });
    await act(async () => { rerender({ present: true }); await flush(); });
    expect(sources()).toHaveLength(2);
  });

  // Detects: a spent replacement (or stale presence) carrying over into a new
  // subscription, which then never recovers.
  it.each([['an identity change'], ['a same-key settings toggle']])('gives each subscription one fresh opportunity: %s', async (label) => {
    const { rerender } = renderHook(({ id, present }) => useConversationLiveTail(id, { present }),
      { initialProps: { id: 'sid', present: true } });
    await waitFor(() => expect(sources()).toHaveLength(1));
    await act(async () => { sources()[0].fail(MockEventSource.CLOSED); await flush(); });
    expect(sources()).toHaveLength(2);
    await act(async () => { sources()[1].fail(MockEventSource.CLOSED); await flush(); });
    if (label === 'an identity change') {
      await act(async () => { rerender({ id: 'sid2', present: true }); await flush(); });
    } else {
      mockLiveTail = false;
      await act(async () => { rerender({ id: 'sid', present: true }); await flush(); });
      mockLiveTail = true;
      await act(async () => { rerender({ id: 'sid', present: true }); await flush(); });
    }
    expect(sources()).toHaveLength(3);
    await act(async () => { sources()[2].fail(MockEventSource.CLOSED); await flush(); });
    expect(sources()).toHaveLength(4);
    expect(sources()[3].url).toBe(sources()[2].url);
  });

  // Detects: a compact compare-pick then cancel (stream ref null, then the same
  // ref) reusing the spent subscription instead of opening a fresh one.
  it('opens a fresh subscription after a null ref', async () => {
    const { rerender } = renderHook(({ id }) => useConversationLiveTail(id, { present: true }),
      { initialProps: { id: 'sid' as string | null } });
    await waitFor(() => expect(sources()).toHaveLength(1));
    await act(async () => { sources()[0].fail(MockEventSource.CLOSED); await flush(); });
    expect(sources()).toHaveLength(2);
    await act(async () => { rerender({ id: null }); await flush(); });
    expect(sources()[1].closed).toBe(true);
    await act(async () => { rerender({ id: 'sid' }); await flush(); });
    expect(sources()).toHaveLength(3);
    await act(async () => { sources()[2].fail(MockEventSource.CLOSED); await flush(); });
    expect(sources()).toHaveLength(4);
  });
});
