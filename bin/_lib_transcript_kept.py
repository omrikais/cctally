"""``transcripts-kept.db``: what no original transcript can give back.

* **Accounts.** To which account a Claude record belongs, as ranges per
  incarnation of a file and, where no range fits, record by record. Codex has
  its ranges in ``cache.db``.
* **Copies** of records whose original is gone, and the optional archive.
* **Carried** metadata of conversations whose original cannot be read now.
* The **progress** of the migration, and the one **allowance** of background
  maintenance.

Nothing can rebuild this file. So it has a rollback journal and
``synchronous=FULL``, a newer version is refused and never trimmed, a damaged
file is set aside and never deleted, and a missing one is never replaced in
silence while something shows that it existed.

Callers hold the provider's lock and commit here before the index rows that
need it. Every write may be repeated: what is decided stays as it is.
`put_copy` and `drop_kept_records` commit themselves, because only committed
bytes can be read back. The other writes join the caller's transaction if there
is one.
"""
from __future__ import annotations

import contextlib
import dataclasses
import datetime as dt
import hashlib
import json
import os
import re
import secrets
import sqlite3
import struct
import zlib
from pathlib import Path
from typing import Iterable, Iterator, Sequence

import _cctally_core
import _lib_conversation as _conversation
import _lib_transcript_store as _store
import _lib_write_budget as _budget
from _lib_transcript_store import IndexRef, TranscriptStoreState

KEPT_NAME = "transcripts-kept.db"
#: Before compression. A larger record gets a chunk of its own.
CHUNK_BYTES = 1024 * 1024
REPRESENTATIONS = ("legacy", "raw")

_DAMAGED_NAME = re.compile(r"transcripts-kept-damaged-([1-9]\d*)\.db")


class KeptCopyError(Exception):
    """Stored bytes are not the bytes that were kept."""


@dataclasses.dataclass(frozen=True)
class AccountAnswer:
    """``kind``: "recorded" (``account_key`` None is a recorded nobody),
    "gap" (no proof for these bytes; ``cause`` says why), "unknown", or "new"
    (never seen before, so the caller decides and records it)."""
    kind: str
    account_key: str | None = None
    cause: str | None = None


@dataclasses.dataclass(frozen=True)
class AccountSpan:
    """Consecutive records of one incarnation, from ``start`` up to ``end``.
    An "unknown" span is stored as what it is, a hole."""
    start: int
    end: int
    kind: str = "recorded"
    account_key: str | None = None
    cause: str | None = None


@dataclasses.dataclass(frozen=True)
class ExactAccount:
    """Evidence for one record with exactly these bytes."""
    offset: int
    digest: bytes
    kind: str = "recorded"
    account_key: str | None = None
    cause: str | None = None


@dataclasses.dataclass(frozen=True)
class KeptSource:
    """What a copy is a copy of.

    ``origin`` is "archive" or the old source it came from. ``legacy`` data
    are the rows an old store held, ``raw`` are original records;
    ``cannot_supply`` names what a legacy copy lacks. A Codex copy needs its
    root and its canonical dated path, because its conversation key and its
    accounts are found by them.
    """
    provider: str
    path: str
    incarnation: str
    representation: str
    origin: str
    cannot_supply: tuple[str, ...] = ()
    source_root_key: str | None = None
    identity_path: str | None = None


@dataclasses.dataclass(frozen=True)
class KeptRecord:
    offset: int
    data: bytes


@dataclasses.dataclass(frozen=True)
class CopyReceipt:
    source_id: int
    added: int
    already: int
    chunks: int


@dataclasses.dataclass(frozen=True)
class KeptCopy:
    source_id: int
    source: KeptSource
    records: int
    stored_bytes: int


@dataclasses.dataclass(frozen=True)
class CarriedConversation:
    provider: str
    key: str
    metadata: dict
    state: str
    reason: str | None


# --- the schema --------------------------------------------------------------

_SCHEMA_001 = (
    "CREATE TABLE IF NOT EXISTS word ("
    " id INTEGER PRIMARY KEY, value TEXT NOT NULL UNIQUE)",
    # Below high_water every record was seen: today's account is not theirs.
    # The rest is what `known_incarnations` gives a new index, so that it finds
    # the incarnation of a file that it reads from the start.
    "CREATE TABLE IF NOT EXISTS incarnation ("
    " id INTEGER PRIMARY KEY, key TEXT NOT NULL UNIQUE,"
    " high_water INTEGER NOT NULL, path TEXT, container TEXT, inode INTEGER,"
    " size_bytes INTEGER, mtime_ns INTEGER, ctime_ns INTEGER,"
    " committed_offset INTEGER, prefix_proof BLOB, name TEXT)",
    "CREATE INDEX IF NOT EXISTS idx_incarnation_path ON incarnation (path)",
    # The last part of path: a file that moved keeps it.
    "CREATE INDEX IF NOT EXISTS idx_incarnation_name ON incarnation (name)",
    # end_offset is exclusive. kind_no as in _KINDS.
    "CREATE TABLE IF NOT EXISTS account_range ("
    " incarnation_id INTEGER NOT NULL, start_offset INTEGER NOT NULL,"
    " end_offset INTEGER NOT NULL, kind_no INTEGER NOT NULL,"
    " account_no INTEGER, cause_no INTEGER,"
    " PRIMARY KEY (incarnation_id, start_offset)) WITHOUT ROWID",
    # Entries of _EXACT, sorted; first_key is the key of the first one.
    "CREATE TABLE IF NOT EXISTS exact_account ("
    " incarnation_id INTEGER NOT NULL, first_key BLOB NOT NULL,"
    " entries BLOB NOT NULL,"
    " PRIMARY KEY (incarnation_id, first_key)) WITHOUT ROWID",
    "CREATE TABLE IF NOT EXISTS copy_source ("
    " id INTEGER PRIMARY KEY AUTOINCREMENT, provider TEXT NOT NULL,"
    " path TEXT NOT NULL, incarnation TEXT NOT NULL,"
    " representation TEXT NOT NULL, origin TEXT NOT NULL,"
    " cannot_supply TEXT NOT NULL, source_root_key TEXT, identity_path TEXT,"
    " UNIQUE (provider, path, incarnation, representation, origin))",
    # manifest: entries of _MANIFEST, sorted by offset. checked is 0 until the
    # chunk was read back; until then nobody sees it. data stays the last
    # column, so reading a manifest does not read it.
    "CREATE TABLE IF NOT EXISTS copy_chunk ("
    " id INTEGER PRIMARY KEY, source_id INTEGER NOT NULL,"
    " first_offset INTEGER NOT NULL, records INTEGER NOT NULL,"
    " checked INTEGER NOT NULL, sha256 BLOB NOT NULL, manifest BLOB NOT NULL,"
    " data BLOB NOT NULL)",
    "CREATE INDEX IF NOT EXISTS idx_copy_chunk_source"
    " ON copy_chunk (source_id, first_offset)",
    "CREATE TABLE IF NOT EXISTS carried_conversation ("
    " provider TEXT NOT NULL, key TEXT NOT NULL, metadata TEXT NOT NULL,"
    " state TEXT NOT NULL, reason TEXT,"
    " PRIMARY KEY (provider, key)) WITHOUT ROWID",
    "CREATE TABLE IF NOT EXISTS progress ("
    " source_id TEXT NOT NULL, provider TEXT NOT NULL, value TEXT NOT NULL,"
    " PRIMARY KEY (source_id, provider)) WITHOUT ROWID",
    "CREATE TABLE IF NOT EXISTS allowance ("
    " id INTEGER PRIMARY KEY CHECK (id = 1), balance_bytes INTEGER NOT NULL,"
    " as_of_us INTEGER NOT NULL)",
)


def create_schema_001(conn: sqlite3.Connection) -> None:
    """Migration 001. Never edit it: a store in the field has this schema."""
    with _atomic(conn):
        for statement in _SCHEMA_001:
            conn.execute(statement)


@contextlib.contextmanager
def _atomic(conn: sqlite3.Connection) -> Iterator[None]:
    if conn.in_transaction:
        yield
    else:
        with _store.transaction(conn):
            yield


# --- opening and damage --------------------------------------------------------

def kept_path() -> Path:
    return Path(_cctally_core.APP_DIR) / KEPT_NAME


def damaged_stores() -> list[Path]:
    """The kept stores that were set aside, oldest first."""
    folder = kept_path().parent
    found = []
    try:
        names = os.listdir(folder)
    except FileNotFoundError:
        names = []
    for name in names:
        match = _DAMAGED_NAME.fullmatch(name)
        if match:
            found.append((int(match[1]), folder / name))
    return [path for _, path in sorted(found)]


def open_kept(*, mode: str) -> sqlite3.Connection:
    """Open the kept store in autocommit mode; "rw" creates and migrates it.

    Raises ``DowngradeDetected`` for a newer version. State "absent": there is
    none, and in mode "rw" there was one, so its owner calls `replace_damaged`.
    State "busy": the owner has to finish a write or a migration first; the
    ingest of a dashboard request leaves both to it. A damaged file raises
    ``sqlite3.DatabaseError``.
    """
    if mode not in ("ro", "rw"):
        raise ValueError(f"unknown mode {mode!r}")
    _cctally_core.require_capability(
        "READ" if mode == "ro" else
        _cctally_core.sync_capability("sync_transcripts"), entry="open_kept")
    path = kept_path()
    request = mode == "rw" and _cctally_core.current_request_ingest(
        "sync_transcripts") is not None
    if request and path.exists():
        _open(path, "ro").close()
    if is_lost():
        # An empty store would call every old record new.
        raise TranscriptStoreState("absent", f"{path.name} was lost")
    if not path.exists() and (mode == "ro" or request):
        raise TranscriptStoreState("absent", f"{path.name} is missing")
    return _open(path, mode)


def is_lost() -> bool:
    """Whether there is no kept store although there was one. An index is in
    service only beside one, and a store is never empty."""
    try:
        if os.stat(kept_path()).st_size:
            return False
    except FileNotFoundError:
        pass
    return bool(damaged_stores() or _store.read_pointer())


def _open(path: Path, mode: str) -> sqlite3.Connection:
    import _cctally_db as db

    registry = db._TRANSCRIPTS_KEPT_MIGRATIONS
    label = db.TRANSCRIPTS_KEPT_LABEL
    if mode == "rw":
        with contextlib.suppress(FileExistsError):
            os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    conn = None
    try:
        conn = _store.connect(path, mode)
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version > len(registry):
            raise db.DowngradeDetected(
                label, db_version=version, max_known=len(registry))
        if mode == "rw":
            conn.execute(
                f"PRAGMA busy_timeout = {_store._OWNER_BUSY_TIMEOUT_MS}")
            conn.execute("PRAGMA synchronous = FULL")
            if version < len(registry):
                _migrate(db, conn, registry, label)
        elif version < len(registry):
            raise TranscriptStoreState(
                "busy", f"{path.name} waits for its migration")
        return conn
    except BaseException as exc:
        if conn is not None:
            conn.close()
        if _store.waits_for_owner(exc):
            raise TranscriptStoreState(
                "busy", f"{path.name} waits for its owner") from exc
        raise


def _migrate(db, conn, registry, label) -> None:
    db._refuse_prod_migration_before_schema_write(conn, registry, label)
    # With this table present the dispatcher runs the handlers of a new store
    # too, instead of stamping them.
    conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations "
                 "(name TEXT PRIMARY KEY, applied_at_utc TEXT NOT NULL)")
    db._run_pending_migrations(conn, registry=registry, db_label=label)
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version != len(registry):
        raise sqlite3.OperationalError(
            f"{label} stayed at version {version} of {len(registry)}")


def replace_damaged(path: Path, active_claude: IndexRef | None, *,
                    seen: Iterable[tuple[str, int]] = ()) -> Path | None:
    """Put a new store in the place of a damaged or missing one.

    Returns where the damaged file lies; None when there was none. The new
    store takes the account ranges from the Claude index and treats every file
    of it as seen up to its present size. So an old record without an account
    stays unknown. ``seen`` does the same for files the index does not know:
    each a path and its present size. Copies and carried conversations are
    missing until somebody repairs the damaged file. A repair that stopped is
    finished by the next call. The caller holds the maintenance lock.
    """
    _cctally_core.require_capability("WRITE", entry="replace_damaged")
    from _lib_data_dir import fsync_dir

    path = Path(path)
    temporary = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    try:
        conn = _open(temporary, "rw")
        try:
            if active_claude is not None:
                _ranges_from_index(conn, active_claude)
            with _atomic(conn):
                for name, size in seen:
                    # An offset of zero fits whatever the file holds.
                    extend_ranges(
                        conn, _conversation.new_source_incarnation_id(), [],
                        size, _store.FileCursor(name))
        finally:
            conn.close()
        before = damaged_stores()
        if path.exists() and os.stat(path).st_size:
            number = 1 + (int(_DAMAGED_NAME.fullmatch(before[-1].name)[1])
                          if before else 0)
            lies = path.with_name(f"transcripts-kept-damaged-{number}.db")
            os.rename(path, lies)
        else:
            lies = before[-1] if before else None
        # The journal belongs to the damaged file, and SQLite would play it
        # into the new one.
        journal = path.with_name(path.name + "-journal")
        if journal.exists():
            if lies is None:
                journal.unlink()
            else:
                os.rename(journal, lies.with_name(lies.name + "-journal"))
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        temporary.with_name(temporary.name + "-journal").unlink(
            missing_ok=True)
        raise
    fsync_dir(path.parent)
    return lies


def _ranges_from_index(conn: sqlite3.Connection, ref: IndexRef) -> None:
    index = _store.open_index(ref, mode="ro")
    try:
        files = index.execute(
            "SELECT id, coalesce(container_path, path), incarnation, "
            "max(coalesce(size_bytes, 0), committed_offset), "
            f"{', '.join(_PLACE)} FROM file "
            "WHERE incarnation IS NOT NULL AND kept_source = 0").fetchall()
        with _atomic(conn):
            for file_id, place, incarnation, size, *known in files:
                with contextlib.suppress(OSError):
                    size = max(size, os.stat(place).st_size)
                spans: list[AccountSpan] = []
                for start, length, account in index.execute(
                        "SELECT offset, length, (SELECT value FROM word "
                        "WHERE id = account_no) FROM record WHERE file_id = ? "
                        "AND account_no IS NOT NULL ORDER BY offset",
                        (file_id,)):
                    last = spans[-1] if spans else None
                    # Only what the index knows. A line between two records
                    # stays a hole.
                    if (last is not None and last.end == start
                            and last.account_key == account):
                        spans[-1] = dataclasses.replace(
                            last, end=start + length)
                    else:
                        spans.append(AccountSpan(
                            start, start + length, "recorded", account))
                extend_ranges(conn, incarnation, spans, size,
                              _store.FileCursor(**dict(zip(_PLACE, known))))
    finally:
        index.close()


# --- accounts ----------------------------------------------------------------

_KINDS = ("recorded", "gap", "unknown")
#: offset, digest, kind, account and cause (0 for none). The first two are the
#: key, and their bytes sort as the numbers do.
_EXACT = struct.Struct(">Q32sBII")
_EXACT_KEY = struct.Struct(">Q32s")
#: So that one row fills one page.
_EXACT_PER_ROW = 80


def account_at(conn: sqlite3.Connection, incarnation: str, offset: int,
               digest: bytes) -> AccountAnswer:
    """Whose record this is. Only "new" leaves room for today's account."""
    found = conn.execute("SELECT id, high_water FROM incarnation WHERE key = ?",
                         (incarnation,)).fetchone()
    if found is None:
        return AccountAnswer("new")
    number, high_water = found
    # A digest of zeros speaks for a place in a file whose beginning was proven.
    for evidence in (digest, bytes(32)):
        exact = _exact_at(conn, number, _EXACT_KEY.pack(offset, evidence))
        if exact is not None:
            return exact
    row = conn.execute(
        "SELECT end_offset, kind_no, account_no, cause_no FROM account_range "
        "WHERE incarnation_id = ? AND start_offset <= ? "
        "ORDER BY start_offset DESC LIMIT 1", (number, offset)).fetchone()
    if row is not None and offset < row[0]:
        return _answer(conn, *row[1:])
    return AccountAnswer("unknown" if offset < high_water else "new")


def _answer(conn, kind_no: int, account_no: int | None,
            cause_no: int | None) -> AccountAnswer:
    account, cause = (
        conn.execute("SELECT value FROM word WHERE id = ?",
                     (number,)).fetchone()[0] if number else None
        for number in (account_no, cause_no))
    return AccountAnswer(_KINDS[kind_no], account, cause)


def _exact_at(conn, number: int, key: bytes) -> AccountAnswer | None:
    row = conn.execute(
        "SELECT entries FROM exact_account WHERE incarnation_id = ? "
        "AND first_key <= ? ORDER BY first_key DESC LIMIT 1",
        (number, key)).fetchone()
    if row is None:
        return None
    size = _EXACT.size
    for at in range(0, len(row[0]), size):
        if row[0].startswith(key, at):
            return _answer(conn, *_EXACT.unpack_from(row[0], at)[2:])
    return None


def _incarnation(conn, key: str) -> tuple[int, int]:
    row = conn.execute("SELECT id, high_water FROM incarnation WHERE key = ?",
                       (key,)).fetchone()
    if row is not None:
        return row
    return conn.execute(
        "INSERT INTO incarnation (key, high_water) VALUES (?, 0)",
        (key,)).lastrowid, 0


def _check_kind(kind: str) -> int:
    if kind not in _KINDS:
        raise ValueError(f"unknown account kind {kind!r}")
    return _KINDS.index(kind)


_PLACE = ("path", "container", "inode", "size_bytes", "mtime_ns", "ctime_ns",
          "committed_offset", "prefix_proof")


def known_incarnations(conn: sqlite3.Connection,
                       path: str) -> list[_store.FileCursor]:
    """How far each incarnation of the file at this path was read, the newest
    first; then those of files with its name that are not at their path any
    more. Its source decides whether the file still is one of them."""
    columns = f"SELECT key, {', '.join(_PLACE)} FROM incarnation"
    here, elsewhere = ([
        _store.FileCursor(incarnation=key, **dict(zip(_PLACE, place)))
        for key, *place in conn.execute(
            f"{columns} WHERE {column} = ? ORDER BY id DESC", (value,))]
        for column, value in (("path", path), ("name", os.path.basename(path))))
    return here + [cursor for cursor in elsewhere
                   if cursor.path != path and cursor.committed_offset
                   and not os.path.lexists(cursor.path)]


def extend_ranges(conn: sqlite3.Connection, incarnation: str,
                  spans: Sequence[AccountSpan], high_water: int,
                  cursor: _store.FileCursor | None = None) -> None:
    """Record the accounts of the part of a file that was read just now, up to
    ``high_water``. What no span covers stays unknown. ``cursor`` is how far
    the file was read, for `known_incarnations`.

    The part below the previous mark was decided before and stays as it is;
    evidence for a record there is `put_exact`'s.
    """
    at = 0
    for span in spans:
        _check_kind(span.kind)
        if not at <= span.start < span.end <= high_water:
            raise ValueError(f"account span {span.start}-{span.end} does not "
                             f"fit between {at} and {high_water}")
        at = span.end
    with _atomic(conn):
        number, mark = _incarnation(conn, incarnation)
        for span in spans:
            start = max(span.start, mark)
            if span.kind == "unknown" or start >= span.end:
                continue
            facts = (_KINDS.index(span.kind),
                     _store.word_number(conn, span.account_key),
                     _store.word_number(conn, span.cause))
            extended = conn.execute(
                "UPDATE account_range SET end_offset = ? "
                "WHERE incarnation_id = ? AND start_offset = ("
                " SELECT max(start_offset) FROM account_range"
                " WHERE incarnation_id = ?) AND end_offset = ? "
                "AND kind_no = ? AND account_no IS ? AND cause_no IS ?",
                (span.end, number, number, start, *facts)).rowcount
            if not extended:
                conn.execute(
                    "INSERT INTO account_range VALUES (?, ?, ?, ?, ?, ?)",
                    (number, start, span.end, *facts))
        if high_water > mark:
            conn.execute("UPDATE incarnation SET high_water = ? WHERE id = ?",
                         (high_water, number))
        if cursor is not None:
            conn.execute(
                f"UPDATE incarnation SET {', '.join(f'{n} = ?' for n in _PLACE)}"
                ", name = ? WHERE id = ? AND coalesce(committed_offset, 0) <= ?",
                (*(getattr(cursor, name) for name in _PLACE),
                 os.path.basename(cursor.path), number,
                 cursor.committed_offset))


def put_exact(conn: sqlite3.Connection, incarnation: str,
              entries: Sequence[ExactAccount]) -> None:
    """Keep the evidence of single records. The first one for a record stays."""
    with _atomic(conn):
        number, _ = _incarnation(conn, incarnation)
        packed: dict[bytes, bytes] = {}
        for entry in entries:
            key = _EXACT_KEY.pack(entry.offset, entry.digest)
            packed.setdefault(key, _EXACT.pack(
                entry.offset, entry.digest, _check_kind(entry.kind),
                _store.word_number(conn, entry.account_key) or 0,
                _store.word_number(conn, entry.cause) or 0))
        for (row,) in conn.execute(
                "SELECT entries FROM exact_account WHERE incarnation_id = ?",
                (number,)):
            for at in range(0, len(row), _EXACT.size):
                entry = row[at:at + _EXACT.size]
                packed[entry[:_EXACT_KEY.size]] = entry
        conn.execute("DELETE FROM exact_account WHERE incarnation_id = ?",
                     (number,))
        keys = sorted(packed)
        for at in range(0, len(keys), _EXACT_PER_ROW):
            part = keys[at:at + _EXACT_PER_ROW]
            conn.execute("INSERT INTO exact_account VALUES (?, ?, ?)",
                         (number, part[0], b"".join(map(packed.get, part))))


# --- copies ------------------------------------------------------------------

#: offset, length and CRC-32 of a record.
_MANIFEST = struct.Struct(">QII")


def _source_id(conn, source: KeptSource, *, create: bool) -> int | None:
    identity = (source.provider, source.path, source.incarnation,
                source.representation, source.origin)
    row = conn.execute(
        "SELECT id FROM copy_source WHERE provider = ? AND path = ? "
        "AND incarnation = ? AND representation = ? AND origin = ?",
        identity).fetchone()
    if row is not None:
        return row[0]
    return conn.execute(
        "INSERT INTO copy_source (provider, path, incarnation, "
        "representation, origin, cannot_supply, source_root_key, "
        "identity_path) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (*identity, json.dumps(source.cannot_supply), source.source_root_key,
         source.identity_path)).lastrowid \
        if create else None


def _manifests(conn, source_id: int) -> Iterator[tuple[int, int, int, int]]:
    """Chunk, offset, length and CRC of every kept record, chunk by chunk."""
    for chunk_id, manifest in conn.execute(
            "SELECT id, manifest FROM copy_chunk WHERE source_id = ? "
            "AND checked = 1 ORDER BY first_offset, id", (source_id,)):
        for entry in _MANIFEST.iter_unpack(manifest):
            yield (chunk_id, *entry)


def put_copy(conn: sqlite3.Connection, source: KeptSource,
             records: Iterable[KeptRecord]) -> CopyReceipt:
    """Add records to a copy. Returns after every chunk was read back.

    Records that are there already are counted and skipped; other bytes at a
    kept offset raise ``ValueError``. If anything fails, nothing of this call
    stays. Not inside a transaction.
    """
    if source.representation not in REPRESENTATIONS:
        raise ValueError(f"unknown representation {source.representation!r}")
    if conn.in_transaction:
        raise sqlite3.ProgrammingError("a copy commits its own chunks")
    with _store.transaction(conn):
        source_id = _source_id(conn, source, create=True)
        # Left by a call that was killed.
        conn.execute("DELETE FROM copy_chunk WHERE source_id = ? "
                     "AND checked = 0", (source_id,))
    known = {offset: crc for _, offset, _, crc in _manifests(conn, source_id)}
    already = 0

    def missing() -> Iterator[KeptRecord]:
        nonlocal already
        for record in records:
            crc = zlib.crc32(record.data)
            if record.offset not in known:
                known[record.offset] = crc
                yield record
            elif known[record.offset] == crc:
                already += 1
            else:
                raise ValueError(
                    f"offset {record.offset} is kept with other bytes")

    try:
        chunks, added = _write_chunks(conn, source_id, missing())
        with _store.transaction(conn):
            _accept(conn, chunks)
    except BaseException:
        with _store.transaction(conn):
            conn.execute("DELETE FROM copy_chunk WHERE source_id = ? "
                         "AND checked = 0", (source_id,))
            _forget_empty_source(conn, source_id)
        raise
    with _store.transaction(conn):
        _forget_empty_source(conn, source_id)
    return CopyReceipt(source_id, added, already, len(chunks))


def _write_chunks(conn, source_id: int,
                  records: Iterable[KeptRecord]) -> tuple[list[int], int]:
    """Commit the records as chunks that nobody sees yet and read them back."""
    chunks: list[tuple[int, bytes, bytes]] = []
    batch: list[KeptRecord] = []
    size = added = 0

    def flush() -> None:
        batch.sort(key=lambda record: record.offset)
        data = b"".join(record.data for record in batch)
        manifest = b"".join(
            _MANIFEST.pack(record.offset, len(record.data),
                           zlib.crc32(record.data)) for record in batch)
        digest = hashlib.sha256(data).digest()
        with _store.transaction(conn):
            chunks.append((conn.execute(
                "INSERT INTO copy_chunk (source_id, first_offset, records, "
                "checked, sha256, manifest, data) VALUES (?, ?, ?, 0, ?, ?, ?)",
                (source_id, batch[0].offset, len(batch), digest, manifest,
                 zlib.compress(data))).lastrowid, digest, manifest))
        batch.clear()

    for record in records:
        if batch and size + len(record.data) > CHUNK_BYTES:
            flush()
            size = 0
        batch.append(record)
        size += len(record.data)
        added += 1
    if batch:
        flush()
    if chunks:
        # Another connection, so that the bytes come from the file and not
        # from the cache of the one that wrote them.
        place = conn.execute("PRAGMA database_list").fetchone()[2]
        reader = _store.connect(Path(place), "ro")
        try:
            for chunk_id, digest, manifest in chunks:
                stored = reader.execute(
                    "SELECT sha256, manifest FROM copy_chunk WHERE id = ?",
                    (chunk_id,)).fetchone()
                _chunk_data(reader, chunk_id)
                if stored != (digest, manifest):
                    raise KeptCopyError(f"kept chunk {chunk_id} is damaged")
        finally:
            reader.close()
    return [chunk_id for chunk_id, _, _ in chunks], added


def _accept(conn, chunks: Iterable[int]) -> None:
    conn.executemany("UPDATE copy_chunk SET checked = 1 WHERE id = ?",
                     [(chunk_id,) for chunk_id in chunks])


def _forget_empty_source(conn, source_id: int) -> None:
    conn.execute(
        "DELETE FROM copy_source WHERE id = ? AND NOT EXISTS ("
        "SELECT 1 FROM copy_chunk WHERE source_id = ?)",
        (source_id, source_id))


def _chunk_data(conn, chunk_id: int) -> bytes:
    digest, packed = conn.execute(
        "SELECT sha256, data FROM copy_chunk WHERE id = ?",
        (chunk_id,)).fetchone()
    try:
        data = zlib.decompress(packed)
    except zlib.error as exc:
        raise KeptCopyError(f"kept chunk {chunk_id} is damaged") from exc
    if hashlib.sha256(data).digest() != digest:
        raise KeptCopyError(f"kept chunk {chunk_id} is damaged")
    return data


def read_copy(conn: sqlite3.Connection, source_id: int,
              offsets: Sequence[int] | None = None, *,
              start: int = 0) -> Iterator[KeptRecord]:
    """The kept records from ``start`` on in the order of their offsets, or
    those of ``offsets`` that are kept. Damaged bytes raise
    ``KeptCopyError``."""
    wanted = None if offsets is None else set(offsets)
    places = []
    chunk, at = None, 0
    for chunk_id, offset, length, _ in _manifests(conn, source_id):
        at = at if chunk_id == chunk else 0
        chunk = chunk_id
        if offset >= start and (wanted is None or offset in wanted):
            places.append((offset, chunk_id, at, length))
        at += length
    loaded, data = None, b""
    for offset, chunk_id, at, length in sorted(places):
        if chunk_id != loaded:
            data, loaded = _chunk_data(conn, chunk_id), chunk_id
        yield KeptRecord(offset, data[at:at + length])


def kept_sources(conn: sqlite3.Connection,
                 provider: str | None = None) -> Iterator[KeptCopy]:
    for (source_id, name, path, incarnation, representation, origin, lacks,
         root_key, identity, records, stored) in conn.execute(
            "SELECT s.id, s.provider, s.path, s.incarnation, "
            "s.representation, s.origin, s.cannot_supply, s.source_root_key, "
            "s.identity_path, sum(c.records), "
            "sum(length(c.data) + length(c.manifest)) FROM copy_source s "
            "CROSS JOIN copy_chunk c ON c.source_id = s.id AND c.checked = 1 "
            "WHERE ? IS NULL OR s.provider = ? GROUP BY s.id ORDER BY s.id",
            (provider, provider)).fetchall():
        yield KeptCopy(source_id, KeptSource(
            name, path, incarnation, representation, origin,
            tuple(json.loads(lacks)), root_key, identity), records, stored)


def kept_offsets(conn: sqlite3.Connection, provider: str, path: str,
                 origin: str) -> set[int]:
    """The places of every record of a file that is kept from this origin."""
    return {offset for source_id, in conn.execute(
        "SELECT id FROM copy_source WHERE provider = ? AND path = ? "
        "AND origin = ?", (provider, path, origin)).fetchall()
        for _, offset, _, _ in _manifests(conn, source_id)}


def drop_kept_records(conn: sqlite3.Connection, source_id: int,
                      offsets: Sequence[int]) -> int:
    """Delete these kept records and return how many there were. The others of
    a chunk are written and read back anew before the chunk goes."""
    if conn.in_transaction:
        raise sqlite3.ProgrammingError("a copy commits its own chunks")
    wanted = set(offsets)
    chunks: dict[int, list[tuple[int, int, bool]]] = {}
    for chunk_id, offset, length, _ in _manifests(conn, source_id):
        chunks.setdefault(chunk_id, []).append(
            (offset, length, offset in wanted))
    dropped = 0
    # Left by a call that was killed.
    with _store.transaction(conn):
        conn.execute("DELETE FROM copy_chunk WHERE source_id = ? "
                     "AND checked = 0", (source_id,))
    for chunk_id, entries in chunks.items():
        going = sum(goes for _, _, goes in entries)
        if not going:
            continue
        rest, at = [], 0
        if going < len(entries):
            data = _chunk_data(conn, chunk_id)
            for offset, length, goes in entries:
                if not goes:
                    rest.append(KeptRecord(offset, data[at:at + length]))
                at += length
        written, _ = _write_chunks(conn, source_id, rest)
        with _store.transaction(conn):
            _accept(conn, written)
            conn.execute("DELETE FROM copy_chunk WHERE id = ?", (chunk_id,))
            _forget_empty_source(conn, source_id)
        dropped += going
    return dropped


def drop_chunks(conn: sqlite3.Connection, source_id: int,
                chunks: int) -> bool:
    """Delete some chunks of a copy that nobody needs any more. False when
    there were none; the source goes with its last chunk."""
    with _atomic(conn):
        found = conn.execute(
            "SELECT id FROM copy_chunk WHERE source_id = ? LIMIT ?",
            (source_id, chunks)).fetchall()
        conn.executemany("DELETE FROM copy_chunk WHERE id = ?", found)
        _forget_empty_source(conn, source_id)
    return bool(found)


# --- carried conversations, progress and the allowance -------------------------

def carry_conversation(conn: sqlite3.Connection, provider: str, key: str,
                       metadata: dict, state: str,
                       reason: str | None) -> None:
    """Keep what a list shows of a conversation that cannot be read now."""
    with _atomic(conn):
        conn.execute(
            "INSERT OR REPLACE INTO carried_conversation VALUES (?, ?, ?, ?, ?)",
            (provider, key, json.dumps(metadata, ensure_ascii=False), state,
             reason))


def carried_conversations(conn: sqlite3.Connection,
                          provider: str) -> Iterator[CarriedConversation]:
    for key, metadata, state, reason in conn.execute(
            "SELECT key, metadata, state, reason FROM carried_conversation "
            "WHERE provider = ? ORDER BY key", (provider,)).fetchall():
        yield CarriedConversation(provider, key, json.loads(metadata), state,
                                  reason)


def drop_carried(conn: sqlite3.Connection, provider: str, key: str) -> None:
    with _atomic(conn):
        conn.execute("DELETE FROM carried_conversation "
                     "WHERE provider = ? AND key = ?", (provider, key))


def get_progress(conn: sqlite3.Connection, source_id: str,
                 provider: str) -> dict | None:
    row = conn.execute(
        "SELECT value FROM progress WHERE source_id = ? AND provider = ?",
        (source_id, provider)).fetchone()
    return None if row is None else json.loads(row[0])


def set_progress(conn: sqlite3.Connection, source_id: str, provider: str,
                 value: dict) -> None:
    with _atomic(conn):
        conn.execute("INSERT OR REPLACE INTO progress VALUES (?, ?, ?)",
                     (source_id, provider, json.dumps(value)))


_EPOCH = dt.datetime(1970, 1, 1, tzinfo=dt.timezone.utc)
#: How long it takes to save the whole credit up.
_CREDIT_US = (_budget.MAINTENANCE_CREDIT_BYTES * 60_000_000
              // _budget.MAINTENANCE_RATE_BYTES_PER_MINUTE)


def take_allowance(conn: sqlite3.Connection, now: dt.datetime,
                   wanted: int, *, written: bool = False) -> int:
    """Ask for ``wanted`` bytes of background writing; returns that, or 0.

    4 MiB a minute for all processes, and at most one minute saved up. Work
    starts while nothing is owed; what it takes beyond the balance is owed,
    and nothing starts until that is paid. What is ``written`` already is owed
    in any case.
    """
    now_us = (now - _EPOCH) // dt.timedelta(microseconds=1)
    with _atomic(conn):
        row = conn.execute(
            "SELECT balance_bytes, as_of_us FROM allowance").fetchone()
        balance, as_of_us = row or (_budget.MAINTENANCE_CREDIT_BYTES, now_us)
        # A clock that was set back pays nothing, and waiting for a time that
        # no work can have left would stop all of it.
        ahead = as_of_us - now_us > _CREDIT_US
        if ahead:
            as_of_us = now_us
        elapsed_us = max(0, now_us - as_of_us)
        balance = min(
            _budget.MAINTENANCE_CREDIT_BYTES,
            balance + _budget.MAINTENANCE_RATE_BYTES_PER_MINUTE * elapsed_us
            // 60_000_000)
        granted = wanted if written or balance >= 0 else 0
        if granted or ahead:
            conn.execute("INSERT OR REPLACE INTO allowance VALUES (1, ?, ?)",
                         (balance - granted, max(now_us, as_of_us)))
        return granted
