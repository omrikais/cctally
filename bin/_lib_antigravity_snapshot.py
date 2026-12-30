"""Read-safe Antigravity snapshot child and its parent driver (#1144 S1).

Spec §6.3.  The CHILD runs as a fresh exec child,
``[sys.executable, "-I", realpath(this file)]`` with ``close_fds=True``: it
reads a JSON request on stdin, copies each producer store into private
scratch through the stable probe, admits the committed WAL endpoint on the
copy, decodes the copy with ``_lib_antigravity_wire`` and writes one flushed
JSON line per unit, then a completion receipt and ``{"done": true}``.  It
imports only the standard library and ``_lib_antigravity_wire``; it never
writes, locks, maps or truncates a producer file, and it opens SQLite only
on its own scratch copies.

The PARENT side (``run_child``, ``parse_child_output``, the scratch helpers)
is imported by the ingest module.  The parent never opens a producer path:
it works from inventory metadata and the child's framed results only.

Request::

    {"scratch": <abs dir>, "budget_s": <seconds>,
     "units": [{"id", "kind": "conversation_db" | "planner_mirror",
                "path", "wal", "shm", "expected_fingerprint", "cursor"}]}

Framed output lines::

    {"unit": <id>, "kind", "outcome", "fingerprint" | "cursor", "records",
     "meta", "attempts", "mirror_mode", "tail": "clear" | "ambiguous"}
    {"receipt": {<db unit id>: <fingerprint> | null}}
    {"done": true, "units": <n>}

``tail`` (#1146 S3 §6.2) is reported for every DB unit read, an unchanged
one included: ``ambiguous`` when a committed frame follows the published
endpoint, so its publication may touch the shared memory alone, which no
file time shows.  For those units the dashboard's worker sends a header
probe, which needs no scratch and copies and decodes nothing::

    {"probe": [<abs path>, ...], "budget_s": <seconds>}

    {"probed": <abs path>, "endpoint": <opaque token> | "unreadable"}
    {"done": true, "probes": <n>}

A request the child cannot parse yields ``{"error": {"code", "detail"}}``
and a non-zero exit, never a traceback.

Acceptance-only instrumentation (spec §11.2 2(b)).  Two environment
variables, both unset in production, let the active-writer procedure observe
the child exactly.  With neither set the child opens no extra file and never
waits.  ``-I`` drops only ``PYTHON*`` variables and ``run_child`` passes the
parent's environment through, so both reach the child.

- ``CCTALLY_ANTIGRAVITY_DESCRIPTOR_TRACE=<file>``: the child appends one JSON
  line per producer descriptor it opens or closes (the DB, its ``-wal`` and
  ``-shm``, and a planner mirror)::

      {"event": "open" | "close", "file": "db" | "wal" | "shm" | "mirror",
       "unit": <16 hex: sha256 of the main path, never the path>,
       "t_ns": time.monotonic_ns(), "pid": <child pid>}

  plus ``rendezvous_signal``, ``rendezvous_release``, ``rendezvous_timeout``
  and ``rendezvous_unavailable`` lines in the same shape.
- ``CCTALLY_ANTIGRAVITY_RENDEZVOUS=<dir>``: ``<dir>/signal`` and
  ``<dir>/release`` are FIFOs the producer holds open.  Once per copy pass,
  after copying the main DB and with every producer descriptor still open,
  the child drains ``release``, writes one line to ``signal`` and waits for a
  line on ``release`` for at most ``RENDEZVOUS_TIMEOUT_S``, then continues
  and closes.  A missing FIFO or reader is ``rendezvous_unavailable``; an
  expired wait is ``rendezvous_timeout``.  The wait is bounded well under
  the procedure's 2.0 s descriptor bound and the child's budget.
"""
from __future__ import annotations

import dataclasses
import errno
import hashlib
import json
import os
import secrets
import select
import shutil
import sqlite3
import stat
import struct
import subprocess
import sys
import time
from typing import Callable, Sequence

if __name__ == "__main__":
    # ``-I`` keeps the script directory out of sys.path; the child imports
    # its one sibling from its own install directory (§6.3 step 1).
    sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))

import _lib_antigravity_wire as wire  # noqa: E402


KIND_DB = "conversation_db"
KIND_MIRROR = "planner_mirror"
UNIT_KINDS = (KIND_DB, KIND_MIRROR)

DEFAULT_BUDGET_S = 60.0
KILL_GRACE_S = 5.0
COPY_ATTEMPTS = 3
QUIESCENT_NS = 2_000_000_000
SCRATCH_DIRNAME = "antigravity-scratch"

# Unit outcomes.  ``admitted`` installs a new image; the others are §6.4
# store outcomes.  ``changed_during_sync`` and ``not_reached`` for a missing
# unit are assigned by the parent (§6.3 steps 8-9).
OUTCOME_ADMITTED = "admitted"
OUTCOME_UNCHANGED = "unchanged"
EVIDENCE_OUTCOMES = frozenset((OUTCOME_ADMITTED, OUTCOME_UNCHANGED))
TAIL_CLEAR = "clear"
TAIL_AMBIGUOUS = "ambiguous"
PROBE_UNREADABLE = "unreadable"

# ── SQLite WAL / wal-index constants (same values as _lib_reclaim_planner) ─
WAL_MAGIC_LE = 0x377F0682
WAL_MAGIC_BE = 0x377F0683
WAL_FORMAT_VERSION = 3007000
WAL_INDEX_VERSION = 3007000
WAL_HEADER_BYTES = 32
FRAME_HEADER_BYTES = 24
WAL_INDEX_HEADER_BYTES = 48
MAIN_HEADER_BYTES = 100
SHM_READ_BYTES = 136
_U32 = 0xFFFFFFFF
_CHUNK = 1 << 20
_HEADER_BYTES = {"main": MAIN_HEADER_BYTES, "wal": WAL_HEADER_BYTES, "shm": SHM_READ_BYTES}
_UNREADABLE_ERRNOS = frozenset((errno.EACCES, errno.EPERM, errno.EIO))

# ── acceptance-only instrumentation (§11.2 2(b); see the module docstring) ─
ENV_DESCRIPTOR_TRACE = "CCTALLY_ANTIGRAVITY_DESCRIPTOR_TRACE"
ENV_RENDEZVOUS = "CCTALLY_ANTIGRAVITY_RENDEZVOUS"
RENDEZVOUS_TIMEOUT_S = 1.0
_TRACE_FILE = {"main": "db", "wal": "wal", "shm": "shm", "mirror": "mirror"}


def _trace_unit(path: str) -> str:
    return hashlib.sha256(b"antigravity-trace\0" + os.fsencode(path)).hexdigest()[:16]


def _trace_append(target: str, record: dict) -> None:
    line = (json.dumps(record, separators=(",", ":")) + "\n").encode("utf-8")
    try:
        fd = os.open(target, os.O_WRONLY | os.O_APPEND | os.O_CREAT
                     | getattr(os, "O_CLOEXEC", 0), 0o600)
    except OSError:
        return
    try:
        os.write(fd, line)
    except OSError:
        pass
    finally:
        os.close(fd)


def _trace(event: str, role: str, unit_path: str) -> None:
    """One descriptor event; a no-op unless the trace variable is set."""
    target = os.environ.get(ENV_DESCRIPTOR_TRACE)
    if not target:
        return
    _trace_append(target, {"event": event, "file": _TRACE_FILE.get(role, role),
                           "unit": _trace_unit(unit_path), "t_ns": time.monotonic_ns(),
                           "pid": os.getpid()})


def _rendezvous(main_path: str) -> None:
    """The mid-copy rendezvous; a no-op unless the rendezvous variable is set."""
    directory = os.environ.get(ENV_RENDEZVOUS)
    if not directory:
        return
    _rendezvous_with(directory, main_path)


def _rendezvous_with(directory: str, main_path: str) -> None:
    deadline = time.monotonic() + RENDEZVOUS_TIMEOUT_S
    nonblock = os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0)
    try:
        release = os.open(os.path.join(directory, "release"), os.O_RDONLY | nonblock)
    except OSError:
        _trace("rendezvous_unavailable", "main", main_path)
        return
    try:
        try:
            while os.read(release, 4096):
                pass  # a stale release from an earlier pass
        except BlockingIOError:
            pass
        try:
            signal = os.open(os.path.join(directory, "signal"), os.O_WRONLY | nonblock)
            try:
                os.write(signal, f"{os.getpid()} {time.monotonic_ns()}\n".encode("ascii"))
            finally:
                os.close(signal)
        except OSError:
            _trace("rendezvous_unavailable", "main", main_path)
            return
        _trace("rendezvous_signal", "main", main_path)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                _trace("rendezvous_timeout", "main", main_path)
                return
            ready, _, _ = select.select([release], [], [], remaining)
            if not ready:
                continue
            try:
                data = os.read(release, 4096)
            except BlockingIOError:
                continue
            if data:
                _trace("rendezvous_release", "main", main_path)
                return
            time.sleep(min(0.01, max(remaining, 0)))  # EOF: no writer holds it
    finally:
        os.close(release)


class Unstable(Exception):
    """The input changed or is not coherent; a retry may succeed."""


class Unavailable(Exception):
    """No SHM and the WAL is not positively quiescent (§6.3 step 5)."""


class Unreadable(Exception):
    """A permission or I/O error (``store_unreadable``)."""


# ── endpoint admission (§6.3 step 5) ──────────────────────────────────────

def wal_checksum(data: bytes, s0: int, s1: int, big_endian: bool) -> "tuple[int, int]":
    words = struct.unpack((">" if big_endian else "<") + "%dI" % (len(data) // 4), data)
    for index in range(0, len(words), 2):
        s0 = (s0 + words[index] + s1) & _U32
        s1 = (s1 + words[index + 1] + s0) & _U32
    return s0, s1


@dataclasses.dataclass(frozen=True)
class IndexHeader:
    max_frame: int
    page_count: int
    page_size: int
    frame_checksum: "tuple[int, int]"
    salt: bytes


def parse_index_header(raw: bytes, *, byteorder: str = sys.byteorder) -> IndexHeader:
    """The wal-index header at the start of the SHM, in native byte order:
    two identical 48-byte copies, ``isInit``, version 3007000 and a valid
    checksum.  Any failure is ``Unstable`` with no WAL-only fallback."""
    if len(raw) < 2 * WAL_INDEX_HEADER_BYTES:
        raise Unstable("short wal-index")
    first, second = raw[:48], raw[48:96]
    if first != second:
        raise Unstable("wal-index header copies differ")
    order = "<" if byteorder == "little" else ">"
    version = struct.unpack(order + "I", first[:4])[0]
    is_init = first[12]
    size = struct.unpack(order + "H", first[14:16])[0]
    max_frame, page_count = struct.unpack(order + "II", first[16:24])
    frame_checksum = struct.unpack(order + "II", first[24:32])
    stored = struct.unpack(order + "II", first[40:48])
    if is_init != 1 or version != WAL_INDEX_VERSION:
        raise Unstable("wal-index uninitialized or version")
    if wal_checksum(first[:40], 0, 0, order == ">") != stored:
        raise Unstable("wal-index header checksum")
    page_size = (size & 0xFF00) | ((size & 0x0001) << 16)
    return IndexHeader(max_frame, page_count, page_size, frame_checksum, bytes(first[32:40]))


@dataclasses.dataclass(frozen=True)
class WalHeader:
    big_endian: bool
    page_size: int
    salt: bytes
    checksum: "tuple[int, int]"


def parse_wal_header(raw: bytes) -> WalHeader:
    if len(raw) < WAL_HEADER_BYTES:
        raise Unstable("short WAL header")
    magic, version, page_size = struct.unpack(">III", raw[:12])
    if magic not in (WAL_MAGIC_LE, WAL_MAGIC_BE) or version != WAL_FORMAT_VERSION:
        raise Unstable("WAL magic or version")
    big_endian = magic == WAL_MAGIC_BE
    checksum = wal_checksum(raw[:24], 0, 0, big_endian)
    if checksum != struct.unpack(">II", raw[24:32]):
        raise Unstable("WAL header checksum")
    if page_size < 512 or page_size > 65536 or page_size & (page_size - 1):
        raise Unstable("WAL page size")
    return WalHeader(big_endian, page_size, bytes(raw[16:24]), checksum)


def main_page_size(main_header: bytes) -> "int | None":
    """Bytes 16-17 of the main DB header (1 means 65536); ``None`` for an
    empty main file."""
    if len(main_header) < 18:
        return None
    raw = struct.unpack(">H", main_header[16:18])[0]
    return 65536 if raw == 1 else raw


def _check_geometry(wal: WalHeader, main_header: bytes, main_size: int,
                    index_page_size: "int | None") -> None:
    if index_page_size is not None and index_page_size != wal.page_size:
        raise Unstable("WAL and wal-index page sizes differ")
    if main_size:
        if main_page_size(main_header) != wal.page_size:
            raise Unstable("WAL and main DB page sizes differ")
        if main_size % wal.page_size:
            raise Unstable("main DB size is not a multiple of the page size")


def endpoint_published(index: IndexHeader) -> dict:
    return {"kind": "published", "mx_frame": index.max_frame,
            "n_page": index.page_count,
            "frame_checksum": list(index.frame_checksum),
            "salt": index.salt.hex()}


def scan_index_frames(read, wal: WalHeader, index: IndexHeader) -> None:
    """Frames 1..mxFrame carry the header salts and form a valid cumulative
    checksum chain; frame mxFrame commits with the index's nPage and its
    running checksum equals the index's aFrameCksum.  ``read(size, offset)``
    is a pread over the WAL (producer or copy)."""
    if wal.salt != index.salt:
        raise Unstable("WAL salts differ from the wal-index")
    frame_size = FRAME_HEADER_BYTES + wal.page_size
    checksum = wal.checksum
    commit = 0
    for number in range(1, index.max_frame + 1):
        frame = read(frame_size, WAL_HEADER_BYTES + (number - 1) * frame_size)
        if len(frame) != frame_size:
            raise Unstable("WAL shorter than mxFrame")
        if frame[8:16] != wal.salt:
            raise Unstable(f"frame {number} salt")
        checksum = wal_checksum(frame[:8], *checksum, wal.big_endian)
        checksum = wal_checksum(frame[24:], *checksum, wal.big_endian)
        if checksum != struct.unpack(">II", frame[16:24]):
            raise Unstable(f"frame {number} checksum")
        commit = struct.unpack(">I", frame[4:8])[0]
    if not commit or commit != index.page_count or checksum != index.frame_checksum:
        raise Unstable("the frame at mxFrame is not the index's commit")


def scan_quiescent_frames(read, wal_size: int, wal: WalHeader) -> "dict":
    """The endpoint of a WAL with no SHM: the last valid commit frame, which
    must be followed by no frame (complete or torn) carrying the header
    salts.  Returns a ``published`` endpoint, or ``main_only`` when no frame
    ever committed."""
    frame_size = FRAME_HEADER_BYTES + wal.page_size
    checksum = wal.checksum
    last = None  # (frame number, commit size, checksum)
    number = 0
    offset = WAL_HEADER_BYTES
    while offset + frame_size <= wal_size:
        frame = read(frame_size, offset)
        if len(frame) != frame_size or frame[8:16] != wal.salt:
            break
        running = wal_checksum(frame[:8], *checksum, wal.big_endian)
        running = wal_checksum(frame[24:], *running, wal.big_endian)
        if running != struct.unpack(">II", frame[16:24]):
            break
        checksum = running
        number += 1
        commit = struct.unpack(">I", frame[4:8])[0]
        if commit:
            last = (number, commit, checksum)
        offset += frame_size
    after = WAL_HEADER_BYTES + (last[0] if last else 0) * frame_size
    while after + 16 <= wal_size:
        header = read(16, after)
        if len(header) == 16 and header[8:16] == wal.salt:
            raise Unavailable("a frame with the header salts follows the last commit")
        after += frame_size
    if last is None:
        return {"kind": "main_only"}
    return {"kind": "published", "mx_frame": last[0], "n_page": last[1],
            "frame_checksum": list(last[2]), "salt": wal.salt.hex()}


def scan_tail(read, wal_size: int, wal: WalHeader, *, after: int,
              checksum: "tuple[int, int]") -> str:
    """``ambiguous`` when a frame beyond frame ``after`` commits: it carries
    the header salts, continues the cumulative ``checksum`` and has a nonzero
    commit field (#1146 S3 §6.2).  Frames of an open transaction are passed
    over; the first invalid frame ends the scan."""
    frame_size = FRAME_HEADER_BYTES + wal.page_size
    offset = WAL_HEADER_BYTES + after * frame_size
    while offset + frame_size <= wal_size:
        frame = read(frame_size, offset)
        if len(frame) != frame_size or frame[8:16] != wal.salt:
            break
        checksum = wal_checksum(frame[:8], *checksum, wal.big_endian)
        checksum = wal_checksum(frame[24:], *checksum, wal.big_endian)
        if checksum != struct.unpack(">II", frame[16:24]):
            break
        if struct.unpack(">I", frame[4:8])[0]:
            return TAIL_AMBIGUOUS
        offset += frame_size
    return TAIL_CLEAR


def _restarted(index: IndexHeader, wal: WalHeader) -> bool:
    """Whether the WAL file still holds the generation before the index's: a
    restart advances the first salt by one in the index alone, and the file's
    header follows with the next write.  Its frames are checkpointed."""
    return (int.from_bytes(wal.salt[:4], "big") + 1) & _U32 == int.from_bytes(
        index.salt[:4], "big")


# ── the stable probe (§6.3 step 3) ────────────────────────────────────────

def _file_ident(st) -> "tuple[int, int, int, int, int]":
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _os_error(exc: OSError, what: str) -> Exception:
    if exc.errno in _UNREADABLE_ERRNOS:
        return Unreadable(f"{what}: {errno.errorcode.get(exc.errno, exc.errno)}")
    return Unstable(f"{what}: {errno.errorcode.get(exc.errno, exc.errno)}")


def _lstat(path: str, role: str):
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise _os_error(exc, f"lstat {role}") from exc
    if not stat.S_ISREG(st.st_mode):
        raise Unstable(f"{role} is not a regular file")
    return st


def _pread_all(fd: int, size: int, offset: int) -> bytes:
    chunks = []
    while size > 0:
        try:
            data = os.pread(fd, min(size, _CHUNK), offset)
        except OSError as exc:
            raise _os_error(exc, "pread") from exc
        if not data:
            break
        chunks.append(data)
        size -= len(data)
        offset += len(data)
    return b"".join(chunks)


@dataclasses.dataclass
class Reading:
    present: bool
    ident: "tuple | None"
    header: bytes


class OpenedStore:
    """One probe pass over a DB unit's main file, WAL and SHM.

    ``open()`` runs steps (a)-(c): lstat by path, open each present file
    ``O_RDONLY | O_NOFOLLOW | O_CLOEXEC`` and match descriptor to path
    identity, then pread the headers.  ``reread()`` is step (e)."""

    ROLES = ("main", "wal", "shm")

    def __init__(self, paths: "dict[str, str]", *, clock_ns=time.time_ns):
        self.paths = paths
        self.fds: "dict[str, int]" = {}
        self.first: "dict[str, Reading]" = {}
        self.clock_ns = clock_ns
        self.first_read_ns = 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self) -> None:
        for role, fd in self.fds.items():
            try:
                os.close(fd)
            except OSError:
                pass
            _trace("close", role, self.paths["main"])
        self.fds = {}

    def _read_headers(self) -> "dict[str, Reading]":
        readings = {}
        for role in self.ROLES:
            fd = self.fds.get(role)
            if fd is None:
                readings[role] = Reading(False, None, b"")
                continue
            try:
                st = os.fstat(fd)
            except OSError as exc:
                raise _os_error(exc, f"fstat {role}") from exc
            readings[role] = Reading(True, _file_ident(st),
                                     _pread_all(fd, _HEADER_BYTES[role], 0))
        return readings

    def open(self) -> "OpenedStore":
        self.first_read_ns = self.clock_ns()
        stats = {role: _lstat(self.paths[role], role) for role in self.ROLES}
        if stats["main"] is None:
            raise Unstable("main DB is missing")
        for role, st in stats.items():
            if st is None:
                continue
            try:
                fd = os.open(self.paths[role],
                             os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0))
            except OSError as exc:
                raise _os_error(exc, f"open {role}") from exc
            self.fds[role] = fd
            _trace("open", role, self.paths["main"])
        self.first = self._read_headers()
        for role, st in stats.items():
            if (st is None) != (not self.first[role].present):
                raise Unstable(f"{role} presence changed")
            if st is not None and _file_ident(st) != self.first[role].ident:
                raise Unstable(f"{role} path and descriptor identity differ")
        return self

    def reread(self) -> None:
        for role in self.ROLES:
            st = _lstat(self.paths[role], role)
            if (st is None) != (not self.first[role].present):
                raise Unstable(f"{role} presence changed")
            if st is not None and _file_ident(st) != self.first[role].ident:
                raise Unstable(f"{role} identity changed")
        again = self._read_headers()
        for role in self.ROLES:
            if again[role] != self.first[role]:
                raise Unstable(f"{role} changed between reads")

    def reader(self, role: str):
        fd = self.fds[role]
        return lambda size, offset: _pread_all(fd, size, offset)

    # ── step (d): the header-level endpoint ───────────────────────────────
    def endpoint(self) -> dict:
        main, wal, shm = self.first["main"], self.first["wal"], self.first["shm"]
        main_size = main.ident[2]
        if not wal.present or wal.ident[2] == 0:
            return {"kind": "empty"}
        if shm.present:
            index = parse_index_header(shm.header)
            if index.max_frame == 0:
                return {"kind": "main_only"}
            header = parse_wal_header(wal.header)
            _check_geometry(header, main.header, main_size, index.page_size)
            if header.salt != index.salt:
                raise Unstable("WAL salts differ from the wal-index")
            frame_size = FRAME_HEADER_BYTES + header.page_size
            if WAL_HEADER_BYTES + index.max_frame * frame_size > wal.ident[2]:
                raise Unstable("WAL shorter than mxFrame")
            return endpoint_published(index)
        limit = self.first_read_ns - QUIESCENT_NS
        for reading in (main, wal):
            _dev, _ino, _size, mtime_ns, ctime_ns = reading.ident
            if mtime_ns > limit or ctime_ns > limit:
                raise Unavailable("WAL without SHM is not quiescent")
        header = parse_wal_header(wal.header)
        _check_geometry(header, main.header, main_size, None)
        return scan_quiescent_frames(self.reader("wal"), wal.ident[2], header)

    def tail(self, endpoint: dict) -> str:
        """The unit's ``tail`` after ``endpoint`` in this pass.  Without an
        SHM the endpoint is already the last commit, and a tail behind it
        makes the store unavailable."""
        wal, shm = self.first["wal"], self.first["shm"]
        if endpoint["kind"] not in ("published", "main_only") or not shm.present:
            return TAIL_CLEAR
        index = parse_index_header(shm.header)
        try:
            header = parse_wal_header(wal.header)
        except Unstable:
            return TAIL_CLEAR  # no valid WAL header, so no committed frame
        if index.max_frame == 0:
            if _restarted(index, header):
                return TAIL_CLEAR
            checksum = header.checksum
        else:
            checksum = index.frame_checksum
        return scan_tail(self.reader("wal"), wal.ident[2], header,
                         after=index.max_frame, checksum=checksum)


def fingerprint(first: "dict[str, Reading]", endpoint: dict) -> dict:
    """The source fingerprint (§6.3): main and WAL identity and presence,
    SHM presence, the admitted endpoint and the decoder revision."""
    def file_part(reading: Reading) -> dict:
        if not reading.present:
            return {"present": False}
        dev, ino, size, mtime_ns, ctime_ns = reading.ident
        return {"present": True, "dev": dev, "ino": ino, "size": size,
                "mtime_ns": mtime_ns, "ctime_ns": ctime_ns}

    return {
        "decoder_revision": wire.DECODER_REVISION,
        "main": file_part(first["main"]),
        "wal": file_part(first["wal"]),
        "shm": {"present": first["shm"].present},
        "endpoint": dict(endpoint),
    }


def canonical_fingerprint(fp: dict) -> str:
    """Stable text form of a fingerprint for storage and comparison."""
    return json.dumps(fp, sort_keys=True, separators=(",", ":"))


def unit_paths(unit: dict) -> "dict[str, str]":
    path = unit["path"]
    return {"main": path,
            "wal": unit.get("wal") or path + "-wal",
            "shm": unit.get("shm") or path + "-shm"}


# ── copying and decoding (§6.3 steps 4 and 6) ─────────────────────────────

def _create_scratch_file(path: str) -> int:
    return os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
                   | getattr(os, "O_CLOEXEC", 0), 0o600)


def _copy_prefix(read, size: int, dest: str) -> None:
    fd = _create_scratch_file(dest)
    try:
        offset = 0
        while offset < size:
            data = read(min(_CHUNK, size - offset), offset)
            if not data:
                raise Unstable("source shrank while copying")
            os.write(fd, data)
            offset += len(data)
    finally:
        os.close(fd)


def _remove_copy(db_copy: str) -> None:
    for suffix in ("", "-wal", "-shm", "-journal"):
        try:
            os.unlink(db_copy + suffix)
        except FileNotFoundError:
            pass


def admit_on_copy(db_copy: str, opened_first: "dict[str, Reading]", endpoint: dict) -> dict:
    """Admit the probe's endpoint on the scratch copy and truncate the WAL
    copy to it.  ``empty``/``main_only`` leave no WAL copy."""
    wal_copy = db_copy + "-wal"
    kind = endpoint["kind"]
    if kind in ("empty", "main_only"):
        if os.path.exists(wal_copy):
            os.unlink(wal_copy)
        return endpoint
    fd = os.open(wal_copy, os.O_RDONLY | getattr(os, "O_CLOEXEC", 0))
    try:
        read = lambda size, offset: _pread_all(fd, size, offset)  # noqa: E731
        header = parse_wal_header(read(WAL_HEADER_BYTES, 0))
        if opened_first["shm"].present:
            index = parse_index_header(opened_first["shm"].header)
            scan_index_frames(read, header, index)
            admitted = endpoint_published(index)
        else:
            admitted = scan_quiescent_frames(read, os.fstat(fd).st_size, header)
    finally:
        os.close(fd)
    frame_size = FRAME_HEADER_BYTES + header.page_size
    if admitted != endpoint:
        raise Unstable("the copy's endpoint differs from the probe's")
    if admitted["kind"] == "main_only":
        os.unlink(wal_copy)
        return admitted
    keep = WAL_HEADER_BYTES + admitted["mx_frame"] * frame_size
    with open(wal_copy, "r+b") as handle:
        handle.truncate(keep)
    return admitted


def decode_copy(db_copy: str) -> wire.DecodedStore:
    """Open the admitted copy with SQLite in scratch (SQLite builds its own
    SHM there from the truncated WAL) and decode it."""
    conn = None
    try:
        conn = sqlite3.connect(db_copy, timeout=0, isolation_level=None)
        return wire.decode_store(conn)
    except sqlite3.DatabaseError:
        return wire.DecodedStore(wire.StoreRecognition(wire.STORE_MALFORMED), [], None)
    finally:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass


def _hook(hooks, name, *args) -> None:
    if hooks and name in hooks:
        hooks[name](*args)


def process_db_unit(unit: dict, scratch: str, *, ordinal: int = 0,
                    hooks=None, clock_ns=time.time_ns) -> dict:
    """One DB unit: up to three probe/copy attempts, then decode (§6.3)."""
    paths = unit_paths(unit)
    expected = unit.get("expected_fingerprint")
    db_copy = os.path.join(scratch, f"unit-{ordinal}.db")
    last_fp = None
    for attempt in range(1, COPY_ATTEMPTS + 1):
        _remove_copy(db_copy)
        try:
            with OpenedStore(paths, clock_ns=clock_ns) as opened:
                opened.open()
                try:
                    endpoint = opened.endpoint()
                except Unavailable:
                    opened.reread()
                    last_fp = fingerprint(opened.first, {"kind": "unavailable"})
                    return {"outcome": wire.STORE_ENDPOINT_UNAVAILABLE,
                            "fingerprint": last_fp, "attempts": attempt}
                fp = fingerprint(opened.first, endpoint)
                _hook(hooks, "after_first_read", opened, attempt)
                tail = opened.tail(endpoint)
                if expected is not None and fp == expected:
                    opened.reread()
                    return {"outcome": OUTCOME_UNCHANGED, "fingerprint": fp,
                            "attempts": attempt, "tail": tail}
                _copy_prefix(opened.reader("main"), opened.first["main"].ident[2], db_copy)
                _rendezvous(paths["main"])
                if endpoint["kind"] == "published" or (
                        endpoint["kind"] != "empty" and not opened.first["shm"].present):
                    wal_size = opened.first["wal"].ident[2]
                    if opened.first["shm"].present:
                        frame_size = FRAME_HEADER_BYTES + parse_wal_header(
                            opened.first["wal"].header).page_size
                        wal_size = min(wal_size, WAL_HEADER_BYTES
                                       + endpoint["mx_frame"] * frame_size)
                    _copy_prefix(opened.reader("wal"), wal_size, db_copy + "-wal")
                _hook(hooks, "after_copy", opened, attempt)
                opened.reread()
                first = opened.first
            admitted = admit_on_copy(db_copy, first, endpoint)
            fp = fingerprint(first, admitted)
            decoded = decode_copy(db_copy)
            _remove_copy(db_copy)
            outcome = (OUTCOME_ADMITTED if decoded.recognition.outcome == wire.STORE_RECOGNIZED
                       else decoded.recognition.outcome)
            return {"outcome": outcome, "fingerprint": fp, "attempts": attempt,
                    "tail": tail,
                    "records": [r.to_wire() for r in decoded.records],
                    "meta": decoded.meta.to_wire() if decoded.meta is not None else None}
        except Unstable:
            _remove_copy(db_copy)
            continue
        except Unavailable:
            _remove_copy(db_copy)
            return {"outcome": wire.STORE_ENDPOINT_UNAVAILABLE,
                    "fingerprint": last_fp, "attempts": attempt}
        except Unreadable:
            _remove_copy(db_copy)
            return {"outcome": wire.STORE_UNREADABLE, "attempts": attempt}
    return {"outcome": wire.STORE_UNSTABLE_COPY, "attempts": COPY_ATTEMPTS}


def receipt_probe(unit: dict, *, clock_ns=time.time_ns) -> "dict | None":
    """The completion receipt's ``endpointAtEnd`` fingerprint of one DB unit
    (§6.3 step 8), or ``None`` when its probe is not stable."""
    try:
        with OpenedStore(unit_paths(unit), clock_ns=clock_ns) as opened:
            opened.open()
            endpoint = opened.endpoint()
            opened.reread()
            return fingerprint(opened.first, endpoint)
    except (Unstable, Unavailable, Unreadable):
        return None


# ── the header probe (#1146 S3 §6.2) ──────────────────────────────────────

def endpoint_token(endpoint: dict) -> str:
    """One opaque text per published endpoint, comparable between a sync's
    fingerprint and a later probe."""
    text = json.dumps(endpoint, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:32]


def probe_store(path: str, *, clock_ns=time.time_ns) -> str:
    """The endpoint token of one store from its headers (without an SHM, from
    its WAL's frames), or ``unreadable``."""
    for _attempt in range(COPY_ATTEMPTS):
        try:
            with OpenedStore(unit_paths({"path": path}), clock_ns=clock_ns) as opened:
                opened.open()
                endpoint = opened.endpoint()
                opened.reread()
                return endpoint_token(endpoint)
        except Unstable:
            continue
        except (Unavailable, Unreadable):
            break
    return PROBE_UNREADABLE


# ── mirror units (§6.3 step 7) ────────────────────────────────────────────

def process_mirror_unit(unit: dict) -> dict:
    """Read a planner mirror from its cursor, or from 0 when the cursor's
    identity, size or whole-prefix digest no longer holds."""
    path = unit["path"]
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0))
    except OSError as exc:
        if exc.errno in _UNREADABLE_ERRNOS:
            return {"outcome": wire.STORE_UNREADABLE}
        return {"outcome": wire.STORE_UNSTABLE_COPY}
    _trace("open", "mirror", path)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return {"outcome": wire.STORE_UNSTABLE_COPY}
        size = st.st_size
        cursor = unit.get("cursor")
        digest = hashlib.sha256()
        start, line_number, mode = 0, 0, "full"
        if (isinstance(cursor, dict)
                and cursor.get("dev") == st.st_dev and cursor.get("ino") == st.st_ino
                and isinstance(cursor.get("offset"), int)
                and 0 <= cursor["offset"] <= size):
            prefix = _pread_all(fd, cursor["offset"], 0)
            candidate = hashlib.sha256(prefix)
            if len(prefix) == cursor["offset"] and candidate.hexdigest() == cursor.get("prefix_sha256"):
                start, line_number, mode = cursor["offset"], int(cursor.get("line", 0)), "append"
                digest = candidate
        tail = _pread_all(fd, size - start, start)
        consumed = tail.rfind(b"\n") + 1
        body = tail[:consumed]
        after = os.fstat(fd)
        if (after.st_dev, after.st_ino) != (st.st_dev, st.st_ino):
            return {"outcome": wire.STORE_UNSTABLE_COPY}
        current = _lstat(path, "mirror")
        if current is None or (current.st_dev, current.st_ino) != (st.st_dev, st.st_ino):
            return {"outcome": wire.STORE_UNSTABLE_COPY}
    except Unstable:
        return {"outcome": wire.STORE_UNSTABLE_COPY}
    except (Unreadable, OSError):
        return {"outcome": wire.STORE_UNREADABLE}
    finally:
        os.close(fd)
        _trace("close", "mirror", path)
    if mode == "append" and not body:
        return {"outcome": OUTCOME_UNCHANGED, "cursor": cursor, "records": [],
                "mirror_mode": mode}
    records = []
    for raw in body.split(b"\n")[:-1]:
        line_number += 1
        record = wire.decode_mirror_line(raw, line_number)
        if record is not None:
            records.append(record.to_wire())
    digest.update(body)
    new_cursor = {"dev": st.st_dev, "ino": st.st_ino, "offset": start + consumed,
                  "prefix_sha256": digest.hexdigest(), "line": line_number}
    return {"outcome": OUTCOME_ADMITTED, "cursor": new_cursor, "records": records,
            "mirror_mode": mode}


# ── the child's request loop ──────────────────────────────────────────────

class BadRequest(ValueError):
    pass


def _parse_budget(request: dict) -> float:
    budget = request.get("budget_s", DEFAULT_BUDGET_S)
    if isinstance(budget, bool) or not isinstance(budget, (int, float)) or budget <= 0:
        raise BadRequest("budget_s must be a positive number")
    return float(budget)


def parse_request(raw: bytes) -> dict:
    try:
        request = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise BadRequest("request is not JSON") from exc
    if not isinstance(request, dict):
        raise BadRequest("request is not an object")
    if "probe" in request:
        paths = request["probe"]
        if not isinstance(paths, list) or not all(
                isinstance(p, str) and os.path.isabs(p) for p in paths):
            raise BadRequest("probe must be a list of absolute paths")
        return {"probe": paths, "budget_s": _parse_budget(request)}
    scratch = request.get("scratch")
    if not isinstance(scratch, str) or not os.path.isabs(scratch):
        raise BadRequest("scratch must be an absolute path")
    try:
        st = os.lstat(scratch)
    except OSError as exc:
        raise BadRequest("scratch is not reachable") from exc
    if not stat.S_ISDIR(st.st_mode):
        raise BadRequest("scratch is not a directory")
    budget = _parse_budget(request)
    units = request.get("units")
    if not isinstance(units, list):
        raise BadRequest("units must be a list")
    seen = set()
    for unit in units:
        if not isinstance(unit, dict):
            raise BadRequest("unit is not an object")
        unit_id = unit.get("id")
        if not isinstance(unit_id, str) or not unit_id or unit_id in seen:
            raise BadRequest("unit ids must be unique nonempty strings")
        seen.add(unit_id)
        if unit.get("kind") not in UNIT_KINDS:
            raise BadRequest("unit kind")
        if not isinstance(unit.get("path"), str) or not os.path.isabs(unit["path"]):
            raise BadRequest("unit path must be absolute")
        for key in ("wal", "shm"):
            if unit.get(key) is not None and not isinstance(unit[key], str):
                raise BadRequest(f"unit {key}")
    request["budget_s"] = budget
    return request


def run_request(request: dict, emit, *, hooks=None, clock=time.monotonic) -> int:
    """Process every unit in order within the budget, then the receipt; or,
    for a ``probe`` request, one endpoint token per path."""
    deadline = clock() + request["budget_s"]
    emitted = 0
    if "probe" in request:
        for path in request["probe"]:
            if clock() >= deadline:
                break
            emit({"probed": path, "endpoint": probe_store(path)})
            emitted += 1
        emit({"done": True, "probes": emitted})
        return 0
    for ordinal, unit in enumerate(request["units"]):
        if clock() >= deadline:
            break
        try:
            if unit["kind"] == KIND_DB:
                result = process_db_unit(unit, request["scratch"], ordinal=ordinal, hooks=hooks)
            else:
                result = process_mirror_unit(unit)
        except Exception as exc:  # one unit's failure never ends the run
            result = {"outcome": wire.STORE_NOT_REACHED, "detail": type(exc).__name__}
        emit({"unit": unit["id"], "kind": unit["kind"], **result})
        emitted += 1
    _hook(hooks, "before_receipt")
    receipt = {unit["id"]: receipt_probe(unit)
               for unit in request["units"] if unit["kind"] == KIND_DB}
    emit({"receipt": receipt})
    emit({"done": True, "units": emitted})
    return 0


def _emit_stdout(obj: dict) -> None:
    sys.stdout.write(json.dumps(obj, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def main() -> int:
    try:
        request = parse_request(sys.stdin.buffer.read())
    except BadRequest as exc:
        _emit_stdout({"error": {"code": "bad_request", "detail": str(exc)}})
        return 2
    try:
        return run_request(request, _emit_stdout)
    except Exception as exc:
        _emit_stdout({"error": {"code": "internal", "detail": type(exc).__name__}})
        return 3


# ── the parent side ───────────────────────────────────────────────────────

@dataclasses.dataclass(frozen=True)
class UnitResult:
    """One requested unit after the §6.3 step 8-9 parent rules.

    ``outcome`` is final; ``child_outcome`` is what the child reported
    (``None`` when its line was missing or unusable)."""

    unit_id: str
    kind: str
    outcome: str
    child_outcome: "str | None" = None
    fingerprint: "dict | None" = None
    cursor: "dict | None" = None
    records: "tuple[wire.ObservationRecord, ...]" = ()
    meta: "wire.ConversationMeta | None" = None
    endpoint_at_end: "dict | None" = None
    mirror_mode: "str | None" = None
    attempts: "int | None" = None
    detail: "str | None" = None
    tail: "str | None" = None       # a DB unit's clear | ambiguous


@dataclasses.dataclass(frozen=True)
class ChildResult:
    units: "dict[str, UnitResult]"
    receipt: "dict[str, dict | None] | None"
    done: bool
    returncode: "int | None" = None
    timed_out: bool = False
    error: "dict | None" = None
    stderr_tail: str = ""


def _unit_from_line(obj: dict, unit: dict) -> UnitResult:
    outcome = obj.get("outcome")
    if not isinstance(outcome, str) or obj.get("kind") != unit["kind"]:
        raise ValueError("unit line")
    records = tuple(wire.ObservationRecord.from_wire(r) for r in obj.get("records") or [])
    meta = obj.get("meta")
    fp = obj.get("fingerprint")
    cursor = obj.get("cursor")
    if fp is not None and not isinstance(fp, dict):
        raise ValueError("fingerprint")
    if cursor is not None and not isinstance(cursor, dict):
        raise ValueError("cursor")
    if outcome in EVIDENCE_OUTCOMES and unit["kind"] == KIND_DB and fp is None:
        raise ValueError("an admitted DB unit carries no fingerprint")
    if outcome in EVIDENCE_OUTCOMES and unit["kind"] == KIND_MIRROR and cursor is None:
        raise ValueError("an admitted mirror unit carries no cursor")
    attempts = obj.get("attempts")
    return UnitResult(
        unit_id=unit["id"], kind=unit["kind"], outcome=outcome, child_outcome=outcome,
        fingerprint=fp, cursor=cursor, records=records,
        meta=wire.ConversationMeta.from_wire(meta) if meta is not None else None,
        mirror_mode=obj.get("mirror_mode") if isinstance(obj.get("mirror_mode"), str) else None,
        attempts=attempts if isinstance(attempts, int) else None,
        detail=obj.get("detail") if isinstance(obj.get("detail"), str) else None,
        tail=obj.get("tail") if obj.get("tail") in (TAIL_CLEAR, TAIL_AMBIGUOUS) else None)


def parse_child_output(request: dict, stdout: bytes, *, returncode=None,
                       timed_out=False, stderr: bytes = b"") -> ChildResult:
    """Apply the framing rules (§6.3 step 9) and the receipt (step 8).

    Every complete, parseable line for a requested unit is kept.  A
    truncated last line, a malformed line or a missing unit leaves that unit
    ``not_reached``.  With no receipt line every unit holding evidence is
    ``changed_during_sync``; with one, an admitted or unchanged DB unit
    whose ``endpointAtEnd`` differs from its fingerprint is too.  A missing
    ``done`` after the receipt is accepted."""
    requested = {unit["id"]: unit for unit in request["units"]}
    parsed: "dict[str, UnitResult]" = {}
    receipt = None
    done = False
    error = None
    for raw in stdout.split(b"\n")[:-1]:  # the piece after the last newline is truncated
        try:
            obj = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            continue
        if not isinstance(obj, dict):
            continue
        if "unit" in obj:
            unit = requested.get(obj["unit"]) if isinstance(obj["unit"], str) else None
            if unit is None or obj["unit"] in parsed:
                continue
            try:
                parsed[obj["unit"]] = _unit_from_line(obj, unit)
            except (ValueError, TypeError):
                continue
        elif "receipt" in obj and receipt is None:
            value = obj["receipt"]
            if isinstance(value, dict) and all(
                    isinstance(k, str) and (v is None or isinstance(v, dict))
                    for k, v in value.items()):
                receipt = value
        elif obj.get("done") is True:
            done = True
        elif "error" in obj and isinstance(obj["error"], dict):
            error = obj["error"]
    units = {}
    for unit_id, unit in requested.items():
        result = parsed.get(unit_id)
        if result is None:
            units[unit_id] = UnitResult(unit_id, unit["kind"], wire.STORE_NOT_REACHED)
            continue
        if result.outcome in EVIDENCE_OUTCOMES:
            if receipt is None:
                result = dataclasses.replace(result, outcome=wire.STORE_CHANGED_DURING_SYNC)
            elif unit["kind"] == KIND_DB:
                at_end = receipt.get(unit_id)
                result = dataclasses.replace(result, endpoint_at_end=at_end)
                if at_end != result.fingerprint:
                    result = dataclasses.replace(
                        result, outcome=wire.STORE_CHANGED_DURING_SYNC)
        units[unit_id] = result
    tail = stderr[-2000:].decode("utf-8", "replace")
    return ChildResult(units, receipt, done, returncode, timed_out, error, tail)


def child_argv() -> "list[str]":
    return [sys.executable, "-I", os.path.realpath(__file__)]


class _Child(subprocess.Popen):
    """A child whose own CPU is known once it is reaped: ``wait4`` instead of
    ``waitpid``, because the process-wide child times would add the children
    of every other thread. ``None`` when another path reaped it."""

    cpu_s: "float | None" = None

    def _try_wait(self, wait_flags):
        try:
            pid, status, usage = os.wait4(self.pid, wait_flags)
        except ChildProcessError:
            return self.pid, 0
        if pid == self.pid:
            self.cpu_s = usage.ru_utime + usage.ru_stime
        return pid, status


def _communicate_child(payload: dict, *, timeout_s: float,
                       argv: "list[str] | None", on_start):
    """Run one child on ``payload``; ``(stdout, stderr, returncode, timed
    out)``.  ``on_start`` gets the process as soon as it exists, so a caller
    that is stopping can kill it from another thread; this thread always
    reaps it."""
    data = json.dumps(payload).encode("utf-8")
    # #1001 §4.3: the child writes its scratch into the data folder, so it holds
    # that folder too. Looked up, not imported: the child runs this same file
    # with only the stdlib and the wire decoder on its path.
    gate = sys.modules.get("_lib_data_dir")
    proc = _Child(
        argv or child_argv(), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, close_fds=True,
        pass_fds=gate.held_fds() if gate else ())
    timed_out = False
    try:
        if on_start is not None:
            on_start(proc)
        try:
            out, err = proc.communicate(data, timeout=timeout_s + KILL_GRACE_S)
        except subprocess.TimeoutExpired:
            timed_out = True
            proc.kill()
            out, err = proc.communicate()
    except BaseException:
        proc.kill()
        proc.communicate()
        raise
    return out or b"", err or b"", proc.returncode, timed_out


def run_child(request: dict, *, timeout_s: float = DEFAULT_BUDGET_S,
              argv: "list[str] | None" = None,
              on_start: "Callable[[subprocess.Popen], None] | None" = None
              ) -> ChildResult:
    """Run the snapshot child on ``request``.  ``timeout_s`` is the child's
    wall-time budget; the child is killed at ``timeout_s + KILL_GRACE_S``.
    It holds no lock, so killing it is safe.  The parent never opens a
    producer path: it passes paths and reads the child's framed lines.

    ``argv`` is a test seam only: the pytest write detector refuses a ``-I``
    child it cannot instrument, so tests launch the same file with ``-P``.
    Production always uses ``child_argv()``.  ``on_start`` is
    ``_communicate_child``'s."""
    payload = dict(request)
    payload["budget_s"] = float(timeout_s)
    out, err, returncode, timed_out = _communicate_child(
        payload, timeout_s=timeout_s, argv=argv, on_start=on_start)
    return parse_child_output(payload, out, returncode=returncode,
                              timed_out=timed_out, stderr=err)


def probe_endpoints(paths: "Sequence[str]", *,
                    on_start: "Callable[[subprocess.Popen], None] | None" = None,
                    timeout_s: float = 10.0,
                    argv: "list[str] | None" = None) -> "dict[str, str]":
    """The published endpoint of each store as an opaque token, or
    ``"unreadable"`` (also for a path the child did not reach).  The child
    copies and decodes nothing, so it needs no scratch directory.  ``argv``
    is ``run_child``'s test seam."""
    wanted = list(dict.fromkeys(paths))
    if not wanted:
        return {}
    out, _err, _code, _timed_out = _communicate_child(
        {"probe": wanted, "budget_s": float(timeout_s)}, timeout_s=timeout_s,
        argv=argv, on_start=on_start)
    found = dict.fromkeys(wanted, PROBE_UNREADABLE)
    for raw in out.split(b"\n")[:-1]:
        try:
            obj = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            continue
        path, token = ((obj.get("probed"), obj.get("endpoint"))
                       if isinstance(obj, dict) else (None, None))
        if isinstance(path, str) and path in found and isinstance(token, str):
            found[path] = token
    return found


# ── scratch (§6.3 step 2) ─────────────────────────────────────────────────

def _ensure_private_dir(path: str) -> None:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        os.mkdir(path, 0o700)
        st = os.lstat(path)
    if not stat.S_ISDIR(st.st_mode):
        raise OSError(errno.ENOTDIR, "not a real directory", path)


def make_scratch(app_dir) -> str:
    """Create ``APP_DIR/antigravity-scratch/<pid>-<random>/`` (mode 0700),
    each missing component created after an ``lstat`` check so no component
    can be a symlink leading out of ``APP_DIR``.  Call only after the
    data-directory overlap refusal has passed."""
    app = os.fspath(app_dir)
    st = os.lstat(app)
    if not stat.S_ISDIR(st.st_mode):
        raise OSError(errno.ENOTDIR, "APP_DIR is not a real directory", app)
    parent = os.path.join(app, SCRATCH_DIRNAME)
    _ensure_private_dir(parent)
    path = os.path.join(parent, f"{os.getpid()}-{secrets.token_hex(8)}")
    os.mkdir(path, 0o700)
    return path


def remove_scratch(path) -> None:
    shutil.rmtree(os.fspath(path), ignore_errors=True)


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def sweep_scratch(app_dir) -> int:
    """Remove ``antigravity-scratch/*`` entries whose pid is dead."""
    parent = os.path.join(os.fspath(app_dir), SCRATCH_DIRNAME)
    try:
        st = os.lstat(parent)
    except FileNotFoundError:
        return 0
    if not stat.S_ISDIR(st.st_mode):
        return 0
    removed = 0
    for entry in os.scandir(parent):
        pid_text = entry.name.split("-", 1)[0]
        if not pid_text.isdigit() or entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
            continue
        if not _pid_alive(int(pid_text)):
            shutil.rmtree(entry.path, ignore_errors=True)
            removed += 1
    return removed


if __name__ == "__main__":
    sys.exit(main())
