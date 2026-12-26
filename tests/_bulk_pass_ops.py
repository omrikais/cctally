"""Test-only `_bulk-pass` operations (#1157).

Loaded inside a real `_bulk-pass` child through the test-only
``CCTALLY_TEST_BULK_OPERATIONS`` seam, which substitutes the callable behind
the allowlisted name ``codex-accounting``. ``request.args["mode"]`` picks the
behavior; each mode is the smallest operation that exercises one process
property of the child (reply size, a lost reply after a committed prefix, a
lock held across parent loss, a grandchild in the child's group, an escaped
detached spawn, a store replaced mid-pass, measurable CPU, a ``SystemExit``
after a captured effect). The ``real-*`` modes run a registered production
operation (``args["real"]``) with the child's cancel flag already set, or
with the pacer armed behind a forwarded arbiter state, so the production
checkpoints themselves are exercised.
"""
from __future__ import annotations

import fcntl
import os
import pathlib
import signal
import sqlite3
import subprocess
import sys
import time

import _lib_bulk_pass as bp
import _lib_cpu_pacer


def _rows(args) -> int:
    """Insert ten rows and advance a cursor, committing after each half; a
    first attempt with ``lose`` exits after the first commit without a
    reply (a lost reply after a committed prefix)."""
    conn = sqlite3.connect(args["db"])
    conn.execute("CREATE TABLE IF NOT EXISTS t (id INTEGER PRIMARY KEY, v)")
    conn.execute("CREATE TABLE IF NOT EXISTS cursor (k PRIMARY KEY, pos)")
    conn.commit()
    start = (conn.execute("SELECT pos FROM cursor WHERE k='walk'").fetchone()
             or (0,))[0]
    changes = 0
    for low in range(start, 10, 5):
        with conn:
            for i in range(low, low + 5):
                conn.execute("INSERT OR IGNORE INTO t VALUES (?, ?)",
                             (i, f"row{i}"))
            conn.execute("INSERT OR REPLACE INTO cursor VALUES ('walk', ?)",
                         (low + 5,))
        changes = conn.total_changes
        marker = args.get("lose")
        if marker and not pathlib.Path(marker).exists():
            pathlib.Path(marker).write_text("lost")
            os._exit(0)
    conn.close()
    return changes


def _publish(path: str, text: str) -> None:
    """Make `path` appear with all of `text` at once.

    The tests poll for the file's existence and then read it, so a plain
    `write_text`, which creates the file before it writes, can be read empty
    (`int('')`, or "expected 2, got 0") on a loaded host.
    """
    tmp = f"{path}.tmp"
    pathlib.Path(tmp).write_text(text)
    os.replace(tmp, path)


def _ready(args) -> None:
    ready = args.get("ready")
    if ready:
        _publish(ready, str(os.getpid()))


def _wait(predicate, what: str, timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise TimeoutError(what)
        time.sleep(0.01)


def _real(request, fence):
    """Run the production operation ``args["real"]`` in this child."""
    import _lib_bulk_operations  # noqa: F401 — registers the operations
    args = request.args
    real = bp._REGISTRY[args["real"]]
    if args["mode"] == "real-cancel":
        # The dashboard cancelling: SIGTERM sets the child's cancel flag.
        os.kill(os.getpid(), signal.SIGTERM)
        _wait(lambda: _lib_cpu_pacer._CANCEL_CHECK(), "the cancel flag")
        return real(request, fence)
    # real-paced: arm the pacer as a production child is, then wait for the
    # parent's forwarded arbiter state to reach the control reader.
    _lib_cpu_pacer.install(lambda: False, under_test=True)
    _ready(args)
    _wait(lambda: _lib_cpu_pacer.PACER._forwarded, "a forwarded frame")
    counted = {"lockedCalls": 0, "lockedSlept": 0.0}
    original = _lib_cpu_pacer.locked_checkpoint

    def locked_checkpoint(conn):
        slept = original(conn)
        counted["lockedCalls"] += 1
        counted["lockedSlept"] += slept
        return slept
    _lib_cpu_pacer.locked_checkpoint = locked_checkpoint
    try:
        result = real(request, fence)
    finally:
        _lib_cpu_pacer.locked_checkpoint = original
    result.counters = dict(result.counters or {}, **counted)
    return result


#: #1196: names the failure the production Codex accounting walk meets in a
#: dashboard tick's child, whose request carries no ``mode`` of its own.
WALK_FAILURE_ENV = "CCTALLY_TEST_BULK_WALK_FAILURE"


def _failing_walk(request, fence):
    """#1196: the production Codex accounting walk, one file per batch, whose
    ``<kind>:<n>`` failure (``WALK_FAILURE_ENV``) fails the n-th batch write:
    ``busy`` with a busy-coded SQLite error (the parent re-raises it),
    ``runtime`` with a non-SQLite error (the parent gets a failed ``Routed``),
    ``split`` with a lost split transaction (the walk returns its statistics
    with ``walk_aborted``, which the reply carries to the parent)."""
    import _lib_bulk_operations  # noqa: F401 — registers the operations
    import _cctally_cache as cache
    kind, _, nth = os.environ[WALK_FAILURE_ENV].partition(":")
    real_batch = cache._write_codex_file_batch
    calls = []

    def failing_batch(*args, **kwargs):
        calls.append(None)
        if len(calls) == int(nth or 2):
            if kind == "busy":
                busy = sqlite3.OperationalError("database is locked")
                busy.sqlite_errorcode = sqlite3.SQLITE_BUSY
                raise busy
            if kind == "split":
                # The walk aborts and returns normally (`walk_aborted`).
                raise cache._CodexSplitTransactionLost(
                    "an injected lost split transaction")
            raise RuntimeError("an injected Codex walk failure")
        return real_batch(*args, **kwargs)

    cache.CODEX_ACCOUNTING_BATCH_FILES = 1
    cache._write_codex_file_batch = failing_batch
    return bp._REGISTRY["codex-accounting"](request, fence)


def operation(request, fence):
    args = request.args
    if "mode" not in args and os.environ.get(WALK_FAILURE_ENV):
        return _failing_walk(request, fence)
    mode = args["mode"]
    if mode.startswith("real-"):
        return _real(request, fence)
    fence.opened()
    if mode == "echo":
        return bp.BulkResult(total_changes=int(args.get("n", 0)),
                             counters={"echo": args.get("n")})
    if mode == "contended":
        return bp.BulkResult(counters={"outcome": "lock_contended"})
    if mode == "burn":
        started = time.process_time()
        while time.process_time() - started < float(args.get("cpu_s", 0.3)):
            sum(i * i for i in range(10_000))
        return bp.BulkResult()
    if mode == "exit":
        core = sys.modules["_cctally_core"]
        core.notify_owner("cache", core.Readiness(
            "cache", True, None, frozenset({"exit-test"})))
        raise SystemExit(3)
    if mode == "big":
        return bp.BulkResult(spans=[{"blob": "x" * (2 * 1024 * 1024)}])
    if mode == "rows":
        return bp.BulkResult(total_changes=_rows(args))
    if mode == "slice":
        # A sliced conversation pass's reply, with the stop flag and the
        # committed-work witness the test chose (#1157 spec §3.8 rule 8).
        return bp.BulkResult(counters={"slice": {
            "stopped": bool(args.get("stopped")),
            "committedBatches": int(args.get("batches", 0)),
            "committedUnits": 0, "cursorRows": int(args.get("batches", 0)),
            "fenceCleared": False,
            "debtSettled": bool(args.get("settled"))}})
    if mode == "lock":
        fh = open(args["lock"], "a+")
        fcntl.flock(fh, fcntl.LOCK_EX)
        _ready(args)
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            _lib_cpu_pacer.pace()  # the cancel flag is consulted here
            time.sleep(0.05)
        return bp.BulkResult()
    if mode == "grandchild":
        helper = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(120)"])
        _publish(args["pids"], f"{os.getpid()} {helper.pid}")
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            time.sleep(0.1)  # never a checkpoint: only the watchdog ends it
        return bp.BulkResult()
    if mode == "spawn":
        sys.modules["_cctally_update"]._spawn_detached("_update-check")
        return bp.BulkResult()
    if mode == "replace":
        import _cctally_core
        target = pathlib.Path(_cctally_core.CACHE_DB_PATH)
        fresh = target.with_name("cache.db.replacement")
        fresh.write_bytes(target.read_bytes())
        os.replace(fresh, target)
        return bp.BulkResult(total_changes=1)
    raise ValueError(mode)


OPERATIONS = {"codex-accounting": operation}
