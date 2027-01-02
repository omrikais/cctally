// SSE envelope — hand-transcribed from snapshot_to_envelope in
// bin/cctally. When Python adds a field, update here.
import type { SourceName, SourceSelection } from '../lib/providers';

export type Verdict = 'ok' | 'cap' | 'capped';

export interface SyncFailure {
  // `quota_projection_incomplete` is #496 S5b's refusal to serve a quota view
  // published over an interrupted cache recovery. `cache_busy` is #583 S2's
  // typed SQLITE_BUSY/SQLITE_LOCKED branch. SyncChip renders `label` and
  // joins `detail` + `action`; the one reader of `kind` is ProjectsPanel,
  // which shows its loading skeleton for a null envelope during
  // `maintenance_active` (#787 / #861 revision 35).
  kind: 'cache_corruption' | 'stats_corruption' | 'cache_busy' | 'maintenance_active' | 'maintenance_stale' | 'quota_projection_incomplete' | 'alert_time_unreadable' | 'server_sync';
  label: string;
  detail: string;
  action: string | null;
}

// #583 S2 §6.2 — the server's refresh queue / rebuild activity state, published
// unconditionally at the envelope top level beside `hydrating`.
//
// The fields are monotonic counters rather than a boolean because `SSEHub`
// publishes latest-wins: a frame proving one request finished may be dropped,
// so a boolean "a sync is pending" can be lost between its set and its clear.
// Any surviving frame carries the whole truth, because the client compares its
// own outstanding identifier against `settled_id`.
//
// `server_epoch` scopes every identifier to one server process. It is the empty
// string when the snapshot never passed through `_SnapshotRef`, and never null.
// Identifiers restart at zero after a restart, so a client MUST compare epochs
// before comparing numbers.
//
// A frame may carry a `rebuilding` delta and NOTHING else: a rebuild nobody
// requested marks the flag without advancing any counter, because a batch that
// never existed must never settle.
//
// `settled_status` / `settled_warnings` describe the most recently settled
// batch and are RETAINED across later ordinary frames — the queued contract
// removed the HTTP response that used to carry warnings.
export interface SyncActivity {
  server_epoch: string;
  rebuilding: boolean;
  requested_id: number;
  started_id: number;
  settled_id: number;
  settled_status: 'ok' | 'failed' | null;
  settled_warnings: Array<{ code: string }>;
}

export type PanelReadId =
  | 'alerts' | 'blocks' | 'cache-report' | 'current-week' | 'daily'
  | 'five-hour-milestones' | 'forecast' | 'meter-rate-changes' | 'milestones'
  | 'monthly' | 'projects' | 'sessions' | 'trend' | 'trend-history'
  | 'week-index' | 'weekly';

export type PanelReadFailures = Partial<Record<SourceName, {
  // The server will try again by itself.
  retrying: boolean;
  // Top-level envelope inputs. Claude only.
  legacy?: PanelReadId[];
  // The provider's own published projection.
  source?: PanelReadId[];
  // Codex accounts whose own read failed, keyed as in `account_scopes`.
  accounts?: Record<string, PanelReadId[]>;
}>>;

export interface Envelope {
  envelope_version: number;
  generated_at: string | null;
  // #300 — an all-inputs change-signal string derived from the DB dispatch
  // signature, surfaced so the lazy detail fetchers (session modal, projects
  // drill, conversation outline) can revalidate on an actual DATA change
  // instead of the 5s `generated_at` heartbeat. Changes iff any DB leg the
  // detail endpoints read changed (session entries, weekly usage/cost, reset
  // events, codex entries, cache generation); flat on an idle tick. Optional /
  // may be "": a Python without the field, or the non-precompute path, leaves
  // it absent or empty, and the client (`revalToken`) falls back to
  // `generated_at`. See `lib/revalToken.ts`.
  data_version?: string;
  // Conversation viewer (spec §5): true only when the transcript GET
  // routes would serve for THIS request (bind gate AND Host allowlist).
  // Absent on envelopes from a Python without the feature → treat as false.
  transcriptsEnabled?: boolean;
  last_sync_at: string | null;
  sync_age_s: number | null;
  last_sync_error: string | null;
  // Privacy-safe server classification. Older Python servers omit it; the
  // client then retains the generic legacy server-error label.
  sync_failure?: SyncFailure | null;
  // Only while the server is successfully preserving Claude history.
  cache_upgrade?: { saved: number; total: number };
  // #1156 spec §5.7: true when a failed Projects read will be retried by the
  // server's periodic publisher without a data change. Absent otherwise,
  // including every `--no-sync` frame and every older server.
  projects_retry_pending?: boolean;
  // #1179: the panel reads that failed, so a panel without rows can say which
  // of "empty" and "could not be read" it is. Absent on a healthy envelope and
  // on every older server. Read it only through `panelReadState`.
  panel_read_failures?: PanelReadFailures;
  header: HeaderEnvelope;
  current_week: CurrentWeekEnvelope | null;
  // #960 — one current cycle per Claude account, keyed by account key, in the
  // order of the Claude source's `accounts[]`. Published only on a decorated
  // store (two or more real accounts), so its presence also proves decoration.
  // Read it through `store/claudeWeek.ts`, never directly.
  claude_current_weeks?: Record<string, ClaudeAccountWeekEnvelope>;
  forecast: ForecastEnvelope | null;
  trend: TrendEnvelope | null;
  // Per spec §2.7: empty state is `rows === []`, not the parent === null.
  // Python always emits `{rows: [...]}` (possibly empty), so the parent
  // is non-null here.
  weekly:  WeeklyEnvelope;
  monthly: MonthlyEnvelope;
  blocks:  BlocksEnvelope;
  daily:   DailyEnvelope;
  sessions: SessionsEnvelope;
  // Projects panel envelope (spec §5.2). Null when the server-side
  // build returned no usable rows (e.g. empty cache, missing
  // session_files rows for active entries). Non-null parent with empty
  // `current_week.rows` and empty `trend.weeks`/`trend.projects` is the
  // canonical "no project activity yet this week" empty state.
  projects: ProjectsEnvelope | null;
  // Display tz block — per F1 of the localize-datetime-display spec.
  // The server resolves "local" to a concrete IANA zone (using the
  // dashboard process's host tz) BEFORE emitting the envelope; the
  // browser must NEVER call its own Intl resolver. Fields:
  //   tz             — raw config value: "local" | IANA zone (verbatim)
  //   resolved_tz    — concrete IANA zone after server resolution
  //   offset_label   — human suffix shown after datetime ("UTC", "PDT",
  //                    or numeric "+03" / "-04" when no zone abbrev)
  //   offset_seconds — signed offset from UTC in seconds at generated_at
  display: DisplayEnvelope;
  // Threshold-actions (T5+T8): newest-first list of percent-crossing
  // alerts (the newest 100 of Claude and of Codex each). Mirrors the Python
  // envelope's `alerts` field.
  alerts: AlertEntry[];
  // Snapshot-mirrored alerts config so SettingsOverlay can seed without
  // a separate GET /api/settings; matches the Python envelope's
  // `alerts_settings` block emitted by snapshot_to_envelope.
  alerts_settings: AlertsSettingsEnvelope;
  // #661 S2 §6.1: the non-threshold metering-rate-change family, in its OWN
  // array rather than inside `alerts`. `AlertEntry` requires a numeric
  // `threshold` and a rate transition has none, so the two are separate
  // discriminated variants. Additive optional — an older server omits it
  // entirely, which a dashboard tab surviving an `execvp` restart really can
  // meet, so every consumer must tolerate its absence.
  meter_rate_changes?: MeterRateChangeEntry[];
  // update-subcommand mirror — `{state, suppress}` shape matches GET
  // /api/update/status's payload so coerceUpdateState/Suppress consume
  // both the bootstrap fetch and live SSE ticks uniformly. Optional so
  // a Python without this mirror (older snapshot path or test fixtures
  // built before the field landed) doesn't break the type contract.
  update?: UpdateEnvelope;
  // #1185: only while new model prices are in use and the user has not
  // dismissed the notice. `revision` goes back in the dismissal unchanged.
  pricing?: { notice: { revision: string; date: string } };
  // Doctor aggregate (spec §6). Aggregate-only — full per-check report
  // is fetched lazily via GET /api/doctor by useDoctorReport. Optional
  // so a Python without the mirror keeps the type contract intact.
  // `_error` is present iff the server-side gather raised (Python
  // emits a synthetic-FAIL aggregate so the chip still surfaces).
  doctor?: DoctorEnvelope;
  // Cache Report (spec 2026-05-21). Optional + nullable; matches the
  // additive-field pattern of update? / doctor?. envelope_version stays
  // at 2 — no bump for additive optional fields. The Python serializer
  // at bin/_cctally_dashboard.py :: _cache_report_snapshot_to_dict
  // emits snake_case keys to mirror this interface field-for-field.
  cache_report?: CacheReportEnvelope | null;
  // Dashboard-scoped preferences mirror (cache-failure-markers spec §5).
  // Additive optional, like alerts_settings — a Python without the feature
  // omits it entirely. `cache_failure_markers` is the conversation-viewer
  // cache-rebuild marker opt-out; ABSENCE is treated as ON (default true).
  // `live_tail` is the conversation-viewer live-tail opt-out (live-tail spec
  // §4.2); ABSENCE is likewise treated as ON (default true).
  dashboard_prefs?: {
    cache_failure_markers?: boolean;
    live_tail?: boolean;
    lan_auth?: boolean;
  };
  // Preview channel marker — set to 'preview' only by the maintainer-local
  // `cctally-preview` wrapper (CCTALLY_CHANNEL=preview); omitted otherwise.
  // Additive-optional, like update?/doctor?/dashboard_prefs? — a Python
  // without the marker leaves it absent. Drives the header PREVIEW pill.
  channel?: 'preview';
  // #278 Theme A first-paint latch: true only while data is still being
  // assembled — the cheap bind-before-build seed and A2's progressive
  // partial republishes. Heavy panels that are still empty render a loading
  // skeleton while this is true; a populated-but-incomplete panel shows its
  // partial data as-is. False/absent on every complete snapshot. Additive-
  // optional — a Python without the field leaves it absent → treat as false.
  hydrating?: boolean;
  // #583 S2 §6.2 — the refresh queue / rebuild activity state. Emitted
  // UNCONDITIONALLY by a server that has the feature, so the optional marker is
  // a rollout allowance only: an older Python (or a fixture built before the
  // field landed) omits it, and `syncActivityOrIdle` treats absence as idle.
  // Distinct from `hydrating`, which keeps meaning "data is still being
  // assembled" — a rebuild running over warm rows is NOT hydrating and must
  // never make a populated panel fall back to a skeleton.
  sync_activity?: SyncActivity;
  // #294 S5 — the S4 source-aware read model. The server's
  // `_source_bundle_to_envelope` (bin/_cctally_dashboard_envelope.py) SPREADS
  // its four fields at the envelope TOP LEVEL via `envelope.update(...)`, so
  // `source_schema_version` / `default_source` / `source_order` are top-level
  // siblings and `sources` is the FLAT per-source map, one entry per selection —
  // there is NO `env.sources.sources` nesting. All four are additive-optional:
  // a Python that predates S4 (or a fixture built before the fields landed)
  // omits them, and the source-view seam (store/sourceView.ts) degrades Claude
  // to the legacy top-level envelope and Codex/All to a hydrating-like absence.
  source_schema_version?: number;
  default_source?: string;
  /** #1146 — true while the server cannot say yet; `default_source` is then a
   *  placeholder. Absent once it is decided. */
  default_source_pending?: boolean;
  source_order?: string[];
  sources?: SourcesMap;
}

// Cache Report envelope (spec 2026-05-21).
// Snake_case to match the Python envelope; see CLAUDE.md re.
// snake/camel inconsistency between dashboard envelope and CLI --json.

export type CacheAnomalyReason = 'net_negative' | 'cache_drop';

export interface CacheReportDailyRow {
  date: string;                       // YYYY-MM-DD in display tz
  // #465 — each provider publishes only its authoritative key. Read through
  // the source-aware `lib/cacheReportVocabulary` accessor.
  cached_input_percent?: number | null;
  cache_hit_percent?: number | null;
  input_tokens: number;
  output_tokens: number;
  cache_creation_tokens: number;
  cache_read_tokens: number;
  saved_usd: number;
  wasted_usd: number | null;
  net_usd: number;
  anomaly_triggered: boolean;
  anomaly_reasons: CacheAnomalyReason[];
  // #443 S1 — predicates the classifier did not run for this row. Absent on
  // pre-S1 envelopes and on the Codex wire until S2; absent means [].
  anomaly_unevaluated?: CacheAnomalyReason[];
  // #443 S1 — false only for the builder's synthetic today row. Absent means
  // observed, so an older envelope renders exactly as it does today.
  observed?: boolean;
}

export interface CacheReportBreakdownRow {
  key: string;
  cached_input_percent?: number | null; // #465 — see CacheReportDailyRow.
  cache_hit_percent?: number | null;
  net_usd: number;
}

export interface CacheReportTodaySpotlight {
  date: string;
  cached_input_percent?: number | null; // #465 — see CacheReportDailyRow.
  cache_hit_percent?: number | null;
  baseline_median_percent: number | null;
  delta_pp: number | null;
  net_usd: number;
  saved_usd: number;
  wasted_usd: number | null;
  anomaly_triggered: boolean;
  anomaly_reasons: CacheAnomalyReason[];
  baseline_daily_row_count: number;
  // #443 S1 — see CacheReportDailyRow.
  anomaly_unevaluated?: CacheAnomalyReason[];
  observed?: boolean;
}

export interface CacheReportEnvelope {
  window_days: number;
  anomaly_threshold_pp: number;
  anomaly_window_days: number;
  today: CacheReportTodaySpotlight;
  days: CacheReportDailyRow[];        // newest-first
  by_project: CacheReportBreakdownRow[];
  by_model: CacheReportBreakdownRow[];
  seven_day_net_usd: number;
  seven_day_anomaly_count: number;
  fourteen_day_counterfactual_usd: number;
  fourteen_day_efficiency_ratio: number | null;
  is_empty: boolean;
  // #443 S2 — Codex-only, both optional; absence carries the Claude
  // meaning. `not_applicable` maps a field name to the reason it can never
  // hold a measurement on this provider. It is the AUTHORITATIVE signal
  // that `wasted_usd` / `fourteen_day_efficiency_ratio` are meaningless
  // here. Their Codex values are null; this map carries the reason.
  not_applicable?: Record<string, string>;
  // Which anomaly predicates the provider can evaluate at all. Absent
  // means the full Claude set. A predicate outside this list is NOT
  // unevaluated — it is structurally unreachable, which is a different
  // thing and must not render as "not enough data yet".
  anomaly_predicates?: CacheAnomalyReason[];
}

export interface DoctorEnvelope {
  severity: 'ok' | 'warn' | 'fail';
  counts: { ok: number; warn: number; fail: number };
  generated_at: string;
  fingerprint: string;
  _error?: string;
  // The `db.rebuild_worker` check when it is not ok, else null (#997 D10).
  rebuild_worker?: { severity: 'ok' | 'warn' | 'fail'; summary: string } | null;
}

export interface UpdateEnvelope {
  // Both fields hold the raw on-disk shape — see _load_update_state /
  // _load_update_suppress in bin/cctally. The client coerces (via
  // coerceUpdateState/Suppress) before storing. Either may be null /
  // {_error: "..."} when the underlying file is missing or invalid;
  // the coercer returns a defensive null-state slice in that case.
  state: unknown;
  suppress: unknown;
  // Beta-channel (spec 2026-07-21 §3): the configured release channel,
  // derived DIRECTLY from config (never cached state). Seeds the settings
  // toggle and drives the `(beta)` badge/modal marker + exact-version install
  // command. Absent (older Python) → treated as "stable".
  configured_channel?: string;
}

// ---- Threshold-actions alerts (T5/T8) --------------------------------

export type AlertAxis =
  | 'weekly'
  | 'five_hour'
  | 'budget'
  | 'projected'
  | 'project_budget'
  | 'codex_budget';

// Projected axis (issue #121): the `metric` discriminator selects which
// week-average projection fired (weekly-% against the cap vs budget-$
// against the target). Top-level on the envelope row AND mirrored inside
// `context` so the metric-aware renderer can read either.
export type ProjectedMetric = 'weekly_pct' | 'budget_usd' | 'codex_budget_usd';

// #693 D6 — two severity vocabularies, held as VALUES so the type cannot
// gain a member the runtime cannot enumerate. The threshold family bands a
// numeric percentage; the metering-rate family states its severity outright.
// They are separate on purpose (see `MeterRateChangeEntry.severity`), and
// every declaration site below derives from these tuples rather than
// restating the literals, so a coverage test that walks the array is walking
// the union itself.
export const THRESHOLD_SEVERITIES = ['info', 'warn', 'critical'] as const;
export type ThresholdSeverity = (typeof THRESHOLD_SEVERITIES)[number];
export const RATE_CHANGE_SEVERITIES = ['info', 'warn', 'alarm'] as const;
export type RateChangeSeverity = (typeof RATE_CHANGE_SEVERITIES)[number];

export interface AlertEntry {
  id: string;                    // "axis:window_key:…:threshold" — budget/
                                 // codex_budget/projected carry a "period"
                                 // segment (#137: "axis:window_key:period:…");
                                 // opaque React key, never parsed.
  axis: AlertAxis;
  threshold: number;             // integer in [1, 100]
  // Severity tier authority (Phase B): emitted by the Python kernel's
  // `severity_for(threshold)` as a 3-tier token — `info` (<90) / `warn`
  // (90-99) / `critical` (>=100). Optional so a stale envelope (older
  // server) still renders — `alertSeverity` falls back to deriving it from
  // `threshold` when absent, and normalizes the legacy `amber`/`red` tokens
  // a pre-Phase-B backend might still emit. See lib/alertAxis.ts
  // `alertSeverity`.
  severity?: ThresholdSeverity;
  // #345 / R8: present only when this provider has >1 real account.
  accountKey?: string;
  accountLabel?: string;
  crossed_at: string;            // ISO-8601 UTC
  alerted_at: string;            // ISO-8601 UTC
  // Projected axis (issue #121): top-level metric discriminator. Absent on
  // the weekly/five_hour/budget axes.
  metric?: ProjectedMetric;
  context: {
    week_start_date?: string;
    cumulative_cost_usd?: number;
    dollars_per_percent?: number | null;
    five_hour_window_key?: number;
    block_start_at?: string;
    block_cost_usd?: number;
    primary_model?: string | null;
    // Budget axis (issue #19): equiv-$ budget threshold crossings. The
    // `project_budget` axis (issue #19/#121) reuses budget_usd / spent_usd /
    // consumption_pct and adds the project dimension below.
    week_start_at?: string;
    budget_usd?: number;
    spent_usd?: number;
    consumption_pct?: number;
    // Period generalization (calendar-period-codex-budgets, spec §6): the
    // `budget` axis (and the per-vendor `codex_budget` axis) carry a `period`
    // discriminator — `subscription-week` | `calendar-week` | `calendar-month` —
    // plus the resolved `period_start_at` window start instant. The frontend
    // (RecentAlertsModal / Toast) renders a period-aware label ("Month" /
    // "Calendar week" / "Week") from these. Absent on the other axes; the
    // subscription-week default keeps the legacy "Week" label byte-stable.
    period?: string;
    period_start_at?: string;
    // Project-budget axis (issue #19/#121): `project` is the collision-
    // disambiguated basename (rendered in the chip context), `project_key`
    // the canonical git-root identity. Both absent on the other axes.
    project?: string;
    project_key?: string;
    // Projected axis (issue #121): rendered FROM THE ROW (not live config —
    // Codex P0-4). `projected_value` is the week-average projection (% for
    // weekly_pct, $ for budget_usd); `denominator` is the cap (100.0) or the
    // budget target ($). `metric` repeats the top-level discriminator.
    metric?: ProjectedMetric;
    projected_value?: number;
    denominator?: number;
  };
}

// ---- The non-threshold metering-rate-change family (#661 S2 §6.1) ----
//
// Deliberately NOT an `AlertAxis`. Every member of that union is a numeric
// threshold axis: `AlertEntry` requires a numeric `threshold`, its `id` is
// threshold-shaped, and the Python `alert_row_owner` raises on a seventh
// axis so that adding one without deciding its ownership fails a test rather
// than shipping a row that renders nowhere. A provider metering-rate
// transition has no percentage threshold and no threshold-derived severity,
// so it carries its own variant with an EXPLICIT severity.
//
// Field-for-field parity with the Python builder
// `_build_meter_rate_change_array` is pinned by a test, so a key added on
// one side and not the other fails rather than silently disappearing.
export interface MeterRateChangeEntry {
  // Opaque React key. Never parsed — the same contract `AlertEntry.id`
  // carries.
  id: string;
  // The discriminator. One member today; it exists so a second
  // non-threshold family can join this array without a second array.
  family: 'meter_rate_change';
  provider: string;
  // Which provider tab renders the row. Separate from `provider` because
  // ownership is a rendering decision and provider is a fact about the row.
  owner: string;
  // EXPLICIT, never derived from a threshold: `info` when the rate became
  // more generous, `warn` on a drop, `alarm` on a drop of a quarter or more.
  severity: RateChangeSeverity;
  // The instant the new rate took effect, and when cctally observed it.
  effective_from: string;
  detected_at: string;
  recorded_at: string;
  // Weighted quota units per meter point, before and after. A HIGHER value
  // is a more generous rate — more work before the meter moves one point.
  previous_units_per_point: number | null;
  new_units_per_point: number | null;
  // #690 — the disclosure evidence captured when the transition was
  // DETECTED, so the surface can name the withheld calibration instead of
  // implying a fitted budget that may not exist.
  //
  // `null`, `[]` and `0` are THREE distinct states and none of them may be
  // collapsed into another. `[]` means the evidence WAS assessed and no such
  // origin was found. `0` on the day count means a clean baseline, not an
  // unknown one.
  //
  // What `null` means depends on which field carries it, and the two cases
  // must not be conflated. On `detector_input_causes`,
  // `composition_provenance` and `baseline_withheld_days` it means legacy or
  // unrecoverable evidence — a row recorded before this shipped, or one
  // reconstructed by the #689 regime-recovery route, which sees stored
  // regimes and no analysis at all and so carries null on all four BY
  // CONSTRUCTION.
  //
  // `withholding_status` is different. The server stamps it only when the
  // transition was admitted by #688's detection-keyed path, and stamps the
  // other three whenever the analysis publishes them, so an ORDINARY,
  // non-withheld transition carries a null status beside three populated
  // fields. Null there means "this transition was not withheld" at least as
  // often as it means "no evidence was retained".
  //
  // Tell the two apart by the other three fields: all four null is the
  // legacy or unrecoverable case, and a null status beside populated
  // evidence is an ordinary transition. A surface that reads a null status
  // alone as missing evidence renders "no evidence recorded" copy on every
  // ordinary transition, which spec §4.1 requires to be unchanged.
  //
  // Do not default these to `[]` or `0`. A reader that cannot tell "never
  // measured" from "measured as none" cannot write honest copy, and the
  // fallback branch that renders generic copy for an unheard-of status code
  // depends on the distinction.
  //
  // OPTIONAL for the same reason `meter_rate_changes` itself is: a dashboard
  // tab outlives a server restart through `execvp`, so a new client really
  // does meet an older server, and an older server does not emit these keys
  // at all. `undefined` therefore means "this server predates the
  // disclosure" and is a fourth state distinct from `null`. On
  // `detector_input_causes`, `composition_provenance` and
  // `baseline_withheld_days` a consumer may treat absent and null alike,
  // because both mean "no evidence to show". On `withholding_status` it may
  // NOT: null there also means "this transition was not withheld", so read
  // it together with the other three exactly as described above. Neither
  // state may be treated as `[]`. A current server always emits all four.
  withholding_status?: string | null;
  // Typed `WithholdingCause` values, as sent by the server.
  detector_input_causes?: string[] | null;
  // Typed `CompositionProvenance` values. There are five members, which is
  // why a status NAME cannot stand in for this.
  composition_provenance?: string[] | null;
  // How many baseline days were withheld: a COUNT, so zero, one and many
  // stay distinguishable.
  baseline_withheld_days?: number | null;
  // #1015 (U2) — non-null when a reviewed correction changed the inputs this
  // transition was fitted from. The row stays in the history with its
  // historical values, labelled "superseded by a correction", and never
  // raises a toast. `null` is an ordinary transition; absent means a server
  // that predates the field, and reads as not superseded.
  supersession?: MeterRateChangeSupersession | null;
  // R8: present only when this provider has more than one real account.
  accountKey?: string;
  accountLabel?: string;
}

// #1015 spec 5.7 — why a transition no longer steers anything.
export interface MeterRateChangeSupersession {
  reason: 'reviewed-correction';
  // The sweep that journalled the explicit supersession, or `null` while it
  // is derived from the transition's lineage alone (no `cctally quota` yet).
  superseded_at: string | null;
  // The reviewed correction op ids.
  corrections: string[];
}

export interface AlertsSettingsEnvelope {
  enabled: boolean;
  weekly_thresholds: number[];
  five_hour_thresholds: number[];
  // Budget is its OWN config block (issue #19), sourced from
  // `_get_budget_config`, not the `alerts` block. `budget_enabled`
  // reflects `_budget_alerts_active` (a budget set AND alerts on).
  budget_thresholds: number[];
  budget_enabled?: boolean;
  // The Claude weekly budget AMOUNT (#513 S2 §5.1), mirrored from
  // `_get_budget_config(...)["weekly_usd"]`. Optional AND nullable: optional
  // because a server predating the mirror omits the key entirely, nullable
  // because "no budget configured" is a real, expressible state. The store's
  // `AlertsConfig` narrows this to a REQUIRED `number | null`, so no consumer
  // has to re-derive the defaulting — see `normalizeAlertsSettings`.
  weekly_usd?: number | null;
  // Projected axis (issue #121): the two opt-in toggles, mirrored from
  // `_get_alerts_config(...)["projected_enabled"]` (weekly leg) and
  // `_get_budget_config(...)["projected_enabled"]` (budget leg). Both
  // default false; gated behind their parent axis master switch server-side.
  projected_weekly_enabled?: boolean;
  projected_budget_enabled?: boolean;
  // Per-project budget axis (issue #19/#121): the single opt-in toggle,
  // mirrored from `_get_budget_config(...)["project_alerts_enabled"]`.
  // Defaults false; gates the `project_budget` axis dispatch only (the
  // per-project display section always renders configured projects).
  project_alerts_enabled?: boolean;
  // Codex budget toggles (#134): mirrored from the persisted
  // `budget.codex` block. `codex_budget_configured` is true when a Codex
  // budget exists (gates the two toggles disabled-with-hint when absent);
  // `codex_budget_alerts_enabled` / `codex_projected_enabled` seed the two
  // dashboard-writable sub-leaves. All default false; the nested
  // partial-merge writer only honors the two `*_enabled` leaves.
  codex_budget_configured?: boolean;
  codex_budget_alerts_enabled?: boolean;
  codex_projected_enabled?: boolean;
  // #1146: the Antigravity budget and its one dashboard-writable toggle.
  antigravity_budget_configured?: boolean;
  antigravity_budget_alerts_enabled?: boolean;
  // Notifier dispatch backend (Phase B): the configured `alerts.notifier`
  // mirrored from the server so SettingsOverlay can seed the dropdown
  // without a separate GET. Optional so a pre-Phase-B envelope keeps the
  // type contract; SettingsOverlay defaults to 'auto' when absent.
  notifier?: 'auto' | 'osascript' | 'notify-send' | 'command' | 'none';
  // Whether `alerts.command_template` is set on the server. The raw
  // template is NEVER sent to the client (it can carry secrets); only this
  // boolean is mirrored so the UI can enable/disable the "Custom command"
  // option. Optional + defaults false.
  command_configured?: boolean;
  // #661 S2 §6.2: the rate-change PUSH toggle. The events themselves are
  // recorded whatever this says, so the client renders the history with no
  // configuration; this only tells Settings whether the OS popup is armed.
  rate_change_enabled?: boolean;
}

export interface DisplayEnvelope {
  tz:             string;
  resolved_tz:    string;
  offset_label:   string;
  offset_seconds: number;
  // F3: present (true) when the server was launched with an explicit
  // --tz override, indicating the persisted display.tz is pinned by
  // the running process for the lifetime of the dashboard. Absent
  // (treated as false) when the persisted config is in effect. Used
  // by the React client to surface a read-only Settings state when
  // pinned (POST /api/settings is rejected under pin).
  pinned?:        boolean;
}

export interface HeaderEnvelope {
  week_label: string | null;
  used_pct: number | null;
  five_hour_pct: number | null;
  dollar_per_pct: number | null;
  forecast_pct: number | null;
  forecast_verdict: Verdict | null;
  vs_last_week_delta: number | null;
}

// Freshness envelope for the current_week panel.
// Shape mirrors `cw_freshness` in `bin/cctally :: snapshot_to_envelope`.
// Refs spec §3.4 (OAuth /usage UA bypass design, 2026-04-30).
export type FreshnessLabel = 'fresh' | 'aging' | 'stale';

export interface FreshnessEnvelope {
  label: FreshnessLabel;
  captured_at: string;   // ISO-8601 UTC of the most recent snapshot
  age_seconds: number;   // integer seconds since capture (now - captured_at)
}

export interface CurrentWeekEnvelope {
  used_pct: number | null;
  five_hour_pct: number | null;
  five_hour_resets_in_sec: number | null;
  spent_usd: number | null;
  dollar_per_pct: number | null;
  reset_at_utc: string | null;
  reset_in_sec: number | null;
  last_snapshot_age_sec: number | null;
  milestones: Milestone[];
  // Per spec §3.4: null when cw is absent or has no snapshot timestamp.
  freshness: FreshnessEnvelope | null;
  // null when there's no API-anchored block matching the latest snapshot's
  // five_hour_window_key. Triggers fallback to the legacy single-big-number
  // layout in CurrentWeekPanel. Refs spec §4.1.
  five_hour_block: FiveHourBlockEnvelope | null;
  // Spec §5.3 (Codex r1 finding 3) — NEW key, parallel to ``milestones``
  // (which is the WEEKLY timeline). 5h-block per-percent milestones for
  // the active 5h block, capture-time-ordered, both pre- and
  // post-credit segments included. Optional for backward compat with
  // older envelopes that predate v1.7.x.
  five_hour_milestones?: FiveHourMilestone[];
  // Hero-modal historical-milestone navigation index (spec §3). Newest-first
  // per-week entries the week chip steps through; additive/optional (older
  // envelopes omit it). Historical milestone rows are fetched on demand via
  // GET /api/milestones/claude/week/<key>, never carried on the envelope.
  week_index?: WeekIndexEntry[];
  // #556 S1 §3.3 — the token total accumulated in the SAME pass that produces
  // `spent_usd`, so the two halves describe exactly one entry set. Optional for
  // pre-v5 envelopes.
  total_tokens?: number | null;
  // #556 S1 §3.5 — the effective cycle START, beside the already-published end
  // (`reset_at_utc`). Taken after `_apply_midweek_reset_override`, so a mid-week
  // reset shortens the range and the published period together. Composition
  // labels the Claude leg's period from the pair.
  week_start_at?: string | null;
  // #836 §5.1 — the displayed account: the owner of the newest eligible
  // non-held weekly sample, whose cycle, milestones, spend and history this
  // object describes. Published ONLY on a decorated store (two or more real
  // Claude accounts) and omitted otherwise — never null. The modal scopes its
  // history navigator and every detail fetch to `account_key` (U1) and shows
  // `account_label` beside the cycle pill (U2).
  account_key?: string;
  account_label?: string;
}

// #960 — one account's entry in `claude_current_weeks`. `current_week` is
// non-null exactly when `state` is `available`; `week_index` is published at
// this level only for `no_current_reading`, and then lists finished cycles only.
export interface ClaudeAccountWeekEnvelope {
  state: 'available' | 'no_current_reading' | 'build_failed' | 'unattributed';
  account_label: string;
  week_label: string | null;
  current_week: CurrentWeekEnvelope | null;
  // #1230 — optional on older servers and outside an available cycle.
  forecast?: ForecastEnvelope | null;
  forecast_failed?: boolean;
  week_index?: WeekIndexEntry[];
}

// ── Hero-modal historical milestones (spec §1a/§1c/§2/§3) ──────────────

export interface WeekIndexEntry {
  key: string;
  start_at_utc: string | null;
  end_at_utc: string | null;
  resets_at_utc?: string | null;   // Codex only
  label: string;
  is_current: boolean;
  milestone_count: number;
  block_count: number;
  segment_count?: number;          // Claude only
  // #750 S4 §5.3. Claude only, additive and optional. A current
  // single-segment cycle neither fetches its detail nor uses one that
  // arrives, so a gap in the LIVE cycle would stay invisible — the
  // disclosure travels on the week-detail payload. This is the reason to
  // fetch, and the reason to use what comes back; it MUST reach both
  // predicates, because a hint wired into the fetch alone produces a
  // successful request whose rows and note never render.
  has_observation_gap?: boolean | null;
  detail_stamp: string;
}

export interface WeekDetailBlock {
  five_hour_window_key?: number;   // Claude
  // Claude: only with more than one real account. A physical window may have
  // several account-owned blocks; the pair is the navigation identity.
  account_key?: string;
  account_label?: string;
  key?: string;                    // Codex opaque block key
  block_start_at: string;
  five_hour_resets_at: string;
  final_five_hour_percent: number | null;
  total_cost_usd: number | null;
  crossed_seven_day_reset: boolean;
  is_closed: boolean;
  // Claude (#882): what `total_cost_usd` counts. Absent on an older server,
  // null for a basis the server does not know.
  cost_basis?: 'openLastObservation' | 'lastObservation' | 'windowEnd' | null;
  milestones: FiveHourMilestone[] | CodexQuotaMilestoneRow[];
  credits?: FiveHourCredit[];
}

export interface WeekDetailPayload {
  source: 'claude' | 'codex';
  key: string;
  label: string;
  start_at_utc: string | null;
  end_at_utc: string | null;
  resets_at_utc?: string | null;   // Codex only
  is_current: boolean;
  detail_stamp: string;
  segments: { key: string; milestones: Milestone[] | CodexQuotaMilestoneRow[] }[];
  // #750 S4 §5.2. One entry per back-filled RUN, ascending by first
  // threshold. Absent or empty means no gap. Additive and nullable so an
  // older envelope served to a newer client renders without the note rather
  // than crashing. The client composes the sentence from these fields through
  // `lib/fmt.ts`; the server does NOT ship a rendered one, because that would
  // put a presentation decision inside a data contract and take the display
  // timezone from the server's idea of it.
  observation_gap_runs?: ObservationGapRun[] | null;
  dividers: { effective_at_utc: string; prior_percent: number | null }[];
  blocks: WeekDetailBlock[];
}

export interface ObservationGapRun {
  first_percent: number;
  last_percent: number;
  observed_at_utc: string | null;
  // Null when the run opens the ladder and has no predecessor.
  previous_crossed_at_utc: string | null;
}

export interface Milestone {
  percent: number;
  crossed_at_utc: string | null;
  cumulative_usd: number;
  marginal_usd: number | null;
  // #750 S4 §5.1. Present ONLY on a row whose null marginal the classifier
  // identified as an observation gap. Snake_case matches its neighbours on
  // this frozen legacy wire shape; the CLI's own JSON keeps camelCase.
  marginal_usd_withheld_cause?: string | null;
  five_hour_pct_at_cross: number | null;
  // #961. Present ONLY, and together, on a row whose five-hour reading a later
  // five-hour credit retired. The effective value is null when it is unproven.
  five_hour_pct_at_cross_retired?: true;
  effective_five_hour_pct_at_cross?: number | null;
}

// Spec §5.3 — 5h-block milestone row. Snake_case to match the envelope.
// Mirrors the CLI ``five-hour-breakdown --json`` milestone objects but
// with envelope-convention key names.
export interface FiveHourMilestone {
  percent_threshold: number;
  captured_at_utc: string;
  block_cost_usd: number;
  marginal_cost_usd: number | null;
  // The RAW value the milestone stored. Frozen: a weekly-clamped tick records a
  // reading no reader ever saw, and #834 S1 (#836) does not change what is
  // stored — only what is rendered. Do NOT render this.
  seven_day_pct_at_crossing: number | null;
  // #834 S1 (#836): the EFFECTIVE weekly value, joined from the
  // `weekly_usage_snapshots` row the milestone names. Additive and nullable, so
  // no envelope version moves. `null` means the referenced snapshot row is gone
  // — render the unavailable marker, NEVER `seven_day_pct_at_crossing`.
  // Optional because a pre-#836 server can publish a row without it.
  effective_seven_day_pct_at_crossing?: number | null;
  // Segment column (migration 006): ``0`` is the pre-credit / no-credit
  // sentinel; non-zero values reference a ``five_hour_reset_events.id``.
  // React's row key MUST include this to distinguish post-credit
  // threshold repeats from their pre-credit counterparts.
  reset_event_id: number;
}

// Snake_case to match the Python envelope; see CLAUDE.md re. snake/camel
// inconsistency between dashboard envelope and CLI --json (intentional).
export interface FiveHourBlockEnvelope {
  block_start_at: string;                    // ISO 8601 with offset
  // Window key threading from server-side ``_select_current_block_for_envelope``.
  // Used by analytics dispatches; optional for backward compat.
  five_hour_window_key?: number;
  // Claude: only when decorated; identifies the live weekly account's block.
  account_key?: string;
  seven_day_pct_at_block_start: number | null;
  seven_day_pct_delta_pp: number | null;     // null on crossed-reset or missing anchor
  crossed_seven_day_reset: boolean;
  // Spec §5.3 — in-place credit events for this block. Empty array when
  // no credits detected. Optional for backward compat with envelopes
  // that predate v1.7.x.
  credits?: FiveHourCredit[];
}

export interface FiveHourCredit {
  effective_reset_at_utc: string;
  prior_percent: number;
  post_percent: number;
  delta_pp: number;
}

// #661 S2 section 8: the presentation half of one withheld-figure cause.
// ADDITIVE beside the machine `code`, which is unchanged and stays the value
// a client keys on. A new client meeting an OLD server receives no
// presentation object at all and derives the short token from the code
// itself through `deriveShortFromCode` — degraded to no sentence, never to a
// blank, which matters because a dashboard tab can outlive a server restart
// through `execvp`.
export interface QuotaCausePresentation {
  code: string;
  short: string;
  long: string;
}

// #676: presentation for projection provenance, kept as a distinct semantic
// type even though its wire fields match cause presentation. A basis names a
// present figure's source; it is never a withholding cause.
export interface QuotaBasisPresentation {
  code: string;
  short: string;
  long: string;
}

// #661 S2 section 6.6: the DERIVED marker state. The active open regime has
// a confirmed predecessor, and the marker shows for the whole of that
// successor regime. Distinct from `meter_rate_changes`, which is the event
// HISTORY; this is whether the CURRENT regime is a successor.
export interface QuotaRateChangeState {
  active: boolean;
  effective_from: string | null;
  severity?: RateChangeSeverity | null;
  previous_units_per_point?: number | null;
  new_units_per_point?: number | null;
  // #688. The successor regime's own calibration status. Declared rather
  // than left undeclared because the TUI snapshot builder forwards the whole
  // `active_rate_change` dict into `forecast.quota.rate_change`, so the key
  // does reach this published surface, and an undeclared key that ships is
  // worse than a declared one that is unused.
  calibration_status?: string | null;
}

// #661 S2 section 10. Optional and additive: it sits under `forecast`
// because `ForecastEnvelope` is its semantic boundary, and it does NOT bump
// `source_schema_version`, which describes the provider-source bundles.
export interface ForecastQuotaEnvelope {
  // Which measurement produced `projection_pct`.
  basis: 'calibrated' | 'corrected-meter' | 'withheld' | null;
  // Optional for compatibility with a tab carrying an older server snapshot.
  basis_presentation?: QuotaBasisPresentation | null;
  projection_pct: number | null;
  right_censored: boolean;
  // Why the projection is WITHHELD. Null whenever one was published.
  code: string | null;
  code_presentation: QuotaCausePresentation | null;
  // Why the CALIBRATED basis was not reached — a different question, and a
  // surface that collapses the two says nothing when it falls back to the
  // meter. Null when the calibrated basis WAS reached.
  calibration_code: string | null;
  calibration_code_presentation: QuotaCausePresentation | null;
  // The interval a displayed reading denotes after the ceiling correction.
  // `hi` is null at a right-censored 100, which is unbounded above.
  corrected_interval: { lo: number; hi: number | null } | null;
  calibrated_consumption_pct: number | null;
  calibrated_consumption_interval: { lo: number; hi: number | null } | null;
  calibrated_headroom_pct: number | null;
  rate_change: QuotaRateChangeState | null;
  // The observed meter minus the modelled local quota, and nothing more. It
  // is a DIFFERENCE between two quantities and does not identify or estimate
  // usage from another machine; the modal states that sentence beside it.
  // Null unless both sides exist.
  observed_minus_modelled_pct: number | null;
}

export interface ForecastEnvelope {
  verdict: Verdict;
  week_avg_projection_pct: number | null;
  recent_24h_projection_pct: number | null;
  budget_100_per_day_usd: number | null;
  budget_90_per_day_usd: number | null;
  confidence: 'high' | 'low' | 'unknown';
  confidence_score: number;
  explain: unknown; // opaque ForecastOutput JSON blob; modal renders it
  // Optional because a server predating #661 S2 omits it entirely, and
  // nullable because "no forecast quota view" is a real state.
  quota?: ForecastQuotaEnvelope | null;
}

export interface TrendEnvelope {
  weeks: TrendRow[];           // 8 rows — panel sparkline
  spark_heights: number[];     // parallel to weeks[]
  history: TrendRow[];         // up to 12 rows — modal
  // ---- view-model unification additive scalar (Bundle 1) ----
  // 3-sample $/% mean over `weeks`. Null when fewer than 3 valid samples.
  avg_dollars_per_pct?: number | null;
  // ---- issue #59: TrendModal's 4-week-median-non-current scalar ----
  // Pre-computed in `build_trend_view` (sort the last 4 non-current
  // `dollar_per_pct` values, take the midpoint `(s[1]+s[2])/2`).
  // Null when fewer than 4 valid non-current samples. TrendModal.tsx
  // keeps a client-side fallback for envelopes that omit the field
  // (additive contract).
  history_median_dpp?: number | null;
}

export interface TrendRow {
  // Client-only provider attribution in All-mode trend compositions.
  source?: SourceName;
  label: string;
  // #750 S4 §3.1. The segment instant, canonical UTC ISO. `label` is
  // year-free and an in-place credit splits one week into cycles that can
  // render the same label, so the label alone is not a React key. Optional
  // and nullable: an older envelope served to a newer client degrades to
  // today's label keying rather than crashing.
  week_start_at?: string | null;
  used_pct: number | null;
  dollar_per_pct: number | null;
  delta: number | null;
  is_current: boolean;
  // S3 (#264): additive-optional weekly cost (USD). Present on both weeks[]
  // (panel sparkline) and history[] (modal); null when the week has no cost
  // row. The Trend modal's new Cost column reads it; the `?` tolerates older
  // envelopes that predate the field.
  cost_usd?: number | null;
  // Client-resolved labels for every account contributing to a pooled Codex
  // native weekly row. Omitted for Claude, focused, and undecorated rows.
  account_labels?: string[];
}

export interface SessionsEnvelope {
  total: number;
  sort_key: string;
  rows: SessionRow[];
}

export interface SessionRow {
  session_id: string;
  started_utc: string | null;
  duration_min: number;
  model: string;
  project: string;
  // Spec §4.1 — opaque project key for cross-nav routing. Non-null when
  // the row's project IS present in the projects envelope (server
  // guarantees the lookup will resolve); null when project_path is None
  // in the cache (e.g. session_files row not yet ingested). Null rows
  // render as plain text per the stopgap; non-null rows render as a
  // clickable button that dispatches OPEN_MODAL with projectKey set.
  project_key: string | null;
  cost_usd: number | null;
  // S3 (#264): additive-optional. `cache_hit_pct` is a plain number (never
  // gated) — the per-session cache-hit percentage. `title` is transcript
  // content — present only when the request's transcript gate is open, else
  // undefined/null (the Session cell renders a muted em-dash). Consumers
  // already guard null; the `?` tolerates fixture/older envelopes too.
  cache_hit_pct?: number | null;
  title?: string | null;
}

// ---- Projects panel + modal (spec §5.2) ------------------------------
//
// Mirrors `build_projects_view` in `bin/_lib_projects.py`. The envelope
// carries TWO sub-blocks: `current_week` (the live leaderboard the panel
// renders) and `trend` (the 12-week trend the modal renders). The
// per-project detail (sessions + model breakdown) is fetched lazily via
// GET /api/project/<key>?weeks=N and consumed as `ProjectDetail`.

export interface ProjectsCurrentWeekRow {
  key: string;
  bucket_path: string;
  cost_usd: number;
  // Null when the week's total cost is zero (attribution undefined).
  attributed_pct: number | null;
  sessions_count: number;
}

export interface ProjectsCurrentWeekEnvelope {
  week_label: string | null;
  week_start_date: string | null;
  week_start_at: string | null;
  total_cost_usd: number;
  rows: ProjectsCurrentWeekRow[];
}

export interface ProjectsTrendWeek {
  week_start_date: string;
  // #750 S4 §3.5. The segment instant, canonical UTC ISO. Optional and
  // nullable so an older envelope served to a newer client degrades to the
  // date rather than crashing. `week_start_date` is the SHARED billing-cycle
  // join key, so two cycles of a credited week carry one value for it and it
  // cannot be a React key.
  week_start_at?: string | null;
  week_label: string;
  total_cost_usd: number;
  total_pct: number | null;
}

export interface ProjectsTrendProject {
  key: string;
  bucket_path: string;
  // Parallel arrays — index i corresponds to `weeks[i]`.
  weekly_cost: number[];
  weekly_pct: (number | null)[];
  // Per-week distinct session counts / first / last activity within
  // each (project, week) bucket. The modal slices these to the active
  // window pill (1w / 4w / 8w / 12w) so the table's Sessions / First
  // seen / Last seen columns reflect that window (spec §3.4 + issue
  // #71's full fix). Nulls for first/last mean the project had no
  // activity in that week.
  sessions_per_week: number[];
  // Distinct sessions across each supported trailing window. Summing
  // sessions_per_week double-counts sessions that cross a reset boundary.
  // Optional for compatibility with stored/older envelopes.
  session_counts_by_window?: Partial<Record<'1' | '4' | '8' | '12', number>>;
  first_seen_per_week: (string | null)[];
  last_seen_per_week: (string | null)[];
}

export interface ProjectsTrendEnvelope {
  window_weeks: number;
  weeks: ProjectsTrendWeek[];
  projects: ProjectsTrendProject[];
}

export interface ProjectsEnvelope {
  current_week: ProjectsCurrentWeekEnvelope;
  trend: ProjectsTrendEnvelope;
}

// /api/project/<key>?weeks=N response — consumed by ProjectsModal (Task 5).
export interface ProjectDetailModelRow {
  model: string;
  cost_usd: number;
  sessions_count: number;
  tokens_input: number;
  tokens_output: number;
}

export interface ProjectDetailSessionRow {
  session_id: string;
  started_at: string;
  last_activity_at: string;
  primary_model: string;
  cost_usd: number;
}

export interface ProjectDetail {
  key: string;
  bucket_path: string;
  window_weeks: number;
  window_start_at: string;
  window_end_at: string;
  // Authoritative half-open bucket union. Reset shifts can make this
  // non-contiguous; start/end above remain the outer display span.
  window_intervals?: Array<{ start_at: string; end_at: string }>;
  window_cost_usd: number;
  window_attributed_pct: number | null;
  models: ProjectDetailModelRow[];
  sessions: ProjectDetailSessionRow[];
  models_total: number;
  sessions_total: number;
}

// /api/session/:id response — consumed by SessionModal.
export interface SessionDetailCostPerModel {
  model: string;
  cost_usd: number | null;
}

export interface SessionDetailModel {
  name: string;
}

export interface SessionDetail {
  session_id?: string | null;
  started_utc?: string | null;
  last_activity_utc?: string | null;
  duration_min?: number | null;
  cost_total_usd?: number | null;
  project_label?: string | null;
  project_path?: string | null;
  input_tokens?: number | null;
  output_tokens?: number | null;
  cache_creation_tokens?: number | null;
  cache_read_tokens?: number | null;
  cache_hit_pct?: number | null;
  models?: SessionDetailModel[];
  cost_per_model?: SessionDetailCostPerModel[];
  source_paths?: string[];
}

// ---- Weekly / Monthly panels (envelope §1.3) -------------------------

export type ChipKey = 'opus' | 'sonnet' | 'haiku' | 'fable' | 'other';  // #244 — fable joins as a dedicated family

export interface ModelCostRow {
  model: string;        // canonical model id, e.g. "claude-opus-4-5-20251101"
  display: string;      // chip-label-friendly, e.g. "opus-4-5"
  chip: ChipKey;
  cost_usd: number;
  cost_pct: number;     // 0..100
}

// Client-only preservation of Codex's native inclusive-input vocabulary.
// The legacy PeriodRow counters remain for provider-neutral aggregation, while
// provider-owned detail surfaces render these five source-native fields.
export interface CodexNativeTokens {
  input_tokens: number;
  cached_input_tokens: number;
  output_tokens: number;
  reasoning_output_tokens: number;
  total_tokens: number;
}

export interface PeriodRow {
  // Client-only provider attribution for source-composed period views. The
  // server's canonical rows omit it; presentation adapters stamp it before
  // independent quota rows reach All-mode UI.
  source?: DashboardSelection;
  // The money and token fields are null only on an Antigravity row, where null
  // is unknown and never zero (#1146).
  label: string;                       // "04-23" | "2026-04"
  cost_usd: number | null;
  total_tokens: number | null;
  input_tokens: number | null;
  output_tokens: number | null;
  cache_creation_tokens: number | null;
  cache_read_tokens: number | null;
  used_pct: number | null;             // weekly: snapshot value; monthly: null
  dollar_per_pct: number | null;       // weekly only
  delta_cost_pct: number | null;
  is_current: boolean;
  models: ModelCostRow[];
  week_start_at?: string;              // weekly only
  week_end_at?: string;                // weekly only
  cache_hit_pct?: number | null;       // v2.3 — populated by daily variant only for v1
  codex_tokens?: CodexNativeTokens;
  account_labels?: string[];
  /** The wire row behind an Antigravity row: its call counts and its models,
   *  priced or not. `models` above holds only the ones with a cost. */
  antigravity?: AntigravityRow;
  /** The wire row behind an Antigravity quota week (#1267), and the name of the
   *  weekly limit it belongs to. `antigravity` above is absent when the week's
   *  figures are withheld. */
  week?: AntigravityWeekRow;
  limit_label?: string;
  /** Something this row covers is not in its cost. */
  cost_partial?: boolean;
}

export interface WeeklyEnvelope {
  rows: PeriodRow[];                  // 12 newest-first
  // ---- view-model unification additive scalars (Bundle 1) ----
  total_cost_usd?: number;
  total_tokens?:   number;
}
export interface MonthlyEnvelope {
  rows: PeriodRow[];                  // 12 newest-first
  // ---- view-model unification additive scalars (Bundle 1) ----
  total_cost_usd?: number;
  total_tokens?:   number;
}

// ---- Blocks panel (envelope §1.3) ------------------------------------

export type BlockAnchor = 'recorded' | 'heuristic';
export type BlockFactsSource = 'computed' | 'retained';

// #876 — how much of its window a RETAINED block's cost covers: every request
// through the window's end, or only those up to the last usage reading.
// Null on a computed block; absent on a server that predates it.
export interface BlockCostCoverage {
  cost_basis?: 'windowEnd' | 'lastObservation' | null;
  last_observed_at?: string | null;   // ISO-8601, the block's last usage reading
}

export interface BlocksPanelRow extends BlockCostCoverage {
  start_at: string;            // ISO-8601 UTC
  end_at:   string;            // ISO-8601 UTC, start_at + 5h
  anchor:   BlockAnchor;       // 'recorded' = real reset; 'heuristic' = floor-to-hour
  is_active: boolean;          // now_utc < end_at AND entries_count > 0
  cost_usd: number;
  models:   ModelCostRow[];    // sorted desc by cost
  label:    string;            // pre-formatted "HH:MM MMM DD" in local tz
  // The server stamps this when the displayed totals came from an
  // unambiguous journal-retained closed block. Optional for older envelopes;
  // the presentation adapter treats absence as computed.
  facts_source?: BlockFactsSource;
}

export interface BlocksEnvelope {
  rows: BlocksPanelRow[];
  // ---- view-model unification additive scalars (issue #56) ----
  total_cost_usd?: number;
  total_tokens?:   number;
}

// /api/block/:start_at response — consumed by BlockModal.
export interface BlockDetailSample {
  t:   string;   // ISO-8601 UTC of the entry
  cum: number;   // running cumulative cost in USD
}

export interface BlockDetailBurnRate {
  tokens_per_minute: number;
  cost_per_hour: number;
}

export interface BlockDetailProjection {
  total_tokens: number;
  total_cost_usd: number;
  remaining_minutes: number;
}

export interface BlockDetail extends BlockCostCoverage {
  start_at:      string;
  end_at:        string;
  actual_end_at: string | null;
  anchor:        BlockAnchor;
  is_active:     boolean;
  label:         string;
  entries_count: number;

  cost_usd:               number;
  total_tokens:           number;
  input_tokens:           number;
  output_tokens:          number;
  cache_creation_tokens:  number;
  cache_read_tokens:      number;
  cache_hit_pct:          number | null;

  // Which body of evidence the headline figures above came from. A frozen
  // closed block reports the facts retained at its close; every other block is
  // computed from the entries it owns right now. `samples` is always computed,
  // so on a retained block the two can disagree (#769 S2).
  facts_source: 'computed' | 'retained';

  models:     ModelCostRow[];
  burn_rate:  BlockDetailBurnRate | null;
  projection: BlockDetailProjection | null;
  samples:    BlockDetailSample[];
}

// ---- Daily panel (envelope §1.3) -------------------------------------

export interface DailyPanelRow {
  // Client-only provider attribution/native counters for source-aware details.
  source?: DashboardSelection;
  date:             string;    // local-tz YYYY-MM-DD
  label:            string;    // "MM-DD" — pre-formatted, mirrors Weekly idiom
  cost_usd:         number | null;
  is_today:         boolean;
  intensity_bucket: number;    // 0..5 — server-computed quintile bucket
  models:           ModelCostRow[];   // for tooltip text; not rendered as a bar
  // ---- v2.3 additions: Daily modal token + cache rollup ----
  input_tokens:          number | null;
  output_tokens:         number | null;
  cache_creation_tokens: number | null;
  cache_read_tokens:     number | null;
  total_tokens:          number | null;
  cache_hit_pct:         number | null;
  codex_tokens?: CodexNativeTokens;
  // #1146 — see `PeriodRow`. `cost_partial` marks a sum with an unknown part.
  antigravity?: AntigravityRow;
  cost_partial?: boolean;
}

export interface DailyEnvelope {
  rows:                DailyPanelRow[];
  quantile_thresholds: number[];      // length 5 when any non-zero day; [] otherwise.
                                      // Duplicates intentional — do NOT dedup.
  peak:                { date: string; cost_usd: number } | null;
  // ---- view-model unification additive scalars (Bundle 1) ----
  // Pre-computed gap-free total over `build_daily_view`'s rows; lets
  // DailyPanel.tsx swap its `rows.reduce(...)` for a single read.
  total_cost_usd?:     number;
  total_tokens?:       number;
}

// ======================================================================
// #294 S5 — source-aware dashboard read model (the S4 `sources` bundle)
// ======================================================================
//
// These types mirror the S4 snake_case wire contract, transcribed field-by-
// field from the Python builders (source of truth — NOT guessed):
//   - bin/_lib_dashboard_sources.py   — SourceDashboardState / bundle / all-compose
//   - bin/_cctally_dashboard_sources.py — build_codex_source_state + wire helpers
//   - bin/_cctally_tui.py::_tui_project_claude_source_data — Claude projection
//   - bin/_cctally_dashboard_envelope.py::_source_state_to_wire — the serializer
//
// Consumers tolerate unknown keys per the additive-evolution rule: unknown
// capability keys, unknown capability statuses, and unknown warning codes must
// degrade gracefully (generic labels), never crash. Do NOT treat these as
// exhaustive where the wire is additive.

// Defined once, in the provider vocabulary; the older names stay exported here.
export type { SourceName };
export type DashboardSelection = SourceSelection;
export type SourceAvailability = 'ok' | 'empty' | 'partial' | 'unavailable';
export type SourceFreshness = 'fresh' | 'stale';
export type SourceFreshnessDomain = 'hero' | 'quota' | 'sessions';
export type SourceDomainFreshness = Readonly<
  Record<SourceFreshnessDomain, SourceFreshness>
>;
export type CapabilityStatus =
  | 'supported'
  | 'derived'
  | 'unavailable'
  | 'deferred'
  | 'not_applicable';

// Per-capability support record. `status` is one of the five literals above,
// but an unknown status arriving on the wire must degrade generically, not
// throw — consumers read `status` as a plain string when gating.
export interface CapabilityRecord {
  status: CapabilityStatus;
  semantics?: string;
}

export interface SourceWarning {
  code: string;
  message: string;
  domain?: string;
}

// One atomically-published provider read model. `TData` is the provider's own
// `data` payload (ClaudeSourceData | CodexSourceData | AllSourceData); it is
// null before the first coherent generation (unavailable / hydrating).
// #834 S2 (#828, #829) — the typed Codex metadata-health result.
//
// `unknown` is CLIENT-ONLY and is what every absent, null or unrecognized
// value normalizes to. The server publishes three states; a pre-v12 payload
// publishes no field at all, and a v12 payload publishes null on a provider
// that describes no Codex metadata. None of those is a statement that
// attribution is complete, so none of them may read as `healthy`.
export type MetadataHealthState =
  | 'healthy'
  | 'malformed_row_partial'
  | 'transient_read_failure'
  | 'unknown';

export interface MetadataHealth {
  state: MetadataHealthState;
  incomplete_rows: number | null;
  retryable: boolean;
}

export const METADATA_HEALTH_UNKNOWN: MetadataHealth = Object.freeze({
  state: 'unknown',
  incomplete_rows: null,
  retryable: false,
});

const METADATA_HEALTH_SERVER_STATES: ReadonlySet<string> = new Set([
  'healthy', 'malformed_row_partial', 'transient_read_failure',
]);

/**
 * Turn whatever a payload carried into one typed result.
 *
 * ONE function, exported once, called by both transports. Two copies of this
 * normalization is the shape in which one of them stops matching the other,
 * and the two transports deliver to the same store.
 *
 * A state this bundle does not know becomes `unknown` rather than passing
 * through: a future server could add a fourth state, this bundle cannot render
 * it, and rendering it as healthy is the one unrecoverable mistake.
 */
export function normalizeMetadataHealth(value: unknown): MetadataHealth {
  if (value == null || typeof value !== 'object' || Array.isArray(value)) {
    return METADATA_HEALTH_UNKNOWN;
  }
  const record = value as Record<string, unknown>;
  const state = record.state;
  if (typeof state !== 'string' || !METADATA_HEALTH_SERVER_STATES.has(state)) {
    return METADATA_HEALTH_UNKNOWN;
  }
  const rows = record.incomplete_rows;
  return {
    state: state as MetadataHealthState,
    incomplete_rows: typeof rows === 'number' && Number.isFinite(rows)
      ? rows
      : null,
    retryable: record.retryable === true,
  };
}

/**
 * Fill `metadata_health` on every source entry of one freshly-parsed envelope.
 *
 * Mutates in place and returns the same object. The caller has just parsed it
 * from the wire and nothing else holds a reference yet, and cloning a whole
 * dashboard envelope to set three fields would be a real cost on every frame.
 */
export function normalizeEnvelopeMetadataHealth<T extends Envelope>(
  envelope: T,
): T {
  const sources = envelope.sources as
    | Record<string, { metadata_health?: MetadataHealth | null }>
    | undefined;
  if (sources == null || typeof sources !== 'object') return envelope;
  for (const entry of Object.values(sources)) {
    if (entry == null || typeof entry !== 'object') continue;
    entry.metadata_health = normalizeMetadataHealth(entry.metadata_health);
  }
  return envelope;
}

export interface SourceEntry<TData> {
  availability: SourceAvailability;
  freshness: SourceFreshness;
  // Additive in #396. Older in-memory states/envelopes omit this map, so every
  // consumer must resolve it through sourceDomainFreshness rather than reading
  // the optional field directly.
  domain_freshness?: SourceDomainFreshness;
  warnings: SourceWarning[];
  data_version: string;
  last_success_at: string | null;
  capabilities: Record<string, CapabilityRecord>;
  data: TData | null;
  // #834 S2 (#828, #829). Declared optional because the WIRE may omit it — a
  // pre-v12 server does — but every entry that reaches the store has been
  // through `normalizeEnvelopeMetadataHealth`, so a consumer reading it there
  // always finds a typed object. Never read it as healthy when absent.
  metadata_health?: MetadataHealth | null;
}

// ---- Codex provider vocabulary (build_codex_source_state) -------------

// Freshness inside a quota history/active row carries the physical-evidence
// state, which has MORE states than the top-level SourceFreshness (it can be
// 'future'/'unavailable' too). Kept as its own union so those extra states
// don't leak into SourceFreshness.
export type QuotaEvidenceFreshness = 'fresh' | 'stale' | 'future' | 'unavailable';
export type QuotaForecastStatus =
  | 'ok'
  | 'insufficient-history'
  | 'unavailable'
  | 'stale'
  | 'future';

export interface CodexQuotaForecast {
  status: QuotaForecastStatus;
  current_percent: number | null;
  rate_percent_per_hour: number | null;
  projected_percent: number | null;
  resets_at: string | null;
  remaining_seconds: number | null;
  sample_count: number;
  sample_span_seconds: number | null;
  confidence: 'high' | 'medium' | 'low' | null;
}

// A currently-active quota window (`quota.summary.active` + also surfaced in
// `hero.quota.active`). Carries the opaque `key`, percentages, reset, and
// freshness — but NO label/duration (those live on the matching history row,
// joined by `(account_key, key)` when decorated and bare `key` otherwise).
export interface CodexQuotaActiveRow {
  key: string;
  current_percent: number;
  /**
   * #429 — evidence recency: the newest PHYSICAL observation for this quota
   * identity, the same one that produced `freshness` and `stale_after_seconds`.
   * NOT the interpreted baseline, which is a value axis and belongs to
   * `current_percent`.
   */
  captured_at: string;
  resets_at: string;
  freshness: QuotaEvidenceFreshness;
  stale_after_seconds: number | null;
  /**
   * #429 — the owning account. Emitted only under decoration (>1 REAL
   * account), matching its `quota.histories` sibling, so a <=1-real-account
   * install stays byte-identical. Consumers must treat it as optional.
   */
  account_key?: string;
  /** #1222 — copied from the winner's `quota.histories` row; see there. */
  current_weekly?: true;
}

export interface CodexQuotaSummary {
  window_count: number;
  active_window_count: number;
  latest_percent: number | null;
  freshness: QuotaEvidenceFreshness;
  active: CodexQuotaActiveRow[];
}

// A retained quota history row — carries the `label` + `window_minutes` that the
// §6.1 join attaches to active rows by scoped identity under decoration and by
// bare `key` otherwise.
export interface CodexQuotaHistoryRow {
  key: string;
  source: 'codex';
  /** Present only on windows outside account-level standard quota (#373). */
  model_scoped?: true;
  /**
   * #416 — the owning account, snake_case to match its `quota.blocks` sibling.
   * Emitted only under decoration (>1 REAL account), so consumers must treat it
   * as omitted-when-not-applicable rather than assuming it is present.
   */
  account_key?: string;
  /**
   * #1222 — marks the row of the resolved weekly cycle when another history row
   * of the scope, live or closed, shares its `key`. Omitted otherwise.
   */
  current_weekly?: true;
  label: string;
  observed_slot: number;
  window_minutes: number | null;
  current_percent: number | null;
  captured_at: string | null;
  freshness: QuotaEvidenceFreshness;
  stale_after_seconds: number | null;
  forecast: CodexQuotaForecast;
}

// A quota milestone row arrives from TWO producers. The canonical durable
// projection carries the six token/percent fields below; the observation-derived
// FALLBACK row carries only `key`/`source`/`block_key`/`quota_key`/
// `window_minutes`/`resets_at`/`percent`/`captured_at`/`cumulative_usd`/
// `marginal_usd`. Every one of the six is therefore optional — never assume
// `total_tokens` or `five_hour_percent` exists.
export interface CodexQuotaMilestoneRow {
  key: string;
  source: 'codex';
  block_key: string;
  quota_key?: string;
  window_minutes?: number;
  resets_at?: string;
  percent: number;
  captured_at: string;
  cumulative_usd?: number;
  marginal_usd?: number;
  input_tokens?: number;
  cached_input_tokens?: number;
  output_tokens?: number;
  reasoning_output_tokens?: number;
  total_tokens?: number;
  five_hour_percent?: number | null;
}

// A durable quota-window block (`data.quota.blocks`, from _quota_wire). Distinct
// `block:` key namespace — the §6.1 quota-history join does NOT apply here.
/** #1074 — a model's separate limit over the same 5-hour window. */
export interface CodexBlockModelPool {
  model_pool: string;
  current_percent: number | null;
}

/**
 * #1074 — what a Codex block row and its detail say about the limits holding
 * the window. Each field is omitted where it does not apply, and by a server
 * older than v14.
 */
export interface CodexBlockPoolFields {
  /** The window is `model_pool`'s limit only: its percentage is not account usage. */
  model_scoped?: true;
  model_pool?: string;
  /** The other model limits that share the window, sorted by name. */
  model_pools?: CodexBlockModelPool[];
}

export interface CodexQuotaBlockRow extends CodexBlockPoolFields {
  key: string;
  source: 'codex';
  /** #416 — the owning account; decoration-only, so treat as optional. */
  account_key?: string;
  label: string;
  window_minutes: number;
  start_at: string;
  end_at: string;
  resets_at: string;
  current_percent: number | null;
  orphaned: boolean;
  is_active: boolean;
  cost_usd: number;
  model_breakdowns: CodexModelBreakdown[];
}

export interface CodexQuotaDomain {
  summary: CodexQuotaSummary;
  histories: CodexQuotaHistoryRow[];
  milestones: CodexQuotaMilestoneRow[];
  blocks: CodexQuotaBlockRow[];
  // Hero-modal historical-cycle navigation index (spec §3). Newest-first
  // per-cycle entries the Codex week chip steps through; additive/optional.
  // Detail rows fetched via GET /api/milestones/codex/week/<key>.
  cycle_index?: WeekIndexEntry[];
  /**
   * #1222 — the history `key` of the weekly window the server resolved for this
   * scope, or `null` when it resolved none of the live ones. Omitted when no
   * weekly window is live or the only live one resolved, on a decorated parent,
   * and by older servers. Read it through `codexCurrentWeekly` only.
   */
  current_weekly_key?: string | null;
}

export interface CodexBudgetPace {
  daily_usd: number | null;
  projected_low_usd: number | null;
  projected_high_usd: number | null;
  week_avg_projection_usd: number | null;
}

// The live configured-budget status (_configured_codex_budget_status). Uses the
// existing ok/warn/over verdict vocabulary — NOT the Verdict alias (which is
// ok/cap/capped for the Claude weekly ceiling).
export interface CodexBudgetStatus {
  period: string;
  budget_usd: number;
  spent_usd: number;
  remaining_usd: number;
  consumption_pct: number;
  verdict: 'ok' | 'warn' | 'over';
  low_confidence: boolean;
  window_start_at: string;
  window_end_at: string;
  recent_24h_usd: number;
  alert_thresholds: number[];
  pace: CodexBudgetPace;
}

// Durable budget-milestone history row (_budget_wire) — alert history, distinct
// from the live `status` above.
export interface CodexBudgetMilestoneRow {
  period_start_at: string;
  period: string;
  threshold: number;
  budget_usd: number;
  spent_usd: number;
  consumption_pct: number;
  /** #416 — owning account, or the vendor-wide `*` sentinel. Decoration-only. */
  account_key?: string;
}

export interface CodexProjectedBudgetRow {
  period: string;
  threshold: number;
  projected_value: number;
  denominator: number;
  crossed_at: string | null;
  alerted_at: string | null;
  /** #416 — owning account, or the vendor-wide `*` sentinel. Decoration-only. */
  account_key?: string;
}

// #556 S5 §3.3 — the SAME object both providers publish, so one component
// renders either. `CodexBudgetStatus` predates this session and keeps its name;
// this alias is what non-Codex code should refer to.
export type ProviderBudgetStatus = CodexBudgetStatus;

// #556 S5 §3.5 / #586 — the dispositions the server can express. The client must
// be able to tell them apart, because rendering "No budget set." to a user who
// has one set is a lie.
//
// These unions are closed for SERVER GENERATION AND TESTS ONLY. The client must
// accept an unrecognised string and render generic copy, with a required
// fallback branch — S2's closed-for-the-server, open-for-the-client rule, and
// the reason its four-arm declaration had to collapse to two.
export type BudgetUnavailableReason =
  | 'period_unresolved'
  | 'budget_compute_failed';

export type BudgetNotConfiguredDisposition =
  | 'provider_budget_unset'
  | 'account_budgets_only'
  | 'account_budget_unset';

// Every client-facing position below is a BARE `string`, not the union. This is
// S2's shape for the same rule (`CombinedUnavailableCause.code`, `:1663`), and
// it is deliberate: `BudgetUnavailableReason | string` collapses to `string` in
// TypeScript anyway, so it reads as a closed union while providing none of the
// completion or exhaustiveness a real one would. A bare `string` plus the named
// union above states honestly that the server's set is authoritative and the
// client must tolerate a code it has never seen.

/** The `{code, message, provider}` sibling, following S1's `combined_unavailable`. */
export interface BudgetStatusUnavailable {
  /** One of `BudgetUnavailableReason`, or a code a newer server added. */
  code: string;
  message: string;
  provider: 'claude' | 'codex';
  /**
   * #556 S5 §4.6 / Unit 2 review F5 — what the user CONFIGURED, so an
   * unavailable state can state the amount and name the window as unresolved
   * rather than printing a bare code. Both are optional: a server that has
   * nothing to state omits them, and Codex does not send them today.
   */
  budget_usd?: number;
  period?: string;
}

export interface BudgetNotConfigured {
  /** One of `BudgetNotConfiguredDisposition`, or a newer server's addition. */
  disposition: string;
  /** #586 — focused Codex account whose per-account budget is unset. */
  account_key?: string;
  /** #586 — existing map entries the replacement-style CLI set must preserve. */
  configured_accounts?: Record<string, number>;
}

// The adapted presentation `presentationBudgetComposition` produces.
export type BudgetPresentation =
  | { state: 'configured'; status: ProviderBudgetStatus }
  | {
      state: 'not_configured';
      disposition: string;
      accountKey?: string;
      configuredAccounts?: Record<string, number>;
    }
  // `unavailable` carries the WHOLE server object rather than a copy of its
  // code, because §4.6 renders three of its fields — the human `message`, the
  // configured `budget_usd` and the configured `period`. `reason` stays as the
  // code so every caller keeps one short name for the branch it switches on.
  | { state: 'unavailable'; reason: string; unavailable: BudgetStatusUnavailable };

export interface CodexBudgetDomain {
  // ONE documented asymmetry (#556 S5 §3.3). Codex's enclosing domain always
  // emits `"status": <object|null>`, so the key is required and nullable here;
  // Claude OMITS the key entirely when there is nothing to publish, which is
  // what keeps its normal payload byte-identical. Normalising Codex would be a
  // wire change outside S5's scope, so both are typed honestly and the client
  // maps an absent key and a null value to the same presentation state.
  status: ProviderBudgetStatus | null;
  /** #556 S5 §3.5 — present only when a configured computation failed. */
  status_unavailable?: BudgetStatusUnavailable;
  /**
   * #556 S5 / #586 — names either the vendor-wide read of a per-account-only
   * configuration or a focused account whose own budget is unset. Codex still
   * emits `status: null` beside it, which is the asymmetry documented above.
   */
  not_configured?: BudgetNotConfigured;
  milestones: CodexBudgetMilestoneRow[];
  projected: CodexProjectedBudgetRow[];
}

// Codex hero counters — the five native token counters + cost, the quota
// summary, the configured budget, and the alert count.
export interface CodexCycle {
  window_minutes: number;
  start_at: string;
  resets_at: string;
}

// #564 — the exact window a fallback card's totals cover. `startAt` is the
// semantic start (`now` minus one native cycle width, clamped to the accounting
// range) and `endAt` is `now`, never the server's `+1us` SQL bound. Copy that
// names a span must be derived from these bounds, because the clamp can make
// the real span shorter than a full cycle.
export interface SpendWindow {
  kind: 'trailing-cycle' | 'subscription-week';
  startAt: string;
  endAt: string;
}

// #341 Task 4 — one per-account hero card. Emitted (conditional, R8) only when
// the provider has >1 REAL account, so a <=1-real-account install never sees it.
export interface AccountCard {
  accountKey: string;
  label: string;
  plan: string | null;
  active: boolean;
  weeklyPercent: number | null;
  fiveHourPercent: number | null;
  resetsAt: string | null;
  spendUsd: number;
  inputTokens: number;
  cachedInputTokens: number;
  outputTokens: number;
  reasoningOutputTokens: number;
  totalTokens: number;
  // Additive and omitted while fresh. This is per-account evidence; the
  // aggregate hero's cycle_freshness cannot describe a stale sibling.
  cycleFreshness?: 'stale';
  // Present + true only for the reserved unattributed bucket (renders dimmed,
  // totals only, no live bars).
  unattributed?: boolean;
  // #564 — additive, and present only when this card's totals came from the
  // bounded fallback rather than from a live cycle. Never infer that from
  // `resetsAt == null`: the sentinel, an expired boundary, an unresolved
  // observation and a within-account conflict all produce a null reset, and
  // only the server knows which of them was totalled over this window.
  spendWindow?: SpendWindow;
}

// #341 Task 4 — the per-account hero cycle boundary (one per account with a
// live weekly cycle). Conditional on decoration, like `AccountCard`.
export interface AccountHeroCycle {
  accountKey: string;
  window_minutes: number;
  start_at: string;
  resets_at: string;
  used_percent: number | null;
  cost_usd: number;
  total_tokens: number;
}

export interface CodexHero {
  // These accounting values are null only when Codex has visible accounting
  // but no coherent active 10,080-minute native reset boundary. Consumers must
  // render that failure explicitly rather than formatting a misleading zero.
  cost_usd: number | null;
  input_tokens: number | null;
  cached_input_tokens: number | null;
  output_tokens: number | null;
  reasoning_output_tokens: number | null;
  total_tokens: number | null;
  cycle: CodexCycle | null;
  // #350 — ADDITIVE and OMITTED while the cycle is fresh (never emitted as
  // `"fresh"`), which is what keeps existing envelope goldens byte-identical.
  // Drives disclosure only; it must never gate whether the hero renders. Codex
  // has no background quota poll, so an idle weekly observation goes stale
  // after one hour while its spend, tokens and cycle bounds stay correct.
  cycle_freshness?: 'stale';
  // #769 S6 / #753 — ADDITIVE and OMITTED on the healthy path, which keeps the
  // coherent generation's payload byte-identical. `updating` means the figures
  // beside it are the last COHERENT ones and the quota projection is
  // reconciling; the server has republished a retained cohort and the values
  // above are real, so the client must render them with a quiet marker rather
  // than blank them (D4). `pending` means this server process has never
  // published a coherent hero, and the client renders an explicit Pending
  // state rather than an em dash that reads as no spend (D5).
  update_state?: 'updating' | 'pending';
  quota: CodexQuotaSummary;
  budget: CodexBudgetStatus | null;
  alerts: { count: number };
  // #341 Task 4 — conditional (R8): one cycle per account when decorated.
  cycles?: AccountHeroCycle[];
}

export interface CodexPeriodBucket {
  label: string;
  cost_usd: number;
  input_tokens: number;
  cached_input_tokens: number;
  output_tokens: number;
  reasoning_output_tokens: number;
  total_tokens: number;
  models: string[];
  model_breakdowns?: CodexModelBreakdown[];
  start_at?: string;
  end_at?: string;
  used_pct?: number | null;
  dollar_per_pct?: number | null;
  // #424: additive, decoration-gated ownership axis for pooled weekly rows.
  account_keys?: string[];
}

export interface CodexPeriodView {
  rows: CodexPeriodBucket[];
  total_cost_usd: number;
  total_tokens: number;
  display_tz: string;
}

export interface CodexPeriodsDomain {
  daily: CodexPeriodView;
  monthly: CodexPeriodView;
  weekly: CodexPeriodView;
}

export interface CodexSessionRow {
  key: string;
  source: 'codex';
  label?: string | null;
  project?: string | null;
  project_key?: string | null;
  started_at?: string | null;
  duration_min?: number | null;
  last_activity: string;
  cost_usd: number;
  input_tokens: number;
  cached_input_tokens: number;
  output_tokens: number;
  reasoning_output_tokens: number;
  total_tokens: number;
  models: string[];
}

export interface CodexSessionsDomain {
  rows: CodexSessionRow[];
  total_sessions: number;
  total_cost_usd: number;
  total_tokens: number;
}

export interface CodexProjectRow {
  key: string;
  source: 'codex';
  label: string;
  session_count: number;
  first_seen: string;
  last_seen: string;
  cost_usd: number;
  input_tokens: number;
  cached_input_tokens: number;
  output_tokens: number;
  reasoning_output_tokens: number;
  total_tokens: number;
}

export interface CodexProjectsDomain {
  rows: CodexProjectRow[];
  total_cost_usd: number;
  total_tokens: number;
}

// Codex source-owned alert rows (_alerts_wire) — a discriminated union on
// `axis`. The heterogeneous toast-pipeline `SourceAlertRow` union that spans
// Claude+Codex lands in Stage 2 (§6.7); these are the Codex `data.alerts.rows`.
// #416 — every Codex alert row gains `account_key` UNDER DECORATION only, and
// the reserved `*` value means VENDOR-WIDE (a crossing not attributable to one
// account). A vendor-wide row stays visible under account focus and must be
// LABELLED as vendor-wide — never hidden, never attributed to the focused
// account. Undecorated installs omit the field entirely.
export const VENDOR_WIDE_ACCOUNT = '*';

export interface CodexBudgetAlertRow {
  key: string;
  source: 'codex';
  axis: 'codex_budget';
  period: string;
  threshold: number;
  value: number;
  created_at: string;
  /** #556 S3 §2.8 — canonical firing instant, v7+. Optional for pre-v7,
   *  where `created_at` is the only instant a Codex alert row carried. */
  alerted_at?: string;
  account_key?: string;
  accountKey?: string;
  accountLabel?: string;
}
export interface CodexProjectedAlertRow {
  key: string;
  source: 'codex';
  axis: 'projected';
  period: string;
  threshold: number;
  value: number;
  created_at: string;
  /** #556 S3 §2.8 — canonical firing instant, v7+. Optional for pre-v7,
   *  where `created_at` is the only instant a Codex alert row carried. */
  alerted_at?: string;
  account_key?: string;
  accountKey?: string;
  accountLabel?: string;
}
export interface CodexQuotaAlertRow {
  key: string;
  source: 'codex';
  axis: 'quota';
  threshold: number;
  severity: string;
  created_at: string;
  /** #556 S3 §2.8 — canonical firing instant, v7+. Optional for pre-v7,
   *  where `created_at` is the only instant a Codex alert row carried. */
  alerted_at?: string;
  account_key?: string;
  accountKey?: string;
  accountLabel?: string;
}
export type CodexAlertRow =
  | CodexBudgetAlertRow
  | CodexProjectedAlertRow
  | CodexQuotaAlertRow;

export interface CodexAlertsDomain {
  rows: CodexAlertRow[];
  actual_thresholds?: number[];
  projected_thresholds?: number[];
}

// #416 §5.3 — ONE per-account child of the merged Codex read model. It mirrors
// the parent's own key shape exactly, so the client selector can hand back a
// structurally identical object for "All accounts" (the parent) and for a
// focused account (its child) without reconstructing anything.
//
// snake_case throughout, including `is_empty` — unlike the camelCase
// `accounts[]` cards and the mixed `hero.cycles[]`. That mix is deliberate and
// matches the shipped #341 surfaces; do not "normalise" it.
//
// `is_empty` is the explicit empty state: an account with neither accounting
// rows nor quota evidence. It renders blank, NEVER the previous account's
// numbers — the literal symptom this epic exists to fix.
export interface CodexAccountScope {
  is_empty: boolean;
  periods: CodexPeriodsDomain;
  sessions: CodexSessionsDomain;
  projects: CodexProjectsDomain;
  cache_report?: CacheReportEnvelope | null;
  budget: CodexBudgetDomain;
  quota: CodexQuotaDomain;
  alerts: CodexAlertsDomain;
}

// public #5 — the hook's budgeted Codex ingest leg has a wall-clock ceiling, so
// it can leave rollouts unread for the next tick. This says how much, so the UI
// can render "history still loading" without recomputing the judgement.
//
// ABSENT means nothing is owed; it is never emitted as a zero-valued object, so
// the normal payload stays byte-identical. It deliberately does NOT ride on
// `availability` or `freshness`, which a long and explicitly non-exhaustive list
// of gates reads.
export interface CodexIngestBacklog {
  files: number;
  bytes: number;
  since: string | null;
}

export interface CodexSourceData {
  hero: CodexHero;
  periods: CodexPeriodsDomain;
  sessions: CodexSessionsDomain;
  quota: CodexQuotaDomain;
  budget: CodexBudgetDomain;
  projects: CodexProjectsDomain;
  alerts: CodexAlertsDomain;
  cache_report?: CacheReportEnvelope | null;
  // public #5 — additive, OMITTED when the backlog is zero. Branch on PRESENCE.
  ingest_backlog?: CodexIngestBacklog;
  // #341 Task 4 — conditional (R8): one card per account (real + the
  // unattributed bucket when non-empty). Absent for a <=1-real-account source.
  accounts?: AccountCard[];
  // #416 §5.3 — the per-account CHILDREN, `{account_key: child}`. Present ONLY
  // under decoration (>1 REAL account): at <=1 real account the key is ABSENT,
  // not empty, so consumers must branch on PRESENCE.
  //
  // Two asymmetries the client must respect:
  //   * The map may hold keys with NO `accounts[]` card — data-only residuals
  //     from registry drift. They are NOT chip-selectable: iterate `accounts[]`
  //     for chips, this map for lookup.
  //   * Every `accounts[]` card key DOES resolve to a scope (an evidence-less
  //     account gets `is_empty: true`, never a missing key), so a missing child
  //     is drift — and must never fall back to the parent.
  account_scopes?: Record<string, CodexAccountScope>;
}

// ---- Claude provider projection (_tui_project_claude_source_data) -----
//
// The Claude source data is the legacy dashboard envelope's already-rendered
// values re-placed under the S4 source contract, with native route identities
// replaced by opaque provider-qualified resource keys. Blobs that are direct
// copies of legacy envelope objects reuse the legacy interfaces above.

// A Claude session source row = the legacy SessionRow minus its raw
// `session_id`/`project_key` identities, plus the opaque `key` + `source`.
export interface ClaudeSessionSourceRow {
  key: string;
  source: 'claude';
  started_utc: string | null;
  duration_min: number;
  model: string;
  project: string;
  project_key?: string | null;
  cost_usd: number | null;
  cache_hit_pct?: number | null;
  title?: string | null;
}

// A Claude project source row = the legacy projects current-week/trend row
// minus its raw `bucket_path`, plus the opaque `key` + `source`.
export interface ClaudeProjectSourceRow {
  key: string;
  source: 'claude';
  cost_usd?: number;
  attributed_pct?: number | null;
  sessions_count?: number;
  // trend rows carry the parallel weekly arrays instead
  weekly_cost?: number[];
  weekly_pct?: (number | null)[];
  sessions_per_week?: number[];
  first_seen_per_week?: (string | null)[];
  last_seen_per_week?: (string | null)[];
}

export interface ClaudeHero {
  cost_usd: number;
  total_tokens: number;
  header: HeaderEnvelope | null;
  current_week: CurrentWeekEnvelope | null;
  forecast: ForecastEnvelope | null;
  trend: TrendEnvelope | null;
}

export interface ClaudePeriodsDomain {
  daily: DailyEnvelope;
  monthly: MonthlyEnvelope;
  weekly: WeeklyEnvelope;
  // #556 S2 §6.3a — the All Daily outcome owns its COMPLETE canonical row
  // shape: thirty contiguous calendar days, gap-filled, `is_today` and
  // intensity materialised, emitted even when Claude is empty. The All
  // presentation must not consult `env.daily.rows` for shape, because a day
  // rollover rebuilds that panel while a retained bundle keeps the rows the
  // retained range describes, and reshaping one against the other would put
  // rows on screen that the published range does not cover.
  //
  // Optional for the same v5-server reason as `projects.aggregate`.
  daily_aggregate?: { rows: DailyPanelRow[] };
}

export interface ClaudeSessionsDomain {
  total?: number;
  sort_key?: string;
  rows: ClaudeSessionSourceRow[];
}

// #556 S2 §3.5.1 — one project row of the shared-range ranking, transcribed
// from `bin/_cctally_dashboard.py::build_project_aggregate_rows`.
//
// `label` is the LEGACY display key wherever the legacy twelve-week population
// knows the bucket, and the bounded disambiguated label otherwise (§3.8, as
// amended by rev6). The opaque `key` is minted from whichever label is
// published, which is what makes the ranked identity and the routable identity
// the same value.
//
// `drillable` (§3.8a) states whether the drill-down route resolves this row.
// The legacy population is not a superset of the bounded one — a project active
// between a week's rollover and the envelope re-anchoring is ranked and in no
// route-visible collection — so a `false` row keeps its rank, label and cost
// and renders WITHOUT a drill affordance rather than offering one that 404s.
//
// `attributed_pct` is deliberately absent: quota attribution divides by a
// subscription week's total and means nothing over an absolute range.
export interface ProjectAggregateRow {
  key: string;
  label: string;
  source: 'claude';
  cost_usd: number;
  sessions_count: number;
  drillable: boolean;
}

// The Claude projects domain keeps the legacy current_week/trend sub-shapes
// (with re-keyed rows) plus a flat `rows` route-lookup collection.
export interface ClaudeProjectsDomain {
  current_week: {
    week_label?: string | null;
    week_start_date?: string | null;
    week_start_at?: string | null;
    total_cost_usd?: number;
    rows: ClaudeProjectSourceRow[];
  };
  trend: {
    window_weeks?: number;
    weeks?: ProjectsTrendWeek[];
    projects: ClaudeProjectSourceRow[];
  };
  rows: ClaudeProjectSourceRow[];
  // #556 S2 §3.5.1 — the rows-only sibling, bounded by the shared absolute
  // range. NO range and NO outcome live here: both are published once, on the
  // All source data. Optional because a v5 server emits neither, and because
  // the client must synthesize `rows_absent` rather than read a missing
  // sibling as honest emptiness.
  aggregate?: { rows: ProjectAggregateRow[] };
}

// A Claude 5h-block source row = the legacy BlocksPanelRow with the opaque
// `key` + `source` added (no raw identity removed beyond `key`).
export interface ClaudeBlockSourceRow extends BlockCostCoverage {
  key: string;
  source: 'claude';
  start_at: string;
  end_at: string;
  anchor: BlockAnchor;
  is_active: boolean;
  cost_usd: number;
  models: ModelCostRow[];
  label: string;
  facts_source?: BlockFactsSource;
}

export interface ClaudeQuotaDomain {
  current_week: Record<string, unknown>;   // legacy current_week minus milestones
  blocks: ClaudeBlockSourceRow[];
  milestones: Array<Record<string, unknown>>;
  five_hour_milestones: Array<Record<string, unknown>>;
}

// #556 S5 §3.3/§3.5 — the Claude budget domain. `forecast` and `settings`
// predate this session; the three status keys are additive and MUTUALLY
// EXCLUSIVE, at most one present at a time:
//
//   none of the three  `provider_budget_unset` — the client's default
//   `status`           configured and computed
//   `not_configured`   `account_budgets_only`
//   `status_unavailable`  `period_unresolved` or `budget_compute_failed`
//
// Note the asymmetry with `CodexBudgetDomain`, which is documented there: this
// key is ABSENT rather than null when there is nothing to publish.
export interface ClaudeBudgetDomain {
  // OPTIONAL, not required-and-nullable. The synthetic no-envelope fallback at
  // `bin/_cctally_tui.py`'s `fallback=` emits `{"label": …}` with neither key,
  // so declaring them required described a shape the server does not always
  // send. That inaccuracy predates S5; it is corrected here because S5's
  // adapter is the first code to read this type.
  forecast?: ForecastEnvelope | null;
  settings?: Record<string, unknown> | null;
  status?: ProviderBudgetStatus;
  status_unavailable?: BudgetStatusUnavailable;
  not_configured?: BudgetNotConfigured;
  /** The synthetic no-envelope fallback shape carries only this. */
  label?: string;
}

export interface ClaudeSourceData {
  hero: ClaudeHero;
  periods: ClaudePeriodsDomain;
  sessions: ClaudeSessionsDomain;
  projects: ClaudeProjectsDomain;
  quota: ClaudeQuotaDomain;
  budget: ClaudeBudgetDomain;
  alerts: { rows: Array<Record<string, unknown>> };
  // #341 Task 4 (Ruling C): the conditional per-account cards, emitted only when
  // the Claude provider has >1 real account (R8). Absent (undecorated) → the
  // chip row / hero cards self-hide, byte-identical to today. Symmetric with
  // `CodexSourceData.accounts`.
  accounts?: AccountCard[];
}

// ---- The `all` composition (compose_all_state) ------------------------

// #556 S1 §3.5 — the v5 combined contract, transcribed from
// `bin/_lib_dashboard_sources.py::_combined_outcome` / `_combined_leg`, not from
// a fixture. `combined` is the sum, over both providers, of that provider's
// accounting actuals within its OWN current cycle: Claude's subscription week
// and Codex's native 7-day cycle. The two legs are deliberately not one shared
// range, so each leg names the cycle it covers and reconciles with its provider
// tab. The figure steps down twice a week, at two different reset instants, and
// is not comparable against itself across a reset.

// A leg's named cycle. Both bounds are ALWAYS `...Z`: the server normalizes
// Claude's `_iso_z` spelling and Codex's `isoformat()` spelling to one
// canonical UTC form, so one parser suffices.
export interface AllCombinedPeriod {
  kind: 'subscription_week' | 'native_7_day_cycle' | 'trailing_7_day_cycle' | 'calendar_week';
  label?: string;
  start_at: string;
  end_at: string;
}

export interface AllCombinedAccount {
  account_key: string;
  cost_usd: number;
  period: AllCombinedPeriod;
}

// `period` is OPTIONAL on every state, including `current`. A leg whose counters
// validate but whose bounds do not resolve still counts toward the sum and is
// still named in the heading; only its reset line is suppressed.
export interface AllCombinedLeg {
  /** `not_counted` and `not_read` are Antigravity's: its activity is unknown. */
  state: 'current' | 'empty' | 'not_counted' | 'not_read';
  scope?: 'provider_cycle' | 'account_cycles' | 'calendar_week';
  /** `null` exactly when nothing is known, never for a resolved zero. */
  cost_usd: number | null;
  total_tokens: number | null;
  period?: AllCombinedPeriod;
  accounts?: AllCombinedAccount[];
}

// A note that qualifies a PUBLISHED figure. Launch codes: `codex_ingest_backlog`
// (lifted here by composition so All never reads the Codex provider field for
// this purpose) and `provider_empty`. `code` stays `string` because the client
// renders `message` and must tolerate a code it has not heard of.
export interface AllCombinedQualification {
  code: string;
  message: string;
  provider?: SourceName;
}

// One reason the figure is withheld. `detail` never echoes a rejected value;
// `invalid_counter` carries `{field, reason}`.
export interface CombinedUnavailableCause {
  provider: SourceName;
  code: string;
  detail?: Record<string, unknown>;
}

// `causes` is PRECEDENCE-ORDERED, not an unordered bag: `causes[0].code` always
// equals `code`, Claude before Codex at equal precedence, and one provider may
// contribute several causes (Codex emits projection incoherence and cycle
// failure independently).
export interface CombinedUnavailable {
  code: string;
  message: string;
  causes: CombinedUnavailableCause[];
}

export interface AllCombined {
  cost_usd: number;
  total_tokens: number | null;
  // Both providers are always present on a published figure: a leg that cannot
  // be built contributes a cause instead, and any cause withholds the figure.
  /** `antigravity` is present only in `composed`. */
  legs: { claude: AllCombinedLeg; codex: AllCombinedLeg; antigravity?: AllCombinedLeg };
  // Omitted entirely when empty (omit-when-inapplicable), never `[]`.
  qualifications?: AllCombinedQualification[];
}

// #556 S2 §3.5.1 — the shared cross-provider aggregate contract.
//
// TWO RANGE RULES COEXIST, deliberately. A combined TOTAL (S1's `combined`
// above) sums provider-native cycles, each leg naming its own. A cross-provider
// RANKING uses ONE shared absolute calendar range, published here exactly once.
// Neither is a simplification of the other.

// The shared range. A sibling of `AllCombinedPeriod`, not a widening of it:
// that type is shaped around subscription and native cycles. Both bounds are
// canonical `...Z`.
//
// `end_at` legitimately TRAILS the current clock. On an idle tick the prior
// bundle is kept and only provider clocks refresh, so the range keeps
// describing the rows actually on screen. That is correctness, not staleness.
export interface AggregateRange {
  kind: 'absolute_range';
  label: string;
  start_at: string;
  end_at: string;
}

// Closed for SERVER generation and for tests. The CLIENT must not treat it as
// closed — the in-place update path deliberately lets an old client meet a
// newer server, so every rendering switch over these needs a required fallback
// branch. `rows_absent` is CLIENT-SYNTHESIZED and never server-emitted.
export type KnownAggregateWithheldCode =
  | 'range_unresolved'
  | 'provider_unavailable'
  | 'provider_incoherent'
  | 'claude_fold_failed'
  | 'retained_range_mismatch'
  | 'rows_absent';

// A note that qualifies a PUBLISHED ranking rather than withholding it. Known
// code: `codex_project_metadata_partial`. `code` stays `string` for the same
// forward-compatibility reason as the withheld codes.
export interface AggregateQualification {
  code: string;
  provider: SourceName;
}

// Precedence, when more than one cause holds, is total and in the order the
// known codes are declared: `range_unresolved`, `provider_unavailable`,
// `provider_incoherent`, `claude_fold_failed`, `retained_range_mismatch`. At
// equal rank Claude is named before Codex.
export type AggregateOutcome =
  | { state: 'available'; qualifications?: AggregateQualification[] }
  | { state: 'withheld'; code: string; provider?: SourceName };

export interface AllAggregates {
  range: AggregateRange | null;
  projects: AggregateOutcome;
  daily: AggregateOutcome;
}

/** What the All view sums and lists. Read it through `lib/allComposition.ts`. */
export interface AllComposition {
  // Stays PRESENT as `null` when withheld. Only `combined_unavailable` is
  // omitted-when-inapplicable.
  combined: AllCombined | null;
  // Emitted if and only if `combined` is null.
  combined_unavailable?: CombinedUnavailable;
  // The provider-native union (Claude + Codex source-owned rows). The toast
  // pipeline's discriminated `SourceAlertRow` union lands in Stage 2 (§6.7);
  // until then the rows stay `unknown` (each is one provider's own alert row
  // carrying `source`) so a typed provider-row array assigns without an
  // index-signature mismatch.
  alerts: { rows: unknown[] };
  // #556 S2 §3.5.1 — the ONE public copy of the shared range and of both
  // aggregate outcomes. The rows themselves stay on the provider domains and
  // the adapter composes them, which is what keeps exactly one copy of
  // everything. Optional: a v5 server emits no `aggregates` object at all, and
  // the adapter synthesizes `rows_absent` for that case.
  aggregates?: AllAggregates;
}

export interface AllSourceData extends AllComposition {
  /**
   * #1146 — the three-provider composition, present once Antigravity takes
   * part. The inherited keys then hold a reload notice for tabs that do not
   * know this one, so nothing may read them directly.
   */
  composed?: AllComposition;
  // #583 S3 §4 — both members are published NULL since source schema 10. This
  // block used to carry the two provider data objects a second time, about
  // 1.56 MB of a 3.25 MB envelope. Consumers read the physical
  // `sources.claude` / `sources.codex` entries instead; the key itself is
  // retained so a still-loaded v9 bundle, which reads `data?.providers.claude`
  // with the optional chain on `data` alone, does not throw across an in-place
  // `execvp` update. The declaration is unchanged because it was already
  // nullable, which is what made null a legal v9 value. Every reader must keep
  // the `?? sources.<provider>.data` fallback: this block carries no data.
  providers: {
    claude: ClaudeSourceData | null;
    codex: CodexSourceData | null;
  };
}

// ---- Source-aware alert rows (§6.7) -----------------------------------
//
// The heterogeneous toast-pipeline union that spans both providers. Claude
// source alert rows are the legacy `AlertEntry` (id, axis, threshold, context,
// alerted_at…) with `source: 'claude'` and an opaque `key` added by the
// projection (`_tui_claude_resource_row`). That `key` embeds the row ORDINAL,
// so it is NOT stable across newer-row insertion and must never be used for
// dedup/identity — the stable Claude identity is the preserved `id`. Codex
// source alert rows are the lean `_alerts_wire` shapes (budget/projected carry
// `value`; quota carries `severity`, no `value`) whose `key` IS a stable native
// identity. Transcribed from bin/_cctally_tui.py (Claude rows ~2297-2320) and
// bin/_cctally_dashboard_sources.py::_alerts_wire (Codex rows).
export type ClaudeAlertSourceRow = AlertEntry & { source: 'claude'; key: string };

export type SourceAlertRow = ClaudeAlertSourceRow | CodexAlertRow | AntigravityAlertRow;

// ---- Antigravity (#1146, `_cctally_dashboard_antigravity.py`) -----------
//
// `null` always means unknown or not available, never zero. `total_tokens`
// covers verified calls and `cost_usd` priced ones, so each is a lower bound
// whenever its `unverified_calls` or `unpriced_calls` is not 0.

export interface AntigravityFigures {
  calls: number;
  input_tokens: number | null;
  output_tokens: number | null;
  cache_creation_tokens: number | null;
  cache_read_tokens: number | null;
  thinking_tokens: number | null;
  visible_output_tokens: number | null;
  total_tokens: number | null;
  cost_usd: number | null;
  priced_calls: number;
  unpriced_calls: number;
  unverified_calls: number;
}

export interface AntigravityModelRow extends AntigravityFigures {
  model: string;
  unpriced_reason: string | null;
}

export interface AntigravityRow extends AntigravityFigures {
  models: AntigravityModelRow[];
}

export interface AntigravityWeekCoverage {
  state: 'ok' | 'empty' | 'partial' | 'absent' | 'unavailable';
  /** Nothing was left uncounted, whatever could be priced. */
  complete: boolean;
  cost_complete: boolean;
  total_tokens_complete: boolean;
  lower_bound: true;
  last_sync_utc: string | null;
  /** Footnotes, ready to show. */
  notes: string[];
  reasons: string[];
  warnings: string[];
  ledger_loss: { before_date: string | null; lost_calls: number; state: string };
  lineage_warnings: string[];
  observations: Record<string, unknown>;
  undated_observations: Record<string, unknown>;
  price_basis: string;
  pricing_snapshot_date: string;
  retained_without_source: number;
  unfinished_other_roots: number;
  unresolved_calls: number;
  stores: Record<string, unknown>;
}

export interface AntigravityHero extends AntigravityRow {
  period: AllCombinedPeriod;
  coverage: AntigravityWeekCoverage;
}

export interface AntigravityPeriodView {
  /** Oldest first. `label` is `YYYY-MM-DD`, or `YYYY-MM` for a month. */
  rows: Array<AntigravityRow & { label: string }>;
  totals: AntigravityRow;
}

type Withholdable<T> = { [K in keyof T]: T[K] | null };

/** One week of one weekly limit (#1267). Its figures are all null when the
 *  usage is not counted in this row. */
export interface AntigravityWeekRow extends Withholdable<AntigravityRow> {
  /** What identifies the row: two limits can start a week at one instant. */
  key: string;
  limit_key: string;
  /** The date it starts on, `YYYY-MM-DD`. */
  label: string;
  start_at: string;
  /** Exclusive. */
  end_at: string;
  resets_at: string | null;
  week_source: 'reset' | 'extrapolated' | 'calendar';
  used_percent: number | null;
  dollars_per_percent: number | null;
  dollars_per_percent_withheld_reason: string | null;
  figures_withheld_reason: string | null;
  is_current: boolean;
}

export type AntigravityAmounts = Pick<AntigravityFigures, 'cost_usd' | 'total_tokens' | 'calls'>;
export type AntigravityWeeklyPool = 'gemini-weekly' | '3p-weekly';

export interface AntigravityWeekLimit {
  key: string;
  label: string;
  pool_id: AntigravityWeeklyPool;
  profile_label: string | null;
  account_label: string | null;
  state: 'ok' | 'pending' | 'no_history' | 'unreadable';
  message: string | null;
  /** Recorded weeks that are not listed, because their reset time is unclear. */
  withheld: { resets_at: string; reason: string }[];
  /** Usage of this limit in none of its weeks. */
  outside: AntigravityAmounts | null;
  population_start_at: string;
}

export interface AntigravityWeekly {
  /** Limit by limit in the order of `limits`, newest first inside one. */
  rows: AntigravityWeekRow[];
  limits: AntigravityWeekLimit[];
  /** Usage whose limit or owner is not known. */
  unassigned: Array<AntigravityAmounts & { pool_id: AntigravityWeeklyPool | null; reason: string }>;
  totals: AntigravityAmounts;
  coverage: AntigravityWeekCoverage;
}

export interface AntigravitySessionRow extends AntigravityRow {
  key: string;
  source: 'antigravity';
  project_key: string | null;
  project: string | null;
  started_at: string | null;
  last_activity: string | null;
  duration_min: number | null;
}

export interface AntigravityProjectRow extends AntigravityRow {
  key: string;
  source: 'antigravity';
  label: string;
  session_count: number;
  first_seen: string | null;
  last_seen: string | null;
}

export interface AntigravityCacheMeasures {
  verified_calls: number;
  input_tokens: number | null;
  cache_read_tokens: number | null;
  cache_creation_tokens: number | null;
  cache_read_percent: number | null;
  cache_read_savings_usd: number | null;
  cache_read_savings_priced_calls: number;
  cache_read_savings_unpriced_calls: number;
}

export interface AntigravityCacheReport {
  rows: Array<AntigravityFigures & { date: string; measures: AntigravityCacheMeasures }>;
  totals: AntigravityFigures & { measures: AntigravityCacheMeasures };
  /** Measures this provider does not have; never show one as zero. */
  not_applicable: string[];
}

export type AntigravityPool = 'gemini' | 'third-party';

/** What every quota object is about. */
export interface AntigravityQuotaIdentity {
  profile_key: string;
  pool_id: AntigravityPool;
  bucket_id: string;
  window_minutes: 300 | 10080;
  label: string;
  /** Only when more than one account is known. */
  account_key?: string;
  account_label?: string;
}

/** One part of a quota window, between two mid-window resets (#1260).
 *  Numbered from 0, as on the command line. */
export interface AntigravitySegment {
  index: number;
  count: number;
  /** The kind of the reset that opened it; null when it began with the window. */
  opened_by: 'zero' | 'partial' | 'moved' | null;
  start_at: string;
  end_at: string;
  peak_percent: number | null;
}

export interface AntigravityQuotaWindow extends AntigravityQuotaIdentity {
  key: string;
  /** The newest frame's state; an `absent` window can still be `current`. */
  state: string;
  reason: string | null;
  freshness: {
    state: QuotaEvidenceFreshness;
    captured_at: string | null;
    stale_after_seconds: number | null;
  };
  current: boolean;
  /** Both are the current cycle's, and null once it ended. */
  used_percent: number | null;
  resets_at: string | null;
  /** The last reading, whatever its age. */
  reading: { captured_at: string; resets_at: string | null; used_percent: number | null } | null;
  /** The part the figures count. Only when a reset splits the current window. */
  segment?: AntigravitySegment;
}

export interface AntigravityQuotaForecast extends AntigravityQuotaIdentity {
  key: string;
  status: 'ok' | 'insufficient-history' | 'stale' | 'future' | 'unavailable' | 'withheld';
  reason: string | null;
  current_percent: number | null;
  projected_percent: number | null;
  rate_percent_per_hour: number | null;
  resets_at: string | null;
  remaining_seconds: number | null;
  sample_count: number;
  sample_span_seconds: number | null;
  confidence: 'high' | 'medium' | 'low' | null;
  segment?: AntigravitySegment;
}

/** In time order: the nth credit opens part n. `credited_at` is the first
 *  lower reading, not the time of the credit, which nobody reports. */
export type AntigravityCredit = { credited_at: string; prior_percent: number; post_percent: number };

export interface AntigravityBlockRow extends AntigravityQuotaIdentity {
  key: string;
  source: 'antigravity';
  current_percent: number | null;
  first_percent: number | null;
  nominal_start_at: string;
  first_observed_at: string;
  last_observed_at: string;
  reset_at: string;
  ends_at: string;
  credits?: AntigravityCredit[];
  /** The pool's weekly quota started again during this 5-hour window. */
  crossed_seven_day_reset?: true;
}

export interface AntigravityMilestoneSet extends AntigravityQuotaIdentity {
  key: string;
  cycle: { reset_at: string; nominal_start_at: string; ends_at: string };
  /** `segment` counts the credits before a crossing; a percent can appear once
   *  in each. It and `credits` are there only on a 5-hour window with a credit. */
  milestones: Array<{ percent: number; captured_at: string; used_percent: number; segment?: number }>;
  credits?: AntigravityCredit[];
  /** Which part of a week this is, when a reset splits it. */
  segment?: AntigravitySegment;
}

/** One retained part of one pool's week; its milestones load by `key`. */
export interface AntigravityMilestoneEntry extends AntigravityQuotaIdentity {
  key: string;
  /** The `key` of the quota window it belongs to. */
  window_key: string;
  segment: AntigravitySegment;
  start_at: string;
  end_at: string;
  reset_at: string;
  current: boolean;
}

/** The windows of one profile and account. Never add or average across sets. */
export interface AntigravityQuotaSet {
  key: string;
  label: string | null;
  profile_key: string;
  account_key?: string;
  account_label?: string;
  windows: AntigravityQuotaWindow[];
}

export interface AntigravityQuotaDomain {
  installation_state:
    | 'current' | 'stale' | 'awaiting_first_reading' | 'app_ide_only'
    | 'integration_not_installed' | 'unreadable' | 'resets_pending';
  message: string | null;
  last_reading_at: string | null;
  sets: AntigravityQuotaSet[];
  forecasts: AntigravityQuotaForecast[];
  blocks: { rows: AntigravityBlockRow[]; total: number; withheld: AntigravityQuotaIdentity[] };
  /** The current part of each pool's week. */
  milestones: AntigravityMilestoneSet[];
  /** Every retained part, oldest first. */
  milestone_index: AntigravityMilestoneEntry[];
}

export interface AntigravityBudgetStatus {
  amount_usd: number;
  period: 'calendar-week' | 'calendar-month';
  period_start_at: string;
  period_end_at: string;
  priced_lower_bound_usd: number | null;
  consumption_pct: number | null;
  verdict: 'ok' | 'warn' | 'over' | 'unknown';
  coverage: { state: 'complete' | 'partial' | 'unproven'; reason: string | null };
  as_of: string | null;
  alerts_enabled: boolean;
  alert_thresholds: number[];
  alerts_latched: number[];
  not_applicable: string[];
}

export interface AntigravityBudgetAlertRow {
  key: string;
  id: string;
  source: 'antigravity';
  axis: 'antigravity_budget';
  period: string;
  period_start_at: string;
  threshold: number;
  /** The percentage of the budget at the crossing. */
  value: number | null;
  budget_usd: number;
  spent_usd: number;
  created_at: string;
  alerted_at: string | null;
}

export interface AntigravityQuotaAlertRow {
  key: string;
  id: string;
  source: 'antigravity';
  axis: 'quota';
  pool_id: AntigravityPool;
  bucket_id: string;
  window_minutes: 300 | 10080;
  threshold: number;
  severity: string;
  /** The percentage of the window at the crossing. */
  percent: number;
  resets_at: string;
  /** Only when a reset opened the part of the window that crossed. */
  segment?: Pick<AntigravitySegment, 'opened_by' | 'start_at'>;
  created_at: string;
  alerted_at: string | null;
  /** Only when more than one account is known. */
  account_key?: string;
  accountKey?: string;
  accountLabel?: string;
}

export type AntigravityAlertRow = AntigravityBudgetAlertRow | AntigravityQuotaAlertRow;

export interface AntigravitySourceData {
  /** These seven are all present, or all null while the store is not read. */
  hero: AntigravityHero | null;
  /** The weeks of the Weekly view. `periods.weekly` is for older pages. */
  weekly: AntigravityWeekly | null;
  periods: { daily: AntigravityPeriodView; weekly: AntigravityPeriodView; monthly: AntigravityPeriodView } | null;
  sessions: { rows: AntigravitySessionRow[]; total_sessions: number; totals: AntigravityRow } | null;
  projects: { rows: AntigravityProjectRow[]; totals: AntigravityRow } | null;
  cache_report: AntigravityCacheReport | null;
  coverage: AntigravityWeekCoverage | null;
  quota: AntigravityQuotaDomain;
  budget: {
    status: AntigravityBudgetStatus | null;
    not_configured: boolean;
    status_unavailable: boolean;
  };
  alerts: { rows: AntigravityAlertRow[]; projected_thresholds: number[]; actual_thresholds: number[] };
}

/** The newest finished manual check; check `n` is over once `finished_id >= n`. */
export interface AntigravitySync {
  finished_id: number;
  status: 'ok' | 'incomplete' | 'failed' | null;
  warnings: string[];
}

export interface AntigravitySourceEntry extends SourceEntry<AntigravitySourceData> {
  sync: AntigravitySync;
}

// ---- The flat source map ----------------------------------------------
//
// `env.sources` on the wire — the FLAT per-source map. The three sibling bundle
// fields (`source_schema_version`, `default_source`, `source_order`) live at the
// envelope TOP LEVEL, NOT inside this object (see the `Envelope` fields above and
// the server's `_source_bundle_to_envelope`). There is deliberately no
// `SourcesBundle` wrapper type — that was the phantom nested shape (#294 S5 QA).
export interface SourcesMap {
  claude: SourceEntry<ClaudeSourceData>;
  codex: SourceEntry<CodexSourceData>;
  /** Absent only from a server older than source schema 15. */
  antigravity?: AntigravitySourceEntry;
  all: SourceEntry<AllSourceData>;
}

// ---- Qualified detail routes (§5.6) -----------------------------------
//
// `/api/source/<source>/<resource>/<key>` → `{source, resource, data}` where
// `data` is one of six adapter bodies discriminated by `detail_kind`. All six
// are transcribed from the qualified-route builders in bin/_cctally_dashboard.py
// (the Claude bodies are adapters that reshape/remove legacy fields — NOT the
// legacy route payloads). The two stable error envelopes render as friendly
// non-fatal messages.

export interface QualifiedDetailEnvelope<T> {
  source: SourceName;
  resource: 'session' | 'project' | 'block';
  data: T;
}

// Claude bodies (_source_safe_claude_*_detail).
export interface ClaudeSessionDetailBody {
  detail_kind: 'claude_session';
  key: string;
  label: string;
  project_label: string | null;
  project_key: string | null;
  started_utc: string | null;
  last_activity_utc: string | null;
  duration_min: number | null;
  models: SessionDetailModel[];
  input_tokens: number | null;
  cache_creation_tokens: number | null;
  cache_read_tokens: number | null;
  output_tokens: number | null;
  cache_hit_pct: number | null;
  cost_per_model: SessionDetailCostPerModel[];
  cost_total_usd: number | null;
  privacy_note: string;
}
export interface ClaudeProjectDetailBody {
  detail_kind: 'claude_project';
  key: string;
  label: string;
  window_weeks: number;
  window_start_at: string;
  window_end_at: string;
  window_cost_usd: number;
  window_attributed_pct: number | null;
  models: ProjectDetailModelRow[];
  sessions: Array<{
    key: string;
    started_at: string;
    last_activity_at: string;
    primary_model: string;
    cost_usd: number;
  }>;
  models_total: number;
  sessions_total: number;
}
export interface ClaudeBlockDetailBody extends BlockCostCoverage {
  detail_kind: 'claude_block';
  key: string;
  start_at: string;
  end_at: string;
  actual_end_at: string | null;
  anchor: BlockAnchor;
  is_active: boolean;
  entries_count: number;
  cost_usd: number;
  total_tokens: number;
  input_tokens: number;
  output_tokens: number;
  cache_creation_tokens: number;
  cache_read_tokens: number;
  cache_hit_pct: number | null;
  // As on `/api/block`: whether the headline figures are a frozen closed
  // block's retained facts or computed now. `samples` is always computed, so
  // on a retained block the two can disagree (#1153). Optional for servers
  // that predate it.
  facts_source?: BlockFactsSource;
  models: ModelCostRow[];
  burn_rate: BlockDetailBurnRate | null;
  projection: BlockDetailProjection | null;
  samples: BlockDetailSample[];
}

// Codex bodies (_build_codex_*_detail).
export interface CodexModelBreakdown {
  modelName?: string;
  inputTokens?: number;
  cachedInputTokens?: number;
  outputTokens?: number;
  reasoningOutputTokens?: number;
  totalTokens?: number;
  cost?: number;
  isFallback?: boolean;
}
export interface CodexTokenTotals {
  cost_usd: number;
  input_tokens: number;
  cached_input_tokens: number;
  output_tokens: number;
  reasoning_output_tokens: number;
  total_tokens: number;
}
export interface CodexSessionDetailBody extends CodexTokenTotals {
  detail_kind: 'codex_session';
  key: string;
  label?: string | null;
  project?: string | null;
  started_at?: string | null;
  duration_min?: number | null;
  last_activity: string;
  models: string[];
  model_breakdowns: CodexModelBreakdown[];
  // #834 S2 (#829): a healthy detail carries both keys explicitly NULL rather
  // than omitting them, so a client cannot mistake an omitted key for one this
  // build could not fill. Still optional, because a pre-v12 server omits them.
  // Every render site tests `=== 'partial'`, which is false for null and for
  // undefined alike.
  metadata_availability?: 'partial' | null;
  metadata_reason?: string | null;
}
export interface CodexProjectDetailBody extends CodexTokenTotals {
  detail_kind: 'codex_project';
  key: string;
  label?: string | null;
  range_start: string;
  range_end: string;
  first_seen: string;
  last_seen: string;
  session_count: number;
  models: Array<{ model: string } & CodexTokenTotals>;
  sessions: Array<{ label: string; last_activity: string } & CodexTokenTotals>;
  // #834 S2 (#829): a healthy detail carries both keys explicitly NULL rather
  // than omitting them, so a client cannot mistake an omitted key for one this
  // build could not fill. Still optional, because a pre-v12 server omits them.
  // Every render site tests `=== 'partial'`, which is false for null and for
  // undefined alike.
  metadata_availability?: 'partial' | null;
  metadata_reason?: string | null;
}
export interface CodexBlockDetailBody extends CodexBlockPoolFields {
  detail_kind: 'codex_block';
  key: string;
  label: string;
  start_at?: string;
  end_at?: string;
  is_active?: boolean;
  cost_usd?: number;
  model_breakdowns?: CodexModelBreakdown[];
  // #769 S9 QA P1 — every field below `resets_at` is OPTIONAL because the
  // partial payload omits it. `_codex_partial_source_detail` builds a block
  // through `_source_safe_native_detail`, whose `block` allowlist intersects
  // the published quota-block row; that row carries no `forecast`, no
  // `observations`, no `milestones`, no `freshness` and no `observed_slot`, so
  // the partial body is exactly these fourteen keys:
  //
  //   detail_kind, key, label, start_at, end_at, resets_at, current_percent,
  //   orphaned, is_active, cost_usd, model_breakdowns, window_minutes,
  //   metadata_availability, metadata_reason
  //
  // plus the #1074 pool fields when the row carries them.
  //
  // `forecast` was declared required, so the view read it unguarded and React
  // threw before any element mounted.
  observed_slot?: number;
  window_minutes: number | null;
  resets_at: string;
  current_percent: number | null;
  orphaned: boolean;
  freshness?: string;
  observations?: Array<{ captured_at: string; used_percent: number; resets_at: string }>;
  milestones?: Array<{ percent: number; captured_at: string }>;
  forecast?: {
    status: string;
    current_percent: number | null;
    projected_percent: number | null;
    resets_at: string | null;
  };
  // #834 S2 (#829): a healthy detail carries both keys explicitly NULL rather
  // than omitting them, so a client cannot mistake an omitted key for one this
  // build could not fill. Still optional, because a pre-v12 server omits them.
  // Every render site tests `=== 'partial'`, which is false for null and for
  // undefined alike.
  metadata_availability?: 'partial' | null;
  metadata_reason?: string | null;
}

// Antigravity bodies (`antigravity_detail`). The route's own fields are the
// published row's; there is no window parameter, only the shared range.
export interface AntigravitySessionDetailBody extends AntigravitySessionRow {
  detail_kind: 'antigravity_session';
  parent_key: string | null;
  child_keys: string[];
}
export interface AntigravityProjectDetailBody extends AntigravityProjectRow {
  detail_kind: 'antigravity_project';
  sessions: AntigravitySessionRow[];
  daily: Array<AntigravityRow & { label: string }>;
}
export interface AntigravityBlockDetailBody extends AntigravityMilestoneSet {
  detail_kind: 'antigravity_block';
  source: 'antigravity';
  crossed_seven_day_reset?: true;
}

export type SourceDetailBody =
  | ClaudeSessionDetailBody
  | ClaudeProjectDetailBody
  | ClaudeBlockDetailBody
  | CodexSessionDetailBody
  | CodexProjectDetailBody
  | CodexBlockDetailBody
  | AntigravitySessionDetailBody
  | AntigravityProjectDetailBody
  | AntigravityBlockDetailBody;

// The two stable error envelopes (§5.6).
export interface SourceDetailErrorEnvelope {
  code: 'source_capability_unavailable' | 'source_resource_not_found';
  error: string;
}
