"""Per-migration goldens for #862 I8k's cost-attribution revisions (cache 055).

``pre.sqlite`` is a 054-head store without the revision table, its six
triggers or the generation key, holding Claude cost decisions on two days and
the rows that link them; ``post.sqlite`` is the handler's result.
Detects: an upgrade that scans or rewrites history while opening (its cost
would grow with the store), a re-upgrade that trusts revisions kept while a
trigger was missing (doctor would reuse a stale attribution population), a
writer path that changes a decision or a link without advancing that
UTC hour's revision, a trigger whose per-row work grows with the store (every Claude
ingest pays it), and a REPLACE writer whose implicit deletion no trigger sees.
"""
from __future__ import annotations

import re
import shutil
import sqlite3
from pathlib import Path

import pytest

from conftest import load_script


IDEMPOTENCY_COVERED = True
MIGRATION = "055_claude_attribution_revisions"
REPO = Path(__file__).resolve().parent.parent
FIXTURE_DIR = (
    REPO / "tests" / "fixtures" / "migrations" / "per-migration" / MIGRATION)
PRE_DB = FIXTURE_DIR / "pre.sqlite"
POST_DB = FIXTURE_DIR / "post.sqlite"


@pytest.fixture
def db():
    load_script()
    import _cctally_db
    return _cctally_db


def _handler(db):
    return next(item.handler for item in db._CACHE_MIGRATIONS
                if item.name == MIGRATION)


def _copy(path: Path, tmp_path: Path) -> Path:
    target = tmp_path / path.name
    shutil.copyfile(path, target)
    return target


def _names(db):
    return [name for _kind, name in db.CLAUDE_ATTRIBUTION_REVISION_OBJECTS]


def _objects(db, conn):
    names = _names(db)
    return {name: sql for name, sql in conn.execute(
        "SELECT name, sql FROM sqlite_master "
        f"WHERE name IN ({','.join('?' * len(names))})", names)}


def _fresh(db, tmp_path):
    conn = sqlite3.connect(tmp_path / "fresh.db")
    db._apply_cache_schema(conn)
    conn.commit()
    return conn


def _generation(db, conn):
    row = conn.execute(
        "SELECT value FROM cache_meta WHERE key=?",
        (db.CLAUDE_ATTRIBUTION_REVISION_GENERATION_KEY,)).fetchone()
    return None if row is None else row[0]


def _revisions(conn):
    return dict(conn.execute(
        "SELECT bucket, revision FROM claude_attribution_revisions"))


def _rows(conn):
    tables = [name for (name,) in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' "
        "AND sql NOT LIKE 'CREATE VIRTUAL TABLE%' ORDER BY name")]
    return {table: sorted(conn.execute(f'SELECT * FROM "{table}"'), key=repr)
            for table in tables}


def _decision(conn, key, day, *, basis="fallback", msg=None, req=None):
    conn.execute(
        "INSERT INTO claude_cost_decisions (decision_key, form, msg_id,"
        " req_id, account_key, basis, reason, rule, decided_at_utc,"
        " journal_segment, journal_offset) VALUES (?, 'k1', ?, ?, NULL, ?,"
        " 'open_tail', 1, ?, 'o.jsonl', 0)",
        (key, msg, req, basis, f"{day}T10:00:00Z"))


def _entry(conn, offset, msg, req, link):
    conn.execute(
        "INSERT INTO session_entries (source_path, line_offset,"
        " timestamp_utc, model, msg_id, req_id, input_tokens, output_tokens,"
        " cache_create_tokens, cache_read_tokens, attribution_decision_key)"
        " VALUES ('s.jsonl', ?, '2026-11-20T00:00:00Z', 'claude-opus-4-8',"
        " ?, ?, 1, 1, 0, 0, ?)", (offset, msg, req, link))


def test_pre_fixture_is_a_054_head_without_the_revisions(db, tmp_path):
    conn = sqlite3.connect(_copy(PRE_DB, tmp_path))
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 54
        assert _objects(db, conn) == {}
        assert _generation(db, conn) is None
        assert conn.execute(
            "SELECT COUNT(DISTINCT substr(decided_at_utc, 1, 10))"
            " FROM claude_cost_decisions").fetchone()[0] >= 2
        assert conn.execute(
            "SELECT COUNT(*) FROM session_entries"
            " WHERE attribution_decision_key IS NOT NULL").fetchone()[0] >= 2
    finally:
        conn.close()


def test_post_fixture_carries_the_fresh_objects(db, tmp_path):
    conn = sqlite3.connect(_copy(POST_DB, tmp_path))
    fresh = _fresh(db, tmp_path)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 55
        assert _objects(db, conn) == _objects(db, fresh)
        assert _generation(db, conn) == "1"
        assert _revisions(conn) == {}
        assert conn.execute(
            "SELECT COUNT(*) FROM schema_migrations WHERE name=?",
            (MIGRATION,)).fetchone()[0] == 1
    finally:
        conn.close()
        fresh.close()


def test_handler_reads_no_history_and_changes_no_row(db, tmp_path):
    conn = sqlite3.connect(_copy(PRE_DB, tmp_path))
    try:
        before = _rows(conn)
        statements = []
        conn.set_trace_callback(statements.append)
        _handler(db)(conn)
        conn.set_trace_callback(None)
        touched = [s for s in statements
                   if re.search(r"\b(claude_cost_decisions|session_entries)\b",
                                s)
                   and "pragma" not in s.lower() and "sqlite_master" not in s
                   and not s.lstrip().upper().startswith(("CREATE", "DROP"))]
        assert touched == [], touched
        after = _rows(conn)
        assert after.pop("claude_attribution_revisions") == []
        before_meta = set(before.pop("cache_meta"))
        assert set(after.pop("cache_meta")) - before_meta == {
            (db.CLAUDE_ATTRIBUTION_REVISION_GENERATION_KEY, "1")}
        assert after == before
    finally:
        conn.close()


def test_handler_replay_is_a_noop(db, tmp_path):
    conn = sqlite3.connect(_copy(PRE_DB, tmp_path))
    try:
        _handler(db)(conn)
        _decision(conn, "k-r", "2026-11-19")
        conn.commit()
        first = (_objects(db, conn), _rows(conn))
        assert _revisions(conn), "non-vacuity: a revision is recorded"
        _handler(db)(conn)
        db._apply_cache_schema(conn)
        conn.commit()
        assert (_objects(db, conn), _rows(conn)) == first
    finally:
        conn.close()


@pytest.mark.parametrize("damage", [
    "drop-table", "drop-decision-ins", "drop-decision-del",
    "drop-decision-upd", "drop-entry-ins", "drop-entry-del", "drop-entry-upd",
    "malformed-generation", "missing-generation"])
def test_a_missing_object_or_generation_mints_a_new_generation(
        db, tmp_path, damage):
    """Revisions kept while any trigger was absent certify nothing: the
    helper empties them and advances the generation, so a reader holding
    the old generation takes the cold path."""
    conn = _fresh(db, tmp_path)
    try:
        _decision(conn, "k-1", "2026-11-19")
        conn.commit()
        generation = int(_generation(db, conn))
        key = db.CLAUDE_ATTRIBUTION_REVISION_GENERATION_KEY
        if damage == "drop-table":
            conn.execute("DROP TABLE claude_attribution_revisions")
        elif damage.startswith("drop-"):
            stem = damage[len("drop-"):].replace("-", "_")
            conn.execute(f"DROP TRIGGER trg_claude_attr_rev_{stem}")
        elif damage == "malformed-generation":
            conn.execute("UPDATE cache_meta SET value='x' WHERE key=?", (key,))
        else:
            conn.execute("DELETE FROM cache_meta WHERE key=?", (key,))
        conn.commit()
        _handler(db)(conn)
        (tmp_path / "f").mkdir()
        fresh = _fresh(db, tmp_path / "f")
        try:
            assert _objects(db, conn) == _objects(db, fresh)
        finally:
            fresh.close()
        assert _revisions(conn) == {}
        expected = 1 if damage.endswith("-generation") else generation + 1
        assert _generation(db, conn) == str(expected)
    finally:
        conn.close()


def test_every_population_input_advances_its_day_and_nothing_else_does(
        db, tmp_path):
    """Each write a doctor population or count can see advances exactly the
    UTC hour(s) whose decisions it can change; a write it cannot see advances
    nothing."""
    conn = _fresh(db, tmp_path)
    try:
        _decision(conn, "k-a", "2026-11-18", msg="ma", req="ra")
        _decision(conn, "k-b", "2026-11-19", msg="mb", req="rb")
        _entry(conn, 0, "ma", "ra", "k-a")
        _entry(conn, 1, "mb", "rb", None)
        conn.commit()

        def moved(action):
            before = _revisions(conn)
            action()
            conn.commit()
            after = _revisions(conn)
            return sorted(day for day in set(before) | set(after)
                          if before.get(day) != after.get(day))
        # The bucket is the UTC hour (`substr(decided_at_utc, 1, 13)`).
        a, b, c = "2026-11-18T10", "2026-11-19T10", "2026-11-20T10"
        cases = [
            (lambda: _decision(conn, "k-c", "2026-11-20"), [c]),
            (lambda: conn.execute("UPDATE claude_cost_decisions SET basis="
                                  "'preserved_history' WHERE decision_key="
                                  "'k-a'"), [a]),
            (lambda: conn.execute("UPDATE claude_cost_decisions SET"
                                  " decided_at_utc='2026-11-19T00:00:00Z'"
                                  " WHERE decision_key='k-c'"),
             ["2026-11-19T00", c]),
            (lambda: conn.execute("UPDATE claude_cost_decisions SET rule=2"
                                  " WHERE decision_key='k-a'"), []),
            (lambda: conn.execute("UPDATE session_entries SET"
                                  " attribution_decision_key='k-b'"
                                  " WHERE msg_id='mb'"), [b]),
            (lambda: conn.execute("UPDATE session_entries SET"
                                  " attribution_decision_key='k-b'"
                                  " WHERE msg_id='ma'"), [a, b]),
            (lambda: conn.execute("UPDATE session_entries SET msg_id='mz'"
                                  " WHERE msg_id='mb'"), [b]),
            (lambda: conn.execute("UPDATE session_entries SET model='x',"
                                  " input_tokens=5"), []),
            (lambda: _entry(conn, 2, "mq", "rq", "k-gone"), []),
            (lambda: _entry(conn, 3, None, None, None), []),
            (lambda: conn.execute("DELETE FROM session_entries"
                                  " WHERE msg_id='ma'"), [b]),
            (lambda: conn.execute("DELETE FROM claude_cost_decisions"
                                  " WHERE decision_key='k-a'"), [a]),
            (lambda: conn.execute(
                "INSERT INTO claude_cost_decisions (decision_key, form, basis,"
                " rule, decided_at_utc, journal_segment, journal_offset)"
                " VALUES ('k-a', 'k1', 'fallback', 1, '2026-11-18T09:00:00Z',"
                " 'o', 0) ON CONFLICT(decision_key) DO NOTHING"),
             ["2026-11-18T09"]),
            (lambda: conn.execute(
                "INSERT INTO claude_cost_decisions (decision_key, form, basis,"
                " rule, decided_at_utc, journal_segment, journal_offset)"
                " VALUES ('k-a', 'k1', 'fallback', 1, '2026-11-18T09:00:00Z',"
                " 'o', 0) ON CONFLICT(decision_key) DO NOTHING"), []),
        ]
        for number, (action, expected) in enumerate(cases):
            assert moved(action) == expected, number
    finally:
        conn.close()


def test_trigger_work_per_row_does_not_grow_with_the_store(db, tmp_path):
    """Every Claude ingest row fires the link trigger: its VM steps must
    not depend on how many decisions or rows the store already holds."""
    work = {}
    for size in (20, 2_000):
        conn = sqlite3.connect(tmp_path / f"w{size}.db")
        db._apply_cache_schema(conn)
        conn.executemany(
            "INSERT INTO claude_cost_decisions (decision_key, form, msg_id,"
            " req_id, basis, rule, decided_at_utc, journal_segment,"
            " journal_offset) VALUES (?, 'k1', ?, ?, 'fallback', 1, ?, 'o', 0)",
            [(f"k{i}", f"m{i}", f"r{i}", f"2026-11-{1 + i % 20:02d}T00:00:00Z")
             for i in range(size)])
        conn.executemany(
            "INSERT INTO session_entries (source_path, line_offset,"
            " timestamp_utc, model, msg_id, req_id, input_tokens,"
            " output_tokens, cache_create_tokens, cache_read_tokens,"
            " attribution_decision_key) VALUES ('h.jsonl', ?, 't', 'm', ?,"
            " ?, 1, 1, 0, 0, ?)",
            [(i, f"m{i}", f"r{i}", f"k{i}") for i in range(size)])
        conn.commit()
        steps = [0]
        conn.set_progress_handler(
            lambda: steps.__setitem__(0, steps[0] + 1) or 0, 1)
        _decision(conn, "new", "2026-11-21", msg="mn", req="rn")
        _entry(conn, 10_000, "mn", "rn", "new")
        # Addressed by the physical key: a msg_id predicate alone cannot use
        # the partial dedup index and would scan the table itself.
        conn.execute("UPDATE session_entries SET attribution_decision_key="
                     "'k1' WHERE source_path='s.jsonl' AND line_offset=10000")
        conn.execute("DELETE FROM session_entries"
                     " WHERE source_path='s.jsonl' AND line_offset=10000")
        conn.set_progress_handler(None, 0)
        conn.rollback()
        work[size] = steps[0]
        conn.close()
    assert work[2_000] - work[20] <= 64, work


def test_the_conversations_schema_has_no_revision_objects(db, tmp_path):
    conn = sqlite3.connect(tmp_path / "conversations.db")
    try:
        db._apply_conversations_schema(conn)
        conn.commit()
        assert _objects(db, conn) == {}
    finally:
        conn.close()


_REPLACING_WRITE = re.compile(
    r"(?:\bOR\s+REPLACE\s+INTO|^\s*[\"']?\s*REPLACE\s+INTO|\bUPDATE\s+OR\s+"
    r"REPLACE)\s+(?:session_entries|claude_cost_decisions)\b",
    re.IGNORECASE | re.MULTILINE)


def test_no_writer_replaces_decisions_or_entries():
    """A REPLACE deletes the conflicting row without firing the delete
    trigger (recursive_triggers is off), which would leave that row's hour
    unadvanced. Upserts fire the update trigger and are safe."""
    assert _REPLACING_WRITE.search(
        "INSERT OR REPLACE INTO session_entries (a) VALUES (1)")
    assert _REPLACING_WRITE.search(
        "UPDATE OR REPLACE claude_cost_decisions SET a = 1")
    offenders = []
    for path in sorted((REPO / "bin").iterdir()):
        if not path.is_file() or path.name.startswith("build-"):
            continue
        if path.suffix not in (".py", "") or path.name == "_fixture_builders.py":
            continue
        if _REPLACING_WRITE.search(
                path.read_text(encoding="utf-8", errors="replace")):
            offenders.append(path.name)
    assert offenders == []
