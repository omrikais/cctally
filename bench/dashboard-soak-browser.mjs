// #862 §9.1 R22: the real-browser observer of the sustained regime.
//
// It opens the dashboard on the Claude and the Codex source and the two
// conversation viewers, then reports every change of what they display: the
// Claude session row's cost, the key and cost of the one Codex session row that appeared after
// startup (the harness's new rollout), and
// the set of stimulus tokens each viewer shows. It never decides anything;
// the harness maps each observation to its stimuli. One JSON object per line
// on stdout; the harness sends {"claudeConversation": true},
// {"codexConversation": KEY} and {"stop": true}
// on stdin.
//
// #1154 §6.5: a fifth argument `diagnostic` turns on the early-viewer
// diagnostic mode (the four-argument form is unchanged). Two Claude viewers,
// 1440x900 and a 390x844 touch page, open BEFORE the transcript exists; each
// reports `viewerGate` once its detail answered 404 and the reader rendered
// "Conversation not found.". Every poll reports each viewer's reader evidence
// (`readerEvidence`: the `data-uuid` elements inside `.conv-reader-body` with
// that element's own text). On {"finalize": {"lastClaudeUuid": UUID}} it walks
// each viewer's reader top to bottom (or verifies the absent shell), checks
// the document identity and route, screenshots, captures fresh post-commit
// references at both widths, and reports `viewerFinal` per viewer and
// `observerDone`. Screenshots go to $CCTALLY_EARLY_VIEWER_SHOTS.
import { createRequire } from 'node:module';
import { join, resolve } from 'node:path';
import { createInterface } from 'node:readline';
const require = createRequire(resolve('dashboard/web/package.json'));
const { chromium } = require('@playwright/test');
const [url, claudeSession, tokenPattern, intervalText = '100', mode = ''] = process.argv.slice(2);
const interval = Number(intervalText);
if (!(interval >= 50 && interval <= 1000)) throw new Error('poll interval must be 50..1000 ms');
if (mode !== '' && mode !== 'diagnostic') throw new Error(`unknown observer mode ${mode}`);
const diagnostic = mode === 'diagnostic';
const tokenRe = new RegExp(tokenPattern, 'g');
const emit = (record) => console.log(JSON.stringify({ t: Date.now(), ...record }));
let stop = false;
let codexConversation = null;
let claudeConversation = false;
let finalizeRequest = null;
const input = createInterface({ input: process.stdin });
input.on('line', (line) => {
  const command = JSON.parse(line);
  if (command.stop === true) stop = true;
  if (typeof command.codexConversation === 'string') codexConversation = command.codexConversation;
  if (command.claudeConversation === true) claudeConversation = true;
  if (command.finalize && typeof command.finalize === 'object') finalizeRequest = command.finalize;
});
const sleep = (ms) => new Promise((done) => setTimeout(done, ms));

// ── #1154 §6.5 diagnostic mode ────────────────────────────────────────────
const GATE_MS = 60000;
const ABSENT_TEXT = 'Conversation not found.';
const READER_BODY = '.conv-reader-body';
const shotsDir = process.env.CCTALLY_EARLY_VIEWER_SHOTS || null;
const conversationRoute = (source, key) =>
  `${url}/#/conversations/source/${source}/${encodeURIComponent(key)}`;
// Each document gets its own identity token, and records every route event
// (hashchange, popstate, pushState, replaceState) with the hash it left.
const INIT_SCRIPT = `(() => {
  if (window.__evDocId) return;
  window.__evDocId = Math.random().toString(36).slice(2) + '-' + Date.now().toString(36);
  window.__evRoute = [];
  const record = (type) => window.__evRoute.push({ t: Date.now(), type, hash: location.hash });
  addEventListener('hashchange', () => record('hashchange'));
  addEventListener('popstate', () => record('popstate'));
  for (const name of ['pushState', 'replaceState']) {
    const original = history[name];
    history[name] = function (...args) {
      const result = original.apply(this, args);
      record(name);
      return result;
    };
  }
})();`;
// The selected conversation a hash names (`source/key`), or null.
const selectionOf = (hash) => {
  const route = String(hash || '').replace(/^#/, '').split('?')[0];
  const match = route.match(/^\/conversations\/source\/([^/]+)\/([^/]+)/);
  if (!match) return null;
  try { return `${match[1]}/${decodeURIComponent(match[2])}`; } catch { return `${match[1]}/${match[2]}`; }
};
// The keys a detail response delivers: Claude message UUIDs (each item's
// anchor and folded fragments), or the Codex stimulus tokens in its items.
const keysOf = (body, source) => {
  const keys = new Set();
  for (const item of (body && Array.isArray(body.items)) ? body.items : []) {
    if (source === 'claude') {
      if (item?.anchor?.uuid) keys.add(String(item.anchor.uuid));
      for (const uuid of item?.member_uuids || []) keys.add(String(uuid));
    } else {
      for (const token of JSON.stringify(item).match(new RegExp(tokenPattern, 'g')) || []) keys.add(token);
    }
  }
  return [...keys];
};
// Arm a viewer's listeners and init script before its first navigation.
const trackViewer = async (name, page, source, key) => {
  const viewer = {
    name, page, source, key, expectedSelection: `${source}/${key}`,
    detailPath: `/api/conversation/${encodeURIComponent(key)}`,
    detailStatus: null, responses: [], beforeRequests: [], navEvents: [],
    selectionChanges: [], documentChanged: false, docId: null, gateAt: null,
  };
  await page.addInitScript(INIT_SCRIPT);
  page.on('request', (request) => {
    const target = new URL(request.url());
    if (target.pathname === viewer.detailPath && target.searchParams.has('before')) {
      viewer.beforeRequests.push({ t: Date.now(), query: target.search });
    }
  });
  page.on('response', (response) => {
    const target = new URL(response.url());
    if (target.pathname !== viewer.detailPath) return;
    const entry = { t: Date.now(), status: response.status(), query: target.search, keys: null };
    if (viewer.detailStatus === null) viewer.detailStatus = entry.status;
    entry.body = response.ok()
      ? response.json().then((body) => { entry.keys = keysOf(body, source); }, () => {})
      : Promise.resolve();
    viewer.responses.push(entry);
  });
  page.on('framenavigated', (frame) => {
    if (frame !== page.mainFrame()) return;
    viewer.navEvents.push({ t: Date.now(), type: 'framenavigated', hash: new URL(frame.url()).hash });
  });
  return viewer;
};
// Gate one early viewer: its first detail answered 404 and the reader shows
// the absent shell, within GATE_MS of navigation.
const gateViewer = async (viewer, navigationStarted) => {
  let absent = false;
  let hash = '';
  while (Date.now() < navigationStarted + GATE_MS) {
    if (viewer.detailStatus !== null && viewer.detailStatus !== 404) break;
    const state = await viewer.page.evaluate((text) => ({
      absent: (document.querySelector('.conv-reader--error .conv-state-title')?.textContent || '').trim() === text,
      hash: location.hash,
    }), ABSENT_TEXT).catch(() => ({ absent: false, hash: '' }));
    absent = state.absent;
    hash = state.hash;
    if (viewer.detailStatus === 404 && absent) break;
    await sleep(100);
  }
  viewer.docId = await viewer.page.evaluate(() => window.__evDocId || null).catch(() => null);
  viewer.gateAt = Date.now();
  const ok = viewer.detailStatus === 404 && absent && viewer.docId !== null
    && selectionOf(hash) === viewer.expectedSelection;
  emit({ kind: 'viewerGate', viewer: viewer.name, ok, documentId: viewer.docId,
    status: viewer.detailStatus, seconds: (viewer.gateAt - navigationStarted) / 1000 });
  return ok;
};
// One poll of a viewer: its reader pairs, its selection and its document.
const pollViewer = async (viewer) => {
  const state = await viewer.page.evaluate((body) => ({
    pairs: [...document.querySelectorAll(`${body} [data-uuid]`)]
      .map((element) => [element.getAttribute('data-uuid'), (element.innerText || '').slice(0, 2000)]),
    hash: location.hash,
    docId: window.__evDocId || null,
  }), READER_BODY).catch(() => null);
  if (state === null) return null;
  if (viewer.docId !== null && state.docId !== viewer.docId) viewer.documentChanged = true;
  if (selectionOf(state.hash) !== viewer.expectedSelection) {
    const previous = viewer.selectionChanges[viewer.selectionChanges.length - 1];
    if (!previous || previous.hash !== state.hash) {
      viewer.selectionChanges.push({ t: Date.now(), type: 'poll', hash: state.hash });
    }
  }
  return state.pairs.sort((a, b) => (a[0] < b[0] ? -1 : a[0] > b[0] ? 1 : 0));
};
// The geometry-and-range settle of dashboard/web/e2e/utils.ts settleScroller:
// scrollTop, scrollHeight and the mounted item range stable for `frames`
// consecutive animation frames, within `budgetMs`. Resolves true or false.
const settle = (page, frames = 5, budgetMs = 8000) => page.evaluate(({ body, frames, budgetMs }) => {
  const scroller = document.querySelector(body);
  if (!scroller) return false;
  const start = performance.now();
  const snap = () => {
    const items = Array.from(document.querySelectorAll('.conv-reader-item[data-item-index]'))
      .map((element) => Number(element.getAttribute('data-item-index'))).filter(Number.isFinite);
    return {
      top: Math.round(scroller.scrollTop),
      h: Math.round(scroller.scrollHeight),
      first: items.length ? Math.min(...items) : null,
      last: items.length ? Math.max(...items) : null,
    };
  };
  return new Promise((done) => {
    let previous = snap();
    let stable = 0;
    const tick = () => {
      if (performance.now() - start > budgetMs) { done(false); return; }
      const current = snap();
      const same = current.top === previous.top && current.h === previous.h
        && current.first === previous.first && current.last === previous.last;
      stable = same ? stable + 1 : 0;
      previous = current;
      if (stable >= frames) { done(true); return; }
      requestAnimationFrame(tick);
    };
    requestAnimationFrame(tick);
  });
}, { body: READER_BODY, frames, budgetMs }).catch(() => false);
const scrollerState = (page) => page.evaluate((body) => {
  const scroller = document.querySelector(body);
  if (!scroller) return null;
  return {
    top: scroller.scrollTop, height: scroller.scrollHeight, client: scroller.clientHeight,
    pairs: [...scroller.querySelectorAll('[data-uuid]')]
      .map((element) => [element.getAttribute('data-uuid'), (element.innerText || '').slice(0, 2000)]),
  };
}, READER_BODY);
// Walk the reader top to bottom in half-viewport steps; each step settles
// and its mounted UUIDs overlap the previous step's, until the bottom.
const walkReader = async (page) => {
  const final = new Map();
  await page.evaluate((body) => { const scroller = document.querySelector(body); if (scroller) scroller.scrollTop = 0; }, READER_BODY);
  if (!await settle(page)) return { complete: false, reason: 'did not settle at the top', final };
  let previous = null;
  for (let step = 0; step < 400; step += 1) {
    const state = await scrollerState(page);
    if (state === null) return { complete: false, reason: 'the reader body vanished', final };
    const uuids = new Set(state.pairs.map((pair) => pair[0]));
    if (previous !== null && ![...uuids].some((uuid) => previous.has(uuid))) {
      return { complete: false, reason: `step ${step}: mounted ranges do not overlap`, final };
    }
    for (const [uuid, text] of state.pairs) final.set(uuid, text);
    if (state.top + state.client >= state.height - 2) return { complete: true, steps: step + 1, final };
    const by = Math.max(1, Math.floor(state.client / 2));
    await page.evaluate(({ body, by }) => { document.querySelector(body).scrollTop += by; }, { body: READER_BODY, by });
    if (!await settle(page)) return { complete: false, reason: `step ${step}: did not settle`, final };
    const moved = await page.evaluate((body) => document.querySelector(body)?.scrollTop ?? -1, READER_BODY);
    if (!(moved > state.top)) return { complete: false, reason: `step ${step}: the scroll did not advance`, final };
    previous = uuids;
  }
  return { complete: false, reason: 'step budget exhausted', final };
};
// The persistent absent shell: no reader body and the absent text, three
// reads half a second apart.
const verifyAbsent = async (page) => {
  for (let read = 0; read < 3; read += 1) {
    if (read) await sleep(500);
    const state = await page.evaluate(({ body, text }) => ({
      body: !!document.querySelector(body),
      absent: (document.querySelector('.conv-reader--error .conv-state-title')?.textContent || '').trim() === text,
    }), { body: READER_BODY, text: ABSENT_TEXT });
    if (state.body || !state.absent) return false;
  }
  return true;
};
const routeChangesOf = (viewer, routeEvents) => [...routeEvents, ...viewer.navEvents]
  .filter((event) => event.t >= viewer.gateAt && selectionOf(event.hash) !== viewer.expectedSelection)
  .concat(viewer.selectionChanges.filter((event) => event.t >= viewer.gateAt))
  .sort((a, b) => a.t - b.t);
const screenshot = async (page, name) => {
  if (!shotsDir) return null;
  const file = join(shotsDir, `${name}.png`);
  await page.screenshot({ path: file });
  return file;
};
const finalKeysOf = (viewer, final) => (viewer.source === 'claude'
  ? [...final.keys()]
  : [...new Set([...final.values()].flatMap((text) => text.match(new RegExp(tokenPattern, 'g')) || []))]);
const finalizeViewer = async (viewer) => {
  const record = { kind: 'viewerFinal', viewer: viewer.name, outcome: 'incomplete', finalMessages: [],
    walkRepair: { repaired: false, beforeRequests: 0, deliveredDuringWalk: [], undelivered: [] },
    documentStable: false, routeChanges: [], screenshot: null, documentId: viewer.docId,
    detailStatus: viewer.detailStatus };
  try {
    const { page } = viewer;
    const identity = () => page.evaluate(() => ({ docId: window.__evDocId || null, route: window.__evRoute || [] }));
    const before = await identity();
    const mounted = await page.evaluate((body) => !!document.querySelector(body), READER_BODY);
    const walkStart = Date.now();
    let walk = null;
    let absent = false;
    if (mounted) walk = await walkReader(page);
    else absent = await verifyAbsent(page);
    const after = await identity();
    record.routeChanges = routeChangesOf(viewer, after.route);
    record.documentStable = viewer.docId !== null && before.docId === viewer.docId
      && after.docId === viewer.docId && !viewer.documentChanged;
    if (walk !== null) {
      record.finalMessages = [...walk.final.entries()];
      record.walk = { complete: walk.complete, steps: walk.steps ?? null, reason: walk.reason ?? null };
      await Promise.all(viewer.responses.map((response) => response.body));
      const firstDelivery = new Map();
      for (const response of [...viewer.responses].sort((a, b) => a.t - b.t)) {
        for (const key of response.keys || []) if (!firstDelivery.has(key)) firstDelivery.set(key, response.t);
      }
      const keys = finalKeysOf(viewer, walk.final);
      const deliveredDuringWalk = keys.filter((key) => firstDelivery.has(key) && firstDelivery.get(key) >= walkStart);
      const beforeRequests = viewer.beforeRequests.filter((request) => request.t >= walkStart).length;
      record.walkRepair = {
        repaired: deliveredDuringWalk.length > 0 || beforeRequests > 0,
        beforeRequests, deliveredDuringWalk,
        undelivered: keys.filter((key) => !firstDelivery.has(key)),
        responses: viewer.responses.length,
        responsesDuringWalk: viewer.responses.filter((response) => response.t >= walkStart).length,
      };
      record.outcome = walk.complete ? 'traversed' : 'incomplete';
    } else {
      record.outcome = absent && record.documentStable ? 'absentVerified' : 'incomplete';
    }
    record.screenshot = await screenshot(page, `early-${viewer.name}`);
  } catch (error) {
    record.error = String(error).slice(0, 500);
  }
  emit(record);
};
// A fresh post-commit reference page: open, move to the bottom, settle, and
// verify the last committed message's UUID and text on one element.
const referenceCapture = async (context, viewport, lastUuid) => {
  const result = { viewport, verified: false, screenshot: null };
  const page = await context.newPage();
  try {
    await page.goto(conversationRoute('claude', claudeSession));
    await page.locator(READER_BODY).waitFor({ state: 'attached', timeout: 30000 });
    for (let attempt = 0; attempt < 30; attempt += 1) {
      await page.evaluate((body) => { const scroller = document.querySelector(body); if (scroller) scroller.scrollTop = scroller.scrollHeight; }, READER_BODY);
      const settled = await settle(page);
      const state = await scrollerState(page);
      if (settled && state && state.top + state.client >= state.height - 2) break;
    }
    const token = lastUuid.replace(/-[ua]$/, '');
    const needle = lastUuid.endsWith('-a') ? `ack ${token}` : token;
    result.verified = lastUuid !== '' && await page.evaluate(({ body, uuid, needle }) => {
      const element = document.querySelector(`${body} [data-uuid="${CSS.escape(uuid)}"]`);
      return !!element && (element.innerText || '').includes(needle);
    }, { body: READER_BODY, uuid: lastUuid, needle });
    result.screenshot = await screenshot(page, `reference-claude-${viewport}`);
  } catch (error) {
    result.error = String(error).slice(0, 500);
  } finally {
    await page.close().catch(() => {});
  }
  return result;
};
emit({ kind: 'stage', stage: 'launching' });
const browser = await chromium.launch();
try {
  const context = await browser.newContext({ viewport: { width: 1440, height: 900 } });
  const claude = await context.newPage();
  await claude.goto(url);
  const codex = await context.newPage();
  await codex.goto(url);
  emit({ kind: 'stage', stage: 'claude page loaded' });
  await codex.locator('.source-switcher [data-source="codex"]').click();
  // The corpus may show no Codex session row yet (its sessions can sit
  // outside the panel's window); the harness's rollout is new either way, so
  // its row is the one key absent from whatever is shown now.
  await codex.locator('tr[data-detail-source="codex"]').first()
    .waitFor({ state: 'visible', timeout: 30000 }).catch(() => null);
  const initialCodexKeys = new Set(await codex.locator('tr[data-detail-source="codex"]')
    .evaluateAll((rows) => rows.map((row) => row.getAttribute('data-detail-key'))));
  emit({ kind: 'stage', stage: `codex rows at start: ${initialCodexKeys.size}` });
  // Each viewer opens once its conversation has a durable row, as a reader
  // opens an existing conversation; live tail carries every later stimulus.
  let claudeViewer = null;
  let codexViewer = null;
  emit({ kind: 'ready', browser: browser.version() });
  // #1154 diagnostic: both early Claude viewers, pre-created with their
  // listeners armed, navigate together before the transcript exists.
  const tracked = [];
  let phoneContext = null;
  if (diagnostic) {
    phoneContext = await browser.newContext({
      viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true });
    const desk = await trackViewer('claude-1440', await context.newPage(), 'claude', claudeSession);
    const phone = await trackViewer('claude-390', await phoneContext.newPage(), 'claude', claudeSession);
    const target = conversationRoute('claude', claudeSession);
    const navigationStarted = Date.now();
    await Promise.all([desk.page.goto(target), phone.page.goto(target)]);
    claudeViewer = desk.page;
    emit({ kind: 'claudeViewerOpened', key: claudeSession });
    tracked.push(desk, phone);
    await Promise.all([gateViewer(desk, navigationStarted), gateViewer(phone, navigationStarted)]);
  }
  let finalized = false;
  const last = {};
  const changed = (kind, value) => {
    const text = JSON.stringify(value);
    if (last[kind] === text) return false;
    last[kind] = text;
    return true;
  };
  const tokensOf = async (page) => {
    const text = await page.evaluate(() => document.body.innerText);
    return [...new Set(text.match(tokenRe) || [])].sort();
  };
  while (!stop) {
    const started = Date.now();
    if (diagnostic && finalizeRequest !== null && !finalized) {
      finalized = true;
      const lastUuid = String(finalizeRequest.lastClaudeUuid || '');
      for (const viewer of tracked) await finalizeViewer(viewer);
      const references = [
        await referenceCapture(context, '1440x900', lastUuid),
        await referenceCapture(phoneContext, '390x844', lastUuid),
      ];
      emit({ kind: 'observerDone', references });
    }
    if (finalized) {
      await sleep(interval);
      continue;
    }
    const claudeCell = claude.locator(
      `tr[data-detail-source="claude"][data-detail-key="${claudeSession}"] td.cost`);
    if (await claudeCell.count()) {
      const value = (await claudeCell.first().innerText()).trim();
      if (changed('claudeCost', value)) emit({ kind: 'claudeCost', value });
    }
    const fresh = await codex.locator('tr[data-detail-source="codex"]').evaluateAll(
      (rows, known) => rows
        .filter((row) => !known.includes(row.getAttribute('data-detail-key')))
        .map((row) => [row.getAttribute('data-detail-key'),
          (row.querySelector('td.cost')?.innerText || '').trim()]),
      [...initialCodexKeys]);
    if (fresh.length === 1) {
      const [key, value] = fresh[0];
      if (changed('codexCost', [key, value])) emit({ kind: 'codexCost', key, value });
    } else if (fresh.length > 1 && changed('codexAmbiguous', fresh.length)) {
      emit({ kind: 'codexAmbiguous', rows: fresh.length });
    }
    if (!diagnostic && claudeConversation && claudeViewer === null) {
      claudeViewer = await context.newPage();
      await claudeViewer.goto(`${url}/#/conversations/source/claude/${encodeURIComponent(claudeSession)}`);
      emit({ kind: 'claudeViewerOpened', key: claudeSession });
    }
    if (claudeViewer !== null) {
      const claudeTokens = await tokensOf(claudeViewer);
      if (changed('claudeTokens', claudeTokens)) emit({ kind: 'claudeTokens', tokens: claudeTokens });
    }
    if (codexConversation !== null && codexViewer === null) {
      codexViewer = await context.newPage();
      // #1154 diagnostic: the Codex control keeps its post-commit open, with
      // its listeners armed first; its document and route count from here.
      const control = diagnostic
        ? await trackViewer('codex', codexViewer, 'codex', codexConversation) : null;
      await codexViewer.goto(`${url}/#/conversations/source/codex/${encodeURIComponent(codexConversation)}`);
      emit({ kind: 'codexViewerOpened', key: codexConversation });
      if (control !== null) {
        control.docId = await codexViewer.evaluate(() => window.__evDocId || null).catch(() => null);
        control.gateAt = Date.now();
        tracked.push(control);
      }
    }
    for (const viewer of tracked) {
      const pairs = await pollViewer(viewer);
      if (pairs !== null && changed(`reader:${viewer.name}`, pairs)) {
        emit({ kind: 'readerEvidence', viewer: viewer.name, pairs });
      }
    }
    if (codexViewer !== null) {
      const codexTokens = await tokensOf(codexViewer);
      if (changed('codexTokens', codexTokens)) emit({ kind: 'codexTokens', tokens: codexTokens });
    }
    const spent = Date.now() - started;
    await new Promise((done) => setTimeout(done, Math.max(0, interval - spent)));
  }
  emit({ kind: 'stopped' });
} finally {
  input.close();
  await browser.close();
}
