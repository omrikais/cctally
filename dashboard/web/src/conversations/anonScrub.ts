// #281 S4 — the client-side anonymization applier. A DUMB executor of the wire
// plan the server ships at GET /api/conversation/<sid>/anon-map (plan_to_wire):
// NO pattern logic lives here — the single source of truth is the Python kernel
// bin/_lib_conversation_anon.py, and the generated parity fixture keeps this TS
// applier in lockstep (anonScrub.test.ts). Used only for per-card COPY; the
// Export menu fetches the server-scrubbed body directly.

import { conversationEntityUrl } from '../lib/conversationTransport';
import { indexingPercent, indexingShare } from '../lib/transcriptState';
import { conversationRefKey, normalizeConversationRef, type ConversationRefInput } from '../types/conversation';

export interface AnonWirePlan {
  tokens: { text: string; replacement: string; bounded: boolean }[];
  patterns: { name: string; source: string; ignoreCase: boolean; keepGroup1: boolean }[];
}

// The guards around a bounded token, the same as _NAME_START and _NAME_END in
// the Python kernel, which explains them (deliberately NOT \b): a full stop or
// hyphen behind a name ends it unless it leads on to a letter or digit, directly
// or after underscores. So `name.` is replaced, `name.py` and `name.__init__` stay.
const NAME_START = '(?<![A-Za-z0-9_.-])';
const NAME_END = '(?![A-Za-z0-9_]|\\[REDACTED:(?:anthropic|generic|github|aws|slack)-'
  + '|[.-]_*(?:[A-Za-z0-9]|\\[REDACTED:))';
const NOT_PLAIN = /[^A-Za-z0-9._~+/-]/g;
const LONGEST_KEY = 40; // the same as _LONGEST_KEY, which explains it
const esc = (s: string) => s.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');

const namesPattern = (tokens: AnonWirePlan['tokens']) => tokens
  .map((t) => (t.bounded ? `${NAME_START}${esc(t.text)}${NAME_END}` : esc(t.text)))
  .join('|');

// Mirrors _hide_secrets, which explains it. All patterns search one copy of the
// text that has the same length. In the copy every name is one plain word, so a
// value does not end at a blank inside the name of a folder.
function hideSecrets(text: string, patterns: AnonWirePlan['patterns'], names = ''): string {
  const copy = names
    ? text.replace(new RegExp(names, 'g'), (m) => m.replace(NOT_PLAIN, '-'))
    : text;
  const found: { start: number; end: number; marker: string }[] = [];
  for (const p of patterns) {
    const re = new RegExp(p.source, p.ignoreCase ? 'gi' : 'g');
    const marker = `[REDACTED:${p.name}]`;
    for (let m = re.exec(copy); m; m = re.exec(copy)) {
      const start = m.index + (p.keepGroup1 ? m[1].length : 0);
      const end = m.index + m[0].length;
      if (copy.startsWith(marker, start)) { // hidden already
        re.lastIndex = start + marker.length;
        continue;
      }
      found.push({ start, end, marker });
      // A value can end in the next key word: `secret: token = …`.
      const quoted = '"\''.includes(copy[end - 1]);
      if (p.keepGroup1 && !quoted) re.lastIndex = Math.max(start, end - LONGEST_KEY);
    }
  }
  let out = '';
  let done = 0;
  for (const { start, end, marker } of found.sort((a, b) => a.start - b.start)) {
    if (start >= done) out += text.slice(done, start) + marker;
    done = Math.max(done, end);
  }
  return out + text.slice(done);
}

// Secrets with a key word, then names, then all secrets — mirrors scrub_text. May
// throw if a wire pattern is not a valid JS RegExp; the caller (per-card copy)
// treats a throw as fail-closed (clipboard untouched, error state) — never a raw
// write.
export function scrubText(text: string, plan: AnonWirePlan): string {
  text = hideSecrets(
    text,
    plan.patterns.filter((p) => p.keepGroup1),
    namesPattern(plan.tokens.filter((t) => t.text.search(NOT_PLAIN) >= 0)),
  );
  if (plan.tokens.length) {
    const map = new Map(plan.tokens.map((t) => [t.text, t.replacement]));
    const markers = plan.patterns.map((p) => esc(p.name)).join('|');
    text = text.replace(
      new RegExp(`(\\[REDACTED:(?:${markers})\\])|${namesPattern(plan.tokens)}`, 'g'),
      (m, marker?: string) => marker ?? map.get(m) ?? '(unknown)',
    );
  }
  for (const p of plan.patterns) text = hideSecrets(text, [p]);
  return text;
}

// #850 §4.9 — the HTTP failure of an anonymized request, carrying its status
// so a caller can tell the server's typed refusal from any other failure. Both
// failure paths threw a bare message before, which left the 409 and a 500
// indistinguishable and made the refusal disclosure impossible to render.
export class AnonRequestError extends Error {
  readonly status: number;
  readonly undecodableCwdRows: number | null;
  readonly ambiguousCwdRows: number | null;
  // #945 — the share read so far, while names the scrub needs may be missing.
  readonly indexing: number | null;

  constructor(
    status: number, undecodableCwdRows: number | null, ambiguousCwdRows: number | null,
    indexing: number | null = null,
  ) {
    super(`anon request failed: ${status}`);
    this.name = 'AnonRequestError';
    this.status = status;
    this.undecodableCwdRows = undecodableCwdRows;
    this.ambiguousCwdRows = ambiguousCwdRows;
    this.indexing = indexing;
  }
}

export const ANON_UNAVAILABLE_STATUS = 409;

// The M5 viewer sentence, verbatim. The remedy is the rebuild that re-derives
// every Codex thread's `cwd` from JSON, which is why it is the only remedy
// named here.
export function anonUnavailableMessage(error: AnonRequestError): string {
  if (error.indexing !== null) {
    return (
      `Anonymized copy is unavailable until every transcript is read (${indexingPercent(error.indexing)}% so far). `
      + 'Try again later, or run cctally cache-sync to finish now.'
    );
  }
  if (error.ambiguousCwdRows !== null) {
    return (
      `Anonymized copy is unavailable: ${error.ambiguousCwdRows} Codex project path(s) `
      + 'cannot be safely attributed to this account. Use a raw export or omit the account scope.'
    );
  }
  return (
    `Anonymized copy is unavailable: ${error.undecodableCwdRows ?? 0} Codex project path(s) `
    + 'could not be read. Run cctally cache-sync --source codex --rebuild.'
  );
}

// Read the typed refusal body of a 409. A body that is missing or malformed
// still refuses — the status alone is the decision — and reports no count.
export async function anonRequestErrorFor(res: {
  status: number; json?: () => Promise<unknown>;
}): Promise<AnonRequestError> {
  let rows: number | null = null;
  let ambiguousRows: number | null = null;
  let indexing: number | null = null;
  if (res.status === ANON_UNAVAILABLE_STATUS && typeof res.json === 'function') {
    try {
      const body = (await res.json()) as {
        undecodable_cwd_rows?: unknown;
        ambiguous_cwd_rows?: unknown;
        reason?: unknown;
      };
      if (typeof body?.undecodable_cwd_rows === 'number') {
        rows = body.undecodable_cwd_rows;
      }
      if (body?.reason === 'ambiguous_account_provenance'
          && typeof body.ambiguous_cwd_rows === 'number') {
        ambiguousRows = body.ambiguous_cwd_rows;
      }
      if (body?.reason === 'indexing') indexing = indexingShare(body) ?? 0;
    } catch {
      /* a malformed refusal body is still a refusal */
    }
  }
  return new AnonRequestError(res.status, rows, ambiguousRows, indexing);
}

// Validate the wire shape before trusting it (fail-closed on malformed data).
function assertWirePlan(w: unknown): AnonWirePlan {
  const o = w as AnonWirePlan;
  if (!o || !Array.isArray(o.tokens) || !Array.isArray(o.patterns)) {
    throw new Error('malformed anon-map');
  }
  return o;
}

// Per-session plan cache: one IN-FLIGHT fetch shared by concurrent per-card
// copies of the same session. A session switch just fetches a different key —
// the awaiting caller re-checks the current session before it writes the
// clipboard (fail-closed against a stale response).
//
// #850 §4.9 — the cached promise is evicted when it SETTLES, fulfilled or
// rejected, not only when it rejects. A plan fetched while the store was
// healthy used to serve every later anonymized copy of the same conversation
// for the life of the page, so a thread corrupted after one successful copy was
// never observed and M5 was false for that page. Concurrent clicks during one
// flight still share one fetch, and every later copy issues a new request and
// observes the server's current decision, at the cost of one small GET per
// copy click. No client state stands in for the server's decision.
const planCache = new Map<string, Promise<AnonWirePlan>>();

export function fetchAnonPlan(rawRef: ConversationRefInput): Promise<AnonWirePlan> {
  const conversationRef = normalizeConversationRef(rawRef);
  const cacheKey = conversationRefKey(conversationRef);
  let p = planCache.get(cacheKey);
  if (!p) {
    p = fetch(conversationEntityUrl(conversationRef, 'anon-map')).then(
      async (res) => {
        if (!res.ok) throw await anonRequestErrorFor(res);
        return assertWirePlan(await res.json());
      },
    );
    const evict = () => {
      // Evict only if this exact promise is still the cached one.
      if (planCache.get(cacheKey) === p) planCache.delete(cacheKey);
    };
    p.then(evict, evict);
    planCache.set(cacheKey, p);
  }
  return p;
}

// Test seam — clear the module-level cache between cases.
export function __clearAnonPlanCache(): void {
  planCache.clear();
}
