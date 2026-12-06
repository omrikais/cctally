import { test, expect, type Locator, type Page } from '@playwright/test';
import { fulfilJson } from './utils';

// #293 S1 — the durable responsive-board contract (the smoke test only checks
// that a grid appears). Sweeps the critical widths asserting the JS-driven
// board mode (data-board-mode), the tall-card data-span contract, and no
// document-level horizontal overflow — the geometry JSDOM cannot evaluate.

// #750 S2 review — 320 is the narrowest width this project designs for and the
// sweep did not reach it. Note honestly what the case does and does not buy:
// it guards the document-overflow contract at that width against the golden
// fixture, and it would NOT have caught the #730 cluster overflow, because that
// one reproduces only on a store whose Projects panel title is degraded and
// long, and the e2e runtime serves the fixture.
const MODE_AT: Array<{ w: number; mode: 'stack' | 'intermediate' | 'bento' }> = [
  { w: 320, mode: 'stack' },
  { w: 390, mode: 'stack' },
  { w: 899, mode: 'stack' },
  { w: 900, mode: 'intermediate' },
  { w: 1024, mode: 'intermediate' },
  { w: 1199, mode: 'intermediate' },
  { w: 1200, mode: 'bento' },
  { w: 1440, mode: 'bento' },
];

const HEADER_CONTAINMENT_WIDTHS = [320, 390, 1200, 1250, 1300, 1330, 1340, 1440] as const;

// #762 — the fixture's healthy Projects title is too short to reach the
// desktop min-content failure. Keep the real server and all of its other
// envelope data, but deliver one deliberately degraded Projects domain so the
// browser exercises the title + status-chip flex pressure that the issue
// measured. The one-shot EventSource prevents a live server tick from
// replacing the routed envelope before geometry is read.
async function serveRoutedEnvelope(page: Page, mutate: (envelope: Record<string, any>) => void) {
  await page.addInitScript(() => {
    class StableEventSource {
      static readonly CONNECTING = 0;
      static readonly OPEN = 1;
      static readonly CLOSED = 2;
      readonly CONNECTING = 0;
      readonly OPEN = 1;
      readonly CLOSED = 2;
      readonly url: string;
      readonly withCredentials = false;
      readyState = 1;
      private readonly listeners = new Map<string, Array<(event: MessageEvent) => void>>();

      constructor(url: string | URL) {
        this.url = String(url);
        if (!this.url.includes('/api/events')) return;
        void fetch('/api/data')
          .then((response) => response.json())
          .then((payload) => {
            const event = new MessageEvent('update', { data: JSON.stringify(payload) });
            for (const listener of this.listeners.get('update') ?? []) listener(event);
          })
          .catch((error) => { console.error(`fixture delivery failed: ${error}`); });
      }

      addEventListener(type: string, listener: (event: MessageEvent) => void) {
        const listeners = this.listeners.get(type) ?? [];
        listeners.push(listener);
        this.listeners.set(type, listeners);
      }

      removeEventListener(type: string, listener: (event: MessageEvent) => void) {
        this.listeners.set(
          type,
          (this.listeners.get(type) ?? []).filter((candidate) => candidate !== listener),
        );
      }

      dispatchEvent() { return true; }
      close() { this.readyState = StableEventSource.CLOSED; }
    }
    Object.defineProperty(window, 'SharedWorker', { configurable: true, value: undefined });
    Object.defineProperty(window, 'EventSource', { configurable: true, value: StableEventSource });
  });
  await page.route('**/api/data', async (route) => {
    const response = await route.fetch();
    const envelope = await response.json() as Record<string, any>;
    mutate(envelope);
    await fulfilJson(route, response, envelope);
  });
}

async function serveDegradedProjects(page: Page) {
  await serveRoutedEnvelope(page, (envelope) => {
    const codex = envelope.sources?.codex;
    if (codex?.data == null) throw new Error('fixture has no Codex source data');
    codex.availability = 'partial';
    codex.data.projects = null;
    codex.warnings = [{
      code: 'projects_unavailable',
      domain: 'projects',
      message: 'Projects are unavailable while the source is degraded.',
    }];
  });
}

// #1111 — measured layout of the Projects title: the sub must never paint
// under the "partial" chip or the action cluster, and the heading must never
// wrap away from its folder icon. #1113 adds the sub's painted text fragments
// (range rects, not its box, which can be narrower than the text it paints),
// the "Projects" text line, and each header action's size and containment.
async function projectsTitleLayout(heading: Locator) {
  return heading.evaluate((node) => {
    const style = getComputedStyle(node);
    const sub = node.querySelector('.sub');
    const header = node.closest('.panel-header');
    const overlaps = (a: Element | null | undefined, b: Element | null | undefined) => {
      if (a == null || b == null) return false;
      const x = a.getBoundingClientRect();
      const y = b.getBoundingClientRect();
      return x.left < y.right - 0.5 && y.left < x.right - 0.5
        && x.top < y.bottom - 0.5 && y.top < x.bottom - 0.5;
    };
    const chip = header?.querySelector('.panel-degraded-chip');
    const actionCluster = header?.querySelector('.panel-header-actions');
    const icon = header?.querySelector('svg.icon')?.getBoundingClientRect();

    const textRects = (text: Node | undefined) => {
      if (text == null) return [];
      const range = document.createRange();
      range.selectNodeContents(text);
      return Array.from(range.getClientRects()).filter((rect) => rect.width > 0);
    };
    const projectsText = Array.from(node.childNodes).find((child) =>
      child.nodeType === Node.TEXT_NODE && /Projects/.test(child.textContent ?? ''));
    const projectsLine = textRects(projectsText)[0];
    const subText = sub == null ? undefined
      : Array.from(sub.childNodes).find((child) => child.nodeType === Node.TEXT_NODE);
    const fragments = textRects(subText);
    const subFragments = fragments.map((rect) => ({
      left: rect.left, right: rect.right, top: rect.top, bottom: rect.bottom,
    }));
    const hits = (a: DOMRect, b: DOMRect | undefined) => b != null
      && a.left < b.right && b.left < a.right && a.top < b.bottom && b.top < a.bottom;
    const subWrapped = fragments.length > 0 && projectsLine != null
      && fragments[0].top >= projectsLine.bottom - 0.5;
    const panelRect = node.closest('.panel')?.getBoundingClientRect();
    const clusterRect = actionCluster?.getBoundingClientRect();
    const titleGroupRect = header?.firstElementChild?.getBoundingClientRect();
    const chipRect = chip?.getBoundingClientRect();
    // The chip's distance from the end of the sub on the row they share.
    const chipRow = chipRect == null ? []
      : fragments.filter((rect) => rect.top < chipRect.bottom && chipRect.top < rect.bottom);
    const actions = (['share', 'expand', 'grip'] as const).flatMap((name) => {
      const selector = { share: '.share-icon', expand: '.panel-expand', grip: '.panel-grip' }[name];
      const rect = actionCluster?.querySelector(selector)?.getBoundingClientRect();
      if (rect == null) return [];
      return [{
        name,
        width: rect.width,
        height: rect.height,
        inPanel: panelRect != null && rect.width > 0 && rect.height > 0
          && rect.left >= panelRect.left - 1 && rect.right <= panelRect.right + 1,
      }];
    });
    return {
      isStatus: node.classList.contains('is-status'),
      ellipsized: style.textOverflow === 'ellipsis' && style.overflow === 'hidden'
        && node.scrollWidth > node.clientWidth + 1,
      text: node.textContent,
      chipRendered: chip != null,
      subOverlapsChip: overlaps(sub, chip),
      subOverlapsActions: overlaps(sub, actionCluster),
      // Against the "Projects" text line, not the h2's box: an inline h2's box
      // spans every line it wraps onto (#1113).
      iconBesideHeading: icon != null && projectsLine != null
        && icon.top < projectsLine.bottom && projectsLine.top < icon.bottom,
      subFragments,
      subWrapped,
      subLineCount: new Set(fragments.map((rect) => Math.round(rect.top))).size,
      subHitsActions: fragments.some((rect) => hits(rect, clusterRect)),
      subHitsChip: fragments.some((rect) => hits(rect, chipRect)),
      // The header guard's outcome: the actions share the title group's row
      // (they centre on it, so beside a three-line title they face its middle
      // line) rather than taking a row of their own below it.
      actionsBesideTitle: clusterRect != null && titleGroupRect != null
        && clusterRect.top < titleGroupRect.bottom - 0.5 && titleGroupRect.top < clusterRect.bottom - 0.5,
      chipAfterSub: chipRect != null && chipRow.length > 0
        ? chipRect.left - Math.max(...chipRow.map((rect) => rect.right))
        : null,
      iconOnProjectsLine: icon != null && projectsLine != null
        && icon.top < projectsLine.bottom - 0.5 && projectsLine.top < icon.bottom - 0.5,
      flushOffset: subWrapped && icon != null
        ? Math.min(...fragments.map((rect) => rect.left)) - icon.left
        : null,
      actions,
      docOverflow: document.documentElement.scrollWidth - window.innerWidth,
    };
  });
}

async function selectCodex(page: Page) {
  const codex = page.locator('.source-seg[data-source="codex"]');
  await expect(codex).toBeVisible();
  await codex.click();
  await expect(codex).toHaveClass(/is-active/);
}

async function panelHeaderGeometries(page: Page) {
  return page.locator('.panel-header-actions').evaluateAll((clusters) => clusters.map((cluster) => {
    const panel = cluster.closest<HTMLElement>('.panel');
    if (panel == null) throw new Error('header action cluster has no panel ancestor');
    const panelRect = panel.getBoundingClientRect();
    const clusterRect = cluster.getBoundingClientRect();
    return {
      panelId: panel.id,
      panel: { left: panelRect.left, right: panelRect.right },
      cluster: { left: clusterRect.left, right: clusterRect.right },
      children: Array.from(cluster.children).map((child) => {
        const rect = (child as HTMLElement).getBoundingClientRect();
        return {
          tag: child.tagName,
          className: (child as HTMLElement).className,
          left: rect.left,
          right: rect.right,
          rendered: rect.width > 0 || rect.height > 0,
        };
      }),
    };
  }));
}

test('#762 — degraded Projects title keeps every header action in its cluster and panel', async ({ page }) => {
  await serveDegradedProjects(page);

  for (const width of HEADER_CONTAINMENT_WIDTHS) {
    await page.setViewportSize({ width, height: 900 });
    await page.goto('/');
    await selectCodex(page);

    const heading = page.locator('#panel-projects .panel-header h2');
    await expect(heading).toHaveText('Projects (unavailable)');
    await expect(page.getByRole('heading', { name: 'Projects (unavailable)' })).toHaveCount(1);

    const geometries = await panelHeaderGeometries(page);
    expect(geometries.length).toBeGreaterThan(0);
    for (const geometry of geometries) {
      expect(geometry.cluster.left, `${geometry.panelId} cluster left at ${width}px`)
        .toBeGreaterThanOrEqual(geometry.panel.left - 1);
      expect(geometry.cluster.right, `${geometry.panelId} cluster right at ${width}px`)
        .toBeLessThanOrEqual(geometry.panel.right + 1);
      const renderedChildren = geometry.children.filter((child) => child.rendered);
      expect(renderedChildren.length, `${geometry.panelId} rendered action children at ${width}px`)
        .toBeGreaterThan(0);
      for (const child of renderedChildren) {
        expect(child.left, `${geometry.panelId} ${child.tag} ${child.className} left at ${width}px`)
          .toBeGreaterThanOrEqual(geometry.cluster.left - 1);
        expect(child.right, `${geometry.panelId} ${child.tag} ${child.className} right in cluster at ${width}px`)
          .toBeLessThanOrEqual(geometry.cluster.right + 1);
        expect(child.left, `${geometry.panelId} ${child.tag} ${child.className} left in panel at ${width}px`)
          .toBeGreaterThanOrEqual(geometry.panel.left - 1);
        expect(child.right, `${geometry.panelId} ${child.tag} ${child.className} right in panel at ${width}px`)
          .toBeLessThanOrEqual(geometry.panel.right + 1);
      }
    }
    const titleStyle = await projectsTitleLayout(heading);
    expect(titleStyle.text).toBe('Projects (unavailable)');
    // The degraded fixture renders the "partial" chip; the sub must never paint
    // under it or under the action cluster (#1111: from 1200 to 1440px a 52-112px
    // h2 let the 120px "(unavailable)" run under the chip), and the heading
    // never wraps away from its folder icon.
    expect(titleStyle.chipRendered, `partial chip rendered at ${width}px`).toBe(true);
    expect(titleStyle.subOverlapsChip, `sub clear of the partial chip at ${width}px`).toBe(false);
    expect(titleStyle.subOverlapsActions, `sub clear of the actions at ${width}px`).toBe(false);
    expect(titleStyle.iconBesideHeading, `icon on the heading's row at ${width}px`).toBe(true);
    if (width > 640) {
      // #787 / #861 round 9b: above 640px a Projects status sub wraps onto its
      // own line instead of ellipsizing, so "(unavailable)" stays whole.
      expect(titleStyle.isStatus, `Projects status class at ${width}px`).toBe(true);
      expect(titleStyle.ellipsized, `status heading not ellipsized at ${width}px`).toBe(false);
    }
    expect(await page.evaluate(() => document.documentElement.scrollWidth))
      .toBeLessThanOrEqual(width);
  }
});

// #1113 — the Projects count sub must never paint under the header actions.
// On the 1200-1230px board a three-digit count ran under Share (−8.25px at
// 1200) because a wrapped sub stayed in the h2's column, 34px right of the
// icon; on a touch screen the 44px Expand and grip floors made every count
// collide at 1200-1340px. The cases are the boundaries that discriminate:
// two digits must stay on one line (no new wrapping), three digits is the
// defect, the chip joins it, "(12 projects)" with the chip is the case a
// wrappable sub broke, and the coarse case is the touch-target twin. #1111's
// icon-beside-heading check is `iconOnProjectsLine` here. On a fine pointer
// the header guard must not fire for these counts (the actions stay beside
// the title group, not on a row of their own), and at 641px, where the card is wide, the title group's
// max-content cap keeps the chip beside the sub instead of pushing it to the
// actions.
type ProjectsCountCase = {
  id: string;
  source: 'claude' | 'codex';
  count: number;
  chip: boolean;
  text: string;
  widths: readonly number[];
};

const PROJECTS_COUNT_WIDTHS = [1200, 1215, 1230, 1245, 1440] as const;

const PROJECTS_FINE_CASES: ProjectsCountCase[] = [
  { id: 'claude-12', source: 'claude', count: 12, chip: false, text: 'Projects (12 this week)', widths: PROJECTS_COUNT_WIDTHS },
  { id: 'claude-123', source: 'claude', count: 123, chip: false, text: 'Projects (123 this week)', widths: PROJECTS_COUNT_WIDTHS },
  { id: 'claude-123-chip', source: 'claude', count: 123, chip: true, text: 'Projects (123 this week)', widths: [641, ...PROJECTS_COUNT_WIDTHS] },
  { id: 'codex-12-chip', source: 'codex', count: 12, chip: true, text: 'Projects (12 projects)', widths: [1300, 1340] },
];

const PROJECTS_COARSE_CASE: ProjectsCountCase = {
  id: 'claude-12-coarse', source: 'claude', count: 12, chip: false, text: 'Projects (12 this week)', widths: [1200, 1340],
};

async function serveProjectsCount(page: Page, projectsCase: ProjectsCountCase) {
  await serveRoutedEnvelope(page, (envelope) => {
    const duplicate = (rows: unknown) => {
      if (!Array.isArray(rows) || rows.length === 0) {
        throw new Error(`fixture has no ${projectsCase.source} project rows`);
      }
      return Array.from({ length: projectsCase.count }, (_, i) => ({
        ...rows[i % rows.length],
        key: `${rows[i % rows.length].key}-${i}`,
      }));
    };
    if (projectsCase.source === 'claude') {
      envelope.projects.current_week.rows = duplicate(envelope.projects?.current_week?.rows);
    } else {
      const projects = envelope.sources?.codex?.data?.projects;
      if (projects == null) throw new Error('fixture has no Codex projects');
      projects.rows = duplicate(projects.rows);
    }
    // The chip is a `projects`-domain warning on the selected source; the
    // Codex fixture carries one by default, so the no-chip state removes it.
    const entry = envelope.sources?.[projectsCase.source];
    if (entry == null) throw new Error(`fixture has no ${projectsCase.source} source`);
    const rest = (entry.warnings ?? []).filter((warning: { domain?: string }) => warning.domain !== 'projects');
    entry.warnings = projectsCase.chip
      ? [...rest, { code: 'projects_unavailable', domain: 'projects', message: 'Projects are degraded.' }]
      : rest;
    if (projectsCase.chip) entry.availability = 'partial';
  });
}

async function assertProjectsCountClear(page: Page, projectsCase: ProjectsCountCase, coarse: boolean) {
  await serveProjectsCount(page, projectsCase);
  for (const width of projectsCase.widths) {
    const at = `${projectsCase.id} at ${width}px`;
    await page.setViewportSize({ width, height: 900 });
    await page.goto('/');
    if (projectsCase.source === 'codex') await selectCodex(page);

    const heading = page.locator('#panel-projects .panel-header h2');
    await expect(heading, `heading text, ${at}`).toHaveText(projectsCase.text);
    const chip = page.locator('#panel-projects .panel-header .panel-degraded-chip');
    await expect(chip, `chip count, ${at}`).toHaveCount(projectsCase.chip ? 1 : 0);
    if (projectsCase.chip) await expect(chip, `chip visible, ${at}`).toBeVisible();
    expect(await page.evaluate(() => matchMedia('(pointer: coarse)').matches), `coarse pointer, ${at}`)
      .toBe(coarse);

    const layout = await projectsTitleLayout(heading);
    expect(layout.subFragments.length, `sub text painted, ${at}`).toBeGreaterThan(0);
    expect.soft(layout.subHitsActions, `sub clear of the actions, ${at}`).toBe(false);
    expect.soft(layout.subHitsChip, `sub clear of the chip, ${at}`).toBe(false);
    expect.soft(layout.subLineCount, `sub on one line, ${at}`).toBe(1);
    expect.soft(layout.iconOnProjectsLine, `icon on the "Projects" line, ${at}`).toBe(true);
    expect.soft(layout.actions.map((action) => action.name), `all three actions present, ${at}`)
      .toEqual(['share', 'expand', 'grip']);
    for (const action of layout.actions) {
      expect.soft(action.inPanel, `${action.name} rendered inside the panel, ${at}`).toBe(true);
      if (coarse) {
        // The #293 touch floor, which #1132 extended to Share.
        expect.soft(action.width, `${action.name} width ≥ 44px, ${at}`).toBeGreaterThanOrEqual(44);
        expect.soft(action.height, `${action.name} height ≥ 44px, ${at}`).toBeGreaterThanOrEqual(44);
      }
    }
    expect.soft(layout.docOverflow, `no document overflow, ${at}`).toBeLessThanOrEqual(0);
    if (!coarse) {
      expect.soft(layout.actionsBesideTitle, `actions beside the title, not on their own row, ${at}`).toBe(true);
    }
    if (projectsCase.chip && width === 641) {
      // The title group's 10px gap, not a stretched title row.
      expect.soft(layout.chipAfterSub, `chip beside the sub, ${at}`).not.toBeNull();
      expect.soft(layout.chipAfterSub ?? Number.NaN, `chip 10px after the sub, ${at}`).toBeLessThanOrEqual(11);
    }
    if (projectsCase.id === 'claude-123' && width === 1200) {
      // The flush check must demonstrably run: this case wraps.
      expect.soft(layout.subWrapped, `sub wrapped, ${at}`).toBe(true);
    }
    if (layout.subWrapped) {
      // A wrapped sub starts under the folder icon, not in the h2's column.
      expect.soft(Math.abs(layout.flushOffset ?? Number.NaN), `wrapped sub flush with the icon, ${at}`)
        .toBeLessThanOrEqual(0.5);
    }
  }
}

for (const projectsCase of PROJECTS_FINE_CASES) {
  test(`#1113 — ${projectsCase.id}: the Projects count stays clear of the header actions`, async ({ page }) => {
    await assertProjectsCountClear(page, projectsCase, false);
  });
}

test.describe('#1113 — touch pointer', () => {
  test.use({ hasTouch: true });

  test(`#1113 — ${PROJECTS_COARSE_CASE.id}: the Projects count stays clear of the 44px actions`, async ({ page }) => {
    await assertProjectsCountClear(page, PROJECTS_COARSE_CASE, true);
  });
});

// #1132 — on a touch screen above 640px every Share button is a 44px target,
// on the board and in a modal header, and no board card header paints its
// title, count, caption, chip or note under its actions. Share was the one
// 22px box beside 44px Expand and grip; the wider cluster then needed header
// treatments, all asserted here: the Sessions caption and chips wrap after
// the heading (they painted under the controls even on a mouse), the Sessions
// controls wrap inside the card when search or a filter is open, and the
// Trend actions take their own row instead of cutting "$/1% Trend" to
// "$/1% …". Each case detects a failure a touch user sees: a sub-44px target,
// header text under a button, a control outside its card, or a cut title.

// The board's cards (src/lib/panelIds.ts DEFAULT_PANEL_ORDER) and the eight
// that offer Share.
const BOARD_CARDS = ['sessions', 'trend', 'projects', 'daily', 'cache-report', 'weekly', 'monthly', 'blocks', 'forecast', 'alerts']
  .map((id) => `panel-${id}`);
const SHARE_CARDS = BOARD_CARDS.filter((id) => id !== 'panel-cache-report' && id !== 'panel-alerts');

async function boardHeaderClearance(page: Page) {
  return page.locator('.dash-grid .panel-header').evaluateAll((headers) => headers.map((header) => {
    type Box = { left: number; right: number; top: number; bottom: number };
    const asBox = (r: DOMRect): Box => ({ left: r.left, right: r.right, top: r.top, bottom: r.bottom });
    const hits = (a: Box, b: Box) => a.left < b.right - 0.5 && b.left < a.right - 0.5 && a.top < b.bottom - 0.5 && b.top < a.bottom - 0.5;
    const panel = header.closest<HTMLElement>('.panel');
    const panelBox = panel == null ? null : asBox(panel.getBoundingClientRect());
    const cluster = header.querySelector('.panel-header-actions');
    // Every visible control in the cluster, and the cluster itself: a control
    // can paint outside a cluster box that shrank.
    const leaves = cluster == null ? [] : Array.from(cluster.querySelectorAll<HTMLElement>('button, input, .panel-grip'))
      .filter((el) => el.getClientRects().length > 0 && getComputedStyle(el).visibility !== 'hidden');
    const actionBoxes = [...(cluster == null ? [] : [asBox(cluster.getBoundingClientRect())]), ...leaves.map((el) => asBox(el.getBoundingClientRect()))];
    // What the user sees of a fragment or box: clipped on each axis by every
    // ancestor (up to the header) that clips that axis.
    const visible = (el: Element, rect: Box): Box | null => {
      let out = { ...rect };
      for (let node: Element | null = el; node != null && node !== header.parentElement; node = node.parentElement) {
        const style = getComputedStyle(node);
        const clip = node.getBoundingClientRect();
        if (style.overflowX !== 'visible') out = { ...out, left: Math.max(out.left, clip.left), right: Math.min(out.right, clip.right) };
        if (style.overflowY !== 'visible') out = { ...out, top: Math.max(out.top, clip.top), bottom: Math.min(out.bottom, clip.bottom) };
      }
      return out.right - out.left > 0.5 && out.bottom - out.top > 0.5 ? out : null;
    };
    // Shown to the user at all: visible, and no ancestor up to the header
    // faded to nothing (a hidden fragment keeps its text and its boxes).
    const seen = (el: Element) => {
      if (getComputedStyle(el).visibility !== 'visible') return false;
      for (let node: Element | null = el; node != null && node !== header.parentElement; node = node.parentElement) {
        if (Number(getComputedStyle(node).opacity) === 0) return false;
      }
      return true;
    };
    const textBoxes = (root: Element) => {
      const out: Array<{ text: string; raw: Box; shown: Box | null; seen: boolean }> = [];
      const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
      for (let node = walker.nextNode(); node != null; node = walker.nextNode()) {
        const text = (node.textContent ?? '').trim();
        if (text === '' || cluster?.contains(node) || node.parentElement == null) continue;
        const range = document.createRange();
        range.selectNodeContents(node);
        for (const rect of Array.from(range.getClientRects())) {
          if (rect.width <= 0) continue;
          out.push({ text, raw: asBox(rect), shown: visible(node.parentElement, asBox(rect)), seen: seen(node.parentElement) });
        }
      }
      return out;
    };
    // Painted in full: at least one fragment, every one shown and cut on
    // neither axis.
    const paintedWhole = (fragments: ReturnType<typeof textBoxes>) => fragments.length > 0 && fragments.every((f) => f.seen && f.shown != null
      && f.shown.right - f.shown.left >= f.raw.right - f.raw.left - 0.5 && f.shown.bottom - f.shown.top >= f.raw.bottom - f.raw.top - 0.5);
    const overlaps: string[] = [];
    for (const fragment of textBoxes(header)) {
      if (fragment.shown != null && actionBoxes.some((b) => hits(fragment.shown!, b))) overlaps.push(`text "${fragment.text}"`);
    }
    const titleBoxes = Array.from(header.querySelectorAll('svg.icon, [class*="chip"], [class*="caption"], [class*="note"]'))
      .filter((el) => !cluster?.contains(el));
    for (const el of titleBoxes) {
      const shown = visible(el, asBox(el.getBoundingClientRect()));
      if (shown != null && actionBoxes.some((b) => hits(shown, b))) overlaps.push(`box .${el.getAttribute('class')}`);
    }
    const outside = panelBox == null ? ['no panel'] : leaves
      .filter((el) => {
        const r = el.getBoundingClientRect();
        return r.left < panelBox.left - 1 || r.right > panelBox.right + 1 || r.top < panelBox.top - 1 || r.bottom > panelBox.bottom + 1;
      })
      .map((el) => el.getAttribute('class') ?? el.tagName);
    const heading = header.querySelector('h2');
    const headingFragments = heading == null ? [] : textBoxes(heading);
    // The title's icon: outside the action cluster (whose collapse chevron is
    // also an svg.icon) and shown.
    const icon = Array.from(header.querySelectorAll('svg.icon'))
      .find((el) => !cluster?.contains(el) && el.getClientRects().length > 0 && seen(el));
    const iconRect = icon?.getBoundingClientRect();
    const firstLine = headingFragments[0]?.raw;
    const caption = header.querySelector('.sess-model-caption');
    const chip = header.querySelector('.panel-degraded-chip');
    return {
      id: panel?.id ?? '',
      overlaps,
      outside,
      shares: Array.from(header.querySelectorAll('.share-icon')).map((el) => {
        const r = el.getBoundingClientRect();
        return { width: r.width, height: r.height };
      }),
      controls: leaves.filter((el) => el.tagName === 'BUTTON' || el.classList.contains('panel-grip')).map((el) => {
        const r = el.getBoundingClientRect();
        return { name: el.getAttribute('id') ?? el.getAttribute('class') ?? '', chip: el.classList.contains('as-chip'), width: r.width, height: r.height };
      }),
      // A header that lost its action cluster would pass every check above
      // vacuously.
      hasActions: cluster != null && leaves.length > 0,
      headingText: (heading?.textContent ?? '').replace(/\s+/g, ' ').trim(),
      // Every fragment of the heading painted in full (not ellipsized or clipped).
      headingWhole: heading != null && heading.scrollWidth <= heading.clientWidth + 1 && paintedWhole(headingFragments),
      hasIcon: icon != null,
      iconOnHeadingLine: iconRect != null && firstLine != null
        && iconRect.top < firstLine.bottom - 0.5 && firstLine.top < iconRect.bottom - 0.5,
      captionText: (caption?.textContent ?? '').trim(),
      captionWhole: caption != null && paintedWhole(textBoxes(caption)),
      captionBox: caption == null ? null : asBox(caption.getBoundingClientRect()),
      chipBox: chip == null ? null : asBox(chip.getBoundingClientRect()),
      panelBox,
    };
  }));
}

async function serveCrowdedSessions(page: Page, model = 'claude-sonnet-4-5-20250929') {
  // The widest realistic Sessions title: a five-digit total, one model (so the
  // "● all · <model>" caption replaces the Model column) and a degraded chip.
  await serveRoutedEnvelope(page, (envelope) => {
    const sessions = envelope.sessions;
    if (sessions?.rows == null || sessions.rows.length === 0) throw new Error('fixture has no Claude sessions');
    sessions.total = 12345;
    for (const row of sessions.rows) row.model = model;
    const entry = envelope.sources?.claude;
    if (entry == null) throw new Error('fixture has no Claude source entry');
    entry.warnings = [...(entry.warnings ?? []), { code: 'sessions_unavailable', domain: 'sessions', message: 'Sessions are degraded.' }];
    entry.availability = 'partial';
  });
}

async function openBoard(page: Page, width: number, coarse: boolean) {
  await page.setViewportSize({ width, height: 900 });
  await page.goto('/');
  await expect(page.locator('.dash-grid')).toHaveAttribute('data-board-mode', /.+/);
  expect(await page.evaluate(() => matchMedia('(pointer: coarse)').matches), `pointer, ${width}px`).toBe(coarse);
}

async function assertHeadersClear(page: Page, at: string) {
  const headers = await boardHeaderClearance(page);
  expect(headers.map((header) => header.id).sort(), `the ten board cards, ${at}`).toEqual([...BOARD_CARDS].sort());
  for (const header of headers) {
    expect.soft(header.overlaps, `${header.id}: nothing under the actions, ${at}`).toEqual([]);
    expect.soft(header.outside, `${header.id}: every action inside the card, ${at}`).toEqual([]);
    expect.soft(header.headingText, `${header.id}: a heading, ${at}`).not.toBe('');
    expect.soft(header.hasActions, `${header.id}: an action cluster, ${at}`).toBe(true);
    // Every board header carries an icon (#1111), on its heading's first line.
    expect.soft(header.hasIcon, `${header.id}: an icon, ${at}`).toBe(true);
    expect.soft(header.iconOnHeadingLine, `${header.id}: icon on the heading's first line, ${at}`).toBe(true);
  }
  return headers;
}

function assertTouchTargets(headers: Awaited<ReturnType<typeof boardHeaderClearance>>, at: string) {
  expect(headers.filter((header) => header.shares.length > 0).map((header) => header.id).sort(), `Share on the eight cards, ${at}`)
    .toEqual([...SHARE_CARDS].sort());
  for (const header of headers) {
    expect.soft(header.shares.length, `${header.id}: at most one Share, ${at}`).toBeLessThanOrEqual(1);
    // Each Share sized directly, whatever the cluster's leaf filter sees.
    for (const share of header.shares) {
      expect.soft(share.width, `${header.id} Share width ≥ 44px, ${at}`).toBeGreaterThanOrEqual(44);
      expect.soft(share.height, `${header.id} Share height ≥ 44px, ${at}`).toBeGreaterThanOrEqual(44);
    }
    for (const control of header.controls) {
      expect.soft(control.width, `${header.id} ${control.name} width ≥ 44px, ${at}`).toBeGreaterThanOrEqual(44);
      expect.soft(control.height, `${header.id} ${control.name} height ≥ 44px, ${at}`).toBeGreaterThanOrEqual(44);
    }
  }
}

test.describe('#1132 — touch pointer', () => {
  test.use({ hasTouch: true });

  for (const width of [641, 899, 900, 1200, 1230, 1340, 1920] as const) {
    test(`#1132 — every board Share is a 44px target and no header overlaps its actions at ${width}px`, async ({ page }) => {
      const at = `${width}px`;
      await openBoard(page, width, true);
      const headers = await assertHeadersClear(page, at);
      assertTouchTargets(headers, at);
      expect(await page.locator('.dash-grid .share-icon').count(), `every board Share measured, ${at}`).toBe(SHARE_CARDS.length);
      // The Trend title keeps its words: its actions take their own row instead.
      const trend = headers.find((header) => header.id === 'panel-trend');
      expect.soft(trend?.headingText, `Trend title, ${at}`).toBe('$/1% Trend');
      expect.soft(trend?.headingWhole, `Trend title painted in full, ${at}`).toBe(true);
    });
  }

  test('#1132 — a modal header Share is a 44px target', async ({ page }) => {
    await openBoard(page, 1200, true);
    await page.locator('#panel-forecast .panel-expand').click();
    const share = page.locator('.modal-card .modal-header .share-icon');
    await expect(share).toBeVisible();
    const bb = await share.boundingBox();
    expect(bb?.width ?? 0).toBeGreaterThanOrEqual(44);
    expect(bb?.height ?? 0).toBeGreaterThanOrEqual(44);
  });

  // Open search (input, match count, previous, next), an open filter input
  // and a long saved-filter chip each make the Sessions controls wider than a
  // 1200px bento card while every button keeps its 44px floor.
  for (const width of [641, 1200, 1230] as const) {
    test(`#1132 — open Sessions controls stay inside the card at ${width}px`, async ({ page }) => {
      // Each case starts from the closed controls with no saved filter (a
      // saved filter persists across reloads).
      await page.addInitScript(() => localStorage.removeItem('ccusage.dashboard.filter'));
      for (const mode of ['search', 'filter', 'chip'] as const) {
        const at = `${mode}, ${width}px`;
        await openBoard(page, width, true);
        const sessions = page.locator('#panel-sessions > .panel-header');
        await expect(sessions.locator('.ctrl-btn.as-chip'), `no saved filter, ${at}`).toHaveCount(0);
        if (mode === 'search') {
          await sessions.locator('#search-btn').click();
          await sessions.locator('#search-input').fill('e');
          await expect(sessions.locator('#search-prev'), at).toBeVisible();
        } else {
          await sessions.locator('#filter-btn').click();
          const input = sessions.locator('#filter-input');
          await expect(input, at).toBeVisible();
          if (mode === 'chip') {
            await input.fill('a saved filter term long enough to be wider than the whole card');
            await input.press('Enter');
            await expect(sessions.locator('.ctrl-btn.as-chip'), at).toBeVisible();
          }
        }
        const header = (await boardHeaderClearance(page)).find((h) => h.id === 'panel-sessions');
        expect(header, at).toBeDefined();
        expect.soft(header?.overlaps, `nothing under the controls, ${at}`).toEqual([]);
        expect.soft(header?.outside, `every control inside the card, ${at}`).toEqual([]);
        for (const control of header?.controls ?? []) {
          expect.soft(control.height, `${control.name} height ≥ 44px, ${at}`).toBeGreaterThanOrEqual(44);
          if (!control.chip) expect.soft(control.width, `${control.name} width ≥ 44px, ${at}`).toBeGreaterThanOrEqual(44);
        }
        expect.soft(await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth), `no document overflow, ${at}`)
          .toBeLessThanOrEqual(0);
      }
    });
  }

  test('#1132 — a model id wider than the card ends in an ellipsis inside it', async ({ page }) => {
    const model = 'arn:aws:bedrock:us-east-1:123456789012:application-inference-profile/claude-sonnet-4-5-x1';
    await serveCrowdedSessions(page, model);
    await openBoard(page, 1200, true);
    const header = (await assertHeadersClear(page, '1200px, long model')).find((h) => h.id === 'panel-sessions');
    expect(header?.captionText).toContain(model);
    expect(header?.captionBox, 'caption rendered').not.toBeNull();
    expect.soft((header?.captionBox?.right ?? Infinity) <= (header?.panelBox?.right ?? 0) + 1, 'caption ends inside the card').toBe(true);
    expect.soft(await page.locator('#panel-sessions .sess-model-caption-text')
      .evaluate((el) => getComputedStyle(el).textOverflow === 'ellipsis' && el.scrollWidth > el.clientWidth), 'caption ellipsized').toBe(true);
  });
});

for (const coarse of [false, true]) {
  test.describe(`#1132 — crowded Sessions title (${coarse ? 'touch' : 'mouse'})`, () => {
    test.use({ hasTouch: coarse });

    test(`#1132 — the Sessions caption and chip stay clear of its controls (${coarse ? 'touch' : 'mouse'})`, async ({ page }) => {
      await serveCrowdedSessions(page);
      for (const width of [641, 1200, 1440] as const) {
        const at = `${width}px, ${coarse ? 'touch' : 'mouse'}`;
        await openBoard(page, width, coarse);
        const header = (await assertHeadersClear(page, at)).find((h) => h.id === 'panel-sessions');
        expect(header?.headingText, `heading, ${at}`).toBe('Recent Sessions (12345 total)');
        await expect(page.getByRole('heading', { level: 2, name: 'Recent Sessions (12345 total)', exact: true }), `heading name, ${at}`)
          .toBeVisible();
        expect.soft(header?.headingWhole, `heading painted in full, ${at}`).toBe(true);
        expect.soft(header?.iconOnHeadingLine, `icon on "Recent Sessions", ${at}`).toBe(true);
        expect(header?.captionText, `caption, ${at}`).toContain('claude-sonnet-4-5-20250929');
        expect.soft(header?.captionWhole, `caption painted in full, ${at}`).toBe(true);
        expect(header?.chipBox, `chip, ${at}`).not.toBeNull();
        const a = header?.captionBox;
        const b = header?.chipBox;
        expect.soft(a != null && b != null && (a.right <= b.left + 0.5 || b.right <= a.left + 0.5 || a.bottom <= b.top + 0.5 || b.bottom <= a.top + 0.5),
          `caption clear of the chip, ${at}`).toBe(true);
        expect.soft(await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth),
          `no document overflow, ${at}`).toBeLessThanOrEqual(0);
      }
    });
  });
}

for (const { w, mode } of MODE_AT) {
  test(`board mode is ${mode} and no x-overflow at ${w}px`, async ({ page }) => {
    await page.setViewportSize({ width: w, height: 900 });
    await page.goto('/');
    await expect(page.locator('.dash-grid')).toHaveAttribute('data-board-mode', mode);
    const noOverflow = await page.evaluate(
      () => document.documentElement.scrollWidth <= window.innerWidth + 1,
    );
    expect(noOverflow, `no horizontal document overflow at ${w}px`).toBe(true);
    if (mode !== 'stack') {
      // The live grid (not the skeleton) carries data-panel-host.
      await expect(
        page.locator('.panel-host[data-panel-host="sessions"]'),
      ).toBeVisible();
      const sessions = await page
        .locator('.panel-host[data-panel-host="sessions"]').getAttribute('data-span');
      const trend = await page
        .locator('.panel-host[data-panel-host="trend"]').getAttribute('data-span');
      expect(sessions).toBe(mode === 'intermediate' ? '12' : '6');
      expect(trend).toBe(mode === 'intermediate' ? '6' : '3');
    }
  });
}

// The prefs persistence contract (src/store/store.ts): key
// `ccusage.dashboard.prefs`, panelOrder is a GridPanelId[], and
// panelOrderSchemaVersion pinned to CURRENT (6) so applyPanelOrderMigration is
// a no-op and reconcilePanelOrder preserves the seeded positions verbatim.
const PREFS_KEY = 'ccusage.dashboard.prefs';
const MIDDLE_SESSIONS_ORDER = [
  'trend', 'sessions', 'projects',
  'daily', 'cache-report', 'weekly', 'monthly', 'blocks', 'forecast',
  'alerts',
];

test('intermediate tall row keeps Sessions on its own row even when reordered', async ({ page }) => {
  // Persist a tall order with Sessions in the MIDDLE, then load at an
  // intermediate width. Dense flow must still give Sessions a full-width row
  // and pair Trend/Projects.
  await page.addInitScript(
    ({ key, order }) => {
      localStorage.setItem(
        key,
        JSON.stringify({ panelOrder: order, panelOrderSchemaVersion: 6 }),
      );
    },
    { key: PREFS_KEY, order: MIDDLE_SESSIONS_ORDER },
  );
  await page.setViewportSize({ width: 1024, height: 900 });
  await page.goto('/');
  await expect(page.locator('.dash-grid')).toHaveAttribute('data-board-mode', 'intermediate');
  // Confirm the seeded (middle-Sessions) DOM order actually took effect.
  const tallOrder = await page.locator('.bento-row.row-tall .panel-host').evaluateAll(
    (nodes) => nodes.map((n) => (n as HTMLElement).dataset.panelHost),
  );
  expect(tallOrder).toEqual(['trend', 'sessions', 'projects']);
  const grid = await page.locator('.bento-row.row-tall').boundingBox();
  const sessions = await page.locator('.panel-host[data-panel-host="sessions"]').boundingBox();
  expect(sessions && grid).toBeTruthy();
  // Sessions occupies ~the full row width (its own row) despite sitting in the
  // middle of the stored order — the dense-flow determinism guarantee.
  expect(sessions!.width).toBeGreaterThan(grid!.width * 0.9);
});

// #293 S2 — the Sessions Cost column must never be clipped behind the
// overflow-x valve (SESS-1), across the stack/intermediate/bento table-mode
// bands, and the row must be keyboard-openable via its title button (A11Y-2).
// The served fixture is mixed-model (a sonnet session alongside the opus ones,
// see bin/build-e2e-fixtures.py::build_second_model), so the 7-column tight
// case is exercised at 1440 (Sessions span-6 ≈ 650px body).
const COST_WIDTHS = [768, 899, 900, 1199, 1200, 1440, 1920];

for (const w of COST_WIDTHS) {
  test(`Sessions Cost is within the card body at ${w}px`, async ({ page }) => {
    await page.setViewportSize({ width: w, height: 900 });
    await page.goto('/');
    const body = page.locator('#panel-sessions .panel-body');
    await expect(body).toBeVisible();
    // The Cost cell is `td.num` WITHOUT `.cache` (Cache is `td.num.cache`, shed
    // — display:none — at the tight tier, where its boundingBox is null). This
    // selector targets Cost only, the rightmost priority column.
    const costCells = page.locator('#panel-sessions .sess-table tbody td.num:not(.cache)');
    await expect(costCells.first()).toBeVisible();
    const bb = (await body.boundingBox())!;
    const bodyRight = bb.x + bb.width;
    const n = await costCells.count();
    for (let i = 0; i < n; i++) {
      const box = (await costCells.nth(i).boundingBox())!;
      expect(box.x + box.width, `Cost cell ${i} right edge within body at ${w}px`)
        .toBeLessThanOrEqual(bodyRight + 1);
    }
    const overflow = await page.evaluate(
      () => document.documentElement.scrollWidth <= window.innerWidth + 1,
    );
    expect(overflow, `no x-overflow at ${w}px`).toBe(true);
  });
}

test('a session row opens its detail modal via the title button', async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto('/');
  const firstOpen = page.locator('#panel-sessions .sess-open-title').first();
  await expect(firstOpen).toBeVisible();
  await firstOpen.focus();
  await page.keyboard.press('Enter');
  // The modal shell renders <div role="dialog" aria-modal="true"> (Modal.tsx).
  await expect(page.locator('[role="dialog"]').first()).toBeVisible();
});

test('a representative session title is readable at the 1440px span-6 layout', async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto('/');
  const representativeTitle = 'Main prompt 0 spawning a subagent.';
  expect(representativeTitle.length).toBeGreaterThanOrEqual(30);
  expect(representativeTitle.length).toBeLessThanOrEqual(36);
  const titleBtn = page.getByRole('button', {
    name: `Open session details: ${representativeTitle}`,
  });
  await expect(titleBtn).toHaveCount(1);
  await expect(titleBtn).toBeVisible();
  const geometry = await titleBtn.evaluate(
    (el) => ({
      clientWidth: el.clientWidth,
      scrollWidth: el.scrollWidth,
      clientHeight: el.clientHeight,
      scrollHeight: el.scrollHeight,
    }),
  );
  expect(geometry.scrollWidth).toBeLessThanOrEqual(geometry.clientWidth + 1);
  expect(geometry.scrollHeight).toBeLessThanOrEqual(geometry.clientHeight + 1);

  const rowHeights = await page.locator('#panel-sessions .sess-table tbody tr').evaluateAll(
    (rows) => rows.map((row) => row.getBoundingClientRect().height),
  );
  expect(Math.max(...rowHeights) - Math.min(...rowHeights)).toBeLessThanOrEqual(1);
});

test('the densest All-source Sessions variant keeps labels, titles, and Cost in bounds', async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto('/');
  await page.getByRole('radio', { name: 'All (partial)' }).click();
  await expect(page.locator('#panel-sessions')).toHaveAttribute('data-source', 'all');

  const representativeTitle = 'Main prompt 0 spawning a subagent.';
  const titleBtn = page.getByRole('button', {
    name: `Open claude session details: ${representativeTitle}`,
  });
  await expect(titleBtn).toHaveCount(1);
  const titleGeometry = await titleBtn.evaluate(
    (el) => ({
      clientWidth: el.clientWidth,
      scrollWidth: el.scrollWidth,
      clientHeight: el.clientHeight,
      scrollHeight: el.scrollHeight,
    }),
  );
  expect(titleGeometry.scrollWidth).toBeLessThanOrEqual(titleGeometry.clientWidth + 1);
  expect(titleGeometry.scrollHeight).toBeLessThanOrEqual(titleGeometry.clientHeight + 1);

  const body = page.locator('#panel-sessions .panel-body');
  const bodyBox = (await body.boundingBox())!;
  const costRights = await page.locator(
    '#panel-sessions .sess-table tbody td.num:not(.cache)',
  ).evaluateAll((cells) => cells.map((cell) => cell.getBoundingClientRect().right));
  expect(costRights.every((right) => right <= bodyBox.x + bodyBox.width + 1)).toBe(true);

  const sourceLabels = await page.locator(
    '#panel-sessions .sess-table tbody .source-chip',
  ).evaluateAll((chips) => chips.map((chip) => chip.textContent?.trim()));
  expect(sourceLabels).toContain('Claude');
  expect(sourceLabels).toContain('Codex');

  const rowHeights = await page.locator('#panel-sessions .sess-table tbody tr').evaluateAll(
    (rows) => rows.map((row) => row.getBoundingClientRect().height),
  );
  expect(Math.max(...rowHeights) - Math.min(...rowHeights)).toBeLessThanOrEqual(1);
  expect(await page.evaluate(
    () => document.documentElement.scrollWidth <= window.innerWidth + 1,
  )).toBe(true);
});

// #293 S3 — stacked-card summary bounds. Fixture-independent computed-style
// ENGAGEMENT + the same-page collapse resize (JSDOM can't evaluate @media/
// attribute-scoped CSS). Exact slice counts live in vitest; full real-data
// page density is the ui-qa gate.
//
// NOTE: defaultPrefs() ships `blocksCollapsed: true` (paired with dailyCollapsed
// as a tested product default), so a fresh browser starts Blocks COLLAPSED —
// which S3 makes the ~280px glanceable summary (the default view). Expanding
// (blocksCollapsed:false) shows more within a taller 480px bound. Both bounded.

test('default (collapsed) Blocks = 280px glance <900, released ≥900, same-page 899→900→899', async ({ page }) => {
  // No seed: the default stacked view is collapsed = the 280px glance. Also the
  // persisted-collapse-across-the-900-boundary regression (Codex F7).
  await page.setViewportSize({ width: 899, height: 844 });
  await page.goto('/');
  const body = page.locator('#panel-blocks .panel-body');
  await expect(body).toBeVisible();
  await expect(page.locator('.dash-grid')).toHaveAttribute('data-board-mode', 'stack');
  expect(await body.evaluate((el) => getComputedStyle(el).maxHeight)).toBe('280px');
  await page.setViewportSize({ width: 900, height: 844 });
  await expect(page.locator('.dash-grid')).toHaveAttribute('data-board-mode', 'intermediate');
  expect(await body.evaluate((el) => getComputedStyle(el).maxHeight)).not.toBe('280px');
  await page.setViewportSize({ width: 899, height: 844 });
  await expect(page.locator('.dash-grid')).toHaveAttribute('data-board-mode', 'stack');
  expect(await body.evaluate((el) => getComputedStyle(el).maxHeight)).toBe('280px');
});

test('expanded (blocksCollapsed=false) Blocks = 480px bounded scroll <900, released ≥900', async ({ page }) => {
  await page.addInitScript(({ key }) => {
    const raw = localStorage.getItem(key);
    const prefs = raw ? JSON.parse(raw) : {};
    prefs.blocksCollapsed = false;
    localStorage.setItem(key, JSON.stringify(prefs));
  }, { key: 'ccusage.dashboard.prefs' });
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto('/');
  const body = page.locator('#panel-blocks .panel-body');
  await expect(page.locator('.dash-grid')).toHaveAttribute('data-board-mode', 'stack');
  expect(await body.evaluate((el) => getComputedStyle(el).maxHeight)).toBe('480px');
  await page.setViewportSize({ width: 1024, height: 844 });
  await expect(page.locator('.dash-grid')).toHaveAttribute('data-board-mode', 'intermediate');
  expect(await body.evaluate((el) => getComputedStyle(el).maxHeight)).not.toBe('480px');
});

test('stacked Weekly/Monthly render at most CAP periods; all rows ≥900', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto('/');
  const wkStack = await page.locator('#panel-weekly .period').count();
  const moStack = await page.locator('#panel-monthly .period').count();
  expect(wkStack).toBeLessThanOrEqual(3);
  expect(moStack).toBeLessThanOrEqual(3);
  await page.setViewportSize({ width: 1024, height: 844 });
  await expect(page.locator('.dash-grid')).toHaveAttribute('data-board-mode', 'intermediate');
  const wkWide = await page.locator('#panel-weekly .period').count();
  // At ≥900 no slice: never fewer than the stack view showed.
  expect(wkWide).toBeGreaterThanOrEqual(wkStack);
});
