import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, renderHook, waitFor } from '@testing-library/react';
import { useSourceDetail } from './useSourceDetail';
import { _resetForTests, updateSnapshot } from '../store/store';
import type { CodexSessionDetailBody, Envelope } from '../types/envelope';
import fixture from '../../__tests__/fixtures/envelope.json';

beforeEach(() => {
  localStorage.clear();
  _resetForTests();
});
afterEach(() => {
  vi.unstubAllGlobals();
});

function stubFetch(impl: (url: string) => Promise<Response> | Response) {
  const fn = vi.fn((url: string) => Promise.resolve(impl(url)));
  vi.stubGlobal('fetch', fn);
  return fn;
}

function jsonResponse(status: number, body: unknown): Response {
  return {
    ok: status >= 200 && status < 300,
    status,
    json: () => Promise.resolve(body),
  } as unknown as Response;
}

describe('useSourceDetail (§5.6)', () => {
  it('fetches the qualified route and unwraps {source, resource, data}', async () => {
    const fetchFn = stubFetch(() =>
      jsonResponse(200, {
        source: 'codex',
        resource: 'session',
        data: { detail_kind: 'codex_session', key: 'session:codex-a', cost_usd: 6.4 },
      }),
    );
    const { result } = renderHook(() =>
      useSourceDetail<CodexSessionDetailBody>('codex', 'session', 'session:codex-a'),
    );
    await waitFor(() => expect(result.current.data).not.toBeNull());
    expect(fetchFn).toHaveBeenCalledWith('/api/source/codex/session/session%3Acodex-a');
    expect(result.current.data?.detail_kind).toBe('codex_session');
    expect(result.current.error).toBeNull();
    expect(result.current.loading).toBe(false);
  });

  it('an all-mode row fetches under its OWNING provider source (never `all`)', async () => {
    const fetchFn = stubFetch(() =>
      jsonResponse(200, { source: 'codex', resource: 'project', data: { detail_kind: 'codex_project', key: 'project:codex-alpha' } }),
    );
    renderHook(() => useSourceDetail('codex', 'project', 'project:codex-alpha'));
    await waitFor(() => expect(fetchFn).toHaveBeenCalled());
    const calledUrl = fetchFn.mock.calls[0][0] as string;
    expect(calledUrl.startsWith('/api/source/codex/')).toBe(true);
    expect(calledUrl.includes('/all/')).toBe(false);
  });

  it('binds a qualified Claude project request to the selected project window', async () => {
    const fetchFn = stubFetch(() =>
      jsonResponse(200, {
        source: 'claude',
        resource: 'project',
        data: { detail_kind: 'claude_project', key: 'project:opaque' },
      }),
    );
    renderHook(() =>
      useSourceDetail('claude', 'project', 'project:opaque', { windowWeeks: 4 }),
    );
    await waitFor(() => expect(fetchFn).toHaveBeenCalled());
    expect(fetchFn).toHaveBeenCalledWith(
      '/api/source/claude/project/project%3Aopaque?weeks=4',
    );
  });

  it('#341 Task 4 — an account-scoped block fetch carries the ?account= qualifier', async () => {
    const fetchFn = stubFetch(() =>
      jsonResponse(200, { source: 'codex', resource: 'block', data: { detail_kind: 'codex_block', key: 'block:x' } }),
    );
    const acct = 'a'.repeat(32);
    renderHook(() => useSourceDetail('codex', 'block', 'block:x', { account: acct }));
    await waitFor(() => expect(fetchFn).toHaveBeenCalled());
    expect(fetchFn).toHaveBeenCalledWith(`/api/source/codex/block/block%3Ax?account=${acct}`);
  });

  it('#341 Task 4 — no account option keeps the account-agnostic route (byte-stable)', async () => {
    const fetchFn = stubFetch(() =>
      jsonResponse(200, { source: 'codex', resource: 'block', data: { detail_kind: 'codex_block', key: 'block:y' } }),
    );
    renderHook(() => useSourceDetail('codex', 'block', 'block:y'));
    await waitFor(() => expect(fetchFn).toHaveBeenCalled());
    expect(fetchFn).toHaveBeenCalledWith('/api/source/codex/block/block%3Ay');
  });

  it('a 400 capability error surfaces as the friendly capability variant', async () => {
    stubFetch(() => jsonResponse(400, { code: 'source_capability_unavailable', error: 'x' }));
    const { result } = renderHook(() => useSourceDetail('codex', 'block', 'block:x'));
    await waitFor(() => expect(result.current.error).not.toBeNull());
    expect(result.current.error).toEqual({ kind: 'capability', code: 'source_capability_unavailable' });
    expect(result.current.data).toBeNull();
  });

  it('a 404 not-found error surfaces as the friendly not-found variant', async () => {
    stubFetch(() => jsonResponse(404, { code: 'source_resource_not_found', error: 'x' }));
    const { result } = renderHook(() => useSourceDetail('claude', 'session', 'session:gone'));
    await waitFor(() => expect(result.current.error).not.toBeNull());
    expect(result.current.error).toEqual({ kind: 'not-found', code: 'source_resource_not_found' });
  });

  // #1196: a 503 names why the provider is unreadable; an untyped 503 stays a
  // network failure. Detects a failed or in-progress ingest shown as a
  // transient "try again" failure, or an unknown 503 shown as an ingest state.
  it.each([
    ['source_ingest_failed', { kind: 'ingest', code: 'source_ingest_failed' }],
    ['source_ingest_contended', { kind: 'ingest', code: 'source_ingest_contended' }],
    ['store_unavailable', { kind: 'network' }],
  ])('a 503 %s surfaces as %o', async (code, expected) => {
    stubFetch(() => jsonResponse(503, { code, error: 'x' }));
    const { result } = renderHook(() => useSourceDetail('codex', 'project', 'project:x'));
    await waitFor(() => expect(result.current.error).not.toBeNull());
    expect(result.current.error).toEqual(expected);
    expect(result.current.data).toBeNull();
  });

  it('a null key clears state and issues no request', async () => {
    const fetchFn = stubFetch(() => jsonResponse(200, {}));
    const { result } = renderHook(() => useSourceDetail('codex', 'session', null));
    expect(result.current.data).toBeNull();
    expect(result.current.loading).toBe(false);
    expect(fetchFn).not.toHaveBeenCalled();
  });
});

// #1179 — the route looks its row up in the same projection the panels read, so
// while that input is failed a 404 says nothing about the item.
describe('useSourceDetail while its input could not be read', () => {
  const body = { source: 'claude', resource: 'session', data: { detail_kind: 'claude_session' } };
  let second = 0;
  // `data_version` is held still, as the server holds it when only a read
  // outcome changed.
  function frame(failed: boolean, version = 'v1'): void {
    const env = structuredClone(fixture) as unknown as Envelope;
    second += 1;
    env.generated_at = `2026-04-24T10:00:${String(second).padStart(2, '0')}Z`;
    env.data_version = version;
    env.panel_read_failures = failed
      ? { claude: { retrying: true, source: ['sessions'] } } : undefined;
    act(() => { updateSnapshot(env); });
  }
  const settle = () => act(async () => { await new Promise((done) => setTimeout(done, 0)); });
  const open = () => renderHook(() => useSourceDetail('claude', 'session', 'session:a'));

  beforeEach(() => { second = 0; });

  // Detects a loaded session replaced by "no longer available" by two failed
  // reads; the same two 404s without a failure still mean it is gone.
  it('keeps loaded detail through a failure, and drops it for a real absence', async () => {
    let status = 200;
    stubFetch(() => jsonResponse(status, body));
    frame(false);
    const { result } = open();
    await settle();
    expect(result.current.data).not.toBeNull();

    status = 404;
    frame(true, 'v2'); await settle();
    frame(true, 'v3'); await settle();
    frame(true, 'v4'); await settle();
    expect(result.current.data).not.toBeNull();
    expect(result.current.error).toBeNull();

    frame(false, 'v5'); await settle();
    frame(false, 'v6'); await settle();
    expect(result.current.data).toBeNull();
    expect(result.current.error).toMatchObject({ kind: 'not-found' });
  });

  // Detects a detail opened during the failure called gone, and one that never
  // loads because nothing asks again once the read recovers.
  it('reports a load error for a first 404 and asks once more on recovery', async () => {
    let status = 404;
    const fetchFn = stubFetch(() => jsonResponse(status, body));
    frame(true);
    const { result } = open();
    await settle();
    expect(result.current.error).toEqual({ kind: 'network' });

    status = 200;
    fetchFn.mockClear();
    frame(false); await settle();
    expect(fetchFn).toHaveBeenCalledTimes(1);
    expect(result.current.data).not.toBeNull();
    expect(result.current.error).toBeNull();
    frame(false); await settle();
    expect(fetchFn).toHaveBeenCalledTimes(1);
  });

  // Detects the answer to a request sent during the failure landing after the
  // recovery and calling the item gone.
  it('replaces a request still in flight when the read recovers', async () => {
    const answers: ((response: Response) => void)[] = [];
    stubFetch(() => new Promise<Response>((resolve) => { answers.push(resolve); }));
    frame(true);
    const { result } = open();
    frame(false);
    expect(answers).toHaveLength(2);
    answers[1](jsonResponse(200, body));
    await settle();
    answers[0](jsonResponse(404, {}));
    await settle();
    expect(result.current.data).not.toBeNull();
    expect(result.current.error).toBeNull();
  });
});
