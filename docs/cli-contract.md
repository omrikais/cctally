# cctally CLI contract — exit codes & JSON envelope

This page documents two cross-cutting conventions that every `cctally` subcommand is expected to follow: the exit-code taxonomy and the `--json` output envelope. It is the reference for anyone scripting against cctally or adding a new subcommand. The conventions were reconciled and, where cheap, aligned in issue #279 Session 6; the deliberate exceptions are called out explicitly so they read as decisions rather than drift.

## Exit codes

cctally exit codes fall into three groups.

**`0` — success.** Every command returns `0` when it does what you asked. Read-only diagnostics that merely report state (`db status`, a healthy `doctor`) also return `0`.

**`1` — bad input in the ccusage-parity family.** The commands that are drop-in replacements for `ccusage` / `ccusage-codex` deliberately keep `ccusage`'s exit `1` on a bad `--since`/`--until` date or bad flag combination, so a script written against upstream keeps working byte-for-byte: `daily`, `monthly`, `weekly`, `session`, the Codex `codex-daily`/`codex-monthly`/`codex-weekly`/`codex-session` reports, `cctally antigravity daily`/`monthly`/`weekly`/`session`, and `blocks`. The `cctally claude …` and `cctally codex …` forms of these commands exit the same way. This is the same class of decision as the Codex dedup divergences — parity is a feature, not an oversight. Four cctally-native commands also still exit `1` on their own bad-date input as **documented legacy exceptions**, not because it is the intended convention: `cache-report` and `range-cost` route bad dates through the same exit-`1` path, and `sync-week` and `percent-breakdown` reach exit `1` via the generic uncaught-`ValueError` → `Error:` handler. The first two are cheap to convert but the latter two ride a broader uncaught-exception path whose conversion is a larger change; aligning only half would create a new inconsistency, so all four are recorded here as legacy exit-`1` surfaces and left for a follow-up rather than partially migrated. Separately, `pricing-check` uses `1` to mean **"an actionable finding exists"** — a business-logic result, not bad input — which is orthogonal to this taxonomy and documented on its own page. `quota` uses `1` the same way, for a confirmed metering-rate change, and for the same reason: it is a finding the operator must act on rather than an input the command could not read. `quota` additionally separates its own two withholding families — `3` when the data is unhealthy, a store is unavailable or a typed reason blocks the verdict, and `4` when the evidence is healthy but too thin, fragmented or unstable to fit — and its status and its exit code are independent axes, so a confirmed change can report `insufficient-history` at exit `1`. See `docs/commands/quota.md`.

**`2` — usage/validation error in a cctally-native command.** The cctally-only, spec-designed commands exit `2` on their own usage or validation errors, matching Python's own argparse convention (argparse's `parser.error()` calls `sys.exit(2)`, and an unknown subcommand or bad flag is `2`). Members: `diff`, `budget`, `five-hour-blocks`, `five-hour-breakdown`, `cctally codex percent-breakdown`, `cctally antigravity percent-breakdown`, the `cctally codex quota` and `cctally antigravity quota` commands, `pricing-check` (usage errors — distinct from its finding-code `1` above), `doctor`, `telemetry`, `config`, `record-usage`, and — **as of #279 Session 6** — `project` and `forecast`, which were previously misfiled at `1`. For Codex, Antigravity and `--source all`, `project` and `diff` still exit `1` on a bad date, week count or window token; only their Claude form exits `2` there. The shared share-flag validator (`_share_validate_args`, wired into the sixteen share-enabled commands and their provider forms) also exits `2` on a bad `--format`/`--output`/`--copy`/`--open` combination, regardless of which family the host command belongs to. This means a parity-family command such as `daily` already mixes both codes by error class: `1` for a bad date, `2` for a bad share flag.

**`3` and up — command-specific staged severity.** A handful of commands encode *which stage* failed in the exit code, and these numbers must not be flattened into the taxonomy above — reusing `2` for a generic "usage error" in one of them would collide with an already-meaningful code. These are, per command:

| Command | Codes |
| --- | --- |
| `setup` | `1` hard prerequisite failure, or an unusable data folder · `2` partial (symlinks ok, `settings.json` write failed), or an unsuitable `--data-dir` folder · `3` user declined confirmation, or `--data-dir` / `--uninstall` refused by the state of the data folder |
| `data-dir` | `3` the data folder cannot be used |
| `data-dir move` | `2` unsuitable target or wrong usage · `3` refused because of the current state, or failed; the old folder stays in use, or the message names the command that finishes the move |
| `record-credit` | `2` validation/refusal · `3` database error |
| `refresh-usage` | `2` no OAuth token · `3` network failure · `4` malformed response · `5` internal `record-usage` failure |
| `alerts test` | `1` notifier binary missing · `2` `--threshold` out of range · `3` other spawn error |
| `db skip` / `db unskip` | `1` unknown name / already-applied · `2` ambiguous bare name · `3` busy database, or a recovery file beside stats.db |
| `db unblock` | `0` cleared, or nothing blocked · `2` #146 prod-guard refusal · `3` refused because clearing could hide history, a repair is running, a recovery file could not be read, or a busy lock, move or rebuild failure |
| `db rebuild` | `0` rebuilt from the journal · `2` #146 prod-guard refusal (dev-checkout on prod stats.db) · `3` rebuild failure, a recovery file beside stats.db, or a stats.db from before the journal |
| `db rederive` | `0` preview/applied/recovered/no-op · `2` validation, conflict, missing retained source, or prod-guard refusal · `3` lock/append/cache/rebuild failure, or a recovery file beside stats.db |
| `db journal-repair` | `0` preview/applied/recovered/already-resolved · `2` selection, locked-prefix revalidation, malformed protocol, or prod-guard refusal · `3` lock/append/live-handle/rebuild failure, or a recovery file beside stats.db |
| `db recover` | `2` `--db stats` (retired — use `db rebuild`), or the cache prod-guard refusal (`--db cache` heals otherwise) |
| `db repair` | `2` missing `--yes`, healthy target, or prod-guard refusal · `3` active DB, missing recovery tool, recovery/import failure, verification failure, or a missing stats.db with a recovery file beside it |
| `db backup` | `2` invalid/existing destination, including a filesystem without hard links · `3` backup or integrity failure |
| `db prune` | `0` successful preview, no-op, or complete apply · `2` argument/configuration validation, including a malformed `storage.artifact_retention` block in **both** modes and the #146 prod-guard refusal · `3` partial apply, deletion or lock failure, or protected evidence leaving a bound unsatisfied (a blocked *preview* exits `0` with `status: "blocked"`) |
| `db reindex-search` | `1` `--check` found a search index that is out of date · `3` (staged) busy, FTS5 unavailable, an index that is still being built for the first time, a rebuild that did not converge, no room on the disk, or the store could not be opened |
| `db checkpoint` | `3` the target DB stayed busy / the WAL was not fully truncated through the timeout (`0` = drained, already-small, or DB absent) |
| `cache-sync` | `1` the cache lock is held by another process (`--prune-orphans`), another process writes the transcript index (`--prune-conversations`), a rebuild that did not finish, or a journal that cannot be written · `3` a Codex rebuild (`--rebuild`, or a pending Codex replay the sync would run) was refused because compressed rollouts could not be decoded — existing Codex data is kept |
| `tui` | `1` fatal (missing `rich`, narrow terminal, renderer crash) · `2` argument error |
| `statusline` | `1` unparseable/non-object stdin JSON · `2` argparse / `--config` error |
| share surface | `2` flag-combo error · `3` output-filename collision exhaustion, or a privacy refusal (the render detected a forbidden identifier class and, per the #503 S1 decision, fails rather than redacting — nothing is written) |

**Standalone tools under `bin/` follow the same taxonomy without being subcommands.** `bin/cctally-preflight` is a development tool invoked by path, not a `cctally` subcommand, so it is listed here only to record that it obeys the conventions above rather than inventing its own: `0` clean, `2` invalid invocation, and `3` for any detected defect **or for an inability to complete the check**. That last clause is the load-bearing one — an inability to verify fails rather than passes, so an unreadable tree is a refusal and never a silent green. It emits no `--json` envelope, because nothing consumes one. It accepts `--repo-root <DIR>` to operate on a tree other than the one containing the script, and describes its own flags under `--help`.

**The privacy refusal's stderr line.** The CLI prints `cctally: refused to write a share artifact — ` followed verbatim by the exception message, so the text after the em dash is whichever message the detector raised. There are two, and both begin with their own prefix. A document-wide class detection prints `share artifact would disclose: ` and then one comma-separated `<class> (<offending value>)` pair per detected class, each matched value truncated, at most five pairs and then `and N more`:

```
cctally: refused to write a share artifact — share artifact would disclose: absolute path (/Users/omri/repos/alpha), canonical UUID (0f9c…d21b)
```

A project display field that reached the renderer without going through preparation prints `project display fields escaped preparation: ` and then the escaped labels, comma-separated, at most five. It carries no `(value)` pairs, because the escaped values are themselves the project labels:

```
cctally: refused to write a share artifact — project display fields escaped preparation: acme-secret, other-repo
```

**Every command exits `3` when the data folder cannot be used.** This covers a folder whose disk is disconnected, one that is being moved or set up, and one that is not the recorded folder. The command writes nothing and names the cause and the next step. `hook-tick` and the status line stay quiet and exit `0`, `setup` exits `1`, and `doctor` reports the state as a failed check. See [data-dir](commands/data-dir.md).

**Codex reads exit `3` when compressed history cannot be decoded.** Codex compresses older rollouts to `rollout-….jsonl.zst`, which cctally reads with Python 3.14's `compression.zstd` or the `backports.zstd` package. When a Codex report has to read rollouts directly because the cache cannot be used, and compressed rollouts cannot be decoded, it prints `Codex totals are unavailable because compressed history could not be decoded.` and exits `3` instead of printing totals that silently leave that history out. This applies to `codex-daily`, `codex-monthly`, `codex-weekly`, `codex-session`, their `cctally codex …` forms, and the `--source codex` and `--source all` forms of `diff`, `range-cost`, `cache-report` and `report` when they use the accounting fallback, plus `budget` when a Codex budget is configured. The qualified project reader (`project`, or `range-cost` with a project filter) requires cached project metadata and reports that metadata unavailable instead of falling back to direct rollouts.

**Codex reads exit `3` when `cache.db` stays busy.** A Codex report syncs the Codex cache before it reads it. When another process is writing `cache.db` at that moment, the report waits for that write to finish, up to the cache's busy timeout (15 seconds) for each of its own writes, and then prints complete totals. If `cache.db` is still write-locked when a wait ends, the report prints `Codex totals are unavailable because cache.db stayed busy; try again.` and exits `3`, without printing any totals; the Codex history committed before the wait stays in the cache, and the next run continues from it. A refusal can take about twice the busy timeout, because the report waits once more while it undoes its unfinished sync. This applies to `codex-daily`, `codex-monthly`, `codex-weekly` (including `--current-window`), `codex-session`, their `cctally codex …` forms, `budget` when a Codex budget is configured, and the `--source codex` and `--source all` forms of `project`, `diff --sync`, `range-cost`, `cache-report` and `report`; under `--source all` no section is printed, Claude's and Antigravity's included. The Codex quota views that sync first (`codex quota history`, `statusline`, `forecast`, `blocks` and `breakdown`, and `codex percent-breakdown --sync`) print `Codex quota is unavailable because cache.db stayed busy; try again.` and exit `3`. Contention on cctally's own Codex writer lock (another cctally process already syncing Codex) is different and unchanged: the report reads the rollouts directly and prints complete totals.

**`codex quota breakdown` exits `3` when the quota read is withheld.** While a quota history recovery is pending, or quota placement is unfinished, the Codex quota views withhold history instead of presenting a partial one. `history`, `statusline`, `forecast` and `blocks` exit `0` with their array empty and a top-level `withheldReason` (`quotaRecoveryPending` or `quotaPlacementPending`) in `--json`, and their human output says the quota is withheld. `breakdown` cannot resolve its block from a withheld read, so it exits `3` with a version-2 unavailable response carrying `withheldReason`, the requested `speed` and `milestones: []`, without `identity` or `block`. Options that need no data, such as `--reset-at`, are still validated first, and a malformed one stays exit `2`. An available read never carries the field. `codex percent-breakdown` and `codex weekly --current-window` exit `3` in the same state and say why on stderr, with nothing on stdout.

**Claude reports exit `3` when `cache.db` stays busy.** A Claude report syncs the Claude cache before it reads it. When another process is writing `cache.db` at that moment, the report waits for that write to finish, up to the cache's busy timeout (15 seconds), and then prints complete totals. If `cache.db` is still write-locked when the wait ends, the report prints `Claude totals are unavailable because cache.db stayed busy; try again.` and exits `3`, without printing any totals; the whole transcript files the sync committed before the wait stay in the cache, and the next run continues from them. After that wait, nothing else the report does waits for `cache.db` again, so a refusal takes about one busy timeout, plus any wait an earlier best-effort step of the same command already spent (for example the Codex cache step of `report`, `forecast` or `budget`). This applies to `daily`, `monthly`, `weekly`, `session`, `blocks`, their `cctally claude …` forms, `forecast`, `report` (including `--sync-current`), `budget`, `sync-week`, the default, `--source claude` and `--source all` forms of `project`, `diff --sync`, `range-cost` and `cache-report`, and the `--debug` reports of `five-hour-blocks`, `cache-report` and `diff`; under `--source all` no section is printed. A Codex command that meets the same busy while it applies a pending Claude update prints its own Codex sentence instead.

**Stats-index open failures are exit `3` for every stats-reading command.** Since the DB journal redesign (§7.1) `stats.db` is a disposable journal index; a `StatsEpochMismatchError` (a version-mismatched stats.db with no journal to rebuild from) or a `StatsDbCorruptError` (corruption the auto-heal could not resolve) is caught before the generic `DatabaseError` handler and returns `3` with one-line guidance, on whichever command opened the DB. The normal mismatch/corruption case never reaches here — it self-heals by rebuild on open. A `StatsDbMaintenanceError` is exit `3` as well: maintenance is running, or a leftover recovery file keeps commands out, and then the message names `cctally db unblock --db stats`.

## JSON envelope (`--json`)

**camelCase `schemaVersion` for every current and future adoption.** Reporting `--json` payloads carry a top-level `schemaVersion` integer, rendered **first** (insertion order controls `json.dumps` output order, so the key is always at the top of the payload). The single home for stamping it is `bin/_lib_json_envelope.py::stamp_schema_version`, which returns a shallow copy with the key inserted first and never mutates its input. As of #279 Session 6 the following surfaces carry `schemaVersion: 1`: `daily` / `daily --instances` / `monthly` / `weekly` / `session`, the Codex `codex-daily`/`codex-monthly`/`codex-weekly`/`codex-session` reports, `blocks`, `report` (a.k.a. `dollar-per-percent`), `project`, `range-cost`, `cache-report`, `percent-breakdown`, `cctally codex percent-breakdown`, `sync-week`, `telemetry`, `db journal-repair`, `db reindex-search`, `data-dir` and `data-dir move`, and the `budget set`/`unset` actions — plus the surfaces that already carried it (`five-hour-blocks`, `five-hour-breakdown`, `budget` status, `record-credit`, `pricing-check`). The envelope holds on **empty and error** payloads too, not just the happy path, so a consumer that keys on `schemaVersion` never loses it exactly when the result is empty.

**Versions above 1.** `codex quota breakdown` uses `schemaVersion: 2`. Its `speed` field identifies the requested mode, including `auto` for per-request pricing. Version 1 reported one effective tier for the entire breakdown. The other quota leaves remain at version 1. The optional top-level `withheldReason` on every `codex quota` leaf is additive and changes no version; a withheld `breakdown` omits `identity` and `block`, which only an available block carries.

`codex weekly` uses `schemaVersion: 2` for its default, weeks from one quota reset to the next. Version 1 listed calendar weeks, so the meaning of a row and of `week` changed. Every version 2 payload, the empty one included, has `weekBasis: "reset"` and `sections`, and a row's identity is `(section, weekStartAt)`. `--calendar-weeks` and `--current-window` stay at version 1; `--calendar-weeks` adds `weekBasis: "calendar"` and `weekStartDay`, also on `weekly`.

`antigravity weekly` uses `schemaVersion: 2` for its default in the same way, with `unassigned` beside `sections` for usage that no section counts, `status` and `coverage` as before, and `"withheldReason": "quotaResetsPending"` on a section whose stored readings are still being checked (exit `0`). Its `--calendar-weeks` stays at version 1 with the same two added keys. An unreadable quota history exits `3`.

`antigravity quota breakdown` and `antigravity percent-breakdown` use `schemaVersion: 2` as well. When Google gave quota back inside a weekly window, version 2 lists the milestones of one segment, the last one unless `--segment` names another, and counts their cost from that segment's start; version 1 listed the whole window. `segments` and `selectedSegment` are always present. The other `antigravity quota` leaves stay at version 1: their new keys appear only when a reset counts, and `"withheldReason": "quotaResetsPending"` with an empty list and exit `0` says that stored readings are still being checked. In that state both breakdowns and a `reset` change exit `3`.

`forecast --json` carries `schemaVersion: 2` (#661 S2). `final_percent_low`, `final_percent_high` and `week_avg_projection_pct` changed from always-number to nullable, and their meaning changed from raw-derived to corrected-derived: every projection is now measured from the ceiling-corrected reading rather than from the displayed one, and a right-censored meter withholds them entirely. The paragraph below classifies a changed value type and a changed value meaning as breaking, and this change is both. The companion keys `current.weekly_percent_corrected`, `current.weekly_percent_interval`, `forecast.right_censored`, `forecast.projection_basis`, `forecast.projection_code` and `forecast.calibration_code` are additive and would not on their own have required the bump.

`project --json` also carries `schemaVersion: 2` (#661 S2). `attributedUsedPercent` and `costPerPercent` keep their spellings and change their MEANING, from a project's share of the window's dollars scaled by the week's meter reading to modelled weekly quota — the project's own weighted token units over the fitted units-per-point. A changed value meaning is breaking on its own. The additive keys are the payload-level `attribution` block, which states the basis, the typed cause when modelled quota was not reached, and the four quantities §5.2 of the S2 spec names, plus the per-row `attributionBasis`. A v1 consumer that read `attributedUsedPercent` as a cost share must now read `attribution.basis` to know which measure it holds: on an install with no fitted calibration the basis is `cost-share` and the value is unchanged.

`setup --json` carries `schema_version: 2` on its frozen snake-case spelling. Version 2 retired the emitted `installed_review_required` state and changed `codex_hooks.roots[].changes` from an integer to a nested per-event object of added / removed / unchanged counts. Retiring an emitted enum value and changing a value's type are both breaking, so the additive-evolution rule below does not cover either. The additive keys alongside them — `codex_hooks.enabled_count`, `codex_hooks.all_roots_enabled`, and the new `installed_enabled` / `installed_disabled` / `installed_untrusted` / `installed_unverified` states — would not on their own have required the bump. All six construction sites carry the version, including the uninstall error and purge-decline branches, and the Codex-hook slot-collision refusal, which emits a v2 envelope at exit 1 rather than degrading to stderr only.

**Row identity inside a payload.** A `schemaVersion` states the shape of the document, not that any single key is unique across a list. Several surfaces emit a list whose rows can repeat a key. `weekly --json` and `report --json` both render an in-place-credited week as **one row per billing cycle** — `n` credits in one week produce `n + 1` rows — all sharing one `week` / `weekStartDate` (the billing-cycle join key into `weekly_usage_snapshots.week_start_date`, which a credit does not move) and distinguished by `weekStartAt`. A single credit therefore yields two rows and a twice-credited week yields three. A row's identity there is the pair `(week, weekStartAt)`. Building a dict keyed on `week` alone drops every row but the last and under-reports that week's spend. `report` has emitted this pair since v1.7.2 under `schemaVersion: 1`; `weekly` joined it without a bump, and #750 S3 raised the row count from a fixed two to `n + 1` without a bump either, because in all three cases what changed is a uniqueness property the contract never stated, not a key's type or meaning — the identity rule `(week, weekStartAt)` is unchanged and a consumer that already honoured it needs no edit. Two more lists can repeat a key inside one window: `milestones` in `antigravity quota breakdown --json` and in `antigravity percent-breakdown --json`. When the quota cycle has a credit, each percent can appear once per credit segment, every milestone carries a `segment` number, and its identity is `(segment, percent)`, or `(segment, percentThreshold)` in `percent-breakdown`. A cycle without a credit has no `segment` and no repeated percent. `five-hour-breakdown --json` repeats its thresholds across credit segments in the same way, and all three stay at `schemaVersion: 1`.

**Frozen legacy spellings.** Some surfaces shipped a different key before the convention was settled. These are frozen as-is — no dual-emit, no deprecation, no renaming — and consumers must accept them: `diff`, `doctor`, `db status`, `refresh-usage`, and `setup` emit snake_case `schema_version`; `update --check --json` emits `_schema`. New adoptions always use camelCase `schemaVersion`; the legacy spellings are grandfathered, not a precedent.

**Additive evolution.** Adding an optional key to a payload never bumps `schemaVersion` — consumers **MUST tolerate unknown keys** (the same contract `diff` already states repo-wide). Only a breaking shape change (removing or renaming a key, changing a value's type or meaning) bumps the version. This is why the `schemaVersion` addition itself is a non-breaking change: deleting the key from any stamped payload reproduces the pre-#279 bytes exactly.

**Deliberate parity departures & non-envelope surfaces.** The Codex empty-result sentinel (`codex-{daily,monthly,session}` with no data) is byte-exact `ccusage-codex` parity and uses compact `separators=(",", ":")`; it is stamped anyway, so its stamped-empty form is a documented departure from upstream (the compact formatting is preserved, only the leading `schemaVersion` is added). Two `--json`-ish surfaces are intentionally **not** envelopes and are not adoption targets: `range-cost --total-only --json` prints a bare number (the `--total-only` precedence wins before `args.json`), and `update --dry-run --json` emits an **NDJSON stream** (one JSON object per step, not a single document).

**Known-unversioned remainder.** `config get` / `config set --json` are the one reporting-adjacent `--json` surface left unversioned. Config's JSON is a CRUD echo of the written/read value, not a reporting payload, and it has no shared chokepoint — the key is emitted ad-hoc at ~14 per-key sites, making it the single most expensive retrofit for the least benefit (it fails the "all *reporting* `--json` surfaces" scope). `config unset` has no `--json` flag at all. Adopt `schemaVersion` here opportunistically only if config's JSON ever changes shape.

## Provider commands

`cctally claude`, `cctally codex` and `cctally antigravity` follow one template. Codex supplies the skeleton, and it is a minimum: a provider keeps every command and option that only it can offer. `tests/test_subgroup_routing.py` compares the parser with this template in both directions. It fails when a provider lacks a shared command or option, or has one the template does not know, unless the test records the reason, and it fails when a recorded reason no longer applies.

### Commands

Each group lists the shared commands in this order and its own commands after them.

| Pillar | Command | `claude` | `codex` | `antigravity` |
| --- | --- | --- | --- | --- |
| Accounting | `daily`, `monthly`, `weekly`, `session` | yes | yes | yes |
| Analytics | `project`, `diff`, `range-cost`, `cache-report`, `report`, `explain` | yes | yes | yes |
| Quota | `percent-breakdown` | yes | yes | yes |
| Quota | `quota forecast`, `quota blocks`, `quota breakdown` | yes | yes | yes |
| Quota | `quota history`, `quota statusline` | no | yes | yes |
| Quota | `quota reset` | yes | no | yes |
| Quota | `quota rate` | yes | no | no |
| Own | `blocks`, `statusline` | yes | no | no |

The gaps have reasons. cctally keeps no list of single Claude readings to show as a history, and Claude's status line is `cctally claude statusline`. Codex names each quota window itself, so there is no reset to record by hand. Only Claude has a metering rate to calibrate. `blocks` and `statusline` replace ccusage commands that exist for Claude alone.

### Flat names

The flat commands stay, and none is deprecated. A Claude command and the `codex-*` reports run the same code under both names, so output and exit code are identical and only `--help` differs. Six Claude commands have a flat name that differs from the grouped one:

| Grouped | Flat |
| --- | --- |
| `cctally claude percent-breakdown` | `cctally percent-breakdown` |
| `cctally claude quota forecast` | `cctally forecast` |
| `cctally claude quota blocks` | `cctally five-hour-blocks` |
| `cctally claude quota breakdown` | `cctally five-hour-breakdown` |
| `cctally claude quota reset` | `cctally record-credit` |
| `cctally claude quota rate` | `cctally quota` |

`cctally quota` is the calibration of the metering rate. `cctally claude quota` only groups commands, and without one of them it is a usage error (exit `2`).

Code that asks which command runs reads `args.command`, which carries the flat name under both spellings. `CLAUDE_FLAT_COMMANDS` in `bin/_cctally_parser.py` is the one mapping, and `resolve_flat_command()` applies it to raw arguments.

### Options

- **A fixed provider offers only what it can use.** A command under a group has no `--source`, and it omits an option that its provider would refuse or ignore. ccusage compatibility options are the exception. An omitted option exits `2` as an unrecognized argument, also with a value that would have changed nothing, such as `--speed auto` under `claude`. The flat command with `--source` keeps every option and its own message.
- **`--tz`** is on every command that prints a time or reads a calendar date, and an unknown zone exits `2` before any work. `range-cost` has none: it prints no time, and a bound without an offset is read in the computer's zone. `claude quota rate` and `claude quota reset` have none either, because they read and print UTC or plain dates.
- **`--no-color`** is on every command of the three groups and on the flat commands that share their code. It wins over `FORCE_COLOR` and `NO_COLOR`. `--noColor` is the ccusage spelling on the Codex and Antigravity accounting reports, with the same effect.
- **`--json`** is on every report. A time in it is always UTC, written with `Z` or with `+00:00`, whatever `--tz` says. `--tz` still decides which day an entry belongs to and how a date bound is read, so the rows of a JSON report can change with it.
- **`--account`** is on every report whose provider can tell accounts apart for that view. `claude blocks` has none, because the ccusage view groups the activity of all accounts; `claude quota blocks` has it.
- **Share options**, with `--reveal-projects`, are on every shareable command, also where the artifact names no project.

| Under | Not offered |
| --- | --- |
| `claude project`, `diff`, `range-cost`, `cache-report`, `report`, `explain` | `--speed` |
| `codex project`, `diff`, `range-cost`, `cache-report`, `report` | `--account` |
| `antigravity project`, `diff`, `range-cost`, `cache-report`, `explain` | `--speed`, `--account` |
| `codex range-cost` | `-m/--mode` |
| `antigravity range-cost` | `-m/--mode`, `--total-only` |
| `codex cache-report`, `antigravity cache-report` | `--anomaly-threshold-pp`, `--anomaly-window-days`, `--no-anomaly` |
| `antigravity report` | `--detail`, `--sync-current`, `--speed` |

`cache-report --sort` takes `date`, `recent` and `cost` everywhere, `net`, `cache` and `anomaly` under `claude`, and `reuse` under `codex`. `budget` stays flat-only (no `<provider> budget` group form) and accepts `--source` as an alias of `--vendor`.

### Time zones of the quota views

The Codex and Antigravity quota commands and `antigravity report` print times in `--tz`, else in `display.tz` when the configuration sets it, else in UTC. UTC text ends in `Z`; any other zone prints a numeric offset, such as `2027-01-04T08:57:20+02:00`. A date without a time in `--since` or `--until` is read in `--tz` when it is given. A naive `--as-of` or `--reset-at` stays UTC, and the commands that a view suggests keep their UTC value.

### What differs on purpose

- A bad `--since` or `--until` exits `1` in the accounting reports, as in ccusage, and `2` in the Codex and Antigravity quota commands.
- `--until` includes the whole day in the accounting reports and in `claude quota blocks`. It is exclusive in the Codex and Antigravity quota commands.
- `budget --json` and the other frozen surfaces above keep their spelling.
- Error messages keep the prefix of the command that prints them, and `setup` and `alerts` keep the names of their provider switches.

## Adding a subcommand

Registration in `bin/_cctally_parser.py` is table-driven: `build_parser()` iterates an ordered `_REGISTRATION` table, so adding a command is a two-part change in one file — write a `_build_<cmd>_parser(subparsers, name, *, help_text, xref=None)` builder (resolving `c = _cctally()` **inside** the function, never at import time) and add its row to the table at the position where you want it to appear in `--help` (table order is registration order is help order). A command that also exists under a provider group has one row, for its flat form, and most of these rows carry the `xref` line that names the grouped form. The group's own builder adds the grouped form with the same command builder, in the order and with the options that [Provider commands](#provider-commands) sets. A hidden command sets `help=argparse.SUPPRESS` on its `add_parser` call inside the builder; the `__preview` maintainer command additionally carries a call-time `predicate` so the public-mirror parser shape omits it. If the new command has a `--json` surface, stamp it via `stamp_schema_version` per the envelope convention above; if it has bad-input paths, pick its exit code per the taxonomy above (a new cctally-native command uses `2`).
