import type { CSSProperties } from 'react';
import {
  forecastOf, forecastProblem, isLowerBound, POOL_LABEL, POOLS, quotaNote, resetText, staleReading,
  weekSpend, windowOf, windowProblem,
} from '../lib/antigravity';
import { fmt } from '../lib/fmt';
import type {
  AntigravityPool, AntigravityQuotaDomain, AntigravityQuotaForecast, AntigravityQuotaSet,
  AntigravityQuotaWindow, AntigravitySourceEntry,
} from '../types/envelope';

// #1146 — Antigravity's hero. Its two quota pools stand side by side as peers,
// each with its own week, its own 5-hour window and its own reset. Nothing is
// added across pools, windows or accounts, and the spend beside them belongs to
// the calendar week, not to a quota cycle.

const NO_SETS: AntigravityQuotaSet[] = [];

function verdictClass(forecast: AntigravityQuotaForecast | null): string {
  const projected = forecast?.projected_percent;
  if (projected == null) return '';
  return projected >= 100 ? ' is-over' : projected >= 90 ? ' is-warn' : ' is-good';
}

/** "resets in 3d 3h", or why there is no percentage to reset. An old reading
 *  says so, unless the note under the pools (`noted`) says it for all of them. */
function WindowLine({ window, nowMs, noted }: {
  window: AntigravityQuotaWindow | null; nowMs: number; noted: boolean;
}) {
  const problem = windowProblem(window);
  if (problem != null) return <>{problem}</>;
  const reset = resetText(window, nowMs);
  const age = noted ? null : staleReading(window, nowMs);
  return <>{age != null && `${age} · `}{reset != null && <>{reset.lead} <span>{reset.value}</span></>}</>;
}

function PoolBlock({ set, pool, nowMs, noted }: {
  set: AntigravityQuotaSet | null; pool: AntigravityPool; nowMs: number; noted: boolean;
}) {
  const week = set == null ? null : windowOf(set, pool, 10080);
  const fiveHour = set == null ? null : windowOf(set, pool, 300);
  return (
    <div className="hu-block" data-pool={pool}>
      <div className="hu-label">{POOL_LABEL[pool]} · week</div>
      <div className={week?.used_percent == null ? 'hu-num is-blank' : 'hu-num'}>
        {fmt.pct0(week?.used_percent)}
      </div>
      {set != null && (
        <>
          <div className="hu-reset"><WindowLine window={week} nowMs={nowMs} noted={noted} /></div>
          <div className="hu-reset hu-five-hour">
            5-hour{' '}
            {fiveHour?.used_percent != null && <><span>{fmt.pct0(fiveHour.used_percent)}</span> · </>}
            <WindowLine window={fiveHour} nowMs={nowMs} noted={noted} />
          </div>
        </>
      )}
    </div>
  );
}

function ForecastRows({ quota, set }: { quota: AntigravityQuotaDomain; set: AntigravityQuotaSet }) {
  const named = quota.sets.length > 1 && set.label != null ? ` · ${set.label}` : '';
  return (
    <>
      {POOLS.map((pool) => {
        const week = windowOf(set, pool, 10080);
        const forecast = forecastOf(quota, week);
        // A pool with nothing to show above says the same thing here.
        const problem = windowProblem(week) ?? forecastProblem(forecast);
        return (
          <div className="sup-row" key={pool}>
            <span className="sup-l">{POOL_LABEL[pool]} @ reset{named}</span>
            {problem == null
              ? <span className={`sup-v${verdictClass(forecast)}`}>{fmt.pct0(forecast!.projected_percent)}</span>
              : <span className="sup-v hu-absent">{problem.toLowerCase()}</span>}
          </div>
        );
      })}
    </>
  );
}

export function AntigravityHero({ entry, nowMs }: {
  entry: AntigravitySourceEntry | null; nowMs: number;
}) {
  const quota = entry?.data?.quota ?? null;
  const sets = quota?.sets ?? NO_SETS;
  const note = quota == null ? null : quotaNote(quota, nowMs);
  const spend = weekSpend(entry);
  const hero = entry?.data?.hero ?? null;
  return (
    <>
      <div className="hero-zone hero-usage">
        {(sets.length === 0 ? [null] : sets).map((set) => (
          <div className="hu-set" key={set?.key ?? 'none'}>
            {sets.length > 1 && set?.label != null && <div className="hu-set-name">{set.label}</div>}
            {POOLS.map((pool) => (
              <PoolBlock key={pool} set={set} pool={pool} nowMs={nowMs} noted={note != null} />
            ))}
          </div>
        ))}
        {note != null && <div className="hu-reset" data-testid="hero-quota-note">{note}</div>}
      </div>

      <div className="hero-zone hero-spent" role="group" aria-label="Spent this week">
        <div className="hs-label">SPENT THIS WEEK</div>
        {spend.kind === 'figure' && spend.lowerBound && <div className="hs-qualifier">at least</div>}
        <div
          className={spend.kind === 'figure' ? 'hs-big'
            : `hs-big is-blank${spend.text === '—' ? '' : ' hs-pending'}`}
          style={{ '--hs-chars': spend.text.length } as CSSProperties}
        >
          {spend.text}
        </div>
        {hero != null && hero.calls > 0 && hero.total_tokens != null && (
          <div className="hs-sub">
            <span>{hero.unverified_calls > 0 ? '≥' : ''}{fmt.tokens(hero.total_tokens)}</span> tokens
          </div>
        )}
        {spend.note != null && <div className="hs-sub hs-note">{spend.note}</div>}
      </div>

      <div className="hero-zone hero-support">
        {quota != null && sets.map((set) => <ForecastRows key={set.key} quota={quota} set={set} />)}
        <div className="sup-row">
          <span className="sup-l">$ / 1% used</span>
          <span className="sup-v hu-absent">not available</span>
        </div>
      </div>
    </>
  );
}

/** Antigravity's place in the All hero: both pools' weeks, smaller than the
 *  two providers beside them. */
export function AntigravityAllBlock({ entry, nowMs }: {
  entry: AntigravitySourceEntry | null; nowMs: number;
}) {
  const quota = entry?.data?.quota ?? null;
  const sets = quota?.sets ?? NO_SETS;
  const note = quota == null ? null : quotaNote(quota, nowMs);
  return (
    <div className="hu-block hu-block--antigravity" data-provider-block="antigravity">
      <div className="hu-label">ANTIGRAVITY · WEEK</div>
      {sets.map((set) => (
        <div className="hu-pools" key={set.key}>
          {sets.length > 1 && set.label != null && <span className="hu-pools-name">{set.label}</span>}
          {POOLS.map((pool) => {
            const window = windowOf(set, pool, 10080);
            return (
              <div className="hu-pool" data-pool={pool} key={pool}>
                <span className="hu-pool-name">{POOL_LABEL[pool]}</span>
                <span className={window?.used_percent == null ? 'hu-pool-num is-blank' : 'hu-pool-num'}>
                  {fmt.pct0(window?.used_percent)}
                </span>
                <span className="hu-reset"><WindowLine window={window} nowMs={nowMs} noted={note != null} /></span>
              </div>
            );
          })}
        </div>
      ))}
      {note != null && <div className="hu-reset">{note}</div>}
    </div>
  );
}

/** One chip for everything that limits Antigravity's part of the total. */
export function antigravityShareLabel(
  state: string | undefined, entry: AntigravitySourceEntry | null,
): string {
  if (state === 'not_counted') return 'Antigravity not counted';
  if (state === 'not_read') return 'Antigravity not read';
  if (state === 'empty') return 'Antigravity no data';
  const hero = entry?.data?.hero;
  return hero != null && isLowerBound(hero) ? 'Antigravity · partial cost' : 'Antigravity · local history';
}
