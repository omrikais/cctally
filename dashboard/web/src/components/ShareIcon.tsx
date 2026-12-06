// Reusable share-affordance button rendered in panel headers and modal
// headers for every share-capable panel (spec §6.1, plan §M1.9).
//
// The button is intentionally dumb: it owns no store state, no modal
// plumbing. The caller wires `onClick` to `dispatch(openShareModal(...))`
// — keeps the component reusable across panels and modals without
// hardcoding the trigger-id convention.
//
// a11y:
//   - `aria-label` is `shareReportTitle(panel)`: it names the destination
//     report, and it is exactly the title of the share dialog the button
//     opens, so a screen reader announces the report the user is about to
//     export. It is derived from `panel` alone; no caller supplies a label,
//     so the button and the dialog cannot drift apart (#888 S3).
//   - `title` names the Shift+S gesture only where `keyboardShare.ts` makes
//     it work: on a panel card (`placement="panel"`) above the mobile
//     breakpoint. Shift+S shares the focused panel card, is inert while a
//     modal is open and at phone width, so a modal-header button and a
//     panel card at <=640px read plain `Share`. `useIsMobile()` reads the
//     same `MOBILE_MEDIA_QUERY` as the binding's mobile gate, so the hint
//     appears and disappears at the width the shortcut does.
//   - `data-share-panel` — CSS / future keyboard-test hook.
//   - `triggerId` (optional) — sets `id=<triggerId>` on the button so
//     `ShareModalRoot`'s focus-restore (spec §12.8) can re-resolve the
//     trigger element via `document.getElementById(triggerId)`. Callers
//     pass the SAME string they pass as the 2nd arg of
//     `dispatch(openShareModal(panel, triggerId))`.
//   - `dataTestId` (optional) — sets `data-testid=<dataTestId>` on the
//     button so tests nested inside an enclosing `<section onClick>`
//     can target the share button directly without a wrapper element.
import { useSyncExternalStore, type MouseEvent } from 'react';
import { useIsMobile } from '../hooks/useIsMobile';
import { getState, subscribeStore } from '../store/store';
import { shareReportTitle } from '../share/panelLabels';
import { isSharePanelAllowed, type SharePanelId } from '../share/types';

interface Props {
  panel: SharePanelId;
  // Where the button sits: a panel card's header or a modal header. Only a
  // panel-card button may advertise the Shift+S shortcut (see a11y above).
  placement: 'panel' | 'modal';
  onClick: () => void;
  triggerId?: string;
  dataTestId?: string;
}

export function ShareIcon({ panel, placement, onClick, triggerId, dataTestId }: Props) {
  // #294 S5 §7 — the per-source share matrix gates the affordance itself, not
  // just the keyboard `S` binding. A (source, panel) pair absent from
  // SHARE_PANEL_MATRIX renders NO share button at all — not merely an inert
  // one — so any pair removed from the matrix cannot reach the server (whose
  // capability error is only a backstop). This is
  // the SINGLE chokepoint for every panel/modal ShareIcon callsite, mirroring
  // the gate in keyboardShare.ts. Reads active source the component-layer way
  // (like HeroStrip) rather than importing the panels/ hook.
  const activeSource = useSyncExternalStore(subscribeStore, () => getState().activeSource);
  // Called before the early return below so the hook order never changes.
  const isMobile = useIsMobile();
  if (!isSharePanelAllowed(activeSource, panel)) return null;

  // Stop the click from bubbling to the enclosing panel/modal section.
  // Most panels treat any in-section click as "open the panel modal,"
  // so without this guard the share button would also fire the panel
  // modal alongside the dispatch its caller wanted. Mirrors the
  // `panel-collapse-toggle` callsite pattern.
  const handleClick = (e: MouseEvent<HTMLButtonElement>) => {
    e.stopPropagation();
    onClick();
  };
  return (
    <button
      type="button"
      className="share-icon"
      data-share-panel={panel}
      aria-label={shareReportTitle(panel)}
      onClick={handleClick}
      title={placement === 'panel' && !isMobile ? 'Share (Shift+S)' : 'Share'}
      {...(triggerId ? { id: triggerId } : {})}
      {...(dataTestId ? { 'data-testid': dataTestId } : {})}
    >
      <svg width="14" height="14" viewBox="0 0 14 14" aria-hidden="true">
        <path
          d="M3 7h6m0 0L6.5 4.5M9 7L6.5 9.5"
          fill="none"
          stroke="currentColor"
          strokeWidth="1.5"
          strokeLinecap="round"
          strokeLinejoin="round"
        />
        <rect
          x="0.75"
          y="0.75"
          width="12.5"
          height="12.5"
          rx="1.5"
          fill="none"
          stroke="currentColor"
          strokeWidth="1"
        />
      </svg>
    </button>
  );
}
