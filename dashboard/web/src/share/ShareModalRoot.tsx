// Top-level overlay mounter for the share-modal layer (spec §6.1, plan
// §M1.11).
//
// This sits ALONGSIDE the existing <ModalRoot> in App.tsx and renders
// independently — opening the share modal does NOT close any underlying
// panel modal. Its z-index is higher than .modal-backdrop / .modal-card
// so it visually layers above the panel modal.
//
// Focus restoration (spec §12.8): when the share modal opens we capture
// the active element (the ShareIcon that fired the dispatch) into a ref.
// On close we re-focus that element. If the modal was opened via the
// `triggerId` slot (set by `dispatch(openShareModal(panel, triggerId))`)
// we prefer `document.getElementById(triggerId)?.focus()` since the
// `document.activeElement` capture racing with click → blur is flaky.
//
// Lazy-mount invariant: <ShareModal> is mounted ONLY when
// `state.shareModal !== null`. That keeps the dashboard's cold-start
// import graph free of share-modal child components (TemplateGallery,
// Knobs, PreviewPane, ActionBar) until the user actually clicks a
// ShareIcon — matches the spec's "minimal cold-start cost" guidance.
import { useEffect, useRef, useSyncExternalStore } from 'react';
import { dispatch, getState, subscribeStore } from '../store/store';
import { closeShareModal } from '../store/shareSlice';
import { ShareModal } from './ShareModal';
import { ComposerModal } from './ComposerModal';

export function ShareModalRoot() {
  const slot = useSyncExternalStore(subscribeStore, () => getState().shareModal);
  // Capture the element that opened the modal on FIRST mount of an open
  // slot; restore focus to it on close. Tracked across the slot's life so
  // an in-modal re-render does not re-capture.
  const triggerElementRef = useRef<HTMLElement | null>(null);
  const wasOpenRef = useRef(false);

  useEffect(() => {
    if (slot) {
      if (!wasOpenRef.current) {
        wasOpenRef.current = true;
        // Prefer the id passed via dispatch (stable, survives the
        // ShareIcon click → activeElement-blur race in JSDOM and some
        // browsers). Fall back to whatever currently has focus.
        const byId = slot.triggerId
          ? document.getElementById(slot.triggerId)
          : null;
        triggerElementRef.current =
          (byId as HTMLElement | null) ??
          (document.activeElement as HTMLElement | null);
      }
    } else if (wasOpenRef.current) {
      // Just closed. Restore focus to the captured trigger, then clear
      // the ref. Guard the call — the element may have unmounted (e.g.
      // panel order changed while the modal was open). When the
      // captured element is no longer in the DOM, fall back to
      // `document.body.focus()` so the screen-reader cursor doesn't
      // stay parked on whatever internal share-modal control had focus
      // last (which is about to unmount). Project precedent + spec
      // §12.8 + M4.4.
      wasOpenRef.current = false;
      const el = triggerElementRef.current;
      triggerElementRef.current = null;
      if (el && typeof el.focus === 'function' && document.contains(el)) {
        el.focus();
      } else {
        // Detached opener. Blur whatever is currently focused so the
        // screen-reader cursor doesn't stay parked on an
        // about-to-unmount internal control; then try
        // `document.body.focus()` (body needs `tabindex` to be the
        // real activeElement target on some browsers, but the blur
        // alone is enough — activeElement falls back to body). Both
        // calls are no-ops when the conditions don't apply.
        const active = document.activeElement as HTMLElement | null;
        if (active && typeof active.blur === 'function') active.blur();
        document.body.focus();
      }
    }
  }, [slot]);

  const close = () => dispatch(closeShareModal());
  // ComposerModal mounts in a sibling slot so it CAN layer above the share
  // modal, and the Escape layer table (docs/share-gotchas.md) orders the two
  // on that basis. Its mount/unmount is driven by `state.composerModal` (the
  // component subscribes itself and returns null when the slot is empty).
  //
  // #503 S4 — this comment used to name a "Customize…" path that opens the
  // composer from inside the share modal. No such path exists: the only two
  // entry points are `Shift+B` (which keyboardShare/keyboardBasket REFUSE
  // while the share modal is open) and the header BasketChip. The layering
  // support is real and stays; the entry point was aspirational. The gesture
  // is also `Shift+B`, not the bare `B` this previously advertised — an
  // unshifted key reaches a different surface entirely (#503 F30).
  return (
    <>
      {slot ? (
        <div
          id="share-modal-root"
          className="share-overlay"
          // Click-outside (on the backdrop, not on the modal card itself) closes
          // the modal. The card's own click handler stops propagation so clicks
          // inside the card don't bubble back here. stopPropagation() on the
          // overlay itself prevents any of those clicks from reaching the
          // underlying panel/modal (we don't want to accidentally swap which
          // panel modal is open while the share modal is up).
          onClick={(e) => {
            e.stopPropagation();
            if (e.target === e.currentTarget) close();
          }}
        >
          <ShareModal
            panel={slot.panel}
            source={slot.source}
            // `account` names a Codex account: only Codex publishes the
            // per-panel `account_scopes` read model. Claude's panels are
            // unfiltered under a focus, so qualifying their bodies would
            // assert a false scope. Current Week and Forecast are the exceptions:
            // the server scopes those reports through `claudeAccount`, and
            // refuses the field on every other panel.
            //
            // #556 S5 §5.12 — `all` joins Codex here. The server's All share
            // builder can scope its Codex half when given an account, and the
            // store now captures the All slot's CODEX focus, so a share taken
            // under a focused chip matches the view that produced it. Exporting
            // all-account data from a focused view is classified as a privacy
            // problem in this project, not a follow-up.
            account={slot.source === 'claude' ? null : slot.account}
            claudeAccount={slot.panel === 'current-week' || slot.panel === 'forecast'
              ? slot.claude_account ?? null : null}
            initialParams={slot.params}
            onClose={close}
          />
        </div>
      ) : null}
      <ComposerModal />
    </>
  );
}
