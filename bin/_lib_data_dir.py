"""Where cctally keeps its data, and which process may use that folder (#1001).

Spec: docs/superpowers/specs/2026-12-29-1001-data-folder-location-and-move-design.md

The default path, ``~/.local/share/cctally``, alone decides which folder is
effective. It is a real folder, or a link to one. A record beside it
(``cctally-location.json``) and a marker inside a folder
(``.cctally-data-dir.json``) can only REFUSE that folder, when it is not the one
the user chose. They never select another one, so a stale or half-written record
cannot send a process to other data.

Two advisory locks, both ``flock`` on a folder, so no lock file appears:

* the home lock protects the default path, the record and first creation;
* the folder lock means that a cctally process is using the data folder.

An ordinary process holds the folder lock shared for its lifetime (``admit``). A
command that changes the location takes both exclusively. A held lock is only
ever closed, never explicitly unlocked, so a forked child keeps it.

Stdlib only, and no cctally module: the agy status-line receiver imports this.
"""
from __future__ import annotations

import contextlib
import errno
import fcntl
import json
import os
import pathlib
import stat
import sys
import threading
import time
from typing import NamedTuple

SCHEMA_VERSION = 1
RECORD_NAME = "cctally-location.json"
MARKER_NAME = ".cctally-data-dir.json"
#: A copy under construction is ``<target>.incoming-<id>``.
INCOMING_INFIX = ".incoming-"
#: The siblings of the default path that belong to a checkout and to the
#: preview channel. They can never be a chosen data folder.
SIBLING_NAMES = ("cctally-dev", "cctally-preview")
_ROLES = ("active", "incoming", "retained")
_POLL_S = 0.05


class RecordInvalid(ValueError):
    """The record exists but cannot be read or understood."""


class Moving(RuntimeError):
    """The folder is held exclusively: a move or setup is running."""


class LockUnsupported(OSError):
    """A folder lock could not be taken for a reason other than a holder."""


class DataDirLost(RuntimeError):
    """The data folder is no longer the one this process was admitted to."""


class Location(NamedTuple):
    state: str
    source: str
    default_path: str
    folder: "str | None"
    folder_id: "str | None"
    inactive: "tuple[dict, ...]"
    move: "dict | None"
    phase: "str | None"
    leftovers: "tuple[str, ...]"
    problem: "str | None"
    next_step: "str | None"


class Admission(NamedTuple):
    status: str
    location: Location


def default_data_dir(home) -> pathlib.Path:
    return pathlib.Path(home) / ".local" / "share" / "cctally"


def record_path(home) -> pathlib.Path:
    return default_data_dir(home).with_name(RECORD_NAME)


# ── the record and the marker ──────────────────────────────────────────────

def _fsync(fd: int) -> None:
    """Make ``fd`` durable. ``fsync`` on macOS leaves the data in the drive's
    cache, which a lost disk does not keep."""
    full = getattr(fcntl, "F_FULLFSYNC", None)
    if full is not None:
        try:
            fcntl.fcntl(fd, full)
            return
        except OSError:
            pass
    os.fsync(fd)


def fsync_dir(path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        _fsync(fd)
    except OSError:
        pass  # Some filesystems cannot sync a folder. The file itself is.
    finally:
        os.close(fd)


def _write_json(path: pathlib.Path, document: dict) -> None:
    temporary = path.with_name(
        ("" if path.name.startswith(".") else ".") + f"{path.name}.{os.getpid()}.tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(document, stream, indent=2)
            stream.write("\n")
            stream.flush()
            _fsync(stream.fileno())
        os.replace(temporary, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temporary)
        raise
    fsync_dir(path.parent)


def _is_entry(value) -> bool:
    return (isinstance(value, dict)
            and isinstance(value.get("path"), str) and os.path.isabs(value["path"])
            and isinstance(value.get("folderId"), str) and bool(value["folderId"]))


def _check_record(value) -> dict:
    if not isinstance(value, dict):
        raise RecordInvalid("it is not a JSON object")
    version = value.get("schemaVersion")
    if version != SCHEMA_VERSION:
        raise RecordInvalid(
            "it was written by a newer cctally"
            if isinstance(version, int) and version > SCHEMA_VERSION
            else "it has no valid schemaVersion")
    active, move, retained = (value.get("active"), value.get("move"),
                              value.get("retained", []))
    if active is not None and not _is_entry(active):
        raise RecordInvalid("its active folder is incomplete")
    if move is not None and not (
            isinstance(move, dict) and move.get("kind") in ("copy", "rename")
            and _is_entry(move.get("from")) and _is_entry(move.get("to"))):
        raise RecordInvalid("its unfinished move is incomplete")
    if not isinstance(retained, list) or not all(map(_is_entry, retained)):
        raise RecordInvalid("its list of retained copies is incomplete")
    return {**value, "active": active, "move": move, "retained": retained}


def read_record(home) -> "dict | None":
    """The record, or None when there is none. Raises :class:`RecordInvalid`."""
    try:
        with open(record_path(home), "rb") as stream:
            raw = stream.read()
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError as exc:
        try:
            os.lstat(record_path(home))
        except OSError:
            # The home folder itself is closed to this process, and the default
            # path with it. An override still works without them.
            return None
        raise RecordInvalid(exc.strerror or str(exc)) from exc
    try:
        value = json.loads(raw.decode("utf-8"))
    except ValueError as exc:
        raise RecordInvalid("it is not valid JSON") from exc
    return _check_record(value)


def write_record(home, record: "dict | None") -> None:
    """Replace the record atomically. None removes it."""
    path = record_path(home)
    if record is None:
        try:
            os.unlink(path)
        except (FileNotFoundError, NotADirectoryError):
            return
        fsync_dir(path.parent)
        return
    document = _check_record({**record, "schemaVersion": SCHEMA_VERSION})
    path.parent.mkdir(parents=True, exist_ok=True)
    _write_json(path, {"schemaVersion": SCHEMA_VERSION, **document})


def _load_marker(folder) -> "tuple[dict | None, bool]":
    """``(marker, malformed)``. An unreadable marker raises ``OSError``."""
    try:
        with open(os.path.join(folder, MARKER_NAME), "rb") as stream:
            raw = stream.read()
    except FileNotFoundError:
        return None, False
    try:
        value = json.loads(raw.decode("utf-8"))
    except ValueError:
        return None, True
    if (isinstance(value, dict) and value.get("role") in _ROLES
            and isinstance(value.get("folderId"), str) and value["folderId"]):
        return value, False
    return None, True


def read_marker(folder) -> "dict | None":
    """The folder's marker, or None when it has no usable one."""
    return _load_marker(folder)[0]


def write_marker(folder, marker: dict) -> None:
    _write_json(pathlib.Path(folder) / MARKER_NAME,
                {"schemaVersion": SCHEMA_VERSION, **marker})


# ── looking at a path ──────────────────────────────────────────────────────

class _Seen(NamedTuple):
    path: str
    kind: str                      # "folder" | "absent" | "other" | "denied"
    is_link: bool
    file_id: "tuple[int, int] | None" = None
    folder_id: "str | None" = None
    role: "str | None" = None
    malformed: bool = False
    cause: "str | None" = None


_DENIED = (errno.EPERM, errno.EACCES)


def _look(path) -> _Seen:
    """What ``path`` is, by opening it: on macOS a folder on a removable volume
    can be listed in ``stat`` and still refuse every process without consent."""
    path = os.fspath(path)
    is_link = os.path.islink(path)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    except OSError as exc:
        kind = ("denied" if exc.errno in _DENIED
                else "other" if exc.errno == errno.ENOTDIR and os.path.exists(path)
                else "absent")
        return _Seen(path, kind, is_link, cause=exc.strerror)
    try:
        info = os.fstat(fd)
    finally:
        os.close(fd)
    file_id = (info.st_dev, info.st_ino)
    try:
        marker, malformed = _load_marker(path)
    except OSError as exc:
        return _Seen(path, "denied", is_link, file_id, cause=exc.strerror)
    marker = marker or {}
    return _Seen(path, "folder", is_link, file_id, marker.get("folderId"),
                 marker.get("role"), malformed)


def _fold(name: str) -> str:
    """A path component as macOS compares it, by default, on APFS and HFS+."""
    if sys.platform != "darwin":
        return name
    import unicodedata
    return unicodedata.normalize("NFC", name).casefold()


def _place(path) -> tuple:
    """Where ``path`` is, or would be: the identity of its nearest existing
    folder and the names below it. Two spellings of one missing folder agree."""
    path, rest, links = os.path.abspath(path), [], set()
    while True:
        try:
            info = os.stat(path)
            return (info.st_dev, info.st_ino, *rest)
        except OSError:
            pass
        if path not in links:
            links.add(path)
            try:
                text = os.readlink(path)
                path = os.path.normpath(os.path.join(os.path.dirname(path), text))
                continue
            except OSError:
                pass
        head, tail = os.path.split(path)
        if head == path:
            return (None, path, *rest)
        rest.insert(0, _fold(tail))
        path = head


def same_place(a, b) -> bool:
    return _place(a) == _place(b)


# ── the classifier (spec §4.2) ─────────────────────────────────────────────

def _phase(default: _Seen, record: "dict | None") -> "str | None":
    move = record and record["move"]
    if not move:
        return None
    target = _look(move["to"]["path"])
    if (target.kind == default.kind == "folder" and not target.is_link
            and target.folder_id == move["to"]["folderId"]
            and target.file_id == default.file_id):
        return "committed"
    if default.kind == "folder" and default.folder_id == move["from"]["folderId"]:
        return "uncommitted"
    return "undetermined"


def replaced_path(move: dict) -> str:
    """Where the source of a copy is after its switch: the exchange moves the
    default folder to ``originalPath``, and any other source stays."""
    original = move.get("originalPath")
    if original and os.path.isdir(original) and not os.path.islink(original):
        return original
    return move["from"]["path"]


def _inactive(record: "dict | None", phase: "str | None") -> "tuple[dict, ...]":
    """The folders that were replaced. A renamed folder never is."""
    if not record:
        return ()
    found = [{"path": e["path"], "folderId": e["folderId"], "sealed": bool(e.get("sealed"))}
             for e in record["retained"]]
    move = record["move"]
    if move and move["kind"] == "copy" and phase != "uncommitted":
        source = move["from"]
        if source["folderId"] not in [e["folderId"] for e in found]:
            found.append({"path": replaced_path(move), "folderId": source["folderId"],
                          "sealed": False})
    return tuple(found)


def _inactive_reason(seen: _Seen, inactive) -> "str | None":
    if seen.kind != "folder":
        return None
    if seen.role == "incoming":
        return "is an unfinished copy"
    if seen.role == "retained" or seen.folder_id in [e["folderId"] for e in inactive]:
        return "is a retained copy that was replaced by a move"
    if seen.malformed and any(same_place(seen.path, e["path"]) for e in inactive):
        return "is a retained copy with a damaged marker"
    return None


def _names_default(home, default, raw: str, record: "dict | None") -> bool:
    """Whether an override names the default path or the active folder.

    Also when neither exists: a volume that is gone must not be recreated
    through an override (spec §4.2)."""
    here = _place(raw)
    if here == _place(default):
        return True
    if not record:
        return False
    move = record["move"]
    phase = _phase(_look(default), record)
    entries = [record["active"]]
    if move:
        source = move["from"]["path"]
        if (move["kind"] == "copy" and phase != "uncommitted"
                and here == _place(source) and os.path.exists(source)):
            return False  # The replaced folder. It is refused as inactive.
        entries.append(move["from"])
        if phase != "uncommitted":
            entries.append(move["to"])
    return any(e and here == _place(e["path"]) for e in entries)


def normalize_override(home, raw: str) -> str:
    """``CCTALLY_DATA_DIR`` as the process uses it: the default spelling when it
    names the default path or the active recorded folder, else ``raw`` itself."""
    spelled = os.fspath(pathlib.Path(raw).expanduser())
    default = default_data_dir(home)
    try:
        record = read_record(home)
    except RecordInvalid:
        record = None
    return os.fspath(default) if _names_default(home, default, spelled, record) else spelled


def _leftovers(default: pathlib.Path, record: "dict | None", phase: "str | None") -> tuple:
    """Copies that a killed move left behind. Only the user removes them."""
    paths = [os.fspath(default), os.path.realpath(default)]
    move = record and record["move"]
    if record:
        paths += [e["path"] for e in (record["active"], *record["retained"]) if e]
    if move:
        paths += [move["to"]["path"], move["from"]["path"]]
    found = []
    for parent in dict.fromkeys(map(os.path.dirname, paths)):
        try:
            names = [n for n in os.listdir(parent) if INCOMING_INFIX in n]
        except OSError:
            continue
        found += [os.path.join(parent, name) for name in sorted(names)]
    if move and phase == "uncommitted":
        found.append(move["to"]["path"])
    left, seen_ids = [], set()
    for path in dict.fromkeys(found):
        seen = _look(path)
        if (seen.kind == "folder" and not seen.is_link and seen.role == "incoming"
                and seen.file_id not in seen_ids):
            seen_ids.add(seen.file_id)
            left.append(path)
    return tuple(left)


def _quote(path) -> str:
    import shlex
    return shlex.quote(os.fspath(path))


def _link_target(default) -> str:
    """The text of the default link, or the path itself."""
    try:
        text = os.readlink(default)
    except OSError:
        return os.fspath(default)
    return os.path.join(os.path.dirname(default), text)


def finish_command(move: dict, default) -> str:
    """The command that ends an unfinished ``move``."""
    target = move["to"]["path"]
    where = "--default" if target == os.fspath(default) else _quote(target)
    return f"cctally data-dir move {where} --yes"


def classify(home, *, override=None, development=False, preview=False,
             scan=True) -> Location:
    """The one answer to "which folder is cctally's, and may it be used".

    ``override`` is a set ``CCTALLY_DATA_DIR``. ``scan=False`` skips the search
    for leftover copies, which lists the parent folders; admission does that.
    Reads only.
    """
    default = default_data_dir(home)
    invalid = record = None
    try:
        record = read_record(home)
    except RecordInvalid as exc:
        invalid = str(exc)
    seen = _look(default)
    phase = _phase(seen, record)
    inactive = _inactive(record, phase)
    leftovers = _leftovers(default, record, phase) if scan else ()
    move = record["move"] if record else None

    if seen.folder_id and inactive:
        # The user removed that copy, and the folder in use took its path.
        inactive = tuple(e for e in inactive if e["folderId"] == seen.folder_id
                         or not same_place(e["path"], default))

    def way_out(connect: str) -> str:
        """What a user can do whose disk is not there, or broke."""
        older = (" If it is gone for good, cctally data-dir shows how to go back to the "
                 "replaced copy." if any(os.path.isdir(e["path"]) for e in inactive) else "")
        names = ([default] if seen.is_link else []) + ([record_path(home)] if record else [])
        return (f"{connect}{older} To give up that data and start again, remove "
                f"{' and '.join(map(os.fspath, names))}.")

    def result(state, source, folder, folder_id=None, problem=None, next_step=None):
        return Location(state, source, os.fspath(default),
                        None if problem else os.path.realpath(folder), folder_id,
                        inactive, move, phase, leftovers, problem, next_step)

    invalid_step = (
        f"cctally does not guess which folder is right. If you know that the default path is, "
        f"remove {record_path(home)} and run the command again.")

    chosen = source = None
    if override is not None:
        spelled = os.fspath(pathlib.Path(override).expanduser())
        if not _names_default(home, default, spelled, record):
            chosen, source = spelled, "preview" if preview else "environment"
    elif development:
        chosen, source = os.fspath(default.with_name("cctally-dev")), "development"
    if chosen is not None:
        # An explicit folder works as it always did, unless it was replaced.
        other = _look(chosen)
        if invalid and not is_sibling(home, chosen):
            return result("record-invalid", source, None, other.folder_id,
                          f"{record_path(home)} cannot be read: {invalid}", invalid_step)
        reason = _inactive_reason(other, inactive)
        if reason:
            return result("mismatch", source, None, other.folder_id,
                          f"{chosen} {reason}, so cctally does not write to it",
                          "Unset CCTALLY_DATA_DIR to use the active folder. "
                          "cctally data-dir shows it.")
        if other.kind == "denied":
            return result("denied", source, None, None, *_denied(chosen, other))
        if other.kind == "other":
            return result("missing", source, None, None, f"{chosen} is not a folder",
                          "Set CCTALLY_DATA_DIR to a folder.")
        return result("default", source, chosen, other.folder_id)

    active = record["active"] if record else None
    source = ("recorded" if active or move else "link") if seen.is_link else "default"
    if invalid:
        return result("record-invalid", source, None, seen.folder_id,
                      f"{record_path(home)} cannot be read: {invalid}", invalid_step)
    if seen.kind == "denied":
        return result("denied", source, None, None, *_denied(_link_target(default), seen))
    if phase == "undetermined":
        finish = finish_command(move, default)
        if seen.kind == "folder":
            return result(
                "mismatch", source, None, seen.folder_id,
                f"a move from {move['from']['path']} to {move['to']['path']} is not finished, "
                f"and {default} leads to a folder that is neither of them",
                f"Put the right folder back at that path, then finish the move: {finish}")
        return result(
            "missing", source, None, None,
            f"a move from {move['from']['path']} to {move['to']['path']} is not finished, "
            f"and {_link_target(default)} is not there",
            way_out("Connect the disk that holds it.")
            + f" With the disk connected, finish the move: {finish}")
    if seen.kind == "other":
        return result("missing", source, None, None,
                      f"{_link_target(default)} is not a folder",
                      f"Move that file away. cctally keeps its data at {default}.")
    if seen.kind == "absent":
        if seen.is_link:
            target = _link_target(default)
            if active and _look(active["path"]).folder_id == active["folderId"]:
                # Setup was killed before it changed the link, or the user did.
                return result(
                    "missing", source, None, None,
                    f"{target} is not there, but the recorded data folder is "
                    f"{active['path']}",
                    f"Restore the link: ln -sfn {_quote(active['path'])} {_quote(default)}")
            return result(
                "missing", source, None, None,
                f"{target} is not there. Its disk may be disconnected",
                way_out("Connect the disk. If the disk or the folder was renamed, run: "
                        "cctally setup --data-dir <new path>."))
        if active:
            return result(
                "lost-link", "recorded", None, None,
                f"the link at {default} is gone. The data is in {active['path']}",
                f"Restore it: ln -s {_quote(active['path'])} {_quote(default)}")
        return result("default", "default", default)

    committed_target = phase == "committed"
    reason = None if committed_target else _inactive_reason(seen, inactive)
    if reason:
        found = os.path.realpath(default)
        expected = (f" The active folder is {active['path']}: "
                    f"ln -sfn {_quote(active['path'])} {_quote(default)}" if active and seen.is_link
                    else " Put the active folder back there.")
        return result("mismatch", source, None, seen.folder_id,
                      f"{default} leads to {found}, which {reason}",
                      f"cctally does not write to a replaced folder.{expected}")
    if not seen.is_link:
        if active and not committed_target:
            return result(
                "split", source, None, seen.folder_id,
                f"there is a folder at {default}, but the recorded data folder is "
                f"{active['path']}. Nothing was merged",
                f"To use the recorded folder, move the other one away: "
                f"mv {_quote(default)} {_quote(str(default) + '.aside')} && "
                f"ln -s {_quote(active['path'])} {_quote(default)}")
        return result("default", "default", default, seen.folder_id)
    if not active and not move:
        return result("link", "link", default, seen.folder_id)
    expected_ids = [active["folderId"]] if active else []
    if move:
        expected_ids += [move["from"]["folderId"], move["to"]["folderId"]]
    if seen.folder_id in expected_ids:
        return result("recorded", "recorded", default, seen.folder_id)
    found = os.path.realpath(default)
    what = ("carries another identity" if seen.folder_id
            else "carries no cctally marker, like a restored copy")
    return result(
        "mismatch", source, None, seen.folder_id,
        f"{found} is not the folder that was recorded: it {what}" if found == active["path"]
        else f"the recorded data folder is {active['path']}, but {default} leads to {found}, "
             f"which {what}",
        "Connect the disk with the recorded folder." + (
            "" if seen.folder_id else
            f" If {found} is your restored data, run: "
            f"cctally setup --data-dir {_quote(found)}"))


def _denied(path, seen: _Seen) -> "tuple[str, str]":
    return (f"{path} cannot be opened: {seen.cause or 'permission denied'}",
            "On macOS, allow the terminal or app that runs cctally under System Settings > "
            "Privacy & Security > Files and Folders > Removable Volumes. Otherwise check "
            "the owner and the permissions of that folder.")


def is_sibling(home, path) -> bool:
    """Whether ``path`` is the checkout's or the preview channel's own folder."""
    default = default_data_dir(home)
    return any(same_place(path, default.with_name(name)) for name in SIBLING_NAMES)


def refusal_text(location: Location, *, moving: bool = False) -> str:
    """What a refused command prints: the folder, the cause, the next step."""
    if moving:
        return (f"cctally: the data folder {location.default_path} is being set up or moved "
                "right now. Run the command again when that has finished.")
    return (f"cctally: the data folder cannot be used ({location.state}): "
            f"{location.problem}.\n  {location.next_step}")


def label(location: Location) -> str:
    """The source of the folder, and its state when that says more."""
    if location.state in ("default", location.source):
        return location.source
    return f"{location.source}, {location.state}"


# ── locks (spec §4.3) ──────────────────────────────────────────────────────

_NO_LOCKS = frozenset(getattr(errno, n) for n in ("ENOTSUP", "EOPNOTSUPP", "ENOSYS")
                      if hasattr(errno, n))
#: Some network filesystems answer with one of these instead.
_MAYBE_NO_LOCKS = frozenset((errno.EINVAL, errno.EBADF))
_BUSY = (errno.EWOULDBLOCK, errno.EAGAIN)


def _open_folder(path) -> int:
    return os.open(path, os.O_RDONLY | os.O_DIRECTORY)


def _cannot_lock(path, code) -> bool:
    """Whether the filesystem cannot lock a folder at all, so that a mover, which
    needs the same lock, refuses there too."""
    if code in _NO_LOCKS:
        return True
    if code not in _MAYBE_NO_LOCKS:
        return False
    for mode in (fcntl.LOCK_SH, fcntl.LOCK_EX):
        fd = _open_folder(path)
        try:
            fcntl.flock(fd, mode | fcntl.LOCK_NB)
            return False
        except OSError as exc:
            if exc.errno not in _NO_LOCKS | _MAYBE_NO_LOCKS:
                return False
        finally:
            os.close(fd)
    return True


def _lock_shared(path) -> int:
    """An open descriptor of ``path``, locked shared unless its filesystem cannot
    lock. Raises :class:`Moving`, :class:`LockUnsupported` or ``OSError``."""
    fd = _open_folder(path)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        return fd
    except OSError as exc:
        if exc.errno not in _BUSY and _cannot_lock(path, exc.errno):
            return fd
        os.close(fd)
        if exc.errno in _BUSY:
            raise Moving(f"{path} is locked") from exc
        raise LockUnsupported(exc.errno, exc.strerror, os.fspath(path)) from exc
    except BaseException:
        os.close(fd)
        raise


def lock_exclusive(path, timeout_s: float) -> "int | None":
    """Lock a folder exclusively for a location change. None on timeout.

    Raises :class:`LockUnsupported` for every failure but a holder: a mover
    never runs without its lock."""
    deadline = time.monotonic() + max(0.0, timeout_s)
    fd = _open_folder(path)
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                held, fd = fd, None
                return held
            except OSError as exc:
                if exc.errno not in _BUSY:
                    raise LockUnsupported(exc.errno, exc.strerror, os.fspath(path)) from exc
            left = deadline - time.monotonic()
            if left <= 0:
                return None
            time.sleep(min(_POLL_S, left))
    finally:
        if fd is not None:
            os.close(fd)


@contextlib.contextmanager
def hold_shared(folder):
    """Keep ``folder`` from being moved while this process reads it."""
    fd = _lock_shared(folder)
    try:
        yield
    finally:
        os.close(fd)


def moving_now(home, data_dir) -> bool:
    """Whether a move or setup holds the home folder or ``data_dir``. For a
    report: the answer can be out of date at once."""
    for path in (home, data_dir):
        try:
            os.close(_lock_shared(path))
        except Moving:
            return True
        except OSError:
            continue
    return False


# ── the process gate (spec §4.3, §4.4) ─────────────────────────────────────

class _Gate:
    """What this process was admitted to. One of three forms: a held folder,
    bootstrap (no folder yet; the home lock is kept), or refused."""

    def __init__(self, home, path, options, *, fd=None, home_fd=None, refusal=None,
                 unlockable=None):
        self.home, self.path, self.options = home, os.fspath(path), options
        self.fd, self.home_fd, self.refusal = fd, home_fd, refusal
        self.unlockable = unlockable    # A `Location` that `classify` cannot know.

    def close(self):
        fds, self.fd, self.home_fd = (self.fd, self.home_fd), None, None
        for fd in fds:
            if fd is not None:
                with contextlib.suppress(OSError):
                    os.close(fd)


_gate: "_Gate | None" = None
#: Guards the bootstrap transition and the replacement of a held descriptor: the
#: dashboard asks from several threads.
_gate_lock = threading.Lock()


def _after_fork_in_child():
    global _gate_lock
    _gate_lock = threading.Lock()


os.register_at_fork(after_in_child=_after_fork_in_child)


def _install(gate: "_Gate | None") -> None:
    global _gate
    with _gate_lock:
        previous, _gate = _gate, gate
        if previous is not None:
            previous.close()


def release_gate() -> None:
    """Forget the admission. A location command needs it before it can lock
    exclusively what this process held; a forked child keeps its own copy."""
    _install(None)


def admit(home, data_dir, *, migrate=None, **classify_kwargs) -> Admission:
    """Admit this process to ``data_dir``, or say why not (spec §4.3).

    ``migrate()`` moves a waiting legacy folder to an absent default path, under
    the home lock. A refused process keeps no lock, and ``still_admitted()`` is
    False in it.
    """
    options = {"scan": False, **classify_kwargs}
    is_default = os.fspath(data_dir) == os.fspath(default_data_dir(home))

    def refuse(status, location, unlockable=None):
        _install(_Gate(home, data_dir, options, unlockable=unlockable, refusal=refusal_text(
            location, moving=status == "moving")))
        return Admission(status, location)

    def unlockable(path, exc):
        location = classify(home, **options)
        if location.problem:
            return refuse("unusable", location)
        location = location._replace(
            state="denied", folder=None,
            problem=f"{path} cannot be locked: {exc.strerror or exc}",
            next_step="cctally locks this folder so that a move and a running command never "
                      "write at the same time. Check its owner, its permissions and its disk.")
        return refuse("unusable", location, location)

    home_fd = fd = None
    try:
        try:
            home_fd = _lock_shared(home)
        except Moving:
            return refuse("moving", classify(home, **options))
        except LockUnsupported as exc:
            return unlockable(home, exc)
        except OSError as exc:
            # Without a home folder there is no default folder and no record to
            # protect, and an override does not need to be able to read it.
            if is_default and exc.errno not in (errno.ENOENT, errno.ENOTDIR):
                return unlockable(home, exc)
        location = classify(home, **options)
        if (migrate is not None and is_default and location.problem is None
                and not os.path.lexists(data_dir)):
            migrate()
            location = classify(home, **options)
        if location.problem:
            return refuse("unusable", location)
        try:
            fd = _lock_shared(data_dir)
        except FileNotFoundError:
            _install(_Gate(home, data_dir, options, home_fd=home_fd))
            home_fd = None
            return Admission("bootstrap", location)
        except Moving:
            return refuse("moving", location)
        except OSError as exc:
            return unlockable(data_dir, exc)
        _install(_Gate(home, data_dir, options, fd=fd))
        return Admission("admitted", location)
    finally:
        if home_fd is not None:
            os.close(home_fd)


def admit_path(home, raw) -> Admission:
    """Admit a process that was given its folder as a path, by its environment
    or its command line."""
    path = normalize_override(home, raw)
    if path == os.fspath(default_data_dir(home)):
        return admit(home, path)
    return admit(home, path, override=path)


def gate_request() -> "tuple | None":
    """What a worker process of this one passes to :func:`readmit`. None without
    a gate."""
    gate = _gate
    return None if gate is None else (os.fspath(gate.home), gate.path, dict(gate.options))


def readmit(request: "tuple | None") -> None:
    """Admit a worker process to its parent's folder, or raise
    :class:`DataDirLost`."""
    if request is None:
        return
    home, path, options = request
    if admit(home, path, **options).status not in ("admitted", "bootstrap"):
        raise DataDirLost(lost_text())


def still_admitted() -> bool:
    """Whether the path still leads to the folder this process was admitted to.

    True without a gate: a test or a tool that calls a function directly. In the
    bootstrap state the first call that finds the folder takes its lock and then
    releases the home lock."""
    if _gate is None:
        return True
    with _gate_lock:
        gate = _gate
        if gate is None:
            return True
        if gate.refusal is not None:
            return False
        if gate.fd is None:
            try:
                fd = _lock_shared(gate.path)
            except FileNotFoundError:
                return True
            except (Moving, OSError):
                return False
            # The home lock kept every mover out, but not a user's own `ln`.
            if classify(gate.home, **gate.options).problem:
                os.close(fd)
                return False
            home_fd, gate.fd, gate.home_fd = gate.home_fd, fd, None
            if home_fd is not None:
                os.close(home_fd)
            return True
        try:
            now, held = os.stat(gate.path), os.fstat(gate.fd)
        except OSError:
            return False
        return (now.st_dev, now.st_ino) == (held.st_dev, held.st_ino)


def require_admitted() -> None:
    """Call before a write that must not reach another folder. Raises
    :class:`DataDirLost`."""
    if not still_admitted():
        raise DataDirLost(lost_text())


def lost_text() -> str:
    """Why this process may not write any more."""
    gate = _gate
    if gate is None or gate.refusal is not None:
        return gate.refusal if gate else "cctally: the data folder is gone"
    location = classify(gate.home, **gate.options)
    if location.problem:
        return refusal_text(location)
    return (f"cctally: another folder appeared at {gate.path} while this command was running, "
            "so it stopped. Run the command again.")


def for_report(location: Location) -> Location:
    """``location``, or the reason why this process could not lock the folder."""
    gate = _gate
    if gate is None or gate.unlockable is None or location.problem:
        return location
    return gate.unlockable._replace(leftovers=location.leftovers)


def held_fds() -> "tuple[int, ...]":
    """The descriptors to pass to a child that has to hold the folder too."""
    with _gate_lock:
        gate = _gate
        if gate is None:
            return ()
        return tuple(fd for fd in (gate.fd, gate.home_fd) if fd is not None)
