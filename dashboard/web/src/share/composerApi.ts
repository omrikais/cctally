// Typed wrapper around POST /api/share/compose (spec §5.3).
//
// The compose endpoint is recipe-only: the server re-renders every
// section from its (panel, template_id, options) recipe. The client
// never submits rendered bodies. Per-section drift detection compares
// `data_digest_at_add` (recorded when the basket item was added) against
// the digest computed from the freshly-built panel_data; mismatches
// surface as `section_results[i].drift_detected: true` so the composer
// can render the "Outdated" badge.
//
// `buildComposeRequest` is the single helper the modal uses to assemble
// the POST body from its (basket, composite knobs) inputs — keeps the
// shape contract in one place so a future schema bump only edits one
// builder, not a half-dozen call sites.
import { sameShareScope, type ShareScope } from './types';
import type { BasketItem } from '../store/basketSlice';
import type { DashboardSelection } from '../types/envelope';
import { claudeAccountNotHonored, ShareApiError } from './api';

export interface ComposeRequest {
  title: string;
  theme: 'light' | 'dark';
  format: 'md' | 'html' | 'svg';
  no_branding: boolean;
  reveal_projects: boolean;
  sections: Array<{
    snapshot: {
      panel: BasketItem['panel'];
      template_id: string;
      options: BasketItem['options'];
      data_digest_at_add: string;
      // #503 S3 §4 — replayed so the server can decide whether the stored
      // digest is comparable to the one it just computed. Omitted for an
      // item stored before the field existed, which reads as not comparable.
      data_digest_version_at_add?: number;
      kernel_version: number;
      // #294 S5 §7 — each section carries the source its basket item was
      // captured under, so a mixed-source basket composes as provider-labeled
      // sections (no blended snapshot exists client-side).
      source: DashboardSelection;
      account?: string;
      claude_account?: string;
    };
  }>;
}

export interface ComposeSectionResult extends ShareScope {
  snapshot_id: string;
  drift_detected: boolean;
  data_digest_at_add: string;
  data_digest_now: string;
  // #503 S3 §4 — additive. False when the stored digest was minted under a
  // different definition; `drift_detected` is already false whenever this
  // is, so a consumer that ignores it still reads "not outdated".
  digest_comparable?: boolean;
  data_digest_version?: number;
}

export interface ComposeResponse {
  body: string;
  content_type: string;
  snapshot: {
    kernel_version: number;
    composed_at: string;
    section_results: ComposeSectionResult[];
  };
}

export function buildComposeRequest(
  basket: BasketItem[],
  opts: {
    title: string;
    theme: 'light' | 'dark';
    format: 'md' | 'html' | 'svg';
    no_branding: boolean;
    reveal_projects: boolean;
  },
): ComposeRequest {
  return {
    title: opts.title,
    theme: opts.theme,
    format: opts.format,
    no_branding: opts.no_branding,
    reveal_projects: opts.reveal_projects,
    sections: basket.map((it) => ({
      snapshot: {
        panel: it.panel,
        template_id: it.template_id,
        options: it.options,
        data_digest_at_add: it.data_digest_at_add,
        ...(it.data_digest_version_at_add == null
          ? {}
          : { data_digest_version_at_add: it.data_digest_version_at_add }),
        kernel_version: it.kernel_version,
        source: it.source,
        ...(it.account == null ? {} : { account: it.account }),
        ...(it.claude_account == null ? {} : { claude_account: it.claude_account }),
      },
    })),
  };
}

// #960 — the digest version from which a server scopes a section to a Claude
// account. Current Week relies on this gate alone. Forecast also verifies
// the full identity against the result at the requested position.
const CLAUDE_ACCOUNT_DIGEST_VERSION = 4;

export async function composeShare(
  req: ComposeRequest,
  init?: { signal?: AbortSignal },
): Promise<ComposeResponse> {
  const resp = await fetch('/api/share/compose', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(req),
    signal: init?.signal,
  });
  if (!resp.ok) {
    let payload: { error?: string; field?: string; code?: string } = {};
    try {
      payload = await resp.json() as { error?: string; field?: string; code?: string };
    } catch { /* ignore */ }
    throw new ShareApiError(
      resp.status,
      payload.field,
      payload.error ?? `HTTP ${resp.status}`,
      payload.code,
    );
  }
  const composed = await resp.json() as ComposeResponse;
  const results = composed.snapshot?.section_results ?? [];
  for (const [i, { snapshot }] of req.sections.entries()) {
    if (snapshot.claude_account == null) continue;
    if (!((results[i]?.data_digest_version ?? 0) >= CLAUDE_ACCOUNT_DIGEST_VERSION)
      || (snapshot.panel === 'forecast' && !sameShareScope(snapshot, results[i]))) {
      throw claudeAccountNotHonored();
    }
  }
  return composed;
}
