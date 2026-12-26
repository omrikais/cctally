import { beforeEach, describe, expect, it } from 'vitest';
import { cleanup, render, screen } from '@testing-library/react';
import { Header } from './Header';
import { _resetForTests, dispatch, updateSnapshot } from '../store/store';
import fixture from '../../__tests__/fixtures/envelope.json';
import {
  ACCOUNT_A,
  ACCOUNT_B,
  makeCodexSourceData,
  makeCodexSourceEntry,
  makeDecoratedCodexSourceData,
  makeSourceEnvelope,
  withTwoLiveWeeklyWindows,
} from '../test-utils/sourceEnvelope';
import type { CodexSourceData, Envelope } from '../types/envelope';

beforeEach(() => {
  localStorage.clear();
  _resetForTests();
  updateSnapshot(fixture as unknown as Envelope);
});

describe('Header — source selector mount (§5.4)', () => {
  it('renders the source radiogroup in the dashboard view', () => {
    render(<Header />);
    expect(screen.getByRole('radiogroup', { name: /data source/i })).toBeInTheDocument();
  });

  it('hides the source radiogroup in the conversations view', () => {
    dispatch({ type: 'SET_VIEW', view: 'conversations' });
    render(<Header />);
    expect(screen.queryByRole('radiogroup', { name: /data source/i })).toBeNull();
  });
});

describe('Header — provider-native condensed readout (§5.4)', () => {
  it('Claude: shows the legacy Used% line when scrolled', () => {
    dispatch({ type: 'SET_HERO_SCROLLED', scrolled: true });
    render(<Header />);
    const c = screen.getByTestId('topbar-condensed');
    expect(c).toHaveAttribute('data-source', 'claude');
    expect(c).toHaveTextContent('resets');
  });

  it('Codex: shows the native quota summary via the label join, never Claude copy', () => {
    dispatch({ type: 'SET_ACTIVE_SOURCE', source: 'codex' });
    dispatch({ type: 'SET_HERO_SCROLLED', scrolled: true });
    render(<Header />);
    const c = screen.getByTestId('topbar-condensed');
    expect(c).toHaveAttribute('data-source', 'codex');
    expect(c).toHaveTextContent('5-hour limit');
    // Claude's Used% (17.4) must not leak through under Codex.
    expect(c).not.toHaveTextContent('resets');
  });

  it('All: the condensed readout is hidden', () => {
    dispatch({ type: 'SET_ACTIVE_SOURCE', source: 'all' });
    dispatch({ type: 'SET_HERO_SCROLLED', scrolled: true });
    render(<Header />);
    expect(screen.queryByTestId('topbar-condensed')).toBeNull();
  });
});

// #1222 — the failure detected: the phone header shows one account's window
// under another account's chip, or a window the card does not show.
describe('Header — the condensed Codex readout follows the account (#1222)', () => {
  function readout(data: CodexSourceData, focus?: string): string | null {
    const slice = makeSourceEnvelope();
    slice.sources.codex = makeCodexSourceEntry({ data });
    updateSnapshot(slice as unknown as Envelope);
    dispatch({ type: 'SET_ACTIVE_SOURCE', source: 'codex' });
    if (focus != null) {
      dispatch({ type: 'SET_ACCOUNT_FOCUS', source: 'codex', slot: 'provider', account: focus });
    }
    dispatch({ type: 'SET_HERO_SCROLLED', scrolled: true });
    render(<Header />);
    const text = screen.queryByTestId('topbar-condensed')?.textContent ?? null;
    cleanup();
    return text;
  }

  it('shows the focused account, and nothing while no account is focused', () => {
    const data = makeDecoratedCodexSourceData();
    expect(readout(data)).toBeNull();
    expect(readout(data, ACCOUNT_B)).toContain('12.0% · 7-day limit');
    const pair = withTwoLiveWeeklyWindows(data, { account: ACCOUNT_A });
    expect(readout(pair, ACCOUNT_A)).toContain('25.0%');
    const none = withTwoLiveWeeklyWindows(data, { account: ACCOUNT_A, resolved: false });
    expect(readout(none, ACCOUNT_A)).toBeNull();
  });

  it('with one account, changes only when the server published a choice', () => {
    const data = makeCodexSourceData();
    expect(readout(data)).toContain('42.0% · 5-hour limit');
    expect(readout(withTwoLiveWeeklyWindows(data))).toContain('25.0% · Weekly limit');
    expect(readout(withTwoLiveWeeklyWindows(data, { resolved: false }))).toBeNull();
    // The mark can arrive without the field, on an install's only live window.
    const marked = makeCodexSourceData();
    const weekly = marked.quota.histories.find((row) => row.window_minutes === 10_080)!;
    weekly.current_weekly = true;
    marked.quota.summary.active.find((row) => row.key === weekly.key)!.current_weekly = true;
    expect(readout(marked)).toContain('61.0% · Weekly limit');
  });
});
