"""Projection maintenance for the incremental accounting read models (#862 T6).

Owner-only, ``process`` authority. This module is the real
``ProjectionApplier`` of ``_cctally_read_model_owner``: it applies decoded feed
events, bootstrap pages and scope recomputations to every spec §5.2
projection. Nothing reads these projections yet (builds switch in Part 2), so
the semantics below are the contract the query module will read.

Versioned rows
--------------
Every projection row carries ``v_from``/``v_to``; a cut at applied sequence
``A`` sees ``v_from <= A AND (v_to IS NULL OR v_to > A)``. The applier only
ever reads and writes the OPEN row of a key (``v_to IS NULL``):

* in place (``version_at=None``): the open row is updated or deleted; a new
  row gets ``v_from = applied_seq + 1`` on an active generation (visible once
  the same transaction commits ``applied_seq >= v_from``, and never equal to a
  closed version's ``v_from``) and ``0`` on a shadow;
* versioned (``version_at=T``): an open row staged above ``applied_seq`` is
  updated in place (later folds join it); otherwise the visible row is closed
  with ``v_to = T`` and the new value written with ``v_from = T``.

``collect_versions`` deletes closed versions (``v_to <= through_seq``) in
bounded batches.

Tables and their semantics (keys after ``generation``)
------------------------------------------------------
* ``claude_entry_order`` / ``codex_entry_order``: one row per entry, keyed by
  its contribution group then its order (§5.2); the ordered member access the
  witness re-seeks and bounded detail reads use.
* ``accounting_contrib``: one row per contribution group
  (``_lib_read_models.claude_contrib``/``codex_contrib`` keys) with the
  measures of its members: count, ``(ts_us, id)`` first/last witnesses,
  integer token lanes, raw-cost and fallback counts, and the exact money lanes
  (``encode_lanes``). A removed witness is re-sought inside its own group and
  slot through the entry-order table.
* ``accounting_rollup``: the same measures per rollup key (contribution key
  without path and conversation); a removed witness is re-sought through the
  contribution witness indexes, which lead with the full rollup key. Rows of
  provider ``rm.CLAUDE_PROJECT_ROLLUP`` (kernel 6) are the Claude rollup
  split by the path's raw project (``root_key``; ``UNKNOWN`` without one),
  non-synthetic only; a removed witness is re-sought with one seek of the
  row's ``rm.CLAUDE_PROJECT_WITNESS_KIND`` members (kernel 7).
* ``claude_path_state``: per Claude source path, the attribution its
  contributions are applied under (session key = ``session_files.session_id``
  or the filename stem; ``project_path``; ``has_file``), its entry count and
  its non-synthetic count and extremes.
* ``claude_session_proj``: per session key, the non-synthetic (model
  ``<synthetic>`` excluded, as ``_aggregate_claude_sessions`` does) measures
  of the paths attributed to it; first/last activity are the paths' extremes;
  ``project_path``/``project_ts`` is the project of the most recent path that
  has a known project, else the decoded directory of the earliest path (the
  aggregator's fallback), with that path's last instant.
* ``accounting_membership`` kinds (``n`` = member entries, a distinct count is
  the number of members with ``n > 0`` over the scope keys a window covers):
  ``claude_project_session`` scope ``<project>\\x1f<rm.slot_scope(slot)>``
  member the Projects walk's session identity (the session id, else the full
  path, kernel 6); ``claude_model_session`` scope ``<model>\\x1f<slot>``
  member session key (both non-synthetic; an unknown project is
  ``UNKNOWN``); ``claude_account_day`` scope ``rm.day_scope(UTC day)``
  member the account key, ``n`` = the day's entries of that account (kernel
  6, the merged reads' account presence); ``claude_project_witness`` scope
  ``rm.project_witness_scope`` (a project rollup key) member
  ``rm.project_witness_member`` of each non-synthetic contribution group
  under it, its ``F`` first and ``L`` last witness, ``n = 1`` (kernel 7, the
  project rollup's witness re-seek);
  ``codex_account_day`` the same for Codex entries (kernel 8, FR-D2);
  ``codex_project_conversation`` scope ``<root>\\x1f<project_key>\\x1f<slot>``
  member conversation key; ``codex_project_session`` scope
  ``<project_key>\\x1f<slot>`` member ``<root>\\x1f<path>`` (attributed
  identities only); ``codex_thread_alias`` scope ``<root>\\x1f<native id>``
  member conversation key (``n = 1``), the alias enumeration the alias
  winners need, since the base threads table has no ``(root, native)`` index;
  ``codex_refused_entry`` scope the stored ``timestamp_utc`` text, member the
  entry id: the Codex rows the cold parsers refuse (``CODEX_REFUSED_KIND``),
  which contribute nothing and which the projected health partitions count;
  ``codex_refused_bucket`` scope the hour of that text
  (``rm.refused_bucket``), member the row's identity
  (``rm.refused_identity``), ``n`` = its refused rows there: the counts a
  window covering the hour whole reads instead of the rows;
  ``codex_session_path`` scope ``<root>\x1f<session id>`` member source path,
  ``n`` = the path's entries of that session (refused ones included) plus 1
  when the path's ``codex_session_files`` row names it as its last session:
  the session rows' accounting-session metadata lookup.
* ``claude_project_activity``: per project path with entries, its bucket
  (``claude_path_bucket``, else the path itself) and the first/last instant
  of its non-synthetic entries; ``regroup_claude_buckets`` moves rows after the
  project-identity sweep rewrites ``claude_path_bucket``.
* ``claude_orphan_paths``: source paths with entries and no ``session_files``
  row, ``n`` = their entry count.
* ``codex_session_proj``: per rooted rollout ``(root, path)``, its measures,
  ``last_activity`` (the last witness instant) and the native session id and
  conversation key of its last witness entry.
* ``codex_metadata_class``: per accounting identity ``(root, conversation,
  path)`` with entries, its attribution decided exactly as
  ``_codex_identity_map`` decides it (refusals, ``codex_metadata_is_malformed``
  over the direct row and the path's inherited winner, then
  ``_codex_conversation_project_attribution`` over the merged fields), with a
  health class (``missing`` refused, ``malformed``, ``inherited`` attributed
  through the alias winner only, ``partial`` attributed but unassigned,
  ``healthy``), ``project_key`` (``UNKNOWN`` when unattributed),
  ``label_inputs`` (JSON: label, cwd, git_json) and its activity range.
* ``codex_alias_winner``: per ``(root, native id)`` with more than one thread
  or file alias, the qualification thread (``last_seen_utc DESC,
  conversation_key DESC``, then the thread row id ascending), the
  presentation thread (the first in that order with a usable project key,
  else the first) and the file (``last_ingested_at DESC, path DESC``).
* ``codex_retired_copies`` / ``codex_cursor_facts``: built per root
  configuration by ``rebuild_root_configuration`` and kept current by the
  file scope events (offsets are kept in place by the 054 trigger).
* ``codex_crossing_marginals``: storage and interval primitives
  (``interval_marginal``, ``put_crossing``, ``recompute_crossing``,
  ``block_crossings``); a Codex entry event adjusts exactly the one stored
  interval containing its physical tuple. ``block_key`` is
  ``<root>\\x1f<block identity>``; ``partition_key`` is ``*`` (merged) or the
  account key; the crossing ``OPENING`` row holds the block's opening tuple.
* ``read_model_scope_revisions``: ``last_seq`` per scope the projector touched:
  ``account_day`` ``<provider>\\x1f<account>\\x1f<UTC day>``, ``root``
  ``<root>``, ``codex_metadata`` ``<root>\\x1f<conversation>``,
  ``claude_project`` ``<project path>``, ``codex_alias``, ``codex_quota``,
  ``codex_cursor_facts``, ``codex_account_decisions`` and
  ``codex_retired_root`` (the configured retired roots).

Scope events (``session_files``, threads, cursors, aliases) are applied by
idempotent reconciliation: the applied attribution stored above converges to
the current base rows, moving exactly the projected contributions of the
affected path or identity. A Claude path reconciliation of more than
``RECONCILE_GROUP_LIMIT`` groups (one chunk), or a Codex identity one of
more than ``CODEX_RECONCILE_SLOT_LIMIT`` slots, is deferred to a versioned
scope recomputation; a Claude path's is chunked by
``RECONCILE_CHUNK_GROUPS`` groups and a Codex identity's by
``CODEX_RECONCILE_CHUNK_SLOTS`` slots, each chunk its own transaction within
the D4 budget (§5.5).
"""
from __future__ import annotations

import json
import os
import sqlite3
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Sequence

import _cctally_db as db
import _cctally_read_model_owner as owner
import _lib_read_models as rm
from _lib_exact_sum import ExactSum

SYNTHETIC_MODEL = "<synthetic>"
DAY_US = 86_400_000_000
SLOT_US = rm.SLOT_SECONDS * 1_000_000
#: Groups one chunk of a deferred Claude path reconciliation moves: each
#: writes at most ten rows (two memberships of each kind, four witness
#: members, two project rollup rows), so a chunk with the path's own rows
#: stays inside the D4 row budget (``owner.TxBudget.max_rows``).
RECONCILE_CHUNK_GROUPS = 32
#: Contribution groups one in-place Claude path reconciliation may move:
#: no more than one chunk, so an in-place move stays inside the same D4 row
#: budget and a larger path takes the chunked versioned route.
RECONCILE_GROUP_LIMIT = RECONCILE_CHUNK_GROUPS
#: Slots one chunk of a deferred Codex identity reconciliation moves: a slot
#: leaves and joins two membership kinds (``codex_project_conversation`` and
#: ``codex_project_session``), each write at most a versioned close and an
#: insert, so at most eight rows a slot and 256 a chunk, which with the
#: identity's own rows (its metadata row and revision) stays inside the D4
#: row budget (``owner.TxBudget.max_rows``).
CODEX_RECONCILE_CHUNK_SLOTS = 32
#: Slots one in-place Codex identity reconciliation may move: no more than
#: one chunk, so an in-place move stays inside the same D4 row budget and a
#: larger identity takes the chunked versioned route.
CODEX_RECONCILE_SLOT_LIMIT = CODEX_RECONCILE_CHUNK_SLOTS
#: The crossing key of a block's opening row.
OPENING = rm.CROSSING_OPENING
#: The longest canonical quota block (10,080 minutes), in microseconds: no
#: crossing of a block ends later than this after the block's opening tuple.
BLOCK_SPAN_US = rm.CROSSING_BLOCK_SPAN_US
MERGED = rm.MERGED_PARTITION
_SEP = "\x1f"
_BIG_TOKEN = 1 << 62

CLAUDE_TOKEN_COLUMNS = {
    "input": "input_tokens", "output": "output_tokens",
    "cache_read": "cache_read_tokens", "cache_create": "cache_create_tokens",
    "cache_create_5m": "cache_create_5m_tokens",
    "cache_create_1h": "cache_create_1h_tokens",
}
CODEX_TOKEN_COLUMNS = {
    "input": "input_tokens", "cached_input": "cached_input_tokens",
    "output": "output_tokens", "reasoning_output": "reasoning_output_tokens",
    "reported_total": "reported_total_tokens",
    "cached_clamped": "cached_clamped_tokens", "uncached": "uncached_tokens",
}
#: #1144 S1 §6.12: thinking is stored in the Codex reasoning column.
ANTIGRAVITY_TOKEN_COLUMNS = {
    "input": "input_tokens", "output": "output_tokens",
    "cache_create": "cache_create_tokens", "cache_read": "cache_read_tokens",
    "thinking": "reasoning_output_tokens",
}
TOKEN_COLUMNS = {"claude": CLAUDE_TOKEN_COLUMNS, "codex": CODEX_TOKEN_COLUMNS,
                 "antigravity": ANTIGRAVITY_TOKEN_COLUMNS}
_ALL_TOKEN_COLUMNS = tuple(dict.fromkeys(
    (*CLAUDE_TOKEN_COLUMNS.values(), *CODEX_TOKEN_COLUMNS.values())))
_MEASURE_COLUMNS = ("n", "first_ts", "first_id", "last_ts", "last_id",
                    *_ALL_TOKEN_COLUMNS, "raw_cost_count", "fallback_priced",
                    "money")
CONTRIB_KEYS = ("provider", "root_key", "path_absolute", "source_path",
                "conversation_key", "slot", "account_key", "model", "speed")
ROLLUP_KEYS = ("provider", "account_key", "slot", "model", "speed",
               "root_key", "path_absolute")
CLAUDE_ORDER_KEYS = ("source_path", "account_key", "model", "speed", "ts_us",
                     "id")
CODEX_ORDER_KEYS = ("root_key", "source_path", "conversation_key",
                    "account_key", "model", "speed", "ts_us", "line_offset",
                    "id")
CLAUDE_OPERANDS = (
    "source_path", "line_offset", "timestamp_utc", "msg_id", "req_id",
    "model", "account_key", "input_tokens", "output_tokens",
    "cache_read_tokens", "cache_create_tokens", "cache_create_5m_tokens",
    "cache_create_1h_tokens", "speed", "cost_usd_raw")
CODEX_OPERANDS = (
    "source_root_key", "source_path", "line_offset", "conversation_key",
    "session_id", "account_key", "timestamp_utc", "model", "input_tokens",
    "cached_input_tokens", "output_tokens", "reasoning_output_tokens",
    "total_tokens", "service_tier")
#: The 15 Antigravity feed operands (``_cctally_db.ACCOUNTING_FED_TABLES``).
ANTIGRAVITY_OPERANDS = tuple(next(
    table.operands for table in db.ACCOUNTING_FED_TABLES
    if table.table == "antigravity_attempts"))
ENTRY_TABLES = {"claude": "session_entries", "codex": "codex_session_entries",
                "antigravity": "antigravity_attempts"}
BOOTSTRAP_RELATIONS = {
    "claude": ("session_entries",),
    "codex": ("codex_conversation_threads", "codex_session_files",
              "codex_session_entries"),
    "antigravity": ("antigravity_attempts",),
}
#: Each provider's base-row operands (the ``bootstrap_page`` select).
ENTRY_OPERANDS = {"claude": CLAUDE_OPERANDS, "codex": CODEX_OPERANDS,
                  "antigravity": ANTIGRAVITY_OPERANDS}


def _unknown_provider(provider: str) -> ValueError:
    """#1144 S1 §6.12: every provider branch is explicit; nothing falls
    through to Codex."""
    return ValueError(f"unknown read-model provider {provider!r}")


# ── token lanes and measures ────────────────────────────────────────────────

def store_token(value: int) -> Any:
    """An integer token lane as stored: INTEGER, or a BLOB-encoded integer
    once its magnitude reaches ``2**62`` (§5.2)."""
    value = int(value)
    if -_BIG_TOKEN < value < _BIG_TOKEN:
        return value
    length = (value.bit_length() + 8) // 8 + 1
    return b"\x01" + value.to_bytes(length, "big", signed=True)


def load_token(value: Any) -> int:
    if value is None:
        return 0
    if isinstance(value, (bytes, bytearray, memoryview)):
        data = bytes(value)
        if not data or data[0] != 1:
            raise ValueError("unknown token-lane encoding")
        return int.from_bytes(data[1:], "big", signed=True)
    return int(value)


@dataclass
class Acc:
    """A signed accumulation of entry measures for one key."""

    n: int = 0
    tokens: "dict[str, int]" = field(default_factory=dict)
    money: "dict[str, ExactSum]" = field(default_factory=dict)
    raw: int = 0
    fallback: int = 0
    added_first: "tuple[int, int] | None" = None
    added_last: "tuple[int, int] | None" = None
    removed: "set[tuple[int, int]]" = field(default_factory=set)

    def add(self, m: rm.Measures, sign: int) -> None:
        self.n += sign * m.count
        for lane, value in m.tokens.items():
            self.tokens[lane] = self.tokens.get(lane, 0) + sign * int(value)
        for lane, value in m.money.items():
            current = self.money.get(lane, ExactSum())
            self.money[lane] = current + value if sign > 0 else current - value
        self.raw += sign * m.raw_cost_count
        self.fallback += sign * m.fallback_priced
        if sign > 0:
            self.added_first = (m.first if self.added_first is None
                                else min(self.added_first, m.first))
            self.added_last = (m.last if self.added_last is None
                               else max(self.added_last, m.last))
        else:
            self.removed.add(m.first)
            self.removed.add(m.last)


@dataclass(frozen=True)
class Stored:
    """One open measures row as read back."""

    v_from: int
    n: int
    first: "tuple[int, int]"
    last: "tuple[int, int]"
    tokens: "dict[str, int]"
    money: "dict[str, ExactSum]"
    raw: int
    fallback: int
    extra: "dict[str, Any]"


def _measure_values(provider: str, n: int, first, last, tokens, money, raw,
                    fallback) -> "dict[str, Any]":
    columns = TOKEN_COLUMNS[provider]
    values: "dict[str, Any]" = {
        "n": n, "first_ts": first[0], "first_id": first[1],
        "last_ts": last[0], "last_id": last[1],
        "raw_cost_count": raw, "fallback_priced": fallback,
        "money": rm.encode_lanes(money),
    }
    for column in _ALL_TOKEN_COLUMNS:
        values[column] = 0
    for lane, value in tokens.items():
        values[columns[lane]] = store_token(value)
    return values


def _stored_from(provider: str, row: Mapping[str, Any],
                 extra: Sequence[str] = ()) -> Stored:
    columns = TOKEN_COLUMNS[provider]
    return Stored(
        v_from=int(row["v_from"]), n=int(row["n"]),
        first=(int(row["first_ts"]), int(row["first_id"])),
        last=(int(row["last_ts"]), int(row["last_id"])),
        tokens={lane: load_token(row[column])
                for lane, column in columns.items()},
        money=rm.decode_lanes(row["money"]),
        raw=int(row["raw_cost_count"]), fallback=int(row["fallback_priced"]),
        extra={name: row[name] for name in extra})


# ── the per-call context and versioned rows ─────────────────────────────────

class Ctx:
    """One applier call: the generation, the applied sequence, the version
    the writes carry, and the dependent-write count."""

    def __init__(self, conn, provider: str, version_at: "int | None", *,
                 generation: "int | None" = None, seq: "int | None" = None):
        #: A direct bootstrap page's pending map (#862 §1 F3.9 Q8): every
        #: projection read and write of the call goes through it, and the
        #: connection refuses any statement that names a page table.
        self.rows = owner.page_rows()
        if self.rows is not None:
            conn = self.rows.guarded(conn)
        self.conn = conn
        self.provider = provider
        self.generation = (owner.applying_generation() if generation is None
                           else int(generation))
        if self.generation is None:
            raise RuntimeError("no applying generation")
        row = conn.execute(
            "SELECT applied_seq, state FROM read_model_generations"
            " WHERE generation = ?", (self.generation,)).fetchone()
        self.applied = int(row[0]) if row else 0
        self.building = row is None or row[1] != "active"
        self.version_at = version_at
        self.seq = seq
        self.rows_written = 0
        self.pending: "list[owner.ScopeRef]" = []
        self.pricing = _pricing()
        #: Inserts visible at the unchanged ``applied_seq`` (the owner's
        #: ladder step, which applies no feed event, §5.4 H9).
        self.visible_now = False
        #: ``codex_session_path`` deltas, written once per call
        #: (``flush_session_paths``).
        self.session_paths: "dict[tuple[str, str], int]" = {}

    def new_v_from(self) -> int:
        if self.version_at is not None:
            return int(self.version_at)
        if self.building:
            return 0
        return self.applied if self.visible_now else self.applied + 1


def _where(keys: Sequence[str]) -> str:
    return " AND ".join(f"{k} = ?" for k in ("generation", *keys))


class Table:
    """Open-row access to one versioned projection table."""

    def __init__(self, name: str, keys: Sequence[str], values: Sequence[str]):
        self.name = name
        self.keys = tuple(keys)
        self.values = tuple(values)
        self._get = (f"SELECT v_from{''.join(', ' + v for v in self.values)}"
                     f" FROM {name} WHERE {_where(self.keys)}"
                     " AND v_to IS NULL")

    def _match(self, ctx: Ctx, key: Sequence[Any]) -> "dict[str, Any]":
        return dict(zip(("generation", *self.keys), (ctx.generation, *key)))

    def get(self, ctx: Ctx, key: Sequence[Any]) -> "dict[str, Any] | None":
        if ctx.rows is not None:
            image = ctx.rows.open_row(self.name, self._match(ctx, key))
            if image is None:
                return None
            return {"v_from": image["v_from"],
                    **{v: image[v] for v in self.values}}
        cursor = ctx.conn.execute(self._get, (ctx.generation, *key))
        row = cursor.fetchone()
        if row is None:
            return None
        return dict(zip(("v_from", *self.values), row))

    def put(self, ctx: Ctx, key: Sequence[Any],
            values: "Mapping[str, Any] | None",
            current: "dict[str, Any] | None | bool" = False) -> None:
        """Write ``values`` (None deletes) as the key's open row."""
        if current is False:
            current = self.get(ctx, key)
        if ctx.rows is not None:
            self._put_pending(ctx, key, values, current)
            return
        conn = ctx.conn
        where = _where(self.keys)
        args = (ctx.generation, *key)
        in_place = (ctx.version_at is None or current is None
                    or int(current["v_from"]) > ctx.applied)
        if in_place and current is not None:
            if values is None:
                conn.execute(f"DELETE FROM {self.name} WHERE {where}"
                             " AND v_from = ?", (*args, current["v_from"]))
            else:
                if not self.values:
                    return
                sets = ", ".join(f"{v} = ?" for v in self.values)
                conn.execute(
                    f"UPDATE {self.name} SET {sets} WHERE {where}"
                    " AND v_from = ?",
                    (*(values.get(v) for v in self.values), *args,
                     current["v_from"]))
            ctx.rows_written += 1
            return
        if current is not None:
            conn.execute(f"UPDATE {self.name} SET v_to = ? WHERE {where}"
                         " AND v_from = ?",
                         (ctx.version_at, *args, current["v_from"]))
            ctx.rows_written += 1
        if values is None:
            return
        columns = ("generation", *self.keys, "v_from", *self.values)
        conn.execute(
            f"INSERT INTO {self.name} ({', '.join(columns)}) VALUES"
            f" ({', '.join('?' for _ in columns)})",
            (*args, ctx.new_v_from(), *(values.get(v) for v in self.values)))
        ctx.rows_written += 1


    def _put_pending(self, ctx: Ctx, key: Sequence[Any],
                     values: "Mapping[str, Any] | None", current) -> None:
        """``put`` on a direct page's pending map: the same rows the SQL
        above writes, as final images (§1 F3.9 Q8)."""
        rows, name = ctx.rows, self.name
        match = self._match(ctx, key)
        in_place = (ctx.version_at is None or current is None
                    or int(current["v_from"]) > ctx.applied)
        if current is not None:
            pk = rows.pk(name, {**match, "v_from": current["v_from"]})
            stored = rows.row(name, pk)
        if in_place and current is not None:
            if values is not None and not self.values:
                return
            if stored is not None:
                if values is None:
                    rows.put(name, pk, None)
                else:
                    image = dict(stored)
                    image.update((v, values.get(v)) for v in self.values)
                    rows.put(name, pk, image)
            ctx.rows_written += 1
            return
        if current is not None:
            if stored is not None:
                rows.put(name, pk, dict(stored, v_to=ctx.version_at))
            ctx.rows_written += 1
        if values is None:
            return
        image = rows.blank(name)
        image.update(match)
        image["v_from"] = ctx.new_v_from()
        image.update((v, values.get(v)) for v in self.values)
        rows.put(name, rows.pk(name, image), image)
        ctx.rows_written += 1


CONTRIB = Table("accounting_contrib", CONTRIB_KEYS, _MEASURE_COLUMNS)
ROLLUP = Table("accounting_rollup", ROLLUP_KEYS, _MEASURE_COLUMNS)
CLAUDE_ORDER = Table("claude_entry_order", CLAUDE_ORDER_KEYS, ())
CODEX_ORDER = Table("codex_entry_order", CODEX_ORDER_KEYS, ())
CLAUDE_SESSION = Table("claude_session_proj", ("session_key",),
                       ("project_path", "project_ts", *_MEASURE_COLUMNS))
CODEX_SESSION = Table("codex_session_proj", ("root_key", "source_path"),
                      ("native_session_id", "conversation_key",
                       "last_activity", *_MEASURE_COLUMNS))
PATH_STATE = Table("claude_path_state", ("source_path",),
                   ("session_key", "project_path", "has_file", "n_all", "n",
                    "first_ts", "first_id", "last_ts", "last_id"))
MEMBERSHIP = Table("accounting_membership", ("kind", "scope_key",
                                             "member_key"), ("n",))
ORPHANS = Table("claude_orphan_paths", ("source_path",), ("n",))
METADATA = Table("codex_metadata_class",
                 ("root_key", "conversation_key", "source_path"),
                 ("health_class", "project_key", "label_inputs",
                  "first_ts_us", "last_ts_us"))
ALIAS_WINNER = Table("codex_alias_winner", ("root_key", "native_id"),
                     ("qualification_thread", "presentation_thread",
                      "file_path"))
CROSSINGS = Table("codex_crossing_marginals",
                  ("block_key", "partition_key", "crossing_key"),
                  ("end_ts_us", "end_source_path", "end_line_offset",
                   "input_tokens", "cached_input_tokens", "output_tokens",
                   "reasoning_output_tokens", "reported_total_tokens",
                   "money"))
REVISIONS = Table("read_model_scope_revisions", ("scope_kind", "scope_key"),
                  ("last_seq",))
#: Every versioned projection table (``collect_versions`` order).
VERSIONED_TABLES = db.ACCOUNTING_VERSIONED_TABLES


_PRICING: "rm.PricingKernels | None" = None


def _pricing() -> rm.PricingKernels:
    global _PRICING
    if _PRICING is None:
        _PRICING = rm.default_pricing()
    return _PRICING


def set_pricing(kernels: "rm.PricingKernels | None") -> None:
    """Pin the per-entry kernels (tests inject a pinned card; None resets)."""
    global _PRICING
    _PRICING = kernels


# ── entry sides ─────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Side:
    """One signed entry image (+1 installs, -1 retracts)."""

    sign: int
    row: Mapping[str, Any]
    key: Any
    measures: rm.Measures
    ts_us: int
    seq: "int | None"


#: The refused Codex row membership kind (#862 T10 I5e).
CODEX_REFUSED_KIND = rm.CODEX_REFUSED_KIND
CODEX_REFUSED_BUCKET_KIND = rm.CODEX_REFUSED_BUCKET_KIND
CODEX_SESSION_PATH_KIND = rm.CODEX_SESSION_PATH_KIND


def _note_session_path(ctx: Ctx, root: Any, session: Any, path: Any,
                       sign: int) -> None:
    if root and session and path:
        key = (f"{root}{_SEP}{session}", str(path))
        ctx.session_paths[key] = ctx.session_paths.get(key, 0) + sign


def flush_session_paths(ctx: Ctx) -> None:
    """Write the call's ``codex_session_path`` deltas, one membership write
    per distinct ``(root, session, path)``."""
    deltas, ctx.session_paths = ctx.session_paths, {}
    for (scope, path), delta in sorted(deltas.items()):
        _member(ctx, CODEX_SESSION_PATH_KIND, scope, path, delta)


def _side(ctx: Ctx, sign: int, row: Mapping[str, Any],
          seq: "int | None") -> "Side | None":
    """The row's signed contribution, or None for a row the cold readers
    never count (an unparseable timestamp, ``rm.try_parse_ts_us``; for
    Codex, any operand the cold parsers refuse, ``rm.codex_row_usable``).

    A refused Codex row whose timestamp is text joins the
    ``CODEX_REFUSED_KIND`` membership: the cold partitions count it as a
    malformed accounting row whenever their text range holds it (a NULL or
    non-text timestamp sorts outside every text range, so no cold count
    ever holds it)."""
    if ctx.provider == "codex":
        # Refused rows too: the cold accounting session of a path is its
        # earliest entry's, whatever its operands.
        _note_session_path(ctx, row.get("source_root_key"),
                           row.get("session_id"), row.get("source_path"),
                           sign)
    if ctx.provider == "codex" and not rm.codex_row_usable(row):
        stamp = row.get("timestamp_utc")
        if isinstance(stamp, str):
            _member(ctx, CODEX_REFUSED_KIND, stamp, str(int(row["id"])), sign)
            _member(ctx, CODEX_REFUSED_BUCKET_KIND, rm.refused_bucket(stamp),
                    rm.refused_identity(row.get("source_root_key"),
                                        row.get("conversation_key"),
                                        row.get("source_path")), sign)
        return None
    if rm.try_parse_ts_us(row.get("timestamp_utc")) is None:
        return None
    if ctx.provider == "claude":
        key, measures = rm.claude_contrib(row, ctx.pricing)
    elif ctx.provider == "codex":
        key, measures = rm.codex_contrib(row, ctx.pricing)
    elif ctx.provider == "antigravity":
        key, measures = rm.antigravity_contrib(row, ctx.pricing)
    else:
        raise _unknown_provider(ctx.provider)
    return Side(sign, row, key, measures, measures.first[0], seq)


def _rollup_key(key) -> tuple:
    return (key.provider, key.account_key, key.slot, key.model, key.speed,
            key.root_key, key.path_absolute)


def _stored(table: Table, ctx: Ctx, key, extra: Sequence[str] = ()
            ) -> "Stored | None":
    row = table.get(ctx, key)
    return None if row is None else _stored_from(ctx.provider, row, extra)


def _combine(ctx: Ctx, table: Table, key, acc: Acc, reseek,
             extra: "Mapping[str, Any] | None" = None,
             extra_names: Sequence[str] = (),
             extra_fn=None, observe=None) -> "Stored | None":
    """Apply ``acc`` to the key's open measures row; ``reseek(which)``
    returns the group's first/last witness from the level below once a
    removed witness was the stored one. Returns the new stored state;
    ``observe(before, after)`` (optional) sees the stored state before and
    after the write (None for an absent row)."""
    current = _stored(table, ctx, key, extra_names)
    if current is None:
        if acc.n <= 0:
            return None
        n = acc.n
        tokens = dict(acc.tokens)
        money = dict(acc.money)
        raw, fallback = acc.raw, acc.fallback
        first, last = acc.added_first, acc.added_last
        if acc.removed:
            first, last = reseek("first"), reseek("last")
    else:
        n = current.n + acc.n
        if n <= 0:
            table.put(ctx, key, None, current={"v_from": current.v_from})
            if observe is not None:
                observe(current, None)
            return None
        tokens = dict(current.tokens)
        for lane, value in acc.tokens.items():
            tokens[lane] = tokens.get(lane, 0) + value
        money = dict(current.money)
        for lane, value in acc.money.items():
            money[lane] = money.get(lane, ExactSum()) + value
        raw = current.raw + acc.raw
        fallback = current.fallback + acc.fallback
        if current.first in acc.removed:
            first = reseek("first")
        else:
            first = current.first if acc.added_first is None else min(
                current.first, acc.added_first)
        if current.last in acc.removed:
            last = reseek("last")
        else:
            last = current.last if acc.added_last is None else max(
                current.last, acc.added_last)
    if first is None or last is None:
        raise RuntimeError(f"{table.name}: witness re-seek found no member")
    values = _measure_values(ctx.provider, n, first, last, tokens, money, raw,
                             fallback)
    if extra_fn is not None:
        extra = extra_fn(current, first, last)
    if extra:
        values.update(extra)
    table.put(ctx, key, values,
              current=None if current is None else {"v_from": current.v_from})
    result = Stored(0, n, first, last, tokens, money, raw, fallback,
                    dict(extra or {}))
    if observe is not None:
        observe(current, result)
    return result


def _order_key(provider: str, side: Side) -> tuple:
    key = side.key
    row = side.row
    if provider == "claude":
        return (key.source_path, key.account_key, key.model, key.speed,
                side.ts_us, int(row["id"]))
    if provider == "codex":
        return (key.root_key, key.source_path, key.conversation_key,
                key.account_key, key.model, key.speed, side.ts_us,
                int(row["line_offset"]), int(row["id"]))
    if provider == "antigravity":
        # The ``ANTIGRAVITY_ENTRY_ORDER_KIND`` membership key.
        return (rm.ANTIGRAVITY_ENTRY_ORDER_KIND, rm.antigravity_order_scope(key),
                rm.antigravity_order_member((side.ts_us, int(row["id"]))))
    raise _unknown_provider(provider)


def _seek_antigravity_order(ctx: Ctx, key, which: str
                            ) -> "tuple[int, int] | None":
    """The least (``first``) or greatest (``last``) open order member of one
    Antigravity contribution key."""
    scope = rm.antigravity_order_scope(key)
    desc = which != "first"
    if ctx.rows is not None:
        got = ctx.rows.select(
            "accounting_membership", ("member_key",),
            eq=(("generation", ctx.generation),
                ("kind", rm.ANTIGRAVITY_ENTRY_ORDER_KIND),
                ("scope_key", scope)),
            order=(("member_key", desc),), limit=1)
        return None if not got else rm.antigravity_order_witness(got[0][0])
    row = ctx.conn.execute(
        "SELECT member_key FROM accounting_membership WHERE generation = ?"
        " AND kind = ? AND scope_key = ? AND v_to IS NULL"
        f" ORDER BY member_key {'DESC' if desc else 'ASC'} LIMIT 1",
        (ctx.generation, rm.ANTIGRAVITY_ENTRY_ORDER_KIND, scope)).fetchone()
    return None if row is None else rm.antigravity_order_witness(row[0])


def _seek_entry_order(ctx: Ctx, key, which: str) -> "tuple[int, int] | None":
    if ctx.provider == "antigravity":
        return _seek_antigravity_order(ctx, key, which)
    if ctx.provider not in ("claude", "codex"):
        raise _unknown_provider(ctx.provider)
    lo = key.slot * SLOT_US
    order = "ASC" if which == "first" else "DESC"
    if ctx.rows is not None:
        desc = which != "first"
        if ctx.provider == "claude":
            table, eq = "claude_entry_order", (
                ("source_path", key.source_path),
                ("account_key", key.account_key), ("model", key.model),
                ("speed", key.speed))
        else:
            table, eq = "codex_entry_order", (
                ("root_key", key.root_key), ("source_path", key.source_path),
                ("conversation_key", key.conversation_key),
                ("account_key", key.account_key), ("model", key.model),
                ("speed", key.speed))
        got = ctx.rows.select(
            table, ("ts_us", "id"), eq=(("generation", ctx.generation), *eq),
            extra=(("ts_us", ">=", lo), ("ts_us", "<", lo + SLOT_US)),
            order=(("ts_us", desc), ("id", desc)), limit=1)
        return None if not got else (int(got[0][0]), int(got[0][1]))
    if ctx.provider == "claude":
        row = ctx.conn.execute(
            "SELECT ts_us, id FROM claude_entry_order WHERE generation = ?"
            " AND source_path = ? AND account_key = ? AND model = ?"
            " AND speed = ? AND ts_us >= ? AND ts_us < ? AND v_to IS NULL"
            f" ORDER BY ts_us {order}, id {order} LIMIT 1",
            (ctx.generation, key.source_path, key.account_key, key.model,
             key.speed, lo, lo + SLOT_US)).fetchone()
    else:
        row = ctx.conn.execute(
            "SELECT ts_us, id FROM codex_entry_order WHERE generation = ?"
            " AND root_key = ? AND source_path = ? AND conversation_key = ?"
            " AND account_key = ? AND model = ? AND speed = ?"
            " AND ts_us >= ? AND ts_us < ? AND v_to IS NULL"
            f" ORDER BY ts_us {order}, id {order} LIMIT 1",
            (ctx.generation, key.root_key, key.source_path,
             key.conversation_key, key.account_key, key.model, key.speed, lo,
             lo + SLOT_US)).fetchone()
    return None if row is None else (int(row[0]), int(row[1]))


def _first_pair(rows) -> "tuple[int, int] | None":
    return None if not rows else (int(rows[0][0]), int(rows[0][1]))


def _pair_order(columns: Sequence[str], which: str) -> tuple:
    desc = which != "first"
    return ((columns[0], desc), (columns[1], desc))


def _seek_contrib(ctx: Ctx, rkey: tuple, which: str
                  ) -> "tuple[int, int] | None":
    columns = ("first_ts", "first_id") if which == "first" else (
        "last_ts", "last_id")
    order = "ASC" if which == "first" else "DESC"
    if ctx.rows is not None:
        return _first_pair(ctx.rows.select(
            "accounting_contrib", columns,
            eq=tuple(zip(("generation", "provider", "account_key", "slot",
                          "model", "speed", "root_key", "path_absolute"),
                         (ctx.generation, *rkey))),
            order=_pair_order(columns, which), limit=1))
    row = ctx.conn.execute(
        f"SELECT {columns[0]}, {columns[1]} FROM accounting_contrib"
        " WHERE generation = ? AND provider = ? AND account_key = ?"
        " AND slot = ? AND model = ? AND speed = ? AND root_key = ?"
        " AND path_absolute = ? AND v_to IS NULL"
        f" ORDER BY {columns[0]} {order}, {columns[1]} {order} LIMIT 1",
        (ctx.generation, *rkey)).fetchone()
    return None if row is None else (int(row[0]), int(row[1]))


def _revise(ctx: Ctx, kind: str, key: str, seq: "int | None") -> None:
    current = REVISIONS.get(ctx, (kind, key))
    value = int(seq if seq is not None else (ctx.seq or 0))
    if current is not None and int(current["last_seq"]) >= value:
        return
    REVISIONS.put(ctx, (kind, key), {"last_seq": value}, current=current)


def _member(ctx: Ctx, kind: str, scope: str, member: str, delta: int) -> None:
    if delta == 0:
        return
    current = MEMBERSHIP.get(ctx, (kind, scope, member))
    n = (0 if current is None else int(current["n"])) + delta
    MEMBERSHIP.put(ctx, (kind, scope, member), None if n <= 0 else {"n": n},
                   current=current)


def _apply_sides(ctx: Ctx, sides: "list[Side]") -> None:
    """Entry order, contributions, rollups, then the provider's derived
    projections, crossings and revisions, for a batch of signed sides."""
    if not sides:
        return
    provider = ctx.provider
    if provider == "claude":
        order_table = CLAUDE_ORDER
    elif provider == "codex":
        order_table = CODEX_ORDER
    elif provider == "antigravity":
        # The entry order is the ``ANTIGRAVITY_ENTRY_ORDER_KIND`` membership
        # (``_order_key`` returns its ``(kind, scope, member)`` key), so
        # removals and insertions go through the same table, ``n = 1``.
        order_table = MEMBERSHIP
    else:
        raise _unknown_provider(provider)
    net: "dict[tuple, int]" = {}
    for side in sides:
        okey = _order_key(provider, side)
        net[okey] = net.get(okey, 0) + side.sign
    present = {"n": 1} if order_table is MEMBERSHIP else {}
    for okey, sign in net.items():
        if sign < 0:
            order_table.put(ctx, okey, None)
    for okey, sign in net.items():
        if sign > 0:
            current = order_table.get(ctx, okey)
            if current is None:
                order_table.put(ctx, okey, present, current=None)
    contrib: "dict[Any, Acc]" = {}
    rollup: "dict[tuple, Acc]" = {}
    for side in sides:
        contrib.setdefault(side.key, Acc()).add(side.measures, side.sign)
        rollup.setdefault(_rollup_key(side.key), Acc()).add(
            side.measures, side.sign)
    # The witness transitions of the Claude non-synthetic groups, by path:
    # the project witness members follow them (``_claude_derived``).
    moved: "dict[str, list[tuple]]" = {}
    for key, acc in contrib.items():
        observe = None
        if provider == "claude" and key.model != SYNTHETIC_MODEL:
            def observe(before, after, key=key):
                moved.setdefault(key.source_path, []).append(
                    (key, before, after))
        _combine(ctx, CONTRIB, tuple(key), acc,
                 lambda which, key=key: _seek_entry_order(ctx, key, which),
                 observe=observe)
    for rkey, acc in rollup.items():
        _combine(ctx, ROLLUP, rkey, acc,
                 lambda which, rkey=rkey: _seek_contrib(ctx, rkey, which))
    if provider == "claude":
        _claude_derived(ctx, sides, moved)
        days: "dict[tuple[str, str], int]" = {}
        for side in sides:
            day = (rm.day_scope(side.ts_us // DAY_US), side.key.account_key)
            days[day] = days.get(day, 0) + side.sign
        for (scope, account), delta in sorted(days.items()):
            _member(ctx, rm.CLAUDE_ACCOUNT_DAY_KIND, scope, account, delta)
    elif provider == "antigravity":
        # Kernel 9: the Antigravity accounts present per UTC day.
        ag_days: "dict[tuple[str, str], int]" = {}
        for side in sides:
            day = (rm.day_scope(side.ts_us // DAY_US), side.key.account_key)
            ag_days[day] = ag_days.get(day, 0) + side.sign
        for (scope, account), delta in sorted(ag_days.items()):
            _member(ctx, rm.ANTIGRAVITY_ACCOUNT_DAY_KIND, scope, account,
                    delta)
    elif provider == "codex":
        _codex_derived(ctx, sides)
        # Kernel 8 (#862 FR-D2 F5): the Codex accounts present per UTC day,
        # one primary-key upsert per (day, account) the batch nets.
        codex_days: "dict[tuple[str, str], int]" = {}
        for side in sides:
            day = (rm.day_scope(side.ts_us // DAY_US), side.key.account_key)
            codex_days[day] = codex_days.get(day, 0) + side.sign
        for (scope, account), delta in sorted(codex_days.items()):
            _member(ctx, rm.CODEX_ACCOUNT_DAY_KIND, scope, account, delta)
    revisions: "dict[tuple[str, str], int]" = {}
    for side in sides:
        day = side.ts_us // DAY_US
        seq = int(side.seq if side.seq is not None else (ctx.seq or 0))
        keys = [("account_day",
                 f"{provider}{_SEP}{side.key.account_key}{_SEP}{day}")]
        if provider in ("codex", "antigravity"):
            keys.append(("root", side.key.root_key))
        for item in keys:
            revisions[item] = max(revisions.get(item, 0), seq)
    for (kind, key), seq in revisions.items():
        _revise(ctx, kind, key, seq)


# ── Claude derived projections ──────────────────────────────────────────────

def _claude_attribution(conn, path: str) -> "tuple[str, str | None, int]":
    """``(session key, project path, has_file)`` of a path from its current
    ``session_files`` row (the aggregator's join and filename fallback).

    ``has_file`` is 0 without a file row, 1 for a row carrying a session id
    and 2 for a row whose session id is empty (the lazy backfill window):
    the sessions list keys such a path by its filename stem, as the
    aggregator's fallback does, while the Projects walk counts it by its
    path, so two such files sharing a stem are two project sessions
    (#862 F8)."""
    row = conn.execute(
        "SELECT session_id, project_path FROM session_files WHERE path = ?",
        (path,)).fetchone()
    stem = os.path.splitext(os.path.basename(path))[0]
    if row is None:
        return stem, None, 0
    return ((row[0] if row[0] is not None else stem), row[1],
            1 if row[0] else 2)


def _decode_dir(path: str) -> str:
    import _cctally_cache
    return _cctally_cache._decode_escaped_cwd(
        os.path.basename(os.path.dirname(path)))


def _path_seek(ctx: Ctx, path: str, which: str) -> "tuple[int, int] | None":
    columns = ("first_ts", "first_id") if which == "first" else (
        "last_ts", "last_id")
    order = "ASC" if which == "first" else "DESC"
    if ctx.rows is not None:
        return _first_pair(ctx.rows.select(
            "accounting_contrib", columns,
            eq=(("generation", ctx.generation), ("provider", "claude"),
                ("root_key", rm.NOT_APPLICABLE),
                ("path_absolute", rm.path_absolute(path)),
                ("source_path", path)),
            extra=(("model", "!=", SYNTHETIC_MODEL),),
            order=_pair_order(columns, which), limit=1))
    row = ctx.conn.execute(
        f"SELECT {columns[0]}, {columns[1]} FROM accounting_contrib"
        " WHERE generation = ? AND provider = 'claude' AND root_key = ?"
        " AND path_absolute = ? AND source_path = ? AND model != ?"
        " AND v_to IS NULL"
        f" ORDER BY {columns[0]} {order}, {columns[1]} {order} LIMIT 1",
        (ctx.generation, rm.NOT_APPLICABLE, rm.path_absolute(path), path,
         SYNTHETIC_MODEL)).fetchone()
    return None if row is None else (int(row[0]), int(row[1]))


def _path_measures(ctx: Ctx, path: str) -> Acc:
    """The non-synthetic measures of a Claude path (its open groups)."""
    acc = Acc()
    for row in ctx.conn.execute(
            "SELECT v_from, " + ", ".join(_MEASURE_COLUMNS)
            + " FROM accounting_contrib WHERE generation = ?"
            " AND provider = 'claude' AND root_key = ? AND path_absolute = ?"
            " AND source_path = ? AND model != ? AND v_to IS NULL",
            (ctx.generation, rm.NOT_APPLICABLE, rm.path_absolute(path), path,
             SYNTHETIC_MODEL)):
        stored = _stored_from("claude", dict(zip(
            ("v_from", *_MEASURE_COLUMNS), row)))
        acc.add(rm.Measures(stored.n, stored.first, stored.last,
                            stored.tokens, stored.money, stored.raw,
                            stored.fallback), 1)
    return acc


def _unknown(value: "str | None") -> str:
    return rm.UNKNOWN if value is None else str(value)


def _bucket(conn, project: str) -> str:
    row = conn.execute(
        "SELECT bucket_path FROM claude_path_bucket WHERE project_path = ?",
        (project,)).fetchone()
    return project if row is None else str(row[0])


def _refresh_session(ctx: Ctx, session: str, acc: "Acc | None") -> None:
    """Apply ``acc`` (or nothing) to a session row, re-seeking witnesses and
    the project from the session's paths."""
    acc = acc or Acc()

    rows = ctx.rows
    session_eq = (("generation", ctx.generation), ("session_key", session))

    def reseek(which):
        columns = ("first_ts", "first_id") if which == "first" else (
            "last_ts", "last_id")
        order = "ASC" if which == "first" else "DESC"
        if rows is not None:
            return _first_pair(rows.select(
                "claude_path_state", columns, eq=session_eq,
                extra=(("n", ">", 0),), order=_pair_order(columns, which),
                limit=1))
        row = ctx.conn.execute(
            f"SELECT {columns[0]}, {columns[1]} FROM claude_path_state"
            " WHERE generation = ? AND session_key = ? AND n > 0"
            " AND v_to IS NULL"
            f" ORDER BY {columns[0]} {order}, {columns[1]} {order} LIMIT 1",
            (ctx.generation, session)).fetchone()
        return None if row is None else (int(row[0]), int(row[1]))

    # Every ORDER BY column is also selected (here and in the other seeks a
    # bootstrap page runs): a bootstrap page is prepared through the owner's
    # overlay views (§1 F1.6), and SQLite flattens an ordered read of a
    # compound view, so each arm keeps its ordering index, only when the
    # ORDER BY names result columns; otherwise the arm scans the
    # generation's rows and sorts them.
    if rows is not None:
        found = rows.select(
            "claude_path_state", ("project_path", "last_ts", "last_id"),
            eq=session_eq, extra=(("n", ">", 0), ("project_path", "notnull",
                                                  None)),
            order=(("last_ts", True), ("last_id", True)), limit=1)
        project = found[0] if found else None
    else:
        project = ctx.conn.execute(
            "SELECT project_path, last_ts, last_id FROM claude_path_state"
            " WHERE generation = ? AND session_key = ? AND n > 0"
            " AND project_path IS NOT NULL AND v_to IS NULL"
            " ORDER BY last_ts DESC, last_id DESC LIMIT 1",
            (ctx.generation, session)).fetchone()
    if project is None:
        if rows is not None:
            found = rows.select(
                "claude_path_state",
                ("source_path", "last_ts", "first_ts", "first_id"),
                eq=session_eq, extra=(("n", ">", 0),),
                order=(("first_ts", False), ("first_id", False)), limit=1)
            earliest = found[0] if found else None
        else:
            earliest = ctx.conn.execute(
                "SELECT source_path, last_ts, first_ts, first_id"
                " FROM claude_path_state"
                " WHERE generation = ? AND session_key = ? AND n > 0"
                " AND v_to IS NULL ORDER BY first_ts, first_id LIMIT 1",
                (ctx.generation, session)).fetchone()
        project = None if earliest is None else (
            _decode_dir(earliest[0]), earliest[1])
    extra = {"project_path": None if project is None else project[0],
             "project_ts": None if project is None else int(project[1])}
    current = _stored(CLAUDE_SESSION, ctx, (session,),
                      ("project_path", "project_ts"))
    if (current is not None and not acc.n and not acc.tokens
            and not acc.removed and acc.added_first is None
            and current.extra == extra):
        return
    _combine(ctx, CLAUDE_SESSION, (session,), acc, reseek, extra=extra,
             extra_names=("project_path", "project_ts"))


def _refresh_project(ctx: Ctx, project: "str | None") -> None:
    """Recompute one project's activity row from its paths' extremes."""
    if project is None:
        return
    if ctx.rows is not None:
        eq = (("generation", ctx.generation), ("project_path", project))

        def one(table, columns, **kwargs):
            found = ctx.rows.select(table, columns, eq=eq, limit=1, **kwargs)
            return found[0] if found else None

        first = one("claude_path_state", ("first_ts",),
                    extra=(("n", ">", 0),), order=(("first_ts", False),))
        last = one("claude_path_state", ("last_ts",),
                   extra=(("n", ">", 0),), order=(("last_ts", True),))
        existing = one("claude_project_activity",
                       ("bucket_path", "v_from", "first_ts_us", "last_ts_us"))
    else:
        first = ctx.conn.execute(
            "SELECT first_ts FROM claude_path_state WHERE generation = ?"
            " AND project_path = ? AND n > 0 AND v_to IS NULL"
            " ORDER BY first_ts LIMIT 1", (ctx.generation, project)
        ).fetchone()
        last = ctx.conn.execute(
            "SELECT last_ts FROM claude_path_state WHERE generation = ?"
            " AND project_path = ? AND n > 0 AND v_to IS NULL"
            " ORDER BY last_ts DESC LIMIT 1", (ctx.generation, project)
        ).fetchone()
        existing = ctx.conn.execute(
            "SELECT bucket_path, v_from, first_ts_us, last_ts_us"
            " FROM claude_project_activity WHERE generation = ?"
            " AND project_path = ? AND v_to IS NULL",
            (ctx.generation, project)).fetchone()
    bucket = existing[0] if existing is not None else _bucket(ctx.conn,
                                                              project)
    values = None if first is None else {
        "first_ts_us": int(first[0]), "last_ts_us": int(last[0])}
    current = None if existing is None else {
        "v_from": existing[1], "first_ts_us": existing[2],
        "last_ts_us": existing[3]}
    if current is not None and values is not None and (
            current["first_ts_us"], current["last_ts_us"]) == (
            values["first_ts_us"], values["last_ts_us"]):
        return
    PROJECT_ACTIVITY.put(ctx, (bucket, project), values, current=current)


PROJECT_ACTIVITY = Table("claude_project_activity",
                         ("bucket_path", "project_path"),
                         ("first_ts_us", "last_ts_us"))


def _put_path_state(ctx: Ctx, path: str, state: "dict[str, Any] | None",
                    current) -> None:
    PATH_STATE.put(ctx, (path,), state, current=current)


def _path_extremes(ctx: Ctx, path: str, current: "dict | None", n: int,
                   added_first, added_last, removed) -> "tuple":
    if n <= 0:
        return (0, 0), (0, 0)
    if current is None or int(current["n"]) <= 0:
        first, last = added_first, added_last
        if removed or first is None:
            first, last = _path_seek(ctx, path, "first"), _path_seek(
                ctx, path, "last")
        return first, last
    cur_first = (int(current["first_ts"]), int(current["first_id"]))
    cur_last = (int(current["last_ts"]), int(current["last_id"]))
    if cur_first in removed:
        first = _path_seek(ctx, path, "first")
    else:
        first = cur_first if added_first is None else min(cur_first,
                                                          added_first)
    if cur_last in removed:
        last = _path_seek(ctx, path, "last")
    else:
        last = cur_last if added_last is None else max(cur_last, added_last)
    return first, last


def _project_member(path: str, session: str, has_file: int) -> str:
    """The session identity the Projects walk counts: the file row's
    session id, else the full source path (an orphan, or a file row without
    a session id), so two such paths sharing a filename stay two."""
    return session if int(has_file) == 1 else path


def _project_scope(project: "str | None", slot: int) -> str:
    return f"{_unknown(project)}{_SEP}{rm.slot_scope(slot)}"


def _project_rollup_key(account: str, slot: int, model: str, speed: str,
                        project: "str | None", path_absolute: int) -> tuple:
    return (rm.CLAUDE_PROJECT_ROLLUP, account, int(slot), model, speed,
            _unknown(project), int(path_absolute))


def _witness_scope(pkey: tuple) -> str:
    _provider, account, slot, model, speed, project, path_abs = pkey
    return rm.project_witness_scope(account, slot, model, speed, project,
                                    path_abs)


def _move_witnesses(ctx: Ctx, path: str, old_scope: "str | None",
                    old: "tuple | None", new_scope: "str | None",
                    new: "tuple | None") -> None:
    """Move one contribution group's project witness members from its
    ``(first, last)`` ``old`` under ``old_scope`` to ``new`` under
    ``new_scope`` (None: absent), writing only the members that change."""
    for index, which in enumerate(("first", "last")):
        before = None if old is None else (old_scope, rm.project_witness_member(
            which, old[index], path))
        after = None if new is None else (new_scope, rm.project_witness_member(
            which, new[index], path))
        if before == after:
            continue
        if before is not None:
            _member(ctx, rm.CLAUDE_PROJECT_WITNESS_KIND, *before, -1)
        if after is not None:
            _member(ctx, rm.CLAUDE_PROJECT_WITNESS_KIND, *after, 1)


def _seek_project(ctx: Ctx, pkey: tuple, which: str
                  ) -> "tuple[int, int] | None":
    """A project rollup row's first/last witness: the least ``F`` (or
    greatest ``L``) witness member of its key, one primary-key seek
    whatever other projects share the Claude rollup key (kernel 7)."""
    tag = "F" if which == "first" else "L"
    order = "ASC" if which == "first" else "DESC"
    if ctx.rows is not None:
        found = ctx.rows.select(
            "accounting_membership", ("member_key",),
            eq=(("generation", ctx.generation),
                ("kind", rm.CLAUDE_PROJECT_WITNESS_KIND),
                ("scope_key", _witness_scope(pkey))),
            extra=(("member_key", ">=", tag),
                   ("member_key", "<", chr(ord(tag) + 1))),
            order=(("member_key", which != "first"),), limit=1)
        return None if not found else rm.project_witness(found[0][0])
    row = ctx.conn.execute(
        "SELECT member_key FROM accounting_membership WHERE generation = ?"
        " AND kind = ? AND scope_key = ? AND member_key >= ?"
        " AND member_key < ? AND v_to IS NULL"
        f" ORDER BY member_key {order} LIMIT 1",
        (ctx.generation, rm.CLAUDE_PROJECT_WITNESS_KIND, _witness_scope(pkey),
         tag, chr(ord(tag) + 1))).fetchone()
    return None if row is None else rm.project_witness(row[0])


def _combine_projects(ctx: Ctx, accs: "Mapping[tuple, Acc]") -> None:
    for pkey, acc in sorted(accs.items()):
        _combine(ctx, ROLLUP, pkey, acc,
                 lambda which, pkey=pkey: _seek_project(ctx, pkey, which))


def _path_group_measures(ctx: Ctx, path: str, *, offset: int = 0,
                         limit: int = -1
                         ) -> "list[tuple[tuple, rm.Measures]]":
    """``((account, slot, model, speed, path_absolute), measures)`` of a
    Claude path's open non-synthetic contribution groups, in primary-key
    order from the ``offset``-th, at most ``limit`` (-1: all)."""
    out = []
    for row in ctx.conn.execute(
            "SELECT account_key, slot, model, speed, path_absolute, v_from, "
            + ", ".join(_MEASURE_COLUMNS)
            + " FROM accounting_contrib WHERE generation = ?"
            " AND provider = 'claude' AND root_key = ? AND path_absolute = ?"
            " AND source_path = ? AND model != ? AND v_to IS NULL"
            " ORDER BY conversation_key, slot, account_key, model, speed"
            " LIMIT ? OFFSET ?",
            (ctx.generation, rm.NOT_APPLICABLE, rm.path_absolute(path), path,
             SYNTHETIC_MODEL, int(limit), int(offset))):
        stored = _stored_from("claude", dict(zip(
            ("v_from", *_MEASURE_COLUMNS), row[5:])))
        out.append((tuple(row[:5]), rm.Measures(
            stored.n, stored.first, stored.last, stored.tokens, stored.money,
            stored.raw, stored.fallback)))
    return out


def _claude_derived(ctx: Ctx, sides: "list[Side]",
                    moved: "Mapping[str, list[tuple]] | None" = None) -> None:
    """``moved``: per path, ``(contribution key, stored before, stored
    after)`` of its non-synthetic groups whose row the batch wrote."""
    moved = moved or {}
    by_path: "dict[str, list[Side]]" = {}
    for side in sides:
        by_path.setdefault(side.key.source_path, []).append(side)
    sessions: "dict[str, Acc]" = {}
    projects: "set[str | None]" = set()
    project_rollup: "dict[tuple, Acc]" = {}
    for path, path_sides in by_path.items():
        current = PATH_STATE.get(ctx, (path,))
        if current is None:
            session, project, has_file = _claude_attribution(ctx.conn, path)
            n_all = n = 0
        else:
            session = current["session_key"]
            project = current["project_path"]
            has_file = int(current["has_file"])
            n_all, n = int(current["n_all"]), int(current["n"])
        for key, before, after in moved.get(path, ()):
            scope = _witness_scope(_project_rollup_key(
                key.account_key, key.slot, key.model, key.speed, project,
                key.path_absolute))
            _move_witnesses(
                ctx, path, scope,
                None if before is None else (before.first, before.last),
                scope, None if after is None else (after.first, after.last))
        acc = Acc()
        for side in path_sides:
            n_all += side.sign
            if side.key.model == SYNTHETIC_MODEL:
                continue
            acc.add(side.measures, side.sign)
            slot = side.key.slot
            project_rollup.setdefault(_project_rollup_key(
                side.key.account_key, slot, side.key.model, side.key.speed,
                project, side.key.path_absolute), Acc()).add(
                    side.measures, side.sign)
            _member(ctx, rm.CLAUDE_PROJECT_SESSION_KIND,
                    _project_scope(project, slot),
                    _project_member(path, session, has_file), side.sign)
            _member(ctx, "claude_model_session",
                    f"{side.key.model}{_SEP}{slot}", session, side.sign)
        n += acc.n
        if n_all <= 0:
            _put_path_state(ctx, path, None, current)
        else:
            first, last = _path_extremes(
                ctx, path, current, n, acc.added_first, acc.added_last,
                acc.removed)
            _put_path_state(ctx, path, {
                "session_key": session, "project_path": project,
                "has_file": has_file, "n_all": n_all, "n": n,
                "first_ts": first[0], "first_id": first[1],
                "last_ts": last[0], "last_id": last[1]}, current)
        if not has_file:
            orphan = ORPHANS.get(ctx, (path,))
            ORPHANS.put(ctx, (path,), None if n_all <= 0 else {"n": n_all},
                        current=orphan)
        if acc.n or acc.removed or acc.added_first is not None:
            sessions.setdefault(session, Acc())
            merged = sessions[session]
            merged.n += acc.n
            for lane, value in acc.tokens.items():
                merged.tokens[lane] = merged.tokens.get(lane, 0) + value
            for lane, value in acc.money.items():
                merged.money[lane] = merged.money.get(lane, ExactSum()) + value
            merged.raw += acc.raw
            merged.fallback += acc.fallback
            merged.removed |= acc.removed
            for name in ("added_first", "added_last"):
                mine = getattr(acc, name)
                theirs = getattr(merged, name)
                if mine is not None:
                    setattr(merged, name, mine if theirs is None else (
                        min(mine, theirs) if name == "added_first"
                        else max(mine, theirs)))
            projects.add(project)
    # After every path state is written, so a witness re-seek sees the
    # attribution of each path the batch introduced.
    _combine_projects(ctx, project_rollup)
    for session, acc in sessions.items():
        _refresh_session(ctx, session, acc)
    for project in projects:
        _refresh_project(ctx, project)
        if project is not None:
            _revise(ctx, "claude_project", project, sides[-1].seq)


def _applied_attribution(state: Mapping[str, Any]) -> tuple:
    return (state["session_key"], state["project_path"],
            int(state["has_file"]))


def _path_group_count(ctx: Ctx, path: str) -> int:
    return int(ctx.conn.execute(
        "SELECT COUNT(*) FROM accounting_contrib WHERE generation = ?"
        " AND provider = 'claude' AND root_key = ? AND path_absolute = ?"
        " AND source_path = ? AND model != ? AND v_to IS NULL",
        (ctx.generation, rm.NOT_APPLICABLE, rm.path_absolute(path), path,
         SYNTHETIC_MODEL)).fetchone()[0])


def reconcile_claude_path(ctx: Ctx, path: str, *, defer: bool = True) -> None:
    """Converge a path's applied attribution to its ``session_files`` row,
    moving its projected contributions between sessions, projects,
    memberships and the orphan set. Idempotent.

    A path with more non-synthetic groups than ``RECONCILE_GROUP_LIMIT`` is
    deferred (``defer``) to a ``claude_path`` scope recomputation whose key
    carries the target attribution and the group count, so every chunk
    moves its groups to the same target (``reconcile_claude_path_chunk``)."""
    current = PATH_STATE.get(ctx, (path,))
    if current is None:
        return
    target = _claude_attribution(ctx.conn, path)
    old = _applied_attribution(current)
    if old == target:
        return
    groups = _path_group_measures(
        ctx, path, limit=RECONCILE_GROUP_LIMIT + 1 if defer else -1)
    if defer and len(groups) > RECONCILE_GROUP_LIMIT:
        ctx.pending.append(owner.ScopeRef("claude_path", json.dumps(
            [path, *target, _path_group_count(ctx, path)])))
        return
    _move_path_groups(ctx, path, old, target, groups)
    _finish_path_move(ctx, path, current, old, target)


def path_scope_bounds(scope_key: str) -> "tuple[int, int]":
    """The id range a ``claude_path`` scope is chunked over: one
    ``owner.PAGE_IDS`` chunk per ``RECONCILE_CHUNK_GROUPS`` groups."""
    total = int(json.loads(scope_key)[4])
    chunks = max(1, -(-total // RECONCILE_CHUNK_GROUPS))
    return 1, chunks * owner.PAGE_IDS


def reconcile_claude_path_chunk(ctx: Ctx, scope_key: str, lo_id: int,
                                hi_id: int) -> None:
    """One chunk of a deferred path reconciliation (§5.5): the chunk
    ``[lo_id, hi_id]`` of ``path_scope_bounds`` moves its
    ``RECONCILE_CHUNK_GROUPS`` groups (in primary-key order) from the
    applied attribution to the key's target; the last chunk moves every
    remaining group and then the path's own rows (its state, the orphan
    set, sessions and project activity). The applied attribution changes
    only in that last chunk, so each chunk reads the same source and
    target; a chunk after convergence changes nothing."""
    path, session, project, has_file, total = json.loads(scope_key)
    target = (session, project, int(has_file))
    current = PATH_STATE.get(ctx, (path,))
    if current is None:
        return
    old = _applied_attribution(current)
    if old == target:
        return
    page, per = owner.PAGE_IDS, RECONCILE_CHUNK_GROUPS
    chunks = max(1, -(-int(total) // per))
    first, last = (int(lo_id) - 1) // page, (int(hi_id) - 1) // page
    final = last >= chunks - 1
    groups = _path_group_measures(
        ctx, path, offset=first * per,
        limit=-1 if final else (last - first + 1) * per)
    _move_path_groups(ctx, path, old, target, groups)
    if final:
        _finish_path_move(ctx, path, current, old, target)


def _move_path_groups(ctx: Ctx, path: str, old: tuple, new: tuple,
                      groups: "Sequence[tuple[tuple, rm.Measures]]") -> None:
    """Move ``groups`` (``_path_group_measures`` rows) of a path from the
    ``old`` to the ``new`` attribution: their project session and model
    session memberships, their project witness members and their project
    rollup rows."""
    old_session, old_project, old_has_file = old
    session, project, has_file = new
    old_member = _project_member(path, old_session, old_has_file)
    member = _project_member(path, session, has_file)
    project_moves = _unknown(old_project) != _unknown(project)
    moved: "dict[tuple, Acc]" = {}
    for (account, slot, model, speed, pabs), m in groups:
        if old_project != project or old_member != member:
            _member(ctx, rm.CLAUDE_PROJECT_SESSION_KIND,
                    _project_scope(old_project, slot), old_member, -m.count)
            _member(ctx, rm.CLAUDE_PROJECT_SESSION_KIND,
                    _project_scope(project, slot), member, m.count)
        if old_session != session:
            _member(ctx, "claude_model_session", f"{model}{_SEP}{slot}",
                    old_session, -m.count)
            _member(ctx, "claude_model_session", f"{model}{_SEP}{slot}",
                    session, m.count)
        if project_moves:
            leave = _project_rollup_key(account, slot, model, speed,
                                        old_project, pabs)
            enter = _project_rollup_key(account, slot, model, speed, project,
                                        pabs)
            # The witnesses move first, so the re-seek of a row the group
            # leaves already finds the members of the groups it keeps.
            _move_witnesses(ctx, path, _witness_scope(leave),
                            (m.first, m.last), _witness_scope(enter),
                            (m.first, m.last))
            moved.setdefault(leave, Acc()).add(m, -1)
            moved.setdefault(enter, Acc()).add(m, 1)
    _combine_projects(ctx, moved)
    # #862 T14: an attribution move rewrites project rollups and session
    # memberships of past slots without touching an entry, so no
    # ``account_day`` revision moves; this one certifies the readers'
    # closed-window memo of the project intervals.
    if groups:
        _revise(ctx, "claude_attribution", "", ctx.seq)


def _finish_path_move(ctx: Ctx, path: str, current: Mapping[str, Any],
                      old: tuple, new: tuple) -> None:
    """The path's own rows once its groups moved: its applied attribution,
    the orphan set, the sessions it leaves and joins, and the activity and
    revisions of both projects."""
    old_session, old_project, old_has_file = old
    session, project, has_file = new
    state = dict(current)
    state.pop("v_from", None)
    state.update(session_key=session, project_path=project, has_file=has_file)
    _put_path_state(ctx, path, state, current)
    if bool(old_has_file) != bool(has_file):
        orphan = ORPHANS.get(ctx, (path,))
        ORPHANS.put(ctx, (path,), None if has_file else {
            "n": int(current["n_all"])}, current=orphan)
    if old_session != session and int(current["n"]) > 0:
        moved = _path_measures(ctx, path)
        out = Acc(n=-moved.n,
                  tokens={k: -v for k, v in moved.tokens.items()},
                  money={k: ExactSum() - v for k, v in moved.money.items()},
                  raw=-moved.raw, fallback=-moved.fallback,
                  removed={moved.added_first, moved.added_last})
        _refresh_session(ctx, old_session, out)
        moved.removed = set()
        _refresh_session(ctx, session, moved)
    else:
        _refresh_session(ctx, session, None)
    for name in {old_project, project}:
        _refresh_project(ctx, name)
        if name is not None:
            _revise(ctx, "claude_project", name, ctx.seq)


def regroup_claude_buckets(conn, generation: int,
                           project_paths: Iterable[str], *,
                           version_at: "int | None" = None,
                           seq: "int | None" = None) -> int:
    """Move ``claude_project_activity`` rows to the buckets the project-
    identity sweep now records in ``claude_path_bucket`` (inside the caller's
    transaction). Returns the rows written."""
    ctx = Ctx(conn, "claude", version_at, generation=generation, seq=seq)
    for project in sorted(set(project_paths)):
        existing = conn.execute(
            "SELECT bucket_path, v_from, first_ts_us, last_ts_us"
            " FROM claude_project_activity WHERE generation = ?"
            " AND project_path = ? AND v_to IS NULL",
            (generation, project)).fetchone()
        if existing is None:
            continue
        bucket = _bucket(conn, project)
        if bucket == existing[0]:
            continue
        PROJECT_ACTIVITY.put(ctx, (existing[0], project), None,
                             current={"v_from": existing[1]})
        PROJECT_ACTIVITY.put(ctx, (bucket, project), {
            "first_ts_us": existing[2], "last_ts_us": existing[3]},
            current=None)
        _revise(ctx, "claude_project", project, seq)
    return ctx.rows_written


# ── Codex derived projections ───────────────────────────────────────────────

def _identity_prefix(root: str, path: str) -> tuple:
    return (root, rm.path_absolute(path), path)


def _identity_seek(ctx: Ctx, root: str, conversation: str, path: str,
                   which: str) -> "tuple[int, int] | None":
    columns = ("first_ts", "first_id") if which == "first" else (
        "last_ts", "last_id")
    order = "ASC" if which == "first" else "DESC"
    conv_clause = " AND conversation_key = ?" if conversation is not None \
        else ""
    args = [ctx.generation, *_identity_prefix(root, path)]
    if conversation is not None:
        args.append(conversation)
    if ctx.rows is not None:
        eq = [("generation", ctx.generation), ("provider", "codex"),
              *zip(("root_key", "path_absolute", "source_path"),
                   _identity_prefix(root, path))]
        if conversation is not None:
            eq.append(("conversation_key", conversation))
        return _first_pair(ctx.rows.select(
            "accounting_contrib", columns, eq=tuple(eq),
            order=_pair_order(columns, which), limit=1))
    row = ctx.conn.execute(
        f"SELECT {columns[0]}, {columns[1]} FROM accounting_contrib"
        " WHERE generation = ? AND provider = 'codex' AND root_key = ?"
        f" AND path_absolute = ? AND source_path = ?{conv_clause}"
        " AND v_to IS NULL"
        f" ORDER BY {columns[0]} {order}, {columns[1]} {order} LIMIT 1",
        args).fetchone()
    return None if row is None else (int(row[0]), int(row[1]))


def _identity_eq(ctx: Ctx, root: str, path: str) -> tuple:
    return (("generation", ctx.generation), ("provider", "codex"),
            *zip(("root_key", "path_absolute", "source_path"),
                 _identity_prefix(root, path)))


def _identity_slots(ctx: Ctx, root: str, conversation: str, path: str
                    ) -> "dict[int, int]":
    out: "dict[int, int]" = {}
    if ctx.rows is not None:
        for slot, n in ctx.rows.select(
                "accounting_contrib", ("slot", "n"),
                eq=(*_identity_eq(ctx, root, path),
                    ("conversation_key", conversation))):
            out[int(slot)] = out.get(int(slot), 0) + int(n)
        return out
    for slot, n in ctx.conn.execute(
            "SELECT slot, n FROM accounting_contrib WHERE generation = ?"
            " AND provider = 'codex' AND root_key = ? AND path_absolute = ?"
            " AND source_path = ? AND conversation_key = ? AND v_to IS NULL",
            (ctx.generation, *_identity_prefix(root, path), conversation)):
        out[int(slot)] = out.get(int(slot), 0) + int(n)
    return out


def _path_conversations(ctx: Ctx, root: str, path: str) -> "list[str]":
    if ctx.rows is not None:
        return sorted({row[0] for row in ctx.rows.select(
            "accounting_contrib", ("conversation_key",),
            eq=_identity_eq(ctx, root, path))})
    return sorted({row[0] for row in ctx.conn.execute(
        "SELECT conversation_key FROM accounting_contrib WHERE generation = ?"
        " AND provider = 'codex' AND root_key = ? AND path_absolute = ?"
        " AND source_path = ? AND v_to IS NULL",
        (ctx.generation, *_identity_prefix(root, path)))})


def _decode_thread(row) -> Any:
    from _lib_codex_metadata import decode_codex_project_metadata
    return decode_codex_project_metadata(row[0], row[1])


def _thread_aliases(ctx: Ctx, root: str, native: str) -> "list[tuple]":
    """The alias threads of ``(root, native)``: ``(order key, conversation,
    rowid, cwd blob, git blob)``, best first in the qualification order."""
    from _cctally_source_analytics import _alias_winner_sort_key
    out = []
    if ctx.rows is not None:
        members = ctx.rows.select(
            "accounting_membership", ("member_key",),
            eq=(("generation", ctx.generation), ("kind", "codex_thread_alias"),
                ("scope_key", f"{root}{_SEP}{native}")),
            extra=(("n", ">", 0),))
    else:
        members = ctx.conn.execute(
            "SELECT member_key FROM accounting_membership WHERE generation = ?"
            " AND kind = 'codex_thread_alias' AND scope_key = ? AND n > 0"
            " AND v_to IS NULL", (ctx.generation, f"{root}{_SEP}{native}"))
    for (conversation,) in members:
        row = ctx.conn.execute(
            "SELECT last_seen_utc, rowid, CAST(cwd AS BLOB),"
            " CAST(git_json AS BLOB) FROM codex_conversation_threads"
            " WHERE conversation_key = ? AND source_root_key = ?"
            " AND native_thread_id = ?", (conversation, root, native)
        ).fetchone()
        if row is None:
            continue
        key = _alias_winner_sort_key(row[0], conversation)
        out.append((key, conversation, int(row[1]), row[2], row[3]))
    # Best first: the largest order key, then the smallest row id.
    out.sort(key=lambda item: (_Neg(item[0]), item[2]))
    return out


class _Neg:
    """Inverts an ordering key (sort descending inside an ascending sort)."""

    __slots__ = ("value",)

    def __init__(self, value):
        self.value = value

    def __lt__(self, other):
        return other.value < self.value

    def __eq__(self, other):
        return self.value == other.value


def _inherited(ctx: Ctx, root: str, path: str):
    """The path's inherited metadata (its file alias's qualification
    winner), as ``load_codex_thread_metadata_inventory`` decides it."""
    if not root or not path:
        return None
    row = ctx.conn.execute(
        "SELECT last_native_thread_id FROM codex_session_files"
        " WHERE path = ? AND source_root_key = ?", (path, root)).fetchone()
    if row is None or row[0] is None or str(row[0]) == "":
        return None
    aliases = _thread_aliases(ctx, root, str(row[0]))
    if not aliases:
        return None
    _key, _conv, _rowid, cwd, git = aliases[0]
    return _decode_thread((cwd, git))


def classify_identity(ctx: Ctx, root: str, conversation: str, path: str
                      ) -> "tuple[str, str | None, str | None, str]":
    """``(health class, project key, project label, label inputs JSON)`` of
    one accounting identity, decided as ``_codex_identity_map`` decides it."""
    from _cctally_cache import _codex_conversation_project_attribution
    from _lib_codex_metadata import codex_metadata_is_malformed
    root_text = "" if root == rm.UNKNOWN else root
    conv_text = "" if conversation == rm.UNKNOWN else conversation
    direct = None
    if root_text and conv_text:
        row = ctx.conn.execute(
            "SELECT CAST(cwd AS BLOB), CAST(git_json AS BLOB)"
            " FROM codex_conversation_threads WHERE conversation_key = ?"
            " AND source_root_key = ?", (conv_text, root_text)).fetchone()
        direct = None if row is None else _decode_thread(row)
    inherited = _inherited(ctx, root_text, path)
    if not conv_text or (direct is None and inherited is None):
        return "missing", None, None, json.dumps({"label": None})
    if codex_metadata_is_malformed(direct if conv_text else None, inherited):
        return "malformed", None, None, json.dumps({"label": None})
    cwd = (direct.cwd if direct is not None else None) or (
        inherited.cwd if inherited is not None else None)
    git = (direct.git_json if direct is not None else None) or (
        inherited.git_json if inherited is not None else None)
    project_key, label = _codex_conversation_project_attribution(
        root_text, cwd, git)
    inputs = json.dumps({"label": label, "cwd": cwd, "git_json": git},
                        sort_keys=True)
    if project_key is None:
        return "missing", None, None, inputs
    if direct is None:
        health = "inherited"
    elif (not direct.cwd and cwd) or (not direct.git_json and git):
        health = "partial"
    else:
        health = "healthy"
    return health, project_key, label, inputs


def _identity_member(ctx: Ctx, project: "str | None", root: str,
                     conversation: str, path: str, slot: int,
                     delta: int) -> None:
    if project is None or project == rm.UNKNOWN:
        return
    _member(ctx, "codex_project_conversation",
            f"{root}{_SEP}{project}{_SEP}{slot}", conversation, delta)
    _member(ctx, "codex_project_session", f"{project}{_SEP}{slot}",
            f"{root}{_SEP}{path}", delta)


def reconcile_codex_identity(ctx: Ctx, root: str, conversation: str,
                             path: str, *, defer: bool = True) -> None:
    """Converge one identity's metadata row (and its project memberships) to
    the current thread and alias rows. Idempotent."""
    current = METADATA.get(ctx, (root, conversation, path))
    first = _identity_seek(ctx, root, conversation, path, "first")
    if first is None:
        if current is not None:
            METADATA.put(ctx, (root, conversation, path), None,
                         current=current)
        return
    last = _identity_seek(ctx, root, conversation, path, "last")
    health, project, _label, inputs = classify_identity(
        ctx, root, conversation, path)
    project_key = _unknown(project)
    values = {"health_class": health, "project_key": project_key,
              "label_inputs": inputs.encode("utf-8"),
              "first_ts_us": first[0], "last_ts_us": last[0]}
    if current is not None:
        same = all((bytes(current[k]) if k == "label_inputs" else current[k])
                   == values[k] for k in values)
        if same:
            return
        old_project = current["project_key"]
    else:
        old_project = None
    if (current is None or old_project != project_key):
        slots = _identity_slots(ctx, root, conversation, path)
        if defer and len(slots) > CODEX_RECONCILE_SLOT_LIMIT:
            # The key fixes the target, so every chunk moves its slots to
            # the same attribution (``reconcile_codex_identity_chunk``).
            ctx.pending.append(owner.ScopeRef("codex_identity", json.dumps(
                [root, conversation, path, health, project_key, inputs,
                 len(slots)])))
            return
        _move_identity_slots(ctx, current, project_key, root, conversation,
                             path, sorted(slots.items()))
    METADATA.put(ctx, (root, conversation, path), values, current=current)
    _revise(ctx, "codex_metadata", f"{root}{_SEP}{conversation}", ctx.seq)


def _move_identity_slots(ctx: Ctx, current: "Mapping[str, Any] | None",
                         project_key: str, root: str, conversation: str,
                         path: str,
                         slots: "Sequence[tuple[int, int]]") -> None:
    """Move ``slots`` (``(slot, n)``) of an identity's project memberships
    from its applied project (``current``'s, none for a new identity) to
    ``project_key``."""
    for slot, n in slots:
        if current is not None:
            _identity_member(ctx, current["project_key"], root, conversation,
                             path, slot, -n)
        _identity_member(ctx, project_key, root, conversation, path, slot, n)


def _identity_slot_page(ctx: Ctx, root: str, conversation: str, path: str,
                        *, offset: int, limit: int
                        ) -> "list[tuple[int, int]]":
    """``(slot, n)`` of an identity's open contributions in slot order,
    from the ``offset``-th slot, at most ``limit`` (-1: all)."""
    return [(int(slot), int(n)) for slot, n in ctx.conn.execute(
        "SELECT slot, SUM(n) FROM accounting_contrib WHERE generation = ?"
        " AND provider = 'codex' AND root_key = ? AND path_absolute = ?"
        " AND source_path = ? AND conversation_key = ? AND v_to IS NULL"
        " GROUP BY slot ORDER BY slot LIMIT ? OFFSET ?",
        (ctx.generation, *_identity_prefix(root, path), conversation,
         int(limit), int(offset)))]


def identity_scope_bounds(scope_key: str) -> "tuple[int, int]":
    """The id range a ``codex_identity`` scope is chunked over: one
    ``owner.PAGE_IDS`` chunk per ``CODEX_RECONCILE_CHUNK_SLOTS`` slots (a
    key without a slot count, written before the chunking, is one chunk)."""
    key = json.loads(scope_key)
    if len(key) < 7:
        return 1, 1
    chunks = max(1, -(-int(key[6]) // CODEX_RECONCILE_CHUNK_SLOTS))
    return 1, chunks * owner.PAGE_IDS


def reconcile_codex_identity_chunk(ctx: Ctx, scope_key: str, lo_id: int,
                                   hi_id: int) -> None:
    """One chunk of a deferred identity reconciliation (§5.5): the chunk
    ``[lo_id, hi_id]`` of ``identity_scope_bounds`` moves its
    ``CODEX_RECONCILE_CHUNK_SLOTS`` slots (in slot order) from the applied
    project to the key's target; the last chunk moves every remaining slot
    and then writes the identity's metadata row and revision. The applied
    metadata changes only in that last chunk, so each chunk reads the same
    source and target; a chunk after convergence changes nothing."""
    key = json.loads(scope_key)
    root, conversation, path = key[:3]
    if len(key) < 7:
        reconcile_codex_identity(ctx, root, conversation, path, defer=False)
        return
    health, project_key, inputs, total = key[3:7]
    current = METADATA.get(ctx, (root, conversation, path))
    if current is not None and current["project_key"] == project_key:
        return
    page, per = owner.PAGE_IDS, CODEX_RECONCILE_CHUNK_SLOTS
    chunks = max(1, -(-int(total) // per))
    first, last = (int(lo_id) - 1) // page, (int(hi_id) - 1) // page
    final = last >= chunks - 1
    _move_identity_slots(ctx, current, project_key, root, conversation, path,
                         _identity_slot_page(
                             ctx, root, conversation, path,
                             offset=first * per,
                             limit=-1 if final else (last - first + 1) * per))
    if not final:
        return
    first_witness = _identity_seek(ctx, root, conversation, path, "first")
    if first_witness is None:
        if current is not None:
            METADATA.put(ctx, (root, conversation, path), None,
                         current=current)
        return
    last_witness = _identity_seek(ctx, root, conversation, path, "last")
    METADATA.put(ctx, (root, conversation, path), {
        "health_class": health, "project_key": project_key,
        "label_inputs": str(inputs).encode("utf-8"),
        "first_ts_us": first_witness[0], "last_ts_us": last_witness[0]},
        current=current)
    _revise(ctx, "codex_metadata", f"{root}{_SEP}{conversation}", ctx.seq)


def _session_refresh(ctx: Ctx, root: str, path: str, acc: Acc,
                     last_rows: "Mapping[tuple[int, int], Mapping]") -> None:
    """Apply ``acc`` to a rollout's session row; its native session id and
    conversation key are those of its last witness entry (from this batch's
    images when the witness arrived in it, else the base row)."""
    def reseek(which):
        return _identity_seek(ctx, root, None, path, which)

    def extra(current, _first, last):
        if current is not None and current.last == last:
            return dict(current.extra)
        row = last_rows.get(last)
        if row is None:
            base = ctx.conn.execute(
                "SELECT session_id, conversation_key FROM codex_session_entries"
                " WHERE id = ?", (last[1],)).fetchone()
            row = ({} if base is None else
                   {"session_id": base[0], "conversation_key": base[1]})
        return {"native_session_id": row.get("session_id"),
                "conversation_key": row.get("conversation_key"),
                "last_activity": last[0]}

    _combine(ctx, CODEX_SESSION, (root, path), acc, reseek,
             extra_names=("native_session_id", "conversation_key",
                          "last_activity"), extra_fn=extra)


def _codex_derived(ctx: Ctx, sides: "list[Side]") -> None:
    sessions: "dict[tuple[str, str], Acc]" = {}
    identities: "dict[tuple[str, str, str], list[Side]]" = {}
    for side in sides:
        key = side.key
        sessions.setdefault((key.root_key, key.source_path), Acc()).add(
            side.measures, side.sign)
        identities.setdefault(
            (key.root_key, key.conversation_key, key.source_path), []
        ).append(side)
    last_rows = {side.measures.last: side.row for side in sides
                 if side.sign > 0}
    for (root, path), acc in sessions.items():
        _session_refresh(ctx, root, path, acc, last_rows)
    for (root, conversation, path), id_sides in identities.items():
        current = METADATA.get(ctx, (root, conversation, path))
        if current is None:
            reconcile_codex_identity(ctx, root, conversation, path,
                                     defer=False)
            continue
        project = current["project_key"]
        for side in id_sides:
            _identity_member(ctx, project, root, conversation, path,
                             side.key.slot, side.sign)
        first = _identity_seek(ctx, root, conversation, path, "first")
        if first is None:
            METADATA.put(ctx, (root, conversation, path), None,
                         current=current)
            continue
        last = _identity_seek(ctx, root, conversation, path, "last")
        if (int(current["first_ts_us"]), int(current["last_ts_us"])) != (
                first[0], last[0]):
            values = {k: current[k] for k in METADATA.values}
            values.update(first_ts_us=first[0], last_ts_us=last[0])
            METADATA.put(ctx, (root, conversation, path), values,
                         current=current)
    for side in sides:
        _adjust_crossings(ctx, side)


def reconcile_alias_winner(ctx: Ctx, root: str, native: str) -> bool:
    """Recompute ``(root, native)``'s two thread winners and file winner;
    a row exists only while more than one thread or file alias does.
    Returns whether the stored winners changed."""
    from _cctally_cache import _codex_conversation_project_attribution
    from _cctally_source_analytics import _sqlite_order_key
    if not root or not native:
        return False
    current = ALIAS_WINNER.get(ctx, (root, native))
    threads = _thread_aliases(ctx, root, native)
    files = list(ctx.conn.execute(
        "SELECT path, last_ingested_at FROM codex_session_files"
        " WHERE source_root_key = ? AND last_native_thread_id = ?",
        (root, native)))
    values = None
    if len(threads) > 1 or len(files) > 1:
        qualification = threads[0][1] if threads else None
        presentation = qualification
        for _key, conversation, _rowid, cwd, git in threads:
            decoded = _decode_thread((cwd, git))
            if decoded.undecodable_fields:
                continue
            project, _label = _codex_conversation_project_attribution(
                root, decoded.cwd, decoded.git_json)
            if project:
                presentation = conversation
                break
        best_file = None
        if files:
            best_file = max(files, key=lambda r: (
                _sqlite_order_key(r[1]), _sqlite_order_key(r[0])))[0]
        values = {"qualification_thread": qualification,
                  "presentation_thread": presentation, "file_path": best_file}
    if current is None and values is None:
        return False
    if current is not None and values is not None and all(
            current[k] == values[k] for k in values):
        return False
    ALIAS_WINNER.put(ctx, (root, native), values, current=current)
    _revise(ctx, "codex_alias", f"{root}{_SEP}{native}", ctx.seq)
    return True


def _paths_of_native(ctx: Ctx, root: str, native: str) -> "list[str]":
    return [row[0] for row in ctx.conn.execute(
        "SELECT path FROM codex_session_files WHERE source_root_key = ?"
        " AND last_native_thread_id = ?", (root, native))]


def _reconcile_path(ctx: Ctx, root: "str | None", path: "str | None") -> None:
    if not root or not path:
        return
    for conversation in _path_conversations(ctx, root, path):
        reconcile_codex_identity(ctx, root, conversation, path)


def _reconcile_native(ctx: Ctx, root: "str | None",
                      native: "str | None") -> None:
    """Winners of ``(root, native)`` and every identity inheriting from it."""
    if not root or not native:
        return
    reconcile_alias_winner(ctx, root, native)
    for path in _paths_of_native(ctx, root, native):
        _reconcile_path(ctx, root, path)


def _direct_identities(ctx: Ctx, root: "str | None",
                       conversation: "str | None") -> None:
    if not root or not conversation:
        return
    for (path,) in ctx.conn.execute(
            "SELECT source_path FROM codex_metadata_class WHERE generation = ?"
            " AND root_key = ? AND conversation_key = ? AND v_to IS NULL",
            (ctx.generation, root, conversation)).fetchall():
        reconcile_codex_identity(ctx, root, conversation, path)


# ── retired roots and cursor facts ──────────────────────────────────────────

def _basename(path: str) -> str:
    return str(path).rsplit("/", 1)[-1]


def _retired_roots(ctx: Ctx) -> "set[str]":
    return {row[0] for row in ctx.conn.execute(
        "SELECT scope_key FROM read_model_scope_revisions"
        " WHERE generation = ? AND scope_kind = 'codex_retired_root'"
        " AND v_to IS NULL", (ctx.generation,))}


def _has_retired_copy(ctx: Ctx, base: str) -> bool:
    return ctx.conn.execute(
        "SELECT 1 FROM codex_retired_copies WHERE generation = ?"
        " AND basename = ? LIMIT 1", (ctx.generation, base)).fetchone() \
        is not None


#: A basename whose first retired copy arrived and whose current copies'
#: facts are not filed yet (``read_model_scope_revisions``; ``last_seq`` is
#: the event's). Its backfill is one paged pass over the cursors that the
#: owner's root-configuration step runs (``rebuild_root_configuration``'s
#: ``backfill`` phase), never a scan inside the applier's transaction.
BACKFILL_KIND = "codex_basename_backfill"


def _pending_backfills(conn, generation: int) -> "dict[str, int]":
    return {str(key): int(seq) for key, seq in conn.execute(
        "SELECT scope_key, last_seq FROM read_model_scope_revisions"
        " WHERE generation = ? AND scope_kind = ? AND v_to IS NULL",
        (generation, BACKFILL_KIND))}


def _refresh_cursor(ctx: Ctx, path: str, retired: "set[str]") -> None:
    """Keep ``path``'s retired-copy or cursor-fact row current (in place:
    the 054 cursor trigger maintains these rows in place too), and keep its
    basename's facts complete: the basename's first retired copy leaves a
    backfill of every current copy's fact to the owner's paged step (the
    configuration reads incomplete until it is filed), and its last retired
    copy leaving drops them."""
    conn = ctx.conn
    base = _basename(path)
    row = conn.execute(
        "SELECT source_root_key, last_byte_offset FROM codex_session_files"
        " WHERE path = ?", (path,)).fetchone()
    conn.execute("DELETE FROM codex_retired_copies WHERE generation = ?"
                 " AND basename = ? AND path = ?", (ctx.generation, base, path))
    conn.execute("DELETE FROM codex_cursor_facts WHERE generation = ?"
                 " AND basename = ? AND path = ?", (ctx.generation, base, path))
    ctx.rows_written += 2
    remaining = _has_retired_copy(ctx, base)
    root = None if row is None else row[0]
    if row is not None and root in retired:
        conn.execute(
            "INSERT INTO codex_retired_copies (generation, basename, path,"
            " root_key, last_byte_offset, v_from) VALUES (?, ?, ?, ?, ?, ?)",
            (ctx.generation, base, path, root, int(row[1] or 0),
             ctx.new_v_from()))
        ctx.rows_written += 1
        if not remaining:
            REVISIONS.put(ctx, (BACKFILL_KIND, base),
                          {"last_seq": int(ctx.seq or 0)})
            conn.execute(
                "DELETE FROM read_model_scope_revisions WHERE generation = ?"
                " AND scope_kind = ? AND scope_key = ?",
                (ctx.generation, *ROOT_CONFIG_MARKER))
            ctx.rows_written += 2
    elif not remaining:
        conn.execute("DELETE FROM codex_cursor_facts WHERE generation = ?"
                     " AND basename = ?", (ctx.generation, base))
        ctx.rows_written += 1
    elif row is not None:
        conn.execute(
            "INSERT INTO codex_cursor_facts (generation, basename, path,"
            " root_key, last_byte_offset, v_from) VALUES (?, ?, ?, ?, ?, ?)",
            (ctx.generation, base, path, root, int(row[1] or 0),
             ctx.new_v_from()))
        ctx.rows_written += 1
    _revise(ctx, "codex_cursor_facts", base, ctx.seq)


#: The completion marker of a generation's root-configuration facts
#: (``read_model_scope_revisions``): present only once every page of the
#: configuration the ``codex_retired_root`` rows name has been filed.
ROOT_CONFIG_MARKER = ("codex_root_config", "complete")


def root_configuration_state(conn, generation: int
                             ) -> "tuple[frozenset[str], bool]":
    """The retired root set a generation's facts were built for, and
    whether that build completed."""
    rows = conn.execute(
        "SELECT scope_kind, scope_key FROM read_model_scope_revisions"
        " WHERE generation = ? AND scope_kind IN ('codex_retired_root', ?)"
        " AND v_to IS NULL", (generation, ROOT_CONFIG_MARKER[0])).fetchall()
    retired = frozenset(key for kind, key in rows
                        if kind == "codex_retired_root")
    return retired, (ROOT_CONFIG_MARKER[0], ROOT_CONFIG_MARKER[1]) in {
        (kind, key) for kind, key in rows}


def rebuild_root_configuration(conn, generation: int,
                               retired_root_keys: Iterable[str], *,
                               after: "str | None" = None, limit: int = 512,
                               seq: "int | None" = None) -> "str | None":
    """One bounded page of the per-configuration cursor facts (§5.4).

    The first page (``after=None``) records the retired root set as
    ``codex_retired_root`` revisions, clears the completion marker and
    starts clearing the generation's facts, ``limit`` rows a page; each page
    then files up to ``limit`` cursors (path order) as a retired copy (its
    root is retired) or, once every retired copy is filed, as a cursor fact
    of a basename that has one. When the stored retired set already is
    ``retired_root_keys`` and only new retired basenames' backfills are
    pending (``BACKFILL_KIND``), the pages instead pass once over the
    cursors filing those basenames' facts. Returns the cursor to resume
    after, or None when done, the last page recording
    ``ROOT_CONFIG_MARKER``. Runs in the caller's transaction."""
    ctx = Ctx(conn, "codex", None, generation=generation, seq=seq)
    retired = {str(key) for key in retired_root_keys}
    if after is None:
        stored, _complete = root_configuration_state(conn, generation)
        pending = _pending_backfills(conn, generation)
        if pending and stored == frozenset(retired):
            after = f"backfill{_SEP}{_SEP}{max(pending.values())}"
        else:
            conn.execute("DELETE FROM read_model_scope_revisions"
                         " WHERE generation = ? AND scope_kind IN"
                         " ('codex_retired_root', ?, ?)",
                         (generation, ROOT_CONFIG_MARKER[0], BACKFILL_KIND))
            for key in sorted(retired):
                REVISIONS.put(ctx, ("codex_retired_root", key),
                              {"last_seq": int(seq or 0)}, current=None)
            after = f"clear{_SEP}"
    phase, _, cursor = after.partition(_SEP)
    if phase == "clear":
        left = limit
        for statement in (
                "DELETE FROM codex_retired_copies WHERE generation = ? AND"
                " (basename, path) IN (SELECT basename, path FROM"
                " codex_retired_copies WHERE generation = ? LIMIT ?)",
                "DELETE FROM codex_cursor_facts WHERE generation = ? AND"
                " (basename, path) IN (SELECT basename, path FROM"
                " codex_cursor_facts WHERE generation = ? LIMIT ?)"):
            left -= conn.execute(
                statement, (generation, generation, left)).rowcount
            if left <= 0:
                return f"clear{_SEP}"
        after, phase, cursor = "", "", ""
    if phase == "backfill":
        return _backfill_page(ctx, generation, retired, cursor, limit, seq)
    if phase != "facts":
        marks = ",".join("?" for _ in retired)
        rows = conn.execute(
            "SELECT path, source_root_key, last_byte_offset"
            " FROM codex_session_files WHERE path > ?"
            + (f" AND source_root_key IN ({marks})" if retired else " AND 0")
            + " ORDER BY path LIMIT ?",
            (cursor, *sorted(retired), limit)).fetchall()
        for path, root, offset in rows:
            conn.execute(
                "INSERT OR REPLACE INTO codex_retired_copies (generation,"
                " basename, path, root_key, last_byte_offset, v_from)"
                " VALUES (?, ?, ?, ?, ?, 0)",
                (generation, _basename(path), path, root, int(offset or 0)))
        if len(rows) == limit:
            return f"retired{_SEP}{rows[-1][0]}"
        return f"facts{_SEP}"
    rows = conn.execute(
        "SELECT path, source_root_key, last_byte_offset FROM"
        " codex_session_files WHERE path > ? ORDER BY path LIMIT ?",
        (cursor, limit)).fetchall()
    for path, root, offset in rows:
        if root in retired:
            continue
        if conn.execute("SELECT 1 FROM codex_retired_copies"
                        " WHERE generation = ? AND basename = ? LIMIT 1",
                        (generation, _basename(path))).fetchone():
            conn.execute(
                "INSERT OR REPLACE INTO codex_cursor_facts (generation,"
                " basename, path, root_key, last_byte_offset, v_from)"
                " VALUES (?, ?, ?, ?, ?, 0)",
                (generation, _basename(path), path, root, int(offset or 0)))
    if len(rows) == limit:
        return f"facts{_SEP}{rows[-1][0]}"
    REVISIONS.put(ctx, ROOT_CONFIG_MARKER, {"last_seq": int(seq or 0)},
                  current=None)
    return None


def _backfill_page(ctx: Ctx, generation: int, retired: "set[str]",
                   token: str, limit: int, seq: "int | None"
                   ) -> "str | None":
    """One page of the pending basenames' backfill: up to ``limit`` cursors
    (path order) after the token's cursor, each filed as a cursor fact when
    its basename is pending (as of the pass's first page: a basename that
    became pending later starts its own pass), its root is not retired and
    the basename still has a retired copy."""
    conn = ctx.conn
    cursor, _, bound_text = token.partition(_SEP)
    bound = int(bound_text or 0)
    pending = {base for base, at in _pending_backfills(conn,
                                                       generation).items()
               if at <= bound}
    rows = conn.execute(
        "SELECT path, source_root_key, last_byte_offset FROM"
        " codex_session_files WHERE path > ? ORDER BY path LIMIT ?",
        (cursor, limit)).fetchall()
    for path, root, offset in rows:
        base = _basename(path)
        if base not in pending or root in retired:
            continue
        if conn.execute("SELECT 1 FROM codex_retired_copies"
                        " WHERE generation = ? AND basename = ? LIMIT 1",
                        (generation, base)).fetchone():
            conn.execute(
                "INSERT OR REPLACE INTO codex_cursor_facts (generation,"
                " basename, path, root_key, last_byte_offset, v_from)"
                " VALUES (?, ?, ?, ?, ?, 0)",
                (generation, base, path, root, int(offset or 0)))
    if len(rows) == limit:
        return f"backfill{_SEP}{rows[-1][0]}{_SEP}{bound}"
    conn.execute("DELETE FROM read_model_scope_revisions WHERE generation = ?"
                 " AND scope_kind = ? AND last_seq <= ?",
                 (generation, BACKFILL_KIND, bound))
    later = _pending_backfills(conn, generation)
    if later:
        return f"backfill{_SEP}{_SEP}{max(later.values())}"
    REVISIONS.put(ctx, ROOT_CONFIG_MARKER, {"last_seq": int(seq or 0)},
                  current=None)
    return None


# ── Codex quota crossings (storage and interval primitives) ─────────────────

Tuple3 = "tuple[int, str, int]"


def _crossing_values(end, tokens: Mapping[str, int],
                     money: Mapping[str, ExactSum]) -> "dict[str, Any]":
    # Every Codex lane is kept, zero included, so a marginal adjusted to
    # zero and one computed over an empty interval encode identically. The
    # cache-report saving lanes (kernel 3) have no crossing consumer, so an
    # adjustment applied from an entry's contribution carries none either.
    saved = frozenset(rm.CODEX_CACHE_SAVED_LANES.values())
    money = {lane: money.get(lane, ExactSum())
             for lane in (*rm.CODEX_MONEY_LANES,
                          *(k for k in money if k not in rm.CODEX_MONEY_LANES
                            and k not in saved))}
    return {"end_ts_us": int(end[0]), "end_source_path": str(end[1]),
            "end_line_offset": int(end[2]),
            "input_tokens": store_token(tokens.get("input", 0)),
            "cached_input_tokens": store_token(tokens.get("cached_input", 0)),
            "output_tokens": store_token(tokens.get("output", 0)),
            "reasoning_output_tokens": store_token(
                tokens.get("reasoning_output", 0)),
            "reported_total_tokens": store_token(
                tokens.get("reported_total", 0)),
            "money": rm.encode_lanes(dict(money))}


def _crossing_from(row: Mapping[str, Any]) -> "dict[str, Any]":
    return {
        "end": (int(row["end_ts_us"]), str(row["end_source_path"]),
                int(row["end_line_offset"])),
        "tokens": {"input": load_token(row["input_tokens"]),
                   "cached_input": load_token(row["cached_input_tokens"]),
                   "output": load_token(row["output_tokens"]),
                   "reasoning_output": load_token(
                       row["reasoning_output_tokens"]),
                   "reported_total": load_token(row["reported_total_tokens"])},
        "money": rm.decode_lanes(row["money"]),
    }


def block_crossings(conn, generation: int, block_key: str,
                    partition_key: str, *, at: "int | None" = None
                    ) -> "list[tuple[str, dict]]":
    """A block partition's crossings in ``(end tuple, crossing key)``
    order (the ``OPENING`` row first), as open rows, or as the versions
    visible at ``at``."""
    if at is None:
        visible, args = "v_to IS NULL", ()
    else:
        visible = "v_from <= ? AND (v_to IS NULL OR v_to > ?)"
        args = (at, at)
    cursor = conn.execute(
        "SELECT crossing_key, end_ts_us, end_source_path, end_line_offset,"
        " input_tokens, cached_input_tokens, output_tokens,"
        " reasoning_output_tokens, reported_total_tokens, money"
        " FROM codex_crossing_marginals WHERE generation = ?"
        f" AND block_key = ? AND partition_key = ? AND {visible}"
        " ORDER BY end_ts_us, end_source_path, end_line_offset, crossing_key",
        (generation, block_key, partition_key, *args))
    names = [d[0] for d in cursor.description]
    return [(row[0], _crossing_from(dict(zip(names, row)))) for row in cursor]


def put_crossing(conn, generation: int, block_key: str, partition_key: str,
                 crossing_key: str, end, tokens: Mapping[str, int],
                 money: Mapping[str, ExactSum], *,
                 version_at: "int | None" = None) -> None:
    """Store one crossing's marginal (or the block's ``OPENING`` tuple with
    empty lanes), versioned at ``version_at`` when given. Refuses a crossing
    ending more than ``BLOCK_SPAN_US`` after its block's opening: the entry
    side's seek (``_adjust_crossings``) relies on that bound."""
    if crossing_key != OPENING:
        opening = conn.execute(
            "SELECT end_ts_us FROM codex_crossing_marginals"
            " WHERE generation = ? AND block_key = ? AND partition_key = ?"
            " AND crossing_key = ? AND v_to IS NULL",
            (generation, block_key, partition_key, OPENING)).fetchone()
        if opening is not None and int(end[0]) > int(opening[0]) + \
                BLOCK_SPAN_US:
            raise ValueError(
                f"crossing {crossing_key!r} ends beyond its block's span")
    ctx = Ctx(conn, "codex", version_at, generation=generation)
    CROSSINGS.put(ctx, (block_key, partition_key, crossing_key),
                  _crossing_values(end, tokens, money))


def delete_crossing(conn, generation: int, block_key: str,
                    partition_key: str, crossing_key: str, *,
                    version_at: "int | None" = None) -> None:
    ctx = Ctx(conn, "codex", version_at, generation=generation)
    CROSSINGS.put(ctx, (block_key, partition_key, crossing_key), None)


def interval_marginal(conn, generation: int, root_key: str,
                      account_key: "str | None", lo, hi
                      ) -> "tuple[dict[str, int], dict[str, ExactSum]]":
    """Tokens and exact money of the root's entries with physical tuple in
    ``(lo, hi]`` (``lo=None``: unbounded below) over the open rows, for the
    partition ``account_key`` (None or ``*``: merged; ``unattributed``: NULL
    and the sentinel; else strictly that account, §5.4): complete slots from
    the rollup plus the partial-slot edges through ``codex_entry_order``'s
    root-wide or account-qualified time index with the exact tuple test."""
    import _cctally_read_model_query as query
    partition = MERGED if account_key is None else account_key
    return query.crossing_interval(conn, generation, root_key, partition,
                                   lo, hi, pricing=_pricing())


def _accounts(ctx: Ctx) -> "list[str]":
    """The Codex account keys present in the rollup (a skip-scan)."""
    out, last = [], None
    while True:
        row = ctx.conn.execute(
            "SELECT account_key FROM accounting_rollup WHERE generation = ?"
            " AND provider = 'codex'"
            + ("" if last is None else " AND account_key > ?")
            + " ORDER BY account_key LIMIT 1",
            (ctx.generation, *(() if last is None else (last,)))).fetchone()
        if row is None:
            return out
        last = row[0]
        out.append(last)


def _codex_row(conn, entry_id: int) -> "dict[str, Any] | None":
    row = conn.execute(
        f"SELECT id, {', '.join(CODEX_OPERANDS)} FROM codex_session_entries"
        " WHERE id = ?", (entry_id,)).fetchone()
    return None if row is None else dict(zip(("id", *CODEX_OPERANDS), row))


def recompute_crossing(conn, generation: int, block_key: str,
                       partition_key: str, crossing_key: str, *,
                       version_at: "int | None" = None) -> None:
    """Recompute one stored crossing's marginal over ``(previous end, its
    end]`` from complete slots and edges (a ladder change's primitive)."""
    crossings = block_crossings(conn, generation, block_key, partition_key)
    previous = None
    for key, row in crossings:
        if key == crossing_key:
            root = block_key.split(_SEP, 1)[0]
            account = None if partition_key == MERGED else partition_key
            lo = None if previous is None else previous["end"]
            tokens, money = interval_marginal(conn, generation, root, account,
                                              lo, row["end"])
            put_crossing(conn, generation, block_key, partition_key,
                         crossing_key, row["end"], tokens, money,
                         version_at=version_at)
            return
        previous = row
    raise KeyError(crossing_key)


def _adjust_crossings(ctx: Ctx, side: Side) -> None:
    """A Codex entry side adjusts exactly the one stored crossing interval
    of each of its root's blocks (merged and its account partition) whose
    ``(previous end, end]`` contains the entry's physical tuple.

    A canonical block spans at most ``BLOCK_SPAN_US`` from its opening tuple
    (``put_crossing`` refuses an end beyond it), so only blocks whose opening
    lies in ``[t - span, t]`` can contain the entry: they are sought through
    ``idx_codex_crossing_marginals_open``, never by enumerating the root's
    block history (P2-4)."""
    root = side.key.root_key
    prefix = f"{root}{_SEP}"
    physical = (side.ts_us, str(side.row["source_path"]),
                int(side.row["line_offset"]))
    # A NULL stamp and the sentinel are both the ``unattributed`` partition.
    partitions = (MERGED, rm.crossing_partition(side.key.account_key))
    if ctx.rows is not None:
        _adjust_crossings_pending(ctx, side, prefix, physical, partitions)
        return
    openings = sorted(ctx.conn.execute(
        "SELECT block_key, partition_key, end_ts_us, end_source_path,"
        " end_line_offset FROM codex_crossing_marginals"
        " WHERE generation = ? AND crossing_key = ? AND v_to IS NULL"
        " AND end_ts_us >= ? AND end_ts_us <= ?"
        # ``+``: the root's block-key range is a residual filter, so the
        # planner seeks the opening index by time instead of walking the
        # root's every block through the primary key.
        " AND +block_key >= ? AND +block_key < ?",
        (ctx.generation, OPENING, side.ts_us - BLOCK_SPAN_US, side.ts_us,
         prefix, prefix + "\uffff")).fetchall())
    for block, partition, open_ts, open_path, open_offset in openings:
        if partition not in partitions:
            continue
        if not physical > (int(open_ts), str(open_path), int(open_offset)):
            continue
        row = ctx.conn.execute(
            # The ordering columns are selected too (``_refresh_session``).
            "SELECT crossing_key, end_ts_us, end_source_path, end_line_offset"
            " FROM codex_crossing_marginals"
            " WHERE generation = ? AND block_key = ? AND partition_key = ?"
            " AND crossing_key != ? AND v_to IS NULL"
            " AND (end_ts_us > ? OR (end_ts_us = ? AND (end_source_path"
            " > ? OR (end_source_path = ? AND end_line_offset >= ?))))"
            # Crossings sharing one end: the lowest key (percent) takes it.
            " ORDER BY end_ts_us, end_source_path, end_line_offset,"
            " crossing_key LIMIT 1",
            (ctx.generation, block, partition, OPENING, physical[0],
             physical[0], physical[1], physical[1], physical[2])
        ).fetchone()
        if row is None:
            continue
        key = (block, partition, row[0])
        current = CROSSINGS.get(ctx, key)
        stored = _crossing_from(current)
        tokens = dict(stored["tokens"])
        money = dict(stored["money"])
        for lane in tokens:
            tokens[lane] += side.sign * int(side.measures.tokens.get(
                lane, 0))
        for lane, value in side.measures.money.items():
            base = money.get(lane, ExactSum())
            money[lane] = base + value if side.sign > 0 else base - value
        CROSSINGS.put(ctx, key, _crossing_values(stored["end"], tokens,
                                                 money), current=current)


def _adjust_crossings_pending(ctx: Ctx, side: Side, prefix: str,
                              physical: tuple, partitions: tuple) -> None:
    """``_adjust_crossings`` over a direct page's pending map (§1 F3.9
    Q8): the same two seeks, through ``PageRows``."""
    rows = ctx.rows
    lo_block, hi_block = prefix, prefix + "\uffff"
    openings = sorted(rows.select(
        "codex_crossing_marginals",
        ("block_key", "partition_key", "end_ts_us", "end_source_path",
         "end_line_offset"),
        eq=(("generation", ctx.generation), ("crossing_key", OPENING)),
        extra=(("end_ts_us", ">=", side.ts_us - BLOCK_SPAN_US),
               ("end_ts_us", "<=", side.ts_us)),
        where=("+block_key >= ? AND +block_key < ?", (lo_block, hi_block),
               lambda image: lo_block <= image["block_key"] < hi_block)))
    for block, partition, open_ts, open_path, open_offset in openings:
        if partition not in partitions:
            continue
        if not physical > (int(open_ts), str(open_path), int(open_offset)):
            continue

        def at_or_after(image):
            end = (image["end_ts_us"], image["end_source_path"],
                   image["end_line_offset"])
            return None not in end and (
                int(end[0]), str(end[1]), int(end[2])) >= physical

        found = rows.select(
            "codex_crossing_marginals",
            ("crossing_key", "end_ts_us", "end_source_path",
             "end_line_offset"),
            eq=(("generation", ctx.generation), ("block_key", block),
                ("partition_key", partition)),
            extra=(("crossing_key", "!=", OPENING),),
            where=("end_ts_us > ? OR (end_ts_us = ? AND (end_source_path"
                   " > ? OR (end_source_path = ? AND end_line_offset >= ?)))",
                   (physical[0], physical[0], physical[1], physical[1],
                    physical[2]), at_or_after),
            order=(("end_ts_us", False), ("end_source_path", False),
                   ("end_line_offset", False), ("crossing_key", False)),
            limit=1)
        if not found:
            continue
        key = (block, partition, found[0][0])
        current = CROSSINGS.get(ctx, key)
        stored = _crossing_from(current)
        tokens = dict(stored["tokens"])
        money = dict(stored["money"])
        for lane in tokens:
            tokens[lane] += side.sign * int(side.measures.tokens.get(
                lane, 0))
        for lane, value in side.measures.money.items():
            base = money.get(lane, ExactSum())
            money[lane] = base + value if side.sign > 0 else base - value
        CROSSINGS.put(ctx, key, _crossing_values(stored["end"], tokens,
                                                 money), current=current)


def sync_ladder(conn, generation: int, block: "rm.CrossingBlock",
                partition: str) -> int:
    """Bring one block partition's stored ladder to ``block`` (§5.4 H9).

    The stored model is the ``OPENING`` row and one row per crossing in
    ``(end, key)`` order, each holding the marginal of ``(its predecessor's
    end, its end]``. Crossings absent from ``block`` (orphaned) are deleted;
    every crossing that is new, whose end moved, or whose predecessor's end
    changed (an insertion, a removal or a move before it, or a changed
    opening for the first) is recomputed from complete slots and edges;
    every other stored marginal is kept. Inserts are visible at the
    unchanged ``applied_seq``: the ladder applies no feed event, and the
    marginals are read from the projection at that sequence (the caller
    runs only with no versioned application open). Runs in the caller's
    transaction; returns the rows written."""
    if not rm.crossing_representable(block):
        raise ValueError(f"unrepresentable crossing ladder {block.block_key}")
    ctx = Ctx(conn, "codex", None, generation=generation)
    ctx.visible_now = True
    stored = block_crossings(conn, generation, block.block_key, partition)
    stored_end: "dict[str, tuple]" = {}
    stored_pred: "dict[str, tuple | None]" = {}
    previous = None
    for key, row in stored:
        stored_end[key] = tuple(row["end"])
        stored_pred[key] = previous
        previous = tuple(row["end"])
    wanted = {key for key, _end in block.crossings}
    for key in stored_end:
        if key != OPENING and key not in wanted:
            CROSSINGS.put(ctx, (block.block_key, partition, key), None)
    opening = tuple(block.opening)
    if stored_end.get(OPENING) != opening:
        CROSSINGS.put(ctx, (block.block_key, partition, OPENING),
                      _crossing_values(opening, {}, {}))
    previous = opening
    for key, end in block.crossings:
        end = tuple(end)
        if stored_end.get(key) != end or stored_pred.get(key) != previous:
            tokens, money = interval_marginal(
                conn, generation, block.root_key, partition, previous, end)
            CROSSINGS.put(ctx, (block.block_key, partition, key),
                          _crossing_values(end, tokens, money))
        previous = end
    return ctx.rows_written


def expired_ladders_present(conn, generation: int, now_us: int) -> bool:
    """Whether `collect_expired_ladders` would delete anything now: its own
    seek, read-only, outside any transaction."""
    return conn.execute(
        "SELECT 1 FROM codex_crossing_marginals"
        " WHERE generation = ? AND crossing_key = ? AND v_to IS NULL"
        " AND end_ts_us < ? LIMIT 1",
        (generation, OPENING, now_us - BLOCK_SPAN_US)).fetchone() is not None


def collect_expired_ladders(conn, generation: int, now_us: int, *,
                            limit: int) -> int:
    """Delete up to ``limit`` rows of the stored ladders whose block opened
    more than one block span before ``now_us`` (no longer current, so no
    build demands them): one seek of the open ``OPENING`` rows by time, then
    each such block partition's rows. Returns the rows deleted."""
    deleted = 0
    for block_key, partition in conn.execute(
            "SELECT block_key, partition_key FROM codex_crossing_marginals"
            " WHERE generation = ? AND crossing_key = ? AND v_to IS NULL"
            " AND end_ts_us < ? ORDER BY end_ts_us LIMIT ?",
            (generation, OPENING, now_us - BLOCK_SPAN_US,
             max(1, limit))).fetchall():
        if deleted >= limit:
            break
        cursor = conn.execute(
            "DELETE FROM codex_crossing_marginals WHERE generation = ?"
            " AND block_key = ? AND partition_key = ?",
            (generation, block_key, partition))
        deleted += max(0, int(cursor.rowcount))
    return deleted


# ── scope events ────────────────────────────────────────────────────────────

def _scope_event(ctx: Ctx, event: owner.FeedEvent) -> None:
    table = event.source_table
    old, new = event.old, event.new
    if table == "session_files":
        for image in (old, new):
            if image is not None and image.get("path"):
                reconcile_claude_path(ctx, image["path"])
        return
    if table == "codex_conversation_threads":
        def alias_of(image):
            return None if image is None else (
                image.get("source_root_key"), image.get("native_thread_id"),
                image.get("conversation_key"))
        same = (event.apply_old and event.apply_new
                and alias_of(old) == alias_of(new))
        for image, sign, apply in ((old, -1, event.apply_old),
                                   (new, 1, event.apply_new)):
            if image is None or not apply or same:
                continue
            root, native = image.get("source_root_key"), image.get(
                "native_thread_id")
            conversation = image.get("conversation_key")
            if root and native and conversation:
                _member(ctx, "codex_thread_alias", f"{root}{_SEP}{native}",
                        conversation, sign)
        for image in (old, new):
            if image is None:
                continue
            _reconcile_native(ctx, image.get("source_root_key"),
                              image.get("native_thread_id"))
            _direct_identities(ctx, image.get("source_root_key"),
                               image.get("conversation_key"))
        return
    if table == "codex_session_files":
        for image, sign, apply in ((old, -1, event.apply_old),
                                   (new, 1, event.apply_new)):
            if image is not None and apply:
                _note_session_path(ctx, image.get("source_root_key"),
                                   image.get("last_session_id"),
                                   image.get("path"), sign)
        retired = _retired_roots(ctx)
        for image in (old, new):
            if image is None:
                continue
            root, path = image.get("source_root_key"), image.get("path")
            native = image.get("last_native_thread_id")
            if root and native:
                reconcile_alias_winner(ctx, root, native)
            _reconcile_path(ctx, root, path)
            if path and (retired or ctx.conn.execute(
                    "SELECT 1 FROM codex_retired_copies WHERE generation = ?"
                    " AND basename = ? LIMIT 1",
                    (ctx.generation, _basename(path))).fetchone()):
                _refresh_cursor(ctx, path, retired)
        return
    if table == "codex_alias_winner":
        image = new or {}
        _reconcile_native(ctx, image.get("source_root_key"),
                          image.get("native_id"))
        return
    if table == "codex_cursor_facts":
        image = new or old or {}
        _revise(ctx, "codex_cursor_facts", str(image.get("basename")),
                event.seq)
        return
    if table == "quota_window_snapshots":
        for image in (old, new):
            if image is not None:
                _revise(ctx, "codex_quota",
                        f"{image.get('source_root_key')}{_SEP}"
                        f"{image.get('logical_limit_key')}", event.seq)
        return
    if table == "codex_source_roots":
        for image in (old, new):
            if image is not None:
                _revise(ctx, "root", str(image.get("source_root_key")),
                        event.seq)
        return
    # File incarnations, offset-account decisions and window attributions:
    # their account effect reaches the entries as row updates; the scope is
    # recorded for the readers' memo keys.
    for image in (old, new):
        if image is not None:
            ident = image.get("file_identity") or image.get("op_id")
            _revise(ctx, "codex_account_decisions", str(ident), event.seq)


def _entry_side(ctx: Ctx, image: Mapping[str, Any], row_id,
                sign: int, seq) -> "Side | None":
    row = dict(image)
    row["id"] = int(row_id)
    return _side(ctx, sign, row, seq)


# ── the applier ─────────────────────────────────────────────────────────────

class ReadModelApplier:
    """The process's ``ProjectionApplier`` (``register()`` installs it)."""

    #: The tables a bootstrap page writes (every versioned projection table):
    #: the owner prepares each page outside the writer lock, with these
    #: tables overlaid, and installs it in one short transaction (§1 F1.6).
    #: A page reads and writes only through SQL on the connection it is
    #: given, so it runs unchanged on the owner's preparation connection.
    page_tables = VERSIONED_TABLES

    def bootstrap_relations(self, provider: str) -> "tuple[str, ...]":
        return BOOTSTRAP_RELATIONS[provider]

    def event_scopes(self, provider, event):
        # Entry events are never covered by a scope recomputation (scope
        # reconciliations move projected contributions, never re-read entry
        # rows), and scope events reconcile idempotently, so no side needs a
        # scope fence; page fences still mask replayed entry and thread rows.
        return (), ()

    def scope_id_bounds(self, conn, provider, scope):
        # A Claude path is chunked by its groups (``path_scope_bounds``), a
        # Codex identity by its slots (``identity_scope_bounds``); every
        # other recomputation reconciles its key in one chunk.
        if scope.kind == "claude_path":
            return path_scope_bounds(scope.key)
        if scope.kind == "codex_identity":
            return identity_scope_bounds(scope.key)
        return 1, 1

    def apply_events(self, conn, provider, events, *, version_at):
        if provider not in ENTRY_TABLES:
            raise _unknown_provider(provider)
        ctx = Ctx(conn, provider, version_at)
        entry_table = ENTRY_TABLES[provider]
        sides: "list[Side]" = []
        for event in events:
            if event.op == "full":
                continue
            if event.source_table == entry_table:
                for image, row_id, sign, applies in (
                        (event.old, event.old_row_id, -1, event.apply_old),
                        (event.new, event.row_id, 1, event.apply_new)):
                    if image is None or not applies:
                        continue
                    side = _entry_side(ctx, image, row_id, sign, event.seq)
                    if side is not None:
                        sides.append(side)
                continue
            if sides:
                _apply_sides(ctx, sides)
                sides = []
            ctx.seq = event.seq
            _scope_event(ctx, event)
        if sides:
            ctx.seq = sides[-1].seq
            _apply_sides(ctx, sides)
        flush_session_paths(ctx)
        pending = tuple(dict.fromkeys(ctx.pending))
        return owner.ApplyStats(rows_written=ctx.rows_written,
                                scopes_pending=pending)

    def bootstrap_page(self, conn, provider, relation, lo_id, hi_id, *,
                       generation_id):
        ctx = Ctx(conn, provider, None, generation=generation_id,
                  seq=owner.feed_head(conn, provider))
        if relation == "codex_conversation_threads":
            touched = set()
            for root, native, conversation in conn.execute(
                    "SELECT source_root_key, native_thread_id,"
                    " conversation_key FROM codex_conversation_threads"
                    " WHERE rowid BETWEEN ? AND ?", (lo_id, hi_id)).fetchall():
                if root and native and conversation:
                    _member(ctx, "codex_thread_alias",
                            f"{root}{_SEP}{native}", conversation, 1)
                    touched.add((root, native))
            for root, native in sorted(touched):
                _reconcile_native(ctx, root, native)
            return owner.ApplyStats(rows_written=ctx.rows_written)
        if relation == "codex_session_files":
            # A ``(root, native)`` aliased by files alone has a file winner
            # no thread page reaches. The page's distinct pairs are taken in
            # Python over the streamed rowid range (a page-sized set), so
            # the read builds no temp structure (#901 I1).
            pairs: "dict[tuple, None]" = {}
            for root, native, session, path in conn.execute(
                    "SELECT source_root_key, last_native_thread_id,"
                    " last_session_id, path FROM codex_session_files"
                    " WHERE rowid BETWEEN ? AND ?"
                    " AND source_root_key IS NOT NULL",
                    (lo_id, hi_id)).fetchall():
                _note_session_path(ctx, root, session, path, 1)
                if native is not None and native != "":
                    pairs[(root, native)] = None
            for root, native in pairs:
                reconcile_alias_winner(ctx, root, native)
            flush_session_paths(ctx)
            return owner.ApplyStats(rows_written=ctx.rows_written)
        if provider not in ENTRY_OPERANDS:
            raise _unknown_provider(provider)
        operands = ENTRY_OPERANDS[provider]
        rows = conn.execute(
            f"SELECT id, {', '.join(operands)} FROM {relation}"
            " WHERE id BETWEEN ? AND ? ORDER BY id", (lo_id, hi_id)).fetchall()
        sides = [side for side in (
            _side(ctx, 1, dict(zip(("id", *operands), row)), ctx.seq)
            for row in rows) if side is not None]
        _apply_sides(ctx, sides)
        flush_session_paths(ctx)
        return owner.ApplyStats(rows_written=ctx.rows_written)

    def recompute_scope_chunk(self, conn, provider, scope_kind, scope_key,
                              lo_id, hi_id, *, version_at):
        ctx = Ctx(conn, provider, version_at, seq=owner.feed_head(conn,
                                                                   provider))
        if scope_kind == "claude_path":
            reconcile_claude_path_chunk(ctx, scope_key, lo_id, hi_id)
        elif scope_kind == "codex_identity":
            reconcile_codex_identity_chunk(ctx, scope_key, lo_id, hi_id)
        return owner.ApplyStats(rows_written=ctx.rows_written)

    def versions_collectable(self, conn, provider, generation_id,
                             through_seq) -> bool:
        """Whether any closed version at or below ``through_seq`` exists
        (one partial-index seek per table, no write lock)."""
        return any(conn.execute(
            f"SELECT 1 FROM {table} WHERE generation = ?"
            " AND v_to IS NOT NULL AND v_to <= ? LIMIT 1",
            (generation_id, through_seq)).fetchone() is not None
            for table in VERSIONED_TABLES)

    def collect_versions(self, conn, provider, generation_id, through_seq, *,
                         limit):
        deleted = 0
        for table in VERSIONED_TABLES:
            if deleted >= limit:
                break
            deleted += _collect_table(conn, table, generation_id,
                                      through_seq, limit - deleted)
        return deleted


def _collect_table(conn, table: str, generation: int, through_seq: int,
                   limit: int) -> int:
    """Delete up to ``limit`` closed versions of one WITHOUT ROWID table."""
    pk = [row[0] for row in sorted(
        (r for r in conn.execute(
            "SELECT name, pk FROM pragma_table_info(?)", (table,)) if r[1]),
        key=lambda r: r[1])]
    columns = ", ".join(pk)
    cursor = conn.execute(
        f"DELETE FROM {table} WHERE ({columns}) IN (SELECT {columns}"
        f" FROM {table} WHERE generation = ? AND v_to IS NOT NULL"
        " AND v_to <= ? LIMIT ?)", (generation, through_seq, max(0, limit)))
    return max(0, int(cursor.rowcount))


APPLIER = ReadModelApplier()


def register() -> ReadModelApplier:
    """Install the real applier as this process's ``DEFAULT_APPLIER``."""
    owner.register_applier(APPLIER)
    return APPLIER
