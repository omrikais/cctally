"""What the kernel of `db reindex-search` says about this SQLite's tokenizer."""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_BIN = Path(__file__).resolve().parent.parent / "bin"
if str(_BIN) not in sys.path:
    sys.path.insert(0, str(_BIN))

from _fts5_gate import requires_fts5  # noqa: E402

import _lib_conversation_fts_integrity as fts  # noqa: E402


@requires_fts5
def test_the_digest_sees_a_tokenizer_that_splits_otherwise(monkeypatch):
    """#1094: a search that misses messages after an SQLite upgrade, because a
    build that takes U+FFFE and U+FFFF for letters, as SQLite 3.54.0 did, or
    one that keeps accents, passes for the build that wrote the index."""
    def digest(tokenize):
        class Other(sqlite3.Connection):
            def execute(self, sql, *values):
                return super().execute(sql.replace(
                    "fts5(x)", f'fts5(x, tokenize="{tokenize}")'), *values)

        monkeypatch.setattr(fts, "sqlite3", SimpleNamespace(
            connect=lambda path: sqlite3.connect(path, factory=Other)))
        return fts.tokenizer_digest()

    ours = fts.tokenizer_digest()
    assert ours == digest("unicode61")
    assert ours != digest("unicode61 tokenchars '\ufffe\uffff'")
    assert ours != digest("unicode61 remove_diacritics 0")


@pytest.mark.parametrize("seconds, rendered", [
    (41.24, "41.2s"), (59.94, "59.9s"), (59.95, "1m 00s"),
    (59.999, "1m 00s"), (785.0, "13m 05s")])
def test_a_duration_rounds_before_it_chooses_its_unit(seconds, rendered):
    """Detects: a rebuild of just under a minute reported as `60.0s` (the
    seconds rounded up after the under-a-minute branch was chosen)."""
    assert fts.format_duration(seconds) == rendered
