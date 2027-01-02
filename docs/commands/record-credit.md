# `record-credit`

Record an **in-place weekly (7d) credit** — a case where Anthropic lowered your 7-day usage counter mid-window *without* a clean reset to zero — and repair the local data so reports and the statusline read the credited value instead of the stale pre-credit high-water mark.

> Also [`cctally claude quota reset`](claude.md): the same command under the provider group.

## Synopsis

```
cctally record-credit
    --to TO
    [--from FROM]
    [--at AT]
    [--week WEEK]
    [--dry-run] [--yes] [--force] [--no-color] [--json]
```

## Purpose

cctally already auto-detects two shapes of an in-place weekly credit during `record-usage`: a **big drop** (≥25 percentage points, fired immediately) and a **reset-to-zero** (post-value ≤1%, debounced). A real incident on 2026-06-19 fell between the cracks: the weekly counter changed **46% → 31%**, a 15pp drop whose post-value is nowhere near zero. That is below the 25pp threshold and is not a zero-collapse, so neither auto-detector fires — and the write-site monotonicity clamp then treats the lower 31% reading as a lagging-replica regression and refuses to store it, leaving every display pinned at the stale 46%.

The 25pp threshold is deliberate: a slightly-behind API replica reports a marginally-lower number, and a 15pp drop is fundamentally ambiguous from percent-shape alone, so lowering the threshold would reintroduce exactly the false positives it guards against. `record-credit` is the deterministic, user-asserted escape hatch: you state the credit explicitly (zero false-positive risk), and the command repairs the local data so every current-week surface reads the credited value.

**Same week — no re-anchor.** A partial credit is *not* a reset: the week keeps its original boundaries (e.g. `2026-06-13 → 2026-06-20`); only the running 7d percent steps down (46 → 31, then climbs again as usage resumes). `record-credit` records this by writing a row to `weekly_credit_floors` — a clamp *floor* for the current week — and **does not** write a `week_reset_events` row, so the window-resolution code never re-anchors the week to the credit moment (which would otherwise show a spurious "new week" and corrupt the forecast rate). The four MAX-clamp sites that derive the current 7d percent (the statusline 7d high-water mark, the `record-usage` write-site monotonic clamp, the `--from` default helper, and `project`'s per-week usage) consult the union of `week_reset_events` + `weekly_credit_floors` and floor the displayed value to the post-credit reading while the window stays put.

This is distinct from the **≥25pp / reset-to-zero auto-detected** credit, which still re-anchors the week (it writes a `week_reset_events` row). Unifying that path onto the same same-window model is a deliberate, separate decision and is out of scope here.

This command is weekly/7d only. The 5-hour dimension has its own auto-detection and is out of scope.

## When to use it

- The 7d percent the statusline / `report` / dashboard shows is stuck at an old peak after Anthropic lowered your weekly usage mid-window by a sub-25pp, non-zero amount (e.g. 46% → 31%).
- Use `--dry-run` first to eyeball the plan; then re-run with `--yes` to apply.

## Options

| Flag | Required | Default | Description |
| --- | --- | --- | --- |
| `--to FLOAT` | yes | — | New post-credit weekly %. Must be in `[0, 100]` and strictly **less than** `--from` (a credit is a decrease). |
| `--from FLOAT` | no | current reset-aware HWM for the week | Pre-credit baseline. By default resolved to the same floored `MAX(weekly_percent)` the statusline and the write-site clamp use, so it matches what you currently see. When a credit floor already exists for the week (completion or `--force`), the default instead comes from that floor's recorded pre-credit value. |
| `--at ISO` | no | now | Effective credit moment, recorded to the exact second (sub-second precision is dropped) as the credit floor's timestamp. Readings captured before it stay genuine pre-credit history. **Naive timestamps are treated as UTC** (not host-local). Must be within the resolved week window and not in the future. |
| `--week DATE` | no | the snapshot week whose window contains `--at`/now | `week_start_date` as `YYYY-MM-DD`. The default resolves the week window **containing `--at`** (correct at a reset edge, where the most-recent snapshot can belong to a just-ended week). If no snapshot week contains `--at`, the command refuses and points at `--week`. |
| `--dry-run` | no | off | Print the plan, write nothing, exit 0. Works with or without `--json`, on a TTY or not. |
| `--yes` | no | off | Apply without the confirm prompt. |
| `--force` | no | off | Re-record when a credit is already **fully** recorded for the week. Deletes only that week's command-owned (`source='record-credit'`) snapshots and its `weekly_credit_floors` row(s), then re-records. Never touches real status-line snapshots, and never `week_reset_events` or `percent_milestones` (a partial credit writes neither). |
| `--no-color` | no | off | Accepted on every provider command. This output has no color. |
| `--json` | no | off | Machine output, `schemaVersion: 1`. Must be paired with `--yes` (apply) or `--dry-run` (preview); otherwise refused. |

## Confirm matrix

`record-credit` writes to the real database, so it never applies silently. `--dry-run` previews and writes nothing. `--yes` applies without prompting. With neither flag on a TTY it prints the preview and asks `Proceed? [y/N]` — anything other than `y`/`yes` (including EOF) aborts with exit 0 and nothing written. With neither flag on a non-TTY it refuses (exit 2) rather than hang. `--json` never prompts and must be paired with `--yes` or `--dry-run`.

## Worked example (46% → 31%)

```bash
# 1. Preview the plan (nothing written).
cctally record-credit --to 31 --dry-run

# 2. Apply.
cctally record-credit --to 31 --yes
```

The dry-run prints a preview like:

```
record-credit — weekly in-place credit
  week:          2026-06-13 -> 2026-06-20 05:00 UTC
  from -> to:    46% -> 31%   (from: current HWM)
  effective:     2026-06-19 14:37:00 UTC
  writes:
    + weekly_credit_floors  (effective=2026-06-19T14:37:00+00:00, pre_credit=46)
    ~ hwm-7d                46 -> 31
    - stale replays         0 rows
    + snapshot              captured=2026-06-19T14:37:00Z, weekly_percent=31
  note: same week — no window re-anchor (no week_reset_events row)
  (dry-run — nothing written)
```

After applying, `cctally report` (and the statusline / dashboard) read **31%** for the current week, the pre-credit 46% rows are preserved as history, a `weekly_credit_floors` row records the credit, and the week keeps its original `2026-06-13 → 2026-06-20` boundaries (no re-anchor). As real usage resumes, the next `record-usage` tick at a value below the pre-credit peak (e.g. 37%) is stored normally rather than suppressed by the monotonic clamp.

## `--json` envelope

`--json --yes` emits the applied envelope (and `--json --dry-run` emits the equivalent plan with `applied: false`, `dryRun: true`). All datetimes are UTC (`…Z`):

```json
{
  "schemaVersion": 1,
  "applied": true,
  "dryRun": false,
  "forced": false,
  "week": {
    "weekStartDate": "2026-06-13",
    "weekStartAt": "2026-06-13T05:00:00Z",
    "weekEndAt": "2026-06-20T05:00:00Z"
  },
  "credit": {
    "fromPct": 46.0,
    "toPct": 31.0,
    "fromSource": "hwm",
    "effectiveAtUtc": "2026-06-19T14:37:00Z"
  },
  "actions": {
    "creditFloorInserted": true,
    "hwm7dBefore": 46.0,
    "hwm7dAfter": 31.0,
    "staleReplaysDeleted": 0,
    "postCreditSnapshotInserted": true
  }
}
```

`fromSource` is `hwm` (defaulted, first credit), `explicit` (user-supplied `--from`), or `prior_credit` (defaulted on a completion / `--force` re-apply, read from the existing `weekly_credit_floors` row). `staleReplaysDeleted` (and the preview's `stale replays` line) counts every stale pre-credit row the credit retires. A retired row that also carries its own 5-hour reading is kept as a weekly-held row, so its weekly value stops counting while its 5-hour reading stays; the count can therefore exceed the number of rows actually deleted. Validation and refusal errors stay plain-text on stderr even under `--json`, so consumers should check the exit code, not stdout.

## Re-running: completion, refuse, and `--force`

Because the underlying repair commits the credit floor and cleanup *before* the post-credit snapshot, a crash in between can leave a **half-applied** credit (floor row present, no snapshot — every post-credit read then sees an empty segment). A plain rerun (no `--force`) detects this and **finishes it** — no special flag needed, and it **reuses the existing floor's effective moment** rather than taking the rerun's own `--at`, so a rerun at a later wall-clock can't strand stale pre-credit readings inside the floored window. A credit recorded by an earlier release keeps its stored hour-floored moment. Whenever the reused moment differs from the rerun's `--at` (an earlier release's hour-floored credit, or a half-applied credit first recorded at another `--at`), the preview's `effective:` line shows `(floored from …)` naming the rerun's `--at`.

A **fully-applied** credit (floor row plus a command-owned snapshot) is **refused by default** (exit 2), naming the recorded pre-credit value and effective time. Pass `--force` for a clean re-do: it deletes only that week's `source='record-credit'` synthetic rows and its `weekly_credit_floors` row(s) — never your real status-line snapshots, and never `week_reset_events` or `percent_milestones` — and then re-records.

## Exit codes

- `0` — success, including `--dry-run` and an interactive decline.
- `2` — validation error (out-of-range, `--to >= --from`, future/out-of-window `--at`, no snapshot week, `--json` without `--yes`/`--dry-run`, non-TTY without `--yes`/`--dry-run`) or a refused already-fully-applied credit.
- `3` — a database error.

## Notes

- "Now" routes through the same `CCTALLY_AS_OF` testing hook the other reporting commands use.
- The effective credit moment is the exact `--at` second, and the synthetic snapshot is captured at that same second, so the floored `MAX` always includes it while readings captured before `--at` are kept as genuine pre-credit history. Earlier releases floored the moment to the hour, which could retire genuine readings taken between the top of the hour and `--at` and count them as post-credit; credits recorded then keep their stored hour-floored moment.
- Milestones are **untouched**: a partial credit writes no `week_reset_events` row, so the milestone segmentation (keyed on `reset_event_id`) never fires — the percent milestones you already crossed (e.g. 32–46%) correctly don't re-fire, and the credit doesn't undo the cost already spent. Milestones above `--to` re-fire normally as you re-climb.
- The credit lowers a clamp floor only; it does **not** re-anchor the week. Known limitation: the *historical* "final %" of a credited *past* week (as used by the forecast trailing-4-week $/% median and the `diff` multi-week average) still reads the pre-credit `MAX` — deciding the right $/%-denominator for a credited past week is a separate question scoped out of this command, which targets the current-week display.
- No schema migration is involved. The `weekly_credit_floors` table is created via `CREATE TABLE IF NOT EXISTS` in the normal schema init (no `user_version` bump), so a dev/worktree binary can still open and repair the production DB.

## See also

- [`record-usage`](record-usage.md) — the ingestion path whose auto-detector this command complements
- [`report`](report.md) — joins usage snapshots with cost; the surface that reflects the repair
- [`percent-breakdown`](percent-breakdown.md) — per-percent milestones for a week
