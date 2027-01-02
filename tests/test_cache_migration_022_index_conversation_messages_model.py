"""Per-migration goldens for cache migration ``022_index_conversation_messages_model``
(#301 — the partial covering index on ``conversation_messages(model, session_id)``).

Loads ``tests/fixtures/migrations/per-migration/022_index_conversation_messages_model/pre.sqlite``
(an existing install at the 021 head with
``idx_conversation_messages_model_session`` absent and a handful of seeded
``conversation_messages`` rows spanning multiple model families), runs the
production 022 handler against a copy, and asserts the index is created and the
model queries flip from an index→heap walk to index-only walks. The
committed ``post.sqlite`` is the golden. The index SHAPE is asserted too
(PRAGMA index_info / index_list / sqlite_master.sql), not just its name.

022 is a pure index add (no data work): a single ``CREATE INDEX IF NOT EXISTS``.
The dispatcher central-stamps the marker (#140); the handler does NOT self-stamp.
"""
from __future__ import annotations

import shutil
import sqlite3
import sys
from pathlib import Path

import pytest
from _script_loader import load_script_module  # the ONE cctally loader (#630 S6)

# W1 registry-completeness guard (#279 S7): declares this module exercises
# the handler's second-invocation idempotency (test names vary across modules).
IDEMPOTENCY_COVERED = True


FIXTURE_DIR = (
    Path(__file__).resolve().parent
    / "fixtures" / "migrations" / "per-migration"
    / "022_index_conversation_messages_model"
)
PRE_DB = FIXTURE_DIR / "pre.sqlite"
POST_DB = FIXTURE_DIR / "post.sqlite"

BIN_DIR = Path(__file__).resolve().parent.parent / "bin"

_MIGRATION = "022_index_conversation_messages_model"
_PRIOR = "021_index_conversation_messages_cwd"
_INDEX = "idx_conversation_messages_model_session"

# Both match the partial WHERE, so the DISTINCT is answered index-only with no
# temp b-tree.
_Q1_FACETS = (
    "SELECT DISTINCT session_id, model FROM conversation_messages "
    "WHERE session_id IS NOT NULL AND model IS NOT NULL AND model != ''"
)
_Q2_DISTINCT_MODEL = (
    "SELECT DISTINCT model FROM conversation_messages "
    "WHERE model IS NOT NULL AND model != ''"
)


@pytest.fixture(scope="module")
def cctally_module():
    if str(BIN_DIR) not in sys.path:
        sys.path.insert(0, str(BIN_DIR))
    mod = load_script_module()
    return mod


def _migration_handler(cctally_module):
    for m in cctally_module._CACHE_MIGRATIONS:
        if m.name == _MIGRATION:
            return m.handler
    raise AssertionError(f"cache migration {_MIGRATION} not registered")


def _indexes(conn):
    return {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='index'")}


def _marker_count(conn, name):
    return conn.execute(
        "SELECT COUNT(*) FROM schema_migrations WHERE name=?", (name,)
    ).fetchone()[0]


def _plan_text(conn, sql, params=()):
    """The concatenated EXPLAIN QUERY PLAN detail text for *sql* (all cells of
    all rows joined), so a substring check spans every plan node."""
    rows = conn.execute("EXPLAIN QUERY PLAN " + sql, params).fetchall()
    return " || ".join(str(cell) for row in rows for cell in row)


# ── pre / post sanity + RED levers ───────────────────────────────────────────

def test_pre_lacks_index_and_022_marker(cctally_module):
    """RED lever: pre.sqlite is at the 021 head (021 marker present, NOT the 022
    marker), LACKS the model index, and neither plan names the model index. NOT
    asserting a literal SCAN — pre-index Q1 legitimately uses the
    session-first indexes (idx_conv_session_ts / idx_conv_session_uuid), so
    "SCAN" would be a false discriminator (Codex P1)."""
    assert PRE_DB.exists(), f"missing pre fixture: {PRE_DB}"
    conn = sqlite3.connect(PRE_DB)
    try:
        assert _marker_count(conn, _PRIOR) == 1
        assert _marker_count(conn, _MIGRATION) == 0
        assert _INDEX not in _indexes(conn), "pre must lack the model index"
        # Seeded rows exist so the DISTINCTs are meaningful (non-vacuous plans).
        assert conn.execute(
            "SELECT COUNT(*) FROM conversation_messages").fetchone()[0] >= 4
        assert _INDEX not in _plan_text(conn, _Q1_FACETS)
        assert _INDEX not in _plan_text(conn, _Q2_DISTINCT_MODEL)
    finally:
        conn.close()


def test_post_has_index_and_marker(cctally_module):
    """Sanity: post.sqlite has the 022 marker stamped and the index present."""
    assert POST_DB.exists(), f"missing post fixture: {POST_DB}"
    conn = sqlite3.connect(POST_DB)
    try:
        assert _marker_count(conn, _MIGRATION) == 1
        assert _INDEX in _indexes(conn)
    finally:
        conn.close()


# ── index SHAPE (not just name-present) ──────────────────────────────────────

def test_index_shape_is_partial_model_session(cctally_module):
    """The index columns are exactly ``(model, session_id)`` IN THAT ORDER, the
    index is PARTIAL, and its predicate is exactly ``model IS NOT NULL AND model
    != ''`` — a wrong shape ((session_id, model), non-partial, or a different
    predicate) would fail here even if the name matched (Codex P1)."""
    conn = sqlite3.connect(POST_DB)
    try:
        cols = [r[2] for r in conn.execute(f"PRAGMA index_info({_INDEX})")]
        assert cols == ["model", "session_id"], (
            f"index columns must be [model, session_id] in order, got {cols}"
        )
        # PRAGMA index_list columns: (seq, name, unique, origin, partial) —
        # the partial flag is column 4 (column 3 is origin: 'c'/'u'/'pk').
        partial = {
            r[1]: r[4]  # name -> partial flag
            for r in conn.execute("PRAGMA index_list(conversation_messages)")
        }
        assert partial.get(_INDEX) == 1, "index must be PARTIAL (partial=1)"
        sql = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='index' AND name=?",
            (_INDEX,),
        ).fetchone()[0]
        assert "WHERE model IS NOT NULL AND model != ''" in sql, (
            f"index predicate must be the exact partial WHERE, got: {sql}"
        )
    finally:
        conn.close()


# ── per-query plan proofs on post.sqlite ─────────────────────────────────────

def test_q1_facets_plan_is_covering_no_distinct_btree(cctally_module):
    conn = sqlite3.connect(POST_DB)
    try:
        text = _plan_text(conn, _Q1_FACETS)
        assert f"COVERING INDEX {_INDEX}" in text, (
            f"Q1 must use the covering index, plan: {text}"
        )
        assert "USE TEMP B-TREE FOR DISTINCT" not in text, (
            f"Q1 DISTINCT must be index-only (no temp b-tree), plan: {text}"
        )
    finally:
        conn.close()


def test_q2_distinct_model_plan_is_covering_no_distinct_btree(cctally_module):
    conn = sqlite3.connect(POST_DB)
    try:
        text = _plan_text(conn, _Q2_DISTINCT_MODEL)
        assert f"COVERING INDEX {_INDEX}" in text, (
            f"Q2 must use the covering index, plan: {text}"
        )
        assert "USE TEMP B-TREE FOR DISTINCT" not in text, (
            f"Q2 DISTINCT must be index-only (no temp b-tree), plan: {text}"
        )
    finally:
        conn.close()


# ── handler / fresh-schema / idempotency ─────────────────────────────────────

def test_handler_creates_index_and_plan_uses_it(cctally_module, tmp_path):
    """Run the production handler on a copy of pre.sqlite: it must create the
    index and flip Q1 from a non-covering plan to the covering index. With the
    dispatcher's central stamp reproduced, 022 is marked applied."""
    work = tmp_path / "cache.db"
    shutil.copy(PRE_DB, work)
    conn = sqlite3.connect(work)
    try:
        assert _INDEX not in _indexes(conn)
        assert _INDEX not in _plan_text(conn, _Q1_FACETS)

        _migration_handler(cctally_module)(conn)
        cctally_module._stamp_applied(conn, _MIGRATION)

        assert _INDEX in _indexes(conn)
        assert f"COVERING INDEX {_INDEX}" in _plan_text(conn, _Q1_FACETS)
        assert _marker_count(conn, _MIGRATION) == 1
    finally:
        conn.close()


def test_handler_idempotent_on_rerun(cctally_module, tmp_path):
    """A second handler run on the post state (index already present) must be a
    no-op that does not raise (CREATE INDEX IF NOT EXISTS) and leaves the index
    and covering plan intact."""
    work = tmp_path / "cache.db"
    shutil.copy(POST_DB, work)
    conn = sqlite3.connect(work)
    try:
        handler = _migration_handler(cctally_module)
        handler(conn)  # must not raise
        assert _INDEX in _indexes(conn)
        assert f"COVERING INDEX {_INDEX}" in _plan_text(conn, _Q1_FACETS)
    finally:
        conn.close()


def test_fresh_apply_cache_schema_has_index(cctally_module, tmp_path):
    """Base-schema placement: a DB built by ``_apply_cache_schema`` alone (no
    migration replay — the fresh-install / cache-sync --rebuild path, which the
    dispatcher stamps WITHOUT running the handler) already carries the index and
    answers all three model query plans via it."""
    import _cctally_db as _db

    conn = sqlite3.connect(tmp_path / "fresh.db")
    try:
        _db._apply_cache_schema(conn)
        conn.commit()
        assert _INDEX in _indexes(conn), (
            "a fresh _apply_cache_schema DB must already have the model index"
        )
        rows = [
            ("s1", "u1", "/p/a.jsonl", 0, "assistant", "claude-opus-4-8"),
            ("s1", "u2", "/p/a.jsonl", 100, "assistant", "claude-haiku-4-5"),
            ("s2", "u3", "/p/b.jsonl", 0, "assistant", "claude-sonnet-5"),
        ]
        conn.executemany(
            "INSERT INTO conversation_messages"
            "(session_id, uuid, source_path, byte_offset, entry_type, model) "
            "VALUES (?,?,?,?,?,?)",
            rows,
        )
        conn.commit()
        assert f"COVERING INDEX {_INDEX}" in _plan_text(conn, _Q1_FACETS)
        assert f"COVERING INDEX {_INDEX}" in _plan_text(conn, _Q2_DISTINCT_MODEL)
    finally:
        conn.close()
