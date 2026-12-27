// Typed wrappers around the /api/share/* endpoints.
//
// `ShareApiError` surfaces both `status` (HTTP code) and the optional
// `field` from the typed error envelope returned by the Python
// handlers (e.g. {error: "...", field: "template_id"}). The composer
// UI (M1.11+) reads `field` to highlight the offending form input
// instead of just blasting a top-level toast.
import type {
  SharePanelId, ShareOptions, ShareRenderResponse, ShareTemplatesResponse,
} from './types';
import { sameShareScope } from './types';
import type { DashboardSelection } from '../types/envelope';

export class ShareApiError extends Error {
  // `code` is a forward-looking slot for the typed-error envelope: the
  // Python handlers currently emit {error, field} but the spec leaves
  // room for a `code` discriminator string for future structured-error
  // paths. Declared here so it's always reflected on the instance (the
  // plan's test asserts `toMatchObject({code: undefined})` which in
  // vitest 4 requires the property to exist on the actual).
  public code: string | undefined;
  constructor(public status: number, public field?: string, message?: string, code?: string) {
    super(message);
    this.code = code;
  }
}

// #960 — a server that predates the scoped Current Week report ignores
// `claude_account` and answers with the figures of the account that reported
// last. Its body must never be shown or exported under the focused account's
// name, so it is refused in the words a current server refuses with.
export function claudeAccountNotHonored(): ShareApiError {
  return new ShareApiError(
    400, undefined, 'source capability unavailable', 'source_capability_unavailable',
  );
}

async function jsonOrThrow<T>(resp: Response): Promise<T> {
  if (!resp.ok) {
    let payload: { error?: string; field?: string; code?: string } = {};
    try { payload = await resp.json() as { error?: string; field?: string; code?: string }; } catch { /* ignore */ }
    throw new ShareApiError(
      resp.status,
      payload.field,
      payload.error ?? `HTTP ${resp.status}`,
      payload.code,
    );
  }
  return resp.json() as Promise<T>;
}

export async function fetchTemplates(
  panel: SharePanelId,
  init?: { signal?: AbortSignal },
): Promise<ShareTemplatesResponse> {
  return jsonOrThrow(await fetch(
    `/api/share/templates?panel=${encodeURIComponent(panel)}`,
    { signal: init?.signal },
  ));
}

export async function renderShare(
  args: {
    panel: SharePanelId;
    template_id: string;
    options: ShareOptions;
    // #294 S5 §7 — every render the client issues stamps an explicit source
    // (including 'claude'). Optional in the type only so a legacy caller keeps
    // compiling; the share flow always supplies it. The server adds source_label
    // chrome for explicit-source requests.
    source?: DashboardSelection;
    // #346 — account captured with the source when the share flow opened.
    // null/undefined is deliberately omitted from the JSON body so the
    // account-agnostic request remains byte-identical.
    account?: string | null;
    // #960 — the focused Claude account, for Current Week or Forecast.
    // Omitted when null for the same reason.
    claude_account?: string | null;
  },
  init?: { signal?: AbortSignal },
): Promise<ShareRenderResponse> {
  const { account, claude_account, ...legacyArgs } = args;
  const resp = await jsonOrThrow<ShareRenderResponse>(await fetch('/api/share/render', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      ...legacyArgs,
      ...(account == null ? {} : { account }),
      ...(claude_account == null ? {} : { claude_account }),
    }),
    signal: init?.signal,
  }));
  if (claude_account != null && (args.panel === 'forecast'
    ? !sameShareScope(args, resp.snapshot)
    : resp.snapshot?.claude_account !== claude_account)) {
    throw claudeAccountNotHonored();
  }
  return resp;
}
