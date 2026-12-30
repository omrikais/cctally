"""The clear that starts a rebuild is short, small and exact (#1254).

`_clear_codex_derived_rows` deletes every derived Codex row in one transaction,
and `sync_cache` every Claude accounting row, in a rebuild and in an ordinary
sync after a transcript has shrunk. With the tables' DELETE triggers in place
SQLite deletes row by row, which held the `cache.db` writer lock for most of a
minute and wrote up to a gigabyte of WAL on a full-size store. These tests own
both clears: their size, what they leave behind, what is read before they take
the lock, and the interruption of the Claude one. The interruption of the Codex
one is in `test_codex_replay_marker.py`.
"""
from __future__ import annotations

import collections
import json
import os
import re
import shutil
import sqlite3

import pytest

from conftest import load_script, redirect_paths

ROOT = "a" * 32
CLEARED = ("codex_session_entries", "quota_window_snapshots",
           "codex_conversation_threads", "codex_session_files",
           "codex_source_roots", "session_entries", "session_files")
PREREAD = {
    "codex": ("codex_session_entries", "quota_window_snapshots",
              "codex_quota_placements", "codex_quota_occurrences"),
    "claude": ("session_entries",),
}
#: The two routes that wipe every Claude accounting row.
CLAUDE_ROUTES = ("rebuild", "shrunk transcript")
GROUP = ("source_root_key", "logical_limit_key", "observed_slot",
         "window_minutes", "resets_at_utc", "canonical_resets_at_utc")

#: Random identities and wall-clock stamps, the only cells in which two clears
#: of one store may differ.
VOLATILE_COLUMNS = {
    "accounting_provider_state": {"rebuild_token", "changed_at"},
    "accounting_feed_state": {"feed_epoch"},
    "accounting_change_feed": {"captured_at"},
}


@pytest.fixture
def ns(tmp_path, monkeypatch):
    namespace = load_script()
    redirect_paths(namespace, monkeypatch, tmp_path / "data")
    return namespace


@pytest.fixture
def cache(ns):
    import _cctally_cache
    return _cctally_cache


@pytest.fixture
def conn(ns, cache):
    """A migrated store from the production opener, with the accounting feed
    armed and the reset-anchor evidence ready, as on a real installation."""
    import _cctally_db as db
    import _cctally_read_model_owner as owner
    connection = ns["open_cache_db"]()
    try:
        connection.executemany(
            "INSERT INTO cache_meta (key, value) VALUES (?, 'x')",
            [(db.ACCOUNTING_CODEX_COMPLETION_KEY,),
             (db.ACCOUNTING_CLAUDE_VERDICT_KEYS[0],)])
        connection.commit()
        assert owner.arm_owner_phase(connection).armed
        assert connection.execute(
            "SELECT value FROM cache_meta WHERE key = ?",
            (db.CODEX_RESET_ANCHOR_EVIDENCE_STATE_KEY,)).fetchone() == (
                db.CODEX_RESET_ANCHOR_EVIDENCE_READY,)
        yield connection
    finally:
        connection.close()


def _quota(conn, offset, *, source="codex", limit="weekly", slot="secondary",
           reset="2026-07-27T10:00:00Z", canonical="2026-07-27T10:00:00Z"):
    conn.execute(
        "INSERT INTO quota_window_snapshots (source, source_root_key,"
        " source_path, line_offset, captured_at_utc, observed_slot,"
        " logical_limit_key, window_minutes, used_percent, resets_at_utc,"
        " canonical_resets_at_utc) VALUES (?,?,?,?,?,?,?,10080,13.0,?,?)",
        (source, ROOT, "/r/a.jsonl", offset, "2026-07-20T10:00:00Z", slot,
         limit, reset, canonical))


def _seed(conn):
    """Three quota groups (one of two rows, one with NULL coordinates), and
    two entries, files, threads and roots."""
    _quota(conn, 1)
    _quota(conn, 2)
    _quota(conn, 3, limit="monthly", canonical=None)
    _quota(conn, 4, slot=None, canonical=None)
    for n in (1, 2):
        conn.execute(
            "INSERT INTO codex_source_roots VALUES (?, ?, 't0', 't0')",
            (f"root-{n}", f"/codex/{n}"))
        conn.execute(
            "INSERT INTO codex_session_files (path, size_bytes, mtime_ns,"
            " last_byte_offset, last_ingested_at, source_root_key,"
            " last_native_thread_id) VALUES (?, 1, 1, 1, 't0', ?, ?)",
            (f"/r/{n}.jsonl", ROOT, f"native-{n}"))
        conn.execute(
            "INSERT INTO codex_conversation_threads (conversation_key,"
            " source_root_key, native_thread_id, root_thread_id, source_path)"
            " VALUES (?, ?, ?, 'root-thread', ?)",
            (f"conversation-{n}", ROOT, f"native-{n}", f"/r/{n}.jsonl"))
        conn.execute(
            "INSERT INTO codex_session_entries (source_path, source_root_key,"
            " line_offset, timestamp_utc, session_id, model, input_tokens,"
            " total_tokens, conversation_key)"
            " VALUES (?, ?, 1, '2026-07-20T10:00:00Z', 's', 'gpt-5', 10, 10, ?)",
            (f"/r/{n}.jsonl", ROOT, f"conversation-{n}"))
    conn.commit()


def _turn(name):
    return json.dumps({
        "type": "assistant", "sessionId": "session", "cwd": "/home/u/p",
        "timestamp": "2026-07-20T10:00:00.000Z", "requestId": f"req-{name}",
        "message": {"id": name, "model": "claude-opus-4-7", "usage": {
            "input_tokens": 10, "output_tokens": 5,
            "cache_creation_input_tokens": 0,
            "cache_read_input_tokens": 0}}}) + "\n"


@pytest.fixture
def claude(ns, conn):
    """The store after it ingested two transcripts of two turns each, every
    turn linked to an attribution decision. Returns a function that prepares
    a wipe route and gives the arguments of the sync that takes it."""
    import _cctally_core as core
    core.CLAUDE_JSON_PATH.write_text(json.dumps({"oauthAccount": {
        "accountUuid": "11111111-1111-4111-8111-111111111111",
        "emailAddress": "a@x.com", "organizationUuid": "o", "plan": "max"}}))
    project = core.CLAUDE_PROJECTS_DIR / "p"
    project.mkdir(parents=True)
    for name in ("a", "b"):
        (project / f"{name}.jsonl").write_text(
            _turn(f"{name}1") + _turn(f"{name}2"))
    assert ns["sync_cache"](conn).files_processed == 2
    assert _turns(conn) == ["a1", "a2", "b1", "b2"]
    assert _revisions(conn)[1]

    def prepare(route):
        if route == "shrunk transcript":
            (project / "b.jsonl").write_text(_turn("b1"))
        return {"rebuild": route == "rebuild"}
    return prepare


def _turns(conn):
    return [row[0] for row in conn.execute(
        "SELECT msg_id FROM session_entries ORDER BY msg_id")]


def _revisions(conn):
    """The generation and the per-hour revisions, as `doctor` reads them to
    decide whether its cost-attribution numbers are still current."""
    import _cctally_doctor
    return _cctally_doctor._claude_attribution_revision_state(conn, "2000")


def _generation(conn):
    import _cctally_cache as cache
    return conn.execute("SELECT value FROM cache_meta WHERE key = ?", (
        cache.CLAUDE_ACCOUNTING_GENERATION_KEY,)).fetchone()[0]


def _event(sql):
    return re.search(
        r"\b(?:BEFORE|AFTER)\s+(INSERT|UPDATE|DELETE)\b", sql).group(1)


def _triggers(conn):
    """Every trigger, in creation order within its table and event: the only
    order that decides which of them SQLite fires first."""
    order = collections.defaultdict(list)
    for table, name, sql in conn.execute(
            "SELECT tbl_name, name, sql FROM sqlite_master"
            " WHERE type = 'trigger' ORDER BY rowid"):
        order[table, _event(sql)].append((name, sql))
    return dict(order)


def _delete_triggers(conn, table):
    return {name for name, _sql in _triggers(conn).get((table, "DELETE"), ())}


def _dump(conn):
    """Every table's rows, without the volatile cells and the records whose
    form the clears change on purpose: the quota ledger and the attribution
    revisions, which their own assertions cover."""
    import _cctally_cache as cache
    import _cctally_db as db
    out = {}
    for (table,) in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
            " AND sql NOT LIKE 'CREATE VIRTUAL%'").fetchall():
        if table in ("quota_window_change_log",
                     db.CLAUDE_ATTRIBUTION_REVISION_TABLE):
            continue
        cursor = conn.execute(f'SELECT * FROM "{table}"')
        names = [column[0] for column in cursor.description]
        skip = VOLATILE_COLUMNS.get(table, set())
        rows = [{name: value for name, value in zip(names, row)
                 if name not in skip} for row in cursor]
        if table == "sqlite_sequence":
            rows = [row for row in rows
                    if row["name"] != "quota_window_change_log"]
        if table == "cache_meta":
            rows = [row for row in rows if row["key"] not in (
                cache.CLAUDE_ACCOUNTING_GENERATION_KEY,
                db.CLAUDE_ATTRIBUTION_REVISION_GENERATION_KEY)]
            for row in rows:
                if row["key"] == cache.CODEX_QUOTA_OBLIGATION_KEY:
                    row["value"] = json.loads(row["value"])["reason"]
        out[table] = sorted(map(repr, rows))
    return out


def _ledger(conn, after=0):
    return conn.execute(
        "SELECT seq, op, " + ", ".join(f"old_{c}" for c in GROUP)
        + ", " + ", ".join(f"new_{c}" for c in GROUP)
        + " FROM quota_window_change_log WHERE seq > ? ORDER BY seq",
        (after,)).fetchall()


def _watermark(conn):
    return conn.execute(
        "SELECT MAX(seq) FROM quota_window_change_log").fetchone()[0]


def _codex_groups(conn):
    return set(conn.execute(
        f"SELECT DISTINCT {', '.join(GROUP)} FROM quota_window_snapshots"
        " WHERE source = 'codex'"))


def test_every_delete_trigger_of_a_cleared_table_is_registered(cache, conn):
    """Detects a rebuild that locks other commands out again: one DELETE
    trigger the clear does not know makes it delete row by row. Whoever adds
    one decides here what replaces its effect."""
    assert {table: set(names) for table, names
            in cache._CLEAR_TRIGGERS.items()} == {
                table: _delete_triggers(conn, table) for table in CLEARED}


def test_the_clear_leaves_what_the_row_by_row_clear_leaves(
        cache, conn, monkeypatch):
    """Detects wrong quota or accounting numbers after a rebuild: a trigger
    whose effect the fast clear neither replaces nor switched off, a trigger
    it lost or reordered, or a quota group the projector never hears about."""
    _seed(conn)
    groups, before, triggers = _codex_groups(conn), _ledger(conn), _triggers(conn)
    mark = _watermark(conn)
    assert before and len(groups) == 3

    results = {}
    for arm in ("fast", "row by row"):
        with monkeypatch.context() as patch:
            if arm == "row by row":
                patch.setattr(cache, "_CLEAR_TRIGGERS", {})
            assert cache._clear_codex_derived_rows(conn)
        added = _ledger(conn, mark)
        assert _ledger(conn)[:len(before)] == before, arm
        assert {row[1] for row in added} == {"delete"}, arm
        assert {row[2:8] for row in added} == groups, arm
        assert all(set(row[8:]) == {None} for row in added), arm
        assert _triggers(conn) == triggers, arm
        results[arm] = (_dump(conn), len(added))
        conn.rollback()
        assert _codex_groups(conn) == groups and _triggers(conn) == triggers
    assert results["fast"][0] == results["row by row"][0]
    # Non-vacuity: the two arms really took different paths.
    assert (results["fast"][1], results["row by row"][1]) == (3, 4)


class _Stop(Exception):
    pass


@pytest.mark.parametrize("route", CLAUDE_ROUTES)
def test_the_claude_wipe_leaves_what_the_row_by_row_wipe_leaves(
        ns, cache, conn, claude, monkeypatch, route):
    """Detects wrong numbers after a Claude rebuild, or after a transcript has
    shrunk: a dashboard the change feed never told, a trigger the wipe lost,
    or a `doctor` that keeps its cost-attribution line because the revisions
    did not move."""
    import _cctally_db as db
    arguments = claude(route)
    # An interrupted walk takes its completion marker with it, so that neither
    # arm may start with one.
    db.accounting_writer_begin(conn)
    conn.execute("DELETE FROM cache_meta WHERE key = ?",
                 (db.ACCOUNTING_CLAUDE_VERDICT_KEYS[0],))
    db.accounting_writer_end(conn)
    conn.commit()
    triggers, before = _triggers(conn), _revisions(conn)
    accounting = _generation(conn)
    seen = {}

    def stop(connection):
        # Both routes come here right after the wipe, inside its transaction.
        seen["state"] = (_dump(connection), _revisions(connection),
                         _triggers(connection), _generation(connection))
        raise _Stop

    states = {}
    for arm in ("fast", "row by row"):
        with monkeypatch.context() as patch:
            if arm == "row by row":
                patch.setattr(cache, "_CLEAR_TRIGGERS", {})
            patch.setattr(cache, "clear_conversation_messages", stop)
            with pytest.raises(_Stop):
                ns["sync_cache"](conn, **arguments)
        conn.rollback()
        dump, revisions, left, generation = seen.pop("state")
        assert dump["session_entries"] == [] and left == triggers, arm
        assert generation != accounting, arm
        states[arm] = (dump, revisions)
        assert _turns(conn) == ["a1", "a2", "b1", "b2"], arm
        assert _triggers(conn) == triggers, arm
        if arm == "fast":
            # The replay before the wipe may itself have moved the revisions.
            assert revisions == (before[0] + 1, {})
    generation, hours = states["row by row"][1]
    assert generation == before[0] and set(hours) == set(before[1])
    assert all(hours[hour] > before[1][hour] for hour in hours)
    assert states["fast"][0] == states["row by row"][0]


@pytest.mark.parametrize("reason", ["a later version's trigger", "a live feed"])
def test_the_claude_wipe_runs_a_trigger_it_cannot_replace(
        cache, conn, claude, reason):
    """Detects a trigger added by a later version being skipped silently, or
    a wipe that forgot to announce itself and leaves the dashboard showing
    the deleted cost: without the suppression row the feed needs every row."""
    import _cctally_db as db
    if reason == "a later version's trigger":
        conn.execute("CREATE TABLE seen (turn TEXT)")
        conn.execute(
            "CREATE TRIGGER later_version AFTER DELETE ON session_entries"
            " BEGIN INSERT INTO seen VALUES (OLD.msg_id); END")
        conn.commit()
        told = "SELECT turn FROM seen"
    else:
        head = conn.execute(
            "SELECT COALESCE(MAX(seq), 0) FROM accounting_change_feed").fetchone()[0]
        told = ("SELECT msg_id FROM (SELECT DISTINCT row_id FROM"
                " accounting_change_feed WHERE provider = 'claude'"
                f" AND op = 'delete' AND seq > {head}) JOIN kept"
                " ON kept.id = row_id")
    conn.execute("CREATE TEMP TABLE kept AS SELECT id, msg_id"
                 " FROM session_entries")
    triggers, before = _triggers(conn), _revisions(conn)
    db.accounting_writer_begin(conn, suppress=reason != "a live feed")
    assert cache._delete_claude_session_entries(conn) == 4
    db.accounting_writer_end(conn)
    conn.commit()
    assert sorted(row[0] for row in conn.execute(told)) == [
        "a1", "a2", "b1", "b2"]
    generation, hours = _revisions(conn)
    assert generation == before[0]
    assert {hour: hours[hour] - before[1][hour] for hour in hours} == {
        hour: 4 for hour in before[1]}
    assert _triggers(conn) == triggers


def test_a_claude_wipe_of_nothing_changes_no_version(cache, conn, claude):
    """Detects an empty wipe that makes the Viewer derive every session again,
    or a full one that reports no deleted rows and leaves its cost column
    stale."""
    import _cctally_db as db
    results = []
    for _ in range(2):
        before = _generation(conn), _revisions(conn)
        db.accounting_writer_begin(conn, suppress=True)
        deleted = cache._delete_claude_session_entries(conn)
        db.accounting_writer_end(conn)
        conn.commit()
        after = _generation(conn), _revisions(conn)
        results.append((deleted, [a != b for a, b in zip(before, after)]))
    assert results == [(4, [True, True]), (0, [False, False])]


def test_no_trigger_is_lifted_outside_a_transaction(cache, conn):
    """Detects a crash that leaves the store without its triggers for good,
    so that later changes never reach the dashboard or the quota numbers:
    outside a transaction each DROP is committed on its own."""
    triggers = _triggers(conn)
    path = conn.execute("PRAGMA database_list").fetchone()[2]
    for table in CLEARED:
        assert not conn.in_transaction
        with cache._clear_triggers_lifted(conn, table) as lifted:
            other = sqlite3.connect(path)
            try:
                assert _triggers(other) == triggers, table
            finally:
                other.close()
            assert lifted == frozenset(), table


@pytest.mark.parametrize("route", CLAUDE_ROUTES)
def test_a_claude_wipe_killed_inside_leaves_the_old_store(
        ns, cache, conn, claude, route):
    """Detects lost cost history or lost triggers after a crash or a power cut
    in the middle of the wipe."""
    from test_codex_replay_marker import _run_child
    arguments = claude(route)

    def state(connection):
        return (_triggers(connection), *(connection.execute(
            f"SELECT * FROM {table} ORDER BY 1").fetchall()
            for table in ("session_entries", "session_files")))

    before = state(conn)
    # A fork must not share an open database connection.
    conn.close()

    def body():
        cache.clear_conversation_messages = lambda *_a: os._exit(9)
        ns["sync_cache"](ns["open_cache_db"](), **arguments)

    _run_child(body)
    after = ns["open_cache_db"]()
    try:
        assert state(after) == before
        ns["sync_cache"](after, **arguments)
        assert _turns(after) == (
            ["a1", "a2", "b1", "b2"] if route == "rebuild"
            else ["a1", "a2", "b1"])
    finally:
        after.close()


def test_a_claude_quota_row_survives_the_clear(cache, conn):
    """Detects a Codex rebuild that deletes another provider's quota history,
    or tells the Codex projector that a Claude window changed."""
    _seed(conn)
    _quota(conn, 5, source="claude", limit="claude-weekly")
    conn.commit()
    groups, mark = _codex_groups(conn), _watermark(conn)
    cache._clear_codex_derived_rows(conn)
    conn.commit()
    assert conn.execute(
        "SELECT source, logical_limit_key FROM quota_window_snapshots"
    ).fetchall() == [("claude", "claude-weekly")]
    added = _ledger(conn, mark)
    assert len(added) == 3 and {row[2:8] for row in added} == groups


def test_an_unknown_delete_trigger_keeps_every_trigger_running(cache, conn):
    """Detects a trigger added by a later version being skipped silently by a
    rebuild. It may read what the known triggers write, so none is lifted."""
    _seed(conn)
    conn.execute("CREATE TABLE seen (offset INTEGER, ledger INTEGER)")
    conn.execute(
        "CREATE TRIGGER later_version AFTER DELETE ON quota_window_snapshots"
        " BEGIN INSERT INTO seen SELECT OLD.line_offset,"
        " (SELECT MAX(seq) FROM quota_window_change_log); END")
    conn.commit()
    triggers, mark = _triggers(conn), _watermark(conn)
    cache._clear_codex_derived_rows(conn)
    conn.commit()
    assert sorted(row[0] for row in conn.execute(
        "SELECT offset FROM seen")) == [1, 2, 3, 4]
    assert [row[1] for row in _ledger(conn, mark)] == ["delete"] * 4
    assert _triggers(conn) == triggers


# ── size ───────────────────────────────────────────────────────────────────

ROWS = 3000
PAD = 400
#: Well above the WAL of either clear (0.3 to 0.55 MB, one page per emptied
#: b-tree and the schema) and a quarter of the smallest row-by-row one (6 MB).
WAL_LIMIT = 1_500_000


def _claude_bulk(conn, files):
    """The Claude twin of `_bulk`. The rows are linked to a decision, so that
    the wipe has nothing to export first, and the change feed keeps no copy of
    them, because a rebuild prunes those row by row."""
    import _cctally_db as db
    db.accounting_writer_begin(conn, suppress=True)
    conn.execute(
        "INSERT INTO session_entries (source_path, line_offset, timestamp_utc,"
        " model, msg_id, req_id, input_tokens, output_tokens,"
        " cache_create_tokens, cache_read_tokens, attribution_decision_key)"
        f" WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n"
        f" WHERE i < {ROWS}) SELECT printf('%.*c', {PAD}, 'p') || (i % 10), i,"
        " '2026-07-20T10:00:00Z', 'claude-opus-4-7',"
        f" printf('%.*c', {PAD}, 'p') || i, 'r', 1, 1, 0, 0, 'd' FROM n")
    conn.execute(
        "INSERT INTO session_files (path, size_bytes, mtime_ns,"
        " last_byte_offset, last_ingested_at)"
        f" WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n"
        f" WHERE i < {files}) SELECT printf('%.*c', {PAD}, 'p') || i, 0, 0, 0,"
        " 't0' FROM n")
    db.accounting_writer_end(conn)
    conn.commit()


def _bulk(conn):
    """Rows padded in indexed columns, so that a few of them fill many pages.
    Paths stay few and the entries' short, because tables with one row per
    path or per change keep them."""
    numbers = (f"WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1"
               f" FROM n WHERE i < {ROWS})")
    pad = f"printf('%.*c', {PAD}, 'p')"
    conn.execute(
        "INSERT INTO quota_window_snapshots (source, source_root_key,"
        " source_path, line_offset, captured_at_utc, observed_slot,"
        " logical_limit_key, window_minutes, used_percent, resets_at_utc)"
        f" {numbers} SELECT 'codex', '{ROOT}', {pad} || (i % 10), i,"
        " '2026-07-20T10:00:00Z', 'secondary', 'limit-' || (i % 10), 10080,"
        " 13.0, '2026-07-27T10:00:00Z' FROM n")
    conn.execute(
        "INSERT INTO codex_session_entries (source_path, source_root_key,"
        " line_offset, timestamp_utc, session_id, model)"
        f" {numbers} SELECT '/r/a.jsonl', '{ROOT}', i, '2026-07-20T10:00:00Z',"
        f" {pad} || i, 'gpt-5' FROM n")
    conn.commit()


def _open_copy(source, target, secure_delete):
    shutil.copyfile(source, target)
    conn = sqlite3.connect(target)
    assert conn.execute("PRAGMA journal_mode = WAL").fetchone() == ("wal",)
    conn.execute("PRAGMA wal_autocheckpoint = 0").fetchall()
    conn.execute(f"PRAGMA secure_delete = {secure_delete}").fetchall()
    return conn


def _secure_delete(conn):
    return conn.execute("PRAGMA main.secure_delete").fetchone()[0]


def _clear_wal_bytes(cache, conn, target, provider):
    assert conn.execute(
        "PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0
    assert os.path.getsize(f"{target}-wal") == 0
    if provider == "codex":
        cache._clear_codex_derived_rows(conn)
        conn.commit()
    else:
        # The whole rebuild: with no transcript on disk, only the wipe is big.
        cache.sync_cache(conn, rebuild=True)
        assert conn.execute(
            "SELECT COUNT(*) FROM session_entries").fetchone() == (0,)
    return os.path.getsize(f"{target}-wal")


@pytest.fixture
def bulk_store(conn, tmp_path, provider, secure_delete):
    if provider == "codex":
        _bulk(conn)
    else:
        # The small file table keeps the build's zeroing, so it is filled
        # only where that is off.
        _claude_bulk(conn, 1 if secure_delete else ROWS)
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
    path = tmp_path / "bulk.db"
    shutil.copyfile(conn.execute(
        "PRAGMA database_list").fetchone()[2], path)
    return path


@pytest.mark.parametrize("secure_delete", [0, 1])
@pytest.mark.parametrize("provider", ["codex", "claude"])
def test_the_clear_writes_a_small_wal(
        cache, bulk_store, tmp_path, monkeypatch, provider, secure_delete):
    """Detects a rebuild that logs every page of the tables it empties: it
    fills the disk and holds the writer lock until other commands fail with
    "database is locked". Debian and Ubuntu build SQLite with
    `secure_delete` on, which must not bring that back or stay changed."""
    fast = _open_copy(bulk_store, tmp_path / "fast.db", secure_delete)
    try:
        size = _clear_wal_bytes(cache, fast, tmp_path / "fast.db", provider)
        assert size < WAL_LIMIT
        assert _secure_delete(fast) == secure_delete
    finally:
        fast.close()
    slow = _open_copy(bulk_store, tmp_path / "slow.db", secure_delete)
    try:
        monkeypatch.setattr(cache, "_CLEAR_TRIGGERS", {})
        control = _clear_wal_bytes(
            cache, slow, tmp_path / "slow.db", provider)
        assert control > WAL_LIMIT * 3, (size, control)
    finally:
        slow.close()


def test_a_failed_clear_restores_secure_delete_and_the_triggers(
        cache, conn, monkeypatch):
    """Detects a rebuild that fails half way and leaves the connection no
    longer zeroing freed pages, or a store without its triggers."""
    import _lib_codex_quota_store as store
    _seed(conn)
    triggers, dump = _triggers(conn), _dump(conn)
    conn.execute("PRAGMA secure_delete = 1").fetchall()
    inside = []

    def fail(connection):
        inside.append(_secure_delete(connection))
        raise RuntimeError("injected")

    monkeypatch.setattr(store, "clear_store", fail)
    with pytest.raises(RuntimeError, match="injected"):
        cache._clear_codex_derived_rows(conn)
    assert inside == [2], "the clear must not zero the pages it frees"
    assert _secure_delete(conn) == 1
    conn.rollback()
    assert _triggers(conn) == triggers and _dump(conn) == dump


# ── the read before the lock ───────────────────────────────────────────────

@pytest.mark.parametrize("route", ["codex", *CLAUDE_ROUTES])
def test_a_clear_reads_the_pages_before_it_takes_the_lock(
        ns, cache, conn, request, tmp_path, monkeypatch, route):
    """Detects the clear reading gigabytes from a cold disk while it holds the
    writer lock, which makes other commands fail with "database is locked":
    a statement that fails, that runs inside the transaction, or an index that
    none of them reads."""
    if route == "codex":
        from test_codex_replay_marker import _setup_root
        provider_root, _rollout = _setup_root(tmp_path)
        monkeypatch.setenv("CODEX_HOME", str(provider_root))
        sync, arguments = ns["sync_codex_cache"], {"rebuild": True}
        assert sync(conn).files_processed == 1
        tables, erased = PREREAD["codex"], "codex_session_entries"
    else:
        arguments = request.getfixturevalue("claude")(route)
        sync = ns["sync_cache"]
        tables, erased = PREREAD["claude"], "session_entries"
    statements = cache._clear_preread_statements(conn, tables)
    seen = []
    conn.set_trace_callback(
        lambda sql: seen.append((sql, conn.in_transaction)))
    assert sync(conn, **arguments).files_processed
    conn.set_trace_callback(None)

    erase = next(index for index, (sql, _tx) in enumerate(seen)
                 if sql == f"DELETE FROM {erased}")
    for statement in statements:
        assert [(index < erase, in_tx) for index, (sql, in_tx)
                in enumerate(seen) if sql == statement] == [
                    (True, False)], statement

    scanned, indexes = set(), set()
    for statement in statements:
        (detail,) = [row[3] for row in conn.execute(
            "EXPLAIN QUERY PLAN " + statement)]
        used = re.search(r"USING (?:COVERING )?INDEX (\S+)", detail)
        if used is None:
            scanned.add(re.fullmatch(
                r"SCAN (?:TABLE )?(\S+)", detail).group(1))
        else:
            indexes.add(used.group(1))
    assert scanned == set(tables)
    assert indexes == {row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name"
        f" IN ({', '.join('?' * len(tables))})", tables)}
