"""Antigravity quota: the detached worker and the CLI drain (#1145 S2 §6.4).

The status-line receiver (``bin/_lib_antigravity_statusline.py``) publishes
self-verifying receipts into ``<data dir>/antigravity-quota/spool/`` and wakes
this module's worker through ``request_worker`` (spawn admission, §6.4 steps
1–3). The worker, ``cctally _antigravity-quota-worker --registration R``, is
dispatched by ``bin/cctally`` before the legacy data-directory migration, with
no update check, telemetry or banner, under a bounded ``process`` authority.

One *life* of the worker:

1. re-check authorization (the manifest names ``R`` in ``committed``,
   ``draining`` or ``pending-uninstall``; the data directory is outside every
   protected root) before any write;
2. wait for ``quota.lease`` with a blocking ``flock`` while it still holds the
   inherited ``spawn.lock`` token, and close the token only once it owns the
   lease — so a lease holder always has a successor waiting behind it;
3. record ``life_started``, then run the quota leg (append, fold, settle) and,
   when requested, the budget leg, until no work is owed, retrying a leg that
   made no progress after 1, 2, 4 and 8 s;
4. exit through the protocol: take ``publish.lock`` exclusively (so every
   receiver between its pre-wake and its rename finishes), re-scan once, then
   release the lease and the lock. At the 45-s cap, or when the 60-s watchdog
   fires, it hands off to a successor through the token instead.

Five consecutive lives without progress stop the chain (R-10); a newer
publication or a CLI drain restarts it.

The settlement step (``settle_quota``) claims quota thresholds journal-first
(spec §6.12): it folds through a pinned frontier, evaluates the arming and
terminal decisions, appends them through ``append_records_if_clear``, records
``pending_decision`` and delivers only the committed ``alerted`` winners. The
budget leg (``budget_leg``, under ``budget.lease``) reads the Antigravity
budget status and claims its proven thresholds the same way
(``settle_budget_claims``, under ``config_writer_lock``), with spacing,
backoff and abandonment per request (spec §6.4).

Test seam: the hidden ``CCTALLY_TEST_AGQ_BARRIER`` names a directory (like
``CCTALLY_AS_OF`` it is not in ``--help``). When it is unset every seam call
returns at once. When it is set, a step ``S`` pauses the first process that
renames ``hold.S`` to ``held.S.<pid>`` until the test removes that file,
``events.jsonl`` receives one line per life event, and ``timing.json`` may
shorten the cap, the watchdog and the retry delays.
"""
from __future__ import annotations

import bisect
import dataclasses
import datetime as dt
import fcntl
import json
import os
import pathlib
import re
import sys
import threading
import time

import _cctally_antigravity_resets as AR
import _lib_antigravity_paths as P
import _lib_antigravity_quota as Q
import _lib_antigravity_resets as R


#: A life takes work for at most this long (spec §6.4).
LIFE_CAP_S = 45.0
#: The watchdog hands off and ends the process at this age (spec §6.4).
WATCHDOG_S = 60.0
#: No-progress retries, at most four within one life (spec §6.4 step 4).
RETRY_DELAYS_S = (1.0, 2.0, 4.0, 8.0)
#: Consecutive stalled lives that stop the chain (spec §6.4, R-10).
STALL_LIMIT = 5
#: One append batch (spec §6.4 step 1).
BATCH_MAX_RECEIPTS = 500
BATCH_MAX_BYTES = 8 << 20
#: ``run_stats_ingest`` bound (spec §6.4 step 2).
INGEST_TIMEOUT_S = 2.0
#: A receipt file larger than this is rejected unread.
RECEIPT_MAX_BYTES = 1 << 20
#: A receiver's temporary publication file older than this is abandoned: a
#: receiver exits by 4.0 s, so only a receiver killed from outside leaves one.
STALE_PUBLICATION_S = 300.0
#: A CLI drain repeats steps 1–2 for at most this long once it owns the lease.
CLI_DRAIN_BUDGET_S = 10.0
#: The manifest states a worker accepts (spec §6.4 worker entry).
WORKER_STATES = frozenset({"committed", "draining", "pending-uninstall"})
#: How many times a state update retries its 50-ms ``state.lock`` bound.
_STATE_ATTEMPTS = 20

ENV_TEST_BARRIER = "CCTALLY_TEST_AGQ_BARRIER"


# ── results ───────────────────────────────────────────────────────────────

@dataclasses.dataclass
class QuotaLegResult:
    """One pass of the quota leg (spec §6.4 steps 1–3)."""

    progressed: bool
    applied_through: "tuple | None"
    appended_through: "tuple | None"
    blocked_by: object = None
    appended: int = 0
    rejected: int = 0
    folded: int = 0
    settled: bool = False


@dataclasses.dataclass
class SettleResult:
    """One settlement (spec §6.12): the applied coordinate it covered."""

    settled_through: "tuple | None"
    claimed: int = 0
    dispatched: int = 0
    blocked_by: object = None


# ── the test seam (zero cost when the environment variable is unset) ─────

def _seam_dir() -> "pathlib.Path | None":
    raw = os.environ.get(ENV_TEST_BARRIER)
    return pathlib.Path(raw) if raw else None


def _seam_step(step: str, until_mono: "float | None" = None) -> None:
    base = _seam_dir()
    if base is None:
        return
    mine = base / ("held.%s.%d" % (step, os.getpid()))
    try:
        os.rename(base / ("hold." + step), mine)
    except OSError:
        return
    _seam_event("held", step=step)
    deadline = until_mono if until_mono is not None else time.monotonic() + 120.0
    while os.path.exists(mine) and time.monotonic() < deadline:
        time.sleep(0.01)


def _seam_event(kind: str, **fields) -> None:
    base = _seam_dir()
    if base is None:
        return
    line = dict(fields, kind=kind, pid=os.getpid(), wall=time.time())
    try:
        fd = os.open(base / "events.jsonl", os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    except OSError:
        return
    try:
        os.write(fd, (json.dumps(line, default=str) + "\n").encode("utf-8"))
    finally:
        os.close(fd)


def _seam_timing() -> dict:
    base = _seam_dir()
    if base is None:
        return {}
    obj = P.read_json_file(base / "timing.json")
    return obj if isinstance(obj, dict) else {}


# ── small helpers ─────────────────────────────────────────────────────────

def _cctally_path() -> str:
    """The ``cctally`` beside this module, as reached (not its realpath, so
    a brew ``opt`` path stays stable)."""
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "cctally")


def _update_state(data_dir, fn) -> "dict | None":
    """``update_state`` retried over its 50-ms bound; None when still busy."""
    for _ in range(_STATE_ATTEMPTS):
        try:
            return P.update_state(data_dir, fn)
        except P.StateBusy:
            continue
        except OSError:
            return None
    return None


def _coord(value) -> "tuple | None":
    if value is None:
        return None
    if isinstance(value, tuple):
        value = list(value)
    return P.coordinate(value)


def _describe_block(block) -> "str | None":
    if block is None:
        return None
    if isinstance(block, str):
        return block
    lock = getattr(block, "lock", None)
    if lock is not None:
        return "%s:%s" % (lock, getattr(block, "mode", "?"))
    return type(block).__name__


def _receipt_files(directory: pathlib.Path) -> "list[str]":
    try:
        names = os.listdir(directory)
    except OSError:
        return []
    return sorted(n for n in names if n.endswith(".json") and not n.startswith("."))


def _newest_receipt_name(base: pathlib.Path) -> str:
    names = _receipt_files(base / P.SPOOL) + _receipt_files(base / P.APPENDED)
    return max(names) if names else ""


def _manifest(data_dir) -> dict:
    obj = P.read_json_file(P.manifest_path(data_dir))
    return obj if isinstance(obj, dict) else {}


def _guarded(data_dir, manifest: dict) -> bool:
    """True when the data directory, or a state directory a quota writer
    would write, lies inside a protected root (spec §6.1)."""
    home = os.environ.get("HOME") or os.path.expanduser("~")
    roots = P.protected_roots(os.environ, home, manifest.get("cli_root") or None)
    return P.inside_protected(data_dir, roots) or any(
        P.inside_protected(d, roots) for d in P.state_write_dirs(data_dir))


def _budget_configured(data_dir) -> bool:
    """``budget.antigravity.amount_usd`` present in the raw config (§6.4)."""
    config = P.read_json_file(pathlib.Path(os.fspath(data_dir)) / P.CONFIG)
    budget = config.get("budget") if isinstance(config, dict) else None
    vendor = budget.get("antigravity") if isinstance(budget, dict) else None
    return isinstance(vendor, dict) and vendor.get("amount_usd") is not None


def _sweep_stale_publications(base: pathlib.Path, now_wall: float) -> None:
    """Remove a ``.pub-*.tmp`` a receiver killed from outside left behind.

    A receiver ends by 4.0 s (``os._exit``), so a temporary file older than
    ``STALE_PUBLICATION_S`` belongs to no live publication; a stopped
    receiver that resumes later only fails its rename."""
    try:
        entries = list(os.scandir(base))
    except OSError:
        return
    for entry in entries:
        if not (entry.name.startswith(".pub-") and entry.name.endswith(".tmp")):
            continue
        try:
            if now_wall - entry.stat(follow_symlinks=False).st_mtime > STALE_PUBLICATION_S:
                os.unlink(entry.path)
        except OSError:
            continue


# ── the quota leg (spec §6.4 steps 1–3) ───────────────────────────────────

def _append_batch(data_dir, base: pathlib.Path, registration: "str | None",
                  deadline_mono: float) -> "tuple[int, int, object]":
    """Step 1. Returns ``(appended, rejected, blocked_by)``."""
    if not registration:
        return 0, 0, None
    spool = base / P.SPOOL
    batch, total, rejected = [], 0, 0
    for name in _receipt_files(spool):
        if len(batch) >= BATCH_MAX_RECEIPTS or time.monotonic() >= deadline_mono:
            break
        path = spool / name
        try:
            size = os.lstat(path).st_size
        except OSError:
            continue
        if batch and total + size > BATCH_MAX_BYTES:
            break
        reason, receipt = None, None
        if size > RECEIPT_MAX_BYTES:
            reason = "oversize"
        else:
            receipt = P.read_json_file(path, limit=RECEIPT_MAX_BYTES)
            if not isinstance(receipt, dict) or not Q.validate_receipt(receipt):
                reason = "invalid_receipt"
            elif receipt.get("registration_id") != registration:
                reason = "foreign_registration"
            elif name != P.spool_name(receipt["captured_at"], receipt["receipt_id"]):
                reason = "name_mismatch"
        if reason is not None:
            P.append_rejected(data_dir, name=name, size=size, reason=reason,
                              now_wall=time.time())
            try:
                os.unlink(path)
            except OSError:
                pass
            rejected += 1
            continue
        batch.append((name, receipt))
        total += size
    if not batch:
        return 0, rejected, None
    import _cctally_journal as jr
    import _lib_journal as jl
    try:
        end = jr.append_records([jl.make_antigravity_receipt_obs(r) for _, r in batch])
    except Exception as exc:  # noqa: BLE001 — an unappended batch stays in spool
        return 0, rejected, "append:%s" % type(exc).__name__
    end = _coord(end)
    budget = _budget_configured(data_dir)

    def advance(state):
        current = _coord(state.get("appended_through"))
        if end is not None and (current is None or end > current):
            state["appended_through"] = list(end)
        if budget:
            state["budget_request"] = int(state.get("budget_request") or 0) + 1
        return state

    if _update_state(data_dir, advance) is None:
        # Without the recorded coordinate a renamed file could lie past
        # ``appended_through``; leave the batch in spool to be appended again
        # (an exact duplicate the fold ignores).
        return len(batch), rejected, "state:busy"
    _seam_step("before_rename")
    for name, _receipt in batch:
        try:
            os.replace(spool / name, base / P.APPENDED / name)
        except OSError:
            continue
    return len(batch), rejected, None


def _fold(deadline_mono: float) -> "tuple[tuple | None, object]":
    """Step 2: ``run_stats_ingest(mode="authoritative", timeout_s=2)``."""
    import _cctally_journal as jr
    bound = float(_seam_timing().get("ingest_timeout_s", INGEST_TIMEOUT_S))
    timeout = max(0.05, min(bound, deadline_mono - time.monotonic()))
    try:
        result = jr.run_stats_ingest(mode="authoritative", timeout_s=timeout)
    except Exception as exc:  # noqa: BLE001 — no progress; the life retries
        return None, "ingest:%s" % type(exc).__name__
    if result.error is not None:
        return None, "ingest:%s" % type(result.error).__name__
    if not result.ran:
        return None, _describe_block(result.blocked_by) or "ingest:not_ran"
    return _coord(result.applied_through), _describe_block(result.blocked_by)


def _folded_ids(conn, receipt_ids) -> "set[str]":
    found = set()
    for rid in receipt_ids:
        if conn.execute("SELECT 1 FROM antigravity_quota_frames WHERE receipt_id = ?",
                        (rid,)).fetchone() is not None:
            found.add(rid)
    return found


@dataclasses.dataclass(frozen=True)
class SettleRecord:
    """One journal record that settlement decides from: a folded receipt, or
    a correction of a reset (#1260)."""

    position: "tuple[str, int]"
    receipt_id: "str | None"
    reset_id: "str | None" = None


def _settle_records(conn, settled: "tuple | None", applied: tuple) -> "list[SettleRecord]":
    """The receipts and corrections whose start coordinates lie in
    ``[settled, applied)``, in journal order (spec §6.4 step 3), sought
    through ``idx_antigravity_quota_frames_coordinate`` (amendment A1)."""
    low = ("", -1) if settled is None else (str(settled[0]), int(settled[1]))
    span = (low[0], low[1], str(applied[0]), int(applied[1]))
    records = [SettleRecord((segment, int(offset)), str(rid)) for segment, offset, rid
               in conn.execute(
        "SELECT journal_segment, journal_offset, receipt_id FROM antigravity_quota_frames "
        "WHERE (journal_segment, journal_offset) >= (?, ?) "
        "AND (journal_segment, journal_offset) < (?, ?)", span)]
    records += [SettleRecord((segment, int(offset)), None, str(rid)) for segment, offset, rid
                in conn.execute(
        "SELECT journal_segment, journal_offset, reset_id "
        "FROM antigravity_quota_reset_corrections "
        "WHERE (journal_segment, journal_offset) >= (?, ?) "
        "AND (journal_segment, journal_offset) < (?, ?)", span)]
    return sorted(records, key=lambda r: (r.position, r.receipt_id or ""))


def quota_leg(data_dir, *, deadline_mono: float, settle: bool) -> QuotaLegResult:
    """One pass of the quota leg, holding ``quota.lease`` (spec §6.4).

    1. Append up to 500 receipts or 8 MiB from ``spool/`` in
       ``(captured_at, receipt_id)`` order; an invalid one gets a
       ``rejected.log`` line and is deleted. Record ``appended_through`` (and
       the budget request) in one state update, then move each file into
       ``spool/appended/``.
    2. Fold with ``run_stats_ingest(mode="authoritative", timeout_s=2)`` and
       delete each ``appended/`` file whose receipt is now folded.
    3. With ``settle``, once ``applied_through >= appended_through``, settle
       the receipts and corrections that start in ``[settled_through, applied_through)``.
    """
    data_dir = pathlib.Path(os.fspath(data_dir))
    base = P.state_dir(data_dir)
    _sweep_stale_publications(base, time.time())
    registration = _manifest(data_dir).get("registration_id")
    appended, rejected, blocked = _append_batch(
        data_dir, base, registration if isinstance(registration, str) else None,
        deadline_mono)
    applied, fold_block = _fold(deadline_mono)
    blocked = blocked or fold_block
    state = P.read_state(data_dir)
    appended_through = _coord(state.get("appended_through"))
    result = QuotaLegResult(progressed=bool(appended or rejected), applied_through=applied,
                            appended_through=appended_through, blocked_by=blocked,
                            appended=appended, rejected=rejected)
    if applied is None:
        return result
    covered = appended_through is None or applied >= appended_through
    if not covered and blocked is None:
        result.blocked_by = "prefix_stop"
    import _cctally_core as core
    try:
        conn = core.open_db()
    except Exception as exc:  # noqa: BLE001
        result.blocked_by = result.blocked_by or "open:%s" % type(exc).__name__
        return result
    try:
        pending = {}
        for name in _receipt_files(base / P.APPENDED):
            parsed = P.parse_spool_name(name)
            if parsed is not None:
                pending[parsed[1]] = name
        folded = _folded_ids(conn, pending)
        for rid, name in pending.items():
            if rid in folded:
                drop = True
            elif covered:
                # The fold read this receipt and excluded it (spec §6.5):
                # keeping it would owe work forever.
                P.append_rejected(data_dir, name=name, size=0, reason="fold_excluded",
                                  now_wall=time.time())
                drop = True
            else:
                drop = False
            if drop:
                try:
                    os.unlink(base / P.APPENDED / name)
                    result.folded += 1
                except OSError:
                    pass
        result.progressed = result.progressed or result.folded > 0
        if settle and covered:
            settled = _coord(state.get("settled_through"))
            if settled is None or applied > settled:
                _seam_step("before_settle")
                records = _settle_records(conn, settled, applied)
                outcome = settle_quota(conn, data_dir, records,
                                       now=dt.datetime.now(dt.timezone.utc))
                after = _coord(P.read_state(data_dir).get("settled_through"))
                if after is not None and (settled is None or after > settled):
                    result.settled = True
                    result.progressed = True
                if outcome.blocked_by is not None:
                    result.blocked_by = outcome.blocked_by
    except Exception as exc:  # noqa: BLE001 — no progress; the life retries
        result.blocked_by = result.blocked_by or "settle:%s" % type(exc).__name__
    finally:
        conn.close()
    return result


def settle_quota(conn, data_dir, records: "list[SettleRecord]", *, now) -> SettleResult:
    """Settle the folded records (spec §6.12, journal-first) and advance
    ``settled_through`` to the applied coordinate the settlement covered.

    1. **Pin** ``F = journal_safe_high_water()`` and fold through it, so every
       record before ``F`` (a crashed pass's claim lines included) is in the
       stats index before anything is computed. While that index was not
       checked for resets (#1260), nothing is decided and nothing advances.
    2. **Compute** the arming transitions and threshold claims over the
       records from the folded state (``_evaluate_quota``, pure).
    3. **Append** them through ``append_records_if_clear(frontier=F)``, whose
       conflict is any Antigravity quota event after ``F``; a conflict
       returns to step 1 at most three times. Then record
       ``pending_decision = {end, ids}``.
    4. **Fold** through the end ``E``.
    5. **Deliver** each appended terminal event that reads ``alerted`` (it is
       the first record of its natural key: the committed winner), clear
       ``pending_decision`` and set ``settled_through``.

    A ``pending_decision`` found at the start is cleared without dispatching
    (R-8): step 1 folds its records, so they are never computed again.
    """
    import _cctally_journal as jr
    deadline = time.monotonic() + SETTLE_BOUND_S

    def drop_pending(state):
        state.pop("pending_decision", None)
        return state

    if P.read_state(data_dir).get("pending_decision") is not None:
        if _update_state(data_dir, drop_pending) is None:
            return SettleResult(settled_through=None, blocked_by="state:busy")
    config = P.read_json_file(pathlib.Path(os.fspath(data_dir)) / P.CONFIG)
    gates_on = Q.alert_gates(config) == "on"
    for _attempt in range(1 + CLAIM_RETRIES):
        pinned = jr.journal_safe_high_water()
        applied, block = _ingest_through(_coord(pinned), deadline)
        if applied is None:
            return SettleResult(settled_through=None, blocked_by=block)
        if AR.resets_pending(conn):
            return SettleResult(settled_through=None, blocked_by="resets:pending")
        plan = _evaluate_quota(conn, records, now=now, gates_on=gates_on)
        if not plan.records:
            return _finish_settlement(conn, data_dir, claimed=0, dispatched=0)
        end = jr.append_records_if_clear(
            plan.records, frontier=pinned, conflict=_is_antigravity_quota_event)
        if end is None:
            continue
        _seam_step("after_claim_append")
        ids = [record["id"] for record in plan.records]

        def pend(state, _end=list(end), _ids=ids):
            state["pending_decision"] = {"end": _end, "ids": _ids}
            return state

        _update_state(data_dir, pend)
        folded, block = _ingest_through(_coord(end), deadline)
        if folded is None:
            return SettleResult(settled_through=None, claimed=len(plan.claims),
                                blocked_by=block)
        dispatched = _deliver_quota(conn, plan, now=now)
        return _finish_settlement(conn, data_dir, claimed=len(plan.claims),
                                  dispatched=dispatched)
    return SettleResult(settled_through=None, blocked_by="claim:conflict")


def _finish_settlement(conn, data_dir, *, claimed: int, dispatched: int,
                       pending_key: str = "pending_decision") -> SettleResult:
    """Clear the pending record and advance ``settled_through`` to the stats
    cursor, in one state update."""
    import _cctally_journal as jr
    cursor = _coord(jr._read_cursor(conn))

    def advance(state):
        state.pop(pending_key, None)
        current = _coord(state.get("settled_through"))
        if cursor is not None and (current is None or cursor > current):
            state["settled_through"] = list(cursor)
        return state

    if _update_state(data_dir, advance) is None:
        return SettleResult(settled_through=None, claimed=claimed,
                            dispatched=dispatched, blocked_by="state:busy")
    return SettleResult(settled_through=cursor, claimed=claimed, dispatched=dispatched)


def _ingest_through(target: "tuple | None", deadline_mono: float,
                    ) -> "tuple[tuple | None, object]":
    """Fold until ``applied_through >= target`` (at most two ingest runs);
    ``(None, blocked_by)`` when it cannot. An ingest that ran over an empty
    journal with nothing pinned has folded everything: it returns the empty
    coordinate ``()`` (not None), so a settlement on a fresh store proceeds."""
    applied, block = None, None
    for _run in range(2):
        applied, block = _fold(deadline_mono)
        if applied is None:
            if block is None and target is None:
                return (), None
            return None, block
        if target is None or applied >= target:
            return applied, None
        if time.monotonic() >= deadline_mono:
            break
    return None, block or "prefix_stop"


def _is_antigravity_quota_event(record) -> bool:
    """The settlement's conflict: any Antigravity arming or terminal event."""
    if not isinstance(record, dict) or record.get("t") != "evt":
        return False
    payload = record.get("payload")
    return (isinstance(payload, dict)
            and payload.get("kind") in ("quota_alert_arming", "quota_threshold_event")
            and payload.get("source") == ANTIGRAVITY_SOURCE)


# ── settlement: the pure evaluation (spec §6.12) ──────────────────────────

ANTIGRAVITY_SOURCE = "antigravity"
#: A reading captured more than this after the evaluation instant is future
#: evidence and never qualifies a threshold (spec §6.12).
FUTURE_EVIDENCE_S = 60
#: Conflict retries of one settlement's claim append (spec §6.12 step 3).
CLAIM_RETRIES = 3
#: The wall bound of one settlement pass, inside the life's watchdog.
SETTLE_BOUND_S = 15.0
_RULES_INVALID_FINGERPRINT = "invalid"


@dataclasses.dataclass(frozen=True)
class _Claim:
    """One terminal decision the pass appends."""

    identity: "tuple[str, str, str]"
    cycle: "AntigravityCycle"
    threshold: int
    disposition: str
    reading: "AntigravityReading"
    record_id: str
    segment_key: str = ""
    segment: "SegmentView | None" = None  # of a window with a reset


@dataclasses.dataclass
class _SettlePlan:
    records: list = dataclasses.field(default_factory=list)
    claims: "list[_Claim]" = dataclasses.field(default_factory=list)


@dataclasses.dataclass(frozen=True)
class _CandidateFrame:
    receipt_id: str
    captured_at: dt.datetime
    gates: str
    rules: "str | None"


def _resolved_rules(cache: dict, identity: "tuple[str, str, str]", rules_text):
    """``(fingerprint, actual thresholds)`` for one identity under one
    frame's captured rule part; thresholds ``()`` with the ``invalid``
    fingerprint when the part is invalid (the reading is kept and qualifies
    nothing, spec §8)."""
    key = (identity, rules_text)
    if key in cache:
        return cache[key]
    import _lib_quota
    part = None
    try:
        part = json.loads(rules_text) if rules_text is not None else None
    except ValueError:
        part = None
    result = (_RULES_INVALID_FINGERPRINT, ())
    if isinstance(part, dict):
        try:
            import _cctally_config
            valid = _cctally_config._get_quota_alerts_config(
                {"alerts": {"enabled": True, "quota": part}})
            adapter = _adapter_identity(identity)
            rules = [_lib_quota.QuotaRule(
                source=r["source"], source_root_key=r["source_root_key"],
                logical_limit_key=r["logical_limit_key"],
                actual_thresholds=tuple(r["actual_thresholds"]),
                projected_thresholds=tuple(r["projected_thresholds"]))
                for r in valid["rules"]]
            resolved = _lib_quota.resolve_quota_rule(
                adapter, default_actual_thresholds=valid["actual_thresholds"],
                default_projected_thresholds=valid["projected_thresholds"],
                rules=rules)
            fingerprint = _lib_quota.quota_rule_fingerprint(
                adapter, resolved, global_enabled=True, quota_enabled=True)
            result = (fingerprint, tuple(sorted(resolved.actual_thresholds)))
        except Exception:  # noqa: BLE001 — an invalid part qualifies nothing
            result = (_RULES_INVALID_FINGERPRINT, ())
    cache[key] = result
    return result


def _state_instance_id(identity, window_minutes: int, fingerprint: str,
                       activated_at: str, action: str) -> str:
    """``sha256(identity, fingerprint, activated_at, action)`` (spec §6.12):
    arm, disarm and re-arm stay distinct events."""
    import hashlib
    import _lib_journal as jl
    profile_key, account_key, bucket_id = identity
    body = json.dumps([ANTIGRAVITY_SOURCE, profile_key, account_key,
                       Q.BUCKETS[bucket_id][0], bucket_id, window_minutes,
                       fingerprint, activated_at, action],
                      separators=(",", ":"), ensure_ascii=True)
    return jl.evt_id("qaa", hashlib.sha256(body.encode("ascii")).hexdigest())


def _identity_payload(identity) -> dict:
    profile_key, account_key, bucket_id = identity
    pool_id, minutes = Q.BUCKETS[bucket_id]
    return {"source": ANTIGRAVITY_SOURCE, "source_root_key": profile_key,
            "account_key": account_key, "logical_limit_key": pool_id,
            "observed_slot": bucket_id, "window_minutes": minutes}


def _arming_record(identity, fingerprint: str, activated_at: dt.datetime) -> dict:
    import _lib_journal as jl
    at = _ms(activated_at)
    minutes = Q.BUCKETS[identity[2]][1]
    return jl.make_evt(
        kind="quota_alert_arming",
        id=_state_instance_id(identity, minutes, fingerprint, at, "arm"), at=at,
        payload={**_identity_payload(identity), "rule_fingerprint": fingerprint,
                 "activated_at_utc": at, "journal_identity_version": 2})


def _disarm_record(identity, fingerprint: str, disarmed_at: dt.datetime) -> dict:
    import _lib_journal as jl
    at = _ms(disarmed_at)
    minutes = Q.BUCKETS[identity[2]][1]
    return jl.make_evt(
        kind="quota_alert_arming",
        id=_state_instance_id(identity, minutes, fingerprint, at, "disarm"), at=at,
        payload={**_identity_payload(identity), "state": "disarmed",
                 "disarmed_at_utc": at, "journal_identity_version": 2})


def terminal_event_id(row) -> str:
    """The natural-key ID of a terminal event, from its payload or its stored
    row (the Codex ``qte`` order). The id of the reset that opened the segment
    joins the key only when there is one (#1260), so every other ID stays what
    it always was."""
    import _lib_journal as jl
    parts = [row[name] for name in (
        "source", "source_root_key", "account_key", "logical_limit_key", "observed_slot",
        "window_minutes", "resets_at_utc", "threshold")]
    if row.get("segment_key"):
        parts.append(row["segment_key"])
    return jl.evt_id("qte", *parts)


def _terminal_record(identity, cycle: "AntigravityCycle", threshold: int,
                     disposition: str, reading: "AntigravityReading",
                     now: dt.datetime, *, segment_key: str = "") -> dict:
    """A terminal event under its ``terminal_event_id``; the shared applier
    keeps the first row for ``source='antigravity'``."""
    import _lib_alert_axes
    import _lib_journal as jl
    base = _identity_payload(identity)
    created = _ms(now)
    payload = {**base, "resets_at_utc": _ms(cycle.anchor), "threshold": int(threshold),
               "qualifying_kind": "actual",
               "qualifying_percent": float(reading.used_percent),
               "projected_percent": None,
               "severity": _lib_alert_axes.severity_for(int(threshold)),
               "created_at_utc": created, "disposition": disposition,
               "alerted_at": created if disposition == "alerted" else None,
               "suppressed_at": created if disposition != "alerted" else None,
               "journal_identity_version": 2}
    if segment_key:
        payload["segment_key"] = segment_key
    return jl.make_evt(kind="quota_threshold_event", id=terminal_event_id(payload),
                       at=created, payload=payload)


def _candidate_frames(conn, records, horizon: dt.datetime,
                      ) -> "dict[tuple[str, str], list[_CandidateFrame]]":
    """The records' frames by ``(profile, account)`` in capture order (a
    primary-key read each); future evidence is dropped."""
    out: "dict[tuple[str, str], list[_CandidateFrame]]" = {}
    for receipt_id in [r.receipt_id for r in records if r.receipt_id is not None]:
        row = conn.execute(
            "SELECT captured_at_utc, profile_key, account_key, alert_gates, "
            "alert_rules FROM antigravity_quota_frames WHERE receipt_id = ?",
            (receipt_id,)).fetchone()
        if row is None:
            continue
        captured = _parse_stored(row[0])
        if captured > horizon:
            continue
        out.setdefault((row[1], row[2]), []).append(
            _CandidateFrame(receipt_id, captured, row[3], row[4]))
    for frames in out.values():
        frames.sort(key=lambda f: (f.captured_at, f.receipt_id))
    return out


def _frame_before(conn, pair, first: _CandidateFrame, *, gates: "str | None" = None,
                  journaled: "tuple[str, int] | None" = None):
    """The latest frame of ``pair`` captured before ``first`` (in capture,
    receipt order), optionally only one whose gates read ``gates``, or one
    journaled before a position. Uses
    ``idx_antigravity_quota_frames_identity``."""
    profile_key, account_key = pair
    stamp = _ms(first.captured_at)
    sql = ("SELECT captured_at_utc, alert_rules FROM antigravity_quota_frames "
           "WHERE profile_key = ? AND account_key = ? AND (captured_at_utc < ? "
           "OR (captured_at_utc = ? AND receipt_id < ?))")
    params = [profile_key, account_key, stamp, stamp, first.receipt_id]
    if gates is not None:
        sql += " AND alert_gates = ?"
        params.append(gates)
    if journaled is not None:
        sql += " AND (journal_segment, journal_offset) < (?, ?)"
        params.extend(journaled)
    sql += " ORDER BY captured_at_utc DESC, receipt_id DESC LIMIT 1"
    row = conn.execute(sql, params).fetchone()
    return None if row is None else (_parse_stored(row[0]), row[1])


def _evaluate_quota(conn, records, *, now: dt.datetime, gates_on: bool) -> _SettlePlan:
    """Step 2, pure over the folded state (spec §6.12 *Gates and activation*).

    For each candidate ``(profile, account)`` and each bucket, the frames are
    walked in capture order from the folded arming row. ``now`` is pinned
    once; evidence is read at ``now + 60 s`` and a cycle is live while
    ``now < end`` (amendment A1); a qualifying reading is captured strictly
    before its cycle's end.

    - an ``off`` frame disarms an armed identity at that frame;
    - an ``on`` frame arms an unarmed one with the cutoff of the latest
      ``off`` frame before it (else the frame itself), never earlier than the
      last frame settled before this batch; thresholds the live cycle's
      readings at or before the cutoff satisfy are claimed
      ``suppressed_backfill`` first;
    - an ``on`` frame whose resolved rules differ from the identity's
      previous frame starts a new generation at that frame's capture: a
      re-arm, with the same suppression;
    - each reading of a live, credible cycle then claims every threshold it
      satisfies that has no terminal row: ``alerted`` after the cutoff,
      ``suppressed_backfill`` at or before it.

    With the worker's current config gated off, every Antigravity arming row
    is disarmed and nothing is claimed. Reads: the frames by primary key and
    by ``idx_antigravity_quota_frames_identity``; only the potentially live
    components and their neighbours through ``live_cycles``; the arming row
    by its UNIQUE natural key, and the terminal rows under every member
    reset of each live cycle at the evidence cut — a former anchor
    included, so a bridge never re-claims a threshold settled under it.

    An identity with a reset or a correction in a live window is decided
    record by record instead (``_evaluate_by_record``)."""
    plan = _SettlePlan()
    if not gates_on:
        for row in conn.execute(
                "SELECT source_root_key, account_key, observed_slot, rule_fingerprint "
                "FROM quota_alert_arming WHERE source = ? "
                "ORDER BY source_root_key, account_key, observed_slot",
                (ANTIGRAVITY_SOURCE,)):
            if row[2] in Q.BUCKETS:
                plan.records.append(_disarm_record((row[0], row[1], row[2]), row[3], now))
        return plan
    horizon = now + dt.timedelta(seconds=FUTURE_EVIDENCE_S)
    rules_cache: dict = {}
    for pair, frames in sorted(_candidate_frames(conn, records, horizon).items()):
        previous = _frame_before(conn, pair, frames[0])
        for bucket_id in Q.BUCKET_IDS:
            identity = (pair[0], pair[1], bucket_id)
            live = _windows_with_resets(conn, identity, now=now, horizon=horizon)
            if live is None:
                _evaluate_identity(conn, plan, identity, frames, previous, now=now,
                                   horizon=horizon, rules_cache=rules_cache)
            else:
                _evaluate_by_record(conn, plan, identity, records, frames, live, now=now,
                                    horizon=horizon, rules_cache=rules_cache)
    return plan


def _windows_with_resets(conn, identity, *, now, horizon) -> "tuple[int, int] | None":
    """The raw reset range of the identity's live windows, or None when no
    stored reset, a removed one included, lies in any of them."""
    resets = AR.load_resets(conn, identity)
    if not resets:
        return None
    live = [c for c in antigravity_components(
        conn, identity, horizon, lo_ms=_floor_ms(now) + 1) if now < c.end]
    times = {_floor_ms(at) for r in resets
             for at in (r.resets_at, r.previous_resets_at) if at is not None}
    if not any(c.lo_ms <= at <= c.hi_ms for c in live for at in times):
        return None
    return min(c.lo_ms for c in live), max(c.hi_ms for c in live)


def _arming_row(conn, identity) -> "tuple | None":
    """``(rule_fingerprint, activated_at_utc)`` of an armed identity."""
    profile_key, account_key, bucket_id = identity
    pool_id, minutes = Q.BUCKETS[bucket_id]
    return conn.execute(
        "SELECT rule_fingerprint, activated_at_utc FROM quota_alert_arming "
        "WHERE source = ? AND source_root_key = ? AND account_key = ? "
        "AND logical_limit_key = ? AND observed_slot = ? AND window_minutes = ?",
        (ANTIGRAVITY_SOURCE, profile_key, account_key, pool_id, bucket_id,
         minutes)).fetchone()


def _evaluate_by_record(conn, plan: _SettlePlan, identity, records, frames, live, *,
                        now, horizon, rules_cache) -> None:
    """The claims of an identity with resets (#1260 spec 5): one journal
    record at a time, each as if it had been a pass of its own, so how the
    records are split into passes changes nothing.

    After a receipt whose gate is on, every threshold that counts in a
    segment and has no row is claimed: ``alerted`` when it did not count
    before that receipt and its crossing reading lies after the cutoff, else
    ``suppressed_backfill``. A correction, and a receipt whose gate is off,
    claims nothing; what counts because of it is suppressed later. The
    arming rules are those of ``_evaluate_identity`` over the same prefix."""
    profile_key, account_key, bucket_id = identity
    pool_id, minutes = Q.BUCKETS[bucket_id]
    pair = (profile_key, account_key)
    by_receipt = {frame.receipt_id: frame for frame in frames}
    events, corrections = AR.stored(conn, identity)
    corrected = {(c.position, c.reset_id) for c in corrections}
    steps = [r for r in records if r.receipt_id in by_receipt
             or (r.position, r.reset_id) in corrected]
    # The live windows and the neighbours that decide their credibility.
    limit = minutes * 60_000
    lo_ms, hi_ms = AR.around(conn, identity, live[0] - limit, live[1] + limit)
    readings = [row for row in AR.journal_readings(conn, identity, lo_ms, hi_ms)
                if row[1].captured_at <= horizon and row[0] <= steps[-1].position]
    history = AR.History(identity, events, corrections, at=horizon)
    fed = 0

    def through(position) -> "list[tuple[AR.Window, dict]]":
        """What counts in each live, credible window at the position."""
        nonlocal fed
        while fed < len(readings) and readings[fed][0] <= position:
            history.add(readings[fed][1])
            fed += 1
        history.advance(position)
        counted = []
        for window in history.windows:
            ended = history.scope(window).ended_by
            if (now < window.hi and (ended is None or now < ended.effective_at)
                    and history.credible(window)):
                counted.append((window.lo, window.hi, window, history.crossings(window)))
        return counted

    row = _arming_row(conn, identity)
    armed = row is not None
    fingerprint = row[0] if armed else None
    cutoff = Q.parse_utc(row[1]) if armed and row[1] else None
    if armed and cutoff is None:
        cutoff = frames[0].captured_at
    terminal = [(_parse_stored(at), key, int(threshold)) for at, key, threshold
                in conn.execute(
        "SELECT resets_at_utc, segment_key, threshold FROM quota_threshold_events "
        "WHERE source = ? AND source_root_key = ? AND account_key = ? "
        "AND logical_limit_key = ? AND observed_slot = ? AND window_minutes = ? "
        "AND resets_at_utc >= ?",
        (ANTIGRAVITY_SOURCE, profile_key, account_key, pool_id, bucket_id, minutes,
         _ms(Q.ms_instant(lo_ms))))]
    before = through((steps[0].position[0], steps[0].position[1] - 1))
    for step in steps:
        after = through(step.position)
        earlier, before = before, after
        if step.receipt_id is None:
            continue
        frame = by_receipt[step.receipt_id]
        if frame.gates != "on":
            if armed:
                plan.records.append(_disarm_record(identity, fingerprint, frame.captured_at))
                armed, fingerprint, cutoff = False, None, None
            continue
        previous = _frame_before(conn, pair, frame, journaled=step.position)
        current, thresholds = _resolved_rules(rules_cache, identity, frame.rules)
        if not armed:
            off = _frame_before(conn, pair, frame, gates="off", journaled=step.position)
            cutoff = off[0] if off is not None else frame.captured_at
            if previous is not None and previous[0] > cutoff:
                cutoff = previous[0]
            armed, fingerprint = True, current
            plan.records.append(_arming_record(identity, current, cutoff))
        elif current != fingerprint:
            cutoff = max(cutoff, frame.captured_at if previous is None else previous[0])
            fingerprint = current
            plan.records.append(_arming_record(identity, current, cutoff))
        for lo, hi, window, crossings in after:
            for (key, percent), crossing in crossings.items():
                if (percent not in thresholds or crossing.reading.captured_at >= hi
                        or any(lo <= at <= hi and (row_key, threshold) == (key, percent)
                               for at, row_key, threshold in terminal)):
                    continue
                new = not any(lo <= old_hi and old_lo <= hi and (key, percent) in old
                              for old_lo, old_hi, _window, old in earlier)
                disposition = ("alerted" if new and crossing.reading.captured_at > cutoff
                               else "suppressed_backfill")
                cycle = _window_cycle(history, window)
                terminal.append((cycle.anchor, key, percent))
                record = _terminal_record(identity, cycle, percent, disposition,
                                          crossing.reading, now, segment_key=key)
                view = window_view(conn, cycle, horizon)
                plan.records.append(record)
                plan.claims.append(_Claim(
                    identity, cycle, percent, disposition, crossing.reading, record["id"],
                    segment_key=key, segment=next(
                        (s for s in view.segments if view.has_reset and s.key == key),
                        None)))


def _window_cycle(history: "AR.History", window: "AR.Window") -> "AntigravityCycle":
    scope = history.scope(window)
    return AntigravityCycle(
        identity=history.identity, window_minutes=history.minutes,
        anchor=window.readings[0].raw_reset, end=window.hi,
        members=tuple(sorted({r.raw_reset for r in window.readings})),
        credible=True, reason=None, readings=tuple(window.readings),
        resets=scope.inside, opened_by=scope.opened_by, ended_by=scope.ended_by)


def _evaluate_identity(conn, plan: _SettlePlan, identity, frames, previous, *,
                       now, horizon, rules_cache) -> None:
    profile_key, account_key, bucket_id = identity
    pool_id, minutes = Q.BUCKETS[bucket_id]
    row = _arming_row(conn, identity)
    armed = row is not None
    fingerprint = row[0] if armed else None
    cutoff = Q.parse_utc(row[1]) if armed and row[1] else None
    if armed and cutoff is None:
        cutoff = frames[0].captured_at
    live = live_cycles(conn, identity, horizon=horizon, now=now)
    by_receipt = {r.receipt_id: (c, r) for c in live for r in c.readings
                  if r.captured_at < c.end}
    terminal: "set[tuple[dt.datetime, int]]" = set()
    for cycle in live:
        members = json.dumps([_ms(m) for m in cycle.members])
        for (threshold,) in conn.execute(
                "SELECT DISTINCT threshold FROM quota_threshold_events "
                "WHERE source = ? AND source_root_key = ? AND account_key = ? "
                "AND logical_limit_key = ? AND observed_slot = ? "
                "AND window_minutes = ? "
                "AND resets_at_utc IN (SELECT value FROM json_each(?))",
                (ANTIGRAVITY_SOURCE, profile_key, account_key, pool_id, bucket_id,
                 minutes, members)):
            terminal.add((cycle.anchor, int(threshold)))
    settled_floor = previous[0] if previous is not None else None
    prior_capture = settled_floor

    def claim(cycle, reading, threshold, disposition):
        terminal.add((cycle.anchor, threshold))
        record = _terminal_record(identity, cycle, threshold, disposition, reading, now)
        plan.records.append(record)
        plan.claims.append(_Claim(identity, cycle, threshold, disposition, reading,
                                  record["id"]))

    def suppress_through(at: dt.datetime, thresholds) -> None:
        for cycle in live:
            for reading in cycle.readings:
                if reading.captured_at > at or reading.captured_at >= cycle.end:
                    break
                for threshold in thresholds:
                    if ((cycle.anchor, threshold) not in terminal
                            and reading.used_percent + 1e-9 >= threshold):
                        claim(cycle, reading, threshold, "suppressed_backfill")

    for frame in frames:
        if frame.gates != "on":
            if armed:
                plan.records.append(_disarm_record(identity, fingerprint, frame.captured_at))
                armed, fingerprint, cutoff = False, None, None
            prior_capture = frame.captured_at
            continue
        current, thresholds = _resolved_rules(rules_cache, identity, frame.rules)
        if not armed:
            off = _frame_before(conn, (profile_key, account_key), frame, gates="off")
            cutoff = off[0] if off is not None else frame.captured_at
            if settled_floor is not None and settled_floor > cutoff:
                cutoff = settled_floor
            armed, fingerprint = True, current
            plan.records.append(_arming_record(identity, current, cutoff))
            suppress_through(cutoff, thresholds)
        elif current != fingerprint:
            # A new rule generation starts at the previous reading's capture.
            generation = prior_capture if prior_capture is not None else frame.captured_at
            cutoff = max(cutoff, generation)
            fingerprint = current
            plan.records.append(_arming_record(identity, current, cutoff))
            suppress_through(cutoff, thresholds)
        hit = by_receipt.get(frame.receipt_id)
        if hit is not None:
            cycle, reading = hit
            for threshold in thresholds:
                if ((cycle.anchor, threshold) not in terminal
                        and reading.used_percent + 1e-9 >= threshold):
                    claim(cycle, reading, threshold,
                          "alerted" if reading.captured_at > cutoff
                          else "suppressed_backfill")
        prior_capture = frame.captured_at


# ── settlement: delivery (spec §6.12 step 5, labels and payloads) ─────────

def quota_alert_window_key(bucket_id: str, anchor: dt.datetime,
                           segment_key: str = "") -> str:
    """The ``alerts.log`` window field of an Antigravity quota alert, with
    the reset that opened its segment when there is one."""
    return f"antigravity:{bucket_id}@{_iso(anchor)}" + (
        f"#{segment_key}" if segment_key else "")


def quota_alert_title(bucket_id: str, threshold: int) -> str:
    pool_id, minutes = Q.BUCKETS[bucket_id]
    return (f"Antigravity {Q.POOL_LABELS[pool_id]} {Q.WINDOW_LABELS[minutes]} "
            f"quota {int(threshold)}%")


def _quota_payload(claim: _Claim, *, next_command: str, now: dt.datetime) -> dict:
    profile_key, account_key, bucket_id = claim.identity
    return antigravity_quota_alert_payload(
        profile_key=profile_key, account_key=account_key, bucket_id=bucket_id,
        anchor=claim.cycle.anchor, threshold=claim.threshold,
        used_percent=claim.reading.used_percent, next_command=next_command, now=now,
        segment_key=claim.segment_key, segment=claim.segment)


def antigravity_quota_alert_payload(*, profile_key: str, account_key: str,
                                    bucket_id: str, anchor: dt.datetime,
                                    threshold: int, used_percent: float,
                                    next_command: str, now: dt.datetime,
                                    segment_key: str = "",
                                    segment: "SegmentView | None" = None) -> dict:
    """The notifier payload of an Antigravity quota crossing (§6.12): the
    shared quota builder plus ``provider``, the title, the next command and
    the ``alerts.log`` window key; the ID includes the account key. Also the
    ``cctally alerts test --axis antigravity-quota`` synthetic.

    ``segment_key`` names the reset that opened the segment (#1260). A weekly
    alert then also carries the segment's start, where its period begins."""
    import _cctally_alerts
    pool_id, minutes = Q.BUCKETS[bucket_id]
    payload = _cctally_alerts._build_alert_payload_quota(
        source=ANTIGRAVITY_SOURCE, source_root_key=profile_key,
        logical_limit_key=pool_id, observed_slot=bucket_id, window_minutes=minutes,
        resets_at_utc=_iso(anchor), threshold=threshold,
        kind="actual", crossed_at_utc=_ms(now),
        qualifying_percent=used_percent, projected_percent=None,
        account_key=account_key)
    extra = {"provider": ANTIGRAVITY_SOURCE, "bucket_id": bucket_id,
             "title": quota_alert_title(bucket_id, threshold),
             "next_command": next_command,
             "alert_window_key": quota_alert_window_key(bucket_id, anchor, segment_key)}
    if segment_key:
        extra["segment_key"] = segment_key
        if segment is not None and minutes == 10080:
            extra["segment_start_at"] = _iso(segment.start)
    payload["context"] = {**payload["context"], **extra}
    payload.update(extra)
    payload["id"] = ":".join(("quota", ANTIGRAVITY_SOURCE, profile_key, account_key,
                              pool_id, bucket_id, str(minutes),
                              _iso(anchor), str(threshold),
                              *((segment_key,) if segment_key else ())))
    return payload


def _committed_alerted(conn, claim: _Claim) -> bool:
    """The appended terminal event is the folded winner and reads
    ``alerted``."""
    profile_key, account_key, bucket_id = claim.identity
    pool_id, minutes = Q.BUCKETS[bucket_id]
    row = conn.execute(
        "SELECT disposition FROM quota_threshold_events WHERE source = ? "
        "AND source_root_key = ? AND account_key = ? AND logical_limit_key = ? "
        "AND observed_slot = ? AND window_minutes = ? AND resets_at_utc = ? "
        "AND threshold = ? AND segment_key = ?",
        (ANTIGRAVITY_SOURCE, profile_key, account_key, pool_id, bucket_id, minutes,
         _ms(claim.cycle.anchor), claim.threshold, claim.segment_key)).fetchone()
    return row is not None and row[0] == "alerted"


def _deliver_quota(conn, plan: _SettlePlan, *, now: dt.datetime) -> int:
    """Dispatch every appended winner that reads ``alerted``; each carries
    the breakdown command that selects its cycle (§6.12 *Next commands*) and,
    for a weekly window with a reset, its segment."""
    winners = [c for c in plan.claims
               if c.disposition == "alerted" and _committed_alerted(conn, c)]
    if not winners:
        return 0
    import _cctally_alerts
    population = quota_population(conn, now)
    render = _Render(population, _load_registry(conn), None)
    sent = 0
    for claim in winners:
        view = (QuotaIdentity(*claim.identity)
                if claim.identity[:2] in population.pairs else None)
        segment = (claim.segment.index if claim.segment is not None
                   and claim.cycle.window_minutes == 10080 else None)
        command = (render.breakdown_command(view, claim.cycle, segment=segment)
                   if view is not None
                   else "cctally antigravity quota breakdown --bucket %s --reset-at %s"
                   % (claim.identity[2], _iso(claim.cycle.anchor))
                   + ("" if segment is None else f" --segment {segment}"))
        try:
            _cctally_alerts._dispatch_alert_notification(
                _quota_payload(claim, next_command=command, now=now))
            sent += 1
        except Exception:  # noqa: BLE001 — never-raise: the claim stands
            pass
    return sent


#: Budget leg bounds (spec §6.4): the spacing between passes, the pass
#: bound, the sync bound and its lock wait, the failure backoff base and the
#: failures after which a request is abandoned.
BUDGET_SPACING_S = 15.0
BUDGET_PASS_S = 30.0
BUDGET_SYNC_S = 5.0
BUDGET_LOCK_WAIT_S = 2.0
BUDGET_BACKOFF_S = 15.0
BUDGET_MAX_FAILURES = 4
BUDGET_OUTCOMES = ("complete", "partial", "unproven", "skipped", "abandoned",
                   "deferred")


def _budget_block(data_dir):
    """``(block | None, error | None)`` from the RAW config (never
    ``load_config``): a malformed or refused block is an error, never a
    budget."""
    import _cctally_core as core
    config = P.read_json_file(pathlib.Path(os.fspath(data_dir)) / P.CONFIG)
    try:
        return core._get_antigravity_budget_config(config), None
    except core._BudgetConfigError as exc:
        return None, str(exc)


def budget_leg(data_dir, *, deadline_mono: float) -> str:
    """The budget leg (spec §6.4), holding ``budget.lease``.

    Returns ``"complete"``, ``"partial"``, ``"unproven"``, ``"skipped"``,
    ``"abandoned"`` or ``"deferred"`` (not yet eligible and no room left in
    this life; the request stays owed).

    One pass covers every request made up to its start: it reserves the wall
    clock (spacing 15 s; a clock that moved back is eligible), syncs the
    Antigravity stores (``budget_s=min(5, remaining)``, ``lock_wait_s=2``),
    folds the journal, builds the status and settles its claims
    (:func:`settle_budget_claims`). ``complete`` acknowledges the request; a
    ``partial`` or ``unproven`` pass backs off 15 s × 2^k and after four
    failures acknowledges it as ``abandoned``. An unset or invalid budget
    (a hand-edited ``accounts`` included) acknowledges it as ``skipped``."""
    data_dir = pathlib.Path(os.fspath(data_dir))
    base = P.state_dir(data_dir)
    try:
        lease = P.open_lock(base / P.BUDGET_LEASE)
    except OSError:
        return "deferred"
    try:
        remaining = deadline_mono - time.monotonic()
        if remaining <= 0 or not P.flock_wait(lease, exclusive=True,
                                              timeout_s=min(remaining, BUDGET_LOCK_WAIT_S)):
            return "deferred"
        return _budget_pass(data_dir, deadline_mono)
    finally:
        os.close(lease)


def _record_budget_outcome(data_dir, request: int, outcome: str, *,
                           reason: "str | None" = None) -> str:
    """Acknowledge, back off or abandon ``request`` per ``outcome``."""
    now_wall = time.time()
    final = {"outcome": outcome}

    def record(state):
        state.pop("pending_budget", None)
        state["budget_last_outcome"] = outcome
        state["budget_last_attempt_wall"] = now_wall
        if reason is not None:
            state["budget_last_reason"] = reason
        else:
            state.pop("budget_last_reason", None)
        if outcome in ("complete", "skipped"):
            state["budget_ack"] = max(request, int(state.get("budget_ack") or 0))
            state["budget_failures"] = 0
            state.pop("budget_failed_request", None)
            state.pop("budget_next_attempt_wall", None)
            return state
        # Failures count per unchanged request; a new request starts over.
        failures = (int(state.get("budget_failures") or 0) + 1
                    if state.get("budget_failed_request") == request else 1)
        state["budget_failed_request"] = request
        if failures >= BUDGET_MAX_FAILURES:
            state["budget_ack"] = max(request, int(state.get("budget_ack") or 0))
            state["budget_last_outcome"] = "abandoned"
            state["budget_failures"] = 0
            state.pop("budget_failed_request", None)
            state.pop("budget_next_attempt_wall", None)
            final["outcome"] = "abandoned"
            return state
        state["budget_failures"] = failures
        state["budget_next_attempt_wall"] = now_wall + BUDGET_BACKOFF_S * (2 ** (failures - 1))
        return state

    _update_state(data_dir, record)
    return final["outcome"]


def _budget_pass(data_dir: pathlib.Path, deadline_mono: float) -> str:
    import _cctally_core as core
    import _cctally_milestones as M
    state = P.read_state(data_dir)
    request = int(state.get("budget_request") or 0)
    if request <= int(state.get("budget_ack") or 0):
        return "skipped"
    block, error = _budget_block(data_dir)
    if block is None:
        return _record_budget_outcome(data_dir, request, "skipped", reason=error)
    # Spacing: eligible 15 s after the last reservation, or when the clock
    # moved back past it.
    reserved = state.get("budget_reservation_wall")
    if isinstance(reserved, (int, float)) and not isinstance(reserved, bool):
        wait = float(reserved) + BUDGET_SPACING_S - time.time()
        if 0 < wait:
            if time.monotonic() + wait >= deadline_mono:
                return "deferred"
            _seam_step("budget_spacing_wait")
            time.sleep(wait)
    now_wall = time.time()

    def reserve(st):
        st["budget_reservation_wall"] = now_wall
        st.pop("pending_budget", None)
        return st

    if _update_state(data_dir, reserve) is None:
        return "deferred"
    pass_deadline = min(deadline_mono, time.monotonic() + BUDGET_PASS_S)
    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    config = P.read_json_file(data_dir / P.CONFIG)
    try:
        status, _sync = M.read_antigravity_budget_status(
            config, now=now,
            budget_s=max(0.05, min(BUDGET_SYNC_S, pass_deadline - time.monotonic())),
            lock_wait_s=BUDGET_LOCK_WAIT_S)
    except Exception as exc:  # noqa: BLE001 — an unread status is unproven
        return _record_budget_outcome(data_dir, request, "unproven",
                                      reason="status:%s" % type(exc).__name__)
    _seam_step("budget_status_read")
    if status.coverage != "unproven" and status.alerts_enabled:
        try:
            conn = core.open_db()
        except Exception as exc:  # noqa: BLE001
            return _record_budget_outcome(data_dir, request, "unproven",
                                          reason="open:%s" % type(exc).__name__)
        try:
            settled = settle_budget_claims(conn, data_dir, status, now=now,
                                           deadline_mono=pass_deadline)
        finally:
            conn.close()
        if settled.blocked_by is not None and settled.blocked_by != "config:changed":
            return _record_budget_outcome(data_dir, request, "unproven",
                                          reason=str(settled.blocked_by))
        if settled.blocked_by is not None:
            # The budget changed under the pass: nothing was claimed, and
            # the change's own set or unset reconciled the ladder.
            return _record_budget_outcome(data_dir, request, status.coverage,
                                          reason=str(settled.blocked_by))
    return _record_budget_outcome(data_dir, request, status.coverage,
                                  reason=status.coverage_reason)


def settle_budget_claims(conn, data_dir, status, *, now,
                         deadline_mono: "float | None" = None) -> SettleResult:
    """Claim the Antigravity budget thresholds ``status`` proves (spec
    §6.12, journal-first, the quota settlement's protocol).

    1. **Pin** ``F = journal_safe_high_water()`` and fold through it.
    2. Take ``config_writer_lock``, re-read the RAW config (never
       ``load_config``: the self-deadlock rule) and re-validate the amount,
       period and fingerprint against ``status``; compute the unlatched
       proven thresholds from the folded ladder.
    3. **Append** the vendor-wide ``budget`` events through
       ``append_records_if_clear(frontier=F)``, whose conflict is any
       Antigravity ``budget`` event after ``F`` (``budget set`` latches
       included); release the lock, then record ``pending_budget``.
    4. **Fold** through ``E`` and dispatch each appended winner that reads
       ``alerted``; clear ``pending_budget``.

    Lock order: ``budget.lease`` → ``config_writer_lock`` → ``journal.lock``
    (a leaf). A changed or removed budget claims nothing
    (``blocked_by="config:changed"``)."""
    import _cctally_config as cfg_mod
    import _cctally_core as core
    import _cctally_journal as jr
    import _cctally_milestones as M
    deadline = (time.monotonic() + SETTLE_BOUND_S) if deadline_mono is None else deadline_mono
    claimed = 0
    for _attempt in range(1 + CLAIM_RETRIES):
        pinned = jr.journal_safe_high_water()
        applied, block = _ingest_through(_coord(pinned), deadline)
        if applied is None:
            return SettleResult(settled_through=None, blocked_by=block)
        _seam_step("budget_before_claim_lock")
        with cfg_mod.config_writer_lock():
            raw = cfg_mod._load_config_unlocked()
            try:
                current = core._get_antigravity_budget_config(raw)
            except core._BudgetConfigError:
                current = None
            if (current is None or not current["alerts_enabled"]
                    or M.antigravity_budget_fingerprint(current) != status.fingerprint):
                return SettleResult(settled_through=None, blocked_by="config:changed")
            latched = _budget_latched(conn, status)
            pending = [t for t in status.proven_thresholds() if t not in latched]
            if not pending:
                return SettleResult(settled_through=_coord(jr._read_cursor(conn)))
            crossed = _iso(now)
            records = [M._antigravity_budget_event(status, t, crossed_at=crossed,
                                                   alerted=True) for t in pending]
            end = jr.append_records_if_clear(
                records, frontier=pinned, conflict=M.is_antigravity_budget_event)
            _seam_step("budget_claim_locked")
        if end is None:
            continue
        _seam_step("after_budget_append")
        ids = [record["id"] for record in records]

        def pend(state, _end=list(end), _ids=ids):
            state["pending_budget"] = {"end": _end, "ids": _ids}
            return state

        _update_state(data_dir, pend)
        claimed = len(records)
        folded, block = _ingest_through(_coord(end), deadline)
        if folded is None:
            return SettleResult(settled_through=None, claimed=claimed, blocked_by=block)
        dispatched = _deliver_budget(conn, status, records)

        def clear(state):
            state.pop("pending_budget", None)
            return state

        _update_state(data_dir, clear)
        return SettleResult(settled_through=_coord(folded), claimed=claimed,
                            dispatched=dispatched)
    return SettleResult(settled_through=None, blocked_by="claim:conflict")


def _budget_latched(conn, status) -> "set[int]":
    return {int(r[0]) for r in conn.execute(
        "SELECT threshold FROM budget_milestones WHERE vendor = 'antigravity' "
        "AND account_key = '*' AND period_start_at = ? AND period = ?",
        (status.period_key, status.period))}


def _deliver_budget(conn, status, records) -> int:
    """Dispatch each appended budget event that is the committed winner of
    its natural key and reads ``alerted``."""
    import _cctally_alerts
    sent = 0
    for record in records:
        payload = record["payload"]
        row = conn.execute(
            "SELECT alerted_at, crossed_at_utc FROM budget_milestones "
            "WHERE vendor = 'antigravity' AND account_key = '*' "
            "AND period_start_at = ? AND period = ? AND threshold = ?",
            (payload["period_start_at"], payload["period"], payload["threshold"])
        ).fetchone()
        if row is None or row[0] is None or row[0] != payload["alerted_at"]:
            continue
        alert = _cctally_alerts._build_alert_payload_antigravity_budget(
            threshold=payload["threshold"], crossed_at_utc=payload["crossed_at_utc"],
            period_start_at=payload["period_start_at"], period=payload["period"],
            budget_usd=payload["budget_usd"], spent_usd=payload["spent_usd"],
            consumption_pct=payload["consumption_pct"], coverage=status.coverage)
        try:
            _cctally_alerts._dispatch_alert_notification(alert)
            sent += 1
        except Exception:  # noqa: BLE001 — never-raise: the claim stands
            pass
    return sent


def _budget_requested(data_dir) -> bool:
    state = P.read_state(data_dir)
    return int(state.get("budget_request") or 0) > int(state.get("budget_ack") or 0)


# ── the CLI drain (spec §6.4) ─────────────────────────────────────────────

def cli_drain(data_dir, *, wait_s: float = 2.0) -> None:
    """Steps 1–2 under ``quota.lease`` for a quota leaf without
    ``--no-sync``: wait at most ``wait_s`` for the lease, never settle, and
    hand any work still owed to a worker through ``request_worker``.

    A drain restarts a chain that five stalled lives stopped (R-10)."""
    data_dir = pathlib.Path(os.fspath(data_dir))
    base = P.state_dir(data_dir)
    if not base.is_dir():
        return
    manifest = _manifest(data_dir)
    if _guarded(data_dir, manifest):
        return

    def restart(state):
        if state.get("stalls") or state.get("stalled"):
            state["stalls"] = 0
            state.pop("stalled", None)
            state.pop("stalled_head", None)
        return state

    _update_state(data_dir, restart)
    try:
        lease = P.open_lock(base / P.QUOTA_LEASE)
    except OSError:
        return
    try:
        if not P.flock_wait(lease, exclusive=True, timeout_s=wait_s):
            return
        _seam_step("drain_leased")
        deadline = time.monotonic() + CLI_DRAIN_BUDGET_S
        while True:
            result = quota_leg(data_dir, deadline_mono=deadline, settle=False)
            if (not result.progressed or time.monotonic() >= deadline
                    or not _receipt_files(base / P.SPOOL)):
                break
    finally:
        os.close(lease)
    _hand_owed_work(data_dir)


def _hand_owed_work(data_dir) -> None:
    """After a command released the lease: a worker takes what is still owed,
    a receipt that arrived meanwhile included."""
    manifest = _manifest(data_dir)
    registration = manifest.get("registration_id")
    if (isinstance(registration, str) and manifest.get("state") in WORKER_STATES
            and not _guarded(data_dir, manifest)
            and P.owed_work(data_dir, time.time())):
        P.request_worker(data_dir, registration, interpreter=sys.executable,
                         cctally_path=_cctally_path())


# ── the worker (spec §6.4) ────────────────────────────────────────────────

class _Life:
    """One worker process: its token, lease, clocks and hand-off."""

    def __init__(self, data_dir: pathlib.Path, registration: str):
        self.t0 = time.monotonic()
        timing = _seam_timing()
        self.cap_s = float(timing.get("cap_s", LIFE_CAP_S))
        self.watchdog_s = float(timing.get("watchdog_s", WATCHDOG_S))
        delays = timing.get("retry_delays_s")
        self.delays = tuple(float(d) for d in delays) if isinstance(delays, list) \
            else RETRY_DELAYS_S
        self.data_dir = data_dir
        self.base = P.state_dir(data_dir)
        self.registration = registration
        self.lock = threading.Lock()
        self.done = threading.Event()
        self.token_fd = _inherited_token()
        self.handed_off = False
        self.progressed = False
        self.started = False
        self.last_block = None

    # hand-off (cap and watchdog) ────────────────────────────────────────
    def chain_may_continue(self) -> bool:
        if self.progressed:
            return True
        stalls = int(P.read_state(self.data_dir).get("stalls") or 0)
        return stalls + (1 if self.started else 0) < STALL_LIMIT

    def handoff(self, reason: str) -> None:
        """Spawn a successor directly, skipping the lease probe: pass on the
        inherited token when this process never owned the lease, else take
        the token with ``LOCK_NB`` unless a successor already holds it."""
        with self.lock:
            if self.handed_off:
                return
            self.handed_off = True
            token = self.token_fd
        try:
            if not self.chain_may_continue():
                _seam_event("handoff", reason=reason, outcome="chain_stopped")
                return
            own = token is None
            if own:
                token = P.take_spawn_token(self.data_dir)
                if token is None:
                    _seam_event("handoff", reason=reason, outcome="token")
                    return
            try:
                P.spawn_worker(self.data_dir, self.registration, interpreter=sys.executable,
                               cctally_path=_cctally_path(), token_fd=token)
                _seam_event("handoff", reason=reason, outcome="spawned")
            finally:
                if own:
                    os.close(token)
        except Exception as exc:  # noqa: BLE001 — R-12: a spawn stall waits
            _seam_event("handoff", reason=reason, outcome="error:%s" % type(exc).__name__)

    def start_watchdog(self) -> None:
        def run():
            if self.done.wait(max(0.0, self.t0 + self.watchdog_s - time.monotonic())):
                return
            self.handoff("watchdog")
            _seam_event("exit", outcome="watchdog")
            os._exit(0)

        threading.Thread(target=run, name="agq-watchdog", daemon=True).start()

    # state accounting ───────────────────────────────────────────────────
    def begin(self) -> None:
        now = time.time()
        newest = _newest_receipt_name(self.base)

        def fn(state):
            stalls = int(state.get("stalls") or 0)
            if (state.get("life_started") is not None and not state.get("life_progressed")
                    and not state.get("life_closed")):
                stalls += 1             # a crashed or watchdog-ended life
            if stalls >= STALL_LIMIT and newest > str(state.get("stalled_head") or ""):
                stalls = 0              # a newer publication restarts the chain
                state.pop("stalled", None)
                state.pop("stalled_head", None)
            state.update(stalls=stalls, life_started=now, life_progressed=False,
                         life_closed=False, life_pid=os.getpid())
            return state

        state = _update_state(self.data_dir, fn) or {}
        self.started = True
        _seam_event("leased", stalls=state.get("stalls"))

    def mark_progress(self) -> None:
        if self.progressed:
            return
        self.progressed = True

        def fn(state):
            state.update(life_progressed=True, stalls=0)
            state.pop("stalled", None)
            state.pop("stalled_head", None)
            return state

        _update_state(self.data_dir, fn)

    def close(self) -> int:
        """Close the life; returns the consecutive stall count."""
        stalled = not self.progressed
        block = _describe_block(self.last_block)
        newest = _newest_receipt_name(self.base)

        def fn(state):
            stalls = int(state.get("stalls") or 0) + (1 if stalled else 0)
            state.update(stalls=stalls, life_closed=True)
            if stalls >= STALL_LIMIT:
                state["stalled"] = {
                    "at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "blocked_by": block}
                state["stalled_head"] = newest
            return state

        state = _update_state(self.data_dir, fn) or {}
        return int(state.get("stalls") or 0)


def _inherited_token() -> "int | None":
    raw = os.environ.pop(P.ENV_SPAWN_TOKEN_FD, None)
    try:
        fd = int(raw) if raw else -1
    except ValueError:
        return None
    if fd < 3:
        return None
    try:
        os.fstat(fd)
        os.set_inheritable(fd, False)
    except OSError:
        return None
    return fd


def _authorized(data_dir: pathlib.Path, registration: str) -> bool:
    manifest = _manifest(data_dir)
    home = os.environ.get("HOME") or os.path.expanduser("~")
    return (manifest.get("state") in WORKER_STATES
            and manifest.get("registration_id") == registration
            and manifest.get("cli_root") == P.cli_root(home)
            and not _guarded(data_dir, manifest))


def _take_publish_exclusive(base: pathlib.Path, until_mono: float) -> "int | None":
    """``publish.lock`` exclusively through a blocking ``flock`` in a helper
    thread, so the wait ends when the last in-flight receiver releases its
    shared hold, or at ``until_mono`` (None)."""
    fd = P.open_lock(base / P.PUBLISH_LOCK)
    got = threading.Event()

    def take():
        try:
            _seam_event("publish_exclusive_wait")
        except OSError:
            pass  # a test seam's own failure never skips the acquisition
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            got.set()
        except OSError:
            pass

    threading.Thread(target=take, name="agq-publish", daemon=True).start()
    if got.wait(max(0.0, until_mono - time.monotonic())):
        return fd
    # The helper may still acquire it; the life ends at once, which releases.
    return None


def cmd_antigravity_quota_worker(registration_id: str) -> int:
    """The hidden ``_antigravity-quota-worker --registration R`` (spec §6.4)."""
    import _cctally_core as core
    data_dir = pathlib.Path(os.fspath(core.APP_DIR))
    life = _Life(data_dir, registration_id)
    _seam_event("start", registration=registration_id)
    if not _authorized(data_dir, registration_id):
        _seam_event("exit", outcome="unauthorized")
        return 0
    try:
        P.ensure_state_dir(data_dir)
    except OSError:
        _seam_event("exit", outcome="no_state_dir")
        return 0
    life.start_watchdog()
    try:
        outcome = _run_life(life)
    except Exception as exc:  # noqa: BLE001 — a crashed life counts as a stall
        outcome = "error:%s" % type(exc).__name__
    life.done.set()
    _seam_event("exit", outcome=outcome)
    return 0


def _run_life(life: _Life) -> str:
    data_dir, base = life.data_dir, life.base
    _seam_step("before_lease")
    lease = P.open_lock(base / P.QUOTA_LEASE)
    # Blocking, bounded by the watchdog; the token stays held meanwhile.
    fcntl.flock(lease, fcntl.LOCK_EX)
    with life.lock:
        if life.handed_off:
            return "watchdog"
        if life.token_fd is not None:
            os.close(life.token_fd)
            life.token_fd = None
    lease_at = time.monotonic()
    cap = min(lease_at + life.cap_s, life.t0 + life.watchdog_s * 0.9)
    life.begin()
    _seam_step("leased")
    retries = 0
    while True:
        if time.monotonic() >= cap:
            return _end_at_cap(life, lease)
        if P.owed_work(data_dir, time.time()):
            result = quota_leg(data_dir, deadline_mono=cap, settle=True)
            progressed = result.progressed
            if _budget_requested(data_dir):
                before = P.read_state(data_dir).get("budget_ack")
                budget_leg(data_dir, deadline_mono=cap)
                progressed = progressed or P.read_state(data_dir).get("budget_ack") != before
            if progressed:
                life.mark_progress()
                retries = 0
                continue
            if not P.owed_work(data_dir, time.time()):
                continue
            life.last_block = result.blocked_by
            _seam_event("no_progress", blocked_by=_describe_block(result.blocked_by),
                        retry=retries)
            if retries >= len(life.delays):
                return _exit_with_owed(life, lease)
            delay = life.delays[retries]
            retries += 1
            if time.monotonic() + delay >= cap:
                return _end_at_cap(life, lease)
            time.sleep(delay)
            continue
        # No owed work: the exit protocol.
        _seam_step("before_exit_scan")
        publish = _take_publish_exclusive(base, cap)
        if publish is None:
            return _end_at_cap(life, lease)
        try:
            _seam_step("publish_exclusive_held")
            if P.owed_work(data_dir, time.time()):
                continue
            _seam_step("before_release")
            life.close()
            os.close(lease)         # the lease first, then publish.lock
        finally:
            os.close(publish)
        return "clean"


def _exit_with_owed(life: _Life, lease: int) -> str:
    """Retries exhausted with work owed: release the lease, re-check and
    request a successor, unless five stalled lives stop the chain."""
    stalls = life.close()
    os.close(lease)
    if (life.progressed or stalls < STALL_LIMIT) and P.owed_work(life.data_dir, time.time()):
        P.request_worker(life.data_dir, life.registration, interpreter=sys.executable,
                         cctally_path=_cctally_path())
        return "owed"
    return "stalled" if stalls >= STALL_LIMIT else "owed"


def _end_at_cap(life: _Life, lease: int) -> str:
    """The 45-s cap: hand off through the token (no lease probe), then
    release the lease the successor waits for."""
    life.handoff("cap")
    life.close()
    _seam_step("cap_release")
    os.close(lease)
    return "cap"


def worker_main(argv: "list[str]") -> int:
    """``bin/cctally``'s early dispatch: parse ``--registration R`` and run
    the worker under a bounded ``process`` authority (as ``_bulk-pass``)."""
    registration = None
    if len(argv) == 2 and argv[0] == "--registration":
        registration = argv[1]
    elif len(argv) == 1 and argv[0].startswith("--registration="):
        registration = argv[0].split("=", 1)[1]
    if registration is None or not Q.REGISTRATION_RE.fullmatch(registration):
        return 2
    import _cctally_core as core
    with core.establish_authority("process",
                                  owner_wait_s=core._CLI_OWNER_MAINTENANCE_WAIT_S), \
            core.operation_boundary("antigravity-quota-worker"):
        return cmd_antigravity_quota_worker(registration)


# ── the read model (§6.7, amendment A1) ───────────────────────────────────
#
# The fold maintains a derived cache (amendment A1): one
# `antigravity_quota_pairs` row per (profile, account) and one
# `antigravity_quota_intervals` row per tolerance-connected component of an
# identity's usable raw resets over ALL folded evidence. Every read goes
# through ONE cutoff-aware component reader, `antigravity_components`, in
# one SQLite snapshot: a stored interval whose newest usable capture is at
# or before the cut is reused, one whose earliest is after it is dropped,
# and a straddling one is re-derived from its raw readings at the cut and
# split at gaps over the tolerance. Credibility is computed over the
# ordered result, neighbours outside the selection included. Settlement and
# every view use it; each consumer then reads only its own projection by
# index. The shared quota kernels are reached through an in-memory adapter
# only, byte-identical to the Codex call sites.

#: Antigravity's own reset-anchor tolerance (§6.7): inclusive, never shared
#: with Codex's constant.
ANTIGRAVITY_RESET_ANCHOR_TOLERANCE_SECONDS = 600
_TOLERANCE_MS = ANTIGRAVITY_RESET_ANCHOR_TOLERANCE_SECONDS * 1000
#: The typed cycle and selector reasons (§6.7).
RESET_AMBIGUOUS = "reset_ambiguous"
RESET_NOT_FOUND = "reset_not_found"
#: Why a credited window has no forecast after its latest reading's reset.
CYCLE_ENDED = "cycle_ended"
#: The kernel adapter's pseudo source path prefix (§6.7); never rendered.
RECEIPT_SOURCE_PREFIX = "/antigravity-receipt/"
#: The adapter's identity source and slot (in memory only).
_ADAPTER_SOURCE = "antigravity"
#: Reset-space bounds of an unbounded selection.
_BEFORE_ALL_MS = -(1 << 62)
_AFTER_ALL_MS = 1 << 62


@dataclasses.dataclass(frozen=True)
class AntigravityReading:
    """One usable reading of one identity."""

    receipt_id: str
    captured_at: dt.datetime
    used_percent: float
    raw_reset: dt.datetime


@dataclasses.dataclass(frozen=True)
class AntigravityCycle:
    """One tolerance-connected component of an identity's raw resets, with
    its members and readings at the cut.

    ``anchor`` is the first-sighted member and keys the cycle; ``end`` is the
    latest member. The window is ``[anchor − duration, anchor)``."""

    identity: "tuple[str, str, str]"
    window_minutes: int
    anchor: dt.datetime
    end: dt.datetime
    members: "tuple[dt.datetime, ...]"
    credible: bool
    reason: "str | None"
    readings: "tuple[AntigravityReading, ...]"
    resets: "tuple[R.Reset, ...]" = ()
    opened_by: "R.Reset | None" = None
    ended_by: "R.Reset | None" = None

    @property
    def start(self) -> dt.datetime:
        return self.anchor - dt.timedelta(minutes=self.window_minutes)

    def live(self, now: dt.datetime) -> bool:
        return _live(self, now)


@dataclasses.dataclass(frozen=True)
class SelectorError:
    """A ``--reset-at`` that selects no single credible cycle (exit 2)."""

    code: str
    candidates: "tuple[dt.datetime, ...]" = ()


@dataclasses.dataclass(frozen=True)
class ComponentSummary:
    """One component's summary at the cut: a stored interval row, or one
    piece of a straddling interval re-derived from its raw readings. Keys
    are ``(captured_at_utc, receipt_id)`` in the stored text form; the
    anchor's winning key is the first physical key."""

    lo_ms: int
    hi_ms: int
    anchor_ms: int
    first_at: str
    first_id: str
    first_percent: float
    last_at: str
    last_id: str
    last_percent: float
    max_percent: float
    diff_at: "str | None"
    diff_id: "str | None"


@dataclasses.dataclass(frozen=True)
class AntigravityComponent:
    """One component of one identity at one cut, without its readings.
    ``resets`` are the counted resets inside it; ``opened_by`` and
    ``ended_by`` are the counted moves (#1260) that split its time with a
    neighbour: this one owns everything from the first and before the second."""

    identity: "tuple[str, str, str]"
    window_minutes: int
    summary: ComponentSummary
    credible: bool
    reason: "str | None"
    resets: "tuple[R.Reset, ...]" = ()
    opened_by: "R.Reset | None" = None
    ended_by: "R.Reset | None" = None

    @property
    def lo_ms(self) -> int:
        return self.summary.lo_ms

    @property
    def hi_ms(self) -> int:
        return self.summary.hi_ms

    @property
    def anchor(self) -> dt.datetime:
        return Q.ms_instant(self.summary.anchor_ms)

    @property
    def end(self) -> dt.datetime:
        return Q.ms_instant(self.summary.hi_ms)

    @property
    def start(self) -> dt.datetime:
        return self.anchor - dt.timedelta(minutes=self.window_minutes)

    def live(self, now: dt.datetime) -> bool:
        return _live(self, now)


def _live(window, now: dt.datetime) -> bool:
    """Before its end, and before the move that ended it."""
    return now < window.end and (window.ended_by is None
                                 or now < window.ended_by.effective_at)


def _ms(when: dt.datetime) -> str:
    return Q.format_utc_ms(when)


def _parse_stored(text: str) -> dt.datetime:
    parsed = Q.parse_utc(text)
    if parsed is None:  # the fold stores only validated instants
        raise ValueError(f"unparseable stored instant {text!r}")
    return parsed


def _ms_wire(ms: int) -> str:
    """``_iso(Q.ms_instant(ms))`` without the timezone round trip: the
    leaves format one instant per component field, and at a year of dense
    history ``strftime`` was a measurable share of a read."""
    when = _MS_EPOCH + dt.timedelta(milliseconds=ms)
    text = "%04d-%02d-%02dT%02d:%02d:%02d" % (when.year, when.month, when.day,
                                               when.hour, when.minute, when.second)
    rem = ms % 1000
    return text + ("Z" if not rem else ".%03dZ" % rem)


_MS_EPOCH = dt.datetime(1970, 1, 1)


def _wire_text(text: str) -> str:
    """A stored ``…mmmZ`` instant in the wire form ``_iso`` gives it: the
    ``.000`` of a whole second is omitted."""
    return text[:19] + "Z" if text.endswith(".000Z") else text


def _ceil_ms_text(when: dt.datetime) -> str:
    """The stored-text form of ``when`` rounded UP to the millisecond: a
    stored capture (millisecond grid) is ``>= when`` exactly when its text is
    ``>=`` this, and ``< when`` exactly when its text is ``<`` this."""
    micros = (when.astimezone(dt.timezone.utc) - Q.ms_instant(0)) // dt.timedelta(
        microseconds=1)
    return _ms(Q.ms_instant(-(-micros // 1000)))


def _floor_ms(when: dt.datetime) -> int:
    return (when.astimezone(dt.timezone.utc) - Q.ms_instant(0)) // dt.timedelta(
        milliseconds=1)


def _summaries_of(rows) -> "list[ComponentSummary]":
    """The components of ``rows`` — ``(reset_ms, captured_at_utc,
    receipt_id, used_percent)`` in physical ``(captured, receipt)`` order —
    split at adjacent distinct resets more than the tolerance apart."""
    if not rows:
        return []
    resets = sorted({row[0] for row in rows})
    island: "dict[int, int]" = {}
    group = 0
    for index, reset in enumerate(resets):
        if index and reset - resets[index - 1] > _TOLERANCE_MS:
            group += 1
        island[reset] = group
    groups: "list[list]" = [[] for _ in range(group + 1)]
    for row in rows:
        groups[island[row[0]]].append(row)
    out = []
    for members in groups:
        first, last = members[0], members[-1]
        final = float(last[3])
        diff = None
        for row in reversed(members):
            if float(row[3]) != final:
                diff = row
                break
        out.append(ComponentSummary(
            lo_ms=min(row[0] for row in members),
            hi_ms=max(row[0] for row in members),
            anchor_ms=first[0], first_at=first[1], first_id=first[2],
            first_percent=float(first[3]), last_at=last[1], last_id=last[2],
            last_percent=final, max_percent=max(float(row[3]) for row in members),
            diff_at=None if diff is None else diff[1],
            diff_id=None if diff is None else diff[2]))
    return out


def _effective(conn, identity, row, cut: str) -> "list[ComponentSummary]":
    """A stored interval at the cut: reused, dropped, or re-derived from its
    raw readings captured at or before the cut and split."""
    summary = ComponentSummary(*row)
    if summary.last_at <= cut:
        return [summary]
    if summary.first_at > cut:
        return []
    profile_key, account_key, bucket_id = identity
    rows = conn.execute(
        "SELECT reset_ms, captured_at_utc, receipt_id, used_percent "
        "FROM antigravity_quota_readings WHERE profile_key = ? "
        "AND account_key = ? AND bucket_id = ? AND state = 'usable' "
        "AND reset_ms BETWEEN ? AND ? AND captured_at_utc <= ? "
        "ORDER BY captured_at_utc, receipt_id",
        (profile_key, account_key, bucket_id, summary.lo_ms, summary.hi_ms,
         cut)).fetchall()
    return _summaries_of(rows)


def _classified(identity, ordered, selected, resets) -> "list[AntigravityComponent]":
    """Credibility over the ordered result (§6.7): a component is
    ``reset_ambiguous`` when its raw span is at least ``duration −
    tolerance`` or a neighbour's anchor is closer than that, unless a
    counted move explains those two (#1260). ``ordered`` includes the
    neighbours outside the selection."""
    minutes = Q.BUCKETS[identity[2]][1]
    limit = (minutes * 60 - ANTIGRAVITY_RESET_ANCHOR_TOLERANCE_SECONDS) * 1000
    ambiguous = set()
    for index, summary in enumerate(ordered):
        if summary.hi_ms - summary.lo_ms >= limit:
            ambiguous.add(index)
        if (index and summary.anchor_ms - ordered[index - 1].anchor_ms < limit
                and not any(_joins(move, ordered[index - 1], summary)
                            for move in resets if move.kind == R.MOVED)):
            ambiguous.update((index, index - 1))
    out = []
    for i in selected:
        summary = ordered[i]
        inside, opened, ended = R.resets_of(
            resets, Q.ms_instant(summary.lo_ms), Q.ms_instant(summary.hi_ms))
        out.append(AntigravityComponent(
            identity=tuple(identity), window_minutes=minutes, summary=summary,
            credible=i not in ambiguous,
            reason=RESET_AMBIGUOUS if i in ambiguous else None,
            resets=R.owned_resets(inside, opened, ended), opened_by=opened,
            ended_by=ended))
    return out


def _joins(move: R.Reset, one: ComponentSummary, other: ComponentSummary) -> bool:
    """Whether the move is between these two, in either direction."""
    previous, new = _floor_ms(move.previous_resets_at), _floor_ms(move.resets_at)
    return any(a.lo_ms <= previous <= a.hi_ms and b.lo_ms <= new <= b.hi_ms
               for a, b in ((one, other), (other, one)))


def counted_resets(conn, identity, as_of: dt.datetime) -> "tuple[R.Reset, ...]":
    """The resets of ``identity`` that count for a view of ``as_of``."""
    return tuple(r for r in AR.load_resets(conn, identity) if r.counts(as_of))


def antigravity_components(conn, identity: "tuple[str, str, str]",
                           as_of: dt.datetime, *, lo_ms: "int | None" = None,
                           hi_ms: "int | None" = None,
                           newest: "int | None" = None,
                           resets: "tuple[R.Reset, ...] | None" = None,
                           ) -> "list[AntigravityComponent]":
    """The identity's components as of ``as_of`` (§6.7, amendment A1),
    ordered by anchor: every one, those overlapping ``[lo_ms, hi_ms]`` in
    reset space, or the ``newest`` ones. Credibility counts the neighbours
    just outside the selection. Reads `antigravity_quota_intervals` by its
    primary key and `idx_antigravity_quota_intervals_end`; a straddling
    interval reads its raw readings through
    `idx_antigravity_quota_readings_reset`. The resets that count at
    ``as_of`` are attached, or the given ``resets`` as if they did."""
    cut = _ms(as_of)
    profile_key, account_key, bucket_id = identity
    key = (profile_key, account_key, bucket_id)
    if resets is None:
        resets = counted_resets(conn, key, as_of)
    if newest is not None:
        descending: "list[ComponentSummary]" = []
        for row in conn.execute(
                "SELECT lo_reset_ms, hi_reset_ms, anchor_reset_ms, "
                "first_captured_at_utc, first_receipt_id, first_used_percent, "
                "last_captured_at_utc, last_receipt_id, last_used_percent, "
                "max_used_percent, diff_captured_at_utc, diff_receipt_id "
                "FROM antigravity_quota_intervals WHERE profile_key = ? "
                "AND account_key = ? AND bucket_id = ? "
                "ORDER BY lo_reset_ms DESC", key):
            descending.extend(reversed(_effective(conn, key, row, cut)))
            if len(descending) > newest:
                break
        ordered = descending[::-1]
        return _classified(key, ordered,
                           range(max(0, len(ordered) - newest), len(ordered)), resets)
    lo = _BEFORE_ALL_MS if lo_ms is None else int(lo_ms)
    hi = _AFTER_ALL_MS if hi_ms is None else int(hi_ms)
    middle: "list[ComponentSummary]" = []
    for row in conn.execute(
            "SELECT lo_reset_ms, hi_reset_ms, anchor_reset_ms, "
            "first_captured_at_utc, first_receipt_id, first_used_percent, "
            "last_captured_at_utc, last_receipt_id, last_used_percent, "
            "max_used_percent, diff_captured_at_utc, diff_receipt_id "
            "FROM antigravity_quota_intervals WHERE profile_key = ? "
            "AND account_key = ? AND bucket_id = ? AND hi_reset_ms >= ? "
            "ORDER BY hi_reset_ms", (*key, lo)):
        if row[0] > hi:
            break
        middle.extend(_effective(conn, key, row, cut))
    before = after = None
    if lo_ms is not None:
        for row in conn.execute(
                "SELECT lo_reset_ms, hi_reset_ms, anchor_reset_ms, "
                "first_captured_at_utc, first_receipt_id, first_used_percent, "
                "last_captured_at_utc, last_receipt_id, last_used_percent, "
                "max_used_percent, diff_captured_at_utc, diff_receipt_id "
                "FROM antigravity_quota_intervals WHERE profile_key = ? "
                "AND account_key = ? AND bucket_id = ? AND hi_reset_ms < ? "
                "ORDER BY hi_reset_ms DESC", (*key, lo)):
            pieces = _effective(conn, key, row, cut)
            if pieces:
                before = pieces[-1]
                break
    if hi_ms is not None:
        for row in conn.execute(
                "SELECT lo_reset_ms, hi_reset_ms, anchor_reset_ms, "
                "first_captured_at_utc, first_receipt_id, first_used_percent, "
                "last_captured_at_utc, last_receipt_id, last_used_percent, "
                "max_used_percent, diff_captured_at_utc, diff_receipt_id "
                "FROM antigravity_quota_intervals WHERE profile_key = ? "
                "AND account_key = ? AND bucket_id = ? AND lo_reset_ms > ? "
                "ORDER BY lo_reset_ms", (*key, hi)):
            pieces = _effective(conn, key, row, cut)
            if pieces:
                after = pieces[0]
                break
    ordered = ([before] if before is not None else []) + middle + (
        [after] if after is not None else [])
    offset = 1 if before is not None else 0
    selected = [offset + i for i, piece in enumerate(middle)
                if piece.hi_ms >= lo and piece.lo_ms <= hi]
    return _classified(key, ordered, selected, resets)


def component_readings(conn, component: AntigravityComponent, as_of: dt.datetime,
                       ) -> "tuple[AntigravityReading, ...]":
    """A component's usable readings at the cut, in physical
    ``(captured_at, receipt_id)`` order."""
    profile_key, account_key, bucket_id = component.identity
    return tuple(
        AntigravityReading(rid, _parse_stored(captured), float(used),
                           _parse_stored(reset))
        for rid, captured, used, reset in conn.execute(
            "SELECT receipt_id, captured_at_utc, used_percent, resets_at_utc "
            "FROM antigravity_quota_readings WHERE profile_key = ? "
            "AND account_key = ? AND bucket_id = ? AND state = 'usable' "
            "AND reset_ms BETWEEN ? AND ? AND captured_at_utc <= ? "
            "ORDER BY captured_at_utc, receipt_id",
            (profile_key, account_key, bucket_id, component.lo_ms,
             component.hi_ms, _ms(as_of))))


def as_cycle(conn, component: AntigravityComponent, as_of: dt.datetime,
             ) -> AntigravityCycle:
    """A component with its members and readings at the cut."""
    readings = component_readings(conn, component, as_of)
    return AntigravityCycle(
        identity=component.identity, window_minutes=component.window_minutes,
        anchor=component.anchor, end=component.end,
        members=tuple(sorted({r.raw_reset for r in readings})),
        credible=component.credible, reason=component.reason, readings=readings,
        resets=component.resets, opened_by=component.opened_by,
        ended_by=component.ended_by)


def antigravity_cycles(conn, identity: "tuple[str, str, str]",
                       as_of: dt.datetime) -> "list[AntigravityCycle]":
    """Every cycle of the identity as of ``as_of`` (§6.7), ordered by anchor,
    with members and readings: the component reader, materialized."""
    return [as_cycle(conn, c, as_of)
            for c in antigravity_components(conn, identity, as_of)]


def resolve_reset_selector(cycles: "list[AntigravityCycle]", reset_at: dt.datetime,
                           ) -> "AntigravityCycle | SelectorError":
    """The cycle a ``--reset-at`` names (§6.7): the component with ``reset_at``
    as an exact member, else the one with a member within tolerance; else a
    typed ``reset_not_found`` or ``reset_ambiguous``. A link printed before
    a bridge therefore selects the same cycle afterwards."""
    exact = [c for c in cycles if reset_at in c.members]
    if not exact:
        tolerance = ANTIGRAVITY_RESET_ANCHOR_TOLERANCE_SECONDS
        exact = [c for c in cycles if any(
            abs((m - reset_at).total_seconds()) <= tolerance for m in c.members)]
    if not exact:
        return SelectorError(RESET_NOT_FOUND, tuple(c.anchor for c in cycles))
    if len(exact) > 1 or not exact[0].credible:
        return SelectorError(RESET_AMBIGUOUS, tuple(c.anchor for c in exact))
    return exact[0]


def _adapter_identity(identity: "tuple[str, str, str]"):
    import _lib_quota
    profile_key, account_key, bucket_id = identity
    pool_id, minutes = Q.BUCKETS[bucket_id]
    return _lib_quota.QuotaWindowIdentity(
        source=_ADAPTER_SOURCE, source_root_key=profile_key,
        logical_limit_key=pool_id, observed_slot=bucket_id,
        window_minutes=minutes, account_key=account_key)


def _observations(identity, end: dt.datetime, readings):
    """The kernel adapter (§6.7): ``canonical_resets_at`` is the component
    end, the source path a receipt pseudo path at offset 0."""
    import _lib_quota
    adapter = _adapter_identity(identity)
    return [_lib_quota.QuotaObservation(
        identity=adapter, captured_at=r.captured_at, used_percent=r.used_percent,
        resets_at=r.raw_reset, source_path=RECEIPT_SOURCE_PREFIX + r.receipt_id,
        line_offset=0, canonical_resets_at=end)
        for r in readings]


# ── segments: what the readings of a window mean (#1260) ─────────────────

@dataclasses.dataclass(frozen=True)
class SegmentView:
    """One segment of a window: the time ``[start, end)`` between two counted
    resets. ``key`` is the id of the reset that opened it, or empty;
    ``base_percent`` is what the meter showed at its start; ``peak_percent``,
    ``first`` and ``last`` come from readings that count."""

    index: int
    count: int
    key: str
    opened_by: "str | None"  # zero | partial | moved
    start: dt.datetime
    end: dt.datetime
    base_percent: float
    peak_percent: "float | None"
    first: "AntigravityReading | None"
    last: "AntigravityReading | None"


@dataclasses.dataclass(frozen=True)
class WindowView:
    """One window as a view of one instant understands it. ``has_reset``
    says that a reset counts here, a move at either end included."""

    component: "AntigravityComponent | AntigravityCycle"
    readings: "tuple[AntigravityReading, ...]"
    walk: R.Walk
    segments: "tuple[SegmentView, ...]"
    has_reset: bool

    @property
    def counted(self) -> "tuple[AntigravityReading, ...]":
        return tuple(r for r in self.readings if r.receipt_id in self.walk.counted)

    @property
    def credits(self) -> "tuple[R.Reset, ...]":
        """The resets inside the window; segment ``n + 1`` starts at the
        ``n``-th. A move that opened the window is none of them."""
        return tuple(s.reset for s in self.walk.segments[1:])

    def credit_position(self, index: int) -> int:
        """The index of the crossing that the ``index``-th credit precedes,
        or the number of crossings when none follows it."""
        return sum(1 for c in self.walk.crossings if c.segment <= index)


def window_view(conn, component, as_of: dt.datetime) -> WindowView:
    """The segments, crossings and current value of one window at ``as_of``.
    ``component`` is one, or a cycle, whose readings are already loaded."""
    readings = (component.readings if isinstance(component, AntigravityCycle)
                else component_readings(conn, component, as_of))
    opened, ended = component.opened_by, component.ended_by
    walk = R.walk(readings, component.resets, opened_by=opened, ended_by=ended)
    starts = [component.start if opened is None else opened.effective_at,
              *(s.reset.effective_at for s in walk.segments[1:])]
    ends = [*starts[1:], component.end if ended is None else ended.effective_at]
    segments = tuple(SegmentView(
        index=s.index, count=len(walk.segments),
        key="" if s.reset is None else s.reset.id,
        opened_by=None if s.reset is None else s.reset.kind, start=start, end=end,
        base_percent=s.base_percent, peak_percent=s.peak_percent, first=s.first,
        last=s.last) for s, start, end in zip(walk.segments, starts, ends))
    return WindowView(component, readings, walk, segments,
                      bool(component.resets or opened or ended))


def segment_wire(view: WindowView, segment: SegmentView) -> dict:
    """The JSON ``segment`` object of every quota view."""
    return {"index": segment.index, "count": segment.count,
            "openedBy": segment.opened_by, "startAt": _iso(segment.start),
            "endAt": _iso(segment.end), "peakPercent": segment.peak_percent}


def segments_wire(view: WindowView) -> "list[dict]":
    """Every segment of a window with its last percent, for a view that shows
    a window in one row. Empty when no reset counts in it."""
    if not view.has_reset:
        return []
    return [{**segment_wire(view, s),
             "usedPercent": None if s.last is None else s.last.used_percent}
            for s in view.segments]


def segment_line(wire: dict, at) -> str:
    """The line of one ``segments_wire`` item, under its window's row, its
    wire instants written by ``at``."""
    used = wire["usedPercent"]
    return (f"  segment {wire['index']} · {at(wire['startAt'])} → {at(wire['endAt'])} · "
            + ("n/a" if used is None else f"{used:.1f}%"))


def _component_at(conn, identity, as_of: dt.datetime, reset_at: dt.datetime,
                  resets: "tuple[R.Reset, ...] | None" = None,
                  ) -> "AntigravityComponent | None":
    """The window that holds the raw reset time ``reset_at`` at the cut."""
    reset_ms = _floor_ms(reset_at)
    return next((c for c in antigravity_components(
        conn, identity, as_of, lo_ms=reset_ms, hi_ms=reset_ms, resets=resets)
        if c.lo_ms <= reset_ms <= c.hi_ms), None)


def _successor(conn, component: AntigravityComponent, as_of: dt.datetime,
               at: dt.datetime) -> AntigravityComponent:
    """The window that owns the instant ``at`` after the counted moves."""
    seen = {component.lo_ms}
    while (component.ended_by is not None
           and at >= component.ended_by.effective_at):
        later = _component_at(conn, component.identity, as_of,
                              component.ended_by.resets_at)
        if later is None or later.lo_ms in seen:
            break
        seen.add(later.lo_ms)
        component = later
    return component


def current_component(conn, identity, as_of: dt.datetime,
                      ) -> "AntigravityComponent | None":
    """The window of the identity's newest reading at the cut or, from a
    move's effective time on, the later window: a view can go on showing the
    earlier one for a while."""
    newest = _newest_reading(conn, identity, as_of)
    if newest is None:
        return None
    component = _component_at(conn, identity, as_of, newest.raw_reset)
    return None if component is None else _successor(conn, component, as_of, as_of)


_WEEKLY_OF_5H = {five: weekly for weekly, five in Q.SIBLING_5H_BUCKET.items()}


def _weekly_restarts(conn, identity, as_of: dt.datetime) -> "list[tuple[int, int]]":
    """When the weekly quota of a 5-hour identity's pool started again, in
    order: ``(ms, 1)`` for a counted reset and ``(ms, 0)`` for the start of a
    weekly window that no move opened. Empty for a weekly identity."""
    profile_key, account_key, bucket_id = identity
    if bucket_id not in _WEEKLY_OF_5H:
        return []
    weekly = (profile_key, account_key, _WEEKLY_OF_5H[bucket_id])
    return sorted(
        [(_floor_ms(r.effective_at), 1) for r in counted_resets(conn, weekly, as_of)]
        + [(c.summary.anchor_ms - c.window_minutes * 60_000, 0)
           for c in antigravity_components(conn, weekly, as_of)
           if c.credible and c.opened_by is None])


def _restarted(restarts, start_ms: int, last_ms: int) -> bool:
    """Whether one of them lies in the time that a 5-hour window owns: a
    reset at its very start does, a weekly window that begins with it not."""
    index = bisect.bisect_left(restarts, (start_ms, 1))
    return index < len(restarts) and restarts[index][0] <= last_ms


def crossed_seven_day_reset(conn, view: WindowView, as_of: dt.datetime) -> bool:
    """Whether the pool's weekly quota started again in the time that a
    5-hour window owns, to its last reading that counts: by a counted reset,
    or because a weekly window that no move opened starts there."""
    counted = view.counted
    return bool(counted) and _restarted(
        _weekly_restarts(conn, view.component.identity, as_of),
        _floor_ms(view.segments[0].start), _floor_ms(counted[-1].captured_at))


@dataclasses.dataclass(frozen=True)
class FiveHourBeside:
    """The 5-hour percent of the capture that crossed a weekly percent.
    ``retired``: it counted then and no longer does, because a later capture
    confirmed a reset; ``effective`` is then the value that counts for that
    instant, or None."""

    percent: float
    retired: bool
    effective: "float | None"


def five_hour_beside(conn, crossing: R.Crossing, identity_5h, as_of: dt.datetime,
                     ) -> "FiveHourBeside | None":
    """The 5-hour reading of the crossing's own capture, or None when there
    is none or it already waited when it was captured."""
    row = conn.execute(
        "SELECT receipt_id, captured_at_utc, used_percent, resets_at_utc "
        "FROM antigravity_quota_readings WHERE receipt_id = ? AND bucket_id = ? "
        "AND profile_key = ? AND account_key = ? AND state = 'usable'",
        (crossing.reading.receipt_id, identity_5h[2], identity_5h[0],
         identity_5h[1])).fetchone()
    if row is None:
        return None
    reading = _reading(row)
    percent, order = reading.used_percent, (reading.captured_at, reading.receipt_id)

    whole = _component_at(conn, identity_5h, as_of, reading.raw_reset)
    if not (whole.resets or whole.opened_by or whole.ended_by):
        return FiveHourBeside(percent, False, None)  # every reading counts

    def upto(cut: dt.datetime):
        """The window of the reading, its later readings left out."""
        component = _component_at(conn, identity_5h, cut, reading.raw_reset)
        owner = _successor(conn, component, cut, reading.captured_at)
        return [R.walk(
            [r for r in component_readings(conn, c, cut)
             if (r.captured_at, r.receipt_id) <= order],
            [r for r in c.resets if (r.effective_at, r.first_receipt_id) <= order],
            opened_by=c.opened_by, ended_by=c.ended_by) for c in (component, owner)]

    then, _owner = upto(reading.captured_at)
    if reading.receipt_id not in then.counted:
        return None
    if reading.receipt_id in window_view(conn, whole, as_of).walk.counted:
        return FiveHourBeside(percent, False, None)
    current = upto(as_of)[1].current
    return FiveHourBeside(percent, True,
                          None if current is None else current.used_percent)


# ── per-consumer projections (amendment A1) ───────────────────────────────

@dataclasses.dataclass(frozen=True)
class QuotaIdentity:
    """One quota identity ``(profile_key, account_key, bucket_id)``."""

    profile_key: str
    account_key: str
    bucket_id: str

    @property
    def pool_id(self) -> str:
        return Q.BUCKETS[self.bucket_id][0]

    @property
    def window_minutes(self) -> int:
        return Q.BUCKETS[self.bucket_id][1]

    @property
    def identity(self) -> "tuple[str, str, str]":
        return (self.profile_key, self.account_key, self.bucket_id)


@dataclasses.dataclass(frozen=True)
class QuotaPopulation:
    """Every (profile, account) with a frame as of the read instant."""

    as_of: dt.datetime
    pairs: "tuple[tuple[str, str], ...]"
    profiles: "tuple[str, ...]"
    accounts: "tuple[str, ...]"


def quota_population(conn, as_of: dt.datetime) -> QuotaPopulation:
    """The population as of ``as_of``, from `antigravity_quota_pairs`."""
    pairs = tuple((str(p), str(a)) for p, a in conn.execute(
        "SELECT profile_key, account_key FROM antigravity_quota_pairs "
        "WHERE first_captured_at_utc <= ? ORDER BY profile_key, account_key",
        (_ms(as_of),)))
    return QuotaPopulation(as_of=as_of, pairs=pairs,
                           profiles=tuple(sorted({p for p, _a in pairs})),
                           accounts=tuple(sorted({a for _p, a in pairs})))


def quota_identities(population: QuotaPopulation, *, profile: "str | None" = None,
                     bucket: "str | None" = None, account: "str | None" = None,
                     ) -> "list[QuotaIdentity]":
    """The population's identities, narrowed by a profile key prefix, a
    bucket and an account key; ``--bucket`` never sums."""
    return [QuotaIdentity(p, a, b) for p, a in population.pairs
            for b in Q.BUCKET_IDS
            if (profile is None or p.startswith(profile))
            and (account is None or a == account)
            and (bucket is None or b == bucket)]


def _current_state(conn, identity, cut: str) -> "tuple[str | None, str]":
    """``(plan, state)`` of the identity's bucket in its newest frame (§6.2)."""
    profile_key, account_key, bucket_id = identity
    row = conn.execute(
        "SELECT f.plan, r.state, r.reason FROM antigravity_quota_frames f "
        "JOIN antigravity_quota_readings r ON r.receipt_id = f.receipt_id "
        "AND r.bucket_id = ? WHERE f.profile_key = ? AND f.account_key = ? "
        "AND f.captured_at_utc <= ? "
        "ORDER BY f.captured_at_utc DESC, f.receipt_id DESC LIMIT 1",
        (bucket_id, profile_key, account_key, cut)).fetchone()
    if row is None:
        return None, Q.STATE_ABSENT
    plan, state, reason = row
    if state == Q.STATE_USABLE:
        return plan, Q.STATE_USABLE
    if Q.BUCKETS[bucket_id][1] == 300 and plan in Q.NO_5H_PLANS:
        return plan, Q.NOT_APPLICABLE
    if state == Q.STATE_UNUSABLE:
        return plan, reason or "malformed_bucket"
    return plan, state


def _reading(row) -> AntigravityReading:
    return AntigravityReading(row[0], _parse_stored(row[1]), float(row[2]),
                              _parse_stored(row[3]))


def _newest_reading(conn, identity, as_of: dt.datetime) -> "AntigravityReading | None":
    """The identity's newest usable reading at the cut, whether it counts or
    not, by `idx_antigravity_quota_readings_latest`."""
    profile_key, account_key, bucket_id = identity
    row = conn.execute(
        "SELECT receipt_id, captured_at_utc, used_percent, resets_at_utc "
        "FROM antigravity_quota_readings WHERE profile_key = ? "
        "AND account_key = ? AND bucket_id = ? AND state = 'usable' "
        "AND captured_at_utc <= ? "
        "ORDER BY captured_at_utc DESC, receipt_id DESC LIMIT 1",
        (profile_key, account_key, bucket_id, _ms(as_of))).fetchone()
    return None if row is None else _reading(row)


def _current_readings(conn, identity, as_of: dt.datetime) -> tuple:
    """The current value, the newest reading when it waits, and the current
    window when a reset counts in it (#1260). In a window without one every
    reading counts, so the newest one is the current value and nothing else
    is read."""
    newest = _newest_reading(conn, identity, as_of)
    if newest is None or not counted_resets(conn, identity, as_of):
        return newest, None, None
    component = current_component(conn, identity, as_of)
    if not (component.resets or component.opened_by or component.ended_by):
        return newest, None, None
    view = window_view(conn, component, as_of)
    if view.walk.current is None:
        return newest, None, view
    return view.walk.current, view.walk.waiting, view


def latest_reading(conn, identity, as_of: dt.datetime) -> "AntigravityReading | None":
    """The identity's current value: its newest usable reading that counts."""
    return _current_readings(conn, identity, as_of)[0]


def _freshness(identity, latest: "AntigravityReading | None", as_of: dt.datetime):
    """The shared freshness kernel over the latest usable reading."""
    import _lib_quota
    observations = ([] if latest is None else
                    _observations(identity, latest.raw_reset, (latest,)))
    return _lib_quota.quota_freshness(observations, as_of)


@dataclasses.dataclass(frozen=True)
class IdentityStatus:
    """The current state of one identity: its newest frame's bucket state,
    its latest usable reading that counts (§6.2), a newer one that waits
    because it may show the value from before a reset, and the current window
    when a reset counts in it."""

    ident: QuotaIdentity
    plan: "str | None"
    state: str                      # usable | not_applicable | disabled | absent | <reason>
    latest: "AntigravityReading | None"
    freshness: object               # _lib_quota.QuotaFreshness
    waiting: "AntigravityReading | None" = None
    window: "WindowView | None" = None

    def __getattr__(self, name):
        # The identity's fields (profile_key, bucket_id, …) read through.
        return getattr(object.__getattribute__(self, "ident"), name)


def identity_status(conn, ident: QuotaIdentity, as_of: dt.datetime) -> IdentityStatus:
    plan, state = _current_state(conn, ident.identity, _ms(as_of))
    latest, waiting, window = _current_readings(conn, ident.identity, as_of)
    return IdentityStatus(ident=ident, plan=plan, state=state, latest=latest,
                          freshness=_freshness(ident.identity, latest, as_of),
                          waiting=waiting, window=window)


def any_fresh(conn, population: QuotaPopulation) -> bool:
    """Whether any identity of the population has fresh evidence (§6.2)."""
    for ident in quota_identities(population):
        latest = latest_reading(conn, ident.identity, population.as_of)
        if (latest is not None and _freshness(
                ident.identity, latest, population.as_of).state == "fresh"):
            return True
    return False


def history_points(conn, identity, as_of: dt.datetime, *,
                   since: "dt.datetime | None" = None,
                   until: "dt.datetime | None" = None) -> "list[tuple]":
    """The identity's interpreted history at the cut (§6.9 ``history``):
    usable readings joined to their components, consecutive equal
    ``(used_percent, component.end)`` points collapsed in
    ``(captured, component.end, receipt_id)`` order — the kernel's physical
    order and duplicate rule — then ``--since``/``--until`` applied, so a
    run that started before ``--since`` stays excluded. Each point is
    ``(captured_at, used_percent, raw reset, cycle anchor)`` in wire text."""
    return [(_wire_text(c), v, _wire_text(rr), a)
            for c, v, rr, a in _history_rows(conn, identity, as_of, since, until)]


def _history_rows(conn, identity, as_of: dt.datetime, since, until,
                  template: "str | None" = None) -> list:
    """``history_points`` with its instants in the STORED text form (the
    cycle anchor is already wire text), or each point formatted as
    ``template % point`` when a template is given. The history leaf
    formats a year of dense history (about 200,000 points) this way and
    converts the instants to wire text once over the joined text: in a
    stored ``…mmmZ`` instant ``.000Z`` can only be its end."""
    components = antigravity_components(conn, identity, as_of)
    if not components:
        return []
    profile_key, account_key, bucket_id = identity
    # Readings arrive in physical (capture, receipt) order from the partial
    # latest index. Each belongs to the component whose member-reset range
    # holds its reset, bisected only when a reading leaves the current
    # range. The kernel's order is (capture, component end, receipt), which
    # differs only inside a run of equal captures; such a run is re-sorted
    # (stably, so receipt order holds) and the pass repeated.
    los = [c.lo_ms for c in components]
    ends = [c.hi_ms for c in components]
    anchors = [_ms_wire(c.summary.anchor_ms) for c in components]
    bounded = since is not None or until is not None
    lower = "" if since is None else _ceil_ms_text(since)
    upper = "~" if until is None else _ceil_ms_text(until)
    rows = conn.execute(
        "SELECT captured_at_utc, reset_ms, used_percent, resets_at_utc "
        "FROM antigravity_quota_readings WHERE profile_key = ? AND account_key = ? "
        "AND bucket_id = ? AND state = 'usable' AND captured_at_utc <= ? "
        "ORDER BY captured_at_utc, receipt_id",
        (profile_key, account_key, bucket_id, _ms(as_of))).fetchall()
    where = bisect.bisect_right
    count = len(los)
    infinity = float("inf")

    def collapse(ordered, ties_sorted: bool) -> "list | None":
        shown = []
        keep = shown.append
        lo = hi = infinity          # the current component's reset range
        e = a = pv = pe = pc = None
        for c, reset, v, rr in ordered:
            if not lo <= reset < hi:
                slot = where(los, reset) - 1
                lo = los[slot] if slot >= 0 else -infinity
                hi = los[slot + 1] if slot + 1 < count else infinity
                e, a = ends[slot], anchors[slot]
            if c == pc and e < pe and not ties_sorted:
                return None
            if (pv != v or pe != e) and (not bounded or lower <= c < upper):
                keep((c, v, rr, a) if template is None else template % (c, v, rr, a))
            pv, pe, pc = v, e, c
        return shown

    shown = collapse(rows, False)
    if shown is None:
        # Equal captures out of component-end order: sort each run of equal
        # captures by its components' ends.
        def end_of(row):
            return ends[where(los, row[1]) - 1]
        ordered, run = [], []
        for row in rows:
            if run and row[0] != run[0][0]:
                ordered.extend(sorted(run, key=end_of))
                run = []
            run.append(row)
        ordered.extend(sorted(run, key=end_of))
        shown = collapse(ordered, True)
    return shown


@dataclasses.dataclass(frozen=True)
class AntigravityBlock:
    """One credible cycle's block (§6.9 ``blocks``): its first physical
    reading and the first reading of its final logical run, the kernel's
    ``build_blocks`` first and last points. In a window with a counted reset
    both come from the readings that count, and ``view`` has its segments.
    ``crossed_seven_day_reset`` is for a 5-hour block only."""

    component: AntigravityComponent
    first_at: str
    first_percent: float
    last_at: str
    current_percent: float
    view: "WindowView | None" = None
    crossed_seven_day_reset: bool = False

    @property
    def cycle(self) -> AntigravityComponent:
        return self.component


def identity_blocks(conn, identity, as_of: dt.datetime,
                    ) -> "tuple[list[AntigravityBlock], list[AntigravityComponent]]":
    """``(blocks, withheld)`` at the cut: a block per credible component,
    and each ambiguous component (its physical time bounds are its first
    and last keys)."""
    profile_key, account_key, bucket_id = identity
    blocks, withheld, seeks = [], [], []
    restarts = _weekly_restarts(conn, identity, as_of)
    for component in antigravity_components(conn, identity, as_of):
        if not component.credible:
            withheld.append(component)
            continue
        summary = component.summary
        if component.resets or component.opened_by or component.ended_by:
            view = window_view(conn, component, as_of)
            counted = view.counted
            if counted:
                last = len(counted) - 1
                while last and counted[last - 1].used_percent == counted[-1].used_percent:
                    last -= 1
                blocks.append(AntigravityBlock(
                    component, _ms(counted[0].captured_at), counted[0].used_percent,
                    _ms(counted[last].captured_at), counted[-1].used_percent, view,
                    bool(restarts) and _restarted(
                        restarts, _floor_ms(view.segments[0].start),
                        _floor_ms(counted[-1].captured_at))))
                continue
        if summary.diff_at is not None:
            seeks.append([len(blocks), summary.lo_ms, summary.hi_ms, summary.diff_at,
                          summary.diff_id])
        blocks.append(AntigravityBlock(component, summary.first_at,
                                       summary.first_percent, summary.first_at,
                                       summary.first_percent,
                                       crossed_seven_day_reset=bool(restarts) and _restarted(
                                           restarts, summary.anchor_ms
                                           - component.window_minutes * 60_000,
                                           _floor_ms(_parse_stored(summary.last_at)))))
    if seeks:
        # One statement seeks every block's final logical run: the first
        # reading after its saved last-differing key (§6.9, amendment A1).
        for k, last_at, current in conn.execute(
                "WITH d(k, lo, hi, at, id) AS (SELECT json_extract(value, '$[0]'), "
                "json_extract(value, '$[1]'), json_extract(value, '$[2]'), "
                "json_extract(value, '$[3]'), json_extract(value, '$[4]') "
                "FROM json_each(:seeks)), "
                "f(k, rid) AS (SELECT d.k, (SELECT r.rowid "
                "FROM antigravity_quota_readings AS r WHERE r.profile_key = :p "
                "AND r.account_key = :a AND r.bucket_id = :b "
                "AND r.state = 'usable' AND r.reset_ms BETWEEN d.lo AND d.hi "
                "AND r.captured_at_utc >= d.at AND r.captured_at_utc <= :cut "
                "AND (r.captured_at_utc > d.at OR r.receipt_id > d.id) "
                "ORDER BY r.captured_at_utc, r.receipt_id LIMIT 1) FROM d) "
                "SELECT f.k, r.captured_at_utc, r.used_percent FROM f "
                "JOIN antigravity_quota_readings AS r ON r.rowid = f.rid",
                {"seeks": json.dumps(seeks), "p": profile_key, "a": account_key,
                 "b": bucket_id, "cut": _ms(as_of)}):
            block = blocks[k]
            blocks[k] = dataclasses.replace(block, last_at=last_at,
                                            current_percent=float(current))
    return blocks, withheld


def identity_forecast(conn, status: IdentityStatus, as_of: dt.datetime,
                      ) -> "tuple[object, str | None]":
    """``(forecast, withheld reason)`` (§6.9 ``forecast``): ``forecast_quota``
    over the latest component's physical suffix after its last gap longer
    than the freshness bound. After a reset the pace is what was used since
    its segment started, and only valid readings from there on count
    (#1256, #1260). A reading that made a percent count is a sample of use
    even while its own percent waits."""
    import _lib_quota
    if status.state != Q.STATE_USABLE:
        return None, status.state
    latest = status.latest
    if latest is None:
        return None, "unavailable"
    identity = status.ident.identity
    current = _component_at(conn, identity, as_of, latest.raw_reset)
    if not current.credible:
        return None, RESET_AMBIGUOUS
    if not (current.resets or current.opened_by or current.ended_by):
        readings, pace = component_readings(conn, current, as_of), {}
    else:
        # The window's end can be later than one reading's own reset.
        if as_of >= latest.raw_reset:
            return None, CYCLE_ENDED
        view = window_view(conn, current, as_of)
        segment = view.segments[-1]
        since = (segment.start, segment.first.receipt_id)
        support = {c.support.receipt_id for c in view.walk.crossings
                   if c.segment == segment.index}
        after = [r for r in view.readings if r.captured_at < r.raw_reset
                 and (r.captured_at, r.receipt_id) >= since]
        readings = [r for r in after if r.receipt_id in view.walk.counted]
        pace = {"pace_start": segment.start, "pace_base": segment.base_percent,
                "evidence": _observations(identity, current.end, _last_run(
                    [r for r in after if r.receipt_id in view.walk.counted
                     or r.receipt_id in support], current.window_minutes))}
    return (_lib_quota.forecast_quota(
        _observations(identity, current.end, _last_run(readings, current.window_minutes)),
        as_of, **pace), None)


def _last_run(readings, window_minutes: int) -> list:
    """The readings after their last gap longer than the freshness bound."""
    bound = Q.stale_after_seconds(window_minutes)
    for i in range(len(readings) - 1, 0, -1):
        gap = readings[i].captured_at - readings[i - 1].captured_at
        if gap.total_seconds() > bound:
            return readings[i:]
    return readings


def has_cycles(conn, identity, as_of: dt.datetime) -> bool:
    """Whether the identity has any usable reading at the cut."""
    profile_key, account_key, bucket_id = identity
    return conn.execute(
        "SELECT 1 FROM antigravity_quota_readings WHERE profile_key = ? "
        "AND account_key = ? AND bucket_id = ? AND state = 'usable' "
        "AND captured_at_utc <= ? LIMIT 1",
        (profile_key, account_key, bucket_id, _ms(as_of))).fetchone() is not None


def select_reset_cycle(conn, identity, as_of: dt.datetime, reset_at: dt.datetime,
                       ) -> "AntigravityCycle | SelectorError":
    """The cycle a ``--reset-at`` names (§6.7): the component with
    ``reset_at`` as an exact member at the cut, else the ones with a member
    within the tolerance (inclusive); else a typed ``reset_not_found`` or
    ``reset_ambiguous``. A link printed before a bridge therefore selects the
    same cycle afterwards. Resolved over the raw reset index and the
    effective intervals at the cut; only the selected component's readings
    are loaded."""
    profile_key, account_key, bucket_id = identity
    cut = _ms(as_of)
    micros = (reset_at.astimezone(dt.timezone.utc) - Q.ms_instant(0)) // dt.timedelta(
        microseconds=1)
    resets: "list[int]" = []
    if micros % 1000 == 0:
        exact = micros // 1000
        if conn.execute(
                "SELECT 1 FROM antigravity_quota_readings WHERE profile_key = ? "
                "AND account_key = ? AND bucket_id = ? AND state = 'usable' "
                "AND reset_ms = ? AND captured_at_utc <= ? LIMIT 1",
                (profile_key, account_key, bucket_id, exact, cut)).fetchone():
            resets = [exact]
    if not resets:
        tolerance_us = ANTIGRAVITY_RESET_ANCHOR_TOLERANCE_SECONDS * 1_000_000
        lo = -(-(micros - tolerance_us) // 1000)
        hi = (micros + tolerance_us) // 1000
        resets = [int(r) for (r,) in conn.execute(
            "SELECT DISTINCT reset_ms FROM antigravity_quota_readings "
            "WHERE profile_key = ? AND account_key = ? AND bucket_id = ? "
            "AND state = 'usable' AND reset_ms BETWEEN ? AND ? "
            "AND captured_at_utc <= ? ORDER BY reset_ms",
            (profile_key, account_key, bucket_id, lo, hi, cut))]
    if not resets:
        return SelectorError(RESET_NOT_FOUND)
    chosen = [c for c in antigravity_components(
        conn, identity, as_of, lo_ms=resets[0], hi_ms=resets[-1])
        if any(c.lo_ms <= r <= c.hi_ms for r in resets)]
    if len(chosen) > 1 or not chosen[0].credible:
        return SelectorError(RESET_AMBIGUOUS, tuple(c.anchor for c in chosen))
    return as_cycle(conn, chosen[0], as_of)


def select_cycle_ago(conn, identity, as_of: dt.datetime, ago: int,
                     ) -> "AntigravityCycle | SelectorError | int":
    """The cycle ``ago`` windows back from the newest that `quota blocks`
    lists, withheld ones included (#1278), or how many there are when it is
    past the oldest."""
    components = antigravity_components(conn, identity, as_of)
    if ago >= len(components):
        return len(components)
    chosen = components[-1 - ago]
    if not chosen.credible:
        return SelectorError(RESET_AMBIGUOUS, (chosen.anchor,))
    return as_cycle(conn, chosen, as_of)


def report_components(conn, identity, as_of: dt.datetime, weeks: int,
                      ) -> "list[tuple[AntigravityComponent, tuple | None]]":
    """The newest ``weeks`` components with, for each credible one, the
    ``(captured_at, used_percent)`` of its last reading captured strictly
    before its end (else its last reading) (§6.10), of those that count when
    a reset counts in it."""
    profile_key, account_key, bucket_id = identity
    out = []
    for component in antigravity_components(conn, identity, as_of, newest=weeks):
        if not component.credible:
            out.append((component, None))
            continue
        summary = component.summary
        if component.resets or component.opened_by or component.ended_by:
            counted = window_view(conn, component, as_of).counted
            before = [r for r in counted if r.captured_at < component.end] or counted
            if before:
                out.append((component, (_ms(before[-1].captured_at),
                                        before[-1].used_percent)))
                continue
        end_text = _ms(component.end)
        last = (summary.last_at, summary.last_percent)
        if summary.last_at >= end_text:
            row = conn.execute(
                "SELECT captured_at_utc, used_percent "
                "FROM antigravity_quota_readings WHERE profile_key = ? "
                "AND account_key = ? AND bucket_id = ? AND state = 'usable' "
                "AND reset_ms BETWEEN ? AND ? AND captured_at_utc <= ? "
                "AND captured_at_utc < ? "
                "ORDER BY captured_at_utc DESC, receipt_id DESC LIMIT 1",
                (profile_key, account_key, bucket_id, summary.lo_ms,
                 summary.hi_ms, _ms(as_of), end_text)).fetchone()
            if row is not None:
                last = (row[0], float(row[1]))
        out.append((component, last))
    return out


def live_cycles(conn, identity, *, horizon: dt.datetime, now: dt.datetime,
                ) -> "list[AntigravityCycle]":
    """Settlement's cycles (§6.12): the credible components live at ``now``
    (``now < end`` and no move ended it) as of the evidence cut ``horizon``,
    with their members and readings at that cut. Only potentially live components and their
    credibility neighbours are read."""
    return [as_cycle(conn, c, horizon)
            for c in antigravity_components(conn, identity, horizon,
                                            lo_ms=_floor_ms(now) + 1)
            if c.credible and c.live(now)]


# ── installation state (§6.2) ─────────────────────────────────────────────

INSTALL_APP_IDE_ONLY = "app_ide_only"
INSTALL_NOT_INSTALLED = "integration_not_installed"
INSTALL_AWAITING = "awaiting_first_reading"
INSTALL_STALE = "stale"
INSTALL_CURRENT = "current"
#: Appendix C.
EMPTY_LINE = "No Antigravity quota history."
INSTALL_LINES = {
    INSTALL_APP_IDE_ONLY: ("Antigravity quota comes only from the agy CLI status"
                           " line; the App and IDE do not provide it."),
    INSTALL_NOT_INSTALLED: ("Run cctally setup --antigravity to record quota from"
                            " the agy status line."),
    INSTALL_AWAITING: "Waiting for the first agy status-line reading.",
}
NOT_APPLICABLE_LINE = "n/a — this plan has no 5-hour window"
AMBIGUOUS_LINE = "Reset times in this window could not be separated into cycles."
#: While an earlier reset may still be found (#1260), nothing is shown.
RESETS_PENDING = "quotaResetsPending"
PENDING_LINE = ("Antigravity quota is being checked for earlier resets. "
                "Try again in a moment.")
EMPTY_SEGMENT_LINE = "(post-credit segment, no milestones crossed yet)"


def installation_state(population: QuotaPopulation, data_dir, *, fresh: bool,
                       discovery=None) -> str:
    """The machine's §6.2 installation state: from the readings when any
    frame exists (``fresh`` is `any_fresh` over the unfiltered population),
    else from the setup manifest and the discovered roots. Reads only
    (``realpath``/``stat`` and the manifest)."""
    if population.profiles:
        return INSTALL_CURRENT if fresh else INSTALL_STALE
    manifest = _manifest(pathlib.Path(os.fspath(data_dir)))
    if manifest.get("state") in WORKER_STATES:
        return INSTALL_AWAITING
    if discovery is None:
        import _cctally_antigravity_ingest
        discovery = _cctally_antigravity_ingest.default_discovery()
    roles = {root.role for root in discovery.roots if root.exists}
    if "cli" not in roles and roles & {"app", "ide"}:
        return INSTALL_APP_IDE_ONLY
    return INSTALL_NOT_INSTALLED


# ── `cctally antigravity quota …` (§6.9) ──────────────────────────────────

def _cctally():
    return sys.modules["cctally"]


def _iso(value: "dt.datetime | None") -> "str | None":
    if value is None:
        return None
    value = value.astimezone(dt.timezone.utc)
    if value.microsecond:
        return Q.format_utc_ms(value)
    return value.strftime("%Y-%m-%dT%H:%M:%SZ")


def _unique_prefix(key: str, population, *, minimum: int = 8) -> str:
    others = [k for k in population if k != key]
    for size in range(minimum, len(key) + 1):
        if not any(k.startswith(key[:size]) for k in others):
            return key[:size]
    return key


@dataclasses.dataclass(frozen=True)
class _Registry:
    """What the renderers need from the account registry (R8, §6.8)."""

    decorated: bool
    labels: "dict[str, str]"
    all_keys: "tuple[str, ...]"

    def label(self, key: str) -> str:
        if key == Q.UNATTRIBUTED:
            return "Unattributed"
        return self.labels.get(key) or key[:8]

    def selector(self, key: str) -> str:
        if key == Q.UNATTRIBUTED:
            return Q.UNATTRIBUTED
        return _unique_prefix(key, self.all_keys)


def _load_registry(conn) -> _Registry:
    import _cctally_account
    rows = _cctally_account.load_accounts(conn, "antigravity")
    labels = _cctally_account.display_label_map_from_rows(rows)
    keys = tuple(r[0] for r in conn.execute("SELECT account_key FROM accounts"))
    real = sum(1 for r in rows if r["account_key"] != Q.UNATTRIBUTED)
    return _Registry(decorated=real > 1, labels=labels, all_keys=keys)


def _status_label(view) -> str:
    return f"{Q.POOL_LABELS[view.pool_id]} {Q.WINDOW_LABELS[view.window_minutes]}"


class _Render:
    """Labels, wires and selectors over one read (§6.9)."""

    def __init__(self, population: QuotaPopulation, registry: _Registry, account_key):
        self.population = population  # the unfiltered read: selectors must
        # be unique within it, whatever the leaf's own selection
        self.registry = registry
        self.account_key = account_key
        self.multi_profile = len(population.profiles) > 1

    def label(self, view) -> str:
        parts = [_status_label(view)]
        if self.multi_profile:
            parts.append(f"profile {_unique_prefix(view.profile_key, self.population.profiles)}")
        if self.registry.decorated:
            parts.append(self.registry.label(view.account_key))
        return " · ".join(parts)

    def identity_wire(self, view) -> dict:
        body = {"profileKey": view.profile_key, "poolId": view.pool_id,
                "bucketId": view.bucket_id, "windowMinutes": view.window_minutes,
                "label": self.label(view)}
        if self.registry.decorated or self.account_key is not None:
            body["accountKey"] = view.account_key
            body["accountLabel"] = self.registry.label(view.account_key)
        return body

    def breakdown_command(self, view, cycle, *, anchor_text: "str | None" = None,
                          segment: "int | None" = None) -> str:
        """The next command for one cycle (§6.12): ``--profile`` when there
        is more than one profile, ``--account`` when the unqualified command
        would select more than one row, and ``--segment`` for one segment."""
        parts = ["cctally antigravity quota breakdown", "--bucket", view.bucket_id,
                 "--reset-at", anchor_text or _iso(cycle.anchor)]
        if self.multi_profile:
            parts += ["--profile", _unique_prefix(view.profile_key,
                                                  self.population.profiles)]
        # Every pair carries all four buckets, so the rivals are the
        # profile's accounts.
        rivals = {a for p, a in self.population.pairs if p == view.profile_key}
        if len(rivals) > 1:
            parts += ["--account", self.registry.selector(view.account_key)]
        if segment is not None:
            parts += ["--segment", str(segment)]
        return " ".join(parts)


def _state_wire(view) -> "tuple[str, str | None]":
    if view.state in (Q.STATE_USABLE, Q.NOT_APPLICABLE, Q.STATE_DISABLED,
                      Q.STATE_ABSENT):
        return view.state, None
    return Q.STATE_UNUSABLE, view.state


def _freshness_wire(freshness) -> dict:
    return {"state": freshness.state, "capturedAt": _iso(freshness.captured_at),
            "ageSeconds": freshness.age_seconds,
            "staleAfterSeconds": freshness.stale_after_seconds}


def _state_text(view) -> "str | None":
    """The current-state suffix (§6.2, Appendix C), or None when usable."""
    if view.state == Q.STATE_USABLE:
        return None
    if view.state == Q.NOT_APPLICABLE:
        return NOT_APPLICABLE_LINE
    if view.state in (Q.STATE_DISABLED, Q.STATE_ABSENT):
        return view.state
    return f"latest reading unusable: {view.state}"


def _age_text(seconds: int) -> str:
    return Q.format_countdown(max(0, seconds))


class _LeafError(Exception):
    """A usage error or a refusal; ``code`` 3 when a later try can succeed."""

    def __init__(self, message: str, code: int = 2):
        super().__init__(message)
        self.code = code


def _leaf_context(args):
    """Parse the time flags, drain and resolve ``--account``. Raises
    ``_LeafError`` (exit 2) on a usage error and returns ``(as_of, since,
    until, reset_at, account_key, style)`` or an exit code; ``style`` is the
    zone the leaf's text shows (#1278). Each leaf then reads only its own
    projection in one stats session (amendment A1)."""
    import _cctally_core as core
    import _cctally_quota as CQ
    c = _cctally()
    config = c.read_config_only(getattr(args, "config", None))
    style = c.resolve_instant_style(args, config)
    try:
        as_of = CQ._parse_as_of(getattr(args, "as_of", None))
        since = until = None
        if getattr(args, "since", None) or getattr(args, "until", None):
            display_tz = c.resolve_date_zone(args, config)
            since = CQ._parse_range_bound(getattr(args, "since", None),
                                          display_tz=display_tz, option="--since")
            until = CQ._parse_range_bound(getattr(args, "until", None),
                                          display_tz=display_tz, option="--until")
            if since is not None and until is not None and until <= since:
                raise CQ.QuotaCLIError("--until must be after --since")
        reset_at = None
        if getattr(args, "reset_at", None) is not None:
            reset_at = CQ._parse_reset_at(args.reset_at)
    except CQ.QuotaCLIError as exc:
        raise _LeafError(str(exc)) from exc
    data_dir = core.APP_DIR
    no_sync = bool(getattr(args, "no_sync", False) or getattr(args, "yes", False))
    if not no_sync:  # a correction folds under its own lease instead
        cli_drain(data_dir, wait_s=2.0)
    AR.ensure_evaluated(data_dir, no_sync=no_sync)
    account_key, acct_exit = c.resolve_account_filter(args, "antigravity")
    if acct_exit is not None:
        return acct_exit
    return as_of, since, until, reset_at, account_key, style


@dataclasses.dataclass(frozen=True)
class _Read:
    """One leaf's shared read: the population, the leaf's identities, the
    renderer and the installation state, all in the leaf's stats session,
    and the zone of its text."""

    conn: object
    as_of: dt.datetime
    identities: "list[QuotaIdentity]"
    render: "_Render"
    state: str
    style: object

    def at(self, value: "str | dt.datetime") -> str:
        """An instant of the text output. Localizing is the last step: rows
        are ordered and selectors are printed in UTC (#1278)."""
        return self.style.wire(value if isinstance(value, str) else _iso(value))


def _leaf_read(conn, args, as_of, account_key, style) -> _Read:
    import _cctally_core as core
    population = quota_population(conn, as_of)
    registry = _load_registry(conn)
    identities = quota_identities(
        population, profile=getattr(args, "profile", None),
        bucket=getattr(args, "bucket", None), account=account_key)
    state = installation_state(population, core.APP_DIR,
                               fresh=any_fresh(conn, population))
    return _Read(conn, as_of, identities, _Render(population, registry, account_key),
                 state, style)


def _payload(as_of, registry, account_key, state, **body) -> dict:
    payload = {"source": "antigravity", "generatedAt": _iso(as_of),
               "freshnessSource": "status-line", "installationState": state}
    payload.update(body)
    if account_key is not None:
        payload["accountKey"] = account_key
        payload["accountLabel"] = registry.label(account_key)
    return payload


def _emit(args, payload: dict, rows: "list[str]", *, version: int = 1) -> int:
    if getattr(args, "json", False):
        from _lib_json_envelope import stamp_schema_version
        print(json.dumps(stamp_schema_version(payload, version=version),
                         ensure_ascii=False))
    else:
        print("\n".join(rows))
    return 0


def _empty_rows(state: str) -> "list[str]":
    rows = [EMPTY_LINE]
    if state in INSTALL_LINES:
        rows.append(INSTALL_LINES[state])
    return rows


#: The first line of each list leaf (`statusline` has none) and the arrays of
#: its JSON.
_LIST_LEAVES = {
    "history": ("Antigravity quota history · status-line", ("windows",)),
    "statusline": (None, ("windows",)),
    "forecast": ("Antigravity quota forecast · status-line", ("forecasts",)),
    "blocks": ("Antigravity quota blocks · status-line", ("blocks", "withheld")),
    "reset": ("Antigravity quota resets", ("resets",)),
}


def _leaf_pending(args, read: _Read, leaf: str) -> int:
    """A list that may still change says so instead of its rows."""
    title, arrays = _LIST_LEAVES[leaf]
    payload = _payload(read.as_of, read.render.registry, read.render.account_key,
                       read.state, **{name: [] for name in arrays},
                       withheldReason=RESETS_PENDING)
    return _emit(args, payload, ([title] if title else []) + [PENDING_LINE])


def _reset_wire(reset: R.Reset) -> dict:
    """What `history` and `reset` say of one stored reset."""
    return {"id": reset.id, "kind": reset.kind, "effectiveAt": _iso(reset.effective_at),
            "resetsAt": _iso(reset.resets_at),
            **({"previousResetsAt": _iso(reset.previous_resets_at)}
               if reset.previous_resets_at is not None else {}),
            "priorPercent": reset.prior_percent, "firstPercent": reset.first_percent}


def _fall_text(reset: R.Reset) -> str:
    return f"{reset.kind} {reset.prior_percent:.1f}% → {reset.first_percent:.1f}%"


#: One history point (``_history_rows``' 4-tuple) in each output form,
#: formatted in one ``%`` per point; the joined points then get their wire
#: instants. The JSON form is exactly what ``json.dumps(…,
#: ensure_ascii=False)`` gives the observation dict: its strings are
#: instants (ASCII, nothing to escape) and ``%r`` is the ``float.__repr__``
#: json uses for a finite float. ``%.0s`` drops the anchor from the text
#: form.
_HISTORY_JSON_POINT = ('{"capturedAt": "%s", "usedPercent": %r, "resetsAt": "%s", '
                       '"cycleResetAt": "%s"}')
_HISTORY_TEXT_POINT = "  %s  %.1f%%  reset %s%.0s"
_STORED_INSTANT = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z")
#: Stands in for the windows in the envelope while it is encoded; a JSON
#: string can never hold it unescaped, so its quoted form is unique.
_HISTORY_WINDOWS_SLOT = "\u0000agq-history-windows\u0000"


def _uncounted_points(conn, identity, as_of: dt.datetime, template: str) -> "set[str]":
    """The history points, as ``template`` prints them, that do not count
    after a reset. Only the windows with one are read."""
    out = set()
    for component in antigravity_components(conn, identity, as_of):
        if not (component.resets or component.opened_by or component.ended_by):
            continue
        view = window_view(conn, component, as_of)
        anchor = _ms_wire(component.summary.anchor_ms)
        out.update(template % (_ms(r.captured_at), r.used_percent, _ms(r.raw_reset), anchor)
                   for r in view.readings if r.receipt_id not in view.walk.counted)
    return out


def _leaf_history(args, read: _Read, since, until) -> int:
    """A year of dense history is about 200,000 points: they are never
    built as dicts, and the JSON form is written in pieces around an
    envelope encoded once without them (byte for byte what encoding the
    whole payload in one ``json.dumps`` gives)."""
    as_json = bool(getattr(args, "json", False))
    windows = []
    rows = [_LIST_LEAVES["history"][0]]
    render, as_of = read.render, read.as_of
    template = _HISTORY_JSON_POINT if as_json else _HISTORY_TEXT_POINT
    for ident in read.identities:
        shown = _history_rows(read.conn, ident.identity, as_of, since, until,
                              template)
        if not shown:
            continue
        view = identity_status(read.conn, ident, as_of)
        resets = counted_resets(read.conn, ident.identity, as_of)
        if resets:
            uncounted = _uncounted_points(read.conn, ident.identity, as_of, template)
            shown = [(p[:-1] + ', "counted": false}' if as_json else p + " · not counted")
                     if p in uncounted else p for p in shown]
            resets = [r for r in resets
                      if (since is None or r.effective_at >= since)
                      and (until is None or r.effective_at < until)]
        if as_json:
            kind, reason = _state_wire(view)
            head = json.dumps({**render.identity_wire(view), "state": kind,
                               "reason": reason,
                               "freshness": _freshness_wire(view.freshness)},
                              ensure_ascii=False)
            tail = "]}" if not resets else '], "resets": %s}' % json.dumps(
                [_reset_wire(r) for r in resets], ensure_ascii=False)
            windows.append((head[:-1] + ', "observations": [',
                            ", ".join(shown).replace(".000Z", "Z"), tail))
        else:
            windows.append(True)
            for reset in reversed(resets):
                at = _ms(reset.effective_at)
                shown.insert(bisect.bisect_left(shown, f"  {at}"),
                             f"  ⚡ reset {_fall_text(reset)}  {at}")
            rows.append(render.label(view))
            points = "\n".join(shown)
            rows.append(points.replace(".000Z", "Z") if read.style.utc else
                        _STORED_INSTANT.sub(
                            lambda found: read.at(_wire_text(found[0])), points))
    if not as_json:
        if not windows:
            rows.extend(_empty_rows(read.state))
        print("\n".join(rows))
        return 0
    from _lib_json_envelope import stamp_schema_version
    payload = _payload(as_of, render.registry, render.account_key, read.state,
                       windows=_HISTORY_WINDOWS_SLOT)
    text = json.dumps(stamp_schema_version(payload), ensure_ascii=False)
    before, slot, after = text.partition(json.dumps(_HISTORY_WINDOWS_SLOT))
    if not slot:
        raise RuntimeError("the windows slot is missing from the history envelope")
    write = sys.stdout.write
    write(before)
    write("[")
    for index, (head, points, tail) in enumerate(windows):
        if index:
            write(", ")
        write(head)
        write(points)
        write(tail)
    write("]")
    write(after)
    write("\n")
    return 0


def _statusline_status(view: IdentityStatus) -> str:
    if view.state != Q.STATE_USABLE and view.latest is None:
        return _state_wire(view)[0]
    if view.freshness.state == "future":
        return "future"
    if view.latest is None:
        return "unavailable"
    if view.freshness.state == "stale":
        return "stale"
    return "ok"


def _current_segment(view: IdentityStatus) -> dict:
    """The ``segment`` key of a window's row when a reset counts in it."""
    window = view.window
    return {} if window is None else {"segment": segment_wire(window, window.segments[-1])}


def _leaf_statusline(args, read: _Read) -> int:
    windows = []
    rows = []
    render = read.render
    for ident in read.identities:
        view = identity_status(read.conn, ident, read.as_of)
        status = _statusline_status(view)
        kind, reason = _state_wire(view)
        latest = view.latest
        windows.append({**render.identity_wire(view), "state": kind, "reason": reason,
                        "status": status,
                        "freshness": _freshness_wire(view.freshness),
                        "current": None if latest is None else {
                            "usedPercent": latest.used_percent,
                            "resetsAt": _iso(latest.raw_reset)}})
        if view.waiting is not None:
            windows[-1]["waitingReading"] = {
                "usedPercent": view.waiting.used_percent,
                "capturedAt": _iso(view.waiting.captured_at)}
        windows[-1].update(_current_segment(view))
        if view.state == Q.NOT_APPLICABLE and latest is None:
            row = f"{render.label(view)} · {NOT_APPLICABLE_LINE}"
        elif latest is None:
            row = f"{render.label(view)} · unavailable"
            suffix = _state_text(view)
            if suffix:
                row += f" · {suffix}"
        else:
            row = (f"{render.label(view)} · {latest.used_percent:.1f}% · resets "
                   f"{read.at(latest.raw_reset)}")
            if status == "future":
                row += " · FUTURE DATA"
            elif status == "stale":
                row += f" · Last reading {_age_text(view.freshness.age_seconds)} ago"
            suffix = _state_text(view)
            if suffix:
                row += f" · {suffix}"
        rows.append(row)
        if view.waiting is not None:
            rows.append(f"  newest reading {view.waiting.used_percent:.1f}% at "
                        f"{read.at(view.waiting.captured_at)} is not counted yet: it may "
                        "be from before the reset")
    if not rows:
        rows = _empty_rows(read.state)
    payload = _payload(read.as_of, render.registry, render.account_key, read.state,
                       windows=windows)
    return _emit(args, payload, rows)


_WITHHELD_TEXT = {RESET_AMBIGUOUS: AMBIGUOUS_LINE, Q.NOT_APPLICABLE: NOT_APPLICABLE_LINE,
                  CYCLE_ENDED: "No reading for this cycle yet."}


def _leaf_forecast(args, read: _Read) -> int:
    forecasts = []
    rows = [_LIST_LEAVES["forecast"][0]]
    render = read.render
    for ident in read.identities:
        view = identity_status(read.conn, ident, read.as_of)
        f, why = identity_forecast(read.conn, view, read.as_of)
        kind, reason = _state_wire(view)
        body = {**render.identity_wire(view), "state": kind,
                "reason": why if f is None else reason,
                "freshness": _freshness_wire(view.freshness),
                "status": "withheld" if f is None else f.status,
                "currentPercent": None if f is None else f.current_percent,
                "ratePercentPerHour": None if f is None else f.rate_percent_per_hour,
                "projectedPercent": None if f is None else f.projected_percent,
                "resetsAt": None if f is None else _iso(f.resets_at),
                "remainingSeconds": None if f is None else f.remaining_seconds,
                "sampleCount": 0 if f is None else f.sample_count,
                "sampleSpanSeconds": 0 if f is None else f.sample_span_seconds,
                "confidence": None if f is None else f.confidence,
                **_current_segment(view)}
        forecasts.append(body)
        if f is None:
            text = _WITHHELD_TEXT.get(why) or _state_text(view) or str(why)
            rows.append(f"{render.label(view)} · withheld · {text}")
            continue
        row = f"{render.label(view)} · {f.status}"
        if f.current_percent is not None:
            row += f" · current {float(f.current_percent):.1f}%"
        if f.projected_percent is not None:
            row += f" · projected {float(f.projected_percent):.1f}%"
        if not read.style.utc and f.resets_at is not None:
            row += f" · resets {read.at(f.resets_at)}"
        rows.append(row)
    if len(rows) == 1:
        rows.extend(_empty_rows(read.state))
    payload = _payload(read.as_of, render.registry, render.account_key, read.state,
                       forecasts=forecasts)
    return _emit(args, payload, rows)


def _leaf_blocks(args, read: _Read, since, until) -> int:
    blocks = []
    withheld = []
    rows = [_LIST_LEAVES["blocks"][0]]
    render = read.render
    text = not getattr(args, "json", False)
    since_text = None if since is None else _ceil_ms_text(since)
    until_text = None if until is None else _ceil_ms_text(until)
    shown = False
    for ident in read.identities:
        credible, ambiguous = identity_blocks(read.conn, ident.identity, read.as_of)
        wire = render.identity_wire(ident)
        label = render.label(ident) if text else None
        for block in credible:
            cycle = block.component
            if since_text is not None and block.last_at < since_text:
                continue
            if until_text is not None and block.first_at >= until_text:
                continue
            summary = cycle.summary
            anchor = _ms_wire(summary.anchor_ms)
            command = render.breakdown_command(ident, cycle, anchor_text=anchor)
            blocks.append({**wire,
                           "resetAt": anchor,
                           "nominalStartAt": _ms_wire(
                               summary.anchor_ms - cycle.window_minutes * 60_000),
                           "endsAt": _ms_wire(summary.hi_ms),
                           "firstObservedAt": _wire_text(block.first_at),
                           "lastObservedAt": _wire_text(block.last_at),
                           "firstPercent": block.first_percent,
                           "currentPercent": block.current_percent,
                           "breakdownCommand": command})
            segments, credits = [], []
            if block.view is not None and ident.window_minutes == 300:
                credits = _credits_wire(block.view)
            elif block.view is not None:
                segments = [{**wire, "breakdownCommand": render.breakdown_command(
                    ident, cycle, anchor_text=anchor, segment=wire["index"])}
                    for wire in segments_wire(block.view)]
            if segments:
                blocks[-1]["segments"] = segments
            if credits:
                blocks[-1]["credits"] = credits
            if block.crossed_seven_day_reset:
                blocks[-1]["crossedSevenDayReset"] = True
            shown = True
            if text:
                rows.append(("⚡ " if block.crossed_seven_day_reset else "")
                            + f"{label} · {block.first_percent:.1f}% → "
                            f"{block.current_percent:.1f}% · reset {read.at(anchor)}"
                            + "".join(f" · ⚡ credited {credit['deltaPp']:+.1f}pp"
                                      for credit in credits))
                rows.append(f"  {command}")
                rows.extend(f"{segment_line(segment, read.at)} · {segment['breakdownCommand']}"
                            for segment in segments)
        for cycle in ambiguous:
            if since_text is not None and cycle.summary.last_at < since_text:
                continue
            if until_text is not None and cycle.summary.first_at >= until_text:
                continue
            anchor = _ms_wire(cycle.summary.anchor_ms)
            withheld.append({**wire, "resetAt": anchor, "reason": cycle.reason})
            shown = True
            if text:
                rows.append(f"{label} · reset {read.at(anchor)} · {AMBIGUOUS_LINE}")
    if not shown:
        rows.extend(_empty_rows(read.state))
    payload = _payload(read.as_of, render.registry, render.account_key, read.state,
                       blocks=blocks, withheld=withheld)
    return _emit(args, payload, rows)


_SELECTOR_TEXT = {
    RESET_NOT_FOUND: "--reset-at matches no Antigravity quota cycle",
    RESET_AMBIGUOUS: AMBIGUOUS_LINE,
}


def _credits_wire(view: WindowView, digits: "int | None" = None) -> "list[dict]":
    """The ``credits`` list of both breakdowns, its percents rounded as the
    surface rounds ``usedPercent``."""
    def percent(value: float) -> float:
        return value if digits is None else round(value, digits)

    out = []
    for credit in view.credits:
        prior = percent(credit.prior_percent)
        post = percent(credit.first_percent)
        out.append({"creditedAt": _iso(credit.effective_at),
                    "priorPercent": prior, "postPercent": post,
                    "deltaPp": percent(post - prior)})
    return out


def _chosen_segments(view: WindowView, wanted: "int | str | None",
                     ) -> "tuple[tuple[SegmentView, ...], int | None]":
    """The segments that ``--segment`` asks for, and the one number of the
    JSON's ``selectedSegment``. A weekly window opens on its last one, as
    Claude's week does; a 5-hour block is shown whole, as Claude's is."""
    if view.component.window_minutes == 300:
        if wanted is not None:
            raise _LeafError("--segment is for weekly buckets; a 5-hour block is "
                             "shown whole")
        return view.segments, None
    if wanted == "all":
        return view.segments, None
    number = len(view.segments) - 1 if wanted is None else wanted
    if number >= len(view.segments):
        names = [str(s.index) for s in view.segments]
        has = (f"segment {names[0]} only" if len(names) == 1 else
               f"segments {', '.join(names[:-1])} and {names[-1]}")
        raise _LeafError(f"--segment {number} does not exist; this window has {has}")
    return (view.segments[number],), number


def _ends_with_reset(view: WindowView, segment: SegmentView) -> bool:
    return segment.index + 1 < segment.count or view.component.ended_by is not None


def _segment_heading(view: WindowView, segment: SegmentView, at) -> "list[str]":
    """The line above a weekly segment's milestones, its times written by
    ``at``. None without a counted reset or for a 5-hour block."""
    if not view.has_reset or view.component.window_minutes == 300:
        return []
    line = f"segment {segment.index}"
    if segment.opened_by is not None:
        line += f" · since {at(segment.start)}"
    if _ends_with_reset(view, segment):
        line += f" · until {at(segment.end)}"
    return [line]


def _other_segments(view: WindowView, number: "int | None") -> "list[str]":
    """The line that names the segments not shown."""
    others = [str(s.index) for s in view.segments if s.index != number]
    if number is None or not others:
        return []
    return [f"Other segments: {', '.join(others)}. Show one with --segment "
            f"{others[0]}, or all with --segment all."]


def _leaf_breakdown(args, read: _Read, reset_at) -> int:
    render = read.render
    candidates = [i for i in read.identities
                  if has_cycles(read.conn, i.identity, read.as_of)]
    if len(candidates) != 1:
        lines = "\n".join(f"  {render.label(v)}  profile {v.profile_key}  account "
                          f"{render.registry.selector(v.account_key)}" for v in candidates)
        raise _LeafError("breakdown requires selectors resolving to exactly one quota "
                         "identity" + (f"; candidates:\n{lines}" if lines else ""))
    view = candidates[0]
    if reset_at is not None:
        selected = select_reset_cycle(read.conn, view.identity, read.as_of, reset_at)
    else:
        selected = select_cycle_ago(read.conn, view.identity, read.as_of, args.ago)
    if isinstance(selected, int):
        import _cctally_quota as CQ
        raise _LeafError(CQ._no_window_ago_text(args.ago, selected))
    if isinstance(selected, SelectorError):
        raise _LeafError(f"{selected.code}: {_SELECTOR_TEXT[selected.code]}")
    window = window_view(read.conn, selected, read.as_of)
    shown, number = _chosen_segments(window, getattr(args, "segment", None))
    credits = _credits_wire(window)
    crossings = [c for s in shown for c in window.walk.crossings if c.segment == s.index]
    milestones = [{"percent": c.percent, "capturedAt": _iso(c.reading.captured_at),
                   "usedPercent": c.reading.used_percent,
                   **({"segment": c.segment} if len(window.segments) > 1 else {})}
                  for c in crossings]
    payload = _payload(read.as_of, render.registry, render.account_key, read.state,
                       identity=render.identity_wire(view),
                       cycle={"resetAt": _iso(selected.anchor),
                              "nominalStartAt": _iso(selected.start),
                              "endsAt": _iso(selected.end),
                              "members": [_iso(m) for m in selected.members]},
                       segments=[segment_wire(window, s) for s in window.segments],
                       selectedSegment=number, milestones=milestones,
                       **({"credits": credits} if credits else {}))
    rows = [f"Antigravity quota breakdown · {render.label(view)}",
            f"reset {read.at(selected.anchor)}"]
    lines = [f"{c.percent:>3}%  {read.at(c.reading.captured_at)}  {c.reading.used_percent:.1f}%"
             for c in crossings]
    if window.component.window_minutes == 300:
        for index, wire in reversed(list(enumerate(credits))):
            lines.insert(window.credit_position(index),
                         f"⚡ CREDIT  {wire['priorPercent']:.1f}% → "
                         f"{wire['postPercent']:.1f}%  {read.at(wire['creditedAt'])}")
        rows.extend(lines)
        if not milestones:
            rows.append("No percent milestones.")
        return _emit(args, payload, rows, version=2)
    for segment in shown:
        rows.extend(_segment_heading(window, segment, read.at))
        own = [line for line, c in zip(lines, crossings) if c.segment == segment.index]
        rows.extend(own or [_no_milestones(segment, "No percent milestones.")])
    rows.extend(_other_segments(window, number))
    return _emit(args, payload, rows, version=2)


def _no_milestones(segment: SegmentView, plain: str) -> str:
    return plain if segment.opened_by is None else EMPTY_SEGMENT_LINE


# ── `cctally antigravity quota reset` (#1260) ─────────────────────────────

#: How long a correction waits for the lease of a running worker.
RESET_LEASE_WAIT_S = 2.0


@dataclasses.dataclass(frozen=True)
class _Correction:
    """One decided change: ``reset`` as it will be, and its windows as they
    are and as they will be."""

    action: str
    ident: QuotaIdentity
    reset: R.Reset
    revision: int
    before: "list[dict]"
    after: "list[dict]"


def _reset_usage(args) -> "tuple[str, object] | None":
    """The change that the options ask for, or None for the list."""
    import _cctally_quota as CQ
    forms = [name for name in ("at", "remove", "restore") if getattr(args, name) is not None]
    if len(forms) > 1:
        raise _LeafError("use only one of --at, --remove and --restore")
    if not forms:
        for flag in ("yes", "dry_run"):
            if getattr(args, flag):
                raise _LeafError(f"--{flag.replace('_', '-')} needs --at, --remove or "
                                 "--restore")
        return None
    (form,) = forms
    if form == "at":
        if args.bucket is None:
            raise _LeafError("--at needs --bucket")
    elif args.bucket or args.profile or args.account:
        raise _LeafError(f"--{form} takes the id of one reset, without --bucket, "
                         "--profile or --account")
    if args.yes and args.dry_run:
        raise _LeafError("use --yes or --dry-run, not both")
    if args.yes and args.no_sync:
        raise _LeafError("--yes writes from what is stored at that moment, so it "
                         "cannot be used with --no-sync")
    if args.json and not (args.yes or args.dry_run):
        raise _LeafError("a change with --json needs --yes or --dry-run")
    if form != "at":
        return form, getattr(args, form)
    try:
        return "add", CQ._parse_reset_at(args.at)
    except CQ.QuotaCLIError as exc:
        raise _LeafError(str(exc).replace("--reset-at", "--at")) from exc


def _reset_row(render: _Render, ident: QuotaIdentity, reset: R.Reset,
               as_of: dt.datetime) -> dict:
    origin = ("both" if reset.added else "found") if reset.found else "added"
    state = ("removed" if reset.removed else
             "counted" if reset.counts(as_of) else "unconfirmed")
    return {**render.identity_wire(ident), **_reset_wire(reset), "origin": origin,
            "state": state}


def _reset_text(read: _Read, reset: R.Reset) -> str:
    times = " → ".join(read.at(at) for at in (reset.previous_resets_at, reset.resets_at)
                       if at is not None)
    return f"{_fall_text(reset)} at {read.at(reset.effective_at)} · reset {times}"


def _leaf_resets(args, read: _Read) -> int:
    """Every stored reset, the removed ones included."""
    found = [(_reset_row(read.render, ident, reset, read.as_of), reset)
             for ident in read.identities
             for reset in AR.load_resets(read.conn, ident.identity)]
    rows = [_LIST_LEAVES["reset"][0]]
    for row, reset in found:
        rows.append(f"{row['label']} · {_reset_text(read, reset)} · {row['origin']} · "
                    f"{row['state']}")
        rows.append(f"  {reset.id}")
    if not found:
        rows.append("No Antigravity quota resets.")
    return _emit(args, _payload(read.as_of, read.render.registry, read.render.account_key,
                                read.state, resets=[row for row, _reset in found]), rows)


def _window_segments(conn, identity, as_of: dt.datetime, reset: R.Reset,
                     resets: "tuple[R.Reset, ...]") -> "list[dict]":
    """The segments of the one or two windows of ``reset``, as ``resets``
    divide them."""
    windows = {c.lo_ms: c for c in (
        _component_at(conn, identity, as_of, at, resets)
        for at in (reset.previous_resets_at, reset.resets_at) if at is not None)
        if c is not None}
    out = []
    for _lo, component in sorted(windows.items()):
        at = _iso(component.anchor)
        if not component.credible:
            out.append({"resetAt": at, "withheldReason": component.reason})
            continue
        view = window_view(conn, component, as_of)
        out.extend({"resetAt": at, **segment_wire(view, s),
                    "usedPercent": None if s.last is None else s.last.used_percent}
                   for s in view.segments)
    return out


def _decide_reset(read: _Read, change: "tuple[str, object]") -> _Correction:
    """What the change does to the stored resets as this read sees them.
    Raises ``_LeafError`` when it cannot be done."""
    conn, as_of = read.conn, read.as_of
    action, wanted = change
    if action == "add":
        ident, reset = _added_reset(read, wanted)
    else:
        ident, reset = next(
            ((i, r) for i in quota_identities(read.render.population)
             for r in AR.load_resets(conn, i.identity) if r.id == wanted), (None, None))
        if reset is None:
            raise _LeafError(f"there is no reset {wanted}; `cctally antigravity quota "
                             "reset` lists them")
        if reset.removed == (action == "remove"):
            raise _LeafError(f"reset {wanted} is already "
                             + ("removed" if reset.removed else "in place"))
    identity = ident.identity
    resets = AR.load_resets(conn, identity)
    stored = next((r for r in resets if r.id == reset.id), reset)
    changed = dataclasses.replace(stored, removed=action == "remove",
                                  added=stored.added or action == "add")
    revision = 1 + max((c.revision for c in AR.stored(conn, identity)[1]
                        if c.reset_id == reset.id), default=0)
    after = sorted([r for r in resets if r.id != reset.id] + [changed],
                   key=lambda r: (r.effective_at, r.id))
    return _Correction(
        action, ident, changed, revision,
        *(_window_segments(conn, identity, as_of, changed,
                           tuple(r for r in some if r.counts(as_of)))
          for some in (resets, after)))


def _added_reset(read: _Read, at: dt.datetime) -> "tuple[QuotaIdentity, R.Reset]":
    """The reset whose first lower reading was captured at ``at``."""
    conn, as_of = read.conn, read.as_of
    when = read.at(at)
    hits, near = [], {"<": [], ">": []}
    for ident in read.identities:
        for row in conn.execute(
                "SELECT receipt_id, captured_at_utc, used_percent, resets_at_utc "
                "FROM antigravity_quota_readings WHERE profile_key = ? "
                "AND account_key = ? AND bucket_id = ? AND state = 'usable' "
                "AND captured_at_utc = ? AND captured_at_utc <= ? ORDER BY receipt_id",
                (*ident.identity, _ceil_ms_text(at), _ms(as_of))):
            hits.append((ident, _reading(row)))
        for sign, order in (("<", "DESC"), (">", "ASC")):
            near[sign] += conn.execute(
                "SELECT captured_at_utc FROM antigravity_quota_readings "
                "WHERE profile_key = ? AND account_key = ? AND bucket_id = ? "
                f"AND state = 'usable' AND captured_at_utc {sign} ? "
                "AND captured_at_utc <= ? "
                f"ORDER BY captured_at_utc {order} LIMIT 1",
                (*ident.identity, _ceil_ms_text(at), _ms(as_of))).fetchall()
    if not hits:
        nearest = [read.at(_wire_text(pick(near[sign])[0]))
                   for sign, pick in (("<", max), (">", min)) if near[sign]]
        raise _LeafError(f"no reading was captured at {when}" + (
            f"; the nearest are from {' and '.join(nearest)}" if nearest else ""))
    if len(hits) > 1:
        found = "\n".join(f"  {read.render.label(i)}  {r.used_percent:.1f}%  profile "
                          f"{i.profile_key}  account "
                          f"{read.render.registry.selector(i.account_key)}" for i, r in hits)
        raise _LeafError(f"more than one reading was captured at {when}; choose with "
                         f"--profile or --account:\n{found}")
    ((ident, first),) = hits
    component = _component_at(conn, ident.identity, as_of, first.raw_reset)
    resets = (*component.resets, *filter(None, (component.opened_by, component.ended_by)))
    covering = next((r for r in resets if r.covers(at)), None)
    if covering is not None:
        raise _LeafError(f"{when} lies inside a reset that already counts: "
                         f"{covering.id}, {_fall_text(covering)} at "
                         f"{read.at(covering.effective_at)}")
    if component.ended_by is not None and at >= component.ended_by.effective_at:
        raise _LeafError(f"the reading at {when} is from the window that reset "
                         f"{component.ended_by.id} ended")

    def state_before(window) -> R.Walk:
        order = (first.captured_at, first.receipt_id)
        return R.walk(
            [r for r in component_readings(conn, window, as_of)
             if (r.captured_at, r.receipt_id) < order],
            [r for r in window.resets if (r.effective_at, r.first_receipt_id) < order],
            opened_by=window.opened_by, ended_by=window.ended_by)

    walk, previous = state_before(component), None
    if walk.current is None:
        # The first reading of its window: the fall is from a neighbour that
        # is too near for both to be whole.
        windows = antigravity_components(conn, ident.identity, as_of)
        index = next(i for i, c in enumerate(windows) if c.lo_ms == component.lo_ms)
        walks = [state_before(windows[i]) for i in (index - 1, index + 1)
                 if 0 <= i < len(windows) and R.too_near(
                     *sorted((windows[i].anchor, component.anchor)),
                     component.window_minutes)]
        walk = max((w for w in walks if w.current is not None), default=None,
                   key=lambda w: w.current.captured_at)
        if walk is None:
            raise _LeafError(f"the reading at {when} is the first reading of its window, "
                             "and no other window is too near to it")
        previous = walk.current.raw_reset
    prior = walk.current
    if previous is None and first.used_percent >= prior.used_percent:
        raise _LeafError(f"{first.used_percent:.1f}% at {when} is not lower than the last "
                         f"reading before it that counts, {prior.used_percent:.1f}% at "
                         f"{read.at(prior.captured_at)}")
    return ident, R.Reset(
        id=AR.reset_id(ident.identity, first.receipt_id),
        kind=(R.MOVED if previous is not None else
              R.ZERO if R.whole_percent(first.used_percent) < 1 else R.PARTIAL),
        effective_at=first.captured_at, resets_at=first.raw_reset,
        previous_resets_at=previous, prior_receipt_id=prior.receipt_id,
        prior_at=prior.captured_at, prior_percent=prior.used_percent,
        high_percent=walk.segments[-1].peak_percent, first_receipt_id=first.receipt_id,
        first_percent=first.used_percent, confirming_receipt_id=None, confirmed_at=None)


def _correction_rows(read: _Read, change: _Correction) -> "list[str]":
    rows = [f"Antigravity quota reset · {read.render.label(change.ident)}",
            f"{change.action} {_reset_text(read, change.reset)}", f"  {change.reset.id}"]
    for title, segments in (("before:", change.before), ("after:", change.after)):
        rows.append(title)
        for wire in segments:
            rows.append(f"  window with reset {read.at(wire['resetAt'])} · " + (
                AMBIGUOUS_LINE if "withheldReason" in wire
                else segment_line(wire, read.at).strip()))
    return rows + ["No alert is sent for earlier readings."]


def _correction_payload(read: _Read, change: _Correction, *, applied: bool) -> dict:
    return _payload(read.as_of, read.render.registry, read.render.account_key, read.state,
                    action=change.action,
                    reset=_reset_row(read.render, change.ident, change.reset, read.as_of),
                    applied=applied, segmentsBefore=change.before,
                    segmentsAfter=change.after)


def _correct_reset(args, change: "tuple[str, object]", as_of, account_key, style) -> int:
    """Decide and append one correction under the worker's lease, from what
    the whole journal says at that moment: a correction that an interrupted
    run appended is seen here first."""
    import _cctally_core as core
    import _cctally_journal as jr
    import _cctally_store_access as store_access
    data_dir = core.APP_DIR
    lease, held = P.open_lock(P.ensure_state_dir(data_dir) / P.QUOTA_LEASE), False
    try:
        held = P.flock_wait(lease, exclusive=True, timeout_s=RESET_LEASE_WAIT_S)
        if not held:
            raise _LeafError("the quota worker is busy; nothing was written. Try again "
                             "in a moment.", 3)
        deadline = time.monotonic() + CLI_DRAIN_BUDGET_S
        applied, _why = _ingest_through(jr.journal_safe_high_water(), deadline)
        if applied is None:
            raise _LeafError("the stored readings are still being read; nothing was "
                             "written. Try again in a moment.", 3)
        with store_access.command_session("stats") as session:
            if AR.resets_pending(session.conn):
                raise _LeafError(PENDING_LINE, 3)
            read = _leaf_read(session.conn, args, as_of, account_key, style)
            decided = _decide_reset(read, change)
            rows = _correction_rows(read, decided)
            payload = _correction_payload(read, decided, applied=True)
        if not args.json:
            print("\n".join(rows))
        end = jr.append_records([AR.correction_op(
            decided.ident.identity, decided.reset, action=decided.action,
            revision=decided.revision, at=as_of)])
        applied, _why = _ingest_through(end, deadline)
    finally:
        os.close(lease)
        if held:
            _hand_owed_work(data_dir)
    return _emit(args, payload, [
        "Written." if applied is not None else
        "Written. The views show it after the next reading is stored."])


def _leaf_reset(args) -> int:
    import _cctally_core as core
    import _cctally_store_access as store_access
    change = _reset_usage(args)
    context = _leaf_context(args)
    if isinstance(context, int):
        return context
    as_of, _since, _until, _reset_at, account_key, style = context
    # Without a data folder nothing is stored, and the read below refuses.
    if change is not None and args.yes and core.APP_DIR.is_dir():
        return _correct_reset(args, change, as_of, account_key, style)
    with store_access.command_session("stats") as session:
        read = _leaf_read(session.conn, args, as_of, account_key, style)
        pending = AR.resets_pending(session.conn)
        if change is None:
            return _leaf_pending(args, read, "reset") if pending else _leaf_resets(args, read)
        if pending:
            raise _LeafError(PENDING_LINE, 3)
        decided = _decide_reset(read, change)
        return _emit(args, _correction_payload(read, decided, applied=False),
                     _correction_rows(read, decided)
                     + ["Nothing was written. Add --yes to write it."])


def cmd_antigravity_quota(args) -> int:
    """The `cctally antigravity quota` leaves (§6.9). Exit 0, 2 for a usage
    error (``--account`` included), 3 when a later try can succeed."""
    from _cctally_core import eprint
    leaf = getattr(args, "quota_command", None)
    try:
        if leaf == "reset":
            return _leaf_reset(args)
        context = _leaf_context(args)
        if isinstance(context, int):
            return context
        as_of, since, until, reset_at, account_key, style = context
        if leaf in ("history", "statusline", "forecast", "blocks", "breakdown"):
            import _cctally_store_access as store_access
            with store_access.command_session("stats") as session:
                read = _leaf_read(session.conn, args, as_of, account_key, style)
                if AR.resets_pending(session.conn):
                    if leaf == "breakdown":
                        raise _LeafError(PENDING_LINE, 3)
                    return _leaf_pending(args, read, leaf)
                if leaf == "history":
                    return _leaf_history(args, read, since, until)
                if leaf == "statusline":
                    return _leaf_statusline(args, read)
                if leaf == "forecast":
                    return _leaf_forecast(args, read)
                if leaf == "blocks":
                    return _leaf_blocks(args, read, since, until)
                return _leaf_breakdown(args, read, reset_at)
    except _LeafError as exc:
        eprint(f"cctally antigravity quota: {exc}")
        return exc.code
    eprint("cctally antigravity quota: unknown leaf")
    return 2


# ── `agy usage --json` capture (App/IDE hooks + `--sync`) ─────────────────

#: Test-patchable command runner for `agy --log-file /dev/null <args>`.
def _run_agy_command(args: "list[str]", *, timeout_s: float) -> "tuple[int, bytes, bytes]":
    import subprocess
    try:
        proc = subprocess.run(
            ["agy", "--log-file", "/dev/null", *args],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout_s)
        return proc.returncode, proc.stdout, proc.stderr
    except FileNotFoundError:
        return -1, b"", b"agy not found"
    except subprocess.TimeoutExpired:
        return -2, b"", b"agy timed out"
    except OSError as exc:
        return -3, b"", str(exc).encode("utf-8", errors="replace")


@dataclasses.dataclass
class CliUsageCaptureResult:
    status: str  # captured | unchanged | throttled | busy | refused | agy_missing | agy_failed | malformed | error
    receipt_id: "str | None" = None
    reason: "str | None" = None


def capture_antigravity_cli_usage(
    data_dir, *, home=None, skip_unchanged: bool = True, settle: bool = True,
    registration_id: str = "cli-usage", wait_lock_s: float = 0.0,
) -> CliUsageCaptureResult:
    """Capture current Antigravity quota via ``agy usage --json`` (+ ``agy
    login --status`` for account identity) and fold a standard v1 receipt into
    the journal and ``stats.db``.

    Used both by the detached App/IDE hook worker (``skip_unchanged=True``,
    ``wait_lock_s=0.0``) and on-demand ``--sync`` (``skip_unchanged=False``,
    ``settle=False``, ``wait_lock_s=5.0``).
    """
    data_dir = pathlib.Path(os.fspath(data_dir))
    home_path = pathlib.Path(os.fspath(home)) if home is not None else pathlib.Path.home()
    if P.writer_refused(data_dir, os.environ, home_path):
        return CliUsageCaptureResult("refused", reason="protected_root")
    if not data_dir.is_dir():
        data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    base = P.ensure_state_dir(data_dir)
    lock_fd = P.open_lock(base / P.HOOK_USAGE_LOCK)
    try:
        if wait_lock_s > 0:
            if not P.flock_wait(lock_fd, exclusive=True, timeout_s=wait_lock_s):
                return CliUsageCaptureResult("busy", reason="capture_lock_busy")
        else:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except (BlockingIOError, InterruptedError):
                return CliUsageCaptureResult("busy", reason="capture_lock_busy")
        if skip_unchanged:
            if not P.hook_throttle_due(data_dir):
                return CliUsageCaptureResult("throttled")
            P.touch_hook_throttle(data_dir)

        rc_login, login_out, _ = _run_agy_command(["login", "--status"], timeout_s=5.0)
        email = Q.parse_login_status_email(login_out) if rc_login == 0 else None
        rc_usage, usage_out, usage_err = _run_agy_command(["usage", "--json"], timeout_s=12.0)
        if rc_usage == -1:
            return CliUsageCaptureResult("agy_missing", reason="agy executable not found")
        if rc_usage != 0:
            detail = usage_err.decode("utf-8", errors="replace").strip() or f"exit {rc_usage}"
            return CliUsageCaptureResult("agy_failed", reason=detail)

        now = time.time()
        captured = dt.datetime.fromtimestamp(now, dt.timezone.utc)
        captured = captured.replace(microsecond=captured.microsecond // 1000 * 1000)
        frame = Q.normalize_usage_json(usage_out, captured, email=email)
        if frame.frame_state != "ok":
            return CliUsageCaptureResult("malformed", reason=frame.frame_state)

        from _lib_accounts import account_key as _account_key
        acct_key = _account_key("antigravity", frame.email) if frame.email else Q.UNATTRIBUTED
        cli_root = P.cli_root(home_path)
        pkey = Q.profile_key(cli_root)
        config = P.read_json_file(data_dir / P.CONFIG)
        gates = Q.alert_gates(config)
        rules = Q.extract_alert_rules(config)
        reg = registration_id if Q.REGISTRATION_RE.fullmatch(registration_id) else "cli-usage"
        receipt = Q.build_receipt(
            frame, registration_id=reg, profile_key=pkey,
            account_key=acct_key, alert_gates=gates, alert_rules=rules,
            captured_at=captured, nonce=os.urandom(16).hex())
        if not Q.validate_receipt(receipt):
            return CliUsageCaptureResult("malformed", reason="invalid_receipt")

        digest = Q.frame_digest(receipt)
        slot = Q.slot_of(captured.timestamp())
        last_path = base / P.LAST / (pkey + ".json")
        last_lock = P.open_lock(base / P.LAST / (pkey + ".lock"))
        try:
            got_last = P.flock_wait(last_lock, exclusive=True, timeout_s=0.5)
            if skip_unchanged and got_last:
                last = P.read_json_file(last_path)
                if isinstance(last, dict) and last.get("digest") == digest:
                    return CliUsageCaptureResult("unchanged")
        finally:
            os.close(last_lock)

        lease = P.open_lock(base / P.QUOTA_LEASE)
        try:
            if not P.flock_wait(lease, exclusive=True, timeout_s=5.0):
                return CliUsageCaptureResult("busy", reason="quota_lease_busy")
            import _cctally_journal as jr
            import _lib_journal as jl
            end = _coord(jr.append_records([jl.make_antigravity_receipt_obs(receipt)]))
            budget = _budget_configured(data_dir)

            def advance(state):
                current = _coord(state.get("appended_through"))
                if end is not None and (current is None or end > current):
                    state["appended_through"] = list(end)
                if budget:
                    state["budget_request"] = int(state.get("budget_request") or 0) + 1
                return state

            _update_state(data_dir, advance)
            deadline_mono = time.monotonic() + 10.0
            applied, _fold_block = _fold(deadline_mono)
            last_lock2 = P.open_lock(base / P.LAST / (pkey + ".lock"))
            try:
                if P.flock_wait(last_lock2, exclusive=True, timeout_s=0.5):
                    P.atomic_write_json(last_path, {"digest": digest, "slot": slot})
            finally:
                os.close(last_lock2)
            if settle and applied is not None:
                import _cctally_core as core
                state = P.read_state(data_dir)
                appended_through = _coord(state.get("appended_through"))
                settled = _coord(state.get("settled_through"))
                covered = appended_through is None or applied >= appended_through
                if covered and (settled is None or applied > settled):
                    conn = core.open_db()
                    try:
                        records = _settle_records(conn, settled, applied)
                        settle_quota(conn, data_dir, records,
                                     now=dt.datetime.now(dt.timezone.utc))
                    finally:
                        conn.close()
        finally:
            os.close(lease)
        return CliUsageCaptureResult("captured", receipt_id=receipt["receipt_id"])
    except Exception as exc:  # noqa: BLE001
        return CliUsageCaptureResult("error", reason=f"{type(exc).__name__}: {exc}")
    finally:
        os.close(lock_fd)


def usage_capture_main(argv: "list[str]") -> int:
    """Entry point for the detached ``_antigravity-usage-capture`` worker."""
    import _cctally_core as core
    registration = "cli-usage"
    idx = 0
    while idx < len(argv):
        if argv[idx] == "--registration" and idx + 1 < len(argv):
            registration = argv[idx + 1]
            idx += 2
        elif argv[idx].startswith("--registration="):
            registration = argv[idx].split("=", 1)[1]
            idx += 1
        else:
            idx += 1
    capture_antigravity_cli_usage(
        core.APP_DIR, skip_unchanged=True, settle=True,
        registration_id=registration, wait_lock_s=0.0)
    return 0


# ── `cctally antigravity percent-breakdown` ───────────────────────────────

_COST_WITHHELD_MESSAGES = {
    "third_party_pricing_unverified": (
        "Cost is withheld for third-party buckets (third-party token relations "
        "are not yet verified)."
    ),
    "multiple_accounts_spend_unattributed": (
        "Cost is withheld because more than one Antigravity account is recorded "
        "and local Antigravity spend is not attributed to an account."
    ),
    "accounting_unavailable": (
        "Cost is withheld because Antigravity accounting is unavailable "
        "(migration 059_antigravity_accounting not applied)."
    ),
}


def _classify_antigravity_observation_gaps(
    crossings: "list[R.Crossing]", *, cost_available: bool,
):
    """Build an ``ObservationGapDisclosure`` for Antigravity milestones.

    Consecutive integer percents recorded from the same ``receipt_id`` came
    from one observation, so thresholds after the first in that run have no
    separable marginal cost (``observation_gap``). A run stays inside one
    segment, and one that opens a segment has no previous crossing to measure
    from.
    """
    import _cctally_percent_breakdown as pb
    runs = []
    withheld = set()
    start = 0
    n = len(crossings)
    for pos in range(1, n + 1):
        continues = (
            pos < n
            and crossings[pos].segment == crossings[pos - 1].segment
            and crossings[pos].reading.receipt_id == crossings[pos - 1].reading.receipt_id
            and crossings[pos].percent == crossings[pos - 1].percent + 1
        )
        if continues:
            continue
        if pos - start >= 2:
            first = crossings[start]
            prev_iso = (_iso(crossings[start - 1].reading.captured_at)
                        if start > 0 and crossings[start - 1].segment == first.segment
                        else None)
            indexes = tuple(range(start, pos))
            runs.append(pb.ObservationGapRun(
                first_threshold=first.percent,
                last_threshold=crossings[pos - 1].percent,
                captured_at_utc=_iso(first.reading.captured_at),
                previous_captured_at_utc=prev_iso,
                indexes=indexes,
            ))
            if cost_available:
                withheld.update(range(start + 1, pos))
        start = pos
    return pb.ObservationGapDisclosure(runs=tuple(runs), withheld_indexes=frozenset(withheld))


def _five_hour_values(conn, identity: "tuple[str, str, str]", crossings,
                      as_of: dt.datetime) -> "dict[str, FiveHourBeside | None]":
    """What the pool's 5-hour window showed at each weekly crossing, by
    receipt. Empty for a 5-hour bucket."""
    profile_key, account_key, bucket_id = identity
    sibling = Q.SIBLING_5H_BUCKET.get(bucket_id)
    out: "dict[str, FiveHourBeside | None]" = {}
    for crossing in crossings if sibling is not None else ():
        if crossing.reading.receipt_id not in out:
            out[crossing.reading.receipt_id] = five_hour_beside(
                conn, crossing, (profile_key, account_key, sibling), as_of)
    return out


def _antigravity_cycle_priced_attempts(
    range_start: dt.datetime, range_end: dt.datetime,
):
    """Return ``(sorted_priced_events, coverage, totals, withheld_reason)``
    where ``sorted_priced_events`` is ``[(timestamp_utc, nano_usd), ...]``.

    Syncs local Antigravity conversation stores inline (bounded by
    ``READ_PATH_LOCK_WAIT_S``) just like the other Antigravity accounting
    readers, so fresh quota crossings are never correlated against a stale
    ``cache.db``.
    """
    import _cctally_antigravity_ingest as ingest
    import _lib_antigravity_report as ag_report
    try:
        read = ingest.get_antigravity_entries(
            range_start, range_end, skip_sync=False)
    except ingest.AntigravityUnavailable:
        return [], None, None, "accounting_unavailable"
    try:
        coverage = ag_report.antigravity_coverage(
            read.conn_snapshot, read.selection, (range_start, range_end),
            sync=read.sync, offline=False, attempts=read.attempts,
            discovery=read.discovery)
        measured = ag_report.measure_attempts(read.attempts)
    finally:
        read.close()
    totals = ag_report.Aggregate(key="cycle")
    events: "list[tuple[dt.datetime, int]]" = []
    for row, measures, price in measured:
        totals.add(row, measures, price)
        if price.nano_usd is not None and row.timestamp_utc:
            events.append((ag_report._instant(row.timestamp_utc), int(price.nano_usd)))
    events.sort(key=lambda pair: pair[0])
    return events, coverage, totals, None


def cmd_antigravity_percent_breakdown(args) -> int:
    """Render one Antigravity quota cycle in the canonical percent-breakdown
    table design (matching `cctally percent-breakdown` and `cctally codex
    percent-breakdown`)."""
    import _cctally_core as core
    import _cctally_percent_breakdown as pb
    import _cctally_quota as CQ
    import _cctally_store_access as store_access
    import _lib_antigravity_report as ag_report
    from _lib_json_envelope import stamp_schema_version

    c = _cctally()
    bucket_id = getattr(args, "bucket", None) or "gemini-weekly"
    reset_value = getattr(args, "reset_at", None)
    do_sync = bool(getattr(args, "sync", False))
    try:
        reset_at = CQ._parse_reset_at(reset_value) if reset_value is not None else None
    except CQ.QuotaCLIError as exc:
        core.eprint(f"cctally antigravity percent-breakdown: {exc}")
        return 2

    data_dir = core.APP_DIR
    if do_sync:
        cap = capture_antigravity_cli_usage(
            data_dir, skip_unchanged=False, settle=False, wait_lock_s=5.0)
        if cap.status not in ("captured", "unchanged"):
            core.eprint(
                f"cctally antigravity percent-breakdown: --sync could not capture "
                f"live quota via `agy usage --json` ({cap.status}"
                + (f": {cap.reason}" if cap.reason else "") + ")."
            )
            return 3
    cli_drain(data_dir, wait_s=2.0)
    AR.ensure_evaluated(data_dir, no_sync=False)

    account_key, acct_exit = c.resolve_account_filter(args, "antigravity")
    if acct_exit is not None:
        return acct_exit
    as_of = core._command_as_of()

    with store_access.command_session("stats") as session:
        conn = session.conn
        if AR.resets_pending(conn):
            core.eprint(f"cctally antigravity percent-breakdown: {PENDING_LINE}")
            return 3
        population = quota_population(conn, as_of)
        registry = _load_registry(conn)
        render = _Render(population, registry, account_key)
        identities = quota_identities(
            population, profile=getattr(args, "profile", None),
            bucket=bucket_id, account=account_key)

        matched: "list[tuple[QuotaIdentity, AntigravityCycle]]" = []
        retained_candidates: "list[str]" = []
        if reset_at is not None:
            for ident in identities:
                if not has_cycles(conn, ident.identity, as_of):
                    continue
                sel = select_reset_cycle(conn, ident.identity, as_of, reset_at)
                if isinstance(sel, AntigravityCycle):
                    matched.append((ident, sel))
                else:
                    for comp in antigravity_components(conn, ident.identity, as_of, newest=3):
                        if comp.credible:
                            retained_candidates.append(
                                f"  {render.label(ident)}  reset {_iso(comp.anchor)}  "
                                f"profile {ident.profile_key[:8]}  "
                                f"account {registry.selector(ident.account_key)}"
                            )
        else:
            for ident in identities:
                comps = antigravity_components(conn, ident.identity, as_of)
                live = [comp for comp in comps if comp.credible and comp.live(as_of)]
                if live:
                    matched.append((ident, as_cycle(conn, live[-1], as_of)))
                else:
                    for comp in comps[-2:]:
                        if comp.credible:
                            retained_candidates.append(
                                f"  {render.label(ident)}  reset {_iso(comp.anchor)}  "
                                f"profile {ident.profile_key[:8]}  "
                                f"account {registry.selector(ident.account_key)}"
                            )

        if len(matched) != 1:
            if not matched:
                if retained_candidates:
                    msg = (
                        f"no active {bucket_id} quota cycle matches; pass --reset-at "
                        "for retained history or --sync to capture current quota:\n"
                        + "\n".join(retained_candidates)
                    )
                else:
                    msg = (
                        f"no {bucket_id} quota cycle recorded yet; run "
                        "`cctally antigravity percent-breakdown --sync` or install "
                        "`cctally setup --antigravity` / `cctally setup --antigravity-hooks`."
                    )
            else:
                cand = "\n".join(
                    f"  {render.label(i)}  reset {_iso(cy.anchor)}  "
                    f"profile {i.profile_key[:8]}  account {registry.selector(i.account_key)}"
                    for i, cy in matched
                )
                msg = (
                    f"percent-breakdown matches multiple {bucket_id} cycles; "
                    f"narrow with --profile or --account:\n{cand}"
                )
            core.eprint(f"cctally antigravity percent-breakdown: {msg}")
            return 2

        selected_ident, selected_cycle = matched[0]
        window = window_view(conn, selected_cycle, as_of)
        try:
            shown, selected_segment = _chosen_segments(
                window, getattr(args, "segment", None))
        except _LeafError as exc:
            core.eprint(f"cctally antigravity percent-breakdown: {exc}")
            return exc.code
        crossings = [crossing for segment in shown for crossing in window.walk.crossings
                     if crossing.segment == segment.index]
        sibling_5h = _five_hour_values(conn, selected_ident.identity, crossings, as_of)
        real_accounts = [a for a in population.accounts if a != Q.UNATTRIBUTED]

    # Cost correlation (outside stats session).
    pool_id = selected_ident.pool_id
    cost_withheld_reason: "str | None" = None
    priced_events: "list[tuple[dt.datetime, int]]" = []
    coverage = None
    totals = None
    cycle_start = selected_cycle.start.astimezone(dt.timezone.utc)
    cycle_end = selected_cycle.anchor.astimezone(dt.timezone.utc)
    range_end = min(as_of, selected_cycle.end).astimezone(dt.timezone.utc)
    if _ends_with_reset(window, shown[-1]):
        # A call at the reset itself is the next segment's.
        range_end = min(range_end, shown[-1].end - dt.timedelta(microseconds=1))
    if pool_id == "third-party":
        cost_withheld_reason = "third_party_pricing_unverified"
    elif len(real_accounts) > 1:
        cost_withheld_reason = "multiple_accounts_spend_unattributed"
    else:
        priced_events, coverage, totals, cost_withheld_reason = (
            _antigravity_cycle_priced_attempts(
                shown[0].start.astimezone(dt.timezone.utc), range_end)
        )

    cost_available = cost_withheld_reason is None
    gap_disclosure = _classify_antigravity_observation_gaps(
        crossings, cost_available=cost_available)
    credits = _credits_wire(window, digits=4)

    whole_block = selected_ident.window_minutes == 300
    milestone_list: "list[dict[str, object]]" = []
    ev_idx = 0
    running_nano = 0
    prev_cum_usd: "float | None" = None
    prev_segment: "int | None" = None
    for idx, crossing in enumerate(crossings):
        reading = crossing.reading
        if crossing.segment != prev_segment:
            # Neither edge of a credit gives a true interval, so the first
            # crossing after one has no marginal cost. A weekly segment also
            # counts its cost from its own start (#1260).
            prev_cum_usd, prev_segment = None, crossing.segment
            if not whole_block:
                start = window.segments[crossing.segment].start
                while ev_idx < len(priced_events) and priced_events[ev_idx][0] < start:
                    ev_idx += 1
                running_nano = 0
        while ev_idx < len(priced_events) and priced_events[ev_idx][0] <= reading.captured_at:
            running_nano += priced_events[ev_idx][1]
            ev_idx += 1
        cum_usd: "float | None" = None
        marg_usd: "float | None" = None
        if cost_available:
            cum_usd = round(running_nano / 1_000_000_000, 9)
            if idx not in gap_disclosure.withheld_indexes and prev_cum_usd is not None:
                marg_usd = round(cum_usd - prev_cum_usd, 9)
            prev_cum_usd = cum_usd
        five_h = sibling_5h.get(reading.receipt_id)
        entry: "dict[str, object]" = {
            "percentThreshold": crossing.percent,
            "cumulativeCostUSD": cum_usd,
            "marginalCostUSD": marg_usd,
            "capturedAt": _iso(reading.captured_at),
            "usedPercent": round(float(reading.used_percent), 4),
            "fiveHourPercentAtCrossing": (
                None if five_h is None else round(five_h.percent, 1)),
        }
        if five_h is not None and five_h.retired:
            entry["fiveHourPercentRetired"] = True
            entry["effectiveFiveHourPercentAtCrossing"] = (
                None if five_h.effective is None else round(five_h.effective, 1))
        if idx in gap_disclosure.withheld_indexes:
            entry["marginalCostWithheldCause"] = pb.OBSERVATION_GAP_CAUSE
        if len(window.segments) > 1:
            entry["segment"] = crossing.segment
        milestone_list.append(entry)

    week_start_date = cycle_start.date().isoformat()
    week_end_date = (cycle_end - dt.timedelta(microseconds=1)).date().isoformat()
    output: "dict[str, object]" = {
        "source": "antigravity",
        "identity": render.identity_wire(selected_ident),
        "weekStartDate": week_start_date,
        "weekEndDate": week_end_date,
        "weekStartAt": _iso(cycle_start),
        "weekEndAt": _iso(cycle_end),
        "costBasis": ag_report.PRICE_BASIS if cost_available else None,
        "costWithheldReason": cost_withheld_reason,
        "segments": [segment_wire(window, segment) for segment in window.segments],
        "selectedSegment": selected_segment,
        "milestones": milestone_list,
        **({"credits": credits} if credits else {}),
        "generatedAt": _iso(as_of),
    }
    if account_key is not None:
        output["accountKey"] = account_key
        output["accountLabel"] = registry.label(account_key)

    if getattr(args, "json", False):
        print(json.dumps(stamp_schema_version(output, version=2), indent=2))
        return 0

    config = c._load_claude_config_for_args(args)
    tz = c.resolve_display_tz(args, config)
    print(f"Antigravity · {render.label(selected_ident)}")
    if whole_block:
        print(c._render_percent_breakdown_terminal(
            week_start_date=week_start_date,
            week_end_date=week_end_date,
            display_start_iso=output["weekStartAt"],
            display_end_iso=output["weekEndAt"],
            milestone_list=milestone_list,
            tz=tz,
            empty_message="No percent milestones recorded for this cycle.",
            gap_disclosure=gap_disclosure,
            credits=[pb.CreditRow(window.credit_position(index), wire["deltaPp"],
                                  wire["creditedAt"])
                     for index, wire in enumerate(credits)],
        ))
        print()
    for segment in () if whole_block else shown:
        for line in _segment_heading(
                window, segment, lambda at: c._format_ts_compact(_iso(at), tz=tz)):
            print(line)
        own = [i for i, crossing in enumerate(crossings)
               if crossing.segment == segment.index]
        print(c._render_percent_breakdown_terminal(
            week_start_date=week_start_date,
            week_end_date=week_end_date,
            display_start_iso=_iso(segment.start),
            display_end_iso=(_iso(segment.end) if _ends_with_reset(window, segment)
                             else output["weekEndAt"]),
            milestone_list=[milestone_list[i] for i in own],
            tz=tz,
            empty_message=_no_milestones(
                segment, "No percent milestones recorded for this cycle."),
            gap_disclosure=_classify_antigravity_observation_gaps(
                [crossings[i] for i in own], cost_available=cost_available),
        ))
        print()
    for line in _other_segments(window, selected_segment):
        print(line)
    if cost_withheld_reason is not None:
        print(_COST_WITHHELD_MESSAGES.get(cost_withheld_reason, cost_withheld_reason))
    else:
        print(ag_report.PRICE_BASIS_LINE)
        print(ag_report.LOWER_BOUND_LINE + " Credit overages are not visible locally.")
        if coverage is not None and totals is not None:
            for line in ag_report.footer_lines(coverage, totals, tz=tz):
                if line != ag_report.LOWER_BOUND_LINE:
                    print(line)
    return 0
