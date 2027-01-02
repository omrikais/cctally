"""Where transcripts come from: one adapter per provider.

An adapter finds sources, reads their records, parses them and says whether a
missing source is gone. Nothing outside this module interprets an address, a
cursor, a proof or a resume text: for JSONL they are byte offsets, for another
provider they may be something else.

Reading is safe because of the digest. Every record's SHA-256 is taken when it
is indexed, and `fetch_records` returns a record only when its bytes still have
it. The checks around that keep the read inside what discovery admitted: the
recorded place must have no link in it, and only a regular file is opened.

No text is stored in the index, so everything a later derivation needs from the
text is taken here, when a record is parsed:

* Claude, ``fold_facts``: "c" for a compaction summary, "p" for an assistant
  fragment with prose, "u" for a turn that a person wrote, "h" for a prompt of
  the main session, followed by a tab and the title it offers when it offers
  one.
* Codex, ``fold_facts``: JSON in the shape of the row's detail, reduced to what
  the folds and the title read, plus "t" (the title a prompt offers), "blank"
  (a prompt of white space), "marks" (what a reasoning repeats, as hashes) and
  "session" (the shell session it names).
* Codex, `TurnFact`: turn changes, starts and ends, context windows and
  accounted records, by offset.
"""
from __future__ import annotations

import collections
import contextlib
import dataclasses
import errno
import hashlib
import io
import json
import os
import stat as stat_module
import sys
import threading
import time
from pathlib import Path
from typing import (Any, Callable, ContextManager, Iterable, NamedTuple,
                    Protocol, Sequence)

import _lib_codex_conversation as _codex
import _lib_codex_rollout_container as _rc
import _lib_conversation as _claude
import _lib_jsonl
import _lib_source_predicate as _predicate
from _lib_transcript_store import FileCursor, RecordRow

#: What one process keeps of parsed records.
MEMO_LIMIT_BYTES = 64 * 1024 * 1024
#: Two absences this far apart confirm a deletion.
CONFIRM_AFTER_SECONDS = 24 * 3600

#: The container of a copy of rows that an old store held, where a copy of
#: original lines says "kept".
OLD_ROWS = "old_rows"
#: The reason of a kept copy whose bytes are not the ones that were kept.
COPY_DAMAGED = "copy_damaged"

_PROOF_EDGE = 4096
_MISSING = (errno.ENOENT, errno.ENOTDIR)

KeptUnit = Callable[[], ContextManager[Any]]


# --- what the adapters exchange ----------------------------------------------

class StatKey(NamedTuple):
    device: int
    inode: int
    size: int
    mtime_ns: int
    ctime_ns: int

    @classmethod
    def of(cls, st: os.stat_result) -> "StatKey":
        return cls(st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns,
                   st.st_ctime_ns)


@dataclasses.dataclass(frozen=True)
class SourceRef:
    """One source. ``path`` is its lasting name; ``container_path`` is where
    the bytes lie, without any link, when that is another place."""
    provider: str
    path: str
    source_root_key: str | None = None
    container: str = "plain"
    container_path: str | None = None
    location: str = "dated"
    kept_source: int = 0
    signature: StatKey | None = None
    #: Codex: the canonical dated path, the key of the account ranges.
    identity_path: str | None = None
    #: Codex: the home that owns it, for its login.
    home: str | None = None
    #: What the index knows about it, when it was made from a ``file`` row.
    cursor: FileCursor | None = None

    @property
    def place(self) -> str:
        return self.container_path or self.path


@dataclasses.dataclass(frozen=True)
class Discovery:
    sources: list[SourceRef]
    complete: bool
    #: Why the search was not complete.
    reason: str | None = None

    def by_path(self) -> dict[str, SourceRef]:
        return {source.path: source for source in self.sources}


@dataclasses.dataclass(frozen=True)
class BatchLimits:
    """A batch ends at the first of these. A larger record is a batch alone."""
    text_bytes: int = 32 * 1024 * 1024
    input_bytes: int = 128 * 1024 * 1024
    seconds: float = 2.0
    records: int | None = None


class SourceRecord(NamedTuple):
    offset: int
    length: int
    digest: bytes
    data: bytes
    end: int


@dataclasses.dataclass(frozen=True)
class SourceBatch:
    """Records in order, and the cursor behind them.

    ``restarted``: the source is not the one the given cursor describes, so the
    records begin at its start and belong to a new incarnation.
    """
    records: list[SourceRecord]
    cursor: FileCursor
    end_reached: bool
    restarted: bool = False


class TurnFact(NamedTuple):
    offset: int
    fact: str
    turn_id: str | None = None
    number: int | None = None
    value: str | None = None


@dataclasses.dataclass(frozen=True)
class ParsedRecord:
    """One record. ``row`` is its index row, without the account; a line that
    only sets a title has none. ``message`` and ``event`` are what today's
    parsers make of it."""
    offset: int
    length: int
    digest: bytes
    row: RecordRow | None = None
    message: Any = None
    event: Any = None
    title: _claude.AiTitleRow | None = None
    turn_facts: tuple[TurnFact, ...] = ()
    thread: _lib_jsonl.CodexThreadMetadata | None = None
    identity: "RecordIdentity | None" = None


class RecordGap(NamedTuple):
    """A record without text now. ``state`` is one of the presence states."""
    state: str
    reason: str


#: The gap of a record that a read did not reach in its time.
NOT_IN_TIME = RecordGap("unavailable", "deadline")


class RecordAddress(NamedTuple):
    """One indexed record: its id, its source, its place there and its digest.
    ``context`` is what its parser needs from the records before it."""
    record_id: int
    source: SourceRef
    offset: int
    length: int
    digest: bytes
    context: tuple = ()


class SourceUnavailable(Exception):
    """A source cannot be read now. ``state`` is one of the presence states."""

    def __init__(self, state: str, reason: str):
        super().__init__(f"{state}: {reason}")
        self.state = state
        self.reason = reason


class SourceDeadline(TimeoutError):
    """A request ran out of time for its source reads."""


# --- identity ----------------------------------------------------------------

RecordIdentity = tuple


class OccurrenceCounter:
    """Numbers equal records in the order they were written.

    What it carries over a restart stays small: the counts at the newest
    timestamp, and the counts of what was seen more than once. A writer stamps
    a record when it writes it, so equal records are neighbours.
    """

    def __init__(self, state: Sequence | None = None):
        newest, counts = state or (None, ())
        self._newest: str | None = newest
        self._counts: dict[tuple, int] = {
            tuple(key): count for key, count in counts}

    def number(self, key: tuple, timestamp: str | None) -> int:
        count = self._counts.get(key, 0)
        self._counts[key] = count + 1
        if timestamp is not None and (
                self._newest is None or timestamp > self._newest):
            self._newest = timestamp
        return count

    def dump(self) -> list:
        # The timestamp is the second part of every key that `record_identity`
        # makes.
        return [self._newest, [
            [list(key), count] for key, count in self._counts.items()
            if count > 1 or key[1] is None or key[1] == self._newest]]


def rollout_identity(path: str) -> str:
    """The one name of a rollout in all its containers and places."""
    return str(_rc.logical_path(os.path.basename(path))).removesuffix(".jsonl")


def record_identity(provider: str, *, seen: OccurrenceCounter,
                    conversation_key: str | None = None,
                    uuid: str | None = None,
                    source_root_key: str | None = None,
                    path: str = "", timestamp_utc: str | None = None,
                    record_type: str | None = None,
                    event_type: str | None = None,
                    call_id: str | None = None) -> RecordIdentity:
    """The stable key of a record, from columns that the old store has too.

    Codex records have no id of their own, so equal ones are numbered in order;
    the caller passes the records of a rollout in the order of their offsets.
    """
    if provider == "claude":
        return ("claude", conversation_key, uuid)
    key = (rollout_identity(path), timestamp_utc, record_type, event_type,
           call_id)
    return ("codex", source_root_key, *key, seen.number(key, timestamp_utc))


# --- volumes -----------------------------------------------------------------

def volume_identity(folder: str) -> str | None:
    """A lasting name of the volume that holds a folder, None when unknown.

    A device number is given at mount time and used again, so it is none.
    """
    if sys.platform == "darwin":
        import _cctally_journal
        return _cctally_journal._quota_volume_of(folder)
    try:
        device = os.stat(folder).st_dev
        base = "/dev/disk/by-uuid"
        for name in os.listdir(base) if os.path.isdir(base) else ():
            try:
                if os.stat(os.path.join(base, name)).st_rdev == device:
                    return f"uuid:{name.lower()}"
            except OSError:
                continue
        number = os.statvfs(folder).f_fsid
    except OSError:
        return None
    return f"fsid:{number:x}" if number else None


class _Volumes:
    """`volume_identity`, asked once per device for one pass."""

    def __init__(self, identify: Callable[[str], str | None]):
        self._identify = identify
        self._known: dict[int, str | None] = {}

    def of(self, folder: str, device: int) -> str | None:
        if device not in self._known:
            self._known[device] = self._identify(folder)
        return self._known[device]


# --- reading one source ------------------------------------------------------

@dataclasses.dataclass
class _Proof:
    """Shows that a file still begins with what was read of it.

    ``chain`` covers every line, so it needs the whole prefix. The hashes of
    the first and the last bytes are enough where the file only grew.
    """
    chain: bytes = bytes(32)
    head_length: int = 0
    head: bytes = bytes(32)
    tail_length: int = 0
    tail: bytes = bytes(32)

    def dump(self) -> bytes:
        return b"".join((self.chain, self.head_length.to_bytes(4, "big"),
                         self.head, self.tail_length.to_bytes(4, "big"),
                         self.tail))

    @classmethod
    def load(cls, data: bytes | None) -> "_Proof | None":
        if data is None or len(data) != 104:
            return None
        return cls(data[:32], int.from_bytes(data[32:36], "big"), data[36:68],
                   int.from_bytes(data[68:72], "big"), data[72:])


def _chained(chain: bytes, digest: bytes, line_length: int) -> bytes:
    return hashlib.sha256(
        chain + digest + line_length.to_bytes(8, "big")).digest()


def _check_place(place: str) -> None:
    """Refuse a recorded place that a link leads elsewhere today."""
    if os.path.realpath(place) != place:
        raise SourceUnavailable("changed", "link_changed")


def _os_reason(exc: OSError) -> tuple[str, str]:
    if exc.errno in _MISSING:
        return "missing_pending", "missing"
    if exc.errno == errno.ELOOP:
        return "changed", "link_changed"
    if exc.errno in (errno.EACCES, errno.EPERM):
        return "unavailable", "permission"
    return "unavailable", "read_error"


class _Stream:
    """An open source that speaks decoded offsets."""

    def __init__(self, source: SourceRef,
                 should_stop: Callable[[], bool] | None = None):
        place = source.place
        self.zstd = source.container == _rc.ZSTD
        self._place = place
        try:
            _check_place(place)
            if self.zstd:
                st = os.lstat(place)
                if not stat_module.S_ISREG(st.st_mode):
                    raise SourceUnavailable("changed", "not_a_regular_file")
                self.stat = st
                self._file = _rc.open_decoded(_rc.SelectedContainer(
                    Path(source.path), _rc.ZSTD, Path(place),
                    _rc.fingerprint_of(place, _rc.ZSTD)),
                    should_stop=should_stop)
                self.bound = None
            else:
                number = os.open(place, os.O_RDONLY | os.O_NOFOLLOW
                                 | os.O_NONBLOCK | os.O_CLOEXEC)
                self._file = io.BufferedReader(
                    io.FileIO(number, "rb"), 1024 * 1024)
                self.stat = os.fstat(number)
                if not stat_module.S_ISREG(self.stat.st_mode):
                    self._file.close()
                    raise SourceUnavailable("changed", "not_a_regular_file")
                # An append during the read belongs to the next one.
                self.bound = self.stat.st_size
        except _rc.ContainerError as exc:
            raise SourceUnavailable("unavailable", exc.category) from exc
        except OSError as exc:
            raise SourceUnavailable(*_os_reason(exc)) from exc

    def read(self, offset: int, length: int) -> bytes:
        try:
            if self._file.tell() != offset:
                self._file.seek(offset)
            parts = []
            while length > 0:
                part = self._file.read(length)
                if not part:
                    break
                parts.append(part)
                length -= len(part)
            return b"".join(parts)
        except _rc.ContainerError as exc:
            raise SourceUnavailable("unavailable", exc.category) from exc
        except OSError as exc:
            raise SourceUnavailable(*_os_reason(exc)) from exc

    def line(self, offset: int) -> bytes | None:
        """The complete line at an offset, None when there is none yet."""
        try:
            if self._file.tell() != offset:
                self._file.seek(offset)
            line = self._file.readline()
        except _rc.ContainerError as exc:
            raise SourceUnavailable("unavailable", exc.category) from exc
        except OSError as exc:
            raise SourceUnavailable(*_os_reason(exc)) from exc
        if not line.endswith(b"\n") or (
                self.bound is not None and offset + len(line) > self.bound):
            return None
        return line

    def still_same(self) -> StatKey:
        """The file's stat now. Raises when it is another file, or was cut or
        rewritten during the read."""
        try:
            now = os.lstat(self._place)
        except OSError as exc:
            raise SourceUnavailable(*_os_reason(exc)) from exc
        before = self.stat
        if ((now.st_dev, now.st_ino) != (before.st_dev, before.st_ino)
                or now.st_size < before.st_size
                or (now.st_size == before.st_size
                    and now.st_mtime_ns != before.st_mtime_ns)
                or (self.zstd and now.st_size != before.st_size)):
            raise SourceUnavailable("changed", "changed_while_reading")
        return StatKey.of(now)

    def close(self) -> None:
        self._file.close()


#: The files that `check_readable` read to their end, each with what it was.
_READ_THROUGH: dict[str, StatKey] = {}


def check_readable(source: SourceRef) -> None:
    """Read a source to its end, once for each state of its file. Raises
    `SourceUnavailable` when this machine cannot."""
    with contextlib.closing(_Stream(source)) as stream:
        found = StatKey.of(stream.stat)
        if _READ_THROUGH.get(source.place) == found:
            return
        offset = 0
        while part := stream.read(offset, _rc.DECODE_CHUNK):
            offset += len(part)
        _READ_THROUGH[source.place] = found


def _proven_tail(stream: _Stream, cursor: FileCursor, *,
                 full: bool) -> bytes | None:
    """The last bytes that the cursor has read, when the source still begins
    with everything it has read; else None."""
    committed = cursor.committed_offset
    if stream.bound is not None and stream.bound < committed:
        return None
    if cursor.prefix_proof is not None and len(cursor.prefix_proof) == 32:
        # An old store hashed the bytes it had read, and nothing else.
        found = _prefix_hash(stream, committed)
        return found[1] if found and found[0] == cursor.prefix_proof else None
    proof = _Proof.load(cursor.prefix_proof)
    if proof is None:
        return None
    if not full:
        head = stream.read(0, proof.head_length)
        tail = stream.read(committed - proof.tail_length, proof.tail_length)
        same = (hashlib.sha256(head).digest() == proof.head
                and hashlib.sha256(tail).digest() == proof.tail)
        return tail if same else None
    chain, at, tail = bytes(32), 0, b""
    while at < committed:
        line = stream.line(at)
        if line is None:
            return None
        chain = _chained(chain, _digest(line), len(line))
        tail = (tail + line)[-_PROOF_EDGE:]
        at += len(line)
    return tail if at == committed and chain == proof.chain else None


def _prefix_hash(stream: _Stream, length: int) -> tuple[bytes, bytes] | None:
    """The hash of the first bytes and the last of them; None when the source
    has fewer."""
    digest, at, tail = hashlib.sha256(), 0, b""
    while at < length:
        part = stream.read(at, min(4 * 1024 * 1024, length - at))
        if not part:
            return None
        digest.update(part)
        tail = (tail + part)[-_PROOF_EDGE:]
        at += len(part)
    return digest.digest(), tail


def begins_with(source: SourceRef, length: int, prefix_hash: bytes) -> bool:
    """Whether the first bytes of a source have this hash."""
    stream = _Stream(source)
    try:
        found = _prefix_hash(stream, length)
        return found is not None and found[0] == prefix_hash
    finally:
        stream.close()


def _digest(line: bytes) -> bytes:
    return hashlib.sha256(_claude.strip_record_terminator(line)).digest()


@dataclasses.dataclass
class _Reading:
    """A source between two `read_records` calls of one pass. Keeping it open
    means one decoder per compressed file, not one per batch."""
    source: SourceRef
    stream: Any
    position: int
    incarnation: str
    proof: _Proof
    tail: bytes


class _JsonlAdapter:
    """What both JSONL providers share."""
    provider: str

    def __init__(self, *, kept_unit: KeptUnit | None = None,
                 volumes: Callable[[str], str | None] = volume_identity):
        self._kept_unit = kept_unit
        self._identify_volume = volumes
        self._volumes = _Volumes(volumes)
        self._reading: _Reading | None = None
        #: The answers of `_moved`, by the path that is missing. A caller that
        #: holds a lock others wait for sets ``reads_no_file``.
        self.moves: dict[str, tuple] = {}
        self.reads_no_file = False

    def close(self) -> None:
        if self._reading is not None:
            self._reading.stream.close()
            self._reading = None

    def read_records(self, source: SourceRef, cursor: FileCursor | None,
                     limits: BatchLimits) -> SourceBatch:
        """The next records behind the cursor. Raises `SourceUnavailable`."""
        if source.kept_source:
            return self._read_kept(source, cursor, limits)
        try:
            restarted = self._continue(source, cursor)
            return self._read(limits, restarted)
        except SourceUnavailable:
            self.close()
            raise

    def recognize(self, source: SourceRef,
                  cursors: Iterable[FileCursor]) -> str | None:
        """The incarnation of the first cursor whose records the source still
        begins with: a new index reads a known file from its start."""
        cursors = list(cursors)
        if not cursors:
            return None
        stream = _Stream(source)
        try:
            return next((cursor.incarnation for cursor in cursors
                         if self._known_tail(stream, source, cursor)
                         is not None), None)
        finally:
            stream.close()

    def _continue(self, source: SourceRef, cursor: FileCursor | None) -> bool:
        reading = self._reading
        if (reading is not None and cursor is not None
                and reading.source.path == source.path
                and reading.source.place == source.place
                and reading.incarnation == cursor.incarnation
                and reading.position == cursor.committed_offset):
            return False
        self.close()
        stream = _Stream(source)
        self._reading = _Reading(source, stream, 0,
                                 _claude.new_source_incarnation_id(),
                                 _Proof(), b"")
        if cursor is None or cursor.incarnation is None:
            return False
        tail = self._known_tail(stream, source, cursor)
        if tail is None:
            return True
        self._reading.position = cursor.committed_offset
        self._reading.incarnation = cursor.incarnation
        self._reading.proof = _Proof.load(cursor.prefix_proof) or _Proof()
        self._reading.tail = tail
        return False

    @staticmethod
    def _known_tail(stream: _Stream, source: SourceRef,
                    cursor: FileCursor) -> bytes | None:
        if cursor.committed_offset == 0:
            return b""
        now = StatKey.of(stream.stat)
        known = (cursor.inode, cursor.size_bytes, cursor.mtime_ns,
                 cursor.ctime_ns)
        same_place = (cursor.container == source.container
                      and cursor.inode == now.inode
                      and cursor.source_state != "changed")
        grew = (same_place and not stream.zstd
                and now.size > (cursor.size_bytes or 0))
        untouched = same_place and known == now[1:]
        return _proven_tail(stream, cursor, full=not (grew or untouched))

    def _read(self, limits: BatchLimits, restarted: bool) -> SourceBatch:
        reading = self._reading
        stream, proof = reading.stream, reading.proof
        records: list[SourceRecord] = []
        at = reading.position
        chain, taken = proof.chain, 0
        head = (stream.read(0, proof.head_length)
                if proof.head_length < _PROOF_EDGE and at else b"")
        tail = reading.tail
        end_reached = False
        while True:
            line = stream.line(at)
            if line is None:
                end_reached = True
                break
            taken += len(line)
            digest = _digest(line)
            data = _claude.strip_record_terminator(line)
            if data.strip():
                records.append(SourceRecord(at, len(data), digest, data,
                                            at + len(line)))
            chain = _chained(chain, digest, len(line))
            if len(head) < _PROOF_EDGE and proof.head_length < _PROOF_EDGE:
                head += line[:_PROOF_EDGE - len(head)]
            tail = (tail + line)[-_PROOF_EDGE:]
            at += len(line)
            if (taken >= limits.input_bytes
                    or len(records) == limits.records):
                break
        if proof.head_length < _PROOF_EDGE:
            head_length, head_hash = len(head), hashlib.sha256(head).digest()
        else:
            head_length, head_hash = proof.head_length, proof.head
        stream.still_same()
        reading.position, reading.tail = at, tail
        reading.proof = _Proof(chain, head_length, head_hash, len(tail),
                               hashlib.sha256(tail).digest())
        source, key = reading.source, StatKey.of(stream.stat)
        return SourceBatch(records, FileCursor(
            source.path, source_root_key=source.source_root_key,
            container=source.container, container_path=source.container_path,
            device=key.device, inode=key.inode,
            volume_uuid=self._volumes.of(
                os.path.dirname(source.place), key.device),
            size_bytes=key.size, mtime_ns=key.mtime_ns, ctime_ns=key.ctime_ns,
            incarnation=reading.incarnation, committed_offset=at,
            prefix_proof=reading.proof.dump(), at_end=int(end_reached)),
            end_reached, restarted)

    def _read_kept(self, source, cursor, limits) -> SourceBatch:
        """The records of a kept copy, which never changes: it only gets more
        records, or loses all of them."""
        import _lib_transcript_kept as kept

        if self._kept_unit is None:
            raise SourceUnavailable("unavailable", "kept_store_not_given")
        start = cursor.committed_offset if cursor is not None else 0
        with self._kept_unit() as conn:
            copy = next((copy for copy in kept.kept_sources(conn, self.provider)
                         if copy.source_id == source.kept_source), None)
            if copy is None:
                raise SourceUnavailable("missing_pending", "copy_missing")
            old = source.container == OLD_ROWS
            records, taken, more = [], 0, False
            try:
                for record in kept.read_copy(conn, source.kept_source,
                                             start=start):
                    if (taken >= limits.input_bytes
                            or len(records) == limits.records):
                        more = True
                        break
                    taken += len(record.data)
                    records.append(SourceRecord(
                        record.offset, len(record.data),
                        hashlib.sha256(record.data).digest(), record.data,
                        # An old row is longer or shorter than its line was.
                        record.offset + (1 if old else len(record.data) + 1)))
            except kept.KeptCopyError as exc:
                raise SourceUnavailable("unavailable",
                                        COPY_DAMAGED) from exc
        return SourceBatch(records, FileCursor(
            source.path, source_root_key=source.source_root_key,
            kept_source=source.kept_source, container=source.container,
            size_bytes=copy.records, incarnation=copy.source.incarnation,
            committed_offset=records[-1].end if records else start,
            at_end=int(not more)), not more)

    # -- finding -------------------------------------------------------------

    def _place(self, path: str, folders: dict[str, str], *,
               is_link: bool) -> str | None:
        """Where a path leads, None when it leads to itself. One look per
        folder; a file of an ordinary listing is no link."""
        folder, name = os.path.split(path)
        if folder not in folders:
            folders[folder] = os.path.realpath(folder)
        real = (os.path.realpath(path) if is_link
                else os.path.join(folders[folder], name))
        return None if real == path else real

    # -- presence ------------------------------------------------------------

    def probe(self, source: SourceRef, last: "Observation | None", *,
              now: float, discovery: Discovery | None = None) -> "Presence":
        return _probe(self, source, last, now=now, discovery=discovery)


# --- Claude ------------------------------------------------------------------

@dataclasses.dataclass
class ParseState:
    """What the parser of one source remembers between two batches.

    ``late_turn``: the batch just parsed gave the records before it, from this
    offset, their turn.
    """
    seen: OccurrenceCounter = dataclasses.field(
        default_factory=OccurrenceCounter)
    lines_seen: int = 0
    lines_malformed: int = 0
    late_turn: tuple[int, str] | None = None
    codex: "_CodexState | None" = None
    #: The records are `OLD_ROWS`.
    old_rows: bool = False

    def dump(self) -> str | None:
        if self.codex is None:
            return None
        return json.dumps({"seen": self.seen.dump(), **self.codex.dump()},
                          separators=(",", ":"))


class ClaudeAdapter(_JsonlAdapter):
    provider = "claude"

    def roots(self) -> list[str]:
        import _cctally_cache
        return [str(folder / "projects")
                for folder in _cctally_cache._get_claude_data_dirs()]

    def discover(self, roots: Sequence[str] | None = None) -> Discovery:
        found, reasons = [], []
        if roots is None:
            # A named folder that is away hides its files. The default folders
            # often do not exist.
            named = os.environ.get("CLAUDE_CONFIG_DIR", "").split(",")
            if any(name.strip() and not os.path.isdir(
                    os.path.join(name.strip(), "projects")) for name in named):
                reasons.append("root_missing")
        for root in self.roots() if roots is None else roots:
            if not os.path.isdir(root):
                reasons.append("root_missing")
                continue
            report = _predicate.WalkReport()
            spec = _predicate.RootSpec(
                "claude", _predicate.ROLE_CLAUDE_PROJECTS, root)
            paths = sorted(_predicate.iter_sources(
                spec, report, include_aliases=True))
            if report.unreadable:
                reasons.append("folder_unreadable")
            folders: dict[str, str] = {}
            for path in paths:
                source = self._source(path, root, folders,
                                      is_link=path in report.aliases)
                if source is not None:
                    found.append(source)
        return Discovery(found, not reasons, reasons[0] if reasons else None)

    def targets(self, paths: Iterable[str]) -> list[SourceRef]:
        """Named files, with the rules of `discover`."""
        found: dict[str, SourceRef] = {}
        roots = self.roots()
        for path in sorted(set(paths)):
            root = next((root for root in roots
                         if path.startswith(root + os.sep)), None)
            if root is None or not _predicate.source_qualifies(
                    _predicate.RootSpec(
                        "claude", _predicate.ROLE_CLAUDE_PROJECTS, root), path):
                continue
            source = self._source(path, root, {},
                                  is_link=os.path.islink(path))
            if source is not None:
                found[path] = source
        return list(found.values())

    def _source(self, path, root, folders, *, is_link) -> SourceRef | None:
        try:
            st = os.stat(path)
        except OSError:
            return None
        if not stat_module.S_ISREG(st.st_mode):
            return None
        return SourceRef(
            "claude", path, source_root_key=root,
            container_path=self._place(path, folders, is_link=is_link),
            signature=StatKey.of(st))

    def native_identity(self, path: str) -> str:
        return os.path.basename(path)

    def root_of(self, source: SourceRef) -> "list[str] | None":
        root = source.source_root_key
        return [root] if root else [os.path.dirname(source.path)]

    def resume(self, source: SourceRef, text: str | None) -> ParseState:
        return ParseState(old_rows=source.container == OLD_ROWS)

    def parse(self, records: Iterable[SourceRecord],
              state: ParseState) -> tuple[list[ParsedRecord], ParseState]:
        parsed = []
        for record in records:
            state.lines_seen += 1
            one = (self.parse_old_row(record) if state.old_rows
                   else self.parse_one(record))
            if one is None:
                state.lines_malformed += 1
            elif one.row is not None or one.title is not None:
                parsed.append(one)
        return parsed, state

    def parse_one(self, record: SourceRecord,
                  context: tuple = ()) -> ParsedRecord | None:
        try:
            line = json.loads(record.data.decode("utf-8", "replace"))
        except ValueError:
            return None
        if not isinstance(line, dict):
            return None
        message = _claude.parse_message_row(line, record.offset)
        if message is None:
            return ParsedRecord(
                record.offset, record.length, record.digest,
                title=_claude.parse_ai_title(line, record.offset))
        return self._message(record, message)

    def parse_old_row(self, record: SourceRecord,
                      context: tuple = ()) -> ParsedRecord:
        """A row of `conversation_messages`, or a title, as an old store had
        it. What a search finds in it follows from its blocks, as today."""
        old = json.loads(record.data)
        if "title" in old:
            return ParsedRecord(
                record.offset, record.length, record.digest,
                title=_claude.AiTitleRow(
                    byte_offset=record.offset, session_id=old["session_id"],
                    ai_title=old["title"]))
        try:
            blocks = json.loads(old["row"]["blocks_json"] or "[]")
        except ValueError:
            blocks = []
        tool, thinking = _claude._derive_search_columns(blocks)
        parsed = self._message(record, _claude.MessageRow(**{
            **old["row"], "blocks_json": json.dumps(blocks),
            "byte_offset": record.offset, "search_tool": tool,
            "search_thinking": thinking}))
        return dataclasses.replace(parsed, row=dataclasses.replace(
            parsed.row, account_key=old["account"]))

    def _message(self, record: SourceRecord,
                 message: _claude.MessageRow) -> ParsedRecord:
        place = record.offset, record.length, record.digest
        blocks = json.loads(message.blocks_json or "[]")
        row = RecordRow(
            *place, conversation_key=message.session_id,
            timestamp_utc=message.timestamp_utc, kind=message.entry_type,
            uuid=message.uuid, parent_uuid=message.parent_uuid,
            msg_id=message.msg_id, req_id=message.req_id, model=message.model,
            cwd=message.cwd, git_branch=message.git_branch,
            is_sidechain=message.is_sidechain,
            source_tool_use_id=message.source_tool_use_id,
            stop_reason=message.stop_reason,
            attribution_skill=message.attribution_skill,
            attribution_plugin=message.attribution_plugin,
            fold_facts=_claude_facts(message, blocks), text=message.text or "",
            search_tool=message.search_tool or "",
            search_thinking=message.search_thinking or "",
            touches=tuple(dict.fromkeys(_claude._derive_file_touches(blocks))))
        parsed = ParsedRecord(*place, row=_storable_row(row), message=message)
        return dataclasses.replace(
            parsed, identity=self.identity(parsed, None))

    def identity(self, record: ParsedRecord,
                 seen: OccurrenceCounter | None) -> RecordIdentity:
        return record_identity(
            "claude", seen=seen, conversation_key=record.row.conversation_key,
            uuid=record.row.uuid)


def _claude_facts(message: _claude.MessageRow, blocks: list) -> str | None:
    import _lib_conversation_query as query

    if message.entry_type == "assistant":
        return "p" if (message.text or "").strip() else None
    if message.entry_type not in ("human", "meta"):
        return None
    facts = "c" if query.is_compaction_blocks(message.text, blocks) else ""
    if query.is_human_turn(message.entry_type, message.text, blocks):
        facts += "u"
    if (message.entry_type == "human" and not message.is_sidechain
            and message.text):
        title = query.first_prompt_title(message.text)
        facts += "h" + (f"\t{title}" if title else "")
    return facts or None


def storable(text: str | None) -> str | None:
    """The text as SQLite can hold it. JSON may escape half of a character;
    U+FFFD replaces it."""
    if text is None or text.isascii():
        return text
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return text.encode("utf-16-le", "surrogatepass").decode(
            "utf-16-le", "replace")
    return text


_ROW_NAMES = tuple(field.name for field in dataclasses.fields(RecordRow))


def _storable_row(row: RecordRow) -> RecordRow:
    changed = {}
    for name in _ROW_NAMES:
        value = getattr(row, name)
        if isinstance(value, str) and storable(value) is not value:
            changed[name] = storable(value)
    if any(storable(name) is not name for name, _ in row.touches):
        changed["touches"] = tuple(dict.fromkeys(
            (storable(name), tool) for name, tool in row.touches))
    return dataclasses.replace(row, **changed) if changed else row


# --- Codex -------------------------------------------------------------------

@dataclasses.dataclass
class _CodexState:
    path: str
    source_root_key: str | None
    lines: _lib_jsonl._CodexIterState
    sticky: _codex.CodexStickyState
    #: Offset of the first record that a later turn anchor may still claim.
    segment_start: int = 0

    def dump(self) -> dict:
        lines, thread = self.lines, self.lines.thread
        last = lines.last_accounting_timestamp
        return {
            "session": lines.session_id, "model": lines.model,
            "total": lines.total_tokens,
            "last": last.isoformat() if last else None,
            "transition": lines.generation_transition_pending,
            "tier": lines.service_tier,
            "thread": dataclasses.asdict(thread) if thread else None,
            "turn": self.sticky.turn_id, "turn_model": self.sticky.model,
            "segment": self.segment_start}

    @classmethod
    def load(cls, source: SourceRef, stored: dict) -> "_CodexState":
        import datetime as dt
        last, thread = stored.get("last"), stored.get("thread")
        return cls(
            source.path, source.source_root_key,
            _lib_jsonl._CodexIterState(
                session_id=stored.get("session"), model=stored.get("model"),
                total_tokens=stored.get("total", 0),
                last_accounting_timestamp=(
                    dt.datetime.fromisoformat(last) if last else None),
                generation_transition_pending=stored.get("transition", False),
                service_tier=stored.get("tier"),
                thread=(_lib_jsonl.CodexThreadMetadata(**thread)
                        if thread else None)),
            _codex.CodexStickyState(stored.get("turn"),
                                    stored.get("turn_model")),
            stored.get("segment", 0))


class _Lines:
    """Records that were read already, as the file the line parser expects."""

    def __init__(self, records: Sequence[SourceRecord]):
        self._records = records
        self._next = 0

    def tell(self) -> int:
        if self._next < len(self._records):
            return self._records[self._next].offset
        return self._records[-1].end if self._records else 0

    def readline(self) -> bytes:
        if self._next == len(self._records):
            return b""
        self._next += 1
        return self._records[self._next - 1].data + b"\n"

    def seek(self, offset: int) -> None:
        raise io.UnsupportedOperation("every record here is complete")


class CodexAdapter(_JsonlAdapter):
    provider = "codex"

    def roots(self) -> list:
        import _cctally_cache
        return _cctally_cache._codex_provider_roots()

    def discover(self, roots: Sequence | None = None) -> Discovery:
        import _cctally_cache as cache

        found, reasons = [], []
        seen, memo = set(), {}
        if roots is None:
            roots = self.roots()
            if not cache.codex_configured_root_keys() <= {
                    root.source_root_key for root in roots}:
                reasons.append("root_missing")
        for root in roots:
            if not any(folder is not None and folder.is_dir()
                       for folder in (root.walk_root, root.archive_root)):
                reasons.append("root_missing")
                continue
            report = _predicate.WalkReport()
            cache._discover_codex_root(root, found, seen, memo, None, report)
            if report.unreadable:
                reasons.append("folder_unreadable")
        folders: dict[str, str] = {}
        sources = [self._source(one, folders) for one in found]
        return Discovery([one for one in sources if one is not None],
                         not reasons, reasons[0] if reasons else None)

    def targets(self, paths: Iterable[str]) -> list[SourceRef]:
        import _cctally_cache as cache
        folders: dict[str, str] = {}
        sources = [self._source(one, folders) for one in
                   cache._qualify_codex_targets({str(path) for path in paths})]
        return [one for one in sources if one is not None]

    def _source(self, one, folders) -> SourceRef | None:
        place = str(one.container_path or one.source_path)
        try:
            st = os.stat(place)
        except OSError:
            return None
        real = self._place(place, folders, is_link=os.path.islink(place))
        path = str(one.source_path)
        real = real or place
        return SourceRef(
            "codex", path, source_root_key=one.source_root_key,
            container=one.container_kind,
            container_path=None if real == path else real,
            location=one.container_location, signature=StatKey.of(st),
            identity_path=str(one.physical_path), home=str(one.provider_root))

    def native_identity(self, path: str) -> str:
        return rollout_identity(path)

    def root_of(self, source: SourceRef) -> "list[str] | None":
        """The folders of the source's root: none when they are away, None
        when the root is no longer configured."""
        import _cctally_cache as cache
        for root in self.roots():
            if root.source_root_key == source.source_root_key:
                return [str(folder) for folder in (
                    root.walk_root, root.archive_root) if folder is not None]
        return ([] if source.source_root_key
                in cache.codex_configured_root_keys() else None)

    def resume(self, source: SourceRef, text: str | None) -> ParseState:
        stored = json.loads(text) if text else {}
        return ParseState(OccurrenceCounter(stored.get("seen")),
                          codex=_CodexState.load(source, stored),
                          old_rows=source.container == OLD_ROWS)

    def parse(self, records: Iterable[SourceRecord],
              state: ParseState) -> tuple[list[ParsedRecord], ParseState]:
        records = list(records)
        codex = state.codex
        lines = codex.lines
        lines.quota_rejected.clear()
        seen_before, malformed_before = lines.lines_seen, lines.lines_malformed
        by_offset = {record.offset: record for record in records}
        owners: dict[int, str | None] = {}
        if state.old_rows:
            records = self._old_lines(records, lines, owners)
        emissions = list(_lib_jsonl._iter_codex_fused_records_with_offsets(
            _Lines(records), codex.path, source_root_key=codex.source_root_key,
            state=lines))
        state.lines_seen += lines.lines_seen - seen_before
        state.lines_malformed += lines.lines_malformed - malformed_before
        events = [emission.event for emission in emissions]
        turn_before = codex.sticky.turn_id
        turns, _ = _codex.infer_codex_event_turns(
            events, initial_turn=turn_before)
        normal = _codex.normalize_codex_events(events, initial=codex.sticky)
        codex.sticky = normal.terminal
        messages = {row.line_offset: row for row in normal.rows}
        touches: dict[int, dict] = {}
        for touch in normal.touches:
            touches.setdefault(touch.line_offset, {})[
                touch.file_path, touch.tool] = None
        state.late_turn = self._late_turn(events, turn_before, codex)
        parsed = []
        current = turn_before
        for emission, turn in zip(emissions, turns):
            event = emission.event
            record = by_offset[event.line_offset]
            facts, current = _turn_facts(emission, turn, current)
            one = ParsedRecord(
                record.offset, record.length, record.digest,
                row=_storable_row(_codex_row(
                    record, event, messages.get(record.offset), turn,
                    tuple(touches.get(record.offset, ())),
                    owners.get(record.offset))),
                message=messages.get(record.offset), event=event,
                turn_facts=facts, thread=emission.thread)
            parsed.append(dataclasses.replace(
                one, identity=self.identity(one, state.seen)))
        return parsed, state

    @staticmethod
    def _old_lines(records, lines, owners) -> list[SourceRecord]:
        """The lines that old rows were made from. A row also says what the
        lines before it had said, for a copy that lacks them."""
        found = []
        for record in records:
            old = json.loads(record.data)
            event = old["event"]
            if lines.thread is None and (event["conversation_key"]
                                         or event["native_thread_id"]):
                lines.thread = _lib_jsonl.CodexThreadMetadata(
                    event["source_root_key"], event["source_path"],
                    event["native_thread_id"], event["root_thread_id"],
                    event["parent_thread_id"], event["conversation_key"],
                    None, None, None, None, None, None)
                lines.session_id = event["native_thread_id"]
            owners[record.offset] = old["account"]
            found.append(record._replace(data=old["line"].encode(
                "utf-8", "surrogatepass")))
        return found

    @staticmethod
    def _late_turn(events, turn, codex: _CodexState) -> tuple[int, str] | None:
        """The turn that this batch proves for the records before it."""
        late = None
        for event in events:
            if event.record_type == "session_meta":
                codex.segment_start = event.line_offset + 1
                turn = None
            elif event.turn_id is not None:
                if (turn is None and late is None
                        and codex.segment_start < events[0].line_offset
                        and _codex.codex_event_is_late_turn_anchor(event)):
                    late = codex.segment_start, event.turn_id
                turn = event.turn_id
        return late

    def parse_one(self, record: SourceRecord,
                  context: tuple = ()) -> ParsedRecord | None:
        """One record out of the middle, with what the index knows about it."""
        return self._one(record, context, False)

    def parse_old_row(self, record: SourceRecord,
                      context: tuple = ()) -> ParsedRecord | None:
        """The same for a row of an old store."""
        return self._one(record, context, True)

    def _one(self, record, context, old_rows) -> ParsedRecord | None:
        path, root_key, thread, turn, model = context
        state = ParseState(codex=_CodexState(
            path, root_key,
            _lib_jsonl._CodexIterState(
                session_id=thread.native_thread_id if thread else None,
                model=model, thread=thread),
            _codex.CodexStickyState(turn, model)), old_rows=old_rows)
        parsed, _ = self.parse([record], state)
        return parsed[0] if parsed else None

    def identity(self, record: ParsedRecord,
                 seen: OccurrenceCounter) -> RecordIdentity:
        event = record.event
        return record_identity(
            "codex", seen=seen, source_root_key=event.source_root_key,
            path=event.source_path, timestamp_utc=event.timestamp_utc,
            record_type=event.record_type, event_type=event.event_type,
            call_id=event.call_id)


def _turn_facts(emission, turn, current) -> tuple[tuple[TurnFact, ...], Any]:
    event = emission.event
    offset = event.line_offset
    facts = []
    if event.record_type == "session_meta" or (
            event.turn_id is not None and event.turn_id != current):
        late = _codex.codex_event_is_late_turn_anchor(event)
        facts.append(TurnFact(offset, "anchor", event.turn_id
                              if event.record_type != "session_meta" else None,
                              value="late" if late else None))
        current = turn
    if event.event_type in ("task_started", "task_complete"):
        facts.append(TurnFact(
            offset, "started" if event.event_type == "task_started"
            else "completed", turn))
    if emission.accounting is not None:
        facts.append(TurnFact(offset, "accounting", turn))
    if event.record_type == "session_meta":
        payload = json.loads(event.payload_json).get("payload")
        agent = (_codex.agent_session_meta(payload)
                 if isinstance(payload, dict) else None)
        if agent is not None:
            facts.append(TurnFact(offset, "spawned",
                                  agent["parent_thread_id"]))
    if (event.record_type == "turn_context"
            and "model_context_window" in event.payload_json):
        payload = json.loads(event.payload_json).get("payload")
        size = (payload.get("model_context_window")
                if isinstance(payload, dict) else None)
        if type(size) is int and size > 0:
            facts.append(TurnFact(offset, "capacity", turn, size))
    return tuple(facts), current


def _codex_row(record: SourceRecord, event, message, turn, touches,
               account: str | None = None) -> RecordRow:
    row = RecordRow(
        record.offset, record.length, record.digest,
        conversation_key=event.conversation_key,
        timestamp_utc=event.timestamp_utc, record_type=event.record_type,
        event_type=event.event_type, turn_id=turn, event_turn_id=event.turn_id,
        event_call_id=event.call_id, native_thread_id=event.native_thread_id,
        root_thread_id=event.root_thread_id,
        parent_thread_id=event.parent_thread_id, account_key=account)
    if message is None:
        return row
    detail = message.detail_json
    return dataclasses.replace(
        row, kind=message.kind, model=message.model, turn_id=message.turn_id,
        call_id=message.call_id, content_digest=message.content_digest,
        content_len=message.content_len,
        detail_len=None if detail is None else len(detail.encode("utf-8")),
        fold_facts=_codex_facts(message, event), text=message.text,
        search_tool=message.search_tool,
        search_thinking=message.search_thinking, touches=touches)


def _codex_facts(message, event) -> str | None:
    facts: dict[str, Any] = {}
    detail = json.loads(message.detail_json) if message.detail_json else {}
    if message.kind == "reasoning":
        marks = _codex.reasoning_marks(
            message, json.loads(event.payload_json).get("payload") or {})
        if marks:
            facts["marks"] = marks
        if (detail.get("reasoning") or {}).get("title"):
            facts["reasoning"] = {"title": 1}
    card = detail.get("card")
    if isinstance(card, dict):
        kept = {name: card[name] for name in ("type", "source")
                if isinstance(card.get(name), str)}
        if kept:
            facts["card"] = kept
    if detail.get("name") == "web_search_call":
        facts["name"] = "web_search_call"
    session = _codex.named_session(message, detail)
    if session is not None:
        facts["session"] = session
    lifecycle = detail.get("lifecycle")
    if isinstance(lifecycle, dict):
        facts["lifecycle"] = {"event": lifecycle.get("event")}
        facts.update((name, value) for name, value in detail.items()
                     if name.startswith("_lifecycle_"))
    if message.kind == "user":
        title = _codex.title_candidate(message.text)
        if title:
            facts["t"] = title
        elif not message.text.strip():
            facts["blank"] = 1
    return json.dumps(facts, separators=(",", ":")) if facts else None


# --- presence ----------------------------------------------------------------

@dataclasses.dataclass(frozen=True)
class Observation:
    """One complete look at a missing source. JSON-serializable."""
    at: float
    volume: str
    roots: tuple[str, ...]
    folder: str

    def dump(self) -> str:
        return json.dumps(dataclasses.asdict(self))

    @classmethod
    def load(cls, text: str) -> "Observation":
        stored = json.loads(text)
        return cls(stored["at"], stored["volume"], tuple(stored["roots"]),
                   stored["folder"])


@dataclasses.dataclass(frozen=True)
class Presence:
    """A state, its reason, and the observation to store for the next probe.
    ``due``: when an absence may be confirmed. ``found``: the source under
    another place or container, to be bound to the known one."""
    state: str
    reason: str | None = None
    evidence: Observation | None = None
    due: float | None = None
    found: SourceRef | None = None


#: Test seam: called between the two looks at the folder around a gap.
_between_looks: Callable[[], None] | None = None


def _probe(adapter, source: SourceRef, last: Observation | None, *,
           now: float, discovery: Discovery | None) -> Presence:
    def unavailable(reason: str) -> Presence:
        # An incomplete look neither confirms nor forgets an earlier one.
        return Presence("unavailable", reason, last)

    roots = adapter.root_of(source)
    if roots is None:
        return Presence("out_of_scope", "root_not_configured", last)
    here = _look(source)
    if here is not None:
        return here if here.state != "unavailable" else unavailable(here.reason)

    if discovery is None:
        discovery = adapter.discover()
    known = source.cursor
    again = discovery.by_path().get(source.path)
    if again is not None and again.place != source.place:
        return Presence("present", "other_container", found=again)
    if not discovery.complete:
        return unavailable(discovery.reason or "search_incomplete")
    real_roots = []
    for root in roots:
        real = os.path.realpath(root)
        if os.path.isdir(real):
            real_roots.append(real)
        elif os.path.lexists(root):
            return unavailable("root_missing")
    if not real_roots:
        return unavailable("root_missing")

    moved = _moved(adapter, source, discovery)
    if isinstance(moved, str):
        return unavailable(moved)
    if moved is not None:
        return Presence("present", "moved", found=moved)

    folder, gap = _surviving_folder(source.place)
    if folder is None:
        return unavailable("link_changed")
    if not any(folder == root or folder.startswith(root + os.sep)
               for root in real_roots):
        return unavailable("root_missing")
    first = _folder_look(folder)
    if _between_looks is not None:
        _between_looks()
    volume = adapter._identify_volume(folder)
    if volume is None or known is None or known.volume_uuid is None:
        return unavailable("volume_unknown")
    if volume != known.volume_uuid:
        return unavailable("volume_missing")
    if first is None or gap in first[1] or first != _folder_look(folder):
        return unavailable("folder_changing" if first else "folder_unreadable")

    seen = Observation(now, volume, tuple(real_roots), folder)
    if (last is not None and last.volume == seen.volume
            and last.roots == seen.roots):
        if now - last.at >= CONFIRM_AFTER_SECONDS:
            return Presence("deleted", None, seen)
        seen = last
    return Presence("missing_pending", "missing", seen,
                    due=seen.at + CONFIRM_AFTER_SECONDS)


def _look(source: SourceRef) -> Presence | None:
    """What stands at the recorded place; None when nothing does."""
    place, known = source.place, source.cursor
    try:
        st = os.lstat(place)
    except OSError as exc:
        state, reason = _os_reason(exc)
        return (None if state == "missing_pending"
                else Presence("unavailable", reason))
    if os.path.realpath(place) != place or not stat_module.S_ISREG(st.st_mode):
        return Presence("changed", "link_changed")
    if (source.container == _rc.PLAIN and place != source.path
            and source.provider == "claude"
            and os.path.realpath(source.path) != place):
        return Presence("changed", "link_changed")
    if not os.access(place, os.R_OK):
        return Presence("unavailable", "permission")
    if source.container == _rc.ZSTD and not isinstance(
            _rc.resolve_zstd_backend(), _rc.ZstdBackend):
        return Presence("unavailable", "decoder-unavailable")
    if known is not None and known.inode is not None and (
            known.source_state == "changed" or st.st_ino != known.inode
            or (source.container == _rc.PLAIN
                and st.st_size < known.committed_offset)):
        return Presence("changed", "replaced")
    return Presence("present")


def _surviving_folder(place: str) -> tuple[str | None, str]:
    """The nearest folder that still exists above a missing place, and the name
    that is missing in it. None when a link took a folder's place."""
    missing = os.path.basename(place)
    folder = os.path.dirname(place)
    while True:
        try:
            st = os.lstat(folder)
        except OSError as exc:
            if exc.errno not in _MISSING or folder == os.path.dirname(folder):
                return None, missing
            missing = os.path.basename(folder)
            folder = os.path.dirname(folder)
            continue
        if (not stat_module.S_ISDIR(st.st_mode)
                or os.path.realpath(folder) != folder):
            return None, missing
        return folder, missing


def _folder_look(folder: str) -> tuple[tuple, frozenset[str]] | None:
    try:
        before = os.stat(folder)
        names = frozenset(os.listdir(folder))
        after = os.stat(folder)
    except OSError:
        return None
    marks = [(st.st_dev, st.st_ino, st.st_mtime_ns) for st in (before, after)]
    return (marks[0], names) if marks[0] == marks[1] else None


def namesakes(adapter, path: str, discovery: Discovery) -> list[SourceRef]:
    """The other sources that carry a source's native identity."""
    # One look at all sources for one discovery, however many are missing.
    names = discovery.__dict__.get("names")
    if names is None:
        names = {}
        for source in discovery.sources:
            names.setdefault(adapter.native_identity(source.path),
                             []).append(source)
        discovery.__dict__["names"] = names
    return [source for source in names.get(adapter.native_identity(path), ())
            if source.path != path]


class MoveUndecided(Exception):
    """Whether a file moved has to be read from files, and nobody may read a
    whole file now."""


def _moved(adapter, source: SourceRef,
           discovery: Discovery) -> SourceRef | str | None:
    """The one source that is the missing one elsewhere; a reason when that
    cannot be decided. The answer holds for this adapter while the files it
    was read from stay as they are."""
    if source.cursor is None or not source.cursor.committed_offset:
        return None
    candidates = namesakes(adapter, source.path, discovery)
    if not candidates:
        return None
    asked = source.cursor.committed_offset, source.cursor.incarnation, [
        (one.place, _place_state(one.place)) for one in candidates]
    before = adapter.moves.get(source.path)
    if before is not None and before[0] == asked:
        return before[1]
    if adapter.reads_no_file:
        raise MoveUndecided(source.path)
    answer = _prove_move(source, candidates)
    adapter.moves[source.path] = asked, answer
    return answer


def _place_state(place: str) -> tuple | None:
    try:
        # Without the time of the last change of its name or its rights.
        return StatKey.of(os.stat(place))[:4]
    except OSError:
        return None


def _prove_move(source: SourceRef,
                candidates: list[SourceRef]) -> SourceRef | str | None:
    proven = []
    for candidate in candidates:
        try:
            stream = _Stream(candidate)
            try:
                if _proven_tail(stream, source.cursor, full=True) is not None:
                    proven.append(candidate)
            finally:
                stream.close()
        except SourceUnavailable as exc:
            return exc.reason
    if len(proven) > 1:
        return "ambiguous_move"
    return proven[0] if proven else None


# --- the adapters ------------------------------------------------------------

class SourceAdapter(Protocol):
    """What a provider has to supply. An instance serves one pass: it may keep
    a source open between two reads, until ``close``."""
    provider: str

    def discover(self, roots=None) -> Discovery: ...
    def targets(self, paths: Iterable[str]) -> list[SourceRef]: ...
    def probe(self, source: SourceRef, last: Observation | None, *,
              now: float, discovery: Discovery | None = None) -> Presence: ...
    def read_records(self, source: SourceRef, cursor: FileCursor | None,
                     limits: BatchLimits) -> SourceBatch: ...
    def resume(self, source: SourceRef, text: str | None) -> ParseState: ...
    def parse(self, records: Iterable[SourceRecord], state: ParseState
              ) -> tuple[list[ParsedRecord], ParseState]: ...
    def parse_one(self, record: SourceRecord,
                  context: tuple = ()) -> ParsedRecord | None: ...
    def parse_old_row(self, record: SourceRecord,
                      context: tuple = ()) -> ParsedRecord | None: ...
    def identity(self, record: ParsedRecord,
                 seen: OccurrenceCounter) -> RecordIdentity: ...
    def close(self) -> None: ...


_ADAPTERS = {"claude": ClaudeAdapter, "codex": CodexAdapter}


def adapter(provider: str, **options) -> SourceAdapter:
    """A new adapter. ``kept_unit`` opens the kept store when a copy is read;
    ``volumes`` replaces `volume_identity`."""
    return _ADAPTERS[provider](**options)


# --- known sources and single records ----------------------------------------

_CURSOR_FIELDS = tuple(field.name for field in dataclasses.fields(FileCursor)
                       if field.name != "source_root_key")


def known_sources(conn, provider: str,
                  paths: Iterable[str] | None = None) -> dict[
                      tuple[str, int], tuple[int, SourceRef]]:
    """The index's files by (path, kept source): their id, and the source with
    its cursor."""
    columns = ", ".join(f"f.{name}" for name in _CURSOR_FIELDS)
    query = (f"SELECT f.id, w.value, {columns} FROM file f "
             "LEFT JOIN word w ON w.id = f.source_root_no")
    rows = (conn.execute(query) if paths is None else
            (row for path in paths
             for row in conn.execute(f"{query} WHERE f.path = ?", (path,))))
    found = {}
    for file_id, root_key, *values in rows:
        cursor = FileCursor(source_root_key=root_key,
                            **dict(zip(_CURSOR_FIELDS, values)))
        found[cursor.path, cursor.kept_source] = file_id, _known(
            provider, cursor)
    return found


def _known(provider: str, cursor: FileCursor) -> SourceRef:
    return SourceRef(
        provider, cursor.path, source_root_key=cursor.source_root_key,
        container=cursor.container, container_path=cursor.container_path,
        kept_source=cursor.kept_source, cursor=cursor)


def codex_context(source: SourceRef, key: str | None, turn: str | None,
                  model: str | None, thread: Sequence) -> tuple:
    """`RecordAddress.context` of a Codex record. ``thread`` has the native,
    the root and the parent id."""
    root_key = source.source_root_key
    return (source.path, root_key, _lib_jsonl.CodexThreadMetadata(
        root_key, source.path, *thread, key, None, None, None, None, None,
        None) if key is not None or any(thread) else None, turn, model)


def addresses(conn, provider: str,
              record_ids: Iterable[int]) -> list[RecordAddress]:
    """The addresses of indexed records. An unknown id has none."""
    sources: dict[int, SourceRef] = {}
    found = []
    for record_id in record_ids:
        row = conn.execute(
            "SELECT r.file_id, r.offset, r.length, r.digest, c.key, "
            "(SELECT value FROM word WHERE id = r.turn_no), "
            "(SELECT value FROM word WHERE id = r.model_no), "
            "t.native_thread_id, t.root_thread_id, t.parent_thread_id "
            "FROM record r LEFT JOIN conversation c ON c.id = r.conversation_id "
            "LEFT JOIN thread t ON t.id = r.thread_no WHERE r.id = ?",
            (record_id,)).fetchone()
        if row is None:
            continue
        file_id, offset, length, digest, key, turn, model, *thread = row
        source = sources.get(file_id)
        if source is None:
            path, = conn.execute("SELECT path FROM file WHERE id = ?",
                                 (file_id,)).fetchone()
            for number, known in known_sources(conn, provider,
                                               [path]).values():
                sources[number] = known
            source = sources[file_id]
        context = ()
        if provider == "codex":
            context = codex_context(source, key, turn, model, thread)
        found.append(RecordAddress(record_id, source, offset, length, digest,
                                   context))
    return found


class ParseMemo:
    """Parsed records of this process, the least used dropped first.

    An entry may be used without reading only while the file's path, device,
    inode, size, mtime and ctime are the ones it was read under. After any
    other change its bytes are read and compared with the digest again; when
    they agree, the parse is kept.
    """

    def __init__(self, limit_bytes: int = MEMO_LIMIT_BYTES):
        self._limit = limit_bytes
        self._reserved = 0
        self._bytes = 0
        self._lock = threading.Lock()
        self._entries: collections.OrderedDict[
            tuple, list] = collections.OrderedDict()

    @staticmethod
    def _key(address: RecordAddress) -> tuple:
        return (address.source.place, address.source.kept_source,
                address.offset, address.digest, address.context)

    def get(self, address: RecordAddress,
            stat: StatKey | None) -> tuple[ParsedRecord | None, bool]:
        """The parse, and whether it may be used without reading."""
        with self._lock:
            entry = self._entries.get(self._key(address))
            if entry is None:
                return None, False
            self._entries.move_to_end(self._key(address))
            return entry[0], entry[1] == stat

    def put(self, address: RecordAddress, stat: StatKey | None,
            parsed: ParsedRecord) -> None:
        key = self._key(address)
        size = _footprint(parsed)
        if size > self._limit:
            return
        with self._lock:
            old = self._entries.pop(key, None)
            if old is not None:
                self._bytes -= old[2]
            self._entries[key] = [parsed, stat, size]
            self._bytes += size
            self._shrink()

    def reserve(self, size: int) -> None:
        """Leave this much of the limit to what is built from the records."""
        with self._lock:
            self._reserved = size
            self._shrink()

    def _shrink(self) -> None:
        while self._entries and self._bytes + self._reserved > self._limit:
            self._bytes -= self._entries.popitem(last=False)[1][2]

    @property
    def size_bytes(self) -> int:
        return self._bytes


def _footprint(parsed: ParsedRecord) -> int:
    """About what a parsed record holds in memory: its strings, each once, and
    a fixed part for its objects."""
    strings = {}
    for part in (parsed.row, parsed.message, parsed.event):
        if part is not None:
            for value in vars(part).values():
                if isinstance(value, str):
                    strings[id(value)] = sys.getsizeof(value)
    return 4096 + sum(strings.values())


_memo = ParseMemo()


def reserve_memo(size: int) -> None:
    """`ParseMemo.reserve` for this process's memo."""
    _memo.reserve(size)


#: Test seam: called before an original or a copy is opened. A store session
#: that is open then can hold back the owner's writes for as long as the read
#: takes.
_before_reading: Callable[[], None] | None = None


class _Clock:
    """When a read has to end: at its deadline, or when nobody waits for it."""

    def __init__(self, deadline: float, stop: Callable[[], bool] | None):
        self._deadline = deadline
        self._stop = stop

    def is_late(self) -> bool:
        return time.monotonic() >= self._deadline

    def is_over(self) -> bool:
        return self.is_late() or (self._stop is not None and self._stop())

    def check(self) -> None:
        if self.is_over():
            raise SourceDeadline(
                "the source reads of this request took too long")


def fetch_records(wanted: Sequence[RecordAddress], *,
                  kept_unit: KeptUnit | None = None, deadline: float,
                  memo: ParseMemo | None = None,
                  stop: Callable[[], bool] | None = None,
                  partial: bool = False,
                  shape: Callable[[ParsedRecord], Any] | None = None,
                  ) -> dict[int, ParsedRecord | RecordGap]:
    """The records by id: parsed, or the gap where one has no text now.

    A record is returned only when its bytes have the digest that was taken
    when it was indexed. ``deadline`` is a `time.monotonic` value; past it, or
    once ``stop`` says so, `SourceDeadline` is raised, and what was parsed
    stays in the memo. With ``partial`` a record that was not reached by then
    is a gap instead. ``shape`` makes of every record what the answer has in
    its place, so that a long conversation is not held as a whole.
    """
    memo = _memo if memo is None else memo
    clock = _Clock(deadline, stop)

    def read(reader, source, group, found) -> None:
        fetch = _fetch_kept if source.kept_source else _fetch_file
        fetch(reader, source, group, memo, clock, found, shape or _as_it_is)

    return _by_source(wanted, kept_unit, read, clock if partial else None)


def _as_it_is(parsed: ParsedRecord) -> ParsedRecord:
    return parsed


def fetch_lines(wanted: Sequence[RecordAddress], *,
                containing: Sequence[bytes] = (),
                kept_unit: KeptUnit | None = None, deadline: float,
                stop: Callable[[], bool] | None = None,
                ) -> dict[int, bytes | RecordGap]:
    """The original lines by id, or the gap where one cannot be read. With
    ``containing``, only the lines that hold one of these byte strings; they
    are read one at a time and the others are dropped at once."""
    clock = _Clock(deadline, stop)
    parts = tuple(containing)

    def read(reader, source, group, found) -> None:
        _lines_of(reader, source, group, parts, clock, found)

    return _by_source(wanted, kept_unit, read)


def _by_source(wanted: Sequence[RecordAddress], kept_unit: KeptUnit | None,
               read, until: "_Clock | None" = None) -> dict:
    found: dict[int, Any] = {}
    groups: dict[tuple, list[RecordAddress]] = {}
    for address in wanted:
        source = address.source
        groups.setdefault((source.provider, source.place, source.kept_source),
                          []).append(address)
    for group in groups.values():
        group.sort(key=lambda address: address.offset)
        source = group[0].source
        reader = _ADAPTERS[source.provider](kept_unit=kept_unit)
        try:
            read(reader, source, group, found)
        except SourceUnavailable as exc:
            gap = RecordGap(exc.state, exc.reason)
            for address in group:
                found.setdefault(address.record_id, gap)
        except SourceDeadline:
            if until is None or not until.is_late():
                raise
            for address in wanted:
                found.setdefault(address.record_id, NOT_IN_TIME)
            break
    return found


def _lines_of(reader, source: SourceRef, group, containing: tuple[bytes, ...],
              clock: _Clock, found: dict) -> None:
    def take(address: RecordAddress, data: bytes) -> None:
        same = hashlib.sha256(data).digest() == address.digest
        if source.container == OLD_ROWS and same:
            if source.provider != "codex":
                # The old store kept the lines of Codex only.
                found[address.record_id] = RecordGap(
                    "unavailable", "legacy_copy")
                return
            data = json.loads(data)["line"].encode("utf-8", "surrogatepass")
        if containing and not any(part in data for part in containing):
            return
        found[address.record_id] = (
            data if same else RecordGap("changed", "digest"))

    clock.check()
    if source.kept_source:
        _each_kept(reader, source, group, found, clock, take)
        return
    if _before_reading is not None:
        _before_reading()
    stream = _Stream(source, clock.is_over)
    try:
        for address in group:
            clock.check()
            take(address, stream.read(address.offset, address.length))
        stream.still_same()
    except _rc.ContainerReadInterrupted:
        clock.check()
        raise
    finally:
        stream.close()


def _parsed(reader, address: RecordAddress, data: bytes,
            remembered: ParsedRecord | None) -> ParsedRecord | RecordGap:
    if hashlib.sha256(data).digest() != address.digest:
        return RecordGap("changed", "digest")
    if remembered is not None:
        return remembered
    parse = (reader.parse_old_row
             if address.source.container == OLD_ROWS
             else reader.parse_one)
    parsed = parse(
        SourceRecord(address.offset, len(data), address.digest, data,
                     address.offset + len(data) + 1), address.context)
    return parsed if parsed is not None else RecordGap("changed", "unparsable")


def _fetch_file(reader, source: SourceRef, group, memo: ParseMemo,
                clock: _Clock, found: dict, shape) -> None:
    try:
        _check_place(source.place)
        st = os.lstat(source.place)
    except OSError as exc:
        raise SourceUnavailable(*_os_reason(exc)) from exc
    if not stat_module.S_ISREG(st.st_mode):
        raise SourceUnavailable("changed", "not_a_regular_file")
    rest = []
    for address in group:
        parsed, usable = memo.get(address, StatKey.of(st))
        if usable:
            found[address.record_id] = shape(parsed)
        else:
            rest.append((address, parsed))
    if not rest:
        return
    clock.check()
    if _before_reading is not None:
        _before_reading()
    stream = _Stream(source, clock.is_over)
    try:
        # Whoever finds a parse by this stat finds the bytes it came from.
        stat, fresh = StatKey.of(stream.stat), {}
        for address, remembered in rest:
            clock.check()
            data = stream.read(address.offset, address.length)
            parsed = _parsed(reader, address, data, remembered)
            if isinstance(parsed, ParsedRecord):
                memo.put(address, stat, parsed)
                fresh[address.record_id] = shape(parsed)
            else:
                found[address.record_id] = parsed
        stream.still_same()
        found.update(fresh)
    except _rc.ContainerReadInterrupted:
        clock.check()
        raise
    finally:
        stream.close()


def _fetch_kept(reader, source: SourceRef, group, memo: ParseMemo,
                clock: _Clock, found: dict, shape) -> None:
    def take(address: RecordAddress, data: bytes) -> None:
        parsed = _parsed(reader, address, data, None)
        if isinstance(parsed, ParsedRecord):
            memo.put(address, None, parsed)
            parsed = shape(parsed)
        found[address.record_id] = parsed

    rest = []
    for address in group:
        parsed, usable = memo.get(address, None)
        if usable:
            found[address.record_id] = shape(parsed)
        else:
            rest.append(address)
    if rest:
        _each_kept(reader, source, rest, found, clock, take)


def _each_kept(reader, source: SourceRef, group, found: dict, clock: _Clock,
               take: Callable[[RecordAddress, bytes], None]) -> None:
    """Give ``take`` every record of the group that the copy holds."""
    import _lib_transcript_kept as kept

    if reader._kept_unit is None:
        raise SourceUnavailable("unavailable", "kept_store_not_given")
    if _before_reading is not None:
        _before_reading()
    by_offset = {address.offset: address for address in group}
    try:
        with reader._kept_unit() as conn:
            copy = next((copy for copy in
                         kept.kept_sources(conn, source.provider)
                         if copy.source_id == source.kept_source), None)
            if copy is None:
                raise SourceUnavailable("missing_pending", "copy_missing")
            for record in kept.read_copy(conn, source.kept_source,
                                         list(by_offset)):
                clock.check()
                take(by_offset.pop(record.offset), record.data)
    except kept.KeptCopyError as exc:
        raise SourceUnavailable("unavailable", COPY_DAMAGED) from exc
    for address in by_offset.values():
        found[address.record_id] = RecordGap("missing_pending", "copy_missing")
