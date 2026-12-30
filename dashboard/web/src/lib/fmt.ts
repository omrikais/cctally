import type { SpendWindow } from '../types/envelope';

const pad2 = (n: number): string => String(n).padStart(2, '0');

// FmtCtx — the per-call display context that drives every datetime
// formatter in this module. Per F1 of the localize-datetime-display
// spec, callers obtain `tz` and `offsetLabel` from the snapshot
// envelope's `display` block (via the `useDisplayTz` hook), so the
// browser never resolves "local" itself — it always receives a concrete
// IANA zone the server already resolved.
//
//   tz          — concrete IANA zone, e.g. "Etc/UTC", "America/New_York"
//   offsetLabel — human suffix shown after datetime ("UTC", "PDT", or
//                 numeric "+03" / "-04" when no zone abbrev exists)
export interface FmtCtx {
  tz:          string;
  offsetLabel: string;
}

function isoToDate(iso: string | null | undefined): Date | null {
  if (!iso) return null;
  const d = new Date(iso);
  return isNaN(d.getTime()) ? null : d;
}

// formatToParts indexed by `type` for ergonomic lookup. Browsers may
// emit additional `type: "literal"` separators we ignore.
function partsByType(d: Date, tz: string, opts: Intl.DateTimeFormatOptions): Record<string, string> {
  const formatter = new Intl.DateTimeFormat('en-US', { ...opts, timeZone: tz });
  const parts: Record<string, string> = {};
  for (const p of formatter.formatToParts(d)) parts[p.type] = p.value;
  return parts;
}

// Per-timestamp zone suffix. `ctx.offsetLabel` is computed Python-side
// at the snapshot's `generated_at`, so a January NY timestamp rendered
// from a May (EDT) snapshot would be mislabeled "EDT" when its actual
// wall-clock offset is EST. We re-derive the suffix from the timestamp
// itself via `Intl.DateTimeFormat({ timeZoneName: 'short' })`, which
// yields zone abbrevs ("PDT" / "EST") for IANA zones that have them
// and "GMT-7" / "GMT+3" otherwise. Mirrors the GMT-strip + zero-pad
// cleanup that `fmtDatetimeShortZ` performs so "GMT+3" → "+03",
// "GMT-7" → "-07", and "UTC"/"GMT" → "UTC". Used only by body
// formatters; column-header chips still consume `ctx.offsetLabel`
// directly (those want the snapshot's "now" label, not per-row).
function tzSuffixForInstant(d: Date, tz: string): string {
  const p = partsByType(d, tz, { timeZoneName: 'short' });
  const raw = p.timeZoneName ?? '';
  // "GMT" alone (some browsers emit this for Etc/UTC) collapses to "UTC"
  // for parity with the Python display block default.
  if (raw === 'GMT') return 'UTC';
  // Strip leading "GMT" prefix on numeric forms, e.g. "GMT-7" → "-7".
  const stripped = raw.replace(/^GMT/, '');
  if (stripped === '') return raw; // e.g. "UTC", "EST", "PDT"
  // Pad single-digit numeric offsets ("+3" → "+03") to match the
  // dashboard's existing "+03" / "-07" convention.
  return stripped.replace(/^([+-])(\d)$/, '$10$2');
}

// "May 01 14:00 EST" — long-form, used in current-week pill / details.
// Suffix is derived per-timestamp (not from ctx.offsetLabel) so a
// timestamp from outside the snapshot's DST regime renders with its
// own zone abbrev. See `tzSuffixForInstant` for the derivation.
function fmtDatetimeShort(iso: string | null | undefined, ctx: FmtCtx): string {
  const d = isoToDate(iso);
  if (!d) return '—';
  const p = partsByType(d, ctx.tz, {
    month: 'short', day: '2-digit', hour: '2-digit', minute: '2-digit',
    hour12: false,
  });
  return `${p.month} ${p.day} ${p.hour}:${p.minute} ${tzSuffixForInstant(d, ctx.tz)}`;
}

// "May 01 14:00-04" — compact numeric-offset variant for modal reset
// cells. Strips the leading "GMT" Intl emits with timeZoneName:
// 'shortOffset' and pads single-digit offsets ("+3" → "+03") to match
// upstream label conventions. When Intl returns no offset string
// (extremely old browsers) the trailing offset is dropped silently.
function fmtDatetimeShortZ(iso: string | null | undefined, ctx: FmtCtx): string {
  const d = isoToDate(iso);
  if (!d) return '—';
  const p = partsByType(d, ctx.tz, {
    month: 'short', day: '2-digit', hour: '2-digit', minute: '2-digit',
    hour12: false, timeZoneName: 'shortOffset',
  });
  const offset = (p.timeZoneName ?? '').replace(/^GMT/, '');
  const offsetTrim = offset.replace(/^([+-])(\d)$/, '$10$2');
  return `${p.month} ${p.day} ${p.hour}:${p.minute}${offsetTrim || ''}`;
}

// "May 01" — day + month only. Date is not a clock time, so no offset
// suffix; the result is whichever calendar day the ISO falls on inside
// `ctx.tz` (which is what users want to see for "the day this happened").
function fmtDateShort(iso: string | null | undefined, ctx: FmtCtx): string | null {
  const d = isoToDate(iso);
  if (!d) return null;
  const p = partsByType(d, ctx.tz, { month: 'short', day: '2-digit' });
  return `${p.month} ${p.day}`;
}

// "May 01 2025" — `fmtDateShort` plus the calendar YEAR, for a span whose two
// bounds fall in different years. The year-free form is the default because
// almost every span the dashboard states sits inside one year and the year is
// noise there; it becomes wrong the moment a span crosses one, because two
// bounds twelve months apart then render as the same string and the span reads
// as zero-width. Same tz handling as `fmtDateShort` — the calendar day inside
// `ctx.tz` — so the two are interchangeable per bound.
function fmtDateShortWithYear(iso: string | null | undefined, ctx: FmtCtx): string | null {
  const d = isoToDate(iso);
  if (!d) return null;
  const p = partsByType(d, ctx.tz, { month: 'short', day: '2-digit', year: 'numeric' });
  return `${p.month} ${p.day} ${p.year}`;
}

// "Apr 27" — calendar-date formatter for `YYYY-MM-DD` inputs that
// represent a CALENDAR DAY, not a clock instant (e.g. weekly alert
// payloads' `week_start_date`). Bypasses the tz-conversion path
// `fmtDateShort` performs because passing a date-only ISO through
// `new Date(...)` interprets it as UTC midnight, which `Intl
// .DateTimeFormat({ timeZone: ctx.tz })` then shifts back a day for
// users west of UTC (rendering "Apr 26" for `America/Los_Angeles`).
// Returns null on null/invalid input, mirroring `fmtDateShort`.
function fmtCalendarDateShort(s: string | null | undefined): string | null {
  if (!s) return null;
  const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(s);
  if (!m) return null;
  const months = ['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'];
  const monthIdx = +m[2] - 1;
  if (monthIdx < 0 || monthIdx > 11) return null;
  return `${months[monthIdx]} ${m[3]}`;
}

// "30 December 2026" for a calendar day, like `fmtCalendarDateShort`.
function fmtCalendarDateLong(s: string | null | undefined): string | null {
  const at = /^\d{4}-\d{2}-\d{2}$/.test(s ?? '') ? new Date(`${s}T00:00:00Z`) : null;
  if (at == null || Number.isNaN(at.getTime())) return null;
  return new Intl.DateTimeFormat('en-GB', {
    day: 'numeric', month: 'long', year: 'numeric', timeZone: 'UTC',
  }).format(at);
}

// Derive a YYYY-MM-DD calendar key from an instant in the server-resolved
// display timezone. This is the key-producing counterpart to the visible
// calendar-date formatters below: callers that synthesize a daily row from a
// snapshot timestamp must not truncate UTC text and silently choose the wrong
// day for non-UTC displays.
function fmtCalendarDateKey(
  iso: string | null | undefined,
  ctx: FmtCtx,
): string | null {
  const d = isoToDate(iso);
  if (!d) return null;
  const p = partsByType(d, ctx.tz, {
    year: 'numeric', month: '2-digit', day: '2-digit',
  });
  return `${p.year}-${p.month}-${p.day}`;
}

// "2026-04-25 14:32 UTC" — row-level Started column. F4 of the spec
// allows callers to pass `{ noSuffix: true }` for contexts where the
// suffix is shown elsewhere (e.g. column header), trimming the body to
// "2026-04-25 14:32".
function fmtStartedShort(
  iso: string | null | undefined,
  ctx: FmtCtx,
  opts: { noSuffix?: boolean } = {},
): string {
  const d = isoToDate(iso);
  if (!d) return '—';
  const p = partsByType(d, ctx.tz, {
    year: 'numeric', month: '2-digit', day: '2-digit',
    hour: '2-digit', minute: '2-digit', hour12: false,
  });
  const body = `${p.year}-${p.month}-${p.day} ${p.hour}:${p.minute}`;
  return opts.noSuffix ? body : `${body} ${tzSuffixForInstant(d, ctx.tz)}`;
}

// Null-returning twin of `fmtStartedShort`, for a caller that must DISTINGUISH
// an unformattable instant rather than display one. #574: the Recent-alerts
// when-cells attach the instant as a `title`, and a tooltip reading "—" is
// worse than no tooltip, so they need the parse decision itself. Testing the
// input for truthiness does not substitute — `fmtStartedShort` returns the
// sentinel for a non-empty unparseable string too. Keeping the decision here
// rather than comparing against "—" at each call site means the two surfaces
// share one contract and neither depends on the display sentinel's spelling.
// Matches the `string | null` convention of `fmtDateShort`,
// `fmtDateShortWithYear` and `fmtCalendarDateShort`.
function fmtStartedShortOrNull(
  iso: string | null | undefined,
  ctx: FmtCtx,
  opts: { noSuffix?: boolean } = {},
): string | null {
  return isoToDate(iso) ? fmtStartedShort(iso, ctx, opts) : null;
}

// "just now" / "5m ago" / "2h ago" / "Yesterday" / "May 01 14:32 PDT" —
// coarse relative-time formatter for surfaces (Recent alerts panel/modal,
// future activity feeds) where exact-to-the-minute timestamps add
// noise. Threshold ladder mirrors common social/dashboard conventions:
//   < 60s        → "just now"
//   < 60min      → "Nm ago"
//   < 24h        → "Nh ago"
//   on the PREVIOUS calendar day in ctx.tz, and < 48h → "Yesterday"
//   else         → absolute `datetimeShort` (clock + zone suffix)
// The "Yesterday" rung is NOT an unconditional "< 48h" band: past the
// 24h rung the function compares the instant's calendar day in `ctx.tz`
// against yesterday's, and returns "Yesterday" only when they match.
// Every other instant reaches the absolute branch — including one that
// is under 48 hours old but already two calendar days back, such as a
// 30-hour-old alert seen just after midnight. Calendar transitions
// honor `ctx.tz` so a 23:30 alert in a +03 zone correctly reads
// "Yesterday" the next morning even if `Date.now()` lives in UTC.
// #574: the absolute branch carries the clock time, because a bare
// calendar day rendered every alert that fired on one day as the same
// string. Matches the chokepoint rule: every datetime render in the
// dashboard goes through `lib/fmt.ts`.
function fmtRelativeOrAbsolute(
  iso: string | null | undefined,
  ctx: FmtCtx,
  nowMs: number = Date.now(),
): string {
  const d = isoToDate(iso);
  if (!d) return '—';
  const deltaMs = nowMs - d.getTime();
  // Clock-skew safety: a future alerted_at (server clock < client clock,
  // or test fixtures with synthetic future times) reads as "just now"
  // rather than "-3m ago".
  if (deltaMs < 60_000) return 'just now';
  if (deltaMs < 3_600_000) return `${Math.floor(deltaMs / 60_000)}m ago`;
  if (deltaMs < 86_400_000) return `${Math.floor(deltaMs / 3_600_000)}h ago`;
  // 24h–48h "Yesterday" requires calendar-day comparison in ctx.tz —
  // a 25h-old alert near a midnight boundary may already be 2 days
  // ago by calendar. Use Intl to extract the calendar date in tz.
  const today = partsByType(new Date(nowMs), ctx.tz, {
    year: 'numeric', month: '2-digit', day: '2-digit',
  });
  const then = partsByType(d, ctx.tz, {
    year: 'numeric', month: '2-digit', day: '2-digit',
  });
  const todayKey = `${today.year}-${today.month}-${today.day}`;
  const thenKey  = `${then.year}-${then.month}-${then.day}`;
  if (todayKey !== thenKey && deltaMs < 172_800_000) {
    // Subtract from the extracted civil date, not from the instant: a
    // fall-back day is 25 hours long, so nowMs - 24h can still be today.
    const yesterday = new Date(0);
    yesterday.setUTCFullYear(
      Number(today.year), Number(today.month) - 1, Number(today.day) - 1,
    );
    const yKey = [
      yesterday.getUTCFullYear(),
      pad2(yesterday.getUTCMonth() + 1),
      pad2(yesterday.getUTCDate()),
    ].join('-');
    if (thenKey === yKey) return 'Yesterday';
  }
  return fmtDatetimeShort(iso, ctx);
}

// "14:00 UTC" — clock-only format. Replaces ad-hoc
// `iso.toISOString().slice(11, 16)` patterns that hard-coded UTC and
// silently rendered the wrong wall-clock time once a non-UTC tz was
// in play. Distinct from `hhmm` (duration formatter for seconds → "Xh
// YYm"); do not conflate. Per Codex F4, callers may pass
// `{ noSuffix: true }` when the surrounding context (e.g. SVG axis
// labels with no anchor text) doesn't have room for the tz suffix.
// Mirrors the existing `fmt.startedShort` shape verbatim.
function fmtTimeHHmm(
  iso: string | null | undefined,
  ctx: FmtCtx,
  opts: { noSuffix?: boolean } = {},
): string {
  const d = isoToDate(iso);
  if (!d) return '—';
  const p = partsByType(d, ctx.tz, {
    hour: '2-digit', minute: '2-digit', hour12: false,
  });
  const body = `${p.hour}:${p.minute}`;
  return opts.noSuffix ? body : `${body} ${tzSuffixForInstant(d, ctx.tz)}`;
}

// "1 turn" / "3 turns" — a count and the noun it counts, agreeing in number.
// Shared rather than local because the same phrase is composed in the reader's
// block walk and in the outline's stats card, and #463 S4 shipped a rail
// reading "3 errors in 1 turns" from a site that pluralized one noun of the two.
export function plural(count: number, one: string, many = `${one}s`): string {
  return `${count} ${count === 1 ? one : many}`;
}

// 5h-block reset times carry sub-10-minute capture jitter (a true :40
// boundary can arrive as :39). For DISPLAY only, round the instant to the
// nearest 10-minute boundary so the shown clock time matches the real
// reset — the mirror of the server's `_lib_five_hour._round_to_ten_minutes`
// (round half-up on the absolute epoch; JS `Math.round` is half-up for the
// positive epochs we handle). Block `start_at`/`end_at` stay exact on the
// wire (they key the `/api/block/:start_at` lookup by exact equality, issue
// #76); only the rendered string rounds. Unparseable input passes through.
export function roundIsoToTenMinutes(iso: string): string {
  const ms = Date.parse(iso);
  if (Number.isNaN(ms)) return iso;
  const BUCKET = 600_000; // 10 min in ms
  return new Date(Math.round(ms / BUCKET) * BUCKET).toISOString();
}

// #564 — the phrase naming the period a fallback account card covers. Derived
// from the published bounds rather than hardcoded to seven days, because the
// server clamps the window to the accounting range it loaded, and the operator's
// wording would then be false in the one case the clamp exists for. Unparseable
// bounds fall back to the full-cycle wording rather than rendering `last NaN
// days`. The three surfaces that disclose the window share this one derivation.
export function spendWindowLabel(w: SpendWindow): string {
  if (w.kind === 'subscription-week') return 'subscription week';
  const start = Date.parse(w.startAt);
  const end = Date.parse(w.endAt);
  if (Number.isNaN(start) || Number.isNaN(end)) return 'last 7 days';
  // Rounding alone would let a sub-12-hour clamp render `last 0 days`, which is
  // the same class of false period claim publishing the bounds exists to
  // prevent. A window shorter than a day is still at most one day of spend.
  const days = Math.max(1, Math.round((end - start) / 86_400_000));
  return days === 7 ? 'last 7 days' : `last ${plural(days, 'day')}`;
}

export const fmt = {
  pct0(v: number | null | undefined): string {
    return v == null ? '—' : `${Math.round(v)}%`;
  },
  pct1(v: number | null | undefined): string {
    return v == null ? '—' : `${(+v).toFixed(1)}%`;
  },
  usd2(v: number | null | undefined): string {
    return v == null ? '—' : `$${(+v).toFixed(2)}`;
  },
  // Currency sign belongs after the number's sign: `−$12.34`, never `$-12.34`.
  // Kept separate from usd2 because most callers are known non-negative and
  // retain their byte-stable formatter; budget remaining is deliberately signed.
  usd2Accounting(v: number | null | undefined): string {
    if (v == null) return '—';
    const n = +v;
    return `${n < 0 ? '−' : ''}$${Math.abs(n).toFixed(2)}`;
  },
  // #423 item 25 — a money headline must not discard known cents. Exact
  // whole-dollar values keep the compact "$254" form; any fractional amount
  // keeps two decimals, and sub-cent values use the honest "<$0.01" convention.
  // This is the single contract for both hero call sites.
  usd0(v: number | null | undefined): string {
    if (v == null) return '—';
    const n = +v;
    if (n === 0) return '$0';
    const sign = n < 0 ? '−' : '';
    const abs = Math.abs(n);
    if (abs < 0.005) return `${sign}<$0.01`;
    if (Number.isInteger(abs)) return `${sign}$${abs.toFixed(0)}`;
    return `${sign}$${abs.toFixed(2)}`;
  },
  // "+$1.20" / "−$0.42" — signed USD with Unicode U+2212 minus on
  // negatives, matching the dashboard's typographic standard
  // (see `delta` / `deltaPct` / `pp`).
  usdSigned(v: number | null | undefined): string {
    if (v == null) return '—';
    const sign = v >= 0 ? '+' : '−';
    return `${sign}$${Math.abs(+v).toFixed(2)}`;
  },
  // Snap a percent-like float up by 1e-9 before Math.floor so values
  // like 0.57*100 = 56.99999999999999 floor to 57, not 56. Same
  // safeguard the Python side applies via `math.floor(pct + 1e-9)`
  // (see CLAUDE.md "Pricing & schema").
  pctFloor(v: number): number {
    return Math.floor(v + 1e-9);
  },
  usd3(v: number | null | undefined): string {
    return v == null ? '—' : `$${(+v).toFixed(3)}`;
  },
  usd2PerDay(v: number | null | undefined): string {
    return v == null ? '—' : `$${(+v).toFixed(2)} / day`;
  },
  hours1(v: number | null | undefined): string {
    return v == null ? '—' : `${(+v).toFixed(1)} h`;
  },
  ratePctPerHour(v: number | null | undefined): string {
    return v == null ? '—' : `from ${(+v).toFixed(4)} %/h`;
  },
  agoSec(v: number | null | undefined): string {
    return v == null ? '—' : `${Math.max(0, v | 0)}s ago`;
  },
  // Duration formatter — seconds → "Xh YYm". DISTINCT from timeHHmm
  // (which formats an ISO timestamp). Kept untouched by the F1
  // migration because callers pass elapsed seconds, not an ISO string.
  hhmm(v: number | null | undefined): string {
    if (v == null) return '—';
    const h = (v / 3600) | 0;
    const m = ((v % 3600) / 60) | 0;
    return `${h}h ${pad2(m)}m`;
  },
  // #228 S5 E6 — like hhmm but drops the "0h " prefix (and the minute zero-pad)
  // for sub-hour values: "7m" / "0m" / "1h 56m" / "—". Comparison-strip-only;
  // hhmm itself is unchanged so forecast/blocks keep "0h 07m".
  durationCompact(v: number | null | undefined): string {
    if (v == null) return '—';
    const h = (v / 3600) | 0;
    const m = ((v % 3600) / 60) | 0;
    return h === 0 ? `${m}m` : `${h}h ${pad2(m)}m`;
  },
  // #166: subagent wall-clock. Sub-minute -> "10.7s"; >= 60s -> "2m 5s"
  // (trailing "0s" dropped). Distinct from hhmm (seconds -> "Xh YYm").
  durationMs(v: number | null | undefined): string {
    if (v == null || !isFinite(v)) return '—';
    // Round to whole seconds FIRST, then split into m/s — otherwise flooring
    // minutes on the unrounded value while rounding the remainder carries a 60
    // into the seconds slot (119999ms → "1m 60s" instead of "2m"). The
    // sub-minute branch keys off the rounded total too, so 59999ms → "1m".
    const total = Math.round(v / 1000);
    if (total < 60) return `${(v / 1000).toFixed(1)}s`;
    const m = Math.floor(total / 60);
    const rem = total - m * 60;
    return rem ? `${m}m ${rem}s` : `${m}m`;
  },
  // #177 S5 — inter-turn gap label: "<60 min" as whole minutes, else
  // one-decimal hours with trailing ".0" dropped ("42 min" / "9.5 h" / "2 h").
  // Round to minutes FIRST and promote at 60 — otherwise 3599s rounds to 60
  // and renders "60 min" instead of "1 h" (the `seconds < 3600` cutoff fired
  // before the rounding could carry).
  gapDuration(seconds: number | null | undefined): string {
    if (seconds == null || !isFinite(seconds) || seconds < 0) return '—';
    const mins = Math.round(seconds / 60);
    if (mins < 60) return `${mins} min`;
    const h = (seconds / 3600).toFixed(1).replace(/\.0$/, '');
    return `${h} h`;
  },
  // #177 S5 — token-count humanizer: <1000 raw, ≥1000 one-decimal k,
  // ≥1,000,000 one-decimal M (trailing ".0" dropped): 873 / 1.2k / 310k / 4.1M.
  // Threshold edge (#184): gate the unit on the POST-rounding magnitude, not the
  // raw value — 999_950 one-decimal-rounds to "1000.0k", which should promote to
  // "1M" (and 999_949 → "999.9k" stays in the k band). Compute the k-string
  // first; if the rounded k reaches 1000, fall through to the M band.
  tokens(v: number | null | undefined): string {
    if (v == null || !isFinite(v)) return '—';
    if (v < 1000) return String(Math.round(v));
    const fmt1 = (n: number) => n.toFixed(1).replace(/\.0$/, '');
    if (v < 1_000_000 && Math.round(v / 100) / 10 < 1000) return `${fmt1(v / 1000)}k`;
    return `${fmt1(v / 1_000_000)}M`;
  },
  ddhh(v: number | null | undefined): string {
    if (v == null) return '—';
    const d = (v / 86400) | 0;
    const h = ((v % 86400) / 3600) | 0;
    return `${d}d ${h}h`;
  },
  // "Xh Ym" — elapsed-since formatter for the Block kv sub-line.
  // Mirrors hhmm's null behavior; clamps non-positive to "just now" so
  // clock skew / fixture edge cases (env.generated_at < block_start_at)
  // degrade gracefully.
  elapsedHm(v: number | null | undefined): string {
    if (v == null) return '—';
    if (v <= 0) return 'just now';
    const h = (v / 3600) | 0;
    const m = ((v % 3600) / 60) | 0;
    return `${h}h ${m}m`;
  },
  // ---- Datetime formatters (F1: ctx-based, server-resolved tz) ----
  // All four take an FmtCtx whose tz/offsetLabel come from the
  // snapshot's `display` block via useDisplayTz(). The signature
  // intentionally has no overload preserving the old (iso) → string
  // shape — call sites must thread ctx through. Type errors at
  // unmigrated consumers are EXPECTED until Task 16 fixes them.
  datetimeShort:  fmtDatetimeShort,
  datetimeShortZ: fmtDatetimeShortZ,
  dateShort:      fmtDateShort,
  dateShortWithYear: fmtDateShortWithYear,
  startedShort:   fmtStartedShort,
  startedShortOrNull: fmtStartedShortOrNull,
  timeHHmm:       fmtTimeHHmm,
  // Threshold-actions T8: Toast helpers. `weekStart` deliberately
  // bypasses the tz-conversion path because its input is a calendar
  // date (`YYYY-MM-DD`), NOT a clock instant — passing it through
  // `new Date(...)` would interpret it as UTC midnight and `Intl
  // .DateTimeFormat({ timeZone: ctx.tz })` would shift the wall-clock
  // day for users west of UTC (rendering "Apr 26" instead of "Apr 27"
  // in PDT). The signature still accepts `ctx` for parity with peer
  // formatters in the `fmt.*` family, but ignores it. `timeOnly` is
  // `timeHHmm` (input is an ISO-8601 timestamp, render "HH:MM <tz>")
  // and continues to use the tz-aware path.
  // Defined here so every datetime render in Toast.tsx routes through
  // lib/fmt.ts per the canonical render-path rule (CLAUDE.md
  // "format_display_dt / lib/fmt.ts are the canonical datetime render
  // paths").
  weekStart:      (s: string | null | undefined, _ctx: FmtCtx): string | null =>
    fmtCalendarDateShort(s),
  // #251 CR-5 — calendar-date formatter for YYYY-MM-DD inputs that
  // represent a CALENDAR DAY (cache daily/today dates), not a clock
  // instant. Same helper as weekStart, semantically-honest name.
  calDate:        (s: string | null | undefined): string | null =>
    fmtCalendarDateShort(s),
  calDateLong:    fmtCalendarDateLong,
  calendarDateKey: fmtCalendarDateKey,
  timeOnly:       fmtTimeHHmm,
  // Threshold-actions T10/T11: relative-time formatter for the Recent
  // alerts panel/modal (and any future "X ago" surface). Goes through
  // `datetimeShort` for the absolute fallback so the chokepoint rule
  // still applies. That fallback is reached by every instant the ladder
  // does not claim — an instant older than 48 hours, and equally one
  // under 48 hours old whose calendar day in `ctx.tz` is neither today
  // nor yesterday. "Yesterday" is derived by subtracting 24h, so on a
  // fall-back DST day an instant that IS on the previous calendar day
  // reaches this fallback too (#584). See `fmtRelativeOrAbsolute` for
  // the ladder and its edge cases.
  relativeOrAbsolute: fmtRelativeOrAbsolute,
  delta(v: number | null | undefined): string {
    if (v == null) return '—';
    const arrow = v > 0 ? '↑' : v < 0 ? '↓' : '·';
    const sign = v > 0 ? '+' : '';
    return `${sign}${v.toFixed(2)} ${arrow}`;
  },
  // "+4.2pp" / "-1.3pp" / "±0.0pp" — percentage points, used by the 5h
  // block delta line. Renders "—" for null. Always 1 decimal.
  pp(v: number | null | undefined): string {
    if (v == null) return '—';
    if (Math.abs(v) < 0.05) return '±0.0pp';
    const sign = v > 0 ? '+' : '−';   // U+2212 minus, matches deltaPct
    return `${sign}${Math.abs(v).toFixed(1)}pp`;
  },
  // "+9%" / "−4%" / "—" — used by Weekly/Monthly panels and modal Δ chip.
  // Input is a fraction (0.09 = 9%); output uses Unicode U+2212 minus on
  // negatives to match the dashboard's typographic standard.
  deltaPct(v: number | null | undefined): string {
    if (v == null) return '—';
    const pct = Math.round(v * 100);
    if (pct === 0) return '0%';
    if (pct > 0) return `+${pct}%`;
    return `−${Math.abs(pct)}%`;
  },
  // 1500 -> "1.5k", 21_300_000 -> "21.3M", 2_500_000_000 -> "2.5B".
  // Drops trailing ".0" (414_000 -> "414k", not "414.0k").
  // With { upper: true }: K instead of k (cosmetic; M/B are already
  // uppercase). Used by the Cache Report modal's token table.
  // NOTE on precision under 100k: this formatter keeps one decimal
  // (1234 -> "1.2K"). The pre-#83 local fmtTokens used a whole-K
  // rounding (1234 -> "1K"). The Cache Report daily-rows totals
  // are typically large enough that the visible diff is negligible;
  // if future surfaces want byte-stable whole-K rounding, add a
  // { round: "whole" } opt rather than forking the helper again.
  compact(v: number | null | undefined, opts: { upper?: boolean } = {}): string {
    if (v == null) return '—';
    const n = Math.abs(v);
    let out: string;
    if (n >= 1e9) out = (v / 1e9).toFixed(1) + 'B';
    else if (n >= 1e6) {
      const m = v / 1e6;
      out = (m >= 100 ? m.toFixed(0) : m.toFixed(1)) + 'M';
    } else if (n >= 1e3) {
      const k = v / 1e3;
      out = (k >= 100 ? k.toFixed(0) : k.toFixed(1)) + 'k';
    } else {
      return String(v | 0);
    }
    out = out.replace(/\.0(?=[kMB]$)/, '');
    if (opts.upper) out = out.replace(/k$/, 'K');
    return out;
  },
  deltaCls(v: number | null | undefined, isCurrent: boolean): string {
    if (v == null || isCurrent) return '';
    return v > 0 ? 'delta-pos' : v < 0 ? 'delta-neg' : '';
  },
};
