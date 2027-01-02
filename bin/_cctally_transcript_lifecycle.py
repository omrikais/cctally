"""The life of a transcript index: filled, published, kept up and retired.

First install, a rebuild, a new epoch or tokenizer, a damaged index, changed
Codex roots and compaction are one operation: fill the next generation and
publish it. While a published generation exists it keeps serving.

Every step that a stop can cut short leaves files that say by themselves what
is to be done next, and `finish_interrupted` looks at nothing else:

===================================  =========================================
In the data folder                   What follows
===================================  =========================================
``.transcripts-*.tmp``               nobody names it; it is removed
a generation above the active one,   it is filled further, from the cursors
not finished                         that are committed in it
the same, finished                   the rule for a publication is checked
                                     again, then the pointer names it
no readable pointer, a finished      the same for the newest finished one
generation
generations below the active one     they are deleted, the main file last
===================================  =========================================

``transcripts-repairs.json`` says when SQLite called one of these files broken.
A disk that breaks every new file gets two repairs a day, not one after the
other; what is broken then stays, and says so.

Locks, always in this order: the provider's owner lock (one fill or visit at a
time), maintenance, Claude, Codex. Nobody waits for one of them while holding
a later one. A new file is on the disk before the pointer names it, and an old
one goes only after that.
"""
from __future__ import annotations

import contextlib
import dataclasses
import datetime as dt
import fcntl
import json
import math
import os
import re
import shutil
import sqlite3
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Iterator

import _cctally_core
import _cctally_transcript_index as _index
import _cctally_transcript_migration as _migration
import _cctally_transcript_retention as _retention
import _lib_codex_rollout_container as _rc
import _lib_transcript_kept as _kept
import _lib_transcript_sources as _sources
import _lib_transcript_store as _store
import _lib_wal_checkpoint as _checkpoint
from _cctally_transcript_index import Index, ProviderLock
from _cctally_transcript_retention import RetentionResult, Window
from _lib_transcript_sources import BatchLimits, Discovery, SourceRef
from _lib_transcript_store import (FileCursor, IndexRef, TranscriptStoreState)

#: Nobody waits for these: they share the allowance of background writing, and
#: one of them starts at most once in this time.
PACED_REASONS = ("compaction", "tokenizer")
_AUTOMATIC_REASONS = ("compaction", "tokenizer", "roots")
_AUTOMATIC_EVERY = dt.timedelta(hours=24)
_PACED_LIMITS = BatchLimits(text_bytes=2 * 1024 * 1024,
                            input_bytes=16 * 1024 * 1024)
#: What a publication may still read while it holds the locks.
LAST_READ_BYTES = 4 * 1024 * 1024
LAST_READ_FILES = 64
LAST_DERIVATIONS = 200
#: A fill stops before the disk has less than this left.
MIN_FREE_BYTES = 256 * 1024 * 1024
#: Compaction starts at this much and this share of dead search data.
DEAD_BYTES = 64 * 1024 * 1024
DEAD_SHARE = 0.30
#: The same when the index has grown to this share of its transcripts.
CROWDED_SHARE = 0.22
CROWDED_DEAD_SHARE = 0.10
#: How long one owner pass goes on by default.
PASS_SECONDS = 20.0
_LOCK_PATIENCE = 20.0
#: How long the maintenance lock is held for a provider's lock.
_INNER_PATIENCE = 2.0
_DRAIN_SECONDS = 2.0
#: Repairs that start by themselves in this time, for each index and for the
#: kept store. A rebuild that somebody asks for is none.
REPAIR_LIMIT = 2
_REPAIR_EVERY = dt.timedelta(hours=24)
_ARCHIVE_STEP_BYTES = 4 * 1024 * 1024
#: How much of a fill's work the stores of older versions count as. Reading
#: the transcripts is the rest.
_OLD_STORES_SHARE = 0.4
#: What a fill can say of itself before it is published.
_ALMOST = 0.99
#: While a provider has no index in service, readers look at the one that is
#: being filled. This often what was read so far joins their list, and a tenth
#: of the time at most goes into that.
_LIST_SECONDS, _LIST_SHARE = 10.0, 0.1
#: Beside the store of an older version the log of cache.db is emptied when it
#: has reached this size, and looked at this often.
_ROOM_LOG_BYTES, _ROOM_SECONDS = 4 * 1024 * 1024, 10.0
#: In the kept store's progress: what keeps an owner's visits from their work.
TROUBLE = "trouble"

#: What keeps the work on an index from its end, for a person to read. The
#: states come from `FillResult`, `OwnerPassResult` and `state_of`.
STATES = {
    "busy": "another process is writing it",
    "absent": "a file of it is missing",
    "newer": "it belongs to a newer cctally",
    "disk_full": "the disk has no room for it",
    "damaged": "its file broke again after today's repairs",
    "accounting_damaged": "cache.db is damaged",
    "accounts_unread": "the login that older conversations belong to cannot "
                       "be read now (stats.db)",
    "copy_damaged": "a kept copy of a deleted transcript is damaged",
    "changed": "it changed again and again while it was read; try again",
    "waiting": "some transcripts wait for the accounting of their provider",
    "old_store": "another cctally process still has the conversations.db of "
                 "an older version open; restart that process",
    "no_fts5": "it has a full-text search, and the SQLite of this Python "
               "cannot add to it (no FTS5); run cctally with a Python that "
               "can",
}

_TEMPORARY = re.compile(
    r"\.transcripts-(?:(?:claude|codex)-[1-9]\d*\.db|active\.json|kept\.db)"
    r"\.[0-9a-f]{8}\.tmp(?:-journal)?")


def troubles() -> tuple[type[Exception], ...]:
    """Everything that `state_of` has a name for. A command that works on the
    store catches them and says `trouble_text`."""
    import _cctally_db
    import _lib_transcript_reader as _reader
    return (TranscriptStoreState, _index.AccountingDamaged,
            _migration.CutoverPending, _kept.KeptCopyError,
            _reader.TranscriptChanged, _cctally_db.DowngradeDetected)


def state_of(exc: Exception) -> str | None:
    """The state that an exception stands for; None for another one."""
    if isinstance(exc, TranscriptStoreState):
        return exc.state
    for kind, state in zip(troubles()[1:], (
            "accounting_damaged", "accounts_unread", "copy_damaged", "changed",
            "newer")):
        if isinstance(exc, kind):
            return state
    return None


def trouble_text(exc: Exception) -> str:
    return STATES.get(state_of(exc), str(exc))


# --- results ------------------------------------------------------------------

@dataclasses.dataclass
class PendingWork:
    """``new_generation_reason``: why a fill is due or goes on, else None.
    ``unread_files``, their ``unread_bytes`` as they lie on the disk, and
    ``outstanding_derivations`` are about the index that serves now,
    ``old_sources`` about stores of older versions that wait to be taken
    over."""
    new_generation_reason: str | None = None
    unread_files: int = 0
    unread_bytes: int = 0
    old_sources: int = 0
    outstanding_derivations: int = 0


@dataclasses.dataclass
class FillResult:
    """``outcome``:

    * "published": the generation serves.
    * "partial": it goes on in the next call, from where it stopped.
    * "waiting": files wait for the accounting of Codex, or a login is being
      written; the next call goes on once that is done.
    * "old_store": the same once no process has the store of an older version
      open any more.
    * "disk_full": the same once there is room.
    * "damaged": SQLite called the file broken once more after its repairs of
      today; the next one waits for tomorrow.
    * "no_fts5": this process can build no search, and the index in service
      has one. It stays.

    ``progressed``: this call read, derived or built something, so that
    another one gets further. ``share_done`` counts the bytes of the
    transcripts and the steps through the stores of older versions; it is 1.0
    only for "published". ``files_failed`` cannot be read now; they hold
    nothing back. ``longest_hold``: seconds, by lock.
    """
    outcome: str
    reason: str | None = None
    generation: int | None = None
    share_done: float = 0.0
    files_failed: int = 0
    records: int = 0
    progressed: bool = False
    longest_hold: dict[str, float] = dataclasses.field(default_factory=dict)


@dataclasses.dataclass
class OwnerPassResult:
    """What one bounded visit did. ``busy``: another process does the work.
    ``more``: call again soon, this visit got somewhere and could go on at
    once. After any other visit the next one keeps to its usual time.
    ``state``: why it could not do its work: "busy", "newer", "disk_full",
    "old_store" (another process has the store of an older version open),
    "absent", "damaged" (the repairs of today are used up),
    "accounting_damaged" or "accounts_unread". ``sync`` are the statistics of
    `sync_transcripts`."""
    busy: bool = False
    more: bool = False
    state: str | None = None
    fill: FillResult | None = None
    sync: Any = None
    files_changed_state: int = 0
    retention: RetentionResult | None = None
    archived_bytes: int = 0
    taken_over: bool = False


# --- locks --------------------------------------------------------------------

_owned = threading.local()


@contextlib.contextmanager
def _owner(provider: str, *, wait: bool,
           stop: Callable[[], bool] | None = None) -> Iterator[bool]:
    """Be the one who fills and maintains this provider's indexes. Waited for
    with no other lock in hand; yields False when another process is."""
    names = _owned.__dict__.setdefault("names", set())
    if provider in names:
        yield True
        return
    folder = Path(_cctally_core.APP_DIR)
    folder.mkdir(parents=True, exist_ok=True)
    with open(folder / f"transcripts-{provider}.owner.lock", "a") as handle:
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if not wait or (stop is not None and stop()):
                    yield False
                    return
                time.sleep(0.2)
        names.add(provider)
        try:
            yield True
        finally:
            names.discard(provider)


@contextlib.contextmanager
def _maintenance() -> Iterator[bool]:
    """Keep every opener and creator of these files away for a moment."""
    until = time.monotonic() + _LOCK_PATIENCE
    with open(_cctally_core.CONVERSATIONS_LOCK_MAINTENANCE_PATH, "a") as handle:
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= until:
                    yield False
                    return
                time.sleep(0.05)
        since = time.monotonic()
        try:
            yield True
        finally:
            _index.note_hold("maintenance", since)


class _AlreadyHeld:
    """The provider's lock for work inside a publication, which keeps it."""

    def acquire(self) -> bool:
        return True

    def release(self) -> None:
        pass


# --- which generation ---------------------------------------------------------

def _active(provider: str) -> IndexRef | None:
    return next((ref for ref in _store.generations(provider) if ref.active),
                None)


def _finished(provider: str) -> list[IndexRef]:
    return [ref for ref in _store.generations(provider)
            if _store.is_finished(ref)]


def _reference(ref: IndexRef) -> IndexRef | None:
    """The generation whose list the new one must not fall behind."""
    active = _active(ref.provider)
    if active is not None:
        return active if active.generation != ref.generation else None
    older = [one for one in _finished(ref.provider)
             if one.generation < ref.generation]
    return older[-1] if older else None


def _unpublished(provider: str) -> list[IndexRef]:
    active = _active(provider)
    return [ref for ref in _store.generations(provider)
            if active is None or ref.generation > active.generation]


def _epoch(ref: IndexRef) -> int | None:
    """None when the file is damaged as far as its first pages show."""
    try:
        with contextlib.closing(_store.connect(ref.path, "ro")) as conn:
            epoch = conn.execute("PRAGMA user_version").fetchone()[0]
            with contextlib.suppress(sqlite3.OperationalError):
                conn.execute("SELECT count(*) FROM meta").fetchone()
            return epoch
    except sqlite3.DatabaseError as exc:
        if _store.is_damaged(exc):
            return None
        raise


def _roots(provider: str) -> str | None:
    """The roots that conversation keys are made from; only Codex has them."""
    if provider != "codex":
        return None
    import _cctally_cache
    return json.dumps(sorted(_cctally_cache.codex_configured_root_keys()))


def _outdated(conn: sqlite3.Connection, provider: str) -> str | None:
    """Why this process would rather have another index of this epoch."""
    mine, theirs = _store.tokenizer_behaviour(), _store.get_meta(
        conn, "tokenizer")
    # Without FTS5 this process cannot make a better one.
    if mine is not None and mine != theirs:
        return "tokenizer"
    roots = _store.get_meta(conn, "roots")
    if roots is not None and roots != _roots(provider):
        return "roots"
    return None


def _reason(provider: str, kept: sqlite3.Connection,
            now: dt.datetime) -> str | None:
    """Why a new generation is due, or the reason of the one being filled."""
    for ref in reversed(_unpublished(provider)):
        if _epoch(ref) == _store.INDEX_EPOCH:
            with contextlib.closing(_store.open_index(ref, mode="rw")) as conn:
                return _store.get_meta(conn, "reason") or "first"
    active = _active(provider)
    if active is None:
        return "first"
    epoch = _epoch(active)
    if epoch is None or _is_known_damaged(active):
        return "damaged"
    if epoch != _store.INDEX_EPOCH:
        # An older build leaves a newer index alone.
        return "epoch" if epoch < _store.INDEX_EPOCH else None
    with contextlib.closing(_store.open_index(active, mode="ro")) as conn:
        reason = _outdated(conn, provider) or (
            "compaction" if _is_worn(conn, active) else None)
    if reason in _AUTOMATIC_REASONS:
        # Two processes that see different roots, or have different SQLite
        # builds, must not rebuild for each other in turns.
        last = _kept.get_progress(kept, "automatic", provider)
        if last and now - dt.datetime.fromisoformat(
                last["at"]) < _AUTOMATIC_EVERY:
            return None
    return reason


def _is_worn(conn: sqlite3.Connection, ref: IndexRef) -> bool:
    """Whether enough of the search data is dead. The next generation begins
    without any, so it is always smaller, and this never repeats at once."""
    dead, indexed = _store.dead_share(conn)
    if dead < DEAD_BYTES:
        return False
    if dead >= DEAD_SHARE * indexed:
        return True
    transcripts, = conn.execute(
        "SELECT coalesce(sum(size_bytes), 0) FROM file "
        "WHERE unindexed = 0 AND kept_source = 0").fetchone()
    return (dead >= CROWDED_DEAD_SHARE * indexed
            and ref.path.stat().st_size >= CROWDED_SHARE * transcripts)


def pending_work(provider: str) -> PendingWork:
    """What an owner would find to do now. Changes nothing but the kept
    store's schema."""
    with contextlib.closing(_kept.open_kept(mode="rw")) as kept:
        work = PendingWork(_reason(provider, kept, _retention.now_utc()),
                           old_sources=len(_migration.outstanding(
                               kept, provider)))
        with _index.maintenance_kept_away(_LOCK_PATIENCE):
            ref = _store.serving_index(provider)
            if ref is None or _epoch(ref) != _store.INDEX_EPOCH:
                return work
            index = Index.open(ref)
        with index:
            adapter = _index.adapter_for(provider, kept)
            reading = _retention.Reading(
                index, kept, adapter, adapter.discover().sources,
                Window.today(), lock=_AlreadyHeld())
            reading.plan()
            for source in reading.recent + reading.old:
                work.unread_files += 1
                work.unread_bytes += _unread(source, reading)
            work.outstanding_derivations = len(_index.outstanding(index.conn))
    return work


def _unread(source, reading) -> int:
    size = source.signature.size if source.signature is not None else 0
    row = reading._row(source)
    # The place in a compressed file is counted in what it unpacks to.
    if row is None or source.container != "plain":
        return size
    offset = row[1].committed_offset
    return size - offset if offset <= size else size


# --- damage -------------------------------------------------------------------

def _repairs_path() -> Path:
    return Path(_cctally_core.APP_DIR) / "transcripts-repairs.json"


def _repairs() -> dict[str, dict]:
    """By subject, a provider or "kept": ``met``, when damage was met, and
    ``generation``, the index that has it as long as its file is there."""
    path = _repairs_path()
    try:
        found = json.loads(path.read_text("utf-8"))
        return {name: {"met": [dt.datetime.fromisoformat(one).isoformat()
                               for one in entry["met"]],
                       "generation": entry.get("generation")}
                for name, entry in found.items()}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        # The disk broke this one too: count the most that it can have said.
        try:
            at = dt.datetime.fromtimestamp(path.stat().st_mtime,
                                           dt.timezone.utc).isoformat()
        except OSError:
            return {}
        return {name: {"met": [at] * (REPAIR_LIMIT + 1), "generation": None}
                for name in (*_store.PROVIDERS, "kept")}


def _note_damage(ref: IndexRef) -> None:
    """Remember that this index is broken, once. Raises when that cannot be
    written: then nothing is repaired either."""
    if not _is_known_damaged(ref):
        _change_repairs(ref.provider, lambda entry: _met(
            entry, ref.generation))


def _met(entry: dict, generation: int | None) -> dict:
    now = _retention.now_utc()
    recent = [at for at in entry["met"] if _is_recent(at, now)]
    return {"met": recent[-REPAIR_LIMIT:] + [now.isoformat()],
            "generation": generation}


def _change_repairs(subject: str, change: Callable[[dict], dict]) -> None:
    with _maintenance() as held:
        if not held:
            raise TranscriptStoreState("busy", "a repair waits for its record")
        _write_repairs(subject, change)


def _write_repairs(subject: str, change: Callable[[dict], dict]) -> None:
    """The caller holds the maintenance lock."""
    repairs = _repairs()
    repairs[subject] = change(repairs.get(subject) or {
        "met": [], "generation": None})
    path = _repairs_path()
    temporary = path.with_name(f".{path.name}.tmp")
    with open(temporary, "w", encoding="utf-8") as stream:
        json.dump(repairs, stream)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)


def _is_recent(at: str, now: dt.datetime) -> bool:
    # A clock that was wrong must not stop repairs for years.
    return abs(now - dt.datetime.fromisoformat(at)) < _REPAIR_EVERY


def _times_damaged(subject: str) -> int:
    now = _retention.now_utc()
    return sum(_is_recent(at, now) for at in (
        _repairs().get(subject) or {"met": []})["met"])


def _is_known_damaged(ref: IndexRef) -> bool:
    return (_repairs().get(ref.provider) or {}).get(
        "generation") == ref.generation


def _forget_damaged(ref: IndexRef) -> None:
    """The file is gone, and its number can be given again."""
    if _is_known_damaged(ref):
        _change_repairs(ref.provider, lambda entry: {
            **entry, "generation": None})


# --- after a stop -------------------------------------------------------------

def finish_interrupted(provider: str) -> None:
    """Take up whatever a stopped owner left. Every owner does this first.
    While another process owns the provider there is nothing to finish."""
    with _owner(provider, wait=False) as owned:
        if owned and _migration.prepare_store().state == "ready":
            _finish(provider)


def _finish(provider: str) -> None:
    _remove_temporaries()
    _open_kept(provider).close()
    active = _active(provider)
    finished = _finished(provider)
    if finished and (active is None
                     or finished[-1].generation > active.generation):
        # When it is not ready yet, the fill goes on with it.
        publish(finished[-1])
    _retire(provider)


def _remove_temporaries() -> None:
    """Remove the files that a stopped writer left under a temporary name.
    Every writer of one holds the maintenance lock."""
    folder = Path(_cctally_core.APP_DIR)

    def names() -> list[str]:
        return [name for name in os.listdir(folder)
                if _TEMPORARY.fullmatch(name)]

    if not names():
        return
    with _maintenance() as held:
        if held:
            for name in names():
                (folder / name).unlink(missing_ok=True)


def _open_kept(provider: str) -> sqlite3.Connection:
    """The kept store, put right first when it is damaged or was lost."""
    try:
        return _kept.open_kept(mode="rw")
    except TranscriptStoreState as exc:
        if exc.state != "absent":
            raise
    except sqlite3.DatabaseError as exc:
        if not _store.is_damaged(exc):
            raise
    _repair_kept()
    return _kept.open_kept(mode="rw")


def _is_sound(path: Path) -> bool:
    """Whether SQLite finds the whole file in order. It reads all of it."""
    try:
        with contextlib.closing(_store.connect(path, "ro")) as conn:
            return conn.execute("PRAGMA quick_check(1)").fetchone()[0] == "ok"
    except sqlite3.DatabaseError as exc:
        if _store.is_damaged(exc):
            return False
        raise


def _repair_kept() -> None:
    """Set a damaged kept store aside, or note that it is gone, and start a
    new one. Every transcript
    that lies there now counts as seen: its old records never get the account
    of today."""
    path = _kept.kept_path()
    lost = _kept.is_lost()
    if not lost and path.exists():
        if _times_damaged("kept") >= REPAIR_LIMIT:
            raise TranscriptStoreState("damaged", "the kept store")
        if _is_sound(path):
            return
    there = []
    for source in _sources.adapter("claude").discover().sources:
        with contextlib.suppress(OSError):
            there.append((source.path, os.stat(source.place).st_size))
    lock = ProviderLock("claude", _INNER_PATIENCE)
    damaged = _file_identity(path)
    with _maintenance() as held:
        if not held or not lock.acquire():
            raise TranscriptStoreState("busy", "the kept store waits for its "
                                               "repair")
        try:
            if _file_identity(path) != damaged:
                # The owner of the other provider repaired it meanwhile.
                return
            if damaged is not None and not lost:
                _write_repairs("kept", lambda entry: _met(entry, None))
            active = _active("claude") or next(
                reversed(_store.generations("claude")), None)
            try:
                known = _accounts_known_in(active)
                _kept.replace_damaged(path, active, seen=[
                    place for place in there if place[0] not in known])
            except (TranscriptStoreState, sqlite3.DatabaseError) as exc:
                if active is None or _store.is_full(exc):
                    raise
                # That index cannot be read either: no account is known.
                _kept.replace_damaged(path, None, seen=there)
        finally:
            lock.release()


def _file_identity(path: Path) -> tuple[int, int] | None:
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return None
    return st.st_dev, st.st_ino


def _accounts_known_in(ref: IndexRef | None) -> set[str]:
    if ref is None:
        return set()
    with contextlib.closing(_store.open_index(ref, mode="ro")) as conn:
        return {path for path, in conn.execute(
            "SELECT path FROM file WHERE kept_source = 0 "
            "AND incarnation IS NOT NULL")}


# --- filling ------------------------------------------------------------------

def run_fill(provider: str, *, reason: str, accounting_mark: str | None = None,
             paced: bool = False,
             progress: Callable[[str, Any], None] | None = None,
             stop: Callable[[], bool] | None = None) -> FillResult:
    """Fill the provider's next generation and publish it, or go on with the
    one that an earlier call began.

    ``accounting_mark`` names the accounting that this fill belongs to. When
    the active generation has it already, there is nothing to do. ``paced``
    work waits for the allowance of background writing instead of running on.
    ``progress`` is called with "fill" and a `FillResult` after every batch.
    """
    _cctally_core.require_capability("WRITE", entry="run_fill")
    import _cctally_cache

    with _owner(provider, wait=not paced, stop=stop) as owned:
        if not owned:
            return FillResult("partial", reason)
        prepared = _migration.prepare_store()
        if prepared.state != "ready":
            return FillResult("old_store" if prepared.reason == "open"
                              else "partial", reason)
        _index.longest_hold.clear()
        # The accounting store is attached read-only, so its owner opens it.
        with _index._accounting_read():
            _cctally_cache.open_cache_db().close()
        _finish(provider)
        active = _active(provider)
        if accounting_mark is not None and (
                mark_in_service(provider) == accounting_mark):
            return FillResult("published", reason, active.generation, 1.0)
        if active is not None and (_epoch(active) or 0) > _store.INDEX_EPOCH:
            return FillResult("waiting", reason, active.generation)
        if (active is not None and _epoch(active) == _store.INDEX_EPOCH
                and not _is_known_damaged(active)):
            if _lacks_fts5(active):
                return FillResult("no_fts5", reason, active.generation)
            if reason == "rebuild":
                _look_before(active, provider)
        asked = reason == "rebuild"
        while True:
            ref = _take_over(provider, reason, accounting_mark)
            if ref is None:
                # The first damage is followed by a repair, and the next one.
                if not asked and _times_damaged(provider) > REPAIR_LIMIT:
                    return FillResult("damaged", reason)
                asked = False
                ref = _start(provider, reason, accounting_mark)
            if ref is None:
                return FillResult("partial", reason)
            try:
                result = _Fill(ref, reason, paced, progress, stop).run()
                break
            except (sqlite3.Error, OSError) as exc:
                if _store.is_full(exc):
                    result = FillResult("disk_full", reason, ref.generation)
                    break
                if not _store.is_damaged(exc):
                    raise
                if _is_sound(_kept.kept_path()):
                    # Whatever a look at the whole file would say: SQLite
                    # cannot work with it.
                    _note_damage(ref)
                    _delete(ref)
                else:
                    _repair_kept()
        if result.outcome == "published":
            _retire(provider)
            with contextlib.closing(_open_kept(provider)) as kept:
                _remove_old_sources(provider, kept, stop or (lambda: False))
        result.longest_hold = dict(_index.longest_hold)
        return result


def mark_in_service(provider: str) -> str | None:
    """The accounting that the index in service was filled for."""
    active = _active(provider)
    if active is None or _epoch(active) != _store.INDEX_EPOCH:
        return None
    with contextlib.closing(_store.open_index(active, mode="ro")) as conn:
        return _store.get_meta(conn, "accounting_mark")


def _lacks_fts5(ref: IndexRef) -> bool:
    """Whether this process cannot write what the index has."""
    if _store.tokenizer_behaviour() is not None:
        return False
    with contextlib.closing(_store.open_index(ref, mode="ro")) as conn:
        return _store.has_search(conn)


def _look_before(active: IndexRef, provider: str) -> None:
    """Find out what moved or went since the last visit: the next generation
    takes from this one what it misses itself, and a file that only has
    another name now is not missing."""
    with contextlib.suppress(TranscriptStoreState, sqlite3.DatabaseError), \
            contextlib.closing(_open_kept(provider)) as kept, \
            _open_active(active) as index:
        _look_for_missing(
            index, kept, _index.adapter_for(provider, kept).discover(),
            ProviderLock(provider, _LOCK_PATIENCE), _retention.now_utc())


def _take_over(provider: str, reason: str,
               mark: str | None) -> IndexRef | None:
    """The unpublished generation to go on with. One that this build cannot
    finish is deleted."""
    chosen = None
    for ref in reversed(_unpublished(provider)):
        epoch = _epoch(ref)
        if epoch is not None and epoch > _store.INDEX_EPOCH:
            continue
        if epoch is None:
            _note_damage(ref)
        if (chosen is None and epoch == _store.INDEX_EPOCH
                and not _is_known_damaged(ref)):
            with contextlib.closing(_store.open_index(ref, mode="rw")) as conn:
                if _outdated(conn, provider) is None:
                    chosen = ref
                    if mark is not None and _store.get_meta(
                            conn, "accounting_mark") != mark:
                        with _store.transaction(conn):
                            _store.set_meta(conn, "accounting_mark", mark)
                            _store.set_meta(conn, "reason", reason)
                    continue
        _delete(ref)
    return chosen


def _start(provider: str, reason: str, mark: str | None) -> IndexRef | None:
    lock = ProviderLock(provider, _INNER_PATIENCE)
    if reason in _AUTOMATIC_REASONS:
        with contextlib.closing(_open_kept(provider)) as kept:
            _kept.set_progress(kept, "automatic", provider, {
                "at": _retention.now_utc().isoformat()})
    with _index.maintenance_kept_away(_LOCK_PATIENCE) as held:
        if not held or not lock.acquire():
            return None
        try:
            ref = _store.create_index(provider, reason=reason,
                                      accounting_mark=mark)
        finally:
            lock.release()
    _index._reached("created")
    return ref


class _Fill:
    """One call's work on one unpublished generation."""

    def __init__(self, ref: IndexRef, reason: str, paced: bool, progress,
                 stop):
        self.ref = ref
        self.provider = ref.provider
        self.paced = paced
        self.progress = progress
        self.outer_stop = stop or (lambda: False)
        self.result = FillResult("partial", reason, ref.generation)
        self.lock = ProviderLock(ref.provider, _LOCK_PATIENCE)
        self.owed = 0
        self.may_write = False
        self.told: float | None = None
        self.read = 0.0
        self.list_at = 0.0 if _active(self.provider) is None else math.inf
        self.room_at = 0.0
        self.halted: str | None = None
        #: Whether the search has as few segments as it should have in service.
        self.merged = False

    def run(self) -> FillResult:
        with contextlib.closing(_open_kept(self.provider)) as self.kept:
            try:
                return self._run()
            finally:
                with contextlib.suppress(sqlite3.Error):
                    self._pay()

    def _run(self) -> FillResult:
        idle = 0
        while True:
            before = self.result.records
            with Index.open(self.ref) as index:
                progressed = self._round(index)
                if (self.complete and not self.waiting
                        and self.halted is None):
                    progressed = (
                        _migration.take_over(
                            index, self.kept, self.lock, stop=self._stop,
                            told=lambda: self._tell(index))
                        or _migration.drop_healed(
                            index, self.kept, self.lock) or progressed)
            self.result.progressed = self.result.progressed or progressed
            if self.halted is not None:
                self.result.outcome = self.halted
                return self.result
            if self.merged and _publish(self.ref, self.kept):
                self.result.outcome = "published"
                self.result.share_done = 1.0
                return self.result
            progressed = progressed or self.result.records != before
            self.result.progressed = self.result.progressed or progressed
            idle = 0 if progressed else idle + 1
            if self._stop() or idle > 3:
                self.result.outcome = self.halted or (
                    "waiting" if self.waiting else "partial")
                return self.result
            if idle:
                if self.waiting:
                    self.result.outcome = "waiting"
                    return self.result
                time.sleep(0.5)

    def _stop(self) -> bool:
        if self.halted is not None or self.outer_stop():
            return True
        if shutil.disk_usage(_cctally_core.APP_DIR).free < MIN_FREE_BYTES:
            self.halted = "disk_full"
            return True
        if self.paced and (self.owed or not self.may_write):
            # Pay for the last batch, and go on when nothing is owed then.
            self._pay()
            self.may_write = bool(_kept.take_allowance(
                self.kept, _retention.now_utc(), 1))
            if not self.may_write:
                self.halted = "partial"
                return True
        return False

    def _pay(self) -> None:
        """What was written is owed, whether there is an allowance or not."""
        if self.owed:
            _kept.take_allowance(self.kept, _retention.now_utc(), self.owed,
                                 written=True)
            self.owed = 0

    def _tell(self, index: Index) -> None:
        """Say how far this is: to the caller, and to a reader of this
        generation. In whole percents, so that it costs one small write for
        each."""
        taken = _migration.share_taken(self.kept, self.provider)
        done = self.read if taken is None else (
            self.read * (1 - _OLD_STORES_SHARE) + taken * _OLD_STORES_SHARE)
        self.result.share_done = max(self.result.share_done,
                                     min(done, _ALMOST))
        if self.progress is not None:
            self.progress("fill", dataclasses.replace(self.result))
        share = round(self.result.share_done, 2)
        if share == self.told:
            return
        with contextlib.suppress(sqlite3.OperationalError):
            _store.set_meta(index.conn, "share_done", share)
            self.told = share

    def _list(self, index: Index) -> None:
        """Let readers who have no other index see what was read so far."""
        began = time.monotonic()
        if began < self.list_at or self.halted is not None:
            return
        try:
            _index._derive_pass(index, self.lock,
                                SimpleNamespace(lock_contended=False),
                                whole=False)
        except sqlite3.OperationalError as exc:
            # A reader keeps the file. What waits is derived the next time.
            if not _store.waits_for_owner(exc):
                raise
        now = time.monotonic()
        self.list_at = now + max(_LIST_SECONDS, (now - began) / _LIST_SHARE)

    def _make_room(self) -> None:
        """Empty the log of cache.db while the store of an older version is
        still on the disk. Its file keeps the length of its largest burst, and
        an update never needs more free disk than the new store takes."""
        if time.monotonic() < self.room_at:
            return
        if not _migration.will_make_room(self.kept):
            self.room_at = math.inf
            return
        path = Path(_cctally_core.CACHE_DB_PATH)
        known = _file_identity(path)
        state, conn = ("absent", None) if known is None else (
            _checkpoint.connect_for_checkpoint(
                path, str(path.resolve()), known))
        if state == "ok":
            try:
                _checkpoint.bound_wal(conn, _ROOM_LOG_BYTES)
            finally:
                _checkpoint.close_checkpoint_connection(conn)
        self.room_at = time.monotonic() + _ROOM_SECONDS

    def _round(self, index: Index) -> bool:
        """Read everything that is there now and derive what it changed.
        Returns whether that was anything."""
        window = Window.today()
        adapter = _index.adapter_for(self.provider, self.kept)
        discovery = adapter.discover()
        _seed(index, self.kept, self.lock)
        if _retention.archive_is_on():
            index.archive = _read_before(self.ref)
        limits = _PACED_LIMITS if self.paced else BatchLimits()
        reading = _retention.Reading(
            index, self.kept, adapter, discovery.sources, window,
            lock=self.lock, limits=limits, stop=self._stop)
        reading.plan()
        sizes = {source.path: source.signature.size
                 for source in discovery.sources}
        left = {source.path for source in reading.recent + reading.old}
        total = sum(sizes.values())
        self.waiting = self.complete = False
        failed: set[str] = set()
        progressed = False

        def tell() -> None:
            self.read = (1.0 - sum(sizes.get(path, 0) for path in left) / total
                         if total else 1.0)
            self._tell(index)

        for batch in reading.run():
            self.owed += (batch.text_bytes + 500 * batch.records
                          + 4096 * len(batch.summarized) + 65536
                          + batch.merged_bytes
                          if self.paced else 0)
            self.result.records += batch.records
            done = {*batch.finished, *batch.summarized}
            progressed = progressed or bool(done or batch.records)
            left -= done
            failed.update(batch.failed)
            failed -= done
            self.waiting = self.waiting or batch.torn or bool(batch.waiting)
            self.result.files_failed = len(failed)
            tell()
            self._list(index)
            self._make_room()
        tell()
        self.complete = reading.finished
        if self.halted == "disk_full":
            return progressed
        stats = SimpleNamespace(lock_contended=False)
        waiting = len(_index.outstanding(index.conn))
        _index._derive_pass(index, self.lock, stats, whole=True)
        progressed = (progressed
                      or len(_index.outstanding(index.conn)) < waiting)
        self._make_room()
        progressed = self._merge(index) or progressed
        if (self.merged and self.provider == "claude" and reading.finished
                and not _store.has_turn_key_index(index.conn)
                and not _migration.will_make_room(self.kept)):
            _store.build_turn_key_index(index.conn)
            _index._reached("turn-index")
            progressed = True
        return progressed

    def _merge(self, index: Index) -> bool:
        """Merge the search segments that are left before the index serves. A
        stop, a reader of the file, or somebody who has the provider's lock
        leaves the rest for the next round, and the index is not published
        before. Returns whether anything was merged."""
        self.merged = progressed = False
        while _store.segment_count(index.conn) >= _store.FILL_SEGMENTS_DONE:
            if self._stop() or not self.lock.acquire():
                return progressed
            try:
                written = _index.merge_segments(index)
            finally:
                self.lock.release()
            if written is None:
                return progressed
            if not written:
                break
            self.owed += written if self.paced else 0
            progressed = True
            _index._reached("merge")
        self.merged = True
        return progressed


def _seed(index: Index, kept: sqlite3.Connection, lock: ProviderLock) -> None:
    """Take over from the generation before what no file on disk gives back
    cheaply or at all: the names an export hides, and what is known about old
    files that nobody has to look through again."""
    conn = index.conn
    if _store.get_meta(conn, "seeded"):
        return
    reference = _reference(index.ref)
    names, files = [], []
    if reference is not None:
        names = _hidden_names(reference)
        try:
            with contextlib.closing(
                    _store.open_index(reference, mode="ro")) as old:
                for number, source in _sources.known_sources(
                        old, index.provider).values():
                    cursor = source.cursor
                    if (cursor.unindexed and cursor.at_end
                            and not cursor.kept_source
                            and cursor.source_state == "present"
                            and not _retention._is_shown(old, number)):
                        files.append((cursor, old.execute(
                            "SELECT c.key, c.newest_record_utc "
                            "FROM conversation_file t JOIN conversation c "
                            "ON c.id = t.conversation_id WHERE t.file_id = ?",
                            (number,)).fetchall()))
        except (TranscriptStoreState, sqlite3.DatabaseError):
            # Another epoch, or damaged: the files are looked through again.
            files = []
    if not lock.acquire():
        return
    try:
        with _store.transaction(conn):
            for *_, key in names:
                if key:
                    _retention._hidden_conversation(conn, key, None, None)
            _index.add_scrub(conn, set(names))
            for cursor, conversations in files:
                number = _store.register_file(conn, cursor)
                for key, newest in conversations:
                    _retention._hidden_conversation(conn, key, newest, number)
            if _store.get_meta(conn, "roots") is None:
                _store.set_meta(conn, "roots", _roots(index.provider))
            _store.set_meta(conn, "seeded", 1)
    finally:
        lock.release()


def _hidden_names(ref: IndexRef) -> list[tuple]:
    """What an export hides, of an index of any epoch: a name whose file is
    gone is written nowhere else. What cannot be read is missing."""
    names: list[tuple] = []
    with contextlib.suppress(sqlite3.DatabaseError), \
            contextlib.closing(_store.connect(ref.path, "ro")) as old:
        names.extend(old.execute(
            "SELECT origin, d.value, s.value, a.value, c.key "
            "FROM scrub LEFT JOIN word d ON d.id = dir_no "
            "LEFT JOIN word s ON s.id = scrub.source_root_no "
            "LEFT JOIN word a ON a.id = account_no "
            "LEFT JOIN conversation c ON c.id = conversation_id"))
    return names


def _read_before(ref: IndexRef) -> dict[str, int]:
    """How far the generation before has read each file."""
    reference = _reference(ref)
    if reference is None:
        return {}
    try:
        with contextlib.closing(
                _store.open_index(reference, mode="ro")) as conn:
            return dict(conn.execute(
                "SELECT path, committed_offset FROM file "
                "WHERE kept_source = 0 AND unindexed = 0"))
    except (TranscriptStoreState, sqlite3.DatabaseError):
        return {}


# --- publishing ---------------------------------------------------------------

def publish(ref: IndexRef) -> bool:
    """Read what is left, check that nothing would be missing, and let the
    pointer name this generation. False: too much is left to be read under the
    locks, or something is not ready, and the fill has to go on."""
    with _owner(ref.provider, wait=True), contextlib.closing(
            _open_kept(ref.provider)) as kept:
        return _publish(ref, kept)


def _publish(ref: IndexRef, kept: sqlite3.Connection) -> bool:
    provider = ref.provider
    adapter = _index.adapter_for(provider, kept)
    discovery = adapter.discover()
    lock = ProviderLock(provider, _INNER_PATIENCE)
    with _maintenance() as held:
        if not held or not lock.acquire():
            return False
        try:
            with Index.open(ref) as index:
                if not _is_ready(index, kept, adapter, discovery):
                    return False
                _index._reached("ready")
                _store.enter_service(index.conn)
            _index._reached("finished")
            _point_at(ref)
            _index._reached("pointer")
            return True
        except sqlite3.OperationalError as exc:
            if not _store.waits_for_owner(exc):
                raise
            # A reader holds the unpublished file.
            return False
        except TranscriptStoreState as exc:
            if exc.state != "busy":
                raise
            return False
        finally:
            lock.release()


def _point_at(ref: IndexRef) -> None:
    from _lib_data_dir import fsync_dir

    active = _store.read_pointer()
    if active is None:
        # Lost: the other provider's newest finished one served until then.
        active = {}
        for provider in _store.PROVIDERS:
            finished = _finished(provider)
            if finished:
                active[provider] = finished[-1].generation
    active[ref.provider] = ref.generation
    fsync_dir(ref.path.parent)
    _store.write_pointer(active)


def _is_ready(index: Index, kept: sqlite3.Connection, adapter,
              discovery: Discovery) -> bool:
    """Read the rest, if it is little, and carry what cannot be read."""
    if _migration.outstanding(kept, index.provider):
        return False
    fresh = []
    for source in discovery.sources:
        with contextlib.suppress(OSError):
            fresh.append(dataclasses.replace(
                source, signature=_sources.StatKey.of(os.stat(source.place))))
    if _retention.archive_is_on():
        index.archive = _read_before(index.ref)
    held = _AlreadyHeld()
    window = Window.today()
    reading = _retention.Reading(index, kept, adapter, fresh, window,
                                 lock=held)
    failed = reading.leave_out_unopened()
    todo = [source for source in reading.recent + reading.old
            if _index._failed_before(index, source) is None]
    if (len(todo) > LAST_READ_FILES
            or sum(_unread_bytes(index, one) for one in todo)
            > LAST_READ_BYTES):
        return False
    for batch in reading.run():
        if (batch.contended or batch.torn or batch.waiting
                or batch.superseded):
            return False
        failed.update(batch.failed)
        for path in (*batch.finished, *batch.summarized):
            failed.pop(path, None)
    if not reading.finished:
        return False
    _carry_over(index, kept, {one.path for one in fresh}, failed, window)
    keys = _index.outstanding(index.conn)
    if len(keys) > LAST_DERIVATIONS:
        return False
    _index.derive_conversations(index, keys)
    # A recent file can hold an old conversation beside a new one.
    _retention.hide_expired(index, kept, window)
    return not _index.outstanding(index.conn)


def _unread_bytes(index: Index, source: SourceRef) -> int:
    size = source.signature.size or 0
    cursor = _index._known_cursor(index.conn, source)
    if source.container == _rc.ZSTD:
        # Compressed; the whole of it is decoded again.
        return 8 * size
    if (cursor is not None and not cursor.unindexed
            and cursor.inode == source.signature.inode):
        return max(0, size - cursor.committed_offset)
    return size


def _carry_over(index: Index, kept: sqlite3.Connection, here: set[str],
                failed: dict[str, str], window: Window) -> None:
    """Keep the conversations in the list whose files cannot be read now, as
    the generation before shows them."""
    entries: list[tuple[str, dict, str, str | None]] = []
    rows: list[tuple[FileCursor, list[tuple]]] = []
    reference = _reference(index.ref)
    found: set[str] = set()
    configured = _roots_now(index.provider)
    if reference is not None:
        try:
            with contextlib.closing(
                    _store.connect(reference.path, "ro")) as old:
                entries, rows, found = _missing_in(
                    old, index.provider, here, failed, configured)
        except sqlite3.DatabaseError:
            # A damaged or much older one; the kept store has what was
            # carried before.
            entries, rows, found = [], [], set()
    for one in _kept.carried_conversations(kept, index.provider):
        if not _is_of(configured, one.metadata.get("source_root")):
            continue
        paths = [path for path, _ in one.metadata.get("files", ())
                 if path not in here or path in failed]
        if one.key not in found and paths:
            entries.append((one.key, one.metadata, one.state, one.reason))
            rows.extend((FileCursor(
                path, source_state=one.state, state_reason=one.reason,
                unindexed=1), [(one.key, None, 0)]) for path in paths
                if path not in here)
    entries = [entry for entry in entries
               if not window.expired(entry[1].get("newest_record_utc"))]
    if not entries and not rows:
        return
    with _store.transaction(kept):
        for key, metadata, state, reason in entries:
            _kept.carry_conversation(kept, index.provider, key, metadata,
                                     state, reason)
    conn = index.conn
    with _store.transaction(conn):
        shown = {key for key, *_ in entries}
        for cursor, conversations in rows:
            number = _index.file_number(conn, SourceRef(
                index.provider, cursor.path))
            if number is None:
                number = _store.register_file(conn, cursor)
            for key, newest, _hidden in conversations:
                if key not in shown:
                    _retention._hidden_conversation(conn, key, newest, number)
                else:
                    conn.execute(
                        "INSERT OR IGNORE INTO conversation_file "
                        "VALUES (?, ?)", (_store.conversation_id(conn, key),
                                          number))
        for key, metadata, _state, _reason in entries:
            _show_carried(conn, key, metadata)


def _show_carried(conn: sqlite3.Connection, key: str, metadata: dict) -> None:
    number = _store.conversation_id(conn, key)
    text = json.dumps(metadata, ensure_ascii=False)
    if conn.execute("SELECT 1 FROM carried WHERE conversation_id = ? "
                    "AND metadata = ?", (number, text)).fetchone():
        return
    conn.execute("INSERT OR REPLACE INTO carried VALUES (?, ?)",
                 (number, text))
    revisions = metadata.get("revisions")
    if revisions:
        # What was published once does not go back to waiting.
        conn.execute(
            "UPDATE conversation SET required_revision = ?, "
            "ready_certificate_revision = ?, published_revision = ?, "
            "published_thread = ? WHERE id = ? AND published_revision < ?",
            (*revisions, number, revisions[2]))
    conn.execute("UPDATE conversation SET hidden = 0, derive_pending = 1 "
                 "WHERE id = ?", (number,))


def _roots_now(provider: str) -> set[str] | None:
    """The configured Codex homes; None for a provider without roots."""
    roots = _roots(provider)
    return None if roots is None else set(json.loads(roots))


def _is_of(configured: set[str] | None, root: str | None) -> bool:
    """Whether something belongs to this installation as it is set up now. A
    home that moved is read at its new place; its old one shows nothing."""
    return configured is None or root is None or root in configured


def _missing_in(old: sqlite3.Connection, provider: str, here: set[str],
                failed: dict[str, str], configured: set[str] | None):
    """The conversations of the older index that need a file which cannot be
    read, and the rows of its files that are not there."""
    blocked: dict[int, tuple[str, str, str | None]] = {}
    rows = []
    for (path, copy), (number, source) in _sources.known_sources(
            old, provider).items():
        cursor = source.cursor
        if copy or (path in here and path not in failed):
            continue
        if cursor.source_state == "out_of_scope" or not _is_of(
                configured, cursor.source_root_key):
            continue
        if path in here:
            blocked[number] = path, "unavailable", failed[path]
            continue
        state = cursor.source_state
        blocked[number] = path, ("missing_pending" if state == "present"
                                 else state), cursor.state_reason
        rows.append((dataclasses.replace(
            cursor, unindexed=1, source_state=blocked[number][1]),
            old.execute(
                "SELECT c.key, c.newest_record_utc, c.hidden "
                "FROM conversation_file t JOIN conversation c "
                "ON c.id = t.conversation_id WHERE t.file_id = ?",
                (number,)).fetchall()))
    waiting: dict[int, list[int]] = {}
    for number in blocked:
        for conversation, in old.execute(
                "SELECT c.id FROM conversation_file t JOIN conversation c "
                "ON c.id = t.conversation_id WHERE t.file_id = ? "
                "AND c.hidden = 0 AND c.item_count IS NOT NULL", (number,)):
            waiting.setdefault(conversation, []).append(number)
    entries = []
    for conversation, numbers in waiting.items():
        key, metadata = _shown(old, conversation)
        metadata["files"] = [[blocked[number][0], 0] for number in numbers]
        _, state, reason = blocked[numbers[0]]
        entries.append((key, metadata, state, reason))
    return entries, rows, {key for key, *_ in entries}


def _shown(conn: sqlite3.Connection, number: int) -> tuple[str, dict]:
    """What the list shows of a conversation, to be shown without its files."""
    names = _index.CARRIED
    key, root, *values = conn.execute(
        "SELECT key, (SELECT value FROM word WHERE id = source_root_no), "
        "required_revision, ready_certificate_revision, published_revision, "
        f"published_thread, {', '.join(names)} FROM conversation "
        "WHERE id = ?", (number,)).fetchone()
    metadata = dict(zip(names, values[4:]))
    metadata["source_root"] = root
    metadata["revisions"] = values[:4]
    title = conn.execute("SELECT ai_title FROM conversation_ai_titles "
                         "WHERE session_id = ?", (key,)).fetchone()
    metadata["ai_title"] = title and title[0]
    return key, metadata


# --- retiring -----------------------------------------------------------------

def retire(provider: str) -> int:
    """Delete the generations that a newer active one replaced, and return how
    many went. One that somebody still has open waits for a later pass."""
    with _owner(provider, wait=False) as owned:
        return _retire(provider) if owned else 0


def _retire(provider: str) -> int:
    active = _active(provider)
    if active is None:
        return 0
    return sum(_delete(ref) for ref in _store.generations(provider)
               if ref.generation < active.generation)


def _delete(ref: IndexRef) -> bool:
    """Delete one index once no process has it open. The main file goes last:
    while it is there, the next pass finds what is left."""
    import _cctally_db as db

    if ref.active or ref.path != _store.index_path(ref.provider,
                                                   ref.generation):
        raise ValueError(f"not an index that may go: {ref.path.name}")
    # Asked for and waited for without any lock: a reader finishes its unit.
    with db._keeper_yield_request(ref.path) as deadline:
        if db._await_family_drained(ref.path, min(
                deadline, time.monotonic() + _DRAIN_SECONDS)) != set():
            return False
    with _maintenance() as held:
        # Whoever opened it before has closed it, and nobody opens an index
        # that the pointer does not name, except its owner.
        if not held or db._db_family_open_pids(ref.path) != set():
            return False
        pointer = _store.read_pointer()
        if pointer is None or pointer.get(ref.provider) == ref.generation:
            if ref.generation in [
                    one.generation for one in _finished(ref.provider)]:
                return False
        for suffix in ("-wal", "-shm", "-journal", ".keeper-yield.lock"):
            ref.path.with_name(ref.path.name + suffix).unlink(missing_ok=True)
            _index._reached("deleting")
        ref.path.unlink(missing_ok=True)
    _forget_damaged(ref)
    return True


def _remove_old_sources(provider: str, kept: sqlite3.Connection,
                        stop: Callable[[], bool]) -> None:
    """Let the stores of older versions go that nothing needs any more, and
    build what a fill beside them left out.

    An update never needs more free disk than the new store takes, journals
    and logs included (#945 T3). So its last large index, which only makes the
    lookup of a changed cost faster, waits for the space of the old store."""
    removed = _migration.remove_old_sources(kept, stop=stop)
    if not removed and provider != "claude" or _migration.will_make_room(kept):
        return
    with _owner("claude", wait=False) as owned:
        active = _active("claude") if owned else None
        if active is None or _epoch(active) != _store.INDEX_EPOCH:
            return
        lock = ProviderLock("claude", _INNER_PATIENCE)
        with _open_active(active) as index:
            if (_store.has_turn_key_index(index.conn)
                    or not lock.acquire()):
                return
            try:
                _store.build_turn_key_index(index.conn)
                index.committed()
                _index._reached("turn-index")
            except (sqlite3.Error, OSError) as exc:
                # A later visit builds it.
                if not (_store.is_full(exc) or _store.waits_for_owner(exc)):
                    raise
            finally:
                lock.release()


# --- files that are missing ---------------------------------------------------

def _look_for_missing(index: Index, kept: sqlite3.Connection,
                      discovery: Discovery, lock: ProviderLock,
                      now: dt.datetime) -> int:
    """Bring the state of every known file up to date. Returns how many
    changed. Nothing is written when none did.

    The accounting decides (#945 6) and its state is stored first; this index
    keeps a copy, and what is confirmed there leaves the index here, now or in
    the visit after an interruption."""
    import _cctally_cache

    conn, here = index.conn, discovery.by_path()
    changes: list[tuple[int, FileCursor]] = []
    gone: list[tuple[int, FileCursor]] = []
    moved: list[tuple[int, SourceRef]] = []
    missing: dict[str, tuple[int, FileCursor]] = {}
    for (path, copy), (number, source) in _sources.known_sources(
            conn, index.provider).items():
        cursor = source.cursor
        if copy or (path not in here and cursor.source_state == "deleted"):
            continue
        if path not in here:
            missing[path] = number, cursor
        elif cursor.source_state not in ("present", "changed"):
            changes.append((number, dataclasses.replace(
                cursor, source_state="present", state_reason=None,
                state_evidence=None)))
    if missing:
        with _index._accounting_read(), contextlib.closing(
                _cctally_cache.open_cache_db()) as accounting:
            seen = _cctally_cache.observe_sources(
                accounting, index.provider, now=now, paths=missing,
                discovery=discovery)
        for path, (number, cursor) in missing.items():
            state = seen.states.get(path)
            if path in seen.found:
                moved.append((number, seen.found[path]))
            elif state is not None:
                after = dataclasses.replace(
                    cursor, source_state=state.state,
                    state_reason=(_store.ARCHIVED if state.state != "deleted"
                                  and _is_archived(kept, index.provider,
                                                   cursor)
                                  else state.reason),
                    state_evidence=state.evidence)
                if state.state == "deleted":
                    gone.append((number, after))
                elif after != cursor:
                    changes.append((number, after))
    for number, found in moved:
        _bind(index, number, found, lock)
    for at in range(0, len(changes), 500):
        if not lock.acquire():
            return at
        try:
            with _store.transaction(conn):
                for number, cursor in changes[at:at + 500]:
                    _store.update_file(conn, number, cursor)
            index.committed()
        finally:
            lock.release()
    for number, cursor in gone:
        _confirm_deleted(index, kept, number, cursor, lock)
    return len(changes) + len(moved) + len(gone)


def _is_archived(kept: sqlite3.Connection, provider: str,
                 cursor: FileCursor) -> bool:
    """Whether the archive has everything that was read of this file."""
    if cursor.incarnation is None:
        return False
    done = _kept.get_progress(
        kept, _index.archive_key(cursor.incarnation), provider)
    return done is not None and done["offset"] >= cursor.committed_offset


def _bind(index: Index, number: int, found: SourceRef,
          lock: ProviderLock) -> None:
    """A file that moved keeps its row and its records."""
    if _index.file_number(index.conn, found) is not None:
        # Somebody read it at its new place already.
        _retention.forget_file(index, number, lock)
        return
    if not lock.acquire():
        return
    try:
        cursor = _retention._cursor_of(index, number)
        with _store.transaction(index.conn):
            _store.update_file(index.conn, number, dataclasses.replace(
                cursor, path=found.path, source_root_key=found.source_root_key,
                container=found.container, container_path=found.container_path,
                source_state="present", state_reason=None,
                state_evidence=None))
        index.committed()
    finally:
        lock.release()


def _confirm_deleted(index: Index, kept: sqlite3.Connection, number: int,
                     cursor: FileCursor, lock: ProviderLock) -> None:
    """Keep what the list shows, then take the records out of view. They leave
    the index step by step, like expired ones."""
    conn = index.conn
    if not lock.acquire():
        return
    try:
        entries = []
        for conversation, in conn.execute(
                "SELECT c.id FROM conversation_file t JOIN conversation c "
                "ON c.id = t.conversation_id WHERE t.file_id = ? "
                "AND c.hidden = 0 AND c.item_count IS NOT NULL",
                (number,)).fetchall():
            key, metadata = _shown(conn, conversation)
            before = _index.carried_part(conn, conversation) or {}
            metadata["files"] = [
                *(place for place in before.get("files", ())
                  if place != [cursor.path, 0]), [cursor.path, 0]]
            entries.append((key, metadata))
        with _store.transaction(kept):
            for key, metadata in entries:
                _kept.carry_conversation(kept, index.provider, key, metadata,
                                         "deleted", cursor.state_reason)
        with _store.transaction(conn):
            for key, metadata in entries:
                _show_carried(conn, key, metadata)
        _index.begin_clearing(conn, number,
                              dataclasses.replace(cursor, unindexed=1))
        index.committed()
    finally:
        lock.release()


# --- the archive --------------------------------------------------------------

def _archive_originals(index: Index, kept: sqlite3.Connection,
                       discovery: Discovery, lock: ProviderLock, *,
                       now: dt.datetime, stop: Callable[[], bool]) -> int:
    """Copy originals that were indexed while the archive was off, as far as
    the allowance goes. Returns the bytes read."""
    done = {key: json.loads(value)["offset"] for key, value in kept.execute(
        "SELECT source_id, value FROM progress WHERE provider = ? "
        "AND source_id >= 'archive:' AND source_id < 'archive;'",
        (index.provider,))}
    here, copied = discovery.by_path(), 0
    for (path, copy), (number, known) in _sources.known_sources(
            index.conn, index.provider).items():
        cursor = known.cursor
        source = here.get(path)
        if (copy or cursor.unindexed or source is None
                or cursor.incarnation is None
                or cursor.source_state != "present"):
            continue
        key = _index.archive_key(cursor.incarnation)
        at = done.get(key, 0)
        while at < cursor.committed_offset:
            size = min(_ARCHIVE_STEP_BYTES, cursor.committed_offset - at)
            # Compressed, and written twice because of the journal.
            if stop() or not _kept.take_allowance(
                    kept, now, size // 2 + 65536):
                return copied
            if not lock.acquire():
                return copied
            try:
                end = _archive_part(index, kept, number, source, cursor, at,
                                    size)
            except (_sources.SourceUnavailable, _kept.KeptCopyError):
                end = at
            finally:
                lock.release()
            if end == at:
                break
            copied += end - at
            at = end
    return copied


def _archive_part(index: Index, kept: sqlite3.Connection, number: int,
                  source: SourceRef, cursor: FileCursor, at: int,
                  size: int) -> int:
    """Copy whole lines from ``at`` on; returns where the next ones begin. A
    record must still be the one that was indexed."""
    digests = dict(index.conn.execute(
        "SELECT offset, digest FROM record WHERE file_id = ? "
        "AND offset BETWEEN ? AND ?", (number, at, at + size)))
    records, end = [], at
    stream = _sources._Stream(source)
    try:
        while end < min(at + size, cursor.committed_offset):
            line = stream.line(end)
            if line is None:
                break
            data = _sources._claude.strip_record_terminator(line)
            digest = _sources._digest(line)
            if digests.get(end, digest) != digest:
                # Rewritten; the next pass reads it again.
                return at
            if data.strip():
                records.append(_kept.KeptRecord(end, data))
            end += len(line)
        stream.still_same()
    finally:
        stream.close()
    if records:
        _kept.put_copy(kept, _index.archive_source(
            source, cursor.incarnation), records)
    if end > at:
        _kept.set_progress(kept, _index.archive_key(cursor.incarnation),
                           index.provider, {"offset": end})
    return end


# --- one visit ----------------------------------------------------------------

def retention_visit(provider: str, *,
                    now: dt.datetime) -> RetentionResult | None:
    """Hide what expired and remove a part of it. None while another process
    does the work of an owner."""
    with _owner(provider, wait=False) as owned:
        if not owned:
            return None
        active = _active(provider)
        if active is None or _epoch(active) != _store.INDEX_EPOCH:
            return RetentionResult(finished=active is None)
        with contextlib.closing(_open_kept(provider)) as kept, \
                _open_active(active) as index:
            return _retention.expire(
                index, kept, Window.today(now),
                ProviderLock(provider, _LOCK_PATIENCE), now=now)


def _open_active(ref: IndexRef) -> Index:
    # The owner lock keeps everybody from retiring it.
    index = Index.open(ref)
    index.serving = True
    index.keep_log()
    return index


def owner_pass(provider: str, *, seconds: float = PASS_SECONDS,
               only_paths: set[str] | frozenset[str] | None = None,
               progress: Callable[[str, Any], None] | None = None,
               stop: Callable[[], bool] | None = None
               ) -> OwnerPassResult:
    """One bounded visit of the process that keeps the store: finish what was
    interrupted, read what is new, go on with a fill, look for missing files,
    let old conversations go, and start a compaction that is due.

    With ``only_paths`` a published index only gets what is new in these files
    and what changed in the accounting: the folders are not looked through.
    ``stop`` ends the visit before its time.
    """
    _cctally_core.require_capability("WRITE", entry="owner_pass")
    until = time.monotonic() + seconds
    asked = stop

    def stop() -> bool:
        return time.monotonic() >= until or asked is not None and asked()

    with _owner(provider, wait=False) as owned:
        if not owned:
            return OwnerPassResult(busy=True)
        result = OwnerPassResult()
        try:
            prepared = _migration.prepare_store()
            if prepared.state != "ready":
                result.state = ("old_store" if prepared.reason == "open"
                                else "busy")
                return result
            _visit(provider, result, stop, progress, only_paths)
        except (*troubles(), sqlite3.Error, OSError) as exc:
            _not_done(exc, result)
            if result.state == "damaged" and _store.is_damaged(exc):
                try:
                    _set_right(provider, stop, progress, result)
                except (*troubles(), sqlite3.Error, OSError) as again:
                    _not_done(again, result)
        _remember_trouble(provider, result)
        return result


def _remember_trouble(provider: str, result: OwnerPassResult) -> None:
    """For `cctally doctor`, which cannot make a visit of its own. Written
    only when it changed."""
    state = result.state or (
        result.fill.outcome if result.fill is not None and result.fill.outcome
        in ("disk_full", "damaged", "waiting") else None)
    # Without FTS5 is only this process, and the next one may have it.
    if state in ("busy", "no_fts5") or not _kept.kept_path().exists():
        return
    with contextlib.suppress(*troubles(), sqlite3.Error, OSError):
        with contextlib.closing(_kept.open_kept(mode="rw")) as kept:
            told = _kept.get_progress(kept, TROUBLE, provider)
            if state != (told or {}).get("state"):
                _kept.set_progress(kept, TROUBLE, provider, {
                    "state": state,
                    "since": _retention.now_utc().isoformat()})


def go_on_filling(provider: str) -> None:
    """What a command does before it reads: while no index of the provider is
    published, fill it for a while, from where the last one stopped."""
    if provider not in (_store.read_pointer() or {}):
        owner_pass(provider)


def _not_done(exc: Exception, result: OwnerPassResult) -> None:
    result.more = False
    if isinstance(exc, troubles()):
        result.state = state_of(exc)
    elif _store.is_full(exc):
        result.state = "disk_full"
    elif _store.is_damaged(exc):
        result.state = "damaged"
    else:
        raise exc


def _set_right(provider: str, stop, progress, result: OwnerPassResult) -> None:
    """Something SQLite calls broken was met. The kept store is repaired;
    otherwise it was the index, which a new generation replaces. The index is
    not looked through for that: an older SQLite finds nothing wrong with a
    search index that it cannot use."""
    if _kept.kept_path().exists() and not _is_sound(_kept.kept_path()):
        _repair_kept()
        result.state, result.more = None, True
        return
    active = _active(provider)
    if active is not None:
        _note_damage(active)
        _rebuild(provider, "damaged", stop, progress, result)


def _rebuild(provider: str, reason: str, stop, progress,
             result: OwnerPassResult) -> None:
    result.fill = run_fill(provider, reason=reason,
                           paced=reason in PACED_REASONS, stop=stop,
                           progress=progress)
    result.state = (result.fill.outcome if result.fill.outcome
                    in ("damaged", "no_fts5") else None)
    result.more = (result.fill.outcome == "partial"
                   and result.fill.progressed
                   and reason not in PACED_REASONS)


def _visit(provider: str, result: OwnerPassResult, stop, progress,
           only_paths=None) -> None:
    import _cctally_cache

    _finish(provider)
    active = _active(provider)
    if active is None:
        _rebuild(provider, "first", stop, progress, result)
        return
    epoch = None if _is_known_damaged(active) else _epoch(active)
    if epoch is not None and epoch > _store.INDEX_EPOCH:
        result.state = "newer"
        return
    if only_paths is not None and epoch == _store.INDEX_EPOCH:
        with _index._accounting_read():
            _cctally_cache.open_cache_db().close()
        result.sync = _index.sync_transcripts(
            provider, only_paths=set(only_paths), lock_timeout=_LOCK_PATIENCE,
            stop=stop)
        return
    now = _retention.now_utc()
    with contextlib.closing(_open_kept(provider)) as kept:
        if epoch == _store.INDEX_EPOCH:
            with _index._accounting_read():
                _cctally_cache.open_cache_db().close()
            lock = ProviderLock(provider, _LOCK_PATIENCE)
            adapter = _index.adapter_for(provider, kept)
            discovery = adapter.discover()
            replaced = _reason(provider, kept, now) == "roots"
            with _open_active(active) as index:
                result.files_changed_state = _look_for_missing(
                    index, kept, discovery, lock, now)
                result.sync = _index.sync_transcripts(
                    provider, lock_timeout=_LOCK_PATIENCE, stop=stop,
                    discovery=_of_its_roots(index, discovery) if replaced
                    else discovery)
                if (_everything_was_read(result.sync) and not replaced
                        and not stop()):
                    result.taken_over = _migration.take_over(
                        index, kept, lock, stop=stop)
                    if (result.sync.files_processed
                            or result.files_changed_state):
                        _migration.drop_healed(index, kept, lock)
                result.retention = _retention.expire(
                    index, kept, Window.today(now), lock, now=now, stop=stop)
                if _retention.archive_is_on():
                    result.archived_bytes = _archive_originals(
                        index, kept, discovery, lock, now=now, stop=stop)
            _remove_old_sources(provider, kept, stop)
            if stop() or result.taken_over:
                # What was taken over is read by the next visit.
                result.more = _got_somewhere(result)
                return
        reason = _reason(provider, kept, now)
        if reason == "compaction" and not (
                epoch == _store.INDEX_EPOCH
                and _everything_is_there(active, discovery)):
            reason = None
    if reason is not None:
        _rebuild(provider, reason, stop, progress, result)


def _of_its_roots(index: Index, discovery: Discovery) -> Discovery:
    """What an index still has to read whose roots are not the configured ones
    any more. The next generation, which is due now, reads the other roots: in
    both, a moved Codex home would be written twice."""
    its = set(json.loads(_store.get_meta(index.conn, "roots")))
    return dataclasses.replace(discovery, sources=[
        source for source in discovery.sources
        if source.source_root_key in its])


def _everything_was_read(sync) -> bool:
    """Whether every transcript that can be read is in the index: only then a
    row of an old store that none of them has is known to be the last one."""
    return not (sync.lock_contended or sync.files_deferred_torn
                or sync.outstanding_paths - sync.failed_paths
                or sync.deferred_reason)


def _got_somewhere(result: OwnerPassResult) -> bool:
    sync, retention = result.sync, result.retention
    return bool(result.taken_over or result.files_changed_state
                or sync.rows_changed
                or sync.files_processed or retention.conversations_hidden
                or retention.records_removed or retention.copies_dropped
                or result.archived_bytes)


def _everything_is_there(ref: IndexRef, discovery: Discovery) -> bool:
    """Whether every root and volume can be read: a compaction gains nothing
    that would be worth carrying conversations for."""
    if not discovery.complete:
        return False
    with contextlib.closing(_store.open_index(ref, mode="ro")) as conn:
        return conn.execute(
            "SELECT 1 FROM file WHERE source_state = 'unavailable' LIMIT 1"
            ).fetchone() is None
