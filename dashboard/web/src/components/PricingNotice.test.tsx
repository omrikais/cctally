import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { _resetForTests, dispatch, updateSnapshot } from '../store/store';
import type { Envelope } from '../types/envelope';
import { PricingNotice } from './PricingNotice';

const FIRST = { revision: '2026-12-30/2026-12-29', date: '2026-12-30' };
const NEXT = { revision: '2027-01-08/2026-12-29', date: '2027-01-08' };

function receive(notice?: typeof FIRST): void {
  act(() => updateSnapshot({
    envelope_version: 2,
    ...(notice ? { pricing: { notice } } : {}),
  } as unknown as Envelope));
}

const notice = () => screen.queryByRole('status');

beforeEach(() => {
  localStorage.clear();
  _resetForTests();
  dispatch({ type: 'MARK_ONBOARDING_TOAST_SEEN' });
  vi.stubGlobal('matchMedia', (media: string) => ({
    matches: false, media, addEventListener: () => {}, removeEventListener: () => {},
  }));
});

afterEach(() => vi.unstubAllGlobals());

describe('<PricingNotice /> (#1185)', () => {
  it('stays away while there is nothing to say', () => {
    receive();
    render(<PricingNotice />);
    expect(notice()).toBeNull();
  });

  it('dismisses exactly the shown revision, and shows the next one', async () => {
    const post = vi.fn().mockResolvedValue({ ok: true, status: 204 });
    vi.stubGlobal('fetch', post);
    receive(FIRST);
    render(<PricingNotice />);
    expect(notice()).toHaveTextContent('30 December 2026');
    fireEvent.click(screen.getByRole('button', { name: 'Dismiss' }));
    expect(notice()).toBeNull();
    const [url, init] = post.mock.calls[0];
    expect(url).toBe('/api/pricing/dismiss');
    expect(JSON.parse(init.body)).toEqual({ revision: FIRST.revision });
    // An update that was already on its way does not bring it back.
    await act(async () => {});
    receive(FIRST);
    expect(notice()).toBeNull();
    receive(NEXT);
    expect(notice()).toHaveTextContent('8 January 2027');
  });

  it('comes back when the dismissal was not saved', async () => {
    vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new Error('offline')));
    receive(FIRST);
    render(<PricingNotice />);
    fireEvent.click(screen.getByRole('button', { name: 'Dismiss' }));
    await waitFor(() => expect(notice()).not.toBeNull());
  });

  it('gives way to an alert or status message and to the first-run hint', () => {
    receive(FIRST);
    const { unmount } = render(<PricingNotice />);
    act(() => dispatch({ type: 'SHOW_STATUS_TOAST', text: 'Saved' }));
    expect(notice()).toBeNull();
    act(() => dispatch({ type: 'HIDE_TOAST' }));
    expect(notice()).not.toBeNull();
    unmount();
    localStorage.clear();
    _resetForTests();
    receive(FIRST);
    render(<PricingNotice />);
    expect(notice()).toBeNull();
    act(() => dispatch({ type: 'MARK_ONBOARDING_TOAST_SEEN' }));
    expect(notice()).not.toBeNull();
  });
});
