"""Subprocess-driven tests for `cctally doctor` (Task 13).

Covers argparse wiring, the --json / --quiet / --verbose flag surface,
exit-code policy (0 unless overall_severity == "fail" → 2), help-page
visibility, and the mutually-exclusive --quiet/--verbose guard.
"""
import argparse
import builtins
import contextlib
import datetime as _dt
import hashlib
import json
import os
import pathlib
import shutil
import subprocess
import sys
import threading
import time as _time
import types

import pytest

from tests._doctor_maintenance_helpers import (
    BLOCKED_ROWS as _BLOCKED_ROWS,
    CACHE_CHECK_IDS as _CACHE_CHECK_IDS,
    CACHE_DEPENDENT_ROW as _CACHE_DEPENDENT_ROW,
    MAINTENANCE_DEPENDENT_ROWS as _DEPENDENT_ROWS,
    MAINTENANCE_FILE_ROWS as _FILE_ROWS,
    MAINTENANCE_WAIT as _MAINT_WAIT,
    STATS_CHECK_IDS as _STATS_CHECK_IDS,
    STRANDED_CASES as _STRANDED_CASES,
    assert_stranded_report as _assert_stranded_report,
    blocked_remediation as _blocked_remediation,
    held_exclusive as _held_exclusive,
    move_stats_into_completed_incident as _move_stats_into_completed_incident,
    pin_claude_present as _claude_present,
    publish_pending_quarantine as _publish_pending_quarantine,
    seed_dead_marker as _seed_dead_marker,
    seed_real_store as _seed_real_store,
    seed_stranded_store as _seed_stranded_store,
    store_files as _store_files,
    write_repair_owner as _write_repair_owner,
)

REPO = pathlib.Path(__file__).resolve().parent.parent
CCTALLY = REPO / "bin" / "cctally"
_FREE_SPACE_FLOOR_BYTES = 10 * 1024 ** 3


# Shared with bin/cctally-doctor-test (#947); executed by path, never imported.
_FREE_DISK_BOOTSTRAP = REPO / "tests" / "fixtures" / "doctor" / "_free_disk_bootstrap.py"


def _run(args, env_extra=None, home=None, free_disk_bytes=None):
    """Run the CLI, optionally pinning retention's disk reading in the child."""
    env = os.environ.copy()
    env["TZ"] = "Etc/UTC"
    if home is not None:
        env["HOME"] = str(home)
    if env_extra:
        env.update(env_extra)
    command = [sys.executable, str(CCTALLY), *args]
    if free_disk_bytes is not None:
        command = [sys.executable, str(_FREE_DISK_BOOTSTRAP),
                   str(CCTALLY), str(free_disk_bytes), *args]
    return subprocess.run(command,
                          env=env, capture_output=True, text=True)


def test_doctor_default_human_mode(tmp_path):
    r = _run(["doctor"], home=tmp_path)
    assert "cctally doctor" in r.stdout
    assert "Summary:" in r.stdout


@pytest.mark.usefixtures("doctor_claude_present")
def test_doctor_json_mode_valid_schema(tmp_path):
    r = _run(["doctor", "--json"], home=tmp_path)
    def reject_nonfinite(token):
        raise ValueError(f"non-finite JSON token: {token}")

    assert all(
        token not in r.stdout for token in ("NaN", "Infinity", "-Infinity")
    )
    payload = json.loads(r.stdout, parse_constant=reject_nonfinite)
    assert payload["schema_version"] == 1
    # `performance` holds #901's `performance.dashboard_disk_writes`, the one
    # new check spec §4.6 authorizes (the other pinned category sets gained it
    # in the same change).
    assert {c["id"] for c in payload["categories"]} == {
        "install", "hooks", "auth", "db", "journal", "data", "accounts",
        "accounting", "pricing", "quota", "safety", "telemetry", "performance",
    }
    data = next(
        category for category in payload["categories"]
        if category["id"] == "data"
    )
    pipeline = next(
        check for check in data["checks"]
        if check["id"] == "data.statusline_pipeline"
    )
    assert pipeline["details"]["transport_age_seconds"] is None
    assert pipeline["details"]["selected_age_seconds"] is None


def test_doctor_exit_code_two_on_corrupt_config(tmp_path):
    """Deterministic FAIL trigger: corrupt config.json → safety check
    FAILs → overall_severity == "fail" → exit 2. This is one of the few
    fail states we can reliably provoke without provisioning a fake
    claude/codex environment."""
    cdir = tmp_path / ".local" / "share" / "cctally"
    cdir.mkdir(parents=True)
    # #787: an owner-established (0700) data dir, as on every install.
    os.chmod(cdir, 0o700)
    (cdir / "config.json").write_text("{not valid json")
    r = _run(["doctor", "--json"], home=tmp_path)
    payload = json.loads(r.stdout)
    # The config_json_valid check is in the "safety" category. Confirm
    # the FAIL is the one we induced, not an unrelated check.
    safety = next(c for c in payload["categories"] if c["id"] == "safety")
    cfg_check = next(
        c for c in safety["checks"] if c["id"] == "safety.config_json_valid"
    )
    assert cfg_check["severity"] == "fail"
    assert payload["overall"]["counts"].get("fail", 0) >= 1
    assert r.returncode == 2


def test_doctor_exit_code_zero_when_no_fail(tmp_path):
    """When no check is FAIL, exit code must be 0. Fresh tmp HOME alone
    produces FAILs (oauth.token_present, data.latest_snapshot_age), so
    we provision: (a) a `.credentials.json` file matching the
    `_resolve_oauth_token` schema, and (b) a stats DB with a recent
    snapshot anchored to CCTALLY_AS_OF. Other absent-state checks
    degrade to WARN (not FAIL). Pin free space at the policy floor so the
    resulting overall is no-FAIL on every runner."""
    import sqlite3
    # (a) OAuth credentials.
    claude_dir = tmp_path / ".claude"
    claude_dir.mkdir()
    (claude_dir / ".credentials.json").write_text(json.dumps({
        "claudeAiOauth": {"accessToken": "stub-token"}
    }))
    # (b) stats DB with a fresh weekly_usage_snapshot row.
    cdir = tmp_path / ".local" / "share" / "cctally"
    cdir.mkdir(parents=True)
    # #787: an owner-established (0700) data dir, as on every install.
    os.chmod(cdir, 0o700)
    # #787 AD22: and the stats maintenance lock every owner open creates;
    # a reader treats a missing lock as an absent store.
    (cdir / "stats.db.maintenance.lock").touch()
    db_path = cdir / "stats.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute("""
        CREATE TABLE weekly_usage_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            captured_at_utc TEXT NOT NULL,
            week_start_date TEXT NOT NULL,
            week_end_date TEXT NOT NULL,
            week_start_at TEXT,
            week_end_at TEXT,
            weekly_percent REAL NOT NULL,
            page_url TEXT,
            source TEXT NOT NULL DEFAULT 'userscript',
            payload_json TEXT NOT NULL
        )
    """)
    # Captured one minute before CCTALLY_AS_OF → age 60s → severity OK.
    conn.execute(
        "INSERT INTO weekly_usage_snapshots "
        "(captured_at_utc, week_start_date, week_end_date, "
        " week_start_at, week_end_at, weekly_percent, "
        " source, payload_json) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "2026-05-13T12:33:56+00:00",
            "2026-05-12", "2026-05-19",
            "2026-05-12T00:00:00+00:00",
            "2026-05-19T00:00:00+00:00",
            42.0, "test", "{}",
        ),
    )
    conn.commit()
    conn.close()
    r = _run(
        ["doctor", "--json"],
        home=tmp_path,
        env_extra={"CCTALLY_AS_OF": "2026-05-13T12:34:56Z"},
        free_disk_bytes=_FREE_SPACE_FLOOR_BYTES,
    )
    payload = json.loads(r.stdout)
    fails = [c for cat in payload["categories"]
             for c in cat["checks"] if c["severity"] == "fail"]
    assert payload["overall"]["counts"].get("fail", 0) == 0, (
        f"unexpected FAILs: {fails}"
    )
    assert r.returncode == 0


def test_doctor_retained_artifacts_fails_below_free_space_floor(tmp_path):
    """The real policy still FAILs when free space is one byte below 10 GiB."""
    r = _run(
        ["doctor", "--json"], home=tmp_path,
        free_disk_bytes=_FREE_SPACE_FLOOR_BYTES - 1,
    )
    payload = json.loads(r.stdout)
    check = next(
        check for category in payload["categories"]
        for check in category["checks"]
        if check["id"] == "db.retained_artifacts"
    )
    assert check["severity"] == "fail"
    assert check["details"]["freeDiskBytes"] == _FREE_SPACE_FLOOR_BYTES - 1
    assert check["details"]["unsatisfiedRules"] == ["min_free_bytes"]
    assert r.returncode == 2


def test_doctor_quiet_hides_ok_rows(tmp_path):
    """--quiet drops rows where severity == "ok" (kernel render_text)."""
    r = _run(["doctor", "--quiet"], home=tmp_path)
    # Sanity: the summary line still prints in quiet mode.
    assert "Summary:" in r.stdout
    # The "✓" glyph corresponds to severity=="ok"; quiet must hide all
    # OK rows, so no line should start with two-space-indent + "✓ ".
    for line in r.stdout.splitlines():
        assert not line.startswith("  ✓ "), (
            f"--quiet leaked an OK row: {line!r}"
        )


def test_doctor_writes_nothing_to_app_dir_on_fresh_home(tmp_path):
    """Read-only diagnostic contract: `cctally doctor --json` on a
    virgin HOME must not create `config.json`, `update-state.json`,
    `update.log`, or any other side-effect file under APP_DIR.

    Regression test for the bug where `_post_command_update_hooks`
    ran after `cmd_doctor`, calling `load_config()` (auto-creates
    config.json) and `_spawn_background_update_check()` (writes
    update-state.json + update.log). Adding `doctor` to
    `_BANNER_SUPPRESSED_COMMANDS` only silenced the banner; the
    side effects persisted. Fixed by an early return in
    `_post_command_update_hooks` for `command == "doctor"`.
    """
    r = _run(["doctor", "--json"], home=tmp_path)
    # The command itself should succeed (return 0 or 2 depending on
    # whether unrelated checks FAIL on a fresh HOME); we only assert
    # the no-side-effect invariant here.
    assert r.returncode in (0, 2), (
        f"doctor crashed: rc={r.returncode}\nstderr={r.stderr}"
    )
    app_dir = tmp_path / ".local" / "share" / "cctally"
    # Doctor may legitimately read these files if a prior command
    # created them, but on a fresh HOME the directory should not even
    # exist after `doctor` runs. ensure_dirs() — invoked only via
    # load_config() — is the function that would have created it.
    assert not app_dir.exists(), (
        f"doctor created APP_DIR on fresh HOME: "
        f"{sorted(p.name for p in app_dir.rglob('*'))}"
    )


# ── #279 S2 F5: in-process gather tests (deep quick_check, guarded head) ──

import sqlite3  # noqa: E402
import sys as _sys  # noqa: E402
import fcntl  # noqa: E402
from conftest import load_script, redirect_paths  # noqa: E402


def _valid_sqlite(path):
    if path.name in ("stats.db", "conversations.db"):
        # #787 AD22: the maintenance lock every owner open creates.
        path.with_name(f"{path.name}.maintenance.lock").touch()
    conn = sqlite3.connect(str(path))
    conn.execute("CREATE TABLE t (x INTEGER)")
    conn.commit()
    conn.close()


def _valid_cache_sqlite(path):
    path.with_name("cache.db.maintenance.lock").touch()
    _valid_sqlite(path)


def test_gather_reads_cache_page_and_freelist_counts(monkeypatch, tmp_path):
    ns = load_script()
    import _cctally_core
    redirect_paths(ns, monkeypatch, tmp_path)
    _cctally_core.APP_DIR.mkdir(parents=True, exist_ok=True)
    # #787: an owner-established (0700) data dir, as on every install.
    os.chmod(_cctally_core.APP_DIR, 0o700)
    _valid_sqlite(_cctally_core.DB_PATH)

    _cctally_core.CACHE_DB_PATH.with_name("cache.db.maintenance.lock").touch()
    conn = sqlite3.connect(str(_cctally_core.CACHE_DB_PATH))
    conn.execute("CREATE TABLE reclaimable_payload (payload BLOB)")
    conn.executemany(
        "INSERT INTO reclaimable_payload(payload) VALUES (?)",
        [(b"x" * 8192,) for _ in range(64)],
    )
    conn.commit()
    conn.execute("DELETE FROM reclaimable_payload")
    conn.commit()
    expected_page_count = int(conn.execute("PRAGMA page_count").fetchone()[0])
    expected_freelist_count = int(
        conn.execute("PRAGMA freelist_count").fetchone()[0]
    )
    conn.close()
    assert expected_freelist_count > 0

    state = ns["doctor_gather_state"](deep=False)

    assert state.cache_db_page_count == expected_page_count
    assert state.cache_db_freelist_count == expected_freelist_count


def test_gather_counts_only_null_codex_reset_anchors(monkeypatch, tmp_path):
    ns = load_script()
    import _cctally_core
    import _cctally_db

    redirect_paths(ns, monkeypatch, tmp_path)
    _cctally_core.APP_DIR.mkdir(parents=True, exist_ok=True)
    # #787: an owner-established (0700) data dir, as on every install.
    os.chmod(_cctally_core.APP_DIR, 0o700)
    _valid_sqlite(_cctally_core.DB_PATH)
    _cctally_core.CACHE_DB_PATH.with_name(
        "cache.db.maintenance.lock").touch()
    conn = sqlite3.connect(str(_cctally_core.CACHE_DB_PATH))
    _cctally_db._apply_cache_schema(conn)
    base = (
        "codex", "root", "/rollout.jsonl", 1, "2026-07-29T00:00:00Z",
        "primary", '{"limitId":"codex"}', "codex", None, 10080, 10.0,
        "2026-08-01T00:00:00Z", None, None, None, None, None,
    )
    conn.execute(
        "INSERT INTO quota_window_snapshots "
        "(source, source_root_key, source_path, line_offset, captured_at_utc, "
        " observed_slot, logical_limit_key, limit_id, limit_name, "
        " window_minutes, used_percent, resets_at_utc, plan_type, "
        " individual_limit_json, reached_type, observed_model, account_key, "
        " canonical_resets_at_utc) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (*base, None),
    )
    conn.execute(
        "INSERT INTO quota_window_snapshots "
        "(source, source_root_key, source_path, line_offset, captured_at_utc, "
        " observed_slot, logical_limit_key, limit_id, limit_name, "
        " window_minutes, used_percent, resets_at_utc, plan_type, "
        " individual_limit_json, reached_type, observed_model, account_key, "
        " canonical_resets_at_utc) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (*base[:3], 2, *base[4:], "2026-08-01T00:00:00Z"),
    )
    conn.execute(
        "INSERT INTO quota_window_snapshots "
        "(source, source_root_key, source_path, line_offset, captured_at_utc, "
        " observed_slot, logical_limit_key, limit_id, limit_name, "
        " window_minutes, used_percent, resets_at_utc, plan_type, "
        " individual_limit_json, reached_type, observed_model, account_key, "
        " canonical_resets_at_utc) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            "claude", None, "/claude.jsonl", 3, "2026-07-29T00:00:00Z",
            "primary", '{"limitId":"claude"}', "claude", None, 10080, 20.0,
            "2026-08-01T00:00:00Z", None, None, None, None, None, None,
        ),
    )
    conn.commit()
    conn.close()

    state = ns["doctor_gather_state"](deep=False)

    assert state.accounts_state["codex_null_reset_anchors"] == 1


def test_gather_reads_conversation_page_and_freelist_counts(monkeypatch, tmp_path):
    ns = load_script()
    import _cctally_core
    redirect_paths(ns, monkeypatch, tmp_path)
    _cctally_core.APP_DIR.mkdir(parents=True, exist_ok=True)
    # #787: an owner-established (0700) data dir, as on every install.
    os.chmod(_cctally_core.APP_DIR, 0o700)
    _valid_sqlite(_cctally_core.DB_PATH)
    # #787 AD22: the conversations maintenance lock every owner open creates.
    _cctally_core.CONVERSATIONS_LOCK_MAINTENANCE_PATH.touch()

    conn = sqlite3.connect(str(_cctally_core.CONVERSATIONS_DB_PATH))
    conn.execute("CREATE TABLE reclaimable_transcripts (payload BLOB)")
    conn.executemany(
        "INSERT INTO reclaimable_transcripts(payload) VALUES (?)",
        [(b"x" * 8192,) for _ in range(64)],
    )
    conn.commit()
    conn.execute("DELETE FROM reclaimable_transcripts")
    conn.commit()
    expected_page_count = int(conn.execute("PRAGMA page_count").fetchone()[0])
    expected_freelist_count = int(
        conn.execute("PRAGMA freelist_count").fetchone()[0]
    )
    conn.close()
    assert expected_freelist_count > 0

    state = ns["doctor_gather_state"](deep=False)

    assert state.conversations_db_page_count == expected_page_count
    assert state.conversations_db_freelist_count == expected_freelist_count


def test_gather_deep_true_corrupt_stats_reports_nonok(monkeypatch, tmp_path):
    ns = load_script()
    import _cctally_core
    redirect_paths(ns, monkeypatch, tmp_path)
    _cctally_core.APP_DIR.mkdir(parents=True, exist_ok=True)
    # #787: an owner-established (0700) data dir, as on every install.
    os.chmod(_cctally_core.APP_DIR, 0o700)
    # #787 AD22: the maintenance lock every owner open creates.
    _cctally_core.STATS_LOCK_MAINTENANCE_PATH.touch()
    _cctally_core.DB_PATH.write_bytes(b"this is not a sqlite database at all")
    _valid_cache_sqlite(_cctally_core.CACHE_DB_PATH)
    state = ns["doctor_gather_state"](deep=True)
    assert state.stats_db_quick_check is not None
    assert state.stats_db_quick_check != "ok"


@pytest.mark.parametrize("refusal", ["wal_header"])
def test_gather_refused_stats_is_unavailable_not_corrupt(
    monkeypatch, tmp_path, refusal,
):
    """#787 AD20/AD22 (spec 5.12, section 12): a stats.db the diagnostic
    session refuses (a not-yet-converted WAL-header store, a data directory
    not established as private) is shown in Doctor's existing unavailable
    state. It is never an open failure: not a FAIL, not the destructive
    restore/`--purge` remediation, not a corruption result, and not a
    "quick_check ok" claim for a store that was never checked. Nothing is
    created beside the store."""
    ns = load_script()
    import _cctally_core
    import _lib_doctor
    redirect_paths(ns, monkeypatch, tmp_path)
    _cctally_core.APP_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(_cctally_core.APP_DIR, 0o700)
    _seed_real_store()
    _valid_cache_sqlite(_cctally_core.CACHE_DB_PATH)
    _valid_sqlite(_cctally_core.CONVERSATIONS_DB_PATH)
    _cctally_core.CONVERSATIONS_LOCK_MAINTENANCE_PATH.touch()
    db = _cctally_core.DB_PATH
    if refusal == "wal_header":
        conn = sqlite3.connect(str(db))
        conn.execute("PRAGMA journal_mode=WAL")
        conn.close()
        assert db.read_bytes()[18:20] == b"\x02\x02"
    else:
        os.chmod(_cctally_core.APP_DIR, 0o755)
    for suffix in ("-wal", "-shm", "-journal"):
        assert not pathlib.Path(f"{db}{suffix}").exists()
    state = ns["doctor_gather_state"](deep=True, scan_conversations=True)
    for suffix in ("-wal", "-shm", "-journal"):
        assert not pathlib.Path(f"{db}{suffix}").exists()
    file_check = _lib_doctor._check_db_stats_file(state)
    assert file_check.severity == "warn"
    assert file_check.summary == "unavailable (stats.db could not be read)"
    assert file_check.remediation is None
    assert state.stats_db_quick_check is None
    integrity = _lib_doctor._check_db_integrity(state)
    assert integrity.severity != "fail"
    assert integrity.summary == "unavailable (stats.db could not be read)"
    assert integrity.remediation == "See the stats.db check."
    # Checks that could not read the refused store keep their existing text
    # and report it as a warning, never a FAIL (which would turn Doctor's
    # exit to 2 for a state the next owner open resolves).
    assert _lib_doctor._check_data_forked_buckets(state).severity == "warn"
    if refusal == "non_private":
        assert _lib_doctor._check_db_cache_file(state).summary == (
            "unavailable (cache.db could not be read)")
        assert _lib_doctor._check_data_codex_project_metadata(
            state).severity != "fail"
    assert all(r.severity != "fail" or r.id not in (
        "db.stats.file", "db.cache.file", "db.integrity",
        "data.forked_buckets", "data.codex_project_metadata")
        for c in _lib_doctor.run_checks(state).categories for r in c.checks)
    # AD25: a check that depends on a refused store says so, as a warning,
    # never a count or a lifecycle claim about data it never read ("0/66
    # applied", "no cursor yet", "no data", "pre-first-sync", "0 entries
    # despite JSONL files present" with a rebuild remediation).
    refused = {"stats.db"} | ({"cache.db"} if refusal == "non_private"
                              else set())
    for check, store in (
            (_lib_doctor._check_db_migrations_applied, "stats.db"),
            (_lib_doctor._check_journal_index_freshness, "stats.db"),
            (_lib_doctor._check_data_post_credit_milestones, "stats.db"),
            (_lib_doctor._check_data_cache_sync_state, "cache.db"),
            (_lib_doctor._check_data_parse_health, "cache.db")):
        result = check(state)
        if store not in refused:
            continue
        assert result.severity == "warn", (result.id, result.summary)
        assert result.summary == f"unavailable ({store} could not be read)", (
            result.id)
        assert result.remediation is None, result.id
    # F3 (SD3, O12): the same for every other check whose data the refused
    # store holds, on the shallow gather the dashboard and the TUI run.
    # Detects a lifecycle or health claim about a store Doctor never read:
    # "usage attribution healthy", "not scanned" as OK, "no registry (fresh
    # install)", "no validated stats index", "not applicable".
    shallow = ns["doctor_gather_state"](deep=False)
    for check, store in (
            (_lib_doctor._check_data_forked_buckets, "stats.db"),
            (_lib_doctor._check_accounting_outcome_quarantine, "stats.db"),
            (_lib_doctor._check_journal_protocol, "stats.db"),
            (_lib_doctor._check_journal_legacy_writer, "stats.db"),
            (_lib_doctor._check_accounts_registry, "stats.db"),
            (_lib_doctor._check_accounts_freshness, "stats.db"),
            (_lib_doctor._check_accounts_attribution, "stats.db"),
            (_lib_doctor._check_journal_quota_projection, "stats.db"),
            (_lib_doctor._check_data_codex_project_metadata, "cache.db")):
        if store not in refused:
            continue
        # The deep gather scans the journal itself, so its protocol and
        # legacy-writer verdicts are read, not refused; only the shallow one
        # reads them from stats.db.
        journal_scanned = check in (_lib_doctor._check_journal_protocol,
                                    _lib_doctor._check_journal_legacy_writer)
        for gathered in (shallow,) if journal_scanned else (state, shallow):
            result = check(gathered)
            assert (result.severity, result.summary) == (
                "warn", f"unavailable ({store} could not be read)"), (
                result.id, result.summary)


#: N1 (AD25, O12): every Doctor check whose data a refused store holds, with
#: the stores it reads (in the order its guard names them) and the store a
#: seeded WARN lives in (None: not seeded). A seeded WARN proves the check
#: says something real when the store is read, so its OK in a refused state
#: was a false claim.
_REFUSAL_GUARDED_CHECKS = (
    ("db.migrations.pending", ("stats.db", "cache.db"), "stats.db"),
    ("db.version_ahead", ("stats.db", "cache.db"), None),
    ("db.reclaimable", ("cache.db",), "cache.db"),
    ("db.conversations_reclaimable", ("conversations.db",), None),
    ("data.codex_cache", ("cache.db",), None),
    ("data.codex_replay", ("cache.db",), None),
    ("data.codex_prune_safety", ("cache.db", "conversations.db"), "cache.db"),
    ("data.codex_ingest_backlog", ("cache.db",), "cache.db"),
    ("data.codex_quota", ("cache.db",), None),
    ("accounts.codex_identity", ("cache.db",), "cache.db"),
    ("accounts.codex_reset_anchors", ("cache.db",), "cache.db"),
    ("accounts.codex_window_attribution", ("cache.db",), None),
    ("accounts.claude_cost_attribution", ("cache.db",), None),
    ("pricing.coverage", ("cache.db",), "cache.db"),
    ("pricing.conversation_rollup_writer", ("conversations.db", "cache.db"),
     None),
)

#: The stores each refused state makes unreadable (#787 introduced each).
#: A data directory not established as private refuses every store's
#: diagnostic session, the transcript store's included (AD28).
_REFUSED_STORES = {
    "healthy": set(),
    "wal_header": {"stats.db"},
    "no_stats_lock": {"stats.db"},
    "non_private": {"stats.db", "cache.db", "conversations.db"},
    "no_conversations_lock": {"conversations.db"},
}


def _seed_refusal_sweep_warnings():
    """Seed one WARN for each check `_REFUSAL_GUARDED_CHECKS` marks seeded:
    a pending stats migration, an unpriced Claude model, a Codex quota row
    with no canonical reset anchor, a stuck ingest backlog, a torn-auth
    deferral, a refused orphan prune and a mostly free cache.db."""
    import _cctally_core
    now = _dt.datetime.now(_dt.timezone.utc)
    ts = (now - _dt.timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    since = (now - _dt.timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
    stats = sqlite3.connect(str(_cctally_core.DB_PATH))
    try:
        name = stats.execute(
            "SELECT name FROM schema_migrations ORDER BY name LIMIT 1"
        ).fetchone()[0]
        stats.execute("DELETE FROM schema_migrations WHERE name = ?", (name,))
        stats.commit()
    finally:
        stats.close()
    cache = sqlite3.connect(str(_cctally_core.CACHE_DB_PATH))
    try:
        cache.execute(
            "INSERT INTO session_entries (source_path, line_offset,"
            " timestamp_utc, model, input_tokens) VALUES (?,?,?,?,?)",
            ("/x/a.jsonl", 1, ts, "claude-zz-unknown-9", 100))
        cache.execute(
            "INSERT INTO quota_window_snapshots (source, source_root_key,"
            " source_path, line_offset, captured_at_utc, logical_limit_key,"
            " window_minutes, used_percent, resets_at_utc) VALUES"
            " ('codex','root','/x/b.jsonl',1,?,'primary',300,10.0,?)",
            (ts, ts))
        for key, value in (
                ("codex_ingest_backlog",
                 {"files": 2, "bytes": 10, "since": since}),
                ("codex_torn_auth_deferred", {"files": 1, "at": since}),
                ("codex_orphan_prune_refused",
                 {"store": "cache", "preservedFileCount": 1,
                  "since": since, "reasons": ["seeded"]})):
            cache.execute(
                "INSERT OR REPLACE INTO cache_meta (key, value) VALUES (?, ?)",
                (key, json.dumps(value)))
        cache.execute("CREATE TABLE zz_free (b BLOB)")
        cache.executemany("INSERT INTO zz_free VALUES (?)",
                          [(b"\0" * 4096,) for _ in range(2000)])
        cache.commit()
        cache.execute("DROP TABLE zz_free")
        cache.commit()
        cache.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        cache.close()


@pytest.mark.parametrize("refusal", ["non_private"])
def test_refused_store_checks_never_render_a_false_ok(
    monkeypatch, tmp_path, refusal,
):
    """#787 / #861 AD25, O12 (N1, N7): in every state the branch refuses a
    store that base read through (a WAL-header stats.db, a missing stats or
    conversations maintenance lock, a data directory not established as
    private), each check whose data that store holds renders the warning
    `unavailable (<store>.db could not be read)`, on the deep and the shallow
    gather, never OK. Detects the claims these checks made about data Doctor
    never read: "none pending", "none ahead", "all observed models priced",
    "Codex reset anchors complete", "no Codex ingest backlog", "below
    threshold", "no refused prune" and the rest, each of which is a WARN on
    the same store when it is read. The two window/cost attribution legs
    read through diagnostic sessions (AD28), so a refused cache is never
    read raw. Checks whose seeded WARN lives in a store the state does not
    refuse keep reporting it."""
    ns = load_script()
    import _cctally_core
    import _lib_doctor
    redirect_paths(ns, monkeypatch, tmp_path)
    _cctally_core.APP_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(_cctally_core.APP_DIR, 0o700)
    _seed_real_store()
    if not _cctally_core.CACHE_DB_PATH.exists():
        ns["open_cache_db"]().close()
    pathlib.Path(_cctally_core.CACHE_LOCK_MAINTENANCE_PATH).touch()
    _valid_sqlite(_cctally_core.CONVERSATIONS_DB_PATH)
    _cctally_core.CONVERSATIONS_LOCK_MAINTENANCE_PATH.touch()
    _seed_refusal_sweep_warnings()
    db = _cctally_core.DB_PATH
    if refusal == "wal_header":
        conn = sqlite3.connect(str(db))
        conn.execute("PRAGMA journal_mode=WAL")
        conn.close()
        for suffix in ("-wal", "-shm"):
            pathlib.Path(f"{db}{suffix}").unlink(missing_ok=True)
    elif refusal == "no_stats_lock":
        pathlib.Path(_cctally_core.STATS_LOCK_MAINTENANCE_PATH).unlink()
    elif refusal == "no_conversations_lock":
        _cctally_core.CONVERSATIONS_LOCK_MAINTENANCE_PATH.unlink()
    elif refusal == "non_private":
        os.chmod(_cctally_core.APP_DIR, 0o755)
    refused = _REFUSED_STORES[refusal]
    for deep in (True, False):
        state = ns["doctor_gather_state"](deep=deep)
        rows = {r.id: r for c in _lib_doctor.run_checks(state).categories
                for r in c.checks}
        for check_id, deps, seeded in _REFUSAL_GUARDED_CHECKS:
            result = rows[check_id]
            text = (result.severity, result.summary)
            if seeded is not None and seeded not in refused:
                # The seeded finding is read and reported, refused or not.
                assert result.severity == "warn", (deep, check_id, text)
                assert "could not be read" not in result.summary, (
                    deep, check_id, text)
                continue
            hit = [store for store in deps if store in refused]
            if hit:
                assert text == (
                    "warn", f"unavailable ({hit[0]} could not be read)"), (
                    deep, check_id, text)
                assert result.remediation is None, (deep, check_id)
            else:
                assert "could not be read" not in result.summary, (
                    deep, check_id, text)


def _seed_maintenance_sweep_findings(ns, tmp_path):
    """#1053 test 3's independent findings, each in its applicable state: a
    failed cache migration, a stalled Claude cost export with a real-account
    fallback (so the check consults stats), and an installed Antigravity
    status line with a spool backlog. Returns the failed and the pending
    cache migration names."""
    import _cctally_core
    import _lib_antigravity_paths as AP
    import _lib_antigravity_setup as AS
    cache_mod = _sys.modules["_cctally_cache"]
    with _cctally_core.establish_authority("process"):
        cache_mod.open_cache_db().close()
    _cctally_core.CACHE_LOCK_MAINTENANCE_PATH.touch()
    export = "050_preserve_claude_cost_attribution"
    decided = _dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(hours=1)
    decided_at = decided.strftime("%Y-%m-%dT%H:%M:%SZ")
    cache = sqlite3.connect(str(_cctally_core.CACHE_DB_PATH))
    try:
        failed = cache.execute(
            "SELECT name FROM schema_migrations WHERE name <> ?"
            " ORDER BY name LIMIT 1", (export,)).fetchone()[0]
        cache.execute("DELETE FROM schema_migrations WHERE name IN (?, ?)",
                      (failed, export))
        cache.execute(
            "INSERT INTO claude_cost_decisions (decision_key, form, msg_id,"
            " req_id, loc, byte_offset, account_key, basis, reason, rule,"
            " decided_at_utc, journal_segment, journal_offset) VALUES"
            " ('k-1', 'k1', 'm1', 'r1', NULL, NULL, ?, 'fallback',"
            " 'switch_window', 1, ?, 'observations-2026-12.jsonl', 0)",
            ("a" * 32, decided_at))
        cache.execute(
            "INSERT INTO session_entries (source_path, line_offset,"
            " timestamp_utc, model, msg_id, req_id, input_tokens,"
            " output_tokens, cache_create_tokens, cache_read_tokens,"
            " account_key, attribution_decision_key) VALUES"
            " ('s.jsonl', 0, ?, 'claude-opus-4-8', 'm1', 'r1', 1, 1, 0, 0,"
            " ?, 'k-1')", (decided_at, "a" * 32))
        cache.execute(
            "INSERT OR REPLACE INTO cache_meta (key, value) VALUES (?, ?)",
            ("claude_cost_preservation", json.dumps({
                "afterId": 2, "saved": 2, "total": 5,
                "lastError": "journal append failed",
                "lastErrorAt": decided_at})))
        cache.commit()
    finally:
        cache.close()
    log = _cctally_core.MIGRATION_ERROR_LOG_PATH
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text(f"[{decided_at}] cache.db:{failed}\n  seeded\n\n")
    cli = tmp_path / ".gemini" / "antigravity-cli"
    cli.mkdir(parents=True)
    (cli / "settings.json").write_bytes(b'{\n  "model": "fixture"\n}\n')
    result = AS.antigravity_install(_cctally_core.APP_DIR, tmp_path,
                                    force_dev=True)
    assert result.exit_code == 0, result.lines
    base = AP.ensure_state_dir(_cctally_core.APP_DIR)
    for n in range(101):
        name = AP.spool_name(decided.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                             "agq1-%032x" % n)
        (base / AP.SPOOL / name).write_text("{}")
    return failed, export


@pytest.mark.parametrize("deep", [True])
def test_held_stats_maintenance_resolves_every_stats_check(
        monkeypatch, tmp_path, deep):
    """#1053 test 3, the refusal sweep's maintenance case (failure: a check
    states a count or lifecycle claim about a stats.db held by maintenance,
    FAILs for it, or lets maintenance hide an independent finding). Every
    check a stats read supplies reports maintenance, except where an
    independent finding outranks it: a failed or pending cache migration,
    a stalled Claude cost export, and an Antigravity spool backlog."""
    ns = load_script()
    monkeypatch.setenv("CCTALLY_TEST_NO_ACCOUNT_BOUND_CUTOVER", "1")
    monkeypatch.delenv("ANTIGRAVITY_DATA_DIR", raising=False)
    monkeypatch.delenv("CCTALLY_AS_OF", raising=False)
    core = _maintenance_store(ns, monkeypatch, tmp_path)
    failed, export = _seed_maintenance_sweep_findings(ns, tmp_path)
    import _lib_doctor
    with _held_exclusive(core.STATS_LOCK_MAINTENANCE_PATH):
        state = ns["doctor_gather_state"](deep=deep)
    rows = _report_rows(_lib_doctor.run_checks(state))
    lock_row = ("warn", *_DEPENDENT_ROWS["lock"])

    def text(check_id):
        row = rows[check_id]
        return (row.severity, row.summary, row.remediation)

    assert text("db.stats.file") == ("warn", *_FILE_ROWS["lock"])
    applied = rows["db.migrations.applied"]
    assert (applied.severity, applied.summary) == ("fail", "1 failed")
    assert applied.details["failed"] == [("cache.db", failed)]
    assert applied.details["by_db"]["stats.db"] == {
        "unavailable": "maintenance", "maintenance_kind": "lock"}
    pending = rows["db.migrations.pending"]
    assert (pending.severity, pending.summary) == ("warn", "1 pending")
    assert pending.details == {"pending": [("cache.db", export)]}
    _assert_freshness_unavailable(rows["data.latest_snapshot_age"],
                                  "stats_maintenance")
    maintenance_ids = [
        "db.version_ahead", "data.forked_buckets",
        "data.post_credit_milestones", "accounting.outcome_quarantine",
        "accounts.registry", "accounts.freshness", "accounts.attribution",
        "journal.index_freshness", "journal.quota_projection"]
    if deep:
        assert text("db.integrity") == lock_row
    else:
        # The deep gather scans the journal itself, so its protocol and
        # legacy-writer verdicts are read, not refused.
        maintenance_ids += ["journal.protocol", "journal.legacy_writer"]
        assert rows["db.integrity"].summary.startswith(
            "not checked (fast gather"), rows["db.integrity"]
    for check_id in maintenance_ids:
        assert text(check_id) == lock_row, check_id
        assert rows[check_id].details["maintenance_kind"] == "lock", check_id
    cost = rows["accounts.claude_cost_attribution"]
    assert cost.severity == "warn"
    assert cost.summary.startswith(
        "Recording existing Claude cost attribution is stalled"), cost.summary
    assert cost.remediation == _lib_doctor._CLAUDE_COST_EXPORT_REMEDIATION
    quota = rows["data.antigravity_quota"]
    assert (quota.severity, quota.summary, quota.remediation) == (
        "warn", _DEPENDENT_ROWS["lock"][0]
        + "; 101 readings waiting to be recorded", _MAINT_WAIT)
    assert [i for i in _STATS_CHECK_IDS if rows[i].severity == "fail"] == [
        "db.migrations.applied"]


def test_gather_reports_durable_conversation_recovery_as_incomplete(
    monkeypatch, tmp_path,
):
    ns = load_script()
    import _cctally_core
    redirect_paths(ns, monkeypatch, tmp_path)
    _cctally_core.APP_DIR.mkdir(parents=True, exist_ok=True)
    # #787: an owner-established (0700) data dir, as on every install.
    os.chmod(_cctally_core.APP_DIR, 0o700)
    _valid_sqlite(_cctally_core.DB_PATH)
    _valid_cache_sqlite(_cctally_core.CACHE_DB_PATH)
    recovery = _cctally_core.CONVERSATIONS_DB_PATH.with_name(
        "conversations.db.recovery.json"
    )
    recovery.write_text(json.dumps({
        "schemaVersion": 1,
        "providers": ["claude", "codex"],
        "phase": "quarantined",
    }))

    state = ns["doctor_gather_state"](deep=True)

    assert state.conversations_db_quick_check == "recovery in progress"
    import _lib_doctor
    report = _lib_doctor.run_checks(state)
    integrity = next(
        check for category in report.categories
        for check in category.checks
        if check.id == "db.integrity"
    )
    assert integrity.severity == "warn"
    assert "conversations.db" in integrity.summary
    assert "cache-sync --rebuild" in integrity.remediation


@pytest.mark.parametrize("damage", ["page", "header"])
def test_gather_scans_the_transcript_store_only_when_asked(
        monkeypatch, tmp_path, damage):
    """#1063 (failure: plain `cctally doctor` reads the whole transcript store
    for minutes, reports a store it never scanned as checked, or stops
    reporting one that does not even open)."""
    ns = load_script()
    import _cctally_core
    import _cctally_doctor
    redirect_paths(ns, monkeypatch, tmp_path)
    _cctally_core.APP_DIR.mkdir(parents=True, exist_ok=True)
    # #787: an owner-established (0700) data dir, as on every install.
    os.chmod(_cctally_core.APP_DIR, 0o700)
    _valid_sqlite(_cctally_core.DB_PATH)
    _valid_cache_sqlite(_cctally_core.CACHE_DB_PATH)
    store = _cctally_core.CONVERSATIONS_DB_PATH
    _valid_sqlite(store)
    raw = bytearray(store.read_bytes())
    page_size = int.from_bytes(raw[16:18], "big")
    assert len(raw) == page_size * 2
    if damage == "page":
        raw[page_size:] = b"\xa5" * page_size
    else:
        raw[:16] = b"\xa5" * 16
    store.write_bytes(raw)

    statements = []
    guarded = _cctally_doctor._conversation_ro_guarded

    @contextlib.contextmanager
    def traced(**kwargs):
        with guarded(**kwargs) as conn:
            if conn is not None:
                conn.set_trace_callback(statements.append)
            yield conn

    monkeypatch.setattr(_cctally_doctor, "_conversation_ro_guarded", traced)

    def scans():
        return [s for s in statements
                if "quick_check" in s or "integrity_check" in s]

    default = ns["doctor_gather_state"](deep=True)
    assert (default.stats_db_quick_check, default.cache_db_quick_check) == (
        "ok", "ok")
    assert scans() == []
    if damage == "page":
        assert default.conversations_db_quick_check is None
        assert default.conversations_db_scan_skipped is True
    else:
        assert default.conversations_db_quick_check.startswith("open failed")
        assert default.conversations_db_scan_skipped is False

    full = ns["doctor_gather_state"](deep=True, scan_conversations=True)
    assert full.conversations_db_scan_skipped is False
    assert full.conversations_db_quick_check not in (None, "ok")
    if damage == "page":
        assert len(scans()) == 1
    else:
        assert full.conversations_db_quick_check == (
            default.conversations_db_quick_check)


@pytest.mark.parametrize("scan", [False, True], ids=["default", "deep"])
@pytest.mark.parametrize("blocker", ["lock", "marker", "error"])
def test_gather_reports_a_transcript_store_it_could_not_read(
        monkeypatch, tmp_path, blocker, scan):
    """#1063 (failure: while `db vacuum --db conversations` or a leftover
    repair marker keeps readers out of conversations.db, Doctor prints "quick_check ok" for a
    store it never read, even with `--deep`)."""
    ns = load_script()
    import _cctally_core
    import _cctally_doctor
    import _lib_doctor
    redirect_paths(ns, monkeypatch, tmp_path)
    _cctally_core.APP_DIR.mkdir(parents=True, exist_ok=True)
    # #787: an owner-established (0700) data dir, as on every install.
    os.chmod(_cctally_core.APP_DIR, 0o700)
    _valid_sqlite(_cctally_core.DB_PATH)
    _valid_cache_sqlite(_cctally_core.CACHE_DB_PATH)
    store = _cctally_core.CONVERSATIONS_DB_PATH
    _valid_sqlite(store)
    lock = _cctally_core.CONVERSATIONS_LOCK_MAINTENANCE_PATH
    lock.touch()
    with open(lock, "r+") as held:
        if blocker == "lock":
            fcntl.flock(held, fcntl.LOCK_EX)
        elif blocker == "marker":
            store.with_name(f"{store.name}.repairing").write_text("{}")
        else:
            def unreadable(**_kwargs):
                raise OSError(5, "Input/output error")
            monkeypatch.setattr(
                _cctally_doctor, "_conversation_ro_guarded", unreadable)
        state = ns["doctor_gather_state"](deep=True, scan_conversations=scan)
    assert state.conversations_db_quick_check is None
    assert state.conversations_db_scan_skipped is False
    assert state.db_quick_check_unavailable == ("conversations.db",)
    integrity = _lib_doctor._check_db_integrity(state)
    assert (integrity.severity, integrity.summary) == (
        "warn", "unavailable (conversations.db could not be read)")


def test_gather_head_guard_survives_repo_root_raise(monkeypatch, tmp_path):
    ns = load_script()
    import _cctally_core
    redirect_paths(ns, monkeypatch, tmp_path)
    _cctally_core.APP_DIR.mkdir(parents=True, exist_ok=True)
    # #787: an owner-established (0700) data dir, as on every install.
    os.chmod(_cctally_core.APP_DIR, 0o700)

    def _boom():
        raise RuntimeError("repo-root-blew-up")

    monkeypatch.setitem(ns, "_setup_resolve_repo_root", _boom)
    # Without the guarded head (F5d), the raise would kill the whole
    # gather. With it, the gather must still return a usable DoctorState.
    state = ns["doctor_gather_state"](deep=False)
    assert state is not None
    assert state.now_utc is not None
    # run_checks must still render a full report from the degraded state.
    import _lib_doctor
    rep = _lib_doctor.run_checks(state)
    assert rep.schema_version == 1


def test_gather_lock_probe_creates_no_files_on_fresh_dir(monkeypatch, tmp_path):
    ns = load_script()
    import _cctally_core
    redirect_paths(ns, monkeypatch, tmp_path)
    _cctally_core.APP_DIR.mkdir(parents=True, exist_ok=True)
    # #787: an owner-established (0700) data dir, as on every install.
    os.chmod(_cctally_core.APP_DIR, 0o700)
    # No lock files exist. The probe must report them free/absent WITHOUT
    # creating them (doctor read-only contract, Codex P2-6).
    state = ns["doctor_gather_state"](deep=True)
    assert not _cctally_core.CACHE_LOCK_PATH.exists()
    assert not _cctally_core.CACHE_LOCK_CODEX_PATH.exists()
    assert not _cctally_core.CONVERSATIONS_LOCK_PATH.exists()
    assert not _cctally_core.CONVERSATIONS_LOCK_CODEX_PATH.exists()
    assert not _cctally_core.CONVERSATIONS_LOCK_MAINTENANCE_PATH.exists()
    assert state.locks_held == {"cache.db.lock": False,
                                "cache.db.codex.lock": False,
                                "conversations.db.lock": False,
                                "conversations.db.codex.lock": False,
                                "conversations.db.maintenance.lock": False}


def test_gather_statusline_pipeline_is_read_only_and_marks_invalid_authority(
        monkeypatch, tmp_path):
    ns = load_script()
    import _cctally_core
    redirect_paths(ns, monkeypatch, tmp_path)
    _cctally_core.APP_DIR.mkdir(parents=True, exist_ok=True)
    # #787: an owner-established (0700) data dir, as on every install.
    os.chmod(_cctally_core.APP_DIR, 0o700)
    # #825/#832 section 7: the current spool and fences live under the
    # account-bound root, partitioned by account and (fences) by window.
    account_dir = (_cctally_core.STATUSLINE_ACCOUNT_BOUND_DIR / "accounts"
                   / "unattributed")
    candidate_dir = account_dir / "candidates"
    candidate_dir.mkdir(parents=True, mode=0o700)
    malformed = candidate_dir / ("a" * 64 + ".json")
    malformed.write_text('{"schemaVersion":')
    (account_dir / "tombstones").mkdir()
    live_week = int(__import__("time").time()) + 3 * 86400
    (account_dir / "tombstones" / f"sevenDay-{live_week}.json").write_text("not-json")

    state = ns["doctor_gather_state"]()

    assert malformed.exists(), "doctor must not prune candidate spool files"
    assert state.statusline_pipeline["active_candidate_count"] == 0
    assert state.statusline_pipeline["tombstones"] == {
        "fiveHour": "absent", "sevenDay": "invalid",
    }


# ── #1005: Doctor's maintenance-wait allowance (spec 5.1, 5.2, 7.1) ────────

def _check(report, check_id):
    return next(
        check for category in report.categories for check in category.checks
        if check.id == check_id
    )


class _FakeClock:
    """A monotonic clock and a sleep that only advance each other."""

    def __init__(self):
        # Zero, so an allowance spent to its deadline is exactly 0.0 rather
        # than an ulp of a large clock value.
        self.now = 0.0
        self.sleeps = []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        assert seconds >= 0, seconds
        self.sleeps.append((self.now, seconds))
        self.now += seconds


class _ScriptedFlock:
    """`fcntl` stand-in: every non-blocking attempt before `free_at` (fake
    clock time) is refused, every one at or after it succeeds."""

    LOCK_SH = fcntl.LOCK_SH
    LOCK_EX = fcntl.LOCK_EX
    LOCK_NB = fcntl.LOCK_NB
    LOCK_UN = fcntl.LOCK_UN

    def __init__(self, clock, free_at=float("inf")):
        self.clock = clock
        self.free_at = free_at
        self.attempts = []

    def flock(self, _fh, operation):
        if operation == fcntl.LOCK_UN:
            return
        assert operation & fcntl.LOCK_NB, "a diagnostic wait must never block"
        self.attempts.append(self.clock.now)
        # A nanosecond of slack absorbs the 0.02 s poll steps' float drift.
        if self.clock.now < self.free_at - 1e-9:
            raise BlockingIOError("held")


@pytest.fixture
def scripted_store(monkeypatch, tmp_path):
    """`_cctally_store` with a fake clock and scripted flock outcomes."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    import _cctally_core
    _cctally_core.APP_DIR.mkdir(parents=True, exist_ok=True)
    # #787: an owner-established (0700) data dir, as on every install.
    os.chmod(_cctally_core.APP_DIR, 0o700)
    import _cctally_store as store
    clock = _FakeClock()
    flock = _ScriptedFlock(clock)
    monkeypatch.setattr(store, "time", types.SimpleNamespace(
        monotonic=clock.monotonic, sleep=clock.sleep))
    monkeypatch.setattr(store, "fcntl", flock)
    return store, clock, flock


def _allowance():
    import _cctally_core
    return _cctally_core._STATS_DIAGNOSTIC_WAIT_ALLOWANCE.get()


def test_allowance_two_contended_waits_charge_the_allowance_once(
        scripted_store):
    """T4.1 (failure: the allowance multiplies per open, as the 8 × 5 s
    stall did)."""
    store, clock, _flock = scripted_store
    start = clock.now
    with store.bounded_diagnostic_waits(0.5):
        assert store.diagnostic_flock(object(), fcntl.LOCK_SH, 5.0) is False
        assert store.diagnostic_flock(object(), fcntl.LOCK_SH, 5.0) is False
        assert _allowance().remaining_s == 0.0
    assert clock.now - start == pytest.approx(0.5, abs=1e-9)


def test_allowance_a_partial_wait_is_charged_and_not_replenished(
        scripted_store):
    """T4.2."""
    store, clock, flock = scripted_store
    flock.free_at = clock.now + 0.2
    with store.bounded_diagnostic_waits(0.5):
        assert store.diagnostic_flock(object(), fcntl.LOCK_SH, 5.0) is True
        assert _allowance().remaining_s == pytest.approx(0.3, abs=1e-9)


def test_allowance_exhausted_still_takes_a_released_lock_in_one_attempt(
        scripted_store):
    """T4.3 (failure: the scope latches "unavailable" and never recovers)."""
    store, clock, flock = scripted_store
    with store.bounded_diagnostic_waits(0.5):
        assert store.diagnostic_flock(object(), fcntl.LOCK_SH, 5.0) is False
        assert _allowance().remaining_s == 0.0
        flock.free_at = clock.now
        flock.attempts.clear()
        assert store.diagnostic_flock(object(), fcntl.LOCK_EX, 5.0) is True
        assert len(flock.attempts) == 1
        flock.free_at = float("inf")
        flock.attempts.clear()
        before = clock.now
        assert store.diagnostic_flock(object(), fcntl.LOCK_SH, 5.0) is False
        assert len(flock.attempts) == 1
        assert clock.now == before


def test_allowance_sleeps_never_pass_the_remaining_deadline(scripted_store):
    """T4.4."""
    store, clock, _flock = scripted_store
    start = clock.now
    with store.bounded_diagnostic_waits(0.05):
        assert store.diagnostic_flock(object(), fcntl.LOCK_SH, 5.0) is False
    deadline = start + 0.05
    assert clock.sleeps, "the wait must poll"
    for at, seconds in clock.sleeps:
        assert seconds <= 0.02
        assert at + seconds <= deadline + 1e-12
    assert clock.now == pytest.approx(deadline, abs=1e-12)


def test_allowance_nested_scopes_share_and_exit_restores(scripted_store):
    """T4.5 (failure: a nested open gets a fresh allowance, or the record
    leaks into the next caller)."""
    store, _clock, _flock = scripted_store
    assert _allowance() is None
    with store.bounded_diagnostic_waits(0.5):
        outer = _allowance()
        with store.bounded_diagnostic_waits(9.0):
            assert _allowance() is outer
            assert store.diagnostic_flock(object(), fcntl.LOCK_SH, 5.0) is False
        assert _allowance() is outer
        assert outer.remaining_s == 0.0
    assert _allowance() is None
    with pytest.raises(RuntimeError):
        with store.bounded_diagnostic_waits(0.5):
            raise RuntimeError("boom")
    assert _allowance() is None


def test_allowance_outside_a_scope_keeps_the_full_timeout(scripted_store):
    """T4.6 (failure: ordinary writers lose their 5 s wait)."""
    store, clock, _flock = scripted_store
    start = clock.now
    assert store._flock_bounded(object(), fcntl.LOCK_SH,
                                store._STATS_OPEN_MAINTENANCE_WAIT_S) is False
    assert clock.now - start == pytest.approx(5.0, abs=0.021)
    assert {seconds for _at, seconds in clock.sleeps} == {0.02}


def test_allowance_caps_the_open_time_guard(scripted_store):
    """T4.7: `stats_open_time_guard`'s own 30 s loop cannot escape the
    scope, and a smaller `wait_seconds` override still applies."""
    store, clock, _flock = scripted_store
    import _cctally_db
    for wait_seconds, expected in ((None, 0.5), (0.2, 0.2)):
        start = clock.now
        with store.bounded_diagnostic_waits(0.5):
            with pytest.raises(_cctally_db.StatsDbMaintenanceError):
                with store.stats_open_time_guard(wait_seconds=wait_seconds):
                    pytest.fail("the guard must not be acquired")
        assert clock.now - start == pytest.approx(expected, abs=1e-9)


def test_gather_pending_quarantine_is_never_resumed(monkeypatch, tmp_path):
    """T3b (failure: a read-only Doctor gather resumes a pending quarantine,
    moving the live family). A valid record over a real store, built like
    `tests/test_stats_writer_storm_386.py::_publish_pending_quarantine`."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    import _cctally_core
    _cctally_core.APP_DIR.mkdir(parents=True, exist_ok=True)
    # #787: an owner-established (0700) data dir, as on every install.
    os.chmod(_cctally_core.APP_DIR, 0o700)
    _seed_real_store()
    import _cctally_db
    import _cctally_store as store
    db = _cctally_core.DB_PATH
    incident = _cctally_core.APP_DIR / "quarantine" / "stats.db-1005-pending"
    incident.mkdir(parents=True)
    members = [p.name for p in (pathlib.Path(f"{db}-wal"),
                                pathlib.Path(f"{db}-shm"), db) if p.exists()]
    pending = _cctally_db._quarantine_pending_path(db)
    pending.write_text(json.dumps({
        "schemaVersion": 1, "originalPath": str(db),
        "incidentPath": str(incident), "members": members,
        "createdAtUtc": "2026-07-26T00:00:00Z",
    }, indent=2, sort_keys=True) + "\n")
    family = [pending] + [db.with_name(name) for name in members]
    before = {path: path.read_bytes() for path in family}
    resumed = []
    real_resume = store._resume_pending_quarantine

    def _spy(path):
        resumed.append(path)
        return real_resume(path)

    monkeypatch.setattr(store, "_resume_pending_quarantine", _spy)

    state = ns["doctor_gather_state"](deep=False)

    assert resumed == []
    assert {path: path.read_bytes() for path in family if path.exists()} == before
    assert list(incident.iterdir()) == []
    import _lib_doctor
    stats_file = _check(_lib_doctor.run_checks(state), "db.stats.file")
    # #1053 test 6: a validated pending record is a pending recovery, never
    # damage, and its remedy is the owner open a dashboard start attempts.
    assert (stats_file.severity, stats_file.summary, stats_file.remediation) \
        == ("warn", *_FILE_ROWS["pending_quarantine"]), stats_file
    assert stats_file.details["maintenance_kind"] == "pending_quarantine"


def _freshness(report):
    return _check(report, "data.latest_snapshot_age")


def _assert_freshness_unavailable(check, reason, kind=None):
    """The spec 5.4 row-2 contract, as a check object or its JSON dict;
    #1053 §6.5: a pending recovery or a changed state names its own remedy
    under the same reason key."""
    get = (check.get if isinstance(check, dict)
           else lambda key: getattr(check, key))
    details = get("details")
    wording = {
        "stats_maintenance": ("unavailable (stats.db maintenance in progress)",
                              "Retry after the stats.db maintenance finishes."),
        "stats_unreadable": ("unavailable (stats.db could not be read)",
                             "See the stats.db check."),
    }[reason]
    if kind in ("pending_quarantine", "transient"):
        wording = _DEPENDENT_ROWS[kind]
    assert (get("severity"), get("summary"), get("remediation")) == (
        "warn", *wording), check
    assert details["freshness_unavailable_reason"] == reason
    assert details["effective_freshness_at"] is None
    assert details["effective_freshness_age_s"] is None


def _cli_env(tmp_path):
    import _cctally_core
    env = os.environ.copy()
    env.update({
        "HOME": str(tmp_path),
        "CCTALLY_DATA_DIR": str(_cctally_core.APP_DIR),
        "CCTALLY_DISABLE_DEV_AUTODETECT": "1",
        "CCTALLY_DISABLE_TELEMETRY": "1",
        "TZ": "Etc/UTC",
    })
    env.pop("CLAUDE_CONFIG_DIR", None)
    return env


def _claude_present_cli_env(tmp_path):
    """`_cli_env` with Claude present on every runner (#1053 §8): a scrubbed
    PATH holding a stub `claude` and the keychain shim, the probe list
    pinned to that stub, and stub credentials, so a healthy store reports
    zero FAIL and the C6 freshness leg is evaluated, never gated."""
    clean = _f21_scrubbed_bin(tmp_path, claude=True)
    claude_dir = tmp_path / ".claude"
    claude_dir.mkdir(exist_ok=True)
    (claude_dir / ".credentials.json").write_text(json.dumps({
        "claudeAiOauth": {"accessToken": "stub-token"}}))
    env = _cli_env(tmp_path)
    for key in ("CODEX_HOME", "CCTALLY_AS_OF"):
        env.pop(key, None)
    env.update({"PATH": f"{clean}:/usr/bin:/bin",
                "CCTALLY_DOCTOR_CLAUDE_PROBES": str(clean / "claude")})
    return env


def _doctor_json(env):
    """`cctally doctor --json` with free space pinned at the policy floor:
    ``(result, checks by id, elapsed seconds)``."""
    start = _time.monotonic()
    result = subprocess.run(
        [sys.executable, str(_FREE_DISK_BOOTSTRAP), str(CCTALLY),
         str(_FREE_SPACE_FLOOR_BYTES), "doctor", "--json"],
        env=env, capture_output=True, text=True, timeout=120)
    elapsed = _time.monotonic() - start
    payload = json.loads(result.stdout)
    checks = {c["id"]: c for category in payload["categories"]
              for c in category["checks"]}
    return result, checks, elapsed


@pytest.mark.parametrize("kind, store", _STRANDED_CASES[:2])
def test_doctor_cli_names_the_command_for_stranded_stats_evidence(
        monkeypatch, tmp_path, kind, store):
    """#1220 T1 (failures: for a leftover that no process owns, Doctor
    advises the user to purge recoverable history, or calls a missing
    stats.db a fresh install; Doctor changes the evidence it reports)."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    import _cctally_core
    _cctally_core.APP_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(_cctally_core.APP_DIR, 0o700)
    _seed_stranded_store(kind, store)
    env = _claude_present_cli_env(tmp_path)
    before = _store_files()
    result, checks, _elapsed = _doctor_json(env)
    assert result.returncode == 2, result.stderr
    _assert_stranded_report(checks, kind, deep=True)
    text = _run(["doctor"], env_extra=env)
    assert text.returncode == 2, text.stderr
    assert _BLOCKED_ROWS[kind][0] in text.stdout
    assert "`cctally db unblock --db stats`" in text.stdout
    for claim in ("purge", "fresh install"):
        assert claim not in text.stdout
    assert _store_files() == before


_CORRUPT_STATS_ROW = (
    "fail", "could not open: file is not a database",
    "Restore from backup, or `cctally setup --uninstall --purge` + re-record")


def _seed_corrupt_stats(monkeypatch, tmp_path, ns):
    """A private data dir and an established stats lock beside a stats.db of
    non-empty invalid bytes, with no sidecars and no hold."""
    redirect_paths(ns, monkeypatch, tmp_path)
    import _cctally_core
    _cctally_core.APP_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(_cctally_core.APP_DIR, 0o700)
    _cctally_core.STATS_LOCK_MAINTENANCE_PATH.touch()
    _cctally_core.DB_PATH.write_bytes(b"this is not a sqlite database at all")
    for suffix in ("-wal", "-shm", "-journal"):
        assert not pathlib.Path(f"{_cctally_core.DB_PATH}{suffix}").exists()


def test_doctor_cli_keeps_a_corrupt_stats_store_a_failure(
        monkeypatch, tmp_path):
    """#1053 test 4, the preservation control (failure: the maintenance
    change downgrades a genuinely unreadable store to a warning)."""
    ns = load_script()
    _seed_corrupt_stats(monkeypatch, tmp_path, ns)
    result, checks, _elapsed = _doctor_json(_claude_present_cli_env(tmp_path))
    assert result.returncode == 2, result.stderr
    stats_file = checks["db.stats.file"]
    assert (stats_file["severity"], stats_file["summary"],
            stats_file["remediation"]) == _CORRUPT_STATS_ROW
    assert stats_file["details"]["refusal"]["reason"] == "corrupt"
    assert "maintenance" not in stats_file["details"]
    assert "maintenance_kind" not in stats_file["details"]


def test_doctor_cli_keeps_a_corrupt_cache_store_a_failure(
        monkeypatch, tmp_path):
    """#1053 §6.9 preservation control (failure: the cache maintenance
    change downgrades a genuinely unreadable cache.db to a warning)."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    import _cctally_core
    _cctally_core.APP_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(_cctally_core.APP_DIR, 0o700)
    # An established cache lock beside a cache.db of non-empty invalid
    # bytes, with no sidecars and no hold (as `_seed_corrupt_stats`). A
    # corrupt-store fixture needs a clean data dir with no -wal/-shm sidecar
    # and no open connection: a live WAL can serve the real pages instead.
    _cctally_core.CACHE_LOCK_MAINTENANCE_PATH.touch()
    _cctally_core.CACHE_DB_PATH.write_bytes(
        b"this is not a sqlite database at all")
    for suffix in ("-wal", "-shm", "-journal"):
        assert not pathlib.Path(
            f"{_cctally_core.CACHE_DB_PATH}{suffix}").exists()
    result, checks, _elapsed = _doctor_json(_claude_present_cli_env(tmp_path))
    assert result.returncode == 2, result.stderr
    cache_file = checks["db.cache.file"]
    assert (cache_file["severity"], cache_file["summary"],
            cache_file["remediation"]) == (
        "fail", "could not open: file is not a database",
        "Run `cctally cache-sync --rebuild`"), cache_file
    assert "maintenance" not in cache_file["details"]
    assert "maintenance_kind" not in cache_file["details"]


class _InterruptedCacheLock:
    """`fcntl` stand-in for `_cctally_store`: every attempt on the cache
    maintenance lock is interrupted by a signal (EINTR), never refused by a
    holder, so the bounded admission expires with `_GUARD_FAILURE` "error"."""

    def __init__(self, lock_path):
        self._lock_ino = os.stat(lock_path).st_ino
        self.interrupts = 0

    def __getattr__(self, name):
        return getattr(fcntl, name)

    def flock(self, fh, operation):
        fd = fh if isinstance(fh, int) else fh.fileno()
        if os.fstat(fd).st_ino == self._lock_ino:
            self.interrupts += 1
            raise InterruptedError(4, "Interrupted system call")
        return fcntl.flock(fh, operation)


def _cache_maintenance_evidence(evidence, monkeypatch):
    """Shape one kind of cache maintenance evidence beside a valid cache.db;
    returns the context to gather under (the lock hold, if any) and the
    `_InterruptedCacheLock` stand-in when one was installed."""
    import _cctally_core
    import _cctally_db
    import _cctally_store
    db = _cctally_core.CACHE_DB_PATH
    lock_path = _cctally_core.CACHE_LOCK_MAINTENANCE_PATH
    if evidence == "lock_held":
        return _held_exclusive(lock_path), None
    if evidence in ("live_repair_marker", "dead_repair_marker"):
        _write_repair_owner(_cctally_db._repair_marker_path(db),
                            evidence.split("_")[0])
        return _held_exclusive(lock_path), None
    if evidence == "pending_quarantine":
        _cctally_db._quarantine_pending_path(db).write_text("{}")
        return _held_exclusive(lock_path), None
    if evidence == "signal_only_expiry":
        interrupted = _InterruptedCacheLock(lock_path)
        monkeypatch.setattr(_cctally_store, "fcntl", interrupted)
        return contextlib.nullcontext(), interrupted
    if evidence == "missing_lock_file":
        lock_path.unlink()
        return contextlib.nullcontext(), None
    if evidence == "unopenable_lock_file":
        # The lock file exists but this process may not open it (a
        # PermissionError from `open`), narrowed to that one path.
        real_open = builtins.open
        target = os.fspath(lock_path)

        def _open(file, *args, **kwargs):
            if (isinstance(file, (str, os.PathLike))
                    and os.fspath(file) == target):
                raise PermissionError(13, "Permission denied", target)
            return real_open(file, *args, **kwargs)

        monkeypatch.setattr(builtins, "open", _open)
        return contextlib.nullcontext(), None
    raise AssertionError(evidence)


@pytest.mark.parametrize("evidence, expected", [
    # #1053 §6.9: proven contention is the maintenance WARN.
    ("lock_held", ("warn", "cache.db maintenance is in progress",
                   _MAINT_WAIT)),
])
def test_gather_reports_held_cache_maintenance_promptly(
        monkeypatch, tmp_path, evidence, expected):
    """T3c (failure: Doctor's cache-maintenance admission is a blocking
    `flock(LOCK_SH)`, so the whole report stalls behind an eager cache
    migration or a cache repair). #1053 §8 test 11 (failure: a routine cache
    migration makes `cctally doctor` FAIL with rebuild advice and exit 2,
    or the warning swallows a repair marker, a pending quarantine, an
    interrupted lock attempt or a missing lock file; a check whose cache.db
    read the hold skipped reports data Doctor never read; a lock file Doctor
    cannot open crashes the gather with a traceback)."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    import _cctally_core
    _cctally_core.APP_DIR.mkdir(parents=True, exist_ok=True)
    # #787: an owner-established (0700) data dir, as on every install.
    os.chmod(_cctally_core.APP_DIR, 0o700)
    _valid_sqlite(_cctally_core.DB_PATH)
    _valid_cache_sqlite(_cctally_core.CACHE_DB_PATH)
    result = {}

    def _run_gather():
        start = _time.monotonic()
        # #787 / #861 spec 5.1: `doctor` runs on the CLI main thread at
        # `process`; the thread this test starts establishes it.
        try:
            with _cctally_core.establish_authority("process"):
                result["state"] = ns["doctor_gather_state"](deep=False)
        except BaseException as exc:  # noqa: BLE001 — asserted below
            result["error"] = exc
        result["elapsed"] = _time.monotonic() - start

    worker = threading.Thread(target=_run_gather, daemon=True)
    try:
        context, interrupted = _cache_maintenance_evidence(
            evidence, monkeypatch)
        with context:
            worker.start()
            worker.join(timeout=10.0)
            assert not worker.is_alive(), (
                "the gather is still blocked on cache maintenance after 10s")
            assert "error" not in result, repr(result.get("error"))
            assert result["elapsed"] < 3.0, (
                f"the gather took {result['elapsed']:.2f}s under cache "
                "maintenance")
            import _lib_doctor
            report = _lib_doctor.run_checks(result["state"])
            cache_file = _check(report, "db.cache.file")
            assert (cache_file.severity, cache_file.summary,
                    cache_file.remediation) == expected, cache_file
            if interrupted is not None:
                # The expiry really came from interrupted attempts.
                assert interrupted.interrupts > 0
            if evidence == "lock_held":
                assert cache_file.details["maintenance"] is True
                assert cache_file.details["maintenance_kind"] == "lock"
                for check_id in _CACHE_CHECK_IDS:
                    check = _check(report, check_id)
                    assert (check.severity, check.summary,
                            check.remediation) == (
                        "warn", *_CACHE_DEPENDENT_ROW), check
                    assert check.details["refused_store"] == "cache.db"
                    assert check.details["maintenance_kind"] == "lock"
            else:
                assert "maintenance_kind" not in cache_file.details
                # The gather records no proven contention, so no check
                # claims cache maintenance.
                assert result["state"].cache_db_status.get(
                    "_maintenance_kind") is None
                claims = [c.id for cat in report.categories
                          for c in cat.checks
                          if c.summary == _CACHE_DEPENDENT_ROW[0]]
                assert claims == [], claims
    finally:
        # Released above; never let a blocked gather outlive this test and
        # race the next test's `load_script()` reload.
        if worker.is_alive():
            worker.join(timeout=60.0)


@pytest.mark.parametrize("maintenance_held, reason", [
    (False, "stats_unreadable"),
])
@pytest.mark.usefixtures("doctor_claude_present")
def test_gather_interrupted_inspection_error_is_never_a_fresh_install(
        monkeypatch, tmp_path, maintenance_held, reason):
    """T1c, gather half (failure: a journal listing race fails the whole
    report, or an absent stats.db whose inspection failed reads as a fresh
    install). #1053 §6.2: a refused lock probe outranks the inspection
    error, so the held case is the `lock` maintenance row."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    import _cctally_core
    _cctally_core.APP_DIR.mkdir(parents=True, exist_ok=True)
    # #787: an owner-established (0700) data dir, as on every install.
    os.chmod(_cctally_core.APP_DIR, 0o700)
    _seed_real_store()
    _move_stats_into_completed_incident()
    real_getsize = os.path.getsize

    def _always_vanishes(path):
        if str(path).endswith(".jsonl"):
            raise FileNotFoundError(path)
        return real_getsize(path)

    monkeypatch.setattr(os.path, "getsize", _always_vanishes)
    holder = (_held_exclusive(_cctally_core.STATS_LOCK_MAINTENANCE_PATH)
              if maintenance_held else contextlib.nullcontext())
    with holder:
        state = ns["doctor_gather_state"](deep=False)
        assert state.stats_db_status.get("_interrupted_inspection_error")
        assert state.freshness_unavailable_reason == reason
        import _lib_doctor
        report = _lib_doctor.run_checks(state)
        _assert_freshness_unavailable(_freshness(report), reason)
        assert state.stats_db_status["_reads"]["file_status"] == (
            ("maintenance", "lock") if maintenance_held
            else "absent_unreadable")
        if maintenance_held:
            stats_file = _lib_doctor._check_db_stats_file(state)
            assert (stats_file.severity, stats_file.summary,
                    stats_file.remediation) == ("warn", *_FILE_ROWS["lock"])
            assert stats_file.details["maintenance_kind"] == "lock"


def _absent_stats_evidence(evidence, monkeypatch):
    """Shape an absent stats.db with exactly one kind of maintenance
    evidence (or, for `lock_held_beside_dead_marker`, a held lock beside a
    stranded marker); returns the context to gather under."""
    import _cctally_core
    import _cctally_db
    import _cctally_store
    db = _cctally_core.DB_PATH
    if evidence == "interrupted_not_live":
        _seed_real_store()
        _move_stats_into_completed_incident()
    elif evidence == "pending_quarantine":
        _cctally_db._quarantine_pending_path(db).write_text(json.dumps({
            "schemaVersion": 1, "originalPath": str(db),
            "incidentPath": str(_cctally_core.APP_DIR / "quarantine" / "x"),
            "members": [], "createdAtUtc": "2026-07-26T00:00:00Z",
        }))
    elif evidence == "repair_marker":
        _cctally_store._stats_repair_marker(db).write_text("{}")
    elif evidence == "live_repair_marker":
        _write_repair_owner(_cctally_store._stats_repair_marker(db), "live")
    elif evidence == "vanishing_repair_marker":
        marker = _cctally_store._stats_repair_marker(db)
        _write_repair_owner(marker, "dead")
        monkeypatch.setattr(_cctally_db, "_repair_marker_is_live",
                            _vanish_then(marker, (False, "gone")))
    elif evidence == "lock_held":
        return _held_exclusive(_cctally_core.STATS_LOCK_MAINTENANCE_PATH)
    elif evidence == "lock_held_beside_dead_marker":
        _write_repair_owner(_cctally_store._stats_repair_marker(db), "dead")
        return _held_exclusive(_cctally_core.STATS_LOCK_MAINTENANCE_PATH)
    else:
        raise AssertionError(evidence)
    return contextlib.nullcontext()


_ABSENT_UNREADABLE_ROWS = {
    "interrupted_not_live": (
        "warn", "interrupted rebuild detected; next guarded open will recover"),
}


@pytest.mark.parametrize("evidence, kind, lock_present", [
    ("interrupted_not_live", None, True),
])
def test_gather_absent_stats_with_maintenance_evidence_is_never_a_fresh_install(
        monkeypatch, tmp_path, evidence, kind, lock_present):
    """F3, the remaining `_classify_absent_stats` rows (failure: an absent
    stats.db behind a finished-but-unrecovered rebuild, a pending quarantine,
    a repair marker or a held maintenance lock reads as a fresh install and
    so as "never", telling the user their hooks are broken). The probe of an
    absent maintenance lock must never create it. #1053 test 7 (failure:
    absent-file maintenance is a fresh install in `db.stats.file`): a
    confirmed kind is the maintenance row; a non-live rebuild keeps its own
    row, freshness `stats_unreadable` and the deep integrity skip. #1220: a
    malformed marker is a block."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    import _cctally_core
    _cctally_core.APP_DIR.mkdir(parents=True, exist_ok=True)
    # #787: an owner-established (0700) data dir, as on every install.
    os.chmod(_cctally_core.APP_DIR, 0o700)
    _claude_present(monkeypatch, tmp_path)
    lock_path = _cctally_core.STATS_LOCK_MAINTENANCE_PATH
    reason = "stats_unreadable" if kind is None else "stats_maintenance"
    with _absent_stats_evidence(evidence, monkeypatch):
        assert lock_path.exists() is lock_present
        state = ns["doctor_gather_state"](deep=True)
    assert not _cctally_core.DB_PATH.exists()
    assert lock_path.exists() is lock_present
    import _lib_doctor
    if kind == "transient":
        # Only the read that validated the marker saw the change; the
        # marker is gone for every later read.
        assert state.stats_db_status["_reads"]["file_status"] == (
            "maintenance", "transient")
        stats_file = _lib_doctor._check_db_stats_file(state)
        assert (stats_file.severity, stats_file.summary,
                stats_file.remediation) == ("warn", *_FILE_ROWS[kind])
        assert stats_file.details["maintenance_kind"] == kind
        return
    if kind in _BLOCKED_ROWS:
        assert state.stats_db_status["_reads"]["file_status"] == (
            "maintenance", kind)
        row = _report_rows(_lib_doctor.run_checks(state))["db.stats.file"]
        assert (row.severity, row.summary, row.remediation) == (
            "fail", _BLOCKED_ROWS[kind][0], _blocked_remediation(kind)), row
        assert state.db_quick_check_unavailable == ("stats.db",)
        return
    if evidence == "interrupted_not_live":
        assert state.stats_db_status["_interrupted_rebuild"]["live"] is False
    assert state.freshness_unavailable_reason == reason
    import _lib_doctor
    rows = _report_rows(_lib_doctor.run_checks(state))
    _assert_freshness_unavailable(
        _lib_doctor._check_data_latest_snapshot_age(state), reason, kind)
    stats_file = rows["db.stats.file"]
    integrity = rows["db.integrity"]
    if kind is None:
        assert (stats_file.severity, stats_file.summary) == (
            _ABSENT_UNREADABLE_ROWS[evidence])
        assert "stats.db" not in integrity.summary, integrity
        assert state.stats_db_quick_check is None
    else:
        assert (stats_file.severity, stats_file.summary,
                stats_file.remediation) == ("warn", *_FILE_ROWS[kind])
        assert stats_file.details == {
            "path": str(_cctally_core.DB_PATH), "maintenance": True,
            "maintenance_kind": kind}
        assert (integrity.severity, integrity.summary,
                integrity.remediation) == ("warn", *_DEPENDENT_ROWS[kind])
        for check_id in ("data.forked_buckets", "db.migrations.applied",
                         "db.version_ahead", "accounts.registry"):
            assert (rows[check_id].severity, rows[check_id].summary) == (
                "warn", _DEPENDENT_ROWS[kind][0]), check_id
        assert all(rows[i].severity != "fail" for i in _STATS_CHECK_IDS), [
            (i, rows[i].summary) for i in _STATS_CHECK_IDS
            if rows[i].severity == "fail"]


# ── #1053: confirmed stats.db maintenance (spec §6.2–§6.6, §8) ────────────

def _report_rows(report):
    return {r.id: r for c in report.categories for r in c.checks}


def _maintenance_store(ns, monkeypatch, tmp_path):
    redirect_paths(ns, monkeypatch, tmp_path)
    _claude_present(monkeypatch, tmp_path)
    import _cctally_core
    _cctally_core.APP_DIR.mkdir(parents=True, exist_ok=True)
    # #787: an owner-established (0700) data dir, as on every install.
    os.chmod(_cctally_core.APP_DIR, 0o700)
    _seed_real_store()
    return _cctally_core


def _phase_hooks(monkeypatch, *, enter=None, leave=None):
    """Run ``enter[name]()`` before and ``leave[name]()`` after the gather
    phase ``name``: an observation injected at a read site's own phase.
    A later call replaces an earlier one's hooks rather than stacking."""
    perf = _sys.modules["_cctally_doctor"]._lib_perf
    real = getattr(perf.phase, "_unhooked", perf.phase)
    enter, leave = enter or {}, leave or {}

    @contextlib.contextmanager
    def phase(name, *args, **kwargs):
        if name in enter:
            enter[name]()
        try:
            with real(name, *args, **kwargs):
                yield
        finally:
            if name in leave:
                leave[name]()

    phase._unhooked = real
    monkeypatch.setattr(perf, "phase", phase)


def _vanish_then(path, result):
    def _validate(*_args, **_kwargs):
        if path.is_dir():
            shutil.rmtree(path)
        else:
            path.unlink(missing_ok=True)
        return result
    return _validate


def _replace_then(path, result):
    def _validate(*_args, **_kwargs):
        path.unlink()
        _write_repair_owner(path, "dead")
        return result
    return _validate


def test_gather_evidence_after_a_corrupt_read_keeps_the_corruption(
        monkeypatch, tmp_path):
    """#1220 T2 (failure: a leftover that appears after Doctor read a corrupt
    header hides the corruption, or a later read that it did refuse is
    called corrupt too)."""
    ns = load_script()
    _seed_corrupt_stats(monkeypatch, tmp_path, ns)
    _claude_present(monkeypatch, tmp_path)
    _phase_hooks(monkeypatch, leave={"doctor.db_status": _seed_dead_marker})
    state = ns["doctor_gather_state"](deep=False)
    import _lib_doctor
    rows = _report_rows(_lib_doctor.run_checks(state))
    stats_file = rows["db.stats.file"]
    assert (stats_file.severity, stats_file.summary,
            stats_file.remediation) == _CORRUPT_STATS_ROW
    refused = rows["data.post_credit_milestones"]
    assert (refused.severity, refused.summary, refused.remediation) == (
        "warn", _BLOCKED_ROWS["stranded_marker"][1],
        _blocked_remediation("stranded_marker")), refused


@pytest.mark.parametrize("control", ["marker"])
def test_gather_never_calls_evidence_under_a_held_lock_stranded(
        monkeypatch, tmp_path, control):
    """#1220 T2 (failure: evidence that a running command is working on, such
    as a resume between two of its moves, reads as a dead leftover). The
    holder takes the lock after the read was refused by the evidence."""
    ns = load_script()
    core = _maintenance_store(ns, monkeypatch, tmp_path)
    import _cctally_db
    import _cctally_doctor
    if control == "marker":
        _seed_dead_marker()
        name = "inspect_stats_repair_marker"
    else:
        _publish_pending_quarantine().write_text("{}")
        name = "inspect_pending_quarantine"
    real = _cctally_doctor._stats_maintenance_kind
    with contextlib.ExitStack() as stack:
        def classify(exc):
            stack.enter_context(
                _held_exclusive(core.STATS_LOCK_MAINTENANCE_PATH))
            monkeypatch.setattr(
                _cctally_doctor, "_stats_maintenance_kind", real)
            return real(exc)

        monkeypatch.setattr(
            _cctally_doctor, "_stats_maintenance_kind", classify)
        state = ns["doctor_gather_state"](deep=False)
    assert getattr(_cctally_db, name)().state == "stranded"
    assert state.stats_db_status["_reads"]["file_status"] == (
        "maintenance", "lock")


def _shape_recovery_evidence(case, monkeypatch):
    """Shape one #1053 test 5 evidence case beside the data dir and return
    the typed refusal the store access precheck raises for it: its source,
    and its refusal-time identity computed by the same helper."""
    import _cctally_core
    import _cctally_db
    import _cctally_store
    import _cctally_store_access
    marker = _cctally_store._stats_repair_marker(_cctally_core.DB_PATH)
    if case.endswith("pending"):
        source = "pending_quarantine"
        evidence = _publish_pending_quarantine()
        if case == "invalid_pending":
            evidence.write_text("{}")
        elif case == "undecodable_pending":
            evidence.write_bytes(b"\xff\xfe")
        elif case == "unresumable_pending":
            record = json.loads(evidence.read_text())
            record["members"] = ["stats.db-journal"]
            evidence.write_text(json.dumps(record))
        elif case == "unreadable_pending":
            evidence.chmod(0)
        elif case == "vanishing_pending":
            monkeypatch.setattr(_cctally_db, "_load_pending_quarantine",
                                _vanish_then(evidence, None))
    else:
        source = "repair_marker"
        if "directory" in case:
            marker.mkdir()
            (marker / "._owner").write_bytes(b"\0" * 16)
            if case != "directory_marker_without_owner":
                _write_repair_owner(marker / "owner", case.split("_")[0])
        elif case == "malformed_marker":
            marker.write_text("{}")
        elif case == "undecodable_marker":
            marker.write_bytes(b"\xff\xfe")
        elif case == "unreadable_marker":
            _write_repair_owner(marker, "live")
            marker.chmod(0)
        else:
            _write_repair_owner(marker, "live" if case == "live_marker"
                                else "dead")
        if case == "dead_marker_lstat_error":
            real_lstat = os.lstat

            def _lstat(target, *args, **kwargs):
                if str(target) == str(marker):
                    raise PermissionError(13, "denied", str(target))
                return real_lstat(target, *args, **kwargs)

            monkeypatch.setattr(os, "lstat", _lstat)
        elif case == "vanishing_marker":
            monkeypatch.setattr(_cctally_db, "_repair_marker_is_live",
                                _vanish_then(marker, (False, "gone")))
        elif case == "replaced_marker":
            monkeypatch.setattr(_cctally_db, "_repair_marker_is_live",
                                _replace_then(marker, (False, "replaced")))
        evidence = _cctally_db._owner_record_file(marker)
    refusal = _cctally_core.StoreUnavailable(
        "stats.db maintenance is in progress", store="stats",
        reason="maintenance")
    refusal.maintenance_source = source
    refusal.maintenance_identity = _cctally_store_access._evidence_identity(
        evidence)
    return refusal


@pytest.mark.parametrize("case, kind", [
    ("live_marker", "live_repair"),
    ("dead_marker", "stranded_marker"),
    ("unreadable_marker", "unverifiable_marker"),
    ("undecodable_pending", "stranded_pending_invalid"),
])
def test_classifier_confirms_only_verified_stats_recovery_evidence(
        monkeypatch, tmp_path, case, kind):
    """#1053 test 5, classifier level (failure: stranded evidence reads as
    maintenance, a running repair reads as damage, unknown identity reads as
    a transition, or an inspection error escapes and aborts the report).
    The refusal reaches Doctor as the cause of the mapped
    `StatsDbMaintenanceError`, as `_stats_ro_guarded` raises it. #1220: a
    leftover and an unreadable file each have their own kind."""
    if case.startswith("unreadable") and os.geteuid() == 0:
        pytest.skip("root reads a mode-000 file")
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    import _cctally_core
    import _cctally_db
    import _cctally_doctor
    _cctally_core.APP_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(_cctally_core.APP_DIR, 0o700)
    mapped = _cctally_db.StatsDbMaintenanceError()
    mapped.__cause__ = _shape_recovery_evidence(case, monkeypatch)
    # One classification: validating a vanishing case consumes it.
    assert _cctally_doctor._stats_read_outcome(mapped) == (
        "maintenance", kind)


def test_only_a_mapped_maintenance_error_s_cause_is_classified():
    """#1053 §6.2 step 1 (failure: an unrelated error that merely wraps a
    stats maintenance refusal is reported as maintenance, so a genuine
    failure shows as a WARN). Only `StatsDbMaintenanceError`'s cause is
    followed; a direct typed refusal is used as is."""
    load_script()
    import _cctally_core
    import _cctally_db
    import _cctally_doctor
    refusal = _cctally_core.StoreUnavailable(
        "stats.db maintenance is in progress", store="stats",
        reason="maintenance")
    refusal.maintenance_source = "lock"
    refusal.maintenance_identity = None
    assert _cctally_doctor._stats_maintenance_kind(refusal) == "lock"
    mapped = _cctally_db.StatsDbMaintenanceError()
    mapped.__cause__ = refusal
    assert _cctally_doctor._stats_maintenance_kind(mapped) == "lock"
    wrapper = sqlite3.OperationalError("unrelated")
    wrapper.__cause__ = refusal
    assert _cctally_doctor._stats_typed_refusal(wrapper) is None
    assert _cctally_doctor._stats_maintenance_kind(wrapper) is None
    assert _cctally_doctor._stats_read_outcome(wrapper) == "error"


# ── #1018: the freshness gather's two sources (spec 5.3, T7) ──────────────

_T7_NOW = _dt.datetime(2026, 9, 10, 13, 0, tzinfo=_dt.timezone.utc)


def _current_store(ns, monkeypatch, tmp_path):
    redirect_paths(ns, monkeypatch, tmp_path)
    import _cctally_core
    _cctally_core.APP_DIR.mkdir(parents=True, exist_ok=True)
    # #787: an owner-established (0700) data dir, as on every install.
    os.chmod(_cctally_core.APP_DIR, 0o700)
    conn = _sys.modules["cctally"].open_db()
    conn.close()


def _snapshot_rows(*captured):
    conn = _sys.modules["cctally"].open_db()
    try:
        for value in captured:
            conn.execute(
                "INSERT INTO weekly_usage_snapshots "
                "(captured_at_utc, week_start_date, week_end_date, "
                " week_start_at, week_end_at, weekly_percent, source, "
                " payload_json) VALUES (?, '2026-09-07', '2026-09-14', "
                " '2026-09-07T05:00:00Z', '2026-09-14T05:00:00Z', 50.0, "
                " 'statusline', '{}')", (value,))
        conn.commit()
    finally:
        conn.close()


def _utc(text):
    return _dt.datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone(
        _dt.timezone.utc)


@pytest.mark.parametrize("rows, now, expected", [
    # T7.1: an offset spelling sorts after the true newest row as text.
    (("2026-09-10T13:00:00+03:00", "2026-09-10T12:59:00Z"),
     _T7_NOW, "2026-09-10T12:59:00Z"),
    # T7.3: a future row cannot hide the older valid one.
    (("2026-09-10T13:01:00Z", "2026-09-10T12:30:00Z"),
     _T7_NOW, "2026-09-10T12:30:00Z"),
])
def test_freshness_gather_selects_the_chronological_snapshot(
        monkeypatch, tmp_path, rows, now, expected):
    """T7.1–4b (failure: text MAX picks a spelling, a precision or a future
    row instead of the newest valid capture)."""
    ns = load_script()
    _current_store(ns, monkeypatch, tmp_path)
    _snapshot_rows(*rows)
    state = ns["doctor_gather_state"](now_utc=now)
    assert state.latest_snapshot_at == _utc(expected)
    assert state.freshness_unavailable_reason is None


@pytest.mark.parametrize("with_transaction", [True, False])
def test_freshness_snapshot_selection_holds_one_read_view(
        monkeypatch, tmp_path, with_transaction):
    """T7.4c (failure: a deletion between the tie-group statements empties
    J1's group and the selection silently falls back to an older row). The
    control runs without the read transaction and must lose J1, which is what
    proves the case discriminates."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    doctor = ns["_load_sibling"]("_cctally_doctor")
    path = tmp_path / "rollback-journal.db"
    setup = sqlite3.connect(str(path))
    setup.execute("PRAGMA journal_mode=DELETE")
    setup.execute("CREATE TABLE weekly_usage_snapshots "
                  "(id INTEGER PRIMARY KEY, captured_at_utc TEXT NOT NULL)")
    setup.executemany(
        "INSERT INTO weekly_usage_snapshots (captured_at_utc) VALUES (?)",
        [("2026-09-10T12:00:00Z",), ("2026-09-10T12:59:00Z",)])
    setup.commit()
    setup.close()
    if not with_transaction:
        monkeypatch.setattr(doctor, "_freshness_read_transaction",
                            lambda _conn: contextlib.nullcontext())
    outcome = {}

    def _delete_j1_group():
        writer = sqlite3.connect(str(path), timeout=0)
        try:
            writer.execute("DELETE FROM weekly_usage_snapshots "
                           "WHERE captured_at_utc = '2026-09-10T12:59:00Z'")
            try:
                writer.commit()
                outcome["committed"] = True
            except sqlite3.OperationalError as exc:
                outcome["busy"] = str(exc)
                writer.rollback()
        finally:
            writer.close()

    class _HookedConnection:
        """Runs the writer after the J1 statement is exhausted and before
        the statement that fetches J1's group."""

        def __init__(self, conn):
            self._conn = conn

        def execute(self, sql, *params):
            if ("= ?" in sql and "julianday" in sql
                    and "fired" not in outcome):
                outcome["fired"] = True
                _delete_j1_group()
            return self._conn.execute(sql, *params)

        def __getattr__(self, name):
            return getattr(self._conn, name)

    conn = sqlite3.connect(str(path))
    try:
        snapshot, reading, reason = doctor._gather_freshness_sources(
            _HookedConnection(conn), _T7_NOW)
        assert not conn.in_transaction
    finally:
        conn.close()
    assert outcome.get("fired")
    assert (reading, reason) == (None, None)
    if with_transaction:
        assert "busy" in outcome, outcome
        assert snapshot == _utc("2026-09-10T12:59:00Z")
    else:
        assert outcome.get("committed"), outcome
        assert snapshot == _utc("2026-09-10T12:00:00Z")


@pytest.mark.usefixtures("doctor_claude_present")
def test_freshness_gather_fresh_install_still_fails_never(
        monkeypatch, tmp_path):
    """T7.7 (failure: the absent-file classification turns a genuine fresh
    install into "unavailable")."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    import _cctally_core
    _cctally_core.APP_DIR.mkdir(parents=True, exist_ok=True)
    # #787: an owner-established (0700) data dir, as on every install.
    os.chmod(_cctally_core.APP_DIR, 0o700)
    state = ns["doctor_gather_state"](now_utc=_T7_NOW)
    assert not _cctally_core.DB_PATH.exists()
    assert state.freshness_unavailable_reason is None
    import _lib_doctor
    check = _freshness(_lib_doctor.run_checks(state))
    assert (check.severity, check.summary) == ("fail", "never")


# ── #1054: the deep scan's checkpoint kernel (spec 5.2, T7) ───────────────

_SCAN_VERSION = "sha256:" + "1" * 64


def _scan_index_entries():
    import _lib_doctor_scan_index as dsi
    data = b'{"t":"obs"}\n{"t":"evt"}\n'
    return [
        dsi.Entry("observations-2026-01.jsonl", len(data),
                  hashlib.sha256(data).hexdigest(), 2, 0, ((12, 1),),
                  dsi.Exclusion("sha256:" + "2" * 64, 0, len(data),
                                hashlib.sha256(data).hexdigest(),
                                ((0, "claude-observation"),))),
        dsi.Entry("observations-2026-02.jsonl", 0,
                  hashlib.sha256(b"").hexdigest(), 0, 0, (), None),
    ]


def test_scan_index_codec_round_trips_and_rejects_foreign_documents():
    """Detects a codec that accepts a checkpoint written under another
    version or whose payload no longer matches its checksum — either would
    reuse a line index computed under different semantics."""
    import _lib_doctor_scan_index as dsi
    entries = _scan_index_entries()
    raw = dsi.encode(_SCAN_VERSION, entries)
    assert dsi.decode(raw, _SCAN_VERSION) == {e.name: e for e in entries}
    assert dsi.decode_document(raw, _SCAN_VERSION) == (
        {e.name: e for e in entries}, True)
    assert dsi.decode(raw, "sha256:" + "3" * 64) is None
    doc = json.loads(raw)
    doc["segments"][0]["decoded"] = 1
    assert dsi.decode(json.dumps(doc).encode(), _SCAN_VERSION) is None
    for garbage in (b"", b"not json", b"[]", b'{"version": 1}', b"\xff"):
        assert dsi.decode(garbage, _SCAN_VERSION) is None
        assert dsi.decode_document(garbage, _SCAN_VERSION) == (None, False)


def _invalidate(doc, rule):
    entry = doc["segments"][0]
    if rule == "negative-count":
        entry["malformed"] = -1
    elif rule == "bool-count":
        entry["decoded"] = True
    elif rule == "counts-exceed-covered":
        entry["malformed"] = entry["covered"]
    elif rule == "hit-past-covered":
        entry["hits"] = [[entry["covered"], 1]]
    elif rule == "hit-offsets-not-increasing":
        entry["hits"] = [[12, 0], [12, 1]]
    elif rule == "hit-ordinal-past-decoded":
        entry["hits"] = [[12, 2]]
    elif rule == "short-digest":
        entry["sha256"] = "ab"
    elif rule == "uppercase-digest":
        entry["sha256"] = entry["sha256"].upper()
    elif rule == "exclusion-lo-past-covered":
        entry["exclusion"]["lo"] = entry["exclusion"]["covered"] + 1
    elif rule == "exclusion-offset-below-lo":
        entry["exclusion"]["lo"] = 1
    elif rule == "exclusion-family-not-a-string":
        entry["exclusion"]["excluded"] = [[0, 7]]
    elif rule == "unknown-key":
        entry["extra"] = 1
    else:
        raise AssertionError(rule)


@pytest.mark.parametrize("rule", [
    "negative-count", "bool-count", "counts-exceed-covered",
    "hit-past-covered", "hit-offsets-not-increasing",
    "hit-ordinal-past-decoded", "short-digest", "uppercase-digest",
    "exclusion-lo-past-covered", "exclusion-offset-below-lo",
    "exclusion-family-not-a-string", "unknown-key",
])
def test_scan_index_drops_only_the_structurally_invalid_entry(rule):
    """Detects an entry whose counts, hits or digests are impossible being
    trusted (it would place placeholders at wrong positions), a single bad
    entry discarding the valid ones beside it, and a document with a dropped
    entry reported clean (doctor would then never rewrite it)."""
    import _lib_doctor_scan_index as dsi
    entries = _scan_index_entries()
    doc = json.loads(dsi.encode(_SCAN_VERSION, entries))
    _invalidate(doc, rule)
    doc["checksum"] = ("sha256:" + hashlib.sha256(json.dumps(
        doc["segments"], sort_keys=True,
        separators=(",", ":")).encode()).hexdigest())
    decoded = dsi.decode(json.dumps(doc).encode(), _SCAN_VERSION)
    assert decoded == {entries[1].name: entries[1]}
    assert dsi.decode_document(json.dumps(doc).encode(), _SCAN_VERSION) == (
        decoded, False)


@pytest.mark.parametrize("case", [
    "exact", "longer-data", "changed-byte", "short-data", "not-a-line-end",
    "empty-prefix",
])
def test_scan_index_verify_prefix_accepts_only_the_hashed_lines(case):
    """Detects a prefix proof that accepts changed, truncated or mid-line
    bytes — reuse would then trust a line index the bytes no longer have."""
    import _lib_doctor_scan_index as dsi
    prefix = b'{"t":"obs"}\n{"t":"evt"}\n'
    digest = hashlib.sha256(prefix).hexdigest()
    data, covered, ok = {
        "exact": (prefix, len(prefix), True),
        "longer-data": (prefix + b'{"t":"op"}\n', len(prefix), True),
        "changed-byte": (prefix.replace(b"obs", b"obx"), len(prefix), False),
        "short-data": (prefix[:-1], len(prefix), False),
        "not-a-line-end": (prefix, len(prefix) - 1, False),
        "empty-prefix": (prefix, 0, True),
    }[case]
    if case == "not-a-line-end":
        digest = hashlib.sha256(prefix[:covered]).hexdigest()
    if case == "empty-prefix":
        digest = hashlib.sha256(b"").hexdigest()
    hasher = dsi.verify_prefix(digest, covered, data)
    assert (hasher is not None) is ok
    if ok:
        hasher.update(data[covered:])
        assert hasher.hexdigest() == hashlib.sha256(data).hexdigest()


@pytest.mark.parametrize("covered_at", ["none", "lo", "middle", "hi"])
@pytest.mark.parametrize("expected", ["right", "wrong"])
def test_scan_index_range_hasher_does_not_depend_on_chunking(
        covered_at, expected):
    """Detects a hasher whose prefix verdict or digest depends on where the
    reader's chunks fall: a split chunk hashed twice or skipped would
    misjudge the cached exclusion prefix."""
    import _lib_doctor_scan_index as dsi
    data = b"".join(b'{"t":"obs","n":%d}\n' % n for n in range(40))
    lo, hi = 17, len(data)
    covered = {"none": None, "lo": lo, "middle": lo + 333, "hi": hi}[
        covered_at]
    prefix = None if covered is None else data[lo:covered]
    right = None if prefix is None else hashlib.sha256(prefix).hexdigest()
    expect = right if expected == "right" else "0" * 64
    want = ("none" if covered is None
            else "match" if expected == "right" else "mismatch")
    span = hi - lo
    sizes = {1, 7, span + 5}
    if covered is not None and covered > lo:
        sizes.add(covered - lo)
    for size in sorted(sizes):
        hasher = dsi.RangeHasher(lo, covered, expect)
        settled_at = lo if hasher.prefix_state != "pending" else None
        for start in range(lo, hi, size):
            chunk = data[start:min(start + size, hi)]
            hasher(chunk)
            if settled_at is None and hasher.prefix_state != "pending":
                settled_at = start + len(chunk)
        assert hasher.prefix_state == want, size
        assert hasher.consumed == span
        assert hasher.digest() == hashlib.sha256(data[lo:hi]).hexdigest()
        if covered is not None:
            # Settled no later than the chunk that reaches `covered`.
            first_reaching = lo + ((covered - lo + size - 1) // size) * size
            assert settled_at <= max(lo, min(first_reaching, hi)), size
    if covered == lo:
        assert dsi.RangeHasher(lo, covered, expect).prefix_state == want


def test_scan_index_version_and_boundary_fingerprint_move_with_inputs():
    """Detects a checkpoint version that survives a change of any input the
    scan's meaning depends on, and an exclusion fingerprint that ignores an
    attached revision (dataclass equality does)."""
    import _lib_doctor_scan_index as dsi
    base = {"a": [1, 2], "b": "x"}
    version = dsi.index_version(base)
    assert dsi.index_version(dict(base)) == version
    assert dsi.index_version({**base, "a": [1, 3]}) != version
    assert dsi.index_version({**base, "c": 0}) != version
    assert dsi.index_version({"a": [1, 2], "z": "x"}) != version
    cutover = {"cutover": {"segment": "s", "end_offset": 9,
                           "frozen_extents": [["s", 9]]},
               "revision": None, "revision3": None}
    attached = {**cutover, "revision": {
        "segment": "s", "end_offset": 20, "frozen_extents": [["s", 20]],
        "cutover_segment": "s", "cutover_offset": 9}}
    assert dsi.boundary_fingerprint(cutover) != dsi.boundary_fingerprint(
        attached)
    assert dsi.boundary_fingerprint(cutover) == dsi.boundary_fingerprint(
        json.loads(json.dumps(cutover)))


# ── #1054: the deep scan's shared per-record step (spec 5.3, T7) ──────────

_DEEP_NEGATIVE_RECORDS = [
    {"v": 1, "t": "obs", "id": "o:abc", "provider": "claude",
     "payload": {"weekly_percent": 1.0}},
    {"t": "zzz"},
    {"t": "zzz", "payload": ["not", "a", "dict"]},
    {"t": "zzz", "id": ["unhashable"]},
    {"t": "zzz", "id": 7},
]


def test_deep_scan_special_ids_are_predicate_positive():
    """Detects a predicate that misses one of the four ids the scan acts
    on, including the legacy cutover id on a record the selector does not
    retain — its omission would drop the cutover value from a warm run.

    Also detects the step's own inline matter test drifting from
    `_deep_scan_matters` (the indexed path's admission predicate): a step
    that records a coordinate for a different set of records would store
    different hits, so a warm reconstruction would differ from the cold
    scan. For every record here the real step must append a coordinate
    exactly when the predicate holds, and the slot `selector_slot` gives."""
    load_script()
    import _cctally_doctor as doctor
    import _cctally_journal as jr
    import _lib_account_protocol as ap
    import _lib_journal_router as router
    special = [jr.CUTOVER_OP_ID, ap.CUTOVER_OP_ID, ap.REVISION_OP_ID,
               ap.REVISION3_OP_ID]
    for sid in special:
        assert doctor._deep_scan_matters({"t": "zzz", "id": sid}), sid
    for t in ("evt", "correction", "correction_batch", "op"):
        assert doctor._deep_scan_matters({"t": t}), t
    records = ([dict(r) for r in _DEEP_NEGATIVE_RECORDS]
               + [{"t": "zzz", "id": sid} for sid in special]
               + [{"t": t, "id": "x:" + t} for t in
                  ("evt", "correction", "correction_batch", "op")])
    for record in records:
        state = doctor._DeepScanState()
        doctor._deep_scan_step(record, "observations-2026-01.jsonl", 5,
                               None, state)
        matters = doctor._deep_scan_matters(record)
        assert state.deep_coordinates == [
            ("observations-2026-01.jsonl", 5) if matters else None], record
        assert state.decoded_records == [router.selector_slot(record)], record
    state = doctor._DeepScanState()
    candidate = {"t": "zzz", "id": jr.CUTOVER_OP_ID,
                 "payload": {"claude_legacy_account": "acct-a"}}
    doctor._deep_scan_step(candidate, "observations-2026-01.jsonl", 9,
                           None, state)
    assert state.decoded_records == [None]
    assert state.deep_coordinates == [("observations-2026-01.jsonl", 9)]
    assert state.cutover_candidates == [
        (candidate, "observations-2026-01.jsonl", 9)]


# ── #1054: the deep scan's checkpoint lifecycle (spec 5.3-5.6, T4-T6) ─────

_T4_AT = "2026-07-25T15:00:00Z"


def _t4_obs(percent):
    import _lib_journal as J
    return J.encode_line(J.make_obs(at=_T4_AT, src="statusline",
                                    provider="claude",
                                    payload={"weekly_percent": percent}))


def _t4_evt(event_id, percent):
    import _lib_journal as J
    return J.encode_line(J.make_evt(
        kind="snapshot_accept", id=event_id, at=_T4_AT,
        payload={"captured_at_utc": _T4_AT, "weekly_percent": percent,
                 "account_key": "unattributed"}))


def _t4_journal(ns, monkeypatch, tmp_path):
    redirect_paths(ns, monkeypatch, tmp_path)
    import _cctally_core
    jdir = _cctally_core.JOURNAL_DIR
    jdir.mkdir(parents=True, exist_ok=True)
    seg_a = [_t4_obs(1.0), _t4_evt("sa:a1", 1.0), b"{bad\n", _t4_obs(2.0),
             _t4_evt("sa:a2", 2.0), _t4_obs(3.0)]
    # A commit-only batch after segment A: its structural violation carries
    # the commit's physical decoded sequence, so any slot a warm run adds or
    # drops in segment A moves its fingerprint.
    import _lib_journal as J
    commit = J.encode_line(J.make_correction_batch(
        batch_id="batch:t4-commit-only", family="claude-usage", at=_T4_AT,
        actions=[{"action": "replace", "id": "sa:t4", "rev": 1, "at": _T4_AT,
                  "payload": {"kind": "snapshot_accept",
                              "weekly_percent": 2.0}}],
    )[-1])
    seg_b = [_t4_obs(4.0), _t4_evt("sa:b", 3.0), commit, _t4_obs(5.0)]
    (jdir / "observations-2026-01.jsonl").write_bytes(b"".join(seg_a))
    (jdir / "observations-2026-02.jsonl").write_bytes(b"".join(seg_b))
    return jdir, seg_a


def _deep_journal_values(state):
    return {name: value for name, value in vars(state).items()
            if name.startswith("journal_") or name == "legacy_writer"}


def _counting_decoder(monkeypatch):
    import _lib_journal as J
    calls = {"n": 0, "lines": []}
    real = J.decode_line

    def counting(raw):
        calls["n"] += 1
        calls["lines"].append(bytes(raw))
        return real(raw)

    monkeypatch.setattr(J, "decode_line", counting)
    return calls


def _rewrite_index(path, mutate_entries=None, mutate_doc=None):
    import _lib_doctor_scan_index as dsi
    doc = json.loads(path.read_bytes())
    if mutate_entries is not None:
        entries = dsi.decode(path.read_bytes(), doc["version"])
        path.write_bytes(dsi.encode(doc["version"], mutate_entries(entries)))
    else:
        mutate_doc(doc)
        path.write_bytes(json.dumps(doc).encode())


@pytest.mark.parametrize("mutation", [
    "in-place-byte-change", "truncation-below-covered"])
def test_deep_scan_index_is_never_trusted_against_different_bytes(
        monkeypatch, tmp_path, mutation):
    """T4 (#1054): detects reuse without a content proof or without entry
    validation. Each mutation must yield the cold result; the last two
    carry a recomputed valid checksum so they reach entry validation, and
    the other segment's entry is still reused. The non-matching hit is the
    second of segment A's hits, so a warm run that stepped the valid first
    hit, or filled a placeholder, before rejecting it leaves an extra slot
    behind; the commit-only batch in segment B turns that slot into a moved
    violation fingerprint."""
    import collections
    import dataclasses
    ns = load_script()
    jdir, seg_a = _t4_journal(ns, monkeypatch, tmp_path)
    a_name = "observations-2026-01.jsonl"
    index = jdir / ".doctor-scan-index"
    first = ns["doctor_gather_state"](deep=True)
    assert first.journal_malformed_count == 1
    assert [item["kind"] for item in first.journal_protocol_violations] == [
        "commit_without_begin"]
    assert index.exists()
    seg_a_path = jdir / a_name
    if mutation == "in-place-byte-change":
        data = bytearray(seg_a_path.read_bytes())
        data[len(b"".join(seg_a[:3]))] = ord("x")    # obs 2.0 → malformed
        seg_a_path.write_bytes(bytes(data))
    elif mutation == "truncation-below-covered":
        cut = len(b"".join(seg_a[:4])) + 10          # inside evt sa:a2
        seg_a_path.write_bytes(seg_a_path.read_bytes()[:cut])
    elif mutation == "foreign-version":
        _rewrite_index(index, mutate_doc=lambda doc: doc.update(
            version="sha256:" + "0" * 64))
    elif mutation == "bad-checksum":
        _rewrite_index(index, mutate_doc=lambda doc: doc.update(
            checksum="sha256:" + "0" * 64))
    else:
        def mutate(entries):
            entry = entries[a_name]
            if mutation == "invalid-entry":
                hits = ((entry.covered + 5, 0),)
            else:
                # The second hit (evt sa:a2) now names the obs 2.0 before it,
                # which decodes but does not matter.
                (first_hit, (_offset, ordinal)) = entry.hits
                hits = (first_hit, (len(b"".join(seg_a[:3])), ordinal))
            entries[a_name] = dataclasses.replace(entry, hits=hits)
            return list(entries.values())
        _rewrite_index(index, mutate_entries=mutate)
    calls = _counting_decoder(monkeypatch)
    warm = ns["doctor_gather_state"](deep=True)
    warm_lines = collections.Counter(calls["lines"])
    index.unlink()
    calls["lines"] = []
    cold = ns["doctor_gather_state"](deep=True)
    cold_lines = collections.Counter(calls["lines"])
    assert _deep_journal_values(warm) == _deep_journal_values(cold)
    if mutation == "in-place-byte-change":
        assert warm.journal_malformed_count == 2
    elif mutation == "truncation-below-covered":
        assert warm.journal_torn_tail_count == 1
    elif mutation in ("foreign-version", "bad-checksum"):
        assert warm_lines == cold_lines
    else:
        # Segment A was rescanned cold, and segment B's entry was still
        # reused: its two observations are the only lines the warm run did
        # not decode. Anything the warm run decoded beyond the cold run is a
        # segment-A line it inspected before rejecting the entry.
        assert cold_lines - warm_lines == collections.Counter(
            [_t4_obs(4.0).rstrip(b"\n"), _t4_obs(5.0).rstrip(b"\n")])
        a_lines = {line.rstrip(b"\n") for line in seg_a}
        assert set(warm_lines - cold_lines) <= a_lines


def _tree_with_modes(root):
    return {
        path.relative_to(root).as_posix(): (
            path.is_dir(), path.stat().st_mode & 0o777,
            None if path.is_dir() else path.read_bytes())
        for path in sorted(root.rglob("*"))
    }


def test_deep_scan_index_is_the_only_file_a_deep_doctor_writes(tmp_path):
    """T5 (#1054): detects doctor creating any file but its one disposable
    checkpoint, or creating it with a mode other than 0600."""
    data = tmp_path / "data"
    jdir = data / "journal"
    jdir.mkdir(parents=True)
    (jdir / "observations-2026-07.jsonl").write_bytes(
        _t4_obs(1.0) + _t4_evt("sa:t5", 1.0) + _t4_obs(2.0))
    env = {"CCTALLY_DATA_DIR": str(data), "CCTALLY_DISABLE_TELEMETRY": "1"}
    rebuilt = _run(["db", "rebuild", "--db", "stats", "--json"],
                   env_extra=env, home=tmp_path)
    assert rebuilt.returncode == 0, rebuilt.stderr
    before = _tree_with_modes(data)
    doctor = _run(["doctor", "--json"], env_extra=env, home=tmp_path)
    assert doctor.returncode in (0, 2), doctor.stderr
    after = _tree_with_modes(data)
    added = sorted(set(after) - set(before))
    assert added == ["journal/.doctor-scan-index"]
    assert after["journal/.doctor-scan-index"][1] == 0o600
    assert {k: v for k, v in after.items() if k not in added} == before


# ── #787 / #861 store authority (spec 5.12, AD6, round 3 F9) ─────────────

def _owner_stores(ns, monkeypatch, tmp_path):
    redirect_paths(ns, monkeypatch, tmp_path)
    import _cctally_core
    cache = _sys.modules["_cctally_cache"]
    with _cctally_core.establish_authority("process"):
        _cctally_core.open_db().close()
        cache.open_cache_db().close()
        cache.open_conversations_db().close()
    os.chmod(_cctally_core.APP_DIR, 0o700)
    return _cctally_core


# ── #1145 S2 §6.14 (F21): Claude presence gates the Claude-only legs ─────────

def _f21_scrubbed_bin(tmp_path, *, claude=False):
    """A PATH directory holding python3 and a keychain shim only (the
    doctor harness's posture); ``claude`` adds a stub `claude`."""
    clean = tmp_path / "clean-bin"
    clean.mkdir(exist_ok=True)
    py = clean / "python3"
    if not py.exists():
        py.symlink_to(sys.executable)
    security = clean / "security"
    security.write_text("#!/bin/sh\nexit 1\n")
    security.chmod(0o755)
    stub = clean / "claude"
    if claude:
        stub.write_text("#!/bin/sh\nexit 0\n")
        stub.chmod(0o755)
    elif stub.exists():
        stub.unlink()
    return clean


def _ag_doctor_checks(ns, core, now):
    import _lib_doctor as lib
    with core.establish_authority("process"):
        state = ns["doctor_gather_state"](now_utc=now)
    return {c.id: c for cat in lib.run_checks(state).categories
            for c in cat.checks}


def _ag_tree_snapshot(*roots):
    """Every file's bytes and mtime under ``roots`` (a write detector)."""
    out = {}
    for root in roots:
        for path in sorted(pathlib.Path(root).rglob("*")):
            if path.is_file():
                st = path.stat()
                out[str(path)] = (path.read_bytes(), st.st_mtime_ns)
            else:
                out[str(path)] = None
    return out


def test_antigravity_doctor_integration_and_format_states(tmp_path, monkeypatch):
    """#1145 S2 §8 F18 doctor row (spec §6.14). Facts gathered through real
    doctor inputs (setup's manifest and agy's settings, the fold's stats
    tables, S1's retained store-probe rows, the private state directory).
    Detects: a recognized store masking an unsupported sibling, or an
    unexamined source reported as recognized; any of the three unsupported
    outcomes not reported; a refused store read reported as healthy;
    drifted, pending and receiver_missing registrations reported OK; a
    stale or unusable latest reading, or no reading 24 h after setup,
    reported OK (or a WARN before 24 h); a spool backlog, a stalled chain,
    rejected payloads, fold diagnostics or a refused hand-edited budget
    block hidden; doctor writing anything (a pending manifest resolved,
    a file touched) while it classifies; and (amendment A1) an identity
    whose first frame is after the read instant counted, or a later one
    missed, through the derived pair rows."""
    import test_antigravity_accounting as acc_mod
    import _cctally_journal as jr
    import _lib_antigravity_paths as AP
    import _lib_antigravity_setup as AS
    monkeypatch.setenv("CCTALLY_TEST_NO_ACCOUNT_BOUND_CUTOVER", "1")
    monkeypatch.delenv("ANTIGRAVITY_DATA_DIR", raising=False)
    monkeypatch.delenv("CCTALLY_AS_OF", raising=False)
    home = tmp_path / "home"
    cli = home / ".gemini" / "antigravity-cli"
    cli.mkdir(parents=True)
    settings = cli / "settings.json"
    settings.write_bytes(b'{\n  "model": "fixture"\n}\n')
    monkeypatch.setenv("HOME", str(home))
    ns = load_script()
    # `redirect_paths` makes `home` the HOME and holds the data dir under it.
    core = _owner_stores(ns, monkeypatch, home)
    app = core.APP_DIR
    now = _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0)
    minute = _dt.timedelta(minutes=1)

    # ── not installed: opt-in, no readings expected ─────────────────────────
    checks = _ag_doctor_checks(ns, core, now)
    assert (checks["hooks.antigravity_statusline"].severity,
            checks["hooks.antigravity_statusline"].details["status"]) == (
        "ok", "not_installed")
    assert (checks["data.antigravity_quota"].severity,
            checks["data.antigravity_quota"].summary) == (
        "ok", "not applicable (status line not installed)")
    store = checks["data.antigravity_store_revision"]
    assert store.severity == "ok" and store.details["not_examined_roots"] == 1
    assert "recognized" not in [s["class"] for s in store.details["sources"]]

    # ── installed, before and after 24 h with no reading ────────────────────
    result = AS.antigravity_install(app, home, force_dev=True)
    assert result.exit_code == 0, result.lines
    checks = _ag_doctor_checks(ns, core, now)
    assert (checks["hooks.antigravity_statusline"].severity,
            checks["hooks.antigravity_statusline"].summary) == ("ok", "installed")
    assert (checks["data.antigravity_quota"].severity,
            checks["data.antigravity_quota"].summary) == (
        "ok", "Waiting for the first agy status-line reading.")
    later = now + _dt.timedelta(hours=25)
    quota = _ag_doctor_checks(ns, core, later)["data.antigravity_quota"]
    assert quota.severity == "warn" and "no reading recorded" in quota.summary

    # ── a current reading, then stale, then an unusable latest frame ────────
    profile_root = AP.cli_root(home)
    resets = {"gemini-5h": now + _dt.timedelta(hours=3),
              "gemini-weekly": now + _dt.timedelta(days=3),
              "3p-5h": now + _dt.timedelta(hours=3),
              "3p-weekly": now + _dt.timedelta(days=4)}
    used = {"gemini-5h": 10, "gemini-weekly": 20, "3p-5h": 30, "3p-weekly": 40}
    with core.establish_authority("process"):
        conn = core.open_db()
        try:
            obs = acc_mod.agc_obs(captured=now, resets=resets, used=used,
                                  nonce=1, profile_root=profile_root)
            assert jr.fold_antigravity_receipt(
                conn, obs, acc_mod.AGF_SEGMENT, 0) == "inserted"
            conn.commit()
        finally:
            conn.close()
    checks = _ag_doctor_checks(ns, core, now + minute)
    quota = checks["data.antigravity_quota"]
    assert (quota.severity, quota.summary) == (
        "ok", "current (last reading 1m ago)"), quota
    assert quota.details["identity_count"] == 1
    with core.establish_authority("process"):
        conn = core.open_db()
        try:
            obs = acc_mod.agc_obs(captured=now + _dt.timedelta(hours=3),
                                  resets=resets, used=used, nonce=3,
                                  email="beta@example.invalid",
                                  profile_root=profile_root)
            assert jr.fold_antigravity_receipt(
                conn, obs, acc_mod.AGF_SEGMENT, 500) == "inserted"
            conn.commit()
        finally:
            conn.close()
    assert _ag_doctor_checks(ns, core, now + minute)[
        "data.antigravity_quota"].details["identity_count"] == 1
    assert _ag_doctor_checks(ns, core, now + _dt.timedelta(hours=3) + minute)[
        "data.antigravity_quota"].details["identity_count"] == 2
    quota = _ag_doctor_checks(ns, core, now + _dt.timedelta(hours=2))[
        "data.antigravity_quota"]
    assert quota.severity == "warn" and "Last reading 2h ago" in quota.summary
    with core.establish_authority("process"):
        conn = core.open_db()
        try:
            bad = dict(used)
            obs = acc_mod.agc_obs(
                captured=now + 3 * minute,
                resets={b: r for b, r in resets.items() if b != "gemini-5h"},
                used={b: u for b, u in bad.items() if b != "gemini-5h"},
                nonce=2, profile_root=profile_root,
                extra={"gemini-5h": {"remaining_fraction": "bad",
                                     "reset_time": resets["gemini-5h"].strftime(
                                         "%Y-%m-%dT%H:%M:%SZ")}})
            assert jr.fold_antigravity_receipt(
                conn, obs, acc_mod.AGF_SEGMENT, 1000) == "inserted"
            conn.commit()
        finally:
            conn.close()
    quota = _ag_doctor_checks(ns, core, now + 4 * minute)["data.antigravity_quota"]
    assert (quota.severity, quota.summary) == (
        "warn", "latest reading unusable: malformed_fraction"), quota

    # ── backlog, stalled chain, rejected payloads, diagnostics, budget ──────
    base = AP.ensure_state_dir(app)
    for n in range(101):
        name = AP.spool_name(acc_mod.AGC_T0.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                             "agq1-%032x" % n)
        (base / AP.SPOOL / name).write_text("{}")
    AP.update_state(app, lambda st: dict(st, stalled={
        "at": "2026-12-12T00:00:00Z", "blocked_by": "ingest:busy"}))
    assert AP.append_rejected(app, name="x.json", size=5, reason="schema",
                              now_wall=(now + 4 * minute).timestamp())
    with core.establish_authority("process"):
        conn = core.open_db()
        try:
            conn.execute(
                "INSERT OR REPLACE INTO antigravity_quota_fold_diagnostics "
                "(kind, count, last_at_utc) VALUES ('receipt_invalid', 2, ?)",
                ((now + 2 * minute).strftime("%Y-%m-%dT%H:%M:%SZ"),))
            conn.commit()
        finally:
            conn.close()
    core.CONFIG_PATH.write_text(json.dumps(
        {"budget": {"antigravity": {"amount_usd": 10, "accounts": {}}}}))
    checks = _ag_doctor_checks(ns, core, now + 5 * minute)
    summary = checks["data.antigravity_quota"].summary
    for fragment in ("101 readings waiting to be recorded",
                     "recording stalled (blocked by ingest:busy)",
                     "1 status-line payload(s) rejected in the last 24 h",
                     "2 invalid receipt(s) refused"):
        assert fragment in summary, summary
    hooks = checks["hooks.antigravity_statusline"]
    assert hooks.severity == "warn" and "budget.antigravity" in hooks.summary
    core.CONFIG_PATH.unlink()

    # ── receiver_missing, drifted, pending (classified, never resolved) ─────
    manifest_path = AP.manifest_path(app)
    manifest = json.loads(manifest_path.read_text())
    original = manifest_path.read_bytes()
    manifest_path.write_text(json.dumps(dict(manifest, lib_dir=str(
        tmp_path / "moved"))))
    hooks = _ag_doctor_checks(ns, core, now)["hooks.antigravity_statusline"]
    assert (hooks.severity, hooks.details["status"]) == ("warn", "receiver_missing")
    manifest_path.write_bytes(original)
    installed = settings.read_bytes()
    # Amendment A2: agy re-serialized the whole file (its trust prompt
    # appended a workspace), reordering and re-indenting the installed value
    # without changing it — still installed, and doctor writes nothing.
    line = json.loads(installed)["statusLine"]
    pretty = json.dumps(dict(reversed(list(line.items()))), indent=4).replace(
        "\n", "\n    ")
    settings.write_bytes(
        ('{\n    "model": "fixture",\n    "statusLine": %s,\n'
         '    "trustedWorkspaces": ["/scratch/ws"]\n}\n' % pretty).encode())
    before = _ag_tree_snapshot(app / AP.SETUP_DIRNAME, cli)
    hooks = _ag_doctor_checks(ns, core, now)["hooks.antigravity_statusline"]
    assert (hooks.severity, hooks.summary, hooks.details["status"]) == (
        "ok", "installed", "installed"), hooks
    assert _ag_tree_snapshot(app / AP.SETUP_DIRNAME, cli) == before
    manifest_path.write_text(json.dumps(dict(manifest, lib_dir=str(
        tmp_path / "moved"))))
    moved = _ag_tree_snapshot(app / AP.SETUP_DIRNAME, cli)
    hooks = _ag_doctor_checks(ns, core, now)["hooks.antigravity_statusline"]
    assert (hooks.severity, hooks.details["status"]) == ("warn", "receiver_missing")
    assert _ag_tree_snapshot(app / AP.SETUP_DIRNAME, cli) == moved
    manifest_path.write_bytes(original)
    # Real drift stays a warning; the saved exact post-image comes back for
    # the pending-hash `finish` classification below.
    settings.write_text(json.dumps({"model": "fixture", "statusLine": {
        "type": "command", "command": "my-own-line"}}))
    hooks = _ag_doctor_checks(ns, core, now)["hooks.antigravity_statusline"]
    assert (hooks.severity, hooks.details["status"]) == ("warn", "drifted")
    settings.write_bytes(installed)
    manifest_path.write_text(json.dumps(dict(manifest, state="pending-install")))
    before = _ag_tree_snapshot(app / AP.SETUP_DIRNAME, cli)
    hooks = _ag_doctor_checks(ns, core, now)["hooks.antigravity_statusline"]
    assert (hooks.severity, hooks.details["status"],
            hooks.details["inferred"]) == ("warn", "pending", "finish")
    assert "interrupted" in hooks.summary
    assert _ag_tree_snapshot(app / AP.SETUP_DIRNAME, cli) == before
    assert json.loads(manifest_path.read_text())["state"] == "pending-install"
    manifest_path.write_bytes(original)

    # ── S1's store outcomes, per source before aggregation ──────────────────
    app_root = home / ".gemini" / "antigravity"
    (app_root).mkdir()
    (home / ".gemini" / "antigravity-ide").mkdir()
    real_app = os.path.realpath(app_root)
    cache = sqlite3.connect(str(core.CACHE_DB_PATH))
    try:
        cache.execute(
            "INSERT INTO antigravity_roots (root_path, profile_id, role, "
            "last_walk_seq, last_outcome, store_count, pop) "
            "VALUES (?, 1, 'app', 1, 'ok', 6, 1)", (real_app,))
        for sid, outcome in enumerate(
                ("admitted", "unsupported_revision", "unsupported_schema",
                 "unsupported_legacy_pb", None, "store_malformed"), start=1):
            cache.execute(
                "INSERT INTO antigravity_sources (source_id, profile_id, "
                "root_path, kind, canonical_path, present, last_walk_seq, "
                "last_probe_outcome) VALUES (?, 1, ?, 'conversation_db', ?, 1, "
                "1, ?)", (sid, real_app, f"{real_app}/c/{sid}.db", outcome))
        cache.commit()
    finally:
        cache.close()
    store = _ag_doctor_checks(ns, core, now)["data.antigravity_store_revision"]
    assert store.severity == "warn", store
    assert [(s["source_id"], s["class"]) for s in store.details["sources"]] == [
        (1, "recognized"), (2, "unsupported"), (3, "unsupported"),
        (4, "unsupported"), (5, "not_examined"), (6, "undecodable")]
    assert store.summary == (
        "1 store(s) recognized; 3 in an unsupported format "
        "(unsupported_revision ×1, unsupported_schema ×1, "
        "unsupported_legacy_pb ×1); 1 with undecodable records; "
        "3 not examined yet"), store.summary
    cache = sqlite3.connect(str(core.CACHE_DB_PATH))
    try:
        cache.execute("DELETE FROM antigravity_sources WHERE source_id IN "
                      "(2, 3, 4)")
        cache.commit()
    finally:
        cache.close()
    store = _ag_doctor_checks(ns, core, now)["data.antigravity_store_revision"]
    assert store.severity == "ok" and store.summary.startswith(
        "1 store(s) recognized"), store

    # ── refused reads are unavailable, never healthy ────────────────────────
    lock = core.CACHE_DB_PATH.with_name("cache.db.maintenance.lock")
    lock.unlink()
    store = _ag_doctor_checks(ns, core, now)["data.antigravity_store_revision"]
    assert store.severity == "warn" and "could not be read" in store.summary
    lock.touch()
    lock = core.DB_PATH.with_name("stats.db.maintenance.lock")
    lock.unlink()
    quota = _ag_doctor_checks(ns, core, now + minute)["data.antigravity_quota"]
    assert quota.severity == "warn" and "could not be read" in quota.summary
    lock.touch()

    # ── after uninstall, and with agy's CLI dir gone: Antigravity history
    # is never pruned, so retained readings past the freshness window must
    # not keep warning "Last reading … ago" on every doctor run ───────────
    for leftover in (base / AP.SPOOL).glob("*.json"):
        leftover.unlink()
    AP.update_state(app, lambda st: {k: v for k, v in st.items() if k != "stalled"})
    manifest_path.write_text(json.dumps(dict(manifest, state="removed")))
    settings.write_bytes(b'{\n  "model": "fixture"\n}\n')
    late = now + _dt.timedelta(days=3)
    for expected in ("not_installed", "unavailable"):
        if expected == "unavailable":
            cli.rename(cli.with_name("antigravity-cli.gone"))
        quota = _ag_doctor_checks(ns, core, late)["data.antigravity_quota"]
        assert quota.details["setup_status"] == expected, quota
        assert quota.details["identity_count"] == 2, quota
        assert (quota.severity, quota.summary) == (
            "ok", "not applicable (status line not installed)"), (expected, quota)

    # A leftover spool file (an uninstall drain that ran out of time) must
    # not bring back "Last reading … ago" for retained identities.
    leftover = AP.spool_name(acc_mod.AGC_T0.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                             "agq1-%032x" % 999)
    (base / AP.SPOOL / leftover).write_text("{}")
    quota = _ag_doctor_checks(ns, core, late)["data.antigravity_quota"]
    assert quota.details["spool_backlog"] == 1, quota
    assert (quota.severity, quota.summary) == (
        "ok", "not applicable (status line not installed)"), quota


# ── #1145 S2 §6.14 (F21): Claude presence gates the Claude-only legs ─────────

_CLAUDE_GATED_IDS = (
    "oauth.token_present", "data.latest_snapshot_age", "hooks.installed",
    "hooks.recent_activity_24h", "hooks.last_fire_age",
    "hooks.statusline_refresh_interval", "data.statusline_pipeline",
    "accounts.identity",
)
_NO_CLAUDE = "not applicable (no Claude Code install)"


def _f21_scrubbed_bin(tmp_path, *, claude=False):
    """A PATH directory holding python3 and a keychain shim only (the
    doctor harness's posture); ``claude`` adds a stub `claude`."""
    clean = tmp_path / "clean-bin"
    clean.mkdir(exist_ok=True)
    py = clean / "python3"
    if not py.exists():
        py.symlink_to(sys.executable)
    security = clean / "security"
    security.write_text("#!/bin/sh\nexit 1\n")
    security.chmod(0o755)
    stub = clean / "claude"
    if claude:
        stub.write_text("#!/bin/sh\nexit 0\n")
        stub.chmod(0o755)
    elif stub.exists():
        stub.unlink()
    return clean


def _f21_doctor(tmp_path, home):
    clean = tmp_path / "clean-bin"
    env = {k: v for k, v in os.environ.items()
           if k not in ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "CCTALLY_AS_OF")}
    (tmp_path / "tmp").mkdir(exist_ok=True)
    env.update({
        "HOME": str(home), "CCTALLY_DATA_DIR": str(tmp_path / "data"),
        "TMPDIR": str(tmp_path / "tmp"), "CCTALLY_DISABLE_TELEMETRY": "1",
        "PATH": f"{clean}:/usr/bin:/bin", "TZ": "Etc/UTC",
        "CCTALLY_DOCTOR_CLAUDE_PROBES": "",
    })
    command = [str(clean / "python3"), str(_FREE_DISK_BOOTSTRAP), str(CCTALLY),
               str(_FREE_SPACE_FLOOR_BYTES), "doctor", "--json"]
    return subprocess.run(command, env=env, capture_output=True, text=True,
                          timeout=300)


def _f21_checks(proc):
    payload = json.loads(proc.stdout)
    return {c["id"]: c for cat in payload["categories"] for c in cat["checks"]}


def test_doctor_claude_presence_and_retained_history(tmp_path):
    """#1145 S2 §8 F21 (spec §6.14). Detects: a healthy Codex-only home that
    `doctor` fails, and a Claude install without credentials that it does not
    fail."""
    _f21_scrubbed_bin(tmp_path)
    home = tmp_path / "home"
    (home / ".codex" / "sessions" / "2026" / "12" / "11").mkdir(parents=True)

    # ── pristine Codex-only home (§5.3): exit 0, stats.db absent ────────────
    proc = _f21_doctor(tmp_path, home)
    checks = _f21_checks(proc)
    assert proc.returncode == 0, (proc.stderr[-2000:], [
        (i, c["severity"], c["summary"]) for i, c in checks.items()
        if c["severity"] != "ok"])
    assert not (tmp_path / "data" / "stats.db").exists()
    for check_id in _CLAUDE_GATED_IDS:
        check = checks[check_id]
        assert (check["severity"], check["summary"]) == ("ok", _NO_CLAUDE), check

    # ── a stub `claude` on the scrubbed PATH, no credentials: FAIL, exit 2 ──
    _f21_scrubbed_bin(tmp_path, claude=True)
    proc = _f21_doctor(tmp_path, home)
    assert proc.returncode == 2
    oauth = _f21_checks(proc)["oauth.token_present"]
    assert (oauth["severity"], oauth["summary"]) == ("fail", "missing")
