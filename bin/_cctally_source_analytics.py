"""SQLite adapter for S3's qualified Codex accounting foundation."""
from __future__ import annotations

import bisect
import datetime as dt
import dataclasses
import functools
import hashlib
import json
import pathlib
import re
import sqlite3
import sys
from copy import copy
from collections import defaultdict
from typing import Callable, Iterable
from zoneinfo import ZoneInfo

from _cctally_core import (
    _command_as_of,
    compute_week_bounds,
    get_week_start_name,
    parse_iso_datetime,
    store_refusal_text,
)
from _cctally_cache import (
    CodexHistoryUnavailable, CodexTotalsBusy,
    find_cache_busy_cause, report_owned_scope,
    _codex_provider_roots, _require_codex_service_tier, codex_cli_read_scope,
    codex_root_scope_sql, codex_root_withheld, codex_row_withheld,
    codex_withholding_candidates,
)
import _lib_accounts
from _lib_codex_metadata import (
    DecodedCodexProjectMetadata,
    codex_metadata_is_malformed,
    decode_codex_project_metadata,
    resolve_codex_threads_table,
)
from _lib_display_tz import InstantStyle, UTC_STYLE
from _lib_quota import build_blocks
from _lib_pricing import _calculate_codex_entry_cost, codex_entry_speed
from _cctally_quota import (
    admit_codex_quota_store,
    codex_quota_withheld_sentence,
    load_codex_quota_observations,
    load_complete_codex_quota_blocks,
    request_codex_quota_recovery,
)
from _lib_source_analytics import (
    AnalyticsWindow,
    SourceCapabilityError,
    SourceUsageError,
    SourceWarning,
    QUALIFIED_METADATA_WARNING,
    QUOTA_STATE_WARNING,
    QualifiedCodexEntry,
    SourceResult,
    build_codex_diff_result,
    build_codex_project_result,
    build_codex_range_result,
    build_codex_report_result,
    build_codex_reuse_result,
    AntigravityAnalyticsAttempt,
    build_antigravity_cache_report_result,
    build_antigravity_diff_result,
    build_antigravity_project_result,
    build_antigravity_range_cost_result,
    assign_collision_safe_project_labels,
    emitted_project_label,
    opaque_project_key,
    resolve_codex_diff_normalization,
    source_result_wire,
)


UTC = dt.timezone.utc


class QualifiedMetadataUnavailable(RuntimeError):
    """S1-qualified metadata is absent or cannot be truthfully read.

    #834 S2 (#829): ``transient`` says which of those two it is. A failure of
    the READ — a SQLite error, a contended ingest lock, a cache that would not
    open — can succeed on the next refresh and must NOT tell the reader to
    rebuild their Codex cache. A row that is deterministically unqualifiable
    will still be unqualifiable next time, and rebuilding IS its remedy.

    The default is ``True`` because an unclassified failure is safer treated
    as transient: naming a rebuild that would not help is worse than saying a
    build will retry.
    """

    def __init__(self, *args: object, transient: bool = True) -> None:
        super().__init__(*args)
        self.transient = bool(transient)


@dataclasses.dataclass(frozen=True)
class CodexProjectMetadataHealth:
    """A root-qualified partition of retained Codex accounting metadata."""

    total_rows: int
    qualified_rows: int
    missing_conversation_key_rows: int
    missing_thread_join_rows: int
    #: #845 §4.3. Entries whose project metadata is present but undecodable,
    #: counted over THIS population and net of whatever this population's
    #: aggregate already counted for another reason.
    undecodable_metadata_rows: int = 0
    #: Rows with a refused timestamp or token operand, net of key/join reasons.
    malformed_accounting_rows: int = 0

    @property
    def incomplete_rows(self) -> int:
        return (
            self.missing_conversation_key_rows
            + self.missing_thread_join_rows
            + self.undecodable_metadata_rows
            + self.malformed_accounting_rows
        )


@dataclasses.dataclass(frozen=True)
class RootedCodexAccountingEntry:
    """One cache-only Codex accounting row with authoritative root identity."""

    timestamp: dt.datetime
    session_id: str
    source_path: str
    source_root_key: str
    model: str
    input_tokens: int
    cached_input_tokens: int
    output_tokens: int
    reasoning_output_tokens: int
    total_tokens: int
    cost_usd: float
    # #341 Task 4: the ingest-stamped account (NULL in cache.db reads as the
    # reserved ``unattributed`` sentinel). Carried so the per-account hero cards
    # can scope spend without a second query shape.
    account_key: str = _lib_accounts.UNATTRIBUTED
    # #845 §4.4: the per-conversation identity the accounting-identity map is
    # keyed by. A path-keyed map cannot carry a per-conversation decision,
    # because one rollout path may host a healthy and a malformed conversation
    # at once and one decision would be wrong for one of them.
    conversation_key: str = ""
    service_tier: str | None = None


_OPAQUE_PROJECT_KEY_RE = re.compile(r"^project:[0-9a-f]{24}$")


_QUALIFIED_CODEX_ENTRIES_SQL = """
    SELECT entries.timestamp_utc, entries.session_id, entries.source_path,
           entries.source_root_key,
           entries.conversation_key, entries.model, entries.account_key,
           entries.input_tokens, entries.cached_input_tokens,
           entries.output_tokens, entries.reasoning_output_tokens,
           entries.total_tokens,
           CAST(threads.cwd AS BLOB) AS cwd_blob,
           CAST(threads.git_json AS BLOB) AS git_json_blob,
           threads.conversation_key AS joined_conversation_key,
           threads.source_root_key AS joined_source_root_key,
           entries.id AS cache_entry_id, entries.service_tier
      FROM codex_session_entries AS entries
           INDEXED BY idx_codex_entries_ts_root_conversation
      LEFT JOIN codex_conversation_threads AS threads
        ON threads.conversation_key = entries.conversation_key
       AND threads.source_root_key = entries.source_root_key
     WHERE entries.timestamp_utc >= ?
       AND entries.timestamp_utc < ?
     ORDER BY entries.timestamp_utc ASC, entries.source_root_key ASC,
              entries.conversation_key ASC, entries.id ASC
"""


def _qualified_codex_path_entries_sql(identity_count: int) -> str:
    """Return the qualified read constrained to physical cache identities.

    Unordered: ``_load_qualified_codex_rows`` orders its rows (#901
    Amendment 19 T1). Seeking ``idx_codex_entries_root_path`` cannot also
    deliver the window read's order, so the old ``ORDER BY`` sorted every
    entry of the dirty rollouts through a temp b-tree, and one rollout file is
    not a bound.
    """
    predicates = " OR ".join(
        "(entries.source_root_key = ? AND entries.source_path = ?)"
        for _ in range(identity_count)
    )
    head, order_by, _tail = _QUALIFIED_CODEX_ENTRIES_SQL.partition(
        "     ORDER BY entries.timestamp_utc ASC")
    if not order_by:
        raise RuntimeError(
            "_QUALIFIED_CODEX_ENTRIES_SQL no longer carries its ORDER BY")
    return head.replace(
        "INDEXED BY idx_codex_entries_ts_root_conversation",
        "INDEXED BY idx_codex_entries_root_path",
    ) + f"       AND ({predicates})\n"


def _qualified_codex_row_order(row) -> tuple:
    """The window read's ``ORDER BY entries.timestamp_utc,
    entries.source_root_key, entries.conversation_key, entries.id`` as a Python
    key: NULL first, text by UTF-8 bytes (SQLite's BINARY collation). ``id``
    is unique, so the order is total."""
    def collate(value):
        if value is None:
            return (0, b"")
        if isinstance(value, str):
            return (2, value.encode("utf-8"))
        if isinstance(value, (bytes, bytearray, memoryview)):
            return (3, bytes(value))
        return (1, value)

    return (collate(row[0]), collate(row[3]), collate(row[4]),
            collate(row[16]))


#: The thread leg of the decode inventory (§4.3 item 1). ``{threads}`` is the
#: raw table reference ``resolve_codex_threads_table`` supplies at call time, so
#: a conversations connection reads the attached cache rather than failing, and
#: an account-scoped TEMP view over the unqualified name cannot hide the rows.
#: Measured on the production store: 2,646 rows, 2.2 ms.
_CODEX_THREAD_INVENTORY_SQL = """
    SELECT conversation_key, source_root_key, native_thread_id, last_seen_utc,
           CAST(cwd AS BLOB) AS cwd_blob,
           CAST(git_json AS BLOB) AS git_json_blob
      FROM {threads}
"""

#: The alias leg (§4.3 item 2). Issued only when this cache generation carries
#: ``last_native_thread_id``. Measured: 2,986 rows, millisecond-scale.
_CODEX_FILE_ALIAS_INVENTORY_SQL = """
    SELECT files.source_root_key, files.path, files.last_native_thread_id
      FROM codex_session_files AS files
     WHERE files.last_native_thread_id IS NOT NULL
       AND files.last_native_thread_id != ''
"""


def _codex_alias_inventory_sql(identity_count: int) -> str:
    """Constrain the alias leg to dirty physical paths."""
    if identity_count < 1:
        raise ValueError("identity_count must be positive")
    predicates = " OR ".join(
        "(files.source_root_key = ? AND files.path = ?)"
        for _ in range(identity_count)
    )
    return _CODEX_FILE_ALIAS_INVENTORY_SQL.replace(
        "     WHERE files.last_native_thread_id IS NOT NULL",
        f"     WHERE ({predicates})\n"
        "       AND files.last_native_thread_id IS NOT NULL",
    )


def _sqlite_order_key(value: object) -> tuple:
    """One scalar's SQLite default ascending storage-class order."""
    if value is None:
        return (0, 0)
    if isinstance(value, (int, float)):
        return (1, value)
    if isinstance(value, str):
        return (2, value)
    if isinstance(value, (bytes, bytearray, memoryview)):
        return (3, bytes(value))
    raise TypeError(f"unsupported SQLite value type: {type(value).__name__}")


def _alias_winner_sort_key(last_seen_utc: object, conversation_key: object) -> tuple:
    """Reproduce ``ORDER BY last_seen_utc DESC, conversation_key DESC``.

    The retired statement ordered its joined rows that way and the qualifier
    kept the FIRST row per ``(source_root_key, path)``, so the winner is the
    maximum under this key. SQLite orders ``NULL < INTEGER/REAL < TEXT <
    BLOB`` before comparing values inside a class. Both columns may carry any
    storage class despite their declared affinity, so stringifying them changes
    mixed-class winners. The pair below preserves ordinary TEXT ordering while
    reproducing every storage-class boundary.
    """
    return (
        _sqlite_order_key(last_seen_utc),
        _sqlite_order_key(conversation_key),
    )


@dataclasses.dataclass(frozen=True)
class CodexThreadMetadataInventory:
    """One linear pass over the thread and alias tables (§4.3).

    This replaces the SQL join in the retired
    ``_INHERITED_CODEX_PROJECT_METADATA_SQL``, whose plan on the current schema
    is ``SCAN files`` then ``SEARCH inherited USING INDEX
    idx_codex_threads_source_root``: on a one-root machine every file row
    rescans all 2,646 threads and the statement costs 1,362 ms. No index is
    added, because a new index needs a real cache migration, which M4 excludes.

    ``undecodable_direct`` and ``undecodable_inherited`` are what make the
    counting of §4.3 zero-cost on a clean store: both are empty, so no
    per-identity query runs at all.
    """

    direct_by_conversation: "dict[tuple[str, str], DecodedCodexProjectMetadata]"
    inherited_by_path: "dict[tuple[str, str], DecodedCodexProjectMetadata]"
    inherited_winner_by_path: "dict[tuple[str, str], tuple[str, str]]"
    undecodable_direct: "frozenset[tuple[str, str]]"
    undecodable_inherited: "frozenset[tuple[str, str]]"


def load_codex_thread_metadata_inventory(
    conn, *, paths: "Iterable[tuple[str, str]] | None" = None,
) -> CodexThreadMetadataInventory:
    """Read the thread and alias tables once each and decode every row.

    ``paths`` bounds only the ALIAS leg, to the ``(source_root_key, path)``
    identities a delta-resumed read actually asked for. The thread leg stays
    whole-table because the alias winner for any path can be any thread sharing
    its ``last_native_thread_id``.
    """
    threads_table = resolve_codex_threads_table(conn)
    direct_by_conversation: "dict[tuple[str, str], DecodedCodexProjectMetadata]" = {}
    candidates_by_native: "dict[tuple[str, str], tuple]" = {}
    undecodable_direct: "set[tuple[str, str]]" = set()
    for row in conn.execute(
        _CODEX_THREAD_INVENTORY_SQL.format(threads=threads_table)
    ):
        (
            conversation_key, root_key, native_thread_id, last_seen_utc,
            cwd_blob, git_json_blob,
        ) = row
        identity = (str(root_key or ""), str(conversation_key or ""))
        decoded = decode_codex_project_metadata(cwd_blob, git_json_blob)
        if all(identity):
            direct_by_conversation[identity] = decoded
            if decoded.undecodable_fields:
                undecodable_direct.add(identity)
        native_identity = (identity[0], str(native_thread_id or ""))
        if not all(native_identity):
            continue
        sort_key = _alias_winner_sort_key(last_seen_utc, conversation_key)
        current = candidates_by_native.get(native_identity)
        if current is None or sort_key > current[0]:
            candidates_by_native[native_identity] = (
                sort_key, str(conversation_key or ""), decoded,
            )

    inherited_by_path: "dict[tuple[str, str], DecodedCodexProjectMetadata]" = {}
    inherited_winner_by_path: "dict[tuple[str, str], tuple[str, str]]" = {}
    undecodable_inherited: "set[tuple[str, str]]" = set()
    if _supports_native_file_aliases(conn):
        identities = (
            None if paths is None
            else tuple(sorted({
                (str(root), str(path)) for root, path in paths
                if str(root) and str(path)
            }))
        )
        if identities is not None and not identities:
            alias_rows: tuple = ()
        else:
            alias_rows = tuple(conn.execute(
                _CODEX_FILE_ALIAS_INVENTORY_SQL if identities is None
                else _codex_alias_inventory_sql(len(identities)),
                tuple(
                    value for identity in (identities or ()) for value in identity
                ),
            ))
        for root_key, path, native_thread_id in alias_rows:
            identity = (str(root_key or ""), str(path or ""))
            if not all(identity):
                continue
            winner = candidates_by_native.get(
                (identity[0], str(native_thread_id or "")))
            if winner is None:
                continue
            _sort_key, winning_conversation, decoded = winner
            inherited_by_path[identity] = decoded
            inherited_winner_by_path[identity] = (
                identity[0], winning_conversation)
            if decoded.undecodable_fields:
                undecodable_inherited.add(identity)

    return CodexThreadMetadataInventory(
        direct_by_conversation=direct_by_conversation,
        inherited_by_path=inherited_by_path,
        inherited_winner_by_path=inherited_winner_by_path,
        undecodable_direct=frozenset(undecodable_direct),
        undecodable_inherited=frozenset(undecodable_inherited),
    )


_CODEX_ACCOUNTING_ENTRIES_SQL = """
    SELECT timestamp_utc, source_root_key, conversation_key, model,
           input_tokens, cached_input_tokens, output_tokens,
           reasoning_output_tokens, total_tokens
      FROM codex_session_entries
     WHERE timestamp_utc >= ?
       AND timestamp_utc < ?
       AND source_root_key IS NOT NULL
     ORDER BY timestamp_utc ASC, source_root_key ASC, conversation_key ASC, id ASC
"""


# P3-4 (#341 Task 4 review): the `account_key` column is selected unguarded — it
# is NOT behind a `has_columns(...)` check like some other account-aware reads.
# This is safe by construction: `add_column_if_missing(conn, "codex_session_entries",
# "account_key", ...)` runs on every cache.db open (the pure column-addition
# schema-evolution path, spec §2), so the column is guaranteed present before any
# reader can reach this SQL. Defense-in-depth note only; do NOT add a runtime
# guard here (it would mask a genuinely broken/un-migrated cache instead of failing
# loudly, and every production reader opens the cache through that migration path).
_ROOTED_CODEX_ACCOUNTING_ENTRIES_SQL = """
    SELECT timestamp_utc, session_id, source_path, source_root_key, model,
           input_tokens, cached_input_tokens, output_tokens,
           reasoning_output_tokens, total_tokens, account_key, conversation_key, service_tier
      FROM codex_session_entries INDEXED BY idx_codex_entries_ts_root_conversation
     WHERE timestamp_utc >= ?
       AND timestamp_utc < ?
     {root_predicate}
     {account_predicate}
     ORDER BY timestamp_utc ASC, source_root_key ASC, conversation_key ASC, id ASC
"""


_CODEX_PROJECT_METADATA_HEALTH_SQL = """
    SELECT
      COUNT(*) AS total_rows,
      COALESCE(SUM(CASE
          WHEN entries.conversation_key IS NULL OR entries.conversation_key = ''
          THEN 1 ELSE 0 END), 0) AS missing_conversation_key_rows,
      COALESCE(SUM(CASE
           WHEN entries.conversation_key IS NOT NULL
           AND entries.conversation_key != ''
           AND threads.conversation_key IS NULL
           AND NOT EXISTS (
             SELECT 1 FROM codex_session_files AS files
             JOIN codex_conversation_threads AS inherited
               ON inherited.source_root_key = entries.source_root_key
              AND inherited.native_thread_id = files.last_native_thread_id
            WHERE files.path = entries.source_path
              AND files.source_root_key = entries.source_root_key
           )
          THEN 1 ELSE 0 END), 0) AS missing_thread_join_rows,
      COALESCE(SUM(CASE
          WHEN entries.conversation_key IS NOT NULL
           AND entries.conversation_key != ''
           AND NOT (
             threads.conversation_key IS NULL
             AND NOT EXISTS (
               SELECT 1 FROM codex_session_files AS files
               JOIN codex_conversation_threads AS inherited
                 ON inherited.source_root_key = entries.source_root_key
                AND inherited.native_thread_id = files.last_native_thread_id
              WHERE files.path = entries.source_path
                AND files.source_root_key = entries.source_root_key
             )
           )
           AND codex_accounting_row_usable(
             entries.timestamp_utc, entries.input_tokens,
             entries.cached_input_tokens, entries.output_tokens,
             entries.reasoning_output_tokens, entries.total_tokens) = 0
          THEN 1 ELSE 0 END), 0) AS malformed_accounting_rows
      FROM codex_session_entries AS entries
      LEFT JOIN codex_conversation_threads AS threads
        ON threads.conversation_key = entries.conversation_key
       AND threads.source_root_key = entries.source_root_key
     WHERE (? IS NULL OR entries.timestamp_utc >= ?)
       AND (? IS NULL OR entries.timestamp_utc < ?)
"""


_CODEX_PROJECT_METADATA_HEALTH_LEGACY_SQL = """
    SELECT
      COUNT(*) AS total_rows,
      COALESCE(SUM(CASE
          WHEN entries.conversation_key IS NULL OR entries.conversation_key = ''
          THEN 1 ELSE 0 END), 0) AS missing_conversation_key_rows,
      COALESCE(SUM(CASE
          WHEN entries.conversation_key IS NOT NULL
           AND entries.conversation_key != ''
           AND threads.conversation_key IS NULL
          THEN 1 ELSE 0 END), 0) AS missing_thread_join_rows,
      COALESCE(SUM(CASE
          WHEN entries.conversation_key IS NOT NULL
           AND entries.conversation_key != ''
           AND threads.conversation_key IS NOT NULL
           AND codex_accounting_row_usable(
             entries.timestamp_utc, entries.input_tokens,
             entries.cached_input_tokens, entries.output_tokens,
             entries.reasoning_output_tokens, entries.total_tokens) = 0
          THEN 1 ELSE 0 END), 0) AS malformed_accounting_rows
      FROM codex_session_entries AS entries
      LEFT JOIN codex_conversation_threads AS threads
        ON threads.conversation_key = entries.conversation_key
       AND threads.source_root_key = entries.source_root_key
     WHERE (? IS NULL OR entries.timestamp_utc >= ?)
       AND (? IS NULL OR entries.timestamp_utc < ?)
"""


# A pre-native-alias cache may also predate the accounting operand columns.
# Doctor must still report its metadata partition instead of failing the read.
_CODEX_PROJECT_METADATA_HEALTH_PRE_OPERAND_SQL = """
    SELECT
      COUNT(*) AS total_rows,
      COALESCE(SUM(CASE
          WHEN entries.conversation_key IS NULL OR entries.conversation_key = ''
          THEN 1 ELSE 0 END), 0) AS missing_conversation_key_rows,
      COALESCE(SUM(CASE
          WHEN entries.conversation_key IS NOT NULL
           AND entries.conversation_key != ''
           AND threads.conversation_key IS NULL
          THEN 1 ELSE 0 END), 0) AS missing_thread_join_rows
      FROM codex_session_entries AS entries
      LEFT JOIN codex_conversation_threads AS threads
        ON threads.conversation_key = entries.conversation_key
       AND threads.source_root_key = entries.source_root_key
     WHERE (? IS NULL OR entries.timestamp_utc >= ?)
       AND (? IS NULL OR entries.timestamp_utc < ?)
"""


# === #834 S2 (#828) — the bounded detail-horizon metadata probe ============
#
# `_CODEX_PROJECT_METADATA_HEALTH_SQL` above counts key, join and accounting
# operand failures. The detail probe answers the larger read horizon.
#
# The horizon is the other half. The generation's accounting window is roughly
# thirty calendar days while both detail routes read a YEAR, so a malformed row
# aged thirty-one to three hundred and sixty-five days set no flag at all and
# the page rendered in full with that row's cost silently absent.
#
# ONE LIMIT, stated rather than hidden. This probe and the qualified
# reader share the same TEXT range bounds, so a timestamp malformed enough to
# sort outside the window is invisible to BOTH — such a row also contributes to
# no figure and reaches no route, so the two agree about it by construction.
# The operand predicate below calls the reader's own timestamp and integer
# parsers, so SQLite's looser datetime and signed-digit grammars cannot turn a
# refused row into a healthy probe result.

#: The five integer operands the qualified reader parses. `total_tokens` is
#: included in the same translated conversion as the other four operands.
_CODEX_TOKEN_OPERANDS = (
    "input_tokens", "cached_input_tokens", "output_tokens",
    "reasoning_output_tokens", "total_tokens",
)


def _codex_accounting_row_usable(*values: object) -> int:
    """Use the reader's exact parsers for the six stored accounting values."""
    try:
        _parse_timestamp(values[0])
        for value in values[1:]:
            int(value)
    except (QualifiedMetadataUnavailable, TypeError, ValueError, OverflowError):
        return 0
    return 1


_CODEX_ACCOUNTING_ROW_USABLE_SQL = (
    "codex_accounting_row_usable(entries.timestamp_utc, "
    + ", ".join(f"entries.{column}" for column in _CODEX_TOKEN_OPERANDS)
    + ")"
)


def _register_codex_accounting_probe(cache_conn: sqlite3.Connection) -> None:
    cache_conn.create_function(
        "codex_accounting_row_usable", 6, _codex_accounting_row_usable,
    )

_CODEX_DETAIL_PROBE_JOIN_SQL = """
        entries.conversation_key IS NOT NULL
        AND entries.conversation_key != ''
        AND threads.conversation_key IS NULL
        AND NOT EXISTS (
          SELECT 1 FROM codex_session_files AS files
          JOIN codex_conversation_threads AS inherited
            ON inherited.source_root_key = entries.source_root_key
           AND inherited.native_thread_id = files.last_native_thread_id
         WHERE files.path = entries.source_path
           AND files.source_root_key = entries.source_root_key
        )"""

_CODEX_DETAIL_PROBE_JOIN_LEGACY_SQL = """
        entries.conversation_key IS NOT NULL
        AND entries.conversation_key != ''
        AND threads.conversation_key IS NULL"""


def _codex_detail_metadata_probe_sql(cache_conn: sqlite3.Connection) -> str:
    """Compose the probe over whichever thread-alias shape this cache carries."""
    _register_codex_accounting_probe(cache_conn)
    join_predicate = (
        _CODEX_DETAIL_PROBE_JOIN_SQL if _supports_native_file_aliases(cache_conn)
        else _CODEX_DETAIL_PROBE_JOIN_LEGACY_SQL
    )
    # Direct non-null bounds, never the nullable `(? IS NULL OR ...)` form the
    # unbounded doctor helper needs: that form is opaque to the query planner,
    # so it cannot use the timestamp-leading index and reads every row.
    return f"""
    SELECT
      COUNT(*) AS total_rows,
      COALESCE(SUM(CASE WHEN
           entries.conversation_key IS NULL OR entries.conversation_key = ''
           OR ({join_predicate}
        )
           OR {_CODEX_ACCOUNTING_ROW_USABLE_SQL} = 0
        THEN 1 ELSE 0 END), 0) AS unqualifiable_rows
      FROM codex_session_entries AS entries
           INDEXED BY idx_codex_entries_ts_root_conversation
      LEFT JOIN codex_conversation_threads AS threads
        ON threads.conversation_key = entries.conversation_key
       AND threads.source_root_key = entries.source_root_key
     WHERE entries.timestamp_utc >= ?
       AND entries.timestamp_utc < ?
"""


#: How many affected ids one overlap statement carries. The subtraction runs
#: over the ids the per-identity queries already returned, so the chunk bounds
#: the SQL text rather than the work.
_OVERLAP_ID_CHUNK = 400

#: One query per undecodable identity, never a disjunction over all of them: a
#: multi-identity `OR` predicate makes SQLite abandon the index and scan the
#: table, which is why `load_codex_quota_observations` shards too.
_UNDECODABLE_DIRECT_ENTRIES_SQL = """
    SELECT entries.id, entries.source_path, entries.conversation_key
      FROM codex_session_entries AS entries
           INDEXED BY idx_codex_entries_conversation
     WHERE entries.source_root_key = ?
       AND entries.conversation_key = ?
"""

_UNDECODABLE_INHERITED_ENTRIES_SQL = """
    SELECT entries.id, entries.source_path, entries.conversation_key
      FROM codex_session_entries AS entries
           INDEXED BY idx_codex_entries_root_path
     WHERE entries.source_root_key = ?
       AND entries.source_path = ?
"""

_BOUNDED_ENTRIES_PREDICATE = """
       AND entries.timestamp_utc >= ?
       AND entries.timestamp_utc < ?
"""


def _undecodable_entries_sql(base: str, *, bounded: bool) -> str:
    return base + (_BOUNDED_ENTRIES_PREDICATE if bounded else "")


def _codex_population_reason_sql(
    cache_conn: sqlite3.Connection, *, include_probe_reasons: bool,
) -> str:
    """This population's OWN reason predicate, reproduced not re-implemented.

    The aggregates count a missing conversation key, a missing thread join,
    and a refused accounting operand. A row with undecodable metadata and a
    bad timestamp is already counted by the operand branch, so it is
    subtracted from the undecodable count for each population.

    The reason semantics — the shared accounting parser, the alias
    ``NOT EXISTS`` — are never re-implemented in Python: the predicate text
    here is the same text the aggregates evaluate.
    """
    join_predicate = (
        _CODEX_DETAIL_PROBE_JOIN_SQL if _supports_native_file_aliases(cache_conn)
        else _CODEX_DETAIL_PROBE_JOIN_LEGACY_SQL
    )
    reasons = [
        "(entries.conversation_key IS NULL OR entries.conversation_key = '')",
        f"({join_predicate})",
    ]
    if include_probe_reasons:
        _register_codex_accounting_probe(cache_conn)
        reasons.append(f"{_CODEX_ACCOUNTING_ROW_USABLE_SQL} = 0")
    return "\n           OR ".join(reasons)


def _codex_overlap_sql(
    cache_conn: sqlite3.Connection, *, include_probe_reasons: bool,
    bounded: bool, chunk_size: int, scope_sql: str = "",
) -> str:
    """The population's complete caller shape, over one chunk of ids.

    The callers' reason predicates are not standalone expressions: they
    reference the ``threads`` join alias and the inherited-alias ``NOT
    EXISTS``, so this statement reproduces the aggregate's own ``LEFT JOIN``
    and its own time bounds rather than evaluating the predicate in isolation.
    """
    placeholders = ",".join("?" for _ in range(chunk_size))
    bounds = _BOUNDED_ENTRIES_PREDICATE if bounded else ""
    return f"""
    SELECT entries.id
      FROM codex_session_entries AS entries
      LEFT JOIN codex_conversation_threads AS threads
        ON threads.conversation_key = entries.conversation_key
       AND threads.source_root_key = entries.source_root_key
     WHERE entries.id IN ({placeholders}){bounds}
       AND ({_codex_population_reason_sql(
           cache_conn, include_probe_reasons=include_probe_reasons)}){scope_sql}
"""


def count_undecodable_codex_metadata_rows(
    cache_conn: sqlite3.Connection,
    *,
    bound_start: "str | None",
    bound_end: "str | None",
    include_probe_reasons: bool,
    inventory: "CodexThreadMetadataInventory | None" = None,
    root_scope: "object | None" = None,
) -> int:
    """Entries this population must count for undecodable project metadata.

    ``root_scope`` (#1108) withholds retired-root rows from the direct and
    inherited seeks and the overlap subtraction alike, so the partition
    stays consistent with the aggregate that counts the same population.

    Zero-cost on a clean store: both undecodable sets are empty, so no
    per-identity query runs at all and this returns before touching the
    entries table.

    The affected ids are unioned across the direct and inherited identities,
    and a second bounded query per population returns the subset that
    population's aggregate already counted for another reason; the decode count
    is the union minus that subset, so no entry is counted twice.
    """
    if inventory is None:
        inventory = load_codex_thread_metadata_inventory(cache_conn)
    if not inventory.undecodable_direct and not inventory.undecodable_inherited:
        return 0
    bounded = bound_start is not None and bound_end is not None
    bounds: tuple = (bound_start, bound_end) if bounded else ()
    scope_sql, scope_params = codex_root_scope_sql(root_scope, "entries")

    affected: set[int] = set()
    seeks = (
        (_UNDECODABLE_DIRECT_ENTRIES_SQL, inventory.undecodable_direct),
        (_UNDECODABLE_INHERITED_ENTRIES_SQL, inventory.undecodable_inherited),
    )
    for base_sql, identities in seeks:
        if not identities:
            continue
        sql = _undecodable_entries_sql(base_sql, bounded=bounded) + scope_sql
        for root_key, second in sorted(identities):
            for entry_id, source_path, conversation_key in cache_conn.execute(
                sql, (root_key, second, *bounds, *scope_params),
            ):
                direct = inventory.direct_by_conversation.get(
                    (str(root_key), str(conversation_key or "")))
                inherited = inventory.inherited_by_path.get(
                    (str(root_key), str(source_path or "")))
                if codex_metadata_is_malformed(direct, inherited):
                    affected.add(int(entry_id))
    if not affected:
        return 0

    already_counted: set[int] = set()
    ordered = sorted(affected)
    for offset in range(0, len(ordered), _OVERLAP_ID_CHUNK):
        chunk = ordered[offset:offset + _OVERLAP_ID_CHUNK]
        sql = _codex_overlap_sql(
            cache_conn, include_probe_reasons=include_probe_reasons,
            bounded=bounded, chunk_size=len(chunk), scope_sql=scope_sql,
        )
        already_counted.update(
            int(row[0]) for row in cache_conn.execute(
                sql, (*chunk, *bounds, *scope_params))
        )
    return len(affected - already_counted)


def explain_undecodable_codex_overlap(
    cache_conn: sqlite3.Connection,
    *,
    include_probe_reasons: bool,
    bounded: bool,
    chunk_size: int = 1,
) -> "tuple[str, ...]":
    """The overlap statement's query plan, so a test can prove it seeks."""
    sql = _codex_overlap_sql(
        cache_conn, include_probe_reasons=include_probe_reasons,
        bounded=bounded, chunk_size=chunk_size,
    )
    params = tuple(range(chunk_size)) + ((("", "")) if bounded else ())
    rows = cache_conn.execute("EXPLAIN QUERY PLAN " + sql, params).fetchall()
    return tuple(str(row[-1]) for row in rows)


def explain_undecodable_codex_identity_seek(
    cache_conn: sqlite3.Connection, *, inherited: bool, bounded: bool,
) -> "tuple[str, ...]":
    """One per-identity counting query's plan, so a test can prove it seeks."""
    sql = _undecodable_entries_sql(
        _UNDECODABLE_INHERITED_ENTRIES_SQL if inherited
        else _UNDECODABLE_DIRECT_ENTRIES_SQL,
        bounded=bounded,
    )
    params = ("", "") + (("", "") if bounded else ())
    rows = cache_conn.execute("EXPLAIN QUERY PLAN " + sql, params).fetchall()
    return tuple(str(row[-1]) for row in rows)


def _probe_bounds(start: dt.datetime, end: dt.datetime) -> tuple[str, str]:
    bound_start = _metadata_health_bound(start, name="start")
    bound_end = _metadata_health_bound(end, name="end")
    if bound_start is None or bound_end is None:
        raise ValueError("the bounded probe requires both bounds")
    if start > end:
        raise ValueError("start must not be after end")
    return bound_start, bound_end


def probe_codex_detail_metadata_health(
    *,
    cache_conn: sqlite3.Connection,
    start: dt.datetime,
    end: dt.datetime,
    inventory: "CodexThreadMetadataInventory | None" = None,
    root_scope: "object | None" = None,
) -> CodexProjectMetadataHealth:
    """Count rows in ``[start, end)`` the qualified reader would refuse.

    ``root_scope`` (#1108) withholds retired-root rows from every count, so
    a malformed or undecodable row on a retired root neither forces the
    fallback nor inflates the warning.

    Bounds are REQUIRED and both timezone-aware, unlike
    ``load_codex_project_metadata_health``, which keeps its nullable predicate
    for ``doctor``'s all-history read. The two are separate entry points on
    purpose: they answer questions over different populations, and folding one
    into the other would let a year-old malformed row redefine thirty-day
    aggregate availability.

    The returned partition reports the count under
    ``missing_conversation_key_rows`` because this probe is a single verdict
    rather than a per-cause breakdown; ``incomplete_rows`` is the figure every
    caller reads.
    """
    bound_start, bound_end = _probe_bounds(start, end)
    _register_codex_accounting_probe(cache_conn)
    scope_sql, scope_params = codex_root_scope_sql(root_scope, "entries")
    row = cache_conn.execute(
        _codex_detail_metadata_probe_sql(cache_conn) + scope_sql,
        (bound_start, bound_end, *scope_params),
    ).fetchone()
    if row is None or len(row) != 2:
        raise RuntimeError("Codex detail metadata probe returned no partition")
    try:
        total_rows, unqualifiable_rows = (int(value) for value in row)
    except (TypeError, ValueError) as exc:
        raise RuntimeError("Codex detail metadata probe returned invalid counts") from exc
    if total_rows < 0 or unqualifiable_rows < 0 or unqualifiable_rows > total_rows:
        raise RuntimeError("Codex detail metadata probe partition is invalid")
    undecodable_rows = count_undecodable_codex_metadata_rows(
        cache_conn,
        bound_start=bound_start,
        bound_end=bound_end,
        include_probe_reasons=True,
        inventory=inventory,
        root_scope=root_scope,
    )
    if unqualifiable_rows + undecodable_rows > total_rows:
        raise RuntimeError("Codex detail metadata probe partition is invalid")
    return CodexProjectMetadataHealth(
        total_rows=total_rows,
        qualified_rows=total_rows - unqualifiable_rows - undecodable_rows,
        missing_conversation_key_rows=unqualifiable_rows,
        missing_thread_join_rows=0,
        undecodable_metadata_rows=undecodable_rows,
    )


def explain_codex_detail_metadata_probe(
    *,
    cache_conn: sqlite3.Connection,
    start: dt.datetime,
    end: dt.datetime,
) -> tuple[str, ...]:
    """Return the probe's query plan, so a test can prove it seeks."""
    bound_start, bound_end = _probe_bounds(start, end)
    rows = cache_conn.execute(
        "EXPLAIN QUERY PLAN " + _codex_detail_metadata_probe_sql(cache_conn),
        (bound_start, bound_end),
    ).fetchall()
    return tuple(str(row[-1]) for row in rows)


def _supports_native_file_aliases(cache_conn: sqlite3.Connection) -> bool:
    """Return whether this cache generation can link child files to a root task.

    #846 §4.6, the second taxonomy hole. This used to answer ``False`` both
    when the PRAGMA succeeded and the column was absent, and when the PRAGMA
    itself failed. The two are different facts: the first is an old schema and
    the second is a failed read, and answering "old schema" for a failed read
    silently dropped the inherited alias population from every caller. A
    ``sqlite3.Error`` now propagates, and the combined verdict of §4.6 turns it
    into a transient generation rather than a quietly narrower one.
    """
    columns = cache_conn.execute(
        "PRAGMA table_info(codex_session_files)").fetchall()
    return any(len(row) > 1 and row[1] == "last_native_thread_id" for row in columns)


def _cctally():
    return sys.modules["cctally"]


def _parse_timestamp(value: object) -> dt.datetime:
    # #834 S2 (#829): deterministic. A stored timestamp that will not parse, or
    # that carries no offset, is a property of the ROW; the next refresh reads
    # the same bytes and refuses again.
    try:
        timestamp = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError) as exc:
        raise QualifiedMetadataUnavailable(
            "Codex accounting metadata is unavailable", transient=False) from exc
    if timestamp.tzinfo is None or timestamp.utcoffset() is None:
        raise QualifiedMetadataUnavailable(
            "Codex accounting metadata is unavailable", transient=False)
    return timestamp.astimezone(UTC)


def _metadata_health_bound(value: dt.datetime | None, *, name: str) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must be timezone-aware")
    # Retain the canonical ``+00:00`` representation written by Codex ingest
    # and consumed by the accounting readers: SQLite TEXT bounds must sort in
    # the same encoding for the [start, end) window to remain exact.
    return value.astimezone(UTC).isoformat()


def load_codex_project_metadata_health(
    *,
    cache_conn: sqlite3.Connection,
    start: dt.datetime | None = None,
    end: dt.datetime | None = None,
    inventory: "CodexThreadMetadataInventory | None" = None,
    root_scope: "object | None" = None,
) -> CodexProjectMetadataHealth:
    """Classify retained Codex accounting in one root-qualified SQL read.

    ``root_scope`` (#1108) restricts the partition to the admitted
    population; ``None`` (doctor) keeps every retained row.

    Bounds are both timezone-aware or both omitted; the omitted form serves the
    all-history doctor check.  The output is an exhaustive, mutually-exclusive
    count partition and contains no source or identity data.
    """
    if (start is None) != (end is None):
        raise ValueError("start and end must be supplied together or both omitted")
    bound_start = _metadata_health_bound(start, name="start")
    bound_end = _metadata_health_bound(end, name="end")
    if start is not None and end is not None and start > end:
        raise ValueError("start must not be after end")

    entry_columns = {
        str(row[1]) for row in cache_conn.execute(
            "PRAGMA table_info(codex_session_entries)")
    }
    has_operands = set(_CODEX_TOKEN_OPERANDS).issubset(entry_columns)
    if has_operands:
        _register_codex_accounting_probe(cache_conn)
    native_aliases = _supports_native_file_aliases(cache_conn)
    if has_operands:
        sql = (_CODEX_PROJECT_METADATA_HEALTH_SQL if native_aliases
               else _CODEX_PROJECT_METADATA_HEALTH_LEGACY_SQL)
    else:
        sql = _CODEX_PROJECT_METADATA_HEALTH_PRE_OPERAND_SQL
    scope_sql, scope_params = codex_root_scope_sql(root_scope, "entries")
    row = cache_conn.execute(
        sql + scope_sql,
        (bound_start, bound_start, bound_end, bound_end, *scope_params),
    ).fetchone()
    if row is None or len(row) != (4 if has_operands else 3):
        raise RuntimeError("Codex project metadata health query returned no partition")
    try:
        counts = tuple(int(value) for value in row)
    except (TypeError, ValueError) as exc:
        raise RuntimeError("Codex project metadata health query returned invalid counts") from exc
    return codex_project_metadata_health_from_counts(
        cache_conn,
        counts if has_operands else (*counts, 0),
        include_probe_reasons=has_operands,
        bound_start=bound_start,
        bound_end=bound_end,
        inventory=inventory,
        root_scope=root_scope,
    )


def codex_project_metadata_health_from_counts(
    cache_conn: sqlite3.Connection,
    counts: "tuple[int, int, int, int]",
    *,
    include_probe_reasons: bool,
    bound_start: "str | None" = None,
    bound_end: "str | None" = None,
    inventory: "CodexThreadMetadataInventory | None" = None,
    root_scope: "object | None" = None,
) -> CodexProjectMetadataHealth:
    """Complete the partition from its four SQL counts (total, missing key,
    missing join, malformed). Shared by the one-read loader above and by
    doctor's per-path reuse (#862 I8k), which sums the same counts over the
    ledger's physical paths, so both validate and compose identically."""
    total_rows, missing_key_rows, missing_join_rows, malformed_rows = counts
    has_operands = include_probe_reasons
    # #845 §4.3. The same partition over the same population, with a third
    # reason. Doctor's all-history call omits both timestamp predicates, which
    # is exactly the nullable-bound shape this function already answers for.
    undecodable_rows = count_undecodable_codex_metadata_rows(
        cache_conn,
        bound_start=bound_start,
        bound_end=bound_end,
        include_probe_reasons=has_operands,
        inventory=inventory,
        root_scope=root_scope,
    )
    qualified_rows = (
        total_rows - missing_key_rows - missing_join_rows
        - malformed_rows - undecodable_rows)
    values = (
        total_rows, qualified_rows, missing_key_rows, missing_join_rows,
        undecodable_rows, malformed_rows,
    )
    if any(value < 0 for value in values) or total_rows != sum(values[1:]):
        raise RuntimeError("Codex project metadata health partition is invalid")
    return CodexProjectMetadataHealth(
        total_rows=total_rows,
        qualified_rows=qualified_rows,
        missing_conversation_key_rows=missing_key_rows,
        missing_thread_join_rows=missing_join_rows,
        undecodable_metadata_rows=undecodable_rows,
        malformed_accounting_rows=malformed_rows,
    )


#: The current-shape partition grouped by physical path (#862 I8k). The
#: grouping is the only difference from ``_CODEX_PROJECT_METADATA_HEALTH_SQL``:
#: each count is a per-row CASE, so the per-path counts sum to the whole.
_CODEX_PROJECT_METADATA_PATH_PARTITION_SQL = (
    _CODEX_PROJECT_METADATA_HEALTH_SQL.replace(
        "SELECT\n      COUNT(*) AS total_rows,",
        "SELECT\n      entries.source_root_key, entries.source_path,\n"
        "      COUNT(*) AS total_rows,", 1)
)
if _CODEX_PROJECT_METADATA_PATH_PARTITION_SQL == (
        _CODEX_PROJECT_METADATA_HEALTH_SQL):
    raise RuntimeError("the path partition lost its grouping columns")


def codex_project_metadata_partition_supported(
        cache_conn: sqlite3.Connection) -> bool:
    """Whether the per-path partition reads this store's current shape (the
    accounting operands and native file aliases); any other shape keeps the
    one-read loader."""
    entry_columns = {
        str(row[1]) for row in cache_conn.execute(
            "PRAGMA table_info(codex_session_entries)")
    }
    return (set(_CODEX_TOKEN_OPERANDS).issubset(entry_columns)
            and _supports_native_file_aliases(cache_conn))


def load_codex_project_metadata_path_partition(
    cache_conn: sqlite3.Connection,
    *,
    paths: "Iterable[tuple[str, str]] | None" = None,
) -> "dict[tuple[str, str], tuple[int, int, int, int]]":
    """The all-history partition's four counts per physical path (#862 I8k).

    Keys are ``(COALESCE(source_root_key, ''), source_path)``, the spelling
    the Codex accounting ledger (cache 044) records a dirty path under, so a
    NULL and an empty root share one key exactly as they share one ledger
    row. ``paths`` re-reads only those keys, each through
    ``idx_codex_entries_root_path``; a key with no rows left is absent from
    the result. A root or path stored as anything but text raises
    ``ValueError``: its ledger spelling is not this key, so the caller must
    not reuse a partition containing it.
    """
    _register_codex_accounting_probe(cache_conn)
    bounds = (None, None, None, None)
    if paths is None:
        statements = [(
            _CODEX_PROJECT_METADATA_PATH_PARTITION_SQL
            + " GROUP BY entries.source_root_key, entries.source_path",
            bounds)]
    else:
        statements = []
        for root_key, path in sorted(set(paths)):
            statements.append((
                _CODEX_PROJECT_METADATA_PATH_PARTITION_SQL
                + " AND entries.source_root_key = ?"
                " AND entries.source_path = ?"
                " GROUP BY entries.source_root_key, entries.source_path",
                (*bounds, root_key, path)))
            if root_key == "":
                statements.append((
                    _CODEX_PROJECT_METADATA_PATH_PARTITION_SQL
                    + " AND entries.source_root_key IS NULL"
                    " AND entries.source_path = ?"
                    " GROUP BY entries.source_root_key, entries.source_path",
                    (*bounds, path)))
    partition: "dict[tuple[str, str], tuple[int, int, int, int]]" = {}
    for sql, params in statements:
        for row in cache_conn.execute(sql, params):
            root_key, path = row[0], row[1]
            if root_key is None:
                root_key = ""
            if type(root_key) is not str or type(path) is not str:
                raise ValueError("Codex accounting path is not text")
            counts = tuple(int(value) for value in row[2:])
            if len(counts) != 4:
                raise RuntimeError(
                    "Codex project metadata path partition is malformed")
            prior = partition.get((root_key, path))
            partition[(root_key, path)] = counts if prior is None else tuple(
                a + b for a, b in zip(prior, counts))
    return partition


def load_cached_rooted_codex_accounting_entries(
    start: dt.datetime,
    end: dt.datetime,
    *,
    speed: str,
    cache_conn: sqlite3.Connection,
    source_root_keys: Iterable[str] | None = None,
    account_key: str | None = None,
    root_scope: "object | None" = None,
) -> tuple[RootedCodexAccountingEntry, ...]:
    """Read bounded accounting from one caller-owned cache snapshot only.

    ``root_scope`` (#1108) drops withheld retired-root rows before the
    usability and identity checks; ``None`` keeps every row.

    This reader intentionally never syncs, opens or closes a database, reads
    rollouts, resolves projects, or discovers configured Codex roots.  The
    cached root key plus source path are the dashboard's file identity.  A
    caller can additionally constrain the read to roots that established one
    native cycle; root identities remain internal to this adapter.

    ``account_key`` (#341 Task 4) optionally scopes the read to one account; the
    reserved ``unattributed`` sentinel matches rows whose ``account_key`` is NULL
    (``NULL ≡ unattributed`` — the cache-read rule). ``None`` reads every account
    (byte-stable — the default merged read).
    """
    if start.tzinfo is None or start.utcoffset() is None:
        raise ValueError("start must be timezone-aware")
    if end.tzinfo is None or end.utcoffset() is None:
        raise ValueError("end must be timezone-aware")
    if end <= start:
        raise ValueError("end must be after start")
    root_keys = (
        tuple(sorted({key for key in source_root_keys if isinstance(key, str) and key}))
        if source_root_keys is not None else ()
    )
    if source_root_keys is not None and not root_keys:
        return ()
    root_predicate = (
        "AND source_root_key IN (" + ", ".join("?" for _ in root_keys) + ")"
        if source_root_keys is not None else ""
    )
    account_params: tuple = ()
    if account_key is None:
        account_predicate = ""
    elif account_key == _lib_accounts.UNATTRIBUTED:
        account_predicate = "AND (account_key IS NULL OR account_key = ?)"
        account_params = (_lib_accounts.UNATTRIBUTED,)
    else:
        account_predicate = "AND account_key = ?"
        account_params = (account_key,)
    _require_codex_service_tier(cache_conn, speed=speed)
    try:
        rows = tuple(cache_conn.execute(
            _ROOTED_CODEX_ACCOUNTING_ENTRIES_SQL.format(
                root_predicate=root_predicate, account_predicate=account_predicate),
            (
                start.astimezone(UTC).isoformat(), end.astimezone(UTC).isoformat(),
                *root_keys, *account_params,
            ),
        ))
    except sqlite3.Error as exc:
        raise QualifiedMetadataUnavailable("Codex accounting metadata is unavailable") from exc

    result: list[RootedCodexAccountingEntry] = []
    for row in rows:
        if root_scope is not None and codex_row_withheld(
            root_scope, row[3], row[2]
        ):
            continue
        # A corrupt operand cannot contribute cost or tokens. The generation's
        # bounded probes count this physical row once; keep every other row.
        if not _codex_accounting_row_usable(
            row[0], row[5], row[6], row[7], row[8], row[9],
        ):
            continue
        try:
            (
                timestamp_raw, session_id_raw, source_path_raw, source_root_key_raw,
                model_raw, input_raw, cached_input_raw, output_raw, reasoning_raw,
                total_raw, account_key_raw, conversation_key_raw, service_tier,
            ) = row
            source_path = source_path_raw if isinstance(source_path_raw, str) else ""
            source_root_key = source_root_key_raw if isinstance(source_root_key_raw, str) else ""
            if not source_path or not source_root_key:
                raise ValueError("rooted accounting identity is absent")
            entry_account_key = (
                account_key_raw if isinstance(account_key_raw, str) and account_key_raw
                else _lib_accounts.UNATTRIBUTED
            )
            model = str(model_raw)
            input_tokens = int(input_raw)
            cached_input_tokens = int(cached_input_raw)
            output_tokens = int(output_raw)
            reasoning_output_tokens = int(reasoning_raw)
            total_tokens = int(total_raw)
            cost_usd = _calculate_codex_entry_cost(
                model,
                input_tokens,
                cached_input_tokens,
                output_tokens,
                reasoning_output_tokens,
                speed=codex_entry_speed(speed, service_tier),
            )
        except (TypeError, ValueError, OverflowError) as exc:
            raise QualifiedMetadataUnavailable("Codex accounting metadata is unavailable") from exc
        result.append(RootedCodexAccountingEntry(
            timestamp=_parse_timestamp(timestamp_raw),
            session_id=str(session_id_raw or ""),
            source_path=source_path,
            source_root_key=source_root_key,
            model=model,
            input_tokens=input_tokens,
            cached_input_tokens=cached_input_tokens,
            output_tokens=output_tokens,
            reasoning_output_tokens=reasoning_output_tokens,
            total_tokens=total_tokens,
            cost_usd=cost_usd,
            account_key=entry_account_key,
            service_tier=service_tier,
            conversation_key=(
                conversation_key_raw
                if isinstance(conversation_key_raw, str) else ""
            ),
        ))
    return tuple(result)


def has_cached_codex_accounting_entries(
    *, cache_conn: sqlite3.Connection, root_scope: "object | None" = None,
) -> bool:
    """Return whether any retained Codex accounting exists without range filtering.

    This intentionally tiny caller-owned cache read lets a missing native cycle
    fail closed even when the dashboard's visible or budget range is empty.
    It neither resolves roots nor reads rollout files. ``root_scope``
    (#1108) counts only admitted rows; without it the statement is unchanged.
    """
    scope_sql, scope_params = codex_root_scope_sql(root_scope, "entries")
    try:
        if not scope_sql:
            return cache_conn.execute(
                "SELECT 1 FROM codex_session_entries LIMIT 1"
            ).fetchone() is not None
        return cache_conn.execute(
            "SELECT 1 FROM codex_session_entries AS entries WHERE 1"
            + scope_sql + " LIMIT 1", scope_params,
        ).fetchone() is not None
    except sqlite3.Error as exc:
        raise QualifiedMetadataUnavailable("Codex accounting metadata is unavailable") from exc


def _project_label(value: object) -> str:
    """Render only a basename-like label; absolute paths remain internal."""
    raw = str(value).strip()
    normalized = raw.replace("\\", "/")
    if normalized in {"", "/"}:
        return "(root)" if normalized == "/" else "(unassigned)"
    parts = tuple(part for part in normalized.split("/") if part)
    # A cwd that is exactly a user home directory must never turn the local
    # account name into a public project label.  Keep the generic token too so
    # it remains safe for fixture homes and Windows rollouts.
    if (
        len(parts) == 2 and parts[0] in {"Users", "home"}
    ) or (
        len(parts) == 3 and parts[-2] in {"Users", "home"}
    ):
        return "(home)"
    return parts[-1] if parts else "(unassigned)"


def _git_resolved_key(value: object) -> str | None:
    """Return a non-renderable identity for valid S1 git metadata."""
    if not isinstance(value, str) or not value:
        return None
    try:
        decoded = json.loads(value)
    except (TypeError, ValueError):
        return None
    if not isinstance(decoded, dict) or not decoded:
        return None
    canonical = json.dumps(decoded, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return "git:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class _CodexProjectResolution:
    """The per-entry project precedence, stated ONCE (#815).

    Per entry the precedence is: thread ``cwd``, then inherited ``cwd``, then
    thread ``git_json``, then inherited ``git_json``, then ``(unassigned)``.
    The first two outrank BOTH git members because ``cwd = row["cwd"] or
    inherited["cwd"]`` is evaluated before either ``git_json`` is consulted —
    so a thread carrying no ``cwd`` and a direct ``git_json`` resolving to
    project A, read through a path whose inherited ``cwd`` resolves to project
    B, belongs to B.

    Extracted so that the scoped project read resolves keys through exactly the
    same code the unscoped qualifier uses. Two implementations of this
    precedence is the shape in which one of them silently stops matching the
    other, and here that would mean a project detail quietly losing rows.

    The caches are the ones the qualifier already kept: there are 337 distinct
    working directories on the production store against 216,165 accounting
    rows, so the per-``cwd`` cache does almost all the work.
    """

    __slots__ = ("_group", "_resolver_cache", "_by_cwd", "_by_git_json")

    def __init__(
        self, group: str = "git-root",
        resolver_cache: "dict[object, object] | None" = None,
    ) -> None:
        self._group = group
        # #1059: the owner's dashboard loads pass an observing memo so every
        # spelling this resolution visits is registered for the regroup
        # sweep; every other caller keeps a private plain dict.
        self._resolver_cache: dict[object, object] = (
            {} if resolver_cache is None else resolver_cache)
        self._by_cwd: dict[str, object] = {}
        self._by_git_json: dict[str, str | None] = {}

    def resolve(self, cwd: object, git_json: object) -> tuple[str, str]:
        """Return ``(resolved_key, project_label)`` for one already-merged pair."""
        if isinstance(cwd, str) and cwd:
            project = self._by_cwd.get(cwd)
            if project is None:
                project = _cctally()._resolve_project_key(
                    cwd, self._group, self._resolver_cache)
                self._by_cwd[cwd] = project
            cwd_label = _project_label(cwd)
            return project.bucket_path, (
                cwd_label if cwd_label in {"(home)", "(root)"}
                else _project_label(project.display_key)
            )
        if isinstance(git_json, str) and git_json not in self._by_git_json:
            self._by_git_json[git_json] = _git_resolved_key(git_json)
        git_key = (
            self._by_git_json.get(git_json) if isinstance(git_json, str) else None
        )
        if git_key is None:
            return "(unassigned)", "(unassigned)"
        return git_key, "Git project"

    def project_key(self, root_key: str, cwd: object, git_json: object) -> str:
        """The opaque key one metadata pair resolves to, under one root."""
        resolved, _label = self.resolve(cwd, git_json)
        return opaque_project_key("codex", root_key, resolved)


def _require_joined_metadata(row: sqlite3.Row) -> tuple[str, str]:
    root_key = row["source_root_key"]
    conversation_key = row["conversation_key"]
    if (
        not isinstance(root_key, str) or not root_key
        or not isinstance(conversation_key, str) or not conversation_key
        or row["joined_conversation_key"] != conversation_key
        or row["joined_source_root_key"] != root_key
    ):
        # #834 S2 (#829): deterministic. A missing key or an absent same-root
        # thread join is a property of the ROW, and rebuilding the Codex cache
        # is its remedy.
        raise QualifiedMetadataUnavailable(
            "Codex qualified project metadata is unavailable", transient=False)
    return root_key, conversation_key


def _load_qualified_codex_rows(
    conn: sqlite3.Connection, start: dt.datetime, end: dt.datetime,
    identities: "tuple[tuple[str, str], ...] | None",
) -> tuple:
    """The qualified accounting rows of ``[start, end)``, in
    ``(timestamp_utc, source_root_key, conversation_key, id)`` order: the whole
    window, or only the given dirty ``(root, path)`` identities.

    The window read streams in that order from
    ``idx_codex_entries_ts_root_conversation``. The dirty-path read seeks
    ``idx_codex_entries_root_path`` instead and is ordered here, in Python, over
    the rows it returns whole anyway (#901 Amendment 19 T1); the rows keep the
    connection's row factory.
    """
    params: tuple[object, ...] = (
        start.astimezone(UTC).isoformat(), end.astimezone(UTC).isoformat(),
        *(value for identity in (identities or ()) for value in identity),
    )
    if identities is None:
        return tuple(conn.execute(_QUALIFIED_CODEX_ENTRIES_SQL, params))
    rows = conn.execute(
        _qualified_codex_path_entries_sql(len(identities)), params).fetchall()
    rows.sort(key=_qualified_codex_row_order)
    return tuple(rows)


def load_qualified_codex_entries(
    start: dt.datetime,
    end: dt.datetime,
    *,
    speed: str,
    sync: bool = True,
    group: str = "git-root",
    cache_conn: sqlite3.Connection | None = None,
    source_identities: Iterable[tuple[str, str]] | None = None,
    inventory: "CodexThreadMetadataInventory | None" = None,
    _on_sync: "Callable[[object], object] | None" = None,
    project_resolver_cache: "dict[object, object] | None" = None,
    root_scope: "object | None" = None,
    current_roots_only: bool = False,
) -> tuple[QualifiedCodexEntry, ...]:
    """Load exactly one bounded, root-qualified Codex accounting read.

    The S1 cache is the sole metadata source.  Unlike unqualified Codex
    accounting readers, this adapter deliberately has no direct-rollout fallback:
    without the relational conversation join it cannot safely attribute projects.

    ``current_roots_only`` (#1108, the CLI twin of ``get_codex_entries``)
    withholds retired-root rows when no ``root_scope`` is given: the scope
    comes from this call's own whole-walk sync, else canonical discovery, and
    is ``None`` (nothing read differently) when no retained root lies outside
    the configured roots.

    An owner function (#787 / #861 census): it may open the owner cache
    connection and sync. A query caller uses `query_qualified_codex_entries`,
    which shares the read kernel and never opens or syncs.
    """
    if cache_conn is not None and sync:
        _qualified_window_identities(start, end, source_identities)
        raise ValueError("cache_conn requires sync=False")
    identities = _qualified_window_identities(start, end, source_identities)
    if identities == ():
        return ()

    c = _cctally()
    owns_conn = cache_conn is None
    if owns_conn:
        try:
            conn = c.open_cache_db()
        except (OSError, sqlite3.Error) as exc:
            raise QualifiedMetadataUnavailable("Codex qualified project metadata is unavailable") from exc
    else:
        conn = cache_conn
    previous_row_factory = conn.row_factory
    try:
        stats = None
        if sync:
            cache_mod = c._load_sibling("_cctally_cache")
            with report_owned_scope():  # #1195 6.14
                stats, conn = cache_mod._run_cache_operation_with_recovery(
                    conn,
                    lambda active_conn: cache_mod.discovery_sync(
                        active_conn, "codex", "accounting", role="one_shot",
                        sync_fn=lambda conn, **kw: c.sync_codex_cache(
                            conn, **kw)).stats,
                    origin="source.analytics.codex_sync",
                )
            if stats.lock_contended:
                raise QualifiedMetadataUnavailable("Codex qualified project metadata is unavailable")
            if _on_sync is not None:
                _on_sync(stats)
        if current_roots_only and root_scope is None:
            root_scope = codex_cli_read_scope(
                lambda keys: codex_withholding_candidates(conn, keys),
                sync_stats=stats)
        rows, inherited_metadata = _read_qualified_codex_rows(
            conn, start, end, identities, inventory, speed=speed, root_scope=root_scope)
    except Exception as exc:
        # #1106 6.7: a busy ingest is the totals outcome, never the
        # unavailable-metadata state whose unqualified retry would wait again.
        # #1195 6.14: either provider's cache busy (a Claude operation the
        # sync's reconciliation replayed), or one the correction-recovery
        # retry wrapped.
        if find_cache_busy_cause(exc) is not None:
            raise CodexTotalsBusy() from exc
        if isinstance(exc, sqlite3.Error):
            raise QualifiedMetadataUnavailable("Codex qualified project metadata is unavailable") from exc
        raise
    finally:
        if owns_conn:
            conn.close()
        else:
            conn.row_factory = previous_row_factory

    return _qualify_codex_rows(
        rows, inherited_metadata, speed=speed, group=group,
        projects=_CodexProjectResolution(
            group, resolver_cache=project_resolver_cache),
    )


def query_qualified_codex_entries(
    start: dt.datetime,
    end: dt.datetime,
    *,
    speed: str,
    cache_conn: sqlite3.Connection | None = None,
    sync: bool = False,
    group: str = "git-root",
    source_identities: Iterable[tuple[str, str]] | None = None,
    inventory: "CodexThreadMetadataInventory | None" = None,
    project_resolver_cache: "dict[object, object] | None" = None,
    root_scope: "object | None" = None,
) -> tuple[QualifiedCodexEntry, ...]:
    """`load_qualified_codex_entries` for a query caller (#787 / #861 spec
    5.11): the same bounded read and qualification over the caller's cache
    query session (or, with no ``cache_conn``, one cache query session of its
    own), with no owner open and no sync. ``sync`` is accepted for call-shape
    parity and must be false."""
    if sync:
        raise ValueError("a query read never syncs")
    identities = _qualified_window_identities(start, end, source_identities)
    if identities == ():
        return ()
    owns_conn = cache_conn is None
    if owns_conn:
        import _cctally_store_access
        try:
            cache_conn = _cctally_store_access.held_session("cache")
        except (OSError, sqlite3.Error) as exc:
            raise QualifiedMetadataUnavailable("Codex qualified project metadata is unavailable") from exc
    previous_row_factory = cache_conn.row_factory
    try:
        rows, inherited_metadata = _read_qualified_codex_rows(
            cache_conn, start, end, identities, inventory,
            speed=speed, root_scope=root_scope)
    except sqlite3.Error as exc:
        raise QualifiedMetadataUnavailable("Codex qualified project metadata is unavailable") from exc
    finally:
        if owns_conn:
            cache_conn.close()
        else:
            cache_conn.row_factory = previous_row_factory
    return _qualify_codex_rows(
        rows, inherited_metadata, speed=speed, group=group,
        projects=_CodexProjectResolution(
            group, resolver_cache=project_resolver_cache),
    )


def _qualified_window_identities(start, end, source_identities):
    """Validate a qualified read's window; return its normalized source
    identities (``None`` for every source, ``()`` for an empty set)."""
    if start.tzinfo is None or start.utcoffset() is None:
        raise ValueError("start must be timezone-aware")
    if end.tzinfo is None or end.utcoffset() is None:
        raise ValueError("end must be timezone-aware")
    if end <= start:
        raise ValueError("end must be after start")
    if source_identities is None:
        return None
    return tuple(sorted({
        (str(root), str(path)) for root, path in source_identities
        if str(root) and str(path)
    }))


def _read_qualified_codex_rows(conn, start, end, identities, inventory, *,
                               speed="auto", root_scope=None):
    """The qualified read kernel both entry points share: the bounded rows
    and the inherited thread metadata, on ``conn`` (rows as `sqlite3.Row`).

    ``root_scope`` (#1108) drops withheld retired-root rows before
    qualification, so a withheld malformed row cannot raise; the SQL text is
    unchanged."""
    _require_codex_service_tier(conn, speed=speed)
    conn.row_factory = sqlite3.Row
    rows = _load_qualified_codex_rows(conn, start, end, identities)
    if root_scope is not None:
        rows = tuple(
            row for row in rows
            if not codex_row_withheld(
                root_scope, row["source_root_key"], row["source_path"]))
    # §4.3: one inventory read per build. The caller supplies the build's
    # own inventory when it has one; its alias leg is unbounded, which is a
    # SUPERSET of the `paths=identities` leg this read would have loaded,
    # and every lookup below is by identity, so the wider map answers each
    # row identically.
    inherited_metadata = (
        load_codex_thread_metadata_inventory(conn, paths=identities)
        if inventory is None else inventory
    ).inherited_by_path
    return rows, inherited_metadata


def _qualify_codex_rows(
    rows, inherited_metadata, *, speed: str, group: str = "git-root",
    projects: "_CodexProjectResolution | None" = None,
) -> tuple[QualifiedCodexEntry, ...]:
    """Turn accounting rows plus their metadata into qualified entries.

    The one implementation of the per-entry qualification, shared by the
    unscoped year-long read and the project-scoped read (#815), so a scoped
    request can never assign a row differently from the unscoped one.
    """
    c = _cctally()
    if projects is None:
        projects = _CodexProjectResolution(group)
    result: list[QualifiedCodexEntry] = []
    for row in rows:
        root_key = row["source_root_key"]
        conversation_key = row["conversation_key"]
        inherited = inherited_metadata.get((str(root_key or ""), str(row["source_path"] or "")))
        try:
            root_key, conversation_key = _require_joined_metadata(row)
        except QualifiedMetadataUnavailable:
            if (
                inherited is None
                or not isinstance(root_key, str) or not root_key
                or not isinstance(conversation_key, str) or not conversation_key
            ):
                raise
        # #845 §4.1/§4.2. The two thread columns arrive as BLOBs and are
        # decoded field by field, so one undecodable byte no longer fails the
        # statement that selected it. An entry whose resolver path REACHES an
        # undecodable field cannot be attributed, and this reader has no
        # partial-result carrier, so it refuses the whole read — the same
        # deterministic refusal `_parse_timestamp` and the cost operands
        # already use. It does not skip the row.
        direct = decode_codex_project_metadata(
            row["cwd_blob"], row["git_json_blob"])
        if codex_metadata_is_malformed(direct, inherited):
            raise QualifiedMetadataUnavailable(
                "Codex qualified project metadata is unavailable",
                transient=False)
        cwd = direct.cwd or (inherited.cwd if inherited is not None else None)
        git_json = direct.git_json or (
            inherited.git_json if inherited is not None else None)
        resolved_key, project_label = projects.resolve(cwd, git_json)
        try:
            timestamp = _parse_timestamp(row["timestamp_utc"])
            input_tokens = int(row["input_tokens"])
            cached_input_tokens = int(row["cached_input_tokens"])
            output_tokens = int(row["output_tokens"])
            reasoning_output_tokens = int(row["reasoning_output_tokens"])
            total_tokens = int(row["total_tokens"])
            cost_usd = c._calculate_codex_entry_cost(
                str(row["model"]), input_tokens,
                cached_input_tokens, output_tokens,
                reasoning_output_tokens, speed=codex_entry_speed(speed, row["service_tier"]),
            )
        except (TypeError, ValueError, OverflowError) as exc:
            # #834 S2 (#829): deterministic. A stored token operand `int()`
            # refuses is a property of the ROW.
            raise QualifiedMetadataUnavailable(
                "Codex qualified accounting is unavailable", transient=False) from exc
        result.append(QualifiedCodexEntry(
            timestamp=timestamp,
            session_id=str(row["session_id"] or ""),
            source_path=str(row["source_path"] or ""),
            source_root_key=root_key,
            conversation_key=conversation_key,
            project_key=opaque_project_key("codex", root_key, resolved_key),
            project_label=project_label,
            model=str(row["model"]),
            input_tokens=input_tokens,
            cached_input_tokens=cached_input_tokens,
            output_tokens=output_tokens,
            reasoning_output_tokens=reasoning_output_tokens,
            total_tokens=total_tokens,
            cost_usd=cost_usd,
            # NULL ≡ unattributed — the cache-read rule (#416 §5.2). Carried,
            # never grouped; see the field's comment on `QualifiedCodexEntry`.
            account_key=str(row["account_key"] or _lib_accounts.UNATTRIBUTED),
            cache_entry_id=int(row["cache_entry_id"]),
            service_tier=row["service_tier"],
        ))
    return tuple(result)


def _require_sql_replace(sql: str, marker: str, replacement: str) -> str:
    """Rewrite ``marker`` in ``sql``, refusing when it is not there.

    A silent ``str.replace`` no-op is the failure mode this guards. Both scoped
    constants below are derived from ``_QUALIFIED_CODEX_ENTRIES_SQL`` by
    rewriting three markers in it. Reflow that constant — re-indent it, move its
    ``ORDER BY``, rename its index hint — and every replacement quietly matches
    nothing: the derived statement keeps the year-wide `WHERE`, loses its
    identity predicate, and is then executed with FOUR bound parameters against
    TWO placeholders. That is an unscoped read plus a binding error, arriving at
    import time with no diagnostic naming the constant that moved.
    """
    if marker not in sql:
        raise AssertionError(
            "_QUALIFIED_CODEX_ENTRIES_SQL no longer contains the marker "
            f"{marker!r}; the scoped Codex accounting statements are derived "
            "from it by rewriting that text, so a reflow of that constant must "
            "be mirrored here rather than left to no-op into an unscoped read"
        )
    return sql.replace(marker, replacement)


#: The accounting read, re-shaped to seek ONE cache identity. Both forms keep
#: the qualifier's own SELECT list and its `LEFT JOIN` verbatim, so a scoped
#: row arrives in exactly the shape `_qualify_codex_rows` expects.
#:
#: ONE QUERY PER IDENTITY, never a disjunction over all of them. A
#: multi-identity `OR` predicate makes SQLite abandon the index and scan the
#: table — the reason `_cctally_quota.load_codex_quota_observations` issues one
#: shard per physical group, and the reason
#: `tests/test_codex_entries_root_path_index.py` exists at all. A scan hiding
#: behind a correct row count is invisible to a materialisation counter, so
#: both shapes below carry an `EXPLAIN QUERY PLAN` regression.
#:
#: THE `ORDER BY` COMES OFF. The unscoped statement orders its rows because it
#: is the whole population; each shard here is one of many whose union
#: `load_codex_project_scoped_entries` re-sorts in Python anyway, so a SQL sort
#: is superseded the moment it returns. It is not free: the forced `INDEXED BY`
#: cannot supply that order, so SQLite builds a temporary B-tree per shard to
#: produce an ordering nothing reads.
_CONVERSATION_SCOPED_CODEX_ENTRIES_SQL = _require_sql_replace(
    _require_sql_replace(
        _require_sql_replace(
            _QUALIFIED_CODEX_ENTRIES_SQL,
            "INDEXED BY idx_codex_entries_ts_root_conversation",
            "INDEXED BY idx_codex_entries_conversation",
        ),
        "     WHERE entries.timestamp_utc >= ?",
        "     WHERE entries.conversation_key = ?\n"
        "       AND entries.source_root_key = ?\n"
        "       AND entries.timestamp_utc >= ?",
    ),
    "     ORDER BY entries.timestamp_utc ASC, entries.source_root_key ASC,\n"
    "              entries.conversation_key ASC, entries.id ASC\n",
    "",
)

_ROOT_PATH_SCOPED_CODEX_ENTRIES_SQL = _require_sql_replace(
    _require_sql_replace(
        _require_sql_replace(
            _QUALIFIED_CODEX_ENTRIES_SQL,
            "INDEXED BY idx_codex_entries_ts_root_conversation",
            "INDEXED BY idx_codex_entries_root_path",
        ),
        "     WHERE entries.timestamp_utc >= ?",
        "     WHERE entries.source_root_key = ?\n"
        "       AND entries.source_path = ?\n"
        "       AND entries.timestamp_utc >= ?",
    ),
    "     ORDER BY entries.timestamp_utc ASC, entries.source_root_key ASC,\n"
    "              entries.conversation_key ASC, entries.id ASC\n",
    "",
)


def resolve_codex_project_scope(
    conn, matches_project_key, *, group: str = "git-root",
) -> "tuple[tuple[tuple[str, str], ...], tuple[tuple[str, str], ...], dict]":
    """Stage one: which cache identities can carry the requested project (#815)?

    ``matches_project_key`` is a predicate over the OPAQUE project key rather
    than a value, because the dashboard identifies a project by
    ``dashboard_resource_key``, which is a non-reversible digest OVER that
    opaque key. Neither identifier can be turned back into the other, so the
    only way to decide membership is to derive a candidate's opaque key and let
    the caller say whether it is the one requested.

    ``opaque_project_key`` is not reversible, so the requested key cannot
    become a SQL predicate. It has to be re-derived over the metadata tables
    and compared — roughly 5,637 rows against 216,165 accounting rows on the
    production store, with at most 337 git-root resolutions. Spec §4.6 accepts
    that metadata read as disclosed resolution evidence.

    Returns ``(conversations, paths, inherited_metadata)``: the
    ``(source_root_key, conversation_key)`` identities to seek, the
    ``(source_root_key, source_path)`` identities to seek, and the inherited
    map stage two needs to qualify whatever it finds.

    WHY TWO SHARDS AND WHY THEY ARE COMPLETE. An entry's key is
    ``combined(thread, inherited)`` under the precedence in
    ``_CodexProjectResolution``. That value differs from the thread's own key
    only when the thread carries no ``cwd`` AND the inherited row supplies one,
    or when neither carries a ``cwd`` and only the inherited row carries a
    ``git_json`` — and in both of those cases the result is exactly the
    inherited row's OWN key. So every eligible entry is reachable either from a
    thread whose own metadata resolves to the request, or from an aliased path
    whose own metadata does. That is what keeps the case the review
    constructed: a thread with no ``cwd`` and a direct ``git_json`` resolving
    to project A, read through a path whose inherited ``cwd`` resolves to
    project B, belongs to B and is found through the path shard.

    Both shards deliberately OVER-collect — an entry of a listed conversation
    read through a path that reassigns it is selected here and dropped later.
    Stage two re-qualifies every row and gates on the resolved key, so
    over-collection costs rows read and never correctness. Under-collection
    would silently lose a project's spend, which is why the shards are derived
    from the precedence rather than from a guess about which is "the" axis.
    """
    projects = _CodexProjectResolution(group)
    previous_row_factory = conn.row_factory
    try:
        # Set here rather than assumed, so this resolver is usable on a plain
        # caller-owned connection as well as inside the scoped read.
        conn.row_factory = sqlite3.Row
        inventory = load_codex_thread_metadata_inventory(conn)
    finally:
        conn.row_factory = previous_row_factory
    conversations: list[tuple[str, str]] = []
    for (root_key, conversation_key), direct in (
        inventory.direct_by_conversation.items()
    ):
        # #845 §4.1. A thread whose own resolver path reaches an undecodable
        # field resolves to nothing, so it can carry no request. Handing its
        # decoded `None` fields to the resolver would answer `(unassigned)`
        # and select the conversation for an unrelated request.
        if codex_metadata_is_malformed(direct, None):
            continue
        if matches_project_key(
            projects.project_key(root_key, direct.cwd, direct.git_json)
        ):
            conversations.append((root_key, conversation_key))
    paths: list[tuple[str, str]] = []
    for (root_key, path), inherited in inventory.inherited_by_path.items():
        if codex_metadata_is_malformed(None, inherited):
            continue
        if matches_project_key(projects.project_key(
            root_key, inherited.cwd, inherited.git_json,
        )):
            paths.append((root_key, path))
    return (
        tuple(sorted(set(conversations))), tuple(sorted(set(paths))),
        inventory.inherited_by_path,
    )


#: The accounting read of given entry ids (``__IDS__``: their placeholders)
#: inside the cold scoped reads' text window, the qualifier's own SELECT
#: list and join: the projected Codex project detail's base-row fetch.
_ID_SCOPED_CODEX_ENTRIES_SQL = _require_sql_replace(
    _require_sql_replace(
        _require_sql_replace(
            _QUALIFIED_CODEX_ENTRIES_SQL,
            "INDEXED BY idx_codex_entries_ts_root_conversation",
            "",
        ),
        "     WHERE entries.timestamp_utc >= ?",
        "     WHERE entries.id IN (__IDS__)\n"
        "       AND entries.timestamp_utc >= ?",
    ),
    "     ORDER BY entries.timestamp_utc ASC, entries.source_root_key ASC,\n"
    "              entries.conversation_key ASC, entries.id ASC\n",
    "",
)


def _projected_codex_project_rows(
    conn, start: dt.datetime, end: dt.datetime, *, matches_project_key,
    projects: "_CodexProjectResolution", root_scope,
) -> "tuple[dict[int, sqlite3.Row], dict] | None":
    """The rows the cold two-stage project read selects, and the inherited
    metadata of their paths, over a matching Codex cut (#862 T12, §5.8);
    None for the cold read.

    The identities whose activity overlaps the window come from
    ``codex_metadata_class`` (``codex_window_identities``; an expired one is
    never visited). Each is kept exactly when the cold stage one would
    reach it: its conversation's own thread metadata resolves to the
    requested project (the conversation shard), or its path's inherited
    metadata does (the path shard), both resolved live through the
    qualifier's resolution, so a #1059 filesystem regroup moves them exactly
    as it moves the cold read; the stored project key is never consulted.
    Threads are read by primary key and a path's inherited winner through
    the ``codex_thread_alias`` membership, never the whole tables. A kept
    identity's rows are read by time-range seeks (``codex_entry_order``)
    and fetched by id under the cold text predicate, so the same rows reach
    the same qualification and final gate, refusals included.

    A refused row (``rm.codex_row_usable``) reaches no projection; when one
    in the window belongs to an identity the cold read would select, the
    cold read answers, so its refusal is the route's."""
    import _cctally_read_model_query as rmq
    start_utc = start.astimezone(UTC)
    end_utc = end.astimezone(UTC)
    start_iso = start_utc.isoformat()
    end_iso = end_utc.isoformat()
    # Whole-second text bounds widened outward (the shared range contract,
    # `rm.outward_text_bounds`): every row the text predicate admits.
    lo_us = rmq.to_us(start_utc.replace(microsecond=0)) - 1_000_000
    hi_us = rmq.to_us(end_utc.replace(microsecond=0)) + 2_000_000
    aliases = _supports_native_file_aliases(conn)
    direct_memo: "dict[tuple[str, str], object]" = {}
    inherited_memo: "dict[tuple[str, str], object]" = {}

    def read(cut):
        def direct(root: str, conversation: str):
            key = (root, conversation)
            if key not in direct_memo:
                row = conn.execute(
                    "SELECT CAST(cwd AS BLOB), CAST(git_json AS BLOB)"
                    " FROM codex_conversation_threads"
                    " WHERE conversation_key = ? AND source_root_key = ?",
                    (conversation, root)).fetchone()
                direct_memo[key] = (
                    None if row is None
                    else decode_codex_project_metadata(row[0], row[1]))
            return direct_memo[key]

        def inherited(root: str, path: str):
            # `load_codex_thread_metadata_inventory`'s alias leg for one
            # path: its file alias's native id, and the best thread sharing
            # it (`_alias_winner_sort_key`, unique by conversation key).
            key = (root, path)
            if key not in inherited_memo:
                found = None
                row = conn.execute(
                    "SELECT source_root_key, last_native_thread_id"
                    " FROM codex_session_files WHERE path = ?",
                    (path,)).fetchone() if aliases else None
                native = "" if row is None else str(row[1] or "")
                if row is not None and str(row[0] or "") == root and native:
                    threads = rmq.codex_alias_threads(cut, root, native)
                    if threads:
                        best = max(threads, key=lambda t: (
                            _alias_winner_sort_key(t[0], t[1])))
                        found = decode_codex_project_metadata(
                            best[2], best[3])
                inherited_memo[key] = found
            return inherited_memo[key]

        def selected(root, conversation, path) -> bool:
            if codex_row_withheld(root_scope, root, path):
                return False
            root_text = str(root or "")
            conversation_text = str(conversation or "")
            path_text = str(path or "")
            if root_text and conversation_text:
                own = direct(root_text, conversation_text)
                if (own is not None
                        and not codex_metadata_is_malformed(own, None)
                        and matches_project_key(projects.project_key(
                            root_text, own.cwd, own.git_json))):
                    return True
            if root_text and path_text:
                from_path = inherited(root_text, path_text)
                if (from_path is not None
                        and not codex_metadata_is_malformed(None, from_path)
                        and matches_project_key(projects.project_key(
                            root_text, from_path.cwd, from_path.git_json))):
                    return True
            return False

        for identity in sorted(
                rmq.codex_refused_identities(
                    cut, rmq.Window.half_open_text(start_utc, end_utc),
                    root_scope=root_scope),
                key=repr):
            if selected(*identity):
                return None
        ids: "set[int]" = set()
        kept_paths: "set[tuple[str, str]]" = set()
        for identity in rmq.codex_window_identities(cut, lo_us, hi_us):
            if not selected(*identity):
                continue
            ids.update(rmq.codex_identity_entry_ids(
                cut, identity, lo_us, hi_us))
            kept_paths.add((str(identity[0] or ""), str(identity[2])))
        rows: "dict[int, sqlite3.Row]" = {}
        ordered = sorted(ids)
        for i in range(0, len(ordered), 500):
            chunk = ordered[i:i + 500]
            for row in conn.execute(
                    _ID_SCOPED_CODEX_ENTRIES_SQL.replace(
                        "__IDS__", ", ".join("?" for _ in chunk)),
                    (*chunk, start_iso, end_iso)):
                rows[int(row["cache_entry_id"])] = row
        inherited_metadata = {}
        for path_key in sorted(kept_paths):
            value = inherited(*path_key)
            if value is not None:
                inherited_metadata[path_key] = value
        return rows, inherited_metadata

    try:
        with rmq.route_cut(("codex",), conn=conn):
            found = rmq.read_through("codex", read)
    except rmq.CutMoved:
        return None
    if found is rmq.MISS:
        return None
    return found


def load_codex_project_scoped_entries(
    start: dt.datetime,
    end: dt.datetime,
    *,
    speed: str,
    matches_project_key,
    cache_conn,
    group: str = "git-root",
    root_scope: "object | None" = None,
) -> tuple[QualifiedCodexEntry, ...]:
    """One project's qualified accounting, without loading the year (#815).

    ``root_scope`` (#1108) drops withheld retired-root rows before
    qualification, exactly as the unscoped qualified kernel does.

    BOTH STAGES RUN UNDER ONE EXPLICIT READ TRANSACTION. Python's ``sqlite3``
    driver does not begin a transaction for a ``SELECT`` — this repository
    records that at ``bin/_cctally_cache.py:7607`` — and the detail route's
    context opener merely opens a connection. A cache writer can therefore
    commit a new conversation belonging to this project between the two
    stages: the single joined statement the unscoped read issues would see
    both the thread and its entries, while a staged selector whose identity set
    came from the earlier statement would miss the entries. Silently
    under-reporting during ingest is worse than being slow.

    THE TRANSACTION IS HELD ACROSS FILESYSTEM CALLS, which is a residual rather
    than an oversight (spec §9). Stage one resolves each distinct ``cwd``
    through ``_resolve_project_key``, which calls ``os.path.realpath`` and
    walks parents with ``os.path.exists`` — up to 337 distinct working
    directories on the production store. In WAL mode a held read transaction
    blocks checkpointing, and this repository already carries a cache.db
    WAL-bloat incident. The measured whole-route cost is 68.6 ms, so the window
    is small, but on a slow or network-backed path a single ``realpath`` can
    block for much longer. The per-``cwd`` resolver cache is what keeps the
    call count near the number of distinct directories rather than the number
    of threads.
    """
    if start.tzinfo is None or start.utcoffset() is None:
        raise ValueError("start must be timezone-aware")
    if end.tzinfo is None or end.utcoffset() is None:
        raise ValueError("end must be timezone-aware")
    if end <= start:
        raise ValueError("end must be after start")

    conn = cache_conn
    previous_row_factory = conn.row_factory
    started_transaction = False
    try:
        if not conn.in_transaction:
            conn.execute("BEGIN")
            started_transaction = True
        _require_codex_service_tier(conn, speed=speed)
        conn.row_factory = sqlite3.Row
        start_iso = start.astimezone(UTC).isoformat()
        end_iso = end.astimezone(UTC).isoformat()
        # #862 T12 (§5.8): over the route's own matching Codex cut, the
        # identities active in the window are enumerated from the
        # projections and resolved live, so neither the whole thread and
        # alias inventory nor any row outside the window is read. None: no
        # matching cut, or a refused row the cold read would select; the
        # cold two-stage read below then answers, as before.
        projects = _CodexProjectResolution(group)
        projected = _projected_codex_project_rows(
            conn, start, end, matches_project_key=matches_project_key,
            projects=projects, root_scope=root_scope)
        if projected is not None:
            selected, inherited_metadata = projected
            if not selected:
                return ()
        else:
            projects = None
            conversations, paths, inherited_metadata = (
                resolve_codex_project_scope(
                    conn, matches_project_key, group=group))
            if not conversations and not paths:
                return ()
            selected = {}
            for root_key, conversation_key in conversations:
                for row in conn.execute(
                    _CONVERSATION_SCOPED_CODEX_ENTRIES_SQL,
                    (conversation_key, root_key, start_iso, end_iso),
                ):
                    selected[int(row["cache_entry_id"])] = row
            for root_key, path in paths:
                for row in conn.execute(
                    _ROOT_PATH_SCOPED_CODEX_ENTRIES_SQL,
                    (root_key, path, start_iso, end_iso),
                ):
                    selected[int(row["cache_entry_id"])] = row
        # The union is re-ordered the way the unscoped statement orders it, so
        # every downstream "first row wins" or "last row wins" rule sees the
        # same sequence it would have seen.
        rows = [
            selected[identity] for identity in sorted(
                selected,
                key=lambda identity: (
                    str(selected[identity]["timestamp_utc"] or ""),
                    str(selected[identity]["source_root_key"] or ""),
                    str(selected[identity]["conversation_key"] or ""),
                    identity,
                ),
            )
        ]
    except sqlite3.Error as exc:
        raise QualifiedMetadataUnavailable(
            "Codex qualified project metadata is unavailable") from exc
    finally:
        conn.row_factory = previous_row_factory
        if started_transaction:
            conn.rollback()
    if root_scope is not None:
        rows = [
            row for row in rows
            if not codex_row_withheld(
                root_scope, row["source_root_key"], row["source_path"])]
    qualified = _qualify_codex_rows(
        rows, inherited_metadata, speed=speed, group=group,
        projects=projects)
    # THE FINAL GATE. Over-collection above is deliberate, so the scoped read
    # can never admit a row the unscoped read would have assigned elsewhere.
    return tuple(
        entry for entry in qualified
        if matches_project_key(entry.project_key))


def _inside_any(windows: Iterable[tuple[dt.datetime, dt.datetime]]):
    """A test for instants inside one of the half-open ``windows``."""
    starts: list[dt.datetime] = []
    ends: list[dt.datetime] = []
    for start, end in sorted(windows):
        if ends and start <= ends[-1]:
            ends[-1] = max(ends[-1], end)
        else:
            starts.append(start)
            ends.append(end)

    def inside(instant: dt.datetime) -> bool:
        found = bisect.bisect_right(starts, instant) - 1
        return found >= 0 and instant < ends[found]

    return inside


def load_codex_accounting_entries(
    start: dt.datetime, end: dt.datetime, *, speed: str, sync: bool = True,
    force_direct: bool = False,
    windows: Iterable[tuple[dt.datetime, dt.datetime]] | None = None,
) -> tuple[QualifiedCodexEntry, ...]:
    """Load accounting through the canonical cache-first Codex reader.

    Unlike qualified project attribution, accounting remains useful when the
    S1 cache is unavailable or its ingest lock is contended.  The established
    reader owns that cache/direct-JSONL fallback; this adapter only converts its
    native accounting objects to the provider result contract.  It never reads
    rollout metadata for a project identity.

    ``windows`` keeps only the calls inside one of these half-open windows
    (#1269): one retired quota limit can put most of ``start`` to ``end``
    outside every window of a report.
    """
    if start.tzinfo is None or start.utcoffset() is None:
        raise ValueError("start must be timezone-aware")
    if end.tzinfo is None or end.utcoffset() is None:
        raise ValueError("end must be timezone-aware")
    if end <= start:
        raise ValueError("end must be after start")
    inside = None if windows is None else _inside_any(windows)
    c = _cctally()
    try:
        with report_owned_scope():  # #1195 6.14
            entries = (
                c._collect_codex_entries_direct(start, end)
                if force_direct else c.get_codex_entries(start, end, skip_sync=not sync, speed=speed)
            )
    except Exception as exc:
        # #1106 6.7; #1195 6.14: either provider's cache busy, direct or
        # wrapped by the correction-recovery retry.
        if find_cache_busy_cause(exc) is not None:
            raise CodexTotalsBusy() from exc
        if isinstance(exc, (OSError, sqlite3.Error, ValueError)):
            raise RuntimeError("Codex accounting is unavailable") from exc
        raise

    roots = tuple(_codex_provider_roots())

    # #1269: one file holds many calls, and each resolution asks the file
    # system about every folder on the path.
    @functools.cache
    def root_key_for_path(source_path: str) -> str:
        path = pathlib.Path(source_path).expanduser()
        try:
            resolved = path.resolve()
        except OSError:
            resolved = path.absolute()
        for root in roots:
            try:
                resolved.relative_to(root.provider_root)
            except ValueError:
                continue
            return root.source_root_key
        return "direct:" + hashlib.sha256(str(resolved.parent).encode("utf-8")).hexdigest()[:24]

    result: list[QualifiedCodexEntry] = []
    for entry in entries:
        timestamp = getattr(entry, "timestamp", None)
        if not isinstance(timestamp, dt.datetime):
            continue
        timestamp = _parse_timestamp(timestamp.isoformat())
        if not start <= timestamp < end:
            continue
        if inside is not None and not inside(timestamp):
            continue
        source_path = str(getattr(entry, "source_path", ""))
        root_key = root_key_for_path(source_path)
        try:
            cost_usd = c._calculate_codex_entry_cost(
                str(entry.model), int(entry.input_tokens),
                int(entry.cached_input_tokens), int(entry.output_tokens),
                int(entry.reasoning_output_tokens),
                speed=codex_entry_speed(speed, entry.service_tier),
            )
        except (TypeError, ValueError, OverflowError) as exc:
            raise RuntimeError("Codex accounting is unavailable") from exc
        native_session = str(getattr(entry, "session_id", "") or "accounting")
        conversation_key = "accounting:" + hashlib.sha256(
            f"{root_key}\0{native_session}\0{source_path}".encode("utf-8")
        ).hexdigest()[:24]
        result.append(QualifiedCodexEntry(
            timestamp=timestamp,
            session_id=native_session,
            source_path=source_path,
            source_root_key=root_key,
            conversation_key=conversation_key,
            project_key=opaque_project_key("codex", root_key, "(unassigned)"),
            project_label="(unassigned)",
            model=str(entry.model),
            input_tokens=int(entry.input_tokens),
            cached_input_tokens=int(entry.cached_input_tokens),
            output_tokens=int(entry.output_tokens),
            reasoning_output_tokens=int(entry.reasoning_output_tokens),
            total_tokens=int(entry.total_tokens),
            cost_usd=cost_usd,
            service_tier=entry.service_tier,
        ))
    return tuple(result)


def _identity_sort_key(identity: object) -> tuple[str, str, str, str, int, str]:
    # account_key (#341) is appended LAST so single-account ordering is
    # byte-identical (the tiebreak is constant) while a multi-account install
    # gets a deterministic tiebreak between two accounts' windows.
    return (
        str(identity.source), str(identity.source_root_key),
        str(identity.logical_limit_key), str(identity.observed_slot),
        int(identity.window_minutes),
        str(getattr(identity, "account_key", "unattributed")),
    )


def select_codex_report_blocks(blocks: Iterable[object], *, weeks: int) -> tuple[object, ...]:
    """Select newest blocks per full native identity, never by display slot."""
    if not isinstance(weeks, int) or isinstance(weeks, bool) or weeks <= 0:
        raise ValueError("weeks must be a positive integer")
    by_identity: dict[object, list[object]] = defaultdict(list)
    for block in blocks:
        by_identity[block.identity].append(block)
    selected: list[object] = []
    for identity in sorted(by_identity, key=_identity_sort_key):
        newest = sorted(
            by_identity[identity],
            key=lambda block: (block.resets_at, block.nominal_start_at),
            reverse=True,
        )[:weeks]
        selected.extend(sorted(newest, key=lambda block: (block.resets_at, block.nominal_start_at)))
    return tuple(selected)


def select_codex_project_blocks(
    blocks: Iterable[object], *, range_start: dt.datetime, range_end: dt.datetime,
    as_of: dt.datetime,
) -> tuple[object, ...]:
    """Keep only native blocks that overlap one requested project interval.

    Project attribution is root- and logical-limit-qualified.  A block is
    applicable only when its observed native interval overlaps the requested
    accounting interval; adjacent or future blocks must not create a fictional
    quota child on a project row.
    """
    start = range_start.astimezone(UTC)
    end = range_end.astimezone(UTC)
    cutoff = as_of.astimezone(UTC)
    selected: list[object] = []
    for block in blocks:
        identity = getattr(block, "identity", None)
        if getattr(identity, "source", None) != "codex":
            continue
        nominal_start = getattr(block, "nominal_start_at", None)
        resets_at = getattr(block, "resets_at", None)
        if not isinstance(nominal_start, dt.datetime) or not isinstance(resets_at, dt.datetime):
            continue
        if nominal_start.tzinfo is None or resets_at.tzinfo is None:
            continue
        block_start = nominal_start.astimezone(UTC)
        block_end = min(cutoff, resets_at.astimezone(UTC))
        if block_start < end and block_end > start:
            selected.append(block)
    return tuple(sorted(
        selected,
        key=lambda block: (
            _identity_sort_key(block.identity), block.resets_at, block.nominal_start_at,
        ),
    ))


def _arg_datetime(args: object, primary: str, fallback: str) -> dt.datetime:
    value = getattr(args, primary, getattr(args, fallback, None))
    if not isinstance(value, dt.datetime):
        raise ValueError(f"{primary} must be a resolved datetime")
    return value


def _source_config_and_tz(args: object) -> tuple[dict, object]:
    """Resolve the display configuration once for a source-aware command."""
    c = _cctally()
    config = c._load_claude_config_for_args(args)
    c._bridge_z_into_tz(args, config)
    tz = c.resolve_display_tz(args, config)
    args._resolved_tz = tz
    return config, tz


def _source_date_range(args: object, *, config: dict, tz: object) -> tuple[dt.datetime, dt.datetime]:
    """Resolve shared project date flags to the source path's half-open range."""
    c = _cctally()
    parsed = c._parse_cli_date_range(args, now_utc=_command_as_of())
    if isinstance(parsed, int):
        raise ValueError("invalid date range")
    start, end = parsed
    if getattr(args, "until", None) and not any(
        marker in args.until for marker in ("T", "+", "Z")
    ):
        # The historical helper supplies the final microsecond of a civil
        # date. Provider reads are half-open, so advance to the next midnight.
        end += dt.timedelta(microseconds=1)
    return start.astimezone(UTC), end.astimezone(UTC)


def _resolve_source_project_range(args: object) -> tuple[dt.datetime, dt.datetime]:
    if isinstance(getattr(args, "range_start", None), dt.datetime):
        return _arg_datetime(args, "range_start", "start"), _arg_datetime(args, "range_end", "end")
    c = _cctally()
    config, tz = _source_config_and_tz(args)
    weeks = getattr(args, "weeks", None)
    if weeks is not None and weeks < 1:
        raise ValueError("--weeks must be >= 1")
    if weeks is not None and (getattr(args, "since", None) or getattr(args, "until", None)):
        raise ValueError("--weeks cannot be combined with --since/--until")
    if getattr(args, "since", None) or getattr(args, "until", None):
        start, end = _source_date_range(args, config=config, tz=tz)
    else:
        now = _command_as_of()
        local_now = now.astimezone(tz) if tz is not None else now.astimezone()
        week_start, _ = compute_week_bounds(
            local_now, get_week_start_name(config),
        )
        start = dt.datetime.combine(week_start, dt.time.min, tzinfo=local_now.tzinfo)
        if weeks is not None:
            start -= dt.timedelta(days=7 * (weeks - 1))
        end = now
    args.range_start, args.range_end = start.astimezone(UTC), end.astimezone(UTC)
    args.as_of = end.astimezone(UTC)
    return args.range_start, args.range_end


def _resolve_source_range_cost_range(args: object) -> tuple[dt.datetime, dt.datetime]:
    if isinstance(getattr(args, "start", None), dt.datetime):
        return _arg_datetime(args, "start", "range_start"), _arg_datetime(args, "end", "range_end")
    c = _cctally()
    start = parse_iso_datetime(args.start, "--start")
    end = parse_iso_datetime(args.end, "--end") if getattr(args, "end", None) else _command_as_of()
    if end < start:
        raise ValueError("--end must be after --start")
    args.start, args.end = start.astimezone(UTC), end.astimezone(UTC)
    return args.start, args.end


def _resolve_source_cache_range(args: object) -> tuple[dt.datetime, dt.datetime]:
    if isinstance(getattr(args, "start", None), dt.datetime):
        return _arg_datetime(args, "start", "range_start"), _arg_datetime(args, "end", "range_end")
    c = _cctally()
    _config, tz = _source_config_and_tz(args)
    start, end = c._resolve_cache_report_window(
        args, now_utc=_command_as_of(), tz_name=(tz.key if tz is not None else None),
    )
    if getattr(args, "until", None) and not any(
        marker in args.until for marker in ("T", "+", "Z")
    ):
        end += dt.timedelta(microseconds=1)
    args.start, args.end = start.astimezone(UTC), end.astimezone(UTC)
    return args.start, args.end


def _resolve_source_diff_windows(args: object) -> tuple[AnalyticsWindow, AnalyticsWindow]:
    if isinstance(getattr(args, "window_a", None), AnalyticsWindow):
        return args.window_a, args.window_b
    c = _cctally()
    config, tz = _source_config_and_tz(args)
    now = _command_as_of()
    tz_name = tz.key if tz is not None else c._local_tz_name()

    def resolve(token: str) -> AnalyticsWindow:
        match = c._DIFF_NW_AGO_RE.match(token)
        if token in {"this-week", "last-week"} or match:
            local_now = now.astimezone(tz) if tz is not None else now.astimezone()
            current_start, _ = compute_week_bounds(
                local_now, get_week_start_name(config),
            )
            start = dt.datetime.combine(current_start, dt.time.min, tzinfo=local_now.tzinfo)
            if token == "this-week":
                end = now
            else:
                weeks_back = 1 if token == "last-week" else int(match.group(1))
                start -= dt.timedelta(days=7 * weeks_back)
                end = start + dt.timedelta(days=7)
            return AnalyticsWindow(token, "week", start, end)
        parsed = c._parse_diff_window(
            token, now_utc=now, anchor_resets_at=None, anchor_week_start=None,
            tz_name=tz_name,
        )
        return AnalyticsWindow(parsed.label, parsed.kind, parsed.start_utc, parsed.end_utc)

    args.window_a, args.window_b = resolve(args.a), resolve(args.b)
    return args.window_a, args.window_b


def _resolve_source_report_as_of(args: object) -> dt.datetime:
    as_of = getattr(args, "as_of", None)
    if isinstance(as_of, dt.datetime):
        return as_of
    args.as_of = _command_as_of().astimezone(UTC)
    return args.as_of


def _source_entries(
    args: object, start: dt.datetime, end: dt.datetime, *, qualified: bool,
    inclusive_end: bool = False, group: str = "git-root", sync: bool | None = None,
    force_direct: bool = False,
    windows: Iterable[tuple[dt.datetime, dt.datetime]] | None = None,
) -> tuple[QualifiedCodexEntry, ...]:
    provided = getattr(args, "source_entries", None)
    if provided is not None:
        values = tuple(provided)
        return assign_collision_safe_project_labels(values) if qualified else values
    speed = _cctally()._resolve_codex_speed(str(getattr(args, "speed", "auto")))
    if sync is None:
        sync = bool(getattr(args, "_source_analytics_sync", not bool(getattr(args, "offline", False))))
    query_end = end + dt.timedelta(microseconds=1) if inclusive_end else end
    if qualified:
        warn = _cctally()._load_sibling("_cctally_cache")._warn_compressed_unreadable_once

        def on_sync(stats):
            warn(stats)
            # #1108: a later presentation read in the same command (the
            # project quota blocks) reuses this whole-walk scope.
            args._codex_sync_stats = stats

        values = load_qualified_codex_entries(
            start, query_end, speed=speed, sync=sync, group=group,
            _on_sync=on_sync, current_roots_only=True,
        )
        return assign_collision_safe_project_labels(values)
    return load_codex_accounting_entries(
        start, query_end, speed=speed, sync=sync, force_direct=force_direct,
        windows=windows,
    )


def _current_root_quota_observations(observations, *, sync_stats=None):
    """Drop withheld retired-root observations from a presentation load (#1108).

    The predicate tests the loaded population itself (spec §3.6), so a
    configured root stays visible whether or not it is registered.
    """
    observations = tuple(observations)
    scope = codex_cli_read_scope(
        lambda _keys: (item.identity.source_root_key for item in observations),
        sync_stats=sync_stats)
    if scope is None:
        return observations
    return tuple(
        item for item in observations
        if not codex_root_withheld(scope, item.identity.source_root_key))


def _withheld_quota_warning() -> SourceWarning | None:
    """The warning of a quota read that found nothing because the history is
    withheld; None when there is nothing to find (#1262)."""
    sentence = codex_quota_withheld_sentence()
    if sentence is None:
        return None
    request_codex_quota_recovery()
    return SourceWarning(QUOTA_STATE_WARNING.code, sentence)


def _project_selectors(value: object) -> tuple[str, ...]:
    if value is None:
        return ()
    raw = value if isinstance(value, (list, tuple)) else (value,)
    selectors: list[str] = []
    for item in raw:
        if not isinstance(item, str) or not item:
            raise SourceUsageError("--project must be a non-empty project key or display label")
        selectors.append(item)
    return tuple(selectors)


def validate_source_project_selectors(value: object) -> None:
    """Reject malformed opaque keys before a source cache read occurs."""
    for selector in _project_selectors(value):
        if selector.startswith("project:") and not _OPAQUE_PROJECT_KEY_RE.fullmatch(selector):
            raise SourceUsageError(
                "invalid opaque project key; expected project:<24 lowercase hex characters>"
            )


def _filter_project_entries(
    entries: Iterable[QualifiedCodexEntry], value: object,
) -> tuple[QualifiedCodexEntry, ...]:
    """Apply exact opaque-key or unique display-label project selectors."""
    selectors = _project_selectors(value)
    values = tuple(entries)
    if not selectors:
        return values
    validate_source_project_selectors(selectors)
    by_emitted_label: dict[str, set[str]] = defaultdict(set)
    by_raw_label: dict[str, set[str]] = defaultdict(set)
    keys = {entry.project_key for entry in values}
    for entry in values:
        by_emitted_label[emitted_project_label(entry)].add(entry.project_key)
        by_raw_label[entry.project_label].add(entry.project_key)
    selected: set[str] = set()
    for selector in selectors:
        if selector.startswith("project:"):
            if selector in keys:
                selected.add(selector)
            continue
        # Exact emitted collision-safe labels win over raw labels so each
        # label JSON, terminal, and share expose round-trips as a selector.
        matches = by_emitted_label.get(selector)
        if matches is None:
            matches = by_raw_label.get(selector, set())
        if len(matches) > 1:
            raise SourceUsageError(
                f"--project display label {selector!r} is ambiguous; use an exact projectKey"
            )
        selected.update(matches)
    return tuple(entry for entry in values if entry.project_key in selected)


def _filter_model_entries(
    entries: Iterable[QualifiedCodexEntry], value: object,
) -> tuple[QualifiedCodexEntry, ...]:
    patterns = value if isinstance(value, (list, tuple)) else (() if value is None else (value,))
    normalized = tuple(str(pattern).lower() for pattern in patterns if str(pattern))
    if not normalized:
        return tuple(entries)
    return tuple(
        entry for entry in entries
        if any(pattern in entry.model.lower() for pattern in normalized)
    )


_CLAUDE_DIFF_SECTIONS = frozenset({"overall", "models", "projects", "cache"})
_CODEX_DIFF_SECTIONS = frozenset({"overall", "models", "projects", "token-reuse"})


_ANTIGRAVITY_DIFF_SECTIONS = frozenset({"overall", "models", "projects", "cache"})


def _diff_only_for_provider(value: object, provider: str) -> str | None:
    """Keep each all-source diff leg inside its own section vocabulary."""
    if value is None:
        return None
    selected = [item.strip() for item in str(value).split(",") if item.strip()]
    supported = {"claude": _CLAUDE_DIFF_SECTIONS,
                 "antigravity": _ANTIGRAVITY_DIFF_SECTIONS}.get(
                     provider, _CODEX_DIFF_SECTIONS)
    return ",".join(item for item in selected if item in supported)


def _validate_source_diff_controls(
    args: object, window_a: AnalyticsWindow, window_b: AnalyticsWindow,
) -> str:
    """Reject invalid source-aware diff controls before either provider starts."""
    source = getattr(args, "source", "codex")
    selected = [item.strip() for item in str(getattr(args, "only", "")).split(",") if item.strip()]
    if getattr(args, "only", None) is not None:
        if not selected:
            raise SourceUsageError("diff: --only specified no sections")
        supported = {"codex": _CODEX_DIFF_SECTIONS,
                     "antigravity": _ANTIGRAVITY_DIFF_SECTIONS}.get(
                         source, _CLAUDE_DIFF_SECTIONS | _CODEX_DIFF_SECTIONS)
        unknown = [item for item in selected if item not in supported]
        if unknown:
            raise SourceUsageError(
                "diff: --only contains unknown section(s): " + ", ".join(unknown)
            )
    for extra in (item.strip() for item in str(getattr(args, "with_extra", "") or "").split(",")):
        if extra in {"trend", "time"}:
            raise RuntimeError(
                f"diff: --with {extra} is not yet implemented (deferred to v1.1)"
            )
    return resolve_codex_diff_normalization(
        window_a, window_b, allow_mismatch=bool(getattr(args, "allow_mismatch", False)),
    )


def _iso_z(value: dt.datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


_CLAUDE_COMMANDS = {
    "project": "_cmd_project_claude",
    "diff": "_cmd_diff_claude",
    "range-cost": "_cmd_range_cost_claude",
    "cache-report": "_cmd_cache_report_claude",
    "report": "_cmd_report_claude",
}


def _claude_result_status(command: str, payload: dict[str, object]) -> str:
    """Classify an established Claude JSON payload without reshaping it."""
    if command == "project":
        return "ok" if payload.get("projects") else "empty"
    if command == "range-cost":
        return "ok" if int(payload.get("matchedEntries", 0)) else "empty"
    if command == "cache-report":
        rows = payload.get("sessions", payload.get("days", ()))
        return "ok" if rows else "empty"
    if command == "report":
        return "ok" if payload.get("trend") else "empty"
    if command == "diff":
        for section in payload.get("sections", ()):
            if isinstance(section, dict) and section.get("name") == "overall":
                rows = section.get("rows", ())
                if not rows:
                    return "empty"
                row = rows[0] if isinstance(rows, list) else None
                if not isinstance(row, dict):
                    return "empty"
                for side in (row.get("a"), row.get("b")):
                    if isinstance(side, dict) and any(
                        side.get(name, 0) for name in (
                            "cost_usd", "tokens_input", "tokens_output",
                            "tokens_cache_read", "tokens_cache_write",
                        )
                    ):
                        return "ok"
                return "empty"
        return "empty"
    raise ValueError(f"unknown Claude analytics command: {command}")


def _run_claude_json_adapter(args: object, command: str) -> SourceResult[dict[str, object] | None]:
    """Invoke an established Claude handler through its structured result seam.

    The handlers retain their ordinary rendering paths.  This adapter uses the
    opt-in sink solely for the all-source composition path, so it never captures
    or reparses terminal output and the provider block remains exact legacy JSON.
    """
    c = _cctally()
    handler_name = _CLAUDE_COMMANDS[command]
    handler = getattr(c, handler_name)
    claude_args = copy(args)
    claude_args.source = "claude"
    # #1279: `report` looks for sessions without a transcript only where it
    # shows its milestones, and here only the JSON does.
    claude_args._shows_milestones = bool(getattr(args, "json", False))
    claude_args.format = None
    claude_args.json = True
    # This is an internal structured-result invocation, not a destination
    # request.  Clear the public share flags before the legacy handler's
    # defense-in-depth validation so it observes a normal JSON invocation.
    claude_args.output = None
    claude_args.copy = False
    claude_args.open_after_write = False
    # The source-aware parser owns ``--format`` but not every legacy share
    # presentation default. Give the structured invocation the same default
    # namespace that an ordinary legacy JSON parse would have.
    for name, value in (
        ("theme", "light"),
        ("no_branding", False),
        ("reveal_projects", False),
    ):
        if not hasattr(claude_args, name):
            setattr(claude_args, name, value)
    if command == "range-cost":
        # The shared Codex resolver stores parsed bounds on the original
        # namespace; the established Claude handler intentionally owns its
        # own ISO parsing, so hand it back the exact wire spelling.
        if isinstance(getattr(claude_args, "start", None), dt.datetime):
            claude_args.start = _iso_z(claude_args.start)
        if isinstance(getattr(claude_args, "end", None), dt.datetime):
            claude_args.end = _iso_z(claude_args.end)
        # The all-source adapter needs the complete legacy JSON object to
        # compose compatible physical cost.  The public combined path renders
        # its total-only scalar after both provider legs have been read.
        claude_args.total_only = False
    if command == "diff":
        claude_args.emit_json = True
    captured: list[dict[str, object]] = []
    claude_args._source_result_sink = captured.append
    exit_code = handler(claude_args)
    # Every Claude handler resolves the display zone onto its own namespace,
    # and ``claude_args`` is a copy, so that resolution never reached the
    # caller. The all-source terminal report needs the SAME zone the handler
    # used or its week windows and capture timestamps would render in a
    # different zone from `report --source claude` (#620 S1 D7). Reading it
    # back off the copy is exact by construction; re-deriving it here would
    # be a second resolution that can disagree with the first.
    args._claude_resolved_tz = getattr(claude_args, "_resolved_tz", None)
    if exit_code != 0 or len(captured) != 1:
        return SourceResult("claude", "unavailable", None)
    payload = captured[0]
    return SourceResult("claude", _claude_result_status(command, payload), payload)


def _source_block_wire(result: SourceResult, *, diff: bool) -> dict[str, object]:
    """Keep a provider block's native JSON exactly intact in an all result."""
    if result.source == "claude":
        return {
            "source": "claude",
            "status": result.status,
            "data": result.data,
            "warnings": [
                {"code": warning.code, "message": warning.message}
                for warning in result.warnings
            ],
        }
    direct = source_result_wire(result, diff=diff)
    return {
        "source": direct["source"],
        "status": direct["status"],
        "data": direct["data"],
        "warnings": direct["warnings"],
    }


def _legacy_claude_totals(payload: object) -> tuple[float, int]:
    """Read compatible accounting once from an exact legacy JSON payload."""
    if not isinstance(payload, dict):
        return 0.0, 0
    totals = payload.get("totals")
    if isinstance(totals, dict):
        cost = totals.get("costUsd", totals.get("cost", 0.0))
        tokens = totals.get("totalTokens", 0)
        if "totalTokens" not in totals and isinstance(payload.get("projects"), list):
            tokens = sum(
                int(row.get("inputTokens", 0)) + int(row.get("outputTokens", 0))
                + int(row.get("cacheWriteTokens", 0)) + int(row.get("cacheReadTokens", 0))
                for row in payload["projects"] if isinstance(row, dict)
            )
        return float(cost), int(tokens)
    if "totalCostUSD" in payload:
        return (
            float(payload.get("totalCostUSD", 0.0)),
            sum(int(row.get("totalTokens", 0)) for row in payload.get("modelBreakdowns", ()) if isinstance(row, dict)),
        )
    return 0.0, 0


def _codex_totals(result: SourceResult) -> tuple[float, int]:
    """Read one compatible physical Codex total from its native wire shape."""
    direct = source_result_wire(result)
    data = direct.get("data")
    if not isinstance(data, dict):
        return 0.0, 0
    totals = data.get("totals")
    if not isinstance(totals, dict):
        return 0.0, 0
    return float(totals.get("costUsd", 0.0)), int(totals.get("totalTokens", 0))


def _legacy_diff_totals(payload: object) -> tuple[tuple[float, int], tuple[float, int]]:
    """Extract the two physical Claude totals from the frozen diff payload."""
    if not isinstance(payload, dict):
        return (0.0, 0), (0.0, 0)
    for section in payload.get("sections", ()):
        if not isinstance(section, dict) or section.get("name") != "overall":
            continue
        rows = section.get("rows")
        if not isinstance(rows, list) or not rows or not isinstance(rows[0], dict):
            break
        row = rows[0]

        def side(name: str) -> tuple[float, int]:
            values = row.get(name)
            if not isinstance(values, dict):
                return 0.0, 0
            return (
                float(values.get("cost_usd", 0.0)),
                sum(int(values.get(token, 0)) for token in (
                    "tokens_input", "tokens_output", "tokens_cache_read", "tokens_cache_write",
                )),
            )

        return side("a"), side("b")
    return (0.0, 0), (0.0, 0)


def _codex_diff_totals(result: SourceResult) -> tuple[tuple[float, int], tuple[float, int]]:
    direct = source_result_wire(result, diff=True)
    data = direct.get("data")
    combined = data.get("combined") if isinstance(data, dict) else None
    if not isinstance(combined, dict):
        return (0.0, 0), (0.0, 0)

    def side(name: str) -> tuple[float, int]:
        costs = combined.get("cost_usd")
        tokens = combined.get("total_tokens")
        if not isinstance(costs, dict) or not isinstance(tokens, dict):
            return 0.0, 0
        return float(costs.get(name, 0.0)), int(tokens.get(name, 0))

    return side("a"), side("b")


def _all_source_wire(
    claude: SourceResult, codex: SourceResult, *, diff: bool, report: bool,
    antigravity: "SourceResult | None" = None,
) -> dict[str, object]:
    """Compose exact provider payloads and only compatible physical totals.

    #1144 S1 §6.11.1: an Antigravity leg is a third tagged `sources[]`
    element. An absent leg leaves the combined block byte-identical; an
    ok, partial or empty leg adds its priced USD and verified tokens and
    the optional completeness keys; an unavailable leg keeps the legacy
    sums with both completeness keys false."""
    sources = [
        _source_block_wire(claude, diff=diff),
        _source_block_wire(codex, diff=diff),
    ]
    if antigravity is not None:
        # A report leg is passed only when Antigravity has evidence (§6.10).
        sources.append(_source_block_wire(antigravity, diff=diff))
    ag_state = None if report else _antigravity_leg_state(antigravity)
    if diff:
        result: dict[str, object] = {"schema_version": 1, "source": "all"}
        if not report:
            (ca, ta), (cb, tb) = _legacy_diff_totals(claude.data)
            (xa, xa_tokens), (xb, xb_tokens) = _codex_diff_totals(codex)
            result["combined"] = {
                "cost_usd": {"a": ca + xa, "b": cb + xb, "delta": (cb + xb) - (ca + xa)},
                "total_tokens": {"a": ta + xa_tokens, "b": tb + xb_tokens, "delta": (tb + xb_tokens) - (ta + xa_tokens)},
            }
            if ag_state not in (None, "absent"):
                result["combined"] = _combine_antigravity_diff(
                    result["combined"], antigravity, legacy_has_rows=(
                        claude.status in ("ok", "partial")
                        or codex.status in ("ok", "partial")),
                legacy_complete="unavailable" not in (claude.status, codex.status))
        result["sources"] = sources
        result["warnings"] = []
        return result
    result = {"schemaVersion": 1, "source": "all"}
    if not report:
        claude_cost, claude_tokens = _legacy_claude_totals(claude.data)
        codex_cost, codex_tokens = _codex_totals(codex)
        result["combined"] = {
            "costUsd": claude_cost + codex_cost,
            "totalTokens": claude_tokens + codex_tokens,
        }
        if ag_state not in (None, "absent"):
            result["combined"] = _combine_antigravity(
                result["combined"], antigravity, legacy_has_rows=(
                    claude.status in ("ok", "partial")
                    or codex.status in ("ok", "partial")),
                legacy_complete="unavailable" not in (claude.status, codex.status))
    result["sources"] = sources
    result["warnings"] = []
    return result


def _combine_antigravity(combined: dict[str, object], leg: SourceResult, *,
                         legacy_has_rows: bool, legacy_complete: bool = True,
                         ) -> dict[str, object]:
    """§6.11.1 non-diff combined block with a contributing Antigravity leg."""
    data = leg.data
    if data.coverage.state == "unavailable":
        return {**combined, "costComplete": False, "totalTokensComplete": False}
    totals = data.totals
    priced = totals.priced_calls > 0
    cost = combined["costUsd"] + (totals.cost_usd or 0.0)
    if not priced and not legacy_has_rows:
        cost = None
    complete = _antigravity_completeness(data.coverage, totals)
    return {
        "costUsd": cost,
        "totalTokens": combined["totalTokens"] + totals.total_tokens,
        "costComplete": complete["costComplete"] and legacy_complete,
        "totalTokensComplete": complete["totalTokensComplete"] and legacy_complete,
    }


def _antigravity_completeness(coverage, totals) -> dict[str, bool]:
    import _lib_antigravity_report as report
    body = report.aggregate_json(totals, coverage)
    return {"costComplete": body["costComplete"],
            "totalTokensComplete": body["totalTokensComplete"]}


def _combine_antigravity_diff(combined: dict[str, object], leg: SourceResult, *,
                              legacy_has_rows: bool, legacy_complete: bool = True,
                              ) -> dict[str, object]:
    """§6.11.1 diff combined block: completeness per a, b and delta, and
    `deltaComparesPricedSubtotals` when the delta is incomplete."""
    data = leg.data
    if data.coverage.state == "unavailable":
        false = {"a": False, "b": False, "delta": False}
        return {**combined, "costComplete": dict(false),
                "totalTokensComplete": dict(false),
                "deltaComparesPricedSubtotals": True}
    ag = data.wire["combined"]
    cost = combined["cost_usd"]
    tokens = combined["total_tokens"]
    (agg_a, _cov_a), (agg_b, _cov_b) = data.diff_sides

    def side(name, agg):
        if agg.priced_calls == 0 and not legacy_has_rows:
            return None
        return cost[name] + (ag["cost_usd"][name] or 0.0)

    a_cost, b_cost = side("a", agg_a), side("b", agg_b)
    out = {
        "cost_usd": {"a": a_cost, "b": b_cost,
                     "delta": (None if a_cost is None and b_cost is None
                               else (b_cost or 0.0) - (a_cost or 0.0))},
        "total_tokens": {
            "a": tokens["a"] + (ag["total_tokens"]["a"] or 0),
            "b": tokens["b"] + (ag["total_tokens"]["b"] or 0),
            "delta": (tokens["b"] + (ag["total_tokens"]["b"] or 0))
                     - (tokens["a"] + (ag["total_tokens"]["a"] or 0)),
        },
        "costComplete": {k: bool(v and legacy_complete)
                         for k, v in ag["costComplete"].items()},
        "totalTokensComplete": {k: bool(v and legacy_complete)
                                for k, v in ag["totalTokensComplete"].items()},
    }
    if not (out["costComplete"]["delta"] and out["totalTokensComplete"]["delta"]):
        out["deltaComparesPricedSubtotals"] = True
    return out


_TERMINAL_TITLES = {
    "project": "Project Report",
    "diff": "Diff Report",
    "range-cost": "Range Cost Report",
    "cache-report": "Token Reuse Report",
    "report": "Dollars-per-Percent Report",
}


def _share_datetime(value: object, fallback: dt.datetime) -> dt.datetime:
    """Return an aware UTC instant without accepting untrusted display strings."""
    if isinstance(value, dt.datetime):
        return value.astimezone(UTC)
    if isinstance(value, str):
        try:
            parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return fallback
        if parsed.tzinfo is not None and parsed.utcoffset() is not None:
            return parsed.astimezone(UTC)
    return fallback


def _source_share_period(command: str, result: SourceResult) -> tuple[dt.datetime, dt.datetime]:
    """Derive a deterministic bounded share period from public result metadata."""
    fallback = _command_as_of().astimezone(UTC)
    data = result.data
    start = getattr(data, "range_start", getattr(data, "start", None))
    end = getattr(data, "range_end", getattr(data, "end", None))
    if command == "report":
        end = getattr(data, "as_of", end)
    if command == "diff":
        windows = getattr(data, "windows", ())
        if len(windows) == 2:
            start = min(window.window.start_at for window in windows)
            end = max(window.window.end_at for window in windows)
    if isinstance(data, dict):
        start = data.get("rangeStart", data.get("rangeStartIso", data.get("start", start)))
        end = data.get("rangeEnd", data.get("rangeEndIso", data.get("end", end)))
        if command == "diff":
            windows = data.get("windows")
            if isinstance(windows, dict):
                values = tuple(value for value in windows.values() if isinstance(value, dict))
                starts = tuple(value.get("start_at") for value in values)
                ends = tuple(value.get("end_at") for value in values)
                parsed_starts = tuple(_share_datetime(value, fallback) for value in starts)
                parsed_ends = tuple(_share_datetime(value, fallback) for value in ends)
                if parsed_starts:
                    start = min(parsed_starts)
                if parsed_ends:
                    end = max(parsed_ends)
        if command == "report" and not start:
            trend = data.get("trend")
            if isinstance(trend, list) and trend and isinstance(trend[0], dict):
                start = trend[0].get("weekStartDate", start)
                last = trend[-1] if isinstance(trend[-1], dict) else trend[0]
                end = last.get("weekStartDate", end)
    end_at = _share_datetime(end, fallback)
    start_at = _share_datetime(start, end_at)
    return (start_at, end_at if end_at >= start_at else start_at)


def _share_float(value: object, default: float = 0.0) -> float:
    """Read a legacy JSON number without letting malformed optional fields fail share."""
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _share_int(value: object, default: int = 0) -> int:
    """Read a legacy JSON integer without treating bools as token counts."""
    if isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _claude_project_share_rows(data: dict[str, object], lib) -> tuple[tuple, tuple, tuple]:
    """Adapt the established ``project`` JSON payload without Codex field guesses."""
    columns = (
        # NO `kind="project"` (#503 S2 F4). That flag declares the
        # column LABEL to be a project display name — true for the
        # cross-tab Detail templates, whose headers are project names,
        # and false here, where the label is the literal header word.
        # With it, the anonymizer rewrote the header itself, so the
        # column ended up titled `project-1` and the artifact
        # misstated what it was. The CELLS are `ProjectCell`s and are
        # anonymized through the cell site, which is the correct one.
        lib.ColumnSpec(key="project", label="Project"),
        lib.ColumnSpec(key="cost", label="$ Cost", align="right"),
        lib.ColumnSpec(key="tokens", label="Tokens", align="right"),
    )
    rows = []
    for payload_row in data.get("projects", ()):
        if not isinstance(payload_row, dict):
            continue
        cost = _share_float(payload_row.get("costUsd"))
        token_count = sum(_share_int(payload_row.get(name)) for name in (
            "inputTokens", "outputTokens", "cacheWriteTokens", "cacheReadTokens",
        ))
        rows.append(lib.Row(cells={
            "project": lib.ProjectCell(
                str(payload_row.get("displayKey", "(unknown)")), rank_cost=cost,
            ),
            "cost": lib.MoneyCell(cost),
            "tokens": lib.TextCell(f"{token_count:,}"),
        }))
    total_cost, total_tokens = _legacy_claude_totals(data)
    totals = (
        lib.Totalled(label="Total", value=f"${total_cost:,.2f}"),
        lib.Totalled(label="Tokens", value=f"{total_tokens:,}"),
    )
    return columns, tuple(rows), totals


def _diff_metric_tokens(metric: object) -> int | None:
    """Read the source-native total-token field or its frozen Claude inputs."""
    if not isinstance(metric, dict):
        return None
    if "total_tokens" in metric:
        return _share_int(metric.get("total_tokens"))
    token_keys = (
        "tokens_input", "tokens_output", "tokens_cache_read", "tokens_cache_write",
    )
    if not any(key in metric for key in token_keys):
        return None
    return sum(_share_int(metric.get(key)) for key in token_keys)


def _diff_sections(data: dict[str, object]):
    """Yield legacy and Codex diff sections without flattening provider shape."""
    for section in data.get("sections", ()):
        if not isinstance(section, dict):
            continue
        key = str(section.get("key", section.get("name", "section")))
        label = str(section.get("label", key.replace("-", " ").title()))
        section_data = section.get("data")
        rows = (
            section_data.get("rows", ())
            if isinstance(section_data, dict) else section.get("rows", ())
        )
        yield key, label, str(section.get("status", "ok")), rows


def _diff_share_rows(data: dict[str, object], lib) -> tuple[tuple, tuple, tuple]:
    """Adapt one native diff payload with row identities and full comparison metrics."""
    columns = (
        lib.ColumnSpec(key="section", label="Section"),
        lib.ColumnSpec(key="item", label="Item"),
        lib.ColumnSpec(key="status", label="Status"),
        lib.ColumnSpec(key="a_cost", label="A $ Cost", align="right"),
        lib.ColumnSpec(key="b_cost", label="B $ Cost", align="right"),
        lib.ColumnSpec(key="delta_cost", label="Δ $ Cost", align="right"),
        lib.ColumnSpec(key="a_tokens", label="A Tokens", align="right"),
        lib.ColumnSpec(key="b_tokens", label="B Tokens", align="right"),
        lib.ColumnSpec(key="delta_tokens", label="Δ Tokens", align="right"),
    )
    rows = []
    for section_key, section_label, section_status, payload_rows in _diff_sections(data):
        for payload_row in payload_rows:
            if not isinstance(payload_row, dict):
                continue
            side_a = payload_row.get("a") if isinstance(payload_row.get("a"), dict) else {}
            side_b = payload_row.get("b") if isinstance(payload_row.get("b"), dict) else {}
            delta = payload_row.get("delta") if isinstance(payload_row.get("delta"), dict) else {}
            label = str(payload_row.get("label", section_label))
            status = str(payload_row.get("status", section_status))
            if section_key == "projects":
                item = lib.ProjectCell(
                    label,
                    rank_cost=_share_float(side_b.get("cost_usd")),
                    identity=str(payload_row.get("key", payload_row.get("projectKey", label))),
                )
            else:
                item = lib.TextCell(label)
            a_tokens = _diff_metric_tokens(side_a)
            b_tokens = _diff_metric_tokens(side_b)
            delta_tokens = _diff_metric_tokens(delta)
            rows.append(lib.Row(cells={
                "section": lib.TextCell(section_label),
                "item": item,
                "status": lib.TextCell(status),
                "a_cost": lib.MoneyCell(_share_float(side_a.get("cost_usd"))),
                "b_cost": lib.MoneyCell(_share_float(side_b.get("cost_usd"))),
                "delta_cost": lib.DeltaCell(_share_float(delta.get("cost_usd")), "$"),
                "a_tokens": lib.TextCell("—" if a_tokens is None else f"{a_tokens:,}"),
                "b_tokens": lib.TextCell("—" if b_tokens is None else f"{b_tokens:,}"),
                "delta_tokens": lib.TextCell(
                    "—" if delta_tokens is None else f"{delta_tokens:+,}"
                ),
            }))
    if isinstance(data.get("combined"), dict):
        combined = data["combined"]
        costs = combined.get("cost_usd") if isinstance(combined.get("cost_usd"), dict) else {}
        tokens = combined.get("total_tokens") if isinstance(combined.get("total_tokens"), dict) else {}
        cost_a, cost_b = _share_float(costs.get("a")), _share_float(costs.get("b"))
        tokens_a, tokens_b = _share_int(tokens.get("a")), _share_int(tokens.get("b"))
    else:
        (cost_a, tokens_a), (cost_b, tokens_b) = _legacy_diff_totals(data)
    delta_cost = cost_b - cost_a
    totals = (
        lib.Totalled(label="A total", value=f"${cost_a:,.2f}"),
        lib.Totalled(label="B total", value=f"${cost_b:,.2f}"),
        lib.Totalled(
            label="Δ total",
            value=f"{'+' if delta_cost >= 0 else '-'}${abs(delta_cost):,.2f}",
        ),
        lib.Totalled(label="A tokens", value=f"{tokens_a:,}"),
        lib.Totalled(label="B tokens", value=f"{tokens_b:,}"),
        lib.Totalled(label="Δ tokens", value=f"{(tokens_b - tokens_a):+,}"),
    )
    return columns, tuple(rows), totals


def _claude_diff_share_rows(data: dict[str, object], lib) -> tuple[tuple, tuple, tuple]:
    """Adapt frozen legacy diff sections with their A/B/delta quantities intact."""
    return _diff_share_rows(data, lib)


def _claude_range_cost_share_rows(data: dict[str, object], lib) -> tuple[tuple, tuple, tuple]:
    """Adapt legacy ``modelBreakdowns`` and ``totalCostUSD`` exactly once."""
    columns = (
        lib.ColumnSpec(key="model", label="Model"),
        lib.ColumnSpec(key="tokens", label="Tokens", align="right"),
        lib.ColumnSpec(key="cost", label="$ Cost", align="right"),
    )
    rows = []
    for payload_row in data.get("modelBreakdowns", ()):
        if not isinstance(payload_row, dict):
            continue
        rows.append(lib.Row(cells={
            "model": lib.TextCell(str(payload_row.get("model", "(unknown)"))),
            "tokens": lib.TextCell(f"{_share_int(payload_row.get('totalTokens')):,}"),
            "cost": lib.MoneyCell(_share_float(payload_row.get("costUSD"))),
        }))
    if not rows and _share_int(data.get("matchedEntries")):
        cost, tokens = _legacy_claude_totals(data)
        rows.append(lib.Row(cells={
            "model": lib.TextCell("Total"),
            "tokens": lib.TextCell(f"{tokens:,}"),
            "cost": lib.MoneyCell(cost),
        }))
    cost, tokens = _legacy_claude_totals(data)
    totals = (
        lib.Totalled(label="Total", value=f"${cost:,.2f}"),
        lib.Totalled(label="Tokens", value=f"{tokens:,}"),
    )
    return columns, tuple(rows), totals


def _claude_cache_report_share_rows(data: dict[str, object], lib) -> tuple[tuple, tuple, tuple]:
    """Adapt legacy cache-day/session rows without exposing session/path fields."""
    columns = (
        lib.ColumnSpec(key="label", label="Group"),
        lib.ColumnSpec(key="reuse", label="Cached Input", align="right"),
        lib.ColumnSpec(key="cost", label="$ Cost", align="right"),
    )
    payload_rows = data.get("days")
    if not isinstance(payload_rows, (list, tuple)):
        payload_rows = data.get("sessions")
    rows = []
    for index, payload_row in enumerate(payload_rows if isinstance(payload_rows, (list, tuple)) else ()):
        if not isinstance(payload_row, dict):
            continue
        # Session ids and paths are intentionally never suitable share labels.
        label = payload_row.get("date") or f"Session {index + 1}"
        cached_percent = payload_row.get("cacheHitPercent")
        rows.append(lib.Row(cells={
            "label": lib.TextCell(str(label)),
            "reuse": lib.TextCell(
                "—" if cached_percent is None else f"{_share_float(cached_percent):.1f}%"
            ),
            "cost": lib.MoneyCell(_share_float(payload_row.get("cost"))),
        }))
    total_cost, total_tokens = _legacy_claude_totals(data)
    totals = (
        lib.Totalled(label="Total", value=f"${total_cost:,.2f}"),
        lib.Totalled(label="Tokens", value=f"{total_tokens:,}"),
    )
    return columns, tuple(rows), totals


def _claude_report_share_rows(data: dict[str, object], lib) -> tuple[tuple, tuple, tuple]:
    """Adapt the established weekly trend rather than inventing quota-series rows."""
    columns = (
        lib.ColumnSpec(key="week", label="Week"),
        lib.ColumnSpec(key="used", label="% Used", align="right"),
        lib.ColumnSpec(key="cost", label="$ Cost", align="right"),
        lib.ColumnSpec(key="per_percent", label="$/1%", align="right"),
    )
    rows = []
    for payload_row in data.get("trend", ()):
        if not isinstance(payload_row, dict):
            continue
        date_value = str(payload_row.get("weekStartDate", "—"))
        try:
            # Full ISO (#503 S2 D4/F15): a `%b %d` week cell names no year,
            # so a multi-year artifact is ambiguous.
            display_week = dt.date.fromisoformat(date_value).isoformat()
        except ValueError:
            display_week = date_value
        used = payload_row.get("weeklyPercent")
        per_percent = payload_row.get("dollarsPerPercent")
        rows.append(lib.Row(cells={
            "week": lib.TextCell(display_week),
            "used": lib.TextCell("—" if used is None else f"{_share_float(used):.1f}%"),
            "cost": lib.MoneyCell(_share_float(payload_row.get("weeklyCostUSD"))),
            "per_percent": lib.TextCell(
                "—" if per_percent is None else f"${_share_float(per_percent):.2f}"
            ),
        }))
    total_cost = sum(
        _share_float(row.get("weeklyCostUSD")) for row in data.get("trend", ())
        if isinstance(row, dict)
    )
    return columns, tuple(rows), (lib.Totalled(label="Trend total", value=f"${total_cost:,.2f}"),)


def _claude_legacy_share_rows(command: str, data: dict[str, object], lib) -> tuple[tuple, tuple, tuple]:
    """Route each legacy payload through its explicit, source-native adapter."""
    adapters = {
        "project": _claude_project_share_rows,
        "diff": _claude_diff_share_rows,
        "range-cost": _claude_range_cost_share_rows,
        "cache-report": _claude_cache_report_share_rows,
        "report": _claude_report_share_rows,
    }
    return adapters[command](data, lib)


def _source_share_rows(command: str, result: SourceResult, lib) -> tuple[tuple, tuple, tuple]:
    """Build a compact, source-safe table from the public provider result shape."""
    if result.status == "unavailable" or result.data is None:
        return (), (), ()
    if result.source == "codex":
        wire = source_result_wire(result, diff=(command == "diff"))
        data = wire.get("data")
    else:
        data = result.data
    if not isinstance(data, dict):
        return (), (), ()

    if command == "project":
        columns = (
            # No `kind="project"` — see `_claude_project_share_rows`.
            lib.ColumnSpec(key="project", label="Project"),
            lib.ColumnSpec(key="cost", label="$ Cost", align="right"),
            lib.ColumnSpec(key="tokens", label="Tokens", align="right"),
        )
        rows = []
        for row in data.get("projects", ()):
            if not isinstance(row, dict):
                continue
            label = str(row.get("displayLabel", row.get("project", "(unknown)")))
            identity = row.get("projectKey") if result.source == "codex" else None
            tokens = row.get("tokens", {})
            token_count = tokens.get("totalTokens", 0) if isinstance(tokens, dict) else 0
            rows.append(lib.Row(cells={
                "project": lib.ProjectCell(label, rank_cost=float(row.get("costUsd", 0.0)), identity=identity),
                "cost": lib.MoneyCell(float(row.get("costUsd", 0.0))),
                "tokens": lib.TextCell(f"{int(token_count):,}"),
            }))
        return columns, tuple(rows), ()

    if command == "range-cost":
        columns = (
            lib.ColumnSpec(key="model", label="Model"),
            lib.ColumnSpec(key="tokens", label="Tokens", align="right"),
            lib.ColumnSpec(key="cost", label="$ Cost", align="right"),
        )
        model_rows = tuple(row for row in data.get("models", ()) if isinstance(row, dict))
        if model_rows:
            rows = tuple(
                lib.Row(cells={
                    "model": lib.TextCell(str(row.get("model", "(unknown)"))),
                    "tokens": lib.TextCell(f"{int(row.get('totalTokens', 0)):,}"),
                    "cost": lib.MoneyCell(float(row.get("costUsd", 0.0))),
                })
                for row in model_rows
            )
        else:
            totals = data.get("totals") if isinstance(data.get("totals"), dict) else {}
            rows = (lib.Row(cells={
                "model": lib.TextCell("Total"),
                "tokens": lib.TextCell(f"{int(totals.get('totalTokens', 0)):,}"),
                "cost": lib.MoneyCell(float(totals.get("costUsd", 0.0))),
            }),)
        return columns, rows, ()

    if command == "cache-report":
        columns = (
            lib.ColumnSpec(key="label", label="Group"),
            lib.ColumnSpec(key="reuse", label="Cached Input", align="right"),
            lib.ColumnSpec(key="cost", label="$ Cost", align="right"),
        )
        rows = []
        for section in data.get("sections", ()):
            if not isinstance(section, dict):
                continue
            for row in (section.get("data") or {}).get("rows", ()):
                if not isinstance(row, dict):
                    continue
                rows.append(lib.Row(cells={
                    "label": lib.TextCell(str(row.get("label", "Codex"))),
                    "reuse": lib.TextCell(
                        "—" if row.get("cachedInputPercent") is None
                        else f"{float(row['cachedInputPercent']):.1f}%"
                    ),
                    "cost": lib.MoneyCell(float(row.get("costUsd", 0.0))),
                }))
        return columns, tuple(rows), ()

    if command == "diff":
        return _diff_share_rows(data, lib)

    columns = (
        lib.ColumnSpec(key="series", label="Quota Series"),
        lib.ColumnSpec(key="used", label="% Used", align="right"),
        lib.ColumnSpec(key="cost", label="$ Cost", align="right"),
    )
    rows = []
    for section in data.get("sections", ()):
        if not isinstance(section, dict):
            continue
        for series in (section.get("data") or {}).get("series", ()):
            if not isinstance(series, dict):
                continue
            for row in series.get("rows", ()):
                if not isinstance(row, dict):
                    continue
                slot = str(series.get("slot", "quota"))
                window_minutes = series.get("windowMinutes")
                if isinstance(window_minutes, int) and window_minutes > 0:
                    slot = f"{slot} · {window_minutes}m"
                rows.append(lib.Row(cells={
                    "series": lib.TextCell(slot),
                    "used": lib.TextCell("—" if row.get("usedPercent") is None else f"{float(row['usedPercent']):.1f}%"),
                    "cost": lib.MoneyCell(float(row.get("costUsd", 0.0))),
                }))
    return columns, tuple(rows), ()


def build_source_share_snapshot(
    command: str, source_result: SourceResult, *, reveal_projects: bool,
    style: InstantStyle | None = None,
) -> "ShareSnapshot":
    """Return one source-bearing share snapshot without exposing local roots.

    Callers compose two returned snapshots for an all-source artifact instead
    of inventing a synthetic ``source='all'`` snapshot. ``style`` is the zone
    of the Antigravity report's instants and period; only that report has one.
    """
    if command not in _TERMINAL_TITLES:
        raise ValueError(f"unknown source share command: {command}")
    if source_result.source not in {"claude", "codex", "antigravity"}:
        raise ValueError("source share snapshots require Claude, Codex or Antigravity")
    c = _cctally()
    lib = c._share_load_lib()
    start, end = _source_share_period(command, source_result)
    notes = None
    if source_result.source == "antigravity" and isinstance(
            source_result.data, _ag_report_types().AntigravityReportResult):
        # #1145 S2 §6.10: the Antigravity quota report.
        columns, rows, totals, notes = _antigravity_report_share_parts(
            source_result, lib, style or UTC_STYLE)
    elif source_result.source == "antigravity":
        # #1144 S1 §6.13: the Antigravity rows and notes; the snapshot and
        # its period are built below, exactly as for the other two providers.
        columns, rows, totals, notes = _antigravity_share_parts(
            command, source_result, lib)
    elif source_result.source == "claude" and isinstance(source_result.data, dict):
        columns, rows, totals = _claude_legacy_share_rows(command, source_result.data, lib)
    else:
        columns, rows, totals = _source_share_rows(command, source_result, lib)
    reason = (
        source_result.warnings[0].message
        if source_result.status == "unavailable" and source_result.warnings
        else "Source analytics are unavailable."
    )
    availability = "unavailable" if source_result.status == "unavailable" else (
        "empty" if source_result.status == "empty" else "ok"
    )
    source_label = lib.PROVIDER_LABELS[source_result.source]
    # The all-source CLI path has no display-tz plumbing; its bounds are
    # UTC instants, so `Etc/UTC` is both the honest and the concrete IANA
    # name for them (#503 S2 D7).
    zone = (style or UTC_STYLE).iana_name()
    first, last = (at.astimezone(ZoneInfo(zone)).date() for at in (start, end))
    period_label = f"{first.isoformat()} → {last.isoformat()} ({zone})"
    if notes is None:
        notes = tuple(warning.message for warning in source_result.warnings if source_result.status != "unavailable")
    return lib.ShareSnapshot(
        cmd=command,
        title=_TERMINAL_TITLES[command],
        # #503 S2 D5 — the facts strip states this period, so a
        # subtitle repeating it is duplicate chrome.
        subtitle=None,
        period=lib.PeriodSpec(start=start, end=end, display_tz=zone, label=period_label),
        columns=columns,
        rows=rows,
        chart=None,
        totals=totals,
        notes=notes,
        generated_at=end,
        version=c._share_resolve_version(),
        source=source_result.source,
        source_label=source_label,
        availability=availability,
        availability_reason=reason if availability == "unavailable" else None,
    )


def _terminal_amount(value: object) -> str:
    try:
        return f"${float(value):.6f}"
    except (TypeError, ValueError):
        return "$0.000000"


def _terminal_tokens(value: object) -> str:
    try:
        return f"{int(value):,} tokens"
    except (TypeError, ValueError):
        return "0 tokens"


def _terminal_delta_amount(value: object) -> str:
    try:
        amount = float(value)
    except (TypeError, ValueError):
        amount = 0.0
    return f"{'+' if amount >= 0 else '-'}${abs(amount):.6f}"


def _terminal_delta_tokens(value: object) -> str:
    try:
        amount = int(value)
    except (TypeError, ValueError):
        amount = 0
    return f"{amount:+,} tokens"


def _append_diff_terminal(lines: list[str], data: dict[str, object]) -> None:
    """Append source-native diff rows with comparison metrics and statuses."""
    combined = data.get("combined") if isinstance(data.get("combined"), dict) else {}
    costs = combined.get("cost_usd") if isinstance(combined.get("cost_usd"), dict) else {}
    tokens = combined.get("total_tokens") if isinstance(combined.get("total_tokens"), dict) else {}
    if costs or tokens:
        lines.append(
            "Overall: "
            f"A {_terminal_amount(costs.get('a'))} / {_terminal_tokens(tokens.get('a'))}; "
            f"B {_terminal_amount(costs.get('b'))} / {_terminal_tokens(tokens.get('b'))}; "
            f"Δ {_terminal_delta_amount(costs.get('delta'))} / "
            f"{_terminal_delta_tokens(tokens.get('delta'))}"
        )
    else:
        (cost_a, tokens_a), (cost_b, tokens_b) = _legacy_diff_totals(data)
        lines.append(
            "Overall: "
            f"A {_terminal_amount(cost_a)} / {_terminal_tokens(tokens_a)}; "
            f"B {_terminal_amount(cost_b)} / {_terminal_tokens(tokens_b)}; "
            f"Δ {_terminal_delta_amount(cost_b - cost_a)} / "
            f"{_terminal_delta_tokens(tokens_b - tokens_a)}"
        )
    for section_key, section_label, section_status, payload_rows in _diff_sections(data):
        lines.append(f"- {section_label}: {section_status}")
        for payload_row in payload_rows:
            if not isinstance(payload_row, dict):
                continue
            side_a = payload_row.get("a") if isinstance(payload_row.get("a"), dict) else {}
            side_b = payload_row.get("b") if isinstance(payload_row.get("b"), dict) else {}
            delta = payload_row.get("delta") if isinstance(payload_row.get("delta"), dict) else {}
            label = str(payload_row.get("label", section_key))
            status = str(payload_row.get("status", section_status))
            a_tokens = _diff_metric_tokens(side_a)
            b_tokens = _diff_metric_tokens(side_b)
            delta_tokens = _diff_metric_tokens(delta)
            lines.append(
                f"  - {label} [{status}]: "
                f"A {_terminal_amount(side_a.get('cost_usd'))} / "
                f"{_terminal_tokens(a_tokens)}; "
                f"B {_terminal_amount(side_b.get('cost_usd'))} / "
                f"{_terminal_tokens(b_tokens)}; "
                f"Δ {_terminal_delta_amount(delta.get('cost_usd'))} / "
                f"{_terminal_delta_tokens(delta_tokens)}"
            )


def _render_codex_terminal(
    command: str, result: SourceResult, *, diff: bool,
    include_unavailable_diagnostic: bool = True,
) -> str:
    """Render a compact, provider-native terminal report without raw paths."""
    title = _TERMINAL_TITLES.get(command, "Analytics Report")
    lines = [f"Codex {title}"]
    if result.status == "unavailable":
        if not include_unavailable_diagnostic:
            return "\n".join([*lines, "Unavailable."])
        diagnostic = result.warnings[0].message if result.warnings else "Codex analytics are unavailable."
        return "\n".join([*lines, f"Unavailable: {diagnostic}"])
    if result.status == "empty":
        return "\n".join([*lines, "No data."])
    if result.status == "partial":
        diagnostic = result.warnings[0].message if result.warnings else "Some Codex detail is unavailable."
        lines.append(f"Partial: {diagnostic}")
    wire = source_result_wire(result, diff=diff)
    data = wire.get("data")
    if not isinstance(data, dict):
        return "\n".join(lines)
    if command == "project":
        totals = data.get("totals", {})
        lines.append(
            f"Total: {_terminal_amount(totals.get('costUsd'))} · "
            f"{_terminal_tokens(totals.get('totalTokens'))}"
        )
        for row in data.get("projects", ()):
            if isinstance(row, dict):
                lines.append(
                    f"- {row.get('displayLabel', '(unassigned)')}: "
                    f"{_terminal_amount(row.get('costUsd'))} · "
                    f"{_terminal_tokens(row.get('tokens', {}).get('totalTokens'))}"
                )
                # The pure project result omits this key unless --breakdown
                # was requested, so preserving it here makes the accepted
                # flag visible on both machine and terminal surfaces.
                for model in row.get("models", ()):
                    if isinstance(model, dict):
                        lines.append(
                            f"  - {model.get('model', '(unknown)')}: "
                            f"{_terminal_amount(model.get('costUsd'))} · "
                            f"{_terminal_tokens(model.get('totalTokens'))}"
                        )
    elif command == "range-cost":
        totals = data.get("totals", {})
        lines.append(
            f"Total: {_terminal_amount(totals.get('costUsd'))} · "
            f"{_terminal_tokens(totals.get('totalTokens'))}"
        )
        for row in data.get("models", ()):
            if isinstance(row, dict):
                lines.append(f"- {row.get('model', '(unknown)')}: {_terminal_amount(row.get('costUsd'))}")
    elif command == "cache-report":
        totals = data.get("totals", {})
        lines.append(
            f"Total: {_terminal_amount(totals.get('costUsd'))} · "
            f"{_terminal_tokens(totals.get('totalTokens'))}"
        )
        for section in data.get("sections", ()):
            if not isinstance(section, dict) or section.get("key") != "token-reuse":
                continue
            section_data = section.get("data") or {}
            for row in section_data.get("rows", ()):
                if isinstance(row, dict):
                    percent = row.get("cachedInputPercent")
                    rendered = "—" if percent is None else f"{float(percent):.1f}%"
                    lines.append(f"- {row.get('label', 'Codex')}: cached input {rendered}")
    elif command == "diff":
        _append_diff_terminal(lines, data)
    elif command == "report":
        sections = data.get("sections", ())
        series = 0
        for section in sections:
            if isinstance(section, dict):
                for source_series in (section.get("data") or {}).get("series", ()):
                    if not isinstance(source_series, dict):
                        continue
                    series += 1
                    slot = source_series.get("slot", "quota")
                    for row in source_series.get("rows", ()):
                        if not isinstance(row, dict):
                            continue
                        lines.append(
                            f"- {slot}: {_terminal_amount(row.get('costUsd'))} · "
                            f"{row.get('usedPercent', '—')}%"
                        )
                        for detail in row.get("detail", ()):
                            if isinstance(detail, dict):
                                lines.append(
                                    f"  - {detail.get('percentThreshold', '—')}%: "
                                    f"{_terminal_amount(detail.get('cumulativeCostUSD'))}"
                                )
        lines.append(f"Quota series: {series}")
    return "\n".join(lines)


def _render_claude_terminal(
    command: str, result: SourceResult, *, tz: object = None,
) -> str:
    """Render an all-source Claude section without changing legacy CLI paths.

    ``tz`` is the display zone the Claude handler itself resolved, captured
    by ``_run_claude_json_adapter``; it reaches only the report renderer
    (#620 S1 D7), which formats week windows and capture timestamps.
    """
    title = _TERMINAL_TITLES.get(command, "Analytics Report")
    lines = [f"Claude {title}"]
    if result.status == "unavailable":
        return "\n".join([*lines, "Unavailable: Claude analytics are unavailable."])
    if result.status == "empty":
        return "\n".join([*lines, "No data."])
    if command == "diff" and isinstance(result.data, dict):
        _append_diff_terminal(lines, result.data)
        return "\n".join(lines)
    if command == "report" and isinstance(result.data, dict):
        # #620 S1 D7: render the real report. `_legacy_claude_totals` reads a
        # `totals` object this payload does not have, so it returned (0, 0)
        # and the section collapsed to `Data available.` — no current-week
        # table, no trend table, no `$ / 1%` column — while `report` on its
        # own printed all of it. The renderer is the SAME pure function
        # `cmd_report` calls, so the two cannot diverge.
        c = _cctally()
        lines.append(c.render_report_terminal(result.data, tz=tz))
        return "\n".join(lines)
    cost, tokens = _legacy_claude_totals(result.data)
    if cost or tokens:
        lines.append(f"Total: {_terminal_amount(cost)} · {_terminal_tokens(tokens)}")
    else:
        # #620 S1 D7: a POPULATED result whose compatible cost and token
        # totals are both exactly zero. `Data available.` said nothing about
        # what was available or where to see it. State what is absent, and
        # name the command that shows the detail this section cannot.
        lines.append(
            "No compatible cost or token total for Claude in this result. "
            f"Run `cctally {command} --source claude` for the full Claude "
            "detail."
        )
    return "\n".join(lines)


def _emit_source_share(
    args: object, result: SourceResult, *, command: str,
    claude: SourceResult | None,
) -> int:
    """Render one provider snapshot or a Claude-then-Codex composition."""
    c = _cctally()
    codex_snap = build_source_share_snapshot(
        command, result, reveal_projects=bool(getattr(args, "reveal_projects", False)),
    )
    if getattr(args, "source", "codex") != "all":
        c._share_render_and_emit(codex_snap, args)
    else:
        if claude is None:
            raise ValueError("all-source share rendering requires a Claude result")
        reveal_projects = bool(getattr(args, "reveal_projects", False))
        claude_snap = build_source_share_snapshot(
            command, claude, reveal_projects=reveal_projects,
        )
        # RAW sections (#503 S1): `compose()` prepares them together under one
        # merged alias namespace, so `project-1` denotes the same project in
        # the Claude and the Codex section. A per-section pre-scrub gave each
        # section its own numbering.
        snaps = (claude_snap, codex_snap)
        # §6.13 / U8(d): the Antigravity snapshot joins only when its leg is
        # not absent, so a machine without Antigravity keeps its bytes.
        report_leg = _antigravity_report_leg(args) if command == "report" else None
        antigravity = report_leg if command == "report" else _antigravity_leg(args)
        providers = "Claude + Codex"
        if (report_leg is not None
                or _antigravity_leg_state(antigravity) not in (None, "absent")):
            snaps += (build_source_share_snapshot(
                command, antigravity, reveal_projects=reveal_projects),)
            providers = "Claude + Codex + Antigravity"
        c._share_compose_and_emit(
            snaps, args,
            title=f"{_TERMINAL_TITLES[command]} — {providers}", cmd=command,
            generated_at=codex_snap.generated_at)
    return 3 if (
        getattr(args, "project", None)
        and command in {"range-cost", "cache-report"}
        and result.status == "unavailable"
    ) else 0


def _emit_source_result(
    args: object, result: SourceResult, *, diff: bool = False, report: bool = False,
    claude: SourceResult | None = None,
) -> int:
    if getattr(args, "format", None):
        return _emit_source_share(
            args, result,
            command=str(getattr(args, "command", "analytics")),
            claude=claude,
        )
    if getattr(args, "source", "codex") == "all":
        if claude is None:
            raise ValueError("all-source rendering requires a Claude result")
        antigravity = (_antigravity_report_leg(args) if report
                       else _antigravity_leg(args))
        wire = _all_source_wire(claude, result, diff=diff, report=report,
                                antigravity=antigravity)
        ag_contributes = not report and _antigravity_leg_state(
            antigravity) not in (None, "absent")
        if bool(getattr(args, "json", False)):
            print(json.dumps(wire, separators=(",", ":")))
        else:
            command = str(getattr(args, "command", "analytics"))
            project_degradation = (
                getattr(args, "project", None)
                and command in {"range-cost", "cache-report"}
                and result.status == "unavailable"
            )
            sections = [
                _render_claude_terminal(
                    command, claude,
                    tz=getattr(args, "_claude_resolved_tz", None),
                ),
                _render_codex_terminal(
                    command, result, diff=diff,
                    include_unavailable_diagnostic=not project_degradation,
                ),
            ]
            if antigravity is not None and report:
                sections.append(_render_antigravity_report_terminal(
                    antigravity, _report_instant_style(args),
                    sync_current=bool(getattr(args, "sync_current", False))))
            elif antigravity is not None:
                sections.append(_render_antigravity_terminal(
                    command, antigravity, all_leg=True))
            if not report:
                combined = wire.get("combined")
                if isinstance(combined, dict):
                    # U4: an incomplete combined amount carries `*`; the
                    # Antigravity footer below names what is excluded.
                    def mark(name, part="delta"):
                        flags = combined.get(name)
                        if isinstance(flags, dict):
                            return "" if flags.get(part, True) else "*"
                        return "" if flags is None or flags else "*"
                    if diff:
                        costs = combined.get("cost_usd", {})
                        tokens = combined.get("total_tokens", {})
                        sections.append(
                            "Combined physical accounting: "
                            f"A {'—' if isinstance(costs, dict) and 'a' in costs and costs['a'] is None else _terminal_amount(costs.get('a') if isinstance(costs, dict) else None)}{mark('costComplete', 'a')}; "
                            f"B {'—' if isinstance(costs, dict) and 'b' in costs and costs['b'] is None else _terminal_amount(costs.get('b') if isinstance(costs, dict) else None)}{mark('costComplete', 'b')}; "
                            f"Δ {_terminal_delta_amount(costs.get('delta') if isinstance(costs, dict) else None)}{mark('costComplete')}; "
                            f"A {_terminal_tokens(tokens.get('a') if isinstance(tokens, dict) else None)}{mark('totalTokensComplete', 'a')}; "
                            f"B {_terminal_tokens(tokens.get('b') if isinstance(tokens, dict) else None)}{mark('totalTokensComplete', 'b')}; "
                            f"Δ {_terminal_delta_tokens(tokens.get('delta') if isinstance(tokens, dict) else None)}{mark('totalTokensComplete')}"
                        )
                    else:
                        sections.append(
                            "Combined physical accounting: "
                            f"{'—' if 'costUsd' in combined and combined['costUsd'] is None else _terminal_amount(combined.get('costUsd'))}{mark('costComplete')} · "
                            f"{_terminal_tokens(combined.get('totalTokens'))}{mark('totalTokensComplete')}"
                        )
            if ag_contributes and antigravity.status != "unavailable":
                sections.append("\n".join(_antigravity_footer(antigravity)))
            print("\n\n".join(sections))
            if project_degradation:
                diagnostic = result.warnings[0].message if result.warnings else "Codex analytics are unavailable."
                print(f"cctally: {diagnostic}", file=sys.stderr)
        if (
            getattr(args, "project", None)
            and getattr(args, "command", None) in {"range-cost", "cache-report"}
            and result.status == "unavailable"
        ):
            return 3
        return 0
    wire = source_result_wire(result, diff=diff)
    if bool(getattr(args, "json", False)):
        print(json.dumps(wire, separators=(",", ":")))
    elif result.status == "unavailable":
        # Design 10.2 keeps requested-project range/cache direct stdout empty;
        # the other provider reports carry their stable unavailable diagnostic.
        if not (
            getattr(args, "project", None)
            and getattr(args, "command", None) in {"range-cost", "cache-report"}
        ):
            print(_render_codex_terminal(str(getattr(args, "command", "analytics")), result, diff=diff))
    else:
        print(_render_codex_terminal(str(getattr(args, "command", "analytics")), result, diff=diff))
    return 3 if result.status == "unavailable" else 0


def cmd_source_project(args: object) -> int:
    return _guard_codex_history(args, _cmd_source_project)


def _cmd_source_project(args: object) -> int:
    _cctally()._share_validate_args(args)
    if getattr(args, "source", "codex") == "claude" and getattr(args, "format", None):
        return _emit_source_result(args, _run_claude_json_adapter(args, "project"))
    start, end = _resolve_source_project_range(args)
    try:
        validate_source_project_selectors(getattr(args, "project", None))
    except SourceUsageError as exc:
        print(f"cctally: {exc}", file=sys.stderr)
        return 2
    if getattr(args, "source", "codex") == "antigravity":
        try:
            leg = antigravity_project_leg(args, start, end)
        except SourceUsageError as exc:
            print(f"cctally: {exc}", file=sys.stderr)
            return 2
        return _emit_antigravity_direct(args, leg, command="project")
    # Keep the Claude compatibility block on the single calendar interval
    # selected for the provider-aware command; without this, its legacy
    # default would silently choose a subscription-week boundary instead.
    # The provider reader is half-open; the legacy project command renders a
    # date-only --until as its inclusive final microsecond.  These describe
    # the identical instants, while retaining the frozen Claude JSON labels.
    claude_end = end
    raw_until = getattr(args, "until", None)
    if isinstance(raw_until, str) and not any(
        marker in raw_until for marker in ("T", "+", "Z")
    ):
        claude_end -= dt.timedelta(microseconds=1)
    args._source_analytics_range = (start, claude_end)
    claude = (
        _run_claude_json_adapter(args, "project")
        if getattr(args, "source", "codex") == "all" else None
    )
    if claude is not None:
        # §6.11.1: the third leg is built before any legacy early exit.
        try:
            _attach_antigravity_leg(args, claude, antigravity_project_leg, start, end)
        except SourceUsageError as exc:
            print(f"cctally: {exc}", file=sys.stderr)
            return 2
    try:
        population_entries = _source_entries(
            args, start, end, qualified=True, group=getattr(args, "group", "git-root"),
        )
    except QualifiedMetadataUnavailable:
        return _emit_source_result(
            args, SourceResult("codex", "unavailable", None, (QUALIFIED_METADATA_WARNING,)),
            claude=claude,
        )
    try:
        entries = _filter_project_entries(population_entries, getattr(args, "project", None))
    except SourceUsageError as exc:
        print(f"cctally: {exc}", file=sys.stderr)
        return 2
    entries = _filter_model_entries(entries, getattr(args, "model", None))
    allocation_entries = population_entries
    quota_available = True
    quota_warning = QUOTA_STATE_WARNING
    supplied_blocks = getattr(args, "blocks", None)
    if supplied_blocks is None:
        try:
            as_of = getattr(args, "as_of", end)
            # A project needs each window's bounds and newest percent, which
            # is what the window heads decide (#1269).
            blocks = select_codex_project_blocks(
                build_blocks(_current_root_quota_observations(
                    load_codex_quota_observations(window_heads_at=as_of),
                    sync_stats=getattr(args, "_codex_sync_stats", None))),
                range_start=start, range_end=end, as_of=as_of,
            )
            withheld = None if blocks else _withheld_quota_warning()
            if withheld is not None:
                quota_available, quota_warning = False, withheld
        except (OSError, sqlite3.Error, ValueError):
            # Accounting stays useful when S2's operational state is absent;
            # omit attributions rather than manufacturing a blended quota.
            blocks = ()
            quota_available = False
    else:
        blocks = select_codex_project_blocks(
            tuple(supplied_blocks),
            range_start=start, range_end=end, as_of=getattr(args, "as_of", end),
        )
    if blocks:
        block_start = min(block.nominal_start_at for block in blocks)
        block_end = max(
            min(getattr(args, "as_of", end), block.resets_at) for block in blocks
        )
        if block_start < start or block_end > end:
            try:
                read_args = copy(args)
                read_args._source_analytics_sync = False
                population_entries = _source_entries(
                    read_args,
                    min(start, block_start), max(end, block_end),
                    qualified=True, group=getattr(args, "group", "git-root"),
                )
                entries = _filter_project_entries(population_entries, getattr(args, "project", None))
                entries = _filter_model_entries(entries, getattr(args, "model", None))
                allocation_entries = population_entries
            except QualifiedMetadataUnavailable:
                return _emit_source_result(
                    args, SourceResult("codex", "unavailable", None, (QUALIFIED_METADATA_WARNING,)),
                    claude=claude,
                )
    result = build_codex_project_result(
        entries, range_start=start, range_end=end,
        blocks=blocks,
        as_of=getattr(args, "as_of", end),
        sort=getattr(args, "sort", "cost"), order=getattr(args, "order", "desc"),
        include_breakdown=bool(getattr(args, "breakdown", False)),
        allocation_entries=allocation_entries,
        quota_available=quota_available,
        quota_warning=quota_warning,
    )
    return _emit_source_result(args, result, claude=claude)


def cmd_source_diff(args: object) -> int:
    return _guard_codex_history(args, _cmd_source_diff)


def _cmd_source_diff(args: object) -> int:
    _cctally()._share_validate_args(args)
    if getattr(args, "source", "codex") == "claude" and getattr(args, "format", None):
        return _emit_source_result(args, _run_claude_json_adapter(args, "diff"), diff=True)
    window_a, window_b = _resolve_source_diff_windows(args)
    if getattr(args, "a", None) is None and getattr(args, "b", None) is None:
        # Direct adapter callers supply resolved AnalyticsWindow instances;
        # their enclosing test/host owns validation, so preserve the pure
        # half-open seam without pretending it is a parsed CLI request.
        normalization = "none"
    else:
        try:
            normalization = _validate_source_diff_controls(args, window_a, window_b)
        except SourceUsageError as exc:
            print(f"cctally: {exc}", file=sys.stderr)
            return 2
        except ValueError as exc:
            print(f"diff: {exc}", file=sys.stderr)
            return 2
        except (CodexHistoryUnavailable, CodexTotalsBusy):
            raise
        except RuntimeError as exc:
            print(str(exc), file=sys.stderr)
            return 1
    # The all-source calendar-window contract is resolved once here.  The
    # established Claude renderer consumes the same absolute intervals through
    # its structured seam instead of attempting subscription-week anchoring.
    args._source_analytics_windows = (window_a, window_b)
    source = getattr(args, "source", "codex")
    claude_only = _diff_only_for_provider(getattr(args, "only", None), "claude")
    codex_only = _diff_only_for_provider(getattr(args, "only", None), "codex")
    antigravity_only = _diff_only_for_provider(getattr(args, "only", None), "antigravity")
    if source == "antigravity":
        return _emit_antigravity_direct(
            args, antigravity_diff_leg(args, window_a, window_b,
                                       normalization=normalization,
                                       only=getattr(args, "only", None)),
            command="diff")
    if source == "all":
        if claude_only == "":
            claude = SourceResult("claude", "empty", {"sections": []})
        else:
            claude_args = copy(args)
            claude_args.only = claude_only
            claude = _run_claude_json_adapter(claude_args, "diff")
        # §6.11.1: `--only` filters each leg in its own vocabulary.
        _attach_antigravity_leg(
            args, claude,
            lambda leg_args, a, b: antigravity_diff_leg(
                leg_args, a, b, normalization=normalization,
                only=antigravity_only),
            window_a, window_b)
    else:
        claude = None
    start, end = min(window_a.start_at, window_b.start_at), max(window_a.end_at, window_b.end_at)
    requires_project_metadata = (
        codex_only is None or "projects" in codex_only.split(",")
    )
    try:
        entry_args = copy(args)
        entry_args._source_analytics_sync = bool(getattr(args, "sync", False))
        entries = _source_entries(
            entry_args, start, end, qualified=requires_project_metadata,
        )
        metadata_available = True
    except QualifiedMetadataUnavailable:
        try:
            entries = _source_entries(entry_args, start, end, qualified=False)
        except (CodexHistoryUnavailable, CodexTotalsBusy):
            raise
        except RuntimeError:
            return _emit_source_result(
                args, SourceResult("codex", "unavailable", None, (QUALIFIED_METADATA_WARNING,)),
                diff=True, claude=claude,
            )
        metadata_available = False
    except (CodexHistoryUnavailable, CodexTotalsBusy):
        raise
    except RuntimeError:
        return _emit_source_result(
            args, SourceResult("codex", "unavailable", None, (QUALIFIED_METADATA_WARNING,)),
            diff=True, claude=claude,
        )
    return _emit_source_result(
        args,
        build_codex_diff_result(
            entries, window_a, window_b,
            project_metadata_available=metadata_available,
            only=(codex_only if source == "all" else getattr(args, "only", None)),
            allow_mismatch=bool(getattr(args, "allow_mismatch", False)),
            show_all=bool(getattr(args, "show_all", False)),
            min_delta_usd=(
                0.10 if getattr(args, "min_delta_usd", None) is None
                else float(args.min_delta_usd)
            ),
            min_delta_pct=(
                1.0 if getattr(args, "min_delta_pct", None) is None
                else float(args.min_delta_pct)
            ),
            sort=str(getattr(args, "sort", "delta")),
            top=getattr(args, "top", None),
            normalization=normalization,
            classify_presence=True,
        ),
        diff=True, claude=claude,
    )


def cmd_source_range_cost(args: object) -> int:
    return _guard_codex_history(args, _cmd_source_range_cost)


def _cmd_source_range_cost(args: object) -> int:
    _cctally()._share_validate_args(args)
    if getattr(args, "source", "codex") == "claude" and getattr(args, "format", None):
        return _emit_source_result(args, _run_claude_json_adapter(args, "range-cost"))
    start, end = _resolve_source_range_cost_range(args)
    try:
        validate_source_project_selectors(getattr(args, "project", None))
    except SourceUsageError as exc:
        print(f"cctally: {exc}", file=sys.stderr)
        return 2
    if getattr(args, "source", "codex") == "antigravity":
        try:
            leg = antigravity_range_cost_leg(args, start, end)
        except SourceUsageError as exc:
            print(f"cctally: {exc}", file=sys.stderr)
            return 2
        return _emit_antigravity_direct(args, leg, command="range-cost")
    total_only = getattr(args, "total_only", False) and not getattr(args, "format", None)
    if getattr(args, "source", "codex") == "all" and total_only:
        # §6.10: the bare scalar is kept only while Antigravity is absent; any
        # other leg state (a clean empty window included) cannot be carried
        # by one number, so the scalar is refused before any legacy work.
        try:
            leg = antigravity_range_cost_leg(args, start, end)
        except SourceUsageError as exc:
            print(f"cctally: {exc}", file=sys.stderr)
            return 2
        if _antigravity_leg_state(leg) != "absent":
            print(SourceCapabilityError("total_only", command="range-cost"),
                  file=sys.stderr)
            return 2
        args._antigravity_leg = leg
    claude = (
        _run_claude_json_adapter(args, "range-cost")
        if getattr(args, "source", "codex") == "all" else None
    )
    if claude is not None:
        try:
            _attach_antigravity_leg(args, claude, antigravity_range_cost_leg, start, end)
        except SourceUsageError as exc:
            print(f"cctally: {exc}", file=sys.stderr)
            return 2
    try:
        entries = _source_entries(
            args, start, end, qualified=bool(getattr(args, "project", None)),
            inclusive_end=True,
        )
    except (CodexHistoryUnavailable, CodexTotalsBusy):
        raise
    except (QualifiedMetadataUnavailable, RuntimeError):
        return _emit_source_result(
            args, SourceResult("codex", "unavailable", None, (QUALIFIED_METADATA_WARNING,)),
            claude=claude,
        )
    try:
        entries = _filter_project_entries(entries, getattr(args, "project", None))
    except SourceUsageError as exc:
        print(f"cctally: {exc}", file=sys.stderr)
        return 2
    result = build_codex_range_result(
        entries, start, end, include_breakdown=bool(getattr(args, "breakdown", False)),
    )
    if getattr(args, "total_only", False) and not getattr(args, "format", None):
        codex_cost, _ = _codex_totals(result)
        if claude is not None:
            claude_cost, _ = _legacy_claude_totals(claude.data)
            codex_cost += claude_cost
        print(f"{codex_cost:.9f}")
        return 0
    return _emit_source_result(args, result, claude=claude)


def cmd_source_cache_report(args: object) -> int:
    return _guard_codex_history(args, _cmd_source_cache_report)


def _cmd_source_cache_report(args: object) -> int:
    _cctally()._share_validate_args(args)
    if getattr(args, "source", "codex") == "claude" and getattr(args, "format", None):
        return _emit_source_result(args, _run_claude_json_adapter(args, "cache-report"))
    start, end = _resolve_source_cache_range(args)
    try:
        validate_source_project_selectors(getattr(args, "project", None))
    except SourceUsageError as exc:
        print(f"cctally: {exc}", file=sys.stderr)
        return 2
    if getattr(args, "source", "codex") == "antigravity":
        try:
            leg = antigravity_cache_report_leg(args, start, end)
        except SourceUsageError as exc:
            print(f"cctally: {exc}", file=sys.stderr)
            return 2
        return _emit_antigravity_direct(args, leg, command="cache-report")
    if getattr(args, "source", "codex") == "all":
        # ``reuse`` is Codex-only.  The all-source Claude leg retains its
        # ordinary daily/session default rather than receiving an invalid
        # provider-specific sort; the Codex leg below still uses reuse-desc.
        claude_args = copy(args)
        if getattr(claude_args, "sort", None) == "reuse":
            claude_args.sort = None
        claude = _run_claude_json_adapter(claude_args, "cache-report")
        try:
            _attach_antigravity_leg(args, claude, antigravity_cache_report_leg, start, end)
        except SourceUsageError as exc:
            print(f"cctally: {exc}", file=sys.stderr)
            return 2
    else:
        claude = None
    try:
        entry_args = copy(args)
        entry_args._source_analytics_sync = True
        entries = _source_entries(entry_args, start, end, qualified=True)
        metadata_available = True
    except QualifiedMetadataUnavailable:
        if getattr(args, "project", None):
            return _emit_source_result(
                args, SourceResult("codex", "unavailable", None, (QUALIFIED_METADATA_WARNING,)),
                claude=claude,
            )
        try:
            entries = _source_entries(entry_args, start, end, qualified=False)
        except (CodexHistoryUnavailable, CodexTotalsBusy):
            raise
        except RuntimeError:
            return _emit_source_result(
                args, SourceResult("codex", "unavailable", None, (QUALIFIED_METADATA_WARNING,)),
                claude=claude,
            )
        metadata_available = False
    try:
        entries = _filter_project_entries(entries, getattr(args, "project", None))
    except SourceUsageError as exc:
        print(f"cctally: {exc}", file=sys.stderr)
        return 2
    requested_sort = getattr(args, "sort", None)
    codex_sort = (
        requested_sort if requested_sort in {"date", "recent", "cost", "reuse"}
        else None
    )
    result = build_codex_reuse_result(
        entries,
        group_by=("session" if getattr(args, "by_session", False)
                  else getattr(args, "group_by", "date")),
        project_metadata_available=metadata_available,
        sort=codex_sort,
        range_start=start,
        range_end=end,
    )
    return _emit_source_result(args, result, claude=claude)


def _sync_codex_for_report(*, reconcile_at: dt.datetime | None = None):
    """Sync Codex accounting before a report's quota read, then reconcile the
    quota projection at ``reconcile_at`` when it is given.

    Returns ``(synced, stats)``; ``synced`` is False when the cache could not
    be synced at all, which stderr explains. A busy cache raises
    `CodexTotalsBusy`."""
    c = _cctally()
    try:
        # #1195 6.14: the sync and its explicit reconciliation, whose
        # authoritative cycle can replay a pending Claude operation into
        # the same busy store, are report-owned.
        with report_owned_scope():
            cache = c.open_cache_db()
            try:
                cache_mod = c._load_sibling("_cctally_cache")
                stats, cache = cache_mod._run_cache_operation_with_recovery(
                    cache,
                    lambda active_conn: cache_mod.discovery_sync(
                        active_conn, "codex", "accounting",
                        role="one_shot",
                        sync_fn=lambda conn, **kw: c.sync_codex_cache(
                            conn, **kw)).stats,
                    origin="source.report.codex_sync",
                )
            finally:
                cache.close()
            if reconcile_at is not None:
                c.reconcile_codex_quota_projection(now=reconcile_at)
        if not getattr(stats, "lock_contended", False):
            cache_mod._warn_compressed_unreadable_once(stats)
        return True, stats
    except (CodexHistoryUnavailable, CodexTotalsBusy):
        raise
    except Exception as exc:
        # #1106 6.7; #1195 6.14: either provider's cache busy, direct or
        # wrapped by the correction-recovery retry, is the totals outcome,
        # never the unavailable-quota render.
        if find_cache_busy_cause(exc) is not None:
            raise CodexTotalsBusy() from exc
        if isinstance(exc, (OSError, sqlite3.Error, RuntimeError)):
            _report_sync_failed(exc)
            return False, None
        raise


def _report_sync_failed(exc: BaseException) -> None:
    print("[cache] could not sync Codex usage "
          f"({store_refusal_text(exc)})", file=sys.stderr)


def cmd_source_report(args: object) -> int:
    _cctally()._share_validate_args(args)
    source = getattr(args, "source", "codex")
    if source in ("antigravity", "all") and _refuse_protected_report(args):
        return 2
    if source == "antigravity":
        return _cmd_antigravity_report(args)
    if getattr(args, "source", "codex") == "claude" and getattr(args, "format", None):
        return _emit_source_result(
            args, _run_claude_json_adapter(args, "report"), report=True,
        )
    as_of = _resolve_source_report_as_of(args)
    claude = (
        _run_claude_json_adapter(args, "report")
        if getattr(args, "source", "codex") == "all" else None
    )
    if (claude is not None and _antigravity_report_leg(args) is None
            and _antigravity_report_evidence()):
        args._antigravity_report_leg = _antigravity_report_result(args, as_of, None)
    supplied_blocks = getattr(args, "blocks", None)
    already_synced = False
    force_direct_accounting = False
    sync_stats = None

    def unavailable(warning: SourceWarning = QUOTA_STATE_WARNING) -> int:
        return _emit_source_result(
            args, build_codex_report_result(
                (), (), as_of=as_of, quota_available=False,
                quota_warning=warning),
            report=True, claude=claude,
        )

    def chosen_blocks(observations):
        return select_codex_report_blocks(
            build_blocks(_current_root_quota_observations(
                observations, sync_stats=sync_stats)),
            weeks=int(getattr(args, "weeks", 1)),
        )

    def stored_blocks():
        # #1269: the window heads give every window its account, bounds and
        # newest percent. Only `--detail` needs the readings in between.
        if getattr(args, "detail", False):
            return load_complete_codex_quota_blocks(chosen_blocks, at=as_of)
        return chosen_blocks(
            load_codex_quota_observations(window_heads_at=as_of))

    if supplied_blocks is not None:
        blocks = tuple(supplied_blocks)
    else:
        sync_first = bool(getattr(args, "sync_current", False))
        if sync_first:
            synced, sync_stats = _sync_codex_for_report(reconcile_at=as_of)
            if not synced:
                return unavailable()
            force_direct_accounting = bool(getattr(sync_stats, "lock_contended", False))
            already_synced = not force_direct_accounting
        else:
            admit_codex_quota_store()
        try:
            blocks = stored_blocks()
            has_codex_home = not blocks and bool(_codex_provider_roots())
            if has_codex_home and not sync_first:
                # #1262: the accounting read below syncs, but only for a
                # stored window. With none stored (a new install, or an
                # upgrade that cleared them) nothing would ever store one.
                try:
                    synced, sync_stats = _sync_codex_for_report()
                except CodexTotalsBusy as exc:
                    # Many users never have a window. They must not lose the
                    # rest of the report to a sync they did not ask for.
                    _report_sync_failed(exc.__cause__ or exc)
                    synced = False
                already_synced = synced and not getattr(
                    sync_stats, "lock_contended", False)
                blocks = stored_blocks()
        except (OSError, sqlite3.Error, ValueError):
            return unavailable()
        if not blocks:
            withheld = _withheld_quota_warning()
            if withheld is not None:
                return unavailable(withheld)
            if has_codex_home and not already_synced:
                # Another process holds the ingest and may be storing the
                # first window now, so this is not "no data".
                return unavailable()
    if blocks:
        start = min(block.nominal_start_at for block in blocks)
        end = min(as_of, max(block.resets_at for block in blocks))
        try:
            entries = _source_entries(
                args, start, end, qualified=False, sync=not already_synced,
                force_direct=force_direct_accounting,
                windows=[(block.nominal_start_at, block.resets_at)
                         for block in blocks],
            )
        except (CodexHistoryUnavailable, CodexTotalsBusy):
            raise
        except RuntimeError:
            return unavailable()
    else:
        entries = tuple(getattr(args, "source_entries", ()))
    return _emit_source_result(
        args,
        build_codex_report_result(
            entries, blocks, as_of=as_of,
            include_detail=bool(getattr(args, "detail", False)),
        ),
        report=True, claude=claude,
    )


# ── #1144 S1 I6: the Antigravity analytics leg (spec §6.5, §6.10, §6.11) ──
#
# S1 analytics use direct accounting over `antigravity_attempts` (§6.12):
# one `get_antigravity_entries` read (an inline sync, then one read
# snapshot) gives the attempts, the §6.5 project of each, and the one
# coverage result of each window. The pure builders in
# `_lib_source_analytics` turn them into a `SourceResult`.

def _antigravity_command_label(args: object) -> str:
    command = str(getattr(args, "command", "analytics"))
    if command == "report":
        # The reason is part of the report's own text, which is the same by
        # either spelling (#1278).
        return command
    return getattr(args, "antigravity_command", None) or command


def antigravity_project_rows(conn, keys) -> list:
    """``[(conversation_key, workspace_folder, git_root)]``: what
    ``antigravity_population`` resolves, for a caller that ends its read
    before it folds."""
    import _cctally_antigravity_ingest as ingest
    rows: list = []
    for chunk in ingest._chunks(sorted({k for k in keys if k})):
        marks = ",".join("?" * len(chunk))
        rows.extend(tuple(row) for row in conn.execute(
            "SELECT conversation_key, workspace_folder, git_root"
            " FROM antigravity_conversations WHERE conversation_key IN ("
            + marks + ")", chunk))
    return rows


def _antigravity_projects(rows, group: str, resolver_cache=None) -> dict:
    """``{conversation_key: (project_key, project_label)}`` per §6.5: the
    workspace folder through the selected grouping (exactly as a Codex
    thread's cwd), else the native git-root URI as the project root, else
    the unassigned bucket. Grouping never uses a basename."""
    resolution = _CodexProjectResolution(group, resolver_cache)
    out: dict = {}
    for key, folder, git_root in rows:
        if folder:
            resolved, label = resolution.resolve(folder, None)
        elif git_root:
            resolved, label = git_root, _project_label(git_root)
        else:
            resolved = label = "(unassigned)"
        out[key] = (opaque_project_key("antigravity", "antigravity", resolved), label)
    return out


def _antigravity_unassigned() -> tuple[str, str]:
    return (opaque_project_key("antigravity", "antigravity", "(unassigned)"),
            "(unassigned)")


def antigravity_population(conn, attempts, *, group: str = "git-root",
                           savings: bool = False, project_rows=None,
                           resolver_cache=None) -> list:
    """Measured, priced, project-resolved attempts with collision-safe labels
    over exactly ``attempts`` (one read snapshot). Shared by the analytics
    legs, the explain leg and the dashboard, so all resolve projects
    identically. ``project_rows`` are ``antigravity_project_rows`` already
    read (``conn`` is then unused); ``resolver_cache`` is the dashboard
    owner's observing memo (#1059)."""
    import _lib_antigravity_report as report
    import _lib_pricing
    if project_rows is None:
        project_rows = antigravity_project_rows(
            conn, {a.conversation_key for a in attempts})
    projects = _antigravity_projects(project_rows, group, resolver_cache)
    population = []
    for row in attempts:
        project_key, project_label = projects.get(
            row.conversation_key, _antigravity_unassigned())
        population.append(AntigravityAnalyticsAttempt(
            row=row, measures=report.attempt_measures(row),
            price=_lib_pricing.price_antigravity_attempt(row),
            project_key=project_key, project_label=project_label,
            conversation_key=row.conversation_key or "",
            savings_nano=(_lib_pricing.antigravity_cache_read_savings_nano(row)
                          if savings else None)))
    return list(assign_collision_safe_project_labels(population))


def antigravity_read_windows(args: object, windows, *, group: str = "git-root",
                             project: object = None, model: object = None,
                             savings: bool = False):
    """``[(attempts, coverage)]``, one per inclusive ``(start, end)`` window,
    read in one snapshot after an inline sync.

    Labels are collision-safe over the whole read population (both diff
    windows), so a label selects the same project in each window; an
    ambiguous `--project` label raises `SourceUsageError` after the snapshot
    closes. A cache that cannot be opened, read or synced, or an unadmitted
    059, gives every window the `unavailable` coverage result."""
    import _cctally_antigravity_ingest as ingest
    import _lib_antigravity_report as report
    lo = min(start for start, _end in windows)
    hi = max(end for _start, end in windows)
    label = _antigravity_command_label(args)
    try:
        read = ingest.get_antigravity_entries(lo, hi)
    except ingest.AntigravityUnavailable:
        coverage = report.CoverageResult.unavailable(
            str(SourceCapabilityError("accounting_unadmitted", command=label)))
        return [((), coverage) for _ in windows]
    except (OSError, sqlite3.Error, RuntimeError) as exc:
        coverage = report.CoverageResult.unavailable(f"{label}: {exc}")
        return [((), coverage) for _ in windows]
    try:
        population = antigravity_population(
            read.conn_snapshot, read.attempts, group=group, savings=savings)
        selected = _filter_model_entries(
            _filter_project_entries(population, project), model)
        out = []
        for start, end in windows:
            lower, upper = ingest.format_bound(start), ingest.format_bound(end)
            in_window = [a for a in selected if lower <= a.timestamp_utc <= upper]
            coverage = report.antigravity_coverage(
                read.conn_snapshot, read.selection, (start, end), sync=read.sync,
                attempts=[a.row for a in in_window], discovery=read.discovery)
            out.append((tuple(in_window), coverage))
        return out
    finally:
        read.close()


def _antigravity_half_open(start: dt.datetime, end: dt.datetime):
    """A half-open ``[start, end)`` window as the inclusive pair the
    fixed-width microsecond reader takes (§6.4)."""
    return (start, end - dt.timedelta(microseconds=1))


def antigravity_project_leg(args: object, start: dt.datetime, end: dt.datetime) -> SourceResult:
    ((attempts, coverage),) = antigravity_read_windows(
        args, [_antigravity_half_open(start, end)],
        group=getattr(args, "group", "git-root"),
        project=getattr(args, "project", None), model=getattr(args, "model", None))
    sort = getattr(args, "sort", "cost")
    return build_antigravity_project_result(
        attempts, coverage, range_start=start, range_end=end,
        sort=sort if sort in {"cost", "name", "last-seen"} else "cost",
        order=getattr(args, "order", "desc"),
        include_breakdown=bool(getattr(args, "breakdown", False)))


def antigravity_range_cost_leg(args: object, start: dt.datetime, end: dt.datetime) -> SourceResult:
    ((attempts, coverage),) = antigravity_read_windows(
        args, [(start, end)], project=getattr(args, "project", None))
    return build_antigravity_range_cost_result(
        attempts, coverage, start, end,
        include_breakdown=bool(getattr(args, "breakdown", False)))


def antigravity_cache_report_leg(args: object, start: dt.datetime, end: dt.datetime) -> SourceResult:
    ((attempts, coverage),) = antigravity_read_windows(
        args, [_antigravity_half_open(start, end)],
        project=getattr(args, "project", None), savings=True)
    sort = getattr(args, "sort", None)
    return build_antigravity_cache_report_result(
        attempts, coverage,
        group_by="session" if getattr(args, "by_session", False) else "date",
        sort=sort if sort in {"date", "recent", "cost"} else None,
        range_start=start, range_end=end)


def antigravity_diff_leg(args: object, window_a: AnalyticsWindow,
                         window_b: AnalyticsWindow, *, normalization: str,
                         only: "str | None") -> SourceResult:
    (a_attempts, a_cov), (b_attempts, b_cov) = antigravity_read_windows(
        args, [_antigravity_half_open(window_a.start_at, window_a.end_at),
               _antigravity_half_open(window_b.start_at, window_b.end_at)],
        savings=True)
    return build_antigravity_diff_result(
        a_attempts, b_attempts, a_cov, b_cov, window_a, window_b,
        only=only, show_all=bool(getattr(args, "show_all", False)),
        min_delta_usd=(0.10 if getattr(args, "min_delta_usd", None) is None
                       else float(args.min_delta_usd)),
        min_delta_pct=(1.0 if getattr(args, "min_delta_pct", None) is None
                       else float(args.min_delta_pct)),
        sort=str(getattr(args, "sort", "delta")), top=getattr(args, "top", None),
        normalization=normalization)


def _antigravity_leg(args: object) -> "SourceResult | None":
    """The All third leg built for this invocation, if any."""
    leg = getattr(args, "_antigravity_leg", None)
    return leg if isinstance(leg, SourceResult) else None


def _antigravity_leg_state(leg: "SourceResult | None") -> "str | None":
    if leg is None or leg.data is None:
        return None
    return leg.data.coverage.state


def _antigravity_footer(leg: SourceResult) -> list[str]:
    import _lib_antigravity_report as report
    data = leg.data
    totals = data.totals if data.totals is not None else report.Aggregate(key="Total")
    lines = report.footer_lines(data.coverage, totals)
    if data.diff_sides:
        # Each diff side carries its own coverage; its store and loss lines
        # are stated once.
        for _agg, coverage in data.diff_sides:
            for line in report.footer_lines(coverage, totals):
                if line not in lines:
                    lines.insert(len(lines) - 1, line)
    return lines


def _ag_amount(agg) -> str:
    if agg is None or agg.priced_calls == 0:
        return "—"
    return _terminal_amount(agg.cost_usd) + ("*" if agg.unpriced_calls else "")


def _ag_tokens(agg) -> str:
    if agg is None or agg.verified_calls == 0:
        return "—"
    return _terminal_tokens(agg.total_tokens) + ("*" if agg.unverified_calls else "")


def _render_antigravity_terminal(command: str, leg: SourceResult, *,
                                 all_leg: bool = False) -> str:
    """The Antigravity section: rows in the provider's native tokens, the
    U4 `*`/`—` markers, and the §6.10 state lines. The footer is rendered
    separately (after the combined line under All)."""
    import _lib_antigravity_report as report
    title = _TERMINAL_TITLES.get(command, "Analytics Report")
    data = leg.data
    state = data.coverage.state if data is not None else "unavailable"
    if state == "absent":
        return report.ABSENT_LINE
    lines = [f"Antigravity {title}"]
    if state == "unavailable":
        diagnostic = (leg.warnings[0].message if leg.warnings
                      else "Antigravity accounting is unavailable")
        return "\n".join([*lines, f"Unavailable: {diagnostic}"])
    if leg.status == "empty":
        lines.append(report.ALL_EMPTY_LINE if all_leg else report.LEAF_EMPTY_LINE)
        return "\n".join(lines)
    if command == "diff":
        (agg_a, _ca), (agg_b, _cb) = data.diff_sides
        lines.append(f"Overall: A {_ag_amount(agg_a)} / {_ag_tokens(agg_a)}; "
                     f"B {_ag_amount(agg_b)} / {_ag_tokens(agg_b)}")
        for section in data.sections:
            lines.append(f"- {section['label']}: {section['status']}")
            for row in section["rows"]:
                if section["name"] == "overall":
                    continue
                a, b = row["a"], row["b"]
                if section["name"] == "cache":
                    def share(side):
                        pct = side.get("cacheReadPercent")
                        return "—" if pct is None else f"{float(pct):.1f}%"
                    lines.append(f"  - {row['label']} [{row['status']}]: "
                                 f"Cache read share A {share(a)}; B {share(b)}")
                    continue
                lines.append(
                    f"  - {row['label']} [{row['status']}]: "
                    f"A {_terminal_amount(a.get('cost_usd'))} / {_terminal_tokens(a.get('total_tokens'))}; "
                    f"B {_terminal_amount(b.get('cost_usd'))} / {_terminal_tokens(b.get('total_tokens'))}")
        return "\n".join(lines)
    totals = data.totals
    lines.append(f"Total: {_ag_amount(totals)} · {_ag_tokens(totals)}")
    if command == "cache-report":
        for label, agg, extra in data.rows:
            measures = extra["measures"]
            pct = measures["cacheReadPercent"]
            saved = measures["cacheReadSavingsUsd"]
            create = measures["cacheCreationTokens"]
            lines.append(
                f"- {label}: Cache read share {'—' if pct is None else f'{pct:.1f}%'}; "
                f"Cache read savings {'—' if saved is None else _terminal_amount(saved)}; "
                f"Cache create {'—' if create is None else f'{create:,}'}")
        return "\n".join(lines)
    breakdown = command == "project" and any(
        "models" in row for row in data.wire.get("projects", ()))
    for label, agg, _extra in data.rows:
        lines.append(f"- {label}: {_ag_amount(agg)} · {_ag_tokens(agg)}")
        if breakdown:
            for name in sorted(agg.models):
                child = agg.models[name]
                lines.append(f"  - {name}: {_ag_amount(child)} · {_ag_tokens(child)}")
    return "\n".join(lines)


def _emit_antigravity_direct(args: object, leg: SourceResult, *, command: str) -> int:
    """A direct `--source antigravity` (or subgroup leaf) analytics result."""
    import _lib_antigravity_report as report
    data = leg.data
    if leg.status == "unavailable":
        diagnostic = (leg.warnings[0].message if leg.warnings else str(
            SourceCapabilityError("accounting_unadmitted",
                                  command=_antigravity_command_label(args))))
        print(diagnostic, file=sys.stderr)
        return 3
    if getattr(args, "format", None):
        snap = build_source_share_snapshot(
            command, leg, reveal_projects=bool(getattr(args, "reveal_projects", False)))
        _cctally()._share_render_and_emit(snap, args)
        return 0
    if bool(getattr(args, "json", False)):
        print(json.dumps(source_result_wire(leg, diff=command == "diff"),
                         separators=(",", ":")))
        return 0
    print(_render_antigravity_terminal(command, leg))
    if data.coverage.state != "absent":
        print()
        for line in _antigravity_footer(leg):
            print(line)
    return 0


def _attach_antigravity_leg(args: object, claude: SourceResult, build, *bounds) -> None:
    """Build the All third leg once, before any legacy early exit, and keep
    the Claude leg beside it so a guarded legacy failure can still render
    both (§6.11.1)."""
    args._claude_leg = claude
    if _antigravity_leg(args) is None:
        args._antigravity_leg = build(args, *bounds)


def _guard_codex_history(args: object, command_fn) -> int:
    """Wrap one All command's Codex loading at its boundary (§6.11.1).

    `CodexHistoryUnavailable` keeps its legacy diagnostic and exit status 3,
    and an absent Antigravity leg re-raises it untouched (legacy bytes). A
    contributing Antigravity leg is still rendered beside an unavailable
    Codex leg."""
    try:
        return command_fn(args)
    except CodexHistoryUnavailable as exc:
        leg = _antigravity_leg(args)
        claude = getattr(args, "_claude_leg", None)
        if (getattr(args, "source", None) != "all" or claude is None
                or _antigravity_leg_state(leg) in (None, "absent")):
            raise
        print(str(exc), file=sys.stderr)
        command = str(getattr(args, "command", "analytics"))
        codex = SourceResult("codex", "unavailable", None, (
            SourceWarning("codex_history_unavailable", str(exc)),))
        _emit_source_result(args, codex, diff=command == "diff", claude=claude)
        return 3


def _antigravity_share_parts(command: str, leg: SourceResult, lib):
    """One Antigravity analytics snapshot's columns, rows, totals and notes
    from the structured result (§6.13).

    Projects are typed `ProjectCell`s (common anonymization and post-render
    verification); sessions are artifact-local "Session N"; a model outside
    the known public label set is an artifact-local "Model N". No raw path,
    response ID, native ID or conversation key is carried. Notes carry the
    applicable footer lines, the U3 line and the price-basis line."""
    import _lib_antigravity_report as report
    data = leg.data
    coverage = data.coverage
    totals = data.totals if data.totals is not None else report.Aggregate(key="Total")
    models = set(totals.models)
    for section in data.sections:
        if section["name"] in ("models", "cache"):
            models.update(row["key"] for row in section["rows"])
    aliases = lib.artifact_model_labels(sorted(models))
    text = lib.TextCell

    def cost_text(agg):
        return text(report.cost_cell(agg))

    rows: list = []
    if command == "project":
        columns = (
            lib.ColumnSpec(key="project", label="Project"),
            lib.ColumnSpec(key="total", label="Total Tokens", align="right"),
            lib.ColumnSpec(key="cost", label="Cost (USD)", align="right"),
        )
        for label, agg, extra in data.rows:
            rows.append(lib.Row(cells={
                "project": lib.ProjectCell(label, rank_cost=agg.cost_nano / 1e9,
                                           identity=extra["projectKey"]),
                "total": text(report.total_tokens_cell(agg)),
                "cost": cost_text(agg),
            }))
    elif command == "range-cost":
        columns = (
            lib.ColumnSpec(key="model", label="Model", kind="model"),
            lib.ColumnSpec(key="total", label="Total Tokens", align="right"),
            lib.ColumnSpec(key="cost", label="Cost (USD)", align="right"),
        )
        listed = data.rows or (("Total", totals, {}),)
        for label, agg, _extra in listed:
            rows.append(lib.Row(cells={
                "model": text(aliases.get(label, label) if label != "Total" else "Total"),
                "total": text(report.total_tokens_cell(agg)),
                "cost": cost_text(agg),
            }))
    elif command == "cache-report":
        columns = (
            lib.ColumnSpec(key="label", label="Group"),
            lib.ColumnSpec(key="share", label="Cache read share", align="right"),
            lib.ColumnSpec(key="savings", label="Cache read savings", align="right"),
            lib.ColumnSpec(key="create", label="Cache create", align="right"),
            lib.ColumnSpec(key="cost", label="Cost (USD)", align="right"),
        )
        for index, (label, agg, extra) in enumerate(data.rows, start=1):
            measures = extra["measures"]
            pct, saved = measures["cacheReadPercent"], measures["cacheReadSavingsUsd"]
            create = measures["cacheCreationTokens"]
            rows.append(lib.Row(cells={
                "label": text(label if extra["projectKey"] is None else f"Session {index}"),
                "share": text("—" if pct is None else f"{pct:.1f}%"),
                "savings": text("—" if saved is None else f"${saved:,.2f}"),
                "create": text("—" if create is None else f"{create:,}"),
                "cost": cost_text(agg),
            }))
    else:  # diff
        columns = (
            lib.ColumnSpec(key="section", label="Section"),
            lib.ColumnSpec(key="row", label="Row"),
            lib.ColumnSpec(key="a", label="A Cost (USD)", align="right"),
            lib.ColumnSpec(key="b", label="B Cost (USD)", align="right"),
        )

        def side_cost(side):
            value = side.get("cost_usd")
            if value is None:
                return "—"
            return f"${value:,.2f}" + ("" if side.get("cost_complete") else "*")

        for section in data.sections:
            for row in section["rows"]:
                if section["name"] == "projects":
                    label_cell = lib.ProjectCell(
                        row["label"], rank_cost=float(row["b"].get("cost_usd") or 0.0),
                        identity=row["key"])
                elif section["name"] in ("models", "cache"):
                    label_cell = text(aliases.get(row["key"], row["key"]))
                else:
                    label_cell = text(row["label"])
                rows.append(lib.Row(cells={
                    "section": text(section["label"]), "row": label_cell,
                    "a": text(side_cost(row["a"])), "b": text(side_cost(row["b"])),
                }))
    totals_out = (
        lib.Totalled(label="Total Tokens", value=report.total_tokens_cell(totals)),
        lib.Totalled(label="Cost (USD)", value=report.cost_cell(totals)),
    )
    notes = list(report.share_notes(coverage, totals, model_label=aliases.get))
    for _agg, side_coverage in (data.diff_sides or ()):
        for line in report.share_notes(side_coverage, totals, model_label=aliases.get):
            if line not in notes:
                notes.insert(max(len(notes) - 2, 0), line)
    if leg.status == "unavailable":
        return columns, (), (), ()
    return columns, tuple(rows), totals_out, tuple(notes)


# ── #1145 S2 T7: `report --source antigravity` (spec §6.10) ────────────────
#
# One `AntigravityReportResult` feeds the terminal, JSON and share renderers.
# Every report path dispatches Antigravity explicitly (`cmd_source_report`,
# `_all_source_wire`, `_emit_source_result`, `_emit_source_share` and
# `build_source_share_snapshot`), so "non-Claude means Codex" is closed.

#: The state of the one row while an earlier reset may still be found (#1260).
_AG_RESETS_PENDING = "resets_pending"


def _ag_report_types():
    import _lib_source_analytics as lib
    return lib


def build_antigravity_report(conn, spend, *, as_of: dt.datetime, weeks: int,
                             account: "str | None", data_dir=None,
                             discovery=None):
    """The report rows of every identity as of ``as_of`` (§6.10): one per
    (profile, account, pool, window, cycle) for the newest ``weeks`` cycles
    of each identity, one typed row per identity without a cycle, and one
    typed row for a machine without any reading or while its readings are
    still being checked for resets. ``spend(start, end)``
    returns S1's ``(totals, coverage)`` over the interval from the earliest
    shown cycle's start to the as-of instant (S1's read opens its own cache
    snapshot, so a reader replaces a cache connection)."""
    import _cctally_antigravity_quota as AQ
    import _cctally_antigravity_resets as AR
    import _cctally_core as core
    import _lib_antigravity_quota as Q
    lib = _ag_report_types()
    population = AQ.quota_population(conn, as_of)
    registry = AQ._load_registry(conn)
    state = AQ.installation_state(
        population, core.APP_DIR if data_dir is None else data_dir,
        fresh=AQ.any_fresh(conn, population), discovery=discovery)
    profiles = population.profiles
    multi = len(profiles) > 1
    decorated = registry.decorated or account is not None
    ordinal_profile = {p: f"profile {i}" for i, p in enumerate(profiles, 1)}
    ordinal_account = {}
    for key in sorted(population.accounts):
        ordinal_account[key] = ("unattributed" if key == Q.UNATTRIBUTED
                                else f"account {len(ordinal_account) + 1}")
    rows = []
    pending = AR.resets_pending(conn)
    for ident in () if pending else AQ.quota_identities(population, account=account):
        # #1145 S2 amendment A1: each identity reads only its newest
        # `weeks` components (and their credibility neighbours) and, per
        # credible one, its last reading captured before the end by index.
        view = AQ.identity_status(conn, ident, as_of)
        label = [AQ._status_label(view)]
        share_label = [AQ._status_label(view)]
        if multi:
            label.append(f"profile {AQ._unique_prefix(view.profile_key, profiles)}")
            share_label.append(ordinal_profile[view.profile_key])
        if decorated:
            label.append(registry.label(view.account_key))
            share_label.append(ordinal_account[view.account_key])
        base = ["spend_account_unattributed", "credit_overage_unknown"]
        if view.pool_id == "third-party":
            base.append("third_party_price_unverified")
        kind, reason = AQ._state_wire(view)
        common = dict(profile_key=view.profile_key, account_key=view.account_key,
                      pool_id=view.pool_id, bucket_id=view.bucket_id,
                      window_minutes=view.window_minutes,
                      label=" · ".join(label), share_label=" · ".join(share_label),
                      decorate_account=decorated)
        cycles = AQ.report_components(conn, ident.identity, as_of, weeks)
        if not cycles:
            rows.append(lib.AntigravityReportRow(
                capability=kind, reason=reason, freshness=None,
                withheld=tuple(base + ["quota_unavailable"]), **common))
            continue
        latest_ms = (None if view.latest is None
                     else AQ._floor_ms(view.latest.raw_reset))
        for cycle, last in cycles:
            if not cycle.credible:
                rows.append(lib.AntigravityReportRow(
                    capability=AQ.RESET_AMBIGUOUS, reason=AQ.RESET_AMBIGUOUS,
                    freshness=None, cycle_reset_at=cycle.anchor,
                    nominal_start_at=cycle.start, ends_at=cycle.end,
                    withheld=tuple(base + ["quota_unavailable"]), **common))
                continue
            is_current = (latest_ms is not None
                          and cycle.lo_ms <= latest_ms <= cycle.hi_ms)
            used_at, segments = AQ._parse_stored(last[0]), []
            if cycle.resets or cycle.opened_by or cycle.ended_by:
                window = AQ.window_view(conn, cycle, as_of)
                segments = AQ.segments_wire(window)
                if used_at >= window.segments[-1].start:
                    segments[-1]["usedPercent"] = last[1]  # the row's own value
            row_kind, row_reason = (kind, reason) if is_current else (Q.STATE_USABLE, None)
            withheld = list(base)
            if row_kind != Q.STATE_USABLE:
                withheld.append("quota_unavailable")
            rows.append(lib.AntigravityReportRow(
                capability=row_kind, reason=row_reason,
                freshness=(view.freshness.state if is_current or cycle.live(as_of)
                           else "ended"),
                cycle_reset_at=cycle.anchor, nominal_start_at=cycle.start,
                ends_at=cycle.end, used_percent=last[1],
                used_at=used_at, withheld=tuple(withheld),
                segments=tuple(segments), **common))
    if pending or not population.profiles:
        only = _AG_RESETS_PENDING if pending else state
        rows = [lib.AntigravityReportRow(
            profile_key=None, account_key=None, pool_id=None, bucket_id=None,
            window_minutes=None, label="Antigravity quota",
            share_label="Antigravity quota", capability=only, reason=only,
            freshness=None,
            withheld=("spend_account_unattributed", "credit_overage_unknown",
                      "quota_unavailable"))]
    starts = [r.nominal_start_at for r in rows if r.nominal_start_at is not None]
    spend_start = min(starts) if starts else None
    totals = coverage = None
    if spend_start is not None and spend is not None:
        totals, coverage = spend(spend_start, as_of)
    return lib.AntigravityReportResult(
        as_of=as_of, weeks=weeks, installation_state=state, rows=tuple(rows),
        spend_start=spend_start, spend_totals=totals, spend_coverage=coverage,
        account_key=account,
        account_label=None if account is None else registry.label(account))


def _ag_report_spend(args: object):
    """S1's priced subtotal and coverage over one inclusive interval."""
    def read(start: dt.datetime, end: dt.datetime):
        ((attempts, coverage),) = antigravity_read_windows(args, [(start, end)])
        result = build_antigravity_range_cost_result(attempts, coverage, start, end)
        return getattr(result.data, "totals", None), coverage
    return read


def _ag_stats_scope():
    """The CLI establishes `process` authority in `main`; a caller that
    reaches the report handler directly (the share fixture builder) has
    none, and a stats session needs one."""
    import contextlib
    import _cctally_core as core
    if core.current_authority() is None:
        return core.establish_authority("process")
    return contextlib.nullcontext()


def _antigravity_report_result(args: object, as_of: dt.datetime,
                               account: "str | None") -> SourceResult:
    import _cctally_antigravity_resets as AR
    import _cctally_core as core
    import _cctally_store_access as store_access
    with _ag_stats_scope():
        AR.ensure_evaluated(core.APP_DIR, no_sync=False)
    with _ag_stats_scope(), store_access.command_session("stats") as session:
        # The quota read is one stats read unit; S1's spend read (an inline
        # sync, then one cache snapshot) runs after it closes, so no stats
        # lock is held across a cache write.
        result = build_antigravity_report(
            session.conn, None, as_of=as_of,
            weeks=int(getattr(args, "weeks", 1)), account=account)
    if result.spend_start is not None:
        totals, coverage = _ag_report_spend(args)(result.spend_start, as_of)
        result = dataclasses.replace(result, spend_totals=totals,
                                     spend_coverage=coverage)
    return SourceResult("antigravity", "ok" if result.has_cycle else "empty",
                        result, ())


def _antigravity_report_leg(args: object) -> "SourceResult | None":
    leg = getattr(args, "_antigravity_report_leg", None)
    return leg if isinstance(leg, SourceResult) else None


def _antigravity_report_evidence() -> bool:
    """`--source all` appends the Antigravity section only when frames exist
    or S1 has a root (§6.10); otherwise the output is byte-identical."""
    import _cctally_antigravity_ingest as ingest
    if any(root.exists for root in ingest.default_discovery().roots):
        return True
    import _cctally_core as core
    import _cctally_store_access as store_access
    if not pathlib.Path(core.DB_PATH).exists():
        # No stats store: no frame, and this check never creates one.
        return False
    try:
        with _ag_stats_scope(), store_access.command_session("stats") as session:
            row = session.conn.execute(
                "SELECT 1 FROM antigravity_quota_frames LIMIT 1").fetchone()
    except (sqlite3.Error, OSError, RuntimeError):
        return False
    return row is not None


def _refuse_protected_report(args: object) -> bool:
    """§6.1: a report whose sources include Antigravity refuses a data
    directory inside a protected root before any store opens."""
    import os
    import _cctally_antigravity_ingest as ingest
    import _cctally_core as core
    import _lib_antigravity_paths as paths
    if not (paths.writer_refused(core.APP_DIR, os.environ, pathlib.Path.home())
            or ingest.antigravity_overlap(core.APP_DIR, ingest.default_discovery())):
        return False
    command = getattr(args, "antigravity_command", None) or "report"
    print(str(SourceCapabilityError("data_dir_overlap", command=command)),
          file=sys.stderr)
    return True


def _ag_report_state_text(row) -> str:
    import _cctally_antigravity_quota as AQ
    import _lib_antigravity_quota as Q
    if row.capability in AQ.INSTALL_LINES:
        return AQ.INSTALL_LINES[row.capability]
    if row.capability == _AG_RESETS_PENDING:
        return AQ.PENDING_LINE
    if row.capability == Q.NOT_APPLICABLE:
        return AQ.NOT_APPLICABLE_LINE
    if row.capability == AQ.RESET_AMBIGUOUS:
        return AQ.AMBIGUOUS_LINE
    if row.capability == Q.STATE_UNUSABLE:
        return f"latest reading unusable: {row.reason}"
    return str(row.capability)


def _ag_report_withheld_text(row) -> str:
    lib = _ag_report_types()
    return "$ / 1% — (" + "; ".join(lib.AG_REPORT_REASONS[r] for r in row.withheld) + ")"


def _report_instant_style(args: object) -> InstantStyle:
    """The zone of the Antigravity report's times (#1278)."""
    c = _cctally()
    return c.resolve_instant_style(
        args, c.read_config_only(getattr(args, "config", None)))


def _report_instants(style: InstantStyle) -> Callable[[object], str]:
    """A writer of the report's instants, aware or as wire text."""
    import _cctally_antigravity_quota as AQ
    return lambda value: style.wire(
        value if isinstance(value, str) else AQ._iso(value))


def _render_antigravity_report_terminal(leg: SourceResult, style: InstantStyle, *,
                                        sync_current: bool = False) -> str:
    import _cctally_antigravity_quota as AQ
    import _lib_antigravity_report as report
    result = leg.data
    at = _report_instants(style)
    lines = [f"Antigravity {_TERMINAL_TITLES['report']}"]
    if sync_current:
        lines.append("--sync-current does not apply to the Antigravity section.")
    for row in result.rows:
        parts = [row.label]
        if row.used_percent is not None:
            parts.append(f"cycle {at(row.nominal_start_at)} → reset "
                         f"{at(row.cycle_reset_at)}")
            parts.append(f"{row.used_percent:.1f}% at {at(row.used_at)}")
            if row.capability != "usable":
                parts.append(_ag_report_state_text(row))
            if row.freshness == "stale":
                parts.append("stale")
        else:
            if row.cycle_reset_at is not None:
                parts.append(f"reset {at(row.cycle_reset_at)}")
            parts.append(_ag_report_state_text(row))
        parts.append(_ag_report_withheld_text(row))
        lines.append(" · ".join(parts))
        lines.extend(AQ.segment_line(segment, at) for segment in row.segments)
    lines.extend(result.spend_lines(style))
    coverage = result.spend_coverage
    if coverage is not None and coverage.state != "unavailable":
        totals = result.spend_totals or report.Aggregate(key="Total")
        lines.extend(report.footer_lines(coverage, totals, tz=style.footer_zone()))
    return "\n".join(lines)


def _antigravity_report_share_parts(leg: SourceResult, lib, style: InstantStyle):
    """Columns, rows and notes of the Antigravity report snapshot: ordinal
    profile and account labels, no key, path or free-text label (§6.10)."""
    import _cctally_antigravity_quota as AQ
    import _lib_antigravity_report as report
    result = leg.data
    at = _report_instants(style)
    text = lib.TextCell
    columns = (
        lib.ColumnSpec(key="window", label="Quota window"),
        lib.ColumnSpec(key="cycle", label="Cycle"),
        lib.ColumnSpec(key="used", label="Used %", align="right"),
        lib.ColumnSpec(key="dpp", label="$ / 1%", align="right"),
        lib.ColumnSpec(key="why", label="Withheld because"),
    )
    reasons = _ag_report_types().AG_REPORT_REASONS
    rows = []
    for row in result.rows:
        if row.used_percent is not None:
            cycle = f"{at(row.nominal_start_at)} → {at(row.cycle_reset_at)}"
            used = f"{row.used_percent:.1f}%"
        else:
            cycle = (_ag_report_state_text(row) if row.cycle_reset_at is None
                     else f"{at(row.cycle_reset_at)}: {_ag_report_state_text(row)}")
            used = "—"
        rows.append(lib.Row(cells={
            "window": text(row.share_label), "cycle": text(cycle), "used": text(used),
            "dpp": text("—"),
            "why": text("; ".join(reasons[r] for r in row.withheld))}))
        for segment in row.segments:
            used = segment["usedPercent"]
            rows.append(lib.Row(cells={
                "window": text(f"segment {segment['index']}"),
                "cycle": text(f"{at(segment['startAt'])} → {at(segment['endAt'])}"),
                "used": text("—" if used is None else f"{used:.1f}%"),
                "dpp": text("—"), "why": text("")}))
    notes = list(result.spend_lines(style))
    coverage = result.spend_coverage
    if coverage is not None:
        notes.extend(report.share_notes(coverage, result.spend_totals,
                                        tz=style.footer_zone()))
    return columns, rows, None, tuple(notes)


def _emit_antigravity_report(args: object, leg: SourceResult) -> int:
    if getattr(args, "format", None):
        snap = build_source_share_snapshot(
            "report", leg, reveal_projects=bool(getattr(args, "reveal_projects", False)),
            style=_report_instant_style(args))
        _cctally()._share_render_and_emit(snap, args)
        return 0
    if bool(getattr(args, "json", False)):
        print(json.dumps(source_result_wire(leg), separators=(",", ":")))
        return 0
    print(_render_antigravity_report_terminal(leg, _report_instant_style(args)))
    return 0


def _cmd_antigravity_report(args: object) -> int:
    """`report --source antigravity` (§6.10)."""
    as_of = _resolve_source_report_as_of(args)
    account, exit_code = _cctally().resolve_account_filter(args, "antigravity")
    if exit_code is not None:
        return exit_code
    return _emit_antigravity_report(args, _antigravity_report_result(args, as_of, account))
