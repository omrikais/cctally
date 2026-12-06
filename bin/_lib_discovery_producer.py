"""The discovery producer and the one-shot fence (#789/#863 spec §5.3, §5.4).

The producer turns FSEvents batches (`_lib_fsevents`) into registry records
(`_lib_ingest_frontier.write_registry`): change records for sources, rescan
records whenever a full walk is needed, and per-root watermarks in the
discovery file's coverage. `catch_up` gives a one-shot caller a fence over
its own roots. Both map events with the same `map_events`, so the producer,
the one-shot replay and the walks (through the shared source predicate)
cannot disagree about what a source is or what needs a walk.

Nothing here starts on its own: a caller (a dashboard holder, a one-shot)
constructs a `Producer` or calls `catch_up`. No path, account identity,
volume UUID or exception text leaves this module except into the registry,
which is private state; `Producer.diagnostics` carries closed keys, counts
and booleans only (spec §11).
"""
from __future__ import annotations

import dataclasses
import fcntl
import os
import stat
import time
from typing import Callable, Iterable, Mapping, Sequence

import _lib_codex_rollout_container as _rc
import _lib_fsevents as _fse
import _lib_ingest_frontier as _frontier
import _lib_source_predicate as _sp

#: Roles a producer runs as.
ROLE_HOLDER = "holder"
ROLE_ONESHOT = "oneshot"
ROLES = frozenset({ROLE_HOLDER, ROLE_ONESHOT})

#: A directory expansion larger than this records ``directory_overflow``.
EXPANSION_CAP = 2000
#: Holder upkeep cadence (spec §5.3): at least this often.
UPKEEP_INTERVAL_S = 60.0
#: A stream whose run-loop heartbeat is older than this is stalled.
STALL_THRESHOLD_S = 5.0
#: The root watchdog runs at most this often.
WATCHDOG_INTERVAL_S = 60.0
#: An observer accepts a holder's heartbeat at most this old (spec §5.4).
HEARTBEAT_FRESH_S = 120.0
#: A one-shot retries a lease held by another one-shot this often.
LEASE_RETRY_S = 0.010
#: Events taken from a stream's queue per drain call; a pump drains each
#: stream to empty in batches of this size.
DRAIN_BATCH = 4096
#: A release flushes, drains and publishes within this budget (seconds); the
#: dashboard's shutdown join is longer (#789 CR14).
RELEASE_BUDGET_S = 3.0
#: Records a failed publication keeps for the next one; past it, the kept
#: change records become one ``dropped`` rescan per provider (#789 CR5).
RETAIN_CAP = 20_000
#: The one-shot fence's only marker directory, in the data dir whatever
#: device it is on (#789 fix5 R-FENCE, fix7 R6-1). Each call creates one
#: marker file there, named ``<FENCE_MARKER_PREFIX><pid>-<random hex>``, and
#: unlinks it (fix6 R6-2).
FENCE_DIRNAME = ".discovery-fence"
FENCE_MARKER_PREFIX = "f-"
#: A call unlinks at most this many leftovers older than `FENCE_STALE_S`
#: from the marker directory (a crashed caller's marker files).
FENCE_SWEEP_CAP = 16
FENCE_STALE_S = 60.0

_CHANGE_FLAGS = frozenset(_frontier.CHANGE_EVENTS)
_DROP_FLAGS = frozenset({"user_dropped", "kernel_dropped"})
_FLAG_FIRST = frozenset({"root_changed", "history_done", "mount", "unmount"})
_NO_ID = frozenset({"root_changed", "history_done"})
#: Flags that make an event a directory event: ``must_scan_subdirs`` is one
#: with or without ItemIsDir, which a coalesced event may lack (spec M8c).
_DIR_FLAGS = frozenset({"is_dir", "must_scan_subdirs"})
#: Control flags that matter whatever path they carry (loss, topology,
#: replay progress); ``must_scan_subdirs`` is path-scoped.
_ALWAYS_RELEVANT = frozenset({"user_dropped", "kernel_dropped",
                              "ids_wrapped", "history_done", "root_changed",
                              "mount", "unmount"})

#: Every unproven reason `catch_up` may report (closed).
UNPROVEN_REASONS = frozenset(
    {f"discovery_rescan:{r}" for r in _frontier.RESCAN_REASONS}
    | {f"incomplete:{r}" for r in _frontier.INCOMPLETE_REASONS}
    | {"mechanism_unavailable", "uncovered_root", "budget", "no_history",
       "stream_failed", "generation_changed", "binding_changed",
       "holder_stale", "expansion", "rearm", "registry_error", "no_fence"})


def covered_specs(specs) -> "list[_sp.RootSpec]":
    """The specs of the providers coverage may prove (#789 fix12, spec §5.5
    "The provider decision"): Claude's. A Codex root gets no stream, record,
    wake or fence, so where a Codex root overlaps a Claude one, the Claude
    source predicate alone maps its events."""
    return [spec for spec in specs if _frontier.discovery_covers(spec.provider)]


def root_key(spec: _sp.RootSpec) -> str:
    """A root's identity in maps and counters: provider, role and path."""
    return f"{spec.provider}:{spec.role}:{spec.path}"


@dataclasses.dataclass
class MappedBatch:
    """What a sequence of events means for the registry.

    ``records`` are change and rescan records in event order (deduplicated
    per provider and path, and per provider and reason). ``rearm`` holds the
    keys of roots to re-resolve; ``"*"`` means every root's binding and the
    child-mount check. ``incomplete`` maps a provider to its reason.
    ``expansions`` counts directories expanded into change records."""

    records: "list[dict]" = dataclasses.field(default_factory=list)
    rearm: "set[str]" = dataclasses.field(default_factory=set)
    incomplete: "dict[str, str]" = dataclasses.field(default_factory=dict)
    expansions: int = 0

    def rescans(self) -> "list[tuple[str, str]]":
        return [(r["provider"], r["reason"]) for r in self.records
                if r.get("kind") == "rescan"]


def _relation(path: str, root: str) -> "str | None":
    """``at``, ``under`` (strictly), ``ancestor`` (root strictly below), or
    ``None``; component-wise on realpath spellings."""
    path = path.rstrip("/") or "/"
    root = root.rstrip("/") or "/"
    if path == root:
        return "at"
    if path.startswith(root.rstrip("/") + "/"):
        return "under"
    if root.startswith(path.rstrip("/") + "/"):
        return "ancestor"
    return None


def relevant_event(root: str, path: str, flags, *,
                   exclude: "str | None" = None) -> bool:
    """Whether an event can mean anything for ``root`` (spec §5.3 event
    mapping, routing): a loss, topology or replay-progress flag; any event
    at or under the root; or a directory event on one of the root's
    ancestors (it may create, rename or remove the root). Everything else a
    stream watching a missing root's nearest existing ancestor reports
    (HOME churn, the data directory's own registry, stores, WAL and logs)
    is dropped before it is counted, published or queued (#789 CR2).
    ``exclude`` is a directory whose own files never qualify (the data
    directory), unless the root lies inside it."""
    if flags & _ALWAYS_RELEVANT:
        return True
    if not path:
        return False
    relation = _relation(path, root)
    if relation is None:
        return False
    if (exclude is not None and relation == "under"
            and _relation(path, exclude) in ("at", "under")):
        return False
    if relation == "ancestor":
        return bool(flags & _DIR_FLAGS)
    return True


def event_filter(root: str, app_dir=None) -> "Callable[[str, frozenset], bool]":
    """`relevant_event` bound to ``root``, for `_lib_fsevents.Stream`'s
    ``keep``: it runs on the delivery callback, so an irrelevant event never
    occupies the shared queue. A one-shot's fence marker directory in the
    data dir is dropped even for a root inside the data dir (#789 fix5)."""
    exclude = fence = None
    if app_dir is not None:
        exclude = os.path.realpath(os.fspath(app_dir))
        fence = os.path.join(exclude, FENCE_DIRNAME)
        if _relation(root, exclude) in ("at", "under"):
            exclude = None      # a root inside the data dir keeps its events

    def keep(path: str, flags) -> bool:
        if (fence is not None and path
                and _relation(path, fence) in ("at", "under")
                and not flags & _ALWAYS_RELEVANT):
            return False
        return relevant_event(root, path, flags, exclude=exclude)
    return keep


def observer_event_filter(spec: _sp.RootSpec,
                          app_dir=None) -> "Callable[[str, frozenset], bool]":
    """`event_filter` for an observer's wake-only stream on ``spec``'s root,
    narrowed by the root's source predicate (#789 fix13): a file event
    strictly under the root wakes only when it names a source of the root
    under its role, the test the holder's mapping applies before it records
    a change. A Codex ``.jsonl.zst`` beneath overlapping roots, or any other
    non-source file, maps to nothing in the holder, so it wakes no consumer
    here either. Directory, root and control events keep `event_filter`'s
    answer (a directory created, renamed or removed may hold sources)."""
    keep = event_filter(spec.path, app_dir)

    def observe(path: str, flags) -> bool:
        if not keep(path, flags):
            return False
        if flags & (_ALWAYS_RELEVANT | _DIR_FLAGS):
            return True
        if _relation(path, spec.path) != "under":
            return True
        return _sp.source_qualifies(spec, path)
    return observe


def _direct_scope(spec: _sp.RootSpec) -> "tuple[str, ...] | None":
    """What a ``codex_direct`` root's walk descends into now: all of it
    (``None``) while the directory is walked directly; once it holds a
    ``sessions/`` or ``archived_sessions/`` directory it is a native home,
    walked through those two locations only (`_rc.home_locations`). A holder
    keeps a direct root over a home that was missing when it started."""
    try:
        locations = _rc.home_locations(spec.path)
    except (OSError, ValueError):
        return None
    if locations is None or locations.archive_root is None:
        return None
    return (os.fspath(locations.walk_root), os.fspath(locations.archive_root))


def enumerate_sources(spec: _sp.RootSpec, directory: str) -> "list[str]":
    """The sources a pure directory creation under ``spec``'s root holds,
    through the walk's own predicate, symlinked sources the ingest walk
    admits included (each becomes a change the plan targets, #789 fix4
    R-ALIAS). Raises ``OSError`` on an unreadable
    listing; stops one past `EXPANSION_CAP`."""
    if spec.role == _sp.ROLE_CODEX_ARCHIVE:
        return []          # the flat archive holds no sources in subdirs
    report = _sp.WalkReport()
    sub = _sp.RootSpec(spec.provider, spec.role, directory)
    out = []
    for item in _sp.iter_sources(sub, report, include_aliases=True):
        out.append(item)
        if len(out) > EXPANSION_CAP:
            break
    if report.unreadable:
        raise PermissionError("unreadable directory")
    return out


def map_events(events: "Iterable[tuple[str, _fse.Event]]",
               specs: "Sequence[_sp.RootSpec]", *,
               since: "Mapping[str, int]", same_boot: "Mapping[str, bool]",
               enumerate_dir: "Callable[[_sp.RootSpec, str], list[str]]",
               high: "dict[str, int] | None" = None,
               live: "set[str] | None" = None) -> MappedBatch:
    """Map ``(stream root key, Event)`` pairs to records (spec §5.3).

    ``since`` and ``same_boot`` are per stream; ``high`` (per stream, updated
    in place) is the highest id the stream delivered above its ``since``.
    ``live`` (updated in place) holds the streams past ``HistoryDone``: only
    there is an id below ``high`` loss. A history replay is coalesced per
    path and delivered in path order, not id order (#789 fix4 R-ORD), so
    before ``HistoryDone`` loss comes only from the flags, a UUID or boot
    change and the queue overflow, never from id order. A caller passes the
    same ``high`` and ``live`` across calls for one stream."""
    batch = MappedBatch()
    by_key = {root_key(spec): spec for spec in specs}
    high = {} if high is None else high
    live = set() if live is None else live
    changes: "dict[tuple[str, str], dict]" = {}
    rescans: "set[tuple[str, str]]" = set()
    scopes: "dict[str, tuple[str, ...] | None]" = {}

    def in_scope(spec: _sp.RootSpec, path: str) -> bool:
        """Whether ``path`` (strictly under a direct root) lies where that
        root's walk descends now: an event elsewhere (a native home's own
        log, cache or temp directories) can change no walk result."""
        if spec.role != _sp.ROLE_CODEX_DIRECT:
            return True
        key = root_key(spec)
        if key not in scopes:
            scopes[key] = _direct_scope(spec)
        scope = scopes[key]
        return scope is None or any(
            _relation(path, location) in ("at", "under")
            for location in scope)

    def rescan(provider: str, reason: str) -> None:
        if (provider, reason) not in rescans:
            rescans.add((provider, reason))
            batch.records.append(_frontier.rescan_record(provider, reason))

    def change(provider: str, path: str, fid, ev) -> None:
        key = (provider, path)
        if key in changes:
            record = changes[key]
            merged = sorted(set(record["ev"]) | set(ev))
            record["ev"] = merged
            if record["fid"] is None and fid is not None:
                record["fid"] = int(fid)
            return
        record = _frontier.change_record(provider, path, fid, ev)
        changes[key] = record
        batch.records.append(record)

    for stream_key, event in events:
        stream = by_key.get(stream_key)
        if stream is None:
            continue
        flags = event.flags
        provider = stream.provider
        start = since.get(stream_key, 0)
        start = 0 if start == _fse.SINCE_NOW else start
        # Flag-first dispatch, before any id comparison. RootChanged and
        # HistoryDone carry id 0 and are always acted on; a Mount or Unmount
        # that carries an id at or below ``since`` in the same boot was
        # already recorded, like any other overlap event.
        if flags & _FLAG_FIRST:
            if "history_done" in flags:
                live.add(stream_key)
            if (not flags & _NO_ID and event.event_id
                    and same_boot.get(stream_key, True)
                    and event.event_id <= start):
                continue
            if "root_changed" in flags:
                rescan(provider, "root_changed")
                batch.rearm.add(stream_key)
            if flags & {"mount", "unmount"}:
                rescan(provider, "mount")
                batch.rearm.add("*")
            continue
        if same_boot.get(stream_key, True) and event.event_id <= start:
            continue           # the FullHistory overlap, already recorded
        top = high.get(stream_key, 0)
        if stream_key in live and top > start and event.event_id < top:
            rescan(provider, "ids_wrapped")   # a live id regression is loss
            continue
        if event.event_id > top:
            high[stream_key] = event.event_id
        if "ids_wrapped" in flags:
            rescan(provider, "ids_wrapped")
            continue
        if flags & _DROP_FLAGS:
            rescan(provider, "dropped")
            continue
        path = event.path
        if not path:
            continue
        for spec in specs:
            relation = _relation(path, spec.path)
            if relation is None:
                continue
            if relation == "under" and not in_scope(spec, path):
                continue
            if flags & _DIR_FLAGS:
                _map_directory(spec, relation, event, batch, rescan, change,
                               enumerate_dir)
                continue
            if relation != "under" or not _sp.source_qualifies(spec, path):
                continue
            # A symlink made, removed or retargeted inside a root is a change
            # like any file's: the covered plan targets it, and the ack then
            # polls an alias's target, which no root event names (#789 fix4
            # R-ALIAS).
            if flags & {"is_file", "is_symlink"} and flags & _CHANGE_FLAGS:
                change(spec.provider, path, event.inode,
                       sorted(flags & _CHANGE_FLAGS))
    return batch


def _map_directory(spec, relation, event, batch, rescan, change,
                   enumerate_dir) -> None:
    flags = event.flags
    provider = spec.provider
    if relation in ("at", "ancestor"):
        batch.rearm.add(root_key(spec))      # re-resolve the root
    pure = ("created" in flags
            and not flags & {"removed", "renamed", "must_scan_subdirs"})
    if pure and relation == "under":
        if not os.path.isdir(event.path) or os.path.islink(event.path):
            return
        try:
            found = enumerate_dir(spec, event.path)
        except OSError:
            rescan(provider, "directory_overflow")
            return
        if len(found) > EXPANSION_CAP:
            rescan(provider, "directory_overflow")
            return
        batch.expansions += 1
        for item in found:
            change(provider, item, None, ["created"])
        return
    if flags & {"removed", "renamed"}:
        rescan(provider, "directory_changed")
    elif "must_scan_subdirs" in flags:
        rescan(provider, "subdirs")
    if relation in ("at", "under") and flags & {"inode_meta", "change_owner"}:
        rescan(provider, "access_changed")


def _now_iso(wall: Callable[[], float]) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(wall()))


def _parse_iso(value) -> "float | None":
    if not isinstance(value, str):
        return None
    try:
        import calendar
        return float(calendar.timegm(time.strptime(value,
                                                   "%Y-%m-%dT%H:%M:%SZ")))
    except ValueError:
        return None


def _binding_dict(binding: _fse.RootBinding) -> dict:
    return {"dev": binding.st_dev, "volume": binding.volume_uuid,
            "spelling": binding.spelling, "canonical": binding.canonical,
            "boot_volume": binding.boot_volume}


@dataclasses.dataclass
class _Root:
    spec: _sp.RootSpec
    key: str
    binding: "_fse.RootBinding | None" = None
    stream: "_fse.Stream | None" = None
    since: int = 0
    #: The published watermark: every event at or below it is durable.
    through_id: "int | None" = None
    #: The watermark the next successful publication installs: the newest
    #: event drained and mapped since, whose records are in that publication
    #: or kept for it (D5; #789 CR5).
    pending: "int | None" = None
    #: Whether the last drain emptied this root's queue.
    drained: bool = False
    boot: "str | None" = None
    same_boot: bool = True
    proven: bool = False
    accessible: bool = True


def _read_coverage(app_dir) -> dict:
    """The discovery file's coverage whatever its epoch: watermarks keep
    their meaning across a rotation (spec §5.2), and a repair keeps them."""
    raw = _frontier._read_discovery_raw(app_dir)
    if not raw or raw.get("format") != _frontier.REGISTRY_FORMAT:
        return {}
    coverage = raw.get("coverage")
    return coverage if isinstance(coverage, dict) else {}


def _recorded_roots(coverage: dict) -> "dict[str, dict]":
    out = {}
    for entry in coverage.get("roots") or ():
        if not isinstance(entry, dict):
            continue
        try:
            spec = _sp.RootSpec(entry["provider"], entry["role"],
                                entry["path"])
        except (KeyError, TypeError, ValueError):
            continue
        out[root_key(spec)] = entry
    return out


# ── the fence's delivery proof (#789 fix5 R-FENCE, fix6 R6-2, fix7) ────────
#
# A write completed just before `catch_up` can still be on its way to
# fseventsd when the replay is read: ``HistoryDone``, ``FlushSync`` and a
# drain cannot prove it was delivered, because fseventsd has not numbered
# it yet. After the replay the one-shot creates its own marker file, with a
# unique name, in the data dir's marker directory, and waits for that exact
# file's creation event on a single-path stream over that directory (a
# device-relative stream refuses to start with a second path, so the marker
# cannot share the roots' streams). Only this call's path proves anything:
# another caller's marker event can be numbered while a write queued behind
# it is still in flight. Event ids are system-wide and assigned in
# kernel-queue order on every device (fix 6's cross-device probe), so once
# the marker has an id every write completed before it has a smaller one,
# whatever device the roots are on: one marker per call, in the data dir
# only (fix7 R6-1), never on the internal disk's temporary directory.
#
# An id is not delivery: fix 6 measured a running root stream still missing
# an earlier-id write after one ``FlushSync`` (24-163 of 1,000 trials). So
# the proof is a replay (fix 7, gate A: 0 misses in 4,000 trials, same- and
# cross-device): once the marker's event has arrived, the root streams are
# flushed and drained, then a fresh history stream per root replays from
# its last drained id to its ``HistoryDone``, and its events join the plan.
# A replay that does not reach ``HistoryDone`` within the budget leaves the
# provider unproven (``budget``); neither its ``HistoryDone`` id (a device
# checkpoint) nor its latest id (its last in-scope event) ever reaches the
# marker's id, so the replay's start after the marker's arrival is the
# ordering, and its ``HistoryDone`` the completion.
#
# The marker file is unlinked whenever the call ends, and each call sweeps
# a bounded number of stale leftovers. The roots are never written; an
# unusable marker directory leaves every provider unproven (``no_fence``).
# No stream start, flush or drain batch begins once the deadline has
# passed (fix6 R6-3).

@dataclasses.dataclass(frozen=True)
class _Fence:
    directory: str
    binding: _fse.RootBinding


def _private_dir(directory: str) -> bool:
    """Make ``directory`` (mode 0700) or accept it when it is a real
    directory this user owns; never follow a symlink."""
    try:
        os.mkdir(directory, 0o700)
    except FileExistsError:
        pass
    except OSError:
        return False
    try:
        info = os.lstat(directory)
    except OSError:
        return False
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        return False
    if stat.S_IMODE(info.st_mode) & 0o077:
        try:
            os.chmod(directory, 0o700)
        except OSError:
            return False
    return True


def _fence_of(app_dir) -> "_Fence | None":
    """The one marker directory, `FENCE_DIRNAME` in the data dir, whatever
    device it is on (#789 fix7 R6-1); ``None`` when it cannot be made, is
    not a private directory of this user, or cannot be bound."""
    if app_dir is None:
        return None
    directory = os.path.join(os.path.realpath(os.fspath(app_dir)),
                             FENCE_DIRNAME)
    if not _private_dir(directory):
        return None
    try:
        binding = _fse.root_binding(directory)
    except OSError:
        return None
    if binding.canonical != directory:
        return None
    return _Fence(directory, binding)


def _marker_path(fence: _Fence) -> str:
    """A fresh marker file name for one call in ``fence``'s directory."""
    return os.path.join(fence.directory, f"{FENCE_MARKER_PREFIX}{os.getpid()}"
                                         f"-{os.urandom(8).hex()}")


def _create_marker(path: str) -> bool:
    """Create the call's marker file (never an existing file, never through
    a symlink); False when it failed."""
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL
                     | os.O_NOFOLLOW, 0o600)
    except OSError:
        return False
    os.close(fd)
    return True


def _unlink_marker(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


def _sweep_fence(directory: str, allowance: "list[int]") -> None:
    """Unlink entries of ``directory`` older than `FENCE_STALE_S` (a
    crashed caller's marker files), at most ``allowance[0]`` in all for the
    call; never a directory, never anything outside ``directory``."""
    if allowance[0] <= 0:
        return
    cutoff = time.time() - FENCE_STALE_S
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                if allowance[0] <= 0:
                    return
                try:
                    if entry.is_dir(follow_symlinks=False):
                        continue
                    if entry.stat(follow_symlinks=False).st_mtime >= cutoff:
                        continue
                except OSError:
                    continue
                allowance[0] -= 1
                _unlink_marker(os.path.join(directory, entry.name))
    except OSError:
        return


def _proves(event, marker: str) -> bool:
    """Whether ``event`` is this call's own marker creation (possibly
    coalesced with its removal); any other path proves nothing."""
    return event.path == marker and "created" in event.flags


#: `_await_marker`'s outcomes.
_MARKER_ARRIVED, _MARKER_MISSED, _MARKER_UNWRITTEN = "arrived", "missed", (
    "unwritten")


def _await_marker(fence: _Fence, deadline, clock, sleep) -> str:
    """Sweep stale leftovers, start a stream over the marker directory from
    the id captured just before, create this call's own marker file and
    wait, within ``deadline``, for that file's creation event. No stream
    start, flush or drain batch begins once ``deadline`` has passed. The
    marker file is unlinked before this returns or raises."""
    if clock() >= deadline:
        return _MARKER_MISSED
    _sweep_fence(fence.directory, [FENCE_SWEEP_CAP])
    captured = _fse.current_event_id()
    since = (captured if fence.binding.history_uuid is not None
             else _fse.SINCE_NOW)
    watch = _fse.Stream(fence.binding, since)
    if not watch.start():
        return _MARKER_UNWRITTEN
    marker = _marker_path(fence)
    try:
        if not _create_marker(marker):
            return _MARKER_UNWRITTEN
        while clock() < deadline:
            watch.flush_sync()
            while clock() < deadline:
                events = watch.drain(DRAIN_BATCH)
                if not events:
                    break
                if any(_proves(ev, marker) for ev in events):
                    return _MARKER_ARRIVED
            if clock() >= deadline:
                break
            sleep(LEASE_RETRY_S)
        return _MARKER_MISSED
    finally:
        watch.stop()
        _unlink_marker(marker)


@dataclasses.dataclass
class _Replayed:
    """A post-marker replay's outcome: each completed key's events (up to
    and including its ``HistoryDone``), the keys whose replay did not
    complete in budget (``budget``) or could not start, and whether the
    shared queue dropped a batch meanwhile."""

    events: "dict[str, list]"
    missed: "set[str]"
    failed: "set[str]"
    overflow: bool


def _replay_after_marker(entries, deadline, clock, sleep) -> _Replayed:
    """The delivery proof's replay (#789 fix7 gate A): for each ``(key,
    binding, since, keep)``, once the marker's event has arrived, a fresh
    history stream from ``since`` drained to its ``HistoryDone`` within
    ``deadline``. No stream start or drain batch begins once ``deadline``
    has passed; every stream is stopped before this returns or raises."""
    streams: "dict[str, _fse.Stream]" = {}
    out = _Replayed({}, set(), set(), False)
    try:
        for key, binding, since, keep in entries:
            if clock() >= deadline:
                out.missed.add(key)
                continue
            stream = _fse.Stream(binding, since, keep=keep)
            if not stream.start():
                out.failed.add(key)
                continue
            streams[key] = stream
            out.events[key] = []
        while streams:
            for key, stream in streams.items():
                while clock() < deadline and not stream.history_done():
                    events = stream.drain(DRAIN_BATCH)
                    if not events:
                        break
                    out.events[key].extend(events)
            if all(stream.history_done() for stream in streams.values()):
                break
            if clock() >= deadline:
                break
            sleep(LEASE_RETRY_S)
        for key, stream in streams.items():
            if not stream.history_done():
                out.missed.add(key)
                out.events.pop(key, None)
            if stream.overflowed():
                out.overflow = True
    finally:
        for stream in streams.values():
            stream.stop()
    return out


def _top_id(events, floor: "int | None") -> "int | None":
    """The newest id of a path event in ``events`` above ``floor``
    (``floor`` if none); a ``HistoryDone`` carries a device checkpoint id,
    never a delivered one."""
    top = max((ev.event_id for ev in events
               if ev.path and not ev.flags & _NO_ID), default=0)
    if top and (floor is None or top > floor):
        return top
    return floor


class Producer:
    """One process's discovery producer (spec §5.3).

    ``role`` is `ROLE_HOLDER` (a dashboard: state ``live``, no replay
    budget) or `ROLE_ONESHOT` (`catch_up`: state ``released`` on release).
    ``clock`` is monotonic (stall, upkeep and watchdog cadence); ``wall``
    stamps ``heartbeat_at``."""

    def __init__(self, app_dir, *,
                 root_specs: "Callable[[], list[_sp.RootSpec]]",
                 role: str, clock: "Callable[[], float]" = time.monotonic,
                 wall: "Callable[[], float]" = time.time,
                 enumerate_dir=enumerate_sources):
        if role not in ROLES:
            raise ValueError("unknown producer role")
        self.app_dir = app_dir
        self.root_specs = lambda: covered_specs(root_specs())
        self.role = role
        self.clock = clock
        self.wall = wall
        self.enumerate_dir = enumerate_dir
        self.roots: "dict[str, _Root]" = {}
        self.generation: "int | None" = None
        self.boot = ""
        self._lock_fd: "int | None" = None
        self._high: "dict[str, int]" = {}
        #: Streams past ``HistoryDone`` (`map_events`'s ``live``).
        self._live: "set[str]" = set()
        self._child_mounts: "set[str]" = set()
        self._last_upkeep = 0.0
        self._last_watchdog: "float | None" = None
        self._unpublished: "list[dict]" = []
        self.rescanned: "dict[str, str]" = {}
        self.unproven: "dict[str, str]" = {}
        self.incomplete: "dict[str, str]" = {}
        self.expansions = 0
        self._counts = {"rescans": 0, "changes": 0, "rearms": 0,
                        "rearms_proven": 0, "stalls": 0, "overflows": 0,
                        "stream_failures": 0, "upkeeps": 0,
                        "events": 0, "fence_waits": 0, "fence_misses": 0,
                        "fence_unavailable": 0}

    # ── the lease ─────────────────────────────────────────────────────
    def acquire(self) -> bool:
        """Take the lease and arm a stream per root; False when the
        mechanism is unavailable or another process holds the lease."""
        if self._lock_fd is not None:
            return True
        if not _fse.available():
            return False
        path = _frontier.producer_lock_path(self.app_dir)
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            return False
        self._lock_fd = fd
        try:
            self._arm_all()
        except BaseException:
            self._stop_streams()
            self._unlock()
            raise
        return True

    def _arm_all(self) -> None:
        coverage = _read_coverage(self.app_dir)
        previous = coverage.get("generation")
        self.generation = (previous + 1 if isinstance(previous, int)
                           and not isinstance(previous, bool) else 1)
        if self.role == ROLE_HOLDER:
            # A one-shot folds its generation into its one publication
            # (the release's): it moves no watermark before then (#789 V7).
            _frontier.write_registry(
                self.app_dir, coverage={"generation": self.generation})
        self.boot = _fse.boot_session()
        recorded = _recorded_roots(coverage)
        recorded_providers = {entry.get("provider")
                              for entry in recorded.values()}
        self._refresh_child_mounts(record=False)
        rescans = []
        for spec in self.root_specs():
            root = _Root(spec, root_key(spec))
            self.roots[root.key] = root
            entry = recorded.get(root.key)
            try:
                root.binding = _fse.root_binding(spec.path)
            except OSError:
                self._unprove(spec.provider, "stream_failed")
                continue
            if root.binding.history_uuid is None:
                self._park_no_history(root)
                continue
            reason = self._continuation(root, entry, recorded_providers)
            if reason is None:
                root.through_id = int(entry["through_id"])
                root.boot = entry.get("boot")
                root.same_boot = root.boot == self.boot
                if self._start(root, root.through_id):
                    root.proven = True
                    continue
                self._unprove(spec.provider, "stream_failed")
                continue
            rescan = self._arm_unproven(root, reason)
            if rescan is not None:
                rescans.append(rescan)
        if self.role == ROLE_HOLDER:
            self._publish(rescans, state=None)
        else:
            self._unpublished.extend(rescans)

    def _continuation(self, root: _Root, entry, recorded_providers):
        """``None`` when the root's continuation is proven, else the rescan
        reason (spec §5.3, lease acquisition step 2)."""
        binding = root.binding
        if entry is None:
            return ("root_membership" if root.spec.provider
                    in recorded_providers else "no_watermark")
        if entry.get("device_uuid") != binding.history_uuid:
            return "volume_changed"
        through = entry.get("through_id")
        if not isinstance(through, int) or isinstance(through, bool):
            return "no_watermark"
        if _fse.current_event_id() < through:
            return "ids_wrapped"
        recorded = entry.get("binding") or {}
        if (recorded.get("canonical") != binding.canonical
                or recorded.get("spelling") != binding.spelling):
            return "root_membership"
        if binding.boot_volume and entry.get("boot") != self.boot:
            return "no_watermark"
        return None

    def _park_no_history(self, root: _Root, binding=None) -> None:
        """A root whose volume keeps no FSEvents history is never covered
        (#789 P-NH): no replay can prove its continuation, and such a
        volume's live streams may deliver nothing, so a covered provider
        there would go stale with no expiry walk. It holds no stream, is
        left out of the coverage, appends no record, and its provider stays
        unproven (``no_history``: the fallback planner, today's behavior)
        until the volume gains history, which re-arms it through the normal
        path (``root_membership``, one rescan)."""
        if root.stream is not None:
            root.stream.stop()
            root.stream = None
        if binding is not None:
            root.binding = binding
        root.proven = False
        root.pending = None
        root.through_id = None
        self._unprove(root.spec.provider, "no_history")

    def _start(self, root: _Root, since: int) -> bool:
        stream = _fse.Stream(root.binding, since,
                             keep=event_filter(root.spec.path, self.app_dir))
        if not stream.start():
            self._counts["stream_failures"] += 1
            return False
        root.stream = stream
        root.since = since
        self._high.pop(root.key, None)
        self._live.discard(root.key)
        if since == _fse.SINCE_NOW:
            self._live.add(root.key)      # no replay: live from the start
        return True

    def _arm_unproven(self, root: _Root, reason: str):
        """Arm from now, then (only after the start succeeds) return the
        rescan to append and stamp the watermark (spec §5.3 step 4)."""
        e0 = _fse.current_event_id()
        since = e0 if root.binding.history_uuid else _fse.SINCE_NOW
        if not self._start(root, since):
            self._unprove(root.spec.provider, "stream_failed")
            return None
        # Installed with the rescan's publication, never before it (D5).
        root.pending = e0
        root.boot = self.boot
        root.same_boot = True
        root.proven = False
        provider = root.spec.provider
        if self.unproven.get(provider) == "no_history" and not any(
                r.spec.provider == provider and r.stream is None
                and r.binding is not None and r.binding.history_uuid is None
                for r in self.roots.values()):
            del self.unproven[provider]       # history appeared
        return self._rescan(provider, reason)

    def _rescan_unstreamed(self, root: _Root, reason: str) -> dict:
        """A one-shot's re-arm past its deadline (#789 fix6 R6-3): the same
        rescan and watermark as `_arm_unproven` (``E0`` captured now,
        installed with the rescan's publication), but no new stream, since
        no stream may start once the budget is spent; the release has
        nothing left to drain from it."""
        self._counts["rearms"] += 1
        if root.stream is not None:
            root.stream.stop()
            root.stream = None
        self._high.pop(root.key, None)
        self._live.discard(root.key)
        root.pending = _fse.current_event_id()
        root.boot = self.boot
        root.same_boot = True
        root.proven = False
        return self._rescan(root.spec.provider, reason)

    def _rescan(self, provider: str, reason: str) -> dict:
        self.rescanned.setdefault(provider, reason)
        self._counts["rescans"] += 1
        return _frontier.rescan_record(provider, reason)

    def _unprove(self, provider: str, reason: str) -> None:
        self.unproven.setdefault(provider, reason)

    # ── publication ───────────────────────────────────────────────────
    def _coverage(self, state) -> dict:
        roots = []
        for root in self.roots.values():
            if root.binding is None or (root.stream is None
                                        and root.pending is None):
                # A root with no stream is left out, except one re-armed
                # without a stream whose watermark this publication
                # installs (`_rescan_unstreamed`).
                continue
            roots.append({
                "provider": root.spec.provider, "role": root.spec.role,
                "path": root.spec.path,
                "device_uuid": root.binding.history_uuid,
                "through_id": (root.pending if root.pending is not None
                               else root.through_id), "boot": root.boot,
                "binding": _binding_dict(root.binding),
            })
        coverage = {
            "generation": self.generation, "producer_pid": os.getpid(),
            "heartbeat_at": _now_iso(self.wall), "roots": roots,
            "incomplete_clear": [[p, "child_mount"]
                                 for p in sorted(_frontier._PROVIDERS)
                                 if p not in self._child_mounts],
            "incomplete_add": [{"provider": p, "reason": "child_mount"}
                               for p in sorted(self._child_mounts)]
            + [{"provider": p, "reason": r}
               for p, r in sorted(self.incomplete.items())
               if r != "child_mount"],
        }
        if state is not None:
            coverage["state"] = state
        else:
            # A one-shot never presents as live: an observer or another
            # one-shot must not replay from watermarks it is still moving.
            coverage["state"] = ("live" if self.role == ROLE_HOLDER
                                 else "released")
        return coverage

    def _publish(self, records, *, state) -> None:
        """Write the kept and new records with every root's pending
        watermark in one publication; only after it succeeds do the
        watermarks count as published (D5). A failed write keeps the records
        (bounded by `RETAIN_CAP`) and the old watermarks, and re-raises."""
        # One rescan per provider and reason per publication: two roots of a
        # provider asking for the same walk need one record.
        seen, unique = set(), []
        for record in list(self._unpublished) + list(records):
            if record.get("kind") == "rescan":
                key = (record["provider"], record["reason"])
                if key in seen:
                    continue
                seen.add(key)
            unique.append(record)
        try:
            _frontier.write_registry(self.app_dir, records=unique,
                                     coverage=self._coverage(state))
        except BaseException:
            self._retain(unique)
            raise
        self._unpublished = []
        for root in self.roots.values():
            if root.pending is not None:
                root.through_id = root.pending
                root.pending = None
        self._counts["changes"] += sum(
            1 for r in unique if r.get("kind") == "change")

    def _retain(self, records) -> None:
        if len(records) <= RETAIN_CAP:
            self._unpublished = list(records)
            return
        kept = [r for r in records if r.get("kind") == "rescan"]
        lost = sorted({r["provider"] for r in records
                       if r.get("kind") != "rescan"})
        have = {(r["provider"], r["reason"]) for r in kept}
        for provider in lost:
            if (provider, "dropped") not in have:
                kept.append(self._rescan(provider, "dropped"))
        self._unpublished = kept

    # ── batches ───────────────────────────────────────────────────────
    def pump(self, deadline: "float | None" = None) -> int:
        """Drain every stream to empty (or until ``deadline`` on `clock`)
        and map it; a holder publishes only when that produced records (an
        idle pump writes nothing: the upkeep cadence carries the heartbeat).
        A one-shot keeps them for its one publication, the release's, which
        installs the watermarks they stand behind (D5; #789 V7). Returns the
        events processed."""
        records, processed = self._drain(deadline)
        if records:
            if self.role == ROLE_ONESHOT:
                self._unpublished.extend(records)
            else:
                self._publish(records, state=None)
        return processed

    def _drain(self, deadline: "float | None" = None):
        """Every delivered batch of every stream, in delivery order, until
        each queue is empty (or ``deadline`` on `clock` passes); each root's
        ``pending`` advances to the newest event drained. Returns the
        records and the number of events processed."""
        processed = 0
        records: "list[dict]" = []
        overflow = False
        for root in list(self.roots.values()):
            root.drained = False
            if root.stream is None:
                continue
            if root.stream.overflowed():
                overflow = True
            while True:
                if deadline is not None and self.clock() >= deadline:
                    break
                stream = root.stream
                if stream is None:
                    break
                events = stream.drain(DRAIN_BATCH)
                if not events:
                    root.drained = True
                    break
                processed += len(events)
                batch = map_events(
                    [(root.key, ev) for ev in events], [root.spec],
                    since={root.key: root.since},
                    same_boot={root.key: root.same_boot},
                    enumerate_dir=self.enumerate_dir, high=self._high,
                    live=self._live)
                records.extend(self._absorb(batch, root.spec.provider))
                top = max((ev.event_id for ev in events), default=0)
                current = (root.pending if root.pending is not None
                           else root.through_id)
                if top and (current is None or top > current):
                    root.pending = top
                for key in sorted(batch.rearm):
                    records.extend(self._rearm_key(key))
        # A drop while a root drained, after the checks above, belongs in
        # this publication beside the watermarks it advanced (#789 V4); the
        # sweep also brings every stream's view of the queue up to date.
        for root in list(self.roots.values()):
            if root.stream is not None and root.stream.overflowed():
                overflow = True
        if overflow:
            self._counts["overflows"] += 1
            for provider in sorted({r.spec.provider
                                    for r in self.roots.values()}):
                records.append(self._rescan(provider, "dropped"))
        self._counts["events"] += processed
        return records, processed

    def _absorb(self, batch: MappedBatch, provider: str) -> "list[dict]":
        for record in batch.records:
            if record.get("kind") == "rescan":
                self.rescanned.setdefault(record["provider"],
                                          record["reason"])
                self._counts["rescans"] += 1
        for p, reason in batch.incomplete.items():
            self.incomplete[p] = reason
        self.expansions += batch.expansions
        return batch.records

    def _absorb_replay(self, replayed: _Replayed, entries) -> None:
        """Map a one-shot's post-marker replays (#789 fix7) into its one
        publication's records; each root's watermark advances to the newest
        id its replay delivered. A replay that asks for a re-arm leaves its
        root's watermark where it was (the next call replays that event)
        and its provider unproven."""
        for key, _binding, since, _keep in entries:
            events = replayed.events.get(key)
            if events is None:
                continue
            root = self.roots[key]
            self._counts["events"] += len(events)
            batch = map_events(
                [(key, ev) for ev in events], [root.spec],
                since={key: since}, same_boot={key: root.same_boot},
                enumerate_dir=self.enumerate_dir, high={}, live=set())
            self._unpublished.extend(self._absorb(batch, root.spec.provider))
            if batch.rearm:
                self._unprove(root.spec.provider, "rearm")
                continue
            current = (root.pending if root.pending is not None
                       else root.through_id)
            top = _top_id(events, current)
            if top is not None and top != current:
                root.pending = top
        if replayed.overflow:
            self._counts["overflows"] += 1
            for provider in sorted({r.spec.provider
                                    for r in self.roots.values()}):
                self._unpublished.append(self._rescan(provider, "dropped"))

    def _rearm_key(self, key: str) -> "list[dict]":
        if key == "*":
            out = self._refresh_child_mounts(record=True)
            return out + self._check(record=True)
        root = self.roots.get(key)
        return [] if root is None else self._reresolve(root)

    # ── bindings, mounts, re-arming ───────────────────────────────────
    def _refresh_child_mounts(self, *, record: bool) -> "list[dict]":
        mounts = _fse.mounts_below([spec.path for spec in self.root_specs()])
        affected = set()
        for spec in self.root_specs():
            if any(_relation(m, spec.path) == "under" for m in mounts):
                affected.add(spec.provider)
        self._child_mounts = affected
        return []

    def check_bindings(self) -> None:
        """Re-read every root's binding and the child mounts; re-arm what
        changed (spec §5.3, device bindings)."""
        records = self._refresh_child_mounts(record=True)
        records += self._check(record=True)
        if records:
            self._publish(records, state=None)

    def _check(self, *, record: bool) -> "list[dict]":
        out = []
        for root in list(self.roots.values()):
            out.extend(self._reresolve(root))
        return out

    def _reresolve(self, root: _Root) -> "list[dict]":
        try:
            binding = _fse.root_binding(root.spec.path)
        except OSError:
            return []
        if binding.history_uuid is None:
            self._park_no_history(root, binding)
            return []
        old = root.binding
        if old == binding and root.stream is not None:
            return []
        if old is not None and root.stream is not None and (
                old.canonical == binding.canonical
                and old.spelling == binding.spelling
                and old.volume_uuid is not None
                and old.volume_uuid == binding.volume_uuid
                and old.history_uuid == binding.history_uuid):
            # The same volume remounted with a new device number.
            return self._replace(root, binding, proven=True, reason=None)
        if old is None or root.stream is None:
            reason = "root_membership"
        elif (old.canonical != binding.canonical
              or old.spelling != binding.spelling
              or old.history_uuid is None):
            reason = "root_membership"
        else:
            reason = "volume_changed"
        return self._replace(root, binding, proven=False, reason=reason)

    def _replace(self, root: _Root, binding, *, proven: bool,
                 reason: "str | None") -> "list[dict]":
        """Start the replacement first; stop the old stream only after it
        started; a rescan only when continuation is not proven."""
        self._counts["rearms"] += 1
        old_stream, old_binding = root.stream, root.binding
        root.binding = binding
        if proven and root.through_id is not None:
            if self._start(root, root.through_id):
                self._counts["rearms_proven"] += 1
                if old_stream is not None:
                    old_stream.stop()
                return []
            proven = False
            reason = reason or "producer_stall"
        root.stream = None
        rescan = self._arm_unproven(root, reason or "root_membership")
        if rescan is None:
            root.stream, root.binding = old_stream, old_binding
            return []
        if old_stream is not None:
            old_stream.stop()
        return [rescan]

    def upkeep(self, *, deadline: "float | None" = None,
               state: "str | None" = None) -> None:
        """Flush, drain, record and publish watermarks (spec §5.3, holder
        upkeep); re-arm stalled streams; run the watchdog when due.

        A root's watermark moves past what it drained only when its queue
        was drained to empty after the flush and its replay reached
        HistoryDone: then ``E`` (captured before the flush) on the boot
        volume, the stream's latest delivered id (read before the drain)
        elsewhere. With ``deadline`` passed, the drain stops there and a
        root it did not empty keeps the newest event it drained (#789
        CR6)."""
        now = self.clock()
        records: "list[dict]" = []
        for root in list(self.roots.values()):
            if root.stream is None:
                continue
            beat = root.stream.heartbeat_at()
            if beat is not None and now - beat > STALL_THRESHOLD_S:
                self._counts["stalls"] += 1
                history = root.binding.history_uuid is not None
                records.extend(self._replace(
                    root, root.binding, proven=history,
                    reason=None if history else "producer_stall"))
        if self.role == ROLE_HOLDER and (
                self._last_watchdog is None
                or now - self._last_watchdog >= WATCHDOG_INTERVAL_S):
            self._last_watchdog = now
            records.extend(self._watchdog())
        e = _fse.current_event_id()
        latest: "dict[str, int | None]" = {}
        for root in self.roots.values():
            if root.stream is None:
                continue
            if deadline is not None and self.clock() >= deadline:
                # No flush once the deadline passed (#789 fix6 R6-3); the
                # drain below then stops before its first batch, so this
                # root's watermark does not move.
                break
            root.stream.flush_sync()
            if not root.binding.boot_volume:
                latest[root.key] = root.stream.latest_event_id()
        drained, _processed = self._drain(deadline)
        records.extend(drained)
        for root in self.roots.values():
            if (root.stream is None or not root.drained
                    or not root.stream.history_done()):
                continue
            current = (root.pending if root.pending is not None
                       else root.through_id) or 0
            mark = e if root.binding.boot_volume else latest.get(root.key)
            if mark is not None and mark > current:
                root.pending = mark
            root.boot = self.boot
        self._last_upkeep = now
        self._counts["upkeeps"] += 1
        self._publish(records, state=state)

    def _watchdog(self) -> "list[dict]":
        out = []
        for root in self.roots.values():
            if not os.path.isdir(root.spec.path):
                continue
            ok = os.access(root.spec.path, os.R_OK | os.X_OK)
            if not ok and root.accessible:
                out.append(self._rescan(root.spec.provider, "access_changed"))
            root.accessible = ok
        out.extend(self._check(record=True))
        return out

    def upkeep_due(self) -> bool:
        return self.clock() - self._last_upkeep >= UPKEEP_INTERVAL_S

    def release(self, *, budget_s: "float | None" = None) -> None:
        """A final upkeep within ``budget_s`` (`RELEASE_BUDGET_S` for a
        holder; a one-shot passes what its catch-up budget has left),
        published as ``released``, then drop the lease. Events the budget
        left undrained are above the published watermarks, so a successor
        replays them."""
        if self._lock_fd is None:
            return
        budget = RELEASE_BUDGET_S if budget_s is None else max(0.0, budget_s)
        try:
            self.upkeep(deadline=self.clock() + budget, state="released")
        finally:
            self._stop_streams()
            self._unlock()

    def _stop_streams(self) -> None:
        for root in self.roots.values():
            if root.stream is not None:
                root.stream.stop()
                root.stream = None

    def _unlock(self) -> None:
        fd, self._lock_fd = self._lock_fd, None
        if fd is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    def diagnostics(self) -> dict:
        """Closed keys, counts and booleans only (spec §5.11, §11)."""
        out = dict(self._counts)
        out.update({
            "holding": self._lock_fd is not None,
            "roots": len(self.roots),
            "streams_live": sum(1 for r in self.roots.values()
                                if r.stream is not None),
            "roots_proven": sum(1 for r in self.roots.values() if r.proven),
            "child_mount_providers": len(self._child_mounts),
            "incomplete_providers": len(self.incomplete),
            "expansions": self.expansions,
            "generation": self.generation,
        })
        return out


# ── the one-shot fence ──────────────────────────────────────────────────────

@dataclasses.dataclass(frozen=True)
class Coverage:
    """A one-shot's fence (spec §5.4). ``proven`` providers need only their
    journal slice plus ``extra_targets``; every other provider carries its
    reason in ``unproven_reasons`` and takes today's full path."""

    proven: "frozenset[str]"
    extra_targets: "Mapping[str, frozenset[str]]"
    unproven_reasons: "Mapping[str, str]"
    generation: "int | None"


def _unproven_all(specs, reason: str) -> Coverage:
    providers = sorted({spec.provider for spec in specs})
    return Coverage(frozenset(), {}, {p: reason for p in providers}, None)


def catch_up(app_dir, specs: "list[_sp.RootSpec]", *, budget_s: float = 1.0,
             clock: "Callable[[], float]" = time.monotonic,
             wall: "Callable[[], float]" = time.time,
             sleep: "Callable[[float], None]" = time.sleep) -> Coverage:
    """The one-shot fence over ``specs`` within ``budget_s`` (spec §5.4).
    A provider coverage never proves (Codex, #789 fix12) is reported
    ``incomplete:held_open_writers`` without a stream or a fence; with no
    other provider among ``specs`` nothing is started at all."""
    specs = list(specs)
    held = {spec.provider: _frontier.HELD_OPEN_REASON for spec in specs
            if not _frontier.discovery_covers(spec.provider)}
    coverage = _catch_up_covered(app_dir, covered_specs(specs),
                                 budget_s=budget_s, clock=clock, wall=wall,
                                 sleep=sleep)
    if not held:
        return coverage
    # The fixed reason wins (#789 fix13): a reason an earlier build listed
    # for Codex in the discovery file (a live holder's replay reads it) is
    # not Codex's reason now.
    return dataclasses.replace(coverage, unproven_reasons={
        **coverage.unproven_reasons, **held})


def _catch_up_covered(app_dir, specs, *, budget_s, clock, wall,
                      sleep) -> Coverage:
    if not specs:
        return Coverage(frozenset(), {}, {}, None)
    if not _fse.available():
        return _unproven_all(specs, "mechanism_unavailable")
    deadline = clock() + budget_s
    fence = _fence_of(app_dir)
    try:
        while True:
            if clock() >= deadline:
                # No lease attempt (it starts streams) once the budget is
                # spent (#789 fix6 R6-3).
                return _unproven_all(specs, "budget")
            producer = Producer(app_dir, root_specs=lambda: specs,
                                role=ROLE_ONESHOT, clock=clock, wall=wall)
            if producer.acquire():
                return _catch_up_holding(producer, specs, deadline, clock,
                                         sleep, fence)
            coverage = _read_coverage(app_dir)
            if coverage.get("state") == "live":
                return _catch_up_replay(app_dir, specs, coverage, deadline,
                                        clock, wall, sleep, fence)
            sleep(LEASE_RETRY_S)
    except OSError:
        # The lease, the journal or the discovery file could not be written
        # (ENOSPC, or EACCES on a file a privileged run left): no fence, so
        # the caller takes today's full path (#789 V1). Neither the path nor
        # the error text leaves this module (§11).
        return _unproven_all(specs, "registry_error")


def _await_history(streams, deadline, clock, sleep, pump=None) -> bool:
    while True:
        if pump is not None:
            pump(deadline)
        if all(stream.history_done() for stream in streams):
            return True
        if clock() >= deadline:
            return False
        sleep(LEASE_RETRY_S)


def _catch_up_holding(producer: Producer, specs, deadline, clock,
                      sleep, fence) -> Coverage:
    try:
        proven_roots = [r for r in producer.roots.values()
                        if r.proven and r.stream is not None]
        _await_history([r.stream for r in proven_roots], deadline, clock,
                       sleep, pump=producer.pump)
        late = []
        for root in proven_roots:
            if root.stream is not None and not root.stream.history_done():
                late.append(producer._rescan_unstreamed(root,
                                                        "replay_budget"))
        producer._unpublished.extend(late)   # published by the release
        _prove_held_delivery(producer, fence, deadline, clock, sleep)
    finally:
        # The release gets what the budget has left (#789 V2): a cut-off
        # drain keeps its watermark at the newest event it recorded (CR6).
        producer.release(budget_s=deadline - clock())
    # An incomplete provider outlasts the walk a rescan asks for, so its
    # reason is reported first.
    reasons: "dict[str, str]" = {}
    for provider in sorted(producer._child_mounts):
        reasons.setdefault(provider, "incomplete:child_mount")
    for provider, reason in producer.incomplete.items():
        reasons.setdefault(provider, f"incomplete:{reason}")
    for provider, reason in _listed_incomplete(producer.app_dir):
        reasons.setdefault(provider, f"incomplete:{reason}")
    for provider, reason in producer.rescanned.items():
        reasons.setdefault(provider, f"discovery_rescan:{reason}")
    for provider, reason in producer.unproven.items():
        reasons.setdefault(provider, reason)
    providers = {spec.provider for spec in specs}
    return Coverage(frozenset(providers - set(reasons)), {},
                    {p: r for p, r in reasons.items() if p in providers},
                    producer.generation)


def _prove_held_delivery(producer: Producer, fence, deadline, clock,
                         sleep) -> None:
    """The delivery proof over a lease-holding one-shot's proven roots
    (#789 fix5 R-FENCE, fix7): once the marker's event has arrived, each
    root stream is flushed and drained by the pump, then replayed afresh
    from its last drained id to ``HistoryDone``; what both delivered is in
    the release's publication. With no usable marker directory, a marker
    that never arrived, or a replay that did not complete, the provider is
    unproven; its watermark is the release's, which never passes an event
    it did not drain."""
    proven = [root for root in producer.roots.values()
              if root.proven and root.stream is not None]
    if not proven:
        return
    if fence is None:
        for root in proven:
            producer._counts["fence_unavailable"] += 1
            producer._unprove(root.spec.provider, "no_fence")
        return
    producer._counts["fence_waits"] += 1
    outcome = _await_marker(fence, deadline, clock, sleep)
    if outcome != _MARKER_ARRIVED:
        for root in proven:
            if outcome == _MARKER_UNWRITTEN:
                producer._counts["fence_unavailable"] += 1
                producer._unprove(root.spec.provider, "no_fence")
            else:
                producer._counts["fence_misses"] += 1
                producer._unprove(root.spec.provider, "budget")
        return
    flushed: "set[str]" = set()
    for root in proven:
        if clock() >= deadline:
            break
        root.stream.flush_sync()
        flushed.add(root.key)
    if flushed:
        producer.pump(deadline)
    # A drain the budget cut short proves nothing.
    missed = {root.key for root in proven
              if root.key not in flushed or not root.drained}
    entries = [(root.key, root.binding,
                root.pending if root.pending is not None
                else root.through_id,
                event_filter(root.spec.path, producer.app_dir))
               for root in proven if root.key not in missed]
    replayed = _replay_after_marker(entries, deadline, clock, sleep)
    producer._absorb_replay(replayed, entries)
    for key in sorted(missed | replayed.missed | replayed.failed):
        root = producer.roots[key]
        producer._counts["fence_misses"] += 1
        producer._unprove(root.spec.provider,
                          "stream_failed" if key in replayed.failed
                          else "budget")


def _listed_incomplete(app_dir) -> "list[tuple[str, str]]":
    coverage = _read_coverage(app_dir)
    return [(e["provider"], e["reason"]) for e in
            _frontier._incomplete_entries(coverage.get("incomplete"))]


def _catch_up_replay(app_dir, specs, coverage, deadline, clock, wall,
                     sleep, fence) -> Coverage:
    """Held by a live holder: replay each caller root read-only from the
    holder's watermark and map with the producer's whole mapping, after the
    delivery proof (#789 fix5 R-FENCE, fix7) over each stream: the marker,
    a flush and drain, then a fresh replay from the last drained id."""
    reasons: "dict[str, str]" = {}
    targets: "dict[str, set[str]]" = {}
    generation = coverage.get("generation")
    beat = _parse_iso(coverage.get("heartbeat_at"))
    providers = sorted({spec.provider for spec in specs})
    if beat is None or wall() - beat > HEARTBEAT_FRESH_S:
        return Coverage(frozenset(), {}, {p: "holder_stale"
                                          for p in providers}, generation)
    recorded = _recorded_roots(coverage)
    for provider, reason in _listed_incomplete(app_dir):
        reasons.setdefault(provider, f"incomplete:{reason}")
    for mount in _fse.mounts_below([spec.path for spec in specs]):
        for spec in specs:
            if _relation(mount, spec.path) == "under":
                reasons.setdefault(spec.provider, "incomplete:child_mount")
    boot = _fse.boot_session()
    streams: "list[tuple[_sp.RootSpec, str, _fse.Stream, dict]]" = []
    try:
        for spec in specs:
            key = root_key(spec)
            try:
                binding = _fse.root_binding(spec.path)
            except OSError:
                binding = None
            if binding is not None and binding.history_uuid is None:
                # Never recorded (P-NH): its own reason, not uncovered.
                reasons.setdefault(spec.provider, "no_history")
                continue
            entry = recorded.get(key)
            if entry is None:
                reasons.setdefault(spec.provider, "uncovered_root")
                continue
            if binding is None:
                reasons.setdefault(spec.provider, "binding_changed")
                continue
            if (entry.get("device_uuid") != binding.history_uuid
                    or (entry.get("binding") or {}) != _binding_dict(binding)):
                reasons.setdefault(spec.provider, "binding_changed")
                continue
            through = entry.get("through_id")
            if not isinstance(through, int):
                reasons.setdefault(spec.provider, "uncovered_root")
                continue
            if fence is None:
                reasons.setdefault(spec.provider, "no_fence")
                continue
            if clock() >= deadline:
                # No stream starts once the budget is spent (fix6 R6-3).
                reasons.setdefault(spec.provider, "budget")
                continue
            stream = _fse.Stream(binding, through,
                                 keep=event_filter(spec.path, app_dir))
            if not stream.start():
                reasons.setdefault(spec.provider, "stream_failed")
                continue
            streams.append((spec, key, stream, entry))
        replayed: "dict[str, list]" = {key: [] for _s, key, _st, _e in streams}

        unemptied: "set[str]" = set()

        def drain_all(until=None) -> None:
            """Drain every stream to empty, or until ``until`` passes (no
            batch begins after it, fix6 R6-3); a stream left non-empty is
            in ``unemptied``."""
            for _spec, key, stream, _entry in streams:
                unemptied.add(key)
                while until is None or clock() < until:
                    events = stream.drain(DRAIN_BATCH)
                    if not events:
                        unemptied.discard(key)
                        break
                    replayed[key].extend(events)

        if not _await_history([s for _, _, s, _ in streams], deadline,
                              clock, sleep, pump=drain_all):
            for spec, _key, stream, _entry in streams:
                if not stream.history_done():
                    reasons.setdefault(spec.provider, "budget")
        waits = [key for _spec, key, stream, _entry in streams
                 if stream.history_done()]
        outcome = (_await_marker(fence, deadline, clock, sleep) if waits
                   else _MARKER_MISSED)
        if outcome != _MARKER_ARRIVED:
            for spec, key, _stream, _entry in streams:
                if key in waits:
                    reasons.setdefault(spec.provider,
                                       "no_fence" if outcome
                                       == _MARKER_UNWRITTEN else "budget")
        flushed: "set[str]" = set()
        for spec, key, stream, _entry in streams:
            if clock() >= deadline:
                # No flush once the deadline passed (fix6 R6-3): this
                # stream's replay is not known to be complete.
                reasons.setdefault(spec.provider, "budget")
                continue
            stream.flush_sync()
            flushed.add(key)
        drain_all(deadline)
        for spec, key, _stream, _entry in streams:
            if key in unemptied:
                reasons.setdefault(spec.provider, "budget")
        # The proof's replay (fix7 gate A): from each stream's last drained
        # id, once the marker's event has arrived.
        entries = []
        if outcome == _MARKER_ARRIVED:
            entries = [(key, stream.binding,
                        _top_id(replayed[key], entry["through_id"]),
                        event_filter(spec.path, app_dir))
                       for spec, key, stream, entry in streams
                       if key in waits and key in flushed
                       and key not in unemptied]
        post = _replay_after_marker(entries, deadline, clock, sleep)
        for spec, key, _stream, _entry in streams:
            if key in post.failed:
                reasons.setdefault(spec.provider, "stream_failed")
            elif key in post.missed:
                reasons.setdefault(spec.provider, "budget")
        if post.overflow:
            for p in providers:
                reasons.setdefault(p, "discovery_rescan:dropped")
        starts = {key: since for key, _b, since, _k in entries}
        high: "dict[str, int]" = {}
        live: "set[str]" = set()
        for spec, key, stream, entry in streams:
            if stream.overflowed():
                for p in providers:
                    reasons.setdefault(p, "discovery_rescan:dropped")
            events = replayed[key]
            batch = map_events(
                [(key, ev) for ev in events], [spec],
                since={key: entry["through_id"]},
                same_boot={key: entry.get("boot") == boot},
                enumerate_dir=enumerate_sources, high=high, live=live)
            for provider, reason in batch.rescans():
                reasons.setdefault(provider, f"discovery_rescan:{reason}")
            for provider, reason in batch.incomplete.items():
                reasons.setdefault(provider, f"incomplete:{reason}")
            if batch.expansions:
                reasons.setdefault(spec.provider, "expansion")
            if batch.rearm:
                reasons.setdefault(spec.provider, "rearm")
            for record in batch.records:
                if record.get("kind") == "change":
                    targets.setdefault(record["provider"], set()).add(
                        record["path"])
            if key in post.events:
                # Mapped as the history it is (path order, its own
                # ``high``), from the id it replayed from.
                extra = map_events(
                    [(key, ev) for ev in post.events[key]], [spec],
                    since={key: starts[key]},
                    same_boot={key: entry.get("boot") == boot},
                    enumerate_dir=enumerate_sources, high={}, live=set())
                for provider, reason in extra.rescans():
                    reasons.setdefault(provider,
                                       f"discovery_rescan:{reason}")
                for provider, reason in extra.incomplete.items():
                    reasons.setdefault(provider, f"incomplete:{reason}")
                if extra.expansions:
                    reasons.setdefault(spec.provider, "expansion")
                if extra.rearm:
                    reasons.setdefault(spec.provider, "rearm")
                for record in extra.records:
                    if record.get("kind") == "change":
                        targets.setdefault(record["provider"], set()).add(
                            record["path"])
    finally:
        for _spec, _key, stream, _entry in streams:
            stream.stop()
    after = _read_coverage(app_dir)
    if after.get("generation") != generation:
        for p in providers:
            reasons.setdefault(p, "generation_changed")
    proven = frozenset(p for p in providers if p not in reasons)
    return Coverage(proven,
                    {p: frozenset(paths) for p, paths in targets.items()
                     if p in proven},
                    reasons, generation)
