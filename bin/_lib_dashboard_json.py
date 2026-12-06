"""Strict outbound JSON contract shared by dashboard HTTP/SSE and Doctor.

Python's ``json.dumps`` defaults to emitting JavaScript-only ``NaN`` and
``Infinity`` tokens. Browsers reject those tokens in ``JSON.parse`` and
``Response.json``. Normalize supported JSON containers recursively, then keep
``allow_nan=False`` as the final fail-loud guard. Unsupported objects and
non-finite mapping keys are deliberately not coerced.
"""
from __future__ import annotations

import contextlib
import json
import math
import threading
import time
from collections import OrderedDict
from collections.abc import Mapping
from typing import Any


def normalize_dashboard_json(value: Any) -> Any:
    """Return a non-mutating JSON value with non-finite floats mapped to null."""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        # #862 §1 F3.2: a handoff check per container.
        delivery_checkpoint()
        return {
            key: normalize_dashboard_json(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        delivery_checkpoint()
        return [normalize_dashboard_json(item) for item in value]
    if isinstance(value, tuple):
        delivery_checkpoint()
        return tuple(normalize_dashboard_json(item) for item in value)
    return value


def encode_dashboard_json(value: Any, **kwargs: Any) -> str:
    """Serialize one outbound payload with browser-strict JSON semantics."""
    return json.dumps(
        normalize_dashboard_json(value),
        allow_nan=False,
        **kwargs,
    )


def encode_dashboard_json_bytes(value: Any, **kwargs: Any) -> bytes:
    """UTF-8 bytes companion for HTTP response bodies."""
    return encode_dashboard_json(value, **kwargs).encode("utf-8")


def _ascii_json_string_size(value: str, limit: int) -> int:
    """Exact byte count for json.dumps' default ensure_ascii string form."""
    total = 2  # quotes
    for char in value:
        codepoint = ord(char)
        if char in {'"', "\\", "\b", "\f", "\n", "\r", "\t"}:
            total += 2
        elif codepoint < 0x20:
            total += 6
        elif codepoint <= 0x7F:
            total += 1
        elif codepoint <= 0xFFFF:
            total += 6
        else:
            total += 12
        if total > limit:
            return limit + 1
    return total


def _json_default_wire_size(value: Any, limit: int, active: set[int]) -> int:
    """Count default ``json.dumps`` bytes without constructing string tokens."""
    if value is None:
        return 4
    if value is True:
        return 4
    if value is False:
        return 5
    if isinstance(value, str):
        return _ascii_json_string_size(value, limit)
    if isinstance(value, int):
        return len(int.__repr__(value))
    if isinstance(value, float):
        if not math.isfinite(value):
            return 4  # normalize_dashboard_json maps non-finite values to null
        return len(float.__repr__(value))

    identity = id(value)
    if identity in active:
        raise ValueError("Circular reference detected")
    active.add(identity)
    try:
        if isinstance(value, dict):
            total = 2
            for index, (key, item) in enumerate(value.items()):
                if index:
                    total += 2  # default ', '
                if isinstance(key, str):
                    key_text = key
                elif key is True:
                    key_text = "true"
                elif key is False:
                    key_text = "false"
                elif key is None:
                    key_text = "null"
                elif isinstance(key, int):
                    key_text = int.__repr__(key)
                elif isinstance(key, float):
                    if not math.isfinite(key):
                        raise ValueError(
                            "Out of range float values are not JSON compliant")
                    key_text = float.__repr__(key)
                else:
                    raise TypeError(
                        "keys must be str, int, float, bool or None, not "
                        f"{type(key).__name__}")
                total += _ascii_json_string_size(key_text, limit - total) + 2
                if total > limit:
                    return limit + 1
                total += _json_default_wire_size(item, limit - total, active)
                if total > limit:
                    return limit + 1
            return total
        if isinstance(value, (list, tuple)):
            total = 2
            for index, item in enumerate(value):
                if index:
                    total += 2  # default ', '
                total += _json_default_wire_size(item, limit - total, active)
                if total > limit:
                    return limit + 1
            return total
    finally:
        active.remove(identity)
    raise TypeError(
        f"Object of type {type(value).__name__} is not JSON serializable")


def encode_dashboard_json_bytes_capped(
    value: Any, *, max_bytes: int,
) -> bytes | None:
    """Encode default dashboard JSON only when its exact wire fits ``max_bytes``.

    The sizing pass counts escaped string bytes without materializing them, so
    an oversized outline is rejected before allocating a second full encoded
    representation. Successful output remains byte-identical to
    :func:`encode_dashboard_json_bytes`.
    """
    if max_bytes < 0:
        raise ValueError("max_bytes must be non-negative")
    if _json_default_wire_size(value, max_bytes, set()) > max_bytes:
        return None
    return encode_dashboard_json_bytes(value)


def _wire_size(value: Any, limit: int, active: set[int], escape) -> int:
    """The exact ``ensure_ascii=False`` strict wire size of ``value``,
    stopping once past ``limit``. Strings are measured by the C escaper in
    pieces of at most ``_SIZE_PIECE_CHARS`` characters, so a long string never
    gets an escaped copy of itself."""
    if isinstance(value, str):
        if len(value) <= _SIZE_PIECE_CHARS:
            return len(escape(value).encode("utf-8"))
        total = 2
        for start in range(0, len(value), _SIZE_PIECE_CHARS):
            total += len(escape(
                value[start:start + _SIZE_PIECE_CHARS]).encode("utf-8")) - 2
            if total > limit:
                return limit + 1
        return total
    if value is None or value is True:
        return 4
    if value is False:
        return 5
    if isinstance(value, int):
        return len(int.__repr__(value))
    if isinstance(value, float):
        return len(float.__repr__(value)) if math.isfinite(value) else 4
    if not isinstance(value, (dict, list, tuple)):
        raise TypeError(
            f"Object of type {type(value).__name__} is not JSON serializable")
    identity = id(value)
    if identity in active:
        raise ValueError("Circular reference detected")
    active.add(identity)
    delivery_checkpoint()
    try:
        total = 2
        if isinstance(value, dict):
            for index, (key, item) in enumerate(value.items()):
                total += (2 if index else 0) + 2 + _wire_size(
                    _key_text(key), limit, active, escape)
                if total > limit:
                    return limit + 1
                total += _wire_size(item, limit - total, active, escape)
                if total > limit:
                    return limit + 1
        else:
            for index, item in enumerate(value):
                total += (2 if index else 0) + _wire_size(
                    item, limit - total, active, escape)
                if total > limit:
                    return limit + 1
        return total
    finally:
        active.discard(identity)


_SIZE_PIECE_CHARS = 16 * 1024


def dashboard_json_exceeds(value: Any, limit: int) -> bool:
    """Whether ``value``'s strict ``ensure_ascii=False`` wire (the body the
    dashboard sends) exceeds ``limit`` bytes (#862 §5.11). The count is exact,
    builds no body or normalized copy, and stops at the first byte past
    ``limit``."""
    return _wire_size(value, limit, set(),
                      json.encoder.encode_basestring) > limit


#: The oversized delivery path's segment bound (#862 §5.11).
SEGMENT_BYTES = 64 * 1024


def _key_text(key: Any) -> str:
    """``json``'s mapping-key conversion (``skipkeys=False``,
    ``allow_nan=False``), in its check order."""
    if isinstance(key, str):
        return key
    if isinstance(key, float):
        if not math.isfinite(key):
            raise ValueError(
                "Out of range float values are not JSON compliant: "
                + repr(key))
        return float.__repr__(key)
    if key is True:
        return "true"
    if key is False:
        return "false"
    if key is None:
        return "null"
    if isinstance(key, int):
        return int.__repr__(key)
    raise TypeError(
        f"keys must be str, int, float, bool or None, not "
        f"{type(key).__name__}")


def _string_tokens(text: str, escape, piece_chars: int):
    if len(text) <= piece_chars:
        yield escape(text)
        return
    yield '"'
    for start in range(0, len(text), piece_chars):
        yield escape(text[start:start + piece_chars])[1:-1]
    yield '"'


def _tokens(value: Any, escape, piece_chars: int, active: set[int]):
    """The strict encoder's text, as tokens: non-finite floats as ``null``
    per node (no normalized copy), long strings in escaped pieces."""
    if isinstance(value, str):
        yield from _string_tokens(value, escape, piece_chars)
        return
    if value is None:
        yield "null"
        return
    if value is True:
        yield "true"
        return
    if value is False:
        yield "false"
        return
    if isinstance(value, int):
        yield int.__repr__(value)
        return
    if isinstance(value, float):
        yield float.__repr__(value) if math.isfinite(value) else "null"
        return
    if isinstance(value, WireNode):
        yield from value.wire_tokens(escape, piece_chars, active)
        return
    if not isinstance(value, (dict, list, tuple)):
        raise TypeError(
            f"Object of type {type(value).__name__} is not JSON serializable")
    identity = id(value)
    if identity in active:
        raise ValueError("Circular reference detected")
    active.add(identity)
    delivery_checkpoint()
    try:
        if isinstance(value, dict):
            yield "{"
            for index, (key, item) in enumerate(value.items()):
                if index:
                    yield ", "
                yield from _string_tokens(_key_text(key), escape, piece_chars)
                yield ": "
                yield from _tokens(item, escape, piece_chars, active)
            yield "}"
        else:
            yield "["
            for index, item in enumerate(value):
                if index:
                    yield ", "
                yield from _tokens(item, escape, piece_chars, active)
            yield "]"
    finally:
        active.discard(identity)


def iter_dashboard_json_segments(
    value: Any, *, ensure_ascii: bool = True,
    segment_bytes: int = SEGMENT_BYTES,
):
    """Yield ``encode_dashboard_json_bytes(value, ensure_ascii=...)`` as UTF-8
    segments of at most ``segment_bytes`` (#862 §5.11).

    The concatenation is byte-identical to the one-shot encoder (default
    separators, key order, escapes, non-finite floats as ``null``) and fails
    with the same exception classes. Nothing is materialized beyond one
    segment: the tree is walked in place, and a string longer than one
    segment is escaped in pieces, each at most ``segment_bytes`` once escaped
    (12 bytes is the widest escape of one code point).
    """
    if segment_bytes < 12:
        raise ValueError("segment_bytes must be at least 12")
    escape = (json.encoder.encode_basestring_ascii if ensure_ascii
              else json.encoder.encode_basestring)
    piece_chars = segment_bytes // 12
    pending: list[bytes] = []
    size = 0
    count = 0
    for token in _tokens(value, escape, piece_chars, set()):
        count += 1
        if not count & 255:
            # #862 §1 F3.2: a handoff check every 256 tokens, however few
            # bytes they hold.
            delivery_checkpoint()
        data = token.encode("utf-8")
        if size and size + len(data) > segment_bytes:
            yield b"".join(pending)
            pending.clear()
            size = 0
        pending.append(data)
        size += len(data)
    if pending:
        yield b"".join(pending)


# --- #862 §1 Amendment F1 (F1.1): the snapshot-time delivery bound ----------


class WireNode:
    """A JSON value the streaming encoder and the delivery bound walk in place
    instead of receiving it as plain containers (#862 §1 F1.1).

    ``iter_dashboard_json_segments`` emits ``wire_tokens``;
    ``dashboard_wire_bound`` adds ``wire_bound``. Only those two read a node:
    the one-shot encoders reject it like any other unsupported object.
    """

    __slots__ = ()

    def wire_tokens(self, escape, piece_chars: int, active: set[int]):
        raise NotImplementedError

    def wire_bound(self, limit: int) -> int:
        raise NotImplementedError


#: The widest encoding of a 64-bit integer, ``-9223372036854775808``. The
#: request-local clocks enter the envelope only as integer ages and countdowns
#: (``max(0, int(seconds))`` of two datetimes, at most 12 digits), so counting
#: every integer leaf at this width bounds each of them at any request instant.
INT_BOUND_CHARS = 20


def _bound(value: Any, limit: int, escape, widen: bool) -> int:
    """``_wire_size`` with WireNode dispatch, and (``widen``) every integer
    leaf counted at ``INT_BOUND_CHARS``; stops once past ``limit``."""
    if isinstance(value, str):
        return _wire_size(value, limit, set(), escape)
    if value is None or value is True:
        return 4
    if value is False:
        return 5
    if isinstance(value, int):
        width = len(int.__repr__(value))
        return max(width, INT_BOUND_CHARS) if widen else width
    if isinstance(value, float):
        return len(float.__repr__(value)) if math.isfinite(value) else 4
    if isinstance(value, WireNode):
        return value.wire_bound(limit)
    if not isinstance(value, (dict, list, tuple)):
        raise TypeError(
            f"Object of type {type(value).__name__} is not JSON serializable")
    delivery_checkpoint()
    total = 2
    if isinstance(value, dict):
        for index, (key, item) in enumerate(value.items()):
            total += (2 if index else 0) + 2 + _wire_size(
                _key_text(key), limit, set(), escape)
            if total > limit:
                return limit + 1
            total += _bound(item, limit - total, escape, widen)
            if total > limit:
                return limit + 1
    else:
        for index, item in enumerate(value):
            if index and not index & 63:
                delivery_checkpoint()
            total += (2 if index else 0) + _bound(
                item, limit - total, escape, widen)
            if total > limit:
                return limit + 1
    return total


def dashboard_wire_bound(value: Any, limit: int) -> int:
    """An upper bound of the strict ``ensure_ascii=False`` wire of ``value``
    at any request instant (#862 §1 F1.1), or ``limit + 1`` once past it.

    Strings, floats and structure are counted exactly; every integer leaf at
    ``INT_BOUND_CHARS``, which covers the clock-derived ages; a ``WireNode``
    by its own ``wire_bound``. The dashboard calls this once per published
    snapshot and delivery admission compares the result.
    """
    return _bound(value, limit, json.encoder.encode_basestring, True)


def _wire_items(mapping: Mapping):
    """``{str(key): item for key, item in mapping.items()}``'s items, without
    the copy when every key is already a ``str`` (so none can collide)."""
    if all(isinstance(key, str) for key in mapping):
        return mapping.items()
    return {str(key): item for key, item in mapping.items()}.items()


def _path_prefixes(overlays) -> frozenset:
    prefixes = set()
    for index, target in enumerate(overlays):
        if index and not index & 63:
            # #862 R3-E R6: 40,000 overlays walked 6.3 ms between checks.
            delivery_checkpoint()
        for end in range(1, len(target) + 1):
            prefixes.add(target[:end])
    return frozenset(prefixes)


class _FrozenBoundMemo:
    """The exact wire size of a frozen tree, kept per tree object.

    A published source tree is immutable and is carried unchanged by every
    snapshot that does not rebuild its provider, so its size is computed once
    for all of them. Each entry holds the tree itself, so its ``id`` cannot be
    reused while the entry exists.
    """

    MAX_ENTRIES = 16

    def __init__(self) -> None:
        self._entries: "OrderedDict[tuple, tuple]" = OrderedDict()
        self._lock = threading.Lock()

    def get(self, value, leaf, limit: int):
        key = (id(value), id(leaf))
        with self._lock:
            entry = self._entries.get(key)
            if entry is None or entry[0] is not value:
                return None
            _value, size, measured_limit = entry
            self._entries.move_to_end(key)
        if size <= measured_limit:
            return size if size <= limit else limit + 1
        return limit + 1 if limit <= measured_limit else None

    def put(self, value, leaf, size: int, limit: int) -> None:
        key = (id(value), id(leaf))
        with self._lock:
            self._entries[key] = (value, size, limit)
            self._entries.move_to_end(key)
            while len(self._entries) > self.MAX_ENTRIES:
                self._entries.popitem(last=False)


_FROZEN_BOUND_MEMO = _FrozenBoundMemo()


class FrozenTreeWire(WireNode):
    """A frozen published tree encoded exactly as its plain-container copy.

    The copy is the one ``_source_wire_value`` makes for every delivery: a
    ``Mapping`` becomes an object keyed by ``str(key)``, a tuple or list an
    array, and every other node ``leaf(node)``. Walking the tree in place
    gives the same tokens without the per-request copy (#862 §5.11, F1.1).

    ``overlays`` maps a mapping's path below this root (its ``str`` keys and
    integer indexes) to one ``(key, value)`` assignment onto that mapping's
    copy, with ``dict`` semantics: the value replaces the key's own in place
    when the key is present and is appended last otherwise. The request-local
    transcript overlays use it; they are per delivery, the tree is shared.
    """

    __slots__ = ("value", "leaf", "overlays")

    def __init__(self, value, *, leaf, overlays=None) -> None:
        self.value = value
        self.leaf = leaf
        self.overlays = {} if overlays is None else overlays

    def wire_tokens(self, escape, piece_chars: int, active: set[int]):
        overlays = self.overlays
        prefixes = _path_prefixes(overlays) if overlays else frozenset()
        yield from self._node_tokens(
            self.value, () if prefixes else None, prefixes,
            escape, piece_chars, active)

    def _node_tokens(self, value, path, prefixes, escape, piece_chars, active):
        if isinstance(value, Mapping):
            overlay = (self.overlays.get(path)
                       if path is not None else None)
            delivery_checkpoint()
            yield "{"
            first = True
            for key, item in _wire_items(value):
                if not first:
                    yield ", "
                first = False
                yield from _string_tokens(key, escape, piece_chars)
                yield ": "
                if overlay is not None and key == overlay[0]:
                    yield from _tokens(overlay[1], escape, piece_chars, active)
                    overlay = None
                    continue
                child = None
                if path is not None:
                    child = path + (key,)
                    if child not in prefixes:
                        child = None
                yield from self._node_tokens(
                    item, child, prefixes, escape, piece_chars, active)
            if overlay is not None:
                if not first:
                    yield ", "
                yield from _string_tokens(overlay[0], escape, piece_chars)
                yield ": "
                yield from _tokens(overlay[1], escape, piece_chars, active)
            yield "}"
            return
        if isinstance(value, (tuple, list)):
            yield "["
            for index, item in enumerate(value):
                if index:
                    yield ", "
                child = None
                if path is not None:
                    child = path + (index,)
                    if child not in prefixes:
                        child = None
                yield from self._node_tokens(
                    item, child, prefixes, escape, piece_chars, active)
            yield "]"
            return
        yield from _tokens(self.leaf(value), escape, piece_chars, active)

    def wire_bound(self, limit: int) -> int:
        escape = json.encoder.encode_basestring
        total = _FROZEN_BOUND_MEMO.get(self.value, self.leaf, limit)
        if total is None:
            total = self._tree_size(self.value, limit, escape)
            _FROZEN_BOUND_MEMO.put(self.value, self.leaf, total, limit)
        # One assignment adds at most `, "key": value` (it replaces a value
        # at most as large otherwise), counted whole at every overlay.
        for index, (key, item) in enumerate(self.overlays.values()):
            if index and not index & 63:
                # #862 R3-E R6: 40,000 overlays walked 40 ms between checks.
                delivery_checkpoint()
            if total > limit:
                return limit + 1
            total += 4 + _wire_size(key, limit, set(), escape) + _bound(
                item, limit - total, escape, False)
        return total if total <= limit else limit + 1

    def _tree_size(self, value, limit: int, escape) -> int:
        if isinstance(value, Mapping):
            delivery_checkpoint()
            total = 2
            for index, (key, item) in enumerate(value.items()):
                # Colliding `str(key)`s only shrink the copy, so each key is
                # counted as if it survived.
                total += (2 if index else 0) + 2 + _wire_size(
                    str(key), limit, set(), escape)
                if total > limit:
                    return limit + 1
                total += self._tree_size(item, limit - total, escape)
                if total > limit:
                    return limit + 1
            return total
        if isinstance(value, (tuple, list)):
            total = 2
            for index, item in enumerate(value):
                if index and not index & 63:
                    delivery_checkpoint()
                total += (2 if index else 0) + self._tree_size(
                    item, limit - total, escape)
                if total > limit:
                    return limit + 1
            return total
        return _bound(self.leaf(value), limit, escape, False)


# --- #862 §1 Amendment F3 (F3.2): the delivery handoff gate -----------------


class DeliveryGate:
    """Admission of dashboard delivery CPU units around an owner page
    installation (#862 §1 F3.2, Q2a).

    A request or publication thread does its delivery CPU work (projection,
    encoding, compression) as *units*: between ``enter`` and ``exit``, with
    ``checkpoint`` calls inside its loops. An installer announces a prepared,
    funded page (``announce``): admission closes, the active units run to
    their next checkpoint and park there, and only once none is active does
    the installer attempt its nonblocking ``BEGIN IMMEDIATE``. Units that
    start while it holds the writer park at the same gate, and ``reopen``
    (at the return of commit or rollback, before the post-commit WAL work)
    lets every one of them continue. Socket I/O, file I/O and blocking lock
    acquisition happen ``outside`` a unit, so a slow client, a slow volume or
    a contended lock never holds the drain.

    The handoff has one ``ALLOWANCE_SECONDS`` allowance, shared by every
    thread: draining past it withdraws the announcement (the installer yields
    its page). The install burst of one owner tick ends after the first
    announcement that actually parked a delivery (``burst_ended``), and a
    later announcement first gives the deliveries parked by the previous one
    their turn. Every parked delivery's delay is recorded (``stats``).

    The gate also coordinates the process's collections (F3.2, Q2c): an
    install is not begun while an explicit collection (``collection``) is
    pending or running, or while an automatic one is running, and an
    explicit collection waits for the install in progress to end.
    """

    ALLOWANCE_SECONDS = 0.005
    #: How long an announcement waits, before closing, for the deliveries
    #: the previous announcement parked to take their turn.
    TURN_SECONDS = 0.05
    RECENT_DELAYS = 4096

    def __init__(self) -> None:
        self._cond = threading.Condition(threading.Lock())
        self._local = threading.local()
        self._active = 0
        #: Read without the lock by ``checkpoint``'s fast path.
        self.closed = False
        self._installer: "int | None" = None
        #: ``time.perf_counter()`` when the current install window's
        #: announcement closed admission (None before one did): where the
        #: handoff's allowance starts (#862 R3-E R7). The installer's own.
        self.drain_started: "float | None" = None
        self._installing = False
        self._window_parked = False
        self._episode = 0
        self._episode_parked = False
        self._tick = None
        self._burst_tick = None
        self._parked = 0
        #: Deliveries the last parking episode left that have not resumed.
        self._owed = 0
        self._owed_episode = 0
        self._collection_pending = 0
        self._collection_running = 0
        self._automatic_running = 0
        # Statistics (§ "the actual delay is recorded").
        self._announcements = 0
        self._withdrawals = 0
        self._parked_total = 0
        self._delay_max_ms = 0.0
        self._delay_total_ms = 0.0
        self._drain_max_ms = 0.0
        self._recent: "list[float]" = []

    # -- delivery side ----------------------------------------------------

    def _depth(self) -> int:
        return getattr(self._local, "depth", 0)

    def _park_locked(self) -> None:
        """Wait, holding the condition, until admission reopens. The caller
        is not counted active while it waits."""
        started = time.perf_counter()
        episode = self._episode
        self._parked += 1
        self._episode_parked = True
        try:
            while self.closed:
                self._cond.wait()
        finally:
            self._parked -= 1
        if episode == self._owed_episode and self._owed > 0:
            self._owed -= 1
            if self._owed == 0:
                self._cond.notify_all()
        waited = (time.perf_counter() - started) * 1000.0
        self._parked_total += 1
        self._delay_total_ms += waited
        if waited > self._delay_max_ms:
            self._delay_max_ms = waited
        self._recent.append(waited)
        if len(self._recent) > self.RECENT_DELAYS:
            del self._recent[:len(self._recent) - self.RECENT_DELAYS]

    def enter(self) -> None:
        """Begin a delivery CPU unit; parks first while admission is closed.
        Units nest: only the outermost counts."""
        local = self._local
        depth = getattr(local, "depth", 0)
        if depth:
            local.depth = depth + 1
            return
        with self._cond:
            if self.closed and self._installer != threading.get_ident():
                self._park_locked()
            self._active += 1
        local.depth = 1

    def exit(self) -> None:
        local = self._local
        depth = getattr(local, "depth", 0)
        if depth > 1:
            local.depth = depth - 1
            return
        if depth != 1:
            return
        local.depth = 0
        with self._cond:
            self._active -= 1
            if self._active == 0 and self.closed:
                self._cond.notify_all()

    def checkpoint(self) -> None:
        """A unit boundary: when admission is closing, end the unit here,
        park until it reopens, then continue as a new unit."""
        if not self.closed:
            return
        if getattr(self._local, "depth", 0) == 0:
            return
        with self._cond:
            if not self.closed or self._installer == threading.get_ident():
                return
            self._active -= 1
            if self._active == 0:
                self._cond.notify_all()
            self._park_locked()
            self._active += 1

    @contextlib.contextmanager
    def unit(self):
        self.enter()
        try:
            yield
        finally:
            self.exit()

    @contextlib.contextmanager
    def outside(self):
        """Leave the current unit (if any) for I/O or a blocking wait, and
        continue it afterwards, parking first when admission is closed."""
        local = self._local
        depth = getattr(local, "depth", 0)
        if not depth:
            yield
            return
        local.depth = 0
        with self._cond:
            self._active -= 1
            if self._active == 0 and self.closed:
                self._cond.notify_all()
        try:
            yield
        finally:
            with self._cond:
                if self.closed and self._installer != threading.get_ident():
                    self._park_locked()
                self._active += 1
            local.depth = depth

    # -- installer side ---------------------------------------------------

    def burst_ended(self, tick) -> bool:
        """Whether this owner tick's install burst has already ended: an
        announcement in it parked a delivery."""
        return tick is not None and self._burst_tick == tick

    def install_deferred(self, tick) -> bool:
        """Whether a page must not be prepared now: its tick's burst ended,
        or a collection is pending or running (it gets its turn first)."""
        return bool(self.burst_ended(tick) or self._collection_pending
                    or self._collection_running or self._automatic_running)

    def begin_install(self, tick) -> bool:
        """Claim the install window, or False when the page must be
        deferred: the tick's burst ended, a collection is pending or running,
        another install holds the window, or this thread is itself inside a
        delivery unit."""
        if getattr(self._local, "depth", 0):
            return False
        with self._cond:
            if (self._installing or self.burst_ended(tick)
                    or self._collection_pending or self._collection_running
                    or self._automatic_running):
                return False
            self._installing = True
            self._tick = tick
            self.drain_started = None
            return True

    def end_install(self) -> bool:
        """End the install window (reopening admission if it is still
        closed). Returns whether its announcement parked a delivery."""
        with self._cond:
            if self.closed and self._installer == threading.get_ident():
                self._reopen_locked()
            parked = self._window_parked
            self._window_parked = False
            self._installing = False
            self._tick = None
            self._cond.notify_all()
            return parked

    def announce(self, *, allowance: "float | None" = None) -> bool:
        """Close admission and drain the active units (within the begun
        install window). True when every unit drained within the allowance:
        admission stays closed until ``reopen``. False when it withdrew."""
        allowance = (self.ALLOWANCE_SECONDS if allowance is None
                     else allowance)
        me = threading.get_ident()
        with self._cond:
            # The deliveries the previous announcement parked take their
            # turn first (outside the gate: nothing is closed yet).
            turn_deadline = time.perf_counter() + self.TURN_SECONDS
            while self._owed > 0:
                remaining = turn_deadline - time.perf_counter()
                if remaining <= 0:
                    return False
                self._cond.wait(remaining)
            started = time.perf_counter()
            self.drain_started = started
            deadline = started + allowance
            self._episode += 1
            self._episode_parked = False
            self._announcements += 1
            self.closed = True
            self._installer = me
            while self._active > 0:
                remaining = deadline - time.perf_counter()
                if remaining <= 0:
                    break
                self._cond.wait(remaining)
            drained_ms = (time.perf_counter() - started) * 1000.0
            if drained_ms > self._drain_max_ms:
                self._drain_max_ms = drained_ms
            if self._active > 0:
                self._withdrawals += 1
                self._reopen_locked()
                return False
            return True

    def reopen(self) -> None:
        with self._cond:
            if self.closed:
                self._reopen_locked()

    def _reopen_locked(self) -> None:
        self.closed = False
        self._installer = None
        if self._episode_parked:
            self._burst_tick = self._tick
            self._window_parked = True
            # Each parked delivery is owed one turn before the next
            # announcement closes admission again.
            self._owed = self._parked
            self._owed_episode = self._episode
        self._cond.notify_all()

    # -- collection coordination (Q2c) ------------------------------------

    @contextlib.contextmanager
    def collection(self):
        """An explicit collection (the startup collect-and-freeze): waits for
        the install in progress to end; installs defer while it is pending
        or running."""
        with self._cond:
            self._collection_pending += 1
            try:
                while self._installing:
                    self._cond.wait()
            finally:
                self._collection_pending -= 1
            self._collection_running += 1
        try:
            yield
        finally:
            with self._cond:
                self._collection_running -= 1
                self._cond.notify_all()

    def _gc_phase(self, phase, _info) -> None:
        # gc.callbacks: never takes the condition (a collection can start
        # inside any allocation, the gate's own included).
        if phase == "start":
            self._automatic_running += 1
        elif phase == "stop" and self._automatic_running:
            self._automatic_running -= 1

    def stats(self) -> "dict[str, Any]":
        with self._cond:
            return {
                "announcements": self._announcements,
                "withdrawals": self._withdrawals,
                "parkedDeliveries": self._parked_total,
                "maxDelayMs": round(self._delay_max_ms, 3),
                "totalDelayMs": round(self._delay_total_ms, 3),
                "maxDrainMs": round(self._drain_max_ms, 3),
                "recentDelaysMs": [round(d, 3) for d in self._recent],
            }


#: The process's one delivery gate.
DELIVERY_GATE = DeliveryGate()
try:
    import gc as _gc
    _gc.callbacks.append(DELIVERY_GATE._gc_phase)
except Exception:  # noqa: BLE001 — no collection signal on this runtime
    pass


def delivery_checkpoint() -> None:
    """``DELIVERY_GATE.checkpoint()``: the unit boundary the delivery loops
    call. A no-op unless admission is closing and the caller is in a unit."""
    gate = DELIVERY_GATE
    if gate.closed:
        gate.checkpoint()


class _GcSuppression:
    """Process-wide suppression of automatic cyclic collection (#862 §1 F3.2,
    Q2c): the first suppressor saves ``gc.isenabled()`` and disables it, the
    last restores exactly that state."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._depth = 0
        self._saved = False

    def suppress(self) -> None:
        import gc
        with self._lock:
            if self._depth == 0:
                self._saved = gc.isenabled()
                gc.disable()
            self._depth += 1

    def restore(self) -> None:
        import gc
        with self._lock:
            if self._depth == 0:
                return
            self._depth -= 1
            if self._depth == 0 and self._saved:
                gc.enable()


GC_SUPPRESSION = _GcSuppression()


# --- #862 §1 F3.2 (Q2b): publication fragments with delivery slots ----------


class DeliveryContext:
    """The delivery-specific inputs a publication's slots are filled from:
    the request's (or the SSE delivery's pinned) clocks, the connection's
    resolved oauth_usage thresholds and its transcript-visibility decision."""

    __slots__ = ("now_utc", "monotonic_now", "oauth_usage_cfg", "visible")

    def __init__(self, *, now_utc, monotonic_now, oauth_usage_cfg,
                 visible) -> None:
        self.now_utc = now_utc
        self.monotonic_now = monotonic_now
        self.oauth_usage_cfg = oauth_usage_cfg
        self.visible = bool(visible)


class DeliverySlot(WireNode):
    """A delivery-specific value in a publication's envelope (#862 §1 F3.2,
    Q2b). ``encode_delivery_template`` leaves a typed slot for it between the
    publication's fixed fragments, and each delivery fills it (``fill``,
    the value's strict encoding) from its own ``DeliveryContext``.
    ``dashboard_wire_bound`` counts it at its widest (``wire_bound``). The
    streaming and one-shot encoders never receive one."""

    __slots__ = ()

    def fill(self, ctx: DeliveryContext) -> str:
        raise NotImplementedError

    def wire_tokens(self, escape, piece_chars: int, active: set[int]):
        raise TypeError("a delivery slot is filled per delivery")


class VisibleValue(DeliverySlot):
    """``visible`` when the delivery's transcript gate is open, else
    ``hidden`` (``transcriptsEnabled``)."""

    __slots__ = ("visible", "hidden")

    def __init__(self, visible, hidden) -> None:
        self.visible = visible
        self.hidden = hidden

    def wire_bound(self, limit: int) -> int:
        escape = json.encoder.encode_basestring
        return max(_bound(self.visible, limit, escape, False),
                   _bound(self.hidden, limit, escape, False))


class OptionalMember(DeliverySlot):
    """A mapping member present only when the delivery's transcript gate is
    open (a Claude session ``title``). It must be its mapping's last member,
    as the eager envelope appends it last."""

    __slots__ = ("value",)

    def __init__(self, value) -> None:
        self.value = value

    def wire_bound(self, limit: int) -> int:
        return _bound(self.value, limit, json.encoder.encode_basestring,
                      False)


class VisibleOverlay(DeliverySlot):
    """A ``FrozenTreeWire`` overlay value applied only when the delivery's
    transcript gate is open (a source-scoped title or label); closed, the
    row keeps its own member or has none."""

    __slots__ = ("value",)

    def __init__(self, value) -> None:
        self.value = value

    def wire_bound(self, limit: int) -> int:
        return _bound(self.value, limit, json.encoder.encode_basestring,
                      False)


class _Choice:
    """A visibility slot of a finished template: its two encodings."""

    __slots__ = ("visible", "hidden")

    def __init__(self, visible: bytes, hidden: bytes) -> None:
        self.visible = visible
        self.hidden = hidden


class TemplateUnsupported(Exception):
    """The value has a shape the template encoder does not split (an
    optional member that is not its mapping's last); the caller delivers it
    another way."""


#: A template segment's text bound before UTF-8 (4 bytes a character at
#: most, so a segment stays within 64 KiB).
_TEMPLATE_SEGMENT_CHARS = 16 * 1024
#: The work bound of one C encoder call: one unit a node, one a 16
#: characters of its strings. About 4,096 nodes encode in well under a
#: millisecond, a fifth of the 5 ms delivery unit (Q2b: "bounded input with
#: enough margin to finish within 5 ms").
_C_CALL_BUDGET = 4096
#: Loop iterations between two handoff checks.
_CHECK_EVERY = 64
#: A delivery's output chunks: small pieces are joined up to this size, a
#: fragment at least ``_PASS_THROUGH_BYTES`` long is passed on uncopied.
_TEMPLATE_CHUNK_BYTES = 64 * 1024
_PASS_THROUGH_BYTES = 16 * 1024
_TEMPLATE_ESCAPE = json.encoder.encode_basestring
_TEMPLATE_PIECE_CHARS = SEGMENT_BYTES // 12


def _c_units(value, budget: int) -> int:
    """The budget left after ``value``, or -1 when it is over the budget or
    holds anything ``json.dumps`` would encode differently from the strict
    token encoder (a non-finite float, a slot or wire node, a subclass)."""
    kind = type(value)
    if kind is str:
        return budget - 1 - (len(value) >> 4)
    if value is None or kind is bool or kind is int:
        return budget - 1
    if kind is float:
        return budget - 1 if math.isfinite(value) else -1
    if kind is dict:
        budget -= 1
        for key, item in value.items():
            if type(key) is not str:
                return -1
            budget -= 1 + (len(key) >> 4)
            if budget < 0:
                return -1
            budget = _c_units(item, budget)
            if budget < 0:
                return -1
        return budget
    if kind is list or kind is tuple:
        budget -= 1
        for item in value:
            budget = _c_units(item, budget)
            if budget < 0:
                return -1
        return budget
    return -1


def _c_copy(value, leaf, budget: int):
    """``(copy, budget left)`` of a frozen subtree as its plain wire copy
    (``_source_wire_value``'s), or ``(None, -1)`` when over the budget or
    not encodable by ``json.dumps`` exactly as the strict encoder."""
    if isinstance(value, Mapping):
        budget -= 1
        out = {}
        for key, item in value.items():
            text = str(key)
            budget -= 1 + (len(text) >> 4)
            if budget < 0:
                return None, -1
            copied, budget = _c_copy(item, leaf, budget)
            if budget < 0:
                return None, -1
            out[text] = copied
        return out, budget
    if isinstance(value, (tuple, list)):
        budget -= 1
        out = []
        for item in value:
            copied, budget = _c_copy(item, leaf, budget)
            if budget < 0:
                return None, -1
            out.append(copied)
        return out, budget
    plain = leaf(value)
    kind = type(plain)
    if kind is str:
        budget -= 1 + (len(plain) >> 4)
    elif plain is None or kind is bool or kind is int:
        budget -= 1
    elif kind is float and math.isfinite(plain):
        budget -= 1
    else:
        return None, -1
    return (plain, budget) if budget >= 0 else (None, -1)


def _c_dumps(value) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


class _TemplateWriter:
    __slots__ = ("parts", "_buf", "_size")

    def __init__(self) -> None:
        self.parts: list = []
        self._buf: "list[str]" = []
        self._size = 0

    def text(self, text: str) -> None:
        self._buf.append(text)
        self._size += len(text)
        if self._size >= _TEMPLATE_SEGMENT_CHARS:
            self.flush()

    def flush(self) -> None:
        if self._buf:
            self.parts.append("".join(self._buf).encode("utf-8"))
            self._buf = []
            self._size = 0
        delivery_checkpoint()

    def part(self, part) -> None:
        self.flush()
        self.parts.append(part)

    def extend(self, parts) -> None:
        self.flush()
        self.parts.extend(parts)

    def finish(self) -> list:
        self.flush()
        return self.parts


class _FragmentMemo:
    """A frozen tree's encoded fragments, kept from one template to the next
    (a tree is carried unchanged by every snapshot that does not rebuild its
    provider). Only the trees the latest template used are kept, so the memo
    retains nothing a live template does not already hold."""

    def __init__(self) -> None:
        self._entries: dict = {}
        self._lock = threading.Lock()

    def get(self, key, value, signature):
        with self._lock:
            entry = self._entries.get(key)
        if (entry is None or entry[0] is not value
                or not _signatures_equal(entry[1], signature)):
            return None
        return entry[2]

    def replace(self, entries: dict) -> None:
        with self._lock:
            self._entries = entries

    def clear(self) -> None:
        self.replace({})


_FRAGMENT_MEMO = _FragmentMemo()


# Overlays compared per handoff check by ``_signatures_equal``.
_SIGNATURE_CHUNK = 256


def _overlay_signature(overlays) -> "tuple | None":
    """The overlays' memo signature, or None when a value is unhashable.
    Built and hash-checked one item at a time with a handoff check every 64
    (#862 R3-E R6: 40,000 overlays ran 4.6 ms in one ``tuple(...)`` and
    ``hash`` on the slower runner)."""
    items = []
    try:
        for index, (target, (key, value)) in enumerate(overlays.items()):
            if index and not index & 63:
                delivery_checkpoint()
            item = (target, key,
                    ("visible", value.value)
                    if isinstance(value, VisibleOverlay)
                    else ("plain", value))
            hash(item)
            items.append(item)
    except TypeError:
        return None
    return tuple(items)


def _signatures_equal(left, right) -> bool:
    """``left == right`` for two overlay signatures, compared in slices of
    ``_SIGNATURE_CHUNK`` with a handoff check before each (#862 R3-E R6)."""
    if left is right:
        return True
    if len(left) != len(right):
        return False
    for start in range(0, len(left), _SIGNATURE_CHUNK):
        delivery_checkpoint()
        end = start + _SIGNATURE_CHUNK
        if left[start:end] != right[start:end]:
            return False
    return True


class _TemplateEncoder:
    """The strict ``ensure_ascii=False`` encoding of a publication envelope
    as fragments and slots, in bounded units (#862 §1 F3.2, Q2b): containers
    are walked in Python with a handoff check every ``_CHECK_EVERY`` items,
    and only subtrees within ``_C_CALL_BUDGET`` reach ``json.dumps``. The
    concatenation, each slot filled, is byte-identical to
    ``encode_dashboard_json_bytes(..., ensure_ascii=False)`` of the
    delivery's eager envelope."""

    def __init__(self, memo: "_FragmentMemo | None") -> None:
        self._memo = memo
        self._used: dict = {}
        self._active: set[int] = set()

    # -- generic values ---------------------------------------------------

    def value(self, value, w: _TemplateWriter) -> None:
        if isinstance(value, str):
            for token in _string_tokens(value, _TEMPLATE_ESCAPE,
                                        _TEMPLATE_PIECE_CHARS):
                w.text(token)
            return
        if value is None:
            w.text("null")
            return
        if value is True:
            w.text("true")
            return
        if value is False:
            w.text("false")
            return
        if isinstance(value, int):
            w.text(int.__repr__(value))
            return
        if isinstance(value, float):
            w.text(float.__repr__(value) if math.isfinite(value) else "null")
            return
        if isinstance(value, VisibleValue):
            w.part(_Choice(self.bytes_of(value.visible),
                           self.bytes_of(value.hidden)))
            return
        if isinstance(value, DeliverySlot):
            if isinstance(value, (OptionalMember, VisibleOverlay)):
                raise TemplateUnsupported(type(value).__name__)
            w.part(value)
            return
        if isinstance(value, FrozenTreeWire):
            self.frozen(value, w)
            return
        if isinstance(value, WireNode):
            for token in value.wire_tokens(_TEMPLATE_ESCAPE,
                                           _TEMPLATE_PIECE_CHARS,
                                           self._active):
                w.text(token)
            return
        if not isinstance(value, (dict, list, tuple)):
            raise TypeError(
                f"Object of type {type(value).__name__} is not JSON "
                "serializable")
        kind = type(value)
        if ((kind is dict or kind is list or kind is tuple)
                and _c_units(value, _C_CALL_BUDGET) >= 0):
            w.text(_c_dumps(value))
            return
        identity = id(value)
        if identity in self._active:
            raise ValueError("Circular reference detected")
        self._active.add(identity)
        try:
            if isinstance(value, dict):
                self.mapping(value, w)
            else:
                self.sequence(value, w)
        finally:
            self._active.discard(identity)

    def bytes_of(self, value) -> bytes:
        """``value``'s encoding as one fixed piece (it must hold no slot)."""
        sub = _TemplateWriter()
        self.value(value, sub)
        parts = sub.finish()
        if any(type(part) is not bytes for part in parts):
            raise TemplateUnsupported("a slot inside a fixed piece")
        return b"".join(parts)

    def key(self, key, w: _TemplateWriter) -> None:
        for token in _string_tokens(_key_text(key), _TEMPLATE_ESCAPE,
                                    _TEMPLATE_PIECE_CHARS):
            w.text(token)

    def mapping(self, value: dict, w: _TemplateWriter) -> None:
        w.text("{")
        last = len(value) - 1
        for index, (key, item) in enumerate(value.items()):
            if index and not index % _CHECK_EVERY:
                delivery_checkpoint()
            if isinstance(item, OptionalMember):
                if index != last:
                    raise TemplateUnsupported(
                        "an optional member is not its mapping's last")
                head = _TemplateWriter()
                if index:
                    head.text(", ")
                self.key(key, head)
                head.text(": ")
                head_bytes = b"".join(head.finish())
                w.part(_Choice(head_bytes + self.bytes_of(item.value), b""))
                continue
            if index:
                w.text(", ")
            self.key(key, w)
            w.text(": ")
            self.value(item, w)
        w.text("}")

    def sequence(self, value, w: _TemplateWriter) -> None:
        w.text("[")
        first = True
        pending: list = []
        budget = _C_CALL_BUDGET

        def emit_pending():
            nonlocal first, budget
            if pending:
                text = _c_dumps(pending)[1:-1]
                w.text(text if first else ", " + text)
                first = False
                pending.clear()
            budget = _C_CALL_BUDGET

        for index, item in enumerate(value):
            if index and not index % _CHECK_EVERY:
                delivery_checkpoint()
            left = _c_units(item, budget)
            if left < 0 and pending:
                emit_pending()
                left = _c_units(item, budget)
            if left >= 0:
                pending.append(item)
                budget = left
                continue
            if not first:
                w.text(", ")
            first = False
            self.value(item, w)
        emit_pending()
        w.text("]")

    # -- frozen trees -----------------------------------------------------

    def frozen(self, node: FrozenTreeWire, w: _TemplateWriter) -> None:
        overlays = node.overlays
        signature = _overlay_signature(overlays) if overlays else ()
        key = (id(node.value), id(node.leaf))
        if self._memo is not None and signature is not None:
            parts = self._memo.get(key, node.value, signature)
            if parts is not None:
                self._used[key] = (node.value, signature, parts)
                w.extend(parts)
                return
        sub = _TemplateWriter()
        prefixes = _path_prefixes(overlays) if overlays else frozenset()
        self.frozen_node(node, node.value, () if prefixes else None,
                         prefixes, sub)
        parts = tuple(sub.finish())
        if self._memo is not None and signature is not None:
            self._used[key] = (node.value, signature, parts)
        w.extend(parts)

    def frozen_node(self, node, value, target, prefixes, w) -> None:
        if isinstance(value, Mapping):
            if target is None:
                copied, left = _c_copy(value, node.leaf, _C_CALL_BUDGET)
                if left >= 0:
                    w.text(_c_dumps(copied))
                    return
            overlay = (node.overlays.get(target)
                       if target is not None else None)
            w.text("{")
            first = True
            for index, (key, item) in enumerate(_wire_items(value)):
                if index and not index % _CHECK_EVERY:
                    delivery_checkpoint()
                child = None
                if target is not None:
                    child = target + (key,)
                    if child not in prefixes:
                        child = None
                if (overlay is not None and key == overlay[0]
                        and isinstance(overlay[1], VisibleOverlay)):
                    head = b"" if first else b", "
                    first = False
                    key_part = _TemplateWriter()
                    self.key(key, key_part)
                    key_part.text(": ")
                    head += b"".join(key_part.finish())
                    hidden = _TemplateWriter()
                    self.frozen_node(node, item, child, prefixes, hidden)
                    hidden_parts = hidden.finish()
                    if any(type(p) is not bytes for p in hidden_parts):
                        raise TemplateUnsupported("a slot under an overlay")
                    w.text(head.decode("utf-8"))
                    w.part(_Choice(self.bytes_of(overlay[1].value),
                                   b"".join(hidden_parts)))
                    overlay = None
                    continue
                if not first:
                    w.text(", ")
                first = False
                self.key(key, w)
                w.text(": ")
                if overlay is not None and key == overlay[0]:
                    self.value(overlay[1], w)
                    overlay = None
                    continue
                self.frozen_node(node, item, child, prefixes, w)
            if overlay is not None:
                if isinstance(overlay[1], VisibleOverlay):
                    head = _TemplateWriter()
                    if not first:
                        head.text(", ")
                    self.key(overlay[0], head)
                    head.text(": ")
                    w.part(_Choice(b"".join(head.finish())
                                   + self.bytes_of(overlay[1].value), b""))
                else:
                    if not first:
                        w.text(", ")
                    self.key(overlay[0], w)
                    w.text(": ")
                    self.value(overlay[1], w)
            w.text("}")
            return
        if isinstance(value, (tuple, list)):
            w.text("[")
            first = True
            pending: list = []
            budget = _C_CALL_BUDGET
            for index, item in enumerate(value):
                if index and not index % _CHECK_EVERY:
                    delivery_checkpoint()
                child = None
                if target is not None:
                    child = target + (index,)
                    if child not in prefixes:
                        child = None
                if child is None:
                    copied, left = _c_copy(item, node.leaf, budget)
                    if left < 0 and pending:
                        text = _c_dumps(pending)[1:-1]
                        w.text(text if first else ", " + text)
                        first = False
                        pending.clear()
                        budget = _C_CALL_BUDGET
                        copied, left = _c_copy(item, node.leaf, budget)
                    if left >= 0:
                        pending.append(copied)
                        budget = left
                        continue
                if pending:
                    text = _c_dumps(pending)[1:-1]
                    w.text(text if first else ", " + text)
                    first = False
                    pending.clear()
                    budget = _C_CALL_BUDGET
                if not first:
                    w.text(", ")
                first = False
                self.frozen_node(node, item, child, prefixes, w)
            if pending:
                text = _c_dumps(pending)[1:-1]
                w.text(text if first else ", " + text)
            w.text("]")
            return
        self.value(node.leaf(value), w)

    def finish_memo(self) -> None:
        if self._memo is not None:
            self._memo.replace(self._used)


class DeliveryTemplate:
    """A publication's envelope as ordered UTF-8 fragments and typed slots
    (#862 §1 F3.2, Q2b), encoded once on the publishing thread. ``chunks``
    fills the slots for one delivery and returns the body in bounded pieces
    (no whole-body join); their concatenation is byte-identical to the eager
    encoder's body for that delivery's inputs."""

    __slots__ = ("parts", "fixed_bytes", "constants")

    def __init__(self, parts, constants=None) -> None:
        self.parts = tuple(parts)
        # A handoff check every 1,024 parts (#862 R3-E R6: summing a
        # 20,000-session template's parts ran 5 ms on the slower runner).
        fixed = 0
        for index, part in enumerate(self.parts):
            if index and not index & 1023:
                delivery_checkpoint()
            if type(part) is bytes:
                fixed += len(part)
        self.fixed_bytes = fixed
        self.constants = constants

    def retained_bytes(self) -> int:
        total = self.fixed_bytes
        for part in self.parts:
            if type(part) is _Choice:
                total += len(part.visible) + len(part.hidden)
        return total

    def chunks(self, ctx: DeliveryContext, *, prefix: bytes = b"",
               suffix: bytes = b"") -> "list[bytes]":
        out: "list[bytes]" = []
        pending: "list[bytes]" = []
        size = 0
        visible = ctx.visible

        def take(data: bytes) -> None:
            nonlocal size
            if len(data) >= _PASS_THROUGH_BYTES:
                if pending:
                    out.append(b"".join(pending))
                    pending.clear()
                    size = 0
                out.append(data)
                return
            pending.append(data)
            size += len(data)
            if size >= _TEMPLATE_CHUNK_BYTES:
                out.append(b"".join(pending))
                pending.clear()
                size = 0

        if prefix:
            take(prefix)
        for index, part in enumerate(self.parts):
            if not index % _CHECK_EVERY:
                delivery_checkpoint()
            kind = type(part)
            if kind is bytes:
                data = part
            elif kind is _Choice:
                data = part.visible if visible else part.hidden
            else:
                data = part.fill(ctx).encode("utf-8")
            if data:
                take(data)
        if suffix:
            take(suffix)
        if pending:
            out.append(b"".join(pending))
        return out


def encode_delivery_template(value, *, constants=None,
                             memo: "_FragmentMemo | None" = _FRAGMENT_MEMO,
                             ) -> DeliveryTemplate:
    """Encode a publication envelope (built with delivery slots) into its
    ``DeliveryTemplate``, in bounded units with handoff checks (#862 §1
    F3.2, Q2b). Raises like the strict encoder on an unencodable value, and
    ``TemplateUnsupported`` on a shape it does not split."""
    encoder = _TemplateEncoder(memo)
    writer = _TemplateWriter()
    encoder.value(value, writer)
    template = DeliveryTemplate(writer.finish(), constants)
    encoder.finish_memo()
    return template
