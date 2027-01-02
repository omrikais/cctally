"""Reading conversations: metadata from the index, text from the originals.

`TranscriptReader` stands where a kernel used to take a connection. A kernel
asks it for rows with ``execute`` and for text with ``claude_rows``,
``codex_content``, ``records`` or ``lines``. The reader keeps the rules between the two:

* A store session is short and never open while an original is read. It would
  hold back the owner's writes for as long as the read takes.
* A text is shown only when its bytes have the digest that the index holds.
  Otherwise there is a gap, with its state and its reason.
* All sessions of one reader see one generation. When another one was
  published in between, `TranscriptChanged` is raised, and the caller starts
  again with a new reader instead of answering with a mixture.

A narrowed reader sees one account. `scope_to_account` shadows the views of
the index with TEMP ones on its own connection, so no kernel can forget it.
"""
from __future__ import annotations

import collections
import contextlib
import dataclasses
import json
import math
import os
import sqlite3
import threading
import time
from typing import (Any, Callable, Iterable, Iterator, NamedTuple,
                    Sequence)

import _cctally_core
import _lib_codex_conversation as _codex
import _lib_transcript_sources as _sources
import _lib_transcript_store as _store
from _lib_accounts import UNATTRIBUTED
from _lib_transcript_sources import (ParsedRecord, RecordAddress, RecordGap,
                                     SourceUnavailable, StatKey)

#: How long the reads of originals may take in one request.
DEADLINE_SECONDS = 15.0
#: How long a conversation with a gap is remembered: paging through it must not
#: read every file again, and what comes back has to show soon.
GAP_SECONDS = 30.0

#: The states a conversation shows when it is not "present", the most telling
#: one first.
_STATES = ("changed", "missing_pending", "unavailable", "deleted",
           "out_of_scope")

#: How ``last_error`` begins for a file that could not be opened. Its reason
#: follows.
_NOT_OPENED = "unavailable: "

#: A deleted file `f` of which everything that was read is served by its copy.
_COPY_SERVES = (
    "EXISTS (SELECT 1 FROM file k WHERE k.path = f.path AND k.kept_source > 0 "
    "AND k.at_end = 1 AND k.unindexed = 0 "
    "AND k.committed_offset >= f.committed_offset)")

class _Names(NamedTuple):
    """The views of one provider's index, and the column with the
    conversation's key in them."""
    messages: str
    listed: str
    key: str


_NAMES = {
    "claude": _Names("conversation_messages", "conversation_sessions",
                     "session_id"),
    "codex": _Names("codex_conversation_messages",
                    "codex_conversation_rollups", "conversation_key"),
}

#: The columns of a selected row, before the four of its place. The first 18
#: of a Claude row are the ones an assembly takes; a Codex row leaves out what
#: it does not have.
_ROW_COLUMNS = {
    "claude": (
        "m.id, m.uuid, m.timestamp_utc, m.entry_type, m.model, "
        "m.msg_id, m.req_id, m.is_sidechain, m.cwd, m.git_branch, "
        "m.source_path, m.parent_uuid, m.source_tool_use_id, "
        "m.stop_reason, m.attribution_skill, m.attribution_plugin, "
        "m.session_id"),
    "codex": (
        "m.id, m.id, m.timestamp_utc, "
        "(SELECT value FROM main.word WHERE id = r.kind_no), "
        "(SELECT value FROM main.word WHERE id = r.turn_no), "
        "(SELECT value FROM main.word WHERE id = r.model_no), "
        "(SELECT native_thread_id FROM main.thread WHERE id = r.thread_no), "
        "(SELECT root_thread_id FROM main.thread WHERE id = r.thread_no), "
        "(SELECT parent_thread_id FROM main.thread WHERE id = r.thread_no), "
        "NULL, m.source_path, NULL, NULL, NULL, NULL, NULL, "
        "m.conversation_key"),
}

#: A file of the conversation is not what was indexed.
_READ_AGAIN = RecordGap("changed", "read_again")


class TranscriptChanged(Exception):
    """Another generation serves now, or a record was replaced: whatever was
    read so far belongs to the one before."""


class TranscriptLine(NamedTuple):
    """One original line. ``is_first`` is not set for a message that a resumed
    session wrote again."""
    entry_type: str
    timestamp_utc: str | None
    is_first: bool
    data: bytes


#: Where a Codex record stands: its file's path and its offset there.
Position = tuple[str, int]


class CodexIndexed(NamedTuple):
    """What the index knows of a Codex conversation's messages, in their order.

    A row has no text, and as its detail only the facts that pairing, folding
    and dividing need: `_lib_codex_conversation.MARKED_REASONING` pairs such
    rows. ``detail_bytes`` is the length of the whole detail."""
    rows: list[_codex.CodexNormalizedRow]
    detail_bytes: dict[Position, int]
    ids: dict[Position, int]


@dataclasses.dataclass(frozen=True)
class SourceState:
    """Whether a conversation's originals can be read.

    ``state`` is "present" as long as any of them can. ``incomplete`` counts
    the files that are not read to their end, or of which something is
    missing here; ``reason`` says why, in one word."""
    state: str = "present"
    reason: str | None = None
    incomplete: int = 0

    def fields(self) -> dict:
        """What a response says about it. Nothing while all is well."""
        out: dict = {}
        if self.state != "present":
            out["source_state"] = self.state
        if self.incomplete:
            out["incomplete"] = self.incomplete
        if out and self.reason:
            out["source_state_reason"] = self.reason
        return out


PRESENT = SourceState()


def open_reader(provider: str, *, account: str | None = None,
                policy: str = "interactive",
                deadline_s: float = DEADLINE_SECONDS,
                attach: tuple[str, ...] = ("cache",),
                cancelled: Callable[[], bool] | None = None,
                ) -> "TranscriptReader":
    """A reader of one provider's conversations, for one request or command.

    ``policy`` "command" lets the first session finish what a stopped owner
    left. ``cancelled`` is asked while originals are read and statements run.
    """
    return TranscriptReader(provider, account=account, policy=policy,
                            deadline_s=deadline_s, attach=attach,
                            cancelled=cancelled)


class TranscriptReader:
    """See the module text. A context manager for one thread."""

    def __init__(self, provider: str, *, account: str | None, policy: str,
                 deadline_s: float, attach: tuple[str, ...],
                 cancelled: Callable[[], bool] | None):
        self.provider = provider
        self.store = f"transcripts-{provider}"
        #: The provider's views and their key.
        self.names = _NAMES[provider]
        self.account = account
        #: The published generation, once a session was open.
        self.generation: int | None = None
        #: The share of the originals that is read, while no generation was
        #: published yet; else None.
        self.indexing: float | None = None
        self._policy = policy
        self._attach = attach
        self._cancelled = cancelled
        self._deadline = time.monotonic() + deadline_s
        self._identity: tuple | None = None
        self._unit: contextlib.ExitStack | None = None
        self._conn: sqlite3.Connection | None = None
        self._explicit = False
        self._gaps: dict[str, collections.Counter] = {}
        #: The files of which everything that was asked for came from a copy.
        self._copied: dict[str, set[int]] = {}
        self._indexed: tuple[str, CodexIndexed | None] | None = None

    @property
    def identity(self) -> tuple:
        """What tells this index from every other one."""
        return (str(self.path), *self._identity)

    def has_gaps(self, session_id: str) -> bool:
        """Whether a record of the conversation had no text when it was read."""
        return session_id in self._gaps

    def good_until(self, session_id: str) -> float:
        """How long what was built from a conversation may be used while its
        `places` stay the same, on the clock of `time.monotonic`. A record
        without text may be readable again although nothing about its file
        changed, for example once a decoder is there."""
        return (time.monotonic() + GAP_SECONDS if self.has_gaps(session_id)
                else math.inf)

    def gap(self, session_id: str) -> RecordGap | None:
        """The most telling gap that was met in the conversation."""
        return min(self._gaps.get(session_id, ()), key=_rank, default=None)

    def __enter__(self) -> "TranscriptReader":
        return self

    def __exit__(self, _kind, exc, _trace) -> None:
        self.end_unit()
        if isinstance(exc, sqlite3.DatabaseError):
            self._access().note_transcript_trouble(self.store, exc)

    @staticmethod
    def _access():
        import _cctally_store_access
        return _cctally_store_access

    # --- store sessions ------------------------------------------------------

    @contextlib.contextmanager
    def unit(self) -> Iterator[sqlite3.Connection]:
        """One short store session. Text cannot be read inside it."""
        self.end_unit()
        conn = self._open()
        self._explicit = True
        try:
            yield conn
        finally:
            self._explicit = False
            self.end_unit()

    def execute(self, sql: str, parameters: Sequence = ()):
        """Run a statement in the open session, or in a new one that lasts
        until text is read or `end_unit` is called."""
        conn = self._conn if self._conn is not None else self._open()
        return conn.execute(sql, parameters)

    def end_unit(self) -> None:
        if self._explicit:
            raise RuntimeError("the unit ends where it was opened")
        unit, self._unit, self._conn = self._unit, None, None
        if unit is not None:
            unit.close()

    def _open(self) -> sqlite3.Connection:
        access = self._access()
        stack = contextlib.ExitStack()
        try:
            if self._policy == "command":
                session = stack.enter_context(access.command_session(
                    self.store, attach=self._attach, account=self.account,
                    policy="command", startup=self._identity is None))
            else:
                session = stack.enter_context(access.QueryService.session(
                    self.store, attach=self._attach, account=self.account,
                    policy=self._policy))
            conn = session.conn
            if self._cancelled is not None:
                conn.set_progress_handler(self._is_cancelled, 1000)
            self._bind(session)
        except BaseException:
            stack.close()
            raise
        self._unit, self._conn = stack, conn
        return conn

    def _is_cancelled(self) -> int:
        return 1 if self._cancelled() else 0

    def _bind(self, session) -> None:
        ref = session.conn.transcript_index
        identity = (ref.generation,
                    session.identity.stores["primary"].incarnation)
        if self._identity is not None:
            if identity != self._identity:
                raise TranscriptChanged(f"generation {ref.generation}")
            return
        self._identity, self.generation = identity, ref.generation
        self.path = ref.path
        if not ref.active and _store.get_meta(
                session.conn, "finished_at_utc") is None:
            self.indexing = float(
                _store.get_meta(session.conn, "share_done") or 0.0)

    def recheck(self) -> None:
        """Raise `TranscriptChanged` when another generation serves by now."""
        self.end_unit()
        if self._identity is None:
            return
        try:
            ref = _store.serving_index(self.provider)
        except _store.TranscriptStoreState:
            return      # Its owner is told by whoever opens it next.
        if ref is None or ref.generation != self.generation:
            raise TranscriptChanged("another generation serves")

    def has_fts(self) -> bool:
        """Whether this SQLite can search the index."""
        import _lib_conversation_fts_integrity as integrity
        return integrity.fts5_module_available() and self.execute(
            "SELECT 1 FROM main.sqlite_master WHERE name = 'fts'"
            ).fetchone() is not None

    def not_searchable(self, filter_sql: str = "",
                       filter_params: Sequence = ()) -> frozenset[str]:
        """The listed conversations whose words the index does not have, or not
        all of them."""
        where = f" AND c.key IN ({filter_sql})" if filter_sql else ""
        return frozenset(key for key, in self.execute(
            "SELECT DISTINCT c.key FROM conversation c "
            "JOIN conversation_file t ON t.conversation_id = c.id "
            "JOIN file f ON f.id = t.file_id "
            "WHERE (f.at_end = 0 OR f.source_state = 'changed' "
            f"OR f.source_state = 'deleted' AND NOT {_COPY_SERVES}) "
            f"AND c.key IN (SELECT {self.names.key} "
            f"FROM {self.names.listed})"
            + where, tuple(filter_params)))

    # --- originals -----------------------------------------------------------

    def records(self, record_ids: Sequence[int], *, view: str | None = None,
                **options) -> dict[int, ParsedRecord | RecordGap]:
        """The parsed records of these ids. An id that is unknown, or outside
        the reader's account, is not in the answer. ``view`` replaces the view
        of the messages; ``options`` are those of `_fetch`: ``read``, and
        `fetch_records`'s ``partial`` and ``shape``."""
        self._outside_a_unit()
        return self._fetch((self._addresses(
            f"m.id IN ({','.join('?' * len(chunk))})", chunk, view)
            for chunk in _chunks(record_ids)), **options)

    def _outside_a_unit(self) -> None:
        if self._explicit:
            raise RuntimeError(
                "originals are not read while a store session is open")

    def _addresses(self, where: str, parameters: Sequence,
                   view: str | None = None
                   ) -> list[tuple[tuple, RecordAddress]]:
        """The visible rows that ``where`` selects, each with its address."""
        rows = self.execute(
            f"SELECT {_ROW_COLUMNS[self.provider]}, "
            "r.file_id, r.offset, r.length, r.digest "
            f"FROM {view or self.names.messages} m "
            "JOIN main.record r ON r.id = m.id "
            f"WHERE {where}", parameters).fetchall()
        sources = {number: source for number, source in _sources.known_sources(
            self, self.provider, {row[10] for row in rows}).values()}
        found = []
        for row in rows:
            source = sources[row[17]]
            context = () if self.provider == "claude" else (
                _sources.codex_context(source, row[16], *row[4:6], row[6:9]))
            found.append((row, RecordAddress(row[0], source, *row[18:],
                                             context)))
        return found

    def _fetch(self, found: Iterable[list[tuple[tuple, RecordAddress]]],
               read=None, **options) -> dict[int, Any]:
        """Read these addresses. A record whose original is away comes from
        where Codex put the rollout since, or from its copy, when there is
        one."""
        wanted = [pair for part in found for pair in part]
        self.end_unit()
        self._outside_a_unit()
        read = read or _sources.fetch_records
        options.update(kept_unit=self._kept_unit, deadline=self._deadline,
                       stop=self._cancelled)
        answer = read([address for _, address in wanted], **options)
        gaps = []
        for row, address in wanted:
            gap = answer.get(row[0])
            if gap is _sources.NOT_IN_TIME:
                # Nothing was tried, so nothing is known about the original.
                self._note_gap(row[16], gap)
            elif isinstance(gap, RecordGap):
                gaps.append((row, address))
        if not gaps:
            return answer
        self._still_indexed(gaps)
        lost = [pair for pair in gaps if answer[pair[0][0]].state != "changed"]
        for find in (self._elsewhere, self._copies_of):
            places = find([pair for pair in lost if isinstance(
                answer.get(pair[0][0]), RecordGap)])
            again = read(places, **options) if places else {}
            for address in places:
                if not isinstance(again.get(address.record_id), RecordGap):
                    # Not in the answer: `fetch_lines` was not asked for it.
                    answer.pop(address.record_id)
                    if address.record_id in again:
                        answer[address.record_id] = again[address.record_id]
        for row, _ in gaps:
            self._copied.setdefault(row[16], set()).add(row[17])
        for row, _ in gaps:
            gap = answer.get(row[0])
            if isinstance(gap, RecordGap):
                self._note_gap(row[16], gap)
                self._copied[row[16]].discard(row[17])
        return answer

    def _still_indexed(self, gaps: list[tuple[tuple, RecordAddress]]) -> None:
        """A gap can come from the index itself: its owner bound, read again
        or removed the record since the rows were read. Then everything is
        read again. Otherwise the owner is asked to look at a file of which the
        index does not know yet that it cannot be read."""
        changed = news = False
        with self.unit() as conn:
            for row, address in gaps:
                *now, state = conn.execute(
                    "SELECT r.digest, f.path, f.container_path, "
                    "f.source_state FROM record r "
                    "JOIN file f ON f.id = r.file_id WHERE r.id = ?",
                    (row[0],)).fetchone() or (None, None)
                news = news or state == "present"
                if tuple(now) != (
                        address.digest, address.source.path,
                        address.source.container_path):
                    changed = True
                    break
        if changed:
            raise TranscriptChanged("a record was replaced")
        if not news:
            return
        _cctally_core.notify_owner(self.store, _cctally_core.Readiness(
            self.store, True, None, frozenset({"transcript_unread"})))

    def _elsewhere(self, lost) -> list[RecordAddress]:
        """The same records in a rollout that was compressed or archived after
        it was indexed. Their digests say whether they are the same."""
        if self.provider != "codex" or not lost:
            return []
        paths = {address.source.path for _, address in lost
                 if not address.source.kept_source}
        try:
            now = {source.path: source for source in
                   _sources.adapter("codex").targets(paths)}
        except OSError:
            return []
        return [address._replace(source=dataclasses.replace(
                    address.source, container=source.container,
                    container_path=source.container_path,
                    location=source.location))
                for _, address in lost
                for source in (now.get(address.source.path),)
                if source is not None and not address.source.kept_source
                and source.place != address.source.place]

    def _copies_of(self, lost) -> list[RecordAddress]:
        """The archive's copies of these records."""
        wanted = {address.source.cursor.incarnation for _, address in lost
                  if not address.source.kept_source}
        if not wanted - {None}:
            return []
        import _lib_transcript_kept as kept
        try:
            with self._kept_unit() as conn:
                copies = {copy.source.incarnation: copy
                          for copy in kept.kept_sources(conn, self.provider)
                          if copy.source.origin == "archive"
                          and copy.source.incarnation in wanted}
        except SourceUnavailable:
            return []
        return [address._replace(source=dataclasses.replace(
                    address.source, container_path=None,
                    kept_source=copies[incarnation].source_id))
                for _, address in lost
                for incarnation in (address.source.cursor.incarnation,)
                if not address.source.kept_source and incarnation in copies]

    @contextlib.contextmanager
    def _kept_unit(self) -> Iterator[sqlite3.Connection]:
        """A short session of the kept store."""
        try:
            with self._access().QueryService.session(
                    "transcripts-kept", policy=self._policy) as session:
                yield session.conn
        except _cctally_core.StoreUnavailable as exc:
            raise SourceUnavailable(
                "unavailable", f"kept_store_{exc.reason}") from exc

    # --- one conversation ----------------------------------------------------

    def exists(self, session_id: str) -> bool:
        """Whether the list may show this conversation, or it has a message."""
        names = self.names
        return any(self.execute(
            f"SELECT 1 FROM {name} WHERE {names.key} = ? LIMIT 1",
            (session_id,)).fetchone() is not None
            for name in (names.messages, names.listed))

    def claude_rows(self, session_id: str) -> list[tuple] | None:
        """The 18 columns a canonical assembly runs over, in their order. None
        for an unknown conversation. A record without text now is left out;
        `source_state` counts it. While the owner has to read a file of the
        conversation again there are no rows at all."""
        found = self._records_of(session_id)
        if found is None:
            return None
        rows, parsed = found
        return [(self.anchor(row), *row[1:4],
                 one.row.text, one.message.blocks_json, *row[4:16])
                for row in rows
                for one in (parsed.get(row[0]),)
                if isinstance(one, ParsedRecord)]

    def claude_texts(self, session_id: str) -> list[tuple]:
        """``(uuid, kind, text, search_tool, search_thinking)`` of every
        readable message of a conversation, in its order."""
        rows, parsed = self._records_of(session_id) or ((), {})
        return [(row[1], row[3], one.row.text, one.row.search_tool,
                 one.row.search_thinking) for row in rows
                for one in (parsed.get(row[0]),)
                if isinstance(one, ParsedRecord)]

    def newest_first(self, session_id: str,
                     before: tuple[str, int] | None = None, size: int = 200
                     ) -> Iterator[list[tuple[tuple, ParsedRecord | RecordGap]]]:
        """The records of a conversation from the last one back, read in parts.
        A message that a resumed session wrote again appears once. ``before``
        is the time and the anchor of the last record that was dealt with."""
        found = self._rows_of(session_id) or []
        self._forget(session_id)
        if self._is_changed(session_id):
            self._note_gap(session_id, _READ_AGAIN)
            return
        found.reverse()
        start = 0
        if before is not None:
            stamp, anchor = before
            start = next((at + 1 for at, (row, _) in enumerate(found)
                          if self.anchor(row) == anchor), None)
            if start is None:
                start = sum((row[2] or "") > stamp for row, _ in found)
        seen = {row[1] for row, _ in found[:start]}
        for part in _chunks(found[start:], size):
            answer = self._fetch([part])
            shown = []
            for row, _ in part:
                one = answer.get(row[0])
                if one is None or row[1] in seen:
                    continue
                if isinstance(one, ParsedRecord):
                    seen.add(row[1])
                shown.append((row, one))
            yield shown

    @staticmethod
    def anchor(row: tuple) -> int:
        """`anchor_id` of a selected row."""
        return _store.anchor_id(row[10], row[18], row[20])

    def met(self, session_id: str) -> tuple:
        """What this reader met when it read the conversation: for a reader
        that gets the outcome without reading, by `take_over`."""
        return self._gaps.get(session_id), self._copied.get(session_id)

    def take_over(self, session_id: str, met: tuple) -> None:
        self._forget(session_id)
        gaps, copied = met
        if gaps:
            self._gaps[session_id] = collections.Counter(gaps)
        if copied:
            self._copied[session_id] = set(copied)

    def _forget(self, session_id: str) -> None:
        self._gaps.pop(session_id, None)
        self._copied.pop(session_id, None)

    def _note_gap(self, session_id: str, gap: RecordGap) -> None:
        self._gaps.setdefault(session_id, collections.Counter())[gap] += 1

    def _records_of(self, session_id: str):
        self._outside_a_unit()
        found = self._rows_of(session_id)
        if found is None:
            return None
        self._forget(session_id)
        rows = [row for row, _ in found]
        if self._is_changed(session_id):
            self._note_gap(session_id, _READ_AGAIN)
            return rows, {}
        parsed = self._fetch([found])
        return rows, {} if self._is_changed(session_id) else parsed

    def _is_changed(self, session_id: str) -> bool:
        """Whether a file of the conversation is not what was indexed. Until it
        was read again, nothing of the conversation is shown: a part of it
        would look like the whole."""
        gaps = self._gaps.get(session_id)
        if gaps is not None:
            return any(gap.state == "changed" for gap in gaps)
        if self._unit is None:      # It was read, without a gap.
            return False
        state = self.source_states([session_id]).get(session_id, PRESENT)
        return state.state == "changed"

    def _rows_of(self, session_id: str):
        found = self._addresses(f"m.{self.names.key} = ?", (session_id,))
        if not found and not self.exists(session_id):
            return None
        found.sort(key=_by_time)
        return found

    def lines(self, session_id: str, containing: Sequence[bytes],
              *, uuid: str | None = None) -> list[TranscriptLine] | None:
        """The original lines of a conversation that hold one of these byte
        strings, or the records of one uuid, in their order. `has_gaps` says
        whether one could not be read. None for an unknown conversation."""
        self._outside_a_unit()
        found = self._rows_of(session_id)
        if found is None:
            return None
        self._forget(session_id)
        if self._is_changed(session_id):
            self._note_gap(session_id, _READ_AGAIN)
            return []
        first: dict[str, int] = {}
        for row, _ in found:
            first.setdefault(row[1], row[0])
        if uuid is not None:
            found = [pair for pair in found if pair[0][1] == uuid]
        lines = self._fetch([found], _sources.fetch_lines,
                            containing=containing)
        return [TranscriptLine(row[3], row[2], first[row[1]] == row[0],
                               lines[row[0]]) for row, _ in found
                if isinstance(lines.get(row[0]), bytes)]

    def places(self, session_id: str) -> dict[str, StatKey | None]:
        """The stat of every original of a conversation, now. What was built
        from their records may be used while it does not change."""
        paths = [path for path, in self.execute(
            f"SELECT DISTINCT source_path FROM {self.names.messages} "
            f"WHERE {self.names.key} = ?", (session_id,))]
        places = sorted({source.place for _, source in _sources.known_sources(
            self, self.provider, paths).values() if not source.kept_source})
        return {place: _stat_of(place) for place in places}

    # --- one Codex conversation ----------------------------------------------

    def codex_indexed(self, conversation_key: str) -> CodexIndexed | None:
        """The messages of a conversation as the index knows them. None for an
        unknown conversation. The last answer is kept: every text that is read
        for a response belongs to these rows."""
        if self._indexed is not None and self._indexed[0] == conversation_key:
            return self._indexed[1]
        found = self.execute(
            "SELECT m.source_root_key, m.source_path, m.line_offset, "
            "m.timestamp_utc, m.turn_id, m.call_id, m.kind, m.event_type, "
            "m.record_family, m.model, m.content_digest, m.content_len, "
            "r.fold_facts, r.detail_len, m.id "
            "FROM codex_conversation_messages m "
            "JOIN main.record r ON r.id = m.id WHERE m.conversation_key = ?",
            (conversation_key,)).fetchall()
        indexed = None
        if found or self.exists(conversation_key):
            found.sort(key=lambda row: (row[3] is not None, row[3] or "",
                                        row[1], row[2]))
            indexed = CodexIndexed([], {}, {})
            for *row, facts, length, record_id in found:
                indexed.rows.append(_codex.CodexNormalizedRow(
                    conversation_key, *row[:10], "", *row[10:], facts, "", ""))
                indexed.detail_bytes[row[1], row[2]] = length or 0
                indexed.ids[row[1], row[2]] = record_id
        self._indexed = conversation_key, indexed
        return indexed

    def codex_content(self, conversation_key: str,
                      positions: Iterable[Position] | None = None,
                      shape: Callable[[ParsedRecord], Any] | None = None,
                      read=None) -> dict[Position, Any]:
        """The messages at these places, or all of them, from the originals,
        each as ``shape`` makes it. One without text now is not in the answer,
        and `has_gaps` says so. While the owner has to read a file of the
        conversation again the answer is empty. ``read`` is what reads them:
        `fetch_records` when nothing is said."""
        indexed = self.codex_indexed(conversation_key)
        if indexed is None or not indexed.rows:
            return {}
        if positions is None:
            self._forget(conversation_key)
        if self.source_states([conversation_key]).get(
                conversation_key, PRESENT).state == "changed":
            self._note_gap(conversation_key, _READ_AGAIN)
            return {}
        ids = {indexed.ids[place]: place for place in (
            indexed.ids if positions is None else positions)}
        options = {} if shape is None else {"shape": shape}
        answer = self.records(list(ids), read=read, **options)
        if self._is_changed(conversation_key):
            return {}
        return {ids[number]: one for number, one in answer.items()
                if not isinstance(one, RecordGap)}

    def codex_line(self, conversation_key: str,
                   position: Position) -> bytes | None:
        """The original line at a place, with its fields in their own order.
        None when it has no text now, as in `codex_content`."""
        return self.codex_content(conversation_key, [position],
                                  read=_sources.fetch_lines).get(position)

    def codex_rows(self, conversation_key: str,
                   positions: Iterable[Position] | None = None
                   ) -> list[_codex.CodexNormalizedRow] | None:
        """The messages with their text, in their order."""
        indexed = self.codex_indexed(conversation_key)
        if indexed is None:
            return None
        content = self.codex_content(conversation_key, positions,
                                     lambda parsed: parsed.message)
        return [content[place] for place in indexed.ids if place in content]

    def codex_turns(self, paths: Iterable[str]) -> dict[Position, str]:
        """The turn that each accounting record of these files belongs to. A
        narrowed reader leaves out a turn that another account began."""
        visible = "" if self.account is None else (
            "AND EXISTS (SELECT 1 FROM main.turn a "
            "JOIN codex_conversation_events e ON e.id = (SELECT id "
            "FROM main.record WHERE file_id = a.file_id "
            "AND offset = a.offset) WHERE a.file_id = t.file_id "
            "AND a.turn_no = t.turn_no AND a.fact = 'anchor') ")
        return {(path, offset): turn for path in dict.fromkeys(paths)
                for offset, turn in self.execute(
                    "SELECT t.offset, w.value FROM main.file f "
                    "JOIN main.turn t ON t.file_id = f.id "
                    "JOIN main.word w ON w.id = t.turn_no "
                    f"WHERE f.path = ? AND t.fact = 'accounting' {visible}",
                    (path,))}

    # --- states --------------------------------------------------------------

    def source_state(self, session_id: str) -> SourceState:
        """What can be said about a conversation's originals: from the index,
        and from what this reader met when it read them. A file that is away
        and was shown from its copy is as good as present."""
        copied = self._copied.get(session_id, ())
        state = _state_of([(state, reason, unread) for
                           number, state, reason, unread in self._files_of(
                               [session_id]).get(session_id, ())
                           if number not in copied])
        gaps = self._gaps.get(session_id)
        if not gaps:
            return state
        worst = min(gaps, key=_rank)
        if worst.state == "changed":
            return SourceState("changed", worst.reason, max(
                1, state.incomplete))
        shown = self.execute(
            f"SELECT COUNT(*) FROM {self.names.messages} "
            f"WHERE {self.names.key} = ?", (session_id,)).fetchone()[0]
        nothing_left = sum(gaps.values()) >= shown
        return SourceState(
            worst.state if nothing_left else state.state,
            worst.reason or state.reason, max(1, state.incomplete))

    def source_states(self, session_ids: Sequence[str]
                      ) -> dict[str, SourceState]:
        """`source_state` from the index alone, for a page of a list. A
        conversation whose originals are all there is not in the answer."""
        return {key: state for key, files in self._files_of(
                    session_ids).items()
                for state in (_state_of([one[1:] for one in files]),)
                if state != PRESENT}

    def _files_of(self, session_ids: Sequence[str]) -> dict[str, list[tuple]]:
        """``(file, state, reason, not read to its end)`` by conversation."""
        found: dict[str, list] = {}
        for chunk in _chunks(dict.fromkeys(session_ids)):
            for key, number, state, reason, unread, error in self.execute(
                    "SELECT c.key, f.id, f.source_state, f.state_reason, "
                    "f.at_end = 0, f.last_error FROM conversation c "
                    "JOIN conversation_file t ON t.conversation_id = c.id "
                    "JOIN file f ON f.id = t.file_id "
                    f"WHERE c.key IN ({','.join('?' * len(chunk))}) "
                    f"AND NOT (f.source_state = 'deleted' AND {_COPY_SERVES}) "
                    "AND NOT (f.source_state NOT IN ('present', 'changed') "
                    f"AND f.state_reason IS '{_store.ARCHIVED}')",
                    chunk):
                if state == "present" and error and error.startswith(_NOT_OPENED):
                    # It is there, and the last attempt could not open it. What
                    # was read of it before cannot be shown either.
                    state, reason = "unavailable", error[len(_NOT_OPENED):]
                found.setdefault(key, []).append(
                    (number, state, reason or (
                        "unreadable" if error else "unread" if unread
                        else None), unread))
        return found


def _rank(gap: RecordGap) -> int:
    return (_STATES.index(gap.state) if gap.state in _STATES
            else len(_STATES))


def _state_of(files: list[tuple]) -> SourceState:
    short = [one for one in files if one[0] != "present" or one[2]]
    if not short:
        return PRESENT
    worst = min(short, key=lambda one: (
        one[0] == "present", _STATES.index(one[0])
        if one[0] in _STATES else len(_STATES)))
    if worst[0] == "changed" or all(one[0] != "present" for one in files):
        return SourceState(worst[0], worst[1], len(short))
    return SourceState("present", worst[1], len(short))


def _stat_of(place: str) -> StatKey | None:
    try:
        return StatKey.of(os.lstat(place))
    except OSError:
        return None


def _by_time(pair: tuple[tuple, RecordAddress]) -> tuple:
    """Time, then place. No time comes first, as in SQL."""
    row = pair[0]
    return row[2] is not None, row[2] or "", row[10], row[18]


def _chunks(values: Iterable, size: int = 400) -> Iterator[list]:
    values = list(values)
    for at in range(0, len(values), size):
        yield values[at:at + size]


# --- one account --------------------------------------------------------------

#: The derived values of conversations that several accounts share, by what
#: they were derived from. A handful of conversations, asked for again by every
#: session of a narrowed request.
_shared: "collections.OrderedDict[tuple, tuple]" = collections.OrderedDict()
_SHARED_LIMIT = 2000
_shared_lock = threading.Lock()


#: The view with the thread facts that may be shown.
LAST_GOOD_THREADS = "codex_last_good_threads"


def install_codex_threads(conn: sqlite3.Connection) -> None:
    """Put the thread facts that may be shown in the place of the accounting's
    (#968): for a conversation whose files wait for a certificate the certified
    ones, or, until there are any, the ones it had when it began to wait."""
    import _cctally_cache

    names = [name.strip() for name in
             _cctally_cache._CODEX_THREAD_SNAPSHOT_COLUMNS.split(",")]
    listed = ", ".join(names)
    keys = {"first_seen_utc": "firstSeenUtc", "last_seen_utc": "lastSeenUtc"}
    # With the types of the accounting's columns: a condition on the view then
    # reaches the indexes of its parts.
    published = ", ".join(
        "c.key" if name == "conversation_key" else
        f"CAST(json_extract(c.published_thread, '$.{keys.get(name, name)}') "
        f"AS {'INTEGER' if name == 'context_window' else 'TEXT'})"
        for name in names)
    waits = ("EXISTS (SELECT 1 FROM cache_db.codex_barrier_population p "
             "WHERE p.conversation_key = {})")
    conn.execute(
        f"CREATE TEMP VIEW {LAST_GOOD_THREADS} AS "
        f"SELECT {listed} FROM cache_db.codex_conversation_threads t "
        f"WHERE NOT {waits.format('t.conversation_key')} "
        f"UNION ALL SELECT {published} FROM main.conversation c "
        "WHERE c.published_thread IS NOT NULL AND c.published_thread != 'null' "
        f"AND {waits.format('c.key')} "
        f"UNION ALL SELECT {listed} FROM cache_db.codex_barrier_entry_threads e "
        f"WHERE {waits.format('e.conversation_key')} "
        "AND NOT EXISTS (SELECT 1 FROM main.conversation c "
        "WHERE c.key = e.conversation_key AND c.published_thread IS NOT NULL)")
    conn.execute("CREATE TEMP VIEW codex_conversation_threads AS "
                 f"SELECT * FROM temp.{LAST_GOOD_THREADS}")


def scope_to_account(conn: sqlite3.Connection, provider: str,
                     account: str) -> None:
    """Narrow this connection to the records and costs of one account.

    A conversation is listed with what its records in this account give. A
    title is shown only when every message of its conversation is in the
    account, because a title line names nobody. Names of folders come from the
    messages alone: which account used a whole file is not known.
    """
    number = conn.execute("SELECT id FROM word WHERE value = ?",
                          (account,)).fetchone()
    number = number[0] if number else -1
    if account == UNATTRIBUTED:
        inside = f"(r.account_no IS NULL OR r.account_no = {number})"
        entries = "(account_key IS NULL OR account_key = '" + UNATTRIBUTED + "')"
    else:
        inside = f"r.account_no = {number}"
        entries = ("account_key = (SELECT account_key FROM "
                   "temp._conversation_account_scope)")
    conn.execute("CREATE TEMP TABLE _conversation_account_scope "
                 "(account_key TEXT NOT NULL PRIMARY KEY)")
    conn.execute("INSERT INTO _conversation_account_scope VALUES (?)",
                 (account,))
    (_scope_claude if provider == "claude" else _scope_codex)(
        conn, account, inside, entries)


def _scope_claude(conn, account: str, inside: str, entries: str) -> None:
    for name in ("conversation_messages", "conversation_file_touches"):
        conn.execute(_store.temp_view_sql("claude", name, inside))
    conn.execute("CREATE TEMP VIEW session_entries AS SELECT * FROM "
                 f"cache_db.session_entries WHERE {entries}")
    conn.execute("CREATE TEMP VIEW session_files AS SELECT * FROM "
                 "cache_db.session_files WHERE 0")
    conn.execute("CREATE TEMP TABLE conversation_sessions AS "
                 "SELECT * FROM main.conversation_sessions WHERE 0")
    conn.execute("CREATE TEMP TABLE _conversation_scope_titles "
                 "(session_id TEXT NOT NULL PRIMARY KEY)")
    conn.execute(
        "CREATE TEMP VIEW conversation_ai_titles AS "
        "SELECT t.rowid AS rowid, t.* FROM main.conversation_ai_titles t "
        "WHERE t.session_id IN (SELECT session_id FROM "
        "temp._conversation_scope_titles) AND EXISTS ("
        "SELECT 1 FROM conversation c JOIN record r ON r.conversation_id = "
        "c.id WHERE c.key = t.session_id AND r.file_id = t.file_id "
        "AND r.kind_no IS NOT NULL)")
    titled = _list_in_scope(conn, "claude", account, inside)
    conn.executemany("INSERT INTO _conversation_scope_titles VALUES (?)",
                     [(key,) for key in titled])


def _scope_codex(conn, account: str, inside: str, entries: str) -> None:
    """The thread facts and the folders of the roots are left out: which
    account they come from is not known. The project of a conversation is its
    only fact that is shown to every account in it (#497)."""
    for name in ("codex_conversation_messages", "codex_conversation_events",
                 "codex_conversation_file_touches"):
        conn.execute(_store.temp_view_sql("codex", name, inside))
    conn.execute("CREATE TEMP VIEW codex_session_entries AS SELECT * FROM "
                 f"cache_db.codex_session_entries WHERE {entries}")
    conn.execute("DROP VIEW temp.codex_conversation_threads")
    for name in ("codex_conversation_threads", "codex_source_roots"):
        conn.execute(f"CREATE TEMP VIEW {name} AS SELECT * FROM "
                     f"cache_db.{name} WHERE 0")
    conn.execute("CREATE TEMP TABLE codex_conversation_rollups AS "
                 "SELECT * FROM main.codex_conversation_rollups WHERE 0")
    _list_in_scope(conn, "codex", account, inside)
    conn.execute("CREATE INDEX temp._conversation_scope_key "
                 "ON codex_conversation_rollups (conversation_key)")
    conn.execute("UPDATE temp.codex_conversation_rollups "
                 "SET parent_thread_id = NULL, render_revision = 0")


def _list_in_scope(conn, provider: str, account: str, inside: str
                   ) -> list[str]:
    """Fill the TEMP list, in the order of its keys. Returns the conversations
    that are wholly in the account."""
    listed = _NAMES[provider].listed
    names = [row[1] for row in conn.execute(
        f"PRAGMA temp.table_info({listed})")]
    rows, whole = _rows_in_scope(conn, provider, account, inside, names)
    conn.executemany(f"INSERT INTO temp.{listed} VALUES "
                     f"({','.join('?' * len(names))})",
                     sorted(rows, key=lambda row: row[0]))
    return whole


def _rows_in_scope(conn, provider: str, account: str, inside: str,
                   names: list[str]):
    """The list's rows in this account, and the conversations that are wholly
    in it."""
    listed = ", ".join(f"v.{name}" for name in names)
    rows = conn.execute(
        f"SELECT {listed} FROM main.{_NAMES[provider].listed} v "
        f"JOIN main.conversation c ON c.key = v.{_NAMES[provider].key} "
        "WHERE c.account_key = ? AND c.derive_pending = 0",
        (account,)).fetchall()
    titled = [row[0] for row in rows]
    rest = conn.execute(
        "SELECT id, key, render_revision FROM main.conversation "
        "WHERE hidden = 0 AND (account_key IS NULL OR derive_pending = 1) "
        f"AND NOT {_store.AWAITS_CERTIFICATE.format('')}"
        ).fetchall()
    if rest:
        derive = (_derive_claude_in_scope if provider == "claude"
                  else _derive_codex_in_scope)
        import _lib_pricing
        file = conn.execute(
            "SELECT file FROM pragma_database_list WHERE name = 'main'"
            ).fetchone()[0]
        costs = conn.execute(
            "SELECT value FROM cache_db.cache_meta "
            "WHERE key = 'session_entries_mutation_seq'").fetchone()
        base = (file, _store.get_meta(conn, "created_at_utc"), account, costs,
                id(_lib_pricing.current_pricing_snapshot()))
        for number, key, revision in rest:
            # The last record: a conversation that waits has its old revision.
            last = conn.execute(
                "SELECT COUNT(*), MAX(id) FROM main.record "
                "WHERE conversation_id = ?", (number,)).fetchone()
            row, whole = _remembered((*base, key, revision, *last),
                                     lambda: derive(
                                         conn, number, key, inside, names))
            if row is not None:
                rows.append(row)
                if whole:
                    titled.append(key)
    return rows, titled


def _remembered(key: tuple, derive) -> tuple:
    with _shared_lock:
        if key in _shared:
            _shared.move_to_end(key)
            return _shared[key]
    value = derive()
    with _shared_lock:
        _shared[key] = value
        while len(_shared) > _SHARED_LIMIT:
            _shared.popitem(last=False)
    return value


def _derive_codex_in_scope(conn, number: int, key: str, inside: str,
                           names: list[str]) -> tuple[tuple | None, bool]:
    import _cctally_transcript_index as index

    rows, _ = index.codex_rows(conn, number,
                               f"r.conversation_id = ? AND {inside}")
    if not rows:
        return None, False
    project = conn.execute(
        "SELECT project_key, project_label FROM main.conversation "
        "WHERE id = ?", (number,)).fetchone()
    values = {"conversation_key": key,
              "source_root_key": rows[0].source_root_key,
              "project_key": project[0], "project_label": project[1],
              **index.codex_values(rows)}
    return tuple(values.get(name) for name in names), False


def _derive_claude_in_scope(conn, number: int, key: str, inside: str,
                            names: list[str]) -> tuple[tuple | None, bool]:
    import _cctally_transcript_index as index

    inside_rows = index.claude_rows(
        conn, number, f"r.conversation_id = ? AND {inside}")
    if not inside_rows:
        return None, False
    derived = index.claude_values(inside_rows, conn)
    values = {"session_id": key, "render_revision": 0,
              **derived.columns, "msg_count": len(inside_rows)}
    values["input_fingerprint"] = json.dumps(
        [max(row.record_id for row in inside_rows), derived.entries,
         derived.sequence, values["cost_usd"]])
    everything = conn.execute(
        "SELECT COUNT(*) FROM main.record r JOIN main.file f "
        "ON f.id = r.file_id WHERE r.conversation_id = ? "
        "AND f.unindexed = 0", (number,)).fetchone()[0]
    return (tuple(values.get(name) for name in names),
            everything == len(inside_rows))
