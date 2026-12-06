"""Per-process primitive work counters (#789/#863 spec §5.11).

Counting lives at the primitives (a ``scandir`` of a source directory, a
``stat``/``open`` of a source path, a cursor row loaded by a ``SELECT``), so
estate-sized work cannot hide behind an uncounted helper. The counters are
process-wide, thread-safe and in-memory only; the dashboard's diagnostics
block reports them and Task C sums them over the process tree.

Counter names (a closed set) and their keys:

- ``dir_enumerations``: per provider, every ``scandir`` of a source directory
  in a walk, expansion or census;
- ``scope_enumerations``: per provider, the same, made by read-side scope
  discovery (§5.8). A caller marks such a read with ``counting_as``;
- ``source_stats``: per provider, every ``stat``/``fstat``/``open`` of a
  source path;
- ``cursor_rows``: per cursor table, every cursor row a ``SELECT`` loaded;
- ``rollup_checks``: rollups the attribution detector compared (T4).

Only counts are kept: no path, root or account ever enters a key.
"""
from __future__ import annotations

import contextlib
import threading
from typing import Iterator

DIR_ENUMERATIONS = "dir_enumerations"
SCOPE_ENUMERATIONS = "scope_enumerations"
SOURCE_STATS = "source_stats"
CURSOR_ROWS = "cursor_rows"
ROLLUP_CHECKS = "rollup_checks"

COUNTERS = (DIR_ENUMERATIONS, SCOPE_ENUMERATIONS, SOURCE_STATS, CURSOR_ROWS,
            ROLLUP_CHECKS)

_lock = threading.Lock()
_counts: "dict[str, dict[str, int]]" = {name: {} for name in COUNTERS}
_local = threading.local()


def bump(counter: str, key: str, n: int = 1) -> None:
    """Add ``n`` to ``counter[key]``. Thread-safe.

    Inside ``counting_as(name)`` on this thread, a ``dir_enumerations`` bump
    counts as ``name`` instead (the innermost ``counting_as`` wins)."""
    if counter == DIR_ENUMERATIONS:
        stack = getattr(_local, "stack", None)
        if stack:
            counter = stack[-1]
    if counter not in _counts:
        raise ValueError(f"unknown work counter {counter!r}")
    with _lock:
        bucket = _counts[counter]
        bucket[key] = bucket.get(key, 0) + int(n)


def snapshot() -> "dict[str, dict[str, int]]":
    """A copy of every counter, each a ``{key: count}`` map (empty when
    nothing was counted)."""
    with _lock:
        return {name: dict(bucket) for name, bucket in _counts.items()}


def reset() -> None:
    """Clear every counter (tests; a process reports from its start)."""
    with _lock:
        for bucket in _counts.values():
            bucket.clear()


@contextlib.contextmanager
def counting_as(counter: str) -> "Iterator[None]":
    """On this thread, count directory enumerations as ``counter``.

    Read-side scope discovery runs the same walk as ingest discovery; this
    keeps its cost apart (``counting_as("scope_enumerations")``) without a
    second walk implementation."""
    if counter not in _counts:
        raise ValueError(f"unknown work counter {counter!r}")
    stack = getattr(_local, "stack", None)
    if stack is None:
        stack = _local.stack = []
    stack.append(counter)
    try:
        yield
    finally:
        stack.pop()
