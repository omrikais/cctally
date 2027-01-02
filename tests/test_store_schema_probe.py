"""#780 — a schema-qualified tri-state schema probe.

`schema_current` cannot serve the read-only opener. It always runs an
unqualified `PRAGMA user_version` against `main`, so it cannot address an
attached store, and it returns a bare boolean, so it cannot distinguish a store
that is BEHIND head — where a writer can still advance it and the reader may
fail soft — from one that is AHEAD, where the reader must fail closed with no
recovery attempt, matching the existing version-ahead posture.
"""
from __future__ import annotations

import os
import pathlib
import sqlite3
import sys

import pytest


sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "bin"))

import _cctally_db as db  # noqa: E402
import _cctally_store as store  # noqa: E402
import _transcript_seed as seed  # noqa: E402


HEAD = len(db._CACHE_MIGRATIONS)


@pytest.mark.parametrize("delta,expected", [
    (0, "current"),
    (-1, "behind"),
    (1, "ahead"),
])
def test_schema_state_over_main(tmp_path, delta, expected):
    conn = sqlite3.connect(tmp_path / "cache.db")
    try:
        conn.execute(f"PRAGMA user_version={HEAD + delta}")
        assert store.schema_state(conn, "cache") == expected
    finally:
        conn.close()


@pytest.mark.parametrize("delta,expected", [
    (0, "current"),
    (-1, "behind"),
    (1, "ahead"),
])
def test_schema_state_over_an_attached_cache_db(tmp_path, delta, expected):
    """The attached half is the case `schema_current` structurally cannot
    reach: its `PRAGMA user_version` is unqualified, so it reports `main`'s
    version however the attachment is stamped."""
    cache_path = tmp_path / "cache.db"
    attached = sqlite3.connect(cache_path)
    try:
        attached.execute(f"PRAGMA user_version={HEAD + delta}")
        attached.commit()
    finally:
        attached.close()
    conn = sqlite3.connect(tmp_path / "index.db")
    try:
        conn.execute(f"PRAGMA user_version={HEAD}")
        conn.execute("ATTACH DATABASE ? AS cache_db", (str(cache_path),))
        assert store.schema_state(
            conn, "cache", schema="cache_db") == expected
    finally:
        conn.close()


def test_a_store_with_no_registry_head_reports_behind(tmp_path):
    """`stats` has no registry head to gate on here, so the probe reports the
    soft direction rather than claiming currency — the same conservative answer
    `schema_current` gives with its bare False."""
    conn = sqlite3.connect(tmp_path / "stats.db")
    try:
        conn.execute("PRAGMA user_version=13")
        assert store.schema_state(conn, "stats") == "behind"
    finally:
        conn.close()


def test_schema_current_still_answers_its_own_callers(tmp_path):
    """The tri-state probe is additive: `schema_current` keeps its contract."""
    conn = sqlite3.connect(tmp_path / "cache.db")
    try:
        conn.execute(f"PRAGMA user_version={HEAD}")
        assert store.schema_current(conn, "cache") is True
        conn.execute(f"PRAGMA user_version={HEAD - 1}")
        assert store.schema_current(conn, "cache") is False
    finally:
        conn.close()


@pytest.mark.parametrize("delta,reason", [(-1, "schema_behind"),
                                          (1, "schema_ahead")])
def test_transcript_query_session_reports_direction(
        monkeypatch, tmp_path, delta, reason):
    """#787 spec 5.8: a session over a transcript index gates the attached
    cache by direction through the schema-qualified probe, raising inside the
    `ConversationReaderUnavailable` family (with ``store="cache"``) and never
    migrating."""
    from conftest import load_script, redirect_paths
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    core = sys.modules["_cctally_core"]
    cache = sys.modules["_cctally_cache"]
    seed.ingest_transcripts(ns, "claude")
    os.chmod(core.APP_DIR, 0o700)
    conn = sqlite3.connect(core.CACHE_DB_PATH)
    conn.execute(f"PRAGMA user_version={HEAD + delta}")
    conn.commit()
    conn.close()
    import _cctally_store_access as access
    with pytest.raises(cache.ConversationReaderUnavailable) as info:
        with access.QueryService.session("transcripts-claude",
                                         attach=("cache",)):
            pass  # pragma: no cover
    assert (info.value.reason, info.value.store) == (reason, "cache")
    reread = sqlite3.connect(core.CACHE_DB_PATH)
    assert reread.execute("PRAGMA user_version").fetchone()[0] == HEAD + delta
    reread.close()
