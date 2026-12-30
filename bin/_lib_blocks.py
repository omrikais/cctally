"""5-hour activity block grouping + JSON serialization.

Pure-fn layer (no I/O at import time): holds the `Block` dataclass and
the four helpers that group a sorted `UsageEntry` list into per-block
aggregates (`_aggregate_block`), assemble a non-gap block from those
aggregates (`_build_activity_block`), drive the recorded + heuristic
grouping pass (`_group_entries_into_blocks`), and serialize the result
to ccusage-compatible JSON (`_blocks_to_json`).

The 5-hour window constant (`BLOCK_DURATION`) and the hour-floor helper
(`_floor_to_hour`) move along with the rest of the block-grouping
domain: both are referenced from non-extracted callers in bin/cctally
(week-reset bookkeeping, dashboard plumbing) which now resolve them
through the re-export block — same identity, same value, zero behavior
change.

Sibling dependencies (loaded at module-load time via `_load_lib`):
  * `_lib_jsonl.UsageEntry` — typing + the dataclass the aggregator
    iterates over.
  * `_lib_pricing._calculate_entry_cost` — per-entry cost computation
    inside `_aggregate_block`.

This is a pure-domain leaf in the sibling graph; **zero call-time
back-references to `bin/cctally`**. No `_cctally()` accessor needed.

`bin/cctally` re-exports every public symbol below so the ~10 internal
call sites + SourceFileLoader-based tests
(`tests/test_dashboard_api_block`, `tests/test_blocks_recorded_anchor`)
resolve unchanged.

Spec: docs/superpowers/specs/2026-05-13-bin-cctally-split-design.md
"""
from __future__ import annotations

import bisect
import datetime as dt
import json
import pathlib
import re
import sys
from dataclasses import dataclass
from typing import Any


def _load_lib(name: str):
    cached = sys.modules.get(name)
    if cached is not None:
        return cached
    import importlib.util as _ilu
    p = pathlib.Path(__file__).resolve().parent / f"{name}.py"
    spec = _ilu.spec_from_file_location(name, p)
    mod = _ilu.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


_lib_jsonl = _load_lib("_lib_jsonl")
UsageEntry = _lib_jsonl.UsageEntry

_lib_pricing = _load_lib("_lib_pricing")
_calculate_entry_cost = _lib_pricing._calculate_entry_cost

# JSON wire-format kernel — the additive camelCase schemaVersion stamp
# (#279 S6 W1; convention docs/cli-contract.md).
_lib_json_envelope = _load_lib("_lib_json_envelope")
stamp_schema_version = _lib_json_envelope.stamp_schema_version


@dataclass
class Block:
    start_time: dt.datetime       # Block start, floored to hour
    end_time: dt.datetime         # start_time + 5h
    actual_end_time: dt.datetime | None  # Timestamp of last entry
    is_active: bool
    is_gap: bool
    entries_count: int
    input_tokens: int
    output_tokens: int
    cache_creation_tokens: int
    cache_read_tokens: int
    total_tokens: int
    cost_usd: float
    models: list[str]             # Full model names (e.g. "claude-opus-4-6")
    burn_rate: dict[str, float] | None
    projection: dict[str, Any] | None
    anchor: str = "heuristic"     # "recorded" | "heuristic" — gap rows keep default


def _floor_to_hour(ts: dt.datetime) -> dt.datetime:
    """Floor a datetime to the start of its hour."""
    return ts.replace(minute=0, second=0, microsecond=0)


BLOCK_DURATION = dt.timedelta(hours=5)


@dataclass(frozen=True)
class OwnedWindow:
    """One candidate owner of an entry: a canonical five-hour interval.

    `key` is the window's canonical identity — the floored anchor
    ``R`` on the grouping path, the ``five_hour_window_key`` on the
    persisted path, a native block key in the diagnosis sources. It is
    opaque to the rule apart from the tie-break below.
    """
    key: Any
    start: dt.datetime
    reset: dt.datetime


def _canonical_key_order(key: Any) -> tuple:
    """A total order over canonical keys of the shapes this repo uses.

    Datetimes, numbers and everything else each order among themselves and
    never against each other, so a heterogeneous set still sorts without
    raising.
    """
    if isinstance(key, dt.datetime):
        # A naive key is read as UTC, explicitly. `astimezone` on a naive
        # datetime reads it as HOST-LOCAL, which would make the tie-break
        # depend on where the process runs. Every caller passes an aware
        # datetime today, and this states the rule rather than leaving it
        # latent (#769 S2 review P3-5). UTC is the repository's reading of
        # a naive moment elsewhere too (`--block-start`).
        moment = key if key.tzinfo is not None else key.replace(
            tzinfo=dt.timezone.utc,
        )
        return (0, moment.astimezone(dt.timezone.utc).isoformat(), 0.0, "")
    if isinstance(key, bool):
        return (2, "", 0.0, str(key))
    if isinstance(key, (int, float)):
        return (1, "", float(key), "")
    return (2, "", 0.0, str(key))


def _window_order(window: OwnedWindow) -> tuple:
    """Earliest reset first; an equal reset breaks by canonical key."""
    return (window.reset,) + _canonical_key_order(window.key)


def _entry_timestamp(entry: Any) -> dt.datetime:
    # `datetime` carries a `timestamp` METHOD, so the datetime case is
    # tested first rather than reached through getattr.
    if isinstance(entry, dt.datetime):
        return entry
    return entry.timestamp


def resolve_owning_window(entry: Any, windows) -> "OwnedWindow | None":
    """Return the one window that owns `entry`, or None (issue #751a).

    An entry belongs to the containing half-open interval ``[start,
    reset)`` whose reset is EARLIEST; an equal reset breaks
    deterministically by canonical key. The result does not depend on the
    order `windows` arrives in.

    Ownership is decided among CONTAINING windows only, so the globally
    earliest reset is not automatically the answer — a credit-truncated
    window can reset before a later window that started after it.

    `entry` is anything carrying a `.timestamp`, or a bare datetime.
    Returning None means no exact window contains the entry, which is what
    hands it to the heuristic grouper.

    Pure: no I/O, no database, no clock.
    """
    owner = None
    owner_order = None
    ts = _entry_timestamp(entry)
    for window in windows:
        if not (window.start <= ts < window.reset):
            continue
        order = _window_order(window)
        if owner is None or order < owner_order:
            owner, owner_order = window, order
    return owner


def partition_entries_by_owner(entries, windows):
    """Split `entries` across `windows` under `resolve_owning_window`.

    Returns ``(owned, leftovers)`` where `owned` maps every window's
    canonical key to the entries it owns — including the empty list for a
    window that owns none — and `leftovers` holds the entries no exact
    window contains. Input order is preserved inside each bucket.

    Each entry appears exactly once across the two results, which is the
    property that stops one physical entry being priced into two windows.

    Pure: no I/O, no database, no clock.
    """
    window_list = list(windows)
    ordered = sorted(window_list, key=_window_order)
    reset_keys = [w.reset for w in ordered]
    owned: dict[Any, list] = {w.key: [] for w in window_list}
    leftovers: list = []
    for entry in entries:
        ts = _entry_timestamp(entry)
        # Every containing window resets after `ts`, so the search starts
        # at the first such window and walks in ownership order; the first
        # one that also started early enough is the owner.
        owner = None
        for window in ordered[bisect.bisect_right(reset_keys, ts):]:
            if window.start <= ts:
                owner = window
                break
        if owner is None:
            leftovers.append(entry)
        else:
            owned[owner.key].append(entry)
    return owned, leftovers


def recorded_interval(
    R: dt.datetime,
    block_start_overrides: "dict | None" = None,
    canonical_intervals: "dict | None" = None,
) -> tuple[dt.datetime, dt.datetime]:
    """The exact ``(bs, rs)`` interval of the accepted anchor ``R``: its
    canonical interval when known, else ``(override or R - 5h, R)`` (see
    ``_group_entries_into_blocks``)."""
    if canonical_intervals and R in canonical_intervals:
        return canonical_intervals[R]
    bs = (block_start_overrides or {}).get(R, R - BLOCK_DURATION)
    return (bs, R)


def recorded_owned_windows(
    recorded_windows,
    block_start_overrides: "dict | None" = None,
    canonical_intervals: "dict | None" = None,
) -> "list[OwnedWindow]":
    """The ownership candidates ``_group_entries_into_blocks`` partitions
    entries across, one per accepted anchor (#862 T9: shared with the
    dashboard's read-model block path so both apply one rule)."""
    return [
        OwnedWindow(key=R, start=bs, reset=rs)
        for R, (bs, rs) in (
            (R, recorded_interval(R, block_start_overrides,
                                  canonical_intervals))
            for R in sorted(recorded_windows or []))
    ]


def pack_recorded_anchors(recorded_windows, block_start_overrides,
                          canonical_intervals) -> tuple:
    """The recorded anchors a listing was grouped with, as one value it can
    be kept beside (#1168).

    ``((R, …), ((R, bs), …), ((R, (bs, rs)), …))``, every instant in UTC. A
    plain tuple passes the dashboard's freeze and its persisted payload
    unchanged, where a datetime-keyed mapping would not.
    """
    def utc(value: dt.datetime) -> dt.datetime:
        return value.astimezone(dt.timezone.utc)

    return (
        tuple(utc(r) for r in recorded_windows),
        tuple((utc(r), utc(bs)) for r, bs in block_start_overrides.items()),
        tuple((utc(r), (utc(bs), utc(rs)))
              for r, (bs, rs) in canonical_intervals.items()),
    )


def unpack_recorded_anchors(packed: tuple) -> dict:
    """``packed`` as the anchor keyword arguments of
    ``_group_entries_into_blocks``."""
    windows, overrides, intervals = packed
    return {
        "recorded_windows": list(windows),
        "block_start_overrides": dict(overrides),
        "canonical_intervals": dict(intervals),
    }


def block_burn_and_projection(
    total_tokens: int,
    total_cost: float,
    start_time: dt.datetime,
    end_time: dt.datetime,
    now: dt.datetime,
) -> "tuple[dict | None, dict | None]":
    """An active block's burn rate and end-of-block projection (both None
    for an inactive block or one with no elapsed time)."""
    burn_rate = None
    projection = None
    if now < end_time:
        elapsed = (now - start_time).total_seconds()
        elapsed_minutes = elapsed / 60.0
        remaining_seconds = (end_time - now).total_seconds()
        remaining_minutes = max(remaining_seconds / 60.0, 0)
        if elapsed_minutes > 0:
            tokens_per_minute = total_tokens / elapsed_minutes
            cost_per_hour = (total_cost / elapsed_minutes) * 60
            burn_rate = {
                "tokensPerMinute": tokens_per_minute,
                "costPerHour": cost_per_hour,
            }
            total_block_minutes = BLOCK_DURATION.total_seconds() / 60.0
            projected_tokens = tokens_per_minute * total_block_minutes
            projected_cost = (cost_per_hour / 60.0) * total_block_minutes
            projection = {
                "totalTokens": int(projected_tokens),
                "totalCost": round(projected_cost, 2),
                "remainingMinutes": int(remaining_minutes),
            }
    return burn_rate, projection


def _group_entries_into_blocks(
    entries: list[UsageEntry],
    mode: str = "auto",
    *,
    recorded_windows: list[dt.datetime] | None = None,
    block_start_overrides: dict[dt.datetime, dt.datetime] | None = None,
    canonical_intervals: dict[
        dt.datetime, tuple[dt.datetime, dt.datetime]
    ] | None = None,
    now: dt.datetime | None = None,
    _entry_membership: dict[int, list[UsageEntry]] | None = None,
) -> list[Block]:
    """Group sorted UsageEntry objects into 5-hour blocks with gap detection.

    Returns a list of Block objects (activity blocks and gap blocks interleaved).
    The last block is marked active if now < block_start + 5h.

    When `recorded_windows` is non-empty, entries whose timestamp falls in
    the exact ``[bs, rs)`` interval of each accepted anchor are
    partitioned into per-R buckets and built as 'recorded' blocks.
    Leftover entries run through the existing gap-detection heuristic
    (anchor='heuristic').

    `canonical_intervals` (issue #76): an optional
    ``{R_floored → (bs_utc, rs_utc)}`` map carrying the EXACT
    ``(block_start_at, five_hour_resets_at)`` per accepted anchor. Drives
    both the partition predicate AND Phase 1.5 ``Block`` construction
    so floor-band entries (timestamps inside ``[floor(R), R)`` for a
    canonical reset that doesn't fall on a 10-minute boundary) land in
    the right bucket and the rendered window matches Anthropic's actual
    interval. Anchors missing from the map fall back to ``(R - 5h, R)``
    (the legacy floored shape) — preserves raw-only / pre-rollup
    history behavior.

    `block_start_overrides` (v1.7.2 round-5 / Bug J): an optional
    ``{R → block_start_at}`` map. Provides the same override semantics
    for callers that don't pass ``canonical_intervals``. When BOTH are
    present, ``canonical_intervals`` wins (the credit-truncation path
    in ``_load_recorded_five_hour_windows`` writes a unified entry
    into ``canonical_intervals`` already carrying the override-supplied
    ``bs`` and the truncated ``rs``).

    `now` pins the current instant (typically via `_command_as_of()`). When
    omitted, falls back to wall clock so existing callers are unaffected.

    ``_entry_membership`` is an internal detail-route seam. When supplied,
    each non-gap result object's identity maps to the exact entries assigned
    by this grouping pass. That ownership is stricter than a later
    ``start <= timestamp < end`` filter when adjacent recorded windows overlap
    after a reset shift; consumers that render per-entry samples must use the
    grouping decision rather than independently reconstructing it.
    """
    if not entries:
        return []

    entries_sorted = sorted(entries, key=lambda e: e.timestamp)
    if now is None:
        now = dt.datetime.now(dt.timezone.utc)

    recorded_windows = sorted(recorded_windows or [])
    block_start_overrides = block_start_overrides or {}
    canonical_intervals = canonical_intervals or {}

    # Single source of truth for the (bs, rs) interval of each accepted
    # anchor — shared by the partition predicate below AND Phase 1.5
    # block construction. issue #76: a 10-min-floored R as a partition
    # boundary trapped floor-band entries into a phantom heuristic
    # block whenever R was off the 10-min boundary; routing both
    # surfaces through this helper keeps them consistent.
    def _exact_interval(R: dt.datetime) -> tuple[dt.datetime, dt.datetime]:
        return recorded_interval(R, block_start_overrides, canonical_intervals)

    # ── Partition entries by recorded windows ──────────────────────────
    # For each R in recorded_windows, entries whose timestamp falls in
    # [bs, rs) (the EXACT canonical interval, NOT the 10-min-floored
    # shape) go into recorded_buckets[R]. Everything else (gaps between
    # recorded windows, or fully outside any window) drops into
    # `leftover` and runs through the existing heuristic grouper.
    # Ownership is `resolve_owning_window`'s rule, applied here through
    # `partition_entries_by_owner` (issue #751a) so this pass and every
    # consumer that later reasons about the same overlap share one rule
    # rather than four independent reselections.
    ownership_windows = [
        OwnedWindow(key=R, start=bs, reset=rs)
        for R, (bs, rs) in ((R, _exact_interval(R)) for R in recorded_windows)
    ]
    recorded_buckets, leftover = partition_entries_by_owner(
        entries_sorted, ownership_windows,
    )

    # Phase 1: Group leftover entries into raw activity blocks
    raw_blocks: list[dict[str, Any]] = []
    current_block_start: dt.datetime | None = None
    current_block_end: dt.datetime | None = None
    current_entries: list[UsageEntry] = []

    for entry in leftover:
        if current_block_end is None or entry.timestamp >= current_block_end:
            # Flush previous block
            if current_entries and current_block_start is not None and current_block_end is not None:
                raw_blocks.append({
                    "start": current_block_start,
                    "end": current_block_end,
                    "entries": current_entries,
                })
            # Start new block
            current_block_start = _floor_to_hour(entry.timestamp)
            current_block_end = current_block_start + BLOCK_DURATION
            current_entries = [entry]
        else:
            current_entries.append(entry)

    # Flush last block
    if current_entries and current_block_start is not None and current_block_end is not None:
        raw_blocks.append({
            "start": current_block_start,
            "end": current_block_end,
            "entries": current_entries,
        })

    # Clamp each raw_block's end so it cannot overlap a later recorded
    # window. Entries in `leftover` are by construction earlier than the
    # next recorded window's real ``bs``, so the heuristic block belongs
    # to a PREVIOUS 5h window that ended no later than that boundary.
    # Without this clamp, the +5h heuristic span can cross into the
    # recorded window and produce two simultaneously-active rows.
    # issue #76: use the EXACT ``bs`` from ``_exact_interval`` so the
    # clamp matches the partition predicate above (using a floored
    # ``R - 5h`` would leave a sliver of overlap whenever bs sits in
    # the 10-min floor band).
    if recorded_windows:
        for rb in raw_blocks:
            idx = bisect.bisect_right(recorded_windows, rb["start"])
            if idx < len(recorded_windows):
                next_R = recorded_windows[idx]
                next_bs, _next_rs = _exact_interval(next_R)
                if rb["start"] < next_bs < rb["end"]:
                    rb["end"] = next_bs

    # Track the "actual first entry timestamp" for each block so Phase 3
    # can compute gap ends the same way the legacy interleaved code did
    # (gap.end_time = first-entry-timestamp of the next block, not the
    # floor-to-hour window start). Maps id(block) -> actual first ts.
    first_entry_ts_by_block: dict[int, dt.datetime] = {}

    # Phase 1.5: Build recorded Block objects from non-empty buckets.
    # issue #76: ``start_time`` / ``end_time`` come from the SAME
    # ``_exact_interval(R)`` that drives the partition predicate above.
    # Without this, a canonical reset off the 10-min boundary would
    # render with the floored window (off by up to 9m59s) and
    # ``is_active`` / burn / projection would compute against the
    # wrong endpoints, even though the partition was correct.
    recorded_block_objs: list[Block] = []
    for R in recorded_windows:
        bucket = recorded_buckets[R]
        if not bucket:
            continue
        start_time, end_time = _exact_interval(R)
        bucket_sorted = sorted(bucket, key=lambda e: e.timestamp)
        blk = _build_activity_block(
            bucket_sorted, start_time, end_time, now, mode,
            anchor="recorded",
        )
        first_entry_ts_by_block[id(blk)] = bucket_sorted[0].timestamp
        if _entry_membership is not None:
            _entry_membership[id(blk)] = bucket_sorted
        recorded_block_objs.append(blk)

    # Phase 2: Build heuristic Block objects from raw_blocks using _aggregate_block
    heuristic_block_objs: list[Block] = []
    for rb in raw_blocks:
        block_entries = rb["entries"]
        start_time = rb["start"]
        end_time = rb["end"]
        blk = _build_activity_block(
            block_entries, start_time, end_time, now, mode,
            anchor="heuristic",
        )
        if block_entries:
            first_entry_ts_by_block[id(blk)] = block_entries[0].timestamp
        if _entry_membership is not None:
            _entry_membership[id(blk)] = block_entries
        heuristic_block_objs.append(blk)

    # Merge + sort by start_time
    all_blocks = sorted(
        recorded_block_objs + heuristic_block_objs,
        key=lambda b: b.start_time,
    )

    # Phase 3: Gap-row insertion as a post-pass over the merged list.
    # Preserves legacy gap semantics: gap.start = prev.actual_end_time,
    # gap.end = first-entry-timestamp of next block (NOT floor-to-hour).
    final_blocks: list[Block] = []
    for i, b in enumerate(all_blocks):
        if i > 0:
            prev = all_blocks[i - 1]
            if prev.end_time < b.start_time:
                first_entry_ts = first_entry_ts_by_block.get(id(b), b.start_time)
                prev_actual_end = prev.actual_end_time or prev.end_time
                gap_seconds = (first_entry_ts - prev_actual_end).total_seconds()
                if gap_seconds < 60:
                    final_blocks.append(b)
                    continue
                final_blocks.append(Block(
                    start_time=prev_actual_end,
                    end_time=first_entry_ts,
                    actual_end_time=None,
                    is_active=False,
                    is_gap=True,
                    entries_count=0,
                    input_tokens=0,
                    output_tokens=0,
                    cache_creation_tokens=0,
                    cache_read_tokens=0,
                    total_tokens=0,
                    cost_usd=0.0,
                    models=[],
                    burn_rate=None,
                    projection=None,
                ))
        final_blocks.append(b)

    return final_blocks


def _aggregate_block(
    entries: list[UsageEntry],
    start_time: dt.datetime,
    end_time: dt.datetime,
    now: dt.datetime,
    mode: str,
) -> dict[str, Any]:
    """Aggregate token / cost / burn / projection for one block's entries.

    Pure function — no I/O. Shared by the recorded-block path and the
    heuristic-block path in `_group_entries_into_blocks` so per-block
    math stays in one place.

    Returns a dict with keys:
        input_tokens, output_tokens, cache_creation_tokens,
        cache_read_tokens, total_tokens, cost_usd, models,
        burn_rate (dict|None), projection (dict|None)
    """
    total_input = 0
    total_output = 0
    total_cc = 0
    total_cr = 0
    # #862 spec §5.3a: a block's cost is an exact sum rounded once inside a
    # dashboard/TUI build, the left fold everywhere else.
    import _lib_exact_sum
    total_cost = _lib_exact_sum.money_zero()
    model_set: set[str] = set()
    for entry in entries:
        usage = entry.usage
        total_input += usage.get("input_tokens", 0)
        total_output += usage.get("output_tokens", 0)
        total_cc += usage.get("cache_creation_input_tokens", 0)
        total_cr += usage.get("cache_read_input_tokens", 0)
        total_cost = _lib_exact_sum.money_add(total_cost, _calculate_entry_cost(
            entry.model, usage, mode=mode, cost_usd=entry.cost_usd,
            request_at=entry.timestamp,
        ))
        model_set.add(entry.model)
    total_cost = _lib_exact_sum.money_value(total_cost)
    total_tokens = total_input + total_output + total_cc + total_cr

    burn_rate, projection = block_burn_and_projection(
        total_tokens, total_cost, start_time, end_time, now)

    return {
        "input_tokens": total_input,
        "output_tokens": total_output,
        "cache_creation_tokens": total_cc,
        "cache_read_tokens": total_cr,
        "total_tokens": total_tokens,
        "cost_usd": total_cost,
        "models": sorted(model_set),
        "burn_rate": burn_rate,
        "projection": projection,
    }


def _build_activity_block(
    entries: list[UsageEntry],
    start_time: dt.datetime,
    end_time: dt.datetime,
    now: dt.datetime,
    mode: str,
    *,
    anchor: str,
) -> Block:
    """Build a non-gap Block from a pre-sorted entries list.

    Shared by the recorded-window path (anchor='recorded') and the
    heuristic-grouping path (anchor='heuristic') inside
    `_group_entries_into_blocks`. Keeps per-block field assembly in one
    place so the two builder sites cannot drift.

    `entries` may be empty; `actual_end_time` is `None` in that case
    (mirrors the legacy heuristic behavior). Callers that need to
    populate the gap-row side-map (first-entry timestamp) do so on the
    returned Block — that side-map write is deliberately left at the
    call site so each caller can gate it on its own emptiness rule.
    """
    agg = _aggregate_block(entries, start_time, end_time, now, mode)
    return Block(
        start_time=start_time,
        end_time=end_time,
        actual_end_time=entries[-1].timestamp if entries else None,
        is_active=now < end_time,
        is_gap=False,
        entries_count=len(entries),
        input_tokens=agg["input_tokens"],
        output_tokens=agg["output_tokens"],
        cache_creation_tokens=agg["cache_creation_tokens"],
        cache_read_tokens=agg["cache_read_tokens"],
        total_tokens=agg["total_tokens"],
        cost_usd=agg["cost_usd"],
        models=agg["models"],
        burn_rate=agg["burn_rate"],
        projection=agg["projection"],
        anchor=anchor,
    )


def _max_completed_block_tokens(blocks: list["Block"]) -> int:
    """Largest total_tokens among completed (non-gap, non-active) blocks.

    The auto-derived token-limit baseline for the `%`/REMAINING/PROJECTED
    surface — matches ccusage's `maxTokensFromAll` (computed over all blocks
    before any --recent/--active filtering). Returns 0 when there is no
    completed block with tokens.
    """
    best = 0
    for b in blocks:
        if not b.is_gap and not b.is_active and b.total_tokens > best:
            best = b.total_tokens
    return best


def _parse_blocks_token_limit(
    raw: "str | None", max_from_completed: int
) -> "int | None":
    """Resolve the `-t/--token-limit` value to an int limit or None.

    Mirrors ccusage `parseTokenLimit`: `None`/`""`/`"max"` → the auto-derived
    `max_from_completed` (or None when it is 0); otherwise replicate JS
    `Number.parseInt(raw, 10)` — leading optional sign + run of digits, stop at
    the first non-digit (`"123abc"`→123, `"12.5"`→12, `"abc"`/`""`→None). A
    non-positive result still returns the int; the caller's `limit > 0` gate
    suppresses the `%` column (same observable result as upstream).
    """
    if raw is None or raw in ("", "max"):
        return max_from_completed if max_from_completed > 0 else None
    m = re.match(r"\s*([+-]?\d+)", raw)
    return int(m.group(1)) if m else None


def _blocks_to_json(
    blocks: list[Block], *, token_limit_status_limit: int | None = None
) -> str:
    """Serialize blocks to JSON matching upstream ccusage's output structure."""

    def _iso_utc(ts: dt.datetime) -> str:
        return ts.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + \
            f"{ts.astimezone(dt.timezone.utc).microsecond // 1000:03d}Z"

    result = []
    for block in blocks:
        if block.is_gap:
            block_id = f"gap-{_iso_utc(block.start_time)}"
        else:
            block_id = _iso_utc(block.start_time)

        obj: dict[str, Any] = {
            "id": block_id,
            "startTime": _iso_utc(block.start_time),
            "endTime": _iso_utc(block.end_time),
            "actualEndTime": _iso_utc(block.actual_end_time) if block.actual_end_time else None,
            "isActive": block.is_active,
            "isGap": block.is_gap,
        }
        if not block.is_gap:
            obj["anchor"] = block.anchor
        obj.update({
            "entries": block.entries_count,
            "tokenCounts": {
                "inputTokens": block.input_tokens,
                "outputTokens": block.output_tokens,
                "cacheCreationInputTokens": block.cache_creation_tokens,
                "cacheReadInputTokens": block.cache_read_tokens,
            },
            "totalTokens": block.total_tokens,
            "costUSD": block.cost_usd,
            "models": block.models,
            "burnRate": block.burn_rate,
            "projection": block.projection,
        })
        if (token_limit_status_limit is not None
                and token_limit_status_limit > 0
                and not block.is_gap
                and block.is_active and block.projection):
            limit = token_limit_status_limit
            proj_tokens = block.projection["totalTokens"]
            pct = (proj_tokens / limit) * 100.0
            # Keep the exceeds/warning/ok thresholds (>100% / >80%) in sync with
            # the box status ladder in _lib_render._render_active_block_box.
            status = ("exceeds" if proj_tokens > limit
                      else "warning" if proj_tokens > limit * 0.8
                      else "ok")
            obj["tokenLimitStatus"] = {
                "limit": limit,
                "projectedUsage": proj_tokens,
                "percentUsed": pct,
                "status": status,
            }
        result.append(obj)

    return json.dumps(stamp_schema_version({"blocks": result}), indent=2)
