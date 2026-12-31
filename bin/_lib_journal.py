"""Pure journal kernel — line codec, identity, segment naming/order, tail scan.

The durable-truth journal (design spec
docs/superpowers/specs/2026-07-22-db-journal-redesign-design.md §4) stores one
compact JSON object per line in monthly segments. This module owns everything
about that format that is *pure*: encoding/decoding a line, deriving the stable
`id` for every line class, naming and canonically ordering segments, and
scanning a file's tail for the last complete line (torn-tail repair support).

I/O-free by construction — stdlib only (`json`, `hashlib`, `datetime`), no
imports from `_cctally_*`, no filesystem or lock access. The append/ingest I/O
lives in `bin/_cctally_journal.py`; the durability discipline that consumes
`valid_tail_offset`/`journal_high_water` lives there.

Line format (spec §4.2), additive-evolution — readers tolerate unknown keys
and unknown `t` values:

    {"v":1,"t":"obs","id":"o:…","at":"…Z","src":"…","provider":"…","payload":{…}}
    {"v":1,"t":"op","id":"o:…","at":"…Z","src":"record-credit","payload":{…}}
    {"v":1,"t":"evt","id":"<natural-key>","rev":0,"at":"…Z","src":"ingest","payload":{"kind":…}}

- `id`: obs/op carry a content digest over (t, at, src[, provider], payload);
  bootstrap-exported lines use `b:<table>:<rowid>`; evt lines carry their target
  table's full natural key with logical-id FK refs (spec §4.2 FK rule).
- `rev`: evt revision, default 0; completed correction batches select the
  highest non-conflicting revision per id before fold (#372 Task A).
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import sys
from dataclasses import dataclass

import _lib_account_protocol
import _lib_claude_attribution

LINE_VERSION = 1

SEGMENT_PREFIX = "observations-"
BOOTSTRAP_PREFIX = "bootstrap-"


class JournalProtocolError(ValueError):
    """A known journal record violates the revision/correction protocol."""


@dataclass(frozen=True)
class EffectiveEvent:
    """The selected state for one opaque logical event id."""

    event_id: str
    rev: int
    status: str
    content_hash: str
    batch_id: str | None
    record: dict | None
    sequence: int


@dataclass(frozen=True)
class EventConflict:
    """A divergent same-revision group, quarantined rather than fatal (#374).

    Two lines carrying the SAME `(id, rev)` but different content are a protocol
    violation the append-only journal cannot un-write: a live cycle that appends
    its evt and then aborts before the transactional `journal_id` stamp leaves
    the divergent line on disk forever. Raising on read wedged every subsequent
    `rebuild_stats_index`, which is the epoch-1002 release blocker. The selector
    now records the group here and falls through to the lowest-sequence
    provisional winner, so the index is complete and usable while the ambiguity
    is REPORTED rather than silently guessed at. `db rederive` resolves it by
    superseding the group at `rev + 1`.
    """

    event_id: str
    rev: int
    content_hashes: tuple          # every distinct hash in the group, sorted
    selected_hash: str             # the provisional (lowest-sequence) winner

    def to_dict(self) -> dict:
        """camelCase, JSON-serializable — the `journalConflicts` wire shape."""
        return {
            "eventId": self.event_id,
            "revision": self.rev,
            "contentHashes": list(self.content_hashes),
            "selectedHash": self.selected_hash,
        }


@dataclass(frozen=True)
class ProtocolViolation:
    """One structural correction-batch violation with bounded identity evidence.

    Unlike an :class:`EventConflict`, no provisional action is selected. The
    whole batch is tainted and omitted. ``evidence`` is an immutable tuple of at
    most eight scalar key/value pairs so diagnostics can identify the exact
    journal state without echoing arbitrary payloads.
    """

    batch_id: str
    kind: str
    evidence: tuple[tuple[str, object], ...]

    def __post_init__(self) -> None:
        if (
            not self.batch_id
            or not self.kind
            or not 1 <= len(self.evidence) <= 8
            or len({key for key, _value in self.evidence}) != len(self.evidence)
            or any(
                not isinstance(key, str)
                or not key
                or type(value) not in {int, str}
                for key, value in self.evidence
            )
        ):
            raise ValueError("protocol violation evidence must be bounded scalars")

    @property
    def fingerprint(self) -> str:
        """Stable identity for Task B's exact append-only acknowledgement."""
        return _sha256_canonical(
            {
                "batchId": self.batch_id,
                "kind": self.kind,
                "evidence": dict(self.evidence),
            }
        )

    def to_dict(self) -> dict:
        """Stable camelCase JSON wire shape."""
        return {
            "batchId": self.batch_id,
            "kind": self.kind,
            "evidence": dict(self.evidence),
            "fingerprint": self.fingerprint,
        }


@dataclass(frozen=True)
class AcknowledgedProtocolViolation:
    """One exact tainted-batch violation plus its durable operator audit."""

    violation: ProtocolViolation
    audit_id: str
    journal_high_water: tuple[str, int]
    journal_prefix_hash: str

    @property
    def batch_id(self) -> str:
        return self.violation.batch_id

    @property
    def kind(self) -> str:
        return self.violation.kind

    @property
    def fingerprint(self) -> str:
        return self.violation.fingerprint

    def to_dict(self) -> dict:
        return {
            **self.violation.to_dict(),
            "auditId": self.audit_id,
            "journalHighWater": {
                "segment": self.journal_high_water[0],
                "offset": self.journal_high_water[1],
            },
            "journalPrefixHash": self.journal_prefix_hash,
        }


@dataclass(frozen=True)
class EffectiveSelection:
    """Active fold records plus active/tombstoned metadata keyed by event id.

    `conflicts` (#374) is additive and defaults to empty: the quarantined
    same-revision groups whose `rev` equals the WINNING revision for their event
    id. A group a completed correction batch has superseded at a higher revision
    reports nothing — that filter is what makes `db rederive` a real remedy.
    """

    active: list[dict]
    by_id: dict[str, EffectiveEvent]
    completed_batches: frozenset[str]
    conflicts: tuple = ()
    protocol_violations: tuple = ()
    acknowledged_protocol_violations: tuple = ()


# --------------------------------------------------------------------------
# line codec
# --------------------------------------------------------------------------

def _canonical_json(obj: dict) -> str:
    """Deterministic compact JSON: sorted keys, no separator whitespace,
    non-ASCII preserved literally. The single serialization shape used for
    both the on-disk line and the content digest, so an id recomputed from a
    decoded line matches the id computed at write time."""
    return json.dumps(obj, separators=(",", ":"), sort_keys=True, ensure_ascii=False)


def encode_line(record: dict) -> bytes:
    """Canonical compact JSON for ``record`` plus a trailing ``\\n`` (UTF-8)."""
    return _canonical_json(record).encode("utf-8") + b"\n"


def decode_line(raw: bytes) -> dict | None:
    """Decode one journal line. Returns the dict, or ``None`` on ANY parse or
    shape failure — the line must be a JSON object carrying a string ``t``.

    ``None`` is how the ingester distinguishes a malformed line (skip + count,
    spec §4.4) from a real record; it never raises on bad input."""
    try:
        obj = json.loads(raw)
    except (ValueError, TypeError):
        return None
    if not isinstance(obj, dict):
        return None
    if not isinstance(obj.get("t"), str):
        return None
    return obj


#: Strings up to this many characters are interned by `compact_retained`.
#: Keys, kinds, sources, account keys, ids and timestamps fall under it; a
#: long free-text value is rare enough that sharing it would buy nothing.
COMPACT_INTERN_MAX_CHARS = 64


def compact_retained(value):
    """An equal copy of a decoded record whose keys and string values of at
    most `COMPACT_INTERN_MAX_CHARS` characters are ``sys.intern``ed (#997 D15).

    CPython's JSON decoder shares keys only within one ``loads`` call, so
    every record a pass retains carries its own copy of every key and every
    repeated short value: 381 k retained records took 0.83 GB decoded and
    0.375 GB compacted on the maintainer's copy. Recursive through ``dict``
    and ``list``; every other value (numbers, booleans, ``None``, long
    strings) is shared unchanged. The result is a NEW record with new
    containers, so equality, hashing, canonical encoding and mutation behave
    exactly as on the plain record; only the object identity of equal strings
    changes, and no consumer compares strings by identity.

    Apply it immediately after decoding, before any consumer holds a
    reference, so an identity check such as the rederive reader's
    ``records[index] is record`` only ever sees the compacted object.
    """
    return _compact(value)


def _compact(value, _intern=sys.intern):
    kind = type(value)
    if kind is dict:
        return {
            (_intern(key) if type(key) is str else key): _compact(item)
            for key, item in value.items()
        }
    if kind is list:
        return [_compact(item) for item in value]
    if kind is str and len(value) <= COMPACT_INTERN_MAX_CHARS:
        return _intern(value)
    return value


# --------------------------------------------------------------------------
# identity
# --------------------------------------------------------------------------

def content_id(record_sans_id: dict) -> str:
    """Content digest id for an obs/op line: ``"o:" + sha256(canonical)[:16]``.

    ``record_sans_id`` is the identity-bearing subset — for obs/op that is
    ``{t, at, src[, provider], payload}`` (no ``v``, no ``id``). Stable under
    key insertion order (canonical JSON sorts keys), so re-deriving the id from
    a decoded line reproduces it (spec §4.2)."""
    digest = hashlib.sha256(_canonical_json(record_sans_id).encode("utf-8")).hexdigest()
    return "o:" + digest[:16]


def bootstrap_id(table: str, rowid: int) -> str:
    """Stable id for a row exported at cutover: ``b:<table>:<legacy rowid>``.
    Stable across cutover re-runs, which is what makes double-fold idempotent
    (spec §8)."""
    return f"b:{table}:{rowid}"


def reusable_bootstrap_name(candidate_digest, candidate_size, existing):
    """The already-published bootstrap segment a cutover may reuse verbatim.

    `existing` is `(name, byte_length_or_None, sha256_hex_or_None)` for EVERY
    published segment the caller found. A `None` digest means the caller did not
    read that segment, which it does only when the length already differs; a
    `None` length means it could not stat the file at all. Neither can match, and
    reporting the segment anyway is required — see the ordering rule below.

    Reuse requires the CANONICALLY NEWEST bootstrap to be the exact match, on
    both length and digest. A crash-after-rename retry re-exports byte-identical
    lines, so reusing that orphan makes the retry idempotent on disk instead of
    only idempotent on fold (#496 S5 §3), and timestamps increase monotonically,
    so the orphan an immediately-prior attempt left IS the newest bootstrap.

    Reusing an older match instead would stamp the cursor behind a bootstrap the
    cursor does not cover, and the next ingest would fold that stale bootstrap's
    records into stats.db. Writing a fresh segment invokes the caller's
    monotonic name selector, which compares wall time with the published
    bootstrap set and mints after the canonically newest segment when the clock
    moved backwards (#509).

    Returns None when the newest bootstrap does not match, which covers the
    ordinary first-cutover path, the genuinely-differing-export path, and the
    stale-match path alike.
    """
    bootstraps = [
        (name, size, digest)
        for name, size, digest in existing
        if name.startswith(BOOTSTRAP_PREFIX)
    ]
    if not bootstraps:
        return None
    name, size, digest = max(
        bootstraps, key=lambda entry: segment_sort_key(entry[0]))
    if size is None or digest is None:
        return None
    if size == candidate_size and digest == candidate_digest:
        return name
    return None


def evt_id(kind: str, *parts: object) -> str:
    """Natural-key id for an evt line: ``"<kind>:" + ":".join(str(p) …)``.

    Each caller passes its target table's full UNIQUE-constraint components,
    with any DB-assigned integer FK replaced by the *logical id* of the
    referenced record (spec §4.2). e.g.
    ``evt_id("pm", week_start_at, reset_segment_logical_id, pct)``."""
    return f"{kind}:" + ":".join(str(p) for p in parts)


#: The literal that separates the two `week_reset_events` identity shapes. It
#: cannot collide with a legacy tuple part, because both legacy parts are ISO
#: timestamps.
WEEK_RESET_ORIGIN_MARKER = "origin"


def week_reset_identity_parts(account_key, old_week_end_at, new_week_end_at,
                              origin_observation_id):
    """The ordered natural-key id parts for one `week_reset_events` row.

    #750 S3 §1.1. Identity on that table is DUAL-SHAPED, because epoch 1013
    gives new rows an `origin_observation_id` while every retained row has
    none:

    * a non-null origin returns ``(account_key, "origin", origin)``, which
      `evt_id` spells ``wr:<account>:origin:o:<hex>`` and which matches the
      partial unique index over `(account_key, origin_observation_id)`;
    * a null origin returns the legacy tuple
      ``(account_key, old_week_end_at, new_week_end_at)``, keeping the exact
      ``wr:<account>:<old>:<new>`` spelling that already-journaled milestone
      references name, and matching the partial unique index that governs
      origin-null rows.

    This is the ONE producer of those parts. `_build_harvest_evt` derives both
    the evt id and the `ctx.suppression_map` lookup key from it, and
    `_fire_in_place_credit` writes the map under the same key, so the SQL
    identity and the journal identity cannot drift apart. Two call sites
    computing the parts separately is precisely how a destructive effect would
    stop riding its own event.

    An empty string is treated as no origin: a NULL column that has round-
    tripped through a payload can arrive that way, and an id built on it would
    be neither shape.
    """
    if origin_observation_id:
        return (account_key, WEEK_RESET_ORIGIN_MARKER, origin_observation_id)
    return (account_key, old_week_end_at, new_week_end_at)


def effects_payload_digest(payload: dict, refs: dict | None = None) -> str:
    """A 16-hex digest over an effects-only evt payload, for its id.

    An evt id must discriminate every payload a family can emit under it,
    because two different payloads sharing one id classify as
    `CLASSIFY_CONFLICT` and the second is never appended. For most families
    the natural key already does that. `weekly_credit_effects` emitted by the
    refused-insert recovery cannot: its `suppression` list is whatever
    poisoned snapshots exist when the DELETE runs, so one originating
    observation can legitimately produce two different removals, and the
    second would be withheld and left as an inline-only effect a rebuild
    undoes. Folding this digest into the id makes each distinct removal its
    own event while a genuine byte-identical replay still collapses to the
    duplicate the journal already tolerates.

    The digest covers the EFFECTIVE payload, formed the way `emit_model_a`
    forms the line it writes (`_cctally_journal.py:4476`): a copy of `columns`
    updated with `refs` when `refs` is non-empty. Digesting `columns` alone
    would let two events differing only in their refs collide on one id, and
    the second would then classify as a conflict and be withheld — leaving its
    destructive effect applied inline and undone by the next rebuild.

    The hashed bytes are unchanged when `refs` is absent or empty, which is what
    makes this a straight edit rather than a versioned digest: the only
    production caller passes no refs (`_cctally_record.py:3575`), so no retained
    identity moves. An unconditional `{columns, refs}` envelope was rejected for
    exactly that reason — it would change every existing digest.

    The digest is over the canonical JSON, so it is stable under key order.
    Reproducing it from a decoded line takes one step: the input is the payload
    the emitter passes as `columns`, and `make_evt` adds the `kind` fold
    discriminator to the payload AFTERWARDS, so a reader must drop `kind`
    before re-digesting.
    """
    effective = payload
    if refs:
        effective = dict(payload)
        effective.update(refs)
    return hashlib.sha256(
        _canonical_json(effective).encode("utf-8")).hexdigest()[:16]


# --------------------------------------------------------------------------
# fully-formed line records
# --------------------------------------------------------------------------

_WRITER_GENERATION = _lib_account_protocol.PROTOCOL_GENERATION
_WPG = _lib_account_protocol.WRITER_GENERATION_KEY
#: #797/#823/#840 (spec 4.6 B1): the protocol revision stamp, transport
#: metadata exactly like ``wpg``.
_WRITER_REVISION = _lib_account_protocol.PROTOCOL_REVISION
_WPR = _lib_account_protocol.REVISION_KEY
#: #1019/#1014 (spec 4.7 C1): the successor revision stamp, transport
#: metadata exactly like ``wpg`` and ``wpr`` and part of the same content-id
#: core, so 1.116.1 re-derives a current record's id unchanged.
_WRITER_SUCCESSOR = _lib_account_protocol.SUCCESSOR_REVISION
_WPX = _lib_account_protocol.SUCCESSOR_REVISION_KEY
#: ``writer_revision`` default: the current revision when the record carries
#: the current writer generation, none for a previous release's shape.
#: ``writer_successor`` default: the successor revision when the record
#: carries a protocol revision, none otherwise.
_REVISION_DEFAULT = object()


def _writer_core(core: dict, writer_generation, writer_revision,
                 writer_successor=_REVISION_DEFAULT) -> None:
    if writer_generation is not None:
        core[_WPG] = writer_generation
    if writer_revision is _REVISION_DEFAULT:
        writer_revision = (None if writer_generation is None
                           else _WRITER_REVISION)
    if writer_revision is not None:
        core[_WPR] = writer_revision
    if writer_successor is _REVISION_DEFAULT:
        writer_successor = (None if writer_revision is None
                            else _WRITER_SUCCESSOR)
    if writer_successor is not None:
        core[_WPX] = writer_successor


def make_obs(at: str, src: str, provider: str, payload: dict,
             account: str | None = None, *,
             writer_generation: str | None = _WRITER_GENERATION,
             writer_revision=_REVISION_DEFAULT,
             writer_successor=_REVISION_DEFAULT) -> dict:
    """Build a complete ``obs`` line record (raw capture; canonicalization is
    derivation-time, never baked into the stored line — spec §4.2).

    ``account`` (#341) is the account_key stamp, a top-level sibling of
    ``provider``. It is emitted ONLY when supplied, so a pre-epic / single-account
    writer that passes nothing produces a byte-identical line (and a byte-stable
    content id). When supplied it participates in the content id, so two obs that
    differ only by account are distinct records.

    ``writer_generation`` (#825/#832) is the top-level ``wpg`` stamp naming the
    writing protocol. It is part of the content-id core, so a current record and
    a previous-release record of the same capture are distinct lines. ``None``
    builds the previous release's exact shape (a validator re-deriving a
    retained pre-stamp record, or a test simulating an old writer).

    ``writer_revision`` (#797/#823/#840 spec 4.6 B1) is the top-level ``wpr``
    protocol revision, also part of the content-id core. It defaults to the
    current revision for a current-generation record and to none for a
    previous release's shape; ``None`` with the current generation builds
    the revision-1 (#825) shape.

    ``writer_successor`` (#1019/#1014 spec 4.7 C1) is the top-level ``wpx``
    successor revision, also part of the content-id core. It defaults to the
    successor revision for a record carrying a protocol revision; ``None``
    with the current revision builds the revision-2 (1.116.x) shape."""
    core = {"t": "obs", "at": at, "src": src, "provider": provider, "payload": payload}
    if account is not None:
        core["account"] = account
    _writer_core(core, writer_generation, writer_revision, writer_successor)
    return {"v": LINE_VERSION, **core, "id": content_id(core)}


#: #1145 S2 spec 6.5: the payload kind and producer of a journaled
#: Antigravity quota receipt (the body is `_lib_antigravity_quota`'s
#: receipt). Admission names the family by this kind; the stats fold reads
#: it.
ANTIGRAVITY_RECEIPT_KIND = "antigravity_quota_receipt"
ANTIGRAVITY_RECEIPT_SRC = "antigravity-statusline"
#: #1260 spec 1: the event of a reset that the live ingest found in an
#: Antigravity quota window, and the op that adds, removes or restores one.
ANTIGRAVITY_RESET_KIND = "antigravity_quota_reset"
ANTIGRAVITY_RESET_CORRECTION_KIND = "antigravity_quota_reset_correction"


def make_antigravity_receipt_obs(receipt: dict) -> dict:
    """The one ``obs`` line that journals an Antigravity quota receipt
    (spec 6.5): stamped at the receipt's capture time, with the top-level
    ``account`` equal to the receipt's ``account_key`` (``unattributed``
    included). The fold excludes any record where the two disagree."""
    return make_obs(
        at=receipt["captured_at"], src=ANTIGRAVITY_RECEIPT_SRC,
        provider="antigravity", account=receipt["account_key"],
        payload={"kind": ANTIGRAVITY_RECEIPT_KIND, **receipt})


def make_op(at: str, src: str, payload: dict, *,
            writer_generation: str | None = _WRITER_GENERATION,
            writer_revision=_REVISION_DEFAULT,
            writer_successor=_REVISION_DEFAULT) -> dict:
    """Build a complete ``op`` (operator record) line — no ``provider``.
    ``writer_generation``, ``writer_revision`` and ``writer_successor`` as in
    ``make_obs``."""
    core = {"t": "op", "at": at, "src": src, "payload": payload}
    _writer_core(core, writer_generation, writer_revision, writer_successor)
    return {"v": LINE_VERSION, **core, "id": content_id(core)}


def prepare_record(record: dict) -> dict:
    """The single shared preparation step both append APIs apply (#825/#832
    spec 5.1): return ``record`` carrying the current writer generation and,
    since #797/#823/#840 (spec 4.6 B1), the current protocol revision and,
    since #1019/#1014 (spec 4.7 C1), the successor revision.

    A content-id record (``id`` starting ``o:``) that is not yet fully
    stamped and whose id verifies over its current core is re-identified over
    the stamped core, exactly as the builders compute it. Every other id —
    semantic event ids, bootstrap ids, correction batch ids, a content id
    that does not verify — is preserved. Idempotent: a record carrying both
    stamps is returned unchanged. Only records about to be appended pass
    through here, so a retained record is never restamped."""
    if (_lib_account_protocol.is_stamped(record)
            and _lib_account_protocol.has_current_revision(record)
            and _lib_account_protocol.has_successor_revision(record)):
        return record
    stamped = _lib_account_protocol.stamp(record)
    rid = record.get("id")
    if (record.get("t") in ("obs", "op") and isinstance(rid, str)
            and rid.startswith("o:")):
        core = {k: v for k, v in record.items() if k not in ("v", "id")}
        if content_id(core) == rid:
            stamped_core = {k: v for k, v in stamped.items()
                            if k not in ("v", "id")}
            stamped["id"] = content_id(stamped_core)
    return stamped


def unstamped_record(record: dict) -> dict:
    """The previous release's shape of ``record``: the inverse of
    ``prepare_record``. Drops the writer-generation stamp and, for a content-id
    record whose id verifies over its stamped core, re-identifies it over the
    unstamped core. Any other id is preserved. For fixtures and tests that
    simulate a pre-stamp writer; never used on a production write path.
    The protocol revision (``wpr``) and the successor revision (``wpx``) go
    with the stamp."""
    if not isinstance(record, dict) or (
            _WPG not in record and _WPR not in record and _WPX not in record):
        return record
    out = {k: v for k, v in record.items() if k not in (_WPG, _WPR, _WPX)}
    rid = record.get("id")
    if (record.get("t") in ("obs", "op") and isinstance(rid, str)
            and rid.startswith("o:")):
        core = {k: v for k, v in record.items() if k not in ("v", "id")}
        if content_id(core) == rid:
            out["id"] = content_id(
                {k: v for k, v in out.items() if k not in ("v", "id")})
    return out


def prerevision_record(record: dict) -> dict:
    """The revision-1 (#825 release) shape of ``record``: the current writer
    generation without the protocol revision, re-identified like
    ``unstamped_record``. For fixtures and tests that simulate the previous
    release; never used on a production write path."""
    if not isinstance(record, dict) or (_WPR not in record
                                        and _WPX not in record):
        return record
    return _without_keys(record, (_WPR, _WPX))


def revision2_record(record: dict) -> dict:
    """The revision-2 (1.116.x) shape of ``record`` (#1019/#1014 spec 4.7):
    ``wpg`` and ``wpr`` without the successor revision, re-identified like
    ``unstamped_record``. For fixtures and tests only; never used on a
    production write path."""
    if not isinstance(record, dict) or _WPX not in record:
        return record
    return _without_keys(record, (_WPX,))


def _without_keys(record: dict, keys) -> dict:
    out = {k: v for k, v in record.items() if k not in keys}
    rid = record.get("id")
    if (record.get("t") in ("obs", "op") and isinstance(rid, str)
            and rid.startswith("o:")):
        core = {k: v for k, v in record.items() if k not in ("v", "id")}
        if content_id(core) == rid:
            out["id"] = content_id(
                {k: v for k, v in out.items() if k not in ("v", "id")})
    return out


def legacy_writer_view():
    """A namespace exposing this module with every ``make_*`` builder wrapped by
    ``unstamped_record``, so a fixture builder written against the module
    produces the previous release's exact bytes (cross-references between
    records stay consistent because every id is the unstamped one)."""
    import types

    def _wrap(fn):
        def build(*args, **kwargs):
            out = fn(*args, **kwargs)
            if isinstance(out, list):
                return [unstamped_record(item) for item in out]
            return unstamped_record(out)
        build.__name__ = fn.__name__
        build.__doc__ = fn.__doc__
        return build

    def _legacy_protocol_resolution(**kwargs):
        # The previous release's acknowledgement kind, which the current
        # binary never emits (#825/#832 spec 5.1).
        current = make_protocol_resolution(**kwargs)
        return make_op(
            at=current["at"], src=current["src"],
            payload={**current["payload"], "kind": _PROTOCOL_RESOLUTION_KIND},
            writer_generation=None)

    attrs = {}
    for name, value in globals().items():
        if name.startswith("__"):
            continue
        if name.startswith("make_") and callable(value):
            value = _wrap(value)
        attrs[name] = value
    attrs["make_protocol_resolution"] = _legacy_protocol_resolution
    return types.SimpleNamespace(**attrs)


def event_content_hash(record: dict) -> str:
    """The semantic content hash of an evt line. The writer-generation stamp is
    transport metadata, so it is stripped before hashing: a current emission
    that differs from a retained pre-stamp event only by ``wpg`` is the same
    event (a duplicate), never a same-revision conflict."""
    return _sha256_canonical(_lib_account_protocol.strip_stamp(record))


#: The previous release's exact-key repair acknowledgement. The current binary
#: never emits it: its validator would reject the writer-generation stamp, so
#: current acknowledgements use the versioned kind the previous release ignores
#: as an unknown op (#825/#832 spec 5.1). Current readers accept every kind.
_PROTOCOL_RESOLUTION_KIND = "journal_protocol_resolution"
_PROTOCOL_RESOLUTION_V2_KIND = _lib_account_protocol.PROTOCOL_RESOLUTION_V2_KIND
#: #797/#823/#840 (spec 4.6 B5): the previous release's v2 validator rejects
#: the protocol revision stamp, so the current binary emits this successor.
PROTOCOL_RESOLUTION_V3_KIND = _lib_account_protocol.PROTOCOL_RESOLUTION_V3_KIND
#: #1019/#1014 (spec 4.7 C5): 1.116.1's v3 validator rejects the successor
#: revision stamp, so the current binary emits this successor.
PROTOCOL_RESOLUTION_V4_KIND = _lib_account_protocol.PROTOCOL_RESOLUTION_V4_KIND
PROTOCOL_RESOLUTION_KINDS = frozenset((
    _PROTOCOL_RESOLUTION_KIND, _PROTOCOL_RESOLUTION_V2_KIND,
    PROTOCOL_RESOLUTION_V3_KIND, PROTOCOL_RESOLUTION_V4_KIND))
_PROTOCOL_RESOLUTION_SRC = "journal-repair"


def make_protocol_resolution(
    *,
    at: str,
    violations: list[ProtocolViolation],
    journal_high_water: tuple[str, int],
    journal_prefix_hash: str,
) -> dict:
    """Build one deterministic audit decision over exact violation identities."""
    if not isinstance(at, str) or not at:
        raise ValueError("protocol resolution at must be a non-empty string")
    if not isinstance(violations, list) or not violations:
        raise ValueError("protocol resolution requires at least one violation")
    refs = [
        {
            "batch_id": violation.batch_id,
            "kind": violation.kind,
            "fingerprint": violation.fingerprint,
        }
        for violation in sorted(violations, key=lambda item: item.fingerprint)
    ]
    if len({item["fingerprint"] for item in refs}) != len(refs):
        raise ValueError("protocol resolution violations must be unique")
    segment, offset = journal_high_water
    if not isinstance(segment, str) or not segment or type(offset) is not int or offset < 0:
        raise ValueError("protocol resolution high-water is invalid")
    if (
        not isinstance(journal_prefix_hash, str)
        or not journal_prefix_hash.startswith("sha256:")
        or len(journal_prefix_hash) != 71
        or any(ch not in "0123456789abcdef" for ch in journal_prefix_hash[7:])
    ):
        raise ValueError("protocol resolution prefix hash is invalid")
    return make_op(
        at=at,
        src=_PROTOCOL_RESOLUTION_SRC,
        payload={
            "kind": PROTOCOL_RESOLUTION_V4_KIND,
            "violations": refs,
            "journal_high_water": {
                "segment": segment,
                "offset": offset,
            },
            "journal_prefix_hash": journal_prefix_hash,
        },
    )


def is_protocol_resolution(record) -> bool:
    """Whether ``record`` is a journal-repair acknowledgement of either
    version."""
    return (
        isinstance(record, dict)
        and record.get("t") == "op"
        and isinstance(record.get("payload"), dict)
        and record["payload"].get("kind") in PROTOCOL_RESOLUTION_KINDS
    )


def make_evt(kind: str, id: str, at: str, payload: dict, rev: int = 0) -> dict:
    """Build a complete ``evt`` (derived) line record.

    The ``id`` is the caller-built natural key (see ``evt_id``); ``kind`` is the
    fold-dispatch family written into ``payload["kind"]`` (spec §5.3). The
    caller's ``payload`` dict is not mutated. ``src`` is always ``"ingest"`` —
    evt lines exist only because the ingester derived them."""
    _validate_revision(rev)
    body = dict(payload)
    body["kind"] = kind
    return {"v": LINE_VERSION, "t": "evt", "id": id, "rev": rev,
            "at": at, "src": "ingest", "payload": body,
            _WPG: _WRITER_GENERATION, _WPR: _WRITER_REVISION,
            _WPX: _WRITER_SUCCESSOR}


# --------------------------------------------------------------------------
# effective revisions + crash-safe correction batches (#372 Task A)
# --------------------------------------------------------------------------

def _validate_revision(rev: object) -> int:
    if type(rev) is not int or rev < 0:
        raise JournalProtocolError("event rev must be a non-negative integer")
    return rev


def event_revision(record: dict) -> int:
    """Return a strict event revision, defaulting an absent ``rev`` to zero."""
    return _validate_revision(record.get("rev", 0))


def _sha256_canonical(value: object) -> str:
    raw = json.dumps(
        value, separators=(",", ":"), sort_keys=True, ensure_ascii=False
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def _protocol_violation(
    batch_id: str, kind: str, **evidence: int | str
) -> ProtocolViolation:
    """Build one bounded, immutable structural-violation result."""
    return ProtocolViolation(
        batch_id=batch_id,
        kind=kind,
        evidence=tuple(evidence.items()),
    )


def _validate_protocol_resolution(record: dict) -> dict:
    required = {"v", "t", "id", "at", "src", "payload"}
    # #825/#832: a current record also carries the writer-generation stamp,
    # which is part of its content-id core; #797/#823/#840 adds the protocol
    # revision (spec 4.6 B5) and #1019/#1014 the successor revision (C5).
    if set(record) not in (required, required | {_WPG},
                           required | {_WPG, _WPR},
                           required | {_WPG, _WPR, _WPX}):
        raise JournalProtocolError(
            "journal protocol resolution record shape is invalid"
        )
    if (
        record.get("v") != LINE_VERSION
        or record.get("t") != "op"
        or record.get("src") != _PROTOCOL_RESOLUTION_SRC
        or not isinstance(record.get("at"), str)
        or not record["at"]
    ):
        raise JournalProtocolError(
            "journal protocol resolution record identity is invalid"
        )
    core = {
        "t": record["t"],
        "at": record["at"],
        "src": record["src"],
        "payload": record["payload"],
    }
    if _WPG in record:
        core[_WPG] = record[_WPG]
    if _WPR in record:
        core[_WPR] = record[_WPR]
    if _WPX in record:
        core[_WPX] = record[_WPX]
    if record.get("id") != content_id(core):
        raise JournalProtocolError(
            "journal protocol resolution record id does not match its content"
        )
    payload = record.get("payload")
    if not isinstance(payload, dict) or set(payload) != {
        "kind",
        "violations",
        "journal_high_water",
        "journal_prefix_hash",
    }:
        raise JournalProtocolError(
            "journal protocol resolution payload shape is invalid"
        )
    if payload.get("kind") not in PROTOCOL_RESOLUTION_KINDS:
        raise JournalProtocolError(
            "journal protocol resolution kind is invalid"
        )
    high_water = payload.get("journal_high_water")
    if not isinstance(high_water, dict) or set(high_water) != {"segment", "offset"}:
        raise JournalProtocolError(
            "journal protocol resolution high-water shape is invalid"
        )
    segment = high_water.get("segment")
    offset = high_water.get("offset")
    if (
        not isinstance(segment, str)
        or not segment
        or type(offset) is not int
        or offset < 0
    ):
        raise JournalProtocolError(
            "journal protocol resolution high-water is invalid"
        )
    prefix_hash = payload.get("journal_prefix_hash")
    if (
        not isinstance(prefix_hash, str)
        or not prefix_hash.startswith("sha256:")
        or len(prefix_hash) != 71
        or any(ch not in "0123456789abcdef" for ch in prefix_hash[7:])
    ):
        raise JournalProtocolError(
            "journal protocol resolution prefix hash is invalid"
        )
    refs = payload.get("violations")
    if not isinstance(refs, list) or not refs:
        raise JournalProtocolError(
            "journal protocol resolution requires exact violations"
        )
    normalized_refs = []
    for ref in refs:
        if not isinstance(ref, dict) or set(ref) != {
            "batch_id",
            "kind",
            "fingerprint",
        }:
            raise JournalProtocolError(
                "journal protocol resolution violation shape is invalid"
            )
        if any(
            not isinstance(ref.get(key), str) or not ref[key]
            for key in ("batch_id", "kind", "fingerprint")
        ):
            raise JournalProtocolError(
                "journal protocol resolution violation identity is invalid"
            )
        normalized_refs.append(dict(ref))
    if len({ref["fingerprint"] for ref in normalized_refs}) != len(normalized_refs):
        raise JournalProtocolError(
            "journal protocol resolution violations must be unique"
        )
    return {
        "audit_id": record["id"],
        "journal_high_water": (segment, offset),
        "journal_prefix_hash": prefix_hash,
        "violations": normalized_refs,
    }


def _correction_action_core(record: dict) -> dict:
    return {
        "action": record["action"],
        "id": record["id"],
        "rev": record["rev"],
        "at": record["at"],
        "src": record["src"],
        "payload": record["payload"],
    }


def _validate_action_core(action: dict) -> dict:
    required = {"action", "id", "rev", "at", "payload"}
    if not isinstance(action, dict) or set(action) != required:
        raise JournalProtocolError(
            "correction action must contain action,id,rev,at,payload"
        )
    action_type = action.get("action")
    if action_type not in {"replace", "tombstone"}:
        raise JournalProtocolError("correction action must be replace or tombstone")
    event_id = action.get("id")
    if not isinstance(event_id, str) or not event_id:
        raise JournalProtocolError("correction action id must be a non-empty string")
    _validate_revision(action.get("rev"))
    if not isinstance(action.get("at"), str) or not action["at"]:
        raise JournalProtocolError("correction action at must be a non-empty string")
    payload = action.get("payload")
    if action_type == "replace":
        if not isinstance(payload, dict) or not isinstance(payload.get("kind"), str):
            raise JournalProtocolError(
                "replacement correction payload must contain a string kind"
            )
    elif payload is not None:
        raise JournalProtocolError("tombstone correction payload must be null")
    return {
        "action": action_type,
        "id": event_id,
        "rev": action["rev"],
        "at": action["at"],
        "src": "rederive",
        "payload": dict(payload) if isinstance(payload, dict) else None,
    }


def make_correction_batch(
    *, batch_id: str, family: str, at: str, actions: list[dict]
) -> list[dict]:
    """Build begin/actions/commit records for one atomic correction batch.

    Callers append the returned records in order. A crash before the final
    commit marker leaves an incomplete batch that the effective selector
    ignores.
    """
    if not isinstance(batch_id, str) or not batch_id:
        raise JournalProtocolError("correction batch id must be a non-empty string")
    if not isinstance(family, str) or not family:
        raise JournalProtocolError("correction family must be a non-empty string")
    if not isinstance(at, str) or not at:
        raise JournalProtocolError("correction batch at must be a non-empty string")
    if not isinstance(actions, list):
        raise JournalProtocolError("correction actions must be a list")
    cores = [_validate_action_core(action) for action in actions]
    actions_hash = _sha256_canonical(cores)
    marker = {
        "v": LINE_VERSION,
        "t": "correction_batch",
        "id": batch_id,
        "at": at,
        "src": "rederive",
        "family": family,
        "action_count": len(cores),
        "actions_hash": actions_hash,
        _WPG: _WRITER_GENERATION,
        _WPR: _WRITER_REVISION,
        _WPX: _WRITER_SUCCESSOR,
    }
    records = [{**marker, "phase": "begin"}]
    for seq, core in enumerate(cores):
        records.append(
            {
                "v": LINE_VERSION,
                "t": "correction",
                **core,
                "batch": batch_id,
                "seq": seq,
                _WPG: _WRITER_GENERATION,
                _WPR: _WRITER_REVISION,
                _WPX: _WRITER_SUCCESSOR,
            }
        )
    records.append({**marker, "phase": "commit"})
    return records


def revision_batch_id(batch_id: str, begins) -> str:
    """The batch id a retry of ``batch_id`` appends under (#797/#823/#840
    spec 4.6 B1).

    ``begins`` are the retained begin markers already journalled under
    ``batch_id``. A retry reuses the id only when no begin exists or one
    carries the current revision stamp. An interrupted batch an earlier
    writer began without that stamp is never restamped: a revision-2 copy of
    its lines would be a marker conflict under the original id (the fold
    hashes markers byte-exactly), and a copy without the stamp would land
    after the revision boundary, where admission excludes it. Its plan is
    therefore authored afresh under a derived id, and the original begin
    stays the inert, incomplete batch it was.

    #1019/#1014 (spec 4.7 C5 bullet 4): the reuse test is now the successor
    revision. A begin with ``wpr`` but no ``wpx`` (1.116.x) is retried under
    ``<logical>:wpx3``, where ``logical`` is ``batch_id`` without a trailing
    ``:wpr2`` (the revision-2 retry suffix), so an interrupted revision-2
    attempt and its original share one revision-3 retry identity."""
    begins = list(begins)
    if not begins or any(
            _lib_account_protocol.has_successor_revision(begin)
            for begin in begins):
        return batch_id
    suffix = f":wpr{_lib_account_protocol.PROTOCOL_REVISION}"
    logical = (batch_id[:-len(suffix)] if batch_id.endswith(suffix)
               else batch_id)
    return f"{logical}:wpx{_lib_account_protocol.SUCCESSOR_REVISION}"


def _validate_batch_marker(record: dict) -> dict:
    batch_id = record.get("id")
    if not isinstance(batch_id, str) or not batch_id:
        raise JournalProtocolError("correction batch id must be a non-empty string")
    phase = record.get("phase")
    if phase not in {"begin", "commit"}:
        raise JournalProtocolError("correction batch phase must be begin or commit")
    family = record.get("family")
    if not isinstance(family, str) or not family:
        raise JournalProtocolError("correction batch family must be a non-empty string")
    at = record.get("at")
    if not isinstance(at, str) or not at:
        raise JournalProtocolError("correction batch at must be a non-empty string")
    if record.get("src") != "rederive":
        raise JournalProtocolError("correction batch src must be rederive")
    count = record.get("action_count")
    if type(count) is not int or count < 0:
        raise JournalProtocolError(
            "correction batch action_count must be a non-negative integer"
        )
    actions_hash = record.get("actions_hash")
    if (
        not isinstance(actions_hash, str)
        or not actions_hash.startswith("sha256:")
        or len(actions_hash) != 71
    ):
        raise JournalProtocolError("correction batch actions_hash is invalid")
    try:
        int(actions_hash[7:], 16)
    except ValueError as exc:
        raise JournalProtocolError("correction batch actions_hash is invalid") from exc
    return {
        "v": record.get("v", LINE_VERSION),
        "t": "correction_batch",
        "id": batch_id,
        "at": at,
        "src": "rederive",
        "family": family,
        "action_count": count,
        "actions_hash": actions_hash,
    }


def _validate_correction_record(record: dict) -> dict:
    batch_id = record.get("batch")
    if not isinstance(batch_id, str) or not batch_id:
        raise JournalProtocolError("correction batch must be a non-empty string")
    seq = record.get("seq")
    if type(seq) is not int or seq < 0:
        raise JournalProtocolError("correction seq must be a non-negative integer")
    if record.get("src") != "rederive":
        raise JournalProtocolError("correction src must be rederive")
    core = _validate_action_core(
        {
            "action": record.get("action"),
            "id": record.get("id"),
            "rev": record.get("rev"),
            "at": record.get("at"),
            "payload": record.get("payload"),
        }
    )
    return {
        "v": record.get("v", LINE_VERSION),
        "t": "correction",
        **core,
        "batch": batch_id,
        "seq": seq,
    }


def _candidate_from_evt(record: dict, sequence: int) -> EffectiveEvent:
    event_id = record.get("id")
    if not isinstance(event_id, str) or not event_id:
        raise JournalProtocolError("event id must be a non-empty string")
    rev = event_revision(record)
    if rev != 0:
        raise JournalProtocolError(
            "ordinary evt revision must be 0; use a completed correction batch"
        )
    if not isinstance(record.get("payload"), dict):
        raise JournalProtocolError("event payload must be an object")
    digest = event_content_hash(record)
    return EffectiveEvent(
        event_id=event_id,
        rev=rev,
        status="active",
        content_hash=digest,
        batch_id=None,
        record=record,
        sequence=sequence,
    )


def _candidate_from_correction(record: dict, sequence: int) -> EffectiveEvent:
    core = _correction_action_core(record)
    if record["action"] == "tombstone":
        return EffectiveEvent(
            event_id=record["id"],
            rev=record["rev"],
            status="tombstone",
            content_hash=_sha256_canonical(core),
            batch_id=record["batch"],
            record=None,
            sequence=sequence,
        )
    event = {
        "v": LINE_VERSION,
        "t": "evt",
        "id": record["id"],
        "rev": record["rev"],
        "at": record["at"],
        "src": record["src"],
        "payload": dict(record["payload"]),
    }
    return EffectiveEvent(
        event_id=record["id"],
        rev=record["rev"],
        status="active",
        content_hash=_sha256_canonical(event),
        batch_id=record["batch"],
        record=event,
        sequence=sequence,
    )


def is_legacy_quota_arming_record(record: dict | None) -> bool:
    """Recognize a pre-#372 qaa record whose natural id was reused."""
    if not isinstance(record, dict) or event_revision(record) != 0:
        return False
    payload = record.get("payload") or {}
    return (
        payload.get("kind") == "quota_alert_arming"
        and "journal_identity_version" not in payload
    )


def _is_legacy_quota_arming_state(candidate: EffectiveEvent) -> bool:
    return (
        candidate.status == "active"
        and is_legacy_quota_arming_record(candidate.record)
    )


class SelectorFold:
    """The six accumulators `resolve_effective_events` builds over the stream.

    Named and made seedable for #496 S5b: durable selector state reproduces
    exactly these six, and an incremental pass has to continue the same fold
    from them rather than re-running it over the whole journal prefix. Keeping
    ONE implementation is the point — a second copy of the taint rules in the
    incremental path would be a second thing to keep correct.

    `completed` is filled by :func:`resolve_batches`, not by the record fold.
    """

    __slots__ = (
        "candidates",
        "markers",
        "actions",
        "resolutions",
        "tainted_batches",
        "violations",
        "violation_available_after",
        "completed",
    )

    def __init__(self) -> None:
        #: one entry per evt record and per action of a completed batch
        self.candidates: list[EffectiveEvent] = []
        #: batch id -> phase -> (normalized core, record digest, identity
        #: digest, sequence)
        self.markers: dict[str, dict[str, tuple[dict, str, str, int]]] = {}
        #: batch id -> action seq -> (normalized record, record digest, sequence)
        self.actions: dict[str, dict[int, tuple[dict, str, int]]] = {}
        self.resolutions: list[tuple[int, dict]] = []
        self.tainted_batches: set[str] = set()
        self.violations: dict[tuple[str, str, str], ProtocolViolation] = {}
        self.violation_available_after: dict[str, int] = {}
        self.completed: set[str] = set()

    def taint(self, violation: ProtocolViolation, *, available_after: int) -> None:
        """Taint one batch and retain every distinct violation identity."""
        self.tainted_batches.add(violation.batch_id)
        self.violations[
            (violation.batch_id, violation.kind, violation.fingerprint)
        ] = violation
        self.violation_available_after[violation.fingerprint] = min(
            available_after,
            self.violation_available_after.get(
                violation.fingerprint,
                available_after,
            ),
        )


def fold_records(fold: SelectorFold, records, *, start_sequence: int = 0) -> int:
    """Phase 1 — accumulate one record stream into ``fold``.

    ``start_sequence`` is the sequence number the FIRST element takes. It is
    non-zero only on an incremental pass continuing a durable prefix, and the
    numbering is load-bearing: three of the seven structural violation kinds put
    that number inside `ProtocolViolation.evidence`, which the fingerprint
    hashes, and that fingerprint is stored durably and referenced by name from a
    `journal_protocol_resolution` op.

    Returns the sequence the NEXT stream must start at. Every element consumes
    one sequence number, including a non-dict element, because the rebuild
    appends an explicit placeholder for every valid decoded non-retained record.
    """
    sequence = start_sequence
    for record in records:
        _fold_one(fold, record, sequence)
        sequence += 1
    return sequence


def _fold_one(fold: SelectorFold, record, sequence: int) -> None:
    candidates = fold.candidates
    markers = fold.markers
    actions = fold.actions
    resolutions = fold.resolutions
    taint = fold.taint
    if not isinstance(record, dict):
        return
    record_type = record.get("t")
    if record_type == "evt":
        candidates.append(_candidate_from_evt(record, sequence))
        return
    if (
        record_type == "op"
        and isinstance(record.get("payload"), dict)
        and record["payload"].get("kind") in PROTOCOL_RESOLUTION_KINDS
    ):
        resolutions.append(
            (sequence, _validate_protocol_resolution(record))
        )
        return
    if record_type == "correction_batch":
        normalized = _validate_batch_marker(record)
        batch_id = normalized["id"]
        phase = record["phase"]
        digest = _sha256_canonical(record)
        marker_identity = dict(record)
        marker_identity.pop("phase", None)
        identity_digest = _sha256_canonical(marker_identity)
        prior = markers.setdefault(batch_id, {}).get(phase)
        if prior is not None and prior[1] != digest:
            taint(
                _protocol_violation(
                    batch_id,
                    "marker_conflict",
                    phase=phase,
                    firstRecordHash=prior[1],
                    conflictingRecordHash=digest,
                ),
                available_after=max(prior[3], sequence),
            )
        if prior is None:
            markers[batch_id][phase] = (
                normalized,
                digest,
                identity_digest,
                sequence,
            )
        return
    if record_type == "correction":
        normalized = _validate_correction_record(record)
        batch_id = normalized["batch"]
        seq = normalized["seq"]
        digest = _sha256_canonical(record)
        prior = actions.setdefault(batch_id, {}).get(seq)
        if prior is not None and prior[1] != digest:
            taint(
                _protocol_violation(
                    batch_id,
                    "action_sequence_conflict",
                    actionSequence=seq,
                    firstRecordHash=prior[1],
                    conflictingRecordHash=digest,
                ),
                available_after=max(prior[2], sequence),
            )
        if prior is None:
            actions[batch_id][seq] = (normalized, digest, sequence)


def resolve_batches(fold: SelectorFold, *, batch_ids=None) -> None:
    """Phase 2 — decide completion or taint for each accumulated batch.

    ``batch_ids`` restricts the pass. An incremental caller passes the batches
    whose durable status is not already `completed`: a completed batch's action
    cores are deliberately dropped once it completes, so its verdict is carried
    forward rather than re-derived, and a later record that conflicts with it is
    detected in phase 1 from the retained whole-record digest instead.
    """
    candidates = fold.candidates
    markers = fold.markers
    actions = fold.actions
    tainted_batches = fold.tainted_batches
    completed = fold.completed
    taint = fold.taint
    if batch_ids is None:
        batch_ids = set(markers) | set(actions)
    for batch_id in sorted(batch_ids):
        batch_markers = markers.get(batch_id, {})
        begin = batch_markers.get("begin")
        commit = batch_markers.get("commit")
        if commit is not None and begin is None:
            _commit_core, commit_hash, _commit_identity, commit_sequence = commit
            taint(
                _protocol_violation(
                    batch_id,
                    "commit_without_begin",
                    commitSequence=commit_sequence,
                    commitRecordHash=commit_hash,
                ),
                available_after=commit_sequence,
            )
            continue
        if begin is None or commit is None:
            continue
        begin_core, _begin_hash, begin_identity, begin_sequence = begin
        _commit_core, _commit_hash, commit_identity, commit_sequence = commit
        # The identity digest covers the whole marker record MINUS its phase,
        # and the normalized core is a pure function of fields inside that
        # digest, so equal identities imply equal cores and unequal cores imply
        # unequal identities. Comparing identities alone is therefore exactly
        # the previous `core != core or identity != identity` condition, and it
        # is what lets an incremental pass seed a marker from the durable row
        # (#496 S5b §3.2), which stores the identity digest but not the core.
        if begin_identity != commit_identity:
            taint(
                _protocol_violation(
                    batch_id,
                    "marker_manifest_mismatch",
                    beginSequence=begin_sequence,
                    commitSequence=commit_sequence,
                    beginIdentityHash=begin_identity,
                    commitIdentityHash=commit_identity,
                ),
                available_after=max(begin_sequence, commit_sequence),
            )
        if begin_sequence >= commit_sequence:
            taint(
                _protocol_violation(
                    batch_id,
                    "record_order_violation",
                    beginSequence=begin_sequence,
                    commitSequence=commit_sequence,
                    recordOrderHash=_sha256_canonical(
                        [begin_sequence, commit_sequence]
                    ),
                ),
                available_after=max(begin_sequence, commit_sequence),
            )
        batch_actions = actions.get(batch_id, {})
        count = begin_core["action_count"]
        present_sequences = sorted(batch_actions)
        complete_action_sequence = present_sequences == list(range(count))
        if not complete_action_sequence:
            taint(
                _protocol_violation(
                    batch_id,
                    "manifest_action_sequence_mismatch",
                    expectedActionCount=count,
                    actualActionCount=len(present_sequences),
                    presentSequencesHash=_sha256_canonical(present_sequences),
                ),
                available_after=max(
                    [
                        begin_sequence,
                        commit_sequence,
                        *(
                            item[2]
                            for item in batch_actions.values()
                        ),
                    ]
                ),
            )
        if complete_action_sequence:
            action_sequences = [batch_actions[seq][2] for seq in range(count)]
            if (
                action_sequences != sorted(action_sequences)
                or any(
                    not begin_sequence < sequence < commit_sequence
                    for sequence in action_sequences
                )
            ):
                taint(
                    _protocol_violation(
                        batch_id,
                        "record_order_violation",
                        beginSequence=begin_sequence,
                        commitSequence=commit_sequence,
                        recordOrderHash=_sha256_canonical(
                            [begin_sequence, *action_sequences, commit_sequence]
                        ),
                    ),
                    available_after=max(
                        [begin_sequence, commit_sequence, *action_sequences]
                    ),
                )
            ordered_records = [
                batch_actions[seq][0] for seq in range(count)
            ]
            cores = [
                _correction_action_core(record) for record in ordered_records
            ]
            actual_actions_hash = _sha256_canonical(cores)
            if actual_actions_hash != begin_core["actions_hash"]:
                taint(
                    _protocol_violation(
                        batch_id,
                        "manifest_actions_hash_mismatch",
                        expectedActionsHash=begin_core["actions_hash"],
                        actualActionsHash=actual_actions_hash,
                    ),
                    available_after=max(
                        [begin_sequence, commit_sequence, *action_sequences]
                    ),
                )
        if batch_id in tainted_batches:
            continue
        completed.add(batch_id)
        for seq in range(count):
            normalized, _digest, sequence = batch_actions[seq]
            candidates.append(_candidate_from_correction(normalized, sequence))


def resolve_effective_events(
    records,
    *,
    protocol_prefix_evidence=(),
    accumulators=None,
) -> EffectiveSelection:
    """Validate correction batches and select one highest revision per evt id.

    Three failure classes, deliberately asymmetric (#374 §5, #402 Task A):

    - Divergent same-revision EVENTS are **quarantined**: the lowest-sequence
      candidate becomes the provisional winner and the group is reported on
      `EffectiveSelection.conflicts`. The journal is append-only, so a divergent
      line can never be un-written; raising here wedged every rebuild forever.
    - The seven enumerated **structural** correction-batch violations taint their
      entire batch. No action from it is a candidate; the selector continues
      with distinct valid batches and reports a bounded `ProtocolViolation`.
    - Invalid marker/action field shapes and every other out-of-scope
      `JournalProtocolError` remain fatal. Unknown record types remain ignored.

    ``accumulators`` (#496 S5b §3.1) is an optional out-dict. When supplied it
    is populated with the :class:`SelectorFold` this pass built, under the key
    ``"fold"``, so a caller can persist the six accumulators the summary
    discards. It is an out-parameter rather than a new `EffectiveSelection`
    field precisely so the frozen result shape and every existing caller stay
    byte-unaffected.
    """
    fold = SelectorFold()
    fold_records(fold, records)
    resolve_batches(fold)
    if accumulators is not None:
        accumulators["fold"] = fold
    candidates = fold.candidates
    resolutions = fold.resolutions
    violations = fold.violations
    violation_available_after = fold.violation_available_after
    completed = fold.completed

    violation_by_fingerprint = {
        violation.fingerprint: violation for violation in violations.values()
    }
    ordered_resolutions = sorted(resolutions, key=lambda item: item[0])
    prefix_evidence = tuple(protocol_prefix_evidence)
    if ordered_resolutions and len(prefix_evidence) != len(ordered_resolutions):
        raise JournalProtocolError(
            "journal protocol resolution requires verified raw-prefix evidence"
        )
    acknowledged: dict[str, AcknowledgedProtocolViolation] = {}
    for (_sequence, resolution), evidence in zip(
        ordered_resolutions,
        prefix_evidence,
    ):
        if (
            not isinstance(evidence, tuple)
            or len(evidence) != 2
            or evidence[0] != resolution["journal_high_water"]
            or evidence[1] != resolution["journal_prefix_hash"]
        ):
            raise JournalProtocolError(
                "journal protocol resolution raw-prefix binding does not match"
            )
        for ref in resolution["violations"]:
            violation = violation_by_fingerprint.get(ref["fingerprint"])
            if (
                violation is None
                or violation.batch_id != ref["batch_id"]
                or violation.kind != ref["kind"]
            ):
                raise JournalProtocolError(
                    "journal protocol resolution references an unknown violation"
                )
            if _sequence <= violation_available_after[violation.fingerprint]:
                raise JournalProtocolError(
                    "journal protocol resolution precedes the violation it resolves"
                )
            acknowledged.setdefault(
                violation.fingerprint,
                AcknowledgedProtocolViolation(
                    violation=violation,
                    audit_id=resolution["audit_id"],
                    journal_high_water=resolution["journal_high_water"],
                    journal_prefix_hash=resolution["journal_prefix_hash"],
                ),
            )

    by_revision: dict[tuple[str, int], EffectiveEvent] = {}
    # #374: divergent same-revision groups are QUARANTINED, not fatal. Keyed
    # `(event_id, rev) -> {content hashes}` while grouping; filtered to the
    # winning revision after selection (the only point where it is known).
    divergent: dict[tuple[str, int], set] = {}
    for candidate in candidates:
        key = (candidate.event_id, candidate.rev)
        prior = by_revision.get(key)
        if prior is not None and (
            prior.content_hash != candidate.content_hash
            or prior.status != candidate.status
        ):
            if (
                _is_legacy_quota_arming_state(prior)
                and _is_legacy_quota_arming_state(candidate)
            ):
                # Legacy qaa carve-out: last-wins AND silent. Unchanged by #374
                # — a pre-#372 arming record deliberately reuses its natural id
                # as a state stream, so successive lines are not a conflict.
                by_revision[key] = candidate
                continue
            divergent.setdefault(key, set()).update(
                {prior.content_hash, candidate.content_hash}
            )
        if prior is None or candidate.sequence < prior.sequence:
            by_revision[key] = candidate

    winners: dict[str, EffectiveEvent] = {}
    for candidate in by_revision.values():
        prior = winners.get(candidate.event_id)
        if prior is None or candidate.rev > prior.rev:
            winners[candidate.event_id] = candidate
    active = [
        candidate.record
        for candidate in sorted(winners.values(), key=lambda item: item.sequence)
        if candidate.status == "active" and candidate.record is not None
    ]
    # Revision scoping: report only groups AT the winning revision. A rev-0 group
    # a completed rev-1 correction batch superseded is resolved, not outstanding.
    conflicts: list[EventConflict] = []
    for key in sorted(divergent):
        event_id, rev = key
        winner = winners.get(event_id)
        if winner is None or winner.rev != rev:
            continue
        conflicts.append(
            EventConflict(
                event_id=event_id,
                rev=rev,
                content_hashes=tuple(sorted(divergent[key])),
                selected_hash=by_revision[key].content_hash,
            )
        )
    return EffectiveSelection(
        active=active,
        by_id=winners,
        completed_batches=frozenset(completed),
        conflicts=tuple(conflicts),
        protocol_violations=tuple(
            sorted(
                (
                    violation
                    for violation in violations.values()
                    if violation.fingerprint not in acknowledged
                ),
                key=lambda violation: (
                    violation.batch_id,
                    violation.kind,
                    violation.fingerprint,
                ),
            )
        ),
        acknowledged_protocol_violations=tuple(
            sorted(
                acknowledged.values(),
                key=lambda item: (
                    item.batch_id,
                    item.kind,
                    item.fingerprint,
                ),
            )
        ),
    )


# --------------------------------------------------------------------------
# accounts-machinery records (#341): registered op kinds folded into the
# `accounts` registry. These are NOT data-bearing account-stamped lines and are
# NOT legacy — the classifier recognises them by their registered `kind`.
# --------------------------------------------------------------------------

def make_account_observe(
    at: str,
    account_key: str,
    provider: str,
    *,
    natural_id: str | None = None,
    email: str | None = None,
    plan_type: str | None = None,
    label: str | None = None,
    label_source: str | None = None,
) -> dict:
    """Build an ``account_observe`` op line — appended on first sight of an
    account or an identity change (NOT every tick). Folded into the ``accounts``
    registry by ``_apply_op_account_observe`` (rebuild applier). ``last_seen_utc``
    is NOT carried here — it derives at fold time from the max ``at`` of any
    account-stamped line (spec §1)."""
    payload = {"kind": "account_observe", "account_key": account_key,
               "provider": provider}
    if natural_id is not None:
        payload["natural_id"] = natural_id
    if email is not None:
        payload["email"] = email
    if plan_type is not None:
        payload["plan_type"] = plan_type
    if label is not None:
        payload["label"] = label
    if label_source is not None:
        payload["label_source"] = label_source
    return make_op(at=at, src="account-observe", payload=payload)


def make_account_label(
    at: str,
    account_key: str,
    label: str,
    *,
    provider: str | None = None,
) -> dict:
    """Build an ``account_label`` op line (a user rename). Folded by
    ``_apply_op_account_label`` with ``label_source='user'`` — the top of the
    label-precedence order (user > switcher > auto), so a later switcher/auto
    enrichment never overrides it (spec §1)."""
    payload = {"kind": "account_label", "account_key": account_key, "label": label}
    if provider is not None:
        payload["provider"] = provider
    return make_op(at=at, src="account-label", payload=payload)


def make_codex_file_account(
    at: str,
    *,
    root_scope: str,
    file_identity: str,
    incarnation: int,
    from_offset: int,
    account_key: "str | None" = None,
) -> dict:
    """Build a ``codex_file_account`` op — the DURABLE attribution decision for
    one byte range of one rollout incarnation (#416 spec §3.3).

    Why this exists: the Codex account is otherwise re-derived from the live
    ``auth.json`` on every ingest cycle, so a ``cache-sync --rebuild`` (which
    re-reads every rollout from offset 0, cache.db being fully re-derivable by
    design) re-stamps the entire history with whoever is logged in at that
    moment. A decision that is journaled ONCE and thereafter only replayed is
    immune to that.

    The identity is ``(root_scope, file_identity, incarnation, from_offset)``,
    never ``(source_path, offset)`` (spec §3.2): discovery persists the first
    configured candidate spelling, so reordering ``$CODEX_HOME`` roots or
    respelling a symlink makes the same physical file miss a path-keyed map; and
    a truncation or root requalification resets the file to offset zero, so a
    permanent ``(path, offset)`` interval would overlap newly reused offsets and
    stamp a replacement file with the previous account. A truncation or
    requalification opens a NEW ``incarnation`` whose intervals can never
    overlap the old one.

    Sentinel encoding follows the two-shaped stamp rule
    (``docs/accounts-gotchas.md``): this is an **op**, so a real account rides
    ``payload.account_key`` and a stably-absent identity (no auth / api-key mode)
    is an explicit sentinel decision that OMITS the field. Never write the
    literal ``"unattributed"``. A **torn** read appends NOTHING at all — it is
    not a decision (spec §3.6).
    """
    payload = {
        "kind": "codex_file_account",
        "root_scope": root_scope,
        "file_identity": file_identity,
        "incarnation": incarnation,
        "from_offset": from_offset,
    }
    if account_key is not None:
        payload["account_key"] = account_key
    return make_op(at=at, src="codex-file-account", payload=payload)


#: Only account-level weekly Codex quota is attributable (#500 spec §5). A 5h
#: window and a model-scoped pool are out of scope, and the builder refuses
#: rather than recording an assertion the overlay would always suppress.
ACCOUNT_WEEKLY_WINDOW_MINUTES = 10_080

#: The sentinel is never an assertable subject and is never written into a
#: payload (the two-shaped stamp rule, docs/accounts-gotchas.md).
_ATTRIBUTION_SENTINEL = "unattributed"

WINDOW_ATTRIBUTION_KIND = "codex_window_attribution"
WINDOW_ATTRIBUTION_RETRACT_KIND = "codex_window_attribution_retract"
WINDOW_ATTRIBUTION_SRC = "account-attribute"


def _sorted_unique_strings(values, what: str) -> list:
    """Sorted, de-duplicated, non-empty strings, or ``ValueError``.

    A bare string is refused rather than iterated: ``"abc"`` would otherwise
    silently become three one-character witnesses. Types are checked BEFORE the
    sort, so a non-string member raises ``ValueError`` rather than the
    ``TypeError`` a mixed-type ``sorted`` would raise.
    """
    if isinstance(values, (str, bytes)):
        raise ValueError(f"{what} must be a sequence of strings, not a string")
    try:
        items = list(values)
    except TypeError as exc:
        raise ValueError(f"{what} must be a sequence of strings") from exc
    for item in items:
        if not isinstance(item, str) or not item:
            raise ValueError(f"every {what} entry must be a non-empty string")
    return sorted(set(items))


def _normalize_attribution_instant(at: str) -> str:
    """One ISO spelling for a #500 assertion's `at` (review finding F9).

    `make_op` stores the caller's string verbatim, and the active read orders
    assertions with `ORDER BY asserted_at_utc ASC` — a LEXICOGRAPHIC sort over
    that stored text. Lexicographic order is chronological order only while
    every value uses one spelling: `2026-08-14T12:00:00+00:00` sorts before
    `2026-08-14T06:00:00Z` because `+` (0x2B) precedes `Z` (0x5A), so a single
    offset-form assertion would silently take precedence over every later
    Z-form one. Normalizing HERE, at the one chokepoint both builders pass
    through, is what makes the cheap SQL ordering correct.

    MICROSECOND precision with a `Z` suffix, and the six fractional digits are
    written ALWAYS, even when they are zero (review round 2, finding R2-1).
    Two separate rules meet here and both require the fixed width.

    Truncating to seconds is a correctness defect, not a cosmetic one. The
    normalized value is what `content_id` digests, so two assertions inside one
    wall-clock second with otherwise-identical payloads collapse to the SAME
    `op_id`. Spec §7.2's assert -> retract -> re-assert then loses its last
    step: the re-assertion carries the id the tombstone already names, so
    `INSERT OR IGNORE` drops it against the retracted row and the operator's
    second assertion vanishes with no error. §7.2 requires a re-assertion to
    carry an id no earlier tombstone names, and sub-second precision is what
    supplies it.

    Emitting the fraction only when non-zero would break the ordering rule
    above: `.` (0x2E) precedes `Z` (0x5A), so `2026-08-14T00:00:05.500000Z`
    would sort BEFORE `2026-08-14T00:00:05Z` — a fractional value ahead of the
    whole second it follows. One fixed-width spelling is what keeps
    lexicographic order equal to chronological order.

    A naive value is refused rather than assumed to be UTC: the assertion is
    durable, and guessing a zone for it is not recoverable.
    """
    if not isinstance(at, str) or not at:
        raise ValueError("at must be a non-empty ISO instant")
    try:
        parsed = dt.datetime.fromisoformat(at.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"at is not an ISO instant: {at!r}") from exc
    if parsed.tzinfo is None:
        raise ValueError(f"at must carry a timezone offset: {at!r}")
    return parsed.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _window_attribution_payload(
    kind: str,
    *,
    account_key: str,
    source_root_key: str,
    logical_limit_key: str,
    observed_slot: str,
    window_minutes: int,
    raw_resets_at_utc,
    canonical_resets_at_utc: str,
) -> dict:
    """Shared payload for the two #500 operator-attribution op kinds.

    The binding is the four normalized axes plus the tolerance-connected
    component WITNESSED by ``raw_resets_at_utc``. The canonical anchor is
    carried for audit and preview only and is NEVER matched on: it is
    population-dependent, because a later bridging observation can union two
    components and retire the earlier anchor (``_lib_quota`` component union),
    which is exactly why the canonical value is not journaled anywhere else.

    The ``account_key`` here is the SUBJECT of the assertion — the account the
    operator says the window belongs to — not the two-shaped stamp naming which
    account wrote the record. Both kinds are registered in
    ``_ACCOUNTS_MACHINERY_KINDS``, but NOT because the legacy normalizer would
    otherwise mistake this field for a missing stamp (review finding F7) — it
    would not, being gated on ``_REAL_ACCOUNT_EVT_OP_KINDS``, which these kinds
    were never in. Registration is what puts the kinds into the re-derive
    planner's ``op_kinds`` set, which makes their
    ``_lib_rederive._OP_CLASSIFICATIONS`` entries mandatory.
    """
    if not isinstance(account_key, str) or not account_key:
        raise ValueError("account_key must be a non-empty string")
    if account_key == _ATTRIBUTION_SENTINEL:
        raise ValueError("the unattributed sentinel is not an assertable subject")
    for name, value in (("source_root_key", source_root_key),
                        ("logical_limit_key", logical_limit_key),
                        ("observed_slot", observed_slot),
                        ("canonical_resets_at_utc", canonical_resets_at_utc)):
        if not isinstance(value, str) or not value:
            raise ValueError(f"{name} must be a non-empty string")
    if (not isinstance(window_minutes, int)
            or isinstance(window_minutes, bool)
            or window_minutes != ACCOUNT_WEEKLY_WINDOW_MINUTES):
        raise ValueError(
            f"window_minutes must be {ACCOUNT_WEEKLY_WINDOW_MINUTES} "
            "(account weekly quota)")
    witnesses = _sorted_unique_strings(raw_resets_at_utc, "raw reset witness")
    if not witnesses:
        raise ValueError("raw_resets_at_utc must carry at least one witness")
    return {
        "kind": kind,
        "source": "codex",
        "account_key": account_key,
        "source_root_key": source_root_key,
        "logical_limit_key": logical_limit_key,
        "observed_slot": observed_slot,
        "window_minutes": window_minutes,
        "raw_resets_at_utc": witnesses,
        "canonical_resets_at_utc": canonical_resets_at_utc,
    }


#: #973 C7: raw quota evidence and verified corrections.
QUOTA_OCCURRENCE_KIND = "codex_quota_occurrence"
QUOTA_OCCURRENCE_VERSION = 1
_QUOTA_OCCURRENCE_KINDS = ("evidence", "transition")


def make_codex_quota_occurrence(
    *,
    occurrence: str,
    domain: str,
    quota: dict,
    account: "str | None",
    certificate: dict,
    predecessor: "dict | None" = None,
) -> dict:
    """Build a ``codex_quota_occurrence`` op (#973 spec 5.6, C7).

    ``occurrence`` is ``evidence`` (a raw reading the walk retains while it
    defers) or ``transition`` (a verified correction, which names its
    ``predecessor`` class digest and record id). ``quota`` is the observation
    payload without its ``kind``; ``account`` is the observation's stamp,
    carried in the payload because an op has no account sibling. ``at`` is
    the reading's capture time, so re-reading the same bytes rebuilds the same
    record; the journal dedupes it on its semantic content id, never on this
    record's id."""
    if occurrence not in _QUOTA_OCCURRENCE_KINDS:
        raise ValueError(f"unknown quota occurrence kind {occurrence!r}")
    if occurrence == "transition" and not isinstance(predecessor, dict):
        raise ValueError("a transition names its predecessor")
    if occurrence == "evidence" and predecessor is not None:
        raise ValueError("an evidence occurrence names no predecessor")
    quota = {k: v for k, v in quota.items() if k != "kind"}
    for name in ("source_root_key", "source_path", "line_offset",
                 "logical_limit_key", "captured_at_utc"):
        if quota.get(name) is None:
            raise ValueError(f"a quota occurrence needs {name}")
    payload = {
        "kind": QUOTA_OCCURRENCE_KIND,
        "version": QUOTA_OCCURRENCE_VERSION,
        "occurrence": occurrence,
        "domain": domain,
        "source_root_key": quota["source_root_key"],
        "source_path": quota["source_path"],
        "line_offset": quota["line_offset"],
        "logical_limit_key": quota["logical_limit_key"],
        "quota": quota,
        "account": account,
        "certificate": {
            "complete": bool(certificate.get("complete")),
            "unique": bool(certificate.get("unique")),
            "reason": certificate.get("reason"),
            "fingerprint": certificate.get("fingerprint"),
        },
        "predecessor": predecessor,
    }
    return make_op(str(quota["captured_at_utc"]), "codex-quota", payload)


def make_codex_window_attribution(
    at: str,
    *,
    account_key: str,
    source_root_key: str,
    logical_limit_key: str,
    observed_slot: str,
    window_minutes: int,
    raw_resets_at_utc,
    canonical_resets_at_utc: str,
) -> dict:
    """Build a ``codex_window_attribution`` op — the operator's durable
    assertion that one physical Codex quota window group belongs to one account
    (#500 spec §5).

    Ordinary ``content_id``, deliberately NOT a stable singleton id like the
    accounts cutover's: a fixed id would make assert -> retract -> reassert
    impossible, because the second assertion would collide with the first.
    """
    payload = _window_attribution_payload(
        WINDOW_ATTRIBUTION_KIND,
        account_key=account_key,
        source_root_key=source_root_key,
        logical_limit_key=logical_limit_key,
        observed_slot=observed_slot,
        window_minutes=window_minutes,
        raw_resets_at_utc=raw_resets_at_utc,
        canonical_resets_at_utc=canonical_resets_at_utc,
    )
    return make_op(at=_normalize_attribution_instant(at),
                   src=WINDOW_ATTRIBUTION_SRC, payload=payload)


def make_codex_window_attribution_retract(
    at: str,
    *,
    account_key: str,
    source_root_key: str,
    logical_limit_key: str,
    observed_slot: str,
    window_minutes: int,
    raw_resets_at_utc,
    canonical_resets_at_utc: str,
    retracted_assertion_ids,
) -> dict:
    """Build a ``codex_window_attribution_retract`` op (#500 spec §5, §7.2).

    Targets specific assertion op IDs rather than the group, so an older
    tombstone can never suppress a later reassertion: the reassertion carries a
    new content id that no earlier tombstone names.
    """
    payload = _window_attribution_payload(
        WINDOW_ATTRIBUTION_RETRACT_KIND,
        account_key=account_key,
        source_root_key=source_root_key,
        logical_limit_key=logical_limit_key,
        observed_slot=observed_slot,
        window_minutes=window_minutes,
        raw_resets_at_utc=raw_resets_at_utc,
        canonical_resets_at_utc=canonical_resets_at_utc,
    )
    targets = _sorted_unique_strings(
        retracted_assertion_ids, "retracted assertion id")
    if not targets:
        raise ValueError("retracted_assertion_ids must name at least one assertion")
    payload["retracted_assertion_ids"] = targets
    return make_op(at=_normalize_attribution_instant(at),
                   src=WINDOW_ATTRIBUTION_SRC, payload=payload)


# --------------------------------------------------------------------------
# #944: durable write-time Claude cost attribution decisions
# --------------------------------------------------------------------------

CLAUDE_COST_ACCOUNT_KIND = "claude_cost_account"
CLAUDE_COST_ACCOUNT_SRC = "claude-cost-account"
CLAUDE_COST_ACCOUNT_VERSION = 1
_CLAUDE_COST_ACCOUNT_KEYS = frozenset((
    "kind", "v", "rule", "basis", "reason", "account_key", "decided_at",
    "journal_hw", "closing_capture", "evidence", "items",
))
_HEX32_LEN = 32
_HEX64_LEN = 64


def _is_hex(value, length: int) -> bool:
    return (isinstance(value, str) and len(value) == length
            and all(ch in "0123456789abcdef" for ch in value))


def _nonneg_int(value) -> bool:
    return type(value) is int and value >= 0


def _valid_instant_text(value) -> bool:
    try:
        _lib_claude_attribution.capture_interval(value)
    except (ValueError, OverflowError):
        return False
    return True


def _valid_stamp(value) -> bool:
    """The two-shaped stamp rule: a present account is a real key, never the
    ``unattributed`` sentinel (NULL omits the field)."""
    return (isinstance(value, str) and bool(value)
            and value != _ATTRIBUTION_SENTINEL)


def _validate_claude_cost_item(item, basis: str) -> None:
    if not isinstance(item, list) or not item:
        raise ValueError("claude_cost_account item must be a non-empty list")
    form = item[0]
    preserved = basis == _lib_claude_attribution.BASIS_PRESERVED
    if form == _lib_claude_attribution.FORM_KEYED:
        size = 3 if preserved else 4
        if len(item) != size:
            raise ValueError("keyed item has the wrong shape")
        if not all(isinstance(v, str) and v for v in item[1:3]):
            raise ValueError("keyed item ids must be non-empty strings")
        if not preserved and item[3] is not None and not isinstance(
                item[3], str):
            raise ValueError("keyed item timestamp must be a string")
        return
    if form == _lib_claude_attribution.FORM_PHYSICAL:
        if preserved or len(item) != 5:
            raise ValueError("physical item has the wrong shape")
        if not _is_hex(item[1], _HEX32_LEN):
            raise ValueError("physical item location is not a location digest")
        if not _nonneg_int(item[2]) or not _is_hex(item[3], _HEX64_LEN):
            raise ValueError("physical item offset or digest is invalid")
        if item[4] is not None and not isinstance(item[4], str):
            raise ValueError("physical item timestamp must be a string")
        return
    if form == _lib_claude_attribution.FORM_LEGACY:
        if not preserved or len(item) != 5:
            raise ValueError("legacy item has the wrong shape")
        if not _is_hex(item[1], _HEX32_LEN):
            raise ValueError("legacy item location is not a location digest")
        if not _nonneg_int(item[2]) or not _is_hex(item[3], _HEX64_LEN):
            raise ValueError("legacy item offset or digest is invalid")
        projection = item[4]
        if (not isinstance(projection, list) or len(projection)
                != len(_lib_claude_attribution.PROJECTION_FIELDS)):
            raise ValueError("legacy item projection has the wrong shape")
        if _lib_claude_attribution.projection_sha256(projection) != item[3]:
            raise ValueError("legacy item digest does not match its projection")
        return
    raise ValueError(f"unknown claude_cost_account item form {form!r}")


def validate_claude_cost_account(payload: dict) -> None:
    """Validate one ``claude_cost_account`` payload (#944 spec 5.4);
    ``ValueError`` on any malformed field. A rejected payload is never
    applied."""
    if not isinstance(payload, dict):
        raise ValueError("claude_cost_account payload must be an object")
    unknown = set(payload) - _CLAUDE_COST_ACCOUNT_KEYS
    if unknown:
        raise ValueError(f"unknown claude_cost_account keys {sorted(unknown)}")
    if payload.get("kind") != CLAUDE_COST_ACCOUNT_KIND:
        raise ValueError("payload is not a claude_cost_account op")
    if payload.get("v") != CLAUDE_COST_ACCOUNT_VERSION or type(
            payload.get("v")) is not int:
        raise ValueError("claude_cost_account version is invalid")
    rule = payload.get("rule")
    if type(rule) is not int or rule < 1:
        raise ValueError("claude_cost_account rule is invalid")
    basis = payload.get("basis")
    if basis not in _lib_claude_attribution.BASES:
        raise ValueError("claude_cost_account basis is invalid")
    if basis == _lib_claude_attribution.BASIS_FALLBACK:
        if payload.get("reason") not in _lib_claude_attribution.FALLBACK_REASONS:
            raise ValueError("a fallback decision needs a known reason")
    elif "reason" in payload:
        raise ValueError("only a fallback decision carries a reason")
    if "account_key" in payload and not _valid_stamp(payload["account_key"]):
        raise ValueError("claude_cost_account account_key is invalid")
    if not _valid_instant_text(payload.get("decided_at")):
        raise ValueError("claude_cost_account decided_at is invalid")
    hw = payload.get("journal_hw")
    if (not isinstance(hw, list) or len(hw) != 2
            or not isinstance(hw[0], str) or not hw[0]
            or not _nonneg_int(hw[1])):
        raise ValueError("claude_cost_account journal_hw is invalid")
    capture = payload.get("closing_capture")
    if capture is not None or "closing_capture" in payload:
        if basis != _lib_claude_attribution.BASIS_AGREEMENT:
            raise ValueError("only an agreement uses a closing capture")
        if (not isinstance(capture, dict)
                or not set(capture) <= {"at", "account_key"}
                or not _valid_instant_text(capture.get("at"))):
            raise ValueError("claude_cost_account closing_capture is invalid")
        if "account_key" in capture and not _valid_stamp(capture["account_key"]):
            raise ValueError("closing capture account_key is invalid")
    if "evidence" in payload:
        evidence = payload["evidence"]
        if basis == _lib_claude_attribution.BASIS_PRESERVED:
            raise ValueError("preserved history carries no evidence")
        if not isinstance(evidence, list):
            raise ValueError("claude_cost_account evidence must be a list")
        for entry in evidence:
            if (not isinstance(entry, list) or len(entry) != 3
                    or not _valid_instant_text(entry[0])
                    or not isinstance(entry[1], str) or not entry[1]
                    or not _nonneg_int(entry[2])):
                raise ValueError("claude_cost_account evidence is invalid")
    items = payload.get("items")
    if not isinstance(items, list) or not items:
        raise ValueError("claude_cost_account needs at least one item")
    for item in items:
        _validate_claude_cost_item(item, basis)


def make_claude_cost_account(*, basis: str, reason: "str | None",
                             account_key: "str | None", decided_at: str,
                             journal_hw, closing_capture: "dict | None",
                             evidence: list, items: list) -> dict:
    """Build one ``claude_cost_account`` op: a homogeneous batch of durable
    Claude cost attribution decisions (#944 spec 5.4) sharing one basis,
    reason, account, rule version and closing capture.

    Two-shaped stamp rule: a real account rides ``payload.account_key`` and a
    NULL decision OMITS it -- never the literal ``unattributed``. The payload
    carries no credential, no transcript text and no clear-text path: physical
    and legacy items name their file by its location digest only."""
    record = claude_cost_account_op_unvalidated(
        basis=basis, reason=reason, account_key=account_key,
        decided_at=decided_at, journal_hw=journal_hw,
        closing_capture=closing_capture, evidence=evidence, items=items)
    validate_claude_cost_account(record["payload"])
    return record


def claude_cost_account_op_unvalidated(
        *, basis: str, reason: "str | None", account_key: "str | None",
        decided_at: str, journal_hw, closing_capture: "dict | None",
        evidence: list, items: list) -> dict:
    """The op ``make_claude_cost_account`` builds, WITHOUT validating it.

    Only for measuring a candidate line's encoded size (the batch builder
    sizes each batch from a one-item skeleton); never append its result --
    every appended op goes through ``make_claude_cost_account``."""
    payload = {
        "kind": CLAUDE_COST_ACCOUNT_KIND,
        "v": CLAUDE_COST_ACCOUNT_VERSION,
        "rule": _lib_claude_attribution.RULE_VERSION,
        "basis": basis,
        "decided_at": decided_at,
        "journal_hw": [str(journal_hw[0]), int(journal_hw[1])],
        "items": [list(item) for item in items],
    }
    if reason is not None:
        payload["reason"] = reason
    if account_key is not None:
        payload["account_key"] = account_key
    if closing_capture is not None:
        payload["closing_capture"] = dict(closing_capture)
    if evidence:
        payload["evidence"] = [list(entry) for entry in evidence]
    return make_op(at=decided_at, src=CLAUDE_COST_ACCOUNT_SRC, payload=payload)


# --------------------------------------------------------------------------
# segment naming + canonical order
# --------------------------------------------------------------------------

def segment_name(now_utc: dt.datetime) -> str:
    """``observations-YYYY-MM.jsonl`` for the UTC calendar month of ``now_utc``.

    A tz-aware datetime is converted to UTC first (spec §4.1: segments are cut
    by the UTC month of the append); a naive datetime is treated as UTC."""
    if now_utc.tzinfo is not None:
        now_utc = now_utc.astimezone(dt.timezone.utc)
    return f"{SEGMENT_PREFIX}{now_utc.year:04d}-{now_utc.month:02d}.jsonl"


def segment_sort_key(name: str) -> tuple:
    """Canonical segment order key (spec §4.1): bootstrap segments first, then
    observation segments, each class lexicographic by name. Anything else sorts
    last so a stray file can never wedge before real segments."""
    if name.startswith(BOOTSTRAP_PREFIX):
        return (0, name)
    if name.startswith(SEGMENT_PREFIX):
        return (1, name)
    return (2, name)


# --------------------------------------------------------------------------
# torn-tail scan
# --------------------------------------------------------------------------

def valid_tail_offset(chunk: bytes, chunk_start: int) -> int:
    """Absolute file offset just past the last ``\\n`` in ``chunk``.

    ``chunk`` is the file's final ≤64 KiB window; ``chunk_start`` is that
    window's absolute file offset. Used by the appender to ``ftruncate`` a torn
    tail back to the last complete line (spec §4.3). When the window holds no
    newline at all, returns ``chunk_start`` (the whole window is one incomplete
    line — the appender treats a >64 KiB such window as a hard error)."""
    idx = chunk.rfind(b"\n")
    if idx == -1:
        return chunk_start
    return chunk_start + idx + 1


# --------------------------------------------------------------------------
# decode helper
# --------------------------------------------------------------------------

def iter_decoded(lines):
    """Yield ``(offset, decode_line(raw))`` for each ``(offset, raw)`` in
    ``lines`` — a thin pairing helper so the ingester can count malformed lines
    (``None`` results) while keeping their offsets for diagnostics."""
    for offset, raw in lines:
        yield offset, decode_line(raw)
