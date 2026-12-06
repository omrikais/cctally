"""A verbatim copy of the activity-ledger decoder and slice planner of base
`a2fd33a5f` (`bin/_lib_ingest_frontier.py`), the reader every older binary
ships (#789/#863 F27). Trimmed to the decoder, the slice planner and their
helpers; no definition below is altered. The remote test checkout has no
history, so the older reader is kept here rather than read with `git show`.
"""
from __future__ import annotations

import json
import os
import pathlib
from dataclasses import dataclass
from typing import NamedTuple

import _lib_codex_rollout_container as _rc


_MARKER_NAME = "dashboard-ingest-activity.jsonl"


_LEDGER_STATE_NAME = "dashboard-ingest-activity.state.json"


_PROVIDERS = frozenset({"claude", "codex"})


class LedgerState(NamedTuple):
    """The ledger's durable generation, counter and last Codex configuration.

    A tuple rather than a record because both existing readers index it, and
    the third field is optional evidence rather than part of the continuity
    contract: it names the Codex hook configuration the MOST RECENT Codex
    ticket was written under, which is what makes "observed to have executed
    for this configuration generation" a claim with a source.
    """

    epoch: str
    sequence: int
    configuration_generation: "str | None" = None


@dataclass(frozen=True)
class MarkerCutoff:
    identity: tuple[int, int]
    end: int
    # The ledger generation and sequence as at this boundary, read under the
    # SAME writer lock that produced `end`. Reading them afterwards would race
    # a ticket into the gap: the walk would leave that ticket pending on the
    # byte cursor while the consumer had already acknowledged its sequence,
    # and the next plan would report a duplicate that never happened.
    ledger_epoch: "str | None" = None
    ledger_sequence: int = 0


def activity_marker_path(app_dir: pathlib.Path) -> pathlib.Path:
    return pathlib.Path(app_dir) / _MARKER_NAME


def ledger_state_path(app_dir: pathlib.Path) -> pathlib.Path:
    """The durable ledger generation and counter beside the activity file.

    The tickets themselves cannot hold this state. Rotation replaces the file
    with one containing only the latest payload, so a counter recoverable only
    from the file's contents would restart at every rotation, and a consumer
    with no new tickets could not learn the current generation at all. Keeping
    it in a small sidecar written under the SAME writer lock gives both
    consumers one fact to compare against, at the cost of one tiny read per
    plan.
    """
    return pathlib.Path(app_dir) / _LEDGER_STATE_NAME


def read_ledger_state(app_dir: pathlib.Path):
    """The ledger's state, or ``None`` when unknown.

    Absent, unreadable and malformed all report ``None``, which no
    acknowledged epoch matches, so every one of them forces recovery rather
    than being mistaken for continuity.
    """
    try:
        raw = ledger_state_path(app_dir).read_bytes()
    except OSError:
        return None
    try:
        value = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(value, dict):
        return None
    epoch = value.get("epoch")
    sequence = value.get("sequence")
    if not isinstance(epoch, str) or not epoch:
        return None
    if not isinstance(sequence, int) or isinstance(sequence, bool):
        return None
    if sequence < 0:
        return None
    generation = value.get("configuration_generation")
    if generation is not None and not isinstance(generation, str):
        generation = None
    return LedgerState(epoch, sequence, generation or None)


def classify_ledger_continuity(
    *, ack_epoch, ack_sequence: int, epoch, tail_sequence: int, sequences,
) -> "str | None":
    """Name the discontinuity in one consumed ledger slice, or return ``None``.

    SIX of the seven discontinuities are decided here, and all six are
    properties of one consumer's own slice. The seventh is cross-consumer and
    cannot be: two consumers whose acknowledgements name different generations
    are irreconcilable however self-consistent each one's slice is, and
    :func:`reconcile_acknowledgements` is what decides that one.

    Pure. ``sequences`` is the sequence number of every ticket the consumer is
    about to consume, in file order, with ``None`` standing for a ticket
    written before this protocol existed.

    The order of the checks is the order of decreasing scope: a generation
    that moved invalidates every sequence comparison inside it, and an
    acknowledgement past the ledger's own tail means the consumer's memory
    describes a ledger that no longer exists.
    """
    if epoch != ack_epoch:
        # `None == None` is the one continuous case here: a store where no
        # ticket has ever been written has no ledger, and the consumer
        # acknowledged exactly that. Any pre-protocol tickets it does hold are
        # caught below as legacy records rather than mistaken for continuity.
        return "ledger_epoch_changed"
    if ack_sequence > tail_sequence:
        return "ledger_cursor_beyond_tail"
    previous = int(ack_sequence)
    for raw in sequences:
        if raw is None:
            return "ledger_legacy_record"
        current = int(raw)
        if current == previous:
            return "ledger_sequence_duplicated"
        if current < previous:
            return "ledger_sequence_regressed"
        if current > previous + 1:
            return "ledger_sequence_gap"
        previous = current
    return None


def reconcile_acknowledgements(first, second) -> "str | None":
    """Whether two consumers' acknowledgements describe one ledger.

    Pure. Each argument is an ``(epoch, sequence)`` pair or ``None`` for a
    consumer that has never acknowledged anything. Two consumers legitimately
    sit at different sequences within one generation, because they plan and
    commit independently. Two DIFFERENT generations are the irreconcilable
    case: neither consumer can tell which tickets the other one already
    consumed, so only an exhaustive walk restores a shared frontier.
    """
    if first is None or second is None:
        return None
    if first[0] != second[0]:
        return "ledger_acknowledgements_irreconcilable"
    return None


def _ledger_slice_decision(owner, provider: str, state, records):
    """The ledger verdict for one consumed slice, for EITHER consumer.

    Returns ``(reason, ledger_epoch, ledger_sequence)``. ``reason`` names one
    of the seven discontinuities, or is ``None`` when the slice is continuous
    and reconcilable, in which case the other two values are what a clean plan
    acknowledges.

    Single-sourced because the ledger is ONE file and the discontinuities are
    properties of it, not of whoever is reading it. The two consumers ran
    byte-identical copies of this block, comment text included, and a copy is
    exactly the shape in which one of them silently stops matching the other.
    """
    ledger = read_ledger_state(owner.app_dir)
    reason = classify_ledger_continuity(
        ack_epoch=state.ack_epoch,
        ack_sequence=state.ack_sequence,
        epoch=None if ledger is None else ledger.epoch,
        tail_sequence=0 if ledger is None else ledger.sequence,
        sequences=tuple(record[3] for record in records),
    )
    if reason is not None:
        return reason, None, 0
    # GUARDED, three lines after the same value was read defensively above.
    # `ledger` is `None` exactly when no ledger has ever been written AND this
    # consumer acknowledged that, which the classifier reports as continuous.
    # Production does not reach it, because `capture_cutoff` materializes the
    # sidecar before any seed; a caller that builds its own `MarkerCutoff`
    # does, and a bare `ledger[0]` there raises a `TypeError` that the
    # planner's `except (OSError, ValueError)` would not catch.
    ledger_epoch = None if ledger is None else ledger.epoch
    ledger_sequence = records[-1][3] if records else state.ack_sequence
    # The seventh discontinuity. Reached only when this consumer's own slice
    # is self-consistent, which is the whole reason it needs a separate check:
    # each consumer compares its acknowledgement against the SAME live ledger,
    # so a peer that has not planned since a rotation is the one state in
    # which two acknowledgements can name different generations while every
    # other guard is satisfied.
    mine = (
        None if not state.ack_epoch
        else (state.ack_epoch, state.ack_sequence)
    )
    for peer in owner._generations.peer_ledger_acknowledgements(
        provider, owner.CONSUMER,
    ):
        conflict = reconcile_acknowledgements(mine, peer)
        if conflict is not None:
            return conflict, None, 0
    return None, ledger_epoch, ledger_sequence


def _codex_locations_of(roots) -> "tuple[_rc.CodexLocations, ...]":
    """The ``CodexLocations`` among frontier roots (a bare path has none)."""
    return tuple(root for root in roots if isinstance(root, _rc.CodexLocations))


def _flatten_frontier_roots(roots) -> tuple:
    """The directory roots the certificate and containment are stated over.

    A ``CodexLocations`` contributes its walk root and, when it exists, its
    archive directory (#970 spec 5.8: an archive directory is certified
    directory evidence and a permitted container location). A bare path — the
    Claude roots, and a caller that predates #970 — contributes itself. A home
    without an archive therefore flattens to exactly the pre-#970 root, so its
    certificate identity is unchanged; an archive appearing later changes the
    root set, which is itself a reason to walk.
    """
    flat: list = []
    for root in roots:
        if isinstance(root, _rc.CodexLocations):
            flat.append(root.walk_root)
            archive = root.archive_root
            if archive is not None:
                try:
                    if pathlib.Path(archive).is_dir():
                        flat.append(archive)
                except OSError:
                    pass
        else:
            flat.append(root)
    return tuple(flat)


def _archive_dir_for(path, roots):
    """The archive directory holding ``path``'s archive candidates, or None."""
    locations = _codex_locations_of(roots)
    if not locations:
        return None
    return _rc.archive_dir_for(path, locations)


def _codex_ticket_logical(path, roots) -> str:
    """One Codex ticket's logical target (#968 5.9, #970 5.8).

    Either container spelling names one logical rollout; an archive spelling
    of a native home names its dated logical path. Anything else keeps its
    own logical spelling, which containment then judges.
    """
    dated = _rc.dated_logical_for_archive(path, _codex_locations_of(roots))
    if dated is not None:
        return os.fspath(dated)
    return os.fspath(_rc.logical_path(path))


def _ticket_target_paths(provider: str, records, roots):
    """The ticketed paths this plan may target, or a refusal reason.

    #968 spec 5.9: a Codex ticket may name either spelling; it is
    normalized to ONE logical target, and containment is enforced on the
    selected physical container. #970 spec 5.8: an archive spelling is
    normalized to its dated logical path BEFORE de-duplication, so the
    archive pathname never becomes a second target.
    """
    provider_paths = tuple(
        path for kind, path, _e, _s, _c in records if kind == provider)
    if any(not path for path in provider_paths):
        return None, "ambiguous_activity"
    if provider == "codex":
        provider_paths = tuple(
            _codex_ticket_logical(path, roots) for path in provider_paths)
    paths = frozenset(provider_paths)
    if any(not _target_in_roots(path, roots,
                                allow_compressed=provider == "codex")
           for path in paths):
        return None, "target_outside_scope"
    return paths, None


def _target_in_roots(source_path: str, roots, *,
                     allow_compressed: bool = False) -> bool:
    """Whether a ticketed path's selected container lies inside the roots.

    #970 spec 5.8 (A7): a Codex logical path is selected through its archive
    candidates too, and the container is bounded by the union of the walk
    roots and the existing archive directories. A logical path spelled
    INSIDE an archive directory has no dated identity (an unmappable or
    nested archive name) and is refused, because discovery never ingests it.
    """
    path = pathlib.Path(source_path)
    if not path.is_absolute():
        return False
    if allow_compressed:
        if not _rc.is_container_name(path.name):
            return False
        for location in _codex_locations_of(roots):
            archive = location.archive_root
            if archive is not None and path.is_relative_to(archive):
                return False
        selected = _rc.select_container(
            path, archive_dir=_archive_dir_for(path, roots))
        if selected is None:
            return False
        physical = selected.path
    else:
        if path.suffix != ".jsonl":
            return False
        physical = path
    try:
        resolved = physical.resolve(strict=True)
    except OSError:
        return False
    if not resolved.is_file():
        return False
    for root in _flatten_frontier_roots(roots):
        try:
            resolved.relative_to(pathlib.Path(root).resolve(strict=True))
        except (OSError, ValueError):
            continue
        return True
    return False


def _read_marker(marker: pathlib.Path, offset: int):
    with marker.open("rb") as fh:
        st = os.fstat(fh.fileno())
        identity = (st.st_dev, st.st_ino)
        if st.st_size < offset:
            # The consumer's byte cursor points past the end of the ledger, so
            # its memory describes a file this one is not.
            raise ValueError("ledger_cursor_beyond_tail")
        fh.seek(offset)
        raw = fh.read()
        end = fh.tell()
    if raw and not raw.endswith(b"\n"):
        raise ValueError("partial")
    records = _decode_marker_records(raw)
    return identity, end, records


def _decode_marker_records(raw: bytes):
    """Decode a ledger slice into ``(provider, path, epoch, sequence, cfg)``.

    A record written before the continuity protocol carries neither an epoch
    nor a sequence, and it decodes to ``(provider, path, None, None)`` rather
    than raising. That distinction matters: an upgraded install still holds
    pre-protocol tickets ahead of its cursor, and treating them as malformed
    would refuse to seed a certificate at all instead of forcing one recovery
    walk that then consumes them.
    """
    records = []
    for line in raw.splitlines():
        try:
            value = json.loads(line.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise ValueError("malformed") from None
        if not isinstance(value, dict) or value.get("provider") not in _PROVIDERS:
            raise ValueError("malformed")
        path = value.get("path")
        if not isinstance(path, str):
            raise ValueError("malformed")
        epoch = value.get("epoch")
        sequence = value.get("seq")
        if epoch is not None and not isinstance(epoch, str):
            raise ValueError("malformed")
        if sequence is not None and (
            not isinstance(sequence, int) or isinstance(sequence, bool)
        ):
            raise ValueError("malformed")
        if (epoch is None) != (sequence is None):
            # Half a stamp is not a legacy record; it is a record whose
            # continuity claim cannot be evaluated at all.
            raise ValueError("malformed")
        generation = value.get("cfg")
        if generation is not None and not isinstance(generation, str):
            raise ValueError("malformed")
        records.append((value["provider"], path, epoch, sequence, generation))
    return records


def _validate_marker_prefix(marker: pathlib.Path, cutoff: "MarkerCutoff") -> None:
    """Validate all evidence that a successful full walk proposes to consume."""
    with marker.open("rb") as fh:
        st = os.fstat(fh.fileno())
        if (st.st_dev, st.st_ino) != cutoff.identity or st.st_size < cutoff.end:
            raise ValueError("activity_marker_changed")
        raw = fh.read(cutoff.end)
    if len(raw) != cutoff.end:
        raise ValueError("activity_marker_changed")
    if raw and not raw.endswith(b"\n"):
        raise ValueError("partial")
    _decode_marker_records(raw)
