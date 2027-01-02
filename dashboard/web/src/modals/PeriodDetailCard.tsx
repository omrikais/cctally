import { fmt } from '../lib/fmt';
import { cacheVocabulary } from '../lib/cacheReportVocabulary';
import { useDisplayTz } from '../hooks/useDisplayTz';
import { ModelCostBars } from './ModelCostBars';
import type { DailyProviderLeg } from '../lib/dashboardPresentation';
import { PROVIDER_LABEL } from '../lib/providers';
import { usedText, weekNotes } from '../lib/antigravityWeeks';
import { CostFigure, FigureNotes, ModelsTable, TokenTiles } from '../components/AntigravityFigures';
import type { PeriodRow } from '../types/envelope';
import { modelChipClass, modelChipStyle } from '../lib/model';

interface Props {
  row: PeriodRow;
  variant: 'weekly' | 'monthly' | 'daily';
  accentClass: 'accent-cyan' | 'accent-pink' | 'accent-indigo';
  periodNoun?: string;
  windowLabel?: string;
  // #556 S2 §6.3 — the per-provider breakdown #312 §7.4 requires in exchange
  // for aggregating daily cost. Supplied only under All; a provider with no
  // activity that day is `null` rather than a $0.00 row, so the card can say
  // it had none instead of showing a figure nobody measured.
  providerLegs?: DailyProviderLeg[];
}

function DailyProviderLegs({ legs }: { legs: DailyProviderLeg[] }) {
  return (
    <div className="daily-provider-legs" data-testid="daily-provider-legs">
      {legs.map(({ source, row, unread }) => (
        <div key={source} className="daily-provider-leg" data-provider-leg={source}>
          <span className={`source-chip source-chip--${source}`}>{PROVIDER_LABEL[source]}</span>
          {row == null ? (
            <span className="muted">{unread ? 'Not read' : 'No activity'}</span>
          ) : (
            <>
              <span className="cost"><CostFigure cost={row.cost_usd} antigravity={row.antigravity} /></span>
              {/* §6.2 — chips render PER LEG. The merged row carries no model
                  set at all, because one stack over two providers' families
                  sharing one denominator is not a model split of anything. */}
              <span className="models-chips">
                {/* An unpriced model has no share of the cost, but it was used. */}
                {(row.antigravity?.models ?? []).filter((m) => m.cost_usd == null).map((m) => (
                  <span key={m.model} className={`chip ${modelChipClass(m.model)}`} style={modelChipStyle(m.model)} title="No price is known">{m.model}</span>
                ))}
                {row.models.map((m) => (
                  <span
                    key={m.model}
                    className={`chip ${m.chip}`}
                    style={modelChipStyle(m.model)}
                  >
                    {m.display}
                  </span>
                ))}
              </span>
            </>
          )}
        </div>
      ))}
    </div>
  );
}

export function PeriodDetailCard({
  row, variant, accentClass, periodNoun, windowLabel, providerLegs,
}: Props) {
  const display = useDisplayTz();
  const ctx = { tz: display.resolvedTz, offsetLabel: display.offsetLabel };
  // F1: was a hand-rolled UTC formatter built on getUTCMonth / getUTCDate
  // / getUTCHours / getUTCMinutes that hard-coded "UTC" in the output.
  // Replaced with `fmt.datetimeShort`, which honors ctx.tz and emits the
  // correct offset suffix from ctx.offsetLabel for the active display zone.
  const fmtSubscriptionWindow = (start: string, end: string): string =>
    `${fmt.datetimeShort(start, ctx)} → ${fmt.datetimeShort(end, ctx)}`;
  const deltaCls =
    row.delta_cost_pct == null ? 'flat' :
    row.delta_cost_pct > 0 ? 'up' : row.delta_cost_pct < 0 ? 'down' : 'flat';
  const noun =
    periodNoun ?? (variant === 'weekly' ? 'week' :
    variant === 'monthly' ? 'month' : 'day');
  const weeklyWindowLabel = row.week == null ? windowLabel ?? 'Subscription window'
    : row.week.week_source === 'calendar' ? 'Calendar week' : 'Reset cycle';
  // Claude's legacy daily row may have no source even under All. The detail
  // legs identify a one-provider day without changing the retained row.
  const active = (providerLegs ?? []).filter((leg) => leg.row != null);
  // A provider nobody read may have been active too, so it leaves no such day.
  const singleProvider = active.length === 1 && !providerLegs?.some((leg) => leg.unread)
    ? active[0].source : null;
  const visibleSource = singleProvider ?? (row.source !== 'all' ? row.source : null);
  // "Today" for daily; "Now" for weekly/monthly. Only rendered when
  // is_current is true (today's date / current week / current month).
  const currentLabel = variant === 'daily' ? 'Today' : 'Now';
  return (
    <div className={`detail-card ${accentClass}`}>
      <div className="head">
        <div className="big">
          {visibleSource != null && (
            <span
              className={`source-chip source-chip--${visibleSource}`}
              data-period-source={visibleSource}
            >
              {PROVIDER_LABEL[visibleSource]}
            </span>
          )}
          {row.label}
          {row.is_current && <span className="pill-current">{currentLabel}</span>}
        </div>
        <div>
          <span className="cost" style={{ color: 'var(--text)', fontWeight: 700 }}>
            {row.antigravity == null && row.cost_partial && row.cost_usd != null && (
              <span title="Some Antigravity calls have no price">
                <span className="sr-only">at least </span><span aria-hidden="true">≥</span>
              </span>
            )}
            <CostFigure cost={row.cost_usd} antigravity={row.antigravity} />
          </span>
          {' '}
          {row.delta_cost_pct == null
            ? <span className="delta flat">—</span>
            : <span className={`delta ${deltaCls}`}>{fmt.deltaPct(row.delta_cost_pct)} vs prior {noun}</span>}
        </div>
      </div>
      {variant === 'weekly' && row.week_start_at && row.week_end_at && (
        <div className="window">
          {row.limit_label != null && `${row.limit_label} · `}
          {weeklyWindowLabel}: {fmtSubscriptionWindow(row.week_start_at, row.week_end_at)}
        </div>
      )}
      <ModelCostBars rows={row.models.map((m) => ({ model: m.model, cost_usd: m.cost_usd, label: m.display }))} />
      {/* A single-provider day keeps its native model rows under All. Its
          source chip and cost bars already give the complete breakdown;
          rendering the legs would repeat every model chip and add an empty
          sibling. A merged day has no model rows and needs both legs. */}
      {providerLegs && !singleProvider && <DailyProviderLegs legs={providerLegs} />}

      {row.antigravity && <ModelsTable models={row.antigravity.models} />}
      {/* A week whose usage is counted elsewhere has no figures to show. */}
      {(row.week == null || row.antigravity != null) && <div className="tokens-row">
        {row.antigravity ? <TokenTiles row={row.antigravity} /> : row.codex_tokens ? (
          <>
            <div className="t"><span className="k">Input</span><span className="v">{fmt.compact(row.codex_tokens.input_tokens)}</span></div>
            <div className="t"><span className="k">Cached input</span><span className="v">{fmt.compact(row.codex_tokens.cached_input_tokens)}</span></div>
            <div className="t"><span className="k">Output</span><span className="v">{fmt.compact(row.codex_tokens.output_tokens)}</span></div>
            <div className="t"><span className="k">Reasoning</span><span className="v">{fmt.compact(row.codex_tokens.reasoning_output_tokens)}</span></div>
            <div className="t"><span className="k">Total</span><span className="v">{fmt.compact(row.codex_tokens.total_tokens)}</span></div>
          </>
        ) : (
          <>
            <div className="t"><span className="k">Input</span><span className="v">{fmt.compact(row.input_tokens)}</span></div>
            <div className="t"><span className="k">Output</span><span className="v">{fmt.compact(row.output_tokens)}</span></div>
            <div className="t"><span className="k">Cache+</span><span className="v">{fmt.compact(row.cache_creation_tokens)}</span></div>
            <div className="t"><span className="k">Cache-read</span><span className="v">{fmt.compact(row.cache_read_tokens)}</span></div>
            <div className="t"><span className="k">Total</span><span className="v">{fmt.compact(row.total_tokens)}</span></div>
          </>
        )}
        {row.cache_hit_pct != null && (
          <div className="t cache">
            {/* #443 S2 — source-aware: on a Codex row this figure is
                cached_input / input, which is token reuse, not a cache hit. */}
            <span className="k">{cacheVocabulary(row.source ?? 'claude').percentLabel}</span>
            <span className="v">{row.cache_hit_pct.toFixed(1)}%</span>
            <div className="bar">
              <div
                className="fill"
                style={{ width: `${Math.min(100, Math.max(0, row.cache_hit_pct))}%` }}
              />
            </div>
          </div>
        )}
      </div>}
      {row.source === 'all' && row.total_tokens == null && (
        <p className="ag-note">Tokens are not added: not every Antigravity call has a verified count.</p>
      )}
      {variant === 'weekly' && (
        <div className="stats2">
          <div className="s"><span className="k">Used %</span><span className="v">{usedText(row)}</span></div>
          <div className="s"><span className="k">$/1%</span><span className="v">{fmt.usd2(row.dollar_per_pct)}</span></div>
        </div>
      )}
      {(row.antigravity || row.week) && (
        <FigureNotes row={row.antigravity} notes={row.week ? weekNotes(row.week) : []} />
      )}
    </div>
  );
}
