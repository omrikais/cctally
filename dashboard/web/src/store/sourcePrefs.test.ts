import { beforeEach, describe, expect, it, vi } from 'vitest';
import { SOURCE_STORAGE_KEY, savedActiveSource, saveActiveSource } from './sourcePrefs';

beforeEach(() => {
  localStorage.clear();
  vi.unstubAllGlobals();
});

describe('sourcePrefs — savedActiveSource bootstrap precedence (§5.1)', () => {
  it('a valid stored literal wins', () => {
    for (const v of ['claude', 'codex', 'antigravity', 'all'] as const) {
      localStorage.setItem(SOURCE_STORAGE_KEY, v);
      expect(savedActiveSource()).toBe(v);
    }
  });

  it('missing key → nothing saved', () => {
    expect(savedActiveSource()).toBeNull();
  });

  it('unknown / wrong-case / garbage stored value → nothing saved', () => {
    for (const bad of ['ALL', 'openai', 'Claude', '', '{"x":1}', '["all"]', 'null']) {
      localStorage.setItem(SOURCE_STORAGE_KEY, bad);
      expect(savedActiveSource()).toBeNull();
    }
  });

  it('a throwing localStorage.getItem → nothing saved (no crash)', () => {
    vi.stubGlobal('localStorage', {
      getItem: () => {
        throw new Error('private mode');
      },
      setItem: () => {},
    });
    expect(savedActiveSource()).toBeNull();
  });
});

describe('sourcePrefs — saveActiveSource', () => {
  it('round-trips through load', () => {
    saveActiveSource('codex');
    expect(savedActiveSource()).toBe('codex');
    saveActiveSource('all');
    expect(savedActiveSource()).toBe('all');
  });

  it('persists a BARE literal (not JSON-encoded)', () => {
    saveActiveSource('codex');
    expect(localStorage.getItem(SOURCE_STORAGE_KEY)).toBe('codex');
  });

  it('a throwing localStorage.setItem is swallowed (no crash)', () => {
    vi.stubGlobal('localStorage', {
      getItem: () => null,
      setItem: () => {
        throw new Error('quota exceeded');
      },
    });
    expect(() => saveActiveSource('all')).not.toThrow();
  });
});
