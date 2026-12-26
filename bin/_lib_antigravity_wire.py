"""Antigravity revision-1 store recognition and record decoding (#1144 S1).

Spec §6.4 (format recognition, records, timestamps) and the §6.5
observation identity.  The module is pure and stdlib-only: it never imports
``bin/cctally`` or a module that does, and it does no I/O beyond the
``sqlite3`` connection a caller hands it.  The read-safe snapshot child
(``_lib_antigravity_snapshot``) runs it under ``python3 -I`` against a
private scratch copy; the parent imports it only for the record types.

Storage keeps wire presence: an absent counter is ``None`` and a present
value is kept as is, ``0`` included.  Implicit-zero arithmetic belongs to
accounting (§6.8), never to this module.
"""
from __future__ import annotations

import dataclasses
import datetime as dt
import hashlib
import json
import sqlite3
import urllib.parse


#: Bumped whenever a decoding rule changes what an admitted copy yields; it
#: is part of every source fingerprint (§6.3), so a new revision re-reads.
DECODER_REVISION = 1

#: The one recognized store revision (``PRAGMA user_version``).
SUPPORTED_USER_VERSION = 1

# ── bounds of the wire reader (§6.4) ──────────────────────────────────────
_MAX_VARINT_BYTES = 10
_MAX_DEPTH = 8
_MAX_STRING_BYTES = 256
_INT64_MAX = (1 << 63) - 1
_UINT64_MOD = 1 << 64

# Wire types the reader accepts.  Groups (3, 4) and 6/7 are refused.
WT_VARINT = 0
WT_FIXED64 = 1
WT_LEN = 2
WT_FIXED32 = 5

#: Counter lanes in persisted order.  Bit ``i`` of a ``lane_presence`` or
#: ``lane_conflict`` mask is ``LANES[i]``.
LANES = (
    "input_tokens",
    "output_tokens",
    "cache_write_tokens",
    "cache_read_tokens",
    "thinking_tokens",
    "visible_output_tokens",
)
LANE_BITS = {lane: 1 << index for index, lane in enumerate(LANES)}
# Usage message field number of each lane (§6.4).
_USAGE_LANE_FIELDS = (
    ("input_tokens", 2),
    ("output_tokens", 3),
    ("cache_write_tokens", 4),
    ("cache_read_tokens", 5),
    ("thinking_tokens", 9),
    ("visible_output_tokens", 10),
)
# The JSONL mirror carries only these counters (§6.5).
_MIRROR_LANES = ("input_tokens", "output_tokens", "cache_read_tokens")

# ── record kinds, ranks and codes ─────────────────────────────────────────
RECORD_KINDS = ("generation", "step", "mirror")
#: Observation rank (§6.5): generation primary over retry over step.  A
#: mirror line never contributes to accepted fields and ranks lowest.
RANK_PRIMARY = 3
RANK_RETRY = 2
RANK_STEP = 1
RANK_MIRROR = 0

#: A keyed, supported attempt candidate.  One of possibly several copies
#: (replicas) of an attempt; the ledger reduces them.
CODE_REPLICA = "replica"
CODE_INCOMPATIBLE = "incompatible_usage"
CODE_METADATA_ONLY = "metadata_only"
CODE_MISSING_RESPONSE_ID = "missing_response_id"
CODE_UNDECODABLE = "undecodable_record"
CODE_JSONL_PARTIAL = "jsonl_partial"
RECORD_CODES = (
    CODE_REPLICA,
    CODE_INCOMPATIBLE,
    CODE_METADATA_ONLY,
    CODE_MISSING_RESPONSE_ID,
    CODE_UNDECODABLE,
    CODE_JSONL_PARTIAL,
)
#: Codes whose record is a keyed attempt candidate (a counted call).
ATTEMPT_CODES = frozenset((CODE_REPLICA, CODE_INCOMPATIBLE))

VECTOR_SUPPORTED = "supported"
VECTOR_INCOMPATIBLE = "incompatible"

# ── timestamp provenance (§6.4), in priority order ────────────────────────
PROV_STEP_REFERENCE = "step_reference"
PROV_STEP_MATCH = "step_match"
PROV_GENERATION = "generation_timestamp"
PROV_ENCLOSING = "enclosing_generation"
PROV_OWN_STEP = "own_step"
#: Unresolved time states.  Their ``timestamp_utc`` is ``None``.
PROV_AMBIGUOUS = "ambiguous_timestamp"
PROV_MISSING = "missing_timestamp"
TIMESTAMP_PROVENANCES = (
    PROV_STEP_REFERENCE,
    PROV_STEP_MATCH,
    PROV_GENERATION,
    PROV_ENCLOSING,
    PROV_OWN_STEP,
    PROV_AMBIGUOUS,
    PROV_MISSING,
)
RESOLVED_PROVENANCES = frozenset(TIMESTAMP_PROVENANCES[:5])

# Validity window lower bound (§6.4): 2020-01-01T00:00:00Z.
_WINDOW_START_S = 1577836800
_ONE_DAY_S = 86400
_EPOCH = dt.datetime(1970, 1, 1, tzinfo=dt.timezone.utc)

# ── store outcomes (§6.4 table) ───────────────────────────────────────────
STORE_RECOGNIZED = "recognized"
STORE_UNSUPPORTED_REVISION = "unsupported_revision"
STORE_UNSUPPORTED_SCHEMA = "unsupported_schema"
STORE_UNSUPPORTED_LEGACY_PB = "unsupported_legacy_pb"
STORE_MALFORMED = "store_malformed"
STORE_UNREADABLE = "store_unreadable"
STORE_UNSTABLE_COPY = "unstable_copy"
STORE_NOT_REACHED = "not_reached"
STORE_ENDPOINT_UNAVAILABLE = "endpoint_unavailable"
STORE_CHANGED_DURING_SYNC = "changed_during_sync"

#: The disclosure line (Appendix C) each failed store outcome routes to.
#: ``unsupported_format`` = "could not be read (unsupported format)";
#: ``io_error`` = "could not be read (permission or I/O error)" (U8(a));
#: ``changed_or_not_reached`` = "changed while being read or were not
#: reached".  An I/O failure is never routed to "unsupported format".
STORE_OUTCOME_LINE = {
    STORE_UNSUPPORTED_REVISION: "unsupported_format",
    STORE_UNSUPPORTED_SCHEMA: "unsupported_format",
    STORE_UNSUPPORTED_LEGACY_PB: "unsupported_format",
    STORE_MALFORMED: "unsupported_format",
    STORE_UNREADABLE: "io_error",
    STORE_UNSTABLE_COPY: "changed_or_not_reached",
    STORE_NOT_REACHED: "changed_or_not_reached",
    STORE_ENDPOINT_UNAVAILABLE: "changed_or_not_reached",
    STORE_CHANGED_DURING_SYNC: "changed_or_not_reached",
}


class WireError(ValueError):
    """The bytes are not a well-formed message within the reader's bounds,
    or a known field carries an unexpected wire type or domain."""


# ── the bounded protobuf wire reader ──────────────────────────────────────

def _read_varint(buf: bytes, pos: int, end: int) -> "tuple[int, int]":
    value = 0
    for index in range(_MAX_VARINT_BYTES):
        if pos >= end:
            raise WireError("truncated varint")
        byte = buf[pos]
        pos += 1
        value |= (byte & 0x7F) << (7 * index)
        if byte < 0x80:
            if index == _MAX_VARINT_BYTES - 1 and byte > 1:
                raise WireError("varint exceeds 64 bits")
            return value, pos
    raise WireError("varint longer than 10 bytes")


def parse_message(buf: bytes, depth: int = 1) -> "dict[int, list[tuple[int, object]]]":
    """Map each field number to its ``(wire_type, value)`` occurrences.

    Varints are unsigned ints; fixed widths and length-delimited payloads
    are ``bytes``.  ``depth`` counts the nesting level of ``buf`` itself."""
    if depth > _MAX_DEPTH:
        raise WireError("nesting deeper than 8")
    if not isinstance(buf, (bytes, bytearray)):
        raise WireError("not a byte string")
    fields: "dict[int, list[tuple[int, object]]]" = {}
    pos, end = 0, len(buf)
    while pos < end:
        tag, pos = _read_varint(buf, pos, end)
        number, wire_type = tag >> 3, tag & 7
        if number == 0:
            raise WireError("field number 0")
        if wire_type == WT_VARINT:
            value, pos = _read_varint(buf, pos, end)
        elif wire_type == WT_FIXED64:
            if end - pos < 8:
                raise WireError("truncated fixed64")
            value, pos = bytes(buf[pos:pos + 8]), pos + 8
        elif wire_type == WT_LEN:
            size, pos = _read_varint(buf, pos, end)
            if size > end - pos:
                raise WireError("length past the end of the message")
            value, pos = bytes(buf[pos:pos + size]), pos + size
        elif wire_type == WT_FIXED32:
            if end - pos < 4:
                raise WireError("truncated fixed32")
            value, pos = bytes(buf[pos:pos + 4]), pos + 4
        else:
            raise WireError(f"unsupported wire type {wire_type}")
        fields.setdefault(number, []).append((wire_type, value))
    return fields


def _occurrences(fields, number: int, wire_type: int) -> list:
    """Every value of a KNOWN field; another wire type is a decode error."""
    values = []
    for found_type, value in fields.get(number, ()):
        if found_type != wire_type:
            raise WireError(f"field {number} has wire type {found_type}")
        values.append(value)
    return values


def _last(fields, number: int, wire_type: int):
    values = _occurrences(fields, number, wire_type)
    return values[-1] if values else None


def _uint63(value):
    if value is not None and value > _INT64_MAX:
        raise WireError("counter above 2^63 - 1")
    return value


def _signed64(value: int) -> int:
    return value - _UINT64_MOD if value > _INT64_MAX else value


def _text(value):
    if value is None:
        return None
    if len(value) > _MAX_STRING_BYTES:
        raise WireError("string longer than 256 bytes")
    try:
        return value.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise WireError("string is not UTF-8") from exc


# ── timestamps ────────────────────────────────────────────────────────────

def _window_end_s(now_utc: "dt.datetime | None") -> int:
    now = now_utc or dt.datetime.now(dt.timezone.utc)
    return int((now - _EPOCH).total_seconds()) + _ONE_DAY_S


def _decode_timestamp(buf: bytes, depth: int, window_end_s: int) -> "str | None":
    """A ``{1: seconds, 2: nanos}`` message as fixed-width UTC text, or
    ``None`` when its value is outside its domain or the validity window.
    A wire-type error in a known field raises ``WireError``."""
    fields = parse_message(buf, depth)
    seconds = _last(fields, 1, WT_VARINT)
    nanos = _last(fields, 2, WT_VARINT)
    if seconds is None:
        return None
    seconds = _signed64(seconds)
    nanos = 0 if nanos is None else _signed64(nanos)
    if not 0 <= nanos <= 999_999_999:
        return None
    if seconds < _WINDOW_START_S:
        return None
    if seconds > window_end_s or (seconds == window_end_s and nanos > 0):
        return None
    return format_timestamp(seconds, nanos)


def format_timestamp(seconds: int, nanos: int = 0) -> str:
    """``YYYY-MM-DDTHH:MM:SS.ffffffZ``: microseconds, nanoseconds truncated,
    so text order equals time order in range scans."""
    moment = _EPOCH + dt.timedelta(seconds=seconds, microseconds=nanos // 1000)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


# ── records ───────────────────────────────────────────────────────────────

@dataclasses.dataclass(frozen=True)
class ObservationRecord:
    """One immutable usage fact read from a source (§6.5).

    ``(record_kind, record_position, usage_slot)`` locate it inside its
    source; ``observation_evidence(record)`` digests every field below that
    affects reduction or disclosure.  ``timestamp_disagreement`` is a
    JSON-only note (§6.4) and is not part of the identity."""

    record_kind: str
    record_position: int
    usage_slot: str
    response_id: "str | None"
    model: "str | None"
    model_enum: "int | None"
    timestamp_utc: "str | None"
    timestamp_provenance: "str | None"
    code: str
    vector_state: "str | None"
    lane_presence: int
    kind_rank: int
    input_tokens: "int | None" = None
    output_tokens: "int | None" = None
    cache_write_tokens: "int | None" = None
    cache_read_tokens: "int | None" = None
    thinking_tokens: "int | None" = None
    visible_output_tokens: "int | None" = None
    timestamp_disagreement: bool = False

    def to_wire(self) -> dict:
        return dataclasses.asdict(self)

    @classmethod
    def from_wire(cls, data) -> "ObservationRecord":
        """Rebuild a record from the child's JSON, validating every type."""
        if not isinstance(data, dict):
            raise ValueError("record is not an object")
        names = {f.name for f in dataclasses.fields(cls)}
        if set(data) != names:
            raise ValueError("record keys differ from ObservationRecord")
        rec = cls(**data)
        _validate_record(rec)
        return rec


def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _optional(value, kind) -> bool:
    return value is None or (kind(value))


def _validate_record(rec: ObservationRecord) -> None:
    if rec.record_kind not in RECORD_KINDS:
        raise ValueError("record_kind")
    if not _is_int(rec.record_position) or not isinstance(rec.usage_slot, str) or not rec.usage_slot:
        raise ValueError("record position")
    if rec.code not in RECORD_CODES:
        raise ValueError("code")
    if not _optional(rec.response_id, lambda v: isinstance(v, str) and v != ""):
        raise ValueError("response_id")
    if not _optional(rec.model, lambda v: isinstance(v, str)):
        raise ValueError("model")
    if not _optional(rec.model_enum, lambda v: _is_int(v) and 0 <= v <= _INT64_MAX):
        raise ValueError("model_enum")
    if not _optional(rec.timestamp_provenance, lambda v: v in TIMESTAMP_PROVENANCES):
        raise ValueError("timestamp_provenance")
    resolved = rec.timestamp_provenance in RESOLVED_PROVENANCES
    if resolved != isinstance(rec.timestamp_utc, str):
        raise ValueError("timestamp_utc")
    if not _optional(rec.vector_state, lambda v: v in (VECTOR_SUPPORTED, VECTOR_INCOMPATIBLE)):
        raise ValueError("vector_state")
    if not _is_int(rec.kind_rank) or not _is_int(rec.lane_presence):
        raise ValueError("rank or presence")
    mask = 0
    for lane in LANES:
        value = getattr(rec, lane)
        if value is not None:
            if not _is_int(value) or not 0 <= value <= _INT64_MAX:
                raise ValueError(lane)
            mask |= LANE_BITS[lane]
    if mask != rec.lane_presence:
        raise ValueError("lane_presence disagrees with the counters")
    if not isinstance(rec.timestamp_disagreement, bool):
        raise ValueError("timestamp_disagreement")


def observation_evidence(rec: ObservationRecord) -> str:
    """SHA-256 hex over the canonical encoding of the §6.5 identity fields:
    response ID, model string and enum, timestamp and provenance, record
    code, vector state, lane presence mask and the six counters.  An absent
    counter encodes as JSON ``null``, never as ``0``."""
    canonical = [
        "antigravity-observation-v1",
        rec.response_id,
        rec.model,
        rec.model_enum,
        rec.timestamp_utc,
        rec.timestamp_provenance,
        rec.code,
        rec.vector_state,
        rec.lane_presence,
        [getattr(rec, lane) for lane in LANES],
    ]
    encoded = json.dumps(canonical, ensure_ascii=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("ascii")).hexdigest()


@dataclasses.dataclass(frozen=True)
class ConversationMeta:
    """Trajectory evidence of one conversation DB (§6.4, §6.5).

    URIs are accepted only as ``file`` URIs with an empty or ``localhost``
    host, no query or fragment and an absolute percent-decoded path; anything
    else is ignored and leaves the field ``None``.  ``parent_field5`` and
    ``parent_field6`` keep the raw trajectory fields 5/6; ``parent_native_id``
    is set only when the present ones agree."""

    trajectory_state: str  # "present" | "absent" | "undecodable"
    trajectory_meta_id: "str | None" = None
    workspace_folder: "str | None" = None
    workspace_source: "str | None" = None  # "1.1" | "7" | None
    git_root: "str | None" = None
    branch: "str | None" = None
    parent_native_id: "str | None" = None
    parent_field5: "str | None" = None
    parent_field6: "str | None" = None

    def to_wire(self) -> dict:
        return dataclasses.asdict(self)

    @classmethod
    def from_wire(cls, data) -> "ConversationMeta":
        if not isinstance(data, dict):
            raise ValueError("meta is not an object")
        names = {f.name for f in dataclasses.fields(cls)}
        if set(data) != names:
            raise ValueError("meta keys differ from ConversationMeta")
        if data["trajectory_state"] not in ("present", "absent", "undecodable"):
            raise ValueError("trajectory_state")
        for name in names - {"trajectory_state"}:
            if data[name] is not None and not isinstance(data[name], str):
                raise ValueError(name)
        return cls(**data)


@dataclasses.dataclass(frozen=True)
class StoreRecognition:
    """``outcome`` is ``recognized`` or a §6.4 store outcome code."""

    outcome: str
    user_version: "int | None" = None
    has_steps: bool = False
    has_trajectory: bool = False
    has_trajectory_meta: bool = False


@dataclasses.dataclass(frozen=True)
class DecodedStore:
    recognition: StoreRecognition
    records: "list[ObservationRecord]"
    meta: "ConversationMeta | None"


# ── store recognition ─────────────────────────────────────────────────────

def _columns(conn: sqlite3.Connection, table: str) -> "set[str]":
    rows = conn.execute(
        "SELECT name FROM pragma_table_info(?)", (table,)).fetchall()
    return {str(row[0]).lower() for row in rows}


def recognize_store(conn: sqlite3.Connection) -> StoreRecognition:
    """Revision 1 is ``user_version = 1`` plus a ``gen_metadata(idx, data)``
    table; extra tables and columns are tolerated.  ``steps(idx, metadata)``
    and ``trajectory_metadata_blob(data)`` are optional capabilities."""
    try:
        version = int(conn.execute("PRAGMA user_version").fetchone()[0])
        if version != SUPPORTED_USER_VERSION:
            return StoreRecognition(STORE_UNSUPPORTED_REVISION, version)
        if not {"idx", "data"} <= _columns(conn, "gen_metadata"):
            return StoreRecognition(STORE_UNSUPPORTED_SCHEMA, version)
        return StoreRecognition(
            STORE_RECOGNIZED,
            version,
            has_steps={"idx", "metadata"} <= _columns(conn, "steps"),
            has_trajectory="data" in _columns(conn, "trajectory_metadata_blob"),
            has_trajectory_meta="trajectory_id" in _columns(conn, "trajectory_meta"),
        )
    except sqlite3.DatabaseError:
        return StoreRecognition(STORE_MALFORMED)


# ── usage and record decoding ─────────────────────────────────────────────

@dataclasses.dataclass(frozen=True)
class _Usage:
    model_enum: "int | None"
    response_id: "str | None"
    lanes: "dict[str, int | None]"


def _decode_usage(buf: bytes, depth: int) -> _Usage:
    fields = parse_message(buf, depth)
    lanes = {lane: _uint63(_last(fields, number, WT_VARINT))
             for lane, number in _USAGE_LANE_FIELDS}
    response_id = _text(_last(fields, 11, WT_LEN)) or None
    return _Usage(_uint63(_last(fields, 1, WT_VARINT)), response_id, lanes)


def _classify(usage: "_Usage | None") -> "tuple[str, str | None]":
    """(code, vector_state) of one usage (§6.4 usage classes)."""
    if usage is None:
        return CODE_METADATA_ONLY, None
    counters = any(v is not None for v in usage.lanes.values())
    if usage.response_id is None:
        return (CODE_MISSING_RESPONSE_ID if counters else CODE_METADATA_ONLY), None
    if not counters:
        return CODE_METADATA_ONLY, None
    output = usage.lanes["output_tokens"]
    thinking = usage.lanes["thinking_tokens"]
    supported = (output is not None and output > 0
                 and (thinking is None or thinking <= output))
    if supported:
        return CODE_REPLICA, VECTOR_SUPPORTED
    return CODE_INCOMPATIBLE, VECTOR_INCOMPATIBLE


def _make_record(kind, position, slot, rank, usage, *, model, model_enum,
                 time_value, provenance, disagreement=False) -> ObservationRecord:
    code, vector = _classify(usage)
    lanes = usage.lanes if usage is not None else {lane: None for lane in LANES}
    mask = 0
    for lane in LANES:
        if lanes.get(lane) is not None:
            mask |= LANE_BITS[lane]
    enum = usage.model_enum if usage is not None and usage.model_enum is not None else model_enum
    return ObservationRecord(
        record_kind=kind,
        record_position=position,
        usage_slot=slot,
        response_id=usage.response_id if usage is not None else None,
        model=model,
        model_enum=enum,
        timestamp_utc=time_value,
        timestamp_provenance=provenance,
        code=code,
        vector_state=vector,
        lane_presence=mask,
        kind_rank=rank,
        timestamp_disagreement=disagreement,
        **{lane: lanes.get(lane) for lane in LANES},
    )


def _undecodable(kind: str, position: int, slot: str, rank: int) -> ObservationRecord:
    return ObservationRecord(
        record_kind=kind, record_position=position, usage_slot=slot,
        response_id=None, model=None, model_enum=None, timestamp_utc=None,
        timestamp_provenance=None, code=CODE_UNDECODABLE, vector_state=None,
        lane_presence=0, kind_rank=rank)


@dataclasses.dataclass(frozen=True)
class _Step:
    time: "str | None"
    usages: "tuple[_Usage, ...]"


@dataclasses.dataclass(frozen=True)
class _Generation:
    step_ref: "int | None"
    model: "str | None"
    model_enum: "int | None"
    primary: "_Usage | None"
    retries: "tuple[_Usage | None, ...]"
    generation_time: "str | None"  # an admissible, valid chat.9.4


def _decode_step(blob, window_end_s: int) -> _Step:
    if not isinstance(blob, bytes):
        raise WireError("step metadata is not a BLOB")
    fields = parse_message(blob, 1)
    time_blob = _last(fields, 1, WT_LEN)
    time_value = (_decode_timestamp(time_blob, 2, window_end_s)
                  if time_blob is not None else None)
    _last(fields, 3, WT_VARINT)  # source: evidence only, but type-checked
    usages = tuple(_decode_usage(blob9, 2) for blob9 in _occurrences(fields, 9, WT_LEN))
    return _Step(time_value, usages)


def _decode_generation(blob, window_end_s: int) -> _Generation:
    if not isinstance(blob, bytes):
        raise WireError("gen_metadata.data is not a BLOB")
    envelope = parse_message(blob, 1)
    chat_blob = _last(envelope, 1, WT_LEN)
    step_ref = None
    for wire_type, value in envelope.get(2, ()):
        if wire_type == WT_VARINT:
            step_ref = value
        elif wire_type == WT_LEN:
            # A payload holding exactly one varint; anything else names no step.
            try:
                inner, pos = _read_varint(value, 0, len(value))
                step_ref = inner if pos == len(value) else None
            except WireError:
                step_ref = None
        else:
            raise WireError("envelope field 2 has an unexpected wire type")
    if step_ref is not None:
        step_ref = _signed64(step_ref)
    if chat_blob is None:
        return _Generation(step_ref, None, None, None, (), None)
    chat = parse_message(chat_blob, 2)
    model_enum = _uint63(_last(chat, 3, WT_VARINT))
    primary_blob = _last(chat, 4, WT_LEN)
    primary = _decode_usage(primary_blob, 3) if primary_blob is not None else None
    retries = []
    for retry_blob in _occurrences(chat, 17, WT_LEN):
        retry = parse_message(retry_blob, 3)
        usage_blob = _last(retry, 2, WT_LEN)
        retries.append(_decode_usage(usage_blob, 4) if usage_blob is not None else None)
    model = _text(_last(chat, 19, WT_LEN)) or None
    generation_time = None
    containers = [value for wire_type, value in chat.get(9, ())]
    for wire_type, _value in chat.get(9, ()):
        if wire_type != WT_LEN:
            raise WireError("chat field 9 has an unexpected wire type")
    if containers:
        container = parse_message(containers[-1], 3)
        stamp = _last(container, 4, WT_LEN)
        candidate = (_decode_timestamp(stamp, 4, window_end_s)
                     if stamp is not None else None)
        # 9.4 is admitted only when field 9 holds no other subfield (§6.4).
        if set(container) <= {4}:
            generation_time = candidate
    return _Generation(step_ref, model, model_enum, primary, tuple(retries), generation_time)


def resolve_generation_time(gen: _Generation, steps: "dict[int, _Step]"
                            ) -> "tuple[str | None, str, bool]":
    """(time, provenance, timestamp_disagreement) for a generation's primary
    attempt, by the §6.4 rule order."""
    primary_id = gen.primary.response_id if gen.primary is not None else None
    step_time = None
    provenance = None
    if primary_id is not None:
        step = steps.get(gen.step_ref) if gen.step_ref is not None else None
        if (step is not None and step.time is not None
                and any(u.response_id == primary_id for u in step.usages)):
            step_time, provenance = step.time, PROV_STEP_REFERENCE
        else:
            times = {s.time for s in steps.values()
                     if s.time is not None
                     and any(u.response_id == primary_id for u in s.usages)}
            if len(times) > 1:
                return None, PROV_AMBIGUOUS, False
            if times:
                step_time, provenance = times.pop(), PROV_STEP_MATCH
    if step_time is not None:
        disagreement = gen.generation_time is not None and gen.generation_time != step_time
        return step_time, provenance, disagreement
    if gen.generation_time is not None:
        return gen.generation_time, PROV_GENERATION, False
    return None, PROV_MISSING, False


def _decode_trajectory(conn, recognition: StoreRecognition, window_end_s: int) -> ConversationMeta:
    meta_id = None
    if recognition.has_trajectory_meta:
        row = conn.execute(
            "SELECT trajectory_id FROM trajectory_meta LIMIT 1").fetchone()
        if row is not None and isinstance(row[0], str):
            meta_id = row[0]
    if not recognition.has_trajectory:
        return ConversationMeta("absent", trajectory_meta_id=meta_id)
    columns = _columns(conn, "trajectory_metadata_blob")
    row = None
    if "id" in columns:
        row = conn.execute(
            "SELECT data FROM trajectory_metadata_blob WHERE id = 'main'").fetchone()
    if row is None:
        row = conn.execute("SELECT data FROM trajectory_metadata_blob LIMIT 1").fetchone()
    if row is None:
        return ConversationMeta("absent", trajectory_meta_id=meta_id)
    try:
        if not isinstance(row[0], bytes):
            raise WireError("trajectory data is not a BLOB")
        fields = parse_message(row[0], 1)
        folder = git_root = branch = None
        source = None
        workspace = _last(fields, 1, WT_LEN)
        if workspace is not None:
            inner = parse_message(workspace, 2)
            folder = file_uri_path(_text(_last(inner, 1, WT_LEN)))
            git_root = file_uri_path(_text(_last(inner, 2, WT_LEN)))
            branch = _text(_last(inner, 4, WT_LEN)) or None
            if folder is not None:
                source = "1.1"
        if folder is None:
            folder = file_uri_path(_text(_last(fields, 7, WT_LEN)))
            if folder is not None:
                source = "7"
        field5 = _text(_last(fields, 5, WT_LEN)) or None
        field6 = _text(_last(fields, 6, WT_LEN)) or None
    except WireError:
        return ConversationMeta("undecodable", trajectory_meta_id=meta_id)
    present = {v for v in (field5, field6) if v is not None}
    parent = present.pop() if len(present) == 1 else None
    return ConversationMeta(
        "present", trajectory_meta_id=meta_id, workspace_folder=folder,
        workspace_source=source, git_root=git_root, branch=branch,
        parent_native_id=parent, parent_field5=field5, parent_field6=field6)


def file_uri_path(uri: "str | None") -> "str | None":
    """The absolute local path of an accepted ``file`` URI, else ``None``."""
    if not uri:
        return None
    try:
        parts = urllib.parse.urlsplit(uri)
    except ValueError:
        return None
    if parts.scheme.lower() != "file":
        return None
    if parts.netloc not in ("", "localhost") or parts.query or parts.fragment:
        return None
    if "?" in uri or "#" in uri:
        return None
    path = urllib.parse.unquote(parts.path)
    if not path.startswith("/") or "\x00" in path:
        return None
    return path


def _rows(conn, table: str, value_column: str):
    """(position, slot_suffix, idx_ok, value) per row, in physical order.

    A non-integer ``idx`` keeps the row as an undecodable record located by
    its rowid (``record_position = -1``, slot ``record@rowid:<n>``)."""
    try:
        cursor = conn.execute(
            f"SELECT rowid, idx, {value_column} FROM {table} ORDER BY rowid")
        with_rowid = True
    except sqlite3.OperationalError:
        cursor = conn.execute(f"SELECT idx, {value_column} FROM {table}")
        with_rowid = False
    for ordinal, row in enumerate(cursor):
        if with_rowid:
            rowid, idx, value = row
        else:
            (idx, value), rowid = row, ordinal
        if _is_int(idx):
            yield idx, None, value
        else:
            yield -1, f"record@rowid:{rowid}", value


def decode_store(conn: sqlite3.Connection, *, now_utc: "dt.datetime | None" = None
                 ) -> DecodedStore:
    """Every observation of one admitted copy, plus its trajectory metadata.

    A record whose bytes fail the wire rules becomes one ``undecodable_record``
    observation; the store keeps its other records.  A SQLite refusal makes
    the whole store ``store_malformed`` with no records."""
    recognition = recognize_store(conn)
    if recognition.outcome != STORE_RECOGNIZED:
        return DecodedStore(recognition, [], None)
    window_end_s = _window_end_s(now_utc)
    try:
        steps: "dict[int, _Step]" = {}
        step_records: "list[ObservationRecord]" = []
        if recognition.has_steps:
            for position, bad_slot, blob in _rows(conn, "steps", "metadata"):
                if blob is None:
                    continue
                if bad_slot is not None:
                    step_records.append(_undecodable("step", position, bad_slot, RANK_STEP))
                    continue
                try:
                    step = _decode_step(blob, window_end_s)
                except WireError:
                    step_records.append(_undecodable("step", position, "record", RANK_STEP))
                    continue
                steps[position] = step
                provenance = PROV_OWN_STEP if step.time is not None else PROV_MISSING
                for slot, usage in enumerate(step.usages):
                    step_records.append(_make_record(
                        "step", position, f"step:{slot}", RANK_STEP, usage,
                        model=None, model_enum=None, time_value=step.time,
                        provenance=provenance))
        records: "list[ObservationRecord]" = []
        for position, bad_slot, blob in _rows(conn, "gen_metadata", "data"):
            if bad_slot is not None:
                records.append(_undecodable("generation", position, bad_slot, RANK_PRIMARY))
                continue
            try:
                gen = _decode_generation(blob, window_end_s)
            except WireError:
                records.append(_undecodable("generation", position, "record", RANK_PRIMARY))
                continue
            time_value, provenance, disagreement = resolve_generation_time(gen, steps)
            records.append(_make_record(
                "generation", position, "primary", RANK_PRIMARY, gen.primary,
                model=gen.model, model_enum=gen.model_enum, time_value=time_value,
                provenance=provenance, disagreement=disagreement))
            retry_provenance = (PROV_ENCLOSING if time_value is not None else provenance)
            for slot, retry in enumerate(gen.retries):
                records.append(_make_record(
                    "generation", position, f"retry:{slot}", RANK_RETRY, retry,
                    model=gen.model, model_enum=gen.model_enum, time_value=time_value,
                    provenance=retry_provenance))
        records.extend(step_records)
        meta = _decode_trajectory(conn, recognition, window_end_s)
    except sqlite3.DatabaseError:
        return DecodedStore(StoreRecognition(STORE_MALFORMED, recognition.user_version), [], None)
    return DecodedStore(recognition, records, meta)


# ── the JSONL planner mirror ──────────────────────────────────────────────

def decode_mirror_line(line: bytes, line_number: int) -> "ObservationRecord | None":
    """A ``PLANNER_RESPONSE`` line's counters as a ``jsonl_partial``
    observation (§6.5); other line types yield ``None``.  Lines are decoded
    only for their type and counter keys: no response ID, model or time."""
    def bare(code, lanes=None):
        lanes = lanes or {}
        mask = 0
        for lane in lanes:
            mask |= LANE_BITS[lane]
        return ObservationRecord(
            record_kind="mirror", record_position=line_number, usage_slot="planner",
            response_id=None, model=None, model_enum=None, timestamp_utc=None,
            timestamp_provenance=None, code=code, vector_state=None,
            lane_presence=mask, kind_rank=RANK_MIRROR, **lanes)

    try:
        row = json.loads(line.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return bare(CODE_UNDECODABLE)
    if not isinstance(row, dict) or row.get("type") != "PLANNER_RESPONSE":
        return None
    lanes = {}
    for lane in _MIRROR_LANES:
        if lane not in row or row[lane] is None:
            continue
        value = row[lane]
        if not _is_int(value) or not 0 <= value <= _INT64_MAX:
            return bare(CODE_UNDECODABLE)
        lanes[lane] = value
    if not lanes:
        return bare(CODE_METADATA_ONLY)
    return bare(CODE_JSONL_PARTIAL, lanes)
