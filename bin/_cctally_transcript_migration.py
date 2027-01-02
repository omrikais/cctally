"""The way from the store that held a copy of every transcript to the indexes.

The old store, ``conversations.db``, is never opened by its own code again. It
is set aside under another name first, and a folder and a record in its place
keep every older version out: those since v1.84.0 read the record, the ones
before it cannot connect to a folder. What it holds that no transcript file
has any more, and what it says about accounts, is then taken over from there,
by `_lib_transcript_import`. It is deleted last.

===================================  =========================================
In the data folder                   What follows
===================================  =========================================
a file ``conversations.db``          it is set aside, whatever it holds
the record, with moves               the moves are finished: the log and its
                                     index first, the database last
the record, no folder                the folder is made
``conversations-old-<n>.db``         it is imported, for each provider, and
                                     removed when both indexes serve
===================================  =========================================

How far each old source is, is in ``transcripts-kept.db``. That an index
exists, or that a file does not, proves nothing here.

Locks: maintenance, Claude, Codex, all three for the moves and the removal.
"""
from __future__ import annotations

import collections
import contextlib
import dataclasses
import hashlib
import json
import os
import re
import sqlite3
import time
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

import _cctally_core
import _cctally_transcript_index as _index
import _cctally_transcript_retention as _retention
import _lib_transcript_kept as _kept
import _lib_transcript_sources as _sources
import _lib_transcript_store as _store
from _cctally_transcript_index import Index, ProviderLock
from _lib_transcript_import import (ANY_BYTES, UNPROVEN_BYTES, OldFile, OldRow,
                                    OldSource, OldStore, OldStoreUnreadable,
                                    instant, packed)
from _lib_transcript_kept import AccountAnswer
from _lib_transcript_sources import SourceRef
from _lib_transcript_store import FileCursor

#: What the record of a retired store says. An older version accepts 1 only.
RECORD_VERSION = 2
_FAMILY = ("-journal", "-wal", "-shm", "")
_ASIDE = re.compile(r"conversations-old-([1-9]\d*)\.db(?:-journal|-wal|-shm)?")
_LOCK_PATIENCE = 2.0
_DRAIN_SECONDS = 2.0


@dataclasses.dataclass(frozen=True)
class PrepareResult:
    """``state``: "ready", or "waiting" with the ``reason``: "open" while
    another process has the old store, "locked" while one works on it."""
    state: str
    reason: str | None = None


def old_store_path() -> Path:
    return Path(_cctally_core.CONVERSATIONS_DB_PATH)


def record_path() -> Path:
    path = old_store_path()
    return path.with_name(f"{path.name}.recovery.json")


# --- the record ---------------------------------------------------------------

def _read_record() -> dict[str, Any] | None:
    """The record of a retired store. None for none, or for one that an older
    version left for a recovery: `_earlier_record` keeps that."""
    try:
        record = json.loads(record_path().read_text("utf-8"))
    except (OSError, ValueError):
        return None
    if (isinstance(record, dict) and record.get("kind") == "retired"
            and isinstance(record.get("moves"), list)
            and isinstance(record.get("sources"), list)):
        return record
    return None


def _earlier_record() -> Any:
    """What an older version left in the record's place, for whoever has to
    look into it, and for the store that it had put in quarantine."""
    try:
        text = record_path().read_text("utf-8", errors="replace")
    except FileNotFoundError:
        return None
    try:
        return json.loads(text)
    except ValueError:
        return text


def _write_record(record: dict[str, Any]) -> None:
    import _cctally_db as db
    db._atomic_write_private_json(record_path(), record)


def _is_file(path: Path) -> bool:
    return os.path.lexists(path) and not path.is_dir()


def _in_place(record: dict[str, Any] | None) -> bool:
    return (record is not None and not record["moves"]
            and old_store_path().is_dir()
            and not _pending_quarantine().exists())


def _pending_quarantine() -> Path:
    import _cctally_db as db
    return db._quarantine_pending_path(old_store_path())


# --- setting it aside ---------------------------------------------------------

def prepare_store() -> PrepareResult:
    """Keep older versions out of the data folder and set aside what they
    left. Every process that writes transcripts does this before it opens
    anything; once it is done it costs a look at two names."""
    if _in_place(_read_record()):
        return PrepareResult("ready")
    import _cctally_db as db

    path = old_store_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    # Asked for and waited for without any lock: a reader finishes its unit.
    with db._keeper_yield_request(path) as deadline:
        if _is_file(path) and db._await_family_drained(path, min(
                deadline, time.monotonic() + _DRAIN_SECONDS)) != set():
            return PrepareResult("waiting", "open")
        with _every_lock() as held:
            if not held:
                return PrepareResult("waiting", "locked")
            if _is_file(path) and db._db_family_open_pids(path) != set():
                return PrepareResult("waiting", "open")
            _set_aside()
    return PrepareResult("ready")


@contextlib.contextmanager
def _every_lock() -> Iterator[bool]:
    import _cctally_transcript_lifecycle as lifecycle

    locks = [ProviderLock(provider, _LOCK_PATIENCE)
             for provider in _store.PROVIDERS]
    with lifecycle._maintenance() as held:
        try:
            yield held and all(lock.acquire() for lock in locks)
        finally:
            for lock in reversed(locks):
                lock.release()


def _set_aside() -> None:
    """The caller holds every lock, and nobody has the store open."""
    import _cctally_db as db

    path, folder = old_store_path(), old_store_path().parent
    record = _read_record()
    if record is None:
        record = {"schemaVersion": RECORD_VERSION, "kind": "retired",
                  "moves": [], "sources": [], "quarantined": [],
                  "earlier": _earlier_record()}
        record["quarantined"] += _quarantined_by(record["earlier"])
    record["quarantined"] += _finish_quarantine(record)
    if record["moves"]:
        _finish_moves(record)
    if any(_is_file(path.with_name(path.name + suffix))
           for suffix in _FAMILY):
        number = 1 + max((int(found[1]) for found in map(
            _ASIDE.fullmatch, [*os.listdir(folder), *record["sources"]])
            if found), default=0)
        name = f"conversations-old-{number}.db"
        record["moves"] = [
            {"from": path.name + suffix, "to": name + suffix}
            for suffix in _FAMILY
            if _is_file(path.with_name(path.name + suffix))]
        if _is_file(path):
            record["sources"] = [*record["sources"], name]
        _write_record(record)
        _index._reached("record")
        _empty_log(path)
        _index._reached("log")
        _finish_moves(record)
    elif not path.is_dir():
        _write_record(record)
        _index._reached("record")
    path.mkdir(mode=0o700, exist_ok=True)
    db._fsync_directory(folder)
    _index._reached("folder")
    _write_record({**record, "moves": []})
    _index._reached("done")


def _finish_moves(record: dict[str, Any]) -> None:
    """Give every listed file its new name that has not got it yet. A file at
    an old name whose new one is taken is a later store, which gets a name of
    its own. While the database is still there it is this store's: an older
    version wrote to it since, and the log that moved does not fit any more."""
    import _cctally_db as db

    path = old_store_path()
    folder = path.parent
    waits = _is_file(path) and any(
        move["from"] == path.name and not os.path.lexists(folder / move["to"])
        for move in record["moves"])
    for move in record["moves"]:
        old, new = folder / move["from"], folder / move["to"]
        if _is_file(old) and (waits or not os.path.lexists(new)):
            os.replace(old, new)
            db._fsync_directory(folder)
            _index._reached("renamed")


def _empty_log(path: Path) -> None:
    """Bring the log into the database, so that one file holds everything.
    What cannot be emptied moves with its database."""
    try:
        with contextlib.closing(sqlite3.connect(
                f"{path.resolve().as_uri()}?mode=rw", uri=True,
                isolation_level=None)) as conn:
            conn.execute("PRAGMA busy_timeout = 2000")
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
    except sqlite3.Error:
        return


def _quarantined_by(earlier: Any) -> list[str]:
    """The folder of a store that an unfinished recovery had put away."""
    place = earlier.get("quarantineDir") if isinstance(earlier, dict) else None
    return _known_incident(place)


def _finish_quarantine(record: dict[str, Any]) -> list[str]:
    """Finish the renames of a quarantine that was cut short. The store that
    they put away is one more source."""
    import _cctally_db as db

    pending = _pending_quarantine()
    if not pending.exists():
        return []
    try:
        place = json.loads(pending.read_text("utf-8"))["incidentPath"]
    except (OSError, ValueError, TypeError, KeyError):
        place = None
    try:
        place = str(db.quarantine_db_family(old_store_path(), strict=True))
    except OSError:
        # What it had moved stays there, the rest is set aside from here.
        with contextlib.suppress(OSError):
            record["earlierQuarantine"] = pending.read_text(
                "utf-8", errors="replace")
        _write_record(record)
        pending.unlink()
    return [one for one in _known_incident(place)
            if one not in record["quarantined"]]


def _known_incident(place: Any) -> list[str]:
    """The name of an incident's folder, when it is one of this data folder."""
    root = Path(_cctally_core.APP_DIR) / "quarantine"
    if not isinstance(place, str):
        return []
    name = Path(place).name
    return [name] if (root / name / old_store_path().name).is_file() else []


# --- the old sources ----------------------------------------------------------

class CutoverPending(Exception):
    """The account of the time before accounts is not in the journal yet."""


def _progress(kept: sqlite3.Connection, name: str, part: str) -> dict:
    return _kept.get_progress(kept, f"old:{name}", part) or {}


def _note_progress(kept: sqlite3.Connection, name: str, part: str,
                   value: dict) -> None:
    _kept.set_progress(kept, f"old:{name}", part, value)


def _places() -> list[tuple[str, str, Path]]:
    """Name, kind and database of every old source, whether it is still there
    or not, except the tables of cache.db."""
    record = _read_record() or {"sources": [], "quarantined": []}
    folder = old_store_path().parent
    return [(name, "family", folder / name) for name in record["sources"]] + [
        (f"quarantine/{name}", "quarantined",
         folder / "quarantine" / name / old_store_path().name)
        for name in record["quarantined"]]


_CACHE_TABLES = "cache.db"


def _has_cache_tables() -> bool:
    import _cctally_db as db

    path = Path(_cctally_core.CACHE_DB_PATH)
    if not path.is_file():
        return False
    with _index._accounting_read(), contextlib.closing(
            _store.connect(path, "ro")) as conn:
        names = tuple(db.OLD_TRANSCRIPT_TABLES.values())
        return conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name IN ("
            f"{', '.join('?' * len(names))}) LIMIT 1",
            names).fetchone() is not None


def old_sources(kept: sqlite3.Connection) -> list[OldSource]:
    """Every old source, in the order in which they are asked: the family that
    was in use before one that a recovery had put away, and what a store from
    before the split left in cache.db between them."""
    places = _places()
    if (_has_cache_tables() or _progress(kept, _CACHE_TABLES, "source")):
        at = sum(kind == "family" for _, kind, _ in places)
        places.insert(at, (_CACHE_TABLES, "cache_tables",
                           Path(_cctally_core.CACHE_DB_PATH)))
    found = []
    for name, kind, path in places:
        state = "aside"
        if _progress(kept, name, "source").get("state") == "removed":
            state = "removed"
        elif all(_progress(kept, name, provider).get("done")
                 for provider in _store.PROVIDERS):
            state = "imported"
        found.append(OldSource(name, kind, path, state))
    return found


def _is_there(source: OldSource) -> bool:
    return (_has_cache_tables() if source.kind == "cache_tables"
            else source.path.is_file())


def outstanding(kept: sqlite3.Connection, provider: str) -> list[OldSource]:
    """The sources that this provider has yet to take over. One that is gone
    without having been removed from here has nothing left to give."""
    return [source for source in old_sources(kept) if source.state == "aside"
            and not _progress(kept, source.name, provider).get("done")
            and _is_there(source)]


def will_make_room(kept: sqlite3.Connection) -> bool:
    """Whether a whole store of an older version is on the disk that goes once
    both providers have taken it over."""
    return not _kept.damaged_stores() and any(
        source.kind == "family" and source.state != "removed"
        and _is_there(source)
        and not any(_progress(kept, source.name, provider).get("unreadable")
                    for provider in _store.PROVIDERS)
        for source in old_sources(kept))


def note_sources(kept: sqlite3.Connection) -> None:
    """Remember which file each source is, and which transcripts were read
    before it was there to be asked about them."""
    for source in old_sources(kept):
        if not _progress(kept, source.name, "source"):
            _note_progress(kept, source.name, "source", {
                "state": "aside", "kind": source.kind,
                "file": _file_identity(source.path),
                "since": kept.execute(
                    "SELECT coalesce(max(id), 0) FROM incarnation"
                    ).fetchone()[0]})


def _open_old(source: OldSource) -> OldStore:
    old = OldStore(source, _cutover_account)
    if old.needs_cutover():
        try:
            _cutover_account()
        except BaseException:
            old.close()
            raise
    return old


_cutover: dict[Path, str | None] = {}


def _cutover_account() -> str | None:
    """The Claude account that was in use when accounts began. Opening
    stats.db writes it into the journal, when nothing did so far."""
    import _cctally_journal as journal
    from _cctally_db import DowngradeDetected
    from _lib_accounts import UNATTRIBUTED

    folder = Path(_cctally_core.APP_DIR)
    if folder not in _cutover:
        try:
            account = journal.find_accounts_cutover_op()
            if account is None:
                _cctally_core._cctally().open_db().close()
                account = journal.find_accounts_cutover_op()
        except (OSError, sqlite3.Error, DowngradeDetected) as exc:
            raise CutoverPending(str(exc)) from exc
        _cutover[folder] = None if account == UNATTRIBUTED else account
    return _cutover[folder]


# --- the accounts of what is read ---------------------------------------------

class OldAccounts:
    """What the old stores say about the files that an ingest reads."""

    def __init__(self, sources: Iterable[OldSource]):
        self._stores: list[OldStore] = []
        try:
            for source in sources:
                self._stores.append(_open_old(source))
        except BaseException:
            self.close()
            raise
        self._moved: list[dict[str, list[str]]] | None = None
        self._files: list[OldFile] = []
        self._source: SourceRef | None = None

    def close(self) -> None:
        for store in self._stores:
            store.close()

    def start(self, source: SourceRef) -> None:
        """The questions that follow are about this file."""
        self._source = source
        self._files = []
        for at, store in enumerate(self._stores):
            found = store.old_file(source.path)
            if not found.is_known:
                # A file that moved is known by its name.
                for path in self._names(at).get(
                        os.path.basename(source.path), ()):
                    if not os.path.lexists(path):
                        found = store.old_file(path)
                        break
            if found.is_known:
                self._files.append(found)

    def _names(self, at: int) -> dict[str, list[str]]:
        if self._moved is None:
            self._moved = []
            for store in self._stores:
                names: dict[str, list[str]] = {}
                with contextlib.suppress(OldStoreUnreadable):
                    for path in store.claude_paths():
                        names.setdefault(os.path.basename(path), []).append(
                            path)
                self._moved.append(names)
        return self._moved[at]

    def _begins_as(self, old: OldFile) -> bool:
        return _sources.begins_with(self._source, old.committed,
                                    old.prefix_hash)

    def answer(self, one) -> AccountAnswer | None:
        """Whose this parsed record is; None when no old store knew its file.
        The first store that has evidence decides."""
        unknown = None
        for old in self._files:
            found = old.answer(
                one.row.conversation_key, one.row.uuid, one.offset, one.digest,
                one.row.timestamp_utc, self._begins_as)
            if found.kind in ("recorded", "gap"):
                return found
            if found.kind == "unknown":
                unknown = found
        return unknown

    def left_over(self, incarnation: str) -> list[tuple]:
        """What nobody asked for of the files at hand, when their last record
        was read: arguments for `keep_evidence`."""
        found = []
        for old in self._files:
            if not old.left_over(ANY_BYTES):
                continue
            if old.path == self._source.path and old.is_proven(
                    self._begins_as):
                # It is the same file: an incarnation of its own would hide
                # what was found for the other records.
                found.append((incarnation, old.left_over(ANY_BYTES), 0, None))
            else:
                found.append(_evidence_of(old))
        return found


def _evidence_of(old: OldFile) -> tuple:
    """Everything that is left of one file's evidence, under the incarnation
    that it had, with what a later reader recognizes the file by."""
    proven = bool(old.committed and old.prefix_hash)
    entries = old.left_over(ANY_BYTES if proven else UNPROVEN_BYTES)
    incarnation = old.incarnation or "old:" + hashlib.sha256(
        f"{old.store.source.name}\0{old.path}".encode(
            "utf-8", "surrogatepass")).hexdigest()[:32]
    inode, size, mtime = old.stat
    cursor = FileCursor(
        old.path, inode=inode, size_bytes=size, mtime_ns=mtime,
        committed_offset=old.committed, prefix_proof=old.prefix_hash
        ) if proven else FileCursor(old.path)
    return incarnation, entries, old.end(entries), cursor


def keep_evidence(kept: sqlite3.Connection, incarnation: str,
                  entries: list, high_water: int,
                  cursor: FileCursor | None) -> None:
    if entries:
        _kept.put_exact(kept, incarnation, entries)
    if cursor is not None:
        _kept.extend_ranges(kept, incarnation, [], high_water, cursor)


# --- taking a source over -----------------------------------------------------

#: What one step of the takeover writes at most.
_STEP_BYTES = 8 * 1024 * 1024
_STEP_ROWS = 5000
_STEP_PATHS = 50


@dataclasses.dataclass
class _Copies:
    """Rows that no original has, until they are written."""
    rows: dict[_kept.KeptSource, list[_kept.KeptRecord]] = dataclasses.field(
        default_factory=dict)
    names: set[tuple] = dataclasses.field(default_factory=set)
    size: int = 0
    count: int = 0

    def add(self, source: _kept.KeptSource, offset: int, data: bytes) -> None:
        self.rows.setdefault(source, []).append(
            _kept.KeptRecord(offset, data))
        self.size += len(data)
        self.count += 1

    def is_full(self) -> bool:
        return (self.size >= _STEP_BYTES or self.count >= _STEP_ROWS
                or len(self.rows) >= _STEP_PATHS)


class _Takeover:
    """One provider's part of one old source, from where it stopped.

    First the accounts of files that nobody can read, then the text that no
    original has. What is kept and the place in the old source are committed
    before the index gets it: an ordinary ingest of the copies does that, once
    all of them are there.
    """

    def __init__(self, index: Index, kept: sqlite3.Connection,
                 source: OldSource, lock, stop: Callable[[], bool],
                 told: Callable[[float], None] = lambda share: None):
        self.index = index
        self.conn = index.conn
        self.kept = kept
        self.source = source
        self.provider = index.provider
        self.lock = lock
        self.stop = stop
        self.told = told
        self.window = _retention.Window.today()
        self.state = _progress(kept, source.name, self.provider) or {
            "stage": "accounts" if self.provider == "claude" else "text",
            "at": None, "unreadable": 0, "reason": None, "kept": 0}
        self.moved_on = False
        self.copies = _Copies()
        self._uuids: collections.OrderedDict = collections.OrderedDict()
        self._newest: dict[str | None, str | None] = {}
        self._files: collections.OrderedDict = collections.OrderedDict()

    def run(self) -> bool:
        """Go on until the end or a stop. Returns whether it got further."""
        with _open_old(self.source) as self.old:
            if self.state["unreadable"]:
                self.old.unreadable[self.state["reason"]] = self.state[
                    "unreadable"]
            if self.state["stage"] == "accounts" and self._accounts():
                self._commit(stage="text", at=None, seen=0, of=None)
            if self.state["stage"] == "text" and self._text():
                self._commit(stage="done", done=True, at=None)
        return self.moved_on

    def _count_steps(self, steps: Callable[[], Iterable]) -> None:
        """How many steps this stage has, once: only an index is read."""
        if self.state.get("of") is None:
            try:
                self.state["of"] = sum(1 for _ in steps())
            except OldStoreUnreadable:
                self.state["of"] = 0
            self.state.setdefault("seen", 0)

    def _tell(self) -> None:
        self.told(share_of(self.state, self.provider))

    def _commit(self, **state) -> bool:
        """Write what is waiting, then where to go on. False without a lock."""
        for source, records in self.copies.rows.items():
            if not self.lock.acquire():
                return False
            try:
                self.state["kept"] += _kept.put_copy(
                    self.kept, source, records).added
            finally:
                self.lock.release()
            _index._reached("copy")
        if not self.lock.acquire():
            return False
        try:
            if self.copies.names:
                with _store.transaction(self.conn):
                    _index.add_scrub(self.conn, self.copies.names)
            self.copies = _Copies()
            unreadable = self.old.unreadable
            self.state.update(
                state, unreadable=sum(unreadable.values()),
                reason=next(iter(unreadable), None))
            _note_progress(self.kept, self.source.name, self.provider,
                           self.state)
        finally:
            self.lock.release()
        self.moved_on = True
        self._tell()
        _index._reached("takeover")
        return True

    # -- accounts --------------------------------------------------------------

    def _accounts(self) -> bool:
        """Keep what is known about files that were not read to their end."""
        since = _progress(self.kept, self.source.name, "source").get(
            "since", 0)
        waiting: list[tuple] = []
        path, paths = None, 0

        def commit() -> bool:
            if not self.lock.acquire():
                return False
            try:
                with _store.transaction(self.kept):
                    for one in waiting:
                        keep_evidence(self.kept, *one)
                    self.state["at"] = path
                    _note_progress(self.kept, self.source.name, self.provider,
                                   self.state)
            finally:
                self.lock.release()
            waiting.clear()
            self.moved_on = True
            self._tell()
            _index._reached("evidence")
            return True

        self._count_steps(self.old.claude_paths)
        try:
            for path in self.old.claude_paths(self.state["at"] or ""):
                paths += 1
                self.state["seen"] += 1
                current = self._read_with_it(path, since)
                if current is not True:
                    old = self.old.old_file(path)
                    one = _evidence_of(old)
                    if current is not None:
                        # Read before this source was there: a stamp finds its
                        # record under the incarnation that it has now.
                        bare = (ANY_BYTES, UNPROVEN_BYTES)
                        waiting.append((current, [
                            entry for entry in one[1]
                            if entry.digest not in bare], 0, None))
                        one = one[0], [entry for entry in one[1]
                                       if entry.digest in bare], 0, None
                    if one[1] or one[2]:
                        waiting.append(one)
                if (len(waiting) >= _STEP_PATHS or paths % 1000 == 0
                        or self.stop()):
                    if not commit() or self.stop():
                        return False
        except OldStoreUnreadable:
            # What is left cannot be found; the file stays for that reason.
            pass
        return path is None or commit()

    def _read_with_it(self, path: str, since: int) -> bool | str | None:
        """True when the ingest read this file and asked this source about
        every record. Else its incarnation, when it was read before that, or
        None."""
        row = self.conn.execute(
            "SELECT incarnation, at_end = 1 AND last_error IS NULL FROM file "
            "WHERE path = ? AND kept_source = 0", (path,)).fetchone()
        if row is None or row[0] is None or not row[1]:
            return None
        return True if self.kept.execute(
            "SELECT 1 FROM incarnation WHERE key = ? AND id > ?",
            (row[0], since)).fetchone() else row[0]

    # -- text --------------------------------------------------------------------

    def _text(self) -> bool:
        read = self._claude if self.provider == "claude" else self._codex
        at = self.state["at"]
        numbered = at is not None and at[0] == "number"
        if self.provider == "claude" and not self.old.in_order():
            numbered = True
        try:
            if not numbered:
                return read(at)
        except OldStoreUnreadable:
            # The index led nowhere: look at every row instead.
            self.copies = _Copies()
            at = None
            self.state.update(seen=0, of=None)
        return self._by_number(at[1] if at else 0)

    def _claude(self, at: list | None) -> bool:
        self._count_steps(lambda: self.old.sessions(None))
        for session in self.old.sessions(at and at[1]):
            self.state["seen"] += 1
            known = self._readable(session)
            for uuid, row_id in self.old.messages_of(session):
                if _store.packed_uuid(uuid) in known:
                    continue
                row = self.old.message(row_id)
                if row is not None:
                    self._keep(row)
                if self.copies.is_full() and not self._commit():
                    return False
            if self.copies.is_full() or self.stop():
                if (not self._commit(at=["session", session])
                        or self.stop()):
                    return False
        self._titles()
        return True

    def _codex(self, at: list | None) -> bool:
        self._rollouts = self._rollouts_here()
        self._count_steps(lambda: self.old.codex_paths(""))
        for path in self.old.codex_paths(at[1] if at else ""):
            self.state["seen"] += 1
            seen: collections.Counter = collections.Counter()
            here = self._identities(path)
            for row in self.old.codex_rows(path):
                seen[row.identity] += 1
                if not here.has(row.identity, seen[row.identity]):
                    self._keep(row, seen[row.identity])
                if self.copies.is_full() and not self._commit():
                    return False
            if self.copies.is_full() or self.stop():
                if not self._commit(at=["path", path]) or self.stop():
                    return False
        return True

    def _by_number(self, at: int) -> bool:
        """The same for a store without a usable index. Equal records of a
        rollout are not counted then: a store like that is never removed. What
        was kept before, with its number, stays as it is."""
        kept_of: tuple[str | None, set[int]] = None, set()
        if self.provider == "codex":
            self._rollouts = self._rollouts_here()
        self.state["of"] = self.old.last_number(self.provider)
        for row in self.old.by_number(self.provider, at):
            self.state["seen"] = row.row_id
            if self.provider == "claude":
                covered = _store.packed_uuid(
                    row.identity) in self._readable(row.key)
            else:
                covered = self._identities(row.path).has(row.identity, 1)
            if not covered:
                if kept_of[0] != row.path:
                    kept_of = row.path, _kept.kept_offsets(
                        self.kept, self.provider, row.path,
                        f"old:{self.source.name}")
                if row.offset not in kept_of[1]:
                    self._keep(row)
            if self.copies.is_full() or self.stop():
                if (not self._commit(at=["number", row.row_id])
                        or self.stop()):
                    return False
        if self.provider == "claude":
            self._titles()
        return True

    def _readable(self, session: str | None) -> set:
        """The uuids of this conversation that an original, or an earlier copy,
        has in the index."""
        if session not in self._uuids:
            self._uuids[session] = {uuid for uuid, in self.conn.execute(
                "SELECT r.uuid FROM record r JOIN file f ON f.id = r.file_id "
                "WHERE r.conversation_id IS (SELECT id FROM conversation "
                "WHERE key = ?) AND f.source_state = 'present' "
                "AND r.uuid IS NOT NULL", (session,))}
            while len(self._uuids) > 16:
                self._uuids.popitem(last=False)
        self._uuids.move_to_end(session)
        return self._uuids[session]

    def _rollouts_here(self) -> dict[str, list[int]]:
        found: dict[str, list[int]] = {}
        for number, path in self.conn.execute(
                "SELECT id, path FROM file WHERE source_state = 'present' "
                "AND unindexed = 0"):
            found.setdefault(_sources.rollout_identity(path), []).append(
                number)
        return found

    def _identities(self, path: str) -> "_Identities":
        name = _sources.rollout_identity(path)
        if name not in self._files:
            self._files[name] = _Identities(
                self.conn, self._rollouts.get(name, ()))
            while len(self._files) > 8:
                self._files.popitem(last=False)
        self._files.move_to_end(name)
        return self._files[name]

    # -- a row that no original has ----------------------------------------------

    def _expired(self, row: OldRow) -> bool:
        key = row.key if row.key is not None else f"\0{row.path}"
        if key not in self._newest:
            known = self.conn.execute(
                "SELECT max(coalesce(newest_record_utc, ''), coalesce(("
                "SELECT max(timestamp_utc) FROM record "
                "WHERE conversation_id = conversation.id), '')) "
                "FROM conversation WHERE key = ?", (row.key,)).fetchone()
            try:
                self._newest[key] = max(
                    known[0] if known else "",
                    self.old.newest_of(self.provider, row) or "") or None
            except OldStoreUnreadable:
                # It may be inside the window: too much is kept, not too little.
                self._newest[key] = None
        return self.window.expired(self._newest[key])

    def _keep(self, row: OldRow, number: int = 1) -> None:
        """``number`` counts the equal records of a rollout up to this one."""
        if self._expired(row):
            # An original that was read gave its folders itself.
            if self.provider == "claude" and not self.conn.execute(
                    "SELECT 1 FROM file WHERE path = ? AND kept_source = 0 "
                    "AND source_state = 'present' AND at_end = 1",
                    (row.path,)).fetchone():
                body = self._body(row)
                if body is not None and body["row"]["cwd"]:
                    # An export hides this folder as long as costs name it.
                    self.copies.names.add((
                        "message", body["row"]["cwd"], None, body["account"],
                        None))
            return
        body = self._body(row)
        if body is not None:
            if self.provider == "codex":
                body["number"] = number
            self.copies.add(self._copy_of(row.path, body), row.offset,
                            packed(body))

    def _body(self, row: OldRow) -> dict | None:
        if self.provider == "codex":
            return self.old.codex_body(row)
        return self.old.claude_body(row, self._old_file(row.path).account_of)

    def _old_file(self, path: str) -> OldFile:
        if path not in self._files:
            self._files[path] = self.old.old_file(path)
            while len(self._files) > 16:
                self._files.popitem(last=False)
        self._files.move_to_end(path)
        return self._files[path]

    def _copy_of(self, path: str, body: dict) -> _kept.KeptSource:
        origin = f"old:{self.source.name}"
        if self.provider == "codex":
            return _kept.KeptSource(
                "codex", path, origin, "legacy", origin,
                source_root_key=body["event"]["source_root_key"],
                identity_path=path)
        root = next((root for root in self._roots()
                     if path.startswith(root + os.sep)), None)
        return _kept.KeptSource(
            "claude", path, self._old_file(path).incarnation or origin,
            "legacy", origin, ("lines", "media"), source_root_key=root)

    def _roots(self) -> list[str]:
        if not hasattr(self, "_known_roots"):
            self._known_roots = _sources.adapter("claude").roots()
        return self._known_roots

    def _titles(self) -> None:
        """Keep the titles that no original gives its conversation."""
        for session, title, path, offset in self.old.titles():
            if self._wants_title(session, path):
                source = self._copy_of(path, {})
                self.copies.add(dataclasses.replace(
                    source, incarnation=f"title:{source.origin}"),
                    offset, packed({"session_id": session, "title": title}))

    def _wants_title(self, session: str, path: str) -> bool:
        row = self.conn.execute(
            "SELECT id, EXISTS (SELECT 1 FROM file_title t JOIN file f "
            "ON f.id = t.file_id WHERE t.conversation_id = conversation.id "
            "AND f.source_state = 'present') FROM conversation WHERE key = ?",
            (session,)).fetchone()
        if row is not None and row[1]:
            return False
        with contextlib.suppress(OldStoreUnreadable):
            if row is None and not self.old.messages_of(session):
                return False
        return not self._expired(OldRow(0, path, 0, session, None, None))


class _Identities:
    """How often each record of a rollout is in one of its files."""

    def __init__(self, conn: sqlite3.Connection, files: Iterable[int]):
        self._conn = conn
        self._files = tuple(files)
        self._exact = self._count(lambda stamp: stamp)
        self._loose: collections.Counter | None = None

    def _count(self, spelled: Callable[[str], Any]) -> collections.Counter:
        found: collections.Counter = collections.Counter()
        for number in self._files:
            one: collections.Counter = collections.Counter()
            for stamp, *rest in self._conn.execute(
                    "SELECT timestamp_utc, "
                    "(SELECT value FROM word WHERE id = record_type_no), "
                    "(SELECT value FROM word WHERE id = event_type_no), "
                    "call_id FROM record WHERE file_id = ?", (number,)):
                one[spelled(stamp), *rest] += 1
            found |= one
        return found

    def has(self, identity: tuple, times: int) -> bool:
        if not self._files or self._exact[identity] >= times:
            return bool(self._files)
        # An older version may have written the same time in another way.
        if self._loose is None:
            self._loose = self._count(lambda stamp: instant(stamp) or stamp)
        stamp, *rest = identity
        return self._loose[instant(stamp) or stamp, *rest] >= times


def take_over(index: Index, kept: sqlite3.Connection, lock, *,
              stop: Callable[[], bool],
              told: Callable[[], None] = lambda: None) -> bool:
    """Go on with the first source that this provider has yet to take over.
    Called once every transcript that can be read is in the index, and again
    after the copies that it made are. ``told`` is called when `share_taken`
    has changed. Returns whether anything was done."""
    note_sources(kept)
    for source in outstanding(kept, index.provider):
        return _Takeover(index, kept, source, lock, stop,
                         lambda share: told()).run()
    return False


def share_of(state: dict, provider: str) -> float:
    """How far one source is, from its progress. Its accounts and its text
    count as one half each."""
    if state.get("done"):
        return 1.0
    part = min(1.0, state.get("seen", 0) / state["of"]
               ) if state.get("of") else 0.0
    if provider != "claude":
        return part
    return part / 2 if state.get("stage", "accounts") == "accounts" else (
        0.5 + part / 2)


def share_taken(kept: sqlite3.Connection, provider: str) -> float | None:
    """How much of the old sources this provider has taken over; None when
    there is none, or they are all gone."""
    shares = [share_of(_progress(kept, source.name, provider), provider)
              for source in old_sources(kept)
              if source.state != "removed" and _is_there(source)]
    return sum(shares) / len(shares) if shares else None


def is_taken_over(kept: sqlite3.Connection, origin: str,
                  provider: str) -> bool:
    """Whether every copy from this origin is there, so that it can be read."""
    return bool(_progress(kept, origin.removeprefix("old:"), provider).get(
        "done"))


# --- a record that an original has again ----------------------------------------

def drop_healed(index: Index, kept: sqlite3.Connection, lock) -> bool:
    """Drop the kept rows that an original has: a file that could not be read
    is back, or another one of the conversation has the message. Called when
    something was read. Returns whether there was one."""
    copies = [copy for copy in _kept.kept_sources(kept, index.provider)
              if copy.source.representation == "legacy"]
    if not copies:
        return False
    covered = _Covered(index)
    healed = False
    for copy in copies:
        number = _index.file_number(index.conn, _retention.kept_ref(copy))
        if number is None:
            continue
        try:
            rows = covered.rows(kept, copy, number)
        except _kept.KeptCopyError:
            # Which of its rows the original has cannot be told.
            continue
        damaged = False
        for at in range(0, len(rows), _STEP_ROWS):
            part = rows[at:at + _STEP_ROWS]
            if not lock.acquire():
                return healed
            try:
                with _store.transaction(index.conn):
                    _store.remove_records(
                        index.conn, [row_id for row_id, _ in part
                                     if row_id is not None])
                index.committed()
                _index._reached("healed")
                _kept.drop_kept_records(kept, copy.source_id,
                                        [offset for _, offset in part])
            except _kept.KeptCopyError:
                # Out of view it is; the copy stays as it is.
                damaged = True
            finally:
                lock.release()
            healed = True
        if rows and len(rows) == copy.records and not damaged:
            _retention.forget_file(index, number, lock)
    return healed


class _Covered:
    """Which records of a copy an original in the index has as well."""

    def __init__(self, index: Index):
        self.conn = index.conn
        self.provider = index.provider
        self._found: dict[Any, Any] = {}
        self._rollouts: dict[str, list[int]] | None = None

    def rows(self, kept: sqlite3.Connection, copy: _kept.KeptCopy,
             number: int) -> list[tuple[int | None, int]]:
        """Record and offset of each. A title has no record."""
        if self.provider == "codex":
            return self._codex(kept, copy, number)
        rows = [(row_id, offset) for row_id, offset, key, uuid in
                self.conn.execute(
                    "SELECT id, offset, conversation_id, uuid FROM record "
                    "WHERE file_id = ?", (number,))
                if uuid in self._uuids(key)]
        if copy.source.incarnation.startswith("title:"):
            rows += [(None, offset) for offset, in self.conn.execute(
                "SELECT t.byte_offset FROM file_title t WHERE t.file_id = ? "
                "AND EXISTS (SELECT 1 FROM file_title o JOIN file f "
                "ON f.id = o.file_id WHERE o.conversation_id = "
                "t.conversation_id AND f.kept_source = 0 "
                "AND f.source_state = 'present')", (number,))]
        return rows

    def _uuids(self, conversation: int | None) -> set:
        if conversation not in self._found:
            self._found[conversation] = {uuid for uuid, in self.conn.execute(
                "SELECT r.uuid FROM record r JOIN file f ON f.id = r.file_id "
                "WHERE r.conversation_id IS ? AND f.kept_source = 0 "
                "AND f.source_state = 'present' AND r.uuid IS NOT NULL",
                (conversation,))}
        return self._found[conversation]

    def _codex(self, kept, copy, number) -> list[tuple[int, int]]:
        if self._rollouts is None:
            self._rollouts = {}
            for file_id, path in self.conn.execute(
                    "SELECT id, path FROM file WHERE kept_source = 0 "
                    "AND source_state = 'present' AND unindexed = 0"):
                self._rollouts.setdefault(_sources.rollout_identity(path),
                                          []).append(file_id)
        originals = self._rollouts.get(
            _sources.rollout_identity(copy.source.path))
        if not originals:
            return []
        there = _Identities(self.conn, originals)
        places = {}
        for row_id, offset, *identity in self.conn.execute(
                "SELECT id, offset, timestamp_utc, "
                "(SELECT value FROM word WHERE id = record_type_no), "
                "(SELECT value FROM word WHERE id = event_type_no), "
                "call_id FROM record WHERE file_id = ?", (number,)):
            if there.has(tuple(identity), 1):
                places[offset] = row_id, tuple(identity)
        found = []
        for record in _kept.read_copy(kept, copy.source_id, list(places)):
            row_id, identity = places[record.offset]
            # How many equal ones there were up to this one.
            if there.has(identity, json.loads(record.data)["number"]):
                found.append((row_id, record.offset))
        return found


# --- removing a source ----------------------------------------------------------

def remove_old_sources(kept: sqlite3.Connection, *,
                       stop: Callable[[], bool]) -> bool:
    """Delete every old source of which nothing is needed any more. Returns
    whether one went.

    That is so when both providers serve, both have taken it over, every row
    of it could be read, and every copy made from it can be. A quarantined
    store keeps the expiry that it has. Nothing goes while a damaged kept
    store lies there: whoever repairs it may need the old one."""
    pointer = _store.read_pointer() or {}
    if (not all(provider in pointer for provider in _store.PROVIDERS)
            or _kept.damaged_stores()):
        return False
    removed = False
    sources = old_sources(kept)
    _release_quarantined([source for source in sources if source.kind
                          == "quarantined" and source.state == "imported"])
    for source in sources:
        if (source.state != "imported" or source.kind == "quarantined"
                or any(_progress(kept, source.name, provider)["unreadable"]
                       for provider in _store.PROVIDERS)):
            continue
        if not _copies_are_whole(kept, source, stop) or stop():
            continue
        if source.kind == "family":
            done = _remove_family(kept, source)
        else:
            done = _remove_tables(source, stop)
        if done:
            _note_progress(kept, source.name, "source", {
                **_progress(kept, source.name, "source"), "state": "removed"})
            removed = True
    return removed


def _release_quarantined(sources: list[OldSource]) -> None:
    """Say in the record that these were taken over: until it does, `db prune`
    leaves them alone (`_cctally_retention._read_control_markers`)."""
    names = [source.path.parent.name for source in sources]
    record = _read_record()
    if record is None or set(names) <= set(record.get("imported", ())):
        return
    with _every_lock() as held:
        record = _read_record()
        if held and record is not None:
            _write_record({**record, "imported": names})


def _copies_are_whole(kept: sqlite3.Connection, source: OldSource,
                      stop: Callable[[], bool]) -> bool:
    """Read every copy from this source back. After a stop the next visit goes
    on behind the last one: a copy that was accepted does not change."""
    before = _progress(kept, source.name, "source")
    now = dict(before)
    now.setdefault("whole_up_to", 0)
    whole = True
    for copy in _kept.kept_sources(kept):
        if (copy.source.origin != f"old:{source.name}"
                or copy.source_id <= now["whole_up_to"]):
            continue
        if stop():
            whole = False
            break
        try:
            collections.deque(_kept.read_copy(kept, copy.source_id), 0)
        except _kept.KeptCopyError as exc:
            now["reason"], whole = str(exc), False
            break
        now["whole_up_to"] = copy.source_id
    if now != before:
        _note_progress(kept, source.name, "source", now)
    return whole


def _file_identity(path: Path) -> list[int] | None:
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return None
    # A device number is given anew at every mount.
    return [st.st_ino, st.st_size, st.st_mtime_ns]


def _is_same_file(now: list[int], then: list[int] | None) -> bool:
    """``cctally data-dir move`` copies this file to another disk: it gets
    another inode there, and FAT keeps its time in steps of two seconds."""
    return (then is not None and now[1] == then[1]
            and abs(now[2] - then[2]) <= 2 * 10 ** 9)


def _remove_family(kept: sqlite3.Connection, source: OldSource) -> bool:
    """Delete one renamed store, by name, the database last."""
    import _cctally_db as db

    path = source.path
    if not _ASIDE.fullmatch(path.name) or path.parent != (
            old_store_path().parent):
        raise ValueError(f"not a store that was set aside: {path.name}")
    if db._await_family_drained(
            path, time.monotonic() + _DRAIN_SECONDS) != set():
        return False
    with _every_lock() as held:
        if not held or db._db_family_open_pids(path) != set():
            return False
        now = _file_identity(path)
        if now is not None and not _is_same_file(now, _progress(
                kept, source.name, "source").get("file")):
            return False
        for suffix in _FAMILY:
            path.with_name(path.name + suffix).unlink(missing_ok=True)
            _index._reached("removing")
        db._fsync_directory(path.parent)
    return True


def _remove_tables(source: OldSource, stop: Callable[[], bool]) -> bool:
    """Drop the renamed tables of cache.db, some rows at a time: freeing a
    large table at once would hold the lock of the accounting for minutes."""
    import _cctally_db as db
    from _lib_cache_writer_lock import (acquire_cache_writer_flocks,
                                        release_cache_writer_flocks)

    conn = _store.connect(source.path, "rw")
    # What is broken here is cache.db, and no index.
    with contextlib.closing(conn), _index._accounting_read():
        conn.execute("PRAGMA busy_timeout = 5000")
        for table in db.OLD_TRANSCRIPT_TABLES.values():
            while conn.execute(
                    "SELECT 1 FROM sqlite_schema WHERE type = 'table' "
                    "AND name = ?", (table,)).fetchone():
                if stop():
                    return False
                held = acquire_cache_writer_flocks(
                    _cctally_core.CACHE_LOCK_PATH,
                    _cctally_core.CACHE_LOCK_CODEX_PATH,
                    timeout=_LOCK_PATIENCE)
                if held is None:
                    return False
                try:
                    with _store.transaction(conn):
                        if not conn.execute(
                                f"DELETE FROM {table} WHERE rowid IN (SELECT "
                                f"rowid FROM {table} LIMIT 2000)").rowcount:
                            conn.execute(f"DROP TABLE {table}")
                finally:
                    release_cache_writer_flocks(held)
                _index._reached("dropping")
        return db.reclaim_dropped_tables(conn, stop)


def describe_old_sources(kept: sqlite3.Connection) -> list[dict[str, Any]]:
    """What is to be said about every old source that is still there."""
    found = []
    for source in old_sources(kept):
        if source.state == "removed" or not _is_there(source):
            continue
        parts = [_progress(kept, source.name, part)
                 for part in (*_store.PROVIDERS, "source")]
        found.append({
            "name": source.name, "kind": source.kind, "state": source.state,
            "path": str(source.path),
            "size_bytes": None if source.kind == "cache_tables"
            else source.path.stat().st_size,
            "unreadable": sum(part.get("unreadable", 0) for part in parts),
            "reason": next(filter(None, (part.get("reason")
                                         for part in parts)), None),
            "kept": sum(part.get("kept", 0) for part in parts)})
    return found
