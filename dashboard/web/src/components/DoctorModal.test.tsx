import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent } from '@testing-library/react';
import { DoctorCheckRow, DoctorCategoryRow, DoctorModal } from './DoctorModal';
import { _resetForTests, dispatch, getState } from '../store/store';
import type { DoctorReport } from '../hooks/useDoctorReport';

// Control the modal's fresh GET /api/doctor result. `useDoctorReport` is a
// pure fetch hook; mocking it lets us feed a report with an arbitrary
// generated_at to exercise the DOC-2 freshness guard without a real fetch.
let mockDoctorReport: DoctorReport | null = null;
vi.mock('../hooks/useDoctorReport', () => ({
  useDoctorReport: () => ({ report: mockDoctorReport, loading: false, error: null, refresh: vi.fn() }),
}));

beforeEach(() => {
  localStorage.clear();
  _resetForTests();
  mockDoctorReport = null;
});

// Matches the fallback paragraph by its normalized textContent (the
// `cctally doctor` <code> splits the string across element boundaries).
const fallbackMatcher = (_content: string, el: Element | null): boolean =>
  el?.tagName === 'P' &&
  /Run\s+cctally doctor\s+for the full report/i.test(el.textContent ?? '');

describe('DoctorCheckRow non-OK fallback (#207 D3)', () => {
  it('shows a fallback for a non-OK check without remediation', () => {
    render(<DoctorCheckRow c={{ id: 'x', title: 'Pricing', severity: 'fail', summary: 'stale', details: {} }} />);
    // The fallback wraps `cctally doctor` in a <code>, so the text is split
    // across element boundaries — match the whole remediation paragraph by its
    // normalized textContent rather than a string matcher.
    const fallback = screen.getByText(fallbackMatcher);
    expect(fallback).toBeTruthy();
    // And the code span carries the command literally.
    expect(fallback.querySelector('code')?.textContent).toBe('cctally doctor');
  });
  it('does NOT show the fallback for an OK check', () => {
    render(<DoctorCheckRow c={{ id: 'y', title: 'OAuth', severity: 'ok', summary: 'fine', details: {} }} />);
    expect(screen.queryByText(fallbackMatcher)).toBeNull();
  });
  it('keeps a real remediation when present', () => {
    render(<DoctorCheckRow c={{ id: 'z', title: 'DB', severity: 'warn', summary: 'x', remediation: 'run db recover', details: {} }} />);
    expect(screen.getByText(/run db recover/)).toBeTruthy();
    expect(screen.queryByText(fallbackMatcher)).toBeNull();
  });
  it('keeps every CLI flag as one protected token without changing the text', () => {
    const remediation = 'Run `cctally db checkpoint --db conversations --dry-run`.';
    const { container } = render(
      <DoctorCheckRow c={{
        id: 'db', title: 'DB', severity: 'warn', summary: 'large',
        remediation, details: {},
      }} />,
    );
    const paragraph = container.querySelector('.doctor-modal__remediation');
    expect(paragraph?.textContent).toBe(`→ ${remediation}`);
    expect(Array.from(paragraph?.querySelectorAll('.doctor-modal__flag') ?? [])
      .map((flag) => flag.textContent)).toEqual(['--db', '--dry-run']);
  });
});

describe('DoctorCheckRow humanizes Latest snapshot age (#259)', () => {
  it('renders the humanized age instead of the raw server "Ns ago" summary', () => {
    const { container } = render(
      <DoctorCheckRow
        c={{
          id: 'data.latest_snapshot_age',
          title: 'Latest snapshot',
          severity: 'warn',
          summary: '97765s ago',
          details: { latest_snapshot_at: '2026-06-29T06:47:52Z', latest_snapshot_age_s: 97765 },
        }}
      />
    );
    // 97765s ≈ 27h → "1d 3h ago"; the raw seconds must NOT leak into the line.
    const line = container.querySelector('.doctor-modal__check > p') as HTMLElement;
    expect(line.textContent).toContain('1d 3h ago');
    expect(line.textContent).not.toContain('97765s ago');
  });
  it('falls back to the server summary when the age detail is absent ("none recorded")', () => {
    render(
      <DoctorCheckRow
        c={{
          id: 'data.latest_snapshot_age',
          title: 'Latest snapshot',
          severity: 'warn',
          summary: 'none recorded',
          details: { latest_snapshot_at: null },
        }}
      />
    );
    expect(screen.getByText(/none recorded/)).toBeTruthy();
  });
  it('does NOT humanize other checks that carry raw "Ns ago" summaries', () => {
    render(
      <DoctorCheckRow
        c={{
          id: 'hooks.last_fire_age',
          title: 'Last hook fire',
          severity: 'ok',
          summary: '42s ago',
          details: { last_fire_age_s: 42 },
        }}
      />
    );
    // Out of #259's scope — this surface stays verbatim.
    expect(screen.getByText(/42s ago/)).toBeTruthy();
  });
});

describe('DoctorCheckRow Latest snapshot effective freshness (#1018)', () => {
  // Each case carries a CONFLICTING legacy `latest_snapshot_age_s` (4860 s =
  // "1h 21m ago"), so a row that kept reading the legacy key renders the
  // wrong age and the case fails.
  const legacy = { latest_snapshot_at: '2026-06-13T00:00:00+00:00', latest_snapshot_age_s: 4860 };
  const line = (container: HTMLElement): string =>
    (container.querySelector('.doctor-modal__check > p') as HTMLElement).textContent ?? '';

  it('humanizes a numeric effective_freshness_age_s, not the legacy age', () => {
    const { container } = render(
      <DoctorCheckRow
        c={{
          id: 'data.latest_snapshot_age',
          title: 'Latest snapshot',
          severity: 'ok',
          summary: '60s ago',
          details: { ...legacy, effective_freshness_at: '2026-06-13T01:20:00+00:00', effective_freshness_age_s: 60 },
        }}
      />
    );
    expect(line(container)).toContain('1m ago');
    expect(line(container)).not.toContain('1h 21m ago');
  });
  it('renders the server summary when effective_freshness_age_s is present but null', () => {
    const { container } = render(
      <DoctorCheckRow
        c={{
          id: 'data.latest_snapshot_age',
          title: 'Latest snapshot',
          severity: 'warn',
          summary: 'unavailable (stats.db maintenance in progress)',
          details: {
            ...legacy,
            effective_freshness_at: null,
            effective_freshness_age_s: null,
            freshness_unavailable_reason: 'stats_maintenance',
          },
        }}
      />
    );
    expect(line(container)).toContain('unavailable (stats.db maintenance in progress)');
    expect(line(container)).not.toContain('1h 21m ago');
  });
  it('falls back to the legacy age when the effective key is absent (an older server)', () => {
    const { container } = render(
      <DoctorCheckRow
        c={{
          id: 'data.latest_snapshot_age',
          title: 'Latest snapshot',
          severity: 'fail',
          summary: '4860s ago',
          details: legacy,
        }}
      />
    );
    expect(line(container)).toContain('1h 21m ago');
    expect(line(container)).not.toContain('4860s ago');
  });
});

describe('DoctorCheckRow nullable details', () => {
  it('renders unavailable statusline ages as explicit JSON null values', () => {
    render(
      <DoctorCheckRow
        c={{
          id: 'data.statusline_pipeline',
          title: 'Statusline pipeline',
          severity: 'ok',
          summary: 'no recent regular-pool timer observed',
          details: {
            transport_age_seconds: null,
            selected_age_seconds: null,
          },
        }}
      />
    );

    fireEvent.click(screen.getByRole('button', { name: /details/i }));
    const details = document.querySelector('.doctor-modal__details');
    expect(details?.textContent).toContain('"transport_age_seconds": null');
    expect(details?.textContent).toContain('"selected_age_seconds": null');
  });
});

describe('DoctorCategoryRow caret (DOC-1)', () => {
  it('renders a caret that reflects and toggles aria-expanded', () => {
    const cat = { id: 'auth', title: 'Auth', severity: 'ok' as const, checks: [] };
    const { container, getByRole } = render(<DoctorCategoryRow cat={cat} defaultOpen={false} />);
    const btn = getByRole('button');
    expect(btn.getAttribute('aria-expanded')).toBe('false');
    const caret = container.querySelector('.doctor-modal__category-caret');
    expect(caret?.textContent).toBe('▸');
    fireEvent.click(btn);
    expect(btn.getAttribute('aria-expanded')).toBe('true');
    expect(container.querySelector('.doctor-modal__category-caret')?.textContent).toBe('▾');
  });
});

describe('Doctor chip reconcile (DOC-2)', () => {
  it('dispatches SET_DOCTOR_AGGREGATE when the report is newer than the slice', () => {
    dispatch({
      type: 'SET_DOCTOR_AGGREGATE',
      doctor: { severity: 'warn', counts: { ok: 20, warn: 6, fail: 0 }, generated_at: '2026-07-02T10:00:00Z', fingerprint: 'sha1:x' },
    });
    dispatch({ type: 'OPEN_DOCTOR_MODAL' });
    mockDoctorReport = {
      schema_version: 1, generated_at: '2026-07-02T10:05:00Z', cctally_version: 'x',
      overall: { severity: 'fail', counts: { ok: 20, warn: 5, fail: 1 } }, categories: [],
    };
    render(<DoctorModal />);
    expect(getState().doctor).toEqual({
      severity: 'fail', counts: { ok: 20, warn: 5, fail: 1 },
      generated_at: '2026-07-02T10:05:00Z', fingerprint: 'client-reconcile',
      rebuild_worker: null,
    });
  });
  // #997 D10: the reconcile must carry the db.rebuild_worker sentence, or
  // opening the modal strips it from the chip until the next SSE tick.
  const reportWithRebuildWorker = (severity: 'ok' | 'warn' | 'fail') => ({
    schema_version: 1, generated_at: '2026-07-02T10:05:00Z', cctally_version: 'x',
    overall: { severity: 'warn' as const, counts: { ok: 20, warn: 1, fail: 0 } },
    categories: [{
      id: 'db', title: 'Database', severity, checks: [{
        id: 'db.rebuild_worker', title: 'Rebuild worker', severity,
        summary: 'the last stats.db upgrade rebuild died without finishing', details: {},
      }],
    }],
  });
  it('carries a not-ok db.rebuild_worker check into the reconciled slice', () => {
    dispatch({
      type: 'SET_DOCTOR_AGGREGATE',
      doctor: {
        severity: 'warn', counts: { ok: 20, warn: 1, fail: 0 }, generated_at: '2026-07-02T10:00:00Z', fingerprint: 'sha1:x',
        rebuild_worker: { severity: 'warn', summary: 'the last stats.db upgrade rebuild died without finishing' },
      },
    });
    dispatch({ type: 'OPEN_DOCTOR_MODAL' });
    mockDoctorReport = reportWithRebuildWorker('warn');
    render(<DoctorModal />);
    expect(getState().doctor?.fingerprint).toBe('client-reconcile');
    expect(getState().doctor?.rebuild_worker).toEqual({
      severity: 'warn', summary: 'the last stats.db upgrade rebuild died without finishing',
    });
  });
  it('reconciles an ok db.rebuild_worker check to null', () => {
    dispatch({
      type: 'SET_DOCTOR_AGGREGATE',
      doctor: {
        severity: 'warn', counts: { ok: 20, warn: 1, fail: 0 }, generated_at: '2026-07-02T10:00:00Z', fingerprint: 'sha1:x',
        rebuild_worker: { severity: 'warn', summary: 'the last stats.db upgrade rebuild died without finishing' },
      },
    });
    dispatch({ type: 'OPEN_DOCTOR_MODAL' });
    mockDoctorReport = reportWithRebuildWorker('ok');
    render(<DoctorModal />);
    expect(getState().doctor?.fingerprint).toBe('client-reconcile');
    expect(getState().doctor?.rebuild_worker).toBeNull();
  });
  it('does not dispatch when the report is older-or-equal to the slice', () => {
    dispatch({
      type: 'SET_DOCTOR_AGGREGATE',
      doctor: { severity: 'fail', counts: { ok: 20, warn: 5, fail: 1 }, generated_at: '2026-07-02T10:05:00Z', fingerprint: 'sha1:x' },
    });
    dispatch({ type: 'OPEN_DOCTOR_MODAL' });
    mockDoctorReport = {
      schema_version: 1, generated_at: '2026-07-02T10:00:00Z', cctally_version: 'x',
      overall: { severity: 'warn', counts: { ok: 20, warn: 6, fail: 0 } }, categories: [],
    };
    render(<DoctorModal />);
    // Unchanged — the SSE-fed slice is at least as fresh, so the guard skips.
    expect(getState().doctor?.fingerprint).toBe('sha1:x');
    expect(getState().doctor?.severity).toBe('fail');
  });
  it('replaces a held placeholder even when the report is stamped before it (#1221)', () => {
    dispatch({
      type: 'SET_DOCTOR_AGGREGATE',
      doctor: { severity: 'warn', counts: { ok: 0, warn: 1, fail: 0 }, generated_at: '2026-07-02T10:05:00Z', fingerprint: `sha1:${'0'.repeat(40)}` },
    });
    dispatch({ type: 'OPEN_DOCTOR_MODAL' });
    mockDoctorReport = {
      schema_version: 1, generated_at: '2026-07-02T10:04:59.500000Z', cctally_version: 'x',
      overall: { severity: 'fail', counts: { ok: 20, warn: 5, fail: 1 } }, categories: [],
    };
    render(<DoctorModal />);
    expect(getState().doctor?.severity).toBe('fail');
  });
});
