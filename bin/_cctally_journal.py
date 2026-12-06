"""Journal I/O glue — append surface (spec §4.3).

The pure line codec / identity / segment rules live in ``_lib_journal``; this
module owns the *durable* side: appending a fully-encoded line to the current
month's segment under the leaf flock, with torn-tail repair and fsync
discipline, plus the high-water snapshot and segment listing the single-flight
ingester (Task 4+) consumes.

Lock discipline (spec §4.3 / §5.2 lock-order law):

- ``journal.lock`` is a **leaf** blocking exclusive flock, held for
  microseconds. No other lock, flock, or SQLite transaction is ever acquired
  while it is held — it may therefore be taken from inside any context
  (including under a provider flock) without ordering hazards.
- The appender never reads, seeks, or rewrites the segment beyond the
  bounded torn-tail repair: read the final byte; if it is not ``\\n`` the
  previous appender crashed mid-write, so scan back within a 64 KiB window to
  the last complete line and ``ftruncate`` to it before appending. A crash can
  therefore only ever leave a torn *final* line, which the next append heals.

Path constants (``JOURNAL_DIR``, ``JOURNAL_LOCK_PATH``) are read from
``_cctally_core`` at call time so dev/data-dir redirection and test isolation
apply. Permissions match the hardened DB sidecars: ``0o700`` dir, ``0o600``
segment files.
"""
from __future__ import annotations

import collections
import contextlib
import contextvars
import datetime as dt
import errno
import fcntl
import hashlib
import json
import math
import os
import pathlib
import signal
import sqlite3
import stat
import sys
import time
from array import array
from dataclasses import dataclass, field, replace as _dc_replace

import _cctally_core
import _lib_account_protocol
import _lib_accounts
import _lib_cache_coverage
import _lib_journal
import _lib_journal_router
import _lib_legacy_spool
import _lib_legacy_writer_evidence
import _lib_rebuild_progress
import _lib_record
import _lib_segment_summary
import _lib_selector_state
import _lib_stats_content_revision


# Torn-tail scan window (spec §4.3). A single line must fit inside it — a
# longer line is a hard error by construction, which is what keeps torn-tail
# repair bounded (the previous newline is guaranteed to fall inside the window).
_TAIL_WINDOW = 64 * 1024
_MAX_LINE_BYTES = _TAIL_WINDOW

# Process-local acceleration for the durable Codex-quota dedupe index. The
# compact index is re-derivable from the journal and lets short-lived hook
# processes load ~20-byte natural-key digests instead of rescanning every full
# JSONL segment.
_QUOTA_DEDUP_INDEX_NAME = ".quota-observation-keys"
_QUOTA_DEDUP_DIR: str | None = None
_QUOTA_DEDUP_KEYS: set[str] = set()
_QUOTA_DEDUP_LOADED = False
# #977 C3: the loaded keys file's `(dev, ino, birth, volume, consumed_bytes)`
# (#1080: compared by `_quota_same_file`). Re-statted before every dedupe
# check, so a replaced, removed or shrunk keys file discards the set and
# growth by another process is read incrementally.
_QUOTA_DEDUP_IDENTITY: "tuple | None" = None
# #977 C1: the coverage sidecar every publish by this binary writes. Without
# it (a legacy index, or a crash between the two renames) the index is invalid.
_QUOTA_DEDUP_META_NAME = ".quota-observation-keys.meta"
_QUOTA_DEDUP_META_VERSION = 1
#: One key line: `o:` + 16 hex digits + `\n` (format unchanged, so older
#: binaries keep reading and appending the same file).
_QUOTA_KEY_LINE_BYTES = 19
_QUOTA_INDEX_REBUILD_TMP_PREFIX = _QUOTA_DEDUP_INDEX_NAME + ".rebuild-"
_QUOTA_INDEX_META_TMP_PREFIX = _QUOTA_DEDUP_META_NAME + ".tmp-"
#: #977 C7: the hidden detached worker and its single-flight files.
QUOTA_INDEX_REBUILD_COMMAND = "_quota-index-rebuild"
_QUOTA_INDEX_REBUILD_LOCK_NAME = "quota-index-rebuild.lock"
_QUOTA_INDEX_REBUILD_ADMISSION_NAME = "quota-index-rebuild.admission.lock"
_QUOTA_INDEX_REBUILD_MARKER_NAME = "quota-index-rebuild.requested"
_QUOTA_INDEX_REBUILD_STATE_NAME = "quota-index-rebuild.json"
#: A spawned worker is not re-requested inside this interval; a request after
#: it retries, so a worker that died or failed is replaced (retryable spawn).
_QUOTA_INDEX_REBUILD_RETRY_SECONDS = 60.0
#: Catch-up rounds per attempt before the attempt counts as failed. Hook-rate
#: appends converge in one or two rounds; this only bounds a pathological
#: writer that outruns the scan.
_QUOTA_INDEX_MAX_CATCHUP_ROUNDS = 32
_QUOTA_INDEX_SCAN_CHUNK = 1 << 20
#: Private test seam (T-C2): called with a phase name at the rebuild's
#: barrier points — "captured", "scanned", "catchup", "before_lock",
#: "between_renames". Never set in production.
_QUOTA_INDEX_REBUILD_PHASE_HOOK = None
_HIGH_WATER_UNSET = object()


class JournalError(Exception):
    """A structural journal-append failure (line too long, unrepairable tail)."""


#: A newly completed correction batch whose effect the live index lacks. The
#: commit marker IS the narrowest complete prefix, and convergence is decided by
#: the exact `(rev, status, content_hash, batch_id)` the signal carries.
CORRECTION_KIND_NEWLY_COMPLETED = "newly_completed"

#: A batch whose durable status was `completed` and which a later record
#: tainted. Its recovery coordinate is the END OFFSET OF THAT RECORD, never the
#: batch's earliest commit: a rebuild bounded at the commit excludes the
#: tainting record, faithfully reproduces the completed correction, and meets
#: the same taint on the next tick — signalling forever instead of converging
#: (#496 S5b §3.7).
CORRECTION_KIND_COMPLETED_TO_TAINTED = "completed_to_tainted"


class CorrectionRebuildRequired(JournalError):
    """A completed correction cannot be applied incrementally to a live index.

    The recovery boundary needs more than a message: it must rebuild through
    the exact prefix that triggered the mismatch, then revalidate under
    exclusive ownership.

    `kind` selects WHICH prefix and WHICH revalidation. The two kinds do not
    share a convergence predicate: after a taint withdraws a completed batch the
    post-rebuild winner may be an older candidate that durable selector state
    deliberately does not store, so an exact expected metadata tuple is not
    computable for it.
    """

    def __init__(
        self,
        message,
        *,
        batch_id=None,
        event_id=None,
        high_water=None,
        expected_metadata=None,
        recovery_eligible=False,
        kind=CORRECTION_KIND_NEWLY_COMPLETED,
    ):
        super().__init__(message)
        self.batch_id = batch_id
        self.event_id = event_id
        self.high_water = high_water
        self.expected_metadata = expected_metadata
        self.recovery_eligible = recovery_eligible
        self.kind = kind


class CorrectionRecoveryError(JournalError):
    """Bounded correction recovery could not safely replace the live index."""


class QuotaIndexUnavailable(JournalError):
    """The Codex quota natural-key index is missing, invalid, unreadable or
    unverifiable (#977 C4). Retryable, and raised before any journal byte is
    written: the caller leaves its file offset where it was, defers, and
    requests the detached `_quota-index-rebuild` worker once it has released
    its producer locks."""


class JournalAppendTargetStale(JournalError):
    """The resolved append target is no longer the canonically-last segment.

    Raised when a writer resolved its month segment before taking the leaf lock
    and the journal moved on underneath it (#511, #496 S5b §2.4). Retryable:
    the caller re-resolves and appends again. It is a DISTINCT class precisely
    so `_cctally_cache._append_codex_quota_obs` can re-raise it while still
    swallowing genuine errors — swallowing this one would advance a file offset
    past bytes whose observation was never journaled, and the rollout JSONL
    those bytes came from evaporates.
    """


# --------------------------------------------------------------------------
# leaf lock
# --------------------------------------------------------------------------

def _acquire_leaf_lock() -> int:
    """Open + blocking-EX-flock ``journal.lock``; return the held fd.

    LEAF: the caller must acquire no other lock while this is held."""
    _cctally_core.APP_DIR.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(_cctally_core.JOURNAL_LOCK_PATH), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
    except BaseException:
        os.close(fd)
        raise
    return fd


def _release_leaf_lock(fd: int) -> None:
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


# --------------------------------------------------------------------------
# low-level helpers
# --------------------------------------------------------------------------

def _write_all(fd: int, data: bytes) -> None:
    """Write ``data`` fully, looping on partial writes and EINTR."""
    view = memoryview(data)
    total = 0
    n = len(data)
    while total < n:
        try:
            written = os.write(fd, view[total:])
        except InterruptedError:  # pragma: no cover — PEP 475 retries most EINTR
            continue
        total += written


def _fsync_dir(path) -> None:
    """fsync a directory so a newly-created child entry is durable."""
    dfd = os.open(str(path), os.O_RDONLY)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)


def _repair_torn_tail(fd: int) -> None:
    """Heal a torn final line under the lock (spec §4.3).

    Fast path (spec §4.3): ``pread`` just the file's FINAL byte first. On the
    hot append path the segment is already newline-terminated, so this avoids
    the 64 KiB window read on every single append — the common case is one
    1-byte read, not a 64 KiB read.

    Only when that final byte is not ``\\n`` did the previous appender crash
    mid-write: read the final ≤64 KiB window and ``ftruncate`` back to the last
    complete line. A window with no newline at all means either an empty file
    with a single incomplete first line (truncate to 0) or — if the window is a
    full 64 KiB — a line longer than the scan window, which is a hard error."""
    size = os.fstat(fd).st_size
    if size == 0:
        return
    if os.pread(fd, 1, size - 1) == b"\n":
        return
    window = min(size, _TAIL_WINDOW)
    chunk_start = size - window
    chunk = os.pread(fd, window, chunk_start)
    valid = _lib_journal.valid_tail_offset(chunk, chunk_start)
    if valid <= chunk_start and chunk_start > 0:
        raise JournalError(
            "torn journal tail exceeds the 64 KiB scan window "
            "(a single line must fit the window, spec §4.3)")
    os.ftruncate(fd, valid)


# --------------------------------------------------------------------------
# public append surface
# --------------------------------------------------------------------------

# NOTE: `_is_codex_quota_obs` is defined ONCE, further down beside
# `_QUOTA_OBS_KIND`. A duplicate definition used to sit here and was shadowed by
# that one at import time, so it was dead code an edit here would silently not
# reach (#496 S4). Do not reintroduce a second definition.


def _codex_quota_natural_key(record: dict) -> str | None:
    """Digest the cache table's stable UNIQUE key for one quota observation."""
    if not _is_codex_quota_obs(record):
        return None
    payload = record.get("payload") or {}
    source = payload.get("source")
    source_path = payload.get("source_path")
    line_offset = payload.get("line_offset")
    logical_limit_key = payload.get("logical_limit_key")
    if (
        not isinstance(source, str)
        or not isinstance(source_path, str)
        or not isinstance(line_offset, int)
        or not isinstance(logical_limit_key, str)
    ):
        return None
    return _lib_journal.content_id({
        "t": "quota-natural-key",
        "payload": {
            "source": source,
            "source_path": source_path,
            "line_offset": line_offset,
            "logical_limit_key": logical_limit_key,
        },
    })


def _reset_quota_dedup_state(dir_key: "str | None") -> None:
    """Forget the process-local key set (C3). ``dir_key`` stays recorded, so a
    set discarded mid-process is re-validated under the leaf lock rather than
    rebuilt inline by the next unbudgeted append (C6)."""
    global _QUOTA_DEDUP_DIR, _QUOTA_DEDUP_LOADED, _QUOTA_DEDUP_IDENTITY
    _QUOTA_DEDUP_DIR = dir_key
    _QUOTA_DEDUP_KEYS.clear()
    _QUOTA_DEDUP_LOADED = False
    _QUOTA_DEDUP_IDENTITY = None


def _quota_key_lines(data: bytes) -> "list[str] | None":
    """Decode whole key lines; ``None`` when any line is not a key."""
    try:
        text = data.decode("ascii")
    except UnicodeError:
        return None
    keys = text.split("\n")
    if keys and keys[-1] == "":
        keys.pop()
    if any(not item.startswith("o:") or len(item) != 18 for item in keys):
        return None
    return keys


# #1080 — the quota index's file identity `(dev, ino, birth, volume)`.
#
# A file is the recorded one iff its inode is equal; not (both births known
# and different); and, when both volume UUIDs are known, the volumes are equal
# (the device is ignored), otherwise the devices are equal. A remount that
# only renumbers the device keeps the volume UUID, so it no longer invalidates
# a valid index; another volume — beside the original, or alone and reusing
# the recorded device number — has another UUID. The device stays the volume
# identity where no UUID is known (Linux, a legacy sidecar, an error). This is
# deliberately NOT `source_identity_replaced`'s inode-only rule: a false
# acceptance here would suppress a durable quota observation.

#: A test sets it, as `_lib_clone_copy._PLATFORM` is set.
_QUOTA_PLATFORM = sys.platform
_QUOTA_ZERO_VOLUME = "00000000-0000-0000-0000-000000000000"
#: `getattrlist` attribute list: ATTR_BIT_MAP_COUNT, ATTR_VOL_INFO|ATTR_VOL_UUID.
_QUOTA_ATTR_BIT_MAP_COUNT = 5
_QUOTA_ATTR_VOL_INFO_UUID = 0x80000000 | 0x00040000
_QUOTA_VOLUME_REPLY_BYTES = 64
#: The reply: a uint32 length, then the 16-byte volume UUID.
_QUOTA_VOLUME_REPLY_MIN = 20
_QUOTA_LIBC_UNBOUND = object()
_QUOTA_LIBC_BINDING = _QUOTA_LIBC_UNBOUND


def _quota_stat(path):
    """The quota index's only path stat (a test seam)."""
    return os.stat(path)


def _quota_fstat(fd):
    """The quota index's only descriptor stat (a test seam)."""
    return os.fstat(fd)


class _QuotaVolumeBinding:
    __slots__ = ("attrlist", "getattrlist", "fgetattrlist")

    def __init__(self, attrlist, getattrlist, fgetattrlist):
        self.attrlist = attrlist
        self.getattrlist = getattrlist
        self.fgetattrlist = fgetattrlist


def _quota_libc():
    """The Darwin `getattrlist`/`fgetattrlist` binding, or ``None``.

    Bound once per process, lazily, from the LP64 prototypes
    ``int getattrlist(const char*, void*, void*, size_t, unsigned int)`` and
    ``int fgetattrlist(int, void*, void*, size_t, unsigned int)``; a failure to
    bind is cached too, so every later lookup reports no volume.
    """
    global _QUOTA_LIBC_BINDING
    if _QUOTA_LIBC_BINDING is not _QUOTA_LIBC_UNBOUND:
        return _QUOTA_LIBC_BINDING
    binding = None
    try:
        import ctypes

        class _AttrList(ctypes.Structure):
            _fields_ = [
                ("bitmapcount", ctypes.c_ushort),
                ("reserved", ctypes.c_uint16),
                ("commonattr", ctypes.c_uint32),
                ("volattr", ctypes.c_uint32),
                ("dirattr", ctypes.c_uint32),
                ("fileattr", ctypes.c_uint32),
                ("forkattr", ctypes.c_uint32),
            ]

        libc = ctypes.CDLL(None, use_errno=True)
        getattrlist = libc.getattrlist
        getattrlist.argtypes = [
            ctypes.c_char_p, ctypes.POINTER(_AttrList), ctypes.c_void_p,
            ctypes.c_size_t, ctypes.c_uint]
        getattrlist.restype = ctypes.c_int
        fgetattrlist = libc.fgetattrlist
        fgetattrlist.argtypes = [
            ctypes.c_int, ctypes.POINTER(_AttrList), ctypes.c_void_p,
            ctypes.c_size_t, ctypes.c_uint]
        fgetattrlist.restype = ctypes.c_int
        attrlist = _AttrList()
        attrlist.bitmapcount = _QUOTA_ATTR_BIT_MAP_COUNT
        attrlist.volattr = _QUOTA_ATTR_VOL_INFO_UUID
        binding = _QuotaVolumeBinding(attrlist, getattrlist, fgetattrlist)
    except (OSError, AttributeError, ImportError):
        binding = None
    _QUOTA_LIBC_BINDING = binding
    return binding


def _quota_volume_of(target):
    """The volume UUID (lowercase canonical) holding ``target``, or ``None``.

    ``target`` is a path or an open descriptor (an ``int`` that is not a
    ``bool``); a path is followed through symlinks, as ``os.stat`` follows it.
    ``None`` off Darwin (the binding is never touched there), when the binding
    is unavailable, on a non-zero return, a reply length outside
    ``20..64`` (a short buffer returns 0 with a truncated length) or the
    all-zero UUID. Never raises.
    """
    if _QUOTA_PLATFORM != "darwin":
        return None
    try:
        binding = _quota_libc()
        if binding is None:
            return None
        import ctypes
        import uuid
        buf = ctypes.create_string_buffer(_QUOTA_VOLUME_REPLY_BYTES)
        if isinstance(target, int) and not isinstance(target, bool):
            rc = binding.fgetattrlist(target, binding.attrlist, buf, len(buf), 0)
        else:
            rc = binding.getattrlist(
                os.fsencode(target), binding.attrlist, buf, len(buf), 0)
        if rc != 0:
            return None
        reply = buf.raw
        length = int.from_bytes(reply[:4], sys.byteorder)
        if not _QUOTA_VOLUME_REPLY_MIN <= length <= len(reply):
            return None
        volume = str(uuid.UUID(bytes=reply[4:20]))
    except Exception:
        return None
    return None if volume == _QUOTA_ZERO_VOLUME else volume


def _usable_quota_birth(value) -> bool:
    """A birth time: a bool-free ``int`` in ``(0, 2**53]`` or a finite float
    above 0. Integers never reach ``math.isfinite`` (``10**400`` raises)."""
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return 0 < value <= 2**53
    if isinstance(value, float):
        return math.isfinite(value) and value > 0
    return False


def _canonical_quota_volume(value) -> bool:
    """A lowercase canonical UUID string other than the all-zero one."""
    if not isinstance(value, str) or value == _QUOTA_ZERO_VOLUME:
        return False
    import uuid
    try:
        return str(uuid.UUID(value)) == value
    except ValueError:
        return False


def _quota_birth_of(st):
    birth = getattr(st, "st_birthtime", None)
    return birth if _usable_quota_birth(birth) else None


def _quota_identity(path=None, fd=None):
    """``(st, (dev, ino, birth, volume))`` from ONE stat of ``path`` or ``fd``
    and the volume of that same path or descriptor."""
    if fd is not None:
        st = _quota_fstat(fd)
        volume = _quota_volume_of(fd)
    else:
        st = _quota_stat(path)
        volume = _quota_volume_of(path)
    return st, (st.st_dev, st.st_ino, _quota_birth_of(st), volume)


def _quota_same_file(recorded, st, volume) -> bool:
    """Whether ``st`` (with current ``volume``) is the ``recorded``
    ``(dev, ino, birth, volume)`` file, by the #1080 rule above. Births and
    volumes compare exactly (a stored birth is the float's JSON round trip)."""
    dev, ino, birth, recorded_volume = recorded
    if st.st_ino != ino:
        return False
    current_birth = _quota_birth_of(st)
    if (_usable_quota_birth(birth) and current_birth is not None
            and current_birth != birth):
        return False
    if recorded_volume is not None and volume is not None:
        return recorded_volume == volume
    return st.st_dev == dev


def _quota_recorded_identity(holder, prefix=""):
    """The ``(dev, ino, birth, volume)`` a sidecar entry records; an absent
    optional field is ``None``."""
    return (holder[prefix + "dev"], holder[prefix + "ino"],
            holder.get(prefix + "birth"), holder.get(prefix + "volume"))


def _quota_identity_fields(identity, prefix=""):
    """The sidecar fields for ``identity``; birth and volume only when known."""
    dev, ino, birth, volume = identity
    fields = {prefix + "dev": dev, prefix + "ino": ino}
    if birth is not None:
        fields[prefix + "birth"] = birth
    if volume is not None:
        fields[prefix + "volume"] = volume
    return fields


def _quota_optional_identity_ok(holder, prefix="") -> bool:
    """A present birth or volume must be usable (#1080 §5.2)."""
    if prefix + "birth" in holder and not _usable_quota_birth(
            holder[prefix + "birth"]):
        return False
    if prefix + "volume" in holder and not _canonical_quota_volume(
            holder[prefix + "volume"]):
        return False
    return True


def _nonnegative_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _read_quota_index_meta(journal_dir) -> "dict | None":
    """The parsed coverage sidecar, or ``None`` when absent or not v1."""
    try:
        meta = json.loads(
            (journal_dir / _QUOTA_DEDUP_META_NAME).read_bytes().decode("utf-8"))
    except (OSError, UnicodeError, ValueError):
        return None
    if not isinstance(meta, dict) or meta.get("v") != _QUOTA_DEDUP_META_VERSION:
        return None
    for name in ("index_dev", "index_ino", "index_bytes", "key_count"):
        if not _nonnegative_int(meta.get(name)):
            return None
    if meta["index_bytes"] != meta["key_count"] * _QUOTA_KEY_LINE_BYTES:
        return None
    if not _quota_optional_identity_ok(meta, "index_"):
        return None
    coverage = meta.get("coverage")
    if not isinstance(coverage, list):
        return None
    seen = set()
    for entry in coverage:
        if not isinstance(entry, dict):
            return None
        segment = entry.get("segment")
        if (not isinstance(segment, str) or segment in seen
                or "/" in segment or not segment.endswith(".jsonl")):
            return None
        if not all(_nonnegative_int(entry.get(k)) for k in ("dev", "ino", "extent")):
            return None
        if not _quota_optional_identity_ok(entry):
            return None
        seen.add(segment)
    return meta


def _quota_index_validation(journal_dir):
    """``(meta, keys_stat, keys_identity)`` when the index is valid by the C1
    rules, else None.

    Valid only when the sidecar parses with a known version; the keys file is
    the file it records (``_quota_same_file``, #1080); the keys file is at
    least ``index_bytes`` long, has grown since only by whole 19-byte lines
    and ends with a newline; every covered segment exists, is the file its
    coverage entry records and holds at least its covered extent; and every
    segment absent from coverage sorts after every covered one. Loading costs
    one read of the sidecar and stats (and volume lookups) of the keys file
    and of each covered segment — never a segment read. ``keys_identity`` is
    the identity that one observation of the keys file returned.
    """
    meta = _read_quota_index_meta(journal_dir)
    if meta is None:
        return None
    keys_path = journal_dir / _QUOTA_DEDUP_INDEX_NAME
    try:
        keys_stat, keys_identity = _quota_identity(path=keys_path)
        if not _quota_same_file(_quota_recorded_identity(meta, "index_"),
                                keys_stat, keys_identity[3]):
            return None
        size = keys_stat.st_size
        if size < meta["index_bytes"]:
            return None
        if (size - meta["index_bytes"]) % _QUOTA_KEY_LINE_BYTES:
            return None
        if size:
            with open(keys_path, "rb") as handle:
                handle.seek(size - 1)
                if handle.read(1) != b"\n":
                    return None
        covered = []
        for entry in meta["coverage"]:
            seg_stat, seg_identity = _quota_identity(
                path=journal_dir / entry["segment"])
            if not _quota_same_file(_quota_recorded_identity(entry),
                                    seg_stat, seg_identity[3]):
                return None
            if seg_stat.st_size < entry["extent"]:
                return None
            covered.append(entry["segment"])
        if covered:
            newest_covered = max(
                _lib_journal.segment_sort_key(name) for name in covered)
            covered_set = set(covered)
            for name in list_segments():
                if name in covered_set:
                    continue
                if _lib_journal.segment_sort_key(name) <= newest_covered:
                    return None
    except OSError:
        return None
    return meta, keys_stat, keys_identity


def quota_index_valid(journal_dir=None) -> bool:
    """Whether the Codex quota natural-key index is valid (#977 C1)."""
    if journal_dir is None:
        journal_dir = _cctally_core.JOURNAL_DIR
    return _quota_index_validation(pathlib.Path(journal_dir)) is not None


def _catch_up_loaded_quota_keys(keys_path) -> bool:
    """Follow the keys file a loaded set came from (C3); False to discard.

    Re-stats the file: a changed identity, a missing file or a size below what
    this process consumed discards the set. Growth is read incrementally —
    only the appended complete lines, including keys other processes appended.
    """
    global _QUOTA_DEDUP_IDENTITY
    if _QUOTA_DEDUP_IDENTITY is None:
        return False
    *recorded, consumed = _QUOTA_DEDUP_IDENTITY
    try:
        fd = os.open(str(keys_path), os.O_RDONLY)
    except OSError:
        return False
    try:
        st, identity = _quota_identity(fd=fd)
        if (not _quota_same_file(tuple(recorded), st, identity[3])
                or st.st_size < consumed):
            return False
        grown = (os.pread(fd, st.st_size - consumed, consumed)
                 if st.st_size > consumed else b"")
    except OSError:
        return False
    finally:
        os.close(fd)
    complete = grown[:grown.rfind(b"\n") + 1]
    if complete:
        keys = _quota_key_lines(complete)
        if keys is None:
            return False
        _QUOTA_DEDUP_KEYS.update(keys)
    # The same file, perhaps renumbered by a remount: follow its identity now.
    _QUOTA_DEDUP_IDENTITY = (*identity, consumed + len(complete))
    return True


def _load_quota_dedup_keys() -> None:
    """Load the quota natural-key index, or raise ``QuotaIndexUnavailable``.

    Caller owns journal.lock. A valid index costs one read of the keys file
    and the sidecar; a set this process already loaded costs a stat plus any
    appended bytes. There is no scan here (#977 C4): an index this process
    cannot prove valid is rebuilt off the hook (``rebuild_quota_index``),
    before any producer lock, never inside the leaf lock. Normal quota appends
    fsync the journal first and this index second; a crash in between can cause
    at most one harmless duplicate on retry, never a skipped durable
    observation.
    """
    global _QUOTA_DEDUP_LOADED, _QUOTA_DEDUP_IDENTITY
    journal_dir = _cctally_core.JOURNAL_DIR
    dir_key = str(journal_dir)
    if _QUOTA_DEDUP_DIR != dir_key:
        _reset_quota_dedup_state(dir_key)
    keys_path = journal_dir / _QUOTA_DEDUP_INDEX_NAME
    if _QUOTA_DEDUP_LOADED:
        if _catch_up_loaded_quota_keys(keys_path):
            return
        _reset_quota_dedup_state(dir_key)

    validation = _quota_index_validation(journal_dir)
    if validation is None:
        raise QuotaIndexUnavailable(
            "the Codex quota natural-key index is missing or invalid")
    meta, _keys_stat, keys_identity = validation
    try:
        fd = os.open(str(keys_path), os.O_RDONLY)
        try:
            st, identity = _quota_identity(fd=fd)
            if not _quota_same_file(keys_identity, st, identity[3]):
                raise QuotaIndexUnavailable(
                    "the Codex quota natural-key index was replaced")
            data = os.pread(fd, st.st_size, 0) if st.st_size else b""
        finally:
            os.close(fd)
    except OSError as exc:
        raise QuotaIndexUnavailable(
            f"the Codex quota natural-key index is unreadable: {exc}") from exc
    complete = data[:data.rfind(b"\n") + 1]
    keys = _quota_key_lines(complete)
    if keys is None or len(complete) < meta["index_bytes"]:
        raise QuotaIndexUnavailable(
            "the Codex quota natural-key index is malformed")
    _QUOTA_DEDUP_KEYS.update(keys)
    _QUOTA_DEDUP_IDENTITY = (*identity, len(complete))
    _QUOTA_DEDUP_LOADED = True


def _quota_dedup_first_use() -> bool:
    """True until this process first loads (or rebuilds) the index for the
    current journal directory. Only then may an unbudgeted append rebuild it
    inline; a set lost mid-process takes the C5 deferral path instead (C6)."""
    return _QUOTA_DEDUP_DIR != str(_cctally_core.JOURNAL_DIR)


#: #977 R6: the most journal bytes a producer-locked first use rebuilds inline
#: (the C7 locked-suffix bound): a fresh store's first sync, never a history.
_QUOTA_PRODUCER_LOCKED_REBUILD_BYTES = 4 * 1024 * 1024


def _journal_segment_bytes() -> int:
    journal_dir = pathlib.Path(_cctally_core.JOURNAL_DIR)
    return sum((journal_dir / name).stat().st_size for name in list_segments())


def ensure_quota_index(*, budgeted: bool, producer_locked: bool = False) -> None:
    """Make sure the quota index is valid before a quota-bearing write (C4/C6).

    ``budgeted`` raises ``QuotaIndexUnavailable`` when it is not; otherwise the
    shared rebuild runs inline. An inline rebuild that fails is not raised: the
    next append under the leaf lock refuses with ``QuotaIndexUnavailable``,
    which every caller already handles as a retryable deferral.

    ``producer_locked`` (the caller holds the cache writer flocks, #977 R6)
    rebuilds inline only over at most ``_QUOTA_PRODUCER_LOCKED_REBUILD_BYTES``
    of journal and only when the rebuild lock is free; otherwise it raises,
    so the caller defers and requests the worker instead of holding both
    flocks for a history-sized scan or a wait on the worker.

    Either way this process has now had its one inline attempt for the
    directory: later unbudgeted appends do not rebuild inline (C6), so an
    unbudgeted sync that called this before its producer locks never rebuilds
    under them, even when this attempt failed.
    """
    # #787 spec 5.1: owner entry, guarded in its own frame.
    if not budgeted:
        _cctally_core.require_capability("MAINTENANCE", entry="ensure_quota_index")
    dir_key = str(_cctally_core.JOURNAL_DIR)
    if _QUOTA_DEDUP_DIR != dir_key:
        _reset_quota_dedup_state(dir_key)
    if quota_index_valid():
        return
    if budgeted:
        raise QuotaIndexUnavailable(
            "the Codex quota natural-key index is missing or invalid")
    if producer_locked:
        try:
            too_large = (_journal_segment_bytes()
                         > _QUOTA_PRODUCER_LOCKED_REBUILD_BYTES)
        except OSError:
            too_large = True
        if too_large:
            raise QuotaIndexUnavailable(
                "the Codex quota natural-key index is missing or invalid and "
                "too large to rebuild under the cache writer flocks")
        if rebuild_quota_index(wait=False) == "busy":
            raise QuotaIndexUnavailable(
                "the Codex quota natural-key index is being rebuilt")
        return
    rebuild_quota_index()


# --------------------------------------------------------------------------
# #977 C7 — bounded quota-index rebuild
# --------------------------------------------------------------------------

class _QuotaSegmentChanged(Exception):
    """A covered segment was replaced, removed or shrunk (C7 step 5)."""


def _quota_index_phase(name: str) -> None:
    hook = _QUOTA_INDEX_REBUILD_PHASE_HOOK
    if hook is not None:
        hook(name)


def _quota_index_rebuild_lock_path() -> pathlib.Path:
    return pathlib.Path(_cctally_core.APP_DIR) / _QUOTA_INDEX_REBUILD_LOCK_NAME


def _quota_index_rebuild_admission_path() -> pathlib.Path:
    return pathlib.Path(_cctally_core.APP_DIR) / _QUOTA_INDEX_REBUILD_ADMISSION_NAME


def _quota_index_rebuild_marker_path() -> pathlib.Path:
    return pathlib.Path(_cctally_core.APP_DIR) / _QUOTA_INDEX_REBUILD_MARKER_NAME


def _quota_index_rebuild_state_path() -> pathlib.Path:
    return pathlib.Path(_cctally_core.APP_DIR) / _QUOTA_INDEX_REBUILD_STATE_NAME


def _scan_quota_keys_range(segment_path, start: int, end: int,
                           identity: tuple) -> "list[str]":
    """Natural keys of the complete lines in ``segment_path[start:end]``.

    ``start`` and ``end`` are complete-line boundaries. The open handle must
    still be the captured ``(dev, ino, birth, volume)`` file
    (``_quota_same_file``), or the segment was replaced (C7 step 5).
    """
    if end <= start:
        return []
    keys = []
    with _open_segment_for_read(segment_path) as handle:
        st, current = _quota_identity(fd=handle.fileno())
        if (not _quota_same_file(tuple(identity), st, current[3])
                or st.st_size < end):
            raise _QuotaSegmentChanged(str(segment_path))
        handle.seek(start)
        remaining = end - start
        carry = b""
        while remaining > 0:
            chunk = handle.read(min(_QUOTA_INDEX_SCAN_CHUNK, remaining))
            if not chunk:
                raise _QuotaSegmentChanged(str(segment_path))
            remaining -= len(chunk)
            lines = (carry + chunk).split(b"\n")
            carry = lines.pop()
            for raw in lines:
                decoded = _lib_journal.decode_line(raw + b"\n")
                if decoded is not None:
                    natural_key = _codex_quota_natural_key(decoded)
                    if natural_key is not None:
                        keys.append(natural_key)
        if carry:
            # `end` is a complete-line boundary, so a remainder means the
            # bytes under it changed: treat it as a replaced segment.
            raise _QuotaSegmentChanged(str(segment_path))
    return keys


def _capture_quota_segments(journal_dir) -> "dict[str, tuple]":
    """``name -> (dev, ino, birth, volume, complete-line extent)`` for every
    segment, each from one observation."""
    out = {}
    for name in list_segments():
        path = journal_dir / name
        st, identity = _quota_identity(path=path)
        out[name] = (*identity, _complete_line_offset(path, st.st_size))
    return out


def _quota_uncovered(journal_dir, coverage, *, complete: bool):
    """Growth past ``coverage``: ``(per-segment targets, uncovered bytes)``.

    Raises ``_QuotaSegmentChanged`` when a covered segment was replaced,
    removed or shrunk below its covered extent. ``complete`` measures to the
    complete-line extent (what a scan may cover); otherwise to the raw size
    (the conservative "remaining suffix" of C7 step 3). Coverage and targets
    are ``(dev, ino, birth, volume, extent)`` and
    ``(dev, ino, birth, volume, start, end)``; a covered segment keeps the
    identity recorded at capture (a remount does not rewrite it).
    """
    targets = {}
    uncovered = 0
    current = list_segments()
    present = set(current)
    for name in coverage:
        if name not in present:
            raise _QuotaSegmentChanged(name)
    for name in current:
        path = journal_dir / name
        try:
            st, observed = _quota_identity(path=path)
        except FileNotFoundError as exc:
            raise _QuotaSegmentChanged(name) from exc
        if name in coverage:
            *identity, extent = coverage[name]
            if (not _quota_same_file(tuple(identity), st, observed[3])
                    or st.st_size < extent):
                raise _QuotaSegmentChanged(name)
        else:
            identity, extent = observed, 0
        end = (_complete_line_offset(path, st.st_size) if complete
               else st.st_size)
        if end < extent:
            raise _QuotaSegmentChanged(name)
        targets[name] = (*identity, extent, end)
        uncovered += end - extent
    return targets, uncovered


def _scan_quota_targets(journal_dir, targets, coverage, written, tmp_fd) -> None:
    """Scan every target range, append NEW keys to the temporary keys file,
    and advance ``coverage``. The caller fsyncs."""
    fresh = []
    for name, (*identity, start, end) in targets.items():
        for natural_key in _scan_quota_keys_range(
                journal_dir / name, start, end, tuple(identity)):
            if natural_key not in written:
                written.add(natural_key)
                fresh.append(natural_key)
        coverage[name] = (*identity, end)
    if fresh:
        _write_all(tmp_fd, "".join(f"{k}\n" for k in fresh).encode("ascii"))


def _remove_stale_quota_index_temps(journal_dir) -> None:
    """Drop temporary files a crashed rebuild left behind. Called holding the
    rebuild lock AND the leaf lock, so neither this binary's rebuild nor an
    older binary's in-lock rebuild can own one at that moment."""
    try:
        names = os.listdir(journal_dir)
    except OSError:
        return
    for name in names:
        if (name.startswith(_QUOTA_INDEX_REBUILD_TMP_PREFIX)
                or name.startswith(_QUOTA_INDEX_META_TMP_PREFIX)
                or name.startswith(_QUOTA_DEDUP_INDEX_NAME + ".tmp-")):
            try:
                os.unlink(journal_dir / name)
            except OSError:
                pass


def _record_quota_index_rebuild_outcome(outcome: str, reason: str = "") -> None:
    """Record the last rebuild outcome (a failure keeps a running count)."""
    path = _quota_index_rebuild_state_path()
    try:
        previous = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(previous, dict):
            previous = {}
    except (OSError, UnicodeError, ValueError):
        previous = {}
    state = {"v": 1, "outcome": outcome, "at": _now_iso()}
    if outcome == "failed":
        state["failures"] = int(previous.get("failures") or 0) + 1
        state["reason"] = reason[:200]
    else:
        state["failures"] = 0
    try:
        pathlib.Path(_cctally_core.APP_DIR).mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.tmp-{os.getpid()}")
        tmp.write_text(json.dumps(state, sort_keys=True), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


def _quota_index_publish(journal_dir, tmp_path, tmp_fd, coverage, written) -> None:
    """C7 step 4's tail, under the leaf lock: sidecar, two renames, dir fsync."""
    global _QUOTA_DEDUP_LOADED, _QUOTA_DEDUP_IDENTITY
    st, identity = _quota_identity(fd=tmp_fd)
    meta = {
        "v": _QUOTA_DEDUP_META_VERSION,
        **_quota_identity_fields(identity, "index_"),
        "index_bytes": st.st_size,
        "key_count": len(written),
        "coverage": [
            {"segment": name, **_quota_identity_fields(tuple(recorded)),
             "extent": extent}
            for name, (*recorded, extent) in sorted(
                coverage.items(),
                key=lambda item: _lib_journal.segment_sort_key(item[0]))
        ],
    }
    meta_tmp = journal_dir / (
        f"{_QUOTA_INDEX_META_TMP_PREFIX}{os.getpid()}-{time.monotonic_ns()}")
    fd = os.open(str(meta_tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        _write_all(fd, json.dumps(meta, sort_keys=True).encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)
    try:
        # Keys first, then the sidecar: a crash between the two leaves a keys
        # file whose identity the old sidecar does not name (fail-safe).
        os.replace(str(tmp_path), str(journal_dir / _QUOTA_DEDUP_INDEX_NAME))
        _quota_index_phase("between_renames")
        os.replace(str(meta_tmp), str(journal_dir / _QUOTA_DEDUP_META_NAME))
    finally:
        try:
            meta_tmp.unlink()
        except FileNotFoundError:
            pass
    _fsync_dir(journal_dir)
    # Adopt the published set: this process now holds exactly the index.
    _reset_quota_dedup_state(str(journal_dir))
    _QUOTA_DEDUP_KEYS.update(written)
    _QUOTA_DEDUP_IDENTITY = (*identity, st.st_size)
    _QUOTA_DEDUP_LOADED = True


def rebuild_quota_index(*, suffix_bound: int = 4 * 1024 * 1024,
                        max_attempts: int = 5, wait: bool = True) -> str:
    """Rebuild the quota natural-key index with a bounded locked section (C7).

    The worker ``_quota-index-rebuild`` and the unbudgeted inline path share
    this implementation, single-flight through the rebuild lock.

    1. Under a short leaf-lock hold, record each segment's
       ``(dev, ino, birth, volume)`` and complete-line extent.
    2. Without the leaf lock, scan those prefixes into a temporary keys file in
       the journal directory and fsync it.
    3. Without the leaf lock, catch up growth (new complete lines, new
       segments), fsyncing at the end of every round, until the remaining
       uncovered suffix is at most ``suffix_bound``.
    4. Under the leaf lock, re-check identities and extents; a suffix over the
       bound releases and returns to step 3. Otherwise scan only that suffix,
       append and fsync its keys (the only dirty bytes — every earlier round
       was fsynced), write and fsync the sidecar, rename the keys file then the
       sidecar, fsync the journal directory.
    5. A replaced or shrunk segment restarts from step 1.

    Steps 4 and 5 each consume one of ``max_attempts``; when they run out the
    failure is recorded, the index stays invalid, and the next request retries.
    Returns ``"published"``, ``"already_valid"`` or ``"failed"``; with
    ``wait=False``, ``"busy"`` (nothing recorded) when another process holds
    the rebuild lock.
    """
    journal_dir = pathlib.Path(_cctally_core.JOURNAL_DIR)
    try:
        pathlib.Path(_cctally_core.APP_DIR).mkdir(parents=True, exist_ok=True)
        rebuild_fd = os.open(
            str(_quota_index_rebuild_lock_path()), os.O_RDWR | os.O_CREAT, 0o600)
    except OSError as exc:
        _record_quota_index_rebuild_outcome("failed", f"rebuild lock: {exc}")
        return "failed"
    try:
        try:
            fcntl.flock(rebuild_fd,
                        fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return "busy"
        except OSError as exc:
            _record_quota_index_rebuild_outcome("failed", f"rebuild lock: {exc}")
            return "failed"
        if quota_index_valid(journal_dir):
            return "already_valid"
        reason = "attempts exhausted"
        try:
            outcome, reason = _rebuild_quota_index_locked(
                journal_dir, suffix_bound, max_attempts)
        except (OSError, JournalError, ValueError) as exc:
            outcome, reason = "failed", f"{type(exc).__name__}: {exc}"
        _record_quota_index_rebuild_outcome(outcome, reason)
        return outcome
    finally:
        try:
            fcntl.flock(rebuild_fd, fcntl.LOCK_UN)
        finally:
            os.close(rebuild_fd)


def _rebuild_quota_index_locked(journal_dir, suffix_bound, max_attempts):
    """The C7 attempts, under the rebuild lock: ``(outcome, reason)``."""
    if not journal_dir.exists():
        journal_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(journal_dir, 0o700)
        except OSError:
            pass
        _fsync_dir(journal_dir.parent)
    attempts = 0
    reason = "attempts exhausted"
    while attempts < max_attempts:
        attempts += 1
        # Step 1.
        lock_fd = _acquire_leaf_lock()
        try:
            _remove_stale_quota_index_temps(journal_dir)
            captured = _capture_quota_segments(journal_dir)
        finally:
            _release_leaf_lock(lock_fd)
        _quota_index_phase("captured")
        tmp_path = journal_dir / (
            f"{_QUOTA_INDEX_REBUILD_TMP_PREFIX}{os.getpid()}-{time.monotonic_ns()}")
        tmp_fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            # Step 2.
            written: set[str] = set()
            #: name -> (dev, ino, birth, volume, extent) (#1080).
            coverage: "dict[str, tuple]" = {}
            try:
                for name, (*identity, extent) in captured.items():
                    written.update(_scan_quota_keys_range(
                        journal_dir / name, 0, extent, tuple(identity)))
                    coverage[name] = (*identity, extent)
            except _QuotaSegmentChanged as exc:
                reason = f"segment changed: {exc}"
                continue
            if written:
                _write_all(tmp_fd, "".join(
                    f"{k}\n" for k in sorted(written)).encode("ascii"))
            os.fsync(tmp_fd)
            _quota_index_phase("scanned")
            restart = False
            while True:
                # Step 3: at least one catch-up round, each fsynced.
                caught_up = False
                try:
                    for _round in range(_QUOTA_INDEX_MAX_CATCHUP_ROUNDS):
                        targets, _ = _quota_uncovered(
                            journal_dir, coverage, complete=True)
                        _scan_quota_targets(
                            journal_dir, targets, coverage, written, tmp_fd)
                        os.fsync(tmp_fd)
                        _quota_index_phase("catchup")
                        _, remaining = _quota_uncovered(
                            journal_dir, coverage, complete=False)
                        if remaining <= suffix_bound:
                            caught_up = True
                            break
                except _QuotaSegmentChanged as exc:
                    reason = f"segment changed: {exc}"
                    restart = True
                    break
                if not caught_up:
                    reason = "catch-up did not converge"
                    restart = True
                    break
                # Step 4.
                _quota_index_phase("before_lock")
                lock_fd = _acquire_leaf_lock()
                try:
                    try:
                        targets, suffix = _quota_uncovered(
                            journal_dir, coverage, complete=True)
                    except _QuotaSegmentChanged as exc:
                        reason = f"segment changed: {exc}"
                        restart = True
                        break
                    if suffix > suffix_bound:
                        reason = "uncovered suffix over the bound under the lock"
                        if attempts >= max_attempts:
                            restart = True
                            break
                        attempts += 1
                        continue
                    try:
                        _scan_quota_targets(
                            journal_dir, targets, coverage, written, tmp_fd)
                    except _QuotaSegmentChanged as exc:
                        reason = f"segment changed: {exc}"
                        restart = True
                        break
                    os.fsync(tmp_fd)
                    _quota_index_publish(
                        journal_dir, tmp_path, tmp_fd, coverage, written)
                    return "published", ""
                finally:
                    _release_leaf_lock(lock_fd)
            if restart:
                continue
        finally:
            os.close(tmp_fd)
            try:
                tmp_path.unlink()
            except FileNotFoundError:
                pass
    return "failed", reason


def request_quota_index_rebuild() -> bool:
    """Ask for the detached ``_quota-index-rebuild`` worker (C5/C7).

    Call only after releasing every producer lock. Single-flight: an admission
    flock serializes requesters, a running worker (its rebuild lock is held)
    is not duplicated, and a request inside ``_QUOTA_INDEX_REBUILD_RETRY_SECONDS``
    of the last spawn is throttled. A failed spawn removes the marker, so the
    next request retries at once. Returns False only when the spawn failed.
    """
    # #787 spec 5.1: owner entry, guarded in its own frame.
    _cctally_core.require_capability("LAUNCH", entry="request_quota_index_rebuild")
    # #862 §1 F2.4(d): a dashboard whose first full build attempt has not
    # exited drops the request before its admission and its marker stamp,
    # like every Codex maintenance requester. Nothing is lost: an invalid
    # index is its own durable debt, which the next unbudgeted sync repairs
    # before its producer locks and every budgeted append re-requests.
    # Process-local (only a dashboard defers), so the cache module is read
    # only when already loaded.
    cache_module = sys.modules.get("_cctally_cache")
    if (cache_module is not None
            and cache_module._codex_maintenance_spawn_deferred()):
        return True
    import _lib_bulk_pass
    if _lib_bulk_pass.capture_active():
        # #1157 §3.3: a `_bulk-pass` child records the launch, before the
        # admission flock and the marker, for the parent to replay.
        _lib_bulk_pass.capture_launch("quota-index-rebuild", {})
        return True
    import _lib_child_admission
    # #1157 §3.5: one high-memory child at a time in a dashboard. A request
    # that cannot be admitted now is dropped unstamped, like the startup
    # deferral above; the invalid index re-requests.
    with _lib_child_admission.launch_slot(
            "quota-index-rebuild",
            coalesce_key=QUOTA_INDEX_REBUILD_COMMAND) as slot:
        if slot is None:
            return True
        return _request_quota_index_rebuild_admitted()


def _request_quota_index_rebuild_admitted() -> bool:
    """`request_quota_index_rebuild` past its deferrals: the admission
    flock, the throttle, the running-worker probe, the marker and the
    spawn."""
    try:
        pathlib.Path(_cctally_core.APP_DIR).mkdir(parents=True, exist_ok=True)
        admission_fd = os.open(
            str(_quota_index_rebuild_admission_path()),
            os.O_WRONLY | os.O_CREAT, 0o600)
    except OSError:
        return False
    try:
        try:
            fcntl.flock(admission_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return True  # another requester is admitting a worker right now
        marker = _quota_index_rebuild_marker_path()
        try:
            age = time.time() - marker.stat().st_mtime
        except FileNotFoundError:
            age = None
        except OSError:
            return False
        if age is not None and 0 <= age < _QUOTA_INDEX_REBUILD_RETRY_SECONDS:
            return True
        try:
            probe = os.open(
                str(_quota_index_rebuild_lock_path()), os.O_RDWR | os.O_CREAT, 0o600)
        except OSError:
            return False
        try:
            try:
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                # A rebuild is running; refresh the throttle, spawn nothing.
                try:
                    marker.touch()
                except OSError:
                    pass
                return True
            fcntl.flock(probe, fcntl.LOCK_UN)
        finally:
            os.close(probe)
        try:
            marker.touch()
        except OSError:
            return False
        from _cctally_update import _spawn_detached
        if _spawn_detached(QUOTA_INDEX_REBUILD_COMMAND):
            return True
        try:
            marker.unlink()
        except OSError:
            pass
        return False
    finally:
        try:
            fcntl.flock(admission_fd, fcntl.LOCK_UN)
        except OSError:
            pass
        os.close(admission_fd)


def cmd_quota_index_rebuild_internal(args) -> int:
    """Hidden ``_quota-index-rebuild`` handler (#977 C7). Always returns 0;
    the outcome is written to hook-tick.log and the rebuild state file."""
    from _cctally_record import (
        _hook_log_error_detail, _hook_log_safe_free_text, _hook_tick_log_line,
        _hook_tick_log_rotate_if_needed,
    )
    started = time.monotonic()
    error = ""
    try:
        outcome = rebuild_quota_index()
    except Exception as exc:  # noqa: BLE001 — a detached worker exits 0
        outcome, error = "error", _hook_log_error_detail(exc)
    safe = _hook_log_safe_free_text(error) if error else ""
    try:
        _hook_tick_log_line(
            f"{_now_iso()} provider=codex op=quota-index-rebuild "
            f"result={outcome} "
            f"dur_ms={max(0, int((time.monotonic() - started) * 1000))}"
            + (f" error={safe}" if safe else ""))
        _hook_tick_log_rotate_if_needed()
    except Exception:  # noqa: BLE001
        pass
    return 0


def _utc_now() -> dt.datetime:
    """The append path's clock, named so both reads are the same call.

    An appender resolves its month segment once before the leaf lock and once
    again after taking it (#511). Reading the clock through one helper keeps the
    two reads identical in everything but time.
    """
    return dt.datetime.now(dt.timezone.utc)


def _observation_segment_month(name: str) -> tuple[int, int] | None:
    """Return a strict ``(year, month)`` for one monthly observation name."""
    prefix = _lib_journal.SEGMENT_PREFIX
    suffix = ".jsonl"
    if not name.startswith(prefix) or not name.endswith(suffix):
        return None
    stamp = name[len(prefix):-len(suffix)]
    if len(stamp) != 7 or stamp[4] != "-":
        return None
    year_text, month_text = stamp.split("-", 1)
    ascii_digits = frozenset("0123456789")
    if (
        any(char not in ascii_digits for char in year_text)
        or any(char not in ascii_digits for char in month_text)
    ):
        return None
    year = int(year_text)
    month = int(month_text)
    if year < 1 or not 1 <= month <= 12:
        return None
    return (year, month)


def _future_segment_refusal(
    journal_dir, seg_name: str, future_name: str, reason: str
) -> JournalAppendTargetStale:
    return JournalAppendTargetStale(
        f"append target {seg_name} is blocked by later segment {future_name} "
        f"in {journal_dir}: {reason}; automatic recovery is limited to empty "
        "regular files. Preserve the future segment and either wait for its "
        "UTC month or merge its records forward, verify `cctally db rebuild "
        "--db stats`, and only then remove it"
    )


def _list_append_target_candidates(journal_dir, seg_name: str) -> list[str]:
    """Canonical-looking entries, including types recovery must reject.

    ``list_segments`` intentionally exposes readable regular segment files to
    journal consumers. Append validation has a stricter responsibility: a
    directory, symlink, or uninspectable path with a canonical-looking future
    name must fail closed instead of disappearing from the recovery decision.
    """
    try:
        names = [
            entry.name
            for entry in journal_dir.iterdir()
            if entry.name.endswith(".jsonl")
            and (
                entry.name.startswith(_lib_journal.BOOTSTRAP_PREFIX)
                or entry.name.startswith(_lib_journal.SEGMENT_PREFIX)
            )
        ]
    except OSError as exc:
        raise JournalAppendTargetStale(
            f"append target {seg_name} cannot inspect journal entries in "
            f"{journal_dir} ({exc}); automatic recovery is limited to "
            "inspectable empty regular files"
        ) from exc
    return sorted(names, key=_lib_journal.segment_sort_key)


def _remove_empty_future_segments(
    journal_dir, seg_name: str, segments: list[str]
) -> list[str]:
    """Remove a restored empty future tail while holding ``journal.lock``.

    The caller has already established that ``seg_name`` is stale. Every later
    segment is inspected before any unlink, so a mixed empty/data-bearing tail
    remains untouched. All supported writers take the same leaf lock; this is
    therefore a complete concurrency boundary for journal mutations.
    """
    target_month = _observation_segment_month(seg_name)
    if target_month is None:
        return segments
    target_key = _lib_journal.segment_sort_key(seg_name)
    later = [
        name
        for name in segments
        if _lib_journal.segment_sort_key(name) > target_key
    ]
    if not later:
        return segments

    removable: list[pathlib.Path] = []
    for name in later:
        month = _observation_segment_month(name)
        path = journal_dir / name
        if month is None or month <= target_month:
            raise _future_segment_refusal(
                journal_dir, seg_name, name, "the segment name is not a later UTC month"
            )
        try:
            metadata = path.lstat()
        except OSError as exc:
            raise _future_segment_refusal(
                journal_dir, seg_name, name, f"the segment cannot be inspected ({exc})"
            ) from exc
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_size != 0:
            detail = (
                f"the segment retains {metadata.st_size} bytes"
                if stat.S_ISREG(metadata.st_mode)
                else "the path is not a regular file"
            )
            raise _future_segment_refusal(
                journal_dir, seg_name, name, detail
            )
        removable.append(path)

    removed = False
    try:
        for path in removable:
            try:
                path.unlink()
                removed = True
            except OSError as exc:
                raise _future_segment_refusal(
                    journal_dir,
                    seg_name,
                    path.name,
                    f"the empty segment cannot be removed ({exc})",
                ) from exc
    finally:
        if removed:
            _fsync_dir(journal_dir)
    return _list_append_target_candidates(journal_dir, seg_name)


#: In-process memo of the verified account-bound cutover: ``(journal dir,
#: segment, op offset, (st_dev, st_ino))``. Steady-state appends check it with
#: one `stat` — never a journal scan or a line read (spec 5.5, C4).
_ACCOUNT_BOUND_CUTOVER_MEMO = None


def account_bound_cutover_enforced() -> bool:
    """False only under the test-harness opt-out
    ``CCTALLY_TEST_NO_ACCOUNT_BOUND_CUTOVER=1``, which low-level journal
    mechanics suites set because they pin the exact bytes, offsets and line
    counts of their own records. The chokepoint itself is covered by
    tests/test_statusline_cutover_f1.py.

    #825/#832 fix round A (review P3-6): the opt-out is honoured only while a
    pytest test is running (`PYTEST_CURRENT_TEST`, which pytest sets for the
    duration of each test and its subprocesses inherit), so the variable alone
    can never switch the fence off in production."""
    return not (os.environ.get("CCTALLY_TEST_NO_ACCOUNT_BOUND_CUTOVER")
                and os.environ.get("PYTEST_CURRENT_TEST"))


def _require_account_bound_cutover(now_utc=None) -> None:
    """Enforce, for a stamped append, that the account-bound cutover op exists
    in this journal, establishing it first when absent (#825/#832 spec 5.5:
    "every append entry point enforces its existence for stamped records").

    Every current mutating producer reaches the journal through
    `append_record`/`append_records`, so this ONE chokepoint covers the
    statusline reducer, `record-usage`, `hook-tick`, `refresh-usage`,
    `record-credit`, the dashboard and the ingest emitters alike. The op is
    appended under `journal.lock` by `ensure_account_bound_cutover` before this
    caller takes the same lock, so it always lands at a smaller coordinate
    than the record. While the one-time journal cutover is still pending the
    boundary cannot be fixed yet; the record is then appended inside what will
    become the historical prefix, which is admitted input either way."""
    global _ACCOUNT_BOUND_CUTOVER_MEMO
    if not account_bound_cutover_enforced():
        return
    journal_dir = _cctally_core.JOURNAL_DIR
    memo = _ACCOUNT_BOUND_CUTOVER_MEMO
    if memo is not None and memo[0] == str(journal_dir):
        try:
            st = os.stat(journal_dir / memo[1])
        except OSError:
            st = None
        if (st is not None and (st.st_dev, st.st_ino) == memo[3]
                and st.st_size > memo[2]):
            return
    try:
        boundary = ensure_account_bound_cutover(now_utc=now_utc)
    except AccountBoundCutoverDeferred:
        return
    # #797/#823/#840 (spec 4.6 B2): the memo names the LAST boundary op —
    # the revision op — so a memo hit proves both fences exist. #1019/#1014
    # (spec 4.7 C2): the revision-3 op, once it exists, is that last op.
    last = (boundary.revision3 if boundary.revision3 is not None
            else boundary.revision if boundary.revision is not None
            else boundary)
    try:
        st = os.stat(journal_dir / last.segment)
    except OSError:
        return
    _ACCOUNT_BOUND_CUTOVER_MEMO = (
        str(journal_dir), last.segment, int(last.end_offset),
        (st.st_dev, st.st_ino))


def _validate_append_target(journal_dir, seg_name: str) -> None:
    """Refuse an append whose target is not the canonically-last segment.

    MUST be called with the leaf lock held: the whole point is that the
    canonical order cannot move between this check and the write. Both
    appenders route through it rather than duplicating the comparison, because
    fixing only one leaves the claimed immutability false for exactly the
    correction and audit group appends the durable selector depends on.

    An EXISTING target must equal the canonically-last segment. An ABSENT
    target must sort last when provisionally added to the segment list, which
    is the ordinary month rollover: the new month's file does not exist yet.

    It refuses rather than redirects. Refusal preserves physical order and lets
    a writer retry against a freshly resolved target, where silently
    redirecting a planned correction group would move it out from under a
    caller that had already reasoned about its placement (#496 S5b §2.4).

    A restored future tail is the one non-transient case (#512). Empty regular
    future segments carry no durable truth, so they are removed and the target
    is revalidated. Any data-bearing, malformed, or non-regular later segment
    still fails closed with the manual recovery boundary in the error.
    """
    segments = _list_append_target_candidates(journal_dir, seg_name)
    if not segments:
        return
    if seg_name == segments[-1]:
        return
    if seg_name not in segments:
        provisional = sorted(
            [*segments, seg_name], key=_lib_journal.segment_sort_key)
        if provisional[-1] == seg_name:
            return
    segments = _remove_empty_future_segments(journal_dir, seg_name, segments)
    if not segments or seg_name == segments[-1]:
        return
    if seg_name not in segments:
        provisional = sorted(
            [*segments, seg_name], key=_lib_journal.segment_sort_key)
        if provisional[-1] == seg_name:
            return
    raise JournalAppendTargetStale(
        f"append target {seg_name} is not the canonically-last segment "
        f"({segments[-1]}) in {journal_dir}; re-resolve and retry"
    )


def _append_quota_dedup_key(natural_key: str) -> None:
    """Journal-first second leg: append+fsync one key to the compact index.

    Never creates the keys file (#977 C0): a file that is gone at this point
    leaves the durable journal record standing and invalidates the
    process-local set, so the next load sees an invalid index and the rebuild
    re-derives the key from the journal. A key written here is consumed by the
    next incremental read only when it landed exactly where this process's
    loaded view ended; otherwise that read picks it up with whatever else grew.
    """
    global _QUOTA_DEDUP_IDENTITY
    index_path = _cctally_core.JOURNAL_DIR / _QUOTA_DEDUP_INDEX_NAME
    try:
        fd = os.open(str(index_path), os.O_WRONLY | os.O_APPEND)
    except FileNotFoundError:
        _reset_quota_dedup_state(str(_cctally_core.JOURNAL_DIR))
        return
    try:
        _write_all(fd, f"{natural_key}\n".encode("ascii"))
        os.fsync(fd)
        st, identity = _quota_identity(fd=fd)
    except BaseException:
        _reset_quota_dedup_state(str(_cctally_core.JOURNAL_DIR))
        raise
    finally:
        os.close(fd)
    _QUOTA_DEDUP_KEYS.add(natural_key)
    if _QUOTA_DEDUP_IDENTITY is not None:
        *recorded, consumed = _QUOTA_DEDUP_IDENTITY
        if (_quota_same_file(tuple(recorded), st, identity[3])
                and st.st_size == consumed + _QUOTA_KEY_LINE_BYTES):
            _QUOTA_DEDUP_IDENTITY = (*identity, st.st_size)


def append_record(
    record: dict,
    *,
    now_utc: dt.datetime | None = None,
    dedupe_codex_quota: bool = False,
    quota_index_policy: str = "unbudgeted",
) -> tuple[str, int] | None:
    """Append one encoded line to the current UTC month's segment.

    Implements spec §4.3 exactly: ``O_RDWR|O_APPEND|O_CREAT`` (0o600) → blocking
    leaf flock → torn-tail repair → loop-write the full line → ``fsync(fd)`` →
    parent-dir fsync on first segment/dir creation → unlock.

    ``now_utc`` selects the segment (defaults to the current UTC time).
    ``dedupe_codex_quota`` skips a retained Codex quota obs whose table natural
    key already exists in any segment; this is the cache-recovery replay path
    and returns ``None`` on a skip. Otherwise returns ``(segment_basename,
    end_offset)`` where ``end_offset`` is the file size just past the appended
    line — the byte position the ingest cursor advances to when it consumes
    this line.

    ``quota_index_policy`` (#977 C4) governs a deduped append whose natural-key
    index this process cannot prove valid. Under ``"budgeted"`` (the hook's
    sync) it raises ``QuotaIndexUnavailable`` before any byte is written; the
    full-scan branch is unreachable. Under ``"unbudgeted"`` a process's FIRST
    deduped append runs the shared rebuild inline before taking the leaf lock;
    a set it loaded and then lost raises instead, so a sync that loses its
    index mid-walk defers and requests the worker (C6). The rebuild never runs
    inside the leaf lock. ``"producer_locked"`` (an unbudgeted sync that holds
    the cache writer flocks, #977 R6) rebuilds inline on first use only over a
    small journal and only when the rebuild lock is free, and otherwise raises
    as ``"budgeted"`` does.

    An explicitly supplied ``now_utc`` is honoured verbatim and NOT validated
    against canonical order: no production caller supplies one, and roughly a
    dozen tests pass a fixed timestamp precisely to pin segment placement. A
    deliberate placement choice is not a stall (#496 S5b §2.4)."""
    explicit_now = now_utc is not None
    if now_utc is None:
        now_utc = _utc_now()
    # #825/#832 spec 5.1: every record the current binary writes carries the
    # writer-generation stamp, prepared by the ONE shared step before encoding.
    record = _lib_journal.prepare_record(record)
    # #825/#832 spec 5.5: a stamped record never precedes the cutover op.
    # Taken BEFORE `journal.lock`, because establishment acquires it itself.
    _require_account_bound_cutover(now_utc if explicit_now else None)
    data = _lib_journal.encode_line(record)
    if len(data) > _MAX_LINE_BYTES:
        raise JournalError(
            f"journal line is {len(data)} bytes, exceeds the "
            f"{_MAX_LINE_BYTES}-byte limit (spec §4.3)")

    journal_dir = _cctally_core.JOURNAL_DIR
    seg_name = _lib_journal.segment_name(now_utc)
    seg_path = journal_dir / seg_name

    dir_created = not journal_dir.exists()
    journal_dir.mkdir(parents=True, exist_ok=True)
    if dir_created:
        try:
            os.chmod(journal_dir, 0o700)
        except OSError:
            pass

    if quota_index_policy not in ("budgeted", "unbudgeted", "producer_locked"):
        raise ValueError(f"unknown quota_index_policy {quota_index_policy!r}")
    if dedupe_codex_quota and _quota_dedup_first_use():
        if quota_index_policy == "unbudgeted":
            ensure_quota_index(budgeted=False)
        elif quota_index_policy == "producer_locked":
            # #977 R6: the caller holds both cache writer flocks. Its pre-lock
            # repair skipped a journal with no segment, but segments may have
            # appeared since (another process's append, or this sync's own
            # earlier records). A rebuild here must neither scan history nor
            # wait on the rebuild lock the worker holds, with every hook's
            # sync waiting behind it; when it would, this raises like a
            # budgeted append and the caller defers and requests the worker.
            ensure_quota_index(budgeted=False, producer_locked=True)

    lock_fd = _acquire_leaf_lock()
    appended = False
    try:
        if dedupe_codex_quota:
            if not _is_codex_quota_obs(record):
                raise ValueError(
                    "dedupe_codex_quota is valid only for Codex quota obs"
                )
            _load_quota_dedup_keys()
            natural_key = _codex_quota_natural_key(record)
            if natural_key is None:
                raise ValueError(
                    "dedupe_codex_quota requires a complete quota natural key"
                )
            if natural_key in _QUOTA_DEDUP_KEYS:
                return None

        # ORDER MATTERS (#496 S5b §2.4). The dedupe no-write return above runs
        # FIRST, because a skipped append writes nothing and so has no target to
        # validate. Re-resolution and validation then run BEFORE the file is
        # opened or torn-tail-repaired, so the repair sequence is untouched.
        if not explicit_now:
            seg_name = _lib_journal.segment_name(_utc_now())
            seg_path = journal_dir / seg_name
            _validate_append_target(journal_dir, seg_name)

        seg_created = not seg_path.exists()
        fd = os.open(str(seg_path), os.O_RDWR | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            if seg_created:
                try:
                    os.fchmod(fd, 0o600)
                except OSError:
                    pass
            _repair_torn_tail(fd)
            _write_all(fd, data)
            os.fsync(fd)
            end_offset = os.fstat(fd).st_size
            appended = True
        finally:
            os.close(fd)
        # Durably record new directory entries (spec §4.3: fsync the parent
        # directory on first creation of a segment or the journal dir) BEFORE
        # the index key (#977 C0): a key durable ahead of its segment's
        # directory entry would make every retry skip an observation a power
        # loss had erased.
        if seg_created:
            _fsync_dir(journal_dir)
        if dir_created:
            _fsync_dir(journal_dir.parent)
        if dedupe_codex_quota:
            _append_quota_dedup_key(natural_key)
        return (seg_name, end_offset)
    finally:
        _release_leaf_lock(lock_fd)
        # #825/#832 spec 4.3 revision 2: journal growth wakes deferred
        # statusline work only while a frontier conflict is pending, and the
        # dispatch is deferred past any lock the caller holds.
        if appended:
            try:
                import _cctally_statusline
                _cctally_statusline.post_wake("append")
            except Exception:
                pass


def append_records(
    records: list[dict],
    *,
    now_utc: dt.datetime | None = None,
    expected_high_water=_HIGH_WATER_UNSET,
    line_hook=None,
) -> tuple[str, int]:
    """Append one ordered record group under a single leaf-lock hold.

    The group is not transactionally atomic across a power loss: a crash can
    leave complete prefix lines plus one torn final line, exactly like the
    single-record appender. It *is* non-interleavable with other appenders, so a
    correction batch remains physically ordered. ``expected_high_water`` is
    checked while holding the same leaf lock that performs the append, closing
    the plan/revalidate/append race.

    That check is NOT a substitute for target validation: it proves nothing
    about canonical order when ``expected_high_water`` is unset, which is the
    default. A defaulted ``now_utc`` is therefore re-resolved and validated
    under the same lock, exactly as in ``append_record`` (#511, #496 S5b §2.4).
    """
    if not isinstance(records, list) or not records:
        raise ValueError("journal record group must be a non-empty list")
    explicit_now = now_utc is not None
    if now_utc is None:
        now_utc = _utc_now()
    # #825/#832 spec 5.5: see append_record. A caller-pinned high water is
    # checked after this, so an establishment here surfaces as that caller's
    # own drift refusal rather than being silently absorbed.
    _require_account_bound_cutover(now_utc if explicit_now else None)
    encoded = []
    for record in records:
        data = _lib_journal.encode_line(_lib_journal.prepare_record(record))
        if len(data) > _MAX_LINE_BYTES:
            raise JournalError(
                f"journal line is {len(data)} bytes, exceeds the "
                f"{_MAX_LINE_BYTES}-byte limit (spec §4.3)"
            )
        encoded.append(data)

    journal_dir = _cctally_core.JOURNAL_DIR
    seg_name = _lib_journal.segment_name(now_utc)
    seg_path = journal_dir / seg_name
    dir_created = not journal_dir.exists()
    journal_dir.mkdir(parents=True, exist_ok=True)
    if dir_created:
        try:
            os.chmod(journal_dir, 0o700)
        except OSError:
            pass

    lock_fd = _acquire_leaf_lock()
    appended = False
    try:
        segments = list_segments()
        actual_high_water = None
        if segments:
            latest = segments[-1]
            actual_high_water = (
                latest,
                os.stat(journal_dir / latest).st_size,
            )
        if (
            expected_high_water is not _HIGH_WATER_UNSET
            and actual_high_water != expected_high_water
        ):
            raise JournalError(
                "journal high-water changed before correction append "
                f"(expected {expected_high_water!r}, found {actual_high_water!r})"
            )

        # After the caller's own precondition, and before the file is opened or
        # torn-tail-repaired (#496 S5b §2.4).
        if not explicit_now:
            seg_name = _lib_journal.segment_name(_utc_now())
            seg_path = journal_dir / seg_name
            _validate_append_target(journal_dir, seg_name)

        seg_created = not seg_path.exists()
        fd = os.open(str(seg_path), os.O_RDWR | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            if seg_created:
                try:
                    os.fchmod(fd, 0o600)
                except OSError:
                    pass
            _repair_torn_tail(fd)
            for index, data in enumerate(encoded, start=1):
                _write_all(fd, data)
                appended = True
                if line_hook is not None:
                    line_hook(index)
            os.fsync(fd)
            end_offset = os.fstat(fd).st_size
        finally:
            os.close(fd)
        if seg_created:
            _fsync_dir(journal_dir)
        if dir_created:
            _fsync_dir(journal_dir.parent)
        return (seg_name, end_offset)
    finally:
        _release_leaf_lock(lock_fd)
        # #825/#832 spec 4.3 revision 2: see `append_record`.
        if appended:
            try:
                import _cctally_statusline
                _cctally_statusline.post_wake("append")
            except Exception:
                pass


def list_segments() -> list[str]:
    """Journal segment basenames in canonical order (spec §4.1): bootstrap
    segments first, then observation segments, each class lexicographic.
    Excludes ``.partial`` cutover files and any non-segment entries."""
    journal_dir = _cctally_core.JOURNAL_DIR
    # Review cycle 7 825-832-CD3-J02: only an ABSENT journal directory or
    # entry is absent. `Path.exists`/`Path.is_file` answer False for any stat
    # error under Python 3.14, which silently dropped an unreadable segment
    # from the listing and so from every scan built on it; `DirEntry.is_file`
    # raises every error but ENOENT (and needs no stat at all for a regular
    # file on a filesystem that reports entry types).
    try:
        listing = os.scandir(journal_dir)
    except FileNotFoundError:
        return []
    names = []
    with listing:
        for entry in listing:
            name = entry.name
            if not name.endswith(".jsonl"):
                continue
            if not (name.startswith(_lib_journal.BOOTSTRAP_PREFIX)
                    or name.startswith(_lib_journal.SEGMENT_PREFIX)):
                continue
            if entry.is_file():
                names.append(name)
    return sorted(names, key=_lib_journal.segment_sort_key)


def _has_retained_journal_bytes(segment_sizes) -> bool:
    """Whether any canonical journal segment retains replayable bytes."""
    return any(int(size) > 0 for size in segment_sizes)


def _journal_rebuild_snapshot() -> tuple[tuple[str, int] | None, bool]:
    """Snapshot the canonical high-water and retained-byte truth together.

    A freshly created newest segment can legitimately be empty while older
    immutable segments still contain the durable rebuild source.  Holding the
    leaf lock across both facts keeps the epoch resolver from making its
    fail-closed decision against two different journal states.
    """
    lock_fd = _acquire_leaf_lock()
    try:
        segments = list_segments()
        if not segments:
            return None, False
        sizes = [
            os.stat(_cctally_core.JOURNAL_DIR / segment).st_size
            for segment in segments
        ]
        return (
            (segments[-1], sizes[-1]),
            _has_retained_journal_bytes(sizes),
        )
    finally:
        _release_leaf_lock(lock_fd)


#: How far back `_complete_line_offset` will look for the last newline when a
#: segment does not end on one. A torn tail is one interrupted `write`, so it is
#: bounded by one record; a megabyte is orders of magnitude beyond any record
#: this journal produces, and reading the whole segment to answer a question
#: about its last byte is exactly the cost the coverage certificate exists to
#: remove.
_COMPLETE_LINE_TAIL_WINDOW = 1 << 20


def _complete_line_offset(path, size: int) -> int:
    """The offset after the last COMPLETE line in ``path``, given its ``size``.

    The coverage certificate promises decoded records, not bytes, so its covered
    boundary must be a verified newline boundary — covering a raw torn-tail
    extent would let `_repair_torn_tail` truncate that suffix and append a
    complete record ending at the same size, leaving `(segment, size)` identical
    while the covered contribution changed (spec §4.2).

    Answering costs one `read` of the segment's last byte in the healthy case,
    because every appender writes a trailing newline. Only a torn tail pays for
    the bounded backward scan, and a tail longer than
    `_COMPLETE_LINE_TAIL_WINDOW` answers 0 rather than reading the whole
    segment: 0 is a valid boundary, it is the conservative direction, and it is
    computed identically by every caller, so two callers cannot disagree.

    A failed tail read RAISES (#825/#832 fix round K11, K9K10-R5/R10): 0 is a
    valid boundary only when the segment really holds no complete line. The
    frozen extents of the account-bound cutover, the latest-anchor scan and
    the excluded population must never mistake an unreadable segment for an
    empty one, so the callers that can tolerate the failure (the coverage
    vector, the cursor and high-water normalizers) catch it explicitly and
    keep their conservative answer.
    """
    if size <= 0:
        return 0
    with open(path, "rb") as handle:
        handle.seek(size - 1)
        if handle.read(1) == b"\n":
            return size
        window = min(size, _COMPLETE_LINE_TAIL_WINDOW)
        handle.seek(size - window)
        tail = handle.read(window)
    index = tail.rfind(b"\n")
    if index < 0:
        return 0
    return size - window + index + 1


def segment_summary_sidecar_path():
    """The journal-side segment-summary sidecar (#496 S5b section 5.3).

    Beside the segments it describes rather than in `stats.db`, because a
    rebuild frequently runs precisely when `stats.db` is absent or unreadable —
    the one case a summary stored there could never serve.
    """
    return _cctally_core.JOURNAL_DIR / _lib_segment_summary.SIDECAR_NAME


def read_segment_summaries():
    """``{segment_name: SegmentSummary}`` from the sidecar, or ``{}``.

    A missing, torn, version-mismatched or checksum-mismatched sidecar answers
    an EMPTY map rather than raising, which is exactly a pass that elides
    nothing (spec section 6.3's silent full-replay fallback).
    """
    return _lib_segment_summary.read_sidecar(segment_summary_sidecar_path()) or {}


class SegmentElisionPlan:
    """The one elision planner, shared by both whole-prefix readers.

    `rebuild_stats_index` and `stats_index_matches_journal_prefix` construct it
    the same way from the same inputs, so an eliding rebuild and a prefix
    validation cannot reach different answers about the same journal (spec
    §5.6).

    **Constructed BEFORE the pass, from a short-lived read of the coverage
    certificate.** The certificate has to be consulted before the first segment
    is reached, and holding a `cache.db` read transaction open across a whole
    journal traversal would block WAL checkpointing for the length of the
    rebuild — the bloat issue #297 is about. The leg re-resolves coverage under
    its own snapshot afterwards and may reach a different verdict, because an
    ordinary Codex batch landing mid-pass advances the certificate over a
    journal this pass did not pin. `_refill_elided_quota_raw` is what makes that
    race cost a read rather than a wrong answer.
    """

    __slots__ = ("summaries", "covered", "verdict", "resolution_seen",
                 "elided", "elided_lines", "elided_bytes", "scanned",
                 "reasons", "quota_gaps")

    def __init__(self, *, summaries, covered, verdict) -> None:
        self.summaries = summaries
        #: The certificate's `coveredHighWater`, or None when it is unusable.
        self.covered = covered
        self.verdict = verdict
        #: Set once a `journal_protocol_resolution` op is decoded. From then on
        #: nothing further is elided and the prefix digest is recomputed from
        #: disk, because `PrefixHashAccumulator` cannot compose over a gap.
        self.resolution_seen = False
        self.elided = 0
        self.elided_lines = 0
        self.elided_bytes = 0
        self.scanned = 0
        self.reasons: dict = {}
        #: `(segment, index into quota_raw, summarized_size, summarized line
        #: count)` per elided segment, so the leg can re-read exactly what
        #: elision skipped if its own coverage verdict turns out not to be `ok`.
        #: The line count is carried because `_iter_segment_lines` stops
        #: SILENTLY at EOF, so a short read is invisible to the re-read's
        #: `except` clause and can only be caught by counting what came back.
        self.quota_gaps: list = []

    def decide(self, name, hi, stat_result):
        """The summary to elide ``name`` with, or None to read it.

        ``hi`` is this pass's pinned raw extent for the segment, which is its
        `st_size` for every segment the planner is allowed to consider — the
        canonically-last one is refused by the caller before this runs.
        """
        summary = self.summaries.get(name)
        if summary is None:
            self.scanned += 1
            self.reasons.setdefault(name, "summaryAbsent")
            return None
        ok, reason = _lib_segment_summary.summary_is_elidable(
            summary,
            pinned_raw_extent=hi,
            is_last=False,
            certificate_covers=self._covers(name, summary),
            resolution_seen=self.resolution_seen,
            stat_identity=(stat_result.st_dev, stat_result.st_ino),
            # #834 S2 (#827). Lazy on purpose: the predicate evaluates this ONLY
            # on a device-only identity change, so the common path still reads
            # no segment bytes. Hashing here on every segment would read exactly
            # what elision exists to skip.
            prefix_proof=lambda: _complete_prefix_digest(
                name, int(summary.complete_line_covered_offset)),
        )
        if not ok:
            self.scanned += 1
            self.reasons.setdefault(name, reason)
            return None
        self.elided += 1
        self.elided_lines += summary.lines
        self.elided_bytes += summary.bytes
        self.reasons.setdefault(name, _lib_segment_summary.REASON_OK)
        return summary

    def _covers(self, name, summary) -> bool:
        if self.covered is None:
            return False
        return _coordinate_covers(
            self.covered, (name, int(summary.summarized_size)))

    def counters(self) -> dict:
        """The additive rebuild-record block (§6.3, "recorded, not silent")."""
        return {
            "elidedSegments": self.elided,
            "elidedLines": self.elided_lines,
            "elidedBytes": self.elided_bytes,
            "scannedSegments": self.scanned,
            "coverage": self.verdict,
            "resolutionSeen": self.resolution_seen,
            "refusals": dict(self.reasons),
        }


def plan_segment_elision(segments, high_water):
    """One `SegmentElisionPlan` for the prefix ``segments`` up to ``high_water``.

    Every failure — no journal, no sidecar, no readable cache, an invalid
    certificate — answers a plan that elides nothing, which is exactly today's
    behaviour. Spec §6.3 makes every one of those a SILENT full replay.

    The prefix's own pinned vector is deliberately NOT computed here. Only the
    WHOLE journal's vector validates a certificate (see below), and the per-
    segment extents this plan checks arrive from `_iter_range_with_segments`'s
    own `stat`. Computing a second vector restricted to ``segments`` would cost
    one `os.stat` plus one `open` per segment — through `_complete_line_offset`'s
    tail probe — on every plan construction, including inside
    `stats_index_matches_journal_prefix`, and nothing would read it.
    """
    summaries = read_segment_summaries()
    if not summaries or high_water is None:
        return SegmentElisionPlan(
            summaries={}, covered=None,
            verdict=_lib_cache_coverage.REASON_ABSENT)
    snapshot = _read_coverage_snapshot(_cctally_core.CACHE_DB_PATH)
    if snapshot is None:
        return SegmentElisionPlan(
            summaries=summaries, covered=None,
            verdict=_lib_cache_coverage.REASON_ABSENT)
    try:
        # The vector the certificate is validated against is the WHOLE journal's,
        # exactly as `_resolve_quota_cache_coverage` computes it: a root over the
        # pinned prefix alone would never match one a writer stored over every
        # segment.
        full_vector = coverage_pinned_vector()
        ok, reason = _lib_cache_coverage.certificate_is_valid(
            snapshot.certificate,
            pinned_vector=full_vector,
            physical_seq=snapshot.physical_seq,
        )
        covered = (
            snapshot.certificate.get("coveredHighWater") if ok else None)
    finally:
        _close_coverage_snapshot(snapshot)
    return SegmentElisionPlan(
        summaries=summaries, covered=covered, verdict=reason)


class QuotaLineSourceError(Exception):
    """A coordinate no longer names the line the read pass saw (#997 D7)."""


class QuotaLineSource:
    """The final rebuild's Codex quota observations, as coordinates (#997 D7).

    The read pass used to retain every observation's raw line until the cache
    leg ran (1.64 GB on the maintainer's journal, alive across the whole pass).
    This keeps ``(segment, offset, length)`` instead, in per-segment
    ``array('Q')`` runs, which is 16 bytes per observation, and re-reads exactly
    the slice the leg asks for. ``_run_bounded_recovery`` therefore keeps its
    contract: chunk planning by index from ``lengths()`` (no read), a restart
    at chunk zero re-reads from disk, and only one chunk's bytes are resident.

    ``offset`` is the line's start and ``length`` excludes its newline, the
    shape ``_iter_segment_lines`` yields. Every read stays inside the extent
    the pass pinned, because it reads only bytes the pass itself saw.
    """

    __slots__ = ("_runs", "_count")

    def __init__(self) -> None:
        #: ``[segment, offsets, lengths]`` per run, in journal order. A run
        #: holds one segment's consecutive observations; a segment can only
        #: appear in two runs when the elided refill splices another between.
        self._runs: list = []
        self._count = 0

    def append(self, segment: str, offset: int, length: int) -> None:
        runs = self._runs
        if not runs or runs[-1][0] != segment:
            runs.append([segment, array("Q"), array("Q")])
        runs[-1][1].append(int(offset))
        runs[-1][2].append(int(length))
        self._count += 1

    def _extend_run(self, segment, offsets, lengths) -> None:
        if not offsets:
            return
        runs = self._runs
        if not runs or runs[-1][0] != segment:
            runs.append([segment, array("Q"), array("Q")])
        runs[-1][1].extend(offsets)
        runs[-1][2].extend(lengths)
        self._count += len(offsets)

    def _copy_range(self, source: "QuotaLineSource", start: int,
                    stop: int) -> None:
        """Append ``source``'s observations ``[start, stop)`` to this one."""
        base = 0
        for segment, offsets, lengths in source._runs:
            size = len(offsets)
            lo = max(start - base, 0)
            hi = min(stop - base, size)
            if lo < hi:
                self._extend_run(segment, offsets[lo:hi], lengths[lo:hi])
            base += size
            if base >= stop:
                break

    def __len__(self) -> int:
        return self._count

    def lengths(self) -> "array":
        """Every observation's line length (without its newline), no read."""
        out = array("Q")
        for _segment, _offsets, lengths in self._runs:
            out.extend(lengths)
        return out

    def lines(self, start: int, stop: int) -> list:
        """Observations ``[start, stop)`` re-read from their segments.

        Raises `QuotaLineSourceError` when a slice is short or no longer framed
        as one line (a newline before it, unless it starts the segment; one
        after it; none inside), which is what a truncated or rewritten segment
        produces. The leg treats that exactly as an unreadable elided segment.
        """
        out: list = []
        base = 0
        for segment, offsets, lengths in self._runs:
            size = len(offsets)
            lo = max(start - base, 0)
            hi = min(stop - base, size)
            if lo < hi:
                path = _cctally_core.JOURNAL_DIR / segment
                try:
                    with _open_segment_for_read(path) as fh:
                        for index in range(lo, hi):
                            out.append(_read_framed_line(
                                fh, segment, offsets[index], lengths[index]))
                except OSError as exc:
                    raise QuotaLineSourceError(
                        f"{segment}: {type(exc).__name__}: {exc}") from exc
            base += size
            if base >= stop:
                break
        return out


def _read_framed_line(fh, segment, offset, length) -> bytes:
    """The ``length`` bytes at ``offset``, verified to still be one line."""
    lead = 1 if offset > 0 else 0
    fh.seek(offset - lead)
    data = fh.read(length + lead + 1)
    if (len(data) != length + lead + 1
            or (lead and data[0:1] != b"\n")
            or data[-1:] != b"\n"
            or b"\n" in data[lead:lead + length]):
        raise QuotaLineSourceError(
            f"{segment}@{offset}: the line the read pass saw is no longer "
            "there")
    return data[lead:lead + length]


class _RetainedLineReader:
    """`_lib_retained_records.LineReader` for the final rebuild's and
    derivation completion's streamed records (#1004 D4): the framed read
    `QuotaLineSource` uses, through the one physical segment read boundary,
    with one open handle (the current segment's), so an in-order pass opens
    each segment once. A line that is gone or no longer framed raises
    `JournalError`, the error those readers already raise for a journal
    that changed under them."""

    __slots__ = ("_segment", "_fh", "__weakref__")

    def __init__(self) -> None:
        self._segment = None
        self._fh = None

    def read(self, segment: str, start: int, length: int) -> bytes:
        if segment != self._segment:
            self.close()
            try:
                self._fh = _open_segment_for_read(
                    _cctally_core.JOURNAL_DIR / segment)
            except OSError as exc:
                raise _retained_line_changed(
                    f"{segment}: {type(exc).__name__}: {exc}") from exc
            self._segment = segment
        try:
            return _read_framed_line(self._fh, segment, start, length)
        except (QuotaLineSourceError, OSError) as exc:
            raise _retained_line_changed(str(exc)) from exc

    def close(self) -> None:
        fh, self._fh = self._fh, None
        self._segment = None
        if fh is not None:
            fh.close()


def _retained_line_changed(message: str) -> Exception:
    """The integrity error of a streamed record whose line changed after
    the read pass (framing or digest): a `JournalError`."""
    return JournalError(f"journal changed since it was read: {message}")


def _decode_retained_line(line: bytes):
    """#1004 D4: a streamed slot's record exactly as the rebuild and
    completion retained it before: the strict decode, then #997 D15's
    compaction."""
    record = _lib_journal.decode_line(line)
    if record is None:
        return None
    return _lib_journal.compact_retained(record)


def _new_retained_records():
    """An empty coordinate-backed `RetainedRecords` over this journal."""
    import _lib_retained_records
    return _lib_retained_records.RetainedRecords(
        _lib_retained_records.LineCoordinates(), _RetainedLineReader,
        _decode_retained_line, error=_retained_line_changed)


def _quota_line_sizes(quota_raw):
    """Encoded size per observation (line plus newline), for chunk planning."""
    if isinstance(quota_raw, QuotaLineSource):
        return array("Q", (length + 1 for length in quota_raw.lengths()))
    return [len(raw) + 1 for raw in quota_raw]


def _quota_lines(quota_raw, start: int, stop: int) -> list:
    """Observations ``[start, stop)`` as raw lines, from either input form."""
    if isinstance(quota_raw, QuotaLineSource):
        return quota_raw.lines(start, stop)
    return quota_raw[start:stop]


def _refill_elided_quota_raw(quota_raw, gaps, *, failures=None):
    """``(stream, complete)`` — ``quota_raw`` with the elided observations back.

    Reached only when the pass elided and the cache leg's own coverage verdict
    then came back something other than `ok` — an ordinary Codex batch landing
    mid-pass is enough. The leg is about to REPLAY, and replaying a stream that
    is missing the elided segments would leave those observations unmaterialized
    while the mint asserted coverage over them.

    **Rebuilt in one ascending sweep rather than spliced in place.** An elided
    segment appends nothing to ``quota_raw``, so every segment of a contiguous
    elided run records the SAME insertion index, and inserting each one at that
    shared index pushes its predecessor later — which replays the run backwards.
    Six of the maintainer's seven bootstrap segments are quota-only and
    adjacent, so on that journal the whole run reverses. Order is not cosmetic:
    `_QUOTA_SNAPSHOT_INSERT` is `INSERT OR IGNORE` and resolves first-wins on
    the natural key, and `CodexResetAnchorResolver` decides per record in stream
    order.

    ``complete`` is False when any elided segment could not be re-read IN FULL.
    The caller must then drop its covered boundary: the observations this stream
    is missing are exactly the ones a minted certificate would claim. When a
    ``failures`` list is supplied, every caught exception appends its segment
    name and exception class so the rebuild record distinguishes transient I/O
    failures from implementation defects.

    **A short read is detected by counting, not by catching.**
    `_iter_segment_lines` reads until its own `read()` returns nothing, so a
    segment that yields fewer lines than it held ends the loop with no exception
    at all. Each gap therefore carries the line count its summary recorded, and
    a re-read that returns a different number reports the shortfall rather than
    leaving the leg to certify a stream it never saw.
    """
    coordinates = isinstance(quota_raw, QuotaLineSource)
    by_index: dict = {}
    complete = True
    if failures is None:
        failures = []
    for name, index, extent, expected_lines in gaps:
        # #997 D7: a coordinate source gets each recovered observation's
        # coordinates, not its bytes, so the refill keeps nothing either.
        recovered = QuotaLineSource() if coordinates else []
        seen = 0
        try:
            for seg, off, raw in _iter_segment_lines(
                    _cctally_core.JOURNAL_DIR / name, 0, int(extent)):
                seen += 1
                record = _lib_journal.decode_line(raw)
                if record is not None and _is_codex_quota_obs(record):
                    if coordinates:
                        recovered.append(seg, off, len(raw))
                    else:
                        recovered.append(raw)
        except Exception as exc:
            # A vanished segment self-heals, because the pinned vector no longer
            # matches the journal and the certificate is invalid the moment it
            # is read. A transient read error on an UNCHANGED file does not: the
            # vector still matches, so a certificate minted over this shortened
            # stream would be valid and would claim observations nobody applied.
            # Reporting the shortfall is what stops the mint.
            #
            # EVERY exception, not just `OSError`: spec §6.3 makes every
            # degraded state here a silent full-replay fallback, and neither the
            # call site nor its caller catches anything, so one that escaped
            # would abort the whole rebuild over a re-derivable optimization.
            complete = False
            failures.append({
                "segment": str(name),
                "error": type(exc).__name__,
            })
            continue
        if seen != int(expected_lines):
            complete = False
        by_index.setdefault(int(index), []).append(recovered)
    if coordinates:
        spliced = QuotaLineSource()
        cursor = 0
        for index in sorted(by_index):
            bounded = min(int(index), len(quota_raw))
            spliced._copy_range(quota_raw, cursor, bounded)
            for recovered in by_index[index]:
                spliced._copy_range(recovered, 0, len(recovered))
            cursor = max(cursor, bounded)
        spliced._copy_range(quota_raw, cursor, len(quota_raw))
        return spliced, complete
    out: list = []
    cursor = 0
    for index in sorted(by_index):
        bounded = min(int(index), len(quota_raw))
        out.extend(quota_raw[cursor:bounded])
        for recovered in by_index[index]:
            out.extend(recovered)
        cursor = max(cursor, bounded)
    out.extend(quota_raw[cursor:])
    return out, complete


def _complete_prefix_digest(name, covered_offset) -> str:
    """Hex `sha256` of segment ``name``'s bytes in `[0, covered_offset)`.

    #834 S2 (#827). The byte-identity proof `summary_is_elidable` requires
    before it reuses a summary across a DEVICE-ONLY identity change. Read
    straight from the file rather than from the pass's own accumulator, because
    the question is what the file holds NOW, not what some earlier pass folded.

    Raises `OSError` when the segment cannot be read, and the predicate treats
    that as no proof and refuses — an unreadable prefix costs a re-read of one
    segment, while accepting it would skip retained data silently.
    """
    digest = hashlib.sha256()
    remaining = int(covered_offset)
    with _open_segment_for_read(_cctally_core.JOURNAL_DIR / name) as fh:
        while remaining > 0:
            chunk = fh.read(min(_SEGMENT_READ_CHUNK, remaining))
            if not chunk:
                break
            remaining -= len(chunk)
            digest.update(chunk)
    if remaining:
        # A short read is not a proof either: the file no longer holds the
        # prefix the summary describes.
        raise OSError(f"segment {name} is shorter than its summarized prefix")
    return digest.hexdigest()


class _SegmentSummaryCollector:
    """Per-segment traversal facts, accumulated as the pass streams.

    The counters are per segment rather than per pass because a later pass has
    to contribute an ELIDED segment's share of them without reading it, and a
    whole-pass total cannot be decomposed after the fact.

    The last-seen fold is deliberately accumulated per segment and merged into
    the caller's running accumulator at each boundary, rather than folded into
    both. `LastSeenAccumulator.observe` runs once per record on a 1.95-million
    line journal, and folding twice would double that; merging a small map once
    per segment does not.
    """

    __slots__ = ("summaries", "last_seen", "_name", "_lo", "_stat",
                 "_lines", "_bytes", "_decodes", "_malformed", "_retained",
                 "_line_end", "_prefix_digest", "_non_codex_quota")

    def __init__(self) -> None:
        self.summaries: dict = {}
        #: The open segment's own accumulator, or None between segments.
        self.last_seen = None
        self._name = None
        self._reset()

    def _reset(self) -> None:
        self._lo = 0
        self._stat = None
        self._lines = 0
        self._bytes = 0
        self._decodes = 0
        self._malformed = 0
        self._retained = 0
        self._non_codex_quota = 0
        self._line_end = 0
        # #834 S2 (#827): the running digest of the COMPLETE prefix this summary
        # will describe. Accumulated from the bytes the pass is already reading,
        # so recording it costs one `sha256.update` per line and no extra I/O.
        # It is what settles a device-only identity change: `st_dev` is assigned
        # at mount time, so a remount presents an unchanged file at a new device
        # number, and an inode number is unique only within a device.
        self._prefix_digest = hashlib.sha256()

    def begin(self, name, lo, hi, stat_result, running) -> None:
        """Open ``name``, closing whatever segment was open before it.

        ``hi`` is this pass's pinned READ extent, which for the high-water
        segment is the pinned high-water rather than the file's size. The
        summary records `st_size` instead (spec §5.3), so ``hi`` is accepted for
        the shared `on_extent` signature and deliberately not stored.
        """
        self.close(running)
        self._name = name
        self._reset()
        self._lo = int(lo)
        self._stat = stat_result
        self._line_end = int(lo)
        self.last_seen = _lib_journal_router.LastSeenAccumulator()

    def line(self, raw, end_offset) -> None:
        self._lines += 1
        self._bytes += len(raw) + 1
        self._line_end = int(end_offset)
        # `_iter_segment_lines` yields each complete line WITHOUT its newline and
        # splits on exactly one `\n`, and this writer only summarizes segments
        # opened at offset 0, so line-plus-newline reproduces the file's bytes in
        # `[0, self._line_end)` verbatim.
        self._prefix_digest.update(raw)
        self._prefix_digest.update(b"\n")

    def decoded(self, retained: bool, codex_quota: bool = False) -> None:
        """One decoded record: one traversal decode AND one `decoded` element.

        ONE counter, because the two are the same number by construction — the
        rebuild appends exactly one element to `decoded` per successfully
        decoded record, the record itself when retained and a `None` placeholder
        otherwise. The summary stores it under two names because they answer
        different questions: `decodes` is the traversal counter the rebuild
        record reports, and `decoded_entry_count` is the elision contract, which
        carries a `None` sentinel a counter cannot.
        """
        self._decodes += 1
        if retained:
            self._retained += 1
        if not codex_quota:
            self._non_codex_quota += 1

    def malformed_line(self) -> None:
        self._malformed += 1

    def close(self, running) -> None:
        """Finalize the open segment and merge its last-seen into ``running``."""
        if self.last_seen is not None and running is not None:
            running.merge(
                self.last_seen.stamped,
                self.last_seen.legacy_claude_at,
                self.last_seen.legacy_codex_at,
            )
        if self._name is not None and self._lo == 0 and self._stat is not None:
            partial = self.last_seen
            self.summaries[self._name] = _lib_segment_summary.SegmentSummary(
                segment_name=self._name,
                st_dev=int(self._stat.st_dev),
                st_ino=int(self._stat.st_ino),
                # The raw `st_size` observed when this summary was written (spec
                # §5.3), NOT this pass's read extent. They differ only for the
                # high-water segment, whose extent is the pinned high-water; a
                # summary claiming that extent as the file's size would let a
                # later pass elide a segment this one did not read to the end.
                summarized_size=int(self._stat.st_size),
                complete_line_covered_offset=self._line_end,
                lines=self._lines,
                bytes=self._bytes,
                decodes=self._decodes,
                malformed=self._malformed,
                quota_only=self._retained == 0,
                codex_quota_only=self._non_codex_quota == 0,
                decoded_entry_count=self._decodes,
                complete_prefix_sha256=self._prefix_digest.hexdigest(),
                last_seen_stamped=(
                    {} if partial is None else dict(partial.stamped)),
                last_seen_legacy_claude_at=(
                    None if partial is None else partial.legacy_claude_at),
                last_seen_legacy_codex_at=(
                    None if partial is None else partial.legacy_codex_at),
            )
        self._name = None
        self.last_seen = None

    def adopt(self, summary) -> None:
        """Carry an ELIDED segment's stored summary forward unchanged.

        The pass did not re-derive it, so re-deriving it here would be inventing
        it. Carrying it forward is what keeps the sidecar complete across a run
        of consecutive eliding passes.
        """
        self.summaries[summary.segment_name] = summary


def coverage_pinned_vector():
    """The ordered ``(name, raw st_size, complete-line offset)`` triple per segment.

    This is the vector the #496 S5b coverage certificate's identity root binds
    (spec §4.2), and it is deliberately ONE function rather than two: the writer
    that advances a certificate and the rebuild that validates it must compute
    the same triples from the same rules, or the root would differ for reasons
    that have nothing to do with coverage.

    Both operands are carried because they are independent. `_repair_torn_tail`
    truncates a partial trailing line before appending, so a segment's size can
    decrease or return to a previous value — "an append strictly increases
    `st_size`" is false. A segment whose last newline sits at 100 and whose size
    is 120 is a different physical state from one where both are 100, and
    collapsing them would let a permanently torn segment certify as covered.

    It takes no segment list. Every caller wants the WHOLE journal's vector,
    because that is the only one a stored certificate's identity root can be
    validated against: a root computed over a prefix would never match one a
    writer stored over every segment.
    """
    vector = []
    for name in list_segments():
        path = _cctally_core.JOURNAL_DIR / name
        try:
            size = os.stat(path).st_size
        except OSError:
            # A segment that vanished between the listing and the stat leaves a
            # vector nothing can match, which falls back to a full replay. That
            # is the right answer: the journal shape moved under this pass.
            size = -1
        try:
            complete = 0 if size < 0 else _complete_line_offset(path, size)
        except OSError:
            # An unreadable tail leaves a vector nothing can match: a full
            # replay, exactly as for a vanished segment.
            complete = 0
        vector.append((name, size, complete))
    return tuple(vector)


def journal_high_water() -> tuple[str, int] | None:
    """Snapshot ``(latest segment basename, size)`` under a µs leaf-lock hold.

    "Latest" is the canonically-last segment (spec §4.1 order). The ingest
    cycle takes this snapshot and consumes only ``cursor → HW`` so a line
    appended after the snapshot belongs to the next cycle (spec §5.2.1).
    Returns ``None`` when no segment exists yet."""
    high_water, _has_bytes = _journal_rebuild_snapshot()
    return high_water


# ==========================================================================
# Single-flight ingest cycle (spec §5.1 / §5.2, revision 3)
# ==========================================================================
#
# `run_stats_ingest` is the sole stats.db writer (spec §5.1). One cycle
# consumes `cursor -> HW` in canonical `(segment, offset)` order. The rev-3
# structure runs derivation INSIDE the index transaction (the reused Task-5
# chokepoints write rows directly on the connection), then journals the derived
# facts inside the same transaction (`journal.lock` is a leaf, legal here —
# every evt append is fsync'd BEFORE the commit that indexes it). Per cycle,
# under the ingest lock (spec §5.2):
#
#   1. HW snapshot (leaf lock, µs).                         journal_high_water()
#   2. read+decode cursor -> HW, counting malformed.        _read_range()
#   3. cache leg (Codex quota + attribution) before stats.  CACHE_APPLIER seam
#   4. ONE `BEGIN IMMEDIATE`:
#        a. replay journal evt lines (apply-only, NO alerts).  _apply_evt()
#        b. per-record sequential PIPELINE over obs/op.        PIPELINE hooks
#        c. journal derived facts: Model-A emission + harvest. emit_model_a() /
#                                                              _harvest()
#        d. advance the cursor.                                _write_cursor()
#   5. COMMIT (journal-first: every evt fsync'd before this).
#   6. post-commit alert dispatch from the step-4b sink.    ALERT_DISPATCHER
#
# Seams later implementors (6b / Task 7) wire on top of this machinery:
#   PIPELINE         list of (ctx, record) -> None hooks; sequential, in-txn.
#                    6b appends the obs-derivation hooks (snapshot_accept,
#                    milestones, resets/credits, cost snapshots, budgets); the
#                    built-in `_pipeline_op_weekly_credit_floor` op fold ships
#                    here (spec §5.3 "fold op").
#   CACHE_APPLIER    the composite Codex cache leg (Task 7; #416 widened it from
#                    quota-only to quota + `codex_file_account` attribution ops,
#                    wired to `_cache_applier` below; `QUOTA_APPLIER` remains as
#                    its back-compat alias). Contract: (decoded) -> stop_index |
#                    None. `decoded` is the ordered list of (record, segment,
#                    offset); a non-None int is a prefix-stop boundary (busy
#                    global or Codex cache writer flock, or an incomplete cache
#                    write): the cycle processes decoded[:stop] and advances the
#                    cursor to decoded[stop]'s offset (spec §5.2 step 3). ONE
#                    applier, ONE `BEGIN IMMEDIATE`, ONE stop across BOTH
#                    families — see the #416 review-F1 note at `_cache_applier`
#                    for why a second independent applier is unsafe here.
#                    Always-on: a Claude-only batch scans + returns None.
#   codex_apply      per-cycle `(ctx) -> None` closure (Task 7, a `run_stats_
#                    ingest` arg, not a module global) run in step 4b'' on
#                    ctx.conn — the seam every Codex on-demand stats.db writer
#                    routes through: the quota projection re-materializer
#                    (`reconcile_codex_quota_projection`) and the on-demand codex
#                    budget/projected firings. Its harvest-family crossings are
#                    journaled by step 4c; its alerts ride ctx.pending_alerts.
#   ALERT_DISPATCHER post-commit dispatch override (None -> _dispatch_pending
#                    _alerts). Consumes ctx.pending_alerts, populated by step-4b
#                    pipeline hooks AND the step-4b'' codex_apply leg — step-4a
#                    replay has no sink access.
#
# Lock-order law (spec §5.2): the ingest lock is acquired BEFORE any SQLite
# transaction and BEFORE the leaf `journal.lock`; it is never taken while
# holding a provider flock. The quota cache leg + its provider flock run BEFORE
# the stats `BEGIN IMMEDIATE`. Inside the txn the only leaf-lock holds are the
# discrete evt appends (emit_model_a / _harvest -> append_record); `journal.lock`
# is a leaf and may be taken inside a transaction — it never spans the commit.

PIPELINE: list = []
QUOTA_APPLIER = None
ALERT_DISPATCHER = None
FOLD_APPLIERS: dict = {}


@dataclass(frozen=True)
class LockBlock:
    """The lock a failed acquisition lost to (#825/#832 review finding
    CD2-007, Codex fix-round-4 Q3), reported by the failed try-lock itself.

    ``lock`` names the dependency (``maintenance``, ``ingest``,
    ``epoch-worker``, ``heal-worker``, or — for a cache-leg prefix stop,
    cycle-4 finding CD2-007 — ``cache`` for the global cache writer flock and
    ``cache-codex`` for the Codex provider cache flock) and ``mode`` the mode
    that was requested (``shared`` or ``exclusive``): a waiter acquiring in that mode
    conflicts with every holder that could have refused it. ``contended`` is
    True when the lock was HELD (contention), False for an I/O error, which
    no holder caused and which therefore never manufactures a release wake.
    """

    lock: str
    mode: str
    contended: bool


#: The cache writer flock this context's most recent cache-leg prefix stop
#: lost to, as a `LockBlock` (#825/#832 cycle-4 finding CD2-007), or None. A
#: context variable rather than a widened return, because `QUOTA_APPLIER`'s
#: `(decoded) -> stop | None` contract has test doubles; `_run_cycle` resets
#: it before calling the leg and reads it on a stop.
_CACHE_LEG_BLOCK = contextvars.ContextVar("journal_cache_leg_block", default=None)


def _cache_lock_block(path, exc) -> "LockBlock":
    """The `LockBlock` of a failed cache writer flock acquisition: which of
    the two ordered flocks refused it (both are always requested
    exclusively), and whether it was held or an I/O error."""
    codex = pathlib.Path(str(path)) == pathlib.Path(
        str(_cctally_core.CACHE_LOCK_CODEX_PATH))
    return LockBlock("cache-codex" if codex else "cache", "exclusive",
                     isinstance(exc, BlockingIOError))


def _lock_block(lock: str, mode: str) -> "LockBlock":
    """The `LockBlock` of the acquisition helper that just returned None, from
    the cause it recorded in `_LOCK_FAILURE`. Only a recorded I/O error is not
    contention: a helper that records nothing returned None for a busy lock."""
    return LockBlock(lock, mode, _LOCK_FAILURE.get() != "error")


@dataclass
class IngestResult:
    """Outcome of one `run_stats_ingest` call."""

    ran: bool                 # False when the lock was busy (opportunistic)
    consumed: int             # decoded records processed this cycle (obs/op/evt)
    malformed: int            # lines in range that failed to decode (spec §4.4)
    events_emitted: int       # evt lines emitted this cycle (Model-A + harvest)
    alerts: list              # alert payloads dispatched post-commit (step 6)
    # #374: same-revision divergences handled this cycle — emissions withheld at
    # the write boundary plus journal evts the preflight reader quarantined.
    conflicts_dropped: int = 0
    # Exception discipline (6b-gate P2): the exception that aborted the cycle on
    # an OPPORTUNISTIC ingest — the txn rolled back, the cursor did NOT advance
    # (invariant ii), and `run_stats_ingest` logged it loudly and returned
    # `ran=True, error=<exc>` rather than break a statusline/hook tick. `None`
    # on a clean cycle. Authoritative callers never see this — their cycle
    # exception propagates.
    error: object = None
    # #695: this cycle's meter_rate_change outcome, or None when no descriptor
    # was passed. `deferred_alerts` alone is insufficient — with notifications
    # off there is no payload, yet the identity was still decided and the
    # caller must still mark the ledger.
    meter_rate_change_result: object = None
    deferred_alerts: list = field(default_factory=list)
    # #825/#832 Codex fix-round-4 Q3: on a `ran=False` that a lock refused,
    # the `LockBlock` naming that lock, the requested mode and whether it was
    # held (contention) or the try-lock failed with an I/O error. Cycle-4
    # finding CD2-007: ALSO on a `ran=True` cycle whose cache leg
    # prefix-stopped because a cache writer flock refused it, since the
    # records past the stop wait for that lock's release exactly as a
    # refused ingest does. None for every other outcome, including a
    # `ran=False` no lock caused and a prefix stop a SQLite failure caused.
    blocked_by: "LockBlock | None" = None
    # #825/#832 fix round K5 (Codex cycle 6 P1-1): the journal cursor this
    # cycle left applied — its high water, or the cache-leg prefix-stop
    # coordinate — so a caller that owes a residual derivation can judge
    # whether the inputs it owes are now consumed, rather than assume it from
    # the attempt having returned. None when no cycle ran or nothing was
    # ever consumed.
    applied_through: "tuple | None" = None


@dataclass(frozen=True)
class RateChangeRecordResult:
    """What one `record_meter_rate_change` call did to one identity (#695).

    THREE booleans, because the caller must tell three outcomes apart and a
    single one cannot. `row_created` drives nothing on its own.
    `notification_queued` says a payload is waiting in `deferred_alerts`.
    `notification_decided` is the one the ledger keys on: it is true when this
    call created the row, and when it took the owed branch and observed the
    durable row — INCLUDING when notifications are off and nothing was
    queued, because deciding not to notify is a decision. A duplicate or a
    conflict decides nothing, or it would win the compare-and-set away from
    the process that is actually going to dispatch.
    """

    row_created: bool = False
    notification_queued: bool = False
    notification_decided: bool = False


@dataclass
class IngestContext:
    """Per-cycle context handed to every PIPELINE hook (spec §5.2 step 4b).

    `as_of_for(record)` is the capture-time-pure clock: a hook injects the
    record's own `at` wherever the live code would consult wall time, so replay
    is deterministic. `config` is read ONCE per cycle (only when the batch is
    non-empty). `pending_alerts` is the post-commit dispatch SINK: a hook that
    fires an alert appends its payload here, and step 6 dispatches them after the
    commit. Replay (step 4a) folds evt lines with NO ctx, so it is structurally
    unable to add to the sink. `events_emitted` counts the evt lines this cycle
    journaled (Model-A `emit_model_a` + harvest).
    """

    conn: sqlite3.Connection
    batch: list                     # decoded obs/op records this cycle
    config: object = None
    pending_alerts: list = field(default_factory=list)
    # #695: the meter_rate_change family's post-commit payloads. Step 6 does
    # NOT drain this — `_run_cycle` returns it, and `cmd_quota` dispatches only
    # after winning the delivery ledger's compare-and-set. Invariant (iv) is
    # unaffected: these payloads still originate in the live sink and step-4a
    # replay still has no ctx to add to either list.
    deferred_alerts: list = field(default_factory=list)
    events_emitted: int = 0
    # Design B (DB journal redesign §5.3 event+effects): the per-cycle
    # suppression map a reset/credit pipeline hook populates BEFORE it runs its
    # stale-replica DELETE, keyed on the harvest natural-key parts of the reset
    # it just inserted — `(old_week_end_at, new_week_end_at)` for a
    # `week_reset_events` row, `(five_hour_window_key, effective_reset_at_utc)`
    # for a `five_hour_reset_events` row. The value is the list of logical
    # `journal_id`s the DELETE will hit. `_build_harvest_evt` reads it back and
    # attaches the list to the reset's harvest evt payload, so the destructive
    # effect replays deterministically (idempotent against absent ids). The
    # hook captures BEFORE deleting and ONLY on the genuine-new-reset winner
    # (reset INSERT OR IGNORE rowcount == 1), so a crash-replayed reset never
    # re-suppresses with a divergent list.
    suppression_map: dict = field(default_factory=dict)
    # Indexed by (event kind, local row id) until harvest persists the marker.
    pricing_provenance: dict = field(default_factory=dict)
    # Task B rederive seam. Normal ingest leaves both defaults unchanged.
    # A scratch planner supplies an in-memory sink so derived events are captured
    # instead of appended to the durable journal, and disables projection-file
    # writes while still exercising the same SQLite derivation/fold code.
    event_sink: "list | None" = None
    projection_writes: bool = True
    # #869 `db rederive` scratch replay only. Its keys name the (account_key,
    # window key) blocks the planner must prove; each value becomes the
    # retained entries behind the totals that block last applied. Live ingest
    # leaves it None and keeps no entries.
    block_source_evidence: "dict | None" = None
    # Operator-reviewed scratch replay only. Normal ingest leaves this empty.
    held_weekly_observation_ids: frozenset[str] = field(default_factory=frozenset)
    reviewed_weekly_basis_by_account: dict = field(default_factory=dict)
    # #374 write boundary: emissions WITHHELD this cycle because they would have
    # violated the same-revision rule. Each entry is a `DroppedConflict`; the row
    # was converged from the already-journaled effective event instead.
    conflicts_dropped: list = field(default_factory=list)
    # #825/#832 spec 5.6: the outcome-quarantine fold this cycle advances in
    # journal order, and the gate it decided for the record whose hooks are
    # running. `None` (a direct caller with no fold) leaves every automatic
    # outcome allowed, exactly as before.
    quarantine: object = None
    outcome_gate: object = None
    # #825/#832 fix round A (Codex fix-round-1 Q2): where this cycle stopped
    # reading and the admission boundary it classified against, so the
    # physical collision check can also see an excluded twin a previous-release
    # process appended past this cycle's high-water. `excluded_tail` caches
    # that scan for the cycle.
    unread_from: object = None
    admission_boundary: object = None
    excluded_tail: "dict | None" = None
    # #825/#832 fix round E (spec 4.7 revision 1): a derivation-completion
    # scratch replay's `ScratchRetention`, which decides what the private
    # projection holds for each derived id (the retained effective decision,
    # never a fresh candidate in its place). None everywhere else: `db
    # rederive` and live ingest are unchanged.
    scratch_retention: object = None
    # #1015 spec 5.1: the END `(segment, offset)` of the record whose hooks
    # are running, set by live ingest only, so a reviewed op's coordinate is
    # recorded as it is read. Scratch replays leave it None and record none.
    record_coordinate: object = None
    # #1015: the cutover op's Claude account, resolved lazily by
    # `cycle_cutover_claude` the first time a cycle meets an unstamped legacy
    # observation (live ingest does not normalize observations).
    cutover_claude: object = None
    # #956 class 1 (spec 4.5.2): the `(account_key, five_hour_window_key)`
    # windows whose OPEN block may no longer equal its capture-order end
    # projection, collected before a row is cleared or deleted and refreshed
    # at the four flush points (`_cctally_record.
    # flush_five_hour_dirty_windows`). Closed blocks are never refreshed.
    five_hour_dirty_windows: set = field(default_factory=set)

    def as_of_for(self, record: dict) -> str:
        return record["at"]


@dataclass(frozen=True)
class DroppedConflict:
    """One live emission withheld at the write boundary (#374 §6).

    The journal is append-only, so a divergent line can never be un-written —
    the only durable defence is to never append it. The row is converged from
    the effective event instead, and the rejected content is reported here.
    """

    event_id: str
    rev: int
    rejected_hash: str


@dataclass(frozen=True)
class _EvtSpec:
    """How to fold one evt `kind` into its target table (step 4a replay + the
    Model-A `emit_model_a` apply path — one applier, two callers, so live-emit
    and crash-replay converge by construction).

    `fk_refs` maps a payload key carrying a *logical* id to `(column,
    ref_table)`: the fold resolves the logical id to the rebuilt DB's actual
    rowid via `_resolve_ref` (spec §4.2 FK rule). Everything else in the payload
    maps mechanically to a same-named column. `order` sequences folds so a
    referenced family (snapshots, resets, blocks) folds before a referencing one
    (milestones) — the FK-resolution dependency order (spec Appendix B I4 P2-8).
    `applier`, when set, overrides the generic column-map fold (weekly credit
    effects + block-close children need bespoke logic).
    """

    table: "str | None"
    fk_refs: dict = field(default_factory=dict)
    order: int = 60
    applier: object = None
    # A FK column that is NOT journaled as a logical id but RE-DERIVED at fold
    # time from another (journaled) natural-key column, keyed `column ->
    # (ref_table, lookup_column)`: `column = SELECT id FROM ref_table WHERE
    # lookup_column = payload[lookup_column]`. Used for a FK into a MUTABLE
    # PROJECTION that may have no `journal_id` (spec §5.3): `five_hour_milestones.
    # block_id` points at the OPEN five_hour_blocks row (a projection,
    # re-materialized on rebuild, never journaled), so it cannot carry a stable
    # logical id — but it is recoverable from the milestone's own
    # `five_hour_window_key`, which IS journaled.
    derived_fk: dict = field(default_factory=dict)


@dataclass(frozen=True)
class _HarvestSpec:
    """How to harvest one natural-keyed family (spec §5.3): after the pipeline,
    every row `WHERE journal_id IS NULL` is a this-cycle insert — build its evt
    with logical-FK refs (reverse lookup rowid -> journal_id), append+fsync, and
    stamp `journal_id`.

    `id_prefix` is the opaque evt-id prefix (`pm`, `wr`, …) — deliberately NOT
    the fold `kind` (`percent_milestone`, `week_reset`, …); the id is an opaque
    token, never parsed (spec §5.3 / Appendix B I4 P3-11). `id_parts` is the
    ordered list of columns whose values follow the prefix; a column that is
    also an FK ref contributes its *logical* id. `fk_refs` maps an FK column to
    `(ref_table, payload_ref_key)` — the reverse of `_EvtSpec.fk_refs`.
    `at_column` supplies the evt `at`. `order` harvests referenced families
    before referencing ones. `closed_only` scopes the scan to `is_closed = 1`
    (five_hour_blocks). `children` embeds rollup children into the payload
    (five_hour_blocks' `_models`/`_projects`).
    """

    table: str
    kind: str
    id_prefix: str
    id_parts: tuple
    fk_refs: dict = field(default_factory=dict)
    at_column: "str | None" = None
    order: int = 60
    closed_only: bool = False
    children: tuple = ()
    # A FK column re-derived at fold from a journaled natural-key column instead
    # of a logical id, keyed `column -> (ref_table, lookup_column)` (see
    # `_EvtSpec.derived_fk`). The harvest EXCLUDES these columns from the evt
    # payload (the raw rowid is not stable) — the lookup column carries the info.
    derived_fk: dict = field(default_factory=dict)
    # Design B (event+effects): when True this family's harvest evt carries a
    # `suppression` list (logical ids of `weekly_usage_snapshots` rows the reset
    # deleted) that the fold applier replays. `_build_harvest_evt` sources the
    # list from `ctx.suppression_map` keyed on this spec's id parts.
    suppression: bool = False
    # #750 S3 §1.1: a family whose identity is not a fixed column list. When
    # set, this callable takes the row and returns the ordered id parts, and
    # `id_parts` is left empty. `week_reset_events` needs it because its
    # identity is DUAL-SHAPED — the originating observation when there is one,
    # the legacy boundary tuple when there is not — and one column list cannot
    # express two shapes. The same callable also produces the
    # `ctx.suppression_map` key, so the id and the effect lookup cannot drift.
    id_parts_fn: "object | None" = None


# --------------------------------------------------------------------------
# ingest lock (spec §5.1: opportunistic NB / authoritative bounded-blocking)
# --------------------------------------------------------------------------

#: Why this context's most recent lock acquisition helper returned None
#: (#825/#832 Codex fix-round-4 Q3): ``contention`` when the lock was held,
#: ``error`` for any other OS error. A context variable rather than a
#: parameter, so every existing caller and test double of the helpers keeps
#: its signature; `_run_stats_ingest_once` resets it before each acquisition.
_LOCK_FAILURE = contextvars.ContextVar("journal_lock_failure", default=None)


def _note_lock_failure(exc) -> None:
    """Record why a try-lock failed: held, or an I/O error."""
    _LOCK_FAILURE.set("contention" if isinstance(exc, BlockingIOError) else "error")


def _acquire_ingest_lock(mode: str, timeout_s: float) -> int | None:
    """Acquire `journal.ingest.lock`; return the held fd or None (busy).

    Opportunistic → single non-blocking attempt (busy = None). Authoritative →
    poll LOCK_NB up to `timeout_s` (a bounded blocking wait; None on timeout).
    On None, the last attempt's cause is recorded in `_LOCK_FAILURE`.
    """
    _cctally_core.APP_DIR.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(_cctally_core.JOURNAL_INGEST_LOCK_PATH),
                 os.O_RDWR | os.O_CREAT, 0o600)
    if mode == "opportunistic":
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
        except (BlockingIOError, OSError) as exc:
            _note_lock_failure(exc)
            os.close(fd)
            return None
    deadline = time.monotonic() + timeout_s
    # Wrap the whole poll body so the lock fd cannot leak if the wait is
    # interrupted mid-sleep (KeyboardInterrupt / any non-BlockingIOError raised
    # by flock or time.sleep): close the fd on any escaping exception path. The
    # busy-timeout branch closes + returns before this handler can fire, and a
    # successful acquire returns fd, so the fd is closed exactly once.
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
        except (BlockingIOError, OSError) as exc:
            if time.monotonic() >= deadline:
                _note_lock_failure(exc)
                os.close(fd)
                return None
        # #997 D9: contended, so this is a wait a worker reports.
        with _lib_rebuild_progress.waiting("ingest-lock"):
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    return fd
                except (BlockingIOError, OSError) as exc:
                    if time.monotonic() >= deadline:
                        _note_lock_failure(exc)
                        os.close(fd)
                        return None
                    time.sleep(0.02)
    except BaseException:
        os.close(fd)
        raise


def _release_ingest_lock(fd: int) -> None:
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _acquire_maintenance_shared(mode: str, timeout_s: float) -> int | None:
    """Acquire the stats maintenance lock shared, before the ingest lock."""
    _cctally_core.APP_DIR.mkdir(parents=True, exist_ok=True)
    fd = os.open(
        str(_cctally_core.STATS_LOCK_MAINTENANCE_PATH),
        os.O_RDWR | os.O_CREAT,
        0o600,
    )
    if mode == "opportunistic":
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            _cctally_core.note_stats_maintenance_acquired()
            return fd
        except (BlockingIOError, OSError) as exc:
            _note_lock_failure(exc)
            os.close(fd)
            return None
    deadline = time.monotonic() + timeout_s
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            _cctally_core.note_stats_maintenance_acquired()
            return fd
        except (BlockingIOError, OSError) as exc:
            if time.monotonic() >= deadline:
                _note_lock_failure(exc)
                os.close(fd)
                return None
        # #997 D9: contended, so this is a wait a worker reports.
        with _lib_rebuild_progress.waiting("maintenance-lock"):
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                    _cctally_core.note_stats_maintenance_acquired()
                    return fd
                except (BlockingIOError, OSError) as exc:
                    if time.monotonic() >= deadline:
                        _note_lock_failure(exc)
                        os.close(fd)
                        return None
                    time.sleep(0.02)
    except BaseException:
        os.close(fd)
        raise


def _acquire_maintenance_exclusive(mode: str, timeout_s: float) -> int | None:
    """Acquire the stats maintenance lock exclusively for legacy cutover."""
    _cctally_core.APP_DIR.mkdir(parents=True, exist_ok=True)
    fd = os.open(
        str(_cctally_core.STATS_LOCK_MAINTENANCE_PATH),
        os.O_RDWR | os.O_CREAT,
        0o600,
    )
    if mode == "opportunistic":
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            _cctally_core.note_stats_maintenance_acquired()
            return fd
        except (BlockingIOError, OSError) as exc:
            _note_lock_failure(exc)
            os.close(fd)
            return None
    deadline = time.monotonic() + timeout_s
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            _cctally_core.note_stats_maintenance_acquired()
            return fd
        except (BlockingIOError, OSError) as exc:
            if time.monotonic() >= deadline:
                _note_lock_failure(exc)
                os.close(fd)
                return None
        # #997 D9: contended, so this is a wait a worker reports.
        with _lib_rebuild_progress.waiting("maintenance-lock"):
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    _cctally_core.note_stats_maintenance_acquired()
                    return fd
                except (BlockingIOError, OSError) as exc:
                    if time.monotonic() >= deadline:
                        _note_lock_failure(exc)
                        os.close(fd)
                        return None
                    time.sleep(0.02)
    except BaseException:
        os.close(fd)
        raise


def _release_maintenance_shared(fd: int) -> None:
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        # #386: paired with the note in both acquire helpers. `open_db()` takes
        # this same lock SHARED on a fresh fd, and flock conflicts are
        # process-wide across descriptions, so the legacy/fresh ingest branch
        # (which holds it EXCLUSIVE across its `open_db()`) would self-deadlock
        # without the re-entrancy signal.
        _cctally_core.note_stats_maintenance_released()
        os.close(fd)


def _downgrade_maintenance_shared(fd: int) -> None:
    """Atomically downgrade a held maintenance lock from EX to SH."""
    fcntl.flock(fd, fcntl.LOCK_SH)


def _stats_db_identity():
    """Return the current stats main-file identity, or ``None`` if absent."""
    try:
        stat = os.stat(_cctally_core.DB_PATH)
    except OSError:
        return None
    return (stat.st_dev, stat.st_ino)


def _stats_db_user_version() -> int | None:
    """Read the main file's raw epoch without invoking schema or heal paths."""
    try:
        conn = sqlite3.connect(
            f"file:{_cctally_core.DB_PATH}?mode=ro",
            uri=True,
        )
    except sqlite3.Error:
        return None
    try:
        return int(conn.execute("PRAGMA user_version").fetchone()[0])
    except sqlite3.Error:
        return None
    finally:
        conn.close()


# --------------------------------------------------------------------------
# cursor (spec §5.2.2: segment-aware, prior-month tails covered)
# --------------------------------------------------------------------------

def _read_cursor(conn: sqlite3.Connection) -> tuple[str, int] | None:
    """Return `(segment_basename, offset)` from `journal_cursor`, or None when
    nothing has been consumed yet (start of the first segment).

    ``applied_segment`` / ``applied_offset`` are the trusted duplicate written
    in the same stats transaction as every materialized row (#410 Task B). A
    cursor-only hand edit can therefore no longer skip durable events and make
    their natural keys appear new: on disagreement, resume from the last
    atomically applied prefix and let the normal replay heal both pairs."""
    row = conn.execute(
        "SELECT segment, offset, applied_segment, applied_offset "
        "FROM journal_cursor WHERE id = 1"
    ).fetchone()
    if row is None:
        return None
    public = (str(row[0]), int(row[1]))
    if row[2] is None or row[3] is None:
        raise JournalError(
            "journal cursor applied-prefix guard is incomplete; "
            "run cctally db rebuild --db stats"
        )
    applied = (str(row[2]), int(row[3]))
    if public != applied:
        print(
            f"[journal] cursor-only advancement detected: public={public!r}, "
            f"applied={applied!r}; replaying from the applied prefix",
            file=sys.stderr,
        )
    return applied


def _write_cursor(conn: sqlite3.Connection, segment: str, offset: int) -> None:
    conn.execute(
        "INSERT INTO journal_cursor "
        "(id, segment, offset, applied_segment, applied_offset) "
        "VALUES (1, ?, ?, ?, ?) "
        "ON CONFLICT(id) DO UPDATE SET segment = excluded.segment, "
        "offset = excluded.offset, "
        "applied_segment = excluded.applied_segment, "
        "applied_offset = excluded.applied_offset",
        (segment, offset, segment, offset),
    )


#: #825/#832 fix round A: the first stats index epoch that carries
#: `journal_derivation_frontier`. A frontier read from any earlier epoch — in
#: practice the previous release republishing its own index — is never trusted
#: as proof that derivation completed (Codex fix-round-1 Q1). #797/#823/#840
#: (spec 4.6 B6): raised to 1019 with the revision-2 fence, so a completion
#: proof an epoch-1018 binary published, which never applied the revision-2
#: admission, is never trusted by this binary.
#: #1019/#1014 (spec 4.7 C6): raised to 1020 with the revision-3 fence, so a
#: completion proof 1.116.1 (epoch 1019) published, which never applied the
#: revision-3 admission, is never trusted by this binary.
DERIVATION_FRONTIER_EPOCH = 1020

#: #825/#832 revision 2 (#946, Codex design-fix-round-3 Q5): the generation of
#: the derivation-completeness proof. Generation 1 (stored as NULL) advanced
#: from a cursor that could pass a torn suffix, so a row of it can name a
#: valid endpoint past an input nothing derived; endpoint checks cannot tell,
#: so every older generation is untrusted and the next rebuild reconstructs
#: from the journal's origin. Bumped whenever the rule that advances the
#: frontier changes.
DERIVATION_PROOF_GENERATION = 2


@dataclass(frozen=True)
class DerivationFrontier:
    """The index's derivation proof (#825/#832 fix round C, P1-1).

    ``frontier`` counts CONSUMED INPUTS: every admitted derivable input at or
    before it has had its decisions journaled by a current binary.
    ``output_end`` is where those decisions end: an ingest cycle consumes its
    inputs through its captured high water and journals what it derives from
    them BEYOND it, so a state rebuilt through ``frontier`` alone lacks them.
    Every decision derived from an input at or before ``frontier`` is
    journaled at or before ``output_end``, and no admitted decision between
    the two was derived from a later input. ``None`` means nothing is owed
    beyond the frontier. The two coordinates are never merged: consumed-input
    coverage and output positions are different facts."""
    frontier: tuple
    output_end: "tuple | None" = None


def _read_derivation_state(conn) -> "DerivationFrontier | None":
    """The index's derivation proof, or None when it is unknown — including a
    proof of any generation other than `DERIVATION_PROOF_GENERATION`, which
    is therefore never extended or restamped (revision 2)."""
    row = conn.execute(
        "SELECT segment, offset, output_segment, output_offset, "
        "proof_generation FROM journal_derivation_frontier WHERE id = 1"
    ).fetchone()
    if row is None or row[4] != DERIVATION_PROOF_GENERATION:
        return None
    output_end = (None if row[2] is None or row[3] is None
                  else (str(row[2]), int(row[3])))
    return DerivationFrontier((str(row[0]), int(row[1])), output_end)


def read_derivation_proof(conn) -> "DerivationFrontier | None":
    """The derivation proof of the index ``conn`` reads, inside the caller's
    validated snapshot (`_read_derivation_state`)."""
    return _read_derivation_state(conn)


def derivation_complete_through(proof, cursor) -> bool:
    """Whether ``proof`` certifies everything the applied ``cursor`` covers
    (review cycle 3 P1-1, Codex fix-round-4 Q1): classification needs
    consumed-input AND output completeness, not applied coverage alone.

    Consumed inputs: the frontier IS the cursor, so every admitted derivable
    input the index folded had its decisions journaled by a current binary.
    A frontier behind the cursor marks inputs some rebuild consumed without
    deriving; one ahead of it marks inputs the index has not folded. Output:
    no owed decision lies beyond the cursor, so the index already holds every
    output of those inputs. An absent or older-generation proof certifies
    nothing."""
    if proof is None or cursor is None:
        return False
    if tuple(proof.frontier) != tuple(cursor):
        return False
    return proof.output_end is None or (
        journal_coordinate_key(proof.output_end)
        <= journal_coordinate_key(cursor))


def _read_derivation_frontier(conn) -> "tuple[str, int] | None":
    """The index's derivation frontier (consumed inputs), or None."""
    state = _read_derivation_state(conn)
    return None if state is None else state.frontier


def _write_derivation_frontier(conn, frontier, output_end=None) -> None:
    """Replace the derivation frontier; ``None`` records it as unknown.

    ``frontier`` is a coordinate or a `DerivationFrontier`; ``output_end``
    (with a bare coordinate) names where the frontier's own decisions end."""
    if isinstance(frontier, DerivationFrontier):
        frontier, output_end = frontier.frontier, frontier.output_end
    conn.execute("DELETE FROM journal_derivation_frontier")
    if frontier is not None:
        if output_end is not None and (
                journal_coordinate_key(output_end)
                <= journal_coordinate_key(frontier)):
            output_end = None
        conn.execute(
            "INSERT INTO journal_derivation_frontier "
            "(id, segment, offset, output_segment, output_offset, "
            "proof_generation) VALUES (1, ?, ?, ?, ?, ?)",
            (str(frontier[0]), int(frontier[1]),
             None if output_end is None else str(output_end[0]),
             None if output_end is None else int(output_end[1]),
             DERIVATION_PROOF_GENERATION),
        )


def _record_excluded_revisions(conn, records) -> None:
    """Fold the excluded events and correction actions among ``records`` into
    the physical revision inventory (Codex fix-round-1 Q2)."""
    for record in records:
        if not isinstance(record, dict) or record.get("t") not in (
                "evt", "correction"):
            continue
        event_id = record.get("id")
        rev = record.get("rev", 0)
        if not isinstance(event_id, str) or not event_id or (
                type(rev) is not int or rev < 0):
            continue
        conn.execute(
            "INSERT INTO journal_excluded_event_revisions (event_id, max_rev) "
            "VALUES (?, ?) ON CONFLICT(event_id) DO UPDATE SET "
            "max_rev = MAX(max_rev, excluded.max_rev)",
            (event_id, rev),
        )


def journal_coordinate_key(coordinate) -> tuple:
    """Canonical journal order of a `(segment, offset)` coordinate."""
    return (_lib_journal.segment_sort_key(coordinate[0]), int(coordinate[1]))


def read_trusted_derivation_frontier(path) -> "tuple[str, int] | None":
    """The consumed-input frontier of `read_trusted_derivation_state`."""
    state = read_trusted_derivation_state(path)
    return None if state is None else state.frontier


def _sound_line_boundary(coordinate) -> bool:
    """Whether ``coordinate`` names a retained segment at a complete-line
    boundary inside it."""
    segment, offset = coordinate
    if offset < 0 or segment not in list_segments():
        return False
    seg_path = _cctally_core.JOURNAL_DIR / segment
    try:
        if offset > os.path.getsize(seg_path):
            return False
        if offset > 0:
            with _open_segment_for_read(seg_path) as handle:
                handle.seek(offset - 1)
                if handle.read(1) != b"\n":
                    return False
    except OSError:
        return False
    return True


def read_trusted_derivation_state(path) -> "DerivationFrontier | None":
    """The derivation proof of the index at ``path`` when it can be
    trusted, else None (#825/#832 fix round A, Codex fix-round-1 Q1; the
    output end is fix round C, P1-1).

    Trusted means: a readable index at `DERIVATION_FRONTIER_EPOCH` or later
    (only an account-bound binary writes one), carrying the frontier row, whose
    coordinates (the frontier and any output end beyond it) name segments the
    journal still has, at complete-line boundaries inside them. A
    previous-release index, a corrupt or missing file,
    or any doubt answers None, and the caller replays from the cutover.

    The live index is read only when its WAL/SHM family is raw-classified
    safe, exactly as `_observe_selector_desynchronization` reads it (#514):
    even a `mode=ro` open of an unproven family can rewrite the `-shm` header
    before the rebuild's cutover preserves the incident bytes, destroying the
    evidence the publication protocol (#496) exists to keep. An unproven
    family answers None, the conservative start."""
    import _lib_stats_wal

    path = pathlib.Path(path)
    if not path.exists():
        return None
    wal_index = _lib_stats_wal.inspect_wal_index_family(path)
    if wal_index.get("verdict") not in {"coherent", "wal_absent", "wal_empty"}:
        return None
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5.0)
    except sqlite3.Error:
        return None
    try:
        epoch = conn.execute("PRAGMA user_version").fetchone()[0]
        if type(epoch) is not int or epoch < DERIVATION_FRONTIER_EPOCH:
            return None
        state = _read_derivation_state(conn)
    except (sqlite3.Error, TypeError, ValueError):
        return None
    finally:
        conn.close()
    if state is None or not _sound_line_boundary(state.frontier):
        return None
    # The output end is part of the proof: an unsound one, or one behind the
    # frontier, makes the whole row untrusted rather than silently dropping
    # the decisions it names.
    if state.output_end is not None and (
            not _sound_line_boundary(state.output_end)
            or journal_coordinate_key(state.output_end)
            <= journal_coordinate_key(state.frontier)):
        return None
    return state


_SEGMENT_READ_CHUNK = 256 * 1024


def _open_segment_for_read(seg_path):
    """The single physical read boundary for a journal segment.

    Both read routes go through here — the streaming line reader and the
    prefix hasher — so a test can observe the exact sequence of segment opens
    a pass performs. A per-pass line or byte counter cannot: it stays correct
    while an implementation reopens a segment behind it, which is precisely the
    hidden re-read this session removes (#496 S5 §4.2).

    The cutover's bootstrap-reuse digest and the quota dedupe-index rebuild are
    the module's other two read-only segment scans, and they come through here
    as well, so "every physical read of a segment" is a property a test can
    check rather than a claim in prose. The append path is deliberately NOT
    routed here: it holds a read-write handle of its own for the torn-tail scan.
    """
    return open(seg_path, "rb")


def _open_segment_by_name(name):
    """`_open_segment_for_read` for a segment basename, resolved against the
    journal directory at call time. The prefix hasher's evidence re-read
    (#997 D12) comes through here, so it stays visible at the one seam."""
    return _open_segment_for_read(_cctally_core.JOURNAL_DIR / name)


def _new_prefix_hasher():
    """A `PrefixHashAccumulator` whose evidence re-reads go through the
    segment-read seam (#997 D12). Every streaming pass that captures prefix
    evidence builds its hasher here."""
    return _lib_journal_router.PrefixHashAccumulator(
        open_segment=_open_segment_by_name)


def _iter_segment_lines(seg_path, lo: int, hi: int, *, on_bytes=None):
    """Stream `(basename, absolute-offset, raw-line-without-newline)` for every
    complete line in `[lo, hi)`, holding at most one chunk plus one partial line
    in memory. `hi` is a line boundary (a HW snapshot size or an immutable prior
    segment's full size), so no partial trailing line appears.

    `on_bytes` receives each chunk exactly as it is read, before any line
    splitting. It exists so a caller can reproduce `journal_prefix_hash` from
    the bytes this pass is already reading (#496 S4 §5.2) rather than re-reading
    the segment; it must therefore see the raw `[lo, hi)` range verbatim,
    including a torn trailing partial line that is never yielded.
    """
    name = seg_path.name
    with _open_segment_for_read(seg_path) as fh:
        fh.seek(lo)
        pos = lo
        buf = b""
        buf_at = lo
        while pos < hi:
            data = fh.read(min(_SEGMENT_READ_CHUNK, hi - pos))
            if not data:
                break
            pos += len(data)
            if on_bytes is not None:
                on_bytes(data)
            buf = buf + data if buf else data
            start = 0
            while True:
                nl = buf.find(b"\n", start)
                if nl == -1:
                    break
                yield (name, buf_at + start, buf[start:nl])
                start = nl + 1
            if start:
                buf = buf[start:]
                buf_at += start


def iter_range(cursor, hw, segments=None):
    """Stream `cursor -> HW` across segments in canonical order (spec §5.2.2).

    Prior segments (before HW's) are immutable and read to their full size;
    HW's segment is read only up to the snapshot size, so appends past HW
    belong to the next cycle.

    Streaming, not list-building: a caller that only needs to fold each record
    into a table (the Codex attribution rehydration) must not put a transient
    the size of the whole journal on the hot path. `_read_range` remains the
    materialized form for the ingest cycle, which genuinely needs the batch as
    an indexable sequence (prefix-stop indices address into it).

    `segments` lets a caller supply the enumeration it already took. The fused
    Codex rehydration needs it: it derives per-family range floors as indices
    into a segment list, and those keys only address the same positions the
    traversal yields while both come from ONE enumeration.
    """
    yield from _iter_range_with_segments(
        cursor, hw, list_segments() if segments is None else segments)


def _iter_range_with_segments(cursor, hw, segments, *, on_segment=None,
                              on_bytes=None, on_extent=None, elide=None):
    """`iter_range` over a segment list the CALLER snapshotted (#496 S4 §4).

    `list_segments()` enumerates the journal directory at call time and orders
    bootstrap segments before observation segments, so a bootstrap segment
    appearing mid-rebuild would insert ahead of the high-water segment and shift
    the indices this function addresses by. A rebuild takes ONE snapshot at its
    pinned high-water and drives every pass from it, so two passes of the same
    rebuild cannot disagree about the journal's shape.

    `on_segment(seg, size)` is called for EVERY segment in the range, including
    one this function then skips because it holds no bytes in range:
    `journal_prefix_hash` frames a zero-byte segment, so a hash accumulator has
    to be told it exists. `size` is `max(hi - lo, 0)`, the exact byte count
    `on_bytes` will receive for the segment unless it shrinks under the pass;
    the streamed prefix hash frames the segment header with it (#997 D12).
    `on_bytes` is forwarded to `_iter_segment_lines`.

    `on_extent(seg, lo, hi, stat_result)` is called after this pass has pinned
    the range it will read from that segment, so a caller building a durable
    summary records the extent the pass actually covered rather than one it
    re-stats afterwards (#496 S5b section 5.3).

    `elide(seg, lo, hi, stat_result)` decides whether to SKIP the segment
    entirely — no `_open_segment_for_read`, no bytes, no lines. It runs after
    `on_extent` and instead of `on_segment`, because a skipped segment
    contributes nothing to a hash accumulator that could not compose over it
    anyway (spec section 5.1). Only #496 S5b Stage 4's elision planner supplies
    it; every other caller reads every segment exactly as before.
    """
    hw_seg, hw_size = hw
    if hw_seg not in segments:
        return
    hw_idx = segments.index(hw_seg)
    start_idx, start_off = 0, 0
    if cursor is not None:
        # The unpack sits INSIDE the guard, which is what
        # `_journal_cursor_order_key`'s docstring already claims the two
        # functions do alike: a cursor this enumeration cannot place restarts
        # the pass from the beginning rather than raising. Unreachable today
        # because both loaders validate before calling, and a from-zero pass is
        # always sound because every apply is idempotent on its natural key —
        # but a raise here would turn an unreadable cursor into a failed pass
        # instead of a complete one.
        try:
            cur_seg, cur_off = cursor
            if cur_seg in segments:
                start_idx, start_off = segments.index(cur_seg), int(cur_off)
        except (TypeError, ValueError):
            start_idx, start_off = 0, 0
    for idx in range(start_idx, hw_idx + 1):
        seg = segments[idx]
        seg_path = _cctally_core.JOURNAL_DIR / seg
        lo = start_off if idx == start_idx else 0
        stat_result = None
        if idx == hw_idx:
            hi = hw_size
        else:
            stat_result = os.stat(seg_path)
            hi = stat_result.st_size
        if on_extent is not None or elide is not None:
            if stat_result is None:
                stat_result = os.stat(seg_path)
        if elide is not None and lo == 0 and idx != hw_idx and elide(
                seg, lo, hi, stat_result):
            continue
        if on_extent is not None:
            on_extent(seg, lo, hi, stat_result)
        if on_segment is not None:
            on_segment(seg, max(hi - lo, 0))
        if lo >= hi:
            continue
        yield from _iter_segment_lines(seg_path, lo, hi, on_bytes=on_bytes)


def _read_range(cursor, hw) -> list[tuple[str, int, bytes]]:
    """Materialized `cursor -> HW` (see :func:`iter_range`)."""
    return list(iter_range(cursor, hw))


def _cursor_line_boundary(cursor, hw):
    """``cursor`` moved back to the last complete-line boundary at or before
    it, within the pinned prefix (#946 endpoint check).

    A cursor inside a line or past its segment's pinned size was left by a
    binary that advanced over a torn tail; the line straddling it was never
    consumed, so re-reading from the boundary before it is exactly the safe
    traversal. This supplements the proof-generation invalidation and never
    replaces it: once such a cursor has advanced again to a valid endpoint,
    nothing here can see what it skipped."""
    if cursor is None or hw is None:
        return cursor
    try:
        segment, offset = str(cursor[0]), int(cursor[1])
    except (TypeError, ValueError, IndexError):
        return cursor
    if offset <= 0:
        return cursor
    path = _cctally_core.JOURNAL_DIR / segment
    try:
        limit = (int(hw[1]) if segment == hw[0]
                 else os.path.getsize(path))
    except OSError:
        return cursor
    try:
        boundary = _complete_line_offset(path, min(offset, limit))
    except OSError:
        # The conservative boundary (re-read the segment from its start),
        # exactly what the swallowed read answered before fix round K11.
        boundary = 0
    return cursor if boundary == offset else (segment, boundary)


def _safe_pinned_high_water(high_water, segments=None, sizes=None):
    """The SAFE endpoint of the pinned prefix ``high_water`` (#946; #825/#832
    spec 4.7 revision 2, Codex design-fix-round-3 Q5).

    A traversal consumes only the COMPLETE lines of its pinned prefix. A
    complete malformed line it skips and counts is consumed; an unterminated
    suffix never is, because `_repair_torn_tail` truncates it before the next
    append and writes a record at the truncation point. Advancing past those
    bytes (the raw high water) put the next cursor inside or beyond that
    record, so it was skipped as malformed or never read, and every proof
    derived from the cursor — the derivation frontier, the Codex coverage
    certificate — then certified it consumed.

    So the endpoint is the offset after the last newline at or before the
    pinned size of the high-water segment. Bytes before that newline are
    immutable (a repair truncates only after it), so pinning this boundary
    and then reading up to it reads exactly the lines it names.

    An unconsumed suffix is never jumped to reach a later segment without a
    safe disposition. The one disposition is a SEALED segment: once a later
    segment holds bytes, `_validate_append_target` refuses every append to an
    earlier one (a data-bearing later segment fails closed rather than being
    removed), so an earlier unterminated suffix can never become a record.
    When every later segment is EMPTY, an appender may still remove them and
    write behind the suffix, so the endpoint stays at the last complete line
    of the last data-bearing segment.

    Idempotent: a complete-line boundary maps to itself. ``segments`` and
    ``sizes`` (parallel) let a caller holding the leaf lock pass the listing
    and raw sizes it already pinned."""
    if high_water is None:
        return None
    segment, size = str(high_water[0]), int(high_water[1])
    if segments is None:
        segments = list_segments()
    if segment not in segments:
        return (segment, size)
    index = segments.index(segment)
    journal_dir = _cctally_core.JOURNAL_DIR
    if size > 0:
        try:
            # A repair may have truncated the segment below a size pinned
            # earlier; the bytes past its current end are gone, and the
            # boundary search must not read past them.
            size = min(size, os.path.getsize(journal_dir / segment))
        except OSError:
            return (segment, size)
        try:
            return (segment, _complete_line_offset(journal_dir / segment, size))
        except OSError:
            # The conservative endpoint: nothing of the segment is consumed.
            return (segment, 0)
    for earlier in range(index - 1, -1, -1):
        name = segments[earlier]
        try:
            raw = (int(sizes[earlier]) if sizes is not None
                   else os.path.getsize(journal_dir / name))
        except (OSError, IndexError, TypeError, ValueError):
            return (segment, 0)
        if raw <= 0:
            continue
        try:
            complete = _complete_line_offset(journal_dir / name, raw)
        except OSError:
            complete = 0
        return (segment, 0) if complete == raw else (name, complete)
    return (segment, 0)


def journal_safe_high_water() -> "tuple[str, int] | None":
    """`journal_high_water` reduced to its safe complete-line endpoint
    (`_safe_pinned_high_water`): what the ingest cycle consumes through, and
    what a derivation proof's output end names (spec 4.7 revision 2) —
    never a raw size.

    The reduction reads the pinned segment after the snapshot. Bytes before
    its last newline at snapshot time never change; if a repair and an
    append land in between, the newline found can only end a COMPLETE
    record written since, which the traversal then reads whole. It calls
    `journal_high_water` through the module so the one snapshot seam tests
    use to stage an append race stays the one this cycle takes."""
    return _safe_pinned_high_water(journal_high_water())


def journal_prefix_hash(high_water) -> "str | None":
    """Hash exact raw segment bytes through one canonical high-water.

    The framing is durable: per segment, the 4-byte big-endian name length, the
    name, the 8-byte big-endian data length, then the data. These digests are
    recorded inside `journal_protocol_resolution` payloads, so a change to the
    framing invalidates every acknowledgement already written.
    """
    if high_water is None:
        return None
    digest = hashlib.sha256()
    found = False
    for segment in list_segments():
        path = _cctally_core.JOURNAL_DIR / segment
        size = high_water[1] if segment == high_water[0] else path.stat().st_size
        with _open_segment_for_read(path) as handle:
            data = handle.read(size)
        if len(data) != size:
            raise OSError(f"journal segment changed while reading: {segment}")
        name = segment.encode("utf-8")
        digest.update(len(name).to_bytes(4, "big"))
        digest.update(name)
        digest.update(len(data).to_bytes(8, "big"))
        digest.update(data)
        if segment == high_water[0]:
            found = True
            break
    if not found:
        raise OSError(
            f"journal high-water segment is unavailable: {high_water[0]}"
        )
    return "sha256:" + digest.hexdigest()


def _capture_protocol_prefix_evidence(
    record, prior_high_water, evidence, hasher=None
) -> None:
    """Capture the actual raw prefix immediately preceding one audit record.

    `hasher` is a `_lib_journal_router.PrefixHashAccumulator` fed by the caller's
    streaming pass. When supplied, the digest comes from bytes that pass has
    already read; otherwise `journal_prefix_hash` re-reads the whole prefix from
    disk, which is what the streaming callers exist to avoid (#496 S4 §5.2). The
    two produce the identical durable digest.
    """
    if (
        record.get("t") == "op"
        and isinstance(record.get("payload"), dict)
        and record["payload"].get("kind")
        in _lib_journal.PROTOCOL_RESOLUTION_KINDS
    ):
        digest = (
            hasher.digest_at(prior_high_water) if hasher is not None
            else journal_prefix_hash(prior_high_water)
        )
        evidence.append((prior_high_water, digest))


def _admitted_prefix_evidence(evidence, owners, slots) -> list:
    """The raw-prefix evidence of the resolution records admission kept
    (#825/#832 fix round C, 825-832-CD2-005).

    A reader that captures evidence during its pass and applies admission
    after it must exclude a record and its evidence TOGETHER: the selector
    binds evidence to resolutions one-for-one, so the evidence of an excluded
    previous-release acknowledgement past the cutover would pair with no
    admitted resolution and fail selection (`JournalProtocolError`) for every
    current maintenance command. ``owners`` is parallel to ``evidence``: the
    slot index of the record each entry was captured for. The digests
    themselves still cover the complete physical prefix."""
    kept = []
    for item, index in zip(evidence, owners):
        slot = slots[index]
        if isinstance(slot, dict) and slot.get("t") != (
                _lib_account_protocol.EXCLUDED_PLACEHOLDER_TYPE):
            kept.append(item)
    return kept


# --------------------------------------------------------------------------
# cache leg — Codex quota obs -> cache.db quota_window_snapshots (spec §5.2
# step 3, Task 7 Item 2). Runs BEFORE the stats BEGIN IMMEDIATE, under the
# global cache writer flock followed by `cache.db.codex.lock` (lock-order law:
# flocks precede SQLite write transactions). The journal Codex quota obs are the
# DURABLE truth (§1 latent data-loss hole — the source rollout JSONL
# evaporates); this leg re-materializes the disposable cache.db index from them,
# idempotently
# (INSERT OR IGNORE on the natural key). Distinct from the direct cache write in
# `sync_codex_cache._write_codex_file_batch` (kept byte-identical, Item 1) — the
# two converge on the same rows.
# --------------------------------------------------------------------------

_QUOTA_OBS_KIND = "quota_window_snapshot"

_QUOTA_SNAPSHOT_INSERT_LEGACY = (
    "INSERT OR IGNORE INTO quota_window_snapshots "
    "(source, source_root_key, source_path, line_offset, captured_at_utc, "
    " observed_slot, logical_limit_key, limit_id, limit_name, window_minutes, "
    " used_percent, resets_at_utc, plan_type, individual_limit_json, "
    " reached_type, observed_model, account_key) "
    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
)

_QUOTA_SNAPSHOT_INSERT = (
    "INSERT OR IGNORE INTO quota_window_snapshots "
    "(source, source_root_key, source_path, line_offset, captured_at_utc, "
    " observed_slot, logical_limit_key, limit_id, limit_name, window_minutes, "
    " used_percent, resets_at_utc, plan_type, individual_limit_json, "
    " reached_type, observed_model, account_key, canonical_resets_at_utc) "
    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
)

_QUOTA_SNAPSHOT_COLS = (
    "source", "source_root_key", "source_path", "line_offset", "captured_at_utc",
    "observed_slot", "logical_limit_key", "limit_id", "limit_name",
    "window_minutes", "used_percent", "resets_at_utc", "plan_type",
    "individual_limit_json", "reached_type", "observed_model",
)


def _quota_snapshot_values(rec: dict, anchor: "str | None" = None) -> tuple:
    """Build the INSERT values tuple for one Codex quota obs. account_key (#341)
    rides the obs TOP-LEVEL ``account`` field (obs stamp shape), not the payload,
    so an unstamped/sentinel obs re-materializes cache.db with NULL account_key
    (``NULL ≡ unattributed`` on the read path). first-stamp-wins via the
    ``INSERT OR IGNORE`` natural key — account_key is a stamped attribute, never
    part of the identity.

    ``anchor`` is the #416 §4.2 canonical reset. It is NOT journaled: it is a
    property of the observation's POPULATION, not of the observation, so it is
    re-resolved by whichever writer materializes the row. NULL leaves every
    reader on the raw-reset fallback, i.e. exactly today's behaviour."""
    p = rec.get("payload") or {}
    return (
        tuple(p.get(col) for col in _QUOTA_SNAPSHOT_COLS)
        + (rec.get("account"), anchor)
    )


def _is_codex_quota_obs(rec: dict) -> bool:
    return (
        rec.get("t") == "obs"
        and rec.get("provider") == "codex"
        and (rec.get("payload") or {}).get("kind") == _QUOTA_OBS_KIND
    )


#: The byte prefilter for `codex_journal_history_sources`, on the argument
#: `_FILE_ACCOUNT_KIND_MARKER` states: the canonical encoder never escapes an
#: ASCII kind token, so every genuine observation carries it verbatim.
_QUOTA_OBS_KIND_MARKER = f'"{_QUOTA_OBS_KIND}"'.encode("ascii")


def _codex_journal_history_evidence(paths, *, identities=(), capture=False):
    """One off-hook streaming pass for Task10 provenance and retained facts.

    Public callers keep the path-only Interface. The provenance drain also
    retains matching observations as raw bytes and matching file decisions,
    in canonical journal order, for per-identity admitted application. No
    SQLite connection or cache lock is held during this preparation.
    """
    wanted, identities = {str(p) for p in paths}, set(identities)
    hw = journal_safe_high_water()
    found, quotas, decisions = set(), {}, {}
    if hw is None or not wanted:
        return frozenset(), hw, quotas, decisions
    for _seg, _off, raw in iter_range(None, hw, list_segments()):
        quota_line = _QUOTA_OBS_KIND_MARKER in raw
        decision_line = capture and _FILE_ACCOUNT_KIND_MARKER in raw
        if not (quota_line or decision_line):
            continue
        rec = _lib_journal.decode_line(raw)
        if rec is None:
            continue
        if _is_codex_quota_obs(rec):
            path = (rec.get("payload") or {}).get("source_path")
            if path in wanted:
                found.add(path)
                if capture:
                    quotas.setdefault(path, []).append(raw)
                elif len(found) == len(wanted):
                    break
        elif decision_line and _is_codex_file_account_op(rec):
            identity = (rec.get("payload") or {}).get("file_identity")
            if identity in identities:
                decisions.setdefault(identity, []).append(rec)
    return frozenset(found), hw, quotas, decisions


def codex_journal_history_sources(paths):
    """Which paths retained Codex quota observations name, and the safe HW.

    The two-value public Interface is unchanged. Matching by source path
    alone over-matches conservatively: live authentication never reconstructs
    a journal-retained historical stamp.
    """
    found, hw, _quotas, _decisions = _codex_journal_history_evidence(paths)
    return found, hw


# --------------------------------------------------------------------------
# #416: the second family this leg carries — the durable Codex attribution
# decision (`codex_file_account` op, spec §3.3). It shares the leg rather than
# getting its own applier because `run_stats_ingest` invokes exactly ONE applier
# and truncates the batch afterwards, while an applier commits everything it
# handled BEFORE returning a stop index. Two independent prefix-stopping
# appliers could therefore commit past each other's stop, exposing suffix
# effects beyond the retained prefix and violating the scalar-cursor rule
# (docs/journal-gotchas.md; #416 review F1).
# --------------------------------------------------------------------------

_FILE_ACCOUNT_OP_KIND = "codex_file_account"
# Byte prefilter for the streamed replay: the canonical encoder is
# `json.dumps(..., ensure_ascii=False)`, which never escapes an ASCII token, so
# every genuine op carries the kind verbatim.
_FILE_ACCOUNT_KIND_MARKER = f'"{_FILE_ACCOUNT_OP_KIND}"'.encode("ascii")

# FIRST-WINS at a contended primary key (Slice 1 closeout review C1). Spec §3.3
# — "a mid-file account change appends a second range-qualified op; the first is
# never rewritten" — and §3.5 — "a genuine correction is expressed as an explicit
# new range decision, not by mutating history". Ops apply in journal order, so
# `DO NOTHING` retains the FIRST decision at that key.
#
# This reverses the fix-round's last-op-wins. The #374 concern that motivated it
# (a fold applier is an inserter, not a convergence operator) does not apply
# here, because the path that must converge — `cache-sync --rebuild` — runs
# `rehydrate_codex_file_accounts(authoritative=True)`, which DELETEs the table
# before replaying. After an authoritative clear, `DO NOTHING` is first-WINS on
# an empty table, not a no-op, so clear-then-replay still repairs a drifted row
# (pinned by `test_authoritative_replay_still_repairs_a_drifted_row`).
#
# Last-op-wins was actively wrong on the one path where duplicates are
# reachable: a failed rehydration lets the walk re-decide from the live
# `auth.json` and mint a second op at the same key (plan candidate 10). Under
# last-op-wins the documented remedy would then CEMENT that newer
# live-auth-derived value rather than restore the original — the inverse of
# acceptance criterion 4. The disagreement is REPORTED (see
# `_apply_file_account_records`) rather than applied silently.
#
# `OR IGNORE` is deliberate, exactly as on `_QUOTA_SNAPSHOT_UPSERT`: SQLite
# gives the named upsert clause precedence for the conflict it names, so the
# first-wins policy is unaffected, while a record violating some OTHER
# constraint is dropped instead of raising — an `IntegrityError` here would
# prefix-stop `_cache_applier`, and the scalar cursor could never advance past
# that record, wedging the whole journal ingest cycle for every provider.
_FILE_ACCOUNT_INSERT = (
    "INSERT OR IGNORE INTO codex_file_accounts "
    "(file_identity, incarnation, from_offset, root_scope, account_key, "
    " decided_at_utc) "
    "VALUES (?,?,?,?,?,?) "
    "ON CONFLICT(file_identity, incarnation, from_offset) DO NOTHING"
)

# The incarnation high-water rides the same replay. MAX-set, never an increment,
# so replaying the same op converges instead of drifting.
#
# `OR IGNORE` for the same reason its sibling carries it (closeout review C2):
# an `IntegrityError` raised HERE prefix-stops `_cache_applier` just as surely,
# and the scalar cursor then never advances past the record. The named upsert
# clause still takes precedence for the primary-key conflict, so the MAX-set
# convergence is unaffected. `_apply_file_account_records` additionally refuses
# to reach this statement for a record the map insert dropped, so the two guards
# are belt-and-suspenders over disjoint failure modes: this one covers any
# constraint the incarnation table might gain that the map table lacks.
#
# #901 §5.3c (W8): the MAX-set writes only when the incarnation advances, like
# its ingest twin `_cctally_cache.set_codex_file_incarnation`, so replaying a
# decision the store already holds issues no write.
_FILE_INCARNATION_INSERT = (
    "INSERT OR IGNORE INTO codex_file_incarnations "
    "(file_identity, incarnation, updated_at_utc) "
    "VALUES (?,?,?) "
    "ON CONFLICT(file_identity) DO UPDATE SET "
    "  incarnation = excluded.incarnation, "
    "  updated_at_utc = excluded.updated_at_utc "
    "WHERE excluded.incarnation > codex_file_incarnations.incarnation"
)


def _is_codex_file_account_op(rec: dict) -> bool:
    return (
        rec.get("t") == "op"
        and (rec.get("payload") or {}).get("kind") == _FILE_ACCOUNT_OP_KIND
    )


def _file_account_values(rec: dict) -> tuple:
    """INSERT values for one attribution decision.

    ``account_key`` is read with ``.get`` because the stably-absent sentinel
    OMITS the field (two-shaped stamp), and the absence must materialize as SQL
    NULL — the literal string is never stored.
    """
    p = rec.get("payload") or {}
    return (
        p.get("file_identity"), p.get("incarnation"), p.get("from_offset"),
        p.get("root_scope"), p.get("account_key"), rec.get("at"),
    )


# --------------------------------------------------------------------------
# #500: the third family this leg carries — the operator's durable attribution
# of one recorded Codex quota window group to one account (spec §5, §6.1). It
# shares the leg for the same reason the attribution map does: `run_stats_ingest`
# invokes exactly ONE applier and truncates the batch afterwards, so a second
# independent prefix-stopping applier could commit past this one's stop.
# --------------------------------------------------------------------------

_WINDOW_ATTRIBUTION_KIND = _lib_journal.WINDOW_ATTRIBUTION_KIND
_WINDOW_ATTRIBUTION_RETRACT_KIND = _lib_journal.WINDOW_ATTRIBUTION_RETRACT_KIND
# Byte prefilter for the streamed replay, exactly as the file-account family
# uses: the canonical encoder is `json.dumps(..., ensure_ascii=False)`, which
# never escapes an ASCII token, so a genuine op carries the kind verbatim. The
# assertion kind is a PREFIX of the retraction kind, so one marker matches both.
_WINDOW_ATTRIBUTION_KIND_MARKER = f'"{_WINDOW_ATTRIBUTION_KIND}'.encode("ascii")

# FIRST-WINS on the op id, which is a content digest — so a duplicate line is
# byte-identical and the insert is a genuine no-op rather than a silent
# overwrite. `OR IGNORE` for the same reason both attribution-map statements
# carry it: an `IntegrityError` raised here prefix-stops `_cache_applier`, and
# the scalar cursor could then never advance past that record.
#
# `OR IGNORE` suppresses EVERY constraint violation, not only the op-id
# conflict, so it cannot be the gate on a malformed record: the cursor advances
# past that record in the same transaction, which makes the drop permanent.
# `_window_attribution_defect` runs BEFORE the statement and routes such a
# record to a counted, reported skip instead — the silence removed, the
# tolerance kept (review finding F2).
_WINDOW_ATTRIBUTION_INSERT = (
    "INSERT OR IGNORE INTO codex_window_attributions "
    "(op_id, account_key, source_root_key, logical_limit_key, observed_slot, "
    " window_minutes, raw_resets_at_utc, canonical_resets_at_utc, "
    " asserted_at_utc) "
    "VALUES (?,?,?,?,?,?,?,?,?) "
    "ON CONFLICT(op_id) DO NOTHING"
)

# A retraction stamps only assertions that are not already retracted, so replay
# is order-deterministic and idempotent: the FIRST tombstone in journal order
# owns the row, and re-running the same prefix changes nothing.
_WINDOW_ATTRIBUTION_RETRACT_UPDATE = (
    "UPDATE codex_window_attributions SET retracted_by_op_id = ? "
    "WHERE op_id = ? AND retracted_by_op_id IS NULL"
)


class CodexWindowAttributionReplayFailed(RuntimeError):
    """The #500 attribution replay could not materialize its records.

    Typed rather than bare so the quota cache leg can distinguish it from an
    ordinary SQLite write failure and report `attributionReplayFailed`, which
    lands in `stats_quota_projection_state.incomplete` inside the publication
    transaction. The surrounding rebuild code deliberately flattens failures
    into logged no-ops (spec §6.2), so a replay failure that was NOT typed and
    routed here would be published as a complete projection that silently omits
    the operator's attribution.
    """


def _is_codex_window_attribution_op(rec: dict) -> bool:
    return (
        rec.get("t") == "op"
        and (rec.get("payload") or {}).get("kind") == _WINDOW_ATTRIBUTION_KIND
    )


def _is_codex_window_attribution_retract_op(rec: dict) -> bool:
    return (
        rec.get("t") == "op"
        and (rec.get("payload") or {}).get("kind")
        == _WINDOW_ATTRIBUTION_RETRACT_KIND
    )


def _is_codex_window_attribution_record(rec: dict) -> bool:
    return (
        _is_codex_window_attribution_op(rec)
        or _is_codex_window_attribution_retract_op(rec)
    )


#: Payload fields an assertion row cannot be built without. Each is NOT NULL in
#: `codex_window_attributions`, and the builder already refuses to mint an op
#: that omits one — so a record missing any of them is damaged, not merely old.
_WINDOW_ATTRIBUTION_REQUIRED_TEXT = (
    "account_key", "source_root_key", "logical_limit_key", "observed_slot",
)


def _window_attribution_defect(rec: dict) -> "str | None":
    """Why this record cannot be materialized, or `None` when it is sound.

    Runs BEFORE the INSERT, because `OR IGNORE` cannot distinguish a duplicate
    op id (a genuine no-op) from a NOT NULL violation (a permanent silent
    drop). The two shapes that motivated it, review finding F2:

      * a payload missing a required field inserts nothing, raises nothing and
        leaves `asserted` at 0, so the batch looks like a clean no-op;
      * `raw_resets_at_utc: null` is WORSE — `json.dumps(None)` is the literal
        text `null`, which satisfies NOT NULL, so the row lands and
        `load_active_window_attributions` then skips it as undecodable. The
        assertion is durable, dormant and invisible.

    Returns a short reason rather than a bool so the caller can name the defect
    in its diagnostic instead of reporting an anonymous count.
    """
    if not isinstance(rec.get("id"), str) or not rec.get("id"):
        return "record carries no op id"
    if not isinstance(rec.get("at"), str) or not rec.get("at"):
        return "record carries no `at` instant"
    payload = rec.get("payload")
    if not isinstance(payload, dict):
        return "record carries no payload"
    for field in _WINDOW_ATTRIBUTION_REQUIRED_TEXT:
        value = payload.get(field)
        if not isinstance(value, str) or not value:
            return f"payload field {field!r} is missing or not a non-empty string"
    minutes = payload.get("window_minutes")
    if not isinstance(minutes, int) or isinstance(minutes, bool):
        return "payload field 'window_minutes' is missing or not an integer"
    witnesses = payload.get("raw_resets_at_utc")
    if not isinstance(witnesses, list) or not witnesses:
        return ("payload field 'raw_resets_at_utc' is missing or not a "
                "non-empty list")
    for witness in witnesses:
        if not isinstance(witness, str) or not witness:
            return "payload field 'raw_resets_at_utc' holds a non-string witness"
    if _is_codex_window_attribution_retract_op(rec):
        targets = payload.get("retracted_assertion_ids")
        if not isinstance(targets, list) or not targets:
            return ("payload field 'retracted_assertion_ids' is missing or "
                    "not a non-empty list")
        for target in targets:
            if not isinstance(target, str) or not target:
                return ("payload field 'retracted_assertion_ids' holds a "
                        "non-string assertion id")
    return None


def _report_window_attribution_skips(skipped: int, *,
                                     quiet: bool = False) -> None:
    """One stderr line for a run of replayed attribution records that were
    STRUCTURALLY INVALID and therefore not applied (review finding F2).

    The journal is append-only and the builders refuse every shape
    `_window_attribution_defect` rejects, so reaching this line means a journal
    line was damaged or hand-edited. The record is skipped rather than raised
    on for the reason its `OR IGNORE` sibling exists: an `IntegrityError` here
    would prefix-stop the ingest cycle forever on one bad record. What is
    removed is the silence, not the tolerance.

    Every call site must invoke this AFTER its commit, the rule
    `_report_file_account_conflicts` states: a rolled-back transaction applied
    nothing, so a line printed from inside it would describe a skip on a cycle
    that is about to be retried.

    `quiet` is the reconciliation's caller, exactly as it is for the sibling.
    """
    if skipped > 0 and not quiet:
        print(
            f"[ingest] codex window attribution replay skipped {skipped} "
            "structurally invalid record(s); each is missing a field the "
            "assertion cannot be built without, so no attribution was applied "
            "for it — re-record the attribution, and report the journal damage "
            "if it recurs",
            file=sys.stderr,
        )


def _window_attribution_values(rec: dict) -> tuple:
    """INSERT values for one assertion.

    `raw_resets_at_utc` is stored as canonical JSON — the same separators and
    key order the journal encoder uses — so the stored text is byte-stable
    across replays and a reader can decode it back to the exact witness list.
    """
    p = rec.get("payload") or {}
    witnesses = p.get("raw_resets_at_utc")
    return (
        rec.get("id"),
        p.get("account_key"),
        p.get("source_root_key"),
        p.get("logical_limit_key"),
        p.get("observed_slot"),
        p.get("window_minutes"),
        json.dumps(witnesses, separators=(",", ":"), sort_keys=True,
                   ensure_ascii=False),
        p.get("canonical_resets_at_utc"),
        rec.get("at"),
    )


def _apply_window_attribution_records(cache, records) -> "tuple[int, int, int]":
    """Materialize `codex_window_attribution` / `..._retract` ops into an OPEN
    cache.db transaction; return `(asserted, retracted, skipped)` — how many
    assertion rows were ABSENT before and actually landed, how many assertions a
    retraction in this batch tombstoned, and how many records were structurally
    invalid and therefore not applied at all.

    Never opens or commits a transaction itself: every call site owns the flocks
    and the single `BEGIN IMMEDIATE`, so the attribution family stays atomic
    with the quota rows and the attribution map beside it.

    Records apply in the order given, which is journal order at every call site.
    That is what makes a retraction reach the assertion it names: the assertion
    was recorded first, so its row exists by the time the tombstone runs.

    A record `_window_attribution_defect` rejects is SKIPPED and counted rather
    than inserted or raised on (review finding F2). Raising would prefix-stop
    the ingest cycle forever on one damaged line, and inserting is what produced
    the permanently dormant `raw_resets_at_utc = 'null'` row. Every caller must
    pass the count to `_report_window_attribution_skips` after its commit.

    Any OTHER failure is re-raised as `CodexWindowAttributionReplayFailed` so
    the rebuild's quota leg reports an incomplete projection rather than
    flattening it into a successful publish (spec §6.2).
    """
    asserted = retracted = skipped = 0
    try:
        for rec in records:
            # Kind first, so a record of some other family that reached this
            # list is ignored as before rather than counted as damaged.
            if not _is_codex_window_attribution_record(rec):
                continue
            if _window_attribution_defect(rec) is not None:
                skipped += 1
                continue
            if _is_codex_window_attribution_op(rec):
                before = cache.total_changes
                cache.execute(_WINDOW_ATTRIBUTION_INSERT,
                              _window_attribution_values(rec))
                if cache.total_changes > before:
                    asserted += 1
                continue
            if not _is_codex_window_attribution_retract_op(rec):
                continue
            payload = rec.get("payload") or {}
            targets = payload.get("retracted_assertion_ids") or ()
            for target in targets:
                before = cache.total_changes
                cache.execute(_WINDOW_ATTRIBUTION_RETRACT_UPDATE,
                              (rec.get("id"), target))
                if cache.total_changes > before:
                    retracted += 1
        if asserted or retracted:
            # #500 §8.3: the semantic revision the quota projection certificate
            # binds. Advanced HERE and only here, in the same transaction as the
            # rows, so a certificate can never claim to have been computed
            # against attributions this replay had not yet applied. Deliberately
            # not the journal replay cursor, which advances on all traffic and
            # would invalidate the quota projection continuously.
            import _cctally_cache as _cc

            _cc.bump_codex_window_attribution_revision(cache)
            # #980 D3: the reconciliation these rows require is owed, in the
            # same transaction. `attribution` ONLY, never `model`: resolution
            # updates a NULL `observed_model` through the accounting `model`
            # at the row's `(source_path, line_offset)` and never reads the
            # account, so an attribution cannot create resolvable work. Arming
            # `model` here fenced the projection on every `account attribute`
            # for as long as any permanently unresolvable NULL row existed.
            _cc.add_codex_finalization_debt(cache, attribution=True)
    except CodexWindowAttributionReplayFailed:
        raise
    except Exception as exc:
        raise CodexWindowAttributionReplayFailed(
            f"could not replay a Codex window attribution record: {exc}"
        ) from exc
    return asserted, retracted, skipped


def _apply_file_account_records(cache, records) -> "tuple[int, int]":
    """Materialize the given ``codex_file_account`` ops into an OPEN cache.db
    transaction; return ``(restored, conflicts)`` — how many rows were ABSENT
    before and actually landed (a genuine restore) and how many CONTRADICTED a
    different account already recorded at the same primary key (and were
    therefore declined, first-wins). Never opens or commits a transaction itself
    — every call site owns the flocks and the single ``BEGIN IMMEDIATE`` so the
    two families stay atomic.

    ``restored`` deliberately excludes a no-op replay of a row that is already
    present and already says the same thing. The rehydration re-reads the ops
    its OWN previous sync appended (the cursor is snapshotted before the walk,
    which is exactly what recovers a failed write), so counting those would
    make every second sync claim to have rehydrated something — and that claim
    is printed on stderr, where several golden harnesses read it.

    The ``prior is None`` probe is NOT sufficient on its own to call a record
    restored (closeout review C3): ``_FILE_ACCOUNT_INSERT`` carries ``OR
    IGNORE``, so a record violating some OTHER constraint is silently dropped
    and nothing was restored at all. ``total_changes`` after the statement is
    the only honest witness. A dropped record must also NOT raise the
    incarnation high-water — an inflated counter is the DANGEROUS direction,
    because ranges resolve at exactly the walk's current incarnation, so the
    range list comes back empty, ``covered`` is False, and a plain sync falls
    straight through to the live ``auth.json``.

    Both counts are returned rather than printed here because this is called
    once per record by the streamed rehydration; the caller collapses a run
    into one line AFTER its commit (closeout review C5) — a rollback must not
    leave the operator told about a decline that never happened."""
    restored = conflicts = 0
    for rec in records:
        values = _file_account_values(rec)
        prior = cache.execute(
            "SELECT account_key FROM codex_file_accounts "
            "WHERE file_identity = ? AND incarnation = ? AND from_offset = ?",
            values[:3],
        ).fetchone()
        before = cache.total_changes
        cache.execute(_FILE_ACCOUNT_INSERT, values)
        landed = cache.total_changes > before
        if prior is None:
            if not landed:
                # Dropped by a constraint the map table carries and the
                # incarnation table does not (`root_scope`, `decided_at_utc`).
                # Nothing was restored and nothing may be advanced.
                continue
            restored += 1
        elif prior[0] != values[4]:
            conflicts += 1
        cache.execute(_FILE_INCARNATION_INSERT, (values[0], values[1], values[5]))
    if restored:
        # #980 D3: a restored decision can move an account baseline, so the
        # reconciliation it requires is owed, in the caller's transaction.
        # `attribution` only: an account decision cannot make a NULL
        # `observed_model` resolvable (see `_apply_window_attribution_records`).
        import _cctally_cache as _cc

        _cc.add_codex_finalization_debt(cache, attribution=True)
    return restored, conflicts


def _report_file_account_conflicts(conflicts: int, *, quiet: bool = False) -> None:
    """One stderr line for a run of replayed decisions that contradicted a
    different account already recorded at the same
    ``(file_identity, incarnation, from_offset)`` and were therefore DECLINED
    (first-wins, spec §3.3). Two ops at one primary key means one of them was
    minted without seeing the other, which is a real (if rare) condition with a
    real remedy, so it is reported rather than applied silently — the #374 rule.

    Every call site must invoke this AFTER its commit (closeout review C5): a
    rolled-back transaction applied nothing, so reporting from inside it would
    tell the operator about a decline that did not happen.

    ``quiet`` is the reconciliation's caller. That path is reachable from an
    ordinary command, where acceptance criterion 10 requires no new stderr
    line; the same decline is still reported by the ingest and rebuild paths
    that own the remedy this line names."""
    if conflicts > 0 and not quiet:
        print(
            f"[ingest] codex attribution replay declined {conflicts} "
            "contradicting decision(s); the first journalled decision for each "
            "byte range is retained; run "
            "`cctally cache-sync --source codex --rebuild` if the "
            "attribution still looks wrong",
            file=sys.stderr,
        )


# --------------------------------------------------------------------------
# #416 spec §3.5 (review F5): which record is AUTHORITATIVE.
#
# "The journal always wins" is the wrong authority. Journaled quota obs are
# deduplicated on a natural key that EXCLUDES the account
# (`_codex_quota_natural_key`) and later records for that key are discarded by
# `append_record`, so the retained observation is FIRST-STAMP-WINS and may
# preserve the known late-ingest guess — bytes written under one login but
# ingested after a switch (spec §1.7). An unconditional upsert from it would
# overwrite a corrected file-range decision.
#
# Precedence: the durable file/range DECISION is authoritative; the observation
# stamp is used only where no range decision covers those bytes. Where the two
# disagree the row keeps the decision and the disagreement is REPORTED rather
# than silently applied — a genuine correction is expressed as an explicit new
# range decision, never by mutating history.
# --------------------------------------------------------------------------

# Converging form, used ONLY for a row whose bytes a decision covers. Repeating
# a deterministic DO UPDATE is idempotent, which is what preserves crash-replay;
# an uncovered obs keeps the first-write-wins INSERT OR IGNORE above.
#
# `INSERT OR IGNORE` is RETAINED here, not replaced by a plain `INSERT`. SQLite
# gives the upsert clause precedence for the conflict it names, so the targeted
# `DO UPDATE` still fires and convergence is unaffected — while every OTHER
# constraint on `quota_window_snapshots` (four CHECKs and several NOT NULLs)
# keeps the silent-drop tolerance the uncovered path has. Without it a violating
# record raises `IntegrityError`, `_cache_applier` catches it as `sqlite3.Error`
# and prefix-stops, and the scalar cursor can never advance past that record —
# so ONE permanently-violating row would wedge the whole journal ingest cycle
# forever, for every provider, not just Codex.
_QUOTA_SNAPSHOT_UPSERT_CLAUSE = (
    " ON CONFLICT(source, source_path, line_offset, logical_limit_key) "
    "DO UPDATE SET account_key = excluded.account_key "
    "WHERE quota_window_snapshots.account_key IS NOT excluded.account_key"
)

_QUOTA_SNAPSHOT_UPSERT = _QUOTA_SNAPSHOT_INSERT + _QUOTA_SNAPSHOT_UPSERT_CLAUSE

# The natural key of `_QUOTA_SNAPSHOT_UPSERT_CLAUSE`, read before a replay
# inserts (#901 W11): `(source, source_path, line_offset, logical_limit_key)`.
_QUOTA_SNAPSHOT_STORED_ACCOUNT = (
    "SELECT account_key FROM quota_window_snapshots "
    "WHERE source = ? AND source_path = ? AND line_offset = ? "
    "AND logical_limit_key = ?"
)
_QUOTA_SNAPSHOT_UPSERT_LEGACY = (
    _QUOTA_SNAPSHOT_INSERT_LEGACY + _QUOTA_SNAPSHOT_UPSERT_CLAUSE
)


class _CodexAttributionOracle:
    """Resolve ``(root_scope, source_path, line_offset)`` to the authoritative
    decision, memoised per file for one transaction.

    The map is keyed on the durable file identity, not on the path, so the path
    is turned into an identity through the SAME rule discovery used
    (``_cctally_cache._codex_stored_identity_path``: root-aware selection, then
    the shared identity rule, so a compressed, symlinked or archived container
    reaches the identity its ingest recorded — #970 spec 5.4). When that lookup
    cannot be made — the sibling is unavailable, or the map holds MORE THAN ONE
    incarnation for the file — the oracle DECLINES. Declining matters most for
    the multi-incarnation case: a truncation reuses offsets from zero, so an
    observation's byte offset no longer identifies which incarnation it belongs
    to, and guessing would attribute pre-truncation bytes to the replacement
    file's account. Declining falls back to the observation stamp, which is
    exactly the documented "no range decision covers those bytes" branch.
    """

    def __init__(self, cache):
        self._cache = cache
        self._cache_by_path: dict = {}
        self._canonicalize = None
        self._available = None

    def _ensure_loaded(self) -> bool:
        if self._available is not None:
            return self._available
        try:
            probe = self._cache.execute(
                "SELECT 1 FROM codex_file_accounts LIMIT 1").fetchone()
        except sqlite3.Error:
            self._available = False
            return False
        if probe is None:
            self._available = False
            return False
        try:
            import _cctally_cache as _cc
            from _lib_source_identity import codex_file_key
        except Exception:  # pragma: no cover — sibling unavailable
            self._available = False
            return False
        # The configured roots are resolved once per oracle (one transaction),
        # never per observation.
        try:
            roots = _cc._codex_provider_roots()
        except Exception:  # pragma: no cover — roots unresolvable: decline
            self._available = False
            return False
        self._canonicalize = (
            lambda path: _cc._codex_stored_identity_path(path, roots),
            codex_file_key)
        self._available = True
        return True

    def _ranges_for(self, root_scope, source_path):
        key = (root_scope, source_path)
        if key in self._cache_by_path:
            return self._cache_by_path[key]
        ranges: list = []
        canonical, file_key = self._canonicalize
        try:
            identity = file_key(root_scope, str(canonical(pathlib.Path(source_path))))
        except Exception:
            self._cache_by_path[key] = ranges
            return ranges
        rows = self._cache.execute(
            "SELECT DISTINCT incarnation FROM codex_file_accounts "
            "WHERE file_identity = ?", (identity,)).fetchall()
        if len(rows) == 1:
            ranges = [
                (int(r[0]), r[1]) for r in self._cache.execute(
                    "SELECT from_offset, account_key FROM codex_file_accounts "
                    "WHERE file_identity = ? AND incarnation = ? "
                    "ORDER BY from_offset ASC", (identity, int(rows[0][0])))
            ]
        self._cache_by_path[key] = ranges
        return ranges

    def resolve(self, rec) -> "tuple[bool, str | None]":
        """``(covered, account_key)`` for one quota obs."""
        if not self._ensure_loaded():
            return False, None
        payload = rec.get("payload") or {}
        root_scope = payload.get("source_root_key")
        source_path = payload.get("source_path")
        offset = payload.get("line_offset")
        if not root_scope or not source_path or offset is None:
            return False, None
        covered, account_key = False, None
        for from_offset, decided in self._ranges_for(root_scope, source_path):
            if from_offset > offset:
                break
            covered, account_key = True, decided
        return covered, account_key


def _cache_has_anchor_column(cache) -> bool:
    """Whether this cache.db carries ``quota_window_snapshots.canonical_resets_at_utc``.

    Probed rather than assumed. This leg opens cache.db RAW (no dispatcher, no
    schema apply), so it can meet a cache that has not yet gained the column. A
    column-count mismatch would raise ``sqlite3.OperationalError``, which
    ``_cache_applier`` catches as a write failure and turns into a PREFIX-STOP —
    and the scalar cursor could then never advance past that record, wedging the
    journal ingest cycle for every provider. Same reasoning as the ``OR IGNORE``
    on ``_FILE_ACCOUNT_INSERT``; the walk's own writer needs no such guard
    because it only ever runs on a dispatcher-opened connection.
    """
    try:
        return "canonical_resets_at_utc" in {
            str(row[1]) for row in cache.execute(
                "PRAGMA table_info(quota_window_snapshots)")
        }
    except sqlite3.Error:  # pragma: no cover — unreadable schema
        return False


def _codex_anchor_resolver(cache):
    """A ``CodexResetAnchorResolver`` over this connection, or ``None`` when the
    sibling is unavailable. Degrading to ``None`` leaves the anchor column NULL,
    which every reader treats as "use the raw reset" — today's behaviour."""
    try:
        import _cctally_cache as _cc
    except Exception:  # pragma: no cover — sibling unavailable
        return None
    try:
        return _cc.CodexResetAnchorResolver(cache)
    except Exception:  # pragma: no cover — older sibling without the resolver
        return None


def _resolve_obs_anchor(resolver, rec: dict) -> "str | None":
    if resolver is None:
        return None
    p = rec.get("payload") or {}
    root = p.get("source_root_key")
    slot = p.get("observed_slot")
    key = p.get("logical_limit_key")
    if not isinstance(root, str) or not isinstance(slot, str) or not isinstance(key, str):
        return None
    try:
        return resolver.resolve(
            source_root_key=root, observed_slot=slot, logical_limit_key=key,
            window_minutes=p.get("window_minutes"),
            resets_at_utc=p.get("resets_at_utc"),
            source_path=p.get("source_path"),
            line_offset=p.get("line_offset"),
        )
    except Exception:  # pragma: no cover — never fail an ingest over a label
        return None


def _apply_quota_records(
    cache, records, *, reported_conflicts=None, quiet=False, anchors=None,
) -> None:
    """Materialize Codex quota obs into an OPEN cache.db transaction, applying
    the §3.5 precedence rule. Callers must apply the batch's file-account
    decisions FIRST, so a decision arriving in the same batch already governs
    the observations it covers.

    ``reported_conflicts`` lets ONE logical pass thread its conflict-report set
    across several calls (spec §4.6). The rebuild's recovery pass is chunked into
    many transactions, and without threading it would emit one line per chunk for
    a condition a single unchunked call reports once. Every other caller passes
    None and gets today's per-call set.

    ``quiet`` suppresses the conflict line, for the same reason
    `_report_file_account_conflicts` takes it: routing
    `recover_quota_cache_from_journal` through the shared leg made this line
    reachable from the open-time reconciliation, so `cache-sync` and the
    dashboard would emit a line they never emitted before, and acceptance
    criterion 10 requires no new stderr on an ordinary command. Its sibling was
    guarded and this one was not.

    ``anchors`` (#975, spec 4.7) replaces the per-call reset-anchor resolver
    when given. The history provenance drain passes one built from its
    committed-evidence seed, so a pass seeds each anchor group once instead of
    once per identity; every other caller omits it and gets a new resolver per
    call, as before."""
    oracle = _CodexAttributionOracle(cache)
    # One line per FILE PER BATCH, not per record. A mid-file account switch
    # legitimately produces a run of observations whose first-stamp-wins account
    # disagrees with the range decision now governing those bytes, and an
    # unthrottled warning would emit one line per row for the whole run. The set
    # is deliberately local, so a file whose conflicting run SPANS several
    # ingest batches reports once per batch — a per-cycle or per-process set
    # would have to outlive the transaction that may roll back, and repeating a
    # standing condition a handful of times is the cheaper error. The condition
    # is worth reporting at all because a genuine correction is expressed as an
    # explicit new range decision, never by mutating history.
    if reported_conflicts is None:
        reported_conflicts = set()
    # #416 spec §4.2: this leg is a genuine INGEST into cache.db (it materializes
    # observations whose source rollout may have evaporated), so it must resolve
    # the canonical anchor too. Without it, a journal-replayed row lands with a
    # NULL anchor, a later walk's `INSERT OR IGNORE` cannot correct it, and that
    # window stays fragmented forever.
    has_anchor = _cache_has_anchor_column(cache)
    if not has_anchor:
        anchors = None
    elif anchors is None:
        anchors = _codex_anchor_resolver(cache)
    insert_sql = _QUOTA_SNAPSHOT_INSERT if has_anchor else _QUOTA_SNAPSHOT_INSERT_LEGACY
    upsert_sql = _QUOTA_SNAPSHOT_UPSERT if has_anchor else _QUOTA_SNAPSHOT_UPSERT_LEGACY
    # #980 D3: a span per root covering every quota record this call wrote
    # (raw reset and canonical anchor alike — a superset is safe).
    import _cctally_cache as _cc

    changes_before = cache.total_changes
    debt_spans: "dict[str, tuple]" = {}

    def _note_span(values) -> None:
        root = values[1]
        for moment in (values[11], anchor):
            _cc._extend_codex_touched_span(
                debt_spans, root, _cc._parse_anchor_iso(moment))

    for rec in records:
        covered, decided = oracle.resolve(rec)
        anchor = _resolve_obs_anchor(anchors, rec)
        if anchors is not None:
            anchors.apply_pending_merges()
            anchors.mark_file_committed()
        row_values = _quota_snapshot_values(rec, anchor)
        if not has_anchor:
            row_values = row_values[:-1]
        # #901 §5.3c (W11, Q14): an INSERT into this AUTOINCREMENT table
        # rewrites `sqlite_sequence` even when every row it carries is
        # rejected, so replaying observations the walk already materialized
        # wrote a page per ingest cycle. The stored row is read first and an
        # insert that would change nothing is not issued; a genuine
        # correction (a decision now governing a row stamped otherwise) still
        # runs. AUTOINCREMENT and the sequence values are untouched.
        stored = cache.execute(
            _QUOTA_SNAPSHOT_STORED_ACCOUNT,
            (row_values[0], row_values[2], row_values[3], row_values[6]),
        ).fetchone()
        if not covered:
            if stored is None:
                cache.execute(insert_sql, row_values)
                _note_span(row_values)
            continue
        observed = rec.get("account")
        payload = rec.get("payload") or {}
        conflict_key = (payload.get("source_root_key"), payload.get("source_path"))
        if (observed is not None and observed != decided
                and conflict_key not in reported_conflicts):
            # The key is recorded even when quiet, so a later non-quiet call
            # threading the same set still reports each file at most once.
            reported_conflicts.add(conflict_key)
            if not quiet:
                print(
                    "[ingest] codex attribution conflict: "
                    f"{payload.get('source_path')}"
                    f"@{payload.get('line_offset')} "
                    "observation stamped "
                    f"{observed} but the durable decision says "
                    f"{decided if decided is not None else 'unattributed'}; "
                    "keeping the decision",
                    file=sys.stderr,
                )
        values = list(row_values)
        values[16] = decided
        if stored is not None and stored[0] == decided:
            continue  # the upsert's guarded DO UPDATE would change nothing
        cache.execute(upsert_sql, tuple(values))
        _note_span(row_values)
    if cache.total_changes != changes_before:
        # Journal-only materialization: the sync that resolves models never ran
        # over these rows, so their resolution (when any NULL model remains)
        # and their adoption spans are owed, in this same transaction.
        _cc.add_codex_finalization_debt(
            cache, spans=debt_spans,
            model=_cc._codex_unresolved_quota_model_exists(cache))


class CoverageInvariantViolation(RuntimeError):
    """A caller reached a covered-family delete without invalidating coverage.

    Raised rather than asserted, because `python -O` strips `assert` and this is
    the only guard standing between a new `authoritative=True` caller and a
    certificate left standing over a table that was just emptied.
    """


def _assert_coverage_already_invalidated(
    cache_conn, *,
    caller: str = "rehydrate_codex_file_accounts(authoritative=True)",
) -> None:
    """Refuse an authoritative replay while a coverage certificate stands.

    ``caller`` names the authoritative replay in the refusal. #500 added a
    second one (`rehydrate_codex_window_attributions`) over the same covered
    families, and a message naming the wrong function would send the next
    debugger to the wrong call site.

    `rehydrate_codex_file_accounts(authoritative=True)` empties
    `codex_file_accounts`, a member of `COVERAGE_CACHE_FAMILIES`, before
    replaying, yet its inventory entry is `preserve`. That holds only because
    its one caller — `sync_codex_cache` under `--rebuild` — already ran
    `_clear_codex_derived_rows` and committed, which deleted both the
    certificate and any recovery progress. A second caller, or a reordering
    inside `sync_codex_cache`, would break it silently and the writer-surface
    scanner could not see it, because the key is already in the inventory with a
    green label. This turns that ordering into a checked precondition.

    **Where to look when it fires.** No legitimate ordering reaches it today,
    and six were checked. If a future caller does, `sync_codex_cache`'s
    `except Exception` catches `CoverageInvariantViolation`, rolls back, sets
    `deferred_reason = "attribution_rehydration"`, prints one line and skips the
    whole Codex walk — so the symptom is a permanently deferred Codex sync
    rather than a loud failure. That containment is the right production trade
    and is not changed here; the note exists so the next debugger looks for the
    new caller rather than for a broken walk.
    """
    try:
        row = cache_conn.execute(
            "SELECT key FROM cache_meta WHERE key IN (?, ?) LIMIT 1",
            (_lib_cache_coverage.CERTIFICATE_KEY,
             _lib_cache_coverage.PROGRESS_KEY),
        ).fetchone()
    except sqlite3.Error:
        # An unreadable `cache_meta` cannot witness the invariant either way,
        # and raising here would turn a degraded cache into a failed sync.
        return
    if row is not None:
        raise CoverageInvariantViolation(
            f"{caller} clears a covered "
            f"family while {row[0]!r} is still stored; the caller must "
            "invalidate coverage in the transaction that clears"
        )


#: What one fused rehydration pass materialized, per family (#500 review
#: finding F4). A record rather than a flat tuple because the two families
#: report different things and a positional 5-tuple would be unreadable at the
#: call sites.
CodexJournalRehydration = collections.namedtuple(
    "CodexJournalRehydration",
    ("file_accounts_applied", "file_accounts_high_water",
     "file_accounts_declined",
     "window_attributions_applied", "window_attributions_skipped"),
)


def _journal_cursor_order_key(cursor, segments) -> "tuple[int, int]":
    """Sort key for a `(segment, offset)` journal cursor within `segments`.

    A cursor this enumeration cannot place sorts FIRST — a segment the list does
    not carry, and equally a value that is not a `(segment, offset)` pair at all.
    That is the same thing `_iter_range_with_segments` does with it: it restarts
    from the beginning. Ordering it any later would skip bytes, and raising on it
    would turn an unreadable cursor into a failed pass rather than a from-zero
    one. The unpack therefore sits INSIDE the guard (review round 2, finding
    R2-11), where the docstring always claimed it was.

    `(-1, 0)` is below every real record position, whose segment index is `>= 0`,
    so a family floor derived from an unplaceable cursor admits every record.
    """
    try:
        seg, off = cursor
        return (segments.index(seg), int(off))
    except (ValueError, TypeError):
        return (-1, 0)


def _earliest_journal_cursor(cursors, segments) -> "tuple[str, int] | None":
    """The earliest of several per-family cursors, or `None` if any is `None`.

    `None` means "replay from the beginning", so it dominates: a pass that must
    satisfy a from-zero family has to start at zero regardless of how far the
    other family has already been carried.

    This decides only where the TRAVERSAL starts. It does not decide what each
    family applies — that is a per-family floor, because a from-zero family must
    not drag its sibling back over settled history (review round 2, finding
    R2-2).

    `segments` is the caller's enumeration, taken once and shared with
    `iter_range`, so the keys this returns address the same positions the
    traversal yields.
    """
    chosen = None
    chosen_key = None
    for cursor in cursors:
        if cursor is None:
            return None
        key = _journal_cursor_order_key(cursor, segments)
        if chosen_key is None or key < chosen_key:
            chosen, chosen_key = cursor, key
    return chosen


def rehydrate_codex_journal_families(
    cache_conn, *, authoritative: bool = False,
    file_account_since=None, window_attribution_since=None,
    want_file_accounts: bool = True, want_window_attributions: bool = True,
    caller: str = "rehydrate_codex_journal_families(authoritative=True)",
) -> CodexJournalRehydration:
    """ONE journal traversal that materializes BOTH journal-derived Codex cache
    families — the ``codex_file_account`` attribution map and the #500 operator
    window attributions (review finding F4).

    Why fused. Both families are rehydrated inside the SAME locked phase of
    ``sync_codex_cache``, and with no cursor — a fresh install, ``rm cache.db``,
    the corruption auto-heal's re-sync, or ``cache-sync --rebuild``, which forces
    a from-zero replay on both — two independent passes stream the whole journal
    while the global ``cache.db.lock`` AND the Codex provider flock are held.
    ``rehydrate_codex_file_accounts`` calls a single such traversal "a
    multi-second global cache-writer stall — itself a ``database is locked``
    trigger" (#297). One pass, two byte prefilters, two appliers.

    The two families keep INDEPENDENT cursors, because each is advanced by call
    sites the other never reaches (``_cache_applier`` carries the window cursor
    forward on an ordinary ingest tick; ``sync_codex_cache`` carries the map's).
    The pass therefore starts at the EARLIER of the two, and each family then
    applies only from its OWN cursor within that one traversal (review round 2,
    finding R2-2). The traversal range and the application range are separate
    decisions and must stay separate: one family's absent cursor forces the
    traversal to zero, but letting it also force the SIBLING's appliers to zero
    couples the two families' replay ranges to each other's cursor health.

    Row idempotence is not enough to make that coupling safe, which is why the
    first round's argument for it was wrong. ``_apply_file_account_records`` is
    idempotent in its rows but not in its REPORTING: it re-counts every
    historical first-wins decline inside whatever range it re-reads, and
    ``sync_codex_cache`` prints that count, telling the operator to run
    ``cache-sync --rebuild`` over decisions settled months ago. A from-zero
    sibling would also reinstate exactly the whole-journal traversal under both
    cache flocks that this fusion exists to remove.

    The caller owns the flocks, the transaction and the commit; this function
    only runs the idempotent statements, so it can sit inside
    ``sync_codex_cache``'s already-locked phases without inverting the lock
    order. Both declined/skipped counts are RETURNED rather than reported here,
    the rule ``_report_file_account_conflicts`` states: this runs inside a
    transaction the caller may roll back.
    """
    import _cctally_cache

    if authoritative:
        _assert_coverage_already_invalidated(cache_conn, caller=caller)
    # #946: the window-attribution cursor stored below is this coordinate,
    # so it is the safe complete-line endpoint, never the raw size.
    hw = journal_safe_high_water()
    if hw is None:
        # No journal at all: an authoritative pass still says "the journal is
        # the truth", and the truth is that there is nothing to attribute.
        if authoritative and want_file_accounts:
            cache_conn.execute("DELETE FROM codex_file_accounts")
            # Review round 2, finding R2-4: the same rule F10 states for the
            # window cursor, and the file family needs it stated here because
            # `sync_codex_cache` writes no replacement when the pass returns no
            # high-water. `_iter_range_with_segments` restarting from zero for a
            # vanished segment does not cover this: `segment_name` is
            # `observations-YYYY-MM.jsonl`, so a wiped journal that receives a
            # record in the same calendar month re-creates the SAME segment name
            # at offset 0 and a stale non-zero cursor skips the new bytes.
            cache_conn.execute(
                "DELETE FROM cache_meta WHERE key = ?",
                (_cctally_cache.CODEX_FILE_ACCOUNT_CURSOR_KEY,))
        if authoritative and want_window_attributions:
            before = cache_conn.total_changes
            cache_conn.execute("DELETE FROM codex_window_attributions")
            window_rows_cleared = cache_conn.total_changes > before
            if window_rows_cleared:
                # The cross-build quota memo keys the semantic attribution
                # revision, not the replay cursor.  With no replacement
                # assertion, `_apply_window_attribution_records` has no chance
                # to advance that revision, yet the authoritative empty result
                # still changed the projection input.  Keep the invalidation in
                # the same transaction as the deletion.
                _cctally_cache.bump_codex_window_attribution_revision(
                    cache_conn)
            # #500 review finding F10: the cursor describes a table that no
            # longer has any rows, so leaving it would let the NEXT delta pass
            # skip journal bytes on the strength of a claim this branch just
            # falsified.
            cache_conn.execute(
                "DELETE FROM cache_meta WHERE key = ?",
                (_cctally_cache.CODEX_WINDOW_ATTRIBUTION_CURSOR_KEY,))
        return CodexJournalRehydration(0, None, 0, 0, 0)
    window_rows_cleared = False
    if authoritative:
        if want_file_accounts:
            cache_conn.execute("DELETE FROM codex_file_accounts")
        if want_window_attributions:
            before = cache_conn.total_changes
            cache_conn.execute("DELETE FROM codex_window_attributions")
            window_rows_cleared = cache_conn.total_changes > before
        # A clear-then-replay is only correct from the beginning of the journal.
        file_account_since = window_attribution_since = None

    # ONE enumeration, shared by the range floors below and by the traversal, so
    # a floor's segment index and a yielded record's segment index name the same
    # position. Two enumerations could disagree by a segment appended between
    # them, and a floor computed against the other list would then admit or
    # exclude the wrong records.
    segments = list_segments()
    starts = []
    if want_file_accounts:
        starts.append(file_account_since)
    if want_window_attributions:
        starts.append(window_attribution_since)
    since = _earliest_journal_cursor(starts, segments) if starts else hw

    # The traversal starts at the EARLIER cursor; each family applies only from
    # its OWN (review round 2, finding R2-2). Without this, one family's absent
    # cursor drags the other back over settled history — and
    # `_apply_file_account_records` is idempotent in its ROWS but not in its
    # REPORTING, so it re-counts every historical first-wins decline and
    # `sync_codex_cache` tells the operator to `cache-sync --rebuild` over
    # decisions settled long ago. It also reinstates the whole-journal traversal
    # under both cache flocks that this fusion exists to remove. `None` means no
    # floor at all, which is a from-zero replay for that family.
    file_floor = (None if file_account_since is None
                  else _journal_cursor_order_key(file_account_since, segments))
    window_floor = (
        None if window_attribution_since is None
        else _journal_cursor_order_key(window_attribution_since, segments))
    segment_positions = {name: idx for idx, name in enumerate(segments)}

    applied = conflicts = attributed = skipped = 0
    window_records_changed = False
    # Streamed, never materialized, for the reason above: this runs on the FIRST
    # ordinary sync of every cache.db while both cache flocks are held. The
    # cheap byte prefilters skip the JSON decode for every uninteresting line;
    # the canonical encoder is `json.dumps(..., ensure_ascii=False)`, which never
    # escapes an ASCII kind token, so a genuine op always carries its marker
    # substring verbatim. A false positive is harmless — it is decoded and
    # rejected by the real predicate.
    for _seg, _off, raw in iter_range(since, hw, segments):
        position = (segment_positions[_seg], int(_off))
        want_file_here = want_file_accounts and (
            file_floor is None or position >= file_floor)
        want_window_here = want_window_attributions and (
            window_floor is None or position >= window_floor)
        file_hit = want_file_here and _FILE_ACCOUNT_KIND_MARKER in raw
        window_hit = want_window_here and _WINDOW_ATTRIBUTION_KIND_MARKER in raw
        if not (file_hit or window_hit):
            continue
        # ONE decode per line (review round 2, finding R2-10). The prefilters are
        # substring tests, so a single line can match both; decoding inside each
        # branch parsed such a line twice.
        rec = _lib_journal.decode_line(raw)
        if rec is None:
            continue
        if file_hit and _is_codex_file_account_op(rec):
            _restored, _conflicts = _apply_file_account_records(
                cache_conn, (rec,))
            applied += _restored
            conflicts += _conflicts
            continue
        if window_hit and _is_codex_window_attribution_record(rec):
            _asserted, _retracted, _skipped = (
                _apply_window_attribution_records(cache_conn, (rec,)))
            attributed += _asserted
            skipped += _skipped
            window_records_changed = window_records_changed or bool(
                _asserted or _retracted)
    if window_rows_cleared and not window_records_changed:
        # A replacement assertion/retraction advances the revision inside its
        # applier.  The deletion-only authoritative outcome has no applier-side
        # mutation, so advance it here instead.  This also covers a journal
        # containing only malformed/skipped attribution records.
        _cctally_cache.bump_codex_window_attribution_revision(cache_conn)
    if want_window_attributions and (
            authoritative or window_attribution_since != (str(hw[0]), int(hw[1]))):
        # Only when it actually moves. This runs on every ordinary Codex sync,
        # and a cursor rewritten per tick would dirty the transaction each time
        # for no change at all.
        _cctally_cache.store_codex_window_attribution_cursor(cache_conn, hw)
    return CodexJournalRehydration(
        applied, hw, conflicts, attributed, skipped)


def rehydrate_codex_file_accounts(
    cache_conn, *, authoritative: bool = False, since=None,
) -> "tuple[int, tuple[str, int] | None, int]":
    """Replay journaled ``codex_file_account`` ops into an open cache.db
    connection; return ``(applied_count, high_water, declined_conflicts)``
    (#416 spec §3.4).

    The conflict count is RETURNED rather than reported here (closeout review
    C5). This function runs inside the caller's transaction, and that caller
    rolls back on failure — reporting from in here would tell the operator about
    a decline that was undone. The two ``_apply_file_account_records`` call
    sites in the appliers already report post-commit; this one now matches.

    ``since`` is the ``(segment, offset)`` journal cursor the caller last
    replayed, or ``None`` for "from the beginning". The returned high-water is
    what the caller must persist so the NEXT call replays only the delta — the
    two together are what make this affordable on the hot path AND what recovers
    a decision that was journaled but never materialized (spec §3.6: "a crash
    after append but before the cache-map commit is recovered by replaying
    pending journal state under the same locked operation BEFORE ``auth.json``
    is consulted on retry"). A one-shot "already rehydrated" marker cannot do
    that: the failing sync's own op lands AFTER the marker was written, so the
    retry would never replay it and would re-decide from a possibly-changed
    identity instead.

    ``authoritative`` ignores ``since`` — a clear-then-replay is only correct
    from the beginning of the journal.

    The caller owns the flocks, the transaction and the commit — this function
    only executes the idempotent upserts, so it can run inside
    ``sync_codex_cache``'s already-locked phases without violating the
    lock-order law.

    Why an explicit phase exists at all: the ordinary journal-to-cache replay
    runs only inside ``rebuild_stats_index``, whereas ``cache-sync`` clears (on
    ``--rebuild``) and begins the rollout walk with NO applier in front of it. A
    recreated cache.db (corruption recovery, a manual ``rm cache.db``) therefore
    starts with an empty map, and the walk would fall straight back to the live
    ``auth.json`` for every file — which is the defect (review F2). Note this is
    NOT rebuild-only: every production Codex call site syncs with
    ``rebuild=False``, and the corruption auto-heal recreates the cache.db family
    and then re-runs the ORDINARY sync, so a rebuild-only wiring leaves the
    defect reachable by a shorter road.

    ``authoritative=True`` makes the replay a CONVERGENCE operator rather than an
    inserter: it clears ``codex_file_accounts`` first, so a row that has drifted
    away from the journal is corrected instead of being silently preserved by the
    ``DO NOTHING`` conflict clause (the #374 fold-applier defect class — see
    ``docs/journal-gotchas.md``). This is lossless because the ingest's
    fail-closed append journals the decision BEFORE any accounting DML or map
    write for that file, so every map row has a journal op behind it, and the
    journal is append-only with no segment pruning. It is the documented remedy
    (``cache-sync --rebuild``), so it must actually be able to repair.

    ``codex_file_incarnations`` is deliberately NOT cleared even under
    ``authoritative``, and the reason is NOT that a clear would be conservative.
    The op is journaled BEFORE the batch that persists the incarnation, so every
    committed incarnation is ``<=`` the highest incarnation any op carries — a
    re-derivation from ops can therefore never LOWER the counter, only raise it
    above what any committed batch used. And too high is the DANGEROUS
    direction, not the safe one: ranges are resolved at exactly the walk's
    current incarnation, so an inflated counter loads an EMPTY range list,
    ``covered`` is False, and a plain sync falls straight through to the live
    ``auth.json`` branch and re-decides — the original defect. Since the MAX-set
    upsert already converges the counter, a clear has no upside and that
    downside.
    Since #500 review finding F4 this is a thin wrapper over
    ``rehydrate_codex_journal_families``, which owns the one traversal both
    journal-derived Codex families share. The semantics above are unchanged —
    the window-attribution family is simply switched off — so a caller that
    needs only the map still pays for only the map.
    """
    result = rehydrate_codex_journal_families(
        cache_conn,
        authoritative=authoritative,
        file_account_since=since,
        want_file_accounts=True,
        want_window_attributions=False,
        caller="rehydrate_codex_file_accounts(authoritative=True)",
    )
    return (result.file_accounts_applied,
            result.file_accounts_high_water,
            result.file_accounts_declined)


def _bounded_covered_offset(segment, raw_offset, covered_offset, decoded_end):
    """The covered boundary for ``segment``, bounded by what a pass DECODED.

    Three independent upper bounds, and the smallest wins:

    - ``raw_offset`` — the pass's own high water; nothing past it was read.
    - ``covered_offset`` — the segment's complete-line offset, so a torn
      trailing line is never inside the claim.
    - ``decoded_end`` — the end of the last line the pass CONSUMED, never past
      it. The two callers supply that operand differently and both are safe.
      `_coverage_advance_plan` (the ingest cycle) passes the end of the last
      record it DECODED, so a malformed line the batch skipped is excluded.
      `rebuild_stats_index` passes `prior_high_water`, which the streaming pass
      advances for a malformed line too — consumed but not decoded — and that is
      still an upper bound on what was read, so the claim stays true. Reading
      the operand as "the last DECODED record" is literally true only of the
      first caller.

    The third is not redundant with the second, and leaving it out was a real
    defect. Both other operands are read from the file, and the file is re-stat'd
    AFTER the pass finished reading: a segment torn at the pinned high water and
    repaired by a later append has a current complete-line offset at or past that
    high water, so `min(raw, covered)` returns the raw high water — a boundary
    whose trailing bytes the traversal never decoded, because the partial line
    was skipped. A newline-terminated MALFORMED trailing line produces the same
    divergence without any repair at all. ``decoded_end`` is the only operand
    the pass observed rather than inferred.

    A ``decoded_end`` in an EARLIER segment answers 0: the pass covered
    everything before this segment and none of it, which is exactly expressible
    and stays true.
    """
    bound = min(int(raw_offset), int(covered_offset))
    if decoded_end is None:
        return bound
    if str(decoded_end[0]) != str(segment):
        return 0
    return min(bound, int(decoded_end[1]))


def _coverage_advance_plan(cursor, covered_to, decoded_end=None):
    """``(pinned_vector, covered, applied_through)`` for an advance, or None.

    Captured BEFORE the cache flocks are acquired, and that ordering is the
    safety property. A vector captured before a concurrent append describes a
    SMALLER journal than the one that exists when the certificate is stored, so
    the stored root stops matching and the next rebuild replays. A vector
    captured after such an append would match the current journal while a record
    nobody applied sat inside it — coverage asserted over an unapplied record,
    which is the one failure the certificate must not produce.

    ``covered`` is bounded by `_bounded_covered_offset`; ``applied_through`` is
    the raw coordinate the cycle advances its cursor to. The two are returned
    separately because the certificate stores both: the next writer's contiguity
    check compares its starting cursor against `appliedThrough`, and comparing
    it against the clamped boundary instead made a single torn or malformed
    trailing line freeze the certificate permanently.
    """
    if cursor is None or covered_to is None:
        return None
    vector = coverage_pinned_vector()
    segment, offset = str(covered_to[0]), int(covered_to[1])
    for name, _raw_extent, covered_offset in vector:
        if name == segment:
            bounded = _bounded_covered_offset(
                segment, offset, covered_offset, decoded_end)
            return vector, (segment, bounded), (segment, offset)
    return None


def _cache_applier(decoded, *, cursor=None, covered_to=None,
                   decoded_end=None) -> int | None:
    """Composite cache leg (spec §5.2 step 3 + #416 spec §3.4 + #500 spec §6.2):
    materialize this batch's THREE Codex families — quota obs into
    `quota_window_snapshots`, `codex_file_account` ops into the attribution map,
    and `codex_window_attribution`/`..._retract` ops into
    `codex_window_attributions` — under the NON-BLOCKING global cache writer
    lock followed by `cache.db.codex.lock`, in ONE `BEGIN IMMEDIATE`. Contract
    (journal seam): `(decoded) -> stop | None`,
    `decoded = [(record, segment, offset), ...]` in canonical order.

    - NO family present in the batch → return None (no flock taken).
    - Busy global/provider flock, OR a cache write it cannot complete → PREFIX-STOP:
      return the EARLIEST index across ALL THREE families having committed NONE
      of them, so the cycle processes only `decoded[:stop]` and advances the
      cursor to `decoded[stop]`'s offset, retrying the remainder next cycle (the
      scalar cursor never advances past an unmaterialized record — spec §5.2
      step 3). "A cache write it cannot complete" covers
      `CodexWindowAttributionReplayFailed` as well as `sqlite3.Error` since
      review finding F3: the typed attribution failure takes the same
      prefix-stop, rather than escaping to `_run_stats_ingest_once`, which
      re-raises under `mode="authoritative"` and would hard-fail `record-usage`,
      `record-credit`, `sync-week` and statusline publication.
    - Flock acquired + everything upserted → return None (full consumption).
      A quota-row change advances ``codex_physical_mutation_seq`` in the same
      transaction; an idempotent replay leaves the sequence unchanged. A
      structurally invalid attribution record is SKIPPED, counted, and reported
      after the commit (review finding F2) — it never prefix-stops, because a
      damaged line would otherwise wedge the cursor forever.

    ``cursor``, ``covered_to`` and ``decoded_end`` carry the cycle's journal
    range so this leg can ADVANCE the #496 S5b coverage certificate (spec §4.3).
    It is the writer that can do so soundly, because it owns a CONTIGUOUS batch:
    it consumed every record in `[cursor, covered_to]` and applied every
    cache-relevant one, so a predecessor applied through exactly `cursor`
    extends to `covered_to`. ``decoded_end`` is the end coordinate of the last
    record the cycle decoded, and it bounds the covered CLAIM below the raw
    cursor target whenever the two differ. All three default to None, which
    advances nothing — the ingest cycle is the only caller that knows the range,
    and a test calling this directly must not mint coverage it cannot justify.
    """
    quota_idx = [i for i, (rec, _s, _o) in enumerate(decoded)
                 if _is_codex_quota_obs(rec)]
    file_idx = [i for i, (rec, _s, _o) in enumerate(decoded)
                if _is_codex_file_account_op(rec)]
    # #500: the operator's window attributions are a covered family too, so the
    # certificate this leg advances would otherwise claim coverage for records
    # nobody materialized — and a later rebuild would trust it and skip them.
    # Materializing here is also what makes spec §6.2's "ingest reconciles the
    # tail" true on the ordinary status-line tick.
    attr_idx = [i for i, (rec, _s, _o) in enumerate(decoded)
                if _is_codex_window_attribution_record(rec)]
    if not quota_idx and not file_idx and not attr_idx:
        return None
    # BEFORE the flocks, for the reason `_coverage_advance_plan` states, and
    # before them for a second reason too: it is journal file I/O, and the leg's
    # whole purpose is to hold the global cache writer lock as briefly as it can.
    plan = _coverage_advance_plan(cursor, covered_to, decoded_end)
    # All-or-nothing across the three families: one stop, the earliest of any.
    stop_idx = min(
        idx[0] for idx in (quota_idx, file_idx, attr_idx) if idx)
    from _lib_cache_writer_lock import (
        acquire_cache_writer_flocks,
        release_cache_writer_flocks,
    )

    _cctally_core.APP_DIR.mkdir(parents=True, exist_ok=True)

    # #825/#832 cycle-4 finding CD2-007: the prefix stop reports the flock
    # it lost to (`_CACHE_LEG_BLOCK`), so a deferred statusline reading
    # leaves an obligation for that lock's release instead of stranding:
    # releasing a cache lock is no stats event.
    def _refused(path, exc):
        _CACHE_LEG_BLOCK.set(_cache_lock_block(path, exc))

    try:
        held = acquire_cache_writer_flocks(
            _cctally_core.CACHE_LOCK_PATH,
            _cctally_core.CACHE_LOCK_CODEX_PATH,
            on_failure=_refused,
        )
    except OSError:
        return stop_idx
    if held is None:
        return stop_idx
    try:
        try:
            cache = sqlite3.connect(str(_cctally_core.CACHE_DB_PATH), timeout=15.0)
        except sqlite3.Error as exc:  # pragma: no cover — cache.db unopenable
            print(f"[ingest] cache leg connect failed: {exc}", file=sys.stderr)
            return stop_idx
        try:
            import _cctally_cache
            import _cctally_store
            cache.execute("PRAGMA busy_timeout=15000")
            # #901 §4.7 (Q11): a raw cache writer, so it holds its statement
            # journals in memory like the store openers' writers do. Only the
            # temp store; locks and transaction order are unchanged.
            _cctally_store.apply_writer_temp_store(cache)
            # Read and check the predecessor BEFORE the transaction opens
            # (spec §4.3, as corrected). `prior_is_extendable` checks contiguity
            # against this cycle's STARTING cursor — a predecessor applied
            # through less leaves a gap nobody applied, and one applied through
            # more was written by a pass that saw records this batch does not
            # carry — AND the two version fields, because `advance` re-stamps
            # the current module constants and discards `prior`, so extending a
            # certificate written under an older `interpretationVersion` would
            # launder it into a current-version one. It deliberately does not
            # run the full `certificate_is_valid`: an advance's predecessor
            # necessarily describes an older, smaller journal.
            prior = _cctally_cache.load_codex_journal_coverage_certificate(cache)
            if plan is not None:
                extendable, _why = _lib_cache_coverage.prior_is_extendable(
                    prior, applied_through=(str(cursor[0]), int(cursor[1])))
                if not extendable:
                    prior = None
            cache.execute("BEGIN IMMEDIATE")
            # Decisions FIRST: §3.5 makes the file/range decision authoritative
            # over the observation stamp, so a decision arriving in this batch
            # must already govern the observations it covers.
            _, _file_conflicts = _apply_file_account_records(
                cache, [decoded[i][0] for i in file_idx])
            _attr_skipped = 0
            if attr_idx:
                # In journal order, so a retraction reaches the assertion it
                # names.
                _, _, _attr_skipped = _apply_window_attribution_records(
                    cache, [decoded[i][0] for i in attr_idx])
                # The cursor moves only when the CYCLE supplied its contiguous
                # range. A direct call (a test, or any caller that does not know
                # the range) leaves it alone: a cursor behind the table is
                # harmless, because every apply is idempotent on its op id, while
                # a cursor ahead of it skips a durable assertion forever. Bounded
                # by what the cycle DECODED, for the same reason the coverage
                # claim is.
                _attr_through = decoded_end if decoded_end is not None else covered_to
                if _attr_through is not None:
                    _cctally_cache.store_codex_window_attribution_cursor(
                        cache,
                        (str(_attr_through[0]), int(_attr_through[1])))
            quota_changes_before = cache.total_changes
            _apply_quota_records(cache, [decoded[i][0] for i in quota_idx])
            if cache.total_changes != quota_changes_before:
                # #457: this path is independent of the fused rollout writer,
                # but its quota rows feed the same certificate and dashboard
                # signatures.  Keep the token atomic with the materialization.
                _cctally_cache._bump_codex_physical_mutation_seq(cache)
            if plan is not None:
                # AFTER the bump, so the certificate carries the post-bump
                # sequence, and inside this transaction so a rollback leaves the
                # predecessor standing even when the journal appends survived.
                vector, covered, applied_through = plan
                _cctally_cache._advance_codex_journal_coverage(
                    cache, prior=prior, covered=covered,
                    applied_through=applied_through, pinned_vector=vector)
            cache.commit()
            _report_file_account_conflicts(_file_conflicts)
            _report_window_attribution_skips(_attr_skipped)
        except (sqlite3.Error, CodexWindowAttributionReplayFailed) as exc:
            try:
                cache.rollback()
            except sqlite3.Error:
                pass
            # Could not materialize -> prefix-stop so the cursor holds and the
            # next cycle retries (the records stay durable in the journal
            # regardless). NO family is committed.
            #
            # #500 review finding F3: the typed attribution failure belongs
            # HERE, not escaping to the caller. It subclasses `RuntimeError`, so
            # without this clause it propagated out of `_cache_applier`, out of
            # `_run_cycle`, and reached only `_run_stats_ingest_once`'s broad
            # handler — which RE-RAISES under `mode="authoritative"`. That mode
            # is `record-usage`, `record-credit`, `sync-week` and statusline
            # publication, so a transient `database is locked` on this one table
            # would hard-fail those commands while the two families beside it
            # merely held the cursor. Spec §6.2's fail-loud obligation is about
            # stats-rebuild PUBLICATION and `_run_bounded_recovery` discharges
            # it separately at its own typed handler; the ingest leg's fail-safe
            # is the prefix-stop, and holding the cursor gives the identical
            # guarantee.
            print(f"[ingest] cache leg write failed: {exc}", file=sys.stderr)
            return stop_idx
        finally:
            cache.close()
        return None
    finally:
        release_cache_writer_flocks(held)


# Back-compat alias: the leg was Codex-quota-only until #416 widened it.
_quota_applier = _cache_applier

# Wire the seam (declared None near the top as the contract stub). Always-on:
# a Claude-only cycle's scan finds neither family and returns None before any
# flock/DB touch, so the cost is two list comprehensions over the batch.
CACHE_APPLIER = _cache_applier
QUOTA_APPLIER = _cache_applier


# --------------------------------------------------------------------------
# fold appliers (spec §5.3)
# --------------------------------------------------------------------------

def _resolve_ref(conn: sqlite3.Connection, table: str, logical_id) -> int | None:
    """Resolve a logical journal id to its rebuilt rowid in `table` via the
    `journal_id` column (spec §4.2 FK rule).

    A falsy logical id (0 / "0" / None / "") is the "no FK" sentinel — e.g.
    `reset_event_id` defaults to 0 — and resolves to 0 without a lookup. An
    unresolved id returns None so the caller can decide (Tasks 6-7).
    """
    if logical_id in (0, "0", None, ""):
        return 0
    row = conn.execute(
        f"SELECT id FROM {table} WHERE journal_id = ?", (logical_id,)
    ).fetchone()
    if row is None:
        return None
    return int(row[0])


#: #825/#832 Task 4.0. The FK whose referenced row a journaled suppression may
#: legitimately delete: a milestone's `usage_snapshot_id`. Every other logical FK
#: names a row no applier removes, so an unresolvable one is a defect to report.
_SUPPRESSIBLE_FOLD_REFS = frozenset({("usage_snapshot_id", "weekly_usage_snapshots")})


class UnresolvedFoldReference(JournalError):
    """A journaled logical FK that resolves to no row and that no journaled
    suppression explains (#825/#832 Task 4.0). Every target column such a
    reference fills is NOT NULL, so the row cannot be materialized; the callers
    report it instead of letting `INSERT OR IGNORE` swallow the row."""

    def __init__(self, event_id, column, ref_table, logical_id):
        self.event_id = event_id
        self.column = column
        self.ref_table = ref_table
        self.logical_id = logical_id
        super().__init__(
            f"{event_id}: {column} names {ref_table} {logical_id!r}, which "
            "no row carries and no journaled suppression removed")


def _resolve_fold_ref(conn, evt, column, ref_table, logical_id) -> int:
    """THE logical-FK resolver for every fold and convergence (#825/#832 Task
    4.0): `_apply_generic_evt`, `_apply_reset_with_suppression` and
    `_evt_target_columns` all route through here, so a live convergence and a
    rebuild cannot resolve one reference two ways.

    A reference that resolves is its rowid (the falsy no-FK sentinel stays 0).
    A milestone's snapshot reference whose row a journaled suppression deleted
    resolves to the same 0 "no snapshot row" sentinel: the snapshot is gone in
    every interpretation of the journal, the milestone is still a journaled
    fact, and the `trg_usage_snapshot_suppression` trigger points the live
    row at 0 when the live removal runs, so the live index and a rebuild hold
    the same value. Anything else raises `UnresolvedFoldReference`."""
    rowid = _resolve_ref(conn, ref_table, logical_id)
    if rowid is not None:
        return rowid
    if (column, ref_table) in _SUPPRESSIBLE_FOLD_REFS and conn.execute(
        "SELECT 1 FROM usage_snapshot_suppressions WHERE journal_id = ?",
        (logical_id,),
    ).fetchone() is not None:
        return 0
    raise UnresolvedFoldReference(evt.get("id"), column, ref_table, logical_id)


def _report_unresolved_fold_reference(exc: "UnresolvedFoldReference") -> None:
    print(
        f"[journal] fold: {exc}; the row was not materialized",
        file=sys.stderr,
    )


def _insert_or_ignore(
    conn: sqlite3.Connection, table: str, cols: dict, *, strict: bool = False
):
    keys = list(cols.keys())
    colnames = ", ".join(keys)
    placeholders = ", ".join("?" for _ in keys)
    statement = (
        f"INSERT OR IGNORE INTO {table} ({colnames}) VALUES ({placeholders})"
    )
    if strict:
        statement = statement.replace("INSERT OR IGNORE", "INSERT", 1)
    return conn.execute(statement, tuple(cols[k] for k in keys))


def _reverse_ref(conn: sqlite3.Connection, ref_table: str, rowid) -> "str | None":
    """Reverse of `_resolve_ref` — a FK rowid to the referenced row's *logical*
    id (its `journal_id`), for building a harvest evt's logical-FK ref (spec
    §4.2). The falsy sentinel (0 / None) — e.g. `reset_event_id`'s no-event
    default — maps to the literal ``"0"`` so the id/payload stay stable across
    replay. A referenced row whose `journal_id` is still NULL returns None — a
    harvest-order violation (the referenced family must harvest first); the
    caller degrades loudly rather than journaling an unresolvable ref.
    """
    if rowid in (0, None):
        return "0"
    row = conn.execute(
        f"SELECT journal_id FROM {ref_table} WHERE id = ?", (rowid,)
    ).fetchone()
    if row is None or row[0] is None:
        return None
    return row[0]


def _now_iso() -> str:
    """Fallback capture time for a derived evt with no natural `at` column
    (UTC, seconds, ``Z``). Live emission passes the triggering record's `at`."""
    return (
        dt.datetime.now(dt.timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


#: #769 S11 (#824) — the axis dispositions and the snapshot action returned by
#: ``_usage_snapshot_fold_decision``. Spelled as module-level constants because
#: the pipeline, the replay path and the tests all compare against them by name;
#: a bare string literal at a call site is how two of them silently collapse.
#:
#: WEEKLY axis. ``WEEKLY_OBSERVED`` — the incoming weekly percent is at or above
#: the reset-aware in-window maximum, so it IS the week's evidence.
#: ``WEEKLY_HELD_CLAMP`` — it is strictly below that maximum, so the weekly axis
#: is held at the maximum and the incoming value is recorded only as the raw
#: reading. On reviewed scratch replay, an exact observation id can also hold
#: a reading above the basis; either way it is not fresh weekly evidence.
WEEKLY_OBSERVED = "observed"
WEEKLY_HELD_CLAMP = "held_clamp"

#: FIVE-HOUR axis. ``FIVE_HOUR_MISSING`` — the observation carries no five-hour
#: percent or no canonical window key, so there is no five-hour evidence at all.
#: ``FIVE_HOUR_AS_OBSERVED`` — the reading is at or above the in-window maximum.
#: ``FIVE_HOUR_CLAMPED`` — it is below, so the effective value is the maximum.
#: The five-hour clamp adjusts the value UP and NEVER gates the row, which is
#: the rule the pre-#824 early return on the weekly clamp used to skip past.
FIVE_HOUR_MISSING = "missing"
FIVE_HOUR_AS_OBSERVED = "as_observed"
FIVE_HOUR_CLAMPED = "clamped"

#: The materialized outcome. ``SNAPSHOT_WRITE_OBSERVED`` — write an ordinary
#: row. ``SNAPSHOT_WRITE_HELD_5H`` — write a row whose weekly value and boundary
#: are carried forward from the latest non-held basis and whose five-hour
#: fields, capture time and source are the tick's own
#: (``weekly_observation_held = 1``). ``SNAPSHOT_SKIP_NO_CHANGE`` — neither axis
#: carries evidence the stored row does not already have.
SNAPSHOT_WRITE_OBSERVED = "write_observed"
SNAPSHOT_WRITE_HELD_5H = "write_held_5h"
SNAPSHOT_SKIP_NO_CHANGE = "skip_no_change"


@dataclass(frozen=True)
class WeeklyBasis:
    """The latest NON-held ``weekly_usage_snapshots`` row for this week and
    account — the row a held row copies its weekly value and boundary from.

    Selected with ``weekly_observation_held = 0`` so a held row never becomes
    the basis for the next one. Compounding the carry that way would let a
    boundary drift arbitrarily far from any observation that produced it, which
    is the lineage half of review finding 7.
    """

    snapshot_id: int
    captured_at_utc: str
    weekly_percent: float
    week_start_date: "str | None"
    week_end_date: "str | None"
    week_start_at: "str | None"
    week_end_at: "str | None"


def _latest_weekly_basis(conn, account_key, *, week_start_date=None):
    """Return accepted weekly evidence before a later axis may delete rows."""
    sql = (
        "SELECT id, captured_at_utc, weekly_percent, week_start_date, "
        "       week_end_date, week_start_at, week_end_at "
        "FROM weekly_usage_snapshots "
        "WHERE account_key = ? AND weekly_observation_held = 0 "
    )
    args = (account_key,)
    if week_start_date is not None:
        sql += "AND week_start_date = ? "
        args += (week_start_date,)
    row = conn.execute(
        sql + "ORDER BY captured_at_utc DESC, id DESC LIMIT 1", args,
    ).fetchone()
    if row is None:
        return None
    return WeeklyBasis(
        snapshot_id=int(row[0]), captured_at_utc=str(row[1]),
        weekly_percent=float(row[2]), week_start_date=row[3],
        week_end_date=row[4], week_start_at=row[5], week_end_at=row[6],
    )


@dataclass(frozen=True)
class WeeklyFold:
    """The weekly axis of one fold decision."""

    raw_pct: float
    effective_pct: float
    disposition: str
    basis: "WeeklyBasis | None"


@dataclass(frozen=True)
class FiveHourFold:
    """The five-hour axis of one fold decision.

    ``rollover_heal`` is deliberately ORTHOGONAL to the snapshot action: the
    incoming observation can name a new physical window that no
    ``five_hour_blocks`` row anchors yet while the snapshot itself is skipped,
    and the block-only heal is owed in exactly that case. Folding it into the
    action would lose the case where healing is required and no row is written.
    """

    raw_pct: "float | None"
    effective_pct: "float | None"
    disposition: str
    window_key: "int | None"
    rollover_heal: bool


@dataclass(frozen=True)
class UsageSnapshotFoldResult:
    """One Claude rate-limit observation, folded per axis (#769 S11, #824).

    It replaces the ``(skip, adjusted_five_hour, reason)`` tuple, whose single
    boolean could not express the case this session exists to fix: a tick whose
    weekly percent clamps while its five-hour reading genuinely grew. The tuple
    also carried a ``deduped`` meaning inside ``reason``; ``snapshot_action``
    now describes the final materialized pair directly, so that distinction no
    longer has to be reconstructed from a string at every call site.
    """

    weekly: WeeklyFold
    five_hour: FiveHourFold
    snapshot_action: str


# ── Fold policy and the shared axis floors (#825/#832 spec 4.7 rev 6) ───────
#
#: The raw Claude usage observation's payload key that records the fold
#: policy it was captured under (Codex design-fix-round-6 Q1). A missing key
#: selects the historical policy, so every observation an earlier release
#: journaled keeps its decision under replay and `db rederive`.
FOLD_POLICY_KEY = "fold_policy"
#: The same revision on a frozen statusline publication plan. Recovery keeps
#: a plan's revision, so a plan frozen before revision 6 publishes an
#: observation without one.
PLAN_FOLD_POLICY_KEY = "foldPolicy"
#: The historical policy: the decisions every unversioned observation made.
FOLD_POLICY_HISTORICAL = 0
#: Spec 4.7 *First reading after a floor*: the first eligible observation
#: after an axis's floor materializes, deduplication requires matching
#: evidence, and the five-hour floor is the logically ordered reset event.
FOLD_POLICY_FIRST_POST_FLOOR = 1
#: The revision newly captured observations and newly frozen plans carry.
CURRENT_FOLD_POLICY = FOLD_POLICY_FIRST_POST_FLOOR


def fold_policy_of(document, key=FOLD_POLICY_KEY) -> int:
    """The fold policy a raw observation payload (or, with
    ``PLAN_FOLD_POLICY_KEY``, a frozen plan) records: a known revision, else
    the historical policy. A bool is never a revision."""
    value = document.get(key) if isinstance(document, dict) else None
    if type(value) is int and value == FOLD_POLICY_FIRST_POST_FLOOR:
        return value
    return FOLD_POLICY_HISTORICAL


# ── Detector policy (#797/#823/#840 spec 4.9, D12) ──────────────────────────
#
#: The raw Claude usage observation's payload key that records the detector
#: revision it was captured under. It is separate from `fold_policy` because
#: the previous release's `fold_policy_of` maps every value other than 1 to
#: its historical fold: new observations keep `fold_policy: 1` and add this
#: additive key, which that release reads past with `.get`. Both detector
#: changes of spec 4.9 (the five-hour credit generation in place of the pair
#: check, and projection fills that do not advance detector state) are
#: versioned together under it.
DETECTOR_POLICY_KEY = "detector_policy"
#: The same revision on a frozen statusline publication plan, frozen beside
#: `foldPolicy` before the publication identity is computed. Recovery copies
#: the frozen value or preserves its absence, never the running default.
PLAN_DETECTOR_POLICY_KEY = "detectorPolicy"
#: The revision newly captured observations and newly frozen plans carry.
DETECTOR_POLICY = 2


def detector_policy_of(payload) -> str:
    """The detector a raw observation payload selects: ``"historical"`` when
    it records no `detector_policy` (every observation an earlier release
    journaled: the pair check and projection-fill detection, so a plain
    rederive of old history adds or removes no credit), ``"v2"`` for exactly
    the integer 2, and ``"unsupported"`` for any other value — a bool, a
    float, a string, null or another revision — which selects neither
    behavior and withholds that observation's detector step (an outcome may
    always be withheld). Detector policy is semantic data, never transport
    metadata."""
    if not isinstance(payload, dict) or DETECTOR_POLICY_KEY not in payload:
        return "historical"
    value = payload[DETECTOR_POLICY_KEY]
    if type(value) is int and value == DETECTOR_POLICY:
        return "v2"
    return "unsupported"


@dataclass(frozen=True)
class AxisFloor:
    """One axis's floor for EXACTLY one account, resolved on the caller's
    connection (#825/#832 spec 4.7 revision 6). The fold, the statusline
    projection and the retry identity all select the floor through
    :func:`resolve_weekly_axis_floor` / :func:`resolve_five_hour_axis_floor`
    and filter rows through :func:`captured_at_or_after_floor`, so they agree
    on the logical floor whatever the physical row order.

    ``floor_at_utc`` / ``floor_epoch`` are None when the axis has no floor.
    ``logical_generation`` is the five-hour event's replay-stable generation
    (empty for the weekly axis and for no event); ``event`` is the resolved
    ``FiveHourResetEvent`` (None otherwise)."""

    account_key: str
    floor_at_utc: "str | None"
    floor_epoch: "int | None"
    logical_generation: str = ""
    event: object = field(default=None, compare=False)


def resolve_weekly_axis_floor(conn, *, account_key, week_start_date,
                              week_start_at, week_end_at) -> AxisFloor:
    """The weekly floor: `_reset_aware_floor` for the exact account and the
    given weekly bounds, with its existing scope (reset events effective
    inside the interval, credit floors of the start date)."""
    if not isinstance(account_key, str) or not account_key:
        raise ValueError("the weekly axis floor requires an exact account")
    floor = _cctally_core._reset_aware_floor(
        conn, week_start_date, week_start_at, week_end_at,
        account_key=account_key)
    if not floor:
        return AxisFloor(account_key, None, None)
    return AxisFloor(account_key, str(floor), _floor_epoch(floor))


def resolve_five_hour_axis_floor(conn, *, account_key,
                                 canonical_window_key) -> AxisFloor:
    """The five-hour floor: the exact account's and window's reset event as
    `resolve_five_hour_reset_event` orders it LOGICALLY (effective instant,
    detection instant, journal identity), never by row id. A database error
    propagates.

    #943 spec 4.2.4: the floor instant is the event's resolved BOUNDARY (the
    exact arming capture second of a credit with a matching boundary
    companion, else its slot), so every post-credit reader that filters
    through this floor — the fold's MAX clamp and dedup, the statusline
    projection, its retirement proof — compares against one boundary.
    ``logical_generation`` stays the slot-based identity."""
    import _cctally_record
    event = _cctally_record.resolve_five_hour_reset_event(
        conn, int(canonical_window_key), account_key=account_key)
    if not isinstance(event, _cctally_record.FiveHourResetEvent):
        return AxisFloor(account_key, None, None)
    return AxisFloor(account_key, event.boundary_at_utc,
                     int(event.boundary_epoch), event.logical_generation, event)


def _floor_epoch(value) -> "int | None":
    try:
        return int(_cctally_core.parse_iso_datetime(
            str(value), "axis floor").timestamp())
    except (TypeError, ValueError):
        return None


def captured_at_or_after_floor(captured_at, floor: AxisFloor) -> bool:
    """Row and capture eligibility after ``floor``: a capture at or after the
    floor instant (equality qualifies). With no floor every valid capture is
    eligible; an unparseable capture never is."""
    captured = _floor_epoch(captured_at)
    if captured is None:
        return False
    return floor.floor_epoch is None or captured >= floor.floor_epoch


def latest_post_floor_weekly_row(conn, floor: AxisFloor, *, week_start_date,
                                 week_end_at):
    """The latest accepted weekly evidence after ``floor``: a NON-held row of
    the floor's account, ``week_start_date`` and normalized weekly window
    (``week_end_at`` compared as an instant) with a valid capture at or after
    the floor, as ``(weekly_percent, captured_at_utc)``; None when there is
    none. Held rows carry a copied value and never establish weekly
    evidence."""
    if not week_end_at:
        return None
    return conn.execute(
        "SELECT weekly_percent, captured_at_utc FROM weekly_usage_snapshots "
        "WHERE week_start_date = ? AND account_key = ? "
        "  AND weekly_observation_held = 0 AND weekly_percent IS NOT NULL "
        "  AND unixepoch(week_end_at) = unixepoch(?) "
        "  AND unixepoch(captured_at_utc) >= unixepoch(?) "
        "ORDER BY captured_at_utc DESC, id DESC LIMIT 1",
        (week_start_date, floor.account_key, week_end_at,
         floor.floor_at_utc or "1970-01-01T00:00:00Z"),
    ).fetchone()


def has_post_floor_five_hour_row(conn, floor: AxisFloor, *,
                                 canonical_window_key) -> bool:
    """Whether any row of the floor's account and canonical five-hour window
    carries a valid percent and reset pair with a capture at or after the
    floor. Weekly-held rows count: their five-hour observation is real."""
    return conn.execute(
        "SELECT 1 FROM weekly_usage_snapshots "
        "WHERE five_hour_window_key = ? AND account_key = ? "
        "  AND five_hour_percent IS NOT NULL "
        "  AND five_hour_resets_at IS NOT NULL "
        "  AND unixepoch(captured_at_utc) >= unixepoch(?) LIMIT 1",
        (int(canonical_window_key), floor.account_key,
         floor.floor_at_utc or "1970-01-01T00:00:00Z"),
    ).fetchone() is not None


def _usage_snapshot_fold_decision(
    conn, payload, *, force_weekly_hold=False, reviewed_weekly_basis=None,
) -> UsageSnapshotFoldResult:
    """The apply-time accept/hold/skip decision for a Claude rate-limit obs —
    the predicate ported from `cmd_record_usage`'s insert guard
    (bin/_cctally_record.py), made at fold time (spec §4.5 / §5.3).

    Returns a :class:`UsageSnapshotFoldResult`. The two axes are evaluated
    INDEPENDENTLY, which is the #824 change:

      - the weekly leg takes the reset-aware 7d HWM clamp (`_reset_aware_floor`
        + reset-aware MAX + `hwm_clamp_applies`). A clamp no longer RETURNS; it
        sets `weekly.disposition = WEEKLY_HELD_CLAMP` and carries the maximum as
        `weekly.effective_pct`;
      - the 5h leg adjusts `five_hour.effective_pct` UP to the in-window MAX and
        never gates, exactly as before — but it now runs on the clamped path
        too, where the old early return meant the tick's five-hour reading was
        returned RAW and then discarded entirely by the pipeline;
      - `snapshot_action` then selects the materialized outcome from both.

    The clamp/hold distinction is what `_pipeline_claude_usage` gates the weekly
    milestone on, and the reason it must survive: a dedup skip AGREES with the
    stored row, so re-running the derivation chokepoints against it heals a
    killed tick; a hold CONTRADICTS it, so deriving a weekly milestone from the
    carried value fabricates a crossing (the 2026-09-01 incident, a fabricated
    13% milestone, and milestones are forward-only within an epoch).

    Every value returned is derived from the same `conn` state and payload, so
    the whole result is exactly as replay-deterministic as the boolean it
    replaces.

    ``payload["fold_policy"]`` (#825/#832 spec 4.7 revision 6) selects the
    policy the observation was captured under; a missing revision is the
    historical policy, whose decisions are unchanged. Under
    ``FOLD_POLICY_FIRST_POST_FLOOR`` the five-hour floor is the logically
    ordered reset event, ``payload["captured_at"]`` (the observation's
    retained capture instant) decides whether it can be an axis's first
    post-floor reading, an axis with no qualifying evidence since its floor
    is new evidence, and deduplication compares only against matching
    evidence (`_first_post_floor_unchanged`).
    """
    first_post_floor = (
        fold_policy_of(payload) == FOLD_POLICY_FIRST_POST_FLOOR)
    captured_at = payload.get("captured_at")
    week_start_date = payload["week_start_date"]
    week_start_at = payload.get("week_start_at")
    week_end_at = payload.get("week_end_at")
    weekly_percent = float(payload["weekly_percent"])
    five_hour_percent = payload.get("five_hour_percent")
    five_hour_window_key = payload.get("five_hour_window_key")
    # Account dimension (#341, review finding 11): every clamp/dedup query below
    # is scoped to the account being processed so two accounts writing into the
    # same week / same physical 5h window never clamp or dedup against each other.
    # Defaults to the reserved sentinel when the caller omits it (byte-stable on a
    # single-account install where every row shares one key).
    account_key = payload.get("account_key") or _lib_accounts.UNATTRIBUTED

    # ── Weekly axis ────────────────────────────────────────────────────────
    weekly_floor = resolve_weekly_axis_floor(
        conn, account_key=account_key, week_start_date=week_start_date,
        week_start_at=week_start_at, week_end_at=week_end_at)
    clamp_floor_iso = weekly_floor.floor_at_utc or "1970-01-01T00:00:00Z"
    # `weekly_observation_held = 0` (#769 S11): a held row's weekly value is a
    # copy of an OLDER row's, so counting it here would let pre-credit evidence
    # re-enter a post-credit maximum and clamp a genuine reading. The MAX is a
    # weekly read, and every weekly read excludes held rows.
    max_row = conn.execute(
        "SELECT MAX(weekly_percent) FROM weekly_usage_snapshots "
        "WHERE week_start_date = ? AND account_key = ? "
        "  AND weekly_observation_held = 0 "
        "  AND unixepoch(captured_at_utc) >= unixepoch(?)",
        (week_start_date, account_key, clamp_floor_iso),
    ).fetchone()
    max_v = max_row[0] if max_row else None
    weekly_held = force_weekly_hold or _lib_record.hwm_clamp_applies(
        weekly_percent, max_v)

    basis = None
    if weekly_held:
        # A reviewed hold may carry an old raw boundary. Its basis is selected
        # before reset/credit detection because five-hour credit can delete
        # that very row while preserving the held observation's 5h effect.
        basis = (
            reviewed_weekly_basis if force_weekly_hold
            else _latest_weekly_basis(
                conn, account_key, week_start_date=week_start_date)
        )
    weekly_effective = (
        basis.weekly_percent if force_weekly_hold and basis is not None
        else float(max_v) if weekly_held and max_v is not None
        else weekly_percent
    )

    weekly = WeeklyFold(
        raw_pct=weekly_percent,
        effective_pct=weekly_effective,
        disposition=WEEKLY_HELD_CLAMP if weekly_held else WEEKLY_OBSERVED,
        basis=basis,
    )

    # ── Five-hour axis ─────────────────────────────────────────────────────
    # Runs unconditionally. Before #824 the weekly clamp returned above this
    # block, so a weekly-clamped tick reported its five-hour reading RAW.
    adjusted_5h = five_hour_percent
    five_hour_disposition = FIVE_HOUR_MISSING
    five_hour_floor = None
    if (first_post_floor and five_hour_percent is not None
            and five_hour_window_key is not None):
        five_hour_disposition = FIVE_HOUR_AS_OBSERVED
        # Revision 6: ONE logically resolved floor serves the in-window
        # maximum here and the existence test below, and it is the floor the
        # statusline projection and the retry identity select.
        five_hour_floor = resolve_five_hour_axis_floor(
            conn, account_key=account_key,
            canonical_window_key=five_hour_window_key)
        max_5h_row = conn.execute(
            "SELECT MAX(five_hour_percent) FROM weekly_usage_snapshots "
            "WHERE five_hour_window_key = ? AND account_key = ? "
            "  AND unixepoch(captured_at_utc) >= unixepoch(?)",
            (int(five_hour_window_key), account_key,
             five_hour_floor.floor_at_utc or "1970-01-01T00:00:00Z"),
        ).fetchone()
        max_5h = max_5h_row[0] if max_5h_row else None
        if _lib_record.hwm_clamp_applies(float(five_hour_percent), max_5h):
            adjusted_5h = float(max_5h)
            five_hour_disposition = FIVE_HOUR_CLAMPED
        else:
            adjusted_5h = float(five_hour_percent)
    elif five_hour_percent is not None and five_hour_window_key is not None:
        five_hour_disposition = FIVE_HOUR_AS_OBSERVED
        # #943 spec 4.2.4: the older policy's floor is the shared resolver's
        # boundary too (it was an inline `COALESCE((SELECT
        # effective_reset_at_utc … ORDER BY id DESC LIMIT 1), epoch0)`), so a
        # genuine reading kept before a credit's exact boundary never clamps
        # a post-credit one. The rest of this policy is unchanged.
        older_floor = resolve_five_hour_axis_floor(
            conn, account_key=account_key,
            canonical_window_key=five_hour_window_key)
        max_5h_row = conn.execute(
            "SELECT MAX(five_hour_percent) FROM weekly_usage_snapshots "
            "WHERE five_hour_window_key = ? AND account_key = ? "
            "  AND unixepoch(captured_at_utc) >= unixepoch(?)",
            (int(five_hour_window_key), account_key,
             older_floor.floor_at_utc or "1970-01-01T00:00:00Z"),
        ).fetchone()
        max_5h = max_5h_row[0] if max_5h_row else None
        if _lib_record.hwm_clamp_applies(float(five_hour_percent), max_5h):
            adjusted_5h = float(max_5h)
            five_hour_disposition = FIVE_HOUR_CLAMPED
        else:
            adjusted_5h = float(five_hour_percent)

    # ── What the stored state already knows ────────────────────────────────
    # HELD-INCLUSIVE, deliberately. This is a five-hour read as much as a
    # weekly one: a held row carries the latest five-hour value, so excluding
    # it would make the next held tick look like new five-hour evidence and
    # write a duplicate row every tick. Its weekly value is either a copy of
    # its basis's (a hold-written row) or, for a row a weekly credit converted
    # to held (#825/#832 spec 4.7 revision 7), the row's own retired value.
    # That value only decides whether a reading repeating it on BOTH axes is
    # skipped as unchanged: a reading with new five-hour evidence is still
    # written, and a capture at or after the weekly floor under the
    # first-post-floor policy compares against the latest non-held post-floor
    # row instead (`_first_post_floor_unchanged`).
    last_week_start_date = (
        basis.week_start_date if force_weekly_hold and basis is not None
        else week_start_date
    )
    last = conn.execute(
        "SELECT weekly_percent, five_hour_percent, five_hour_window_key "
        "FROM weekly_usage_snapshots "
        "WHERE week_start_date = ? AND account_key = ? "
        "ORDER BY captured_at_utc DESC, id DESC LIMIT 1",
        (last_week_start_date, account_key),
    ).fetchone()
    last_5h = last[1] if last is not None else None
    last_window_key = last[2] if last is not None else None

    five_hour_unchanged = adjusted_5h is None or (
        last_5h is not None and float(last_5h) == float(adjusted_5h)
    )
    weekly_unchanged = (
        last is not None and float(last[0]) == weekly_percent
    )
    if first_post_floor:
        weekly_unchanged, five_hour_unchanged = _first_post_floor_unchanged(
            conn, account_key=account_key, captured_at=captured_at,
            weekly_floor=weekly_floor, week_start_date=week_start_date,
            week_end_at=week_end_at, weekly_percent=weekly_percent,
            weekly_held=weekly_held, five_hour_floor=five_hour_floor,
            five_hour_window_key=five_hour_window_key,
            adjusted_5h=adjusted_5h, last_week_start_date=last_week_start_date,
            historical=(weekly_unchanged, five_hour_unchanged))

    # ── The window-rollover heal, orthogonal to the action ─────────────────
    rollover_heal = False
    if adjusted_5h is not None and five_hour_window_key is not None:
        if last_window_key is None or int(last_window_key) != int(
            five_hour_window_key
        ):
            rollover_heal = conn.execute(
                "SELECT 1 FROM five_hour_blocks WHERE five_hour_window_key = ? "
                "  AND account_key = ? LIMIT 1",
                (int(five_hour_window_key), account_key),
            ).fetchone() is None

    five_hour = FiveHourFold(
        raw_pct=None if five_hour_percent is None else float(five_hour_percent),
        effective_pct=adjusted_5h,
        disposition=five_hour_disposition,
        window_key=None if five_hour_window_key is None
        else int(five_hour_window_key),
        rollover_heal=rollover_heal,
    )

    # ── The materialized outcome ───────────────────────────────────────────
    if weekly_held:
        # The weekly axis carries nothing new. An ordinary clamp writes only
        # for five-hour evidence, including on an explicit reviewed hold.
        # A held row also needs an accepted basis boundary to carry forward.
        if five_hour_unchanged or basis is None:
            action = SNAPSHOT_SKIP_NO_CHANGE
        else:
            action = SNAPSHOT_WRITE_HELD_5H
    else:
        action = (
            SNAPSHOT_SKIP_NO_CHANGE
            if weekly_unchanged and five_hour_unchanged
            else SNAPSHOT_WRITE_OBSERVED
        )

    return UsageSnapshotFoldResult(
        weekly=weekly, five_hour=five_hour, snapshot_action=action)


def _first_post_floor_unchanged(
    conn, *, account_key, captured_at, weekly_floor, week_start_date,
    week_end_at, weekly_percent, weekly_held, five_hour_floor,
    five_hour_window_key, adjusted_5h, last_week_start_date, historical,
):
    """Whether each axis carries NO new evidence under
    ``FOLD_POLICY_FIRST_POST_FLOOR`` (#825/#832 spec 4.7 revision 6), as
    ``(weekly_unchanged, five_hour_unchanged)``.

    A capture before an axis's floor can never be that axis's first post-floor
    reading, so it keeps the historical comparison (``historical``) for the
    weekly axis and a key-matching value comparison for the five-hour axis.
    A capture at or after the floor (equality qualifies) compares only with
    MATCHING evidence, and an axis with none since its floor is new evidence:

    - weekly: the latest NON-held row of the account's normalized weekly
      window (the boundary the row would be stored with: the first boundary
      the account established for the start date, else the tick's own) and
      floor segment, equal in value. A held row's carried value is not an
      independent observation. Unused while the weekly axis is held;
    - five-hour: the latest (held-inclusive) row of the week must carry the
      tick's canonical key, a valid percent and reset pair, a capture at or
      after the logical five-hour floor and the same effective value."""
    import _cctally_weekrefs

    weekly_unchanged, _ = historical
    if not weekly_held and captured_at_or_after_floor(captured_at, weekly_floor):
        _, canonical_end = _cctally_weekrefs._get_canonical_boundary_for_date(
            conn, week_start_date, account_key=account_key)
        latest = latest_post_floor_weekly_row(
            conn, weekly_floor, week_start_date=week_start_date,
            week_end_at=canonical_end or week_end_at)
        weekly_unchanged = (
            latest is not None and float(latest[0]) == weekly_percent)

    if adjusted_5h is None or five_hour_floor is None:
        return weekly_unchanged, True
    last = conn.execute(
        "SELECT five_hour_percent, five_hour_window_key, five_hour_resets_at, "
        "       captured_at_utc "
        "FROM weekly_usage_snapshots "
        "WHERE week_start_date = ? AND account_key = ? "
        "ORDER BY captured_at_utc DESC, id DESC LIMIT 1",
        (last_week_start_date, account_key),
    ).fetchone()
    same_value = (
        last is not None and last[0] is not None and last[1] is not None
        and int(last[1]) == int(five_hour_window_key)
        and float(last[0]) == float(adjusted_5h)
    )
    if not captured_at_or_after_floor(captured_at, five_hour_floor):
        return weekly_unchanged, same_value
    return weekly_unchanged, (
        same_value and last[2] is not None
        and captured_at_or_after_floor(last[3], five_hour_floor)
    )


# NOTE (rev 3): the direct obs -> weekly_usage_snapshots fold is GONE. That
# table is now written ONLY via `snapshot_accept` Model-A evts (spec §5.3); the
# accept/skip DECISION above (`_usage_snapshot_fold_decision`) is 6b's
# snapshot_accept deriver's to make, ONCE, at capture time — the decision itself
# is journaled, so replay never re-derives it.


def _apply_op_weekly_credit_floor(conn, record) -> None:
    """Fold a `record-credit` `op` into `weekly_credit_floors` (spec §5.3
    "fold op"). `INSERT OR IGNORE` dedups on both `journal_id` and the table's
    own `UNIQUE(week_start_date, effective_at_utc)`.

    A `--force` re-record (``payload["forced"]``) at the SAME effective second
    as the floor it replaces takes that slot over (F-I1-1, C3): it rewrites the
    occupying row to its own identity and values. Ignored, the forced op kept
    the old floor, and the op's `weekly_credit_effects` then deleted that old
    floor by its logical id (`floor_suppression`), so the week ended with no
    floor at all. With the slot taken over, the suppression names a journal id
    no row carries any more, in either fold order (the effects can also run
    first, deleting the old row before the insert), so live and replay both
    end with exactly the forced op's floor. A non-forced op (a first credit,
    a completion reusing the existing instant verbatim) keeps the
    insert-or-ignore semantics."""
    payload = record["payload"]
    account_key = payload.get("account_key") or _lib_accounts.UNATTRIBUTED
    columns = {
        "journal_id": record["id"],
        "week_start_date": payload["week_start_date"],
        "effective_at_utc": payload["effective_at_utc"],
        "observed_pre_credit_pct": float(payload["observed_pre_credit_pct"]),
        "applied_at_utc": payload.get("applied_at_utc", record["at"]),
        # Two-shaped stamp (#341 rev 4.1): evt/op carry account_key in the
        # payload. Default to the sentinel for legacy ops written pre-#341.
        "account_key": account_key,
    }
    _insert_or_ignore(conn, "weekly_credit_floors", columns)
    if payload.get("forced"):
        conn.execute(
            "UPDATE weekly_credit_floors SET journal_id = ?, "
            "       observed_pre_credit_pct = ?, applied_at_utc = ? "
            " WHERE account_key = ? AND week_start_date = ? "
            "   AND effective_at_utc = ? "
            "   AND journal_id IS NOT ?",
            (columns["journal_id"], columns["observed_pre_credit_pct"],
             columns["applied_at_utc"], account_key,
             columns["week_start_date"], columns["effective_at_utc"],
             columns["journal_id"]),
        )


# --------------------------------------------------------------------------
# accounts registry fold (#341, spec §1/§2). `account_observe` / `account_label`
# op lines fold into the `accounts` registry. Registered here so BOTH the live
# ingest (`_pipeline_op_fold`) AND `rebuild_stats_index` (its op-fold stream)
# derive the registry deterministically. `last_seen_utc` is NOT set here — it
# derives from the max `at` of any account-stamped line via
# `_derive_account_last_seen`, run after the fold in both paths.
# --------------------------------------------------------------------------

_LABEL_RANK = {"auto": 0, "switcher": 1, "user": 2}


def _label_rank(source: str | None) -> int:
    return _LABEL_RANK.get(source or "auto", 0)


def _apply_op_account_observe(conn, record) -> None:
    """Fold an `account_observe` op into the `accounts` registry. Idempotent:
    INSERT OR IGNORE creates the row on first sight, then the identity fields
    (provider/natural_id/email/plan_type) take the latest chronological value
    (canonical fold order = chronological), `first_seen_utc` keeps the MIN `at`,
    and an optional label is applied only when its provenance rank is >= the
    stored one (user > switcher > auto — never override a user label)."""
    p = record.get("payload") or {}
    key = p.get("account_key")
    at = record.get("at")
    if not key:
        return
    conn.execute(
        "INSERT OR IGNORE INTO accounts "
        "(account_key, provider, label_source, first_seen_utc, last_seen_utc) "
        "VALUES (?, ?, 'auto', ?, ?)",
        (key, p.get("provider"), at, at),
    )
    conn.execute(
        "UPDATE accounts SET provider = COALESCE(?, provider), "
        "  natural_id = COALESCE(?, natural_id), email = COALESCE(?, email), "
        "  plan_type = COALESCE(?, plan_type) WHERE account_key = ?",
        (p.get("provider"), p.get("natural_id"), p.get("email"),
         p.get("plan_type"), key),
    )
    if at is not None:
        conn.execute(
            "UPDATE accounts SET first_seen_utc = ? WHERE account_key = ? "
            "AND (first_seen_utc IS NULL OR ? < first_seen_utc)",
            (at, key, at),
        )
        conn.execute(
            "UPDATE accounts SET last_seen_utc = ? WHERE account_key = ? "
            "AND (last_seen_utc IS NULL OR ? > last_seen_utc)",
            (at, key, at),
        )
    inc_label = p.get("label")
    if inc_label is not None:
        inc_src = p.get("label_source") or "auto"
        row = conn.execute(
            "SELECT label_source FROM accounts WHERE account_key = ?", (key,)
        ).fetchone()
        cur_src = row[0] if row is not None else "auto"
        if _label_rank(inc_src) >= _label_rank(cur_src):
            conn.execute(
                "UPDATE accounts SET label = ?, label_source = ? "
                "WHERE account_key = ?",
                (inc_label, inc_src, key),
            )


def _apply_op_account_label(conn, record) -> None:
    """Fold an `account_label` op (a user rename) — always authoritative
    (label_source='user', the top of the precedence order)."""
    p = record.get("payload") or {}
    key = p.get("account_key")
    if not key:
        return
    at = record.get("at")
    conn.execute(
        "INSERT OR IGNORE INTO accounts "
        "(account_key, provider, label_source, first_seen_utc, last_seen_utc) "
        "VALUES (?, ?, 'auto', ?, ?)",
        (key, p.get("provider"), at, at),
    )
    conn.execute(
        "UPDATE accounts SET label = ?, label_source = 'user' "
        "WHERE account_key = ?",
        (p.get("label"), key),
    )


def _account_of(record) -> str | None:
    """The account_key a record contributes to `last_seen_utc`: the top-level
    `account` stamp on a data-bearing line, or an `account_observe`'s own key."""
    acct = record.get("account")
    if isinstance(acct, str) and acct:
        return acct
    if record.get("t") == "op":
        p = record.get("payload") or {}
        if p.get("kind") == "account_observe":
            k = p.get("account_key")
            if isinstance(k, str) and k:
                return k
    return None


def _derive_account_last_seen(conn, records) -> None:
    """Fold-time `last_seen_utc` derivation (spec §1): the MAX `at` of any
    account-stamped line advances an account's last-seen, so a stable account's
    last-seen keeps moving without extra observe records. Idempotent MAX update;
    runs after the fold in both the live cycle and rebuild. Only touches rows a
    prior observe already created (never invents an account row)."""
    latest: dict = {}
    for rec in records:
        if rec is None:
            continue
        key = _account_of(rec)
        at = rec.get("at")
        if not key or not at:
            continue
        prev = latest.get(key)
        if prev is None or at > prev:
            latest[key] = at
    _apply_account_last_seen(conn, latest)


def _apply_account_last_seen(conn, latest) -> None:
    """Apply a precomputed `{account_key: max_at}` map.

    Split out so the rebuild can accumulate the map during its single streaming
    pass (#496 S4 §4.2) instead of walking every record again inside the
    publication transaction. The rebuild's retained list no longer contains
    observations at all, so calling `_derive_account_last_seen` over it would
    silently drop every observation's contribution."""
    for key, at in latest.items():
        conn.execute(
            "UPDATE accounts SET last_seen_utc = ? WHERE account_key = ? "
            "AND (last_seen_utc IS NULL OR ? > last_seen_utc)",
            (at, key, at),
        )


# --------------------------------------------------------------------------
# legacy classifier (#341, spec §2). A DATA-BEARING journal line that lacks an
# `account` field is "legacy" (pre-cutover). Accounts-machinery records
# (account_observe / account_label ops, the cutover op) are recognised by their
# registered kinds and are NEITHER legacy NOR account-stamped data. This pure
# classifier maps a legacy line to its provider, then `legacy_account_key` maps
# that provider to the cutover mapping (Claude legacy -> the op's value; Codex
# legacy -> unattributed). Used at rebuild + by the cache backfill migration to
# normalise the missing account_key BEFORE insertion.
# --------------------------------------------------------------------------

# Old evt lines carry no top-level provider, so evt kind -> provider is a fixed
# table. `budget` is vendor-dependent (its payload `vendor` names the provider).
_EVT_KIND_PROVIDER = {
    "snapshot_accept": "claude",
    "weekly_cost_snapshot": "claude",
    "week_reset": "claude",
    "five_hour_credit": "claude",
    "five_hour_credit_boundary": "claude",
    "five_hour_block_open": "claude",
    "five_hour_block_close": "claude",
    "percent_milestone": "claude",
    "five_hour_milestone": "claude",
    "projected": "claude",
    "project_budget": "claude",
    "quota_alert_arming": "codex",
    "quota_threshold_event": "codex",
}

# Op kinds that are accounts-machinery (recognised, never classified as legacy).
# `codex_file_account` (#416 spec §3.3) joins them: it is the durable Codex
# attribution DECISION, and its sentinel form deliberately OMITS `account_key`
# — exactly the shape the legacy classifier keys on — so registration here is
# what keeps `_normalize_legacy_account_stamp` from ever retro-stamping it.
# Registering a kind here also feeds `_cctally_rederive.plan_claude_usage`'s
# `op_kinds` set, so the kind MUST additionally carry a
# `_lib_rederive._OP_CLASSIFICATIONS` entry or the re-derive planner raises
# `RederiveConflict` on every run.
# #500: the operator's attribution of an already-recorded Codex quota window,
# and its retraction. Machinery, not data-bearing: the payload's `account_key`
# is the SUBJECT of the assertion — the account the operator says the window
# belongs to — rather than the two-shaped stamp naming which account wrote the
# record.
#
# Registration is NOT what makes `classify_legacy_provider` and
# `_normalize_legacy_account_stamp` leave that field alone (review finding F7).
# Both already do: the former's `t == "op"` branch returns None for every kind
# except `weekly_credit_floor`, and the latter is gated on
# `_REAL_ACCOUNT_EVT_OP_KINDS`, which these kinds were never in. Removing these
# two names changes neither function's answer — verified by experiment.
# Registration's real effect is that `_cctally_rederive` unions this set into
# the `op_kinds` it hands `validate_family_registry`, so a registered kind MUST
# also carry a `_lib_rederive._OP_CLASSIFICATIONS` entry or the re-derive
# planner raises `RederiveConflict` on every run.
_ACCOUNTS_MACHINERY_KINDS = frozenset(
    ("account_observe", "account_label", "accounts_cutover",
     "claude_weekly_observation_decision",
     "codex_file_account",
     "codex_window_attribution", "codex_window_attribution_retract",
     # #825/#832 spec 5.1: the protocol ops and the versioned successors of the
     # two strict administrative kinds. None carries a target row to stamp.
     "account_bound_cutover", "legacy_spool_activity",
     "journal_protocol_resolution_v2",
     "claude_weekly_observation_decision_v2",
     # #797/#823/#840 spec 4.6 B2, B5: the revision-2 boundary op and the
     # successor of the repair acknowledgement.
     "account_bound_revision", "journal_protocol_resolution_v3",
     # #1019/#1014 spec 4.7 C2, C5: the revision-3 boundary op and the
     # successor of the repair acknowledgement.
     "account_bound_revision_v3", "journal_protocol_resolution_v4",
     # #944 spec 5.10: the durable Claude cost attribution decision. Its NULL
     # form OMITS `account_key` (the two-shaped stamp), exactly the shape the
     # legacy classifier keys on, and it carries no target row to stamp.
     "claude_cost_account",
     # #948 spec 6.2: the outcome quarantine's recovery ops. None carries a
     # target row to stamp.
     "legacy_spool_inventory_completion", "outcome_authority_completion",
     "outcome_axis_release"))

# Legacy-classifier exhaustiveness guard (#341, review finding P2-1). EVERY evt
# kind in `_EVT_SPECS` and every harvest kind in `_HARVEST_SPECS` must carry a
# classifier disposition: a provider verdict (a data-bearing real-account or
# `*`-family kind, via `_EVT_KIND_PROVIDER`), the vendor-tagged special case
# (`budget`, provider read from the payload `vendor`), or an explicit EXEMPTION.
# `weekly_credit_effects` is exempt because it is effects-only
# (`_EvtSpec.table is None`): it inserts NO target row, so nothing carries
# `account_key` to normalise — it only deletes stale-replica snapshots by their
# globally-unique `journal_id` (an account-agnostic key) and force-writes the
# account-agnostic hwm-7d statusline file. The exhaustiveness is asserted
# STRUCTURALLY by tests/test_accounts_journal.py (iterating both spec registries),
# so a future data-bearing kind cannot silently escape classification.
_CLASSIFIER_VENDOR_TAGGED_KINDS = frozenset(("budget",))
# `meter_rate_change` (#661 S2 §6.4) is EXEMPT for the same structural reason
# `weekly_credit_effects` is: this classifier exists to normalise the account
# of a LEGACY, unstamped line, and no such line can exist for this family. It
# was introduced with epoch 1011, every emission carries `payload.account_key`
# from the first one, and its target table has no unstamped history to
# normalise. Filing it under `_EVT_KIND_PROVIDER` would claim a fixed vendor
# for a family whose provider is a payload field, which is the failure the
# vendor-tagged case exists to avoid.
#
# `meter_rate_change_supersession` (#1015 spec 5.7) is exempt for the same
# reason: it was introduced with epoch 1022 and every emission carries
# `payload.account_key`.
_CLASSIFIER_EXEMPT_KINDS = frozenset((
    "weekly_credit_effects", "meter_rate_change",
    "meter_rate_change_supersession"))


def classify_legacy_provider(record) -> str | None:
    """Return the provider ('claude'|'codex') of a DATA-BEARING legacy record
    (obs/op/evt lacking an account stamp), or None when the record is not
    legacy data — an already-account-stamped line, an accounts-machinery record,
    an effects-only exempt kind, or an unknown kind (additive-evolution
    tolerance).

    Two-shaped already-stamped guard (#341 rev 4.1): obs carry the account on the
    top-level ``account`` field; evt/op carry it inside ``payload.account_key``.
    EITHER shape means the line is already account-stamped and is NOT legacy — a
    single-shape check would mis-classify a freshly account-stamped evt as legacy
    and re-normalise it."""
    if not isinstance(record, dict):
        return None
    payload = record.get("payload") or {}
    kind = payload.get("kind")
    # A line already carrying an account stamp (either shape) is not legacy.
    if isinstance(record.get("account"), str) and record.get("account"):
        return None
    if isinstance(payload.get("account_key"), str) and payload.get("account_key"):
        return None
    # Accounts-machinery records + effects-only exempt kinds carry no target row
    # to stamp — recognised by registration, never legacy data (review P3-D).
    if kind in _ACCOUNTS_MACHINERY_KINDS or kind in _CLASSIFIER_EXEMPT_KINDS:
        return None
    t = record.get("t")
    if t == "obs":
        if _obs_names_its_account(record):
            return None
        prov = record.get("provider")
        return prov if prov in ("claude", "codex") else None
    if t == "op":
        # weekly_credit_floor is the only legacy op family; it is Claude.
        return "claude" if kind == "weekly_credit_floor" else None
    if t == "evt":
        if kind in _CLASSIFIER_VENDOR_TAGGED_KINDS:
            vendor = payload.get("vendor")
            return vendor if vendor in ("claude", "codex") else None
        return _EVT_KIND_PROVIDER.get(kind)
    return None


def _obs_names_its_account(record) -> bool:
    """Whether an observation states its account explicitly although it has
    no top-level stamp (#825/#832 fix round C, 825-832-CD2-004).

    A current account-bound writer omits the top-level `account` exactly when
    its binding is `stably_absent`: the binding names `unattributed`
    DELIBERATELY, and live ingest reads it so. That omission is not the
    pre-#341 "never named an account" that legacy normalization maps to the
    `accounts_cutover` account, so a current-generation Claude observation is
    never legacy, and neither is one whose retained binding validates
    (`_lib_account_binding.load`) and names `unattributed` — the only binding
    a stampless observation can carry. Rebuild, live selection, completion and
    `db rederive` all normalize through here, so they agree with live ingest.
    A binding that names a real account, or fails validation, carries no such
    meaning for a stampless line and is left to the legacy rule.

    Claude only: a Codex observation's legacy mapping is `unattributed`
    already, and its quota cache leg distinguishes that sentinel from a NULL
    (no evidence) attribution, which this rule must not change."""
    if record.get("provider") != "claude":
        return False
    if _lib_account_protocol.is_stamped(record):
        return True
    document = (record.get("payload") or {}).get("account_binding")
    if document is None:
        return False
    import _lib_account_binding
    try:
        binding = _lib_account_binding.load(document)
    except (TypeError, ValueError, KeyError):
        return False
    return binding.account_key == _lib_accounts.UNATTRIBUTED


def legacy_account_key(record, claude_legacy_account: str) -> str | None:
    """Map a legacy record to the account_key to stamp: the cutover op's
    recorded Claude account for a Claude legacy line, `unattributed` for a Codex
    legacy line. Returns None when the record is not legacy data (caller leaves
    it untouched)."""
    prov = classify_legacy_provider(record)
    if prov is None:
        return None
    if prov == "claude":
        return claude_legacy_account
    return _lib_accounts.UNATTRIBUTED


def needs_cutover_attribution(record) -> bool:
    """Whether legacy normalization would stamp this observation's account
    (#1015 spec 5.1): an unstamped legacy observation, whose account is the
    cutover mapping (`legacy_account_key`). False for an explicitly stamped
    observation (an explicit `unattributed` included), for an account-aware
    stampless one (`_obs_names_its_account`, which live ingest reads as
    `unattributed`), and for anything that is not an observation. The ONE
    rule both `_normalize_legacy_account_stamp` and the rebuild's
    observation-index staging use, so the two cannot drift."""
    if not isinstance(record, dict) or record.get("t") != "obs":
        return False
    if isinstance(record.get("account"), str) and record.get("account"):
        return False
    return classify_legacy_provider(record) is not None


def cycle_cutover_claude(ctx) -> str:
    """The cutover op's Claude account (`unattributed` without one), resolved
    at most once per ingest cycle (#1015 spec 5.1)."""
    if ctx.cutover_claude is None:
        ctx.cutover_claude = resolve_cutover_claude_account()
    return ctx.cutover_claude


def lineage_owner(payload) -> "tuple[str, str] | None":
    """#1015 spec 5.1: the `(provider, account_key)` the evt fold stores for
    ``payload`` — the owner `_lib_quota_lineage.batch_footprint` attributes a
    correction to — after the fold's own defaults and WITHOUT legacy
    normalization (correction records are never normalized, so a payload
    without an account is owned by its table's default). None when the kind
    is unknown or its provider cannot be read."""
    if not isinstance(payload, dict):
        return None
    kind = payload.get("kind")
    account = payload.get("account_key")
    if not isinstance(account, str) or not account:
        account = None
    if kind == "weekly_credit_effects":
        # Effects-only: it deletes Claude snapshots by journal id, whatever
        # their account, and stores no row.
        return ("claude", "*")
    if kind in _CLASSIFIER_VENDOR_TAGGED_KINDS:
        vendor = payload.get("vendor")
        provider = vendor if vendor in ("claude", "codex") else None
        default = "*"
    elif kind in ("meter_rate_change", "meter_rate_change_supersession"):
        provider = payload.get("provider")
        if not isinstance(provider, str) or not provider:
            provider = None
        default = _lib_accounts.UNATTRIBUTED
    elif kind in _EVT_KIND_PROVIDER:
        provider = _EVT_KIND_PROVIDER[kind]
        default = ("*" if kind in _STAR_DEFAULT_EVT_KINDS
                   else _lib_accounts.UNATTRIBUTED)
    else:
        return None
    if provider is None:
        return None
    return (provider, account or default)


#: The `*`-family evt kinds whose target table defaults `account_key` to
#: `'*'` (`budget` is vendor-tagged and handled beside them).
_STAR_DEFAULT_EVT_KINDS = frozenset(("projected", "project_budget"))


# The REAL-account evt/op kinds whose missing account_key is normalised to the
# cutover mapping at rebuild (#341, handoff item 2). The `*`-families (`budget`,
# `projected`, `project_budget`) are DELIBERATELY excluded — they take the
# schema DEFAULT `'*'`, never the cutover account (spec §2 / scope matrix).
_REAL_ACCOUNT_EVT_OP_KINDS = frozenset((
    "snapshot_accept", "weekly_cost_snapshot", "week_reset", "five_hour_credit",
    "five_hour_credit_boundary", "five_hour_block_open",
    "five_hour_block_close", "percent_milestone", "five_hour_milestone",
    "weekly_credit_floor",
))


def _normalize_legacy_account_stamp(record, claude_legacy_account: str) -> None:
    """In-place two-shaped account normalisation for a legacy (pre-#341) record
    at rebuild (spec §2, handoff item 2). obs get a top-level ``account``; a
    REAL-account evt/op gets ``payload.account_key``. Already-stamped records,
    ``*``-families, and unknown/machinery kinds are left untouched — so a rebuild
    over a cutover-op'd journal reproduces pre-feature Claude data under the op's
    account and pre-feature Codex data under ``unattributed`` (acceptance 4)."""
    if not isinstance(record, dict):
        return
    t = record.get("t")
    if t == "obs":
        if not needs_cutover_attribution(record):
            return
        key = legacy_account_key(record, claude_legacy_account)
        if key is not None:
            record["account"] = key
        return
    if t in ("evt", "op"):
        payload = record.get("payload")
        if not isinstance(payload, dict):
            return
        if payload.get("kind") not in _REAL_ACCOUNT_EVT_OP_KINDS:
            return
        if isinstance(payload.get("account_key"), str) and payload.get("account_key"):
            return
        key = legacy_account_key(record, claude_legacy_account)
        if key is not None:
            payload["account_key"] = key


# Obs/op fold registry (spec §5.3 "fold op"). Keyed by `payload.kind`; the
# built-in `_pipeline_op_fold` pipeline hook dispatches through it. 6b may
# register more op folds; obs no longer fold directly (see the NOTE above).
def _apply_op_weekly_observation_decision(conn, record) -> None:
    """#797/#823/#840 spec 4.3: project a reviewed weekly decision op into
    `claude_weekly_observation_decisions`, the read-time weekly eligibility
    of provider samples. It writes nothing else: the decision's accounting
    effect is still the scratch replay's (`db rederive`)."""
    import _cctally_oauth_samples
    _cctally_oauth_samples.apply_weekly_observation_decision_op(conn, record)


FOLD_APPLIERS = {
    "weekly_credit_floor": _apply_op_weekly_credit_floor,
    "account_observe": _apply_op_account_observe,
    "account_label": _apply_op_account_label,
    "claude_weekly_observation_decision": _apply_op_weekly_observation_decision,
    "claude_weekly_observation_decision_v2": (
        _apply_op_weekly_observation_decision),
}


# --------------------------------------------------------------------------
# evt fold appliers (step 4a replay + the emit_model_a apply path)
# --------------------------------------------------------------------------

_BLOCK_CHILDREN = (
    ("_models", "five_hour_block_models"),
    ("_projects", "five_hour_block_projects"),
)
_BLOCK_CHILD_KEYS = frozenset(k for k, _t in _BLOCK_CHILDREN)


def _replace_block_children(
    conn, block_id, parent_account, parent_window, children
) -> None:
    """Materialize one frozen block's child sets exactly.

    A close event owns the complete model/project membership, so replay and
    convergence replace both sets rather than relying on natural-key
    ``INSERT OR IGNORE``. This removes stale children and restores missing
    children while preserving the parent rowid used by milestone FKs.

    A stored set that already equals the replacement is left in place
    (#1050): a DELETE and re-INSERT of identical rows would advance the
    content revision on every repeated fold or convergence.
    """
    for payload_key, child_table in _BLOCK_CHILDREN:
        if parent_account is None:
            predicate = "five_hour_window_key = ?"
            params = (int(parent_window),)
        else:
            predicate = "account_key = ? AND five_hour_window_key = ?"
            params = (parent_account, int(parent_window))
        rows = []
        for child in children.get(payload_key, []):
            cols = dict(child)
            cols["block_id"] = int(block_id)
            if parent_account is not None:
                cols["account_key"] = parent_account
            rows.append(cols)
        if _lib_stats_content_revision.child_set_unchanged(
                conn, child_table, five_hour_window_key=int(parent_window),
                account_key=parent_account, replacement=rows):
            continue
        conn.execute(
            f"DELETE FROM {child_table} WHERE {predicate}", params
        )
        for cols in rows:
            _insert_or_ignore(conn, child_table, cols, strict=True)


def _apply_generic_evt(conn, evt):
    """Fold an evt line into its target table (spec §5.3), returning the sqlite
    cursor of the `INSERT OR IGNORE`.

    Table + logical-FK spec come from `_EVT_SPECS[payload['kind']]`. Non-FK
    payload keys map to same-named columns; FK-ref keys resolve logical ids to
    rowids via `_resolve_ref`. `INSERT OR IGNORE` keyed on `journal_id` (and the
    table's natural-key UNIQUE) makes replay idempotent. An unknown kind, or a
    spec with no `table`, is a no-op (additive-evolution tolerance, spec §4.2).
    """
    payload = evt.get("payload") or {}
    spec = _EVT_SPECS.get(payload.get("kind"))
    if spec is None or spec.table is None:
        return None
    cols = {"journal_id": evt["id"]}
    for key, value in payload.items():
        # `journal_identity_version` names how the event id was minted (#869
        # alert-latch re-fire incarnations: bm2/pjm2/pbm2); it is journal
        # metadata, never a column.
        if key in ("kind", "_pricing", "journal_identity_version"):
            continue
        if key in spec.fk_refs:
            column, ref_table = spec.fk_refs[key]
            try:
                cols[column] = _resolve_fold_ref(
                    conn, evt, column, ref_table, value)
            except UnresolvedFoldReference as exc:
                # Reported, never swallowed by the `INSERT OR IGNORE` below:
                # the target column is NOT NULL, so the insert would drop the
                # row without a word (#825/#832 Task 4.0).
                _report_unresolved_fold_reference(exc)
                return None
        else:
            cols[key] = value
    # Re-derive any projection-FK columns from a journaled natural-key column
    # (spec §5.3 — e.g. five_hour_milestones.block_id from five_hour_window_key,
    # since the open block is a projection with no logical id).
    acct = cols.get("account_key")
    for column, (ref_table, lookup_col) in spec.derived_fk.items():
        cols[column] = _derived_fk_value(
            conn, ref_table, lookup_col, cols.get(lookup_col), acct)
    return _insert_or_ignore(conn, spec.table, cols)


def _derived_fk_value(conn, ref_table, lookup_col, lookup_value, account_key):
    """Resolve one derived (re-derived-at-fold) FK column (spec §5.3).

    Composite `(account_key, <lookup_col>)` when the row carries an account
    (#341, review finding 3): a shared physical 5h window resolves THIS
    account's block, so a milestone never attaches to another account's block.
    0 when unresolvable. The SINGLE home of this rule — the fold applier and the
    #374 duplicate-path validation must agree by construction, not by copy."""
    if account_key is not None:
        row = conn.execute(
            f"SELECT id FROM {ref_table} "
            f"WHERE {lookup_col} = ? AND account_key = ?",
            (lookup_value, account_key),
        ).fetchone()
    else:
        row = conn.execute(
            f"SELECT id FROM {ref_table} WHERE {lookup_col} = ?",
            (lookup_value,),
        ).fetchone()
    return int(row[0]) if row is not None else 0


def _apply_weekly_credit_effects(conn, evt, *, projection_writes=True):
    """Apply a `weekly_credit_effects` evt (spec §5.3 event+effects). The
    same-window sub-25pp credit writes NO reset row, so its DESTRUCTIVE effects
    ride this vehicle: delete the stale-replica snapshots by their logical
    `journal_id` (idempotent — deleting an already-absent id is a clean no-op),
    then force the HWM floor file down (mirrors `_apply_credit` step 4b; an
    idempotent overwrite). The synthetic post-credit snapshots ride their own
    `snapshot_accept` evts. Effects-only — no target-table row, so no journal_id
    of its own; convergence is the natural idempotence of DELETE + overwrite.

    A ``--force`` re-record's destructive clear (the ingest-path replacement for
    ``_force_clear_credit``) rides the SAME evt: ``suppression`` also carries the
    OLD command-owned synthetic snapshots' `journal_id`s (deleted from the same
    ``weekly_usage_snapshots`` table), and ``floor_suppression`` carries the OLD
    ``weekly_credit_floors`` rows' `journal_id`s (the prior credit's floor,
    NEVER the new op's own floor — the op fold owns that). Both delete by logical
    id, so replay reproduces the clear deterministically and idempotently; the
    NEW floor + NEW synthetic are keyed by the current op's id and never appear
    in either list, so this effect is order-independent w.r.t. them (spec §5.3)."""
    payload = evt.get("payload") or {}
    table = payload.get("suppression_table", "weekly_usage_snapshots")
    for logical_id in (payload.get("suppression") or []):
        if table == "weekly_usage_snapshots":
            # #825/#832 spec 4.7 revision 7 (fix round K16b): the stale-replica
            # effects retire WEEKLY evidence only. A `--force` clear's old
            # synthetic rides the same list and is removed (see
            # `_retire_weekly_effects`).
            _retire_weekly_effects(conn, logical_id)
            continue
        conn.execute(f"DELETE FROM {table} WHERE journal_id = ?", (logical_id,))
    for logical_id in (payload.get("floor_suppression") or []):
        conn.execute(
            "DELETE FROM weekly_credit_floors WHERE journal_id = ?", (logical_id,))
    floor = payload.get("hwm_floor")
    if floor and projection_writes:
        try:
            (_cctally_core.APP_DIR / "hwm-7d").write_text(
                f"{floor['week_start_date']} {floor['weekly_percent']}\n"
            )
        except OSError:
            pass
    return None


def _apply_quota_alert_arming(conn, evt):
    """Fold a `quota_alert_arming` evt (spec §5.3 "state", Task 7 Item 5). The
    quota-alert arming boundary is journaled state — its `activated_at_utc` is a
    forward-only alert boundary that MUST survive a stats.db rebuild so the
    reconcile honors it (no historical re-fires). Activation records UPSERT the
    natural key; explicit disarm records DELETE that same account-qualified key.
    Canonical replay therefore leaves the latest retained state in force, and
    re-applying either transition is a clean no-op. `quota_alert_arming` has no
    `journal_id` column (it is not in the Task-4 additive list); idempotence is
    the natural-key upsert/delete, not a journal_id INSERT OR IGNORE."""
    p = evt.get("payload") or {}
    # account_key (#341) is part of the arming identity/UNIQUE. A live-emitted evt
    # carries payload.account_key; a legacy (pre-#341) cutover-exported arming has
    # none -> normalise to the sentinel (Codex legacy -> unattributed) so the
    # NOT NULL column always receives a value.
    account_key = p.get("account_key") or _lib_accounts.UNATTRIBUTED
    if p.get("state") == "disarmed":
        conn.execute(
            "DELETE FROM quota_alert_arming "
            "WHERE source=? AND source_root_key=? AND account_key=? "
            "AND logical_limit_key=? AND observed_slot=? AND window_minutes=?",
            (
                p.get("source"), p.get("source_root_key"), account_key,
                p.get("logical_limit_key"), p.get("observed_slot"),
                p.get("window_minutes"),
            ),
        )
        return None
    conn.execute(
        "INSERT INTO quota_alert_arming "
        "(source, source_root_key, logical_limit_key, observed_slot, "
        " window_minutes, rule_fingerprint, activated_at_utc, account_key) "
        "VALUES (?,?,?,?,?,?,?,?) "
        "ON CONFLICT(source, source_root_key, account_key, logical_limit_key, "
        "            observed_slot, window_minutes) DO UPDATE SET "
        "  rule_fingerprint=excluded.rule_fingerprint, "
        "  activated_at_utc=excluded.activated_at_utc",
        (p.get("source"), p.get("source_root_key"), p.get("logical_limit_key"),
         p.get("observed_slot"), p.get("window_minutes"),
         p.get("rule_fingerprint"), p.get("activated_at_utc"), account_key),
    )
    return None


#: One `meter_rate_change_events` row, addressed by NAME (#750 S2).
#:
#: Every field name IS the column name it writes, which is what lets the
#: INSERT below derive its column list from this declaration rather than
#: restating it, and lets `_backfill_meter_rate_change_evidence` read the
#: evidence by attribute. The four evidence values were read positionally as
#: `row[8]` through `row[11]`, so reordering these fields would have left the
#: INSERT and that UPDATE writing different columns, silently, with nothing
#: reporting the disagreement and no import-time failure.
_MeterRateChangeRow = collections.namedtuple("_MeterRateChangeRow", (
    "provider", "account_key", "effective_from", "previous_units_per_point",
    "new_units_per_point", "severity", "detected_at_utc", "created_at_utc",
    "withholding_status", "detector_input_causes", "composition_provenance",
    "baseline_withheld_days", "fit_lineage"))

_MRC_ROW_COLUMNS = ", ".join(_MeterRateChangeRow._fields)
_MRC_ROW_PLACEHOLDERS = ",".join("?" for _ in _MeterRateChangeRow._fields)


def _meter_rate_change_row(evt) -> "_MeterRateChangeRow | None":
    """The row `meter_rate_change_events` takes, or None for a bad payload.

    Normalising rather than trusting the payload keeps a malformed record from
    raising here and prefix-stopping the whole fold.
    """
    p = evt.get("payload") or {}
    provider = p.get("provider")
    effective_from = p.get("effective_from")
    if not provider or not effective_from:
        return None
    try:
        previous = float(p.get("previous_units_per_point"))
        new = float(p.get("new_units_per_point"))
    except (TypeError, ValueError):
        return None
    account_key = p.get("account_key") or _lib_accounts.UNATTRIBUTED
    created = p.get("created_at_utc") or evt.get("at")
    # #690: version-aware. A v1 payload carries none of the four evidence
    # keys, so `.get` yields None and the row materializes them as NULL — the
    # legacy state, which is honest rather than fabricated. A v2 payload
    # carries them and they materialize directly. Read by KEY PRESENCE rather
    # than by branching on `payload_version`, so a v2 record that lost a key
    # degrades to null on that one field instead of failing the whole fold.
    days = p.get("baseline_withheld_days")
    try:
        days = None if days is None else int(days)
    except (TypeError, ValueError):
        days = None
    return _MeterRateChangeRow(
        provider=str(provider),
        account_key=str(account_key),
        effective_from=str(effective_from),
        previous_units_per_point=previous,
        new_units_per_point=new,
        severity=str(p.get("severity") or "info"),
        detected_at_utc=str(p.get("detected_at_utc") or created or ""),
        created_at_utc=str(created or ""),
        withholding_status=_text_or_none(p.get("withholding_status")),
        detector_input_causes=_text_or_none(p.get("detector_input_causes")),
        composition_provenance=_text_or_none(p.get("composition_provenance")),
        baseline_withheld_days=days,
        # #1015 spec 5.7: the frozen transition lineage a newly emitted v2
        # payload carries, as canonical JSON; NULL for every payload written
        # before #1015 (assessed as a legacy transition).
        fit_lineage=_canonical_json_or_none(p.get("fit_lineage")))


def _canonical_json_or_none(value) -> "str | None":
    """`value` as canonical JSON, or None for an absent or non-object one."""
    if not isinstance(value, dict):
        return None
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False)


def _text_or_none(value) -> "str | None":
    """`str(value)` unless it is None, which stays None (#690).

    NULL and `'[]'` are distinct states on the evidence columns, so a blanket
    `str(...)` would turn the legacy state into the string `'None'` and a
    reader could no longer tell them apart.
    """
    return None if value is None else str(value)


def _insert_meter_rate_change(conn, evt) -> bool:
    """Insert one rate-change row. True when THIS call created it.

    The return value is the §6.5 step-5 predicate: a notification is queued
    only when the insert actually created a row, so a crash-replayed
    duplicate, an ordinary re-run and a rebuild all converge silently. It is
    `rowcount`, never `lastrowid` — the same predicate the milestone families
    use, because `lastrowid` is left over from a previous insert when
    `INSERT OR IGNORE` ignores.
    """
    row = _meter_rate_change_row(evt)
    if row is None:
        return False
    # The column list is DERIVED from `_MeterRateChangeRow._fields`, not
    # restated: the tuple's field names are the column names, so a field
    # reordered or renamed there moves this statement with it rather than
    # shifting every value one column over (#750 S2).
    cur = conn.execute(
        f"INSERT OR IGNORE INTO meter_rate_change_events "
        f"({_MRC_ROW_COLUMNS}) VALUES ({_MRC_ROW_PLACEHOLDERS})", row)
    created = cur.rowcount == 1
    if not created:
        _backfill_meter_rate_change_evidence(conn, row)
    return created


def _backfill_meter_rate_change_evidence(conn, row) -> None:
    """Fill NULL evidence columns on an existing row from a v2 payload (#690).

    Replay order is not guaranteed, so the fold has to be ASYMMETRIC. A v2
    record arriving after a v1 record for the same natural key must be able to
    supply the evidence the v1 record could not, and a v1 record arriving
    after a v2 record must not erase it.

    Both directions fall out of one rule: write a column only where the stored
    value IS NULL and the incoming value is not. A v1 payload carries all four
    as None, so its backfill is a no-op and cannot erase; a v2 payload fills
    exactly the columns still unknown. It is not a general upsert — an
    incoming non-null value never overwrites a stored non-null one, because
    the first evidence recorded for an identity came from the analysis that
    actually admitted it.

    Deliberately SEPARATE from the insert rather than an `ON CONFLICT DO
    UPDATE`. `_insert_meter_rate_change` returns `cur.rowcount == 1` as the
    §6.5 step-5 predicate that gates a notification, and a conflicting upsert
    reports `rowcount == 1` for an UPDATE too — which would re-fire a
    notification for every replayed duplicate. Keeping the backfill in its own
    statement leaves that predicate meaning exactly "this call created the
    row".
    """
    # Read by NAME (#750 S2). These four were `row[8]` through `row[11]`, and
    # the natural key was `row[0]` through `row[2]`; a reordering of
    # `_MeterRateChangeRow` would have moved the INSERT's column list and left
    # this UPDATE reading the old positions, writing wrong values into the
    # right columns with nothing raising.
    if (row.withholding_status is None and row.detector_input_causes is None
            and row.composition_provenance is None
            and row.baseline_withheld_days is None
            and row.fit_lineage is None):
        return
    conn.execute(
        "UPDATE meter_rate_change_events SET "
        " withholding_status = COALESCE(withholding_status, ?),"
        " detector_input_causes = COALESCE(detector_input_causes, ?),"
        " composition_provenance = COALESCE(composition_provenance, ?),"
        " baseline_withheld_days = COALESCE(baseline_withheld_days, ?),"
        " fit_lineage = COALESCE(fit_lineage, ?) "
        "WHERE provider = ? AND account_key = ? AND effective_from = ?",
        (row.withholding_status, row.detector_input_causes,
         row.composition_provenance, row.baseline_withheld_days,
         row.fit_lineage, row.provider, row.account_key,
         row.effective_from))


def _apply_meter_rate_change(conn, evt):
    """Fold a `meter_rate_change` evt (#661 S2 §6.4/§6.5).

    `meter_rate_change_events` is the durable forward-only latch that one
    provider metering-rate transition was recorded. It has no `journal_id`
    column, so idempotence rides the natural-key `INSERT OR IGNORE` exactly as
    `quota_alert_arming` and `quota_threshold_events` do rather than an
    `INSERT OR IGNORE` on the journal id.

    Replay reaches this applier with NO `IngestContext`, so it is
    structurally unable to queue a notification — invariant (iv), and the
    reason a rebuild cannot re-fire history. `notified_at` is deliberately not
    journaled and not touched here: whether a notification was dispatched is a
    local delivery fact, not a durable one, and replaying a stale value would
    fight the live path.
    """
    _insert_meter_rate_change(conn, evt)
    return None


#: #1015 spec 5.7: the supersession evt kind and its id prefix.
MRC_SUPERSESSION_KIND = "meter_rate_change_supersession"
MRC_SUPERSESSION_PREFIX = "mrcs"
MRC_SUPERSESSION_REASON = "reviewed-correction"


def meter_rate_change_supersession_id(provider, account_key,
                                      effective_from) -> str:
    """`mrcs:<first 16 hex of sha256("<provider>|<account>|<from>")>`: exactly
    one supersession event per transition identity (spec 5.7)."""
    digest = hashlib.sha256(
        f"{provider}|{account_key}|{effective_from}".encode("utf-8"))
    return f"{MRC_SUPERSESSION_PREFIX}:{digest.hexdigest()[:16]}"


def _insert_meter_rate_change_supersession(conn, evt) -> bool:
    """Fold one supersession payload into its natural-key row. True when
    THIS call created it; a malformed payload folds nothing rather than
    prefix-stopping the fold."""
    p = evt.get("payload") or {}
    provider = p.get("provider")
    effective_from = p.get("effective_from")
    if not provider or not effective_from:
        return False
    account_key = p.get("account_key") or _lib_accounts.UNATTRIBUTED
    corrections = p.get("corrections")
    if not isinstance(corrections, list):
        corrections = []
    created = p.get("created_at_utc") or evt.get("at") or ""
    cur = conn.execute(
        "INSERT OR IGNORE INTO meter_rate_change_supersessions "
        "(provider, account_key, effective_from, reason, corrections, "
        " superseded_at_utc, created_at_utc) VALUES (?,?,?,?,?,?,?)",
        (str(provider), str(account_key), str(effective_from),
         str(p.get("reason") or MRC_SUPERSESSION_REASON),
         json.dumps(corrections, sort_keys=True, separators=(",", ":"),
                    ensure_ascii=False),
         str(p.get("superseded_at_utc") or created), str(created)))
    return cur.rowcount == 1


def _apply_meter_rate_change_supersession(conn, evt):
    """Fold a `meter_rate_change_supersession` evt (#1015 spec 5.7).

    Supersession is terminal and idempotent: the natural-key `INSERT OR
    IGNORE` keeps the first row, so a replayed or re-emitted event changes
    nothing. The payload is self-sufficient, so a rebuild needs neither the
    calibration file nor the transition's own row."""
    _insert_meter_rate_change_supersession(conn, evt)
    return None


def _apply_quota_threshold_event(conn, evt):
    """Fold a `quota_threshold_event` evt (#416 spec §7.2, review F13).

    `quota_threshold_events` is TERMINAL alert evidence: each row records that a
    threshold was crossed and either alerted or was suppressed as backfill, with
    the exact moment it happened. It is in NEITHER `_HARVEST_SPECS` (eight
    families, none of them this one) nor — before #416 — `_CUTOVER_SPECS`, and
    `rematerialize_quota_projection_for_rebuild` runs with
    `alert_eligible_roots=frozenset()`, so a rebuild could not recreate an
    `alerted` row at all. Every rebuild silently discarded the evidence that an
    alert had already fired, which is what would let it fire again.

    Convergence is a natural-key UPSERT, exactly like `_apply_quota_alert_arming`
    — the table has no `journal_id` column, so idempotence cannot ride an
    `INSERT OR IGNORE` on the journal id. The upsert restores `disposition`,
    `alerted_at` and `suppressed_at` VERBATIM, which matters because the rebuild's
    re-materialization pass can legitimately re-derive the same crossing as a
    fresh `suppressed_backfill` row: whichever of the two runs second, the
    journaled terminal fact is what stands.

    `orphaned_at` is deliberately NOT journaled and NOT touched here. It marks a
    window whose evidence has since vanished, and `_orphan_unseen` re-derives it
    from the current projection on every pass — replaying a stale value would
    fight that.
    """
    p = evt.get("payload") or {}
    account_key = p.get("account_key") or _lib_accounts.UNATTRIBUTED
    disposition = p.get("disposition")
    alerted_at = p.get("alerted_at")
    suppressed_at = p.get("suppressed_at")
    # The table's CHECK pairs disposition with exactly one timestamp. Normalize
    # rather than trust the payload, so a malformed record cannot raise here and
    # prefix-stop the whole fold.
    if disposition == "alerted":
        suppressed_at = None
        alerted_at = alerted_at or p.get("created_at_utc")
    elif disposition == "suppressed_backfill":
        alerted_at = None
        suppressed_at = suppressed_at or p.get("created_at_utc")
    else:
        return None
    conn.execute(
        "INSERT OR IGNORE INTO quota_threshold_events "
        "(source, source_root_key, logical_limit_key, observed_slot, "
        " window_minutes, resets_at_utc, threshold, qualifying_kind, "
        " qualifying_percent, projected_percent, severity, created_at_utc, "
        " disposition, alerted_at, suppressed_at, account_key) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(source, source_root_key, account_key, logical_limit_key, "
        "            observed_slot, window_minutes, resets_at_utc, threshold) "
        "DO UPDATE SET "
        "  qualifying_kind=excluded.qualifying_kind, "
        "  qualifying_percent=excluded.qualifying_percent, "
        "  projected_percent=excluded.projected_percent, "
        "  severity=excluded.severity, "
        "  created_at_utc=excluded.created_at_utc, "
        "  disposition=excluded.disposition, "
        "  alerted_at=excluded.alerted_at, "
        "  suppressed_at=excluded.suppressed_at",
        (p.get("source"), p.get("source_root_key"), p.get("logical_limit_key"),
         p.get("observed_slot"), p.get("window_minutes"), p.get("resets_at_utc"),
         p.get("threshold"), p.get("qualifying_kind"),
         p.get("qualifying_percent"), p.get("projected_percent"),
         p.get("severity"), p.get("created_at_utc"), disposition,
         alerted_at, suppressed_at, account_key),
    )
    return None


def _apply_block_close(conn, evt):
    """Fold one authoritative frozen-block fact.

    A replay may meet an existing open projection under the same
    ``(account_key, five_hour_window_key)`` natural key. ``INSERT OR IGNORE``
    alone would silently leave that mutable row and its children in place, so
    the event now converges the existing parent in place and replaces both
    child sets exactly. The parent rowid is preserved for milestone FKs.
    """
    payload = evt.get("payload") or {}
    parent = {"journal_id": evt["id"]}
    children = {}
    for key, value in payload.items():
        if key in ("kind", "_pricing"):
            continue
        if key in _BLOCK_CHILD_KEYS:
            children[key] = value or []
            continue
        parent[key] = value
    _insert_or_ignore(conn, "five_hour_blocks", parent)

    p_acct = parent.get("account_key")
    if p_acct is not None:
        prow = conn.execute(
            "SELECT id, journal_id, account_key, five_hour_window_key "
            "FROM five_hour_blocks "
            "WHERE five_hour_window_key = ? AND account_key = ?",
            (parent.get("five_hour_window_key"), p_acct),
        ).fetchone()
    else:
        prow = conn.execute(
            "SELECT id, journal_id, account_key, five_hour_window_key "
            "FROM five_hour_blocks "
            "WHERE five_hour_window_key = ?",
            (parent.get("five_hour_window_key"),),
        ).fetchone()
    if prow is None:
        raise JournalError(
            f"five_hour_block_close {evt['id']} did not materialize its parent"
        )
    block_id = int(prow[0])
    existing_journal_id = prow[1]
    if existing_journal_id not in (None, evt["id"]):
        raise JournalError(
            f"five_hour_block_close {evt['id']} collided with "
            f"{existing_journal_id} on its parent natural key"
        )
    assignments = ", ".join(f"{name} = ?" for name in parent)
    conn.execute(
        f"UPDATE five_hour_blocks SET {assignments} WHERE id = ?",
        (*parent.values(), block_id),
    )
    _replace_block_children(conn, block_id, prow[2], prow[3], children)
    return None


#: The open block's columns its opening fact owns (#956 spec 4.6.3): the
#: start columns and the creation clock. A convergence to a new opening
#: payload moves exactly these on a still-open, unclosed block.
_BLOCK_OPENING_START_COLUMNS = (
    "five_hour_resets_at", "block_start_at", "first_observed_at_utc",
    "seven_day_pct_at_block_start", "created_at_utc",
)


def _block_opening_row(conn, account_key, window_key):
    return conn.execute(
        "SELECT * FROM five_hour_block_openings "
        " WHERE account_key = ? AND five_hour_window_key = ?",
        (account_key, int(window_key)),
    ).fetchone()


def _materialize_opened_block(conn, seed) -> None:
    """Insert the OPEN block one opening fact describes, if its window has no
    block row yet (#956 spec 4.6.3): start columns from the seed, end columns
    from its opening reading, zero totals, NULL provenance, open, and both
    clocks from the seed's `created_at_utc`. `journal_id` stays NULL, so a
    later `five_hour_block_close` fold takes the row over; the end columns and
    accounting are then set by the capture-order projection (`_cctally_
    five_hour.project_open_block_end`) at the caller's next flush."""
    conn.execute(
        """
        INSERT OR IGNORE INTO five_hour_blocks (
          five_hour_window_key, five_hour_resets_at, block_start_at,
          first_observed_at_utc, last_observed_at_utc,
          final_five_hour_percent,
          seven_day_pct_at_block_start, seven_day_pct_at_block_end,
          crossed_seven_day_reset,
          total_input_tokens, total_output_tokens,
          total_cache_create_tokens, total_cache_read_tokens,
          total_cost_usd, pricing_provenance_json, is_closed,
          created_at_utc, last_updated_at_utc, account_key
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, 0, 0, 0, 0, 0, NULL, 0, ?, ?, ?)
        """,
        (
            int(seed["five_hour_window_key"]), seed["five_hour_resets_at"],
            seed["block_start_at"], seed["first_observed_at_utc"],
            seed["first_observed_at_utc"], seed["five_hour_percent"],
            seed["seven_day_pct_at_block_start"],
            seed["seven_day_pct_at_block_start"],
            seed["created_at_utc"], seed["created_at_utc"],
            seed["account_key"],
        ),
    )


def _apply_five_hour_block_open(conn, evt):
    """Fold one `five_hour_block_open` fact (#956 spec 4.6.3, order 35).

    Insert-or-ignore the opening row on its natural key, then materialize the
    open block it describes (`_materialize_opened_block`) from the row as
    stored. The block therefore exists before the five-hour milestones
    (order 60) fold, on a rebuild and on ingest step 4a's crash replay alike,
    so their derived `block_id` resolves; a later `five_hour_block_close`
    (order 40) converges the row in place, so a closed fact always wins."""
    result = _apply_generic_evt(conn, evt)
    payload = evt.get("payload") or {}
    account_key = payload.get("account_key")
    window_key = payload.get("five_hour_window_key")
    if not isinstance(account_key, str) or window_key is None:
        return result
    seed = _block_opening_row(conn, account_key, window_key)
    if seed is not None:
        _materialize_opened_block(conn, seed)
    return result


def _refresh_account_open_blocks(conn, account_key) -> None:
    """Re-project every open block of ``account_key`` now (#956 spec 4.6.3):
    an opening's convergence or removal changes the window set ownership is
    resolved over. Used on the journal's convergence paths, which run with no
    ingest context."""
    import _cctally_record
    _cctally_record.mark_account_open_blocks_dirty(
        conn, None, account_key, as_of=_now_iso())


def _converge_opened_block(conn, seed_rowid) -> None:
    """The opening fact's coupled convergence (#956 spec 4.6.3), after its
    row was brought to a new effective payload: a still-open block of the
    window that no close owns (`journal_id` NULL) takes the new seed's start
    columns, and every open block of the account is re-projected. A closed
    block is a journaled fact and is never touched."""
    seed = conn.execute(
        "SELECT * FROM five_hour_block_openings WHERE id = ?",
        (int(seed_rowid),),
    ).fetchone()
    if seed is None:
        return
    assignments = ", ".join(f"{c} = ?" for c in _BLOCK_OPENING_START_COLUMNS)
    conn.execute(
        f"UPDATE five_hour_blocks SET {assignments} "
        " WHERE account_key = ? AND five_hour_window_key = ? "
        "   AND is_closed = 0 AND journal_id IS NULL",
        (*(seed[c] for c in _BLOCK_OPENING_START_COLUMNS),
         seed["account_key"], int(seed["five_hour_window_key"])),
    )
    _refresh_account_open_blocks(conn, seed["account_key"])


def _remove_opened_block(conn, seed_rowid) -> None:
    """The opening fact's coupled removal (#956 spec 4.6.3), BEFORE its row
    is deleted under a retained tombstone: a still-open, unclosed block of the
    window is deleted with its child rows, the window's five-hour milestones
    are set to the `block_id = 0` no-parent sentinel (transient: a plan that
    removes a block removes those milestones too, whose own tombstones follow
    in the same pass), and every other open block of the account is
    re-projected. A closed block is never touched."""
    seed = conn.execute(
        "SELECT account_key, five_hour_window_key "
        "  FROM five_hour_block_openings WHERE id = ?",
        (int(seed_rowid),),
    ).fetchone()
    if seed is None:
        return
    account_key, window_key = seed[0], int(seed[1])
    block = conn.execute(
        "SELECT id FROM five_hour_blocks "
        " WHERE account_key = ? AND five_hour_window_key = ? "
        "   AND is_closed = 0 AND journal_id IS NULL",
        (account_key, window_key),
    ).fetchone()
    if block is None:
        return
    for _payload_key, child_table in _BLOCK_CHILDREN:
        conn.execute(
            f"DELETE FROM {child_table} "
            " WHERE account_key = ? AND five_hour_window_key = ?",
            (account_key, window_key),
        )
    conn.execute("DELETE FROM five_hour_blocks WHERE id = ?", (int(block[0]),))
    conn.execute(
        "UPDATE five_hour_milestones SET block_id = 0 "
        " WHERE account_key = ? AND five_hour_window_key = ?",
        (account_key, window_key),
    )
    _refresh_account_open_blocks(conn, account_key)


def _apply_reset_with_suppression(conn, evt):
    """Fold a reset/credit evt (`week_reset`/`five_hour_credit`) that carries a
    `suppression` list (spec §5.3 event+effects, Design B). Insert the reset row
    (idempotent on natural key / journal_id via the generic column map — the
    `suppression`/`suppression_table` keys are effects, NOT columns, so they are
    stripped), THEN apply the destructive stale-replica DELETE by logical
    `journal_id` (idempotent — deleting an already-absent id is a clean no-op,
    mirroring `_apply_weekly_credit_effects`). The synthetic post-credit
    snapshots ride their own `snapshot_accept` evts; this vehicle only inserts
    the reset row and replays its suppression.

    #825/#832 spec 4.7 revision 6 (fix round K15): a `five_hour_credit`'s
    suppression retires FIVE-HOUR effects only, for every event however old,
    exactly as `detect_reset_and_credit`'s live cleanup does. A named row
    that carries accepted weekly evidence (``weekly_observation_held = 0``)
    is retired in place: its five-hour percent, reset and window key become
    NULL together, and its weekly value, boundary, capture and held
    provenance stay. A held row is deleted. The event's payload is unchanged
    (one `suppression` list, as the previous release writes and folds it),
    so a row the previous release's cleanup deleted comes back, retired, on
    the upgrade rebuild. Both statements are idempotent.

    Spec 4.7 revision 7 (fix round K16b): a `week_reset`'s suppression is the
    symmetric case. It retires WEEKLY effects only (`_retire_weekly_effects`):
    a named row carrying a five-hour reading is kept weekly-held, and only a
    row that keeps evidence on neither axis is deleted. In either order the
    two retirements leave exactly the still-valid axis, and both together
    delete the row."""
    payload = evt.get("payload") or {}
    spec = _EVT_SPECS.get(payload.get("kind"))
    if spec is None or spec.table is None:
        return None
    cols = {"journal_id": evt["id"]}
    for key, value in payload.items():
        if key in ("kind", "suppression", "suppression_table", "_pricing"):
            continue
        if key in spec.fk_refs:
            column, ref_table = spec.fk_refs[key]
            cols[column] = _resolve_fold_ref(conn, evt, column, ref_table, value)
        else:
            cols[key] = value
    _insert_or_ignore(conn, spec.table, cols)
    supp_table = payload.get("suppression_table", "weekly_usage_snapshots")
    five_hour = (payload.get("kind") == "five_hour_credit"
                 and supp_table == "weekly_usage_snapshots")
    for logical_id in (payload.get("suppression") or []):
        if five_hour:
            conn.execute(
                "UPDATE weekly_usage_snapshots SET five_hour_percent = NULL, "
                "five_hour_resets_at = NULL, five_hour_window_key = NULL "
                "WHERE journal_id = ? AND weekly_observation_held = 0",
                (logical_id,))
            conn.execute(
                "DELETE FROM weekly_usage_snapshots "
                "WHERE journal_id = ? AND weekly_observation_held = 1",
                (logical_id,))
            continue
        if supp_table == "weekly_usage_snapshots":
            _retire_weekly_effects(conn, logical_id)
            continue
        conn.execute(f"DELETE FROM {supp_table} WHERE journal_id = ?", (logical_id,))
    return None


def _retire_weekly_effects(conn, logical_id) -> None:
    """Replay one weekly stale-replica suppression by logical id (#825/#832
    spec 4.7 revision 7, *Weekly suppression and five-hour evidence*; fix
    round K16b), exactly as `_cctally_record._delete_doomed_snapshot_rows`
    does live.

    The suppression retires WEEKLY effects only. A named unheld row that
    carries a five-hour reading of its own (a percent and reset pair, and not
    a `record-credit` synthetic, whose five-hour columns are a copy) is kept
    and becomes weekly-held, with its identity, capture, boundaries and
    five-hour columns intact. A row that keeps evidence on neither axis is
    deleted: an unheld one left without a five-hour reading (also one a
    five-hour credit already retired in place, so the two retirements
    commute and retiring both deletes the row), a synthetic, and a held row
    without a five-hour reading. A row that is already weekly-held and
    carries a five-hour reading keeps it: a weekly suppression never retires
    five-hour evidence. Both statements are idempotent; the event payload
    (one `suppression` list) is unchanged, so the previous release still
    folds it (it deletes every named row, residual 12)."""
    conn.execute(
        "UPDATE weekly_usage_snapshots SET weekly_observation_held = 1 "
        "WHERE journal_id = ? AND weekly_observation_held = 0 "
        "  AND five_hour_percent IS NOT NULL "
        "  AND five_hour_resets_at IS NOT NULL "
        "  AND source <> 'record-credit'",
        (logical_id,))
    conn.execute(
        "DELETE FROM weekly_usage_snapshots "
        "WHERE journal_id = ? AND (weekly_observation_held = 0 "
        "  OR five_hour_percent IS NULL OR five_hour_resets_at IS NULL "
        "  OR source = 'record-credit')",
        (logical_id,))


def _apply_evt(conn, evt, *, projection_writes=True):
    """Dispatch one evt line to its fold applier by `payload.kind` (step 4a
    replay + the emit_model_a apply path). A kind with a bespoke `applier`
    (weekly_credit_effects, five_hour_block_close) uses it; everything else
    goes through the generic column-map fold. Apply-only: NO alert dispatch,
    NO ctx — replay is structurally unable to fire alerts (spec §5.2 step 4a)."""
    spec = _EVT_SPECS.get((evt.get("payload") or {}).get("kind"))
    if spec is not None and spec.applier is _apply_weekly_credit_effects:
        return spec.applier(
            conn, evt, projection_writes=projection_writes)
    if spec is not None and spec.applier is not None:
        return spec.applier(conn, evt)
    return _apply_generic_evt(conn, evt)


# --------------------------------------------------------------------------
# harvest registry (natural-keyed families, spec §5.3)
# --------------------------------------------------------------------------

#: #750 S3 §1.1. Re-exported here so `_cctally_journal` callers and the tests
#: reach the ONE producer of `week_reset_events` id parts; the function itself
#: is a pure kernel in `_lib_journal`.
week_reset_identity_parts = _lib_journal.week_reset_identity_parts


def _week_reset_row_identity_parts(row):
    """`week_reset_identity_parts` over a `week_reset_events` row.

    Reads `origin_observation_id` defensively: a scratch projection built by an
    older shape can lack the column, and a harvest that raised there would
    abort the whole ingest cycle rather than fall back to the legacy spelling
    the row actually has.
    """
    try:
        origin = row["origin_observation_id"]
    except (IndexError, KeyError):
        origin = None
    return week_reset_identity_parts(
        row["account_key"], row["old_week_end_at"], row["new_week_end_at"],
        origin,
    )


# Every harvest family's natural key now leads with `account_key` (#341): the
# account is part of each table's extended UNIQUE, so the opaque evt id must
# include it to stay a bijection with the row (two accounts sharing a physical
# window / week / threshold produce DISTINCT evt ids). account_key is also a
# plain payload column, so the generic fold round-trips it back onto the row.
_HARVEST_SPECS = [
    _HarvestSpec(
        # #750 S3 §1.1: dual-shaped identity, so the parts come from the shared
        # helper rather than from a fixed column list. `id_parts` stays empty.
        "week_reset_events", "week_reset", "wr",
        id_parts=(),
        id_parts_fn=_week_reset_row_identity_parts,
        at_column="detected_at_utc", order=30, suppression=True,
    ),
    # #943 spec 4.2.2: a five-hour credit's exact boundary, harvested and
    # folded BEFORE its credit (order 29 < 30), so a crash between the two
    # appends leaves an inert companion, never a credit without one. The
    # natural key is the credit's; no FK ref (the resolver joins by key and
    # `credit_revision`).
    _HarvestSpec(
        "five_hour_credit_boundaries", "five_hour_credit_boundary", "fhcb",
        id_parts=("account_key", "five_hour_window_key", "effective_reset_at_utc"),
        at_column="detected_at_utc", order=29,
    ),
    _HarvestSpec(
        "five_hour_reset_events", "five_hour_credit", "fhc",
        id_parts=("account_key", "five_hour_window_key", "effective_reset_at_utc"),
        at_column="detected_at_utc", order=30, suppression=True,
    ),
    # #956 spec 4.6.1: every five-hour block creation's opening fact,
    # harvested and folded after the credits (29, 30) and BEFORE the block's
    # close (40) and the milestones (60). Its fold materializes the open block,
    # so the milestones' derived `block_id` resolves on every apply-only path;
    # a later close takes the row over. No FK ref: the fact never points at a
    # snapshot of another window.
    _HarvestSpec(
        "five_hour_block_openings", "five_hour_block_open", "fhbo",
        id_parts=("account_key", "five_hour_window_key"),
        at_column="first_observed_at_utc", order=35,
    ),
    _HarvestSpec(
        "five_hour_blocks", "five_hour_block_close", "fhbc",
        id_parts=("account_key", "five_hour_window_key"),
        at_column="last_updated_at_utc", order=40, closed_only=True,
        children=_BLOCK_CHILDREN,
    ),
    _HarvestSpec(
        "percent_milestones", "percent_milestone", "pm",
        id_parts=("account_key", "week_start_date", "reset_event_id",
                  "percent_threshold"),
        fk_refs={
            "usage_snapshot_id": ("weekly_usage_snapshots", "usage_snapshot_ref"),
            "cost_snapshot_id": ("weekly_cost_snapshots", "cost_snapshot_ref"),
            "reset_event_id": ("week_reset_events", "reset_event_ref"),
        },
        at_column="captured_at_utc", order=60,
    ),
    _HarvestSpec(
        "five_hour_milestones", "five_hour_milestone", "fhm",
        id_parts=("account_key", "five_hour_window_key", "reset_event_id",
                  "percent_threshold"),
        fk_refs={
            "usage_snapshot_id": ("weekly_usage_snapshots", "usage_snapshot_ref"),
            "reset_event_id": ("five_hour_reset_events", "reset_event_ref"),
        },
        # block_id points at the OPEN five_hour_blocks row (a projection with no
        # journal_id) — re-derive it at fold from the journaled (account_key,
        # window key) composite (#341) instead of a broken logical FK.
        derived_fk={"block_id": ("five_hour_blocks", "five_hour_window_key")},
        at_column="captured_at_utc", order=60,
    ),
    _HarvestSpec(
        "budget_milestones", "budget", "bm",
        id_parts=("account_key", "vendor", "period_start_at", "period",
                  "threshold"),
        at_column="crossed_at_utc", order=60,
    ),
    _HarvestSpec(
        "projected_milestones", "projected", "pjm",
        id_parts=("account_key", "week_start_at", "period", "metric",
                  "threshold"),
        at_column="crossed_at_utc", order=60,
    ),
    _HarvestSpec(
        "project_budget_milestones", "project_budget", "pbm",
        id_parts=("account_key", "week_start_at", "project_key", "threshold"),
        at_column="crossed_at_utc", order=60,
    ),
]


# Evt fold specs, keyed by `payload.kind`. The Model-A families are declared
# here (snapshot_accept + weekly_cost_snapshot are generic column-map folds;
# weekly_credit_effects is effects-only). The natural-keyed harvest families
# contribute the INVERSE of their `fk_refs` so one registry drives both harvest
# (rowid -> logical) and fold (logical -> rowid) without drift. `order` is the
# FK-dependency fold order (referenced families before referencing ones).
_EVT_SPECS = {
    "snapshot_accept": _EvtSpec("weekly_usage_snapshots", order=10),
    "weekly_cost_snapshot": _EvtSpec("weekly_cost_snapshots", order=20),
    "weekly_credit_effects": _EvtSpec(
        None, order=50, applier=_apply_weekly_credit_effects),
    # Quota-alert arming state (Task 7 Item 5): an independent stats.db table
    # with no FK into the journal-covered families and its own natural-key
    # upsert applier. order is arbitrary among evts (no cross-family FK).
    "quota_alert_arming": _EvtSpec(
        None, order=45, applier=_apply_quota_alert_arming),
    # Terminal quota alert evidence (#416 spec §7.2). Order 44 — BEFORE
    # `quota_alert_arming` (45) and before the quota projection
    # re-materialization, so the journaled terminal fact is already in place
    # when the rebuild's re-derivation runs. Both directions are safe anyway:
    # this applier converges by natural-key upsert and the re-derivation's own
    # insert is `INSERT OR IGNORE`, so neither can clobber the other's row.
    "quota_threshold_event": _EvtSpec(
        None, order=44, applier=_apply_quota_threshold_event),
    # #661 S2 §6.4. An independent stats.db table with no FK into the
    # journal-covered families and its own natural-key insert applier, so the
    # order is arbitrary among evts. 43 keeps it beside the other two quota
    # state families rather than implying a dependency it does not have.
    "meter_rate_change": _EvtSpec(
        None, order=43, applier=_apply_meter_rate_change),
    # #1015 spec 5.7. The terminal supersession of one transition identity:
    # an independent table keyed by that identity with a natural-key
    # `INSERT OR IGNORE`, so its order relative to the latch is free; 46
    # sits beside it without implying a dependency.
    "meter_rate_change_supersession": _EvtSpec(
        None, order=46, applier=_apply_meter_rate_change_supersession),
}
for _hs in _HARVEST_SPECS:
    if _hs.children:
        _applier = _apply_block_close
    elif _hs.suppression:
        _applier = _apply_reset_with_suppression
    else:
        _applier = None
    _EVT_SPECS[_hs.kind] = _EvtSpec(
        _hs.table,
        fk_refs={ref_key: (col, ref_table)
                 for col, (ref_table, ref_key) in _hs.fk_refs.items()},
        order=_hs.order,
        applier=_applier,
        derived_fk=dict(_hs.derived_fk),
    )
# #956 spec 4.6.3: the opening fact's fold owns a second table (the open
# block it materializes), so it has a bespoke applier.
_EVT_SPECS["five_hour_block_open"] = _dc_replace(
    _EVT_SPECS["five_hour_block_open"], applier=_apply_five_hour_block_open)


# --------------------------------------------------------------------------
# Model-A emission + harvest (spec §5.3, step 4c)
# --------------------------------------------------------------------------

#: `ScratchRetention.applied` value for an id the predecessor index already
#: materialized (as of the rebuild that produced it, not necessarily its
#: final effective revision).
_PREDECESSOR_HELD = object()


class ScratchRetention:
    """What a derivation-completion scratch replay materializes for each event
    id (#825/#832 fix round E; spec 4.7 "Derivation completion (revision 1)",
    Codex fix-round-2 Q1).

    The replay re-derives admitted inputs in original order to find the
    decisions a gap owes, but every input must be derived against the state
    uninterrupted ingest had: the retained effective decisions, never fresh
    candidates in their place. ``effective`` maps every admitted, selected
    event id to its effective record (None for a tombstone). An id is
    materialized ONCE, at the first of:

    * an input deriving it (`decide`, from `emit_model_a` and harvest): the
      projection holds the retained record — or nothing, for a tombstone —
      and the fresh candidate only for a new identity, or, with a
      ``reference``, for an id whose candidate differs from the reference
      replay's (the gap affects it, so its descendants must see the effect);
    * its physical journal position (`on_journaled`): a retained fact no
      replayed input re-derives (bootstrap facts, other families, a decision
      the current pipeline spells differently).

    A retained decision is therefore in place as soon as the input it answers
    is replayed, even when a concurrent append put a later input physically
    before it (raw 70, raw 60, admitted 70). ``applied`` holds what each id
    materialized; ``seed`` marks ids the predecessor index already holds.

    ``retained_only`` names the inputs (by window index; the replay sets
    ``current_input``) a previous release decided: their history is exactly
    the decisions that release journaled, so a fresh candidate the current
    pipeline derives for them beyond those is never materialized."""

    def __init__(self, effective, *, reference=None,
                 retained_only=frozenset()):
        self.effective = effective
        self.reference = reference
        self.retained_only = retained_only
        self.current_input = None
        self.applied: dict = {}

    def seed(self, event_ids) -> None:
        for event_id in event_ids:
            self.applied.setdefault(event_id, _PREDECESSOR_HELD)

    def applied_records(self):
        """The decisions the projection holds at the current replay point, as
        records (#840): what each id materialized, or for an id the
        predecessor index holds its effective record; a tombstone is none."""
        for event_id, held in list(self.applied.items()):
            record = (self.effective.get(event_id)
                      if held is _PREDECESSOR_HELD else held)
            if record is not None:
                yield record

    def withholds(self, event_id) -> bool:
        """Whether a fresh candidate of ``event_id`` derived at the current
        replay point would materialize nothing, decided exactly as `decide`
        would but without recording a decision (#943 spec 4.2.2).

        The five-hour credit's confirm leg asks it for the credit's boundary
        companion: an input a previous release decided carries no companion
        among its retained decisions, so its credit stays a floored-slot
        credit, and the scratch's own stale-replica cleanup has to band from
        the slot as that credit is read. Banding from the exact boundary there
        kept a genuine-looking pre-boundary row inside the floored range, and
        every later reading of the window was clamped up to it.

        Only the id is known here: the candidate's content depends on the
        cleanup this answer selects. Under a ``reference`` (a completion's
        with-gap replay) a TOMBSTONED id is therefore decided by membership:
        an id the reference lacks is affected, so `decide` takes the fresh
        candidate, and an id it holds is taken as unaffected, so the tombstone
        stands. Every other case is exactly `decide`'s."""
        if event_id in self.applied:
            held = self.applied[event_id]
            if held is _PREDECESSOR_HELD:
                return self.effective.get(event_id, True) is None
            return held is None
        if event_id not in self.effective:
            return self.current_input in self.retained_only
        if self.effective[event_id] is not None:
            return False
        return self.reference is None or event_id in self.reference

    def _affected(self, evt) -> bool:
        if self.reference is None:
            return False
        expected = self.reference.get(evt["id"])
        return (expected is None
                or expected != _lib_journal.event_content_hash(evt))

    def decide(self, evt):
        """``(chosen, fresh)``: the record the projection holds for the id of
        the freshly derived ``evt`` (None: nothing), and whether this call
        decided it (the caller applies only a fresh decision)."""
        event_id = evt["id"]
        if event_id in self.applied:
            held = self.applied[event_id]
            if held is _PREDECESSOR_HELD:
                held = self.effective.get(event_id, evt)
            return held, False
        if (self.current_input in self.retained_only
                and event_id not in self.effective):
            return None, False
        if event_id in self.effective and not self._affected(evt):
            chosen = self.effective[event_id]
        else:
            chosen = evt
        self.applied[event_id] = chosen
        return chosen, True

    def on_journaled(self, conn, record) -> None:
        """At an admitted ``evt``/``correction`` line's physical position.

        #956 class 1: the windows the retained decision can move are read
        before it applies, and their open blocks are re-projected right after
        (this replay step runs outside any hook, with no ingest context)."""
        event_id = record.get("id")
        if not isinstance(event_id, str) or event_id not in self.effective:
            return
        target = self.effective[event_id]
        candidates = [c for c in (record, target) if isinstance(c, dict)]
        touched = set()
        for candidate in candidates:
            touched |= five_hour_windows_touched_by_evt(conn, candidate)
        self._on_journaled(conn, record, event_id, target)
        if touched:
            import types
            import _cctally_record
            for candidate in candidates:
                touched |= five_hour_windows_touched_by_evt(conn, candidate)
            _cctally_record.flush_five_hour_dirty_windows(
                conn, types.SimpleNamespace(five_hour_dirty_windows=touched),
                as_of=str(record.get("at") or _now_iso()))

    def _on_journaled(self, conn, record, event_id, target) -> None:
        if event_id in self.applied:
            if (record.get("t") == "correction"
                    and self.applied[event_id] is _PREDECESSOR_HELD):
                # The predecessor index holds this id as of an earlier
                # revision; the retained decision is its effective one.
                self.applied[event_id] = target
                _rematerialize_scratch_row(
                    conn, event_id, target, suppressors=self.applied_records())
            return
        self.applied[event_id] = target
        if target is not None and (
                (target.get("payload") or {}).get("kind") in _EVT_SPECS):
            _apply_evt(conn, target)


def _rematerialize_scratch_row(conn, event_id, target, *,
                               suppressors=None) -> None:
    """Bring a scratch projection row to ``target`` (None: remove it). An
    effects-only family has no row to bring, and its effects already ran.
    ``suppressors`` are the decisions the replay has applied so far (#840)."""
    kind = None if target is None else (target.get("payload") or {}).get("kind")
    tables = ({_EVT_SPECS[kind].table} if kind in _EVT_SPECS
              else {spec.table for spec in _EVT_SPECS.values()})
    for table in sorted(t for t in tables if t):
        row = conn.execute(
            f"SELECT id FROM {table} WHERE journal_id = ?", (event_id,)
        ).fetchone()
        if row is None:
            continue
        if target is None:
            _delete_scratch_row(conn, table, row[0])
        else:
            _converge_row_from_effective(
                conn, event_id, table=table, rowid=row[0], record=target,
                suppressors=suppressors)
        return


def _delete_scratch_row(conn, table, rowid) -> None:
    """Remove one row of a derivation-completion SCRATCH projection that a
    retained tombstone says does not exist (fix round E). ``table`` is a
    journal family's own table (`_EVT_SPECS`/`_HARVEST_SPECS`); only a
    scratch replay's private connection ever reaches this.

    #956 spec 4.6.3: an opening fact also owns the open block it
    materialized, which goes with it (`_remove_opened_block`)."""
    if table == "five_hour_block_openings":
        _remove_opened_block(conn, rowid)
    conn.execute(f"DELETE FROM {table} WHERE id = ?", (int(rowid),))


# The evt families whose application can move an open five-hour block's end
# reading (#956 class 1, spec 4.5.2): a snapshot decision itself, and every
# family whose `suppression` list retires or deletes snapshot rows.
_FIVE_HOUR_DIRTYING_KINDS = frozenset({
    "snapshot_accept", "five_hour_credit", "five_hour_credit_boundary",
    "weekly_credit_effects", "week_reset", "five_hour_block_open",
})


def five_hour_windows_touched_by_evt(conn, evt) -> set:
    """The `(account_key, five_hour_window_key)` windows applying ``evt`` can
    move (#956 class 1). Read BEFORE the evt applies: a key read after a
    retirement or a DELETE finds nothing. They are the evt's own window (its
    payload's account and window), the window of the row it names by
    logical id (a correction can move a snapshot to another window), and the
    windows of every snapshot its `suppression` list names. Only the five-hour
    dirtying families contribute; read only."""
    payload = evt.get("payload") or {}
    if payload.get("kind") not in _FIVE_HOUR_DIRTYING_KINDS:
        return set()
    keys = set()
    account = payload.get("account_key")
    window = payload.get("five_hour_window_key")
    if isinstance(account, str) and window is not None:
        keys.add((account, int(window)))
    if payload.get("kind") == "five_hour_block_open" and isinstance(
            account, str):
        # #956 spec 4.5.2: an opening materializes a block, which changes
        # the window set ownership is resolved over, so every open block of
        # the account is touched, not only its own.
        keys.update(
            (account, int(row[0])) for row in conn.execute(
                "SELECT five_hour_window_key FROM five_hour_blocks "
                " WHERE account_key = ? AND is_closed = 0",
                (account,),
            ).fetchall())
        return keys
    named = [evt.get("id")]
    if payload.get("suppression_table",
                   "weekly_usage_snapshots") == "weekly_usage_snapshots":
        named.extend(payload.get("suppression") or [])
    for logical_id in named:
        if not isinstance(logical_id, str):
            continue
        row = conn.execute(
            "SELECT account_key, five_hour_window_key "
            "  FROM weekly_usage_snapshots WHERE journal_id = ?",
            (logical_id,),
        ).fetchone()
        if row is not None and row[0] is not None and row[1] is not None:
            keys.add((row[0], int(row[1])))
    return keys


def emit_model_a(ctx, *, kind, evt_id, table, columns, refs=None, at=None):
    """Emit one Model-A evt (spec §5.3): append the evt line FIRST (leaf lock,
    inside the txn — legal per the lock-order law; fsync'd before the commit
    that indexes it), then apply it through the SAME fold applier replay uses,
    so live emission and crash-replay converge by construction. Used by 6b's
    obs-derivation hooks for the no-natural-key families — `snapshot_accept`
    (the ONLY writer of weekly_usage_snapshots now), `weekly_cost_snapshot`,
    and `weekly_credit_effects` (effects-only, `table=None`).

    `columns` are the target row's canonical column values; `refs` (optional)
    are logical-FK ref payload keys the fold resolves to rowids. `at` should be
    the triggering record's capture time (`ctx.as_of_for(record)`) for replay
    determinism. Returns the target row's rowid (freshly inserted OR a converged
    crash-replay — 6b callers need it for FK linkage regardless of which cycle
    inserted it), or None for an effects-only family (`table=None`).
    """
    payload = dict(columns)
    if refs:
        payload.update(refs)
    evt = _lib_journal.make_evt(kind=kind, id=evt_id, at=(at or _now_iso()),
                                payload=payload)
    # #956 class 1: the windows this emission can move, read before it applies
    # (a snapshot insert, its convergence or retained replacement, and every
    # suppression a credit or reset effect carries) and re-read after it, so
    # the window the row converged to is marked as well.
    touched = five_hour_windows_touched_by_evt(ctx.conn, evt)
    if ctx.event_sink is not None:
        # SCRATCH planning (`db rederive`, spec §6): capture EVERY derived
        # candidate — never classify, never drop, or the very divergence the
        # planner exists to correct would be filtered out of `desired_events`
        # and the diff would report a false no-op. Model-A events are still
        # APPLIED to the private scratch projection because callers consume the
        # returned rowid immediately (`snapshot_accept` stores it before
        # milestone/block derivation). Live effective metadata is never read or
        # written. Discriminated on `is not None` — the sink is `list | None`
        # and an EMPTY sink list is falsy.
        ctx.event_sink.append(evt)
        ctx.events_emitted += 1
        retention = ctx.scratch_retention
        if retention is None:
            _apply_evt(ctx.conn, evt, projection_writes=ctx.projection_writes)
        else:
            # Derivation completion: the projection holds the retained
            # effective decision for an already-decided id (nothing for a
            # tombstone), exactly once, and the fresh candidate only for a
            # new identity or one the gap affects.
            chosen, fresh = retention.decide(evt)
            if fresh and chosen is not None:
                _apply_evt(ctx.conn, chosen,
                           projection_writes=ctx.projection_writes)
    else:
        decision = _classify_live_effective_event(ctx.conn, evt)
        if decision == CLASSIFY_CONFLICT:
            # No append, no metadata mutation — converge the row instead.
            selected = _record_dropped_conflict(ctx, evt)
            _converge_and_report(
                selected,
                lambda: _converge_row_from_effective(
                    ctx.conn, evt_id, table=table))
        elif (decision == CLASSIFY_DUPLICATE
              and _is_metadata_only_duplicate(ctx.conn, evt)):
            # #825/#832: a metadata-only duplicate of a retained event is
            # never appended; the retained row already stands.
            pass
        elif (decision == CLASSIFY_NEW
              and (excluded_rev := physical_excluded_revision(
                  ctx, evt_id)) is not None):
            # #825/#832 (Codex Q2): admission hides an excluded legacy twin.
            effective = _emit_over_excluded_twin(ctx, evt, excluded_rev)
            _apply_evt(
                ctx.conn, effective, projection_writes=ctx.projection_writes)
        else:
            # `new` AND an exact `duplicate` both still append: crash-replay
            # convergence and two-bootstrap idempotency are built on that.
            append_record(evt)
            ctx.events_emitted += 1
            if decision == CLASSIFY_NEW:
                _record_new_effective_event(ctx.conn, evt)
                _apply_evt(
                    ctx.conn, evt, projection_writes=ctx.projection_writes)
    if kind in _FIVE_HOUR_DIRTYING_KINDS:
        ctx.five_hour_dirty_windows.update(
            touched | five_hour_windows_touched_by_evt(ctx.conn, evt))
    if table is None:
        return None
    row = ctx.conn.execute(
        f"SELECT id FROM {table} WHERE journal_id = ?", (evt_id,)
    ).fetchone()
    return int(row[0]) if row is not None else None


def _build_harvest_evt(ctx, spec, row):
    """Build the evt for one harvested natural-keyed row (spec §5.3): map the
    plain columns, replace FK rowids with their referenced row's logical id
    (reverse lookup), embed rollup children, and assemble the opaque natural-key
    id from `spec.id_prefix` + the family's id parts (FK parts contribute
    their logical id; a family carrying `spec.id_parts_fn` — today only
    `week_reset_events`, whose identity is dual-shaped — gets its parts from
    that callable instead of from a fixed column list).

    For a suppression family (`week_reset`/`five_hour_credit`, Design B) the
    reset's destructive effects also ride the evt: the list of logical
    `journal_id`s the live pipeline hook captured (in `ctx.suppression_map`,
    keyed on this row's id parts) is attached as `payload["suppression"]`
    so the effects replay deterministically. The id stays the pure natural key —
    `suppression` is an effect, never an id component."""
    conn = ctx.conn
    fk_cols = set(spec.fk_refs.keys())
    # derived-FK columns (e.g. block_id) are NOT journaled — the raw rowid is
    # not stable and the fold re-derives them from a journaled natural key.
    skip_cols = fk_cols | set(spec.derived_fk.keys())
    payload = {}
    for key in row.keys():
        if key in ("id", "journal_id") or key in skip_cols:
            continue
        payload[key] = row[key]
    refs = {}
    for col, (ref_table, ref_key) in spec.fk_refs.items():
        logical = _reverse_ref(conn, ref_table, row[col])
        if logical is None:
            raise JournalError(
                f"harvest {spec.kind}: unresolved FK {col} -> {ref_table} "
                "(referenced row has no journal_id — harvest-order violation)")
        payload[ref_key] = logical
        refs[col] = logical
    for payload_key, child_table in spec.children:
        child_rows = conn.execute(
            f"SELECT * FROM {child_table} WHERE block_id = ? ORDER BY id",
            (row["id"],),
        ).fetchall()
        payload[payload_key] = [
            {k: cr[k] for k in cr.keys() if k not in ("id", "block_id")}
            for cr in child_rows
        ]
    if spec.kind == "five_hour_block_close":
        raw_pricing = row["pricing_provenance_json"]
        if raw_pricing is not None:
            try:
                pricing = json.loads(raw_pricing)
            except (TypeError, ValueError) as exc:
                raise JournalError(
                    "five_hour_block_close has malformed computation-time "
                    "pricing provenance"
                ) from exc
            if (
                not isinstance(pricing, dict)
                or pricing.get("version") != 1
                or not isinstance(pricing.get("pricingDate"), str)
                or not pricing["pricingDate"]
                or not isinstance(pricing.get("unpricedModels"), list)
                or any(not isinstance(model, str) or not model
                       for model in pricing["unpricedModels"])
                or pricing["unpricedModels"] != sorted(set(
                    pricing["unpricedModels"]
                ))
                or (
                    "uncertainModels" in pricing
                    and (
                        not isinstance(pricing["uncertainModels"], list)
                        or any(not isinstance(model, str) or not model
                               for model in pricing["uncertainModels"])
                        or pricing["uncertainModels"] != sorted(set(
                            pricing["uncertainModels"]
                        ))
                    )
                )
            ):
                raise JournalError(
                    "five_hour_block_close has incomplete computation-time "
                    "pricing provenance"
                )
            positive_models = {
                child["model"] for child in payload.get("_models", [])
                if sum(int(child.get(key) or 0) for key in (
                    "input_tokens", "output_tokens", "cache_create_tokens",
                    "cache_read_tokens",
                )) > 0
            }
            if not (
                set(pricing["unpricedModels"])
                | set(pricing.get("uncertainModels") or [])
            ) <= positive_models:
                raise JournalError(
                    "five_hour_block_close pricing provenance does not match "
                    "its computed model population"
                )
            payload["_pricing"] = pricing
    # #750 S3 §1.1: ONE producer for the id parts and for the suppression-map
    # key. A family with an `id_parts_fn` (today only `week_reset_events`,
    # whose identity is dual-shaped) supplies both from that callable; every
    # other family keeps the fixed column list, with an FK part contributing
    # its logical id. Deriving the two separately is how a destructive effect
    # stops riding its own event.
    if spec.id_parts_fn is not None:
        parts = tuple(spec.id_parts_fn(row))
        supp_key = parts
    else:
        parts = tuple(refs[name] if name in fk_cols else row[name]
                      for name in spec.id_parts)
        supp_key = tuple(row[name] for name in spec.id_parts)
    if spec.suppression:
        supp = ctx.suppression_map.get(supp_key)
        if supp:
            payload["suppression"] = list(supp)
    provenance = ctx.pricing_provenance.get((spec.kind, int(row["id"])))
    if provenance is not None:
        payload["_pricing"] = provenance
    eid = _lib_journal.evt_id(spec.id_prefix, *parts)
    refire_prefix = _LATCH_REFIRE_ID_PREFIXES.get(spec.kind)
    if (
        refire_prefix is not None
        and ctx.event_sink is None
        and _latch_event_was_retired(conn, eid)
    ):
        # #869 F6/V1: a correction retired this natural key's earlier crossing
        # with a higher-revision tombstone, so a revision-0 event under the
        # same id can never become effective. A later crossing is a new
        # incarnation: its id adds the crossing instant, while the table's
        # natural key still deduplicates it. Every other crossing, and every
        # already-journaled id, keeps the legacy spelling.
        eid = _lib_journal.evt_id(
            refire_prefix, *parts, row["crossed_at_utc"])
        payload["journal_identity_version"] = 2
    at = row[spec.at_column] if spec.at_column else _now_iso()
    return _lib_journal.make_evt(kind=spec.kind, id=eid, at=at, payload=payload)


#: #869 F6/V1. The id prefix, per alert-latch kind, of a crossing that re-fires
#: after a correction tombstoned the natural key's earlier crossing (the legacy
#: prefix + identity version 2). `db rederive` retires these latches, so each
#: one needs a spelling a later live crossing can journal under.
#:
#: Coupling: the live writers (`_claude_latch_recreates_retired_crossing` in
#: `_cctally_record`) stamp a recreated CLAUDE latch without notifying, on the
#: premise that every Claude-latch tombstone is the claude-usage family's
#: stale-config retirement, never a verdict that the crossing was false. A
#: future rule that retires a Claude latch as a false crossing must record
#: that distinction durably, or the genuine later crossing is silently
#: suppressed.
_LATCH_REFIRE_ID_PREFIXES = {
    "budget": "bm2",
    "projected": "pjm2",
    "project_budget": "pbm2",
}


def _latch_event_was_retired(conn, legacy_event_id) -> bool:
    """True iff the effective selection for this natural-key id is a tombstone.

    Read from the live effective metadata the rebuild published, never
    recomputed. A missing row or an active event keeps the legacy id.
    """
    prior = _metadata_row(conn, legacy_event_id)
    return prior is not None and str(prior[1]) == "tombstone"


def latch_crossing_was_retired(conn, kind, rowid) -> bool:
    """True iff alert-latch row ``rowid`` re-creates a retired crossing (#869).

    ``kind`` is a latch family with a re-fire incarnation (``budget``,
    ``projected``, ``project_budget``). The row's legacy natural-key event id
    is minted exactly as harvest mints it, and the answer is the live effective
    metadata's: a tombstone means a completed correction batch retired an
    earlier crossing of this natural key, so harvest will journal this row
    under the kind's version-2 prefix. A live writer calls this in the same
    transaction as its insert, before harvest runs, so both decisions read one
    durable fact.
    """
    if kind not in _LATCH_REFIRE_ID_PREFIXES:
        raise ValueError(f"{kind!r} has no re-fire incarnation")
    [spec] = [item for item in _HARVEST_SPECS if item.kind == kind]
    if spec.fk_refs or spec.id_parts_fn is not None:
        raise ValueError(f"{kind!r} ids are not plain natural-key columns")
    row = conn.execute(
        f"SELECT {', '.join(spec.id_parts)} FROM {spec.table} WHERE id = ?",
        (int(rowid),),
    ).fetchone()
    if row is None:
        return False
    return _latch_event_was_retired(
        conn, _lib_journal.evt_id(spec.id_prefix, *tuple(row)))


def _emit_harvest_row(ctx, spec, row):
    """Journal and stamp one already-selected natural-keyed row."""
    conn = ctx.conn
    evt = _build_harvest_evt(ctx, spec, row)
    if ctx.event_sink is not None:
        # Scratch planning: capture + stamp the PRIVATE projection so a later
        # raw record does not re-harvest the same row and its downstream FKs
        # still resolve. Never classify, drop, or touch live metadata.
        ctx.event_sink.append(evt)
        ctx.events_emitted += 1
        retention = ctx.scratch_retention
        if retention is not None:
            # Derivation completion: the derived row is replaced by what the
            # retained decision says it is — removed under a tombstone,
            # converged to a retained record that differs from it.
            chosen, _fresh = retention.decide(evt)
            if chosen is None:
                _delete_scratch_row(conn, spec.table, row["id"])
                return evt
            if (chosen is not evt
                    and _lib_journal.event_content_hash(chosen)
                    != _lib_journal.event_content_hash(evt)):
                _converge_row_from_effective(
                    conn, chosen["id"], table=spec.table, rowid=row["id"],
                    record=chosen, suppressors=retention.applied_records())
        conn.execute(
            f"UPDATE {spec.table} SET journal_id = ? WHERE id = ?",
            (evt["id"], row["id"]),
        )
        return evt

    decision = _classify_live_effective_event(conn, evt)
    if decision == CLASSIFY_CONFLICT:
        selected = _record_dropped_conflict(ctx, evt)
        _converge_and_report(
            selected,
            lambda: _converge_row_from_effective(
                conn, evt["id"], table=spec.table, rowid=row["id"]))
        return evt

    excluded_rev = (physical_excluded_revision(ctx, evt["id"])
                    if decision == CLASSIFY_NEW else None)
    if excluded_rev is not None:
        # #825/#832 (Codex Q2): admission hides an excluded legacy twin, so
        # the decision lands as a correction above it (metadata included).
        _emit_over_excluded_twin(ctx, evt, excluded_rev)
    elif decision == CLASSIFY_NEW:
        append_record(evt)
        ctx.events_emitted += 1
        _record_new_effective_event(conn, evt)
    else:
        if not _is_metadata_only_duplicate(conn, evt):
            append_record(evt)
            ctx.events_emitted += 1
        # An exact crash-retry duplicate still validates excluded derived FKs
        # before it stamps the physical row.
        _validate_excluded_derived_fks(conn, spec, row)
    conn.execute(
        f"UPDATE {spec.table} SET journal_id = ? WHERE id = ?",
        (evt["id"], row["id"]),
    )
    return evt


def freeze_five_hour_block_close(ctx, block_id: int):
    """Freeze one closed block immediately as a complete replayable fact.

    Unlike the end-of-cycle table scan, this surface also accepts an already
    stamped row so a lost-commit retry can re-emit the exact duplicate selected
    by its retained closure trigger. It never derives from cache state itself;
    the parent and both child sets present at this call are the durable boundary.
    """
    spec = next(
        item for item in _HARVEST_SPECS
        if item.kind == "five_hour_block_close"
    )
    row = ctx.conn.execute(
        "SELECT * FROM five_hour_blocks WHERE id = ?", (int(block_id),)
    ).fetchone()
    if row is None:
        raise JournalError(
            f"cannot freeze five_hour_block_close: missing block {block_id}"
        )
    if int(row["is_closed"]) != 1:
        raise JournalError(
            f"cannot freeze five_hour_block_close: block {block_id} is open"
        )
    return _emit_harvest_row(ctx, spec, row)


def _harvest(ctx) -> None:
    """Step 4c: journal + stamp every natural-keyed row inserted this cycle
    (`journal_id IS NULL`). Families harvest in dependency order so a referenced
    family (resets, blocks) stamps its journal_id before a referencing family
    (milestones) reverse-looks-it-up (spec §5.3 / Appendix B I4 P2-8). Each evt
    is appended+fsync'd before its row is stamped, inside the cycle's txn."""
    conn = ctx.conn
    for spec in sorted(_HARVEST_SPECS, key=lambda s: s.order):
        where = "journal_id IS NULL"
        if spec.closed_only:
            where += " AND is_closed = 1"
        rows = conn.execute(
            f"SELECT * FROM {spec.table} WHERE {where} ORDER BY id"
        ).fetchall()
        for row in rows:
            _emit_harvest_row(ctx, spec, row)


# --------------------------------------------------------------------------
# pipeline (step 4b) + post-commit alert dispatch (step 6)
# --------------------------------------------------------------------------

def _pipeline_op_fold(ctx, record) -> None:
    """Built-in pipeline hook: fold an obs/op record whose `payload.kind` has a
    registered `FOLD_APPLIERS` entry (spec §5.3 "fold op" — the
    weekly_credit_floor op ships here). No-op for every other record."""
    applier = FOLD_APPLIERS.get((record.get("payload") or {}).get("kind"))
    if applier is not None:
        applier(ctx.conn, record)
        if ctx.event_sink is None and ctx.record_coordinate is not None:
            # #1015: only a published path records where the op sits.
            import _cctally_oauth_samples
            _cctally_oauth_samples.record_correction_op(
                ctx.conn, record, ctx.record_coordinate)


PIPELINE.append(_pipeline_op_fold)


def record_meter_rate_change(ctx, transition, *, notify: bool,
                             created_at: str,
                             notification_owed: bool = False):
    """Steps 4 and 5 of spec §6.5, run INSIDE the cycle transaction.

    Journal-first (invariant i): the evt line is appended and fsync'd through
    the leaf `journal.lock` before the transaction containing its row commits,
    exactly as `emit_model_a` does.

    TWO guards, and they catch inverse conditions (#689). The natural-key
    recheck catches a committed physical latch whose effective metadata is not
    yet populated. `_classify_live_effective_event` catches the inverse —
    prior metadata with the row absent — and additionally tells an exact
    duplicate apart from divergent same-revision content. Recovery re-offers
    persisted pairs under a later command clock, and the payload includes that
    clock, so without the classifier a retry would append a byte-different
    line under an id the journal already holds. This was the only emit path in
    this file that appended without classifying.

    NEITHER the duplicate nor the conflict branch may rely on replay to
    restore a missing row. `_preflight_live_events` omits a same-revision,
    same-hash event from `to_apply`, and step 4a applies only what
    `_record_live_effective_event` returns True for, which is NEW alone — so
    the cursor advances past a duplicate and the row would stay absent.
    `_converge_row_from_effective` cannot cover it either, because this
    family's `_EVT_SPECS` entry has `table=None` and it returns
    CONVERGE_DROPPED. So this function materializes its own row: from the
    identical event on a duplicate, and from the PRIOR journaled event on a
    conflict, never from the rejected candidate.

    Returns a `RateChangeRecordResult`, not a boolean (#695). Three outcomes
    have to be told apart: whether this call created the row, whether a
    payload is waiting, and whether this call OWNS the dispatch decision for
    this identity. `notification_decided` is the last of those, and the
    caller's delivery ledger keys on it.

    A notification is queued when this call created the row and `notify` is
    true — §6.2 splits recording from notifying, so the row exists from the
    first upgrade while the push follows the existing default-off toggle.

    #695 CORRECTS this docstring's former claim that "existing effective
    metadata proves this identity was journaled once and so already had its
    notification". It does not. Step-4a replay of an orphan line — appended by
    a cycle that then rolled back — creates the row with no `IngestContext`,
    so invariant (iv) makes that replay structurally unable to queue anything.
    The row exists and nobody was told. So an existing row now takes the owed
    branch when, and only when, `notification_owed` says the live command's
    delivery ledger holds no decision for this identity; the payload is then
    rebuilt from the DURABLE ROW, which is what was actually recorded. An
    ordinary duplicate and every conflict branch stay silent, because
    re-notifying without that explicit intent would refire history.

    The queue is `ctx.deferred_alerts`, which step 6 does NOT drain: this
    family's dispatch is returned to `cmd_quota`, which fires it only after
    winning the ledger's compare-and-set. Invariant (iv) is untouched — the
    payload still originates in the live sink, post-commit, and replay still
    has no ctx to add to either list.
    """
    mrc = _load_meter_rate_change()
    existing = ctx.conn.execute(
        "SELECT provider, account_key, effective_from,"
        " previous_units_per_point, new_units_per_point, severity,"
        " withholding_status, detector_input_causes,"
        " composition_provenance, baseline_withheld_days "
        "FROM meter_rate_change_events "
        "WHERE provider = ? AND account_key = ? AND effective_from = ? "
        "LIMIT 1", transition.identity()).fetchone()
    # #1015 spec 5.7: a superseded identity (an explicit supersession row, or
    # its frozen lineage tainted under the current correction facts) is never
    # emitted, on the fresh route or the recovery route. On the owed route
    # its existing row is SETTLED with no notification: the decision is made,
    # and nothing is queued.
    if _rate_change_superseded(ctx.conn, transition):
        return RateChangeRecordResult(
            notification_decided=bool(notification_owed
                                      and existing is not None))
    if existing is not None:
        # #695. A row can reach this table with NO notification: step-4a
        # replay of an orphan line creates it, and replay has no ctx to queue
        # anything. So an existing row no longer proves a notification
        # happened, and `notification_owed` is the live command's assertion
        # that its delivery ledger holds no decision for this identity.
        # Without that flag this stays silent, because an ordinary duplicate
        # must not re-fire.
        if not notification_owed:
            return RateChangeRecordResult()
        if not notify:
            return RateChangeRecordResult(notification_decided=True)
        # Rebuilt from the ROW rather than from the caller's descriptor: the
        # sweep knows only the identity, so its descriptor carries placeholder
        # rates and severity.
        #
        # #695 reasoned that `withholding_status` had to stay at its `None`
        # default here, because the disclosure describes the analysis that
        # originally admitted the transition and a later run's analysis is not
        # that one. That premise no longer holds. Since #690 the ROW carries
        # the original analysis's own stamp, so reading the four columns back
        # IS reading the original decision rather than substituting a later
        # run's — the objection was to re-deriving the disclosure, not to
        # retrieving it.
        #
        # Left defaulted, the retry would follow the
        # `withholding_status`-absent branch of `_alert_text_meter_rate_change`
        # and tell the reader to inspect a fitted budget the withheld
        # calibration may never have produced, on exactly the path this
        # disclosure exists to correct. A legacy v1 row carries four NULLs and
        # honestly reports no evidence.
        ctx.deferred_alerts.append(mrc.alert_payload(
            mrc.RateChangeTransition(
                provider=str(existing[0]),
                account_key=str(existing[1]),
                effective_from=str(existing[2]),
                previous_units_per_point=float(existing[3]),
                new_units_per_point=float(existing[4]),
                severity=str(existing[5]),
                detected_at=str(transition.detected_at),
                withholding_status=_text_or_none(existing[6]),
                detector_input_causes=_text_or_none(existing[7]),
                composition_provenance=_text_or_none(existing[8]),
                baseline_withheld_days=(
                    None if existing[9] is None else int(existing[9])))))
        return RateChangeRecordResult(notification_queued=True,
                                      notification_decided=True)
    if notification_owed:
        # #695. The owed sweep offers an IDENTITY whose durable row it read a
        # moment ago, so its descriptor carries placeholder zero rates and an
        # `info` severity that are never meant to be published. Reaching here
        # means the row is gone — there is nothing to re-notify, and the
        # placeholder must not be journaled as a real zero-rate change. This
        # is what ENFORCES the claim `_owed_rate_change_transitions` makes;
        # without it the prose asserts an invariant the code does not hold.
        return RateChangeRecordResult()
    # #690: new transitions are emitted under the VERSION-2 identity, whose
    # payload carries the disclosure evidence alongside the complete row. The
    # v1 payload and its `event_payload()` output stay byte-frozen.
    #
    # #750 S2: the prefix is chosen by whether this natural key ALREADY HAS a
    # v1 journal record, not by the binary's payload version. A payload
    # version applies to identities that have never been recorded; it must not
    # retire #689's duplicate-with-missing-row recovery for identities that
    # have. `unrecorded_rate_change_transitions` deliberately re-offers a v1
    # record that is active at revision 0 with a retained payload and no
    # physical row, precisely so this function can materialize that row from
    # the RETAINED event. Emitting v2 there makes two logical events out of
    # one natural key: the journal grows a line, two active revision-0 records
    # describe one row, `_converge_meter_rate_change_row` is never reached,
    # the `conflicts_dropped` diagnostic never prints, and — because the v2
    # insert reports `rowcount == 1` — the recovery re-fires a notification
    # for history.
    #
    # The test is EXISTENCE rather than liveness, because this function has a
    # second caller the presence check does not gate. The owed and unrecorded
    # sweeps ask about both prefixes and never re-offer a terminally latched
    # identity, but `cmd_quota` also emits a FRESHLY detected transition here
    # directly. A tombstoned or higher-revision v1 record is invisible to a v2
    # lookup, so selecting v2 for one would classify a terminally suppressed
    # identity as new and append the row the latch exists to hold down. Under
    # existence every non-live v1 state reaches the conflict or
    # revision-mismatch path instead, which is where a recorded-and-suppressed
    # transition belongs, and the emitter's rule matches the presence check's
    # own: a latch under either prefix suppresses the other.
    #
    # What that costs depends on the state. A revision mismatch raises
    # `CorrectionRebuildRequired` with the default `recovery_eligible=False`,
    # which `_run_stats_ingest_once` re-raises in EVERY mode, and an ACTIVE
    # selection retaining no record raises `JournalProtocolError`, which it
    # re-raises under `mode="authoritative"` alone. Either one discards the
    # whole ingest cycle with the cursor unmoved, deferring every other leg
    # to the next invocation. A TOMBSTONE at revision 0 is the exception and
    # costs one line: `_prior_meter_rate_change_event` returns None for any
    # non-active status before convergence is reached, so the emission is
    # withheld and the cycle commits. No journal record is lost in any of
    # them, because the journal is append-only and a discarded cycle never
    # advanced the cursor — but the two raising states are terminal and
    # repeat on every run until an operator intervenes.
    #
    # The v1 branch also DISCARDS evidence, at the DETECTION-TIME emit site
    # only, as a consequence of the prefix rule rather than of the payload
    # version. `mrc.event_payload` is the version-1 payload, so the four
    # withheld-calibration values `persist_and_detect` stamps on a FRESHLY
    # detected transition are dropped rather than journaled. The #689
    # recovery route loses nothing here: `enumerate_transitions` builds its
    # transitions from stored regimes and never stamps the four, so their
    # nulls are the by-construction nulls spec §3.3 already describes. Only a
    # fresh detection meeting an existing v1 record loses evidence THIS
    # analysis captured. Spec §3.2 sanctions that outcome — the columns are
    # nullable for exactly this, and the client renders honest generic copy
    # for a null-evidence row.
    v1_eid = _lib_journal.evt_id(
        mrc.EVT_ID_PREFIX, transition.provider, transition.account_key,
        transition.effective_from)
    if _v1_rate_change_identity_exists(ctx.conn, v1_eid):
        payload = mrc.event_payload(transition, created_at=created_at)
        eid = v1_eid
    else:
        payload = mrc.event_payload_v2(transition, created_at=created_at)
        eid = _lib_journal.evt_id(
            mrc.EVT_ID_PREFIX_V2, transition.provider,
            transition.account_key, transition.effective_from)
    evt = _lib_journal.make_evt(
        kind=mrc.EVT_KIND, id=eid, at=created_at, payload=payload)
    decision = _classify_live_effective_event(ctx.conn, evt)
    if decision == CLASSIFY_NEW:
        excluded_rev = physical_excluded_revision(ctx, eid)
        if excluded_rev is not None:
            # #825/#832 (Codex Q2): `meter_rate_change` is a Claude-event
            # family whatever its provider, so a previous-release process's
            # unstamped decision for this same transition past the cutover is
            # excluded and hidden from the classifier. Land this one as a
            # correction above it, never a revision-0 twin the previous
            # release would read as a same-revision conflict.
            evt = _emit_over_excluded_twin(ctx, evt, excluded_rev)
        else:
            append_record(evt)
            ctx.events_emitted += 1
            _record_new_effective_event(ctx.conn, evt)
        created = _insert_meter_rate_change(ctx.conn, evt)
        if created and notify:
            ctx.deferred_alerts.append(mrc.alert_payload(transition))
        return RateChangeRecordResult(
            row_created=created,
            notification_queued=bool(created and notify),
            notification_decided=created)
    if decision == CLASSIFY_CONFLICT:
        selected = _record_dropped_conflict(ctx, evt)
        _converge_and_report(
            selected, lambda: _converge_meter_rate_change_row(ctx.conn, eid))
        return RateChangeRecordResult()
    _insert_meter_rate_change(ctx.conn, evt)
    return RateChangeRecordResult()


def _rate_change_superseded(conn, transition) -> bool:
    """Whether `transition`'s identity is effectively superseded, read on the
    cycle's own connection (#1015 spec 5.7). A store whose correction facts
    cannot be read answers False here: the emitter keeps its pre-#1015
    behaviour, and the read paths refuse on their own."""
    try:
        import _cctally_quota_calibration as qcg
    except ImportError:                                # pragma: no cover
        return False
    return qcg.rate_change_supersession(
        conn, transition.identity(), lineage=transition.fit_lineage,
        detected_at=transition.detected_at) is not None


def record_meter_rate_change_supersession(ctx, supersession, *,
                                          created_at: str) -> bool:
    """Journal and fold one supersession event INSIDE the cycle transaction
    (#1015 spec 5.7), journal-first exactly as `record_meter_rate_change`.

    `supersession` is the payload body (provider, account_key,
    effective_from, target_event_id, fit_lineage, corrections,
    superseded_at_utc). True when this call created the row. An identity
    that already has a row is left alone: supersession is terminal. A
    same-id conflict (a re-emission under a later clock after an orphaned
    line) materializes the row from the PRIOR journaled event.
    """
    identity = (str(supersession["provider"]),
                str(supersession["account_key"]),
                str(supersession["effective_from"]))
    if ctx.conn.execute(
            "SELECT 1 FROM meter_rate_change_supersessions WHERE provider = ?"
            " AND account_key = ? AND effective_from = ?",
            identity).fetchone() is not None:
        return False
    payload = {
        "provider": identity[0],
        "account_key": identity[1],
        "effective_from": identity[2],
        "target_event_id": supersession.get("target_event_id"),
        "fit_lineage": supersession.get("fit_lineage"),
        "corrections": list(supersession.get("corrections") or ()),
        "reason": MRC_SUPERSESSION_REASON,
        "superseded_at_utc": str(supersession["superseded_at_utc"]),
        "created_at_utc": created_at,
    }
    eid = meter_rate_change_supersession_id(*identity)
    evt = _lib_journal.make_evt(
        kind=MRC_SUPERSESSION_KIND, id=eid, at=created_at, payload=payload)
    decision = _classify_live_effective_event(ctx.conn, evt)
    if decision == CLASSIFY_NEW:
        excluded_rev = physical_excluded_revision(ctx, eid)
        if excluded_rev is not None:
            evt = _emit_over_excluded_twin(ctx, evt, excluded_rev)
        else:
            append_record(evt)
            ctx.events_emitted += 1
            _record_new_effective_event(ctx.conn, evt)
        return _insert_meter_rate_change_supersession(ctx.conn, evt)
    if decision == CLASSIFY_CONFLICT:
        selected = _record_dropped_conflict(ctx, evt)

        def converge():
            prior = _prior_meter_rate_change_event(ctx.conn, eid)
            if prior is None:
                return CONVERGE_DROPPED
            return (CONVERGE_APPLIED
                    if _insert_meter_rate_change_supersession(ctx.conn, prior)
                    else CONVERGE_DROPPED)
        _converge_and_report(selected, converge)
        return False
    return _insert_meter_rate_change_supersession(ctx.conn, evt)


def _v1_rate_change_identity_exists(conn, event_id) -> bool:
    """Whether this natural key already holds a v1 journal record (#750 S2).

    EXISTENCE, not liveness. One state — active, revision 0, with a retained
    payload — is the state `unrecorded_rate_change_transitions` treats as NOT
    recorded, and emitting under v1 there is what lets the convergence
    machinery materialize the missing row from the retained event. Every
    other state is terminal, and emitting under v1 there is what KEEPS it
    terminal: the classifier reaches a same-revision conflict or a revision
    mismatch rather than minting a second logical event under the v2 id,
    where the latch would be invisible.

    Only the total absence of a v1 record selects v2, which is the case a
    payload version is actually about.
    """
    return conn.execute(
        "SELECT 1 FROM journal_effective_events WHERE event_id = ?",
        (event_id,)).fetchone() is not None


def _converge_meter_rate_change_row(conn, event_id) -> str:
    """Materialize the withheld row from the PRIOR journaled event (#689).

    The outcome is the INSERT's own answer, never an assumption that calling
    it worked. `_insert_meter_rate_change` returns False for a payload
    `_meter_rate_change_row` cannot normalise — a missing `provider` or
    `effective_from`, or a non-numeric rate — and reporting
    `CONVERGE_APPLIED` there would print a line claiming a convergence that
    inserted nothing, which is exactly what acceptance 6 forbids. A False
    return here cannot mean "a row already existed": the natural-key recheck
    at the top of `record_meter_rate_change` ran inside this same transaction
    and found none.
    """
    prior = _prior_meter_rate_change_event(conn, event_id)
    if prior is None:
        return CONVERGE_DROPPED
    return (CONVERGE_APPLIED if _insert_meter_rate_change(conn, prior)
            else CONVERGE_DROPPED)


def _prior_meter_rate_change_event(conn, event_id):
    """The prior effective event to materialize a withheld row from, or None.

    A TOMBSTONED selection stores `event_json` as NULL and
    `_effective_event_for_convergence` fails closed and raises on it. Here a
    tombstone is a terminal negative latch rather than an error: a completed
    correction saying this identity should have no row must not be undone by
    materializing one.
    """
    row = conn.execute(
        "SELECT status FROM journal_effective_events WHERE event_id = ?",
        (event_id,)).fetchone()
    if row is None or str(row[0]) != "active":
        return None
    return _effective_event_for_convergence(conn, event_id)


def _load_meter_rate_change():
    """The pure kernel, via the call-time sibling accessor.

    A module-level `import _lib_meter_rate_change` would be honest here, but
    this module is imported by the kernel-extraction paths that must not grow
    new import-time edges; every other optional sibling in this file is
    reached the same way.
    """
    cctally = sys.modules.get("cctally")
    if cctally is not None and hasattr(cctally, "_load_sibling"):
        return cctally._load_sibling("_lib_meter_rate_change")
    import _lib_meter_rate_change
    return _lib_meter_rate_change


def _dispatch_pending_alerts(alerts: list) -> None:
    """Default post-commit dispatch (spec §5.2 step 6): fire each queued alert
    payload through the cctally dispatch glue (bin/_lib_alert_dispatch via
    `_dispatch_alert_notification`). Failures are logged, never raised — a bad
    payload can't suppress healthy ones, and a dispatch failure never rolls back
    a committed milestone (set-then-dispatch, docs/alerts-gotchas.md)."""
    cctally = sys.modules.get("cctally")
    dispatch = getattr(cctally, "_dispatch_alert_notification", None) if cctally else None
    if dispatch is None:
        return
    for payload in alerts:
        try:
            dispatch(payload, mode="real")
        except Exception as exc:  # pragma: no cover — best-effort dispatch
            print(f"[alerts] dispatch failed: {exc}", file=sys.stderr)


def _load_config_once() -> dict:
    """Read config once per cycle for the pipeline hooks (spec §5.2 step 4b).
    Config-at-ingest is acceptable because derived records are journaled — replay
    never re-derives, so a config change between capture and ingest only shifts
    which cycle derived the event. Only called for a non-empty batch, so an empty
    cycle never touches config."""
    cctally = sys.modules.get("cctally")
    if cctally is not None and hasattr(cctally, "load_config"):
        try:
            return cctally.load_config()
        except Exception:
            return {}
    return {}


def _run_config_reconcile(ctx, reconcile_config) -> None:
    """Design C (DB journal redesign §5.3): run the three Task-5 budget-reconcile
    chokepoints INSIDE the cycle transaction, on `ctx.conn`, after the batch
    pipeline and BEFORE harvest — so any newly-latched crossing row (journal_id
    NULL, `commit=False`) is picked up by the natural-keyed budget harvest and
    journaled as a `budget`/`projected`/`project_budget` evt.

    `reconcile_config` is `{"budget": <validated_budget>, "touched_projects":
    set | None, "axes": set | None}` (6c widening + 6f axes gate).
    `touched_projects` threads into the per-project reconcile: a SCOPED `budget
    set/unset --project` write (6e/6f) passes `{root}` so touching project A never
    latches a sibling project B's crossed-but-not-yet-dispatched threshold — which
    would permanently suppress B's real alert (memory: the per-project reconcile's
    `touched_projects` contract). `None` reconciles every configured project (the
    config-set / dashboard-toggle / wholesale `budget.projects` "suppress the
    retroactive storm for all" case).

    `axes` ⊆ {"budget", "codex_budget", "project_budget"} names which reconcile
    axes to run — the per-call-site touched-leaf mapping (6f writer reroute), so
    a `budget set` write reconciles ONLY the global axis and never latches a
    Codex/project crossing that its config write didn't touch. `axes = None`
    runs ALL three axes (the pre-6f behavior; kept so a caller that doesn't scope
    still reconciles everything).

    There is NO journaled op line for a config write; this is a LIVE-only entry
    (never seen at rebuild — replay of the harvested budget evts reproduces the
    latched rows). The reconcile family is stamp-no-dispatch by construction
    (retroactive-storm suppression), so it never pushes to `ctx.pending_alerts`;
    passing the sink is vacuous for this path — the latch is recorded and
    journaled, never popped. `as_of=None` lets each reconcile stamp at its own
    (live) moment, which the harvest then freezes into the evt.
    """
    cctally = sys.modules.get("cctally")
    if cctally is None or not reconcile_config:
        return
    validated_budget = reconcile_config.get("budget")
    touched_projects = reconcile_config.get("touched_projects")
    axes = reconcile_config.get("axes")  # None => run all (pre-6f behavior)
    if not validated_budget:
        return

    def _wants(axis: str) -> bool:
        return axes is None or axis in axes

    # The per-call guard is NOT the redundant belt the 6c order flagged for
    # removal: each reconcile self-guards best-effort AND never re-raises (the
    # reconcile family is stamp-no-dispatch and MUST NOT break the cycle, unlike
    # the milestone chokepoints that re-raise on a passed conn). Keeping the
    # guard here is deliberate defense-in-depth for that "never break the cycle
    # over a reconcile" contract — it holds even if a future reconcile forgets
    # its own self-guard. (P3 disposition: justified-in-comment, not dropped.)
    for axis, name in (
        ("budget", "_reconcile_budget_on_config_write"),
        ("codex_budget", "_reconcile_codex_budget_on_config_write"),
    ):
        if not _wants(axis):
            continue
        fn = getattr(cctally, name, None)
        if fn is None:
            continue
        try:
            if axis == "codex_budget":
                fn(validated_budget, conn=ctx.conn, journal_ctx=ctx)
            else:
                fn(validated_budget, conn=ctx.conn)
        except Exception as exc:  # best-effort; never break the cycle over a reconcile
            print(f"[budget-reconcile] {name} failed: {exc}", file=sys.stderr)
    # Per-project reconcile takes `touched_projects` as its 2nd positional
    # (scoped-vs-wholesale, above); split out from the loop for that one extra arg.
    if _wants("project_budget"):
        proj_fn = getattr(cctally, "_reconcile_project_budget_milestones_on_write", None)
        if proj_fn is not None:
            try:
                proj_fn(validated_budget, touched_projects, conn=ctx.conn)
            except Exception as exc:  # best-effort; never break the cycle over a reconcile
                print(
                    "[budget-reconcile] _reconcile_project_budget_milestones_on_write "
                    f"failed: {exc}",
                    file=sys.stderr,
                )


def reconcile_budget_config(validated_budget, *, axes, touched_projects=None):
    """Route a budget-config-write forward-only reconcile THROUGH the ingest
    cycle (spec §5.3 Design C / Appendix A "dashboard config-change / forward-
    only budget reconciliations → opportunistic ingest cycle").

    The single chokepoint the 6f writer reroute points every budget-config write
    site at (`budget set/set-codex/set-project/unset-project`, `config set
    budget.*`, dashboard POST /api/settings): instead of opening its own stats.db
    connection and writing the latched crossings directly (the last remaining
    direct-writer class), the site names the axes its touched config leaves feed
    and this runs those reconciles INSIDE `run_stats_ingest` on the cycle
    connection — so the latched crossing rows are journaled by the budget harvest
    and become rebuild-replayable.

    Mode is OPPORTUNISTIC and the whole thing is exception-wrapped: a config
    write must NEVER fail (or block on a busy ingest lock) because a forward-only
    reconcile could not run — it is a best-effort retroactive-storm suppression,
    identical to today's fire-and-forget semantics. `axes` ⊆ {"budget",
    "codex_budget", "project_budget"}; empty `axes` (or a falsy budget) is a
    no-op. `touched_projects` scopes the per-project reconcile (spec §5.3)."""
    if not validated_budget or not axes:
        return
    try:
        run_stats_ingest(
            mode="opportunistic",
            reconcile_config={
                "budget": validated_budget,
                "touched_projects": touched_projects,
                "axes": set(axes),
            },
        )
    except Exception as exc:  # best-effort; a config write must never fail here
        print(f"[budget-reconcile] ingest reconcile failed: {exc}", file=sys.stderr)


# Fold order for an evt whose kind is unknown to this binary — sorts LAST so a
# future kind never wedges before a known referenced family (additive tolerance).
_UNKNOWN_EVT_SPEC = _EvtSpec(None, order=999)


def _fold_order(evt) -> int:
    kind = (evt.get("payload") or {}).get("kind")
    return (_EVT_SPECS.get(kind) or _UNKNOWN_EVT_SPEC).order


def _replace_protocol_violations(conn, rows) -> None:
    """Replace the disposable structural-violation summary from kernel rows.

    ONE writer, shared by the rebuild's whole-generation write and the live
    path's full-prefix fallback, because the two must produce IDENTICAL rows.
    They did not: the fallback wrote four columns and left `available_after`
    NULL, and it serialized with `ensure_ascii=True` while the kernel uses
    `ensure_ascii=False`. A fallback tick therefore left rows a fresh derivation
    would not match — always on `available_after`, and on the JSON bytes for any
    non-ASCII character in a violation payload — so
    `stats_index_matches_journal_prefix` answered False afterwards and the
    incremental path carried the wrong evidence forward verbatim.
    """
    conn.execute("DELETE FROM journal_protocol_violations")
    for row in rows:
        conn.execute(
            "INSERT INTO journal_protocol_violations "
            "(fingerprint, batch_id, kind, violation_json, available_after) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                row.fingerprint,
                row.batch_id,
                row.kind,
                row.violation_json,
                row.available_after,
            ),
        )


def write_batch_lineage(conn, entries, *, authoritative: bool = False) -> None:
    """#1015 spec 5.1: persist completed correction batches' lineage.

    ``entries`` are ``(batch_id, commit_coordinate, footprint)``: the END
    coordinate of the batch's (earliest) commit marker and the frozenset of
    `(provider, account_key)` pairs `_lib_quota_lineage.batch_footprint`
    gave. Idempotent. A live emitter writes with ``authoritative=False``
    (INSERT OR IGNORE); the selector's persistence and the rebuild pass
    ``authoritative=True``, whose coordinate — the earliest commit marker the
    selector resolved — replaces an emitter's, so a crash-retried emission
    that appended a second byte-identical batch converges on the coordinate a
    rebuild derives."""
    for batch_id, commit, footprint in entries:
        if commit is None:
            continue
        if authoritative:
            conn.execute(
                "INSERT INTO correction_batch_lineage (batch_id,"
                " commit_segment, commit_offset) VALUES (?, ?, ?)"
                " ON CONFLICT(batch_id) DO UPDATE SET"
                " commit_segment = excluded.commit_segment,"
                " commit_offset = excluded.commit_offset",
                (batch_id, str(commit[0]), int(commit[1])))
        else:
            conn.execute(
                "INSERT OR IGNORE INTO correction_batch_lineage (batch_id,"
                " commit_segment, commit_offset) VALUES (?, ?, ?)",
                (batch_id, str(commit[0]), int(commit[1])))
        for provider, account_key in sorted(footprint):
            conn.execute(
                "INSERT OR IGNORE INTO correction_batch_footprint (batch_id,"
                " provider, account_key) VALUES (?, ?, ?)",
                (batch_id, provider, account_key))


def _batch_lineage_entries(fold, batch_ids, commit_of, *, seed=None) -> list:
    """The ``write_batch_lineage`` entries for ``batch_ids`` of ``fold``,
    each at the commit coordinate ``commit_of(batch_id)`` gives."""
    footprints = _lib_selector_state.completed_batch_footprints(
        fold, batch_ids, owner_of=lineage_owner, seed=seed)
    return [(batch_id, commit_of(batch_id), footprint)
            for batch_id, footprint in footprints.items()]


def _write_selector_state(conn, rows) -> None:
    """Replace the whole durable selector generation from pure-kernel rows.

    This took over from `_write_effective_metadata`, which it superseded and
    which is now deleted: it writes the same `journal_effective_events` and
    `journal_protocol_violations` content plus the two added columns, the
    retained violation evidence, and the three selector tables. Everything lands
    in ONE transaction with the index content, so a generation never publishes
    selector state describing a different fold.
    """
    conn.execute("DELETE FROM journal_effective_events")
    for row in rows.effective:
        conn.execute(
            "INSERT INTO journal_effective_events "
            "(event_id, rev, status, content_hash, batch_id, event_json, "
            " winning_sequence, conflict_hashes_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                row.event_id,
                row.rev,
                row.status,
                row.content_hash,
                row.batch_id,
                row.event_json,
                row.winning_sequence,
                row.conflict_hashes_json,
            ),
        )
    _replace_protocol_violations(conn, rows.violations)
    conn.execute("DELETE FROM journal_selector_batch_records")
    for row in rows.batch_records:
        conn.execute(
            "INSERT INTO journal_selector_batch_records "
            "(batch_id, kind, key, record_digest, identity_digest, sequence, "
            " action_core_json) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                row.batch_id,
                row.kind,
                row.key,
                row.record_digest,
                row.identity_digest,
                row.sequence,
                row.action_core_json,
            ),
        )
    conn.execute("DELETE FROM journal_selector_batches")
    for row in rows.batches:
        conn.execute(
            "INSERT INTO journal_selector_batches "
            "(batch_id, status, action_count, action_set_hash, begin_segment, "
            " begin_offset, earliest_commit_segment, earliest_commit_offset) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                row.batch_id,
                row.status,
                row.action_count,
                row.action_set_hash,
                row.begin_segment,
                row.begin_offset,
                row.earliest_commit_segment,
                row.earliest_commit_offset,
            ),
        )
    conn.execute("DELETE FROM journal_selector_state")
    state = rows.state
    conn.execute(
        "INSERT INTO journal_selector_state "
        "(id, generation_record_path, generation_stamped_at_utc, "
        " covered_segment, covered_offset, next_sequence, selector_version, "
        " cutover_seen, cutover_account_key) "
        "VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            state.generation_record_path,
            state.generation_stamped_at_utc,
            state.covered_segment,
            state.covered_offset,
            state.next_sequence,
            state.selector_version,
            1 if state.cutover_seen else 0,
            state.cutover_account_key,
        ),
    )


def _write_selector_delta(conn, before, after) -> None:
    """Advance durable selector state from ``before`` to ``after`` in place.

    A whole-generation replace is what the rebuild does, and it is the wrong
    shape for an ingest tick: `journal_effective_events` holds one row per event
    id — 34,644 on the maintainer's production journal — and rewriting all of
    every status-line tick would trade the read this session removes for a write
    of the same size. So only the rows that actually changed are written.

    Three of the four groups express upserts only, and the reason is that **the
    fold emits no removals** for them: `after ⊇ before` in every one. It is NOT
    that a key missing from ``after`` lies outside the delta's scope — ``after``
    is computed FROM ``before``, so every key in ``before`` is by construction
    inside the read scope, and a key the kernel dropped would be a genuine
    removal. A merged generation keeps every winner and every batch, and a
    completed batch's action rows keep their keys with a NULL core rather than
    disappearing.

    Violations are the exception, so that group DOES express removals. A phase-2
    verdict is re-derived on every pass and a later record can withdraw one — an
    incomplete action set completed by a late action stops producing
    `manifest_action_sequence_mismatch` — and `_check_journal_protocol` reads
    that table, so a stale row makes `doctor` exit 2 and names a fingerprint no
    fresh derivation reproduces. The removal is safe precisely because it is
    scoped: ``before.violations`` is the delta's own scoped read, so the
    difference can only name rows this delta looked at.
    """
    state = after.state
    conn.execute(
        "INSERT INTO journal_selector_state "
        "(id, generation_record_path, generation_stamped_at_utc, "
        " covered_segment, covered_offset, next_sequence, selector_version, "
        " cutover_seen, cutover_account_key) "
        "VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(id) DO UPDATE SET "
        "generation_record_path = excluded.generation_record_path, "
        "generation_stamped_at_utc = excluded.generation_stamped_at_utc, "
        "covered_segment = excluded.covered_segment, "
        "covered_offset = excluded.covered_offset, "
        "next_sequence = excluded.next_sequence, "
        "selector_version = excluded.selector_version, "
        "cutover_seen = excluded.cutover_seen, "
        "cutover_account_key = excluded.cutover_account_key",
        (
            state.generation_record_path,
            state.generation_stamped_at_utc,
            state.covered_segment,
            state.covered_offset,
            state.next_sequence,
            state.selector_version,
            1 if state.cutover_seen else 0,
            state.cutover_account_key,
        ),
    )

    # Identity, not equality: `advance_counter` returns the row tuples BY
    # REFERENCE for a delta the fold does not consume, so a tick that only
    # moved the counters skips these diffs entirely rather than walking every
    # durable row to conclude that nothing changed.
    if before.batches is not after.batches:
        prior_batches = {row.batch_id: row for row in before.batches}
        for row in after.batches:
            if prior_batches.get(row.batch_id) == row:
                continue
            conn.execute(
                "INSERT OR REPLACE INTO journal_selector_batches "
                "(batch_id, status, action_count, action_set_hash, begin_segment, "
                " begin_offset, earliest_commit_segment, earliest_commit_offset) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    row.batch_id,
                    row.status,
                    row.action_count,
                    row.action_set_hash,
                    row.begin_segment,
                    row.begin_offset,
                    row.earliest_commit_segment,
                    row.earliest_commit_offset,
                ),
            )

    if before.batch_records is not after.batch_records:
        prior_records = {
            (row.batch_id, row.kind, row.key): row for row in before.batch_records
        }
        for row in after.batch_records:
            key = (row.batch_id, row.kind, row.key)
            if prior_records.get(key) == row:
                continue
            conn.execute(
                "INSERT OR REPLACE INTO journal_selector_batch_records "
                "(batch_id, kind, key, record_digest, identity_digest, sequence, "
                " action_core_json) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    row.batch_id,
                    row.kind,
                    row.key,
                    row.record_digest,
                    row.identity_digest,
                    row.sequence,
                    row.action_core_json,
                ),
            )

    if before.effective is not after.effective:
        prior_effective = {row.event_id: row for row in before.effective}
        for row in after.effective:
            if prior_effective.get(row.event_id) == row:
                continue
            conn.execute(
                "INSERT OR REPLACE INTO journal_effective_events "
                "(event_id, rev, status, content_hash, batch_id, event_json, "
                " winning_sequence, conflict_hashes_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    row.event_id,
                    row.rev,
                    row.status,
                    row.content_hash,
                    row.batch_id,
                    row.event_json,
                    row.winning_sequence,
                    row.conflict_hashes_json,
                ),
            )

    if before.violations is not after.violations:
        prior_violations = {row.fingerprint: row for row in before.violations}
        withdrawn = set(prior_violations) - {
            row.fingerprint for row in after.violations
        }
        for fingerprint in sorted(withdrawn):
            conn.execute(
                "DELETE FROM journal_protocol_violations WHERE fingerprint = ?",
                (fingerprint,),
            )
        for row in after.violations:
            if prior_violations.get(row.fingerprint) == row:
                continue
            conn.execute(
                "INSERT OR REPLACE INTO journal_protocol_violations "
                "(fingerprint, batch_id, kind, violation_json, available_after) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    row.fingerprint,
                    row.batch_id,
                    row.kind,
                    row.violation_json,
                    row.available_after,
                ),
            )


def _read_selector_state(conn):
    """`journal_selector_state`'s single row as a kernel row, or None.

    Split out of `_read_selector_rows` because the three cheap validity checks —
    `selector_version`, cursor agreement and generation identity — are decided
    from this row alone. Materializing the four row groups ahead of them made a
    degraded tick and a counters-only tick read roughly 100,000 rows to conclude
    that nothing was needed, on the status-line path.

    Returns None when the table does not hold exactly one row, or is unreadable
    at all: a stats index predating epoch 1009 has no selector tables, and
    `open_db` returns a legacy one unchanged until its migration or epoch path
    runs. Both are degraded states that fall back to full selection, and neither
    may be mistaken for an empty-but-valid generation.
    """
    try:
        state_rows = conn.execute(
            "SELECT generation_record_path, generation_stamped_at_utc, "
            "covered_segment, covered_offset, next_sequence, selector_version, "
            "cutover_seen, cutover_account_key FROM journal_selector_state"
        ).fetchall()
    except sqlite3.Error:
        return None
    if len(state_rows) != 1:
        return None
    row = state_rows[0]
    return _lib_selector_state.SelectorStateRow(
        next_sequence=int(row[4]),
        selector_version=int(row[5]),
        covered_segment=row[2],
        covered_offset=None if row[3] is None else int(row[3]),
        generation_record_path=row[0],
        generation_stamped_at_utc=row[1],
        cutover_seen=bool(row[6]),
        cutover_account_key=row[7],
    )


def _read_selector_rows(conn, *, batch_ids=None, event_ids=None):
    """Read one generation's durable selector state back as kernel rows.

    Returns `None` when `journal_selector_state` does not hold exactly one row.
    A zero-row or unreadable state is one of the degraded cases that falls back
    to full selection, and it must never be mistaken for an empty-but-valid
    generation.

    ``batch_ids`` and ``event_ids`` SCOPE the four row groups to what one delta
    can reach. Both default to None, which reads the whole generation — the
    shape validation and the rebuild need. The live path always scopes, because
    the unscoped read materializes 34,644 `journal_effective_events` rows (mean
    825 bytes of retained JSON) and 64,248 `journal_selector_batch_records` rows
    on a production journal, on every status-line tick.

    Under a scope the returned rows are a SUBSET, so the caller must not treat a
    key absent from them as a key that was removed — `_write_selector_delta`
    documents that consequence at the write end.

    The five reads run inside ONE deferred read transaction, so they share a
    snapshot. Without it each takes its own, and a publication landing between
    two of them would return rows from two generations under one state row's
    identity. Every current caller holds the ingest or maintenance lock, so that
    interleaving is not reachable today; the transaction is what keeps it
    unreachable if a future caller does not.
    """
    _ks = _lib_selector_state

    with _deferred_read(conn):
        state = _read_selector_state(conn)
        if state is None:
            return None
        return _ks.SelectorRows(
            state=state,
            batches=_read_selector_batch_rows(conn, batch_ids),
            batch_records=_read_selector_batch_record_rows(conn, batch_ids),
            effective=_read_selector_effective_rows(conn, event_ids),
            violations=_read_selector_violation_rows(conn, batch_ids),
        )


@contextlib.contextmanager
def _deferred_read(conn):
    """One snapshot across several SELECTs, without disturbing an open txn.

    A caller already inside a transaction keeps it — beginning a second one
    raises — and the snapshot it holds is the one this block wanted anyway.
    """
    if conn.in_transaction:
        yield
        return
    try:
        conn.execute("BEGIN")
    except sqlite3.Error:
        yield
        return
    try:
        yield
    finally:
        try:
            conn.rollback()
        except sqlite3.Error:
            pass


#: SQLite's default parameter ceiling is 999, so a scope wider than this is read
#: in chunks rather than in one statement.
_SCOPE_CHUNK = 500


def _scoped_query(conn, sql, order_by, column, scope):
    """Run ``sql`` unscoped, or once per chunk of ``scope`` on ``column``."""
    if scope is None:
        yield from conn.execute(f"{sql} ORDER BY {order_by}")
        return
    keys = sorted(scope)
    for start in range(0, len(keys), _SCOPE_CHUNK):
        chunk = keys[start:start + _SCOPE_CHUNK]
        placeholders = ",".join("?" * len(chunk))
        yield from conn.execute(
            f"{sql} WHERE {column} IN ({placeholders}) ORDER BY {order_by}",
            chunk,
        )


def _read_selector_batch_rows(conn, scope):
    _ks = _lib_selector_state
    return tuple(
        _ks.SelectorBatchRow(
            batch_id=item[0],
            status=item[1],
            action_count=None if item[2] is None else int(item[2]),
            action_set_hash=item[3],
            begin_segment=item[4],
            begin_offset=None if item[5] is None else int(item[5]),
            earliest_commit_segment=item[6],
            earliest_commit_offset=None if item[7] is None else int(item[7]),
        )
        for item in _scoped_query(
            conn,
            "SELECT batch_id, status, action_count, action_set_hash, "
            "begin_segment, begin_offset, earliest_commit_segment, "
            "earliest_commit_offset FROM journal_selector_batches",
            "batch_id", "batch_id", scope,
        )
    )


def _read_selector_batch_record_rows(conn, scope):
    _ks = _lib_selector_state
    return tuple(
        _ks.SelectorBatchRecordRow(
            batch_id=item[0],
            kind=item[1],
            key=item[2],
            record_digest=item[3],
            sequence=int(item[5]),
            identity_digest=item[4],
            action_core_json=item[6],
        )
        for item in _scoped_query(
            conn,
            "SELECT batch_id, kind, key, record_digest, identity_digest, "
            "sequence, action_core_json FROM journal_selector_batch_records",
            "batch_id, kind, key", "batch_id", scope,
        )
    )


def _read_selector_effective_rows(conn, scope):
    _ks = _lib_selector_state
    return tuple(
        _ks.SelectorEffectiveRow(
            event_id=item[0],
            rev=int(item[1]),
            status=item[2],
            content_hash=item[3],
            batch_id=item[4],
            event_json=item[5],
            winning_sequence=None if item[6] is None else int(item[6]),
            conflict_hashes_json=item[7],
        )
        for item in _scoped_query(
            conn,
            "SELECT event_id, rev, status, content_hash, batch_id, event_json, "
            "winning_sequence, conflict_hashes_json "
            "FROM journal_effective_events",
            "event_id", "event_id", scope,
        )
    )


def _read_selector_violation_rows(conn, scope):
    _ks = _lib_selector_state
    return tuple(
        _ks.SelectorViolationRow(
            fingerprint=item[0],
            batch_id=item[1],
            kind=item[2],
            violation_json=item[3],
            available_after=None if item[4] is None else int(item[4]),
        )
        for item in _scoped_query(
            conn,
            "SELECT fingerprint, batch_id, kind, violation_json, "
            "available_after FROM journal_protocol_violations",
            "batch_id, kind, fingerprint", "batch_id", scope,
        )
    )


def _metadata_row(conn, event_id):
    return conn.execute(
        "SELECT rev, status, content_hash, batch_id "
        "FROM journal_effective_events WHERE event_id = ?",
        (event_id,),
    ).fetchone()


def _metadata_event_record(conn, event_id):
    row = conn.execute(
        "SELECT event_json FROM journal_effective_events WHERE event_id = ?",
        (event_id,),
    ).fetchone()
    if row is None or row[0] is None:
        return None
    return _lib_journal.decode_line(row[0].encode("utf-8"))


def _legacy_qaa_can_advance(conn, selected) -> bool:
    return (
        _lib_journal.is_legacy_quota_arming_record(selected.record)
        and _lib_journal.is_legacy_quota_arming_record(
            _metadata_event_record(conn, selected.event_id)
        )
    )


def _insert_effective_metadata(conn, selected) -> None:
    event_json = None
    if selected.record is not None:
        event_json = (
            _lib_journal.encode_line(selected.record).decode("utf-8").rstrip("\n")
        )
    conn.execute(
        "INSERT INTO journal_effective_events "
        "(event_id, rev, status, content_hash, batch_id, event_json) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (
            selected.event_id,
            selected.rev,
            selected.status,
            selected.content_hash,
            selected.batch_id,
            event_json,
        ),
    )


CLASSIFY_NEW = "new"
CLASSIFY_DUPLICATE = "duplicate"
CLASSIFY_CONFLICT = "conflict"


def _classify_live_effective_event(conn, evt) -> str:
    """Decide what a freshly derived evt means against the live effective
    metadata — WITHOUT mutating anything (#374 §6).

    The whole point of the split is ordering: both emit paths call this BEFORE
    `append_record`, so a conflicting emission is never written. Previously the
    append ran first and the check raised afterwards, so the divergent line
    landed in the append-only journal and the rollback could not take it back —
    poisoning every subsequent rebuild.

    Returns `CLASSIFY_NEW` (no prior effective event, or a legacy `qaa` state
    stream that may advance), `CLASSIFY_DUPLICATE` (byte-identical to the prior
    effective event) or `CLASSIFY_CONFLICT` (same revision, different content).
    Raises `CorrectionRebuildRequired` on a revision mismatch — a completed
    correction batch outranks any live emission and stays FATAL.
    """
    selected = _lib_journal.resolve_effective_events([evt]).by_id[evt["id"]]
    prior = _metadata_row(conn, selected.event_id)
    if prior is None:
        return CLASSIFY_NEW
    prior_rev, prior_status, prior_hash, prior_batch = prior
    if int(prior_rev) == selected.rev:
        if prior_status != selected.status or prior_hash != selected.content_hash:
            if _legacy_qaa_can_advance(conn, selected):
                return CLASSIFY_NEW
            return CLASSIFY_CONFLICT
        return CLASSIFY_DUPLICATE
    raise CorrectionRebuildRequired(
        f"event {selected.event_id} rev {selected.rev} conflicts with effective "
        f"rev {prior_rev} from {prior_batch or 'base journal'}",
        batch_id=prior_batch,
        event_id=selected.event_id,
        high_water=_correction_commit_high_water(prior_batch),
        expected_metadata=(
            int(prior_rev),
            prior_status,
            prior_hash,
            prior_batch,
        ),
    )


def _is_metadata_only_duplicate(conn, evt) -> bool:
    """Whether a `CLASSIFY_DUPLICATE` emission differs from the retained
    effective event only by writer metadata (#825/#832 spec 5.1).

    An exact byte-identical duplicate still appends (crash-replay convergence
    is built on that). A duplicate whose bytes differ — today only by the
    writer-generation stamp, which `event_content_hash` strips — is never
    appended: the retained line already carries the semantic event, and a
    metadata-only second copy would be a distinct line the previous release
    hashes as a same-revision conflict."""
    retained = _metadata_event_record(conn, evt["id"])
    if retained is None:
        return False
    return (_lib_journal.encode_line(retained)
            != _lib_journal.encode_line(_lib_journal.prepare_record(evt)))


#: #825/#832 fix round A: the correction-batch family of the shared
#: derivation-completion step and of the live physical collision check. Both
#: only ever journal a decision the current pipeline derived.
DERIVATION_COMPLETION_FAMILY = "derivation-completion"


def _unread_excluded_revisions(ctx) -> dict:
    """Excluded events a previous-release process appended past this cycle's
    high-water: the part of the physical inventory the index has not consumed
    yet. Scanned once per cycle (the unread tail is normally empty)."""
    if ctx.excluded_tail is not None:
        return ctx.excluded_tail
    found: dict = {}
    boundary = ctx.admission_boundary
    start = ctx.unread_from
    if boundary is not None and start is not None:
        tail_hw = journal_high_water()
        if tail_hw is not None and (
                journal_coordinate_key(tail_hw) > journal_coordinate_key(start)):
            for segment, offset, raw in _read_range(start, tail_hw):
                record = _lib_journal.decode_line(raw)
                if (record is None
                        or record.get("t") not in ("evt", "correction")
                        or _is_admitted(record, segment, offset, boundary)):
                    continue
                rev = record.get("rev", 0)
                event_id = record.get("id")
                if isinstance(event_id, str) and type(rev) is int and rev >= 0:
                    found[event_id] = max(rev, found.get(event_id, rev))
    ctx.excluded_tail = found
    return found


def physical_excluded_revision(ctx, event_id) -> "int | None":
    """The highest revision of any EXCLUDED physical event or correction
    action under ``event_id`` — consumed (the index inventory) or still unread
    — or None when admission hides none (Codex fix-round-1 Q2)."""
    row = ctx.conn.execute(
        "SELECT max_rev FROM journal_excluded_event_revisions "
        "WHERE event_id = ?", (event_id,),
    ).fetchone()
    revs = [int(row[0])] if row is not None else []
    tail = _unread_excluded_revisions(ctx).get(event_id)
    if tail is not None:
        revs.append(tail)
    return max(revs) if revs else None


def _emit_over_excluded_twin(ctx, evt, excluded_rev: int) -> dict:
    """Journal a NEW live decision whose id an excluded legacy event already
    holds: a completed correction batch replacing the id at a revision above
    every retained one, never a revision-0 twin the previous release would
    read as a same-revision conflict (Codex fix-round-1 Q2). Records the
    effective metadata exactly as selection derives it, so the next cycle's
    preflight passes it through, and returns the effective evt record.

    Deterministic in its input — the batch's `at` is the decision's own — so
    a crash-retry re-emits byte-identical lines, which the selector keeps once.
    """
    action = {"action": "replace", "id": evt["id"], "rev": excluded_rev + 1,
              "at": evt["at"], "payload": dict(evt["payload"])}
    digest = hashlib.sha256(json.dumps(
        action, sort_keys=True, separators=(",", ":"),
        ensure_ascii=False).encode("utf-8")).hexdigest()
    records = _lib_journal.make_correction_batch(
        batch_id=f"{DERIVATION_COMPLETION_FAMILY}:{digest}",
        family=DERIVATION_COMPLETION_FAMILY,
        at=evt["at"],
        actions=[action],
    )
    commit = append_records(records)
    ctx.events_emitted += 1
    selected = _lib_journal.resolve_effective_events(records).by_id[evt["id"]]
    _record_new_effective_event(ctx.conn, evt, selected=selected)
    if ctx.event_sink is None and commit is not None:
        # #1015 spec 5.1: the batch's lineage in the same transaction as the
        # event it materializes. The excluded twin is not an effective
        # revision on any path, so the action is a new event.
        import _lib_quota_lineage
        write_batch_lineage(ctx.conn, [(
            records[0]["id"], commit,
            _lib_quota_lineage.batch_footprint(
                [_lib_quota_lineage.Action(
                    evt["id"], excluded_rev + 1, "new",
                    lineage_owner(evt["payload"]))],
                lambda _event_id, _rev: None),
        )])
    return selected.record


def _record_new_effective_event(conn, evt, *, selected=None) -> None:
    """Write the effective-metadata row for a `CLASSIFY_NEW` emission. The
    DELETE covers the legacy `qaa` advance and an excluded-twin correction
    (`_emit_over_excluded_twin` passes the correction's own ``selected``
    winner) — the cases where a prior row is replaced rather than absent. It
    stays the ONE metadata DELETE of the live emit paths (#386 frozen write
    surface)."""
    if selected is None:
        selected = _lib_journal.resolve_effective_events([evt]).by_id[
            evt["id"]]
    if _metadata_row(conn, selected.event_id) is not None:
        conn.execute(
            "DELETE FROM journal_effective_events WHERE event_id = ?",
            (selected.event_id,),
        )
    _insert_effective_metadata(conn, selected)


def _record_live_effective_event(conn, evt) -> bool:
    """Record a newly folded base event; return False when the caller must NOT
    apply it — an exact duplicate, or a quarantined same-revision conflict.

    Retained for the step-4a replay site, whose conflicts the preflight reader
    has already dropped. The emit paths use the classifier directly so they can
    withhold the append and converge the row."""
    decision = _classify_live_effective_event(conn, evt)
    if decision == CLASSIFY_NEW:
        _record_new_effective_event(conn, evt)
        return True
    return False


def _record_dropped_conflict(ctx, evt):
    """Count one withheld emission and RETURN its selection, so the caller can
    render the outcome once convergence has resolved (#689).

    Spec §8 asks for a one-line stderr note per dropped emission and a count on
    the cycle summary. Recording is separated from rendering because the
    wording depends on whether a row was actually converged, and for a
    `table=None` family nothing is. Doing both after convergence would lose the
    `DroppedConflict` too when convergence raises, not merely the stderr line.
    """
    selected = _lib_journal.resolve_effective_events([evt]).by_id[evt["id"]]
    ctx.conflicts_dropped.append(
        DroppedConflict(
            event_id=selected.event_id,
            rev=selected.rev,
            rejected_hash=selected.content_hash,
        )
    )
    return selected


def _report_dropped_conflict(selected, outcome) -> None:
    """Spec §8's one-line stderr note, worded from what convergence did.

    An unrecognised outcome takes the DROPPED wording, because the direction
    of mistake that matters is claiming a convergence that did not happen.
    """
    tail = _CONVERGE_OUTCOME_WORDING.get(
        outcome, _CONVERGE_OUTCOME_WORDING[CONVERGE_DROPPED])
    print(
        f"[journal] withheld a divergent emission for {selected.event_id} "
        f"rev {selected.rev}; {tail}",
        file=sys.stderr,
    )


def _converge_and_report(selected, converge):
    """Run one convergence and render §8's line WHATEVER it does (#689).

    The line is in a `finally`, so a convergence that fails closed still
    leaves the diagnostic behind. Before the record/report split it did,
    because the whole call ran ahead of convergence; the split moved the
    rendering after the outcome was known and would otherwise have dropped
    the line on exactly the path that most needs one. The exception is not
    caught — it propagates through the `finally` unchanged.
    """
    outcome = CONVERGE_RAISED
    try:
        outcome = converge()
    finally:
        _report_dropped_conflict(selected, outcome)
    return outcome


def _effective_event_for_convergence(conn, event_id) -> dict:
    """The ACTIVE, validated journal record the live row must converge to.

    Fails closed (#374 §6): `decode_line` only checks that the value is an object
    with a string `t`, and a tombstoned selection deliberately stores
    `event_json` as NULL — so a same-revision active-vs-tombstone conflict has no
    record to converge from. Missing, tombstoned, or hash-mismatched metadata
    raises here and the caller therefore NEVER stamps."""
    row = conn.execute(
        "SELECT rev, status, content_hash, event_json "
        "FROM journal_effective_events WHERE event_id = ?",
        (event_id,),
    ).fetchone()
    if row is None:
        raise _lib_journal.JournalProtocolError(
            f"cannot converge {event_id}: no effective metadata")
    _rev, status, content_hash, event_json = row
    if status != "active" or event_json is None:
        raise _lib_journal.JournalProtocolError(
            f"cannot converge {event_id}: effective selection is {status!r} "
            "with no retained record")
    record = _lib_journal.decode_line(event_json.encode("utf-8"))
    if (
        record is None
        or record.get("t") != "evt"
        or record.get("id") != event_id
        or not isinstance(record.get("payload"), dict)
    ):
        raise _lib_journal.JournalProtocolError(
            f"cannot converge {event_id}: retained record is not a matching evt")
    if _lib_journal.event_content_hash(record) != content_hash:
        raise _lib_journal.JournalProtocolError(
            f"cannot converge {event_id}: retained record hash mismatch")
    return record


# Effect keys that ride an evt payload but are NOT target-table columns.
_EVT_EFFECT_KEYS = frozenset(
    {"kind", "suppression", "suppression_table", "floor_suppression",
     "hwm_floor", "_pricing", "journal_identity_version"}
)


def _evt_target_columns(conn, evt, spec) -> tuple:
    """Decode one evt payload into `(columns, children)` for its target row —
    the same mapping `_apply_generic_evt` performs, but WITHOUT inserting, so a
    convergence can UPDATE an existing physical row."""
    payload = evt.get("payload") or {}
    cols = {"journal_id": evt["id"]}
    children: dict = {}
    for key, value in payload.items():
        if key in _EVT_EFFECT_KEYS:
            continue
        if key in _BLOCK_CHILD_KEYS:
            children[key] = value or []
            continue
        if key in spec.fk_refs:
            column, ref_table = spec.fk_refs[key]
            # The SAME resolver the fold uses (#825/#832 Task 4.0): a
            # suppressed snapshot converges to 0 exactly as a rebuild folds it,
            # and an unexplained miss raises `UnresolvedFoldReference` rather
            # than handing an UPDATE a None for a NOT NULL column.
            cols[column] = _resolve_fold_ref(conn, evt, column, ref_table, value)
        else:
            cols[key] = value
    acct = cols.get("account_key")
    for column, (ref_table, lookup_col) in spec.derived_fk.items():
        cols[column] = _derived_fk_value(
            conn, ref_table, lookup_col, cols.get(lookup_col), acct)
    return cols, children


CONVERGE_DROPPED = "dropped"
CONVERGE_APPLIED = "converged"
#: Convergence raised rather than returning an outcome. Only `_converge_and_
#: report`'s `finally` produces it, and the exception still propagates.
CONVERGE_RAISED = "raised"

#: §8's stderr tail per outcome. The APPLIED and DROPPED wordings are frozen —
#: `tests/test_meter_rate_change_journal.py` asserts both verbatim.
_CONVERGE_OUTCOME_WORDING: dict = {
    CONVERGE_APPLIED: "converged the row from the journaled event",
    CONVERGE_DROPPED: "the journaled event stands and there was no row to "
                      "converge",
    CONVERGE_RAISED: "convergence failed and the row was left unchanged",
}


#: The suppression families by the axis their exact snapshot list retires
#: (#840, spec section 4.8): a `week_reset`'s and a `weekly_credit_effects`'
#: list retire the WEEKLY axis, a `five_hour_credit`'s the FIVE-HOUR axis.
_SUPPRESSOR_KINDS_BY_AXIS = {
    "weekly": frozenset({"week_reset", "weekly_credit_effects"}),
    "five_hour": frozenset({"five_hour_credit"}),
}

#: The effective, active decisions whose payload names a snapshot id; the
#: membership itself is decided on the decoded payload.
_SUPPRESSOR_CANDIDATES_SQL = (
    "SELECT event_id, event_json FROM journal_effective_events "
    "WHERE status = 'active' AND event_json LIKE ?")


def _suppression_retires(conn, snapshot_id, axis, *, suppressors=None) -> bool:
    """Whether an effective suppression decision retires ``axis`` of the
    snapshot ``snapshot_id`` (#840, spec section 4.8).

    The relation is exact membership: `(suppressor event id and revision,
    snapshot journal id, retired axis)`. A suppressor counts when it is an
    admitted, selected, active decision of a family that retires ``axis``,
    its `suppression` list (on `weekly_usage_snapshots`) names the snapshot's
    retained id (`sa:<observation-id>` or a bootstrap id, never a rowid), and
    its effect applies at the current replay point. The decision's EFFECTIVE
    revision is the one read, so replacing a suppressor updates its
    memberships and tombstoning it removes them, while another active
    suppressor can independently keep the retirement. An old event without a
    suppression list asserts nothing, and no percentage band reconstructs
    one.

    ``suppressors`` is the replay's own set of applied decisions (a
    derivation-completion scratch passes what its retention has applied so
    far, so a future credit's suppression never applies early); ``None``
    reads the live effective metadata, which ingest writes as each decision
    folds and a rebuild writes in the same transaction as its folds, before
    any convergence can run. A rebuild applies the same lists directly in
    those folds."""
    kinds = _SUPPRESSOR_KINDS_BY_AXIS[axis]
    if not isinstance(snapshot_id, str):
        return False
    if suppressors is None:
        records = []
        for _event_id, event_json in conn.execute(
                _SUPPRESSOR_CANDIDATES_SQL,
                ("%" + json.dumps(snapshot_id) + "%",)).fetchall():
            if event_json is None:
                continue
            record = _lib_journal.decode_line(event_json.encode("utf-8"))
            if record is not None:
                records.append(record)
    else:
        records = suppressors
    for record in records:
        if not isinstance(record, dict) or record.get("t") != "evt":
            continue
        payload = record.get("payload") or {}
        if (payload.get("kind") not in kinds
                or payload.get("suppression_table", "weekly_usage_snapshots")
                != "weekly_usage_snapshots"):
            continue
        if snapshot_id in (payload.get("suppression") or ()):
            return True
    return False


def _keep_five_hour_retirement(conn, cols: dict, rowid: int, event_id,
                               *, suppressors=None) -> None:
    """Keep an admitted five-hour retirement through a row convergence
    (#825/#832 spec 4.7 revision 6, fix round K15, review finding K14R-5;
    exact membership since #840).

    A five-hour credit retires an unheld stale replica in place: its
    five-hour percent, reset and window key are NULL while its
    `snapshot_accept` payload still carries them. Converging the row from
    that payload (`emit_model_a`'s live conflict path, a harvest conflict
    or `_rematerialize_scratch_row`) would hand the replica its five-hour
    values back, so live state would differ from a rebuild, which folds the
    event and then the credit. The row is that retired replica when it is
    unheld, all three five-hour columns are NULL while the payload carries a
    five-hour reading, and an effective `five_hour_credit` suppression names
    its snapshot id (`_suppression_retires`). ``cols`` then converges every
    other column, keeping its accepted weekly evidence, and keeps the three
    NULL."""
    if cols.get("five_hour_percent") is None or cols.get(
            "five_hour_window_key") is None:
        return
    row = conn.execute(
        "SELECT five_hour_percent, five_hour_resets_at, five_hour_window_key, "
        "       weekly_observation_held "
        "FROM weekly_usage_snapshots WHERE id = ?", (rowid,)).fetchone()
    if (row is None or row[0] is not None or row[1] is not None
            or row[2] is not None or row[3]):
        return
    if not _suppression_retires(conn, event_id, "five_hour",
                                suppressors=suppressors):
        return
    cols["five_hour_percent"] = None
    cols["five_hour_resets_at"] = None
    cols["five_hour_window_key"] = None


def _keep_weekly_retirement(conn, cols: dict, rowid: int, event_id,
                            *, suppressors=None) -> None:
    """Keep an admitted weekly retirement through a row convergence (#825/#832
    spec 4.7 revision 7, fix round K16b; exact membership since #840), the
    weekly twin of `_keep_five_hour_retirement`.

    A weekly suppression keeps a named row that carries a five-hour reading
    and makes it weekly-held, while its `snapshot_accept` payload still says
    unheld. Converging the row from that payload would hand the retired
    weekly value back as accepted weekly evidence. The row is that converted
    replica when it is weekly-held while the payload is not, carries a
    five-hour reading, and an effective `week_reset` or
    `weekly_credit_effects` suppression names its snapshot id
    (`_suppression_retires`). ``cols`` then converges every other column,
    keeping its valid five-hour data, and keeps the row held. An explicitly
    held payload is converged as it is."""
    if cols.get("weekly_observation_held") not in (None, 0):
        return
    row = conn.execute(
        "SELECT weekly_observation_held, five_hour_percent, "
        "       five_hour_resets_at "
        "FROM weekly_usage_snapshots WHERE id = ?", (rowid,)).fetchone()
    if row is None or not row[0] or row[1] is None or row[2] is None:
        return
    if _suppression_retires(conn, event_id, "weekly",
                            suppressors=suppressors):
        cols["weekly_observation_held"] = 1


def _converge_row_from_effective(conn, event_id, *, table=None, rowid=None,
                                 record=None, suppressors=None) -> str:
    """Bring the live physical row into agreement with the already-journaled
    effective event, and stamp `journal_id` in the SAME operation (#374 §6).

    This is an EXPLICIT row-convergence operation, deliberately NOT a generic
    re-run of an arbitrary fold applier: `_apply_generic_evt` ends in
    `INSERT OR IGNORE`, and effect-bearing appliers cannot safely run out of
    canonical order. `five_hour_block_close` is the strengthened exception:
    its ordinary fold also converges the parent and exact child sets so orphan
    replay freezes an existing projection before raw derivation. Keeping the
    explicit convergence path still avoids invoking destructive effects and
    supports row-targeted conflict repair.

    Effect-bearing families are NOT converged. `event_json` is authoritative row
    *data*, never permission to invoke every applier: `_apply_weekly_credit_
    effects` performs destructive deletes and writes a non-transactional HWM
    projection, and the reset appliers replay suppression deletes. Replaying an
    older effective event at the CURRENT execution point is not equivalent to
    folding it at its canonical journal position. So an effects-only family
    (`spec.table is None`) returns `CONVERGE_DROPPED` and nothing is replayed.

    A family WITH a table but no physical row carrying the event id is also
    `CONVERGE_DROPPED`: convergence updates what exists, it never materialises a
    row (see the `rowid is None` branch).

    ``record`` (#825/#832 fix round E) converges to that evt-shaped record
    instead of the live effective metadata's: a derivation-completion scratch
    replay passes the retained effective decision it holds, and with it
    ``suppressors``, the decisions it has applied so far, against which a
    retired snapshot's exact suppression membership is decided (#840).
    """
    record = (_effective_event_for_convergence(conn, event_id)
              if record is None else record)
    spec = _EVT_SPECS.get((record.get("payload") or {}).get("kind"))
    if spec is None or spec.table is None:
        return CONVERGE_DROPPED
    target = spec.table
    if table is not None and table != target:
        raise JournalError(
            f"convergence target mismatch for {event_id}: {table} != {target}")
    try:
        cols, children = _evt_target_columns(conn, record, spec)
    except UnresolvedFoldReference as exc:
        # The effective event names a row the index cannot resolve and no
        # suppression explains. Converging would write a None into a NOT NULL
        # column and abort every later cycle on the same IntegrityError, so
        # the row is left as it is and the miss is reported (#825/#832 Task
        # 4.0) — the same outcome as a family with nothing to converge.
        _report_unresolved_fold_reference(exc)
        return CONVERGE_DROPPED
    if rowid is None:
        row = conn.execute(
            f"SELECT id FROM {target} WHERE journal_id = ?", (event_id,)
        ).fetchone()
        rowid = int(row[0]) if row is not None else None
    if rowid is None:
        # NOTHING to converge — and materializing a row here would be wrong twice
        # over (#374 review). A row absent because a suppression effect
        # deliberately DELETED it would be resurrected, so the live index and a
        # rebuild would diverge — the very contract convergence exists to hold.
        # And an insert swallowed by a natural-key UNIQUE would leave the
        # follow-up lookup empty and abort the whole cycle on a `JournalError`.
        # Drop and report; the emission was already withheld by the caller.
        print(
            f"[journal] no live row for {event_id} in {target}; "
            "dropped the divergent emission without materializing one",
            file=sys.stderr,
        )
        return CONVERGE_DROPPED
    if target == "weekly_usage_snapshots":
        _keep_five_hour_retirement(conn, cols, int(rowid), event_id,
                                   suppressors=suppressors)
        _keep_weekly_retirement(conn, cols, int(rowid), event_id,
                                suppressors=suppressors)
    assignments = ", ".join(f"{name} = ?" for name in cols)
    conn.execute(
        f"UPDATE {target} SET {assignments} WHERE id = ?",
        (*cols.values(), int(rowid)),
    )
    if spec.applier is _apply_block_close:
        identity = conn.execute(
            "SELECT account_key, five_hour_window_key "
            "FROM five_hour_blocks WHERE id = ?",
            (int(rowid),),
        ).fetchone()
        if identity is None:
            raise JournalError(
                f"convergence target vanished for {event_id}"
            )
        _replace_block_children(
            conn, int(rowid), identity[0], identity[1], children
        )
    if target == "five_hour_block_openings":
        # #956 spec 4.6.3: the opening's second table, like the close's
        # children above.
        _converge_opened_block(conn, int(rowid))
    return CONVERGE_APPLIED


def _validate_excluded_derived_fks(conn, spec, row) -> None:
    """Validate every column the harvest EXCLUDES from the evt, before the
    duplicate path stamps the row (#374 §6 / acceptance 8).

    Byte identity of the emitted event proves the JOURNALED columns match. It
    proves nothing about the excluded ones: `_build_harvest_evt` omits
    `journal_id`, physical ids and derived-FK columns, and
    `five_hour_milestones.block_id` is deliberately derived rather than
    journaled — so a milestone pointing at the WRONG block can emit an otherwise
    byte-identical event. The canonical logical dump also excludes `block_id`
    and would not catch it.

    An unresolvable reference is NOT an error on its own. `_derived_fk_value`
    returns 0 as the "no such parent" sentinel and the fold appliers store that
    same 0, so a legitimately parentless row — e.g. a `five_hour_milestones` row
    whose `five_hour_blocks` replica the 5h-credit stale-replica DELETE removed —
    carries `actual == expected == 0` and is in agreement. Raising on that shape
    escaped `_harvest`, rolled the cycle back, left the row unstamped and made
    every later cycle repeat it (#374 review). ONLY disagreement is fatal."""
    if not spec.derived_fk:
        return
    keys = set(row.keys())
    account_key = row["account_key"] if "account_key" in keys else None
    for column, (ref_table, lookup_col) in spec.derived_fk.items():
        expected = _derived_fk_value(
            conn, ref_table, lookup_col, row[lookup_col], account_key)
        actual = row[column]
        if int(actual) != expected:
            raise JournalError(
                f"harvest {spec.kind}: derived FK {column}={actual!r} does not "
                f"resolve to {ref_table}.{lookup_col}={row[lookup_col]!r} "
                f"(re-derived {expected})")


def _full_effective_selection(hw, accumulators=None):
    records = []
    evidence = []
    evidence_owners = []
    coordinates = {}
    prior_high_water = None
    # #825/#832: admission is applied after the pass and before selection.
    pass_boundary = _PassBoundary()
    record_coordinates = []
    if hw is not None:
        for segment, offset, raw in _read_range(None, hw):
            record = _lib_journal.decode_line(raw)
            if record is not None:
                pass_boundary.observe(record)
                record_coordinates.append((segment, offset))
                _capture_protocol_prefix_evidence(
                    record,
                    prior_high_water,
                    evidence,
                )
                if len(evidence) > len(evidence_owners):
                    evidence_owners.append(len(records))
                # Only correction records can establish a completed-to-tainted
                # transition. Keep their exact sequence coordinates without
                # adding one tuple for every observation in a full fallback.
                if record.get("t") in {"correction", "correction_batch"}:
                    coordinates[len(records)] = (
                        segment, offset + len(raw) + 1)
                records.append(record)
            prior_high_water = (segment, offset + len(raw) + 1)
    _apply_pass_admission(records, record_coordinates,
                          pass_boundary.resolve(hw))
    evidence = _admitted_prefix_evidence(evidence, evidence_owners, records)
    cutover_claude = resolve_cutover_claude_account()
    for record in records:
        if record is not None:
            _normalize_legacy_account_stamp(record, cutover_claude)
    selected = _lib_journal.resolve_effective_events(
        records,
        protocol_prefix_evidence=evidence,
        accumulators=accumulators,
    )
    if accumulators is not None:
        accumulators["coordinates"] = coordinates
    return selected


def _selector_generation_matches(conn, state) -> bool:
    """Whether ``state`` names the generation this connection is reading.

    `stats_publication_stamp` carries no counter, so this is an IDENTITY
    comparison rather than an ordering one, and the stamp is re-read on a FRESH
    read-only connection: `conn` may be sitting on a superseded generation
    precisely because in-place publication keeps an open reader alive on the one
    it started with, which is the case this check exists to catch.

    Absent, duplicated, unreadable or mismatched all answer False, which is the
    fall-back-to-full-selection direction (spec §3.4). A stamp read from a
    destination at any other epoch also answers False, for the same reason
    `read_publication_stamp` returns None there.
    """
    if state.generation_record_path is None or (
        state.generation_stamped_at_utc is None
    ):
        return False
    try:
        row = conn.execute(
            "SELECT file FROM pragma_database_list WHERE name = 'main'"
        ).fetchone()
    except sqlite3.Error:
        return False
    path = None if row is None else row[0]
    if not path:
        return False
    try:
        probe = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            epoch = int(probe.execute("PRAGMA user_version").fetchone()[0])
            if epoch != _cctally_core.STATS_INDEX_EPOCH:
                return False
            rows = probe.execute(
                "SELECT record_path, stamped_at_utc FROM stats_publication_stamp"
            ).fetchall()
        finally:
            probe.close()
    except BaseException:
        return False
    if len(rows) != 1:
        return False
    return (str(rows[0][0]), str(rows[0][1])) == (
        state.generation_record_path,
        state.generation_stamped_at_utc,
    )


def _cutover_for_selection(seen: bool, account_key, hw):
    """The cutover account a selection over this prefix must normalize with.

    When durable state SAW the op, the recorded value is exact and no scan
    happens — which is what removes `resolve_cutover_claude_account()`'s
    whole-journal traversal from the live path (spec §3.6). When it did not, the
    answer is `_resolve_cutover_for_rebuild`'s, so the live path and a rebuild
    pinned at the same high-water cannot disagree; on the live path the pinned
    high-water IS the current one, so that call returns immediately without
    opening a segment.
    """
    if seen:
        return (
            account_key if account_key is not None
            else _lib_accounts.UNATTRIBUTED
        )
    return _resolve_cutover_for_rebuild(_CUTOVER_UNSEEN, hw, list_segments())


def _causal_offset_of(sequence, coordinates):
    """The journal coordinate of the record at ``sequence``, or None.

    A separate function so the fail-closed path has something to exercise. The
    coordinate is MANDATORY: substituting the pinned high-water is unsafe,
    because it is `st_size`, `_iter_segment_lines` omits an incomplete trailing
    line, and `_repair_torn_tail` can truncate below it — so a cursor written
    there can sit beyond unread data (spec §3.7).
    """
    return coordinates.get(sequence)


def _prefix_position(coordinate):
    """A comparable position for a journal prefix; None is the very start.

    Ordered through `segment_sort_key`, because bootstrap segments sort before
    observation segments and a plain string comparison would get the order
    wrong across that boundary.
    """
    if not coordinate or coordinate[0] is None or coordinate[1] is None:
        return None
    return (_lib_journal.segment_sort_key(coordinate[0]), int(coordinate[1]))


def _coordinate_covers(covered, target) -> bool:
    """Whether ``covered`` reaches at least as far as ``target``."""
    left = _prefix_position(covered)
    right = _prefix_position(target)
    if left is None or right is None:
        return False
    return left >= right


#: The most journal bytes one live tick may re-fold to realign a durable
#: selector prefix that fell behind the caller's cursor.
#:
#: The gap is normally one tick wide and closes on that tick, because the common
#: transient — a `database is locked` swallowed by `_selector_generation_matches`
#: — is decided BEFORE the gap read and the next successful tick writes the
#: realigned prefix. One refusal is not the shape this cap exists for.
#:
#: The shape it exists for is any refusal that repeats. A completed-to-tainted
#: batch now signals from both the incremental and full-selection paths (#510),
#: but other conservative full-selection fallbacks can still leave durable
#: selector coverage behind the applied cursor. Every later tick would then
#: re-read and re-decode a monotonically growing range, which is the whole-prefix
#: read spec §3.3 exists to prevent under another name.
#:
#: Past the cap the tick degrades to full selection like every other degraded
#: case, and `_observe_selector_desynchronization` reports the gap and this cap
#: in the structured rebuild record, so the state is observable rather than
#: silent. Four mebibytes is roughly 4,600 records at the maintainer's measured
#: mean journal line length; a genuine one-tick gap is a handful.
_GAP_REFOLD_BYTE_CAP = 4 * 1024 * 1024


def _selector_gap_bytes(durable, cursor) -> "int | None":
    """Journal bytes in ``[durable, cursor)``, from `stat` alone.

    Mirrors `_iter_range_with_segments`' bounds arithmetic without opening a
    single segment, which is what lets the cap refuse BEFORE the read it caps.

    Returns `None` when the distance cannot be determined — an unreadable
    segment, or a cursor naming a segment the journal no longer lists. The
    caller treats that as over the cap, which is the fall-back direction.
    """
    if cursor is None or cursor[0] is None or cursor[1] is None:
        return None
    segments = list_segments()
    if cursor[0] not in segments:
        return None
    end_idx = segments.index(cursor[0])
    if (
        durable is None
        or durable[0] is None
        or durable[1] is None
        or durable[0] not in segments
    ):
        start_idx, start_off = 0, 0
    else:
        start_idx, start_off = segments.index(durable[0]), int(durable[1])
    total = 0
    for idx in range(start_idx, end_idx + 1):
        lo = start_off if idx == start_idx else 0
        if idx == end_idx:
            hi = int(cursor[1])
        else:
            try:
                hi = os.path.getsize(_cctally_core.JOURNAL_DIR / segments[idx])
            except OSError:
                return None
        if hi > lo:
            total += hi - lo
    return total


def _selector_gap_entries(durable, cursor, boundary=None):
    """Decoded records in ``[durable, cursor)`` with each one's end offset.

    This is non-empty only after a tick that could not validate the durable
    generation. `_write_cursor` runs whether or not a selector delta was
    written, so such a tick advances `journal_cursor` and leaves
    `journal_selector_state` where the last rebuild put it — and nothing on the
    live path ever rewrites that table, so an EQUALITY comparison between the
    two could never hold again and F20 stayed off until a full rebuild.

    Re-folding the gap is what brings them back together. It is correct because
    the selector fold is independent of application, so folding records the
    cycle already applied changes only the selector's own accumulators, and the
    read is bounded by the gap rather than by the whole prefix.
    """
    entries = []
    start = None if _prefix_position(durable) is None else (
        durable[0], int(durable[1]))
    for segment, offset, raw in iter_range(start, cursor):
        record = _lib_journal.decode_line(raw)
        if record is None:
            # A malformed line consumes no sequence number, exactly as the
            # cycle's own read loop and `decoded_entry_count` treat it.
            continue
        if not _is_admitted(record, segment, offset, boundary):
            # #825/#832: excluded, but it still consumes its sequence number.
            record = None
        entries.append((record, segment, offset + len(raw) + 1))
    return entries


def _normalized_for_selection(records, cutover_claude):
    """Copies of ``records`` with the legacy account stamp applied.

    COPIES, because `_normalize_legacy_account_stamp` mutates in place and these
    same dicts are what the cycle's pipeline folds; injecting a stamp into them
    would change what step 4b sees. The payload is copied too, since the evt/op
    branch writes into it.
    """
    copies = []
    for record in records:
        if not isinstance(record, dict):
            copies.append(record)
            continue
        copy = dict(record)
        payload = record.get("payload")
        if isinstance(payload, dict):
            copy["payload"] = dict(payload)
        _normalize_legacy_account_stamp(copy, cutover_claude)
        copies.append(copy)
    return copies


def _incremental_selection(conn, records, entries, cursor, covered,
                           boundary=None):
    """Continue the durable fold over one cycle's delta, or return None.

    ``entries`` is positionally parallel to ``records``: each element is the
    ``(segment, end offset)`` of the record that consumed one sequence number.
    The map from ABSOLUTE sequence to coordinate is built HERE rather than by the
    caller, because a durable prefix behind the cursor prepends its unfolded gap
    and shifts every delta record's number.

    None means every degraded case: absent or unreadable selector state, a
    `selector_version` mismatch, a durable prefix AHEAD of the caller's cursor, a
    gap wider than `_GAP_REFOLD_BYTE_CAP`, a generation identity that does not
    match a freshly read publication stamp, a generation that moved while the
    gap was being read, a cutover operation the durable prefix has not folded,
    and anything the pure kernel refuses. Every one of them takes the existing
    full-prefix path unchanged.

    Read order is load-bearing. The three cheap checks are decided from ONE row
    and run BEFORE any row group is materialized, a delta the fold does not
    consume reads no group at all, and a delta that does is scoped to the
    batches and event ids it names. This function is on `cmd_record_usage`'s
    path, which runs on every Claude Code status-line tick, and an unscoped read
    materializes 34,644 effective rows and 64,248 batch-record rows on a
    production journal.

    There are TWO read snapshots rather than one, and the gap re-fold sits
    between them deliberately: it is arbitrary journal file I/O, and holding a
    stats.db read snapshot open across it would keep a rollback-journal SHARED
    lock for the whole read and unnecessarily delay a writer. The second
    snapshot re-reads the one state row and refuses on any difference, which is
    what keeps the row groups and the state row from coming out of two
    generations.

    That re-read covers in-place publication and any live delta writer, because
    both mutate the state row this connection can see. It does NOT cover
    PHYSICAL replacement: an `os.replace` between the two blocks leaves this
    connection on the unlinked old inode, whose state row and row groups are
    mutually consistent but stale. Physical replacement is excluded by the ingest
    lock the caller already holds, not by this check.
    """
    _ks = _lib_selector_state
    with _deferred_read(conn):
        state = _read_selector_state(conn)
        if state is None:
            return None
        if state.selector_version != _ks.SELECTOR_VERSION:
            return None
        durable = (state.covered_segment, state.covered_offset)
        durable_at = _prefix_position(durable)
        cursor_at = _prefix_position(cursor)
        if durable_at is not None and (
            cursor_at is None or durable_at > cursor_at
        ):
            # The durable prefix has folded records the caller has not applied,
            # so numbering the delta from `next_sequence` would leave a hole the
            # size of the overlap. The other direction is recoverable and is
            # recovered below.
            return None
        if not _selector_generation_matches(conn, state):
            return None

    if durable_at == cursor_at:
        gap = ()
    else:
        gap_bytes = _selector_gap_bytes(durable, cursor)
        if gap_bytes is None or gap_bytes > _GAP_REFOLD_BYTE_CAP:
            # Bounded rather than unbounded: a refusal that repeats leaves the
            # durable prefix behind forever, and an uncapped re-fold would grow
            # the per-tick read without limit. See `_GAP_REFOLD_BYTE_CAP`.
            return None
        gap = _selector_gap_entries(durable, cursor, boundary)

    stream = [item[0] for item in gap] + list(records)
    coordinates = {}
    for index, item in enumerate(gap):
        coordinates[state.next_sequence + index] = (item[1], item[2])
    for index, coordinate in enumerate(entries or ()):
        coordinates[state.next_sequence + len(gap) + index] = coordinate

    for record in stream:
        if isinstance(record, dict) and record.get("id") == CUTOVER_OP_ID:
            if not state.cutover_seen:
                # A cutover the durable prefix has not folded re-normalizes
                # every legacy Claude line in that prefix, which changes those
                # events' `content_hash` and `event_json`. The durable winners
                # were folded WITHOUT it, and this path normalizes only the
                # delta, so carrying them forward would diverge from a full
                # pass. Falling back is provably equivalent to one.
                return None
            break

    if not any(
        isinstance(record, dict)
        and (
            record.get("t") in _ks.FOLD_RECORD_TYPES
            or (
                record.get("t") == "op"
                and isinstance(record.get("payload"), dict)
                and record["payload"].get("kind")
                in _lib_journal.PROTOCOL_RESOLUTION_KINDS
            )
        )
        for record in stream
    ):
        # Nothing here changes the fold, so only the counters move — and the
        # four row groups are not read at all. `advance_counter` returns them
        # by reference, so an empty placeholder makes the delta writer skip
        # every group by identity, exactly as a full read would have.
        placeholder = _ks.SelectorRows(state=state)
        return {
            "before": placeholder,
            "after": _ks.advance_counter(
                placeholder,
                consumed=state.next_sequence + len(stream),
                covered=covered,
            ),
            "transitions": [],
            "coordinates": coordinates,
        }

    batch_ids = _ks.delta_batch_scope(stream)
    with _deferred_read(conn):
        if _read_selector_state(conn) != state:
            return None
        batches = _read_selector_batch_rows(conn, batch_ids)
        batch_records = _read_selector_batch_record_rows(conn, batch_ids)
        effective = _read_selector_effective_rows(
            conn, _ks.delta_event_scope(stream, batch_records))
        violations = _read_selector_violation_rows(conn, batch_ids)
        # No coordinate widening beyond `batch_ids`, and the reason is a
        # reachability argument rather than an economy. `_preflight_live_events`
        # consults a batch row only for a winner whose four-tuple DIFFERS from
        # `journal_effective_events`. `_read_selector_effective_rows` reads that
        # same table, so a winner the merge passed through compares equal and is
        # skipped; and a winner the merge re-decided took a correction candidate
        # from a batch the delta named, so its batch row is already in `batches`.
        # A read over `{winner batches} - batch_ids` therefore returned rows the
        # caller could not reach, on every tick that named any correction batch.
    rows = _ks.SelectorRows(
        state=state,
        batches=batches,
        batch_records=batch_records,
        effective=effective,
        violations=violations,
    )

    cutover_claude = _cutover_for_selection(
        state.cutover_seen, state.cutover_account_key, covered)

    lineage: dict = {"owner_of": lineage_owner}
    try:
        merged, transitions = _ks.merge_delta(
            rows,
            _normalized_for_selection(stream, cutover_claude),
            next_sequence=state.next_sequence,
            coordinates=coordinates,
            covered=covered,
            lineage=lineage,
        )
    except _ks.IncrementalSelectionUnavailable:
        return None
    # #1015 spec 5.1: each newly completed batch at the commit coordinate its
    # persisted selector row carries.
    commits = {
        row.batch_id: (
            None if row.earliest_commit_segment is None
            else (row.earliest_commit_segment, int(row.earliest_commit_offset)))
        for row in merged.batches
    }
    return {
        "before": rows,
        "after": merged,
        "transitions": transitions,
        "coordinates": coordinates,
        "lineage": [
            (batch_id, commits.get(batch_id), footprint)
            for batch_id, footprint in lineage.get("footprints", {}).items()
        ],
    }


def _raise_taint_transition(transition, coordinates) -> None:
    """Turn one completed-to-tainted transition into its recovery signal."""
    coordinate = _causal_offset_of(transition.causal_sequence, coordinates)
    if coordinate is None:
        raise JournalError(
            f"correction batch {transition.batch_id} moved completed -> "
            "tainted but its causal offset could not be resolved; refusing to "
            "substitute the pinned high-water"
        )
    raise CorrectionRebuildRequired(
        f"completed correction batch {transition.batch_id} was tainted by a "
        "later record and requires a stats index rebuild through it",
        batch_id=transition.batch_id,
        high_water=coordinate,
        recovery_eligible=True,
        kind=CORRECTION_KIND_COMPLETED_TO_TAINTED,
    )


def _full_taint_transition(conn, selection, accumulators):
    """Find a stored corrected batch withdrawn by a full selection (#510)."""
    stored_batches = {
        row[0] for row in conn.execute(
            "SELECT DISTINCT batch_id FROM journal_effective_events "
            "WHERE batch_id IS NOT NULL"
        )
    }
    stale_batches = stored_batches - set(selection.completed_batches)
    if not stale_batches:
        return None

    fold = accumulators["fold"]
    transitions = []
    for batch_id, _kind, fingerprint in fold.violations:
        if batch_id not in stale_batches:
            continue
        causal = fold.violation_available_after.get(fingerprint)
        if causal is not None:
            transitions.append(
                _lib_selector_state.TaintTransition(
                    batch_id=batch_id,
                    causal_sequence=causal,
                )
            )
    if not transitions:
        raise JournalError(
            "a previously completed correction batch is no longer effective "
            "but its causal taint record could not be resolved"
        )
    return min(
        transitions,
        key=lambda item: (item.causal_sequence, item.batch_id),
    )


def _correction_commit_high_water(batch_id, hw=None):
    """Return the exact end offset of one completed-batch commit marker.

    The batch was already structurally validated either by the full effective
    selector or by the live metadata row that names it. The earliest matching
    commit is the narrowest complete prefix and remains stable even when later
    journal bytes or crash-replayed duplicate markers exist.

    Streams rather than materializing (#496 S4): the previous form built the
    whole prefix through `_read_range` before its first-match return, so a
    marker in the first segment still paid for every later one.
    """
    if not batch_id:
        return None
    if hw is None:
        hw = journal_high_water()
    if hw is None:
        return None
    # #825/#832: `batch_id` comes from an admission-filtered selection, so the
    # first matching marker is the batch's own (a later stamped marker can
    # only duplicate it).
    for segment, offset, raw in iter_range(None, hw):
        record = _lib_journal.decode_line(raw)
        if (
            record is not None
            and record.get("t") == "correction_batch"
            and record.get("phase") == "commit"
            and record.get("id") == batch_id
        ):
            return (segment, offset + len(raw) + 1)
    return None


def _has_correction_records(records) -> bool:
    return any(
        isinstance(record, dict) and record.get("t") in {"correction", "correction_batch"}
        or (
            isinstance(record, dict)
            and record.get("t") == "op"
            and isinstance(record.get("payload"), dict)
            and record["payload"].get("kind")
            in _lib_journal.PROTOCOL_RESOLUTION_KINDS
        )
        for record in records
    )


def _preflight_live_events(
    conn, records, hw, conflicts=None, protocol_scan=None,
    selector=None, cursor=None, entries=None, boundary=None,
):
    """Validate unread evt/correction records before the stats transaction.

    A READER (#374 §6): the evt records it inspects are already durably in the
    journal, so same-revision divergence must NOT raise here — that raise wedged
    every cycle over an already-poisoned journal, exactly like the rebuild. The
    divergent evt is DROPPED from the apply set, the prior effective event
    stands, and the group is appended to `conflicts` when a sink is supplied.
    `CorrectionRebuildRequired` stays fatal.

    `selector` is an out-dict (#496 S5b §3.3). When supplied and the durable
    generation validates, it receives the merged selector rows so the caller can
    advance them inside its own transaction — the delta and the cursor it
    describes then commit together. When the generation does not validate the
    dict is left empty and durable state stays where the last rebuild put it,
    which is the conservative direction: `stats_index_matches_journal_prefix`
    then answers False and its one caller rebuilds.

    `cursor` is the caller's applied journal cursor. The durable covered prefix
    must not be ahead of it; a prefix BEHIND it is re-folded from the journal
    over exactly that gap. `entries` is positionally parallel to `records` and
    carries each record's `(segment, end offset)`, from which the incremental
    step derives the absolute-sequence coordinate map.
    """
    event_records = [
        record for record in records
        if isinstance(record, dict) and record.get("t") == "evt"
    ]
    selected_new = _lib_journal.resolve_effective_events(event_records)
    if conflicts is not None:
        conflicts.extend(selected_new.conflicts)
    to_apply = []
    for evt in selected_new.active:
        selected = selected_new.by_id[evt["id"]]
        prior = _metadata_row(conn, selected.event_id)
        if prior is None:
            to_apply.append(evt)
            continue
        prior_rev, prior_status, prior_hash, prior_batch = prior
        if int(prior_rev) == selected.rev:
            if prior_status != selected.status or prior_hash != selected.content_hash:
                if _legacy_qaa_can_advance(conn, selected):
                    to_apply.append(evt)
                    continue
                if conflicts is not None:
                    conflicts.append(
                        _lib_journal.EventConflict(
                            event_id=selected.event_id,
                            rev=selected.rev,
                            content_hashes=tuple(
                                sorted({prior_hash, selected.content_hash})),
                            selected_hash=prior_hash,
                        )
                    )
                print(
                    f"[journal] quarantined a divergent journal event for "
                    f"{selected.event_id} rev {selected.rev}; the prior "
                    "effective event stands",
                    file=sys.stderr,
                )
                continue
            continue
        raise CorrectionRebuildRequired(
            f"event {selected.event_id} rev {selected.rev} conflicts with "
            f"effective rev {prior_rev} from {prior_batch or 'base journal'}",
            batch_id=prior_batch,
            event_id=selected.event_id,
            high_water=_correction_commit_high_water(prior_batch, hw),
            expected_metadata=(
                int(prior_rev),
                prior_status,
                prior_hash,
                prior_batch,
            ),
        )

    has_corrections = _has_correction_records(records)
    incremental = None
    if selector is not None or has_corrections:
        incremental = _incremental_selection(
            conn, records, entries, cursor, hw, boundary=boundary)
    if selector is not None and incremental is not None:
        selector["before"] = incremental["before"]
        selector["after"] = incremental["after"]
        selector["lineage"] = incremental.get("lineage") or []

    if incremental is not None:
        # The incremental path already knows every batch's verdict, so the
        # whole-prefix read is not performed at all. `protocol_scan` stays unset
        # deliberately: the merged violation rows are advanced by the selector
        # delta the caller writes, and running `_write_protocol_violations` on
        # top of that would replace them with a set derived from a scan that did
        # not happen.
        #
        # This runs even when the DELTA carries no correction record, because a
        # re-folded gap can: the merged rows are about to be written into
        # `journal_effective_events`, and installing a corrected winner without
        # the rebuild the correction demands is exactly what the loop refuses.
        # Both loops are bounded by the delta's own scope, so the added work on
        # an ordinary tick is zero rows.
        for transition in incremental["transitions"]:
            _raise_taint_transition(transition, incremental["coordinates"])
        batches = {row.batch_id: row for row in incremental["after"].batches}
        for row in incremental["after"].effective:
            if row.batch_id is None:
                continue
            prior = _metadata_row(conn, row.event_id)
            if prior is not None and (
                int(prior[0]), prior[1], prior[2], prior[3]
            ) == (row.rev, row.status, row.content_hash, row.batch_id):
                continue
            batch = batches.get(row.batch_id)
            commit = None
            if batch is not None and batch.earliest_commit_segment is not None:
                # The durable coordinate, which is what removes
                # `_correction_commit_high_water`'s traversal from this path.
                commit = (
                    batch.earliest_commit_segment,
                    int(batch.earliest_commit_offset),
                )
            if commit is None:
                # A whole-prefix stream, and a correctness fallback rather than
                # a fast path: acceptance criteria 6 and 17 ("no whole-journal
                # read on the interactive ingest path") do NOT hold here.
                #
                # It is reached only when no durable batch row carries an
                # `earliest_commit_*` for this winner, which `marker_coordinates`
                # and `_carry_coordinates` normally prevent. It is NOT reached
                # for a winner the delta merely passed through: `_metadata_row`
                # and `_read_selector_effective_rows` read the same table, so a
                # passed-through winner compares equal to its stored metadata
                # above and is skipped before ever arriving here. A winner the
                # delta RE-DECIDED names a batch the delta itself carried, whose
                # row this pass is about to write.
                commit = _correction_commit_high_water(row.batch_id, hw)
            raise CorrectionRebuildRequired(
                f"completed correction batch {row.batch_id} requires "
                "stats index rebuild",
                batch_id=row.batch_id,
                event_id=row.event_id,
                high_water=commit,
                expected_metadata=(
                    row.rev, row.status, row.content_hash, row.batch_id),
                recovery_eligible=True,
                kind=CORRECTION_KIND_NEWLY_COMPLETED,
            )
        return to_apply

    if not has_corrections:
        return to_apply

    accumulators: dict = {}
    full = _full_effective_selection(hw, accumulators)
    if protocol_scan is not None:
        protocol_scan["scanned"] = True
        # The KERNEL's rows, not a second derivation: the rebuild writes these
        # exact rows, and a fallback that wrote a different shape left the index
        # unable to match its own journal prefix afterwards.
        protocol_scan["rows"] = _lib_selector_state.violation_rows(
            full, accumulators["fold"])
    for selected in full.by_id.values():
        if selected.batch_id is None:
            continue
        prior = _metadata_row(conn, selected.event_id)
        if prior is not None:
            prior_tuple = (int(prior[0]), prior[1], prior[2], prior[3])
            selected_tuple = (
                selected.rev,
                selected.status,
                selected.content_hash,
                selected.batch_id,
            )
            if prior_tuple == selected_tuple:
                continue
        raise CorrectionRebuildRequired(
            f"completed correction batch {selected.batch_id} requires "
            "stats index rebuild",
            batch_id=selected.batch_id,
            event_id=selected.event_id,
            high_water=_correction_commit_high_water(selected.batch_id, hw),
            expected_metadata=(
                selected.rev,
                selected.status,
                selected.content_hash,
                selected.batch_id,
            ),
            recovery_eligible=True,
            kind=CORRECTION_KIND_NEWLY_COMPLETED,
        )
    transition = _full_taint_transition(conn, full, accumulators)
    if transition is not None:
        _raise_taint_transition(transition, accumulators["coordinates"])
    if selector is not None:
        # #1015 spec 5.1: the full fallback writes no selector rows, but every
        # batch it found completed (and whose winners are already the
        # index's) still gets its lineage facts in the cycle transaction.
        fold = accumulators["fold"]
        full_coordinates = accumulators["coordinates"]
        selector["lineage"] = _batch_lineage_entries(
            fold, sorted(fold.completed),
            lambda batch_id: full_coordinates.get(
                fold.markers[batch_id]["commit"][3]))
    return to_apply


# --------------------------------------------------------------------------
# the cycle (spec §5.2, revision 3)
# --------------------------------------------------------------------------

def _defer_derivation_before_owed_outputs(decoded, stop, proof) -> int:
    """The prefix a cache-leg prefix stop at ``stop`` may consume when the
    index's derivation ``proof`` owes outputs past it (fix round J3, Codex
    cycle 3 verification P1-1).

    Completion that runs out of rounds publishes through its proven input
    endpoint and keeps the proof's output end, so the decisions its last
    round journaled for inputs at or before the cursor lie past it, possibly
    behind a residual input another process appended meanwhile. Ordinary
    ingest applies those owed decisions in its event preflight before the
    pipeline derives anything, which holds only while the cycle consumes
    through them. A prefix stop that ends the cycle before the output end
    leaves some of them unread, so an input the cycle still consumed would be
    derived against a state uninterrupted ingest never had (a residual 20%
    credited against 60% instead of the owed 70%). The cycle therefore stops
    at its first input record instead: the evts before it are applied as
    usual, and every input waits for the cycle that reads through the output
    end. The stop only moves earlier, so the cache leg — which committed
    nothing — and the scalar cursor, selector and proof rules are unchanged;
    a proof with nothing owed past the stop leaves it where it was."""
    if proof is None or proof.output_end is None:
        return stop
    _rec, stop_seg, stop_off = decoded[stop]
    if journal_coordinate_key(proof.output_end) <= journal_coordinate_key(
            (stop_seg, stop_off)):
        return stop
    for index in range(stop):
        record = decoded[index][0]
        if isinstance(record, dict) and record.get("t") in ("obs", "op"):
            return index
    return stop


def _run_cycle(conn: sqlite3.Connection, *, reconcile_config=None,
               codex_apply=None, post_commit=None,
               meter_rate_change=None) -> IngestResult:
    import _cctally_store
    # Step 1: HW snapshot (leaf lock, µs). Lines appended after this — by other
    # processes OR by this cycle's own evt emission — are past HW and belong to
    # the next cycle (§5.2.1, closes the skipped-append race). #946: the SAFE
    # high water, the end of the last complete line under the same hold.
    hw = journal_safe_high_water()
    # An empty journal (no segments yet) has nothing to consume. Normally that is
    # a no-op cycle — BUT a LIVE-only entry that appends no journal line of its
    # own must still run even on a still-empty journal: the Design-C budget-config
    # reconcile (§5.3, 6f) AND the Codex `codex_apply` leg (Task 7 — the quota
    # projection re-materializer + on-demand codex budget/projected firings; a
    # user may run `cctally budget` or a Codex hook-tick before any Claude usage
    # is recorded). In that case fall through with an empty batch and no cursor to
    # advance — any harvested budget evt lands in the freshly-created first
    # segment past the (absent) HW and replays idempotently on the next cycle.
    decoded: list = []  # (record, segment, offset)
    # End offset per decoded entry, positionally parallel to `decoded`. Kept
    # separate rather than widened into those tuples because `QUOTA_APPLIER`
    # consumes them by shape (#496 S5b): the selector needs each record's end
    # coordinate, and re-encoding a record to recover its length would only be
    # right for lines this binary wrote.
    end_offsets: list = []
    malformed = 0
    cursor = None
    cursor_target = None
    # The cache flock a cache-leg prefix stop lost to (cycle-4 CD2-007).
    cache_block = None
    if hw is None:
        if (reconcile_config is None and codex_apply is None
                and meter_rate_change is None):
            return IngestResult(ran=True, consumed=0, malformed=0,
                                events_emitted=0, alerts=[])
    else:
        hw_seg, hw_size = hw

        # Step 2: read cursor -> HW in canonical order; decode, counting
        # malformed. Keep each record's (segment, offset) so the cache leg can
        # truncate the cursor on a prefix-stop. #825/#832 spec 6: the cursor is
        # read on a snapshot proven current (epoch + protocol marker), so a
        # supplied or retained connection cannot plan from an index a
        # previous-release process republished.
        with _cctally_store.current_stats_snapshot(conn):
            stored_cursor = _read_cursor(conn)
            # Fix round J3 (Codex cycle 3 verification P1-1): read in the
            # same snapshot as the cursor, so the owed-output check below
            # judges the proof this cursor was published with.
            stored_proof = _read_derivation_state(conn)
        # #946 endpoint check: a stored cursor off a line boundary resumes
        # from the boundary before it (see `_cursor_line_boundary`).
        cursor = _cursor_line_boundary(stored_cursor, hw)
        for seg, off, raw in _read_range(cursor, hw):
            rec = _lib_journal.decode_line(raw)
            if rec is None:
                malformed += 1
                continue
            decoded.append((rec, seg, off))
            end_offsets.append(off + len(raw) + 1)

        # Step 3: cache leg (Codex quota) BEFORE the stats txn (lock-order law).
        # QUOTA_APPLIER attempts the global-then-Codex cache flock NB upsert; on
        # a busy flock it returns a prefix-stop index — the cycle processes
        # decoded[:stop], sets the cursor to decoded[stop]'s offset, and retries
        # the remainder next cycle (§5.2 step 3; prefix consumption keeps the
        # scalar cursor sound).
        #
        # #946 (spec 4.7 revision 2): `hw` is the SAFE endpoint of the pinned
        # prefix (`journal_safe_high_water`), so the target is the end of the
        # last complete line this pass actually traversed, never the raw size.
        # A torn suffix stays unconsumed until an append repairs it and a
        # later cycle reads the record written there; the Codex coverage claim
        # and `appliedThrough` inherit the same endpoint, so neither bridges
        # the skipped bytes.
        cursor_target = (hw_seg, hw_size)
        if QUOTA_APPLIER is not None:
            # The cycle's own range, so the leg can advance the #496 S5b
            # coverage certificate over a batch it can prove contiguous. A
            # prefix-stop advances nothing, because the leg then committed
            # neither family and `cursor_target` moves to the stop coordinate.
            # `decoded_end` is the last DECODED record's end coordinate, which
            # bounds the covered claim below the raw cursor target whenever the
            # traversal stopped short of it — a torn or malformed trailing line.
            _CACHE_LEG_BLOCK.set(None)
            stop = QUOTA_APPLIER(
                decoded, cursor=cursor, covered_to=cursor_target,
                decoded_end=(
                    None if not decoded
                    else (decoded[-1][1], end_offsets[-1])))
            if stop is not None:
                cache_block = _CACHE_LEG_BLOCK.get()
                stop = _defer_derivation_before_owed_outputs(
                    decoded, stop, stored_proof)
                _rec, stop_seg, stop_off = decoded[stop]
                cursor_target = (stop_seg, stop_off)
                decoded = decoded[:stop]
                end_offsets = end_offsets[:stop]

    # #825/#832 admission point A (spec 5.3): BEFORE any interpretation —
    # the pipeline, legacy account normalization, last-seen, correction
    # selection. The Codex cache leg above consumes only Codex-only families,
    # which the predicate always admits. An excluded record keeps its slot as a
    # `None` placeholder, so the cursor, `end_offsets` and every selector
    # sequence number advance across it exactly as a rebuild numbers it.
    boundary = (_ingest_admission_boundary(conn, decoded, cursor)
                if hw is not None else None)
    # #825/#832 spec 5.6: the outcome-quarantine fold needs each excluded
    # record itself (a trigger at its coordinate whose readings widen the
    # every-account envelope), so collect them beside the notification.
    excluded_records: dict = {}

    def _on_excluded(record, coord):
        excluded_records[(coord.segment, coord.offset)] = record
        _notify_excluded(record, coord)

    decoded, excluded = admit_records(
        decoded, boundary, on_excluded=_on_excluded)
    records = [r for (r, _s, _o) in decoded]
    batch = [r for r in records
             if r is not None and r.get("t") in ("obs", "op")]
    # #374: the preflight reader quarantines same-revision divergence instead of
    # raising; the groups it drops are counted on the cycle summary.
    preflight_conflicts: list = []
    protocol_scan: dict = {}
    # #496 S5b §3.3: the delta's own sequence numbering starts where the durable
    # prefix stopped, and every decoded entry consumes one number — the same
    # numbering the rebuild produces by appending a placeholder for each valid
    # non-retained record. `_incremental_selection` owns that arithmetic: it
    # rejects a durable prefix AHEAD of `cursor`, and re-folds the gap when the
    # prefix is behind it, so an absent or stale state cannot make these numbers
    # mean something else.
    selector_state: dict = {}
    selector_entries = [
        (segment, end_offsets[index])
        for index, (_rec, segment, _off) in enumerate(decoded)
    ]
    journal_evts = _preflight_live_events(
        conn,
        records,
        cursor_target,
        conflicts=preflight_conflicts,
        protocol_scan=protocol_scan,
        selector=selector_state,
        cursor=cursor,
        entries=selector_entries,
        boundary=boundary,
    )

    # Step 4: ONE BEGIN IMMEDIATE — replay + pipeline + derived-fact journaling +
    # cursor advance, atomic (§5.2 crash boundary). A crash before COMMIT rolls
    # back rows + cursor together; the fsync'd evt lines replay idempotently in
    # the next cycle's step 4a.
    ctx = IngestContext(conn=conn, batch=batch,
                        config=(_load_config_once() if batch else None),
                        unread_from=cursor_target,
                        admission_boundary=boundary)
    # #695: None unless step 4b''' runs, so a cycle with no `meter_rate_change`
    # descriptor reports exactly what it did before this change.
    rate_change_result = None
    conn.execute("BEGIN IMMEDIATE")
    try:
        # #825/#832 spec 6: validated again inside the mutation transaction's
        # own snapshot, so nothing derived from a non-current index commits.
        _cctally_store.require_current_stats_identity(conn)
        # #825/#832 fix round A (Codex Q2): the excluded events this cycle
        # consumed join the physical revision inventory BEFORE any emission
        # below, so a decision the pipeline derives in this same cycle sees a
        # legacy twin that precedes it.
        _record_excluded_revisions(conn, excluded_records.values())
        # 4a. Replay journal evt lines (a prior cycle's emission that landed past
        # its own HW, or a crashed cycle's orphans). Apply-only, sorted by fold
        # order so a referenced family (snapshots, resets, blocks) resolves
        # before a referencing one (milestones); NO ctx, so replay is
        # structurally unable to fire an alert (§5.2 step 4a).
        replayed_at = None
        for evt in sorted(journal_evts, key=_fold_order):
            if _record_live_effective_event(conn, evt):
                # #956 class 1: the windows this replayed evt can move, read
                # before it applies.
                touched = five_hour_windows_touched_by_evt(conn, evt)
                _apply_evt(conn, evt)
                if touched:
                    ctx.five_hour_dirty_windows.update(
                        touched | five_hour_windows_touched_by_evt(conn, evt))
                    at = evt.get("at")
                    if isinstance(at, str) and (
                            replayed_at is None or at > replayed_at):
                        replayed_at = at
        # Flush point (d), #956 class 1 (spec 4.5.2): the replayed evts' open
        # blocks are re-projected before step 4b reads them, and before the
        # pipeline's change count is taken, so harvest's trigger counts only
        # what the pipeline itself changes.
        import _cctally_record
        _cctally_record.flush_five_hour_dirty_windows(
            conn, ctx, as_of=replayed_at or _now_iso())
        # 4b. Per-record sequential pipeline over obs/op in canonical order —
        # sequential is REQUIRED (reset/credit detection precedes the same
        # record's snapshot-accept; a reset-spanning batch needs prior records'
        # effects already applied). Hooks emit Model-A evts and push alert
        # payloads to ctx.pending_alerts.
        pipeline_changes_before = conn.total_changes
        # #825/#832 spec 5.6: the quarantine fold advances in journal order
        # over EVERY decoded slot (excluded records, evts and ops included),
        # read and written inside this transaction's validated snapshot, and a
        # record's hooks run only after the fold has decided its gate — so no
        # durable append precedes the withholding decision.
        import _cctally_quarantine
        ctx.quarantine = _cctally_quarantine.QuarantineFold.load(conn)
        for index, (rec, segment, offset) in enumerate(decoded):
            if rec is None:
                original = excluded_records.get((segment, offset))
                if original is not None:
                    ctx.quarantine.on_excluded(
                        original, segment=segment, offset=offset)
                continue
            gate = ctx.quarantine.on_record(
                rec, segment=segment, offset=offset)
            if rec.get("t") not in ("obs", "op"):
                continue
            ctx.outcome_gate = gate
            ctx.record_coordinate = (segment, end_offsets[index])
            try:
                for hook in PIPELINE:
                    hook(ctx, rec)
                # Flush point (b), #956 class 1: the end of a complete
                # observation or op.
                _cctally_record.flush_five_hour_dirty_windows(
                    conn, ctx, as_of=ctx.as_of_for(rec))
            finally:
                ctx.outcome_gate = None
                ctx.record_coordinate = None
        ctx.quarantine.persist(conn)
        # 4b'. Design C (§5.3): run the live-only budget-config reconcile INSIDE
        # the txn, after the pipeline and BEFORE harvest, so any newly-latched
        # crossing row is journaled by the budget harvest below. No op line is
        # journaled for it — it is never seen at rebuild.
        if reconcile_config is not None:
            _run_config_reconcile(ctx, reconcile_config)
        # 4b''. Codex leg (Task 7): the quota projection re-materializer +
        # on-demand codex budget/projected alert firings, run on ctx.conn inside
        # the txn, AFTER the pipeline and BEFORE harvest so any newly-latched
        # budget/projected crossing (a natural-keyed harvest family) is journaled
        # below. The quota projection tables + arming are written by the closure
        # itself (arming via its own `quota_alert_arming` evt). Alerts land in
        # ctx.pending_alerts for the post-commit dispatch. A `_before_stats_commit`
        # hook (used by the reconcile's crash-consistency callers) fires at the
        # end of the closure — inside this txn, before COMMIT — so a raise rolls
        # the whole cycle back (invariant ii).
        if codex_apply is not None:
            codex_apply(ctx)
        # 4b'''. #661 S2 §6.5 steps 4-5. A confirmed metering-rate transition,
        # already decided under the calibration file's leaf lock and released
        # before any stats lock was taken (step 2), is journaled and applied
        # here — inside this transaction, journal-first, with its notification
        # queued to `ctx.deferred_alerts` for the CALLER to dispatch (#695).
        # It sits beside the Codex leg rather than in the pipeline because its
        # trigger is a persistence transition rather than a journal record.
        if meter_rate_change is not None:
            # #1015 spec 5.7: supersession events first, so a transition
            # offered in the same cycle already sees them.
            for supersession in meter_rate_change.get("supersessions") or ():
                record_meter_rate_change_supersession(
                    ctx, supersession,
                    created_at=str(meter_rate_change["created_at"]))
            if meter_rate_change.get("transition") is not None:
                rate_change_result = record_meter_rate_change(
                    ctx, meter_rate_change["transition"],
                    notify=bool(meter_rate_change.get("notify")),
                    created_at=str(meter_rate_change["created_at"]),
                    notification_owed=bool(
                        meter_rate_change.get("notification_owed")))
        # 4c. Journal + stamp the natural-keyed rows the pipeline inserted.
        # Early-out (Task 6 gate P2): the ONLY source of `journal_id IS NULL`
        # rows is a Task-5 chokepoint called from a step-4b pipeline hook —
        # step-4a replay and step-4b Model-A emit both set journal_id. So when
        # the pipeline wrote nothing (empty batch, or an all-replay cycle, or a
        # hook that short-circuited before any write), the 8 harvest scans have
        # nothing to find; skip them. When it DID write, we harvest (the
        # per-table partial `WHERE journal_id IS NULL` index keeps each scan
        # O(this-cycle inserts) even on the accept-only common tick).
        if conn.total_changes != pipeline_changes_before:
            _harvest(ctx)
        # 4c'. Fold-time `last_seen_utc` derivation (#341): advance each account's
        # last-seen from the max `at` of any account-stamped line this cycle. A
        # no-op when the batch carries no account stamps (byte-stable on a
        # pre-multi-account single-account install).
        _derive_account_last_seen(conn, records)
        # A full correction-prefix preflight is authoritative for the
        # disposable protocol summary. Replace it in the same transaction as
        # the cursor so shallow Doctor paths observe either the old complete
        # result or the new complete result, never an in-between state.
        if protocol_scan.get("scanned"):
            _replace_protocol_violations(conn, protocol_scan.get("rows", ()))
        # 4c''. Advance durable selector state (#496 S5b §3.3), in the SAME
        # transaction as the cursor it describes, so the durable prefix equals
        # the applied journal cursor at every commit and a crash rolls both back
        # together. It runs AFTER step 4a: that step inserts the plain
        # six-column effective row for a newly applied evt, and the delta
        # replaces it with the eight-column row carrying the winning sequence.
        # Absent when the generation did not validate, which leaves durable
        # state where the last rebuild put it.
        if selector_state.get("after") is not None:
            _write_selector_delta(
                conn, selector_state["before"], selector_state["after"])
        # #1015 spec 5.1: the lineage of every batch this cycle's selection
        # completed, beside the selector rows it persists (or, on the full
        # fallback, beside nothing: lineage keeps its own tables).
        if selector_state.get("lineage"):
            write_batch_lineage(conn, selector_state["lineage"],
                                authoritative=True)
        # 4d. Advance the cursor (to HW, or to the cache-leg prefix boundary).
        # `cursor_target is None` ONLY on a reconcile-only cycle over a still-
        # empty journal (§5.2 above): there are no consumed lines to advance
        # past, and the harvest's budget evts land in the freshly-created first
        # segment past the (absent) HW — replayed idempotently next cycle. So do
        # not touch the cursor here.
        if cursor_target is not None:
            _advance_admission_summary(
                conn, boundary, excluded, cursor, cursor_target)
            # #825/#832 fix round A: this cycle derived every input it
            # consumed, so the derivation frontier follows the cursor — but
            # only while the two were equal. A frontier behind the cursor
            # marks inputs a rebuild consumed without deriving, which only the
            # completion step may certify.
            # Skipped when the cycle consumed nothing: rewriting the same row
            # (DELETE + INSERT) dirties the page, so an idle tick would write
            # the file and defeat the stats digest memo (#857).
            # Fix round C (P1-1): this cycle journaled its decisions BEYOND
            # `cursor_target`, so the row also names the output end — the
            # journal end now, after every append of the cycle and under the
            # ingest lock, so no admitted decision between the two can derive
            # from a later input.
            # Revision 2 (#946, Codex design-fix-round-3 Q5): only from a
            # TRUSTED predecessor — a current-generation proof at the cursor
            # this cycle actually resumed from (a cursor the endpoint check
            # moved is no such cursor) — and the output end is the verified
            # complete-line endpoint, never the raw size. An old-generation
            # row reads as absent, so it is never extended or restamped.
            if (cursor_target != cursor and cursor == stored_cursor
                    and _read_derivation_frontier(conn) == cursor):
                _write_derivation_frontier(
                    conn, cursor_target, output_end=journal_safe_high_water())
            _write_cursor(conn, cursor_target[0], cursor_target[1])
        conn.commit()
    except BaseException:
        try:
            conn.rollback()
        except Exception:
            pass
        raise

    # #825/#832 spec 8: this cycle excluded records, so the durable
    # legacy-writer evidence learns the extended population (after the commit:
    # it is a file, never part of the stats transaction).
    if excluded:
        try:
            _record_legacy_writer_evidence(_read_admission_summary(conn))
        except sqlite3.Error:
            pass

    # `post_commit` (the reconcile's `_after_stats_commit` seam) fires AFTER the
    # commit and BEFORE alert dispatch — the committed state stands, and a raise
    # propagates (authoritative re-raises), skipping dispatch exactly as the
    # legacy reconcile's after-commit-then-cert-then-dispatch order did.
    if post_commit is not None:
        post_commit()

    # Step 6: dispatch alerts post-commit, from the step-4b sink ONLY (never from
    # step-4a replay). A crash between 5 and 6 loses at most one dispatch — the
    # set-then-dispatch trade (§5.2 step 6; docs/alerts-gotchas.md).
    alerts = list(ctx.pending_alerts)
    if alerts:
        (ALERT_DISPATCHER or _dispatch_pending_alerts)(alerts)

    return IngestResult(ran=True, consumed=len(records), malformed=malformed,
                        events_emitted=ctx.events_emitted, alerts=alerts,
                        conflicts_dropped=(len(ctx.conflicts_dropped)
                                           + len(preflight_conflicts)),
                        meter_rate_change_result=rate_change_result,
                        deferred_alerts=list(ctx.deferred_alerts),
                        blocked_by=cache_block,
                        applied_through=(cursor_target
                                         if cursor_target is not None
                                         else cursor))


#: How many times one ingest invocation re-opens an index whose epoch or
#: identity changed under it before withholding its result (#825/#832 spec 6).
_INDEX_IDENTITY_RETRIES = 3


def _run_stats_ingest_once(
    *,
    mode: str = "opportunistic",
    timeout_s: float = 10.0,
    conn: sqlite3.Connection | None = None,
    reconcile_config=None,
    codex_apply=None,
    post_commit=None,
    meter_rate_change=None,
    locks_held: bool = False,
) -> IngestResult:
    """Run one single-flight attempt, without correction-recovery orchestration.

    `mode="opportunistic"` takes the ingest lock non-blocking (busy → `ran=False`;
    the current holder consumes the lines). `mode="authoritative"` waits up to
    `timeout_s` for the lock so a caller observes its own appended line
    synchronously. Pass `conn` to run the cycle on an existing stats.db
    connection; otherwise a fresh `open_db()` connection is opened and closed.

    `reconcile_config` (Design C, §5.3): `{"budget": <validated_budget>,
    "touched_projects": set | None, "axes": set | None}` to reconcile LIVE inside
    this cycle (never journaled as an op — the latched crossings ride the budget
    harvest); `touched_projects` scopes the per-project reconcile (6c widening),
    `axes` ⊆ {"budget","codex_budget","project_budget"} names which axes run
    (6f writer reroute; `None` runs all). Prefer `reconcile_budget_config(...)`
    as the opportunistic+wrapped entry point from config-write sites. `None`
    skips reconcile entirely.

    `codex_apply` (Task 7): a `(ctx) -> None` closure run on `ctx.conn` inside the
    txn (step 4b'', after the pipeline, before harvest). It is the seam every
    Codex on-demand stats.db writer routes through — the quota projection
    re-materializer (`reconcile_codex_quota_projection`) and the on-demand codex
    budget/projected alert firings — so those writers become single-flight instead
    of opening their own stats connections. `post_commit` (`() -> None`) fires
    AFTER the commit, before dispatch (the reconcile's `_after_stats_commit` seam).

    Exception discipline (6b-gate P2): a pipeline-hook/chokepoint exception aborts
    the cycle — `_run_cycle` rolls back the txn and re-raises, so no cursor
    advance and no partial commit survive (invariant ii). `run_stats_ingest`
    catches at this boundary: an OPPORTUNISTIC ingest logs the failure loudly and
    returns `IngestResult(ran=True, error=<exc>)` so a statusline/hook tick is
    never broken; an AUTHORITATIVE ingest re-raises so its caller (record-usage,
    record-credit, sync-week, statusline publication) sees the failure.

    `locks_held=True` (#500 spec §8.1) declares that the CALLER already owns
    stats maintenance and `journal.ingest.lock` for the duration, so this cycle
    neither acquires nor releases them. Without it, `account attribute`'s apply
    sequence — which has to hold both across its cache transaction and its stats
    transaction — would call in here and block on locks it already owns, and a
    same-process flock request on a second descriptor is a timeout rather than a
    reentrant no-op. It is deliberately a PARAMETER on this one function and not
    a second entry point: the cycle, its transaction boundaries, its
    correction-recovery signal and its alert dispatch are all the same, because a
    second subtly different ingest path is a worse outcome than the deadlock it
    was written to avoid. The one behavioural difference lives in
    `run_stats_ingest`, which declines automatic correction recovery under this
    flag exactly as it already declines it for a caller-owned connection.
    """
    if locks_held and _cctally_core.holds_attribution_apply_cache_flocks():
        # #500 §8.1 / the lock-order law in `docs/journal-gotchas.md`: every
        # cache write must be committed and unlocked BEFORE the stats
        # transaction opens. `codex_attribution_apply_locks` yields an owner
        # whose `release_cache_flocks()` is what satisfies that; a caller that
        # forgets it would violate the law silently, so the violation is refused
        # here rather than diagnosed later from a deadlock or a torn generation.
        raise ValueError(
            "run_stats_ingest(locks_held=True) requires the apply set's cache "
            "writer flocks to be released first — call "
            "owner.release_cache_flocks() before the stats transaction"
        )
    own_conn = conn is None
    maintenance_fd = None
    lock_fd = None
    try:
        # Let open_db resolve an epoch mismatch or classified corruption before
        # this caller owns any lock. It can therefore take maintenance EX ->
        # ingest in the required order. A fresh/legacy DB is different: its
        # open runs the one-time schema/cutover path, so serialize that whole
        # path under maintenance EX and downgrade to SH before taking ingest.
        # For a current/mismatched epoch, open first, then take maintenance SH
        # and verify the main-file identity did not change across the open; if
        # a sibling rebuilt in that gap, discard the stale handle and retry.
        if locks_held:
            # #500 §8.1: the caller already owns maintenance EXCLUSIVE, which is
            # strictly stronger than the SHARED hold this branch would take, so
            # the whole resolution dance has nothing left to serialize — no
            # sibling can rebuild the main file underneath this open. Requesting
            # either lock again on a second descriptor would be a same-process
            # timeout, not a reentrant no-op, which is the deadlock this
            # parameter exists to avoid.
            if own_conn:
                conn = _cctally_core.open_db()
        elif own_conn:
            # #825/#832 spec 6: a still-running previous-release process also
            # treats this epoch as mismatched and republishes its own, so the
            # ping-pong has no global bound. Each invocation bounds its own
            # retries and withholds its result rather than spin.
            attempts = 0
            while True:
                attempts += 1
                if attempts > _INDEX_IDENTITY_RETRIES:
                    import _cctally_store
                    return IngestResult(
                        ran=False, consumed=0, malformed=0,
                        events_emitted=0, alerts=[],
                        error=_cctally_store.StatsIndexNotCurrent(
                            "the stats index kept changing epoch; another "
                            "cctally process is republishing it"))
                raw_epoch = _stats_db_user_version()
                if (
                    raw_epoch is None
                    or raw_epoch <= _cctally_core.LEGACY_STATS_HEAD
                ):
                    _LOCK_FAILURE.set(None)
                    maintenance_fd = _acquire_maintenance_exclusive(
                        mode, timeout_s
                    )
                    if maintenance_fd is None:
                        return IngestResult(
                            ran=False,
                            consumed=0,
                            malformed=0,
                            events_emitted=0,
                            alerts=[],
                            blocked_by=_lock_block("maintenance", "exclusive"),
                    )
                    identity_before = _stats_db_identity()
                    conn = _cctally_core.open_db()
                    _downgrade_maintenance_shared(maintenance_fd)
                else:
                    identity_before = _stats_db_identity()
                    conn = _cctally_core.open_db()
                    _LOCK_FAILURE.set(None)
                    maintenance_fd = _acquire_maintenance_shared(
                        mode, timeout_s
                    )
                if maintenance_fd is None:
                    if conn is not None:
                        conn.close()
                        conn = None
                    return IngestResult(
                        ran=False,
                        consumed=0,
                        malformed=0,
                        events_emitted=0,
                        alerts=[],
                        blocked_by=_lock_block("maintenance", "shared"),
                    )
                identity_after = _stats_db_identity()
                opened_epoch = conn.execute("PRAGMA user_version").fetchone()[0]
                epoch_ok = (
                    opened_epoch <= _cctally_core.LEGACY_STATS_HEAD
                    or opened_epoch == _cctally_core.STATS_INDEX_EPOCH
                )
                if (
                    identity_before == identity_after
                    and epoch_ok
                ):
                    break
                _release_maintenance_shared(maintenance_fd)
                maintenance_fd = None
                conn.close()
                conn = None
        else:
            _LOCK_FAILURE.set(None)
            maintenance_fd = _acquire_maintenance_shared(mode, timeout_s)
            if maintenance_fd is None:
                return IngestResult(
                    ran=False,
                    consumed=0,
                    malformed=0,
                    events_emitted=0,
                    alerts=[],
                    blocked_by=_lock_block("maintenance", "shared"),
                )

        if not locks_held:
            _LOCK_FAILURE.set(None)
            lock_fd = _acquire_ingest_lock(mode, timeout_s)
            if lock_fd is None:
                if own_conn and conn is not None:
                    conn.close()
                    conn = None
                # #825/#832 Codex fix-round-4 Q3: the failed try-lock itself
                # names the lock that refused it, the requested mode and
                # whether it was held, so the caller can leave an obligation
                # for exactly that release (every `ran=False` above does too).
                return IngestResult(
                    ran=False,
                    consumed=0,
                    malformed=0,
                    events_emitted=0,
                    alerts=[],
                    blocked_by=_lock_block("ingest", "exclusive"),
                )
        try:
            # #386: declare the sanctioned steady-state write regime for the
            # duration of the cycle. Two consumers: the Stage 3 authorizer, and
            # `holds_ingest_lock()` — a corruption surfacing from INSIDE the
            # cycle (via a nested `open_db()`, e.g. the cross-DB stats read on
            # the quota leg) reaches the heal hook while this process already
            # owns journal.ingest.lock, and the heal must recognise itself as
            # the serialized writer rather than wait 5s for a lock it holds.
            import _cctally_store
            with _cctally_store.stats_write_scope("ingest", ingest_lock=True):
                return _run_cycle(conn, reconcile_config=reconcile_config,
                                  codex_apply=codex_apply,
                                  post_commit=post_commit,
                                  meter_rate_change=meter_rate_change)
        except CorrectionRebuildRequired:
            # The public boundary must unwind its transaction, internally owned
            # connection, ingest lock, and maintenance-shared lock before it can
            # seek maintenance EXCLUSIVE in total order.
            raise
        except Exception as exc:
            if mode == "authoritative":
                raise
            print(f"[ingest] opportunistic cycle aborted, cursor unmoved: {exc}",
                  file=sys.stderr)
            return IngestResult(ran=True, consumed=0, malformed=0,
                                events_emitted=0, alerts=[], error=exc)
        finally:
            # Guard on ``conn is not None`` so a failing ``open_db()`` (e.g.
            # StatsDbCorruptError) surfaces its real error instead of an
            # AttributeError from ``None.close()`` masking it.
            if own_conn and conn is not None:
                conn.close()
    finally:
        # §9.2 (#496 S6 F23): harden the routine stats family again after the
        # write so a transient rollback journal created during the transaction
        # cannot retain a permissive mode. This runs while the ingest lock is
        # still held, so any family member it inspects belongs to this cycle.
        #
        # Guarded because it is the FIRST statement of this block and the two
        # lock releases are the last two: anything raised here — including the
        # import — skips both, and the flocks are fd-scoped, so a long-lived
        # dashboard process would hold them until it exited. Hardening is
        # best-effort; releasing the locks is not.
        try:
            import _cctally_store
            _cctally_store._harden_stats_family(_cctally_core.DB_PATH)
        except Exception as exc:  # noqa: BLE001 — never above a lock release
            print(
                f"[ingest] could not harden the stats family ({exc}); "
                "continuing",
                file=sys.stderr,
            )
        if lock_fd is not None:
            _release_ingest_lock(lock_fd)
        if maintenance_fd is not None:
            _release_maintenance_shared(maintenance_fd)
        # #825/#832 spec 4.3 revision 2: a cycle that held the ingest lock —
        # committed, rolled back or failed — posts its wake once every lock
        # it took has unwound. Under `locks_held` the outer owner posts it.
        if lock_fd is not None:
            try:
                import _cctally_statusline
                _cctally_statusline.post_wake("holder:ingest")
            except Exception:
                pass


def _correction_recovery_guidance(cause) -> str:
    detail = str(cause)
    lower = detail.lower()
    holder = (
        "open handle" in lower
        or "family is still open" in lower
        or "open in process" in lower
    )
    prefix = ""
    if holder:
        prefix = (
            "stop the dashboard or other process holding stats.db open, then "
        )
    return (
        f"{detail}; {prefix}run `cctally db rebuild --db stats` and retry"
    )


def _correction_error_result(error) -> IngestResult:
    print(
        f"[ingest] correction recovery declined, cursor unmoved: {error}",
        file=sys.stderr,
    )
    return IngestResult(
        ran=True,
        consumed=0,
        malformed=0,
        events_emitted=0,
        alerts=[],
        error=error,
    )


def _index_not_current():
    import _cctally_store
    return _cctally_store.StatsIndexNotCurrent


def _tainted_batch_converged(signal: CorrectionRebuildRequired) -> bool:
    """Convergence for a completed-to-tainted signal (#496 S5b §3.7).

    `_recover_completed_correction`'s existing predicate needs an exact
    `(rev, status, content_hash, batch_id)`, and after a taint withdraws a
    completed batch the post-rebuild winner may be an OLDER candidate that
    durable selector state deliberately does not store — §3.2 keeps no losing
    candidates. So this kind converges on state that is available: the selector
    batch is tainted, selector coverage includes the causal offset, and no
    effective winner names that batch.
    """
    if signal.batch_id is None or signal.high_water is None:
        return False
    path = pathlib.Path(_cctally_core.DB_PATH)
    if not path.exists():
        return False
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5.0)
    try:
        # #825/#832 spec 6: convergence is declared only from a validated
        # current index.
        import _cctally_store
        with _cctally_store.current_stats_snapshot(conn):
            rows = _read_selector_rows(conn)
    except (sqlite3.Error, _index_not_current()):
        return False
    finally:
        conn.close()
    if rows is None:
        return False
    batch = {row.batch_id: row for row in rows.batches}.get(signal.batch_id)
    if batch is None or batch.status != "tainted":
        return False
    if not _coordinate_covers(
        (rows.state.covered_segment, rows.state.covered_offset),
        signal.high_water,
    ):
        return False
    return not any(
        row.batch_id == signal.batch_id for row in rows.effective
    )


def _correction_index_converged(signal: CorrectionRebuildRequired) -> bool:
    """Revalidate the triggering effective row without open-time mutation."""
    if signal.kind == CORRECTION_KIND_COMPLETED_TO_TAINTED:
        return _tainted_batch_converged(signal)
    if signal.event_id is None or signal.expected_metadata is None:
        return False
    path = pathlib.Path(_cctally_core.DB_PATH)
    if not path.exists():
        return False
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5.0)
    try:
        try:
            import _cctally_store
            with _cctally_store.current_stats_snapshot(conn):
                row = conn.execute(
                    "SELECT rev, status, content_hash, batch_id "
                    "FROM journal_effective_events WHERE event_id = ?",
                    (signal.event_id,),
                ).fetchone()
        except _index_not_current():
            # #825/#832 spec 6: an unvalidated index never declares
            # convergence.
            return False
        if row is None:
            return False
        return (
            int(row[0]),
            row[1],
            row[2],
            row[3],
        ) == tuple(signal.expected_metadata)
    finally:
        conn.close()


def _correction_scratch_mains() -> set[pathlib.Path]:
    path = pathlib.Path(_cctally_core.DB_PATH)
    prefix = path.name + ".rebuilding-"
    return {
        member
        for member in path.parent.glob(prefix + "*")
        if not member.name.endswith(("-journal", "-wal", "-shm"))
    }


def _cleanup_new_correction_scratches(before: set[pathlib.Path]) -> None:
    for scratch in _correction_scratch_mains() - before:
        try:
            _remove_db_family(scratch)
        except OSError:
            pass


def _recover_completed_correction(
    signal: CorrectionRebuildRequired,
    *,
    mode: str,
    timeout_s: float,
) -> None:
    """Revalidate and, when still needed, replace through the trigger prefix."""
    if signal.kind == CORRECTION_KIND_COMPLETED_TO_TAINTED:
        # A different contract, deliberately: this kind carries no `event_id`
        # and no expected metadata tuple, because the post-taint winner may be a
        # candidate the durable state does not store. The causal offset is
        # mandatory and there is nothing to substitute for it, so an absent one
        # is refused rather than widened to the pinned high-water.
        if signal.batch_id is None or signal.high_water is None:
            raise CorrectionRecoveryError(
                _correction_recovery_guidance(
                    "completed-to-tainted correction lacks the causal record "
                    "offset its rebuild must include"
                )
            )
    elif (
        signal.batch_id is None
        or signal.event_id is None
        or signal.high_water is None
        or signal.expected_metadata is None
    ):
        raise CorrectionRecoveryError(
            _correction_recovery_guidance(
                "completed correction lacks an exact validated commit high-water"
            )
        )

    maintenance_fd = _acquire_maintenance_exclusive(mode, timeout_s)
    if maintenance_fd is None:
        raise CorrectionRecoveryError(
            _correction_recovery_guidance(
                "stats maintenance lock is busy"
            )
        )
    import _cctally_completion
    # Fix round K11 (K9K10-R7): the rebuild published, but its residual
    # obligation could not be made durable; reported after the locks go.
    obligation_failure = None
    ingest_fd = None
    try:
        ingest_fd = _acquire_ingest_lock(mode, timeout_s)
        if ingest_fd is None:
            raise CorrectionRecoveryError(
                _correction_recovery_guidance(
                    "another ingest holds journal.ingest.lock"
                )
            )

        # A sibling may have rebuilt after the original attempt unwound. The
        # locked re-check prevents redundant preservation/publication.
        try:
            converged = _correction_index_converged(signal)
        except Exception as exc:
            raise CorrectionRecoveryError(
                _correction_recovery_guidance(
                    f"correction revalidation failed: {exc}"
                )
            ) from exc
        if converged:
            return

        import _cctally_db
        if _cctally_db._would_block_prod_stats(_cctally_core.DB_PATH):
            raise CorrectionRecoveryError(
                _correction_recovery_guidance(
                    "refusing to rebuild the prod stats.db from a dev checkout"
                )
            )

        import _cctally_store
        scratches_before = _correction_scratch_mains()
        try:
            with _cctally_store.stats_write_scope(
                "maintenance-correction-rebuild",
                ingest_lock=True,
            ):
                rebuild_stats_index(
                    context=RebuildContext(
                        trigger="correction-recovery-in-band"
                    ),
                    high_water=signal.high_water,
                    complete_derivation=True,
                )
        except _cctally_completion.ResidualObligationNotDurable as exc:
            obligation_failure = exc
        except BaseException as exc:
            _cleanup_new_correction_scratches(scratches_before)
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            raise CorrectionRecoveryError(
                _correction_recovery_guidance(exc)
            ) from exc
    finally:
        if ingest_fd is not None:
            _release_ingest_lock(ingest_fd)
        _release_maintenance_shared(maintenance_fd)
    if obligation_failure is not None:
        # The correction rebuild IS published: post its completion wake,
        # then report the obligation failure. Rebuilding again would not
        # help; the inputs past the rebuilt prefix stay in the journal for
        # the next ingest.
        _cctally_completion.post_publication_wake()
        raise CorrectionRecoveryError(
            "the correction rebuild was published, but the record that the "
            "inputs written during it still need deriving could not be saved "
            f"({obligation_failure}); those inputs stay in the journal and "
            "the next ingest derives them, so retry once the data directory "
            "is writable"
        ) from obligation_failure


def run_stats_ingest(
    *,
    mode: str = "opportunistic",
    timeout_s: float = 10.0,
    conn: sqlite3.Connection | None = None,
    reconcile_config=None,
    codex_apply=None,
    post_commit=None,
    meter_rate_change=None,
    locks_held: bool = False,
) -> IngestResult:
    """Run one cycle, healing one completed-correction mismatch when safe.

    The initial attempt fully unwinds before recovery seeks maintenance
    EXCLUSIVE then ingest. Recovery revalidates, rebuilds through the exact
    triggering commit, releases both locks, and retries once on a freshly opened
    current-family connection. Caller-owned connections are never closed or
    replaced. A second correction signal is surfaced with the manual remedy.

    `locks_held=True` (#500 spec §8.1) says the caller already owns stats
    maintenance and `journal.ingest.lock`, so the cycle neither acquires nor
    releases them. It declines automatic correction recovery for the same reason
    a caller-owned CONNECTION does — recovery works by unwinding every lock and
    then seeking maintenance EXCLUSIVE in total order, which it cannot do while
    the caller owns the set — and surfaces the same signal with the same manual
    remedy rather than inventing a second recovery path.
    """
    # #787 spec 5.1: owner entry, guarded in its own frame.
    _cctally_core.require_capability("WRITE", entry="run_stats_ingest")
    # #797/#823/#840 spec 4.6 B2: ingest is an authoritative decision, so
    # the revision-2 boundary is in the journal before it interprets it.
    establish_revision_before_decision()
    kwargs = {
        "mode": mode,
        "timeout_s": timeout_s,
        "conn": conn,
        "reconcile_config": reconcile_config,
        "codex_apply": codex_apply,
        "post_commit": post_commit,
        "meter_rate_change": meter_rate_change,
        "locks_held": locks_held,
    }
    try:
        return _run_stats_ingest_once(**kwargs)
    except CorrectionRebuildRequired as signal:
        if not signal.recovery_eligible:
            raise
        if conn is not None or locks_held:
            raise CorrectionRebuildRequired(
                _correction_recovery_guidance(
                    "automatic correction recovery cannot replace a "
                    "caller-owned stats.db connection"
                    if conn is not None else
                    "automatic correction recovery cannot run while the "
                    "caller holds the stats maintenance and ingest locks"
                ),
                batch_id=signal.batch_id,
                event_id=signal.event_id,
                high_water=signal.high_water,
                expected_metadata=signal.expected_metadata,
                recovery_eligible=True,
                kind=signal.kind,
            ) from signal

        try:
            _recover_completed_correction(
                signal,
                mode=mode,
                timeout_s=timeout_s,
            )
        except CorrectionRecoveryError as exc:
            if mode == "authoritative":
                raise
            return _correction_error_result(exc)

        retry_kwargs = dict(kwargs)
        retry_kwargs["conn"] = None
        try:
            result = _run_stats_ingest_once(**retry_kwargs)
        except Exception as exc:
            wrapped = CorrectionRecoveryError(
                _correction_recovery_guidance(
                    f"single correction-recovery retry failed: {exc}"
                )
            )
            if mode == "authoritative":
                raise wrapped from exc
            return _correction_error_result(wrapped)
        if result.error is not None:
            wrapped = CorrectionRecoveryError(
                _correction_recovery_guidance(
                    f"single correction-recovery retry failed: {result.error}"
                )
            )
            return _correction_error_result(wrapped)
        return result


# ==========================================================================
# Rebuild — a FRESH stats index from the journal alone (spec §5.4, Task 8 Item 1)
# ==========================================================================
#
# `rebuild_stats_index` makes stats.db DISPOSABLE: it replays the whole journal
# in canonical `(segment, offset)` order into a fresh schema'd index (bootstrap
# segments before observation segments, per list_segments()), NEVER running the
# live PIPELINE — no Model-A emission, no harvest, no alert dispatch, no
# `reconcile_config`; every fold is apply-only. The accept/skip DECISIONS were
# journaled at capture (`snapshot_accept` evts), so rebuild replays decisions and
# NEVER re-derives reset-aware clamps — this is what closes the spanning-reset
# non-determinism (spec §5.3, Appendix B I4 P1-3).
#
# Fold order = `_fold_order` (referenced families before referencing ones) within
# the canonical stream, exactly as the live replay path (§5.2 step 4a) does —
# generalized to the whole journal. Two projection passes sit between the
# structural folds (< milestone order) and the milestone/budget folds (>=
# milestone order):
#   * the OPEN 5h block re-materialization (block-only), so a five_hour_milestone's
#     `block_id` derived_fk resolves against a real block row (§5.3 / Appendix B
#     I4 P2-8); and
#   * the quota `quota_*` projection re-materialization over the (journal-sourced)
#     cache.db `quota_window_snapshots`, run AFTER the `quota_alert_arming` evts
#     fold (order 45) so `honor-no-refire` holds.
#
# Duplicate evt lines with byte-identical payloads are LEGAL (crash-replay appends
# duplicates; the 6g/Task-7 purity fixes guarantee byte-identity) — every fold is
# idempotent (`INSERT OR IGNORE` on journal_id / natural key, DELETE-by-id,
# natural-key UPSERT), so rebuild is idempotent over them.
#
# The hwm-7d statusline file is NOT re-materialized by a dedicated pass — the SQL
# 7d-HWM clamp re-establishes the floor on the next statusline tick, so a stale/
# absent hwm-7d file self-heals (the only hwm-7d write during a rebuild is the
# incidental one inside a `weekly_credit_effects` credit-effect replay, harmless
# last-write-wins). Post-rebuild the cursor equals the journal high-water, so the
# next ingest is a no-op over the already-folded lines.

# op-fold order: floors (`weekly_credit_floor`) fold BEFORE snapshot_accept (10)
# and BEFORE any `weekly_credit_effects` (50) that deletes a PRIOR credit's floor.
_OP_FOLD_ORDER = 5
# fold-order threshold: milestone/budget folds (order 60) run in the second
# phase, after the open-block + quota projection re-materialization passes.
_REBUILD_MILESTONE_ORDER = 60

# Journal-covered families counted in the RebuildResult report (+ the two
# re-materialized quota projection families, useful for the operator command).
#
# Two stats tables are deliberately ABSENT, and the absence is a decision
# rather than an oversight: `weekly_reset_debounce_state` (#750 S3) and
# `five_hour_credit_confirmation_state` (#769 S2). Both hold disposable
# operational state that the journal does not describe, so a rebuild
# reproduces none of their rows and a count over them would report zero on
# every rebuild while implying the rebuild had checked something. Membership
# here is "this family is journal truth the rebuild re-derives", which neither
# is. `tests/test_epoch_1013_reset_origin.py` and
# `tests/test_epoch_1014_source_local_confirmation.py` pin both exclusions.
_REBUILD_COUNT_TABLES = (
    "weekly_usage_snapshots", "weekly_cost_snapshots", "week_reset_events",
    "five_hour_reset_events", "five_hour_blocks", "five_hour_block_models",
    "five_hour_block_projects", "weekly_credit_floors", "percent_milestones",
    "five_hour_milestones", "budget_milestones", "projected_milestones",
    "project_budget_milestones", "quota_alert_arming", "quota_window_blocks",
    "quota_percent_milestones", "quota_threshold_events", "accounts",
    "meter_rate_change_events",
)


#: Every production path that reaches `rebuild_stats_index` against the live
#: destination, plus one test-only identity. Closed by construction: a value
#: outside this set is rejected by `RebuildContext.validate` (#496 S1 F3).
#: `test-fixture` is for harnesses only, and
#: `tests/test_stats_incident_identity.py` asserts no shipped call site emits it.
REBUILD_TRIGGERS = frozenset({
    "corruption-heal",
    "interrupted-rebuild-recovery",
    "db-rebuild",
    "journal-repair-acknowledge",
    "journal-repair-recovery",
    "rederive-apply",
    "rederive-recovery",
    "correction-recovery-in-band",
    "epoch-transition",
    "test-fixture",
})


@dataclass(frozen=True)
class RebuildContext:
    """Why this rebuild ran, and what evidence preceded it (#496 S1 F3).

    A bare identifier would not be enough: `trigger_error` and `forensics_path`
    cannot be derived from it, and both are what tie a quarantine incident to
    the forensics bundle written moments earlier.

    `record_path` is resolved by `rebuild_stats_index` itself, never by a
    caller, so preservation and the rebuild record name the same file.
    """

    trigger: str
    trigger_error: "str | None" = None
    forensics_path: "str | None" = None
    record_path: "str | None" = None

    def validate(self) -> "RebuildContext":
        if self.trigger not in REBUILD_TRIGGERS:
            raise ValueError(f"unknown rebuild trigger: {self.trigger!r}")
        if self.record_path is not None:
            # `rebuild_stats_index` overwrites this field unconditionally, so a
            # caller-supplied value would be silently discarded.
            raise ValueError(
                "record_path is resolved by rebuild_stats_index; callers must "
                "leave it unset"
            )
        return self


@dataclass
class RebuildResult:
    """Outcome of a `rebuild_stats_index` call (spec §5.4)."""

    rows_by_table: dict       # journal-covered table -> row count in the rebuild
    malformed: int            # journal lines that failed to decode (spec §4.4)
    duration_s: float         # wall time of the whole rebuild
    # Segments in the pinned prefix, which is NOT the same as segments this
    # pass opened: #496 S5b's elision skips some of them and contributes their
    # stored summary instead. `traversal["elision"]["scannedSegments"]` is the
    # opened count. The value here is unchanged from before elision existed, so
    # the public `segmentsRead` key keeps meaning what it always meant.
    segments_read: int        # journal segments in the pinned prefix
    lines_folded: int         # op + evt lines applied (obs are rederive input)
    # #374: divergent same-revision groups quarantined behind a lowest-sequence
    # provisional winner. The rebuild COMPLETES and exits 0 — reporting them is
    # how we refuse to assert that a guessed winner is authoritative.
    conflicts: tuple = ()
    # #402 Task A: whole correction batches omitted after one of the seven
    # enumerated structural violations. The usable index still publishes, but
    # every operator surface must report that intended corrections were omitted.
    protocol_violations: tuple = ()
    # #402 Task B: exact violations the operator acknowledged as omitted. The
    # batches remain tainted; this is diagnostic/audit state, never validity.
    acknowledged_protocol_violations: tuple = ()
    quarantine_dir: "pathlib.Path | None" = None
    # #496 S4 §8.7 — ADDITIVE instrumentation. Names, units and pass boundaries
    # are fixed by the spec so the gate's assertions are unambiguous; adding
    # them does not bump the rebuild record's `schemaVersion` and no existing
    # field changes meaning.
    #: float seconds per phase. Keys: journal_read_decode, cutover_suffix,
    #: protocol_evidence, effective_selection, quota_cache_leg, stats_fold,
    #: scratch_validate, publication. The phases are DISJOINT — evidence hashing
    #: happens inside the read loop and is subtracted from journal_read_decode.
    phase_seconds: dict = field(default_factory=dict)
    #: per named pass, `{lines, bytes, decodes}`. Passes: stats_prefix (the
    #: router), cutover_suffix (zero unless the §5.1 fallback ran),
    #: protocol_evidence (`bytes` hashed and `lines` digests computed, both zero
    #: on a journal with no resolution op), quota_replay (the in-leg decode,
    #: where `bytes` is the retained byte total and `lines` equals `decodes`).
    traversal: dict = field(default_factory=dict)
    #: `tracemalloc` peak over the pre-publication window; 0 when not tracing.
    peak_heap_bytes: int = 0
    #: cache writer flock acquisition to release, in seconds.
    quota_lock_hold_seconds: float = 0.0
    #: #496 S5b — the durable selector prefix of the index this rebuild is about
    #: to REPLACE, when that prefix was behind the index's own applied journal
    #: cursor. `None` when the two agreed, when the destination did not exist, or
    #: when either could not be read. A tick that cannot validate the durable
    #: generation advances the cursor without advancing the selector, and the
    #: next tick re-folds the gap silently (§6.3); this is the only surface on
    #: which a persistent desynchronization is reported.
    selector_desynchronized: "dict | None" = None
    #: #496 S5b F11 — what the quota cache leg did: `status` in
    #: `{skipped, covered, recovered, failed}`, `reason` naming the coverage
    #: verdict, `coveredHighWater` and `replayedObservations`. `covered` is the
    #: intact path, where the leg takes no cache writer flock and replays
    #: nothing. Additive to the `schemaVersion: 1` rebuild record.
    quota_cache_coverage: dict = field(default_factory=dict)
    #: #496 S5b §4.7 — TRUE when this generation's stats quota projection was
    #: materialized from a cache whose recovery left an uncovered remainder.
    #:
    #: It is a separate field from `quota_cache_coverage` because the two answer
    #: different questions and a consumer must not read one as the other:
    #: coverage describes the CACHE, this describes the PUBLISHED INDEX. The
    #: quota projection is materialized FROM `cache.db`, so a partial cache
    #: produces a semantically partial projection inside the generation being
    #: published, and completing cache recovery later does not by itself
    #: reconcile that projection. `RebuildResult` still has no success or
    #: failure boolean, and this is not one — publication proceeds either way.
    stats_quota_projection_incomplete: bool = False


def _remove_db_family(path) -> None:
    for suffix in ("", "-journal", "-wal", "-shm"):
        try:
            pathlib.Path(str(path) + suffix).unlink()
        except OSError:
            pass


def _assert_stats_wal_sidecars_absent(path, *, phase: str) -> None:
    """Refuse a rollback stats generation that somehow materialized WAL/SHM."""
    present = [
        pathlib.Path(f"{path}{suffix}").name
        for suffix in ("-wal", "-shm")
        if pathlib.Path(f"{path}{suffix}").exists()
    ]
    if present:
        raise JournalError(
            f"stats rollback-journal contract failed during {phase}: "
            f"unexpected sidecar(s) {present!r}"
        )


def _stats_rebuild_test_pause(point: str) -> None:
    """Private process-control seam for the #388 interrupted-rebuild tests."""
    if os.environ.get("CCTALLY_TEST_STATS_REBUILD_PAUSE_AT") != point:
        return
    marker = os.environ.get("CCTALLY_TEST_STATS_REBUILD_MARKER")
    if not marker:
        return
    pathlib.Path(marker).write_text(f"{os.getpid()}\n")
    os.kill(os.getpid(), signal.SIGSTOP)


_REBUILD_REQUIRED_TABLES = frozenset(
    {
        "accounts",
        "budget_milestones",
        "claude_oauth_samples",
        "claude_weekly_correction_history",
        "claude_weekly_correction_ops",
        "claude_weekly_observation_decisions",
        "claude_weekly_observation_index",
        "correction_batch_footprint",
        "correction_batch_lineage",
        "five_hour_block_models",
        "five_hour_block_projects",
        "five_hour_block_openings",
        "five_hour_blocks",
        "five_hour_credit_boundaries",
        "five_hour_credit_confirmation_state",
        "five_hour_milestones",
        "five_hour_reset_events",
        "journal_admission_summary",
        "journal_cursor",
        "journal_derivation_frontier",
        "journal_effective_events",
        "journal_excluded_event_revisions",
        "journal_protocol_violations",
        "journal_selector_batch_records",
        "journal_selector_batches",
        "journal_selector_state",
        "meter_rate_change_events",
        "meter_rate_change_supersessions",
        "outcome_quarantine_axis_state",
        "outcome_quarantine_bounds",
        "outcome_quarantine_episodes",
        "outcome_quarantine_triggers",
        "percent_milestones",
        "project_budget_milestones",
        "projected_milestones",
        "quota_alert_arming",
        "quota_percent_milestones",
        "quota_projection_ledger_state",
        "quota_projection_state",
        "quota_threshold_events",
        "quota_window_blocks",
        "schema_migrations",
        "schema_migrations_skipped",
        "stats_open_fixups",
        # #1050 §4.3: the content-revision singleton and its scope table
        # (`_lib_stats_content_revision.KERNEL_TABLES`).
        "stats_content_revision",
        "stats_content_revision_scopes",
        "stats_publication_stamp",
        "stats_quota_projection_state",
        "usage_snapshot_suppressions",
        "week_reset_events",
        "weekly_cost_snapshots",
        "weekly_credit_floors",
        "weekly_reset_debounce_state",
        "weekly_usage_snapshots",
    }
)
#: #825/#832 Task 4.0. The suppression trigger. A scratch index without it would
#: publish a store whose live stale-replica removals leave dangling milestone
#: references a rebuild cannot reproduce, so its absence fails validation like a
#: missing table does. #1050 §4.3 adds the content-revision kernel's triggers:
#: a generation published without them would leave every in-place rewrite
#: invisible to the dashboard until the next open reinstalled them.
_REBUILD_REQUIRED_TRIGGERS = frozenset(
    {
        # `_lib_stats_content_revision.KERNEL_TRIGGERS`
        "trg_content_revision_budget_milestones_delete",
        "trg_content_revision_budget_milestones_update",
        "trg_content_revision_claude_weekly_observation_index_delete",
        "trg_content_revision_claude_weekly_observation_index_update",
        "trg_content_revision_five_hour_block_models_delete",
        "trg_content_revision_five_hour_block_models_insert",
        "trg_content_revision_five_hour_block_models_update",
        "trg_content_revision_five_hour_block_projects_delete",
        "trg_content_revision_five_hour_block_projects_insert",
        "trg_content_revision_five_hour_block_projects_update",
        "trg_content_revision_five_hour_blocks_delete",
        "trg_content_revision_five_hour_blocks_insert",
        "trg_content_revision_five_hour_blocks_update",
        "trg_content_revision_five_hour_milestones_delete",
        "trg_content_revision_five_hour_milestones_insert",
        "trg_content_revision_five_hour_milestones_update",
        "trg_content_revision_five_hour_reset_events_delete",
        "trg_content_revision_five_hour_reset_events_insert",
        "trg_content_revision_five_hour_reset_events_update",
        "trg_content_revision_percent_milestones_delete",
        "trg_content_revision_percent_milestones_insert",
        "trg_content_revision_percent_milestones_update",
        "trg_content_revision_project_budget_milestones_delete",
        "trg_content_revision_project_budget_milestones_update",
        "trg_content_revision_projected_milestones_delete",
        "trg_content_revision_projected_milestones_update",
        "trg_content_revision_week_reset_events_delete",
        "trg_content_revision_week_reset_events_update",
        "trg_content_revision_weekly_cost_snapshots_delete",
        "trg_content_revision_weekly_cost_snapshots_insert",
        "trg_content_revision_weekly_cost_snapshots_update",
        "trg_content_revision_weekly_credit_floors_delete",
        "trg_content_revision_weekly_credit_floors_update",
        "trg_content_revision_weekly_usage_snapshots_delete",
        "trg_content_revision_weekly_usage_snapshots_insert",
        "trg_content_revision_weekly_usage_snapshots_update",
        "trg_usage_snapshot_suppression",
    }
)
_REBUILD_REQUIRED_INDEXES = frozenset(
    {
        "idx_budget_milestones_alert_digest",
        "idx_budget_milestones_codex_digest",
        "idx_budget_milestones_journal_id",
        "idx_budget_milestones_journal_id_null",
        "idx_claude_oauth_samples_five_hour",
        "idx_claude_oauth_samples_weekly",
        "idx_claude_weekly_observation_index_freshness",
        "idx_claude_weekly_observation_index_window",
        "idx_cost_week_start_at_time",
        "idx_cost_week_time",
        "idx_five_hour_block_models_block",
        "idx_five_hour_block_models_window",
        "idx_five_hour_block_projects_block",
        "idx_five_hour_block_projects_window",
        "idx_five_hour_block_openings_journal_id",
        "idx_five_hour_block_openings_journal_id_null",
        "idx_five_hour_blocks_block_start",
        "idx_five_hour_blocks_journal_id",
        "idx_five_hour_blocks_journal_id_null",
        "idx_five_hour_credit_boundaries_journal_id",
        "idx_five_hour_credit_boundaries_journal_id_null",
        "idx_five_hour_milestones_alert_digest",
        "idx_five_hour_milestones_block",
        "idx_five_hour_milestones_journal_id",
        "idx_five_hour_milestones_journal_id_null",
        # #1050 §4.2: the snapshot trigger's block lookup
        # (`_lib_stats_content_revision.USAGE_SNAPSHOT_INDEX`).
        "idx_five_hour_milestones_usage_snapshot_id",
        "idx_five_hour_reset_events_journal_id",
        "idx_five_hour_reset_events_journal_id_null",
        "idx_journal_protocol_violations_batch",
        "idx_meter_rate_change_events_key",
        "idx_percent_milestones_alert_digest",
        "idx_percent_milestones_journal_id",
        "idx_percent_milestones_journal_id_null",
        "idx_percent_milestones_week_date",
        "idx_project_budget_milestones_alert_digest",
        "idx_project_budget_milestones_journal_id",
        "idx_project_budget_milestones_journal_id_null",
        "idx_projected_milestones_alert_digest",
        "idx_projected_milestones_codex_digest",
        "idx_projected_milestones_journal_id",
        "idx_projected_milestones_journal_id_null",
        "idx_quota_blocks_active",
        "idx_quota_blocks_digest",
        "idx_quota_blocks_root_group_pairs",
        "idx_quota_blocks_weekly_reset_order",
        "idx_quota_blocks_weekly_single_root_order",
        "idx_quota_milestones_active",
        "idx_quota_milestones_digest",
        "idx_quota_milestones_root",
        "idx_quota_projection_state_digest",
        "idx_quota_threshold_events_active",
        "idx_quota_threshold_events_digest",
        "idx_quota_threshold_events_root",
        "idx_usage_subscription_anchor_order",
        "idx_usage_subscription_anchor_pick",
        "idx_usage_week_boundary_group",
        "idx_usage_week_date_group",
        "idx_usage_week_start_at_time",
        "idx_usage_week_time",
        "idx_week_reset_events_effective_order",
        "idx_week_reset_events_journal_id",
        "idx_week_reset_events_journal_id_null",
        "idx_week_reset_events_legacy_tuple",
        "idx_week_reset_events_origin",
        "idx_weekly_cost_snapshots_journal_id",
        "idx_weekly_credit_floors_journal_id",
        "idx_weekly_usage_snapshots_5h_window_key",
        "idx_weekly_usage_snapshots_journal_id",
    }
)
# SHA-256 of the current epoch's non-internal table/index/trigger sqlite_schema
# rows (triggers since #825/#832 Task 4.0),
# ordered by (type, name).  Unlike table-name checks, this catches a silently
# omitted column, constraint, partial predicate, or index definition.  An epoch
# schema change must update this contract alongside STATS_INDEX_EPOCH.
# #825/#832 revision 2 (#946): `journal_derivation_frontier.proof_generation`.
# #797/#823/#840 epoch 1019: `claude_oauth_samples` and its two indexes,
# `claude_weekly_observation_decisions`, and the four D11 identity columns of
# `five_hour_credit_confirmation_state`.
# #943 epoch 1021: `five_hour_credit_boundaries` and its two journal-id
# indexes, and `five_hour_credit_confirmation_state.pending_captured_at_utc`.
# #956 (same epoch): `five_hour_block_openings` and its two journal-id
# indexes.
# #948 epoch 1023: `outcome_quarantine_envelope` and
# `outcome_quarantine_certificates` dropped; `outcome_quarantine_episodes`,
# `outcome_quarantine_bounds` and `outcome_quarantine_axis_state` added.
# #1018 twin epoch 1024: the four enriched columns of
# `claude_weekly_observation_index` and its partial freshness index.
# #1050 (same epoch, no bump): the content-revision kernel's two tables, its
# triggers and `idx_five_hour_milestones_usage_snapshot_id`.
_REBUILD_SCHEMA_FINGERPRINT = (
    "1cc565ce0908c80a72884d5e76d815776f57a297fc4d928d0735ba179da4a6f8"
)


def _stats_schema_fingerprint(conn: sqlite3.Connection) -> str:
    rows = [
        tuple(row)
        for row in conn.execute(
            "SELECT type, name, tbl_name, sql FROM sqlite_schema "
            "WHERE type IN ('table', 'index', 'trigger') "
            "AND name NOT LIKE 'sqlite_%' ORDER BY type, name"
        )
    ]
    payload = json.dumps(rows, ensure_ascii=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _validate_rebuilt_stats_index(
    conn: sqlite3.Connection, high_water: "tuple[str, int] | None"
) -> None:
    """Validate the scratch index before it is eligible for publication."""
    integrity = [str(row[0]) for row in conn.execute("PRAGMA integrity_check")]
    if integrity != ["ok"]:
        raise JournalError(
            "rebuilt stats index failed integrity_check: " + "; ".join(integrity)
        )

    epoch = int(conn.execute("PRAGMA user_version").fetchone()[0])
    if epoch != _cctally_core.STATS_INDEX_EPOCH:
        raise JournalError(
            f"rebuilt stats index has epoch {epoch}, expected "
            f"{_cctally_core.STATS_INDEX_EPOCH}"
        )

    tables = {
        str(row[0])
        for row in conn.execute(
            "SELECT name FROM sqlite_schema "
            "WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        )
    }
    missing_tables = sorted(_REBUILD_REQUIRED_TABLES - tables)
    unexpected_tables = sorted(tables - _REBUILD_REQUIRED_TABLES)
    if missing_tables or unexpected_tables:
        raise JournalError(
            "rebuilt stats index table contract mismatch"
            f"; missing={missing_tables!r}; unexpected={unexpected_tables!r}"
        )

    indexes = {
        str(row[0])
        for row in conn.execute(
            "SELECT name FROM sqlite_schema "
            "WHERE type = 'index' AND name NOT LIKE 'sqlite_%'"
        )
    }
    missing_indexes = sorted(_REBUILD_REQUIRED_INDEXES - indexes)
    unexpected_indexes = sorted(indexes - _REBUILD_REQUIRED_INDEXES)
    if missing_indexes or unexpected_indexes:
        raise JournalError(
            "rebuilt stats index index contract mismatch"
            f"; missing={missing_indexes!r}; unexpected={unexpected_indexes!r}"
        )

    triggers = {
        str(row[0])
        for row in conn.execute(
            "SELECT name FROM sqlite_schema WHERE type = 'trigger'"
        )
    }
    if triggers != _REBUILD_REQUIRED_TRIGGERS:
        raise JournalError(
            "rebuilt stats index trigger contract mismatch"
            f"; missing={sorted(_REBUILD_REQUIRED_TRIGGERS - triggers)!r}"
            f"; unexpected={sorted(triggers - _REBUILD_REQUIRED_TRIGGERS)!r}"
        )

    schema_fingerprint = _stats_schema_fingerprint(conn)
    if schema_fingerprint != _REBUILD_SCHEMA_FINGERPRINT:
        raise JournalError(
            "rebuilt stats index schema definition mismatch: "
            f"{schema_fingerprint}, expected {_REBUILD_SCHEMA_FINGERPRINT}"
        )

    # Force representative table and cursor B-tree reads.  Header readability
    # and a constant-only SELECT do not establish that the index is usable.
    conn.execute(
        "SELECT id, journal_id FROM weekly_usage_snapshots "
        "ORDER BY id DESC LIMIT 1"
    ).fetchall()
    cursor_row = conn.execute(
        "SELECT segment, offset, applied_segment, applied_offset "
        "FROM journal_cursor WHERE id = 1"
    ).fetchone()
    actual_cursor = (
        (str(cursor_row[0]), int(cursor_row[1]))
        if cursor_row is not None
        else None
    )
    applied_cursor = (
        (str(cursor_row[2]), int(cursor_row[3]))
        if cursor_row is not None
        and cursor_row[2] is not None
        and cursor_row[3] is not None
        else None
    )
    if actual_cursor != high_water or applied_cursor != high_water:
        raise JournalError(
            "rebuilt stats index cursor contract "
            f"(public={actual_cursor!r}, applied={applied_cursor!r}) "
            f"does not match pinned journal high-water {high_water!r}"
        )


def _validate_selector_state(conn, expected) -> None:
    """Refuse an index whose durable selector state is not what the journal says.

    ``expected`` is the kernel rows a full selection over the same pinned
    traversal produced. Raises `JournalError`; `stats_index_matches_journal_
    prefix` catches that and answers False, while the rebuild lets it abort the
    publication.

    Single-row cardinality is part of the contract, so a zero-row state fails
    here rather than reading as an empty-but-valid generation.
    """
    stored = _read_selector_rows(conn)
    if stored is None:
        raise JournalError(
            "durable selector state is absent or not a single row"
        )
    if _lib_selector_state.comparable(stored) != _lib_selector_state.comparable(
        expected
    ):
        raise JournalError(
            "durable selector state does not match the journal selection "
            "derived from the same pinned prefix"
        )


def stats_index_matches_journal_prefix(
    path: pathlib.Path, high_water: "tuple[str, int] | None"
) -> bool:
    """Whether ``path`` is a fully valid materialization of ``high_water``.

    This is intentionally stronger than "the index has rows": it validates the
    full Task A publication contract and compares the disposable effective-event
    summary with the canonical journal selection.  A legitimate empty index
    therefore matches an empty selection, while a valid-looking empty/partial
    index over data-bearing journal events does not.
    """
    if not pathlib.Path(path).exists():
        return False
    try:
        # #946: a rebuild materializes the SAFE endpoint of the prefix it
        # pins, so a raw high water a caller captured is compared as that
        # endpoint (idempotent on a complete-line boundary).
        high_water = _safe_pinned_high_water(high_water)
        all_segments = list_segments()
        segments = all_segments
        elision = None
        if high_water is not None:
            if high_water[0] in segments:
                segments = segments[:segments.index(high_water[0]) + 1]
            # THE SAME planner the rebuild uses, constructed the same way from
            # the same inputs (#496 S5b §5.6). An eliding rebuild and a prefix
            # validation that disagreed about the same journal would make the
            # validation meaningless.
            #
            # Constructed BEFORE the `stats.db` connection, deliberately: the
            # planner reads `cache.db`, and the lock-order law runs cache before
            # stats. Building it inside the stats connection's lifetime would
            # open the cache underneath an already-open stats reader. Neither
            # read takes a flock and Python's sqlite3 holds no implicit read
            # transaction across `fetchall()`, so nothing deadlocks today — but
            # the law is a TOTAL order, and the cost of keeping it is one short
            # cache read on a path that was about to fail structurally.
            elision = plan_segment_elision(segments, high_water)
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            _validate_rebuilt_stats_index(conn, high_water)
            # Same streaming router as the rebuild (#496 S4 §7). This function's
            # only output is a selection compared against
            # `journal_effective_events`, so it needs the decision records and
            # nothing else: no observation retention, no quota bytes, no second
            # from-byte-zero cutover scan. The `None` placeholders keep every
            # `enumerate` sequence — and therefore every violation fingerprint —
            # identical to what the rebuild wrote.
            decoded: list = []
            protocol_evidence = []
            prior_high_water = None
            cutover_captured = _CUTOVER_UNSEEN
            marker_coordinates: dict = {}
            hasher = _new_prefix_hasher()
            # #825/#832: the same admission the rebuild applied.
            admission_boundary = _whole_prefix_admission_boundary()
            if high_water is not None:
                def _elide_segment(name, lo, hi, stat_result) -> bool:
                    nonlocal prior_high_water
                    # The rebuild's own admission predicate (Codex Q4).
                    if not _lib_segment_summary.admission_permits_elision(
                            admission_boundary, name, hi,
                            elision.summaries.get(name)):
                        return False
                    summary = elision.decide(name, hi, stat_result)
                    if summary is None:
                        return False
                    # Only the placeholders and the boundary: this pass builds
                    # no counters, retains no observation bytes and folds no
                    # last-seen map, so the `decoded`-entry count is the whole
                    # contribution.
                    decoded.extend([None] * int(summary.decoded_entry_count))
                    prior_high_water = (name, int(summary.summarized_size))
                    return True

                for segment, offset, raw in _iter_range_with_segments(
                    None, high_water, segments,
                    on_segment=lambda name, size: hasher.begin_segment(
                        name, prior_high_water, size=size),
                    on_bytes=hasher.extend,
                    elide=_elide_segment,
                ):
                    record = _lib_journal.decode_line(raw)
                    if record is not None and not _is_admitted(
                            record, segment, offset, admission_boundary):
                        decoded.append(None)
                    elif record is not None:
                        _capture_protocol_prefix_evidence(
                            record,
                            prior_high_water,
                            protocol_evidence,
                            # See the rebuild's twin: a digest cannot be composed
                            # over an elided prefix, so it is recomputed from
                            # disk instead (§5.1).
                            hasher=None if elision.elided else hasher,
                        )
                        if (isinstance(record.get("payload"), dict)
                                and record["payload"].get("kind")
                                in _lib_journal.PROTOCOL_RESOLUTION_KINDS):
                            elision.resolution_seen = True
                        if (cutover_captured is _CUTOVER_UNSEEN
                                and record.get("id") == CUTOVER_OP_ID):
                            cutover_captured = _cutover_value_of(record)
                        if record.get("t") == "correction_batch":
                            marker_coordinates[len(decoded)] = (
                                segment,
                                offset + len(raw) + 1,
                            )
                        decoded.append(
                            record
                            if record.get("t")
                            in _lib_journal_router.RETAINED_RECORD_TYPES
                            else None
                        )
                    prior_high_water = (
                        segment,
                        offset + len(raw) + 1,
                    )
            hasher = None
            cutover_claude = _resolve_cutover_for_rebuild(
                cutover_captured, high_water, all_segments,
                boundary=admission_boundary)
            for record in decoded:
                if record is not None:
                    _normalize_legacy_account_stamp(record, cutover_claude)
            selector_accumulators: dict = {}
            selection = _lib_journal.resolve_effective_events(
                decoded,
                protocol_prefix_evidence=protocol_evidence,
                accumulators=selector_accumulators,
            )
            # The same semantic half the rebuild's oracle runs (#496 S5b §6.2).
            # Both planners derive it from THEIR OWN pinned traversal, so an
            # eliding rebuild and a prefix validation cannot reach different
            # answers about the same journal.
            _validate_selector_state(
                conn,
                _lib_selector_state.rows_from_selection(
                    selection,
                    accumulators=selector_accumulators,
                    next_sequence=len(decoded),
                    coordinates=marker_coordinates,
                    covered=high_water,
                    cutover_seen=cutover_captured is not _CUTOVER_UNSEEN,
                    cutover_account_key=(
                        None if cutover_captured is _CUTOVER_UNSEEN
                        else cutover_captured
                    ),
                ),
            )
            expected = []
            for event_id, selected in selection.by_id.items():
                event_json = None
                if selected.record is not None:
                    event_json = (
                        _lib_journal.encode_line(selected.record)
                        .decode("utf-8")
                        .rstrip("\n")
                    )
                expected.append(
                    (
                        event_id,
                        selected.rev,
                        selected.status,
                        selected.content_hash,
                        selected.batch_id,
                        event_json,
                    )
                )
            expected.sort(key=lambda row: row[0])
            actual = [
                tuple(row)
                for row in conn.execute(
                    "SELECT event_id, rev, status, content_hash, batch_id, "
                    "event_json FROM journal_effective_events ORDER BY event_id"
                )
            ]
            if actual != expected:
                return False
            expected_violation_rows = [
                *selection.protocol_violations,
                *selection.acknowledged_protocol_violations,
            ]
            expected_violation_rows.sort(
                key=lambda violation: (
                    violation.batch_id,
                    violation.kind,
                    violation.fingerprint,
                )
            )
            expected_violations = [
                json.dumps(
                    violation.to_dict(),
                    sort_keys=True,
                    separators=(",", ":"),
                )
                for violation in expected_violation_rows
            ]
            actual_violations = [
                str(row[0])
                for row in conn.execute(
                    "SELECT violation_json FROM journal_protocol_violations "
                    "ORDER BY batch_id, kind, fingerprint"
                )
            ]
            if actual_violations != expected_violations:
                return False
            for record in selection.active:
                if record.get("t") != "evt":
                    continue
                spec = _EVT_SPECS.get((record.get("payload") or {}).get("kind"))
                if spec is None or spec.table is None:
                    continue
                row = conn.execute(
                    f"SELECT id FROM {spec.table} WHERE journal_id = ?",
                    (record["id"],),
                ).fetchone()
                if row is None:
                    return False
                if spec.applier is _apply_block_close:
                    block_id = int(row[0])
                    payload = record.get("payload") or {}
                    for payload_key, child_table in _BLOCK_CHILDREN:
                        child_count = conn.execute(
                            f"SELECT COUNT(*) FROM {child_table} WHERE block_id = ?",
                            (block_id,),
                        ).fetchone()[0]
                        if int(child_count) != len(payload.get(payload_key) or ()):
                            return False
            return True
        finally:
            conn.close()
    except (
        OSError,
        sqlite3.DatabaseError,
        JournalError,
        _lib_journal.JournalProtocolError,
    ):
        return False


def _utc_iso_now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(
        timespec="seconds"
    ).replace("+00:00", "Z")


def read_publication_stamp(path):
    """Read `stats_publication_stamp` from ``path`` on a fresh read-only conn.

    Never raises. Returns the input `_lib_stats_publish.resolve_stamp` expects:

    - the exception that prevented the read, which resolves INDETERMINATE;
    - `None` when the read succeeded and named no publication;
    - the list of row mappings the table held.

    **A destination whose `user_version` is not this binary's
    `STATS_INDEX_EPOCH` returns `None`, and that is a proof rather than a
    convenience.** Every scratch eligible for publication has already been
    validated at `STATS_INDEX_EPOCH`, and the publication transaction stamps
    that epoch onto the destination in the same commit as the stamp row, so a
    committed publication always leaves the destination at this epoch. A
    destination at any other epoch therefore proves this publication did not
    commit — which is exactly what makes an interrupted upgrade rebuild
    recoverable: the epoch-1007 index it was publishing into has no stamp
    table at all, and reading that absence as INDETERMINATE would condemn a
    perfectly healthy index instead of discarding a marker that never became
    live. When the epochs differ in the other direction, a newer binary reading
    an older destination, the same conclusion holds and the epoch gate refuses
    the destination anyway.
    """
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            epoch = int(conn.execute("PRAGMA user_version").fetchone()[0])
            if epoch != _cctally_core.STATS_INDEX_EPOCH:
                return None
            rows = conn.execute(
                "SELECT record_path FROM stats_publication_stamp"
            ).fetchall()
        finally:
            conn.close()
    except BaseException as exc:
        return exc
    if not rows:
        return None
    return [{"record_path": row[0]} for row in rows]


def in_place_publication_proven_predecessor(destination, state) -> bool:
    """Whether a PENDING in-place marker's publication provably never committed.

    True only on `PROVEN_PREDECESSOR`: the stamp was read and does not name
    this marker's record, so the live bytes are the untouched predecessor and
    the marker may be discarded. `MATCH` means the verdict is still owed, and
    `INDETERMINATE` fails closed — it must never collapse into either of the
    other two states, because discarding on an unreadable stamp is exactly the
    silent-acceptance class the publication transaction exists to close.

    Public because both discriminator sites consume it: the opener's
    `_cctally_store._pending_stats_publication_never_replaced` and this
    module's `_settle_prior_publication_verdict`.
    """
    import _lib_stats_publish as sp

    record_path = state.get("recordPath")
    verdict = sp.resolve_stamp(
        read_publication_stamp(destination),
        record_path if isinstance(record_path, str) else None,
    )
    return verdict == sp.STAMP_PROVEN_PREDECESSOR


def _stamp_identity_error(path, expected_record_path: str) -> "str | None":
    import _lib_stats_publish as sp

    verdict = sp.resolve_stamp(
        read_publication_stamp(path), expected_record_path
    )
    if verdict == sp.STAMP_MATCH:
        return None
    return (
        "published stats index does not carry this publication's stamp "
        f"({verdict}); expected {expected_record_path}"
    )


def validate_published_stats_index(
    path, high_water: "tuple[str, int] | None", *,
    expected_record_path: "str | None" = None,
) -> "str | None":
    """Validate an index on a FRESH read-only connection (#496 S1 F1).

    Returns None on success, or a short failure reason. The building
    connection wrote the pages it then validated, so it is not an independent
    witness to what reached the disk; this reopens the file instead. The
    mechanism is already proven by `stats_index_matches_journal_prefix`, which
    runs the same check on the same kind of connection.

    ``expected_record_path`` names the publication whose bytes these are meant
    to be, and the stamp row is verified against it (#496 S3 §5): the
    high-water alone answers "is this index a correct materialization of the
    journal prefix", not "is this index the generation THIS publication just
    installed". The in-place publisher passes it because it has just written
    that identity inside the publication transaction. The opener deliberately
    does NOT: it has already resolved the stamp as a three-state question, and
    folding that into a boolean validation error would turn an INDETERMINATE
    read into a settled `failed` verdict.

    Public because `stats_open_guarded` runs exactly this check when it
    resolves a pending publication marker.
    """
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            _validate_rebuilt_stats_index(conn, high_water)
        finally:
            conn.close()
    except BaseException as exc:
        return f"{type(exc).__name__}: {exc}"[:500]
    if expected_record_path is not None:
        return _stamp_identity_error(path, expected_record_path)
    return None


def _publication_marker_path(destination) -> pathlib.Path:
    return pathlib.Path(str(destination) + ".publication")


def _write_publication_marker(
    destination, record_path, *, started_at: str, scratch_path,
    status: str = "pending", error: "str | None" = None,
    prior: "dict | None" = None, mechanism: str = "replace",
) -> None:
    """Publish the durable marker a later opener honours (#496 S1 F1).

    Mirrors the existing `cache.db.repairing` marker idiom.
    `_atomic_write_private_json` writes at mode 0600 and fsyncs both the file
    and its parent directory.

    `scratchPath` records the exact index this publication was about to install.
    Across processes `os.replace` is the only thing that consumes a scratch, so
    its presence or absence on disk is an exact answer to "did this run replace
    the destination?" — which is what interrupted-rebuild recovery needs in
    order to tell a marker it supersedes from one whose verdict is still owed.
    (Within one process the claim is weaker; see
    `_cctally_store._pending_stats_publication_never_replaced`.)

    `mechanism` states which publication protocol this marker belongs to, so
    the opener SELECTS its discriminator instead of inferring one (#496 S3 §5).
    `replace` keeps the `scratchPath` proxy above, which remains exactly
    correct there. `in_place` attaches the scratch read-only and leaves it on
    disk whether the transaction committed or rolled back, so the proxy
    inverts and the publication's own `stats_publication_stamp` row answers
    instead.

    `priorFailure` carries a settled verdict this publication is about to
    overwrite, so a crash before `os.replace` cannot discard it — see
    `_settle_prior_publication_verdict`.
    """
    import _cctally_db

    payload = {
        "schemaVersion": 1,
        "status": status,
        "recordPath": str(record_path),
        "startedAtUtc": started_at,
        "scratchPath": str(scratch_path),
        "mechanism": mechanism,
    }
    if error is not None:
        payload["error"] = error
    if prior:
        payload["priorFailure"] = prior
    _cctally_db._atomic_write_private_json(
        _publication_marker_path(destination), payload
    )
    _fsync_dir(pathlib.Path(destination).parent)


def _read_publication_marker(destination) -> "dict | None":
    """The marker's state as a MAPPING, or None when no marker exists.

    Present-but-unusable bytes read as an empty mapping, for the reason given
    in `_cctally_store._read_stats_publication_marker`.
    """
    try:
        state = json.loads(_publication_marker_path(destination).read_text())
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return {}
    return state if isinstance(state, dict) else {}


def _pending_publication_owes_nothing(destination, state) -> bool:
    """Whether a PENDING marker's own publication never reached the live bytes.

    The marker STATES its mechanism, so the discriminator is selected rather
    than inferred (#496 S3 §5). `replace` keeps the `scratchPath` proxy, which
    is exactly correct there because across processes `os.replace` is the only
    thing that consumes a scratch. `in_place` attaches its scratch read-only
    and leaves it on disk whether the transaction committed or rolled back, so
    that proxy INVERTS and the publication's own stamp answers instead. Neither
    is generalized over the other.

    A marker written before the mechanism field existed reads as `replace`,
    which is what those binaries did.

    A replace marker with no usable scratch path proves neither outcome. It
    therefore owes a verdict: fail closed instead of discarding the marker as
    though the predecessor were proven.
    """
    if str(state.get("mechanism") or "replace") == "in_place":
        return in_place_publication_proven_predecessor(destination, state)
    scratch = state.get("scratchPath")
    return (
        isinstance(scratch, str)
        and bool(scratch)
        and pathlib.Path(scratch).exists()
    )


def _settle_prior_publication_verdict(destination) -> "dict | None":
    """Settle the verdict a PREVIOUS publication still owes, before this one
    overwrites the single marker slot (#496 S1 F1).

    `<db>.publication` is one file, so Phase 1 of a new publication destroys
    whatever the last one left there. `cmd_db_rebuild` takes maintenance
    EXCLUSIVE without opening the live database through `stats_open_guarded`,
    so a rebuild can legitimately begin while a pending marker still owes a
    verdict on an already-published, never-validated index. If this run then
    dies between its own marker write and its `os.replace`, the next opener
    sees a pending marker beside this run's own scratch, discards it as
    never-replaced, and accepts the earlier index having never validated it.

    Resolving is preferred over refusing to overwrite, because a refusal would
    wedge the one operation that repairs a bad index behind the marker that
    reports it. Returns the verdict to CARRY into this run's marker, or None
    when nothing is owed:

    - a `failed` marker is already settled and is carried verbatim;
    - a `pending` marker whose own publication provably never became live owes
      nothing about the live bytes of its own — but it may still be CARRYING an
      older run's verdict, which is passed through so a third consecutive
      crashed run cannot drop it;
    - any other `pending` marker is settled HERE, by validating the destination
      against its record's pinned high-water — the same check the opener would
      have run. Success clears it; failure is written to both the marker and
      the record before this run touches the destination, and is then carried
      forward.

    A marker that cannot be judged (no record, or no pinned high-water) is left
    to the opener's existing discard policy rather than wedging the rebuild.
    """
    import _cctally_db

    state = _read_publication_marker(destination)
    if not state:
        return None
    status = str(state.get("status") or "")
    if status == "failed":
        return state
    if status != "pending":
        return None
    if _pending_publication_owes_nothing(destination, state):
        # This marker owes nothing itself, but dropping what it carries would
        # lose an older run's verdict once a third run crashes the same way.
        carried = state.get("priorFailure")
        return carried if isinstance(carried, dict) and carried else None
    record_path = state.get("recordPath")
    record = None
    if isinstance(record_path, str):
        try:
            record = json.loads(pathlib.Path(record_path).read_text())
        except (OSError, ValueError):
            record = None
    if not isinstance(record, dict) or "highWater" not in record:
        return None
    raw = record.get("highWater")
    high_water = (
        (str(raw[0]), int(raw[1]))
        if isinstance(raw, (list, tuple)) and len(raw) == 2
        else None
    )
    error = validate_published_stats_index(destination, high_water)
    if error is None:
        _remove_publication_marker(destination)
        return None
    settled = dict(state)
    settled.update({"status": "failed", "error": error})
    # Durable BEFORE this run touches the destination: a crash between here and
    # the marker this run is about to write must still leave the verdict.
    _cctally_db._atomic_write_private_json(
        _publication_marker_path(destination), settled
    )
    _fsync_dir(pathlib.Path(destination).parent)
    record.update({
        "status": "failed",
        "postPublicationValidation": {"ok": False, "error": error},
    })
    try:
        _write_rebuild_record(record_path, record)
    except OSError:
        pass
    # #496 exists partly because corruption gets MISATTRIBUTED, so the wording
    # must not accuse an earlier publication of failing a check that never ran.
    # A destination that cannot be read fails this validation for a reason that
    # is not evidence about the publication: the stamp read is INDETERMINATE
    # and the high-water check then trips on the unrelated damage.
    unreadable = _cctally_db._is_sqlite_corruption_error(error) or error.startswith(
        ("DatabaseError:", "OperationalError:", "InterfaceError:", "sqlite3.")
    )
    if unreadable:
        print(
            "[stats] an earlier stats.db publication was interrupted before it "
            "could validate what it published, and that check could not be "
            f"completed because the index could not be read: {error}. The read "
            "failure is not evidence about that publication. Rebuild record: "
            f"{record_path}.",
            file=sys.stderr,
        )
    else:
        print(
            "[stats] an earlier stats.db publication was interrupted before it "
            f"could validate what it published, and it FAILED that check: "
            f"{error}. Rebuild record: {record_path}.",
            file=sys.stderr,
        )
    return settled


def _remove_publication_marker(destination) -> None:
    try:
        _publication_marker_path(destination).unlink()
    except FileNotFoundError:
        pass
    _fsync_dir(pathlib.Path(destination).parent)


def _restore_prior_publication_marker(destination, prior) -> None:
    """Undo this run's pre-commit marker without dropping an older verdict."""
    if isinstance(prior, dict) and prior:
        import _cctally_db

        _cctally_db._atomic_write_private_json(
            _publication_marker_path(destination), prior
        )
        _fsync_dir(pathlib.Path(destination).parent)
        return
    _remove_publication_marker(destination)


def _write_rebuild_record(path, payload: dict) -> None:
    import _cctally_db

    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    _cctally_db._atomic_write_private_json(path, payload)


def _forensics_shape_token(forensics_path) -> "str | None":
    if not forensics_path:
        return None
    try:
        bundle = json.loads(pathlib.Path(forensics_path).read_text())
    except (OSError, ValueError):
        return None
    damage = bundle.get("damage")
    return damage.get("shapeToken") if isinstance(damage, dict) else None


def _scan_stats_damage(path) -> dict:
    """Describe one stats family member by reading its bytes. Never raises."""
    try:
        import _lib_stats_damage

        return _lib_stats_damage.describe_damage(integrity_rows=None, path=path)
    except Exception as exc:  # noqa: BLE001 — enrichment never breaks a rebuild
        return {
            "schemaVersion": 1,
            "method": "unavailable",
            "findings": [],
            "shapeToken": "none",
            "reason": f"{type(exc).__name__}: {exc}"[:200],
        }


def _binary_version() -> "str | None":
    """The running binary's released version, or None when it cannot be read.

    One implementation, in `_cctally_db`, shared with the incident manifests
    the quarantine path writes (#496 S6 §4.2).
    """
    import _cctally_db

    return _cctally_db._binary_version()


def _preserve_stats_family_for_cutover(
    path: pathlib.Path, *, context: RebuildContext,
) -> pathlib.Path:
    """Durably cold-quarantine the old family before physical replacement."""
    import _cctally_db

    path = pathlib.Path(path)
    members = [
        pathlib.Path(str(path) + suffix).name
        for suffix in ("-journal", "-wal", "-shm", "")
        if pathlib.Path(str(path) + suffix).exists()
    ]
    if not members:
        raise OSError(f"no database family exists to preserve at {path}")
    family_sizes = {}
    for name in members:
        try:
            family_sizes[name] = path.with_name(name).stat().st_size
        except OSError:
            family_sizes[name] = None
    preserved_user_version = _cctally_db._read_user_version_header(path)
    incident = _cctally_db.quarantine_db_family(
        path,
        strict=True,
        context=_cctally_db.quarantine_context(
            trigger=context.trigger,
            trigger_error=context.trigger_error,
            forensics_path=context.forensics_path,
        ),
    )
    manifest_path = incident / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest.update({
        "cutoverProtocol": "cold-quarantine-then-replace-v2",
        "trigger": context.trigger,
        "triggerError": context.trigger_error,
        "forensicsPath": context.forensics_path,
        "rebuildRecordPath": context.record_path,
        "binaryVersion": _binary_version(),
        "binaryEpoch": _cctally_core.STATS_INDEX_EPOCH,
        "sqliteRuntimeVersion": sqlite3.sqlite_version,
        "preservedUserVersion": preserved_user_version,
        "familySizes": family_sizes,
        "damage": {
            "preserved": _scan_stats_damage(incident / path.name),
            "postCheckpoint": None,
            "checkpointOutcome": "not_applicable_cold_quarantine",
        },
    })
    _cctally_db._atomic_write_private_json(manifest_path, manifest)
    _fsync_dir(incident)
    return incident


#: Set on the exception a failed in-place publication raises, so the caller can
#: read the phase it had reached. "The transaction raised" is not a safe
#: discriminator: a failure before the commit can roll back while a failure
#: after it cannot, and a commit-time I/O error leaves the outcome unknown.
_PUBLICATION_PHASE_ATTR = "_cctally_publication_phase"


def publication_phase_of(exc) -> "str | None":
    """The publication phase ``exc`` was raised in, or None when unrecorded."""
    return getattr(exc, _PUBLICATION_PHASE_ATTR, None)


def _open_publication_connection(destination) -> sqlite3.Connection:
    """Open the LIVE destination for an in-place publish.

    `stats_open_guarded` skips its own flock when the caller already holds
    stats maintenance, which every production trigger does. Interrupted-rebuild
    recovery is suppressed because this run's own `.rebuilding-*` scratch is on
    disk right now and is not an interruption to recover from.

    `stats_open_guarded` does NOT apply connection policy — `open_db` does that
    separately — so the busy timeout, rollback journal mode and durability are
    applied here rather than assumed.

    The connection is opened with `uri=True` because the publisher ATTACHes the
    scratch through a `file:...?mode=ro` URI. SQLite honours a URI filename in
    `ATTACH` only when the main connection carries `SQLITE_OPEN_URI`, or when
    the library happens to be built with `SQLITE_USE_URI`. Relying on the
    latter would make the read-only attach ambient rather than guaranteed.
    """
    import _cctally_store

    conn = _cctally_store.stats_open_guarded(
        pathlib.Path(destination),
        # #778: forward the opener's `cached_statements=0`.
        connect=lambda path, **kw: sqlite3.connect(
            pathlib.Path(path).resolve().as_uri(), uri=True, **kw
        ),
        recover_interruptions=False,
    )
    try:
        # #901 §4.7 does not enumerate this writer, so it keeps SQLite's
        # default temp store: the publication rewrites whole relations inside
        # one transaction, and an in-memory statement journal for that would
        # be proportional to the index.
        _cctally_store.apply_policy(conn, "stats", memory_temp_store=False)
    except BaseException:
        try:
            conn.close()
        except Exception:
            pass
        raise
    return conn


def _carry_sqlite_sequence(conn: sqlite3.Connection) -> None:
    """Install the scratch's AUTOINCREMENT watermarks, not the copy's.

    A table-by-table row copy sets each counter to `max(rowid)`, whereas
    `os.replace` publishes the scratch's `sqlite_sequence` verbatim. Measured on
    SQLite 3.53.4: a scratch with `max(id)=6` and a counter of 10 — the shape
    produced whenever the fold inserts rows and later deletes them, as the
    `five_hour_block_close` fold's exact-child DELETE/INSERT does — published a
    counter of 6, and the next insert took id 7, an id a deleted row had
    already used.

    Delete-then-insert rather than update, because `DROP TABLE` removes the
    table's `sqlite_sequence` row and `CREATE TABLE` does not put one back, so
    an UPDATE has nothing of its own to act on. Measured on SQLite 3.53.4, a
    zero-row `INSERT ... SELECT` does create the row with seq 0 — so on that
    version an UPDATE would in fact land — but that is an undocumented
    implementation detail rather than a contract, and silently losing an
    AUTOINCREMENT watermark hands out an id a deleted row already used.
    """
    present = conn.execute(
        "SELECT (SELECT 1 FROM src.sqlite_schema WHERE type = 'table' "
        "AND name = 'sqlite_sequence'), "
        "(SELECT 1 FROM main.sqlite_schema WHERE type = 'table' "
        "AND name = 'sqlite_sequence')"
    ).fetchone()
    if present is None or present[0] is None or present[1] is None:
        return
    rows = conn.execute("SELECT name, seq FROM src.sqlite_sequence").fetchall()
    for name, seq in rows:
        conn.execute("DELETE FROM main.sqlite_sequence WHERE name = ?", (name,))
        conn.execute(
            "INSERT INTO main.sqlite_sequence (name, seq) VALUES (?, ?)",
            (name, seq),
        )


def _publish_generation_in_place(
    conn: sqlite3.Connection, scratch, *, record_path, started_at: str
) -> str:
    """Install the validated scratch's generation into the LIVE database.

    Returns the terminating phase. The whole swap is ONE `BEGIN IMMEDIATE`, so
    a reader inside a transaction keeps the generation it opened on, an
    abandoned attempt leaves the prior generation live and sound, and
    `PRAGMA user_version` flips atomically at the commit.
    """
    import _lib_stats_publish as sp

    if int(conn.execute("PRAGMA foreign_keys").fetchone()[0]) != 0:
        # `apply_policy` never enables foreign keys and the schema documents
        # them as enforcement-off, so the derived-FK seam for
        # `five_hour_milestones.block_id` is a fold ordering contract rather
        # than an enforced constraint. Assert that rather than depend on it
        # silently, so a future change that turns them on fails loudly here.
        raise JournalError(
            "stats publication requires foreign_keys=0; the schema's derived-FK "
            "seam is a fold ordering contract, not an enforced constraint"
        )
    resolved = pathlib.Path(scratch).resolve()
    conn.execute("ATTACH DATABASE ? AS src", (resolved.as_uri() + "?mode=ro",))
    attached = conn.execute(
        "SELECT file FROM pragma_database_list WHERE name = 'src'"
    ).fetchone()
    if attached is None or pathlib.Path(str(attached[0])) != resolved:
        # A connection without SQLITE_OPEN_URI treats the URI as a literal
        # filename and silently attaches a new, EMPTY database under that name.
        # Publishing from it would install an empty generation, so the identity
        # of what was attached is checked rather than assumed.
        try:
            conn.execute("DETACH DATABASE src")
        except Exception:
            pass
        raise JournalError(
            "stats publication attached the wrong file as its scratch: "
            f"expected {resolved}, got {attached[0] if attached else '<none>'}"
        )
    phase = sp.PRE_COMMIT
    try:
        try:
            conn.execute("BEGIN IMMEDIATE")
            # Both schemas are read INSIDE the transaction, so the drop list
            # describes the generation actually being retired.
            src_objects = conn.execute(
                "SELECT type, name, sql FROM src.sqlite_schema"
            ).fetchall()
            dest_objects = conn.execute(
                "SELECT type, name, sql FROM main.sqlite_schema"
            ).fetchall()
            plan = sp.plan_generation_swap(dest_objects, src_objects)
            if plan.rejected:
                raise JournalError(
                    "stats publication cannot copy unsupported object(s): "
                    + ", ".join(plan.rejected)
                )
            for statement in plan.drop_statements:
                conn.execute(statement)
            for statement in plan.create_table_statements:
                conn.execute(statement)
            for name in plan.copy_tables:
                conn.execute(
                    f'INSERT INTO main."{name}" SELECT * FROM src."{name}"'
                )
            for statement in plan.create_index_statements:
                conn.execute(statement)
            _carry_sqlite_sequence(conn)
            epoch = int(conn.execute("PRAGMA src.user_version").fetchone()[0])
            if epoch != _cctally_core.STATS_INDEX_EPOCH:
                # `read_publication_stamp`'s entire short-circuit rests on the
                # claim that a committed publication always leaves the
                # destination at THIS binary's epoch. Upstream validation
                # already guarantees the scratch carries it; asserting it here
                # costs nothing and turns the argument into an invariant.
                raise JournalError(
                    "stats publication refuses to stamp a scratch at index "
                    f"epoch {epoch}; this binary builds "
                    f"{_cctally_core.STATS_INDEX_EPOCH}"
                )
            conn.execute(f"PRAGMA main.user_version={epoch:d}")
            # The publication's own identity, committed atomically with the
            # content and the epoch it describes (#496 S3 §5).
            stamped_at = _utc_iso_now()
            conn.execute("DELETE FROM main.stats_publication_stamp")
            conn.execute(
                "INSERT INTO main.stats_publication_stamp "
                "(record_path, started_at_utc, stamped_at_utc) VALUES (?, ?, ?)",
                (str(record_path), started_at, stamped_at),
            )
            # Spec §7 case 5 asks for a failure BETWEEN the publication-stamp
            # write and the selector-identity write, so the seam sits here
            # rather than after both. An injection after both still established
            # the property, but it exercised a different interleaving than the
            # one the spec names.
            _stats_rebuild_test_pause("publication_before_commit")
            # The SAME identity onto the durable selector row, in the SAME
            # transaction (#496 S5b §3.4). The scratch was built before this
            # stamp existed, so a row populated there cannot carry the identity
            # it will publish under; writing it here is what lets a live tick
            # prove its durable state belongs to the generation it is reading.
            #
            # The existence probe is not tolerance for a missing table on a real
            # generation — `_REBUILD_REQUIRED_TABLES` makes validation refuse a
            # scratch that lacks it. This function publishes whatever schema its
            # scratch carries, and the publication-protocol tests build minimal
            # synthetic generations that legitimately have no selector state.
            if conn.execute(
                "SELECT 1 FROM main.sqlite_schema WHERE type='table' "
                "AND name='journal_selector_state'"
            ).fetchone() is not None:
                conn.execute(
                    "UPDATE main.journal_selector_state "
                    "SET generation_record_path = ?, "
                    "generation_stamped_at_utc = ?",
                    (str(record_path), stamped_at),
                )
            phase = sp.COMMIT_UNKNOWN
            conn.commit()
            phase = sp.COMMITTED
            _stats_rebuild_test_pause("publication_after_commit_before_detach")
        except BaseException as exc:
            if phase == sp.PRE_COMMIT:
                try:
                    conn.rollback()
                except Exception:
                    pass
            try:
                setattr(exc, _PUBLICATION_PHASE_ATTR, phase)
            except Exception:  # pragma: no cover — some exceptions are frozen
                pass
            raise
    finally:
        # DETACH cannot run inside a transaction, so this is best-effort: a
        # failure that left one open is already being raised.
        try:
            conn.execute("DETACH DATABASE src")
        except Exception:
            pass
    return phase


#: A DELETE-mode in-place publication can temporarily hold a rollback journal
#: roughly the size of the live generation. Keep additional headroom for
#: freelist churn and for cold-quarantining a corrupt destination.
_PUBLICATION_ROLLBACK_PROJECTION = 1.25


def _free_disk_bytes(directory) -> int:
    """Free bytes on the filesystem holding ``directory`` (mockable in tests)."""
    import _cctally_db

    return _cctally_db._free_disk_bytes(directory)


def _db_family_bytes(path) -> int:
    total = 0
    for suffix in ("", "-journal", "-wal", "-shm"):
        try:
            total += pathlib.Path(str(path) + suffix).stat().st_size
        except OSError:
            pass
    return total


def _publication_required_free_bytes(scratch, destination) -> int:
    """Conservative free-space floor for publishing ``scratch``.

    The live attempt can add a database-sized rollback journal while the
    scratch still exists, and a corrupt destination may then require a cold
    quarantine move before replacement.
    """
    scratch_bytes = _db_family_bytes(scratch)
    return (
        int(scratch_bytes * _PUBLICATION_ROLLBACK_PROJECTION)
        + _db_family_bytes(destination)
    )


def _preflight_publication_space(scratch, destination) -> None:
    """Abort before any live mutation when the disk cannot hold the publish.

    Aborting is deliberately NOT a reason to fall back to replacement: a full
    disk leaves a perfectly good generation live, and physically replacing it
    is exactly the outcome §12 refuses.
    """
    parent = pathlib.Path(destination).parent
    needed = _publication_required_free_bytes(scratch, destination)
    try:
        free = _free_disk_bytes(parent)
    except OSError as exc:  # pragma: no cover — statvfs failing is exotic
        raise JournalError(
            f"could not determine free space on {parent} before publishing "
            f"the rebuilt stats index: {exc}"
        ) from exc
    if free < needed:
        raise JournalError(
            "publishing the rebuilt stats index needs about "
            f"{needed / (1024 * 1024):.1f} MB free on {parent}, but only "
            f"{free / (1024 * 1024):.1f} MB is available. The existing index "
            "is untouched; free space and retry."
        )


#: Returned by the in-place publisher when the destination cannot be operated
#: on structurally and physical replacement is the sanctioned fallback.
_FALL_BACK = object()


def _publish_stats_index_in_place(
    *, scratch, destination, context, high_water, record, fire_before_swap,
    prior,
):
    """Publish transactionally into the live file (#496 S3 §4).

    Returns `None` on success (an in-place publish never preserves, so there is
    no incident directory), or `_FALL_BACK` when physical replacement is the
    sanctioned response.
    """
    import _cctally_store
    import _lib_stats_publish as sp

    try:
        conn = _open_publication_connection(destination)
    except BaseException as exc:
        if sp.may_fall_back_to_replacement(exc):
            print(
                "[rebuild] the live stats index cannot be opened "
                f"({exc}); publishing by replacement instead",
                file=sys.stderr,
            )
            return _FALL_BACK
        _remove_db_family(scratch)
        _fsync_dir(pathlib.Path(destination).parent)
        raise

    # Readability is not structural health. An integrity failure may consist
    # only of pages which no sqlite_schema object and no freelist entry names.
    # The table-by-table in-place swap cannot discover or reclaim such pages,
    # so publishing into that file would preserve the damage and fail its
    # post-publication verdict forever. Use the independently validated scratch
    # as a physical replacement before any live mutation instead.
    try:
        destination_integrity = [
            str(row[0]) for row in conn.execute("PRAGMA integrity_check")
        ]
    except BaseException as exc:
        try:
            conn.close()
        except Exception:
            pass
        if sp.may_fall_back_to_replacement(exc):
            print(
                "[rebuild] the live stats index failed its integrity probe "
                f"({exc}); publishing by replacement instead",
                file=sys.stderr,
            )
            record["inPlaceAttempt"] = {
                "phase": sp.PRE_COMMIT,
                "stage": "destination_integrity",
                "error": f"{type(exc).__name__}: {exc}"[:500],
            }
            return _FALL_BACK
        _remove_db_family(scratch)
        _fsync_dir(pathlib.Path(destination).parent)
        raise
    if destination_integrity != ["ok"]:
        try:
            conn.close()
        except Exception:
            pass
        print(
            "[rebuild] the live stats index failed integrity_check; "
            "publishing by replacement instead",
            file=sys.stderr,
        )
        record["inPlaceAttempt"] = {
            "phase": sp.PRE_COMMIT,
            "stage": "destination_integrity",
            "error": "destination failed integrity_check",
        }
        return _FALL_BACK

    started_at = _utc_iso_now()
    record_path = pathlib.Path(context.record_path)
    live = dict(record)
    live.update({
        "status": "pending",
        "startedAtUtc": started_at,
        "completedAtUtc": None,
        # An in-place publish never preserves. Preservation is a consequence of
        # destroying a file; `db backup --db stats` is the supported snapshot.
        "incidentPath": None,
        "damageShapeTokens": None,
        "postPublicationValidation": None,
        "publicationMechanism": "in_place",
    })
    try:
        fire_before_swap()
        # Phase 1 of the publication transaction: the record and then the
        # marker, each fsynced, BEFORE any live byte changes.
        _write_rebuild_record(record_path, live)
        _stats_rebuild_test_pause("publication_before_marker")
        _write_publication_marker(
            destination, record_path, started_at=started_at,
            scratch_path=scratch, prior=prior, mechanism="in_place",
        )
        _stats_rebuild_test_pause("rebuild_before_cutover")
        _publish_generation_in_place(
            conn, scratch, record_path=record_path, started_at=started_at,
        )
    except BaseException as exc:
        # Rollback, detach and CLOSE are all mandatory before any fallback: the
        # drain gate is a whole-system handle scan, and this connection would
        # either fail it or hollow out the invariant it exists to enforce.
        try:
            conn.close()
        except Exception:
            pass
        # A healthy readable destination is never physically replaced merely
        # because its transactional publication was busy or failed. Physical
        # replacement is reserved for an absent or integrity-corrupt main.
        phase = publication_phase_of(exc)
        if phase is None or phase == sp.PRE_COMMIT:
            live["status"] = "failed"
            live["completedAtUtc"] = _utc_iso_now()
            live["publicationError"] = f"{type(exc).__name__}: {exc}"[:500]
            _write_rebuild_record(record_path, live)
            # The live generation did not change. Remove this run's marker, but
            # restore any verdict it was carrying for an earlier generation;
            # otherwise a busy/pre-commit failure would erase the load-bearing
            # publication failure that this run settled before Phase 1.
            _restore_prior_publication_marker(destination, prior)
            _remove_db_family(scratch)
            _fsync_dir(pathlib.Path(destination).parent)
        raise

    try:
        conn.close()
    except Exception:
        pass
    # §9.2 (#496 S6 F23): the in-place publisher never touches the destination
    # file's mode — it mutates objects inside it — so a family that was 0644
    # before the publication is still 0644 after it.
    _cctally_store._harden_stats_family(destination)
    _stats_rebuild_test_pause("rebuild_after_publication_replace")

    # Phase 2: validate the bytes that are now live, on a connection that never
    # saw them being written. The expected publication identity goes with it:
    # the high-water alone cannot distinguish this generation from an equally
    # journal-consistent one some other run installed.
    post_error = validate_published_stats_index(
        destination, high_water, expected_record_path=str(record_path),
    )

    # Kept as an additive compatibility field in retained rebuild records. The
    # live protocol no longer calls a WAL checkpoint; DELETE/FULL commits are
    # durable before control returns and SQLite owns any transient `-journal`.
    live["publicationCheckpoint"] = "not_applicable_rollback_journal"
    live["postPublicationValidation"] = {
        "ok": post_error is None, "error": post_error,
    }
    live["completedAtUtc"] = _utc_iso_now()
    live["status"] = "ok" if post_error is None else "failed"
    _write_rebuild_record(record_path, live)
    if post_error is not None:
        # The scratch is deliberately NOT removed here: it is the last
        # independently validated copy of this generation, and the live bytes
        # just failed.
        _write_publication_marker(
            destination, record_path, started_at=started_at,
            scratch_path=scratch, status="failed", error=post_error,
            mechanism="in_place",
        )
        raise JournalError(
            "published stats index failed post-publication validation: "
            f"{post_error}; rebuild record: {record_path}"
        )
    _stats_rebuild_test_pause("publication_after_verdict_before_marker_removal")
    _remove_publication_marker(destination)
    # Removal follows verdict settlement. A surviving `.rebuilding-*` family is
    # classified FIRST by the next opener and would route this healthy index
    # through interrupted-rebuild recovery.
    _stats_rebuild_test_pause("publication_before_scratch_removal")
    _remove_db_family(scratch)
    _fsync_dir(pathlib.Path(destination).parent)
    return None


def _stamp_replace_scratch(scratch, *, record_path, started_at: str) -> str:
    """Write a replace publication's identity into its closed scratch (#949).

    Returns the `stamped_at` it wrote. The replace mechanism publishes by
    `os.replace`, so whatever identity the live bytes carry must already be in
    the scratch: nothing writes either identity on the destination after the
    swap. Without this the replaced index had no `stats_publication_stamp` row
    and a NULL selector generation identity, so every later
    `_selector_generation_matches` answered False, the durable selector stopped
    advancing, and the next rebuild reported `selectorDesynchronized`.

    One transaction on the scratch's OWN connection writes both identities with
    ONE `stamped_at`, exactly as `_publish_generation_in_place` does on the live
    file, and `started_at` is Phase 1's value unchanged. The scratch must
    already be in rollback-journal mode, and this never switches it: a WAL
    family here would be renamed away from its sidecars by the replace.
    `synchronous=FULL` makes the commit durable before the swap, which the
    caller then proves on a fresh read-only connection.
    """
    resolved = pathlib.Path(scratch).resolve()
    conn = sqlite3.connect(
        resolved.as_uri() + "?mode=rw", uri=True, isolation_level=None)
    try:
        mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0])
        if mode.lower() != "delete":
            raise JournalError(
                "replace publication refuses to stamp a scratch in journal "
                f"mode {mode!r}; the stats index is a rollback-journal "
                "generation"
            )
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute("BEGIN IMMEDIATE")
        try:
            epoch = int(conn.execute("PRAGMA user_version").fetchone()[0])
            if epoch != _cctally_core.STATS_INDEX_EPOCH:
                # The same invariant the in-place stamp asserts:
                # `read_publication_stamp` short-circuits any other epoch.
                raise JournalError(
                    "replace publication refuses to stamp a scratch at index "
                    f"epoch {epoch}; this binary builds "
                    f"{_cctally_core.STATS_INDEX_EPOCH}"
                )
            stamped_at = _utc_iso_now()
            conn.execute("DELETE FROM stats_publication_stamp")
            conn.execute(
                "INSERT INTO stats_publication_stamp "
                "(record_path, started_at_utc, stamped_at_utc) VALUES (?, ?, ?)",
                (str(record_path), started_at, stamped_at),
            )
            # The existence probe mirrors `_publish_generation_in_place`:
            # validation already refuses a real scratch without the table, and
            # the publication-protocol tests build minimal generations.
            if conn.execute(
                "SELECT 1 FROM sqlite_schema WHERE type='table' "
                "AND name='journal_selector_state'"
            ).fetchone() is not None:
                conn.execute(
                    "UPDATE journal_selector_state "
                    "SET generation_record_path = ?, "
                    "generation_stamped_at_utc = ?",
                    (str(record_path), stamped_at),
                )
            conn.execute("COMMIT")
        except BaseException:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
    finally:
        conn.close()
    return stamped_at


def _publish_rebuilt_stats_index(
    *,
    scratch: pathlib.Path,
    destination: pathlib.Path,
    preserve_existing: bool,
    context: RebuildContext,
    high_water: "tuple[str, int] | None",
    record: dict,
    before_swap=None,
) -> "pathlib.Path | None":
    """Publish one validated, closed, sidecar-free scratch index.

    In-place transactional publication is the mechanism (#496 S3). Physical
    replacement is the fallback, taken when the destination cannot be operated
    on structurally or fails an integrity check. The mechanism is chosen
    against the destination in front of this run, not by the trigger that
    reached it: readability alone does not prove that an object-level swap can
    reclaim every damaged page.

    Publication is a two-phase durable transaction (#496 S1 F1) under either
    mechanism. A published file carries the current epoch, so `open_db`'s
    zero-DDL fast path returns it with no validation and a post-publication
    failure that only RAISED would leave a known-bad index accepted by every
    later command. The record and the marker are what make the verdict outlive
    this process.
    """
    import _cctally_store

    # Read-only, and first: a short disk must abort while the destination is
    # still untouched, not part-way through a publication.
    _preflight_publication_space(scratch, destination)

    # A marker already beside the destination may still owe a verdict on bytes
    # that are live right now. Settle it BEFORE Phase 1 overwrites the only
    # marker slot, while the destination is still exactly what that publication
    # left there.
    prior = _settle_prior_publication_verdict(destination)

    # The `before_swap` seam fires ONCE, for either mechanism: it is the
    # `db rederive` crash seam, and a fallback must not re-enter it.
    fired = []

    def fire_before_swap() -> None:
        if before_swap is not None and not fired:
            fired.append(True)
            before_swap()

    legacy_wal = _cctally_store._stats_legacy_wal_family_present(destination)
    skip_in_place = False
    if legacy_wal:
        blocked = _cctally_store._stats_family_drained(destination)
        if blocked is not None:
            raise JournalError(
                "stats.db rollback-journal transition declined: "
                f"{blocked}. Stop and restart the dashboard and every older "
                "cctally process, then retry; the legacy WAL family is "
                "untouched."
            )
        import _lib_stats_wal

        legacy_evidence = _lib_stats_wal.inspect_wal_index_family(destination)
        verdict = legacy_evidence.get("verdict")
        skip_in_place = _lib_stats_wal.is_incoherent_wal_index(legacy_evidence)
        if not skip_in_place and verdict not in {
            "coherent", "wal_absent", "wal_empty"
        }:
            raise JournalError(
                "stats.db rollback-journal transition could not prove the "
                f"legacy WAL family safe ({verdict or 'unknown'}). The family "
                "is untouched; stop and restart the dashboard and every older "
                "cctally process, then retry."
            )

    if pathlib.Path(destination).exists() and not skip_in_place:
        published = _publish_stats_index_in_place(
            scratch=scratch, destination=destination, context=context,
            high_water=high_water, record=record,
            fire_before_swap=fire_before_swap, prior=prior,
        )
        if published is not _FALL_BACK:
            return published

    family_exists = any(
        pathlib.Path(str(destination) + suffix).exists()
        for suffix in ("", "-journal", "-wal", "-shm")
    )
    incident = None
    damage_tokens = None
    if family_exists:
        blocked = _cctally_store._stats_family_drained(destination)
        if blocked is not None:
            raise JournalError(f"stats.db cutover declined: {blocked}")
        _cctally_store._stats_storm_test_pause("stats_replace_drained")
        fire_before_swap()
        # Close the exact TOCTOU seam #538 reproduced: the first scan is not a
        # proof once a pre-transition dashboard can open after it. Re-check at
        # the destructive edge, before moving even one family member.
        blocked = _cctally_store._stats_family_drained(destination)
        if blocked is not None:
            raise JournalError(
                "stats.db cold recovery declined after a new reader appeared: "
                f"{blocked}. Stop and restart the dashboard and every older "
                "cctally process, then retry; no family member was moved."
            )
        if preserve_existing:
            incident = _preserve_stats_family_for_cutover(
                destination, context=context
            )
            damage = json.loads(
                (incident / "manifest.json").read_text()
            ).get("damage") or {}
            damage_tokens = {
                "forensics": _forensics_shape_token(context.forensics_path),
                "preserved": (damage.get("preserved") or {}).get("shapeToken"),
                "postCheckpoint": None,
                "checkpointOutcome": damage.get("checkpointOutcome"),
            }
        else:
            _remove_db_family(destination)
    else:
        fire_before_swap()

    # Phase 1 of the publication transaction: the record and then the marker,
    # each fsynced, BEFORE the replacement becomes visible.
    started_at = _utc_iso_now()
    record = dict(record)
    record.update({
        "status": "pending",
        "startedAtUtc": started_at,
        "completedAtUtc": None,
        "incidentPath": str(incident) if incident is not None else None,
        "damageShapeTokens": damage_tokens,
        "postPublicationValidation": None,
        "publicationMechanism": "replace",
    })
    record_path = pathlib.Path(context.record_path)
    _write_rebuild_record(record_path, record)
    _write_publication_marker(
        destination, record_path, started_at=started_at, scratch_path=scratch,
        prior=prior, mechanism="replace",
    )

    _stats_rebuild_test_pause("rebuild_before_cutover")
    # #949: the publication's identity goes INTO the scratch before the swap,
    # because `os.replace` is the commit point of this mechanism and nothing
    # writes either identity on the destination afterwards. A failure here
    # raises while the scratch is still present, which the marker's
    # `scratchPath` discriminator reads as "never replaced".
    _stamp_replace_scratch(
        scratch, record_path=record_path, started_at=started_at)
    stamp_error = _stamp_identity_error(scratch, str(record_path))
    if stamp_error is not None:
        raise JournalError(
            f"replace publication could not prove its scratch stamp: "
            f"{stamp_error}"
        )
    _assert_stats_wal_sidecars_absent(scratch, phase="replace stamp")
    _stats_rebuild_test_pause("replace_after_stamp_before_swap")
    # §9.2 (#496 S6 F23): the scratch is closed and about to BECOME the
    # destination, so hardening it here is what makes the replacement private
    # from the instant it is visible under the live name. `os.replace` carries
    # the source inode's mode across; a chmod after the rename would leave a
    # window in which the live index was world-readable.
    _cctally_store._harden_stats_family(scratch)
    os.replace(str(scratch), str(destination))
    _fsync_dir(destination.parent)
    _stats_rebuild_test_pause("rebuild_after_publication_replace")

    # Phase 2: validate the bytes that are now live, on a connection that never
    # saw them being written — and, since #949, that they carry THIS
    # publication's stamp.
    post_error = validate_published_stats_index(
        destination, high_water, expected_record_path=str(record_path))
    _cctally_store._harden_stats_family(destination)
    _assert_stats_wal_sidecars_absent(
        destination, phase="post-publication validation"
    )

    record["postPublicationValidation"] = {
        "ok": post_error is None,
        "error": post_error,
    }
    record["completedAtUtc"] = _utc_iso_now()
    record["status"] = "ok" if post_error is None else "failed"
    _write_rebuild_record(record_path, record)
    if post_error is not None:
        # No rollback is possible: the old family is already quarantined, and
        # restoring it would republish a file known to be corrupt. Any carried
        # prior verdict is dropped here on purpose: `os.replace` succeeded, so
        # the bytes it judged are gone and THIS failure is the live one.
        _write_publication_marker(
            destination, record_path, started_at=started_at,
            scratch_path=scratch, status="failed", error=post_error,
            mechanism="replace",
        )
        raise JournalError(
            "published stats index failed post-publication validation: "
            f"{post_error}; rebuild record: {record_path}"
        )
    _remove_publication_marker(destination)
    return incident


def _decoded_quota_stream(quota_raw, cutover_claude, counters=None):
    """Decode and normalize retained observation bytes ONE AT A TIME.

    Peak heap therefore holds one record rather than the whole population.
    Normalization runs HERE, on the record decoded from the retained bytes: a
    dict normalized during the router pass is discarded with the pass, so
    stamping it there would be lost and every legacy observation would
    re-materialize with a NULL account_key. A Codex legacy line maps to
    `unattributed` regardless of the cutover value, so this does not depend on
    capture ordering (#496 S4 §6.3).
    """
    for raw in quota_raw:
        if counters is not None:
            counters["lines"] += 1
            counters["bytes"] += len(raw) + 1
        record = _lib_journal.decode_line(raw)
        if record is None:  # pragma: no cover — retained bytes decoded once already
            continue
        if counters is not None:
            counters["decodes"] += 1
        _normalize_legacy_account_stamp(record, cutover_claude)
        yield record


#: Every field the rebuild's F11 fast path needs, captured from ONE read-only
#: snapshot so the certificate and the sequence it is validated against cannot
#: come from two different cache states.
#:
#: ``conn`` is that snapshot's connection, and it is returned still inside its
#: read transaction. Under WAL a read transaction's snapshot is fixed at its
#: first read, so a caller that keeps it open sees the SAME cache state for
#: every later read — which is what lets §4.4's projection bundle be captured
#: from the snapshot the coverage verdict was decided against, rather than from
#: a second connection opened later.
_CoverageSnapshot = collections.namedtuple(
    "_CoverageSnapshot", ("certificate", "physical_seq", "conn"))


def _close_coverage_snapshot(snapshot) -> None:
    """End the snapshot's read transaction and close it. Never raises."""
    if snapshot is None or snapshot.conn is None:
        return
    try:
        snapshot.conn.rollback()
    except sqlite3.Error:
        pass
    try:
        snapshot.conn.close()
    except sqlite3.Error:
        pass


def _read_coverage_snapshot(cache_path) -> "_CoverageSnapshot | None":
    """The stored coverage certificate and physical sequence, in one `BEGIN`.

    Read-only and WAL, so it takes NO writer flock and blocks no writer — which
    is the whole point of the fast path it feeds. Two separate reads could see
    a certificate from before a writer's transaction and a sequence from after
    it, which would validate a certificate the writer had just superseded.

    **The transaction is left OPEN and the caller owns closing it.** Committing
    here would release the snapshot, and §4.4 requires the source roots, the
    observations and the ledger state to come from the same one. Every caller
    goes through `_close_coverage_snapshot`.

    Any failure answers None, and None means replay. Every degraded state here
    falls back silently (spec §6.3).
    """
    import _cctally_cache
    try:
        conn = sqlite3.connect(
            f"file:{cache_path}?mode=ro", uri=True, timeout=5.0)
    except sqlite3.Error:
        return None
    try:
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("BEGIN")
        certificate = _cctally_cache.load_codex_journal_coverage_certificate(conn)
        row = conn.execute(
            "SELECT value FROM cache_meta "
            "WHERE key='codex_physical_mutation_seq'"
        ).fetchone()
    except sqlite3.Error:
        _close_coverage_snapshot(_CoverageSnapshot(None, 0, conn))
        return None
    try:
        physical_seq = 0 if row is None or row[0] is None else int(row[0])
    except (TypeError, ValueError):
        _close_coverage_snapshot(_CoverageSnapshot(None, 0, conn))
        return None
    return _CoverageSnapshot(certificate, physical_seq, conn)


def recover_quota_cache_from_journal(high_water=None, *, quiet=False) -> dict:
    """Replay the journal's Codex quota records into `cache.db`, no stats work.

    This is the cache half of a rebuild, reachable on its own, which is what
    lets §4.7's open-time reconciliation resume a recovery a previous rebuild
    could not finish without re-publishing a whole generation. It reads the
    journal once, retains the observations as RAW BYTES for the same reason the
    rebuild does, and hands both populations to the same bounded, revalidating
    leg — so the caps, the per-chunk lock release, the restart rules and the
    mint are literally the same code, not a second implementation of them.

    ``quiet`` suppresses the leg's `[rebuild]`-prefixed stderr. This function is
    reachable from an ordinary command, where acceptance criterion 10 requires
    no new stderr line and where a `[rebuild]` prefix would be a lie about which
    operation produced it. The rebuild itself passes the default.

    Returns the leg's coverage record. `complete` is what the caller gates on.
    """
    hw = high_water if high_water is not None else journal_high_water()
    coverage: dict = {
        "status": "skipped", "reason": None, "replayedObservations": 0,
        "complete": True, "remainder": None,
    }
    if hw is None:
        return coverage
    segments = list_segments()
    if hw[0] not in segments:
        coverage.update({"status": "incomplete", "complete": False,
                         "remainder": {"reason": "missingSegment"}})
        return coverage
    segments = segments[:segments.index(hw[0]) + 1]

    quota_raw: list = []
    file_ops: list = []
    cutover_captured = _CUTOVER_UNSEEN
    # Advances for a malformed line too — consumed but not decoded — exactly as
    # the rebuild's `prior_high_water` does, because `_bounded_covered_offset`
    # is documented against the last line the pass CONSUMED.
    consumed_end = None
    for segment, offset, raw in _iter_range_with_segments(None, hw, segments):
        consumed_end = (segment, offset + len(raw) + 1)
        rec = _lib_journal.decode_line(raw)
        if rec is None:
            continue
        if (cutover_captured is _CUTOVER_UNSEEN
                and rec.get("id") == CUTOVER_OP_ID):
            cutover_captured = _cutover_value_of(rec)
        if _is_codex_file_account_op(rec):
            file_ops.append(rec)
        elif _is_codex_quota_obs(rec):
            quota_raw.append(raw)
    cutover_claude = _resolve_cutover_for_rebuild(
        cutover_captured, hw, segments)
    _rebuild_quota_cache_leg_raw(
        quota_raw, file_ops, cutover_claude, None,
        high_water=hw, coverage=coverage, decoded_end=consumed_end, quiet=quiet)
    # An absent cache.db is a clean skip for the REBUILD — the records stay
    # durable in the journal and a later `cache-sync` re-materializes them — but
    # it is not a completed recovery. The leg's `complete: True` describes "no
    # duty", and this caller's gate reads it as "the cache reached its target",
    # which for an absent cache with records to replay it certainly has not. The
    # distinction is made here rather than in the leg so the rebuild's
    # documented missing-cache behaviour is unchanged.
    if (coverage.get("complete") is True
            and (quota_raw or file_ops)
            and not _cctally_core.CACHE_DB_PATH.exists()):
        coverage.update({
            "status": "incomplete", "complete": False,
            "remainder": {
                "observations": len(quota_raw),
                "chunksRemaining": None,
                "reason": "cacheAbsent",
            },
        })
    return coverage


#: How long one process waits before re-attempting a reconciliation that did not
#: clear the flag.
#:
#: Nothing bounded the repetition before this. The states that leave the flag
#: set are ordinary — `locksBusy` under a multi-agent hook storm, `restartLimit`
#: under a competing `cache-sync --rebuild`, `noCoverageEstablished` and
#: `mintRefused` — and in every one of them the next attempt re-read the whole
#: journal and failed the same way. The marker is stamped on ATTEMPT rather than
#: on outcome, because the cost this bounds is the read, which a failing attempt
#: pays in full.
_PROJECTION_RECONCILE_RETRY_SECONDS = 300.0


def _projection_reconcile_marker_path():
    """Where the last reconciliation attempt is recorded.

    Resolved at call time from `APP_DIR`, not captured at import, because the
    path constants are re-pointed by `_init_paths_from_env` and by every test
    fixture. It is a marker file rather than a column so the throttle costs no
    schema change: `stats_quota_projection_state` is part of the epoch-1009
    fingerprint, and widening it would move the hardcoded literal and every
    doctor golden with it.
    """
    return _cctally_core.APP_DIR / "stats.quota-reconcile.attempt"


def _projection_reconcile_throttled() -> bool:
    """True when the previous attempt is too recent to repeat."""
    if _PROJECTION_RECONCILE_RETRY_SECONDS <= 0:
        return False
    try:
        age = time.time() - _projection_reconcile_marker_path().stat().st_mtime
    except OSError:
        return False
    return 0 <= age < _PROJECTION_RECONCILE_RETRY_SECONDS


def _stamp_projection_reconcile_attempt() -> None:
    """Record an attempt. Never raises — a marker that cannot be written costs
    only a repeat, and failing an unrelated command over it would be worse."""
    try:
        _cctally_core.APP_DIR.mkdir(parents=True, exist_ok=True)
        _projection_reconcile_marker_path().touch()
        os.utime(_projection_reconcile_marker_path(), None)
    except OSError:
        pass


def _clear_projection_reconcile_attempt() -> None:
    """Drop the marker after a reconciliation that actually cleared the flag.

    Same never-raises posture as the stamp: a marker that cannot be removed
    costs only a delayed retry, and failing the caller over it would be worse.
    """
    try:
        _projection_reconcile_marker_path().unlink()
    except OSError:
        pass


def _cache_writer_flocks_available() -> bool:
    """One non-blocking probe of the two cache writer flocks.

    The journal read is the expensive half of a recovery and was paid FIRST: a
    pass that cannot take these flocks applies no row, so reading 1.64 GB to
    discover that is pure waste. Taken here, after the maintenance and ingest
    locks, so the probe respects §4.7's lock order rather than inverting it.
    """
    from _lib_cache_writer_lock import (
        acquire_cache_writer_flocks, release_cache_writer_flocks,
    )
    try:
        held = acquire_cache_writer_flocks(
            _cctally_core.CACHE_LOCK_PATH,
            _cctally_core.CACHE_LOCK_CODEX_PATH,
            timeout=None,
        )
    except OSError:
        return False
    if held is None:
        return False
    release_cache_writer_flocks(held)
    return True


def quota_projection_incomplete_flag(conn: sqlite3.Connection) -> bool:
    """Read-only twin of `reconcile_incomplete_quota_projection` (#787 5.5).

    Whether the durable incomplete-quota-projection flag is set, as the
    `quota_projection_incomplete` readiness obligation. One read; never
    reconciles, takes no lock and needs no capability. Fails CLOSED like
    `assert_projection_readable`: a flag that cannot be read reports set, so
    the obligation stays visible to the owner rather than vanishing."""
    try:
        row = conn.execute(
            "SELECT incomplete FROM stats_quota_projection_state WHERE id = 1"
        ).fetchone()
    except sqlite3.Error:
        return True
    return row is not None and bool(int(row[0] or 0))


def reconcile_incomplete_quota_projection(conn) -> bool:
    """Resume cache recovery and re-materialize a gated quota projection.

    Returns whether the flag was cleared. Called from `open_db` ahead of the
    current-epoch fast return, because §4.7's "the next open reconciles it" is
    only enforceable if some open actually does it — `RebuildResult` is
    process-local and a current-epoch open otherwise returns without any
    reconciliation at all.

    `open_db` only reaches this for an ARMED process
    (`_cctally_core.enable_quota_projection_reconciliation`), because the work
    below reads the journal from zero to the current high water and `open_db`
    is on the status-line path. Three things bound what an armed process pays:
    the maintenance acquire is non-blocking rather than a thirty-second wait,
    the cache flocks are probed BEFORE the journal read, and a durable marker
    throttles the repeat.

    Lock order is the repository's, stated in §4.7 and taken in this order:
    maintenance-exclusive, then the ingest lock, then (inside the leg) the
    global and Codex cache flocks, then the cache snapshot, then the stats
    transaction. The ingest acquire is OPPORTUNISTIC: an open that loses it
    leaves the flag set and the projection gated, which is the fail-closed
    direction, rather than blocking an interactive command behind an ingest
    cycle.

    A caller that already holds the ingest lock is skipped outright. That
    context is the serialized writer — a rebuild or an ingest cycle — and it
    sets or clears this flag itself; reconciling underneath it would run a
    second recovery inside its transaction.
    """
    # #787 spec 5.1: owner entry, guarded in its own frame.
    _cctally_core.require_capability("WRITE", entry="reconcile_incomplete_quota_projection")
    import _cctally_db
    import _cctally_store
    if conn is None or _cctally_store.holds_ingest_lock():
        return False
    # #146's rule is literally about advancing `user_version`, and this path
    # runs after the `_uv == STATS_INDEX_EPOCH` fast return, so it changes no
    # schema and no version. But it WRITES data rows to the real prod stats.db
    # and cache.db, and the cutover branch beside it in `open_db` already
    # refuses that from a dev checkout. `db rebuild` is the only setter of the
    # flag and already carries the guard, so the exposure is small — small is
    # not a reason for the two neighbouring write paths to disagree.
    if _cctally_db._would_block_prod_stats(_cctally_core.DB_PATH):
        return False
    try:
        row = conn.execute(
            "SELECT incomplete FROM stats_quota_projection_state WHERE id = 1"
        ).fetchone()
    except sqlite3.Error:
        # NOT "the flag must be clear" — that justification is false and
        # `assert_projection_readable` no longer uses it. This is the opposite
        # decision on the opposite question: a connection whose probe fails
        # cannot safely START a reconciliation, because the reconciliation
        # writes through this very connection and would take the maintenance,
        # ingest and cache locks to do it. Declining leaves the flag set, and
        # the gate — which fails CLOSED on the same error — still refuses every
        # projection read. The two directions agree on the outcome the user
        # sees: no incomplete projection is served.
        return False
    if row is None or not int(row[0] or 0):
        return False
    if _projection_reconcile_throttled():
        return False
    try:
        with _cctally_store.stats_open_time_guard(
                live=True, wait_seconds=0.0):
            # Re-read under the exclusive: another process may have reconciled
            # it while this one waited, and re-running the whole recovery to
            # discover that would cost a journal read for nothing.
            try:
                row = conn.execute(
                    "SELECT incomplete FROM stats_quota_projection_state "
                    "WHERE id = 1").fetchone()
            except sqlite3.Error:
                return False
            if row is None or not int(row[0] or 0):
                return False
            fd = _acquire_ingest_lock("opportunistic", 0.0)
            if fd is None:
                return False
            try:
                if not _cache_writer_flocks_available():
                    return False
                _stamp_projection_reconcile_attempt()
                coverage = recover_quota_cache_from_journal(quiet=True)
                if coverage.get("complete") is not True:
                    return False
                cleared = _rematerialize_and_clear_projection_gate(
                    conn, quiet=True)
                if cleared:
                    # The marker bounds the cost of a FAILING attempt. A success
                    # leaves nothing to bound, and keeping it makes the throttle
                    # punish the next genuine incompleteness: a flag set again
                    # within the interval — a second interrupted rebuild, which
                    # is exactly the sequence an upgrade under lock contention
                    # produces — would wait the interval out for no reason.
                    _clear_projection_reconcile_attempt()
                return cleared
            finally:
                _release_ingest_lock(fd)
    except _cctally_db.StatsDbMaintenanceError:
        # Another process owns stats maintenance. Leaving the flag set is the
        # fail-closed direction and costs nothing but a later attempt.
        return False


def _rematerialize_and_clear_projection_gate(conn, *, quiet=False) -> bool:
    """Re-materialize the projection from a complete cache and clear the flag.

    Both happen in ONE stats transaction, so a crash between them cannot leave a
    cleared flag over a projection that was never rewritten.

    The bundle is read from a read-only cache snapshot taken AFTER recovery
    completed, which is the same ordering the rebuild's recovery path uses and
    for the same reason: a snapshot from before those writes would miss exactly
    the rows recovery restored.

    **No bundle, no clear.** `rematerialize_quota_projection_for_rebuild`
    treats an absent or unreadable cache as a clean no-op, so calling it with
    `bundle=None` returns without touching a single projection row — and
    clearing the flag afterwards would serve the partial projection the flag
    exists to refuse over a projection this function never rewrote. Every other
    degraded path here fails closed and this one must too.

    This is the SECOND of the two guards that close that path, and the two are
    NESTED rather than disjoint: the `cacheAbsent` remainder in
    `recover_quota_cache_from_journal` fires on a subset of the states this one
    covers, because an absent cache also yields no bundle. Both still earn their
    place. The first names the state in the coverage record, which is what the
    `db rebuild --json` `cacheRecovery.remainder.reason` reports and what an
    operator reads; this one additionally covers a cache that EXISTS but cannot
    be read, which the first sees as present and would let through.
    """
    import _cctally_quota as _q
    cache_path = _cctally_core.CACHE_DB_PATH
    bundle = None
    if cache_path.exists():
        try:
            cache = sqlite3.connect(
                f"file:{cache_path}?mode=ro", uri=True, timeout=5.0)
        except sqlite3.Error:
            return False
        try:
            cache.execute("PRAGMA busy_timeout=5000")
            cache.execute("BEGIN")
            bundle = _q.load_quota_projection_bundle(cache)
        except sqlite3.Error:
            return False
        finally:
            try:
                cache.rollback()
            except sqlite3.Error:
                pass
            cache.close()
    if bundle is None:
        return False
    try:
        conn.execute("BEGIN IMMEDIATE")
        _q.rematerialize_quota_projection_for_rebuild(conn, bundle=bundle)
        conn.execute(
            "UPDATE stats_quota_projection_state SET incomplete = 0, "
            "target_version = 0, recovery_target_json = NULL WHERE id = 1")
        conn.commit()
    except sqlite3.Error as exc:
        try:
            conn.rollback()
        except sqlite3.Error:
            pass
        if not quiet:
            print(f"[stats] quota projection reconciliation failed: {exc}",
                  file=sys.stderr)
        return False
    return True


#: The version stamped into `stats_quota_projection_state.target_version`.
#:
#: The target is VERSIONED rather than a bare coordinate so a target written by
#: one binary is never misread by another: a later binary that changes what the
#: target names reads a version it does not recognize and treats the projection
#: as reconcilable-by-full-recovery instead of interpreting fields it would
#: misunderstand.
PROJECTION_RECOVERY_TARGET_VERSION = 1


def _write_quota_projection_state(conn, *, coverage, high_water):
    """Record whether this generation's quota projection is complete.

    Returns the flag it wrote, or **None** when it could not write one. The
    third state is the point: returning `False` for both "wrote clear" and
    "could not write" is what made a shipped test vacuous, because the caller
    then reported a complete projection for a generation whose flag says
    nothing. `None` is fail-closed at the caller — an unwritten flag is
    reported as incomplete, which costs a reconciliation and never serves a
    partial projection.

    Runs inside the caller's transaction, which is the one that materialized
    the projection — the flag and the rows it describes must commit or roll
    back together.

    A coverage record with no `complete` key is a leg that never ran (a
    `update_quota_cache=False` rebuild, or one with nothing to do), and that is
    complete by absence rather than incomplete by ignorance.
    """
    incomplete = bool(coverage) and coverage.get("complete") is False
    target = None
    if incomplete:
        target = json.dumps(
            {
                "highWater": (
                    None if high_water is None
                    else [str(high_water[0]), int(high_water[1])]
                ),
                "coveredHighWater": coverage.get("coveredHighWater"),
                "remainder": coverage.get("remainder"),
            },
            separators=(",", ":"), sort_keys=True,
        )
    try:
        conn.execute(
            "INSERT INTO stats_quota_projection_state"
            "(id, incomplete, target_version, recovery_target_json) "
            "VALUES (1, ?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET incomplete = excluded.incomplete, "
            "target_version = excluded.target_version, "
            "recovery_target_json = excluded.recovery_target_json",
            (1 if incomplete else 0,
             PROJECTION_RECOVERY_TARGET_VERSION if incomplete else 0,
             target),
        )
    except sqlite3.Error as exc:  # pragma: no cover — pre-1009 index
        print(f"[rebuild] quota projection state not recorded: {exc}",
              file=sys.stderr)
        return None
    return incomplete


def _read_quota_projection_bundle(snapshot_out):
    """§4.4's projection bundle from a retained coverage snapshot, or None.

    ``snapshot_out`` is the single-element list the leg appends its still-open
    read transaction to on the intact path. The bundle is read from that same
    transaction — under WAL its snapshot is fixed at the certificate read, so
    the certificate, the sequence, the source roots, the observations and the
    ledger state all describe ONE cache state.

    None means "no snapshot to consume", and the projection then opens its own
    connection. That is the recovery path, where a snapshot from before the
    leg's writes would miss the rows recovery restored, and every degraded case,
    where falling back is the same silent full behaviour §6.3 asks for.
    """
    if not snapshot_out:
        return None
    snapshot = snapshot_out[0]
    if snapshot is None or snapshot.conn is None:
        return None
    try:
        import _cctally_quota as _q
        return _q.load_quota_projection_bundle(snapshot.conn)
    except (sqlite3.Error, ValueError):
        return None
    finally:
        _close_coverage_snapshot(snapshot)


def _resolve_quota_cache_coverage(cache_path, high_water, decoded_end=None):
    """``(vector, covered, verdict, snapshot)`` for this coverage decision.

    ``snapshot`` is returned with its read transaction still open, or None when
    none could be taken. The caller closes it — on the intact path after it has
    read §4.4's projection bundle from it, and immediately otherwise.

    ``verdict`` is one of `_lib_cache_coverage`'s reason strings, and `REASON_OK`
    means the intact path: every cache-relevant journal record in the pinned
    prefix is already materialized, so the leg takes no writer flock at all.

    Two independent checks, and BOTH are required. `certificate_is_valid` is an
    identity check — it asks whether the certificate describes the journal and
    cache physically in front of it — and a certificate covering only the first
    of three segments passes it. Whether coverage REACHES this rebuild's pinned
    high-water is a separate comparison, made here.

    ``decoded_end`` is the traversal's own last complete-line boundary, and it
    bounds the covered claim for the reason `_bounded_covered_offset` gives.
    """
    vector = coverage_pinned_vector()
    covered = None
    for name, _raw_extent, covered_offset in vector:
        if high_water is not None and name == str(high_water[0]):
            covered = (name, _bounded_covered_offset(
                name, int(high_water[1]), covered_offset, decoded_end))
    if covered is None:
        # No boundary could be resolved at all. Reporting `identityRoot` here
        # would tell an operator the journal identity moved when in fact the
        # certificate was never consulted.
        return vector, None, _lib_cache_coverage.REASON_NO_BOUNDARY, None
    snapshot = _read_coverage_snapshot(cache_path)
    if snapshot is None:
        return vector, covered, _lib_cache_coverage.REASON_ABSENT, None
    ok, reason = _lib_cache_coverage.certificate_is_valid(
        snapshot.certificate,
        pinned_vector=vector,
        physical_seq=snapshot.physical_seq,
    )
    if not ok:
        return vector, covered, reason, snapshot
    if not _coordinate_covers(snapshot.certificate["coveredHighWater"], covered):
        return (vector, covered,
                _lib_cache_coverage.REASON_COVERED_HIGH_WATER, snapshot)
    return vector, covered, _lib_cache_coverage.REASON_OK, snapshot


def _rebuild_quota_cache_leg_raw(
    quota_raw, decoded, cutover_claude, counters=None, *,
    high_water=None, coverage=None, decoded_end=None, snapshot_out=None,
    quiet=False, elision_gaps=None, hold_stats=None,
) -> float:
    """Re-materialize cache.db `quota_window_snapshots` AND the #416 Codex
    attribution map from the journal (spec §5.4 + #416 spec §3.4), fed RAW
    ENCODED LINES for the observations instead of decoded dicts.

    The journal records are the DURABLE source (§1 latent data-loss hole — the
    rollout JSONL evaporates); this INSERT-OR-IGNOREs the quota obs on their
    natural key and the attribution decisions on theirs, mirroring
    `_cache_applier` family for family. The map half is not optional: without it
    a rebuild would leave the map empty and the following rollout walk would
    have nothing to replay, sending every file back to the live `auth.json` —
    the exact defect this mechanism exists to prevent.

    Runs BEFORE any stats transaction, under the global cache writer lock
    followed by the `cache.db.codex.lock` provider flock (lock-order law).
    Best-effort: a missing/busy cache.db is a clean skip (the records stay
    durable in the journal; the stats quota projection pass then degrades
    cleanly).

    Taking raw bytes is what makes the rebuild affordable. 1.81M decoded
    observation dictionaries are roughly six gigabytes against 1.64 GB of raw
    bytes, so retaining bytes removes about four gigabytes of peak heap while
    adding NO file input and NO second traversal — only the JSON decode of
    records already in memory moves inside the flocks (#496 S4 §6.3). That
    decode is why the measured hold is longer than it was before S4; see the
    spec's §6.3 for the measured figures.

    Ordering is preserved: file-account decisions are ops, so the router already
    retains them decoded and they are available before the observation loop
    begins, exactly as the §3.5 precedence rule requires.

    Returns the measured flock hold in seconds, which acceptance criterion 7
    caps. ``hold_stats``, when given, receives ``maxSeconds``: the longest
    single hold, which #997 D7 adds to the rebuild record.

    ``quota_raw`` is a list of raw lines or, from the final rebuild, a
    `QuotaLineSource` of coordinates that the recovery re-reads one chunk at a
    time (#997 D7).
    """
    file_accounts = [
        r for r in decoded if r is not None and _is_codex_file_account_op(r)
    ]
    # #500 spec §6.3: the operator's attribution assertions ride the SAME leg,
    # so they are replayed under the same flocks, in the same transaction, and
    # under the same coverage certificate as the quota rows and the attribution
    # map. A separate pass after this one could not be covered by that
    # certificate, and a failure in it would be flattened into a successful
    # publish (§6.2).
    attributions = [
        r for r in decoded
        if r is not None and _is_codex_window_attribution_record(r)
    ]
    if coverage is not None:
        # `complete` is TRUE for a skip, and that is not a slip. Spec §4.7
        # distinguishes stats publication success from cache-recovery
        # completeness, and a leg with nothing to recover has no shortfall to
        # report — the incompleteness this flag exists for is an uncovered
        # REMAINDER, not an absent duty.
        coverage.update({
            "status": "skipped", "reason": None, "replayedObservations": 0,
            "chunks": 0, "plannedChunks": 0, "restarts": 0,
            "concurrentWriter": False, "complete": True, "remainder": None,
        })
    # `elision_gaps` keeps this from returning early on an empty stream: a pass
    # that elided every quota-bearing segment has an empty `quota_raw` and a
    # cache that may still need those observations if the certificate stopped
    # being valid while the pass ran.
    if not quota_raw and not file_accounts and not attributions and not elision_gaps:
        return 0.0
    cache_path = _cctally_core.CACHE_DB_PATH
    if not cache_path.exists():
        return 0.0

    # F11's intact path (spec §4.4). Decided from a read-only WAL snapshot
    # BEFORE any flock is requested, so a covered cache costs this rebuild zero
    # writer-lock hold rather than the measured 23.0 s it costs today. The
    # vector is pinned here for the same reason `_coverage_advance_plan` pins
    # its own before the flocks: one captured after a concurrent append would
    # match the current journal while a record nobody applied sat inside it.
    vector, covered, verdict, snapshot = _resolve_quota_cache_coverage(
        cache_path, high_water, decoded_end)
    if coverage is not None:
        coverage["reason"] = verdict
    if verdict == _lib_cache_coverage.REASON_OK:
        if coverage is not None:
            coverage.update({
                "status": "covered",
                "coveredHighWater": [covered[0], covered[1]],
                "replayedObservations": 0,
                "complete": True, "remainder": None,
            })
        # The intact path wrote nothing, so this snapshot still describes the
        # cache the verdict was decided against and §4.4's projection bundle may
        # be read from it. Hand it to the caller with its read transaction open.
        if snapshot_out is not None:
            snapshot_out.append(snapshot)
        else:
            _close_coverage_snapshot(snapshot)
        return 0.0

    # The recovery path is about to WRITE to this cache, and a snapshot taken
    # before those writes would miss exactly the rows recovery restores. It is
    # closed here and the projection reads its own afterwards, which is what the
    # pre-change leg did at the same point.
    _close_coverage_snapshot(snapshot)
    if elision_gaps:
        # The read pass elided on a certificate that was valid when it planned,
        # and this leg's own verdict disagrees — an ordinary Codex batch landing
        # mid-pass is enough, because it advances the certificate over a journal
        # this pass did not pin. Recovery is about to replay, so the elided
        # segments' observations are re-read now, OUTSIDE both flocks, and the
        # replay proceeds over the same stream a non-eliding pass would have
        # built. Elision then costs one read in the racy case rather than an
        # unmaterialized observation under a certificate claiming coverage.
        before = len(quota_raw)
        refill_failures: list = []
        quota_raw, refilled = _refill_elided_quota_raw(
            quota_raw, elision_gaps, failures=refill_failures)
        if not refilled:
            # A segment this pass elided could not be re-read, so its
            # observations are absent from the stream about to be replayed.
            # `_run_bounded_recovery` mints whenever `covered` is not None, and
            # `covered` is the whole pinned prefix — so leaving it set would
            # certify coverage over rows nobody applied. Dropping it routes the
            # pass through `noCoverageEstablished`: it applies what it holds and
            # certifies nothing.
            covered = None
        if coverage is not None:
            coverage["elisionRefill"] = {
                "segments": len(elision_gaps),
                "observations": len(quota_raw) - before,
                "complete": refilled,
                "failures": refill_failures,
            }
    return _run_bounded_recovery(
        quota_raw, file_accounts, cutover_claude, counters,
        cache_path=cache_path, vector=vector, covered=covered,
        high_water=high_water, coverage=coverage, quiet=quiet,
        attributions=attributions, hold_stats=hold_stats,
    )


#: Per-chunk caps for the recovery pass. BOTH are enforced (spec §4.5): capping
#: by records alone lets one chunk of large observations blow the memory bound,
#: and capping by bytes alone lets a chunk of tiny ones carry far more rows than
#: one transaction should.
#:
#: 8 MiB against the maintainer's 905-byte mean observation is roughly 9,000
#: records, so the byte cap binds first on real data and the record cap is the
#: backstop for a journal of unusually small lines. The pair keeps peak decoded
#: memory at one chunk, which is what makes per-chunk decode satisfy F11 and S4's
#: measured 2.09 GB together.
_RECOVERY_CHUNK_BYTES = 8 * 1024 * 1024
_RECOVERY_CHUNK_RECORDS = 20_000

#: How many times one pass may restart from zero before giving up and reporting
#: an uncovered remainder. A restart is triggered by a destructive writer, and a
#: writer that keeps clearing the cache would otherwise make this pass loop for
#: as long as it kept doing so. Three is enough to ride out a single competing
#: `cache-sync --rebuild`; past that the honest answer is an incomplete pass,
#: which §4.7 already has a contract for.
_RECOVERY_MAX_RESTARTS = 3

#: Test-only seam, called with the number of chunks committed so far AFTER both
#: flocks are released and BEFORE the next chunk requests them. That is exactly
#: the window a competing writer can use, so a test proving a hold was RELEASED
#: rather than merely shortened writes here rather than racing a thread.
_RECOVERY_BETWEEN_CHUNKS = None


def _recovery_pass_identity():
    """``(pass_id, started_at)`` for one recovery pass.

    ``started_at`` is a coarse wall clock in microseconds, and it exists only to
    ORDER two passes for the monotonic compare-and-swap. It is never compared for
    equality and never used as a deadline.
    """
    return (
        hashlib.sha256(
            f"{os.getpid()}:{time.time_ns()}:{id(object())}".encode("utf-8")
        ).hexdigest()[:16],
        int(time.time() * 1_000_000),
    )


def _recovery_state(cache):
    """``(physical_seq, source_roots_digest)`` read inside the caller's txn."""
    import _cctally_quota
    seq = _cctally_quota.codex_physical_mutation_seq(cache)
    digest = _lib_cache_coverage.source_roots_digest(
        _cctally_quota._cache_root_keys(cache))
    return seq, digest


def _run_bounded_recovery(
    quota_raw, file_accounts, cutover_claude, counters, *,
    cache_path, vector, covered, high_water, coverage, quiet=False,
    attributions=(), hold_stats=None,
) -> float:
    """Recovery as resumable chunks, each capped by bytes AND record count.

    Per chunk: decode that chunk's raw lines, acquire the global then the Codex
    flock, `BEGIN IMMEDIATE`, revalidate, apply, persist progress, commit,
    release both locks, discard the decoded chunk. The decode is DELIBERATELY
    per chunk and not once up front: decoding everything first would
    re-materialize the roughly six gigabytes of observation dictionaries S4
    removed to bring peak heap from 6.50 GB to 2.09 GB.

    **Every chunk revalidates after reacquiring the locks, because releasing
    them admits a destructive writer.** A concurrent `cache-sync --rebuild` can
    take the locks between two chunks, run `_clear_codex_derived_rows`, and
    delete both the materialized quota state and the certificate. A pass that
    resumed from an in-memory cursor would continue over cleared state and mint
    a certificate claiming coverage the cache does not have. Progress is
    therefore persisted separately from the certificate, every destructive clear
    deletes it in the same transaction (`_invalidate_codex_journal_coverage_
    certificate` does both), and a pass that finds it gone restarts from zero.
    Restarting is always sound, because every apply is idempotent on its natural
    key.

    Two pieces of per-record state survive the chunking (spec §4.6). The anchor
    resolver is RECONSTRUCTED per chunk — `_apply_quota_records` builds one per
    call, and it seeds lazily from the rows already stored, so each chunk's
    anchor decisions are made against the state committed at that moment rather
    than against a cache another writer may have mutated underneath a
    long-lived resolver. The conflict-report set is THREADED across the chunks
    of one pass, so a single recovery reports at most what a single unchunked
    call reports today.

    Returns the total measured flock hold across every chunk; ``hold_stats``,
    when given, receives the longest single one as ``maxSeconds``.

    **A coordinate source that can no longer be re-read** (#997 D7: a short,
    missing or reframed slice) fails the pass the way an unreadable elided
    segment does: that chunk's observations are not applied, the covered
    boundary is dropped so nothing is certified over them, and the remaining
    chunks still apply, ending in `noCoverageEstablished` with `complete`
    False. The failures are listed in the coverage block's
    `lineSourceFailures`.
    """
    import _cctally_cache
    from _lib_cache_writer_lock import (
        acquire_cache_writer_flocks,
        release_cache_writer_flocks,
    )

    pass_id, started_at = _recovery_pass_identity()
    identity_root = _lib_cache_coverage.identity_root(vector)
    spans = _lib_cache_coverage.chunk_spans(
        _quota_line_sizes(quota_raw),
        byte_cap=_RECOVERY_CHUNK_BYTES, record_cap=_RECOVERY_CHUNK_RECORDS,
    )
    # NOT cleared on a restart, deliberately. §4.6 requires that one recovery
    # report at most what a single unchunked call reports today, and a restart
    # replays records this pass has already reported a conflict for.
    reported_conflicts: set = set()
    # The replay counters are cumulative across every decode this pass makes, so
    # a restart would count the re-decoded prefix twice and inflate
    # `traversal["quota_replay"]` against what one unchunked call reports. They
    # are snapshotted here and restored on each restart.
    counter_baseline = dict(counters) if counters is not None else None
    hold_seconds = 0.0
    max_hold_seconds = 0.0
    source_failures: list = []
    restarts = 0
    chunk_index = 0
    applied = 0
    committed_chunks = 0
    outcome = "recovered"
    stop_reason = None
    concurrent_writer = False

    _cctally_core.APP_DIR.mkdir(parents=True, exist_ok=True)

    def _record(status):
        if coverage is None:
            return
        coverage.update({
            "status": status,
            "coveredHighWater": (
                None if covered is None else [covered[0], covered[1]]),
            "replayedObservations": applied,
            "chunks": committed_chunks,
            "plannedChunks": len(plan),
            "restarts": restarts,
            "concurrentWriter": concurrent_writer,
            "complete": status == "recovered",
            "remainder": (
                None if status == "recovered"
                else {
                    "observations": max(0, len(quota_raw) - applied),
                    "chunksRemaining": max(
                        0, len(plan) - committed_chunks),
                    "reason": stop_reason,
                }
            ),
        })

    # Chunk 0 carries EVERY file-account decision, because §3.5 makes the
    # file/range decision authoritative over the observation stamp and a
    # decision must already govern the observations it covers. That population
    # is the retained decision records — 5.08% of a production journal — and it
    # is bounded by the decisions rather than by the observations, so it does
    # not reintroduce the unbounded hold the chunking exists to remove.
    #
    # It shares chunk 0's transaction with the first observation span rather
    # than taking a lock cycle of its own, so a recovery small enough to fit one
    # chunk takes exactly ONE hold — byte-identical in shape to the unchunked
    # form this replaces.
    if spans:
        plan = [(True, spans[0])] + [(False, span) for span in spans[1:]]
    else:
        plan = [(True, None)]

    while chunk_index < len(plan):
        with_decisions, span = plan[chunk_index]
        decoded_chunk = None
        if span is not None:
            start, stop, _bytes = span
            try:
                decoded_chunk = list(_decoded_quota_stream(
                    _quota_lines(quota_raw, start, stop), cutover_claude,
                    counters))
            except QuotaLineSourceError as exc:
                source_failures.append(
                    {"chunk": chunk_index, "error": str(exc)})
                if not quiet:
                    print(f"[rebuild] quota cache leg re-read failed: {exc}",
                          file=sys.stderr)
                decoded_chunk = None
                covered = None
        try:
            # #997 D9: a first non-blocking try, so free flocks cost no
            # progress write; only a contended acquisition is a reported wait.
            held = acquire_cache_writer_flocks(
                _cctally_core.CACHE_LOCK_PATH,
                _cctally_core.CACHE_LOCK_CODEX_PATH,
                timeout=None,
            )
            if held is None:
                with _lib_rebuild_progress.waiting("quota-flocks"):
                    held = acquire_cache_writer_flocks(
                        _cctally_core.CACHE_LOCK_PATH,
                        _cctally_core.CACHE_LOCK_CODEX_PATH,
                        timeout=15.0,
                    )
        except OSError as exc:
            if not quiet:
                print(f"[rebuild] quota cache leg lock failed: {exc}",
                      file=sys.stderr)
            outcome, stop_reason = "incomplete", "lockFailed"
            break
        if held is None:
            if not quiet:
                print("[rebuild] quota cache leg locks busy; skipping",
                      file=sys.stderr)
            outcome, stop_reason = "incomplete", "locksBusy"
            break
        held_from = time.monotonic()
        cache = None
        try:
            try:
                cache = sqlite3.connect(str(cache_path), timeout=15.0)
                cache.execute("PRAGMA busy_timeout=15000")
                # #901 §4.7 (Q11): statement journals in memory, before the
                # chunk's transaction; nothing else about the chunk changes.
                import _cctally_store
                _cctally_store.apply_writer_temp_store(cache)
                cache.execute("BEGIN IMMEDIATE")
                if chunk_index > 0:
                    seq, digest = _recovery_state(cache)
                    verdict, why, saw_writer = (
                        _lib_cache_coverage.resume_verdict(
                            _cctally_cache.load_codex_recovery_progress(cache),
                            pass_id=pass_id, started_at=started_at,
                            identity_root=identity_root, physical_seq=seq,
                            source_roots_digest=digest,
                        )
                    )
                    concurrent_writer = concurrent_writer or saw_writer
                    if verdict == _lib_cache_coverage.YIELD:
                        cache.rollback()
                        outcome, stop_reason = "incomplete", why
                        break
                    if verdict == _lib_cache_coverage.RESTART:
                        cache.rollback()
                        restarts += 1
                        if restarts > _RECOVERY_MAX_RESTARTS:
                            outcome, stop_reason = "incomplete", "restartLimit"
                            break
                        chunk_index = 0
                        applied = 0
                        committed_chunks = 0
                        if counter_baseline is not None:
                            counters.clear()
                            counters.update(counter_baseline)
                        continue
                file_conflicts = 0
                attr_skipped = 0
                if with_decisions:
                    # Decisions FIRST inside this transaction — the same §3.5
                    # precedence ordering `_cache_applier` keeps.
                    _restored, file_conflicts = _apply_file_account_records(
                        cache, file_accounts)
                    # #500: the whole attribution population rides chunk 0 for
                    # the same reason the decisions do — it is bounded by the
                    # operator's assertions (dozens of records on a store with
                    # years of history), not by the observations, so it cannot
                    # reintroduce the unbounded hold the chunking removed. The
                    # cursor commits with them: once this transaction lands, the
                    # table IS current through the pinned high water, because
                    # every attribution record in the prefix is in this list.
                    if attributions:
                        _, _, attr_skipped = _apply_window_attribution_records(
                            cache, attributions)
                    if attributions and high_water is not None:
                        _cctally_cache.store_codex_window_attribution_cursor(
                            cache,
                            (str(high_water[0]), int(high_water[1])))
                if decoded_chunk is not None:
                    _apply_quota_records(
                        cache, decoded_chunk,
                        reported_conflicts=reported_conflicts, quiet=quiet)
                    applied += len(decoded_chunk)
                last = chunk_index == len(plan) - 1
                if last and covered is None:
                    # No boundary was resolvable at all, so this pass covered
                    # bytes it cannot name and established nothing. Reporting
                    # `complete` here would say "cache recovery complete" for a
                    # pass that certified no prefix. The progress record goes
                    # too: it describes a run that will never be finished.
                    cache.execute(
                        "DELETE FROM cache_meta WHERE key = ?",
                        (_lib_cache_coverage.PROGRESS_KEY,))
                    cache.commit()
                    committed_chunks += 1
                    chunk_index += 1
                    _report_file_account_conflicts(file_conflicts, quiet=quiet)
                    _report_window_attribution_skips(attr_skipped, quiet=quiet)
                    outcome, stop_reason = "incomplete", "noCoverageEstablished"
                    break
                if last and covered is not None:
                    # The pass has now replayed the whole pinned prefix, so it
                    # is the one caller allowed to ESTABLISH coverage rather
                    # than only extend it — it is the only writer that reads the
                    # journal. Inside the same transaction as the last rows it
                    # certifies, so a rollback leaves no certificate over rows
                    # that never landed. The progress record goes away with it:
                    # a certificate supersedes progress, and leaving both would
                    # let a later pass resume a run that already finished.
                    minted = _cctally_cache._advance_codex_journal_coverage(
                        cache, prior=None, covered=covered,
                        applied_through=(
                            str(high_water[0]), int(high_water[1])),
                        pinned_vector=vector, allow_mint=True)
                    cache.execute(
                        "DELETE FROM cache_meta WHERE key = ?",
                        (_lib_cache_coverage.PROGRESS_KEY,))
                    if not minted:
                        # The mint refused — a stored certificate already reaches
                        # further than this pass consumed to. Nothing false was
                        # certified, but no coverage was established either, so
                        # the honest report is an incomplete pass rather than
                        # `complete: True` over an absent certificate.
                        cache.commit()
                        committed_chunks += 1
                        chunk_index += 1
                        _report_file_account_conflicts(file_conflicts, quiet=quiet)
                        _report_window_attribution_skips(attr_skipped, quiet=quiet)
                        outcome, stop_reason = "incomplete", "mintRefused"
                        break
                else:
                    seq, digest = _recovery_state(cache)
                    _cctally_cache._store_codex_recovery_progress(
                        cache,
                        _lib_cache_coverage.make_progress(
                            pass_id=pass_id, started_at=started_at,
                            chunks=chunk_index + 1,
                            identity_root=identity_root, physical_seq=seq,
                            source_roots_digest=digest,
                            covered=(covered if covered is not None
                                     else ("", 0))),
                    )
                cache.commit()
                committed_chunks += 1
                chunk_index += 1
                _report_file_account_conflicts(file_conflicts, quiet=quiet)
                _report_window_attribution_skips(attr_skipped, quiet=quiet)
            except CodexWindowAttributionReplayFailed as exc:
                # #500 spec §6.2. Typed, and reported through the SAME coverage
                # channel a write failure uses, so `_write_quota_projection_state`
                # stamps `stats_quota_projection_state.incomplete` inside the
                # publication transaction. It must never be flattened into a
                # successful empty result: a generation published with
                # `incomplete = 0` while omitting the operator's attribution is
                # exactly the silent under-attribution this design exists to
                # prevent.
                if cache is not None:
                    try:
                        cache.rollback()
                    except sqlite3.Error:
                        pass
                if not quiet:
                    print("[rebuild] Codex window attribution replay failed: "
                          f"{exc}", file=sys.stderr)
                outcome, stop_reason = "failed", "attributionReplayFailed"
                break
            except sqlite3.Error as exc:
                if cache is not None:
                    try:
                        cache.rollback()
                    except sqlite3.Error:
                        pass
                if not quiet:
                    print(f"[rebuild] quota cache leg write failed: {exc}",
                          file=sys.stderr)
                outcome, stop_reason = "failed", "writeFailed"
                break
            finally:
                if cache is not None:
                    cache.close()
        finally:
            held_for = time.monotonic() - held_from
            hold_seconds += held_for
            max_hold_seconds = max(max_hold_seconds, held_for)
            release_cache_writer_flocks(held)
        decoded_chunk = None
        _lib_rebuild_progress.tick(
            chunks=committed_chunks, plannedChunks=len(plan),
            observations=applied)
        if _RECOVERY_BETWEEN_CHUNKS is not None:
            _RECOVERY_BETWEEN_CHUNKS(committed_chunks)

    _record(outcome)
    if source_failures and coverage is not None:
        coverage["lineSourceFailures"] = source_failures
    if hold_stats is not None:
        hold_stats["maxSeconds"] = max_hold_seconds
    return hold_seconds


#: `_resolve_cutover_for_rebuild` distinguishes "the streaming pass never saw the
#: op" from "it saw the op and the op recorded no account". `find_accounts_cutover_op`
#: makes the same distinction by returning at the first matching RECORD id, so a
#: plain `None` cannot stand in for both without changing which answer wins.
_CUTOVER_UNSEEN = object()


def _cutover_value_of(record) -> "str | None":
    """The cutover op's recorded `claude_legacy_account`, or None when this
    record is not the canonical cutover op. Shared by the rebuild's inline
    capture and `find_accounts_cutover_op` so the two cannot disagree."""
    if record is None or record.get("id") != CUTOVER_OP_ID:
        return None
    payload = record.get("payload")
    if not isinstance(payload, dict):
        return None
    return payload.get("claude_legacy_account")


def _resolve_cutover_for_rebuild(captured, hw, segments, counters=None,
                                 boundary=None) -> str:
    """The cutover account for one rebuild, reading each byte at most once.

    `captured` is what the streaming pass saw inside the pinned prefix, or
    `_CUTOVER_UNSEEN`. When the prefix did not contain the op — reachable,
    because correction recovery, journal repair and rederive all pin
    high-waters, and the op sits at 92.9% of a production journal — scan ONLY
    the unvisited suffix, from the pinned high-water to the current one,
    stopping at the first match. Resolving from the prefix alone would flip
    those rebuilds to `unattributed` and restamp every legacy Claude
    observation, moving `accounts.last_seen_utc` with it (#496 S4 §5.1).
    """
    if captured is not _CUTOVER_UNSEEN:
        return captured if captured is not None else _lib_accounts.UNATTRIBUTED
    if hw is None or not segments:
        return _lib_accounts.UNATTRIBUTED
    current = journal_high_water()
    if current is None or current == hw:
        return _lib_accounts.UNATTRIBUTED
    if current[0] not in segments:
        # A segment appended after this rebuild's snapshot. Every pass of one
        # rebuild reads the same snapshot (§4), so the suffix stops at its end
        # rather than silently adopting a different journal shape.
        last = segments[-1]
        current = (last, os.path.getsize(_cctally_core.JOURNAL_DIR / last))
        if current == hw:
            return _lib_accounts.UNATTRIBUTED
    for _segment, _offset, raw in _iter_range_with_segments(hw, current, segments):
        if counters is not None:
            counters["lines"] += 1
            counters["bytes"] += len(raw) + 1
        record = _lib_journal.decode_line(raw)
        if counters is not None and record is not None:
            counters["decodes"] += 1
        if (record is not None and record.get("id") == CUTOVER_OP_ID
                and _is_admitted(record, _segment, _offset, boundary)):
            value = _cutover_value_of(record)
            return value if value is not None else _lib_accounts.UNATTRIBUTED
    return _lib_accounts.UNATTRIBUTED


def _observe_selector_desynchronization(path) -> "dict | None":
    """The selector prefix of the index at ``path``, when it is behind its cursor.

    Returns `None` for the healthy case and for every unreadable one — an absent
    destination, a pre-1009 index without the selector tables, a missing cursor
    row. This is diagnostic reporting over a re-derivable artifact, so it must
    never be the reason a rebuild fails.
    """
    import _lib_stats_wal

    path = pathlib.Path(path)
    if not path.exists():
        return None
    wal_index = _lib_stats_wal.inspect_wal_index_family(path)
    if wal_index.get("verdict") not in {"coherent", "wal_absent", "wal_empty"}:
        # This observation is optional. Opening an unproven WAL/SHM family can
        # rewrite its headers before the cutover path preserves the incident
        # bytes, so only let SQLite see a raw-classified safe family (#514).
        return None
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5.0)
    except sqlite3.Error:
        return None
    try:
        state = _read_selector_state(conn)
        if state is None:
            return None
        cursor = _read_cursor(conn)
    except sqlite3.Error:
        return None
    finally:
        conn.close()
    covered = (state.covered_segment, state.covered_offset)
    covered_at = _prefix_position(covered)
    cursor_at = _prefix_position(cursor)
    if cursor_at is None or (covered_at is not None and covered_at >= cursor_at):
        return None
    # A gap the live path REFUSES to re-fold is a different state from one it
    # will close on the next tick, and only the rebuild record makes either
    # visible. `gapBytes` is `None` when the distance could not be determined,
    # which the live path also treats as over the cap.
    gap_bytes = _selector_gap_bytes(covered, cursor)
    return {
        "coveredSegment": covered[0],
        "coveredOffset": covered[1],
        "cursorSegment": cursor[0],
        "cursorOffset": int(cursor[1]),
        "gapBytes": gap_bytes,
        "gapByteCap": _GAP_REFOLD_BYTE_CAP,
        "gapExceedsCap": (
            gap_bytes is None or gap_bytes > _GAP_REFOLD_BYTE_CAP
        ),
    }


def _rematerialize_five_hour_high_water(destination) -> None:
    """Rewrite the `hwm-5h` projection file from a freshly published LIVE stats
    index (#769 S11, #824).

    `hwm-7d` deliberately has no such pass, and the reason is recorded above:
    the SQL 7d high-water clamp re-establishes the floor on the next status-line
    tick, so a stale or absent file self-heals. The five-hour axis needs one
    now, because a weekly-clamped tick's five-hour evidence lives only in a
    `weekly_observation_held` row: `db rebuild` reconstructs that row from the
    journal without rerunning the live pipeline, and `db rederive`'s scratch
    derivation runs with projection writes disabled, so neither path would
    otherwise leave `hwm-5h` describing the index it just published — and the
    two would disagree with each other about it.

    The read is HELD-INCLUSIVE, which is the whole point: the held row is where
    the evidence is. The write is unconditional rather than monotonic, because
    the published index IS the truth here — a rebuild holds maintenance
    exclusive and the bounded ingest lock, so no concurrent tick can have
    written a value this pass does not already account for, and a five-hour
    credit legitimately lowers the value.

    The MAX is bounded on the window's resolved credit boundary (#943: the
    shared `resolve_five_hour_axis_floor`, no longer the latest row's
    `effective_reset_at_utc`) and scoped to one account, mirroring the fold's
    own five-hour clamp. An
    unfloored MAX is not the effective value: an in-place five-hour credit
    retires the rows captured before it WITHOUT deleting them (the stale-replica
    DELETE bands only at or after the credit instant), so the pre-credit peak
    survives in the index and an unfloored read republishes it — re-inflating
    the status line's no-regression floor past a level the meter has already
    moved past, which is the exact outcome the credit's own force-write exists
    to prevent. The account comes from the same latest row that selects the
    window, because a reset generation is meaningful only inside the account
    that was issued it; `hwm-5h` is nonetheless a single global file, so which
    account owns it across a multi-account install is #832's question, not one
    this pass can settle.

    `hwm-7d` is never read or written here, so no held weekly value can reach
    the file the status line renders the weekly axis from.

    Best-effort and silent, matching every other projection-file writer: a
    projection is re-derivable by definition and must never fail a publication.
    """
    try:
        conn = sqlite3.connect(f"file:{destination}?mode=ro", uri=True)
    except sqlite3.Error:
        return
    try:
        latest = conn.execute(
            "SELECT five_hour_window_key, account_key FROM weekly_usage_snapshots "
            "WHERE five_hour_window_key IS NOT NULL "
            "ORDER BY captured_at_utc DESC, id DESC LIMIT 1"
        ).fetchone()
        if latest is None or latest[0] is None:
            return
        window_key = int(latest[0])
        account_key = latest[1] or _lib_accounts.UNATTRIBUTED
        # #943 spec 4.2.4: bounded on the window's resolved credit BOUNDARY
        # (the shared resolver), exactly as the fold's clamp.
        floor = resolve_five_hour_axis_floor(
            conn, account_key=account_key, canonical_window_key=window_key)
        row = conn.execute(
            "SELECT MAX(five_hour_percent) FROM weekly_usage_snapshots "
            "WHERE five_hour_window_key = ? AND account_key = ? "
            "  AND unixepoch(captured_at_utc) >= unixepoch(?)",
            (window_key, account_key,
             floor.floor_at_utc or "1970-01-01T00:00:00Z"),
        ).fetchone()
    except (sqlite3.Error, ValueError):
        return
    finally:
        conn.close()
    if row is None or row[0] is None:
        return
    try:
        (_cctally_core.APP_DIR / "hwm-5h").write_text(
            f"{window_key} {float(row[0])}\n")
    except OSError:
        pass


def rebuild_stats_index(
    *,
    context: RebuildContext,
    target_path=None,
    high_water: "tuple[str, int] | None" = None,
    update_quota_cache: bool = True,
    before_swap=None,
    complete_derivation: bool = False,
) -> RebuildResult:
    """Rebuild the stats index under a SHARED `artifact-retention.lock` hold.

    ``complete_derivation=True`` (#825/#832 fix round A, Codex fix-round-1
    Q1) first runs the shared derivation-completion step
    (`_cctally_completion`), which journals the decisions of every admitted
    input a rebuild would otherwise consume without deriving, and then builds
    the live index. Only a caller that holds stats maintenance EXCLUSIVE and
    `journal.ingest.lock` may pass it (no current decision can then be
    appended concurrently), and only for the live destination. Every
    production rebuild of the live index passes it; a direct call that does
    not stays apply-only and carries the replaced index's trusted frontier.

    #496 S6 §5.3. A rebuild holds retention SHARED while publishing the
    cold-quarantine incident manifest and the rebuild record that names it, so
    no observer sees the incident half-described.

    The hold is taken here rather than only at the producer call sites because
    `db rebuild` and the auto-heal worker are not the only callers — the epoch
    rebuild and the deferred rebuild reach the same cutover. It is refcounted,
    so a caller that already holds it pays nothing.

    See `_rebuild_stats_index_locked` for the rebuild itself.
    """
    # #787 spec 5.1: owner entry, guarded in its own frame.
    _cctally_core.require_capability("MAINTENANCE", entry="rebuild_stats_index")
    if complete_derivation:
        if target_path is not None:
            raise ValueError(
                "complete_derivation applies to the live destination only")
        import _cctally_completion
        if high_water is None:
            # #797/#823/#840 spec 4.6 B2: recovery and maintenance rebuilds
            # are authoritative decisions; the revision-2 boundary is in the
            # journal before completion reads its prefix, so completion's own
            # append never races the boundary's.
            establish_revision_before_decision(scan=True)
        return _cctally_completion.complete_and_rebuild(
            context=context,
            high_water=high_water,
            update_quota_cache=update_quota_cache,
            before_swap=before_swap,
        )
    import _cctally_retention

    with _cctally_retention.retention_shared(label="stats rebuild"):
        return _rebuild_stats_index_locked(
            context=context,
            target_path=target_path,
            high_water=high_water,
            update_quota_cache=update_quota_cache,
            before_swap=before_swap,
        )


def journaled_block_first_observations(records, by_id) -> dict:
    """Each five-hour window's FIRST WRITER, per account:
    ``{(account_key, five_hour_window_key): {"captured_at_utc",
    "five_hour_resets_at", "weekly_percent"}}`` from the effective
    `snapshot_accept` decision that live ingest derived first for the window
    (#825/#832 fix round J5, 825-832-CD4-V01; J4, #954).

    Live ingest derives inputs one at a time in journal order and journals
    each decision as it goes, and its block upsert leaves the start columns
    to the writer that materializes the row (none is in its ``DO UPDATE``).
    So the first writer is the window's first decision IN JOURNAL ORDER,
    never its earliest capture: a recorder that captured first can append
    last, and its accepted reading then updates a block another reading
    already opened. Decisions are ordered by their id's FIRST appearance in
    ``records`` (an ordinary evt, or the correction that introduced the id),
    so a correction revising a decision keeps the decision's place, and each
    takes its effective revision from ``by_id`` (`resolve_effective_events`'
    ``by_id``) — a decision that is not active never wrote. A
    `snapshot_accept` payload IS its row's column map, and the entry survives
    a stale-replica removal that deleted the row.

    Pure: ``records`` are the retained, account-normalized records in
    canonical journal order (non-dicts are skipped). A payload without an
    explicit account is skipped rather than guessed, so the backfill falls
    back to the surviving snapshots for it."""
    first: dict = {}
    seen: set = set()
    for record in records:
        if not isinstance(record, dict) or record.get("t") not in (
                "evt", "correction"):
            continue
        event_id = record.get("id")
        if not isinstance(event_id, str) or event_id in seen:
            continue
        seen.add(event_id)
        selected = by_id.get(event_id)
        if selected is None or selected.status != "active":
            continue
        effective = selected.record
        payload = (effective.get("payload")
                   if isinstance(effective, dict) else None)
        if not isinstance(payload, dict) or payload.get("kind") != "snapshot_accept":
            continue
        account_key = payload.get("account_key")
        window_key = payload.get("five_hour_window_key")
        captured = payload.get("captured_at_utc")
        if (not isinstance(account_key, str) or not account_key
                or window_key is None or payload.get("five_hour_percent") is None
                or not isinstance(captured, str)):
            continue
        try:
            identity = (account_key, int(window_key))
        except (TypeError, ValueError):
            continue
        if identity not in first:
            first[identity] = {
                "captured_at_utc": captured,
                "five_hour_resets_at": payload.get("five_hour_resets_at"),
                "weekly_percent": payload.get("weekly_percent"),
            }
    return first


def retired_block_openings(records, by_id) -> frozenset:
    """The `(account_key, five_hour_window_key)` windows whose opening fact
    (`five_hour_block_open`) is TOMBSTONED in the effective selection (#956
    spec 4.6.3). Phase 2a never makes such a window a legacy open-block
    candidate, even when qualifying snapshots of it survive: its block was
    removed by a correction, which "never seeded" (a legacy block, R4) would
    not distinguish.

    Pure, like `journaled_block_first_observations`: ``records`` are the
    retained records in canonical journal order and ``by_id`` the effective
    selection's. A tombstone carries no payload, so the window comes from
    any retained record of the id that does (its base event, or a
    replacement it superseded)."""
    retired: set = set()
    for record in records:
        if not isinstance(record, dict) or record.get("t") not in (
                "evt", "correction"):
            continue
        payload = record.get("payload")
        if not isinstance(payload, dict) or payload.get(
                "kind") != "five_hour_block_open":
            continue
        selected = by_id.get(record.get("id"))
        if selected is None or selected.status != "tombstone":
            continue
        account_key = payload.get("account_key")
        window_key = payload.get("five_hour_window_key")
        if not isinstance(account_key, str) or window_key is None:
            continue
        try:
            retired.add((account_key, int(window_key)))
        except (TypeError, ValueError):
            continue
    return frozenset(retired)


#: `_rebuild_stats_index_locked`'s default: carry the replaced index's trusted
#: derivation frontier, clipped to the rebuilt prefix.
_CARRY_FRONTIER = object()


def _rebuild_stats_index_locked(
    *,
    context: RebuildContext,
    target_path=None,
    high_water: "tuple[str, int] | None" = None,
    update_quota_cache: bool = True,
    before_swap=None,
    derivation_frontier=_CARRY_FRONTIER,
    whole_prefix: "bool | None" = None,
) -> RebuildResult:
    """Build a FRESH stats index from the journal alone (spec §5.4).

    Replays every segment in canonical `(segment, offset)` order into a fresh
    schema'd DB at a scratch sibling of the destination, then ATOMICALLY swaps it
    in — crash-safe (a mid-fold crash leaves only a discardable scratch). Folds
    are apply-only: the PIPELINE never runs, so no Model-A emission, no harvest,
    no alerts, no `reconcile_config` (see the module note above). Post-rebuild the
    cursor equals the journal high-water.

    `context` states WHY this rebuild ran (#496 S1 F3). It is keyword-only with
    no default, so a future call site cannot silently produce an unattributed
    quarantine incident; omitting it raises `TypeError` at the call.

    `target_path` selects the destination (default `DB_PATH`). `high_water`
    optionally pins the exact inclusive journal prefix; later bytes stay beyond
    the rebuilt cursor. `update_quota_cache=False` is the Task-C Claude-only
    path whose caller already holds a stable cache exclusion. The common
    cutover keeps a live destination in place until its validated replacement
    is ready, preserves the old family, detaches old sidecars, and atomically
    replaces the main file. A `target_path` build uses the same atomic
    publication but does not create a live-family quarantine incident.
    """
    # Imported HERE, not at module scope: `_cctally_journal` is on the ingest
    # path every status-line tick reaches, and `import tracemalloc` measured
    # 2.9 ms. Only a rebuild reads the peak, so only a rebuild pays for it.
    import tracemalloc

    start = time.monotonic()
    context = context.validate()
    # Resolve the rebuild record's path ONCE, here, because preservation runs
    # long before the record is written and both must name the same file
    # (#496 S1). Callers never supply it.
    record_stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%S_%f")
    context = _dc_replace(
        context,
        record_path=str(
            _cctally_core.LOG_DIR / f"stats-rebuild-{record_stamp}.json"
        ),
    )
    dest = (pathlib.Path(target_path) if target_path is not None
            else pathlib.Path(_cctally_core.DB_PATH))
    if whole_prefix is None:
        whole_prefix = high_water is None
    # #825/#832 fix round A: the frontier is a journal fact (every admitted
    # input at or before it has journaled decisions), so an apply-only rebuild
    # may carry a trusted one — never invent one. Fix round C (P1-1): it is
    # carried UNCHANGED, output end included, even past this rebuild's prefix.
    # Clipping it to the prefix would claim a frontier whose decisions are
    # interleaved, beyond it, with decisions derived from later inputs, which
    # no output end can describe soundly; a frontier ahead of the cursor only
    # stops live ingest from advancing it until the next completion.
    if derivation_frontier is _CARRY_FRONTIER:
        derivation_frontier = read_trusted_derivation_state(dest)

    # HW snapshot at the START — lines appended during the rebuild are past HW
    # and belong to the next ingest cycle (they replay idempotently); mirrors the
    # live cycle's §5.2.1 HW-prefix rule. #946 (spec 4.7 revision 2): the SAFE
    # endpoint of that prefix, so the rebuilt cursor, the admission summary,
    # the durable selector prefix and the Codex coverage claim all name the
    # last complete line this pass reads, never a torn suffix past it.
    hw = (_safe_pinned_high_water(high_water) if high_water is not None
          else journal_safe_high_water())
    # ONE segment snapshot for the whole rebuild (#496 S4 §4). `list_segments()`
    # re-enumerates the directory at call time and orders bootstrap segments
    # first, so a bootstrap segment appearing mid-rebuild would shift the indices
    # `iter_range` addresses by; before this, the read pass and the cutover scan
    # each listed separately and could already disagree about the journal's shape.
    all_segments = list_segments()
    segments = all_segments
    if hw is not None:
        if hw[0] not in segments:
            raise JournalError(
                f"rebuild high-water segment is missing: {hw[0]}"
            )
        current_size = os.path.getsize(_cctally_core.JOURNAL_DIR / hw[0])
        if hw[1] < 0 or hw[1] > current_size:
            raise JournalError(
                f"rebuild high-water offset is invalid for {hw[0]}: {hw[1]}"
            )
        segments = segments[:segments.index(hw[0]) + 1]

    # #825/#832 (spec 5.3): the account-bound boundary is a function of the
    # journal alone, so it is resolved once and applied to every record of the
    # pinned prefix BEFORE interpretation. The summary is rebuilt from scratch.
    admission_boundary = _whole_prefix_admission_boundary()
    # #825/#832 spec 5.6 item 9: the outcome quarantine is recomputed in
    # journal order, inline in the single read pass, by the same fold live
    # ingest runs.
    import _cctally_quarantine
    rebuild_quarantine = _cctally_quarantine.QuarantineFold.empty()
    #: #825/#832 fix round A (Codex Q2): the excluded events and correction
    #: actions of the pinned prefix, folded into the physical inventory.
    excluded_decisions: list = []
    rebuild_admission = AdmissionSummary(
        cutover_id=(None if admission_boundary is None
                    else _lib_account_protocol.CUTOVER_OP_ID),
        scanned_high_water=hw,
        complete_through=hw,
        boundary=admission_boundary,
    )

    # Observed BEFORE the scratch is built, because it describes the index this
    # rebuild is about to replace (#496 S5b). It is the only report a persistent
    # selector desynchronization gets: the live path's own recovery is silent by
    # §6.3's uniform policy, so without this a repeatedly degrading generation
    # check would leave no trace anywhere.
    selector_desync = _observe_selector_desynchronization(dest)

    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%S_%f")
    scratch = dest.with_name(dest.name + f".rebuilding-{stamp}")
    _remove_db_family(scratch)

    # Build a fresh schema'd empty index at the scratch path. `_target_path`
    # DISARMS open_db's auto-heal (no recursion) and yields the current schema
    # (migrations stamped, gated backfills no-op on empty, fixups marked).
    conn = _cctally_core.open_db(_target_path=str(scratch))
    malformed = 0
    lines_folded = 0
    phase_seconds: dict = {}
    traversal = {
        name: {"lines": 0, "bytes": 0, "decodes": 0}
        for name in ("stats_prefix", "cutover_suffix", "protocol_evidence",
                     "quota_replay")
    }
    quota_lock_hold = 0.0
    quota_hold_stats: dict = {}
    #: Whether this generation's quota projection was materialized from a cache
    #: whose recovery left an uncovered remainder. Declared out here because the
    #: record and the result are assembled outside the try that sets it.
    stats_projection_incomplete = False
    #: §4.4's single read-only WAL snapshot, carried from the quota cache leg to
    #: the projection pass. The leg appends it ONLY on the intact path, where it
    #: wrote nothing and its snapshot therefore still describes the cache the
    #: coverage verdict was decided against. A destructive clear landing between
    #: the verdict and the projection would otherwise publish a generation whose
    #: quota projection was materialized from a cleared cache while the verdict
    #: already read `covered`. Declared out here so the `finally` that closes it
    #: cannot meet an unbound name.
    quota_snapshot: list = []
    #: #496 S5b §4.7 "recorded, not silent": the coverage verdict, the boundary
    #: it reached and how many observations it had to replay. Additive to a
    #: `schemaVersion: 1` record under S4's rule, and the ONLY surface reporting
    #: it — §6.3 makes every degraded coverage state a silent full replay.
    quota_coverage: dict = {
        "status": "skipped", "reason": None, "replayedObservations": 0}
    tracing = tracemalloc.is_tracing()
    if tracing:
        tracemalloc.reset_peak()
    try:
        # ONE streaming pass. Decode each line once, feed the account last-seen
        # accumulator, capture the cutover inline, and retain only what a
        # consumer actually needs: the decision records decoded (5.08% of a
        # production journal) and the Codex quota observations as RAW BYTES
        # (1.64 GB against roughly six gigabytes of dicts). Everything else is
        # dropped as soon as it has contributed (#496 S4 §4). #997 D7: the
        # quota observations are now retained as COORDINATES (16 bytes each)
        # and the cache leg re-reads them one chunk at a time.
        #
        # #1004 D4: `decoded` is a `RetainedRecords`. A retained record is a
        # streamed slot (its coordinates and the digest of its line), re-read,
        # digest-checked and decoded on each access, so every pass sees a
        # fresh record equal to the one retained before; every other position
        # keeps its `None` slot. With `MATERIALIZE_FOR_TESTS` set the pass
        # retains the decoded records and hands on today's list (a test
        # switch).
        import _lib_retained_records
        materialize = _lib_retained_records.MATERIALIZE_FOR_TESTS
        decoded = _new_retained_records()
        quota_raw = QuotaLineSource()
        protocol_evidence = []
        prior_high_water = None
        cutover_captured = _CUTOVER_UNSEEN
        # Sequence -> journal coordinate, for correction-batch MARKERS only
        # (#496 S5b §3.5). That is what removes `_correction_commit_high_water`'s
        # separate traversal from the live fast path, and it is bounded to the
        # markers because nothing else is ever looked up: a production journal's
        # 64,248 correction records carry far fewer markers than lines.
        marker_coordinates: dict = {}
        # #1015 spec 5.1: sequence -> END coordinate of each reviewed weekly
        # decision op, recorded as read like the markers above, for its
        # `claude_weekly_correction_ops` row.
        op_coordinates: dict = {}
        last_seen = _lib_journal_router.LastSeenAccumulator()
        # #797/#823/#840 spec 4.3 D8: this rebuild is apply-only and never runs
        # the pipeline that projects provider samples live, so the pass offers
        # every ADMITTED record to the same projection, in bounded batches on
        # the scratch index.
        import _cctally_oauth_samples
        samples = _cctally_oauth_samples.RebuildProjector(conn)
        summaries = _SegmentSummaryCollector()
        # F12 (#496 S5b §5). Planned before the first segment is reached, from
        # the sidecar this pass's predecessor wrote and the coverage certificate
        # Stage 3 mints. A plan that elides nothing is exactly today's pass.
        elision = plan_segment_elision(segments, hw)
        hasher = _new_prefix_hasher()
        evidence_seconds = 0.0
        prefix = traversal["stats_prefix"]
        read_started = time.monotonic()
        # #997 D9: progress for a detached worker's state file (a no-op
        # unless one installed a sink); ticks are throttled to one write per
        # ten seconds.
        _lib_rebuild_progress.phase("rebuild:read", lines=0, bytes=0)

        def _elide_segment(name, lo, hi, stat_result) -> bool:
            """Contribute an elided segment's share instead of reading it."""
            nonlocal prior_high_water
            nonlocal malformed
            # #825/#832 (Codex fix-round-1 Q4): a summary describes its lines
            # WITHOUT admission, so past the frozen extents only a proven
            # Codex-quota-only segment may be elided; anything else is read
            # and admitted line by line.
            if not _lib_segment_summary.admission_permits_elision(
                    admission_boundary, name, hi,
                    elision.summaries.get(name)):
                return False
            summary = elision.decide(name, hi, stat_result)
            if summary is None:
                return False
            prefix["lines"] += summary.lines
            prefix["bytes"] += summary.bytes
            prefix["decodes"] += summary.decodes
            malformed += summary.malformed
            # EXACTLY the segment's `decoded`-entry count. A quota-only segment
            # contributes only placeholders, and `resolve_effective_events`
            # numbers candidates with `enumerate(records)` — three of the seven
            # structural violation kinds hash that number into a DURABLE
            # fingerprint that `journal_protocol_resolution` ops reference by
            # name, so contributing the wrong count makes an acknowledged
            # violation unresolvable (#496 S5b §5.4).
            for _ in range(int(summary.decoded_entry_count)):
                # An elided line is never read back; its coordinate is a
                # zero-length stand-in in its segment.
                decoded.append_retained(None, name, 0, 0)
            last_seen.merge(
                summary.last_seen_stamped,
                summary.last_seen_legacy_claude_at,
                summary.last_seen_legacy_codex_at,
            )
            summaries.adopt(summary)
            elision.quota_gaps.append(
                (name, len(quota_raw), summary.summarized_size, summary.lines))
            prior_high_water = (name, int(summary.summarized_size))
            return True

        if hw is not None:
            for segment, offset, raw in _iter_range_with_segments(
                None, hw, segments,
                on_segment=lambda name, size: hasher.begin_segment(
                    name, prior_high_water, size=size),
                on_bytes=hasher.extend,
                on_extent=lambda name, lo, hi, st: summaries.begin(
                    name, lo, hi, st, last_seen),
                elide=_elide_segment,
            ):
                prefix["lines"] += 1
                prefix["bytes"] += len(raw) + 1
                if not prefix["lines"] & 4095:
                    _lib_rebuild_progress.tick(
                        lines=prefix["lines"], bytes=prefix["bytes"])
                summaries.line(raw, offset + len(raw) + 1)
                rec = _lib_journal.decode_line(raw)
                if (rec is not None and rec.get("t")
                        in _lib_journal_router.RETAINED_RECORD_TYPES):
                    # #997 D15: a record this pass may retain is compacted
                    # before anything holds a reference to it.
                    rec = _lib_journal.compact_retained(rec)
                if rec is None:
                    malformed += 1
                    summaries.malformed_line()
                    prior_high_water = (
                        segment,
                        offset + len(raw) + 1,
                    )
                    continue
                prefix["decodes"] += 1
                if (admission_boundary is not None
                        and not _is_admitted(
                            rec, segment, offset, admission_boundary)):
                    # Excluded before interpretation: no protocol evidence, no
                    # cutover capture, no last-seen, no retained record — one
                    # positional placeholder, exactly like a non-retained line.
                    # Its raw bytes still feed the prefix hash above.
                    coord = _lib_account_protocol.Coordinate(segment, offset)
                    rebuild_admission.extend([ExcludedRecord(
                        coordinate=coord,
                        family=_lib_account_protocol.record_family(rec))])
                    _notify_excluded(rec, coord)
                    rebuild_quarantine.on_excluded(
                        rec, segment=segment, offset=offset)
                    if rec.get("t") in ("evt", "correction"):
                        excluded_decisions.append(
                            {"t": rec.get("t"), "id": rec.get("id"),
                             "rev": rec.get("rev", 0)})
                    summaries.decoded(False)
                    decoded.append_retained(None, segment, offset, len(raw))
                    prior_high_water = (segment, offset + len(raw) + 1)
                    continue
                rebuild_quarantine.on_record(
                    rec, segment=segment, offset=offset)
                samples.offer(rec)
                # `_capture_protocol_prefix_evidence` returns immediately for
                # anything that is not an op, so this guard changes nothing it
                # does — it moves the phase attribution's two clock reads from
                # every record to every op. That is 195 ops against 1,954,007
                # lines on a production journal, where the phase itself measures
                # zero because the journal carries no resolution operation.
                if rec.get("t") == "op":
                    evidence_started = time.monotonic()
                    _capture_protocol_prefix_evidence(
                        rec,
                        prior_high_water,
                        protocol_evidence,
                        # OPTIMISTIC ELISION, RE-READ FALLBACK (#496 S5b §5.1).
                        # `PrefixHashAccumulator` absorbs completed segments
                        # into ONE sequential sha256 and `hashlib` can neither
                        # export nor restore midstate, so a digest over a prefix
                        # containing an elided segment is not computable from
                        # the bytes this pass read. Handing `None` routes the
                        # digest to `journal_prefix_hash`, which re-reads the
                        # prefix from disk — including the elided segments — and
                        # produces the byte-identical durable digest. The op's
                        # own claimed hash is never accepted without this
                        # recomputation.
                        hasher=None if elision.elided else hasher,
                    )
                    evidence_seconds += time.monotonic() - evidence_started
                    if (isinstance(rec.get("payload"), dict)
                            and rec["payload"].get("kind")
                            in _lib_journal.PROTOCOL_RESOLUTION_KINDS):
                        # Nothing further is elided in this pass. The
                        # accumulator stays non-composable for the rest of it —
                        # a gap already read is still a gap — so every later
                        # evidence point also recomputes from disk; what this
                        # stops is a NEW gap opening after an op that will
                        # certainly be followed by more evidence points.
                        elision.resolution_seen = True
                # First cutover op wins, exactly as `find_accounts_cutover_op`
                # scans — captured here so the rebuild reads the journal once.
                if (cutover_captured is _CUTOVER_UNSEEN
                        and rec.get("id") == CUTOVER_OP_ID):
                    cutover_captured = _cutover_value_of(rec)
                # Folded into the OPEN SEGMENT's accumulator, which
                # `_SegmentSummaryCollector.close` merges into `last_seen` at the
                # boundary. The merge is a per-key maximum, so the resolved map
                # is identical to a single whole-pass fold (#496 S5b §5.4).
                summaries.last_seen.observe(rec, classify_legacy_provider)
                if rec.get("t") == "correction_batch":
                    marker_coordinates[len(decoded)] = (
                        segment,
                        offset + len(raw) + 1,
                    )
                elif (rec.get("t") == "op"
                        and isinstance(rec.get("payload"), dict)
                        and rec["payload"].get("kind")
                        in _cctally_oauth_samples.DECISION_OP_KINDS):
                    op_coordinates[len(decoded)] = (
                        segment,
                        offset + len(raw) + 1,
                    )
                retained = (
                    rec.get("t") in _lib_journal_router.RETAINED_RECORD_TYPES)
                summaries.decoded(retained, _is_codex_quota_obs(rec))
                if retained:
                    if materialize:
                        decoded.append_retained(
                            rec, segment, offset, len(raw))
                    else:
                        decoded.append_streamed(
                            raw, segment, offset, len(raw))
                else:
                    if update_quota_cache and _is_codex_quota_obs(rec):
                        quota_raw.append(segment, offset, len(raw))
                    # A PLACEHOLDER, not a dropped element. `resolve_effective_events`
                    # numbers candidates with `enumerate(records)`, and three of the
                    # seven structural violation kinds put that number inside
                    # `ProtocolViolation.evidence` — which the fingerprint hashes.
                    # That fingerprint is durable: it lands in
                    # `journal_protocol_violations` and is referenced by name from a
                    # `journal_protocol_resolution` op, which `_cctally_journal_repair`
                    # mints from the UNFILTERED record list. Renumbering here would
                    # therefore make a previously acknowledged violation unresolvable
                    # and raise on every later rebuild. The selector skips a non-dict
                    # element, so this costs one pointer and keeps every sequence
                    # identical to the pre-change numbering (#496 S4; corrects §4.7).
                    decoded.append_retained(None, segment, offset, len(raw))
                prior_high_water = (
                    segment,
                    offset + len(raw) + 1,
                )
        summaries.close(last_seen)
        samples.flush()
        samples = None
        # §6.3 "recorded, not silent": every elision refusal is a SILENT
        # fallback, and this block is the only surface that says which one.
        traversal["elision"] = elision.counters()
        phase_seconds["journal_read_decode"] = round(
            max(0.0, time.monotonic() - read_started - evidence_seconds), 6)
        phase_seconds["protocol_evidence"] = round(evidence_seconds, 6)
        traversal["protocol_evidence"]["bytes"] = hasher.bytes_hashed
        traversal["protocol_evidence"]["lines"] = hasher.digests_computed
        hasher = None
        # The sidecar is a pure re-derivable cache, so it is refreshed on the
        # way past rather than guarded by anything: this pass just pinned every
        # extent it describes, and `write_sidecar` swallows its own I/O failures
        # because a pass that could not write it is still a correct pass.
        if summaries.summaries:
            _lib_segment_summary.write_sidecar(
                segment_summary_sidecar_path(),
                [summaries.summaries[name] for name in segments
                 if name in summaries.summaries],
            )

        # Legacy account normalisation (#341, spec §2 / handoff item 2): a
        # pre-#341 real-account line lacks an account stamp — inject the cutover
        # mapping BEFORE the fold (Claude legacy -> the cutover op's account;
        # Codex legacy -> unattributed). `*`-families + already-stamped lines are
        # untouched. Resolved from the journal's own cutover op — inline when the
        # streamed prefix contained it, otherwise from the unvisited suffix alone
        # (falls back to `unattributed` when neither has it), so a fresh
        # single-account rebuild is byte-neutral.
        _lib_rebuild_progress.phase("rebuild:selection")
        cutover_started = time.monotonic()
        cutover_claude = _resolve_cutover_for_rebuild(
            cutover_captured, hw, all_segments, traversal["cutover_suffix"],
            boundary=admission_boundary)
        phase_seconds["cutover_suffix"] = round(
            time.monotonic() - cutover_started, 6)
        # #1015 spec 5.1: the observations the read pass staged take the
        # cutover's Claude account now that it is known, and the staging table
        # is dropped before the inventory check and publication.
        _cctally_oauth_samples.attribute_staged_observations(
            conn, cutover_claude)
        if materialize:
            # Every slot is a retained object here, so this decodes nothing.
            listed = list(decoded)
            decoded.close()
            decoded = listed
            for rec in decoded:
                if rec is not None:
                    _normalize_legacy_account_stamp(rec, cutover_claude)
        else:
            # #1004 D4: normalization moves to decode time. The hook is
            # installed before the first consumer reads a record (the staged
            # attribution above reads only projected tables), so every pass
            # below sees each record normalized, as the in-place loop left it.
            decoded.set_normalizer(
                lambda rec: _normalize_legacy_account_stamp(
                    rec, cutover_claude))

        # Resolve corrections BEFORE either disposable index is mutated. A
        # malformed revision, divergent same-revision candidate, or invalid
        # committed manifest leaves the existing destination untouched.
        selection_started = time.monotonic()
        selector_accumulators: dict = {}
        effective = _lib_journal.resolve_effective_events(
            decoded,
            protocol_prefix_evidence=protocol_evidence,
            accumulators=selector_accumulators,
        )
        # Durable selector state comes from THIS pinned traversal (#496 S5b
        # §3.3), so publication carries the fold and the index content together
        # and nothing has to read the journal a second time to derive it. The
        # generation identity is deliberately absent here: `stats_publication_
        # stamp` is written after the scratch is built, so a row populated now
        # cannot carry the identity it will publish under.
        selector_rows = _lib_selector_state.rows_from_selection(
            effective,
            accumulators=selector_accumulators,
            next_sequence=len(decoded),
            coordinates=marker_coordinates,
            covered=hw,
            cutover_seen=cutover_captured is not _CUTOVER_UNSEEN,
            cutover_account_key=(
                None if cutover_captured is _CUTOVER_UNSEEN
                else cutover_captured
            ),
        )
        # #1015 spec 5.1: every completed batch's lineage from this
        # selection's revision order (tombstoned and dominated revisions
        # included), at the commit coordinate the selector rows carry.
        _lineage_fold = selector_accumulators["fold"]
        lineage_entries = _batch_lineage_entries(
            _lineage_fold, sorted(_lineage_fold.completed),
            lambda batch_id: marker_coordinates.get(
                _lineage_fold.markers[batch_id]["commit"][3]))
        _lineage_fold = None
        phase_seconds["effective_selection"] = round(
            time.monotonic() - selection_started, 6)

        # Cache leg BEFORE any stats txn (provider-flock lock-order): journal
        # Codex quota obs -> cache.db quota_window_snapshots. The retained bytes
        # are decoded inside the leg's existing transaction and freed here, so
        # the SQLite fold never runs on top of them.
        _lib_rebuild_progress.phase("rebuild:quota-leg")
        leg_started = time.monotonic()
        if update_quota_cache:
            quota_lock_hold = _rebuild_quota_cache_leg_raw(
                quota_raw, decoded, cutover_claude, traversal["quota_replay"],
                high_water=hw, coverage=quota_coverage,
                decoded_end=prior_high_water, snapshot_out=quota_snapshot,
                elision_gaps=elision.quota_gaps, hold_stats=quota_hold_stats)
        quota_raw = []
        phase_seconds["quota_cache_leg"] = round(
            time.monotonic() - leg_started, 6)

        # One ordered fold stream: op-folds (order 5) + evts, keyed by
        # (fold_order, canonical seq) so referenced families resolve before
        # referencing ones and crash-replay duplicates fold idempotently.
        stream: list = []
        for seq, rec in enumerate(decoded):
            if rec is None:
                continue
            t = rec.get("t")
            kind = (rec.get("payload") or {}).get("kind")
            if t == "op" and kind in FOLD_APPLIERS:
                stream.append((_OP_FOLD_ORDER, seq, "op", rec))
        for seq, rec in enumerate(effective.active):
            stream.append((_fold_order(rec), seq, "evt", rec))
        stream.sort(key=lambda x: (x[0], x[1]))
        structural = [s for s in stream if s[0] < _REBUILD_MILESTONE_ORDER]
        tail = [s for s in stream if s[0] >= _REBUILD_MILESTONE_ORDER]

        _stats_rebuild_test_pause("rebuild_fold_started")
        fold_started = time.monotonic()
        _lib_rebuild_progress.phase("rebuild:fold", rows=0)

        # Phase 1 (txn A) — structural folds: op floors, snapshot_accept, cost
        # snapshots, resets+suppression, block_close, arming, credit effects.
        conn.execute("BEGIN IMMEDIATE")
        try:
            _write_selector_state(conn, selector_rows)
            write_batch_lineage(conn, lineage_entries, authoritative=True)
            for _order, _seq, kind, rec in structural:
                if kind == "op":
                    FOLD_APPLIERS[(rec.get("payload") or {}).get("kind")](conn, rec)
                    _cctally_oauth_samples.record_correction_op(
                        conn, rec, op_coordinates.get(_seq))
                else:
                    _apply_evt(conn, rec)
                lines_folded += 1
                if not lines_folded & 1023:
                    _lib_rebuild_progress.tick(rows=lines_folded)
            conn.commit()
        except BaseException:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        # Reported separately from `stats_fold` because this span is PART of how
        # long the retained cache read snapshot stays open past the point it
        # could have been consumed — see the WAL-pinning note in
        # docs/journal-gotchas.md. Measured at 0.56 s over a 1.6 GB journal, and
        # that figure is a LOWER BOUND on the pin, not the pin itself: this
        # timer starts at `fold_started`, which is set after the fold stream is
        # built and sorted above, and the snapshot opened earlier still inside
        # `_rebuild_quota_cache_leg_raw`. The full pin is the leg's post-snapshot
        # span plus the stream build and sort plus this fold. `quota_cache_leg`
        # is reported separately, so an operator can bound the first term.
        phase_seconds["structural_fold"] = round(
            time.monotonic() - fold_started, 6)

        # §4.4's bundle is read from the retained snapshot here, BEFORE phase 2a
        # and before the stats transaction, so the cache read transaction closes
        # as early as it can rather than being held across a stats write. An
        # absent or unreadable snapshot leaves the bundle None, and the
        # projection reads its own connection exactly as it did before.
        #
        # An open WAL read transaction holds a read mark, so
        # `wal_checkpoint(TRUNCATE)` from any other process returns busy for as
        # long as this snapshot lives — which disables both of issue #297's
        # persistent defences. Reading it here rather than after phase 2a is
        # what bounds that window: measured on a 1.6 GB journal, the structural
        # fold above is 0.56 s and the open-block projection below is 27.7 s, so
        # this placement removes about 98% of the pin. The RELATIVE claim is
        # what those two figures support; neither is the absolute pin, because
        # the snapshot opens inside the quota cache leg and both timers start
        # later (see the note on `structural_fold` above). It cannot move any
        # earlier without holding the bundle's 254 MiB of observations (measured
        # on the same store, 232,466 rows) across the structural fold as well.
        #
        # #997 D14: the read-pass state is released FIRST, so the bundle's
        # observations (and, without a snapshot, the projection's own load in
        # transaction B) reuse its memory instead of stacking on it. The
        # open-block projection reads that state only through
        # `journaled_block_first_observations`, so its compact result is
        # computed here, with the three `effective` fields the result reads
        # later. `selector_accumulators` goes too: its `SelectorFold`
        # candidates hold decoded event records. `selector_rows` (materialized
        # above, for `_validate_selector_state`) and the records `tail` retains
        # for transaction B stay. The pin on the cache snapshot grows only by
        # this compact computation; the bundle is still read before phase 2a.
        # `rec` is the folds' loop variable, still naming the last structural
        # event.
        journaled_first = journaled_block_first_observations(
            decoded, effective.by_id)
        # #956 spec 4.6.3: collected while the effective selection is still
        # held, and handed to Phase 2a beside `journaled_first`.
        retired_openings = retired_block_openings(decoded, effective.by_id)
        conflicts = effective.conflicts
        protocol_violations = effective.protocol_violations
        acknowledged = effective.acknowledged_protocol_violations
        decoded = effective = stream = structural = rec = None
        selector_accumulators = None
        quota_bundle = _read_quota_projection_bundle(quota_snapshot)

        # Phase 2a — OPEN 5h block projection (own txn; block-only). Closed blocks
        # came from block_close evts; this materializes the never-closed window(s)
        # so the five_hour_milestone block_id derived_fk resolves. Best-effort
        # (the open block is a projection, §5.3).
        _lib_rebuild_progress.phase("rebuild:open-blocks")
        projection_started = time.monotonic()
        try:
            cctally = sys.modules.get("cctally")
            bf = getattr(cctally, "_backfill_five_hour_blocks", None)
            if bf is not None:
                # #825/#832 fix rounds J4/J5: the open block's start columns
                # come from the window's FIRST WRITER — its first effective
                # `snapshot_accept` in journal order, which a credit's
                # stale-replica removal cannot delete and an earlier capture
                # appended later cannot displace.
                bf(conn, only_missing=True, journaled_first=journaled_first,
                   retired_openings=retired_openings)
        except Exception as exc:  # pragma: no cover — projection is best-effort
            print(f"[rebuild] open 5h block re-materialization failed: {exc}",
                  file=sys.stderr)
        phase_seconds["open_block_projection"] = round(
            time.monotonic() - projection_started, 6)
        journaled_first = retired_openings = None

        _lib_rebuild_progress.phase("rebuild:stats-fold", rows=lines_folded)
        # Phase 2b + 3 (txn B) — quota projection re-materialization (after the
        # order-45 arming folds) + milestone/budget folds + cursor advance.
        conn.execute("BEGIN IMMEDIATE")
        try:
            try:
                import _cctally_quota as _q
                _q.rematerialize_quota_projection_for_rebuild(
                    conn, bundle=quota_bundle)
            except Exception as exc:  # pragma: no cover — projection best-effort
                print(f"[rebuild] quota projection re-materialization failed: {exc}",
                      file=sys.stderr)
            # §4.7's durable, per-transaction gate. It is set in the SAME
            # transaction that materializes the projection it describes, so a
            # rollback leaves neither, and it rides into the live index with the
            # generation's own content — a process-local `RebuildResult` field
            # could not survive publication, and in-place publication
            # deliberately keeps already-open readers alive, so a connection can
            # observe the incomplete generation without ever calling `open_db`
            # again.
            _written = _write_quota_projection_state(
                conn, coverage=quota_coverage, high_water=hw)
            # `None` is "could not write the flag at all". Fail CLOSED: report
            # incomplete, so the generation is reconciled rather than served on
            # the strength of a flag nobody could store.
            stats_projection_incomplete = (
                True if _written is None else _written)
            for _order, _seq, _kind, rec in tail:
                _apply_evt(conn, rec)
                lines_folded += 1
                if not lines_folded & 1023:
                    _lib_rebuild_progress.tick(rows=lines_folded)
            # Fold-time `last_seen_utc` derivation (#341): re-derive each
            # account's last-seen from the whole journal. The map was
            # accumulated during the single read pass — `decoded` no longer
            # contains observations, so deriving from it here would silently
            # drop every observation's contribution (#496 S4 §4.6).
            _apply_account_last_seen(
                conn,
                last_seen.resolve(cutover_claude, _lib_accounts.UNATTRIBUTED),
            )
            if hw is not None:
                _write_admission_summary(conn, rebuild_admission)
                rebuild_quarantine.persist(conn)
                _record_excluded_revisions(conn, excluded_decisions)
                _write_derivation_frontier(conn, derivation_frontier)
                _write_cursor(conn, hw[0], hw[1])
            conn.commit()
        except BaseException:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        phase_seconds["stats_fold"] = round(time.monotonic() - fold_started, 6)

        _lib_rebuild_progress.phase("rebuild:validate")
        validate_started = time.monotonic()
        rows_by_table = {}
        for tbl in _REBUILD_COUNT_TABLES:
            try:
                rows_by_table[tbl] = conn.execute(
                    f"SELECT COUNT(*) FROM {tbl}").fetchone()[0]
            except sqlite3.Error:
                rows_by_table[tbl] = 0
        _validate_rebuilt_stats_index(conn, hw)
        # The SEMANTIC half (#496 S5b §6.2). The structural checks above cover
        # the new tables' existence and definition; without this, a scratch
        # carrying correct legacy rows and WRONG selector state would validate,
        # receive a matching generation stamp, and then be trusted by the fast
        # path — which is the precise failure shape epic #496 exists to
        # eliminate, reintroduced one layer up. `selector_rows` is the full
        # selection this pass already derived from the pinned traversal, so the
        # comparison costs no second journal read.
        _validate_selector_state(conn, selector_rows)
        _stats_rebuild_test_pause("rebuild_scratch_complete")
        phase_seconds["scratch_validate"] = round(
            time.monotonic() - validate_started, 6)
    finally:
        conn.close()
        # A retained coverage snapshot holds an open read transaction on
        # `cache.db`, which pins the WAL against checkpointing for as long as it
        # lives. `_read_quota_projection_bundle` closes it on every ordinary
        # path; this covers the paths that raise before reaching it, which
        # matters most in a long-lived process such as the dashboard's auto-heal
        # thread. Closing twice is harmless.
        for _retained in quota_snapshot:
            _close_coverage_snapshot(_retained)
        quota_snapshot = []

    # Closed, committed, validated, and durable before the old family is
    # touched. DELETE/FULL has no WAL drain step; WAL/SHM presence is a contract
    # failure, never something application code repairs by unlinking.
    _assert_stats_wal_sidecars_absent(scratch, phase="scratch validation")
    with scratch.open("rb") as handle:
        os.fsync(handle.fileno())
    _fsync_dir(scratch.parent)

    # Extract the compact result data and RELEASE the replay structures before
    # publication begins (#496 S3 §4.2). The in-place attempt can add a
    # database-sized rollback journal while the scratch still exists, so the
    # multi-gigabyte replay peak must not still be resident on top of it.
    segments_read = len(segments)
    # `conflicts`, `protocol_violations` and `acknowledged` were captured
    # before the quota projection bundle loaded, where the read-pass state was
    # released (#997 D14).
    # The pre-publication window is what F9's memory acceptance is measured
    # over: everything after this point is publication, whose rollback-journal
    # cost S3 already accounts for through projected headroom.
    peak_heap_bytes = (
        tracemalloc.get_traced_memory()[1] if tracing else 0)
    tail = None
    segments = protocol_evidence = last_seen = None

    # First fresh-connection validation (#496 S1 F1). A failure here raises
    # BEFORE any preservation, so no incident is created and the old family
    # stays live — the existing contract is preserved exactly.
    pre_error = validate_published_stats_index(scratch, hw)
    if pre_error is not None:
        raise JournalError(
            f"rebuilt stats index failed pre-publication validation: {pre_error}"
        )
    _assert_stats_wal_sidecars_absent(
        scratch, phase="fresh pre-publication validation"
    )

    _lib_rebuild_progress.phase("rebuild:publish")
    publication_started = time.monotonic()
    incident = _publish_rebuilt_stats_index(
        scratch=scratch,
        destination=dest,
        preserve_existing=target_path is None,
        before_swap=before_swap,
        context=context,
        high_water=hw,
        record={
            "schemaVersion": 1,
            "trigger": context.trigger,
            "triggerError": context.trigger_error,
            "forensicsPath": context.forensics_path,
            "binaryVersion": _binary_version(),
            "binaryEpoch": _cctally_core.STATS_INDEX_EPOCH,
            "sqliteRuntimeVersion": sqlite3.sqlite_version,
            "highWater": [hw[0], hw[1]] if hw is not None else None,
            "destination": str(dest),
            "targetPath": str(target_path) if target_path is not None else None,
            "segmentsRead": segments_read,
            "linesFolded": lines_folded,
            "malformed": malformed,
            "rowsByTable": rows_by_table,
            "buildSeconds": round(time.monotonic() - start, 3),
            "prePublicationValidation": {"ok": True, "error": None},
            # Additive instrumentation (#496 S4 §8.7). Additive keys do not bump
            # `schemaVersion` and no existing field changes meaning. `publication`
            # is absent HERE and present on `RebuildResult`: publication copies
            # this dict before it writes it, so its own duration cannot be known
            # at the time the record is written.
            "phaseSeconds": dict(phase_seconds),
            "traversal": {
                name: dict(counts) for name, counts in traversal.items()
            },
            "peakHeapBytes": peak_heap_bytes,
            # #997 D11: the process-lifetime resident peak, which for the
            # detached worker covers completion and this rebuild.
            "peakResidentBytes": _lib_rebuild_progress.peak_resident_bytes(),
            "quotaLockHoldSeconds": round(quota_lock_hold, 6),
            # #997 D7: the longest single hold; the field above stays the
            # cumulative hold across chunks and retries.
            "quotaLockMaxHoldSeconds": round(
                quota_hold_stats.get("maxSeconds", 0.0), 6),
            "selectorDesynchronized": selector_desync,
            "quotaCacheCoverage": quota_coverage,
            # §4.7: distinct from `quotaCacheCoverage`, which describes the
            # CACHE. This describes the PUBLISHED INDEX, and a consumer must not
            # read one as the other. The record is written before publication
            # returns, so a crash afterwards still leaves the remainder
            # discoverable.
            "statsQuotaProjectionIncomplete": stats_projection_incomplete,
        },
    )
    if target_path is None:
        # #787 / #861 AD22: a query reads stats.db only beside its
        # maintenance lock (a missing lock is `absent`), so the owner that
        # publishes the live index leaves the lock it would have opened.
        _lock = os.open(_cctally_core.STATS_LOCK_MAINTENANCE_PATH,
                        os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        os.close(_lock)
    phase_seconds["publication"] = round(
        time.monotonic() - publication_started, 6)

    # #769 S11 (#824). LIVE destination only. A `target_path` build is a scratch
    # or preview index that nothing renders from, and mutating a projection file
    # on its behalf would let a preview change what the status line shows.
    if target_path is None:
        _rematerialize_five_hour_high_water(dest)
        # #825/#832 spec 8: a rebuild of the whole journal recomputes the
        # excluded population and compares it with the durable evidence; an
        # unchanged population keeps its age. A pinned-prefix rebuild saw only
        # part of the journal, so it leaves the evidence alone.
        if whole_prefix:
            _record_legacy_writer_evidence(rebuild_admission)

    return RebuildResult(
        rows_by_table=rows_by_table, malformed=malformed,
        duration_s=time.monotonic() - start, segments_read=segments_read,
        lines_folded=lines_folded, conflicts=conflicts,
        protocol_violations=protocol_violations,
        acknowledged_protocol_violations=acknowledged,
        quarantine_dir=incident,
        phase_seconds=phase_seconds,
        traversal=traversal,
        peak_heap_bytes=peak_heap_bytes,
        quota_lock_hold_seconds=round(quota_lock_hold, 6),
        selector_desynchronized=selector_desync,
        quota_cache_coverage=quota_coverage,
        stats_quota_projection_incomplete=stats_projection_incomplete,
    )


# ==========================================================================
# Cutover — one-time in-place upgrade of a pre-journal install (spec §8, Task 9)
# ==========================================================================
#
# `run_cutover(conn)` exports every journal-covered row of a legacy stats.db
# (already at migration head 13, schema applied) into a NEW `bootstrap-<ts>.jsonl`
# segment, stamps `journal_id = b:<table>:<rowid>` back onto every exported row,
# advances the ingest cursor past the bootstrap, and stamps
# `user_version = STATS_INDEX_EPOCH` — the last three ALL inside ONE
# `BEGIN IMMEDIATE` transaction, so a crash before the commit rolls the DB back
# to the fully-functional legacy shape (PRAGMA user_version is transactional in
# WAL). `open_db` calls this once per legacy open (version-only trigger, §8).
#
# Re-classification (§5.3 / §8): weekly_usage_snapshots rows export as
# `snapshot_accept` evts (verbatim decisions — replay never re-derives clamps);
# weekly_credit_floors as `op` lines (the ONLY op family); every harvest-family
# row as its evt kind with logical-FK refs (`b:<ref_table>:<fk_rowid>`), so
# `rebuild_stats_index` over the bootstrap alone reproduces the exported DB.
# quota_window_snapshots (cache.db) export as `obs` lines (the §1 latent
# data-loss hole: the rollout JSONL evaporates, so the journal becomes their
# durable home). OPEN five_hour_blocks are re-materialized projections — they are
# NOT exported and keep NULL journal_id, so a later close is still harvested.
#
# Retry safety (§8 / P1.9): rename-then-stamp with STABLE bootstrap ids. The
# segment is built at a `.partial` name, fsync'd, then renamed into place before
# the stamping runs; a re-run after any crash re-exports byte-identical lines
# (ids are `b:<table>:<rowid>`, independent of the retry's timestamp), so a
# duplicate/leftover bootstrap folds idempotently (`INSERT OR IGNORE`). The
# cutover does NOT take the ingest lock. **The conclusion is right; the reason
# once written here was false and is corrected (#386).** It was: "open_db
# reaches it from INSIDE run_stats_ingest's own ingest-lock hold — re-acquiring
# would self-deadlock." It does not: `run_stats_ingest` takes maintenance
# EXCLUSIVE *before* `open_db()` on the legacy/fresh branch and only acquires
# `journal.ingest.lock` after `open_db` has returned, so cutover never runs
# under an ingest hold from that path.
#
# The real reason is that cutover runs under maintenance-EXCLUSIVE — since #386,
# unconditionally, via `_cctally_store.stats_open_time_guard()` around
# `open_db`'s whole open-time mutation region, whichever command reached it.
# Maintenance-exclusive already serializes it against ingest, so the ingest lock
# would add nothing; single-flight of the STAMP is provided by `BEGIN
# IMMEDIATE`, and concurrent cutovers converge by id.
#
# DO NOT "fix" this by making cutover take the ingest lock. `holds_ingest_lock()`
# now exists, and the deleted sentence reads like an invitation to add the
# acquire with a re-entrancy check. Taking maintenance then ingest here would be
# in lock order and would not deadlock — it would simply be a second, redundant
# lock on a path that already holds the stronger one.


def _cutover_iso(dt_utc: dt.datetime) -> str:
    return (dt_utc.astimezone(dt.timezone.utc)
            .isoformat(timespec="seconds").replace("+00:00", "Z"))


def _cutover_ref(ref_table: str, fk_value) -> str:
    """The logical FK ref for a legacy integer FK: `b:<ref_table>:<rowid>`, or
    the ``"0"`` no-FK sentinel (spec §4.2). Every exported row's journal_id is
    `b:<table>:<its rowid>`, so a FK pointing at rowid N is exactly
    `b:<ref_table>:N` — no lookup needed; an orphan FK folds to a dropped row on
    rebuild (INSERT OR IGNORE), same as today."""
    if fk_value in (0, None, "0", ""):
        return "0"
    return _lib_journal.bootstrap_id(ref_table, fk_value)


@dataclass(frozen=True)
class _CutoverSpec:
    """How to export one legacy stats table at cutover (spec §8 / §5.3)."""

    table: str
    kind: str
    line: str                       # "evt" | "op" | "obs"
    at_col: str                     # column supplying the line `at`
    fk_refs: dict = field(default_factory=dict)   # column -> (ref_table, ref_key)
    exclude: tuple = ()             # extra payload columns to drop (derived_fk)
    closed_only: bool = False       # five_hour_blocks: closed rows only
    children: tuple = ()            # (payload_key, child_table)
    # `stamp=False` for a §5.3 "state" family with NO journal_id column
    # (quota_alert_arming): its fold applier converges by NATURAL-KEY upsert, so
    # there is nothing to stamp back and it is excluded from the no-NULL-survivors
    # invariant (§8). When `natural_key_id` is set, the exported evt id is the
    # state-instance form (`<natural_key_prefix>:<col>:<col>…`) matching the LIVE
    # emission, instead of the `b:<table>:<rowid>` bootstrap id.
    stamp: bool = True
    natural_key_prefix: str = ""    # evt_id kind prefix (e.g. "qaa")
    natural_key_id: tuple = ()      # columns forming the natural-key evt id


# Order is cosmetic — the fold sorts by dependency (`_fold_order`); the file
# order does not affect correctness. Kept referenced-before-referencing for
# readability.
_CUTOVER_SPECS = (
    _CutoverSpec("weekly_credit_floors", "weekly_credit_floor", "op",
                 "applied_at_utc"),
    _CutoverSpec("weekly_usage_snapshots", "snapshot_accept", "evt",
                 "captured_at_utc"),
    _CutoverSpec("weekly_cost_snapshots", "weekly_cost_snapshot", "evt",
                 "captured_at_utc"),
    _CutoverSpec("week_reset_events", "week_reset", "evt", "detected_at_utc"),
    _CutoverSpec("five_hour_reset_events", "five_hour_credit", "evt",
                 "detected_at_utc"),
    _CutoverSpec("five_hour_blocks", "five_hour_block_close", "evt",
                 "last_updated_at_utc", closed_only=True,
                 children=_BLOCK_CHILDREN),
    _CutoverSpec(
        "percent_milestones", "percent_milestone", "evt", "captured_at_utc",
        fk_refs={
            "usage_snapshot_id": ("weekly_usage_snapshots", "usage_snapshot_ref"),
            "cost_snapshot_id": ("weekly_cost_snapshots", "cost_snapshot_ref"),
            "reset_event_id": ("week_reset_events", "reset_event_ref"),
        }),
    _CutoverSpec(
        "five_hour_milestones", "five_hour_milestone", "evt", "captured_at_utc",
        fk_refs={
            "usage_snapshot_id": ("weekly_usage_snapshots", "usage_snapshot_ref"),
            "reset_event_id": ("five_hour_reset_events", "reset_event_ref"),
        },
        exclude=("block_id",)),   # derived_fk: re-derived from five_hour_window_key
    _CutoverSpec("budget_milestones", "budget", "evt", "crossed_at_utc"),
    _CutoverSpec("projected_milestones", "projected", "evt", "crossed_at_utc"),
    _CutoverSpec("project_budget_milestones", "project_budget", "evt",
                 "crossed_at_utc"),
    # quota_alert_arming (§5.3 "state") — its activation boundary is a
    # forward-only alert clock (`activated_at_utc`) that must survive rebuild so
    # the reconcile honors it (no historical re-fires). No journal_id column →
    # NOT stamped; the fold applier upserts by natural key. The evt id is the
    # `qaa:` state-instance form (matching the live emission in
    # `_cctally_quota._codex_leg._emit_arming`): the natural row key is followed
    # by fingerprint + activation boundary so distinct state transitions never
    # collide at rev 0, while exact re-emission of one state converges.
    _CutoverSpec("quota_alert_arming", "quota_alert_arming", "evt",
                 "activated_at_utc", stamp=False, natural_key_prefix="qaa",
                 natural_key_id=("source", "source_root_key", "account_key",
                                 "logical_limit_key", "observed_slot",
                                 "window_minutes", "rule_fingerprint",
                                 "activated_at_utc")),
    _CutoverSpec("quota_threshold_events", "quota_threshold_event", "evt",
                 "created_at_utc", stamp=False, natural_key_prefix="qte",
                 natural_key_id=("source", "source_root_key", "account_key",
                                 "logical_limit_key", "observed_slot",
                                 "window_minutes", "resets_at_utc",
                                 "threshold")),
    # quota_threshold_events (#416 spec §7.2, review F13) — TERMINAL alert
    # evidence, modelled exactly on the quota_alert_arming precedent above: no
    # `journal_id` column -> NOT stamped, and the fold applier converges by
    # natural key. The `qte:` id mirrors the table's own UNIQUE key so one
    # crossing is one event forever, and it MUST match the live emitter in
    # `_cctally_quota._codex_leg._emit_terminal_event`.
    #
    # This spec covers a legacy install that has not yet cut over. An install
    # already past the cutover carries no history here — which is exactly why
    # the live emitter exists: without it, only pre-cutover rows would ever be
    # replayable, and every row written since would still be lost on a rebuild.
)

def _export_stats_table(conn, spec) -> list:
    """Return `[(line_record, rowid), ...]` for every row of `spec.table`
    (closed rows only when `spec.closed_only`). Bootstrap id = b:<table>:<rowid>;
    FK columns become logical refs; block children embed under `_models`/
    `_projects` (spec §8)."""
    where = " WHERE is_closed = 1" if spec.closed_only else ""
    rows = conn.execute(f"SELECT * FROM {spec.table}{where}").fetchall()
    out = []
    for row in rows:
        rowid = row["id"]
        payload = {}
        for key in row.keys():
            # account_key (#341) is NEVER exported — a legacy stats.db row carries
            # only the schema DEFAULT ('unattributed'/'*'), so exporting it would
            # make the bootstrap evt look already-stamped and defeat the rebuild's
            # legacy normalisation. Dropping it lets the fold re-derive the right
            # account (Claude legacy -> cutover op's account; Codex legacy ->
            # unattributed; `*`-families -> schema DEFAULT '*').
            if key in ("id", "journal_id", "account_key") \
                    or key in spec.fk_refs or key in spec.exclude:
                continue
            payload[key] = row[key]
        for col, (ref_table, ref_key) in spec.fk_refs.items():
            payload[ref_key] = _cutover_ref(ref_table, row[col])
        for payload_key, child_table in spec.children:
            child_rows = conn.execute(
                f"SELECT * FROM {child_table} WHERE block_id = ? ORDER BY id",
                (rowid,)).fetchall()
            payload[payload_key] = [
                {k: cr[k] for k in cr.keys() if k not in ("id", "block_id")}
                for cr in child_rows]
        if spec.kind in ("quota_alert_arming", "quota_threshold_event"):
            payload["journal_identity_version"] = 2
        if spec.natural_key_id:
            # §5.3 "state" family: the evt id is the state-instance form (matching
            # the live emission), NOT the b:<table>:<rowid> bootstrap id. A
            # legacy (pre-#341) stats.db has no `account_key` column, so that
            # missing component is the sentinel (#341).
            row_cols = set(row.keys())
            bid = _lib_journal.evt_id(
                spec.natural_key_prefix,
                *(row[c] if c in row_cols else _lib_accounts.UNATTRIBUTED
                  for c in spec.natural_key_id))
        else:
            bid = _lib_journal.bootstrap_id(spec.table, rowid)
        at = row[spec.at_col]
        if spec.line == "op":
            rec = _lib_journal.make_op(
                at=at, src="bootstrap", payload={**payload, "kind": spec.kind})
            rec["id"] = bid
        else:  # evt
            rec = _lib_journal.make_evt(kind=spec.kind, id=bid, at=at,
                                        payload=payload)
        out.append((rec, rowid))
    return out


def _export_quota_obs() -> list:
    """Export cache.db `quota_window_snapshots` as `obs` lines (spec §8/§5.3).
    Read-only, best-effort: a missing table / cache.db is a clean empty result
    (the durable obs simply have nothing to carry). id = b:quota_window_
    snapshots:<rowid>; NOT stamped in cache.db (that table has no journal_id —
    it re-materializes from the journal)."""
    cache_path = _cctally_core.CACHE_DB_PATH
    if not cache_path.exists():
        return []
    try:
        cache = sqlite3.connect(f"file:{cache_path}?mode=ro", uri=True)
    except sqlite3.Error:
        return []
    try:
        # account_key (#341) rides the obs top-level ``account`` field, NOT the
        # payload — so a NULL/unattributed cache row exports an obs that OMITS the
        # field (byte-stable, invariant #1). Selected after the payload cols when
        # present; a pre-#341 cache lacking the column exports NULL (never loses
        # the durable quota obs).
        has_account = any(
            str(r[1]) == "account_key"
            for r in cache.execute("PRAGMA table_info(quota_window_snapshots)")
        )
        acct_sel = ", account_key" if has_account else ", NULL AS account_key"
        cols = ", ".join(_QUOTA_SNAPSHOT_COLS)
        rows = cache.execute(
            f"SELECT id, {cols}{acct_sel} FROM quota_window_snapshots"
        ).fetchall()
    except sqlite3.Error:
        return []
    finally:
        cache.close()
    out = []
    for row in rows:
        rowid = row[0]
        payload = {"kind": _QUOTA_OBS_KIND}
        for i, col in enumerate(_QUOTA_SNAPSHOT_COLS):
            payload[col] = row[1 + i]
        account = row[1 + len(_QUOTA_SNAPSHOT_COLS)]
        at = payload.get("captured_at_utc") or _now_iso()
        rec = _lib_journal.make_obs(at=at, src="bootstrap", provider="codex",
                                    account=account, payload=payload)
        rec["id"] = _lib_journal.bootstrap_id("quota_window_snapshots", rowid)
        out.append(rec)
    return out


def _cutover_segment_name(
    now_utc: dt.datetime, *, existing: "list[str] | tuple[str, ...]" = ()
) -> str:
    """Mint a bootstrap name that sorts after every published bootstrap.

    Wall time supplies the ordinary name. A crash orphan can be later than a
    retry after a backward clock step, so a non-newest candidate is re-minted
    one microsecond after the canonically newest published bootstrap (#509).
    Fail closed when that name is not parseable or cannot be advanced: writing
    behind it would leave the segment outside the cursor, while reusing its name
    would overwrite append-only journal truth.
    """
    def _name(value: dt.datetime) -> str:
        ts = value.astimezone(dt.timezone.utc).strftime("%Y%m%dT%H%M%S_%f")
        return f"{_lib_journal.BOOTSTRAP_PREFIX}{ts}.jsonl"

    candidate = _name(now_utc)
    bootstraps = [
        name for name in existing
        if name.startswith(_lib_journal.BOOTSTRAP_PREFIX)
    ]
    if not bootstraps:
        return candidate
    newest = max(bootstraps, key=_lib_journal.segment_sort_key)
    if (_lib_journal.segment_sort_key(candidate)
            > _lib_journal.segment_sort_key(newest)):
        return candidate

    prefix = _lib_journal.BOOTSTRAP_PREFIX
    suffix = ".jsonl"
    try:
        if not newest.endswith(suffix):
            raise ValueError("missing .jsonl suffix")
        newest_at = dt.datetime.strptime(
            newest[len(prefix):-len(suffix)], "%Y%m%dT%H%M%S_%f"
        ).replace(tzinfo=dt.timezone.utc)
        reminted = _name(newest_at + dt.timedelta(microseconds=1))
    except (OverflowError, ValueError) as exc:
        raise JournalError(
            "cannot mint a cutover bootstrap after the canonically newest "
            f"published segment {newest!r}"
        ) from exc
    if (_lib_journal.segment_sort_key(reminted)
            <= _lib_journal.segment_sort_key(newest)):
        raise JournalError(
            "cutover bootstrap remint did not advance canonical order past "
            f"{newest!r}"
        )
    return reminted


def _encode_bootstrap_lines(lines: list) -> bytes:
    """The cutover export as one verified blob (spec §8 verify step).

    Encoding is separated from writing because `run_cutover` digests the blob
    before it decides whether a byte-identical segment already exists (#496 S5
    §3). Encoding twice would compute the reuse digest over a different object
    than the one written, so this is the single encode both uses.
    """
    encoded = []
    for rec in lines:
        data = _lib_journal.encode_line(rec)
        if len(data) > _MAX_LINE_BYTES:
            raise JournalError(
                f"cutover line is {len(data)} bytes, exceeds the "
                f"{_MAX_LINE_BYTES}-byte limit (spec §4.3)")
        encoded.append(data)
    blob = b"".join(encoded)
    if blob.count(b"\n") != len(lines):
        raise JournalError(
            "cutover export line count mismatch (spec §8 verify step)")
    return blob


def _reusable_bootstrap(candidate_digest: str, candidate_size: int):
    """`(name, size)` of a published bootstrap identical to the candidate blob.

    Every published bootstrap is REPORTED, because `reusable_bootstrap_name`
    refuses a match that is not the canonically newest one; only segments whose
    byte length already equals the candidate's are READ, so the comparison costs
    one pass over the same-size candidates rather than one over the journal.
    `list_segments` excludes `.partial` files, so a cutover that is still writing
    can never be reused (#496 S5 §3). A segment whose length cannot be read is
    reported with a `None` length rather than dropped, which refuses reuse
    instead of promoting an older segment to canonically newest.
    """
    journal_dir = _cctally_core.JOURNAL_DIR
    if not journal_dir.exists():
        return None
    existing = []
    for name in list_segments():
        if not name.startswith(_lib_journal.BOOTSTRAP_PREFIX):
            continue
        path = journal_dir / name
        try:
            size = os.path.getsize(path)
        except OSError:
            # Report it anyway. Dropping the entry would let an OLDER match
            # look canonically newest, which is the reuse this scan refuses.
            existing.append((name, None, None))
            continue
        if size != candidate_size:
            existing.append((name, size, None))
            continue
        digest = hashlib.sha256()
        with _open_segment_for_read(path) as handle:
            while True:
                chunk = handle.read(_SEGMENT_READ_CHUNK)
                if not chunk:
                    break
                digest.update(chunk)
        existing.append((name, size, digest.hexdigest()))
    name = _lib_journal.reusable_bootstrap_name(
        candidate_digest, candidate_size, existing)
    return None if name is None else (name, candidate_size)


def _fsync_published_segment(seg_name: str) -> None:
    """Make an already-renamed segment and its directory entry durable.

    `_write_bootstrap_segment` establishes this for a segment it writes itself.
    A reused segment was published by a different attempt, which may have
    crashed anywhere in that sequence, so the reuse path repeats the file and
    directory fsyncs before anything durable is allowed to name the file.
    """
    journal_dir = _cctally_core.JOURNAL_DIR
    fd = os.open(str(journal_dir / seg_name), os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    _fsync_dir(journal_dir)


def _write_bootstrap_segment(seg_name: str, blob: bytes) -> int:
    """Materialize the bootstrap segment atomically (spec §8 rename-then-stamp):
    write the verified blob to a `.partial` sibling, fsync file + dir, then
    `os.replace` into `seg_name`. Returns the final byte size."""
    journal_dir = _cctally_core.JOURNAL_DIR
    dir_created = not journal_dir.exists()
    journal_dir.mkdir(parents=True, exist_ok=True)
    if dir_created:
        try:
            os.chmod(journal_dir, 0o700)
        except OSError:
            pass
    partial = journal_dir / (seg_name + ".partial")
    fd = os.open(str(partial), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        _write_all(fd, blob)
        os.fsync(fd)
    finally:
        os.close(fd)
    _fsync_dir(journal_dir)
    seg_path = journal_dir / seg_name
    # #977 C2: the bootstrap carries Codex quota observations
    # (`_export_quota_obs`) without appending their natural keys, so the
    # quota index stops being valid in the same leaf-lock hold that publishes
    # it: the sidecar is removed (durably) before the rename, and the next load
    # rebuilds from the journal instead of trusting an index that misses them.
    lock_fd = _acquire_leaf_lock()
    try:
        try:
            os.unlink(journal_dir / _QUOTA_DEDUP_META_NAME)
            _fsync_dir(journal_dir)
        except FileNotFoundError:
            pass
        _reset_quota_dedup_state(None)
        os.replace(str(partial), str(seg_path))
        _fsync_dir(journal_dir)
    finally:
        _release_leaf_lock(lock_fd)
    if dir_created:
        _fsync_dir(journal_dir.parent)
    return os.path.getsize(seg_path)


def run_cutover(conn, *, now_utc: dt.datetime | None = None) -> "str | None":
    """Export a legacy stats.db to a bootstrap journal segment and stamp the
    epoch (spec §8). `conn` is an open stats.db at head 13 with the full schema
    (journal_id columns + journal_cursor) already applied by `open_db`.

    ONE `BEGIN IMMEDIATE`: read+export every journal-covered row (§5.3
    re-classification), write the bootstrap segment (rename-then-stamp), stamp
    `journal_id` on every exported row, advance the cursor past the bootstrap,
    and stamp `user_version = STATS_INDEX_EPOCH`, then commit. A crash before the
    commit rolls the whole thing back (the legacy DB stays fully usable); the
    next open retries idempotently (stable bootstrap ids). A truly empty install
    (nothing to export) just stamps the epoch — no bootstrap file. Returns the
    bootstrap segment basename, or None when nothing was exported.

    A crash between the `os.replace` and the commit leaves a published segment
    the rolled-back transaction never referenced. The retry re-exports the same
    rows byte for byte, so it reuses that orphan rather than publishing a twin
    (#496 S5 §3) — the retry is now idempotent on disk, not only on fold. When
    the retry's export genuinely differs, no digest matches and a new segment is
    minted after every published bootstrap, including after a backward clock
    step (#509)."""
    # #787 spec 5.1: owner entry, guarded in its own frame.
    _cctally_core.require_capability("STARTUP", entry="run_cutover")
    if now_utc is None:
        now_utc = dt.datetime.now(dt.timezone.utc)
    epoch = _cctally_core.STATS_INDEX_EPOCH

    conn.execute("BEGIN IMMEDIATE")
    try:
        lines = []
        stamp = []  # (table, rowid)
        for spec in _CUTOVER_SPECS:
            for rec, rowid in _export_stats_table(conn, spec):
                lines.append(rec)
                if spec.stamp:
                    stamp.append((spec.table, rowid))
        lines.extend(_export_quota_obs())

        if not lines:
            # Fresh/empty install — no history to journal; just stamp the epoch.
            conn.execute(f"PRAGMA user_version = {epoch}")
            conn.commit()
            return None

        blob = _encode_bootstrap_lines(lines)
        reuse = _reusable_bootstrap(
            hashlib.sha256(blob).hexdigest(), len(blob))
        if reuse is None:
            seg_name = _cutover_segment_name(
                now_utc, existing=list_segments())
            seg_size = _write_bootstrap_segment(seg_name, blob)
        else:
            seg_name, seg_size = reuse
            # The adopted segment was renamed by ANOTHER attempt, whose rename
            # may still be only in the page cache. The cursor stamped below is
            # made durable by SQLite's own commit fsync, so without this the
            # index could name a bootstrap that a power loss then leaves absent.
            _fsync_published_segment(seg_name)

        for table, rowid in stamp:
            conn.execute(
                f"UPDATE {table} SET journal_id = ? WHERE id = ?",
                (_lib_journal.bootstrap_id(table, rowid), rowid))
        _write_cursor(conn, seg_name, seg_size)
        conn.execute(f"PRAGMA user_version = {epoch}")
        conn.commit()
        return seg_name
    except BaseException:
        try:
            conn.rollback()
        except Exception:
            pass
        raise


# ==========================================================================
# Account epoch-transition coordinator (#341, spec §2)
# ==========================================================================
#
# The epoch-transition coordinator was introduced when 1000 -> 1001 added the
# account dimension. Later disposable-index epoch bumps reuse it idempotently:
# `resolve_stats_epoch_mismatch` runs this coordinator BEFORE the rebuild, in
# exact order (spec §2, review finding 1):
#   (1) resolve the cutover identity WITHOUT opening stats.db — a stable-read of
#       ~/.claude.json; stably-absent / torn -> `unattributed` (never a guess);
#   (2) atomically check/append the canonical cutover op (stable semantic id
#       `accounts-cutover-v1`, timestamp-independent, so a retry cannot duplicate
#       it and replay is deterministic forever);
#   (3) only THEN capture the journal HW and rebuild — so the op is always inside
#       the rebuild's input and the legacy classifier can consume its recorded
#       Claude account.
# The cache backfill migration (Task 2) consumes the SAME op value; it never
# re-reads auth. The coordinator opens no stats.db until the rebuild's own
# scratch, so no ordering circularity exists.

CUTOVER_OP_ID = "accounts-cutover-v1"      # stable semantic id (timestamp-free)
_CUTOVER_OP_KIND = "accounts_cutover"
_CUTOVER_OP_SRC = "accounts-cutover"


def _resolve_claude_cutover_identity(claude_json_path=None) -> str:
    """Resolve the single legacy Claude account_key from ~/.claude.json without
    opening stats.db (spec §2 step 1). Identified -> account_key; stably-absent
    (missing file / no oauthAccount) or torn (unparseable mid-write) ->
    ``unattributed`` (the op is always appended with whatever was resolvable, so
    replay is deterministic forever after)."""
    path = str(claude_json_path) if claude_json_path is not None \
        else str(_cctally_core.CLAUDE_JSON_PATH)

    def _reader(data: bytes):
        try:
            obj = json.loads(data)
        except (ValueError, TypeError):
            raise _lib_accounts.TornRead()
        if not isinstance(obj, dict):
            raise _lib_accounts.TornRead()
        return _lib_accounts.claude_natural_id(obj.get("oauthAccount"))

    result = _lib_accounts.stable_read_identity(path, _reader)
    if result.status == "identified":
        return _lib_accounts.account_key("claude", result.value)
    return _lib_accounts.UNATTRIBUTED


def find_accounts_cutover_op():
    """Scan the journal for the canonical cutover op; return its recorded
    ``claude_legacy_account`` (spec §2 payload), or None when it has not been
    appended yet. Cheap enough for the one-time transition + the retry check.

    Streams rather than materializing (#496 S4): the previous form built each
    segment's whole line list before its first-match return, so the early exit
    could not stop reading inside the containing segment. The None-on-absence
    contract is UNCHANGED — the cache and conversations migrations depend on it
    to defer their backfill. An unreadable journal is not absence: it raises
    `OSError` (fix round K11, K9K10-R9), which those migrations translate into
    a transient deferral.
    """
    for seg in list_segments():
        seg_path = _cctally_core.JOURNAL_DIR / seg
        try:
            size = os.path.getsize(seg_path)
        except FileNotFoundError:
            # Removed since the listing: the one supported removal deletes
            # an EMPTY segment, which holds no op.
            continue
        # Fix round K11 (K9K10-R9): any other stat failure raises. Skipping
        # the segment answered None although the op exists — a duplicate
        # append, or an `unattributed` fallback during a rebuild.
        for _name, _off, raw in _iter_segment_lines(seg_path, 0, size):
            rec = _lib_journal.decode_line(raw)
            if rec is not None and rec.get("id") == CUTOVER_OP_ID:
                # #825/#832: an op an excluded writer appended after the
                # account-bound boundary is not the cutover's truth.
                if not _is_admitted(rec, _name, _off,
                                    find_account_bound_cutover(publish=False)):
                    continue
                return _cutover_value_of(rec)
    return None


def append_accounts_cutover_op(claude_legacy_account: str, *, at=None) -> str:
    """Check-and-append the canonical cutover op (spec §2 step 2). Idempotent on
    the stable semantic id: if the op is already present, return its recorded
    value unchanged (a retry appends nothing). The real transition holds the
    maintenance lock, which serialises concurrent transitions; the stable id +
    identical payload make any residual race converge."""
    existing = find_accounts_cutover_op()
    if existing is not None:
        return existing
    rec = _lib_journal.make_op(
        at=(at or _now_iso()), src=_CUTOVER_OP_SRC,
        payload={"kind": _CUTOVER_OP_KIND,
                 "claude_legacy_account": claude_legacy_account})
    rec["id"] = CUTOVER_OP_ID   # override the content id with the stable token
    append_record(rec)
    return claude_legacy_account


def resolve_cutover_claude_account() -> str:
    """The single legacy Claude account the cutover op recorded, for the legacy
    classifier + cache backfill. Falls back to ``unattributed`` when no op is
    present (a fresh install with no legacy Claude history)."""
    value = find_accounts_cutover_op()
    return value if value is not None else _lib_accounts.UNATTRIBUTED


# --------------------------------------------------------------------------
# #825/#832 account-bound cutover and the journal-anchored legacy spool
# baseline (spec sections 5.5 and 7)
# --------------------------------------------------------------------------
#
# One immutable `account_bound_cutover` op fences the one journal: records
# after its historical boundary are admitted only when they carry the current
# writer generation (or are proven Codex-only). The op is established ONCE,
# under `journal.lock`, by the first current mutating producer:
#
#   (1) locate an existing op, through the verified coordinate cache;
#   (2) scan a pinned prefix of every segment outside the lock;
#   (3) under `journal.lock`, rescan the suffix written since the pinned
#       prefix. An op found now means this producer lost the race: it installs
#       NOTHING and returns the winner's boundary. Otherwise capture the legacy
#       spool baseline and the frozen complete-line extents, repair a torn
#       final line and append the op, whose payload records the baseline
#       digest;
#   (4) fsync the segment (and a newly created directory entry), then, still
#       under the lock, install the baseline file atomically;
#   (5) only afterwards publish the coordinate cache, which accelerates lookup
#       and never confers authority.
#
# The baseline file is accepted only when its digest equals the digest the
# LATEST anchoring op (the cutover op, or a later `legacy_spool_activity` op)
# recorded in journal order. Anything else — a missing, unreadable or
# differently-digested file — is unavailable, which the reducer journals as a
# `baseline-unavailable` trigger before installing a fresh baseline under its
# own anchoring op. Nothing here ever reads a legacy value as authority.

_ACCOUNT_BOUND_CUTOVER_SRC = "account-bound-cutover"
_LEGACY_SPOOL_ACTIVITY_SRC = "account-bound-reducer"
_LEGACY_SPOOL_ACTIVITY_REASONS = (
    "changed", "baseline-unavailable",
    _lib_account_protocol.INVENTORY_COMPLETE_REASON)
#: Spec revision 5 (section 7): the reason of the uncertainty op an
#: incomplete inventory appends — no digest, no baseline advance.
_INVENTORY_INCOMPLETE = _lib_account_protocol.INVENTORY_INCOMPLETE_REASON
#: Fix round J (review cycle 3 825-832-CD3-J02, Codex fix-round-4 Q5):
#: schema 2 caches carry the precedence evidence of the cutover they name and
#: absence prefixes that were actually traversed. A schema-1 cache could have
#: been written by the faulty recheck rule (pointing at a duplicate cutover,
#: or recording an absence prefix recomputed from later file contents), so it
#: is never trusted: readers reconstruct from the journal.
_ACCOUNT_BOUND_CACHE_SCHEMA = 2
#: A cutover/anchor line is a small op; a coordinate read never needs more.
_ANCHOR_LINE_READ_LIMIT = 1 << 16

#: Test seam: called with a step name at each durability boundary of the
#: establishment ("after-scan", "after-baseline-capture", "after-append",
#: "after-fsync", "after-baseline-install") and of the activity append
#: ("activity-after-append", "activity-after-fsync"). Production leaves None.
_ACCOUNT_BOUND_CUTOVER_SEAM = None


class AccountBoundCutoverDeferred(JournalError):
    """The store still awaits its one-time journal cutover (stats.db at a
    legacy `user_version`). Establishing the account-bound boundary first would
    freeze an empty journal and exclude the bootstrap export that cutover is
    about to write, so establishment waits for it."""


class AccountBoundCutoverUnavailable(JournalError, OSError):
    """A cutover lookup could not read every byte it needed (review cycle 7
    825-832-CD3-J02): a journal segment, or its listing entry, could not be
    stat'ed or read. Absence is then unproven, so the lookup answers neither
    a boundary nor "no cutover": establishment appends nothing and installs
    no baseline, and an admission consumer aborts rather than admit every
    record against a missing boundary. Transient by nature; the caller
    retries on a later event. An `OSError`, so every caller that already
    treats an I/O failure as "not now" (the statusline's same-second order
    lookup answers unknown order) keeps doing so.

    Only genuine absence — a segment removed after it was listed — is not
    this error: the one supported removal (`_remove_empty_future_segments`,
    under `journal.lock`) deletes an EMPTY restored future segment, which
    holds no op."""


class LegacySpoolInventoryIncomplete(JournalError, OSError):
    """The legacy statusline spool could not be fully inventoried (review
    cycle 7 825-832-CD7-J01): a path or directory entry could not be stat'ed,
    listed or read. Only genuine absence (the spool root absent, or a file
    that vanished between its listing and its read) is absent; anything
    else would let an omitted legacy candidate digest equal to the anchored
    baseline. An incomplete inventory is never a baseline and never a
    comparison.

    Spec revision 5 (section 7, operator decision on Codex design-fix-round-5
    Q4): it is an uncertainty trigger. Before the initial cutover the
    establishment records it in the cutover op itself; after it, the first
    failure of an episode appends one `inventory-incomplete` op
    (`record_legacy_spool_inventory_incomplete`). ``operation`` (``list``,
    ``stat`` or ``read``), ``path`` (absolute), ``rel`` (relative to the data
    directory) and ``error`` (the errno name) are the typed evidence."""

    def __init__(self, *args, operation="read", path=None, rel=None,
                 error=None):
        super().__init__(*args)
        self.operation = operation
        self.failed_path = None if path is None else str(path)
        self.rel = rel if rel is not None else (
            "" if path is None else _legacy_relative_name(path))
        self.error = error or errno.errorcode.get(
            self.errno or errno.EIO, "EIO")

    def evidence(self) -> dict:
        """The typed failure evidence an uncertainty record carries."""
        return _lib_account_protocol.inventory_failure_evidence(
            path=self.rel, operation=self.operation, error=self.error,
            message=str(self.strerror or ""))


class LegacySpoolUncertaintyNotDurable(LegacySpoolInventoryIncomplete):
    """The inventory was incomplete AND its `inventory-incomplete` op could
    not be made durable (spec revision 5, section 7 *Durability*). The pass
    defers under section 4.3 *Waiting heads* and publishes nothing; no
    episode is recorded, so a later rescan appends the op. An `OSError`
    (and a `LegacySpoolInventoryIncomplete`), so a caller that defers on
    either keeps doing so."""


def _account_bound_seam(step: str) -> None:
    seam = _ACCOUNT_BOUND_CUTOVER_SEAM
    if seam is not None:
        seam(step)


def _legacy_spool_paths(*, include_v1: bool = True,
                        include_v2: bool = True) -> list:
    """The previous releases' statusline coordination paths (spec section 7).

    #797/#823/#840 (spec 4.6 B4): the retired v1 account-bound root's
    coordination state — its ``accounts/`` tree and ``transport.last`` —
    joins the pre-#825 paths. The v1 root's own caches, baseline and
    diagnostics carry no accounting input and stay out, so an older process
    refreshing a diagnostic file raises no trigger. ``include_v1=False`` is
    the ORIGINAL inventory the cutover op and its anchors describe; the
    revision boundary records the expanded one, and every rescan after it
    compares the expanded inventory.

    #1019/#1014 (spec 4.7 C4): the retired v2 root's ``accounts/`` tree and
    ``transport.last`` join the same way. ``include_v2=False`` is the
    revision-2 inventory (what the revision-2 op and its anchors describe);
    the revision-3 boundary records the inventory with both, and every
    rescan after it compares that one. Nothing here ever writes or prunes
    under v2."""
    core = _cctally_core
    paths = [
        core.STATUSLINE_OBSERVE_MARKER_PATH,
        core.STATUSLINE_PERSIST_LOCK_PATH,
        core.STATUSLINE_CANDIDATE_DIR,
        core.STATUSLINE_SELECTED_PATH,
        core.STATUSLINE_TRANSPORT_MARKER_PATH,
        core.STATUSLINE_AUTHORITATIVE_7D_PATH,
        core.STATUSLINE_AUTHORITATIVE_5H_PATH,
    ]
    if include_v1:
        paths.extend([
            core.STATUSLINE_ACCOUNT_BOUND_V1_DIR / "accounts",
            core.STATUSLINE_ACCOUNT_BOUND_V1_DIR / "transport.last",
        ])
    if include_v2:
        paths.extend([
            core.STATUSLINE_ACCOUNT_BOUND_V2_DIR / "accounts",
            core.STATUSLINE_ACCOUNT_BOUND_V2_DIR / "transport.last",
        ])
    return paths


def _legacy_relative_name(path) -> str:
    path = pathlib.Path(path)
    try:
        return path.relative_to(_cctally_core.APP_DIR).as_posix()
    except ValueError:
        return path.name


def _legacy_inventory_incomplete(path, exc, operation):
    code = getattr(exc, "errno", None) or errno.EIO
    return LegacySpoolInventoryIncomplete(
        code, f"legacy statusline spool inventory is incomplete "
        f"({operation}: {exc})", str(path),
        operation=operation, path=path,
        error=errno.errorcode.get(code, "EIO"))


def _legacy_file_entry(path, rel: str):
    """One `(rel, size, mtime_ns, sha256)` entry, or None when the path is
    absent (it vanished since it was listed) or not a regular file.

    Review cycle 7 825-832-CD7-J01: only ENOENT is absence. Any other stat or
    read failure raises `LegacySpoolInventoryIncomplete`, because an entry
    silently dropped would let the inventory digest equal to a baseline that
    never saw it."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise _legacy_inventory_incomplete(path, exc, "stat") from exc
    if stat.S_ISDIR(st.st_mode):
        # A directory where the walk listed a file: its own type check
        # failed, so its contents were never inventoried.
        raise _legacy_inventory_incomplete(
            path, OSError(errno.EIO, "a directory was listed as a file"),
            "list")
    if not stat.S_ISREG(st.st_mode):
        return None
    try:
        with open(path, "rb") as fh:
            data = fh.read()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise _legacy_inventory_incomplete(path, exc, "read") from exc
    return (rel, len(data), int(st.st_mtime_ns),
            _lib_legacy_spool.content_digest(data))


def capture_legacy_spool_state(*, include_v1: bool = True,
                               include_v2: bool = True):
    """Observe the legacy statusline spool. Content is read only to digest it;
    it is never accounting input. ``include_v1`` and ``include_v2`` as in
    `_legacy_spool_paths`.

    Complete or raising (review cycle 7 825-832-CD7-J01): a spool path that
    is absent, or an entry that vanished since its directory was listed, is
    absent; every other stat, listing or read failure raises
    `LegacySpoolInventoryIncomplete`. A directory the walk cannot list is
    such a failure (``onerror``), except the walk root vanishing after its
    own `lstat`. An error the walk hands over without a filename names the
    walked root (fix round K12, K11R-13), never an empty path."""
    entries = []
    walking = [None]

    def unlistable(exc):
        if isinstance(exc, FileNotFoundError):
            return
        raise _legacy_inventory_incomplete(
            getattr(exc, "filename", None) or walking[0], exc, "list") from exc

    for path in _legacy_spool_paths(include_v1=include_v1,
                                    include_v2=include_v2):
        path = pathlib.Path(path)
        walking[0] = path
        try:
            is_dir = stat.S_ISDIR(os.lstat(path).st_mode)
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise _legacy_inventory_incomplete(path, exc, "stat") from exc
        if not is_dir:
            entry = _legacy_file_entry(path, _legacy_relative_name(path))
            if entry is not None:
                entries.append(entry)
            continue
        for root, dirs, files in os.walk(path, onerror=unlistable,
                                         followlinks=False):
            dirs.sort()
            for name in sorted(files):
                child = pathlib.Path(root) / name
                entry = _legacy_file_entry(child, _legacy_relative_name(child))
                if entry is not None:
                    entries.append(entry)
    return _lib_legacy_spool.make_state(entries)


def _decode_anchor_record(raw: bytes):
    """A stamped cutover or legacy-spool-activity op decoded from ``raw``, or
    None. An unstamped copy is excluded input and never an anchor."""
    return _anchor_record(_lib_journal.decode_line(raw))


def _anchor_record(rec):
    """``rec`` when it is a stamped cutover, revision, revision-3 or
    legacy-spool-activity op, else None. Position-free: after the revision
    boundary a reader also requires ``wpr == 2``, and after the revision-3
    boundary ``wpx == 3`` (`_post_revision_without_revision`)."""
    if (not isinstance(rec, dict) or rec.get("t") != "op"
            or not _lib_account_protocol.is_stamped(rec)):
        return None
    payload = rec.get("payload")
    if not isinstance(payload, dict):
        return None
    kind = payload.get("kind")
    if kind == _lib_account_protocol.REVISION_OP_KIND:
        return _revision_record(rec)
    if kind == _lib_account_protocol.REVISION3_OP_KIND:
        return _revision3_record(rec)
    if kind == _lib_account_protocol.CUTOVER_OP_KIND:
        if rec.get("id") != _lib_account_protocol.CUTOVER_OP_ID:
            return None
        try:
            _lib_account_protocol.boundary_from_op(rec)
        except ValueError:
            return None
        return rec
    if kind == _lib_account_protocol.LEGACY_SPOOL_ACTIVITY_KIND:
        digest = payload.get("digest")
        if not isinstance(digest, str) or not digest.startswith("sha256:"):
            return None
        return rec
    return None


def _inventory_uncertainty_record(rec):
    """``rec`` when it records legacy spool inventory uncertainty (spec
    revision 5): a stamped `legacy_spool_activity` op with reason
    `inventory-incomplete` and typed evidence, or a stamped cutover op that
    recorded its inventory as incomplete. Else None."""
    if (not isinstance(rec, dict) or rec.get("t") != "op"
            or not _lib_account_protocol.is_stamped(rec)):
        return None
    payload = rec.get("payload")
    if not isinstance(payload, dict):
        return None
    kind = payload.get("kind")
    if kind == _lib_account_protocol.LEGACY_SPOOL_ACTIVITY_KIND:
        if (payload.get("reason") == _INVENTORY_INCOMPLETE
                and _lib_account_protocol.is_inventory_failure(
                    payload.get("failure"))):
            return rec
        return None
    anchor = _anchor_record(rec)
    if (anchor is not None
            and kind in (_lib_account_protocol.CUTOVER_OP_KIND,
                         _lib_account_protocol.REVISION_OP_KIND,
                         _lib_account_protocol.REVISION3_OP_KIND)
            and payload.get("legacySpoolInventoryFailure") is not None):
        return rec
    return None


def _cutover_uncertainty(found):
    """The coordinate of ``found`` (a located cutover) when the cutover
    recorded inventory uncertainty, else None."""
    if found is None or _inventory_uncertainty_record(found[2]) is None:
        return None
    return (found[0], found[1])


def _anchor_digest(rec) -> str:
    payload = rec["payload"]
    if payload["kind"] in (_lib_account_protocol.CUTOVER_OP_KIND,
                           _lib_account_protocol.REVISION_OP_KIND,
                           _lib_account_protocol.REVISION3_OP_KIND):
        return payload["legacySpoolBaselineDigest"]
    return payload["digest"]


def _post_revision_without_revision(rec, segment, offset, revision,
                                    revision3=None) -> bool:
    """Whether ``rec`` at ``(segment, offset)`` lies after the revision-2
    boundary without carrying ``wpr == 2`` (spec 4.6 B3): such a record is
    excluded input, so an older process's anchoring or uncertainty op there
    never advances or opens anything ("old post-boundary anchoring ops never
    advance the revision-2 baseline").

    #1019/#1014 (spec 4.7 C3): likewise after the revision-3 boundary
    (``revision3``) for a record without ``wpx == 3`` — 1.116.1's anchoring
    ops there never advance the revision-3 baseline."""
    if revision is None:
        return False
    point = _lib_account_protocol.Coordinate(segment, offset)
    if _lib_account_protocol.is_historical(point, revision):
        return False
    if not _lib_account_protocol.has_current_revision(rec):
        return True
    if revision3 is None or _lib_account_protocol.is_historical(
            point, revision3):
        return False
    return not _lib_account_protocol.has_successor_revision(rec)


def _read_line_at(segment: str, offset: int):
    """The raw complete line starting at ``(segment, offset)``, or None."""
    if not isinstance(segment, str) or type(offset) is not int or offset < 0:
        return None
    try:
        listed = list_segments()
    except OSError:
        # The cache only accelerates; the lookup's own scan then fails
        # closed on the same listing.
        return None
    if "/" in segment or segment not in listed:
        return None
    try:
        with open(_cctally_core.JOURNAL_DIR / segment, "rb") as fh:
            fh.seek(offset)
            chunk = fh.read(_ANCHOR_LINE_READ_LIMIT)
    except OSError:
        return None
    end = chunk.find(b"\n")
    if end < 0:
        return None
    return chunk[:end]


_CUTOVER_ID_BYTES = _lib_account_protocol.CUTOVER_OP_ID.encode("ascii")
_REVISION_ID_BYTES = _lib_account_protocol.REVISION_OP_ID.encode("ascii")
_REVISION3_ID_BYTES = _lib_account_protocol.REVISION3_OP_ID.encode("ascii")
_ANCHOR_KIND_BYTES = (
    _lib_account_protocol.CUTOVER_OP_KIND.encode("ascii"),
    _lib_account_protocol.LEGACY_SPOOL_ACTIVITY_KIND.encode("ascii"),
    _lib_account_protocol.REVISION_OP_KIND.encode("ascii"),
    _lib_account_protocol.REVISION3_OP_KIND.encode("ascii"),
    # #948 spec 6.3: an inventory-episode completion closes the episode it
    # names in the journal, so the inventory pass reads the episode closed.
    _lib_account_protocol.INVENTORY_COMPLETION_OP_KIND.encode("ascii"),
)


def _inventory_completion_episode(rec) -> "tuple[str, int] | None":
    """The episode coordinate a current-stamped
    `legacy_spool_inventory_completion` op names, else None."""
    if (not isinstance(rec, dict) or rec.get("t") != "op"
            or not _lib_account_protocol.is_stamped(rec)):
        return None
    payload = rec.get("payload")
    if (not isinstance(payload, dict) or payload.get("kind")
            != _lib_account_protocol.INVENTORY_COMPLETION_OP_KIND):
        return None
    episode = payload.get("episode")
    if (isinstance(episode, dict) and isinstance(episode.get("segment"), str)
            and type(episode.get("offset")) is int):
        return (episode["segment"], episode["offset"])
    return None


def _cutover_lookup_incomplete(segment, exc):
    return AccountBoundCutoverUnavailable(
        getattr(exc, "errno", None) or errno.EIO,
        f"account-bound cutover lookup could not read journal segment "
        f"{segment} ({exc}); absence is unproven",
        str(segment))


def _segment_sizes() -> dict:
    """``{segment: size}`` of every listed segment. A segment removed since
    the listing is absent (the only supported removal deletes an empty
    segment); any other stat failure raises `AccountBoundCutoverUnavailable`
    rather than omit the segment from the ranges a lookup scans (review
    cycle 7 825-832-CD3-J02)."""
    sizes = {}
    for seg in _lookup_segments():
        try:
            sizes[seg] = os.path.getsize(_cctally_core.JOURNAL_DIR / seg)
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise _cutover_lookup_incomplete(seg, exc) from exc
    return sizes


def _lookup_segments() -> list:
    """`list_segments` for a cutover lookup: a listing failure is an
    incomplete lookup, never an empty journal."""
    try:
        return list_segments()
    except OSError as exc:
        if isinstance(exc, AccountBoundCutoverUnavailable):
            raise
        raise _cutover_lookup_incomplete(
            _cctally_core.JOURNAL_DIR, exc) from exc


def _scan_for_cutover(ranges):
    """First stamped cutover op in canonical order over ``ranges``
    (``{segment: (lo, hi)}``); returns ``(segment, offset, record)`` or None.
    A cheap byte prefilter keeps the one-time whole-journal scan from decoding
    every line."""
    return _scan_for_cutover_traversed(ranges)[0]


def _scan_for_cutover_traversed(ranges):
    """`_scan_for_cutover` plus the traversal evidence: ``(found,
    traversed)``, where ``traversed`` maps every segment of ``ranges`` the
    scan reached to the end of the last complete line it actually read from
    that segment (its ``lo`` when it read none).

    Fix round J (review cycle 3 825-832-CD3-J02, Codex fix-round-4 Q5): the
    endpoint is where this traversal stopped — never the range's raw ``hi``
    (a torn suffix past the last newline was never read) and never one
    recomputed later from file contents, which a concurrent torn-tail repair
    and append may already have replaced. A segment whose read failed keeps
    the point the traversal had reached. Segments after the one holding the
    found op are not traversed and are absent from the map.

    Review cycle 7 825-832-CD3-J02: a segment that could not be read is NOT
    skipped. Returning None after skipping it proved nothing, and a caller
    took it as absence (a second cutover; a rebuild that admitted every
    post-cutover legacy record). A read failure raises
    `AccountBoundCutoverUnavailable`; only a segment removed since it was
    listed (ENOENT: the one supported removal deletes an empty segment) is
    absent."""
    traversed = {}
    for seg in sorted(ranges, key=_lib_journal.segment_sort_key):
        lo, hi = ranges[seg]
        traversed[seg] = lo
        if hi <= lo:
            continue
        seg_path = _cctally_core.JOURNAL_DIR / seg
        try:
            for _name, off, raw in _iter_segment_lines(seg_path, lo, hi):
                if _CUTOVER_ID_BYTES in raw:
                    rec = _decode_anchor_record(raw)
                    if rec is not None and rec["payload"]["kind"] == (
                            _lib_account_protocol.CUTOVER_OP_KIND):
                        traversed[seg] = off
                        return (seg, off, rec), traversed
                traversed[seg] = off + len(raw) + 1
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise _cutover_lookup_incomplete(seg, exc) from exc
    return None, traversed


def _read_account_bound_cache():
    try:
        doc = json.loads(
            _cctally_core.ACCOUNT_BOUND_CUTOVER_CACHE_PATH.read_bytes())
    except (OSError, ValueError):
        return None
    if not isinstance(doc, dict) or doc.get("schemaVersion") != (
            _ACCOUNT_BOUND_CACHE_SCHEMA):
        return None
    return doc


def _cached_coordinate(doc, key):
    if doc is None:
        return None
    value = doc.get(key)
    if not isinstance(value, dict):
        return None
    seg, off = value.get("segment"), value.get("offset")
    if not isinstance(seg, str) or type(off) is not int:
        return None
    return value


def _verified_cutover_from_cache(doc):
    """``(segment, offset, record)`` when the cache establishes that its
    cutover coordinate holds the FIRST stamped cutover op of the journal,
    else None (the caller reconstructs from the journal). A corrupt, stale or
    untrusted cache is ignored.

    Fix round J (review cycle 3 825-832-CD3-J02, Codex fix-round-4 Q5): a
    valid cutover-shaped line is not enough, because a duplicate written by
    the faulty recheck rule is one. The cache must establish

    * the coordinate: a complete line there holds the stamped cutover op
      under its stable id;
    * the boundary payload: the op records exactly that coordinate as the
      place it was appended;
    * the anchored baseline digest: the digest the cache recorded is the
      one the op records;
    * precedence: its absence evidence covers every complete line before the
      coordinate in canonical order, any bytes it does not cover are scanned
      now and hold no cutover op.

    So a cached reader chooses exactly the boundary an uncached scan does."""
    coord = _cached_coordinate(doc, "cutover")
    if coord is None:
        return None
    segment, offset = coord["segment"], coord["offset"]
    raw = _read_line_at(segment, offset)
    if raw is None:
        return None
    rec = _decode_anchor_record(raw)
    if rec is None or rec["payload"]["kind"] != (
            _lib_account_protocol.CUTOVER_OP_KIND):
        return None
    try:
        boundary = _lib_account_protocol.boundary_from_op(rec)
    except ValueError:
        return None
    if (boundary.segment, boundary.end_offset) != (segment, offset):
        return None
    if coord.get("digest") != boundary.legacy_spool_baseline_digest:
        return None
    if not _cutover_precedence_established(
            segment, offset, coord.get("absentBefore")):
        return None
    return (segment, offset, rec)


def _cutover_precedence_established(segment, offset, evidence) -> bool:
    """Whether no cutover op precedes ``(segment, offset)`` in canonical
    order, from the cache's absence ``evidence`` (``{segment: complete-line
    offset}``, the bytes a traversal proved hold none) plus a scan of the
    bytes it does not cover. Fails closed on malformed evidence, a segment
    that shrank below it, or an unreadable segment.

    Fix round J2: an uncovered segment that a current versioned summary
    proves Codex-quota-only (`_summary_proves_no_cutover`) holds no cutover
    op and is not read — the same proof that lets the rebuild elide it past
    the frozen extents. Scanning it here re-read, on every cached lookup
    (the rebuild's admission boundary and the statusline reducer's alike),
    the segment elision exists to skip. Bytes no such summary covers are
    still scanned."""
    if not isinstance(evidence, dict):
        return False
    for seg, off in evidence.items():
        if not isinstance(seg, str) or type(off) is not int or off < 0:
            return False
    if evidence.get(segment) != offset:
        return False
    floor = _lib_journal.segment_sort_key(segment)
    gaps = {}
    summaries = None
    try:
        listed = list_segments()
    except OSError:
        return False
    for seg in listed:
        if _lib_journal.segment_sort_key(seg) >= floor:
            continue
        try:
            st = os.stat(_cctally_core.JOURNAL_DIR / seg)
        except OSError:
            return False
        size = st.st_size
        lo = evidence.get(seg, 0)
        if lo > size:
            return False
        if size > lo:
            if summaries is None:
                summaries = read_segment_summaries()
            if _summary_proves_no_cutover(summaries.get(seg), st):
                continue
            gaps[seg] = (lo, size)
    for seg, off in evidence.items():
        if seg == segment or seg in gaps:
            continue
        if _lib_journal.segment_sort_key(seg) >= floor:
            return False
        try:
            if os.path.getsize(_cctally_core.JOURNAL_DIR / seg) < off:
                return False
        except OSError:
            return False
    # Bytes the evidence does not cover (an earlier segment that grew after
    # the evidence was taken): scanned now, and any read failure proves
    # nothing.
    for seg in sorted(gaps, key=_lib_journal.segment_sort_key):
        lo, hi = gaps[seg]
        try:
            for _name, _off, raw in _iter_segment_lines(
                    _cctally_core.JOURNAL_DIR / seg, lo, hi):
                if _CUTOVER_ID_BYTES not in raw:
                    continue
                rec = _decode_anchor_record(raw)
                if rec is not None and rec["payload"]["kind"] == (
                        _lib_account_protocol.CUTOVER_OP_KIND):
                    return False
        except OSError:
            return False
    return True


def _summary_proves_no_cutover(summary, st) -> bool:
    """Whether sidecar ``summary`` proves the WHOLE current segment behind
    ``st`` holds no cutover op (fix round J2).

    The proof is the rebuild's post-boundary elision proof
    (`admission_permits_elision`): every decoded record a positively
    identified Codex quota observation, so no op, and no retained record at
    all. It binds only the exact file it was written from: the same
    ``(st_dev, st_ino)`` (any identity change refuses, where elision may
    settle a device-only change by content: refusing here costs one scan),
    and a summarized raw size that is both the segment's current size and its
    complete-line end, so not a byte of the segment — not a torn suffix, not a
    later append — is left unproven. Anything less is scanned."""
    if summary is None:
        return False
    return (bool(summary.quota_only) and bool(summary.codex_quota_only)
            and (int(summary.st_dev), int(summary.st_ino))
            == (st.st_dev, st.st_ino)
            and int(summary.summarized_size)
            == int(summary.complete_line_covered_offset)
            == st.st_size)


def _ensure_account_bound_dir() -> None:
    root = _cctally_core.STATUSLINE_ACCOUNT_BOUND_DIR
    if root.exists():
        return
    root.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(root, 0o700)
    except OSError:
        pass
    _fsync_dir(root.parent)


def _atomic_write_json(path, doc) -> None:
    """temp + fsync + os.replace + directory fsync."""
    path = pathlib.Path(path)
    _ensure_account_bound_dir()
    data = (json.dumps(doc, sort_keys=True, separators=(",", ":"))
            + "\n").encode("utf-8")
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        _write_all(fd, data)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, path)
    _fsync_dir(path.parent)


def _publish_account_bound_cache(cutover, anchor, scanned, *,
                                 absent_before=None, digest=None,
                                 uncertain=None) -> None:
    """Best-effort accelerator; a failure only costs the next lookup a scan.

    ``uncertain`` (spec revision 5) is the coordinate of the latest
    inventory-uncertainty record AFTER ``anchor`` and up to ``scanned`` (the
    cutover itself when it recorded uncertainty), or None. A later anchor
    supersedes it, so a scan resuming from ``scanned`` needs nothing else.

    ``absent_before`` is the cutover's precedence evidence (``{segment:
    offset}`` a traversal proved free of any cutover op, ending at the op's
    own coordinate) and ``digest`` the baseline digest the op records. When
    omitted, the evidence of a currently cached doc naming the same cutover is
    carried forward; with none, the doc names the cutover without evidence,
    which readers do not trust (they reconstruct and republish)."""
    entry = {"segment": cutover[0], "offset": cutover[1]}
    if absent_before is None:
        current = _cached_coordinate(_read_account_bound_cache(), "cutover")
        if (current is not None
                and (current["segment"], current["offset"])
                == tuple(cutover[:2])
                and isinstance(current.get("absentBefore"), dict)):
            absent_before = current["absentBefore"]
            if digest is None:
                digest = current.get("digest")
    if absent_before is not None:
        entry["absentBefore"] = dict(sorted(absent_before.items()))
    if digest is not None:
        entry["digest"] = digest
    doc = {
        "schemaVersion": _ACCOUNT_BOUND_CACHE_SCHEMA,
        "cutover": entry,
        "anchor": {"segment": anchor[0], "offset": anchor[1],
                   "digest": anchor[2]},
        "scanned": {"segment": scanned[0], "offset": scanned[1]},
        "uncertain": (None if uncertain is None else
                      {"segment": uncertain[0], "offset": uncertain[1]}),
    }
    try:
        _atomic_write_json(_cctally_core.ACCOUNT_BOUND_CUTOVER_CACHE_PATH, doc)
    except OSError:
        pass


def _publish_account_bound_absence(absent_through) -> None:
    """Record that no cutover op exists in the complete-line prefix
    ``absent_through`` (``{segment: offset}``, the endpoints a scan actually
    traversed — fix round J: never recomputed afterwards from file contents a
    concurrent repair and append may have replaced). Best-effort accelerator.

    Sound without verification of absence because the op is only ever appended
    AFTER such a snapshot (at the end of the canonically-last segment, past any
    torn tail the snapshot excluded), so the suffix scan a later lookup performs
    from these offsets always reaches it. A stale absence that overwrote a
    positive cache therefore costs one suffix scan, never a missed boundary."""
    doc = {
        "schemaVersion": _ACCOUNT_BOUND_CACHE_SCHEMA,
        "cutover": None,
        "absentThrough": dict(sorted(absent_through.items())),
    }
    try:
        _atomic_write_json(_cctally_core.ACCOUNT_BOUND_CUTOVER_CACHE_PATH, doc)
    except OSError:
        pass


def _cached_absence(doc, pinned):
    """The cached ``{segment: complete-line offset}`` absence prefix when it is
    usable against the ``pinned`` sizes, else None (scan everything)."""
    if doc is None or doc.get("cutover") is not None:
        return None
    absent = doc.get("absentThrough")
    if not isinstance(absent, dict):
        return None
    for seg, off in absent.items():
        if not isinstance(seg, str) or type(off) is not int or off < 0:
            return None
        if seg not in pinned or off > pinned[seg]:
            # A shrunken or vanished segment: the snapshot no longer describes
            # this journal.
            return None
    return absent


#: `_locate_account_bound_cutover_traversed` default: read the cache itself.
_CACHE_UNREAD = object()


def _locate_account_bound_cutover(pinned=None, *, publish=True):
    """``(segment, offset, record)`` of the cutover op, through the verified
    cache when present, else by one scan of the pinned journal prefix
    (``pinned``: the ``{segment: size}`` snapshot to scan, taken now when
    None) — only the suffix past a cached absence prefix; None when absent.
    ``publish`` refreshes the cache from a scan's result."""
    doc = _read_account_bound_cache()
    found = _verified_cutover_from_cache(doc)
    if found is not None:
        return found
    found, _traversed = _locate_account_bound_cutover_traversed(
        pinned, publish=publish, doc=doc)
    return found


def _locate_account_bound_cutover_traversed(pinned=None, *, publish=True,
                                            doc=_CACHE_UNREAD):
    """`_locate_account_bound_cutover` plus the scan's traversal endpoints
    (``{segment: complete-line end actually read}``; empty when the verified
    cache answered). A cached absence prefix counts as traversed: it is the
    traversal evidence of an earlier scan."""
    if doc is _CACHE_UNREAD:
        doc = _read_account_bound_cache()
        found = _verified_cutover_from_cache(doc)
        if found is not None:
            return found, {}
    if pinned is None:
        pinned = _segment_sizes()
    absent = _cached_absence(doc, pinned) or {}
    found, traversed = _scan_for_cutover_traversed({
        seg: (absent.get(seg, 0), size) for seg, size in pinned.items()})
    if not publish:
        return found, traversed
    if found is not None:
        digest = found[2]["payload"]["legacySpoolBaselineDigest"]
        try:
            # Fix round K13 (825-832-CD7-V01): a trusted cache entry is what
            # `ensure_account_bound_cutover` accepts without a scan, so it
            # names only a durable op. A reader still gets the visible
            # boundary; it just leaves the cache unpublished.
            _make_cutover_durable(found[0])
        except OSError:
            return found, traversed
        _publish_account_bound_cache(
            found[:2], (found[0], found[1], digest), found[:2],
            absent_before=_precedence_evidence(found, traversed),
            digest=digest, uncertain=_cutover_uncertainty(found))
    else:
        _publish_account_bound_absence(traversed)
    return found, traversed


def _precedence_evidence(found, traversed):
    """The absence evidence of ``found`` from the scan that found it: every
    segment sorting before the op's own, at the endpoint the scan traversed,
    plus the op's own segment up to the op."""
    floor = _lib_journal.segment_sort_key(found[0])
    evidence = {seg: off for seg, off in traversed.items()
                if _lib_journal.segment_sort_key(seg) < floor}
    evidence[found[0]] = found[1]
    return evidence


def _whole_prefix_admission_boundary():
    """The boundary for a whole-prefix reader that elides certified segments
    (the rebuild and the prefix matcher), without reading those segments.

    A segment whose sidecar summary certifies it quota-only at exactly its
    current identity and size holds no retained record, and the cutover op is a
    retained op, so the lookup may skip it — the same segments the elision
    planner then never opens. Everything else is scanned (only the suffix past
    a verified cache answer, when one exists).

    Review cycle 7 825-832-CD3-J02: a segment that cannot be listed, stat'ed
    or read raises `AccountBoundCutoverUnavailable`, so the rebuild and the
    completion abort before they publish instead of disabling admission."""
    found = _verified_cutover_from_cache(_read_account_bound_cache())
    if found is not None:
        return _attach_revision(
            _lib_account_protocol.boundary_from_op(found[2]))
    summaries = read_segment_summaries()
    ranges = {}
    for seg in _lookup_segments():
        try:
            st = os.stat(_cctally_core.JOURNAL_DIR / seg)
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise _cutover_lookup_incomplete(seg, exc) from exc
        summary = summaries.get(seg)
        if (summary is not None and summary.quota_only
                and int(summary.summarized_size) == st.st_size
                and (int(summary.st_dev), int(summary.st_ino))
                == (st.st_dev, st.st_ino)):
            continue
        ranges[seg] = (0, st.st_size)
    found = _scan_for_cutover(ranges)
    return (None if found is None
            else _attach_revision(
                _lib_account_protocol.boundary_from_op(found[2])))


def find_account_bound_cutover(*, publish=False):
    """The recorded `CutoverBoundary`, or None when no cutover exists yet.

    This is the boundary every admission consumer applies. It is a function
    of the journal alone: the cache only accelerates the lookup. ``publish``
    refreshes the cache from a scan; readers leave it False so a lookup never
    creates the account-bound directory as a side effect."""
    found = _locate_account_bound_cutover(publish=publish)
    if found is None:
        return None
    # #797/#823/#840 (spec 4.6 B3): the revision-2 boundary rides along.
    return _attach_revision(
        _lib_account_protocol.boundary_from_op(found[2]), publish=publish)


def _stats_journal_cutover_pending() -> bool:
    """Whether stats.db still awaits its one-time journal cutover (a legacy
    `user_version`). #1100: an epoch the lock-safe hint could not read is
    unknown, so absence of the cutover is unproven: it raises
    `AccountBoundCutoverUnavailable` (never `AccountBoundCutoverDeferred`,
    which means a KNOWN legacy index and lets a stamped append continue)."""
    import _cctally_store
    path = _cctally_core.DB_PATH
    if not pathlib.Path(path).exists():
        return False
    version = _cctally_store._stats_user_version_hint(path)
    if version is None:
        # One argument: `str()` is then exactly the existing refusal
        # sentence (no `[Errno N]` prefix) wherever a CLI prints it.
        raise AccountBoundCutoverUnavailable("stats.db could not be read")
    return 0 < version <= _cctally_core.LEGACY_STATS_HEAD


def _open_append_target(now_utc, explicit_now: bool):
    """Open the canonically-last segment for one append while the caller holds
    `journal.lock` (the same target resolution and validation as
    `append_record`). Returns ``(segment, path, created, fd)``; the caller
    repairs the torn tail, writes, fsyncs and closes, so each durability step
    stays separately injectable."""
    journal_dir = _cctally_core.JOURNAL_DIR
    seg_name = _lib_journal.segment_name(now_utc)
    if not explicit_now:
        seg_name = _lib_journal.segment_name(_utc_now())
        _validate_append_target(journal_dir, seg_name)
    seg_path = journal_dir / seg_name
    seg_created = not seg_path.exists()
    fd = os.open(str(seg_path), os.O_RDWR | os.O_APPEND | os.O_CREAT, 0o600)
    return seg_name, seg_path, seg_created, fd


def _journal_dir_for_append():
    journal_dir = _cctally_core.JOURNAL_DIR
    dir_created = not journal_dir.exists()
    journal_dir.mkdir(parents=True, exist_ok=True)
    if dir_created:
        try:
            os.chmod(journal_dir, 0o700)
        except OSError:
            pass
    return journal_dir, dir_created


def _make_cutover_durable(segment) -> None:
    """Make a VISIBLE cutover op durable before it counts as an established
    boundary (fix round K13, review cycle 7 825-832-CD7-V01; spec 5.5 step
    4, section 7 *Durability*, C6): fsync its segment, the journal directory
    entry naming that segment, and the data directory entry naming the
    journal directory.

    A complete cutover line is readable as soon as its write reaches the
    page cache, and its producer's own fsync can still fail after that. A
    later producer that found the line and reported it established — and
    then appended only to a later month's segment, fsyncing that one — let a
    host crash keep the later legacy writes and lose the boundary, so a
    re-established boundary admitted them as historical input. We do not
    know which entries the failed producer created, so all three are made
    durable. Raises `OSError` when any cannot be: the caller defers, exactly
    as the establishing producer's own fsync failure does."""
    journal_dir = _cctally_core.JOURNAL_DIR
    seg_fd = os.open(str(journal_dir / segment), os.O_RDONLY)
    try:
        os.fsync(seg_fd)
    finally:
        os.close(seg_fd)
    _fsync_dir(journal_dir)
    _fsync_dir(journal_dir.parent)


def ensure_account_bound_cutover(*, now_utc=None):
    """Return the account-bound cutover boundary, establishing it if absent
    (spec 5.5). Never establishes a second boundary; a producer that loses the
    locked race installs nothing. Raises `AccountBoundCutoverDeferred` while
    the one-time journal cutover is still pending.

    #797/#823/#840 (spec 4.6 B2): every caller is an authoritative producer
    — the append chokepoint (ingest emission, refresh, manual recording, the
    dashboard), maintenance planning, recovery and the statusline's detached
    child, never render — so this also establishes the revision-2 boundary
    right after the original cutover, and the returned boundary carries it.
    On a fresh install the revision op follows the cutover op immediately.

    #1019/#1014 (spec 4.7 C2): and the revision-3 boundary right after the
    revision-2 one, so a fresh install appends cutover, revision 2 and
    revision 3 in that order, and a store 1.116.1 left gets revision 3 from
    its first authoritative producer, before anything that producer
    journals."""
    boundary = _ensure_original_cutover(now_utc=now_utc)
    boundary = _establish_account_bound_revision(boundary, now_utc=now_utc)
    return _establish_account_bound_revision3(boundary, now_utc=now_utc)


def establish_revision_before_decision(*, scan: bool = False) -> None:
    """Establish the revision-2 boundary before an authoritative decision
    that does not itself append (#797/#823/#840 spec 4.6 B2): an ingest or
    rebuild interpreting a store whose original cutover exists but whose
    revision op does not yet. A store without the original cutover is left
    exactly as #825 leaves it: its first stamped append establishes both.

    By default (the ingest tick) the original cutover is looked up WITHOUT
    a journal scan. Proving it ABSENT takes a scan of the whole journal
    prefix, and doing that on every tick re-read every segment the index has
    already consumed, which #496 S5b removed: a tick opens only the segments
    holding its unread records. So the tick asks its verified coordinate
    cache, then the boundary its own index already holds
    (`_index_cutover_boundary`; review RV-1: after an upgrade the v2
    directory starts empty, and deferring every tick until the first stamped
    append admitted an old-release write in that gap as history). Neither
    answering, no cutover is known without a scan and the establishment
    defers like any other unavailable lookup. ``scan=True`` (the completing
    rebuild, which reads the whole prefix anyway) finds the cutover by a
    scan when the cache cannot answer.

    A revision op found by a scan is published to the revision cache (review
    RV-2), so a missing revision cache costs one scan, never one per tick.

    Best-effort: a deferred, unreadable, uncached or contended establishment
    leaves the decision to run on the prefix it has. Admission is a function
    of the journal alone, so that prefix is still interpreted consistently;
    the next producer establishes the boundary (every stamped append runs
    `ensure_account_bound_cutover`, which also republishes the cache).

    #1019/#1014 (spec 4.7 C2): the same holds for the revision-3 boundary;
    a store with both earlier boundaries and no revision-3 op gets it here."""
    if not account_bound_cutover_enforced():
        return
    try:
        if scan:
            cutover = find_account_bound_cutover()
            if cutover is None or cutover.revision3 is not None:
                return
            ensure_account_bound_cutover()
            return
        found = _verified_cutover_from_cache(_read_account_bound_cache())
        original = (_lib_account_protocol.boundary_from_op(found[2])
                    if found is not None else _index_cutover_boundary())
        if original is None:
            return
        cutover = _attach_revision(original, publish=True)
        if cutover.revision3 is not None:
            return
        # Established from the known cutover directly: the original
        # cutover's own lookup would scan for it on a cache miss.
        if cutover.revision is None:
            cutover = _establish_account_bound_revision(original)
        _establish_account_bound_revision3(cutover)
    except (AccountBoundCutoverDeferred, AccountBoundCutoverUnavailable,
            OSError):
        return


def _index_cutover_boundary():
    """The original cutover boundary the live stats index recorded in its
    admission summary, confirmed against the journal by one line read at its
    coordinate, or None (no index, no summary boundary, an unproven WAL
    family, or a coordinate that no longer holds that cutover op).

    The index derived the boundary from the journal itself — it is the one
    every admission decision of that index applied — so it names the first
    cutover op without a scan. Read only: the summary is read through a
    `mode=ro` connection only when the index's WAL family is raw-classified
    safe (as `read_trusted_derivation_state` reads it)."""
    import _lib_stats_wal

    path = pathlib.Path(_cctally_core.DB_PATH)
    if not path.exists():
        return None
    wal_index = _lib_stats_wal.inspect_wal_index_family(path)
    if wal_index.get("verdict") not in {"coherent", "wal_absent", "wal_empty"}:
        return None
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5.0)
    except sqlite3.Error:
        return None
    try:
        summary = _read_admission_summary(conn)
    except (sqlite3.Error, TypeError, ValueError, KeyError):
        return None
    finally:
        conn.close()
    if summary is None or summary.boundary is None:
        return None
    original = _lib_account_protocol.original_boundary(summary.boundary)
    raw = _read_line_at(original.segment, original.end_offset)
    rec = None if raw is None else _decode_anchor_record(raw)
    if rec is None or rec["payload"]["kind"] != (
            _lib_account_protocol.CUTOVER_OP_KIND):
        return None
    try:
        recorded = _lib_account_protocol.boundary_from_op(rec)
    except ValueError:
        return None
    return recorded if recorded == original else None


def _ensure_original_cutover(*, now_utc=None):
    """The #825 establishment of the original cutover (spec 5.5)."""
    doc = _read_account_bound_cache()
    found = _verified_cutover_from_cache(doc)
    if found is not None:
        return _lib_account_protocol.boundary_from_op(found[2])
    # (2) Scan a pinned prefix outside the lock; the locked recheck below
    # covers exactly the bytes after what this scan traversed.
    pinned = _segment_sizes()
    found, traversed = _locate_account_bound_cutover_traversed(
        pinned, publish=False, doc=doc)
    if found is not None:
        boundary = _lib_account_protocol.boundary_from_op(found[2])
        # Fix round K13 (825-832-CD7-V01): visible is not durable.
        _make_cutover_durable(found[0])
        _publish_account_bound_cache(
            found[:2], (found[0], found[1],
                        boundary.legacy_spool_baseline_digest), found[:2],
            absent_before=_precedence_evidence(found, traversed),
            digest=boundary.legacy_spool_baseline_digest,
            uncertain=_cutover_uncertainty(found))
        return boundary
    if _stats_journal_cutover_pending():
        raise AccountBoundCutoverDeferred(
            "the one-time journal cutover has not run yet; the account-bound "
            "cutover waits for it")
    _account_bound_seam("after-scan")

    explicit_now = now_utc is not None
    if now_utc is None:
        now_utc = _utc_now()
    journal_dir, dir_created = _journal_dir_for_append()
    lock_fd = _acquire_leaf_lock()
    try:
        # Fix round J (review cycle 3 825-832-CD3-J02, Codex fix-round-4
        # Q5): resume from the complete-line endpoint the unlocked scan
        # actually TRAVERSED, never its raw pinned extent. A winner that
        # repaired a torn suffix appended its op BELOW that extent; resuming
        # there started inside the winner's line, missed it, and appended a
        # second boundary with a replacement baseline. A segment the scan
        # never reached (absent from the map) is rechecked from its start.
        current = _segment_sizes()
        suffix = {seg: (min(traversed.get(seg, 0), size), size)
                  for seg, size in current.items()}
        winner, rechecked = _scan_for_cutover_traversed(suffix)
        if winner is not None:
            # Lost the race: the FIRST op — the winner's — and its baseline
            # stand. Install nothing.
            boundary = _lib_account_protocol.boundary_from_op(winner[2])
            # Fix round K13 (825-832-CD7-V01): the winner's line can be
            # visible while its own fsync failed; it stands only once it is
            # durable, and this producer defers while it cannot be made so.
            _make_cutover_durable(winner[0])
            merged = dict(traversed)
            merged.update(rechecked)
            _publish_account_bound_cache(
                winner[:2], (winner[0], winner[1],
                             boundary.legacy_spool_baseline_digest),
                winner[:2],
                absent_before=_precedence_evidence(winner, merged),
                digest=boundary.legacy_spool_baseline_digest,
                uncertain=_cutover_uncertainty(winner))
            return boundary

        # Spec revision 5 (section 7, *Before the initial cutover*): an
        # incomplete inventory is never a baseline, and deferring the
        # establishment would stall every current producer while a legacy
        # file stays unreadable. The uncertainty is recorded atomically IN
        # the cutover op — no digest, no baseline file — so no crash can
        # leave a boundary without it.
        try:
            # The ORIGINAL inventory: the revision boundary that follows
            # records the expanded one (#797/#823/#840 spec 4.6 B4).
            state = capture_legacy_spool_state(include_v1=False,
                                               include_v2=False)
            failure = None
        except LegacySpoolInventoryIncomplete as exc:
            state = None
            failure = exc.evidence()
        _account_bound_seam("after-baseline-capture")

        seg_name, seg_path, seg_created, fd = _open_append_target(now_utc, explicit_now)
        try:
            if seg_created:
                try:
                    os.fchmod(fd, 0o600)
                except OSError:
                    pass
            _repair_torn_tail(fd)
            start = os.fstat(fd).st_size
            extents = _frozen_extents(journal_dir, seg_name, seg_created,
                                      start)
            boundary = _lib_account_protocol.CutoverBoundary(
                segment=seg_name,
                end_offset=start,
                frozen_extents=extents,
                legacy_spool_baseline_digest=(
                    None if state is None else state.digest()),
                legacy_spool_inventory_failure=failure,
            )
            record = _lib_journal.make_op(
                at=_now_iso(), src=_ACCOUNT_BOUND_CUTOVER_SRC,
                payload={"kind": _lib_account_protocol.CUTOVER_OP_KIND,
                         **_lib_account_protocol.boundary_payload(boundary)})
            # A stable semantic id (precedent: accounts-cutover-v1), so the
            # op is recognisable without its timestamp.
            record["id"] = _lib_account_protocol.CUTOVER_OP_ID
            _write_all(fd, _lib_journal.encode_line(
                _lib_journal.prepare_record(record)))
            _account_bound_seam("after-append")
            os.fsync(fd)
        finally:
            os.close(fd)
        if seg_created:
            _fsync_dir(journal_dir)
        if dir_created:
            _fsync_dir(journal_dir.parent)
        _account_bound_seam("after-fsync")
        if state is not None:
            _atomic_write_json(_cctally_core.LEGACY_SPOOL_BASELINE_PATH,
                               _lib_legacy_spool.to_document(state))
        _account_bound_seam("after-baseline-install")
    finally:
        _release_leaf_lock(lock_fd)
    # The locked recheck traversed every complete line up to this op: the
    # unlocked scan's endpoints, then each segment's recheck to its end.
    evidence = {seg: off for seg, off in traversed.items()
                if _lib_journal.segment_sort_key(seg)
                < _lib_journal.segment_sort_key(seg_name)}
    evidence.update({seg: off for seg, off in rechecked.items()
                     if _lib_journal.segment_sort_key(seg)
                     < _lib_journal.segment_sort_key(seg_name)})
    evidence[seg_name] = start
    digest = boundary.legacy_spool_baseline_digest
    _publish_account_bound_cache(
        (seg_name, start), (seg_name, start, digest), (seg_name, start),
        absent_before=evidence, digest=digest,
        uncertain=None if failure is None else (seg_name, start))
    return boundary


def _frozen_extents(journal_dir, seg_name, seg_created, start) -> dict:
    """The complete-line extent of every segment that exists while the
    cutover is appended (under `journal.lock`): the append target's own
    complete-line end, and every other listed segment's.

    Fix round K11 (K9K10-R5): an extent is frozen into an IMMUTABLE op, so it
    is read or the establishment fails closed. A segment that cannot be
    listed, stat'ed or tail-read raises `AccountBoundCutoverUnavailable` —
    recording 0 for it would make every historical record in it
    post-boundary forever. Only a segment removed since the listing (the one
    supported removal deletes an EMPTY segment) is absent."""
    extents = {}
    for seg in _lookup_segments():
        if seg == seg_name:
            if not seg_created:
                extents[seg] = start
            continue
        path = journal_dir / seg
        try:
            extents[seg] = _complete_line_offset(path, os.path.getsize(path))
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise _cutover_lookup_incomplete(seg, exc) from exc
    return extents


# --------------------------------------------------------------------------
# #797/#823/#840 revision 2 of the account-bound fence (spec 4.6 B1-B4)
# --------------------------------------------------------------------------
#
# The revision boundary is a second durable op, `account_bound_revision` with
# the stable id `account-bound-revision-2`, recording with the cutover's codec
# the physical position at which it was appended and the EXPANDED legacy spool
# baseline digest (the pre-#825 paths plus the retired v1 root's coordination
# state). It always follows the original cutover in canonical order: like
# every anchor it is appended under `journal.lock` to the canonically-last
# segment, so a forward scan from the cutover op is complete. It is located
# through its own coordinate cache (`revision-coordinate.json`), which only
# accelerates the lookup and never confers authority, and it is established
# with #825's 5.5 durability sequence before any authoritative decision —
# through `ensure_account_bound_cutover`, never from render.
#
# Establishment preserves the original boundary, reconciles the existing
# legacy baseline (the ORIGINAL inventory against the latest pre-revision
# anchor, whose baseline file an older binary may have installed in the v1
# root) and journals any difference as an ordinary `legacy_spool_activity`
# trigger in the same locked write, carries every unresolved spool marker
# forward (markers are journal facts and nothing here clears one), and only
# then installs the expanded baseline under the revision op.

_ACCOUNT_BOUND_REVISION_SRC = "account-bound-revision"
_REVISION_CACHE_SCHEMA = 1


def _revision_record(rec):
    """``rec`` when it is a stamped revision-2 ``account_bound_revision`` op
    under its stable id whose payload decodes, else None. An op without
    ``wpr == 2`` is never a revision boundary (spec 4.6 B1)."""
    if (not isinstance(rec, dict) or rec.get("t") != "op"
            or not _lib_account_protocol.is_stamped(rec)
            or not _lib_account_protocol.has_current_revision(rec)
            or rec.get("id") != _lib_account_protocol.REVISION_OP_ID):
        return None
    payload = rec.get("payload")
    if (not isinstance(payload, dict)
            or payload.get("kind") != _lib_account_protocol.REVISION_OP_KIND):
        return None
    try:
        _lib_account_protocol.revision_boundary_from_op(rec)
    except ValueError:
        return None
    return rec


def _revision_found_for(found, cutover):
    """``found`` (``(segment, offset, record)``) when its revision op records
    exactly that coordinate as its own and names ``cutover`` (the cutover
    op's ``(segment, offset)``), else None."""
    if found is None:
        return None
    rec = _revision_record(found[2])
    if rec is None:
        return None
    revision = _lib_account_protocol.revision_boundary_from_op(rec)
    if ((revision.segment, revision.end_offset) != (found[0], found[1])
            or (revision.cutover_segment, revision.cutover_offset)
            != tuple(cutover)):
        return None
    return found


def _scan_for_revision_traversed(cutover, start=None):
    """The first revision op after ``cutover`` in canonical order, plus the
    traversal endpoints (``{segment: complete-line end read}``).

    ``start`` maps segments to an offset a previous traversal proved holds no
    revision op before it; every other segment at or after the cutover's is
    read from its start (the cutover's own from the cutover op). A segment
    sorting before the cutover's cannot hold the op and is not read. A read
    failure raises `AccountBoundCutoverUnavailable` (absence unproven)."""
    return _scan_after_traversed(
        cutover, start, _REVISION_ID_BYTES,
        lambda found: _revision_found_for(found, cutover))


def _scan_after_traversed(floor_coord, start, id_bytes, matches):
    """The first line at or after ``floor_coord`` (a ``(segment, offset)``)
    holding ``id_bytes`` for which ``matches((segment, offset, record))``
    returns a found triple, plus the traversal endpoints; `start` as in
    `_scan_for_revision_traversed`. Shared by the revision-2 and revision-3
    lookups."""
    seg0, off0 = floor_coord
    floor = _lib_journal.segment_sort_key(seg0)
    start = start or {}
    traversed = {}
    sizes = _segment_sizes()
    for seg in sorted(sizes, key=_lib_journal.segment_sort_key):
        if _lib_journal.segment_sort_key(seg) < floor:
            continue
        lo = start.get(seg, off0 if seg == seg0 else 0)
        if seg == seg0:
            lo = max(lo, off0)
        hi = sizes[seg]
        traversed[seg] = lo
        if hi <= lo:
            continue
        try:
            for _name, off, raw in _iter_segment_lines(
                    _cctally_core.JOURNAL_DIR / seg, lo, hi):
                if id_bytes in raw:
                    found = matches((seg, off, _lib_journal.decode_line(raw)))
                    if found is not None:
                        traversed[seg] = off
                        return found, traversed
                traversed[seg] = off + len(raw) + 1
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise _cutover_lookup_incomplete(seg, exc) from exc
    return None, traversed


def _read_revision_cache(cutover):
    """The revision cache document when it names ``cutover``, else None."""
    try:
        doc = json.loads(
            _cctally_core.ACCOUNT_BOUND_REVISION_CACHE_PATH.read_bytes())
    except (OSError, ValueError):
        return None
    if (not isinstance(doc, dict)
            or doc.get("schemaVersion") != _REVISION_CACHE_SCHEMA):
        return None
    named = _cached_coordinate(doc, "cutover")
    if named is None or (named["segment"], named["offset"]) != tuple(cutover):
        return None
    return doc


def _verified_revision_from_cache(doc, cutover):
    """``(segment, offset, record)`` when the cache names a coordinate that
    holds this cutover's revision op, else None."""
    coord = _cached_coordinate(doc, "revision")
    if coord is None:
        return None
    raw = _read_line_at(coord["segment"], coord["offset"])
    if raw is None:
        return None
    return _revision_found_for(
        (coord["segment"], coord["offset"], _lib_journal.decode_line(raw)),
        cutover)


def _cached_revision_absence(doc):
    """The cache's ``{segment: offset}`` absence prefix, or None."""
    if doc is None or doc.get("revision") is not None:
        return None
    absent = doc.get("absentThrough")
    if not isinstance(absent, dict):
        return None
    sizes = None
    for seg, off in absent.items():
        if not isinstance(seg, str) or type(off) is not int or off < 0:
            return None
        if sizes is None:
            try:
                sizes = _segment_sizes()
            except OSError:
                return None
        if seg not in sizes or off > sizes[seg]:
            return None
    return absent


def _publish_revision_cache(cutover, revision=None, absent_through=None):
    """Best-effort accelerator; a failure only costs the next lookup a scan.
    Sound for an absence prefix for the same reason the cutover's is: the
    revision op is only ever appended after such a traversal, past it."""
    doc = {
        "schemaVersion": _REVISION_CACHE_SCHEMA,
        "cutover": {"segment": cutover[0], "offset": cutover[1]},
        "revision": (None if revision is None else
                     {"segment": revision[0], "offset": revision[1]}),
    }
    if revision is None:
        doc["absentThrough"] = dict(sorted((absent_through or {}).items()))
    try:
        _atomic_write_json(_cctally_core.ACCOUNT_BOUND_REVISION_CACHE_PATH, doc)
    except OSError:
        pass


def _locate_revision_traversed(cutover, *, publish=False):
    """``(found, traversed)`` for the revision op of ``cutover`` (its
    ``(segment, offset)``): through the verified cache, else one scan from
    the cutover op (only the suffix past a cached absence prefix).
    ``traversed`` is empty when the cache answered."""
    doc = _read_revision_cache(cutover)
    found = _verified_revision_from_cache(doc, cutover)
    if found is not None:
        return found, {}
    found, traversed = _scan_for_revision_traversed(
        cutover, _cached_revision_absence(doc))
    if publish:
        if found is not None:
            try:
                _make_cutover_durable(found[0])
            except OSError:
                return found, traversed
            _publish_revision_cache(cutover, found[:2])
        else:
            _publish_revision_cache(cutover, absent_through=traversed)
    return found, traversed


def _locate_revision(cutover, *, publish=False):
    return _locate_revision_traversed(cutover, publish=publish)[0]


def _revision_boundary_of(found):
    return (None if found is None
            else _lib_account_protocol.revision_boundary_from_op(found[2]))


def _attach_revision(boundary, *, publish=False):
    """``boundary`` (a `CutoverBoundary` or None) carrying the revision-2
    boundary the journal records after it (spec 4.6 B3), and the revision-3
    boundary recorded after that (#1019/#1014 spec 4.7 C3)."""
    if boundary is None:
        return None
    cutover = (boundary.segment, boundary.end_offset)
    attached = _lib_account_protocol.with_revision(
        _lib_account_protocol.original_boundary(boundary),
        _revision_boundary_of(_locate_revision(cutover, publish=publish)))
    return _attach_revision3(attached, publish=publish)


def _attach_revision3(boundary, *, publish=False):
    """``boundary`` (carrying its revision-2 boundary or none) carrying the
    revision-3 boundary the journal records after that revision-2 op."""
    revision = boundary.revision
    if revision is None:
        return _lib_account_protocol.with_revision3(boundary, None)
    found = _locate_revision3(
        (boundary.segment, boundary.end_offset),
        (revision.segment, revision.end_offset), publish=publish)
    return _lib_account_protocol.with_revision3(
        boundary, _revision3_boundary_of(found))


def find_account_bound_revision(*, publish=False):
    """The recorded `RevisionBoundary`, or None (no cutover, or no revision
    yet). A function of the journal alone; see `find_account_bound_cutover`."""
    boundary = find_account_bound_cutover(publish=publish)
    return None if boundary is None else boundary.revision


# --------------------------------------------------------------------------
# #1019/#1014 (spec 4.7 C2-C4): the revision-3 boundary
# --------------------------------------------------------------------------
#
# A third durable op, `account_bound_revision_v3`, records where revision 3
# begins, with the revision-2 codec plus the revision-2 op's coordinate. It is
# located, cached and established exactly as the revision-2 op is: a lookup
# is a function of the journal alone (the cache under the v3 root only
# accelerates it), the op is appended once under `journal.lock` with #825
# section 5.5's durability sequence, and its baseline is the inventory that
# also covers the retired v2 root's coordination state.

_ACCOUNT_BOUND_REVISION3_SRC = "account-bound-revision"
_REVISION3_CACHE_SCHEMA = 1


def _revision3_record(rec):
    """``rec`` when it is a stamped ``account_bound_revision_v3`` op carrying
    ``wpr == 2`` and ``wpx == 3`` under its stable id whose payload decodes,
    else None."""
    if (not isinstance(rec, dict) or rec.get("t") != "op"
            or not _lib_account_protocol.is_stamped(rec)
            or not _lib_account_protocol.has_current_revision(rec)
            or not _lib_account_protocol.has_successor_revision(rec)
            or rec.get("id") != _lib_account_protocol.REVISION3_OP_ID):
        return None
    payload = rec.get("payload")
    if (not isinstance(payload, dict)
            or payload.get("kind") != _lib_account_protocol.REVISION3_OP_KIND):
        return None
    try:
        _lib_account_protocol.revision3_boundary_from_op(rec)
    except ValueError:
        return None
    return rec


def _revision3_found_for(found, cutover, revision2):
    """``found`` when its revision-3 op records exactly that coordinate as
    its own and names ``cutover`` and ``revision2`` (each a ``(segment,
    offset)``), else None."""
    if found is None:
        return None
    rec = _revision3_record(found[2])
    if rec is None:
        return None
    revision3 = _lib_account_protocol.revision3_boundary_from_op(rec)
    if ((revision3.segment, revision3.end_offset) != (found[0], found[1])
            or (revision3.cutover_segment, revision3.cutover_offset)
            != tuple(cutover)
            or (revision3.revision2_segment, revision3.revision2_offset)
            != tuple(revision2)):
        return None
    return found


def _scan_for_revision3_traversed(cutover, revision2, start=None):
    """The first revision-3 op after the revision-2 op ``revision2`` in
    canonical order, plus the traversal endpoints; as
    `_scan_for_revision_traversed`, floored at the revision-2 op."""
    return _scan_after_traversed(
        revision2, start, _REVISION3_ID_BYTES,
        lambda found: _revision3_found_for(found, cutover, revision2))


def _read_revision3_cache(cutover, revision2):
    """The revision-3 cache document when it names ``cutover`` and
    ``revision2``, else None."""
    try:
        doc = json.loads(
            _cctally_core.ACCOUNT_BOUND_REVISION3_CACHE_PATH.read_bytes())
    except (OSError, ValueError):
        return None
    if (not isinstance(doc, dict)
            or doc.get("schemaVersion") != _REVISION3_CACHE_SCHEMA):
        return None
    for key, coord in (("cutover", cutover), ("revision2", revision2)):
        named = _cached_coordinate(doc, key)
        if named is None or (named["segment"], named["offset"]) != tuple(
                coord):
            return None
    return doc


def _verified_revision3_from_cache(doc, cutover, revision2):
    coord = _cached_coordinate(doc, "revision")
    if coord is None:
        return None
    raw = _read_line_at(coord["segment"], coord["offset"])
    if raw is None:
        return None
    return _revision3_found_for(
        (coord["segment"], coord["offset"], _lib_journal.decode_line(raw)),
        cutover, revision2)


def _publish_revision3_cache(cutover, revision2, revision3=None,
                             absent_through=None):
    """Best-effort accelerator, sound for the reason the revision-2 cache
    is."""
    doc = {
        "schemaVersion": _REVISION3_CACHE_SCHEMA,
        "cutover": {"segment": cutover[0], "offset": cutover[1]},
        "revision2": {"segment": revision2[0], "offset": revision2[1]},
        "revision": (None if revision3 is None else
                     {"segment": revision3[0], "offset": revision3[1]}),
    }
    if revision3 is None:
        doc["absentThrough"] = dict(sorted((absent_through or {}).items()))
    try:
        _atomic_write_json(_cctally_core.ACCOUNT_BOUND_REVISION3_CACHE_PATH,
                           doc)
    except OSError:
        pass


def _locate_revision3_traversed(cutover, revision2, *, publish=False):
    """``(found, traversed)`` for the revision-3 op after ``revision2``:
    through the verified cache, else one scan from the revision-2 op (only
    the suffix past a cached absence prefix)."""
    doc = _read_revision3_cache(cutover, revision2)
    found = _verified_revision3_from_cache(doc, cutover, revision2)
    if found is not None:
        return found, {}
    found, traversed = _scan_for_revision3_traversed(
        cutover, revision2, _cached_revision_absence(doc))
    if publish:
        if found is not None:
            try:
                _make_cutover_durable(found[0])
            except OSError:
                return found, traversed
            _publish_revision3_cache(cutover, revision2, found[:2])
        else:
            _publish_revision3_cache(cutover, revision2,
                                     absent_through=traversed)
    return found, traversed


def _locate_revision3(cutover, revision2, *, publish=False):
    return _locate_revision3_traversed(cutover, revision2,
                                       publish=publish)[0]


def _revision3_boundary_of(found):
    return (None if found is None
            else _lib_account_protocol.revision3_boundary_from_op(found[2]))


def _read_baseline_document(path, digest):
    """The legacy spool state at ``path`` when its digest is ``digest``."""
    try:
        state = _lib_legacy_spool.from_document(
            json.loads(pathlib.Path(path).read_bytes()))
    except (OSError, ValueError):
        return None
    return state if state.digest() == digest else None


def _pre_revision_baseline(digest):
    """The installed baseline whose digest is the latest pre-revision anchor's
    (spec 4.6 B2 "reconciles the existing legacy baseline"): the current
    root's file (a cutover this binary established) or a retired root's (one
    an earlier release established and advanced: the v2 root's for 1.116.1,
    #1019/#1014 spec 4.7 C4, or the v1 root's). Read only; the digest picks
    the one file that matches."""
    if not isinstance(digest, str):
        return None
    for path in (_cctally_core.LEGACY_SPOOL_BASELINE_PATH,
                 _cctally_core.STATUSLINE_ACCOUNT_BOUND_V2_DIR
                 / "legacy-spool-baseline.json",
                 _cctally_core.STATUSLINE_ACCOUNT_BOUND_V1_DIR
                 / "legacy-spool-baseline.json"):
        state = _read_baseline_document(path, digest)
        if state is not None:
            return state
    return None


def _reconciliation_record(cutover_found, revision=None):
    """The `legacy_spool_activity` op (current-stamped, prepared) that
    reconciles the ORIGINAL legacy inventory with the latest pre-revision
    anchor, or None when nothing differs, no baseline was ever anchored (a
    cutover that recorded uncertainty and nothing after it), or the original
    inventory cannot complete (the revision op then records the failure).
    Called under `journal.lock`, before the revision op is appended.

    #1019/#1014 (spec 4.7 C2): with ``revision`` (the revision-2 boundary)
    it reconciles the revision-2 inventory (the v1 root's coordination
    state included, the v2 root's not) with the latest anchor before the
    revision-3 op, the same way."""
    (_seg, _off, digest, _sseg, _soff, _uncertain) = _latest_anchor(
        cutover_found, revision)
    if digest is None:
        return None
    try:
        original = capture_legacy_spool_state(
            include_v1=revision is not None, include_v2=False)
    except LegacySpoolInventoryIncomplete:
        return None
    baseline = _pre_revision_baseline(digest)
    if baseline is None:
        reason = "baseline-unavailable"
        changed = tuple(sorted(entry[0] for entry in original.entries))
    elif baseline.digest() == original.digest():
        return None
    else:
        reason = "changed"
        changed = tuple(sorted(set(_lib_legacy_spool.diff(baseline, original))))
    return _lib_journal.prepare_record(_lib_journal.make_op(
        at=_now_iso(), src=_LEGACY_SPOOL_ACTIVITY_SRC,
        payload={
            "kind": _lib_account_protocol.LEGACY_SPOOL_ACTIVITY_KIND,
            "reason": reason,
            "changed": list(changed),
            "evidence": _lib_legacy_spool.change_evidence(changed, original),
            "digest": original.digest(),
        }))


def _establish_account_bound_revision(cutover_boundary, *, now_utc=None):
    """Return ``cutover_boundary`` carrying its revision-2 boundary,
    establishing the revision op when absent (spec 4.6 B2; #825 spec 5.5's
    durability sequence, unchanged). Never establishes a second revision; a
    producer that loses the locked race installs nothing."""
    cutover = (cutover_boundary.segment, cutover_boundary.end_offset)
    # (1) The verified cache; (2) else a scan of a pinned prefix outside the
    # lock, whose traversal the locked recheck resumes from.
    found, traversed = _locate_revision_traversed(cutover, publish=False)
    if found is not None:
        if traversed:
            # Found by a scan, not the verified cache: visible is not
            # durable (fix round K13), and the cache is worth publishing.
            # A cache hit is the steady state and writes nothing (#901).
            _make_cutover_durable(found[0])
            _publish_revision_cache(cutover, found[:2])
        return _lib_account_protocol.with_revision(
            cutover_boundary, _revision_boundary_of(found))
    _account_bound_seam("revision-after-scan")

    explicit_now = now_utc is not None
    if now_utc is None:
        now_utc = _utc_now()
    journal_dir, dir_created = _journal_dir_for_append()
    lock_fd = _acquire_leaf_lock()
    try:
        # (3) Recheck the suffix the unlocked scan did not traverse.
        winner, _rechecked = _scan_for_revision_traversed(cutover, traversed)
        if winner is not None:
            _make_cutover_durable(winner[0])
            _publish_revision_cache(cutover, winner[:2])
            return _lib_account_protocol.with_revision(
                cutover_boundary, _revision_boundary_of(winner))
        cutover_found = (cutover[0], cutover[1], _cutover_record_at(cutover))
        reconciliation = _reconciliation_record(cutover_found)
        try:
            state = capture_legacy_spool_state(include_v1=True,
                                               include_v2=False)
            failure = None
        except LegacySpoolInventoryIncomplete as exc:
            state = None
            failure = exc.evidence()
        continued = None
        if failure is not None and reconciliation is None:
            # One trigger per failure episode (#825 spec revision 5): an
            # episode still open before the boundary already has its
            # uncertainty record, which this failure continues.
            prior = _latest_anchor(cutover_found)[5]
            if prior is not None and not _inventory_episode_closed(prior):
                continued = prior
        _account_bound_seam("revision-after-baseline-capture")

        seg_name, _seg_path, seg_created, fd = _open_append_target(
            now_utc, explicit_now)
        try:
            if seg_created:
                try:
                    os.fchmod(fd, 0o600)
                except OSError:
                    pass
            _repair_torn_tail(fd)
            first = os.fstat(fd).st_size
            head = (b"" if reconciliation is None
                    else _lib_journal.encode_line(reconciliation))
            start = first + len(head)
            extents = _frozen_extents(journal_dir, seg_name,
                                      seg_created and not head, start)
            revision = _lib_account_protocol.RevisionBoundary(
                segment=seg_name,
                end_offset=start,
                frozen_extents=extents,
                legacy_spool_baseline_digest=(
                    None if state is None else state.digest()),
                cutover_segment=cutover[0],
                cutover_offset=cutover[1],
                legacy_spool_inventory_failure=failure,
                continued_inventory_episode=continued,
            )
            record = _lib_journal.make_op(
                at=_now_iso(), src=_ACCOUNT_BOUND_REVISION_SRC,
                payload={"kind": _lib_account_protocol.REVISION_OP_KIND,
                         **_lib_account_protocol.revision_boundary_payload(
                             revision)})
            # A stable semantic id, recognisable without its timestamp.
            record["id"] = _lib_account_protocol.REVISION_OP_ID
            line = _lib_journal.encode_line(_lib_journal.prepare_record(record))
            # The reconciliation trigger and the boundary are one write: no
            # crash leaves the trigger without the boundary it precedes.
            _write_all(fd, head + line)
            _account_bound_seam("revision-after-append")
            os.fsync(fd)
        finally:
            os.close(fd)
        if seg_created:
            _fsync_dir(journal_dir)
        if dir_created:
            _fsync_dir(journal_dir.parent)
        _account_bound_seam("revision-after-fsync")
        if state is not None:
            _atomic_write_json(_cctally_core.LEGACY_SPOOL_BASELINE_PATH,
                               _lib_legacy_spool.to_document(state))
        _account_bound_seam("revision-after-baseline-install")
    finally:
        _release_leaf_lock(lock_fd)
    _publish_revision_cache(cutover, (seg_name, start))
    _publish_account_bound_cache(
        cutover, (seg_name, start, revision.legacy_spool_baseline_digest),
        (seg_name, start + len(line)),
        uncertain=(None if failure is None
                   else continued if continued is not None
                   else (seg_name, start)))
    return _lib_account_protocol.with_revision(cutover_boundary, revision)


def _establish_account_bound_revision3(boundary, *, now_utc=None):
    """Return ``boundary`` (carrying its revision-2 boundary) carrying its
    revision-3 boundary, establishing the revision-3 op when absent
    (#1019/#1014 spec 4.7 C2; #825 spec 5.5's durability sequence,
    unchanged). Never establishes a second one; a producer that loses the
    locked race installs nothing.

    Under the lock it reconciles the revision-2 inventory with the latest
    anchor (a difference is an ordinary `legacy_spool_activity` trigger in
    the same write), captures the inventory that also covers the retired v2
    root's coordination state, carries every unresolved spool marker forward
    (nothing here clears one) and only then installs that baseline under the
    revision-3 op. A ``boundary`` without a revision-2 boundary is returned
    unchanged: revision 3 extends revision 2 and is never established
    without it."""
    revision2_boundary = boundary.revision
    if revision2_boundary is None:
        return boundary
    cutover = (boundary.segment, boundary.end_offset)
    revision2 = (revision2_boundary.segment, revision2_boundary.end_offset)
    found, traversed = _locate_revision3_traversed(cutover, revision2,
                                                   publish=False)
    if found is not None:
        if traversed:
            # Found by a scan: visible is not durable (fix round K13). A
            # cache hit is the steady state and writes nothing (#901).
            _make_cutover_durable(found[0])
            _publish_revision3_cache(cutover, revision2, found[:2])
        return _lib_account_protocol.with_revision3(
            boundary, _revision3_boundary_of(found))
    _account_bound_seam("revision3-after-scan")

    explicit_now = now_utc is not None
    if now_utc is None:
        now_utc = _utc_now()
    journal_dir, dir_created = _journal_dir_for_append()
    lock_fd = _acquire_leaf_lock()
    try:
        # (3) Recheck the suffix the unlocked scan did not traverse.
        winner, _rechecked = _scan_for_revision3_traversed(
            cutover, revision2, traversed)
        if winner is not None:
            _make_cutover_durable(winner[0])
            _publish_revision3_cache(cutover, revision2, winner[:2])
            return _lib_account_protocol.with_revision3(
                boundary, _revision3_boundary_of(winner))
        cutover_found = (cutover[0], cutover[1], _cutover_record_at(cutover))
        reconciliation = _reconciliation_record(cutover_found,
                                                revision2_boundary)
        try:
            state = capture_legacy_spool_state(include_v1=True,
                                               include_v2=True)
            failure = None
        except LegacySpoolInventoryIncomplete as exc:
            state = None
            failure = exc.evidence()
        continued = None
        if failure is not None and reconciliation is None:
            # One trigger per failure episode (#825 spec revision 5).
            prior = _latest_anchor(cutover_found, revision2_boundary)[5]
            if prior is not None and not _inventory_episode_closed(prior):
                continued = prior
        _account_bound_seam("revision3-after-baseline-capture")

        seg_name, _seg_path, seg_created, fd = _open_append_target(
            now_utc, explicit_now)
        try:
            if seg_created:
                try:
                    os.fchmod(fd, 0o600)
                except OSError:
                    pass
            _repair_torn_tail(fd)
            first = os.fstat(fd).st_size
            head = (b"" if reconciliation is None
                    else _lib_journal.encode_line(reconciliation))
            start = first + len(head)
            extents = _frozen_extents(journal_dir, seg_name,
                                      seg_created and not head, start)
            revision3 = _lib_account_protocol.Revision3Boundary(
                segment=seg_name,
                end_offset=start,
                frozen_extents=extents,
                legacy_spool_baseline_digest=(
                    None if state is None else state.digest()),
                cutover_segment=cutover[0],
                cutover_offset=cutover[1],
                revision2_segment=revision2[0],
                revision2_offset=revision2[1],
                legacy_spool_inventory_failure=failure,
                continued_inventory_episode=continued,
            )
            record = _lib_journal.make_op(
                at=_now_iso(), src=_ACCOUNT_BOUND_REVISION3_SRC,
                payload={"kind": _lib_account_protocol.REVISION3_OP_KIND,
                         **_lib_account_protocol.revision3_boundary_payload(
                             revision3)})
            record["id"] = _lib_account_protocol.REVISION3_OP_ID
            line = _lib_journal.encode_line(_lib_journal.prepare_record(record))
            # The reconciliation trigger and the boundary are one write.
            _write_all(fd, head + line)
            _account_bound_seam("revision3-after-append")
            os.fsync(fd)
        finally:
            os.close(fd)
        if seg_created:
            _fsync_dir(journal_dir)
        if dir_created:
            _fsync_dir(journal_dir.parent)
        _account_bound_seam("revision3-after-fsync")
        if state is not None:
            _atomic_write_json(_cctally_core.LEGACY_SPOOL_BASELINE_PATH,
                               _lib_legacy_spool.to_document(state))
        _account_bound_seam("revision3-after-baseline-install")
    finally:
        _release_leaf_lock(lock_fd)
    _publish_revision3_cache(cutover, revision2, (seg_name, start))
    _publish_account_bound_cache(
        cutover, (seg_name, start, revision3.legacy_spool_baseline_digest),
        (seg_name, start + len(line)),
        uncertain=(None if failure is None
                   else continued if continued is not None
                   else (seg_name, start)))
    return _lib_account_protocol.with_revision3(boundary, revision3)


def _cutover_record_at(cutover):
    """The cutover op record at its coordinate (it was located before)."""
    raw = _read_line_at(cutover[0], cutover[1])
    rec = None if raw is None else _decode_anchor_record(raw)
    if rec is None or rec["payload"]["kind"] != (
            _lib_account_protocol.CUTOVER_OP_KIND):
        raise AccountBoundCutoverUnavailable(
            errno.EIO, "account-bound cutover op could not be re-read",
            str(cutover[0]))
    return rec


def _latest_anchor(cutover, revision=None, revision3=None):
    """``(segment, offset, digest, scanned_segment, scanned_offset,
    uncertain)`` of the latest stamped anchoring op at or after ``cutover``.

    #797/#823/#840 (spec 4.6 B2, B3): ``revision`` is the revision-2
    boundary when one exists. The revision op is itself an anchor (its
    expanded baseline digest, or inventory uncertainty when its inventory
    failed), and after it only an op carrying ``wpr == 2`` anchors or opens
    an uncertainty episode: an older process's post-boundary op is excluded
    input. #1019/#1014 (spec 4.7 C3): ``revision3`` likewise — the
    revision-3 op anchors, and after it only an op carrying ``wpx == 3``
    does.
    Current anchors are appended only by this binary, always to the
    canonically-last segment, so a forward scan from a verified anchor is
    complete.

    ``uncertain`` (spec revision 5) is the coordinate of the latest
    inventory-uncertainty record after that anchor — an `inventory-incomplete`
    op, or the cutover itself when it recorded its inventory as incomplete —
    or None. A later anchoring op (a complete inventory) supersedes it.

    Fix round K11 (K9K10-R10): a segment that cannot be sized or read
    raises `AccountBoundCutoverUnavailable`. Skipping it hid a later anchor,
    so the reader rejected the valid baseline and the reducer journaled a
    spurious `baseline-unavailable` trigger; only a segment removed since
    its listing is absent."""
    seg0, off0, rec0 = cutover
    anchor = (seg0, off0, _anchor_digest(rec0))
    uncertain = _cutover_uncertainty(cutover)
    start = (seg0, off0)
    doc = _read_account_bound_cache()
    cached_anchor = _cached_coordinate(doc, "anchor")
    cached_scanned = _cached_coordinate(doc, "scanned")
    cached_cutover = _cached_coordinate(doc, "cutover")
    cached_uncertain = _cached_uncertain(doc)
    if (cached_anchor is not None and cached_scanned is not None
            and cached_cutover is not None
            and cached_uncertain is not _CACHE_UNREAD
            and (cached_cutover["segment"], cached_cutover["offset"])
            == (seg0, off0)):
        raw = _read_line_at(cached_anchor["segment"], cached_anchor["offset"])
        rec = _decode_anchor_record(raw) if raw is not None else None
        scanned = (cached_scanned["segment"], cached_scanned["offset"])
        if (rec is not None and _anchor_digest(rec) == cached_anchor.get("digest")
                and _lib_journal.segment_sort_key(scanned[0])
                >= _lib_journal.segment_sort_key(cached_anchor["segment"])
                and _verified_uncertain(cached_uncertain)):
            anchor = (cached_anchor["segment"], cached_anchor["offset"],
                      _anchor_digest(rec))
            uncertain = cached_uncertain
            start = scanned
    sizes = _segment_sizes()
    start_key = _lib_journal.segment_sort_key(start[0])
    scanned_to = start
    for seg in sorted(sizes, key=_lib_journal.segment_sort_key):
        key = _lib_journal.segment_sort_key(seg)
        if key < start_key:
            continue
        lo = start[1] if seg == start[0] else 0
        path = _cctally_core.JOURNAL_DIR / seg
        try:
            hi = _complete_line_offset(path, sizes[seg])
            if hi < lo:
                continue
            for _name, off, raw in _iter_segment_lines(path, lo, hi):
                if not any(token in raw for token in _ANCHOR_KIND_BYTES):
                    continue
                rec = _lib_journal.decode_line(raw)
                if _post_revision_without_revision(rec, seg, off, revision,
                                                   revision3):
                    continue
                # The cutover op is the initial anchor; only a later stamped
                # activity op, or the revision op, advances it.
                anchored = _anchor_record(rec)
                kind = None if anchored is None else (
                    anchored["payload"]["kind"])
                if kind == _lib_account_protocol.LEGACY_SPOOL_ACTIVITY_KIND:
                    anchor = (seg, off, _anchor_digest(anchored))
                    uncertain = None
                elif kind in (_lib_account_protocol.REVISION_OP_KIND,
                              _lib_account_protocol.REVISION3_OP_KIND):
                    anchor = (seg, off, _anchor_digest(anchored))
                    revision_payload = anchored["payload"]
                    episode = revision_payload.get("inventoryEpisode")
                    if revision_payload.get(
                            "legacySpoolInventoryFailure") is None:
                        uncertain = None
                    elif isinstance(episode, dict):
                        # It continues an open episode: that episode's
                        # record stays the uncertainty (and its closure).
                        uncertain = (episode["segment"], episode["offset"])
                    else:
                        uncertain = (seg, off)
                elif (_inventory_uncertainty_record(rec) is not None
                        and rec["payload"]["kind"]
                        == _lib_account_protocol.LEGACY_SPOOL_ACTIVITY_KIND):
                    uncertain = (seg, off)
                elif (uncertain is not None
                        and _inventory_completion_episode(rec) == uncertain):
                    # #948 spec 6.3: the journaled completion of an unchanged
                    # complete scan closes the episode it names.
                    uncertain = None
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise _cutover_lookup_incomplete(seg, exc) from exc
        scanned_to = (seg, hi)
    return anchor + scanned_to + (uncertain,)


def _cached_uncertain(doc):
    """The cache's ``uncertain`` coordinate as a tuple, None, or
    `_CACHE_UNREAD` when the cache does not carry the key (written before
    revision 5 tracked it, or malformed): then its scanned point proves
    nothing about uncertainty, and the scan restarts at the cutover."""
    if doc is None or "uncertain" not in doc:
        return _CACHE_UNREAD
    value = doc.get("uncertain")
    if value is None:
        return None
    if (not isinstance(value, dict) or not isinstance(value.get("segment"), str)
            or type(value.get("offset")) is not int):
        return _CACHE_UNREAD
    return (value["segment"], value["offset"])


def _verified_uncertain(coord) -> bool:
    """Whether a cached uncertainty coordinate still holds an uncertainty
    record (None trivially does)."""
    if coord is None:
        return True
    raw = _read_line_at(coord[0], coord[1])
    return raw is not None and _inventory_uncertainty_record(
        _lib_journal.decode_line(raw)) is not None


#: How far the anchor lookup's scanned point may run ahead of the cached one
#: before the cache is worth rewriting (#901: the detached reducer looks the
#: anchor up at status-line cadence). Bounds the incremental tail scan of
#: every later lookup without a cache write per run.
_ANCHOR_CACHE_REPUBLISH_BYTES = 256 * 1024


def _anchor_cache_is_current(cutover, anchor, scanned, uncertain=None) -> bool:
    """Whether the coordinate cache already names this cutover, anchor and
    uncertainty record and a scanned point close enough behind ``scanned``
    to keep later tail scans short. Then republishing would rewrite (and
    fsync) the same facts."""
    doc = _read_account_bound_cache()
    if _cached_uncertain(doc) != uncertain:
        return False
    cached_cutover = _cached_coordinate(doc, "cutover")
    cached_anchor = _cached_coordinate(doc, "anchor")
    cached_scanned = _cached_coordinate(doc, "scanned")
    if cached_cutover is None or cached_anchor is None or cached_scanned is None:
        return False
    if (cached_cutover["segment"], cached_cutover["offset"]) != tuple(cutover):
        return False
    if (cached_anchor["segment"], cached_anchor["offset"],
            cached_anchor.get("digest")) != tuple(anchor):
        return False
    if cached_scanned["segment"] != scanned[0]:
        return False
    return 0 <= scanned[1] - cached_scanned["offset"] < (
        _ANCHOR_CACHE_REPUBLISH_BYTES)


@dataclass(frozen=True)
class LegacySpoolAnchorState:
    """The journal-anchored legacy spool state (spec section 7).

    ``digest`` is the baseline digest the latest anchoring op recorded (None
    when that op is a cutover that recorded inventory uncertainty);
    ``uncertain`` the coordinate of the latest inventory-uncertainty record
    after it, or None; ``episode_open`` whether that record's failure
    episode is still open — no complete inventory has ended it since."""

    digest: "str | None"
    uncertain: "tuple[str, int] | None"
    episode_open: bool


def _revision_of(cutover):
    """The `RevisionBoundary` recorded after the located ``cutover``, or
    None."""
    return _revision_boundary_of(_locate_revision(cutover[:2]))


def _revisions_of(cutover):
    """``(revision2, revision3)``: the boundaries recorded after the located
    ``cutover`` (each None when absent)."""
    revision = _revision_of(cutover)
    if revision is None:
        return None, None
    return revision, _revision3_boundary_of(_locate_revision3(
        cutover[:2], (revision.segment, revision.end_offset)))


def legacy_spool_anchor_state() -> "LegacySpoolAnchorState | None":
    """The anchor state, or None when no cutover exists. Raises
    `AccountBoundCutoverUnavailable` when a segment it needs is unreadable.

    The coordinate cache is republished only when the anchor or uncertainty
    record moved or the scanned point ran far ahead of the cached one, so a
    steady-state lookup performs no write and no fsync (#901)."""
    cutover = _locate_account_bound_cutover()
    if cutover is None:
        return None
    (seg, off, digest, scanned_seg, scanned_off,
     uncertain) = _latest_anchor(cutover, *_revisions_of(cutover))
    if not _anchor_cache_is_current(
            cutover[:2], (seg, off, digest), (scanned_seg, scanned_off),
            uncertain):
        _publish_account_bound_cache(cutover[:2], (seg, off, digest),
                                     (scanned_seg, scanned_off),
                                     uncertain=uncertain)
    return LegacySpoolAnchorState(
        digest=digest, uncertain=uncertain,
        episode_open=(uncertain is not None
                      and not _inventory_episode_closed(uncertain)))


def latest_legacy_spool_anchor_digest():
    """The baseline digest recorded by the latest anchoring op (the cutover op
    or a later current-stamped `legacy_spool_activity`), or None when no
    cutover exists (or the latest anchor is a cutover that recorded
    inventory uncertainty, which anchors no baseline)."""
    state = legacy_spool_anchor_state()
    return None if state is None else state.digest


# --------------------------------------------------------------------------
# Spec revision 5: the inventory-incomplete failure episode (section 7)
# --------------------------------------------------------------------------
#
# The first failed inventory of an episode appends one `inventory-incomplete`
# op; later failures of the same episode append nothing. The episode is
# derived from the journal — open while the latest inventory-uncertainty
# record follows the latest anchoring op — so a crash or a restart never
# re-appends for an episode whose op is in the journal. A complete inventory
# ends it: one that changes the baseline appends an anchoring op (which
# supersedes the uncertainty record); one that leaves the baseline unchanged
# appends nothing and records the end in a small closure file naming the
# record it ended. The closure is diagnostic of the EPISODE only, never of
# the trigger: the unresolved marker stays (residual 6). Losing it can only
# fold a later failure into an already-triggered episode, whose marker
# already withholds every outcome a new trigger would.


def _inventory_episode_path():
    return (_cctally_core.STATUSLINE_ACCOUNT_BOUND_DIR
            / "legacy-spool-inventory-episode.json")


def _inventory_episode_closed(uncertain) -> bool:
    try:
        doc = json.loads(_inventory_episode_path().read_bytes())
    except (OSError, ValueError):
        return False
    closed = doc.get("closed") if isinstance(doc, dict) else None
    return (isinstance(closed, dict)
            and (closed.get("segment"), closed.get("offset"))
            == tuple(uncertain))


def close_legacy_spool_inventory_episode(uncertain) -> None:
    """End the failure episode of the uncertainty record at ``uncertain``
    after a complete inventory that appended nothing. Best-effort (see the
    section comment); never clears the marker."""
    if uncertain is None or _inventory_episode_closed(uncertain):
        return
    try:
        _atomic_write_json(_inventory_episode_path(), {
            "schemaVersion": 1,
            "closed": {"segment": uncertain[0], "offset": uncertain[1]}})
    except OSError:
        pass


def record_legacy_spool_inventory_incomplete(failure, *, now_utc=None):
    """Journal the uncertainty of an incomplete inventory after the cutover
    (spec revision 5, section 7 *After the cutover*): ONE current-stamped
    `legacy_spool_activity` op with reason `inventory-incomplete` and the
    typed evidence of ``failure`` (a `LegacySpoolInventoryIncomplete`), per
    failure episode. It claims no digest and moves no baseline; it is a
    section 5.6 trigger whose unresolved marker withholds every automatic
    outcome while classifiable ordinary recording continues.

    Returns the op id, or None when the episode already has its op (decided
    under `journal.lock`, from the journal, and counted only once that op is
    made durable). Raises `LegacySpoolUncertaintyNotDurable` when the op
    cannot be made durable: the caller defers and publishes nothing."""
    cutover = _locate_account_bound_cutover()
    if cutover is None:
        raise JournalError(
            "an inventory-incomplete op requires an account-bound cutover")
    record = _lib_journal.prepare_record(_lib_journal.make_op(
        at=_now_iso(), src=_LEGACY_SPOOL_ACTIVITY_SRC,
        payload={
            "kind": _lib_account_protocol.LEGACY_SPOOL_ACTIVITY_KIND,
            "reason": _INVENTORY_INCOMPLETE,
            "failure": failure.evidence(),
        }))
    data = _lib_journal.encode_line(record)
    if len(data) > _MAX_LINE_BYTES:
        raise JournalError("inventory-incomplete op exceeds the line limit")
    explicit_now = now_utc is not None
    if now_utc is None:
        now_utc = _utc_now()
    try:
        journal_dir, dir_created = _journal_dir_for_append()
        lock_fd = _acquire_leaf_lock()
        try:
            (a_seg, a_off, a_digest, _s_seg, _s_off,
             uncertain) = _latest_anchor(cutover, *_revisions_of(cutover))
            if (uncertain is not None
                    and not _inventory_episode_closed(uncertain)):
                # Fix round K12 (K11R-7, spec section 7 *Durability*): a
                # visible record need not be durable — an earlier append can
                # have reached the page cache and then failed its fsync. It
                # counts as the episode's op only once its segment and the
                # directory entry are made durable here; a failure defers.
                seg_fd = os.open(journal_dir / uncertain[0], os.O_RDONLY)
                try:
                    os.fsync(seg_fd)
                finally:
                    os.close(seg_fd)
                _fsync_dir(journal_dir)
                return None
            seg_name, seg_path, seg_created, fd = _open_append_target(
                now_utc, explicit_now)
            try:
                _repair_torn_tail(fd)
                start = os.fstat(fd).st_size
                _write_all(fd, data)
                _account_bound_seam("inventory-after-append")
                os.fsync(fd)
            finally:
                os.close(fd)
            if seg_created:
                _fsync_dir(journal_dir)
            if dir_created:
                _fsync_dir(journal_dir.parent)
            _account_bound_seam("inventory-after-fsync")
        finally:
            _release_leaf_lock(lock_fd)
    except LegacySpoolInventoryIncomplete:
        raise
    except OSError as exc:
        raise LegacySpoolUncertaintyNotDurable(
            getattr(exc, "errno", None) or errno.EIO,
            "legacy statusline spool inventory is incomplete and its "
            f"inventory-incomplete op could not be made durable ({exc})",
            failure.failed_path, operation=failure.operation,
            path=failure.failed_path, rel=failure.rel,
            error=failure.error) from exc
    _publish_account_bound_cache(
        cutover[:2], (a_seg, a_off, a_digest),
        (seg_name, start + len(data)), uncertain=(seg_name, start))
    return record["id"]


def read_anchored_legacy_spool_baseline(boundary_or_latest_anchor=None):
    """The installed legacy spool baseline, or None when it is missing,
    unreadable, internally inconsistent, or its digest is not the anchor's.

    ``boundary_or_latest_anchor`` is a digest string, a `CutoverBoundary` (its
    recorded digest), or None — the latest anchoring op in journal order."""
    anchor = boundary_or_latest_anchor
    if anchor is None:
        anchor = latest_legacy_spool_anchor_digest()
    elif isinstance(anchor, _lib_account_protocol.CutoverBoundary):
        anchor = anchor.legacy_spool_baseline_digest
    if not isinstance(anchor, str):
        return None
    try:
        doc = json.loads(_cctally_core.LEGACY_SPOOL_BASELINE_PATH.read_bytes())
        state = _lib_legacy_spool.from_document(doc)
    except (OSError, ValueError):
        return None
    if state.digest() != anchor:
        return None
    return state


#: #948 spec 6.2: the `src` of the outcome quarantine's recovery ops.
_QUARANTINE_RECOVERY_SRC = "outcome-quarantine"


def _recovery_at(now_utc) -> str:
    """The `at` of a recovery op: ``now_utc`` (the writer's command clock)
    when given, else the wall clock. Never a segment selector: the op is
    appended to the current segment like every other append."""
    if now_utc is None:
        return _now_iso()
    return (now_utc.astimezone(dt.timezone.utc).isoformat(timespec="seconds")
            .replace("+00:00", "Z"))


def _append_recovery_op(payload: dict, *, now_utc=None) -> str:
    """Append and fsync one current-stamped recovery op; returns its id."""
    record = _lib_journal.prepare_record(_lib_journal.make_op(
        at=_recovery_at(now_utc), src=_QUARANTINE_RECOVERY_SRC,
        payload=payload))
    append_record(record)
    return record["id"]


def append_legacy_spool_inventory_completion(*, episode, digest: str,
                                             now_utc=None) -> str:
    """#948 spec 6.2/6.3: journal that a complete inventory found the spool
    unchanged against the anchored baseline while the episode opened at
    ``episode`` (a ``(segment, offset)`` coordinate) is still open in the
    journal. Not a trigger; it closes only that episode."""
    segment, offset = episode
    return _append_recovery_op({
        "kind": _lib_account_protocol.INVENTORY_COMPLETION_OP_KIND,
        "episode": {"segment": str(segment), "offset": int(offset)},
        "digest": digest,
    }, now_utc=now_utc)


def append_outcome_authority_completion(*, generation: int, account: str,
                                        observation_id: str, axes,
                                        authority_commit: str,
                                        now_utc=None) -> str:
    """#948 spec 6.2/6.4: journal that the OAuth reconciliation of
    ``observation_id`` committed for ``account`` in ``generation`` and newly
    covers exactly ``axes``. Not a trigger."""
    return _append_recovery_op({
        "kind": _lib_account_protocol.AUTHORITY_COMPLETION_OP_KIND,
        "generation": int(generation),
        "account": account,
        "observation": observation_id,
        "axes": list(axes),
        "authorityCommit": authority_commit,
    }, now_utc=now_utc)


def append_outcome_axis_release(*, generation: int, account: str, axis: str,
                                witness_id: str, authority_id: str,
                                now_utc=None) -> str:
    """#948 spec 6.2/6.7: journal the release of ``axis`` of ``account`` in
    ``generation``, witnessed by ``witness_id`` under the completion
    ``authority_id``. Not a trigger; the fold validates it."""
    return _append_recovery_op({
        "kind": _lib_account_protocol.AXIS_RELEASE_OP_KIND,
        "generation": int(generation),
        "account": account,
        "axis": axis,
        "witness": witness_id,
        "authority": authority_id,
    }, now_utc=now_utc)


def append_legacy_spool_activity(*, changed, new_state, reason, now_utc=None) -> str:
    """Journal one current-stamped `legacy_spool_activity` op and advance the
    baseline to ``new_state`` (spec 5.6 item 1(b), section 7). The op is
    appended and fsync'd first; the baseline file is installed afterwards under
    the same `journal.lock` hold, so a file never precedes its anchor. Returns
    the op id."""
    if reason not in _LEGACY_SPOOL_ACTIVITY_REASONS:
        raise ValueError(f"legacy spool activity reason {reason!r} is invalid")
    cutover = _locate_account_bound_cutover()
    if cutover is None:
        raise JournalError(
            "legacy spool activity requires an account-bound cutover")
    changed = tuple(sorted(set(changed)))
    record = _lib_journal.prepare_record(_lib_journal.make_op(
        at=_now_iso(), src=_LEGACY_SPOOL_ACTIVITY_SRC,
        payload={
            "kind": _lib_account_protocol.LEGACY_SPOOL_ACTIVITY_KIND,
            "reason": reason,
            "changed": list(changed),
            "evidence": _lib_legacy_spool.change_evidence(changed, new_state),
            "digest": new_state.digest(),
        }))
    data = _lib_journal.encode_line(record)
    if len(data) > _MAX_LINE_BYTES:
        raise JournalError("legacy spool activity op exceeds the line limit")
    explicit_now = now_utc is not None
    if now_utc is None:
        now_utc = _utc_now()
    journal_dir, dir_created = _journal_dir_for_append()
    lock_fd = _acquire_leaf_lock()
    try:
        seg_name, seg_path, seg_created, fd = _open_append_target(now_utc, explicit_now)
        try:
            _repair_torn_tail(fd)
            start = os.fstat(fd).st_size
            _write_all(fd, data)
            _account_bound_seam("activity-after-append")
            os.fsync(fd)
        finally:
            os.close(fd)
        if seg_created:
            _fsync_dir(journal_dir)
        if dir_created:
            _fsync_dir(journal_dir.parent)
        _account_bound_seam("activity-after-fsync")
        _atomic_write_json(_cctally_core.LEGACY_SPOOL_BASELINE_PATH,
                           _lib_legacy_spool.to_document(new_state))
    finally:
        _release_leaf_lock(lock_fd)
    _publish_account_bound_cache(
        cutover[:2], (seg_name, start, new_state.digest()),
        (seg_name, start + len(data)), uncertain=None)
    return record["id"]


# --------------------------------------------------------------------------
# #825/#832 admission before interpretation (spec 5.3, 5.4, section 8)
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class ExcludedRecord:
    """One complete journal record the admission predicate excluded: its
    physical coordinate and coarse family. The record itself is never
    accounting input; it stays only in the raw bytes."""

    coordinate: "_lib_account_protocol.Coordinate"
    family: str


#: Subscribers called as ``hook(record, coordinate)`` for every record ingest or
#: rebuild excludes (the quarantine engine subscribes to these, spec 5.6 item
#: 1(a)). Diagnostic readers (doctor, previews) do not notify them.
ON_EXCLUDED_HOOKS: list = []


def admit_records(decoded, boundary, *, on_excluded=None):
    """The single admission step every accounting consumer applies BEFORE any
    interpretation — legacy account normalization, last-seen accumulation,
    correction selection, cache rehydration and derivation.

    ``decoded`` is a list of ``(record, segment, start_offset)``. Returns
    ``(admitted, excluded)``: ``admitted`` is positionally parallel to
    ``decoded`` with an excluded record's slot replaced by a ``None``
    placeholder (so every sequence number and cursor coordinate is unchanged),
    and ``excluded`` lists each exclusion in input order. ``on_excluded`` is
    called as ``on_excluded(record, coordinate)`` per exclusion."""
    admitted = []
    excluded = []
    for record, segment, offset in decoded:
        if record is None:
            admitted.append((None, segment, offset))
            continue
        coord = _lib_account_protocol.Coordinate(segment, offset)
        verdict = _lib_account_protocol.classify_admission(
            record, coord, boundary)
        if verdict.admitted:
            admitted.append((record, segment, offset))
            continue
        admitted.append((None, segment, offset))
        excluded.append(ExcludedRecord(coordinate=coord, family=verdict.family))
        if on_excluded is not None:
            on_excluded(record, coord)
    return admitted, excluded


def _notify_excluded(record, coord) -> None:
    for hook in ON_EXCLUDED_HOOKS:
        hook(record, coord)


def _is_admitted(record, segment, offset, boundary) -> bool:
    if boundary is None or record is None:
        return True
    return _lib_account_protocol.classify_admission(
        record, _lib_account_protocol.Coordinate(segment, offset),
        boundary).admitted


class _PassBoundary:
    """Resolve the account-bound boundary inside ONE journal pass.

    A single-pass reader cannot look the boundary up first without a second
    traversal, and it cannot classify inline either: canonical order puts an
    earlier segment (which a legacy writer may still append to) before the
    segment holding the cutover op. So the reader keeps each record's
    coordinate, `observe`s every record, and applies admission AFTER the pass
    and BEFORE any interpretation. `resolve` also scans the unvisited suffix
    past the pass's high-water, where an op appended after the pin lives."""

    def __init__(self, cutover=None):
        #: The cutover boundary: met in the pass, or known beforehand
        #: (``cutover``, e.g. an index's admission summary).
        self._boundary = cutover
        #: #797/#823/#840: the first revision-2 op the pass observed.
        self._revision = None
        #: #1019/#1014: the first revision-3 op the pass observed.
        self._revision3 = None

    def observe(self, record) -> None:
        if not isinstance(record, dict):
            return
        rid = record.get("id")
        if (self._boundary is None
                and rid == _lib_account_protocol.CUTOVER_OP_ID):
            anchor = _anchor_record(record)
            if anchor is not None and anchor["payload"]["kind"] == (
                    _lib_account_protocol.CUTOVER_OP_KIND):
                self._boundary = _lib_account_protocol.boundary_from_op(
                    anchor)
        elif (self._revision is None and self._boundary is not None
                and rid == _lib_account_protocol.REVISION_OP_ID):
            # A revision op belongs to the cutover the pass already met: it
            # is appended after it, so a pass sees them in that order.
            self._revision = _revision_record(record)
        elif (self._revision3 is None and self._boundary is not None
                and rid == _lib_account_protocol.REVISION3_OP_ID):
            # Likewise the revision-3 op follows the revision-2 op.
            self._revision3 = _revision3_record(record)

    def resolve(self, high_water):
        if self._boundary is not None:
            known = self._boundary
            boundary = _lib_account_protocol.original_boundary(known)
            # A boundary known beforehand (an index's admission summary)
            # keeps the revisions it already carries.
            revision = known.revision
            if revision is None and self._revision is not None:
                revision = _lib_account_protocol.revision_boundary_from_op(
                    self._revision)
                if ((revision.cutover_segment, revision.cutover_offset)
                        != (boundary.segment, boundary.end_offset)):
                    revision = None
            if revision is None and high_water is not None:
                # Appended past the pass's high-water (or never observed):
                # every record of the pass precedes it, and the lookup keeps
                # what admission consumers see one function of the journal.
                return _attach_revision(boundary)
            boundary = _lib_account_protocol.with_revision(boundary, revision)
            if revision is None:
                return boundary
            revision3 = (known.revision3 if known.revision == revision
                         and known.revision is not None else None)
            if revision3 is None and self._revision3 is not None:
                revision3 = _lib_account_protocol.revision3_boundary_from_op(
                    self._revision3)
                if ((revision3.cutover_segment, revision3.cutover_offset)
                        != (boundary.segment, boundary.end_offset)
                        or (revision3.revision2_segment,
                            revision3.revision2_offset)
                        != (revision.segment, revision.end_offset)):
                    revision3 = None
            if revision3 is None and high_water is not None:
                return _attach_revision3(boundary)
            return _lib_account_protocol.with_revision3(boundary, revision3)
        if high_water is None:
            return None
        start_key = _lib_journal.segment_sort_key(high_water[0])
        ranges = {}
        for seg, size in _segment_sizes().items():
            key = _lib_journal.segment_sort_key(seg)
            if key < start_key:
                continue
            ranges[seg] = (high_water[1] if seg == high_water[0] else 0, size)
        found = _scan_for_cutover(ranges)
        return (None if found is None
                else _attach_revision(
                    _lib_account_protocol.boundary_from_op(found[2])))


def _apply_pass_admission(slots, coordinates, boundary, placeholder=None):
    """Replace every excluded record in ``slots`` (positionally parallel to
    ``coordinates``, each ``(segment, start offset)`` or None) with
    ``placeholder``. Returns the `ExcludedRecord` list in slot order."""
    excluded = []
    if boundary is None:
        return excluded
    for index, record in enumerate(slots):
        coord = coordinates[index]
        if record is None or coord is None:
            continue
        if record.get("t") == _lib_account_protocol.EXCLUDED_PLACEHOLDER_TYPE:
            continue
        point = _lib_account_protocol.Coordinate(coord[0], coord[1])
        verdict = _lib_account_protocol.classify_admission(
            record, point, boundary)
        if not verdict.admitted:
            slots[index] = placeholder
            excluded.append(ExcludedRecord(coordinate=point,
                                           family=verdict.family))
    return excluded


def excluded_population(boundary) -> list:
    """Every complete record the admission predicate excludes, in canonical
    order. Reads only the post-boundary byte ranges (everything outside the
    frozen extents), since a historical record is always admitted.

    Complete or raising (fix round K11, K9K10-R11): a segment that cannot be
    listed, sized or read raises `OSError`. Skipping it undercounted the
    population, and a different population restarts the legacy-writer age;
    the caller reports the count unavailable instead. Only a segment removed
    since its listing is absent."""
    if boundary is None:
        return []
    out = []
    for seg in sorted(_segment_sizes(), key=_lib_journal.segment_sort_key):
        path = _cctally_core.JOURNAL_DIR / seg
        lo = boundary.frozen_extents.get(seg, 0)
        try:
            hi = _complete_line_offset(path, os.path.getsize(path))
        except FileNotFoundError:
            continue
        if hi <= lo:
            continue
        for _name, offset, raw in _iter_segment_lines(path, lo, hi):
            record = _lib_journal.decode_line(raw)
            if record is None:
                continue
            point = _lib_account_protocol.Coordinate(seg, offset)
            verdict = _lib_account_protocol.classify_admission(
                record, point, boundary)
            if not verdict.admitted:
                out.append(ExcludedRecord(coordinate=point,
                                          family=verdict.family))
    return out


def _coordinate_json(coord) -> str | None:
    if coord is None:
        return None
    return json.dumps({"segment": coord.segment, "offset": coord.offset},
                      sort_keys=True, separators=(",", ":"))


def _coordinate_from_json(text):
    try:
        value = json.loads(text) if text else None
    except ValueError:
        return None
    if (not isinstance(value, dict) or not isinstance(value.get("segment"), str)
            or type(value.get("offset")) is not int):
        return None
    return _lib_account_protocol.Coordinate(value["segment"], value["offset"])


def _coordinate_order(coord):
    return (_lib_journal.segment_sort_key(coord.segment), coord.offset)


@dataclass
class AdmissionSummary:
    """The in-memory form of `journal_admission_summary`."""

    cutover_id: str | None = None
    scanned_high_water: "tuple[str, int] | None" = None
    excluded_total: int = 0
    family_counts: dict = field(default_factory=dict)
    first_excluded: "object | None" = None
    latest_excluded: "object | None" = None
    coordinate_digest: str | None = None
    complete_through: "tuple[str, int] | None" = None
    boundary: "object | None" = None
    #: #797/#823/#840 (spec 4.6 B3): the revision-2 boundary the summary's
    #: exclusions were classified against (`boundary.revision`), named here
    #: because a `CutoverBoundary`'s equality is the cutover op's alone.
    revision_id: str | None = None
    #: #1019/#1014 (spec 4.7 C3): the revision-3 boundary's id, for the same
    #: reason.
    revision3_id: str | None = None

    def extend(self, excluded) -> None:
        if not excluded:
            return
        self.excluded_total += len(excluded)
        for item in excluded:
            self.family_counts[item.family] = (
                self.family_counts.get(item.family, 0) + 1)
            coord = item.coordinate
            if (self.first_excluded is None or _coordinate_order(coord)
                    < _coordinate_order(self.first_excluded)):
                self.first_excluded = coord
            if (self.latest_excluded is None or _coordinate_order(coord)
                    > _coordinate_order(self.latest_excluded)):
                self.latest_excluded = coord
        self.coordinate_digest = _lib_account_protocol.coordinate_population_digest(
            (item.coordinate for item in excluded), base=self.coordinate_digest)


def _read_admission_summary(conn):
    row = conn.execute(
        "SELECT cutover_id, scanned_high_water, excluded_total, "
        "family_counts_json, first_excluded_coordinate, "
        "latest_excluded_coordinate, coordinate_digest, complete_through, "
        "boundary_json "
        "FROM journal_admission_summary WHERE id = 1"
    ).fetchone()
    if row is None:
        return None
    boundary = None
    revision_id = None
    revision3_id = None
    if row[8]:
        try:
            doc = json.loads(row[8])
            revision_doc = doc.pop("revision", None)
            revision3_doc = doc.pop("revision3", None)
            boundary = _lib_account_protocol.boundary_from_op({
                "t": "op",
                "payload": {"kind": _lib_account_protocol.CUTOVER_OP_KIND,
                            **doc},
            })
            if revision_doc is not None:
                # #797/#823/#840 (spec 4.6 B3): the summary binds both fences.
                boundary = _lib_account_protocol.with_revision(
                    boundary,
                    _lib_account_protocol.revision_boundary_from_op({
                        "t": "op",
                        "payload": {
                            "kind": _lib_account_protocol.REVISION_OP_KIND,
                            **revision_doc},
                    }))
                revision_id = _lib_account_protocol.REVISION_OP_ID
                if revision3_doc is not None:
                    # #1019/#1014 (spec 4.7 C3): and the third.
                    boundary = _lib_account_protocol.with_revision3(
                        boundary,
                        _lib_account_protocol.revision3_boundary_from_op({
                            "t": "op",
                            "payload": {
                                "kind":
                                    _lib_account_protocol.REVISION3_OP_KIND,
                                **revision3_doc},
                        }))
                    revision3_id = _lib_account_protocol.REVISION3_OP_ID
            elif revision3_doc is not None:
                raise ValueError("a revision-3 boundary without revision 2")
        except (ValueError, TypeError, AttributeError):
            boundary = None
            revision_id = None
            revision3_id = None

    def _hw(text):
        coord = _coordinate_from_json(text)
        return None if coord is None else (coord.segment, coord.offset)

    try:
        counts = json.loads(row[3] or "{}")
    except ValueError:
        counts = {}
    return AdmissionSummary(
        cutover_id=row[0],
        scanned_high_water=_hw(row[1]),
        excluded_total=int(row[2] or 0),
        family_counts=counts if isinstance(counts, dict) else {},
        first_excluded=_coordinate_from_json(row[4]),
        latest_excluded=_coordinate_from_json(row[5]),
        coordinate_digest=row[6],
        complete_through=_hw(row[7]),
        boundary=boundary,
        revision_id=revision_id,
        revision3_id=revision3_id,
    )


def _write_admission_summary(conn, summary: AdmissionSummary) -> None:
    def _hw(value):
        if value is None:
            return None
        return _coordinate_json(_lib_account_protocol.Coordinate(*value))

    conn.execute(
        "INSERT OR REPLACE INTO journal_admission_summary "
        "(id, cutover_id, scanned_high_water, excluded_total, "
        "family_counts_json, first_excluded_coordinate, "
        "latest_excluded_coordinate, coordinate_digest, complete_through, "
        "boundary_json) "
        "VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            summary.cutover_id,
            _hw(summary.scanned_high_water),
            summary.excluded_total,
            json.dumps(summary.family_counts, sort_keys=True,
                       separators=(",", ":")),
            _coordinate_json(summary.first_excluded),
            _coordinate_json(summary.latest_excluded),
            summary.coordinate_digest,
            _hw(summary.complete_through),
            None if summary.boundary is None else json.dumps(
                _summary_boundary_document(summary.boundary),
                sort_keys=True, separators=(",", ":")),
        ),
    )


def _summary_boundary_document(boundary) -> dict:
    """The summary's ``boundary_json``: the cutover payload, plus the
    revision-2 boundary's under ``revision`` once one applies, and the
    revision-3 boundary's under ``revision3`` (#1019/#1014)."""
    doc = _lib_account_protocol.boundary_payload(boundary)
    if boundary.revision is not None:
        doc["revision"] = _lib_account_protocol.revision_boundary_payload(
            boundary.revision)
        if boundary.revision3 is not None:
            doc["revision3"] = (
                _lib_account_protocol.revision3_boundary_payload(
                    boundary.revision3))
    return doc


def _evidence_now():
    """The wall clock the legacy-writer evidence records (a test seam)."""
    return _utc_now()


def read_legacy_writer_evidence_document():
    """``(document, seeded)``: the durable legacy-writer evidence sidecar,
    or — when the v2 sidecar is absent — the previous release's
    `statusline-account-bound-v1/legacy-writer-evidence.json` as its seed
    (``seeded`` True), else ``(None, False)``.

    Review RV-5 (#797/#823/#840): the sidecar moved to the v2 directory and
    nothing carried it over, so the first scan after the upgrade recorded an
    already-old excluded population as first observed now and the doctor
    leg warned again for seven days — although a rebuild over unchanged
    evidence never restarts the age. The v1 file is diagnostic evidence,
    not coordination state (spec 4.6 B4 forbids importing that), and it is
    only ever READ: nothing here writes, renames or deletes under v1."""
    try:
        return json.loads(
            _cctally_core.LEGACY_WRITER_EVIDENCE_PATH.read_bytes()), False
    except FileNotFoundError:
        pass
    except (OSError, ValueError):
        return None, False
    # #1019/#1014 (spec 4.7 C4): the sidecar moved again, to the v3 root;
    # 1.116.1's v2 file seeds it first, the v1 file only when v2 has none.
    for root in (_cctally_core.STATUSLINE_ACCOUNT_BOUND_V2_DIR,
                 _cctally_core.STATUSLINE_ACCOUNT_BOUND_V1_DIR):
        try:
            doc = json.loads(
                (root / "legacy-writer-evidence.json").read_bytes())
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            return None, False
        return doc, True
    return None, False


def _record_legacy_writer_evidence(summary) -> None:
    """Refresh the durable legacy-writer evidence sidecar from a COMPLETE scan
    result (spec section 8): a new excluded population replaces the evidence
    and is first observed now; the same population leaves the sidecar
    untouched, so the seven-day age keeps running. Diagnostic only, never
    admission input, and best-effort: a failed write costs a doctor report its
    recency, never a cycle."""
    if (summary is None or summary.cutover_id is None
            or summary.excluded_total <= 0):
        return
    if summary.complete_through is None:
        # #825/#832 fix round A (review P3-13): a summary first created
        # mid-journal counts only what it saw. Recording that partial
        # population would make the next full rebuild's whole population look
        # new and restart the seven-day age (case F9); the rebuild records it.
        return
    path = _cctally_core.LEGACY_WRITER_EVIDENCE_PATH
    doc, seeded = read_legacy_writer_evidence_document()
    existing = (None if doc is None
                else _lib_legacy_writer_evidence.from_document(doc))
    if (seeded and existing is not None
            and existing.cutover_id != summary.cutover_id):
        existing = None
    updated = _lib_legacy_writer_evidence.observe(
        existing, cutover_id=summary.cutover_id,
        excluded_count=summary.excluded_total,
        coordinate_digest=summary.coordinate_digest, now=_evidence_now())
    if updated is None or (updated is existing and not seeded):
        return
    try:
        _atomic_write_json(path, _lib_legacy_writer_evidence.to_document(updated))
    except OSError:
        pass


def _ingest_admission_boundary(conn, decoded, cursor):
    """The boundary one ingest cycle classifies its batch against, WITHOUT a
    journal scan on the interactive path.

    The cutover op is appended at the end of the canonically-last segment, so
    it is either inside the consumed prefix — where the index remembers it —
    or inside this batch, or beyond the batch's high-water, in which case every
    record of the batch was complete before the op and is historical. Only an
    index that does not describe its own cursor falls back to the lookup."""
    summary = _read_admission_summary(conn)
    if summary is not None and summary.boundary is not None:
        if summary.boundary.revision3 is not None:
            # #1019/#1014: the summary names all three boundaries.
            return summary.boundary
        # #797/#823/#840 (spec 4.6 B3): the cached summary names the
        # original boundary only. The revision op is appended like the
        # cutover op — at the end of the canonically-last segment, after
        # everything the index consumed — so it is inside this batch or
        # beyond it, and a batch record before it is historical for it.
        # Return the cached original boundary with whatever this batch
        # shows, never the cached summary alone.
        pass_boundary = _PassBoundary(cutover=summary.boundary)
        for record, _segment, _offset in decoded:
            pass_boundary.observe(record)
        return pass_boundary.resolve(None)
    if cursor is None or (
            summary is not None and summary.scanned_high_water == cursor):
        pass_boundary = _PassBoundary()
        for record, _segment, _offset in decoded:
            pass_boundary.observe(record)
        return pass_boundary.resolve(None)
    return find_account_bound_cutover()


def _advance_admission_summary(conn, boundary, excluded, cursor, target) -> None:
    """Extend the summary with one ingest cycle's exclusions (inside the cycle
    transaction). A row first created mid-journal is not complete. An idle
    cycle that changes nothing writes nothing."""
    before = _read_admission_summary(conn)
    summary = before
    if summary is None:
        summary = AdmissionSummary()
        if cursor is None:
            summary.complete_through = (None, 0)
    else:
        summary = _dc_replace(
            summary, family_counts=dict(summary.family_counts))
    summary.cutover_id = (
        None if boundary is None else _lib_account_protocol.CUTOVER_OP_ID)
    summary.boundary = boundary
    summary.revision_id = (
        None if boundary is None or boundary.revision is None
        else _lib_account_protocol.REVISION_OP_ID)
    summary.revision3_id = (
        None if boundary is None or boundary.revision3 is None
        else _lib_account_protocol.REVISION3_OP_ID)
    summary.extend(excluded)
    summary.scanned_high_water = target
    if summary.complete_through is not None:
        summary.complete_through = target
    if summary == before:
        return
    _write_admission_summary(conn, summary)


def run_epoch_transition(*, claude_json_path=None) -> str:
    """The account epoch-transition coordinator (spec §2). Resolve the cutover
    identity, check/append the canonical cutover op, THEN rebuild — in that exact
    order, so the op is inside the rebuild's input. Returns the resolved
    ``claude_legacy_account``. Exposed for tests; the epoch-mismatch path calls
    it under the maintenance + ingest locks, and the rebuild's common cutover
    preserves the old index only after the replacement is validated.

    #825/#832 (spec C3/F1; Codex fix-round-1 Q1): the rebuild runs the shared
    derivation-completion step. Every recorder appends its raw observation
    BEFORE its ingest opens the index, so the tick whose open discovered the
    mismatch left an admitted reading no current binary derived, and a
    previous-release ingest may have derived current readings unstamped (its
    decisions are excluded). The replaced index's applied cursor proves
    neither, so completion replays from the derivation frontier only a
    current index can certify, else from the cutover."""
    claude_key = _resolve_claude_cutover_identity(claude_json_path)
    recorded = append_accounts_cutover_op(claude_key)
    rebuild_stats_index(context=RebuildContext(trigger="epoch-transition"),
                        complete_derivation=True)
    return recorded
