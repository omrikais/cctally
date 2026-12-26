"""Preview-first audited repair for structural correction-batch violations."""
from __future__ import annotations

import contextlib
import datetime as dt
import fcntl
import json
import os
import pathlib
import signal
import sqlite3
import sys
import typing

import _cctally_core
import _cctally_journal as _journal
import _lib_accounts
import _lib_journal
import _lib_journal_router
import _cctally_store
from _lib_json_envelope import stamp_schema_version


class _PrefixSnapshot(typing.NamedTuple):
    """One pinned prefix, read exactly once (#496 S5 §4).

    `audit_ends` maps each `journal_protocol_resolution` op id to the end
    coordinate of its line. The already-resolved recovery branch needs those
    coordinates and used to re-read the whole prefix through `_audit_high_water`
    to find them, even though this pass had them in hand.
    """

    high_water: "tuple[str, int] | None"
    prefix_hash: "str | None"
    selection: object
    audit_ends: dict


def _read_only_high_water() -> "tuple[str, int] | None":
    """Capture the append-only prefix without creating a lock or sidecar."""
    segments = _journal.list_segments()
    if not segments:
        return None
    latest = segments[-1]
    return latest, os.path.getsize(_cctally_core.JOURNAL_DIR / latest)


def _read_prefix(high_water):
    """Stream the pinned prefix once, producing everything derived from it.

    Returns `(records, evidence, prefix_hash, audit_ends)`. The prefix hash
    comes from a `PrefixHashAccumulator` fed by the same bytes this pass reads,
    the protocol evidence is captured from that accumulator rather than by
    re-reading the prefix per resolution op, and the cutover account is captured
    inline exactly as `rebuild_stats_index` captures it. Before this, those were
    four separate whole-prefix traversals on top of this one (#496 S5 §4).

    Every decoded line contributes one selector slot. Decision records stay
    decoded; observations and other irrelevant records become ``None``
    placeholders, preserving the `enumerate` numbering that durable violation
    fingerprints hash without retaining whole-prefix decoded history.
    """
    if high_water is None:
        return [], (), None, {}
    segments = _journal.list_segments()
    if high_water[0] not in segments:
        raise OSError(
            f"journal high-water segment is unavailable: {high_water[0]}"
        )
    records = []
    evidence = []
    evidence_owners: list = []
    audit_ends: dict = {}
    audit_candidates: list = []
    malformed = 0
    prior_high_water = None
    cutover_captured = _journal._CUTOVER_UNSEEN
    hasher = _journal._new_prefix_hasher()
    # #825/#832 (spec 5.3): admission is resolved within this one pass and
    # applied after it, before selection or normalization. An excluded record
    # — an old process's repair acknowledgement or correction batch included —
    # keeps its positional slot and is never selection or audit input (F7).
    pass_boundary = _journal._PassBoundary()
    coordinates: list = []
    cutover_candidates: list = []
    for segment, offset, raw in _journal._iter_range_with_segments(
        None,
        high_water,
        segments,
        on_segment=lambda name, size: hasher.begin_segment(
            name, prior_high_water, size=size),
        on_bytes=hasher.extend,
    ):
        record = _lib_journal.decode_line(raw)
        if record is None:
            malformed += 1
            prior_high_water = (segment, offset + len(raw) + 1)
            continue
        record_end = (segment, offset + len(raw) + 1)
        pass_boundary.observe(record)
        if record.get("t") == "op":
            _journal._capture_protocol_prefix_evidence(
                record,
                prior_high_water,
                evidence,
                hasher=hasher,
            )
            if len(evidence) > len(evidence_owners):
                evidence_owners.append(len(records))
            payload = record.get("payload")
            if (
                isinstance(payload, dict)
                and payload.get("kind")
                in _lib_journal.PROTOCOL_RESOLUTION_KINDS
            ):
                audit_candidates.append(
                    (len(records), record.get("id"), record_end))
        # First ADMITTED cutover op wins, exactly as `find_accounts_cutover_op`
        # scans; admission is known only after the pass.
        if record.get("id") == _journal.CUTOVER_OP_ID:
            cutover_candidates.append((record, (segment, offset)))
        records.append(_lib_journal_router.selector_slot(record))
        coordinates.append((segment, offset))
        prior_high_water = record_end
    prefix_hash = hasher.digest_at(high_water)
    # The accumulator streams its hash and retains no segment bytes (#997
    # D12), but it still holds hash states, its registered boundaries and the
    # segment opener, and nothing after the pass needs them. It is dropped the
    # moment its pass ends, before the normalization loop below, exactly as
    # `rebuild_stats_index` drops it, and before the raise too, so a malformed
    # prefix does not pin it on the traceback while the exception unwinds.
    hasher = None
    if malformed:
        raise _lib_journal.JournalProtocolError(
            f"journal prefix contains {malformed} malformed line(s)"
        )
    boundary = pass_boundary.resolve(high_water)
    _journal._apply_pass_admission(records, coordinates, boundary)
    # #825/#832 fix round C (CD2-005): an excluded acknowledgement is absent
    # for every purpose — its evidence and its audit end go with it.
    evidence = _journal._admitted_prefix_evidence(
        evidence, evidence_owners, records)
    for index, audit_id, record_end in audit_candidates:
        if records[index] is not None:
            audit_ends[audit_id] = record_end
    for candidate, (segment, offset) in cutover_candidates:
        if _journal._is_admitted(candidate, segment, offset, boundary):
            cutover_captured = _journal._cutover_value_of(candidate)
            break
    # No suffix fallback, deliberately. `_read_only_high_water` pins the
    # canonically-last segment at its full size, so this prefix IS the whole
    # journal and an op the prefix does not contain is not in the journal at
    # all — which is exactly what `resolve_cutover_claude_account` used to
    # answer by re-reading every segment. An op appended in the window between
    # that pin and this loop is therefore NOT seen, where the whole-journal scan
    # would have found it; that divergence is accepted, because the account then
    # matches the prefix the fingerprints are computed over and `_apply`'s
    # conflict check catches a preview that has gone stale. The rebuild's
    # `_resolve_cutover_for_rebuild` cannot be reused here: its fallback calls
    # `journal_high_water`, which takes the leaf lock and so CREATES
    # `journal.lock`, and the preview must leave no sidecar behind.
    if cutover_captured is _journal._CUTOVER_UNSEEN or cutover_captured is None:
        cutover_claude = _lib_accounts.UNATTRIBUTED
    else:
        cutover_claude = cutover_captured
    for record in records:
        if record is not None:
            _journal._normalize_legacy_account_stamp(record, cutover_claude)
    return records, tuple(evidence), prefix_hash, audit_ends


def _high_water_dict(high_water):
    if high_water is None:
        return None
    return {"segment": high_water[0], "offset": high_water[1]}


def _selection_snapshot() -> _PrefixSnapshot:
    high_water = _read_only_high_water()
    records, evidence, prefix_hash, audit_ends = _read_prefix(high_water)
    selection = _lib_journal.resolve_effective_events(
        records,
        protocol_prefix_evidence=evidence,
    )
    return _PrefixSnapshot(high_water, prefix_hash, selection, audit_ends)


def _preview_payload(requested=()):
    snapshot = _selection_snapshot()
    high_water = snapshot.high_water
    prefix_hash = snapshot.prefix_hash
    selection = snapshot.selection
    unacknowledged = {
        violation.fingerprint: violation
        for violation in selection.protocol_violations
    }
    acknowledged = {
        violation.fingerprint: violation
        for violation in selection.acknowledged_protocol_violations
    }
    requested = list(requested)
    errors = []
    if len(set(requested)) != len(requested):
        errors.append("--violation fingerprints must not be repeated")
    unknown = sorted(set(requested) - set(unacknowledged) - set(acknowledged))
    if unknown:
        errors.append("unknown violation fingerprint(s): " + ", ".join(unknown))
    selected = []
    for fingerprint in requested:
        if fingerprint in unacknowledged:
            selected.append(unacknowledged[fingerprint].to_dict())
        elif fingerprint in acknowledged:
            selected.append(acknowledged[fingerprint].violation.to_dict())
    body = {
        "status": "preview",
        "journalHighWater": _high_water_dict(high_water),
        "journalPrefixHash": prefix_hash,
        "unacknowledgedViolations": [
            violation.to_dict() for violation in selection.protocol_violations
        ],
        "acknowledgedViolations": [
            violation.to_dict()
            for violation in selection.acknowledged_protocol_violations
        ],
        "selectedViolations": selected,
        "auditId": None,
        "rebuild": None,
        "errors": errors,
    }
    return stamp_schema_version(body, version=1), snapshot


def _rebuild_dict(result):
    if result is None:
        return None
    return {
        "segmentsRead": result.segments_read,
        "linesFolded": result.lines_folded,
        "malformed": result.malformed,
        "durationSeconds": round(result.duration_s, 3),
        "rowsByTable": result.rows_by_table,
        "journalConflicts": [
            conflict.to_dict() for conflict in result.conflicts
        ],
        "journalProtocolViolations": [
            violation.to_dict() for violation in result.protocol_violations
        ],
        "journalAcknowledgedProtocolViolations": [
            violation.to_dict()
            for violation in result.acknowledged_protocol_violations
        ],
    }


@contextlib.contextmanager
def _repair_locks(timeout: float = 5.0):
    """Take the repository's maintenance -> ingest lock prefix."""
    from _lib_cache_writer_lock import (
        acquire_ordered_flocks,
        release_cache_writer_flocks,
    )
    import _cctally_store

    _cctally_core.APP_DIR.mkdir(parents=True, exist_ok=True)
    held = acquire_ordered_flocks(
        [
            (_cctally_core.STATS_LOCK_MAINTENANCE_PATH, fcntl.LOCK_EX),
            (_cctally_core.JOURNAL_INGEST_LOCK_PATH, fcntl.LOCK_EX),
        ],
        timeout=timeout,
    )
    if held is None:
        raise _journal.JournalError(
            "another database sync or maintenance operation holds the "
            "journal-repair lock set; retry shortly"
        )
    _cctally_core.note_stats_maintenance_acquired()
    try:
        with _cctally_store.stats_write_scope(
            "journal-repair", ingest_lock=True
        ):
            yield
    finally:
        _cctally_core.note_stats_maintenance_released()
        release_cache_writer_flocks(held)
    # #825/#832 spec 4.3 revision 2: the repair's live index publication (or
    # its no-op) posts a wake once its locks are released.
    try:
        import _cctally_statusline
        _cctally_statusline.post_wake("holder:journal-repair")
    except Exception:
        pass


def _iso_now() -> str:
    return (
        dt.datetime.now(dt.timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _call_crash_hook(stage: str) -> None:
    if (
        os.environ.get("CCTALLY_JOURNAL_REPAIR_TEST_MODE") == "1"
        and os.environ.get("CCTALLY_JOURNAL_REPAIR_TEST_CRASH_STAGE") == stage
    ):
        os.kill(os.getpid(), signal.SIGKILL)


def _call_pause_hook(stage: str) -> None:
    """Private process-control seam for the #402 locked-revalidation test."""
    if (
        os.environ.get("CCTALLY_JOURNAL_REPAIR_TEST_MODE") != "1"
        or os.environ.get("CCTALLY_JOURNAL_REPAIR_TEST_PAUSE_STAGE") != stage
    ):
        return
    marker = os.environ.get("CCTALLY_JOURNAL_REPAIR_TEST_PAUSE_MARKER")
    if not marker:
        return
    pathlib.Path(marker).write_text(f"{os.getpid()}\n")
    os.kill(os.getpid(), signal.SIGSTOP)


def _call_rebuild_error_hook() -> None:
    if (
        os.environ.get("CCTALLY_JOURNAL_REPAIR_TEST_MODE") == "1"
        and os.environ.get("CCTALLY_JOURNAL_REPAIR_TEST_REBUILD_ERROR")
        == "sqlite"
    ):
        raise sqlite3.DatabaseError("injected scratch sqlite failure")


def _repair_failure_guidance(exc: Exception) -> str:
    detail = str(exc)
    lower = detail.lower()
    if (
        "open handle" in lower
        or "family is still open" in lower
        or "open in process" in lower
    ):
        return (
            f"{detail}; stop the dashboard or other process holding stats.db "
            "open, then rerun the identical db journal-repair command"
        )
    return detail


def _post_audit_failure(requested, audit_ids, exc):
    """Report durable acknowledgement truth when index publication declined."""
    payload, _snapshot = _preview_payload(requested)
    payload["status"] = "failed"
    payload["errors"] = [_repair_failure_guidance(exc)]
    if len(audit_ids) == 1:
        payload["auditId"] = next(iter(audit_ids))
    return payload, 3


def _post_audit_obligation_lost(requested, audit_ids, exc):
    """Fix round K12 (K11R-3): the rebuilt index IS published (and the
    holder wake is posted once the repair locks are released); only its
    residual-derivation obligation was lost. The status stays `failed`,
    with the additive `indexPublished`, and the command exits 3."""
    payload, returncode = _post_audit_failure(requested, audit_ids, exc)
    payload["indexPublished"] = True
    return payload, returncode


def _obligation_lost_message(error) -> str:
    return (
        "cctally: the corrected stats.db was published, but the record that "
        "the inputs written during the rebuild still need deriving could not "
        f"be saved ({error}). Those inputs stay in the journal and the next "
        "ingest derives them; check that the data directory is writable."
    )


def _stats_has_acknowledgements(fingerprints) -> bool:
    if not _cctally_core.DB_PATH.exists():
        return False
    try:
        conn = sqlite3.connect(
            f"file:{_cctally_core.DB_PATH}?mode=ro", uri=True
        )
        try:
            # #825/#832 spec 6: completion evidence only from a validated
            # current index; anything else fails closed.
            with _cctally_store.current_stats_snapshot(conn):
                rows = conn.execute(
                    "SELECT violation_json FROM journal_protocol_violations"
                ).fetchall()
            stored = {
                item.get("fingerprint")
                for item in (json.loads(str(row[0])) for row in rows)
                if item.get("auditId")
            }
            return set(fingerprints) <= stored
        finally:
            conn.close()
    except (OSError, sqlite3.Error, ValueError, TypeError,
            _cctally_store.StatsIndexNotCurrent):
        return False


def _recovery_high_water(audit_ids, audit_ends):
    """The last acknowledged audit record's end coordinate.

    `audit_ends` is produced by the same streaming pass that produced the
    selection, so an already-resolved recovery no longer re-reads the whole
    prefix to find coordinates that pass already held (#496 S5 §4.1). The
    ordering rule is the pre-change one: canonical segment order, then offset.
    """
    found = {
        audit_id: audit_ends[audit_id]
        for audit_id in audit_ids
        if audit_id in audit_ends
    }
    if set(found) != set(audit_ids):
        raise _journal.JournalError(
            "acknowledged protocol audit record is missing from the journal"
        )
    return max(found.values(), key=lambda item: _lib_journal.segment_sort_key(
        item[0]
    ) + (item[1],))


def _apply(requested, initial_preview):
    import _cctally_completion

    _call_pause_hook("before-lock")
    with _repair_locks():
        preview, snapshot = _preview_payload(requested)
        selection = snapshot.selection
        if preview["errors"]:
            preview["status"] = "conflict"
            return preview, 2
        if (
            preview["journalHighWater"] != initial_preview["journalHighWater"]
            or preview["journalPrefixHash"]
            != initial_preview["journalPrefixHash"]
            or preview["selectedViolations"]
            != initial_preview["selectedViolations"]
        ):
            preview["status"] = "conflict"
            preview["errors"] = [
                "journal changed before the repair lock was acquired; rerun "
                "`cctally db journal-repair` for a fresh preview"
            ]
            return preview, 2
        by_fingerprint = {
            violation.fingerprint: violation
            for violation in selection.protocol_violations
        }
        to_acknowledge = [
            by_fingerprint[fingerprint]
            for fingerprint in requested
            if fingerprint in by_fingerprint
        ]
        reviewed_high_water = (
            None
            if preview["journalHighWater"] is None
            else (
                preview["journalHighWater"]["segment"],
                preview["journalHighWater"]["offset"],
            )
        )
        if to_acknowledge:
            if reviewed_high_water is None:
                raise _journal.JournalError(
                    "journal disappeared before protocol resolution append"
                )
            audit = _lib_journal.make_protocol_resolution(
                at=_iso_now(),
                violations=to_acknowledge,
                journal_high_water=reviewed_high_water,
                journal_prefix_hash=preview["journalPrefixHash"],
            )
            audit_high_water = _journal.append_records(
                [audit],
                expected_high_water=reviewed_high_water,
            )
            _call_crash_hook("after-audit-append")
            try:
                _call_rebuild_error_hook()
                rebuild = _journal.rebuild_stats_index(
                    context=_journal.RebuildContext(
                        trigger="journal-repair-acknowledge"
                    ),
                    high_water=audit_high_water,
                    update_quota_cache=False,
                    complete_derivation=True,
                    before_swap=lambda: _call_crash_hook(
                        "before-rebuild-swap"
                    ),
                )
            except _cctally_completion.ResidualObligationNotDurable as exc:
                return _post_audit_obligation_lost(
                    requested,
                    {audit["id"]},
                    exc,
                )
            except Exception as exc:
                return _post_audit_failure(
                    requested,
                    {audit["id"]},
                    exc,
                )
            final_payload, _final_snapshot = _preview_payload(requested)
            final_payload["status"] = "applied"
            final_payload["selectedViolations"] = [
                violation.to_dict() for violation in to_acknowledge
            ]
            final_payload["auditId"] = audit["id"]
            final_payload["reviewedJournalHighWater"] = (
                _high_water_dict(reviewed_high_water)
            )
            final_payload["reviewedJournalPrefixHash"] = (
                audit["payload"]["journal_prefix_hash"]
            )
            final_payload["rebuild"] = _rebuild_dict(rebuild)
            return final_payload, 0
        acknowledged = {
            violation.fingerprint: violation
            for violation in selection.acknowledged_protocol_violations
        }
        audit_ids = {
            acknowledged[fingerprint].audit_id
            for fingerprint in requested
            if fingerprint in acknowledged
        }
        preview["status"] = "already-resolved"
        if len(audit_ids) == 1:
            preview["auditId"] = next(iter(audit_ids))
        if not _stats_has_acknowledgements(requested):
            recovery_high_water = _recovery_high_water(
                audit_ids, snapshot.audit_ends
            )
            try:
                _call_rebuild_error_hook()
                rebuild = _journal.rebuild_stats_index(
                    context=_journal.RebuildContext(
                        trigger="journal-repair-recovery"
                    ),
                    high_water=recovery_high_water,
                    update_quota_cache=False,
                    complete_derivation=True,
                    before_swap=lambda: _call_crash_hook(
                        "before-rebuild-swap"
                    ),
                )
            except _cctally_completion.ResidualObligationNotDurable as exc:
                return _post_audit_obligation_lost(
                    requested,
                    audit_ids,
                    exc,
                )
            except Exception as exc:
                return _post_audit_failure(
                    requested,
                    audit_ids,
                    exc,
                )
            final_payload, _final_snapshot = _preview_payload(requested)
            final_payload["status"] = "recovered"
            if len(audit_ids) == 1:
                final_payload["auditId"] = next(iter(audit_ids))
            final_payload["rebuild"] = _rebuild_dict(rebuild)
            return final_payload, 0
        return preview, 0


def _report_failed(args, message: str) -> None:
    """A failure that has no preview to report on: the JSON payload with every
    preview key empty, or one stderr line."""
    if not bool(getattr(args, "json", False)):
        print(f"cctally: db journal-repair failed: {message}", file=sys.stderr)
        return
    try:
        high_water = _read_only_high_water()
    except OSError:
        high_water = None
    payload = stamp_schema_version(
        {
            "status": "failed",
            "journalHighWater": _high_water_dict(high_water),
            "journalPrefixHash": None,
            "unacknowledgedViolations": None,
            "acknowledgedViolations": None,
            "selectedViolations": [],
            "auditId": None,
            "rebuild": None,
            "errors": [message],
        },
        version=1,
    )
    print(json.dumps(payload, separators=(",", ":")))


def cmd_db_journal_repair(args) -> int:
    """Preview structural violations without mutating the journal or indexes."""
    if (bool(getattr(args, "yes", False))
            and list(getattr(args, "violation", ()) or ())):
        import _cctally_db

        if not _cctally_db._would_block_prod_stats(_cctally_core.DB_PATH):
            try:
                # #1220: before the first append below; the rebuild repeats it.
                _cctally_db.refuse_active_stats_controls()
            except _cctally_db.StatsDbMaintenanceError as exc:
                _report_failed(args, str(exc))
                return 3
    if (bool(getattr(args, "yes", False))
            and list(getattr(args, "violation", ()) or ())
            and _journal.account_bound_cutover_enforced()):
        # #825/#832 spec 5.5: establish the account-bound cutover before the
        # apply's prefix-bound planning (the preview below is that plan), so
        # the plan never races the boundary's own append.
        try:
            _journal.ensure_account_bound_cutover()
        except _journal.AccountBoundCutoverDeferred:
            pass
        except OSError:
            pass
    try:
        requested = list(getattr(args, "violation", ()) or ())
        payload, _snapshot = _preview_payload(requested)
    except (OSError, _lib_journal.JournalProtocolError) as exc:
        _report_failed(args, str(exc))
        return 2
    if bool(getattr(args, "yes", False)) and not list(
        getattr(args, "violation", ()) or ()
    ):
        payload["status"] = "conflict"
        payload["errors"] = [
            "--yes requires at least one explicit --violation fingerprint"
        ]
        if bool(getattr(args, "json", False)):
            print(json.dumps(payload, separators=(",", ":")))
        else:
            print(
                "cctally: db journal-repair: " + payload["errors"][0],
                file=sys.stderr,
            )
        return 2
    if payload["errors"]:
        payload["status"] = "conflict"
        if bool(getattr(args, "json", False)):
            print(json.dumps(payload, separators=(",", ":")))
        else:
            for error in payload["errors"]:
                print(f"cctally: db journal-repair: {error}", file=sys.stderr)
        return 2
    if bool(getattr(args, "yes", False)):
        import _cctally_db

        if _cctally_db._would_block_prod_stats(_cctally_core.DB_PATH):
            message = (
                "refusing to repair the prod stats.db "
                "(~/.local/share/cctally) from a dev checkout; run the "
                "installed binary or set CCTALLY_ALLOW_PROD_MIGRATION=1"
            )
            payload["status"] = "conflict"
            payload["errors"] = [message]
            if bool(getattr(args, "json", False)):
                print(json.dumps(payload, separators=(",", ":")))
            else:
                print(f"cctally: db journal-repair: {message}", file=sys.stderr)
            return 2
        try:
            payload, returncode = _apply(requested, payload)
        except (
            OSError,
            _journal.JournalError,
            _lib_journal.JournalProtocolError,
        ) as exc:
            payload["status"] = "failed"
            detail = _repair_failure_guidance(exc)
            payload["errors"] = [detail]
            if bool(getattr(args, "json", False)):
                print(json.dumps(payload, separators=(",", ":")))
            else:
                print(
                    f"cctally: db journal-repair failed: {detail}",
                    file=sys.stderr,
                )
            return 3
        if returncode != 0:
            if bool(getattr(args, "json", False)):
                print(json.dumps(payload, separators=(",", ":")))
            elif payload.get("indexPublished"):
                print(
                    _obligation_lost_message(payload["errors"][0]),
                    file=sys.stderr,
                )
            else:
                for error in payload["errors"]:
                    print(
                        f"cctally: db journal-repair: {error}",
                        file=sys.stderr,
                    )
            return returncode
        print(json.dumps(payload, separators=(",", ":"))) if bool(
            getattr(args, "json", False)
        ) else print(
            f"cctally: journal repair {payload['status']} — "
            f"audit {payload['auditId'] or 'already recorded'}."
        )
        return returncode
    if bool(getattr(args, "json", False)):
        print(json.dumps(payload, separators=(",", ":")))
    else:
        violations = payload["unacknowledgedViolations"]
        print(
            f"cctally: journal repair preview — {len(violations)} "
            "unacknowledged structural violation(s); no changes written."
        )
        for violation in violations[:10]:
            print(
                f"  {violation['batchId']}: {violation['kind']} "
                f"({violation['fingerprint']})"
            )
        if len(violations) > 10:
            print(f"  ... and {len(violations) - 10} more (see --json for all)")
    return 0
