"""How this SQLite splits text into words, and the texts of `db reindex-search`.

A full-text index answers correctly only for the SQLite that splits text as the
one that wrote it did (SQLite 3.54.0's amalgamation treated U+FFFE and U+FFFF
as letters). `tokenizer_digest` names that behaviour; the transcript store
records it with each index (`_lib_transcript_store`). Stdlib-only.
"""
from __future__ import annotations

import contextlib
import hashlib
import sqlite3


# ── user-visible text (approved by the operator 2026-11-12, #1094) ──
# Each string is defined once so the wording can be swapped in one place.

TEXT_CONSISTENT = "{name:<24}consistent (checked in {secs})"
TEXT_REBUILT = "{name:<24}out of date → rebuilt in {dur} → consistent"
TEXT_REBUILT_STILL_BAD = (
    "{name:<24}out of date → rebuilt in {dur} → still inconsistent")
TEXT_CHECK_MISMATCH = "{name:<24}out of date"
TEXT_DISK_REFUSED = (
    "{name:<24}out of date; not rebuilt: needs {need} free on the store's "
    "volume, {avail} available")
TEXT_SUMMARY_OK = (
    "Search indexes match this SQLite's tokenizer ({sqlite_version}).")
TEXT_SUMMARY_CHECK_MISMATCH = (
    "Search indexes are out of date; run cctally db reindex-search to "
    "rebuild them.")
TEXT_BUSY = (
    "Search indexes not checked: another cctally process is maintaining the "
    "conversation store; try again shortly.")
# Added during implementation; approved with the rest of the batch.
TEXT_UNAVAILABLE = (
    "Search indexes not checked: this SQLite build has no FTS5 full-text "
    "search.")
# The dashboard's failure line, defined here so `cache-sync` reports a
# failure after the store opened the same way.
TEXT_CHECK_FAILED = "[conversations] search index check failed: {kind}: {error}"
# FR2 (review F7, F13).
TEXT_CHECK_ERROR = "{name:<24}not checked: {error}"
TEXT_REBUILT_NOT_RECHECKED = (
    "{name:<24}out of date → rebuilt in {dur} → not re-checked: {error}")
TEXT_SUMMARY_DISK = (
    "Search indexes are out of date and were not rebuilt; free space on the "
    "store's volume, then run cctally db reindex-search.")
TEXT_SUMMARY_REPAIR_FAILED = (
    "Search indexes are still out of date after a rebuild; run cctally db "
    "reindex-search again.")


def format_secs(seconds: float) -> str:
    """``41.2s``."""
    return f"{seconds:.1f}s"


def format_duration(seconds: float) -> str:
    """``13m 05s``; under a minute ``41.2s``. Rounded to the shown tenth
    before the unit is chosen, so 59.95 s reads ``1m 00s``, never
    ``60.0s``."""
    if round(seconds, 1) < 60:
        return format_secs(seconds)
    whole = int(round(seconds))
    return f"{whole // 60}m {whole % 60:02d}s"


def format_bytes(count: int) -> str:
    """Decimal GB, one decimal: ``5.7 GB``."""
    return f"{count / 1e9:.1f} GB"


# ── what this SQLite's tokenizer does ─────────────────────────────────────

#: Code points at the tokenizer's known edges.
SENTINEL_CODE_POINTS = (
    0x0000, 0x0009, 0x0021, 0x002D, 0x005F, 0x0041, 0x0061, 0x00A0, 0x00AD,
    0x00DF, 0x00E9, 0x0130, 0x01C5, 0x0300, 0x0301, 0x034F, 0x03A9, 0x0E31,
    0x200B, 0x200C, 0x200D, 0x2028, 0x2167, 0x212A, 0x3000, 0xE000, 0xFB01,
    0xFDD0, 0xFFFD, 0xFFFE, 0xFFFF, 0x1D400, 0x1FFFE, 0x10FFFD,
)

_BUILD_KEY_MEMO: "list[str]" = []
_FTS5_MEMO: "list[bool]" = []


def fts5_module_available() -> bool:
    """Can this process's SQLite create an FTS5 table? Answered once."""
    if not _FTS5_MEMO:
        conn = sqlite3.connect(":memory:")
        try:
            conn.execute("CREATE VIRTUAL TABLE t USING fts5(x)")
            _FTS5_MEMO.append(True)
        except sqlite3.OperationalError:
            _FTS5_MEMO.append(False)
        finally:
            conn.close()
    return _FTS5_MEMO[0]


def tokenizer_digest() -> str:
    """SHA-256 over what the tokenizer makes of `SENTINEL_CODE_POINTS`: one
    ``doc<TAB>offset<TAB>term`` line per word, in the vocabulary table's own
    order, which is a function of the index alone."""
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("CREATE VIRTUAL TABLE p USING fts5(x)")
        # Each one between two words, then inside the word q...q.
        conn.execute("INSERT INTO p(rowid, x) VALUES (1, ?)", ("".join(
            f"{chr(cp)} q{chr(cp)}q " for cp in SENTINEL_CODE_POINTS),))
        conn.execute("CREATE VIRTUAL TABLE v USING fts5vocab(p, 'instance')")
        # As raw bytes: a defective build's output cannot fail a decode.
        conn.text_factory = bytes
        (joined,) = conn.execute(
            "SELECT group_concat(doc || char(9) || offset || char(9) || term, "
            "char(10)) FROM v").fetchone()
        if isinstance(joined, str):
            joined = joined.encode("utf-8")
        return hashlib.sha256(joined or b"").hexdigest()
    finally:
        conn.close()


def build_key(conn: sqlite3.Connection) -> str:
    """One name for this SQLite build: its source id, its compile options and
    its tokenizer. A few milliseconds, once per process."""
    if not _BUILD_KEY_MEMO:
        source_id = conn.execute("SELECT sqlite_source_id()").fetchone()[0]
        options = sorted(
            str(row[0]) for row in conn.execute("PRAGMA compile_options"))
        sentinel = (tokenizer_digest() if fts5_module_available()
                    else "fts5-unavailable")
        _BUILD_KEY_MEMO.append(hashlib.sha256("\n".join(
            [str(source_id), *options, "", sentinel]
        ).encode("utf-8")).hexdigest())
    return _BUILD_KEY_MEMO[0]


# ── a direct FTS command ──────────────────────────────────────────────────

@contextlib.contextmanager
def write_locked(conn: sqlite3.Connection):
    """Run the body under this connection's write lock, taken before its
    first read. Inside an open transaction it adds nothing. Otherwise it opens
    one with ``BEGIN IMMEDIATE``; under Python's legacy isolation it is left
    open for the caller to commit, and under autocommit (``isolation_level``
    None) it commits after the body. A body that raises rolls back the
    transaction this opened."""
    if conn.in_transaction:
        yield
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    if conn.isolation_level is None and conn.in_transaction:
        conn.execute("COMMIT")


def conversation_fts_command(conn: sqlite3.Connection, table: str,
                             command: str) -> None:
    """``'rebuild'`` or ``'delete-all'``, under the write lock."""
    with write_locked(conn):
        conn.execute(f"INSERT INTO {table}({table}) VALUES(?)", (command,))
