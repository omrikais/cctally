"""The first schema of transcripts-kept.db, as stores in the field have it.

Detects: a released migration that is edited instead of followed by another
one, so that stores made before the edit lack a table or column and a
transcript or an account in them can no longer be read.
"""
from __future__ import annotations

import shutil
import sqlite3
from pathlib import Path

import pytest

from conftest import load_script, redirect_paths

IDEMPOTENCY_COVERED = True
MIGRATION = "001_transcripts_kept"
GOLDENS = (Path(__file__).resolve().parent / "fixtures" / "migrations"
           / "per-migration" / MIGRATION)


@pytest.fixture
def kept(monkeypatch, tmp_path):
    redirect_paths(load_script(), monkeypatch, tmp_path)
    import _lib_transcript_kept
    return _lib_transcript_kept


def _schema(conn):
    return sorted(conn.execute(
        "SELECT type, name, sql FROM sqlite_schema WHERE sql IS NOT NULL "
        "AND name != 'schema_migrations_skipped'"))


def _golden(name, tmp_path):
    target = tmp_path / name
    shutil.copyfile(GOLDENS / name, target)
    return sqlite3.connect(target, isolation_level=None)


def test_the_handler_gives_the_released_schema_and_runs_again(kept, tmp_path):
    import _cctally_db
    handler = next(m.handler for m in _cctally_db._TRANSCRIPTS_KEPT_MIGRATIONS
                   if m.name == MIGRATION)
    pre, post = (_golden(n, tmp_path) for n in ("pre.sqlite", "post.sqlite"))
    try:
        handler(pre)
        assert _schema(pre) == _schema(post)
        kept.set_progress(pre, "old-1", "claude", {"rowid": 7})
        handler(pre)
        assert _schema(pre) == _schema(post)
        assert kept.get_progress(pre, "old-1", "claude") == {"rowid": 7}
    finally:
        pre.close()
        post.close()


def test_a_new_store_and_a_released_one_open_alike(kept):
    new = kept.open_kept(mode="rw")
    try:
        names = _schema(new)
    finally:
        new.close()
    shutil.copyfile(GOLDENS / "post.sqlite", kept.kept_path())
    released = kept.open_kept(mode="rw")
    try:
        assert _schema(released) == names
    finally:
        released.close()
