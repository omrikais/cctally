import { render, screen, act, fireEvent } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ShareIcon } from './ShareIcon';
import { _resetForTests, dispatch } from '../store/store';
import { MOBILE_MEDIA_QUERY } from '../lib/breakpoints';
import { ShareModalRoot } from '../share/ShareModalRoot';
import { SHARE_PANEL_MATRIX } from '../share/types';
import { openShareModal } from '../store/shareSlice';

describe('<ShareIcon>', () => {
  it('renders with accessible label', () => {
    render(<ShareIcon panel="weekly" placement="panel" onClick={() => {}} />);
    expect(screen.getByRole('button', { name: /share weekly report/i })).toBeInTheDocument();
  });

  it('calls onClick when clicked', async () => {
    const user = userEvent.setup();
    const onClick = vi.fn();
    render(<ShareIcon panel="weekly" placement="panel" onClick={onClick} />);
    await user.click(screen.getByRole('button'));
    expect(onClick).toHaveBeenCalledOnce();
  });

  // The component lives inside panel `<section onClick={open panel modal}>`
  // elements (e.g. BlocksPanel.tsx). A regression that drops the internal
  // stopPropagation would double-fire (open share modal + open panel
  // modal). Lock the behavior down.
  it('stops click propagation to ancestor handlers', async () => {
    const user = userEvent.setup();
    const parent = vi.fn();
    const onClick = vi.fn();
    render(
      <div onClick={parent}>
        <ShareIcon panel="weekly" placement="panel" onClick={onClick} />
      </div>,
    );
    await user.click(screen.getByRole('button'));
    expect(onClick).toHaveBeenCalledOnce();
    expect(parent).not.toHaveBeenCalled();
  });

  // triggerId is the bridge to ShareModalRoot's focus-restore path
  // (spec §12.8). Callers pass the SAME string to both the prop here
  // and the 2nd arg of `dispatch(openShareModal(panel, triggerId))` so
  // `document.getElementById(triggerId)` resolves the trigger button.
  it('renders the optional triggerId prop as the button id', () => {
    render(
      <ShareIcon
        panel="weekly"
        placement="panel"
        onClick={() => {}}
        triggerId="weekly-panel"
      />,
    );
    const btn = screen.getByRole('button', { name: /share weekly report/i });
    expect(btn.id).toBe('weekly-panel');
  });

  it('omits the id attribute when triggerId is not provided', () => {
    render(<ShareIcon panel="weekly" placement="panel" onClick={() => {}} />);
    const btn = screen.getByRole('button', { name: /share weekly report/i });
    expect(btn.hasAttribute('id')).toBe(false);
  });

  // Issue #67 — `dataTestId` is forwarded to the rendered <button> as
  // `data-testid`, so callers nested inside an enclosing section's
  // `onClick` (e.g. ProjectsModal) can `screen.getByTestId(...)` the
  // button directly instead of wrapping ShareIcon in a sentinel <span>.
  it('renders the optional dataTestId prop as the button data-testid', () => {
    render(
      <ShareIcon
        panel="weekly"
        placement="panel"
        onClick={() => {}}
        dataTestId="share-icon-weekly-panel"
      />,
    );
    const btn = screen.getByTestId('share-icon-weekly-panel');
    expect(btn.tagName).toBe('BUTTON');
    expect(btn.getAttribute('data-share-panel')).toBe('weekly');
  });

  it('omits the data-testid attribute when dataTestId is not provided', () => {
    render(<ShareIcon panel="weekly" placement="panel" onClick={() => {}} />);
    const btn = screen.getByRole('button', { name: /share weekly report/i });
    expect(btn.hasAttribute('data-testid')).toBe(false);
  });
});

// #294 S5 §7 — the per-source share matrix gates the ShareIcon render itself
// (the click-path chokepoint), so a disallowed (source, panel) pair exposes NO
// share affordance at all — not merely an inert button the server later
// rejects. Every panel/modal share entry point routes through <ShareIcon>, so
// gating here covers all of them at once.
describe('<ShareIcon> source-matrix gating (§7)', () => {
  // The default store source is claude; reset after each so the plain suite
  // above (which never touches the store) keeps rendering under claude.
  afterEach(() => {
    _resetForTests();
  });

  it('renders forecast for `all`', () => {
    act(() => dispatch({ type: 'SET_ACTIVE_SOURCE', source: 'all' }));
    render(<ShareIcon panel="forecast" placement="panel" onClick={() => {}} />);
    expect(screen.getByRole('button', { name: /share forecast report/i })).toBeInTheDocument();
  });

  it('renders trend for `all`', () => {
    act(() => dispatch({ type: 'SET_ACTIVE_SOURCE', source: 'all' }));
    render(<ShareIcon panel="trend" placement="panel" onClick={() => {}} />);
    expect(screen.getByRole('button', { name: /share trend report/i })).toBeInTheDocument();
  });

  it('renders forecast for `codex`', () => {
    act(() => dispatch({ type: 'SET_ACTIVE_SOURCE', source: 'codex' }));
    render(<ShareIcon panel="forecast" placement="panel" onClick={() => {}} />);
    expect(screen.getByRole('button', { name: /share forecast report/i })).toBeInTheDocument();
  });

  it('KEEPS the forecast/trend affordance under `claude` (full 9-panel set)', () => {
    act(() => dispatch({ type: 'SET_ACTIVE_SOURCE', source: 'claude' }));
    for (const panel of ['forecast', 'trend'] as const) {
      const { unmount } = render(
        <ShareIcon panel={panel} placement="panel" onClick={() => {}} />,
      );
      expect(
        screen.getByRole('button', { name: new RegExp(`share ${panel} report`, 'i') }),
      ).toBeInTheDocument();
      unmount();
    }
  });

  it('KEEPS the affordance for a codex-visible panel (weekly) under `codex` (7-panel set)', () => {
    act(() => dispatch({ type: 'SET_ACTIVE_SOURCE', source: 'codex' }));
    render(<ShareIcon panel="weekly" placement="panel" onClick={() => {}} />);
    expect(
      screen.getByRole('button', { name: /share weekly report/i }),
    ).toBeInTheDocument();
  });

  it('KEEPS the hero current-week affordance under `all` (current-week is in every matrix)', () => {
    act(() => dispatch({ type: 'SET_ACTIVE_SOURCE', source: 'all' }));
    render(<ShareIcon panel="current-week" placement="modal" onClick={() => {}} />);
    expect(
      screen.getByRole('button', { name: 'Share Current week report' }),
    ).toBeInTheDocument();
  });
});

// #888 S3 — a share button that announces a different report than the dialog
// it opens misleads a screen-reader user about what they are about to export.
// The name is derived from `panel` alone, so every share panel's button must
// carry exactly its dialog's accessible name. A control on the derivation, not
// a RED reproduction (ProviderModalParity 8.1a is).
describe('<ShareIcon> names the share dialog it opens', () => {
  beforeEach(() => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({
      ok: true,
      json: async () => ({ panel: 'weekly', templates: [], categories: [] }),
    }));
  });

  afterEach(() => {
    _resetForTests();
    vi.unstubAllGlobals();
  });

  // The accessible name as testing-library computes it for role queries.
  function accessibleNameOf(el: HTMLElement, role: string): string {
    let found: string | null = null;
    screen.getAllByRole(role, {
      hidden: true,
      name: (name, node) => {
        if (node === el) found = name;
        return node === el;
      },
    });
    return found ?? '';
  }

  // The claude matrix is the full share-capable set.
  it.each([...SHARE_PANEL_MATRIX.claude])(
    "8.2a every share panel's button names its dialog (%s)",
    async (panel) => {
      render(
        <>
          <ShareIcon
            panel={panel}
            placement="panel"
            onClick={() => dispatch(openShareModal(panel, null))}
          />
          <ShareModalRoot />
        </>,
      );
      const button = screen.getByRole('button');
      const buttonName = accessibleNameOf(button, 'button');
      fireEvent.click(button);
      // Let the dialog's template fetch settle inside act().
      await act(async () => {});
      const dialog = screen.getByRole('dialog');
      expect(accessibleNameOf(dialog, 'dialog')).toBe(buttonName);
    },
  );
});

// #888 S3 — Shift+S shares only a focused panel card, and is inert while a
// modal is open and at phone width. A tooltip that advertises it anywhere else
// names a gesture that does nothing there.
describe('<ShareIcon> tooltip', () => {
  function stubMobile(mobile: boolean) {
    vi.stubGlobal('matchMedia', (q: string) => ({
      matches: mobile && q === MOBILE_MEDIA_QUERY,
      media: q,
      onchange: null,
      addEventListener: () => {},
      removeEventListener: () => {},
      addListener: () => {},
      removeListener: () => {},
      dispatchEvent: () => false,
    }));
  }

  afterEach(() => vi.unstubAllGlobals());

  it.each([
    ['panel', false, 'Share (Shift+S)'],
    ['panel', true, 'Share'],
    ['modal', false, 'Share'],
    ['modal', true, 'Share'],
  ] as const)(
    '8.2b tooltip advertises Shift+S only on a desktop panel card (%s, mobile=%s)',
    (placement, mobile, expected) => {
      stubMobile(mobile);
      render(<ShareIcon panel="weekly" placement={placement} onClick={() => {}} />);
      expect(screen.getByRole('button').getAttribute('title')).toBe(expected);
    },
  );

  // The hint must follow a live resize or rotation across 640px, as the
  // binding's mobile gate does, not only the width at mount.
  it('8.2b the panel-card hint follows a live resize across the mobile breakpoint', () => {
    let mobile = false;
    const listeners = new Set<(e: { matches: boolean }) => void>();
    vi.stubGlobal('matchMedia', (q: string) => ({
      get matches() {
        return mobile && q === MOBILE_MEDIA_QUERY;
      },
      media: q,
      onchange: null,
      addEventListener: (_type: string, fn: (e: { matches: boolean }) => void) => {
        listeners.add(fn);
      },
      removeEventListener: (_type: string, fn: (e: { matches: boolean }) => void) => {
        listeners.delete(fn);
      },
      addListener: () => {},
      removeListener: () => {},
      dispatchEvent: () => false,
    }));
    const resize = (next: boolean) => {
      act(() => {
        mobile = next;
        for (const fn of listeners) fn({ matches: next });
      });
    };
    render(<ShareIcon panel="weekly" placement="panel" onClick={() => {}} />);
    const button = screen.getByRole('button');
    expect(button.getAttribute('title')).toBe('Share (Shift+S)');
    resize(true);
    expect(button.getAttribute('title')).toBe('Share');
    resize(false);
    expect(button.getAttribute('title')).toBe('Share (Shift+S)');
  });
});
