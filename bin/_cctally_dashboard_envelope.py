"""Dashboard envelope serialization (#279 S5 F2, wide scope).

Consumer-only sibling of ``bin/_cctally_dashboard.py`` — it re-imports every
name below, so ``bin/cctally``'s re-exports and the direct
``sys.modules["_cctally_dashboard"].X`` reaches (TUI accessor shims
``bin/_cctally_tui.py:373-378``, the pytest sites) keep resolving unchanged
(spec §2 re-export continuity).

What lives here (spec §4): the ``DataSnapshot`` → JSON-envelope serializer
call-tree — ``snapshot_to_envelope`` + ``_session_detail_to_envelope`` +
``_iso_z`` + ``_compute_intensity_buckets`` — plus the sync-thread-called
"envelope builders" satellites the dashboard docstring groups with it:
``_select_current_block_for_envelope``, ``_model_breakdowns_to_models``,
the five ``_envelope_rows_*`` + ``_ENVELOPE_AXIS_MAPPERS`` +
``_build_alerts_envelope_array``. The positional-``DataSnapshot``
``getattr(snap, …, None)`` / legacy-fallback branches inside
``snapshot_to_envelope`` are load-bearing (spec §1) — moved verbatim.

``DataSnapshot`` / ``TuiSessionDetail`` / ``DailyPanelRow`` stay in
``bin/cctally`` (the TUI vertical); this module only CONSUMES instances
(all references are in string annotations under ``from __future__ import
annotations``).

Cross-module reaches (spec §2 "fully-qualify cross-module refs"): the
cctally-forwarding accessor shims the moved code called by bare name
(``load_config``, ``_apply_display_tz_override``, ``_freshness_label``,
``_build_forecast_json_payload``, ``_warn_alerts_bad_config_once``,
``doctor_gather_state``, ``_load_update_state``, ``_load_update_suppress``,
and ``c = _cctally()``) are inlined to their ``sys.modules["cctally"].X``
call-time reach — identical behavior, and the ``ns["X"]`` cctally-namespace
patch surface is preserved (none is patched on the dashboard module object;
audited). ``_channel_env_fragment`` STAYS in the dashboard (grouped with the
port/startup wiring), so it is reached at call time via
``sys.modules["_cctally_dashboard"]``. ``_cache_report_snapshot_to_dict`` is
an honest import from ``_cctally_dashboard_cache_report`` (single source,
spec §4 / gate P2-2 — no duplicated function, just the bootstrap helper).
"""
from __future__ import annotations

import bisect
import datetime as dt
import importlib.util as _ilu
import json
import os
import sqlite3
import sys
from collections.abc import Mapping
from zoneinfo import ZoneInfo

from _cctally_core import (
    _AlertsConfigError,
    _BudgetConfigError,
    _budget_alerts_active,
    _get_alerts_config,
    _get_antigravity_budget_config,
    _get_budget_config,
)
from _lib_dashboard_sources import (
    SOURCE_ORDER,
    SOURCE_SCHEMA_VERSION,
    alerted_at_order_key as _alerted_at_order_key,
    alerted_at_order_key_sql as _alerted_at_order_key_sql,
    exclude_unreadable as _exclude_unreadable,
    unreadable_alert_times as _unreadable_alert_times,
    dashboard_resource_key as _dashboard_resource_key,
)
from _lib_display_tz import _compute_display_block, format_display_dt
from _lib_pricing import _chip_for_model, _short_model_name
import _lib_pricing


def _ensure_sibling_loaded(name: str) -> None:
    """Register a NON-eager-loaded ``_cctally_dashboard_*`` sibling in ``sys.modules``.

    Bootstrap-only copy (spec §4 / gate P2-2 — the FUNCTION
    ``_cache_report_snapshot_to_dict`` stays single-source in the
    cache-report sibling; only this helper is duplicated). Mirrors
    ``bin/_cctally_record.py:_ensure_sibling_loaded`` so the honest import
    below resolves under the ``SourceFileLoader`` harness path too.
    """
    if name in sys.modules:
        return
    try:
        __import__(name)  # bin/ on sys.path: prod script / conftest / pytest
        return
    except ModuleNotFoundError:
        pass
    _p = os.path.join(os.path.dirname(__file__), f"{name}.py")
    _spec = _ilu.spec_from_file_location(name, _p)
    _mod = _ilu.module_from_spec(_spec)
    sys.modules[name] = _mod
    _spec.loader.exec_module(_mod)


# Deliberate envelope → cache-report load edge (single source; no cycle,
# cache-report never references envelope). Bootstrapped, then honest-imported.
_ensure_sibling_loaded("_cctally_dashboard_cache_report")
from _cctally_dashboard_cache_report import _cache_report_snapshot_to_dict

# #279 S6 W4: the canonical None-safe UTC-Z serializer (its own former local
# copy was already exactly this — collapse to the single definition).
_ensure_sibling_loaded("_lib_json_envelope")
from _lib_json_envelope import _iso_z
from _lib_five_hour import latest_five_hour_reading
from _lib_dashboard_json import (
    INT_BOUND_CHARS,
    DeliverySlot,
    FrozenTreeWire,
    OptionalMember,
    VisibleOverlay,
    dashboard_wire_bound,
    delivery_checkpoint,
    encode_dashboard_json,
)


def _checked(items):
    """``items`` with a delivery handoff check every 64 (#862 §1 F3.2)."""
    for index, item in enumerate(items):
        if index and not index & 63:
            delivery_checkpoint()
        yield item


class _ClockSlot(DeliverySlot):
    """A clock-derived integer of the envelope, filled per delivery
    (#862 §1 F3.2, Q2b): ``sync_age`` is ``max(0, int(monotonic_now -
    anchor))``, ``until`` ``max(0, int((anchor - now_utc).total_seconds()))``
    and ``since`` its reverse, exactly as ``snapshot_to_envelope`` computes
    each from the delivery's clocks."""

    __slots__ = ("kind", "anchor")

    def __init__(self, kind: str, anchor) -> None:
        self.kind = kind
        self.anchor = anchor

    def fill(self, ctx) -> str:
        if self.kind == "sync_age":
            if ctx.monotonic_now is None:
                return "null"
            return int.__repr__(max(0, int(ctx.monotonic_now - self.anchor)))
        if self.kind == "until":
            seconds = (self.anchor - ctx.now_utc).total_seconds()
        else:
            seconds = (ctx.now_utc - self.anchor).total_seconds()
        return int.__repr__(max(0, int(seconds)))

    def wire_bound(self, limit: int) -> int:
        return INT_BOUND_CHARS


class _FreshnessSlot(DeliverySlot):
    """``current_week.freshness`` for the delivery's clock and its
    connection's oauth_usage thresholds (#862 §1 F3.2, Q2b)."""

    __slots__ = ("captured",)

    def __init__(self, captured) -> None:
        self.captured = captured

    def fill(self, ctx) -> str:
        return encode_dashboard_json(
            current_week_freshness(self.captured, now_utc=ctx.now_utc,
                                   oauth_usage_cfg=ctx.oauth_usage_cfg),
            ensure_ascii=False)

    def wire_bound(self, limit: int) -> int:
        # Every label is five characters; the age is an integer, counted
        # at its widest.
        sample = current_week_freshness(self.captured, now_utc=self.captured
                                        if self.captured.tzinfo is not None
                                        else self.captured.replace(
                                            tzinfo=dt.timezone.utc))
        return dashboard_wire_bound(sample, limit)


def _wire_data_version(internal: str) -> str:
    """The envelope's published ``data_version`` (#1118 D7).

    A non-empty internal version gains ``.p<pricing revision>``: an upgrade
    restart in place (#868) keeps the store, so the DB-signature version is
    byte-identical across binaries whose pricing differs, and an open detail
    keyed on ``revalToken`` would keep its pre-upgrade cost. ``""`` stays
    ``""``, the client's "no signal" sentinel. Wire-only: ``DataSnapshot`` and
    source states keep their internal versions, which the server keys on.
    """
    if not internal:
        return ""
    return f"{internal}.p{_lib_pricing.live_pricing_revision_identity()}"


def _model_breakdowns_to_models(model_breakdowns: list[dict[str, Any]],
                                period_cost: float) -> list[dict[str, Any]]:
    """Reshape a BucketUsage.model_breakdowns list (sorted desc by cost)
    into the dashboard envelope's `models` shape: short display name,
    chip key, and cost percentage of the period."""
    out: list[dict[str, Any]] = []
    for mb in model_breakdowns:
        canonical = mb["modelName"]
        cost = float(mb["cost"])
        pct = (cost / period_cost * 100.0) if period_cost > 0 else 0.0
        # Display: reuse the canonical short-name helper (strips "claude-"
        # prefix and any trailing "-YYYYMMDD" date suffix via regex).
        display = _short_model_name(canonical)
        out.append({
            "model": canonical,
            "display": display,
            "chip": _chip_for_model(canonical),
            "cost_usd": cost,
            "cost_pct": pct,
        })
    return out


def _compute_intensity_buckets(rows: "list[DailyPanelRow]") -> list[float]:
    """Mutates rows in place to set `intensity_bucket`. Returns the
    threshold cut points (length 5 when any non-zero days exist, [] otherwise).

    Differs from spec §5.1 pseudocode: the spec saturates the largest of
    5 distinct values at bucket 4; this variant correctly reaches bucket
    5. See `test_compute_intensity_buckets_quintile_distribution`.

    Bucket 0 → cost == 0 (always).
    Buckets 1..5 → quintile over non-zero days only, so a string of
    zero-cost days doesn't flatten the scale.

    The five raw cut points are taken from the sorted non-zero costs at
    relative positions 0/5, 1/5, 2/5, 3/5, 4/5 (treated as "lower bound
    of bucket 1..5"). When fewer than five distinct non-zero values
    exist (e.g. one non-zero day), duplicate cut points are kept in the
    returned threshold list for telemetry, but bucket assignment uses a
    deduplicated copy so a single distinct value collapses to bucket 1
    rather than saturating at bucket 5.
    """
    nonzero = sorted(r.cost_usd for r in rows if r.cost_usd > 0)
    if not nonzero:
        for r in rows:
            r.intensity_bucket = 0
        return []
    # Five cut points at relative quintiles of the sorted non-zero days.
    # Using i in 0..4 (rather than 1..5) makes each threshold the LOWER
    # bound of its bucket — so a value v lands in bucket `count of
    # thresholds <= v`, which is exactly `bisect_right(thresholds, v)`.
    thresholds = [
        nonzero[min(int(i / 5 * len(nonzero)), len(nonzero) - 1)]
        for i in (0, 1, 2, 3, 4)
    ]
    # Dedup for the bucket-assignment lookup: with one distinct non-zero
    # value the raw list is [v]*5, and bisect_right would return 5 →
    # bucket 5. Dedup → [v], bisect_right → 1 → bucket 1, matching the
    # "degenerate data lands at the lowest active bucket" intent.
    distinct = sorted(set(thresholds))
    for r in rows:
        if r.cost_usd == 0:
            r.intensity_bucket = 0
        else:
            r.intensity_bucket = min(bisect.bisect_right(distinct, r.cost_usd), 5)
    return thresholds


def _select_current_block_for_envelope(
    conn: sqlite3.Connection,
    *,
    current_used_pct: "float | None",
    now_utc: "dt.datetime",
    account_key: "str | None" = None,
) -> "dict | None":
    """Select the current 5h block for the dashboard's current_week envelope.

    Selection rule (spec §4.1): pick the row from ``five_hour_blocks`` whose
    ``five_hour_window_key`` matches the latest ``weekly_usage_snapshots``
    row's ``five_hour_window_key``. When ``account_key`` names the account
    whose weekly percentage is displayed, all physical reads here use it;
    a multi-account caller without that identity receives no block. Returns
    None when no row matches —
    binding to the latest snapshot's key (rather than highest
    ``block_start_at``) prevents the panel's "current 5h session" copy from
    surfacing stale closed blocks.

    The latest-snapshot lookup is filtered to ``captured_at_utc <=
    now_utc`` so callers that pin the clock (CCTALLY_AS_OF / --as-of) get
    a block consistent with the same pinned moment used for ``used_pct``.
    Without this filter, a past ``now_utc`` would still pick the
    absolute-newest snapshot's window and surface a future block's deltas
    against past usage — mirrors ``_handle_get_session_detail``'s
    ``snap.generated_at`` plumbing for the same reason.
    ``captured_at_utc`` is stored canonical UTC-Z (see ``now_utc_iso``),
    so a lexicographic ``<=`` compare is chronological.

    Stale-block suppression: the block lookup additionally filters on
    ``is_closed = 0`` AND ``five_hour_resets_at > now_utc``. The two
    clauses are belt-and-suspenders — ``maybe_update_five_hour_block``'s
    natural-expiration sweep (``UPDATE … SET is_closed = 1``) only fires
    on a ``record-usage`` tick, but the dashboard read can race ahead of
    the next tick when the user is idle past the reset. A block that
    matches the latest snapshot's key but whose ``five_hour_resets_at``
    has already passed is no longer current — surfacing it would render
    a stale "current 5h session" delta against post-reset weekly usage.
    Returns ``None`` in that case; the React panel falls back to the
    legacy single-big-number layout (CLAUDE.md gotcha:
    ``Dashboard current_week.five_hour_block …``).

    Returned dict has snake_case keys to match the existing dashboard
    envelope convention (``current_week`` is snake_case; CLI ``--json`` is
    camelCase — separate conventions, see CLAUDE.md).

    Delta semantics:
      - Non-crossed block: ``current_used_pct - seven_day_pct_at_block_start``
        (the natural "how much 7d% has changed during this 5h block" read), where
        that axis is the block's stored ``seven_day_pct_at_block_start``. #835's
        retirement band, which published ``None`` for a value within a point of
        one an in-place weekly credit retired, is removed (#840): stale
        contributors are refused before publication, and a stored value that is
        already wrong is corrected by ``db rederive``'s reviewed ``retract``.
      - Crossed block (``crossed_seven_day_reset == 1``): the block straddles
        a weekly reset, so the natural delta would be dominated by the
        reset itself (e.g. −94pp) rather than the user's actual burn-rate.
        Compute the POST-RESET delta instead — ``current_used_pct -
        weekly_percent_at_first_post_reset_snapshot_in_block``. The React
        panel prefixes this delta with ``⚡`` to show the reset crossing
        without hiding the informative number.
      - ``None`` only when ``current_used_pct`` is unknown OR the
        block-start anchor is missing AND no post-reset anchor was found.
    """
    # HELD-INCLUSIVE, deliberately (#769 S11, #824). This read asks which
    # five-hour window is current, and a `weekly_observation_held` row's
    # five-hour fields are the writing tick's own — it is the freshest
    # statement of that key. Its `week_start_at` is a byte copy of the
    # non-held row it was derived from, so scoping the post-reset lookup
    # below by it is unaffected.
    #
    # #825/#832 spec 4.7 revision 7: the current window is the newest five-hour
    # READING's, through the one shared selection under the same as-of and
    # account restrictions. A retired replica (its five-hour fields cleared in
    # place by a five-hour credit) or a weekly-only reading can be the newest
    # row and names no window. The newest row still supplies `week_start_at`
    # for the post-reset lookup below: that is weekly evidence, selected
    # independently.
    snap = conn.execute(
        """
        SELECT week_start_at
          FROM weekly_usage_snapshots
         WHERE captured_at_utc <= ?
           AND (? IS NULL OR account_key = ?)
         ORDER BY captured_at_utc DESC, id DESC
         LIMIT 1
        """,
        (_iso_z(now_utc), account_key, account_key),
    ).fetchone()
    if snap is None:
        return None
    reading = latest_five_hour_reading(
        conn, account_key=account_key, as_of_utc=_iso_z(now_utc))
    if reading is None:
        return None

    # The account supplied by `_tui_build_current_week` is the owner of the
    # displayed weekly percentage. On a decorated multi-account store the
    # absence of that identity is not permission to select an arbitrary block.
    import _cctally_account
    if account_key is None and _cctally_account.provider_is_decorated(
            conn, "claude"):
        return None

    # #834 S1 (#836): `id` and `account_key` are selected so the live
    # current-week milestone read can name ONE account's block. Block uniqueness
    # is `(account_key, five_hour_window_key)`, and the milestone read used to
    # filter on the window key alone, so one physical window's per-account blocks
    # all showed every account's milestones. Both land on the returned dict under
    # a leading underscore. `_five_hour_block_wire` strips the selectors and
    # publishes the account identity only above #341's R8 decoration threshold.
    #
    # Account-qualified selection binds the block and its downstream milestone
    # read to the displayed weekly account; the unqualified order remains the
    # historical <=1-real-account fallback for published byte stability.
    # #834 S1 (#835) Gate A R8 selected `first_observed_at_utc`,
    # `five_hour_resets_at` and `last_observed_at_utc` for the retirement band's
    # week resolution. Since the band's removal (#840) the axes helper below
    # reads only the stored `seven_day_pct_at_block_start` /
    # `seven_day_pct_at_block_end` through `block.get(...)`, so none of the three
    # is needed by it; they stay because the helper's contract is a block ROW,
    # and pruning this SELECT to the subset the helper happens to read today
    # would couple this route to the helper's internals.
    # `seven_day_pct_at_block_end` is not selected: this route publishes the
    # start axis alone and discards the helper's second return value, which is
    # then `None`.
    block = conn.execute(
        """
        SELECT id, account_key,
               five_hour_window_key, block_start_at, five_hour_resets_at,
               first_observed_at_utc, last_observed_at_utc,
               seven_day_pct_at_block_start,
               crossed_seven_day_reset
         FROM five_hour_blocks
         WHERE five_hour_window_key = ?
           AND (? IS NULL OR account_key = ?)
           AND is_closed = 0
           AND five_hour_resets_at > ?
         ORDER BY id ASC
         LIMIT 1
        """,
        (reading.window_key, account_key, account_key,
         _iso_z(now_utc)),
    ).fetchone()
    if block is None:
        return None

    crossed = bool(block["crossed_seven_day_reset"])
    # #834 S1 (#835) Gate A R8: THE THIRD CONSUMER of the two derived weekly axes
    # goes through the one shared axes helper, the same one `cmd_five_hour_blocks`
    # and `cmd_five_hour_breakdown` use. #835 made that helper a read-time filter
    # that withheld a value within a point of one an in-place weekly credit
    # retired; #840 removed that retirement band, so the helper now returns the
    # block's stored axes. A stale contributor is refused before it is
    # published, and a stored value that is already wrong is corrected by
    # `db rederive`'s reviewed `retract`, never by a percentage heuristic here.
    # `sqlite3.Row` has no `.get()`, so the row is converted.
    #
    # Neither field is rendered by any client today: both are declared in
    # `dashboard/web/src/types/envelope.ts` and used in one vitest module,
    # `seven_day_pct_delta_pp` does not occur in the built bundle, and the TUI reads
    # only `credits` / `five_hour_window_key` / `_account_key` / `_block_id` off
    # this dict. This is therefore a correction to a published MACHINE surface, made
    # because the marginal cost is one call site.
    p_start, _p_end = sys.modules["cctally"]._credit_aware_block_weekly_axes(
        conn, dict(block), now_utc=now_utc)

    # When the block crossed a weekly reset, recompute the delta against
    # the first post-reset snapshot inside the block instead of the
    # pre-reset block-start anchor. Use ``unixepoch()`` because
    # ``block_start_at`` is host-local-tz (``+03:00``) while
    # ``captured_at_utc`` is canonical UTC-Z; lex compares mis-order
    # mixed-offset moments. ``snap.week_start_at`` is the latest
    # (post-reset) week's anchor, so equality on that column scopes
    # the lookup to the current weekly window.
    p_anchor = p_start
    if crossed and snap["week_start_at"] is not None:
        # `weekly_observation_held = 0` (#769 S11, #824): this is a weekly
        # value selected by a CAPTURE-TIME window, which is exactly the shape a
        # held row corrupts. A held row can be the first row captured after the
        # reset while its weekly value was copied from a row captured BEFORE
        # it, so the block's delta would be anchored on a pre-reset percentage
        # and report a burn nobody observed.
        post = conn.execute(
            """
            SELECT weekly_percent
             FROM weekly_usage_snapshots
             WHERE week_start_at = ?
               AND (? IS NULL OR account_key = ?)
               AND weekly_observation_held = 0
               AND unixepoch(captured_at_utc) >= unixepoch(?)
               AND unixepoch(captured_at_utc) <= unixepoch(?)
             ORDER BY captured_at_utc ASC, id ASC
             LIMIT 1
            """,
            (
                snap["week_start_at"],
                account_key, account_key,
                block["block_start_at"],
                _iso_z(now_utc),
            ),
        ).fetchone()
        if post is not None and post["weekly_percent"] is not None:
            p_anchor = float(post["weekly_percent"])

    delta = (
        None if (p_anchor is None or current_used_pct is None)
        else round(current_used_pct - p_anchor, 9)
    )

    # Spec §5.3 — in-place credit events for this 5h block's window,
    # ascending by ``effective_reset_at_utc``. Drives the
    # ``CurrentWeekPanel.tsx`` ``⚡ credited -Xpp`` chip and the
    # ``CurrentWeekModal.tsx`` merged-stream 5h milestones section.
    # Snake_case keys to match the envelope convention (see CLAUDE.md;
    # CLI ``--json`` uses camelCase, dashboard envelope is snake_case).
    cred_rows = conn.execute(
        """
        SELECT effective_reset_at_utc, prior_percent, post_percent
          FROM five_hour_reset_events
         WHERE five_hour_window_key = ?
           AND (? IS NULL OR account_key = ?)
         ORDER BY effective_reset_at_utc ASC
        """,
        (int(block["five_hour_window_key"]), account_key, account_key),
    ).fetchall()
    credits = [
        {
            "effective_reset_at_utc": c["effective_reset_at_utc"],
            "prior_percent": float(c["prior_percent"]),
            "post_percent": float(c["post_percent"]),
            "delta_pp": round(
                float(c["post_percent"]) - float(c["prior_percent"]), 1
            ),
        }
        for c in cred_rows
    ]

    return {
        "block_start_at":               block["block_start_at"],
        "five_hour_window_key":         int(block["five_hour_window_key"]),
        "seven_day_pct_at_block_start": p_start,
        "seven_day_pct_delta_pp":       delta,
        "crossed_seven_day_reset":      crossed,
        "credits":                      credits,
        # #834 S1 (#836): INTERNAL selector fields, stripped by
        # `_five_hour_block_wire` before publication. See the block SELECT above.
        "_block_id":                    int(block["id"]),
        "_account_key":                 block["account_key"],
        "_account_decorated":           _cctally_account.provider_is_decorated(
            conn, "claude"),
    }


#: The selector fields retained for downstream reads. A rowid is meaningless to
#: a client; the account key is published only when #341's R8 gate permits
#: account decoration (more than one real Claude account).
_INTERNAL_BLOCK_KEYS = ("_block_id", "_account_key", "_account_decorated")


def _five_hour_block_wire(block: "dict | None") -> "dict | None":
    """Publish the current block with R8-gated account identity.

    Single-account output keeps the historical six-key shape. The caller's
    dict retains its selectors for the live milestone read."""
    if not isinstance(block, dict):
        return block
    wire = {k: v for k, v in block.items() if k not in _INTERNAL_BLOCK_KEYS}
    if block.get("_account_decorated"):
        wire["account_key"] = block["_account_key"]
    return wire


# === Alerts-envelope per-axis row-mappers (Task F) =========================
# Each mapper turns one axis's ``alerted_at IS NOT NULL`` milestone rows into
# the shared envelope-item dicts. The SQL is genuinely heterogeneous per axis
# (Codex P0-3: distinct columns, JOINs, id shapes), so the registry unifies the
# *set* of axes + their ``milestone_table`` + the shared ``severity_for``
# authority, not the query itself. ``descriptor.milestone_table`` drives each
# ``FROM`` clause so the table name lives in the registry, not inlined here.


def _alert_account_resolver(conn: sqlite3.Connection):
    """Build one snapshot-scoped #345 resolver without per-row DB reads."""
    import _cctally_account

    decorated = {
        provider: _cctally_account.provider_is_decorated(conn, provider)
        for provider in ("claude", "codex")
    }
    labels = {
        provider: _cctally_account.display_label_map(conn, provider)
        for provider, enabled in decorated.items()
        if enabled
    }
    for provider_labels in labels.values():
        provider_labels.update({"*": "All accounts", "unattributed": "Unattributed"})

    def fields(provider: str, account_key: object) -> dict[str, str]:
        if not decorated.get(provider, False):
            return {}
        key = str(account_key or "*")
        label = labels[provider].get(key)
        if label is None:
            label = _cctally_account.account_label(conn, key)
        return {
            "accountKey": key,
            "accountLabel": label,
        }

    return fields


# #556 S3 §2.3. Every per-axis mapper orders by the CANONICAL firing instant
# before its ``LIMIT``, because that limit decides which rows exist downstream
# and a row excluded there is unrecoverable. Two spellings of one instant
# compare equal here; a nonzero offset — which the ``all-combined`` fixture
# stores deliberately — orders by its true instant rather than by its
# local-time text. #869 F14: the key carries the full sub-second instant, so a
# Codex crossing fired later in the same second as a Claude alert sorts newer.
_CANON_ALERTED_AT = _alerted_at_order_key_sql()
_CANON_ALERTED_AT_M = _alerted_at_order_key_sql("m.alerted_at")


def _envelope_rows_weekly(
    conn, descriptor, limit, severity_for, account_fields, unreadable=(),
) -> list[dict]:
    # ``reset_event_id`` (v1.7.2) segments the same (week, threshold)
    # across pre-credit (0) and post-credit (event.id) cohorts, both
    # of which can be alerted. The envelope id must include the
    # segment so React's <li key={a.id}> / <tr key={a.id}> doesn't
    # collide on the duplicate (week, threshold) pair. Older clients
    # tolerate longer ids — the id is opaque to them; only the React
    # key uniqueness invariant matters.
    # The LEFT JOIN resolves the segment number into the instant its cycle
    # began (#750 S3). ``reset_event_id`` is a ``week_reset_events.id``, whose
    # AUTOINCREMENT never issues 0, so the pre-credit sentinel matches no row
    # and the mapper falls back to the week's own start below. The join is on
    # the id alone: the id IS the identity the milestone recorded, and adding
    # an account predicate could only turn a legitimately-stamped row into a
    # silent NULL.
    readable = _exclude_unreadable(unreadable, descriptor.milestone_table, "m")
    rows = conn.execute(
        f"""
        SELECT m.week_start_date, m.week_start_at, m.percent_threshold,
               m.captured_at_utc, m.alerted_at, m.cumulative_cost_usd,
               m.reset_event_id, m.account_key,
               e.effective_reset_at_utc
        FROM {descriptor.milestone_table} m
        LEFT JOIN week_reset_events e ON e.id = m.reset_event_id
        WHERE m.alerted_at IS NOT NULL{readable}
        ORDER BY {_CANON_ALERTED_AT_M} DESC
        LIMIT ?
        """,
        (limit,),
    ).fetchall()
    out: list[dict] = []
    for r in rows:
        threshold = int(r["percent_threshold"])
        cumulative = float(r["cumulative_cost_usd"])
        dpp = (cumulative / threshold) if threshold else None
        out.append({
            "id": f"weekly:{r['week_start_date']}:{threshold}:{r['reset_event_id']}",
            "axis": descriptor.id,
            "threshold": threshold,
            "severity": severity_for(threshold),
            "crossed_at": r["captured_at_utc"],
            "alerted_at": r["alerted_at"],
            **account_fields("claude", r["account_key"]),
            "context": {
                "week_start_date":     r["week_start_date"],
                # The subscription week's RESET INSTANT, which the milestone
                # row retains and `AlertEntry.context` already declares. A
                # reader given only `week_start_date` can place the window no
                # better than UTC midnight, which is wrong by the whole
                # reset-hour offset for every account that does not reset at
                # midnight. Empty string on a row that predates the column,
                # mirroring `block_start_at` on the five-hour axis below: the
                # key stays on the wire and the reader degrades to day
                # granularity instead of inventing a clock reading.
                "week_start_at":       r["week_start_at"] or "",
                # The start instant of the BILLING CYCLE this crossing
                # belongs to (#750 S3). A credit ends one cycle and begins
                # another without moving either week boundary, so a week
                # credited twice publishes three rows carrying one
                # `week_start_date` and the week alone identifies none of
                # them. Segment 0 has no reset event and its cycle begins
                # with the week. Empty string when the row retains neither
                # instant, mirroring `week_start_at` above. This is a
                # SEPARATE field on purpose: `week_start_at` is what both
                # scope kernels add seven days to, and the week's end does
                # not move when a cycle inside it does.
                "cycle_start_at":      (
                    r["effective_reset_at_utc"] or r["week_start_at"] or ""
                ),
                "cumulative_cost_usd": cumulative,
                "dollars_per_percent": dpp,
                # Round-3: parallel to the 5h context block below — both
                # axes now expose ``reset_event_id`` so downstream
                # clients (panel, modal, third-party consumers) can
                # discriminate pre- vs post-credit crossings of the
                # same (week, threshold) without scraping the
                # envelope ``id`` string. 0 = pre-credit / no-event;
                # event.id = post-credit segment.
                "reset_event_id":      int(r["reset_event_id"]),
            },
        })
    return out


def _envelope_rows_five_hour(
    conn, descriptor, limit, severity_for, account_fields, unreadable=(),
) -> list[dict]:
    # Site F (spec §3.2 bucket C / §3.3): widen the row identity to
    # include ``reset_event_id`` so post-credit (seg=event.id) crossings
    # of the same (window_key, threshold) don't collide with pre-credit
    # (seg=0) crossings on the React row key. Older clients tolerate
    # longer ids — the id is opaque to them; only the React key
    # uniqueness invariant matters. Mirrors the weekly precedent.
    readable = _exclude_unreadable(unreadable, descriptor.milestone_table, "m")
    rows = conn.execute(
        f"""
        SELECT m.five_hour_window_key, m.percent_threshold, m.captured_at_utc,
               m.alerted_at, m.block_cost_usd, m.reset_event_id, m.account_key,
               b.block_start_at
        FROM {descriptor.milestone_table} m
        LEFT JOIN five_hour_blocks b
          ON b.five_hour_window_key = m.five_hour_window_key
         AND b.account_key = m.account_key
        WHERE m.alerted_at IS NOT NULL{readable}
        ORDER BY {_CANON_ALERTED_AT_M} DESC
        LIMIT ?
        """,
        (limit,),
    ).fetchall()
    out: list[dict] = []
    for r in rows:
        threshold = int(r["percent_threshold"])
        out.append({
            "id":          (
                f"five_hour:{int(r['five_hour_window_key'])}:"
                f"{threshold}:{int(r['reset_event_id'])}"
            ),
            "axis":        descriptor.id,
            "threshold":   threshold,
            "severity":    severity_for(threshold),
            "crossed_at":  r["captured_at_utc"],
            "alerted_at":  r["alerted_at"],
            **account_fields("claude", r["account_key"]),
            "context": {
                "five_hour_window_key": int(r["five_hour_window_key"]),
                "block_start_at":       r["block_start_at"] or "",
                "block_cost_usd":       float(r["block_cost_usd"] or 0.0),
                "reset_event_id":       int(r["reset_event_id"]),
            },
        })
    return out


def _envelope_rows_budget_family(
    conn, descriptor, limit, severity_for, account_fields, unreadable=(),
) -> list[dict]:
    # Unified vendor-tagged budget axis (#143). ONE mapper backs BOTH the
    # ``budget`` (``vendor='claude'``, issue #19) and ``codex_budget``
    # (``vendor='codex'``, calendar-period-codex-budgets spec §6) axes —
    # ``descriptor.vendor`` drives the ``WHERE vendor=?`` row filter + the
    # ``COALESCE(period, <vendor-default-noun>)`` default, ``descriptor.id`` the
    # envelope id prefix, ``descriptor.milestone_table`` (now ``budget_milestones``
    # for both) the source table.
    #
    # Budget alerts are keyed by ``period_start_at`` (the resolved period-window
    # start instant — a subscription-week start for claude OR a calendar
    # period-start for codex) + the write-once ``period`` discriminator (#137) +
    # the integer threshold. No ``reset_event_id`` segment: a mid-week reset
    # (claude) or a period rollover (codex) re-anchors ``period_start_at`` so the
    # new window naturally gets fresh rows under
    # ``UNIQUE(vendor, period_start_at, period, threshold)``.
    #
    # All numbers + the ``period`` noun are read FROM THE ROW (snapshotted at
    # crossing), never live config that may have changed since (the Codex P0-4
    # lesson; Symptom 1 fix) — a user who fires alerts then switches
    # ``budget.period`` keeps the historical row's noun. ``COALESCE(period, …)``
    # renders a pre-011 NULL-sentinel row with the vendor-default noun and keeps
    # the ``id`` non-``None``; the id's ``period`` segment gives a calendar-week ↔
    # calendar-month coinciding-instant collision (now distinct coexisting rows)
    # distinct React keys.
    #
    # Byte-stable identity: the envelope id ==
    # ``f"{descriptor.id}:{period_start_at}:{period}:{threshold}"`` matches the
    # pre-#143 ``budget:…`` / ``codex_budget:…`` strings exactly (same instant
    # value, renamed key column). The per-vendor context dict KEY ORDER matches
    # the pre-#143 envelopes verbatim: the claude/``budget`` axis still emits BOTH
    # the legacy ``week_start_at`` AND ``period_start_at`` (same instant value) so
    # no existing TS consumer of ``context.week_start_at`` breaks; the
    # codex/``codex_budget`` axis emits ``period_start_at`` only.
    vendor = descriptor.vendor
    default_noun = "subscription-week" if vendor == "claude" else "calendar-month"
    readable = _exclude_unreadable(unreadable, descriptor.milestone_table)
    rows = conn.execute(
        f"""
        SELECT period_start_at,
               COALESCE(period, ?) AS period,
               threshold, crossed_at_utc, alerted_at,
               budget_usd, spent_usd, consumption_pct, account_key
        FROM {descriptor.milestone_table}
        WHERE vendor = ? AND alerted_at IS NOT NULL{readable}
        ORDER BY {_CANON_ALERTED_AT} DESC
        LIMIT ?
        """,
        (default_noun, vendor, limit),
    ).fetchall()
    out: list[dict] = []
    for r in rows:
        threshold = int(r["threshold"])
        if vendor == "claude":
            ctx = {  # key order byte-stable with the pre-#143 budget envelope
                "week_start_at":   r["period_start_at"],
                "period":          r["period"],
                "period_start_at": r["period_start_at"],
                "budget_usd":      float(r["budget_usd"]),
                "spent_usd":       float(r["spent_usd"]),
                "consumption_pct": float(r["consumption_pct"]),
            }
        else:
            ctx = {  # key order byte-stable with the pre-#143 codex_budget envelope
                "period":          r["period"],
                "period_start_at": r["period_start_at"],
                "budget_usd":      float(r["budget_usd"]),
                "spent_usd":       float(r["spent_usd"]),
                "consumption_pct": float(r["consumption_pct"]),
            }
        out.append({
            "id": (
                f"{descriptor.id}:{r['period_start_at']}:{r['period']}:{threshold}"
            ),
            "axis":       descriptor.id,
            "threshold":  threshold,
            "severity":   severity_for(threshold),
            "crossed_at": r["crossed_at_utc"],
            "alerted_at": r["alerted_at"],
            **account_fields(str(vendor), r["account_key"]),
            "context":    ctx,
        })
    return out


def _envelope_rows_projected(
    conn, descriptor, limit, severity_for, account_fields, unreadable=(),
) -> list[dict]:
    # Fourth axis (issue #121): projected-pace threshold crossings. Like
    # budget, projected alerts re-anchor ``week_start_at`` on a mid-week
    # reset, so there is NO ``reset_event_id`` segment — the new window gets
    # fresh rows under ``UNIQUE(week_start_at, period, metric, threshold)``. The
    # ``metric`` discriminator (``weekly_pct`` | ``budget_usd`` |
    # ``codex_budget_usd``) drives the frontend's metric-aware context renderer;
    # ``denominator`` + ``projected_value`` are rendered FROM THE ROW (the values
    # snapshotted at crossing), never live config that may have changed since
    # (Codex P0-4). The envelope id mirrors the dispatch payload's
    # ``projected:<week_start_at>:<period>:<metric>:<threshold>`` shape. The
    # write-once ``period`` discriminator (#137) carries no symptom-1 label here
    # — projected's ``context`` is metric-driven, never a live-config period
    # noun — so ``COALESCE(period, 'subscription-week')`` is purely for a stable
    # non-``None`` id segment on a pre-011 NULL-sentinel row (the calendar-week ↔
    # calendar-month within-metric collision otherwise shares a React key).
    #
    # #878: this is the one axis that holds alerts of both providers, so each
    # is read under its own limit. ``id`` decides which of several equal-time
    # rows are kept, and the merged rows go back in table order, which the
    # caller's stable sort keeps for alerts of one instant.
    readable = _exclude_unreadable(unreadable, descriptor.milestone_table)
    rows = []
    for owner in ("metric <> 'codex_budget_usd'", "metric = 'codex_budget_usd'"):
        rows += conn.execute(
            f"""
            SELECT id, week_start_at,
                   COALESCE(period, 'subscription-week') AS period,
                   metric, threshold, projected_value,
                   denominator, crossed_at_utc, alerted_at, account_key
            FROM {descriptor.milestone_table}
            WHERE {owner} AND alerted_at IS NOT NULL{readable}
            ORDER BY {_CANON_ALERTED_AT} DESC, id
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
    rows.sort(key=lambda r: r["id"])
    out: list[dict] = []
    for r in rows:
        threshold = int(r["threshold"])
        metric = str(r["metric"])
        out.append({
            "id": (
                f"projected:{r['week_start_at']}:{r['period']}"
                f":{metric}:{threshold}"
            ),
            "axis":       descriptor.id,
            "metric":     metric,
            "threshold":  threshold,
            "severity":   severity_for(threshold),
            "crossed_at": r["crossed_at_utc"],
            "alerted_at": r["alerted_at"],
            **account_fields(
                "codex" if metric == "codex_budget_usd" else "claude",
                r["account_key"],
            ),
            "context": {
                "week_start_at":   r["week_start_at"],
                "metric":          metric,
                "projected_value": float(r["projected_value"]),
                "denominator":     float(r["denominator"]),
            },
        })
    return out


def _envelope_rows_project_budget(
    conn, descriptor, limit, severity_for, account_fields, unreadable=(),
) -> list[dict]:
    # Fifth axis (issue #19 / #121): PER-PROJECT equiv-$ budget threshold
    # crossings. Like the global budget axis, project-budget alerts re-anchor
    # ``week_start_at`` on a mid-week reset, so there is NO ``reset_event_id``
    # segment — the new window gets fresh rows under
    # ``UNIQUE(week_start_at, project_key, threshold)``. ``project_key`` is the
    # canonical git-root (``ProjectKey.bucket_path``); the human-readable chip
    # context carries the project BASENAME, resolved through the production
    # ``_resolve_project_key`` (git-root mode) so a moved/deleted repo still
    # renders its basename from the snapshotted path (no FS dependency on a
    # live ``.git``). ``budget_usd`` / ``spent_usd`` / ``consumption_pct`` are
    # rendered FROM THE ROW (snapshotted at crossing), never live config that
    # may have changed since (Codex P0-4). The envelope id mirrors the dispatch
    # payload's ``project_budget:<week_start_at>:<project_key>:<threshold>``
    # shape (``_build_alert_payload_project_budget``).
    readable = _exclude_unreadable(unreadable, descriptor.milestone_table)
    rows = conn.execute(
        f"""
        SELECT week_start_at, project_key, threshold, budget_usd, spent_usd,
               consumption_pct, crossed_at_utc, alerted_at, account_key
        FROM {descriptor.milestone_table}
        WHERE alerted_at IS NOT NULL{readable}
        ORDER BY {_CANON_ALERTED_AT} DESC
        LIMIT ?
        """,
        (limit,),
    ).fetchall()
    c = sys.modules["cctally"]
    # Collision-aware labels via the shared primitive (#130), disambiguated
    # across the alerted ROWS (NOT live config) to preserve the
    # render-from-the-snapshotted-row invariant above — so a deleted/renamed
    # config key still renders. This is intentionally a different feed than the
    # table/notification (full config); see spec §1 Goals (Codex F1).
    label_by_key = c._project_budget_labels(
        sorted({r["project_key"] for r in rows})
    )
    out: list[dict] = []
    for r in rows:
        threshold = int(r["threshold"])
        project_key = r["project_key"]
        out.append({
            "id": (
                f"project_budget:{r['week_start_at']}:{project_key}:{threshold}"
            ),
            "axis":       descriptor.id,
            "threshold":  threshold,
            "severity":   severity_for(threshold),
            "crossed_at": r["crossed_at_utc"],
            "alerted_at": r["alerted_at"],
            **account_fields("claude", r["account_key"]),
            "context": {
                "week_start_at":   r["week_start_at"],
                "project":         label_by_key.get(project_key, project_key),
                "project_key":     project_key,
                "budget_usd":      float(r["budget_usd"]),
                "spent_usd":       float(r["spent_usd"]),
                "consumption_pct": float(r["consumption_pct"]),
            },
        })
    return out


# Keyed by ``AlertAxisDescriptor.id`` — the registry decides which axes run,
# in what order; this table supplies the bespoke heterogeneous row-mapper.
# ``budget`` (vendor='claude') and ``codex_budget`` (vendor='codex') share the
# one ``_envelope_rows_budget_family`` mapper (#143) — it reads
# ``descriptor.vendor`` for the row filter + default noun and ``descriptor.id``
# for the envelope id prefix, so the two axes stay distinct on the wire.
_ENVELOPE_AXIS_MAPPERS = {
    "weekly": _envelope_rows_weekly,
    "five_hour": _envelope_rows_five_hour,
    "budget": _envelope_rows_budget_family,
    "projected": _envelope_rows_projected,
    "project_budget": _envelope_rows_project_budget,
    "codex_budget": _envelope_rows_budget_family,
}


def _source_wire_value(value: object) -> object:
    """Copy one published source value into JSON-compatible wire material.

    Source state is frozen with mapping proxies and tuples so request threads
    cannot mutate it.  The envelope must return fresh ordinary containers
    without consulting the cache or stats databases.
    """
    if isinstance(value, Mapping):
        return {str(key): _source_wire_value(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_source_wire_value(item) for item in value]
    if isinstance(value, dt.datetime):
        return _iso_z(value)
    return value


def _source_wire_leaf(value: object) -> object:
    """``_source_wire_value`` of a node that is neither a mapping nor a
    sequence (#862 §1 F1.1's in-place walk; one module-level function, so the
    frozen-tree size memo keys on it)."""
    return _iso_z(value) if isinstance(value, dt.datetime) else value


def _source_wire_tree(value: object, lazy: bool) -> object:
    """A published source value on the wire: copied per delivery, or (the
    streamed delivery and the publication bound) walked in place."""
    if lazy and isinstance(value, (Mapping, tuple, list)):
        return FrozenTreeWire(value, leaf=_source_wire_leaf)
    return _source_wire_value(value)


def _unavailable_source_wire() -> dict:
    return {
        "availability": "unavailable",
        "freshness": "stale",
        "domain_freshness": {
            "hero": "stale",
            "quota": "stale",
            "sessions": "stale",
        },
        "warnings": [{
            "code": "source_build_failed",
            "message": "Source data could not be built.",
            "domain": "read_model",
        }],
        "data_version": "",
        "last_success_at": None,
        "capabilities": {},
        "data": None,
        # #834 S2 (#828, #829): present and null, not absent. Every source
        # entry within one schema version carries the same keys, so a client
        # never has to branch on key presence to tell a v12 payload's honest
        # "no evidence" from an older server's payload that has no such field.
        "metadata_health": None,
    }


def _source_state_to_wire(state: object, *, lazy: bool = False) -> dict:
    """Serialize one immutable source state without exposing its storage ID."""
    warnings = getattr(state, "warnings", ())
    capabilities = getattr(state, "capabilities", {})
    last_success_at = getattr(state, "last_success_at", None)
    provider_freshness = getattr(state, "freshness", "stale")
    raw_domain_freshness = getattr(state, "domain_freshness", None)
    # Additive-transition fallback: an older in-memory state has no map, so
    # every domain inherits its provider-generation value deterministically.
    domain_freshness = {
        domain: (
            raw_domain_freshness.get(domain)
            if isinstance(raw_domain_freshness, Mapping)
            and raw_domain_freshness.get(domain) in ("fresh", "stale")
            else provider_freshness
        )
        for domain in ("hero", "quota", "sessions")
    }
    return {
        "availability": getattr(state, "availability"),
        "freshness": provider_freshness,
        "domain_freshness": domain_freshness,
        "warnings": [
            {
                "code": warning.code,
                "message": warning.message,
                **({"domain": warning.domain} if warning.domain is not None else {}),
            }
            for warning in warnings
        ],
        "data_version": getattr(state, "data_version"),
        "last_success_at": (
            _iso_z(last_success_at) if isinstance(last_success_at, dt.datetime) else None
        ),
        "capabilities": {
            str(name): {
                "status": capability.status,
                **({"semantics": capability.semantics}
                   if capability.semantics is not None else {}),
            }
            for name, capability in capabilities.items()
        },
        "data": _source_wire_tree(getattr(state, "data", None), lazy),
        # #1146 §6.10: only Antigravity has a check of its own to report.
        **({"sync": _source_wire_tree(sync, False)}
           if (sync := getattr(state, "sync", None)) is not None else {}),
        # #834 S2 (#828, #829): published from the state's carrier and from
        # nowhere else, so the value the detail routes decide from and the
        # value the client normalizes are the same object. `None` on a
        # provider that describes no Codex metadata — and on every payload an
        # older server produced, which is why the client normalizes an absent
        # object to unknown rather than to healthy.
        "metadata_health": _source_wire_tree(
            getattr(state, "metadata_health", None), lazy
        ),
    }


def _source_bundle_to_envelope(bundle: object | None, *,
                               lazy: bool = False) -> dict:
    """Return S4's additive source contract from a published bundle only.

    ``lazy`` (#862 §1 F1.1) leaves each state's ``data`` and
    ``metadata_health`` trees in place as ``FrozenTreeWire`` nodes, which only
    the streaming encoder and the delivery bound read."""
    unread = {
        "source_schema_version": SOURCE_SCHEMA_VERSION,
        "default_source": "claude",
        # #1146 §6.9: nothing was read, so the first visit's tab is open.
        "default_source_pending": True,
        "source_order": list(SOURCE_ORDER),
        "sources": {source: _unavailable_source_wire() for source in SOURCE_ORDER},
    }
    if bundle is None:
        return unread
    try:
        order = tuple(bundle.source_order)
        sources = bundle.sources
        if order != SOURCE_ORDER or set(sources) != set(order):
            raise ValueError("invalid published source bundle")
        return {
            "source_schema_version": bundle.source_schema_version,
            "default_source": bundle.default_source,
            **({"default_source_pending": True}
               if bundle.default_source_pending else {}),
            "source_order": list(order),
            "sources": {
                source: _source_state_to_wire(sources[source], lazy=lazy)
                for source in order
            },
        }
    except Exception:  # Never turn an unexpected snapshot shape into request-thread I/O.
        return unread


#: How many rate-change events the envelope publishes. A metering-rate
#: transition is rare — the maintainer's store holds one — so this is a
#: bound rather than a page size, and a store holding more than a handful
#: describes a detector that is misfiring rather than a busy account.
METER_RATE_CHANGE_LIMIT = 20


def _rate_change_supersessions(conn: sqlite3.Connection) -> dict:
    """Wire `supersession` objects by transition identity (#1015 spec 5.7).

    Read through `read_rate_change_supersessions` on the build's own stats
    connection, so both the explicit `meter_rate_change_supersessions` rows
    and the supersessions derived from a transition's lineage before any
    sweep journals one are covered. `superseded_at` is the explicit event's
    sweep clock, or null for a derived-only state. Unreadable facts publish
    no supersession — the pre-#1015 row — rather than emptying the array: the
    marker and delivery paths refuse on their own when the facts cannot be
    verified.
    """
    try:
        qcal = sys.modules["cctally"]._load_sibling(
            "_cctally_quota_calibration")
        state = qcal.read_rate_change_supersessions(conn)
    except Exception:                                  # noqa: BLE001
        return {}
    return {
        tuple(identity): {
            "reason": record.reason,
            "superseded_at": record.superseded_at,
            "corrections": list(record.corrections),
        }
        for identity, record in state.by_identity.items()
    }


def _stats_epoch_below(conn: sqlite3.Connection, epoch: int) -> bool:
    try:
        return int(conn.execute("PRAGMA user_version").fetchone()[0]) < epoch
    except sqlite3.Error:
        return False


def _build_meter_rate_change_array(
    conn: sqlite3.Connection, limit: int = METER_RATE_CHANGE_LIMIT,
) -> list:
    """The #661 S2 §6.1 non-threshold event family's wire rows.

    A SEPARATE array from `alerts`, and deliberately so. Every member of
    `AXIS_REGISTRY` is a numeric threshold axis: `AlertEntry` requires a
    numeric `threshold`, its `id` is threshold-shaped, and `alert_row_owner`
    raises on a seventh axis so that adding one without deciding its
    ownership fails a test rather than shipping an invisible row. A rate
    transition has neither a threshold nor a threshold-derived severity, so
    it gets its own discriminated variant instead of being forced into that
    union.

    Each row carries the explicit severity, the old and new rates, the
    effective instant, its OWNERSHIP (which provider tab renders it) and its
    SCOPE (the account, decorated under R8 exactly as the alert rows are).
    """
    account_fields = _alert_account_resolver(conn)
    # #747: the stored `severity` column is unconstrained, so an older writer,
    # a hand-repaired row or a future kernel can put a token here that no
    # `RateChangeSeverity` border rule matches; such a row renders on the base
    # amber border with nothing reporting it. Clamp to `info` through the
    # kernel's own tuple — the same rule `_cctally_alerts._dispatch_alert_
    # notification` already applies on the notifier path, applied at the second
    # site rather than written out a third time.
    #
    # Clamped, not asserted: an assertion in the envelope builder would let one
    # malformed stored row break the entire payload, which is a worse outcome
    # than rendering that row at `info`.
    #
    # An unresolvable kernel degrades to NO clamp, which is the behaviour that
    # shipped before this change. Degrading to an empty vocabulary instead
    # would send every row — including every correct one — to `info`.
    try:
        _severities = frozenset(
            sys.modules["cctally"]._load_sibling(
                "_lib_meter_rate_change").RATE_CHANGE_SEVERITIES)
    except Exception:                                  # noqa: BLE001
        _severities = None
    try:
        rows = conn.execute(
            "SELECT provider, account_key, effective_from,"
            "       previous_units_per_point, new_units_per_point, severity,"
            "       detected_at_utc, created_at_utc,"
            "       withholding_status, detector_input_causes,"
            "       composition_provenance, baseline_withheld_days"
            "  FROM meter_rate_change_events"
            " ORDER BY unixepoch(effective_from) DESC, id DESC"
            " LIMIT ?", (int(limit),)).fetchall()
    except sqlite3.Error as exc:
        # A store predating epoch 1012 does not have the shape this SELECT
        # asks for: below 1011 there is no `meter_rate_change_events` table at
        # all, and at 1011 the table exists but the four #690 disclosure
        # columns do not. Both are answered the same way, because the rebuild
        # that supplies either is deferred to a background worker. An empty
        # array renders as "no change recorded", which is the truth on that
        # store, rather than emptying the envelope.
        #
        # Every other error is a failed read, not an answer (#1179): the build
        # leg records it. That includes a missing column on a current store.
        if not (str(exc).startswith(("no such table", "no such column"))
                and _stats_epoch_below(conn, 1012)):
            raise
        return []
    supersessions = _rate_change_supersessions(conn) if rows else {}
    out: list[dict] = []
    for (provider, account_key, effective_from, previous, new, severity,
         detected_at, created_at, status, causes, provenance,
         baseline_days) in rows:
        severity_token = str(severity or "info")
        if _severities is not None and severity_token not in _severities:
            severity_token = "info"
        entry = {
            # Opaque React key. It is never parsed — the same contract the
            # alert `id` carries.
            "id": f"meter_rate_change:{provider}:{account_key}:{effective_from}",
            "family": "meter_rate_change",
            "provider": str(provider),
            "owner": str(provider),
            "severity": severity_token,
            "effective_from": str(effective_from),
            "detected_at": str(detected_at or created_at or ""),
            "recorded_at": str(created_at or ""),
            "previous_units_per_point": (
                None if previous is None else float(previous)),
            "new_units_per_point": None if new is None else float(new),
            # #690: the disclosure evidence, published ALWAYS and nulled
            # rather than dropped. `null`, `[]` and `0` are three distinct
            # states the client must be able to tell apart: null means legacy
            # or unrecoverable evidence, `[]` means assessed with no such
            # origin, and 0 means a clean baseline. The two array columns are
            # decoded from their canonical JSON rather than forwarded as
            # strings, so the client receives typed arrays; a column that
            # will not decode degrades to null, which is the honest "cannot
            # be read" answer and never an empty measurement.
            "withholding_status": (
                None if status is None else str(status)),
            "detector_input_causes": _decode_evidence_array(causes),
            "composition_provenance": _decode_evidence_array(provenance),
            "baseline_withheld_days": (
                None if baseline_days is None else int(baseline_days)),
            # #1015 spec 5.7 (U2): published always and nulled, so the client
            # can tell an ordinary row (null) from one an older server sent
            # (absent). The row and its historical values are kept.
            "supersession": supersessions.get(
                (str(provider), str(account_key), str(effective_from))),
        }
        entry.update(account_fields(str(provider), account_key))
        out.append(entry)
    return out


def _decode_evidence_array(value) -> "list | None":
    """One stored evidence column as a typed list, or None (#690).

    The column holds a canonical JSON array of enum VALUES. Decoding here
    rather than forwarding the string keeps the wire contract typed and keeps
    the null-versus-empty distinction intact on the client: `null` and `[]`
    are different answers and a string `"[]"` would be neither.

    Anything that will not decode to a list degrades to None. That is the
    honest "cannot be read" answer; returning `[]` would publish an empty
    MEASUREMENT — assessed, no such origin — for a column nobody could read.
    """
    if value is None:
        return None
    try:
        decoded = json.loads(value)
    except (TypeError, ValueError):
        return None
    return decoded if isinstance(decoded, list) else None


def _build_alerts_envelope_array(
    conn: sqlite3.Connection,
    limit: int = 100,
) -> list[dict]:
    """Return the ``alerts`` array for the SSE snapshot envelope.

    Union of ``percent_milestones``, ``five_hour_milestones``,
    ``budget_milestones`` (vendor-tagged — backs BOTH the ``budget`` and
    ``codex_budget`` axes since #143), ``projected_milestones``, and
    ``project_budget_milestones`` rows with
    ``alerted_at IS NOT NULL``, ordered newest-first by ``alerted_at``, capped at
    the newest ``limit`` of Claude and of Codex each (default 100, so at most
    200 rows). The Claude view is filtered out of this list afterwards, so one
    limit over both would let newer Codex alerts hide Claude's (#878). The
    client shows 10 in the panel and 100 in the modal. Forward-only
    semantics: only rows the alert-dispatch path stamped get included; pre-deploy
    crossings stay NULL and are intentionally invisible (spec §4.3).

    All six axes share the same envelope schema; the ``axis`` field
    (``weekly`` / ``five_hour`` / ``budget`` / ``projected`` /
    ``project_budget`` / ``codex_budget``) discriminates. The ``projected`` axis
    additionally carries a top-level ``metric`` (``weekly_pct`` | ``budget_usd``
    | ``codex_budget_usd``) so the frontend can pick its metric-aware context
    renderer; ``project_budget``
    carries the project basename + ``$spent of $budget`` in its context;
    ``budget`` + ``codex_budget`` carry a ``period`` discriminator
    (subscription-week / calendar-week / calendar-month) so the frontend renders
    a period-aware "Month" / "Calendar week" / "Week" label.

    Per-axis ``LIMIT`` is applied at the SQL level (each query may yield
    up to ``limit``, ``projected`` that many per provider) and the union is
    re-sorted + cut per provider — important for the boundary case where one
    axis has ``limit`` rows and the other has more recent ones that would
    otherwise be dropped before the final sort.

    **Registry-driven (Task F).** The *set* of axes, their union *order*,
    and each axis's ``milestone_table`` come from
    ``_lib_alert_axes.AXIS_REGISTRY`` — adding a future axis is "register a
    descriptor + add a row-mapper", not "hand-roll a parallel branch". The
    SQL stays genuinely heterogeneous per axis (Codex P0-3: different
    columns, JOINs, id shapes), so each descriptor pairs with a bespoke
    row-mapper keyed by ``descriptor.id`` in ``_ENVELOPE_AXIS_MAPPERS``. The
    shared ``severity_for`` kernel stamps the additive ``severity`` field on
    every item (single severity authority, consumed by the frontend too).
    """
    # Imported on use: the TUI module is large and itself builds this list.
    from _cctally_tui import alert_row_owner

    c = sys.modules["cctally"]
    registry = c.AXIS_REGISTRY
    severity_for = c.severity_for
    account_fields = _alert_account_resolver(conn)
    unreadable = _unreadable_alert_times(conn)
    out: list[dict] = []
    for descriptor in registry:
        mapper = _ENVELOPE_AXIS_MAPPERS.get(descriptor.id)
        if mapper is None:  # pragma: no cover - registry/mapper drift guard
            continue
        out.extend(mapper(
            conn, descriptor, limit, severity_for, account_fields, unreadable,
        ))

    # Python's list.sort is stable. When two alerts share the same
    # `alerted_at` instant (rare; multiple axes firing within the same
    # second), the union order (weekly, then 5h, then budget, then
    # projected) determines the tiebreaker — no extra deterministic key is
    # added because the spec doesn't require one.
    #
    # #556 S3 §2.3: the cut below is a truncation, so this re-sort compares
    # instants rather than spellings. Each axis was already cut by its own
    # canonical SQL expression, but the axes are merged raw, so two
    # differently-spelled instants meet for the first time right here.
    def _order_key(alert):
        # A raise here empties the whole legacy array AND the Claude projection
        # derived from it, so the diagnostic must name the offending row the way
        # `_combined_alert_rows` does — otherwise the operator sees an empty
        # panel and a message that identifies nothing.
        try:
            return _alerted_at_order_key(alert["alerted_at"])
        except (KeyError, ValueError) as exc:
            identity = alert.get("key") or alert.get("id")
            raise ValueError(
                f"alert row {identity!r} (axis {alert.get('axis')!r}): {exc}"
            ) from exc

    out.sort(key=_order_key, reverse=True)
    # The owner is the one the Claude view filters by. The registry keeps
    # Antigravity's axes out of this list; its source has its own.
    kept = {"claude": 0, "codex": 0}
    newest = []
    for alert in out:
        owner = alert_row_owner(
            alert["axis"], alert.get("vendor"), alert.get("metric"))
        if kept[owner] < limit:
            kept[owner] += 1
            newest.append(alert)
    return newest


def _sync_failure_envelope(
    error: str | None,
    attributions=(),
    alert_diagnostics=(),
) -> dict | None:
    """Classify a raw server sync failure into a privacy-safe UI contract.

    ``alert_diagnostics`` are the alerts whose stored time cannot be read
    (#575). The sync itself worked, so they are named only when nothing
    failed."""
    if not error:
        if not alert_diagnostics:
            return None
        first, more = alert_diagnostics[0], len(alert_diagnostics) - 1
        return {
            "kind": "alert_time_unreadable",
            "label": "⚠ alert time unreadable",
            "detail": (
                f"{first.label} alert, row {first.row_id}: {first.column} cannot "
                "be read. The alert is not listed."
                + (f" {more} more." if more else "")),
            "action": None,
        }

    def attributed(
        database: str, *, corruption: bool = False, leg: str | None = None,
        sqlite_busy: bool = False,
    ) -> bool:
        for item in attributions or ():
            item_database = (
                item.get("database") if isinstance(item, dict)
                else getattr(item, "database", None)
            )
            item_corruption = (
                item.get("corruption") if isinstance(item, dict)
                else getattr(item, "corruption", False)
            )
            item_leg = (
                item.get("leg") if isinstance(item, dict)
                else getattr(item, "leg", None)
            )
            item_busy = (
                item.get("sqlite_busy") if isinstance(item, dict)
                else getattr(item, "sqlite_busy", False)
            )
            if item_database == database and (
                not corruption or bool(item_corruption)
            ) and (leg is None or item_leg == leg) and (
                not sqlite_busy or bool(item_busy)
            ):
                return True
        return False

    # Typed stats ownership wins mixed failures. Raw error text is deliberately
    # not consulted for database identity: it may contain both cache and stats
    # messages and can carry private local paths.
    if attributed("stats", corruption=True):
        return {
            "kind": "stats_corruption",
            "label": "⚠ stats recovery needed",
            "detail": "The dashboard statistics database could not be read safely.",
            "action": "cctally db repair --db stats --yes",
        }

    # #932 §4.1: an epoch deferral whose admission FAILED has no rebuild
    # running (no marker, no worker), so "rebuilding" would be false. It is the
    # existing server-sync error until a later admission succeeds.
    def field(item, key, default=None):
        return (item.get(key, default) if isinstance(item, dict)
                else getattr(item, key, default))

    for item in attributions or ():
        if (field(item, "database") == "stats"
                and not bool(field(item, "corruption", False))
                and bool(field(item, "deferred", False))
                and field(item, "deferral_outcome") == "failed"):
            return {
                "kind": "server_sync",
                "label": "⚠ server sync error",
                "detail": "The server could not complete its background sync.",
                "action": None,
            }

    # #1199 §4.4: only an explicit deferral has a rebuild running. Every other
    # stats failure is named by its own cause, and one with no known cause
    # claims none: neither a rebuild, nor another command, nor a cache repair
    # (the text rules below would read its "maintenance is in progress" so).
    stats_failures = [item for item in attributions or ()
                      if field(item, "database") == "stats"]
    if any(field(item, "leg") == "stats-open"
           and field(item, "deferred", False)
           and field(item, "deferral_outcome") in ("spawned", "pending")
           for item in stats_failures):
        return {
            "kind": "maintenance_active",
            "label": "stats index rebuilding",
            "detail": "The dashboard statistics index is rebuilding in the background.",
            "action": None,
        }
    if any(field(item, "refusal") == "maintenance"
           and field(item, "refusal_source") == "lock"
           for item in stats_failures):
        # Neutral on purpose: vacuum, rederive, skip and unskip hold the same
        # lock as a rebuild.
        return {
            "kind": "maintenance_active",
            "label": "stats maintenance in progress",
            "detail": (
                "Another cctally command is maintaining the statistics "
                "database."
            ),
            "action": None,
        }
    if any(field(item, "refusal") == "busy" for item in stats_failures):
        return {
            "kind": "server_sync",
            "label": "⚠ stats database busy",
            "detail": (
                "Another cctally process kept the statistics database "
                "locked. The next refresh tries again."
            ),
            "action": None,
        }
    if any(field(item, "refusal_source") == "rollback_required"
           for item in stats_failures):
        return {
            "kind": "server_sync",
            "label": "⚠ stats recovery pending",
            "detail": (
                "An interrupted write to the statistics database has to be "
                "rolled back. The next refresh does it."
            ),
            "action": None,
        }
    if stats_failures:
        return {
            "kind": "server_sync",
            "label": "⚠ server sync error",
            "detail": "The server could not complete its background sync.",
            "action": None,
        }

    # #496 S5b. A refused quota-projection read is the one attribution whose
    # remedy the user can act on immediately, and without this branch it fell
    # through to the terminal default below: `database="other"` matches nothing
    # above it, so the chip read "⚠ server sync error" with no action, while
    # the message naming `cctally cache-sync` sat in `last_sync_error`, which
    # this module's own contract forbids putting in a visible text, title or
    # aria surface. Keyed on the leg rather than on the raw text, because
    # `database="other"` is deliberately generic and text classification is
    # what the attribution vocabulary exists to replace.
    if attributed("other", leg="quota-projection"):
        return {
            "kind": "quota_projection_incomplete",
            "label": "quota view reconciling",
            "detail": (
                "The quota view is being rebuilt after an interrupted cache "
                "recovery."
            ),
            "action": "cctally cache-sync",
        }

    # The transcript stores are intentionally outside core dashboard
    # generations. An error typed as theirs therefore degrades through the
    # generic server contract: Doctor owns integrity diagnosis, and raw SQLite
    # wording must never manufacture a cache.db repair action for them.
    if attributed("conversations"):
        return {
            "kind": "server_sync",
            "label": "⚠ server sync error",
            "detail": "The server could not complete its background sync.",
            "action": None,
        }

    text = error.casefold()
    # Maintenance ownership supplies a more specific recovery action than a
    # secondary busy attribution from another leg in the same failed tick.
    # Classify those markers before the typed busy fallback so a blocked stale
    # owner is never told merely to checkpoint the WAL.
    if (
        "stale maintenance marker" in text
        or "stale repair marker" in text
        or "recovery could not claim maintenance" in text
    ):
        return {
            "kind": "maintenance_stale",
            "label": "⚠ cache repair blocked",
            "detail": "A stale cache repair owner is blocking server sync.",
            "action": "cctally cache-sync --rebuild",
        }
    # #787 / #861 spec 5.11: a query session refuses cache.db while a repair
    # holds its marker as "cache.db recovery is pending" (only the query
    # layer's precheck writes that text). The owner resolves it itself, so it
    # is the repair in progress, not the rebuild the generic "cache.db
    # recovery" match below asks for. The ingesting tick reaches this state
    # through its ingest's maintenance text; a no-ingest rebuild only through
    # this one.
    if ("maintenance is in progress" in text
            or "cache.db recovery is pending" in text):
        return {
            "kind": "maintenance_active",
            "label": "cache repair in progress",
            "detail": "Another cctally process is repairing the server cache.",
            "action": None,
        }

    # #583 S2 §7. A locked cache.db is named rather than left in the generic
    # bucket. Typed attribution only — a blanket uncorrupted-cache branch
    # would be too broad, because ANY exception raised while reading cache.db
    # produces that attribution and every one would then be told to
    # checkpoint. `database="stats_or_cache"` deliberately does NOT reach here:
    # that value means ownership was not established, and a guess would
    # produce a confidently wrong remedy.
    # Corruption outranks busy, and the gate is required rather than implied by
    # branch order: `attributed(...)` scans the WHOLE attribution list, so
    # without it a tick carrying a corruption-shaped cache attribution AND a
    # separate busy one rendered "cache database busy" and dropped the
    # corruption message — the more urgent of the two, whose remedy is not
    # interchangeable with a checkpoint.
    if attributed("cache", sqlite_busy=True) and not attributed(
        "cache", corruption=True
    ):
        return {
            "kind": "cache_busy",
            "label": "⚠ cache database busy",
            "detail": (
                "The dashboard could not complete sync because cache.db "
                "stayed locked."
            ),
            "action": "cctally db checkpoint",
        }

    c = sys.modules["cctally"]
    if (
        attributed("cache", corruption=True)
        or c._is_sqlite_corruption_error(error)
        or "cache.db recovery" in text
        or "cache.db is still open" in text
    ):
        return {
            "kind": "cache_corruption",
            "label": "⚠ cache recovery needed",
            "detail": "The server cache database could not be read safely.",
            "action": "cctally cache-sync --rebuild",
        }
    return {
        "kind": "server_sync",
        "label": "⚠ server sync error",
        "detail": "The server could not complete its background sync.",
        "action": None,
    }


def _sync_activity_envelope(activity: "dict | None") -> dict:
    """Serialize `_SnapshotRef`'s queue/activity state (#583 S2 spec 6.2).

    Always returns a complete object: a snapshot built before the reference
    stamped one carries ``None``, and an absent object must read as idle
    rather than as a missing key the client has to special-case.

    ``server_epoch`` is a fixed-length, per-process token with no data content.
    It is excluded from `bin/cctally-snapshot-measure`'s stable digest and
    sentinelized by `bin/cctally-dashboard-test`, the same treatment
    ``data_version`` and ``doctor`` already get. Everything else here is real
    published content and stays in the digest.
    """
    act = activity or {}
    return {
        "server_epoch": act.get("server_epoch") or "",
        "rebuilding": bool(act.get("rebuilding", False)),
        "requested_id": int(act.get("requested_id", 0)),
        "started_id": int(act.get("started_id", 0)),
        "settled_id": int(act.get("settled_id", 0)),
        "settled_status": act.get("settled_status"),
        # Tuples are not JSON. Convert here rather than relying on the encoder
        # rendering one as an array by luck. The isinstance filter is a
        # fail-open guard: `dict(w)` raises on a non-mapping, and this
        # serializer runs on every published frame, so one malformed warning
        # would take down the whole envelope rather than drop one entry. The
        # test is `Mapping`, not `dict`, because the thing that raises is a
        # NON-mapping; a mapping that is merely not a `dict` converts fine, and
        # rejecting it would silently drop a good warning — and this field is
        # the only place a queued request's deferred outcome is reported.
        "settled_warnings": [
            dict(w) for w in (act.get("settled_warnings") or ())
            if isinstance(w, Mapping)
        ],
    }


#: How far two subscription-week anchors may drift and still count as the
#: same reset domain. The week anchor is normalized to the hour to absorb
#: Anthropic's reset jitter, so two hours is comfortably wider than the
#: jitter and far narrower than the shortest interval a synthesized
#: mid-week row could produce.
_RESET_DOMAIN_TOLERANCE_SECONDS = 2 * 3600
_SUBSCRIPTION_WEEK_SECONDS = 7 * 24 * 3600


def _same_reset_domain(current_start, prior_start) -> bool:
    """Whether two week anchors belong to the same reset domain.

    Spec §10.1 requires the prior operand to share the current row's reset
    domain. The rows carry no domain field, so it is derived from the one
    thing they always carry: two anchors are in the same domain when they
    are a whole number of subscription weeks apart. A row synthesized by
    reset or credit handling sits at a fractional offset and is skipped
    rather than silently used, which is exactly what that clause is for.
    """
    if current_start is None or prior_start is None:
        return False
    delta = (current_start - prior_start).total_seconds()
    if delta <= 0:
        return False
    offset = delta % _SUBSCRIPTION_WEEK_SECONDS
    return min(offset, _SUBSCRIPTION_WEEK_SECONDS - offset) <= \
        _RESET_DOMAIN_TOLERANCE_SECONDS


def _cause_presentation(code):
    """The §8 presentation fields for one cause, or None for no cause.

    ADDITIVE beside the machine `code`, which is unchanged and stays the
    stable value a client keys on. A client that receives no presentation
    fields — a new tab against an older server, which `execvp` makes
    ordinary — derives the short token from the code itself through the same
    named function this uses.
    """
    if not code:
        return None
    try:
        copy = sys.modules["cctally"]._load_sibling("_lib_quota_copy")
    except Exception:                                  # noqa: BLE001
        return None
    out = copy.presentation(code)
    return out or None


def _basis_presentation(basis):
    """The shared two-register projection-basis copy, or None.

    Separate from `_cause_presentation`: a basis describes a present figure's
    provenance and never joins the withholding-cause vocabulary.
    """
    if not basis:
        return None
    try:
        copy = sys.modules["cctally"]._load_sibling("_lib_quota_copy")
    except Exception:                                  # noqa: BLE001
        return None
    out = copy.basis_presentation(basis)
    return out or None


def _trend_week_start_at(w) -> "str | None":
    """``TuiTrendRow.week_start_at`` as canonical UTC ISO, or None.

    #750 S4 §3.1. The row already carries the instant as a required
    `dt.datetime`; the envelope simply omitted it, so the client had only
    `label` to key on and a credited week's cycles can render one label.
    `getattr` tolerates the minimal trend shapes (SimpleNamespace test rows,
    older fixtures) the neighbouring fields already tolerate.
    """
    value = getattr(w, "week_start_at", None)
    if value is None:
        return None
    if isinstance(value, str):
        return value
    try:
        return value.astimezone(dt.timezone.utc).isoformat().replace(
            "+00:00", "Z")
    except (AttributeError, TypeError, ValueError):
        return None


def _forecast_quota_envelope(fc, cw, rate_change):
    """Spec §10's optional typed `forecast.quota` object.

    Additive, and deliberately does NOT bump `source_schema_version`: that
    field describes the provider-source bundles, not this.

    Every quantity here was already computed. The basis, the codes, the
    corrected interval and the calibrated triple come off the forecast the
    envelope is already serializing, and `rate_change` is the caller's cheap
    calibration-file read. Nothing here opens a store.

    NO PRESENTATION LATCH: this is rebuilt from the current forecast on
    every refresh, so the surface switches with the shared selector rather
    than presenting a model whose evidence has since been withheld.
    """
    if fc is None:
        return None
    inputs = getattr(fc, "inputs", None)
    interval = getattr(inputs, "p_now_interval", None)
    code = getattr(fc, "projection_code", None)
    calibration_code = getattr(inputs, "calibrated_withheld_code", None)
    consumption = getattr(inputs, "calibrated_consumption_pct", None)
    consumption_interval = getattr(
        inputs, "calibrated_consumption_interval", None)
    observed = getattr(cw, "used_pct", None) if cw is not None else None
    basis = getattr(fc, "projection_basis", None)
    projection = getattr(fc, "week_avg_projection_pct", None)
    headroom = getattr(inputs, "calibrated_headroom_pct", None)
    # The calibrated view is published as a UNIT (#661 S2 review, D2).
    #
    # `select_projection_basis` reads ONLY `calibrated_projection_pct`, so a
    # non-null projection beside a null modelled consumption would publish
    # `basis: "calibrated"` over a number the model does not state — a modal
    # reading "basis: model" above "modelled consumption: —". The invariant
    # held until now only because `_calibrated_week_detail` sets the whole
    # triple or none of it, which is the producer's discipline rather than a
    # property of this serializer.
    #
    # WITHHELD rather than demoted. Demoting to `corrected-meter` would
    # relabel a number the calibrated model produced, and the meter's own
    # projection is not on this forecast to substitute, so there is nothing
    # honest to publish. `withheld` is an already-rendered basis on the panel
    # and in the modal, and it carries a cause.
    # `projection is None` is included for completeness rather than because
    # it is reachable: `select_projection_basis` reads `calibrated_projection_pct`,
    # so a null projection does not yield this basis in the first place, and
    # `bin/_lib_forecast.py` nulls the projection only on its WITHHELD branch.
    # The argument that motivates the other two operands -- that the whole
    # triple is the producer's discipline and not a property of this
    # serializer -- applies to the projection identically, so leaving it out
    # would make the guard state a narrower invariant than the one it means.
    if basis == "calibrated" and (projection is None
                                  or consumption is None
                                  or headroom is None):
        basis = "withheld"
        projection = None
        consumption = None
        consumption_interval = None
        headroom = None
        code = code or "unavailable"
        calibration_code = calibration_code or "unavailable"
    return {
        "basis":              basis,
        "basis_presentation": _basis_presentation(basis),
        "projection_pct":     projection,
        "right_censored":     bool(getattr(fc, "right_censored", False)),
        # The cause of a WITHHELD projection, and separately why the
        # CALIBRATED basis was not reached. They are different questions and
        # a surface that collapses them says nothing when it falls back.
        "code":               code,
        "code_presentation":  _cause_presentation(code),
        "calibration_code":   calibration_code,
        "calibration_code_presentation":
            _cause_presentation(calibration_code),
        # The corrected-meter interval a displayed reading denotes. `hi` is
        # null at a right-censored 100, which is unbounded above.
        "corrected_interval":
            None if interval is None
            else {"lo": interval[0], "hi": interval[1]},
        "calibrated_consumption_pct": consumption,
        "calibrated_consumption_interval":
            None if not consumption_interval
            else {"lo": consumption_interval[0],
                  "hi": consumption_interval[1]},
        "calibrated_headroom_pct": headroom,
        "rate_change":        rate_change,
        # Spec §10: the observed meter minus the modelled local quota,
        # labelled as exactly that. It is a DIFFERENCE between two
        # quantities and does not identify or estimate usage from another
        # machine; the modal states that sentence, and it is null unless
        # both sides exist.
        "observed_minus_modelled_pct":
            None if (observed is None or consumption is None)
            else observed - consumption,
    }


def _header_rate_and_delta(current_rate, current_week_start, trend):
    """`(dollar_per_pct, vs_last_week_delta)` from ONE current operand.

    Spec §10.1, and the defect it closes: `header.dollar_per_pct` came from
    `_tui_build_current_week` while `header.vs_last_week_delta` came from the
    operand `build_trend_view` returned. Two computations, no guard, so the
    hero could publish a week-over-week comparison on a screen stating no
    `$ / 1%` at all.

    Both values are computed here, from the header's own current operand,
    before serialization — so the client never reconciles two differently
    sourced "current" values. When the current rate is absent BOTH are null,
    because a delta measured from an absent operand is not a delta.

    The prior operand is the NEAREST COMPARABLE completed row, and
    comparable is the exact list §10.1 gives. Provider and account scope are
    properties of the whole snapshot, so every row in `trend` shares them by
    construction; what has to be tested per row is the remaining three:

      * a completed rather than current interval (`is_current` is False);
      * a non-null rate on that row; and
      * the same reset domain as the current week.

    A row failing any of them is SKIPPED and the walk continues to the next
    older row, rather than the delta being abandoned or the row being used.

    NEAREST IS BY ANCHOR, not by list position. The walk used to be
    `reversed(list(trend))`, which makes "nearest" mean "last in the list" and
    rests the whole clause on `snap.trend` arriving ascending. That holds for
    `build_trend_view` and for every committed fixture and was stated nowhere,
    and `_same_reset_domain` accepts any positive whole-week multiple, so a
    row twenty weeks back was as comparable as one week back. The candidates
    are therefore ordered here, newest anchor first. A row carrying no anchor
    sorts last and is skipped by the reset-domain test anyway.
    """
    if current_rate is None:
        return None, None
    # Only rows whose anchor is a `datetime` are sorted; anything else keeps
    # list order after them. `sorted` compares the keys, so one naive anchor
    # beside an aware one -- or a `str` anchor, which the sibling row type at
    # `bin/_lib_view_models.py:174` carries -- would raise `TypeError` inside
    # the dashboard's serialization path and surface as a 500 rather than a
    # withheld figure. `build_trend_view` emits aware datetimes today, so the
    # partition is a guard against a future producer, not a live defect.
    # Ties keep list order, because `sorted` is stable: two rows sharing an
    # anchor resolve to the earlier one in `trend`.
    rows = list(trend or ())
    anchored = [r for r in rows
                if isinstance(getattr(r, "week_start_at", None), dt.datetime)]
    unanchored = [r for r in rows
                  if not isinstance(getattr(r, "week_start_at", None),
                                    dt.datetime)]
    aware = [r for r in anchored if r.week_start_at.tzinfo is not None]
    naive = [r for r in anchored if r.week_start_at.tzinfo is None]
    candidates = (
        sorted(aware, key=lambda row: row.week_start_at, reverse=True)
        + sorted(naive, key=lambda row: row.week_start_at, reverse=True)
        + unanchored
    )
    for row in candidates:
        if getattr(row, "is_current", False):
            continue
        prior_rate = getattr(row, "dollars_per_percent", None)
        if prior_rate is None:
            continue
        if not _same_reset_domain(current_week_start,
                                  getattr(row, "week_start_at", None)):
            continue
        return current_rate, current_rate - prior_rate
    return current_rate, None


def current_week_freshness(captured, *, now_utc: "dt.datetime",
                           oauth_usage_cfg: "dict | None" = None
                           ) -> "dict | None":
    """`current_week.freshness` (``{label, captured_at, age_seconds}``) of a
    confirming-reading instant, or None when there is none. The one
    derivation the envelope and the source payload's idle refresh share
    (#1018 twin spec 5.4/5.5)."""
    if not isinstance(captured, dt.datetime):
        return None
    if captured.tzinfo is None:
        captured = captured.replace(tzinfo=dt.timezone.utc)
    age_s = max(0.0, (now_utc - captured).total_seconds())
    _fresh_cfg = (
        oauth_usage_cfg if oauth_usage_cfg is not None
        else sys.modules["cctally"]._OAUTH_USAGE_DEFAULTS
    )
    return {
        "label":        sys.modules["cctally"]._freshness_label(age_s, _fresh_cfg),
        "captured_at":  _iso_z(captured),
        "age_seconds":  int(age_s),
    }


def _week_label(cw, tz) -> "str | None":
    """``header.week_label`` of a Current Week card, in the display zone."""
    ws = getattr(cw, "week_start_at", None)
    we = getattr(cw, "week_end_at", None)
    if ws is None:
        return None
    label = format_display_dt(ws, tz, fmt='%b %d', suffix=False)
    if we is None:
        return label
    # Full window "Apr 13–20" so the dashboard matches the TUI/report
    # headers and doesn't hide month crossings (e.g. "Apr 27–May 03").
    # En-dash U+2013 matches the TUI format at cmd_tui.
    return f"{label}–{format_display_dt(we, tz, fmt='%b %d', suffix=False)}"


def _current_week_wire(cw, *, percent_milestones, five_hour_milestones,
                       week_index, now_utc: "dt.datetime",
                       oauth_usage_cfg: "dict | None",
                       delivery_slots: bool) -> dict:
    """The `current_week` object of one card and its three legs: the top-level
    card's, and each focused account's (#960)."""
    # Freshness (spec §3.4) is derived from cw.latest_weekly_reading_at, the
    # newest genuine reading confirming the displayed value (#1018 twin spec
    # 5.4). None without a resolvable confirmation; the React client renders a
    # placeholder then. `last_snapshot_age_sec` below keeps the stored row's
    # capture.
    captured = getattr(cw, "latest_weekly_reading_at", None)
    if delivery_slots and isinstance(captured, dt.datetime):
        freshness = _FreshnessSlot(captured)
    else:
        freshness = current_week_freshness(
            captured, now_utc=now_utc, oauth_usage_cfg=oauth_usage_cfg)
    reset_at_utc = getattr(cw, "week_end_at", None)
    return {
        "used_pct":                 cw.used_pct,
        "five_hour_pct":            cw.five_hour_pct,
        "five_hour_resets_in_sec":
            None if cw.five_hour_resets_at is None
            else _ClockSlot("until", cw.five_hour_resets_at)
            if delivery_slots
            else max(0, int((cw.five_hour_resets_at - now_utc).total_seconds())),
        "spent_usd":                cw.spent_usd,
        # #556 S1 §3.3 — the token half of the same accumulation pass
        # that produced `spent_usd`. `getattr` keeps legacy fixture
        # modules that construct `TuiCurrentWeek` without the field
        # serializing, the same way `five_hour_block` does.
        "total_tokens":             getattr(cw, "total_tokens", 0),
        "dollar_per_pct":           cw.dollars_per_percent,
        # #556 S1 §3.5 — the effective cycle start, the companion of
        # the already-published `reset_at_utc` end. Composition needs
        # BOTH bounds to label the Claude leg's period, and the source
        # version needs them to detect a nominal rollover (§3.6).
        # Effective, not nominal: `_tui_build_current_week` stores this
        # AFTER `_apply_midweek_reset_override`.
        "week_start_at":            _iso_z(getattr(cw, "week_start_at", None)),
        "reset_at_utc":             _iso_z(reset_at_utc),
        "reset_in_sec":
            None if reset_at_utc is None
            else _ClockSlot("until", reset_at_utc)
            if delivery_slots
            else max(0, int((reset_at_utc - now_utc).total_seconds())),
        "last_snapshot_age_sec":
            None if cw.latest_snapshot_at is None
            else _ClockSlot("since", cw.latest_snapshot_at)
            if delivery_slots
            else max(0, int((now_utc - cw.latest_snapshot_at).total_seconds())),
        "freshness":                freshness,
        # Current 5h block (spec §4.1) — populated upstream by
        # `_tui_build_current_week`. `getattr` with default keeps
        # legacy fixture modules that construct TuiCurrentWeek
        # directly (without the new field) compatible.
        # #834 S1 (#836): the ONE publication site, so
        # `_five_hour_block_wire` is where the internal selector fields
        # are dropped and the wire shape stays byte-unchanged.
        "five_hour_block":          _five_hour_block_wire(
            getattr(cw, "five_hour_block", None)),
        "milestones": [
            {
                "percent":                m.percent,
                "crossed_at_utc":         _iso_z(m.crossed_at),
                "cumulative_usd":         round(m.cumulative_cost_usd, 4),
                "marginal_usd":
                    None if m.marginal_cost_usd is None
                    else round(m.marginal_cost_usd, 4),
                "five_hour_pct_at_cross": m.five_hour_pct_at_crossing,
                **sys.modules["cctally"].retired_crossing_wire(
                    m.five_hour_retired,
                    m.effective_five_hour_pct_at_crossing),
            }
            for m in _checked(percent_milestones)
        ],
        # Spec §5.3 (Codex r1 finding 3) — NEW envelope key
        # parallel to ``milestones`` (which carries the WEEKLY
        # timeline). 5h-block milestones for the active block,
        # in capture-time order, both pre- and post-credit
        # segments included (bucket B per §3.2 — no
        # ``reset_event_id`` filter; the React layer renders
        # repeated thresholds as distinct rows keyed on
        # ``reset_event_id``). Empty list when no 5h block is
        # bound or the data source crashed during sync
        # (recorded on ``last_sync_error``).
        "five_hour_milestones":     five_hour_milestones,
        # Hero-modal historical-milestone navigation index (spec §3).
        # Additive/optional: newest-first per-week entries built on the
        # non-idle rebuild and stored on the snapshot; ``getattr``
        # default keeps legacy/positional fixture snapshots serializing
        # (they emit ``[]``). Historical rows never ride the envelope.
        "week_index":               week_index,
    }


def _forecast_wire(fc, view, cw, rate_change):
    """The same view, explanation and quota routing at root and under focus."""
    if fc is None:
        return None
    if view is not None:
        average, recent = view.week_avg_projection_pct, view.recent_24h_projection_pct
        verdict, confidence = view.dashboard_verdict, view.confidence
        budget_100, budget_90 = view.budget_100_per_day_usd, view.budget_90_per_day_usd
    else:
        # Legacy fixtures carry the output alone. Use the view's own routing.
        from _lib_view_models import (
            _forecast_budgets, _forecast_dashboard_verdict_of, _forecast_projection_pcts)
        average, recent = _forecast_projection_pcts(fc)
        verdict = _forecast_dashboard_verdict_of(fc)
        confidence = getattr(getattr(fc, "inputs", None), "confidence", None)
        budget_100, budget_90 = _forecast_budgets(fc)
    return {
        "verdict":                    verdict,
        "week_avg_projection_pct":    average,
        "recent_24h_projection_pct":  recent,
        "budget_100_per_day_usd":     budget_100,
        "budget_90_per_day_usd":      budget_90,
        "confidence":                 confidence or "unknown",
        "confidence_score":           (7 if confidence == "high"
                                       else 2 if confidence == "low" else 0),
        "explain": sys.modules["cctally"]._build_forecast_json_payload(fc),
        "quota": _forecast_quota_envelope(fc, cw, rate_change),
    }


def _claude_current_weeks_wire(snap, *, tz, now_utc: "dt.datetime",
                               oauth_usage_cfg: "dict | None",
                               delivery_slots: bool) -> "dict | None":
    """``claude_current_weeks`` (#960): each Claude account's own week, keyed
    by account in roster order, or None below the R8 threshold.

    Judged against this envelope's clock, because a published snapshot can
    outlive what it describes: a child whose cycle has ended is
    ``no_current_reading``, and a five-hour reading past its expiry is null.
    """
    children = getattr(snap, "claude_account_weeks", ())
    if not children:
        return None
    weeks: dict = {}
    for child in children:
        cw = child.current_week
        state = child.state
        if state == "available" and not (cw.week_start_at <= now_utc < cw.week_end_at):
            state = "no_current_reading"
        entry: dict = {
            "state":         state,
            "account_label": child.account_label,
            "week_label":    None,
            "current_week":  None,
        }
        weeks[child.account_key] = entry
        if state == "no_current_reading":
            entry["week_index"] = [
                item for item in child.week_index if not item["is_current"]]
        if state != "available":
            continue
        entry["week_label"] = _week_label(cw, tz)
        entry["current_week"] = wire = _current_week_wire(
            cw, percent_milestones=child.percent_milestones,
            five_hour_milestones=list(child.five_hour_milestones),
            week_index=list(child.week_index), now_utc=now_utc,
            oauth_usage_cfg=oauth_usage_cfg, delivery_slots=delivery_slots)
        view = child.forecast_view
        entry["forecast_failed"] = child.forecast_failed
        entry["forecast"] = forecast = _forecast_wire(
            None if child.forecast_failed or view is None else view.output,
            view, cw, child.quota_rate_change)
        expires_at = cw.five_hour_expires_at
        if expires_at is not None and expires_at <= now_utc:
            if forecast is not None:
                forecast["explain"]["current"]["five_hour_percent"] = None
            wire["five_hour_pct"] = None
            wire["five_hour_resets_in_sec"] = None
        wire["account_key"] = cw.account_key
        wire["account_label"] = cw.account_label
    return weeks


# #1156 spec §5.7: whether this process runs the periodic publisher, which is
# what retries a failed panel read by itself. `cmd_dashboard` sets it once at
# startup, and only without `--no-sync`; every other caller (share builders,
# fixtures, tests) keeps the default, so it publishes nothing new.
_PANEL_RETRY_SCHEDULED: bool = False


def set_panel_retry_scheduled(value: bool) -> None:
    global _PANEL_RETRY_SCHEDULED
    _PANEL_RETRY_SCHEDULED = bool(value)


def _projects_retry_pending(snap: "DataSnapshot") -> bool:
    """True when the frame's failed Projects read will be retried without a
    data change. Keyed on the record's presence only: a keyless frame
    published during a held-build repair carries the memo's record with
    ``not_before = +inf``, and the retry still follows the repair."""
    rec = getattr(snap, "panel_retry", None)
    return (_PANEL_RETRY_SCHEDULED and rec is not None
            and "projects-envelope" in rec.legs)


#: The warnings of a provider whose whole build or ingest failed (#1179): with
#: no data beside one, everything the provider supplies is unread.
_PROVIDER_FAILURE_WARNINGS = frozenset({
    "source_build_failed", "source_ingest_failed"})


def _panel_read_failures(snap: "DataSnapshot") -> "dict | None":
    """The envelope's ``panel_read_failures`` (#1179 spec §5.1): the reads
    whose failure would otherwise look like an empty panel, or None. Names
    only: no exception text and no path. This is the key's one assembler."""
    legacy = sorted(getattr(snap, "panel_read_failures", ()))
    sources = getattr(
        getattr(snap, "source_bundle", None), "sources", None) or {}
    # A failed Codex read is rebuilt on the next eligible tick. A Claude one
    # is retried only by #1156's record or by the next rebuild admission.
    retrying = {
        "claude": _PANEL_RETRY_SCHEDULED and (
            getattr(snap, "panel_retry", None) is not None
            or sys.modules["_cctally_tui"]._tui_snapshot_rebuild_unadmitted(
                snap)),
        "codex": _PANEL_RETRY_SCHEDULED,
    }
    out: dict = {}
    for provider in ("claude", "codex"):
        entry: dict = {}
        if provider == "claude" and legacy:
            entry["legacy"] = legacy
        state = sources.get(provider)
        whole = state is not None and state.data is None and any(
            warning.code in _PROVIDER_FAILURE_WARNINGS
            for warning in state.warnings)
        # A whole-provider failure is stated by its warning, not repeated here.
        if state is not None and not whole:
            own, accounts = getattr(state, "panel_read_failures", ((), ()))
            if own:
                entry["source"] = list(own)
            if accounts:
                entry["accounts"] = {key: list(ids) for key, ids in accounts}
        if entry or whole:
            out[provider] = {"retrying": retrying[provider], **entry}
    return out or None


def snapshot_to_envelope(snap: "DataSnapshot", *,
                         now_utc: "dt.datetime",
                         monotonic_now: "float | None" = None,
                         oauth_usage_cfg: "dict | None" = None,
                         display_tz_pref_override: "str | None" = None,
                         runtime_bind: "str | None" = None,
                         transcripts_visible: bool = False,
                         lazy_sources: bool = False,
                         delivery_slots: bool = False) -> dict:
    """Serialize a DataSnapshot into the JSON envelope consumed by the
    browser (design spec §2.2).

    ``delivery_slots`` (#862 §1 F3.2, Q2b) builds the PUBLICATION's envelope,
    once per published snapshot, for ``encode_delivery_template``: every
    value a delivery decides is a typed slot instead (the clock-derived ages
    and countdowns, ``current_week.freshness``, and the transcript-gated
    Claude ``title`` and Codex ``label`` at every site, as optional members or
    visibility overlays), and the source trees stay in place as with
    ``lazy_sources``. ``now_utc``, ``monotonic_now``, ``oauth_usage_cfg`` and
    ``transcripts_visible`` do not reach a slot envelope.

    ``lazy_sources`` (#862 §1 Amendment F1, F1.1) builds the same envelope
    with every published source tree left in place as a ``FrozenTreeWire``
    and the transcript overlays recorded on those nodes: the per-request copy
    of the provider data, the unbounded part of the envelope, is never made.
    The result is for ``iter_dashboard_json_segments`` and
    ``dashboard_wire_bound`` only (the oversized delivery path and the
    publication bound); its encoded bytes equal the eager envelope's.

    ``transcripts_visible`` gates transcript-derived Claude session ``title``
    and Codex session ``label`` values: each key is emitted ONLY when the flag
    is True AND the row has a private title, so False (the default) fails closed
    for any caller that forgets to pass it — no leaked prompt content. The two
    browser-serving emit sites (``GET /api/data`` + the SSE loop) pass the
    per-request ``_transcripts_visible_to_request()`` — the SAME predicate
    that drives ``transcriptsEnabled`` and the per-row "open conversation"
    button; every other caller (share builders, fixtures, tests) keeps the
    default. ``cache_hit_pct`` (sessions) and ``cost_usd`` (trend) are plain
    numbers and are never gated.

    Pure function — no I/O on the snapshot data path. Reads
    ``config.json`` once for ``display.tz`` and once for the
    ``alerts_settings`` mirror (cheap atomic-rename reads); the
    actual ``alerts`` array comes from the precomputed
    ``snap.alerts`` already populated by the sync thread, so
    rendering never touches the DB.

    ``now_utc`` is used for wall-clock age computations (``reset_in_sec``,
    ``last_snapshot_age_sec``, etc.). ``monotonic_now`` is the caller's
    ``time.monotonic()`` snapshot, used only to compute ``sync_age_s``
    against ``snap.last_sync_at`` (a monotonic-clock reading on the real
    DataSnapshot). Pass ``None`` when no sync has happened yet.

    ``oauth_usage_cfg`` is the resolved oauth_usage block (from
    ``_get_oauth_usage_config(load_config())``) used for freshness-label
    thresholds. Callers MUST pass a pre-resolved cfg to keep this
    function pure (no per-tick FS reads on the dashboard hot path);
    when ``None``, falls back to ``_OAUTH_USAGE_DEFAULTS`` directly so
    pure-construction tests don't need to plumb config.

    Panels that have no data serialize as None so the JS client can
    render placeholders without special-casing.

    Field mapping (envelope key → DataSnapshot attribute):
      * ``current_week.*``  ← ``TuiCurrentWeek`` (dollars_per_percent,
        five_hour_resets_at, latest_snapshot_at, spent_usd, used_pct,
        five_hour_pct). ``week_label`` and ``reset_at_utc`` are
        synthesized from ``week_start_at`` / ``week_end_at``.
      * ``forecast.*``      ← ``ForecastOutput`` (inputs.confidence,
        inputs.dollars_per_percent, r_avg / r_recent, inputs.p_now /
        remaining_hours, budgets[]). ``week_avg_projection_pct`` and
        ``recent_24h_projection_pct`` are computed per-method from their
        source rates so labels stay correct on decelerating weeks
        (r_recent < r_avg); ``recent_24h`` is omitted when ``r_recent``
        is None or the two projections match. ``budget_100_per_day_usd``
        / ``budget_90_per_day_usd`` pick the matching
        ``BudgetRow.dollars_per_day``.
      * ``trend.weeks[]``   ← ``snap.trend`` (the 8-week panel dataset,
        ``TuiTrendRow``: week_label, used_pct, dollars_per_percent,
        delta_dpp, is_current, spark_height). Preserves the envelope key
        names (``label``, ``dollar_per_pct``, ``delta``) that the JS
        consumes. Do NOT swap this for ``snap.weekly_history`` — that
        field holds up to 12 rows for the modal (``trend.history[]``
        below) and would overflow the panel's hard-coded "(8 weeks)"
        header if used for ``weeks[]``.
      * ``trend.history[]`` ← ``snap.weekly_history`` (up to 12 rows,
        same TuiTrendRow shape as ``weeks[]``). v2-only: consumed by
        the Trend detail modal. Sibling to ``weeks[]``, not a
        replacement.
      * ``sessions.rows[]`` ← ``TuiSessionRow`` (session_id, started_at,
        duration_minutes, model_primary, project_label, cost_usd).
    """
    cw = snap.current_week
    fc = snap.forecast
    # Issue #57 — prefer ``snap.forecast_view`` (precomputed by the
    # sync thread via ``build_forecast_view``) over re-deriving the
    # projection / verdict / header-routing / budget fields inline.
    # Falls back to the legacy inline routing below when
    # ``forecast_view`` is missing — fixture modules that construct
    # ``DataSnapshot`` positionally without the post-Bundle-1 fields
    # leave it at ``None``, and their goldens predate the View so
    # keeping the legacy path under that fallback preserves byte
    # stability.
    fc_view = getattr(snap, "forecast_view", None)

    # F1 fix: server-resolve the display tz to a CONCRETE IANA name and
    # surface it on the envelope so the browser never has to guess "local".
    # Reused below for week_lbl / blocks / monthly label rendering so the
    # whole envelope speaks one zone consistently.
    # F3 fix: when the dashboard was started with `--tz <X>`, the override
    # supersedes the persisted config.display.tz for the lifetime of the
    # process. The override flows in as a canonical tz token; we layer it
    # onto the config dict via _apply_display_tz_override before resolving
    # so every reader downstream sees one zone.
    # #268 M4: read the config + update-state + doctor from the sync-thread
    # precompute (spec §6) so this stays a PURE renderer — no config.json read,
    # no `security` fork, no update-state file read per SSE client per tick.
    # When the fields are absent (fixtures / the initial empty snapshot /
    # positionally-constructed DataSnapshots) fall back to the inline reads so
    # behavior is byte-identical for those callers.
    _precomp = getattr(snap, "envelope_precompute", None)
    _raw_config = _precomp["config"] if _precomp is not None else sys.modules["cctally"].load_config()
    config = sys.modules["cctally"]._apply_display_tz_override(
        _raw_config, display_tz_pref_override
    )
    display_block = _compute_display_block(config, snap.generated_at)
    resolved_tz_obj = ZoneInfo(display_block["resolved_tz"])

    if delivery_slots:
        lazy_sources = True
        sync_age_s = (None if snap.last_sync_at is None
                      else _ClockSlot("sync_age", snap.last_sync_at))
    elif snap.last_sync_at is not None and monotonic_now is not None:
        sync_age_s = max(0, int(monotonic_now - snap.last_sync_at))
    else:
        sync_age_s = None

    # Header is a thin projection of the other panels — the JS can read
    # from current_week / forecast directly, but pre-composing it lets
    # tools like `curl` read a self-contained envelope.
    used_pct = getattr(cw, "used_pct", None) if cw is not None else None
    five_hr  = getattr(cw, "five_hour_pct", None) if cw is not None else None
    dollar_pp = getattr(cw, "dollars_per_percent", None) if cw is not None else None

    forecast = _forecast_wire(fc, fc_view, cw, getattr(snap, "quota_rate_change", None))
    verdict = forecast["verdict"] if forecast is not None else None
    fcast_pct = forecast["week_avg_projection_pct"] if forecast is not None else None
    recent_24h_pct = forecast["recent_24h_projection_pct"] if forecast is not None else None

    week_lbl: "str | None" = None if cw is None else _week_label(
        cw, resolved_tz_obj)
    week_start_at_utc: "dt.datetime | None" = getattr(
        cw, "week_start_at", None)

    # Header forecast_pct should match the projection that drove the
    # verdict pill next to it. The View (issue #57) carries the
    # already-routed ``header_projection_pct``; the fallback path
    # replays the legacy routing inline for fixture snapshots that
    # don't populate ``forecast_view``. The Forecast panel still
    # exposes both ``week_avg_projection_pct`` and
    # ``recent_24h_projection_pct`` unchanged.
    if fc_view is not None and fc is not None:
        header_fcast_pct = fc_view.header_projection_pct
    else:
        header_fcast_pct = fcast_pct
        if (
            verdict in ("cap", "capped")
            and recent_24h_pct is not None
            and fcast_pct is not None
            and recent_24h_pct > fcast_pct
        ):
            header_fcast_pct = recent_24h_pct

    # ---- weekly / monthly periods ---------------------------------
    def _weekly_row_to_dict(r: "WeeklyPeriodRow") -> dict:
        return {
            "label":                  r.label,
            "cost_usd":               r.cost_usd,
            "total_tokens":           r.total_tokens,
            "input_tokens":           r.input_tokens,
            "output_tokens":          r.output_tokens,
            "cache_creation_tokens":  r.cache_creation_tokens,
            "cache_read_tokens":      r.cache_read_tokens,
            "used_pct":               r.used_pct,
            "dollar_per_pct":         r.dollar_per_pct,
            "delta_cost_pct":         r.delta_cost_pct,
            "is_current":             r.is_current,
            "models":                 list(r.models),
            "week_start_at":          r.week_start_at,
            "week_end_at":            r.week_end_at,
        }

    def _monthly_row_to_dict(r: "MonthlyPeriodRow") -> dict:
        return {
            "label":                  r.label,
            "cost_usd":               r.cost_usd,
            "total_tokens":           r.total_tokens,
            "input_tokens":           r.input_tokens,
            "output_tokens":          r.output_tokens,
            "cache_creation_tokens":  r.cache_creation_tokens,
            "cache_read_tokens":      r.cache_read_tokens,
            "delta_cost_pct":         r.delta_cost_pct,
            "is_current":             r.is_current,
            "models":                 list(r.models),
        }

    def _blocks_row_to_dict(r: "BlocksPanelRow") -> dict:
        row = {
            "start_at":  r.start_at,
            "end_at":    r.end_at,
            "anchor":    r.anchor,
            "is_active": r.is_active,
            "cost_usd":  r.cost_usd,
            "models":    list(r.models),
            "label":     r.label,
        }
        # Additive only for retained rows: the client treats absence as
        # computed, preserving the pre-existing computed-row wire shape.
        if r.facts_source == "retained":
            row["facts_source"] = "retained"
            row["cost_basis"] = r.cost_basis
            row["last_observed_at"] = r.last_observed_at
        return row

    def _daily_row_to_dict(r: "DailyPanelRow") -> dict:
        # #556 S2 §6.3a: one owner for the daily row wire shape. The All-only
        # `periods.daily_aggregate.rows` sibling publishes the same shape, and
        # the client reads one shape whichever sibling produced it, so the
        # dict is built in `_cctally_dashboard` and this renderer delegates.
        return sys.modules["_cctally_dashboard"].daily_panel_row_to_wire(r)

    # Spec §2.7: empty state is `weekly.rows === []`, not `weekly === null`.
    # Always emit a `{rows: [...]}` envelope (possibly empty) so the panel
    # can distinguish "loading / not synced yet" (null parent) from
    # "synced + no data" (empty rows). For Weekly/Monthly, sync always
    # builds the rows list (even if empty), so we always emit the object.
    weekly_env = {
        "rows": [_weekly_row_to_dict(r)
                 for r in _checked(snap.weekly_periods)],
        # View-model unification (Bundle 1; spec §6.6): pre-computed
        # totals. Sourced from sum-over-visible-rows in the sync thread
        # (``_tui_build_snapshot``) so the footer total is structurally
        # equal to the React panel's ``rows.reduce(...)``. The earlier
        # ``build_weekly_view``-sourced totals undercounted the
        # pre-credit row on a credited week, back when the dashboard
        # synthesized that row after the view was built.
        # ``test_weekly_envelope_total_matches_sum_of_visible_rows`` pins
        # the resulting invariant: the envelope's total equals the sum of
        # the rows it publishes.
        "total_cost_usd": snap.weekly_total_cost_usd,
        "total_tokens":   snap.weekly_total_tokens,
    }
    monthly_env = {
        "rows": [_monthly_row_to_dict(r)
                 for r in _checked(snap.monthly_periods)],
        # View-model unification (Bundle 1; spec §6.6): pre-computed
        # totals via sum-over-visible-rows so the React MonthlyPanel's
        # smoking-gun ``rows.reduce(...)`` collapses to a single envelope
        # read with the structural-equality invariant preserved.
        "total_cost_usd": snap.monthly_total_cost_usd,
        "total_tokens":   snap.monthly_total_tokens,
    }

    blocks_env = {
        "rows": [_blocks_row_to_dict(r)
                 for r in _checked(snap.blocks_panel)],
        # View-model unification follow-up (issue #56): additive scalars
        # so the React BlocksPanel can stop running `rows.reduce(...)`
        # in JS. Cost is summed-over-visible-rows in
        # `_dashboard_build_blocks_view` (same structural invariant as
        # daily/weekly/monthly footers); ``total_tokens`` is sourced
        # from the same view since ``BlocksPanelRow`` doesn't carry
        # token columns and we don't want to widen that shape.
        "total_cost_usd": snap.blocks_total_cost_usd,
        "total_tokens":   snap.blocks_total_tokens,
    }

    # Re-run helper to derive thresholds; mutates rows[*].intensity_bucket
    # (no-op for builder-constructed rows since values match cost_usd).
    # Single-source-of-truth with bucket assignment — do NOT re-derive
    # thresholds with an independent formula.
    daily_rows = list(snap.daily_panel)
    daily_thresholds = _compute_intensity_buckets(daily_rows)
    daily_peak = None
    if daily_rows:
        nonzero_rows = [r for r in daily_rows if r.cost_usd > 0]
        if nonzero_rows:
            peak_row = max(nonzero_rows, key=lambda r: r.cost_usd)
            daily_peak = {"date": peak_row.date, "cost_usd": peak_row.cost_usd}
    daily_env = {
        "rows":                [_daily_row_to_dict(r)
                                for r in _checked(daily_rows)],
        "quantile_thresholds": daily_thresholds,
        "peak":                daily_peak,
        # View-model unification (Bundle 1; spec §6.6): pre-computed
        # totals via sum-over-visible-rows in the sync thread. Gap days
        # carry ``cost_usd=0.0`` and ``total_tokens=0`` so summing the
        # materialized panel rows preserves the gap-free semantics. The
        # React panel's `rows.reduce(...)` collapses to a single
        # envelope read with the structural-equality invariant
        # preserved.
        "total_cost_usd":      snap.daily_total_cost_usd,
        "total_tokens":        snap.daily_total_tokens,
    }

    # ---- threshold-actions T5: alerts envelope + settings mirror ----
    # `alerts` is precomputed at sync-thread snapshot-build time (see
    # `_tui_build_snapshot`'s `_build_alerts_envelope_array(conn)` call)
    # so this remains a pure render path (no DB I/O on dashboard hot
    # path). It holds the newest 100 of Claude and of Codex each (#878);
    # the client shows 10 in the panel and 100 in the modal.
    #
    # `alerts_settings` mirrors the validated alerts config block into
    # the envelope so the dashboard's SettingsOverlay can seed its
    # fieldset without a separate GET /api/settings round-trip
    # (parallels how `display.tz` lives at envelope["display"]["tz"]).
    # Defensive: a corrupt alerts block in `config.json` must not 500
    # the entire snapshot — fall back to safe defaults and rely on
    # `_warn_alerts_bad_config_once` for the user-visible signal.
    alerts_array = list(getattr(snap, "alerts", []) or [])
    # #661 S2 §6.1. Precomputed at sync time beside `alerts`, so
    # `snapshot_to_envelope` stays a pure renderer with no DB I/O on the
    # dashboard hot path.
    meter_rate_changes_array = list(
        getattr(snap, "meter_rate_changes", []) or [])
    # #268 M4: reuse the precompute's config (or the fallback load_config()
    # resolved above) — the envelope used to call load_config() a SECOND time
    # here. Within one tick both reads returned the same file, so this is
    # byte-identical.
    _cfg_for_alerts = _raw_config
    try:
        _alerts_cfg = _get_alerts_config(_cfg_for_alerts)
    except _AlertsConfigError as exc:
        sys.modules["cctally"]._warn_alerts_bad_config_once(exc)
        _alerts_cfg = {
            "enabled": False,
            "weekly_thresholds": [],
            "five_hour_thresholds": [],
            "projected_enabled": False,
            # Mirror the dispatch keys so the new alerts_settings lines
            # (`notifier` / `command_configured`) don't KeyError on a
            # corrupt config. Safe defaults: no notifier override, no
            # configured command.
            "notifier": "auto",
            "command_template": None,
        }
    # Budget is its OWN config block (issue #19) — source budget fields
    # from ``_get_budget_config`` (the validated ``budget`` block), NOT
    # the ``alerts`` block. Defensive: a corrupt budget block must not
    # 500 the whole snapshot — fall back to "no budget / disabled".
    try:
        _budget_cfg = _get_budget_config(_cfg_for_alerts)
    except _BudgetConfigError:
        _budget_cfg = {"weekly_usd": None, "alerts_enabled": True,
                       "alert_thresholds": [], "projected_enabled": False,
                       "projects": {}, "project_alerts_enabled": False}
    try:
        _ag_budget = _get_antigravity_budget_config(_cfg_for_alerts)
    except _BudgetConfigError:
        _ag_budget = None
    alerts_settings = {
        "enabled":              _alerts_cfg["enabled"],
        "weekly_thresholds":    list(_alerts_cfg["weekly_thresholds"]),
        "five_hour_thresholds": list(_alerts_cfg["five_hour_thresholds"]),
        "budget_thresholds":    list(_budget_cfg["alert_thresholds"]),
        "budget_enabled":       _budget_alerts_active(_budget_cfg),
        # Claude weekly budget AMOUNT mirror (#513 S2 §5.1). `budget_enabled`
        # above collapses "no budget set" and "budget set, alerts off" into one
        # false, so Settings could not state which of the two a user is in, nor
        # name the remedy. The amount itself distinguishes them. It is read
        # from the same validated `_budget_cfg` the neighbouring keys use, and
        # the `_BudgetConfigError` fallback dict already carries
        # `"weekly_usd": None`, so the null path needs no separate default.
        # Reading it back through an empty `POST {"budget": {}}` is NOT an
        # option: that request reaches `save_config` and triggers the
        # synchronous rebuild, so this mirror is the only read path.
        "weekly_usd":           _budget_cfg.get("weekly_usd"),
        # Projected-pace opt-in mirrors (#121). Two flags, one per parent
        # axis — the frontend SettingsOverlay seeds two toggles. Sourced
        # from the validated getters' ``projected_enabled`` (default False).
        "projected_weekly_enabled": bool(_alerts_cfg.get("projected_enabled")),
        "projected_budget_enabled": bool(_budget_cfg.get("projected_enabled")),
        # Per-project budget alerts opt-in mirror (issue #19 / #121). Gates the
        # ``project_budget`` axis dispatch only (the display section always
        # renders configured projects). Sourced from the validated budget
        # getter's ``project_alerts_enabled`` (default False) — the frontend
        # SettingsOverlay seeds a single on/off toggle from it.
        "project_alerts_enabled": bool(_budget_cfg.get("project_alerts_enabled")),
        # Codex budget toggle mirrors (#134). The frontend SettingsOverlay
        # seeds two toggles (alerts + projected) + a disabled-with-hint empty
        # state from these three flags. ``_budget_cfg["codex"]`` is ``None`` by
        # default (no Codex budget) → all three default false/absent safely;
        # the ``_BudgetConfigError`` fallback dict above lacks a ``codex`` key,
        # so ``.get("codex")`` → ``None`` is likewise safe.
        "codex_budget_configured":     _budget_cfg.get("codex") is not None,
        "codex_budget_alerts_enabled": bool((_budget_cfg.get("codex") or {}).get("alerts_enabled")),
        "codex_projected_enabled":     bool((_budget_cfg.get("codex") or {}).get("projected_enabled")),
        # #1146 §6.10: the one Antigravity toggle. Its block has a validator
        # of its own, so a malformed one reads as not configured and leaves
        # the mirrors above alone.
        "antigravity_budget_configured": _ag_budget is not None,
        "antigravity_budget_alerts_enabled": bool((_ag_budget or {}).get("alerts_enabled")),
        # Alert-dispatch notifier mirror (Phase B). `notifier` is the
        # validated backend selector ("auto"/"command"/etc.). The raw
        # `command_template` is NEVER mirrored — it routinely holds secrets
        # (webhook URLs, bearer tokens) and the SSE snapshot is broadcast to
        # every connected client. We expose only a boolean: is a custom
        # command configured? (the CLI/config remains the sole writer of the
        # template itself).
        "notifier":           _alerts_cfg.get("notifier", "auto"),
        "command_configured": _alerts_cfg.get("command_template") is not None,
        # #661 S2 §6.2: the metering-rate-change family's PUSH toggle. The
        # events themselves are recorded whatever this says, so the client
        # renders the history with no configuration; this mirror only tells
        # Settings whether the OS popup is armed.
        "rate_change_enabled": bool(_alerts_cfg.get("rate_change_enabled")),
    }
    # Dashboard render-prefs mirror (cache-failure-markers opt-out, spec §5).
    # Reuses the single `_cfg_for_alerts = load_config()` read above (no extra
    # FS hit on the hot path). Default true — absence is treated as ON (opt-out,
    # not opt-in); a hand-edited non-bool surfaces the default. The on/off toggle
    # is honored entirely at client render time; the kernel + API always emit the
    # marker data.
    _dash_cfg = _cfg_for_alerts.get("dashboard") if isinstance(
        _cfg_for_alerts.get("dashboard"), dict) else {}
    _cfm = _dash_cfg.get("cache_failure_markers", True)
    _lt = _dash_cfg.get("live_tail", True)
    _lan_auth = _dash_cfg.get("lan_auth", True)
    dashboard_prefs = {
        "cache_failure_markers": _cfm if isinstance(_cfm, bool) else True,
        "live_tail": _lt if isinstance(_lt, bool) else True,
        "lan_auth": _lan_auth if isinstance(_lan_auth, bool) else True,
    }

    # Mirror update-state.json + update-suppress.json into the envelope
    # so the dashboard's amber "Update available" badge repaints from
    # the SSE channel rather than requiring a /api/update/status fetch
    # per check. Without this mirror, a long-open dashboard tab never
    # learns that the dashboard's `_DashboardUpdateCheckThread` wrote
    # a fresher latest_version (24h-TTL by default) — the badge stayed
    # hidden until manual reload. Same precedent as `alerts_settings`:
    # cheap atomic-rename reads on the snapshot hot path. Failures
    # produce a `null` block so a missing/corrupt state file doesn't
    # 500 the entire envelope; the client falls back to the defensive
    # null-state shape `coerceUpdateState` already understands.
    #
    # #268 M4: read from the sync-thread precompute (spec §6) when present so
    # this stays pure — no update-state file reads per SSE client. The inline
    # try/except is the fallback for fixtures / the initial snapshot, and keeps
    # the SAME error sentinels so the derived block is byte-identical.
    if _precomp is not None:
        _update_state_envelope = _precomp["update_state"]
        _update_suppress_envelope = _precomp["update_suppress"]
        _pricing_notice = _precomp.get("pricing_notice")
    else:
        _pricing_notice = (
            sys.modules["cctally"]._cctally_pricing_pack.pending_notice())
        try:
            _update_state_envelope = sys.modules["cctally"]._load_update_state()
        except sys.modules["cctally"].UpdateError:
            # _load_update_state() raises on truly malformed JSON. Surface
            # an _error sentinel so the client renders "no update info" the
            # same way it does for unreachable /api/update/status.
            _update_state_envelope = {"_error": "update-state.json invalid"}
        except Exception:
            _update_state_envelope = {"_error": "update-state.json read failed"}
        try:
            _update_suppress_envelope = sys.modules["cctally"]._load_update_suppress()
        except Exception:
            _update_suppress_envelope = {
                "skipped_versions": [], "remind_after": None,
            }
    update_envelope = {
        "state":    _update_state_envelope,
        "suppress": _update_suppress_envelope,
        # Beta-channel (spec 2026-07-21 §3): the configured release channel,
        # derived DIRECTLY from config (never from cached state — a cached
        # producer field can't seed the settings toggle after a failed fetch
        # or on brew). The resolved-target fields (latest_version /
        # resolved_dist_tag / latest_version_channel) ride inside `state`.
        "configured_channel": sys.modules["cctally"].resolve_update_channel(config),
    }

    # Doctor aggregate block (spec §5.5). Only the small severity tree
    # rides on every SSE tick (~120 bytes); the full per-check payload
    # is fetched lazily via `GET /api/doctor`. `runtime_bind` is the
    # actual host the dashboard process is bound to (Codex H4) so
    # `safety.dashboard_bind` reflects the running state, not just
    # `config.json`. Defensive: never crash the snapshot pipeline on
    # a doctor failure — surface a synthetic FAIL block with `_error`.
    #
    # #268 M4: read the precomputed doctor block from the snapshot (spec §6)
    # so this render path never forks the `security` keychain subprocess. The
    # sync thread computes it ONCE per rebuild via `doctor_payload_memo`
    # (`_tui_precompute_doctor_payload`). The inline try/except below is the
    # fallback for fixtures / the initial snapshot / positionally-constructed
    # DataSnapshots (`doctor_payload=None`) and produces the SAME block, so
    # moving the computation is byte-identical. The lazy `GET /api/doctor`
    # endpoint keeps computing LIVE (an explicit user refresh must be fresh).
    _doctor_payload = getattr(snap, "doctor_payload", None)
    if _doctor_payload is not None:
        doctor_envelope: "dict" = _doctor_payload
    elif not sys.modules["_cctally_core"].has_capability("STARTUP"):
        # #787 / #861 AD28 backstop: the Doctor gather is owner work, so a
        # request route (or any reader outside an owner) never runs it. It
        # renders the deferred placeholder and hands the recomputation to
        # the owner (the `--no-sync` obligation thread, or the next build).
        # Reachable only through a defect: the owner always publishes a block.
        doctor_envelope = sys.modules["cctally"]._cctally_tui \
            ._deferred_doctor_placeholder(now_utc)
        _core = sys.modules["_cctally_core"]
        _core.notify_owner(_core.DOCTOR_OWNER_STORE, _core.Readiness(
            _core.DOCTOR_OWNER_STORE, True, None,
            frozenset({_core.DOCTOR_OWNER_OBLIGATION})))
    else:
        try:
            _ld = sys.modules["cctally"]._load_sibling("_lib_doctor")
            _doc_state = sys.modules["cctally"].doctor_gather_state(now_utc=now_utc, runtime_bind=runtime_bind)
            _doc_report = _ld.run_checks(_doc_state)
            doctor_envelope = _ld.envelope_block(_doc_report)
        except Exception as exc:  # noqa: BLE001 — never crash SSE on doctor failure
            doctor_envelope = {
                "severity":     "fail",
                "counts":       {"ok": 0, "warn": 0, "fail": 1},
                "generated_at": _iso_z(now_utc),
                "fingerprint":  "sha1:" + ("0" * 40),
                "rebuild_worker": None,
                "_error":       f"{type(exc).__name__}: {exc}",
            }

    # B1 (#207): the "vs last week" header delta reuses the is_current trend
    # row's delta_dpp ($/1% vs the previous trend row — normally the prior
    # subscription week). Select by the is_current FLAG, not snap.trend[-1]:
    # snap.trend is oldest-first by week_start_date and reset/credit handling
    # can synthesize an intervening row, so position -1 is not guaranteed to
    # be the current week (Codex P1). reversed() picks the latest if ever
    # multiple are flagged. Null-safe: None when no row is current, or when
    # the current row's delta_dpp is itself None — both hide the stat.
    _current_trend = next(
        (r for r in reversed(snap.trend) if r.is_current), None
    ) if snap.trend else None

    # #661 S2 §10.1. BOTH header operands are decided here, together, from
    # the header's own current rate. `_current_trend` is retained above
    # because other blocks read it, but its `delta_dpp` is no longer what
    # the header publishes: that field is computed against whichever row
    # happened to precede the current one in the trend series, which is a
    # different question from "the nearest comparable prior operand".
    dollar_pp, header_delta = _header_rate_and_delta(
        dollar_pp, week_start_at_utc, snap.trend)

    # #1215: keep retry and freshness bookkeeping on the snapshot. Only
    # the wire substitutes verified progress for expected 050 refusals.
    upgrade = getattr(snap, "cache_upgrade", None)
    sync_error = None if upgrade is not None else snap.last_sync_error
    envelope = {
        "envelope_version": 2,
        # #278 Theme A: single additive first-paint hydration latch. True only
        # on the cheap seed + A2's partial republishes (data still being
        # assembled); False on every complete/stable snapshot. ``getattr``
        # default keeps positionally-constructed fixture snapshots serializing.
        "hydrating":        bool(getattr(snap, "hydrating", False)),
        # #583 S2: queue / activity state, owned by `_SnapshotRef`. Published
        # unconditionally so a client can always read it; an absent or empty
        # dict renders as the idle object. Monotonic identifiers rather than a
        # boolean, because `SSEHub.publish` is latest-wins and the frame that
        # would prove a particular request finished may never be delivered.
        "sync_activity":    _sync_activity_envelope(
            getattr(snap, "sync_activity", None)
        ),
        "generated_at":     _iso_z(snap.generated_at),
        # #300: the all-inputs data-version string at build time (changes iff any
        # DB leg the detail endpoints read changed; flat on an idle tick). The
        # browser's lazy detail fetchers revalidate on THIS (an actual
        # data-change signal) instead of the 5s ``generated_at`` heartbeat, so a
        # finished/static session/project/conversation is not re-GET every tick.
        # ``getattr`` default keeps positionally-constructed fixture snapshots
        # serializing; "" is the client's "no signal" sentinel (falls back to
        # ``generated_at``). #1118 D7: the WIRE value carries the pricing
        # revision too (``_wire_data_version``); the internal one does not.
        "data_version":     _wire_data_version(
            str(getattr(snap, "data_version", "") or "")),
        # last_sync_at in DataSnapshot is a monotonic float, not a wall
        # clock — the envelope's wall-clock moment is unknowable from
        # here, so expose it as None and rely on sync_age_s for the UI.
        "last_sync_at":    None,
        "sync_age_s":      sync_age_s,
        **({"cache_upgrade": {"saved": upgrade[0], "total": upgrade[1]}}
           if upgrade is not None else {}),
        "last_sync_error": sync_error,
        # Privacy-safe classification for user-facing dashboard copy. Keep the
        # raw legacy field for API compatibility and diagnostics, but never
        # place it in visible text/title/aria surfaces.
        "sync_failure":    _sync_failure_envelope(
            sync_error,
            getattr(snap, "sync_failures", ()),
            getattr(snap, "alert_diagnostics", ()),
        ),

        # F1 (server-resolves "local" → IANA): the browser never has to
        # guess. {tz, resolved_tz, offset_label, offset_seconds} computed
        # at the snapshot's `generated_at`. Always present, even when
        # cw / fc are None.
        "display":         display_block,

        "header": {
            "week_label":         week_lbl,
            "used_pct":           used_pct,
            "five_hour_pct":      five_hr,
            "dollar_per_pct":     dollar_pp,
            "forecast_pct":       header_fcast_pct,
            "forecast_verdict":   verdict,
            "vs_last_week_delta": header_delta,
        },

        "current_week":
            None if cw is None else _current_week_wire(
                cw,
                percent_milestones=snap.percent_milestones or [],
                five_hour_milestones=(
                    getattr(snap, "five_hour_milestones", []) or []),
                week_index=getattr(snap, "week_index", []) or [],
                now_utc=now_utc, oauth_usage_cfg=oauth_usage_cfg,
                delivery_slots=delivery_slots),

        "forecast": forecast,

        "trend":
            # #1179: the history is a read of its own, so it is still published
            # beside a compact series that failed (never beside an empty one).
            None if not (snap.trend or (
                snap.weekly_history
                and "trend" in getattr(snap, "panel_read_failures", ())))
            else {
                "weeks": [
                    {
                        "label":          w.week_label,
                        "used_pct":       w.used_pct,
                        "dollar_per_pct": w.dollars_per_percent,
                        "delta":          w.delta_dpp,
                        "is_current":     bool(w.is_current),
                        # #750 S4 §3.1: the segment instant. `label` is
                        # year-free and a credited week's cycles can render
                        # the same one, so it cannot be a React key.
                        "week_start_at":  _trend_week_start_at(w),
                        # #264 S3: additive weekly cost (already on the row via
                        # build_trend_view); rendered by the Trend modal's Cost
                        # column. ``getattr`` (like ``project_key`` /
                        # ``trend_history_median_dpp``) tolerates minimal trend
                        # shapes — SimpleNamespace test rows / older fixtures —
                        # that predate this nullable field. ``None`` when the
                        # week has no cost snapshot.
                        "cost_usd":       round(_wc, 4) if (_wc := getattr(w, "weekly_cost_usd", None)) is not None else None,
                    }
                    for w in _checked(snap.trend)
                ],
                "spark_heights": [w.spark_height for w in snap.trend],
                "history": [
                    {
                        "label":          w.week_label,
                        "used_pct":       w.used_pct,
                        "dollar_per_pct": w.dollars_per_percent,
                        "delta":          w.delta_dpp,
                        "is_current":     bool(w.is_current),
                        # #750 S4 §3.1: the segment instant (see weeks[]).
                        "week_start_at":  _trend_week_start_at(w),
                        # #264 S3: additive weekly cost (see weeks[] above; same
                        # getattr tolerance for minimal/older trend shapes).
                        "cost_usd":       round(_wc, 4) if (_wc := getattr(w, "weekly_cost_usd", None)) is not None else None,
                    }
                    for w in _checked(snap.weekly_history or [])
                ],
                # View-model unification (Bundle 1; spec §6.6): the
                # pre-computed 3-sample $/% mean. TrendPanel reads this
                # instead of re-deriving the panel-average.
                "avg_dollars_per_pct": snap.trend_avg_dollars_per_pct,
                # Issue #59 follow-up: pre-computed 4-week-median of
                # non-current ``dollars_per_percent`` over the 12-row
                # history. TrendModal.tsx's ``median4NonCurrent`` helper
                # used to compute this client-side; pre-computing on
                # ``build_trend_view`` keeps the rule
                # (``sort(last 4 non-current dpps)``, midpoint
                # ``(s[1]+s[2])/2``) in one place. ``None`` when fewer
                # than 4 valid non-current samples — modal's client-side
                # fallback handles the ``null`` case.
                "history_median_dpp":
                    getattr(snap, "trend_history_median_dpp", None),
            },

        "weekly":  weekly_env,
        "monthly": monthly_env,
        "blocks":  blocks_env,
        "daily":   daily_env,

        "sessions": {
            "total":    len(snap.sessions),
            "sort_key": "started_desc",
            "rows": [
                {
                    "session_id":   s.session_id,
                    "started_utc":  _iso_z(s.started_at),
                    "duration_min": int(round(s.duration_minutes)) if s.duration_minutes else 0,
                    "model":        s.model_primary,
                    "project":      s.project_label,
                    # Projects-panel cross-nav identity (spec §4.1).
                    # Disambiguated display_key matching the projects
                    # envelope's `current_week.rows[].key`; ``None`` when
                    # the projects envelope sub-build failed, the row's
                    # project_path is missing, or the lookup didn't
                    # resolve (the React cell falls back to plain text).
                    "project_key":  getattr(s, "project_key", None),
                    "cost_usd":     round(s.cost_usd, 4) if s.cost_usd is not None else None,
                    # #264 S3: cache-hit % is a plain metric — always serialized
                    # (never gated). ``None`` when the row has no denominator.
                    "cache_hit_pct": round(s.cache_hit_pct, 1) if s.cache_hit_pct is not None else None,
                    # The session title is transcript-derived content: emit the
                    # `title` KEY only when the per-request transcript gate is
                    # open AND a title exists. Omitted (not null) otherwise, so
                    # a gated-off or untitled session renders the client's
                    # em-dash fallback and committed goldens (empty conversation
                    # fixtures -> no title) never carry a `title` key. Default
                    # transcripts_visible=False therefore fails fully closed.
                    # #862 §1 F3.2: a publication envelope carries it as an
                    # optional member every delivery decides.
                    **({"title": OptionalMember(getattr(s, "title"))}
                       if (delivery_slots
                           and getattr(s, "title", None) is not None)
                       else {"title": getattr(s, "title", None)}
                       if (transcripts_visible
                           and getattr(s, "title", None) is not None)
                       else {}),
                }
                for s in _checked(snap.sessions)
            ],
        },

        # Projects panel + modal envelope block (spec §5.2).
        # Populated on the sync thread; the serializer reads it back
        # unchanged so it stays a pure renderer (no DB I/O). ``None``
        # on first tick before sync completes; the client renders the
        # panel-empty state in that case.
        "projects":         getattr(snap, "projects_envelope", None),

        # Cache-report panel + modal envelope block (spec
        # 2026-05-21-cache-report-panel-design.md §4.2). Snake_case
        # keys throughout — the envelope is intentionally snake_case
        # end-to-end (envelope.ts:189). ``None`` on first tick before
        # sync completes; the client renders the panel-empty state in
        # that case. envelope_version stays at 2 (additive optional
        # field, matches the update? / doctor? precedent).
        "cache_report":     _cache_report_snapshot_to_dict(
            getattr(snap, "cache_report", None)
        ),

        # threshold-actions T5: see prelude above for rationale.
        "alerts":           alerts_array,
        "alerts_settings":  alerts_settings,

        # #661 S2 §6.1: the non-threshold event family, in its OWN array
        # rather than inside `alerts`. `AlertEntry` requires a numeric
        # threshold and a rate transition has none, so mixing the two would
        # either weaken that contract or ship a row every consumer skips.
        # Additive optional — `envelope_version` stays at 2, and an older
        # client simply does not read it.
        "meter_rate_changes": meter_rate_changes_array,

        # Dashboard render-prefs mirror (cache-failure-markers opt-out, spec
        # §5). Additive optional, like alerts_settings — envelope_version
        # stays at 2. The client derives `markersEnabled` from this, defaulting
        # to true when the field is undefined (older server / first tick).
        "dashboard_prefs":  dashboard_prefs,

        # update-subcommand SSE mirror (see comment above the
        # `_load_update_state()` block). Shape matches GET
        # /api/update/status's payload (`{state, suppress}`) so the
        # dashboard client's existing coerceUpdateState/Suppress logic
        # consumes both surfaces uniformly.
        "update":           update_envelope,
        # #1185: absent unless new model prices are in use and the user has
        # not dismissed the notice.
        **({"pricing": {"notice": _pricing_notice}} if _pricing_notice else {}),

        # Doctor aggregate-only block (spec §5.5). Full per-check
        # report fetched lazily via GET /api/doctor.
        "doctor":           doctor_envelope,

        # Preview channel (CCTALLY_CHANNEL=preview): additive-optional
        # `channel` key. Omitted when the marker is unset so prod payloads
        # (and the dashboard goldens) stay byte-identical; feeds the header
        # PREVIEW badge when set.
        **sys.modules["_cctally_dashboard"]._channel_env_fragment(),
    }
    # #836 (spec 5.1): the displayed account, decorated builds ONLY. Below the
    # R8 threshold both keys are omitted (never null), so an undecorated
    # `current_week` keeps its bytes. Appended after the literal so the key
    # order of every existing field is unchanged. This identity — never
    # `five_hour_block.account_key`, absent with no live block — is what the
    # client labels and scopes its history navigation by.
    if (cw is not None and getattr(cw, "account_decorated", False)
            and isinstance(envelope.get("current_week"), dict)):
        envelope["current_week"]["account_key"] = cw.account_key
        envelope["current_week"]["account_label"] = cw.account_label
    # #1156 spec §5.7: top-level and present only when true, so a frame with
    # no outstanding Projects retry, and every `--no-sync` frame, keeps its
    # bytes. The Projects panel shows its loading state on it instead of
    # advising a restart.
    if _projects_retry_pending(snap):
        envelope["projects_retry_pending"] = True
    read_failures = _panel_read_failures(snap)
    if read_failures is not None:
        envelope["panel_read_failures"] = read_failures
    envelope.update(_source_bundle_to_envelope(
        getattr(snap, "source_bundle", None), lazy=lazy_sources))
    # #960: the last key, and only on a decorated store, so every other
    # envelope keeps its bytes.
    account_weeks = _claude_current_weeks_wire(
        snap, tz=resolved_tz_obj, now_utc=now_utc,
        oauth_usage_cfg=oauth_usage_cfg, delivery_slots=delivery_slots)
    if account_weeks is not None:
        envelope["claude_current_weeks"] = account_weeks
    if delivery_slots:
        _overlay_claude_source_session_titles(envelope, snap, True,
                                              wrap=VisibleOverlay)
        _overlay_codex_source_session_labels(envelope, snap, True,
                                             wrap=VisibleOverlay)
        return envelope
    _overlay_claude_source_session_titles(envelope, snap, transcripts_visible)
    _overlay_codex_source_session_labels(envelope, snap, transcripts_visible)
    return envelope


def _claude_source_session_rows(envelope: dict) -> list:
    """The SOURCE-scoped Claude session row lists the overlay must cover.

    Since source schema 10 (#583 S3 §4) there is exactly ONE such list, on the
    physical ``sources.claude`` entry. The null
    ``sources.all.data.providers.claude`` compatibility stub is not a second
    row owner and must not receive request-local transcript data.
    """
    sources = envelope.get("sources")
    if not isinstance(sources, Mapping):
        return []
    data = (sources.get("claude") or {}).get("data")
    if not isinstance(data, Mapping):
        return []
    sessions = data.get("sessions")
    if not isinstance(sessions, Mapping):
        return []
    rows = sessions.get("rows")
    return [rows] if isinstance(rows, list) else []


def _overlay_claude_source_session_titles(
    envelope: dict, snap, transcripts_visible: bool, *, wrap=None,
) -> None:
    """Inject the gated session title into the source-scoped Claude rows (#363).

    The Sessions card reads a DIFFERENT payload per tab: the legacy
    ``sessions.rows`` block on the Claude tab, but the source-scoped rows on the
    All tab. Those source rows are projected into the published source bundle on
    the sync thread — one frozen bundle shared by every SSE client — so the
    bundle deliberately carries NO transcript content: a build-time gate
    decision cannot be right for every later connection, and the projection is
    fed a fail-closed envelope precisely so nothing leaks into it.

    The title therefore rides the SAME per-request gate as the legacy block, by
    injection here rather than publication upstream: gate closed → the key stays
    absent, exactly as before. Injection (rather than publish-then-strip) is what
    makes it fail closed — a missed site omits a title, it never leaks one.

    Safe to mutate: ``_source_wire_value`` rebuilds plain dicts/lists per call,
    so these rows are this request's own copies.
    """
    if not transcripts_visible:
        return
    titles = {}
    for index, session in enumerate(getattr(snap, "sessions", ()) or ()):
        if index and not index & 63:
            # #862 R3-E R6: 20,000 titles keyed 47 ms between checks.
            delivery_checkpoint()
        session_id = getattr(session, "session_id", None)
        title = getattr(session, "title", None)
        if isinstance(session_id, str) and session_id and title is not None:
            titles[_dashboard_resource_key("session", "claude", session_id)] = title
    if not titles:
        return
    node = _frozen_source_data(envelope, "claude")
    if node is not None:
        _overlay_frozen_rows(
            node, _frozen_session_rows(node.value, ()), "title",
            lambda key: titles.get(key), wrap=wrap)
        return
    for rows in _claude_source_session_rows(envelope):
        for row in rows:
            if not isinstance(row, dict):
                continue
            title = titles.get(row.get("key"))
            if title is not None:
                row["title"] = title


def _frozen_source_data(envelope: dict, source: str):
    """The ``FrozenTreeWire`` holding ``sources[source].data`` in a
    ``lazy_sources`` envelope, else None."""
    sources = envelope.get("sources")
    if not isinstance(sources, Mapping):
        return None
    data = (sources.get(source) or {}).get("data")
    return data if isinstance(data, FrozenTreeWire) else None


def _frozen_session_rows(data, path: tuple) -> list:
    """``(rows_path, rows)`` for ``data.sessions.rows`` in a frozen tree,
    under the same shape tests the eager overlays apply to the copy: each
    level a mapping and the rows a sequence (a tuple or list, which the copy
    makes a list)."""
    if not isinstance(data, Mapping):
        return []
    sessions = data.get("sessions")
    if not isinstance(sessions, Mapping):
        return []
    rows = sessions.get("rows")
    if not isinstance(rows, (tuple, list)):
        return []
    return [(path + ("sessions", "rows"), rows)]


def _overlay_frozen_rows(node, targets, key: str, value_for, *,
                         wrap=None) -> None:
    """Record ``row[key] = value_for(row's wire key)`` on ``node`` for every
    mapping row of ``targets``, as the eager overlays assign it onto each
    row's copy (a None value assigns nothing). ``wrap`` (a publication
    envelope's ``VisibleOverlay``, #862 §1 F3.2) makes each assignment one
    every delivery decides."""
    for rows_path, rows in targets:
        for index, row in enumerate(rows):
            if index and not index & 63:
                delivery_checkpoint()
            if not isinstance(row, Mapping):
                continue
            value = value_for(_source_wire_value(row.get("key")))
            if value is not None:
                node.overlays[rows_path + (index,)] = (
                    key, value if wrap is None else wrap(value))


def _codex_source_session_rows(envelope: dict) -> list:
    """Return every request-local Codex session row list.

    Besides the merged parent used by ``All accounts``, decorated Codex data
    carries one ``account_scopes[*].sessions`` child per account. The client
    swaps that child into view when an account chip is focused, so the private
    label overlay must cover it under the same per-request transcript gate.

    Since source schema 10 (#583 S3 §4) those lists all live on the physical
    ``sources.codex`` entry. The null ``sources.all.data.providers.codex``
    compatibility stub is not a second row owner and must not receive
    request-local transcript data.
    """
    sources = envelope.get("sources")
    if not isinstance(sources, Mapping):
        return []
    out = []

    def append_rows(data) -> None:
        if not isinstance(data, Mapping):
            return
        sessions = data.get("sessions")
        if isinstance(sessions, Mapping):
            rows = sessions.get("rows")
            if isinstance(rows, list):
                out.append(rows)
        account_scopes = data.get("account_scopes")
        if not isinstance(account_scopes, Mapping):
            return
        for child in account_scopes.values():
            if not isinstance(child, Mapping):
                continue
            sessions = child.get("sessions")
            if not isinstance(sessions, Mapping):
                continue
            rows = sessions.get("rows")
            if isinstance(rows, list):
                out.append(rows)

    append_rows((sources.get("codex") or {}).get("data"))
    return out


def _overlay_codex_source_session_labels(
    envelope: dict, snap, transcripts_visible: bool, *, wrap=None,
) -> None:
    """Inject Codex task labels only into this request's source-row copies.

    ``state_5.sqlite.threads.title`` is derived from transcript prompt content.
    The frozen source state therefore retains it only in a server-private key
    map, outside the published ``data`` tree. Closed requests return before
    consulting that map; open requests match labels to merged-parent,
    account-scoped, and All rows by their opaque resource keys. A missed call
    fails closed.
    """
    if not transcripts_visible:
        return
    bundle = getattr(snap, "source_bundle", None)
    sources = getattr(bundle, "sources", None)
    if not isinstance(sources, Mapping):
        return
    codex = sources.get("codex")
    labels = getattr(codex, "private_session_labels", None)
    if not isinstance(labels, Mapping) or not labels:
        return

    def label_for(key):
        label = labels.get(key)
        return label if isinstance(label, str) and label else None

    node = _frozen_source_data(envelope, "codex")
    if node is not None:
        data = node.value
        targets = _frozen_session_rows(data, ())
        account_scopes = (data.get("account_scopes")
                          if isinstance(data, Mapping) else None)
        if isinstance(account_scopes, Mapping):
            for scope_key, child in account_scopes.items():
                targets += _frozen_session_rows(
                    child, ("account_scopes", str(scope_key)))
        _overlay_frozen_rows(node, targets, "label", label_for, wrap=wrap)
        return
    for rows in _codex_source_session_rows(envelope):
        for row in rows:
            if not isinstance(row, dict):
                continue
            label = labels.get(row.get("key"))
            if isinstance(label, str) and label:
                row["label"] = label


def _session_detail_to_envelope(detail: "TuiSessionDetail") -> dict:
    """Serialize TuiSessionDetail for GET /api/session/:id (spec §3.2, §4.6.4).

    Field names stay parallel to the live ``sessions.rows[]`` envelope
    (``session_id``, ``started_utc``, ``cost_usd``) so the JS client can
    treat this as an enrichment of a session row. ``models`` is flattened
    from ``list[tuple[str, str]]`` to ``list[{name, role}]`` for JSON
    palatability. ``cost_per_model`` is similarly flattened.

    Pure function — no I/O, no clocks. Dataclass fields mirror exactly
    (``started_at`` → ``started_utc``, ``last_activity_at`` →
    ``last_activity_utc``, ``duration_minutes`` → ``duration_min`` as an
    int for parity with sessions.rows[]). There is no per-entry array —
    the underlying aggregator is session-level (spec §4.6.4).
    """
    return {
        "session_id":            detail.session_id,
        "started_utc":           _iso_z(detail.started_at),
        "last_activity_utc":     _iso_z(detail.last_activity_at),
        "duration_min":          int(round(detail.duration_minutes)) if detail.duration_minutes else 0,
        "project_label":         detail.project_label,
        "project_path":          detail.project_path,
        "source_paths":          list(detail.source_paths),
        "models": [
            {"name": name, "role": role}
            for (name, role) in detail.models
        ],
        "input_tokens":          detail.input_tokens,
        "cache_creation_tokens": detail.cache_creation_tokens,
        "cache_read_tokens":     detail.cache_read_tokens,
        "output_tokens":         detail.output_tokens,
        "cache_hit_pct":         detail.cache_hit_pct,
        "cost_per_model": [
            {"model": name, "cost_usd": round(cost, 4)}
            for (name, cost) in detail.cost_per_model
        ],
        "cost_total_usd":        round(detail.cost_total_usd, 4),
    }
