"""Antigravity paths: store-root roles, the protected-root guard and the
private quota state directory (#1145 S2 spec §6.1, §6.3, §6.4).

S1's store-root roles and ``root_profile`` live here so that S1's discovery
(``bin/_cctally_antigravity_ingest.py``) and S2's writers share one definition
of what an Antigravity producer root is. The status-line receiver imports this
module, so it stays lean: stdlib only, and never ``sqlite3``, ``bin/cctally``
or a ``_cctally_*`` module (spec §6.1; the receiver's import-closure test pins
it). ``subprocess`` is imported only when a worker is actually spawned.

State directory ``<data dir>/antigravity-quota/`` (spec §6.3), mode ``0700``
with every file ``0600``:

* ``spool/`` published receipts not yet journaled, and ``spool/appended/``
  receipts journaled but not yet folded;
* ``last/<profile_key>.json`` and ``.lock``, the per-profile last-frame record;
* ``state.json`` and ``state.lock``, the work state (§6.4);
* ``quota.lease``, ``budget.lease`` and ``spawn.lock``, worker coordination;
* ``publish.lock``, shared by a receiver from its manifest check through its
  rename, exclusive for an exiting worker's final scan and uninstall's close;
* ``rejected.log``, structural lines only (at most 200);
* ``timing.enabled`` and ``timing.log``, acceptance-only timing evidence.
"""
from __future__ import annotations

import datetime as dt
import fcntl
import json
import os
import pathlib
import re
import time
from typing import Callable, Iterable, Mapping


# ── store-root roles (moved unchanged from S1's ingest module) ────────────

#: Default store roots under ``$HOME/.gemini`` and their roles (S1 §6.2).
ROOT_ROLES = (
    ("antigravity", "app"),
    ("antigravity-cli", "cli"),
    ("antigravity-ide", "ide"),
    ("antigravity-backup", "backup"),
)
_ROLE_BY_NAME = dict(ROOT_ROLES)
ROLE_OVERRIDE = "override"
ENV_DATA_DIR = "ANTIGRAVITY_DATA_DIR"


def root_profile(store_root: str) -> "tuple[str, str]":
    """``(lexical profile dir, role)`` of an override store root (§6.2)."""
    parent = os.path.dirname(store_root)
    role = _ROLE_BY_NAME.get(os.path.basename(store_root))
    if role is not None and os.path.basename(parent) == ".gemini":
        return parent, role
    return store_root, ROLE_OVERRIDE


# ── the protected-root guard (§6.1) ───────────────────────────────────────

def cli_root(home: "pathlib.Path | str") -> str:
    """The realpath of ``$HOME/.gemini/antigravity-cli`` (it need not exist)."""
    return os.path.realpath(os.path.join(os.fspath(home), ".gemini", "antigravity-cli"))


def protected_roots(env: Mapping[str, str], home: "pathlib.Path | str",
                    registered_cli_root: "pathlib.Path | str | None",
                    ) -> "frozenset[pathlib.Path]":
    """The union no new writer may write inside (spec §6.1).

    The registered CLI root, the four default producer roots under
    ``$HOME/.gemini`` and every ``ANTIGRAVITY_DATA_DIR`` entry, each as a
    realpath. An override adds roots and never removes a default one. An entry
    named ``conversations`` names its parent, as S1's discovery reads it."""
    roots: "set[pathlib.Path]" = set()
    gemini = os.path.join(os.fspath(home), ".gemini")
    for name, _role in ROOT_ROLES:
        roots.add(pathlib.Path(os.path.realpath(os.path.join(gemini, name))))
    raw = env.get(ENV_DATA_DIR)
    if raw:
        for part in raw.split(","):
            part = part.strip()
            if not part:
                continue
            lexical = os.path.abspath(os.path.expanduser(part))
            if os.path.basename(lexical) == "conversations":
                lexical = os.path.dirname(lexical)
            roots.add(pathlib.Path(os.path.realpath(lexical)))
    if registered_cli_root is not None and os.fspath(registered_cli_root):
        roots.add(pathlib.Path(os.path.realpath(os.fspath(registered_cli_root))))
    return frozenset(roots)


def inside_protected(path: "pathlib.Path | str",
                     roots: "Iterable[pathlib.Path | str]") -> bool:
    """True when the realpath of ``path`` (which need not exist) equals or lies
    inside the realpath of any root. Creates nothing."""
    target = os.path.realpath(os.fspath(path))
    for root in roots:
        base = os.path.realpath(os.fspath(root)).rstrip(os.sep) or os.sep
        if base == os.sep or target == base or target.startswith(base + os.sep):
            return True
    return False


#: The refusal every new writer prints for a data directory inside a
#: protected root (§6.1; agent wording).
PROTECTED_DATA_DIR_MESSAGE = ("the cctally data directory is inside an Antigravity"
                              " data directory; cctally will not write there.")


def writer_refused(data_dir: "pathlib.Path | str", env: Mapping[str, str],
                   home: "pathlib.Path | str") -> bool:
    """Whether a new writer must refuse ``data_dir`` before any startup
    mutation (§6.1): it, or a state directory under it, lies inside a
    protected root (the defaults, every ``ANTIGRAVITY_DATA_DIR`` entry and the
    CLI root the setup manifest registers). Reads the manifest only; creates
    nothing."""
    manifest = read_json_file(manifest_path(data_dir))
    registered = manifest.get("cli_root") if isinstance(manifest, dict) else None
    roots = protected_roots(env, home, registered if isinstance(registered, str) else None)
    return inside_protected(data_dir, roots) or any(
        inside_protected(d, roots) for d in state_write_dirs(data_dir))


# ── the state-directory layout (§6.3) ─────────────────────────────────────

STATE_DIRNAME = "antigravity-quota"
SETUP_DIRNAME = "antigravity-setup"
MANIFEST = "manifest.json"
HOOKS_MANIFEST = "hooks-manifest.json"
CONFIG = "config.json"

SPOOL = "spool"
APPENDED = os.path.join("spool", "appended")
LAST = "last"
STATE_JSON = "state.json"
STATE_LOCK = "state.lock"
QUOTA_LEASE = "quota.lease"
BUDGET_LEASE = "budget.lease"
SPAWN_LOCK = "spawn.lock"
PUBLISH_LOCK = "publish.lock"
HOOK_USAGE_LOCK = "hook-usage.lock"
HOOK_USAGE_STAMP = "hook-usage.stamp"
REJECTED_LOG = "rejected.log"
TIMING_FLAG = "timing.enabled"
TIMING_LOG = "timing.log"
#: Acceptance-only (spec §11.2): when this variable names a file, every
#: receiver, worker and CLI process start and every notifier invocation
#: appends one JSON line to it. Hidden, never documented for users, and a
#: single environment lookup when unset.
ENV_PROCESS_LOG = "CCTALLY_ACCEPTANCE_PROCESS_LOG"

#: ``state.lock`` is held for at most 50 ms (spec §6.4).
STATE_LOCK_WAIT_S = 0.050
#: Default minimum interval between hook-triggered ``agy usage --json`` calls.
DEFAULT_HOOK_THROTTLE_S = 60.0
#: Optional override for the hook usage throttle interval (seconds).
ENV_HOOK_THROTTLE_S = "CCTALLY_ANTIGRAVITY_HOOK_THROTTLE_S"
#: ``rejected.log`` keeps at most this many lines, oldest dropped (§6.3).
REJECTED_MAX_LINES = 200
#: Bound on any private JSON file this module reads.
_READ_LIMIT = 1 << 20

#: The hidden worker command and the environment key that names the inherited
#: ``spawn.lock`` descriptor in the spawned worker (spec §6.4 step 3).
WORKER_COMMAND = "_antigravity-quota-worker"
USAGE_CAPTURE_COMMAND = "_antigravity-usage-capture"
ENV_SPAWN_TOKEN_FD = "CCTALLY_ANTIGRAVITY_SPAWN_TOKEN_FD"


class StateBusy(Exception):
    """``state.lock`` was not acquired within its 50 ms bound."""


def state_dir(data_dir: "pathlib.Path | str") -> pathlib.Path:
    return pathlib.Path(os.fspath(data_dir)) / STATE_DIRNAME


def manifest_path(data_dir: "pathlib.Path | str") -> pathlib.Path:
    return pathlib.Path(os.fspath(data_dir)) / SETUP_DIRNAME / MANIFEST


def hooks_manifest_path(data_dir: "pathlib.Path | str") -> pathlib.Path:
    return pathlib.Path(os.fspath(data_dir)) / SETUP_DIRNAME / HOOKS_MANIFEST


def state_write_dirs(data_dir: "pathlib.Path | str") -> "tuple[pathlib.Path, ...]":
    """Every directory a quota writer writes into, for the §6.1 guard."""
    base = state_dir(data_dir)
    return (base, base / SPOOL, base / APPENDED, base / LAST)


def ensure_state_dir(data_dir: "pathlib.Path | str") -> pathlib.Path:
    """Create the state directory and its subdirectories, mode ``0700``.

    Creates nothing above ``<data dir>``; the data directory must exist."""
    base = state_dir(data_dir)
    for directory in (base, base / SPOOL, base / APPENDED, base / LAST):
        try:
            os.mkdir(directory, 0o700)
        except FileExistsError:
            continue
        os.chmod(directory, 0o700)
    return base


# ── descriptors and locks ─────────────────────────────────────────────────

def open_private(path: "pathlib.Path | str", flags: int) -> int:
    """Open with mode ``0600`` and close-on-exec."""
    return os.open(os.fspath(path), flags | os.O_CLOEXEC, 0o600)


def open_lock(path: "pathlib.Path | str") -> int:
    return open_private(path, os.O_RDWR | os.O_CREAT)


def flock_wait(fd: int, *, exclusive: bool, timeout_s: float) -> bool:
    """Take a ``flock`` with ``LOCK_NB`` retries for at most ``timeout_s``."""
    op = (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            fcntl.flock(fd, op)
            return True
        except (BlockingIOError, InterruptedError):
            pass
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.002)


def lock_held(path: "pathlib.Path | str") -> bool:
    """Probe a lock file with ``LOCK_NB``: True when another holder has it."""
    fd = open_lock(path)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (BlockingIOError, InterruptedError):
            return True
        return False
    finally:
        os.close(fd)


def atomic_write_bytes(path: "pathlib.Path | str", data: bytes) -> None:
    """Write a ``0600`` sibling temporary file and replace ``path`` with it."""
    path = pathlib.Path(os.fspath(path))
    tmp = path.with_name(".%s.%d.%s.tmp" % (path.name, os.getpid(), os.urandom(4).hex()))
    fd = open_private(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
    try:
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view):]
    except BaseException:
        os.close(fd)
        _unlink_quietly(tmp)
        raise
    os.close(fd)
    try:
        os.replace(tmp, path)
    except BaseException:
        _unlink_quietly(tmp)
        raise


def atomic_write_json(path: "pathlib.Path | str", obj) -> None:
    atomic_write_bytes(path, json.dumps(obj, sort_keys=True, separators=(",", ":"))
                       .encode("utf-8"))


def read_json_file(path: "pathlib.Path | str", *, limit: int = _READ_LIMIT):
    """The parsed JSON at ``path``, or None when missing, oversized or invalid."""
    try:
        fd = os.open(os.fspath(path), os.O_RDONLY | os.O_CLOEXEC | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        chunks = []
        size = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            size += len(chunk)
            if size > limit:
                return None
            chunks.append(chunk)
    except OSError:
        return None
    finally:
        os.close(fd)
    try:
        return json.loads(b"".join(chunks).decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None


def _unlink_quietly(path) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


# ── the work state (§6.4) ─────────────────────────────────────────────────

def read_state(data_dir: "pathlib.Path | str") -> dict:
    """``state.json`` (replaced atomically, so no lock is needed to read it)."""
    obj = read_json_file(state_dir(data_dir) / STATE_JSON)
    return obj if isinstance(obj, dict) else {}


def update_state(data_dir: "pathlib.Path | str",
                 fn: "Callable[[dict], dict]") -> dict:
    """Apply ``fn`` to the work state and replace ``state.json`` atomically
    under ``state.lock``, waiting at most 50 ms for it (raises StateBusy)."""
    base = state_dir(data_dir)
    fd = open_lock(base / STATE_LOCK)
    try:
        if not flock_wait(fd, exclusive=True, timeout_s=STATE_LOCK_WAIT_S):
            raise StateBusy(os.fspath(base / STATE_LOCK))
        new = fn(dict(read_state(data_dir)))
        if not isinstance(new, dict):
            raise TypeError("update_state: fn must return a dict")
        atomic_write_json(base / STATE_JSON, new)
        return new
    finally:
        os.close(fd)


def coordinate(value) -> "tuple[str, int] | None":
    """A journal coordinate ``(segment, offset)`` from its JSON form."""
    if (isinstance(value, (list, tuple)) and len(value) == 2
            and isinstance(value[0], str) and isinstance(value[1], int)
            and not isinstance(value[1], bool)):
        return (value[0], value[1])
    return None


def _has_receipt_files(directory: pathlib.Path) -> bool:
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                if (entry.name.endswith(".json") and not entry.name.startswith(".")
                        and entry.is_file(follow_symlinks=False)):
                    return True
    except OSError:
        return False
    return False


def _count(value) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def owed_work(data_dir: "pathlib.Path | str", now_wall: float) -> bool:
    """Whether any quota or budget work is owed (spec §6.4): a non-empty
    ``spool/`` or ``spool/appended/``, ``appended_through > settled_through``,
    or ``budget_request > budget_ack`` once ``budget_next_attempt_wall`` is
    reached."""
    base = state_dir(data_dir)
    if _has_receipt_files(base / SPOOL) or _has_receipt_files(base / APPENDED):
        return True
    state = read_state(data_dir)
    appended = coordinate(state.get("appended_through"))
    settled = coordinate(state.get("settled_through"))
    if appended is not None and (settled is None or appended > settled):
        return True
    if _count(state.get("budget_request")) > _count(state.get("budget_ack")):
        next_wall = state.get("budget_next_attempt_wall")
        if not isinstance(next_wall, (int, float)) or isinstance(next_wall, bool):
            next_wall = 0.0
        if now_wall >= next_wall:
            return True
    return False


# ── spool names (§6.3) ────────────────────────────────────────────────────

_SPOOL_NAME_RE = re.compile(
    r"(\d{8}T\d{9}Z)-(agq1-[0-9a-f]{32})\.json", re.ASCII)


def spool_name(captured_at: str, receipt_id: str) -> str:
    """``<compact captured_at>-<receipt_id>.json``: lexical order is
    ``(captured_at, receipt_id)`` order, the worker's batch order (§6.4)."""
    compact = captured_at.replace("-", "").replace(":", "").replace(".", "")
    return "%s-%s.json" % (compact, receipt_id)


def parse_spool_name(name: str) -> "tuple[str, str] | None":
    """``(compact captured_at, receipt_id)`` of a spool file name, or None."""
    match = _SPOOL_NAME_RE.fullmatch(name)
    return (match.group(1), match.group(2)) if match else None


# ── rejected.log (§6.3) ───────────────────────────────────────────────────

_SAFE_FIELD_RE = re.compile(r"[A-Za-z0-9._-]{1,128}", re.ASCII)


def append_rejected(data_dir: "pathlib.Path | str", *, name: str, size: int,
                    reason: str, now_wall: float) -> bool:
    """Append one structural line (time, file name, size, reason; never the
    bytes) and keep the newest 200. Serialized by ``state.lock`` with its
    50 ms bound; a line that cannot take the lock is dropped (returns False)."""
    stamp = dt.datetime.fromtimestamp(now_wall, dt.timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ")
    name = name if _SAFE_FIELD_RE.fullmatch(name or "") else "?"
    reason = reason if _SAFE_FIELD_RE.fullmatch(reason or "") else "?"
    size = size if isinstance(size, int) and not isinstance(size, bool) else -1
    line = "%s\t%s\t%d\t%s\n" % (stamp, name, size, reason)
    base = state_dir(data_dir)
    fd = open_lock(base / STATE_LOCK)
    try:
        if not flock_wait(fd, exclusive=True, timeout_s=STATE_LOCK_WAIT_S):
            return False
        path = base / REJECTED_LOG
        try:
            with open(path, "rb") as handle:
                old = handle.read(_READ_LIMIT).decode("utf-8", "replace").splitlines(True)
        except OSError:
            old = []
        lines = (old + [line])[-REJECTED_MAX_LINES:]
        atomic_write_bytes(path, "".join(lines).encode("utf-8"))
        return True
    finally:
        os.close(fd)


# ── spawn admission (§6.4 steps 1–3) ──────────────────────────────────────

def take_spawn_token(data_dir: "pathlib.Path | str") -> "int | None":
    """``spawn.lock`` taken with ``LOCK_NB``: its descriptor, or None when a
    successor already holds it."""
    fd = open_lock(state_dir(data_dir) / SPAWN_LOCK)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (BlockingIOError, InterruptedError):
        os.close(fd)
        return None
    except BaseException:
        os.close(fd)
        raise
    return fd


#: Workers this process spawned and has not yet reaped. Holding them keeps a
#: long-lived caller from accumulating zombies (each spawn reaps the finished
#: ones) and keeps ``Popen.__del__`` from warning about a live detached child.
_SPAWNED: list = []


def spawn_worker(data_dir: "pathlib.Path | str", registration_id: str, *,
                 interpreter: str, cctally_path: str, token_fd: int) -> None:
    """Spawn ``'<interpreter>' '<cctally>' _antigravity-quota-worker
    --registration R`` detached: a new session, stdio on ``/dev/null``,
    ``CCTALLY_DATA_DIR=D``, and no inherited descriptor except the
    ``spawn.lock`` token, whose number the child reads from
    ``CCTALLY_ANTIGRAVITY_SPAWN_TOKEN_FD``. Raises on failure."""
    import subprocess

    if not interpreter or not cctally_path:
        raise OSError("antigravity quota worker: no interpreter or cctally path")
    env = dict(os.environ)
    env["CCTALLY_DATA_DIR"] = os.fspath(data_dir)
    env[ENV_SPAWN_TOKEN_FD] = str(token_fd)
    _SPAWNED[:] = [proc for proc in _SPAWNED if proc.poll() is None]
    _SPAWNED.append(subprocess.Popen(
        [interpreter, cctally_path, WORKER_COMMAND, "--registration", registration_id],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, close_fds=True, pass_fds=(token_fd,),
        start_new_session=True, env=env))


def acceptance_process_log(role: str, argv, *, env: "Mapping[str, str] | None" = None
                           ) -> None:
    """Append one line for ``role`` (``receiver``, ``worker``, ``cli`` or
    ``notifier``) to the acceptance process log, when it is configured. The
    line carries the wall and monotonic instants, the pid, the parent pid and
    ``argv``. Never raises."""
    path = (os.environ if env is None else env).get(ENV_PROCESS_LOG)
    if not path:
        return
    try:
        line = json.dumps({"at": time.time(), "mono": time.monotonic(),
                           "pid": os.getpid(), "ppid": os.getppid(), "role": role,
                           "argv": [str(a) for a in argv]}, sort_keys=True) + "\n"
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_CLOEXEC, 0o600)
        try:
            os.write(fd, line.encode("utf-8"))
        finally:
            os.close(fd)
    except Exception:  # noqa: BLE001 — acceptance evidence never breaks a run
        pass


def request_worker(data_dir: "pathlib.Path | str", registration_id: str, *,
                   interpreter: str, cctally_path: str) -> str:
    """Spawn admission, one protocol for every party (spec §6.4).

    1. Probe ``quota.lease`` with ``LOCK_NB``: held → ``"held"`` (the holder
       re-checks owed work after it releases).
    2. Take ``spawn.lock`` with ``LOCK_NB``: held → ``"token"`` (a spawned
       successor is starting).
    3. Spawn the worker, passing it the token → ``"spawned"``.

    Any failure is ``"error"``; the token is released with this process's
    descriptor, so a failed spawn never suppresses a later wake."""
    base = state_dir(data_dir)
    try:
        if lock_held(base / QUOTA_LEASE):
            return "held"
        token = take_spawn_token(data_dir)
    except OSError:
        return "error"
    if token is None:
        return "token"
    try:
        spawn_worker(data_dir, registration_id, interpreter=interpreter,
                     cctally_path=cctally_path, token_fd=token)
        return "spawned"
    except Exception:
        return "error"
    finally:
        os.close(token)


# ── hook-triggered `agy usage --json` throttle and spawn ──────────────────

def hook_throttle_seconds(env: "Mapping[str, str] | None" = None) -> float:
    """Minimum seconds between hook-triggered ``agy usage --json`` captures."""
    source = os.environ if env is None else env
    raw = source.get(ENV_HOOK_THROTTLE_S)
    if raw is not None and raw.strip():
        try:
            value = float(raw)
            if value >= 0:
                return value
        except ValueError:
            pass
    return DEFAULT_HOOK_THROTTLE_S


def hook_throttle_due(data_dir: "pathlib.Path | str", *,
                      now_wall: "float | None" = None,
                      throttle_s: "float | None" = None) -> bool:
    """True when no recent hook usage capture ran within ``throttle_s``."""
    now = time.time() if now_wall is None else float(now_wall)
    interval = hook_throttle_seconds() if throttle_s is None else float(throttle_s)
    if interval <= 0:
        return True
    stamp = state_dir(data_dir) / HOOK_USAGE_STAMP
    try:
        raw = stamp.read_text(encoding="ascii").strip()
        last = float(raw)
    except (OSError, ValueError):
        return True
    # Treat a far-future clock jump (> interval ahead) as expired rather than
    # suppressing captures indefinitely.
    if last > now + interval:
        return True
    return (now - last) >= interval


def touch_hook_throttle(data_dir: "pathlib.Path | str", *,
                        now_wall: "float | None" = None) -> None:
    """Record the start time of a hook usage capture atomically."""
    now = time.time() if now_wall is None else float(now_wall)
    base = ensure_state_dir(data_dir)
    atomic_write_bytes(base / HOOK_USAGE_STAMP, ("%.3f\n" % now).encode("ascii"))


def spawn_usage_capture(data_dir: "pathlib.Path | str", *,
                        interpreter: str, cctally_path: str,
                        registration_id: "str | None" = None) -> bool:
    """Spawn ``'<interpreter>' '<cctally>' _antigravity-usage-capture`` detached.

    Returns True when a capture process was spawned, False when the lock is
    already held or spawning failed. Never raises."""
    import subprocess

    if not interpreter or not cctally_path:
        return False
    base = state_dir(data_dir)
    try:
        if lock_held(base / HOOK_USAGE_LOCK):
            return False
    except OSError:
        return False
    env = dict(os.environ)
    env["CCTALLY_DATA_DIR"] = os.fspath(data_dir)
    argv = [interpreter, cctally_path, USAGE_CAPTURE_COMMAND]
    if registration_id:
        argv += ["--registration", registration_id]
    try:
        _SPAWNED[:] = [proc for proc in _SPAWNED if proc.poll() is None]
        _SPAWNED.append(subprocess.Popen(
            argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, close_fds=True,
            start_new_session=True, env=env))
        return True
    except Exception:
        return False
