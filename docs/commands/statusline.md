# `statusline`

One-line status string for Claude Code's `statusLine` hook.

> **Cost coverage:** cctally-derived Claude session, day, and block costs are
> [transcript-derived lower bounds](../claude-cost-coverage.md), not exact
> `/usage` billing totals. The `--cost-source cc` session value is supplied by
> Claude Code instead.

> Canonical form: [`cctally claude statusline`](claude.md) (this flat form remains as an alias).

`cctally statusline` is a drop-in replacement for `ccusage statusline` —
the ccusage line shape is honored byte-for-byte for the segments cctally
emits, plus two intentional improvements over upstream:

1. **Context % is computed, not `N/A`.** ccusage defaults `🧠 N/A`;
   cctally divides the last request's context tokens by the session's
   context window, from Claude Code's `context_window` payload when it
   is present and otherwise from the transcript and the model id (see
   [Context %](#context-)).
2. **`5h X% · 7d Y%` extension** (default-on). Appended after the
   ccusage-shape segments when stdin carries `rate_limits` or cctally's
   snapshot DB has a recent row. Opt out with `--no-cctally-extensions`.

A third divergence is the stdin contract: ccusage exits 1 on missing
`transcript_path` (and other fields); cctally only exits 1 on malformed
JSON or non-object root. Every other field absence degrades gracefully
so the hook line never breaks the user's status bar.

## Synopsis

```
cctally statusline [-h]
                   [-B {off,emoji,text,emoji-text}]
                   [--cost-source {auto,cctally,cc,both}]
                   [--cache | --no-cache]
                   [--refresh-interval N]
                   [--context-low-threshold N]
                   [--context-medium-threshold N]
                   [-z TZ]
                   [-O | --no-offline]
                   [--color | --no-color]
                   [--cctally-extensions | --no-cctally-extensions]
                   [--usage-only | --no-usage-only]
                   [--config PATH]
                   [--single-thread]
                   [-d]
```

Reads the Claude Code hook payload from stdin. Writes the rendered line
to stdout. Exits 0 on success.

As a side effect, `statusline` also **persists** the `rate_limits` object
Claude Code hands it (see *Usage persistence* below) — making the status
line the primary automatic writer of weekly/5h usage snapshots. The
persist is a pure side effect that runs after the line is rendered and can
never change the rendered output or slow it down.

## Output line shape

```
🤖 Sonnet 4.5 | 💰 $1.23 session / $46.36 today / $13.48 block (3h 22m left) | 🔥 $10.30/hr | 🧠 35% | 5h 34% (3h 22m) · 7d 42% (6d 14h)
```

Five `|`-delimited segments, left to right:

| # | Segment | Source |
|---|---|---|
| 1 | `🤖 <model>` | stdin `model.display_name`; falls back to `model.id`, then `Unknown model`. |
| 2 | `💰 $X.XX session / $Y.YY today / $Z.ZZ block (Hh Mm left)` | session per `--cost-source`; today bucketed in `display.tz`; block = active 5h block; `time-left = block_end − now`, clamped `≥ 0m`. |
| 3 | `🔥 $X.XX/hr` (+ optional visual indicator) | active 5h block cost ÷ elapsed hours. `-B` controls the visual. |
| 4 | `🧠 X%` (or `🧠 N/A`) | the payload's `context_window.current_usage` input-side tokens (else the transcript's last assistant `message.usage`), divided by the payload's `context_window.context_window_size` (else the model fallback). See [Context %](#context-). |
| 5 | `5h X% (Hh Mm) · 7d Y% (Dd Hh) → Z% meter · Δrate` — **cctally extension, default-on** | stdin `rate_limits` → DB HWM clamp → DB-latest-row fallback → suppress. The projection and the marker are #661 S2 additions, described below. |

### The 7d projection and the metering-rate marker (#661 S2 §9)

The 7d slot carries the projected end-of-week percent and names the
measurement it came from. `→ 58% meter` says the week is on course for 58%
and that the figure came from the corrected meter reading.

**This surface is deliberately meter-only.** Producing a calibrated
projection needs a whole-week scan of the entry cache, and the status line
runs once per prompt, so it never opens `cache.db` for quota and never calls
the analysis [`quota`](quota.md) runs. Its projection therefore always uses
the corrected meter; use [`forecast`](forecast.md) or [`quota`](quota.md) for
the fitted-model view. The projection-basis word still comes from the shared
short-form vocabulary used by the dashboard, so the two surfaces cannot
silently acquire different names for the meter. The separate `Δrate` marker
does read the calibration file once, with no lock and no throttle.

The reading is CORRECTED before it is projected. A displayed 40 means the
week consumed somewhere in `[39, 40)`, so the pace is measured from 39.5.

Two states carry no projection at all, because there is nothing to say
rather than a reason not to say it: an unknown reset instant, which leaves
no window to project over, and a window less than 24 hours old, where a pace
is the estate's own definition of low confidence and a small denominator
makes the figure swing by hundreds of points between prompts. A displayed
100 is different: it means `[99, +inf)`, has no point estimate at all, and
renders `→ right censored` at any point in the week.

`Δrate` appears while the active metering regime has a confirmed
predecessor — that is, while the provider's rate change is the one currently
in force. It clears on its own when that regime closes. An absent,
unreadable, malformed or quarantined calibration renders no marker and
nothing else changes; the status line cannot tell those four apart without
scanning quarantine sidecars, and it does not scan them.

**With more than one Claude account, the marker belongs to the account you are signed in to**, which is also the account the line records its percentages for. It is hidden when that account cannot be identified, or has no calibration of its own yet: run [`cctally quota`](quota.md) to calibrate every account. Another account's rate change is never shown. With one account nothing changes. [`doctor`](doctor.md)'s `quota.meter_drift` check lists every account's result by name.

A closed 7d window renders no projection. When the stored reset instant has already passed — a stale fallback row, or a long-idle machine — the slot prints the reading and its countdown and no `→` token at all, the same way an unknown reset does, because there is no open window to project over.

When `--cost-source both` is in effect, segment 2's `session` slot
collapses to a side-by-side view:

```
💰 ($X.XX cc / $Y.YY cctally) session / $Z.ZZ today / $W.WW block (Hh Mm left)
```

`both` only affects the `session` slot; `today` and `block` always
render the cctally figure.

When `--no-cctally-extensions` is in effect, or when the chain produces
no data, segment 5 is omitted:

```
🤖 Sonnet 4.5 | 💰 ... | 🔥 ... | 🧠 35%
```

When `--usage-only` is in effect, cctally renders just the subscription
usage percentages and omits the ccusage-shaped telemetry segments plus
reset countdowns:

```
5h 34% · 7d 42%
```

`--usage-only` renders neither the projection nor the marker: it is the
compact two-reading form other tools embed, and it keeps that shape.

If no 5h/7d usage data is available, `--usage-only` writes an empty line.
`--usage-only` takes precedence over `--cctally-extensions` /
`--no-cctally-extensions`: when it is in effect the usage chip is always
rendered (it *is* the whole line), so `--no-cctally-extensions` has no
effect alongside it.

## Flag reference

| Flag | Values | Default | Behavior |
|---|---|---|---|
| `-B`, `--visual-burn-rate` | `off`, `emoji`, `text`, `emoji-text` | `off` | Segment 3 visual indicator (see below). Config key `statusline.visual_burn_rate`. |
| `--cost-source` | `auto`, `cctally`, `cc`, `both` | `auto` | Session cost source (see below). The legacy `ccusage` value is rejected with a rename hint. Config key `statusline.cost_source`. |
| `--cache`, `--no-cache` | bool | on | **No-op alias.** cctally renders from cache.db directly; no extra output cache. |
| `--refresh-interval N` | int seconds | `1` | **No-op alias.** Accepted for ccusage drop-in compat. |
| `--context-low-threshold N` | int 0-100 | `50` | Segment 4 `🧠 X%` green band: `pct < N`. |
| `--context-medium-threshold N` | int 0-100 | `80` | Segment 4 yellow band: `pct < N`; else red. Must be `> --context-low-threshold`. |
| `-z`, `--timezone TZ` | IANA name | `display.tz` config or `UTC` | Display tz for the `today` calendar-day bucket. |
| `-O`, `--offline`, `--no-offline` | bool | offline | **No-op alias.** cctally is always offline. |
| `--color`, `--no-color` | bool | auto | ANSI on/off. Auto = TTY-attached stdout AND `NO_COLOR` env unset. |
| `--cctally-extensions`, `--no-cctally-extensions` | bool | on | Append (or suppress) segment 5. Config key `statusline.cctally_extensions`. |
| `--usage-only`, `--no-usage-only` | bool | off | Render only `5h X% · 7d Y%` subscription usage percentages. Config key `statusline.usage_only`. |
| `--config PATH` | path | unset | Read config from PATH for this invocation only (no mutation of the persisted default). Missing/unreadable/non-object-JSON PATH exits 2. Parity with the 10 sibling Claude reporting commands. |
| `--single-thread` | flag | off | **No-op alias.** |
| `-d`, `--debug` | flag | off | Print pricing-mismatch / config diagnostics on stderr. |

## `--cost-source`

Controls where segment 2's `session` slot reads from:

| Value | Behavior |
|---|---|
| `auto` (default) | cctally cache.db when transcript readable + session_id present + cache hit; falls through to `cc` otherwise. |
| `cctally` | cache.db only. Returns `$0.00` when the cache has no rows for the session id. |
| `cc` | stdin `cost.total_cost_usd`. Returns `$0.00` if the field is absent. |
| `both` | Side-by-side `($X.XX cc / $Y.YY cctally) session`. Useful when comparing pricing tables. |

The legacy `ccusage` value name was renamed to `cctally`. Passing
`--cost-source ccusage` exits 2 with:

```
cctally statusline: error: argument --cost-source: invalid choice: 'ccusage' — cctally renamed it; try --cost-source cctally
```

The `today` and `block` slots always read from cctally (matching ccusage's
own contract — `today` and `block` don't exist as ccusage-side concepts).

## `-B` / `--visual-burn-rate`

Controls the burn-rate indicator appended to segment 3:

| `-B` value | Output |
|---|---|
| `off` (default) | `🔥 $X.XX/hr` |
| `emoji` | `🔥 $X.XX/hr 🟢` |
| `text` | `🔥 $X.XX/hr (Normal)` |
| `emoji-text` | `🔥 $X.XX/hr 🟢 (Normal)` |

Burn-rate bands (mirror ccusage at the time of writing):

| Band | Condition | Emoji | Text |
|---|---|---|---|
| Normal | `< $15.00/hr` | `🟢` | `Normal` |
| Moderate | `< $30.00/hr` | `🟡` | `Moderate` |
| High | `≥ $30.00/hr` | `🔴` | `High` |

## Context %

Segment 4 divides the tokens the last request put into the context window by the session's context window. Each of the two values comes from Claude Code's status-line payload when it carries a valid one, and each falls back independently:

```
context_tokens = context_window.current_usage.input_tokens
               + context_window.current_usage.cache_read_input_tokens
               + context_window.current_usage.cache_creation_input_tokens
                 (else the same three fields of the transcript's last
                  assistant message.usage, tail-read from transcript_path)
window         = context_window.context_window_size
                 (else the model fallback below)
context_pct    = context_tokens / window * 100
```

A payload value counts only when it is a finite, whole, non-negative number (never a string or a boolean), and the window must be greater than zero; a missing or `null` usage field counts as zero as long as at least one of the three is present and non-null, but any other malformed usage field discards the payload's token count, and the two payload values are validated independently. When the payload supplies the token count, the transcript is not read; when it supplies the window, the model id is not consulted. Claude Code's pre-rounded `used_percentage` / `remaining_percentage` and its `total_input_tokens` are not used.

The model fallback resolves the window from `model.id`, case-insensitively and in this order: any id ending in `[1m]` reads as 1,000,000; then, ignoring a trailing `-YYYYMMDD` snapshot date, the verified current-generation defaults `claude-opus-5-6`, `claude-sonnet-5-6`, `claude-opus-5-5`, `claude-sonnet-5-5`, `claude-haiku-5-5`, `claude-fable-5-2`, `claude-fable-5-1`, `claude-fable-5`, `claude-mythos-5-2` and `claude-mythos-5-1` read as 1,000,000; then any other id containing `sonnet`, `opus` or `haiku` reads as 200,000. That 200K default covers the prior generations (Opus 5 and 4.x, Sonnet 5 and 4.x, Haiku 4.5, Claude 3); where one of them offered a 1M window (Opus 5, Opus 4.8, Opus 4.7, Sonnet 4.5), it was an explicit `[1m]` opt-in that a bare id does not record. Any other id renders `🧠 N/A` plus a one-shot stderr warning per process (`cctally statusline: unknown model '<id>'; context % unavailable`).

No payload token count and no `transcript_path`, or no payload window and no model id, renders `🧠 N/A` silently, as does a transcript that cannot be read once the window has resolved. An unknown model id without a payload window warns (as above) before any transcript is read.

The rendered value is `int(round(context_pct))`, and the color band is chosen from that rendered integer.

Color bands (defaults — overridable via `--context-low-threshold` /
`--context-medium-threshold`):

- `pct < 50` → green
- `pct < 80` → yellow
- `pct ≥ 80` → red

## cctally extension segment

Segment 5 is cctally-specific and on by default. It renders the user's
weekly subscription consumption inline so the bash status-bar wrapper
doesn't need to maintain its own polling. The source-priority chain:

1. **Stdin `rate_limits`** (freshest). Both `five_hour` and `seven_day`
   sub-blocks are independently optional.
2. **DB-latest fallback** when stdin lacks `rate_limits` entirely: the
   newest stored five-hour reading and the newest stored weekly reading.
3. **HWM monotonic clamp** within window: percentages monotonic-up only.
   Reads the same SQL chokepoint `record-usage` writes to.

   With more than one Claude account, steps 2 and 3 use only the readings
   of the account you are signed in to, unless that account cannot be
   identified at that moment, and step 2 skips a reading whose window has
   already reset.
4. **Suppress segment 5** when the chain produces nothing.

Color bands (fixed for v1):

- `< 60%` → green
- `< 85%` → yellow
- `≥ 85%` → red

Opt out with `--no-cctally-extensions` for strict ccusage-shape output.

## `--config PATH`

Same surface as the 10 sibling Claude reporting commands (`daily`,
`monthly`, `weekly`, `session`, `blocks`, `forecast`, `range-cost`,
`cache-report`, `diff`, `project`): reads config from PATH for this
invocation only — no mutation of the persisted default at
`~/.local/share/cctally/config.json`. Missing / unreadable / non-object
JSON exits 2 with a clear stderr message.

## Configuration persistence

Four keys join `display.tz` in the cctally config:

| Key | Values | Default |
|---|---|---|
| `statusline.visual_burn_rate` | `off`, `emoji`, `text`, `emoji-text` | `off` |
| `statusline.cost_source` | `auto`, `cctally`, `cc`, `both` | `auto` |
| `statusline.cctally_extensions` | `true`, `false` | `true` |
| `statusline.usage_only` | `true`, `false` | `false` |

Precedence (high → low): CLI flag > config key > built-in default.
Invalid config values emit a one-shot stderr warning per process and
fall back to the built-in default — the hot statusline path never exits
nonzero on a config typo.

Set via `cctally config set <key> <value>`. Unset (revert to default)
via `cctally config unset <key>`.

```bash
cctally config set statusline.visual_burn_rate emoji-text
cctally config set statusline.cctally_extensions false
cctally config set statusline.usage_only true
cctally config get statusline.cost_source
```

## Exit codes

| Code | Meaning |
|---|---|
| 0 | Success. The rendered line is on stdout. Every absent stdin field degrades gracefully (e.g. `model` absent → `🤖 Unknown model`; `transcript_path` absent → `🧠 N/A`). |
| 1 | Stdin is not parseable JSON, OR the root is not a JSON object (e.g. `[]`, `42`, `"x"`). The error message is on stderr; stdout is empty. |
| 2 | argparse rejected a flag (e.g. `--cost-source ccusage`), OR `--config PATH` is missing / unreadable / non-object JSON. |

When cctally's data folder cannot be used, for example because its disk is disconnected or `cctally data-dir move` is running, the line shows only what Claude Code sent: the model, the session cost, the context share and the 5-hour and 7-day usage. Today's cost, the block cost and the burn rate are left out, because they come from that folder. It records nothing, prints no error and exits 0. `cctally data-dir` shows the cause. See [data-dir.md](data-dir.md).

## Usage persistence

After rendering, `statusline` persists the `rate_limits` object Claude Code
supplies on stdin into cctally's weekly/5h usage snapshots — through the same
`record-usage` kernel, so it fires the same percent milestones, 3-tier alerts,
and budget axis. This makes the **status line the primary automatic writer** of
usage: because Claude Code sources the live `rate_limits` as a side effect of
inference (not from `/api/oauth/usage`), usage keeps updating from active
sessions even when Anthropic's OAuth usage endpoint is rate-limiting cctally's
background poll. The OAuth poll (`hook-tick`) is now a **backfill** that only
runs when the status line has not fed recently.

Properties of the persist (all side effects — the rendered line never changes):

- **Arbitrated.** Each eligible regular-pool session atomically publishes a
  small private candidate before attempting the non-blocking reducer lock.
  The next active reducer considers the current candidates independently for
  5h and 7d, so a fresher reading is not lost merely because an older session
  rendered first. A normal advance is published on that next reducer tick.
  Equal-window decreases use a full contributor-consensus cycle to distinguish
  a genuine credit/reset from one stale session. Reset-to-zero keeps the first
  confirmed kernel attempt armed, then requires another revalidated tick before
  the existing record kernel can commit its debounce.
- **Bounded evidence.** Candidate receipt time is the only freshness signal in
  the private spool. If every active candidate is stale, cctally cannot infer
  the source's original capture order; it waits for a later live candidate or
  an authoritative observation instead of manufacturing a history ordering.
- **Concurrency-safe.** A lock loser leaves its candidate for a later active
  timer tick rather than discarding it. The reducer serializes any database
  publication, while statusline rendering itself remains non-blocking.
- **Truthful freshness.** Timer transport and selected usage are separate:
  a regular-pool statusline tick records transport liveness, but selected
  freshness advances only when the reducer or an authoritative writer has
  reconciled the database observation. This prevents an unchanged stale
  renderer from suppressing the account-wide OAuth confirmation: its
  selected-age gate never treats transport liveness alone as proof of selected
  usage.
- **Detached + fail-safe.** The write runs in a detached child so the render
  stays fast, and the whole persist is guarded so it can never break rendering.
  If `rate_limits` is absent (older Claude Code, or none supplied), the persist
  is a clean no-op and the authoritative OAuth confirmation covers that case.

OAuth and manual credit writers use the same selected-state protocol. They
write an independent per-axis recovery marker before the database operation,
then reconcile the selected control only after the operation completes. A
crash or failed write therefore stays fail-closed until the next authoritative
refresh repairs it; an equality-deduplicated database write is still a real
authoritative observation. The statusline candidate/control files contain no
session id, transcript path, model id, workspace, rendered line, or raw input.

Snapshots written this way are labeled `source=statusline`; OAuth-fed rows are
labeled `source=api`.

### One account per reading

Every status-line reading is bound to the Claude account that was active in `~/.claude.json` when that render captured it, and it is reduced, published and recorded under that account only — switching accounts between a render and the detached reducer can no longer record one account's usage under another. Candidates, pending drops, retries and tombstones are kept per account, and each account anchors its own 5-hour window, so a reset recorded for one account never moves another account's 5-hour figure. A render that cannot read the identity consistently (for example mid-switch) records nothing that tick; with no Claude account signed in, readings go to `unattributed`. OAuth refreshes (`refresh-usage`, `hook-tick`, the status-line timer's confirmation and the dashboard's in-process refresh) publish only when the account is the same after the fetch as before it.

The first current writer after upgrading records a one-time cutover in the journal. From then on, anything an older cctally process still running from before the upgrade writes — status-line candidates included — is kept out of accounting, and it pauses automatic credit, reset and drop detection until each account proves a clean reading (after an older process changed the status-line candidates, this version cannot yet confirm one, so that pause does not end on its own); `cctally doctor` reports both under `journal.legacy_writer` and `accounting.outcome_quarantine`. Restart such a process (usually a `cctally dashboard`). The same applies after a downgrade and re-upgrade: what the older release recorded after the original cutover stays excluded.

### Keeping usage fresh during subagent waits (`statusLine.refreshInterval`)

Claude Code's status-line updates are **event-driven**, so while a coordinator session waits on a long-running subagent those events go quiet: `cctally statusline` isn't invoked, and the usage snapshots stop advancing for the whole subagent run. Claude Code's documented `statusLine.refreshInterval` setting re-runs the status-line command on a fixed timer *in addition to* the event-driven updates. `cctally setup` therefore adds `"refreshInterval": 30` to a cctally-pointing `statusLine` block that doesn't already have one (see [setup.md](setup.md) for the add-when-absent / never-mutate / never-remove ownership rules), so usage keeps ticking on a 30-second cadence even during an otherwise-idle wait.

Each timer render still persists Claude Code's supplied `rate_limits` first. Because Claude Code can replay that object unchanged after Anthropic's authoritative counters have moved, the same tick also schedules a detached OAuth confirmation when selected usage is at least 25 seconds old. The hook and every concurrent Claude session share one throttle lock and marker, so this is at most one account request per timer cycle—not one request per session. A successful confirmation renews selected freshness even when the percentages are unchanged; `Retry-After` and exponential `429` backoff remain authoritative. Rendering never waits for the network request.

This is a **Claude Code `settings.json` key**, not the `cctally statusline --refresh-interval N` flag — those are unrelated. The CLI `--refresh-interval` flag is a **no-op** accepted only for `ccusage` drop-in compatibility (see the flag reference above); the timer is entirely Claude Code's, driven by `statusLine.refreshInterval` in `~/.claude/settings.json`.

Removal semantics: **deleting** the `refreshInterval` key is not durable — the next `cctally setup` re-adds `30` under the add-when-absent rule. The durable way to change or disable the cadence is to **set your own value** (e.g. a larger number, or the Claude Code minimum of `1`); setup never mutates a `refreshInterval` you set yourself.

### Bracketed context variants (`[1m]` sessions)

A bracketed model suffix such as `claude-opus-4-8[1m]` describes model or
context-window metadata; it does not change the identity of the top-level
`rate_limits.five_hour` and `rate_limits.seven_day` fields. cctally therefore
persists those account-wide observations normally, so the dashboard continues
to update on the configured status-line cadence; the bounded OAuth confirmation
closes any gap when Claude Code replays an older top-level observation.
Model-scoped limits such as Fable's separate weekly quota are distinct fields
and are never inferred from the active model ID.

For the context segment, any id ending in `[1m]` reads as a 1,000,000-token window under the generic rule in [Context %](#context-), whether or not the model is otherwise known; a payload `context_window_size` takes precedence over it.

## Antigravity status-line receipts

`cctally statusline` is Claude Code's status line. The `agy` CLI has its own, which [`cctally setup --antigravity`](setup.md#antigravity-status-line---antigravity) points at a separate stdlib receiver, `_lib_antigravity_statusline.py`. On each callback the receiver prints the compact quota line, for example `Gemini 5h 8% ↺2h10m · wk 25% ↺2d4h │ Third-party 5h 59% ↺1h2m · wk 100% ↺2d4h` (or `cctally · Antigravity quota unavailable`), and, when the frame changed or 15 seconds have passed, publishes one receipt for a detached worker to record. It never opens a database and exits within 0.9 seconds (4 seconds when it runs your own command after it).

A receipt (`v: 1`) contains exactly these fields, and nothing else from `agy`'s payload is ever read into it:

| Field | Content |
|---|---|
| `receipt_id` | `agq1-` and the first 32 hex digits of the sha256 of the rest of the receipt |
| `registration_id`, `nonce` | The setup registration, and 16 random bytes in hex |
| `captured_at` | UTC capture instant, milliseconds |
| `profile_key` | An opaque key for the `~/.gemini/antigravity-cli` root |
| `account_key` | A one-way key of the trimmed, case-folded email (at most 320 characters, exactly one `@`), or `unattributed`; the email itself is never written |
| `plan` | `free`, `plus`, `pro`, `other` or `unknown` |
| `agy_version` | `agy`'s version when it is a plain version string, otherwise `null` |
| `alert_gates`, `alert_rules` | Whether `alerts.enabled` and `alerts.quota.enabled` were both on, and the Antigravity part of `alerts.quota` (at most 4 KiB) when they were |
| `frame_state` | `ok`, `no_quota` or `malformed` |
| `buckets` | For each of `gemini-5h`, `gemini-weekly`, `3p-5h` and `3p-weekly`: `state`, and `reason`, `used_percent`, `reset_raw` and `reset_utc` where they apply |
| `diagnostics` | `unknown_buckets`, a count |

Receipts and their working files live in `<data dir>/antigravity-quota/` (mode `0700`, files `0600`) until they are recorded in the journal. `rejected.log` there keeps at most 200 structural lines (file name, size, reason, time), never receipt bytes. No session, workspace, model, conversation, rendered line or raw payload is kept.

## Examples

```bash
# Default invocation from the CC hook
cctally statusline < /tmp/cc-hook-payload.json

# Strict ccusage shape (drop the cctally extensions)
cctally statusline --no-cctally-extensions < /tmp/cc-hook-payload.json

# Subscription usage chip only
cctally statusline --usage-only < /tmp/cc-hook-payload.json

# Side-by-side cc vs. cctally cost
cctally statusline --cost-source both -B emoji-text < /tmp/cc-hook-payload.json

# Pin context % thresholds for a custom workflow
cctally statusline --context-low-threshold 40 --context-medium-threshold 70 < /tmp/cc-hook-payload.json

# Per-invocation config override (test a settings change without saving)
cctally statusline --config /tmp/custom-cctally.json < /tmp/cc-hook-payload.json
```

## See also

- `cctally record-usage` — the shared kernel that both this command (see *Usage persistence*) and authoritative OAuth confirmation feed to write `rate_limits` snapshots; also usable directly for manual replay.
- `cctally hook-tick` — internal CC hook that keeps the session-entry cache warm and shares the account-wide OAuth throttle, selected-freshness gate, and `Retry-After` / exponential `429` backoff with the status-line timer.
- `cctally blocks --active` — the same active-5h-block kernel statusline reuses for segments 2's `block` slot + segment 3's burn rate.
- `cctally claude statusline` — canonical hierarchical form.
