"""#973: cache-side glue between the placement kernel and cache.db.

``_lib_codex_quota_recovery`` decides, purely, which occurrence of each
reading class a domain counts. This module is the one place that turns
journal records and walk rows into ``Occurrence`` values, keeps them in
``codex_quota_occurrences``, and writes the kernel's keyed difference into
``quota_window_snapshots`` (spec 5.3, 5.6 "Journal application", 5.7).

Every function here runs inside the CALLER's open write transaction and never
commits: the transaction owner keeps the coverage decision, the sequence bump
and the rollback (``PlacementOverflow``).

Coordinates. A journal occurrence's coordinate is ``(segment, start)`` where
``start`` is the byte offset at which its line begins. Lines never overlap, so
this orders every pair of records exactly as ``(segment, end_offset)`` does;
the start is used because every application route knows it (the ingest
cycle's decoded batch carries it), while the walk derives it from
``append_record``'s end offset and the prepared line's length
(``coordinate_from_append``).
"""
from __future__ import annotations

import dataclasses
import json
import pathlib
import re
import sqlite3
from typing import Callable, Iterable, Mapping

import _lib_codex_quota_recovery as K

#: The 16 journaled quota columns, in `quota_window_snapshots` order. The
#: occurrence payload is these plus the obs stamp (`account`) when present.
QUOTA_COLS = (
    "source", "source_root_key", "source_path", "line_offset", "captured_at_utc",
    "observed_slot", "logical_limit_key", "limit_id", "limit_name",
    "window_minutes", "used_percent", "resets_at_utc", "plan_type",
    "individual_limit_json", "reached_type", "observed_model",
)

OBLIGATION_KEY = "codex_quota_recovery_obligation"
CONFLICT_REVISION_KEY = "codex_quota_conflict_revision"
UNATTRIBUTED = "unattributed"


class PlacementOverflow(Exception):
    """One transaction would change more rows than its budget (spec 5.7). The
    caller rolls back and arms the recovery obligation with reason
    ``placementOverflow``."""


class DeferralOverflow(Exception):
    """#973 FR1 (F9): a bounded writer asked to store more occurrences owed
    than what remains of its transaction can hold
    (`DEFERRED_ROWS_WORST` each). Raised before anything is written; the
    caller commits what it has and continues with a smaller unit. Never a
    reason to arm anything store-wide, so it is not a `PlacementOverflow`."""


@dataclasses.dataclass(frozen=True)
class MaterializeResult:
    """``changed_rows`` counts `quota_window_snapshots` rows inserted,
    deleted or updated: the materialized state other readers see. Occurrence
    bookkeeping counts against the change budget but not here."""
    changed_rows: int
    conflict_revision_bumped: bool
    #: Arrivals refused as inconsistent reuse of an id (A3-1).
    rejected: int = 0
    #: Occurrences stored with their domain owed instead of placed (A3-2).
    deferred: int = 0


def normalize_account(value):
    """The `UNATTRIBUTED` sentinel and ``None`` are one value (spec 5.12)."""
    return None if value in (None, UNATTRIBUTED) else value


# --------------------------------------------------------------------------
# payloads, coordinates, domains
# --------------------------------------------------------------------------

_INTEGER_LITERAL = re.compile(r"\s*[+-]?[0-9]+\s*")


def _integer_affinity(value):
    """``line_offset`` as its INTEGER column stores it: SQLite converts an
    integer literal string or an integral float, so the key a placement
    computes is the key main's statement would have written."""
    if isinstance(value, str) and _INTEGER_LITERAL.fullmatch(value):
        return int(value)
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return value


def quota_payload(fields: Mapping[str, object], account=None) -> dict:
    out = {col: fields.get(col) for col in QUOTA_COLS}
    out["line_offset"] = _integer_affinity(out.get("line_offset"))
    if account is not None:
        out["account"] = account
    return out


def coordinate_for_line(segment: str, start: int) -> "tuple[str, int]":
    return (str(segment), int(start))


def coordinate_from_append(end_coordinate, prepared_record: dict):
    """The coordinate of a record ``append_record`` wrote, from its returned
    ``(segment, end_offset)`` and the PREPARED record it encoded."""
    import _lib_journal
    if end_coordinate is None:
        return None
    segment, end = end_coordinate
    return (str(segment), int(end) - len(_lib_journal.encode_line(prepared_record)))


class DomainResolver:
    """Memoised identity -> domain mapping for one transaction (C3, Q27).

    The dated counterpart of an archive-spelled identity is computed from the
    identity's own stored path: an ``archived_sessions/<name>`` child of a
    home maps to that home's ``sessions/YYYY/MM/DD/<name>``, the layout every
    root has. Never from live configuration, and never from the
    `codex_source_roots` record: a destructive clear deletes that record, so
    a recovery running before the next walk re-registers the root would
    place the archive spelling in a domain of its own and count a reading the
    two spellings share twice (P1, P2). The identity is the one input every
    route has."""

    def __init__(self, conn: sqlite3.Connection):
        self._conn = conn
        self._memo: "dict[tuple[str, str], str]" = {}

    @staticmethod
    def _locations(source_path: str):
        import _lib_codex_rollout_container as _rc
        archive = pathlib.Path(source_path).parent
        if archive.name != _rc.ARCHIVE_DIR:
            return None
        home = archive.parent
        return (_rc.CodexLocations(home / _rc.SESSIONS_DIR,
                                   home / _rc.ARCHIVE_DIR),)

    def __call__(self, root_key, source_path) -> str:
        key = (str(root_key), str(source_path))
        domain = self._memo.get(key)
        if domain is not None:
            return domain
        dated = None
        locations = self._locations(key[1])
        if locations is not None:
            import _lib_codex_rollout_container as _rc
            try:
                mapped = _rc.dated_logical_for_archive(
                    pathlib.Path(key[1]), locations)
            except (TypeError, ValueError):
                mapped = None
            if mapped is not None and str(mapped) != key[1]:
                dated = str(mapped)
        domain = K.domain_for(key[0], key[1], dated_counterpart=dated)
        self._memo[key] = domain
        return domain


def _make_occurrence(*, occurrence_id, domain, payload, kind, coordinate,
                     predecessor=None, certificate=None,
                     verified: bool = False) -> K.Occurrence:
    return K.Occurrence(
        occurrence_id=str(occurrence_id), domain=domain,
        identity=(str(payload.get("source_root_key")),
                  str(payload.get("source_path"))),
        key=(int(payload.get("line_offset")),
             str(payload.get("logical_limit_key"))),
        cls=K.reading_class(payload), kind=kind,
        coordinate=None if coordinate is None else (
            str(coordinate[0]), int(coordinate[1])),
        predecessor=predecessor, certificate=certificate,
        payload_digest=K.payload_digest(payload), payload=payload,
        verified_id=str(occurrence_id) if verified else None)


def record_id_verifies(record) -> bool:
    """#973 A3-1: whether a journal record's content id (``o:``) is the
    digest of the record's own core, the inputs that bind it to one domain
    and key (`_lib_journal.content_id`). The journal keeps an id that does
    not verify (`_lib_journal.prepare_record`), so a record's id alone never
    proves where its occurrence lives."""
    rid = record.get("id") if isinstance(record, dict) else None
    if not isinstance(rid, str) or not rid.startswith("o:"):
        return False
    import _lib_journal
    core = {k: v for k, v in record.items() if k not in ("v", "id")}
    try:
        return _lib_journal.content_id(core) == rid
    except (TypeError, ValueError):
        return False


def _usable_quota(payload) -> bool:
    return (payload.get("source") == "codex"
            and isinstance(payload.get("source_root_key"), str)
            and isinstance(payload.get("source_path"), str)
            and isinstance(payload.get("line_offset"), int)
            and not isinstance(payload.get("line_offset"), bool)
            and isinstance(payload.get("logical_limit_key"), str))


#: The id prefix of a cutover-exported line (`_lib_journal.bootstrap_id`).
_BOOTSTRAP_ID_PREFIX = "b:"


def obs_occurrence_id(record_id: str, payload) -> str:
    """The occurrence id of an observation journaled under ``record_id``.

    A content id (``o:``) names one line's content, so it is the occurrence
    id as it stands. A bootstrap id (``b:quota_window_snapshots:<rowid>``)
    names a cache rowid, which a later bootstrap pass reuses for whatever
    reading then holds it: production journals carry one bootstrap id for
    up to several different readings, across domains and within one. Keyed
    by the id alone, the second reading collapsed into the first occurrence
    (the table's primary key) and was never counted, and a later stamp of it
    could then become its established owner. A bootstrap occurrence is
    therefore keyed by the id and its full-payload digest: the same reading
    exported again under the same id stays one occurrence, and a different
    reading is a different one."""
    if record_id.startswith(_BOOTSTRAP_ID_PREFIX):
        return f"{record_id}#{K.payload_digest(payload)[:16]}"
    return record_id


def occurrence_from_obs(record: dict, coordinate, domains: DomainResolver,
                        ) -> "K.Occurrence | None":
    """An ordinary journal observation as an `obs` occurrence."""
    payload = quota_payload(record.get("payload") or {}, record.get("account"))
    if not _usable_quota(payload) or not isinstance(record.get("id"), str):
        return None
    return _make_occurrence(
        occurrence_id=obs_occurrence_id(record["id"], payload),
        domain=domains(payload["source_root_key"], payload["source_path"]),
        payload=payload, kind="obs", coordinate=coordinate,
        verified=record_id_verifies(record))


def occurrence_from_row(row, *, kind: str, domains: DomainResolver,
                        record_id: "str | None" = None, coordinate=None,
                        verified: bool = False) -> "K.Occurrence | None":
    """A walk row (the 18-column `quota_window_snapshots` tuple) as an
    occurrence: `obs` with the record id it was journaled under, or a
    cache-local `cacheOnly` reading. ``verified`` states that the caller
    minted ``record_id`` over this row's own record (A3-1)."""
    fields = dict(zip(QUOTA_COLS, row[:16]))
    payload = quota_payload(fields, row[16] if len(row) > 16 else None)
    if not _usable_quota(payload):
        return None
    domain = domains(payload["source_root_key"], payload["source_path"])
    if kind == "obs":
        if record_id is None:
            return None
        oid = obs_occurrence_id(record_id, payload)
    else:
        cls = K.reading_class(payload)
        oid = K.local_occurrence_id(
            kind, domain, (payload["line_offset"], payload["logical_limit_key"]),
            cls.digest(), K.payload_digest(payload))
    return _make_occurrence(occurrence_id=oid, domain=domain, payload=payload,
                            kind=kind, coordinate=coordinate,
                            verified=verified and kind == "obs")


UNSUPPORTED_QUOTA_RECORD = "unsupportedQuotaRecord"


def is_occurrence_record(record) -> bool:
    return (isinstance(record, dict) and record.get("t") == "op"
            and (record.get("payload") or {}).get("kind")
            == K.OCCURRENCE_RECORD_KIND)


def occurrence_from_record(record: dict, coordinate,
                           ) -> "tuple[K.Occurrence | None, str | None]":
    """A `codex_quota_occurrence` record as an occurrence, or ``(None,
    reason)``. An unknown version is ``unsupportedQuotaRecord``: recovery must
    then report ``complete=False`` rather than skip it silently (C7)."""
    body = record.get("payload") or {}
    if body.get("version") != K.OCCURRENCE_RECORD_VERSION:
        return None, UNSUPPORTED_QUOTA_RECORD
    kind = body.get("occurrence")
    quota = body.get("quota")
    if kind not in ("evidence", "transition") or not isinstance(quota, dict):
        return None, "malformedQuotaRecord"
    payload = quota_payload(quota, body.get("account"))
    domain = body.get("domain")
    if (not _usable_quota(payload) or not isinstance(domain, str)
            or not isinstance(record.get("id"), str)):
        return None, "malformedQuotaRecord"
    pred = None
    raw_pred = body.get("predecessor")
    if kind == "transition":
        if not isinstance(raw_pred, dict):
            return None, "malformedQuotaRecord"
        pred = K.Predecessor(str(raw_pred.get("class_digest")),
                             str(raw_pred.get("record_id")))
    cert = body.get("certificate") or {}
    certificate = K.RawCertificate(
        complete=bool(cert.get("complete")), unique=bool(cert.get("unique")),
        reason=cert.get("reason"))
    return _make_occurrence(
        occurrence_id=record["id"], domain=domain, payload=payload, kind=kind,
        coordinate=coordinate, predecessor=pred,
        certificate=certificate, verified=record_id_verifies(record)), None


def occurrence_dedupe_key(record: dict) -> "str | None":
    """The journal dedupe-index key of an occurrence record: its semantic
    content id (C7), never the line id (which carries the stamp and `at`)."""
    if not is_occurrence_record(record):
        return None
    return K.occurrence_content_id(record.get("payload") or {})


# --------------------------------------------------------------------------
# the compact occurrence store (#973 Amendment A2-5)
#
# One immutable row per occurrence in `codex_quota_occurrences`, keyed by an
# integer rowid, holding only what no other column or dictionary holds: the
# occurrence id encoded by kind, the interned domain, identity, logical
# limit key and journal segment, the full-payload digest as 32 bytes, and a
# versioned tuple of the payload fields that are not columns. Placements live
# apart, in the narrow `WITHOUT ROWID` table `codex_quota_placements` keyed
# `(domain_id, instant_digest, class_digest, occurrence_rowid)`, written once
# when a domain is placed; an occurrence stored while the recovery obligation
# is held has no placement row, and its domain is durable work in
# `codex_quota_dirty_domains`. Nothing is truncated: every id, digest and
# payload decodes to exactly the value the kernel was given.
# --------------------------------------------------------------------------

#: Occurrence kinds and placements as their stored codes. The partial indexes
#: name two of them literally (`kind = 1`, `placement = 4`), so a statement
#: that should use one spells the code literally too.
KIND_CODES = {"obs": 0, "transition": 1, "evidence": 2, "legacy": 3,
              "cacheOnly": 4}
KIND_NAMES = {code: name for name, code in KIND_CODES.items()}
PLACEMENT_CODES = {"counted": 0, "alias": 1, "superseded": 2, "evidence": 3,
                   "conflict": 4}
PLACEMENT_NAMES = {code: name for name, code in PLACEMENT_CODES.items()}

#: The placement of an occurrence that has no placement row: stored while the
#: recovery obligation is held (#973 C9) and owed through its domain's dirty
#: record. It is never stored.
UNPLACED = "unplaced"

#: Every table of the occurrence store, the dictionaries included.
STORE_TABLES = (
    "codex_quota_occurrences", "codex_quota_placements",
    "codex_quota_dirty_domains", "codex_quota_domains",
    "codex_quota_identities", "codex_quota_limit_keys",
    "codex_quota_segments", "codex_quota_file_identities",
)


# --- occurrence ids --------------------------------------------------------

(_ID_LITERAL, _ID_CONTENT, _ID_BOOTSTRAP, _ID_RECORD, _ID_LOCAL,
 _ID_BOOTSTRAP_QUOTA) = range(6)
#: #973 A3-1: the table every quota bootstrap id names, encoded by its own
#: tag, so the key-local unique index carries only the tag, the
#: disambiguating digest and the rowid for those ids.
_BOOTSTRAP_QUOTA_TABLE = "quota_window_snapshots"
_HEX16 = re.compile(r"[0-9a-f]{16}")
_HEX32 = re.compile(r"[0-9a-f]{32}")
_HEX64 = re.compile(r"[0-9a-f]{64}")
_BOOTSTRAP_OCCURRENCE = re.compile(
    r"b:([^:#]+):(0|[1-9][0-9]{0,17})#([0-9a-f]{16})")


def _structured_id(oid: str) -> "bytes | None":
    if oid.startswith("o:") and len(oid) == 18 and _HEX16.fullmatch(oid, 2):
        return bytes((_ID_CONTENT,)) + bytes.fromhex(oid[2:])
    if oid.startswith("qo:") and len(oid) == 35 and _HEX32.fullmatch(oid, 3):
        return bytes((_ID_RECORD,)) + bytes.fromhex(oid[3:])
    if oid.startswith("ql:") and len(oid) == 35 and _HEX32.fullmatch(oid, 3):
        return bytes((_ID_LOCAL,)) + bytes.fromhex(oid[3:])
    match = _BOOTSTRAP_OCCURRENCE.fullmatch(oid)
    if match is not None:
        head = bytes.fromhex(match[3]) + int(match[2]).to_bytes(8, "big")
        if match[1] == _BOOTSTRAP_QUOTA_TABLE:
            return bytes((_ID_BOOTSTRAP_QUOTA,)) + head
        return (bytes((_ID_BOOTSTRAP,)) + head
                + match[1].encode("utf-8", "surrogatepass"))
    return None


def encode_occurrence_id(oid: str) -> bytes:
    """An occurrence id as stored, reversibly by kind (A2-5): a content id
    (``o:`` + 16 hex), an occurrence record's (``qo:`` + 32 hex), a local
    one (``ql:`` + 32 hex) and a bootstrap occurrence (``b:<table>:<rowid>#``
    + 16 hex, its disambiguating digest kept; the quota table by a tag of
    its own, A3-1) keep their bytes; anything else, or anything that would
    not decode to itself, is the literal. Kernel ordering compares decoded
    ids, never these bytes."""
    blob = _structured_id(oid)
    if blob is None or decode_occurrence_id(blob) != oid:
        return bytes((_ID_LITERAL,)) + oid.encode("utf-8", "surrogatepass")
    return blob


def decode_occurrence_id(blob) -> str:
    blob = bytes(blob)
    tag, body = blob[0], blob[1:]
    if tag == _ID_CONTENT:
        return "o:" + body.hex()
    if tag == _ID_RECORD:
        return "qo:" + body.hex()
    if tag == _ID_LOCAL:
        return "ql:" + body.hex()
    if tag == _ID_BOOTSTRAP:
        table = body[16:].decode("utf-8", "surrogatepass")
        return f"b:{table}:{int.from_bytes(body[8:16], 'big')}#{body[:8].hex()}"
    if tag == _ID_BOOTSTRAP_QUOTA and len(body) == 16:
        return (f"b:{_BOOTSTRAP_QUOTA_TABLE}:"
                f"{int.from_bytes(body[8:16], 'big')}#{body[:8].hex()}")
    if tag == _ID_LITERAL:
        return body.decode("utf-8", "surrogatepass")
    raise ValueError(f"unknown quota occurrence id tag {tag}")


def _digest_blob(value):
    """A sha256 hex digest as its 32 bytes; any other value (a predecessor
    digest a record carried verbatim) is kept as it is."""
    if isinstance(value, str) and len(value) == 64 and _HEX64.fullmatch(value):
        return bytes.fromhex(value)
    return value


def _digest_text(value):
    return bytes(value).hex() if isinstance(value, (bytes, memoryview)) else value


# --- payloads --------------------------------------------------------------

#: The version of the compact payload tuple (A2-5).
PAYLOAD_VERSION = 1
#: The payload fields the tuple holds, in order: every `QUOTA_COLS` field
#: that is not a column of its own (``source`` is the table's admission rule,
#: `_usable_quota`, so it is always ``codex``). The obs stamp follows when the
#: payload carried one, so its presence is the tuple's length.
_TUPLE_FIELDS = (
    "observed_slot", "limit_id", "limit_name", "window_minutes",
    "used_percent", "resets_at_utc", "plan_type", "individual_limit_json",
    "reached_type", "observed_model",
)
_COLUMN_FIELDS = ("source", "source_root_key", "source_path", "line_offset",
                  "logical_limit_key", "captured_at_utc")


def encode_payload(payload: Mapping[str, object]) -> str:
    """The stored payload tuple. Refuses a payload it could not restore."""
    if (payload.get("source") != "codex"
            or not set(QUOTA_COLS) <= set(payload)
            or set(payload) - set(QUOTA_COLS) - {"account"}):
        raise ValueError("not a storable Codex quota payload")
    values = [PAYLOAD_VERSION, *(payload[name] for name in _TUPLE_FIELDS)]
    if "account" in payload:
        values.append(payload["account"])
    return json.dumps(values, separators=(",", ":"))


def decode_payload(text: str, *, source_root_key, source_path, line_offset,
                   logical_limit_key, captured_at_utc) -> dict:
    """The payload `encode_payload` stored, with its column fields."""
    values = json.loads(text)
    if not isinstance(values, list) or not values or values[0] != PAYLOAD_VERSION:
        raise ValueError("unsupported quota occurrence payload version")
    if len(values) not in (len(_TUPLE_FIELDS) + 1, len(_TUPLE_FIELDS) + 2):
        raise ValueError("malformed quota occurrence payload")
    fields = dict(zip(_TUPLE_FIELDS, values[1:]))
    fields.update(source="codex", source_root_key=source_root_key,
                  source_path=source_path, line_offset=line_offset,
                  logical_limit_key=logical_limit_key,
                  captured_at_utc=captured_at_utc)
    out = {name: fields[name] for name in QUOTA_COLS}
    if len(values) == len(_TUPLE_FIELDS) + 2:
        out["account"] = values[-1]
    return out


def _certificate_code(cert: "K.RawCertificate | None"):
    if cert is None:
        return None
    return int(bool(cert.complete)) | int(bool(cert.unique)) << 1


# --- the dictionaries ------------------------------------------------------

class _Dictionary:
    """The interned domains, identities, logical limit keys, segments and
    file identities, memoized for ONE transaction (A2-8): a value is looked
    up once and inserted only on a miss, and nothing on a hit is written.
    ``create=False`` looks up only. Never reused across transactions: a
    rolled-back insert would leave its id in the memo."""

    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn
        self._domain: "dict[str, int]" = {}
        self._domain_text: "dict[int, str]" = {}
        self._identity: "dict[tuple[str, str], int]" = {}
        self._identity_key: "dict[int, tuple[str, str]]" = {}
        self._limit: "dict[str, int]" = {}
        self._limit_text: "dict[int, str]" = {}
        self._segment: "dict[str, int]" = {}
        self._segment_text: "dict[int, str]" = {}
        self._files: "set[tuple[str, int]]" = set()
        self._file_answer: "dict[tuple[str, str], object]" = {}
        self._dirty: "set[int]" = set()
        self._owed: "set[int]" = set()

    def domain_id(self, domain: str, *, create: bool = True) -> "int | None":
        found = self._domain.get(domain)
        if found is not None:
            return found
        row = self.conn.execute(
            "SELECT domain_id FROM codex_quota_domains WHERE domain = ?",
            (domain,)).fetchone()
        if row is None:
            if not create:
                return None
            found = self.conn.execute(
                "INSERT INTO codex_quota_domains(domain) VALUES (?)",
                (domain,)).lastrowid
        else:
            found = int(row[0])
        self._domain[domain] = found
        self._domain_text[found] = domain
        return found

    def domain_text(self, domain_id: int) -> str:
        found = self._domain_text.get(domain_id)
        if found is None:
            found = self.conn.execute(
                "SELECT domain FROM codex_quota_domains WHERE domain_id = ?",
                (domain_id,)).fetchone()[0]
            self._domain_text[domain_id] = found
            self._domain[found] = domain_id
        return found

    def identity_id(self, root: str, path: str, domain_id: "int | None",
                    *, create: bool = True) -> "int | None":
        key = (str(root), str(path))
        found = self._identity.get(key)
        if found is not None:
            return found
        row = self.conn.execute(
            "SELECT identity_id FROM codex_quota_identities "
            "WHERE source_path = ? AND source_root_key = ?",
            (key[1], key[0])).fetchone()
        if row is None:
            if not create:
                return None
            found = self.conn.execute(
                "INSERT INTO codex_quota_identities"
                "(source_path, source_root_key, domain_id) VALUES (?, ?, ?)",
                (key[1], key[0], domain_id)).lastrowid
        else:
            found = int(row[0])
        self._identity[key] = found
        self._identity_key[found] = key
        return found

    def identity_of(self, identity_id: int) -> "tuple[str, str]":
        found = self._identity_key.get(identity_id)
        if found is None:
            root, path = self.conn.execute(
                "SELECT source_root_key, source_path "
                "FROM codex_quota_identities WHERE identity_id = ?",
                (identity_id,)).fetchone()
            found = (str(root), str(path))
            self._identity_key[identity_id] = found
            self._identity[found] = identity_id
        return found

    def limit_id(self, key: str, *, create: bool = True) -> "int | None":
        found = self._limit.get(key)
        if found is not None:
            return found
        row = self.conn.execute(
            "SELECT limit_id FROM codex_quota_limit_keys "
            "WHERE logical_limit_key = ?", (key,)).fetchone()
        if row is None:
            if not create:
                return None
            found = self.conn.execute(
                "INSERT INTO codex_quota_limit_keys(logical_limit_key) "
                "VALUES (?)", (key,)).lastrowid
        else:
            found = int(row[0])
        self._limit[key] = found
        self._limit_text[found] = key
        return found

    def limit_text(self, limit_id: int) -> str:
        found = self._limit_text.get(limit_id)
        if found is None:
            found = self.conn.execute(
                "SELECT logical_limit_key FROM codex_quota_limit_keys "
                "WHERE limit_id = ?", (limit_id,)).fetchone()[0]
            self._limit_text[limit_id] = found
            self._limit[found] = limit_id
        return found

    def segment_id(self, segment: str) -> int:
        found = self._segment.get(segment)
        if found is not None:
            return found
        row = self.conn.execute(
            "SELECT segment_id FROM codex_quota_segments WHERE segment = ?",
            (segment,)).fetchone()
        if row is None:
            found = self.conn.execute(
                "INSERT INTO codex_quota_segments(segment) VALUES (?)",
                (segment,)).lastrowid
        else:
            found = int(row[0])
        self._segment[segment] = found
        self._segment_text[found] = segment
        return found

    def segment_text(self, segment_id: int) -> str:
        found = self._segment_text.get(segment_id)
        if found is None:
            found = self.conn.execute(
                "SELECT segment FROM codex_quota_segments "
                "WHERE segment_id = ?", (segment_id,)).fetchone()[0]
            self._segment_text[segment_id] = found
            self._segment[found] = segment_id
        return found

    def file_identity(self, file_identity: str, identity_id: int) -> None:
        """Record that an identity was read under a durable file identity,
        so a later file-account decision finds the domain it covers."""
        pair = (str(file_identity), int(identity_id))
        if pair in self._files:
            return
        self._files.add(pair)
        self.conn.execute(
            "INSERT OR IGNORE INTO codex_quota_file_identities"
            "(file_identity, identity_id) VALUES (?, ?)", pair)

    def file_identity_for(self, resolve: "Callable | None", identity):
        """``resolve(root, path)`` once per identity per transaction."""
        if resolve is None:
            return None
        key = (str(identity[0]), str(identity[1]))
        if key not in self._file_answer:
            try:
                self._file_answer[key] = resolve(*key)
            except Exception:
                self._file_answer[key] = None
        return self._file_answer[key]

    def owe(self, domain_id: int) -> None:
        """Owe the domain's placement unless it is already owed (its
        revision is kept)."""
        if domain_id in self._dirty or domain_id in self._owed:
            return
        self._owed.add(domain_id)
        self.conn.execute(
            "INSERT OR IGNORE INTO codex_quota_dirty_domains"
            "(domain_id, revision) VALUES (?, 1)", (domain_id,))

    def mark_dirty(self, domain_id: int) -> None:
        """Owe the domain's placement (C9): once per domain per transaction,
        advancing its revision so a resumable placement of it starts over."""
        if domain_id in self._dirty:
            return
        self._dirty.add(domain_id)
        self.conn.execute(
            "INSERT INTO codex_quota_dirty_domains(domain_id, revision) "
            "VALUES (?, 1) ON CONFLICT(domain_id) DO UPDATE SET "
            "revision = codex_quota_dirty_domains.revision + 1",
            (domain_id,))


def transaction_dictionary(conn: sqlite3.Connection) -> _Dictionary:
    """A dictionary memo for ONE transaction of the caller's."""
    return _Dictionary(conn)


def has_obs_at(conn: sqlite3.Connection, occ: K.Occurrence,
               dictionary: "_Dictionary | None" = None) -> bool:
    """Whether an `obs` occurrence of ``occ``'s identity holds its natural
    key and class (the legacy conversion's match, spec 5.10 step 2)."""
    d = dictionary if dictionary is not None else _Dictionary(conn)
    domain_id = d.domain_id(occ.domain, create=False)
    limit_id = d.limit_id(occ.key[1], create=False)
    identity_id = d.identity_id(occ.identity[0], occ.identity[1], None,
                                create=False)
    if domain_id is None or limit_id is None or identity_id is None:
        return False
    digest = occ.cls.digest()
    for row in conn.execute(
            _FULL_SELECT + "WHERE domain_id = ? AND line_offset = ? "
            "AND limit_id = ? AND kind = 0 AND identity_id = ?",
            (domain_id, occ.key[0], limit_id, identity_id)).fetchall():
        if _full_from_row(row, d).cls.digest() == digest:
            return True
    return False


# --- storing occurrences ---------------------------------------------------

_INSERT_OCCURRENCE = (
    "INSERT INTO codex_quota_occurrences ("
    " occurrence_id, domain_id, identity_id, line_offset, limit_id, kind,"
    " segment_id, coord_offset, captured_at_utc, predecessor_class,"
    " predecessor_id, raw_certificate, raw_reason, payload_digest, payload,"
    " exceptional) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
)

#: #973 A3-1: the cache_meta key holding the first occurrence whose id was
#: rejected as inconsistent reuse (an id already held at another domain or
#: key). While it is present no coverage certificate is minted or advanced,
#: so a prefix holding the rejected record is never certified; a
#: destructive clear of the store removes it with the store.
INCONSISTENT_KEY = "codex_quota_inconsistent_occurrence"
#: The recovery remainder reason it produces (deterministic: a retry over
#: the same journal rejects the same record).
INCONSISTENT_OCCURRENCE_ID = "inconsistentOccurrenceId"


def canonical_occurrence_id(o: K.Occurrence) -> bool:
    """#973 A3-1: whether ``o``'s id provably names its own domain and key,
    so the key-local unique index alone keeps it unique.

    A local id (``ql:``) and a bootstrap occurrence id (its digest is the
    payload's) are recomputed from the occurrence itself; any other id is
    canonical only when its constructor verified it over the record it was
    hashed from (`K.Occurrence.verified_id`). Everything else (the literal
    fallback, a content id that does not verify, an id a copy changed) is
    exceptional: stored with its key and also in the global exception
    index."""
    oid = o.occurrence_id
    if oid.startswith("ql:"):
        if o.kind not in ("legacy", "cacheOnly"):
            return False
        try:
            return oid == K.local_occurrence_id(
                o.kind, o.domain, o.key, o.cls.digest(), o.payload_digest)
        except (TypeError, ValueError):
            return False
    match = _BOOTSTRAP_OCCURRENCE.fullmatch(oid)
    if match is not None:
        # The digest the id closes on is the full payload's, which carries
        # the root, path, line offset and logical limit key.
        return o.kind == "obs" and match[3] == str(o.payload_digest)[:16]
    return o.verified_id is not None and o.verified_id == oid


def _occurrence_values(o: K.Occurrence, d: _Dictionary) -> tuple:
    domain_id = d.domain_id(o.domain)
    identity_id = d.identity_id(o.identity[0], o.identity[1], domain_id)
    pred = o.predecessor
    cert = o.certificate
    payload = encode_payload(o.payload)
    if K.payload_digest(_decoded(payload, o)) != o.payload_digest:
        raise ValueError(  # never store a payload it cannot restore
            f"quota occurrence {o.occurrence_id} does not round-trip")
    return (
        encode_occurrence_id(o.occurrence_id), domain_id, identity_id,
        o.key[0], d.limit_id(o.key[1]), KIND_CODES[o.kind],
        None if o.coordinate is None else d.segment_id(o.coordinate[0]),
        None if o.coordinate is None else o.coordinate[1],
        o.payload.get("captured_at_utc"),
        None if pred is None else _digest_blob(pred.class_digest),
        None if pred is None or pred.record_id is None
        else encode_occurrence_id(pred.record_id),
        _certificate_code(cert), None if cert is None else cert.reason,
        _digest_blob(o.payload_digest), payload,
        None if canonical_occurrence_id(o) else 1,
    )


def _decoded(payload_text: str, o: K.Occurrence) -> dict:
    return decode_payload(
        payload_text, source_root_key=o.identity[0],
        source_path=o.identity[1], line_offset=o.key[0],
        logical_limit_key=o.key[1],
        captured_at_utc=o.payload.get("captured_at_utc"))


@dataclasses.dataclass
class StoredBatch:
    """What `store_occurrences` did: the touched domains in first-seen
    order, each occurrence's status (``new``, ``gained`` a coordinate it
    lacked, or ``present``) and rowid, and every row it changed (C8).
    ``rejected`` holds the ``(occurrence_id, domain, key)`` of each arrival
    refused as inconsistent reuse of an id (A3-1); those have no status."""
    domains: "list[str]"
    status: "dict[str, str]"
    rowids: "dict[str, int]"
    rows: int
    rejected: "set[tuple]" = dataclasses.field(default_factory=set)


def _stored_at_key(conn, d: _Dictionary, o: K.Occurrence, blob: bytes):
    """``(rowid, segment_id)`` of ``o`` stored at its own domain and key,
    by the key-local unique index (A3-1), or None."""
    domain_id = d.domain_id(o.domain, create=False)
    limit_id = d.limit_id(o.key[1], create=False)
    if domain_id is None or limit_id is None:
        return None
    return conn.execute(
        "SELECT occurrence_rowid, segment_id FROM codex_quota_occurrences "
        "WHERE domain_id = ? AND line_offset = ? AND limit_id = ? "
        "AND occurrence_id = ?",
        (domain_id, int(o.key[0]), limit_id, blob)).fetchone()


def exceptional_holder(conn: sqlite3.Connection,
                       occurrence_id: str) -> "int | None":
    """The rowid of the exceptional occurrence holding ``occurrence_id``,
    from the small global exception index (A3-1), or None."""
    row = conn.execute(
        "SELECT occurrence_rowid FROM codex_quota_occurrences "
        "WHERE occurrence_id = ? AND exceptional = 1",
        (encode_occurrence_id(occurrence_id),)).fetchone()
    return None if row is None else int(row[0])


def _domain_holds_id(conn, d: _Dictionary, o: K.Occurrence,
                     blob: bytes) -> bool:
    """Whether ``o``'s domain already holds its id at any key: the check of
    an exceptional arrival against the domain's prior occurrences. A
    verified id names its own domain, and placement reads one domain at a
    time, so a reuse in another domain cannot reach the same placement."""
    domain_id = d.domain_id(o.domain, create=False)
    if domain_id is None:
        return False
    return conn.execute(
        "SELECT 1 FROM codex_quota_occurrences WHERE domain_id = ? "
        "AND occurrence_id = ? LIMIT 1", (domain_id, blob)).fetchone() is not None


def _reject_inconsistent(conn, o: K.Occurrence) -> None:
    """Record the first id refused as inconsistent reuse (A3-1). The
    arrival is not stored, and the marker keeps coverage uncertified."""
    conn.execute(
        "INSERT OR IGNORE INTO cache_meta(key, value) VALUES (?, ?)",
        (INCONSISTENT_KEY, json.dumps(
            {"occurrenceId": o.occurrence_id, "domain": o.domain,
             "key": [int(o.key[0]), str(o.key[1])]},
            sort_keys=True, separators=(",", ":"))))


def inconsistent_occurrence(conn: sqlite3.Connection) -> "dict | None":
    """The inconsistent-reuse marker (A3-1), or None. Fails toward a
    present marker on an unreadable value, so a damaged marker never
    certifies coverage."""
    try:
        row = conn.execute("SELECT value FROM cache_meta WHERE key = ?",
                           (INCONSISTENT_KEY,)).fetchone()
    except sqlite3.Error:
        return None
    if row is None:
        return None
    try:
        value = json.loads(row[0])
    except (TypeError, ValueError):
        return {"occurrenceId": None}
    return value if isinstance(value, dict) else {"occurrenceId": None}


#: #973 C8: the most rows `store_occurrences(defer=True)` changes for one
#: occurrence: the occurrence, its domain, identity, limit key and segment
#: (each on a dictionary miss), its file identity and its owed domain.
DEFERRED_ROWS_WORST = 7


def store_occurrences(conn: sqlite3.Connection, occs, *,
                      dictionary: "_Dictionary | None" = None,
                      file_identity: "Callable | None" = None,
                      defer: bool = False) -> StoredBatch:
    """Store occurrences idempotently by occurrence id (A2-5).

    An occurrence is found at its own domain and key, by its exact encoded
    id (A3-1); its coordinate is never part of that identity. An arrival
    whose id is not canonical (`canonical_occurrence_id`) is stored as
    exceptional, after a check that no exceptional occurrence elsewhere and
    no occurrence of its domain at another key already holds the id; a
    canonical arrival is checked against the exceptional ids. Either reuse
    is rejected: the arrival is not stored and the inconsistent-reuse marker
    keeps coverage uncertified.

    The batch is written in (domain, key, id) order, so one domain's rows
    share pages; that order is physical only and changes no coordinate or
    rank. A stored occurrence only gains a coordinate it lacked. ``defer``
    (the recovery obligation is held) owes the placement of every domain an
    insert or a gained coordinate touched, instead of placing anything here.
    ``file_identity(root, path)`` (optional) records the durable file
    identity a later file-account decision looks the domain up by. ``defer``
    also owes every other touched domain not owed yet (an overflowing
    placement's retry stores what is already stored), keeping its
    revision."""
    d = dictionary if dictionary is not None else _Dictionary(conn)
    occs = list(occs)
    before = conn.total_changes
    domains: "list[str]" = []
    seen: "set[str]" = set()
    for o in occs:
        if o.domain not in seen:
            seen.add(o.domain)
            domains.append(o.domain)
    status: "dict[str, str]" = {}
    rowids: "dict[str, int]" = {}
    rejected: "set[tuple]" = set()
    for o in sorted(occs, key=lambda o: (o.domain, o.key, o.occurrence_id)):
        blob = encode_occurrence_id(o.occurrence_id)
        row = _stored_at_key(conn, d, o, blob)
        if row is None and (
                exceptional_holder(conn, o.occurrence_id) is not None
                or (not canonical_occurrence_id(o)
                    and _domain_holds_id(conn, d, o, blob))):
            rejected.add((o.occurrence_id, o.domain, tuple(o.key)))
            _reject_inconsistent(conn, o)
            continue
        if row is None:
            rowid = conn.execute(_INSERT_OCCURRENCE,
                                 _occurrence_values(o, d)).lastrowid
            state = "new"
        elif row[1] is None and o.coordinate is not None:
            rowid = int(row[0])
            conn.execute(
                "UPDATE codex_quota_occurrences SET segment_id = ?, "
                "coord_offset = ? WHERE occurrence_rowid = ?",
                (d.segment_id(o.coordinate[0]), o.coordinate[1], rowid))
            state = "gained"
        else:
            rowid = int(row[0])
            state = "present"
        rowids.setdefault(o.occurrence_id, rowid)
        prior = status.get(o.occurrence_id)
        if prior is None or prior == "present" or state == "new":
            status[o.occurrence_id] = state
        fid = d.file_identity_for(file_identity, o.identity)
        if fid is not None:
            d.file_identity(fid, d.identity_id(
                o.identity[0], o.identity[1], d.domain_id(o.domain)))
        if defer:
            # A new or re-coordinated occurrence advances its domain's owed
            # revision; a re-arrival only makes sure its domain is owed, so
            # an idempotent replay never restarts a domain being placed.
            if state != "present":
                d.mark_dirty(d.domain_id(o.domain))
            else:
                d.owe(d.domain_id(o.domain))
    return StoredBatch(domains, status, rowids, conn.total_changes - before,
                       rejected)


def occurrence_insert_statements(o: K.Occurrence, *, placement: str,
                                 file_identity: "str | None" = None,
                                 ) -> "list[tuple[str, tuple]]":
    """The statements that store ``o`` with its final ``placement`` when
    executed later in order, for a planned applier that decided the
    placement without writing (#1187 S2): every dictionary value is inserted
    only on a miss and read back by subselect, the occurrence is inserted
    unless stored at its domain and key (the key-local unique index is the
    conflict target, A3-1), and its placement row is inserted unless
    present. Only a canonical id is planned (`plannable`): an exceptional
    one needs the checks `store_occurrences` makes."""
    if not canonical_occurrence_id(o):
        raise ValueError(
            f"quota occurrence {o.occurrence_id} is not canonical")
    root, path = o.identity
    domain_sql = "(SELECT domain_id FROM codex_quota_domains WHERE domain = ?)"
    identity_sql = ("(SELECT identity_id FROM codex_quota_identities "
                    "WHERE source_path = ? AND source_root_key = ?)")
    pred, cert = o.predecessor, o.certificate
    payload = encode_payload(o.payload)
    if K.payload_digest(_decoded(payload, o)) != o.payload_digest:
        raise ValueError(
            f"quota occurrence {o.occurrence_id} does not round-trip")
    blob = encode_occurrence_id(o.occurrence_id)
    out = [
        ("INSERT OR IGNORE INTO codex_quota_domains(domain) VALUES (?)",
         (o.domain,)),
        ("INSERT OR IGNORE INTO codex_quota_identities"
         "(source_path, source_root_key, domain_id) VALUES (?, ?, "
         "(SELECT domain_id FROM codex_quota_domains WHERE domain = ?))",
         (path, root, o.domain)),
        ("INSERT OR IGNORE INTO codex_quota_limit_keys(logical_limit_key) "
         "VALUES (?)", (o.key[1],)),
    ]
    if o.coordinate is not None:
        out.append(("INSERT OR IGNORE INTO codex_quota_segments(segment) "
                    "VALUES (?)", (o.coordinate[0],)))
    if file_identity is not None:
        out.append((
            "INSERT OR IGNORE INTO codex_quota_file_identities"
            "(file_identity, identity_id) VALUES (?, " + identity_sql + ")",
            (file_identity, path, root)))
    out.append((
        "INSERT INTO codex_quota_occurrences ("
        " occurrence_id, domain_id, identity_id, line_offset, limit_id,"
        " kind, segment_id, coord_offset, captured_at_utc,"
        " predecessor_class, predecessor_id, raw_certificate, raw_reason,"
        " payload_digest, payload) VALUES (?, " + domain_sql + ", "
        + identity_sql + ", ?, (SELECT limit_id FROM codex_quota_limit_keys "
        "WHERE logical_limit_key = ?), ?, (SELECT segment_id FROM "
        "codex_quota_segments WHERE segment = ?), ?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(domain_id, line_offset, limit_id, occurrence_id) "
        "DO NOTHING",
        (blob, o.domain, path, root, o.key[0], o.key[1], KIND_CODES[o.kind],
         None if o.coordinate is None else o.coordinate[0],
         None if o.coordinate is None else o.coordinate[1],
         o.payload.get("captured_at_utc"),
         None if pred is None else _digest_blob(pred.class_digest),
         None if pred is None or pred.record_id is None
         else encode_occurrence_id(pred.record_id),
         _certificate_code(cert), None if cert is None else cert.reason,
         _digest_blob(o.payload_digest), payload)))
    out.append((
        "INSERT OR IGNORE INTO codex_quota_placements(domain_id,"
        " instant_digest, class_digest, occurrence_rowid, placement, kind)"
        " VALUES (" + domain_sql + ", ?, ?, (SELECT occurrence_rowid FROM "
        "codex_quota_occurrences WHERE domain_id = " + domain_sql + " AND "
        "line_offset = ? AND limit_id = (SELECT limit_id FROM "
        "codex_quota_limit_keys WHERE logical_limit_key = ?) AND "
        "occurrence_id = ?), ?, ?)",
        (o.domain, _digest_blob(o.cls.instant_digest()),
         _digest_blob(o.cls.digest()), o.domain, o.key[0], o.key[1], blob,
         PLACEMENT_CODES[placement], KIND_CODES[o.kind])))
    return out


def plannable(conn: sqlite3.Connection, o: K.Occurrence) -> bool:
    """Whether a planned applier may store ``o`` by
    `occurrence_insert_statements` (A3-1): its id is canonical and no
    exceptional occurrence holds it."""
    return (canonical_occurrence_id(o)
            and exceptional_holder(conn, o.occurrence_id) is None)


def _write_placement(conn, domain_id: int, instant: str, digest: str,
                     rowid: int, kind: str, placement: str) -> None:
    """A placement row, inserted or changed in place (never rewritten when
    equal: the caller writes only a difference)."""
    conn.execute(
        "INSERT INTO codex_quota_placements(domain_id, instant_digest,"
        " class_digest, occurrence_rowid, placement, kind)"
        " VALUES (?, ?, ?, ?, ?, ?)"
        " ON CONFLICT(domain_id, instant_digest, class_digest,"
        " occurrence_rowid) DO UPDATE SET placement = excluded.placement",
        (domain_id, _digest_blob(instant), _digest_blob(digest), rowid,
         PLACEMENT_CODES[placement], KIND_CODES[kind]))


def _placement_at(conn, domain_id: int, o: K.Occurrence,
                  rowid: int) -> "str | None":
    row = conn.execute(
        "SELECT placement FROM codex_quota_placements WHERE domain_id = ? "
        "AND instant_digest = ? AND class_digest = ? "
        "AND occurrence_rowid = ?",
        (domain_id, _digest_blob(o.cls.instant_digest()),
         _digest_blob(o.cls.digest()), rowid)).fetchone()
    return None if row is None else PLACEMENT_NAMES[int(row[0])]


def stored_placement(conn: sqlite3.Connection,
                     occ: K.Occurrence) -> "str | None":
    """The stored placement of ``occ`` at its own domain and key (A3-1):
    None when it is not stored there, or `UNPLACED` when it is stored
    without a placement row."""
    d = _Dictionary(conn)
    row = _stored_at_key(conn, d, occ, encode_occurrence_id(occ.occurrence_id))
    if row is None:
        return None
    return (_placement_at(conn, d.domain_id(occ.domain, create=False), occ,
                          int(row[0])) or UNPLACED)


def planned_placement(conn: sqlite3.Connection, o: K.Occurrence,
                      ) -> "str | None":
    """The placement ``o`` provably takes without changing any row, or None
    when only a full placement can tell (the planned applier's cases,
    #1187 S2).

    ``counted``: its domain holds no other occurrence at its key or of its
    instant, and the row at its natural key already carries its exact
    reading, so storing it adopts that row. ``alias``: its key's only
    occurrence (and its instant's only one) is a counted observation of the
    same reading at an earlier journal coordinate, which stays established."""
    if o.kind != "obs" or o.coordinate is None:
        return None
    d = _Dictionary(conn)
    domain_id = d.domain_id(o.domain, create=False)
    if domain_id is not None and dirty_revision(conn, domain_id) is not None:
        return None  # an owed domain holds occurrences no placement names
    others: "dict[int, K.Occurrence]" = {}
    if domain_id is not None:
        limit_id = d.limit_id(o.key[1], create=False)
        blob = encode_occurrence_id(o.occurrence_id)
        if limit_id is not None:
            for row in conn.execute(
                    _FULL_SELECT + "WHERE domain_id = ? AND line_offset = ? "
                    "AND limit_id = ? AND occurrence_id != ? LIMIT 2",
                    (domain_id, o.key[0], limit_id, blob)):
                others[int(row[0])] = _full_from_row(row, d)
        for (rowid,) in conn.execute(
                "SELECT occurrence_rowid FROM codex_quota_placements "
                "WHERE domain_id = ? AND instant_digest = ? LIMIT 3",
                (domain_id, _digest_blob(o.cls.instant_digest()))):
            if int(rowid) not in others:
                full = _full_by_rowid(conn, int(rowid), d)
                if full.occurrence_id != o.occurrence_id:
                    others[int(rowid)] = full
    if len(others) > 1:
        return None
    if others:
        (rowid, other), = others.items()
        if (other.kind == "obs"
                and _placement_at(conn, domain_id, other, rowid) == "counted"
                and other.cls.digest() == o.cls.digest()
                and other.coordinate is not None
                and K._coordinate_sort(other.coordinate)
                < K._coordinate_sort(o.coordinate)):
            return "alias"
        return None
    row = conn.execute(
        "SELECT captured_at_utc, observed_slot, logical_limit_key, "
        "window_minutes, used_percent, resets_at_utc, limit_name "
        "FROM quota_window_snapshots WHERE source = 'codex' "
        "AND source_path = ? AND line_offset = ? AND logical_limit_key = ? "
        "AND source_root_key = ?",
        (o.identity[1], o.key[0], o.key[1], o.identity[0])).fetchone()
    if row is None:
        return None
    stored = K.reading_class({
        "captured_at_utc": row[0], "observed_slot": row[1],
        "logical_limit_key": row[2], "window_minutes": row[3],
        "used_percent": row[4], "resets_at_utc": row[5],
        "limit_name": row[6]})
    return "counted" if stored.digest() == o.cls.digest() else None


# --- loading occurrences ---------------------------------------------------

#: Every stored column of an occurrence, in the order `_full_from_row`
#: reads them. Literal SQL, so these cache reads stay visible to the literal
#: access scan.
_FULL_SELECT = (
    "SELECT occurrence_rowid, occurrence_id, domain_id, identity_id,"
    " line_offset, limit_id, kind, segment_id, coord_offset,"
    " captured_at_utc, predecessor_class, predecessor_id, raw_certificate,"
    " raw_reason, payload_digest, payload FROM codex_quota_occurrences ")


def _full_from_row(row, d: _Dictionary) -> K.Occurrence:
    """A stored occurrence with its payload, exactly as it was stored."""
    (_rowid, oid, domain_id, identity_id, line_offset, limit_id, kind, seg,
     off, captured, pcls, pid, cert, reason, _digest, payload) = row
    root, path = d.identity_of(int(identity_id))
    limit = d.limit_text(int(limit_id))
    decoded = decode_payload(
        payload, source_root_key=root, source_path=path,
        line_offset=int(line_offset), logical_limit_key=limit,
        captured_at_utc=captured)
    certificate = None
    if cert is not None:
        certificate = K.RawCertificate(bool(int(cert) & 1),
                                       bool(int(cert) & 2), reason)
    return _make_occurrence(
        occurrence_id=decode_occurrence_id(oid),
        domain=d.domain_text(int(domain_id)), payload=decoded,
        kind=KIND_NAMES[int(kind)],
        coordinate=None if seg is None else (d.segment_text(int(seg)),
                                             int(off)),
        predecessor=None if pcls is None else K.Predecessor(
            _digest_text(pcls),
            None if pid is None else decode_occurrence_id(pid)),
        certificate=certificate)


def _full_by_rowid(conn, rowid: int, d: _Dictionary) -> K.Occurrence:
    return _full_from_row(conn.execute(
        _FULL_SELECT + "WHERE occurrence_rowid = ?", (rowid,)).fetchone(), d)


class _StoredClass:
    """A stored occurrence's class as placement reads it: its two digests
    and the canonical capture time the rank orders by. The kernel's sweep
    reads nothing else of a class."""

    __slots__ = ("capture_utc", "_digest", "_instant")

    def __init__(self, capture_utc: str, digest: str, instant: str):
        self.capture_utc = capture_utc
        self._digest = digest
        self._instant = instant

    def digest(self) -> str:
        return self._digest

    def instant_digest(self) -> str:
        return self._instant


class _UnloadedPayload(Mapping):
    """The payload of an occurrence loaded for placement only. Reading it is
    a defect: a counted reading is hydrated (`_hydrated`) before anything
    writes from it, so this fails loudly instead of writing empty fields."""

    def __getitem__(self, key):
        raise LookupError(
            f"quota occurrence payload read before hydration: {key!r}")

    def __iter__(self):
        raise LookupError("quota occurrence payload read before hydration")

    def __len__(self):
        raise LookupError("quota occurrence payload read before hydration")


_UNLOADED = _UnloadedPayload()


@dataclasses.dataclass
class _DomainLoad:
    """One domain's occurrences as the kernel's sweep reads them, without
    their payloads, and what writing a placement needs of each: ``meta``
    maps an occurrence id to ``(rowid, instant digest, class digest, kind)``.
    ``stored`` is each occurrence's stored placement (`UNPLACED` without a
    placement row)."""
    domain: str
    domain_id: "int | None"
    occs: "list[K.Occurrence]"
    meta: "dict[str, tuple[int, str, str, str]]"
    stored: "dict[str, str]"


def _stored_placements(conn, domain_id, rowid_oid) -> "dict[str, str]":
    out = {oid: UNPLACED for oid in rowid_oid.values()}
    for rowid, placement in conn.execute(
            "SELECT occurrence_rowid, placement FROM codex_quota_placements "
            "WHERE domain_id = ?", (domain_id,)):
        oid = rowid_oid.get(int(rowid))
        if oid is not None:
            out[oid] = PLACEMENT_NAMES[int(placement)]
    return out


def _load_domain(conn, domain: str, d: _Dictionary) -> _DomainLoad:
    """One domain's occurrences for placement (#973 spec 5.7), payload-free.

    A placed occurrence's digests are its placement row's; an unplaced one's
    are computed from its stored payload, which is then dropped, so a
    domain's peak memory is never a payload per reading. Repeated text (the
    identities, limit keys and segments) is shared through the dictionary."""
    domain_id = d.domain_id(domain, create=False)
    if domain_id is None:
        return _DomainLoad(domain, None, [], {}, {})
    placed: "dict[int, tuple[str, str, str]]" = {}
    for instant, digest, rowid, placement in conn.execute(
            "SELECT instant_digest, class_digest, occurrence_rowid, placement "
            "FROM codex_quota_placements WHERE domain_id = ?", (domain_id,)):
        placed[int(rowid)] = (_digest_text(instant), _digest_text(digest),
                              PLACEMENT_NAMES[int(placement)])
    occs: "list[K.Occurrence]" = []
    meta: "dict[str, tuple[int, str, str, str]]" = {}
    stored: "dict[str, str]" = {}
    for row in conn.execute(
            _FULL_SELECT + "WHERE domain_id = ? "
            "ORDER BY line_offset, limit_id, occurrence_id", (domain_id,)):
        (rowid, oid, _domain_id, identity_id, line_offset, limit_id, kind,
         seg, off, captured, pcls, pid, cert, reason, digest, payload) = row
        rowid = int(rowid)
        identity = d.identity_of(int(identity_id))
        limit = d.limit_text(int(limit_id))
        held = placed.get(rowid)
        if held is not None:
            instant, cls_digest, placement = held
        else:
            cls = K.reading_class(decode_payload(
                payload, source_root_key=identity[0],
                source_path=identity[1], line_offset=int(line_offset),
                logical_limit_key=limit, captured_at_utc=captured))
            instant, cls_digest, placement = (
                cls.instant_digest(), cls.digest(), UNPLACED)
        certificate = None
        if cert is not None:
            certificate = K.RawCertificate(bool(int(cert) & 1),
                                           bool(int(cert) & 2), reason)
        kind_name = KIND_NAMES[int(kind)]
        occ = K.Occurrence(
            occurrence_id=decode_occurrence_id(oid), domain=domain,
            identity=identity, key=(int(line_offset), limit),
            cls=_StoredClass(K.canonical_utc(captured), cls_digest, instant),
            kind=kind_name,
            coordinate=None if seg is None else (d.segment_text(int(seg)),
                                                 int(off)),
            predecessor=None if pcls is None else K.Predecessor(
                _digest_text(pcls),
            None if pid is None else decode_occurrence_id(pid)),
            certificate=certificate, payload_digest=_digest_text(digest),
            payload=_UNLOADED)
        occs.append(occ)
        meta[occ.occurrence_id] = (rowid, instant, cls_digest, kind_name)
        stored[occ.occurrence_id] = placement
    return _DomainLoad(domain, domain_id, occs, meta, stored)


def _hydrated(conn, reading: "K.CountedReading", load: _DomainLoad,
              d: _Dictionary) -> "K.CountedReading":
    """``reading`` with the full stored occurrences of its measurement and
    its established observation."""
    def full(o):
        return _full_by_rowid(conn, load.meta[o.occurrence_id][0], d)
    measurement = full(reading.measurement)
    established = (
        measurement if reading.established.occurrence_id
        == reading.measurement.occurrence_id else full(reading.established))
    return dataclasses.replace(
        reading, measurement=measurement, established=established)


def _unplaced_by_instant(conn, domain_id: int, d: _Dictionary,
                        ) -> "dict[str, list[tuple[int, K.Occurrence]]]":
    """An owed domain's occurrences without a placement row, by instant
    digest (they have no placement key to seek by)."""
    placed = {int(r[0]) for r in conn.execute(
        "SELECT occurrence_rowid FROM codex_quota_placements "
        "WHERE domain_id = ?", (domain_id,))}
    out: "dict[str, list[tuple[int, K.Occurrence]]]" = {}
    for row in conn.execute(_FULL_SELECT + "WHERE domain_id = ?",
                            (domain_id,)).fetchall():
        if int(row[0]) not in placed:
            occ = _full_from_row(row, d)
            out.setdefault(occ.cls.instant_digest(), []).append(
                (int(row[0]), occ))
    return out


def walk_view(conn: sqlite3.Connection, domain: str, key, cls: K.ReadingClass,
              *, memo: "dict | None" = None,
              ) -> "tuple[K.DomainPlacement, list[K.Occurrence]]":
    """The current fold and occurrence set the walk rule reads for one raw
    reading (spec 5.6), from STORED placements and indexed queries only: the
    occurrences at ``key``, those sharing the reading's instant key, and
    those sharing the instant key of any occurrence at ``key`` (the winner's
    match reads them, Q21). Constant work per reading, never a domain load.

    The fold's counted rows are the stored ``counted`` occurrences, each the
    measurement of its key (5.7), so a predecessor names exactly the state
    the materializer holds. A class counted at a key outside this view is
    unseen; the walk then treats it as a contender, which can only make the
    match fail and the decision fall back to evidence.

    An owed domain (the recovery obligation is held) also holds occurrences
    without a placement row; those sharing an instant are read from one scan
    of the domain, kept in ``memo`` (a dict the caller keeps for one read of
    unchanged state) for its later readings."""
    key = (int(key[0]), str(key[1]))
    empty = K.DomainPlacement(domain=domain, counted=(), placement={},
                              conflicts=())
    d = _Dictionary(conn)
    domain_id = d.domain_id(domain, create=False)
    if domain_id is None:
        return empty, []
    pairs: "dict[str, tuple[K.Occurrence, str]]" = {}

    def add(rowid: int, occ: K.Occurrence) -> None:
        if occ.occurrence_id not in pairs:
            pairs[occ.occurrence_id] = (
                occ, _placement_at(conn, domain_id, occ, rowid) or UNPLACED)

    owed = None
    if dirty_revision(conn, domain_id) is not None:
        memo = {} if memo is None else memo
        owed = memo.get(("unplaced", domain_id))
        if owed is None:
            owed = memo[("unplaced", domain_id)] = _unplaced_by_instant(
                conn, domain_id, d)

    def add_instant(instant: str) -> None:
        for (rowid,) in conn.execute(
                "SELECT occurrence_rowid FROM codex_quota_placements "
                "WHERE domain_id = ? AND instant_digest = ?",
                (domain_id, _digest_blob(instant))).fetchall():
            add(int(rowid), _full_by_rowid(conn, int(rowid), d))
        for rowid, occ in (owed or {}).get(instant, ()):
            add(rowid, occ)

    limit_id = d.limit_id(key[1], create=False)
    if limit_id is not None:
        for row in conn.execute(
                _FULL_SELECT + "WHERE domain_id = ? AND line_offset = ? "
                "AND limit_id = ?", (domain_id, key[0], limit_id)).fetchall():
            add(int(row[0]), _full_from_row(row, d))
    add_instant(cls.instant_digest())
    loaded = {cls.instant_digest()}
    for instant in sorted({o.cls.instant_digest() for o, _p in pairs.values()
                           if o.key == key} - loaded):
        add_instant(instant)
    counted = sorted(
        (K.CountedReading(key=o.key, class_digest=o.cls.digest(),
                          measurement=o, established=o)
         for o, placement in pairs.values() if placement == "counted"),
        key=lambda reading: reading.key)
    fold = K.DomainPlacement(
        domain=domain, counted=tuple(counted),
        placement={oid: placement for oid, (_o, placement) in pairs.items()},
        conflicts=())
    return fold, [o for o, _p in pairs.values()]


def read_occurrences(conn: sqlite3.Connection) -> "list[dict]":
    """Every stored occurrence, decoded, with its placement (`UNPLACED`
    without a row) and the file identities of its identity: the read model
    of the store's whole content for audits and tests."""
    d = _Dictionary(conn)
    files: "dict[int, list[str]]" = {}
    for fid, identity_id in conn.execute(
            "SELECT file_identity, identity_id "
            "FROM codex_quota_file_identities ORDER BY 1, 2"):
        files.setdefault(int(identity_id), []).append(fid)
    out = []
    for row in conn.execute(_FULL_SELECT + "ORDER BY occurrence_rowid"
                            ).fetchall():
        occ = _full_from_row(row, d)
        out.append({
            "occurrence": occ, "rowid": int(row[0]),
            "placement": _placement_at(conn, int(row[2]), occ, int(row[0]))
            or UNPLACED,
            "file_identities": tuple(files.get(int(row[3]), ())),
        })
    return out


# --------------------------------------------------------------------------
# the materializer
# --------------------------------------------------------------------------

_ROW_SELECT = (
    "SELECT id, source_root_key, source_path, line_offset, logical_limit_key,"
    " captured_at_utc, observed_slot, window_minutes, used_percent,"
    " resets_at_utc, limit_name, account_key "
    "FROM quota_window_snapshots "
    "WHERE source = 'codex' AND source_path = ? AND source_root_key = ?")

_ROW_INSERT = (
    "INSERT OR IGNORE INTO quota_window_snapshots "
    "(source, source_root_key, source_path, line_offset, captured_at_utc, "
    " observed_slot, logical_limit_key, limit_id, limit_name, window_minutes, "
    " used_percent, resets_at_utc, plan_type, individual_limit_json, "
    " reached_type, observed_model, account_key, canonical_resets_at_utc) "
    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)")


class _Writer:
    """One transaction's materialization state: the decisions oracle, the
    anchor resolver, the conflict-report set, the dictionary and the change
    budget."""

    def __init__(self, conn, *, decisions, anchors, row_anchor, budget,
                 reported_conflicts, quiet, spans, cc, dictionary=None,
                 base=None):
        self.conn = conn
        #: ``total_changes`` when this writer's budget started (#973 A3-2):
        #: the guard reconciles its own count with what SQLite really
        #: changed since, trigger effects included.
        self.base = conn.total_changes if base is None else int(base)
        #: Whether `_spend` also throws on what SQLite really changed. The
        #: bounded materializer admits each operation itself, against
        #: `spent()` and an estimated cost that includes its triggers, so a
        #: trigger effect never throws out of a unit it already admitted.
        self.strict_actual = True
        self.decisions = decisions
        self.anchors = anchors
        self.row_anchor = row_anchor or {}
        self.budget = budget
        self.reported = (reported_conflicts if reported_conflicts is not None
                         else set())
        self.quiet = quiet
        self.spans = spans
        self.cc = cc
        self.dictionary = (dictionary if dictionary is not None
                           else _Dictionary(conn))
        self.changes = 0
        self.row_changes = 0
        #: Rows the anchor resolver relabelled while this writer resolved an
        #: inserted row's anchor (#973 A2-1: C8 counts every change in the
        #: transaction). Counted apart from ``changes``, whose guard is the
        #: placement's own: a relabel is never a reason to throw.
        self.relabels = 0
        self.conflict_bump = False

    def _spend(self, n: int = 1, *, row: bool = False) -> None:
        """Count ``n`` changed rows against the budget; ``row`` marks a
        `quota_window_snapshots` change, the only kind that owes
        finalization or moves the physical sequence."""
        self.changes += n
        if row:
            self.row_changes += n
        # #973 A3-2: the estimate never undercounts what SQLite changed
        # (each snapshot row's ledger, latest-row and evidence triggers).
        actual = (self.conn.total_changes - self.base
                  if self.strict_actual else 0)
        if max(self.changes, actual) > self.budget:
            raise PlacementOverflow(
                f"placement would change more than {self.budget} rows")

    def spent(self) -> int:
        """Rows this writer's budget has spent: its own count (relabels
        included) or what SQLite really changed since it started, whichever
        is larger (A3-2)."""
        return max(self.changes + self.relabels,
                   self.conn.total_changes - self.base)

    def _note(self, root, *moments) -> None:
        if self.cc is None:
            return
        for moment in moments:
            self.cc._extend_codex_touched_span(
                self.spans, root, self.cc._parse_anchor_iso(moment))

    def place(self, load: _DomainLoad, oid: str, placement: str) -> None:
        """Write one occurrence's final placement (counted as one change)."""
        rowid, instant, digest, kind = load.meta[oid]
        _write_placement(self.conn, load.domain_id, instant, digest, rowid,
                         kind, placement)
        self._spend()

    def account_for(self, established: K.Occurrence) -> "tuple[bool, object]":
        """Main's rule (spec 5.4 step 4): the durable range decision at the
        row's position, else the established observation's stamp."""
        stamp = established.payload.get("account")
        if self.decisions is None:
            return False, stamp
        covered, decided = self.decisions.resolve(
            {"payload": dict(established.payload)})
        if not covered:
            return False, stamp
        observed = normalize_account(stamp)
        payload = established.payload
        conflict_key = (payload.get("source_root_key"),
                        payload.get("source_path"))
        if (observed is not None and observed != decided
                and conflict_key not in self.reported):
            self.reported.add(conflict_key)
            if not self.quiet:
                import sys
                print(
                    "[ingest] codex attribution conflict: "
                    f"{payload.get('source_path')}"
                    f"@{payload.get('line_offset')} "
                    "observation stamped "
                    f"{observed} but the durable decision says "
                    f"{decided if decided is not None else 'unattributed'}; "
                    "keeping the decision",
                    file=sys.stderr,
                )
        return True, decided

    def owner_change(self, stored, established: K.Occurrence,
                     ) -> "tuple[bool, object]":
        """``(changes, account)`` for a stored counted row: whether its owner
        differs from `account_for`'s, compared normalized so ``None`` and the
        `unattributed` sentinel never cause a write (spec 5.12).

        A counted row's owner is a function of its occurrences and the
        durable decisions, whatever the stored value (F1): with a decisions
        oracle, an uncovered row takes the established observation's stamp
        exactly as `insert_row` writes it, so an upgraded row and a rebuilt
        one agree. Without one (the walk's writer, which knows no decisions)
        only a covered row could change, and none is covered."""
        covered, account = self.account_for(established)
        if not covered and self.decisions is None:
            return False, account
        return (normalize_account(stored) != normalize_account(account),
                account)

    def _anchor(self, measurement: K.Occurrence) -> "str | None":
        if measurement.occurrence_id in self.row_anchor:
            return self.row_anchor[measurement.occurrence_id]
        if self.anchors is None:
            return None
        p = measurement.payload
        before = self.conn.total_changes
        try:
            anchor = self.anchors.resolve(
                source_root_key=p.get("source_root_key"),
                observed_slot=p.get("observed_slot"),
                logical_limit_key=p.get("logical_limit_key"),
                window_minutes=p.get("window_minutes"),
                resets_at_utc=p.get("resets_at_utc"),
                source_path=p.get("source_path"),
                line_offset=p.get("line_offset"))
            self.anchors.apply_pending_merges()
            self.anchors.mark_file_committed()
            return anchor
        except Exception:  # never fail an ingest over a label
            return None
        finally:
            self.relabels += self.conn.total_changes - before

    def insert_row(self, reading: K.CountedReading) -> bool:
        m, e = reading.measurement, reading.established
        _covered, account = self.account_for(e)
        values = [m.payload.get(col) for col in QUOTA_COLS]
        values[1], values[2] = e.identity
        values[3], values[6] = reading.key
        anchor = self._anchor(m)
        cursor = self.conn.execute(_ROW_INSERT, (*values, account, anchor))
        if cursor.rowcount <= 0:
            return False
        self._spend(row=True)
        self._note(values[1], values[11], anchor)
        return True

    def delete_row(self, row) -> None:
        self.conn.execute("DELETE FROM quota_window_snapshots WHERE id = ?",
                          (row[0],))
        self._spend(row=True)
        self._note(row[1], row[9])

    def refresh_row(self, row, reading: K.CountedReading) -> None:
        """An existing row at a counted key: same instant, so only the used
        percent and the decided account can differ."""
        m = reading.measurement
        sets, params = [], []
        if row[8] != m.payload.get("used_percent"):
            sets.append("used_percent = ?")
            params.append(m.payload.get("used_percent"))
        owner_changes, account = self.owner_change(row[11],
                                                   reading.established)
        if owner_changes:
            sets.append("account_key = ?")
            params.append(account)
        if sets:
            self.conn.execute(
                f"UPDATE quota_window_snapshots SET {', '.join(sets)} "
                "WHERE id = ?", (*params, row[0]))
            self._spend(row=True)
            self._note(row[1], row[9])


def _row_instant(row) -> str:
    return K.reading_class({
        "captured_at_utc": row[5], "observed_slot": row[6],
        "logical_limit_key": row[4], "window_minutes": row[7],
        "used_percent": row[8], "resets_at_utc": row[9],
        "limit_name": row[10]}).instant_digest()


def _existing_rows(conn, occs) -> "dict[tuple, tuple]":
    existing: "dict[tuple, tuple]" = {}
    for root, path in sorted({o.identity for o in occs}):
        for row in conn.execute(_ROW_SELECT, (path, root)):
            existing[((row[1], row[2]), (int(row[3]), row[4]))] = row
    return existing


def _materialize_one(writer: _Writer, domain: str) -> None:
    load = _load_domain(writer.conn, domain, writer.dictionary)
    occs = load.occs
    placed = K.place(domain, occs)
    occupied = {(o.identity, o.key) for o in occs}
    existing = _existing_rows(writer.conn, occs)
    desired = {(r.established.identity, r.key): r for r in placed.counted}
    changes_before = writer.row_changes
    hydrated: "dict[tuple, K.CountedReading]" = {}
    for natural, row in sorted(existing.items()):
        reading = desired.get(natural)
        if reading is not None:
            reading = hydrated[natural] = _hydrated(
                writer.conn, reading, load, writer.dictionary)
            if _row_instant(row) == K.reading_class(
                    reading.measurement.payload).instant_digest():
                continue
        if natural not in occupied:
            continue  # never delete a row no occurrence explains (ruling 3)
        writer.delete_row(row)
        existing.pop(natural)
    for natural, reading in sorted(desired.items()):
        reading = hydrated.pop(natural, None) or _hydrated(
            writer.conn, reading, load, writer.dictionary)
        row = existing.get(natural)
        if row is None:
            writer.insert_row(reading)
        else:
            writer.refresh_row(row, reading)
    for o in occs:
        placement = placed.placement[o.occurrence_id]
        if load.stored.get(o.occurrence_id) != placement:
            writer.place(load, o.occurrence_id, placement)
    before = {oid for oid, p in load.stored.items() if p == "conflict"}
    after = {oid for oid, p in placed.placement.items() if p == "conflict"}
    # The revision also covers a conflict's attributed owner or window
    # (spec 5.9): any stored-row change in a domain that holds a conflict.
    if before != after or (after and writer.row_changes != changes_before):
        writer.conflict_bump = True


def _disputes(conn) -> "list[tuple[int, int, int, bytes]]":
    """Distinct (domain, line offset, limit, class) of the flagged
    disputes, read through the partial conflict index. They are made
    distinct here, over the flagged rows alone, so the read builds no
    temporary structure (#901's plan guard)."""
    return list(dict.fromkeys(tuple(row) for row in conn.execute(
        "SELECT p.domain_id, o.line_offset, o.limit_id, "
        "p.class_digest FROM codex_quota_placements p "
        "JOIN codex_quota_occurrences o "
        "ON o.occurrence_rowid = p.occurrence_rowid "
        "WHERE p.placement = 4")))


def conflict_count(conn) -> int:
    """Unresolved quota disputes, counted by distinct (domain, K, class)
    (spec 5.9): a class counted nowhere and never superseded."""
    return len(_disputes(conn))


def conflict_attributions(conn) -> "dict[tuple, int]":
    """Each unresolved dispute, attributed to the counted reading at its
    losing key (spec 5.9): ``{(source_root_key, logical_limit_key, account,
    source_path, line_offset): disputes}``, with the account normalized
    (``None`` for no account). The counted row is the one stored for an
    occurrence of the counted class at that key; a dispute whose key holds
    no stored counted row (a held obligation) is attributed to nothing."""
    d = _Dictionary(conn)
    out: "dict[tuple, int]" = {}
    for domain_id, offset, limit_id, _class in _disputes(conn):
        at_key = [(int(row[0]), _full_from_row(row, d)) for row in conn.execute(
            _FULL_SELECT + "WHERE domain_id = ? AND line_offset = ? "
            "AND limit_id = ? ORDER BY occurrence_id",
            (domain_id, offset, limit_id)).fetchall()]
        counted = next((o.cls.digest() for rowid, o in at_key
                        if _placement_at(conn, domain_id, o, rowid)
                        == "counted"), None)
        if counted is None:
            continue
        limit = d.limit_text(int(limit_id))
        holders = sorted({o.identity for _r, o in at_key
                          if o.cls.digest() == counted})
        for root, path in holders:
            row = conn.execute(
                "SELECT account_key FROM quota_window_snapshots "
                "WHERE source = 'codex' AND source_path = ? "
                "AND source_root_key = ? AND line_offset = ? "
                "AND logical_limit_key = ? LIMIT 1",
                (path, root, offset, limit)).fetchone()
            if row is None:
                continue
            key = (root, limit, normalize_account(row[0]), path, int(offset))
            out[key] = out.get(key, 0) + 1
            break
    return out


def _bump_conflict_revision(conn) -> None:
    conn.execute(
        "INSERT INTO cache_meta(key, value) VALUES(?, '1') "
        "ON CONFLICT(key) DO UPDATE SET "
        "value = CAST(cache_meta.value AS INTEGER) + 1",
        (CONFLICT_REVISION_KEY,))


def _new_writer(conn, *, decisions, anchors=None, row_anchor=None,
                change_budget=None,
                reported_conflicts=None, quiet=False, dictionary=None,
                base=None):
    if change_budget is None:
        change_budget = K.MAX_CHANGED_ROWS_PER_TXN
    try:
        import _cctally_cache as cc
    except Exception:  # pragma: no cover — sibling unavailable
        cc = None
    return _Writer(conn, decisions=decisions, anchors=anchors,
                   row_anchor=row_anchor, budget=change_budget,
                   reported_conflicts=reported_conflicts, quiet=quiet,
                   spans={}, cc=cc, dictionary=dictionary, base=base)


def _finish(writer: _Writer) -> MaterializeResult:
    if writer.conflict_bump:
        _bump_conflict_revision(writer.conn)
    if writer.row_changes and writer.cc is not None:
        # Journal-only materialization owes model resolution and adoption
        # spans in this same transaction, exactly as main's applier does.
        writer.cc.add_codex_finalization_debt(
            writer.conn, spans=writer.spans,
            model=writer.cc._codex_unresolved_quota_model_exists(writer.conn))
    return MaterializeResult(changed_rows=writer.row_changes,
                             conflict_revision_bumped=writer.conflict_bump)


def materialize_domains(conn: sqlite3.Connection, domains: Iterable[str], *,
                        decisions,
                        change_budget: "int | None" = None,
                        anchors=None, row_anchor=None,
                        reported_conflicts=None,
                        quiet: bool = False) -> MaterializeResult:
    """Place each domain once and apply the keyed difference (insert, delete
    or update) to `quota_window_snapshots`, plus changed placements.

    ``decisions`` resolves the durable account decision for a position
    (``resolve(record) -> (covered, account)``, the journal's attribution
    oracle) or is ``None``. Raises ``PlacementOverflow`` once the transaction
    would exceed ``change_budget`` changed rows; the caller rolls back."""
    writer = _new_writer(conn, decisions=decisions, anchors=anchors,
                         row_anchor=row_anchor, change_budget=change_budget,
                         reported_conflicts=reported_conflicts, quiet=quiet)
    for domain in dict.fromkeys(domains):
        _materialize_one(writer, domain)
    return _finish(writer)


def _refresh_cost(writer: _Writer, row, reading: K.CountedReading) -> int:
    """Whether `refresh_row` would change ``row`` (0 or 1), without writing."""
    if row[8] != reading.measurement.payload.get("used_percent"):
        return 1
    return int(writer.owner_change(row[11], reading.established)[0])


#: A bounded application's disposition (#973 A2-1): the domain is fully
#: applied, or the transaction's budget stopped it at ``resume``.
COMPLETE = "complete"
BUDGET_EXHAUSTED = "budgetExhausted"

#: The operations of one natural-key group, in application order: the row's
#: delete, its insert or refresh, then each occurrence's placement in
#: occurrence-id order. A subcursor names one of them (A2-1).
OP_ROW_DELETE = 0
OP_ROW_WRITE = 1
OP_PLACE = 2
#: #973 A3-2: the rows one operation changes, its triggers included: a
#: snapshot row's insert, delete or refresh moves its ledger, latest-row,
#: anchor-evidence and identity rows too; a placement is one row.
_OP_COST = {OP_ROW_DELETE: 8, OP_ROW_WRITE: 8, OP_PLACE: 1}


@dataclasses.dataclass(frozen=True)
class BoundedApplication:
    """One `materialize_domain_bounded` call's outcome.

    ``resume`` is the subcursor ``(identity, K, operation, occurrence_id)``
    of the first operation NOT applied, or None when the domain is fully
    applied (``disposition`` `COMPLETE`). ``changes`` counts every row the
    call changed: snapshot rows, placements and anchor relabels."""
    result: MaterializeResult
    resume: "tuple | None"
    changes: int
    disposition: str


def _subcursor(value) -> "tuple | None":
    """A stored subcursor as ``((root, path), (offset, limit), op, oid)``.
    A group cursor without an operation resumes at its group's first
    operation, which recomputes by difference and so applies nothing twice."""
    if value is None:
        return None
    identity = (str(value[0][0]), str(value[0][1]))
    key = (int(value[1][0]), str(value[1][1]))
    op = int(value[2]) if len(value) > 2 else OP_ROW_DELETE
    oid = value[3] if len(value) > 3 else None
    return identity, key, op, None if oid is None else str(oid)


@dataclasses.dataclass
class _Prepared:
    """A domain's placement, computed once per unchanged revision (A2-1):
    its payload-free occurrences and the kernel's result over them."""
    load: _DomainLoad
    placed: K.DomainPlacement


def materialize_domain_bounded(conn: sqlite3.Connection, domain: str, *,
                               decisions, change_budget: int,
                               fresh_budget: "int | None" = None,
                               after=None, anchors=None,
                               reported_conflicts=None, quiet: bool = False,
                               memo: "dict | None" = None,
                               revision: "int | None" = None,
                               ) -> BoundedApplication:
    """`materialize_domains` for ONE domain, applied in natural-key order and
    never past ``change_budget`` changed rows (#973 spec 5.7, 5.10, A2-1).

    The placement itself is the kernel's: ``K.place`` over the domain's whole
    occurrence set, exactly as `materialize_domains` computes it. Only the
    application is resumable. Each natural key ``(identity, key)`` is one
    group of operations (its row delete, its insert or refresh, and the
    placements of the occurrences at it), each computed as a difference from
    the stored state, so a resumed unit that re-places the same set finds
    every applied operation already equal and moves on.

    ``change_budget`` is what remains of the CALLER's transaction budget, and
    ``fresh_budget`` (default ``change_budget``) what a fresh transaction
    allows. Every group is checked against the remaining budget, the first
    group of the domain included: a group that does not fit but would fit a
    fresh transaction stops the call before it (`BUDGET_EXHAUSTED`, resume at
    that group), so the caller commits and continues there; a group larger
    than a fresh transaction is split, operation by operation, at a subcursor
    ``(identity, K, operation, occurrence_id)``. Nothing here raises
    ``PlacementOverflow`` for a group's size. ``after`` is a previous call's
    ``resume``.

    ``memo`` (a dict the caller keeps across its units) holds the kernel's
    placement of ONE domain, keyed by the domain and ``revision`` (a hashable
    the caller derives from the domain's dirty revision, which every arrival
    and deletion advances): a later unit of the same unchanged domain reuses
    it instead of loading and placing the whole domain again (A2-1). Its
    stored placements are re-read every unit; nothing else is cached."""
    if fresh_budget is None:
        fresh_budget = change_budget
    writer = _new_writer(conn, decisions=decisions, anchors=anchors,
                         change_budget=change_budget,
                         reported_conflicts=reported_conflicts, quiet=quiet)
    writer.strict_actual = False
    d = writer.dictionary
    memo_key = None if revision is None else (domain, revision)
    prepared = None if memo is None or memo_key is None else memo.get(memo_key)
    if prepared is None:
        load = _load_domain(conn, domain, d)
        prepared = _Prepared(load, K.place(domain, load.occs))
        if memo is not None and memo_key is not None:
            memo.clear()
            memo[memo_key] = prepared
    else:
        load = prepared.load
        rowid_oid = {meta[0]: oid for oid, meta in load.meta.items()}
        load.stored = _stored_placements(conn, load.domain_id, rowid_oid)
    placed = prepared.placed
    occs = load.occs
    stored = load.stored
    at_key: "dict[tuple, list[str]]" = {}
    for o in occs:
        at_key.setdefault((o.identity, o.key), []).append(o.occurrence_id)
    existing = _existing_rows(conn, occs)
    desired = {(r.established.identity, r.key): r for r in placed.counted}
    changes_before = writer.row_changes
    start = _subcursor(after)
    resume = None
    conflict_moved = False
    for natural in sorted(set(existing) | set(desired) | set(at_key)):
        if start is not None and natural < (start[0], start[1]):
            continue
        row = existing.get(natural)
        reading = desired.get(natural)
        if reading is not None:
            reading = _hydrated(conn, reading, load, d)
        delete = (row is not None and natural in at_key and not (
            reading is not None and _row_instant(row) == K.reading_class(
                reading.measurement.payload).instant_digest()))
        ops: "list[tuple[int, str | None]]" = []
        if delete:
            ops.append((OP_ROW_DELETE, None))
        if reading is not None and (row is None or delete or _refresh_cost(
                writer, row, reading)):
            ops.append((OP_ROW_WRITE, None))
        ops.extend((OP_PLACE, oid) for oid in sorted(at_key.get(natural, ()))
                   if stored.get(oid) != placed.placement.get(oid))
        # #973 A3-2: admitted by what the operations really change, their
        # triggers included, against what this unit has really spent.
        room = writer.budget - writer.spent()
        cost = sum(_OP_COST[op] for op, _oid in ops)
        if cost > room and cost <= fresh_budget:
            # Fits a fresh transaction: stop before the group, applying none
            # of it, so the caller commits what it has and resumes here.
            resume = (natural[0], natural[1], ops[0][0], ops[0][1])
            break
        for op, oid in ops:
            if (writer.spent() + _OP_COST[op] > writer.budget
                    and (writer.changes or writer.relabels)):
                # Larger than any transaction: split at this operation (a
                # unit always applies its first one, so it progresses).
                resume = (natural[0], natural[1], op, oid)
                break
            if op == OP_ROW_DELETE:
                writer.delete_row(row)
                row = None
            elif op == OP_ROW_WRITE:
                if row is None:
                    writer.insert_row(reading)
                else:
                    writer.refresh_row(row, reading)
            else:
                writer.place(load, oid, placed.placement[oid])
                if "conflict" in (stored.get(oid), placed.placement[oid]):
                    conflict_moved = True
        if resume is not None:
            break
    # As in `_materialize_one`: the conflict set moved, or a stored row
    # changed in a domain that holds a conflict (its attributed owner or
    # window, spec 5.9). Judged per applied operation, so a split group
    # bumps the revision in whichever unit moves one of its conflicts.
    if conflict_moved or (
            writer.row_changes != changes_before
            and "conflict" in placed.placement.values()):
        writer.conflict_bump = True
    result = _finish(writer)
    # What the unit really changed, finalization debt and triggers included.
    return BoundedApplication(
        result, resume, writer.spent(),
        COMPLETE if resume is None else BUDGET_EXHAUSTED)


# --------------------------------------------------------------------------
# application of one batch: the fast path, then the coalesced recompute
# --------------------------------------------------------------------------

def _fast_path(writer: _Writer, o: K.Occurrence, rowid: int) -> bool:
    """Spec 5.7's constant-work arrivals: a new class at a free key (insert
    its row and its final placement `counted`) or an alias of a class
    counted at a smaller key (its final placement `alias`). Anything else
    returns False and the domain is re-placed whole. Nothing is written
    before the outcome is known, so a fast arrival writes its placement once
    (A2-8)."""
    if o.kind == "transition":
        return False
    conn = writer.conn
    d = writer.dictionary
    domain_id = d.domain_id(o.domain, create=False)
    limit_id = d.limit_id(o.key[1], create=False)
    if domain_id is None or limit_id is None:
        return False
    instant = _digest_blob(o.cls.instant_digest())
    digest = _digest_blob(o.cls.digest())
    # Only a transition reads the instant group (spec 5.5 condition 3), so an
    # instant shared with observations alone leaves a new class at a free key
    # on the fast path. Every probe is an index seek (the partial transition
    # index, the placement key) and nothing is materialized: a rollout whose
    # readings share one instant would otherwise cost memory and work in the
    # size of its whole domain per arrival.
    if conn.execute(
            "SELECT 1 FROM codex_quota_placements WHERE domain_id = ? "
            "AND instant_digest = ? AND kind = 1 "
            "AND occurrence_rowid != ? LIMIT 1",
            (domain_id, instant, rowid)).fetchone() is not None:
        return False
    homes = []
    for (home,) in conn.execute(
            "SELECT occurrence_rowid FROM codex_quota_placements "
            "WHERE domain_id = ? AND instant_digest = ? AND class_digest = ? "
            "AND placement = 0 AND occurrence_rowid != ? LIMIT 2",
            (domain_id, instant, digest, rowid)).fetchall():
        offset, home_limit = conn.execute(
            "SELECT line_offset, limit_id FROM codex_quota_occurrences "
            "WHERE occurrence_rowid = ?", (home,)).fetchone()
        homes.append((int(offset), d.limit_text(int(home_limit))))
    load = _DomainLoad(o.domain, domain_id, [], {o.occurrence_id: (
        rowid, o.cls.instant_digest(), o.cls.digest(), o.kind)}, {})
    if homes or conn.execute(
            "SELECT 1 FROM codex_quota_placements WHERE domain_id = ? "
            "AND instant_digest = ? AND class_digest = ? "
            "AND occurrence_rowid != ? LIMIT 1",
            (domain_id, instant, digest, rowid)).fetchone():
        if len(homes) == 1 and homes[0] < o.key:
            writer.place(load, o.occurrence_id, "alias")
            return True
        return False
    occupied = conn.execute(
        "SELECT 1 FROM codex_quota_occurrences WHERE domain_id = ? "
        "AND line_offset = ? AND limit_id = ? "
        "AND occurrence_rowid != ? LIMIT 1",
        (domain_id, o.key[0], limit_id, rowid)).fetchone()
    if occupied is not None:
        return False
    reading = K.CountedReading(key=o.key, class_digest=o.cls.digest(),
                               measurement=o, established=o)
    if not writer.insert_row(reading):
        return False  # a row no occurrence explains sits there: re-place
    writer.place(load, o.occurrence_id, "counted")
    return True


def _present_is_consistent(writer: _Writer, o: K.Occurrence,
                           rowid: int) -> bool:
    """An already-stored arrival (an idempotent replay). A `counted` one must
    still have its row (a clear may have removed it), and main's replay
    upsert of the decided account still applies to it. One with no
    placement row re-places its domain."""
    domain_id = writer.dictionary.domain_id(o.domain, create=False)
    placement = (None if domain_id is None
                 else _placement_at(writer.conn, domain_id, o, rowid))
    if placement is None:
        return False
    if placement != "counted":
        return True
    stored = writer.conn.execute(
        "SELECT id, source_root_key, source_path, line_offset, "
        "logical_limit_key, captured_at_utc, observed_slot, window_minutes, "
        "used_percent, resets_at_utc, limit_name, account_key "
        "FROM quota_window_snapshots WHERE source = 'codex' "
        "AND source_path = ? AND line_offset = ? AND logical_limit_key = ?",
        (o.identity[1], o.key[0], o.key[1])).fetchone()
    if stored is None:
        return False
    covered, account = writer.account_for(o)
    if not covered:
        # An uncovered owner is the ESTABLISHED observation's stamp, which
        # this arrival need not be (F1): a differing one re-places the domain.
        return not writer.owner_change(stored[11], o)[0]
    if normalize_account(stored[11]) != normalize_account(account):
        writer.conn.execute(
            "UPDATE quota_window_snapshots SET account_key = ? WHERE id = ?",
            (account, stored[0]))
        writer._spend(row=True)
        writer._note(stored[1], stored[9])
    return True


def obligation_held(conn: sqlite3.Connection) -> bool:
    try:
        return conn.execute(
            "SELECT 1 FROM cache_meta WHERE key = ?",
            (OBLIGATION_KEY,)).fetchone() is not None
    except sqlite3.Error:
        return False


def apply_occurrences(conn: sqlite3.Connection, occs, *, decisions,
                      anchors=None, row_anchor=None, file_identity=None,
                      reported_conflicts=None, quiet: bool = False,
                      materialize: bool = True,
                      change_budget: "int | None" = None,
                      defer_on_overflow: bool = False,
                      placement_attempt_rows: "int | None" = None,
                      ) -> MaterializeResult:
    """Store ``occs`` and, unless ``materialize`` is False (a recovery
    obligation is held: their domains become owed work instead), place each
    touched domain once (spec 5.6 "Journal application", 5.7): fast-path
    arrivals take constant work and write their final placement directly,
    any other change re-places its domain whole, and an idempotent
    re-arrival only re-checks its row. Every row this changes counts
    against ``change_budget`` (C8; None: a whole transaction's), the stored
    occurrences and every trigger effect included.

    ``defer_on_overflow`` (#973 A3-2, local deferred placement): an
    occurrence of a domain whose placement is already owed is only stored,
    its domain staying owed (its placement must finish first), and a
    placement that would not fit ``change_budget`` is rolled back to a
    savepoint and its occurrences are stored owed instead
    (`store_occurrences(defer=True)`, at most `DEFERRED_ROWS_WORST` rows
    each, reserved up front). Nothing store-wide is armed: the owed domains
    are the resumable materializer's work, and `deferred` counts the
    occurrences left to it. When even the deferral does not fit
    ``change_budget``, nothing is written and `DeferralOverflow` is raised
    for the caller to commit and continue in a smaller unit (FR1, F9).
    ``placement_attempt_rows`` (optional) caps the placement attempt only,
    never the deferral's reservation."""
    occs = list(occs)
    if change_budget is None:
        change_budget = K.MAX_CHANGED_ROWS_PER_TXN
    if materialize and defer_on_overflow:
        return _apply_or_defer(
            conn, occs, decisions=decisions, anchors=anchors,
            row_anchor=row_anchor, file_identity=file_identity,
            reported_conflicts=reported_conflicts, quiet=quiet,
            change_budget=change_budget,
            placement_attempt_rows=placement_attempt_rows)
    base = conn.total_changes
    dictionary = _Dictionary(conn)
    batch = store_occurrences(conn, occs, dictionary=dictionary,
                              file_identity=file_identity,
                              defer=not materialize)
    if not materialize:
        return MaterializeResult(0, False, len(batch.rejected))
    writer = _new_writer(conn, decisions=decisions, anchors=anchors,
                         row_anchor=row_anchor, change_budget=change_budget,
                         reported_conflicts=reported_conflicts, quiet=quiet,
                         dictionary=dictionary, base=base)
    writer._spend(batch.rows)
    recompute: "list[str]" = []
    done: "set[str]" = set()
    for o in occs:
        if (o.occurrence_id, o.domain, tuple(o.key)) in batch.rejected:
            continue  # inconsistent reuse of an id: never stored (A3-1)
        if o.domain in recompute or o.occurrence_id in done:
            continue
        done.add(o.occurrence_id)
        state = batch.status[o.occurrence_id]
        rowid = batch.rowids[o.occurrence_id]
        if state == "new":
            ok = _fast_path(writer, o, rowid)
        elif state == "gained":
            ok = False  # a new coordinate can change its rank
        else:
            ok = _present_is_consistent(writer, o, rowid)
        if not ok:
            recompute.append(o.domain)
    for domain in recompute:
        _materialize_one(writer, domain)
    return dataclasses.replace(_finish(writer), rejected=len(batch.rejected))


def _owed_domains(conn, domains) -> "set[str]":
    """The domains among ``domains`` whose placement is owed."""
    d = _Dictionary(conn)
    owed: "set[str]" = set()
    for domain in dict.fromkeys(domains):
        domain_id = d.domain_id(domain, create=False)
        if domain_id is not None and dirty_revision(conn, domain_id) is not None:
            owed.add(domain)
    return owed


def _apply_or_defer(conn, occs, *, decisions, anchors, row_anchor,
                    file_identity, reported_conflicts, quiet,
                    change_budget, placement_attempt_rows=None,
                    ) -> MaterializeResult:
    """`apply_occurrences(defer_on_overflow=True)`."""
    owed = _owed_domains(conn, (o.domain for o in occs))
    # A re-arrival already stored with its placement (a journal batch the
    # walk already placed) owes nothing: it is neither reserved for nor
    # deferred, so an idempotent replay never re-owes a placed domain.
    settled = {o.occurrence_id for o in occs if o.domain not in owed
               and stored_placement(conn, o) not in (None, UNPLACED)}
    waiting = [o for o in occs if o.domain in owed]
    placeable = [o for o in occs if o.domain not in owed]
    deferred = list(waiting)
    result = MaterializeResult(0, False)
    # The deferral of everything must still fit when the placement fails.
    reserve = DEFERRED_ROWS_WORST * (len(occs) - len(settled))
    if reserve > int(change_budget):
        # #973 FR1 (F9): storing them owed would itself overrun what the
        # transaction has left. Nothing is written; the caller commits and
        # continues with fewer.
        raise DeferralOverflow(
            f"{len(occs) - len(settled)} occurrences need {reserve} rows; "
            f"{int(change_budget)} remain")
    budget = int(change_budget) - reserve
    if placement_attempt_rows is not None:
        budget = min(budget, int(placement_attempt_rows))
    if placeable and budget > 0:
        conn.execute("SAVEPOINT codex_quota_place_or_defer")
        try:
            result = apply_occurrences(
                conn, placeable, decisions=decisions, anchors=anchors,
                row_anchor=row_anchor, file_identity=file_identity,
                reported_conflicts=reported_conflicts, quiet=quiet,
                change_budget=budget)
        except PlacementOverflow:
            conn.execute("ROLLBACK TO codex_quota_place_or_defer")
            conn.execute("RELEASE codex_quota_place_or_defer")
            deferred.extend(o for o in placeable
                            if o.occurrence_id not in settled)
            result = MaterializeResult(0, False)
        else:
            conn.execute("RELEASE codex_quota_place_or_defer")
    else:
        deferred.extend(o for o in placeable if o.occurrence_id not in settled)
    rejected = result.rejected
    if deferred:
        # A fresh dictionary: a rolled-back insert may sit in the memo.
        batch = store_occurrences(conn, deferred, file_identity=file_identity,
                                  defer=True)
        rejected += len(batch.rejected)
    return dataclasses.replace(result, rejected=rejected,
                               deferred=len(deferred))


def place_or_owe_domains(conn: sqlite3.Connection, domains, *, decisions,
                         anchors=None, quiet: bool = False,
                         change_budget: "int | None" = None,
                         ) -> "MaterializeResult | None":
    """#973 A3-2: place ``domains`` (a file-account decision covers them)
    within ``change_budget``, or owe them to the resumable materializer when
    that does not fit or one of them is owed already. Never arms anything;
    returns the placement's result, or None when the domains were owed."""
    domains = list(dict.fromkeys(domains))
    if not domains:
        return None
    if change_budget is None:
        change_budget = K.MAX_CHANGED_ROWS_PER_TXN
    reserve = len(domains)
    if not _owed_domains(conn, domains) and change_budget - reserve > 0:
        conn.execute("SAVEPOINT codex_quota_place_domains")
        try:
            result = materialize_domains(
                conn, domains, decisions=decisions, anchors=anchors,
                quiet=quiet, change_budget=change_budget - reserve)
        except PlacementOverflow:
            conn.execute("ROLLBACK TO codex_quota_place_domains")
            conn.execute("RELEASE codex_quota_place_domains")
        else:
            conn.execute("RELEASE codex_quota_place_domains")
            return result
    mark_domains_dirty(conn, domains)
    return None


class TransactionBudget:
    """C8 for one outer cache transaction (#973 A3-2): set at its BEGIN and
    carried through every helper that writes in it. What is spent is what
    SQLite really changed since (``total_changes``: trigger effects
    included, a REPLACE's implicit delete excluded, which is why every
    estimate keeps a margin); a savepoint rolled back never gives anything
    back. ``reserve`` keeps room for the transaction's own bookkeeping
    (cursor, frontier, sequence and finalization rows)."""

    def __init__(self, conn: sqlite3.Connection, *,
                 limit: "int | None" = None) -> None:
        self.conn = conn
        self.limit = int(K.MAX_CHANGED_ROWS_PER_TXN if limit is None
                         else limit)
        self.base = conn.total_changes

    @property
    def reserve(self) -> int:
        return bookkeeping_reserve(self.limit)

    def spent(self) -> int:
        return self.conn.total_changes - self.base

    def remaining(self) -> int:
        """What a helper may still change, the bookkeeping reserve kept."""
        return self.limit - self.reserve - self.spent()

    def over(self) -> bool:
        return self.spent() > self.limit


def bookkeeping_reserve(limit: "int | None" = None) -> int:
    """The rows a transaction keeps for its own bookkeeping (A3-2)."""
    limit = int(K.MAX_CHANGED_ROWS_PER_TXN if limit is None else limit)
    return max(16, min(512, limit // 16))


# --------------------------------------------------------------------------
# lookups, owed work and deletion
# --------------------------------------------------------------------------

def domains_for_file_identities(conn: sqlite3.Connection,
                                identities: Iterable[str]) -> "list[str]":
    """The domains whose identities were read under one of these durable
    file identities: the domains a file-account decision covers (Q26)."""
    out: "list[str]" = []
    for identity in dict.fromkeys(i for i in identities if i):
        for (domain,) in conn.execute(
                "SELECT d.domain FROM codex_quota_file_identities f "
                "JOIN codex_quota_identities i "
                "ON i.identity_id = f.identity_id "
                "JOIN codex_quota_domains d ON d.domain_id = i.domain_id "
                "WHERE f.file_identity = ?", (identity,)):
            if domain not in out:
                out.append(domain)
    return out


def mark_domains_dirty(conn: sqlite3.Connection,
                       domains: Iterable[str]) -> int:
    """Owe the placement of these domains (a file-account decision that
    covers them arrived while the recovery obligation is held). Returns the
    rows written."""
    before = conn.total_changes
    d = _Dictionary(conn)
    for domain in dict.fromkeys(domains):
        domain_id = d.domain_id(domain, create=False)
        if domain_id is not None:
            d.mark_dirty(domain_id)
    return conn.total_changes - before


def next_dirty_domain(conn: sqlite3.Connection, after: int = 0,
                      ) -> "tuple[int, str, int] | None":
    """The owed domain after ``after`` in domain-id order, as ``(domain_id,
    domain, revision)``, or None."""
    row = conn.execute(
        "SELECT w.domain_id, d.domain, w.revision "
        "FROM codex_quota_dirty_domains w "
        "JOIN codex_quota_domains d ON d.domain_id = w.domain_id "
        "WHERE w.domain_id > ? ORDER BY w.domain_id LIMIT 1",
        (int(after),)).fetchone()
    return None if row is None else (int(row[0]), str(row[1]), int(row[2]))


def dirty_revision(conn: sqlite3.Connection, domain_id: int) -> "int | None":
    row = conn.execute(
        "SELECT revision FROM codex_quota_dirty_domains WHERE domain_id = ?",
        (int(domain_id),)).fetchone()
    return None if row is None else int(row[0])


def finish_dirty_domain(conn: sqlite3.Connection, domain_id: int,
                        revision: int) -> None:
    """The domain's owed placement is done, unless a later arrival owed it
    again (a newer revision)."""
    conn.execute(
        "DELETE FROM codex_quota_dirty_domains "
        "WHERE domain_id = ? AND revision = ?", (int(domain_id), int(revision)))


def outstanding_placement_work(conn: sqlite3.Connection) -> int:
    """Owed domains plus stored occurrences without a placement row."""
    owed = conn.execute(
        "SELECT COUNT(*) FROM codex_quota_dirty_domains").fetchone()[0]
    unplaced = conn.execute(
        "SELECT (SELECT COUNT(*) FROM codex_quota_occurrences) - "
        "(SELECT COUNT(*) FROM codex_quota_placements)").fetchone()[0]
    return int(owed) + int(unplaced)


def occurrences_at_key(conn: sqlite3.Connection, domain: str, key,
                       ) -> "list[K.Occurrence]":
    """The stored occurrences at one key of a domain, with payloads."""
    d = _Dictionary(conn)
    domain_id = d.domain_id(domain, create=False)
    limit_id = d.limit_id(str(key[1]), create=False)
    if domain_id is None or limit_id is None:
        return []
    return [_full_from_row(row, d) for row in conn.execute(
        _FULL_SELECT + "WHERE domain_id = ? AND line_offset = ? "
        "AND limit_id = ? ORDER BY occurrence_id",
        (domain_id, int(key[0]), limit_id)).fetchall()]


def class_at_key(conn: sqlite3.Connection, occ: K.Occurrence) -> bool:
    """Whether an occurrence of ``occ``'s class is stored at its key."""
    digest = occ.cls.digest()
    return any(o.cls.digest() == digest
               for o in occurrences_at_key(conn, occ.domain, occ.key))


def identity_has_counted(conn: sqlite3.Connection, root: str, path: str, *,
                         kind: str) -> bool:
    """Whether an identity holds a counted occurrence of ``kind``."""
    d = _Dictionary(conn)
    identity_id = d.identity_id(root, path, None, create=False)
    if identity_id is None:
        return False
    domain_id = conn.execute(
        "SELECT domain_id FROM codex_quota_identities WHERE identity_id = ?",
        (identity_id,)).fetchone()[0]
    return conn.execute(
        "SELECT 1 FROM codex_quota_placements p "
        "JOIN codex_quota_occurrences o "
        "ON o.occurrence_rowid = p.occurrence_rowid "
        "WHERE p.domain_id = ? AND p.placement = 0 AND p.kind = ? "
        "AND o.identity_id = ? LIMIT 1",
        (domain_id, KIND_CODES[kind], identity_id)).fetchone() is not None


def _identities_by_path(conn, path: str, root, match_root: bool):
    if match_root:
        return conn.execute(
            "SELECT identity_id, domain_id FROM codex_quota_identities "
            "WHERE source_path = ? AND source_root_key IS ?",
            (path, root)).fetchall()
    return conn.execute(
        "SELECT identity_id, domain_id FROM codex_quota_identities "
        "WHERE source_path = ?", (path,)).fetchall()


def path_holds_conflict(conn: sqlite3.Connection, path: str, *, root=None,
                        match_root: bool = False) -> bool:
    """Whether a flagged dispute belongs to this path's occurrences (every
    root, or ``root`` alone), read through the partial conflict index."""
    for identity_id, domain_id in _identities_by_path(conn, path, root,
                                                      match_root):
        if conn.execute(
                "SELECT 1 FROM codex_quota_placements p "
                "JOIN codex_quota_occurrences o "
                "ON o.occurrence_rowid = p.occurrence_rowid "
                "WHERE p.domain_id = ? AND p.placement = 4 "
                "AND o.identity_id = ? LIMIT 1",
                (domain_id, identity_id)).fetchone() is not None:
            return True
    return False


def any_conflict(conn: sqlite3.Connection) -> bool:
    return conn.execute(
        "SELECT 1 FROM codex_quota_placements WHERE placement = 4 LIMIT 1"
    ).fetchone() is not None


def _tail_signature(o: K.Occurrence) -> bytes:
    """Verify the domain, identity, key, full payload and transition inputs.

    The walk omits a missing account. Rebuild normalizes that same journal
    observation to the unattributed sentinel. Compare them as the same
    account (spec 5.12), keeping both original payloads and ids unchanged.
    """
    payload = dict(o.payload)
    if normalize_account(payload.get("account")) is None:
        payload.pop("account", None)
    return _digest_blob(K.payload_digest({
        "domain": o.domain, "kind": o.kind, "payload": payload,
        "predecessor": o.predecessor and dataclasses.asdict(o.predecessor),
        "certificate": o.certificate and dataclasses.asdict(o.certificate),
    }))


def retain_tail_evidence(scratch, surviving):
    """Preserve the first retained coordinate, including a later re-append."""
    for o in surviving:
        key = encode_occurrence_id(o.occurrence_id)
        signature = _tail_signature(o)
        if not scratch.execute(
                "INSERT OR IGNORE INTO retained VALUES (?, ?, ?, ?)",
                (key, signature, *o.coordinate)).rowcount:
            previous = scratch.execute(
                "SELECT signature FROM retained WHERE oid = ?", (key,)).fetchone()
            if previous[0] != signature:
                raise ValueError("conflicting retained quota occurrence")


def journal_tail_changes(conn, scratch, surviving):
    """Stage the difference on disk outside both writer flocks.

    Legacy and cache-only occurrences have independent provenance. A
    restart rediscovers only the changes still owed by the current cache.
    """
    scratch.execute(
        "CREATE TABLE retained (oid BLOB PRIMARY KEY, signature BLOB, "
        "segment TEXT, position INTEGER) WITHOUT ROWID")
    retain_tail_evidence(scratch, surviving)
    scratch.execute(
        "CREATE TABLE candidates (domain TEXT, oid BLOB, signature BLOB, "
        "segment TEXT, position INTEGER, PRIMARY KEY(domain, oid)) WITHOUT ROWID")
    d = _Dictionary(conn)
    for row in conn.execute(_FULL_SELECT + "WHERE kind IN (0, 1, 2)"):
        o = _full_from_row(row, d)
        signature = _tail_signature(o)
        retained = scratch.execute(
            "SELECT signature, segment, position FROM retained WHERE oid = ?",
            (row[1],)).fetchone()
        if retained is not None:
            if retained[0] != signature:
                raise ValueError("ambiguous quota occurrence provenance")
            if o.coordinate == retained[1:]:
                continue
        elif o.coordinate is None:
            raise ValueError("journal quota occurrence has no source coordinate")
        scratch.execute(
            "INSERT INTO candidates VALUES (?, ?, ?, ?, ?)",
            (o.domain, row[1], signature, *(o.coordinate or (None, None))))


def journal_tail_units(scratch):
    """Each correction costs at most one trigger-inclusive row deletion,
    its placement and occurrence, and a dirty domain. Keep C8 bookkeeping
    room. Even a single domain can be split across these units.
    """
    limit = K.MAX_CHANGED_ROWS_PER_TXN
    size = max(1, (limit - bookkeeping_reserve(limit))
               // (_OP_COST[OP_ROW_DELETE] + 3))
    rows = scratch.execute(
        "SELECT domain, oid, signature, segment, position FROM candidates "
        "ORDER BY domain, oid")
    batch = rows.fetchmany(size)
    if not batch:
        yield [], True  # still invalidate stale coverage and resume positions
    while batch:
        following = rows.fetchmany(size)
        yield batch, not following
        batch = following


def reconcile_journal_tail(conn, scratch, batch, *, decisions, anchors):
    """Recheck a bounded unit against the live domains under both flocks.

    Remove a counted row only while the previous placement still explains
    its class. Once the last occurrence vanishes, ordinary placement leaves
    unexplained rows alone. The transaction owes every changed domain to
    the existing resumable placement sweep before coverage can be minted.
    """
    writer = _new_writer(conn, decisions=decisions, anchors=anchors, quiet=True)
    changes = {}
    for domain, key, signature, segment, position in batch:
        retained = scratch.execute(
            "SELECT signature, segment, position FROM retained WHERE oid = ?",
            (key,)).fetchone()
        if retained is not None and retained[0] != signature:
            raise ValueError("ambiguous later quota occurrence")
        old = None if segment is None else (segment, position)
        new = None if retained is None else retained[1:]
        if old != new:
            changes.setdefault(domain, {})[decode_occurrence_id(key)] = (
                signature, old, new)
    for domain, candidates in changes.items():
        load = _load_domain(conn, domain, writer.dictionary)
        corrected = {}
        for oid, (signature, old, new) in candidates.items():
            if oid not in load.meta:
                continue  # another writer already removed this occurrence
            live = _full_by_rowid(conn, load.meta[oid][0], writer.dictionary)
            if signature != _tail_signature(live):
                raise ValueError("quota evidence changed during journal repair")
            if new is not None and live.coordinate == new:
                continue
            if live.coordinate != old:
                raise ValueError("quota coordinate changed during journal repair")
            corrected[oid] = new
        if not corrected:
            continue
        dropped = {oid for oid, coord in corrected.items() if coord is None}
        if dropped:
            # An earlier unit may have removed an alias's winner without
            # moving the physical rows yet. Only the persisted counted
            # measurement explains a row until the final placement sweep.
            existing = _existing_rows(conn, load.occs)
            keys = {o.key for o in load.occs if o.occurrence_id in dropped}
            affected = {o.occurrence_id: o for o in load.occs if o.key in keys}
            for oid, measurement in affected.items():
                if load.stored[oid] != "counted":
                    continue
                # A transition supplies the class but keeps the established
                # observation's identity, including its original path.
                owner = measurement
                chain = {oid}
                while owner.predecessor is not None:
                    pred = owner.predecessor
                    prior = affected.get(pred.record_id)
                    if (prior is None or pred.record_id in chain
                            or prior.key != measurement.key
                            or prior.cls.digest() != pred.class_digest
                            or prior.cls.instant_digest() != measurement.cls.instant_digest()
                            or load.stored[pred.record_id] not in ("superseded", "alias")):
                        break
                    owner = prior
                    chain.add(pred.record_id)
                if chain.isdisjoint(dropped):
                    continue
                row = existing.get((owner.identity, measurement.key))
                if row is None:
                    continue
                actual = K.reading_class({
                    "captured_at_utc": row[5], "observed_slot": row[6],
                    "logical_limit_key": row[4], "window_minutes": row[7],
                    "used_percent": row[8], "resets_at_utc": row[9],
                    "limit_name": row[10]})
                if actual.digest() != measurement.cls.digest():
                    raise ValueError("unexplained quota row at vanished key")
                writer.delete_row(row)
        for oid, coord in corrected.items():
            rowid, instant, digest, _ = load.meta[oid]
            if coord is None:
                if load.stored[oid] == "conflict":
                    writer.conflict_bump = True
                conn.execute(
                    "DELETE FROM codex_quota_placements WHERE domain_id = ? "
                    "AND instant_digest = ? AND class_digest = ? "
                    "AND occurrence_rowid = ?",
                    (load.domain_id, _digest_blob(instant), _digest_blob(digest), rowid))
                conn.execute(
                    "DELETE FROM codex_quota_occurrences WHERE occurrence_rowid = ?",
                    (rowid,))
            else:
                conn.execute(
                    "UPDATE codex_quota_occurrences SET segment_id = ?, "
                    "coord_offset = ? WHERE occurrence_rowid = ?",
                    (writer.dictionary.segment_id(coord[0]), coord[1], rowid))
        writer.dictionary.mark_dirty(load.domain_id)
    return _finish(writer)


def delete_path_occurrences(conn: sqlite3.Connection, path: str, *,
                            root=None, match_root: bool = False) -> int:
    """Delete a path's occurrences (every root, or ``root`` alone) and their
    placements, for the destructive mode of a file reset (C15). The
    dictionaries keep their values. Returns the rows changed."""
    before = conn.total_changes
    dictionary = _Dictionary(conn)
    for identity_id, domain_id in _identities_by_path(conn, path, root,
                                                      match_root):
        rowids = {int(r[0]) for r in conn.execute(
            "SELECT occurrence_rowid FROM codex_quota_occurrences "
            "WHERE domain_id = ? AND identity_id = ?",
            (domain_id, identity_id))}
        if not rowids:
            continue
        doomed = [row for row in conn.execute(
            "SELECT instant_digest, class_digest, occurrence_rowid "
            "FROM codex_quota_placements WHERE domain_id = ?",
            (domain_id,)).fetchall() if int(row[2]) in rowids]
        conn.executemany(
            "DELETE FROM codex_quota_placements WHERE domain_id = ? "
            "AND instant_digest = ? AND class_digest = ? "
            "AND occurrence_rowid = ?",
            [(domain_id, *row) for row in doomed])
        conn.execute(
            "DELETE FROM codex_quota_occurrences "
            "WHERE domain_id = ? AND identity_id = ?",
            (domain_id, identity_id))
        # The domain's set changed. #973 FR1 (F10): while it still holds
        # occurrences (another spelling of a shared archive domain) its
        # placement is owed, so a reading the deleted spelling held counted
        # is promoted on its survivor; an owed domain's resumable placement
        # starts over (its memoized placement named the deleted rows).
        if conn.execute(
                "SELECT 1 FROM codex_quota_occurrences WHERE domain_id = ? "
                "LIMIT 1", (domain_id,)).fetchone() is not None:
            dictionary.mark_dirty(domain_id)
        else:
            conn.execute(
                "UPDATE codex_quota_dirty_domains SET revision = revision + 1 "
                "WHERE domain_id = ?", (domain_id,))
    return conn.total_changes - before


def clear_store(conn: sqlite3.Connection) -> None:
    """Empty the occurrence store, its dictionaries and owed work (a
    destructive clear: the journal re-derives every journal kind)."""
    conn.execute("DELETE FROM codex_quota_placements")
    conn.execute("DELETE FROM codex_quota_occurrences")
    conn.execute("DELETE FROM codex_quota_dirty_domains")
    conn.execute("DELETE FROM codex_quota_file_identities")
    conn.execute("DELETE FROM codex_quota_identities")
    conn.execute("DELETE FROM codex_quota_domains")
    conn.execute("DELETE FROM codex_quota_limit_keys")
    conn.execute("DELETE FROM codex_quota_segments")
    # The rejected record goes with the store; a replay rejects it again.
    conn.execute("DELETE FROM cache_meta WHERE key = ?", (INCONSISTENT_KEY,))
