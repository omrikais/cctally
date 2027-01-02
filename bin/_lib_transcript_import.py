"""Reading the stores that held a copy of every transcript, whatever version
wrote them.

A source is opened read-only and with this module's statements alone: none of
the code that kept those stores runs. A table or column that an older version
did not have reads as missing.

* `OldFile` answers, for one transcript file, whose a record is. In this order:
  the stamp of the row with its conversation and uuid, that row's gap, the
  account in the row; then, without a row, a stamp with the record's digest,
  and a gap at its place when the file still begins with what was read of it.
  A record that nothing speaks for, although it was there, stays unknown.
* `sessions` and `codex_paths` lead through the rows, for those that no original
  has. Every step is one of an index: a store of 47 GB is never sorted, and the
  text of a row is read only when it is kept.

A row that SQLite cannot read is counted and passed over. Where the way to the
rows is broken, `OldStoreUnreadable` says so: damage in here never looks like
damage of the index that is being filled.
"""
from __future__ import annotations

import collections
import contextlib
import dataclasses
import datetime as dt
import functools
import json
import sqlite3
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, NamedTuple

import _lib_transcript_store as _store
from _lib_transcript_kept import AccountAnswer, ExactAccount

#: The digest of evidence that names no bytes. It speaks for a place in a file
#: whose beginning was proven.
ANY_BYTES = bytes(32)
#: The same without a proof. It is kept, and never applied.
UNPROVEN_BYTES = b"\xff" * 32
KINDS = ("family", "quarantined", "cache_tables")

_FETCH = 500


@dataclasses.dataclass(frozen=True)
class OldSource:
    """``name`` is unique in a data folder and never given again. ``state``:
    "aside", "imported" for both providers, or "removed"."""
    name: str
    kind: str
    path: Path
    state: str = "aside"


class OldRow(NamedTuple):
    """``key`` is the conversation. ``identity`` is what a record of an
    original is compared by: the uuid, or what `record_identity` numbers."""
    row_id: int
    path: str
    offset: int
    key: str | None
    timestamp_utc: str | None
    identity: Any


class OldStoreUnreadable(Exception):
    """SQLite cannot read a part of an old store. It is counted already."""


def instant(stamp: Any) -> dt.datetime | None:
    if not isinstance(stamp, str):
        return None
    try:
        found = dt.datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return None
    return found if found.tzinfo else found.replace(tzinfo=dt.timezone.utc)


def _text(value: bytes) -> str:
    # An index cannot hold what is not UTF-8.
    return value.decode("utf-8", "replace")


class OldStore:
    """One old source, open for reading."""

    def __init__(self, source: OldSource,
                 cutover: Callable[[], str | None] = lambda: None):
        """``cutover`` gives the account that was in use when accounts began.
        """
        self.source = source
        self.cutover_account = cutover
        self.conn = _store.connect(source.path, "ro")
        self.conn.text_factory = _text
        self._prefix = "old_" if source.kind == "cache_tables" else ""
        self._columns: dict[str, tuple[str, ...]] = {}
        self._last: dict[str, int | None] = {}
        #: Rows that could not be read, by reason.
        self.unreadable: collections.Counter = collections.Counter()
        #: Nothing in it is younger.
        self.written_until = dt.datetime.fromtimestamp(
            source.path.stat().st_mtime, dt.timezone.utc)

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> "OldStore":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    def table(self, name: str) -> str:
        """The table's name here. The tables of cache.db were renamed."""
        return f"{self._prefix}{name}"

    def columns(self, name: str) -> tuple[str, ...]:
        """None of them when the table is missing."""
        if name not in self._columns:
            self._columns[name] = ()
            try:
                self._columns[name] = tuple(
                    row[1] for row in self.conn.execute(
                        f"PRAGMA table_info({self.table(name)})"))
            except sqlite3.DatabaseError as exc:
                self._pass_over(exc)
        return self._columns[name]

    @property
    def is_damaged(self) -> bool:
        return bool(self.unreadable)

    def in_order(self) -> bool:
        """Whether `sessions` finds its way without reading every row. The
        tables of cache.db lost their indexes when they were renamed."""
        return (not self.columns("conversation_messages")
                or self._has_index("idx_conv_session_uuid"))

    def _has_index(self, name: str) -> bool:
        with contextlib.suppress(OldStoreUnreadable), self._reading():
            return self.conn.execute(
                "SELECT 1 FROM sqlite_schema WHERE type = 'index' "
                "AND name = ?", (name,)).fetchone() is not None
        return False

    def _says(self, table: str, column: str, value: str) -> bool:
        try:
            return column in self.columns(table) and self.conn.execute(
                f"SELECT 1 FROM {table} WHERE {column} = ?",
                (value,)).fetchone() is not None
        except sqlite3.DatabaseError as exc:
            self._pass_over(exc)
            return False

    # --- whose a record is ---------------------------------------------------

    def needs_cutover(self) -> bool:
        """Whether a Claude row without an account waits for the one that was
        in use when accounts began."""
        return bool(self.columns("conversation_messages")) and (
            self.source.kind == "cache_tables"
            or "account_key" not in self.columns("conversation_messages")
            or not self._says("schema_migrations", "name",
                              "005_conversation_account_dimension"))

    @functools.cached_property
    def stamps_are_complete(self) -> bool:
        """Whether every row has a stamp or a gap, so that nobody has to look
        for one without."""
        return self.source.kind != "cache_tables" and self._says(
            "cache_meta", "key", "claude_account_stamp_coverage_complete")

    def claude_paths(self, after: str = "") -> Iterator[str]:
        """Every transcript file that something here speaks of, in order."""
        with self._reading():
            yield from self._claude_paths(after)

    def _claude_paths(self, after: str) -> Iterator[str]:
        tables = [(name, column) for name, column in (
            ("conversation_source_files", "path"),
            ("claude_conversation_account_stamps", "canonical_source_path"),
            ("claude_conversation_account_stamp_gaps", "source_path"),
            ("conversation_messages", "source_path"))
            if self.source.kind != "cache_tables"
            or name == "conversation_messages"]
        tables = [one for one in tables if self.columns(one[0])]
        at = after
        while True:
            # The next one in each table: one step of an index.
            found = [path for path, in (self.conn.execute(
                f"SELECT min({column}) FROM {self.table(name)} "
                f"WHERE {column} > ?", (at,)).fetchone()
                for name, column in tables) if path is not None]
            if not found:
                return
            at = min(found)
            yield at

    def old_file(self, path: str) -> "OldFile":
        return OldFile(self, path)

    # --- the rows -------------------------------------------------------------

    def sessions(self, after: str | None) -> Iterator[str | None]:
        """The conversations of the Claude rows, in order. The rows without
        one come first and count as one. Only an index is read."""
        with self._reading():
            yield from self._sessions(after)

    def _sessions(self, after: str | None) -> Iterator[str | None]:
        if not self.columns("conversation_messages"):
            return
        name = self.table("conversation_messages")
        if after is None:
            if self.conn.execute(
                    f"SELECT 1 FROM {name} WHERE session_id IS NULL LIMIT 1"
                    ).fetchone():
                yield None
            after = ""
            if self.conn.execute(
                    f"SELECT 1 FROM {name} WHERE session_id = '' LIMIT 1"
                    ).fetchone():
                yield ""
        while True:
            after, = self.conn.execute(
                f"SELECT min(session_id) FROM {name} WHERE session_id > ?",
                (after,)).fetchone()
            if after is None:
                return
            yield after

    def messages_of(self, session: str | None) -> list[tuple[str, int]]:
        """The uuid and the number of every row of a conversation."""
        with self._reading():
            return self.conn.execute(
                "SELECT uuid, id FROM "
                f"{self.table('conversation_messages')} "
                "WHERE session_id IS ? ORDER BY uuid, id",
                (session,)).fetchall()

    def message(self, row_id: int) -> OldRow | None:
        return self._facts(self.table("conversation_messages"), _CLAUDE_FACTS,
                           row_id)

    def codex_paths(self, after: str) -> Iterator[str]:
        if not self.columns("codex_conversation_events"):
            return
        while True:
            with self._reading():
                after, = self.conn.execute(
                    "SELECT min(source_path) FROM "
                    f"{self.table('codex_conversation_events')} "
                    "WHERE source_path > ?", (after,)).fetchone()
            if after is None:
                return
            yield after

    def codex_rows(self, path: str) -> Iterator[OldRow]:
        """The Codex rows of one rollout, in order."""
        with self._reading():
            yield from self._codex_rows(path)

    def _codex_rows(self, path: str) -> Iterator[OldRow]:
        name = self.table("codex_conversation_events")
        rows = self.conn.execute(
            f"SELECT id FROM {name} WHERE source_path = ? "
            "ORDER BY line_offset", (path,))
        while part := rows.fetchmany(_FETCH):
            marks = ", ".join("?" * len(part))
            try:
                found = {row[0]: row for row in self.conn.execute(
                    f"SELECT id, {', '.join(_CODEX_FACTS)} FROM {name} "
                    f"WHERE id IN ({marks})", [row_id for row_id, in part])}
            except sqlite3.DatabaseError:
                # One by one below, where it is counted.
                found = {}
            for row_id, in part:
                row = found.get(row_id)
                row = (_old_row(row) if row is not None
                       else self._facts(name, _CODEX_FACTS, row_id))
                if row is not None:
                    yield row

    def last_number(self, provider: str) -> int | None:
        table, _ = _ROWS_OF[provider]
        if table not in self._last:
            self._last[table] = None
            if self.columns(table):
                try:
                    self._last[table], = self.conn.execute(
                        f"SELECT max(id) FROM {self.table(table)}").fetchone()
                except sqlite3.DatabaseError as exc:
                    self._pass_over(exc)
        return self._last[table]

    def by_number(self, provider: str, after: int) -> Iterator[OldRow]:
        """Every row by its number, for a store with a damaged index. A damaged
        part is stepped over."""
        table, facts = _ROWS_OF[provider]
        last = self.last_number(provider)
        if last is None and self.is_damaged and self.columns(table):
            # Its last page is broken. The steps double, so they end.
            last = 1 << 62
        name = self.table(table)
        step = 1
        while last is not None and after < last:
            numbers: list[int] = []
            try:
                for number, in self.conn.execute(
                        f"SELECT id FROM {name} WHERE id > ? ORDER BY id "
                        "LIMIT ?", (after, _FETCH)):
                    numbers.append(number)
                if not numbers:
                    return
            except sqlite3.DatabaseError as exc:
                self._pass_over(exc)
                if not numbers:
                    after, step = after + step, step * 2
                    continue
            step = 1
            for number in numbers:
                found = self._facts(name, facts, number)
                if found is not None:
                    yield found
            after = numbers[-1]

    def _facts(self, name: str, facts: tuple[str, ...],
               row_id: int) -> OldRow | None:
        try:
            row = self.conn.execute(
                f"SELECT id, {', '.join(facts)} FROM {name} WHERE id = ?",
                (row_id,)).fetchone()
        except sqlite3.DatabaseError as exc:
            self._pass_over(exc)
            return None
        return row and _old_row(row)

    def _pass_over(self, exc: sqlite3.DatabaseError) -> None:
        if not _store.is_damaged(exc):
            raise exc
        self.unreadable[str(exc)] += 1

    @contextlib.contextmanager
    def _reading(self) -> Iterator[None]:
        try:
            yield
        except sqlite3.DatabaseError as exc:
            self._pass_over(exc)
            raise OldStoreUnreadable(str(exc)) from exc

    def newest_of(self, provider: str, row: OldRow) -> str | None:
        """The newest time of the row's conversation here."""
        with self._reading():
            return self._newest_of(provider, row)

    def _newest_of(self, provider: str, row: OldRow) -> str | None:
        if provider == "codex":
            # A rollout is one conversation, but for what it was forked from.
            found = self.conn.execute(
                "SELECT max(timestamp_utc) FROM "
                f"{self.table('codex_conversation_events')} "
                "WHERE source_path = ?", (row.path,))
        elif self._has_index("idx_conv_session_ts"):
            found = self.conn.execute(
                "SELECT max(timestamp_utc) FROM "
                f"{self.table('conversation_messages')} WHERE session_id IS ?",
                (row.key,))
        else:
            found = self.conn.execute(
                "SELECT max(timestamp_utc) FROM "
                f"{self.table('conversation_messages')} "
                "WHERE source_path = ?", (row.path,))
        return found.fetchone()[0]

    # --- what is kept of a row -------------------------------------------------

    def claude_body(self, row: OldRow,
                    account: Callable[[OldRow], str | None]) -> dict | None:
        names = [name for name in _MESSAGE if name in self.columns(
            "conversation_messages")]
        values = self._whole("conversation_messages", names, row.row_id)
        if values is None:
            return None
        return {"account": account(row), "row": {
            **_MESSAGE, **{name: value for name, value in zip(names, values)
                           if value is not None}}}

    def codex_body(self, row: OldRow) -> dict | None:
        names = [*_EVENT, "payload_json"]
        has_account = "account_key" in self.columns("codex_conversation_events")
        values = self._whole("codex_conversation_events", names + (
            ["account_key"] if has_account else []), row.row_id)
        if values is None:
            return None
        return {"account": values[len(names)] if has_account else None,
                "event": dict(zip(_EVENT, values)),
                "line": values[len(_EVENT)]}

    def _whole(self, table: str, names: list[str],
               row_id: int) -> tuple | None:
        try:
            return self.conn.execute(
                f"SELECT {', '.join(names)} FROM {self.table(table)} "
                "WHERE id = ?", (row_id,)).fetchone()
        except sqlite3.DatabaseError as exc:
            self._pass_over(exc)
            return None

    def titles(self) -> list[tuple[str, str, str, int]]:
        """Conversation, title, file and place of every title that names its
        file."""
        found: list[tuple[str, str, str, int]] = []
        if not self.columns("conversation_ai_titles"):
            return found
        with contextlib.suppress(OldStoreUnreadable), self._reading():
            for row in self.conn.execute(
                    "SELECT session_id, ai_title, source_path, byte_offset "
                    f"FROM {self.table('conversation_ai_titles')} "
                    "WHERE source_path IS NOT NULL ORDER BY session_id"):
                found.append(row)
        return found


#: The columns of `MessageRow` that a row has, with what one lacks.
_MESSAGE = {
    "session_id": None, "uuid": None, "parent_uuid": None,
    "timestamp_utc": None, "entry_type": "", "text": "", "blocks_json": "[]",
    "model": None, "msg_id": None, "req_id": None, "cwd": None,
    "git_branch": None, "is_sidechain": 0, "source_tool_use_id": None,
    "stop_reason": None, "attribution_skill": None, "attribution_plugin": None}
_EVENT = ("source_path", "source_root_key", "conversation_key",
          "native_thread_id", "root_thread_id", "parent_thread_id")
_CLAUDE_FACTS = ("source_path", "byte_offset", "session_id", "timestamp_utc",
                 "uuid")
#: In front of the payload, so that it is not read for them.
_CODEX_FACTS = ("source_path", "line_offset", "conversation_key",
                "timestamp_utc", "record_type", "event_type", "call_id")
_ROWS_OF = {"claude": ("conversation_messages", _CLAUDE_FACTS),
            "codex": ("codex_conversation_events", _CODEX_FACTS)}


def _old_row(row: tuple) -> OldRow:
    row_id, path, offset, key, stamp, *rest = row
    return OldRow(row_id, path, offset, key, stamp,
                  rest[0] if len(rest) == 1 else (stamp, *rest))


def packed(body: dict) -> bytes:
    """The bytes of a kept row, always the same for the same row."""
    return json.dumps(body, sort_keys=True, ensure_ascii=False,
                      separators=(",", ":")).encode("utf-8", "surrogatepass")


# --- whose a record is --------------------------------------------------------

_NEW = AccountAnswer("new")
_UNKNOWN = AccountAnswer("unknown")


class OldFile:
    """What one old source knows about the accounts of one transcript file."""

    def __init__(self, store: OldStore, path: str):
        self.path = path
        self.store = store
        self._conn = store.conn
        self.incarnation: str | None = None
        self.committed = 0
        self.prefix_hash: bytes | None = None
        self.stat: tuple = (None, None, None)
        self._read_until: dt.datetime | None = None
        #: By place: incarnation, digest and account of each stamp.
        self._stamps: dict[int, list[tuple[str, bytes, str | None]]] = {}
        self._by_digest: dict[bytes, tuple[int, str | None]] = {}
        self._gaps: dict[int, tuple[str, str | None]] = {}
        self._used: set[tuple[int, bytes]] = set()
        self._rows: dict[int, int] | None = None
        self._messages: dict[tuple, int] = {}
        self._proven: bool | None = None
        self.damaged = False
        with self._reading():
            self._load()

    @contextlib.contextmanager
    def _reading(self) -> Iterator[None]:
        try:
            yield
        except sqlite3.DatabaseError as exc:
            self.store._pass_over(exc)
            self.damaged = True

    def _load(self) -> None:
        store, conn, path = self.store, self._conn, self.path
        known = store.columns("conversation_source_files")
        if known and store.source.kind != "cache_tables":
            names = ("last_byte_offset", "last_ingested_at", "size_bytes",
                     "mtime_ns", "inode", "source_incarnation_id",
                     "committed_prefix_sha256")
            row = conn.execute(
                "SELECT " + ", ".join(
                    name if name in known else "NULL" for name in names)
                + " FROM conversation_source_files WHERE path = ?",
                (path,)).fetchone()
            if row is not None:
                self.committed = row[0] or 0
                self._read_until = instant(row[1])
                self.stat = row[4], row[2], row[3]
                self.incarnation = row[5]
                self.prefix_hash = _hash(row[6])
        if store.columns("claude_conversation_account_stamps"):
            for incarnation, offset, digest, account in conn.execute(
                    "SELECT source_incarnation_id, byte_offset, "
                    "record_sha256, account_key "
                    "FROM claude_conversation_account_stamps "
                    "WHERE canonical_source_path = ?", (path,)):
                digest = _hash(digest)
                if digest is None:
                    continue
                self._stamps.setdefault(offset, []).append(
                    (incarnation, digest, account))
                self._by_digest[digest] = offset, account
        if store.columns("claude_conversation_account_stamp_gaps"):
            self._gaps = {offset: (cause, account)
                          for offset, cause, account in conn.execute(
                "SELECT byte_offset, cause, account_key "
                "FROM claude_conversation_account_stamp_gaps "
                "WHERE source_path = ?", (path,))}

    @property
    def is_known(self) -> bool:
        """Whether the old store had read anything of this file, or may have.
        """
        return bool(self.store.is_damaged or self.committed or self._stamps or self._gaps
                    or self._read_until or self._places())

    def _places(self) -> dict[int, int]:
        """The place of every row of this file, by its number."""
        if self._rows is None:
            self._rows = {}
            if self.store.columns("conversation_messages"):
                with self._reading():
                    for row_id, offset, session, uuid in self._conn.execute(
                            "SELECT id, byte_offset, session_id, uuid FROM "
                            f"{self.store.table('conversation_messages')} "
                            "WHERE source_path = ? ORDER BY byte_offset",
                            (self.path,)):
                        self._rows[row_id] = offset
                        self._messages.setdefault((session, uuid), row_id)
        return self._rows

    def _row_of(self, session: str | None, uuid: str | None) -> int | None:
        """The number of this file's row of a message."""
        self._places()
        return self._messages.get((session, uuid))

    def answer(self, session: str | None, uuid: str | None, offset: int,
               digest: bytes, timestamp: str | None,
               proven: Callable[["OldFile"], bool]) -> AccountAnswer:
        """Whose this record is. "new" when it came after the last time that
        the old store read the file; "unknown" when it was there and nothing
        speaks for it."""
        at = self._at(offset, digest)
        if at is not None:
            # The record's own place and bytes: no row can say more.
            return at
        row_id = self._row_of(session, uuid)
        if row_id is not None:
            return self._row_account(row_id)
        if digest in self._by_digest:
            place, account = self._by_digest[digest]
            self._used.add((place, digest))
            return AccountAnswer("recorded", account)
        if offset in self._gaps and self.is_proven(proven):
            return self._gap(offset)
        return self._unexplained(offset, timestamp, proven)

    def account_of(self, row: OldRow) -> str | None:
        """Whose a row is that no original has any more."""
        answer = self._row_account(row.row_id, row.offset, uses=False)
        return answer.account_key

    def _at(self, offset: int, digest: bytes) -> AccountAnswer | None:
        for _, stamped, account in self._stamps.get(offset, ()):
            if stamped == digest:
                self._used.add((offset, digest))
                return AccountAnswer("recorded", account)
        return None

    def _gap(self, offset: int, uses: bool = True) -> AccountAnswer:
        cause, account = self._gaps[offset]
        if uses:
            self._used.add((offset, ANY_BYTES))
        return AccountAnswer("gap", account, cause)

    def _row_account(self, row_id: int, offset: int | None = None,
                     uses: bool = True) -> AccountAnswer:
        if offset is None:
            offset = self._places()[row_id]
        stamps = sorted(self._stamps.get(offset, ()),
                        key=lambda one: one[0] != self.incarnation)
        if stamps:
            _, digest, account = stamps[0]
            if uses:
                self._used.add((offset, digest))
            return AccountAnswer("recorded", account)
        if offset in self._gaps:
            return self._gap(offset, uses)
        if uses:
            self._used.add((offset, ANY_BYTES))
        return AccountAnswer("recorded", self._stored_account(row_id))

    def _stored_account(self, row_id: int) -> str | None:
        account = None
        if "account_key" in self.store.columns("conversation_messages"):
            with self._reading():
                row = self._conn.execute(
                    "SELECT account_key FROM "
                    f"{self.store.table('conversation_messages')} "
                    "WHERE id = ?", (row_id,)).fetchone()
                # An index can name a row that its table lacks.
                account = row and row[0]
        if account is None and self.store.needs_cutover():
            return self.store.cutover_account()
        return account

    def is_proven(self, proven: Callable[["OldFile"], bool]) -> bool:
        """Whether the file still begins with everything that was read of it.
        """
        if self._proven is None:
            self._proven = bool(self.committed and self.prefix_hash
                                and proven(self))
        return self._proven

    def _unexplained(self, offset: int, timestamp: str | None,
                     proven) -> AccountAnswer:
        until, at = self._read_until, instant(timestamp)
        if self.store.is_damaged:
            # What it had about this record may be in the part that is lost.
            until = max(until or self.store.written_until,
                        self.store.written_until)
        if until is None:
            # It has rows and no word of when it read the file.
            if not self._places():
                return _UNKNOWN if offset <= max(
                    (*self._stamps, *self._gaps), default=-1) else _NEW
            # Nothing in it is younger than that, if this cannot be read.
            until = self.store.written_until
            with self._reading():
                until = instant(self._conn.execute(
                    "SELECT max(timestamp_utc) FROM "
                    f"{self.store.table('conversation_messages')} "
                    "WHERE source_path = ?", (self.path,)).fetchone()[0])
        later = at is not None and until is not None and at > until
        if later and offset >= self.committed:
            return _NEW
        if not self.damaged and self.is_proven(proven):
            return _UNKNOWN if offset < self.committed else _NEW
        return _NEW if later else _UNKNOWN

    def left_over(self, digest: bytes) -> list[ExactAccount]:
        """The evidence that no record was found for. ``digest`` stands for
        the bytes of what has none."""
        entries = [
            ExactAccount(offset, stamped, "recorded", account)
            for offset, stamps in self._stamps.items()
            for _, stamped, account in stamps
            if (offset, stamped) not in self._used]
        entries += [
            ExactAccount(offset, digest, "gap", account, cause)
            for offset, (cause, account) in self._gaps.items()
            if (offset, ANY_BYTES) not in self._used]
        if not self.store.stamps_are_complete:
            entries += [
                ExactAccount(offset, digest, "recorded",
                             self._stored_account(row_id))
                for row_id, offset in self._places().items()
                if offset not in self._stamps and offset not in self._gaps
                and (offset, ANY_BYTES) not in self._used]
        return entries

    def end(self, entries: Iterable[ExactAccount]) -> int:
        """How far the old store had read the file, as far as it says."""
        return max([self.committed, *(entry.offset + 1
                                      for entry in entries)])


def _hash(text: Any) -> bytes | None:
    try:
        found = bytes.fromhex(text)
    except (TypeError, ValueError):
        return None
    return found if len(found) == 32 else None
