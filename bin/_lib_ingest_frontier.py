"""Fail-safe dashboard ingest frontier (issue #680).

The provider hooks append the path named by their trusted event payload.  A
dashboard that has completed one ordinary full sync can then distinguish an
append target from a structurally unchanged tree without globbing or statting
every JSONL file.  Directory identity covers add/delete/rename; database and
schema identity cover replacement/migration.  Missing, malformed, truncated,
or otherwise ambiguous evidence always returns ``full``.

Every one of those guards needs a writer to move something.  A provider whose
hooks never run therefore holds its certificate while its sources grow, so a
certificate also expires purely on elapsed time after
``FRONTIER_CERTIFICATE_MAX_AGE_SECONDS``.

Identity is not continuity, though.  The journal is rotated by replacement and
an inode number is reusable, so #769 S6 gives the ledger a durable generation
and a globally monotonic, gap-free sequence: every ticket carries both, each
consumer records the ``(epoch, sequence)`` it acknowledged, and seven named
discontinuities force an exhaustive walk instead of a targeted one.  Six are
properties of one consumer's own slice — a changed generation, an
acknowledgement past the tail, a missing, duplicated or regressed sequence,
and a pre-protocol ticket — and the seventh is the cross-consumer one: two
consumers whose acknowledgements name different generations cannot tell which
tickets the other already consumed, so neither may plan a targeted pass.

The activity journal is private runtime state.  Diagnostic surfaces publish
only the bounded ``mode``/``reason`` enums and counts, never its paths.
"""
from __future__ import annotations

import json
import fcntl
import os
import _lib_codex_rollout_container as _rc
import secrets
import sqlite3
import threading
import pathlib
import shlex
import time
from dataclasses import dataclass, field, replace
from typing import NamedTuple
from _lib_retained_size import retained_size_bytes
import _lib_work_counters as _work_counters


def _counted(table: str, rows):
    """#789 spec 5.11 (ruling 2): yield the cursor-table ``rows`` unchanged,
    adding how many the frontier read to ``cursor_rows[table]``."""
    read = 0
    try:
        for row in rows:
            read += 1
            yield row
    finally:
        if read:
            _work_counters.bump(_work_counters.CURSOR_ROWS, table, read)

#: The default for ``plan_provider``'s ``configuration_generation``, meaning
#: "derive it from the guard paths". An explicit ``None`` is a different
#: statement — the caller looked and found no configuration evidence — and the
#: two must stay distinguishable, so the default cannot itself be ``None``.
_DERIVE_CONFIGURATION_GENERATION = object()

_MARKER_NAME = "dashboard-ingest-activity.jsonl"
_MARKER_LOCK_NAME = "dashboard-ingest-activity.lock"
_LEDGER_STATE_NAME = "dashboard-ingest-activity.state.json"
_MARKER_ROTATE_BYTES = 4 * 1024 * 1024
_PROVIDERS = frozenset({"claude", "codex"})
FRONTIER_MAX_BYTES = 16 * 1024 * 1024
# Upper bound on how long one certificate may stand without an exhaustive
# walk.  Every other guard compares evidence some writer must produce -- a hook
# ticket, a directory mtime, a schema bump -- and appending to an
# already-tracked file moves none of them.  Elapsed time is the only evidence
# that accrues without anyone's cooperation, so this bound is what makes the
# worst-case staleness finite when a provider's hooks are absent, disabled or
# untrusted.  One walk per interval per provider is the whole cost.
#
# 120s measured against the operator's production store (2,854 Codex rollouts,
# 197k accounting entries), where one accounting-only walk costs 2.1-23.1s with
# a ~7s median.  That is roughly 6% of one core, against ~12% at 60s and the
# ~44% the unconditional per-tick walk this replaced was measured at.  A live
# tail advances its own conversation's accounting directly, so this bound is
# the safety net for surfaces nobody is watching, not the interactive path.
FRONTIER_CERTIFICATE_MAX_AGE_SECONDS = 120.0
#: #1218. Both consumers walk the whole Codex tree when their certificate
#: expires, and two certificates seeded together expire together: the two
#: walks then share one CPU burst and one another's pauses, every 120 s.
#: While theirs were seeded within ``FRONTIER_WALK_MIN_GAP_SECONDS`` of each
#: other, an ACTIVE accounting consumer adds one walk this long before the
#: conversation certificate expires, after its tick's own pass committed
#: (`DashboardIngestFrontier.separated_walk_plan`). It only ever renews
#: EARLY, so no certificate stands longer than
#: ``FRONTIER_CERTIFICATE_MAX_AGE_SECONDS``, and once apart both keep their
#: own full interval. Scheduling only: neither walk may rely on the other
#: having run first.
FRONTIER_WALK_LEAD_SECONDS = 30.0
FRONTIER_WALK_MIN_GAP_SECONDS = 15.0
CERTIFICATE_SEPARATED_REASON = "certificate_separated"
CODEX_FULL_WALK_COMPLETE_KEY = "dashboard_codex_full_walk_complete"
_COMPLETE_KEYS = {
    "claude": "claude_ingest_walk_complete",
    "codex": CODEX_FULL_WALK_COMPLETE_KEY,
}
#: Review N3. The durable debt-only tokens: cache.db for the accounting
#: frontier, conversations.db for the conversation frontier. A full walk
#: clean except for pending prune debt writes a fresh one; any other
#: unbudgeted or certifying full walk deletes it.
CODEX_FULL_WALK_DEBT_ONLY_KEY = "dashboard_codex_full_walk_debt_only"
#: #916. cache.db's residual-only token: the most recent exhaustive Claude
#: walk visited every on-disk source cleanly and its only defect was tracked
#: rows whose transcripts no longer exist (orphans the prune gates refused).
#: Mutually exclusive with ``claude_ingest_walk_complete``, which keeps its
#: D5a meaning for the upgrade gate; only this frontier reads the token, as a
#: second way for the Claude store to be complete. Its JSON value is debug-only.
CLAUDE_WALK_ORPHAN_RESIDUAL_KEY = "claude_ingest_walk_orphan_residual"
CODEX_CONVERSATION_WALK_DEBT_ONLY_KEY = "dashboard_codex_conversation_walk_debt_only"
#: How long a frontier holds a debt-only store before walking it again: the
#: certificate's own staleness bound, so a store whose certificate is
#: withheld (spec 5.7) is never staler than a certified one.
FRONTIER_DEBT_HOLD_SECONDS = FRONTIER_CERTIFICATE_MAX_AGE_SECONDS
_DEBT_HOLD = {
    "accounting": (CODEX_FULL_WALK_DEBT_ONLY_KEY, "codex_prune_debt"),
    "conversation": (CODEX_CONVERSATION_WALK_DEBT_ONLY_KEY,
                     "codex_conversation_prune_debt"),
}


class _DebtCleared:
    """``stats`` as if no prune debt were pending (review N3)."""

    def __init__(self, stats):
        self._stats = stats

    def __getattr__(self, name):
        if name == "prune_debt_pending":
            return 0
        if name == "full_walk_complete":
            return bool(getattr(self._stats, "full_walk_debt_only", False)
                        or getattr(self._stats, "full_walk_complete", False))
        return getattr(self._stats, name)


def debt_only_refusal(predicate, mode: str, stats, **kwargs) -> bool:
    """True when pending prune debt is the ONLY reason ``predicate`` refuses
    this result: the walk observed everything else clean (review N3). The
    frontier's own predicate decides, so the walks and the planner can never
    disagree about what "clean" means."""
    if stats is None or not getattr(stats, "prune_debt_pending", 0):
        return False
    return (not predicate(mode, stats, **kwargs)
            and bool(predicate(mode, _DebtCleared(stats), **kwargs)))


def _debt_only_token(owner, conn) -> "str | None":
    key, _table = _DEBT_HOLD[owner.CONSUMER]
    try:
        row = conn.execute(
            "SELECT value FROM main.cache_meta WHERE key=?", (key,)).fetchone()
    except sqlite3.Error:
        return None
    return None if row is None else str(row[0])


def _prune_debt_present(owner, conn) -> "bool | None":
    _key, table = _DEBT_HOLD[owner.CONSUMER]
    try:
        return conn.execute(
            f"SELECT 1 FROM main.{table} LIMIT 1").fetchone() is not None
    except sqlite3.Error:
        return None


def _marker_extent(owner) -> "tuple[int, int, int] | None":
    """The activity marker's (device, inode, size), or None when absent."""
    try:
        st = os.stat(activity_marker_path(owner.app_dir))
    except OSError:
        return None
    return (st.st_dev, st.st_ino, st.st_size)


def _codex_activity_since(owner, extent) -> bool:
    """Whether a Codex ticket reached the activity marker after ``extent``.

    Review r3 F2: the Claude hook and the Codex hook append to one shared
    marker (`record_activity`), so a moved extent alone would end the
    conversation hold on any Claude Code activity. A ``codex`` hook ticket
    appended after ``extent`` ends it, and so does a replaced marker (a
    rotation or a recreated pathname, whose old tail this reader can no
    longer see) or a removed one (`invalidate_activity_marker` runs after a
    writer could not append its ticket). A marker that was absent at the plan
    is read from its start. A slice that cannot be read or decoded ends the
    hold too: failing open costs one walk, failing closed could hide a Codex
    ticket for the rest of the hold. The slice holds at most one hold period
    of tickets, because the hold ends FRONTIER_DEBT_HOLD_SECONDS after the
    plan that recorded ``extent``.
    """
    if _marker_extent(owner) == extent:
        return False
    try:
        with activity_marker_path(owner.app_dir).open("rb") as fh:
            st = os.fstat(fh.fileno())
            if extent is None:
                start = 0
            elif ((st.st_dev, st.st_ino) != extent[:2]
                  or st.st_size < extent[2]):
                return True                      # replaced
            else:
                start = extent[2]
            fh.seek(start)
            raw = fh.read()
    except OSError:
        return True                              # removed or unreadable
    complete = raw[:raw.rfind(b"\n") + 1]        # a writer may be mid-append
    try:
        records = _decode_marker_records(complete)
    except ValueError:
        return True
    return any(record[0] == "codex" for record in _planner_evidence(records))


#: The reason of a debt-only hold's ``caught_up`` plan (`_debt_hold_plan`).
#: A holding owner skips the walk that requests the prune drain, so each
#: frontier's caller makes that request itself from the debt the hold read
#: (#862 §1 F2.4(d): the dashboard's next tick or pass after the startup
#: release re-derives every dropped maintenance request; the accounting
#: frontier's call site in ``_cctally_tui`` and the conversation pass's in
#: ``_cctally_dashboard``). Both ask through
#: ``_cctally_cache.request_codex_prune_drain_in_order``: while the identity
#: inventory is pending it requests the inventory bootstrap instead and no
#: drain, so the drain's settlement does not find the inventory pending;
#: once it is ready it requests the drain.
DEBT_HOLD_REASON = "debt_hold"


def _debt_hold_plan(owner, provider: str, conn) -> "FrontierPlan | None":
    """Hold instead of re-walking a debt-only Codex store (spec 5.7; N3).

    The certificate stays withheld while prune debt is pending, so without
    this every tick re-planned a full walk until the drain finished: a ~7 s
    median walk on the production estate, the unconditional per-tick walk
    FRONTIER_CERTIFICATE_MAX_AGE_SECONDS' note measured at ~44 % of a core.
    The hold answers ``caught_up`` (reason ``debt_hold``) while this owner's
    last full plan is younger than FRONTIER_DEBT_HOLD_SECONDS, a full walk
    has written a debt-only token since that plan, and debt is still
    pending. It drops any certificate this
    owner holds (none may stand while debt is pending), and an empty debt
    table ends it at once, so the walk that certifies the store follows the
    drain immediately. The conversation frontier's hold also ends when a
    Codex ticket reached the activity marker since that plan, or the marker
    was replaced or removed (`_codex_activity_since`; a Claude ticket does
    not end it, review r3 F2): no hook writes conversations.db, so Codex
    hook activity is transcript content only a walk can publish. The
    accounting frontier's hold does not read tickets at all; the bounded
    delay that costs is a stated residual (review r3 F3). Both callers
    re-derive what the skipped walk would have requested
    (`DEBT_HOLD_REASON`; #862 §1 F2.4(d), FIX14 item 2): the dashboard's
    accounting tick and its conversation pass each ask, on every held tick
    and under the drain's spawn throttle, for the inventory bootstrap alone
    while the identity inventory is pending, then the prune drain, so a held
    store still asks for its drain once the drain can settle. No hook writes
    conversations.db, so without that request a held conversation store
    would wait for the hold's end. The hold's FRONTIER_DEBT_HOLD_SECONDS
    bound means a bootstrap that never becomes ready delays the drain only
    until the next full walk requests it.
    """
    if provider != "codex":
        return None
    last = getattr(owner, "_debt_walks", {}).get(provider)
    if last is None or _now() - last[1] >= FRONTIER_DEBT_HOLD_SECONDS:
        return None
    state = owner._states.get(provider)
    if state is not None and state.seeded_at >= last[1]:
        # The last full walk certified, and a certifying walk deletes the
        # token: the steady state answers here, with no database read.
        return None
    token = _debt_only_token(owner, conn)
    if token is None or token == last[0]:
        return None
    if _prune_debt_present(owner, conn) is not True:
        return None
    if (owner.CONSUMER == "conversation"
            and _codex_activity_since(owner, last[2])):
        return None
    owner._generations.drop(provider, owner.CONSUMER)
    owner._states.pop(provider, None)
    return FrontierPlan(provider, "caught_up", reason=DEBT_HOLD_REASON)

_PENDING_META_KEYS = (
    "conversation_backfill_pending",
    "conversation_sessions_backfill_pending",
    "codex_replay_from_zero_pending",
    "codex_replay_from_zero_blocked",
    "codex_replay_from_zero_deferred",
    "cache_creation_split_rewalk_pending",
)

# Transcript-store work which targeted ingest is not entitled to skip.  This
# is deliberately broader than the accounting frontier's pending set: these
# flags are consumed only by a full conversations pass, and a certificate made
# while one is present would strand that work forever.
_CONVERSATION_PENDING_META_KEYS = (
    "conversation_rebuild_claude_pending",
    "conversation_rebuild_codex_pending",
    "conversation_backfill_pending",
    "ai_titles_backfill_pending",
    "conversation_reingest_pending",
    "conversation_source_tool_use_reingest_pending",
    "conversation_reingest_enrichment_pending",
    "conversation_media_reingest_pending",
    "conversation_search_split_pending",
    "conversation_promote_command_args_pending",
    "conversation_sessions_backfill_pending",
    "conversation_queued_prompt_reingest_pending",
    "conversation_reingest_nested_agent_pending",
    "conversation_title_fts_backfill_pending",
    "conversation_reingest_file_touches_pending",
    "conversation_background_mcp_reingest_pending",
    "codex_conversation_replay_from_zero_pending",
    "codex_find_projection_backfill_pending",
    # #1072 §4.4/§4.5: a rollup traversal in progress and the durable set of
    # sessions whose messages a writer deleted. Either forces a full pass.
    "conversation_sessions_rederive_cursor",
    "conversation_sessions_rederive_pending",
)


def _now() -> float:
    """Monotonic seconds used to age certificates; never a wall clock.

    Certificates are process-local, so a monotonic source keeps the bound
    correct across system clock steps, suspend/resume and timezone changes.

    This is NOT the clock the recency window is measured on. See
    ``_recency_floor_iso``, which has to read the wall clock because the
    evidence it compares against is a wall-clock timestamp somebody else
    wrote.
    """
    return time.monotonic()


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


def _mint_ledger_epoch() -> str:
    """A generation token that can never collide with a previous one.

    An incrementing integer would be wrong here. The counter it would have to
    increment lives in the very file whose loss is one of the conditions this
    token exists to detect, so a fresh ledger would restart at the same epoch
    a consumer already acknowledged and the discontinuity would be invisible.
    """
    return secrets.token_hex(16)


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


def _write_ledger_state(
    app_dir: pathlib.Path, epoch: str, sequence: int,
    configuration_generation: "str | None" = None,
) -> None:
    """Publish the ledger generation atomically, under the caller's lock."""
    target = ledger_state_path(app_dir)
    staging = target.with_name(target.name + ".next")
    body = {"epoch": epoch, "sequence": int(sequence)}
    if configuration_generation:
        body["configuration_generation"] = str(configuration_generation)
    payload = json.dumps(
        body, ensure_ascii=True, separators=(",", ":"), sort_keys=True,
    ).encode("utf-8")
    fd = os.open(staging, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        _write_all(fd, payload)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(staging, target)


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


class ObservedFile(NamedTuple):
    """One restat of a tracked rollout: what is at that pathname right now.

    #968 spec 5.9: ``size`` is in DECODED space. A compressed container's byte
    length is never compared with a decoded cursor: an accepted compressed
    container reports the cursor's validated decoded size, and any other
    compressed observation is pending container work (``container_pending``),
    ``container_known`` when a verification already holds that exact
    container.
    """

    size: int
    device: int
    inode: int
    container_pending: bool = False
    container_known: bool = False
    kind: str = "plain"
    mtime_ns: "int | None" = None
    #: #970: ``"dated"`` or ``"archive"`` — where the selected container is.
    location: str = _rc.DATED


class ContainerEvidence(NamedTuple):
    """The container a cursor row last accepted, and what it holds pending."""

    kind: str
    container_size: "int | None"
    decoded_size: "int | None"
    mtime_ns: "int | None"
    device: "int | None"
    inode: "int | None"
    state: str
    pending_fingerprint: "str | None"
    #: #970 spec 5.5: the stored ``container_path`` — None means the accepted
    #: container is the logical path; otherwise the container's path.
    location: "str | None" = None

    def accepted_location(self, logical, archive_dir) -> str:
        """``"archive"`` when the accepted container sits in ``archive_dir``.

        The stored path's DIRECTORY is compared, canonically when the
        spellings differ, so a symlinked file in the archive is still an
        archive container — exactly as selection names its location. No
        archive directory, or an uncontained stored path, is ``"dated"``.
        """
        if self.location is None or archive_dir is None:
            return _rc.DATED
        parent = pathlib.Path(self.location).parent
        if parent == pathlib.Path(logical).parent:
            return _rc.DATED
        if parent == pathlib.Path(archive_dir):
            return _rc.ARCHIVE
        try:
            same = os.path.realpath(parent) == os.path.realpath(archive_dir)
        except (OSError, ValueError):
            return _rc.DATED
        return _rc.ARCHIVE if same else _rc.DATED

    def _same_container(self, kind: str, st) -> bool:
        if kind != self.kind or source_identity_replaced(
                self.device, self.inode, st.st_dev, st.st_ino):
            return False
        if kind == _rc.PLAIN:
            return True
        # Review P3-2: a compressed container also needs the exact device,
        # matching the walk's container-unchanged check and the generation
        # token (Task 1, Task 3).
        return (self.device is not None and int(self.device) == st.st_dev
                and self.container_size == st.st_size
                and self.mtime_ns == st.st_mtime_ns
                and self.decoded_size is not None)

    def accepts(self, kind: str, st) -> bool:
        return self.state == "accepted" and self._same_container(kind, st)

    def holds(self, kind: str, st) -> bool:
        if self.state not in ("pending", "unverified"):
            return False
        if not self.pending_fingerprint:     # a hold on the accepted container
            return self._same_container(kind, st)
        fp = _rc.ContainerFingerprint.from_json(self.pending_fingerprint)
        return (fp is not None and fp.kind == kind and fp.size == st.st_size
                and fp.mtime_ns == st.st_mtime_ns
                and fp.device == st.st_dev and fp.inode == st.st_ino)


_CONTAINER_EVIDENCE_COLUMNS = (
    "path, container_kind, container_size_bytes, decoded_size_bytes, "
    "mtime_ns, device_id, inode, container_state, pending_container_fingerprint, "
    "container_path")


def _container_evidence_for(conn, table: str, paths) -> "dict[str, ContainerEvidence]":
    """Container evidence for the named cursor rows, one chunked indexed read.

    No paths, no statement: an idle tick reads nothing. A store without the
    #968 columns (an unmigrated opener, a hand-built fixture) has no
    container evidence, which is exactly the plain-only world.
    """
    if table not in _CODEX_CURSOR_TABLES:
        raise ValueError("unknown codex cursor table")
    wanted = sorted({str(p) for p in paths if p})
    out: "dict[str, ContainerEvidence]" = {}
    try:
        for start in range(0, len(wanted), _CURSOR_QUERY_CHUNK):
            chunk = wanted[start:start + _CURSOR_QUERY_CHUNK]
            placeholders = ",".join("?" for _ in chunk)
            for row in conn.execute(
                    f"SELECT {_CONTAINER_EVIDENCE_COLUMNS} FROM {table} "
                    f"WHERE path IN ({placeholders})", chunk):
                out[str(row[0])] = ContainerEvidence(
                    row[1] or _rc.PLAIN, row[2], row[3], row[4], row[5],
                    row[6], row[7] or "accepted", row[8], row[9])
    except sqlite3.OperationalError:
        return {}
    return out


def _observe_logical(path: str, evidence: "ContainerEvidence | None", *,
                     archive_dir=None):
    """Restat one LOGICAL rollout through its selected container (5.2, 5.9).

    Plain wins and keeps today's single ``pathlib`` stat, so a plain estate
    is observed exactly as before; the ``.zst`` twin is statted only when the
    plain file is absent, and — #970 — the archive candidates only when neither dated
    container exists and the caller names the archive directory, in the
    leaf's selection order.

    #970 A8: location is observed separately from content. A container at a
    different location than the cursor accepted is pending location
    adoption — never a cursor gap or a vanished file. When the stat evidence
    otherwise accepts it, the walk adopts the location on its next pass, so
    the hold is ``container_known`` (the move itself changes certified
    directory evidence, which is what schedules that pass); any other
    relocation is a new container transition and is requested once.
    """
    st = None
    for kind, location, candidate in _rc.container_candidates(
            path, archive_dir=archive_dir):
        try:
            st = candidate.stat()
        except OSError:
            continue
        break
    if st is None:
        return None
    if (evidence is not None and evidence.state == "accepted"
            and evidence.accepted_location(path, archive_dir) != location):
        return ObservedFile(
            0, st.st_dev, st.st_ino, container_pending=True,
            container_known=evidence.accepts(kind, st),
            kind=kind, mtime_ns=st.st_mtime_ns, location=location)
    if evidence is not None and evidence.accepts(kind, st):
        size = (st.st_size if kind == _rc.PLAIN
                else int(evidence.decoded_size))
        return ObservedFile(size, st.st_dev, st.st_ino, kind=kind,
                            mtime_ns=st.st_mtime_ns, location=location)
    if kind == _rc.PLAIN and (evidence is None or (
            evidence.state == "accepted" and evidence.kind == _rc.PLAIN)):
        # Today's plain evidence: append, shrink and replacement are decided
        # by the existing classifier from size and identity.
        return ObservedFile(st.st_size, st.st_dev, st.st_ino, kind=kind,
                            mtime_ns=st.st_mtime_ns, location=location)
    return ObservedFile(
        0, st.st_dev, st.st_ino, container_pending=True,
        container_known=evidence is not None and evidence.holds(kind, st),
        kind=kind, mtime_ns=st.st_mtime_ns, location=location)


def source_identity_replaced(
    committed_device, committed_inode, observed_device, observed_inode,
) -> bool:
    """Does a DIFFERENT file now occupy the pathname this cursor describes?

    The single point of truth for that verdict. `classify_recent_active_path`
    below and both Codex walks (`_cctally_cache.sync_codex_cache` and
    `sync_codex_conversations`) call it, because three copies of one
    comparison is exactly the shape in which one of them silently stops
    matching the others.

    THE INODE DECIDES; THE DEVICE ONLY CORROBORATES. `st_dev` is assigned when
    a volume is mounted rather than when a file is created, so a `$CODEX_HOME`
    on an external or network volume presents every retained rollout at a new
    device number after an ordinary remount, with no file changed at all.
    Deciding replacement on the device would therefore classify the WHOLE
    estate as replaced at once: every cursor resets to byte zero, every
    incarnation bumps, no stored account range survives the bump, and every
    rollout takes a fresh attribution from whichever account is logged in now.
    That is #416's re-derive-attribution-per-sync failure, reached by a
    filesystem event that changed no file. The device stays stored and stays
    available as corroborating evidence and as a diagnostic; it is never a
    decision input on its own.

    NO EVIDENCE degrades to False, which returns the caller to its size
    comparison — precisely the pre-#769 behaviour. It covers a missing INODE
    on either side, which is what every row written before #769 S6 carries and
    what a fresh column keeps until its path is next ingested, and it covers a
    stored value that is not an integer. The second case matters because a
    raise here escapes the per-file loop and takes every LATER file in the
    estate with it, so an unreadable identity must degrade rather than fail.

    NO-EVIDENCE IS THE INODE ALONE, because the DECISION is the inode alone.
    An earlier form also required both device columns, so a row carrying a
    real inode beside a NULL device answered "no evidence" and returned the
    caller to the size comparison, which lets a same-size replacement pass as
    unchanged. Both write sites stamp the pair from one `stat`, so no row in
    the shipped tree splits them; the guard is written against the decision
    rather than against the current shape of the rows.
    """
    if committed_inode is None or observed_inode is None:
        return False
    try:
        return int(committed_inode) != int(observed_inode)
    except (TypeError, ValueError):
        return False


def classify_recent_active_path(
    *, committed_size, committed_offset, committed_complete,
    committed_device, committed_inode, observed,
) -> str:
    """Classify one recently-active rollout against its committed cursor.

    Pure. Returns one of ``unchanged``, ``append``, ``resume``, ``replaced``,
    ``cursor_gap``, ``vanished`` or ``container_pending``.

    IDENTITY OUTRANKS SIZE. A larger file at a different inode is a
    replacement, not an append: its first byte is not the continuation of the
    committed offset, so resuming there would attribute bytes from one file to
    the cursor of another. `source_identity_replaced` above owns that verdict
    and states why the inode alone decides it.

    ``resume`` is what makes a budget-stopped generation recoverable. Its
    committed size is the whole observed size, so no size comparison can see
    the unread suffix; only the completion flag can.
    """
    if observed is None:
        return "vanished"
    if getattr(observed, "container_pending", False):
        # Pending container work is decided by verification, never identity.
        return "container_pending"
    if source_identity_replaced(
        committed_device, committed_inode, observed.device, observed.inode,
    ):
        return "replaced"
    floor = max(int(committed_size or 0), int(committed_offset or 0))
    if int(observed.size) < floor:
        return "cursor_gap"
    if int(observed.size) > int(committed_size or 0):
        return "append"
    if not committed_complete:
        return "resume"
    return "unchanged"


#: How long a Codex rollout stays in the recently-active set after cctally
#: last committed a read of it. Deliberately the SAME number as the
#: certificate age bound rather than a second knob, so that under a steady
#: clock the recency window ends exactly when the exhaustive backstop falls
#: due and no path is unwatched in between.
#:
#: THE TWO ARE MEASURED ON DIFFERENT CLOCKS, and an earlier version of this
#: comment claimed they "introduce no new time bound at all", which is false.
#: The certificate ages on ``time.monotonic()``; the recency window is a
#: comparison against ``codex_session_files.last_ingested_at``, which is a
#: wall-clock ISO timestamp the ingester wrote, so it can only be measured on
#: the wall clock. A forward clock step or a suspend and resume therefore
#: empties the recency set while the certificate is still young, and for the
#: remainder of that certificate's life a mid-turn append is invisible again.
#: That is a loss of freshness, not of correctness — it degrades to exactly
#: the pre-#724 behaviour, which the expiry backstop then answers — and a
#: BACKWARD step is safe in the other direction, because it only widens the
#: window and costs extra stats. The ``ingest_complete = 0`` leg of the
#: predicate is clock-independent, so pending work is never dropped by either.
FRONTIER_RECENT_ACTIVITY_SECONDS = FRONTIER_CERTIFICATE_MAX_AGE_SECONDS


def _recency_floor_iso(now=None) -> str:
    """The lower bound of the recency window, in the writers' own spelling.

    ``codex_session_files.last_ingested_at`` is written as
    ``datetime.now(timezone.utc).isoformat()`` at COMMIT time, which is
    cctally's own observation of when it read the file. Building the bound the
    same way keeps the comparison a plain string comparison over one format.

    WALL CLOCK, unavoidably. The stored value is a wall-clock timestamp
    written by a process that may no longer exist, so there is no monotonic
    reading of it to compare against. The certificate's own age bound uses
    ``_now()`` instead, and ``FRONTIER_RECENT_ACTIVITY_SECONDS`` records what
    the divergence between the two costs.
    """
    import datetime as _dt  # noqa: PLC0415 — stdlib, one call per plan

    moment = now or _dt.datetime.now(_dt.timezone.utc)
    return (
        moment - _dt.timedelta(seconds=FRONTIER_RECENT_ACTIVITY_SECONDS)
    ).isoformat()


#: Host parameters per `IN (...)` query. SQLite's compiled default limit is
#: 999 on the builds this ships against; 400 is the figure
#: `_load_codex_session_files_rows` already chunks at, restated rather than
#: imported so the two modules stay independent.
_CURSOR_QUERY_CHUNK = 400


def select_recently_active_codex_paths(
    conn, *, table: str = "codex_session_files", extra_paths=(),
) -> dict:
    """The bounded set of Codex rollouts one plan is entitled to restat.

    Returns ``{path: (size_bytes, last_byte_offset, ingest_complete,
    device_id, inode)}`` for the union of three sources: rollouts cctally
    itself committed a read of inside the recency window, paths an interrupted
    or budget-stopped generation left incomplete, and any ``extra_paths`` the
    caller names — the valid Codex tickets in the slice being consumed.

    RECENCY IS CCTALLY'S OWN COMMIT TIME. Not the rollout's event timestamps,
    which the observed process writes; not the file's mtime, which any writer
    moves; and not the time of a verification that found nothing changed,
    which would keep a quiet file in this set for the life of the process
    simply because it kept being looked at. Only a committed read advances
    ``last_ingested_at``, and only a committed read renews recency.

    ONE QUERY OVER ONE SMALL TABLE. Both cursor tables hold one row per
    retained rollout — about 2,854 on the operator's store — and this
    predicate is evaluated once per plan. It deliberately never touches
    ``codex_session_entries``, which holds ~197,000 rows and whose cost is the
    thing the whole frontier exists to avoid.

    ``table`` selects the consumer's own cursor table. Only
    ``codex_session_files`` carries ``ingest_complete``: the transcript
    ingester has no budgeted mid-file stop, so it has no incomplete state to
    resume and every one of its rows reports complete.
    """
    if table not in _CODEX_CURSOR_TABLES:
        raise ValueError("unknown codex cursor table")
    has_completion = _CODEX_CURSOR_TABLES[table]
    completion = "ingest_complete" if has_completion else "1"
    columns = (
        f"path, size_bytes, last_byte_offset, {completion}, device_id, inode")
    predicate = "last_ingested_at >= ?"
    if has_completion:
        predicate += " OR ingest_complete = 0"
    floor = _recency_floor_iso()
    selected: dict = {}

    def _absorb(rows):
        for path, size, offset, complete, device, inode in rows:
            if not path:
                continue
            selected[str(path)] = (
                int(size or 0), int(offset or 0), bool(complete),
                None if device is None else int(device),
                None if inode is None else int(inode),
            )

    _absorb(_counted(table, conn.execute(
        f"SELECT {columns} FROM {table} WHERE {predicate}", (floor,))))
    wanted = {str(item) for item in extra_paths if item}
    missing = sorted(wanted - set(selected))
    # CHUNKED, at the same 400 `_load_codex_session_files_rows` uses. One
    # `IN (...)` over the whole missing set raises `OperationalError` past
    # SQLite's host-parameter limit, and the caller catches that as
    # `codex_cursor_unavailable` — a reason that describes store STATE, so a
    # code defect would have been reported as an unmigrated store forever.
    for start in range(0, len(missing), _CURSOR_QUERY_CHUNK):
        chunk = missing[start:start + _CURSOR_QUERY_CHUNK]
        placeholders = ",".join("?" for _ in chunk)
        _absorb(_counted(table, conn.execute(
            f"SELECT {columns} FROM {table} WHERE path IN ({placeholders})",
            chunk)))
    return selected


#: Deterministic work counters, by cursor table. `retained_file_visits` counts
#: the stats the RESTAT performs — one per member of the bounded recently-active
#: set — which is the quantity #786 bounds and the one an unbounded restat
#: would blow up. It is not the total number of stats a plan performs:
#: `_target_has_cursor_gap` and `_target_in_roots` each stat a ticketed path
#: as well and are deliberately not counted here, so on a ticketed append the
#: same path is statted at least twice against one recorded visit. The counter
#: is exact for the case it exists to protect — an idle caught-up tick names
#: no path at all, so it stats nothing and records nothing — and every extra
#: stat it omits is proportional to ticketed activity rather than to the
#: retained estate. Plain integers under the coordinator's own lock discipline
#: is enough: they are read by the benchmark harness and by nothing that makes
#: a decision.
_FRONTIER_COUNTERS: "dict[str, int]" = {}
_FRONTIER_COUNTERS_LOCK = threading.Lock()


def frontier_counters() -> dict:
    """A snapshot of the deterministic frontier work counters."""
    with _FRONTIER_COUNTERS_LOCK:
        return dict(_FRONTIER_COUNTERS)


def reset_frontier_counters() -> None:
    with _FRONTIER_COUNTERS_LOCK:
        _FRONTIER_COUNTERS.clear()


def _bump_counter(name: str, amount: int = 1) -> None:
    with _FRONTIER_COUNTERS_LOCK:
        _FRONTIER_COUNTERS[name] = _FRONTIER_COUNTERS.get(name, 0) + amount


def _observe_file(path: str, table: str,
                  evidence: "ContainerEvidence | None" = None, *,
                  archive_dir=None) -> "ObservedFile | None":
    _bump_counter(f"retained_file_visits.{table}")
    return _observe_logical(path, evidence, archive_dir=archive_dir)


#: The two Codex cursor tables the restat may read, and whether each carries
#: an ``ingest_complete`` column. The accounting ingester has a budgeted
#: mid-file stop and therefore an incomplete state; the transcript ingester
#: does not.
_CODEX_CURSOR_TABLES = {
    "codex_session_files": True,
    "codex_conversation_source_files": False,
}


def _ingest_source_table(provider: str) -> str:
    """The ACCOUNTING ingester's cursor table for one provider.

    The twin of ``_conversation_source_table`` below, which answers the same
    question for the transcript ingester. Both exist so that no planner spells
    a table name out at its own call site: the accounting planner did, and one
    literal beside one derived sibling is exactly the shape in which the two
    stop matching.

    Only the Codex answer is ever handed to ``plan_recent_active_restat``.
    ``session_files`` is deliberately absent from ``_CODEX_CURSOR_TABLES``
    above, so reaching the restat with the Claude answer raises rather than
    reading a Codex table under a Claude plan. That refusal is a backstop, not
    the mechanism: ``_restat_and_return`` gates the restat on
    ``provider == "codex"`` and is what keeps the Claude answer away from it.
    """
    if provider == "claude":
        return "session_files"
    if provider == "codex":
        return "codex_session_files"
    raise ValueError("unknown provider")


def plan_recent_active_restat(
    conn, *, table: str = "codex_session_files", extra_paths=(), roots=(),
):
    """Restat the bounded recent set and return ``(targets, escalation)``.

    ``targets`` are the paths whose suffix this tick should ingest;
    ``escalation`` is a refusal reason when one of them cannot be handled by
    targeted work at all, in which case the caller must walk exhaustively.

    An empty recent set performs ZERO stats, which is the whole shape of an
    idle caught-up tick on the production store. ``roots`` are the plan's
    frontier roots; their archive directories are the candidates an archived
    rollout is observed in (#970).
    """
    try:
        candidates = select_recently_active_codex_paths(
            conn, table=table, extra_paths=extra_paths)
    except sqlite3.DatabaseError:
        # A store whose cursor columns this binary expects are absent is store
        # STATE, not a code defect: an opener that has not yet run the
        # migration, or a fixture standing in for the table. Escalating is the
        # conservative answer, and it must be an answer rather than a raise,
        # because the planner's own `except` clause does not cover
        # `sqlite3.DatabaseError` and an escape here would end the tick.
        return frozenset(), "codex_cursor_unavailable"
    targets: set[str] = set()
    evidence = _container_evidence_for(conn, table, candidates)
    for path, (size, offset, complete, device, inode) in sorted(
        candidates.items()
    ):
        observed = _observe_file(path, table, evidence.get(path),
                                 archive_dir=_archive_dir_for(path, roots))
        verdict = classify_recent_active_path(
            committed_size=size,
            committed_offset=offset,
            committed_complete=complete,
            committed_device=device,
            committed_inode=inode,
            observed=observed,
        )
        if verdict in {"append", "resume"}:
            targets.add(path)
        elif verdict == "container_pending":
            # New transitions request verification once; known holds converge.
            if not observed.container_known:
                targets.add(path)
        elif verdict == "replaced":
            return frozenset(), "source_replaced"
        elif verdict == "cursor_gap":
            return frozenset(), "cursor_gap"
        elif verdict == "vanished":
            return frozenset(), "filesystem_changed"
    return frozenset(targets), None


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


def _configuration_generation_reason(
    owner, provider: str, records, guard_paths, configuration_generation,
):
    """Escalate when a ticket's configuration is not the one on disk now.

    A ticket written under a configuration that has since changed is not
    evidence about the configuration on disk now: the handler that wrote it
    may no longer be the managed one, so naming its path as the only target
    would rest a precise claim on a stale observation. The ``guard_paths``
    mtime comparison in each planner is the coarse form of the same check;
    this one compares the bytes. It is a no-op when the caller supplies no
    configuration evidence AND no ticket carries any, because Claude tickets
    and the benchmarks legitimately carry none.
    """
    ticket_generations = {
        record[4] for record in records if record[0] == provider}
    stamped_generations = {
        item for item in ticket_generations if item is not None}
    current_generation = _resolve_configuration_generation(
        provider, guard_paths, configuration_generation)
    if current_generation is None and not stamped_generations:
        return None
    if all(
        classify_codex_execution_observed(
            observed_generation=stamped,
            current_generation=current_generation,
        )
        for stamped in ticket_generations
    ):
        return None
    if current_generation is not None and not codex_execution_observed(
        owner.app_dir, current_generation,
    ):
        # #769 S6: the divergence diagnostic. The hook derives its digest from
        # `_codex_lifecycle_roots()` and this module recomputes one from the
        # guard paths; they agree today because both funnel through
        # `codex_hook_roots(_codex_home_roots())`. A dashboard running under a
        # different `$CODEX_HOME` than the hooks would break that, every Codex
        # ticket would escalate here forever, and #724's fix would silently
        # stop applying. This counter is what names that state: it rises on
        # every plan while the ledger's own retained generation — written by
        # whichever hook last ran — never matches the one recomputed here.
        _bump_counter(f"configuration_unobserved.{provider}")
    return "configuration_generation_changed"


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
        record[1] for record in records if record[0] == provider)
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


def _restat_and_return(
    provider: str, conn, *, cursor_table: str, paths, marker_end: int,
    ledger_epoch, ledger_sequence: int, roots=(),
):
    """#724's bounded restat, then the caught-up or targeted plan it implies.

    A mid-turn append lands before the post-turn hook writes anything, so it
    moves no ticket, no directory mtime and no cursor, and the certificate's
    age bound would otherwise be the only evidence that ever finds it.
    Restatting the paths recent activity NAMES finds it on the next ordinary
    tick at a cost proportional to that activity, and an idle caught-up estate
    names nothing, so it stats nothing.

    Scoped to Codex: the measured blind spot and the cursor-table evidence
    this reads are Codex-specific, and Claude's behaviour is deliberately
    unchanged this session. ``cursor_table`` is the CALLER's own table — the
    two consumers hold independent offsets into the same files, so a path
    caught up in one store can be behind in the other.
    """
    restat_paths = frozenset()
    if provider == "codex":
        restat_paths, escalation = plan_recent_active_restat(
            conn, table=cursor_table, extra_paths=paths, roots=roots)
        if escalation is not None:
            return FrontierPlan(provider, "full", reason=escalation)
    combined = paths | restat_paths
    if not combined:
        return FrontierPlan(
            provider, "caught_up", marker_end=marker_end, reason="unchanged",
            ledger_epoch=ledger_epoch, ledger_sequence=ledger_sequence,
        )
    return FrontierPlan(
        provider,
        "targeted",
        paths=combined,
        marker_end=marker_end,
        # A path the restat found is not a path a ticket named, and a
        # diagnostic that called both "activity" would hide exactly the
        # discovery this session added.
        reason="activity" if paths else "recent_activity",
        ledger_epoch=ledger_epoch,
        ledger_sequence=ledger_sequence,
    )


def _plan_accounting(owner, provider, conn, **kwargs):
    return DashboardIngestFrontier._plan_uncounted(
        owner, provider, conn, **kwargs)


def _plan_conversation(owner, provider, conn, **kwargs):
    return ConversationSyncFrontier._plan_uncounted(
        owner, provider, conn, **kwargs)


def _counted_plan(owner, body, provider, conn, **kwargs):
    """Record one plan's deterministic shape, by provider, consumer and mode.

    The counters exist so the benchmark harness can assert the SHAPE of a tick
    rather than only its wall clock: an idle caught-up tick that quietly starts
    visiting every retained rollout is a regression no timing threshold would
    reliably catch on a fast machine.
    """
    plan = body(owner, provider, conn, **kwargs)
    consumer = owner.CONSUMER
    _bump_counter(f"plans.{consumer}.{provider}.{plan.mode}")
    if plan.mode == "full":
        _bump_counter(f"full_walks.{consumer}.{provider}")
        debt_walks = getattr(owner, "_debt_walks", None)
        if (provider == "codex" and debt_walks is not None
                and plan.reason != CERTIFICATE_SEPARATED_REASON):
            # An early walk (#1218) starts no hold: the certificate it would
            # have replaced still stands (`_early_walk_left_debt`).
            # Review N3: the debt-only token this full plan saw, when, and
            # the activity marker's extent at that moment.
            debt_walks[provider] = (
                _debt_only_token(owner, conn), _now(), _marker_extent(owner))
    if plan.paths:
        _bump_counter(
            f"targeted_paths.{consumer}.{provider}", len(plan.paths))
    return plan


def _resolve_configuration_generation(provider: str, guard_paths, supplied):
    """The Codex configuration digest for one plan, or ``None``.

    The frontier recomputes it from the current files rather than being told,
    which keeps this protocol inside the two modules that own it: the guard
    set the planner already holds names the hook roots, and
    ``_lib_codex_hooks`` owns both directions of that relationship. A caller
    may still pass a value explicitly, which the tests and any future consumer
    with a cheaper source can do.

    Claude has no Codex hook configuration, and this protocol is scoped to
    Codex, so Claude always resolves to ``None`` and the check that reads it
    becomes a no-op.
    """
    if supplied is not _DERIVE_CONFIGURATION_GENERATION:
        return supplied
    if provider != "codex":
        return None
    try:
        import _lib_codex_hooks  # noqa: PLC0415 — optional, resolved per plan

        return _lib_codex_hooks.codex_configuration_generation_for_guard_paths(
            guard_paths)
    except Exception:
        # An unreadable configuration is evidence of nothing, and `None` never
        # matches a stamped generation, so a stamped ticket still forces the
        # exhaustive walk rather than being trusted by default.
        return None


def classify_codex_execution_observed(
    *, observed_generation, current_generation,
) -> bool:
    """Whether a Codex hook is observed to have run for THIS configuration.

    Pure. ``observed_generation`` is the configuration digest the most recent
    Codex ticket was written under; ``current_generation`` is the digest
    recomputed from the files on disk now.

    This is a strictly stronger claim than
    ``CodexHookObservation.observed_enabled``, which says only that the
    current slots classify as installed and enabled, and which is deliberately
    NOT relabelled: a root can be installed, enabled and trusted and still
    never have fired a hook. Both ``None`` cases are false — a configuration
    that cannot be read proves nothing, and a root that has written no ticket
    has produced no execution evidence at all.
    """
    if not observed_generation or not current_generation:
        return False
    return observed_generation == current_generation


def codex_execution_observed(app_dir, current_generation) -> bool:
    """The stored form of :func:`classify_codex_execution_observed`."""
    state = read_ledger_state(pathlib.Path(app_dir))
    return classify_codex_execution_observed(
        observed_generation=None if state is None else (
            state.configuration_generation),
        current_generation=current_generation,
    )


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


def invalidate_activity_marker(app_dir: pathlib.Path) -> bool:
    """Remove the activity certificate after a writer cannot append a ticket.

    Absence is an intentionally fail-closed marker state: every live frontier
    reader falls back to its ordinary full provider pass.  Serialize removal
    with writers and cutoff capture so a later successful ticket cannot be
    unlinked by an earlier failed hook.
    """
    marker = activity_marker_path(pathlib.Path(app_dir))
    lock_path = marker.with_name(_MARKER_LOCK_NAME)
    lock_fd = None
    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        lock_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        try:
            marker.unlink()
        except FileNotFoundError:
            pass
        return True
    except OSError:
        # Even when the lock itself is unavailable, an atomic unlink is safe:
        # a concurrent writer either recreates the pathname with its ticket or
        # finishes on the unlinked inode and leaves the pathname absent.  Both
        # outcomes are conservative for the next reader.
        try:
            marker.unlink()
        except FileNotFoundError:
            return True
        except OSError:
            return False
        return True
    finally:
        if lock_fd is not None:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            finally:
                os.close(lock_fd)


# ── Registry format 2 (#789/#863 spec §5.2) ─────────────────────────────────
#
# The activity ledger above is the discovery registry. Format 2 keeps its
# journal, sidecar, flock and epoch/sequence protocol and adds:
#
# - change and rescan records, each also a valid version-1 ticket, so an older
#   reader decodes them (a change record is a ticket for its path; a rescan's
#   empty path is `ambiguous_activity`, a full walk);
# - append-then-publish ordering with a consistency check of the physical
#   journal against the sidecar, where any inconsistency is damage repaired by
#   a rotation without a link;
# - the discovery file (coverage, the consumer table and the rotation link),
#   which older binaries never read or write;
# - rotation deferral for lagging consumers, a 16 MiB hard cap, and the epoch
#   link that lets a caught-up consumer cross a rotation without a walk.
#
# Every write of the sidecar, the discovery file or the journal goes through
# `write_registry` (its locked core `_write_registry_locked`). The one other
# journal mutation is `invalidate_activity_marker`'s fail-closed unlink after
# a hook could not append, which format 2 reads as damage (a journal ending
# below the sidecar) and the next writer repairs.

_DISCOVERY_STATE_NAME = "dashboard-ingest-activity.discovery.json"
_PRODUCER_LOCK_NAME = "discovery-producer.lock"
REGISTRY_FORMAT = 2
#: The journal size at which rotation is forced whatever a consumer needs.
_MARKER_HARD_CAP_BYTES = 16 * 1024 * 1024
#: A consumer entry published within this window defers a soft rotation.
_CONSUMER_DEFERRAL_SECONDS = 30 * 24 * 3600

#: Every rescan reason a format-2 record may carry (spec §6). Closed.
RESCAN_REASONS = frozenset({
    "dropped", "ids_wrapped", "volume_changed", "root_changed",
    "root_membership", "access_changed", "alias", "directory_overflow",
    "directory_changed", "subdirs", "mount", "no_history", "replay_budget",
    "producer_stall", "no_watermark",
    # #1195 6.3: a refused Claude accounting walk whose verdict markers
    # could not be confirmed withdrawn. Accounting-only: both conversation
    # planner routes skip it (`accounting_only_record`).
    "interrupted",
})


def accounting_only_record(provider, kind, reason) -> bool:
    """Whether a ledger record is for the accounting consumer alone (#1195
    6.3): a refused Claude accounting walk changes nothing a conversation
    consumer reads, so its ``rescan``/``interrupted`` record must not make a
    transcripts plan ``full`` and hide that plan's own decisions (a
    ``full``/``source_replaced`` plan rebuilds; a plain ``full`` does not)."""
    return (provider == "claude" and kind == "rescan"
            and reason == "interrupted")
#: Every reason that keeps a provider out of coverage after a walk or a
#: mount check (spec §5.3). Closed.
#: ``alias`` is read only (an older binary's entry, cleared by the next full
#: walk): since #789 fix4 R-ALIAS a symlinked source is polled, and only a
#: polled set past `DISCOVERY_POLLED_CAP` (``too_many_aliases``) withholds.
#: ``held_open_writers`` (#789 fix12) is Codex's, always: it is reported,
#: never written to the discovery file.
INCOMPLETE_REASONS = frozenset({"unreadable", "alias", "child_mount",
                                "too_many_aliases", "held_open_writers"})
#: #789 fix12 (spec §5.5 "The provider decision"): the providers coverage
#: may prove. FSEvents reports a written file only at close, and Codex keeps
#: a session's rollout open across turns and appends through that
#: descriptor, so no record can prove a Codex rollout unchanged: Codex takes
#: its existing fallback entry point in every caller, and its roots get no
#: stream, record, wake or fence.
DISCOVERY_COVERED_PROVIDERS = frozenset({"claude"})
#: The closed reason every Codex coverage check reports (#789 fix12).
HELD_OPEN_REASON = "incomplete:held_open_writers"


def discovery_covers(provider: str) -> bool:
    """Whether coverage may ever prove ``provider`` (#789 fix12)."""
    return provider in DISCOVERY_COVERED_PROVIDERS
#: The `ev` vocabulary of a change record (spec §5.2). Closed.
CHANGE_EVENTS = frozenset({
    "created", "removed", "renamed", "modified", "inode_meta", "cloned",
})

_REGISTRY_COUNTERS_LOCK = threading.Lock()
_REGISTRY_COUNTERS = {"repairs": 0, "rotations": 0, "rotations_deferred": 0}


def registry_counters() -> dict:
    """Process-local registry write counts (closed keys, counts only)."""
    with _REGISTRY_COUNTERS_LOCK:
        return dict(_REGISTRY_COUNTERS)


def _bump_registry(name: str) -> None:
    with _REGISTRY_COUNTERS_LOCK:
        _REGISTRY_COUNTERS[name] += 1


def discovery_state_path(app_dir) -> pathlib.Path:
    """The discovery file: coverage, the consumer table and the link."""
    return pathlib.Path(app_dir) / _DISCOVERY_STATE_NAME


def producer_lock_path(app_dir) -> pathlib.Path:
    """The producer lease: its flock is held only by a live producer."""
    return pathlib.Path(app_dir) / _PRODUCER_LOCK_NAME


def change_record(provider: str, path: str, fid, ev) -> dict:
    """A format-2 change record (epoch and sequence are assigned on write)."""
    if provider not in _PROVIDERS:
        raise ValueError("unknown provider")
    events = sorted(set(ev))
    if not events or not set(events) <= CHANGE_EVENTS:
        raise ValueError("unknown change event")
    return {
        "provider": provider, "path": str(path), "v": REGISTRY_FORMAT,
        "kind": "change",
        "fid": None if fid is None else int(fid), "ev": events,
    }


def rescan_record(provider: str, reason: str) -> dict:
    """A format-2 rescan record: an empty path, so older readers walk too."""
    if provider not in _PROVIDERS:
        raise ValueError("unknown provider")
    if reason not in RESCAN_REASONS:
        raise ValueError("unknown rescan reason")
    return {
        "provider": provider, "path": "", "v": REGISTRY_FORMAT,
        "kind": "rescan", "reason": reason,
    }


class DiscoveryState(NamedTuple):
    """The discovery file as a reader may use it.

    ``valid`` is false unless the file is format 2, names the sidecar's epoch
    and was published at or below the sidecar's sequence. An invalid file
    reads as unproven coverage, no link and no consumer table."""

    epoch: str
    sequence_at: int
    previous: "tuple[str, int] | None"
    coverage: dict
    consumers: dict
    valid: bool


_INVALID_DISCOVERY = DiscoveryState("", 0, None, {}, {}, False)


def _read_discovery_raw(app_dir) -> "dict | None":
    try:
        raw = discovery_state_path(app_dir).read_bytes()
    except OSError:
        return None
    try:
        value = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    return value if isinstance(value, dict) else None


def _link_of(raw: dict) -> "tuple[str, int] | None":
    link = raw.get("previous")
    if not isinstance(link, dict):
        return None
    epoch, tail = link.get("epoch"), link.get("tail")
    if not isinstance(epoch, str) or not epoch:
        return None
    if not isinstance(tail, int) or isinstance(tail, bool) or tail < 0:
        return None
    return (epoch, tail)


def _discovery_valid_for(raw: "dict | None", ledger) -> bool:
    if raw is None or ledger is None or raw.get("format") != REGISTRY_FORMAT:
        return False
    at = raw.get("sequence_at")
    if not isinstance(at, int) or isinstance(at, bool) or at < 0:
        return False
    return raw.get("epoch") == ledger.epoch and at <= ledger.sequence


def _discovery_state_of(raw: "dict | None", ledger) -> DiscoveryState:
    if not _discovery_valid_for(raw, ledger):
        return _INVALID_DISCOVERY
    coverage = raw.get("coverage")
    consumers = raw.get("consumers")
    return DiscoveryState(
        raw["epoch"], raw["sequence_at"], _link_of(raw),
        coverage if isinstance(coverage, dict) else {},
        consumers if isinstance(consumers, dict) else {}, True)


def read_discovery_state(app_dir, ledger) -> DiscoveryState:
    """The discovery file, validated against ``ledger`` (the sidecar)."""
    return _discovery_state_of(_read_discovery_raw(app_dir), ledger)


class JournalCheck(NamedTuple):
    """The physical journal against the sidecar (spec §5.2 step 1).

    ``status`` is ``ok``, ``tail_ahead`` (complete valid records past the
    sidecar's sequence: a crash between a format-2 append and its publish),
    ``tail_missing`` (the journal ends below the sidecar's sequence) or
    ``damaged`` (an unterminated or malformed line, a gap, a record from
    another epoch). ``physical_tail`` is the last record's sequence (0 when
    empty) and ``base`` the first's (``None`` when empty)."""

    status: str
    physical_tail: int
    base: "int | None"


@dataclass
class _JournalIndex:
    """One journal's validated prefix, memoized per process.

    Validation reads only the bytes past ``size`` while the file keeps its
    identity and has not shrunk, so a writer or a reader pays for what was
    appended since it last looked, not for the whole journal. Every format-2
    writer and every older writer only appends or replaces the file."""

    identity: tuple
    size: int = 0
    epoch: "str | None" = None
    base: "int | None" = None
    offsets: "list[int]" = None
    damaged: bool = False

    def __post_init__(self):
        if self.offsets is None:
            self.offsets = []

    @property
    def last(self) -> int:
        if self.base is None:
            return 0
        return self.base + len(self.offsets) - 1


_JOURNAL_INDEX_LOCK = threading.Lock()
_JOURNAL_INDEXES: "dict[str, _JournalIndex]" = {}
#: Per journal: serializes bringing its index forward (#789 CR1).
_JOURNAL_INDEX_GATES: "dict[str, threading.Lock]" = {}


def _valid_record_fields(value) -> "tuple[str, int] | None":
    """The ``(epoch, seq)`` of a structurally valid stamped record."""
    if not isinstance(value, dict) or value.get("provider") not in _PROVIDERS:
        return None
    if not isinstance(value.get("path"), str):
        return None
    epoch, seq = value.get("epoch"), value.get("seq")
    if not isinstance(epoch, str) or not epoch:
        return None
    if not isinstance(seq, int) or isinstance(seq, bool) or seq < 1:
        return None
    cfg = value.get("cfg")
    if cfg is not None and not isinstance(cfg, str):
        return None
    return epoch, seq


def _index_journal(marker: pathlib.Path) -> "tuple[_JournalIndex, bytes] | None":
    """Bring the memoized index up to the file's end; ``None`` if absent.

    Returns the index and the file's full content when it had to be read
    whole, or ``b""`` when only an appended suffix was read.

    One journal's index is brought forward by one thread at a time (a lock
    per journal, held across the read and the update), and an update builds
    a fresh index that replaces the memoized one: a returned index is never
    mutated afterwards. Two threads reading the same new tail through one
    shared index would otherwise see each other's offsets and report a gap
    the file does not hold (#789 CR1)."""
    key = str(marker)
    with _JOURNAL_INDEX_LOCK:
        gate = _JOURNAL_INDEX_GATES.setdefault(key, threading.Lock())
    with gate:
        try:
            fh = marker.open("rb")
        except FileNotFoundError:
            with _JOURNAL_INDEX_LOCK:
                _JOURNAL_INDEXES.pop(key, None)
            return None
        with fh:
            st = os.fstat(fh.fileno())
            identity = (st.st_dev, st.st_ino)
            with _JOURNAL_INDEX_LOCK:
                current = _JOURNAL_INDEXES.get(key)
            if (current is not None and current.identity == identity
                    and st.st_size == current.size):
                # Nothing appended: the memoized index as it is (it is never
                # mutated once returned), with no copy of its offsets.
                return current, b""
            if (current is None or current.identity != identity
                    or st.st_size < current.size):
                index = _JournalIndex(identity)
            else:
                index = _JournalIndex(
                    current.identity, current.size, current.epoch,
                    current.base, list(current.offsets), current.damaged)
            fh.seek(index.size)
            tail = fh.read()
        start = index.size
        position = start
        if index.damaged:
            pass
        elif tail and not tail.endswith(b"\n"):
            index.damaged = True
        else:
            for line in tail.splitlines(keepends=True):
                try:
                    value = json.loads(line.decode("utf-8"))
                except (ValueError, UnicodeDecodeError):
                    index.damaged = True
                    break
                stamp = _valid_record_fields(value)
                if stamp is None:
                    index.damaged = True
                    break
                epoch, seq = stamp
                if index.base is None:
                    index.epoch, index.base = epoch, seq
                elif epoch != index.epoch or seq != index.last + 1:
                    index.damaged = True
                    break
                index.offsets.append(position)
                position += len(line)
        if not index.damaged:
            index.size = start + len(tail)
        with _JOURNAL_INDEX_LOCK:
            _JOURNAL_INDEXES[key] = index
        return index, tail


def _check_with_index(app_dir, ledger):
    marker = activity_marker_path(app_dir)
    indexed = _index_journal(marker)
    index = None if indexed is None else indexed[0]
    if index is None or (index.base is None and not index.damaged):
        if ledger.sequence == 0:
            return JournalCheck("ok", 0, None), index
        return JournalCheck("tail_missing", 0, None), index
    if index.damaged or index.epoch != ledger.epoch:
        return JournalCheck("damaged", index.last, index.base), index
    if index.last < ledger.sequence:
        return JournalCheck("tail_missing", index.last, index.base), index
    if index.last > ledger.sequence:
        return JournalCheck("tail_ahead", index.last, index.base), index
    return JournalCheck("ok", index.last, index.base), index


def _check_journal_unlocked(app_dir, ledger) -> JournalCheck:
    return _check_with_index(app_dir, ledger)[0]


def _registry_lock(app_dir, mode: int):
    """Open and flock the writer lock; the caller closes the descriptor."""
    marker = activity_marker_path(pathlib.Path(app_dir))
    marker.parent.mkdir(parents=True, exist_ok=True)
    lock_path = marker.with_name(_MARKER_LOCK_NAME)
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, mode)
    except BaseException:
        os.close(fd)
        raise
    return fd


def _release_lock(fd: int) -> None:
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def check_journal(app_dir, ledger) -> JournalCheck:
    """`JournalCheck` of the journal against ``ledger``, under a shared lock.

    A missing journal reads as empty: consistent at sequence 0 only."""
    fd = _registry_lock(app_dir, fcntl.LOCK_SH)
    try:
        return _check_journal_unlocked(pathlib.Path(app_dir), ledger)
    finally:
        _release_lock(fd)


class SliceResult(NamedTuple):
    """The records a consumer at ``ack`` may plan from.

    ``reason`` names a discontinuity or damage (and ``records`` is then
    empty), or is ``None``. ``ack`` is the input acknowledgement after
    crossing the rotation link, which a caller acknowledges from."""

    records: "list[dict]"
    reason: "str | None"
    ack: "tuple[str, int]"


def read_slice(app_dir, ack) -> SliceResult:
    """The journal records in ``(ack, sidecar.sequence]`` (spec §5.2, §5.5).

    An ack exactly at the discovery file's ``previous`` link is translated to
    ``(epoch, 0)`` before every other check. Then a changed epoch is
    ``ledger_epoch_changed``, an ack past the tail
    ``ledger_cursor_beyond_tail``, a journal ending below the sidecar
    ``ledger_tail_missing``, and any other inconsistency ``ledger_damaged``.
    Records past the sidecar's sequence are never returned."""
    app_dir = pathlib.Path(app_dir)
    ack = (ack[0], int(ack[1]))
    fd = _registry_lock(app_dir, fcntl.LOCK_SH)
    try:
        ledger = read_ledger_state(app_dir)
        if ledger is None:
            return SliceResult([], "ledger_epoch_changed", ack)
        discovery = read_discovery_state(app_dir, ledger)
        if discovery.previous is not None and ack == discovery.previous:
            ack = (ledger.epoch, 0)
        if ack[0] != ledger.epoch:
            return SliceResult([], "ledger_epoch_changed", ack)
        if ack[1] > ledger.sequence:
            return SliceResult([], "ledger_cursor_beyond_tail", ack)
        check, index = _check_with_index(app_dir, ledger)
        if check.status == "tail_missing":
            return SliceResult([], "ledger_tail_missing", ack)
        if check.status == "damaged":
            return SliceResult([], "ledger_damaged", ack)
        if ack[1] == ledger.sequence:
            return SliceResult([], None, ack)
        if check.base is None or ack[1] < check.base - 1:
            return SliceResult([], "ledger_sequence_gap", ack)
        start = index.offsets[ack[1] + 1 - check.base]
        stop = (index.offsets[ledger.sequence + 1 - check.base]
                if ledger.sequence < check.physical_tail else index.size)
        with activity_marker_path(app_dir).open("rb") as fh:
            fh.seek(start)
            raw = fh.read(stop - start)
    finally:
        _release_lock(fd)
    records = [json.loads(line.decode("utf-8")) for line in raw.splitlines()]
    return SliceResult(records, None, ack)


def _publish_json(target: pathlib.Path, body: dict) -> None:
    staging = target.with_name(target.name + ".next")
    payload = json.dumps(
        body, ensure_ascii=True, separators=(",", ":"), sort_keys=True,
    ).encode("utf-8")
    fd = os.open(staging, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        _write_all(fd, payload)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(staging, target)


def _parse_at(value) -> "float | None":
    if not isinstance(value, str):
        return None
    try:
        import datetime as _dt
        parsed = _dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.timestamp()


def _rotation_deferred(consumers: dict, ledger) -> bool:
    """Whether a current-epoch consumer published within 30 days lags.

    Only an entry of a provider coverage may prove counts (#789 fix12): no
    Codex plan reads a discovery ack any more, so an old Codex entry (left by
    a binary that covered Codex) never defers a rotation."""
    now = time.time()
    for key, entry in consumers.items():
        if not discovery_covers(str(key).rpartition(":")[2]):
            continue
        if not isinstance(entry, dict) or entry.get("epoch") != ledger.epoch:
            continue
        sequence = entry.get("sequence")
        if not isinstance(sequence, int) or sequence >= ledger.sequence:
            continue
        at = _parse_at(entry.get("at"))
        if at is not None and now - at <= _CONSUMER_DEFERRAL_SECONDS:
            return True
    return False


def _rotate_locked(app_dir: pathlib.Path, ledger, *, link: bool, consumers):
    """Start a fresh epoch at sequence 0 with an empty journal.

    The new journal is staged, the sidecar published, then the journal
    renamed into place; the caller publishes the discovery file last. With
    ``link`` the closed ``(epoch, tail)`` is returned as the link and every
    consumer entry at exactly that position is translated to ``(new, 0)``."""
    marker = activity_marker_path(app_dir)
    staging = marker.with_name(marker.name + ".next")
    fd = os.open(staging, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    epoch = _mint_ledger_epoch()
    generation = None if ledger is None else ledger.configuration_generation
    _write_ledger_state(app_dir, epoch, 0, generation)
    os.replace(staging, marker)
    with _JOURNAL_INDEX_LOCK:
        _JOURNAL_INDEXES.pop(str(marker), None)
    previous = None
    if link and ledger is not None:
        previous = (ledger.epoch, ledger.sequence)
        for key, entry in list(consumers.items()):
            if (isinstance(entry, dict) and entry.get("epoch") == previous[0]
                    and entry.get("sequence") == previous[1]):
                consumers[key] = {**entry, "epoch": epoch, "sequence": 0}
    return LedgerState(epoch, 0, generation), previous


def _incomplete_entries(value) -> "list[dict]":
    if not isinstance(value, list):
        return []
    return [entry for entry in value if isinstance(entry, dict)
            and entry.get("provider") in _PROVIDERS
            and entry.get("reason") in INCOMPLETE_REASONS]


def _merge_coverage(current: dict, update: dict) -> dict:
    """Top-level keys of ``update`` replace ``current``'s (``None`` deletes);
    ``walks`` merges per provider, so concurrent walk outcomes of different
    providers never clobber each other. ``incomplete`` is never replaced
    whole by the producer: ``incomplete_clear`` (``[provider, reason]``
    pairs) removes entries and ``incomplete_add`` (entries) adds them, under
    the writer flock, so the producer's child-mount entries and a walk's
    ``unreadable``/``alias`` entries never overwrite each other."""
    merged = dict(current)
    clear = update.get("incomplete_clear")
    add = update.get("incomplete_add")
    if clear or add:
        drop = {tuple(pair) for pair in (clear or ())
                if isinstance(pair, (list, tuple)) and len(pair) == 2}
        kept = [entry for entry in _incomplete_entries(merged.get("incomplete"))
                if (entry["provider"], entry["reason"]) not in drop]
        present = {(entry["provider"], entry["reason"]) for entry in kept}
        for entry in _incomplete_entries(add):
            if (entry["provider"], entry["reason"]) not in present:
                kept.append(dict(entry))
                present.add((entry["provider"], entry["reason"]))
        merged["incomplete"] = kept
    for key, value in update.items():
        if key in ("incomplete_clear", "incomplete_add"):
            continue
        if value is None:
            merged.pop(key, None)
        elif key == "walks" and isinstance(value, dict):
            walks = dict(merged.get("walks") or {})
            walks.update(value)
            merged["walks"] = walks
        else:
            merged[key] = value
    return merged


def _write_registry_locked(app_dir: pathlib.Path, records, coverage, consumer):
    marker = activity_marker_path(app_dir)
    staging = marker.with_name(marker.name + ".next")
    try:
        staging.unlink()       # a stale rotation staging file (crash safety)
    except FileNotFoundError:
        pass
    ledger = read_ledger_state(app_dir)
    raw = _read_discovery_raw(app_dir) or {}
    coverage_obj = raw.get("coverage") if isinstance(
        raw.get("coverage"), dict) else {}
    consumers = dict(raw.get("consumers")) if isinstance(
        raw.get("consumers"), dict) else {}
    publish = False
    if ledger is None:
        # An unreadable sidecar mints a new epoch (as v1 does); whatever the
        # journal holds belongs to no epoch any more, so it is replaced.
        try:
            had_bytes = marker.stat().st_size > 0
        except OSError:
            had_bytes = False
        ledger, _ = _rotate_locked(app_dir, None, link=False,
                                   consumers=consumers)
        if had_bytes:
            _bump_registry("repairs")
        previous = None
        publish = True
    else:
        check = _check_journal_unlocked(app_dir, ledger)
        if check.status == "tail_ahead":
            ledger = LedgerState(ledger.epoch, check.physical_tail,
                                 ledger.configuration_generation)
            _write_ledger_state(app_dir, ledger.epoch, ledger.sequence,
                                ledger.configuration_generation)
        elif check.status in ("tail_missing", "damaged"):
            ledger, _ = _rotate_locked(app_dir, ledger, link=False,
                                       consumers=consumers)
            _bump_registry("repairs")
            publish = True
        if _discovery_valid_for(raw, ledger):
            previous = _link_of(raw)
        else:
            previous = None
            publish = True
    if records:
        try:
            size = marker.stat().st_size
        except OSError:
            size = 0
        if size >= _MARKER_ROTATE_BYTES:
            if (size < _MARKER_HARD_CAP_BYTES
                    and _rotation_deferred(consumers, ledger)):
                _bump_registry("rotations_deferred")
            else:
                ledger, previous = _rotate_locked(
                    app_dir, ledger, link=True, consumers=consumers)
                _bump_registry("rotations")
                publish = True
        lines = []
        generation = ledger.configuration_generation
        sequence = ledger.sequence
        for record in records:
            sequence += 1
            body = {**record, "epoch": ledger.epoch, "seq": sequence}
            if body.get("cfg"):
                generation = str(body["cfg"])
            lines.append(json.dumps(
                body, ensure_ascii=True, separators=(",", ":"),
                sort_keys=True).encode("utf-8") + b"\n")
        fd = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            _write_all(fd, b"".join(lines))
            os.fsync(fd)
        finally:
            os.close(fd)
        _write_ledger_state(app_dir, ledger.epoch, sequence, generation)
        ledger = LedgerState(ledger.epoch, sequence, generation)
    elif not marker.exists():
        fd = os.open(marker, os.O_WRONLY | os.O_CREAT, 0o600)
        os.close(fd)
    if coverage is not None:
        coverage_obj = _merge_coverage(coverage_obj, coverage)
        publish = True
    if consumer is not None:
        key, entry = consumer
        entry = dict(entry)
        if (previous is not None and entry.get("epoch") == previous[0]
                and entry.get("sequence") == previous[1]):
            entry.update(epoch=ledger.epoch, sequence=0)
        existing = consumers.get(key)
        pub = entry.get("pub")
        if not isinstance(pub, int) or isinstance(pub, bool):
            raise ValueError("consumer entry needs an integer pub")
        if not isinstance(existing, dict) or not isinstance(
                existing.get("pub"), int) or pub > existing["pub"]:
            consumers[str(key)] = entry
            publish = True
    if publish:
        body = {
            "format": REGISTRY_FORMAT, "epoch": ledger.epoch,
            "sequence_at": ledger.sequence, "previous": None,
            "coverage": coverage_obj, "consumers": consumers,
        }
        if previous is not None:
            body["previous"] = {"epoch": previous[0], "tail": previous[1]}
        _publish_json(discovery_state_path(app_dir), body)
    for path in (marker, marker.with_name(_MARKER_LOCK_NAME),
                 ledger_state_path(app_dir), discovery_state_path(app_dir)):
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    return ledger


def write_registry(app_dir, *, records=(), coverage: "dict | None" = None,
                   consumer: "tuple[str, dict] | None" = None) -> LedgerState:
    """The one writer of the journal, the sidecar and the discovery file.

    Under the writer flock (spec §5.2 steps 1–4):

    1. validate the journal against the sidecar: complete valid records past
       the sidecar are published first; any other inconsistency (a journal
       ending below the sidecar, a torn or malformed line, a gap, a record
       from another epoch) is repaired by a rotation without a link;
    2. append ``records`` (each gets the epoch and the next sequences) and
       fsync, rotating first at 4 MiB unless a current-epoch consumer
       published within 30 days lags, and at the 16 MiB hard cap regardless;
    3. publish the sidecar;
    4. publish the discovery file when coverage, a consumer entry or the
       link changed, or when the file is not valid for the current epoch.

    ``coverage`` merges by top-level key (``None`` deletes a key, ``walks``
    merges per provider). ``consumer`` is ``(key, entry)``; the entry
    replaces the stored one only when its ``pub`` is greater, and an entry
    at the link is translated to ``(epoch, 0)``. Returns the sidecar state
    as published. Raises ``OSError`` on any I/O failure, before the sidecar
    names records the journal does not hold."""
    app_dir = pathlib.Path(app_dir)
    fd = _registry_lock(app_dir, fcntl.LOCK_EX)
    try:
        return _write_registry_locked(app_dir, tuple(records), coverage,
                                      consumer)
    finally:
        _release_lock(fd)


def _materialize_ledger_locked(app_dir: pathlib.Path):
    """The sidecar under an already-held writer flock (`capture_cutoff`).

    The cutoff writes only to materialize: when the sidecar is absent or
    unreadable, or the journal is absent. Every materialization goes through
    the writer core, which validates first, so an absent journal under a
    nonzero sequence (a hook's fail-closed unlink) is repaired rather than
    recreated empty under a sequence it no longer holds. A present journal is
    only read here; damage in it fails the seed's prefix validation, and the
    next ticket's writer repairs it."""
    ledger = read_ledger_state(app_dir)
    if ledger is None or not activity_marker_path(app_dir).exists():
        ledger = _write_registry_locked(app_dir, (), None, None)
    return ledger


def record_activity(
    app_dir: pathlib.Path, provider: str, source_path: str,
    *, configuration_generation: "str | None" = None,
) -> bool:
    """Append one hook-owned activity ticket before background work starts.

    The ticket ``{provider, path, epoch, seq, cfg?}`` is unchanged from v1;
    it is written through `write_registry`, so it takes the next sequence
    under the writer flock and is appended BEFORE the sidecar names it. A
    ticket's ``cfg`` becomes the sidecar's ``configuration_generation``; a
    ticket without one keeps the evidence another writer left, because one
    ledger serves both providers and a Claude ticket must not erase the only
    durable record that the Codex hook ever ran.
    """
    if provider not in _PROVIDERS:
        return False
    ticket = {"provider": provider, "path": str(source_path or "")}
    if configuration_generation:
        ticket["cfg"] = str(configuration_generation)
    try:
        write_registry(pathlib.Path(app_dir), records=(ticket,))
    except OSError:
        return False
    return True


def _write_all(fd: int, payload: bytes) -> None:
    """Write one complete marker record or fail closed.

    Regular-file ``os.write`` calls may legally report a short count. The
    hook's marker lock serializes the loop, so completing the remaining bytes
    preserves one newline-delimited ticket without weakening append ordering.
    """
    pending = memoryview(payload)
    while pending:
        try:
            written = os.write(fd, pending)
        except InterruptedError:
            continue
        if written <= 0:
            raise OSError("activity marker write made no progress")
        pending = pending[written:]


@dataclass(frozen=True)
class FrontierPlan:
    provider: str
    mode: str
    paths: frozenset[str] = frozenset()
    marker_end: int = 0
    reason: str = "none"
    # The ledger generation this plan consumed and the last sequence in the
    # slice it consumed. Committing a non-full plan advances the consumer's
    # acknowledgement to exactly these, so the NEXT plan can prove it saw
    # every ticket in between.
    ledger_epoch: "str | None" = None
    ledger_sequence: int = 0
    # #789/#863 T3: what this plan's completion acknowledges with (spec
    # §5.5); ``None`` for a plan made outside the discovery adapter. Not
    # part of a plan's identity.
    discovery: "DiscoveryContext | None" = field(default=None, compare=False)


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


@dataclass(frozen=True)
class _MarkerCutoffFailure:
    reason: str = "capture_failed"


_MARKER_CUTOFF_FAILURE = _MarkerCutoffFailure()


@dataclass
class _ProviderState:
    marker_identity: tuple[int, int]
    marker_offset: int
    db_identity: tuple[int, int]
    schema_identity: tuple[int, int]
    pending_identity: tuple[str, ...]
    directory_identity: dict[str, tuple[int, int, int, int]]
    guard_identity: dict[str, tuple[int, int, int, int]]
    # Monotonic timestamp of the exhaustive walk this certificate rests on.
    # The default is deliberately far in the past so a state built without one
    # is already expired rather than trusted forever.
    seeded_at: float = 0.0
    # The ledger generation and the last sequence this consumer acknowledged.
    # `None` means no generation has ever been acknowledged, which no live
    # generation matches, so an unstamped state recovers rather than trusting.
    ack_epoch: "str | None" = None
    ack_sequence: int = 0
    # The shared provider evidence generation this certificate rests on, and
    # the normalized configured root set it was minted over.
    evidence_generation: "str | None" = None
    root_membership: tuple[str, ...] = ()
    # #1218: this certificate already spent its one early renewal.
    separation_tried: bool = False


def _frontier_memory_stats(owner):
    # #862 I8f: a diagnostic reader (`/api/debug/backend`) calls this from a
    # request thread while the owning ingest thread admits and pops states.
    # The walk runs Python code between items (`sys.getsizeof`), so walking
    # the live dict raised "dictionary changed size during iteration". The
    # frontier has no lock of its own; `dict.copy()` clones the table in one
    # C call under the GIL, which is the safe snapshot. A state's attributes
    # are only ever rebound, never grown or mutated in place, so walking a
    # snapshotted state's namespace cannot change size underneath the walk.
    states = owner._states.copy()
    estimated = retained_size_bytes(states, stop_after=FRONTIER_MAX_BYTES)
    return {
        "estimatedBytes": estimated,
        "maxBytes": FRONTIER_MAX_BYTES,
        "entryCount": len(states),
        "maxEntries": len(_PROVIDERS),
        "fallbackCount": int(owner._fallback_count),
    }


def _admit_frontier_state(owner, provider: str, state: _ProviderState) -> bool:
    candidate = dict(owner._states)
    candidate[provider] = state
    if retained_size_bytes(candidate, stop_after=FRONTIER_MAX_BYTES) > (
            FRONTIER_MAX_BYTES):
        _discard_certificate(owner, provider)
        owner._fallback_count += 1
        owner.last_seed_failure[provider] = "memory_budget"
        return False
    owner._states[provider] = state
    return True


def _issue_generation_for(owner, provider: str, conn) -> "str | None":
    """Join or mint this provider's evidence generation, or fail closed.

    Returns ``None`` when this consumer's store contradicts another
    consumer's about which exhaustive walk it rests on. That is the
    cross-restart disagreement: the in-process generation is gone, the two
    stores' stamps are all that remain, and two different non-empty answers
    cannot both be true.

    THE REFUSAL IS ONE-SHOT PER CONSUMER PER PROCESS, and it is not "self-
    correcting on the next walk" — commit ``2143bdfb8`` quoted that earlier
    wording as untrue of any walk, and this caller kept it. The refusal
    returns ``None``, so this seed FAILS and stamps nothing; the correction
    comes from the SECOND seed, which ``observe_stamp`` no longer refuses and
    which joins the live generation and writes it into this store. See
    ``FrontierGenerations.observe_stamp`` for why refusing more than once was
    an outage rather than a safeguard.
    """
    stamped = _read_generation_stamp(conn, provider)
    if not owner._generations.observe_stamp(
        provider, owner.CONSUMER, stamped
    ):
        return None
    generation = owner._generations.issue(provider, owner.CONSUMER)
    _write_generation_stamp(conn, provider, generation)
    return generation


def _discard_certificate(owner, provider: str) -> None:
    """Drop one consumer's certificate and the seed time its peer plans by
    (#1218). The consumer stays registered: `FrontierGenerations.drop` is the
    stronger form for one that stops acknowledging."""
    owner._states.pop(provider, None)
    owner._generations.clear_certificate(provider, owner.CONSUMER)


def _separated_walk_due(owner, plan: FrontierPlan, state) -> bool:
    """Whether the accounting consumer adds an early walk of the Codex tree
    after ``plan``, so that its next walk does not fall on the conversation
    consumer's (#1218).

    Only after a targeted pass that hook activity gave work to, so an idle
    dashboard walks no more than before, and every reason that asks for a
    stronger pass was answered first. The conversation certificate must be
    old enough that this walk is the early one and young enough that it stays
    clear of that certificate's own expiry; without one there is nothing to
    stay clear of. One attempt per certificate: an early walk that could not
    certify is not repeated."""
    if (plan.provider != "codex" or plan.mode != "targeted"
            or plan.reason != "activity" or state.separation_tried):
        return False
    peer = owner._generations.certificate_seeded_at(
        plan.provider, ConversationSyncFrontier.CONSUMER)
    if peer is None or (
            abs(peer - state.seeded_at) >= FRONTIER_WALK_MIN_GAP_SECONDS):
        return False
    remaining = FRONTIER_CERTIFICATE_MAX_AGE_SECONDS - (_now() - peer)
    return (FRONTIER_WALK_MIN_GAP_SECONDS < remaining
            <= FRONTIER_WALK_LEAD_SECONDS)


def _early_walk_left_debt(owner, state, conn) -> bool:
    """Whether the store reads incomplete only because this certificate's
    early walk found prune debt (#1218). That walk read every source and
    left the certificate standing, so planning goes on from it as if the
    walk had not run: tickets, recent growth and the certificate's own
    expiry, whose walk then starts the debt hold. A cleared debt ends it."""
    return (state.separation_tried
            and _debt_only_token(owner, conn) is not None
            and _prune_debt_present(owner, conn) is True)


class FrontierGenerations:
    """One provider evidence generation, shared by every registered consumer.

    #769 S6, #716 Task A. The two frontiers each held their own certificate
    state and their own byte cursor into one shared ticket ledger, and nothing
    tied them together: both could report themselves caught up while resting
    on different bodies of evidence, and neither could say whether the other
    had consumed the walk it was trusting.

    A generation is minted by the first exhaustive walk that has no live
    generation to join. A later walk by another consumer JOINS it rather than
    replacing it, which is what makes "both consumers are on one generation" a
    statement with content. It RETIRES once every registered consumer has
    acknowledged it, and only then does the next walk mint a new one.

    REGISTRATION IS BY PARTICIPATION, and that is the explicit form rather
    than an assumed one. A consumer registers the first time it actually seeds
    or plans a provider, so a process that never runs a transcript pass — the
    standalone TUI builds only an accounting frontier — has no conversation
    consumer to wait for and its generations retire normally. Registering at
    CONSTRUCTION would be wrong for a specific reason:
    `ConversationSyncFrontier.capture_cutoff` constructs a throwaway
    `DashboardIngestFrontier` purely to reuse one method, and that object
    would otherwise register an accounting consumer that never acknowledges
    anything and hold every generation open forever.

    Every method takes the lock. Two dashboard threads reach one of these.
    """

    def __init__(self, app_dir):
        self.app_dir = pathlib.Path(app_dir)
        self._lock = threading.RLock()
        self._registered: dict[str, set[str]] = {}
        self._live: dict[str, str] = {}
        self._acknowledged: dict[str, dict[str, str]] = {}
        self._observed: dict[str, dict[str, "str | None"]] = {}
        # The `(epoch, sequence)` each consumer last acknowledged into the
        # ticket ledger. Separate from `_acknowledged`, which tracks the
        # EVIDENCE generation: two consumers may legitimately sit at different
        # sequences inside one ledger generation, and the reconciliation below
        # judges only the generation.
        self._ledger_acks: dict[str, dict[str, tuple]] = {}
        # When each consumer's standing certificate was seeded (#1218).
        self._seeded: dict[str, dict[str, float]] = {}

    def _register_locked(self, provider: str, consumer: str) -> None:
        """Registration is by PARTICIPATION — see this class's docstring.

        Private, and called from every method a consumer reaches, because
        there is no separate moment at which a consumer announces itself: the
        first plan, seed or acknowledgement IS the announcement, and a public
        `register` nobody called was the alternative this replaced.
        """
        self._registered.setdefault(provider, set()).add(consumer)

    def record_ledger_acknowledgement(
        self, provider: str, consumer: str, epoch, sequence: int,
    ) -> None:
        """Publish where this consumer's byte cursor stands in the ledger."""
        if not epoch:
            return
        with self._lock:
            self._register_locked(provider, consumer)
            self._ledger_acks.setdefault(provider, {})[consumer] = (
                str(epoch), int(sequence))

    def record_certificate(
        self, provider: str, consumer: str, seeded_at: float,
    ) -> None:
        """Publish when this consumer's certificate was seeded (#1218)."""
        with self._lock:
            self._seeded.setdefault(provider, {})[consumer] = seeded_at

    def clear_certificate(self, provider: str, consumer: str) -> None:
        with self._lock:
            self._seeded.get(provider, {}).pop(consumer, None)

    def certificate_seeded_at(
        self, provider: str, consumer: str,
    ) -> "float | None":
        with self._lock:
            return self._seeded.get(provider, {}).get(consumer)

    def peer_ledger_acknowledgements(self, provider: str, consumer: str):
        """Every OTHER consumer's ledger acknowledgement, as a tuple."""
        with self._lock:
            return tuple(
                value for other, value in
                self._ledger_acks.get(provider, {}).items()
                if other != consumer
            )

    def observe_stamp(self, provider: str, consumer: str, stamp) -> bool:
        """Record what this consumer's store claimed when first examined.

        Returns False ONCE per consumer when that claim contradicts another
        consumer's. This is the cross-restart check: the in-process generation
        is gone, so the two stores' own stamps are the only remaining
        statement about which exhaustive walk each of them rests on, and two
        different non-empty answers cannot both be true.

        REGISTERS THE CONSUMER, like every other method a consumer reaches.
        Without that, a refused consumer is not registered, so its peer can
        commit a clean plan, become the only registered consumer, retire the
        generation on its own, and leave the second seed minting a FRESH
        generation instead of joining the live one — which stamps this store
        with a third value and leaves the two stores still disagreeing. The
        cost of registering is the one the participation deviation in the
        session spec already records: a consumer that refuses and then never
        seeds again holds the live generation open for the life of the
        process. Retirement is NOT purely diagnostic — ``_retired_locked`` is
        what ``issue`` consults to choose between minting a fresh generation
        and rejoining the live one, while the public ``generation_retired``
        accessor is read only by tests. A generation held open therefore means
        later walks rejoin it and stamp both stores with the SAME value, which
        is agreement rather than divergence, and this path writes nothing to
        ``_ledger_acks``, so it cannot reach the seventh discontinuity. The
        repair it buys is what makes the two stores converge, so the trade is
        deliberate.

        FIRST OBSERVATION WINS, and it is never overwritten. What this dict
        holds is each consumer's PRE-PROCESS claim — what its store said
        before this process touched it — and NOT a live mirror of disk. The
        distinction is load-bearing rather than pedantic: this process writes
        a generation into the store of every consumer that seeds
        successfully, so refreshing the record afterwards would let the value
        THIS process just wrote contradict a peer that had agreed with the
        estate all along, and force a spurious exhaustive walk. With more than
        two consumers the retained pre-process claim can outlive the
        disagreement it described, and a consumer whose first observation
        lands after another consumer's refusal was lifted may then refuse once
        against it. The one-shot key is ``(provider, consumer)``, so that
        bound is ONE extra exhaustive walk per consumer and the worst case
        over N consumers is N of them, not one. It is the direction to be
        wrong in, and production has exactly two consumers.

        ONE-SHOT, and that bound is the whole difference between a safe check
        and an outage. Two stores holding different stamps is not a rare
        corruption: a generation retires once every registered consumer
        acknowledges it, the next exhaustive walk mints a fresh one, and only
        the store of the consumer that walked is stamped with it — so two
        consumers whose walks land in different rounds leave two different
        stamps behind as an ordinary outcome. Measured on the sealed #786
        current corpus after one ordinary dashboard run, both providers'
        stamps differed. A refusal that never lifted therefore held the
        refusing consumer on a full plan on EVERY tick, and #769 S6's own
        measurement caught the estate walking all 3,012 retained rollouts once
        every five seconds. Refusing once costs one exhaustive walk; that walk
        stamps this consumer's store, which is what makes the two agree again
        and what the recorded reasoning always claimed happened.

        An absent stamp is not a claim. Every store predating this protocol is
        in that state, and so is a fresh install.
        """
        with self._lock:
            self._register_locked(provider, consumer)
            seen = self._observed.setdefault(provider, {})
            first_observation = consumer not in seen
            contradicted = stamp is not None and any(
                other != consumer and value is not None and value != stamp
                for other, value in seen.items()
            )
            seen.setdefault(consumer, stamp)
            return not (contradicted and first_observation)

    def issue(self, provider: str, consumer: str) -> str:
        """The generation this consumer's exhaustive walk belongs to."""
        with self._lock:
            self._register_locked(provider, consumer)
            live = self._live.get(provider)
            if live is None or self._retired_locked(provider, live):
                live = secrets.token_hex(16)
                self._live[provider] = live
                self._acknowledged[provider] = {}
            return live

    def acknowledge(self, provider: str, consumer: str, generation) -> None:
        if not generation:
            return
        with self._lock:
            self._register_locked(provider, consumer)
            self._acknowledged.setdefault(provider, {})[consumer] = generation

    def drop(self, provider: str, consumer: str) -> None:
        """Deregister one consumer, e.g. after `drop_provider` discards it.

        A consumer that has abandoned its certificate can no longer
        acknowledge anything, so leaving it registered would hold this
        generation and every later one open for the life of the process.
        """
        with self._lock:
            self._registered.get(provider, set()).discard(consumer)
            self._acknowledged.get(provider, {}).pop(consumer, None)
            # The ledger acknowledgement goes with it. A consumer that has
            # abandoned its certificate is no longer describing any ledger
            # position, so reconciling a live consumer against the cursor it
            # left behind would force exhaustive recovery over a claim nobody
            # is making any more.
            self._ledger_acks.get(provider, {}).pop(consumer, None)
            self._seeded.get(provider, {}).pop(consumer, None)

    def retired(self, provider: str, generation) -> bool:
        with self._lock:
            return self._retired_locked(provider, generation)

    def _retired_locked(self, provider: str, generation) -> bool:
        if not generation:
            return True
        acknowledged = self._acknowledged.get(provider, {})
        registered = self._registered.get(provider, set())
        if not registered:
            return True
        return all(
            acknowledged.get(consumer) == generation
            for consumer in registered
        )


#: One coordinator per data directory, because the generation is a property of
#: the estate rather than of any object that happens to be looking at it. Two
#: frontiers in one process must reach the same one, and they are constructed
#: independently in `_cctally_dashboard` and `_cctally_tui`, so the shared
#: object cannot be passed between them without changing both callers.
_FRONTIER_GENERATIONS: "dict[str, FrontierGenerations]" = {}
_FRONTIER_GENERATIONS_LOCK = threading.Lock()


def frontier_generations(app_dir) -> FrontierGenerations:
    key = str(pathlib.Path(app_dir))
    with _FRONTIER_GENERATIONS_LOCK:
        existing = _FRONTIER_GENERATIONS.get(key)
        if existing is None:
            existing = FrontierGenerations(app_dir)
            _FRONTIER_GENERATIONS[key] = existing
        return existing


# NOTE (#769 S6 T1 review R9): there is deliberately NO
# `reset_frontier_generations`. One shipped in T1 as a production test hook and
# was removed here, because #769 S6's constraints forbid adding one and the
# `reset_*` family cited to justify it was created by this same session: as of
# T1 the only commit introducing that sibling helper was 6d479343a, inside T1
# itself. (Search for the definition rather than quoting the literal search
# string, which would make this comment a second hit and falsify the claim.)
# `reset_frontier_counters` stays because `bin/cctally-bench` calls it;
# this one had no caller outside `tests/`. Isolation is now the test estate's
# own job: `tests/conftest.py` substitutes `_FRONTIER_GENERATIONS` for the
# duration of every test through `monkeypatch`, which restores the real
# registry afterwards and is the mechanism `tests/_pytest_isolation_plugin.py`
# already reasons about for a module global.


def frontier_generation_meta_key(provider: str) -> str:
    """The `cache_meta` key each store stamps its acknowledged generation in."""
    return f"dashboard_frontier_generation_{provider}"


def _read_generation_stamp(conn, provider: str) -> "str | None":
    try:
        row = conn.execute(
            "SELECT value FROM cache_meta WHERE key=? LIMIT 1",
            (frontier_generation_meta_key(provider),),
        ).fetchone()
    except sqlite3.DatabaseError:
        return None
    if row is None or not row[0]:
        return None
    return str(row[0])


def _write_generation_stamp(conn, provider: str, generation: str) -> None:
    """Best effort. A store that cannot be stamped simply carries no claim.

    Refusing the seed instead would turn a read-only or contended connection
    into a permanent full-walk loop, which is a worse outcome than losing one
    cross-restart consistency check.

    #862 I8i: a stamp that already holds ``generation`` is not rewritten (a
    seed that joins the live generation would otherwise commit the identical
    row, moving the store's write identity for nothing); the commit still
    runs, so a caller's open transaction ends exactly as before.
    """
    try:
        if _read_generation_stamp(conn, provider) == generation:
            conn.commit()
            return
        conn.execute(
            "INSERT INTO cache_meta(key,value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (frontier_generation_meta_key(provider), generation),
        )
        conn.commit()
    except sqlite3.DatabaseError:
        pass


def codex_frontier_roots(configured_homes) -> "tuple[_rc.CodexLocations, ...]":
    """The Codex frontier roots for the configured homes (#970 spec 5.1, 5.8).

    One ``CodexLocations`` per configured entry, by the leaf's native-home
    recognition: a home with ``sessions/`` or ``archived_sessions/`` walks
    ``<home>/sessions`` and owns ``<home>/archived_sessions``; any other
    existing directory is walked directly with no archive; anything else is
    not a root. De-duplicated by walk root in configured order, exactly as the
    walk's own roots are. Both the dashboard and the TUI build their frontier
    roots here, so the two planners and the walk agree on the scope.
    """
    out: "list[_rc.CodexLocations]" = []
    seen: set = set()
    for configured in configured_homes:
        locations = _rc.home_locations(configured)
        if locations is None or locations.walk_root in seen:
            continue
        seen.add(locations.walk_root)
        out.append(locations)
    # #970 N4: an archive another configured root walks belongs to that root,
    # exactly as in the walk's own roots.
    return tuple(_rc.release_walked_archives(out))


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


def normalized_root_membership(roots) -> tuple[str, ...]:
    """The configured root SET, as certificate identity.

    Sorted and de-duplicated, so reordering `$CODEX_HOME` is not a change
    while adding or removing an entry is. Without this a configured root could
    be added or removed with no filesystem change anywhere and an old
    certificate would still look caught up, because plan-time roots were used
    only to validate ticket targets. Codex roots are flattened first, so an
    existing archive directory is a member (#970).
    """
    return tuple(sorted({
        str(pathlib.Path(root).absolute())
        for root in _flatten_frontier_roots(roots)
    }))


def _stat_identity(path: pathlib.Path) -> tuple[int, int, int, int]:
    st = path.stat()
    return (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_ctime_ns)


def _stat_identity_or_missing(path: pathlib.Path) -> tuple[int, int, int, int]:
    """Represent an already-absent directory as a stable observed state."""
    try:
        return _stat_identity(path)
    except OSError:
        return (0, 0, 0, 0)


def _database_path(conn) -> pathlib.Path:
    for _seq, name, path in conn.execute("PRAGMA database_list"):
        if name == "main" and path:
            return pathlib.Path(path)
    raise OSError("database path unavailable")


def _database_identity(conn):
    st = _database_path(conn).stat()
    return st.st_dev, st.st_ino


def _schema_identity(conn) -> tuple[int, int]:
    schema = int(conn.execute("PRAGMA schema_version").fetchone()[0])
    user = int(conn.execute("PRAGMA user_version").fetchone()[0])
    return schema, user


def _pending_identity(conn) -> tuple[str, ...]:
    placeholders = ",".join("?" for _ in _PENDING_META_KEYS)
    rows = conn.execute(
        f"SELECT key FROM cache_meta WHERE key IN ({placeholders}) ORDER BY key",
        _PENDING_META_KEYS,
    )
    return tuple(str(row[0]) for row in rows)


def _provider_complete(conn, provider: str) -> bool:
    if provider == "claude":
        # #916: a residual-only walk certifies every on-disk source as fully
        # as a clean one; the orphan rows it leaves are never read or written
        # by a walk, so they cannot hide pending work.
        row = conn.execute(
            "SELECT 1 FROM cache_meta WHERE key IN (?, ?) LIMIT 1",
            (_COMPLETE_KEYS[provider], CLAUDE_WALK_ORPHAN_RESIDUAL_KEY),
        ).fetchone()
        return row is not None
    row = conn.execute(
        "SELECT 1 FROM cache_meta WHERE key=? LIMIT 1",
        (_COMPLETE_KEYS[provider],),
    ).fetchone()
    return row is not None


def _source_paths(conn, provider: str) -> tuple[str, ...]:
    """Every absolute accounting source path, as the stored string.

    Strings rather than ``pathlib.Path`` objects: ``_source_directory_closure``
    resolves each distinct parent directory once, so building a path object
    per source row here was pure overhead on a large store (#880).
    """
    table = _ingest_source_table(provider)
    return tuple(
        str(row[0])
        for row in _counted(table, conn.execute(f"SELECT path FROM {table}"))
        if row[0] and os.path.isabs(str(row[0]))
    )


def _is_canonical_absolute(raw: str) -> bool:
    """Whether ``str(pathlib.Path(raw)) == raw`` for an absolute ``raw``.

    POSIX pathlib drops empty and ``.`` segments and a trailing separator, and
    keeps a leading ``//`` as a distinct anchor. A string with none of those
    spellings is already in pathlib's form, so its parent is the text before
    its last separator. ``/`` itself is excluded so that every string this
    accepts has a non-empty final segment.
    """
    return (
        raw.startswith("/")
        and "//" not in raw
        and "/./" not in raw
        and not raw.endswith("/")
        and not raw.endswith("/.")
    )


def _add_source_chain_pathlib(raw: str, normalized_roots, directories) -> None:
    """The original per-source pathlib derivation, for a non-canonical string.

    Adds the parent of ``raw`` and every directory above it, up to and
    including the FIRST root in ``normalized_roots`` order that lexically
    contains it. A parent outside every root contributes nothing.
    """
    parent = pathlib.Path(raw).parent
    for root in normalized_roots:
        try:
            parent.relative_to(root)
        except ValueError:
            continue
        cur = parent
        while True:
            directories.add(str(cur))
            if cur == root:
                break
            cur = cur.parent
        break


def _source_directory_closure(read_sources, roots) -> tuple[pathlib.Path, ...]:
    """The directory set a walk certifies: the roots, plus each source's chain.

    A source contributes its parent and every directory above it up to the
    FIRST configured root, in the caller's order, that lexically contains the
    parent; a source outside every root contributes nothing. That is exactly
    the per-source ``pathlib`` derivation this replaced, and it returns the
    same sorted tuple of ``pathlib.Path`` objects.

    What changed is the cost (#880). Thousands of source rows share a few
    thousand parent directories, and the old loop built a path object per row,
    tested it against each root with ``relative_to``, and re-walked an
    ancestor chain its siblings had already collected. Here a canonical string
    is handled as text: each distinct parent is resolved once, and a chain
    walk stops at the first directory whose chain up to the SAME root is
    already collected. The memo is keyed by root, not shared, because with
    nested roots a directory can be complete up to an inner root while the
    directories between that inner root and an outer one are not — stopping
    at "already in the set" would lose them whenever the outer root comes
    first. A non-canonical string (``//``, ``/./``, a trailing separator)
    falls back to the original pathlib computation for that one row.

    ``read_sources`` is called only after the roots are resolved, the order
    the pathlib derivation used, so an unresolvable root fails as the OSError
    the seed path treats as a non-certifiable walk rather than behind a store
    error.
    """
    normalized_roots = tuple(
        pathlib.Path(root).absolute() for root in _flatten_frontier_roots(roots))
    root_strings = tuple(str(root) for root in normalized_roots)
    # A canonical parent strictly below root `r` starts with `r + "/"`; the
    # filesystem root is already its own prefix. A root anchored at `//` can
    # contain no canonical parent, and none of its prefixes match one.
    root_prefixes = tuple(
        root if root.endswith("/") else root + "/" for root in root_strings)
    directories = set(root_strings)
    # complete[i]: directories whose whole chain up to root i is collected.
    complete = tuple({root} for root in root_strings)
    resolved_parents = set()
    for raw in read_sources():
        if not _is_canonical_absolute(raw):
            _add_source_chain_pathlib(raw, normalized_roots, directories)
            continue
        parent = raw[:raw.rfind("/")] or "/"
        if parent in resolved_parents:
            continue
        resolved_parents.add(parent)
        for index, prefix in enumerate(root_prefixes):
            if parent != root_strings[index] and not parent.startswith(prefix):
                continue
            chain = complete[index]
            cur = parent
            # Terminates: `cur` lies strictly below root i until it becomes
            # root i, which is in `chain` from the start.
            while cur not in chain:
                chain.add(cur)
                directories.add(cur)
                cur = cur[:cur.rfind("/")] or "/"
            break
    return tuple(pathlib.Path(directory) for directory in sorted(directories))


def _directory_paths(conn, provider: str, roots) -> tuple[pathlib.Path, ...]:
    return _source_directory_closure(
        lambda: _source_paths(conn, provider), roots)


def _directory_identity(conn, provider: str, roots):
    return {
        str(path): _stat_identity_or_missing(path)
        for path in _directory_paths(conn, provider, roots)
    }


def _restat_directory_identity(saved):
    """Restat every saved directory key; ``(0, 0, 0, 0)`` when it is gone.

    Both frontiers run this on every idle tick over thousands of keys. The
    keys are ``str(path)`` of the paths the walk stated, already in pathlib's
    normalized form, so ``os.stat`` on the key stats exactly what
    ``pathlib.Path(key).stat()`` would — without building a path object per
    key per tick, which cost about three times the stat itself (#880).

    That equivalence holds for exactly those keys: non-empty ``str`` values
    with no trailing separator. An empty key, a trailing slash, bytes or an
    integer would behave differently, and the walk never records one.
    """
    identity = {}
    for raw in saved:
        try:
            st = os.stat(raw)
        except OSError:
            identity[raw] = (0, 0, 0, 0)
        else:
            identity[raw] = (
                st.st_dev, st.st_ino, st.st_mtime_ns, st.st_ctime_ns)
    return identity


def _guard_identity(paths):
    result = {}
    for raw in paths:
        path = pathlib.Path(raw)
        try:
            result[str(path)] = _stat_identity(path)
        except OSError:
            result[str(path)] = (0, 0, 0, 0)
    return result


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
    """Decode a ledger slice into ``(provider, path, epoch, sequence, cfg,
    kind, reason)``.

    A record written before the continuity protocol carries neither an epoch
    nor a sequence, and it decodes to ``(provider, path, None, None)`` rather
    than raising. That distinction matters: an upgraded install still holds
    pre-protocol tickets ahead of its cursor, and treating them as malformed
    would refuse to seed a certificate at all instead of forcing one recovery
    walk that then consumes them.

    ``kind`` is ``None`` for a hook ticket and the record's ``kind`` for a
    format-2 discovery record (``change``, ``rescan``); ``reason`` is a
    rescan record's reason (#1195), else ``None``. Every record counts
    for sequence continuity; a Codex discovery record is not evidence
    (`_planner_evidence`, #789 fix13/fix14).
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
        reason = value.get("reason")
        records.append((value["provider"], path, epoch, sequence, generation,
                        value.get("kind"),
                        reason if isinstance(reason, str) else None))
    return records


def _record_kind_reason(record):
    """``(provider, kind, reason)`` of a decoded ledger record (#1195)."""
    return (record[0], record[5] if len(record) > 5 else None,
            record[6] if len(record) > 6 else None)


def _planner_evidence(records):
    """The decoded records a native planner may treat as activity evidence
    (#789 fix13, narrowed in fix14; spec §5.5 "The provider decision" and
    "Fallback plan").

    Every hook ticket is evidence, and so is every **Claude** discovery
    record: Claude is a covered provider, and when a seeded Claude consumer
    temporarily lacks coverage its native planner is the fallback, where "a
    change record in that slice is just a ticket" (a ``change`` targets its
    path, a ``rescan``'s empty path plans a full walk). Dropping those would
    leave a grown transcript ``caught_up`` until certificate expiry.

    Only a **Codex** discovery record is excluded. Codex is never covered, so
    an unread Codex record that a #789 build before fix 12 wrote must not
    read as a ticket for its path (an extra target) or, with its empty path,
    as ``ambiguous_activity`` (a full walk); Codex plans as it does without
    the producer. Such records still consume their sequences
    (`_ledger_slice_decision` reads every record). A record carrying no
    ``kind`` is a ticket, so every journal an older hook wrote stays
    evidence."""
    return [record for record in records
            if record[0] != "codex" or len(record) < 6 or record[5] is None]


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


def _target_has_cursor_gap(conn, provider: str, source_path: str, *,
                           roots=()) -> bool:
    table = "session_files" if provider == "claude" else "codex_session_files"
    row = next(_counted(table, conn.execute(
        f"SELECT size_bytes, last_byte_offset FROM {table} WHERE path=?",
        (source_path,),
    )), None)
    if row is None:
        return False  # a genuinely new file is a valid targeted append
    floor = max(int(row[0] or 0), int(row[1] or 0))
    if provider == "codex":
        observed = _observe_logical(
            source_path,
            _container_evidence_for(conn, table, [source_path]).get(source_path),
            archive_dir=_archive_dir_for(source_path, roots))
        if observed is None:
            return True
        if observed.container_pending:
            return False   # pending container work, not a missing-file gap
        return observed.size < floor
    try:
        actual_size = pathlib.Path(source_path).stat().st_size
    except OSError:
        return True
    return actual_size < floor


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


def is_dashboard_activity_claude_hook_handler(handler: object) -> bool:
    """Require the exact executable handler shape that writes tickets."""
    if not isinstance(handler, dict) or handler.get("type") != "command":
        return False
    command = handler.get("command")
    if not isinstance(command, str):
        return False
    try:
        tokens = shlex.split(command)
    except ValueError:
        return False
    return bool(
        len(tokens) == 2
        and pathlib.Path(tokens[0]).is_absolute()
        and pathlib.Path(tokens[0]).name in {"cctally", "cctally-npm-shim.js"}
        and tokens[1] == "hook-tick"
    )


def provider_sync_certifiable(mode: str, stats: object) -> bool:
    """Whether one provider result can advance or mint a certificate."""
    if mode == "caught_up":
        return True
    if stats is None:
        return False
    common_clean = not any((
        getattr(stats, "lock_contended", False),
        getattr(stats, "barrier_retry", False),
        getattr(stats, "files_failed", 0),
        getattr(stats, "files_deferred_torn", 0),
        getattr(stats, "container_pending", 0),
        getattr(stats, "files_deferred_reset", 0),
        getattr(stats, "deferred_reason", None),
        getattr(stats, "prune_refused", False),
        getattr(stats, "budget_exhausted", False),
        getattr(stats, "maintenance_failed", False),
    ))
    if not common_clean:
        return False
    if mode == "targeted":
        return bool(getattr(stats, "targeted_clean", True))
    if mode == "full":
        # #916: ``full_walk_residual_only`` exists only on the Claude
        # ``IngestStats``; Codex stats and ``_DebtCleared`` read False.
        return bool(getattr(stats, "full_walk_complete", False)
                    or getattr(stats, "full_walk_residual_only", False))
    return False



#: #939 D5: what an accounting tick could not finish, per provider. A refusal
#: or a per-file leftover keeps ``drained`` from releasing writeIo's admission
#: hold, and a change in it between two counted conversation passes keeps the
#: second from settling.
ACCOUNTING_RESIDUAL_FIELDS = (
    "deferred_reason", "rebuild_refused", "prune_refused",
    "finalization_deferred", "maintenance_failed", "files_failed",
    "files_deferred_torn", "container_pending",
)


def accounting_census_complete(
    mode: str, stats: object, *, expected_paths: int = 0,
) -> bool:
    """Whether one accounting result visited its whole census (#939 D5).

    A frontier-certified ``caught_up`` plan covers its census; a missing result
    in any other mode does not. Otherwise only what cut the walk short fails
    it (lock contention, an exhausted budget, a drain yield, Codex backlog
    files), and a targeted census must be exactly its plan. It deliberately
    reads neither ``full_walk_complete`` nor ``targeted_clean``: one
    persistently unreadable file clears both, and a refusal or a leftover is
    the tick's residual (``accounting_residual``), not an unvisited census.
    """
    if mode == "caught_up":
        return True
    if stats is None:
        return False
    if any((
        getattr(stats, "lock_contended", False),
        getattr(stats, "budget_exhausted", False),
        getattr(stats, "drain_yielded", False),
        getattr(stats, "backlog_files", 0),
    )):
        return False
    if mode == "targeted":
        return int(getattr(stats, "files_total", 0) or 0) == expected_paths
    return mode == "full"


def accounting_residual(stats: object) -> tuple:
    """The ``(name, value)`` pairs of what one accounting result left
    unfinished (#939 D5); ``()`` when nothing."""
    if stats is None:
        return ()
    return tuple(
        (name, value) for name in ACCOUNTING_RESIDUAL_FIELDS
        if (value := getattr(stats, name, None)))


class DashboardIngestFrontier:
    """One process-local certificate per provider, rebuilt after full sync."""

    #: This frontier's name in the shared generation coordinator.
    CONSUMER = "accounting"

    def __init__(self, app_dir: pathlib.Path):
        self.app_dir = pathlib.Path(app_dir)
        self._states: dict[str, _ProviderState] = {}
        self._debt_walks: dict = {}
        self.last_seed_failure: dict[str, str] = {}
        self._fallback_count = 0
        self._generations = frontier_generations(self.app_dir)

    def _issue_generation(self, provider: str, conn) -> "str | None":
        return _issue_generation_for(self, provider, conn)

    def evidence_generation(self, provider: str) -> "str | None":
        state = self._states.get(provider)
        return None if state is None else state.evidence_generation

    def generation_retired(self, provider: str, generation) -> bool:
        return self._generations.retired(provider, generation)

    def memory_stats(self):
        return _frontier_memory_stats(self)

    def capture_cutoff(self) -> "MarkerCutoff | _MarkerCutoffFailure":
        """Capture a writer-serialized boundary before a full walk starts.

        Materializing an absent marker under the same flock used by hook
        writers gives the first full walk a real zero-byte cutoff. A ticket
        appended after this method returns therefore remains pending instead
        of being swallowed by finalization.
        """
        marker = activity_marker_path(self.app_dir)
        lock_path = marker.with_name(_MARKER_LOCK_NAME)
        lock_fd = None
        marker_fd = None
        try:
            marker.parent.mkdir(parents=True, exist_ok=True)
            lock_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            # Materialize the ledger generation here for the same reason the
            # marker itself is materialized here: the first full walk needs a
            # real zero-sequence boundary to acknowledge. Without one the
            # consumer would acknowledge "no ledger", the first hook ticket
            # would mint a generation, and that first ticket would present as
            # a replacement rather than as the append it is. The sidecar is
            # minted through the registry's one writer (#789 spec §5.2), and
            # BEFORE the marker is opened, because minting replaces a journal
            # that belongs to no epoch.
            ledger = _materialize_ledger_locked(pathlib.Path(self.app_dir))
            marker_fd = os.open(marker, os.O_RDONLY | os.O_CREAT, 0o600)
            st = os.fstat(marker_fd)
        except OSError:
            return _MARKER_CUTOFF_FAILURE
        finally:
            if marker_fd is not None:
                os.close(marker_fd)
            if lock_fd is not None:
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_UN)
                finally:
                    os.close(lock_fd)
        return MarkerCutoff(
            (st.st_dev, st.st_ino), st.st_size,
            ledger.epoch, ledger.sequence)

    def seed_provider(
        self, provider: str, conn, *, roots, guard_paths=(), trusted=True,
        cutoff: "MarkerCutoff | _MarkerCutoffFailure | None" = None,
    ) -> bool:
        if provider not in _PROVIDERS:
            raise ValueError("unknown provider")
        if not trusted:
            self.last_seed_failure[provider] = "untrusted_hook_configuration"
            _discard_certificate(self, provider)
            return False
        marker = activity_marker_path(self.app_dir)
        try:
            boundary = cutoff if cutoff is not None else self.capture_cutoff()
            if not isinstance(boundary, MarkerCutoff):
                self.last_seed_failure[provider] = "cutoff_capture_failed"
                _discard_certificate(self, provider)
                return False
            st = marker.stat()
            marker_identity = (st.st_dev, st.st_ino)
            if marker_identity != boundary.identity or st.st_size < boundary.end:
                self.last_seed_failure[provider] = "activity_marker_changed"
                _discard_certificate(self, provider)
                return False
            _validate_marker_prefix(marker, boundary)
            pending_identity = _pending_identity(conn)
            if pending_identity:
                self.last_seed_failure[provider] = "maintenance_pending"
                _discard_certificate(self, provider)
                return False
            if not _provider_complete(conn, provider):
                self.last_seed_failure[provider] = "incomplete_store"
                _discard_certificate(self, provider)
                return False
            generation = self._issue_generation(provider, conn)
            if generation is None:
                self.last_seed_failure[provider] = "generation_disagreement"
                _discard_certificate(self, provider)
                return False
            candidate = _ProviderState(
                marker_identity=marker_identity,
                marker_offset=boundary.end,
                db_identity=_database_identity(conn),
                schema_identity=_schema_identity(conn),
                pending_identity=pending_identity,
                directory_identity=_directory_identity(conn, provider, roots),
                guard_identity=_guard_identity(guard_paths),
                seeded_at=_now(),
                # The exhaustive walk consumed everything up to the cutoff, so
                # the ledger position AT the cutoff is what it acknowledges.
                ack_epoch=boundary.ledger_epoch,
                ack_sequence=boundary.ledger_sequence,
                evidence_generation=generation,
                root_membership=normalized_root_membership(roots),
            )
            if not _admit_frontier_state(self, provider, candidate):
                return False
            # Published so the OTHER consumer can reconcile against it. A
            # successful exhaustive walk consumed everything up to the cutoff,
            # so the cutoff's ledger position IS this consumer's new
            # acknowledgement, and recording it only at commit time would
            # leave a freshly reseeded consumer invisible to its peer.
            self._generations.record_ledger_acknowledgement(
                provider, self.CONSUMER,
                boundary.ledger_epoch, boundary.ledger_sequence)
            self._generations.record_certificate(
                provider, self.CONSUMER, candidate.seeded_at)
            self.last_seed_failure[provider] = ""
            return True
        except (OSError, ValueError) as exc:
            self.last_seed_failure[provider] = f"{type(exc).__name__}:{exc}"
            _discard_certificate(self, provider)
            return False

    def plan_provider(
        self, provider: str, conn, *, roots, guard_paths=(),
        configuration_generation=_DERIVE_CONFIGURATION_GENERATION,
    ) -> FrontierPlan:
        return _counted_plan(self, _plan_accounting, provider, conn,
                             roots=roots, guard_paths=guard_paths,
                             configuration_generation=configuration_generation)

    def _plan_uncounted(
        self, provider: str, conn, *, roots, guard_paths=(),
        configuration_generation=_DERIVE_CONFIGURATION_GENERATION,
    ) -> FrontierPlan:
        hold = _debt_hold_plan(self, provider, conn)
        if hold is not None:
            return hold
        state = self._states.get(provider)
        if state is None:
            return FrontierPlan(provider, "full", reason="unseeded")
        # Checked before every other guard: an expired certificate needs a full
        # walk whatever the remaining evidence says, and answering here keeps
        # the expiry itself free of database and filesystem work.
        if _now() - state.seeded_at >= FRONTIER_CERTIFICATE_MAX_AGE_SECONDS:
            return FrontierPlan(provider, "full", reason="certificate_expired")
        marker = activity_marker_path(self.app_dir)
        try:
            if _database_identity(conn) != state.db_identity:
                raise ValueError("database_replaced")
            if _schema_identity(conn) != state.schema_identity:
                raise ValueError("schema_changed")
            if (not _provider_complete(conn, provider)
                    and not _early_walk_left_debt(self, state, conn)):
                raise ValueError("incomplete_store")
            if _pending_identity(conn) != state.pending_identity:
                raise ValueError("maintenance_changed")
            if _guard_identity(guard_paths) != state.guard_identity:
                raise ValueError("hook_config_changed")
            # The configured root SET, before any filesystem comparison. A
            # root added or removed with no filesystem change anywhere moves
            # none of the directory identities below, because those describe
            # only the roots the certificate was minted over.
            if normalized_root_membership(roots) != state.root_membership:
                raise ValueError("root_membership_changed")
            if _restat_directory_identity(
                state.directory_identity
            ) != state.directory_identity:
                raise ValueError("filesystem_changed")
            marker_identity, marker_end, records = _read_marker(
                marker, state.marker_offset)
            if marker_identity != state.marker_identity:
                raise ValueError("marker_replaced")
        except (OSError, ValueError) as exc:
            reason = str(exc) if str(exc) else "ambiguous"
            return FrontierPlan(provider, "full", reason=reason)
        reason, ledger_epoch, ledger_sequence = _ledger_slice_decision(
            self, provider, state, records)
        if reason is not None:
            return FrontierPlan(provider, "full", reason=reason)
        evidence = _planner_evidence(records)
        reason = _configuration_generation_reason(
            self, provider, evidence, guard_paths, configuration_generation)
        if reason is not None:
            return FrontierPlan(
                provider, "full", marker_end=marker_end, reason=reason)
        paths, reason = _ticket_target_paths(provider, evidence, roots)
        if reason is not None:
            return FrontierPlan(
                provider, "full", marker_end=marker_end, reason=reason)
        if any(_target_has_cursor_gap(conn, provider, path, roots=roots)
               for path in paths):
            return FrontierPlan(provider, "full", reason="cursor_gap")
        return _restat_and_return(
            provider, conn, cursor_table=_ingest_source_table(provider),
            paths=paths, marker_end=marker_end, ledger_epoch=ledger_epoch,
            ledger_sequence=ledger_sequence, roots=roots,
        )

    def separated_walk_plan(
        self, plan: FrontierPlan, conn,
    ) -> "FrontierPlan | None":
        """The early walk to run after ``plan`` was committed, or None
        (#1218, `_separated_walk_due`). The caller has already run and
        committed the tick's own pass, so nothing that pass owed waits for
        this walk."""
        state = self._states.get(plan.provider)
        if state is None or not _separated_walk_due(self, plan, state):
            return None
        state.separation_tried = True
        return _counted_plan(
            self, lambda owner, provider, conn: FrontierPlan(
                provider, "full", reason=CERTIFICATE_SEPARATED_REASON),
            plan.provider, conn)

    def commit_provider(
        self, plan: FrontierPlan, conn, *, roots, guard_paths=(), trusted=True,
        cutoff: "MarkerCutoff | _MarkerCutoffFailure | None" = None,
    ) -> None:
        """Advance a clean caught-up/targeted plan; full plans are reseeded."""
        if plan.mode == "full":
            self.seed_provider(
                plan.provider, conn, roots=roots, guard_paths=guard_paths,
                trusted=trusted, cutoff=cutoff,
            )
            return
        state = self._states.get(plan.provider)
        if state is None:
            return
        # The acknowledgement moves with the BYTE cursor, not with this
        # provider's own tickets: one ledger serves both providers, so a
        # Claude ticket the Codex consumer skipped over is still a sequence
        # the Codex consumer has now passed. Leaving it unacknowledged would
        # make the next plan read a hole that is not a hole.
        if plan.ledger_epoch is not None:
            state.ack_epoch = plan.ledger_epoch
            state.ack_sequence = plan.ledger_sequence
            self._generations.record_ledger_acknowledgement(
                plan.provider, self.CONSUMER,
                plan.ledger_epoch, plan.ledger_sequence)
        # Committing a clean plan is this consumer's acknowledgement that it
        # has consumed the evidence generation its certificate rests on.
        self._generations.acknowledge(
            plan.provider, self.CONSUMER, state.evidence_generation)
        if plan.mode == "caught_up":
            # The plan already compared every guard. Advancing an empty marker
            # slice must remain O(1); recomputing the estate here would erase
            # the fast-negative immediately after taking it.
            state.marker_offset = plan.marker_end
            return
        # Targeted ingest may have changed schema-neutral cache guard values;
        # refresh every cheap guard from the committed connection.
        state.marker_offset = plan.marker_end
        state.db_identity = _database_identity(conn)
        state.schema_identity = _schema_identity(conn)
        state.pending_identity = _pending_identity(conn)
        state.directory_identity = _directory_identity(
            conn, plan.provider, roots)
        state.guard_identity = _guard_identity(guard_paths)
        _admit_frontier_state(self, plan.provider, state)


def _conversation_pending_identity(conn) -> tuple[str, ...]:
    placeholders = ",".join("?" for _ in _CONVERSATION_PENDING_META_KEYS)
    rows = conn.execute(
        f"SELECT key FROM cache_meta WHERE key IN ({placeholders}) ORDER BY key",
        _CONVERSATION_PENDING_META_KEYS,
    )
    return tuple(str(row[0]) for row in rows)


def _conversation_source_table(provider: str) -> str:
    if provider == "claude":
        return "conversation_source_files"
    if provider == "codex":
        return "codex_conversation_source_files"
    raise ValueError("unknown provider")


def _conversation_source_paths(conn, provider: str) -> tuple[str, ...]:
    """Every absolute transcript source path, as the stored string.

    The transcript twin of ``_source_paths``, and a string for the same reason.
    """
    table = _conversation_source_table(provider)
    return tuple(
        str(row[0])
        for row in _counted(table, conn.execute(f"SELECT path FROM {table}"))
        if row[0] and os.path.isabs(str(row[0]))
    )


def _conversation_directory_paths(conn, provider: str, roots):
    return _source_directory_closure(
        lambda: _conversation_source_paths(conn, provider), roots)


def _conversation_directory_identity(conn, provider: str, roots):
    return {
        str(path): _stat_identity_or_missing(path)
        for path in _conversation_directory_paths(conn, provider, roots)
    }


def _conversation_row_has_evidence(conn, provider: str,
                                   source_path: str) -> bool:
    """Whether the path's transcript cursor row carries the #789 spec 5.6
    incarnation evidence its sync resolves a same-size change with (Claude:
    ``source_ctime_ns``; Codex: the head anchor). A store without the
    columns has none."""
    table = _conversation_source_table(provider)
    column = "source_ctime_ns" if provider == "claude" else "head_sha256"
    try:
        row = next(_counted(table, conn.execute(
            f"SELECT {column} FROM {table} WHERE path=?", (source_path,))),
            None)
    except sqlite3.OperationalError:
        return False
    return row is not None and row[0] is not None


def _conversation_target_risk(conn, provider: str, source_path: str, *,
                              roots=(), resolver: bool = False) -> str | None:
    """Classify a ticketed path that cannot use ordinary append ingest.

    ``resolver`` (a covered plan, #789 fix8 R-REPLACED): a same-size change
    of a Claude row that carries spec 5.6 evidence is not
    ``source_replaced``. Its targeted read fails the four-field shortcut and
    reaches the incarnation resolver, which hashes the whole committed
    prefix and re-reads only that file when its bytes changed, so it needs
    no from-zero rebuild of the provider's whole transcript store. A row
    without evidence keeps today's size rule, so it still escalates, and so
    does every Codex row (#789 fix9): its two 4 KiB anchors cannot see a
    same-size rewrite between them, and its targeted reader defers a
    replacement it does see instead of replaying it."""
    resolver = resolver and provider == "claude"
    table = _conversation_source_table(provider)
    row = next(_counted(table, conn.execute(
        f"SELECT size_bytes,mtime_ns,last_byte_offset FROM {table} WHERE path=?",
        (source_path,),
    )), None)
    if row is None:
        return None
    stored_size = int(row[0] or 0)
    floor = max(stored_size, int(row[2] or 0))
    if provider == "codex":
        # #968 spec 5.9: the same container-aware contract as the accounting
        # planner, so the two planners converge.
        observed = _observe_logical(
            source_path,
            _container_evidence_for(conn, table, [source_path]).get(source_path),
            archive_dir=_archive_dir_for(source_path, roots))
        if observed is None:
            return "cursor_gap"
        if observed.container_pending:
            return None
        if observed.size < floor:
            return "cursor_gap"
        if (observed.kind == _rc.PLAIN and observed.size == stored_size
                and observed.mtime_ns != int(row[1] or 0)
                and not (resolver and _conversation_row_has_evidence(
                    conn, provider, source_path))):
            return "source_replaced"
        return None
    try:
        stat = pathlib.Path(source_path).stat()
    except OSError:
        return "cursor_gap"
    if stat.st_size < floor:
        return "cursor_gap"
    if (stat.st_size == stored_size and stat.st_mtime_ns != int(row[1] or 0)
            and not (resolver and _conversation_row_has_evidence(
                conn, provider, source_path))):
        return "source_replaced"
    return None


def conversation_sync_certifiable(
    mode: str, stats: object, *, expected_paths: int = 0,
) -> bool:
    """Whether one transcript result may advance its process certificate."""
    if mode == "caught_up":
        return True
    if stats is None:
        return False
    if any((
        getattr(stats, "lock_contended", False),
        getattr(stats, "barrier_retry", False),
        getattr(stats, "files_failed", 0),
        getattr(stats, "files_deferred_torn", 0),
        getattr(stats, "container_pending", 0),
        getattr(stats, "container_reads_held", 0),
        getattr(stats, "deferred_reason", None),
        getattr(stats, "prune_refused", False),
        getattr(stats, "budget_exhausted", False),
        getattr(stats, "maintenance_failed", False),
    )):
        return False
    total = int(getattr(stats, "files_total", 0) or 0)
    held = sum((getattr(stats, "container_skipped", None) or {}).values())
    completed = (
        int(getattr(stats, "files_processed", 0) or 0)
        + int(getattr(stats, "files_skipped_unchanged", 0) or 0)
        + int(held)
        + int(getattr(stats, "barrier_files_deferred", 0) or 0)
    )
    if mode == "targeted":
        # A source deleted after planning is filtered before the sync sees it;
        # do not consume that ticket as an empty successful target set.
        return total == expected_paths and completed == total
    if mode == "full":
        # There is no durable conversation-walk sentinel.  The per-call census
        # is therefore the proof that the exhaustive discovery actually drained.
        return completed == total and not getattr(stats, "prune_debt_pending", 0)
    return False



def conversation_census_complete(
    mode: str, stats: object, *, expected_paths: int = 0,
) -> bool:
    """Whether one transcript pass visited every file of its census (#939 D5).

    `conversation_sync_certifiable` without the predicates and the
    completed-count equality that describe per-file leftovers (failed, torn,
    pending, held and deferred files, refused prunes and prune debt,
    ``barrier_retry``): those are the pass's residual, which writeIo's
    admission hold compares between passes. Only what cut the walk short and
    finishes on its own fails it (lock contention, an exhausted budget), and a
    targeted census must be exactly its plan. A deferred reason (a refused
    pricing write, a pending rebuild, an unavailable barrier, too little free
    space) and a maintenance failure can repeat for the dashboard's whole
    life, so they join the residual instead
    (`_lib_write_io.conversation_residual`): a changed one restarts the
    settled chain and an identical one settles.
    """
    if mode == "caught_up":
        return True
    if stats is None:
        return False
    if any((
        getattr(stats, "lock_contended", False),
        getattr(stats, "budget_exhausted", False),
    )):
        return False
    if mode == "targeted":
        return int(getattr(stats, "files_total", 0) or 0) == expected_paths
    return mode == "full"


def conversation_residual_paths(stats) -> "frozenset[str] | None":
    """The per-file residual of one Claude transcript pass (#789 fix8
    R-BARRIER): every file the pass could not finish now and a later read
    may, named from the result's own leftover fields (its outstanding and
    failed reads). Only Claude transcripts acknowledge discovery (#789
    fix12: Codex is never covered, so its container, barrier and held-read
    leftovers are not collected for an ack).

    ``None`` when a failed count has no named path behind it: such a
    residual cannot be carried as outstanding, so the ack stays withheld."""
    if stats is None:
        return frozenset()
    paths = {str(p) for p in (getattr(stats, "outstanding_paths", None)
                              or ())}
    failed = {str(p) for p in (getattr(stats, "failed_paths", None) or ())}
    if getattr(stats, "files_failed", 0) and not failed:
        return None
    return frozenset(paths | failed)


def conversation_ack_certifiable(mode: str, stats: object, *,
                                 expected_paths: int = 0) -> bool:
    """Whether one transcript pass may write its discovery ack (#789 fix8
    R-BARRIER). Per-file residuals never withhold it: they become the ack's
    outstanding paths (`conversation_residual_paths`). The pass must have
    visited its census (`conversation_census_complete`) and met no
    pass-level deferral: a deferred reason (a pending rebuild, a refused
    pricing write, insufficient free space, an unavailable barrier, a torn
    identity read), a maintenance failure, a refused rebuild or prune, prune
    debt after a full walk, or a torn deferral. Those still withhold the ack,
    so the next plan retries the pass, exactly as before."""
    if mode == "caught_up":
        return True
    if not conversation_census_complete(mode, stats,
                                        expected_paths=expected_paths):
        return False
    if conversation_pass_refusal(mode, stats) is not None:
        return False
    return conversation_residual_paths(stats) is not None


#: The closed reasons `conversation_pass_refusal` reports besides a
#: deferred reason (#789 fix9 R-BARRIER (k)).
CONVERSATION_REFUSAL_REASONS = frozenset({
    "maintenance_failed", "rebuild_refused", "prune_refused",
    "torn_deferral", "prune_debt"})


def conversation_pass_refusal(mode: str, stats) -> "str | None":
    """The pass-level deferral that withholds a transcript pass's ack, as a
    closed reason (#789 fix9 R-BARRIER (k), spec 5.5): the deferred reason
    itself (a pending rebuild, a refused pricing write, insufficient free
    space, an unavailable barrier, a torn identity read), else one of
    `CONVERSATION_REFUSAL_REASONS`; ``None`` for a pass with none."""
    if stats is None or mode == "caught_up":
        return None
    reason = getattr(stats, "deferred_reason", None)
    if reason:
        return str(reason)
    for flag, value in (
            ("maintenance_failed", getattr(stats, "maintenance_failed", False)),
            ("rebuild_refused", getattr(stats, "rebuild_refused", None)),
            ("prune_refused", getattr(stats, "prune_refused", False)),
            ("torn_deferral", getattr(stats, "files_deferred_torn", 0)),
            ("prune_debt", mode == "full"
             and getattr(stats, "prune_debt_pending", 0))):
        if value:
            return flag
    return None


def _codex_publication_backlog(conn) -> "tuple[bool, frozenset[str]]":
    """Certificates newer than their publication (#968 spec 5.11).

    A seal token the conversations store has not acknowledged means a
    publication pass is due; its contributor paths are the files that pass
    must read. Any read failure answers "nothing due": the conversation pass
    itself fails closed.
    """
    import _lib_codex_publication_barrier as barrier
    try:
        sealed = conn.execute("SELECT value FROM cache_db.cache_meta WHERE key=?",
                              (barrier.SEAL_SEQ_KEY,)).fetchone()
        if sealed is None:
            return False, frozenset()
        seen = conn.execute("SELECT value FROM main.cache_meta WHERE key=?",
                            (barrier.PUBLISHED_SEQ_KEY,)).fetchone()
        if seen is not None and seen[0] == sealed[0]:
            return False, frozenset()
        paths: set = set()
        for _key, _revision, text in conn.execute(
                barrier.BACKLOG_CERTIFICATES_SQL):
            cert = barrier.parse_certificate(text)
            if cert is not None:
                paths.update(c["path"] for c in cert["contributors"])
        return True, frozenset(paths)
    except sqlite3.Error:
        return False, frozenset()


class ConversationSyncFrontier:
    """Independent hook-journal certificates for `conversations.db`.

    The activity file is shared evidence, not a consumable queue.  This class
    owns its byte cursor independently of :class:`DashboardIngestFrontier` and
    guards the transcript store's own schema/cursor tables.
    """

    #: This frontier's name in the shared generation coordinator.
    CONSUMER = "conversation"

    def __init__(self, app_dir: pathlib.Path):
        self.app_dir = pathlib.Path(app_dir)
        self._states: dict[str, _ProviderState] = {}
        self._debt_walks: dict = {}
        self.last_seed_failure: dict[str, str] = {}
        self._fallback_count = 0
        self._generations = frontier_generations(self.app_dir)

    def _issue_generation(self, provider: str, conn) -> "str | None":
        return _issue_generation_for(self, provider, conn)

    def evidence_generation(self, provider: str) -> "str | None":
        state = self._states.get(provider)
        return None if state is None else state.evidence_generation

    def generation_retired(self, provider: str, generation) -> bool:
        return self._generations.retired(provider, generation)

    def memory_stats(self):
        return _frontier_memory_stats(self)

    def capture_cutoff(self) -> "MarkerCutoff | _MarkerCutoffFailure":
        # Same writer-serialized boundary as the accounting frontier; keeping
        # the implementation single-sourced prevents the two readers assigning
        # different meaning to the first ticket in a newly-created marker.
        return DashboardIngestFrontier(self.app_dir).capture_cutoff()

    def drop_provider(self, provider: str) -> bool:
        """Discard one provider's certificate, returning whether one existed.

        For work that mutates the transcript store OUTSIDE a sync pass, where
        no stats object reaches `provider_sync_certifiable` (#729). The orphan
        prune is that case: its deletions commit on their own, and when the
        rollup re-derive that should follow them is refused, a certificate
        minted before the prune would let the next pass skip exactly the work
        the refusal left undone.
        """
        if provider not in _PROVIDERS:
            raise ValueError("unknown provider")
        # Deregister before discarding the certificate. A consumer with no
        # certificate cannot acknowledge anything, so leaving it registered
        # would hold this generation and every later one open for the life of
        # the process — and the accounting frontier would then never see one
        # retire, however cleanly it committed.
        self._generations.drop(provider, self.CONSUMER)
        return self._states.pop(provider, None) is not None

    def seed_provider(
        self, provider: str, conn, *, roots, guard_paths=(), trusted=True,
        cutoff: "MarkerCutoff | _MarkerCutoffFailure | None" = None,
    ) -> bool:
        if provider not in _PROVIDERS:
            raise ValueError("unknown provider")
        if not trusted:
            self.last_seed_failure[provider] = "untrusted_hook_configuration"
            _discard_certificate(self, provider)
            return False
        marker = activity_marker_path(self.app_dir)
        try:
            boundary = cutoff if cutoff is not None else self.capture_cutoff()
            if not isinstance(boundary, MarkerCutoff):
                raise ValueError("cutoff_capture_failed")
            st = marker.stat()
            marker_identity = (st.st_dev, st.st_ino)
            if marker_identity != boundary.identity or st.st_size < boundary.end:
                raise ValueError("activity_marker_changed")
            _validate_marker_prefix(marker, boundary)
            pending = _conversation_pending_identity(conn)
            if pending:
                raise ValueError("maintenance_pending")
            generation = self._issue_generation(provider, conn)
            if generation is None:
                # Reported verbatim rather than through the enclosing
                # `except`, whose handler prefixes the exception type: this is
                # a named refusal, not an unexpected error.
                self.last_seed_failure[provider] = "generation_disagreement"
                _discard_certificate(self, provider)
                return False
            candidate = _ProviderState(
                marker_identity=marker_identity,
                marker_offset=boundary.end,
                db_identity=_database_identity(conn),
                schema_identity=_schema_identity(conn),
                pending_identity=pending,
                directory_identity=_conversation_directory_identity(
                    conn, provider, roots),
                guard_identity=_guard_identity(guard_paths),
                seeded_at=_now(),
                ack_epoch=boundary.ledger_epoch,
                ack_sequence=boundary.ledger_sequence,
                evidence_generation=generation,
                root_membership=normalized_root_membership(roots),
            )
            if not _admit_frontier_state(self, provider, candidate):
                return False
            # Published so the OTHER consumer can reconcile against it. A
            # successful exhaustive walk consumed everything up to the cutoff,
            # so the cutoff's ledger position IS this consumer's new
            # acknowledgement, and recording it only at commit time would
            # leave a freshly reseeded consumer invisible to its peer.
            self._generations.record_ledger_acknowledgement(
                provider, self.CONSUMER,
                boundary.ledger_epoch, boundary.ledger_sequence)
            self._generations.record_certificate(
                provider, self.CONSUMER, candidate.seeded_at)
            self.last_seed_failure[provider] = ""
            return True
        except (OSError, ValueError) as exc:
            self.last_seed_failure[provider] = f"{type(exc).__name__}:{exc}"
            _discard_certificate(self, provider)
            return False

    def plan_provider(
        self, provider: str, conn, *, roots, guard_paths=(),
        configuration_generation=_DERIVE_CONFIGURATION_GENERATION,
    ):
        return _counted_plan(self, _plan_conversation, provider, conn,
                             roots=roots, guard_paths=guard_paths,
                             configuration_generation=configuration_generation)

    def _plan_uncounted(
        self, provider: str, conn, *, roots, guard_paths=(),
        configuration_generation=_DERIVE_CONFIGURATION_GENERATION,
    ):
        hold = _debt_hold_plan(self, provider, conn)
        if hold is not None:
            if provider == "codex":
                due, backlog = _codex_publication_backlog(conn)
                if due:
                    # The hold withholds a certificate, not a publication the
                    # cache has sealed; with no certificate held,
                    # commit_provider ignores the targeted result.
                    return replace(hold, mode="targeted", paths=backlog,
                                   reason="publication_backlog")
            return hold
        state = self._states.get(provider)
        if state is None:
            return FrontierPlan(provider, "full", reason="unseeded")
        # Checked before every other guard: an expired certificate needs a full
        # walk whatever the remaining evidence says, and answering here keeps
        # the expiry itself free of database and filesystem work.
        if _now() - state.seeded_at >= FRONTIER_CERTIFICATE_MAX_AGE_SECONDS:
            return FrontierPlan(provider, "full", reason="certificate_expired")
        marker = activity_marker_path(self.app_dir)
        try:
            if _database_identity(conn) != state.db_identity:
                raise ValueError("database_replaced")
            if _schema_identity(conn) != state.schema_identity:
                raise ValueError("schema_changed")
            if _conversation_pending_identity(conn) != state.pending_identity:
                raise ValueError("maintenance_changed")
            if _guard_identity(guard_paths) != state.guard_identity:
                raise ValueError("hook_config_changed")
            # The configured root SET, before any filesystem comparison. A
            # root added or removed with no filesystem change anywhere moves
            # none of the directory identities below, because those describe
            # only the roots the certificate was minted over.
            if normalized_root_membership(roots) != state.root_membership:
                raise ValueError("root_membership_changed")
            if _restat_directory_identity(
                state.directory_identity
            ) != state.directory_identity:
                raise ValueError("filesystem_changed")
            marker_identity, marker_end, records = _read_marker(
                marker, state.marker_offset)
            if marker_identity != state.marker_identity:
                raise ValueError("marker_replaced")
        except (OSError, ValueError) as exc:
            return FrontierPlan(
                provider, "full", reason=str(exc) or "ambiguous")
        reason, ledger_epoch, ledger_sequence = _ledger_slice_decision(
            self, provider, state, records)
        if reason is not None:
            return FrontierPlan(provider, "full", reason=reason)
        # #1195 6.3: a refused Claude accounting walk's rescan record is the
        # accounting consumer's alone; this route keeps evaluating the slice
        # (its replacement decisions included) instead of planning a full walk
        # on the record's empty path (`ambiguous_activity`).
        evidence = [record for record in _planner_evidence(records)
                    if not accounting_only_record(*_record_kind_reason(record))]
        reason = _configuration_generation_reason(
            self, provider, evidence, guard_paths, configuration_generation)
        if reason is not None:
            return FrontierPlan(
                provider, "full", marker_end=marker_end, reason=reason)
        paths, reason = _ticket_target_paths(provider, evidence, roots)
        if reason is not None:
            return FrontierPlan(
                provider, "full", marker_end=marker_end, reason=reason)
        target_risks = {
            _conversation_target_risk(conn, provider, path, roots=roots)
            for path in paths
        }
        if "source_replaced" in target_risks:
            return FrontierPlan(provider, "full", reason="source_replaced")
        if "cursor_gap" in target_risks:
            return FrontierPlan(provider, "full", reason="cursor_gap")
        plan = _restat_and_return(
            provider, conn, cursor_table=_conversation_source_table(provider),
            paths=paths, marker_end=marker_end, ledger_epoch=ledger_epoch,
            ledger_sequence=ledger_sequence, roots=roots,
        )
        if provider == "codex" and plan.mode in ("caught_up", "targeted"):
            due, backlog = _codex_publication_backlog(conn)
            if due:
                plan = replace(
                    plan, mode="targeted", paths=plan.paths | backlog,
                    reason=("publication_backlog" if plan.mode == "caught_up"
                            else plan.reason))
        return plan

    def commit_provider(
        self, plan: FrontierPlan, conn, *, roots, guard_paths=(), trusted=True,
        cutoff: "MarkerCutoff | _MarkerCutoffFailure | None" = None,
    ) -> None:
        if plan.mode == "full":
            self.seed_provider(
                plan.provider, conn, roots=roots, guard_paths=guard_paths,
                trusted=trusted, cutoff=cutoff)
            return
        state = self._states.get(plan.provider)
        if state is None:
            return
        if plan.ledger_epoch is not None:
            state.ack_epoch = plan.ledger_epoch
            state.ack_sequence = plan.ledger_sequence
            self._generations.record_ledger_acknowledgement(
                plan.provider, self.CONSUMER,
                plan.ledger_epoch, plan.ledger_sequence)
        self._generations.acknowledge(
            plan.provider, self.CONSUMER, state.evidence_generation)
        state.marker_offset = plan.marker_end
        if plan.mode == "caught_up":
            return
        state.db_identity = _database_identity(conn)
        state.schema_identity = _schema_identity(conn)
        state.pending_identity = _conversation_pending_identity(conn)
        state.directory_identity = _conversation_directory_identity(
            conn, plan.provider, roots)
        state.guard_identity = _guard_identity(guard_paths)
        _admit_frontier_state(self, plan.provider, state)


# ── #789/#863 T3: durable acknowledgements and covered planning (spec §5.5) ──

DISCOVERY_CONSUMER_ID_KEY = "discovery_consumer_id"
DISCOVERY_PUBLICATION_SEQ_KEY = "discovery_publication_seq"
#: An ack's outstanding set holds at most this many paths; a larger set is
#: stored as ``"full"``, which makes the next plan full (spec §5.5).
DISCOVERY_OUTSTANDING_CAP = 1024
DISCOVERY_OUTSTANDING_FULL = "full"
#: An ack's polled set (#789 fix4 R-ALIAS) holds at most this many symlinked
#: sources; a full walk finding more lists the provider incomplete
#: (``too_many_aliases``) and the fallback planner runs.
DISCOVERY_POLLED_CAP = 2000
#: A polled entry whose read did not reach its bytes: it never equals an
#: observed stat, so the next plan targets it.
DISCOVERY_POLLED_UNREAD = "unread"
#: A long-lived process retries an uncertifiable covered targeted result for
#: this long before its next plan is full (``targeted_uncertified``).
DISCOVERY_TARGETED_UNCERTIFIED_SECONDS = 120.0
#: An ack's residual paths (a subset of its outstanding set: files no read
#: can finish now, #789 fix8 R-BARRIER) are targeted by a covered plan only
#: when a slice record names them, or at most this often (the producer's
#: upkeep cadence), never on every plan.
DISCOVERY_RESIDUAL_RETARGET_SECONDS = 60.0


def _discovery_clock() -> float:
    """The residual retarget cadence's clock (a test seam)."""
    return time.monotonic()
#: The store each frontier acknowledges in (D3), named in consumer entries.
_DISCOVERY_STORE_OF = {"accounting": "cache", "conversation": "conversations"}


def discovery_population_key(provider: str) -> str:
    if provider not in _PROVIDERS:
        raise ValueError("unknown provider")
    return f"discovery_population_{provider}"


def discovery_ack_key(provider: str) -> str:
    if provider not in _PROVIDERS:
        raise ValueError("unknown provider")
    return f"discovery_ack_{provider}"


class DurableAck(NamedTuple):
    """One consumer's durable position for one provider (spec §5.5)."""

    epoch: str
    sequence: int
    population: str
    store: "tuple[int, int]"
    schema: "tuple[int, int]"
    roots: str
    outstanding: "frozenset[str] | str"
    at: str
    #: The polled set (#789 fix4 R-ALIAS): sorted ``(path, observed)``
    #: pairs, ``observed`` the alias target's ``(size, mtime_ns, ino)``
    #: before its last read, ``None`` when it resolved to no regular file,
    #: or `DISCOVERY_POLLED_UNREAD`.
    polled: tuple = ()
    #: The outstanding paths that are per-file residuals (#789 fix8
    #: R-BARRIER), retargeted on a record or every
    #: `DISCOVERY_RESIDUAL_RETARGET_SECONDS`.
    residual: "frozenset[str]" = frozenset()


def polled_paths(ack) -> dict:
    """``{path: observed}`` of an ack's polled set (empty without an ack)."""
    return dict(getattr(ack, "polled", ()) or ())


def _polled_pairs(polled) -> tuple:
    return tuple(sorted((str(p), v) for p, v in dict(polled or {}).items()))


def _polled_json(polled) -> dict:
    out = {}
    for path, value in _polled_pairs(polled):
        out[path] = (value if value is None or value == DISCOVERY_POLLED_UNREAD
                     else [int(v) for v in value])
    return out


def _polled_from_json(raw) -> tuple:
    if raw is None:
        return ()
    if not isinstance(raw, dict):
        raise ValueError("polled")
    out = {}
    for path, value in raw.items():
        if value is None or value == DISCOVERY_POLLED_UNREAD:
            out[str(path)] = value
        else:
            size, mtime_ns, ino = value
            out[str(path)] = (int(size), int(mtime_ns), int(ino))
    return _polled_pairs(out)


def _meta_value(conn, key: str) -> "str | None":
    row = conn.execute(
        "SELECT value FROM main.cache_meta WHERE key=?", (key,)).fetchone()
    return None if row is None else row[0]


def _meta_put(conn, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO main.cache_meta(key, value) VALUES(?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))


def _is_busy(exc: BaseException) -> bool:
    """`_cctally_db._is_sqlite_busy_error`, imported lazily (#1195 6.7)."""
    import _cctally_db
    return _cctally_db._is_sqlite_busy_error(exc)


def rotate_population(conn, provider: str) -> str:
    """Rotate ``discovery_population_<provider>`` inside the caller's reset
    transaction (spec §5.5 "Invalidation"); returns the new token, or ``""``
    when the store never registered a population (nothing to invalidate).

    A token exists from the first plan that could acknowledge
    (`ensure_population`), so a reset after it always rotates, and a reset
    before it is already behind the position that plan captures. Writing no
    token on a store that never registered keeps resets on a CLI-only
    install byte-identical to today."""
    token = secrets.token_hex(16)
    try:
        cursor = conn.execute(
            "UPDATE main.cache_meta SET value=? WHERE key=?",
            (token, discovery_population_key(provider)))
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc):
            return ""      # a store older than cache_meta never registered
        raise
    return token if cursor.rowcount else ""


def ensure_population(conn, provider: str) -> str:
    """The provider's population token, minted (and committed) when absent.

    Called at plan start, before the position an acknowledgement will carry
    is captured, so any later reset rotates a token that already exists."""
    key = discovery_population_key(provider)
    value = _meta_value(conn, key)
    if value:
        return value
    if conn.in_transaction:
        raise sqlite3.OperationalError("ensure_population inside a transaction")
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(
            "INSERT OR IGNORE INTO main.cache_meta(key, value) VALUES(?, ?)",
            (key, secrets.token_hex(16)))
        value = _meta_value(conn, key)
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return str(value)


def _volume_uuid_of(path: str) -> "str | None":
    try:
        import _lib_fsevents as _fse
        return _fse.root_binding(path).volume_uuid
    except Exception:
        return None


def roots_digest(specs, provider: str) -> str:
    """The digest of ``provider``'s ordered root realpaths, roles and device
    UUIDs (spec §5.5, an ack's ``roots``)."""
    import hashlib
    entries = [[spec.role, os.path.realpath(os.fspath(spec.path)),
                _volume_uuid_of(spec.path)]
               for spec in specs if spec.provider == provider]
    payload = json.dumps(entries, separators=(",", ":"), sort_keys=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _outstanding_value(outstanding) -> "frozenset[str] | str":
    if outstanding == DISCOVERY_OUTSTANDING_FULL:
        return DISCOVERY_OUTSTANDING_FULL
    paths = frozenset(str(p) for p in (outstanding or ()))
    if len(paths) > DISCOVERY_OUTSTANDING_CAP:
        return DISCOVERY_OUTSTANDING_FULL
    return paths


def read_durable_ack(conn, provider: str, *,
                     propagate_busy: bool = False) -> "DurableAck | None":
    """The store's ack for ``provider``, or ``None`` when absent or not a
    well-formed ack (which then reads as no baseline).

    ``propagate_busy`` (#1195 6.7, the Claude accounting adapter's
    correctness reads): an exhausted busy wait raises instead of reading as
    absence. Diagnostic readers keep the default."""
    try:
        raw = _meta_value(conn, discovery_ack_key(provider))
    except sqlite3.Error as exc:
        if propagate_busy and _is_busy(exc):
            raise
        return None
    if not raw:
        return None
    try:
        value = json.loads(raw)
        store = value["store"]
        schema = value["schema"]
        outstanding = value["outstanding"]
        ack = DurableAck(
            epoch=str(value["epoch"]), sequence=int(value["sequence"]),
            population=str(value["population"]),
            store=(int(store[0]), int(store[1])),
            schema=(int(schema[0]), int(schema[1])),
            roots=str(value["roots"]),
            outstanding=(DISCOVERY_OUTSTANDING_FULL
                         if outstanding == DISCOVERY_OUTSTANDING_FULL
                         else frozenset(str(p) for p in outstanding)),
            at=str(value["at"]),
            polled=_polled_from_json(value.get("polled")),
            residual=frozenset(str(p) for p in (value.get("residual") or ())))
    except (ValueError, TypeError, KeyError, IndexError):
        return None
    if not ack.epoch or ack.sequence < 0:
        return None
    return ack


def _consumer_id(conn) -> str:
    value = _meta_value(conn, DISCOVERY_CONSUMER_ID_KEY)
    if value:
        return value
    value = secrets.token_hex(16)
    _meta_put(conn, DISCOVERY_CONSUMER_ID_KEY, value)
    return value


def _consumer_entry(ack: DurableAck, store: str, pub: int) -> dict:
    return {"store": store, "epoch": ack.epoch, "sequence": ack.sequence,
            "population": ack.population, "pub": pub, "at": ack.at}


#: An unchanged acknowledgement is rewritten at most this often, so its
#: published consumer entry stays inside the 30-day rotation deferral
#: (#789 CR3).
DISCOVERY_ACK_REFRESH_SECONDS = 24 * 3600


def _ack_unchanged(conn, provider: str, *, app_dir, epoch: str,
                   sequence: int, population: str, store, roots: str,
                   outstanding, orphans, polled=(),
                   residual=frozenset(),
                   propagate_busy: bool = False) -> bool:
    """Whether the stored ack already says exactly what a new one would:
    the same position, outstanding set, population, store, schema and
    roots, the same sidecar epoch, every orphan candidate already noted,
    and written less than `DISCOVERY_ACK_REFRESH_SECONDS` ago. An idle
    covered ``caught_up`` plan then writes nothing: no transaction, no
    ``pub`` bump and no discovery-file rewrite (#789 CR3). With
    ``propagate_busy`` (#1195 6.7) a classified busy raises."""
    try:
        stored = read_durable_ack(conn, provider,
                                  propagate_busy=propagate_busy)
        if stored is None:
            return False
        if (stored.epoch, stored.sequence, stored.population, stored.store,
                stored.roots) != (epoch, sequence, population,
                                  tuple(store), roots):
            return False
        if stored.outstanding != outstanding:
            return False
        if stored.residual != _residual_value(residual, outstanding):
            return False
        if stored.polled != _polled_pairs(polled):
            return False
        if stored.schema != _schema_identity(conn):
            return False
        if (_meta_value(conn, discovery_population_key(provider))
                != population or _database_identity(conn) != tuple(store)):
            return False
        at = _parse_at(stored.at)
        if at is None or time.time() - at >= DISCOVERY_ACK_REFRESH_SECONDS:
            return False
        ledger = read_ledger_state(app_dir)
        if ledger is None or ledger.epoch != epoch:
            return False
        for path in orphans or ():
            if conn.execute(
                    "SELECT 1 FROM main.discovery_orphan_candidates "
                    "WHERE path=?", (str(path),)).fetchone() is None:
                return False
    except (sqlite3.Error, OSError, ValueError, TypeError) as exc:
        if propagate_busy and _is_busy(exc):
            raise
        return False
    return True


def _residual_value(residual, outstanding) -> "frozenset[str]":
    """The residual an ack records: its paths still outstanding (none when
    the outstanding set is ``"full"``)."""
    if isinstance(outstanding, str):
        return frozenset()
    return frozenset(str(p) for p in (residual or ())) & frozenset(
        str(p) for p in outstanding)


def write_durable_ack(conn, provider: str, *, app_dir, cutoff,
                      captured_population: str, captured_store,
                      roots: str, outstanding, full_walk: bool,
                      store: str = "cache", orphans=(), polled=(),
                      residual=frozenset(), planned=None,
                      resolved=frozenset(),
                      propagate_busy: bool = False) -> bool:
    """Write one acknowledgement in its own ``BEGIN IMMEDIATE`` (spec §5.5).

    Inside it: the population token and store identity must still equal the
    values captured at plan start (a delayed writer never restores a
    position a reset invalidated); a covered ack never lowers the stored
    position in the same epoch; a full walk's ack requires the sidecar's
    epoch to equal its cutoff's and no stored ack higher in that epoch. The
    transaction increments ``discovery_publication_seq`` and inserts the
    accounting consumer's orphan candidates. After the commit the entry is
    published through `write_registry`; a failed publication is repaired by
    the next plan's republication. Returns whether the ack was written.

    ``planned`` (a covered completion, #789 fix9 R-BARRIER (e)) is the
    ``(outstanding, residual)`` of the ack its plan read. Every path the
    stored ack holds beyond it was recorded by another process meanwhile, at
    this sequence or below; unless this completion read it (``resolved``)
    it stays outstanding, and residual where it was, so a delayed writer
    never drops another process's unfinished work. Accounting and
    transcript acks share this path. ``propagate_busy`` (#1195 6.7) makes
    the unchanged check and the transactional re-read raise a classified
    busy instead of reading it as absence."""
    app_dir = pathlib.Path(app_dir)
    epoch, sequence = str(cutoff[0]), int(cutoff[1])
    if conn.in_transaction:
        return False
    if _ack_unchanged(conn, provider, app_dir=app_dir, epoch=epoch,
                      sequence=sequence, population=captured_population,
                      store=captured_store, roots=roots,
                      outstanding=_outstanding_value(outstanding),
                      orphans=orphans, polled=polled, residual=residual,
                      propagate_busy=propagate_busy):
        return True
    conn.execute("BEGIN IMMEDIATE")
    try:
        if (_meta_value(conn, discovery_population_key(provider))
                != captured_population
                or _database_identity(conn) != tuple(captured_store)):
            conn.rollback()
            return False
        stored = read_durable_ack(conn, provider,
                                  propagate_busy=propagate_busy)
        ledger = read_ledger_state(app_dir)
        if full_walk and (ledger is None or ledger.epoch != epoch):
            conn.rollback()
            return False
        if (stored is not None and stored.epoch == epoch
                and stored.sequence > sequence):
            conn.rollback()
            return False
        if not full_walk and (ledger is None or ledger.epoch != epoch):
            conn.rollback()
            return False
        value = _outstanding_value(outstanding)
        if (planned is not None and stored is not None
                and stored.epoch == epoch
                and value != DISCOVERY_OUTSTANDING_FULL):
            before = (frozenset() if isinstance(planned[0], str)
                      else frozenset(planned[0]))
            if isinstance(stored.outstanding, str):
                if planned[0] != stored.outstanding:
                    value = DISCOVERY_OUTSTANDING_FULL
            else:
                introduced = (stored.outstanding - before
                              - frozenset(str(p) for p in resolved))
                if introduced:
                    value = _outstanding_value(value | introduced)
                    residual = frozenset(residual) | (
                        (stored.residual - frozenset(planned[1]))
                        & introduced)
        import datetime as _dt
        at = _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        ack = DurableAck(epoch, sequence, captured_population,
                         tuple(captured_store), _schema_identity(conn), roots,
                         value, at, _polled_pairs(polled),
                         _residual_value(residual, value))
        body = {
            "epoch": ack.epoch, "sequence": ack.sequence,
            "population": ack.population, "store": list(ack.store),
            "schema": list(ack.schema), "roots": ack.roots,
            "outstanding": (value if value == DISCOVERY_OUTSTANDING_FULL
                            else sorted(value)),
            "at": ack.at}
        if ack.polled:
            # Only an install with symlinked sources carries the key.
            body["polled"] = _polled_json(ack.polled)
        if ack.residual:
            # Only an ack with per-file residuals carries the key (fix8).
            body["residual"] = sorted(ack.residual)
        _meta_put(conn, discovery_ack_key(provider), json.dumps(
            body, separators=(",", ":"), sort_keys=True))
        cid = _consumer_id(conn)
        pub = int(_meta_value(conn, DISCOVERY_PUBLICATION_SEQ_KEY) or 0) + 1
        _meta_put(conn, DISCOVERY_PUBLICATION_SEQ_KEY, str(pub))
        if orphans:
            conn.executemany(
                "INSERT OR IGNORE INTO main.discovery_orphan_candidates"
                "(path, noted_at) VALUES(?, ?)",
                [(str(p), at) for p in sorted(orphans)])
        conn.commit()
    except BaseException:
        if conn.in_transaction:
            conn.rollback()
        raise
    try:
        write_registry(app_dir, consumer=(f"{cid}:{provider}",
                                          _consumer_entry(ack, store, pub)))
    except (OSError, ValueError):
        pass
    return True


def republish_ack(conn, provider: str, *, app_dir, store: str) -> bool:
    """Republish the store's entry when the published one is missing, has a
    lower ``pub`` or belongs to another epoch (spec §5.5 "Commit"). Returns
    whether a publication was attempted."""
    ack = read_durable_ack(conn, provider)
    if ack is None:
        return False
    try:
        cid = _meta_value(conn, DISCOVERY_CONSUMER_ID_KEY)
        pub = int(_meta_value(conn, DISCOVERY_PUBLICATION_SEQ_KEY) or 0)
    except (sqlite3.Error, ValueError):
        return False
    if not cid or pub <= 0:
        return False
    app_dir = pathlib.Path(app_dir)
    ledger = read_ledger_state(app_dir)
    entry = read_discovery_state(app_dir, ledger).consumers.get(
        f"{cid}:{provider}")
    if (isinstance(entry, dict) and isinstance(entry.get("pub"), int)
            and entry["pub"] >= pub and entry.get("epoch") in (
                ack.epoch, None if ledger is None else ledger.epoch)):
        return False
    try:
        write_registry(app_dir, consumer=(f"{cid}:{provider}",
                                          _consumer_entry(ack, store, pub)))
    except (OSError, ValueError):
        return False
    return True


@dataclass(frozen=True)
class DiscoveryContext:
    """What a plan's completion acknowledges with (spec §5.5), captured at
    plan start: the position (``cutoff``: the slice end for a covered plan,
    the pre-walk journal tail for a full one), the population token and
    store identity the ack transaction re-checks, the roots digest, the
    previous outstanding set and the targets, and the orphan candidates the
    plan found."""

    covered: bool
    cutoff: "tuple[str, int] | None"
    population: str
    store: "tuple[int, int]"
    roots: str
    outstanding: "frozenset[str]"
    orphans: "frozenset[str]" = frozenset()
    generation: "int | None" = None
    #: The polled set this plan observed (`DurableAck.polled` pairs), which
    #: a covered ack records (#789 fix4 R-ALIAS).
    polled: tuple = ()
    #: The previous outstanding paths that are per-file residuals, in the
    #: plan's spelling (#789 fix8 R-BARRIER).
    residual: "frozenset[str]" = frozenset()
    #: ``(outstanding, residual)`` of the stored ack a covered plan
    #: descended from, as stored, so its completion keeps what another
    #: process recorded since (#789 fix9 R-BARRIER (e)).
    planned: "tuple | None" = None


def _respell(path: str, spellings) -> str:
    """``path`` with a canonical (realpath) root prefix replaced by the
    walk's spelling of that root, component-wise; unchanged otherwise."""
    for canonical, spelled in spellings:
        prefix = canonical.rstrip(os.sep) + os.sep
        if path.startswith(prefix) and canonical != spelled:
            return spelled.rstrip(os.sep) + os.sep + path[len(prefix):]
    return path


def _qualifies(provider: str, path: str, specs, spellings) -> bool:
    """The shared source predicate over the provider's roots, as spelled by
    the producer (realpaths) or by the walk."""
    canonical = path
    for spelled_root, real_root in ((s, c) for c, s in spellings):
        prefix = spelled_root.rstrip(os.sep) + os.sep
        if path.startswith(prefix):
            canonical = real_root.rstrip(os.sep) + os.sep + path[len(prefix):]
            break
    try:
        import _lib_source_predicate as _sp
    except ImportError:  # pragma: no cover - shipped together
        return False
    return any(spec.provider == provider
               and (_sp.source_qualifies(spec, canonical)
                    or _sp.source_qualifies(spec, path))
               for spec in specs)


def _codex_exists_anywhere(logical: str, roots) -> bool:
    try:
        selected = _rc.select_container(
            pathlib.Path(logical),
            archive_dir=_archive_dir_for(pathlib.Path(logical), roots))
    except OSError:
        return False
    if selected is not None:
        return True
    archive = _archive_dir_for(pathlib.Path(logical), roots)
    for _kind, _location, candidate in _rc.container_candidates(
            pathlib.Path(logical), archive_dir=archive):
        if os.path.lexists(candidate):
            return True
    return False


def live_coverage(app_dir, specs, *, wall=time.time):
    """A holder's or observer's coverage from the discovery file (spec
    §5.4): ``live``, a heartbeat within 120 s, every caller root recorded
    with the same path, role and device UUID, and the provider not listed
    incomplete. A root on a volume with no FSEvents history is never covered
    (``no_history``). Returns a `Coverage` whose ``generation`` the caller
    re-checks after planning. A provider coverage never proves (Codex,
    #789 fix12) is reported ``incomplete:held_open_writers``."""
    import _lib_discovery_producer as dp
    import _lib_fsevents as _fse
    providers = sorted({spec.provider for spec in specs})
    if not _fse.available():
        return dp.Coverage(frozenset(), {}, {p: "mechanism_unavailable"
                                             for p in providers}, None)
    held = {p: HELD_OPEN_REASON for p in providers if not discovery_covers(p)}
    specs = [spec for spec in specs if discovery_covers(spec.provider)]
    providers = [p for p in providers if discovery_covers(p)]
    coverage = dp._read_coverage(app_dir)
    generation = coverage.get("generation")
    beat = dp._parse_iso(coverage.get("heartbeat_at"))
    if (coverage.get("state") != "live" or beat is None
            or wall() - beat > dp.HEARTBEAT_FRESH_S):
        return dp.Coverage(frozenset(), {}, {**held, **{
            p: "holder_stale" for p in providers}}, generation)
    reasons: "dict[str, str]" = dict(held)
    for entry in _incomplete_entries(coverage.get("incomplete")):
        reasons.setdefault(entry["provider"], f"incomplete:{entry['reason']}")
    recorded = dp._recorded_roots(coverage)
    for spec in specs:
        try:
            binding = _fse.root_binding(spec.path)
        except OSError:
            reasons.setdefault(spec.provider, "uncovered_root")
            continue
        if binding.history_uuid is None:
            # A volume with no FSEvents history is never covered (#789
            # P-NH), whatever an older holder recorded for it.
            reasons.setdefault(spec.provider, "no_history")
            continue
        entry = recorded.get(dp.root_key(spec))
        if entry is None:
            reasons.setdefault(spec.provider, "uncovered_root")
            continue
        if entry.get("device_uuid") != binding.history_uuid:
            reasons.setdefault(spec.provider, "uncovered_root")
    return dp.Coverage(frozenset(p for p in providers if p not in reasons),
                       {}, reasons, generation)


def coverage_proven(owner, provider: str, conn, *, coverage, ack,
                    specs, propagate_busy: bool = False) -> "tuple[bool, str]":
    """Conditions (a)–(e) of spec §5.5 for one plan. The reason names the
    first failed condition; ``unseeded`` (and the ledger reasons) mean a
    baseline exists but no longer describes the store, which plans full."""
    try:
        import _lib_fsevents as _fse
        available = _fse.available()
    except Exception:
        available = False
    if not available:
        return False, "mechanism_unavailable"
    if not discovery_covers(provider):
        return False, HELD_OPEN_REASON
    if coverage is None or provider not in coverage.proven:
        reason = ("uncovered_root" if coverage is None else
                  coverage.unproven_reasons.get(provider, "uncovered_root"))
        return False, reason
    if ack is None:
        return False, "no_baseline"
    app_dir = pathlib.Path(owner.app_dir)
    try:
        if (_meta_value(conn, discovery_population_key(provider))
                != ack.population
                or _database_identity(conn) != ack.store
                or _schema_identity(conn) != ack.schema
                or roots_digest(specs, provider) != ack.roots):
            return False, "unseeded"
    except (OSError, sqlite3.Error) as exc:
        # #1195 6.7: a busy store is not a baseline that stopped matching.
        if propagate_busy and _is_busy(exc):
            raise
        return False, "unseeded"
    ledger = read_ledger_state(app_dir)
    if ledger is None:
        return False, "ledger_epoch_changed"
    position = (ack.epoch, ack.sequence)
    discovery = read_discovery_state(app_dir, ledger)
    if discovery.previous is not None and position == discovery.previous:
        position = (ledger.epoch, 0)
    if position[0] != ledger.epoch:
        return False, "ledger_epoch_changed"
    if position[1] > ledger.sequence:
        return False, "ledger_cursor_beyond_tail"
    if owner.CONSUMER == "accounting":
        if _pending_identity(conn):
            return False, "maintenance_pending"
        if not _provider_complete(conn, provider):
            return False, "incomplete_store"
    elif _conversation_pending_identity(conn):
        return False, "maintenance_pending"
    if ack.outstanding == DISCOVERY_OUTSTANDING_FULL:
        return False, "outstanding_full"
    status = check_journal(app_dir, ledger).status
    if status == "tail_missing":
        return False, "ledger_tail_missing"
    if status == "damaged":
        return False, "ledger_damaged"
    return True, ""


#: Reasons of `coverage_proven` that plan full rather than fall back: the
#: baseline exists but no longer describes the store or the journal.
_BASELINE_LOST = frozenset({
    "unseeded", "ledger_epoch_changed", "ledger_cursor_beyond_tail",
    "ledger_tail_missing", "ledger_damaged", "outstanding_full"})


def _escalation(owner) -> dict:
    state = getattr(owner, "_discovery_escalation", None)
    if state is None:
        state = {}
        owner._discovery_escalation = state
    return state


def _residual_attempts(owner) -> dict:
    """Per provider, the `_discovery_clock` time this process last read every
    residual path (a full walk, or a covered plan that retargeted them)."""
    state = getattr(owner, "_discovery_residual_at", None)
    if state is None:
        state = {}
        owner._discovery_residual_at = state
    return state


def _residual_due(owner, provider: str) -> bool:
    last = _residual_attempts(owner).get(provider)
    return (last is None or _discovery_clock() - last
            >= DISCOVERY_RESIDUAL_RETARGET_SECONDS)


def _is_link(path: str) -> bool:
    try:
        return os.path.islink(path)
    except (OSError, ValueError):
        return False


def _sp_alias_target_stat(provider: str, path: str):
    import _lib_source_predicate as _sp
    return _sp.alias_target_stat(provider, path)


def _poll_aliases(provider: str, polled: dict, candidates: list) -> dict:
    """Stat each polled alias's target (one counted source stat each,
    #789 fix4 R-ALIAS) and return what this plan observed. A changed target
    joins ``candidates`` (origin ``polled``); so does an alias that is gone
    (it becomes an orphan candidate, as its removal record would). An entry
    that is no longer a symlink leaves the set: its writes are root events
    now. Claude's only (#789 fix12): a Codex alias is canonical Codex
    discovery's, and Codex never plans covered."""
    observed: dict = {}
    for path, recorded in polled.items():
        if not _is_link(path):
            if not os.path.lexists(path):
                candidates.append((path, "polled"))
            continue
        now = _sp_alias_target_stat(provider, path)
        observed[path] = now
        if now != recorded:
            candidates.append((path, "polled"))
    return observed


def plan_covered(owner, provider: str, conn, *, coverage, ack, roots=(),
                 specs=(), spellings=()) -> FrontierPlan:
    """The covered slice table of spec §5.5, for an ack `coverage_proven`
    accepted (a Claude ack: Codex is never covered, #789 fix12). Full on a
    rescan; otherwise targeted over the qualified union of the slice's
    change and ticket paths, ``coverage.extra_targets``, the ack's
    outstanding paths and the polled aliases whose target changed, with
    removed paths dropped before the validators (orphan candidates);
    ``caught_up`` when the union is empty."""
    app_dir = pathlib.Path(owner.app_dir)
    result = read_slice(app_dir, (ack.epoch, ack.sequence))
    store = (ack.store[0], ack.store[1])
    base = DiscoveryContext(True, None, ack.population, store, ack.roots,
                            frozenset() if isinstance(ack.outstanding, str)
                            else ack.outstanding,
                            generation=getattr(coverage, "generation", None),
                            planned=(ack.outstanding,
                                     frozenset(ack.residual)))
    if result.reason is not None:
        return FrontierPlan(provider, "full", reason=result.reason,
                            discovery=base)
    tail = result.ack[1] if not result.records else int(
        result.records[-1].get("seq", result.ack[1]))
    cutoff = (result.ack[0], tail)
    escalation = _escalation(owner).get(provider) or {}
    forced = escalation.get("force")
    if forced:
        return FrontierPlan(provider, "full", reason=forced,
                            ledger_epoch=cutoff[0], ledger_sequence=tail,
                            discovery=replace(base, cutoff=cutoff))
    #: #789 fix8 R-BARRIER: the outstanding paths that are per-file
    #: residuals join the targets only when this plan is due to retry them
    #: (a record naming one targets it through the record).
    residual = (frozenset() if isinstance(ack.outstanding, str)
                else frozenset(ack.residual) & ack.outstanding)
    retarget = bool(residual) and _residual_due(owner, provider)
    if retarget:
        _residual_attempts(owner)[provider] = _discovery_clock()
    #: ``(path, origin)``: a slice record, a catch-up or hook target, an
    #: outstanding path, or a polled alias whose target changed.
    candidates: "list[tuple[str, str]]" = []
    for record in result.records:
        if record.get("provider") != provider:
            continue
        if record.get("kind") == "rescan":
            if (owner.CONSUMER != "accounting" and accounting_only_record(
                    provider, "rescan", record.get("reason"))):
                # #1195 6.3: the accounting consumer's record; the
                # conversation consumer keeps evaluating its slice.
                continue
            return FrontierPlan(
                provider, "full",
                reason=f"discovery_rescan:{record.get('reason') or 'other'}",
                ledger_epoch=cutoff[0], ledger_sequence=tail,
                discovery=replace(base, cutoff=cutoff))
        path = record.get("path")
        if isinstance(path, str) and path:
            candidates.append((path, "record"))
    candidates.extend(
        (path, "extra") for path in (getattr(coverage, "extra_targets", None)
                                     or {}).get(provider, ()))
    candidates.extend((path, "outstanding") for path in base.outstanding
                      if retarget or path not in residual)
    observed = _poll_aliases(provider, polled_paths(ack), candidates)
    targets: "set[str]" = set()
    orphans: "set[str]" = set()
    for raw, _origin in candidates:
        if not os.path.isabs(raw) or not _qualifies(provider, raw, specs,
                                                    spellings):
            continue
        path = _respell(raw, spellings)
        if _is_link(path) and path not in observed:
            # An alias a record or an outstanding path names joins the
            # polled set with its target as observed now, before the read.
            target = _sp_alias_target_stat(provider, path)
            if target is not None:
                observed[path] = target
        if not os.path.lexists(path):
            orphans.add(path)
            continue
        targets.add(path)
    # The previous outstanding set in the spelling the plan targets, so a
    # completed target clears it, and without the paths that no longer
    # exist (a removed path is handed to the orphan candidates instead and
    # can never be read again): either would otherwise stay outstanding
    # forever (#789 CR10).
    previous: "set[str]" = set()
    previous_residual: "set[str]" = set()
    for raw in base.outstanding:
        spelled = raw
        if os.path.isabs(raw) and _qualifies(provider, raw, specs, spellings):
            spelled = _respell(raw, spellings)
        previous.add(spelled)
        if raw in residual:
            previous_residual.add(spelled)
    context = replace(base, cutoff=cutoff, orphans=frozenset(orphans),
                      outstanding=frozenset(previous - orphans),
                      polled=_polled_pairs(observed),
                      residual=frozenset(previous_residual - orphans))
    if owner.CONSUMER == "accounting":
        if any(_target_has_cursor_gap(conn, provider, path, roots=roots)
               for path in targets):
            return FrontierPlan(provider, "full", reason="cursor_gap",
                                ledger_epoch=cutoff[0], ledger_sequence=tail,
                                discovery=context)
    else:
        risks = {_conversation_target_risk(conn, provider, path, roots=roots,
                                           resolver=True)
                 for path in targets}
        for reason in ("source_replaced", "cursor_gap"):
            if reason in risks:
                return FrontierPlan(provider, "full", reason=reason,
                                    ledger_epoch=cutoff[0],
                                    ledger_sequence=tail, discovery=context)
    if not targets:
        return FrontierPlan(provider, "caught_up", ledger_epoch=cutoff[0],
                            ledger_sequence=tail, discovery=context)
    return FrontierPlan(provider, "targeted", paths=frozenset(targets),
                        ledger_epoch=cutoff[0], ledger_sequence=tail,
                        discovery=context)


def plan_discovery(owner, provider: str, conn, *, coverage, specs, roots=(),
                   spellings=(), fallback=None, recheck_generation=None,
                   propagate_busy: bool = False):
    """One plan for a discovery consumer (spec §5.5): covered when
    `coverage_proven` holds, ``full`` (``unseeded`` or a ledger reason) when
    a baseline exists but no longer describes the store, otherwise the
    fallback plan ``fallback()`` returns, with the §5.2 consistency check
    and the ack's outstanding paths applied. Every plan carries the
    `DiscoveryContext` its completion acknowledges with (the population
    token is minted here when absent, before any position is captured).

    A provider coverage never proves (Codex, #789 fix12) gets the fallback
    plan unchanged: no population token, no discovery context, and no stored
    discovery ack (an older binary's) merged into it. Its callers do not
    reach this adapter (`_cctally_cache._discovery_engaged` is False for
    it), so this is only the adapter's own guarantee."""
    if not discovery_covers(provider):
        return (fallback() if fallback is not None
                else FrontierPlan(provider, "full", reason="unseeded"))
    app_dir = pathlib.Path(owner.app_dir)
    store_name = _DISCOVERY_STORE_OF.get(owner.CONSUMER, "cache")
    population = ensure_population(conn, provider)
    republish_ack(conn, provider, app_dir=app_dir, store=store_name)
    ack = read_durable_ack(conn, provider, propagate_busy=propagate_busy)
    proven, reason = coverage_proven(owner, provider, conn,
                                     coverage=coverage, ack=ack, specs=specs,
                                     propagate_busy=propagate_busy)
    hold = _debt_hold_plan(owner, provider, conn)
    if hold is not None and owner.CONSUMER == "accounting":
        return hold
    try:
        store = _database_identity(conn)
    except OSError:
        store = (0, 0)
    digest = roots_digest(specs, provider)
    if proven:
        plan = plan_covered(owner, provider, conn, coverage=coverage, ack=ack,
                            roots=roots, specs=specs, spellings=spellings)
        if recheck_generation is not None and (
                recheck_generation() != getattr(coverage, "generation", None)):
            proven, reason = False, "generation_changed"
        else:
            return plan
    full_context = DiscoveryContext(False, None, population, store, digest,
                                    frozenset())
    if reason in _BASELINE_LOST:
        return FrontierPlan(provider, "full", reason=reason,
                            discovery=full_context)
    plan = (fallback() if fallback is not None
            else FrontierPlan(provider, "full", reason="unseeded"))
    ledger = read_ledger_state(app_dir)
    if ledger is not None and plan.mode != "full":
        status = check_journal(app_dir, ledger).status
        if status in ("tail_missing", "damaged"):
            plan = FrontierPlan(provider, "full", reason=(
                "ledger_tail_missing" if status == "tail_missing"
                else "ledger_damaged"))
    previous = frozenset()
    if ack is not None and ack.population == population:
        if ack.outstanding == DISCOVERY_OUTSTANDING_FULL:
            plan = FrontierPlan(provider, "full", reason="outstanding_full")
        else:
            previous = ack.outstanding
            present = frozenset(p for p in previous if os.path.lexists(p))
            if plan.mode in ("targeted", "caught_up") and present:
                plan = replace(plan, mode="targeted",
                               paths=plan.paths | present)
    return replace(plan, discovery=replace(full_context, outstanding=previous))


def _polled_after(polled, outstanding, residual=frozenset()) -> dict:
    """The polled set an ack records: an alias whose read stopped short is
    `DISCOVERY_POLLED_UNREAD`, so the next plan targets it again. A residual
    alias (#789 fix9 R-BARRIER (h)) keeps its observed target instead: the
    residual cadence retargets it, and only a changed target joins a plan
    sooner."""
    out = dict(polled or {})
    pending = frozenset() if isinstance(outstanding, str) else outstanding
    for path in pending:
        if path in out and path not in residual:
            out[path] = DISCOVERY_POLLED_UNREAD
    return out


def complete_discovery(owner, provider: str, conn, plan, *, certifiable: bool,
                       complete: bool, outstanding_paths=frozenset(),
                       orphans=(), truncated: bool = False,
                       clock=time.monotonic, polled=None,
                       residual_paths=frozenset(),
                       propagate_busy: bool = False) -> bool:
    """Completion before acknowledgement (spec §5.5) for one plan's result.

    A certified covered targeted or caught-up result acknowledges the slice
    end with the outstanding set the result leaves; a certified complete
    full walk acknowledges the cutoff captured before it (``plan.discovery
    .cutoff``, set by the caller from `capture_cutoff`). An uncertifiable
    covered targeted result arms the escalation: a shrink forces the next
    plan full at once (``source_truncated``), anything else after 120 s
    (``targeted_uncertified``). Codex is never covered (#789 fix12), so no
    completion of a Codex plan writes an ack or arms an escalation.
    Returns whether an ack was written. A covered ack keeps the outstanding
    paths another process recorded after this plan read the stored ack
    (`write_durable_ack` ``planned``).

    The ack records the polled set (#789 fix4 R-ALIAS): a covered plan's
    observed set, or ``polled`` (a full walk's ``WalkReport.aliases``). A
    covered set grown past `DISCOVERY_POLLED_CAP` stores the outstanding
    set as ``full``, so the next plan walks and lists the provider
    incomplete.

    ``residual_paths`` (#789 fix8 R-BARRIER) are the result's per-file
    residuals: they join the outstanding set and are recorded as the ack's
    residual, which a covered plan retargets on a record or on its cadence.
    A full walk counts as this process's latest attempt at every residual."""
    context = getattr(plan, "discovery", None)
    if (context is None or context.cutoff is None
            or not discovery_covers(provider)):
        return False
    state = _escalation(owner)
    if plan.mode in ("targeted", "caught_up") and context.covered:
        if not certifiable:
            entry = state.setdefault(provider, {})
            if truncated:
                entry["force"] = "source_truncated"
            else:
                since = entry.setdefault("since", clock())
                if clock() - since >= DISCOVERY_TARGETED_UNCERTIFIED_SECONDS:
                    entry["force"] = "targeted_uncertified"
            return False
        state.pop(provider, None)
        planned = plan.paths
        remaining = (context.outstanding - planned) | frozenset(
            outstanding_paths) | frozenset(residual_paths)
        residual = (context.residual - planned) | frozenset(residual_paths)
        observed = _polled_after(dict(context.polled), remaining, residual)
        if len(observed) > DISCOVERY_POLLED_CAP:
            remaining = DISCOVERY_OUTSTANDING_FULL
        return write_durable_ack(
            conn, provider, app_dir=owner.app_dir, cutoff=context.cutoff,
            captured_population=context.population,
            captured_store=context.store, roots=context.roots,
            outstanding=remaining, full_walk=False, polled=observed,
            residual=residual, planned=context.planned, resolved=planned,
            propagate_busy=propagate_busy,
            store=_DISCOVERY_STORE_OF.get(owner.CONSUMER, "cache"),
            orphans=(context.orphans | frozenset(orphans)
                     if owner.CONSUMER == "accounting"
                     and provider == "claude" else ()))
    if plan.mode != "full":
        return False
    if not (certifiable and complete):
        return False
    state.pop(provider, None)
    outstanding = frozenset(outstanding_paths) | frozenset(residual_paths)
    _residual_attempts(owner)[provider] = _discovery_clock()
    return write_durable_ack(
        conn, provider, app_dir=owner.app_dir, cutoff=context.cutoff,
        captured_population=context.population,
        captured_store=context.store, roots=context.roots,
        outstanding=outstanding, full_walk=True,
        polled=_polled_after(polled, outstanding, frozenset(residual_paths)),
        residual=frozenset(residual_paths), propagate_busy=propagate_busy,
        store=_DISCOVERY_STORE_OF.get(owner.CONSUMER, "cache"),
        orphans=(frozenset(orphans) if owner.CONSUMER == "accounting"
                 and provider == "claude" else ()))
