"""The exiting `_bulk-pass` child and its parent coordinator (#1157 §3.3, §3.4).

macOS never returns resident memory a long-lived process has touched, so the
dashboard does corpus-scale passes (bulk Codex accounting, bulk Codex and
Claude conversation syncs, the conversation open-time derivations) in a child
that exits. The owning dashboard thread waits for the child, then replays its
captured effects and certifies in the parent.

**Transport.** Every message is one frame: a fixed header (magic, protocol
version, the sender's build identity, the message kind, the payload length)
followed by a protocol-5 pickle, at most ``MAX_FRAME_BYTES``. The parent reads
with a restricted unpickler that admits only cctally's own classes, standard
containers, ``datetime`` and ``pathlib`` paths. The child's stdin is the
control pipe (the request, then pacing-state frames); its one other inherited
descriptor is the result pipe, which carries exactly one ``result`` or
``failure`` frame.

**Child** (`child_main`). It validates the channel and the request (anything
invalid exits 2 before a store module is dispatched), refuses on a build
identity that is not its own (``build_mismatch``), verifies its resolved
paths, establishes the requesting owner thread's ``process`` authority, wait
policy and quota-projection policy, activates spawn capture, installs its
cancellation (a SIGTERM handler that only sets a flag, control-pipe EOF, and a
watchdog that kills its own process group ``WATCHDOG_GRACE_S`` after the flag
is set), runs the fenced opens (`StoreFence`) with recovery disabled, and
dispatches the operation. Operations are registered by name
(`register_operation`); an unregistered one fails with origin
``unregistered``.

**Spawn capture.** In a child no launcher spawns: each records its launch
obligation (`capture_launch`) before any marker or throttle stamp and returns
as a deferred request; `notify_owner` events are captured too. The ordered
effect list rides the result and every typed failure, and the parent replays
it (`replay_effects`) through its own requesters after the child exits, so its
startup deferral and admission apply exactly as to its own requests.

**Parent** (`BulkCoordinator`). It reserves a slot at the admission point
(FIFO; the wait holds no lock), re-checks the store identities, launches the
child in a new process group, writes the request, reads the result pipe to EOF
concurrently with the child's work, reaps with ``os.wait4``, requires an empty
process group, re-checks the identities and returns the result or raises
`BulkChildFailed`. Success needs all of: a complete validated reply, exit 0, a
reap and ``killpg(pgid, 0)`` answering ``ESRCH``.

Test-only seam: ``CCTALLY_TEST_BULK_OPERATIONS`` names a Python file whose
``OPERATIONS`` mapping substitutes the callable behind an allowlisted name in
the child. The coordinator never sets it and no request field selects it.
"""
from __future__ import annotations

import contextlib
import dataclasses
import errno
import hashlib
import io
import os
import pathlib
import pickle
import select
import signal
import stat
import struct
import subprocess
import sys
import threading
import time
from typing import Any, Callable

OPERATIONS = ("codex-accounting", "codex-conversations",
              "claude-conversations", "conversation-derivations")
PROTOCOL_VERSION = 1
MAX_FRAME_BYTES = 64 * 1024 * 1024
WATCHDOG_GRACE_S = 30.0

#: The roles a child's captured launch may name (spec §3.3).
LAUNCH_ROLES = ("replay-drain", "prune-drain", "inventory-bootstrap",
                "quota-verify", "quota-index-rebuild", "stats-epoch-rebuild",
                "stats-corruption-heal", "artifact-retention")
REFUSALS = ("build_mismatch", "identity_mismatch", "recovery_pending")
BUDGETS = ("bulk-accounting", "bulk-conversation")
#: The hidden self-subcommand.
COMMAND = "_bulk-pass"
#: Test-only (see the module docstring).
TEST_OPERATIONS_ENV = "CCTALLY_TEST_BULK_OPERATIONS"

_MAGIC = b"CCBULK\x00\x01"
_KINDS = ("request", "pacing", "result", "failure")
#: magic, version, build identity (64 hex chars), kind (16 bytes), length.
_HEADER = struct.Struct(">8sH64s16sQ")

#: How long the parent waits for exit after the reply's EOF, and for the
#: child (then its group) after each SIGTERM, before escalating.
REAP_WAIT_S = 10.0
TERM_WAIT_S = 5.0
#: How long the result pipe may stay open after the child was reaped (a
#: descendant holding the write end) before the group is killed.
EOF_AFTER_EXIT_S = 5.0
#: How often the coordinator forwards a changed arbiter state.
PACING_POLL_S = 0.25


class ProtocolError(Exception):
    """A malformed, oversized, unversioned or unrecognized frame."""


class FrameEOF(ProtocolError):
    """The stream ended before a frame began."""


class BulkFenceRefused(RuntimeError):
    """An operation's own re-check of its fence refused; carries the refusal
    token (``identity_mismatch`` or ``recovery_pending``)."""

    def __init__(self, refusal: str) -> None:
        self.refusal = refusal
        super().__init__(refusal)


class SpawnCaptureError(RuntimeError):
    """A launch was captured outside a child, or a child spawned detached."""


from _lib_cpu_pacer import PaceCancelled as BulkCancelled  # noqa: E402


# ── types ───────────────────────────────────────────────────────────────

@dataclasses.dataclass(frozen=True)
class StoreIdentity:
    store: str
    st_dev: int
    st_ino: int


@dataclasses.dataclass(frozen=True)
class BulkRequest:
    operation: str
    args: dict
    data_dir: str
    codex_roots: "tuple[str, ...]"
    claude_dir: str
    wait_policy: str
    quota_reconcile_armed: bool
    cpu_duty: float
    trace_armed: bool
    identities: "tuple[StoreIdentity, ...]"
    build: str
    budget: str


@dataclasses.dataclass
class Effect:
    kind: str
    payload: dict


@dataclasses.dataclass
class BulkResult:
    stats: object = None
    walk_report: object = None
    retention_outcome: object = None
    retention_ledger: list = dataclasses.field(default_factory=list)
    retention_operations: list = dataclasses.field(default_factory=list)
    effects: list = dataclasses.field(default_factory=list)
    total_changes: int = 0
    counters: dict = dataclasses.field(default_factory=dict)
    spans: list = dataclasses.field(default_factory=list)
    write_bytes: int = 0
    pause_s: float = 0.0
    #: Set by the parent from `wait4` (the child's user + system time).
    cpu_s: float = 0.0


@dataclasses.dataclass
class BulkFailure:
    exc_class: str
    sqlite_family: "str | None"
    origin: str
    message: str
    refusal: "str | None" = None
    effects: list = dataclasses.field(default_factory=list)


class BulkChildFailed(Exception):
    """The child's pass did not certify. ``failure`` is the typed failure the
    child (or the coordinator) reported, or None when no reply exists;
    ``possibly_changed`` says whether committed state may have changed."""

    def __init__(self, failure: "BulkFailure | None",
                 possibly_changed: bool) -> None:
        self.failure = failure
        self.possibly_changed = bool(possibly_changed)
        what = ("no reply" if failure is None else
                f"{failure.origin}: {failure.refusal or failure.exc_class}")
        super().__init__(f"bulk pass failed ({what})")


# ── build identity ──────────────────────────────────────────────────────

def build_identity(bin_dir: pathlib.Path) -> str:
    """The hex SHA-256 over ``bin/cctally`` and every ``bin/*.py``, in sorted
    path order (each file's name and length precede its bytes)."""
    bin_dir = pathlib.Path(bin_dir)
    files = sorted([bin_dir / "cctally"] + list(bin_dir.glob("*.py")),
                   key=lambda p: p.name)
    digest = hashlib.sha256()
    for path in files:
        try:
            data = path.read_bytes()
        except FileNotFoundError:
            continue
        digest.update(path.name.encode("utf-8") + b"\0")
        digest.update(len(data).to_bytes(8, "big"))
        digest.update(data)
    return digest.hexdigest()


BIN_DIR = pathlib.Path(__file__).resolve().parent


# ── frames ──────────────────────────────────────────────────────────────

_SAFE_BUILTINS = frozenset({
    "set", "frozenset", "list", "dict", "tuple", "bytes", "bytearray",
    "complex", "slice", "range", "bool", "int", "float", "str", "object",
})
_SAFE_GLOBALS = {
    "collections": frozenset({"OrderedDict", "deque", "defaultdict",
                              "Counter"}),
    "datetime": frozenset({"datetime", "date", "time", "timedelta",
                           "timezone"}),
    "zoneinfo": frozenset({"ZoneInfo", "ZoneInfo._unpickle"}),
    "copyreg": frozenset({"_reconstructor"}),
}


class _RestrictedUnpickler(pickle.Unpickler):
    def find_class(self, module, name):
        if module == "builtins" and name in _SAFE_BUILTINS:
            return super().find_class(module, name)
        if name in _SAFE_GLOBALS.get(module, ()):
            return super().find_class(module, name)
        if module == "pathlib" or module.startswith("pathlib."):
            if name in ("Path", "PosixPath", "PurePath", "PurePosixPath"):
                return super().find_class(module, name)
        if (module.startswith(("_cctally_", "_lib_")) or module == "cctally"):
            obj = super().find_class(module, name)
            if isinstance(obj, type):
                return obj
        raise pickle.UnpicklingError(f"global {module}.{name} is not allowed")


def _loads(body: bytes):
    try:
        return _RestrictedUnpickler(io.BytesIO(body)).load()
    except ProtocolError:
        raise
    except Exception as exc:  # noqa: BLE001 — every decode failure is malformed
        raise ProtocolError(f"undecodable payload: {exc}") from exc


def encode_frame(kind: str, payload, *, build: str) -> bytes:
    if kind not in _KINDS:
        raise ProtocolError(f"unknown frame kind {kind!r}")
    if not isinstance(build, str) or len(build) != 64:
        raise ProtocolError("malformed build identity")
    body = pickle.dumps(payload, protocol=5)
    if len(body) > MAX_FRAME_BYTES:
        raise ProtocolError(f"frame of {len(body)} bytes exceeds the cap")
    return _HEADER.pack(_MAGIC, PROTOCOL_VERSION, build.encode("ascii"),
                        kind.encode("ascii").ljust(16, b"\0"),
                        len(body)) + body


def _parse_header(header: bytes, build: "str | None") -> "tuple[str, int, str]":
    try:
        magic, version, sender, kind_raw, length = _HEADER.unpack(header)
    except struct.error as exc:
        raise ProtocolError(f"short header: {exc}") from exc
    if magic != _MAGIC:
        raise ProtocolError("wrong magic")
    if version != PROTOCOL_VERSION:
        raise ProtocolError(f"protocol version {version} is not "
                            f"{PROTOCOL_VERSION}")
    try:
        sender_build = sender.decode("ascii")
        kind = kind_raw.rstrip(b"\0").decode("ascii")
    except UnicodeDecodeError as exc:
        raise ProtocolError("undecodable header") from exc
    if kind not in _KINDS:
        raise ProtocolError(f"unknown frame kind {kind!r}")
    if length > MAX_FRAME_BYTES:
        raise ProtocolError(f"frame of {length} bytes exceeds the cap")
    if build is not None and sender_build != build:
        raise ProtocolError("frame from another build")
    return kind, length, sender_build


def decode_frame(data: bytes, *, build: "str | None") -> "tuple[str, object]":
    """One whole frame from ``data``, which must hold exactly one."""
    if len(data) < _HEADER.size:
        raise ProtocolError("truncated header")
    kind, length, _sender = _parse_header(data[:_HEADER.size], build)
    body = data[_HEADER.size:]
    if len(body) != length:
        raise ProtocolError("truncated or overlong body")
    return kind, _loads(body)


def _read_exact(fd: int, count: int, *, at_start: bool) -> bytes:
    chunks = []
    remaining = count
    while remaining:
        try:
            chunk = os.read(fd, min(remaining, 1 << 20))
        except InterruptedError:
            continue
        if not chunk:
            if at_start and remaining == count:
                raise FrameEOF("end of stream")
            raise ProtocolError("truncated frame")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def write_frame(fd: int, kind: str, payload, *, build: str) -> None:
    """Write one frame to ``fd`` (blocking)."""
    data = memoryview(encode_frame(kind, payload, build=build))
    while data:
        try:
            written = os.write(fd, data)
        except InterruptedError:
            continue
        data = data[written:]


def read_frame(fd: int, *, build: "str | None") -> "tuple[str, object]":
    """Read one frame from ``fd``. ``build`` None accepts any sender build
    (the child reads the request so, then compares it to its own)."""
    header = _read_exact(fd, _HEADER.size, at_start=True)
    kind, length, _sender = _parse_header(header, build)
    body = _read_exact(fd, length, at_start=False) if length else b""
    return kind, _loads(body)


# ── spawn capture (child only) ──────────────────────────────────────────

_CAPTURE: "list[Effect] | None" = None


def capture_active() -> bool:
    return _CAPTURE is not None


def capture_launch(role: str, payload: dict) -> None:
    """Record a launch obligation instead of spawning (child only)."""
    if role not in LAUNCH_ROLES:
        raise ValueError(f"unknown launch role {role!r}")
    if _CAPTURE is None:
        raise SpawnCaptureError(f"capture of {role!r} outside a bulk child")
    _CAPTURE.append(Effect(f"launch:{role}", dict(payload or {})))


def _capture_notify(store, readiness) -> None:
    if _CAPTURE is not None:
        _CAPTURE.append(Effect("notify_owner",
                               {"store": store, "readiness": readiness}))


@contextlib.contextmanager
def _capture_scope():
    global _CAPTURE
    saved = _CAPTURE
    effects: "list[Effect]" = []
    _CAPTURE = effects
    try:
        yield effects
    finally:
        _CAPTURE = saved


def assert_spawn_allowed(what: str) -> None:
    """The spawn trap: a detached spawn inside a child means a launcher
    escaped capture (its child would overlap the admission point)."""
    if _CAPTURE is not None:
        raise SpawnCaptureError(
            f"{what}: a bulk child spawned detached instead of capturing")


# ── operations ──────────────────────────────────────────────────────────

_REGISTRY: "dict[str, Callable]" = {}


def register_operation(name: str, fn: Callable) -> None:
    """Register ``fn(request, fence) -> BulkResult`` for an allowlisted
    operation (Task 3 registers the four)."""
    if name not in OPERATIONS:
        raise ValueError(f"{name!r} is not an allowlisted bulk operation")
    _REGISTRY[name] = fn


def _test_operations() -> dict:
    path = os.environ.get(TEST_OPERATIONS_ENV)
    if not path:
        return {}
    import importlib.util
    spec = importlib.util.spec_from_file_location("_bulk_pass_test_ops", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules["_bulk_pass_test_ops"] = module
    spec.loader.exec_module(module)
    return {name: fn for name, fn in getattr(module, "OPERATIONS", {}).items()
            if name in OPERATIONS}


def _resolve_operation(name: str) -> "Callable | None":
    if name not in OPERATIONS:
        return None
    substitute = _test_operations().get(name)
    if substitute is None and name not in _REGISTRY:
        # The production operations register themselves on import (#1157
        # Task 3), loaded here so neither module imports the other eagerly.
        import _lib_bulk_operations  # noqa: F401
    return substitute or _REGISTRY.get(name)


# ── the store fence (child) ─────────────────────────────────────────────

def _core():
    return sys.modules.get("_cctally_core") or __import__("_cctally_core")


def _store_paths(store: str) -> "tuple[pathlib.Path, pathlib.Path]":
    access = sys.modules.get("_cctally_store_access") or __import__(
        "_cctally_store_access")
    return access._store_db_path(store), access._store_lock_path(store)


def stat_identity(store: str) -> StoreIdentity:
    """The store's current ``(st_dev, st_ino)``; ``(0, 0)`` when absent."""
    db_path, _lock = _store_paths(store)
    try:
        st = os.stat(db_path)
    except FileNotFoundError:
        return StoreIdentity(store, 0, 0)
    return StoreIdentity(store, int(st.st_dev), int(st.st_ino))


def store_identities(stores) -> "tuple[StoreIdentity, ...]":
    return tuple(stat_identity(store) for store in stores)


def _recovery_pending(store: str, db_path: pathlib.Path) -> bool:
    db = sys.modules.get("_cctally_db") or __import__("_cctally_db")
    candidates = [db._quarantine_pending_path(db_path),
                  db._repair_marker_path(db_path)]
    if store == "stats":
        st = sys.modules.get("_cctally_store") or __import__("_cctally_store")
        candidates.append(st._stats_publication_marker(db_path))
        candidates.append(st._stats_repair_marker(db_path))
    elif store == "conversations":
        cache = sys.modules.get("_cctally_cache") or __import__(
            "_cctally_cache")
        candidates.append(cache._conversation_recovery_state_path())
    return any(pathlib.Path(p).exists() for p in candidates)


class StoreFence:
    """Each dependency's store admission lock (its maintenance lock), held
    SHARED from before its identity check until the operation's connections
    are open (`opened`) or the operation ends. Every family replacement and
    recovery takes that lock EXCLUSIVE, so none can land between the check
    and the open, or be in progress during either."""

    def __init__(self, identities, *, owner_wait_s: "float | None" = None):
        self.identities = tuple(identities)
        self._owner_wait_s = owner_wait_s
        self._held: "list[Any]" = []

    def acquire(self) -> "str | None":
        """Take the locks and validate; a refusal token, or None."""
        import fcntl
        store_mod = sys.modules.get("_cctally_store") or __import__(
            "_cctally_store")
        for ident in self.identities:
            db_path, lock_path = _store_paths(ident.store)
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            fh = open(lock_path, "a+")
            self._held.append(fh)
            if self._owner_wait_s is None:
                fcntl.flock(fh, fcntl.LOCK_SH)
            else:
                err = store_mod.admission_flock(
                    fh, fcntl.LOCK_SH, time.monotonic() + self._owner_wait_s)
                if err is not None:
                    return "recovery_pending"
            now = stat_identity(ident.store)
            if (now.st_dev, now.st_ino) != (ident.st_dev, ident.st_ino):
                return "identity_mismatch"
            if _recovery_pending(ident.store, db_path):
                return "recovery_pending"
        return None

    def opened(self) -> None:
        """The operation's connections are open and verified: release."""
        self.release()

    def release(self) -> None:
        import fcntl
        held, self._held = self._held, []
        for fh in held:
            try:
                fcntl.flock(fh, fcntl.LOCK_UN)
            except OSError:
                pass
            fh.close()


# ── failure shaping ─────────────────────────────────────────────────────

def _sqlite_family(exc: BaseException) -> "str | None":
    import sqlite3
    if not isinstance(exc, sqlite3.Error):
        return None
    try:
        db = sys.modules.get("_cctally_db") or __import__("_cctally_db")
        if db._is_sqlite_corruption_error(exc):
            return "corruption"
    except Exception:  # noqa: BLE001
        pass
    text = str(exc).lower()
    if "locked" in text or "busy" in text:
        return "busy"
    return type(exc).__name__


def _failure_from(exc: BaseException, effects, *, origin: str = "operation"
                  ) -> BulkFailure:
    refusal = None
    core = sys.modules.get("_cctally_core")
    pending = getattr(core, "RecoveryPendingRefusal", None)
    if isinstance(exc, BulkFenceRefused):
        refusal = exc.refusal
    if pending is not None and isinstance(exc, pending):
        refusal = "recovery_pending"
    if isinstance(exc, BulkCancelled):
        origin = "cancelled"
    return BulkFailure(exc_class=type(exc).__name__,
                       sqlite_family=_sqlite_family(exc), origin=origin,
                       message=str(exc)[:2000], refusal=refusal,
                       effects=list(effects))


def failure_exception(failure: BulkFailure) -> BaseException:
    """The exception a typed SQLite failure re-raises as in the parent: the
    same ``sqlite3`` class, marked with the bulk-child origin
    (``bulk_child_origin``), for the existing recovery plan."""
    import sqlite3
    cls = getattr(sqlite3, failure.exc_class, None)
    if not (isinstance(cls, type) and issubclass(cls, sqlite3.Error)):
        cls = sqlite3.DatabaseError if failure.sqlite_family else RuntimeError
    exc = cls(failure.message)
    exc.bulk_child_origin = failure.origin
    return exc


# ── the child ───────────────────────────────────────────────────────────

def _is_pipe(fd: int) -> bool:
    try:
        return stat.S_ISFIFO(os.fstat(fd).st_mode)
    except OSError:
        return False


def _parse_result_fd(argv) -> "int | None":
    argv = list(argv or [])
    if len(argv) != 2 or argv[0] != "--result-fd":
        return None
    try:
        fd = int(argv[1])
    except ValueError:
        return None
    if fd <= 2 or not _is_pipe(fd):
        return None
    return fd


def _valid_request(request) -> bool:
    if not isinstance(request, BulkRequest):
        return False
    if request.operation not in OPERATIONS or request.budget not in BUDGETS:
        return False
    if not isinstance(request.args, dict) or not isinstance(request.build, str):
        return False
    if len(request.build) != 64:
        return False
    if not all(isinstance(i, StoreIdentity) for i in request.identities):
        return False
    return isinstance(request.data_dir, str) and bool(request.data_dir)


def current_paths() -> "tuple[str, tuple[str, ...], str]":
    """This process's resolved data directory, Codex roots and Claude data
    directories (comma-joined), as a request carries them."""
    core = _core()
    cli = sys.modules.get("cctally") or sys.modules.get("__main__")
    roots = tuple(str(p) for p in cli._codex_home_roots())
    claude = ",".join(str(p) for p in cli._get_claude_data_dirs())
    return str(core.APP_DIR), roots, claude


def _paths_match(request: BulkRequest) -> bool:
    try:
        data_dir, roots, claude = current_paths()
    except Exception:  # noqa: BLE001 — unresolvable paths are a mismatch
        return False
    return (os.path.realpath(data_dir) == os.path.realpath(request.data_dir)
            and roots == tuple(request.codex_roots)
            and claude == request.claude_dir)


def _own_write_bytes() -> int:
    try:
        import _lib_write_io
        if sys.platform == "darwin":
            return int(_lib_write_io.darwin_write_bytes())
        return int(_lib_write_io.linux_write_bytes())
    except Exception:  # noqa: BLE001 — telemetry never fails the pass
        return 0


class _ChildCancel:
    """SIGTERM or control EOF sets the flag; the watchdog kills the child's
    own process group ``WATCHDOG_GRACE_S`` later unless the pass ended."""

    def __init__(self, request: BulkRequest, *, grace_s: float) -> None:
        self.flag = threading.Event()
        self.done = threading.Event()
        self._grace_s = grace_s
        self._build = request.build

    def start(self) -> None:
        signal.signal(signal.SIGTERM, lambda *_a: self.flag.set())
        threading.Thread(target=self._read_control, daemon=True,
                         name="bulk-pass-control").start()
        threading.Thread(target=self._watchdog, daemon=True,
                         name="bulk-pass-watchdog").start()

    def _read_control(self) -> None:
        pacer = _pacer_module()
        while True:
            try:
                kind, payload = read_frame(0, build=self._build)
            except (ProtocolError, OSError):
                self.flag.set()
                return
            if kind == "pacing" and isinstance(payload, dict) and pacer:
                try:
                    pacer.apply_forwarded(payload)
                except Exception:  # noqa: BLE001 — pacing never fails a pass
                    pass

    def _watchdog(self) -> None:
        self.flag.wait()
        if self.done.wait(self._grace_s):
            return
        try:
            os.killpg(os.getpgrp(), signal.SIGKILL)
        except OSError:
            os._exit(137)


def _pacer_module():
    return sys.modules.get("_lib_cpu_pacer") or __import__("_lib_cpu_pacer")


def child_main(argv) -> int:
    """The ``_bulk-pass`` handler: 2 for an invalid channel or request,
    0 once a reply (a result or a typed failure) was written."""
    result_fd = _parse_result_fd(argv)
    if result_fd is None or not _is_pipe(0):
        print("cctally _bulk-pass: internal worker; requires its control "
              "and result pipes", file=sys.stderr)
        return 2
    try:
        kind, request = read_frame(0, build=None)
    except ProtocolError as exc:
        print(f"cctally _bulk-pass: invalid request ({exc})", file=sys.stderr)
        return 2
    if kind != "request" or not _valid_request(request):
        print("cctally _bulk-pass: invalid request", file=sys.stderr)
        return 2
    own_build = build_identity(BIN_DIR)
    cancel = _ChildCancel(request, grace_s=float(
        os.environ.get("CCTALLY_TEST_BULK_WATCHDOG_S") or WATCHDOG_GRACE_S))
    try:
        reply = _run_child(request, own_build, cancel)
    except BaseException as exc:  # noqa: BLE001 — every outcome is a reply
        reply = _failure_from(exc, [], origin="child")
    kind = "result" if isinstance(reply, BulkResult) else "failure"
    # Framed under the parent's identity: equal to this child's own unless
    # the reply is the `build_mismatch` refusal, which must stay readable.
    try:
        write_frame(result_fd, kind, reply, build=request.build)
    except ProtocolError as exc:
        write_frame(result_fd, "failure", BulkFailure(
            "ProtocolError", None, "reply", str(exc), None,
            list(getattr(reply, "effects", []) or [])), build=request.build)
    finally:
        cancel.done.set()
        os.close(result_fd)
    return 0


def _run_child(request: BulkRequest, own_build: str,
               cancel: _ChildCancel) -> "BulkResult | BulkFailure":
    if own_build != request.build:
        return BulkFailure("BuildMismatch", None, "handshake",
                           "the child's bin/ is not the parent's build",
                           "build_mismatch", [])
    if not _paths_match(request):
        return BulkFailure("PathMismatch", None, "paths",
                           "the child's resolved paths are not the request's",
                           "identity_mismatch", [])
    core = _core()
    owner_wait = (None if request.wait_policy == "unbounded"
                  else float(request.wait_policy))
    pacer = _pacer_module()
    with core.establish_authority("process", owner_wait_s=owner_wait), \
            core.operation_boundary("bulk-pass"):
        if request.quota_reconcile_armed:
            core.enable_quota_projection_reconciliation()
        core.disable_recovery()
        with _capture_scope() as effects:
            unregister = core.register_owner_attention(_capture_notify)
            cancel.start()
            pacer.set_cancel_check(cancel.flag.is_set)
            # Explicit checkpoints only: no automatic pacing in a child.
            pacer.install(lambda: False)
            if request.cpu_duty:
                pacer.PACER.target = float(request.cpu_duty)
            writes0 = _own_write_bytes()
            fence = StoreFence(request.identities, owner_wait_s=owner_wait)
            unit = None
            try:
                refusal = fence.acquire()
                if refusal is not None:
                    return BulkFailure("FenceRefusal", None, "fence",
                                       f"{refusal} before any open", refusal,
                                       list(effects))
                fn = _resolve_operation(request.operation)
                if fn is None:
                    return BulkFailure("Unregistered", None, "unregistered",
                                       f"{request.operation} is not "
                                       "registered", None, list(effects))
                # The same bounded region the dashboard opens around a
                # locked sync (#862 Task B), so the operation's locked
                # checkpoints pause, and honor the cancel flag, here too.
                with pacer.owner_unit(f"bulk-pass:{request.operation}") as unit, \
                        pacer.bounded(pacer.LOCKED_PAUSE_BUDGET_SECONDS):
                    result = fn(request, fence)
            except BaseException as exc:  # noqa: BLE001 — a typed failure
                # A `SystemExit` or `KeyboardInterrupt` inside the operation
                # is a typed failure too, with the effects it captured: the
                # child still ends right after its reply, and re-raising here
                # would leave `child_main` to reply with an empty effect list.
                return _failure_from(exc, effects)
            finally:
                fence.release()
                unregister()
                pacer.set_cancel_check(None)
            if not isinstance(result, BulkResult):
                return BulkFailure("BadResult", None, "operation",
                                   f"{type(result).__name__} is not a "
                                   "BulkResult", None, list(effects))
            result.effects = list(effects)
            result.write_bytes = max(0, _own_write_bytes() - writes0)
            result.pause_s = float(result.pause_s or 0.0) + (
                0.0 if unit is None else float(unit.paused))
            return result


# ── effect replay (parent) ──────────────────────────────────────────────

def replay_effects(effects) -> "list[tuple[str, object]]":
    """Replay a child's captured effects in emission order through this
    process's own requesters (after the child exited and released its
    slot), so the startup deferral and admission apply as to any request.
    Returns ``(kind, outcome)`` per effect; a requester that raises reports
    its exception and the replay continues (the debt is durable)."""
    outcomes = []
    for effect in effects or ():
        try:
            outcome = _replay_one(effect)
        except Exception as exc:  # noqa: BLE001 — durable debt re-derives
            outcome = exc
        outcomes.append((effect.kind, outcome))
    return outcomes


def _replay_one(effect: Effect):
    kind, payload = effect.kind, dict(effect.payload or {})
    if kind == "notify_owner":
        _core().notify_owner(payload["store"], payload["readiness"])
        return "notified"
    role = kind[len("launch:"):] if kind.startswith("launch:") else None
    cache = sys.modules.get("_cctally_cache")
    if role == "replay-drain":
        return cache._defer_codex_replay_drain(short=bool(payload.get("short")))
    if role == "prune-drain":
        if payload.get("inOrder"):
            return cache.request_codex_prune_drain_in_order()
        return cache._request_codex_drain_worker(cache.CODEX_PRUNE_DRAIN_COMMAND)
    if role == "inventory-bootstrap":
        return cache.request_codex_inventory_bootstrap()
    if role == "quota-verify":
        quota = sys.modules.get("_cctally_quota") or __import__("_cctally_quota")
        return quota._defer_codex_quota_verification()
    if role == "quota-index-rebuild":
        journal = sys.modules.get("_cctally_journal") or __import__(
            "_cctally_journal")
        return journal.request_quota_index_rebuild()
    if role == "stats-epoch-rebuild":
        store = sys.modules.get("_cctally_store") or __import__("_cctally_store")
        return store.defer_stats_epoch_rebuild()
    if role == "stats-corruption-heal":
        store = sys.modules.get("_cctally_store") or __import__("_cctally_store")
        return store.replay_captured_stats_heal(payload)
    if role == "artifact-retention":
        retention = sys.modules.get("_cctally_retention") or __import__(
            "_cctally_retention")
        return retention.defer_artifact_retention(
            payload.get("mode") or retention.RETENTION_MODE_NEW_PLAN)
    raise ValueError(f"unknown effect {kind!r}")


# ── the parent ──────────────────────────────────────────────────────────

class _Child:
    """One launched child: its handle, reap state and pacing publisher."""

    def __init__(self, proc: subprocess.Popen, ctrl_w: int, build: str,
                 operation: str) -> None:
        self.proc = proc
        self.pid = proc.pid
        self.ctrl_w = ctrl_w
        self.build = build
        self.operation = operation
        self.lock = threading.Lock()
        self.status: "int | None" = None
        self.rusage = None
        self.reaped = threading.Event()
        self.cancelled = False
        self.pending_state: "dict | None" = None
        self.cond = threading.Condition()
        self.spawned_at = time.time()
        self.spawned_mono_ns = time.monotonic_ns()
        #: The thread waiting for this child (its booking stands for the
        #: child's burst, so the forwarded reading leaves it out).
        self.waiter = threading.get_ident()

    def poll(self, *, block: bool = False) -> bool:
        """Reap through ``wait4`` when the child has exited; True once
        reaped."""
        with self.lock:
            if self.reaped.is_set():
                return True
            try:
                pid, status, usage = os.wait4(self.pid,
                                              0 if block else os.WNOHANG)
            except ChildProcessError:
                self.status = self.status if self.status is not None else -1
                self.reaped.set()
                return True
            if pid != self.pid:
                return False
            self.status = os.waitstatus_to_exitcode(status)
            self.rusage = usage
            self.proc.returncode = self.status
            self.reaped.set()
            return True

    def wait_reaped(self, timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        while True:
            if self.poll():
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.02)

    def group_empty(self) -> bool:
        try:
            os.killpg(self.pid, 0)
        except ProcessLookupError:
            return True
        except PermissionError:
            return False
        except OSError as exc:
            return exc.errno == errno.ESRCH
        return False

    def kill_group(self, sig: int) -> None:
        try:
            os.killpg(self.pid, sig)
        except OSError:
            pass

    def terminate(self) -> None:
        """SIGTERM to the child, a bounded wait, SIGTERM to the group,
        SIGKILL to the group, reap."""
        self.cancelled = True
        if not self.poll():
            try:
                os.kill(self.pid, signal.SIGTERM)
            except OSError:
                pass
            if not self.wait_reaped(TERM_WAIT_S):
                self.kill_group(signal.SIGTERM)
                if not self.wait_reaped(TERM_WAIT_S):
                    self.kill_group(signal.SIGKILL)
                    self.poll(block=True)
        if not self.group_empty():
            self.kill_group(signal.SIGKILL)


def maxrss_bytes(ru_maxrss) -> int:
    """``ru_maxrss`` in bytes: macOS reports bytes, Linux kibibytes. The one
    normalization the parent's lifecycle record and a child's slice budget
    (#1157 spec §3.8 rule 3) both use."""
    return int(ru_maxrss) * (1 if sys.platform == "darwin" else 1024)


class BulkCoordinator:
    """Runs bulk passes in `_bulk-pass` children (see the module docstring).

    ``pacer`` (default: the process's) is the arbiter whose state is
    forwarded to a live child; ``launcher`` replaces ``subprocess.Popen``
    (tests)."""

    def __init__(self, *, admission, build: str, bin_dir,
                 pacer=None, launcher=None) -> None:
        self._admission = admission
        self._build = build
        self._bin_dir = pathlib.Path(bin_dir)
        self._pacer = pacer
        self._launcher = launcher or subprocess.Popen
        self._lock = threading.Lock()
        self._children: "list[_Child]" = []
        self._closing = threading.Event()
        #: Bumped by `cancel_all`: a run queued under an older generation is
        #: refused when admitted.
        self._cancel_gen = 0
        #: Admitted runs between their launch check and their child's
        #: registration. `cancel_all` (and so the shutdown fence) waits for
        #: them, bounded, so a child launched under a fence is never missed.
        self._launching = 0
        self._launched = threading.Condition(self._lock)
        self._latest_pacing: "dict | None" = None
        self._lifecycle: "list[dict]" = []

    # ── public ──────────────────────────────────────────────────────────

    @property
    def build(self) -> str:
        """The build identity computed at boot, which every request carries."""
        return self._build

    def run(self, request: BulkRequest, *, on_cancel=None) -> BulkResult:
        if self._closing.is_set():
            raise BulkChildFailed(BulkFailure(
                "Shutdown", None, "shutdown", "the coordinator is shut down",
                None, []), possibly_changed=False)
        queued_at = time.monotonic()
        generation = self._cancel_gen
        import _lib_child_admission as ca
        try:
            reservation = self._admission.reserve("bulk-pass",
                                                  cancel=self._closing)
        except ca.AdmissionClosed as exc:
            if on_cancel is not None:
                on_cancel()
            raise BulkChildFailed(BulkFailure(
                "AdmissionClosed", None, "cancelled", str(exc), None, []),
                possibly_changed=False) from exc
        queue_wait = max(0.0, time.monotonic() - queued_at)
        try:
            return self._run_admitted(request, reservation, queue_wait,
                                      on_cancel, generation)
        finally:
            reservation.release()

    def publish_pacing(self, state: dict) -> None:
        """Forward the arbiter's state to every live child. Never blocks:
        each child's publisher keeps only the latest state."""
        with self._lock:
            self._latest_pacing = dict(state)
            children = list(self._children)
        for child in children:
            with child.cond:
                child.pending_state = dict(state)
                child.cond.notify_all()

    def cancel_all(self) -> None:
        """Refuse every run queued now when it is admitted, and terminate
        every live child (SIGTERM, group SIGTERM, group SIGKILL, reap)."""
        with self._lock:
            self._cancel_gen += 1
            # A run past its launch check registers its child under this
            # lock; wait for it so the snapshot below includes that child.
            # A launch that outlasts the wait ends its own child at
            # registration (`_run_admitted`).
            self._launched.wait_for(lambda: self._launching == 0,
                                    TERM_WAIT_S)
            children = list(self._children)
        threads = [threading.Thread(target=child.terminate, daemon=True)
                   for child in children]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

    def shutdown_fence(self, timeout_s: float) -> None:
        """Before teardown or a re-exec: admit no more, end every live child
        and wait for its reap, at most ``timeout_s``."""
        self._closing.set()
        deadline = time.monotonic() + max(0.0, float(timeout_s))
        canceller = threading.Thread(target=self.cancel_all, daemon=True)
        canceller.start()
        canceller.join(max(0.0, deadline - time.monotonic()))
        with self._lock:
            children = list(self._children)
        for child in children:
            remaining = max(0.0, deadline - time.monotonic())
            if not child.wait_reaped(remaining):
                child.kill_group(signal.SIGKILL)
                child.poll(block=True)

    def reopen(self) -> None:
        """Admit runs again after a fence whose re-exec failed."""
        self._closing.clear()

    def lifecycle(self) -> "list[dict]":
        with self._lock:
            return [dict(row) for row in self._lifecycle]

    # ── the run ─────────────────────────────────────────────────────────

    def _identities_hold(self, request: BulkRequest) -> bool:
        for ident in request.identities:
            if (ident.st_dev, ident.st_ino) == (0, 0):
                continue  # absent at admission: the pass may create it
            if stat_identity(ident.store) != ident:
                return False
        return True

    def _env(self, request: BulkRequest) -> dict:
        env = dict(os.environ)
        env["CCTALLY_DATA_DIR"] = request.data_dir
        if request.codex_roots:
            env["CODEX_HOME"] = ",".join(request.codex_roots)
        if request.claude_dir:
            env["CLAUDE_CONFIG_DIR"] = request.claude_dir
        return env

    def _launch(self, request: BulkRequest):
        ctrl_r, ctrl_w = os.pipe()
        res_r, res_w = os.pipe()
        argv = [sys.executable, str(self._bin_dir / "cctally"), COMMAND,
                "--result-fd", str(res_w)]
        kwargs = dict(stdin=ctrl_r, stdout=subprocess.DEVNULL,
                      pass_fds=(res_w,), close_fds=True,
                      env=self._env(request))
        if sys.version_info >= (3, 11):
            kwargs["process_group"] = 0
        else:  # pragma: no cover — the supported floor has process_group
            kwargs["preexec_fn"] = lambda: os.setpgid(0, 0)
        try:
            proc = self._launcher(argv, **kwargs)
        except BaseException:
            for fd in (ctrl_r, ctrl_w, res_r, res_w):
                os.close(fd)
            raise
        os.close(ctrl_r)
        os.close(res_w)
        return proc, ctrl_w, res_r

    def _run_admitted(self, request, reservation, queue_wait, on_cancel,
                      generation):
        # The launch check and the child's registration bracket the launch
        # under `_launching`, so a cancellation or fence in between waits
        # for the child instead of returning before it exists.
        with self._lock:
            cancelled = (generation != self._cancel_gen
                         or self._closing.is_set())
            if not cancelled:
                self._launching += 1
        if cancelled:
            if on_cancel is not None:
                on_cancel()
            raise BulkChildFailed(BulkFailure(
                "Cancelled", None, "cancelled", "cancelled before launch",
                None, []), possibly_changed=False)
        child = None
        latest = None
        stale = False
        try:
            if not self._identities_hold(request):
                raise BulkChildFailed(BulkFailure(
                    "IdentityChanged", None, "admission",
                    "a dependency was replaced while the request was queued",
                    "identity_mismatch", []), possibly_changed=False)
            try:
                proc, ctrl_w, res_r = self._launch(request)
            except Exception as exc:  # noqa: BLE001 — nothing ran
                raise BulkChildFailed(BulkFailure(
                    type(exc).__name__, None, "spawn", str(exc), None, []),
                    possibly_changed=False) from exc
            child = _Child(proc, ctrl_w, self._build, request.operation)
            reservation.attach(child.pid, watch=False)
        finally:
            with self._lock:
                self._launching -= 1
                if child is not None:
                    self._children.append(child)
                    latest = self._latest_pacing
                    stale = (generation != self._cancel_gen
                             or self._closing.is_set())
                self._launched.notify_all()
        if stale:
            # Cancelled while launching: the canceller ends a child it saw
            # registered, and one that outlasted its bounded wait ends
            # here. It never receives its request, so nothing ran.
            child.terminate()
        if latest is not None:
            child.pending_state = dict(latest)
        publisher = None
        reply = None
        malformed = None
        try:
            try:
                if not stale:
                    write_frame(ctrl_w, "request", request,
                                build=self._build)
            except (BrokenPipeError, OSError):
                pass  # the child died; its missing reply says so below
            try:
                os.set_blocking(ctrl_w, False)
            except OSError:
                pass
            publisher = threading.Thread(
                target=self._publish_loop, args=(child,), daemon=True,
                name=f"bulk-pass-pacing-{child.pid}")
            publisher.start()
            data, malformed = self._read_reply(child, res_r)
            if malformed is None and data:
                try:
                    reply = decode_frame(data, build=self._build)
                except ProtocolError as exc:
                    malformed = str(exc)
            if malformed is not None:
                child.terminate()
            if not child.wait_reaped(REAP_WAIT_S):
                child.terminate()
            child.poll(block=True)
            if not child.group_empty():
                malformed = malformed or "process group not empty"
                child.kill_group(signal.SIGKILL)
                self._wait_group_gone(child)
        finally:
            with child.cond:
                child.cond.notify_all()
            try:
                os.close(res_r)
            except OSError:
                pass
            try:
                os.close(ctrl_w)
            except OSError:
                pass
            if publisher is not None:
                publisher.join(1.0)
            with self._lock:
                if child in self._children:
                    self._children.remove(child)
            usage = child.rusage
            maxrss = None if usage is None else maxrss_bytes(usage.ru_maxrss)
            reservation.note_reaped(child.status, maxrss)
        return self._settle(request, child, reply, malformed, queue_wait,
                            maxrss, on_cancel, request_sent=not stale)

    def _wait_group_gone(self, child: _Child) -> None:
        deadline = time.monotonic() + TERM_WAIT_S
        while not child.group_empty() and time.monotonic() < deadline:
            time.sleep(0.02)

    def _read_reply(self, child: _Child, res_r: int):
        """The result pipe to EOF, concurrently with the child's work."""
        chunks = []
        size = 0
        limit = _HEADER.size + MAX_FRAME_BYTES
        exited_at = None
        while True:
            ready, _w, _x = select.select([res_r], [], [], 0.25)
            if ready:
                try:
                    chunk = os.read(res_r, 1 << 20)
                except InterruptedError:
                    continue
                if not chunk:
                    return b"".join(chunks), None
                size += len(chunk)
                if size > limit:
                    return b"", "reply exceeds the frame cap"
                chunks.append(chunk)
                continue
            if child.poll():
                if exited_at is None:
                    exited_at = time.monotonic()
                elif time.monotonic() - exited_at > EOF_AFTER_EXIT_S:
                    child.kill_group(signal.SIGKILL)
                    return b"".join(chunks), "result pipe held open"

    def _publish_loop(self, child: _Child) -> None:
        """Forward the arbiter's state while the child lives: non-blocking
        writes of the latest state, a partly written frame finished first,
        superseded states coalesced; never under the arbiter lock."""
        frame = b""
        last = None
        while not child.reaped.is_set():
            if self._pacer is not None:
                try:
                    snap = self._pacer_snapshot(child.waiter)
                except Exception:  # noqa: BLE001 — pacing never fails a pass
                    snap = None
                if snap is not None and snap != last:
                    last = snap
                    with child.cond:
                        child.pending_state = snap
            with child.cond:
                if not frame and child.pending_state is not None:
                    state, child.pending_state = child.pending_state, None
                else:
                    state = None
                if not frame and state is None:
                    child.cond.wait(PACING_POLL_S)
                    continue
            if not frame:
                try:
                    frame = encode_frame("pacing", state, build=child.build)
                except ProtocolError:
                    continue
            try:
                written = os.write(child.ctrl_w, frame)
                frame = frame[written:]
            except BlockingIOError:
                try:
                    select.select([], [child.ctrl_w], [], PACING_POLL_S)
                except (OSError, ValueError):
                    return
            except OSError:
                return

    def _pacer_snapshot(self, waiter: "int | None") -> "dict | None":
        return self._pacer.arbiter_snapshot(exclude_thread=waiter)

    def _settle(self, request, child, reply, malformed, queue_wait, maxrss,
                on_cancel, *, request_sent: bool = True) -> BulkResult:
        usage = child.rusage
        cpu = 0.0 if usage is None else float(usage.ru_utime + usage.ru_stime)
        outcome = "ok"
        failure = None
        possibly_changed = True
        result = None
        if malformed is not None:
            outcome = f"malformed: {malformed}"
            failure = BulkFailure("ProtocolError", None, "reply", malformed,
                                  None, [])
        elif reply is None:
            outcome = "no reply"
            # A child cancelled during its launch never received its request
            # (`_run_admitted`), so nothing ran.
            possibly_changed = request_sent
        else:
            kind, payload = reply
            if kind == "result" and isinstance(payload, BulkResult):
                result = payload
            elif kind == "failure" and isinstance(payload, BulkFailure):
                failure = payload
                outcome = f"failure: {payload.refusal or payload.exc_class}"
                possibly_changed = payload.refusal is None
            else:
                outcome = "malformed: unexpected reply"
                failure = BulkFailure("ProtocolError", None, "reply",
                                      f"unexpected {kind} reply", None, [])
        if result is not None and child.status != 0:
            outcome = f"exit {child.status}"
            failure = BulkFailure("ChildExit", None, "exit",
                                  f"exit status {child.status}", None,
                                  list(result.effects))
            result = None
        if result is not None and not self._identities_hold(request):
            outcome = "identity changed before certification"
            failure = BulkFailure("IdentityChanged", None, "post-reply",
                                  "a dependency was replaced during the pass",
                                  "identity_mismatch", list(result.effects))
            result = None
        # #1157 spec §3.8 rule 8: a sliced pass that stopped always committed
        # a batch or unit first, so a stopped reply with an empty witness is
        # a typed failure (handled as any failure, never relaunched in a
        # loop); a pass that did not stop is never refused for its witness.
        slice_info = (None if result is None
                      else (result.counters or {}).get("slice"))
        if (isinstance(slice_info, dict) and slice_info.get("stopped")
                and not (int(slice_info.get("committedBatches") or 0)
                         + int(slice_info.get("committedUnits") or 0))):
            outcome = "failure: EmptySliceWitness"
            failure = BulkFailure("EmptySliceWitness", None, "post-reply",
                                  "a stopped slice committed no batch or unit",
                                  None, list(result.effects))
            result = None
        if child.cancelled and result is None:
            outcome = "cancelled"
            if on_cancel is not None:
                on_cancel()
        pause = queue_wait + (result.pause_s if result is not None else 0.0)
        self._record(request, child, maxrss, cpu, queue_wait, outcome,
                     0 if result is None else result.write_bytes,
                     slice_info=slice_info)
        _feed_pacer(self._pacer, cpu, pause, request.operation)
        if result is None:
            raise BulkChildFailed(failure, possibly_changed=possibly_changed)
        result.pause_s = pause
        # #1157 §3.4: the pass's actual CPU (the child's user + system time
        # from `wait4`), for the waiting thread's cost learning.
        result.cpu_s = cpu
        return result

    def _record(self, request, child, maxrss, cpu, queue_wait, outcome,
                write_bytes, *, slice_info=None) -> None:
        row = {
            "role": "bulk-pass", "operation": request.operation,
            "pid": child.pid, "spawnedAt": child.spawned_at,
            "exitedAt": time.time(), "returnCode": child.status,
            "peakRssBytes": maxrss, "cpuS": round(cpu, 4),
            "queueWaitS": round(queue_wait, 4), "outcome": outcome,
            # The predicate's reason (`dispatch` passes it; spec §5).
            "reason": request.args.get("bulk_reason"),
        }
        if isinstance(slice_info, dict):
            # #1157 spec §3.8 rules 3 and 8: the slice's stop, decoded
            # bytes, own peak RSS and committed-work witness.
            row["slice"] = dict(slice_info)
        with self._lock:
            self._lifecycle.append(row)
            del self._lifecycle[:-64]
        try:
            import _lib_process_memory
            _lib_process_memory.record_child(
                f"bulkPass:{request.operation}", child.pid,
                spawned_mono_ns=child.spawned_mono_ns,
                exited_mono_ns=time.monotonic_ns(),
                return_code=child.status, peak_rss_bytes=maxrss)
        except Exception:  # noqa: BLE001 — diagnostics never fail a pass
            pass
        try:
            import _lib_write_io
            _lib_write_io.record_child_writes(
                f"bulk-pass:{request.operation}", child.pid, write_bytes)
        except Exception:  # noqa: BLE001
            pass


def _feed_pacer(pacer, cpu_s: float, pause_s: float, op: str) -> None:
    """The child's actual CPU reconciles the waiting thread's booking and
    sizes the next one; queue wait and the child's pauses count as paused
    for the duty floor."""
    try:
        pacer = pacer if pacer is not None else _pacer_module().PACER
        pacer.reconcile_external(cpu_s, "bulk-pass", op)
        pacer.note_external_pause(pause_s)
    except Exception:  # noqa: BLE001 — pacing never fails a pass
        pass


# ── request construction (parent) ───────────────────────────────────────

def make_request(operation: str, args: dict, *, budget: str, stores,
                 build: str, cpu_duty: "float | None" = None,
                 trace_armed: bool = False) -> BulkRequest:
    """A request for ``operation`` from this thread's state: its resolved
    paths, its authority's wait policy, the process's quota-projection
    policy, and the identities of ``stores`` (the written store first)."""
    core = _core()
    data_dir, roots, claude = current_paths()
    authority = core.current_authority()
    wait = getattr(authority, "owner_wait_s", None)
    pacer = _pacer_module()
    return BulkRequest(
        operation=operation, args=dict(args), data_dir=data_dir,
        codex_roots=roots, claude_dir=claude,
        wait_policy="unbounded" if wait is None else repr(float(wait)),
        quota_reconcile_armed=bool(core.QUOTA_PROJECTION_RECONCILE_ENABLED),
        cpu_duty=float(cpu_duty if cpu_duty is not None
                       else pacer.PACER.target),
        trace_armed=bool(trace_armed),
        identities=store_identities(stores), build=build, budget=budget)


_COORDINATOR: "BulkCoordinator | None" = None


def install_coordinator(coordinator: "BulkCoordinator | None") -> None:
    """The dashboard's coordinator, reached by the shutdown fences."""
    global _COORDINATOR
    _COORDINATOR = coordinator


def coordinator() -> "BulkCoordinator | None":
    return _COORDINATOR


def shutdown_fence(timeout_s: float = 2 * TERM_WAIT_S + 5.0) -> None:
    """The process's fence before teardown or a re-exec (a no-op when no
    coordinator is installed)."""
    coord = _COORDINATOR
    if coord is not None:
        coord.shutdown_fence(timeout_s)


def reopen_after_fence() -> None:
    """Undo `shutdown_fence` after a re-exec that failed."""
    coord = _COORDINATOR
    if coord is not None:
        coord.reopen()
