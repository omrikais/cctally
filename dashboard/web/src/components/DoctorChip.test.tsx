// #293 S4 (§4c) — the doctor chip label is split into a `Doctor` WORD element
// and an ALWAYS-PRESENT compact status element (OK / warn-count / fail-count —
// never a bare dot). At ≤360px the word hides (CSS) and the status stays, so the
// chip always keeps a color-coded status glyph even in the tight FAIL+basket
// state. Non-vacuous: with the old single-label markup there is no separable
// `.doctor-chip-status` element (and none in the OK state at all) → RED.
import { act, render } from '@testing-library/react';
import { beforeEach, describe, expect, it } from 'vitest';
import { DoctorChip } from './DoctorChip';
import {
  _resetForTests,
  dispatch,
  getState,
  updateSnapshot,
  type DoctorAggregate,
} from '../store/store';
import type { Envelope } from '../types/envelope';

function doctor(
  severity: 'ok' | 'warn' | 'fail',
  counts: { ok: number; warn: number; fail: number },
): DoctorAggregate {
  return { severity, counts, generated_at: '2026-07-14T10:00:00Z', fingerprint: 'fp' };
}

beforeEach(() => {
  localStorage.clear();
  _resetForTests();
});

function renderWith(agg: DoctorAggregate) {
  dispatch({ type: 'SET_DOCTOR_AGGREGATE', doctor: agg });
  return render(<DoctorChip />);
}

describe('#293 S4 — DoctorChip label/status split', () => {
  it('OK: separable Doctor word + an always-present, non-empty status token', () => {
    const { container } = renderWith(doctor('ok', { ok: 5, warn: 0, fail: 0 }));
    const label = container.querySelector('.doctor-chip-label');
    const status = container.querySelector('.doctor-chip-status');
    expect(label?.textContent).toBe('Doctor');
    expect(status, 'status element must exist in EVERY state (incl. OK)').not.toBeNull();
    expect((status?.textContent ?? '').trim().length).toBeGreaterThan(0);
    // Not a bare dot — a real status token.
    expect(status?.textContent).not.toBe('●');
    // The old dot markup is gone.
    expect(container.querySelector('.doctor-chip__dot')).toBeNull();
    expect(container.querySelector('.doctor-chip__label')).toBeNull();
  });

  it('warn: the status carries the warn count', () => {
    const { container } = renderWith(doctor('warn', { ok: 3, warn: 2, fail: 0 }));
    expect(container.querySelector('.doctor-chip-label')?.textContent).toBe('Doctor');
    expect(container.querySelector('.doctor-chip-status')?.textContent).toContain('2');
  });

  it('fail: the status carries the fail count', () => {
    const { container } = renderWith(doctor('fail', { ok: 1, warn: 1, fail: 3 }));
    expect(container.querySelector('.doctor-chip-label')?.textContent).toBe('Doctor');
    expect(container.querySelector('.doctor-chip-status')?.textContent).toContain('3');
  });

  it('preserves severity class, aria-label, and click → OPEN_DOCTOR_MODAL', () => {
    const { container } = renderWith(doctor('fail', { ok: 1, warn: 0, fail: 2 }));
    const btn = container.querySelector('button.doctor-chip') as HTMLButtonElement;
    expect(btn.className).toContain('doctor-chip--fail');
    expect(btn.getAttribute('aria-label')).toContain('Doctor diagnostic');
    btn.click();
    expect(getState().doctorModalOpen).toBe(true);
  });
});

// #997 T-B3 (spec D10) — when the stats.db rebuild worker check warns, the
// envelope's doctor block carries `rebuild_worker: {severity, summary}`; the
// chip's tooltip and accessible name then read
// `<summary> · Doctor · <SEV> · checked <T> (click for report)`. The visible
// label and severity class are unchanged.
describe('#997 — DoctorChip rebuild-worker sentence', () => {
  const DIED = 'the last stats.db upgrade rebuild died without finishing';
  const when = new Date('2026-07-14T10:00:00Z').toLocaleTimeString();

  it('present: tooltip and aria-label lead with the sentence', () => {
    const { container } = renderWith({
      ...doctor('warn', { ok: 64, warn: 1, fail: 0 }),
      rebuild_worker: { severity: 'warn', summary: DIED },
    });
    const btn = container.querySelector('button.doctor-chip') as HTMLButtonElement;
    const expected = `${DIED} · Doctor · WARN · checked ${when} (click for report)`;
    expect(btn.getAttribute('title')).toBe(expected);
    expect(btn.getAttribute('aria-label')).toBe(expected);
    // Visible label and colors unchanged.
    expect(container.querySelector('.doctor-chip-label')?.textContent).toBe('Doctor');
    expect(container.querySelector('.doctor-chip-status')?.textContent).toBe('1 warn');
    expect(btn.className).toBe('doctor-chip doctor-chip--warn');
    expect(btn.textContent).not.toContain(DIED);
  });

  it('absent (null): tooltip and aria-label are the generic text', () => {
    const { container } = renderWith({
      ...doctor('ok', { ok: 65, warn: 0, fail: 0 }),
      rebuild_worker: null,
    });
    const btn = container.querySelector('button.doctor-chip') as HTMLButtonElement;
    expect(btn.getAttribute('title')).toBe(`Doctor · OK · checked ${when} (click for report)`);
    expect(btn.getAttribute('aria-label')).toBe(
      'Doctor diagnostic: OK — 65 OK, 0 warn, 0 fail',
    );
  });

  it('fallback block (key missing, synthetic FAIL): generic text', () => {
    const { container } = renderWith({
      ...doctor('fail', { ok: 0, warn: 0, fail: 1 }),
      _error: 'RuntimeError: boom',
    });
    const btn = container.querySelector('button.doctor-chip') as HTMLButtonElement;
    expect(btn.getAttribute('title')).toBe(`Doctor · FAIL · checked ${when} (click for report)`);
    expect(btn.getAttribute('aria-label')).toBe(
      'Doctor diagnostic: FAIL — 0 OK, 0 warn, 1 fail',
    );
  });

  // While a rebuild runs, the server republishes its held block with the old
  // stamp and only this sentence refreshed. A newer report fetched by the modal
  // must not freeze it, and an ordinary older frame must not bring one back.
  it('follows the deferred frame while the chip keeps a newer report (#1221)', () => {
    const rebuilding = (pct: number) => ({ severity: 'warn' as const, summary: `rebuilding stats.db: ${pct}%` });
    const frame = (second: string, hydrating: boolean, pct: number | null) => ({
      generated_at: `2026-07-14T10:00:${second}Z`, hydrating,
      doctor: { ...doctor('ok', { ok: 65, warn: 0, fail: 0 }), rebuild_worker: pct === null ? null : rebuilding(pct) },
    }) as unknown as Envelope;
    updateSnapshot(frame('01', true, 10));
    const { container } = renderWith({
      ...doctor('fail', { ok: 64, warn: 0, fail: 1 }),
      generated_at: '2026-07-14T10:00:02Z', rebuild_worker: rebuilding(12),
    });
    const btn = container.querySelector('button.doctor-chip') as HTMLButtonElement;
    const shown = () => [btn.title.split(' · ')[0], btn.textContent];
    expect(shown()).toEqual(['rebuilding stats.db: 12%', 'Doctor1 fail']);
    act(() => { updateSnapshot(frame('35', true, 40)); });
    expect(shown()).toEqual(['rebuilding stats.db: 40%', 'Doctor1 fail']);
    // Another loading frame can carry the old block without its sentence.
    act(() => { updateSnapshot(frame('38', true, null)); });
    expect(shown()).toEqual(['rebuilding stats.db: 12%', 'Doctor1 fail']);
    act(() => { updateSnapshot(frame('40', false, 10)); });
    expect(shown()).toEqual(['rebuilding stats.db: 12%', 'Doctor1 fail']);
  });
});
