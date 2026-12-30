"""The shared, durable derivation-completion step (#825/#832 fix round A,
Codex fix-round-1 Q1/Q2).

A stats rebuild is apply-only: it replays journaled decisions and never
derives a raw observation. Whenever an admitted current input reached the
journal without a current binary deriving it, an apply-only rebuild consumes
it without materializing it — permanently, because no decision exists for any
later rebuild to replay. Three ways in:

* the epoch transition: the tick whose ingest found another epoch appended its
  reading and deferred (spec C3/F1);
* a previous-release process whose ingest, at its own epoch, derived current
  readings UNSTAMPED: admission excludes those decisions (review P1-1);
* the corrupt-index heal and any interrupted recovery, whose rebuild consumed
  a reading a deferred ingest never reached.

`complete_and_rebuild` runs before every production rebuild of the live index
(the caller holds stats maintenance EXCLUSIVE and `journal.ingest.lock`, so no
current decision can be appended concurrently). It

1. starts from a PROVEN complete predecessor state — the derivation frontier
   of a trusted current index (`journal_derivation_frontier`) — or, absent that
   proof, from the ORIGIN of the retained journal, bootstrap facts included
   (fix round E, spec 4.7 revision 1, Codex fix-round-2 Q1): the cutover is no
   proof, because an admitted decision for a pre-cutover input lands after
   it. The replaced index's applied cursor
   is never proof: an old process advances it past inputs it derived
   unstamped, and a rebuild advances it past inputs it never derived. The
   frontier counts consumed inputs; the cycle that consumed them journaled
   its decisions beyond it, through the proof's output end, so the
   predecessor is the rebuild through the frontier PLUS those owed decisions
   (fix round C, P1-1) — without them a window input is derived against a
   state uninterrupted ingest never had;
2. builds a scratch index at that point and replays the admitted inputs of the
   window in journal order through the ONE shared scratch derivation
   (`_cctally_rederive.replay_scratch_records`: the live pipeline hooks,
   harvest included), evaluating the outcome quarantine at each input's
   original position, while a `_cctally_journal.ScratchRetention` keeps the
   projection on the retained decisions (historical facts, corrections,
   reviewed holds and tombstones), never on fresh candidates in their place;
3. finds the GAP inputs (an input with a derived decision no admitted
   decision answers; an input a previous release decided is history, never a
   gap), replays the window without them as the reference, and once more
   with them, holding a fresh candidate only where it differs from the
   reference, so that the difference between the two is exactly the gap's
   causal effect and its descendants — never an unrelated repricing of
   decisions already made;
4. journals that difference by the binding append policy: no physical event
   under the id → an ordinary current-stamped revision-0 `evt`; an admitted
   identical decision → nothing; only an excluded legacy decision, or an
   admitted decision the gap changes → one completed correction batch whose
   action is above every retained revision of the id; an admitted decision the
   gap removes → a tombstone in that batch. Closed five-hour money stays
   frozen (#1040): for every block the gap touches that holds a closed close,
   `_lib_rederive.plan_completion_five_hour` decides the close and milestone
   records instead. A close keeps its recorded money group unless the gap
   changes the block's entry population (or a recorded missing card is
   corrected), and such a change lands only paired with its milestones in the
   same batch; every candidate is checked against the #884 milestone lineage,
   and none that makes a milestone's decision worse than the gap's required
   additions alone is appended;
5. rebuilds the live index over the result. The consumed-input frontier stays
   distinct from output positions: inputs another process appended between
   the window and the appended outputs are completed in a further round, and
   an index published with inputs still unproven records the frontier where
   proof stops, so the next completion picks them up. The published proof's
   output end is the journal end, sound only because nothing between the two
   derives from a later input (`_certify`); when that cannot be shown, the
   proof completion started from stands.

6. owes ONE post-unlock ingest when the published prefix stops before an
   admitted derivable input (fix round J4, Codex cycle 5 P1-1). The
   recorder that appended such an input waited a bounded time for the
   locks this step holds and may have exited, and a statusline wake finds
   no intake for it, so nothing else is bound to derive it. A durable
   obligation file of its own (`residual_dir`, named by a nonce) records
   the obligation before the locks are released; every publisher's
   completion wake then dispatches the statusline continuation worker,
   which reads every obligation and runs exactly one bounded authoritative
   ingest (`run_owed_residual_derivation`) holding no accounting or
   selected-state lock. Each obligation names the journal end it was
   written at, and the attempt discharges it only when the cursor its
   ingest left applied covers that residual — or nothing derivable remains
   before it (fix round K5, Codex cycle 6 P1-1) — by removing exactly that
   file, so a completion that records its obligation meanwhile (another
   file) is never discharged by an attempt that predates it (fix round K6,
   Codex cycle 6 verification P1-1). A returned lock-contention stop (a
   busy maintenance, ingest or cache writer lock) keeps the obligation and
   hands the lock that refused it to the statusline's one-shot release
   waiter, whose wake runs the next attempt; any other failure keeps it
   too, recording the failure and a backoff in it, so the continuation
   never retries because of its own failure and a persistently failing
   ingest costs one attempt per backoff interval. A worker killed inside
   the ingest leaves the obligation for the next activating event (review
   cycle 6).

Maintenance never replays a notification: the scratch replay has no alert
configuration and the live index is only ever folded, never derived. A retry
recomputes the same plan from journal truth, reuses an interrupted batch's
`at`, and so re-emits byte-identical lines; a completed batch makes the gap
disappear, so a further run appends nothing.
"""
from __future__ import annotations

import contextlib
import copy
import dataclasses
import datetime as dt
import errno
import hashlib
import json
import os
import pathlib
import shutil
import sqlite3
import tempfile
import uuid

import _cctally_core
import _cctally_journal as _journal
import _lib_account_protocol
import _lib_accounts
import _lib_journal
import _lib_journal_router
import _lib_rebuild_progress
import _lib_record
import _lib_rederive

#: The correction-batch family this step (and the live collision check)
#: journals under.
FAMILY = _journal.DERIVATION_COMPLETION_FAMILY

#: Completion rounds per rebuild. A round only repeats when another process
#: appended a derivable input while the previous round was appending its own
#: outputs; past this bound the index is published with the frontier where
#: proof stops and the next completion continues from there.
MAX_ROUNDS = 3

#: Op kinds the pipeline derives decisions from (manual credits, cost syncs
#: and reviewed weekly decisions). Account-registry ops only fold, which an
#: apply-only rebuild already does, so they alone never open a window.
_DERIVING_OP_KINDS = frozenset({
    "weekly_credit_floor",
    "sync_week",
    "claude_weekly_observation_decision",
    _lib_account_protocol.WEEKLY_OBSERVATION_DECISION_V2_KIND,
})


def _order(coordinate) -> tuple:
    return _journal.journal_coordinate_key(coordinate)


def _iso_now() -> str:
    return (dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
            .isoformat().replace("+00:00", "Z"))


def is_deriving_input(record) -> bool:
    """Whether the live pipeline derives decisions from ``record``."""
    if not isinstance(record, dict):
        return False
    if record.get("t") == "obs":
        import _cctally_rederive
        return _cctally_rederive._is_rederivable_raw(record)
    if record.get("t") == "op":
        return (record.get("payload") or {}).get("kind") in _DERIVING_OP_KINDS
    return False


def window_has_derivable_inputs(lo, hi, boundary) -> bool:
    """Whether the journal holds an admitted deriving input after ``lo`` and
    at or before ``hi`` (both line-boundary coordinates)."""
    if lo is None or hi is None or _order(hi) <= _order(lo):
        return False
    for segment, offset, raw in _journal.iter_range(lo, hi):
        record = _lib_journal.decode_line(raw)
        if (record is not None and is_deriving_input(record)
                and _journal._is_admitted(record, segment, offset, boundary)):
            return True
    return False


# --------------------------------------------------------------------------
# entry point
# --------------------------------------------------------------------------

def complete_and_rebuild(*, context, high_water=None, update_quota_cache=True,
                         before_swap=None, newer_prices=None):
    """Complete derivation through the rebuild's prefix, then rebuild the
    live index over it (see the module docstring). Returns the final
    rebuild's `RebuildResult`. ``newer_prices`` (#1185, a
    `_cctally_five_hour.NewerPrices`) are the open blocks the live rebuild
    keeps; the scratch indexes keep them too, so no decision completed here
    prices one again."""
    import _cctally_retention

    dest = pathlib.Path(_cctally_core.DB_PATH)
    boundary = _journal._whole_prefix_admission_boundary()
    # #946 (spec 4.7 revision 2): the SAFE endpoint of the prefix, so the
    # proof this step publishes never names a torn suffix as consumed.
    target = (_journal._safe_pinned_high_water(high_water)
              if high_water is not None
              else _journal.journal_safe_high_water())
    # An upgrade or another live owner can discover a lost predecessor
    # before ingest. Preserve its trigger while enforcing the same replay.
    recovery = bool(_journal._TAIL_RECOVERY.get())
    if boundary is None or target is None:
        if recovery:
            raise _journal.JournalError("no complete journal source for tail recovery")
        # No account-bound cutover yet: nothing is fenced and there is no
        # baseline to replay from, so the rebuild stays apply-only and
        # carries whatever frontier the replaced index proves.
        with _cctally_retention.retention_shared(label="stats rebuild"):
            return _journal._rebuild_stats_index_locked(
                context=context, high_water=high_water,
                update_quota_cache=update_quota_cache,
                before_swap=before_swap, newer_prices=newer_prices)
    # The old index may still name valid lines, including a stranded,
    # earlier frontier. Only the journal origin is safe after a retreat.
    trusted = None if recovery else _journal.read_trusted_derivation_state(dest)
    baseline = (boundary.segment, boundary.end_offset)
    if trusted is not None and _order(trusted.frontier) < _order(baseline):
        trusted = None
    frontier, target = _complete(
        context, trusted, target, boundary, newer_prices)
    with _cctally_retention.retention_shared(label="stats rebuild"):
        result = _journal._rebuild_stats_index_locked(
            context=context, high_water=target,
            update_quota_cache=update_quota_cache, before_swap=before_swap,
            derivation_frontier=frontier,
            whole_prefix=high_water is None, newer_prices=newer_prices)
    # Step 6 (fix round J4): read the journal end AFTER the publication, so
    # an input appended while the final rebuild ran is owed too. Still under
    # the caller's locks, so no ingest can consume it in between.
    end = _journal.journal_safe_high_water()
    if window_has_derivable_inputs(target, end, boundary):
        try:
            owe_residual_derivation(target, residual_through=end)
        except ResidualObligationNotDurable as exc:
            # Fix round K11 (K9K10-R7): the index IS published. The caller
            # still posts the publication wake once its locks are released,
            # and reports the obligation failure rather than a failed
            # rebuild; ``result`` is the published index.
            exc.result = result
            raise
    return result


def post_publication_wake() -> None:
    """#825/#832 spec 4.3 revision 2: the completion wake a live index
    publication posts once its locks are released. Fix round K11
    (K9K10-R7): a completion whose residual obligation could not be made
    durable has still published, so it posts this wake before reporting
    that failure. Never raises, never waits for the work. File-only unless
    every retained head waits: then the event compares their dependency
    tokens without waiting (fix round K13, 825-832-CD7-V02), which a
    publishing process may read.

    Fix round K12 (K11R-11): the one helper every live publication uses.
    It also swallows `StatsRebuildDeferred`, a `BaseException` a wake's own
    reservation can meet, which no publication may surface."""
    import _cctally_db
    try:
        import _cctally_statusline
        _cctally_statusline.post_wake("index-publication")
    except (Exception, _cctally_db.StatsRebuildDeferred):  # noqa: BLE001
        pass


# --------------------------------------------------------------------------
# the residual-derivation continuation (fix round J4, Codex cycle 5 P1-1)
# --------------------------------------------------------------------------

#: The backoff after a failed residual attempt that no lock caused (fix
#: round K6, Codex cycle 6 verification P1-1): the first retry waits this
#: long, each further failure doubles it, up to `_RESIDUAL_RETRY_MAX_S`.
_RESIDUAL_RETRY_BASE_S = 60
_RESIDUAL_RETRY_MAX_S = 3600

#: A marker document larger than this is not one this module wrote.
_RESIDUAL_MARKER_MAX_BYTES = 64 * 1024


def _now() -> float:
    """The wall clock the residual backoff is judged against (a test seam)."""
    import time
    return time.time()


def residual_dir() -> pathlib.Path:
    """The durable obligations: one file per completion that owes ONE
    post-unlock ingest, named by its nonce (fix round K6). A completion only
    ever creates its own file, and a discharge only ever removes a file it
    read and proved covered, so no replacement can race a removal."""
    return pathlib.Path(_cctally_core.APP_DIR) / "derivation-residual"


def _obligation_paths() -> "list[pathlib.Path]":
    """One listing; a missing directory is no obligation. A dot-file is an
    unpublished temporary and never an obligation.

    Fix round K11 (K9K10-R8): only a MISSING directory is empty. Any other
    listing failure raises `OSError`, because a directory that cannot be
    listed can hold owed work: the callers count it as owed
    (`residual_derivation_owed`, `residual_derivation_due`) and answer it
    with a bounded attempt (`run_owed_residual_derivation`)."""
    try:
        with os.scandir(residual_dir()) as entries:
            names = [entry.name for entry in entries]
    except FileNotFoundError:
        return []
    return sorted(residual_dir() / name for name in names
                  if name.endswith(".json") and not name.startswith("."))


@dataclasses.dataclass(frozen=True)
class _Obligation:
    path: pathlib.Path
    document: dict


def _read_obligation(path: pathlib.Path) -> "_Obligation | None":
    """The obligation recorded at ``path``, or None once it is gone. A file
    that cannot be parsed still owes its ingest: it reads as an obligation
    whose residual end is unknown (only a clean cycle covers it) and that
    has never failed."""
    try:
        with open(path, "rb") as handle:
            raw = handle.read(_RESIDUAL_MARKER_MAX_BYTES + 1)
    except FileNotFoundError:
        return None
    except OSError:
        raw = b""
    try:
        document = json.loads(raw.decode("utf-8"))
        if not isinstance(document, dict):
            document = {}
    except (ValueError, UnicodeDecodeError):
        document = {}
    return _Obligation(path, document)


def _read_obligations() -> "list[_Obligation]":
    found = []
    for path in _obligation_paths():
        obligation = _read_obligation(path)
        if obligation is not None:
            found.append(obligation)
    return found


def residual_obligations() -> "list[dict]":
    """Every recorded obligation's document, oldest file name first
    (diagnostics and tests)."""
    return [obligation.document for obligation in _read_obligations()]


def residual_derivation_owed() -> bool:
    """File-only and lock-free (one listing): does any completion owe a
    residual ingest, whatever its backoff? An unreadable obligation
    directory is owed work, never none (fix round K11, K9K10-R8)."""
    try:
        return bool(_obligation_paths())
    except OSError:
        return True


def _unreadable_backoff_path() -> pathlib.Path:
    """Fix round K11 (K9K10-R8): the backoff of the attempts made while the
    obligation directory cannot be listed. It lives beside that directory,
    never in it, so it stays writable when only the directory is not."""
    return (pathlib.Path(_cctally_core.APP_DIR)
            / "residual-obligations-unlistable.json")


def _read_unreadable_backoff() -> dict:
    try:
        with open(_unreadable_backoff_path(), "rb") as handle:
            document = json.loads(
                handle.read(_RESIDUAL_MARKER_MAX_BYTES + 1).decode("utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return {}
    return document if isinstance(document, dict) else {}


def _unreadable_due(now: float) -> bool:
    """Whether an attempt over an unlistable obligation directory is owed
    now: never attempted, or its non-sliding backoff ended (spec 4.3
    *Waiting heads*: 60 s doubling to 3,600 s)."""
    return _due(_Obligation(_unreadable_backoff_path(),
                            _read_unreadable_backoff()), now)


def _clear_unreadable_backoff() -> None:
    """End the unlistable directory's backoff once it lists again. A stat
    in the steady state: there is nothing to remove."""
    path = _unreadable_backoff_path()
    if not os.path.lexists(path):
        return
    try:
        path.unlink()
    except OSError:
        pass


def _retry_at(document: dict):
    value = document.get("retryAt")
    return value if isinstance(value, (int, float)) and not isinstance(
        value, bool) else None


def _due(obligation: _Obligation, now: float) -> bool:
    """Whether an attempt is owed now. A retry instant further away than the
    longest backoff was recorded before the clock stepped back, and is due
    rather than stalling the obligation for as long as the step."""
    retry_at = _retry_at(obligation.document)
    return (retry_at is None or retry_at <= now
            or retry_at - now > _RESIDUAL_RETRY_MAX_S)


def residual_derivation_due(now: "float | None" = None) -> bool:
    """File-only and lock-free: is an attempt owed NOW — an obligation exists
    that is not waiting out the backoff of its own failed attempt (fix round
    K6)? The statusline counts only this as pending work, so an obligation
    in backoff costs no dispatch until an activating event after it ends.
    One listing when nothing is owed."""
    now = _now() if now is None else now
    try:
        paths = _obligation_paths()
    except OSError:
        # Fix round K11 (K9K10-R8): unknown obligations are owed, bounded by
        # the unreadable directory's own backoff.
        return _unreadable_due(now)
    if not paths:
        return False
    for path in paths:
        obligation = _read_obligation(path)
        if obligation is not None and _due(obligation, now):
            return True
    return False


def _point(coordinate):
    return (None if coordinate is None
            else [str(coordinate[0]), int(coordinate[1])])


class ResidualObligationNotDurable(OSError):
    """A completion published its capped index but could not durably record
    the residual-derivation obligation it owes (review cycle 7 P1-1, spec
    4.7). The completion must not report success: nothing would resume its
    residual automatically. The residual input itself stays in the journal,
    past the published cursor, for the next ingest."""


def _fsync_path(path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write_obligation(path: pathlib.Path, document: dict) -> None:
    """Durably publish ``document`` at ``path`` (temporary, fsync, atomic
    rename, directory fsync), or raise `OSError`. Only a completion creating
    its own nonce file, and the one reservation-holding attempt recording its
    failure in a file it read, ever write one, so the rename never replaces
    another writer's obligation.

    Review cycle 7 P1-1: EVERY writer fsyncs the residual directory's parent
    after ensuring the directory exists, not only the writer that created
    it. A creator that died between its `mkdir` and that barrier left a
    directory a host crash can still lose — with every obligation a later
    writer put in it."""
    directory = path.parent
    temp = directory / f".{path.name}.{os.getpid()}.tmp"
    try:
        directory.mkdir(parents=True, exist_ok=True)
        _fsync_path(directory.parent)
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(document, handle, separators=(",", ":"))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
        _fsync_path(directory)
    except OSError:
        try:
            temp.unlink()
        except OSError:
            pass
        raise


def owe_residual_derivation(published, *, residual_through=None) -> None:
    """Record, durably, that the index this completion published stops at
    ``published`` before an admitted derivable input, and that the inputs
    owed end at ``residual_through`` (the journal end the completion read;
    read here when not given). Every completion records its OWN obligation
    file, named by a fresh nonce: one attempt answers all of them (one
    ingest consumes every input past the cursor) and removes only the files
    it read and proved covered.

    Fail-closed (review cycle 7 P1-1, spec 4.7): when the obligation cannot
    be made durable this raises `ResidualObligationNotDurable`, so the
    completion — which has already published its capped index — reports
    failure instead of a success whose wake finds nothing to resume. The
    caller's own failure handling (an exit 3, a retained heal marker, a
    rederive apply error) then stands, and the residual input stays in the
    journal for the next ingest."""
    if residual_through is None:
        try:
            residual_through = _journal.journal_safe_high_water()
        except Exception:  # noqa: BLE001 — best effort, like the write
            residual_through = None
    nonce = uuid.uuid4().hex
    path = residual_dir() / f"{nonce}.json"
    try:
        _write_obligation(path, {
            "schemaVersion": 3,
            "publishedThrough": _point(published),
            "residualThrough": _point(residual_through),
            "recordedAt": _iso_now(), "nonce": nonce})
    except OSError as exc:
        raise ResidualObligationNotDurable(
            getattr(exc, "errno", None) or errno.EIO,
            "the derivation completion published a capped index but could "
            f"not durably record its residual obligation ({exc})",
            str(path)) from exc
    # Fix round K7 (Codex round 14 P1-1): the new obligation advances
    # the statusline's pending generation, as a render capture does, so
    # a continuation pass that scanned the disk before this file existed
    # cannot clear pending past it and lose the wake that follows.
    # Fix round K13 (review cycle 7 P1-1): a failed registration is not
    # absorbed — `register_durable_work` falls back to the durable dirty
    # notification, and an older pass keeps pending for the publication
    # wake this completion posts after it releases its locks.
    try:
        import _cctally_statusline
        _cctally_statusline.register_durable_work()
    except Exception:  # noqa: BLE001 — the obligation itself is durable
        pass


@dataclasses.dataclass(frozen=True)
class ResidualAttempt:
    """What one `run_owed_residual_derivation` call did (fix rounds K5, K6).

    ``disposition`` is ``none`` (nothing was owed), ``discharged`` (the
    applied cursor covers every obligation it read), ``blocked`` (a
    lock-contention stop: the uncovered obligations stay and ``blocked_by``
    names the lock whose release resumes them), ``failed`` (any other
    failure: the uncovered obligations stay, each recording the failure and
    its backoff, and ``reason`` says why) or ``backoff`` (every obligation is
    still waiting out a failed attempt's backoff: no ingest ran)."""

    owed: bool
    disposition: str
    blocked_by: object = None
    reason: str = ""


def _residual_through(document: dict):
    """The journal end an obligation's residual inputs reach, or None when
    it does not say (unreadable, or written without one)."""
    through = document.get("residualThrough")
    if (isinstance(through, list) and len(through) == 2
            and isinstance(through[0], str) and type(through[1]) is int
            and through[1] >= 0):
        return (through[0], through[1])
    return None


def _residual_covered(result, through) -> bool:
    """Whether a returned ingest consumed the residual inputs a marker owes:
    its applied cursor reaches ``through``, or no admitted derivable input
    lies between the two. A marker that names no end is covered only by a
    clean cycle, which consumed through a high water it read after the
    marker was written."""
    if not getattr(result, "ran", False) or getattr(result, "error", None):
        return False
    applied = getattr(result, "applied_through", None)
    if through is None:
        return getattr(result, "blocked_by", None) is None
    if applied is not None and _order(applied) >= _order(through):
        return True
    start = applied if applied is not None else journal_origin()
    return not window_has_derivable_inputs(
        start, through, _journal._whole_prefix_admission_boundary())


def _discharge(obligation: _Obligation) -> None:
    """Remove exactly the obligation file this attempt read and proved
    covered. No other writer replaces a file under its name, so a newer
    completion's obligation — another file — can never be removed here."""
    try:
        obligation.path.unlink()
    except OSError:
        pass


def _record_failure(obligation: _Obligation, reason: str, now: float) -> float:
    """Record one failed attempt in the obligation it was made for: the
    count, when and why, and the backoff before the next attempt. Returns
    the retry instant."""
    document = dict(obligation.document)
    failures = document.get("failures")
    failures = (failures if type(failures) is int and failures >= 0 else 0) + 1
    interval = min(_RESIDUAL_RETRY_MAX_S,
                   _RESIDUAL_RETRY_BASE_S * 2 ** min(failures - 1, 16))
    document.update({
        "failures": failures,
        "lastFailure": reason,
        "lastFailureAt": _iso_now(),
        "retryAt": now + interval,
    })
    try:
        _write_obligation(obligation.path, document)
    except OSError:
        # The obligation itself is already durable and unchanged; only its
        # backoff is lost, so the next activating event retries sooner.
        pass
    return now + interval


def run_owed_residual_derivation() -> ResidualAttempt:
    """Answer the recorded obligations with exactly ONE bounded
    authoritative ingest attempt. Called by the statusline continuation
    worker, which holds no accounting or selected-state lock, so the
    ingest's bounded waits respect the lock-order law. The attempt reads
    every obligation file first; one written after that (a completion that
    published another capped prefix meanwhile) is not answered by this
    attempt and stays owed. Once the ingest RETURNS (fix round K5, Codex
    cycle 6 P1-1; fix round K6, its verification P1-1):

    * each obligation its applied cursor covers is discharged — its own
      file removed, nothing else;
    * it lost a lock another holder held (a contended ``blocked_by``: the
      maintenance or ingest lock refused it, or the cache leg prefix-stopped
      on a cache writer flock) -> the uncovered obligations stay, and the
      caller registers that lock with the one-shot release waiter, whose
      wake runs the next attempt; nothing here retries;
    * anything else (a raised error, an I/O failure on a lock, a cycle that
      returned short of the residual with no lock to wait for) -> the
      uncovered obligations stay, durable, each recording the failure and a
      backoff. The attempt never re-arms itself: until the backoff ends no
      attempt runs an ingest and the statusline counts none of them as
      pending work, so a persistently failing ingest costs at most one
      attempt per backoff interval, run by an activating event after it.

    When every obligation is still in its backoff, nothing runs. A worker
    killed inside the ingest leaves every obligation for the next
    activating event (review cycle 6)."""
    try:
        obligations = _read_obligations()
    except OSError as exc:
        return _attempt_unreadable_obligations(exc)
    _clear_unreadable_backoff()
    if not obligations:
        return ResidualAttempt(False, "none")
    now = _now()
    if not any(_due(obligation, now) for obligation in obligations):
        return ResidualAttempt(True, "backoff",
                               reason="every obligation is in its backoff")
    import _cctally_db
    result = None
    failure = None
    try:
        result = _journal.run_stats_ingest(mode="authoritative")
    except (Exception, _cctally_db.StatsRebuildDeferred) as exc:
        failure = exc
    block = getattr(result, "blocked_by", None)
    uncovered = []
    for obligation in obligations:
        if failure is None and _residual_covered(
                result, _residual_through(obligation.document)):
            _discharge(obligation)
        else:
            uncovered.append(obligation)
    if not uncovered:
        return ResidualAttempt(True, "discharged")
    if failure is None and block is not None and getattr(
            block, "contended", False):
        return ResidualAttempt(
            True, "blocked", blocked_by=block,
            reason=f"{block.lock} lock busy ({block.mode})")
    if failure is not None:
        reason = f"ingest raised {type(failure).__name__}: {failure}"
    elif result is None or not isinstance(result, _journal.IngestResult):
        reason = "ingest returned no result"
    elif getattr(result, "error", None) is not None:
        error = result.error
        reason = f"ingest error {type(error).__name__}: {error}"
    elif block is not None:
        reason = f"{block.lock} lock failed with an I/O error"
    else:
        reason = "the cycle returned short of the residual inputs"
    retry_at = max(_record_failure(obligation, reason, now)
                   for obligation in uncovered)
    retry = (dt.datetime.fromtimestamp(retry_at, tz=dt.timezone.utc)
             .replace(microsecond=0).isoformat().replace("+00:00", "Z"))
    _cctally_core.eprint(
        f"[stats] residual derivation attempt failed: {reason}; "
        f"{len(uncovered)} obligation(s) kept in {residual_dir()}, "
        f"retried by the first activating event after {retry}")
    return ResidualAttempt(True, "failed", reason=reason)


def _attempt_unreadable_obligations(listing_error) -> ResidualAttempt:
    """Fix round K11 (K9K10-R8): the obligation directory cannot be listed,
    so whatever it holds is owed and unknown. When the directory's own
    backoff allows, run the ONE ingest every obligation is answered by —
    nothing can be discharged, because nothing was read. The attempt is
    recorded (with the next, doubled, backoff) BEFORE the ingest runs, so an
    attempt the ingest's own wake starts meanwhile waits it out instead of
    ingesting again."""
    now = _now()
    reason = f"the obligation directory cannot be listed ({listing_error})"
    if not _unreadable_due(now):
        return ResidualAttempt(True, "backoff", reason=reason)
    retry_at = _record_failure(
        _Obligation(_unreadable_backoff_path(), _read_unreadable_backoff()),
        reason, now)
    import _cctally_db
    result = None
    try:
        result = _journal.run_stats_ingest(mode="authoritative")
    except (Exception, _cctally_db.StatsRebuildDeferred):
        result = None
    block = getattr(result, "blocked_by", None)
    if block is not None and getattr(block, "contended", False):
        return ResidualAttempt(
            True, "blocked", blocked_by=block,
            reason=f"{block.lock} lock busy ({block.mode})")
    retry = (dt.datetime.fromtimestamp(retry_at, tz=dt.timezone.utc)
             .replace(microsecond=0).isoformat().replace("+00:00", "Z"))
    _cctally_core.eprint(
        f"[stats] residual derivation obligations unknown: {reason}; "
        f"retried by the first activating event after {retry}")
    return ResidualAttempt(True, "failed", reason=reason)


def _certify(proven, entry, boundary, fallback):
    """The derivation proof to publish once every admitted derivable input
    through ``proven`` has its decisions journaled (fix round C, P1-1).

    The output end is the journal end now. That is sound only when no
    admitted decision in between derives from an input after ``proven``: the
    caller holds `journal.ingest.lock`, so nothing appended since ``entry``
    (the journal end when completion started) is a live decision — only this
    step's own outputs, for inputs at or before ``proven``, and recorders'
    inputs. Before ``entry`` a live cycle may have derived a later input, so
    that stretch must hold no derivable input — or no admitted decision at
    all: a decision derived from an input is journaled after it, so a stretch
    holding inputs but no decision (a recorder appended after the caller's
    pinned prefix, its ingest waiting on the lock this step holds) holds
    nothing derived from a later input either. Withholding the proof there
    left it behind the published cursor, where live ingest can never extend
    it, so drop classification (which requires the proof at the cursor,
    review cycle 3 P1-1) stayed unknown until some later rebuild. Otherwise
    ``fallback`` (the proof completion started from, still a journal fact, or
    None) stands."""
    if proven is None:
        return fallback
    if (entry is None or _order(proven) >= _order(entry)
            or not window_has_derivable_inputs(proven, entry, boundary)
            or not _window_has_admitted_decisions(proven, entry, boundary)):
        # The output end is the verified complete-line endpoint (revision
        # 2), never the raw size: a torn suffix past it holds no output.
        return _journal.DerivationFrontier(
            proven, _journal.journal_safe_high_water())
    return fallback


def _window_has_admitted_decisions(lo, hi, boundary) -> bool:
    """Whether the journal holds an admitted decision record (an event, a
    correction or a correction-batch marker) after ``lo`` and at or before
    ``hi``. An excluded record is never part of the admitted state a proof
    describes."""
    if lo is None or hi is None or _order(hi) <= _order(lo):
        return False
    for segment, offset, raw in _journal.iter_range(lo, hi):
        record = _lib_journal.decode_line(raw)
        if (isinstance(record, dict)
                and record.get("t") in ("evt", "correction", "correction_batch")
                and _journal._is_admitted(record, segment, offset, boundary)):
            return True
    return False


def journal_origin():
    """The coordinate before the first retained journal line: where
    completion reconstructs from without a trusted frontier (fix round E)."""
    segments = _journal.list_segments()
    return (segments[0], 0) if segments else None


def _complete(context, trusted, target, boundary, newer_prices=None):
    """Returns ``(proof, target)``: the derivation proof to publish (a
    `DerivationFrontier` or None), and the prefix the live index must cover
    (at least the original target, plus any outputs this step appended).

    Without a trusted frontier the predecessor is the empty index at the
    journal's origin and the window is the whole retained journal, bootstrap
    facts included (fix round E, Codex fix-round-2 Q1): the cutover is no
    proof that the decisions it precedes are all a later input needs — an
    admitted decision for a pre-cutover input lands after it."""
    entry = _journal.journal_safe_high_water()
    start = trusted.frontier if trusted is not None else journal_origin()
    if start is None:
        return _certify(target, entry, boundary, None), target
    if _order(start) >= _order(target):
        # The proof already reaches past this prefix: a journal fact, kept.
        return (trusted if trusted is not None
                else _certify(target, entry, boundary, None)), target
    if not window_has_derivable_inputs(start, target, boundary):
        return _certify(target, entry, boundary, trusted), target
    _cctally_core.APP_DIR.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(
            prefix="cctally-completion-", dir=str(_cctally_core.APP_DIR)) as tmp:
        base = pathlib.Path(tmp) / "predecessor.db"
        # #997 D9: progress for a detached worker's state file (a no-op
        # unless one installed a sink).
        _lib_rebuild_progress.phase("completion:predecessor")
        _journal.rebuild_stats_index(
            context=_journal.RebuildContext(trigger=context.trigger),
            target_path=str(base), high_water=start,
            update_quota_cache=False, newer_prices=newer_prices)
        owed = frozenset()
        if trusted is not None and trusted.output_end is not None:
            owed = _apply_owed_outputs(
                base, start, trusted.output_end, boundary, newer_prices)
        for round_index in range(MAX_ROUNDS):
            appended = _complete_window(
                base, pathlib.Path(tmp), start, target, boundary, round_index,
                owed=owed, from_origin=trusted is None,
                pricing_answer=("not-newer" if newer_prices is None
                                else newer_prices.answer))
            if not appended:
                return _certify(target, entry, boundary, trusted), target
            after = _journal.journal_safe_high_water()
            if not window_has_derivable_inputs(target, after, boundary):
                return _certify(after, entry, boundary, trusted), after
            if round_index + 1 < MAX_ROUNDS:
                target = after
        # Review cycle 3 P1-1 (Codex fix-round-4 Q1): the rounds ran out
        # while another process kept appending derivable inputs. Publish
        # ONLY through the proven input endpoint: the residual inputs past it
        # stay outside both applied-cursor fields and the admission and
        # selector coverage, so ordinary ingest resumes there. The proof's
        # output end (the journal end now) is kept separate, so the decisions
        # this last round journaled beyond the residual inputs are owed, not
        # discarded: ingest applies them before it derives those inputs, and
        # advances the frontier with the cursor in one transaction. Advancing
        # the published prefix to the journal end instead consumed the
        # residual inputs without deriving them, permanently.
        return _certify(target, entry, boundary, trusted), target


def _apply_owed_outputs(base, start, output_end, boundary,
                        newer_prices=None) -> frozenset:
    """Complete the predecessor at the consumed-input frontier ``start``
    (fix round C, P1-1): apply the admitted decisions journaled after it, up
    to its output end, which were derived from inputs at or before it.

    A rebuild through the frontier alone lacks them, because the cycle that
    consumed those inputs journaled its decisions beyond its captured high
    water, and the window replay derives only inputs — so a later window
    input would be derived against a state uninterrupted ingest never had.
    The proof guarantees nothing in that stretch derives from a later input,
    so these are exactly the outputs owed. Each is applied as its effective
    revision through that output end, in the rebuild's fold order (structural
    folds, the open 5h block projection, then milestones). Returns the ids
    applied, which the predecessor then holds."""
    _lib_rebuild_progress.phase("completion:owed-outputs")
    prefix = _read_prefix(start, output_end, boundary)
    if prefix.cutover_claude is _journal._CUTOVER_UNSEEN:
        prefix.cutover_claude = _journal._resolve_cutover_for_rebuild(
            _journal._CUTOVER_UNSEEN, output_end, _journal.list_segments(),
            {"lines": 0, "bytes": 0, "decodes": 0}, boundary=boundary)
    elif prefix.cutover_claude is None:
        prefix.cutover_claude = _lib_accounts.UNATTRIBUTED
    _install_window_normalizer(prefix, prefix.cutover_claude)
    selection = _lib_journal.resolve_effective_events(
        prefix.slots, protocol_prefix_evidence=tuple(prefix.evidence))
    owed: dict = {}
    for position, record in enumerate(prefix.window):
        if record.get("t") not in ("evt", "correction"):
            continue
        selected = selection.by_id.get(record.get("id"))
        if selected is not None and selected.status == "active":
            owed.setdefault(record["id"], (position, selected.record))
    if not owed:
        return frozenset()
    stream = sorted(owed.values(), key=lambda item: (
        _journal._fold_order(item[1]), item[0]))
    conn = _cctally_core.open_db(_target_path=str(base))
    try:
        # #997 (spec D1): the predecessor is a disposable scratch too.
        import _cctally_store
        _cctally_store.apply_disposable_scratch_policy(conn)
        for phase in ("structural", "tail"):
            if phase == "tail":
                import sys
                backfill = getattr(sys.modules.get("cctally"),
                                   "_backfill_five_hour_blocks", None)
                if backfill is not None:
                    # Fix round J5: the first writer is read over the WHOLE
                    # prefix in journal order, never over the owed decisions
                    # alone, which may start after a window's first decision.
                    backfill(conn, only_missing=True,
                             journaled_first=(
                                 _journal.journaled_block_first_observations(
                                     prefix.slots, selection.by_id)),
                             retired_openings=(
                                 _journal.retired_block_openings(
                                     prefix.slots, selection.by_id)))
                if newer_prices is not None:
                    # #1185: the projection priced every open block again.
                    import _cctally_five_hour
                    _cctally_five_hour.restore_protected_blocks(
                        conn, newer_prices.blocks)
            conn.execute("BEGIN IMMEDIATE")
            try:
                for _position, record in stream:
                    structural = (_journal._fold_order(record)
                                  < _journal._REBUILD_MILESTONE_ORDER)
                    if structural == (phase == "structural"):
                        _journal._apply_evt(conn, record)
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
    finally:
        conn.close()
    return frozenset(owed)


# --------------------------------------------------------------------------
# one round
# --------------------------------------------------------------------------

class _Prefix:
    """One pass over the journal through the round's target.

    #1004 spec D4: `slots` and `window` are `RetainedRecords` (each record a
    reader retains decoded is a streamed slot, re-read and digest-checked on
    access), and `coordinates` is the window's `LineCoordinates` starts view,
    parallel to `window`. With `MATERIALIZE_FOR_TESTS` they are today's
    lists (a test switch)."""

    def __init__(self):
        # selector slots, one per decoded record
        self.slots = _journal._new_retained_records()
        self.evidence: list = []       # protocol-resolution prefix evidence
        # window records (placeholders kept)
        self.window = _journal._new_retained_records()
        # parallel to `window`: each position's `(segment, offset)`
        self.coordinates = self.window.coordinates.starts()
        self.excluded_revisions: dict = {}
        self.inert_revisions: dict = {}
        self.begin_at: dict = {}
        #: #797/#823/#840 spec 4.6 B1: the begin markers per batch id, so a
        #: retry of a batch an earlier writer began without the revision-2
        #: stamp is authored under a derived id instead of restamped.
        self.begins: dict = {}
        self.batch_family: dict = {}
        self.cutover_claude = _journal._CUTOVER_UNSEEN
        # Admitted decision ids before the window (the predecessor holds
        # them), and ids whose admitted revision-0 event a previous release
        # wrote (fix round E), each with that event's `at`.
        self.before_ids: set = set()
        self.legacy_origins: dict = {}
        #: #1238 D3: the admitted weekly resets, as first journaled when they
        #: name no origin observation (an older release's spelling of one).
        self.resets: list = []


def _bump(table: dict, record) -> None:
    event_id = record.get("id")
    rev = record.get("rev", 0)
    if isinstance(event_id, str) and type(rev) is int and rev >= 0:
        table[event_id] = max(rev, table.get(event_id, rev))


def _window_omits(record) -> bool:
    """#997 spec D3: whether an ADMITTED record is left out of the window —
    an observation the replay provably ignores: not a rederivable raw input
    and not a Claude reading, so it yields no candidate and the quarantine
    fold returns before touching state (`reading_from_record` requires
    `is_claude_reading`). Codex quota observations, 85 % of a production
    journal, are the population. Its line still feeds the prefix hasher and
    its `None` slot, and `window_has_derivable_inputs` still scans it; an
    EXCLUDED observation keeps its placeholder, which the fold's exclusion
    trigger needs. Every window consumer reads the same compacted window
    within one `_complete_window` call, so indexing stays consistent."""
    if record.get("t") != "obs":
        return False
    import _cctally_quarantine
    import _cctally_rederive
    return (not _cctally_rederive._is_rederivable_raw(record)
            and not _cctally_quarantine.is_claude_reading(record))


def _read_prefix(start, target, boundary) -> _Prefix:
    import _lib_retained_records
    materialize = _lib_retained_records.MATERIALIZE_FOR_TESTS
    out = _Prefix()
    segments = _journal.list_segments()
    hasher = _journal._new_prefix_hasher()
    prior = {"hw": None}
    placeholder = _lib_account_protocol.excluded_placeholder()
    start_key = _order(start)
    lines = 0
    for segment, offset, raw in _journal._iter_range_with_segments(
        None, target, segments,
        on_segment=lambda name, size: hasher.begin_segment(
            name, prior["hw"], size=size),
        on_bytes=hasher.extend,
    ):
        lines += 1
        if not lines & 4095:
            _lib_rebuild_progress.tick(lines=lines)
        end = (segment, offset + len(raw) + 1)
        record = _lib_journal.decode_line(raw)
        if record is None:
            prior["hw"] = end
            continue
        in_window = _order((segment, offset)) >= start_key
        admitted = _journal._is_admitted(record, segment, offset, boundary)
        t = record.get("t")
        omitted = admitted and in_window and _window_omits(record)
        if (in_window and not omitted) or (
                admitted and t in _lib_journal_router.RETAINED_RECORD_TYPES):
            # #997 D15: a record the window or the selector slots keep is
            # compacted before anything holds a reference to it.
            record = _lib_journal.compact_retained(record)
        if not admitted:
            out.slots.append_retained(None, segment, offset, len(raw))
            if record.get("t") in ("evt", "correction"):
                _bump(out.excluded_revisions, record)
            if in_window:
                out.window.append_retained({**placeholder, "quarantine": {
                    "record": record, "segment": segment, "offset": offset}},
                    segment, offset, len(raw))
            prior["hw"] = end
            continue
        if not _journal.antigravity_semantic_ok(record):
            # #1145 S2 spec 6.5: admitted, but contradictory — one `None`
            # slot, as ingest and the rebuild give it; not an excluded
            # revision and never a window input.
            out.slots.append_retained(None, segment, offset, len(raw))
            prior["hw"] = end
            continue
        if t == "op":
            _journal._capture_protocol_prefix_evidence(
                record, prior["hw"], out.evidence, hasher=hasher)
        if (out.cutover_claude is _journal._CUTOVER_UNSEEN
                and record.get("id") == _journal.CUTOVER_OP_ID):
            out.cutover_claude = _journal._cutover_value_of(record)
        if t in ("evt", "correction") and isinstance(record.get("id"), str):
            if not in_window:
                out.before_ids.add(record["id"])
            if (t == "evt" and record.get("rev", 0) == 0
                    and not _lib_account_protocol.is_stamped(record)):
                out.legacy_origins.setdefault(record["id"], record.get("at"))
            body = record.get("payload") or {}
            if body.get("kind") == "week_reset" and (
                    body.get("origin_observation_id")
                    or (t == "evt" and record.get("rev", 0) == 0)):
                out.resets.append(record)
        if t == "correction_batch" and record.get("phase") == "begin":
            out.begin_at.setdefault(record.get("id"), record.get("at"))
            out.begins.setdefault(record.get("id"), []).append(record)
            out.batch_family.setdefault(record.get("id"), record.get("family"))
        if t in _lib_journal_router.RETAINED_RECORD_TYPES:
            if materialize:
                out.slots.append_retained(record, segment, offset, len(raw))
            else:
                out.slots.append_streamed(raw, segment, offset, len(raw))
        else:
            out.slots.append_retained(None, segment, offset, len(raw))
        if in_window and not omitted:
            if materialize:
                out.window.append_retained(record, segment, offset, len(raw))
            else:
                out.window.append_streamed(raw, segment, offset, len(raw))
        prior["hw"] = end
    if materialize:
        # Every slot is a retained object here, so this decodes nothing; a
        # record both lists keep is one shared object, as before.
        slots, window = out.slots, out.window
        out.slots, out.window = list(slots), list(window)
        out.coordinates = list(window.coordinates.starts())
        slots.close()
        window.close()
    return out


def _install_window_normalizer(prefix: _Prefix, cutover_claude) -> None:
    """#1004 spec D4: normalize the prefix's retained records under the
    resolved ``cutover_claude`` at decode time, on both `slots` and `window`,
    replacing the in-place loop both `_apply_owed_outputs` and
    `_complete_window` ran before any consumer read a record.

    The loop normalized the selector slots, which are the retained decision
    records (`RETAINED_RECORD_TYPES`), and with them the very same objects
    the window shares; a window observation was normalized only in each
    replay's private copy (`_normalized_copy`). The hook keeps exactly that
    scope on both sequences. Normalization is idempotent and a pure function
    of the record and the cutover, so every decode yields an equal record."""
    if isinstance(prefix.slots, list):
        # MATERIALIZE_FOR_TESTS: today's lists and today's loop.
        for record in prefix.slots:
            if record is not None:
                _journal._normalize_legacy_account_stamp(
                    record, cutover_claude)
        return
    retained_types = _lib_journal_router.RETAINED_RECORD_TYPES

    def normalize(record) -> None:
        if record.get("t") in retained_types:
            _journal._normalize_legacy_account_stamp(record, cutover_claude)

    prefix.slots.set_normalizer(normalize)
    prefix.window.set_normalizer(normalize)


def _reviewed_dispositions(slots) -> dict:
    """The effective reviewed weekly disposition per observation (latest
    decision per observation wins, as the rederive planner reads them), from
    every reviewed operation and in both payload spellings."""
    import _cctally_rederive
    effective: dict = {}
    for record in slots:
        if (not isinstance(record, dict) or record.get("t") != "op"
                or (record.get("payload") or {}).get("kind")
                not in _cctally_rederive._REVIEWED_WEEKLY_KINDS):
            continue
        payload = record["payload"]
        decisions = (payload.get("decisions")
                     if payload.get("schema_version") == 1
                     else payload.get("weekly_axis_decisions")) or []
        for item in decisions:
            if isinstance(item, dict) and isinstance(
                    item.get("observationId"), str):
                effective[item["observationId"]] = item.get("disposition")
    return effective


@contextlib.contextmanager
def _cache_read_view():
    """A stable read-only view of cache.db for the replay's cost reads, or
    None when there is no readable cache. Takes no cache flock (the caller
    holds the stats locks); a read transaction pins one snapshot for both
    replays, so the causal difference never reflects a cache change."""
    conn = None
    path = _cctally_core.CACHE_DB_PATH
    if pathlib.Path(path).exists():
        try:
            conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True,
                                   timeout=5.0)
            conn.execute("BEGIN")
            conn.execute("SELECT 1 FROM session_entries LIMIT 1").fetchall()
        except sqlite3.Error:
            if conn is not None:
                conn.close()
            conn = None
    try:
        yield conn
    finally:
        if conn is not None:
            conn.close()


@contextlib.contextmanager
def _no_cache_read_adapters():
    """The replay's readers with no cache: no retained usage entries and no
    alert configuration — the same for both replays, so the causal
    difference is unaffected; only cost facts go unpriced."""
    import sys
    cctally = sys.modules["cctally"]
    replacements = {
        "get_entries": lambda *args, **kwargs: [],
        "get_claude_session_entries": lambda *args, **kwargs: [],
        "load_config": lambda *args, **kwargs: {},
    }
    prior = {name: getattr(cctally, name) for name in replacements}
    try:
        for name, value in replacements.items():
            setattr(cctally, name, value)
        yield
    finally:
        for name, value in prior.items():
            setattr(cctally, name, value)


def _normalized_copy(record, cutover_claude, *, fresh=False):
    """One window record as a replay sees it: a private deep copy, its legacy
    account stamp normalized under ``cutover_claude`` (an excluded placeholder
    is only copied). Reads only this record and the journal-wide cutover
    value (#997 spec D5).

    ``fresh`` (#1004 spec D4): ``record`` is a streamed slot's own decode,
    already private, so it is normalized in place and returned without the
    copy (the copy of a private dict equals it)."""
    out = record if fresh else copy.deepcopy(record)
    if out.get("t") != _lib_account_protocol.EXCLUDED_PLACEHOLDER_TYPE:
        _journal._normalize_legacy_account_stamp(out, cutover_claude)
    return out


def _retained_window_ids(window) -> "frozenset | None":
    """The identities of the window's retained objects (its placeholders),
    or None for a list window, all of whose records are retained. A retained
    object lives as long as the window, so no fresh decode offered while
    the window is alive can share its id."""
    if isinstance(window, list):
        return None
    return frozenset(id(window.slot(i)) for i in range(len(window))
                     if not window.is_streamed(i))


def _replay(base, tmp, name, prefix, held_ids, cache_conn, *, retention,
            effective, skip=frozenset(), pricing_answer="not-newer"):
    """One scratch replay of the window from the predecessor state, the
    projection kept on the retained decisions by ``retention``. Returns
    ``(events, by_input)``: every derived candidate, and per raw input index
    its own candidates. The window-end closes among ``effective`` land from
    their own records (#876 spec 4.2)."""
    import _cctally_five_hour_close
    import _cctally_quarantine
    import _cctally_rederive
    copy_path = tmp / name
    shutil.copyfile(base, copy_path)
    cutover_claude = prefix.cutover_claude
    retained = _retained_window_ids(prefix.window)
    retention.pricing_answer = pricing_answer
    by_input: dict = {}
    conn = _cctally_core.open_db(_target_path=str(copy_path))
    try:
        # #997 (spec D1): a disposable replay copy, never published.
        import _cctally_store
        _cctally_store.apply_disposable_scratch_policy(conn)
        fold = _cctally_quarantine.QuarantineFold.load(conn, held_ids=held_ids)
        # #997 spec D5: each record is copied and normalized as it is
        # offered, never the whole window up front.
        events = _cctally_rederive.replay_scratch_records(
            conn, prefix.window, cache_conn, fold=fold, held_ids=held_ids,
            prepare=lambda record: _normalized_copy(
                record, cutover_claude,
                fresh=retained is not None and id(record) not in retained),
            coordinates=prefix.coordinates, skip_indexes=skip,
            on_input=lambda index, derived: by_input.__setitem__(
                index, list(derived)),
            read_adapters=(None if cache_conn is not None
                           else _no_cache_read_adapters()),
            retention=retention, pricing_answer=pricing_answer,
            retained_closes=_cctally_five_hour_close.RetainedCloses(
                effective.values()))
    finally:
        conn.close()
    return events, by_input


def _owned_by_id(events) -> dict:
    """First candidate per owned id, in derivation order (a later divergent
    re-derivation of one id is what live ingest withholds as a conflict)."""
    out: dict = {}
    for event in events:
        if _lib_rederive._is_owned_event(event):
            out.setdefault(event["id"], event)
    return out


def _effective_records(selection) -> dict:
    """Every selected id's effective record (None for a tombstone)."""
    return {event_id: (item.record if item.status == "active" else None)
            for event_id, item in selection.by_id.items()
            if item.status in ("active", "tombstone")}


def _retention(effective, prefix, owed, *, legacy, reference=None,
               origin=None):
    retention = _journal.ScratchRetention(
        effective, reference=reference, retained_only=legacy, origin=origin)
    retention.seed(prefix.before_ids)
    retention.seed(owed)
    return retention


#: The snapshot decision id the live pipeline mints for a Claude usage
#: observation (`_cctally_record._pipeline_claude_usage`).
_SNAPSHOT_ID_PREFIX = "sa:"


def _is_legacy_input(record) -> bool:
    """Whether a window input was itself written by a previous release:
    unstamped, or stamped by a writer generation other than this one."""
    return (isinstance(record, dict) and record.get("t") == "obs"
            and not _lib_account_protocol.is_stamped(record))


def _legacy_decided_inputs(prefix, by_input=None, *,
                           by_instant=False) -> frozenset:
    """The window inputs a previous release decided (fix round E): a LEGACY
    input (`_is_legacy_input`) one of whose decisions is an admitted
    UNSTAMPED revision-0 event. Its history is exactly what that release
    journaled, which the current pipeline may spell or extend differently,
    so it is never a gap and its extra fresh candidates are never
    materialized. Before a replay only the snapshot linkage is known;
    ``by_input`` adds every derived id.

    Both conditions are required (revision 2, Codex design-fix-round-3 Q6,
    P1-1). Legacy provenance alone never exempts a missing decision, and a
    CURRENT-stamped input never becomes history because one of its derived
    candidates collides with a retained legacy event identity: a same-second
    current reading re-emits the retained closure of a five-hour block a
    previous-release reading closed at that second, and treating that retry
    as the reading's own history left the reading's decision unjournaled.

    ``by_instant`` (#1238 D5, only for a completion from the origin): a
    derived id makes an input history only when that input OWNS the retained
    event, because an undecided earlier reading can now derive a crossing or
    a close that a later reading's record names. A previous release stamped
    the event with the capture instant of the reading that decided it, so its
    candidates are the account's legacy readings of that instant; the one
    that alone has its own snapshot record owns it, otherwise each does. With
    no candidate the decider is unknown and the id still exempts."""
    legacy = prefix.legacy_origins
    retained = _retained_window_ids(prefix.window) if by_instant else None
    legacy_inputs: set = set()
    out: set = set()
    # The previous release's ids each input derives, besides the snapshot that
    # is an input's own. Few inputs derive one, and only what those need is
    # kept of the window's hundreds of thousands of readings.
    shared = {index: ids for index, ids in (
        (index, [event["id"] for event in derived
                 if event["id"] in legacy
                 and not event["id"].startswith(_SNAPSHOT_ID_PREFIX)
                 and _lib_rederive._is_owned_event(event)])
        for index, derived in (by_input or {}).items()) if ids}
    instants = {_instant(legacy[event_id])
                for ids in shared.values() for event_id in ids}
    captured: dict = {}        # index -> (account, capture instant)
    candidates: dict = {}      # (account, capture instant) -> indexes
    # One pass (#1004 D4: each access decodes a streamed record, so the
    # legacy inputs are found once rather than by a lookup per input).
    for index, record in enumerate(prefix.window):
        if not _is_legacy_input(record):
            continue
        legacy_inputs.add(index)
        if _SNAPSHOT_ID_PREFIX + str(record.get("id")) in legacy:
            out.add(index)
        reading = (_window_reading(prefix, record, retained)
                   if by_instant else None)
        if reading is None:
            continue
        if index in shared:
            captured[index] = (reading.account, reading.at)
        if reading.at in instants:
            candidates.setdefault(
                (reading.account, reading.at), set()).add(index)
    with_snapshot = frozenset(out)

    def owns(index, event_id) -> bool:
        if index not in captured:
            return True
        owners = candidates.get(
            (captured[index][0], _instant(legacy[event_id])))
        if owners is None:
            return True
        recorded = owners & with_snapshot
        return index in (recorded if len(recorded) == 1 else owners)

    for index, ids in shared.items():
        if index in legacy_inputs and index not in out and any(
                owns(index, event_id) for event_id in ids):
            out.add(index)
    return frozenset(out)


# --------------------------------------------------------------------------
# the origin plan (#1238)
# --------------------------------------------------------------------------

@dataclasses.dataclass(frozen=True)
class _Drop:
    """One weekly drop of an account-week that has a retained reset, or the
    readings before the week's first one (#1238 D3)."""

    first: str             # the observation it starts at
    peak: "float | None"   # the highest value since the previous drop
    #: The active retained reset that stands for it and names no reading.
    reset: "str | None"
    decided: bool          # whether any retained reset stands for it


@dataclasses.dataclass(frozen=True)
class _OriginPlan:
    """What a completion from the journal's origin knows before its replays
    (#1238, `docs/superpowers/specs/
    2026-12-26-1238-completion-stale-replay-resets.md`). Every replay of the
    round reads the same plan, through `ScratchRetention`. It is a function
    of raw observations and retained decisions only, so a repeated completion
    builds it again."""

    holds: dict            # observation id -> WeeklyHoldBasis
    overlays: dict         # "sa:<observation id>" -> its held record
    overlay_weeks: dict    # "sa:<observation id>" -> (account, week end epoch)
    drops: dict            # observation id -> the _Drop it belongs to
    named_resets: dict     # observation id -> the active reset that names it
    #: observation id -> the active resets of `named_resets` detected at it.
    due_resets: dict
    #: account -> {five-hour window key: raw reset epochs it was named by},
    #: the windows history already names (D6).
    window_keys: dict
    #: Active snapshot ids an older release wrote. Never replaced by a fresh
    #: candidate, in any replay or in the plan (D5).
    recorded: frozenset
    #: Every id an older release journaled.
    history: frozenset


def _instant(text) -> "float | None":
    """An ISO instant as epoch seconds, or None when it is not one."""
    try:
        return _cctally_core.parse_iso_datetime(
            text, "completion instant").timestamp()
    except (AttributeError, ValueError):
        return None


@dataclasses.dataclass(frozen=True)
class _WindowReading:
    """One Claude weekly reading of the window, under the account and week
    the replay derives it for."""

    observation_id: str
    account: str
    week: int                  # normalized week end, epoch seconds
    at: float                  # capture instant, epoch seconds
    payload: dict
    legacy: bool


def _window_reading(prefix, record, retained) -> "_WindowReading | None":
    """``record`` as `_pipeline_claude_usage` reads it, or None for a window
    record that is not a Claude weekly reading at a known instant.
    ``retained`` is `_retained_window_ids` of the window."""
    import _cctally_rederive
    if (not isinstance(record, dict) or record.get("t") != "obs"
            or not _cctally_rederive._is_rederivable_raw(record)):
        return None
    payload = record.get("payload") or {}
    at = _instant(payload.get("captured_at") or record.get("at"))
    if (at is None or "resets_at" not in payload
            or "weekly_percent" not in payload):
        return None
    record = _normalized_copy(
        record, prefix.cutover_claude,
        fresh=retained is not None and id(record) not in retained)
    week = _cctally_core._normalize_week_boundary_dt(
        dt.datetime.fromtimestamp(
            int(payload["resets_at"]), tz=dt.timezone.utc))
    return _WindowReading(
        observation_id=record["id"],
        account=record.get("account") or _lib_accounts.UNATTRIBUTED,
        week=int(week.timestamp()),
        at=at, payload=payload, legacy=_is_legacy_input(record))


def _window_readings(prefix):
    """The window's Claude weekly readings in journal order, streamed: a
    coordinate-backed window (#1004) is never materialized."""
    retained = _retained_window_ids(prefix.window)
    for record in prefix.window:
        reading = _window_reading(prefix, record, retained)
        if reading is not None:
            yield reading


def _detector_thresholds() -> dict:
    """The weekly detector's own drop constants."""
    import sys
    cctally = sys.modules["cctally"]
    return {
        "drop_threshold": cctally._RESET_PCT_DROP_THRESHOLD,
        "zero_floor_pct": cctally._RESET_ZERO_FLOOR_PCT,
        "zero_min_drop_pct": cctally._RESET_ZERO_MIN_DROP_PCT,
    }


def _held_record(record, basis):
    """``record``, a retained snapshot of a stale replay, as the held write
    of `_cctally_record._pipeline_claude_usage` stores it at ``basis``.

    A held write that carries another value takes the basis and keeps its raw
    fields. A held row without the payload marker is a suppression-retired
    one (#836) and is returned as it is."""
    body = record["payload"]
    try:
        raw = json.loads(body.get("payload_json") or "{}")
    except ValueError:
        raw = {}
    raw = dict(raw) if isinstance(raw, dict) else {}
    if body.get("weekly_observation_held") == 1:
        if (raw.get("weeklyObservationHeld") is not True
                or body.get("weekly_percent") == basis.weekly_pct):
            return record
    else:
        raw.update({
            "weeklyObservationHeld": True,
            "rawWeeklyPercent": body.get("weekly_percent"),
            "rawWeekStartDate": body.get("week_start_date"),
            "rawWeekEndDate": body.get("week_end_date"),
            "rawWeekStartAt": body.get("week_start_at"),
            "rawWeekEndAt": body.get("week_end_at"),
        })
    raw["weeklyPercent"] = basis.weekly_pct
    return {**record, "payload": {
        **body, "weekly_percent": basis.weekly_pct,
        "weekly_observation_held": 1,
        "payload_json": json.dumps(raw, separators=(",", ":"))}}


def _retained_window_keys(effective) -> dict:
    """``{account: {five-hour window key: raw reset epochs}}`` over the active
    snapshots, block openings and block closes (#1238 D6)."""
    out: dict = {}
    for record in effective.values():
        body = (record or {}).get("payload") or {}
        if body.get("kind") not in (
                "snapshot_accept", "five_hour_block_open",
                "five_hour_block_close"):
            continue
        key = body.get("five_hour_window_key")
        reset = _instant(body.get("five_hour_resets_at"))
        if key is not None and reset is not None:
            out.setdefault(
                body.get("account_key") or _lib_accounts.UNATTRIBUTED, {}
            ).setdefault(int(key), set()).add(int(reset))
    return out


def _retained_resets(prefix, effective):
    """The retained in-place weekly resets (#1238 D3), as ``(unlinked,
    origins)``, each by ``(account, week end epoch)``.

    ``unlinked`` lists the ones without an origin observation. ``origins``
    maps the reading a reset names as its origin to the reset's id. A
    boundary-shift reset, whose old week end is not its effective instant,
    stands for no drop."""
    unlinked: dict = {}
    origins: dict = {}
    for record in prefix.resets:
        if record["id"] not in effective:
            continue
        event = _normalized_copy(record, prefix.cutover_claude)
        body = event["payload"]
        week = _instant(body.get("new_week_end_at"))
        moment = _instant(body.get("effective_reset_at_utc"))
        if (week is None or moment is None
                or _instant(body.get("old_week_end_at")) != moment):
            continue
        key = (body.get("account_key") or _lib_accounts.UNATTRIBUTED,
               int(week))
        if body.get("origin_observation_id"):
            origins.setdefault(key, {})[
                body["origin_observation_id"]] = event["id"]
        elif (_instant(body.get("detected_at_utc")) is not None
                and body.get("observed_pre_credit_pct") is not None):
            unlinked.setdefault(key, []).append(event)
    return unlinked, origins


def _week_drops(readings, unlinked, origins, effective, thresholds):
    """The `_OriginPlan` ``drops``, ``named_resets`` and ``due_resets`` of one
    account-week (#1238 D3).

    ``readings`` are the week's non-stale readings as ``(id, instant,
    percent)`` in journal order; ``unlinked`` and ``origins`` are the week's
    entries of `_retained_resets`. A drop lasts until the next one starts,
    whatever is used in between: the detector may still compare with a row
    from before the drop, and any reading of the drop then looks like a new
    fall."""
    readings = sorted(readings, key=lambda item: item[1])
    starts = _lib_record.weekly_drop_starts(
        [item[2] for item in readings], **thresholds)
    bounds = [0, *starts, len(readings)]
    parts = [readings[a:b] for a, b in zip(bounds, bounds[1:])]
    linked: dict = {}          # part number -> reset ids without an origin
    for event in unlinked:
        body = event["payload"]
        detected = _instant(body["detected_at_utc"])
        hour = _instant(body["effective_reset_at_utc"])
        pre = float(body["observed_pre_credit_pct"])
        # The drop the latest reading at the reset's detection belongs to.
        last = sum(1 for item in readings if item[1] <= detected) - 1
        number = sum(1 for start in starts if start <= last)
        if (number > 0
                and any(abs(item[2] - pre) <= 1.0 + _lib_record.PCT_EPSILON
                        for item in parts[number - 1])
                and any(item[1] <= detected and item[1] // 3600 * 3600 == hour
                        for item in parts[number])):
            linked.setdefault(number, []).append(event["id"])
    drops: dict = {}
    for number, part in enumerate(parts):
        if not part:
            continue
        stands = [*linked.get(number, ()),
                  *(origins[item[0]] for item in part if item[0] in origins)]
        drop = _Drop(
            first=part[0][0],
            peak=(max(item[2] for item in parts[number - 1])
                  if number else None),
            reset=next((event_id for event_id in linked.get(number, ())
                        if effective[event_id] is not None), None),
            decided=bool(stands))
        drops.update((item[0], drop) for item in part)
    named: dict = {}
    due: dict = {}
    for index, item in enumerate(readings):
        record = effective.get(origins.get(item[0]))
        if record is None:
            continue
        named[item[0]] = record["id"]
        detected = _instant(record["payload"].get("detected_at_utc"))
        at = next((later[0] for later in readings[index:]
                   if detected is not None and later[1] >= detected), item[0])
        due.setdefault(at, []).append(record["id"])
    return drops, named, due


def _origin_plan(prefix, effective, reviewed) -> _OriginPlan:
    """The plan of one round that starts from the journal's origin.
    ``reviewed`` is `_reviewed_dispositions`: an observation it names is never
    classified, and one it holds is no weekly evidence either, as in the
    replay (a retraction is journaled as a hold)."""
    thresholds = _detector_thresholds()
    unlinked, origins = _retained_resets(prefix, effective)
    window_keys = _retained_window_keys(effective)
    # The weeks some retained reset belongs to: [(id, instant, percent)].
    tracks: dict = {key: [] for key in (*unlinked, *origins)}
    folds: dict = {}
    for reading in _window_readings(prefix):
        payload = reading.payload
        reset = _instant(payload.get("five_hour_resets_at"))
        planned = payload.get("five_hour_window_key")
        if not reading.legacy and reset is not None and type(planned) is int:
            # Known from the start, so the choice does not change once this
            # reading's own snapshot is journaled.
            window_keys.setdefault(reading.account, {}).setdefault(
                planned, set()).add(int(reset))
        disposition = reviewed.get(reading.observation_id)
        if disposition == "hold":
            continue
        key = (reading.account, reading.week)
        fold = folds.get(key)
        if fold is None:
            fold = folds[key] = _lib_record.StaleWeeklyReplayFold(**thresholds)
        five_hour = payload.get("five_hour_percent")
        fold.offer(_lib_record.WeeklyReading(
            observation_id=reading.observation_id, at=reading.at,
            provider=payload.get("source") == "api",
            weekly_pct=float(payload["weekly_percent"]),
            five_hour_pct=None if five_hour is None else float(five_hour),
            five_hour_reset=None if reset is None else int(reset),
            holdable=reading.legacy and disposition is None))
        if key in tracks:
            tracks[key].append((reading.observation_id, reading.at,
                                float(payload["weekly_percent"])))
    holds: dict = {}
    overlays: dict = {}
    overlay_weeks: dict = {}
    for key, fold in folds.items():
        for observation_id, basis in fold.finish().items():
            holds[observation_id] = basis
            event_id = _SNAPSHOT_ID_PREFIX + observation_id
            record = effective.get(event_id)
            if record is not None:
                overlays[event_id] = _held_record(record, basis)
                overlay_weeks[event_id] = key
    drops: dict = {}
    named: dict = {}
    due: dict = {}
    for key, readings in tracks.items():
        for whole, week in zip((drops, named, due), _week_drops(
                [item for item in readings if item[0] not in holds],
                unlinked.get(key, ()), origins.get(key, {}), effective,
                thresholds)):
            whole.update(week)
    return _OriginPlan(
        holds=holds, overlays=overlays, overlay_weeks=overlay_weeks,
        drops=drops, named_resets=named, due_resets=due,
        window_keys=window_keys,
        recorded=frozenset(
            event_id for event_id in prefix.legacy_origins
            if event_id.startswith(_SNAPSHOT_ID_PREFIX)
            and effective.get(event_id) is not None),
        history=frozenset(prefix.legacy_origins))


def _gap_inputs(by_input, selection, legacy) -> frozenset:
    """The inputs with a derived decision no admitted decision answers,
    previous-release inputs (``legacy``) excepted. Only the with-gap /
    without-gap comparison, never an absent id alone, says what a gap
    owes."""
    return frozenset(
        index for index, derived in by_input.items()
        if index not in legacy
        and any(_lib_rederive._is_owned_event(event)
                and event["id"] not in selection.by_id
                for event in derived))


def _complete_window(base, tmp, start, target, boundary, round_index, *,
                     owed=frozenset(), from_origin=False,
                     pricing_answer="not-newer") -> bool:
    """Plan and journal one round. Returns whether anything was appended.

    Three replays from the predecessor, each keeping the projection on the
    retained decisions (`_journal.ScratchRetention`): one over every input
    finds the gap; one without the gap is the reference; one with the gap
    holds the fresh candidate only where it differs from the reference, so a
    gap's effect reaches its descendants while every unaffected decision
    stays the retained one. Their difference is the causal suffix.

    ``from_origin`` (#1238): no trusted frontier exists, so the window is the
    whole retained journal and the replays follow one `_OriginPlan`."""
    _lib_rebuild_progress.phase("completion:read", round=round_index)
    prefix = _read_prefix(start, target, boundary)
    if prefix.cutover_claude is _journal._CUTOVER_UNSEEN:
        prefix.cutover_claude = _journal._resolve_cutover_for_rebuild(
            _journal._CUTOVER_UNSEEN, target, _journal.list_segments(),
            {"lines": 0, "bytes": 0, "decodes": 0}, boundary=boundary)
    elif prefix.cutover_claude is None:
        prefix.cutover_claude = _lib_accounts.UNATTRIBUTED
    _install_window_normalizer(prefix, prefix.cutover_claude)
    accumulators: dict = {}
    selection = _lib_journal.resolve_effective_events(
        prefix.slots, protocol_prefix_evidence=tuple(prefix.evidence),
        accumulators=accumulators)
    # #1040 (spec §5.1): the #884 lineage, built exactly as `db rederive`
    # builds it; the fold is released before the replays.
    lineage = _lib_rederive.build_five_hour_lineage(
        accumulators.pop("fold"), selection=selection,
        physical_revisions=prefix.excluded_revisions)
    del accumulators
    # Inert (incomplete or tainted) batch actions of OTHER families still
    # occupy their revision: a later retry of that batch must not collide.
    for record in prefix.slots:
        if (isinstance(record, dict) and record.get("t") == "correction"
                and record.get("batch") not in selection.completed_batches
                and prefix.batch_family.get(record.get("batch")) != FAMILY):
            _bump(prefix.inert_revisions, record)
    reviewed = _reviewed_dispositions(prefix.slots)
    held_ids = frozenset(observation_id for observation_id, disposition
                         in reviewed.items() if disposition == "hold")
    effective = _effective_records(selection)
    origin = (_origin_plan(prefix, effective, reviewed)
              if from_origin else None)

    legacy = _legacy_decided_inputs(prefix)

    with _cache_read_view() as cache_conn:
        _lib_rebuild_progress.phase("completion:replay-all", round=round_index)
        _events, by_input = _replay(
            base, tmp, f"all-{round_index}.db", prefix, held_ids, cache_conn,
            effective=effective, pricing_answer=pricing_answer,
            retention=_retention(effective, prefix, owed, legacy=legacy,
                                 origin=origin))
        decided = _legacy_decided_inputs(
            prefix, by_input, by_instant=from_origin)
        while from_origin and any(
                (event.get("payload") or {}).get("kind") == "week_reset"
                and event["id"] not in selection.by_id
                for index in decided - legacy
                for event in by_input[index]):
            # #1238 D4: this replay applied a reset the later ones withhold,
            # because its input turned out to be history, and it keyed every
            # crossing after it to that reset. Replay again with the larger
            # set, which only grows.
            legacy = decided
            _events, by_input = _replay(
                base, tmp, f"all-{round_index}-{len(legacy)}.db", prefix,
                held_ids, cache_conn, effective=effective,
                pricing_answer=pricing_answer,
                retention=_retention(effective, prefix, owed, legacy=legacy,
                                     origin=origin))
            decided = legacy | _legacy_decided_inputs(
                prefix, by_input, by_instant=True)
        legacy = decided
        gap = _gap_inputs(by_input, selection, legacy)
        if not gap:
            return False
        _lib_rebuild_progress.phase(
            "completion:replay-without", round=round_index)
        # #1004: only the events are kept. A discarded `by_input` bound to a
        # local would stay alive through the next replay (≈ 24 MB at 195 k
        # inputs, measured by T11's residual census).
        events_a = _replay(
            base, tmp, f"without-{round_index}.db", prefix, held_ids,
            cache_conn, skip=gap, effective=effective,
            pricing_answer=pricing_answer,
            retention=_retention(effective, prefix, owed, legacy=legacy,
                                 origin=origin))[0]
        reference: dict = {}
        for event in events_a:
            reference.setdefault(
                event["id"], _lib_journal.event_content_hash(event))
        _lib_rebuild_progress.phase(
            "completion:replay-with", round=round_index)
        events_b, by_input = _replay(
            base, tmp, f"with-{round_index}.db", prefix, held_ids, cache_conn,
            effective=effective, pricing_answer=pricing_answer,
            retention=_retention(effective, prefix, owed, legacy=legacy,
                                 reference=reference, origin=origin))
        # #1238 D5: what a completion journaled and an input an older release
        # decided derives again. No replay takes that candidate, so it
        # replaces nothing either.
        settled = frozenset() if not from_origin else frozenset(
            event["id"] for index in legacy
            for event in by_input.get(index, ())
            if event["id"] not in prefix.legacy_origins)
        del by_input
    with_gap = _owned_by_id(events_b)
    without_gap = _owned_by_id(events_a)
    if from_origin:
        # #1238 D5: an id an earlier completion or a reviewed correction
        # retired is never planned again, as no replay materialized it.
        for event_id, record in effective.items():
            if record is None:
                with_gap.pop(event_id, None)
                without_gap.pop(event_id, None)

    def physical_of(event_id):
        selected = selection.by_id.get(event_id)
        return [rev for rev in (
            prefix.excluded_revisions.get(event_id),
            prefix.inert_revisions.get(event_id),
            None if selected is None else selected.rev,
        ) if rev is not None]

    def current_of(event_id):
        selected = selection.by_id.get(event_id)
        return (selected.record if selected is not None
                and selected.status == "active" else None)

    acted = frozenset(
        event_id for event_id in set(with_gap) | set(without_gap)
        if not (event_id in with_gap and event_id in without_gap
                and _lib_rederive._semantic_event(with_gap[event_id])
                == _lib_rederive._semantic_event(without_gap[event_id])))
    # #1238 D5: a completion from the origin exposes more inputs as gaps, and
    # for that it retires nothing an older release journaled, and no reset,
    # snapshot or weekly cost whoever journaled it. A gap whose decision both
    # replays derive alike repeats on every rebuild, and would otherwise
    # remove some of what the rebuild before it added.
    kept = frozenset() if not from_origin else frozenset(
        prefix.legacy_origins).union(
            event_id for event_id, item in selection.by_id.items()
            if item.status == "active"
            and (item.record.get("payload") or {}).get("kind") in (
                "week_reset", "snapshot_accept", "weekly_cost_snapshot"))
    retirements = []
    for event_id in sorted(acted):
        if event_id in kept:
            continue
        current = current_of(event_id)
        if (event_id not in with_gap and current is not None
                and (current.get("payload") or {}).get("kind")
                in _lib_rederive._LINEAGE_KINDS):
            retirements.append({"action": "tombstone", "id": event_id,
                                "rev": max(physical_of(event_id)) + 1,
                                "at": str(current["at"]), "payload": None})
    five_hour_current = {
        event_id: item.record for event_id, item in selection.by_id.items()
        if item.status == "active" and item.record is not None
        and (item.record.get("payload") or {}).get("kind")
        in _lib_rederive._LINEAGE_KINDS}
    physical = {}
    for event_id in set(five_hour_current) | set(with_gap) | set(without_gap):
        revisions = physical_of(event_id)
        if revisions:
            physical[event_id] = max(revisions)
    # #1040 (spec §5): closed five-hour money stays frozen. The planner owns
    # every five-hour id of a touched non-OPEN block; today's per-id path
    # keeps every other id, retirements included.
    plan = _lib_rederive.plan_completion_five_hour(
        current=five_hour_current, with_gap=with_gap,
        without_gap=without_gap, acted=acted, physical=physical,
        selection=selection, lineage=lineage, retirements=retirements)
    del lineage, five_hour_current

    plain: list = []
    actions: list = []

    def append_desired(event_id, desired):
        """The binding append policy for one desired record (spec §5.5)."""
        current = current_of(event_id)
        if (current is not None and _lib_rederive._semantic_event(current)
                == _lib_rederive._semantic_event(desired)):
            return  # an admitted identical decision: nothing
        physical = physical_of(event_id)
        if not physical:
            plain.append(desired)
            return
        actions.append({"action": "replace", "id": event_id,
                        "rev": max(physical) + 1,
                        "at": str(desired["at"]),
                        "payload": dict(desired.get("payload") or {})})

    overlays = {} if origin is None else origin.overlays
    if overlays:
        # #1238 D2: a stale replay's snapshot becomes a held one, only in an
        # account-week the gap touches.
        retained = _retained_window_ids(prefix.window)
        touched = {(reading.account, reading.week) for reading in (
            _window_reading(prefix, prefix.window[index], retained)
            for index in gap) if reading is not None}
        for event_id in sorted(overlays):
            if origin.overlay_weeks[event_id] in touched:
                append_desired(event_id, overlays[event_id])

    for event_id in sorted(set(with_gap) | set(without_gap)
                           | set(plan.targets)):
        if origin is not None and (
                event_id in overlays or event_id in origin.recorded):
            continue
        if event_id in plan.targets:
            append_desired(event_id, plan.targets[event_id])
            continue
        if event_id in plan.handled:
            continue
        desired = with_gap.get(event_id)
        if event_id not in acted:
            # Not caused by the gap: an unrelated difference against the
            # journal (a repricing, a previous release's input the current
            # pipeline extends) is never acted on.
            continue
        current = current_of(event_id)
        if desired is None:
            if current is not None and event_id not in kept:
                actions.append({"action": "tombstone", "id": event_id,
                                "rev": max(physical_of(event_id)) + 1,
                                "at": str(current["at"]), "payload": None})
            continue
        if current is not None:
            if event_id in settled:
                continue
            desired = _lib_rederive._preserve_non_derivable_state(
                current, desired)
        append_desired(event_id, desired)

    records: list = []
    if actions:
        digest = hashlib.sha256(json.dumps(
            actions, sort_keys=True, separators=(",", ":"),
            ensure_ascii=False).encode("utf-8")).hexdigest()
        batch_id = f"{FAMILY}:{digest}"
        if batch_id not in selection.completed_batches:
            batch_id = _lib_journal.revision_batch_id(
                batch_id, prefix.begins.get(batch_id, ()))
        if batch_id not in selection.completed_batches:
            records.extend(_lib_journal.make_correction_batch(
                batch_id=batch_id, family=FAMILY,
                # An interrupted earlier attempt's `at`, so the retry's lines
                # are byte-identical and the selector keeps each once.
                at=str(prefix.begin_at.get(batch_id) or _iso_now()),
                actions=actions))
    # Derivation order of each id's first with-gap candidate (the one
    # `_owned_by_id` keeps), so a planner target sorts where its id was
    # derived, exactly like the candidate it stands for.
    order: dict = {}
    for index, event in enumerate(events_b):
        order.setdefault(event.get("id"), index)
    plain.sort(key=lambda event: order.get(event.get("id"), 0))
    records.extend(plain)
    if not records:
        return False
    _lib_rebuild_progress.phase(
        "completion:append", round=round_index, records=len(records))
    _journal.append_records(records)
    return True
