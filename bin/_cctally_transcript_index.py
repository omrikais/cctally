"""Filling the transcript indexes, and keeping them filled.

The ingest reads the sources through their adapters, outside every lock, and
commits in batches. One batch may hold many small files or a part of a large
one; it is one transaction and so one search segment. Under the provider's lock
it checks again that each file and each cursor are what it read from, commits
the accounts to the kept store, and then the rows with their cursor.

A batch never derives anything. It marks each conversation that got a record,
and `derive_conversations` clears the mark once per pass, however many files
and batches a conversation spans. The derivation reads metadata and stored
facts only, never a transcript.
"""
from __future__ import annotations

import contextlib
import dataclasses
import fcntl
import hashlib
import json
import os
import sqlite3
import time
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Sequence

import _cctally_core
import _lib_codex_conversation as _codex
import _lib_codex_rollout_container as _rc
import _lib_conversation_query as _query
import _lib_pricing
import _lib_transcript_kept as _kept
import _lib_transcript_sources as _sources
import _lib_transcript_store as _store
import _lib_wal_checkpoint as _checkpoint
from _lib_accounts import UNATTRIBUTED
from _lib_transcript_sources import BatchLimits, SourceRef, SourceUnavailable
from _lib_transcript_store import FileCursor, IndexRef, RecordRow

#: Raise it whenever the derivation gives another value for the same Claude
#: records. A Codex conversation has no such version: it needs a new
#: `_lib_transcript_store.INDEX_EPOCH`.
DERIVATION_VERSION = 1

_READ_STEP_BYTES = 4 * 1024 * 1024
#: What a record takes beside its text, for the estimate of a batch's writes.
_ROW_BYTES = 700
#: Records of a replaced file that one transaction removes.
_REMOVE_STEP = 5000
#: How long a commit tries again while a reader has the file.
_COMMIT_PATIENCE_SECONDS = 60.0
#: The archive compresses and reads back a whole batch before it is indexed.
_ARCHIVE_INPUT_BYTES = 16 * 1024 * 1024
#: One transaction derives conversations until this much time has passed.
_DERIVE_SECONDS = 1.0
#: More changed accounting rows than this derive every conversation once.
_ACCOUNTING_DELTA_LIMIT = 100_000


#: Test seam: called with the name of a point that a stop may fall on.
_reached: Callable[[str], None] = lambda point: None


# --- the index and its lock --------------------------------------------------

class AccountingDamaged(Exception):
    """SQLite calls cache.db broken. That says nothing about an index."""


@contextlib.contextmanager
def _accounting_read() -> Iterator[None]:
    try:
        yield
    except sqlite3.DatabaseError as exc:
        if _store.is_damaged(exc):
            raise AccountingDamaged(str(exc)) from exc
        raise


class _AccountingCursor(sqlite3.Cursor):
    def execute(self, *args):
        with _accounting_read():
            return super().execute(*args)

    def fetchone(self):
        with _accounting_read():
            return super().fetchone()

    def fetchall(self):
        with _accounting_read():
            return super().fetchall()

    def __next__(self):
        with _accounting_read():
            return super().__next__()


class _AccountingConnection(sqlite3.Connection):
    def cursor(self, factory=_AccountingCursor):
        return super().cursor(factory)

    def execute(self, *args):
        return self.cursor().execute(*args)


class Index:
    """An index that is open for writing, with what its ingest needs.

    ``accounting`` is a connection of its own with cache.db attached read-only
    as ``cache_db``, so that no lock on cache.db is held while the index is
    written. Without a cache.db it has nothing attached.
    """

    def __init__(self, ref: IndexRef, conn: sqlite3.Connection):
        self.ref = ref
        self.conn = conn
        self.provider = ref.provider
        #: Opened as the index in service. Once another one is, writing here
        #: serves nobody.
        self.serving = False
        #: None while the archive is off, else how far each file had been read
        #: before this fill: what is older is copied by the archive's own work.
        self.archive: dict[str, int] | None = None
        #: What batches shrink by while commits are slow.
        self.scale = 1.0
        self.commits = 0
        #: Whether this fill merges search segments after each batch now.
        self.merging = False
        #: What the stores of older versions say about accounts; False until
        #: somebody asked for it, None when there is nothing to ask.
        self.old: Any = False
        self._accounting: sqlite3.Connection | None = None
        self._has_accounting = False
        self._armed = False

    @classmethod
    def open(cls, ref: IndexRef) -> "Index":
        conn = _store.open_index(ref, mode="rw")
        if _store.tokenizer_behaviour() is None and _store.has_search(conn):
            conn.close()
            raise _store.TranscriptStoreState(
                "no_fts5", "SQLite here cannot add to its search")
        return cls(ref, conn)

    @property
    def accounting(self) -> sqlite3.Connection:
        if self._accounting is None:
            conn = sqlite3.connect(":memory:", isolation_level=None, uri=True,
                                   factory=_AccountingConnection)
            try:
                conn.execute("PRAGMA busy_timeout = 5000")
                path = Path(_cctally_core.CACHE_DB_PATH)
                if path.exists():
                    conn.execute("ATTACH DATABASE ? AS cache_db",
                                 (path.resolve().as_uri() + "?mode=ro",))
                    self._has_accounting = True
            except BaseException:
                conn.close()
                raise
            self._accounting = conn
        return self._accounting

    @property
    def has_accounting(self) -> bool:
        return self.accounting is not None and self._has_accounting

    def keep_log(self) -> None:
        """Let this process checkpoint the log when it is due, instead of
        SQLite at every close. Its files stay beside the index from now on:
        made anew and deleted by every look, they cost writes for nothing."""
        if not self._armed:
            _checkpoint.arm(self.conn)
            self._armed = True

    def committed(self) -> None:
        """Account for a commit. The caller holds the provider's lock."""
        self.keep_log()
        _checkpoint.after_commit(self.conn)

    def old_accounts(self, kept: sqlite3.Connection):
        """The old stores that this provider has yet to take over, None for
        none. A dashboard request leaves them to the owner."""
        if self.old is False:
            import _cctally_transcript_migration as migration
            self.old = None
            if _cctally_core.current_request_ingest(
                    "sync_transcripts") is None:
                migration.note_sources(kept)
                sources = migration.outstanding(kept, self.provider)
                if sources:
                    self.old = migration.OldAccounts(sources)
        return self.old

    def forget_old(self) -> None:
        """Ask again which old stores are left."""
        if self.old:
            self.old.close()
        self.old = False

    def close(self) -> None:
        self.forget_old()
        self.conn.close()
        if self._accounting is not None:
            self._accounting.close()
            self._accounting = None

    def __enter__(self) -> "Index":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()


#: The longest time this process held each lock: "maintenance" (exclusive),
#: "claude", "codex".
longest_hold: dict[str, float] = {}


def note_hold(name: str, since: float) -> None:
    longest_hold[name] = max(longest_hold.get(name, 0.0),
                             time.monotonic() - since)


class ProviderLock:
    """The provider's conversation lock. Releasing it twice is harmless."""

    def __init__(self, provider: str, timeout: float | None = None):
        self._provider = provider
        self._path = (_cctally_core.CONVERSATIONS_LOCK_PATH
                      if provider == "claude"
                      else _cctally_core.CONVERSATIONS_LOCK_CODEX_PATH)
        self._timeout = timeout
        self._file = None

    def acquire(self) -> bool:
        import _cctally_cache
        if self._file is not None:
            return True
        handle = open(self._path, "a")
        if not _cctally_cache._acquire_cache_flock(
                handle, timeout=self._timeout):
            handle.close()
            return False
        self._file = handle
        self._since = time.monotonic()
        return True

    def release(self) -> None:
        if self._file is not None:
            note_hold(self._provider, self._since)
            fcntl.flock(self._file, fcntl.LOCK_UN)
            self._file.close()
            self._file = None


@contextlib.contextmanager
def maintenance_kept_away(timeout: float | None) -> Iterator[bool]:
    """Hold the maintenance lock shared, so that no index is published or
    retired between finding a file and opening it. Yields whether it is held.
    """
    until = time.monotonic() + (timeout or 0)
    with open(_cctally_core.CONVERSATIONS_LOCK_MAINTENANCE_PATH, "a") as handle:
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                if time.monotonic() >= until:
                    yield False
                    return
                time.sleep(0.05)
                continue
            yield True
            return


def _open_serving(provider: str, lock: ProviderLock,
                  timeout: float | None) -> Index | None:
    """The index in service, or the provider's first one. None while somebody
    else has the locks."""
    with maintenance_kept_away(timeout) as held:
        if not held:
            return None
        ref = _store.serving_index(provider)
        if ref is None:
            if not lock.acquire():
                return None
            try:
                ref = _store.serving_index(provider) or _store.create_index(
                    provider, reason="first", accounting_mark=None)
            finally:
                lock.release()
        index = Index.open(ref)
        index.serving = True
        return index


# --- the ingest --------------------------------------------------------------

@dataclasses.dataclass
class BatchResult:
    """One committed batch, or why there was none.

    ``finished``: files read to their end. ``summarized``: old files that were
    read for their times and conversations only. ``failed``: files whose error
    is stored with them. ``waiting``: files that accounting has to read first.
    ``superseded``: files that changed, or that another process read on, since
    they were read here; a later pass finds them again. ``contended``: the
    lock, or room in the log, was not to be had, and the ingest ended. ``torn``:
    the login could not be read whole, so nothing was written.
    """
    records: int = 0
    text_bytes: int = 0
    seconds: float = 0.0
    lines_seen: int = 0
    lines_malformed: int = 0
    finished: list[str] = dataclasses.field(default_factory=list)
    summarized: list[str] = dataclasses.field(default_factory=list)
    restarted: list[str] = dataclasses.field(default_factory=list)
    failed: dict[str, str] = dataclasses.field(default_factory=dict)
    waiting: list[str] = dataclasses.field(default_factory=list)
    superseded: list[str] = dataclasses.field(default_factory=list)
    contended: bool = False
    torn: bool = False
    #: What a merge of search segments after it wrote.
    merged_bytes: int = 0


@dataclasses.dataclass
class _Part:
    """Some records of one file, ready to be written."""
    source: SourceRef
    #: The cursor that the records follow; None for a file nobody read yet.
    before: FileCursor | None
    after: FileCursor
    rows: list[RecordRow]
    titles: list[Any]
    turn_facts: list[Any]
    spans: list[_kept.AccountSpan]
    threads: list[tuple[Any, str | None]]
    late_turn: tuple[int, str] | None
    restarted: bool
    text_bytes: int
    lines_seen: int
    lines_malformed: int
    #: The original lines, while the archive is on.
    raw: list[Any]
    #: What an old store says about single records: arguments of
    #: `_cctally_transcript_migration.keep_evidence`.
    evidence: list[tuple] = dataclasses.field(default_factory=list)

    @property
    def start(self) -> int:
        """Where the records of this part begin."""
        return (self.before.committed_offset
                if self.before is not None and not self.restarted else 0)


class _AccountingPending(Exception):
    """The accounting pass has to decide this file's account first."""


def ingest_file(index: Index, kept: sqlite3.Connection, source: SourceRef, *,
                limits: BatchLimits = BatchLimits(), lock: _store.BatchLock,
                stop: Callable[[], bool] | None = None,
                ) -> Iterator[BatchResult]:
    """Read one source to its end, batch by batch."""
    return ingest_files(index, kept, [source], limits=limits, lock=lock,
                        stop=stop)


def ingest_files(index: Index, kept: sqlite3.Connection,
                 sources: Iterable[SourceRef], *,
                 limits: BatchLimits = BatchLimits(), lock: _store.BatchLock,
                 stop: Callable[[], bool] | None = None,
                 adapter: Any = None) -> Iterator[BatchResult]:
    """Read sources to their ends. Small ones share a batch.

    After ``stop`` the batch at hand is still committed: its cursors make it
    whole. An ``adapter`` that is given is closed too.
    """
    reader = adapter or adapter_for(index.provider, kept)
    accounts = accounts_for(index, kept)
    if accounts is None:
        # Undecided is not "no account": nothing may be written yet.
        yield BatchResult(torn=True)
        return
    if index.archive is not None:
        limits = dataclasses.replace(limits, input_bytes=min(
            limits.input_bytes, _ARCHIVE_INPUT_BYTES))
    waiting = _Pending()
    still_failing: dict[str, str] = {}
    try:
        for source in sources:
            if stop is not None and stop():
                break
            error = _failed_before(index, source)
            if error is not None:
                still_failing[source.path] = error
                continue
            try:
                for part in _parts(index, reader, accounts, source, limits):
                    waiting.add(part)
                    if waiting.full(limits, index.scale):
                        result = _commit(index, kept, waiting, limits, lock)
                        waiting = _Pending()
                        yield result
                        if result.contended:
                            return
                        if (source.path in result.superseded
                                or source.path in result.failed):
                            break
                    if stop is not None and stop():
                        break
            except _AccountingPending:
                waiting.waiting.append(source.path)
            except SourceUnavailable as exc:
                waiting.failed[source] = f"{exc.state}: {exc.reason}"
            except (ValueError, TypeError, KeyError, AttributeError,
                    RecursionError) as exc:
                # A record that a parser cannot take must not hold back the
                # other files.
                waiting.failed[source] = f"{_UNREADABLE}{type(exc).__name__}"
        if waiting:
            yield _commit(index, kept, waiting, limits, lock)
        if still_failing:
            yield BatchResult(failed=still_failing)
    finally:
        reader.close()


def adapter_for(provider: str, kept: sqlite3.Connection):
    return _sources.adapter(
        provider, kept_unit=lambda: contextlib.nullcontext(kept))


def accounts_for(index: Index, kept: sqlite3.Connection):
    """Who decides the accounts of this pass; None while the login is being
    written."""
    if index.provider != "claude":
        return _CodexAccounts(index)
    import _cctally_transcript_migration as migration
    login = _cctally_core._resolve_active_claude_identity()
    if login.get("status") == "torn":
        return None
    try:
        return _ClaudeAccounts(index, kept, login["account_key"],
                               index.old_accounts(kept))
    except migration.CutoverPending:
        return None


class _Pending:
    """What the next commit will write."""

    def __init__(self):
        self.parts: list[_Part] = []
        self.failed: dict[SourceRef, str] = {}
        self.waiting: list[str] = []
        self.text_bytes = self.input_bytes = self.records = 0

    def __bool__(self) -> bool:
        return bool(self.parts or self.failed or self.waiting)

    def add(self, part: _Part) -> None:
        self.parts.append(part)
        self.text_bytes += part.text_bytes
        self.records += len(part.rows)
        self.input_bytes += part.after.committed_offset - part.start

    def full(self, limits: BatchLimits, scale: float) -> bool:
        return (self.text_bytes >= limits.text_bytes * scale
                or self.input_bytes >= limits.input_bytes * scale
                or (limits.records is not None
                    and self.records >= limits.records))


def _known_cursor(conn: sqlite3.Connection,
                  source: SourceRef) -> FileCursor | None:
    known = _sources.known_sources(conn, source.provider, [source.path])
    found = known.get((source.path, source.kept_source))
    return found[1].cursor if found else None


def _parts(index: Index, reader, accounts, source: SourceRef,
           limits: BatchLimits) -> Iterator[_Part]:
    cursor = _known_cursor(index.conn, source)
    accounts.start(source)
    state = reader.resume(source, cursor.resume if cursor else None)
    newest = cursor.newest_utc if cursor else None
    reading = cursor
    if cursor is None or cursor.incarnation is None:
        incarnation = accounts.incarnation(reader)
        if incarnation is not None:
            reading = FileCursor(source.path, container=source.container,
                                 incarnation=incarnation)
    while True:
        room = max(1, int(limits.input_bytes * index.scale))
        batch = reader.read_records(source, reading, dataclasses.replace(
            limits, input_bytes=min(_READ_STEP_BYTES, room)))
        if batch.restarted:
            state, newest = reader.resume(source, None), None
        seen = state.lines_seen, state.lines_malformed
        parsed, state = reader.parse(batch.records, state)
        start = cursor.committed_offset if cursor and not batch.restarted else 0
        rows, spans = accounts.resolve(batch, parsed, start)
        for row in rows:
            if row.timestamp_utc and (newest is None
                                      or row.timestamp_utc > newest):
                newest = row.timestamp_utc
        after = dataclasses.replace(batch.cursor, resume=state.dump(),
                                    newest_utc=newest)
        yield _Part(
            source, cursor, after, rows,
            titles=[one.title for one in parsed if one.title is not None],
            turn_facts=[fact for one in parsed for fact in one.turn_facts],
            spans=spans,
            threads=[(one.thread, account) for one, account in zip(
                parsed, (row.account_key for row in rows))
                if one.thread is not None] if source.provider == "codex"
            else [],
            late_turn=state.late_turn, restarted=batch.restarted,
            text_bytes=sum(len(row.text) + len(row.search_tool)
                           + len(row.search_thinking) for row in rows),
            lines_seen=state.lines_seen - seen[0],
            lines_malformed=state.lines_malformed - seen[1],
            raw=batch.records if index.archive is not None
            and not source.kept_source else [],
            evidence=accounts.evidence(after))
        cursor = reading = after
        if batch.end_reached:
            return


# --- accounts ----------------------------------------------------------------

class _ClaudeAccounts:
    """A record's account: what the kept store says about its place, else the
    account of the login that wrote it, which is then kept for good. Before
    that login an old store is asked, which may have seen the record."""

    def __init__(self, index: Index, kept: sqlite3.Connection, login: str,
                 old=None):
        import _cctally_cache
        import _lib_accounts
        self._kept = kept
        self._fresh = _cctally_cache._ConversationFreshAccount(
            index.accounting,
            login if login != _lib_accounts.UNATTRIBUTED else None)
        self._old = old
        self._found: list[_kept.ExactAccount] = []

    def start(self, source: SourceRef) -> None:
        self._source = source
        self._found = []
        if self._old is not None and not source.kept_source:
            self._old.start(source)

    def evidence(self, after: FileCursor) -> list[tuple]:
        """What to keep with the records that were resolved last."""
        if self._old is None or self._source.kept_source:
            return []
        found = [(after.incarnation, self._found, 0, None)
                 ] if self._found else []
        self._found = []
        return found + (self._old.left_over(after.incarnation)
                        if after.at_end else [])

    def incarnation(self, reader) -> str | None:
        """The incarnation that the kept accounts of this file belong to, for
        an index that has yet to read it."""
        if self._source.kept_source:
            return None
        return reader.recognize(self._source, _kept.known_incarnations(
            self._kept, self._source.path))

    def resolve(self, batch, parsed, start) -> tuple[list[RecordRow], list]:
        """The rows with their accounts, and the spans to keep. The lines
        between two new records belong to the span before them, so that one
        login gives one span."""
        incarnation = batch.cursor.incarnation
        data = {record.offset: record.data for record in batch.records}
        rows, owners = [], []
        for one in parsed:
            if one.row is None:
                continue
            if self._source.container == _sources.OLD_ROWS:
                rows.append(one.row)
                continue
            answer = _kept.account_at(self._kept, incarnation, one.offset,
                                      one.digest)
            decided = answer.kind != "new"
            if (self._old is not None and answer.kind in ("new", "unknown")
                    and not self._source.kept_source):
                before = self._old.answer(one)
                if before is not None and before.kind != answer.kind:
                    answer = before
                    if decided:
                        # Its place counts as seen, so a range cannot say it.
                        self._found.append(_kept.ExactAccount(
                            one.offset, one.digest, answer.kind,
                            answer.account_key, answer.cause))
            if not decided and not self._source.kept_source:
                if answer.kind == "new":
                    answer = _kept.AccountAnswer(
                        "recorded", self._fresh.resolver(
                            one.message, data[one.offset],
                            self._source.path)())
                if not owners:
                    owners.append((start, answer))
                elif owners[-1][1] != answer:
                    owners.append((one.offset, answer))
            else:
                start = one.offset + one.length
            rows.append(dataclasses.replace(
                one.row, account_key=answer.account_key))
        ends = [begin for begin, _ in owners[1:]]
        ends.append(batch.cursor.committed_offset)
        return rows, [_kept.AccountSpan(begin, end, *dataclasses.astuple(one))
                      for (begin, one), end in zip(owners, ends)]


class _CodexAccounts:
    """A record's account: the range that accounting decided for its place, or
    today's login for bytes that accounting will decide in the same way."""

    def __init__(self, index: Index):
        self._index = index

    def start(self, source: SourceRef) -> None:
        import _cctally_cache as cache
        import _lib_snapshot_cache
        from _lib_source_identity import codex_file_key

        self._source = source
        self._ranges: list[tuple[int, str | None]] = []
        self._undecided: int | None = None
        self._login = None
        if (not self._index.has_accounting
                or source.container == _sources.OLD_ROWS):
            return
        conn = self._index.accounting
        identity = codex_file_key(source.source_root_key,
                                  source.identity_path or source.path)
        first_sight = (source.container == _rc.PLAIN
                       and source.location != _rc.ARCHIVE)
        # One snapshot: ranges and a cursor from two would give new bytes the
        # previous account.
        with _lib_snapshot_cache.one_read_snapshot(conn):
            row = conn.execute(
                "SELECT incarnation FROM cache_db.codex_file_incarnations "
                "WHERE file_identity = ?", (identity,)).fetchone()
            self._ranges = [(int(start), account) for start, account in
                            conn.execute(
                "SELECT from_offset, account_key "
                "FROM cache_db.codex_file_accounts WHERE file_identity = ? "
                "AND incarnation = ? ORDER BY from_offset",
                (identity, int(row[0]) if row else 1))]
            self._undecided = cache._codex_undecided_from(
                conn, source.path, source.source_root_key, self._ranges,
                first_sight=first_sight)
            if source.kept_source:
                # Today's login did not write a kept record.
                self._undecided = None
            known = conn.execute(
                "SELECT 1 FROM cache_db.codex_session_files WHERE path = ?",
                (source.path,)).fetchone()
        if (not first_sight and not source.kept_source and not self._ranges
                and known is None):
            # Accounting decides when it reads the file. One that it cannot
            # read never gets a decision, and holds nothing else back.
            _sources.check_readable(source)
            # Today's login says nothing about an archived rollout.
            raise _AccountingPending()

    @staticmethod
    def incarnation(_reader) -> None:
        """Codex accounts are addressed by accounting's own incarnations."""

    @staticmethod
    def evidence(_after) -> list[tuple]:
        """They stay in cache.db, which no store of transcripts replaces."""
        return []

    def resolve(self, batch, parsed, start) -> tuple[list[RecordRow], list]:
        import _cctally_cache as cache
        if self._source.container == _sources.OLD_ROWS:
            # The account that its row had: an offset of today says nothing.
            return [one.row for one in parsed], []
        rows = []
        for one in parsed:
            covered, account = cache.codex_account_for_offset(
                self._ranges, one.offset)
            if self._undecided is not None and one.offset >= self._undecided:
                if self._login is None:
                    self._login = cache._resolve_codex_account_for_root(
                        Path(self._source.home))
                if self._login.status != "torn":
                    account = self._login.account_key
            rows.append(dataclasses.replace(one.row, account_key=account))
        return rows, []


# --- one commit --------------------------------------------------------------

def _commit(index: Index, kept: sqlite3.Connection, pending: _Pending,
            limits: BatchLimits, lock: _store.BatchLock) -> BatchResult:
    """Commit what is pending. While a reader keeps the file from being
    written, the lock is given back between the attempts."""
    until = time.monotonic() + _COMMIT_PATIENCE_SECONDS
    while True:
        result = BatchResult(waiting=list(pending.waiting))
        try:
            _commit_once(index, kept, pending, lock, result)
            break
        except sqlite3.OperationalError as exc:
            if not _store.waits_for_owner(exc):
                raise
            if time.monotonic() >= until:
                return BatchResult(contended=True)
        time.sleep(0.1)
    if result.seconds > limits.seconds:
        index.scale = max(index.scale / 2, 1 / 32)
    elif result.seconds < limits.seconds / 2:
        index.scale = min(index.scale * 2, 1.0)
    return result


def _commit_once(index: Index, kept: sqlite3.Connection, pending: _Pending,
                 lock: _store.BatchLock, result: BatchResult) -> None:
    if not lock.acquire():
        result.contended = True
        return
    try:
        if index.serving and (_store.read_pointer() or {}).get(
                index.provider, index.ref.generation) != index.ref.generation:
            result.contended = True
            return
        index.committed()
        estimate = 2 * pending.text_bytes + _ROW_BYTES * pending.records
        if not _store.admit_batch(index.conn, index.ref, estimate, lock):
            result.contended = True
            return
        started = time.monotonic()
        files: dict[tuple, list[_Part]] = {}
        for part in pending.parts:
            files.setdefault((part.source.path, part.source.kept_source),
                             []).append(part)
        current = _current(index, files.values(), result)
        ready, cleared = [], False
        for parts in current:
            if _has_old_records(index, parts[0]):
                cleared = True
                if not _clear_replaced(index, parts[0], lock):
                    # A later pass goes on clearing it.
                    result.superseded.append(parts[0].source.path)
                    if not lock.acquire():
                        result.contended = True
                        return
                    continue
            ready.append(parts)
        if cleared:
            # The lock was free in between.
            ready = _current(index, ready, result)
            started = time.monotonic()
        _write(index, kept, ready, result)
        for source, error in pending.failed.items():
            _note_failure(index, source, error)
            result.failed[source.path] = error
        result.seconds = time.monotonic() - started
        index.commits += 1
        index.committed()
        if not index.serving:
            result.merged_bytes = _merge_while_filling(index)
        # At the first one too: a visit opens the index for a few only.
        elif index.commits % 50 == 1 and (
                _store.segment_count(index.conn) >= _store.SEGMENT_LIMIT):
            with _store.transaction(index.conn):
                _store.merge_step(index.conn)
            result.merged_bytes = _store.MERGE_PAGES * index.conn.execute(
                "PRAGMA page_size").fetchone()[0]
    finally:
        lock.release()
    _reached("batch")


def _merge_while_filling(index: Index) -> int:
    """Keep the search segments of a fill few, with one step after a batch at
    most. Returns what it wrote, in bytes."""
    index.merging = _store.segment_count(index.conn) >= (
        _store.FILL_SEGMENTS_LEFT if index.merging else _store.FILL_SEGMENTS)
    if not index.merging:
        return 0
    written = merge_segments(index)
    index.merging = written != 0
    return written or 0


def merge_segments(index: Index) -> int | None:
    """Merge search segments of an index that is being filled for one step.
    The caller holds the provider's lock. Returns about how many bytes that
    wrote, 0 when there was nothing to merge, and None while a reader keeps
    the file from being written."""
    try:
        with _store.transaction(index.conn):
            merged = _store.merge_step(index.conn, _store.FILL_MERGE_PAGES)
    except sqlite3.OperationalError as exc:
        if not _store.waits_for_owner(exc):
            raise
        return None
    index.committed()
    return merged * _store.FILL_MERGE_PAGES * index.conn.execute(
        "PRAGMA page_size").fetchone()[0]


def _current(index: Index, files: Iterable[list[_Part]],
             result: BatchResult) -> list[list[_Part]]:
    current = []
    for parts in files:
        if _still_current(index, parts):
            current.append(parts)
        else:
            result.superseded.append(parts[0].source.path)
    return current


def _still_current(index: Index, parts: list[_Part]) -> bool:
    """Whether the file and its cursor are what these parts were read from."""
    part = parts[0]
    if not index.ref.path.exists():
        return False
    known = _known_cursor(index.conn, part.source)
    if (known is None) != (part.before is None):
        return False
    if known is not None and (
            known.committed_offset, known.incarnation) != (
            part.before.committed_offset, part.before.incarnation):
        return False
    if part.source.kept_source:
        return True
    try:
        st = os.lstat(part.source.place)
    except OSError:
        return False
    after = parts[-1].after
    if st.st_ino != after.inode or st.st_dev != after.device:
        return False
    if st.st_size == after.size_bytes:
        return st.st_mtime_ns == after.mtime_ns
    return part.source.container == _rc.PLAIN and (
        st.st_size > after.size_bytes)


def _write(index: Index, kept: sqlite3.Connection,
           files: list[list[_Part]], result: BatchResult) -> None:
    """Commit these files together; when one of them cannot be stored, each
    one alone, so that only that one fails."""
    if not files:
        return
    try:
        _capture(index, kept, files)
        if index.provider == "claude":
            # One commit for all files: each one is written through to disk.
            with _store.transaction(kept):
                for part in (part for parts in files for part in parts):
                    keep_accounts(kept, part)
        _reached("kept")
        with _store.transaction(index.conn):
            for parts in files:
                for part in parts:
                    _write_part(index.conn, part)
    except (sqlite3.IntegrityError, sqlite3.InterfaceError,
            sqlite3.ProgrammingError, ValueError, TypeError,
            OverflowError) as exc:
        if len(files) > 1:
            for parts in files:
                _write(index, kept, [parts], result)
            return
        source = files[0][0].source
        error = f"{_UNSTORABLE}{type(exc).__name__}"
        _note_failure(index, source, error)
        result.failed[source.path] = error
        return
    for parts in files:
        for part in parts:
            result.records += len(part.rows)
            result.text_bytes += part.text_bytes
            result.lines_seen += part.lines_seen
            result.lines_malformed += part.lines_malformed
        if parts[0].restarted:
            result.restarted.append(parts[0].source.path)
        if parts[-1].after.at_end:
            result.finished.append(parts[-1].source.path)


def keep_accounts(kept: sqlite3.Connection, part: _Part) -> None:
    """Keep the accounts of a part. A copy only shows what its original had:
    its own place says nothing about where the original stands."""
    if not part.source.kept_source:
        import _cctally_transcript_migration as migration
        _kept.extend_ranges(kept, part.after.incarnation, part.spans,
                            part.after.committed_offset, part.after)
        for one in part.evidence:
            migration.keep_evidence(kept, *one)


def archive_key(incarnation: str) -> str:
    """Where the kept store counts how far an original is archived."""
    return f"archive:{incarnation}"


def archive_source(source: SourceRef, incarnation: str) -> _kept.KeptSource:
    return _kept.KeptSource(
        source.provider, source.path, incarnation, "raw", "archive",
        source_root_key=source.source_root_key,
        identity_path=source.identity_path)


def _capture(index: Index, kept: sqlite3.Connection,
             files: list[list[_Part]]) -> None:
    """Copy new records to the archive before the index knows them."""
    if index.archive is None:
        return
    for part in (part for parts in files for part in parts):
        floor = index.archive.get(part.source.path, 0)
        records = [_kept.KeptRecord(record.offset, record.data)
                   for record in part.raw if record.offset >= floor]
        if not records:
            continue
        incarnation = part.after.incarnation
        _kept.put_copy(kept, archive_source(part.source, incarnation), records)
        key = archive_key(incarnation)
        done = (_kept.get_progress(kept, key, index.provider) or {}).get(
            "offset", 0)
        if max(part.start, floor) <= done < part.after.committed_offset:
            _kept.set_progress(kept, key, index.provider,
                               {"offset": part.after.committed_offset})


def _write_part(conn: sqlite3.Connection, part: _Part) -> None:
    file_id = _store.register_file(conn, part.after)
    _store.add_records(conn, file_id, part.rows, part.after)
    if part.late_turn is not None:
        start, turn = part.late_turn
        first = part.rows[0].offset if part.rows else start
        _claim_turn(conn, file_id, start, first, turn)
    if part.turn_facts:
        keys = {row.offset: row.conversation_key for row in part.rows}
        numbers = _store._Numbers(conn)
        conn.executemany(
            "INSERT INTO turn VALUES (?, ?, ?, ?, ?, ?, ?)",
            [(file_id, fact.offset, fact.fact,
              _store.conversation_id(conn, keys[fact.offset])
              if keys[fact.offset] is not None else None,
              numbers.word(_sources.storable(fact.turn_id)), fact.number,
              fact.value)
             for fact in part.turn_facts])
    for title in part.titles:
        # The conversation may have no message yet; it waits for its title.
        number = _store.conversation_id(
            conn, _sources.storable(title.session_id))
        conn.execute(
            "INSERT INTO file_title VALUES (?, ?, ?, ?) "
            "ON CONFLICT (conversation_id, file_id) DO UPDATE SET "
            "ai_title = excluded.ai_title, "
            "byte_offset = excluded.byte_offset",
            (number, file_id, _sources.storable(title.ai_title),
             title.byte_offset))
        conn.execute("UPDATE conversation SET derive_pending = 1 "
                     "WHERE id = ? AND derive_pending = 0", (number,))
    add_scrub(conn, scrub_names(part))


def _claim_turn(conn: sqlite3.Connection, file_id: int, start: int, end: int,
                turn: str) -> None:
    """Give the records before a late anchor their turn, one row at a time."""
    number = _store.word_number(conn, turn)
    records = conn.execute(
        "SELECT id FROM record WHERE file_id = ? AND offset BETWEEN ? AND ? "
        "AND turn_no IS NULL", (file_id, start, end - 1)).fetchall()
    conn.executemany("UPDATE record SET turn_no = ? WHERE id = ?",
                     [(number, record_id) for record_id, in records])
    facts = conn.execute(
        "SELECT offset, fact FROM turn WHERE file_id = ? "
        "AND offset BETWEEN ? AND ? AND turn_no IS NULL AND fact <> 'anchor'",
        (file_id, start, end - 1)).fetchall()
    conn.executemany(
        "UPDATE turn SET turn_no = ? "
        "WHERE file_id = ? AND offset = ? AND fact = ?",
        [(number, file_id, *fact) for fact in facts])


def scrub_names(part: _Part) -> set[tuple]:
    """Every folder, root and account an anonymized export hides."""
    root = part.after.source_root_key
    if part.source.provider == "claude":
        return {("message", row.cwd, None, row.account_key, None)
                for row in part.rows if row.cwd}
    # A folder that is not text is noted as unknown, not under a new name.
    return {("session_meta", thread.cwd
             if _sources.storable(thread.cwd) is thread.cwd else None,
             thread.source_root_key or root, account, thread.conversation_key)
            for thread, account in part.threads}


def add_scrub(conn: sqlite3.Connection, names: set[tuple]) -> None:
    for origin, folder, root_key, account, key in sorted(names, key=repr):
        values = (origin, _store.word_number(conn, folder),
                  _store.word_number(conn, root_key),
                  _store.word_number(conn, account),
                  _store.conversation_id(conn, key) if key else None)
        if conn.execute(
                "SELECT 1 FROM scrub WHERE origin = ? AND dir_no IS ? "
                "AND source_root_no IS ? AND account_no IS ? "
                "AND conversation_id IS ?", values).fetchone() is None:
            conn.execute(
                "INSERT INTO scrub (origin, dir_no, source_root_no, "
                "account_no, conversation_id) VALUES (?, ?, ?, ?, ?)", values)


def _has_old_records(index: Index, part: _Part) -> bool:
    """Whether the index still holds records of what the file was before."""
    if part.before is None or not (
            part.restarted or part.before.committed_offset == 0):
        return False
    return part.restarted or index.conn.execute(
        "SELECT 1 FROM record WHERE file_id = (SELECT id FROM file "
        "WHERE path = ? AND kept_source = ?) LIMIT 1",
        (part.source.path, part.source.kept_source)).fetchone() is not None


def _clear_replaced(index: Index, part: _Part, lock: _store.BatchLock) -> bool:
    """Take the records of a replaced file out of view before its new ones
    come, and give the lock away between two steps. False when the file is no
    longer ours to clear, or the lock was not to be had again."""
    file_id = file_number(index.conn, part.source)
    begin_again = dataclasses.replace(
        part.before, committed_offset=0, incarnation=None, prefix_proof=None,
        resume=None, newest_utc=None, at_end=0, source_state="changed",
        unindexed=0)
    begin_clearing(index.conn, file_id, begin_again)
    part.before = begin_again
    while remove_step(index.conn, file_id, _REMOVE_STEP):
        index.committed()
        lock.release()
        if not lock.acquire():
            return False
        if (not index.ref.path.exists()
                or _known_cursor(index.conn, part.source) != begin_again):
            return False
    return True


def file_number(conn: sqlite3.Connection, source: SourceRef) -> int | None:
    row = conn.execute(
        "SELECT id FROM file WHERE path = ? AND kept_source = ?",
        (source.path, source.kept_source)).fetchone()
    return row and row[0]


def begin_clearing(conn: sqlite3.Connection, file_id: int,
                   cursor: FileCursor) -> None:
    """Give a file whose records go its new cursor first: a stop between two
    steps then leaves a file whose clearing goes on."""
    with _store.transaction(conn):
        _store.update_file(conn, file_id, cursor)
        for number, in conn.execute(
                "SELECT conversation_id FROM file_title WHERE file_id = ?",
                (file_id,)).fetchall():
            conn.execute("DELETE FROM file_title WHERE conversation_id = ? "
                         "AND file_id = ?", (number, file_id))
        for number, in conn.execute(
                "SELECT conversation_id FROM conversation_file "
                "WHERE file_id = ?", (file_id,)).fetchall():
            conn.execute(
                "UPDATE conversation SET derive_pending = 1 WHERE id = ? "
                "AND derive_pending = 0 AND hidden = 0", (number,))


def remove_step(conn: sqlite3.Connection, file_id: int, records: int, *,
                keep_file: bool = False) -> bool:
    """Remove some records of a file; False when there were none."""
    rows = conn.execute("SELECT id FROM record WHERE file_id = ? LIMIT ?",
                        (file_id, records)).fetchall()
    if rows:
        with _store.transaction(conn):
            _store.remove_records(conn, [row[0] for row in rows],
                                  keep_file=keep_file)
    return bool(rows)


# --- files that fail ----------------------------------------------------------

_UNREADABLE = "unreadable: "
_UNSTORABLE = "unstorable: "
_CODE: list[str] = []


def _code_identity() -> str:
    """The code that parses and stores a record: when it changes, a file that
    failed is worth another attempt."""
    if not _CODE:
        import _lib_conversation
        import _lib_jsonl
        digest = hashlib.sha256()
        for module in (_sources, _store, _kept, _codex, _rc, _lib_conversation,
                       _lib_jsonl):
            digest.update(Path(module.__file__).read_bytes())
        digest.update(Path(__file__).read_bytes())
        _CODE.append(digest.hexdigest()[:16])
    return _CODE[0]


def _failing_as(source: SourceRef) -> str | None:
    return source.signature and json.dumps(
        [*source.signature[1:], _code_identity()])


def _failed_before(index: Index, source: SourceRef) -> str | None:
    """The error of a file whose content this code could not take, while it
    still is that content. A file that could not be opened is tried again."""
    cursor = _known_cursor(index.conn, source)
    if (cursor is None or cursor.last_error is None
            or cursor.failed_as is None
            or cursor.failed_as != _failing_as(source)):
        return None
    return cursor.last_error


def _not_opened(index: Index, source: SourceRef) -> str | None:
    """The error of a file that could not be opened when it was last tried."""
    cursor = _known_cursor(index.conn, source)
    return (cursor.last_error if cursor is not None
            and cursor.failed_as is None else None)


def _note_failure(index: Index, source: SourceRef, error: str, *,
                  unindexed: int = 0) -> None:
    """Store a file's error with it. Its cursor stays, so the next attempt
    goes on from there."""
    conn = index.conn
    known = _known_cursor(conn, source)
    failed_as = (_failing_as(source)
                 if error.startswith((_UNREADABLE, _UNSTORABLE)) else None)
    if known is not None and (
            known.last_error, known.failed_as) == (error, failed_as):
        return
    cursor = dataclasses.replace(known or FileCursor(
        source.path, source_root_key=source.source_root_key,
        kept_source=source.kept_source, container=source.container,
        container_path=source.container_path, unindexed=unindexed),
        last_error=error, failed_as=failed_as)
    with _store.transaction(conn):
        _store.update_file(conn, _store.register_file(conn, cursor), cursor)


# --- derivation --------------------------------------------------------------

def outstanding(conn: sqlite3.Connection) -> list[str]:
    """The conversations that wait for their derivation, newest first."""
    return [key for key, in conn.execute(
        "SELECT key FROM conversation WHERE derive_pending = 1 "
        "AND hidden = 0 ORDER BY id DESC")]


def derive_conversations(index: Index, keys: Iterable[str], *,
                         lock: _store.BatchLock | None = None) -> bool:
    """Derive these conversations again and clear their marks. The caller holds
    the provider's lock. A ``lock`` that is given is released after every
    commit, for whoever waits; False: it could not be taken again, and the rest
    stays for a later pass.

    A conversation that waited for its derivation gets a new render revision
    even when its values come out equal, because its records changed.
    """
    derive = (_derive_claude if index.provider == "claude"
              else _derive_codex)(index)
    keys = list(dict.fromkeys(keys))
    at = 0
    while at < len(keys):
        started = time.monotonic()
        with _store.transaction(index.conn):
            while at < len(keys):
                _derive_one(index.conn, derive, keys[at])
                at += 1
                if time.monotonic() - started > _DERIVE_SECONDS:
                    break
        index.committed()
        if lock is not None and at < len(keys):
            lock.release()
            if not lock.acquire():
                return False
    return True


#: The derived columns, in the order of a derivation's values.
_DERIVED = (
    "source_root_no", "parent_thread_id", "item_count", "started_utc",
    "last_activity_utc", "newest_record_utc", "project_key", "project_label",
    "cost_usd", "cache_rebuild_count", "compaction_count", "git_branch",
    "cwd", "models_json", "title", "required_revision", "ready_certificate_revision",
    "published_revision", "published_thread", "account_key")


def _derive_one(conn: sqlite3.Connection, derive, key: str) -> None:
    row = conn.execute(
        f"SELECT id, derive_pending, input_fingerprint, {', '.join(_DERIVED)} "
        "FROM conversation WHERE key = ? AND hidden = 0", (key,)).fetchone()
    if row is None:
        return
    number, pending, fingerprint, *stored = row
    values, new_fingerprint = derive(number, key, dict(zip(_DERIVED, stored)))
    values = [values.get(name, old) for name, old in zip(_DERIVED, stored)]
    if pending or values != stored:
        revision = (_store.get_meta(conn, "render_revision") or 0) + 1
        _store.set_meta(conn, "render_revision", revision)
        conn.execute(
            f"UPDATE conversation SET {', '.join(f'{n} = ?' for n in _DERIVED)}"
            ", derive_pending = 0, input_fingerprint = ?, render_revision = ? "
            "WHERE id = ?", (*values, new_fingerprint, revision, number))
    elif new_fingerprint != fingerprint:
        conn.execute("UPDATE conversation SET input_fingerprint = ? "
                     "WHERE id = ?", (new_fingerprint, number))


#: What a carried conversation keeps, beside its revisions, its files and the
#: title Claude Code gave it.
CARRIED = tuple(name for name in _DERIVED if name not in (
    "source_root_no", "required_revision", "ready_certificate_revision",
    "published_revision", "published_thread", "account_key"))


def carried_part(conn: sqlite3.Connection, number: int) -> dict | None:
    row = conn.execute("SELECT metadata FROM carried "
                       "WHERE conversation_id = ?", (number,)).fetchone()
    return row and json.loads(row[0])


def _with_carried(conn: sqlite3.Connection, number: int,
                  values: dict) -> dict:
    """These values, and what the list showed while more of the conversation
    could be read. A total never falls below that: which part of it the
    missing file had cannot be told from the rest."""
    old = carried_part(conn, number)
    if old is None:
        return values
    merged = dict(values)
    now = {name: values.get(name) for name in CARRIED}
    for name in ("item_count", "cost_usd", "cache_rebuild_count",
                 "compaction_count", "last_activity_utc",
                 "newest_record_utc"):
        merged[name] = max((value for value in (now[name], old.get(name))
                            if value is not None), default=now[name])
    earlier = bool(old.get("started_utc")) and (
        now["started_utc"] is None or old["started_utc"] < now["started_utc"])
    later = bool(old.get("last_activity_utc")) and (
        now["last_activity_utc"] is None
        or old["last_activity_utc"] > now["last_activity_utc"])
    for name, is_old in (("started_utc", earlier), ("title", earlier),
                         ("git_branch", later), ("cwd", later),
                         ("project_key", later),
                         ("project_label", later)):
        first, second = ((old.get(name), now[name]) if is_old
                         else (now[name], old.get(name)))
        merged[name] = second if first is None else first
    if now.get("models_json") or old.get("models_json"):
        merged["models_json"] = json.dumps(list(dict.fromkeys(
            json.loads(now["models_json"] or "[]")
            + json.loads(old.get("models_json") or "[]"))))
    # Whose the lost part was is not known.
    merged["account_key"] = None
    if merged.get("source_root_no") is None:
        merged["source_root_no"] = _store.word_number(
            conn, old.get("source_root"))
    if merged.get("parent_thread_id") is None:
        merged["parent_thread_id"] = old.get("parent_thread_id")
    return merged


def _by_time(row) -> tuple:
    """Record order: time, then place. No time comes first, as in SQL."""
    return (row.timestamp_utc is not None, row.timestamp_utc or "", row.path,
            row.offset)


@dataclasses.dataclass(slots=True)
class _ClaudeRow:
    timestamp_utc: str | None
    path: str
    offset: int
    uuid: Any
    kind: str
    model: str | None
    msg_id: str | None
    req_id: str | None
    cwd: str | None
    git_branch: str | None
    is_sidechain: int
    facts: str
    title: str
    account_key: str | None
    record_id: int


def _word(column: str) -> str:
    return f"(SELECT value FROM word WHERE id = {column})"


def claude_rows(conn: sqlite3.Connection, number: int,
                records: str = "r.conversation_id = ?") -> list[_ClaudeRow]:
    """The records of one Claude conversation in their order. ``records``
    replaces the condition that selects them."""
    rows = []
    for (record_id, stamp, path, offset, uuid, kind, model, msg_id, req_id,
         cwd, branch, sidechain, facts, account) in conn.execute(
            f"SELECT r.id, r.timestamp_utc, f.path, r.offset, r.uuid, "
            f"{_word('r.kind_no')}, {_word('r.model_no')}, r.msg_id, "
            f"r.req_id, {_word('r.cwd_no')}, {_word('r.git_branch_no')}, "
            f"r.is_sidechain, r.fold_facts, {_word('r.account_no')} "
            "FROM main.record r JOIN main.file f ON f.id = r.file_id "
            f"WHERE {records} AND f.unindexed = 0", (number,)):
        facts, _, title = (facts or "").partition("\t")
        rows.append(_ClaudeRow(stamp, path, offset, uuid, kind, model,
                               msg_id, req_id, cwd, branch, sidechain,
                               facts, title, account, record_id))
    rows.sort(key=_by_time)
    return rows


@dataclasses.dataclass
class ClaudeValues:
    """What the list shows of a conversation, derived from its records, and
    what of the accounting that rests on."""
    columns: dict
    entries: int
    sequence: int | None


def claude_values(rows: Sequence[_ClaudeRow],
                  accounting: sqlite3.Connection | None) -> ClaudeValues:
    """Derive one conversation's values from its records, which are in their
    order, and from the ``session_entries`` of this connection."""
    # The order of the sum decides its last bits.
    turns = dict.fromkeys(
        (row.msg_id, row.req_id) for row in sorted(rows, key=_uuid_order)
        if row.msg_id is not None and row.req_id is not None)
    accounts = {row.account_key for row in rows}
    costs = {} if accounting is None else _query._turn_cost_rows_for_keys(
        accounting, list(turns), accounts=accounts)
    cost, sequence = 0.0, None
    for turn in turns:
        if turn in costs:
            cost += costs[turn][0]
            if costs[turn][1] is not None:
                sequence = max(sequence or 0, costs[turn][1])
    accounts = {account or UNATTRIBUTED for account in accounts}

    folded = [(row.record_id, row.uuid, row.kind,
               "x" if "p" in row.facts else "", "c" in row.facts,
               row.model, row.msg_id, row.req_id, row.path)
              for row in rows]
    usage = {} if accounting is None else _query._turn_usage_map(
        accounting, _query._cache_failure_turn_keys(folded))
    rebuilds = _query._cache_failure_count_over_events(
        _query.fold_claude_cache_failure_events(
            folded, usage, is_compaction=lambda _text, flag: flag))

    stamps = [row.timestamp_utc for row in rows
              if row.timestamp_utc is not None]
    cwd = next((row.cwd for row in reversed(rows)
                if row.cwd is not None), None)
    models = _query._models_main_first(
        (row.model, row.path, row.is_sidechain) for row in rows)
    prompts = [row for row in rows if "h" in row.facts][:12]
    return ClaudeValues({
        "item_count": len(rows),
        "started_utc": min(stamps, default=None),
        "last_activity_utc": max(stamps, default=None),
        "newest_record_utc": max(stamps, default=None),
        "project_label": _query._project_label(cwd),
        "cost_usd": round(cost, 6),
        "cache_rebuild_count": rebuilds,
        "compaction_count": sum("c" in row.facts for row in rows),
        "git_branch": next((row.git_branch for row in reversed(rows)
                            if row.git_branch is not None), None),
        "cwd": cwd,
        "models_json": json.dumps(models) if models else None,
        "title": next((row.title for row in prompts if row.title), None),
        "account_key": accounts.pop() if len(accounts) == 1 else None,
    }, len(costs), sequence)


def _derive_claude(index: Index):
    import _cctally_cache as cache

    conn, accounting = index.conn, index.accounting
    epoch = _fingerprint_epoch(index)
    use_accounting = index.has_accounting
    may_price = _may_price(index)

    def derive(number: int, key: str, stored: dict) -> tuple[dict, str | None]:
        _derive_ai_title(conn, number, key)
        rows = claude_rows(conn, number)
        if not rows:
            return _with_carried(conn, number, {
                name: None for name in _DERIVED if name not in (
                    "cost_usd", "cache_rebuild_count", "compaction_count",
                    "required_revision", "published_revision")}), None
        derived = claude_values(rows, accounting if use_accounting else None)
        values = derived.columns
        if not may_price:
            # A newer process priced this index; its values stay. Without a
            # fingerprint that process derives the conversation again.
            for name in ("cost_usd", "cache_rebuild_count"):
                values[name] = stored[name]
            return _with_carried(conn, number, values), None
        values = _with_carried(conn, number, values)
        seal = cache._rollup_row_seal([
            values["item_count" if name == "msg_count" else name]
            for name in cache._ROLLUP_SEAL_COLUMNS])
        return values, epoch and cache._format_input_fingerprint(
            epoch, max(row.record_id for row in rows), derived.entries,
            derived.sequence, seal)

    return derive


def _uuid_order(row: _ClaudeRow) -> tuple:
    text = row.uuid.hex() if isinstance(row.uuid, bytes) else row.uuid
    return text is not None, text or "", row.path, row.offset


def _derive_ai_title(conn: sqlite3.Connection, number: int, key: str) -> None:
    """The last title of the file whose records are the newest. A title line
    has no time of its own."""
    row = conn.execute(
        "SELECT t.ai_title, t.file_id, t.byte_offset FROM file_title t "
        "JOIN file f ON f.id = t.file_id WHERE t.conversation_id = ? "
        "ORDER BY f.newest_utc DESC, f.path DESC LIMIT 1",
        (number,)).fetchone()
    if row is None:
        title = (carried_part(conn, number) or {}).get("ai_title")
        row = title and (title, None, 0)
    stored = conn.execute(
        "SELECT ai_title, file_id, byte_offset FROM conversation_ai_titles "
        "WHERE session_id = ?", (key,)).fetchone()
    if row == stored:
        return
    if row is None:
        conn.execute("DELETE FROM conversation_ai_titles WHERE session_id = ?",
                     (key,))
    elif stored is None:
        conn.execute("INSERT INTO conversation_ai_titles VALUES (?, ?, ?, ?)",
                     (key, *row))
    else:
        conn.execute(
            "UPDATE conversation_ai_titles SET ai_title = ?, file_id = ?, "
            "byte_offset = ? WHERE session_id = ?", (*row, key))


def _fingerprint_epoch(index: Index) -> str | None:
    """What a stored rollup row depends on beside its records and its costs:
    the derivation, the prices, this index and the accounting store."""
    if not index.has_accounting:
        return None
    try:
        ledgers = [sorted(map(str, index.accounting.execute(
            f"SELECT name, {column} FROM cache_db.{table}"))) for table, column
            in (("schema_migrations", "applied_at_utc"),
                ("schema_migrations_skipped", "skipped_at_utc"))]
        incarnation = index.accounting.execute(
            "SELECT value FROM cache_db.cache_meta "
            "WHERE key = 'cache_incarnation_id'").fetchone()
    except sqlite3.Error:
        return None
    if incarnation is None or not incarnation[0]:
        return None
    payload = json.dumps([
        DERIVATION_VERSION, _store.INDEX_EPOCH, index.ref.generation,
        str(_lib_pricing.PRICING_SNAPSHOT_DATE), ledgers, str(incarnation[0])])
    return hashlib.sha256(payload.encode()).hexdigest()[:32]


# --- Codex -------------------------------------------------------------------

@dataclasses.dataclass(slots=True)
class _CodexRow:
    """A message as pairing, folds and title see it. ``detail_json`` is the
    stored part of the detail that they read."""
    timestamp_utc: str | None
    path: str
    offset: int
    turn_id: str | None
    call_id: str | None
    kind: str
    record_family: str
    model: str | None
    content_digest: Any
    content_len: int | None
    detail_json: str | None
    source_root_key: str | None
    account_key: str | None

    @property
    def source_path(self) -> str:
        return self.path

    @property
    def line_offset(self) -> int:
        return self.offset

    def fact(self, name: str):
        return (json.loads(self.detail_json).get(name)
                if self.detail_json else None)


def codex_rows(conn: sqlite3.Connection, number: int,
               records: str = "r.conversation_id = ?",
               ) -> tuple[list[_CodexRow], str | None]:
    """The messages of one Codex conversation in their order, and the time of
    its newest record. ``records`` replaces the condition that selects them."""
    rows, newest = [], None
    for (stamp, path, offset, turn, call_id, kind, record_type, model,
         digest, length, facts, root, account) in conn.execute(
            f"SELECT r.timestamp_utc, f.path, r.offset, "
            f"{_word('r.turn_no')}, CASE WHEN r.call_differs "
            "THEN r.message_call_id ELSE r.call_id END, "
            f"{_word('r.kind_no')}, {_word('r.record_type_no')}, "
            f"{_word('r.model_no')}, r.content_digest, r.content_len, "
            f"r.fold_facts, {_word('f.source_root_no')}, "
            f"{_word('r.account_no')} "
            "FROM main.record r JOIN main.file f ON f.id = r.file_id "
            f"WHERE {records} AND f.unindexed = 0", (number,)):
        if stamp is not None and (newest is None or stamp > newest):
            newest = stamp
        if kind is not None:
            rows.append(_CodexRow(
                stamp, path, offset, turn, call_id, kind,
                "event_msg" if record_type == "event_msg"
                else "response_item", model,
                digest.hex() if isinstance(digest, bytes) else digest,
                length, facts, root, account))
    rows.sort(key=_by_time)
    return rows, newest


def codex_values(rows: Sequence[_CodexRow]) -> dict:
    """What the list shows of a conversation, derived from its messages alone,
    which are in their order. There is at least one."""
    items = _codex.canonical_items(_codex.pair_mirrors(
        rows, **_codex.MARKED_REASONING)[0])
    stamps = [row.timestamp_utc for row in rows if row.timestamp_utc]
    models = sorted({row.model for row in rows if row.model})
    accounts = {row.account_key or UNATTRIBUTED for row in rows}
    return {
        "item_count": len(items),
        "started_utc": min(stamps, default=None),
        "last_activity_utc": max(stamps, default=None),
        "models_json": json.dumps(models) if models else None,
        "title": _sources.storable(
            _codex.items_title(items, lambda row: row.fact("t"))),
        "account_key": accounts.pop() if len(accounts) == 1 else None,
    }


def _derive_codex(index: Index):
    import _cctally_cache as cache

    conn = index.conn
    attributions: dict = {}

    def derive(number: int, key: str, stored: dict) -> tuple[dict, None]:
        rows, newest = codex_rows(conn, number)
        values = _publication(index, key, stored)
        values["newest_record_utc"] = newest
        thread = _thread(index, key, values)
        if not rows or (
                values["required_revision"] and not values["published_revision"]
                and stored["item_count"] is None and thread is None):
            # Nothing is left of it, or it is new and not certified yet.
            values.update({name: None for name in (
                "item_count", "started_utc", "last_activity_utc",
                "project_key", "project_label", "models_json", "title",
                "source_root_no", "parent_thread_id", "account_key")})
            return _with_carried(conn, number, values), None
        root, parent, project, label = cache._codex_rollup_thread_fields(
            thread, first_row_root=lambda: rows[0].source_root_key,
            attribution_cache=attributions)
        values.update(
            codex_values(rows), source_root_no=_store.word_number(conn, root),
            parent_thread_id=parent, project_key=project, project_label=label)
        return _with_carried(conn, number, values), None

    return derive


_THREAD_COLUMNS = ("CAST(cwd AS BLOB), CAST(git_json AS BLOB), "
                   "parent_thread_id, source_root_key")


def _thread(index: Index, key: str, values: dict) -> tuple | None:
    """The thread facts that may be shown for a conversation: while its files
    wait for a certificate, the certified ones, or the ones it had before."""
    if not index.has_accounting:
        return None
    conn = index.accounting
    if values["required_revision"]:
        if values["published_thread"]:
            thread = json.loads(values["published_thread"])
            if thread is None:
                return None
            return (_blob(thread.get("cwd")), _blob(thread.get("git_json")),
                    thread.get("parent_thread_id"),
                    thread.get("source_root_key"))
        table = "codex_barrier_entry_threads"
    else:
        table = "codex_conversation_threads"
    return conn.execute(
        f"SELECT {_THREAD_COLUMNS} FROM cache_db.{table} "
        "WHERE conversation_key = ?", (key,)).fetchone()


def _blob(value) -> bytes | None:
    return value.encode("utf-8") if isinstance(value, str) else value


def _publication(index: Index, key: str, stored: dict) -> dict:
    """The conversation's revisions, from the certificate that accounting
    sealed for it.

    It is published once every file the certificate names is read to the end
    that it names. A published revision never goes back.
    """
    import _lib_codex_publication_barrier as barrier

    values = {name: stored[name] for name in (
        "required_revision", "ready_certificate_revision",
        "published_revision", "published_thread")}
    if not index.has_accounting:
        return values
    conn = index.accounting
    row = conn.execute(
        "SELECT required_revision FROM cache_db.codex_barrier_population "
        "WHERE conversation_key = ?", (key,)).fetchone()
    if row is None:
        return values | {"required_revision": 0}
    values["required_revision"] = int(row[0])
    sealed = conn.execute(
        "SELECT certificate_json FROM cache_db.codex_barrier_certificates "
        "WHERE conversation_key = ? ORDER BY revision DESC LIMIT 1",
        (key,)).fetchone()
    certificate = sealed and barrier.parse_certificate(sealed[0])
    if (not certificate or int(certificate["revision"]) != int(row[0])
            or int(certificate["revision"]) <= stored["published_revision"]):
        return values
    for contributor in certificate["contributors"]:
        read = index.conn.execute(
            "SELECT committed_offset, container, device, inode, size_bytes, "
            "mtime_ns FROM file WHERE path = ? AND kept_source = 0 "
            "AND unindexed = 0",
            (contributor["path"],)).fetchone()
        if read is None or read[0] < int(contributor["completeLineEnd"]):
            return values
        # The certified generation of the file, not one that replaced it.
        generation = contributor["generation"]
        if (generation != f"plain:{read[3]}" if read[1] == _rc.PLAIN
                else not generation.startswith(
                    "zstd:" + ":".join(map(str, read[2:])) + ":")):
            return values
    revision = int(certificate["revision"])
    values.update(ready_certificate_revision=revision,
                  published_revision=revision)
    if certificate.get("thread") is not None:
        values["published_thread"] = json.dumps(certificate["thread"])
    elif not certificate.get("exclusions"):
        values["published_thread"] = "null"
    return values


# --- what changed without a new record ---------------------------------------

def _accounting_mark(index: Index) -> list | None:
    """One version of the costs and of what is derived from them: the
    accounting generation, its counter, the migrations that change rows
    without counting, the prices and the derivation."""
    import _cctally_cache as cache

    if not index.has_accounting:
        return None
    names = cache._CLAUDE_ACCOUNTING_MIGRATIONS
    generation, sequence, applied = index.accounting.execute(
        "SELECT (SELECT value FROM cache_db.cache_meta WHERE key = ?), "
        "(SELECT value FROM cache_db.cache_meta "
        " WHERE key = 'session_entries_mutation_seq'), "
        "(SELECT group_concat(name) FROM (SELECT name "
        " FROM cache_db.schema_migrations "
        f" WHERE name IN ({', '.join('?' * len(names))}) ORDER BY name))",
        (cache.CLAUDE_ACCOUNTING_GENERATION_KEY, *names)).fetchone()
    return [generation, int(sequence or 0), applied,
            str(_lib_pricing.PRICING_SNAPSHOT_DATE), DERIVATION_VERSION]


def _may_price(index: Index) -> bool:
    """Whether no newer process derived costs in this index."""
    seen = _store.get_meta(index.conn, "accounting_seen")
    recorded = _lib_pricing.classify_pricing_fingerprint(
        found=seen is not None, raw=json.loads(seen)[3] if seen else None,
        error_kind=None)
    return _lib_pricing.may_write_materialized_cost(
        recorded, _lib_pricing.PRICING_SNAPSHOT_DATE)


def _repriced(index: Index, mark: list | None) -> list[str]:
    """Conversations with a cost that may have changed since the last pass."""
    if mark is None or not _may_price(index):
        return []
    keys = {} if _fingerprint_epoch(index) is None else {
        number: None for number, in index.conn.execute(
            "SELECT id FROM conversation WHERE item_count IS NOT NULL "
            "AND input_fingerprint IS NULL AND derive_pending = 0 "
            "AND hidden = 0 AND id NOT IN (SELECT conversation_id "
            "FROM carried)")}
    stored = json.loads(_store.get_meta(index.conn, "accounting_seen")
                        or "null")
    if stored == mark:
        return _keys_of(index, keys)
    everything = "SELECT key FROM conversation WHERE item_count IS NOT NULL"
    if (stored is None or mark[0] is None
            or [stored[0], *stored[2:]] != [mark[0], *mark[2:]]
            or mark[1] < stored[1]):
        return [key for key, in index.conn.execute(everything)]
    turns = index.accounting.execute(
        "SELECT msg_id, req_id FROM cache_db.session_entries "
        "WHERE mutation_seq > ? AND msg_id IS NOT NULL LIMIT ?",
        (stored[1], _ACCOUNTING_DELTA_LIMIT + 1)).fetchall()
    if len(turns) > _ACCOUNTING_DELTA_LIMIT:
        return [key for key, in index.conn.execute(everything)]
    if not _store.has_turn_key_index(index.conn):
        # It comes after the fill, or later: one pass over the rows.
        wanted = set(turns)
        for msg_id, req_id, number in index.conn.execute(
                "SELECT msg_id, req_id, conversation_id FROM record "
                "WHERE msg_id IS NOT NULL"):
            if (msg_id, req_id) in wanted:
                keys[number] = None
    else:
        for turn in turns:
            for number, in index.conn.execute(
                    "SELECT DISTINCT conversation_id FROM record "
                    "WHERE msg_id = ? AND req_id IS ?", turn):
                keys[number] = None
    return _keys_of(index, keys)


def _keys_of(index: Index, numbers: Iterable[int | None]) -> list[str]:
    return [index.conn.execute(
        "SELECT key FROM conversation WHERE id = ?", (number,)).fetchone()[0]
        for number in numbers if number is not None]


def _republished(index: Index) -> list[str]:
    """Codex conversations whose revisions or thread facts are no longer the
    stored ones."""
    import _cctally_cache as cache

    if not index.has_accounting:
        return []
    threads = {row[0]: row[1:] for row in index.accounting.execute(
        f"SELECT conversation_key, {_THREAD_COLUMNS} "
        "FROM cache_db.codex_conversation_threads")}
    population = {key for key, in index.accounting.execute(
        "SELECT conversation_key FROM cache_db.codex_barrier_population")}
    names = ("required_revision", "ready_certificate_revision",
             "published_revision", "published_thread")
    found, attributions = [], {}
    for key, root, parent, project, label, *revisions in index.conn.execute(
            f"SELECT key, {_word('source_root_no')}, parent_thread_id, "
            f"project_key, project_label, {', '.join(names)} "
            "FROM conversation WHERE (item_count IS NOT NULL OR "
            f"{_store.AWAITS_CERTIFICATE.format('')}) "
            "AND derive_pending = 0 AND hidden = 0").fetchall():
        stored = dict(zip(names, revisions))
        if key in population:
            values = _publication(index, key, stored)
            thread = _thread(index, key, values)
        else:
            values = stored | {"required_revision": 0}
            thread = threads.get(key)
        if values != stored:
            found.append(key)
            continue
        if thread is None:
            # A missing thread row is no evidence.
            continue
        try:
            now = cache._codex_rollup_thread_fields(
                thread, first_row_root=lambda: root,
                attribution_cache=attributions)
        except (OSError, ValueError, TypeError):
            # One folder that cannot be resolved must not stop the others.
            continue
        if now != (root, parent, project, label):
            found.append(key)
    return found


# --- one pass ----------------------------------------------------------------

def is_read(source: SourceRef, known: SourceRef | None) -> bool:
    """Whether the index holds everything this source has now."""
    cursor = known.cursor if known is not None else None
    return (cursor is not None and bool(cursor.at_end)
            and cursor.source_state != "changed"
            and cursor.container == source.container
            and cursor.container_path == source.container_path
            and source.signature is not None
            and (cursor.inode, cursor.size_bytes, cursor.mtime_ns,
                 cursor.ctime_ns) == source.signature[1:])


def newest_first(source: SourceRef) -> tuple:
    return -((source.signature or (0,) * 5)[3] or 0), source.path


def sync_transcripts(provider: str, *, only_paths: set[str] | None = None,
                     lock_timeout: float | None = None,
                     progress: Callable[[str, Any], None] | None = None,
                     stop: Callable[[], bool] | None = None,
                     discovery: _sources.Discovery | None = None):
    """Read what is new in the provider's transcripts, and derive what that
    changed. ``only_paths`` limits the reading to these files; ``discovery``
    is a look at the folders that the caller took just now.

    The first call for a provider starts its first index. After ``stop`` the
    rest is left for the next call. Returns the statistics its callers have
    always read. As the body of `sync_transcripts_request` it opens only what
    is there and current.
    """
    _cctally_core.require_capability(
        _cctally_core.sync_capability("sync_transcripts"),
        entry="sync_transcripts")
    import _cctally_cache as cache
    import _cctally_transcript_retention as retention

    stats = (cache.IngestStats() if provider == "claude"
             else cache.CodexIngestStats())
    if _cctally_core.current_request_ingest("sync_transcripts") is None:
        import _cctally_transcript_migration as migration
        _cctally_core.APP_DIR.mkdir(parents=True, exist_ok=True)
        if migration.prepare_store().state != "ready":
            stats.deferred_reason = "old_store_in_use"
            return stats
        # The accounting store is attached read-only, so its owner opens it
        # first.
        cache.open_cache_db().close()
    lock = ProviderLock(provider, lock_timeout)
    index = _open_serving(provider, lock, lock_timeout)
    if index is None:
        stats.lock_contended = True
        return stats
    with index:
        try:
            kept = _kept.open_kept(mode="rw")
        except _store.TranscriptStoreState as exc:
            # Lost or busy: its owner puts it right first.
            stats.deferred_reason = f"kept_store_{exc.state}"
            return stats
        except sqlite3.DatabaseError as exc:
            if not _store.is_damaged(exc):
                raise
            stats.deferred_reason = "kept_store_damaged"
            return stats
        with contextlib.closing(kept):
            index.archive = {} if retention.archive_is_on() else None
            adapter = adapter_for(provider, kept)
            if only_paths is None:
                found = discovery or adapter.discover()
                sources, complete = found.sources, found.complete
            else:
                sources, complete = adapter.targets(only_paths), False
            window = retention.Window.today()
            reading = retention.Reading(
                index, kept, adapter, sources, window, lock=lock, stop=stop,
                whole=only_paths is None)
            stats.files_total = len(sources)
            for result in reading.run():
                _count(stats, result)
                if progress is not None:
                    progress("ingest", stats)
            stats.files_skipped_unchanged = reading.unchanged
            if not stats.lock_contended and not stats.files_deferred_torn:
                _derive_pass(index, lock, stats, whole=only_paths is None)
            stats.full_walk_complete = (
                complete and reading.finished and not stats.lock_contended
                and not stats.files_failed and stats.deferred_reason is None
                and not stats.outstanding_paths)
    return stats


def sync_transcripts_request(conn, only_paths, *, provider: str = "claude"):
    """Targeted transcript ingest for a dashboard request (#787 spec 5.9).

    ``conn`` is the request writer of the accounting store. It is not used:
    its admission shows that the store can be read and is current. A missing
    index, a file that has to be rolled back and a store that waits for its
    migration are the owner's, and so are pending."""
    import _cctally_cache as cache
    del conn
    _cctally_core.require_capability(
        "INGEST_CURRENT", entry="sync_transcripts_request")
    store = f"transcripts-{provider}"
    paths = cache._request_paths(only_paths)
    if not paths:
        return cache.RequestIngestResult(ingested=False, pending=frozenset())
    with _cctally_core.request_ingest_scope("sync_transcripts") as request:
        try:
            if _store.serving_index(provider) is None:
                return cache._refused_request(store, "absent", debt=False)
            stats = sync_transcripts(
                provider, only_paths=paths,
                lock_timeout=cache._REQUEST_LOCK_TIMEOUT_S)
        except _store.TranscriptStoreState as exc:
            return cache._refused_request(store, exc.state, debt=False)
    return cache._finish_request(store, stats, request, debt=False)


def _count(stats, result: BatchResult) -> None:
    stats.rows_changed += result.records
    stats.lines_seen += result.lines_seen
    stats.lines_malformed += result.lines_malformed
    stats.files_processed += len(result.finished) + len(result.summarized)
    stats.files_reset_truncated += len(result.restarted)
    stats.files_failed += len(result.failed)
    stats.failed_paths.update(result.failed)
    stats.outstanding_paths = stats.outstanding_paths.union(
        result.failed, result.waiting, result.superseded)
    stats.lock_contended = stats.lock_contended or result.contended
    if result.torn:
        stats.files_deferred_torn += 1
        stats.deferred_reason = "identity_torn"
    if result.waiting and stats.deferred_reason is None:
        stats.deferred_reason = "accounting_pending"


def _derive_pass(index: Index, lock: ProviderLock, stats, *,
                 whole: bool) -> None:
    """Derive every conversation that got records, and, after a look at all
    files, those whose costs, revisions or thread facts changed."""
    if not lock.acquire():
        stats.lock_contended = True
        return
    try:
        # Read before the costs are: what changes later is found next time.
        mark = _accounting_mark(index) if index.provider == "claude" else None
        keys = outstanding(index.conn)
        if index.provider == "claude":
            keys += _repriced(index, mark)
        elif whole:
            keys += _republished(index)
        if not (derive_conversations(index, keys, lock=lock)
                and lock.acquire()):
            # The costs that were not taken over yet are found again.
            stats.lock_contended = True
            return
        if mark is not None and _may_price(index):
            text = json.dumps(mark)
            if _store.get_meta(index.conn, "accounting_seen") != text:
                with _store.transaction(index.conn):
                    _store.set_meta(index.conn, "accounting_seen", text)
    finally:
        lock.release()
