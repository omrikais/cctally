"""Migration 054's change-feed, scope, count and readiness triggers (#862).

Every case drives REAL statements against the real schema (``_apply_cache_schema``
plus the 054 helper) and reads the feed the triggers wrote; no feed row is
written by hand. Arming is done the way the owner phase will do it (marker,
provider rows, arm key), because the owner phase lands later.

Detects: a feed that fires before it is armed or while suppressed (a downgrade
or bulk operation would then emit events nobody can trust); an implicit
REPLACE whose displaced row is never retracted (``recursive_triggers`` is off,
so no delete trigger fires), or is retracted twice (an ignored duplicate later
deleted); a stamp-only or unchanged-identity rewrite that writes feed rows on
every append; a ``retraction_seq`` that misses or double-counts a deletion; a
seeded count that drifts from the base table; a Codex clear or an older
writer's Claude wipe that leaves the provider ``ready`` (readers would then
publish partial values); a completion that never returns it to ``ready``; a
readiness revert that does not count as a retraction; and a trigger body that
scans or counts a base table (O(history) work per write). The cases that also
run the cache writer or the read-model owner live in
``tests/test_read_model_feed_protocol.py``, so this module tests only
``bin/_cctally_db.py`` and the libraries.
"""
from __future__ import annotations

import re
import sqlite3

import pytest

from conftest import load_script


MIGRATION = "054_accounting_read_models"
CLEAR = "codex_accounting_bulk_clear"
COMPLETE = "dashboard_codex_full_walk_complete"
VERDICT = "claude_ingest_walk_complete"
RESIDUAL = "claude_ingest_walk_orphan_residual"
COUNT_TABLES = {
    "session_entries": ("claude", "SELECT COUNT(*) FROM session_entries"),
    "session_files": ("claude", "SELECT COUNT(*) FROM session_files"),
    "codex_session_entries": (
        "codex", "SELECT COUNT(*) FROM codex_session_entries"),
    "codex_session_files": ("codex", "SELECT COUNT(*) FROM codex_session_files"),
    "codex_source_roots": ("codex", "SELECT COUNT(*) FROM codex_source_roots"),
    "quota_window_snapshots:codex": (
        "codex",
        "SELECT COUNT(*) FROM quota_window_snapshots WHERE source = 'codex'"),
}


@pytest.fixture(scope="module")
def ns():
    return load_script()


@pytest.fixture
def db(ns):
    import _cctally_db
    return _cctally_db


@pytest.fixture
def conn(db, tmp_path):
    connection = sqlite3.connect(tmp_path / "cache.db", isolation_level=None)
    connection.execute(
        "CREATE TABLE schema_migrations "
        "(name TEXT PRIMARY KEY, applied_at_utc TEXT NOT NULL)")
    db._apply_cache_schema(connection)
    yield connection
    connection.close()


def _arm(conn, *, claude="ready", codex="ready", marker=True, key=True,
         seed=True):
    if marker:
        conn.execute("INSERT INTO schema_migrations VALUES (?, 'fixture')",
                     (MIGRATION,))
    for provider, state in (("claude", claude), ("codex", codex)):
        conn.execute(
            "INSERT INTO accounting_provider_state (provider, state,"
            " rebuild_token, rebuild_origin, changed_at)"
            " VALUES (?, ?, 'tok0', NULL, 'fixture')", (provider, state))
        conn.execute(
            "INSERT INTO accounting_feed_state (provider, format, feed_epoch)"
            " VALUES (?, 1, ?)", (provider, f"epoch-{provider}"))
    if seed:
        for count_key, (provider, sql) in COUNT_TABLES.items():
            conn.execute(
                "INSERT INTO read_model_counts (count_key, provider, n, seeded)"
                " VALUES (?, ?, ?, 1)",
                (count_key, provider, conn.execute(sql).fetchone()[0]))
    if key:
        conn.execute(
            "INSERT INTO cache_meta (key, value) VALUES"
            " ('accounting_feed_armed', '1')")


def _feed(conn, *, provider=None):
    sql = ("SELECT seq, provider, source_table, op, row_id, old_row_id"
           " FROM accounting_change_feed")
    args = ()
    if provider is not None:
        sql += " WHERE provider = ?"
        args = (provider,)
    return conn.execute(sql + " ORDER BY seq", args).fetchall()


def _ops(conn, provider=None):
    return [(row[2], row[3]) for row in _feed(conn, provider=provider)]


def _state(conn, provider):
    return conn.execute(
        "SELECT p.state, p.rebuild_token, p.rebuild_origin, f.feed_epoch,"
        " f.head_seq, f.retraction_seq"
        " FROM accounting_provider_state AS p"
        " JOIN accounting_feed_state AS f USING (provider)"
        " WHERE provider = ?", (provider,)).fetchone()


def _assert_counts_match(conn):
    for count_key, (_provider, sql) in COUNT_TABLES.items():
        row = conn.execute(
            "SELECT n, seeded FROM read_model_counts WHERE count_key = ?",
            (count_key,)).fetchone()
        if row is not None and row[1] == 1:
            assert row[0] == conn.execute(sql).fetchone()[0], count_key


def _claude_row(conn, path="/p/a.jsonl", offset=0, msg="m1", req="r1",
                ts="2026-03-01T12:00:00Z", tokens=10, cost=None, entry_id=None,
                verb="INSERT"):
    columns = ["source_path", "line_offset", "timestamp_utc", "model",
               "msg_id", "req_id", "input_tokens", "output_tokens",
               "cost_usd_raw"]
    values = [path, offset, ts, "claude-x", msg, req, tokens, 1, cost]
    if entry_id is not None:
        columns.insert(0, "id")
        values.insert(0, entry_id)
    conn.execute(
        f"{verb} INTO session_entries ({', '.join(columns)}) VALUES"
        f" ({', '.join('?' * len(values))})", values)


def _codex_row(conn, path="rel/x.jsonl", offset=0, verb="INSERT",
               tokens=100):
    conn.execute(
        f"{verb} INTO codex_session_entries (source_path, line_offset,"
        " timestamp_utc, session_id, model, input_tokens, source_root_key,"
        " conversation_key) VALUES (?, ?, '2026-03-01T00:00:00Z', 's', 'gpt-5',"
        " ?, 'rk', 'conv')", (path, offset, tokens))


# ── arming ──────────────────────────────────────────────────────────────────

@pytest.mark.parametrize(
    "missing", ["marker", "arm_key", "provider_ready", "suppression"])
def test_entry_feed_is_inert_until_armed(conn, missing):
    _arm(conn, marker=missing != "marker", key=missing != "arm_key",
         claude="rebuilding" if missing == "provider_ready" else "ready")
    if missing == "suppression":
        conn.execute("INSERT INTO cache_meta VALUES"
                     " ('accounting_feed_suppress', '1')")
    _claude_row(conn)
    conn.execute("DELETE FROM session_entries")
    assert _feed(conn, provider="claude") == []
    assert _state(conn, "claude")[5] == 0


def test_armed_insert_writes_one_event_with_bit_exact_images(conn):
    _arm(conn)
    _claude_row(conn, cost=0.1 + 0.2)
    feed = conn.execute(
        "SELECT op, row_id, n0, n2, n14, typeof(n14), n3, typeof(n6),"
        " o0 FROM accounting_change_feed").fetchall()
    entry_id = conn.execute("SELECT id FROM session_entries").fetchone()[0]
    assert feed == [("insert", entry_id, "/p/a.jsonl", "2026-03-01T12:00:00Z",
                     0.1 + 0.2, "real", "m1", "null", None)]
    seq, head = feed and conn.execute(
        "SELECT MAX(seq) FROM accounting_change_feed").fetchone()[0], \
        _state(conn, "claude")[4]
    assert head == seq
    _assert_counts_match(conn)


def test_trigger_writes_land_only_in_054_tables(conn, db):
    """The dynamic-target trigger DDL (frozen by count in
    test_stats_writer_surface_386) never writes a table outside 054."""
    _arm(conn)
    writes = {sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE,
              sqlite3.SQLITE_DELETE}
    seen = []

    def authorizer(action, target, _column, _schema, origin):
        if action in writes and (origin or "").startswith("trg_rm_"):
            seen.append(target)
        return sqlite3.SQLITE_OK

    conn.set_authorizer(authorizer)
    _claude_row(conn)
    _codex_row(conn)
    _codex_file(conn)
    conn.execute(f"INSERT INTO cache_meta VALUES ('{CLEAR}', '1')")
    conn.execute(f"INSERT INTO cache_meta VALUES ('{VERDICT}', 'x')")
    conn.execute(f"DELETE FROM cache_meta WHERE key = '{VERDICT}'")
    conn.execute("DELETE FROM session_entries")
    conn.set_authorizer(None)
    assert seen and set(seen) <= set(db.ACCOUNTING_READ_MODEL_TABLES)


# ── real statements on the entry tables ─────────────────────────────────────

def test_ignored_duplicate_later_deleted_is_retracted_once(conn):
    _arm(conn)
    _claude_row(conn)
    _claude_row(conn, verb="INSERT OR IGNORE")  # same physical + dedup key
    conn.execute("DELETE FROM session_entries")
    assert _ops(conn) == [("session_entries", "insert"),
                          ("session_entries", "delete")]
    assert _state(conn, "claude")[5] == 1
    _assert_counts_match(conn)


def test_stamp_only_update_writes_nothing(conn):
    _arm(conn)
    _claude_row(conn)
    before = _feed(conn)
    conn.execute("UPDATE session_entries SET mutation_seq = mutation_seq + 7,"
                 " mutation_min_ts = 'x', attribution_decision_key = 'k'")
    conn.execute("UPDATE session_entries SET model = model")
    assert _feed(conn) == before


def test_replace_colliding_on_the_primary_key(conn):
    _arm(conn)
    _claude_row(conn, entry_id=5)
    _claude_row(conn, entry_id=5, path="/p/b.jsonl", msg="m2", req="r2",
                verb="INSERT OR REPLACE")
    assert _ops(conn) == [("session_entries", "insert"),
                          ("session_entries", "delete"),
                          ("session_entries", "insert")]
    displaced = conn.execute(
        "SELECT row_id, o0 FROM accounting_change_feed WHERE op = 'delete'"
    ).fetchall()
    assert displaced == [(5, "/p/a.jsonl")]
    assert _state(conn, "claude")[5] == 1
    _assert_counts_match(conn)


def test_replace_colliding_on_several_unique_keys(conn):
    _arm(conn)
    _claude_row(conn, path="/p/a.jsonl", offset=0, msg="m1", req="r1")
    _claude_row(conn, path="/p/b.jsonl", offset=0, msg="m2", req="r2")
    # Physical key of the first row, dedup key of the second: both go.
    _claude_row(conn, path="/p/a.jsonl", offset=0, msg="m2", req="r2",
                verb="REPLACE")
    deletes = sorted(conn.execute(
        "SELECT o0, o3 FROM accounting_change_feed WHERE op = 'delete'"))
    assert deletes == [("/p/a.jsonl", "m1"), ("/p/b.jsonl", "m2")]
    assert _ops(conn)[-1] == ("session_entries", "insert")
    assert _state(conn, "claude")[5] == 2
    assert conn.execute("SELECT COUNT(*) FROM session_entries").fetchone()[0] == 1
    _assert_counts_match(conn)


def test_update_or_replace_taking_another_rows_id(conn):
    _arm(conn)
    _claude_row(conn, entry_id=1, path="/p/a.jsonl", msg="m1", req="r1")
    _claude_row(conn, entry_id=2, path="/p/b.jsonl", msg="m2", req="r2")
    conn.execute("UPDATE OR REPLACE session_entries SET id = 2 WHERE id = 1")
    tail = conn.execute(
        "SELECT op, row_id, old_row_id, o0, n0 FROM accounting_change_feed"
        " ORDER BY seq").fetchall()[2:]
    # Both old contributions retracted: row 2 displaced, row 1 moved to id 2.
    assert tail == [("delete", 2, 2, "/p/b.jsonl", None),
                    ("update", 2, 1, "/p/a.jsonl", "/p/a.jsonl")]
    assert _state(conn, "claude")[5] == 1
    _assert_counts_match(conn)


def test_key_change_with_zero_displaced_rows(conn):
    _arm(conn)
    _claude_row(conn)
    conn.execute("UPDATE session_entries SET line_offset = 9")
    assert _ops(conn) == [("session_entries", "insert"),
                          ("session_entries", "update")]
    assert _state(conn, "claude")[5] == 0


def test_outer_or_ignore_and_or_replace_reach_trigger_bodies(conn):
    """The outer policy propagates into every body statement; none of them
    may conflict, so each still writes its row."""
    _arm(conn)
    _codex_row(conn, verb="INSERT OR IGNORE")
    _codex_row(conn, verb="INSERT OR IGNORE")  # ignored: no event
    _codex_row(conn, verb="INSERT OR REPLACE", tokens=7)  # physical REPLACE
    assert _ops(conn, "codex") == [
        ("codex_session_entries", "insert"),
        ("codex_session_entries", "delete"),
        ("codex_session_entries", "insert")]
    assert _state(conn, "codex")[5] == 1
    _assert_counts_match(conn)


def test_codex_delete_and_heads_are_per_provider(conn):
    _arm(conn)
    _claude_row(conn)
    _codex_row(conn)
    conn.execute("DELETE FROM codex_session_entries")
    assert _state(conn, "codex")[4] == conn.execute(
        "SELECT MAX(seq) FROM accounting_change_feed WHERE provider = 'codex'"
    ).fetchone()[0]
    assert _state(conn, "claude")[4] == conn.execute(
        "SELECT MAX(seq) FROM accounting_change_feed WHERE provider = 'claude'"
    ).fetchone()[0]
    assert (_state(conn, "claude")[5], _state(conn, "codex")[5]) == (0, 1)


# ── scope tables ────────────────────────────────────────────────────────────

def _codex_file(conn, path="/r/a/rollout.jsonl", offset=10, ingested="t1",
                native="n1", verb="INSERT", root="rk"):
    conn.execute(
        f"{verb} INTO codex_session_files (path, size_bytes, mtime_ns,"
        " last_byte_offset, last_ingested_at, source_root_key,"
        " last_native_thread_id) VALUES (?, 1, 1, ?, ?, ?, ?)",
        (path, offset, ingested, root, native))


def test_unchanged_identity_rewrite_writes_no_scope_row(conn):
    _arm(conn)
    _codex_file(conn)
    first = _ops(conn)
    # A cursor append rewrites every identity column with the same values.
    conn.execute(
        "UPDATE codex_session_files SET size_bytes = 2, last_byte_offset = 20,"
        " source_root_key = 'rk', last_native_thread_id = 'n1',"
        " account_key = NULL")
    assert _ops(conn) == first == [("codex_session_files", "scope")]
    conn.execute("UPDATE codex_session_files SET account_key = 'acct'")
    assert _ops(conn)[-1] == ("codex_session_files", "scope")
    assert len(_ops(conn)) == 2
    _assert_counts_match(conn)


@pytest.mark.parametrize(
    ("table", "first", "second", "displaced"),
    [
        ("session_files",
         "INSERT INTO session_files (path, size_bytes, mtime_ns,"
         " last_byte_offset, last_ingested_at, session_id)"
         " VALUES ('/p/a.jsonl', 1, 1, 1, 't', 's1')",
         "INSERT OR REPLACE INTO session_files (path, size_bytes, mtime_ns,"
         " last_byte_offset, last_ingested_at, session_id)"
         " VALUES ('/p/a.jsonl', 1, 1, 1, 't', 's2')", 1),
        ("codex_conversation_threads",
         "INSERT INTO codex_conversation_threads (conversation_key,"
         " source_root_key, native_thread_id, root_thread_id, source_path)"
         " VALUES ('c1', 'rk', 'n1', 'root', '/r/a.jsonl'),"
         " ('c2', 'rk', 'n2', 'root', '/r/b.jsonl')",
         # Collides with c1 on the key and with c2 on the composite unique.
         "REPLACE INTO codex_conversation_threads (conversation_key,"
         " source_root_key, native_thread_id, root_thread_id, source_path)"
         " VALUES ('c1', 'rk', 'n2', 'root', '/r/c.jsonl')", 2),
        ("codex_source_roots",
         "INSERT INTO codex_source_roots VALUES ('rk1', '/a', 't', 't'),"
         " ('rk2', '/b', 't', 't')",
         "REPLACE INTO codex_source_roots VALUES ('rk1', '/b', 't', 't')", 2),
    ],
)
def test_scope_replace_retracts_every_displaced_identity(conn, table, first,
                                                         second, displaced):
    _arm(conn)
    conn.execute(first)
    before = len(_feed(conn))
    conn.execute(second)
    rows = conn.execute(
        "SELECT op, o0, n0 FROM accounting_change_feed WHERE seq > ?"
        " ORDER BY seq", (before,)).fetchall()
    assert all(op == "scope" for op, _o, _n in rows)
    assert sum(1 for _op, o, n in rows if o is not None and n is None) \
        == displaced
    assert rows[-1][1] is None and rows[-1][2] is not None  # the new image
    _assert_counts_match(conn)


def test_quota_scope_rows_and_count_predicate(conn):
    _arm(conn)
    insert = (
        "INSERT INTO quota_window_snapshots (source, source_root_key,"
        " source_path, line_offset, captured_at_utc, observed_slot,"
        " logical_limit_key, window_minutes, used_percent, resets_at_utc)"
        " VALUES (?, ?, '/r/q.jsonl', ?, 't', 'primary', 'codex:primary', 300,"
        " 1.0, 'reset')")
    conn.execute(insert, ("codex", "rk", 0))
    conn.execute(insert, ("claude", None, 1))
    assert _ops(conn) == [("quota_window_snapshots", "scope")]
    conn.execute("UPDATE quota_window_snapshots SET used_percent = 2.0"
                 " WHERE source = 'claude'")
    assert len(_feed(conn)) == 1
    conn.execute("UPDATE quota_window_snapshots SET canonical_resets_at_utc ="
                 " 'canon' WHERE source = 'codex'")
    assert len(_feed(conn)) == 2
    _assert_counts_match(conn)
    conn.execute("DELETE FROM quota_window_snapshots")
    _assert_counts_match(conn)


def test_counts_honor_the_seeded_flag(conn):
    _arm(conn, seed=False)
    conn.execute(
        "INSERT INTO read_model_counts (count_key, provider, n, seeded)"
        " VALUES ('session_entries', 'claude', 40, 0)")
    _claude_row(conn)
    assert conn.execute("SELECT n FROM read_model_counts").fetchone()[0] == 40


# ── readiness ───────────────────────────────────────────────────────────────

def test_codex_clear_and_completion(conn):
    _arm(conn)
    _codex_row(conn)
    conn.execute("INSERT INTO cache_meta VALUES ('accounting_feed_suppress', 1)")
    before = _state(conn, "codex")
    conn.execute(f"INSERT OR REPLACE INTO cache_meta VALUES ('{CLEAR}', '1')")
    conn.execute("DELETE FROM codex_session_entries")
    conn.execute(f"DELETE FROM cache_meta WHERE key = '{CLEAR}'")
    conn.execute("DELETE FROM cache_meta WHERE key = 'accounting_feed_suppress'")
    after = _state(conn, "codex")
    assert after[0] == "rebuilding" and after[2] == "clear"
    assert after[1] != before[1] and after[3] != before[3]
    assert after[5] == before[5] + 1  # the clear, once
    assert _ops(conn, "codex")[-1] == ("cache_meta", "full")
    assert conn.execute(
        "SELECT seeded FROM read_model_counts WHERE provider = 'codex'"
    ).fetchall() == [(0,)] * 4
    # While rebuilding the refill feeds nothing.
    _codex_row(conn)
    assert _ops(conn, "codex")[-1] == ("cache_meta", "full")
    conn.execute(f"INSERT INTO cache_meta VALUES ('{COMPLETE}', 'x')")
    assert _state(conn, "codex")[0] == "ready"
    assert _state(conn, "codex")[1] == after[1]


def test_completion_while_ready_changes_nothing(conn):
    _arm(conn)
    before = _state(conn, "codex")
    conn.execute(f"INSERT INTO cache_meta VALUES ('{COMPLETE}', 'x')")
    assert _state(conn, "codex") == before


def test_readiness_is_inert_without_the_marker(conn):
    _arm(conn, marker=False)
    conn.execute(f"INSERT INTO cache_meta VALUES ('{CLEAR}', '1')")
    conn.execute(f"INSERT INTO cache_meta VALUES ('{VERDICT}', 'x')")
    conn.execute(f"DELETE FROM cache_meta WHERE key = '{VERDICT}'")
    assert _state(conn, "codex")[0] == _state(conn, "claude")[0] == "ready"


@pytest.mark.parametrize("key", [VERDICT, RESIDUAL])
def test_claude_fence_trips_only_without_the_writer_marker(conn, key):
    _arm(conn)
    conn.execute(f"INSERT INTO cache_meta VALUES ('{key}', 'x')")
    # A 054-or-later writer brackets its deletion with the marker.
    conn.execute("INSERT INTO cache_meta VALUES ('accounting_writer_054', 1)")
    conn.execute(f"DELETE FROM cache_meta WHERE key = '{key}'")
    conn.execute("DELETE FROM cache_meta WHERE key = 'accounting_writer_054'")
    assert _state(conn, "claude")[0] == "ready"
    # An older writer's deletion trips the conservative fence.
    conn.execute(f"INSERT INTO cache_meta VALUES ('{key}', 'x')")
    before = _state(conn, "claude")
    conn.execute(f"DELETE FROM cache_meta WHERE key = '{key}'")
    after = _state(conn, "claude")
    assert after[0] == "rebuilding" and after[2] == "fence"
    assert after[3] != before[3] and after[5] == before[5] + 1
    assert _ops(conn, "claude")[-1] == ("cache_meta", "full")
    # A new writer's verdict write does not end a fenced rebuild ...
    conn.execute("INSERT INTO cache_meta VALUES ('accounting_writer_054', 1)")
    conn.execute(f"INSERT INTO cache_meta VALUES ('{key}', 'x')")
    conn.execute("DELETE FROM cache_meta WHERE key = 'accounting_writer_054'")
    assert _state(conn, "claude")[0] == "rebuilding"
    # ... the older writer's next verdict write (an UPDATE here) does.
    conn.execute(f"UPDATE cache_meta SET value = 'y' WHERE key = '{key}'")
    assert _state(conn, "claude")[0] == "ready"


def test_older_writer_completion_needs_a_fence_set_rebuild(conn):
    _arm(conn, claude="rebuilding")
    conn.execute("UPDATE accounting_provider_state SET rebuild_origin ="
                 " 'writer' WHERE provider = 'claude'")
    conn.execute(f"INSERT INTO cache_meta VALUES ('{VERDICT}', 'x')")
    assert _state(conn, "claude")[0] == "rebuilding"


def test_older_writer_wipe_is_fed_row_by_row_then_fenced(conn):
    _arm(conn)
    _claude_row(conn)
    _claude_row(conn, path="/p/b.jsonl", msg="m2", req="r2")
    conn.execute(f"INSERT INTO cache_meta VALUES ('{VERDICT}', 'x')")
    conn.execute("DELETE FROM session_entries")
    conn.execute(f"DELETE FROM cache_meta WHERE key = '{VERDICT}'")
    assert _ops(conn, "claude")[-3:] == [
        ("session_entries", "delete"), ("session_entries", "delete"),
        ("cache_meta", "full")]
    assert _state(conn, "claude")[0] == "rebuilding"
    assert _state(conn, "claude")[5] == 3


# ── the two guarded exceptions ──────────────────────────────────────────────

def test_alias_recency_rows_only_for_multi_alias_threads(conn):
    _arm(conn)
    conn.execute(
        "INSERT INTO codex_conversation_threads (conversation_key,"
        " source_root_key, native_thread_id, root_thread_id, source_path,"
        " last_seen_utc) VALUES ('c1', 'rk', 'n1', 'r1', '/r/a', 't0'),"
        " ('c2', 'rk', 'n2', 'r1', '/r/b', 't0')")
    base = len(_feed(conn))
    conn.execute("UPDATE codex_conversation_threads SET last_seen_utc = 't1'"
                 " WHERE conversation_key = 'c1'")
    assert len(_feed(conn)) == base  # single alias: one probe, no row
    conn.execute(
        "INSERT INTO codex_conversation_threads (conversation_key,"
        " source_root_key, native_thread_id, root_thread_id, source_path,"
        " last_seen_utc) VALUES ('c3', 'rk', 'n1', 'r2', '/r/c', 't0')")
    base = len(_feed(conn))
    conn.execute("UPDATE codex_conversation_threads SET last_seen_utc = 't2'"
                 " WHERE conversation_key = 'c1'")
    assert _ops(conn)[base:] == [("codex_alias_winner", "scope")]
    _codex_file(conn, path="/r/a/one.jsonl")
    base = len(_feed(conn))
    conn.execute("UPDATE codex_session_files SET last_ingested_at = 't9'")
    assert len(_feed(conn)) == base
    _codex_file(conn, path="/r/a/two.jsonl")
    base = len(_feed(conn))
    conn.execute("UPDATE codex_session_files SET last_ingested_at = 't10'"
                 " WHERE path = '/r/a/two.jsonl'")
    assert _ops(conn)[base:] == [("codex_alias_winner", "scope")]


def _steps(conn, sql, args=()):
    """VM instructions one statement runs, its trigger programs included."""
    counter = [0]

    def tick():
        counter[0] += 1
        return 0

    conn.set_progress_handler(tick, 1)
    try:
        conn.execute(sql, args)
    finally:
        conn.set_progress_handler(None, 1)
    return counter[0]


@pytest.mark.parametrize("kind", ["thread", "file"])
def test_alias_probe_cost_is_independent_of_root_size(conn, kind):
    """Detects an alias-recency probe that seeks threads or files only by
    root, so every recency update visits the whole root (O(history) work on
    every Codex append, ruling 1)."""
    _arm(conn)

    def populate(start, count):
        for i in range(start, start + count):
            if kind == "thread":
                conn.execute(
                    "INSERT INTO codex_conversation_threads (conversation_key,"
                    " source_root_key, native_thread_id, root_thread_id,"
                    " source_path, last_seen_utc)"
                    " VALUES (?, 'rk', ?, ?, ?, 't0')",
                    (f"c{i}", f"n{i}", f"r{i}", f"/r/{i}"))
            else:
                _codex_file(conn, path=f"/r/a/{i}.jsonl", native=f"n{i}")

    def touch(stamp):
        if kind == "thread":
            return _steps(conn, "UPDATE codex_conversation_threads SET"
                          " last_seen_utc = ? WHERE conversation_key = 'c0'",
                          (stamp,))
        return _steps(conn, "UPDATE codex_session_files SET"
                      " last_ingested_at = ? WHERE path = '/r/a/0.jsonl'",
                      (stamp,))

    populate(0, 20)
    small = touch("t1")
    populate(20, 2000)
    large = touch("t2")
    assert large - small < 100, (small, large)


def test_alias_counts_track_identity_changes(conn):
    """Detects an alias count that drifts from the base rows (a missed
    winner recomputation, or a winner kept for a single-alias thread)."""
    _arm(conn)

    def expected():
        threads = conn.execute(
            "SELECT 'thread', source_root_key, native_thread_id, COUNT(*)"
            " FROM codex_conversation_threads"
            " GROUP BY source_root_key, native_thread_id").fetchall()
        files = conn.execute(
            "SELECT 'file', source_root_key, last_native_thread_id, COUNT(*)"
            " FROM codex_session_files WHERE source_root_key IS NOT NULL"
            " AND last_native_thread_id IS NOT NULL"
            " AND last_native_thread_id != ''"
            " GROUP BY source_root_key, last_native_thread_id").fetchall()
        return sorted(threads + files)

    def actual():
        return sorted(conn.execute(
            "SELECT kind, root_key, native_id, n FROM codex_alias_count"))

    conn.execute(
        "INSERT INTO codex_conversation_threads (conversation_key,"
        " source_root_key, native_thread_id, root_thread_id, source_path)"
        " VALUES ('c1', 'rk', 'n1', 'r1', '/a'), ('c2', 'rk', 'n1', 'r2', '/b'),"
        " ('c3', 'rk2', 'n1', 'r1', '/c')")
    _codex_file(conn, path="/r/a/one.jsonl")
    _codex_file(conn, path="/r/a/two.jsonl")
    _codex_file(conn, path="/r/a/three.jsonl", native="")
    _codex_file(conn, path="/r/a/four.jsonl", root=None)
    assert actual() == expected()
    conn.execute("UPDATE codex_conversation_threads SET native_thread_id = 'n2'"
                 " WHERE conversation_key = 'c2'")
    conn.execute("UPDATE codex_session_files SET last_native_thread_id = 'n9'"
                 " WHERE path = '/r/a/two.jsonl'")
    conn.execute("UPDATE codex_session_files SET source_root_key = 'rk'"
                 " WHERE path = '/r/a/four.jsonl'")
    assert actual() == expected()
    conn.execute("DELETE FROM codex_conversation_threads"
                 " WHERE conversation_key = 'c1'")
    conn.execute("INSERT OR REPLACE INTO codex_session_files (path,"
                 " size_bytes, mtime_ns, last_byte_offset, last_ingested_at,"
                 " source_root_key, last_native_thread_id)"
                 " VALUES ('/r/a/one.jsonl', 1, 1, 1, 't', 'rk', 'n9')")
    assert actual() == expected()
    assert all(n > 0 for *_k, n in actual())


def _alias_rows(conn):
    return sorted(conn.execute(
        "SELECT kind, root_key, native_id, n FROM codex_alias_count"))


def test_a_withdrawn_completion_counts_as_a_retraction(conn, db):
    """Detects a readiness revert (a full transition: a new epoch and one
    ``full`` row) that leaves ``retraction_seq`` unchanged, so no published
    ``data_version`` moves for the withdrawal (P3-5)."""
    _arm(conn)
    before = _state(conn, "codex")
    assert db.accounting_revert_readiness(conn, "codex", "tok0")
    after = _state(conn, "codex")
    assert after[0] == "rebuilding" and after[3] != before[3]
    assert after[5] == before[5] + 1


def test_cursor_facts_follow_offsets_of_retired_basenames(conn):
    _arm(conn)
    _codex_file(conn, path="/cur/rollout-1.jsonl", offset=5, root="rk-cur")
    _codex_file(conn, path="/cur/rollout-2.jsonl", offset=5, root="rk-cur",
                native="n2")
    conn.execute(
        "INSERT INTO codex_retired_copies (generation, basename, path,"
        " root_key, last_byte_offset) VALUES"
        " (7, 'rollout-1.jsonl', '/old/rollout-1.jsonl', 'rk-old', 9)")
    base = len(_feed(conn))
    conn.execute("UPDATE codex_session_files SET last_byte_offset = 12"
                 " WHERE path = '/cur/rollout-2.jsonl'")
    assert len(_feed(conn)) == base  # no retired copy: one probe only
    conn.execute("UPDATE codex_session_files SET last_byte_offset = 12"
                 " WHERE path = '/cur/rollout-1.jsonl'")
    assert conn.execute("SELECT generation, basename, path, last_byte_offset"
                        " FROM codex_cursor_facts").fetchall() == [
        (7, "rollout-1.jsonl", "/cur/rollout-1.jsonl", 12)]
    assert conn.execute(
        "SELECT o0, o2, n2 FROM accounting_change_feed"
        " WHERE source_table = 'codex_cursor_facts'").fetchall() == [
        ("rollout-1.jsonl", 5, 12)]


# ── trigger bodies read base tables through indexes only (§8.1) ─────────────

_BASE_TABLES = frozenset({
    "session_entries", "codex_session_entries", "session_files",
    "codex_session_files", "codex_conversation_threads", "codex_source_roots",
    "codex_file_incarnations", "codex_file_accounts",
    "codex_window_attributions", "quota_window_snapshots", "cache_meta",
    "antigravity_attempts",
    "schema_migrations", "accounting_change_feed", "accounting_feed_state",
    "accounting_provider_state", "read_model_counts", "codex_retired_copies",
    "codex_cursor_facts",
})
_IMAGE = re.compile(r"\b(NEW|OLD)\.(\w+)")


def _body_statements(sql: str) -> "list[str]":
    body = sql[sql.index("BEGIN") + len("BEGIN"):sql.rindex("END")]
    return [part.strip() for part in body.split(";") if part.strip()]


def _when_clause(sql: str) -> "str | None":
    match = re.search(r"\bWHEN\b(.*?)\bBEGIN\b", sql, re.S)
    return None if match is None else match.group(1).strip()


def _plan_violations(conn, sql: str) -> "list[str]":
    """Full scans of a base table in one trigger's WHEN and body statements.

    Each NEW/OLD reference is bound to a representative value (the trace
    callback cannot see inside a trigger program, so this is static).
    """
    statements = _body_statements(sql)
    when = _when_clause(sql)
    if when is not None:
        statements.append(f"SELECT 1 WHERE {when}")
    found = []
    for statement in statements:
        text = _IMAGE.sub("?", statement)
        binds = ["x"] * text.count("?")
        for row in conn.execute(f"EXPLAIN QUERY PLAN {text}", binds):
            detail = str(row[-1])
            match = re.match(r"SCAN (\w+)", detail)
            if match and match.group(1) in _BASE_TABLES:
                found.append(f"{detail} :: {statement[:120]}")
    return found


def test_every_trigger_statement_reads_through_indexes(conn, db):
    # #1144 S1: the three-provider shape, so the Antigravity triggers are
    # planned too (a legacy store carries none of them).
    db._apply_accounting_read_models(
        conn, recreate=True, providers=db.ACCOUNTING_ALL_PROVIDERS)
    triggers = conn.execute(
        "SELECT name, sql FROM sqlite_master WHERE type = 'trigger'"
        " AND name LIKE 'trg_rm_%'").fetchall()
    assert {name for name, _sql in triggers} == set(
        db.ACCOUNTING_READ_MODEL_TRIGGERS)
    violations = [v for _name, sql in triggers
                  for v in _plan_violations(conn, sql)]
    assert violations == []


def test_plan_check_catches_a_planted_count(conn):
    """Negative control: a trigger-internal COUNT(*) over a base table."""
    conn.execute(
        "CREATE TRIGGER trg_rm_planted AFTER INSERT ON session_entries"
        " BEGIN UPDATE read_model_counts SET n = (SELECT COUNT(*) FROM"
        " session_entries) WHERE count_key = 'session_entries'; END")
    sql = conn.execute("SELECT sql FROM sqlite_master"
                       " WHERE name = 'trg_rm_planted'").fetchone()[0]
    assert _plan_violations(conn, sql)


def test_the_schema_apply_adds_the_failure_columns_to_an_earlier_054_store(
        conn, db):
    """Detects a store that applied an earlier 054 shape (before the Part 1
    fix round added the consumer failure columns) keeping that shape: its
    owner then fails with "no such column" on every tick and the read models
    never run there (#862 F1 verification incidental 1)."""
    conn.execute("DROP TABLE accounting_feed_consumers")
    earlier = [str(row[0]) for row in conn.execute(
        "SELECT name FROM pragma_table_info('accounting_feed_consumers')")]
    assert earlier == []
    ddl = next(s for s in db._ACCOUNTING_READ_MODEL_TABLE_DDL
               if "TABLE IF NOT EXISTS accounting_feed_consumers (" in s)
    head, _, _ = ddl.partition(" failed_token TEXT,")
    conn.execute(head.rstrip().rstrip(",") + ")")
    assert "failed_token" not in {str(row[1]) for row in conn.execute(
        "PRAGMA table_info(accounting_feed_consumers)")}
    db._apply_accounting_read_models(conn, providers=db.accounting_shape(conn))
    columns = {str(row[1]) for row in conn.execute(
        "PRAGMA table_info(accounting_feed_consumers)")}
    assert {"failed_token", "failed_seq", "failed_reason"} <= columns


def test_codex_tier_only_correction_updates_feed_and_path(conn):
    """A warm reader must retract Fast if a request is corrected to Standard."""
    _arm(conn)
    _codex_row(conn)
    conn.execute("UPDATE codex_session_entries SET service_tier='fast'")
    conn.execute("UPDATE codex_session_entries SET service_tier='standard'")
    assert conn.execute(
        "SELECT o13, n13 FROM accounting_change_feed WHERE provider='codex' "
        "AND op='update' ORDER BY seq").fetchall() == [(None, "fast"), ("fast", "standard")]
    assert conn.execute(
        "SELECT change_kind FROM codex_accounting_change_log ORDER BY seq"
    ).fetchall() == [("path",), ("path",), ("path",)]
