// @vitest-environment jsdom
import { describe, it, expect, beforeEach, afterEach } from 'vitest';
import { createElement } from 'react';
import { act, fireEvent, render } from '@testing-library/react';
import { SessionsControls } from '../components/SessionsControls';
import { _resetForTests, dispatch, getState, updateSnapshot, type Action } from './store';
import type { Envelope } from '../types/envelope';
import fixture from '../../__tests__/fixtures/envelope.json';
import {
  _resetForTests as _resetKeymap,
  installGlobalKeydown,
  uninstallGlobalKeydown,
  registerKeymap,
} from './keymap';
import { buildGlobalKeyBindings } from './globalBindings';

describe('D2: globals are inert while a chrome overlay is open', () => {
  beforeEach(() => {
    localStorage.clear();
    _resetForTests();
    _resetKeymap();
    installGlobalKeydown();
    registerKeymap(buildGlobalKeyBindings());
  });
  afterEach(() => { uninstallGlobalKeydown(); });

  it('q does not fire tryQuit under chromeOverlayOpen', () => {
    const guard = buildGlobalKeyBindings().find((b) => b.key === 'q')!.when!;
    expect(guard()).toBe(true);                       // baseline: fires
    dispatch({ type: 'INCREMENT_CHROME_OVERLAY' });
    expect(guard()).toBe(false);                      // suppressed
  });
  it('q also suppressed under an open panel modal / input mode', () => {
    const guard = buildGlobalKeyBindings().find((b) => b.key === 'q')!.when!;
    dispatch({ type: 'OPEN_MODAL', kind: 'daily' });
    expect(guard()).toBe(false);
  });
  it('doctor (d) is suppressed under chromeOverlayOpen', () => {
    const guard = buildGlobalKeyBindings().find((b) => b.key === 'd')!.when!;
    expect(guard()).toBe(true);
    dispatch({ type: 'INCREMENT_CHROME_OVERLAY' });
    expect(guard()).toBe(false);
  });
  it('collapse (c) is suppressed under chromeOverlayOpen', () => {
    const guard = buildGlobalKeyBindings().find((b) => b.key === 'c')!.when!;
    expect(guard()).toBe(true);
    dispatch({ type: 'INCREMENT_CHROME_OVERLAY' });
    expect(guard()).toBe(false);
  });
});

// #1198 — the Codex/All source-detail modal (a Codex block, session or project
// detail) owns the screen exactly like a panel modal, but it lives in its own
// slot (`openSourceDetail`), which the #207 D2 guards never read. Pressing `a`
// beneath a block detail opened by the Blocks digit moved the account focus,
// and the open detail re-fetched another account's block; a digit beneath it
// opened a second modal. Every dashboard global must stay inert while it is open.
describe('#1198: globals are inert while a source detail is open', () => {
  beforeEach(() => {
    localStorage.clear();
    _resetForTests();
    _resetKeymap();
    installGlobalKeydown();
    registerKeymap(buildGlobalKeyBindings());
  });
  afterEach(() => { uninstallGlobalKeydown(); });

  // One key per distinct guard: `a` stands for `_globalKeyGuard` (digits, a, v,
  // r, q, n, N, e), `c` for the collapse key's own guard; `d` is in the doctor
  // table below, `S`/`B` in their own suites, `s` in SettingsOverlay's.
  it.each(['a', 'c'])(
    '%s is suppressed under an open source detail and fires again once it closes',
    (key) => {
      const guard = buildGlobalKeyBindings().find((b) => b.key === key)!.when!;
      expect(guard()).toBe(true);
      dispatch({ type: 'OPEN_SOURCE_DETAIL', source: 'codex', resource: 'block', key: 'block:x' });
      expect(guard()).toBe(false);
      dispatch({ type: 'CLOSE_SOURCE_DETAIL' });
      expect(guard()).toBe(true);
    },
  );

  it('a digit pressed beneath a source detail opens no second modal', () => {
    updateSnapshot(fixture as unknown as Envelope);
    document.dispatchEvent(new KeyboardEvent('keydown', { key: '2', bubbles: true, cancelable: true }));
    expect(getState().openModal).toBe('trend'); // non-vacuity: the digit works with no detail open
    dispatch({ type: 'CLOSE_MODAL' });
    dispatch({ type: 'OPEN_SOURCE_DETAIL', source: 'codex', resource: 'block', key: 'block:x' });
    document.dispatchEvent(new KeyboardEvent('keydown', { key: '2', bubbles: true, cancelable: true }));
    expect(getState().openModal).toBeNull();
    expect(getState().openSourceDetail?.key).toBe('block:x');
  });

  // The Sessions filter `f` and search `/` keys register their own guards in
  // SessionsControls. Beneath a source detail they moved keyboard focus out of
  // the dialog into a hidden input, so typing filtered the Sessions list.
  it.each([['f', 'filter'], ['/', 'search']] as const)(
    '%s opens no Sessions input beneath a source detail, and works once it closes',
    (key, mode) => {
      render(createElement(SessionsControls));
      act(() => { dispatch({ type: 'OPEN_SOURCE_DETAIL', source: 'codex', resource: 'block', key: 'block:x' }); });
      act(() => { fireEvent.keyDown(document, { key }); });
      expect(getState().inputMode).toBeNull();
      expect(document.activeElement?.tagName).not.toBe('INPUT');
      act(() => { dispatch({ type: 'CLOSE_SOURCE_DETAIL' }); });
      act(() => { fireEvent.keyDown(document, { key }); });
      expect(getState().inputMode).toBe(mode); // non-vacuity
    },
  );
});

// The doctor key's composite guard (spec §6.4, Codex M5): `d` must stay inert
// under a panel modal, the update modal and either text-input mode, not only
// under a chrome overlay — otherwise the doctor modal opens on top of another
// modal or swallows a `d` typed into the filter/search box.
describe('doctor (d) composite guard', () => {
  beforeEach(() => {
    localStorage.clear();
    _resetForTests();
    _resetKeymap();
    installGlobalKeydown();
    registerKeymap(buildGlobalKeyBindings());
  });
  afterEach(() => { uninstallGlobalKeydown(); });

  const pressD = (): void => {
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'd', bubbles: true, cancelable: true }));
  };
  const doctorGuard = () => buildGlobalKeyBindings().find((b) => b.key === 'd')!.when!;

  it('opens the doctor modal when nothing else owns the keyboard', () => {
    expect(doctorGuard()()).toBe(true);
    pressD();
    expect(getState().doctorModalOpen).toBe(true);
  });

  it.each<[string, Action, Action]>([
    ['an open panel modal', { type: 'OPEN_MODAL', kind: 'daily' }, { type: 'CLOSE_MODAL' }],
    ['an open source detail',
      { type: 'OPEN_SOURCE_DETAIL', source: 'codex', resource: 'block', key: 'block:x' },
      { type: 'CLOSE_SOURCE_DETAIL' }],
    ['the update modal', { type: 'OPEN_UPDATE_MODAL' }, { type: 'CLOSE_UPDATE_MODAL' }],
    ['filter input mode', { type: 'SET_INPUT_MODE', mode: 'filter' }, { type: 'SET_INPUT_MODE', mode: null }],
    ['search input mode', { type: 'SET_INPUT_MODE', mode: 'search' }, { type: 'SET_INPUT_MODE', mode: null }],
  ])('is suppressed under %s and fires again once it closes', (_label, open, close) => {
    dispatch(open);
    expect(doctorGuard()()).toBe(false);
    pressD();
    expect(getState().doctorModalOpen).toBe(false);
    dispatch(close);
    expect(doctorGuard()()).toBe(true);
    pressD();
    expect(getState().doctorModalOpen).toBe(true);
  });
});
