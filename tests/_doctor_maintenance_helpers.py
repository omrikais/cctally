"""Shared store-shaping helpers for the #1005/#1018 Doctor maintenance tests.

`tests/test_cmd_doctor.py` (gather and CLI) and `tests/test_doctor_dashboard.py`
(`GET /api/doctor`) build the same stores. Every helper resolves the data dir
through `_cctally_core` at call time, so it must run after `load_script()` and
`redirect_paths(...)`.
"""
import argparse
import contextlib
import datetime as dt
import fcntl
import json
import os
import pathlib
import re
import sqlite3
import subprocess
import sys
import time


# #1053 §6.5: the Doctor rows for confirmed stats.db maintenance, by kind.
MAINTENANCE_WAIT = "Wait for maintenance to finish, then re-run Doctor."
PENDING_REMEDIATION = ("Start or restart `cctally dashboard` to retry it, "
                       "then re-run Doctor.")
MAINTENANCE_FILE_ROWS = {
    "lock": ("stats.db maintenance is in progress", MAINTENANCE_WAIT),
    "live_repair": ("stats.db maintenance is in progress", MAINTENANCE_WAIT),
    "pending_quarantine": ("an interrupted stats.db recovery is pending",
                           PENDING_REMEDIATION),
    "transient": ("the stats.db maintenance state changed while Doctor was "
                  "reading it", "Re-run Doctor."),
}
MAINTENANCE_DEPENDENT_ROWS = {
    "lock": ("unavailable (stats.db maintenance in progress)",
             MAINTENANCE_WAIT),
    "live_repair": ("unavailable (stats.db maintenance in progress)",
                    MAINTENANCE_WAIT),
    "live_rebuild": ("unavailable (stats.db rebuild in progress)",
                     "Wait for the active rebuild to finish, then re-run "
                     "Doctor."),
    "pending_quarantine": ("unavailable (stats.db recovery is pending)",
                           PENDING_REMEDIATION),
    "transient": ("unavailable (stats.db maintenance state changed while "
                  "Doctor read it)", "Re-run Doctor."),
}
#: Every check a stats read supplies (#1053 spec §6.3 table).
STATS_CHECK_IDS = (
    "db.stats.file", "db.migrations.applied", "db.migrations.pending",
    "db.version_ahead", "data.latest_snapshot_age", "data.forked_buckets",
    "data.post_credit_milestones", "db.integrity", "journal.legacy_writer",
    "accounting.outcome_quarantine", "accounts.registry",
    "accounts.freshness", "accounts.attribution",
    "accounts.claude_cost_attribution", "data.antigravity_quota",
    "journal.protocol", "journal.index_freshness", "journal.quota_projection")
#: #1053 §6.9: a check whose cache.db read met proven cache maintenance.
CACHE_DEPENDENT_ROW = ("unavailable (cache.db maintenance in progress)",
                       MAINTENANCE_WAIT)
#: Every check whose result comes from cache.db reads that the cache hold
#: skips, and that reads no store before cache.db which a test store makes
#: unreadable (conversations.db is absent or readable in these tests).
CACHE_CHECK_IDS = (
    "data.cache_sync_state", "data.codex_cache", "data.codex_replay",
    "data.codex_compressed_rollouts", "data.codex_project_metadata",
    "data.codex_quota", "data.parse_health", "data.codex_ingest_backlog",
    "data.codex_prune_safety", "pricing.coverage",
    "pricing.conversation_rollup_writer", "db.reclaimable",
    "accounts.codex_identity", "accounts.codex_reset_anchors",
    "accounts.codex_window_attribution", "accounts.claude_cost_attribution",
    "data.antigravity_store_revision")
#: Checks that read both stores: with only cache.db held, their stats half
#: is read and the cache half is what they report (#1219).
STATS_AND_CACHE_CHECK_IDS = (
    "db.migrations.applied", "db.migrations.pending", "db.version_ahead")


def stats_only_results(checks):
    """What the checks that read stats.db alone report, ages aside: a hold
    on cache.db must not change any of it (#1219)."""
    def without_ages(value):
        if isinstance(value, dict):
            return {key: without_ages(item) for key, item in value.items()
                    if not key.endswith(("_age_s", "_age_seconds"))}
        return value

    mixed = STATS_AND_CACHE_CHECK_IDS + (
        "db.integrity", "accounts.claude_cost_attribution")
    return {check_id: {**without_ages(checks[check_id]), "summary": re.sub(
        r"\b\d+s ago", "Ns ago", checks[check_id]["summary"])}
        for check_id in STATS_CHECK_IDS if check_id not in mixed}



def pin_claude_present(monkeypatch, tmp_path):
    """Claude presence pinned to `present` on every runner (#1053 §8): the
    probe list is a stub at the only probe, so the presence gate never
    rewrites a stats leg (the C6 leg is evaluated, never gated)."""
    stub = tmp_path / "claude-probe" / "claude"
    stub.parent.mkdir(exist_ok=True)
    stub.write_text("#!/bin/sh\nexit 0\n")
    stub.chmod(0o755)
    monkeypatch.setenv("CCTALLY_DOCTOR_CLAUDE_PROBES", str(stub))

def seed_real_store():
    """One real `record-usage` reading: a current-epoch stats.db, a journal
    with retained bytes, and the maintenance lock file, all in the redirected
    data dir. The gather's two journal-leg stats reads then run as well as
    the six unconditional ones."""
    import _cctally_core
    now = int(time.time())
    args = argparse.Namespace(
        percent=7, resets_at=str(now + 3 * 86400),
        five_hour_percent=11, five_hour_resets_at=str(now + 3600),
        source="statusline")
    assert sys.modules["cctally"].cmd_record_usage(
        args, nudge_dashboard=False) == 0
    assert _cctally_core.DB_PATH.exists()
    assert any(_cctally_core.JOURNAL_DIR.glob("*.jsonl"))


def move_stats_into_completed_incident():
    """The physical-publication window (spec 3.1): the old family sits in a
    completed quarantine incident and one exact rebuild scratch base exists
    beside the absent `stats.db`, so `stats_interrupted_rebuild_evidence`
    reaches its journal high-water read. The maintenance lock file exists
    (unheld), as it does after any real rebuild."""
    import _cctally_core
    incident_at = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    incident = (_cctally_core.APP_DIR / "quarantine"
                / f"stats.db-{incident_at:%Y%m%dT%H%M%SZ}")
    incident.mkdir(parents=True)
    moved = []
    for suffix in ("", "-wal", "-shm"):
        member = pathlib.Path(f"{_cctally_core.DB_PATH}{suffix}")
        if member.exists():
            member.replace(incident / member.name)
            moved.append(member.name)
    (incident / "manifest.json").write_text(json.dumps({
        "schemaVersion": 1,
        "quarantinedAtUtc": incident_at.isoformat().replace("+00:00", "Z"),
        "originalPath": str(_cctally_core.DB_PATH),
        "movedFiles": moved,
        "complete": True,
    }))
    scratch_at = incident_at + dt.timedelta(seconds=30)
    (_cctally_core.APP_DIR
     / f"stats.db.rebuilding-{scratch_at:%Y%m%dT%H%M%S}_000000").write_bytes(b"")
    _cctally_core.STATS_LOCK_MAINTENANCE_PATH.touch()
    assert not _cctally_core.DB_PATH.exists()


@contextlib.contextmanager
def held_exclusive(path):
    """Hold `path` exclusive on a SEPARATE open file description: flock
    conflicts are per description, so the gather's own opens (or the server
    thread's) contend with it exactly as with another process (cf.
    `test_gather_conversations_declines_during_recovery`)."""
    path.touch()
    fh = open(path, "a+")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield fh
    finally:
        try:
            fcntl.flock(fh, fcntl.LOCK_UN)
        finally:
            fh.close()


def write_repair_owner(record_file, owner):
    """Write a versioned repair owner record (#1053): ``live`` names this
    process with its real start identity, ``dead`` a reaped PID. Built
    like `tests/test_store_query_sessions_787.py::_write_owner_record`."""
    import _cctally_db
    if owner == "dead":
        child = subprocess.Popen(["true"])
        child.wait()
        pid, start = child.pid, "proc:1"
    else:
        pid = os.getpid()
        start = _cctally_db._process_start_identity(pid)
        assert start, "premise: this platform reports a process start identity"
    pathlib.Path(record_file).write_text(json.dumps({
        "version": _cctally_db._REPAIR_OWNER_VERSION, "pid": pid,
        "process_start": start, "claim_id": f"test-{owner}"}))


def publish_pending_quarantine():
    """A VALID pending quarantine record over the live stats family whose
    members have not moved yet (#1053), as
    `tests/test_stats_writer_storm_386.py::_publish_pending_quarantine`
    builds it. Returns the record's path."""
    import _cctally_core
    import _cctally_db
    db = _cctally_core.DB_PATH
    incident = _cctally_core.APP_DIR / "quarantine" / "stats.db-1053-pending"
    incident.mkdir(parents=True, exist_ok=True)
    members = [p.name for p in (pathlib.Path(f"{db}-wal"),
                                pathlib.Path(f"{db}-shm"), db) if p.exists()]
    pending = _cctally_db._quarantine_pending_path(db)
    pending.write_text(json.dumps({
        "schemaVersion": 1, "originalPath": str(db),
        "incidentPath": str(incident), "members": members,
        "createdAtUtc": "2026-07-26T00:00:00Z",
    }, indent=2, sort_keys=True) + "\n")
    return pending


# --------------------------------------------------------------------------
# #1220: stranded stats.db recovery evidence
# --------------------------------------------------------------------------

def seed_dead_marker():
    """The repair marker a killed `cctally db repair` leaves: a complete
    record whose owner is gone. Returns the marker's path."""
    import _cctally_core
    marker = _cctally_core.DB_PATH.with_name("stats.db.repairing")
    write_repair_owner(marker, "dead")
    return marker


def seed_invalid_pending():
    """A pending quarantine record that is not JSON. Returns its path."""
    import _cctally_core
    import _cctally_db
    pending = _cctally_db._quarantine_pending_path(_cctally_core.DB_PATH)
    pending.write_text("{not json")
    return pending


def seed_unresumable_pending():
    """A schema-valid pending record with one member that exists neither
    beside stats.db nor in the incident, so no resume can finish it.
    Returns its path."""
    pending = publish_pending_quarantine()
    record = json.loads(pending.read_text())
    record["members"] = ["stats.db-journal", *record["members"]]
    pending.write_text(json.dumps(record))
    return pending


def remove_stats_family():
    import _cctally_core
    for suffix in ("", "-journal", "-wal", "-shm"):
        pathlib.Path(f"{_cctally_core.DB_PATH}{suffix}").unlink(
            missing_ok=True)


_KEYED_TABLES = (
    "weekly_usage_snapshots", "weekly_cost_snapshots", "percent_milestones",
    "five_hour_blocks", "five_hour_milestones")
#: Row numbers and the capture's own journal identity: a rebuild assigns the
#: first anew, and a pre-journal store has none of the second.
_UNKEYED_COLUMNS = frozenset({
    "id", "journal_id", "usage_snapshot_id", "cost_snapshot_id",
    "reset_event_id", "block_id"})


def keyed_rows(db_path):
    """The usage, cost, milestone and 5-hour rows of a stats.db as sorted
    logical rows, read with the stdlib alone so that the read opens, migrates
    and recovers nothing. An absent table reads as no rows."""
    conn = sqlite3.connect(
        f"{pathlib.Path(db_path).as_uri()}?mode=ro", uri=True)
    try:
        out = {}
        for table in _KEYED_TABLES:
            columns = [row[1] for row in conn.execute(
                f"PRAGMA table_info({table})")
                if row[1] not in _UNKEYED_COLUMNS]
            out[table] = sorted(
                (dict(zip(columns, row)) for row in conn.execute(
                    f"SELECT {', '.join(columns)} FROM {table}")),
                key=repr) if columns else []
        return out
    finally:
        conn.close()


#: #1220 §6.6: what Doctor says about evidence that blocks stats.db, by
#: kind: the file row's summary, the dependent row's, and the details both
#: carry.
_BY_REPAIR = ("blocked by an interrupted stats.db repair",
              "unavailable (blocked by an interrupted stats.db repair)")
_BY_RECOVERY = (
    "blocked by an interrupted stats.db recovery that cannot resume",
    "unavailable (blocked by an interrupted stats.db recovery)")
_UNREADABLE = ("a stats.db recovery file could not be read",
               "unavailable (a stats.db recovery file could not be read)")
UNBLOCK_COMMAND = "cctally db unblock --db stats"
SEE_STATS_CHECK = "See the stats.db check."
BLOCKED_ROWS = {
    "stranded_marker": (*_BY_REPAIR, {
        "stranded": True, "stranded_evidence": "repair_marker",
        "recovery_command": UNBLOCK_COMMAND}),
    "stranded_pending_invalid": (*_BY_RECOVERY, {
        "stranded": True, "stranded_evidence": "pending_quarantine",
        "recovery_command": UNBLOCK_COMMAND, "pending_reason": "invalid"}),
    "stranded_pending_unresumable": (*_BY_RECOVERY, {
        "stranded": True, "stranded_evidence": "pending_quarantine",
        "recovery_command": UNBLOCK_COMMAND,
        "pending_reason": "unresumable"}),
    "unverifiable_marker": (*_UNREADABLE, {
        "unverifiable_evidence": "repair_marker"}),
    "unverifiable_pending": (*_UNREADABLE, {
        "unverifiable_evidence": "pending_quarantine"}),
}


def blocked_remediation(kind):
    """The full remedy of a blocked kind (#1220 §6.6)."""
    import _lib_doctor
    if kind.startswith("stranded_"):
        return _lib_doctor.STATS_UNBLOCK_ADVICE
    return _lib_doctor.stats_control_unreadable_advice(
        "stats.db.repairing" if kind == "unverifiable_marker"
        else "stats.db.quarantine-pending.json")


STRANDED_SEEDS = {
    "stranded_marker": seed_dead_marker,
    "stranded_pending_invalid": seed_invalid_pending,
    "stranded_pending_unresumable": seed_unresumable_pending,
}
#: T1: every stranded kind beside a present and an absent stats.db, and one
#: with no maintenance lock file, where admission stops before the controls.
STRANDED_CASES = [(kind, store) for kind in STRANDED_SEEDS
                  for store in ("present", "absent")] + [
    ("stranded_marker", "present-no-lock-file")]
#: The checks that report the block on every gather of a store with history.
_BLOCKED_DEPENDENTS = (
    "db.migrations.applied", "db.migrations.pending", "db.version_ahead",
    "data.forked_buckets", "data.post_credit_milestones",
    "data.latest_snapshot_age", "accounting.outcome_quarantine",
    "accounts.registry", "accounts.freshness", "accounts.attribution",
    "journal.index_freshness", "journal.quota_projection")


def seed_stranded_store(kind, store):
    """A real store with one stranded control beside it (``store`` as in
    `STRANDED_CASES`)."""
    import _cctally_core
    seed_real_store()
    if store == "absent":
        remove_stats_family()
    elif store == "present-no-lock-file":
        _cctally_core.STATS_LOCK_MAINTENANCE_PATH.unlink()
    STRANDED_SEEDS[kind]()


def assert_stranded_report(checks, kind, *, deep):
    """#1220 A1-A3, A5 over one report's JSON checks by id."""
    summary, dependent, details = BLOCKED_ROWS[kind]
    row = checks["db.stats.file"]
    assert (row["severity"], row["summary"], row.get("remediation")) == (
        "fail", summary, blocked_remediation(kind)), row
    assert details.items() <= row["details"].items(), row
    for check_id in _BLOCKED_DEPENDENTS + (("db.integrity",) if deep else ()):
        check = checks[check_id]
        assert (check["severity"], check["summary"],
                check.get("remediation")) == (
            "warn", dependent, SEE_STATS_CHECK), check
        assert {"refused_store": "stats.db", **details}.items() \
            <= check["details"].items(), check
    assert checks["data.latest_snapshot_age"]["details"][
        "freshness_unavailable_reason"] == "stats_unreadable"
    for check_id in STATS_CHECK_IDS:
        check = checks[check_id]
        assert check_id == "db.stats.file" or check["severity"] != "fail", check
        assert not {"maintenance", "maintenance_kind"} & set(
            check.get("details") or {}), check
        text = f"{check['summary']} {check.get('remediation') or ''}".lower()
        for claim in ("purge", "restore", "corrupt", "fresh install",
                      "cctally db repair", "cctally db rebuild",
                      "in progress"):
            assert claim not in text, (claim, check)


def store_files():
    """The bytes of every database family, control, incident, journal and
    lock file: what a Doctor run must leave as it was. Not a WAL index
    (`-shm`), where each SQLite reader registers itself, nor Doctor's own
    disposable journal-scan cache."""
    import _cctally_core
    root = _cctally_core.APP_DIR
    return {name: path.read_bytes() for path in root.rglob("*")
            if path.is_file()
            and (name := str(path.relative_to(root))).startswith(
                ("stats.db", "cache.db", "conversations.db", "journal",
                 "quarantine"))
            and not name.endswith(("-shm", ".doctor-scan-index"))}
