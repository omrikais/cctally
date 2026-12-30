// #294 S5 Task 7 — source-aware alert identity + presentation adapters (§6.7).
import { describe, expect, it } from 'vitest';
import {
  alertAccount,
  alertDisplay,
  collectToastAlertRows,
  filterAlertRowsForFocus,
  seedFormsForRow,
  selectAlertRowsForView,
  selectSourceAlertRows,
  toastAlertId,
} from './alertIdentity';
import { resolveSourceView } from '../store/sourceView';
import {
  makeAntigravityAlert,
  makeAntigravityEnvelope,
  makeClaudeSourceData,
  makeClaudeSourceEntry,
  makeCodexSourceEntry,
  makeAllSourceEntry,
  makeRecordedAntigravityData,
  makeSourceEnvelope,
  type SourceEnvelopeSlice,
} from '../test-utils/sourceEnvelope';
import type {
  Envelope,
  MeterRateChangeEntry,
  SourceAlertRow,
} from '../types/envelope';

const claudeRow: SourceAlertRow = {
  source: 'claude',
  key: 'alert:claude:0:weekly:90',
  id: 'weekly:2026-04-13:90:0',
  axis: 'weekly',
  threshold: 90,
  crossed_at: '2026-04-16T12:00:00Z',
  alerted_at: '2026-04-16T12:00:00Z',
  context: { week_start_date: '2026-04-13' },
};

const codexBudgetRow: SourceAlertRow = {
  source: 'codex',
  key: 'alert:codex:codex_budget:calendar-month:90',
  axis: 'codex_budget',
  period: 'calendar-month',
  threshold: 90,
  value: 90.5,
  created_at: '2026-04-20T00:00:00Z',
};

const codexQuotaRow: SourceAlertRow = {
  source: 'codex',
  key: 'alert:codex:quota:root:limit:0:300:reset:90:t',
  axis: 'quota',
  threshold: 90,
  severity: 'warn',
  created_at: '2026-04-21T00:00:00Z',
};

function bundleWith(slice: Partial<SourceEnvelopeSlice>): Envelope {
  return makeSourceEnvelope(slice) as unknown as Envelope;
}

describe('toastAlertId (§6.7)', () => {
  it('normalizes Claude rows to claude:<id> (never the ordinal-unstable key)', () => {
    expect(toastAlertId(claudeRow)).toBe('claude:weekly:2026-04-13:90:0');
    // NOT the key (which embeds the row ordinal).
    expect(toastAlertId(claudeRow)).not.toContain(claudeRow.key);
  });
  it('normalizes Codex rows to codex:<key> (stable native identity)', () => {
    expect(toastAlertId(codexBudgetRow)).toBe(`codex:${codexBudgetRow.key}`);
    expect(toastAlertId(codexQuotaRow)).toBe(`codex:${codexQuotaRow.key}`);
  });
  it('qualifies otherwise-identical crossings by account when decorated', () => {
    const work = {
      ...claudeRow,
      accountKey: 'a'.repeat(32),
      accountLabel: 'work',
    } as SourceAlertRow;
    const personal = {
      ...claudeRow,
      accountKey: 'b'.repeat(32),
      accountLabel: 'personal',
    } as SourceAlertRow;
    expect(toastAlertId(work)).toBe(`claude:${'a'.repeat(32)}:${claudeRow.id}`);
    expect(toastAlertId(personal)).toBe(`claude:${'b'.repeat(32)}:${claudeRow.id}`);
    expect(toastAlertId(work)).not.toBe(toastAlertId(personal));
  });
});

describe('seedFormsForRow — normalized + legacy bare form for continuity', () => {
  it('Claude seeds claude:<id> AND the bare legacy id', () => {
    expect(seedFormsForRow(claudeRow)).toEqual([
      'claude:weekly:2026-04-13:90:0',
      'weekly:2026-04-13:90:0',
    ]);
  });
  it('Codex seeds codex:<key> AND the bare key', () => {
    expect(seedFormsForRow(codexBudgetRow)).toEqual([
      `codex:${codexBudgetRow.key}`,
      codexBudgetRow.key,
    ]);
  });
  it('decorated rows seed account-qualified plus pre-decoration forms', () => {
    const row = {
      ...claudeRow,
      accountKey: 'a'.repeat(32),
      accountLabel: 'work',
    } as SourceAlertRow;
    expect(seedFormsForRow(row)).toEqual([
      `claude:${'a'.repeat(32)}:${claudeRow.id}`,
      `claude:${claudeRow.id}`,
      claudeRow.id,
    ]);
  });
});

describe('collectToastAlertRows — union of provider projections only', () => {
  it('unions sources.claude + sources.codex data.alerts.rows', () => {
    const claude = makeClaudeSourceEntry({
      data: { ...makeClaudeSourceData(), alerts: { rows: [claudeRow] as unknown as Record<string, unknown>[] } },
    });
    const codex = makeCodexSourceEntry();
    const env = bundleWith({
      sources: { claude, codex, all: makeAllSourceEntry(claude, codex) },
    });
    const rows = collectToastAlertRows(env);
    // Claude weekly + Codex codex_budget (from the codex fixture) — nothing else.
    expect(rows.map(toastAlertId)).toEqual([
      'claude:weekly:2026-04-13:90:0',
      'codex:alert:codex-budget-90',
    ]);
  });
  it('does NOT consume the legacy top-level alerts array (no double count)', () => {
    // A legacy top-level codex_budget row must never be fed to the toast pipeline
    // (that would double-toast alongside the source projection).
    const codex = makeCodexSourceEntry();
    const env = bundleWith({
      sources: { claude: makeClaudeSourceEntry(), codex, all: makeAllSourceEntry() },
    });
    (env as unknown as { alerts: unknown[] }).alerts = [
      { id: 'legacy', axis: 'codex_budget', threshold: 90, context: {} },
    ];
    const rows = collectToastAlertRows(env);
    expect(rows.map((r) => toastAlertId(r))).toEqual(['codex:alert:codex-budget-90']);
  });
  it('returns [] when the envelope has no sources bundle', () => {
    expect(collectToastAlertRows({} as unknown as Envelope)).toEqual([]);
    expect(collectToastAlertRows(null)).toEqual([]);
  });
});

describe('selectSourceAlertRows — active-source projection for the panel', () => {
  it('resolves the active source entry alerts rows', () => {
    const claude = makeClaudeSourceEntry({
      data: { ...makeClaudeSourceData(), alerts: { rows: [claudeRow] as unknown as Record<string, unknown>[] } },
    });
    const codex = makeCodexSourceEntry();
    const all = makeAllSourceEntry(claude, codex);
    const env = bundleWith({ sources: { claude, codex, all } });
    expect(selectSourceAlertRows(resolveSourceView(env, 'claude')).map(toastAlertId)).toEqual([
      'claude:weekly:2026-04-13:90:0',
    ]);
    expect(selectSourceAlertRows(resolveSourceView(env, 'codex')).map(toastAlertId)).toEqual([
      'codex:alert:codex-budget-90',
    ]);
    // All = the server-built union, ordered by the canonical FIRING instant
    // across both providers. #556 S3 §5.2: this used to assert set membership
    // and explicitly decline to check order, which is why no client test could
    // catch E1. The Claude row fired at 12:00Z on the 16th and the Codex row at
    // 00:00Z on the 20th, so Codex is genuinely first.
    const allRows = selectSourceAlertRows(resolveSourceView(env, 'all'));
    expect(allRows.map((r) => r.source)).toEqual(['codex', 'claude']);
  });

  // #1146 — once Antigravity takes part, the rows of the All view move to
  // `composed`. Reading the older key would show an empty list, and an
  // Antigravity row has no chip of its own yet.
  it('reads the composed list, Antigravity rows included', () => {
    const slice = makeAntigravityEnvelope('participating');
    const composed = slice.sources.all.data!.composed!;
    const own = makeAntigravityAlert();
    composed.alerts.rows = [codexBudgetRow, own];
    slice.sources.all.data!.alerts.rows = [];
    const view = resolveSourceView(slice as unknown as Envelope, 'all');
    expect(selectSourceAlertRows(view)).toEqual([codexBudgetRow, own]);
  });
});

describe('alertDisplay — presentation adapter', () => {
  it('Claude row keeps the legacy axis chip + severity + alerted_at', () => {
    const d = alertDisplay(claudeRow);
    expect(d.source).toBe('claude');
    expect(d.sourceLabel).toBe('Claude');
    expect(d.chipClass).toBe('chip--weekly');
    expect(d.chipLabel).toBe('WEEKLY');
    expect(d.severity).toBe('warn'); // threshold 90 → warn
    expect(d.whenIso).toBe('2026-04-16T12:00:00Z');
  });
  it('Codex budget row → BUDGET chip, threshold-derived severity, created_at', () => {
    const d = alertDisplay(codexBudgetRow);
    expect(d.source).toBe('codex');
    expect(d.sourceLabel).toBe('Codex');
    expect(d.chipClass).toBe('chip--codex_budget');
    // #556 S3 §4.2 — from AXIS_CHIP_LABEL, not from a hardcode beside it.
    expect(d.chipLabel).toBe('BUDGET');
    expect(d.severity).toBe('warn');
    expect(d.whenIso).toBe('2026-04-20T00:00:00Z');
  });
  it('Codex quota row → native QUOTA chip label, severity from the row', () => {
    const d = alertDisplay(codexQuotaRow);
    expect(d.chipClass).toBe('chip--quota');
    expect(d.chipLabel).toBe('QUOTA');
    expect(d.severity).toBe('warn');
  });
});

// #556 S3 §2.8 — one accessor, so the instant a row is ORDERED by and the
// instant it PRINTS are the same value by construction rather than by two
// independent choices that happened to agree.
describe('alertDisplay — the firing instant is one accessor for both providers', () => {
  // The two values differ here ON PURPOSE. In a v7 payload they are equal, so
  // a test built from a real row cannot tell which field the accessor read —
  // it would pass whether or not the accessor changed at all.
  it('prefers alerted_at on a v7 Codex row', () => {
    const row: SourceAlertRow = {
      ...codexBudgetRow,
      alerted_at: '2026-04-20T00:05:00Z',
      created_at: '2026-04-19T00:00:00Z',
    } as SourceAlertRow;
    expect(alertDisplay(row).whenIso).toBe('2026-04-20T00:05:00Z');
  });

  it('prefers alerted_at on a v7 Codex quota row too', () => {
    const row: SourceAlertRow = {
      ...codexQuotaRow,
      alerted_at: '2026-04-21T00:07:00Z',
      created_at: '2026-04-19T00:00:00Z',
    } as SourceAlertRow;
    expect(alertDisplay(row).whenIso).toBe('2026-04-21T00:07:00Z');
  });

  it('falls back to created_at on a pre-v7 Codex row', () => {
    expect(alertDisplay(codexBudgetRow).whenIso).toBe('2026-04-20T00:00:00Z');
    expect(alertDisplay(codexQuotaRow).whenIso).toBe('2026-04-21T00:00:00Z');
  });

  it('orders by the same instant it prints, for both providers', () => {
    const rows: SourceAlertRow[] = [
      { ...codexBudgetRow, alerted_at: '2026-04-16T11:00:00Z' } as SourceAlertRow,
      claudeRow,
    ];
    const printed = rows.map((row) => alertDisplay(row).whenIso);
    const ordered = [...rows]
      .sort((a, b) => Date.parse(alertDisplay(b).whenIso ?? '') - Date.parse(alertDisplay(a).whenIso ?? ''))
      .map((row) => alertDisplay(row).whenIso);
    expect(printed).toEqual(['2026-04-16T11:00:00Z', '2026-04-16T12:00:00Z']);
    expect(ordered).toEqual(['2026-04-16T12:00:00Z', '2026-04-16T11:00:00Z']);
  });
});

describe('selectAlertRowsForView (§3.3)', () => {
  it('reads the active source projection whenever a bundle exists', () => {
    const claude = makeClaudeSourceEntry({
      data: {
        ...makeClaudeSourceData(),
        alerts: { rows: [claudeRow] as unknown as Record<string, unknown>[] },
      },
    });
    const codex = makeCodexSourceEntry();
    const all = makeAllSourceEntry(claude, codex);
    const env = bundleWith({ sources: { claude, codex, all } });
    const legacy: SourceAlertRow[] = [
      { ...claudeRow, id: 'legacy-only', key: 'legacy-only' } as SourceAlertRow,
    ];
    const rows = selectAlertRowsForView(
      resolveSourceView(env, 'claude'), legacy, true,
    );
    // The populated-legacy preference is GONE: a bundle wins even when the
    // legacy array has rows of its own.
    expect(rows.map((r) => (r as { id?: string }).id)).toEqual([
      'weekly:2026-04-13:90:0',
    ]);
  });

  it('falls back to the legacy array only when there is no bundle', () => {
    const legacy: SourceAlertRow[] = [
      { ...claudeRow, id: 'legacy-only' } as SourceAlertRow,
    ];
    const rows = selectAlertRowsForView(
      resolveSourceView(null, 'claude'), legacy, false,
    );
    expect(rows.map((r) => (r as { id?: string }).id)).toEqual(['legacy-only']);
  });
});

// #556 S5 §5.11 — PROVIDER-AWARE alert focus.
//
// All's Recent Alerts reads the server-built union of both providers' rows, and
// under All each provider carries its OWN focus slot. One account key applied to
// the whole set cannot express that state, and the failure is not subtle: a
// Codex focus would delete every Claude row, because no Claude row carries a
// Codex key.
describe('#556 S5 — filterAlertRowsForFocus', () => {
  const CLAUDE_A = 'c'.repeat(32);
  const CLAUDE_B = 'd'.repeat(32);
  const CODEX_A = 'a'.repeat(32);
  const CODEX_B = 'b'.repeat(32);

  function tagged(
    row: SourceAlertRow, accountKey: string, alertedAt: string,
  ): SourceAlertRow {
    return { ...row, key: `${row.key}:${accountKey}`, accountKey, alerted_at: alertedAt } as SourceAlertRow;
  }

  // One union in canonical `alerted_at` order, exactly as the server builds it.
  const union: SourceAlertRow[] = [
    tagged(codexBudgetRow, CODEX_A, '2026-04-24T04:00:00Z'),
    tagged(claudeRow, CLAUDE_A, '2026-04-24T03:00:00Z'),
    tagged(codexQuotaRow, '*', '2026-04-24T02:00:00Z'),
    tagged(claudeRow, CLAUDE_B, '2026-04-24T01:00:00Z'),
    tagged(codexBudgetRow, CODEX_B, '2026-04-24T00:00:00Z'),
  ];

  function keysOf(rows: SourceAlertRow[]): string[] {
    return rows.map((row) => String(
      (row as SourceAlertRow & { accountKey?: string }).accountKey,
    ));
  }

  it('a Codex focus filters only Codex rows', () => {
    const rows = filterAlertRowsForFocus(union, { claude: null, codex: CODEX_A });
    // Both Claude rows survive untouched; only the unfocused Codex sibling goes.
    expect(keysOf(rows)).toEqual([CODEX_A, CLAUDE_A, '*', CLAUDE_B]);
  });

  it('a Claude focus filters only Claude rows', () => {
    const rows = filterAlertRowsForFocus(union, { claude: CLAUDE_B, codex: null });
    expect(keysOf(rows)).toEqual([CODEX_A, '*', CLAUDE_B, CODEX_B]);
  });

  it('vendor-wide star rows survive any focus', () => {
    const both = filterAlertRowsForFocus(
      union, { claude: CLAUDE_A, codex: CODEX_B },
    );
    expect(keysOf(both)).toEqual([CLAUDE_A, '*', CODEX_B]);
  });

  it('the canonical alerted_at order is preserved under focus', () => {
    const rows = filterAlertRowsForFocus(union, { claude: CLAUDE_A, codex: CODEX_A });
    const instants = rows.map(
      (row) => (row as SourceAlertRow & { alerted_at?: string }).alerted_at ?? '',
    );
    expect(instants).toEqual([...instants].sort().reverse());
    // Non-vacuity: the filter really did remove rows.
    expect(rows.length).toBeLessThan(union.length);
  });

  it('never filters a provider whose rows carry no account fields', () => {
    // Compatibility must not become data loss disguised as filtering, and the
    // check is PER PROVIDER: a decorated Codex beside an undecorated Claude is
    // a real state, and the whole-set check would have deleted the Claude rows.
    const mixed: SourceAlertRow[] = [
      claudeRow,
      tagged(codexBudgetRow, CODEX_A, '2026-04-24T04:00:00Z'),
      tagged(codexBudgetRow, CODEX_B, '2026-04-24T00:00:00Z'),
    ];
    const rows = filterAlertRowsForFocus(
      mixed, { claude: CLAUDE_A, codex: CODEX_A },
    );
    expect(rows).toContain(claudeRow);
    expect(rows.length).toBe(2);
  });

  it('an unfocused pair returns the input untouched', () => {
    expect(filterAlertRowsForFocus(union, { claude: null, codex: null })).toBe(union);
  });
});

// #700 — `alertAccount` is the ONE account accessor the toast and the modal
// share, so the toast cannot disagree with the modal about a label or about
// the vendor-wide sentinel. Its fallbacks need direct cases: the Python
// builder's `_alert_account_resolver` always attaches `accountKey` and
// `accountLabel` TOGETHER, so no fixture derived from real envelope output
// reaches the snake-case field, the label-less key or the `*` rendering.
describe('alertAccount — the shared account accessor (#700)', () => {
  const base = {
    source: 'claude' as const,
    key: 'alert:claude:0:weekly:90',
    id: 'weekly:2026-08-31:90:0',
    axis: 'weekly' as const,
    threshold: 90,
    crossed_at: '2026-09-02T12:00:00Z',
    alerted_at: '2026-09-02T12:00:00Z',
    context: {},
  };

  it('reads the camelCase key and label the envelope builder emits', () => {
    expect(alertAccount({
      ...base, accountKey: 'acct-work', accountLabel: 'work-account',
    } as SourceAlertRow)).toEqual({ key: 'acct-work', label: 'work-account' });
  });

  it('accepts the snake-case account_key a Codex row may carry', () => {
    expect(alertAccount({
      ...base, source: 'codex', axis: 'quota', severity: 'warn',
      created_at: '2026-09-02T12:00:00Z', account_key: 'acct-codex',
      accountLabel: 'codex-account',
    } as unknown as SourceAlertRow)).toEqual({
      key: 'acct-codex', label: 'codex-account',
    });
  });

  it('falls back to rendering the key when no label came with it', () => {
    expect(alertAccount({
      ...base, accountKey: 'acct-unlabelled',
    } as SourceAlertRow)).toEqual({
      key: 'acct-unlabelled', label: 'acct-unlabelled',
    });
  });

  it('renders the vendor-wide sentinel as All accounts', () => {
    // `*` means a crossing not attributable to one account. Printing the
    // literal asterisk would read as a missing value rather than as the fact
    // it states, and the modal already prints this phrasing.
    expect(alertAccount({ ...base, accountKey: '*' } as SourceAlertRow)).toEqual({
      key: '*', label: 'All accounts',
    });
  });

  it('returns null when the row carries no account fields at all', () => {
    // The ordinary undecorated install. The toast head must then render no
    // chip and no account text, which is what this null drives.
    expect(alertAccount(base as SourceAlertRow)).toBeNull();
  });

  it('reads a metering-rate entry too, from the same accessor', () => {
    // #693/#700 D4: the accessor is WIDENED rather than duplicated, so the
    // rate-change toast cannot grow its own gate and disagree with the
    // threshold toasts about the sentinel or the label fallback.
    const entry: MeterRateChangeEntry = {
      id: 'meter_rate_change:claude:acct-work:2026-08-25T00:00:00+00:00',
      family: 'meter_rate_change',
      provider: 'claude',
      owner: 'claude',
      severity: 'alarm',
      effective_from: '2026-08-25T00:00:00+00:00',
      detected_at: '2026-08-29T12:00:00+00:00',
      recorded_at: '2026-08-29T12:00:00+00:00',
      previous_units_per_point: 2_442_620,
      new_units_per_point: 1_685_000,
      accountKey: 'acct-work',
      accountLabel: 'work-account',
    };
    expect(alertAccount(entry)).toEqual({ key: 'acct-work', label: 'work-account' });
    const { accountKey: _k, accountLabel: _l, ...undecorated } = entry;
    expect(alertAccount(undecorated)).toBeNull();
  });
});

// #1146 — the failure detected: an Antigravity crossing that takes a Codex
// identity is hidden by a Codex crossing of the same period and threshold, or
// is printed as Codex's.
describe('Antigravity budget alerts', () => {
  const own = makeAntigravityAlert();

  it('has an identity, a chip and a severity of its own', () => {
    expect(toastAlertId(own)).toBe(`antigravity:${own.key}`);
    expect(seedFormsForRow(own)).toContain(`antigravity:${own.key}`);
    expect(alertDisplay({ ...own, threshold: 90 })).toMatchObject({
      source: 'antigravity', sourceLabel: 'Antigravity', chipLabel: 'BUDGET',
      severity: 'warn', whenIso: own.alerted_at,
    });
  });

  it('reaches the toast pipeline, and no account focus hides it', () => {
    const slice = makeAntigravityEnvelope('partial', { data: makeRecordedAntigravityData() });
    expect(collectToastAlertRows(slice as unknown as Envelope).map(toastAlertId))
      .toContain(`antigravity:${own.key}`);
    expect(filterAlertRowsForFocus([own], { claude: 'a'.repeat(32), codex: 'b'.repeat(32) }))
      .toEqual([own]);
  });
});
