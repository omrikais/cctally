import { test, expect } from '@playwright/test';
import {
  loadManifest, openConversation, settleScroller, scrollerMetrics,
  turnVisibleInReader, appendLiveTurn, READER_BODY, AT_BOTTOM_SLACK,
} from './utils';

// Scenario 1 (spec §4.1 + §5) — the #217/#285 open-position contract, restored by
// B1 (#281 S5). ONE scenario, both halves: a MULTI-PAGE tail open lands at the
// BOTTOM (final turn visible, live-tail engaged); a SINGLE-PAGE conversation opens
// at the TOP (reads from the start).
//
// The single-page-top half is the B1 fix's e2e guard. At HEAD (pre-fix, tracked as
// issue #285) react-virtuoso 4.18.7's raw-truthy `followOutput` prop installs a
// resize-autoscroll-to-LAST watcher that pulls even single-page opens to the
// bottom, so the openScrollIntent 'top' lander's scrollToIndex({index:0}) is
// inert. B1 passes the LITERAL `followOutput={false}` prop while the machine's
// follow-suspension is active (a 'top' landing), which uninstalls that watcher so
// the top landing sticks. RED against the pre-fix bundle: the single-page open
// lands at the bottom (scrollTop large, the first turn off-screen).
const m = loadManifest();

test('open-position contract: multi-page opens at the bottom, single-page opens at the top (#285 B1)', async ({ page }) => {
  // ── (A) multi-page tail open → BOTTOM (unchanged guarantee) ────────────────
  await openConversation(page, m.long_session_id);
  await expect(page.locator(READER_BODY)).toBeVisible();
  await settleScroller(page);

  const long = await scrollerMetrics(page);
  // Genuinely overflowing (else "at bottom" is vacuous).
  expect(long.height - long.client).toBeGreaterThan(1000);
  // Parked at the tail (the scrollHeight estimate is accurate at the bottom).
  expect(long.gap).toBeLessThan(AT_BOTTOM_SLACK);
  expect(long.top).toBeGreaterThan(long.height - long.client - AT_BOTTOM_SLACK);
  // The conversation's FINAL turn is mounted and visible — the load-bearing
  // "opened at the bottom, showing the end" guarantee.
  expect(await turnVisibleInReader(page, m.long_last_uuid),
    'multi-page: the final turn is visible at the bottom').toBe(true);

  // ── (B) single-page open → TOP (the B1 fix; RED at pre-fix HEAD) ───────────
  await openConversation(page, m.single_page_session_id);
  await expect(page.locator(READER_BODY)).toBeVisible();
  await settleScroller(page);

  const single = await scrollerMetrics(page);
  // Non-vacuity: the single page genuinely overflows the scroller, so "at the
  // top" is meaningfully distinct from "at the bottom" (else scrollTop 0 == bottom).
  expect(single.height - single.client, 'the single page overflows the viewport').toBeGreaterThan(200);
  // Parked at the TOP (the openScrollIntent 'top' landing stuck). RED at HEAD:
  // the raw-truthy followOutput watcher pulls this to the bottom (scrollTop large).
  expect(single.top, 'the single-page open is parked at the top').toBeLessThanOrEqual(4);
  // …and the FIRST turn is visible in the viewport (reads from the start).
  expect(await turnVisibleInReader(page, m.single_first_uuid),
    'single-page: the first turn is visible at the top').toBe(true);
});

const VIEWPORTS = [{ width: 1440, height: 900 }, { width: 390, height: 844 }];

// #1194 — a turn that arrives WHILE a short live conversation opens. The first
// detail response is held until the server already serves the new turn, so the
// reader's post-load tail poll is what delivers it. That poll then answers with a
// simulated network latency that lands it inside the opening layout: after
// react-virtuoso's first at-bottom report (~50 ms), before its opening scroll is
// over (~150 ms). RED on the pre-#1194 bundle: that append was followed to the end.
const POLL_LATENCY_MS = 80;

for (const viewport of VIEWPORTS) {
  test(`a single-page live conversation stays at the top when a turn arrives during the open at ${viewport.width}px (#1194)`, async ({ browser, baseURL }) => {
    const context = await browser.newContext({ viewport, baseURL });
    const page = await context.newPage();
    let opened = 0;
    await page.route(`**/api/conversation/${m.live_session_id}?tail=1*`, async (route) => {
      const stale = await route.fetch();
      const uuid = appendLiveTurn(m);
      await expect.poll(async () => (await page.request.get(route.request().url())).text(), { timeout: 12_000 })
        .toContain(uuid);
      opened = Date.now();
      await route.fulfill({ response: stale });
    });
    await page.route(`**/api/conversation/${m.live_session_id}?limit=*&after=*`, async (route) => {
      const response = await route.fetch();
      await new Promise((resolve) => { setTimeout(resolve, opened + POLL_LATENCY_MS - Date.now()); });
      await route.fulfill({ response });
    });
    await openConversation(page, m.live_session_id);
    // The pill proves the turn arrived after the first response, not inside it.
    await expect(page.locator('.conv-new-pill')).toBeVisible({ timeout: 12_000 });
    await settleScroller(page);
    expect((await scrollerMetrics(page)).top, 'still at the top').toBeLessThanOrEqual(4);
    await context.close();
  });
}

// #1194 — a saved reading position whose turn no longer exists opens where a
// plain open does. RED on the pre-#1194 bundle: the long conversation ended up in
// the middle of its history, and both showed "The linked message was not found."
test('a missing saved turn falls back to the documented open position (#1194)', async ({ browser, baseURL }) => {
  for (const viewport of VIEWPORTS) {
    for (const sessionId of [m.long_session_id, m.single_page_session_id]) {
      const context = await browser.newContext({ viewport, baseURL });
      await context.addInitScript((id) => {
        localStorage.setItem('cctally.conv.readingPos', JSON.stringify({ [id]: { uuid: 'e2e-turn-that-is-gone', ts: Date.now() } }));
      }, sessionId);
      const page = await context.newPage();
      const completedTransfers = new Set<string>();
      const onTransfer = (r: { url(): string; status(): number; json(): Promise<unknown> }) => {
        const match = /\/api\/conversation\/outline-transfer\/([^/?]+)/.exec(r.url());
        if (!match || r.status() !== 200) return;
        void r.json().then((body) => {
          if ((body as { done?: boolean } | null)?.done) completedTransfers.add(match[1]);
        }).catch(() => {});
      };
      page.on('response', onTransfer);
      const outlineResPromise = sessionId === m.single_page_session_id
        ? page.waitForResponse((r) => r.url().includes(`/api/conversation/${sessionId}/outline`) && r.status() === 200)
        : null;
      await openConversation(page, sessionId);
      await expect(page.locator(`${READER_BODY} [data-uuid]`).first()).toBeVisible();
      if (sessionId === m.long_session_id) {
        // The restore jump waits for progressive outline hydration before
        // falling back to the tail (#682, #1194); wait for that landing before
        // checking that the position stays settled at the newest turns.
        await expect.poll(
          async () => turnVisibleInReader(page, m.long_last_uuid),
          { timeout: 10_000, message: `${viewport.width}px: long conversation lands at its newest turn` },
        ).toBe(true);
      } else if (outlineResPromise) {
        const outlineBody = await (await outlineResPromise).json() as { transfer?: { token?: string } };
        const token = outlineBody.transfer?.token;
        if (token) {
          await expect.poll(() => completedTransfers.has(token), {
            timeout: 10_000,
            message: `${viewport.width}px: single-page progressive outline transfer completes`,
          }).toBe(true);
        }
      }
      page.off('response', onTransfer);
      await settleScroller(page);
      const at = await scrollerMetrics(page);
      if (sessionId === m.long_session_id) {
        expect(at.gap, `${viewport.width}px: long conversation at its newest turns`).toBeLessThan(AT_BOTTOM_SLACK);
        expect(await turnVisibleInReader(page, m.long_last_uuid)).toBe(true);
      } else {
        expect(at.top, `${viewport.width}px: single page at the top`).toBeLessThanOrEqual(4);
      }
      await expect(page.getByTestId('conv-jump-unresolved')).toHaveCount(0);
      await context.close();
    }
  }
});
