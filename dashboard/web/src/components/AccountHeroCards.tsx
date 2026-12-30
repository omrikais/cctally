import { useEffect, useRef, useState, useSyncExternalStore } from 'react';
import { getState, subscribeStore } from '../store/store';
import { useSnapshot } from '../hooks/useSnapshot';
import { humanizeDuration } from '../lib/syncFreshness';
import { spendWindowLabel } from '../lib/fmt';
import {
  resolveViewAccountFocus,
  sourceAccounts,
} from '../store/accountFocus';
import { useAccountScope } from '../hooks/useScopedSnapshot';
import { selectClaudeAccountWeek } from '../store/claudeWeek';
import type { AccountCard, Envelope, SourceEntry, SourceName, SpendWindow } from '../types/envelope';

// #341 Task 4 — the unified per-account hero cards (spec §5). Rendered under the
// hero for a DECORATED physical source: "All accounts" shows one card per
// account; a focused chip narrows to that one card. Each real card carries the
// label, plan chip, weekly/5h bars in the account color, a reset countdown, and
// weekly spend; the unattributed card renders DIMMED with totals only (no live
// bars). Absent for a <=1-real-account source, so single-account layouts are
// unchanged (R8).
//
// #416 QA — the strip ALSO renders on the ALL-PROVIDERS tab, for Codex. It used
// to self-hide there ("account cards are provider-scoped"), which was right while
// the strip was only a companion to the per-provider account CHIP — the chip is
// provider-scoped and the combined tab has none. It is wrong now that the strip
// is the DISCLOSURE that makes a blanked headline honest: the combined hero
// blanks its Codex percent, countdown and quota row precisely because each
// account owns an independent cycle (D6), and spec §6 names the per-account strip
// as the thing those slots point at. Without it the combined tab would point at
// nothing. It rendered unfocused and provider-labelled there.
//
// #556 S5 §5.7 — under All the strip now shows BOTH providers' cards, and an
// All focus HIGHLIGHTS its card rather than filtering the strip down to it.
// Both provider groups can carry independent highlights, because each provider
// has its own All focus slot. Filtering here would hide the very evidence the
// blanked combined headline points at.

// Deterministic per-account color palette, assigned by registry order (spec §5).
const ACCOUNT_COLORS = [
  '#5b8def', '#e0913b', '#3fa66a', '#b569d6', '#d15b7f', '#3fb6b0',
];

function resetCountdown(resetsAt: string | null, nowMs: number): string | null {
  if (resetsAt == null) return null;
  const ms = Date.parse(resetsAt);
  if (Number.isNaN(ms)) return null;
  const secs = Math.max(0, Math.round((ms - nowMs) / 1000));
  // At/after the reset boundary `secs` clamps to 0 (#341 ui-qa P3).
  if (secs === 0) return 'resets now';
  // #416 QA P2-A: this is a FUTURE interval, so it takes the direction-free
  // duration. The boundary case above was special-cased in #341 while the
  // ordinary future path kept calling `humanizeAge`, whose " ago" suffix is
  // unconditional — so every card with a future reset read "resets in 2d 2h
  // ago". The hero's own countdown (`fmt.ddhh`) reads correctly, so the two
  // contradicted each other side by side.
  return `resets in ${humanizeDuration(secs)}`;
}

function pctText(v: number | null): string {
  return v == null ? '—' : `${Math.round(v)}%`;
}

interface CardFigures {
  weeklyPercent: number | null;
  fiveHourPercent: number | null;
  resetsAt: string | null;
  spendUsd: number | null;
  spendWindow: SpendWindow | null;
}

// #960 — `accounts[]` keeps an account's LAST recorded cycle, which stays
// published after that cycle ends. A Claude card's quota figures therefore come
// from the account's own current cycle, so an ended one is not printed as live.
// The FOCUSED card stands beside a hero showing the live spend and takes that
// too; the other cards keep the retained spend the merged headline adds up.
function cardFigures(
  env: Envelope | null, provider: SourceName, card: AccountCard, focused: boolean,
): CardFigures {
  const retained = { spendUsd: card.spendUsd, spendWindow: card.spendWindow ?? null };
  if (provider !== 'claude' || card.unattributed === true) {
    return {
      weeklyPercent: card.weeklyPercent,
      fiveHourPercent: card.fiveHourPercent,
      resetsAt: card.resetsAt,
      ...retained,
    };
  }
  const week = selectClaudeAccountWeek(env, card.accountKey).currentWeek;
  return {
    weeklyPercent: week?.used_pct ?? null,
    fiveHourPercent: week?.five_hour_pct ?? null,
    resetsAt: week?.reset_at_utc ?? null,
    ...(focused
      ? {
        spendUsd: week?.spent_usd ?? null,
        spendWindow: week?.week_start_at != null && week.reset_at_utc != null
          ? { kind: 'subscription-week', startAt: week.week_start_at, endAt: week.reset_at_utc }
          : null,
      }
      : retained),
  };
}

function AccountHeroCard({ card, figures, color, focused }: {
  card: AccountCard;
  figures: CardFigures;
  color: string;
  focused: boolean;
}) {
  const dimmed = card.unattributed === true;
  const nowMs = Date.now();
  const countdown = dimmed ? null : resetCountdown(figures.resetsAt, nowMs);
  return (
    <div
      className={`account-hero-card${dimmed ? ' is-dimmed' : ''}${focused ? ' is-focused' : ''}`}
      data-testid="account-hero-card"
      data-account={card.accountKey}
      style={{ '--account-color': color } as React.CSSProperties}
    >
      <div className="account-hero-card-head">
        <span className="account-hero-card-label">{card.label}</span>
        {card.plan != null && <span className="account-hero-card-plan">{card.plan}</span>}
        {card.cycleFreshness === 'stale' && (
          <span
            className="chip chip-stale account-hero-card-freshness"
            data-testid="account-cycle-stale"
            title={`Quota evidence for ${card.label} is stale`}
            aria-label={`Quota evidence for ${card.label} is stale`}
          >
            stale
          </span>
        )}
        {card.active && <span className="account-hero-card-active" title="Active account">●</span>}
      </div>
      {!dimmed && (
        <div className="account-hero-card-bars">
          <div className="account-hero-bar" data-metric="weekly">
            <span className="account-hero-bar-label">Weekly</span>
            <div className="account-hero-bar-track">
              <div
                className="account-hero-bar-fill"
                style={{ width: `${Math.min(100, figures.weeklyPercent ?? 0)}%` }}
              />
            </div>
            <span className="account-hero-bar-value">{pctText(figures.weeklyPercent)}</span>
          </div>
          <div className="account-hero-bar" data-metric="five-hour">
            <span className="account-hero-bar-label">5h</span>
            <div className="account-hero-bar-track">
              <div
                className="account-hero-bar-fill"
                style={{ width: `${Math.min(100, figures.fiveHourPercent ?? 0)}%` }}
              />
            </div>
            <span className="account-hero-bar-value">{pctText(figures.fiveHourPercent)}</span>
          </div>
        </div>
      )}
      <div className="account-hero-card-foot">
        <span className={`account-hero-card-spend${figures.spendUsd == null ? ' is-blank' : ''}`}>
          {figures.spendUsd == null ? '—' : `$${figures.spendUsd.toFixed(2)}`}
        </span>
        {countdown != null && <span className="account-hero-card-reset">{countdown}</span>}
        {figures.spendWindow != null && (
          <span
            className="account-hero-card-window"
            data-testid="account-card-window"
          >
            {spendWindowLabel(figures.spendWindow)}
          </span>
        )}
        {dimmed && <span className="account-hero-card-note">totals only</span>}
      </div>
    </div>
  );
}

export function AccountHeroCards() {
  const env = useSnapshot();
  const scope = useAccountScope();
  const activeSource = useSyncExternalStore(subscribeStore, () => getState().activeSource);
  const focusState = useSyncExternalStore(subscribeStore, () => getState().accountFocus);
  const railRef = useRef<HTMLDivElement>(null);
  const [showScrollCue, setShowScrollCue] = useState(false);
  // The combined tab has no account chip and no provider context, so it shows
  // every decorated physical provider unfocused and labels each group.
  const combined = activeSource === 'all';
  const sources: SourceName[] = combined
    ? ['claude', 'codex']
    : activeSource === 'antigravity' ? [] : [activeSource];
  const groups = sources.flatMap((source) => {
    const entry = (env?.sources?.[source] ?? null) as SourceEntry<unknown> | null;
    const accounts = sourceAccounts(entry);
    return accounts == null ? [] : [{ source, accounts }];
  });

  // The cue belongs to the rail's actual scroll state. A fixed hint would lie
  // after the last card, while measuring only once would miss a source/focus
  // change that replaces a short row with one that still has more cards.
  const visibleAccountKeys = groups.flatMap((group) => {
    const groupFocused = resolveViewAccountFocus(env, activeSource, group.source, focusState);
    const visible = combined || groupFocused == null
      ? group.accounts
      : group.accounts.filter((card) => card.accountKey === groupFocused);
    return visible.map((card) => `${group.source}:${card.accountKey}`);
  }).join('|');
  useEffect(() => {
    const rail = railRef.current;
    if (rail == null) return;
    const update = () => {
      const maxScrollLeft = rail.scrollWidth - rail.clientWidth;
      setShowScrollCue(maxScrollLeft > 1 && rail.scrollLeft < maxScrollLeft - 1);
    };
    update();
    rail.addEventListener('scroll', update, { passive: true });
    window.addEventListener('resize', update);
    const observer = typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(update);
    observer?.observe(rail);
    return () => {
      rail.removeEventListener('scroll', update);
      window.removeEventListener('resize', update);
      observer?.disconnect();
    };
  }, [activeSource, combined, visibleAccountKeys]);

  if (groups.length === 0) return null; // <=1 real account everywhere → no cards.

  // A focus stored for the Codex TAB must never narrow the combined tab: the
  // two slots are independent, and a narrowed strip would silently reintroduce
  // exactly the one-account-as-the-whole-picture defect this fixes.
  //
  // #556 S5 §5.7 — under All the strip HIGHLIGHTS and never filters. It is the
  // disclosure that makes a blanked combined headline honest, so filtering it
  // would hide the evidence; both provider groups can carry independent
  // highlights, because the two providers have independent focus slots.
  const source = groups[0].source;
  // #416 §6 — the explicit empty state. An account with neither accounting rows
  // nor quota evidence renders a NAMED "no activity" note with its bars and
  // reset blank, rather than silently inheriting the previous account's numbers
  // (the literal reported symptom) or painting a blank panel with no
  // explanation. Only the provider that actually emits per-account children can
  // know this, so it comes from the scope chokepoint, never from the card.
  // Wording is deliberate: the server's `is_empty` means "owns neither
  // accounting rows nor quota evidence in the loaded window", NOT "nothing in
  // the current cycle" — an account can carry spend outside its cycle and still
  // have no live cycle, and that case shows its spend with blank bars instead.
  const emptyNote = !combined && scope.isEmpty && scope.card != null
    ? `No ${source === 'codex' ? 'Codex' : 'Claude'} activity recorded for ${scope.card.label}.`
    : null;

  return (
    <div className="account-hero-cards-wrap">
      <div
        // A new selection must not retain the browser's previously snapped
        // card. Routine updates keep this key and the user's scroll position.
        key={`${activeSource}:${visibleAccountKeys}`}
        ref={railRef}
        className="account-hero-cards"
        data-testid="account-hero-cards"
        data-scroll-cue={showScrollCue ? 'visible' : 'hidden'}
      >
        {groups.map((group) => {
          const groupFocused = resolveViewAccountFocus(
            env, activeSource, group.source, focusState,
          );
          // All → every card stays on screen and the focused one is merely
          // highlighted. A provider tab keeps its filtering behaviour.
          const visible = combined || groupFocused == null
            ? group.accounts
            : group.accounts.filter((card) => card.accountKey === groupFocused);
          return (
            <div className="account-hero-provider-group" data-source={group.source} key={group.source}>
              {combined && (
                <p className="account-hero-caption" data-testid="account-hero-caption">
                  {group.source === 'claude' ? 'Claude' : 'Codex'} accounts — each has its own quota cycle.
                </p>
              )}
              <div className="account-hero-card-row">
                {visible.map((card) => {
                  const idx = group.accounts.findIndex((item) => item.accountKey === card.accountKey);
                  const focused = groupFocused === card.accountKey;
                  return (
                    <AccountHeroCard
                      key={card.accountKey}
                      card={card}
                      figures={cardFigures(env, group.source, card, focused)}
                      color={ACCOUNT_COLORS[(idx < 0 ? 0 : idx) % ACCOUNT_COLORS.length]}
                      focused={focused}
                    />
                  );
                })}
              </div>
            </div>
          );
        })}
        {emptyNote != null && (
          <p
            className="account-hero-empty"
            data-testid="account-hero-empty"
            role="status"
          >
            {emptyNote}
          </p>
        )}
      </div>
      <span
        className="account-hero-scroll-cue"
        data-testid="account-hero-scroll-cue"
        aria-hidden={!showScrollCue}
      >
        Swipe for more →
      </span>
    </div>
  );
}
