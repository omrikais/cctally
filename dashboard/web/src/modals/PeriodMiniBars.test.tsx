import { describe, it, expect, vi } from 'vitest';
import { render, screen, fireEvent } from '@testing-library/react';
import { PeriodMiniBars, type PeriodNavRow } from './PeriodMiniBars';

const mk = (k: string, cost: number, cur = false): PeriodNavRow =>
  ({ key: k, label: k, cost, isCurrent: cur, isEmpty: cost === 0 });

function bars(): HTMLButtonElement[] {
  return Array.from(
    document.querySelectorAll<HTMLButtonElement>('.daily-modal-bars-grid .bar'),
  );
}
function axisSpans(): HTMLElement[] {
  return Array.from(
    document.querySelectorAll<HTMLElement>('.daily-modal-bars-axis span'),
  );
}

describe('PeriodMiniBars', () => {
  it('renders one bar per row (oldest-left → newest-right after internal reverse)', () => {
    render(<PeriodMiniBars unit="day" selectedKey="d2"
      rows={[mk('d2', 5, true), mk('d1', 3), mk('d0', 2)]} onSelect={vi.fn()} />);
    const b = bars();
    expect(b).toHaveLength(3);
    // rows are newest-first; internally reversed so oldest (d0) is leftmost.
    expect(b[0].getAttribute('data-key')).toBe('d0');
    expect(b[2].getAttribute('data-key')).toBe('d2');
  });

  it('does not fire onSelect for an empty (zero-cost) bar, but does for a non-empty one', () => {
    const onSelect = vi.fn();
    render(<PeriodMiniBars unit="day" selectedKey="d2"
      rows={[mk('d2', 5, true), mk('d1', 3), mk('d0', 0)]} onSelect={onSelect} />);
    const b = bars(); // [d0 (empty), d1, d2]
    expect(b[0].getAttribute('data-key')).toBe('d0');
    expect(b[0]).toBeDisabled();
    fireEvent.click(b[0]);
    expect(onSelect).not.toHaveBeenCalled();
    fireEvent.click(b[1]); // d1, non-empty
    expect(onSelect).toHaveBeenCalledWith('d1');
  });

  it('the current row bar gets the today class; the selected row bar gets sel + aria-pressed', () => {
    render(<PeriodMiniBars unit="day" selectedKey="d2"
      rows={[mk('d2', 5, true), mk('d1', 3), mk('d0', 2)]} onSelect={vi.fn()} />);
    const b = bars();
    const d2 = b[2];
    expect(d2.className).toContain('today');
    expect(d2.className).toContain('sel');
    expect(d2.getAttribute('aria-pressed')).toBe('true');
    expect(b[1].getAttribute('aria-pressed')).toBe('false');
  });

  it('DA-1: current == last bar drops the centre axis label and suffixes the right label (day → · today)', () => {
    render(<PeriodMiniBars unit="day" selectedKey="d2"
      rows={[mk('d2', 5, true), mk('d1', 3), mk('d0', 2)]} onSelect={vi.fn()} />);
    // d2 is current AND newest → after reverse it is rightmost (== last).
    const spans = axisSpans();
    expect(spans).toHaveLength(2); // first + right-with-suffix; NO centre
    expect(spans[spans.length - 1].textContent).toBe('d2 · today');
    // No bare centre/right label duplicating the current period.
    expect(screen.queryByText('d2')).toBeNull();
  });

  it('DA-1: current == last bar suffixes with · now for week/month', () => {
    render(<PeriodMiniBars unit="month" selectedKey="m2"
      rows={[mk('m2', 5, true), mk('m1', 3), mk('m0', 2)]} onSelect={vi.fn()} />);
    const spans = axisSpans();
    expect(spans).toHaveLength(2);
    expect(spans[spans.length - 1].textContent).toBe('m2 · now');
  });

  it('DA-1: an interior current period keeps the three-span layout with a centre label', () => {
    render(<PeriodMiniBars unit="day" selectedKey="d1"
      rows={[mk('d2', 5), mk('d1', 3, true), mk('d0', 2)]} onSelect={vi.fn()} />);
    const spans = axisSpans();
    expect(spans).toHaveLength(3); // first + centre(current) + last
    expect(spans[1].textContent).toBe('d1 · today');
    expect(spans[2].textContent).toBe('d2'); // right label NOT suffixed
  });

  it('step buttons: › (newer) disabled at the newest selection; ‹ (older) disabled at the oldest', () => {
    // rows newest-first: d2 (newest) … d0 (oldest).
    const { rerender } = render(<PeriodMiniBars unit="day" selectedKey="d2"
      rows={[mk('d2', 5, true), mk('d1', 3), mk('d0', 2)]} onSelect={vi.fn()} />);
    // Selected = newest → cannot step newer.
    expect(screen.getByRole('button', { name: /newer/i })).toBeDisabled();
    expect(screen.getByRole('button', { name: /older/i })).not.toBeDisabled();
    // Selected = oldest → cannot step older.
    rerender(<PeriodMiniBars unit="day" selectedKey="d0"
      rows={[mk('d2', 5, true), mk('d1', 3), mk('d0', 2)]} onSelect={vi.fn()} />);
    expect(screen.getByRole('button', { name: /older/i })).toBeDisabled();
    expect(screen.getByRole('button', { name: /newer/i })).not.toBeDisabled();
  });

  it('a step button click fires onSelect with the stepped key', () => {
    const onSelect = vi.fn();
    render(<PeriodMiniBars unit="day" selectedKey="d1"
      rows={[mk('d2', 5, true), mk('d1', 3), mk('d0', 2)]} onSelect={onSelect} />);
    fireEvent.click(screen.getByRole('button', { name: /older/i }));
    expect(onSelect).toHaveBeenCalledWith('d0');
    fireEvent.click(screen.getByRole('button', { name: /newer/i }));
    expect(onSelect).toHaveBeenCalledWith('d2');
  });

  it('uses native cycle vocabulary in its region and step controls', () => {
    render(<PeriodMiniBars unit="week" displayUnit="cycle" selectedKey="c1"
      rows={[mk('c1', 5, true), mk('c0', 2)]} onSelect={vi.fn()} />);
    expect(screen.getByRole('region', { name: 'Cost by cycle' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Step to older cycle' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Step to newer cycle' })).toBeInTheDocument();
  });

  // #1267 — twelve weeks of each limit beside two other providers pass the
  // grid's thirty columns, and the rest would fall out of the strip.
  it('keeps every bar in one line when there are more than thirty', () => {
    const rows = Array.from({ length: 48 }, (_, i) => mk(`w${i}`, 1));
    const { container } = render(<PeriodMiniBars unit="week" selectedKey="w0" rows={rows} onSelect={vi.fn()} />);
    const grid = container.querySelector<HTMLElement>('.daily-modal-bars-grid')!;
    expect(grid.style.gridTemplateColumns).toContain('repeat(48');
  });

  it('marks where the next limit begins and names each limit under its bars', () => {
    render(<PeriodMiniBars unit="week" selectedKey="g1" onSelect={vi.fn()} rows={[
      { ...mk('c1', 2, true), label: 'Claude · c1', name: 'Claude' },
      { ...mk('c0', 2), label: 'Claude · c0', name: 'Claude' },
      { ...mk('x0', 2), label: 'Codex · x0', name: 'Codex' },
      { ...mk('g1', 2, true), label: 'Gemini · g1', name: 'Gemini', group: 'gemini' },
      { ...mk('g0', 2), label: 'Gemini · g0', name: 'Gemini', group: 'gemini' },
      { ...mk('t0', 2), label: 'Third · t0', name: 'Third', group: '3p' },
    ]} />);
    expect(bars().filter((bar) => bar.classList.contains('group-start'))
      .map((bar) => bar.dataset.key)).toEqual(['g0', 'x0']);
    expect(axisSpans().map((span) => span.textContent)).toEqual(
      ['Third · t0', 'Gemini · g0 – g1 · now', 'Codex · x0', 'Claude · c0 – c1 · now']);
  });
});
