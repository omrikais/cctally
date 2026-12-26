"""#901 §5.1-§5.3: the cache.db read indexes cache migration 047 delivers.

The W2 lookups and the general quota loader prove their plans in their own
modules (Tasks A4/A5). This module pins the definitions, and the pricing scan,
whose SQL #901 does not change: the covering model-first indexes alone turn both
of its modes (doctor's trailing 30 days, pricing-check's all history) into a
streaming index scan; and the window-attribution read (Amendment 1 item 1,
``c901-design-2``), which streams in assertion order through
``idx_codex_window_attributions_read_order`` and returns exactly the tuple the
pre-#901 statement returned (``LEGACY_ATTRIBUTION_SQL``, frozen from
``56e66f07a``).
"""
from __future__ import annotations

import datetime as dt
import json
import sqlite3

import pytest

import _sql_plan_guard as guard
from conftest import load_script, redirect_paths

NOW = dt.datetime(2026, 7, 20, 12, tzinfo=dt.timezone.utc)

EXPECTED_DEFINITIONS = {
    "idx_qws_codex_load_order": (
        "ON quota_window_snapshots(source_root_key, captured_at_utc, "
        "resets_at_utc, source_path, line_offset, canonical_resets_at_utc) "
        "WHERE source='codex'"),
    "idx_codex_entries_root_path_time": (
        "ON codex_session_entries(source_root_key, source_path, timestamp_utc)"),
    "idx_codex_files_alias_recent": (
        "ON codex_session_files(last_ingested_at, path) WHERE "
        "last_native_thread_id IS NOT NULL AND last_native_thread_id != ''"),
    "idx_codex_threads_recent": (
        "ON codex_conversation_threads(last_seen_utc, conversation_key)"),
    "idx_entries_model_time": (
        "ON session_entries(model, timestamp_utc, input_tokens, output_tokens, "
        "cache_create_tokens, cache_read_tokens)"),
    "idx_codex_entries_model_time": (
        "ON codex_session_entries(model, timestamp_utc, total_tokens)"),
    "idx_codex_window_attributions_read_order": (
        "ON codex_window_attributions(window_minutes ASC, asserted_at_utc ASC, "
        "op_id ASC)"),
}


@pytest.fixture
def store(monkeypatch, tmp_path):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    conn = ns["open_cache_db"]()
    try:
        conn.executemany(
            "INSERT INTO session_entries (source_path, line_offset,"
            " timestamp_utc, model, msg_id, req_id, input_tokens,"
            " output_tokens, cache_create_tokens, cache_read_tokens)"
            " VALUES (?,?,?,?,?,?,?,?,?,?)",
            [("/p/a.jsonl", i, ts, model, f"m{i}", f"r{i}", 10, 5, 3, 2)
             for i, (ts, model) in enumerate((
                 ("2026-07-19T10:00:00Z", "claude-opus-4-7"),
                 ("2026-07-19T11:00:00Z", "claude-sonnet-4-6"),
                 ("2026-05-01T11:00:00Z", "claude-opus-4-7"),
             ))])
        conn.executemany(
            "INSERT INTO codex_session_entries (source_path, line_offset,"
            " timestamp_utc, session_id, model, total_tokens, source_root_key)"
            " VALUES (?,?,?,?,?,?,?)",
            [("/c/a.jsonl", i, ts, "s1", model, 100, "r" * 32)
             for i, (ts, model) in enumerate((
                 ("2026-07-19T10:00:00Z", "gpt-5"),
                 ("2026-05-01T10:00:00Z", "gpt-5.3-codex-spark"),
             ))])
        conn.commit()
    finally:
        conn.close()
    return ns


def _normalized(sql: str) -> str:
    return " ".join(str(sql).split())


def test_every_read_index_has_its_declared_definition(store):
    import _cctally_core

    conn = sqlite3.connect(_cctally_core.CACHE_DB_PATH)
    try:
        for name, tail in EXPECTED_DEFINITIONS.items():
            row = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='index' AND name=?",
                (name,)).fetchone()
            assert row is not None, f"{name} is missing from a fresh cache.db"
            assert _normalized(row[0]).endswith(_normalized(tail)), row[0]
    finally:
        conn.close()


def test_the_all_history_pricing_scan_streams_through_the_covering_indexes(
        store):
    """`pricing-check`'s all-history scan is unchanged by #1216 §5.4: one
    `GROUP BY model` per table, streamed through its covering index."""
    import _cctally_pricing_check as pricing

    with guard.capture_sql_plans() as recorder:
        pricing._pricing_observed_models(NOW, since=None)
    scans = [statement for statement in recorder.statements
             if statement.sql.endswith("GROUP BY model")]
    assert len(scans) == 2, [statement.sql for statement in scans]
    for statement in scans:
        assert not any(marker in detail for detail in statement.plan
                       for marker in guard.TEMP_MARKERS), statement
        assert any("USING COVERING INDEX idx_entries_model_time" in detail
                   or "USING COVERING INDEX idx_codex_entries_model_time" in detail
                   for detail in statement.plan), statement


_COVERING = ("idx_entries_model_time", "idx_codex_entries_model_time")


def test_the_windowed_pricing_scan_seeks_each_model_in_its_covering_index(
        store):
    """#1216 §5.4 (failure: doctor's 30-day `GROUP BY model` read every row
    of the covering index, because the window sits on its second column,
    0.62 CPU-s per dashboard window at full size). The windowed form makes
    a constrained SEARCH on the covering index for the model advancement
    and for both aggregates, scans neither history table nor its indexes,
    and its plan was captured (an EXPLAIN failure fails)."""
    import _cctally_pricing_check as pricing

    with guard.capture_sql_plans() as recorder:
        pricing._pricing_observed_models(NOW)
    assert not [s for s in recorder.statements
                if s.sql.endswith("GROUP BY model")], "the replaced scan ran"
    windowed = [s for s in recorder.statements
                if s.sql.startswith("WITH RECURSIVE m(model)")]
    assert len(windowed) == 2, [s.sql for s in recorder.statements]
    for statement in windowed:
        assert not guard.explain_failed(statement), statement.plan
        assert not guard.history_scans(statement), statement.plan
        assert not any(marker in detail for detail in statement.plan
                       for marker in guard.TEMP_MARKERS), statement.plan
        seeks = [detail for detail in statement.plan
                 if detail.startswith("SEARCH ")
                 and any(f"USING COVERING INDEX {name} " in detail + " "
                         for name in _COVERING)]
        assert any(detail.endswith("(model>?)") for detail in seeks), (
            statement.plan)
        assert sum(detail.endswith("(model=? AND timestamp_utc>?)")
                   for detail in seeks) == 2, statement.plan


def _grouped_reference(conn, cutoff_iso):
    """The replaced statement's rows, in its own order, per provider."""
    import _cctally_pricing_check as pricing

    out = []
    for provider, table, tok, _index, _windowed in (
            pricing._PRICING_SCAN_TABLES):
        for model, count, total in conn.execute(
                f"SELECT model, COUNT(*), SUM({tok}) FROM {table} "
                "WHERE timestamp_utc >= ? AND model IS NOT NULL "
                "GROUP BY model", (cutoff_iso,)):
            out.append((provider, model, int(count or 0), int(total or 0)))
    return out


def _cache_conn():
    import _cctally_core

    return sqlite3.connect(_cctally_core.CACHE_DB_PATH)


def test_the_windowed_pricing_scan_equals_the_grouped_form(store):
    """#1216 §5.4: detects a missed, invented or reordered unpriced model.
    The windowed rows equal the replaced `GROUP BY` rows, in order, across
    models with no row in the window, an undecodable model that exists only
    before the window beside a recent unpriced model (the CTE decodes it,
    so it falls back on the same snapshot), both tables, and a store
    without the migration 047 indexes."""
    import _cctally_pricing_check as pricing

    cutoff = (NOW - dt.timedelta(days=30)).isoformat()
    conn = _cache_conn()
    try:
        conn.executemany(
            "INSERT INTO session_entries (source_path, line_offset,"
            " timestamp_utc, model, input_tokens) VALUES (?,?,?,?,1)",
            [("/p/b.jsonl", 1, "2026-07-18T00:00:00Z", "zz-unpriced"),
             ("/p/b.jsonl", 2, "2026-07-18T00:00:00Z", "Claude-Upper"),
             ("/p/b.jsonl", 3, "2026-04-01T00:00:00Z", "only-old")])
        conn.execute(
            "INSERT INTO codex_session_entries (source_path, line_offset,"
            " timestamp_utc, session_id, model, total_tokens,"
            " source_root_key) VALUES ('/c/b.jsonl', 1,"
            " '2026-07-18T00:00:00Z', 's', 'gpt-unpriced', 7, ?)",
            ("r" * 32,))
        conn.commit()
        expected = _grouped_reference(conn, cutoff)
    finally:
        conn.close()
    assert pricing._pricing_observed_models(NOW) == expected
    assert [m for _p, m, _c, _t in expected] == [
        "Claude-Upper", "claude-opus-4-7", "claude-sonnet-4-6",
        "zz-unpriced", "gpt-5", "gpt-unpriced"], "non-vacuity"
    conn = _cache_conn()
    try:
        conn.execute(
            "INSERT INTO session_entries (source_path, line_offset,"
            " timestamp_utc, model) VALUES ('/p/c.jsonl', 1,"
            " '2026-03-01T00:00:00Z', CAST(x'c328ff' AS TEXT))")
        conn.commit()
    finally:
        conn.close()
    with guard.capture_sql_plans() as recorder:
        got = pricing._pricing_observed_models(NOW)
    assert got == expected
    assert [s for s in recorder.statements
            if s.sql.endswith("GROUP BY model")
            and "session_entries" in s.sql and "codex" not in s.sql], (
        "non-vacuity: the undecodable model never reached the fallback")
    conn = _cache_conn()
    try:
        conn.execute("DROP INDEX idx_entries_model_time")
        conn.execute("DROP INDEX idx_codex_entries_model_time")
        conn.commit()
    finally:
        conn.close()
    with guard.capture_sql_plans() as recorder:
        got = pricing._pricing_observed_models(NOW)
    assert got == expected
    assert not [s for s in recorder.statements
                if s.sql.startswith("WITH RECURSIVE")], (
        "the windowed form ran without its covering index")


class _UnitReader:
    """A `StatementReader`'s unit surface over a plain connection: BEGIN and
    ROLLBACK end and open its transaction, and ``unit_in_transaction`` is
    SQLite's own flag. ``on_windowed`` runs before the windowed statement."""

    def __init__(self, conn, on_windowed=None):
        self.conn = conn
        self.on_windowed = on_windowed
        self.statements = []

    def execute(self, sql, params=()):
        self.statements.append(sql)
        if sql in ("BEGIN", "ROLLBACK"):
            if sql == "ROLLBACK" and not self.conn.in_transaction:
                return self.conn.execute("SELECT 1")
            return self.conn.execute(sql)
        if sql.startswith("WITH RECURSIVE") and self.on_windowed:
            return self.on_windowed(self.conn, sql, params)
        return self.conn.execute(sql, params)

    def unit_in_transaction(self):
        return self.conn.in_transaction


def _windowed(conn, reader, provider="claude"):
    import _cctally_pricing_check as pricing

    cutoff = (NOW - dt.timedelta(days=30)).isoformat()
    _p, table, tok, index, windowed = next(
        row for row in pricing._PRICING_SCAN_TABLES if row[0] == provider)
    grouped = (f"SELECT model, COUNT(*), SUM({tok}) FROM {table} "
               "WHERE timestamp_utc >= ? AND model IS NOT NULL GROUP BY model")
    return pricing._windowed_observed_model_rows(
        reader, index, windowed, grouped, cutoff), grouped, cutoff


def test_a_windowed_pricing_failure_falls_back_only_in_a_live_transaction(
        store):
    """#1216 §5.4 (review F4, N5, R3): an interrupted windowed read leaves
    the transaction live and falls back to the replaced statement on the
    same snapshot; a failure after SQLite ended the transaction runs no
    replacement statement and takes the existing failure path."""
    conn = _cache_conn()
    conn.isolation_level = None
    try:
        def interrupted(c, sql, params):
            c.set_progress_handler(lambda: 1, 1)
            try:
                return c.execute(sql, params)
            finally:
                c.set_progress_handler(None, 0)

        reader = _UnitReader(conn, interrupted)
        rows, grouped, cutoff = _windowed(conn, reader)
        assert [tuple(r) for r in rows] == [
            tuple(r) for r in conn.execute(grouped, (cutoff,))]
        assert grouped in reader.statements, "no fallback ran"

        def ended(c, sql, params):
            c.execute("ROLLBACK")
            assert not c.in_transaction
            raise sqlite3.OperationalError("disk I/O error")

        reader = _UnitReader(conn, ended)
        with pytest.raises(sqlite3.OperationalError, match="disk I/O"):
            _windowed(conn, reader)
        assert grouped not in reader.statements, (
            "a replacement ran after the transaction ended")
    finally:
        conn.close()


def test_the_windowed_pricing_scan_skips_null_models(tmp_path):
    """#1216 §5.4 (review N8): NULL models, which only a legacy-shaped table
    can hold (both current `model` columns are `TEXT NOT NULL`), appear in
    neither form."""
    conn = sqlite3.connect(str(tmp_path / "legacy.db"), isolation_level=None)
    try:
        conn.execute(
            "CREATE TABLE session_entries (model TEXT, timestamp_utc TEXT,"
            " input_tokens INTEGER, output_tokens INTEGER,"
            " cache_create_tokens INTEGER, cache_read_tokens INTEGER)")
        conn.execute(
            "CREATE INDEX idx_entries_model_time ON session_entries(model,"
            " timestamp_utc, input_tokens, output_tokens,"
            " cache_create_tokens, cache_read_tokens)")
        conn.executemany(
            "INSERT INTO session_entries VALUES (?, ?, 1, 2, 3, 4)",
            [(None, "2026-07-19T00:00:00Z"), ("b", "2026-07-19T00:00:00Z"),
             (None, "2026-07-18T00:00:00Z"), ("a", "2026-07-19T00:00:00Z"),
             ("c", "2026-01-01T00:00:00Z")])
        reader = _UnitReader(conn)
        rows, grouped, cutoff = _windowed(conn, reader)
        assert [tuple(r) for r in rows] == [
            tuple(r) for r in conn.execute(grouped, (cutoff,))] == [
            ("a", 1, 10), ("b", 1, 10)]
        assert grouped not in reader.statements
    finally:
        conn.close()


def test_pricing_scan_output_does_not_depend_on_the_indexes(store):
    import _cctally_core
    import _cctally_pricing_check as pricing

    with_indexes = (pricing._pricing_observed_models(NOW),
                    pricing._pricing_observed_models(NOW, since=None))
    conn = sqlite3.connect(_cctally_core.CACHE_DB_PATH)
    try:
        conn.execute("DROP INDEX idx_entries_model_time")
        conn.execute("DROP INDEX idx_codex_entries_model_time")
        conn.commit()
    finally:
        conn.close()
    without_indexes = (pricing._pricing_observed_models(NOW),
                       pricing._pricing_observed_models(NOW, since=None))
    assert with_indexes == without_indexes
    assert len(with_indexes[1]) == 4, "non-vacuity: four observed models"


# ── Amendment 1 item 1: the window-attribution read order ────────────────────

LEGACY_ATTRIBUTION_SQL = (
    "SELECT op_id, account_key, source_root_key, logical_limit_key, "
    "       observed_slot, window_minutes, raw_resets_at_utc, "
    "       canonical_resets_at_utc, asserted_at_utc "
    "FROM codex_window_attributions "
    "WHERE retracted_by_op_id IS {retracted} "
    "  AND window_minutes = ? "
    "  AND account_key <> ?"
)
ROOT_1 = "1" * 32
ROOT_2 = "2" * 32
ROOT_3 = "3" * 32
ACCOUNT_A = "a" * 32
ACCOUNT_B = "b" * 32
WEEK = ["2026-07-21T00:00:00Z"]
#: (op_id, account, root, window, witnesses JSON, asserted, retracted_by).
#: Inserted in this order, which is deliberately NOT the assertion order.
ATTRIBUTIONS = (
    ("o:5", ACCOUNT_A, ROOT_1, 10080, json.dumps(WEEK),
     "2026-07-20T10:00:00.000000Z", None),
    # Equal assertion instant: op_id breaks the tie (o:3 before o:5).
    ("o:3", ACCOUNT_B, ROOT_2, 10080, json.dumps(WEEK),
     "2026-07-20T10:00:00.000000Z", None),
    ("o:1", ACCOUNT_A, ROOT_1, 10080, json.dumps(WEEK),
     "2026-07-20T11:00:00.000000Z", None),
    ("o:9", ACCOUNT_A, ROOT_3, 10080, json.dumps(WEEK),
     "2026-07-19T09:00:00.000000Z", None),
    # Excluded: the sentinel account, and a 5-hour window.
    ("o:2", "unattributed", ROOT_1, 10080, json.dumps(WEEK),
     "2026-07-18T00:00:00.000000Z", None),
    ("o:4", ACCOUNT_A, ROOT_1, 300, json.dumps(WEEK),
     "2026-07-18T00:00:00.000000Z", None),
    # Malformed witnesses: skipped after the read, wherever they sort.
    ("o:6", ACCOUNT_B, ROOT_2, 10080, "{not json",
     "2026-07-17T00:00:00.000000Z", None),
    ("o:7", ACCOUNT_B, ROOT_2, 10080, "[]", "2026-07-17T00:00:00.000000Z", None),
    ("o:11", ACCOUNT_A, ROOT_2, 10080, json.dumps(WEEK[0]),
     "2026-07-21T00:00:00.000000Z", None),
    # Retracted records (the retracted read returns these), one tie, one
    # malformed and one on the sentinel account.
    ("o:8", ACCOUNT_B, ROOT_1, 10080, json.dumps(WEEK),
     "2026-07-20T12:00:00.000000Z", "o:x1"),
    ("o:10", ACCOUNT_A, ROOT_3, 10080, json.dumps(WEEK),
     "2026-07-20T12:00:00.000000Z", "o:x2"),
    ("o:12", ACCOUNT_B, ROOT_3, 10080, "{not json",
     "2026-07-16T00:00:00.000000Z", "o:x3"),
    ("o:13", "unattributed", ROOT_2, 10080, json.dumps(WEEK),
     "2026-07-15T00:00:00.000000Z", "o:x4"),
    ("o:14", ACCOUNT_B, ROOT_2, 10080, json.dumps(WEEK),
     "2026-07-14T00:00:00.000000Z", "o:x5"),
)
ROOT_SELECTIONS = {
    "absent": None,
    "empty": set(),
    "single": {ROOT_1},
    "multiple": {ROOT_1, ROOT_2},
    "every": {ROOT_1, ROOT_2, ROOT_3},
    "unknown": {"z" * 32},
}


def _legacy_attributions(conn, *, source_root_keys=None, retracted_only=False):
    """``load_active_window_attributions`` as it was at ``56e66f07a``."""
    sql = LEGACY_ATTRIBUTION_SQL.format(
        retracted="NOT NULL" if retracted_only else "NULL")
    params: list = [10080, "unattributed"]
    if source_root_keys is not None:
        keys = sorted({str(k) for k in source_root_keys})
        if not keys:
            return ()
        sql += " AND source_root_key IN (%s)" % ",".join("?" * len(keys))
        params.extend(keys)
    sql += " ORDER BY asserted_at_utc ASC, op_id ASC"
    rows = []
    for row in conn.execute(sql, params):
        try:
            witnesses = json.loads(row[6])
        except (ValueError, TypeError):
            continue
        if not isinstance(witnesses, list) or not witnesses:
            continue
        rows.append({
            "op_id": row[0], "account_key": row[1], "source_root_key": row[2],
            "logical_limit_key": row[3], "observed_slot": row[4],
            "window_minutes": int(row[5]),
            "raw_resets_at_utc": tuple(str(w) for w in witnesses),
            "canonical_resets_at_utc": row[7], "asserted_at_utc": row[8],
        })
    return tuple(rows)


@pytest.fixture
def attributions(store):
    import _cctally_core

    conn = sqlite3.connect(_cctally_core.CACHE_DB_PATH)
    try:
        conn.executemany(
            "INSERT INTO codex_window_attributions (op_id, account_key,"
            " source_root_key, logical_limit_key, observed_slot, window_minutes,"
            " raw_resets_at_utc, canonical_resets_at_utc, asserted_at_utc,"
            " retracted_by_op_id) VALUES (?,?,?,'weekly','primary',?,?,?,?,?)",
            [(op, account, root, window, witnesses, WEEK[0], asserted, retracted)
             for op, account, root, window, witnesses, asserted, retracted
             in ATTRIBUTIONS])
        conn.commit()
    finally:
        conn.close()
    return store


@pytest.mark.parametrize("retracted_only", [False, True])
@pytest.mark.parametrize("selection", sorted(ROOT_SELECTIONS))
def test_the_attribution_read_returns_the_legacy_tuple(
    attributions, selection, retracted_only,
):
    import _cctally_cache
    import _cctally_core

    roots = ROOT_SELECTIONS[selection]
    conn = sqlite3.connect(_cctally_core.CACHE_DB_PATH)
    try:
        new = _cctally_cache.load_active_window_attributions(
            conn, source_root_keys=roots, retracted_only=retracted_only)
        old = _legacy_attributions(
            conn, source_root_keys=roots, retracted_only=retracted_only)
    finally:
        conn.close()
    assert new == old


def test_the_attribution_fixture_exercises_ties_and_exclusions(attributions):
    """Non-vacuity of the equivalence matrix above."""
    import _cctally_cache
    import _cctally_core

    conn = sqlite3.connect(_cctally_core.CACHE_DB_PATH)
    try:
        active = _cctally_cache.load_active_window_attributions(conn)
        retracted = _cctally_cache.load_active_window_attributions(
            conn, retracted_only=True)
        multiple = _cctally_cache.load_active_window_attributions(
            conn, source_root_keys={ROOT_1, ROOT_2})
    finally:
        conn.close()
    assert [row["op_id"] for row in active] == ["o:9", "o:3", "o:5", "o:1"]
    assert [row["op_id"] for row in retracted] == ["o:14", "o:10", "o:8"]
    assert [row["op_id"] for row in multiple] == ["o:3", "o:5", "o:1"]


@pytest.mark.parametrize("retracted_only", [False, True])
@pytest.mark.parametrize("selection", ["absent", "single", "every"])
def test_the_attribution_read_streams_in_assertion_order(
    attributions, selection, retracted_only,
):
    import _cctally_cache
    import _cctally_core

    with guard.capture_sql_plans() as recorder:
        conn = sqlite3.connect(_cctally_core.CACHE_DB_PATH)
        try:
            _cctally_cache.load_active_window_attributions(
                conn, source_root_keys=ROOT_SELECTIONS[selection],
                retracted_only=retracted_only)
        finally:
            conn.close()
    reads = [statement for statement in recorder.statements
             if "FROM codex_window_attributions" in statement.sql]
    assert len(reads) == 1, [statement.sql for statement in reads]
    (read,) = reads
    assert not any(marker in detail for detail in read.plan
                   for marker in guard.TEMP_MARKERS), read.plan
    assert any("idx_codex_window_attributions_read_order" in detail
               for detail in read.plan), read.plan
