"""Process memory measurement hooks for the dashboard (#862 §5.11).

Two facts a sampler outside the process cannot reconstruct:

* the dashboard's own allocation high-water, ``proc_pid_rusage``'s
  ``ri_lifetime_max_phys_footprint`` (a true high-water mark that includes
  transients between samples), beside the current ``ri_phys_footprint``;
* a child-lifecycle log: each product child's spawn and exit instants (the
  process monotonic clock), return code and peak RSS read from ``wait4`` at
  reap, so a child that lives between two tree-RSS samples is still on the
  record.

Both are reported beside the concurrent process-tree RSS series, never
substituted for it. Darwin only for the footprint (``None`` elsewhere); the
lifecycle log is platform-neutral (``wait4`` reports ``ru_maxrss`` in bytes on
Darwin and KiB on Linux, normalized to bytes).
"""
from __future__ import annotations

import collections
import os
import subprocess
import sys
import threading
import time

_RUSAGE_INFO_V4 = 4
_V4_FIELDS = (
    # rusage_info_v2
    "ri_user_time", "ri_system_time", "ri_pkg_idle_wkups",
    "ri_interrupt_wkups", "ri_pageins", "ri_wired_size", "ri_resident_size",
    "ri_phys_footprint", "ri_proc_start_abstime", "ri_proc_exit_abstime",
    "ri_child_user_time", "ri_child_system_time", "ri_child_pkg_idle_wkups",
    "ri_child_interrupt_wkups", "ri_child_pageins",
    "ri_child_elapsed_abstime", "ri_diskio_bytesread",
    "ri_diskio_byteswritten",
    # rusage_info_v3
    "ri_cpu_time_qos_default", "ri_cpu_time_qos_maintenance",
    "ri_cpu_time_qos_background", "ri_cpu_time_qos_utility",
    "ri_cpu_time_qos_legacy", "ri_cpu_time_qos_user_initiated",
    "ri_cpu_time_qos_user_interactive", "ri_billed_system_time",
    "ri_serviced_system_time",
    # rusage_info_v4
    "ri_logical_writes", "ri_lifetime_max_phys_footprint", "ri_instructions",
    "ri_cycles", "ri_billed_energy", "ri_serviced_energy",
    "ri_interval_max_phys_footprint", "ri_runnable_time",
)
_READER = None
_READER_LOCK = threading.Lock()


def _reader():
    """ctypes is imported lazily, once."""
    global _READER
    with _READER_LOCK:
        if _READER is None:
            import ctypes

            class RusageInfoV4(ctypes.Structure):
                _fields_ = [("ri_uuid", ctypes.c_uint8 * 16)] + [
                    (name, ctypes.c_uint64) for name in _V4_FIELDS]

            lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
            fn = lib.proc_pid_rusage
            fn.argtypes = (ctypes.c_int, ctypes.c_int, ctypes.c_void_p)
            fn.restype = ctypes.c_int
            _READER = (ctypes, RusageInfoV4, fn)
        return _READER


def allocation_high_water(pid: "int | None" = None) -> "dict | None":
    """``{"physFootprintBytes", "lifetimeMaxPhysFootprintBytes",
    "sampledMonoNs"}`` for ``pid`` (default this process), or ``None`` off
    Darwin or when the read fails."""
    if sys.platform != "darwin":
        return None
    try:
        ctypes, info_type, fn = _reader()
        info = info_type()
        target = os.getpid() if pid is None else int(pid)
        if fn(target, _RUSAGE_INFO_V4, ctypes.byref(info)) != 0:
            return None
    except (OSError, AttributeError):
        return None
    return {"physFootprintBytes": int(info.ri_phys_footprint),
            "lifetimeMaxPhysFootprintBytes": int(
                info.ri_lifetime_max_phys_footprint),
            "sampledMonoNs": time.monotonic_ns()}


#: The lifecycle log keeps the most recent children only.
CHILD_LOG_CAPACITY = 32
_CHILDREN: "collections.deque[dict]" = collections.deque(
    maxlen=CHILD_LOG_CAPACITY)
_CHILDREN_LOCK = threading.Lock()
_MAXRSS_UNIT = 1 if sys.platform == "darwin" else 1024


def child_lifecycle() -> "list[dict]":
    with _CHILDREN_LOCK:
        return [dict(row) for row in _CHILDREN]


def reset_child_lifecycle() -> None:
    with _CHILDREN_LOCK:
        _CHILDREN.clear()


def _try_wait_through_wait4(self, wait_flags):  # CPython's POSIX reap hook
    try:
        pid, status, usage = os.wait4(self.pid, wait_flags)
    except ChildProcessError:
        return (self.pid, 0)
    if pid == self.pid:
        self.reaped_rusage = usage
    return (pid, status)


_REAPING_CLASSES: "dict[type, type]" = {}


def _reaping_popen(base):
    """A subclass of ``base`` (the ``subprocess.Popen`` in force at the call)
    whose blocking reap goes through ``wait4``, keeping the child's resource
    usage (its peak RSS) that ``waitpid`` discards. Built at the call, never
    at import, so a ``Popen`` a caller has replaced is still the one launched;
    a replacement that is not a class is called as it is, unmeasured."""
    if not isinstance(base, type):
        return base
    cls = _REAPING_CLASSES.get(base)
    if cls is None:
        cls = type("_ReapingPopen", (base,), {
            "reaped_rusage": None, "_try_wait": _try_wait_through_wait4})
        _REAPING_CLASSES[base] = cls
    return cls


def run_child(kind: str, argv, *, input=None, timeout=None, **kwargs):
    """``subprocess.run(argv, input=..., capture_output=True, timeout=...)``
    whose child is entered in the lifecycle log at reap, whatever the
    outcome. ``TimeoutExpired`` kills and reaps the child, as ``run`` does."""
    kwargs.setdefault("stdout", subprocess.PIPE)
    kwargs.setdefault("stderr", subprocess.PIPE)
    if input is not None:
        kwargs.setdefault("stdin", subprocess.PIPE)
    if kwargs.get("start_new_session") or kwargs.get("process_group") is not None:
        # #1157 §3.3: inside a `_bulk-pass` child a descendant must stay in
        # the child's process group, which its cancellation kills.
        import _lib_bulk_pass
        _lib_bulk_pass.assert_spawn_allowed(f"run_child:{kind}")
    spawned = time.monotonic_ns()
    started_at = time.time()
    proc = _reaping_popen(subprocess.Popen)(argv, **kwargs)
    try:
        try:
            stdout, stderr = proc.communicate(input, timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
            raise
        except BaseException:
            proc.kill()
            proc.wait()
            raise
    finally:
        usage = getattr(proc, "reaped_rusage", None)
        peak = None if usage is None else int(usage.ru_maxrss) * _MAXRSS_UNIT
        record_child(kind, proc.pid, spawned_mono_ns=spawned,
                     exited_mono_ns=time.monotonic_ns(),
                     return_code=proc.returncode, peak_rss_bytes=peak)
        _note_admission(kind, proc.pid, started_at, proc.returncode, peak)
    return subprocess.CompletedProcess(argv, proc.returncode, stdout, stderr)


def record_child(kind: str, pid: int, *, spawned_mono_ns: int,
                 exited_mono_ns: int, return_code, peak_rss_bytes) -> None:
    """Enter one reaped child in the lifecycle log (`run_child`'s own, and
    the bulk coordinator's `_bulk-pass` children, #1157 §5)."""
    with _CHILDREN_LOCK:
        _CHILDREN.append({
            "kind": str(kind), "pid": int(pid),
            "spawnedMonoNs": int(spawned_mono_ns),
            "exitedMonoNs": int(exited_mono_ns),
            "returnCode": return_code,
            "peakRssBytes": peak_rss_bytes,
        })


def _note_admission(kind, pid, started_at, return_code, peak) -> None:
    """#1157 §3.5: a child run under a bound admission reservation (the
    reclaim planner of an in-process retention visit) goes on the
    admission ledger; the reservation keeps its slot."""
    try:
        import _lib_child_admission
        res = _lib_child_admission.current()
        if res is not None:
            role = "reclaim-planner" if kind == "reclaimPlanner" else res.role
            res.note_descendant(role, pid, started_at, time.time(),
                                return_code, peak)
    except Exception:  # noqa: BLE001 — diagnostics never fail a child
        pass
