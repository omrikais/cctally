"""Choosing and moving the data folder: `cctally data-dir` and the location part
of `cctally setup` (#1001).

Spec: docs/superpowers/specs/2026-12-29-1001-data-folder-location-and-move-design.md
Developer notes: docs/dev-instance-gotchas.md, "Relocated data folder (#1001)".

``run_move`` performs one move, locks included. Its order is what keeps the data
safe, so read §4.7 to §4.9 of the spec before changing it:

* the old folder stays the active one until ONE atomic step switches the default
  path, and everything before that step can be undone;
* the record names the move before the first change that a kill could leave
  behind, and it is cleared last;
* recovery looks at the folders, never at how far the last run says it came.

Nothing here deletes a data folder. ``Uninstall.purge`` is the one exception,
and it runs only for `setup --uninstall --purge`.
"""
from __future__ import annotations

import contextlib
import datetime as dt
import errno
import fcntl
import hashlib
import json
import os
import pathlib
import re
import shlex
import shutil
import sqlite3
import stat
import subprocess
import sys
import time
import unicodedata
import uuid
from typing import NamedTuple

import _cctally_core
import _lib_data_dir as D

HOME_LOCK_S = 10.0
FOLDER_LOCK_S = 30.0
STORE_LOCK_S = 10.0
LSOF_S = 20.0
_CHUNK = 4 << 20
#: The sources of the installation at the default path. The others name a folder
#: of their own, which has nothing to do with the record.
_DEFAULT_PATH = ("default", "link", "recorded")
#: A copy needs this much of the source size, so a full disk does not end it.
_SPACE_FACTOR = 1.05

#: ``conversations.db`` only while it is a file: the store of an earlier version
#: that was not set aside yet. The ``conversations-old-<n>.db`` that it becomes
#: is copied as it is, with its log: nothing writes to it any more.
_NAMED_DATABASES = ("stats.db", "cache.db", "conversations.db", "transcripts-kept.db")
_INDEX_RE = re.compile(r"^transcripts-(claude|codex)-\d+\.db$")
#: Any of these makes a folder one that cctally has kept data in.
_DATA_MEMBERS = ("journal", "config.json", *_NAMED_DATABASES)
_SCRATCH_RE = re.compile(r"^stats\.db\.rebuilding-\d{8}T\d{6}_\d{6}$")
_SIDECAR_SUFFIX = ".classification.json"

#: Every point of ``run_move`` that ``step`` is called at, in order: right after
#: each durable change, and after each check. One case passes only some of them,
#: and "10-file", "13-sidecar" and "19-mode" repeat.
STEPS = (
    "8-target", "8-marker", "8-record",
    "9-folder", "9-marker",
    "10-file", "10-copy", "11-verify", "12-recheck", "13-sidecar", "14-rename",
    "15-link", "15-switch",
    "16-link", "16-relink", "16-unlink",
    "17-marker", "18-record",
    "19-marker", "19-mode", "19-record",
)
#: The same for ``publish_location``.
PUBLISH_STEPS = ("target", "marker", "link", "record")


class MovePlan(NamedTuple):
    kind: str                      # "copy" | "rename" | "none": already there
    source: str
    target: str
    to_default: bool
    files: int
    bytes: int
    free_bytes: int
    keeps_original: bool
    blockers: "tuple[tuple[str, str], ...]"
    notes: "tuple[str, ...]"


#: The blockers that a different argument resolves (exit 2). Any other one comes
#: from the installation as it is now (exit 3).
_INVALID_TARGET = frozenset((
    "target-parent", "target-mount-point", "target-not-a-folder", "target-not-empty",
    "target-retained", "target-overlaps", "target-reserved", "target-unsuitable",
    "target-space", "target-identity", "context"))


class LocationError(RuntimeError):
    """The location was not changed, or not completely. ``str()`` says why and
    what to do."""

    def __init__(self, blockers, *, exit_code=None):
        self.blockers = tuple(blockers)
        self.exit_code = exit_code if exit_code is not None else exit_code_of(self.blockers)
        super().__init__("\n".join(text for _code, text in self.blockers))


def exit_code_of(blockers) -> int:
    if not blockers:
        return 0
    return 2 if any(code in _INVALID_TARGET for code, _text in blockers) else 3


class ExchangeUnsupported(OSError):
    """This filesystem cannot exchange two names in one step."""


def _nothing(_name) -> None:
    pass


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _size(count: int) -> str:
    value = float(count)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1000:
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1000
    return f"{value:.1f} TB"


def _tree_bytes(path) -> int:
    total = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            with contextlib.suppress(OSError):
                total += os.lstat(os.path.join(root, name)).st_size
    return total


def removal_command(path) -> str:
    """Removes a retained copy. It is write-protected, so `rm` alone fails."""
    quoted = shlex.quote(os.fspath(path))
    return f"chmod -R u+rwX {quoted} && rm -rf {quoted}"


def use_again_command(location: "D.Location", path) -> "str | None":
    """Goes back to a replaced copy when the folder in use is gone, for example
    with a broken disk. None while there is nothing to go back from.

    The dangling link stays until `setup` replaces it. Without it, the next hook
    would start an empty installation at the default path."""
    if (location.state != "missing" or location.source not in _DEFAULT_PATH
            or not os.path.isdir(path)):
        return None
    copy = shlex.quote(os.fspath(path))
    return (f"chmod -R u+rwX {copy} && rm -f {copy}/{D.MARKER_NAME} && "
            f"cctally setup --data-dir {copy}")


def _reclaimed(location: "D.Location", path: str) -> bool:
    """Whether ``path`` is a replaced copy that the user took back by removing
    its marker: `use_again_command`. A killed setup can have marked it anew."""
    known = [e["folderId"] for e in location.inactive]
    if not os.path.isdir(path) or not any(
            D.same_place(path, e["path"]) for e in location.inactive):
        return False
    if not os.path.lexists(os.path.join(path, D.MARKER_NAME)):
        return True
    marker = D.read_marker(path)
    return bool(marker) and marker["role"] == "active" and marker["folderId"] not in known


def finish_seal_command(location: "D.Location") -> str:
    """The move to the folder in use, which finishes what the last one left."""
    where = "--default" if location.source == "default" else shlex.quote(
        location.folder or location.default_path)
    return f"cctally data-dir move {where} --yes"


# ── one-step renames ───────────────────────────────────────────────────────

_LINUX_RENAMEAT2 = {"x86_64": 316, "aarch64": 276, "arm64": 276, "riscv64": 276,
                    "i386": 353, "i686": 353, "armv7l": 382, "ppc64le": 357, "s390x": 347}
_UNSUPPORTED = frozenset((errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS, errno.EINVAL))


def _rename_with(a, b, *, darwin: int, linux: int) -> None:
    """``rename`` with a flag. Raises ``OSError``, ENOSYS where there is none."""
    import ctypes
    a, b = os.fsencode(a), os.fsencode(b)
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform == "darwin":
        call = getattr(libc, "renamex_np", None)
        if call is None:
            raise OSError(errno.ENOSYS, os.strerror(errno.ENOSYS))
        call.argtypes = (ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint)
        result = call(a, b, darwin)
    elif sys.platform.startswith("linux"):
        at_cwd = -100
        call = getattr(libc, "renameat2", None)
        if call is not None:
            call.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int,
                             ctypes.c_char_p, ctypes.c_uint)
            result = call(at_cwd, a, at_cwd, b, linux)
        else:
            number = _LINUX_RENAMEAT2.get(os.uname().machine)
            if number is None:
                raise OSError(errno.ENOSYS, os.strerror(errno.ENOSYS))
            result = libc.syscall(
                ctypes.c_long(number), ctypes.c_int(at_cwd), ctypes.c_char_p(a),
                ctypes.c_int(at_cwd), ctypes.c_char_p(b), ctypes.c_uint(linux))
    else:
        raise OSError(errno.ENOSYS, os.strerror(errno.ENOSYS))
    if result != 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), os.fsdecode(a), None, os.fsdecode(b))


def exchange(a, b) -> None:
    """Swap what two names lead to, in one atomic step."""
    try:
        _rename_with(a, b, darwin=0x2, linux=0x2)    # RENAME_SWAP, RENAME_EXCHANGE
    except OSError as exc:
        if exc.errno in _UNSUPPORTED or exc.errno == errno.EXDEV:
            raise ExchangeUnsupported(exc.errno, exc.strerror, os.fspath(a)) from exc
        raise


def rename_exclusive(a, b) -> None:
    """Rename ``a`` to ``b`` and never replace anything: a plain ``rename``
    replaces an empty folder without a word."""
    try:
        _rename_with(a, b, darwin=0x4, linux=0x1)    # RENAME_EXCL, RENAME_NOREPLACE
        return
    except OSError as exc:
        if exc.errno not in _UNSUPPORTED:
            raise
    if os.path.lexists(b):
        raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), os.fspath(b))
    os.rename(a, b)


def can_exchange(folder) -> "bool | None":
    """Whether ``exchange`` works in ``folder``, asked without writing. None
    when only trying can tell."""
    if sys.platform != "darwin":
        return None
    import ctypes
    import struct
    mount = os.path.realpath(folder)
    while not os.path.ismount(mount):
        mount = os.path.dirname(mount)
    # ATTR_BIT_MAP_COUNT; ATTR_VOL_INFO | ATTR_VOL_CAPABILITIES.
    wanted = struct.pack("=HHIIIII", 5, 0, 0, 0x80000000 | 0x00020000, 0, 0, 0)
    answer = ctypes.create_string_buffer(64)
    try:
        call = ctypes.CDLL(None, use_errno=True).getattrlist
    except AttributeError:
        return None
    call.argtypes = (ctypes.c_char_p, ctypes.c_char_p, ctypes.c_char_p,
                     ctypes.c_size_t, ctypes.c_uint)
    if call(os.fsencode(mount), wanted, answer, len(answer), 0) != 0:
        return None
    length, *words = struct.unpack_from("=I8I", answer.raw)
    if length < 36:
        return None
    interfaces, valid = words[1], words[5]
    swap = 0x00040000    # VOL_CAP_INT_RENAME_SWAP
    return bool(interfaces & swap) if valid & swap else None


def move_kind(source: str, target: str) -> str:
    """"rename" where one step can take the folder to ``target``, else "copy".

    The tests replace this function to copy within one volume."""
    parent = os.path.dirname(target)
    one_volume = os.stat(source).st_dev == os.stat(parent).st_dev
    if (one_volume and can_exchange(parent) is not False
            and os.access(os.path.dirname(source), os.W_OK | os.X_OK)):
        return "rename"
    return "copy"


# ── what is in a folder ────────────────────────────────────────────────────

class _Entry(NamedTuple):
    kind: str                      # "file" | "folder" | "link"
    size: int
    mtime_ns: int
    inode: int
    mode: int
    text: "str | None"


def _is_finder_file(folder: str, name: str) -> bool:
    """``.DS_Store``, and the ``._x`` in which macOS keeps the extended
    attributes of ``x`` on a volume that has none."""
    if name == ".DS_Store":
        return True
    if not name.startswith("._") or not os.path.lexists(os.path.join(folder, name[2:])):
        return False
    try:
        with open(os.path.join(folder, name), "rb") as stream:
            return stream.read(4) == b"\x00\x05\x16\x07"
    except OSError:
        return False


def _is_live_database(name: str) -> bool:
    return name in _NAMED_DATABASES or _INDEX_RE.match(name) is not None


def _contents(folder) -> "list[str]":
    """The names in ``folder`` without cctally's marker and the Finder's files.
    A folder with none of them left counts as empty."""
    folder = os.fspath(folder)
    return [name for name in os.listdir(folder)
            if name != D.MARKER_NAME and not _is_finder_file(folder, name)]


def holds_data(folder) -> bool:
    return any(os.path.lexists(os.path.join(folder, name)) for name in _DATA_MEMBERS)


def _remove_empty(folder) -> None:
    """Remove a folder for which ``_contents`` is empty. ``rmdir`` refuses one
    that is not."""
    if not _contents(folder):
        for name in os.listdir(folder):
            os.unlink(os.path.join(folder, name))
    os.rmdir(folder)


def _list(root: str) -> "tuple[dict[str, _Entry], list[tuple[str, str]]]":
    """Everything a copy takes over, by relative path, and what it cannot take.

    Left out: the root marker, the Finder's files, sockets, and the ``-shm`` and
    the empty ``-wal`` of the live databases. Nothing below a link is listed."""
    found: "dict[str, _Entry]" = {}
    problems: "list[tuple[str, str]]" = []
    real_root = os.path.realpath(root)
    device = os.stat(root).st_dev

    def refuse(code, path, why):
        problems.append((code, f"{path} {why}"))

    def visit(folder: str, prefix: str) -> None:
        try:
            names = sorted(os.listdir(folder))
        except OSError as exc:
            refuse("source-unreadable", folder, f"cannot be read: {exc.strerror}")
            return
        for name in names:
            path, relative = os.path.join(folder, name), prefix + name
            if _is_finder_file(folder, name) or relative == D.MARKER_NAME:
                continue
            info = os.lstat(path)
            mode = info.st_mode
            if stat.S_ISSOCK(mode):
                continue
            if stat.S_ISLNK(mode):
                text = os.readlink(path)
                inside = os.path.realpath(path)
                if os.path.isabs(text) or not (
                        inside == real_root or inside.startswith(real_root + os.sep)):
                    refuse("source-link", path, f"is a link to {text}, outside the folder. "
                           "Replace it with what it leads to, or remove it")
                found[relative] = _Entry("link", 0, info.st_mtime_ns, info.st_ino, 0, text)
            elif stat.S_ISDIR(mode):
                if info.st_dev != device:
                    refuse("source-mount", path, "is another mounted volume. Unmount it")
                    continue
                found[relative] = _Entry("folder", 0, 0, info.st_ino, stat.S_IMODE(mode), None)
                visit(path, relative + "/")
            elif stat.S_ISREG(mode):
                if not prefix and (
                        name.endswith("-shm") or name.endswith("-wal") and not info.st_size
                        ) and _is_live_database(name[:-len("-shm")]):
                    continue
                if not os.access(path, os.R_OK):
                    refuse("source-unreadable", path, "cannot be read. Check its permissions")
                found[relative] = _Entry("file", info.st_size, info.st_mtime_ns,
                                         info.st_ino, stat.S_IMODE(mode), None)
            else:
                refuse("source-special", path, "is not a file, a folder or a link. Remove it")

    visit(root, "")
    return found, problems


def pending_recovery_blockers(folder) -> "list[tuple[str, str]]":
    """Repairs in progress. Their records name absolute paths or the identity of
    files, so they have to end where they started."""
    folder = os.fspath(folder)

    def there(name):
        return os.path.lexists(os.path.join(folder, name))

    found = []
    for db, advice in (("stats.db", "Run: cctally db unblock --db stats"),
                       ("cache.db", "Run cctally doctor and follow its advice"),
                       ("conversations.db", "Run: cctally cache-sync")):
        if there(f"{db}.quarantine-pending.json"):
            found.append(("pending-quarantine",
                          f"{db} has an unfinished recovery. {advice}."))
        if there(f"{db}.repairing"):
            found.append(("pending-repair", f"{db} is being repaired. {advice}."))
    names = os.listdir(folder)
    if there("stats.db.publication") or any(map(_SCRATCH_RE.match, names)):
        found.append(("pending-publication", "A rebuild of stats.db was interrupted. "
                      "Run: cctally db rebuild --db stats."))
    if there("stats-corruption-heal.pending"):
        found.append(("pending-heal", "A repair of stats.db is waiting. Run cctally doctor, "
                      "and try again when it reports stats.db as healthy."))
    if any(n.startswith(".reclaim-pending-") and n.endswith(".json") for n in names):
        found.append(("pending-reclaim", "A cleanup of old recovery files was interrupted. "
                      "Run: cctally db prune --yes."))
    return found


# ── other processes ────────────────────────────────────────────────────────

def _users_of(paths) -> "dict[int, str] | None":
    """The other processes that have one of ``paths`` open, by pid. None when
    that cannot be found out. A shell that merely stands in a folder does not
    count."""
    paths = [os.fspath(path) for path in paths if os.path.lexists(path)]
    if not paths:
        return {}
    lsof = shutil.which("lsof") or next(
        (p for p in ("/usr/sbin/lsof", "/usr/bin/lsof") if os.access(p, os.X_OK)), None)
    users: "dict[int, str]" = {}
    if lsof:
        try:
            # `-f`: a path is a file, also when it is a mount point.
            done = subprocess.run([lsof, "-w", "-f", "-F", "pcf", "--", *paths],
                                  capture_output=True, text=True, errors="replace",
                                  stdin=subprocess.DEVNULL, timeout=LSOF_S, check=False)
        except (OSError, subprocess.TimeoutExpired):
            return None
        if done.returncode not in (0, 1):
            return None
        pid, name = None, ""
        for line in done.stdout.splitlines():
            tag, value = line[:1], line[1:]
            if tag == "p":
                pid, name = int(value), ""
            elif tag == "c":
                name = value
            elif tag == "f" and pid is not None and value not in ("cwd", "rtd"):
                users[pid] = name
    elif os.path.isdir("/proc/self/fd"):
        wanted = set()
        for path in paths:
            with contextlib.suppress(OSError):
                info = os.stat(path)
                wanted.add((info.st_dev, info.st_ino))
        for pid in filter(str.isdigit, os.listdir("/proc")):
            with contextlib.suppress(OSError):
                for fd in os.listdir(f"/proc/{pid}/fd"):
                    with contextlib.suppress(OSError):
                        info = os.stat(f"/proc/{pid}/fd/{fd}")
                        if (info.st_dev, info.st_ino) in wanted:
                            name = pathlib.Path(f"/proc/{pid}/comm").read_text().strip()
                            users[int(pid)] = name
    else:
        return None
    users.pop(os.getpid(), None)
    return users


def _named(users: "dict[int, str]") -> str:
    """``users`` for a message. A cctally process is named by its command, since
    the system knows it only as Python."""
    names = {pid: name or "process" for pid, name in users.items()}
    listing = ""
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        listing = subprocess.run(
            ["ps", "-ww", "-o", "pid=,command=", "-p", ",".join(map(str, names))],
            capture_output=True, text=True, errors="replace",
            stdin=subprocess.DEVNULL, timeout=5, check=False).stdout
    for line in listing.splitlines():
        pid, *words = line.split()
        program = next((n for n, word in enumerate(words)
                        if os.path.basename(word) == "cctally"), None)
        if program is not None and names.get(int(pid), "").lower().startswith("python"):
            names[int(pid)] = " ".join(["cctally", *words[program + 1:program + 2]])
    return ", ".join(f"{name} (pid {pid})" for pid, name in sorted(names.items()))


def _process_blockers(folder) -> "list[tuple[str, str]]":
    """Processes that use ``folder`` without a folder lock, because they started
    before this version (spec §4.7 step 3)."""
    import _lib_write_io
    live = [d for d in _lib_write_io.read_instance_descriptors(folder)
            if d["pid"] != os.getpid() and _lib_write_io.descriptor_is_live(d)]
    if live:
        return [("dashboard-running",
                 f"A dashboard is running (pid {live[0]['pid']}, port {live[0]['port']}). "
                 "Stop it, and start it again afterwards.")]
    folder = os.fspath(folder)
    names = [n for n in os.listdir(folder)
             if n.endswith(".lock") or _is_live_database(
                 n.removesuffix("-wal").removesuffix("-shm").removesuffix("-journal"))]
    journal = os.path.join(folder, "journal")
    if os.path.isdir(journal):
        names += [os.path.join("journal", n) for n in os.listdir(journal)]
    users = _users_of(os.path.join(folder, name) for name in names)
    if users is None:
        return [("processes-unknown", f"cctally could not find out which processes use {folder}: "
                 "lsof is missing or did not answer. Try again, or install lsof.")]
    if users:
        return [("folder-in-use", f"These processes use {folder}: {_named(users)}. "
                 "Stop them, or try again when they have finished.")]
    return []


# ── locks (spec §4.3, §4.7) ────────────────────────────────────────────────

class _Locks:
    """The exclusive locks of one location change, released together."""

    def __init__(self):
        self._fds: "dict[tuple[int, int], int]" = {}
        self._store_fds: "list[int]" = []

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        for fd in reversed(self._store_fds):
            os.close(fd)
        for fd in self._fds.values():
            os.close(fd)
        self._fds, self._store_fds = {}, []

    def _take(self, path, timeout_s):
        try:
            return D.lock_exclusive(path, timeout_s)
        except OSError as exc:    # Also one that cannot be opened.
            raise LocationError([(
                "no-locks", f"{path} cannot be locked ({exc.strerror or exc}), so cctally "
                "cannot keep other processes away from it during a move.")], exit_code=3) from exc

    def home(self, home) -> None:
        fd = self._take(home, HOME_LOCK_S)
        if fd is None:
            raise LocationError([("busy", "Another cctally command is setting up or moving the "
                                  "data folder. Run this again when it has finished.")])
        info = os.fstat(fd)
        self._fds[(info.st_dev, info.st_ino)] = fd

    def folder(self, path) -> None:
        """Lock ``path`` once, whichever way it is spelled. A path without a
        folder is skipped."""
        try:
            info = os.stat(path)
        except OSError:
            return
        if not stat.S_ISDIR(info.st_mode) or (info.st_dev, info.st_ino) in self._fds:
            return
        fd = self._take(path, FOLDER_LOCK_S)
        if fd is None:
            users = _users_of([path])
            who = f": {_named(users)}" if users else ""
            raise LocationError([(
                "folder-in-use", f"{path} is used by another cctally process{who}. A running "
                "dashboard has to be stopped first.")])
        held = os.fstat(fd)
        self._fds[(held.st_dev, held.st_ino)] = fd

    def holds(self, path) -> bool:
        """Whether ``path`` itself, not a link there, is a folder locked here."""
        try:
            info = os.lstat(path)
        except OSError:
            return False
        return stat.S_ISDIR(info.st_mode) and (info.st_dev, info.st_ino) in self._fds

    def stores(self, folder, names) -> None:
        from _lib_cache_writer_lock import acquire_ordered_flocks
        for name in names:
            path = pathlib.Path(folder) / name
            held = acquire_ordered_flocks([(path, fcntl.LOCK_EX)], timeout=STORE_LOCK_S)
            if held is None:
                raise LocationError([(
                    "store-busy", f"Another process holds {path}. Try again when it has "
                    "finished.")])
            self._store_fds += held


def _store_locks() -> "tuple[str, ...]":
    """The lock-order law (docs/journal-gotchas.md) up to SQLite. The owner locks
    of the transcript indexes come before every other lock."""
    core = _cctally_core
    return ("transcripts-claude.owner.lock", "transcripts-codex.owner.lock", *(
        path.name for path in (
            core.STATS_LOCK_MAINTENANCE_PATH, core.CACHE_LOCK_MAINTENANCE_PATH,
            core.CONVERSATIONS_LOCK_MAINTENANCE_PATH, core.JOURNAL_INGEST_LOCK_PATH,
            core.CACHE_LOCK_PATH, core.CACHE_LOCK_CODEX_PATH,
            core.CACHE_LOCK_ANTIGRAVITY_PATH, core.CONVERSATIONS_LOCK_PATH,
            core.CONVERSATIONS_LOCK_CODEX_PATH, core.ARTIFACT_RETENTION_LOCK_PATH)))


def _leaf_locks() -> "tuple[str, ...]":
    """After SQLite. ``journal.lock`` is the leaf."""
    return (_cctally_core.CONFIG_LOCK_PATH.name, _cctally_core.JOURNAL_LOCK_PATH.name)


# ── the target ─────────────────────────────────────────────────────────────

def spell(raw) -> str:
    """The path that is recorded: absolute, with every link above it resolved."""
    path = _entry_of(raw)
    return os.path.realpath(path) if os.path.isdir(path) else path


def _entry_of(raw) -> str:
    """``raw`` with every link above it resolved, but not one at the path."""
    folder, name = os.path.split(os.path.abspath(os.path.expanduser(os.fspath(raw))))
    return os.path.join(os.path.realpath(folder), name)


def _inside(path, root) -> bool:
    """Whether ``path`` is ``root`` or below it, compared by identity."""
    path = os.path.realpath(path)
    while not D.same_place(path, root):
        parent = os.path.dirname(path)
        if parent == path:
            return False
        path = parent
    return True


def _provider_roots(home) -> "list[pathlib.Path]":
    """The folders in which the providers keep their own files."""
    home = pathlib.Path(home)
    roots = [home / ".claude", home / ".config" / "claude", home / ".codex"]
    for name in ("CLAUDE_CONFIG_DIR", "CODEX_HOME"):
        for part in os.environ.get(name, "").split(","):
            if part.strip():
                roots.append(pathlib.Path(os.path.expanduser(part.strip())).absolute())
    import _lib_antigravity_paths
    roots += _lib_antigravity_paths.protected_roots(os.environ, home, None)
    return roots


def _target_blockers(home, path: str, location: "D.Location", *,
                     adopt: bool = False) -> "list[tuple[str, str]]":
    """Why ``path`` cannot be the data folder (spec §4.6), without writing.
    ``adopt`` accepts a folder that already holds data."""
    parent = os.path.dirname(path)
    default = location.default_path
    if os.path.ismount(path):
        return [("target-mount-point",
                 f"{path} is the top of a disk. Choose a folder on it, such as "
                 f"{os.path.join(path, 'cctally')}: when the disk is away, that folder is "
                 "missing, and cctally notices.")]
    if not os.path.isdir(parent):
        return [("target-parent", f"{parent} does not exist. Create it, or connect its disk.")]
    if D.is_sibling(home, path) or any(
            _inside(path, pathlib.Path(default).with_name(name)) for name in D.SIBLING_NAMES):
        return [("target-reserved", f"{path} belongs to a development copy of cctally.")]
    root = next((r for r in _provider_roots(home) if _inside(path, r)), None)
    if root is not None:
        return [("target-reserved", f"{path} is inside {root}, which belongs to another program.")]
    for entry in (*location.inactive, *({"path": p} for p in location.leftovers)):
        if (not _inside(path, entry["path"]) or _was_removed(entry["path"])
                or adopt and _reclaimed(location, path)):
            continue
        if not os.path.lexists(entry["path"]):
            return [("target-retained", f"A copy that cctally no longer uses was at "
                     f"{entry['path']}, and its disk may not be connected. Choose another "
                     "folder.")]
        return [("target-retained", f"{path} is in {entry['path']}, a copy that cctally no "
                 "longer uses. Choose another folder, or remove that copy first: "
                 f"{removal_command(entry['path'])}")]
    if not adopt and location.folder:
        if _inside(path, location.folder):
            return [("target-overlaps", f"{path} is inside the current data folder.")]
        if os.path.isdir(path) and _inside(location.folder, path):
            return [("target-overlaps", f"{path} contains the current data folder.")]
    if not os.access(parent, os.W_OK | os.X_OK):
        return [("target-parent", f"{parent} is not writable.")]
    if not os.path.lexists(path):
        return []
    if not os.path.isdir(path) or os.path.islink(path):
        return [("target-not-a-folder", f"{path} is not a folder.")]
    try:
        marker, contents = D.read_marker(path), _contents(path)
    except OSError as exc:
        return [("target-unsuitable", f"{path} cannot be read: {exc.strerror}.")]
    if marker and marker["role"] != "active":
        what = "an unfinished copy" if marker["role"] == "incoming" else "a replaced copy"
        return [("target-retained", f"{path} is {what} from an earlier move. Choose another "
                 f"folder, or remove it first: {removal_command(path)}")]
    if contents and not adopt:
        return [("target-not-empty", f"{path} is not empty.")]
    return []


def _probe_target(path: str, *, timestamps=()) -> "list[str]":
    """Try what cctally needs in a temporary folder beside ``path``, and remove
    it again. Returns notes; raises :class:`LocationError`."""
    parent = os.path.dirname(path)
    probe = os.path.join(parent, f".cctally-probe-{uuid.uuid4().hex[:12]}")
    notes = []

    def unsuitable(why):
        return LocationError([("target-unsuitable", f"{parent} cannot hold cctally's data: "
                               f"{why}.")])

    try:
        os.mkdir(probe, 0o700)
        try:
            info = os.stat(probe)
            if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) & 0o077:
                raise unsuitable("its filesystem cannot keep a folder private to you")
            try:
                fd = D.lock_exclusive(probe, 0)
            except D.LockUnsupported as exc:
                raise unsuitable("its filesystem has no folder locks") from exc
            if fd is not None:
                os.close(fd)
            one, two = os.path.join(probe, "one"), os.path.join(probe, "two")
            for name in (one, two):
                with open(name, "wb") as stream:
                    stream.write(name.encode())
            os.replace(one, two)
            with open(two, "rb") as stream:
                if stream.read() != one.encode():
                    raise unsuitable("it does not replace files safely")
            try:
                os.link(two, one)
            except OSError:
                notes.append("This disk has no hard links, so `cctally db backup` needs a "
                             "--output on another disk.")
            for value in timestamps:
                os.utime(two, ns=(value, value))
                if os.stat(two).st_mtime_ns != value:
                    raise unsuitable(
                        "its filesystem rounds timestamps, and this installation still has "
                        "status-line files from an older cctally that depend on them")
            database = os.path.join(probe, "wal.db")
            for _attempt in range(2):
                with contextlib.closing(sqlite3.connect(database)) as conn:
                    mode = conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]
                    conn.execute("CREATE TABLE IF NOT EXISTS probe (value)")
                    conn.execute("INSERT INTO probe VALUES (1)")
                    conn.commit()
            if mode != "wal":
                raise unsuitable("SQLite cannot use its write-ahead log there")
        finally:
            shutil.rmtree(probe, ignore_errors=True)
    except (OSError, sqlite3.Error) as exc:
        raise unsuitable(getattr(exc, "strerror", None) or str(exc)) from exc
    return notes


def _probe_exchange(a, b) -> bool:
    """Whether a folder in ``a`` and a link in ``b`` can be exchanged."""
    token = uuid.uuid4().hex[:12]
    folder, link = (os.path.join(a, f".cctally-probe-{token}"),
                    os.path.join(b, f".cctally-probe-{token}-link"))
    try:
        os.mkdir(folder, 0o700)
        os.symlink(folder, link)
        exchange(folder, link)
        return os.path.islink(folder) and not os.path.islink(link)
    except ExchangeUnsupported:
        return False
    finally:
        for path in (folder, link):
            with contextlib.suppress(OSError):
                os.unlink(path) if os.path.islink(path) else os.rmdir(path)


def _legacy_spool_times(folder) -> "set[int]":
    """The timestamps of the status-line files of older versions, which the
    journal compares (spec §3)."""
    core, times = _cctally_core, set()
    roots = [core.STATUSLINE_OBSERVE_MARKER_PATH, core.STATUSLINE_PERSIST_LOCK_PATH,
             core.STATUSLINE_CANDIDATE_DIR, core.STATUSLINE_SELECTED_PATH,
             core.STATUSLINE_TRANSPORT_MARKER_PATH, core.STATUSLINE_AUTHORITATIVE_7D_PATH,
             core.STATUSLINE_AUTHORITATIVE_5H_PATH]
    for root in (core.STATUSLINE_ACCOUNT_BOUND_V1_DIR, core.STATUSLINE_ACCOUNT_BOUND_V2_DIR):
        roots += [root / "accounts", root / "transport.last"]
    for path in roots:
        try:
            path = os.path.join(folder, path.relative_to(core.APP_DIR))
        except ValueError:
            continue    # Not in the data folder, so it does not move.
        files = [path] if os.path.isfile(path) else [
            os.path.join(top, name) for top, _dirs, names in os.walk(path) for name in names]
        for name in files:
            with contextlib.suppress(OSError):
                times.add(os.lstat(name).st_mtime_ns)
    return times


def _pin_blockers(home, *folders) -> "list[tuple[str, str]]":
    """An Antigravity registration names its folder in agy's own settings. One
    that names it by another path than the default one would keep writing there."""
    import _lib_antigravity_setup
    default = os.fspath(D.default_data_dir(home))
    found = []
    for flag, path in _lib_antigravity_setup.registered_data_dirs(home):
        if os.path.abspath(path) == default or not any(
                D.same_place(path, folder) for folder in folders if folder):
            continue
        prefix = ("" if D.same_place(path, default)
                  else f"CCTALLY_DATA_DIR={shlex.quote(path)} ")
        found.append((
            "antigravity-pin",
            f"Antigravity was set up to write to {path} directly. Remove that first: "
            f"{prefix}cctally setup {flag} --uninstall. Then run this again, and set it up "
            f"again afterwards: cctally setup {flag}"))
    return found


# ── the plan ───────────────────────────────────────────────────────────────

def plan_move(target: "str | None", *, to_default: bool) -> MovePlan:
    """What a move to ``target`` would do, and everything that can be found
    against it without writing."""
    home = pathlib.Path.home()
    return _plan(home, D.classify(home), target, to_default)


def _blocked(target, to_default, *blockers) -> MovePlan:
    return MovePlan("copy", "", target, to_default, 0, 0, 0, False, tuple(blockers), ())


def _is_own_leftover(location: "D.Location", path: str) -> bool:
    """Whether ``path`` is what an unfinished move, not yet switched, left at
    its target. Recovery takes it away."""
    move = location.move
    if not move or location.phase != "uncommitted" or path != move["to"]["path"]:
        return False
    if os.path.islink(path):
        return os.readlink(path) == path
    marker = D.read_marker(path) if os.path.isdir(path) else None
    return bool(marker) and marker["role"] == "incoming" and (
        marker["folderId"] == move["to"]["folderId"])


def _is_there(location: "D.Location", target: str, to_default: bool) -> bool:
    """Whether the folder in use is the one that is asked for."""
    if not location.folder or not os.path.isdir(location.folder):
        return False
    if to_default:
        return not os.path.islink(location.default_path)
    return D.same_place(target, location.folder)


def _plan(home, location: "D.Location", target, to_default, *,
          kind: "str | None" = None) -> MovePlan:
    default = location.default_path
    target = default if to_default else spell(target)
    if location.problem:
        code = "unfinished-move" if location.move else location.state
        return _blocked(target, to_default,
                        (code, f"{location.problem}. {location.next_step}"))
    source = location.folder if os.path.islink(default) else default
    if not os.path.isdir(source):
        return _blocked(target, to_default, (
            "no-data", f"There is no data to move yet. Choose the folder with: "
            f"cctally setup --data-dir {shlex.quote(target)}"))
    notes = []
    if location.move:
        verb = "finishes" if location.phase == "committed" else "undoes"
        notes.append(f"This first {verb} the interrupted move from "
                     f"{location.move['from']['path']} to {location.move['to']['path']}.")
    if _is_there(location, target, to_default):
        notes += [f"This also write-protects the replaced copy {entry['path']}."
                  for entry in location.inactive if not entry["sealed"]]
        return MovePlan("none", source, target, to_default, 0, 0, 0, False, (), tuple(notes))

    blockers = []
    own = _is_own_leftover(location, target)
    if to_default:
        if not os.access(os.path.dirname(default), os.W_OK | os.X_OK):
            blockers.append(("home-unwritable", f"{os.path.dirname(default)} is not writable."))
    elif not own:
        blockers += _target_blockers(home, target, location)
    parent = os.path.dirname(target)
    if not os.path.isdir(parent) or any(code in _INVALID_TARGET for code, _t in blockers):
        return _blocked(target, to_default, *blockers)._replace(source=source)

    kind = kind or move_kind(source, target)
    # The default path is exchanged unless a link is renamed over it.
    needs_home = to_default or source == default
    if needs_home and can_exchange(os.path.dirname(default)) is False:
        blockers.append((
            "home-exchange", f"The filesystem of {os.path.dirname(default)} cannot switch "
            "folders in one step, so a move could not be made safe there."))
    listing, problems = _list(source)
    blockers += problems[:5]
    blockers += [b for b in pending_recovery_blockers(source)
                 if kind == "copy" or b[0] != "pending-reclaim"]
    blockers += _pin_blockers(home, source, target)
    blockers += _process_blockers(source)
    size = sum(entry.size for entry in listing.values())
    files = sum(entry.kind == "file" for entry in listing.values())
    free = shutil.disk_usage(parent).free
    if kind == "copy" and free < size * _SPACE_FACTOR:
        blockers.append((
            "target-space", f"{parent} has {_size(free)} free. The copy needs "
            f"{_size(int(size * _SPACE_FACTOR))}."))
    return MovePlan(kind, source, target, to_default, files, size, free, kind == "copy",
                    tuple(blockers), tuple(notes))


# ── progress ───────────────────────────────────────────────────────────────

class _Progress:
    """A line on stderr every few seconds of a long copy or check, so that
    nobody takes it for a hang and kills it."""

    EVERY_S = 3.0

    def __init__(self):
        self._next = time.monotonic() + self.EVERY_S
        self._what, self._done, self._total = "", 0, 0

    def start(self, what: str, total: int) -> None:
        self._what, self._done, self._total = what, 0, total

    def say(self, text: str) -> None:
        with contextlib.suppress(OSError, ValueError):
            print(f"cctally: {text}", file=sys.stderr, flush=True)

    def advance(self, count: int) -> None:
        self._done += count
        now = time.monotonic()
        if now >= self._next:
            self._next = now + self.EVERY_S
            self.say(f"{self._what}: {_size(self._done)} of {_size(self._total)}")


# ── copying ────────────────────────────────────────────────────────────────

def _uncached(fd: int) -> None:
    """Read what the disk has, not what the memory remembers of the write."""
    with contextlib.suppress(OSError):
        if hasattr(fcntl, "F_NOCACHE"):
            fcntl.fcntl(fd, fcntl.F_NOCACHE, 1)
        elif hasattr(os, "posix_fadvise"):
            os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)


def _copy_file(source: str, target: str, entry: _Entry, progress) -> str:
    """Copy one file and return the SHA-256 of what was read."""
    digest = hashlib.sha256()
    with open(source, "rb", buffering=0) as stream:
        _uncached(stream.fileno())
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            _uncached(fd)
            while True:
                chunk = stream.read(_CHUNK)
                if not chunk:
                    break
                digest.update(chunk)
                view = memoryview(chunk)
                while view:
                    view = view[os.write(fd, view):]
                progress.advance(len(chunk))
            with contextlib.suppress(OSError):    # exFAT keeps no permissions.
                os.fchmod(fd, entry.mode)
            os.utime(fd, ns=(entry.mtime_ns, entry.mtime_ns))
            os.fsync(fd)
        finally:
            os.close(fd)
    return digest.hexdigest()


def _hash_file(path: str, progress) -> str:
    digest = hashlib.sha256()
    with open(path, "rb", buffering=0) as stream:
        _uncached(stream.fileno())
        while True:
            chunk = stream.read(_CHUNK)
            if not chunk:
                return digest.hexdigest()
            digest.update(chunk)
            progress.advance(len(chunk))


def _composed(listing: "dict[str, _Entry]") -> "dict[str, str]":
    """Relative paths by their composed form: HFS+ stores decomposed names."""
    return {unicodedata.normalize("NFC", name): name for name in listing}


# ── the switch and its links (spec §4.8) ───────────────────────────────────

def _spare_link(move: dict, default: str) -> str:
    return os.path.join(os.path.dirname(default), f".cctally-link-{move['id']}")


def _make_link(path: str, text: str) -> None:
    """A link at ``path``, also when a killed run already made this one."""
    try:
        os.symlink(text, path)
    except FileExistsError:
        if not os.path.islink(path) or os.readlink(path) != text:
            raise
    D.fsync_dir(os.path.dirname(path))


def _remove_link(path: "str | None", move: dict) -> bool:
    """Remove one of the move's own links. Anything else at ``path`` stays."""
    if not path:
        return False
    try:
        text = os.readlink(path)
    except OSError:
        return False
    if text not in (move["from"]["path"], move["to"]["path"], move.get("linkText")):
        return False
    os.unlink(path)
    D.fsync_dir(os.path.dirname(path))
    return True


def _save_record(home, record: dict) -> None:
    """Write the record, or remove one that says nothing: an installation at the
    default path without retained copies is an ordinary one."""
    empty = not (record.get("active") or record.get("move") or record.get("retained"))
    D.write_record(home, None if empty else record)


def _tidy(move: dict, default: str, step) -> None:
    """Step 16. Every part can be repeated."""
    source, target = move["from"]["path"], move["to"]["path"]
    if target == default:
        # The exchange put the former default link where the folder came from.
        if _remove_link(move["stagingPath"] if move["kind"] == "copy" else source, move):
            step("16-unlink")
    elif move["kind"] == "rename" and source != default:
        if os.readlink(default) != target:
            spare = _spare_link(move, default)
            _make_link(spare, target)
            step("16-link")
            os.replace(spare, default)
            D.fsync_dir(os.path.dirname(default))
            step("16-relink")
        if _remove_link(source, move):
            step("16-unlink")


def _complete(home, default: str, step) -> None:
    """Steps 16 to 18 of a move that has switched."""
    record = D.read_record(home)
    move = record["move"]
    _tidy(move, default, step)
    target = move["to"]["path"]
    marker = D.read_marker(target)
    if marker["role"] != "active":
        D.write_marker(target, {"folderId": marker["folderId"], "role": "active"})
        step("17-marker")
    retained = list(record["retained"])
    if move["kind"] == "copy":
        retained.append({"path": D.replaced_path(move), "folderId": move["from"]["folderId"],
                         "retainedAt": _now(), "sealed": False})
    active = None if target == default else {
        "path": target, "folderId": move["to"]["folderId"], "since": _now()}
    _save_record(home, {**record, "active": active, "move": None, "retained": retained})
    step("18-record")


def _undo(home, default: str) -> None:
    """Take back a move that has not switched (spec §4.9). The record of the
    move goes last, so a failure on the way can be tried again."""
    record = D.read_record(home)
    move = record["move"]
    target, staging = move["to"]["path"], move.get("stagingPath")
    if move["kind"] == "copy":
        if target != default and os.path.isdir(target) and not os.path.islink(target):
            marker = D.read_marker(target)
            if marker and marker["role"] == "incoming" and (
                    marker["folderId"] == move["to"]["folderId"]):
                rename_exclusive(target, staging)
                D.fsync_dir(os.path.dirname(target))
        _remove_link(move.get("originalPath"), move)
        _remove_link(_spare_link(move, default), move)
        with contextlib.suppress(OSError):
            os.rmdir(staging)    # A kill came before its marker: still empty.
    elif target != default:
        _remove_link(target, move)
    _save_record(home, {**record, "move": None})


# ── sealing (spec §4.7 step 19) ────────────────────────────────────────────

def _seal(folder: str, entry: dict, active_path: str, step) -> "tuple[list[str], list[str]]":
    """Mark a replaced folder and take its write permissions away. Returns what
    failed, and notes."""
    failed, notes, linked = [], [], 0
    marker = D.read_marker(folder)
    if marker["role"] != "retained":
        if not os.access(folder, os.W_OK):
            os.chmod(folder, 0o700)
        D.write_marker(folder, {"folderId": entry["folderId"], "role": "retained",
                                "activePath": active_path})
        step("19-marker")

    def protect(path, mode):
        try:
            if stat.S_IMODE(os.lstat(path).st_mode) != mode:
                os.chmod(path, mode)
                step("19-mode")
        except OSError as exc:
            failed.append(f"{path}: {exc.strerror}")

    for root, _dirs, files in os.walk(
            folder, topdown=False, onerror=lambda exc: failed.append(str(exc))):
        for name in files:
            path = os.path.join(root, name)
            info = os.lstat(path)
            if not stat.S_ISREG(info.st_mode):
                continue
            if info.st_nlink > 1:
                linked += 1    # The other name of this file is not cctally's.
                continue
            protect(path, 0o400)
        protect(root, 0o500)
    if linked:
        notes.append(f"{linked} files in {folder} have a second name elsewhere, so they stay "
                     "writable.")
    if not failed and stat.S_IMODE(os.lstat(folder).st_mode) != 0o500:
        notes.append(f"The filesystem of {folder} keeps no permissions. cctally does not write "
                     "there, but other programs can.")
    return failed, notes


def _was_removed(path: str) -> bool:
    """Whether a folder is gone while its disk is there. An empty parent on the
    system's or the home's own disk may be the place where that disk is usually
    mounted."""
    parent = os.path.dirname(path)
    try:
        return not os.path.lexists(path) and (
            os.path.ismount(parent) or bool(os.listdir(parent))
            or os.stat(parent).st_dev not in (
                os.stat("/").st_dev, os.stat(pathlib.Path.home()).st_dev))
    except OSError:
        return False


def _unsealed(home) -> "list[dict]":
    """The retained copies that can be sealed now."""
    record = D.read_record(home)
    found = []
    for entry in record["retained"] if record else ():
        if entry.get("sealed"):
            continue
        path = entry["path"]
        if _was_removed(path):
            found.append(entry)
            continue
        with contextlib.suppress(OSError):
            marker = None if os.path.islink(path) else D.read_marker(path)
            if marker and marker["folderId"] == entry["folderId"]:
                found.append(entry)
    return found


def _seal_all(home, locks: _Locks, step) -> "tuple[list[str], list[str]]":
    """Seal every retained copy that is not sealed yet. A copy whose disk is
    away waits for the next move."""
    failed, notes = [], []
    for entry in _unsealed(home):
        path = entry["path"]
        location = D.classify(home, scan=False)
        if location.folder and D.same_place(path, location.folder):
            continue    # Never the folder in use, whatever the record says.
        if os.path.lexists(path):
            locks.folder(path)
            bad, more = _seal(path, entry, location.folder or location.default_path, step)
            failed += bad
            notes += more
            if bad:
                continue
        record = D.read_record(home)
        D.write_record(home, {**record, "retained": [
            {**e, "sealed": True} if e["folderId"] == entry["folderId"] else e
            for e in record["retained"]]})
        step("19-record")
    return failed, notes


# ── the move (spec §4.7) ───────────────────────────────────────────────────

def _refuse_checkout(home) -> None:
    """The #142 guard: a development binary never moves the installed data, also
    with its folder detection switched off."""
    if (_cctally_core._has_git_checkout_marker()
            and _cctally_core.is_protected_data_dir(D.default_data_dir(home))):
        raise LocationError([("context", "This is a development copy of cctally. Run the "
                              "installed cctally to choose or move its data folder.")])


def _raise_blockers(plan: MovePlan) -> MovePlan:
    if plan.blockers:
        raise LocationError(plan.blockers)
    return plan


def recover(home, location: "D.Location", step=_nothing) -> "str | None":
    """Finish or take back an unfinished move, by what the folders show (spec
    §4.9). The caller holds the locks of steps 1 to 4. Returns "finished",
    "undone" or None."""
    if location.phase == "committed":
        _complete(home, location.default_path, step)
        return "finished"
    if location.phase == "uncommitted":
        _undo(home, location.default_path)
        return "undone"
    if location.move:
        raise LocationError([("unfinished-move",
                              f"{location.problem}. {location.next_step}")])
    return None


def _drain(folder: str, *, check: bool, progress) -> None:
    """Step 6: leave every live database complete in its main file. An index goes
    as it is when that fails: its log is copied, and a sync builds it again."""
    for name in filter(_INDEX_RE.match, sorted(os.listdir(folder))):
        with contextlib.suppress(sqlite3.Error), contextlib.closing(sqlite3.connect(
                f"{(pathlib.Path(folder) / name).absolute().as_uri()}?mode=rw", uri=True,
                timeout=STORE_LOCK_S, isolation_level=None)) as conn:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    for name in _NAMED_DATABASES:
        path = pathlib.Path(folder) / name
        if not path.is_file():      # A folder stands where conversations.db was.
            continue
        if name == "conversations.db":
            advice = "Run cctally cache-sync, which sets it aside, then try again."
        else:
            # #1063: only `--deep` reads all of the kept transcripts.
            doctor = ("cctally doctor --deep" if name == "transcripts-kept.db"
                      else "cctally doctor")
            advice = f"Run {doctor} and follow its advice, then try again."

        def refuse(why):
            return LocationError([("database", f"{path} {why}. {advice}")])

        journal = pathlib.Path(f"{path}-journal")
        if journal.exists() and journal.stat().st_size:
            raise refuse("was interrupted in the middle of a write")
        try:
            with contextlib.closing(sqlite3.connect(
                    f"{path.absolute().as_uri()}?mode=rw", uri=True, timeout=STORE_LOCK_S,
                    isolation_level=None)) as conn:
                if conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal":
                    if conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
                        raise refuse("is still being read by another process")
                if check:
                    if path.stat().st_size > 1 << 30:
                        progress.say(f"Checking {name} ({_size(path.stat().st_size)}). "
                                     "This can take minutes.")
                    if conn.execute("PRAGMA quick_check(1)").fetchone()[0] != "ok":
                        raise refuse("is damaged")
        except sqlite3.Error as exc:
            raise refuse(f"cannot be checked: {exc}") from exc
        wal = pathlib.Path(f"{path}-wal")
        if wal.exists() and wal.stat().st_size:
            raise refuse("still has changes outside its main file")


def _rebind_sidecars(source: str, copy: str, step) -> None:
    """Step 13. A backup's classification names its files by device and inode.
    One that was valid gets the identities of the copies."""
    from _lib_artifact_retention import backup_sidecar_applies

    def observed(root, stem):
        found = []
        for suffix in ("", "-wal", "-shm"):
            with contextlib.suppress(FileNotFoundError):
                info = os.stat(os.path.join(root, stem + suffix))
                found.append({"name": stem + suffix, "size": info.st_size,
                              "mtime": info.st_mtime, "device": info.st_dev,
                              "inode": info.st_ino})
        return found

    for name in sorted(os.listdir(copy)):
        if not name.endswith(_SIDECAR_SUFFIX):
            continue
        stem, path = name[:-len(_SIDECAR_SUFFIX)], os.path.join(copy, name)
        try:
            sidecar = json.loads(pathlib.Path(path).read_text())
        except (OSError, ValueError):
            continue
        if not backup_sidecar_applies(sidecar=sidecar, observed=observed(source, stem)):
            continue
        sidecar = {**sidecar, "members": observed(copy, stem)}
        temporary = f"{path}.tmp"
        with open(temporary, "x", encoding="utf-8") as stream:
            os.fchmod(stream.fileno(), stat.S_IMODE(os.stat(path).st_mode))
            json.dump(sidecar, stream, indent=2, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        D.fsync_dir(copy)
        if not backup_sidecar_applies(sidecar=sidecar, observed=observed(copy, stem)):
            raise LocationError([("copy", f"{path} does not match its copied backup.")],
                                exit_code=3)
        step("13-sidecar")


class _Copy:
    """Steps 9 to 14: a verified copy under its own name."""

    def __init__(self, source: str, move: dict, default: str, locks: _Locks, step, progress):
        self.source, self.move, self.default = source, move, default
        self.locks, self.step, self.progress = locks, step, progress
        self.staging = move["stagingPath"]
        self.made: "list[tuple[str, bool]]" = []    # (relative path, is a folder)
        self.started = False
        self.at = self.staging    # Where the copy is now.

    def run(self) -> str:
        """Returns the path at which the verified copy is."""
        os.mkdir(self.staging, 0o700)
        self.started = True
        D.fsync_dir(os.path.dirname(self.staging))
        self.step("9-folder")
        D.write_marker(self.staging, {"folderId": self.move["to"]["folderId"],
                                      "role": "incoming"})
        self.step("9-marker")
        self.locks.folder(self.staging)
        listing, problems = _list(self.source)
        if problems:
            raise LocationError(problems)
        digests = self._copy(listing)
        self.step("10-copy")
        self._verify(listing, digests)
        self.step("11-verify")
        self._recheck(listing)
        self.step("12-recheck")
        _rebind_sidecars(self.source, self.staging, self.step)
        if self.move["to"]["path"] == self.default:
            return self.staging
        target = self.move["to"]["path"]
        rename_exclusive(self.staging, target)
        self.at = target
        D.fsync_dir(os.path.dirname(target))
        self.step("14-rename")
        return target

    def _copy(self, listing) -> "dict[str, str]":
        digests, folders = {}, []
        self.progress.start("Copying", sum(e.size for e in listing.values()))
        for name, entry in listing.items():
            source, target = (os.path.join(root, name) for root in (self.source, self.staging))
            if entry.kind == "folder":
                os.mkdir(target, 0o700)
                folders.append((target, entry))
                self.made.append((name, True))
                continue
            self.made.append((name, False))
            if entry.kind == "link":
                os.symlink(entry.text, target)
            else:
                digests[name] = _copy_file(source, target, entry, self.progress)
            self.step("10-file")
        for target, entry in reversed(folders):
            info = os.stat(os.path.join(self.source, os.path.relpath(target, self.staging)))
            with contextlib.suppress(OSError):
                os.chmod(target, entry.mode)
            os.utime(target, ns=(info.st_mtime_ns, info.st_mtime_ns))
            D.fsync_dir(target)
        D.fsync_dir(self.staging)    # Flushes the drive's own cache as well.
        return digests

    def _verify(self, listing, digests) -> None:
        def differs(name, why):
            return LocationError([("copy", f"The copy of {name} {why}. The disk of "
                                   f"{self.staging} may be faulty.")], exit_code=3)

        copied, _problems = _list(self.staging)
        names = _composed(copied)
        self.progress.start("Checking the copy", sum(e.size for e in listing.values()))
        for name, entry in listing.items():
            there = names.pop(unicodedata.normalize("NFC", name), None)
            other = copied.get(there) if there is not None else None
            if other is None:
                raise differs(name, "is missing")
            if (other.kind, other.size, other.text) != (entry.kind, entry.size, entry.text):
                raise differs(name, "is different")
            if entry.kind == "file" and _hash_file(
                    os.path.join(self.staging, there), self.progress) != digests[name]:
                raise differs(name, "is different")
        if names:
            raise LocationError([("copy", f"{next(iter(names))} appeared in the copy.")],
                                exit_code=3)

    def _recheck(self, listing) -> None:
        now, _problems = _list(self.source)
        changed = sorted(n for n in listing.keys() | now.keys() if listing.get(n) != now.get(n))
        if changed:
            raise LocationError([("source-changed", f"{changed[0]} changed during the copy. A "
                                  "program other than this cctally is writing there. Stop it "
                                  "and try again.")])
        blockers = _process_blockers(self.source)
        if blockers:
            raise LocationError(blockers)

    def discard(self) -> "str | None":
        """After an undone move: remove what this run made. Returns the path of
        what stays: a file that something else put there, or a copy whose disk
        left."""
        if not self.started:
            return None
        if not os.path.isdir(self.staging):
            return None if _was_removed(self.at) else self.at
        marker = D.read_marker(self.staging)
        if marker and marker["folderId"] != self.move["to"]["folderId"]:
            return self.staging
        for name, is_folder in reversed(self.made):
            path = os.path.join(self.staging, name)
            with contextlib.suppress(OSError):
                if is_folder:
                    os.chmod(path, 0o700)
                    _remove_empty(path)
                else:
                    os.unlink(path)
        try:
            for name in os.listdir(self.staging):
                if name.endswith(f"{_SIDECAR_SUFFIX}.tmp"):
                    os.unlink(os.path.join(self.staging, name))
            _remove_empty(self.staging)
        except OSError:
            return self.staging
        return None


def _original_path(default: str) -> str:
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    path, number = f"{default}.original-{stamp}", 1
    while os.path.lexists(path):
        number += 1
        path = f"{default}.original-{stamp}-{number}"
    return path


def _switch(move: dict, default: str, ready: "str | None", locks: _Locks, step) -> None:
    """Step 15, by the table of spec §4.8. ``ready`` is the verified copy."""
    source, target = move["from"]["path"], move["to"]["path"]
    copy, to_default = move["kind"] == "copy", target == default
    over = None
    if copy and to_default:
        pair = (ready, default)
    elif copy and source == default:
        pair = (move["originalPath"], default)
        _make_link(move["originalPath"], target)
        step("15-link")
    elif copy:
        pair, over = None, _spare_link(move, default)
        _make_link(over, target)
        step("15-link")
    elif to_default:
        pair = (default, source)
    else:
        pair = (target, source)
        _make_link(target, target)
        step("15-link")
    # The disk may have left since the last check. What the default path is about
    # to lead to must be the folder that is locked and verified.
    checked = ready if copy else source
    if not locks.holds(checked):
        raise LocationError([("target-gone", f"{checked} is no longer the folder that was "
                              "checked. Its disk may have been disconnected.")], exit_code=3)
    if over:
        os.replace(over, default)
    else:
        exchange(*pair)
    for parent in {os.path.dirname(p) for p in (default, source, target)}:
        D.fsync_dir(parent)
    step("15-switch")


def run_move(plan: MovePlan, *, step=_nothing) -> dict:
    """Move the data folder to ``plan.target``: every step of spec §4.7, its
    locks included. Only the target of ``plan`` counts; the rest is planned
    again under the locks.

    ``step(name)`` is called right after every durable change, with the names of
    ``STEPS``. It exists for the tests, which interrupt the move there."""
    home = pathlib.Path.home()
    default = os.fspath(D.default_data_dir(home))
    target, to_default = plan.target, plan.to_default
    progress = _Progress()
    _refuse_checkout(home)
    D.release_gate()
    recovered = None
    with _Locks() as locks:
        locks.home(home)
        location = D.classify(home)
        if location.move:
            # Its own leftovers would look like blockers, so no plan yet.
            if location.problem:
                raise LocationError([("unfinished-move",
                                      f"{location.problem}. {location.next_step}")])
        else:
            plan = _raise_blockers(_plan(home, location, target, to_default))
            if plan.kind == "none":
                failed, notes = _seal_all(home, locks, step)
                return _result(home, plan, None, None, failed, notes)
        source = location.folder
        locks.folder(source)
        for path in [plan.target] + [e["path"] for e in _move_folders(location)]:
            locks.folder(path)
        blockers = _process_blockers(source)
        if blockers:
            raise LocationError(blockers)
        locks.stores(source, _store_locks())

        recovered = recover(home, location, step)
        finished = location.move["kind"] if recovered == "finished" else None
        failed, notes = _seal_all(home, locks, step)
        location = D.classify(home)
        plan = _raise_blockers(_plan(home, location, target, to_default))
        if plan.kind == "none":
            return _result(home, plan, recovered, finished, failed, notes)
        plan, more = _probe(home, location, plan)
        notes += more
        _drain(plan.source, check=plan.kind == "copy", progress=progress)
        locks.stores(plan.source, _leaf_locks())
        return _run_locked(home, default, plan, locks, step, progress, recovered,
                           (failed, notes))


def _move_folders(location: "D.Location") -> "list[dict]":
    move = location.move
    if not move:
        return []
    return [move["from"], move["to"], {"path": move.get("stagingPath") or ""},
            {"path": move.get("originalPath") or ""}]


def _probe(home, location, plan: MovePlan) -> "tuple[MovePlan, list[str]]":
    """What the plan could not try without writing. A volume that turns out to
    lack the exchange gets a copy instead of a rename."""
    default_parent = os.path.dirname(location.default_path)
    needs_home = plan.to_default or plan.source == location.default_path
    if plan.kind == "rename":
        a, b = os.path.dirname(plan.source), os.path.dirname(plan.target)
        if not _probe_exchange(a, b):
            plan = _raise_blockers(
                _plan(home, location, plan.target, plan.to_default, kind="copy"))
    if plan.kind == "copy" and needs_home and not _probe_exchange(default_parent, default_parent):
        raise LocationError([(
            "home-exchange", f"The filesystem of {default_parent} cannot switch folders in "
            "one step, so a move could not be made safe there.")])
    times = _legacy_spool_times(plan.source) if plan.kind == "copy" else ()
    return plan, _probe_target(plan.target, timestamps=times)


def _run_locked(home, default, plan, locks, step, progress, recovered, before) -> dict:
    """Steps 8 to 19. Every failure goes through recovery."""
    source, target = plan.source, plan.target
    copy = plan.kind == "copy"
    known = D.read_marker(source)
    marker = known or {"folderId": str(uuid.uuid4()), "role": "active"}
    token = uuid.uuid4().hex[:12]
    move = {
        "id": token, "kind": plan.kind,
        "from": {"path": source, "folderId": marker["folderId"]},
        "to": {"path": target,
               "folderId": str(uuid.uuid4()) if copy else marker["folderId"]},
        "stagingPath": f"{target}{D.INCOMING_INFIX}{token}" if copy else None,
        "originalPath": _original_path(default) if copy and source == default else None,
        "linkText": os.readlink(default) if os.path.islink(default) else None,
        "startedAt": _now(),
    }
    work = _Copy(source, move, default, locks, step, progress)
    failed, notes = before
    try:
        if not plan.to_default and os.path.isdir(target):
            _remove_empty(target)
            D.fsync_dir(os.path.dirname(target))
            step("8-target")
        if known is None:
            D.write_marker(source, marker)
            step("8-marker")
        record = D.read_record(home) or {"active": None, "retained": []}
        # A copy that the user removed from the target's path is no longer kept.
        D.write_record(home, {**record, "move": move, "retained": [
            e for e in record["retained"] if not D.same_place(e["path"], target)]})
        step("8-record")
        for parent in {os.path.dirname(p) for p in (default, source, target)}:
            D.fsync_dir(parent)
        ready = work.run() if copy else None
        _switch(move, default, ready, locks, step)
        recover(home, D.classify(home), step)
        more_failed, more_notes = _seal_all(home, locks, step)
    except BaseException as exc:    # noqa: BLE001 — Ctrl-C has to be recovered too.
        more_failed, more_notes = _after_failure(home, move, work, locks, exc)
    return _result(home, plan, recovered, plan.kind, failed + more_failed, notes + more_notes)


def _reason(exc: BaseException) -> str:
    if isinstance(exc, LocationError):
        return str(exc)
    if isinstance(exc, KeyboardInterrupt):
        return "It was interrupted."
    if isinstance(exc, OSError) and exc.strerror:
        where = f"{exc.filename}: " if exc.filename else ""
        return f"{where}{exc.strerror}."
    return f"{type(exc).__name__}: {exc}"


def _after_failure(home, move, work: _Copy, locks, exc) -> "tuple[list[str], list[str]]":
    """Recover from ``exc``. Returns when the move is complete after all, and
    raises :class:`LocationError` when it is not."""
    why = _reason(exc)
    location = D.classify(home)
    finish = D.finish_command(move, location.default_path)
    try:
        recovered = recover(home, location)
        if recovered == "undone" or (recovered is None and _still_old(location, move)):
            left = work.discard()
            text = f"The data folder was not moved. {why}\n{move['from']['path']} is still in use."
            if left:
                text += ("\nPart of the copy is left. Remove it" if os.path.isdir(left) else
                         "\nPart of the copy is on the disk that is not connected now. Remove "
                         "it later") + f": rm -rf {shlex.quote(left)}"
            raise LocationError([("not-moved", text)], exit_code=3) from exc
        failed, notes = _seal_all(home, locks, _nothing)
    except LocationError as error:
        if error.blockers[0][0] == "not-moved":
            raise
        raise LocationError([("unfinished-move", f"The move is not finished. {why}\n{error}")],
                            exit_code=3) from exc
    except Exception as error:    # noqa: BLE001 — name both, and how to go on.
        raise LocationError([(
            "unfinished-move", f"The move is not finished. {why}\nIt could not be cleaned up "
            f"either: {_reason(error)}\nNo data is lost. When the cause is gone, run: {finish}")],
            exit_code=3) from exc
    return failed, [f"The move is complete. This went wrong on the way: {why}", *notes]


def _still_old(location: "D.Location", move: dict) -> bool:
    """No record of the move: it was not written yet, or it is complete."""
    return location.folder_id == move["from"]["folderId"] and move["kind"] == "copy" or (
        not location.folder or not D.same_place(location.folder, move["to"]["path"]))


def _result(home, plan: MovePlan, recovered, kind, failed, notes) -> dict:
    """What happened. ``kind`` is that of the move which took the folder to its
    target, now or in an earlier run, or None when it was there already."""
    location = D.classify(home)
    kept = None
    if kind == "copy" and location.inactive:
        last = location.inactive[-1]
        kept = {"path": last["path"], "bytes": _tree_bytes(last["path"]),
                "sealed": last["sealed"], "removeCommand": removal_command(last["path"])}
    return {
        "status": "moved" if kind else "unchanged", "kind": kind,
        "source": plan.source, "target": plan.target,
        "folder": location.folder, "files": plan.files, "bytes": plan.bytes,
        "recovered": recovered, "original": kept,
        "notProtected": list(failed), "notes": list(notes),
        "leftovers": [_leftover(path) for path in location.leftovers],
    }


def _leftover(path: str) -> dict:
    return {"path": path, "bytes": _tree_bytes(path),
            "removeCommand": f"rm -rf {shlex.quote(path)}"}


# ── choosing the folder at setup (spec §4.5) ───────────────────────────────

def _publish_blockers(home, location: "D.Location", path: str) -> "list[tuple[str, str]]":
    default = location.default_path
    record = None if location.state == "record-invalid" else D.read_record(home)
    legacy = pathlib.Path(home) / ".local" / "share" / _cctally_core.LEGACY_APP_DIR.name
    move_there = f"cctally data-dir move {shlex.quote(path)}"
    if not os.path.lexists(default) and legacy.exists():
        return [("legacy-folder", f"{legacy} holds data of an earlier version. Run "
                 f"cctally doctor once, which takes it over, then: {move_there}")]
    if location.move and not (location.state == "missing" and _reclaimed(location, path)):
        return [("unfinished-move", f"A move is not finished. Finish it first: "
                 f"{D.finish_command(location.move, default)}")]
    here = os.path.isdir(default) and D.same_place(path, default)
    restored = location.state == "mismatch" and here and not location.folder_id
    if location.problem and not restored and location.state not in ("missing", "lost-link"):
        return [(location.state, f"{location.problem}. {location.next_step}")]
    has_data = os.path.isdir(path) and holds_data(path)
    if location.folder and os.path.isdir(location.folder) and not here and _contents(
            location.folder):
        return [("holds-data", f"cctally already has data in {location.folder}. Move it: "
                 f"{move_there}")]
    blockers = _target_blockers(home, path, location, adopt=has_data or here)
    if blockers:
        return blockers
    marker = D.read_marker(path) if os.path.isdir(path) else None
    active = record["active"] if record else None
    if active and marker and marker["folderId"] != active["folderId"] and not (
            _reclaimed(location, path)):
        return [("target-identity", f"{path} is not the recorded data folder "
                 f"({active['path']}). It holds other data.")]
    if not has_data and location.state in ("missing", "lost-link"):
        return [("target-unsuitable", f"{path} holds no cctally data, and {location.problem}. "
                 f"{location.next_step}")]
    if has_data:
        blockers += pending_recovery_blockers(path) + _process_blockers(path)
    return blockers + _pin_blockers(home, path, location.folder)


def _is_published(home, location: "D.Location", path: str) -> bool:
    """Whether there is nothing to do: the folder is recorded under this path, or
    the default path itself was named."""
    if os.path.abspath(path) == location.default_path and not os.path.islink(
            location.default_path):
        return not location.problem
    record = None if location.state == "record-invalid" else D.read_record(home)
    return (location.state == "recorded" and not location.move
            and D.same_place(path, location.folder) and record["active"]["path"] == path)


def publish_blockers(path) -> "list[tuple[str, str]]":
    """Why `setup --data-dir` would refuse ``path``. Reads only."""
    home = pathlib.Path.home()
    location, path = D.classify(home), spell(path)
    return [] if _is_published(home, location, path) else _publish_blockers(home, location, path)


def publish_location(path, *, step=_nothing) -> "D.Location":
    """Make ``path`` the data folder of a new installation, or adopt the data
    that is there. Folder and marker, then link, then record: a kill leaves a
    fresh installation or a working link, and the next run completes it. When a
    link leads nowhere or a move is given up, the link comes last instead: until
    then every command refuses, and with the old record a new link would be a
    mismatch."""
    home = pathlib.Path.home()
    default = os.fspath(D.default_data_dir(home))
    path = spell(path)
    _refuse_checkout(home)
    D.release_gate()
    with _Locks() as locks:
        locks.home(home)
        location = D.classify(home)
        if _is_published(home, location, path):
            return location
        for attempt in range(2):
            blockers = _publish_blockers(home, location, path)
            if blockers:
                raise LocationError(blockers)
            if attempt == 0:
                locks.folder(path)
                locks.folder(default)
        times = _legacy_spool_times(path) if os.path.isdir(path) else ()
        _probe_target(path, timestamps=times)

        if not os.path.isdir(path):
            os.mkdir(path, 0o700)
            D.fsync_dir(os.path.dirname(path))
            step("target")
        marker = D.read_marker(path)
        if marker is None:
            marker = {"folderId": str(uuid.uuid4()), "role": "active"}
            D.write_marker(path, marker)
            step("marker")
        record = D.read_record(home) or {"retained": []}
        # A replaced copy that is used again is no longer one to remove. The
        # folder of a move that is given up for it still is.
        known = {e["folderId"]: e for e in record["retained"]}
        retained = [known.get(e["folderId"], {**e, "retainedAt": _now()})
                    for e in location.inactive if not D.same_place(e["path"], path)]
        record = {**record, "move": None, "retained": retained, "active": {
            "path": path, "folderId": marker["folderId"], "since": _now()}}
        link_last = bool(location.move) or (
            os.path.islink(default) and not os.path.exists(default))
        if link_last:
            D.write_record(home, record)
            step("record")
        if not (os.path.isdir(default) and D.same_place(default, path)):
            os.makedirs(os.path.dirname(default), exist_ok=True)
            if os.path.islink(default):
                spare = os.path.join(os.path.dirname(default),
                                     f".cctally-link-{uuid.uuid4().hex[:12]}")
                os.symlink(path, spare)
                os.replace(spare, default)
            else:
                if os.path.isdir(default):
                    _remove_empty(default)
                os.symlink(path, default)
            D.fsync_dir(os.path.dirname(default))
            step("link")
        if not link_last:
            D.write_record(home, record)
            step("record")
        return D.classify(home)


# ── uninstall and purge (spec §4.10) ───────────────────────────────────────

class Uninstall:
    """The location part of `setup --uninstall`. Everything that can refuse does
    so in ``uninstall_location``, before a hook is edited."""

    def __init__(self, home, location: "D.Location"):
        self.home, self.location = home, location

    @property
    def folder(self) -> str:
        """The folder to name: where the data is, or would be."""
        location = self.location
        if location.source not in _DEFAULT_PATH:
            return str(_cctally_core.APP_DIR)
        if os.path.islink(location.default_path):
            return location.folder or os.path.realpath(location.default_path)
        if location.state == "lost-link":
            return D.read_record(self.home)["active"]["path"]
        return str(_cctally_core.APP_DIR)

    def forget(self) -> "list[str]":
        """Remove the recorded choice. Entries for retained copies and for an
        unfinished move stay, because those folders have to stay refused.

        While the default path does not lead to the recorded folder, the record
        is the only thing that knows it, so it stays. Returns the lines that say
        so."""
        if self.location.source not in _DEFAULT_PATH:
            return []
        with contextlib.suppress(D.RecordInvalid):
            record = D.read_record(self.home)
            if record and record["active"]:
                state = self.location.state
                if state in ("lost-link", "split", "mismatch") or (
                        state == "missing" and os.path.isdir(record["active"]["path"])):
                    return [f"Note: {self.location.problem}. {D.record_path(self.home)} stays, "
                            "so that a new installation does not start with an empty history. "
                            "Remove it if you do not need that data."]
                _save_record(self.home, {**record, "active": None})
        return []

    def purge(self) -> None:
        """Delete the data, then the link, then the recorded choice."""
        path = pathlib.Path(self.folder)
        linked = self.location.source in ("link", "recorded")
        if linked:
            # The marker goes last: without it, a purge that was interrupted
            # could not be run again.
            for name in os.listdir(path):
                if name != D.MARKER_NAME:
                    entry = path / name
                    if entry.is_dir() and not entry.is_symlink():
                        shutil.rmtree(entry)
                    else:
                        entry.unlink()
        if path.exists():
            shutil.rmtree(path)
        if linked:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(self.location.default_path)
        self.forget()

    def retained_paths(self) -> "list[str]":
        if self.location.source not in _DEFAULT_PATH:
            return []
        return [entry["path"] for entry in self.location.inactive
                if os.path.isdir(entry["path"])]

    def retained_lines(self) -> "list[str]":
        return [f"Note: a replaced copy is kept at {path}/. Remove it: {removal_command(path)}"
                for path in self.retained_paths()]


@contextlib.contextmanager
def uninstall_location(*, purge: bool, migrate_legacy=_nothing):
    """Hold the location for an uninstall, or raise :class:`LocationError`.
    Under an override the hooks and that folder are meant, never the record."""
    home = pathlib.Path.home()
    D.release_gate()

    def hold(lock, path):
        # Where a folder cannot be locked nothing can be moved either.
        try:
            lock(path)
        except LocationError as exc:
            if exc.blockers[0][0] != "no-locks":
                raise

    with _Locks() as locks:
        hold(locks.home, home)
        location = _cctally_core.data_dir_location()
        if not location.problem and not os.path.lexists(_cctally_core.APP_DIR):
            migrate_legacy(None)
            location = _cctally_core.data_dir_location()
        if purge:
            _refuse_purge(home, location)
            if location.folder:
                hold(locks.folder, location.folder)
        yield Uninstall(home, location)


def _refuse_purge(home, location: "D.Location") -> None:
    default = location.default_path
    if location.move and location.source in _DEFAULT_PATH:
        raise LocationError([("unfinished-move", "A move is not finished, so nothing was "
                              "removed. Finish it first: "
                              f"{D.finish_command(location.move, default)}")])
    if location.problem:
        raise LocationError([(location.state, f"Nothing was removed: {location.problem}. "
                              f"{location.next_step}")])
    if location.source not in ("link", "recorded"):
        return
    marker = D.read_marker(location.folder)
    record = D.read_record(home)
    active = record["active"] if record else None
    if not marker or marker["role"] != "active" or (
            active and marker["folderId"] != active["folderId"]):
        raise LocationError([(
            "hand-made-link", f"Nothing was removed: {default} is a link that was made by hand, "
            f"to {location.folder}. Remove that folder and the link yourself, then run "
            "cctally setup --uninstall.")])


# ── the command ────────────────────────────────────────────────────────────

def _location_json(location: "D.Location", *, moving: bool) -> dict:
    move = location.move
    try:
        record = D.read_record(pathlib.Path.home())
    except D.RecordInvalid:
        record = None
    since = {e["folderId"]: e.get("retainedAt") for e in (record["retained"] if record else ())}
    return {
        "state": location.state, "source": location.source,
        "defaultPath": location.default_path,
        "folder": _cctally_core.data_dir_shown(location) if not location.problem else None,
        "problem": location.problem, "nextStep": location.next_step,
        "moving": moving,
        "unfinishedMove": move and {
            "kind": move["kind"], "from": move["from"]["path"], "to": move["to"]["path"],
            "phase": location.phase, "startedAt": move.get("startedAt"),
            "finishCommand": D.finish_command(move, location.default_path)},
        "leftovers": [_leftover(path) for path in location.leftovers],
        "retained": [{
            "path": entry["path"], "found": os.path.isdir(entry["path"]),
            "bytes": _tree_bytes(entry["path"]) if os.path.isdir(entry["path"]) else None,
            "sealed": entry["sealed"], "retainedAt": since.get(entry["folderId"]),
            "useAgainCommand": use_again_command(location, entry["path"]),
            "removeCommand": removal_command(entry["path"])} for entry in location.inactive],
    }


def _show(args) -> int:
    location = _cctally_core.data_dir_location()
    moving = D.moving_now(pathlib.Path.home(), _cctally_core.APP_DIR)
    facts = _location_json(location, moving=moving)
    code = 3 if location.problem and not moving else 0
    if args.emit_json:
        _print_json(facts)
        return code
    if moving:
        print(D.refusal_text(location, moving=True).removeprefix("cctally: "))
        return 0
    if location.problem:
        print(f"Data folder: not usable ({location.state})")
        print(f"  {location.problem}.\n  {location.next_step}")
    else:
        print(f"Data folder: {facts['folder']} ({D.label(location)})")
        if location.source in ("link", "recorded"):
            print(f"  {location.default_path} is a link to it")
    move = facts["unfinishedMove"]
    if move:
        print(f"Unfinished move: from {move['from']} to {move['to']}\n"
              f"  Finish it: {move['finishCommand']}")
    for left in facts["leftovers"]:
        print(f"Interrupted copy: {left['path']} ({_size(left['bytes'])}). Nothing uses it.\n"
              f"  Remove it: {left['removeCommand']}")
    for copy in facts["retained"]:
        if not copy["found"]:
            print(f"Replaced copy: {copy['path']}, not found: removed, or on a disk that is "
                  "not connected")
            continue
        state = "" if copy["sealed"] else ", not write-protected yet"
        print(f"Replaced copy: {copy['path']} ({_size(copy['bytes'])}{state})")
        if copy["useAgainCommand"]:
            print("  If the missing folder is gone for good, go back to this copy: "
                  f"{copy['useAgainCommand']}")
        elif not location.problem:
            print(f"  Remove it when you no longer need it: {copy['removeCommand']}")
        if not copy["sealed"] and not move and not location.problem:
            print(f"  Write-protect it: {finish_seal_command(location)}")
    return code


def _print_json(payload: dict) -> None:
    from _lib_json_envelope import stamp_schema_version
    print(json.dumps(stamp_schema_version(payload), indent=2))


def refuse_context() -> None:
    """A location command works on the default path alone (spec §4.5)."""
    source = _cctally_core.data_dir_location(scan=False).source
    if source in ("environment", "preview"):
        raise LocationError([("context", "CCTALLY_DATA_DIR is set, so cctally does not use the "
                              "folder that this command changes. Unset it and run this again.")])
    if source == "development":
        raise LocationError([("context", "This is a development copy of cctally, which keeps its "
                              f"data in {_cctally_core.APP_DIR}. Use the installed cctally.")])
    _refuse_checkout(pathlib.Path.home())


def _refused(args, exc: LocationError, *, plan: "MovePlan | None" = None) -> int:
    if args.emit_json:
        _print_json({"status": "refused", **(_plan_json(plan) if plan else {}),
                     "blockers": [{"code": c, "message": t} for c, t in exc.blockers]})
    else:
        for _code, text in exc.blockers:
            print(f"cctally: {text}", file=sys.stderr)
    return exc.exit_code


def _plan_json(plan: MovePlan) -> dict:
    return {
        "kind": None if plan.kind == "none" else plan.kind,
        "source": plan.source, "target": plan.target, "files": plan.files,
        "bytes": plan.bytes, "freeBytes": plan.free_bytes,
        "keepsOriginal": plan.keeps_original, "notes": list(plan.notes)}


def _move(args) -> int:
    if bool(args.target) == bool(args.to_default):
        print("cctally: name one target: a folder, or --default", file=sys.stderr)
        return 2
    plan = None
    default = os.fspath(D.default_data_dir(pathlib.Path.home()))
    # Asked for by its path, that link would only name the folder in use.
    to_default = args.to_default or _entry_of(args.target) == _entry_of(default)
    try:
        refuse_context()
        if args.yes:
            result = run_move(_blocked(default if to_default else spell(args.target), to_default))
            if args.emit_json:
                _print_json(result)
            else:
                _print_result(result)
            return 0
        if D.moving_now(pathlib.Path.home(), _cctally_core.APP_DIR):
            raise LocationError([("busy", D.refusal_text(
                _cctally_core.data_dir_location(scan=False), moving=True)
                .removeprefix("cctally: "))])
        plan = plan_move(None if to_default else args.target, to_default=to_default)
        _raise_blockers(plan)
    except LocationError as exc:
        return _refused(args, exc, plan=plan)
    except OSError as exc:    # Before the first change. Later ones are recovered.
        return _refused(args, LocationError([(
            "not-moved", f"The data folder was not moved. {_reason(exc)}")]), plan=plan)
    if args.emit_json:
        _print_json({"status": "preview", **_plan_json(plan), "blockers": []})
        return 0
    _print_plan(plan)
    return 0


def _print_plan(plan: MovePlan) -> None:
    where = "--default" if plan.to_default else shlex.quote(plan.target)
    apply = f"cctally data-dir move {where} --yes"
    if plan.kind == "none":
        print(f"The data folder is already {plan.source}.")
        for note in plan.notes:
            print(f"  {note}")
        if plan.notes:
            print(f"To do that, run: {apply}")
        return
    print(f"Move the data folder\n  from {plan.source}\n  to   {plan.target}")
    size = f"{plan.files} files, {_size(plan.bytes)}"
    if plan.kind == "copy":
        print(f"  Copies {size}, and checks every byte. {_size(plan.free_bytes)} are free there.")
        print("  The original stays, write-protected, until you remove it.")
    else:
        print(f"  Renames the folder ({size}). Both are on one disk, so nothing is copied.")
    print("  While it runs, cctally records nothing: quota readings of that time are lost, and "
          "usage is read from the session files afterwards.")
    for note in plan.notes:
        print(f"  {note}")
    print("Before it starts, cctally tries on the target disk whether it can hold the data.")
    print(f"Nothing was changed. To move, run: {apply}")


def _print_result(result: dict) -> None:
    if result["status"] == "unchanged":
        print(f"The data folder is already {result['folder']}.")
    else:
        print(f"The data folder is now {result['folder']}.")
    original = result["original"]
    if original:
        print(f"The original is kept at {original['path']} ({_size(original['bytes'])}). "
              "cctally does not use it any more.\n"
              f"  Remove it when you no longer need it: {original['removeCommand']}")
    for note in result["notes"]:
        print(f"Note: {note}")
    if result["notProtected"]:
        print(f"Note: {len(result['notProtected'])} files of a replaced copy could not be "
              f"write-protected, first {result['notProtected'][0]}")
    for left in result["leftovers"]:
        print(f"An interrupted copy is left at {left['path']} ({_size(left['bytes'])}). Nothing "
              f"uses it.\n  Remove it: {left['removeCommand']}")


def cmd_data_dir(args) -> int:
    return _move(args) if getattr(args, "data_dir_action", None) == "move" else _show(args)
