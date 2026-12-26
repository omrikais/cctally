"""#973 #1213: the pure placement kernel for retained Codex quota occurrences.

A domain's counted quota rows are one pure function of the occurrences
retained for it (journal records with their coordinates, plus cache-local
``legacy`` and ``cacheOnly`` evidence). Every writer applies the same function
through one materializer, so every reconstruction of a given journal yields
the same counted rows whatever the application order (spec 5.1, P1).

This module is stdlib-only plus the pure ``_lib_jsonl`` snapping helpers. It
performs no I/O and imports no ``_cctally_*`` module: the cache-side glue
(``_lib_codex_quota_store``) loads occurrences, calls ``place`` and writes the
keyed difference.

Spec: docs/superpowers/specs/2026-12-19-973-codex-quota-history-recovery-design.md
(revision 4.1), sections 5.2-5.7.
"""
from __future__ import annotations

import dataclasses
import datetime as _dt
import enum
import hashlib
import json
from typing import Iterable, Mapping, Sequence

from _lib_jsonl import snap_codex_window_minutes, snap_window_minutes

OCCURRENCE_RECORD_KIND = "codex_quota_occurrence"
OCCURRENCE_RECORD_VERSION = 1
MAX_CHANGED_ROWS_PER_TXN = 20_000
KINDS = ("obs", "transition", "evidence", "legacy", "cacheOnly")
PLACEMENTS = ("counted", "alias", "superseded", "evidence", "conflict")

#: Occurrence rank by kind at one key (spec 5.2): `obs` first, then
#: `transition` and `evidence` together, then `legacy`, then `cacheOnly`.
_KIND_RANK = {"obs": 0, "transition": 1, "evidence": 1, "legacy": 2,
              "cacheOnly": 3}
#: Kinds that are observations of a reading rather than journal-side claims
#: about one. The match's "only observation of that instant key" counts these.
_OBSERVATION_KINDS = frozenset(("obs", "legacy", "cacheOnly"))


def _canonical_json(value) -> str:
    return json.dumps(value, separators=(",", ":"), sort_keys=True,
                      ensure_ascii=False)


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def canonical_utc(value) -> str:
    """One spelling per instant: ISO-8601 in UTC with a ``+00:00`` offset.

    A value that does not parse is returned as text unchanged, so two
    unparseable spellings still compare by their bytes rather than collapsing
    into one class."""
    if value is None:
        return ""
    text = str(value).strip()
    candidate = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    try:
        parsed = _dt.datetime.fromisoformat(candidate)
    except ValueError:
        return text
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=_dt.timezone.utc)
    return parsed.astimezone(_dt.timezone.utc).isoformat()


def payload_digest(payload: Mapping[str, object]) -> str:
    """The full-payload digest (spec 5.2's last rank tie-break)."""
    return _sha256(_canonical_json(dict(payload)))


@dataclasses.dataclass(frozen=True)
class ReadingClass:
    """The class of one quota reading (spec 5.2, C2). Account and model are
    deliberately absent (D1): one physical ``token_count`` event has one
    capture instant, percent and reset whoever owned it."""

    capture_utc: str
    slot: str
    snapped_limit_key: str
    snapped_window_minutes: int
    used_percent: float
    reset_utc: str
    limit_name: "str | None"

    def _instant_tuple(self) -> list:
        return [self.capture_utc, self.slot, self.snapped_limit_key,
                self.snapped_window_minutes, self.reset_utc, self.limit_name]

    def digest(self) -> str:
        """sha256 hex of the canonical class tuple."""
        return _sha256(_canonical_json(
            ["class", *self._instant_tuple(), float(self.used_percent)]))

    def instant_digest(self) -> str:
        """The instant key's digest: the class without used percent."""
        return _sha256(_canonical_json(["instant", *self._instant_tuple()]))


def reading_class(payload: Mapping[str, object]) -> ReadingClass:
    """The class of a quota payload, snapped exactly as main snaps it."""
    minutes = snap_codex_window_minutes(payload.get("window_minutes"))
    used = payload.get("used_percent")
    try:
        used_value = float(used)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        used_value = float("nan")
    limit_name = payload.get("limit_name")
    return ReadingClass(
        capture_utc=canonical_utc(payload.get("captured_at_utc")),
        slot=str(payload.get("observed_slot") or ""),
        snapped_limit_key=str(snap_window_minutes(
            str(payload.get("logical_limit_key") or ""))),
        snapped_window_minutes=minutes if isinstance(minutes, int) else 0,
        used_percent=used_value,
        reset_utc=canonical_utc(payload.get("resets_at_utc")),
        limit_name=None if limit_name is None else str(limit_name),
    )


@dataclasses.dataclass(frozen=True)
class Predecessor:
    """The winner state a transition replaces: the winner's class digest and
    the record id that made it win (an `obs` id or the previous transition's)."""

    class_digest: str
    record_id: str


@dataclasses.dataclass(frozen=True)
class RawCertificate:
    """The raw certificate summary of one reading (spec 5.5)."""

    complete: bool
    unique: bool
    reason: "str | None" = None


@dataclasses.dataclass(frozen=True)
class Occurrence:
    """One retained reading at key ``key`` of ``domain`` (spec 5.2)."""

    occurrence_id: str
    domain: str
    identity: "tuple[str, str]"
    key: "tuple[int, str]"
    cls: ReadingClass
    kind: str
    coordinate: "tuple[str, int] | None"
    predecessor: "Predecessor | None"
    certificate: "RawCertificate | None"
    payload_digest: str
    payload: Mapping[str, object]
    #: #973 A3-1: the occurrence id as its constructor verified it against
    #: the record it was hashed from (a content id over the record's own
    #: core), or None. Outside comparison and hashing: an occurrence read
    #: back from the store is the same occurrence. A copy that changes the
    #: id no longer matches it, so the copy is unverified.
    verified_id: "str | None" = dataclasses.field(
        default=None, compare=False, repr=False)


@dataclasses.dataclass(frozen=True)
class CountedReading:
    """One counted row: its key, class and the two occurrences that shape it.

    ``measurement`` is the active transition, else the first-ranked occurrence
    of the established winner; ``established`` is that first-ranked occurrence,
    the owner source (Q23): a transition never changes the owner."""

    key: "tuple[int, str]"
    class_digest: str
    measurement: Occurrence
    established: Occurrence


@dataclasses.dataclass(frozen=True)
class DomainPlacement:
    domain: str
    counted: "tuple[CountedReading, ...]"
    placement: Mapping[str, str]
    conflicts: "tuple[tuple[tuple[int, str], str], ...]"

    def counted_at(self, key) -> "CountedReading | None":
        for reading in self.counted:
            if reading.key == tuple(key):
                return reading
        return None

    def counted_key_of(self, class_digest: str) -> "tuple[int, str] | None":
        for reading in self.counted:
            if reading.class_digest == class_digest:
                return reading.key
        return None


def _coordinate_sort(coordinate) -> tuple:
    if coordinate is None:
        return (1, "", 0)
    return (0, str(coordinate[0]), int(coordinate[1]))


def occurrence_rank(o: Occurrence) -> tuple:
    """Rank at one key (spec 5.2): kind, then coordinate, then capture time,
    then the full-payload digest. The occurrence id closes the order so the
    rank is total even for two identical payloads."""
    return (_KIND_RANK[o.kind], _coordinate_sort(o.coordinate),
            o.cls.capture_utc, o.payload_digest, o.occurrence_id)


def _transition_order(o: Occurrence) -> tuple:
    return (_coordinate_sort(o.coordinate), o.payload_digest, o.occurrence_id)


def _certified(o: Occurrence) -> bool:
    return bool(o.certificate is not None and o.certificate.complete
                and o.certificate.unique)


@dataclasses.dataclass
class _KeyState:
    """The sweep's working state at one key."""

    established: Occurrence
    state: "tuple[str, str]"                 # (class digest, record id)
    measurement: Occurrence
    chain_classes: "set[str]"
    applied: "list[Occurrence]"
    superseded: "set[str]"


def _distinct(occurrences: Iterable[Occurrence]) -> "list[Occurrence]":
    """Deduplicate by occurrence id, keeping the first-ranked copy."""
    best: "dict[str, Occurrence]" = {}
    for o in occurrences:
        if o.kind not in _KIND_RANK:
            raise ValueError(f"unknown occurrence kind {o.kind!r}")
        prior = best.get(o.occurrence_id)
        if prior is None or occurrence_rank(o) < occurrence_rank(prior):
            best[o.occurrence_id] = o
    return sorted(best.values(), key=lambda o: (o.key, occurrence_rank(o)))


def _match_holds(occurrences: "Sequence[Occurrence]", key,
                 established: Occurrence, state_digest: str,
                 chain_classes: "set[str]", new: ReadingClass) -> bool:
    """Spec 5.5 condition 3, over the whole occurrence set (Q21).

    The current winner ``E`` (``state_digest``) and the new reading ``N`` share
    the instant key and ``limit_name`` and so differ only in used percent; the
    established observation is the only observation of that instant key at
    ``key``; no other contender at ``key`` shares the instant key; and no
    occurrence sharing the instant key lies at another key of the domain.
    Transition occurrences at ``key`` are the chain's own evidence and do not
    count against it."""
    instant = established.cls.instant_digest()
    if new.instant_digest() != instant or new.digest() == state_digest:
        return False
    allowed = set(chain_classes) | {new.digest()}
    observations = 0
    for o in occurrences:
        if o.cls.instant_digest() != instant:
            continue
        if o.key != key:
            return False
        if o.kind == "transition":
            continue
        if o.cls.digest() not in allowed:
            return False
        if o.kind in _OBSERVATION_KINDS:
            observations += 1
    return observations == 1


def _sweep(occurrences: "Sequence[Occurrence]"):
    """The minimum-eligible sweep (spec 5.4) over a distinct, sorted set.

    Returns ``(states, counted_key, superseded, losers)``: the per-key state
    of every key that counted a class, each counted class's key, every
    superseded class, and each class's losing keys."""
    by_key: "dict[tuple[int, str], list[Occurrence]]" = {}
    for o in occurrences:
        by_key.setdefault(o.key, []).append(o)
    counted_key: "dict[str, tuple[int, str]]" = {}
    retired: "set[str]" = set()
    states: "dict[tuple[int, str], _KeyState]" = {}
    losers: "dict[str, list[tuple[int, str]]]" = {}
    for key in sorted(by_key):
        at_key = sorted(by_key[key], key=occurrence_rank)
        contenders = [o for o in at_key
                      if o.cls.digest() not in counted_key
                      and o.cls.digest() not in retired]
        if not contenders:
            continue
        established = contenders[0]
        state = (established.cls.digest(), established.occurrence_id)
        chain = {established.cls.digest()}
        applied: "list[Occurrence]" = []
        displaced: "list[str]" = []
        for t in sorted((o for o in at_key if o.kind == "transition"),
                        key=_transition_order):
            pred = t.predecessor
            if pred is None or (pred.class_digest, pred.record_id) != state:
                continue  # stale: it does not name the current winner state
            if not _certified(t):
                continue
            if not _match_holds(occurrences, key, established, state[0],
                                chain, t.cls):
                continue  # the chain stops; successors naming t are stale
            displaced.append(state[0])
            state = (t.cls.digest(), t.occurrence_id)
            chain.add(t.cls.digest())
            applied.append(t)
        winner = state[0]
        measurement = applied[-1] if applied else established
        superseded = {d for d in displaced if d != winner}
        states[key] = _KeyState(established, state, measurement, chain,
                                applied, superseded)
        counted_key[winner] = key
        retired |= superseded
        for o in contenders:
            digest = o.cls.digest()
            if digest != winner and digest not in superseded:
                losers.setdefault(digest, [])
                if key not in losers[digest]:
                    losers[digest].append(key)
    return states, counted_key, retired, losers


def place(domain: str, occurrences: Iterable[Occurrence]) -> DomainPlacement:
    """Place one domain's occurrences (spec 5.4, 5.5). Deterministic for any
    input iteration order (P1)."""
    occs = _distinct(o for o in occurrences)
    for o in occs:
        if o.domain != domain:
            raise ValueError(
                f"occurrence {o.occurrence_id} belongs to {o.domain!r}, "
                f"not {domain!r}")
    states, counted_key, retired, losers = _sweep(occs)
    counted = []
    for key in sorted(states):
        st = states[key]
        counted.append(CountedReading(
            key=key, class_digest=st.state[0], measurement=st.measurement,
            established=st.established))
    placement: "dict[str, str]" = {}
    conflicts: "set[tuple[tuple[int, str], str]]" = set()
    for o in occs:
        digest = o.cls.digest()
        home = counted_key.get(digest)
        if home is not None:
            if home == o.key:
                st = states[home]
                placement[o.occurrence_id] = (
                    "counted" if o.occurrence_id == st.measurement.occurrence_id
                    else "alias")
            elif o.key < home:
                # A losing contender here, counted at its later key (Q19).
                placement[o.occurrence_id] = "evidence"
            else:
                placement[o.occurrence_id] = "alias"
        elif digest in retired:
            placement[o.occurrence_id] = "superseded"
        else:
            placement[o.occurrence_id] = "conflict"
            conflicts.add((o.key, digest))
    return DomainPlacement(
        domain=domain, counted=tuple(counted), placement=placement,
        conflicts=tuple(sorted(conflicts)))


def earliest_affected_key(prior: DomainPlacement,
                          arriving: Iterable[Occurrence],
                          occurrences: Iterable[Occurrence],
                          ) -> "tuple[int, str] | None":
    """The smallest key whose assignment the arrivals can change, or ``None``
    when every arrival takes the constant-work fast path (spec 5.7): a new
    class at a free key, or an alias of a class counted at a smaller key.

    ``occurrences`` is the domain's retained set; arrivals may or may not be
    in it. A transition anywhere on an arrival's instant key disables the fast
    path, because the match reads the whole occurrence set (Q21); an instant
    shared only with observations does not."""
    arrivals = list(arriving)
    known = {o.occurrence_id: o for o in occurrences}
    for o in arrivals:
        known.setdefault(o.occurrence_id, o)
    earliest = None
    for o in arrivals:
        if o.occurrence_id in prior.placement:
            continue  # already placed: an idempotent re-arrival
        instant = o.cls.instant_digest()
        sharing = [x for x in known.values()
                   if x.occurrence_id != o.occurrence_id
                   and x.cls.instant_digest() == instant]
        has_transition = o.kind == "transition" or any(
            x.kind == "transition" for x in sharing)
        if not has_transition:
            home = prior.counted_key_of(o.cls.digest())
            if home is not None and home < o.key:
                continue  # an alias of a class counted at a smaller key
            occupied = any(x.key == o.key and x.occurrence_id != o.occurrence_id
                           for x in known.values())
            # Only a transition reads the instant group (5.5 condition 3), so
            # sharing the instant with observations alone keeps it new.
            new_class = not any(x.cls.digest() == o.cls.digest()
                                for x in sharing)
            if new_class and not occupied:
                continue  # a new class at a free key
        low = min([o.key] + [x.key for x in sharing])
        earliest = low if earliest is None else min(earliest, low)
    return earliest


_CONTENT_FIELDS = (
    "kind", "version", "occurrence", "domain", "source_root_key",
    "source_path", "line_offset", "logical_limit_key", "quota", "account",
    "predecessor",
)


def occurrence_content_id(fields: Mapping[str, object]) -> str:
    """The semantic identity of a ``codex_quota_occurrence`` record (C7, Q24).

    Built from an explicit field list, so the container fingerprint, the
    ingestion time and any unrelated generation detail never enter it: a
    repeated read, a reset or unrelated growth re-emits an identical record
    that journal dedupe absorbs, while a genuine return carries a different
    predecessor and so is a new record. The certificate contributes only its
    ``complete`` and ``unique`` flags."""
    core = {name: fields[name] for name in _CONTENT_FIELDS if name in fields}
    certificate = fields.get("certificate")
    if isinstance(certificate, Mapping):
        core["certificate"] = {
            "complete": bool(certificate.get("complete")),
            "unique": bool(certificate.get("unique")),
        }
    return "qo:" + _sha256(_canonical_json(core))[:32]


def local_occurrence_id(kind: str, domain: str, key, class_digest: str,
                        digest: str) -> str:
    """A stable id for a cache-local (`legacy`, `cacheOnly`) occurrence, so an
    identical local occurrence is inserted once."""
    if kind not in ("legacy", "cacheOnly"):
        raise ValueError(f"{kind!r} occurrences carry journal record ids")
    return "ql:" + _sha256(_canonical_json(
        [kind, domain, int(key[0]), str(key[1]), class_digest, digest]))[:32]


@dataclasses.dataclass(frozen=True)
class GenerationCertificate:
    """One complete file read (spec 5.5)."""

    complete: bool
    reason: "str | None"
    instant_counts: Mapping[str, int]
    class_counts: Mapping[str, int]


def codex_generation_certificate(
        *, from_byte_zero: bool, decoder_reached_eof: bool, decoded_len: int,
        last_line_end: int, malformed_lines: int, rejected: "Sequence",
        container_unchanged: bool,
        readings: "Iterable[ReadingClass]") -> GenerationCertificate:
    """The raw certificate of one file read (spec 5.5 ``complete``).

    Complete only when every condition holds: a read from byte zero, a
    decoder that positively reached EOF (never the walk's target stop), a
    decoded length equal to the last complete-line end (no torn tail), no
    malformed line, no rejected quota candidate, and the container selection
    re-run at commit returning the same container. The first failing
    condition names the reason. ``rejected`` holds the quota candidates the
    parser rejected (`_lib_jsonl.QuotaCandidateRejected`). ``readings`` are
    every raw reading of the generation, before any skip, so `unique` sees
    the whole generation."""
    instants: "dict[str, int]" = {}
    classes: "dict[str, int]" = {}
    for cls in readings:
        instants[cls.instant_digest()] = instants.get(cls.instant_digest(), 0) + 1
        classes[cls.digest()] = classes.get(cls.digest(), 0) + 1
    reason = None
    if not from_byte_zero:
        reason = "notFromZero"
    elif not decoder_reached_eof:
        reason = "notEof"
    elif int(decoded_len) != int(last_line_end):
        reason = "tornTail"
    elif int(malformed_lines) > 0:
        reason = "malformedLine"
    elif len(tuple(rejected)) > 0:
        reason = "rejectedCandidate"
    elif not container_unchanged:
        reason = "containerChanged"
    return GenerationCertificate(
        complete=reason is None, reason=reason, instant_counts=instants,
        class_counts=classes)


def certificate_for(gen: GenerationCertificate,
                    cls: ReadingClass) -> RawCertificate:
    """``unique`` means the only raw reading of its instant key in the
    generation, occurring once."""
    unique = (gen.instant_counts.get(cls.instant_digest(), 0) == 1
              and gen.class_counts.get(cls.digest(), 0) == 1)
    if not gen.complete:
        return RawCertificate(complete=False, unique=unique,
                              reason=gen.reason or "incomplete")
    return RawCertificate(complete=True, unique=unique,
                          reason=None if unique else "notUnique")


def domain_for(root_key: str, source_path: str, *,
               dated_counterpart: "str | None") -> str:
    """The matching domain of an identity (C3, Q27).

    An archive-spelled identity whose exact dated counterpart is known joins
    the counterpart's domain; every other identity is its own domain. Roots
    are part of the domain, so matching never crosses a root."""
    path = dated_counterpart if dated_counterpart else source_path
    return _canonical_json([str(root_key), str(path)])


class WalkAction(enum.Enum):
    SKIP = "skip"
    APPEND_OBS = "obs"
    APPEND_EVIDENCE = "evidence"
    APPEND_TRANSITION = "transition"


@dataclasses.dataclass(frozen=True)
class WalkDecision:
    action: WalkAction
    predecessor: "Predecessor | None" = None


def walk_decision(fold: DomainPlacement, occurrences: Sequence[Occurrence],
                  key: "tuple[int, str]", cls: ReadingClass,
                  certificate: RawCertificate, *,
                  key_free: bool) -> WalkDecision:
    """The rollout walk's rule for one raw reading against a current fold
    (spec 5.6's table)."""
    key = (int(key[0]), str(key[1]))
    occs = _distinct(occurrences)
    digest = cls.digest()
    winner = fold.counted_at(key)
    certified = certificate.complete and certificate.unique
    if winner is not None and winner.class_digest == digest:
        return WalkDecision(WalkAction.SKIP)
    state = None
    if winner is not None:
        state = Predecessor(winner.class_digest,
                            winner.measurement.occurrence_id)
    present_at_key = any(o.key == key and o.cls.digest() == digest
                         for o in occs)
    if present_at_key and state is not None:
        # A return: record it once per winner state.
        already = any(
            o.kind == "transition" and o.cls.digest() == digest
            and o.predecessor == state for o in occs)
        if certified and not already:
            return WalkDecision(WalkAction.APPEND_TRANSITION, state)
        return WalkDecision(WalkAction.SKIP)
    if fold.counted_key_of(digest) is not None:
        return WalkDecision(WalkAction.SKIP)  # a relocation, either direction
    if any(o.cls.digest() == digest for o in occs):
        # Superseded or conflicting: retain the position (Q21).
        return WalkDecision(
            WalkAction.APPEND_OBS if key_free else WalkAction.APPEND_EVIDENCE)
    if not key_free:
        if certified and winner is not None:
            states, _counted, _retired, _losers = _sweep(occs)
            st = states.get(key)
            if st is not None and _match_holds(
                    occs, key, st.established, st.state[0],
                    st.chain_classes, cls):
                return WalkDecision(WalkAction.APPEND_TRANSITION, state)
        return WalkDecision(WalkAction.APPEND_EVIDENCE)
    return WalkDecision(WalkAction.APPEND_OBS)
