"""A deterministic FSEvents backend for `_lib_fsevents.set_backend` (#789).

Fake devices are real temporary directories that stand in for mount points;
everything else (device numbers, volume and history UUIDs, retained history,
event ids, boot sessions, child mounts, delivery) is scripted. Delivery is
synchronous: `emit` hands each event to every started stream that watches
it, through the same callable the CoreServices callback would call, so the
shared bounded queue and the translation in `_lib_fsevents.Stream` run
unchanged.

Two seams model the one-shot fence's delivery proof (#789 fix5 R-FENCE):
`in_flight` holds a write the kernel has seen but fseventsd has not yet
numbered (a replay and a flush cannot deliver it; the next event numbered
on ANY device can, since ids are system-wide and assigned in kernel-queue
order, which fix 6's cross-device probe measured), and a ``flush_sync`` on
a stream watching a fence marker directory (`FENCE_NAMES`) notices a
changed file there, standing in for the kernel reporting the marker
write. ``marker_blackhole`` makes those writes
never arrive. Fix 6 (R6-2) adds ``marker_lag`` (the first flushes of a
marker stream notice nothing) and ``foreign_markers`` (another caller's
marker write, delivered on a marker stream's first flush while writes
queued behind it in the kernel stay in flight). Fix 7 adds the delivery
lag fix 6 measured: ``emit(..., live_lag=k)`` (or ``in_flight(...,
live_lag=k)``) numbers the event and keeps it in its device's history, so
a stream started afterwards replays it, but a stream already running gets
it only on its k-th flush (`NEVER`: not at all); and
``withhold_history_done_for(stream)`` withholds one stream's
``HistoryDone``.

Fix 10 (R-HELDOPEN) adds `open_writer`: a writer that holds a real file open
for reading and writing across appends, as Codex holds a session's rollout.
FSEvents posts a file's content change only at the close of a written vnode
(a probe with the product's own stream saw no event for appends to a
held-open file until close), so an append through it creates no pending
event, no history entry and no event id: no flush, fence marker, replay or
producer restart can reveal it. Creating the file may emit once; closing a
written writer emits one ``modified``. It deliberately uses neither
`in_flight` nor ``live_lag``, either of which would let a later event or a
replay deliver the append.
"""
from __future__ import annotations

import dataclasses
import os

import _lib_fsevents as fse

_CHUNK = 10 ** 12          # one FullHistory chunk holds the whole history
#: The one-shot fence's marker directory name (in the data dir only, #789
#: fix7 R6-1).
FENCE_NAMES = (".discovery-fence",)
#: ``live_lag``: a running stream never gets the event (only a replay does).
NEVER = -1


@dataclasses.dataclass
class _Device:
    dev: int
    uuid: str
    mount: str
    history: bool
    boot_volume: bool
    history_uuid: "str | None"
    events: list = dataclasses.field(default_factory=list)


class _FakeStream:
    def __init__(self, fake: "FakeFSEvents", dev, spelling, since, deliver):
        self.fake = fake
        self.dev = dev
        self.watched = spelling.strip("/")
        self.since = since
        self.deliver = deliver
        fake.serials += 1
        self.serial = fake.serials
        self.started = False
        self.stopped = False
        self.dead = False
        self.delivered_max = 0
        self.beat = None
        self.flushes = 0
        self.fence_flushes = 0

    def watches(self, devpath: str, *, upward: bool = False) -> bool:
        if not self.watched:
            return True
        if devpath == self.watched or devpath.startswith(self.watched + "/"):
            return True
        return upward and (self.watched.startswith(devpath + "/")
                           or not devpath)

    def push(self, items) -> None:
        if self.dead or not self.started:
            return
        for _p, _f, event_id, _i in items:
            if event_id:
                self.delivered_max = max(self.delivered_max, event_id)
        self.deliver(list(items))

    def start(self) -> bool:
        if self.fake.fail_start:
            return False
        device = self.fake._device(self.dev)
        if device is None:
            return False
        self.started = True
        self.beat = self.fake.now
        self.fake.timeline.append(("start", self.serial))
        self.fake.streams.append(self)
        if self.since != fse.SINCE_NOW:
            first_chunk = (self.since // _CHUNK) * _CHUNK
            replay = [item for item in device.events
                      if item[2] > first_chunk and self.watches(item[0])]
            if self.fake.replay_by_path:
                # The real replay is coalesced per path and ordered by
                # path, not by id (#789 fix4 R-ORD probe).
                replay.sort(key=lambda item: item[0])
            if replay:
                self.push(replay)
            withhold = self.fake.withhold_history_done_for
            if not self.fake.withhold_history_done and not (
                    withhold is not None and withhold(self)):
                self.push([(self.watched, fse.bits_from_flags(
                    {"history_done"}), 0, None)])
        return True

    def flush_sync(self) -> None:
        self.flushes += 1
        if not self.dead and self.started:
            self.fake._notice_marker_writes(self)
            self.fake._deliver_lagged(self)

    def latest_event_id(self) -> int:
        if self.delivered_max:
            return self.delivered_max
        return self.since

    def heartbeat_at(self):
        if not self.dead:
            self.beat = self.fake.now
        return self.beat

    def stop(self) -> None:
        if self.started and not self.stopped:
            self.fake.timeline.append(("stop", self.serial))
        self.stopped = True
        self.dead = True
        if self in self.fake.streams:
            self.fake.streams.remove(self)


class FakeFSEvents:
    """The scripted backend (plan §6 T2 acceptance)."""

    def __init__(self):
        self.devices: "dict[int, _Device]" = {}
        self.spellings: "dict[str, str]" = {}
        self.child_mounts: "list[str]" = []
        self.event_id = 1000
        self.boot = "boot-1"
        self.boots = 1
        self.now = 0.0
        self.streams: "list[_FakeStream]" = []
        self.timeline: list = []
        self.serials = 0
        self.fail_start = False
        self.withhold_history_done = False
        self.replay_by_path = False
        self.inode = 500
        #: Writes the kernel saw that fseventsd has not numbered yet.
        self.pending: list = []
        #: Contents of files in watched extra directories, last noticed.
        self.noticed: "dict[str, bytes]" = {}
        self.marker_blackhole = False
        #: Flushes of a marker stream that notice nothing yet (fix 6).
        self.marker_lag = 0
        #: Other callers' marker events ``(path, flags)``, each delivered
        #: on the first flush of a stream over its directory, ahead of every
        #: write still in flight (fix 6 R6-2).
        self.foreign_markers: list = []
        #: Numbered events a running stream gets only on a later flush:
        #: ``[item, {stream serial: flushes left (NEVER: none)}]`` (fix 7).
        self.lagged: list = []
        #: ``stream -> bool``: whether that stream's start withholds its
        #: ``HistoryDone`` (fix 7).
        self.withhold_history_done_for = None

    # ── scripting ────────────────────────────────────────────────────
    def add_device(self, dev: int, uuid: str, mount_point, *,
                   history: bool = True, boot_volume: bool = False) -> None:
        mount = os.path.realpath(os.fspath(mount_point))
        os.makedirs(mount, exist_ok=True)
        self.devices[dev] = _Device(dev, uuid, mount, history, boot_volume,
                                    f"H-{uuid}" if history else None)

    def set_spelling(self, path, spelling: str) -> None:
        self.spellings[os.path.realpath(os.fspath(path))] = spelling

    def discard_history(self, dev: int) -> None:
        device = self.devices[dev]
        device.history_uuid = f"H-{device.uuid}-{self.event_id}"
        device.events.clear()

    def in_flight(self, path, flags, *, live_lag: int = 0) -> None:
        """A write at canonical ``path`` still on its way to fseventsd: no
        id yet, so no replay or flush delivers it; the next event emitted
        on any device numbers it first (the kernel queue is FIFO and ids
        are system-wide). ``live_lag`` is `emit`'s, applied then."""
        self.pending.append((os.fspath(path), frozenset(flags), live_lag))

    def _release_pending(self) -> None:
        held, self.pending = self.pending, []
        for path, flags, live_lag in held:
            self.emit(path, flags, live_lag=live_lag, release_pending=False)

    def _deliver_lagged(self, stream) -> None:
        """A flush of ``stream`` delivers the lagged events whose flush
        count for it has run out."""
        for entry in list(self.lagged):
            item, waiting = entry
            left = waiting.get(stream.serial)
            if left is None or left == NEVER:
                continue
            left -= 1
            if left > 0:
                waiting[stream.serial] = left
                continue
            del waiting[stream.serial]
            stream.push([item])
            if not waiting:
                self.lagged.remove(entry)

    def _notice_marker_writes(self, stream) -> None:
        """A flush on a stream watching a fence marker directory reports a
        new file there as created and a changed one as modified (the marker
        write reaching fseventsd, after every write still in flight on its
        device)."""
        device = self._device(stream.dev)
        if device is None:
            return
        name = os.path.basename(stream.watched)
        if not name.startswith(FENCE_NAMES):
            return
        directory = self._canonical(device, stream.watched)
        stream.fence_flushes += 1
        for item in list(self.foreign_markers):
            path, flags = item
            if os.path.dirname(path) == directory:
                self.foreign_markers.remove(item)
                self.emit(path, flags, release_pending=False)
        if self.marker_blackhole or stream.fence_flushes <= self.marker_lag:
            return
        try:
            names = sorted(os.listdir(directory))
        except OSError:
            return
        for name in names:
            path = os.path.join(directory, name)
            try:
                with open(path, "rb") as fh:
                    body = fh.read()
            except OSError:
                continue
            if self.noticed.get(path) == body:
                continue
            flags = ({"modified", "is_file"} if path in self.noticed
                     else {"created", "is_file"})
            self.noticed[path] = body
            self.emit(path, flags)

    def _canonical(self, device, spelling: str) -> str:
        for canonical, spelled in self.spellings.items():
            if spelled.strip("/") == spelling:
                return canonical
        return os.path.join(device.mount, spelling) if spelling else (
            device.mount)

    def emit(self, path, flags, *, event_id=None, inode=None,
             release_pending=True, live_lag: int = 0) -> int:
        """One event at canonical ``path``; returns its id (0 for the
        flags FSEvents gives no id). ``release_pending=False``: an event
        numbered ahead of the writes still in flight. ``live_lag`` > 0: a
        stream already running gets it only on its ``live_lag``-th flush
        (`NEVER`: not at all), while a stream started later replays it."""
        flags = frozenset(flags)
        path = os.fspath(path)
        if self.pending and release_pending:
            self._release_pending()
        if flags & {"root_changed", "history_done"}:
            event_id = 0
        elif event_id is None:
            self.event_id += 1
            event_id = self.event_id
        else:
            self.event_id = max(self.event_id, event_id)
        device = self._device_for(path)
        if device is None:
            return event_id
        devpath = self._devpath(device, path)
        if inode is None and "is_file" in flags:
            self.inode += 1
            inode = self.inode
        item = (devpath, fse.bits_from_flags(flags), event_id, inode)
        if device.history and event_id:
            device.events.append(item)
        upward = bool(flags & {"root_changed"})
        waiting = {}
        for stream in list(self.streams):
            if stream.dev == device.dev and stream.watches(devpath,
                                                           upward=upward):
                if live_lag:
                    waiting[stream.serial] = live_lag
                else:
                    stream.push([item])
        if waiting:
            self.lagged.append([item, waiting])
        return event_id

    def open_writer(self, path, *, create: bool = True,
                    emit_create: bool = True) -> "HeldOpenWriter":
        """Open ``path`` for appending and hold it open (fix 10). With
        ``create`` the file is created (truncated) and, with
        ``emit_create``, its creation emits one ``created`` event; an
        existing file reopened (``create=False``) emits nothing."""
        return HeldOpenWriter(self, os.fspath(path), create=create,
                              emit_create=emit_create)

    def deliver_raw(self, stream_index: int, items) -> None:
        self.streams[stream_index].push(items)

    def reboot(self, *, unclean: bool) -> None:
        self.boots += 1
        self.boot = f"boot-{self.boots}"
        for stream in list(self.streams):
            stream.stop()
        if unclean:
            # Ids keep rising across a boot; history is retained.
            self.event_id += 7

    def remount(self, old_dev: int, new_dev: int) -> None:
        device = self.devices.pop(old_dev)
        for stream in list(self.streams):
            if stream.dev == old_dev:
                stream.push([(stream.watched, fse.bits_from_flags(
                    {"unmount"}), self._next(), None)])
                stream.dead = True
        device.dev = new_dev
        self.devices[new_dev] = device

    def mount_below(self, path) -> None:
        real = os.path.realpath(os.fspath(path))
        os.makedirs(real, exist_ok=True)
        self.child_mounts.append(real)
        self.emit(real, {"mount", "is_dir"})

    def drop(self, kind: str, path=None) -> None:
        """``user_dropped``/``kernel_dropped``/``ids_wrapped`` on ``path``,
        or ``overflow``: a batch of 65,537 events to the first stream."""
        if kind == "overflow":
            stream = self.streams[0]
            stream.push([(stream.watched, fse.bits_from_flags({"modified"}),
                          self._next(), None)] * (fse.QUEUE_BOUND + 1))
            return
        flags = {kind, "must_scan_subdirs"} if kind != "ids_wrapped" else {
            kind}
        self.emit(path, flags)

    def advance_ids(self, n: int) -> None:
        self.event_id += n

    def stall(self) -> None:
        """Every live stream's run loop stops beating and delivering."""
        for stream in self.streams:
            stream.heartbeat_at()
            stream.dead = True
        self.now += fse.RUN_LOOP_TIMEOUT * 6

    def _next(self) -> int:
        self.event_id += 1
        return self.event_id

    # ── lookup ───────────────────────────────────────────────────────
    def _device(self, dev):
        return self.devices.get(dev)

    def _device_for(self, path: str):
        best = None
        for device in self.devices.values():
            if path == device.mount or path.startswith(device.mount + "/"):
                if best is None or len(device.mount) > len(best.mount):
                    best = device
        return best

    def _devpath(self, device: _Device, path: str) -> str:
        best = None
        for canonical in self.spellings:
            if path == canonical or path.startswith(canonical + "/"):
                if best is None or len(canonical) > len(best):
                    best = canonical
        if best is not None:
            return (self.spellings[best].strip("/") + path[len(best):]).strip(
                "/")
        return path[len(device.mount):].strip("/")

    # ── the Backend protocol ─────────────────────────────────────────
    def available(self) -> bool:
        return True

    def device_of(self, path: str) -> int:
        if not os.path.lexists(path):
            raise FileNotFoundError(path)
        device = self._device_for(path)
        if device is None:
            raise FileNotFoundError(path)
        return device.dev

    def mount_point_of(self, path: str) -> str:
        return self._device_for(path).mount

    def volume_uuid(self, mount_point: str):
        for device in self.devices.values():
            if device.mount == mount_point:
                return device.uuid
        return None

    def relpath(self, path: str):
        device = self._device_for(path)
        return "/" + self._devpath(device, path)

    def history_uuid(self, dev: int):
        device = self.devices.get(dev)
        return None if device is None else device.history_uuid

    def current_event_id(self) -> int:
        return self.event_id

    def boot_session(self) -> str:
        return self.boot

    def mount_points(self):
        return [d.mount for d in self.devices.values()] + self.child_mounts

    def boot_mount(self, mount_point: str) -> bool:
        return any(d.mount == mount_point and d.boot_volume
                   for d in self.devices.values())

    def open_stream(self, dev, spelling, since, latency, deliver):
        return _FakeStream(self, dev, spelling, since, deliver)


class HeldOpenWriter:
    """A descriptor held open across appends (`FakeFSEvents.open_writer`).

    ``write`` appends real bytes and flushes them to the file (another
    reader sees them at once) without touching the fake: no event, no
    pending write, no history entry, no id. ``close`` emits one
    ``modified`` when anything was written since opening."""

    def __init__(self, fake: FakeFSEvents, path: str, *, create: bool,
                 emit_create: bool):
        self.fake = fake
        self.path = path
        self.dirty = False
        self.closed = False
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self._fh = open(path, "wb" if create else "ab")
        if create and emit_create:
            fake.emit(path, {"created", "is_file"})

    def write(self, data) -> None:
        if isinstance(data, str):
            data = data.encode("utf-8")
        self._fh.write(data)
        self._fh.flush()
        os.fsync(self._fh.fileno())
        self.dirty = True

    def close(self) -> "int | None":
        """Close; returns the ``modified`` event's id when one was
        emitted."""
        if self.closed:
            return None
        self.closed = True
        self._fh.close()
        if self.dirty:
            return self.fake.emit(self.path, {"modified", "is_file"})
        return None
