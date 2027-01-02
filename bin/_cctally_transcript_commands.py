"""What `cctally db`, `doctor` and the bulk lane say about the files of the
transcript store, and what `db` does to them.

`describe` only looks: it opens every file read-only, never waits for an owner
and reads no transcript and no whole index. A file that cannot be asked now has
a state that says so.
"""
from __future__ import annotations

import contextlib
import dataclasses
import datetime as dt
import os
import re
import sqlite3
import time
from pathlib import Path
from typing import Any, Callable, Iterator

import _cctally_core
import _cctally_transcript_index as _index
import _cctally_transcript_lifecycle as _lifecycle
import _cctally_transcript_migration as _migration
import _lib_transcript_kept as _kept
import _lib_transcript_sources as _sources
import _lib_transcript_store as _store
from _cctally_transcript_index import ProviderLock
from _lib_transcript_store import IndexRef, TranscriptStoreState

#: A look does not wait longer than this for somebody's commit.
_LOOK_BUSY_MS = 250
_LOOK_PATIENCE = 0.5
#: How many files that cannot be read are named.
_EXAMPLES = 3
#: Since this version `PRAGMA integrity_check` looks into a virtual table, as a
#: reader. Before it, FTS5 checks itself only in a statement that writes.
_READS_FTS = (3, 44, 0)


# --- a look at every file -------------------------------------------------------

def describe(*, whole: bool = False) -> dict[str, Any]:
    """The state of every file of the store, by its part.

    ``indexes`` has one entry per provider; its ``state`` is "active",
    "filling" (the first one, which serves what it has), "absent" (none was
    built yet), "lost" (the published file is missing), "newer", "older",
    "damaged" or "busy". ``next`` is the generation that will replace it.
    ``lock_error`` says why the lock of the store cannot be opened.

    Without ``whole`` this costs little enough for a dashboard to do it at every
    rebuild. With it the copies in the kept store are counted, which looks at
    every chunk of them, and the processes that still have the store of an
    older version open are looked for, which starts another program.
    """
    found: dict[str, Any] = {"indexes": {}, "kept": _kept_facts(whole),
                             "old_sources": [], "old_store": None,
                             "lock_error": None}
    try:
        with _kept_from_changing() as held:
            for provider in _store.PROVIDERS:
                found["indexes"][provider] = (
                    _index_facts(provider) if held else _no_index("busy"))
    except PermissionError as exc:
        found["lock_error"] = str(exc)
        for provider in _store.PROVIDERS:
            found["indexes"][provider] = _no_index("busy")
    with contextlib.suppress(sqlite3.Error, OSError, TranscriptStoreState,
                             _index.AccountingDamaged, _newer()):
        with _kept_or_empty() as kept:
            for provider in _store.PROVIDERS:
                one = found["indexes"][provider]
                one["trouble"] = one["trouble"] or _kept.get_progress(
                    kept, _lifecycle.TROUBLE, provider)
            # Asks cache.db too, which may be damaged.
            found["old_sources"] = _migration.describe_old_sources(kept)
    old = _migration.old_store_path()
    if old.is_file():
        found["old_store"] = {
            "path": str(old), "size_bytes": _size(old),
            "open_pids": _open_pids(old) if whole else None}
    return found


@contextlib.contextmanager
def _kept_from_changing() -> Iterator[bool]:
    """The maintenance lock, without making its file: where there is none,
    nothing was ever published."""
    if not Path(_cctally_core.CONVERSATIONS_LOCK_MAINTENANCE_PATH).exists():
        yield True
        return
    with _index.maintenance_kept_away(_LOOK_PATIENCE) as held:
        yield held


def _no_index(state: str) -> dict[str, Any]:
    return {"state": state, "generation": None, "file": None,
            "size_bytes": 0, "wal_bytes": 0, "share_done": None,
            "reason": None, "transcript_bytes": None, "files": None,
            "failed_files": 0, "failed_examples": [], "missing_files": 0,
            "damaged_today": 0, "next": None, "trouble": None}


def _index_facts(provider: str) -> dict[str, Any]:
    active = _lifecycle._active(provider)
    unpublished = _lifecycle._unpublished(provider)
    if active is not None:
        facts = _one_index(active, "active")
        if unpublished:
            following = _one_index(unpublished[-1], "filling")
            facts["next"] = {name: following[name] for name in (
                "state", "generation", "file", "size_bytes", "share_done",
                "reason")}
    elif provider in (_store.read_pointer() or {}):
        facts = _no_index("lost")
    elif unpublished:
        facts = _one_index(unpublished[-1], "filling")
    else:
        facts = _no_index("absent")
    facts["damaged_today"] = _lifecycle._times_damaged(provider)
    return facts


def _one_index(ref: IndexRef, state: str) -> dict[str, Any]:
    facts = {**_no_index(state), "generation": ref.generation,
             "file": ref.path.name, "size_bytes": _size(ref.path),
             "wal_bytes": _store._log_size(ref.path)}
    if _lifecycle._is_known_damaged(ref):
        facts["state"] = "damaged"
        return facts
    try:
        with contextlib.closing(_store.connect(
                ref.path, "ro", _LOOK_BUSY_MS)) as conn:
            epoch = conn.execute("PRAGMA user_version").fetchone()[0]
            if epoch != _store.INDEX_EPOCH:
                facts["state"] = ("newer" if epoch > _store.INDEX_EPOCH
                                  else "older")
                return facts
            if (_store.tokenizer_behaviour() is None
                    and _store.has_search(conn)):
                facts["trouble"] = {"state": "no_fts5"}
            share = _store.get_meta(conn, "share_done")
            facts["share_done"] = 1.0 if state == "active" else share or 0.0
            facts["reason"] = _store.get_meta(conn, "reason")
            (facts["files"], facts["transcript_bytes"], facts["failed_files"],
             facts["missing_files"]) = conn.execute(
                "SELECT count(*), coalesce(sum(CASE WHEN unindexed = 0 "
                "AND source_state IN ('present', 'changed') "
                "THEN size_bytes END), 0), count(last_error), "
                "coalesce(sum(source_state = 'unavailable'), 0) "
                "FROM file WHERE kept_source = 0").fetchone()
            facts["failed_examples"] = [
                {"path": path, "error": error} for path, error in conn.execute(
                    "SELECT coalesce(container_path, path), last_error "
                    "FROM file WHERE kept_source = 0 "
                    "AND last_error IS NOT NULL ORDER BY id LIMIT ?",
                    (_EXAMPLES,))]
    except sqlite3.DatabaseError as exc:
        # A writer that commits just now tells nothing else about a fill.
        facts["state"] = ("damaged" if _store.is_damaged(exc)
                          else state if state == "filling" else "busy")
    return facts


def _kept_facts(whole: bool) -> dict[str, Any]:
    path = _kept.kept_path()
    unknown = 0 if whole else None
    facts: dict[str, Any] = {
        "state": "ready", "path": str(path), "size_bytes": _size(path),
        "kept_bytes": unknown, "kept_records": unknown,
        "archived_bytes": unknown, "archived_records": unknown,
        "carried_conversations": 0,
        "damaged_today": _lifecycle._times_damaged("kept"),
        "set_aside": [{"path": str(one), "size_bytes": _size(one)}
                      for one in _kept.damaged_stores()]}
    if _kept.is_lost() or not path.exists():
        facts["state"] = "lost" if _kept.is_lost() else "absent"
        return facts
    try:
        with contextlib.closing(_kept.open_kept(mode="ro")) as conn:
            for copy in _kept.kept_sources(conn) if whole else ():
                part = ("archived" if copy.source.origin == "archive"
                        else "kept")
                facts[f"{part}_bytes"] += copy.stored_bytes
                facts[f"{part}_records"] += copy.records
            facts["carried_conversations"], = conn.execute(
                "SELECT count(*) FROM carried_conversation").fetchone()
    except TranscriptStoreState:
        facts["state"] = "busy"
    except sqlite3.DatabaseError as exc:
        facts["state"] = "damaged" if _store.is_damaged(exc) else "busy"
    except _newer():
        facts["state"] = "newer"
    return facts


def _newer() -> type[Exception]:
    """What the opener raises for a kept store of a newer version."""
    import _cctally_db as db
    return db.DowngradeDetected


@contextlib.contextmanager
def _kept_or_empty() -> Iterator[sqlite3.Connection]:
    """The kept store, or an empty one where there is none yet: the old stores
    are asked about in both cases."""
    try:
        conn = _kept.open_kept(mode="ro")
    except TranscriptStoreState as exc:
        if exc.state != "absent":
            raise
        conn = sqlite3.connect(":memory:", isolation_level=None)
        _kept.create_schema_001(conn)
    with contextlib.closing(conn):
        yield conn


def _open_pids(path: Path) -> list[int] | None:
    import _cctally_db as db

    pids = db._db_family_open_pids(path)
    return None if pids is None else sorted(pids)


def _size(path: Path) -> int:
    try:
        return os.stat(path).st_size
    except OSError:
        return 0


def camel(value: Any) -> Any:
    """The same with the key names of a `--json` surface. Provider names and
    file names are keys of their own and have no underscore."""
    if isinstance(value, dict):
        return {re.sub(r"_([a-z])", lambda found: found[1].upper(), name):
                camel(one) for name, one in value.items()}
    if isinstance(value, list):
        return [camel(one) for one in value]
    return value


def damaged_copies(provider: str) -> int:
    """How many copies of deleted transcripts do not read back."""
    with contextlib.suppress(TranscriptStoreState, sqlite3.Error):
        ref = _store.serving_index(provider)
        if ref is not None:
            with contextlib.closing(_store.open_index(ref, mode="ro")) as conn:
                return conn.execute(
                    "SELECT count(*) FROM file WHERE kept_source <> 0 "
                    "AND last_error = ?",
                    (f"unavailable: {_sources.COPY_DAMAGED}",)).fetchone()[0]
    return 0


# --- db status ------------------------------------------------------------------

def status_lines(facts: dict[str, Any]) -> list[str]:
    """What `db status` prints below the migrations of the kept store."""
    from _lib_write_budget import format_size

    lines = []

    def line(name: str, *parts: str) -> None:
        lines.append(f"  {name:<48} {', '.join(parts)}")

    for provider, one in facts["indexes"].items():
        if one["file"] is None:
            line(f"{provider} index", {
                "absent": "not built yet",
                "lost": "missing; the next sync builds it again",
                "busy": "not readable now"}[one["state"]])
            continue
        for index in filter(None, (one, one["next"])):
            line(index["file"], _status_words(index),
                 format_size(index["size_bytes"]))
        for failed in one["failed_examples"]:
            lines.append(f"    cannot be read: {failed['path']} "
                         f"({failed['error']})")
        if one["failed_files"] > len(one["failed_examples"]):
            lines.append(f"    and {one['failed_files'] - _EXAMPLES} more")
    for source in facts["old_sources"]:
        size = source["size_bytes"]
        line(source["name"], "taken over" if source["state"] == "imported"
             else "waits to be taken over",
             *([] if size is None else [format_size(size)]))
    return lines


def _status_words(index: dict[str, Any]) -> str:
    if index["state"] == "filling":
        share = index["share_done"]
        return ("being built" if share is None
                else f"being built, {share:.0%} done")
    return {"active": "in use", "newer": "from a newer cctally",
            "older": "waits to be built again", "damaged": "damaged",
            "busy": "not readable now"}[index["state"]]


# --- db checkpoint ----------------------------------------------------------------

def active_indexes() -> list[IndexRef]:
    """The indexes with a write-ahead log. One that is being filled has none."""
    return [ref for ref in map(_lifecycle._active, _store.PROVIDERS)
            if ref is not None]


# --- db backup --------------------------------------------------------------------

def not_in_the_kept_store_yet() -> list[str]:
    """The old stores that still hold what no kept store has."""
    names = []
    old = _migration.old_store_path()
    if old.is_file():
        names.append(old.name)
    with contextlib.suppress(sqlite3.Error, OSError, TranscriptStoreState,
                             _index.AccountingDamaged, _newer()):
        with _kept_or_empty() as kept:
            names += [one["name"] for one in
                      _migration.describe_old_sources(kept)
                      if one["state"] == "aside"]
    return names


# --- db reindex-search --------------------------------------------------------------

@dataclasses.dataclass
class SearchCheck:
    """One search index before and after the command. ``before`` and ``after``
    are "consistent", "mismatch" or "error"."""
    name: str
    provider: str
    before: str
    action: str = "none"
    after: str = ""
    seconds: float = 0.0
    error: str | None = None


@dataclasses.dataclass
class SearchResult:
    """``outcome``: "verified", "mismatch", "repair-failed", "disk", "busy",
    "deferred", "unavailable", or "absent" when no index was built yet."""
    outcome: str
    indexes: list[SearchCheck] = dataclasses.field(default_factory=list)
    deferred_by: str | None = None
    need_bytes: int | None = None
    avail_bytes: int | None = None


#: The names the command has always used.
_SEARCH_NAMES = {"claude": "conversation_fts",
                 "codex": "codex_conversation_fts"}
_TITLES = "conversation_title_fts"


def check_search(*, repair: bool,
                 told: Callable[[str, float | None], None]) -> SearchResult:
    """Whether every search index is sound, was written by a tokenizer like
    this one's and has a row for every message. With ``repair`` one that is not
    is built again from the transcripts, as a new generation. ``told`` gets
    the name of an index that is built and the share that is done.

    An index holds no text to compare it with, so a posting that is there and
    says something else is not found.
    """
    if _store.tokenizer_behaviour() is None:
        return SearchResult("unavailable")
    result = SearchResult("absent")
    refs: list[IndexRef] = []
    with _index.maintenance_kept_away(_LOOK_PATIENCE) as held:
        if not held:
            return SearchResult("busy")
        for provider in _store.PROVIDERS:
            active = _lifecycle._active(provider)
            unpublished = _lifecycle._unpublished(provider)
            if active is not None:
                refs.append(active)
            elif unpublished:
                return SearchResult("deferred",
                                    deferred_by=unpublished[-1].path.name)
    if not refs:
        return result
    result.outcome = "verified"
    for ref in refs:
        checks = _check_one(ref)
        result.indexes += checks
        if all(one.before == "consistent" for one in checks):
            continue
        if any(one.before == "error" for one in checks):
            result.outcome = _worse(result.outcome, "busy")
            continue
        if not repair:
            result.outcome = _worse(result.outcome, "mismatch")
            continue
        result.outcome = _worse(result.outcome,
                                _build_again(ref, checks, result, told))
    return result


def _worse(one: str, other: str) -> str:
    order = ("verified", "mismatch", "busy", "disk", "repair-failed")
    return max(one, other, key=order.index)


def _check_one(ref: IndexRef) -> list[SearchCheck]:
    names = [_SEARCH_NAMES[ref.provider]]
    if ref.provider == "claude":
        names.append(_TITLES)
    checks = []
    for name in names:
        check = SearchCheck(name, ref.provider, "consistent")
        since = time.monotonic()
        try:
            sound = _is_sound(ref, name)
        except (sqlite3.Error, TranscriptStoreState) as exc:
            if isinstance(exc, sqlite3.Error) and _store.is_damaged(exc):
                sound = False
            else:
                check.before, check.error = "error", str(exc)
                sound = True
        if not sound:
            check.before = "mismatch"
        check.after = check.before
        check.seconds = time.monotonic() - since
        checks.append(check)
    return checks


def _is_sound(ref: IndexRef, name: str) -> bool:
    if name == _TITLES:
        # Against the titles, which are stored; that needs a statement that
        # writes, and is over at once.
        return _checks_itself(ref, name, 1)
    with contextlib.closing(_store.open_index(ref, mode="ro")) as conn:
        if (not _store.has_search(conn) or _store.get_meta(conn, "tokenizer")
                != _store.tokenizer_behaviour()):
            return False
        if conn.execute(
                "SELECT 1 FROM record r WHERE kind_no IS NOT NULL "
                "AND NOT EXISTS (SELECT 1 FROM fts_docsize d "
                "WHERE d.id = r.id) LIMIT 1").fetchone():
            return False
        if sqlite3.sqlite_version_info >= _READS_FTS:
            return [row for row, in conn.execute(
                "PRAGMA integrity_check(fts)")] == ["ok"]
    return _checks_itself(ref, "fts", 0)


def _checks_itself(ref: IndexRef, table: str, against_content: int) -> bool:
    lock = ProviderLock(ref.provider, _LOOK_PATIENCE)
    if not lock.acquire():
        raise TranscriptStoreState("busy", "another process is writing it")
    try:
        with contextlib.closing(_store.open_index(ref, mode="rw")) as conn:
            try:
                conn.execute(
                    f"INSERT INTO {table}({table}, rank) "
                    "VALUES ('integrity-check', ?)", (against_content,))
            except sqlite3.DatabaseError as exc:
                if _store.is_damaged(exc):
                    return False
                raise
            return True
    finally:
        lock.release()


def _build_again(ref: IndexRef, checks: list[SearchCheck],
                 result: SearchResult, told) -> str:
    bad = [one for one in checks if one.before == "mismatch"]
    since = time.monotonic()
    told(bad[0].name, None)
    fill = _lifecycle.run_fill(
        ref.provider, reason="rebuild",
        progress=lambda _, now: told(bad[0].name, now.share_done))
    if fill.outcome == "disk_full":
        import shutil
        result.need_bytes = _size(ref.path) + _lifecycle.MIN_FREE_BYTES
        result.avail_bytes = shutil.disk_usage(ref.path.parent).free
        for one in bad:
            one.action = "refused"
        return "disk"
    if fill.outcome != "published":
        for one in bad:
            one.error = fill.outcome
        return "repair-failed" if fill.outcome == "damaged" else "busy"
    active = _lifecycle._active(ref.provider)
    after = {one.name: one for one in _check_one(active)}
    for one in bad:
        one.action = "rebuilt"
        one.seconds = time.monotonic() - since
        one.after, one.error = after[one.name].before, after[one.name].error
    return ("verified" if all(one.after == "consistent" for one in bad)
            else "repair-failed")


def now_text() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
