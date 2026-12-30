// #294 S5 — persisted global source selection.
//
// A tiny localStorage-backed pure-IO module mirroring outlineWidth.ts. The
// store seeds `activeSource` from `savedActiveSource()` and persists via
// `saveActiveSource()` on every SET_ACTIVE_SOURCE that is a choice.
//
// Bootstrap precedence (§5.1): a stored value that is exactly one of the
// selections wins; anything else (missing, unknown, malformed) starts at
// 'claude'. #1146: with nothing valid stored, the store then adopts the wire
// `default_source` once, without saving it (`UIState.sourceChoice`). The value
// is a BARE literal, not JSON, so a "garbage" stored value is simply a string
// that fails the membership check.

import { isSelection, type SourceSelection } from '../lib/providers';

// New surface → the `cctally:<area>:<name>` namespace (matching
// BASKET_STORAGE_KEY's colon form), NOT the legacy `ccusage.*` prefs blob.
export const SOURCE_STORAGE_KEY = 'cctally:dashboard:source';

// The persisted selection, or null when absent / unknown / malformed /
// storage-unavailable (private mode, quota, bad value).
export function savedActiveSource(): SourceSelection | null {
  try {
    const raw = localStorage.getItem(SOURCE_STORAGE_KEY);
    return isSelection(raw) ? raw : null;
  } catch {
    // localStorage unavailable / corrupt → nothing saved.
    return null;
  }
}

// Persist the selection (a bare literal). Swallows the rare localStorage
// exceptions (private-mode getItem/setItem throw, quota-exceeded setItem).
export function saveActiveSource(v: SourceSelection): void {
  try {
    localStorage.setItem(SOURCE_STORAGE_KEY, v);
  } catch {
    // localStorage unavailable → the selection just won't survive a reload.
  }
}
