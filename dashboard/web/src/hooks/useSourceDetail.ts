// #294 S5 §5.6 — the qualified source-detail fetch hook.
//
// Fetches `/api/source/<source>/<resource>/<key>`, unwraps the
// `{source, resource, data}` success envelope, and hands back the body (a
// `detail_kind`-discriminated adapter shape). Follows the useProjectDetail SWR
// conventions: revalidate on `revalToken(env)` (the #300 all-inputs
// data_version, falling back to generated_at), a monotonic `reqIdRef`
// stale-guard (never abort an in-flight initial fetch), and a 404-grace of two.
// #1179: while the input the route looks the item up in could not be read, a 404
// is inconclusive. It never counts toward the grace; loaded detail stays, a
// first load reports a load error, and the recovery asks again once.
// The two stable error envelopes (`source_capability_unavailable` HTTP 400,
// `source_resource_not_found` HTTP 404) surface as friendly non-fatal variants.
//
// `all`-selection rows fetch under the OWNING provider's source (never `all`):
// the caller passes `source: 'claude' | 'codex'` from the row itself.
import { useEffect, useRef, useState } from 'react';
import { useSnapshot } from './useSnapshot';
import { revalToken } from '../lib/revalToken';
import { failedSources, panelReadState } from '../lib/dashboardPresentation';
import type { QualifiedDetailEnvelope, SourceName } from '../types/envelope';

export type SourceResource = 'session' | 'project' | 'block';

export type SourceDetailError =
  | { kind: 'capability'; code: 'source_capability_unavailable' } // HTTP 400
  | { kind: 'not-found'; code: 'source_resource_not_found' } //      HTTP 404
  // HTTP 503 (#1196): the provider's last walk failed, so it is held at its
  // last complete totals, or a walk is in progress. The revalidation token
  // refetches once a sync publishes the provider again.
  | { kind: 'ingest'; code: SourceIngestCode }
  | { kind: 'network' };

export const SOURCE_INGEST_CODES = ['source_ingest_failed', 'source_ingest_contended'] as const;
export type SourceIngestCode = (typeof SOURCE_INGEST_CODES)[number];

function ingestCode(body: unknown): SourceIngestCode | null {
  const code = (body as { code?: unknown } | null)?.code;
  return (SOURCE_INGEST_CODES as readonly unknown[]).includes(code) ? (code as SourceIngestCode) : null;
}

export interface SourceDetailState<T> {
  data: T | null;
  error: SourceDetailError | null;
  loading: boolean;
}

export interface SourceDetailOptions {
  windowWeeks?: 1 | 4 | 8 | 12;
  // #341 Task 4 — the modal-captured account qualifier. When set, the server
  // verifies row ownership so an account-focused modal can never surface another
  // account's row (spec §4 finding 10). Undefined = today's account-agnostic
  // fetch (the server ignores the qualifier for rows without an account_key).
  account?: string | null;
}

export function useSourceDetail<T extends { detail_kind: string }>(
  source: SourceName,
  resource: SourceResource,
  key: string | null,
  options: SourceDetailOptions = {},
): SourceDetailState<T> {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<SourceDetailError | null>(null);
  const [loading, setLoading] = useState(false);
  const env = useSnapshot();
  const token = revalToken(env);
  const inputFailed = key != null && failedSources(
    panelReadState(env, source, `${resource}-detail`, options.account ?? null),
  ).length > 0;

  const consec404Ref = useRef(0);
  const lastKeyRef = useRef<string | null>(null);
  const inFlightRef = useRef(false);
  const reqIdRef = useRef(0);
  const inputFailedRef = useRef(false);

  useEffect(() => {
    const recovered = inputFailedRef.current && !inputFailed;
    inputFailedRef.current = inputFailed;
    if (!key) {
      setData(null);
      setError(null);
      setLoading(false);
      consec404Ref.current = 0;
      lastKeyRef.current = null;
      inFlightRef.current = false;
      reqIdRef.current += 1;
      return;
    }
    const windowWeeks = resource === 'project' ? options.windowWeeks : undefined;
    const account = options.account ?? undefined;
    const identity = `${source}/${resource}/${key}/${windowWeeks ?? ''}/${account ?? ''}`;
    const keyChanged = lastKeyRef.current !== identity;
    const isInitial = keyChanged || data == null;
    // Let an in-flight initial fetch for the same identity resolve; don't
    // restart on a token change. A recovered input does restart it: the answer
    // on its way may describe the failed one.
    if (isInitial && inFlightRef.current && !keyChanged && !recovered) return;
    if (isInitial) {
      setLoading(true);
      setError(null);
    }
    if (keyChanged) consec404Ref.current = 0;
    lastKeyRef.current = identity;
    inFlightRef.current = true;
    const myReqId = ++reqIdRef.current;
    const params = new URLSearchParams();
    if (windowWeeks != null) params.set('weeks', String(windowWeeks));
    if (account != null && account !== '') params.set('account', account);
    const query = params.toString() ? `?${params.toString()}` : '';
    const url = `/api/source/${source}/${resource}/${encodeURIComponent(key)}${query}`;
    fetch(url)
      .then(async (r) => {
        if (reqIdRef.current !== myReqId) return; // superseded
        if (r.status === 404 && inputFailedRef.current) {
          if (isInitial) {
            setError({ kind: 'network' });
            setLoading(false);
          }
          return;
        }
        if (r.status === 404) {
          consec404Ref.current += 1;
          if (consec404Ref.current >= 2) {
            setData(null);
            setError({ kind: 'not-found', code: 'source_resource_not_found' });
            setLoading(false);
          } else if (isInitial) {
            setError({ kind: 'not-found', code: 'source_resource_not_found' });
            setLoading(false);
          }
          return;
        }
        if (r.status === 400) {
          if (isInitial) {
            setError({ kind: 'capability', code: 'source_capability_unavailable' });
            setLoading(false);
          }
          return;
        }
        if (r.status === 503 && isInitial) {
          const code = ingestCode(await r.json().catch(() => null));
          if (reqIdRef.current !== myReqId) return; // superseded during json()
          setError(code == null ? { kind: 'network' } : { kind: 'ingest', code });
          setLoading(false);
          return;
        }
        if (!r.ok) {
          if (isInitial) {
            setError({ kind: 'network' });
            setLoading(false);
          }
          return;
        }
        consec404Ref.current = 0;
        const body = (await r.json()) as QualifiedDetailEnvelope<T>;
        if (reqIdRef.current !== myReqId) return; // superseded during json()
        setData(body.data);
        setError(null);
        setLoading(false);
      })
      .catch(() => {
        if (reqIdRef.current !== myReqId) return;
        if (isInitial) {
          setError({ kind: 'network' });
          setLoading(false);
        }
      })
      .finally(() => {
        if (reqIdRef.current === myReqId) inFlightRef.current = false;
      });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [source, resource, key, options.windowWeeks, options.account, token, inputFailed]);

  return { data, error, loading };
}
