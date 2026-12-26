import { dispatch, getState } from './store';
import { triggerSync } from './sync';
import { stepMatch, tryQuit } from './actions';
import { openPanelByPosition } from '../lib/openPanelByPosition';
import { buildShareKeyBinding } from '../share/keyboardShare';
import { buildBasketKeyBindings } from '../share/keyboardBasket';
import { BENTO_MEDIA_QUERY } from '../lib/breakpoints';
import {
  focusSlotFor,
  nextAccountFocus,
  providerIsDecorated,
  resolveViewAccountFocus,
  sourceAccounts,
} from './accountFocus';
import type { Binding } from './keymap';
import type { DashboardSelection, SourceEntry, SourceName } from '../types/envelope';

// #294 S5 — the `v` cycle order for the global source selector. Dashboard-view
// scoped; the Conversations `v` (cycle focus mode) is view:'conversations' and
// unaffected. Guarded by `_globalKeyGuard` (inert under any modal / input mode /
// chrome overlay).
const SOURCE_CYCLE: readonly DashboardSelection[] = ['claude', 'codex', 'all'];

export function cycleActiveSource(): void {
  const cur = getState().activeSource;
  const idx = SOURCE_CYCLE.indexOf(cur);
  const next = SOURCE_CYCLE[(idx + 1) % SOURCE_CYCLE.length];
  dispatch({ type: 'SET_ACTIVE_SOURCE', source: next });
}

// #341 Task 4 — cycle the focused account within the active view (All →
// account₁ → … → accountₙ → All). A no-op when no chip row is visible to cycle.
//
// #556 S5 §5.6 — under All the shortcut cycles the CODEX row, because Codex is
// the provider whose focus filters every panel. When Codex is undecorated and
// only a Claude row is on screen, `a` cycles that row instead, so the shortcut
// is never inert beside a visible control. The slot it writes follows the view,
// never the provider alone.
export function cycleActiveAccount(): void {
  const s = getState();
  const selection = s.activeSource;
  const provider: SourceName | null = selection === 'all'
    ? (providerIsDecorated(s.snapshot, 'codex')
      ? 'codex'
      : providerIsDecorated(s.snapshot, 'claude') ? 'claude' : null)
    : selection;
  if (provider == null) return;
  const accounts = sourceAccounts(
    (s.snapshot?.sources?.[provider] ?? null) as SourceEntry<unknown> | null,
  );
  if (accounts == null) return;
  const current = resolveViewAccountFocus(s.snapshot, selection, provider, s.accountFocus);
  const next = nextAccountFocus(accounts, current);
  dispatch({
    type: 'SET_ACCOUNT_FOCUS',
    source: provider,
    slot: focusSlotFor(selection),
    account: next,
  });
}

// True in the desktop bento (>=900px), where per-card collapse is removed (A3).
// SSR/JSDOM-safe: no matchMedia → treat as "not bento" so `c` behaves as before.
function _isDesktopBento(): boolean {
  return typeof window !== 'undefined' && !!window.matchMedia
    && window.matchMedia(BENTO_MEDIA_QUERY).matches;
}

// The always-on dashboard key bindings, extracted out of main.tsx into a
// side-effect-free builder (#207 D1) so the drift-guard test can register
// the production bindings without booting SSE / createRoot. main.tsx calls
// `registerKeymap(buildGlobalKeyBindings())`; the result is the identical
// binding list it inlined before.

// All digit/letter globals are guarded against modals layered in their
// own root (`update.modalOpen`, `doctorModalOpen`) so a keystroke
// behind one of those modals doesn't dispatch a parallel panel modal
// into ModalRoot or fire `q`/`r` invisibly underneath. The Update and
// Doctor modals each manage their own `Escape` via modal-scope bindings,
// so closing them is unaffected by this guard. See
// `gotcha: project_global_hotkeys_modal_guard`.
//
// #207 D2: the guard now also blocks a panel modal (`openModal`), the
// search/filter input modes (`inputMode`), and the component-local chrome
// overlays Settings/Help (`chromeOverlayOpen`) — none of which it checked
// before, so `r`/`q`/`n`/`N`/digits used to fire underneath all of them.
export function _globalKeyGuard(): boolean {
  const s = getState();
  // Modal-layering guard only — the view gate (#156) now lives in the keymap
  // dispatcher (these panel globals are scope:'global' → default 'dashboard').
  // #1198: the Codex/All source-detail modal owns the screen like a panel
  // modal but lives in its own slot, so it is checked here too — otherwise `a`
  // re-focused the account beneath an open block detail and a digit opened a
  // second modal behind it.
  return !s.openModal && s.openSourceDetail == null && !s.update.modalOpen
    && !s.doctorModalOpen && s.inputMode === null && s.chromeOverlayOpen === 0;
}

// Doctor key (`d`) uses a composite guard per spec §6.4 (Codex M5):
// - !openModal      — a panel modal isn't currently up.
// - !update.modalOpen — the update modal (own root) isn't up.
// - inputMode === null — search/filter input modes own the keyboard.
// - chromeOverlayOpen === 0 — Settings/Help aren't up (#207 D2).
// The bare _globalKeyGuard pattern would let `d` fire through a
// panel modal or during text-input mode. The same triple guard the
// share/composer/basket keys use (see share/keyboardShare.ts).
export function _doctorOpenGuard(): boolean {
  const s = getState();
  if (s.openModal !== null) return false;
  if (s.openSourceDetail != null) return false; // #1198
  if (s.update.modalOpen) return false;
  if (s.inputMode !== null) return false;
  if (s.chromeOverlayOpen !== 0) return false;
  return true;
}

export function buildGlobalKeyBindings(): Binding[] {
  return [
    { key: '1', scope: 'global', when: _globalKeyGuard, action: () => openPanelByPosition(1) },
    { key: '2', scope: 'global', when: _globalKeyGuard, action: () => openPanelByPosition(2) },
    { key: '3', scope: 'global', when: _globalKeyGuard, action: () => openPanelByPosition(3) },
    { key: '4', scope: 'global', when: _globalKeyGuard, action: () => openPanelByPosition(4) },
    { key: '5', scope: 'global', when: _globalKeyGuard, action: () => openPanelByPosition(5) },
    { key: '6', scope: 'global', when: _globalKeyGuard, action: () => openPanelByPosition(6) },
    { key: '7', scope: 'global', when: _globalKeyGuard, action: () => openPanelByPosition(7) },
    { key: '8', scope: 'global', when: _globalKeyGuard, action: () => openPanelByPosition(8) },
    { key: '9', scope: 'global', when: _globalKeyGuard, action: () => openPanelByPosition(9) },
    // 10th panel — `0` follows the keyboard-shortcut "10 wraps to 0"
    // convention (mirrors how vim / many TUIs map digit keys). The same
    // `_globalKeyGuard` blocks it while update/doctor modals are open.
    { key: '0', scope: 'global', when: _globalKeyGuard, action: () => openPanelByPosition(10) },
    { key: 'r', scope: 'global', when: _globalKeyGuard, action: () => triggerSync() },
    // #294 S5 — cycle the global source (Claude → Codex → All → Claude). Same
    // modal/input guard as the other dashboard globals. Dashboard-view default
    // (the Conversations `v` cycles focus mode and is view-scoped).
    { key: 'v', scope: 'global', when: _globalKeyGuard, action: cycleActiveSource },
    // #341 Task 4 — cycle the focused account within a decorated source (Q6
    // Option A). Same modal/input guard; `cycleActiveAccount` no-ops on an
    // undecorated source, so a single-account install's `a` is inert.
    { key: 'a', scope: 'global', when: _globalKeyGuard, action: cycleActiveAccount },
    { key: 'q', scope: 'global', when: _globalKeyGuard, action: tryQuit },
    { key: 'n', scope: 'global', when: _globalKeyGuard, action: () => stepMatch(1) },
    { key: 'N', scope: 'global', when: _globalKeyGuard, action: () => stepMatch(-1) },
    // Doctor modal — composite guard (see _doctorOpenGuard above).
    // `view:'any'` (#156): all-views chrome; without it this scope:'global'
    // binding would regress to dashboard-only.
    { key: 'd', scope: 'global', view: 'any', when: _doctorOpenGuard, action: () => dispatch({ type: 'OPEN_DOCTOR_MODAL' }) },
    // #620 S2 D6 — the on-demand diagnosis. `scope:'global'` with the default
    // 'dashboard' view, deliberately NOT `view:'any'`: the conversations reader
    // already binds `e` to "next error", and the dispatcher's view gate is what
    // keeps the two from colliding. The plain `_globalKeyGuard` is right here
    // (unlike `d`'s composite one), because this key opens a PANEL modal, so it
    // must also be inert while the Doctor modal is up.
    { key: 'e', scope: 'global', when: _globalKeyGuard, action: () => dispatch({ type: 'OPEN_MODAL', kind: 'explain' }) },
    // Share v2 (spec §12.1). Opens the share modal for the focused panel.
    // Guards (composer/share/panel modals empty, no input mode, focus on a
    // share-capable panel, not mobile) live inside buildShareKeyBinding so
    // tests can drive them through the same module main.tsx wires up.
    buildShareKeyBinding(),
    // Share v2 (spec §12.1). `B` opens the composer modal. Same guard
    // surface as `S` except the composer is global (no panel focus
    // resolution). Uppercase-only (mirrors the `S`-vs-`s` precedent;
    // lowercase `b` stays free for future per-panel use).
    ...buildBasketKeyBindings(),
    {
      key: 'c',
      scope: 'sessions',
      // scope:'sessions' → default 'dashboard'; the dispatcher gates the view.
      // chromeOverlayOpen === 0 keeps `c` inert under Settings/Help (#207 D2).
      // #264 S4 (A3): !_isDesktopBento() makes `c` inert >=900px, matching the
      // hidden collapse chevron — desktop `c` must not mutate sessionsCollapsed.
      // #1198: inert under the source-detail modal too, like a panel modal.
      when: () => !getState().openModal && getState().openSourceDetail == null
        && getState().chromeOverlayOpen === 0 && !_isDesktopBento(),
      action: () => {
        const cur = getState().prefs.sessionsCollapsed;
        dispatch({ type: 'SAVE_PREFS', patch: { sessionsCollapsed: !cur } });
      },
    },
  ];
}
