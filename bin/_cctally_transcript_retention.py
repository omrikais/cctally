"""Which transcripts an index holds, and how a conversation leaves it.

A conversation expires when its newest record is older than the window. For
Codex an event without a message counts too. One without any time stays.

A file is indexed when its tail shows a time inside the window. Any other new
file is read once for its times, its conversations and the names an export has
to hide; its ``file`` row then says ``unindexed``. It is indexed after all when
one of its conversations is still shown, and it is read on when it grows.

A conversation that expired is ``hidden``: its records leave the views at once
and the index later, step by step, at the pace of background writing. It comes
back when it gets a record inside the window, or when the window grows; not
before every file of it that can be read is indexed again.
"""
from __future__ import annotations

import dataclasses
import datetime as dt
import json
import os
import sqlite3
from typing import Callable, Iterable, Iterator

import _cctally_core
import _cctally_transcript_index as _index
import _lib_transcript_kept as _kept
import _lib_transcript_sources as _sources
import _lib_transcript_store as _store
from _cctally_transcript_index import BatchResult, Index
from _lib_transcript_sources import (BatchLimits, SourceRef, SourceUnavailable,
                                     StatKey)
from _lib_transcript_store import FileCursor

_TAIL_BYTES = 256 * 1024
#: Conversations that one transaction hides.
_HIDE_STEP = 200
#: Records that one paced step removes, and what one costs in written bytes.
#: Claude's turn-key index has a page of its own for nearly every record.
_REMOVE_STEP = {"claude": 400, "codex": 2000}
_REMOVE_BYTES = {"claude": 5 * 1024, "codex": 1024}
_SMALL_WRITE_BYTES = 64 * 1024
#: Old files that are looked through before what they gave is stored together:
#: their rows are tiny, and each commit writes the same dozen pages again. A
#: stop loses no more than reading these once more.
_SUMMARY_FILES = 64
_SUMMARY_BYTES = 64 * 1024 * 1024


# --- the window ---------------------------------------------------------------

def _config() -> dict:
    return _cctally_core._cctally().load_config()


def now_utc() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def archive_is_on() -> bool:
    import _cctally_config
    return _cctally_config.resolve_conversation_archive(_config())


@dataclasses.dataclass(frozen=True)
class Window:
    """What is kept: records from ``cutoff`` on; None keeps everything."""
    cutoff: str | None

    @classmethod
    def today(cls, now: dt.datetime | None = None) -> "Window":
        import _cctally_config
        days = _cctally_config.resolve_prune_retention_days(_config())
        if not days:
            return cls(None)
        try:
            start = (now or now_utc()) - dt.timedelta(days=days)
        except OverflowError:
            return cls(None)
        return cls(start.astimezone(dt.timezone.utc)
                   .strftime("%Y-%m-%dT%H:%M:%SZ"))

    def expired(self, newest: str | None) -> bool:
        return (self.cutoff is not None and newest is not None
                and newest < self.cutoff)


def tail_newest(source: SourceRef) -> str | None:
    """The newest time in the last part of a file. A compressed file is
    decoded to its end for it."""
    stream = _sources._Stream(source)
    try:
        if stream.bound is None:
            data, at = b"", 0
            while part := stream.read(at, 1024 * 1024):
                at += len(part)
                data = (data + part)[-_TAIL_BYTES:]
        else:
            at = stream.bound
            data = stream.read(max(0, at - _TAIL_BYTES), _TAIL_BYTES)
    finally:
        stream.close()
    lines = data.split(b"\n")
    if at > _TAIL_BYTES:
        # The first one lacks its beginning.
        del lines[0]
    newest = None
    for line in lines:
        try:
            stamp = json.loads(line).get("timestamp")
        except (ValueError, AttributeError, RecursionError):
            continue
        if isinstance(stamp, str) and (newest is None or stamp > newest):
            newest = stamp
    return newest


# --- reading what belongs into the index --------------------------------------

@dataclasses.dataclass
class _Summary:
    """What looking through one old file gave: its places, and the newest time
    of each conversation in it."""
    source: SourceRef
    parts: list
    newest: dict[str, str | None]
    names: set


class Reading:
    """One pass over sources: index what is recent, look through what is old,
    and complete the conversations that come back.

    After `run`, ``finished`` says whether nothing was left for want of time
    or of a lock, and ``unchanged`` how many sources had nothing new.
    """

    def __init__(self, index: Index, kept: sqlite3.Connection, adapter,
                 sources: Iterable[SourceRef], window: Window, *, lock,
                 limits: BatchLimits = BatchLimits(),
                 stop: Callable[[], bool] | None = None, whole: bool = True):
        self.index = index
        self.conn = index.conn
        self.kept = kept
        self.adapter = adapter
        self.sources = list(sources)
        self.window = window
        self.lock = lock
        self.limits = limits
        self.whole = whole
        self.unchanged = 0
        self.finished = False
        #: What `plan` found to read: into the index, and only through.
        self.recent: list[SourceRef] = []
        self.old: list[SourceRef] = []
        self._planned = False
        self._stop = stop or (lambda: False)
        self._ended = False
        self._failed: set[str] = set()

    def plan(self) -> None:
        """Decide what is to be done, without doing any of it."""
        self._planned = True
        self._known = _sources.known_sources(self.conn, self.index.provider)
        copies = kept_wanted(self.index, self.kept, self.sources, self._known,
                             self.window) if self.whole else []
        for source in self.sources + copies:
            try:
                place = self._place_of(source)
            except SourceUnavailable:
                # The ingest meets it again and stores the reason.
                place = "index"
            if place == "index":
                self.recent.append(source)
            elif place == "summary":
                self.old.append(source)
            else:
                self.unchanged += 1
        self.recent.sort(key=self._order)
        self.old.sort(key=self._order)

    def leave_out_unopened(self) -> dict[str, str]:
        """Do not try again what could not be opened the last time, and say
        why it could not. For a publication: such a file can have any size,
        and it holds nothing back. The next visit tries it again."""
        self.plan()
        errors: dict[str, str] = {}
        for todo in (self.recent, self.old):
            opened = []
            for source in todo:
                error = _index._not_opened(self.index, source)
                if error is None:
                    opened.append(source)
                else:
                    errors[source.path] = error
            todo[:] = opened
        self._failed.update(errors)
        return errors

    def run(self) -> Iterator[BatchResult]:
        if not self._planned:
            self.plan()
        if self.whole:
            self._drop_covered()
        yield from self._ingest(self.recent)
        late, by_path = [], {source.path: source for source in self.old}
        for result in self._look_through():
            yield result
            late += [source for source in map(by_path.get, result.summarized)
                     if self._wants(source)]
        if self._halted():
            return
        yield from self._ingest(late)
        yield from self._complete()
        self._drop_healed()
        self.finished = not self._halted()

    def _halted(self) -> bool:
        return self._ended or self._stop()

    def _row(self, source: SourceRef) -> tuple[int, FileCursor] | None:
        found = self._known.get((source.path, source.kept_source))
        return found and (found[0], found[1].cursor)

    def _order(self, source: SourceRef) -> tuple:
        """Newest first; what failed before comes last."""
        row = self._row(source)
        return (row is not None and row[1].last_error is not None,
                *_index.newest_first(source))

    def _place_of(self, source: SourceRef) -> str:
        """"index", "summary", or "read" when there is nothing to do."""
        row = self._row(source)
        cursor = row and row[1]
        known = cursor and self._known[source.path, source.kept_source][1]
        if cursor and not cursor.unindexed:
            return "read" if _index.is_read(source, known) else "index"
        if self.window.cutoff is None or source.kept_source:
            return "index"
        if cursor and cursor.committed_offset:
            if self._wants(source):
                return "index"
            if _index.is_read(source, known):
                return "read"
        # A file cannot hold a record from after its last write.
        seconds = (source.signature.mtime_ns or 0) // 1_000_000_000
        if not self.window.expired(dt.datetime.fromtimestamp(
                seconds + 1, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")):
            newest = tail_newest(source)
            if newest is not None and not self.window.expired(newest):
                return "index"
        return "summary"

    def _wants(self, source: SourceRef) -> bool:
        """Whether a file that was looked through belongs into the index."""
        row = self.conn.execute(
            "SELECT id, newest_utc, at_end FROM file "
            "WHERE path = ? AND kept_source = ?",
            (source.path, source.kept_source)).fetchone()
        if row is None or not row[2]:
            return False
        if not self.window.expired(row[1]):
            return True
        return any(
            not hidden or not self.window.expired(newest)
            for hidden, newest in self.conn.execute(
                "SELECT c.hidden, c.newest_record_utc FROM conversation_file t "
                "JOIN conversation c ON c.id = t.conversation_id "
                "WHERE t.file_id = ?", (row[0],)))

    def _ingest(self, sources: list[SourceRef]) -> Iterator[BatchResult]:
        if self._halted() or not sources:
            return
        if not self._read_again(sources):
            self._ended = True
            yield BatchResult(contended=True)
            return
        for result in _index.ingest_files(
                self.index, self.kept, sources, limits=self.limits,
                lock=self.lock, stop=self._stop, adapter=self.adapter):
            self._ended = self._ended or result.contended or result.torn
            self._failed.update(result.failed)
            yield result

    def _read_again(self, sources: Iterable[SourceRef]) -> bool:
        """Let files that were only looked through be read from their start."""
        again = []
        for source in sources:
            number = _index.file_number(self.conn, source)
            cursor = number and _index._known_cursor(self.conn, source)
            if cursor and cursor.unindexed:
                again.append((number, cursor))
        if not again:
            return True
        if not self.lock.acquire():
            return False
        try:
            with _store.transaction(self.conn):
                for number, cursor in again:
                    _store.update_file(self.conn, number, FileCursor(
                        cursor.path, source_root_key=cursor.source_root_key,
                        kept_source=cursor.kept_source,
                        container=cursor.container,
                        container_path=cursor.container_path))
            self.index.committed()
        finally:
            self.lock.release()
        return True

    # -- a file that is only looked through ------------------------------------

    def _look_through(self) -> Iterator[BatchResult]:
        seen, size = [], 0
        for source in self.old:
            if self._halted():
                break
            found = self._summarize(source)
            if isinstance(found, BatchResult):
                yield found
                continue
            seen.append(found)
            size += source.signature.size or 0
            if len(seen) >= _SUMMARY_FILES or size >= _SUMMARY_BYTES:
                yield self._keep_summaries(seen)
                seen, size = [], 0
        if seen:
            yield self._keep_summaries(seen)

    def _summarize(self, source: SourceRef) -> "BatchResult | _Summary":
        error = _index._failed_before(self.index, source)
        if error is not None:
            return BatchResult(failed={source.path: error})
        accounts = _index.accounts_for(self.index, self.kept)
        if accounts is None:
            self._ended = True
            return BatchResult(torn=True)
        parts, names = [], set()
        newest: dict[str, str | None] = {}
        try:
            for part in _index._parts(self.index, self.adapter, accounts,
                                      source, self.limits):
                for row in part.rows:
                    key, stamp = row.conversation_key, row.timestamp_utc
                    if key is not None:
                        old = newest.setdefault(key, stamp)
                        if stamp and (old is None or stamp > old):
                            newest[key] = stamp
                names |= _index.scrub_names(part)
                # Only its places are needed, not what it says.
                part.rows, part.titles, part.raw = [], [], []
                part.threads, part.turn_facts = [], []
                parts.append(part)
                if self._stop():
                    break
        except _index._AccountingPending:
            return BatchResult(waiting=[source.path])
        except SourceUnavailable as exc:
            return self._failure(source, f"{exc.state}: {exc.reason}")
        except (ValueError, TypeError, KeyError, AttributeError,
                RecursionError) as exc:
            return self._failure(
                source, f"{_index._UNREADABLE}{type(exc).__name__}")
        finally:
            self.adapter.close()
        return _Summary(source, parts, newest, names)

    def _failure(self, source: SourceRef, error: str) -> BatchResult:
        if not self.lock.acquire():
            self._ended = True
            return BatchResult(contended=True)
        try:
            _index._note_failure(self.index, source, error, unindexed=1)
            self.index.committed()
        finally:
            self.lock.release()
        self._failed.add(source.path)
        return BatchResult(failed={source.path: error})

    def _keep_summaries(self, seen: "list[_Summary]") -> BatchResult:
        """Store in one commit what these files gave."""
        result = BatchResult()
        if not self.lock.acquire():
            self._ended = result.contended = True
            return result
        try:
            ready = []
            for one in seen:
                if _index._still_current(self.index, one.parts):
                    ready.append(one)
                else:
                    result.superseded.append(one.source.path)
            if not ready:
                return result
            if self.index.provider == "claude":
                with _store.transaction(self.kept):
                    for part in (part for one in ready for part in one.parts):
                        _index.keep_accounts(self.kept, part)
            with _store.transaction(self.conn):
                for one in ready:
                    self._store_summary(one)
            self.index.committed()
        finally:
            self.lock.release()
        for one in ready:
            result.lines_seen += sum(part.lines_seen for part in one.parts)
            result.lines_malformed += sum(
                part.lines_malformed for part in one.parts)
            if one.parts[-1].after.at_end:
                result.summarized.append(one.source.path)
        _index._reached("summaries")
        return result

    def _store_summary(self, one: "_Summary") -> None:
        conn, after = self.conn, one.parts[-1].after
        file_id = _store.register_file(conn, after)
        if one.parts[0].restarted:
            conn.execute("DELETE FROM conversation_file WHERE file_id = ?",
                         (file_id,))
        _store.update_file(conn, file_id,
                           dataclasses.replace(after, unindexed=1))
        for key, newest in one.newest.items():
            _hidden_conversation(conn, _sources.storable(key), newest, file_id)
        for *_, key in one.names:
            if key and key not in one.newest:
                _hidden_conversation(conn, key, None, None)
        _index.add_scrub(conn, one.names)

    # -- conversations that come back ------------------------------------------

    def _complete(self) -> Iterator[BatchResult]:
        """Show the hidden conversations that have a record inside the window,
        as soon as every file of theirs that can be read is indexed."""
        tried: set[tuple[str, int]] = set()
        while not self._halted():
            shown, settled, missing = [], [], {}
            for number, newest in self._coming_back():
                if self.window.expired(newest):
                    settled.append((newest, number))
                    continue
                wait = False
                for source, cursor in self._files_of(number):
                    if cursor.unindexed and source is not None:
                        missing[source.path, source.kept_source] = source
                        wait = True
                    elif not cursor.at_end and cursor.last_error is None:
                        wait = True
                if not wait:
                    shown.append((number,))
            if shown or settled:
                if not self.lock.acquire():
                    self._ended = True
                    yield BatchResult(contended=True)
                    return
                try:
                    with _store.transaction(self.conn):
                        self.conn.executemany(
                            "UPDATE conversation SET hidden = 0, "
                            "derive_pending = 1 WHERE id = ?", shown)
                        self.conn.executemany(
                            "UPDATE conversation SET derive_pending = 0, "
                            "newest_record_utc = ? WHERE id = ?", settled)
                    self.index.committed()
                finally:
                    self.lock.release()
            missing = [source for place, source in missing.items()
                       if place not in tried]
            if not missing:
                return
            tried.update((one.path, one.kept_source) for one in missing)
            yield from self._ingest(missing)

    def _coming_back(self) -> list[tuple[int, str | None]]:
        found = self.conn.execute(
            "SELECT id, newest_record_utc FROM conversation WHERE hidden = 1 "
            "AND (derive_pending = 1 OR ? IS NULL OR newest_record_utc >= ?)",
            (self.window.cutoff, self.window.cutoff)).fetchall()
        return [(number, max(filter(None, (newest, self.conn.execute(
            "SELECT max(timestamp_utc) FROM record WHERE conversation_id = ?",
            (number,)).fetchone()[0])), default=None))
            for number, newest in found]

    def _files_of(self, number: int) -> Iterator[
            tuple[SourceRef | None, FileCursor]]:
        """The conversation's files; None for one that cannot be read now."""
        here = {(one.path, one.kept_source): one for one in self.sources}
        for path, copy in self.conn.execute(
                "SELECT f.path, f.kept_source FROM conversation_file t "
                "JOIN file f ON f.id = t.file_id WHERE t.conversation_id = ?",
                (number,)).fetchall():
            cursor = _index._known_cursor(self.conn, SourceRef(
                self.index.provider, path, kept_source=copy))
            source = here.get((path, copy))
            if source is None and cursor.unindexed:
                if copy:
                    source = next(
                        (kept_ref(one) for one in _kept.kept_sources(
                            self.kept, self.index.provider)
                         if one.source_id == copy), None)
                else:
                    source = next(iter(self.adapter.targets([path])), None)
            if path in self._failed:
                source = None
            yield source, cursor

    # -- files that are back ---------------------------------------------------

    def _drop_healed(self) -> None:
        """Forget what a list showed before a file went missing, once every
        file it was kept for is read again."""
        healed = []
        for number, key, metadata in self.conn.execute(
                "SELECT c.id, c.key, m.metadata FROM carried m "
                "JOIN conversation c ON c.id = m.conversation_id").fetchall():
            rows = [self.conn.execute(
                "SELECT unindexed = 0 AND at_end = 1 AND last_error IS NULL "
                "FROM file WHERE path = ? AND kept_source = ?",
                tuple(place)).fetchone()
                for place in json.loads(metadata)["files"]]
            if all(row is None or row[0] for row in rows):
                healed.append((number, key))
        if not healed or not self.lock.acquire():
            return
        try:
            with _store.transaction(self.conn):
                for number, _ in healed:
                    conn = self.conn
                    conn.execute("DELETE FROM carried "
                                 "WHERE conversation_id = ?", (number,))
                    conn.execute("UPDATE conversation SET derive_pending = 1 "
                                 "WHERE id = ? AND hidden = 0", (number,))
            self.index.committed()
            for _, key in healed:
                _kept.drop_carried(self.kept, self.index.provider, key)
        finally:
            self.lock.release()

    def _drop_covered(self) -> None:
        """Take a copy out of the index while its original can be read, and
        one of an old store that was lost with the kept store: until it is
        taken over again, the index would call its rows readable."""
        here = {one.path for one in self.sources}
        copies = {copy.source_id: copy.source for copy in _kept.kept_sources(
            self.kept, self.index.provider)}
        for (path, copy), (number, source) in self._known.items():
            if not copy:
                continue
            found = copies.get(copy)
            if (source.container == _sources.OLD_ROWS and (
                    found is None or found.path != path)
                    or found is not None and found.origin == "archive"
                    and path in here):
                forget_file(self.index, number, self.lock)


def _hidden_conversation(conn: sqlite3.Connection, key: str,
                         newest: str | None, file_id: int | None) -> None:
    """Note a conversation of an old file. One that is shown stays shown."""
    row = conn.execute("SELECT id FROM conversation WHERE key = ?",
                       (key,)).fetchone()
    if row is None:
        number = conn.execute(
            "INSERT INTO conversation (key, hidden, derive_pending, "
            "newest_record_utc) VALUES (?, 1, 0, ?)", (key, newest)).lastrowid
    else:
        number = row[0]
        if newest is not None:
            conn.execute(
                "UPDATE conversation SET newest_record_utc = ? WHERE id = ? "
                "AND hidden = 1 AND coalesce(newest_record_utc, '') < ?",
                (newest, number, newest))
    if file_id is not None:
        conn.execute("INSERT OR IGNORE INTO conversation_file VALUES (?, ?)",
                     (number, file_id))


def kept_ref(copy: _kept.KeptCopy) -> SourceRef:
    source = copy.source
    return SourceRef(
        source.provider, source.path, source_root_key=source.source_root_key,
        container="kept" if source.representation == "raw"
        else _sources.OLD_ROWS, kept_source=copy.source_id,
        signature=StatKey(None, None, copy.records, None, None),
        identity_path=source.identity_path)


def kept_wanted(index: Index, kept: sqlite3.Connection,
                sources: Iterable[SourceRef], known: dict,
                window: Window) -> list[SourceRef]:
    """The copies that supply what no original in the index has.

    One from an old store counts once all of them are there. A copy from the
    archive counts only while its original can neither be read
    nor is still in the index, and then only the latest one of its path.
    """
    import _cctally_cache
    import _cctally_transcript_migration as migration

    roots = (_cctally_cache.codex_configured_root_keys()
             if index.provider == "codex" else None)
    here = {source.path for source in sources}
    found: dict[object, SourceRef] = {}
    ready: dict[str, bool] = {}
    for copy in _kept.kept_sources(kept, index.provider):
        path, origin = copy.source.path, copy.source.origin
        # A Codex home that is not configured hides its copies too.
        if roots is not None and copy.source.source_root_key not in roots:
            continue
        if copy.source.representation == "legacy":
            if origin not in ready:
                ready[origin] = migration.is_taken_over(
                    kept, origin, index.provider)
            if not ready[origin]:
                continue
        if copy.source.origin != "archive":
            found[copy.source_id] = kept_ref(copy)
            continue
        original = known.get((path, 0))
        if path in here or (original is not None
                            and not original[1].cursor.unindexed):
            continue
        if original is not None and _all_expired(index.conn, original[0],
                                                 window):
            continue
        found[path] = kept_ref(copy)
    return list(found.values())


def _all_expired(conn: sqlite3.Connection, file_id: int,
                 window: Window) -> bool:
    newest, = conn.execute("SELECT newest_utc FROM file WHERE id = ?",
                           (file_id,)).fetchone()
    return window.expired(newest) and not _is_shown(conn, file_id)


def _is_shown(conn: sqlite3.Connection, file_id: int) -> bool:
    return conn.execute(
        "SELECT 1 FROM conversation_file t JOIN conversation c "
        "ON c.id = t.conversation_id WHERE t.file_id = ? AND c.hidden = 0 "
        "LIMIT 1", (file_id,)).fetchone() is not None


def forget_file(index: Index, file_id: int, lock) -> bool:
    """Remove a file's records and its row. False when the lock was lost; the
    next pass goes on."""
    conn = index.conn
    if not lock.acquire():
        return False
    try:
        cursor = _cursor_of(index, file_id)
        if cursor is None:
            return True
        if not cursor.unindexed:
            _index.begin_clearing(conn, file_id,
                                  dataclasses.replace(cursor, unindexed=1))
        while _index.remove_step(conn, file_id, _index._REMOVE_STEP):
            index.committed()
            lock.release()
            if not lock.acquire():
                return False
        with _store.transaction(conn):
            conn.execute("DELETE FROM conversation_file WHERE file_id = ?",
                         (file_id,))
            conn.execute("DELETE FROM file WHERE id = ?", (file_id,))
        index.committed()
        return True
    finally:
        lock.release()


def _cursor_of(index: Index, file_id: int) -> FileCursor | None:
    row = index.conn.execute("SELECT path, kept_source FROM file WHERE id = ?",
                             (file_id,)).fetchone()
    return row and _index._known_cursor(index.conn, SourceRef(
        index.provider, row[0], kept_source=row[1]))


# --- expiry -------------------------------------------------------------------

@dataclasses.dataclass
class RetentionResult:
    """What one visit did. ``finished``: nothing that expired is left in the
    index, so the next visit has nothing to do before something else expires.
    """
    conversations_hidden: int = 0
    records_removed: int = 0
    copies_dropped: int = 0
    finished: bool = True


def expire(index: Index, kept: sqlite3.Connection, window: Window, lock, *,
           now: dt.datetime, stop: Callable[[], bool] | None = None
           ) -> RetentionResult:
    """Hide what expired, then remove as much of it as the allowance has room
    for. Writes nothing when nothing expired."""
    result = RetentionResult()
    stop = stop or (lambda: False)

    def step(cost: int, work: Callable[[], object]) -> bool:
        """One paced write. False when it has to wait."""
        if stop() or not _kept.take_allowance(kept, now, cost):
            result.finished = False
            return False
        return exclusive(work)

    def exclusive(work: Callable[[], object]) -> bool:
        if not lock.acquire():
            result.finished = False
            return False
        try:
            work()
            index.committed()
            return True
        finally:
            lock.release()

    conn = index.conn
    going = _expired_conversations(index, window)
    for at in range(0, len(going), _HIDE_STEP):
        part = going[at:at + _HIDE_STEP]
        # It leaves the list now, whatever is owed.
        _kept.take_allowance(kept, now, _SMALL_WRITE_BYTES)
        if not exclusive(lambda: _hide(index, kept, part)):
            return result
        result.conversations_hidden += len(part)

    if window.cutoff is not None:
        for file_id, in conn.execute(
                "SELECT id FROM file WHERE unindexed = 0 AND newest_utc < ? "
                "ORDER BY id", (window.cutoff,)).fetchall():
            if _is_shown(conn, file_id) or not _is_settled(index, file_id):
                continue
            cursor = dataclasses.replace(_cursor_of(index, file_id),
                                         unindexed=1)
            if not step(_SMALL_WRITE_BYTES, lambda: _index.begin_clearing(
                    conn, file_id, cursor)):
                return result

    size = _REMOVE_STEP[index.provider]
    for file_id, in conn.execute(
            "SELECT id FROM file f WHERE unindexed = 1 AND EXISTS ("
            "SELECT 1 FROM record WHERE file_id = f.id) ORDER BY id"
            ).fetchall():
        while records := conn.execute(
                "SELECT COUNT(*) FROM (SELECT 1 FROM record "
                "WHERE file_id = ? LIMIT ?)", (file_id, size)).fetchone()[0]:
            before = conn.total_changes

            def remove() -> None:
                # Its conversation may have come back since it was looked at.
                cursor = _cursor_of(index, file_id)
                if cursor is not None and cursor.unindexed:
                    _index.remove_step(conn, file_id, size, keep_file=True)
                    result.records_removed += records

            if not step(records * _REMOVE_BYTES[index.provider]
                        + _SMALL_WRITE_BYTES, remove):
                return result
            _index._reached("removed")
            if conn.total_changes == before:
                break
    _drop_expired_copies(index, kept, window, step, result)
    return result


def hide_expired(index: Index, kept: sqlite3.Connection,
                 window: Window) -> None:
    """Hide what expired before anybody sees this index. The caller holds the
    provider's lock."""
    going = _expired_conversations(index, window)
    if going:
        _hide(index, kept, going)


def _expired_conversations(index: Index, window: Window) -> list[int]:
    if window.cutoff is None:
        return []
    return [number for number, in index.conn.execute(
        "SELECT id FROM conversation WHERE hidden = 0 AND derive_pending = 0 "
        "AND newest_record_utc < ? ORDER BY id", (window.cutoff,)).fetchall()
        if all(_is_settled(index, file_id) for file_id, in index.conn.execute(
            "SELECT file_id FROM conversation_file WHERE conversation_id = ?",
            (number,)).fetchall())]


def _is_settled(index: Index, file_id: int) -> bool:
    """Whether nothing newer can be in a file than what the index knows."""
    cursor = _cursor_of(index, file_id)
    if cursor.source_state == "deleted":
        return True
    if (cursor.source_state != "present" or cursor.last_error is not None
            or not cursor.at_end):
        return False
    if cursor.kept_source:
        return True
    try:
        st = os.lstat(cursor.container_path or cursor.path)
    except OSError:
        return False
    return (st.st_ino, st.st_size, st.st_mtime_ns) == (
        cursor.inode, cursor.size_bytes, cursor.mtime_ns)


def _hide(index: Index, kept: sqlite3.Connection, numbers: list[int]) -> None:
    conn = index.conn
    keys = [conn.execute("SELECT key FROM conversation WHERE id = ?",
                         (number,)).fetchone()[0] for number in numbers]
    with _store.transaction(conn):
        for number, key in zip(numbers, list(keys)):
            if conn.execute("UPDATE conversation SET hidden = 1 WHERE id = ? "
                            "AND derive_pending = 0", (number,)).rowcount != 1:
                # It got a record since it was looked at.
                keys.remove(key)
                continue
            conn.execute("DELETE FROM conversation_ai_titles "
                         "WHERE session_id = ?", (key,))
            conn.execute("DELETE FROM carried WHERE conversation_id = ?",
                         (number,))
    for key in keys:
        if any(kept.execute(
                "SELECT 1 FROM carried_conversation WHERE provider = ? "
                "AND key = ?", (index.provider, key))):
            _kept.drop_carried(kept, index.provider, key)


def _drop_expired_copies(index: Index, kept: sqlite3.Connection,
                         window: Window, step, result: RetentionResult) -> None:
    """Drop the copies of files that are out of the index because they
    expired, and the rows of files that are gone for good."""
    conn = index.conn
    if window.cutoff is None:
        return
    expired = {(path, copy): (file_id, state) for
               file_id, path, copy, state in conn.execute(
        "SELECT id, path, kept_source, source_state FROM file "
        "WHERE unindexed = 1 AND newest_utc < ? "
        # A title from an old store has no time of its own: it goes with the
        # conversation it names.
        "OR kept_source != 0 AND newest_utc IS NULL "
        "AND EXISTS (SELECT 1 FROM file_title WHERE file_id = file.id) "
        "AND NOT EXISTS (SELECT 1 FROM file_title t JOIN conversation c "
        "ON c.id = t.conversation_id "
        "WHERE t.file_id = file.id AND (c.hidden = 0 OR c.derive_pending = 1 "
        "OR c.newest_record_utc >= ?))",
        (window.cutoff, window.cutoff)).fetchall()
        if not _is_shown(conn, file_id)}
    for copy in list(_kept.kept_sources(kept, index.provider)):
        own = (copy.source.path, copy.source_id)
        original = (copy.source.path, 0)
        if not (own in expired or (
                copy.source.origin == "archive" and original in expired
                and _index.file_number(conn, kept_ref(copy)) is None)):
            continue
        while True:
            left = []
            if not step(_SMALL_WRITE_BYTES, lambda: left.append(
                    _kept.drop_chunks(kept, copy.source_id, 16))):
                return
            if not left[0]:
                break
        result.copies_dropped += 1
        if copy.source.origin == "archive":
            _kept.set_progress(kept, _index.archive_key(
                copy.source.incarnation), index.provider, {"offset": 0})
    for (path, copy), (file_id, state) in expired.items():
        if copy or state == "deleted":
            def forget() -> None:
                with _store.transaction(conn):
                    conn.execute("DELETE FROM conversation_file "
                                 "WHERE file_id = ?", (file_id,))
                    conn.execute("DELETE FROM file_title WHERE file_id = ?",
                                 (file_id,))
                    conn.execute("DELETE FROM file WHERE id = ?", (file_id,))
            if not step(_SMALL_WRITE_BYTES, forget):
                return
