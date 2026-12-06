"""macOS FSEvents through stdlib ``ctypes`` (#789/#863 spec D1, §5.1).

The discovery producer's mechanism: one device-relative stream per root
(``FSEventStreamCreateRelativeToDevice``, the form whose stored event ids the
SDK documents as resumable "as long as its UUID matches what you stored"),
every stream of a process scheduled on ONE CFRunLoop thread.

- Every CoreServices call (create, schedule, start, flush, latest id, stop,
  invalidate, release) is issued on that run-loop thread; other threads
  submit a call and wait for it. The C callback only copies each event
  (path, flags, id, inode) and enqueues the batch onto one bounded queue
  shared by every stream of the process (65,536 events). A batch that does
  not fit is dropped whole and counted: overflow is loss for every provider.
- Streams are created with ``FileEvents | UseCFTypes | UseExtendedData |
  NoDefer | WatchRoot | FullHistory`` and a 1.0 s latency. The run loop
  waits in ``CFRunLoopRunInMode`` with a 1.0 s timeout and stamps a
  monotonic heartbeat on every pass; submitted calls wake it through
  ``CFRunLoopStop``.
- A device-relative stream watches, and reports, paths relative to its
  device's mount point. Each `RootBinding` records the root's own
  device-relative spelling (``getattrlist`` ``ATTR_CMNEXT_RELPATH``), the
  stream watches that spelling, and every delivered path that begins with
  it, component by component, is translated to the root's canonical
  spelling. The translation is string-only, so a removed file routes like
  an existing one.
- ``st_dev`` is assigned at mount and reused, so it is never a volume
  identity: `RootBinding.volume_uuid` is ``getattrlist`` ``ATTR_VOL_UUID``
  on the volume's mount point (a short reply is ``None``), and
  `RootBinding.history_uuid` is ``FSEventsCopyUUIDForDevice`` (the FSEvents
  database; ``None`` means no history).

`available()` is false off macOS, under the hidden test seam
``CCTALLY_DISCOVERY_MECHANISM=unavailable``, or when a symbol does not
resolve; every caller then takes today's fallback. Tests replace the OS with
`set_backend` (see ``tests/_fake_fsevents.py``). Nothing here logs a path.
"""
from __future__ import annotations

import collections
import ctypes
import dataclasses
import os
import platform
import sys
import threading
import time
from typing import Callable, Protocol, Sequence

#: ``kFSEventStreamEventIdSinceNow``.
SINCE_NOW = 0xFFFFFFFFFFFFFFFF
#: The shared callback queue's bound, in events (spec D1).
QUEUE_BOUND = 65536
#: The stream latency (spec D1).
DEFAULT_LATENCY = 1.0
#: ``CFRunLoopRunInMode``'s timeout (spec §5.1).
RUN_LOOP_TIMEOUT = 1.0
#: The boot volume group's mount points (spec §5.1).
BOOT_MOUNTS = frozenset({"/", "/System/Volumes/Data"})

_CREATE_FLAGS = (
    0x00000010    # FileEvents
    | 0x00000001  # UseCFTypes
    | 0x00000040  # UseExtendedData
    | 0x00000002  # NoDefer
    | 0x00000004  # WatchRoot
    | 0x00000080  # FullHistory (macOS 10.15+)
)

#: Event flag bits and their names: the SDK's, without the ``kFSEventStream
#: EventFlag``/``Item`` prefix, in snake case.
FLAG_NAMES = {
    0x00000001: "must_scan_subdirs",
    0x00000002: "user_dropped",
    0x00000004: "kernel_dropped",
    0x00000008: "ids_wrapped",
    0x00000010: "history_done",
    0x00000020: "root_changed",
    0x00000040: "mount",
    0x00000080: "unmount",
    0x00000100: "created",
    0x00000200: "removed",
    0x00000400: "inode_meta",
    0x00000800: "renamed",
    0x00001000: "modified",
    0x00002000: "finder_info",
    0x00004000: "change_owner",
    0x00008000: "xattr",
    0x00010000: "is_file",
    0x00020000: "is_dir",
    0x00040000: "is_symlink",
    0x00080000: "own_event",
    0x00100000: "is_hardlink",
    0x00200000: "is_last_hardlink",
    0x00400000: "cloned",
}
_FLAG_BITS = {name: bit for bit, name in FLAG_NAMES.items()}


def flags_from_bits(bits: int) -> "frozenset[str]":
    return frozenset(name for bit, name in FLAG_NAMES.items() if bits & bit)


def bits_from_flags(flags) -> int:
    value = 0
    for name in flags:
        value |= _FLAG_BITS[name]
    return value


@dataclasses.dataclass(frozen=True)
class RootBinding:
    """A root's volume binding, for the root or its nearest existing
    ancestor (``canonical`` is the path actually watched).

    ``volume_uuid`` identifies the volume (``ATTR_VOL_UUID``), so a remount
    with a new ``st_dev`` keeps it; ``history_uuid`` identifies the volume's
    FSEvents database (``None``: no history)."""

    st_dev: int
    volume_uuid: "str | None"
    spelling: str
    canonical: str
    boot_volume: bool
    history_uuid: "str | None" = None


@dataclasses.dataclass(frozen=True)
class Event:
    """One delivered event. ``path`` is canonical (``""`` for a control
    event outside the watched spelling); ``event_id`` is 0 for the ids
    FSEvents does not assign (``RootChanged``, ``HistoryDone``)."""

    path: str
    flags: "frozenset[str]"
    event_id: int
    inode: "int | None"


class StreamHandle(Protocol):
    """A backend stream. Delivery calls the ``deliver`` callable it was
    opened with, with a list of raw ``(device_path, flag_bits, event_id,
    inode)`` tuples."""

    def start(self) -> bool: ...
    def flush_sync(self) -> None: ...
    def latest_event_id(self) -> int: ...
    def stop(self) -> None: ...
    def heartbeat_at(self) -> "float | None": ...


class Backend(Protocol):
    """The injectable seam between this module and the OS."""

    def available(self) -> bool: ...
    def device_of(self, path: str) -> int: ...
    def mount_point_of(self, path: str) -> str: ...
    def volume_uuid(self, mount_point: str) -> "str | None": ...
    def relpath(self, path: str) -> "str | None": ...
    def history_uuid(self, dev: int) -> "str | None": ...
    def current_event_id(self) -> int: ...
    def boot_session(self) -> str: ...
    def mount_points(self) -> "list[str]": ...
    def boot_mount(self, mount_point: str) -> bool: ...
    def open_stream(self, dev: int, spelling: str, since: int,
                    latency: float,
                    deliver: "Callable[[list], None]") -> "StreamHandle | None":
        ...


# ── the shared bounded queue ────────────────────────────────────────────────

class _SharedQueue:
    """One bounded queue for every stream of a process: per-stream deques
    under one event budget. A batch that does not fit is dropped whole and
    counted, because a partial batch would hide which events were lost."""

    def __init__(self, bound: int = QUEUE_BOUND):
        self.bound = bound
        self.lock = threading.Lock()
        self.queued = 0
        self.dropped = 0
        self.buckets: "dict[int, collections.deque]" = {}

    def offer(self, key: int, batch: list) -> None:
        with self.lock:
            bucket = self.buckets.get(key)
            if bucket is None:
                return
            if self.queued + len(batch) > self.bound:
                self.dropped += 1
                return
            bucket.extend(batch)
            self.queued += len(batch)

    def lose(self) -> None:
        """Count a batch lost before it could be queued (a failed callback):
        every stream reads it as an overflow, so it becomes a rescan."""
        with self.lock:
            self.dropped += 1

    def take(self, key: int, limit: int) -> list:
        out = []
        with self.lock:
            bucket = self.buckets.get(key)
            while bucket and len(out) < limit:
                out.append(bucket.popleft())
            self.queued -= len(out)
        return out

    def register(self, key: int) -> None:
        with self.lock:
            self.buckets[key] = collections.deque()

    def unregister(self, key: int) -> None:
        with self.lock:
            bucket = self.buckets.pop(key, None)
            if bucket:
                self.queued -= len(bucket)


_QUEUE = _SharedQueue()
_backend: "Backend | None" = None
_real: "Backend | None" = None
#: Called, on the delivery thread, after a batch reaches the shared queue (or
#: is counted lost), so the consumer of the queue can drain it at once
#: instead of on its next timed wait (#789 fix8 R-DURABLE). It must not block.
_delivery_notify: "Callable[[], None] | None" = None


def set_delivery_notify(notify: "Callable[[], None] | None") -> None:
    """Install (``None`` removes) the process's delivery notification: a
    non-blocking callable invoked after each delivered batch a stream kept,
    queued or counted lost. A batch its stream's filter discarded entirely
    notifies nothing. A raising notification never loses the batch."""
    global _delivery_notify
    _delivery_notify = notify


def _notify_delivered() -> None:
    notify = _delivery_notify
    if notify is None:
        return
    try:
        notify()
    except Exception:
        pass


def set_backend(backend: "Backend | None") -> None:
    """Install a backend (tests); ``None`` restores CoreServices. The shared
    queue is reset with it."""
    global _backend, _QUEUE
    _backend = backend
    _QUEUE = _SharedQueue()


def _get() -> "Backend":
    global _real
    if _backend is not None:
        return _backend
    if _real is None:
        _real = _CoreServicesBackend()
    return _real


def available() -> bool:
    """Whether the mechanism can be used at all in this process."""
    if os.environ.get("CCTALLY_DISCOVERY_MECHANISM", "") == "unavailable":
        return False
    try:
        return bool(_get().available())
    except Exception:
        return False


def current_event_id() -> int:
    """``FSEventsGetCurrentEventId``: the system-wide event counter."""
    return int(_get().current_event_id())


def boot_session() -> str:
    """``kern.bootsessionuuid``."""
    return str(_get().boot_session())


def _strip(path: str) -> str:
    return path.strip("/")


def _below(child: str, parent: str) -> bool:
    """Component-wise: ``child`` lies strictly below ``parent``."""
    parent = parent.rstrip("/")
    return child != parent and child.startswith(parent + "/")


def mounts_below(paths: "Sequence[str]") -> "list[str]":
    """Mount points strictly below any of ``paths`` (child mounts)."""
    roots = [os.path.realpath(os.fspath(p)) for p in paths]
    out = []
    for mount in _get().mount_points():
        if any(_below(mount, root) for root in roots) and mount not in out:
            out.append(mount)
    return out


def root_binding(path: str) -> RootBinding:
    """The binding of ``path``, or of its nearest existing ancestor."""
    backend = _get()
    current = os.path.realpath(os.fspath(path))
    while True:
        try:
            dev = backend.device_of(current)
            break
        except (FileNotFoundError, NotADirectoryError):
            parent = os.path.dirname(current)
            if parent == current:
                raise
            current = parent
    mount = backend.mount_point_of(current)
    spelling = backend.relpath(current)
    if spelling is None:
        rel = os.path.relpath(current, mount) if current != mount else ""
        spelling = "/" + ("" if rel == "." else rel)
    return RootBinding(
        st_dev=int(dev), volume_uuid=backend.volume_uuid(mount),
        spelling=spelling, canonical=current,
        boot_volume=bool(backend.boot_mount(mount)),
        history_uuid=backend.history_uuid(int(dev)))


def translate(binding: RootBinding, device_path: str) -> "str | None":
    """A delivered device-relative path in ``binding``'s canonical spelling,
    or ``None`` when it does not begin with the watched spelling."""
    watched = _strip(binding.spelling)
    path = _strip(device_path)
    canonical = binding.canonical.rstrip("/") or "/"
    if not watched:
        return canonical if not path else (
            canonical.rstrip("/") + "/" + path)
    if path == watched:
        return canonical
    if path.startswith(watched + "/"):
        return canonical.rstrip("/") + path[len(watched):]
    return None


_CONTROL = frozenset({"must_scan_subdirs", "user_dropped", "kernel_dropped",
                      "ids_wrapped", "history_done", "root_changed", "mount",
                      "unmount"})


class Stream:
    """One root's device-relative stream (spec §5.1).

    ``keep(path, flags)``, when given, runs on the delivery callback for
    each event in its canonical spelling: an event it rejects is never
    queued (it costs no queue budget and can cause no overflow). A control
    event outside the watched spelling is offered with ``path`` ``""``."""

    def __init__(self, binding: RootBinding, since: int,
                 latency: float = DEFAULT_LATENCY, *,
                 keep: "Callable[[str, frozenset], bool] | None" = None):
        self.binding = binding
        self.since = int(since)
        self.latency = float(latency)
        self._keep = keep
        self._handle: "StreamHandle | None" = None
        self._key = id(self)
        self._history_done = self.since == SINCE_NOW
        self._queue = _QUEUE
        self._dropped_seen = self._queue.dropped
        self._started = False

    def _deliver(self, batch: "list | None") -> None:
        """The backend's delivery callable. ``None`` reports a batch the
        backend failed to copy: it is counted as a drop, never silently
        lost (#789 CR9)."""
        if batch is None:
            self._queue.lose()
            _notify_delivered()
            return
        try:
            if self._keep is not None:
                batch = [item for item in batch if self._wanted(item)]
                if not batch:
                    return
            self._queue.offer(self._key, batch)
        except Exception:
            self._queue.lose()
        _notify_delivered()

    def _wanted(self, item) -> bool:
        device_path, bits, _event_id, _inode = item
        flags = flags_from_bits(int(bits))
        path = translate(self.binding, device_path)
        if path is None:
            if not flags & _CONTROL:
                return False
            path = ""
        return bool(self._keep(path, flags))

    def start(self) -> bool:
        """Create, schedule and start the stream; False on any failure."""
        self._queue.register(self._key)
        self._dropped_seen = self._queue.dropped
        try:
            handle = _get().open_stream(
                self.binding.st_dev, self.binding.spelling, self.since,
                self.latency, self._deliver)
            ok = handle is not None and bool(handle.start())
        except Exception:
            handle, ok = None, False
        if not ok:
            if handle is not None:
                try:
                    handle.stop()
                except Exception:
                    pass
            self._queue.unregister(self._key)
            return False
        self._handle = handle
        self._started = True
        return True

    def drain(self, max_events: int) -> "list[Event]":
        """Up to ``max_events`` delivered events, in delivery order."""
        out = []
        for device_path, bits, event_id, inode in self._queue.take(
                self._key, max_events):
            flags = flags_from_bits(int(bits))
            if "history_done" in flags:
                self._history_done = True
            path = translate(self.binding, device_path)
            if path is None:
                if not flags & _CONTROL:
                    continue
                path = ""
            out.append(Event(path, flags, int(event_id),
                             None if inode is None else int(inode)))
        return out

    def history_done(self) -> bool:
        """True once ``HistoryDone`` was drained (always, for SINCE_NOW)."""
        return self._history_done

    def flush_sync(self) -> None:
        if self._handle is not None:
            self._handle.flush_sync()

    def overflowed(self) -> bool:
        """Whether the shared queue dropped a batch since the last call."""
        dropped = self._queue.dropped
        seen, self._dropped_seen = self._dropped_seen, dropped
        return dropped > seen

    def latest_event_id(self) -> "int | None":
        """``FSEventStreamGetLatestEventId``; ``None`` while a SINCE_NOW
        stream has delivered nothing."""
        if self._handle is None:
            return None
        value = int(self._handle.latest_event_id())
        return None if value == SINCE_NOW else value

    def heartbeat_at(self) -> "float | None":
        """The run-loop thread's last monotonic stamp."""
        if self._handle is None:
            return None
        return self._handle.heartbeat_at()

    def stop(self) -> None:
        handle, self._handle = self._handle, None
        if handle is not None:
            try:
                handle.stop()
            except Exception:
                pass
        if self._started:
            self._queue.unregister(self._key)
            self._started = False


# ── the CoreServices backend ────────────────────────────────────────────────

class _Statfs(ctypes.Structure):
    """``struct statfs`` in its 64-bit-inode layout."""

    _fields_ = [
        ("f_bsize", ctypes.c_uint32), ("f_iosize", ctypes.c_int32),
        ("f_blocks", ctypes.c_uint64), ("f_bfree", ctypes.c_uint64),
        ("f_bavail", ctypes.c_uint64), ("f_files", ctypes.c_uint64),
        ("f_ffree", ctypes.c_uint64), ("f_fsid", ctypes.c_int32 * 2),
        ("f_owner", ctypes.c_uint32), ("f_type", ctypes.c_uint32),
        ("f_flags", ctypes.c_uint32), ("f_fssubtype", ctypes.c_uint32),
        ("f_fstypename", ctypes.c_char * 16),
        ("f_mntonname", ctypes.c_char * 1024),
        ("f_mntfromname", ctypes.c_char * 1024),
        ("f_flags_ext", ctypes.c_uint32), ("f_reserved", ctypes.c_uint32 * 7),
    ]


class _Attrlist(ctypes.Structure):
    _fields_ = [
        ("bitmapcount", ctypes.c_ushort), ("reserved", ctypes.c_uint16),
        ("commonattr", ctypes.c_uint32), ("volattr", ctypes.c_uint32),
        ("dirattr", ctypes.c_uint32), ("fileattr", ctypes.c_uint32),
        ("forkattr", ctypes.c_uint32),
    ]


_ATTR_BIT_MAP_COUNT = 5
_ATTR_VOL_INFO = 0x80000000
_ATTR_VOL_UUID = 0x00040000
_ATTR_CMNEXT_RELPATH = 0x00000004
_FSOPT_ATTR_CMN_EXTENDED = 0x00000020
_MNT_NOWAIT = 2
_UTF8 = 0x08000100
_SINT64 = 4


class _CoreServicesBackend:
    """The real backend. Libraries load lazily, so importing this module
    off macOS costs nothing and `available()` reports False there."""

    def __init__(self):
        self._lock = threading.Lock()
        self._loaded: "bool | None" = None
        self._loop_thread: "threading.Thread | None" = None
        self._loop_ref = None
        self._loop_ready = threading.Event()
        self._commands: "collections.deque" = collections.deque()
        self._streams = 0
        self._heartbeat: "float | None" = None

    # binding ---------------------------------------------------------
    def _load(self) -> bool:
        with self._lock:
            if self._loaded is not None:
                return self._loaded
            try:
                self._bind()
                self._loaded = True
            except Exception:
                self._loaded = False
            return self._loaded

    def _bind(self) -> None:
        if sys.platform != "darwin":
            raise OSError("not macOS")
        V = ctypes.c_void_p
        CS = ctypes.cdll.LoadLibrary(
            "/System/Library/Frameworks/CoreServices.framework/CoreServices")
        CF = ctypes.cdll.LoadLibrary(
            "/System/Library/Frameworks/CoreFoundation.framework/"
            "CoreFoundation")
        libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
        self.CALLBACK = ctypes.CFUNCTYPE(
            None, V, V, ctypes.c_size_t, V, ctypes.POINTER(ctypes.c_uint32),
            ctypes.POINTER(ctypes.c_uint64))
        CF.CFStringCreateWithCString.restype = V
        CF.CFStringCreateWithCString.argtypes = [V, ctypes.c_char_p,
                                                 ctypes.c_uint32]
        CF.CFArrayCreate.restype = V
        CF.CFArrayCreate.argtypes = [V, ctypes.POINTER(V), ctypes.c_long, V]
        CF.CFRelease.argtypes = [V]
        CF.CFRunLoopGetCurrent.restype = V
        CF.CFRunLoopRunInMode.restype = ctypes.c_int32
        CF.CFRunLoopRunInMode.argtypes = [V, ctypes.c_double, ctypes.c_bool]
        CF.CFRunLoopStop.argtypes = [V]
        CF.CFStringGetCString.restype = ctypes.c_bool
        CF.CFStringGetCString.argtypes = [V, ctypes.c_char_p, ctypes.c_long,
                                          ctypes.c_uint32]
        CF.CFArrayGetValueAtIndex.restype = V
        CF.CFArrayGetValueAtIndex.argtypes = [V, ctypes.c_long]
        CF.CFDictionaryGetValue.restype = V
        CF.CFDictionaryGetValue.argtypes = [V, V]
        CF.CFNumberGetValue.restype = ctypes.c_bool
        CF.CFNumberGetValue.argtypes = [V, ctypes.c_int, V]
        CF.CFUUIDCreateString.restype = V
        CF.CFUUIDCreateString.argtypes = [V, V]
        CS.FSEventStreamCreateRelativeToDevice.restype = V
        CS.FSEventStreamCreateRelativeToDevice.argtypes = [
            V, self.CALLBACK, V, ctypes.c_int32, V, ctypes.c_uint64,
            ctypes.c_double, ctypes.c_uint32]
        CS.FSEventStreamScheduleWithRunLoop.argtypes = [V, V, V]
        CS.FSEventStreamStart.restype = ctypes.c_bool
        for name in ("FSEventStreamStart", "FSEventStreamStop",
                     "FSEventStreamInvalidate", "FSEventStreamRelease",
                     "FSEventStreamFlushSync",
                     "FSEventStreamGetLatestEventId"):
            getattr(CS, name).argtypes = [V]
        CS.FSEventStreamGetLatestEventId.restype = ctypes.c_uint64
        CS.FSEventsGetCurrentEventId.restype = ctypes.c_uint64
        CS.FSEventsGetCurrentEventId.argtypes = []
        CS.FSEventsCopyUUIDForDevice.restype = V
        CS.FSEventsCopyUUIDForDevice.argtypes = [ctypes.c_int32]
        suffix = "$INODE64" if platform.machine() == "x86_64" else ""
        statfs = libc["statfs" + suffix]
        statfs.argtypes = [ctypes.c_char_p, ctypes.POINTER(_Statfs)]
        getfsstat = libc["getfsstat" + suffix]
        getfsstat.argtypes = [V, ctypes.c_int, ctypes.c_int]
        getattrlist = libc.getattrlist
        getattrlist.argtypes = [ctypes.c_char_p, ctypes.POINTER(_Attrlist),
                                V, ctypes.c_size_t, ctypes.c_uint32]
        libc.sysctlbyname.argtypes = [ctypes.c_char_p, V,
                                      ctypes.POINTER(ctypes.c_size_t), V,
                                      ctypes.c_size_t]
        self.CS, self.CF, self.libc = CS, CF, libc
        self.statfs, self.getfsstat, self.getattrlist = (
            statfs, getfsstat, getattrlist)
        self.mode = V.in_dll(CF, "kCFRunLoopDefaultMode")
        self.array_callbacks = V.in_dll(CF, "kCFTypeArrayCallBacks")
        self.key_path = CF.CFStringCreateWithCString(None, b"path", _UTF8)
        self.key_inode = CF.CFStringCreateWithCString(None, b"fileID", _UTF8)

    def available(self) -> bool:
        return self._load()

    def _cfstring(self, ref) -> str:
        buf = ctypes.create_string_buffer(4096)
        if ref and self.CF.CFStringGetCString(ref, buf, 4096, _UTF8):
            return buf.value.decode("utf-8", "surrogateescape")
        return ""

    # volume queries --------------------------------------------------
    def device_of(self, path: str) -> int:
        return os.stat(path).st_dev

    def mount_point_of(self, path: str) -> str:
        self._require()
        info = _Statfs()
        if self.statfs(os.fsencode(path), ctypes.byref(info)) != 0:
            err = ctypes.get_errno()
            raise OSError(err, os.strerror(err))
        return os.fsdecode(info.f_mntonname)

    def volume_uuid(self, mount_point: str) -> "str | None":
        self._require()
        attrs = _Attrlist(_ATTR_BIT_MAP_COUNT, 0, 0,
                          _ATTR_VOL_INFO | _ATTR_VOL_UUID, 0, 0, 0)
        buf = ctypes.create_string_buffer(64)
        if self.getattrlist(os.fsencode(mount_point), ctypes.byref(attrs),
                            buf, len(buf), 0) != 0:
            return None
        length = ctypes.c_uint32.from_buffer(buf, 0).value
        if length < 4 + 16:
            return None        # a short reply proves no identity
        return buf.raw[4:20].hex().upper()

    def relpath(self, path: str) -> "str | None":
        self._require()
        attrs = _Attrlist(_ATTR_BIT_MAP_COUNT, 0, 0, 0, 0, 0,
                          _ATTR_CMNEXT_RELPATH)
        size = 4096 + 16
        buf = ctypes.create_string_buffer(size)
        if self.getattrlist(os.fsencode(path), ctypes.byref(attrs), buf,
                            size, _FSOPT_ATTR_CMN_EXTENDED) != 0:
            return None
        length = ctypes.c_uint32.from_buffer(buf, 0).value
        if length < 12 or length > size:
            return None
        offset = ctypes.c_int32.from_buffer(buf, 4).value
        count = ctypes.c_uint32.from_buffer(buf, 8).value
        start = 4 + offset
        if offset <= 0 or start + count > length:
            return None
        return os.fsdecode(buf.raw[start:start + count].rstrip(b"\0"))

    def history_uuid(self, dev: int) -> "str | None":
        self._require()
        ref = self.CS.FSEventsCopyUUIDForDevice(_dev32(dev))
        if not ref:
            return None
        text = self.CF.CFUUIDCreateString(None, ref)
        try:
            return self._cfstring(text) or None
        finally:
            if text:
                self.CF.CFRelease(text)
            self.CF.CFRelease(ref)

    def current_event_id(self) -> int:
        self._require()
        return int(self.CS.FSEventsGetCurrentEventId())

    def boot_session(self) -> str:
        self._require()
        buf = ctypes.create_string_buffer(64)
        size = ctypes.c_size_t(len(buf))
        if self.libc.sysctlbyname(b"kern.bootsessionuuid", buf,
                                  ctypes.byref(size), None, 0) != 0:
            return ""
        return buf.value.decode("ascii", "replace")

    def mount_points(self) -> "list[str]":
        self._require()
        count = self.getfsstat(None, 0, _MNT_NOWAIT)
        if count <= 0:
            return []
        table = (_Statfs * (count + 8))()
        count = self.getfsstat(table, ctypes.sizeof(table), _MNT_NOWAIT)
        return [os.fsdecode(table[i].f_mntonname) for i in range(max(count, 0))]

    def boot_mount(self, mount_point: str) -> bool:
        return mount_point in BOOT_MOUNTS

    def _require(self) -> None:
        if not self._load():
            raise OSError("FSEvents unavailable")

    # the run loop ----------------------------------------------------
    def _call(self, fn):
        """Run ``fn`` on the run-loop thread and return its result.

        The command is queued under the lock the loop checks before it
        exits, so the loop either runs it or has already exited, and then
        `_ensure_loop` starts a new one. The loop is woken only under that
        lock (`_wake`)."""
        if threading.current_thread() is self._loop_thread:
            return fn()
        done = threading.Event()
        box: dict = {}

        def command():
            try:
                box["value"] = fn()
            except BaseException as exc:          # re-raised on the caller
                box["error"] = exc
            finally:
                done.set()

        with self._lock:
            self._commands.append(command)
        while True:
            self._ensure_loop()
            self._wake()
            if done.wait(RUN_LOOP_TIMEOUT * 2):
                break
        if "error" in box:
            raise box["error"]
        return box.get("value")

    def _wake(self) -> None:
        """Stop the loop's current wait. Only under the lock: the loop
        thread withdraws its reference under the same lock before it exits
        and frees its run loop, so a reference read and used outside the
        lock can wake a freed run loop (a SIGTRAP in CFRunLoopWakeUp,
        #789 fix5)."""
        with self._lock:
            ref = self._loop_ref
            if ref is not None:
                self.CF.CFRunLoopStop(ref)

    def _ensure_loop(self) -> None:
        with self._lock:
            if self._loop_thread is not None and self._loop_thread.is_alive():
                return
            self._loop_ready.clear()
            self._loop_thread = threading.Thread(
                target=self._run_loop, name="cctally-fsevents", daemon=True)
            self._loop_thread.start()
        self._loop_ready.wait(5.0)

    def _run_loop(self) -> None:
        with self._lock:
            self._loop_ref = self.CF.CFRunLoopGetCurrent()
        self._heartbeat = time.monotonic()
        self._loop_ready.set()
        while True:
            while True:
                with self._lock:
                    command = (self._commands.popleft()
                               if self._commands else None)
                if command is None:
                    break
                command()
            self._heartbeat = time.monotonic()
            with self._lock:
                if self._streams == 0 and not self._commands:
                    self._loop_thread = None
                    self._loop_ref = None
                    return
            self.CF.CFRunLoopRunInMode(self.mode, RUN_LOOP_TIMEOUT, False)

    def heartbeat_at(self) -> "float | None":
        return self._heartbeat

    def open_stream(self, dev, spelling, since, latency, deliver):
        self._require()
        with self._lock:
            self._streams += 1
        handle = _CoreServicesStream(self, dev, spelling, since, latency,
                                     deliver)
        return handle

    def _released(self) -> None:
        with self._lock:
            self._streams -= 1
            ref = self._loop_ref
            if ref is not None:
                self.CF.CFRunLoopStop(ref)      # see `_wake`


def _dev32(dev: int) -> int:
    dev = int(dev) & 0xFFFFFFFF
    return dev - 0x100000000 if dev >= 0x80000000 else dev


class _CoreServicesStream:
    """One FSEventStream; every CoreServices call runs on the loop thread.
    The ctypes callback object is kept referenced for the stream's life."""

    def __init__(self, backend: _CoreServicesBackend, dev, spelling, since,
                 latency, deliver):
        self.backend = backend
        self.dev = dev
        self.spelling = spelling
        self.since = since
        self.latency = latency
        self.deliver = deliver
        self.ref = None
        self.array = None
        self.path_ref = None
        self.released = False
        self.callback = backend.CALLBACK(self._on_events)

    def _on_events(self, _stream, _info, count, paths, flags, ids):
        """Copy the batch and enqueue it; nothing else on this thread."""
        try:
            CF = self.backend.CF
            batch = []
            for i in range(count):
                item = CF.CFArrayGetValueAtIndex(paths, i)
                path_ref = CF.CFDictionaryGetValue(item, self.backend.key_path)
                inode = None
                number = CF.CFDictionaryGetValue(item, self.backend.key_inode)
                if number:
                    value = ctypes.c_int64()
                    if CF.CFNumberGetValue(number, _SINT64,
                                           ctypes.byref(value)):
                        inode = value.value
                batch.append((self.backend._cfstring(path_ref),
                              int(flags[i]), int(ids[i]), inode))
            self.deliver(batch)
        except Exception:
            # A batch that could not be copied is a loss, never a silent
            # one: it becomes an overflow, so a rescan (#789 CR9).
            try:
                self.deliver(None)
            except Exception:
                pass

    def start(self) -> bool:
        def create():
            b = self.backend
            self.path_ref = b.CF.CFStringCreateWithCString(
                None, os.fsencode(self.spelling), _UTF8)
            items = (ctypes.c_void_p * 1)(self.path_ref)
            self.array = b.CF.CFArrayCreate(
                None, items, 1, ctypes.addressof(b.array_callbacks))
            self.ref = b.CS.FSEventStreamCreateRelativeToDevice(
                None, self.callback, None, _dev32(self.dev), self.array,
                ctypes.c_uint64(self.since), self.latency, _CREATE_FLAGS)
            if not self.ref:
                return False
            b.CS.FSEventStreamScheduleWithRunLoop(
                self.ref, b.CF.CFRunLoopGetCurrent(), b.mode)
            return bool(b.CS.FSEventStreamStart(self.ref))
        return bool(self.backend._call(create))

    def flush_sync(self) -> None:
        if self.ref:
            self.backend._call(
                lambda: self.backend.CS.FSEventStreamFlushSync(self.ref))

    def latest_event_id(self) -> int:
        if not self.ref:
            return SINCE_NOW
        return int(self.backend._call(
            lambda: self.backend.CS.FSEventStreamGetLatestEventId(self.ref)))

    def heartbeat_at(self) -> "float | None":
        return self.backend.heartbeat_at()

    def stop(self) -> None:
        if self.released:
            return
        self.released = True

        def teardown():
            b = self.backend
            if self.ref:
                b.CS.FSEventStreamStop(self.ref)
                b.CS.FSEventStreamInvalidate(self.ref)
                b.CS.FSEventStreamRelease(self.ref)
                self.ref = None
            for ref in (self.array, self.path_ref):
                if ref:
                    b.CF.CFRelease(ref)
            self.array = self.path_ref = None
        try:
            self.backend._call(teardown)
        finally:
            self.backend._released()
