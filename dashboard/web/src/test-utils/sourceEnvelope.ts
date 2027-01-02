// #294 S5 — shared source-bundle fixture builders for co-located tests.
//
// These mirror the representative `sources` bundle added to
// `__tests__/fixtures/envelope.json` so both fixture conventions agree (there
// is no single chokepoint — see the plan's Global Constraints). Every builder
// returns a plain object checked with `satisfies` against the transcribed wire
// types in `types/envelope.ts`, so a drift between a builder and the type is a
// compile error.
//
// Defaults: Claude `ok`, Codex `ok` with two quota windows, `all` with a
// non-null `combined`. Pass a shallow override object to any builder to tweak
// one field (mirrors the `{...base, ...over}` convention used by the session /
// basket fixture builders).
import type {
  AccountCard,
  AllComposition,
  AllCombined,
  AllCombinedLeg,
  AllCombinedPeriod,
  AllSourceData,
  AntigravityBudgetAlertRow,
  AntigravityFigures,
  AntigravityModelRow,
  AntigravityQuotaAlertRow,
  AntigravityQuotaWindow,
  AntigravitySourceData,
  AntigravitySourceEntry,
  AntigravityWeekCoverage,
  AntigravityWeekLimit,
  AntigravityWeekly,
  AntigravityWeeklyPool,
  AntigravityWeekRow,
  ClaudeAccountWeekEnvelope,
  ClaudeBudgetDomain,
  ClaudeSourceData,
  CodexAccountScope,
  CodexCycle,
  CodexQuotaForecast,
  CodexSourceData,
  CombinedUnavailable,
  CurrentWeekEnvelope,
  ProviderBudgetStatus,
  SourceEntry,
  SourcesMap,
} from '../types/envelope';

// The four S4 source fields as they appear on the REAL wire: the flat per-source
// `sources` map plus its three top-level sibling scalars. Spread onto an
// `Envelope` (NOT nested under `sources`) — see `_source_bundle_to_envelope` in
// bin/_cctally_dashboard_envelope.py and the guard in
// __tests__/sourceWireShape.test.ts. Fields are REQUIRED here (unlike the
// additive-optional `Envelope` fields) so test bodies can mutate
// `slice.sources.codex` without null-guarding.
export interface SourceEnvelopeSlice {
  source_schema_version: number;
  default_source: string;
  source_order: string[];
  sources: SourcesMap;
}

// ---- Codex ------------------------------------------------------------

export function makeCodexSourceData(): CodexSourceData {
  const activeA = {
    key: 'quota:codex-5h',
    current_percent: 42.0,
    captured_at: '2026-04-24T13:00:00Z',
    resets_at: '2026-04-24T18:00:00Z',
    freshness: 'fresh' as const,
    stale_after_seconds: 900,
  };
  const activeB = {
    key: 'quota:codex-weekly',
    current_percent: 61.0,
    captured_at: '2026-04-24T13:00:00Z',
    resets_at: '2026-04-30T00:00:00Z',
    freshness: 'fresh' as const,
    stale_after_seconds: 3600,
  };
  const summary = {
    window_count: 2,
    active_window_count: 2,
    latest_percent: 61.0,
    freshness: 'fresh' as const,
    active: [activeA, activeB],
  };
  const budgetStatus = {
    period: 'calendar-month',
    budget_usd: 100.0,
    spent_usd: 38.5,
    remaining_usd: 61.5,
    consumption_pct: 38.5,
    verdict: 'ok' as const,
    low_confidence: false,
    window_start_at: '2026-04-01T00:00:00Z',
    window_end_at: '2026-05-01T00:00:00Z',
    recent_24h_usd: 4.2,
    alert_thresholds: [90, 100],
    pace: {
      daily_usd: 1.6,
      projected_low_usd: 48.0,
      projected_high_usd: 55.0,
      week_avg_projection_usd: 50.0,
    },
  };
  return {
    hero: {
      cost_usd: 12.3,
      input_tokens: 480000,
      cached_input_tokens: 120000,
      output_tokens: 64000,
      reasoning_output_tokens: 8000,
      total_tokens: 552000,
      cycle: {
        window_minutes: 10080,
        start_at: '2026-04-23T00:00:00Z',
        resets_at: '2026-04-30T00:00:00Z',
      },
      quota: summary,
      budget: budgetStatus,
      alerts: { count: 1 },
    },
    periods: {
      daily: {
        rows: [
          {
            label: '2026-04-24',
            cost_usd: 12.3,
            input_tokens: 480000,
            cached_input_tokens: 120000,
            output_tokens: 64000,
            reasoning_output_tokens: 8000,
            total_tokens: 552000,
            models: ['gpt-5'],
          },
        ],
        total_cost_usd: 12.3,
        total_tokens: 552000,
        display_tz: 'UTC',
      },
      monthly: {
        rows: [
          {
            label: '2026-04',
            cost_usd: 38.5,
            input_tokens: 1500000,
            cached_input_tokens: 400000,
            output_tokens: 200000,
            reasoning_output_tokens: 25000,
            total_tokens: 1700000,
            models: ['gpt-5'],
          },
        ],
        total_cost_usd: 38.5,
        total_tokens: 1700000,
        display_tz: 'UTC',
      },
      weekly: {
        rows: [
          {
            label: '04-20',
            cost_usd: 20.1,
            input_tokens: 800000,
            cached_input_tokens: 200000,
            output_tokens: 100000,
            reasoning_output_tokens: 12000,
            total_tokens: 900000,
            models: ['gpt-5'],
          },
        ],
        total_cost_usd: 20.1,
        total_tokens: 900000,
        display_tz: 'UTC',
      },
    },
    sessions: {
      rows: [
        {
          key: 'session:codex-a',
          source: 'codex',
          label: 'Session 1',
          last_activity: '2026-04-24T12:30:00Z',
          cost_usd: 6.4,
          input_tokens: 240000,
          cached_input_tokens: 60000,
          output_tokens: 32000,
          reasoning_output_tokens: 4000,
          total_tokens: 276000,
          models: ['gpt-5'],
        },
        {
          key: 'session:codex-b',
          source: 'codex',
          label: 'Session 2',
          last_activity: '2026-04-24T11:00:00Z',
          cost_usd: 5.9,
          input_tokens: 240000,
          cached_input_tokens: 60000,
          output_tokens: 32000,
          reasoning_output_tokens: 4000,
          total_tokens: 276000,
          models: ['gpt-5-codex'],
        },
      ],
      total_sessions: 2,
      total_cost_usd: 12.3,
      total_tokens: 552000,
    },
    quota: {
      summary,
      histories: [
        {
          key: 'quota:codex-5h',
          source: 'codex',
          label: '5-hour limit',
          observed_slot: 0,
          window_minutes: 300,
          current_percent: 42.0,
          captured_at: '2026-04-24T13:00:00Z',
          freshness: 'fresh',
          stale_after_seconds: 900,
          forecast: {
            status: 'ok',
            current_percent: 42.0,
            rate_percent_per_hour: 8.0,
            projected_percent: 74.0,
            resets_at: '2026-04-24T18:00:00Z',
            remaining_seconds: 18000,
            sample_count: 6,
            sample_span_seconds: 3600,
            confidence: 'high',
          },
        },
        {
          key: 'quota:codex-weekly',
          source: 'codex',
          label: 'Weekly limit',
          observed_slot: 0,
          window_minutes: 10080,
          current_percent: 61.0,
          captured_at: '2026-04-24T13:00:00Z',
          freshness: 'fresh',
          stale_after_seconds: 3600,
          forecast: {
            status: 'ok',
            current_percent: 61.0,
            rate_percent_per_hour: 1.5,
            projected_percent: 80.0,
            resets_at: '2026-04-30T00:00:00Z',
            remaining_seconds: 216000,
            sample_count: 10,
            sample_span_seconds: 86400,
            confidence: 'medium',
          },
        },
      ],
      milestones: [
        {
          key: 'quota_milestone:codex-a',
          source: 'codex',
          block_key: 'block:codex-5h',
          percent: 40,
          captured_at: '2026-04-24T12:45:00Z',
        },
      ],
      blocks: [
        {
          key: 'block:codex-5h',
          source: 'codex',
          label: '13:00 Apr 24 UTC',
          window_minutes: 300,
          start_at: '2026-04-24T13:00:00Z',
          end_at: '2026-04-24T18:00:00Z',
          resets_at: '2026-04-24T18:00:00Z',
          current_percent: 42.0,
          orphaned: false,
          is_active: true,
          cost_usd: 12.3,
          model_breakdowns: [
            { modelName: 'gpt-5', cost: 8.0 },
            { modelName: 'gpt-5-codex', cost: 4.3 },
          ],
        },
      ],
    },
    budget: {
      status: budgetStatus,
      milestones: [
        {
          period_start_at: '2026-04-01T00:00:00Z',
          period: 'calendar-month',
          threshold: 90,
          budget_usd: 100.0,
          spent_usd: 90.5,
          consumption_pct: 90.5,
        },
      ],
      projected: [
        {
          period: 'calendar-month',
          threshold: 90,
          projected_value: 92.0,
          denominator: 100.0,
          crossed_at: '2026-04-20T00:00:00Z',
          alerted_at: '2026-04-20T00:00:05Z',
        },
      ],
    },
    projects: {
      rows: [
        {
          key: 'project:codex-alpha',
          source: 'codex',
          label: 'alpha',
          session_count: 3,
          first_seen: '2026-04-20T00:00:00Z',
          last_seen: '2026-04-24T12:30:00Z',
          cost_usd: 8.0,
          input_tokens: 320000,
          cached_input_tokens: 80000,
          output_tokens: 40000,
          reasoning_output_tokens: 5000,
          total_tokens: 360000,
        },
      ],
      total_cost_usd: 12.3,
      total_tokens: 552000,
    },
    alerts: {
      rows: [
        {
          key: 'alert:codex-budget-90',
          source: 'codex',
          axis: 'codex_budget',
          period: 'calendar-month',
          threshold: 90,
          value: 90.5,
          // #556 S3: a v7 Codex row carries both, equal-valued.
          alerted_at: '2026-04-20T00:00:00Z',
          created_at: '2026-04-20T00:00:00Z',
        },
      ],
    },
  } satisfies CodexSourceData;
}

// ---- #416: the DECORATED (>1 real account) Codex shape ----------------
//
// The three conditional surfaces that appear together under decoration (R8):
// camelCase `accounts[]` cards, mixed-case `hero.cycles[]`, and the fully
// snake_case `account_scopes` children. `ACCOUNT_A` has real evidence,
// `ACCOUNT_B` has different evidence, and `ACCOUNT_EMPTY` is the reported
// symptom — a registered account with nothing in this cycle.
export const ACCOUNT_A = 'a'.repeat(32);
export const ACCOUNT_B = 'b'.repeat(32);
export const ACCOUNT_EMPTY = 'e'.repeat(32);

// #564 — a full native cycle width ending at the fixture's clock. `ACCOUNT_EMPTY`
// has no live cycle, so the server totals its card over this window and
// publishes the bounds; the fixture carries them for the same reason.
export const FALLBACK_SPEND_WINDOW = {
  kind: 'trailing-cycle',
  startAt: '2026-04-17T13:00:00Z',
  endAt: '2026-04-24T13:00:00Z',
} as const;

export function accountCard(over: Partial<AccountCard> & { accountKey: string }): AccountCard {
  const { unattributed, spendWindow, ...wireFields } = over;
  return {
    // Preserve every additive wire field carried by the override. Keeping a
    // hand-maintained property list here silently drops the next AccountCard
    // field while leaving the fixture structurally valid.
    ...wireFields,
    accountKey: over.accountKey,
    label: over.label ?? over.accountKey.slice(0, 4),
    plan: over.plan ?? 'pro',
    active: over.active ?? false,
    weeklyPercent: over.weeklyPercent ?? null,
    fiveHourPercent: over.fiveHourPercent ?? null,
    resetsAt: over.resetsAt ?? null,
    spendUsd: over.spendUsd ?? 0,
    inputTokens: over.inputTokens ?? 0,
    cachedInputTokens: over.cachedInputTokens ?? 0,
    outputTokens: over.outputTokens ?? 0,
    reasoningOutputTokens: over.reasoningOutputTokens ?? 0,
    totalTokens: over.totalTokens ?? 0,
    ...(unattributed ? { unattributed: true as const } : {}),
    ...(spendWindow ? { spendWindow } : {}),
  };
}

function accountScope(over: {
  marker: string;
  is_empty?: boolean;
  cost?: number;
  alerts?: CodexAccountScope['alerts']['rows'];
}): CodexAccountScope {
  const cost = over.cost ?? 1;
  const period = {
    rows: over.is_empty ? [] : [{
      label: `${over.marker}-04-24`,
      cost_usd: cost,
      input_tokens: 10,
      cached_input_tokens: 2,
      output_tokens: 4,
      reasoning_output_tokens: 1,
      total_tokens: 17,
      models: ['gpt-5'],
    }],
    total_cost_usd: over.is_empty ? 0 : cost,
    total_tokens: over.is_empty ? 0 : 17,
    display_tz: 'UTC',
  };
  return {
    is_empty: over.is_empty ?? false,
    periods: { daily: period, monthly: period, weekly: period },
    sessions: {
      rows: over.is_empty ? [] : [{
        key: `session:${over.marker}`,
        source: 'codex' as const,
        label: `Session ${over.marker}`,
        last_activity: '2026-04-24T12:30:00Z',
        cost_usd: cost,
        input_tokens: 10,
        cached_input_tokens: 2,
        output_tokens: 4,
        reasoning_output_tokens: 1,
        total_tokens: 17,
        models: ['gpt-5'],
      }],
      total_sessions: over.is_empty ? 0 : 1,
      total_cost_usd: over.is_empty ? 0 : cost,
      total_tokens: over.is_empty ? 0 : 17,
    },
    projects: {
      rows: over.is_empty ? [] : [{
        key: `project:${over.marker}`,
        source: 'codex' as const,
        label: `proj-${over.marker}`,
        session_count: 1,
        first_seen: '2026-04-20T00:00:00Z',
        last_seen: '2026-04-24T12:30:00Z',
        cost_usd: cost,
        input_tokens: 10,
        cached_input_tokens: 2,
        output_tokens: 4,
        reasoning_output_tokens: 1,
        total_tokens: 17,
      }],
      total_cost_usd: over.is_empty ? 0 : cost,
      total_tokens: over.is_empty ? 0 : 17,
    },
    cache_report: null,
    budget: { status: null, milestones: [], projected: [] },
    quota: {
      summary: {
        window_count: over.is_empty ? 0 : 1,
        active_window_count: over.is_empty ? 0 : 1,
        latest_percent: over.is_empty ? null : 30,
        freshness: over.is_empty ? 'unavailable' : 'fresh',
        active: [],
      },
      histories: [],
      milestones: [],
      blocks: [],
      cycle_index: over.is_empty ? [] : [{
        key: `cycle:${over.marker}`,
        start_at_utc: '2026-04-23T00:00:00Z',
        end_at_utc: '2026-04-30T00:00:00Z',
        resets_at_utc: '2026-04-30T00:00:00Z',
        label: `${over.marker} cycle`,
        is_current: true,
        milestone_count: 1,
        block_count: 1,
        detail_stamp: `${over.marker}-stamp`,
      }],
    },
    alerts: { rows: over.alerts ?? [], actual_thresholds: [90], projected_thresholds: [90] },
  };
}

// The parent's per-account weekly quota rows. Under decoration the server
// stamps `account_key` on every `quota.histories` row, so the merged subtree
// carries ONE weekly history PER ACCOUNT — which is exactly why picking
// `histories.find(w => w.window_minutes === 10080)` publishes whichever account
// happens to sort first as "the" forecast (#416 QA P0).
function accountWeeklyHistory(
  accountKey: string,
  over: {
    percent: number;
    projected: number;
    confidence: CodexQuotaForecast['confidence'];
    marker: string;
  },
): CodexSourceData['quota']['histories'][number] {
  return {
    key: `quota:codex-weekly-${over.marker}`,
    source: 'codex',
    account_key: accountKey,
    label: '7-day limit',
    observed_slot: 0,
    window_minutes: 10080,
    current_percent: over.percent,
    captured_at: '2026-04-24T13:00:00Z',
    freshness: 'fresh',
    stale_after_seconds: 3600,
    forecast: {
      status: 'ok',
      current_percent: over.percent,
      rate_percent_per_hour: 1.5,
      projected_percent: over.projected,
      resets_at: '2026-04-30T00:00:00Z',
      remaining_seconds: 216000,
      sample_count: 10,
      sample_span_seconds: 86400,
      confidence: over.confidence,
    },
  } as CodexSourceData['quota']['histories'][number];
}

// #416 QA P2-1: the children are mirrored HERE rather than left to an opt-in
// second call. A decorated provider builds both halves from the SAME
// observations — `_quota_read_model` over the merged set for the parent, over
// each account's partition for its child — so a parent weekly row stamped
// `account_key: A` always implies A's child holds that row. The split builder
// let a test construct the opposite (a stamped parent over empty children),
// which is not a wire shape, and any selector that consults a child then reads
// as broken against a fixture rather than against the server.
// #556 S5 §4.8 — give each per-account CHILD its own configured-budget status,
// distinct from the parent's ($100 / calendar-month / ok) and from each other's.
// A focused block that fell back to the parent would then print $100 where the
// child says something else, so the check is value-distinctness rather than
// mere presence.
export function withScopedCodexBudget(
  data: CodexSourceData,
  byAccount: Record<string, ProviderBudgetStatus | null>,
): CodexSourceData {
  const scopes = data.account_scopes ?? {};
  return {
    ...data,
    account_scopes: Object.fromEntries(
      Object.entries(scopes).map(([key, child]) => [
        key,
        key in byAccount
          ? { ...child, budget: { ...child.budget, status: byAccount[key] } }
          : child,
      ]),
    ),
  };
}

export function makeScopedCodexBudgetStatus(
  over: Partial<ProviderBudgetStatus> = {},
): ProviderBudgetStatus {
  return {
    period: 'calendar-week',
    budget_usd: 42.0,
    spent_usd: 9.25,
    remaining_usd: 32.75,
    consumption_pct: 22.0,
    verdict: 'ok',
    low_confidence: false,
    window_start_at: '2026-04-20T00:00:00Z',
    window_end_at: '2026-04-27T00:00:00Z',
    recent_24h_usd: 1.1,
    alert_thresholds: [75],
    pace: {
      daily_usd: 2.31,
      projected_low_usd: 15.0,
      projected_high_usd: 18.0,
      week_avg_projection_usd: 16.2,
    },
    ...over,
  };
}

export function makeDecoratedCodexSourceData(): CodexSourceData {
  return withAccountScopedQuotaHistories(makeDecoratedCodexParentOnly());
}

function makeDecoratedCodexParentOnly(): CodexSourceData {
  const base = makeCodexSourceData();
  // The representative account's weekly window is the one `hero.quota.active`
  // joins against, so it keeps its shipped key and simply gains the stamp. It
  // projects OVER the cap; the sibling is comfortably OK — the two verdicts the
  // reported defect showed as one.
  const siblingWeekly = accountWeeklyHistory(ACCOUNT_B, {
    percent: 12, projected: 31, confidence: 'low', marker: 'b',
  });
  // #416 QA P1 — the sibling's window is LIVE, so the server lists it in
  // `quota.summary.active` exactly like the representative account's. The
  // builder used to stamp a second weekly HISTORY without its matching active
  // row, which no wire ever emits: `_quota_read_model` appends an active row for
  // every non-model-scoped history whose `baseline.resets_at > now`. A gate that
  // reads that server-side liveness decision would have blanked a live window
  // against the old fixture, so the fidelity gap had to close first.
  const summary = {
    ...base.quota.summary,
    window_count: base.quota.summary.window_count + 1,
    active_window_count: base.quota.summary.active_window_count + 1,
    // #429 — under decoration the server stamps the owner on active rows too.
    active: [
      ...base.quota.summary.active.map((row) => ({ ...row, account_key: ACCOUNT_A })),
      {
        key: siblingWeekly.key,
        account_key: ACCOUNT_B,
        current_percent: 12.0,
        captured_at: '2026-04-24T13:00:00Z',
        resets_at: '2026-04-29T00:00:00Z',
        freshness: 'fresh' as const,
        stale_after_seconds: 3600,
      },
    ],
  };
  return {
    ...base,
    quota: {
      ...base.quota,
      summary,
      histories: [
        ...base.quota.histories.map((row) => ({
          ...row,
          account_key: ACCOUNT_A,
          ...(row.window_minutes === 10080
            ? {
              forecast: {
                ...row.forecast,
                projected_percent: 104,
                confidence: 'high' as const,
              },
            }
            : {}),
        })),
        siblingWeekly,
      ],
    },
    hero: {
      ...base.hero,
      // `hero.quota` is BUILT FROM `quota.summary`: the source builder passes
      // `quota["summary"]` straight into the hero. Publication then FREEZES the
      // two into separate mappings holding equal values, so keeping them in
      // step is a promise about value equality, not aliasing.
      //
      // #429: a captured production snapshot once carried older `captured_at`
      // values in `hero.quota.active[]` than in `quota.summary.active[]`. That
      // was NOT an earlier hero generation, as this comment previously
      // reasoned — the build filled the active row's `captured_at` from the
      // interpreted baseline while the idle clock refilled it from the latest
      // physical observation, and the clock only ever replaced
      // `quota.summary`. The server now derives both from one helper and
      // re-derives the hero's copy on every tick, so the delivered envelope is
      // coherent too. This fixture already modelled the coherent wire and is
      // unchanged.
      quota: summary,
      cycles: [
        {
          accountKey: ACCOUNT_A,
          window_minutes: 10080,
          start_at: '2026-04-23T00:00:00Z',
          resets_at: '2026-04-30T00:00:00Z',
          used_percent: 61,
          cost_usd: 8.0,
          total_tokens: 400000,
        },
        {
          accountKey: ACCOUNT_B,
          window_minutes: 10080,
          start_at: '2026-04-22T00:00:00Z',
          resets_at: '2026-04-29T00:00:00Z',
          used_percent: 12,
          cost_usd: 4.3,
          total_tokens: 152000,
        },
      ],
    },
    accounts: [
      accountCard({
        accountKey: ACCOUNT_A, label: 'work@example.com', weeklyPercent: 61,
        spendUsd: 8.0, inputTokens: 320000, totalTokens: 400000,
      }),
      accountCard({
        accountKey: ACCOUNT_B, label: 'personal@example.com', weeklyPercent: 12,
        spendUsd: 4.3, inputTokens: 120000, totalTokens: 152000,
      }),
      accountCard({
        accountKey: ACCOUNT_EMPTY, label: 'quiet@example.com',
        spendWindow: FALLBACK_SPEND_WINDOW,
      }),
    ],
    account_scopes: {
      [ACCOUNT_A]: accountScope({
        marker: 'A',
        cost: 8.0,
        alerts: [
          {
            key: 'alert:codex-quota-a', source: 'codex', axis: 'quota',
            threshold: 90, severity: 'warn',
            alerted_at: '2026-04-24T09:00:00Z', created_at: '2026-04-24T09:00:00Z',
            account_key: ACCOUNT_A,
          },
          // A vendor-wide crossing: visible under focus, LABELLED vendor-wide,
          // never attributed to the focused account.
          {
            key: 'alert:codex-budget-90', source: 'codex', axis: 'codex_budget',
            period: 'calendar-month', threshold: 90, value: 90.5,
            alerted_at: '2026-04-20T00:00:00Z',
            created_at: '2026-04-20T00:00:00Z', account_key: '*',
          },
        ],
      }),
      [ACCOUNT_B]: accountScope({ marker: 'B', cost: 4.3 }),
      [ACCOUNT_EMPTY]: accountScope({ marker: 'E', is_empty: true }),
    },
  } satisfies CodexSourceData;
}

// The child scopes mirror the parent's shape, so each account's own weekly
// history lives in its own subtree — that is what a FOCUSED read renders.
// `makeDecoratedCodexSourceData` applies it, so the two halves can never
// disagree about which account owns which projection; it is exported because a
// transform that rewrites the PARENT (`withExpiredWeekly`,
// `withStaleButLiveWeekly`) must re-derive the children afterwards. Idempotent —
// every call rebuilds the children from the parent.
//
// Assumes each account's window carries a DISTINCT key, which is what the
// key-join below needs to attribute an active row. Two accounts sharing one
// `$CODEX_HOME` root collide on that key; `withSharedRootWeeklyWindows` writes
// those children out directly instead.
export function withAccountScopedQuotaHistories(
  data: CodexSourceData,
): CodexSourceData {
  const byAccount = new Map(
    (data.quota.histories ?? [])
      .filter((row) => row.account_key != null && row.window_minutes === 10080)
      .map((row) => [row.account_key as string, row] as const),
  );
  const scopes = { ...(data.account_scopes ?? {}) };
  const activeByKey = new Map(
    (data.quota.summary.active ?? []).map((row) => [row.key, row] as const),
  );
  for (const [key, scope] of Object.entries(scopes)) {
    const own = byAccount.get(key);
    // A child's `quota.summary.active` is built from the CHILD's observations,
    // so it holds exactly this account's live windows — the same rows the parent
    // lists, narrowed. Mirroring it here keeps the scoped fixture honest about
    // which of its windows is still running (#416 QA P1).
    const ownActive = own == null ? undefined : activeByKey.get(own.key);
    // The other three summary fields are DERIVED from the same active rows by
    // `_quota_read_model`, so they move together or the child contradicts
    // itself: `latest_percent` is a MAX over the active rows (`None` when there
    // are none), and `freshness` is `fresh` when every active row is fresh,
    // `unavailable` when there are no active rows at all, `stale` otherwise.
    // Leaving `accountScope()`'s `30` / `fresh` in place while zeroing
    // `active_window_count` produced a child that reported a latest percent and
    // fresh quota with no active window — a shape no wire emits, and one
    // `focusedHero` would have carried straight onto the hero.
    scopes[key] = {
      ...scope,
      quota: {
        ...scope.quota,
        histories: own == null ? [] : [own],
        summary: {
          ...scope.quota.summary,
          active_window_count: ownActive == null ? 0 : 1,
          latest_percent: ownActive?.current_percent ?? null,
          freshness: ownActive == null
            ? 'unavailable'
            : ownActive.freshness === 'fresh' ? 'fresh' : 'stale',
          active: ownActive == null ? [] : [ownActive],
        },
      },
    };
  }
  return { ...data, account_scopes: scopes };
}

// ---- #1222: one scope with TWO live weekly windows ---------------------
//
// One account used from two `$CODEX_HOME` roots: a fresh 25% window the server
// resolved, and a stale 80% one it did not. The loser is listed first, is
// higher and has the same reset, so every choice a client could make for itself
// (first, highest, matching the cycle's reset) picks the wrong row. `resolved:
// false` publishes the server's `null`. Without `account` the undecorated
// parent carries the pair.
export const FRESH_WEEKLY_KEY = 'quota:codex-weekly-fresh';
export const STALE_WEEKLY_KEY = 'quota:codex-weekly-stale';

export function withTwoLiveWeeklyWindows(
  data: CodexSourceData,
  { account, resolved = true }: { account?: string; resolved?: boolean } = {},
): CodexSourceData {
  type Quota = CodexSourceData['quota'];
  const mine = (row: { account_key?: string }) => row.account_key === account;
  const template = data.quota.histories.find(
    (row) => row.window_minutes === 10080 && mine(row),
  )!;
  const windowOf = (key: string, percent: number, freshness: 'fresh' | 'stale') => {
    const status = freshness === 'fresh' ? 'ok' as const : 'stale' as const;
    return {
      history: {
        ...template,
        key,
        freshness,
        current_percent: percent,
        forecast: {
          ...template.forecast,
          status,
          current_percent: percent,
          projected_percent: status === 'ok' ? 40 : null,
        },
      },
      active: {
        key,
        ...(account == null ? {} : { account_key: account }),
        current_percent: percent,
        captured_at: template.captured_at!,
        resets_at: template.forecast.resets_at!,
        freshness,
        stale_after_seconds: template.stale_after_seconds,
      },
    };
  };
  const windows = [
    windowOf(STALE_WEEKLY_KEY, 80, 'stale'), windowOf(FRESH_WEEKLY_KEY, 25, 'fresh'),
  ];
  const withPair = (quota: Quota): Quota => {
    const active = [
      ...quota.summary.active.filter((row) => row.key !== template.key),
      ...windows.map((w) => w.active),
    ];
    return {
      ...quota,
      histories: [
        ...quota.histories.filter((row) => row.key !== template.key),
        ...windows.map((w) => w.history),
      ],
      summary: {
        ...quota.summary,
        window_count: active.length,
        active_window_count: active.length,
        latest_percent: Math.max(...active.map((row) => row.current_percent)),
        freshness: 'stale',
        active,
      },
    };
  };
  const publish = (quota: Quota): Quota => ({
    ...withPair(quota), current_weekly_key: resolved ? FRESH_WEEKLY_KEY : null,
  });
  const quota = account == null ? publish(data.quota) : withPair(data.quota);
  const next = { ...data, quota, hero: { ...data.hero, quota: quota.summary } };
  if (account == null) return next;
  const child = data.account_scopes![account];
  return {
    ...next,
    account_scopes: {
      ...data.account_scopes,
      [account]: { ...child, quota: publish(child.quota) },
    },
  };
}

// ---- #416 QA P2-1: two accounts sharing ONE `$CODEX_HOME` root ---------
//
// The quota row key is `dashboard_resource_key("quota", "codex",
// source_root_key, logical_limit_key, observed_slot, window_minutes)` and
// carries NO account; `_codex_logical_limit_key` carries none either (its
// `limitId` is the same literal for every account of one provider). Under a
// single root, two accounts' weekly windows are therefore TWO history rows with
// ONE key — `build_history` partitions by the full `QuotaWindowIdentity`
// (account included) while `dashboard_resource_key` does not, and
// `adopt_unidentified_observations` states the rule outright: "two identified
// accounts sharing an identical physical window key stay separate windows".
// `_codex_account_scopes_wire`'s own docstring names this the shape the
// per-account reads exist for ("`quota_window_blocks` and
// `quota_window_snapshots` both carry two rows when two accounts share one
// physical root"), so it is designed for, not hypothetical.
//
// `ACCOUNT_A`'s window is LIVE; `ACCOUNT_B`'s reset nine days ago. The parent's
// `quota.summary.active` consequently lists that ONE key ONCE, contributed by
// A — which is precisely why a key-only liveness lookup taken from the PARENT
// revives B.
//
// The children are written out here rather than mirrored through
// `withAccountScopedQuotaHistories`: that helper attributes an active row to a
// child BY KEY, and under a shared root the key no longer identifies the
// account. The server has no such problem — each child comes from
// `_quota_read_model` over that ACCOUNT's own observations — so constructing
// them directly is the faithful emulation.
export const SHARED_ROOT_WEEKLY_KEY = 'quota:codex-weekly';

export function withSharedRootWeeklyWindows(data: CodexSourceData): CodexSourceData {
  const weeklyOf = (accountKey: string) => (data.quota.histories ?? []).find(
    (row) => row.account_key === accountKey && row.window_minutes === 10080,
  )!;
  const liveWeekly = {
    ...weeklyOf(ACCOUNT_A),
    key: SHARED_ROOT_WEEKLY_KEY,
    current_percent: 78.2,
    captured_at: '2026-04-24T13:00:00Z',
    freshness: 'fresh' as const,
    forecast: {
      ...weeklyOf(ACCOUNT_A).forecast,
      status: 'ok' as const,
      current_percent: 78.2,
      projected_percent: 91.0,
      resets_at: '2026-04-30T00:00:00Z',
      confidence: 'high' as const,
    },
  };
  // Captured 2026-04-13 with a `resets_at` of 2026-04-19 — already past at
  // capture time, and nine days dead by the fixture clock (2026-04-24T13:07Z).
  const deadWeekly = {
    ...weeklyOf(ACCOUNT_B),
    key: SHARED_ROOT_WEEKLY_KEY,
    current_percent: 41.0,
    captured_at: '2026-04-13T09:00:00Z',
    freshness: 'stale' as const,
    forecast: {
      ...weeklyOf(ACCOUNT_B).forecast,
      status: 'stale' as const,
      current_percent: 41.0,
      projected_percent: null,
      resets_at: '2026-04-19T00:00:00Z',
      remaining_seconds: 0,
      confidence: 'medium' as const,
    },
  };
  const liveActive = {
    key: SHARED_ROOT_WEEKLY_KEY,
    account_key: ACCOUNT_A,
    current_percent: 78.2,
    captured_at: '2026-04-24T13:00:00Z',
    resets_at: '2026-04-30T00:00:00Z',
    freshness: 'fresh' as const,
    stale_after_seconds: 3600,
  };
  const others = (data.quota.histories ?? []).filter(
    (row) => row.window_minutes !== 10080,
  );
  // The parent's active list: every non-weekly window it already had, plus the
  // shared weekly key exactly ONCE. A's row contributed it; B's is absent.
  const active = [
    ...data.quota.summary.active.filter(
      (row) => !(data.quota.histories ?? []).some(
        (h) => h.key === row.key && h.window_minutes === 10080,
      ),
    ),
    liveActive,
  ];
  const summary = {
    ...data.quota.summary,
    window_count: others.length + 2,
    active_window_count: active.length,
    latest_percent: Math.max(...active.map((row) => row.current_percent)),
    freshness: 'fresh' as const,
    active,
  };
  const scopes = { ...(data.account_scopes ?? {}) };
  const childQuota = (
    histories: CodexSourceData['quota']['histories'],
    ownActive: typeof liveActive | null,
  ) => ({
    summary: {
      window_count: histories.length,
      active_window_count: ownActive == null ? 0 : 1,
      latest_percent: ownActive?.current_percent ?? null,
      freshness: (ownActive == null ? 'unavailable' : 'fresh') as 'unavailable' | 'fresh',
      active: ownActive == null ? [] : [ownActive],
    },
    histories,
    milestones: [],
    blocks: [],
    cycle_index: [],
  });
  scopes[ACCOUNT_A] = {
    ...scopes[ACCOUNT_A],
    quota: childQuota([liveWeekly], liveActive),
  } as CodexAccountScope;
  scopes[ACCOUNT_B] = {
    ...scopes[ACCOUNT_B],
    quota: childQuota([deadWeekly], null),
  } as CodexAccountScope;
  scopes[ACCOUNT_EMPTY] = {
    ...scopes[ACCOUNT_EMPTY],
    quota: childQuota([], null),
  } as CodexAccountScope;
  return {
    ...data,
    quota: { ...data.quota, summary, histories: [...others, liveWeekly, deadWeekly] },
    hero: {
      ...data.hero,
      quota: summary,
      // B has no live cycle, exactly as `hero_cycles_wire` emits it.
      cycles: (data.hero.cycles ?? []).filter((c) => c.accountKey !== ACCOUNT_B),
      // #564: B is a fallback card below, so the headline is A's live cycle plus
      // B's BOUNDED window. Leaving the wide figure here would make this fixture
      // encode the exact overstatement #564 removes, and would break the #416 D6
      // invariant that the decorated headline is the sum of its cards.
      cost_usd: 8.0 + 2.15,
    },
    accounts: (data.accounts ?? []).map((card) => (
      card.accountKey === ACCOUNT_A
        ? { ...card, weeklyPercent: 78.2 }
        : card.accountKey === ACCOUNT_B
          // A real account whose weekly cycle has expired: the server reads it
          // over one native cycle width ending now and publishes those bounds,
          // so the fixture carries the bounded totals AND the window (#564).
          ? {
            ...card,
            weeklyPercent: null,
            resetsAt: null,
            spendUsd: 2.15,
            inputTokens: 60000,
            totalTokens: 76000,
            spendWindow: FALLBACK_SPEND_WINDOW,
          }
          : card
    )),
    account_scopes: scopes,
  } as CodexSourceData;
}

export function makeCodexSourceEntry(
  overrides?: Partial<SourceEntry<CodexSourceData>>,
): SourceEntry<CodexSourceData> {
  return {
    availability: 'ok',
    freshness: 'fresh',
    domain_freshness: {
      hero: 'fresh',
      quota: 'fresh',
      sessions: 'fresh',
    },
    warnings: [],
    data_version: 'codex:v1',
    last_success_at: '2026-04-24T13:07:00Z',
    capabilities: {
      hero: { status: 'supported', semantics: 'native-reset-cycle' },
      daily: { status: 'supported', semantics: 'calendar-day' },
      monthly: { status: 'supported', semantics: 'calendar-month' },
      weekly: { status: 'supported', semantics: 'calendar-week' },
      sessions: { status: 'supported', semantics: 'inclusive-input-tokens' },
      forensics: { status: 'supported', semantics: 'inclusive-input-token-reuse' },
      quota: { status: 'derived', semantics: 'native-windows' },
      budget: { status: 'supported', semantics: 'calendar-period' },
      projects: { status: 'supported', semantics: 'qualified-attribution' },
      alerts: { status: 'supported', semantics: 'provider-native' },
    },
    data: makeCodexSourceData(),
    ...overrides,
  } satisfies SourceEntry<CodexSourceData>;
}

// ---- Claude -----------------------------------------------------------

export function makeClaudeSourceData(): ClaudeSourceData {
  return {
    hero: {
      cost_usd: 8.4,
      total_tokens: 9950400,
      header: null,
      // #556 S1 — the real wire always carries this when a week resolves, and
      // the Claude leg's period is built from its `week_start_at` /
      // `reset_at_utc` pair. Leaving it null made every All fixture model a
      // provider whose cycle could not be named, which is a real state but not
      // the ordinary one. The counters match `hero.cost_usd` / `total_tokens`
      // because production accumulates both in the same pass.
      current_week: {
        used_pct: 17.4,
        five_hour_pct: null,
        five_hour_resets_in_sec: null,
        spent_usd: 8.4,
        total_tokens: 9950400,
        dollar_per_pct: 0.48,
        week_start_at: '2026-04-21T00:00:00Z',
        reset_at_utc: '2026-04-28T00:00:00Z',
        reset_in_sec: 298_800,
        last_snapshot_age_sec: 420,
        milestones: [],
        freshness: {
          label: 'fresh',
          captured_at: '2026-04-24T13:00:00Z',
          age_seconds: 420,
        },
        five_hour_block: null,
      },
      forecast: null,
      trend: null,
    },
    periods: {
      daily: { rows: [], quantile_thresholds: [], peak: null },
      monthly: { rows: [] },
      weekly: { rows: [] },
      // #556 S2 §6.3a — the All Daily outcome owns its complete canonical row
      // shape. Empty here rather than absent: an empty provider is a zero leg,
      // and a zero leg still has a shape. A MISSING sibling is a different
      // state, which the adapter synthesizes `rows_absent` for.
      daily_aggregate: { rows: [] },
    },
    sessions: {
      total: 1,
      sort_key: 'started_desc',
      rows: [
        {
          key: 'session:claude-a',
          source: 'claude',
          started_utc: '2026-04-24T10:00:00Z',
          duration_min: 15,
          model: 'claude-opus-4-8',
          project: 'project-00',
          cost_usd: 1.5,
        },
      ],
    },
    projects: {
      current_week: {
        week_label: 'Apr 21–28',
        week_start_date: '2026-04-21',
        week_start_at: '2026-04-21T00:00:00Z',
        total_cost_usd: 8.0,
        rows: [
          {
            key: 'project:claude-alpha',
            source: 'claude',
            cost_usd: 8.0,
            attributed_pct: 100.0,
            sessions_count: 1,
          },
        ],
      },
      trend: { window_weeks: 4, weeks: [], projects: [] },
      // #556 S2 §3.5.1 — the bounded ranking sibling, folded over the shared
      // absolute range. `drillable` states whether the drill-down route
      // resolves each row (§3.8a).
      aggregate: {
        rows: [
          {
            key: 'project:claude-alpha',
            label: 'project-00',
            source: 'claude',
            cost_usd: 8.0,
            sessions_count: 1,
            drillable: true,
          },
        ],
      },
      rows: [
        {
          key: 'project:claude-alpha',
          source: 'claude',
          cost_usd: 8.0,
          attributed_pct: 100.0,
          sessions_count: 1,
        },
      ],
    },
    quota: {
      current_week: { used_pct: 17.4 },
      blocks: [],
      milestones: [],
      five_hour_milestones: [],
    },
    budget: { forecast: null, settings: {} },
    alerts: { rows: [] },
  } satisfies ClaudeSourceData;
}

// #556 S5 — a CLAUDE configured-budget status, deliberately UNEQUAL to the
// Codex one in every field a provider swap could hide: a different period, a
// different amount, a different spend, a different verdict and a different
// pace. Equal values would let a section that reads the wrong provider pass
// green, which is exactly the discriminator §6.7 asks for.
export function makeClaudeBudgetStatus(): ProviderBudgetStatus {
  return {
    period: 'subscription-week',
    budget_usd: 250.0,
    spent_usd: 212.75,
    remaining_usd: 37.25,
    consumption_pct: 85.1,
    verdict: 'warn',
    low_confidence: false,
    window_start_at: '2026-04-20T17:00:00Z',
    window_end_at: '2026-04-27T17:00:00Z',
    recent_24h_usd: 31.4,
    alert_thresholds: [80, 95],
    pace: {
      daily_usd: 30.39,
      projected_low_usd: 240.0,
      projected_high_usd: 268.0,
      week_avg_projection_usd: 254.0,
    },
  };
}

// Overlay one budget domain onto the Claude source data. The default builder
// keeps `{forecast, settings}` — the `provider_budget_unset` shape — so every
// pre-S5 fixture stays byte-identical and a test opts in explicitly.
export function withClaudeBudget(
  data: ClaudeSourceData,
  budget: Partial<ClaudeBudgetDomain>,
): ClaudeSourceData {
  return { ...data, budget: { ...data.budget, ...budget } };
}

export const CLAUDE_ACCOUNT_MAIN = 'c'.repeat(32);
export const CLAUDE_ACCOUNT_ALT = 'd'.repeat(32);

export function makeDecoratedClaudeSourceData(): ClaudeSourceData {
  const base = makeClaudeSourceData();
  return {
    ...base,
    accounts: [
      accountCard({
        accountKey: CLAUDE_ACCOUNT_MAIN,
        label: 'claude-main',
        plan: 'max',
        active: true,
        weeklyPercent: 64,
        fiveHourPercent: 37,
        resetsAt: '2026-04-30T00:00:00Z',
        spendUsd: 88.2,
        spendWindow: {
          kind: 'subscription-week',
          startAt: '2026-04-21T00:00:00Z',
          endAt: '2026-04-28T00:00:00Z',
        },
      }),
      accountCard({
        accountKey: CLAUDE_ACCOUNT_ALT,
        label: 'claude-alt',
        plan: 'pro',
        weeklyPercent: 22,
        fiveHourPercent: 8,
        resetsAt: '2026-04-30T00:00:00Z',
        spendUsd: 19.4,
        spendWindow: {
          kind: 'subscription-week',
          startAt: '2026-04-21T00:00:00Z',
          endAt: '2026-04-28T00:00:00Z',
        },
      }),
    ],
  } satisfies ClaudeSourceData;
}

// #960 — the per-account current cycles a decorated server publishes beside
// `makeDecoratedClaudeSourceData()`. Every value differs from that roster's and
// from the other child's, so a surface that reads the wrong one shows it.
export function makeClaudeWeek(
  over: Partial<CurrentWeekEnvelope> & { account_key: string; account_label: string },
): ClaudeAccountWeekEnvelope {
  return {
    state: 'available',
    account_label: over.account_label,
    week_label: 'Apr 21–Apr 28',
    current_week: {
      used_pct: 51,
      five_hour_pct: 12,
      five_hour_resets_in_sec: 3600,
      spent_usd: 90.5,
      dollar_per_pct: 1.77,
      reset_at_utc: '2026-04-28T00:00:00Z',
      reset_in_sec: 298_380,
      last_snapshot_age_sec: 60,
      milestones: [],
      freshness: {
        label: 'fresh', captured_at: '2026-04-24T13:06:00Z', age_seconds: 60,
      },
      five_hour_block: null,
      five_hour_milestones: [],
      week_index: [],
      week_start_at: '2026-04-21T00:00:00Z',
      total_tokens: 1000,
      ...over,
    },
  };
}

export function makeClaudeCurrentWeeks(
  overrides?: Record<string, ClaudeAccountWeekEnvelope>,
): Record<string, ClaudeAccountWeekEnvelope> {
  return {
    [CLAUDE_ACCOUNT_MAIN]: makeClaudeWeek({
      account_key: CLAUDE_ACCOUNT_MAIN, account_label: 'claude-main',
    }),
    [CLAUDE_ACCOUNT_ALT]: makeClaudeWeek({
      account_key: CLAUDE_ACCOUNT_ALT,
      account_label: 'claude-alt',
      used_pct: 23,
      five_hour_pct: 9,
      spent_usd: 21.25,
      dollar_per_pct: 0.92,
      reset_at_utc: '2026-04-29T00:00:00Z',
      reset_in_sec: 384_780,
      week_start_at: '2026-04-22T00:00:00Z',
      freshness: {
        label: 'stale', captured_at: '2026-04-24T11:07:00Z', age_seconds: 7200,
      },
    }),
    ...overrides,
  };
}

export function makeClaudeSourceEntry(
  overrides?: Partial<SourceEntry<ClaudeSourceData>>,
): SourceEntry<ClaudeSourceData> {
  return {
    availability: 'ok',
    freshness: 'fresh',
    domain_freshness: {
      hero: 'fresh',
      quota: 'fresh',
      sessions: 'fresh',
    },
    warnings: [],
    data_version: 'claude:v1',
    last_success_at: '2026-04-24T13:07:00Z',
    capabilities: {
      hero: { status: 'supported', semantics: 'subscription-week' },
      daily: { status: 'supported', semantics: 'calendar-day' },
      monthly: { status: 'supported', semantics: 'calendar-month' },
      weekly: { status: 'supported', semantics: 'subscription-week' },
      sessions: { status: 'supported', semantics: 'legacy-session-rollup' },
      forensics: { status: 'supported', semantics: 'legacy-projection' },
      quota: { status: 'supported', semantics: 'subscription-week' },
      budget: { status: 'supported', semantics: 'subscription-week' },
      projects: { status: 'supported', semantics: 'legacy-projection' },
      alerts: { status: 'supported', semantics: 'provider-native' },
    },
    data: makeClaudeSourceData(),
    ...overrides,
  } satisfies SourceEntry<ClaudeSourceData>;
}

// ---- Antigravity (#1146) ----------------------------------------------
//
// The states the server publishes at schema 15, in the shapes of its own
// goldens (`sourceWireShape.test.ts` compares the keys). An unknown figure is
// null, never 0.

const AG_ZERO: AntigravityFigures = {
  calls: 0, input_tokens: null, output_tokens: null, cache_creation_tokens: null,
  cache_read_tokens: null, thinking_tokens: null, visible_output_tokens: null,
  total_tokens: 0, cost_usd: null, priced_calls: 0, unpriced_calls: 0, unverified_calls: 0,
};

// One Gemini call with a price, and one Claude call that has none.
const AG_PRICED: AntigravityFigures = {
  calls: 3, input_tokens: 3600, output_tokens: 900, cache_creation_tokens: null,
  cache_read_tokens: 1200, thinking_tokens: 240, visible_output_tokens: 660,
  total_tokens: 5700, cost_usd: 2.5, priced_calls: 3, unpriced_calls: 0, unverified_calls: 0,
};
const AG_UNPRICED: AntigravityFigures = {
  calls: 1, input_tokens: 1200, output_tokens: 300, cache_creation_tokens: null,
  cache_read_tokens: 400, thinking_tokens: 80, visible_output_tokens: 220,
  total_tokens: null, cost_usd: null, priced_calls: 0, unpriced_calls: 1, unverified_calls: 1,
};
const AG_MIXED: AntigravityFigures = {
  calls: 4, input_tokens: 4800, output_tokens: 1200, cache_creation_tokens: null,
  cache_read_tokens: 1600, thinking_tokens: 320, visible_output_tokens: 880,
  total_tokens: 5700, cost_usd: 2.5, priced_calls: 3, unpriced_calls: 1, unverified_calls: 1,
};
const AG_GEMINI_MODEL: AntigravityModelRow = {
  ...AG_PRICED, model: 'gemini-4-hydrogen', unpriced_reason: null,
};
const AG_CLAUDE_MODEL: AntigravityModelRow = {
  ...AG_UNPRICED, model: 'claude-sonnet-4-6',
  unpriced_reason: 'third_party_token_relation_unverified',
};

function agCoverage(state: AntigravityWeekCoverage['state']): AntigravityWeekCoverage {
  const partial = state === 'partial';
  return {
    state, complete: true, cost_complete: !partial, total_tokens_complete: !partial,
    lower_bound: true,
    last_sync_utc: state === 'absent' ? null : '2026-04-24T13:00:00Z',
    notes: [],
    reasons: [], warnings: state === 'absent' ? ['antigravity_store_absent'] : [],
    ledger_loss: { before_date: null, lost_calls: 0, state: 'none' },
    lineage_warnings: [], observations: {}, undated_observations: {},
    price_basis: 'api-equivalent-list-price', pricing_snapshot_date: '2026-04-01',
    retained_without_source: 0, unfinished_other_roots: 0, unresolved_calls: 0,
    stores: {
      changed_during_sync: 0, discovered: state === 'absent' ? 0 : 1, not_reached: 0,
      read: 0, skipped_unchanged: 0, unreadable: {}, unstable: 0, unsupported: {},
    },
  };
}

export function makeAntigravityWindow(
  bucket: 'gemini-5h' | 'gemini-weekly' | '3p-5h' | '3p-weekly',
  over: Partial<AntigravityQuotaWindow> = {},
): AntigravityQuotaWindow {
  const gemini = bucket.startsWith('gemini');
  const weekly = bucket.endsWith('weekly');
  const percent = { 'gemini-5h': 27.5, 'gemini-weekly': 34, '3p-5h': 8, '3p-weekly': 12 }[bucket];
  const resets = weekly ? '2026-04-27T16:00:00Z' : '2026-04-24T16:30:00Z';
  return {
    key: `quota:${bucket}`, bucket_id: bucket, pool_id: gemini ? 'gemini' : 'third-party',
    profile_key: 'profile-a', window_minutes: weekly ? 10080 : 300,
    label: `${gemini ? 'Gemini' : 'Third-party'} ${weekly ? 'weekly' : '5h'}`,
    state: 'usable', reason: null, current: true, used_percent: percent, resets_at: resets,
    freshness: { state: 'fresh', captured_at: '2026-04-24T12:55:00Z', stale_after_seconds: 1800 },
    reading: { captured_at: '2026-04-24T12:55:00Z', resets_at: resets, used_percent: percent },
    ...over,
  };
}

const AG_SUPPORTED = {
  hero: 'calendar-week', daily: 'calendar-day', weekly: 'quota-week',
  monthly: 'calendar-month', sessions: 'conversations', projects: 'git-root',
  forensics: 'cache-read-share', budget: 'calendar-period', alerts: 'budget-and-quota',
  diagnosis: 'calendar-week',
};

/** One quota week. By default the open Gemini one, which every call priced. */
export function makeAntigravityWeek(over: Partial<AntigravityWeekRow> = {}): AntigravityWeekRow {
  return {
    ...AG_PRICED, models: [AG_GEMINI_MODEL], key: 'week:gemini-0', limit_key: 'limit:gemini',
    label: '2026-04-20', start_at: '2026-04-20T16:00:00Z', end_at: '2026-04-27T16:00:00Z',
    resets_at: '2026-04-27T16:00:00Z', week_source: 'reset', used_percent: 34,
    dollars_per_percent: 0.0735, dollars_per_percent_withheld_reason: null,
    figures_withheld_reason: null, is_current: true, ...over,
  };
}

/** The third-party week of the same time. Its calls have no price. */
export function makeThirdPartyWeek(over: Partial<AntigravityWeekRow> = {}): AntigravityWeekRow {
  return makeAntigravityWeek({
    ...AG_UNPRICED, models: [AG_CLAUDE_MODEL], key: 'week:3p-0', limit_key: 'limit:3p',
    used_percent: 12, dollars_per_percent: null,
    dollars_per_percent_withheld_reason: 'third_party_pricing_unverified', ...over,
  });
}

/** `count` adjoining weeks of one limit, newest first, the open one leading. */
export function quotaWeeks(
  count: number, make: (over: Partial<AntigravityWeekRow>) => AntigravityWeekRow,
): AntigravityWeekRow[] {
  const at = (weeksAgo: number) =>
    new Date(Date.parse('2026-04-20T16:00:00Z') - weeksAgo * 7 * 86_400_000).toISOString();
  return Array.from({ length: count }, (_, index) => {
    const start = at(index);
    return make({
      key: `${make({}).limit_key}:${index}`, label: start.slice(0, 10), start_at: start,
      end_at: at(index - 1), resets_at: at(index - 1), is_current: index === 0,
    });
  });
}

/** What withholds a week's figures: another row counts the usage, or none. */
export function withheldWeek(reason: string): Partial<AntigravityWeekRow> {
  return {
    ...Object.fromEntries(Object.keys(AG_PRICED).map((name) => [name, null])),
    models: null, dollars_per_percent: null, figures_withheld_reason: reason,
  };
}

/** `data.weekly` over the given rows, a limit without any having no history. */
export function makeAntigravityWeekly(
  rows: AntigravityWeekRow[],
  over: Partial<AntigravityWeekly> = {},
  limits: Partial<Record<AntigravityWeeklyPool, Partial<AntigravityWeekLimit>>> = {},
): AntigravityWeekly {
  const limit = (pool: AntigravityWeeklyPool, key: string, label: string): AntigravityWeekLimit => ({
    key, label, pool_id: pool, profile_label: null, account_label: null,
    state: rows.some((row) => row.limit_key === key) ? 'ok' : 'no_history', message: null,
    withheld: [], outside: null, population_start_at: '2026-01-30T13:00:00Z', ...limits[pool],
  });
  return {
    rows,
    limits: [
      limit('gemini-weekly', 'limit:gemini', 'Gemini weekly'),
      limit('3p-weekly', 'limit:3p', 'Third-party weekly'),
    ],
    unassigned: [],
    totals: { cost_usd: 2.5, total_tokens: 5700, calls: 3 },
    coverage: agCoverage(rows.length === 0 ? 'absent' : 'partial'),
    ...over,
  };
}

function agData(kind: 'empty' | 'priced' | 'mixed'): AntigravitySourceData {
  const none = kind === 'empty';
  const figures = none ? AG_ZERO : kind === 'priced' ? AG_PRICED : AG_MIXED;
  const models = none ? [] : kind === 'priced' ? [AG_GEMINI_MODEL] : [AG_GEMINI_MODEL, AG_CLAUDE_MODEL];
  const period = (label: string) => ({
    rows: none ? [] : [{ ...figures, models, label }], totals: { ...figures, models },
  });
  const windows = (['gemini-5h', 'gemini-weekly', '3p-5h', '3p-weekly'] as const)
    .map((bucket) => makeAntigravityWindow(bucket));
  return {
    hero: {
      ...figures, models, coverage: agCoverage(none ? 'absent' : kind === 'mixed' ? 'partial' : 'ok'),
      period: {
        kind: 'calendar_week', label: 'Antigravity calendar week',
        start_at: '2026-04-20T00:00:00Z', end_at: '2026-04-27T00:00:00Z',
      },
    },
    periods: { daily: period('2026-04-24'), weekly: period('2026-04-20'), monthly: period('2026-04') },
    weekly: makeAntigravityWeekly(none ? [] : kind === 'priced'
      ? [makeAntigravityWeek()] : [makeAntigravityWeek(), makeThirdPartyWeek()]),
    sessions: {
      total_sessions: none ? 0 : 1, totals: { ...figures, models },
      rows: none ? [] : [{
        ...figures, models, key: 'session:ag-1', source: 'antigravity',
        project_key: 'project:ag-alpha', project: 'alpha',
        started_at: '2026-04-24T11:00:00Z', last_activity: '2026-04-24T12:00:00Z', duration_min: 60,
      }],
    },
    projects: {
      totals: { ...figures, models },
      rows: none ? [] : [{
        ...figures, models, key: 'project:ag-alpha', source: 'antigravity', label: 'alpha',
        session_count: 1, first_seen: '2026-04-24T11:00:00Z', last_seen: '2026-04-24T12:00:00Z',
      }],
    },
    cache_report: {
      rows: [],
      totals: {
        ...figures,
        measures: {
          verified_calls: figures.priced_calls, input_tokens: none ? 0 : 3600,
          cache_read_tokens: none ? 0 : 1200, cache_creation_tokens: null,
          cache_read_percent: none ? null : 25, cache_read_savings_usd: none ? null : 0.2,
          cache_read_savings_priced_calls: figures.priced_calls, cache_read_savings_unpriced_calls: 0,
        },
      },
      not_applicable: ['cacheWritePremiumUsd', 'netCacheUsd'],
    },
    coverage: agCoverage(none ? 'absent' : kind === 'mixed' ? 'partial' : 'ok'),
    quota: {
      installation_state: none ? 'integration_not_installed' : 'current',
      last_reading_at: none ? null : '2026-04-24T12:55:00Z',
      message: none ? 'Run cctally setup --antigravity to record its quota.' : null,
      sets: none ? [] : [{ key: 'quota_set:a', label: null, profile_key: 'profile-a', windows }],
      forecasts: [], blocks: { rows: [], total: 0, withheld: [] }, milestones: [], milestone_index: [],
    },
    budget: { status: null, not_configured: true, status_unavailable: false },
    alerts: { rows: [], projected_thresholds: [], actual_thresholds: [] },
  };
}

/** `agData('mixed')` plus everything a recorded quota and budget publish. */
export function makeRecordedAntigravityData(
  over: Partial<AntigravitySourceData> = {},
): AntigravitySourceData {
  const data = agData('mixed');
  const identity = (bucket: 'gemini-5h' | 'gemini-weekly' | '3p-5h' | '3p-weekly') => {
    const { profile_key, pool_id, bucket_id, window_minutes, label } = makeAntigravityWindow(bucket);
    return { profile_key, pool_id, bucket_id, window_minutes, label };
  };
  return {
    ...data,
    cache_report: {
      ...data.cache_report!,
      rows: [{ ...AG_MIXED, date: '2026-04-24', measures: data.cache_report!.totals.measures }],
    },
    quota: {
      ...data.quota,
      forecasts: (['gemini-weekly', '3p-weekly'] as const).map((bucket) => ({
        ...identity(bucket), key: `quota:${bucket}`, status: 'ok' as const, reason: null,
        current_percent: bucket === 'gemini-weekly' ? 34 : 12,
        projected_percent: bucket === 'gemini-weekly' ? 61 : 23,
        rate_percent_per_hour: 0.3, resets_at: '2026-04-27T16:00:00Z', remaining_seconds: 270_000,
        sample_count: 9, sample_span_seconds: 90_000, confidence: 'medium' as const,
      })),
      blocks: {
        rows: [{
          ...identity('gemini-5h'), key: 'block:ag-1', source: 'antigravity',
          current_percent: 27.5, first_percent: 3,
          nominal_start_at: '2026-04-24T11:30:00Z', first_observed_at: '2026-04-24T11:35:00Z',
          last_observed_at: '2026-04-24T12:55:00Z', reset_at: '2026-04-24T16:30:00Z',
          ends_at: '2026-04-24T16:30:00Z',
        }],
        total: 1, withheld: [],
      },
      milestones: [{
        ...identity('gemini-weekly'), key: 'milestones:ag-1',
        cycle: {
          reset_at: '2026-04-27T16:00:00Z', nominal_start_at: '2026-04-20T16:00:00Z',
          ends_at: '2026-04-27T16:00:00Z',
        },
        milestones: [{ percent: 30, captured_at: '2026-04-23T09:00:00Z', used_percent: 30.4 }],
      }],
      milestone_index: [{
        ...identity('gemini-weekly'), key: 'milestones:ag-1', window_key: 'quota:gemini-weekly',
        start_at: '2026-04-20T16:00:00Z', end_at: '2026-04-27T16:00:00Z',
        reset_at: '2026-04-27T16:00:00Z', current: true,
        segment: {
          index: 0, count: 1, opened_by: null, start_at: '2026-04-20T16:00:00Z',
          end_at: '2026-04-27T16:00:00Z', peak_percent: 34,
        },
      }],
    },
    budget: {
      not_configured: false, status_unavailable: false,
      status: {
        amount_usd: 5, period: 'calendar-week', period_start_at: '2026-04-20T00:00:00Z',
        period_end_at: '2026-04-27T00:00:00Z', priced_lower_bound_usd: 2.5, consumption_pct: 50,
        verdict: 'ok', coverage: { state: 'partial', reason: null }, as_of: '2026-04-24T13:00:00Z',
        alerts_enabled: true, alert_thresholds: [50, 90], alerts_latched: [50],
        not_applicable: ['trailing_24h', 'pace', 'projection'],
      },
    },
    alerts: {
      rows: [makeAntigravityAlert()], projected_thresholds: [], actual_thresholds: [50, 90],
    },
    ...over,
  };
}

export function makeAntigravityAlert(
  over: Partial<AntigravityBudgetAlertRow> = {},
): AntigravityBudgetAlertRow {
  return {
    key: 'alert:ag-50', id: 'antigravity_budget:2026-04-20:50', source: 'antigravity',
    axis: 'antigravity_budget', period: 'calendar-week', period_start_at: '2026-04-20T00:00:00Z',
    threshold: 50, value: 50, budget_usd: 5, spent_usd: 2.5,
    created_at: '2026-04-24T12:30:00Z', alerted_at: '2026-04-24T12:30:00Z',
    ...over,
  };
}

export function makeAntigravityQuotaAlert(
  over: Partial<AntigravityQuotaAlertRow> = {},
): AntigravityQuotaAlertRow {
  return {
    key: 'alert:ag-quota-90', id: 'qte:antigravity:gemini-weekly:90', source: 'antigravity',
    axis: 'quota', pool_id: 'gemini', bucket_id: 'gemini-weekly', window_minutes: 10080,
    threshold: 90, severity: 'warn', percent: 91.5, resets_at: '2026-04-27T16:00:00Z',
    segment: { opened_by: 'zero', start_at: '2026-04-22T09:00:00Z' },
    created_at: '2026-04-24T12:40:00Z', alerted_at: '2026-04-24T12:40:00Z',
    ...over,
  };
}

export type AntigravityFixtureState = 'neutral' | 'participating' | 'partial' | 'unavailable' | 'unread';

/**
 * One Antigravity entry: `neutral` (no store on this Mac), `participating`
 * (every call priced), `partial` (ordinary use of a Claude model, whose calls
 * have no price), `unavailable` (never read, nothing else recorded) and
 * `unread` (never read, but its quota is known).
 */
export function makeAntigravityEntry(
  state: AntigravityFixtureState = 'participating',
  overrides?: Partial<AntigravitySourceEntry>,
): AntigravitySourceEntry {
  const quotaKnown = state !== 'neutral';
  const missing = state === 'unavailable' || state === 'unread';
  const warnings = state === 'neutral'
    ? [{ code: 'antigravity_store_absent', domain: 'accounting', message: 'No Antigravity history was found on this Mac.' }]
    : state === 'partial'
      ? [
        { code: 'antigravity_priced_subset', domain: 'accounting', message: 'Some Antigravity calls have no price and are not in the cost.' },
        { code: 'antigravity_verified_subset', domain: 'accounting', message: 'Some Antigravity calls have unverified token counts and are not in the token total.' },
      ]
      : missing
        ? [{ code: 'antigravity_not_read', domain: 'accounting', message: 'Antigravity data has not been read yet.' }]
        : [];
  const data = agData(state === 'neutral' ? 'empty' : state === 'partial' ? 'mixed' : 'priced');
  return {
    availability: state === 'neutral' ? 'empty'
      : state === 'partial' || state === 'unread' ? 'partial'
        : state === 'unavailable' ? 'unavailable' : 'ok',
    freshness: missing ? 'stale' : 'fresh',
    domain_freshness: {
      hero: missing ? 'stale' : 'fresh', quota: 'fresh', sessions: missing ? 'stale' : 'fresh',
    },
    warnings,
    data_version: `antigravity:${state}`,
    last_success_at: missing ? null : '2026-04-24T13:00:00Z',
    metadata_health: null,
    capabilities: state === 'unavailable' ? {} : {
      ...Object.fromEntries(Object.entries(AG_SUPPORTED).map(
        ([name, semantics]) => [name, { status: 'supported' as const, semantics }])),
      trend: { status: 'unavailable', semantics: 'spend-not-attributed-to-quota' },
      conversations: { status: 'deferred', semantics: 'not-supported-yet' },
      ...Object.fromEntries([
        ['quota', 'quota-pools'], ['blocks', 'quota-pool-cycles'], ['forecast', 'quota-pool-windows'],
      ].map(([name, semantics]) => [name, quotaKnown
        ? { status: 'derived' as const, semantics }
        : { status: 'unavailable' as const, semantics: 'integration_not_installed' }])),
    },
    data: state === 'unavailable' ? null : state === 'unread'
      ? {
        ...data, hero: null, periods: null, weekly: null, sessions: null, projects: null,
        cache_report: null, coverage: null,
      }
      : data,
    sync: { finished_id: 0, status: null, warnings: [] },
    ...overrides,
  };
}

/**
 * The All entry once Antigravity takes part: everything is under `composed`,
 * and the older keys hold what a tab loaded before schema 15 must show.
 */
export function makeParticipatingAllEntry(
  antigravity: AntigravitySourceEntry = makeAntigravityEntry(),
  overrides?: Partial<AllComposition>,
): SourceEntry<AllSourceData> {
  const base = makeAllSourceEntry();
  const data = base.data!;
  const { aggregates, ...rest } = data;
  const hero = antigravity.data?.hero;
  const exact = antigravity.availability === 'ok';
  const pair = data.combined!;
  const composed: AllComposition = {
    combined: {
      cost_usd: pair.cost_usd + (hero?.cost_usd ?? 0),
      total_tokens: exact ? pair.total_tokens! + (hero?.total_tokens ?? 0) : null,
      legs: {
        ...pair.legs,
        antigravity: hero?.cost_usd != null
          ? {
            state: 'current', scope: 'calendar_week', cost_usd: hero.cost_usd,
            total_tokens: hero.total_tokens, period: hero.period,
          }
          : { state: 'not_read', scope: 'calendar_week', cost_usd: null, total_tokens: null },
      },
      qualifications: [{
        code: 'antigravity_local_lower_bound', provider: 'antigravity',
        message: 'Antigravity counts only local history, so its share is a lower bound.',
      }],
    },
    aggregates: aggregates!,
    alerts: { rows: [...data.alerts.rows, ...(antigravity.data?.alerts.rows ?? [])] },
    ...overrides,
  };
  return {
    ...base,
    availability: exact ? 'ok' : 'partial',
    warnings: antigravity.warnings,
    data: {
      ...rest,
      combined: null,
      combined_unavailable: {
        code: 'client_reload_required', causes: [],
        message: 'Reload this page to see the combined total with Antigravity.',
      },
      composed,
    },
  };
}

/** A whole schema 15 slice with Antigravity in the given state. */
export function makeAntigravityEnvelope(
  state: AntigravityFixtureState = 'participating',
  entry?: Partial<AntigravitySourceEntry>,
): SourceEnvelopeSlice {
  const antigravity = makeAntigravityEntry(state, entry);
  return makeSourceEnvelope({
    sources: makeSourcesMap({
      antigravity,
      ...(state === 'participating' || state === 'partial' || state === 'unread'
        ? { all: makeParticipatingAllEntry(antigravity) } : {}),
    }),
  });
}

// ---- All --------------------------------------------------------------

// Compose an `all` entry from a Claude + Codex entry (mirrors the Python
// compose_all_state): combined = provider hero cost/total-token sums.
// #583 S3 §4 — the `providers` block publishes NULL for both members since
// source schema 10. The provider data is carried once, on the physical
// `sources.claude` / `sources.codex` entries, and every All consumer resolves
// it through `presentationProviders`' fallback.
export function makeAllSourceEntry(
  claude: SourceEntry<ClaudeSourceData> = makeClaudeSourceEntry(),
  codex: SourceEntry<CodexSourceData> = makeCodexSourceEntry(),
  overrides?: Partial<SourceEntry<AllSourceData>>,
): SourceEntry<AllSourceData> {
  const codexHero = codex.data?.hero;
  const claudeLeg = claude.data == null ? null : combinedLeg(
    claude.data.hero.cost_usd,
    claude.data.hero.total_tokens,
    claudePeriod(claude.data.hero.current_week),
  );
  const codexLeg = codexHero == null ? null : combinedLeg(
    codexHero.cost_usd, codexHero.total_tokens, codexPeriod(codexHero.cycle),
  );
  // Fixture-only server emulation: production clients never infer accounting
  // scope from public cards. Here the factory has to synthesize the private
  // certificate that the Python composer validates before publishing a
  // decorated leg, so decorated UI fixtures exercise the v11 wire shape.
  const decoratedLeg = (
    provider: 'claude' | 'codex',
    data: ClaudeSourceData | CodexSourceData | null,
  ): {
    decorated: boolean;
    leg: AllCombinedLeg | null;
    unavailable: CombinedUnavailable | null;
  } => {
    const accounts = data?.accounts ?? [];
    if (accounts.filter((card) => !card.unattributed).length <= 1) {
      return { decorated: false, leg: null, unavailable: null };
    }
    let failure: 'account_cost_unresolved' | 'account_cycle_unresolved' | null = null;
    const contributions = accounts.map((card) => {
      if (typeof card.spendUsd !== 'number' || !Number.isFinite(card.spendUsd)
          || card.spendUsd < 0) {
        failure = 'account_cost_unresolved';
        return null;
      }
      const cycle = provider === 'codex'
        ? (data as CodexSourceData).hero.cycles?.find(
            (candidate) => candidate.accountKey === card.accountKey,
          )
        : undefined;
      const period: AllCombinedPeriod | null = cycle != null
        ? {
            kind: 'native_7_day_cycle',
            start_at: cycle.start_at,
            end_at: cycle.resets_at,
          }
        : card.spendWindow != null
          ? {
              kind: card.spendWindow.kind === 'subscription-week'
                ? 'subscription_week'
                : 'trailing_7_day_cycle',
              start_at: card.spendWindow.startAt,
              end_at: card.spendWindow.endAt,
            }
          : null;
      const allowed = provider === 'claude'
        ? period?.kind === 'subscription_week'
        : period?.kind === 'native_7_day_cycle' || period?.kind === 'trailing_7_day_cycle';
      const start = Date.parse(period?.start_at ?? '');
      const end = Date.parse(period?.end_at ?? '');
      if (!allowed || !Number.isFinite(start) || !Number.isFinite(end) || start >= end) {
        if (failure == null) failure = 'account_cycle_unresolved';
        return null;
      }
      return {
        account_key: card.accountKey,
        cost_usd: card.spendUsd,
        period: period!,
      };
    });
    if (failure != null || contributions.some((row) => row == null)) {
      const code = (failure as
        | 'account_cost_unresolved'
        | 'account_cycle_unresolved'
        | null) ?? 'account_cycle_unresolved';
      const label = provider === 'claude' ? 'Claude' : 'Codex';
      return {
        decorated: true,
        leg: null,
        unavailable: {
          code,
          message: code === 'account_cost_unresolved'
            ? `${label} account spend could not be certified.`
            : `${label} account cycle bounds could not be certified.`,
          causes: [{ provider, code }],
        },
      };
    }
    return {
      decorated: true,
      unavailable: null,
      leg: {
        state: 'current',
        scope: 'account_cycles',
        cost_usd: contributions.reduce((sum, row) => sum + row!.cost_usd, 0),
        total_tokens: null,
        accounts: contributions as NonNullable<typeof contributions[number]>[],
      },
    };
  };
  const decoratedClaude = decoratedLeg('claude', claude.data);
  const decoratedCodex = decoratedLeg('codex', codex.data);
  const resolvedClaudeLeg = decoratedClaude.decorated ? decoratedClaude.leg : claudeLeg;
  const resolvedCodexLeg = decoratedCodex.decorated ? decoratedCodex.leg : codexLeg;
  const decoratedUnavailable = decoratedClaude.unavailable ?? decoratedCodex.unavailable;
  const combined: AllCombined | null = resolvedClaudeLeg && resolvedCodexLeg
    ? {
        cost_usd: resolvedClaudeLeg.cost_usd! + resolvedCodexLeg.cost_usd!,
        total_tokens: resolvedClaudeLeg.total_tokens != null
          && resolvedCodexLeg.total_tokens != null
          ? resolvedClaudeLeg.total_tokens + resolvedCodexLeg.total_tokens
          : null,
        legs: { claude: resolvedClaudeLeg, codex: resolvedCodexLeg },
      }
    : null;
  // #556 S1 §3.5 — `combined_unavailable` is emitted IF AND ONLY IF the figure
  // is withheld, so the factory must not carry it beside a published number.
  const unavailable: CombinedUnavailable | null = decoratedUnavailable ?? (combined != null
    ? null
    : {
          code: 'claude_cycle_unresolved',
          message: "Claude's current subscription week could not be resolved.",
          causes: [{ provider: 'claude', code: 'claude_cycle_unresolved' }],
      });
  // The `all` alert union mirrors the Python `_combined_alert_rows`: each
  // provider's OWN rows (filtered to `source === provider`) concatenated in
  // declared source order, then sorted by the canonical FIRING instant,
  // newest first, with equal instants keeping Claude before Codex and each
  // provider's native order — which is what a stable sort gives.
  //
  // #556 S3 §5.1: this used to sort on `created_at`, and its comment said rows
  // without one — "e.g. the Claude legacy-field rows" — sink last. That is the
  // server defect E1, encoded here as the contract, so every client test built
  // on this factory inherited a union in which every Claude row sits below
  // every Codex row and no client test could have caught it.
  const claudeAlertRows = (claude.data?.alerts.rows ?? []).filter(
    (r) => (r as { source?: string }).source === 'claude',
  );
  const codexAlertRows = (codex.data?.alerts.rows ?? []).filter(
    (r) => (r as { source?: string }).source === 'codex',
  );
  const firedAt = (row: unknown): number => {
    const fields = row as { alerted_at?: string; created_at?: string };
    const raw = fields.alerted_at ?? fields.created_at;
    const parsed = raw == null ? NaN : Date.parse(raw);
    return Number.isNaN(parsed) ? -Infinity : parsed;
  };
  const unionAlertRows: unknown[] = [...claudeAlertRows, ...codexAlertRows]
    .map((row, index) => ({ row, index }))
    .sort((a, b) => firedAt(b.row) - firedAt(a.row) || a.index - b.index)
    .map((item) => item.row);
  return {
    availability: 'ok',
    freshness: 'fresh',
    domain_freshness: {
      hero: 'fresh',
      quota: 'fresh',
      sessions: 'fresh',
    },
    warnings: [],
    data_version: 'all:v1',
    last_success_at: '2026-04-24T13:07:00Z',
    capabilities: {
      hero: { status: 'derived', semantics: 'compatible-provider-totals' },
      quota: { status: 'not_applicable', semantics: 'provider-native' },
      budget: { status: 'not_applicable', semantics: 'provider-native' },
      alerts: { status: 'derived', semantics: 'provider-native-union' },
    },
    data: {
      combined,
      ...(unavailable == null ? {} : { combined_unavailable: unavailable }),
      alerts: { rows: unionAlertRows },
      providers: { claude: null, codex: null },
      // #556 S2 §3.5.1 — the ONE public copy of the shared range and of both
      // aggregate outcomes. Two range rules coexist deliberately: `combined`
      // above sums provider-native CYCLES, this ranges over one shared
      // ABSOLUTE interval. A builder that emitted only the first would let an
      // All-mode test pass against a payload no v6 server produces.
      aggregates: {
        range: {
          kind: 'absolute_range',
          label: 'Shared range',
          start_at: '2026-03-26T00:00:00Z',
          end_at: '2026-04-24T13:07:00Z',
        },
        projects: { state: 'available' },
        daily: { state: 'available' },
      },
    },
    ...overrides,
  } satisfies SourceEntry<AllSourceData>;
}

// #556 S1 §3.5 — the leg builders, mirroring `_combined_leg`. A leg with no
// usable counters cannot contribute, which is what withholds the figure; a leg
// whose counters validate but whose bounds do not resolve is still `current`
// and still counts, with `period` simply omitted.
function combinedLeg(
  costUsd: number | null | undefined,
  totalTokens: number | null | undefined,
  period: AllCombinedPeriod | undefined,
): AllCombinedLeg | null {
  if (costUsd == null || totalTokens == null) return null;
  return {
    state: 'current',
    cost_usd: costUsd,
    total_tokens: totalTokens,
    ...(period == null ? {} : { period }),
  };
}

function claudePeriod(
  currentWeek: CurrentWeekEnvelope | null | undefined,
): AllCombinedPeriod | undefined {
  const startAt = currentWeek?.week_start_at;
  const endAt = currentWeek?.reset_at_utc;
  if (startAt == null || endAt == null) return undefined;
  return {
    kind: 'subscription_week',
    label: 'Claude subscription week',
    start_at: startAt,
    end_at: endAt,
  };
}

function codexPeriod(
  cycle: CodexCycle | null | undefined,
): AllCombinedPeriod | undefined {
  if (cycle?.start_at == null || cycle.resets_at == null) return undefined;
  return {
    kind: 'native_7_day_cycle',
    label: 'Codex native 7-day cycle',
    start_at: cycle.start_at,
    end_at: cycle.resets_at,
  };
}

// An `empty` leg: no accounting at all in the provider's current cycle. Numeric
// zeros with no period, so nothing presents `$0` as observed spend inside a
// named cycle. A RESOLVED zero is data and stays a `current` leg.
export function makeEmptyCombinedLeg(): AllCombinedLeg {
  return { state: 'empty', cost_usd: 0, total_tokens: 0 };
}

// Build a `combined` object directly, for the states the two provider entries
// cannot express (an empty leg, a qualification, a leg with no period).
export function makeAllCombined(
  overrides: Partial<AllCombined> & {
    legs?: { claude: AllCombinedLeg; codex: AllCombinedLeg };
  } = {},
): AllCombined {
  const legs = overrides.legs ?? {
    claude: combinedLeg(8.4, 9_950_400, {
      kind: 'subscription_week',
      label: 'Claude subscription week',
      start_at: '2026-04-21T00:00:00Z',
      end_at: '2026-04-28T00:00:00Z',
    })!,
    codex: combinedLeg(12.3, 480_000, {
      kind: 'native_7_day_cycle',
      label: 'Codex native 7-day cycle',
      start_at: '2026-04-23T00:00:00Z',
      end_at: '2026-04-30T00:00:00Z',
    })!,
  };
  const totalTokens = (
    legs.claude.total_tokens == null || legs.codex.total_tokens == null
      ? null
      : legs.claude.total_tokens + legs.codex.total_tokens
  );
  return {
    cost_usd: legs.claude.cost_usd! + legs.codex.cost_usd!,
    total_tokens: totalTokens,
    legs,
    ...overrides,
  };
}

// ---- Hydrating (§5.2 bootstrap detection) -----------------------------

// The honest no-ingest state: capabilities `{}`, `data: null`, `warnings: []`,
// `last_success_at: null`. The seam's `isHydratingEntry` keys off exactly this
// shape (NOT on `availability`, which the server publishes as `partial`).
export function makeHydratingEntry(): SourceEntry<never> {
  return {
    availability: 'partial',
    freshness: 'stale',
    domain_freshness: {
      hero: 'stale',
      quota: 'stale',
      sessions: 'stale',
    },
    warnings: [],
    data_version: 'hydrating',
    last_success_at: null,
    capabilities: {},
    data: null,
  } satisfies SourceEntry<never>;
}

// ---- Sources map + envelope slice -------------------------------------

// The FLAT per-source map that lands at `env.sources` on the wire.
export function makeSourcesMap(overrides?: Partial<SourcesMap>): SourcesMap {
  const claude = makeClaudeSourceEntry();
  const codex = makeCodexSourceEntry();
  return {
    claude,
    codex,
    antigravity: makeAntigravityEntry('neutral'),
    all: makeAllSourceEntry(claude, codex),
    ...overrides,
  } satisfies SourcesMap;
}

// The four source fields SPREAD at the envelope top level — the shape the server
// actually emits. Compose an `Envelope` as `{ ...base, ...makeSourceEnvelope() }`
// (or feed it directly to `updateSnapshot` when only the source fields matter).
export function makeSourceEnvelope(
  overrides?: Partial<SourceEnvelopeSlice>,
): SourceEnvelopeSlice {
  return {
    // #556 S2 §3.9 — tracks the server's current `SOURCE_SCHEMA_VERSION`. No
    // production client branches on it; the number is a signal, not a gate.
    source_schema_version: 15,
    default_source: 'claude',
    source_order: ['claude', 'codex', 'antigravity', 'all'],
    sources: makeSourcesMap(),
    ...overrides,
  };
}

// #1179 — everything a reader can see or hear in a rendered surface: its text,
// its accessible names and its titles. A failed read must state a zero or an
// absence in none of them.
export function readerText(root: Element): string {
  const spoken = Array.from(root.querySelectorAll('[aria-label], [title]')).flatMap(
    (el) => [el.getAttribute('aria-label') ?? '', el.getAttribute('title') ?? ''],
  );
  return [root.textContent ?? '', ...spoken].join('\n');
}

export const FALSE_EMPTY = /\(0 |\b0c\b|\b0 (?:blocks|cycles|crossed|months|\/ 0)|\$0\.00|no data|nothing to open yet|(?:No|✓ No) [^.]*\byet\b|You're at/i;
