// @vitest-environment jsdom
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { _resetForTests, dispatch, getState, updateSnapshot } from './store';
import { SOURCE_STORAGE_KEY } from './sourcePrefs';
import type { Envelope } from '../types/envelope';

beforeEach(() => {
  localStorage.clear();
  _resetForTests();
});

describe('store activeSource — bootstrap seeding (§5.1)', () => {
  it('defaults to claude when no stored value', () => {
    expect(getState().activeSource).toBe('claude');
  });

  it('seeds from a valid stored selection', () => {
    localStorage.setItem(SOURCE_STORAGE_KEY, 'codex');
    _resetForTests();
    expect(getState().activeSource).toBe('codex');
  });

  it('an invalid stored value seeds claude', () => {
    localStorage.setItem(SOURCE_STORAGE_KEY, 'openai');
    _resetForTests();
    expect(getState().activeSource).toBe('claude');
  });
});

describe('store activeSource — SET_ACTIVE_SOURCE', () => {
  it('updates state and persists to localStorage', () => {
    dispatch({ type: 'SET_ACTIVE_SOURCE', source: 'codex' });
    expect(getState().activeSource).toBe('codex');
    expect(localStorage.getItem(SOURCE_STORAGE_KEY)).toBe('codex');

    dispatch({ type: 'SET_ACTIVE_SOURCE', source: 'all' });
    expect(getState().activeSource).toBe('all');
    expect(localStorage.getItem(SOURCE_STORAGE_KEY)).toBe('all');
  });

  it('setting the same value is a no-op write (identity-gated, like basket persistence)', () => {
    dispatch({ type: 'SET_ACTIVE_SOURCE', source: 'codex' });
    const spy = vi.spyOn(Storage.prototype, 'setItem');
    dispatch({ type: 'SET_ACTIVE_SOURCE', source: 'codex' });
    expect(spy).not.toHaveBeenCalledWith(SOURCE_STORAGE_KEY, 'codex');
    // state identity is preserved (no needless emit) on a same-value dispatch
    const before = getState();
    dispatch({ type: 'SET_ACTIVE_SOURCE', source: 'codex' });
    expect(getState()).toBe(before);
    spy.mockRestore();
  });

  it('never reconciles against an envelope (no auto-switch machinery here)', () => {
    dispatch({ type: 'SET_ACTIVE_SOURCE', source: 'codex' });
    // A no-op action must not touch activeSource.
    dispatch({ type: 'CLOSE_MODAL' });
    expect(getState().activeSource).toBe('codex');
  });
});

// #1146 §6.10 — someone who uses only Codex or Antigravity must not land on an
// empty Claude tab, and nobody's own choice may be replaced.
describe('store activeSource — first visit', () => {
  let frames = 0;
  const frame = (over: Record<string, unknown>): void => {
    frames += 1;
    updateSnapshot({
      generated_at: `2026-08-16T00:00:00.${String(frames).padStart(3, '0')}Z`,
      sources: {}, ...over,
    } as unknown as Envelope);
  };
  const pending = { default_source: 'claude', default_source_pending: true };

  it('waits while the server is undecided, then adopts its default once without saving it', () => {
    frame({ ...pending, hydrating: true });
    frame(pending);
    expect(getState().activeSource).toBe('claude');
    frame({ default_source: 'antigravity' });
    expect(getState().activeSource).toBe('antigravity');
    expect(localStorage.getItem(SOURCE_STORAGE_KEY)).toBeNull();
    // A later frame with another answer does not move the page again.
    frame({ default_source: 'codex' });
    expect(getState().activeSource).toBe('antigravity');
  });

  it.each(['claude', 'codex', 'antigravity', 'all'] as const)(
    'a saved %s wins over the default', (saved) => {
      localStorage.setItem(SOURCE_STORAGE_KEY, saved);
      _resetForTests();
      frame({ default_source: saved === 'codex' ? 'antigravity' : 'codex' });
      expect(getState().activeSource).toBe(saved);
    });

  it.each(['claude', 'codex', 'all'] as const)(
    'choosing %s while the page still loads is saved and ends the adoption', (choice) => {
      frame({ ...pending, hydrating: true });
      dispatch({ type: 'SET_ACTIVE_SOURCE', source: choice });
      expect(localStorage.getItem(SOURCE_STORAGE_KEY)).toBe(choice);
      frame({ default_source: 'antigravity' });
      expect(getState().activeSource).toBe(choice);
    });

  it.each(['all', 'unheard-of', undefined])('ignores %s as a default', (value) => {
    frame({ default_source: value });
    expect(getState().activeSource).toBe('claude');
  });
});
