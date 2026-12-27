// Spec §6.6 — gallery tile's "presets ▾" affordance.
//
// M2 surfaces saved presets for the current panel; M4.3 adds the
// "Recent shares" history group below them. Both fetched lazily on open
// so the modal mount stays cheap.
//
// Picking a preset OR a history row calls `onPick(template_id, options)`;
// the parent (ShareModal) overwrites its local recipe state. History
// rows never auto-export — spec §6.6 mandates re-confirm. The "Manage
// presets…" footer item invokes `onManage()` so the parent can hoist
// <ManagePresetsModal>.
//
// Close-on-outside-click follows the M1 modal precedent (mousedown on
// document, ignored when the click lands inside our container). We do
// NOT register an overlay-scope Esc binding — that would steal Esc
// from the share modal's own close handler. Esc closes the modal
// (which un-mounts this dropdown); for "just close the menu" the user
// re-clicks the trigger or any other element.
import { useEffect, useMemo, useRef, useState } from 'react';
import {
  listPresets,
  listHistory,
  isComposedHistoryRow,
  type PresetRecord,
  type HistoryRecord,
  ShareApiError,
} from './presetsApi';
import { useKeymap } from '../hooks/useKeymap';
import type { SharePanelId, ShareOptions } from './types';
import { sameShareScope, SELECTION_LABEL } from './types';
import type { DashboardSelection } from '../types/envelope';

interface Props {
  panel: SharePanelId;
  source?: DashboardSelection;
  account?: string | null;
  claudeAccount?: string | null;
  onPick: (template_id: string, options: ShareOptions) => void;
  onManage: () => void;
}

// #503 S4 §3.1 — a DURABLE focus-restore target for <ManagePresetsModal>.
// The dialog used to restore to whatever was active when it opened, which is
// the "Manage presets…" menuitem below; that menuitem unmounts as the dialog
// opens, so the captured node was always detached and the restore always fell
// into its blur-and-focus-body fallback. This trigger outlives the dropdown.
export const SHARE_PRESETS_TRIGGER_ID = 'share-presets-trigger';

// Render the dropdown's history timestamp in the user's locale. Falls
// back to the raw ISO string when the parse fails (defensive — the
// server always emits valid ISO-8601, but a future schema change
// shouldn't blow up the menu).
function formatHistoryTimestamp(isoUtc: string): string {
  const d = new Date(isoUtc);
  if (Number.isNaN(d.getTime())) return isoUtc;
  return d.toLocaleString();
}

export function PresetDropdown({
  panel, source = 'claude', account, claudeAccount, onPick, onManage,
}: Props) {
  const [open, setOpen] = useState(false);
  const [presets, setPresets] = useState<Record<string, PresetRecord>>({});
  const [history, setHistory] = useState<HistoryRecord[]>([]);
  const [error, setError] = useState<string | null>(null);
  const containerRef = useRef<HTMLDivElement | null>(null);

  // Lazy fetch on open. Re-fetch on panel change so switching panels
  // (rare — the modal is per-panel) doesn't show stale presets/history.
  //
  // Presets + history fetched in parallel via Promise.all so the
  // dropdown shows everything in one render — no flicker between the
  // two groups. If either request fails we still surface the error,
  // but the other's data is rendered.
  useEffect(() => {
    if (!open) return;
    const ac = new AbortController();
    setError(null);
    Promise.all([
      listPresets({ signal: ac.signal }),
      listHistory({ signal: ac.signal }),
    ])
      .then(([presResp, histResp]) => {
        setPresets(presResp.presets[panel] ?? {});
        // Filter to the current panel and reverse so newest is first
        // (server stores newest last for ring-buffer semantics; users
        // expect "most recent at top" in a recall dropdown).
        // #503 S3 §3 — a composed row belongs to no single panel, so it
        // appears in EVERY panel's Recent shares; a panel row still appears
        // only in its own. `kind` is absent on a row written before the
        // discriminator existed, and reads as "panel".
        setHistory(
          histResp.history
            .filter((h) => {
              if (isComposedHistoryRow(h)) return true;
              if (h.panel !== panel) return false;
              if (panel !== 'forecast' || (claudeAccount == null && h.claude_account == null)) return true;
              return sameShareScope({ source, account, claude_account: claudeAccount }, h);
            })
            .slice()
            .reverse(),
        );
      })
      .catch((err: unknown) => {
        if ((err as { name?: string })?.name === 'AbortError') return;
        const msg =
          err instanceof ShareApiError
            ? err.message ?? `HTTP ${err.status}`
            : (err as Error).message;
        setError(msg ?? 'Failed to load presets');
      });
    return () => ac.abort();
  }, [open, panel, source, account, claudeAccount]);

  // Click-outside closes the menu. mousedown so the press registers
  // before the trigger's click handler toggles `open` back to true.
  useEffect(() => {
    if (!open) return;
    function handler(e: MouseEvent) {
      const root = containerRef.current;
      if (!root) return;
      if (!root.contains(e.target as Node)) {
        setOpen(false);
      }
    }
    document.addEventListener('mousedown', handler);
    return () => document.removeEventListener('mousedown', handler);
  }, [open]);

  // #207 D10 — Esc inside the open menu closes ONLY the menu. Registered at
  // overlay scope, layer 205: above ShareModal's layer-200 Esc (so it wins
  // while the menu is open and the dispatcher returns before the modal's Esc)
  // but below ComposerModal's layer-210 (so it can never steal the composer's
  // Esc) and below Help's 1000. `when: () => open` makes the modal's Esc behave
  // exactly as before once the menu is closed.
  useKeymap(useMemo(() => [{
    key: 'Escape', scope: 'overlay' as const, layer: 205,
    when: () => open, action: () => setOpen(false),
  }], [open]));

  const names = Object.keys(presets).sort();

  return (
    <div className="share-presets-dropdown" ref={containerRef}>
      <button
        type="button"
        id={SHARE_PRESETS_TRIGGER_ID}
        className="share-presets-trigger"
        aria-haspopup="menu"
        aria-expanded={open}
        onClick={() => setOpen((v) => !v)}
      >
        presets ▾
      </button>
      {open ? (
        <div className="share-presets-menu" role="menu">
          {error ? (
            <div className="share-presets-error" role="alert">{error}</div>
          ) : null}
          {names.length === 0 && !error ? (
            <div className="share-presets-empty">No saved presets yet.</div>
          ) : null}
          {names.length > 0 ? (
            <ul className="share-presets-list">
              {names.map((n) => (
                <li key={n} className="share-presets-row">
                  <button
                    type="button"
                    role="menuitem"
                    className="share-presets-item"
                    onClick={() => {
                      onPick(presets[n].template_id, presets[n].options);
                      setOpen(false);
                    }}
                  >
                    {n}
                  </button>
                  {/* #294 S5 §7 — stored-source label, a SIBLING of the button so
                      the menuitem's accessible name stays the preset name.
                      (panel, name) is the server preset key, so saving under
                      another source overwrites the record and this label
                      updates. */}
                  <span className={`source-chip source-chip--${presets[n].source ?? 'claude'}`}>
                    {SELECTION_LABEL[presets[n].source ?? 'claude']}
                  </span>
                </li>
              ))}
            </ul>
          ) : null}
          {history.length > 0 ? (
            <div className="share-presets-history">
              <div
                className="share-presets-history-heading"
                role="presentation"
              >
                Recent shares
              </div>
              <ul className="share-presets-history-list">
                {history.map((h) => (
                  isComposedHistoryRow(h) ? (
                    /* #503 S3 §3 — DISPLAY-ONLY. Restoring a basket from
                       history is out of scope, so this is a <div>, not a
                       menuitem: a button that recalls nothing is the same
                       broken control this session removed elsewhere. */
                    <li
                      key={h.recipe_id}
                      className="share-presets-history-row share-presets-history-row--composed"
                    >
                      <span
                        className="share-presets-history-composed"
                        title={`${h.composite.title} · ${h.format ?? 'unknown'} · ${h.exported_at}`}
                      >
                        <span className="share-presets-history-template">
                          Composed
                        </span>
                        <span className="share-presets-history-meta">
                          {' · '}{h.sections.length}
                          {h.sections.length === 1 ? ' section' : ' sections'}
                          {' · '}{h.format ?? 'unknown'}
                          {' · '}{formatHistoryTimestamp(h.exported_at)}
                        </span>
                      </span>
                    </li>
                  ) : (
                    <li key={h.recipe_id} className="share-presets-history-row">
                      <button
                        type="button"
                        role="menuitem"
                        className="share-presets-history-item"
                        onClick={() => {
                          onPick(h.template_id, h.options);
                          setOpen(false);
                        }}
                        title={`${h.template_id} · ${SELECTION_LABEL[h.source ?? 'claude']} · ${h.format ?? 'unknown'} · ${h.exported_at}`}
                      >
                        <span className="share-presets-history-template">
                          {h.template_id}
                        </span>
                        <span className="share-presets-history-meta">
                          {' · '}{h.format ?? 'unknown'}{' · '}{formatHistoryTimestamp(h.exported_at)}
                        </span>
                      </button>
                      {/* #294 S5 §7 — history rows are per-source DISTINCT (source
                          participates in server-side identity — no cross-source
                          collapse); show the stored source as a sibling so the
                          menuitem name stays clean. */}
                      <span className={`source-chip source-chip--${h.source ?? 'claude'}`}>
                        {SELECTION_LABEL[h.source ?? 'claude']}
                      </span>
                    </li>
                  )
                ))}
              </ul>
            </div>
          ) : null}
          <div className="share-presets-footer">
            <button
              type="button"
              role="menuitem"
              className="share-presets-manage"
              onClick={() => { onManage(); setOpen(false); }}
            >
              Manage presets…
            </button>
          </div>
        </div>
      ) : null}
    </div>
  );
}
