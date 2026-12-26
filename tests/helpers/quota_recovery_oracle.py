"""Independent oracle for #973's production-shaped verification (spec 8.3).

Design record: ``docs/superpowers/specs/2026-12-19-973-codex-quota-history-recovery-design.md``
§8.3. This module imports NO ``bin/`` product module: it re-derives what the
placement must produce from the spec's text (5.2, 5.4, 5.5) over the frozen
journal, the route's recorded appends and the frozen raw rollouts, and reads
the routes' stores by table name only. It extends ``quota_projection_dump``
(whose canonical dump and table constants import nothing from ``bin/``).

The API:

``expected_state(frozen_journal, route_appends, frozen_raw, ...) -> OracleState``
    The expected counted readings, owners, occurrences, placements, chain
    outcomes, conflicts, obligations and retained journal-only readings, plus
    (from an optional reference route) the classes the oracle does not derive
    itself: canonical witnesses, file decisions, spend ownership, the stats
    projection and the alert populations.
``compare(actual_db_paths, expected) -> Differences``
    Every §8.3 comparison class, each reported on its own. A missing table is
    refused (``MissingTable``), never read as empty.
``perturb(db_path, kind)`` / ``perturbation_detected(kind, found, baseline)``
    The controls: ``dropped_class``, ``doubled_class``, ``wrong_owner``,
    ``moved_witness``, ``skipped_transition``, ``reordered_chain``.

Recorded decisions:
- NULL and ``'unattributed'`` are one account (spec 5.12).
- Per-pass provenance (ids, generations, completion and decision stamps) is
  excluded, as ``quota_projection_dump`` excludes it.
- The oracle's transition state is the record id that made the winner win;
  it does not recompute the product's class digests, so a transition applies
  when its predecessor names that record (spec 5.5 condition 1, by id).
- Canonical witnesses, file decisions, spend, projection and alerts are
  compared against a reference route (``actual_state`` of a pinned run): the
  spec compares them across routes, and deriving anchors independently would
  restate the resolver rather than check it.
"""
from __future__ import annotations

import collections
import dataclasses
import datetime as dt
import hashlib
import json
import os
import pathlib
import re
import sqlite3
from typing import Iterable, Mapping

try:  # package import under pytest (`tests/helpers` is a package)
    from .quota_projection_dump import canonical_projection_dump
except ImportError:  # pragma: no cover — run as a loose script
    from quota_projection_dump import canonical_projection_dump  # type: ignore

UTC = dt.timezone.utc
UNATTRIBUTED = "unattributed"

#: The §8.3 comparison classes, each reported independently.
DERIVED_CLASSES = ("counted", "owners", "occurrences", "placements", "chains",
                   "conflicts", "ledger", "retained", "appends")
REFERENCE_CLASSES = ("witnesses", "decisions", "spend", "projection",
                     "alerts")
COMPARISON_CLASSES = DERIVED_CLASSES + REFERENCE_CLASSES

PERTURBATIONS = {
    # kind -> the comparison class that must report it
    "dropped_class": "counted",
    "doubled_class": "counted",
    "wrong_owner": "owners",
    "moved_witness": "witnesses",
    "skipped_transition": "chains",
    "reordered_chain": "occurrences",
}

_KIND_RANK = {"obs": 0, "transition": 1, "evidence": 1, "legacy": 2,
              "cacheOnly": 3}
_JOURNAL_KINDS = ("obs", "transition", "evidence")
_OBSERVATION_KINDS = ("obs", "evidence", "legacy", "cacheOnly")
_ROLLOUT_DATE = re.compile(r"^rollout-(\d{4})-(\d{2})-(\d{2})T")
_OBLIGATION_KEY = "codex_quota_recovery_obligation"


class MissingTable(RuntimeError):
    """A table the oracle compares does not exist: never read as empty."""


# --------------------------------------------------------------------------
# normalization
# --------------------------------------------------------------------------

def account(value):
    """NULL and the `unattributed` sentinel are one account (spec 5.12)."""
    return None if value in (None, UNATTRIBUTED) else str(value)


def utc(value) -> "str | None":
    """One spelling of an instant: UTC, ISO-8601, `Z`."""
    if value is None:
        return None
    try:
        parsed = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return str(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC).isoformat().replace("+00:00", "Z")


def domain_of(root_key: str, source_path: str) -> str:
    """Spec 5.2: an identity, except that an `archived_sessions/<name>`
    spelling joins its dated `sessions/YYYY/MM/DD/<name>` counterpart."""
    path = pathlib.PurePosixPath(str(source_path))
    if path.parent.name == "archived_sessions":
        name = path.name[:-4] if path.name.endswith(".zst") else path.name
        match = _ROLLOUT_DATE.match(name)
        if match:
            path = (path.parent.parent / "sessions" / match.group(1)
                    / match.group(2) / match.group(3) / name)
    return f"{root_key}\x1f{path}"


def reading_class(payload: Mapping) -> tuple:
    """Spec 5.2's class, from stored values: capture instant, slot, logical
    limit key, window minutes, used percent, reported reset, limit name."""
    return (utc(payload.get("captured_at_utc")),
            str(payload.get("observed_slot") or ""),
            str(payload.get("logical_limit_key") or ""),
            int(payload.get("window_minutes") or 0),
            float(payload.get("used_percent")),
            utc(payload.get("resets_at_utc")),
            payload.get("limit_name"))


def instant_key(cls: tuple) -> tuple:
    """The class without used percent."""
    return cls[:4] + cls[5:]


# --------------------------------------------------------------------------
# the frozen journal
# --------------------------------------------------------------------------

def _segment_order(name: str) -> tuple:
    return (0 if name.startswith("bootstrap") else 1, name)


def journal_sizes(journal_dir) -> "dict[str, int]":
    """Each segment's size: the frozen point a route's appends start at."""
    return {p.name: p.stat().st_size
            for p in pathlib.Path(journal_dir).glob("*.jsonl")}


def read_journal(journal_dir, *, start_sizes: "Mapping[str, int] | None" = None,
                 end_sizes: "Mapping[str, int] | None" = None,
                 ) -> "list[tuple[dict, tuple[str, int]]]":
    """Every complete record of a journal directory as ``(record,
    (segment, line_start))``, in canonical segment order. The coordinate is
    the byte offset the record's line starts at, as a replayed occurrence
    stores it; a record journaled twice keeps its first coordinate. ``start_sizes`` skips each segment's
    first bytes and ``end_sizes`` stops at them, so ``end_sizes=frozen`` is
    the frozen journal and ``start_sizes=frozen`` a route's appends. A torn
    final line is not a record."""
    out = []
    journal_dir = pathlib.Path(journal_dir)
    names = sorted((p.name for p in journal_dir.glob("*.jsonl")),
                   key=_segment_order)
    for name in names:
        data = (journal_dir / name).read_bytes()
        if end_sizes is not None:
            data = data[:int(end_sizes.get(name, 0))]
        offset = int((start_sizes or {}).get(name, 0))
        while True:
            end = data.find(b"\n", offset)
            if end < 0:
                break
            raw, start = data[offset:end], offset
            offset = end + 1
            try:
                record = json.loads(raw)
            except ValueError:
                continue
            if isinstance(record, dict) and isinstance(record.get("t"), str):
                out.append((record, (name, start)))
    return out


@dataclasses.dataclass(frozen=True)
class OracleOccurrence:
    occurrence_id: str
    kind: str
    domain: str
    identity: "tuple[str, str]"
    key: "tuple[int, str]"
    cls: tuple
    coordinate: "tuple[str, int] | None"
    predecessor: "str | None"     # the record id the transition replaces
    certified: bool
    account: "str | None"
    payload_digest: str


def _payload_digest(payload: Mapping) -> str:
    return hashlib.sha256(json.dumps(
        payload, sort_keys=True, separators=(",", ":"),
        default=str).encode()).hexdigest()


#: The id prefix of a cutover-exported line, ``b:<table>:<rowid>``.
_BOOTSTRAP_PREFIX = "b:"


def base_id(occurrence_id: str) -> str:
    """The journal record id an occurrence id names (``occurrence_key``'s
    inverse for a bootstrap id; a content id is its own)."""
    return occurrence_id.split("#", 1)[0]


def occurrence_key(record_id: str, domain: str, key, cls: tuple,
                   acct) -> str:
    """The oracle's identity of one journal occurrence.

    A content id (``o:``) names one line's content and is used as it is. A
    bootstrap id names a cache rowid that later bootstrap passes reuse for
    other readings, in other domains and in the same one, so keyed by the id
    alone a later reading overwrote an earlier one's placement. It is keyed by the id together
    with the reading's domain, key, class and stamp. ``actual_state`` maps
    the product's stored id onto the same key, so both sides compare."""
    if not record_id.startswith(_BOOTSTRAP_PREFIX):
        return record_id
    digest = hashlib.sha256(json.dumps(
        [domain, list(key), list(cls), acct], separators=(",", ":"),
        default=str).encode()).hexdigest()[:16]
    return f"{record_id}#{digest}"


def occurrence_of(record: dict, coordinate) -> "OracleOccurrence | None":
    """A journal record as an occurrence, or None when it carries no Codex
    quota reading."""
    payload = record.get("payload") or {}
    if (record.get("t") == "obs" and record.get("provider") == "codex"
            and payload.get("kind") == "quota_window_snapshot"):
        kind, quota, stamp, pred, cert = (
            "obs", payload, record.get("account"), None, True)
    elif payload.get("kind") == "codex_quota_occurrence":
        kind = payload.get("occurrence")
        quota = payload.get("quota") or {}
        stamp = payload.get("account")
        pred = (payload.get("predecessor") or {}).get("record_id")
        certificate = payload.get("certificate") or {}
        cert = bool(certificate.get("complete") and certificate.get("unique"))
    else:
        return None
    if kind not in _JOURNAL_KINDS or not isinstance(record.get("id"), str):
        return None
    try:
        cls = reading_class(quota)
        identity = (str(quota["source_root_key"]), str(quota["source_path"]))
        key = (int(quota["line_offset"]), str(quota["logical_limit_key"]))
    except (KeyError, TypeError, ValueError):
        return None
    domain = domain_of(*identity)
    return OracleOccurrence(
        occurrence_id=occurrence_key(record["id"], domain, key, cls,
                                     account(stamp)),
        kind=kind, domain=domain, identity=identity, key=key, cls=cls,
        coordinate=None if coordinate is None else (
            str(coordinate[0]), int(coordinate[1])),
        predecessor=None if pred is None else str(pred), certified=cert,
        account=account(stamp), payload_digest=_payload_digest(quota))


# --------------------------------------------------------------------------
# the compact occurrence store (#973 Amendment A2-5), read by table name
# --------------------------------------------------------------------------

#: The stored codes of an occurrence's kind and placement, and the payload
#: tuple's field order, as the amendment records them. Restated here, not
#: imported, so a change to the product's encoding fails this reader.
_KIND_CODE = {0: "obs", 1: "transition", 2: "evidence", 3: "legacy",
              4: "cacheOnly"}
_PLACEMENT_CODE = {0: "counted", 1: "alias", 2: "superseded", 3: "evidence",
                   4: "conflict"}
_TUPLE_FIELDS = ("observed_slot", "limit_id", "limit_name", "window_minutes",
                 "used_percent", "resets_at_utc", "plan_type",
                 "individual_limit_json", "reached_type", "observed_model")


def _stored_id(blob) -> str:
    """An occurrence id from its stored bytes: a tag byte, then the content
    id's 8 bytes, a bootstrap occurrence's digest, rowid and table (the
    quota table under its own tag), an occurrence record's or a local id's
    16 bytes, or the literal text."""
    blob = bytes(blob)
    tag, body = blob[0], blob[1:]
    if tag == 1:
        return "o:" + body.hex()
    if tag == 2:
        return (f"b:{body[16:].decode()}:"
                f"{int.from_bytes(body[8:16], 'big')}#{body[:8].hex()}")
    if tag == 3:
        return "qo:" + body.hex()
    if tag == 4:
        return "ql:" + body.hex()
    if tag == 5:  # a quota_window_snapshots bootstrap id (#973 A3-1)
        return (f"b:quota_window_snapshots:"
                f"{int.from_bytes(body[8:16], 'big')}#{body[:8].hex()}")
    return body.decode()


def stored_occurrences(conn) -> "list[dict]":
    """Every stored occurrence: its id, kind, domain, identity, key,
    coordinate, placement (``unplaced`` without a placement row), its full
    payload (the columns and the version-1 tuple, the stamp present when the
    tuple carries it) and the file identities its identity was read under."""
    _require(conn, "codex_quota_occurrences", "codex_quota_placements",
             "codex_quota_domains", "codex_quota_identities",
             "codex_quota_limit_keys", "codex_quota_segments",
             "codex_quota_file_identities")
    files = collections.defaultdict(list)
    for fid, identity_id in conn.execute(
            "SELECT file_identity, identity_id "
            "FROM codex_quota_file_identities"):
        files[identity_id].append(fid)
    out = []
    for (oid, domain, root, path, offset, limit, kind, segment, coff,
         captured, payload_text, placement, identity_id) in conn.execute(
            "SELECT o.occurrence_id, d.domain, i.source_root_key, "
            "i.source_path, o.line_offset, l.logical_limit_key, o.kind, "
            "s.segment, o.coord_offset, o.captured_at_utc, o.payload, "
            "p.placement, o.identity_id "
            "FROM codex_quota_occurrences o "
            "JOIN codex_quota_domains d ON d.domain_id = o.domain_id "
            "JOIN codex_quota_identities i ON i.identity_id = o.identity_id "
            "JOIN codex_quota_limit_keys l ON l.limit_id = o.limit_id "
            "LEFT JOIN codex_quota_segments s ON s.segment_id = o.segment_id "
            "LEFT JOIN codex_quota_placements p "
            "ON p.domain_id = o.domain_id "
            "AND p.occurrence_rowid = o.occurrence_rowid "
            "ORDER BY o.occurrence_rowid"):
        values = json.loads(payload_text)
        if values[0] != 1:
            raise ValueError(f"unknown payload tuple version {values[0]!r}")
        payload = {"source": "codex", "source_root_key": root,
                   "source_path": path, "line_offset": offset,
                   "logical_limit_key": limit, "captured_at_utc": captured,
                   **dict(zip(_TUPLE_FIELDS, values[1:]))}
        if len(values) == len(_TUPLE_FIELDS) + 2:
            payload["account"] = values[-1]
        out.append({
            "occurrence_id": _stored_id(oid), "kind": _KIND_CODE[kind],
            "domain": domain, "identity": (root, path),
            "key": (int(offset), str(limit)),
            "coordinate": None if segment is None else (segment, coff),
            "placement": ("unplaced" if placement is None
                          else _PLACEMENT_CODE[placement]),
            "payload": payload,
            "file_identities": tuple(files.get(identity_id, ())),
        })
    return out


def cache_local_occurrences(cache_path) -> "list[OracleOccurrence]":
    """The `legacy` and `cacheOnly` occurrences of a store: cache-local
    evidence the journal cannot supply (spec 5.2), read by table name."""
    with _ro(cache_path) as conn:
        rows = [(o["occurrence_id"], o["kind"], *o["identity"], *o["key"],
                 o["payload"]) for o in stored_occurrences(conn)
                if o["kind"] in ("legacy", "cacheOnly")]
    out = []
    for oid, kind, root, path, offset, limit, payload in rows:
        out.append(OracleOccurrence(
            occurrence_id=oid, kind=kind, domain=domain_of(root, path),
            identity=(root, path), key=(int(offset), str(limit)),
            cls=reading_class(payload), coordinate=None, predecessor=None,
            certified=False, account=account(payload.get("account")),
            payload_digest=_payload_digest(payload)))
    return out


# --------------------------------------------------------------------------
# the placement, re-derived from the spec text
# --------------------------------------------------------------------------

def _rank(o: OracleOccurrence) -> tuple:
    coordinate = (1, "", 0) if o.coordinate is None else (0, *o.coordinate)
    return (_KIND_RANK[o.kind], coordinate, o.cls[0] or "",
            o.payload_digest, o.occurrence_id)


def _match(occs, key, established, state_cls, chain, new) -> bool:
    """Spec 5.5 condition 3 over the whole occurrence set."""
    instant = instant_key(established.cls)
    if instant_key(new) != instant or new == state_cls:
        return False
    allowed = set(chain) | {new}
    observations = 0
    for o in occs:
        if instant_key(o.cls) != instant:
            continue
        if o.key != key:
            return False
        if o.kind == "transition":
            continue
        if o.cls not in allowed:
            return False
        if o.kind in _OBSERVATION_KINDS:
            observations += 1
    return observations == 1


@dataclasses.dataclass(frozen=True)
class Counted:
    domain: str
    key: "tuple[int, str]"
    cls: tuple
    measurement: str        # occurrence id
    owner: "str | None"


def place_domain(occurrences: "Iterable[OracleOccurrence]", decisions=None
                 ) -> "tuple[list[Counted], dict[str, str]]":
    """The minimum-eligible sweep (spec 5.4) with transitions (5.5) for one
    domain: its counted readings and every occurrence's placement."""
    best: "dict[str, OracleOccurrence]" = {}
    for o in occurrences:
        prior = best.get(o.occurrence_id)
        if prior is None or _rank(o) < _rank(prior):
            best[o.occurrence_id] = o
    occs = sorted(best.values(), key=lambda o: (o.key, _rank(o)))
    by_key = collections.defaultdict(list)
    for o in occs:
        by_key[o.key].append(o)
    counted_key: "dict[tuple, tuple]" = {}
    retired: "set[tuple]" = set()
    counted: "list[Counted]" = []
    measurement_of: "dict[tuple, str]" = {}
    for key in sorted(by_key):
        at_key = sorted(by_key[key], key=_rank)
        contenders = [o for o in at_key
                      if o.cls not in counted_key and o.cls not in retired]
        if not contenders:
            continue
        established = contenders[0]
        state_cls, state_id = established.cls, established.occurrence_id
        chain = {established.cls}
        displaced = []
        for t in sorted((o for o in at_key if o.kind == "transition"),
                        key=lambda o: ((1, "", 0) if o.coordinate is None
                                       else (0, *o.coordinate),
                                       o.payload_digest, o.occurrence_id)):
            # By record id: a product predecessor names its winner's
            # occurrence, whose bootstrap id carries a suffix of its own.
            if (t.predecessor is None or base_id(t.predecessor)
                    != base_id(state_id) or not t.certified):
                continue
            if not _match(occs, key, established, state_cls, chain, t.cls):
                continue
            displaced.append(state_cls)
            state_cls, state_id = t.cls, t.occurrence_id
            chain.add(t.cls)
        counted_key[state_cls] = key
        retired |= {c for c in displaced if c != state_cls}
        measurement_of[state_cls] = state_id
        owner = established.account
        if decisions is not None:
            decided = decisions(established.identity, key[0])
            if decided is not _NO_DECISION:
                owner = account(decided)
        counted.append(Counted(established.domain, key, state_cls, state_id,
                               owner))
    placement = {}
    for o in occs:
        home = counted_key.get(o.cls)
        if home is not None:
            if home == o.key:
                placement[o.occurrence_id] = (
                    "counted" if o.occurrence_id == measurement_of[o.cls]
                    else "alias")
            elif o.key < home:
                placement[o.occurrence_id] = "evidence"
            else:
                placement[o.occurrence_id] = "alias"
        elif o.cls in retired:
            placement[o.occurrence_id] = "superseded"
        else:
            placement[o.occurrence_id] = "conflict"
    return counted, placement


_NO_DECISION = object()


def decisions_from_cache(cache_path):
    """The durable range decisions of a store, as ``decide(identity,
    offset)``: the account of the range holding ``offset`` in the file's one
    incarnation, or "no decision" when none or several incarnations hold
    ranges (the attribution oracle declines then).

    A quota identity reaches its durable file identity through the mapping
    the product records for exactly this lookup
    (`codex_quota_file_identities`, A2-5); `codex_session_files` has no such
    column, and an absent cursor (a retired root) must still resolve. An
    identity recorded under two file identities is not resolved."""
    with _ro(cache_path) as conn:
        _require(conn, "codex_file_accounts", "codex_quota_file_identities",
                 "codex_quota_identities")
        files = conn.execute(
            "SELECT DISTINCT i.source_root_key, i.source_path, "
            "f.file_identity FROM codex_quota_file_identities f "
            "JOIN codex_quota_identities i "
            "ON i.identity_id = f.identity_id").fetchall()
        ranges = conn.execute(
            "SELECT file_identity, incarnation, from_offset, account_key "
            "FROM codex_file_accounts").fetchall()
    by_file = collections.defaultdict(list)
    for identity, incarnation, offset, acct in ranges:
        by_file[identity].append((int(incarnation), int(offset), acct))
    identities = collections.defaultdict(set)
    for root, path, fid in files:
        identities[(root, path)].add(fid)
    identity_of = {key: next(iter(fids)) for key, fids in identities.items()
                   if len(fids) == 1}

    def decide(identity, offset):
        spans = by_file.get(identity_of.get(tuple(identity)))
        if not spans or len({s[0] for s in spans}) != 1:
            return _NO_DECISION
        held = [s for s in sorted(spans, key=lambda s: s[1])
                if s[1] <= offset]
        return held[-1][2] if held else _NO_DECISION
    return decide


# --------------------------------------------------------------------------
# raw readings
# --------------------------------------------------------------------------

def raw_readings(rollout_path) -> "list[dict]":
    """The quota readings of a plain `.jsonl` rollout, independently parsed:
    every `token_count` event's `rate_limits` slots, with the line's start
    offset and timestamp. Used to judge appends and journal-only readings by
    instant and percent; the logical limit key is the product's and is not
    reproduced here."""
    out = []
    data = pathlib.Path(rollout_path).read_bytes()
    offset = 0
    for line in data.split(b"\n"):
        start, offset = offset, offset + len(line) + 1
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        payload = obj.get("payload") if isinstance(obj, dict) else None
        if not isinstance(payload, dict) or payload.get("type") != "token_count":
            continue
        limits = (payload.get("info") or {}).get("rate_limits") or (
            payload.get("rate_limits") or {})
        for slot in ("primary", "secondary"):
            window = limits.get(slot) if isinstance(limits, dict) else None
            if not isinstance(window, dict) or "used_percent" not in window:
                continue
            reset = window.get("resets_at")
            out.append({
                "line_offset": start, "observed_slot": slot,
                "captured_at_utc": utc(obj.get("timestamp")),
                "window_minutes": window.get("window_minutes"),
                "used_percent": float(window["used_percent"]),
                "resets_at_utc": (utc(dt.datetime.fromtimestamp(
                    int(reset), UTC).isoformat())
                    if isinstance(reset, (int, float)) else utc(reset)),
                "limit_name": limits.get("limit_name"),
            })
    return out


def _raw_key(reading: Mapping) -> tuple:
    return (utc(reading.get("captured_at_utc")),
            str(reading.get("observed_slot") or ""),
            float(reading.get("used_percent")),
            utc(reading.get("resets_at_utc")))


# --------------------------------------------------------------------------
# expected state
# --------------------------------------------------------------------------

@dataclasses.dataclass
class OracleState:
    counted: collections.Counter
    owners: dict
    occurrences: dict
    placements: dict
    chains: dict
    conflicts: set
    ledger: dict
    retained: set          # journal-only obs ids: kept, placed as expected
    unexpected_appends: list
    reference: "dict | None" = None


def expected_state(frozen_journal, route_appends, frozen_raw, *,
                   cache_local: "Iterable[OracleOccurrence]" = (),
                   decisions=None, reference: "dict | None" = None
                   ) -> OracleState:
    """What every route must hold (spec 8.3).

    ``frozen_journal`` is a journal directory or an iterable of ``(record,
    coordinate)``; ``route_appends`` the route's appended ``(record,
    coordinate)`` pairs (``read_journal(dir, start_sizes=frozen_sizes)``);
    ``frozen_raw`` maps a stored ``source_path`` to its raw readings
    (``raw_readings``; for arm S, every generation's readings), or is None
    to skip the two raw-backed checks: which journal-only readings must be
    retained, and that every appended occurrence carries a raw reading.
    ``cache_local`` adds `legacy`/`cacheOnly` evidence; ``decisions`` is
    ``decisions_from_cache`` of the frozen store or None (stamps own);
    ``reference`` is ``actual_state`` of a reference route."""
    if isinstance(frozen_journal, (str, os.PathLike)):
        frozen_journal = read_journal(frozen_journal)
    appends = list(route_appends or ())
    occs = [o for o in (occurrence_of(rec, coord)
                        for rec, coord in [*frozen_journal, *appends])
            if o is not None]
    occs.extend(cache_local)
    by_domain = collections.defaultdict(list)
    for o in occs:
        by_domain[o.domain].append(o)
    counted = collections.Counter()
    owners, placements, chains = {}, {}, {}
    for domain in sorted(by_domain):
        readings, placed = place_domain(by_domain[domain], decisions)
        placements.update(placed)
        for reading in readings:
            counted[(reading.domain, reading.key, reading.cls)] += 1
            owners[(reading.domain, reading.key)] = reading.owner
            chains[(reading.domain, reading.key)] = reading.measurement
    occurrences = {}
    for o in sorted((o for o in occs if o.kind in _JOURNAL_KINDS),
                    key=_rank, reverse=True):   # the first coordinate wins
        occurrences[o.occurrence_id] = (o.kind, o.domain, o.key, o.coordinate)
    conflicts = {(o.domain, o.key, o.cls) for o in occs
                 if placements.get(o.occurrence_id) == "conflict"}
    retained, unexpected = set(), []
    if frozen_raw is not None:
        raw = {path: {_raw_key(r) for r in readings}
               for path, readings in frozen_raw.items()}
        for o in occs:
            if o.kind == "obs" and o.identity[1] in raw and (
                    _raw_key(dict(zip(
                        ("captured_at_utc", "observed_slot",
                         "logical_limit_key", "window_minutes",
                         "used_percent", "resets_at_utc"), o.cls)))
                    not in raw[o.identity[1]]):
                retained.add(o.occurrence_id)
        for rec, coord in appends:
            o = occurrence_of(rec, coord)
            if o is None or o.kind == "obs":
                continue
            key = _raw_key(dict(zip(
                ("captured_at_utc", "observed_slot", "logical_limit_key",
                 "window_minutes", "used_percent", "resets_at_utc"), o.cls)))
            if key not in raw.get(o.identity[1], set()):
                unexpected.append(o.occurrence_id)
    return OracleState(
        counted=counted, owners=owners, occurrences=occurrences,
        placements=placements, chains=chains, conflicts=conflicts,
        ledger={"obligation": False, "reread_debt": 0,
                "projection_incomplete": False},
        retained=retained, unexpected_appends=unexpected,
        reference=reference)


# --------------------------------------------------------------------------
# actual state
# --------------------------------------------------------------------------

class _ro:
    """A read-only connection context (`mode=ro`); never creates a file."""

    def __init__(self, path):
        self.path = pathlib.Path(path)

    def __enter__(self) -> sqlite3.Connection:
        if not self.path.exists():
            raise MissingTable(f"database {self.path} is absent")
        self.conn = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True)
        return self.conn

    def __exit__(self, *exc) -> None:
        self.conn.close()


def _require(conn, *tables) -> None:
    for table in tables:
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                        "AND name=?", (table,)).fetchone() is None:
            raise MissingTable(table)


def actual_state(actual_db_paths: Mapping) -> dict:
    """The interpreted state of one route's stores (``{"cache": path,
    "stats": path}``), per comparison class. Refuses a missing table."""
    state: dict = {}
    with _ro(actual_db_paths["cache"]) as conn:
        _require(conn, "quota_window_snapshots", "codex_quota_occurrences",
                 "codex_quota_placements", "codex_quota_dirty_domains",
                 "codex_quota_reread_debt", "cache_meta",
                 "codex_file_accounts", "codex_file_incarnations",
                 "codex_window_attributions", "codex_session_entries")
        rows = conn.execute(
            "SELECT source_root_key, source_path, line_offset, "
            "logical_limit_key, captured_at_utc, observed_slot, "
            "window_minutes, used_percent, resets_at_utc, limit_name, "
            "account_key, canonical_resets_at_utc "
            "FROM quota_window_snapshots WHERE source = 'codex'").fetchall()
        counted, owners, witnesses = collections.Counter(), {}, {}
        for (root, path, offset, limit, captured, slot, minutes, used,
             reset, name, acct, canonical) in rows:
            domain, key = domain_of(root, path), (int(offset), str(limit))
            cls = reading_class({
                "captured_at_utc": captured, "observed_slot": slot,
                "logical_limit_key": limit, "window_minutes": minutes,
                "used_percent": used, "resets_at_utc": reset,
                "limit_name": name})
            counted[(domain, key, cls)] += 1
            owners[(domain, key)] = account(acct)
            witnesses[(domain, key)] = utc(canonical)
        occurrences, placements, chains, conflicts = {}, {}, {}, set()
        for stored in stored_occurrences(conn):
            oid, kind, placement, payload = (
                stored["occurrence_id"], stored["kind"], stored["placement"],
                stored["payload"])
            (root, path), (offset, limit) = stored["identity"], stored["key"]
            seg, coff = stored["coordinate"] or (None, None)
            domain, key = domain_of(root, path), (int(offset), str(limit))
            oid = occurrence_key(base_id(oid), domain, key,
                                 reading_class(payload),
                                 account(payload.get("account")))
            placements[oid] = placement
            if kind in _JOURNAL_KINDS:
                occurrences[oid] = (kind, domain, key, None if seg is None
                                    else (str(seg), int(coff)))
            if placement == "counted":
                chains[(domain, key)] = oid
            elif placement == "conflict":
                conflicts.add((domain, key, reading_class(payload)))
        obligation = conn.execute(
            "SELECT 1 FROM cache_meta WHERE key = ?",
            (_OBLIGATION_KEY,)).fetchone() is not None
        debt = conn.execute(
            "SELECT COUNT(*) FROM codex_quota_reread_debt").fetchone()[0]
        decisions = {
            "file_accounts": sorted(conn.execute(
                "SELECT file_identity, incarnation, from_offset, root_scope, "
                "account_key FROM codex_file_accounts").fetchall(),
                key=repr),
            "incarnations": sorted(conn.execute(
                "SELECT file_identity, incarnation "
                "FROM codex_file_incarnations").fetchall(), key=repr),
            "assertions": sorted(conn.execute(
                "SELECT op_id, account_key, source_root_key, "
                "logical_limit_key, observed_slot, window_minutes, "
                "raw_resets_at_utc, canonical_resets_at_utc "
                "FROM codex_window_attributions "
                "WHERE retracted_by_op_id IS NULL").fetchall(), key=repr),
            "tombstones": sorted(conn.execute(
                "SELECT op_id, retracted_by_op_id "
                "FROM codex_window_attributions "
                "WHERE retracted_by_op_id IS NOT NULL").fetchall(), key=repr),
        }
        spend = collections.Counter()
        for root, path, acct, n in conn.execute(
                "SELECT source_root_key, source_path, account_key, COUNT(*) "
                "FROM codex_session_entries "
                "GROUP BY source_root_key, source_path, account_key"):
            spend[(root, path, account(acct))] += int(n)
    with _ro(actual_db_paths["stats"]) as stats:
        _require(stats, "quota_window_blocks", "quota_percent_milestones",
                 "quota_threshold_events", "quota_alert_arming",
                 "stats_quota_projection_state")
        incomplete = stats.execute(
            "SELECT incomplete FROM stats_quota_projection_state "
            "WHERE id = 1").fetchone()
        dump = canonical_projection_dump(stats)
    state.update(
        counted=counted, owners=owners, occurrences=occurrences,
        placements=placements, chains=chains, conflicts=conflicts,
        ledger={"obligation": obligation, "reread_debt": int(debt),
                "projection_incomplete": bool(incomplete and incomplete[0])},
        witnesses=witnesses, decisions=decisions, spend=spend,
        projection={k: dump[k] for k in ("blocks", "milestones")},
        alerts={k: dump[k] for k in ("threshold_events", "alert_arming")})
    return state


# --------------------------------------------------------------------------
# comparison
# --------------------------------------------------------------------------

@dataclasses.dataclass
class Differences:
    by_class: dict
    unchecked: tuple

    def __bool__(self) -> bool:
        return bool(self.by_class)

    @property
    def classes(self) -> set:
        return set(self.by_class)


def _diff(expected, actual):
    if isinstance(expected, collections.Counter):
        missing = expected - actual
        extra = actual - expected
        return None if not missing and not extra else {
            "missing": dict(missing), "extra": dict(extra)}
    if isinstance(expected, dict):
        keys = set(expected) | set(actual)
        changed = {k: (expected.get(k), actual.get(k)) for k in keys
                   if expected.get(k, _NO_DECISION)
                   != actual.get(k, _NO_DECISION)}
        return changed or None
    if isinstance(expected, set):
        return None if expected == actual else {
            "missing": expected - actual, "extra": actual - expected}
    return None if expected == actual else (expected, actual)


def compare(actual_db_paths: Mapping, expected: OracleState) -> Differences:
    """Every §8.3 class of one route against ``expected``. Reference classes
    are compared only when ``expected.reference`` is set (else listed as
    unchecked)."""
    actual = actual_state(actual_db_paths)
    found: dict = {}
    for name in ("counted", "owners", "occurrences", "placements", "chains",
                 "conflicts", "ledger"):
        delta = _diff(getattr(expected, name), actual[name])
        if delta is not None:
            found[name] = delta
    lost = {oid: (expected.placements.get(oid), actual["placements"].get(oid))
            for oid in expected.retained
            if actual["placements"].get(oid) != expected.placements.get(oid)}
    if lost:
        found["retained"] = lost
    if expected.unexpected_appends:
        found["appends"] = list(expected.unexpected_appends)
    unchecked = ()
    if expected.reference is None:
        unchecked = REFERENCE_CLASSES
    else:
        for name in REFERENCE_CLASSES:
            delta = _diff(expected.reference[name], actual[name])
            if delta is not None:
                found[name] = delta
    return Differences(by_class=found, unchecked=unchecked)


# --------------------------------------------------------------------------
# perturbation controls
# --------------------------------------------------------------------------

def perturbation_detected(kind: str, found: Differences,
                          baseline: Differences) -> bool:
    """Whether a perturbed copy's comparison ``found`` reports ``kind``'s
    class with a difference its unperturbed ``baseline`` did not already
    have. Checking only that the class is reported let a route that already
    differed in it (an owner difference before the control) pass a control
    that changed nothing the comparison sees."""
    owner = PERTURBATIONS[kind]
    return (owner in found.by_class
            and found.by_class[owner] != baseline.by_class.get(owner))


def perturb(db_path, kind: str) -> None:
    """Apply one §8.3 control to a COPY of a route's cache.db (never a live
    store). Each must make ``compare`` report ``PERTURBATIONS[kind]`` with a
    difference the unperturbed route did not have (`perturbation_detected`);
    ``wrong_owner`` writes a sentinel no route produces, so it changes the
    compared owners even at a row whose owner already differed."""
    if kind not in PERTURBATIONS:
        raise ValueError(f"unknown perturbation {kind!r}")
    conn = sqlite3.connect(str(db_path))
    try:
        _require(conn, "quota_window_snapshots", "codex_quota_occurrences")
        row = conn.execute(
            "SELECT id, line_offset FROM quota_window_snapshots "
            "WHERE source = 'codex' ORDER BY id LIMIT 1").fetchone()
        if row is None:
            raise ValueError("no counted Codex quota row to perturb")
        if kind == "dropped_class":
            conn.execute("DELETE FROM quota_window_snapshots WHERE id = ?",
                         (row[0],))
        elif kind == "doubled_class":
            cols = [r[1] for r in conn.execute(
                "PRAGMA table_info(quota_window_snapshots)") if r[1] != "id"]
            values = dict(zip(cols, conn.execute(
                f"SELECT {', '.join(cols)} FROM quota_window_snapshots "
                "WHERE id = ?", (row[0],)).fetchone()))
            values["line_offset"] = int(values["line_offset"]) + 10_000_000
            conn.execute(
                f"INSERT INTO quota_window_snapshots ({', '.join(values)}) "
                f"VALUES ({', '.join('?' for _ in values)})",
                tuple(values.values()))
        elif kind == "wrong_owner":
            conn.execute("UPDATE quota_window_snapshots SET account_key = "
                         "'perturbed-owner' WHERE id = ?", (row[0],))
        elif kind == "moved_witness":
            conn.execute(
                "UPDATE quota_window_snapshots SET canonical_resets_at_utc = "
                "'2000-01-01T00:00:00Z' WHERE id = ?", (row[0],))
        elif kind == "skipped_transition":
            # Codes: kind 1 `transition`; placement 0 `counted`, 3
            # `evidence` (A2-5).
            t = conn.execute(
                "SELECT o.occurrence_rowid, o.predecessor_id "
                "FROM codex_quota_placements p "
                "JOIN codex_quota_occurrences o "
                "ON o.occurrence_rowid = p.occurrence_rowid "
                "WHERE p.kind = 1 AND p.placement = 0 LIMIT 1").fetchone()
            if t is None:
                raise ValueError("no applied transition to skip")
            conn.execute("UPDATE codex_quota_placements SET placement = 3 "
                         "WHERE occurrence_rowid = ?", (t[0],))
            # A3-1: an occurrence id resolves within its domain (the
            # predecessor is the transition's own domain's occurrence).
            conn.execute(
                "UPDATE codex_quota_placements SET placement = 0 "
                "WHERE occurrence_rowid = (SELECT occurrence_rowid FROM "
                "codex_quota_occurrences WHERE domain_id = (SELECT domain_id "
                "FROM codex_quota_occurrences WHERE occurrence_rowid = ?) "
                "AND occurrence_id = ?)", (t[0], t[1]))
        elif kind == "reordered_chain":
            pair = conn.execute(
                "SELECT o.occurrence_rowid, o.segment_id, o.coord_offset "
                "FROM codex_quota_occurrences o "
                "JOIN codex_quota_segments s ON s.segment_id = o.segment_id "
                "WHERE o.kind = 1 AND o.coord_offset IS NOT NULL "
                "ORDER BY s.segment, o.coord_offset LIMIT 2").fetchall()
            if len(pair) < 2:
                raise ValueError("no two-transition chain to reorder")
            (a, sa, oa), (b, sb, ob) = pair
            conn.execute("UPDATE codex_quota_occurrences SET segment_id "
                         "= ?, coord_offset = ? WHERE occurrence_rowid = ?",
                         (sb, ob, a))
            conn.execute("UPDATE codex_quota_occurrences SET segment_id "
                         "= ?, coord_offset = ? WHERE occurrence_rowid = ?",
                         (sa, oa, b))
        conn.commit()
    finally:
        conn.close()
