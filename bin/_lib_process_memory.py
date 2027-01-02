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


def record_child(kind: str, pid: int, *, spawned_mono_ns: int,
                 exited_mono_ns: int, return_code, peak_rss_bytes) -> None:
    """Enter one reaped child in the lifecycle log (#1157 §5)."""
    with _CHILDREN_LOCK:
        _CHILDREN.append({
            "kind": str(kind), "pid": int(pid),
            "spawnedMonoNs": int(spawned_mono_ns),
            "exitedMonoNs": int(exited_mono_ns),
            "returnCode": return_code,
            "peakRssBytes": peak_rss_bytes,
        })
