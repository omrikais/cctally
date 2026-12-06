import { expect, test, type APIRequestContext, type Browser, type BrowserContext, type Page } from '@playwright/test';
import { execFileSync, spawn, type ChildProcess } from 'node:child_process';
import { randomUUID } from 'node:crypto';
import { appendFileSync, mkdirSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { READER_BODY, settleScroller } from './utils';

// #1154 (spec §8.4) — a conversation opened BEFORE its transcript exists must
// show every later message, in a real browser, with no reload. Detects: an
// early-opened viewer stranded on "Conversation not found." (no absence retry),
// a native reconnect or a refused stream that never catches up, and an
// account-scoped stream whose `tail` a race suppressed.
//
// The spec owns its dashboard: a sync-enabled `cctally dashboard` in its own
// process group, on an OS-assigned loopback port read from its banner, over
// fresh data, Claude and Codex roots under the run's temp directory, with the
// isolation variables of e2e/serve.sh (no CCTALLY_AS_OF) and telemetry off.
// The shared serve.sh fixture server is not used.
//
// RED on 2bfd93ff3: each case fails at its FIRST message, after the test's own
// request context has confirmed that the detail route returns that message.

const HERE = dirname(fileURLToPath(import.meta.url));
const REPO_ROOT = resolve(HERE, '../../..');
const CCTALLY = resolve(REPO_ROOT, 'bin/cctally');
const PROJECT_DIR = '-synthetic-early-viewer';
const MESSAGE_COUNT = 6; // the first message plus five appends
const DESKTOP = { width: 1440, height: 900 };
const PHONE = { width: 390, height: 844 };
const ABSENT_TEXT = 'Conversation not found.';

interface Dashboard {
  child: ChildProcess;
  origin: string;
  scratch: string;
  claudeRoot: string;
  output: () => string;
}

let dashboard: Dashboard | null = null;

// Everything teardown needs, registered as soon as the scratch tree exists, so
// a bind timeout or a spawn error still removes it and stops the group.
interface Started { child: ChildProcess | null; scratch: string; stopped: boolean }
let started: Started | null = null;

function isolatedEnv(scratch: string): NodeJS.ProcessEnv {
  const env: NodeJS.ProcessEnv = {
    ...process.env,
    CCTALLY_DATA_DIR: join(scratch, 'data'),
    CLAUDE_CONFIG_DIR: join(scratch, 'claude'),
    CODEX_HOME: join(scratch, 'codex-main'),
    CCTALLY_DISABLE_DEV_AUTODETECT: '1',
    CCTALLY_DISABLE_TELEMETRY: '1',
    CCTALLY_TEST_CONVERSATION_RETENTION_DEFAULT_OFF: '1',
  };
  // Current retention, windows and freshness: no fixture clock.
  delete env.CCTALLY_AS_OF;
  return env;
}

async function startDashboard(): Promise<Dashboard> {
  const scratch = mkdtempSync(join(tmpdir(), 'cctally-e2e-early-open-'));
  const s: Started = { child: null, scratch, stopped: false };
  started = s;
  try {
    return await bindDashboard(s);
  } catch (error) {
    await teardown(s);
    throw error;
  }
}

async function bindDashboard(s: Started): Promise<Dashboard> {
  const { scratch } = s;
  const env = isolatedEnv(scratch);
  const claudeRoot = join(scratch, 'claude');
  mkdirSync(join(claudeRoot, 'projects', PROJECT_DIR), { recursive: true });
  mkdirSync(join(scratch, 'codex-main', 'sessions'), { recursive: true });
  mkdirSync(join(scratch, 'data'), { recursive: true });
  // Offline: the update check reads config, not the environment (serve.sh step 5).
  execFileSync(CCTALLY, ['config', 'set', 'update.check.enabled', 'false'], { env, stdio: 'ignore' });

  const child = spawn(CCTALLY, [
    'dashboard', '--port', '0', '--host', '127.0.0.1', '--no-browser',
  ], { env, detached: true, stdio: ['ignore', 'pipe', 'pipe'] });
  s.child = child;
  let output = '';
  const port = await new Promise<number>((resolvePort, reject) => {
    const timeout = setTimeout(
      () => reject(new Error(`early-open dashboard did not bind:\n${output}`)), 120_000);
    const inspect = (chunk: Buffer) => {
      output += chunk.toString('utf8');
      const match = output.match(/dashboard: serving http:\/\/(?:localhost|127\.0\.0\.1):(\d+)/);
      if (match) {
        clearTimeout(timeout);
        resolvePort(Number(match[1]));
      }
    };
    child.stdout?.on('data', inspect);
    child.stderr?.on('data', inspect);
    child.once('error', (error) => { clearTimeout(timeout); reject(error); });
    child.once('exit', (code) => {
      clearTimeout(timeout);
      reject(new Error(`early-open dashboard exited early (${code}):\n${output}`));
    });
  });
  return { child, origin: `http://127.0.0.1:${port}`, scratch, claudeRoot, output: () => output };
}

// The group leader has not been reaped yet. Node reaps a child only on an
// event-loop turn, so a synchronous check followed by a signal cannot race it.
function leaderAlive(child: ChildProcess): boolean {
  return child.pid !== undefined && child.exitCode === null && child.signalCode === null;
}

const delay = (ms: number) => new Promise<void>((resolveDelay) => setTimeout(resolveDelay, ms));

// Idempotent, and safe on every path (a bind timeout, a spawn error, a
// finished run): SIGTERM the process group, then SIGKILL it if the leader has
// not exited within the bound, then remove the scratch tree. A group signal is
// sent only while the leader is unreaped: once it is reaped its ID may be
// reused, so it is never signalled again.
async function teardown(s: Started): Promise<void> {
  if (s.stopped) return;
  s.stopped = true;
  const { child } = s;
  if (child && leaderAlive(child)) {
    const exited = new Promise<void>((resolveExit) => child.once('exit', () => resolveExit()));
    const signalGroup = (signal: NodeJS.Signals) => {
      if (!leaderAlive(child)) return;
      try { process.kill(-child.pid!, signal); } catch { /* group already gone */ }
    };
    signalGroup('SIGTERM');
    const timedOut = await Promise.race([exited.then(() => false), delay(15_000).then(() => true)]);
    if (timedOut) {
      signalGroup('SIGKILL');
      await Promise.race([exited, delay(15_000)]);
    }
  }
  rmSync(s.scratch, { recursive: true, force: true });
}

test.describe.configure({ mode: 'serial' });

test.beforeAll(async () => {
  test.setTimeout(150_000);
  dashboard = await startDashboard();
});

test.afterAll(async () => {
  const s = started;
  started = null;
  dashboard = null;
  if (s) await teardown(s);
});

interface Message { uuid: string; text: string; kind: 'user' | 'assistant'; second: number }

// User and assistant messages alternate, with fixed ascending UTC timestamps.
function messagesFor(tag: string, baseSecond: number): Message[] {
  return Array.from({ length: MESSAGE_COUNT }, (_, i): Message => {
    const kind = i % 2 === 0 ? 'user' : 'assistant';
    return {
      uuid: `early-${tag}-${String(i).padStart(2, '0')}`,
      text: kind === 'user' ? `early prompt ${tag} ${i}` : `early reply ${tag} ${i}`,
      kind,
      second: baseSecond + i,
    };
  });
}

function recordFor(sid: string, messages: Message[], i: number): string {
  const m = messages[i];
  const timestamp = new Date(Date.UTC(2026, 10, 30, 12, 0, 0) + m.second * 1000).toISOString();
  const common = {
    uuid: m.uuid,
    parentUuid: i === 0 ? null : messages[i - 1].uuid,
    sessionId: sid,
    timestamp,
    cwd: '/synthetic/early-viewer',
    gitBranch: 'main',
  };
  const row = m.kind === 'user'
    ? { type: 'user', ...common, message: { role: 'user', content: m.text } }
    : {
        type: 'assistant', ...common, requestId: `request-${m.uuid}`,
        message: {
          id: `message-${m.uuid}`, role: 'assistant', model: 'claude-sonnet-4-5-20250929',
          content: [{ type: 'text', text: m.text }],
          usage: { input_tokens: 10, output_tokens: 2, cache_read_input_tokens: 0, cache_creation_input_tokens: 0 },
        },
      };
  return JSON.stringify(row) + '\n';
}

// Records every per-conversation EventSource the page creates and the frames
// it receives, so the replacement and its `baselined` are observable.
const EVENT_SOURCE_WRAPPER = `(() => {
  const Original = window.EventSource;
  if (!Original || window.__esLog) return;
  window.__esLog = [];
  class Recorded extends Original {
    constructor(url, init) {
      super(url, init);
      const record = { url: new URL(String(url), location.href).href, events: [] };
      window.__esLog.push(record);
      for (const name of ['open', 'ready', 'baselined', 'tail', 'error']) {
        this.addEventListener(name, () => record.events.push(name));
      }
    }
  }
  window.EventSource = Recorded;
})();`;

// Records every navigation the document sees (hash changes, history
// traversal, and Navigation API navigations where the browser has it), so a
// case can require that none occurred after its initial open.
const NAVIGATION_RECORDER = `(() => {
  if (window.__navLog) return;
  window.__navLog = [];
  const record = (type) => window.__navLog.push({ type, href: location.href });
  addEventListener('hashchange', () => record('hashchange'));
  addEventListener('popstate', () => record('popstate'));
  if (window.navigation) window.navigation.addEventListener('navigate', (e) => record('navigate:' + e.navigationType));
})();`;

interface Viewer {
  name: string;
  context: BrowserContext;
  page: Page;
  beforeRequests: string[];
  responses: { url: string; status: number }[];
  documentToken: string;
  navigationsAtOpen: number;
}

async function openViewer(browser: Browser, name: string, route: string, phone: boolean, sid: string): Promise<Viewer> {
  const context = await browser.newContext(phone
    ? { viewport: PHONE, isMobile: true, hasTouch: true }
    : { viewport: DESKTOP });
  if (!phone) await context.addInitScript(() => localStorage.setItem('cctally.conv.outlineOpen', 'true'));
  await context.addInitScript(EVENT_SOURCE_WRAPPER);
  await context.addInitScript(NAVIGATION_RECORDER);
  const page = await context.newPage();
  const viewer: Viewer = {
    name, context, page, beforeRequests: [], responses: [], documentToken: '', navigationsAtOpen: 0,
  };
  const entity = `/api/conversation/${encodeURIComponent(sid)}`;
  page.on('request', (request) => {
    const url = new URL(request.url());
    if (url.pathname === entity && url.searchParams.has('before')) viewer.beforeRequests.push(request.url());
  });
  page.on('response', (response) => {
    const url = new URL(response.url());
    if (!url.pathname.startsWith(entity)) return;
    viewer.responses.push({ url: response.url(), status: response.status() });
  });
  await page.goto(`${dashboard!.origin}/${route}`);
  viewer.documentToken = await page.evaluate(() => {
    const w = window as unknown as { __docToken?: string };
    w.__docToken = Math.random().toString(36).slice(2);
    return w.__docToken;
  });
  return viewer;
}

async function navigations(viewer: Viewer): Promise<{ type: string; href: string }[]> {
  return viewer.page.evaluate(() => (window as unknown as { __navLog?: { type: string; href: string }[] }).__navLog ?? []);
}

async function sameDocument(viewer: Viewer): Promise<void> {
  const token = await viewer.page.evaluate(() => (window as unknown as { __docToken?: string }).__docToken ?? '');
  expect(token, `${viewer.name}: the document was never reloaded or replaced`).toBe(viewer.documentToken);
}

async function noNavigationSinceOpen(viewer: Viewer): Promise<void> {
  const after = (await navigations(viewer)).slice(viewer.navigationsAtOpen);
  expect(after, `${viewer.name}: no navigation after the initial open`).toEqual([]);
}

const itemSel = (uuid: string) => `${READER_BODY} [data-uuid="${uuid}"]`;

async function expectMessage(viewer: Viewer, m: Message, timeout: number): Promise<void> {
  // The UUID and its text on the SAME element: a rail title, an outline label
  // or an empty card cannot match.
  await expect(viewer.page.locator(itemSel(m.uuid)), `${viewer.name}: ${m.uuid} renders with its text`)
    .toContainText(m.text, { timeout });
}

async function confirmCommitted(request: APIRequestContext, detailUrl: string, uuid: string): Promise<void> {
  await expect.poll(async () => {
    const response = await request.get(detailUrl);
    return response.status() === 200 && (await response.text()).includes(uuid);
  }, { message: `the detail route returns ${uuid} (committed)`, timeout: 90_000, intervals: [500, 1000, 2000] }).toBe(true);
}

// Final traversal: walk the reader body top to bottom in overlapping steps,
// settling at each, and collect the (uuid, text) pairs. The walk-repair rule
// (spec §6.5): a `before=` request during the walk means scrolling repaired
// the window, and the traversal fails. (Every message was already shown before
// the walk, so none can be first delivered during it.)
async function finalTraversal(viewer: Viewer, messages: Message[]): Promise<void> {
  const { page } = viewer;
  await sameDocument(viewer);
  const beforeAtStart = viewer.beforeRequests.length;
  const found = new Map<string, string>();
  await page.locator(READER_BODY).evaluate((el) => { el.scrollTop = 0; });
  await settleScroller(page);
  let previous: [number, number] | null = null;
  for (let step = 0; step < 200; step++) {
    const snap = await page.locator(READER_BODY).evaluate((el) => {
      const pairs = Array.from(el.querySelectorAll('[data-uuid]'))
        .map((node) => [node.getAttribute('data-uuid') ?? '', node.textContent ?? ''] as [string, string]);
      const indices = Array.from(el.querySelectorAll('.conv-reader-item[data-item-index]'))
        .map((node) => Number(node.getAttribute('data-item-index'))).filter(Number.isFinite);
      return {
        pairs,
        range: indices.length ? [Math.min(...indices), Math.max(...indices)] as [number, number] : null,
        atBottom: el.scrollTop + el.clientHeight >= el.scrollHeight - 2,
      };
    });
    for (const [uuid, text] of snap.pairs) if (uuid) found.set(uuid, (found.get(uuid) ?? '') + text);
    if (previous && snap.range) {
      expect(snap.range[0] <= previous[1] + 1 && snap.range[1] >= previous[0],
        `${viewer.name}: overlapping mounted ranges across walk steps`).toBe(true);
    }
    if (snap.range) previous = snap.range;
    if (snap.atBottom) break;
    await page.locator(READER_BODY).evaluate((el) => { el.scrollTop += Math.max(100, el.clientHeight * 0.6); });
    await settleScroller(page);
  }
  const atBottom = await page.locator(READER_BODY).evaluate((el) => el.scrollTop + el.clientHeight >= el.scrollHeight - 2);
  expect(atBottom, `${viewer.name}: the walk reached the bottom`).toBe(true);
  expect(viewer.beforeRequests.length - beforeAtStart, `${viewer.name}: the walk made no before= page request`).toBe(0);
  for (const m of messages) {
    expect(found.get(m.uuid) ?? '', `${viewer.name}: ${m.uuid} is in the final set with its text`).toContain(m.text);
  }
  await sameDocument(viewer);
  await noNavigationSinceOpen(viewer);
}

async function runEarlyCase(
  browser: Browser, request: APIRequestContext,
  opts: { tag: string; baseSecond: number; account?: string; phone: boolean },
): Promise<Viewer[]> {
  const d = dashboard!;
  const sid = randomUUID();
  const messages = messagesFor(opts.tag, opts.baseSecond);
  const query = opts.account ? `?account=${encodeURIComponent(opts.account)}` : '';
  const route = `#/conversations/source/claude/${sid}${query}`;
  const viewers = [await openViewer(browser, `${opts.tag} 1440x900`, route, false, sid)];
  if (opts.phone) viewers.push(await openViewer(browser, `${opts.tag} 390x844 touch`, route, true, sid));

  // Absent shell first: the conversation does not exist yet. The initial open
  // ends here; from now on the document must see no navigation at all.
  for (const v of viewers) {
    await expect(v.page.getByText(ABSENT_TEXT), `${v.name}: the absent shell`).toBeVisible({ timeout: 90_000 });
    v.navigationsAtOpen = (await navigations(v)).length;
  }

  const file = join(d.claudeRoot, 'projects', PROJECT_DIR, `${sid}.jsonl`);
  const accountParam = opts.account ? `&account=${encodeURIComponent(opts.account)}` : '';
  const detailUrl = `${d.origin}/api/conversation/${encodeURIComponent(sid)}?tail=1&limit=500${accountParam}`;
  writeFileSync(file, recordFor(sid, messages, 0));
  // Confirm the first commit through the test's own request context before
  // any first-message failure is attributed to the viewer.
  await confirmCommitted(request, detailUrl, messages[0].uuid);
  for (const v of viewers) await expectMessage(v, messages[0], 45_000);

  for (let i = 1; i < messages.length; i++) {
    appendFileSync(file, recordFor(sid, messages, i));
    for (const v of viewers) await expectMessage(v, messages[i], 45_000);
  }

  for (const v of viewers) await finalTraversal(v, messages);

  // The desktop outline lists every user prompt.
  const outline = viewers[0].page.getByRole('navigation', { name: 'Session outline' });
  for (const m of messages.filter((x) => x.kind === 'user')) {
    await expect(outline, `${viewers[0].name}: the outline lists ${m.uuid}`).toContainText(m.text, { timeout: 30_000 });
  }
  return viewers;
}

test('an early-opened viewer shows every later message (bare route, desktop and touch)', async ({ browser, request }) => {
  test.setTimeout(240_000);
  const viewers = await runEarlyCase(browser, request, { tag: 'bare', baseSecond: 0, phone: true });
  for (const v of viewers) await v.context.close();
});

test('an early-opened account-scoped viewer replaces its refused stream and shows every later message', async ({ browser, request }) => {
  test.setTimeout(240_000);
  const [viewer] = await runEarlyCase(browser, request, { tag: 'scoped', baseSecond: 100, account: 'unattributed', phone: false });
  // The scoped stream refused the absent conversation before headers (404),
  // then a same-scope replacement answered 200 and delivered `baselined`.
  const events = viewer.responses.filter((r) => new URL(r.url).pathname.endsWith('/events'));
  const scoped = events.filter((r) => new URL(r.url).searchParams.get('account') === 'unattributed');
  expect(scoped.length, 'every /events request carried the account scope').toBe(events.length);
  const refusedAt = scoped.findIndex((r) => r.status === 404);
  expect(refusedAt, 'the scoped /events request answered 404 while the conversation was absent').toBeGreaterThanOrEqual(0);
  expect(scoped.slice(refusedAt + 1).some((r) => r.status === 200),
    'a same-scope replacement answered 200 after the refusal').toBe(true);
  const log = await viewer.page.evaluate(() => (window as unknown as { __esLog: { url: string; events: string[] }[] }).__esLog
    .filter((r) => r.url.includes('/api/conversation/') && r.url.includes('/events')));
  expect(log.length, 'the refused source and its replacement').toBeGreaterThanOrEqual(2);
  expect(log[0].events, 'the first source was refused before `ready`').not.toContain('ready');
  const replacement = log.slice(1).find((r) => r.events.includes('ready'));
  expect(replacement, 'a replacement source received `ready`').toBeTruthy();
  expect(replacement!.url, 'the replacement kept the account scope').toBe(log[0].url);
  expect(replacement!.events, 'the replacement received `baselined`').toContain('baselined');
  await viewer.context.close();
});
