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
    PENDING_REMEDIATION as _PENDING_REM,
    STATS_AND_CACHE_CHECK_IDS as _STATS_AND_CACHE_CHECK_IDS,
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
    stats_only_results as _stats_only_results,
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


def test_doctor_verbose_includes_details_block(tmp_path):
    """--verbose emits the `details:` sub-block when a check has a
    non-empty details dict. db.stats_db_status almost always has details
    (path / user_version), so verify the marker appears AND at least one
    `key: value` line follows."""
    r = _run(["doctor", "--verbose"], home=tmp_path)
    lines = r.stdout.splitlines()
    details_indices = [i for i, ln in enumerate(lines)
                       if ln.strip() == "details:"]
    assert details_indices, "--verbose produced no details: blocks"
    # At least one details: block must be followed by an indented
    # `key: value` line (kernel writes 8-space indent for details).
    found_kv = False
    for i in details_indices:
        if i + 1 < len(lines) and lines[i + 1].startswith("        "):
            kv = lines[i + 1].strip()
            if ":" in kv:
                found_kv = True
                break
    assert found_kv, "--verbose details: block had no key:value content"


def test_doctor_quiet_and_verbose_mutually_exclusive(tmp_path):
    r = _run(["doctor", "--quiet", "--verbose"], home=tmp_path)
    assert r.returncode == 2
    combined = (r.stderr + r.stdout).lower()
    assert "mutually exclusive" in combined or "not allowed with" in combined


def test_doctor_in_help_listing():
    r = _run(["--help"])
    assert "doctor" in r.stdout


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


def _gather(ns, monkeypatch, tmp_path, **kw):
    redirect_paths(ns, monkeypatch, tmp_path)
    import _cctally_core
    _cctally_core.APP_DIR.mkdir(parents=True, exist_ok=True)
    # #787: an owner-established (0700) data dir, as on every install.
    os.chmod(_cctally_core.APP_DIR, 0o700)
    return ns["doctor_gather_state"](**kw)


def test_gather_deep_false_skips_quick_check(monkeypatch, tmp_path):
    ns = load_script()
    import _cctally_core
    redirect_paths(ns, monkeypatch, tmp_path)
    _cctally_core.APP_DIR.mkdir(parents=True, exist_ok=True)
    # #787: an owner-established (0700) data dir, as on every install.
    os.chmod(_cctally_core.APP_DIR, 0o700)
    _valid_sqlite(_cctally_core.DB_PATH)
    _valid_cache_sqlite(_cctally_core.CACHE_DB_PATH)
    _valid_sqlite(_cctally_core.CONVERSATIONS_DB_PATH)
    state = ns["doctor_gather_state"](deep=False)
    assert state.stats_db_quick_check is None
    assert state.cache_db_quick_check is None
    assert state.conversations_db_quick_check is None


def test_gather_deep_true_healthy_dbs_ok(monkeypatch, tmp_path):
    ns = load_script()
    import _cctally_core
    redirect_paths(ns, monkeypatch, tmp_path)
    _cctally_core.APP_DIR.mkdir(parents=True, exist_ok=True)
    # #787: an owner-established (0700) data dir, as on every install.
    os.chmod(_cctally_core.APP_DIR, 0o700)
    _valid_sqlite(_cctally_core.DB_PATH)
    _valid_cache_sqlite(_cctally_core.CACHE_DB_PATH)
    _valid_sqlite(_cctally_core.CONVERSATIONS_DB_PATH)
    state = ns["doctor_gather_state"](deep=True)
    assert state.stats_db_quick_check == "ok"
    assert state.cache_db_quick_check == "ok"
    assert state.conversations_db_quick_check == "ok"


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


def test_null_reset_anchor_count_is_reused_until_its_inputs_move(
    monkeypatch, tmp_path,
):
    # #862 Task B: the count scans every Codex quota observation (~80 ms at
    # full size) on each 30 s Doctor refresh of an idle dashboard. It is
    # reused while the change ledger, the attribution revision and the file
    # are unchanged, and equals the cold count after each kind of mutation.
    import sqlite3
    load_script()
    import _cctally_db
    import _cctally_doctor as doctor

    path = tmp_path / "cache.db"
    conn = sqlite3.connect(str(path))
    _cctally_db._apply_cache_schema(conn)

    def row(offset, source, anchor):
        conn.execute(
            "INSERT INTO quota_window_snapshots "
            "(source, source_root_key, source_path, line_offset, "
            " captured_at_utc, observed_slot, logical_limit_key, limit_id, "
            " window_minutes, used_percent, resets_at_utc, "
            " canonical_resets_at_utc) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (source, "root", "/rollout.jsonl", offset,
             "2026-07-29T00:00:00Z", "primary", '{"limitId":"codex"}',
             "codex", 10080, 10.0, "2026-08-01T00:00:00Z", anchor))

    row(1, "codex", None)
    row(2, "codex", "2026-08-01T00:00:00Z")
    conn.commit()
    monkeypatch.setattr(doctor, "_CODEX_NULL_RESET_ANCHOR_MEMO", {})
    reader = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    statements: list[str] = []
    reader.set_trace_callback(statements.append)

    def scans():
        return sum("CANONICAL_RESETS_AT_UTC IS NULL" in s.upper()
                   for s in statements)

    try:
        assert doctor._count_codex_null_reset_anchors(reader) == 1
        assert doctor._count_codex_null_reset_anchors(reader) == 1
        assert scans() == 1
        served = []
        for mutate in (
            lambda: row(3, "codex", None),
            lambda: conn.execute(
                "UPDATE quota_window_snapshots "
                "SET canonical_resets_at_utc = NULL WHERE line_offset = 2"),
            lambda: conn.execute(
                "UPDATE quota_window_snapshots SET source = 'claude' "
                "WHERE line_offset = 1"),
            lambda: conn.execute(
                "DELETE FROM quota_window_snapshots WHERE line_offset = 3"),
        ):
            mutate()
            conn.commit()
            got = doctor._count_codex_null_reset_anchors(reader)
            assert got == doctor._count_codex_null_reset_anchors(
                reader, force_cold=True)
            served.append(got)
        assert served == [2, 3, 2, 1]
    finally:
        reader.close()
        conn.close()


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


@pytest.mark.parametrize("refusal", ["wal_header", "non_private"])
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
    state = ns["doctor_gather_state"](deep=True)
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


@pytest.mark.parametrize("refusal", sorted(_REFUSED_STORES))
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


@pytest.mark.parametrize("deep", [False, True])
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


def test_attribution_legs_read_through_diagnostic_sessions(
    monkeypatch, tmp_path,
):
    """#787 / #861 AD28 (N7): the `accounts.codex_window_attribution` and
    `accounts.claude_cost_attribution` gathers read cache.db through a
    diagnostic session, so a cache that session refuses (here a data
    directory not established as private) is reported as refused and never
    opened raw. Detects a plain `mode=ro` connect from Doctor's own module,
    which reads a store the diagnostic contract refuses and, beside a WAL
    store, can create its sidecars."""
    import types
    ns = load_script()
    import _cctally_core
    import _cctally_doctor as doctor
    redirect_paths(ns, monkeypatch, tmp_path)
    _cctally_core.APP_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(_cctally_core.APP_DIR, 0o700)
    _seed_real_store()
    if not _cctally_core.CACHE_DB_PATH.exists():
        ns["open_cache_db"]().close()
    pathlib.Path(_cctally_core.CACHE_LOCK_MAINTENANCE_PATH).touch()
    raw: list = []
    proxy = types.SimpleNamespace(**{
        name: getattr(sqlite3, name) for name in dir(sqlite3)
        if not name.startswith("__")})

    def connect(*args, **kwargs):
        raw.append(args[0] if args else kwargs.get("database"))
        return sqlite3.connect(*args, **kwargs)

    proxy.connect = connect
    monkeypatch.setattr(doctor, "sqlite3", proxy)
    now = _dt.datetime.now(_dt.timezone.utc)
    # Readable: both legs read the store (through a session, not raw).
    assert isinstance(doctor._gather_codex_window_attribution_state(), dict)
    assert "_refused_store" not in doctor._gather_claude_cost_attribution(now)
    assert raw == []
    os.chmod(_cctally_core.APP_DIR, 0o755)
    assert doctor._gather_codex_window_attribution_state() == {
        "refused_store": "cache.db"}
    assert doctor._gather_claude_cost_attribution(now)[
        "_refused_store"] == "cache.db"
    assert raw == []


def _record_raw_connects(monkeypatch):
    """Every `sqlite3.connect` that is not a query session's (a session's
    connection is built by `_connect_ro` with the `_QueryConnection`
    factory). Patched on the `sqlite3` module, so it sees a connect from any
    module that reaches it as `sqlite3.connect`."""
    import _cctally_store_access
    raw: list = []
    real = sqlite3.connect

    def connect(*args, **kwargs):
        if kwargs.get("factory") is not _cctally_store_access._QueryConnection:
            target = str(args[0] if args else kwargs.get("database"))
            raw.append(target.rsplit("/", 1)[-1])
        return real(*args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", connect)
    return raw


def _stage_codex_leg_stores(ns, monkeypatch, tmp_path):
    """Owner-established stats, cache and conversations stores, with one
    Codex quota observation, in a private data directory."""
    import _cctally_core
    import _cctally_doctor as doctor
    redirect_paths(ns, monkeypatch, tmp_path)
    _cctally_core.APP_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(_cctally_core.APP_DIR, 0o700)
    _seed_real_store()
    if not _cctally_core.CACHE_DB_PATH.exists():
        ns["open_cache_db"]().close()
    pathlib.Path(_cctally_core.CACHE_LOCK_MAINTENANCE_PATH).touch()
    ns["open_conversations_db"]().close()
    _cctally_core.CONVERSATIONS_LOCK_MAINTENANCE_PATH.touch()
    now = _dt.datetime.now(_dt.timezone.utc)
    ts = (now - _dt.timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    resets = (now + _dt.timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    cache = sqlite3.connect(str(_cctally_core.CACHE_DB_PATH))
    try:
        cache.execute(
            "INSERT OR IGNORE INTO codex_source_roots (source_root_key,"
            " canonical_root_path, first_seen_utc, last_seen_utc)"
            " VALUES ('root', '/codex/root', ?, ?)", (ts, ts))
        cache.execute(
            "INSERT INTO quota_window_snapshots (source, source_root_key,"
            " source_path, line_offset, captured_at_utc, observed_slot,"
            " logical_limit_key, limit_id, limit_name, window_minutes,"
            " used_percent, resets_at_utc, plan_type) VALUES"
            " ('codex', 'root', '/codex/root/a.jsonl', 1, ?, 'primary',"
            " 'limit-primary', 'native-primary', 'Primary', 300, 10.0, ?,"
            " 'pro')", (ts, resets))
        cache.commit()
    finally:
        cache.close()
    # The probe's population memo is process-wide; start it empty.
    monkeypatch.setattr(doctor, "_QUOTA_OBSERVATION_MEMO", {})


def _gather_rows(ns, deep):
    import _lib_doctor
    state = ns["doctor_gather_state"](deep=deep)
    return state, {r.id: r for c in _lib_doctor.run_checks(state).categories
                   for r in c.checks}


@pytest.mark.parametrize("deep", (True, False))
def test_doctor_gather_opens_no_raw_sqlite_connection(
    monkeypatch, tmp_path, deep,
):
    """#787 / #861 AD28: every database-reading leg of the Doctor gather
    reads through a diagnostic query session. Detects a leg that still opens
    a plain `mode=ro` connection (the Codex quota probe's dependency signal,
    the compressed-rollout census, the transcript store's guarded reader):
    such a read bypasses the diagnostic admission, so it reads a store the
    sibling checks report as unreadable and, beside a WAL store, can create
    its sidecars."""
    ns = load_script()
    _stage_codex_leg_stores(ns, monkeypatch, tmp_path)
    raw = _record_raw_connects(monkeypatch)
    _gather_rows(ns, deep)
    assert raw == [], raw


def test_codex_legs_read_nothing_from_a_refused_store(monkeypatch, tmp_path):
    """#787 / #861 AD25, AD28, O12: when the diagnostic contract refuses a
    store, the Codex quota and compressed-rollout legs read nothing from it
    and their checks say `unavailable (<store>.db could not be read)`.
    Detects the quota probe serving the observations it read before the
    refusal (its dependency signal read the refused cache raw, so the memo
    still matched) and the census reporting counts and an all-clear from a
    cache or transcript store Doctor was not allowed to read. A healthy
    store keeps its readings."""
    ns = load_script()
    import _cctally_core
    _stage_codex_leg_stores(ns, monkeypatch, tmp_path)
    state, rows = _gather_rows(ns, deep=False)
    assert state.codex_quota_windows, "the healthy store's window was not read"
    assert "could not be read" not in rows["data.codex_quota"].summary
    assert rows["data.codex_compressed_rollouts"].summary == (
        "All compressed Codex rollouts are readable and verified.")
    raw = _record_raw_connects(monkeypatch)

    os.chmod(_cctally_core.APP_DIR, 0o755)
    state, rows = _gather_rows(ns, deep=False)
    assert state.codex_quota_windows == []
    for check_id in ("data.codex_quota", "data.codex_compressed_rollouts"):
        result = rows[check_id]
        assert (result.severity, result.summary) == (
            "warn", "unavailable (cache.db could not be read)"), check_id
    os.chmod(_cctally_core.APP_DIR, 0o700)

    _cctally_core.CONVERSATIONS_LOCK_MAINTENANCE_PATH.unlink()
    state, rows = _gather_rows(ns, deep=False)
    assert state.codex_quota_windows, "a transcript refusal hid the quota"
    result = rows["data.codex_compressed_rollouts"]
    assert (result.severity, result.summary) == (
        "warn", "unavailable (conversations.db could not be read)")
    assert raw == [], raw


def test_gather_refused_conversations_rollup_is_unavailable(
    monkeypatch, tmp_path,
):
    """AD25: with conversations.db refused (its maintenance lock missing,
    which the read-only admission never creates), the conversation rollup
    check reports the store as unreadable instead of claiming "no data"."""
    ns = load_script()
    import _cctally_core
    import _lib_doctor
    redirect_paths(ns, monkeypatch, tmp_path)
    _cctally_core.APP_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(_cctally_core.APP_DIR, 0o700)
    _seed_real_store()
    _valid_cache_sqlite(_cctally_core.CACHE_DB_PATH)
    _valid_sqlite(_cctally_core.CONVERSATIONS_DB_PATH)
    _cctally_core.CONVERSATIONS_LOCK_MAINTENANCE_PATH.unlink(missing_ok=True)
    state = ns["doctor_gather_state"](deep=False)
    result = _lib_doctor._check_data_conversation_sessions_rollup(state)
    assert result.severity == "warn"
    assert result.summary == "unavailable (conversations.db could not be read)"
    assert not _cctally_core.CONVERSATIONS_LOCK_MAINTENANCE_PATH.exists()


def test_gather_deep_true_corrupt_conversations_reports_nonok(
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
    # #787 AD22: the conversations maintenance lock every owner open creates.
    _cctally_core.CONVERSATIONS_LOCK_MAINTENANCE_PATH.touch()
    _cctally_core.CONVERSATIONS_DB_PATH.write_bytes(
        b"this is not a sqlite transcript database"
    )

    state = ns["doctor_gather_state"](deep=True)

    assert state.conversations_db_quick_check is not None
    assert state.conversations_db_quick_check != "ok"


def test_gather_conversations_declines_during_recovery(monkeypatch, tmp_path):
    ns = load_script()
    import _cctally_core
    redirect_paths(ns, monkeypatch, tmp_path)
    _cctally_core.APP_DIR.mkdir(parents=True, exist_ok=True)
    # #787: an owner-established (0700) data dir, as on every install.
    os.chmod(_cctally_core.APP_DIR, 0o700)
    _valid_sqlite(_cctally_core.DB_PATH)
    _valid_cache_sqlite(_cctally_core.CACHE_DB_PATH)
    _valid_sqlite(_cctally_core.CONVERSATIONS_DB_PATH)

    maintenance = _cctally_core.CONVERSATIONS_LOCK_MAINTENANCE_PATH
    maintenance.touch()
    with maintenance.open("a+") as lock_fh:
        fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        state = ns["doctor_gather_state"](deep=True)

    assert state.conversations_db_quick_check is None
    assert state.conversations_db_page_count is None
    assert state.conversations_db_freelist_count is None
    assert state.conv_sessions_rollup_count is None
    assert state.conv_messages_distinct_sessions is None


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


def test_doctor_exit_zero_with_a_refused_pricing_write_recorded(tmp_path):
    """#705: the refusal is a WARN, never a FAIL, so doctor's exit code is
    unaffected — a refusal means the safety mechanism worked and ingestion
    continues, so the store is degraded but usable. Provisioning mirrors
    test_doctor_exit_code_zero_when_no_fail so the ONLY non-OK contribution
    under test is the refusal itself.

    Mutation: severity="fail" on the refusal branch.
    """
    import sqlite3
    sys.path.insert(0, str(REPO / "bin"))
    import _cctally_db as db  # noqa: PLC0415
    claude_dir = tmp_path / ".claude"
    claude_dir.mkdir()
    (claude_dir / ".credentials.json").write_text(json.dumps({
        "claudeAiOauth": {"accessToken": "stub-token"}
    }))
    cdir = tmp_path / ".local" / "share" / "cctally"
    cdir.mkdir(parents=True)
    # #787: an owner-established (0700) data dir, as on every install.
    os.chmod(cdir, 0o700)
    # #787 AD22: and the stats maintenance lock every owner open creates;
    # a reader treats a missing lock as an absent store.
    (cdir / "stats.db.maintenance.lock").touch()
    conn = sqlite3.connect(str(cdir / "stats.db"))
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

    # #787 AD22: the conversations maintenance lock every owner open creates.
    (cdir / "conversations.db.maintenance.lock").touch()
    conn = sqlite3.connect(str(cdir / "conversations.db"))
    try:
        db._apply_conversations_schema(conn)
        db._set_cache_meta(
            conn, "conversation_sessions_pricing_write_refused",
            json.dumps({"process_snapshot_date": "2026-08-25",
                        "store_snapshot_date": "2026-09-02",
                        "first_refused_at_utc": "2026-09-03T08:00:00Z"}))
        conn.commit()
    finally:
        conn.close()

    r = _run(
        ["doctor", "--json"],
        home=tmp_path,
        env_extra={"CCTALLY_AS_OF": "2026-05-13T12:34:56Z"},
        free_disk_bytes=_FREE_SPACE_FLOOR_BYTES,
    )
    payload = json.loads(r.stdout)
    check = next(
        c for category in payload["categories"] for c in category["checks"]
        if c["id"] == "pricing.conversation_rollup_writer"
    )
    assert check["severity"] == "warn"
    assert check["details"]["store_snapshot_date"] == "2026-09-02"
    assert payload["overall"]["counts"].get("fail", 0) == 0
    assert r.returncode == 0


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


@pytest.mark.parametrize("ending,gate_s", [
    ("success", 0.3), ("expiry", 0.3), ("exception", 0.3),
    ("success", None), ("expiry", None), ("exception", None),
    ("expiry", 0.0)])
def test_the_cache_gate_charges_only_its_own_allowance(
        scripted_store, monkeypatch, ending, gate_s):
    """#1219 T7 (failure: the wait for cache.db spends the time meant for
    stats.db again, or stats.db waits spend the gate's). Without a budget of
    its own the gate draws on the shared one."""
    store, clock, flock = scripted_store
    start = clock.now
    if ending == "success":
        flock.free_at = clock.now + 0.1
    elif ending == "exception":
        real = flock.flock

        def interrupted(fh, operation):
            if clock.now >= start + 0.1 - 1e-9:
                raise KeyboardInterrupt
            return real(fh, operation)

        monkeypatch.setattr(flock, "flock", interrupted)
    with store.bounded_diagnostic_waits(0.5, gate_s), \
            store.bounded_diagnostic_waits(9.0, 9.0):
        record = _allowance()
        budget = 0.5 if gate_s is None else gate_s
        if ending == "exception" and budget > 0.1:
            with pytest.raises(KeyboardInterrupt):
                store.diagnostic_flock(
                    object(), fcntl.LOCK_SH, 5.0, allowance="cache_gate")
        else:
            assert store.diagnostic_flock(
                object(), fcntl.LOCK_SH, 5.0, allowance="cache_gate") is (
                ending == "success" and budget > 0)
        spent = clock.now - start
        assert spent == pytest.approx(
            min(budget, budget if ending == "expiry" else 0.1), abs=1e-9)
        if budget == 0:
            assert len(flock.attempts) == 1
        if gate_s is None:
            assert record.remaining_s == pytest.approx(0.5 - spent, abs=1e-9)
            return
        assert record.remaining_s == 0.5
        assert record.cache_gate_remaining_s == pytest.approx(
            gate_s - spent, abs=1e-9)
        left = record.cache_gate_remaining_s
        monkeypatch.setattr(store, "fcntl", _ScriptedFlock(clock))
        assert store.diagnostic_flock(object(), fcntl.LOCK_SH, 5.0) is False
        assert record.remaining_s == 0.0
        assert record.cache_gate_remaining_s == left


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


def test_interrupted_inspection_reads_the_high_water_lock_free(
        monkeypatch, tmp_path):
    """T1c, store half (failure: the read-only classification creates
    `journal.lock`, blocks on it, or fails on a listing race)."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    import _cctally_core
    _cctally_core.APP_DIR.mkdir(parents=True, exist_ok=True)
    # #787: an owner-established (0700) data dir, as on every install.
    os.chmod(_cctally_core.APP_DIR, 0o700)
    _seed_real_store()
    _move_stats_into_completed_incident()
    import _cctally_journal
    import _cctally_store as store
    latest = _cctally_journal.list_segments()[-1]
    latest_path = _cctally_core.JOURNAL_DIR / latest
    expected = [latest, latest_path.stat().st_size]
    _cctally_core.JOURNAL_LOCK_PATH.unlink(missing_ok=True)

    real_getsize = os.path.getsize
    vanished = []

    def _vanishes_once(path):
        if str(path).endswith(".jsonl") and not vanished:
            vanished.append(str(path))
            raise FileNotFoundError(path)
        return real_getsize(path)

    monkeypatch.setattr(os.path, "getsize", _vanishes_once)
    evidence = store.stats_interrupted_rebuild_evidence(_cctally_core.DB_PATH)
    assert vanished, "the size read must go through the re-listing path"
    assert evidence is not None and evidence["journalHighWater"] == expected
    assert not _cctally_core.JOURNAL_LOCK_PATH.exists()

    def _always_vanishes(path):
        if str(path).endswith(".jsonl"):
            raise FileNotFoundError(path)
        return real_getsize(path)

    monkeypatch.setattr(os.path, "getsize", _always_vanishes)
    with pytest.raises(OSError):
        store.stats_interrupted_rebuild_evidence(_cctally_core.DB_PATH)
    assert not _cctally_core.JOURNAL_LOCK_PATH.exists()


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


def _fails(checks):
    return [(i, c["summary"]) for i, c in checks.items()
            if c["severity"] == "fail"]


def test_doctor_cli_reports_held_stats_maintenance_promptly(
        monkeypatch, tmp_path):
    """T2 (failure: `cctally doctor` waits ~35 s or more while stats
    maintenance holds its lock, one full 5 s wait per guarded open).
    #1053 test 1 (failure: a routine rebuild makes `cctally doctor` exit 2
    and recommend restore or purge): the held lock is a WARN, the reads it
    refused say so, and the report exits 0."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    import _cctally_core
    _cctally_core.APP_DIR.mkdir(parents=True, exist_ok=True)
    # #787: an owner-established (0700) data dir, as on every install.
    os.chmod(_cctally_core.APP_DIR, 0o700)
    _seed_real_store()
    env = _claude_present_cli_env(tmp_path)
    baseline, checks, _elapsed = _doctor_json(env)
    assert (baseline.returncode, _fails(checks)) == (0, []), (
        baseline.stderr[-2000:])
    with _held_exclusive(_cctally_core.STATS_LOCK_MAINTENANCE_PATH):
        result, checks, elapsed = _doctor_json(env)
    assert elapsed < 4.0, f"doctor took {elapsed:.2f}s under maintenance"
    assert (result.returncode, _fails(checks)) == (0, []), result.stderr
    stats_file = checks["db.stats.file"]
    assert (stats_file["severity"], stats_file["summary"],
            stats_file["remediation"]) == ("warn", *_FILE_ROWS["lock"])
    assert stats_file["details"]["maintenance_kind"] == "lock"
    assert stats_file["details"]["refusal"]["reason"] == "maintenance"
    for check_id in ("db.integrity", "data.forked_buckets",
                     "data.post_credit_milestones", "db.migrations.applied",
                     "journal.index_freshness"):
        check = checks[check_id]
        assert (check["severity"], check["summary"], check["remediation"]) \
            == ("warn", *_DEPENDENT_ROWS["lock"]), check
    _assert_freshness_unavailable(
        checks["data.latest_snapshot_age"], "stats_maintenance")
    for check_id in _STATS_CHECK_IDS:
        remediation = (checks[check_id].get("remediation") or "").lower()
        assert not any(word in remediation for word in (
            "restore", "purge", "repair", "rebuild")), (check_id, remediation)


@pytest.mark.parametrize("kind, store", _STRANDED_CASES)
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


#: #1053 §6.9: `db.cache.file` under proven cache maintenance contention.
_CACHE_MAINTENANCE_ROW = ("warn", "cache.db maintenance is in progress",
                          _MAINT_WAIT)


def _seed_cache_findings():
    """Retained cache.db evidence for two cache-derived checks, so their
    unheld results are real readings rather than empty-store defaults: one
    recent priced Claude entry and one torn-auth Codex deferral."""
    import _cctally_core
    ts = (_dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(hours=1)
          ).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    cache = sqlite3.connect(str(_cctally_core.CACHE_DB_PATH))
    try:
        cache.execute(
            "INSERT INTO session_entries (source_path, line_offset,"
            " timestamp_utc, model, input_tokens) VALUES (?,?,?,?,?)",
            ("/x/a.jsonl", 1, ts, "claude-sonnet-4-5", 100))
        cache.execute(
            "INSERT OR REPLACE INTO cache_meta (key, value) VALUES (?, ?)",
            ("codex_torn_auth_deferred", json.dumps({"files": 1, "at": ts})))
        cache.commit()
    finally:
        cache.close()


def test_doctor_cli_reports_held_cache_maintenance_as_a_warning(
        monkeypatch, tmp_path):
    """#1053 §8 test 11, process half (failure: an eager cache migration or
    cache repair makes `cctally doctor` FAIL `db.cache.file` with rebuild
    advice and exit 2, or a check whose cache.db read the hold skipped
    reports a count or an OK about data Doctor never read). #1219 T6
    (failure: the wait for cache.db spends the time meant for stats.db, so
    every stats.db check reads as unavailable)."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    import _cctally_core
    _cctally_core.APP_DIR.mkdir(parents=True, exist_ok=True)
    # #787: an owner-established (0700) data dir, as on every install.
    os.chmod(_cctally_core.APP_DIR, 0o700)
    _seed_real_store()
    if not _cctally_core.CACHE_DB_PATH.exists():
        ns["open_cache_db"]().close()
    _seed_cache_findings()
    env = _claude_present_cli_env(tmp_path)
    baseline, checks, _elapsed = _doctor_json(env)
    assert (baseline.returncode, _fails(checks)) == (0, []), (
        baseline.stderr[-2000:])
    assert checks["db.cache.file"]["severity"] == "ok", checks["db.cache.file"]
    # Unheld, the seeded evidence is read: a real count and a real finding.
    synced = checks["data.cache_sync_state"]
    assert synced["severity"] == "ok" and synced["details"]["entries"] > 0, (
        synced)
    torn = checks["accounts.codex_identity"]
    assert torn["severity"] == "warn" and torn["details"]["files"] > 0, torn
    stats_only = _stats_only_results(checks)
    with _held_exclusive(_cctally_core.CACHE_LOCK_MAINTENANCE_PATH):
        result, checks, elapsed = _doctor_json(env)
    assert elapsed < 4.0, f"doctor took {elapsed:.2f}s under cache maintenance"
    assert (result.returncode, _fails(checks)) == (0, []), result.stderr
    cache_file = checks["db.cache.file"]
    assert (cache_file["severity"], cache_file["summary"],
            cache_file["remediation"]) == _CACHE_MAINTENANCE_ROW, cache_file
    assert cache_file["details"]["maintenance"] is True
    assert cache_file["details"]["maintenance_kind"] == "lock"
    for check_id in _CACHE_CHECK_IDS:
        check = checks[check_id]
        assert (check["severity"], check["summary"],
                check.get("remediation")) == (
            "warn", *_CACHE_DEPENDENT_ROW), check
        assert check["details"]["refused_store"] == "cache.db", check
        assert check["details"]["maintenance_kind"] == "lock", check
    # Checks that also read stats.db say that only cache.db is unavailable.
    for check_id in _STATS_AND_CACHE_CHECK_IDS + ("db.integrity",):
        check = checks[check_id]
        assert (check["severity"], check["summary"],
                check.get("remediation")) == (
            "warn", *_CACHE_DEPENDENT_ROW), check
    assert _stats_only_results(checks) == stats_only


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


class _ReleaseOnFirstRefusal:
    """`fcntl` stand-in for `_cctally_store`: the first non-blocking attempt
    on the stats maintenance lock that the holder refuses releases the holder
    and records the gather's allowance, so the next poll of the same
    `diagnostic_flock` call succeeds. Deterministic: the release is tied to
    an observed refusal, not to a timer."""

    def __init__(self, holder, lock_path):
        self._holder = holder
        self._lock_ino = os.stat(lock_path).st_ino
        self.allowance = None
        self.refusals = 0

    def __getattr__(self, name):
        return getattr(fcntl, name)

    def flock(self, fh, operation):
        try:
            return fcntl.flock(fh, operation)
        except BlockingIOError:
            fd = fh if isinstance(fh, int) else fh.fileno()
            if (self.refusals == 0
                    and os.fstat(fd).st_ino == self._lock_ino):
                self.refusals += 1
                self.allowance = _allowance()
                fcntl.flock(self._holder, fcntl.LOCK_UN)
            raise


def test_gather_maintenance_released_within_the_allowance_opens_normally(
        monkeypatch, tmp_path):
    """T3a (failure: the scope breaks a read that the holder releases in
    time — a handshake-scale hold must still open stats normally)."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    import _cctally_core
    _cctally_core.APP_DIR.mkdir(parents=True, exist_ok=True)
    # #787: an owner-established (0700) data dir, as on every install.
    os.chmod(_cctally_core.APP_DIR, 0o700)
    _seed_real_store()
    import _cctally_store as store
    lock_path = _cctally_core.STATS_LOCK_MAINTENANCE_PATH
    with _held_exclusive(lock_path) as holder:
        hook = _ReleaseOnFirstRefusal(holder, lock_path)
        monkeypatch.setattr(store, "fcntl", hook)
        # #787: Doctor's stats reads admit through diagnostic sessions.
        import _cctally_store_access as access
        monkeypatch.setattr(access, "fcntl", hook)
        state = ns["doctor_gather_state"](deep=False)
    assert hook.refusals == 1, "the gather never contended with the holder"
    assert hook.allowance is not None, "the refusal ran outside the scope"
    assert hook.allowance.remaining_s < 0.5, hook.allowance
    import _lib_doctor
    report = _lib_doctor.run_checks(state)
    assert _check(report, "db.stats.file").severity == "ok"
    assert state.latest_snapshot_at is not None
    assert state.latest_reading_at is not None
    assert state.freshness_unavailable_reason is None


_CACHE_REBUILD = "Run `cctally cache-sync --rebuild`"
_CACHE_UNOPENABLE = ("fail",
                     "could not open: cache maintenance excludes read probes",
                     _CACHE_REBUILD)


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
    # §8 test 11: the marker and pending branches precede the shared helper,
    # even while the lock is held, and keep today's rows.
    ("live_repair_marker", ("warn", "repair in progress",
                            "Wait for the active cache repair to finish.")),
    ("dead_repair_marker", ("warn", "stale repair owner", _CACHE_REBUILD)),
    ("pending_quarantine", ("warn", "stale repair owner", _CACHE_REBUILD)),
    # Not proven contention: today's FAIL.
    ("signal_only_expiry", _CACHE_UNOPENABLE),
    ("missing_lock_file", _CACHE_UNOPENABLE),
    # A lock file Doctor cannot open is unconfirmed too, never a crash.
    ("unopenable_lock_file", _CACHE_UNOPENABLE),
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
    (True, "stats_maintenance"),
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
    ("pending_quarantine", "pending_quarantine", False),
    ("repair_marker", "stranded_marker", False),
    ("live_repair_marker", "live_repair", False),
    ("lock_held", "lock", True),
    # Failure: a marker that disappears while Doctor validates it is read
    # as stranded (or a fresh install) instead of a changed state.
    pytest.param("vanishing_repair_marker", "transient", False,
                 id="marker-vanishes-during-validation-is-transient"),
    # Failure: the marker check runs before the lock probe, so a held
    # lock beside a stranded marker reads as a fresh install.
    pytest.param("lock_held_beside_dead_marker", "lock", True,
                 id="lock-probe-precedes-the-marker-check"),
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

_AD25_SUMMARY = "unavailable (stats.db could not be read)"
#: The checks whose placement reaches the dependency call when their own
#: read is refused, with the read that supplies each (spec §6.3, §6.4).
_LATER_READ_CHECKS = (
    ("data.forked_buckets", "freshness"),
    ("data.post_credit_milestones", "freshness"),
    ("accounting.outcome_quarantine", "outcome_quarantine"),
    ("accounts.registry", "accounts"),
    ("accounts.freshness", "accounts"),
    ("accounts.attribution", "accounts"),
    ("journal.index_freshness", "journal_cursor"),
    ("journal.quota_projection", "quota_projection"),
    # Shallow only: the deep gather computes these from its own journal scan.
    ("journal.protocol", "journal_protocol"),
    ("journal.legacy_writer", "legacy_writer"),
)
_DEEP_COMPUTED = {"journal.protocol", "journal.legacy_writer"}
_LATER_READS = ("freshness", "legacy_writer", "outcome_quarantine",
                "accounts", "antigravity_quota", "journal_protocol",
                "journal_cursor", "quota_projection")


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


@contextlib.contextmanager
def _swapped(module, name, value):
    real = getattr(module, name)
    setattr(module, name, value)
    try:
        yield
    finally:
        setattr(module, name, real)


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


def test_gather_reports_a_running_repair_as_maintenance(
        monkeypatch, tmp_path):
    """#1053 test 5, report level (failure: a running repair reads as
    damage). A leftover marker is T1's
    (`test_doctor_cli_names_the_command_for_stranded_stats_evidence`); the
    remaining evidence shapes are classified by
    `test_classifier_confirms_only_verified_stats_recovery_evidence`."""
    ns = load_script()
    core = _maintenance_store(ns, monkeypatch, tmp_path)
    import _cctally_store
    _write_repair_owner(_cctally_store._stats_repair_marker(core.DB_PATH),
                        "live")
    state = ns["doctor_gather_state"](deep=False)
    import _lib_doctor
    rows = _report_rows(_lib_doctor.run_checks(state))
    stats_file = rows["db.stats.file"]
    assert (stats_file.severity, stats_file.summary, stats_file.remediation) \
        == ("warn", *_FILE_ROWS["live_repair"]), stats_file
    assert stats_file.details["maintenance_kind"] == "live_repair"
    assert stats_file.details["refusal"]["reason"] == "maintenance"
    assert state.freshness_unavailable_reason == "stats_maintenance"
    _assert_freshness_unavailable(
        _lib_doctor._check_data_latest_snapshot_age(state),
        "stats_maintenance", "live_repair")
    assert all(rows[i].severity != "fail" for i in _STATS_CHECK_IDS), [
        (i, rows[i].summary) for i in _STATS_CHECK_IDS
        if rows[i].severity == "fail"]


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


@pytest.mark.parametrize("control", ["marker", "record"])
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
    ("live_directory_marker", "live_repair"),
    ("dead_marker", "stranded_marker"),
    ("dead_directory_marker", "stranded_marker"),
    ("malformed_marker", "stranded_marker"),
    ("undecodable_marker", "stranded_marker"),
    ("directory_marker_without_owner", "stranded_marker"),
    ("dead_marker_lstat_error", "stranded_marker"),
    ("unreadable_marker", "unverifiable_marker"),
    ("vanishing_marker", "transient"),
    ("replaced_marker", "transient"),
    ("valid_pending", "pending_quarantine"),
    ("invalid_pending", "stranded_pending_invalid"),
    ("undecodable_pending", "stranded_pending_invalid"),
    ("unresumable_pending", "stranded_pending_unresumable"),
    ("unreadable_pending", "unverifiable_pending"),
    ("vanishing_pending", "transient"),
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


def _hold_from(stack, core):
    return lambda: stack.enter_context(
        _held_exclusive(core.STATS_LOCK_MAINTENANCE_PATH))


@contextlib.contextmanager
def _live_repair_marker(core):
    """A live repair marker (this process owns it): a maintenance refusal
    that, unlike a held lock, does not spend the gather's admission budget,
    so the reads after its removal can complete."""
    import _cctally_store
    marker = _cctally_store._stats_repair_marker(core.DB_PATH)
    _write_repair_owner(marker, "live")
    try:
        yield
    finally:
        marker.unlink()


@pytest.mark.parametrize("deep", [False, True])
def test_gather_records_every_stats_read_outcome(monkeypatch, tmp_path, deep):
    """#1053 test 8(c) (failure: a stats read that records nothing falls
    back to the file status, so maintenance that began after a successful
    file status is missed and a count or lifecycle claim is made about data
    never read). The hold is taken after the file status; every later
    attempted read records its own maintenance, and every check it supplies
    reports it where its placement reaches the dependency call, while the
    migration checks keep the data the file status read."""
    ns = load_script()
    core = _maintenance_store(ns, monkeypatch, tmp_path)
    with contextlib.ExitStack() as stack:
        _phase_hooks(monkeypatch,
                     leave={"doctor.db_status": _hold_from(stack, core)})
        state = ns["doctor_gather_state"](deep=deep)
    expected = {"file_status": "ok",
                **{op: ("maintenance", "lock") for op in _LATER_READS}}
    if deep:
        expected["integrity"] = ("maintenance", "lock")
    assert state.stats_db_status["_reads"] == expected
    import _lib_doctor
    rows = _report_rows(_lib_doctor.run_checks(state))
    for check_id, _read in _LATER_READ_CHECKS:
        if deep and check_id in _DEEP_COMPUTED:
            assert rows[check_id].summary != _DEPENDENT_ROWS["lock"][0]
            continue
        assert (rows[check_id].severity, rows[check_id].summary,
                rows[check_id].remediation) == (
            "warn", *_DEPENDENT_ROWS["lock"]), check_id
        assert rows[check_id].details == {
            "refused_store": "stats.db", "maintenance_kind": "lock"}
    _assert_freshness_unavailable(
        _lib_doctor._check_data_latest_snapshot_age(state),
        "stats_maintenance")
    assert rows["db.stats.file"].severity == "ok"
    assert rows["db.migrations.applied"].severity == "ok"
    assert "/" in rows["db.migrations.applied"].summary
    if deep:
        assert (rows["db.integrity"].severity, rows["db.integrity"].summary) \
            == ("warn", _DEPENDENT_ROWS["lock"][0])


def test_gather_late_refusal_of_one_read_decides_only_its_checks(
        monkeypatch, tmp_path):
    """#1053 test 8(c′) (failure: maintenance seen by one read decides the
    checks of reads that completed)."""
    ns = load_script()
    core = _maintenance_store(ns, monkeypatch, tmp_path)
    with contextlib.ExitStack() as stack:
        _phase_hooks(monkeypatch,
                     enter={"doctor.meta_accounts": _hold_from(stack, core)},
                     leave={"doctor.meta_accounts": stack.close})
        state = ns["doctor_gather_state"](deep=False)
    expected = {"file_status": "ok", **{op: "ok" for op in _LATER_READS}}
    expected["accounts"] = ("maintenance", "lock")
    assert state.stats_db_status["_reads"] == expected
    import _lib_doctor
    rows = _report_rows(_lib_doctor.run_checks(state))
    maintenance = {i for i in _STATS_CHECK_IDS
                   if rows[i].summary == _DEPENDENT_ROWS["lock"][0]}
    assert maintenance == {"accounts.registry", "accounts.freshness",
                           "accounts.attribution"}


def test_gather_maintenance_at_the_file_status_keeps_later_reads(
        monkeypatch, tmp_path):
    """#1053 test 8(a)/(b) (failure: maintenance seen by the file status
    hides what later reads actually read, or a later ordinary refusal
    becomes a FAIL). (b): every later read completes, so its checks report
    real data. (a): every later read is refused `unavailable` (the header
    probe fails, cold), so they show today's AD25 row, never a FAIL. In (b)
    the maintenance is a live repair marker present only during the file
    status: a held lock would spend the gather's admission budget, leaving
    no later read able to complete."""
    ns = load_script()
    core = _maintenance_store(ns, monkeypatch, tmp_path)
    import _lib_doctor
    with contextlib.ExitStack() as stack:
        _phase_hooks(monkeypatch,
                     enter={"doctor.db_status": lambda: stack.enter_context(
                         _live_repair_marker(core))},
                     leave={"doctor.db_status": stack.close})
        state = ns["doctor_gather_state"](deep=False)
    reads = state.stats_db_status["_reads"]
    assert reads == {"file_status": ("maintenance", "live_repair"),
                     **{op: "ok" for op in _LATER_READS}}
    rows = _report_rows(_lib_doctor.run_checks(state))
    assert (rows["db.stats.file"].severity, rows["db.stats.file"].summary) \
        == ("warn", _FILE_ROWS["live_repair"][0])
    assert rows["data.forked_buckets"].summary == "none"
    assert rows["accounts.registry"].severity == "ok"
    assert state.freshness_unavailable_reason is None

    import _cctally_store_access as access
    with contextlib.ExitStack() as stack:
        _phase_hooks(monkeypatch, enter={
            "doctor.db_status": _hold_from(stack, core),
            "doctor.stats_freshness": lambda: (
                stack.close(),
                stack.enter_context(_swapped(
                    access, "_stats_header_kind", lambda _path: None)))})
        state = ns["doctor_gather_state"](deep=False)
    reads = state.stats_db_status["_reads"]
    assert reads["file_status"] == ("maintenance", "lock")
    assert reads["freshness"] == "refused"
    rows = _report_rows(_lib_doctor.run_checks(state))
    assert (rows["data.forked_buckets"].severity,
            rows["data.forked_buckets"].summary) == ("warn", _AD25_SUMMARY)
    assert all(rows[i].severity != "fail" for i in _STATS_CHECK_IDS), [
        (i, rows[i].summary) for i in _STATS_CHECK_IDS
        if rows[i].severity == "fail"]


def test_gather_late_absence_during_publication_is_maintenance(
        monkeypatch, tmp_path):
    """#1053 test 8(d) (failure: a rebuild's publication window, which
    leaves stats.db absent under the held lock after a successful file
    status, FAILs the freshness-supplied checks)."""
    ns = load_script()
    core = _maintenance_store(ns, monkeypatch, tmp_path)
    aside = core.DB_PATH.with_name("stats.db.aside")

    with contextlib.ExitStack() as stack:
        def _publish_window():
            core.DB_PATH.replace(aside)
            _hold_from(stack, core)()

        _phase_hooks(monkeypatch, leave={"doctor.db_status": _publish_window})
        state = ns["doctor_gather_state"](deep=False)
    reads = state.stats_db_status["_reads"]
    assert reads["file_status"] == "ok"
    assert reads["freshness"] == ("maintenance", "lock")
    import _lib_doctor
    rows = _report_rows(_lib_doctor.run_checks(state))
    for check_id in ("data.forked_buckets", "data.post_credit_milestones"):
        assert rows[check_id].summary == _DEPENDENT_ROWS["lock"][0], check_id
    assert state.freshness_unavailable_reason == "stats_maintenance"
    assert rows["db.migrations.applied"].severity == "ok"
    assert all(rows[i].severity != "fail" for i in _STATS_CHECK_IDS), [
        (i, rows[i].summary) for i in _STATS_CHECK_IDS
        if rows[i].severity == "fail"]


def test_gather_own_integrity_maintenance_beside_an_ordinary_refusal(
        monkeypatch, tmp_path):
    """#1053 test 8(e)/(f)/(g) (failure: confirmed maintenance at the
    integrity read becomes a corruption FAIL, or an ordinary file-status
    refusal stops being store-wide; a corrupt later read is downgraded; or
    a stats.db that vanished after the integrity read's absence check is
    recorded as checked, hiding the maintenance that removed it). (e): the
    file status refused ordinarily and the integrity read confirmed
    maintenance. (f): a later read typed `corrupt` keeps today's FAIL.
    (g): the file vanishes between the absence check and the open."""
    ns = load_script()
    core = _maintenance_store(ns, monkeypatch, tmp_path)
    import _cctally_store_access as access
    import _lib_doctor
    with contextlib.ExitStack() as stack:
        _phase_hooks(monkeypatch, enter={
            "doctor.db_status": lambda: stack.enter_context(_swapped(
                access, "_stats_header_kind", lambda _path: None)),
            "doctor.integrity": _hold_from(stack, core)},
            leave={"doctor.db_status": stack.close,
                   "doctor.integrity": stack.close})
        state = ns["doctor_gather_state"](deep=True)
    reads = state.stats_db_status["_reads"]
    assert reads["file_status"] == "refused"
    assert reads["integrity"] == ("maintenance", "lock")
    rows = _report_rows(_lib_doctor.run_checks(state))
    assert (rows["db.integrity"].severity, rows["db.integrity"].summary,
            rows["db.integrity"].remediation) == (
        "warn", *_DEPENDENT_ROWS["lock"])
    for check_id in ("db.migrations.applied", "data.post_credit_milestones",
                     "journal.index_freshness", "accounts.registry"):
        assert (rows[check_id].severity, rows[check_id].summary) == (
            "warn", _AD25_SUMMARY), check_id

    with contextlib.ExitStack() as stack:
        _phase_hooks(monkeypatch, enter={
            "doctor.stats_freshness": lambda: stack.enter_context(_swapped(
                access, "_stats_header_kind", lambda _path: "invalid"))},
            leave={"doctor.stats_freshness": stack.close})
        state = ns["doctor_gather_state"](deep=False)
    assert state.stats_db_status["_reads"]["freshness"] == "error"
    assert state.freshness_unavailable_reason == "stats_unreadable"
    forked = _lib_doctor._check_data_forked_buckets(state)
    assert (forked.severity, forked.summary) == ("fail", "state unavailable")

    # (g): the absence check still sees stats.db (a stale `exists`), then
    # the file is gone under a held maintenance lock before the open.
    stale = {"pending": True}
    live_db = core.DB_PATH

    class _StaleOnce(type(live_db)):
        def exists(self, *args, **kwargs):
            if stale["pending"] and str(self) == str(live_db):
                stale["pending"] = False
                return True
            return super().exists(*args, **kwargs)

    def _vanish_under_hold():
        _hold_from(stack, core)()
        live_db.unlink()
        stack.enter_context(_swapped(core, "DB_PATH", _StaleOnce(live_db)))

    with contextlib.ExitStack() as stack:
        _phase_hooks(monkeypatch, enter={"doctor.integrity": _vanish_under_hold},
                     leave={"doctor.integrity": stack.close})
        state = ns["doctor_gather_state"](deep=True)
    assert not stale["pending"], "premise: the absence check saw the file"
    assert state.stats_db_status["_reads"]["integrity"] == (
        "maintenance", "lock")
    integrity = _lib_doctor._check_db_integrity(state)
    assert (integrity.severity, integrity.summary) == (
        "warn", _DEPENDENT_ROWS["lock"][0])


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


def _index_rows(*captured):
    conn = _sys.modules["cctally"].open_db()
    try:
        for n, value in enumerate(captured):
            conn.execute(
                "INSERT INTO claude_weekly_observation_index "
                "(observation_id, account_key, captured_at_utc) "
                "VALUES (?, 'unattributed', ?)", (f"obs-1005-{n}", value))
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
    # T7.2: mixed precision ('.' sorts before 'Z').
    (("2026-09-10T12:00:07Z", "2026-09-10T12:00:07.700Z"),
     _T7_NOW, "2026-09-10T12:00:07.700Z"),
    # T7.3: a future row cannot hide the older valid one.
    (("2026-09-10T13:01:00Z", "2026-09-10T12:30:00Z"),
     _T7_NOW, "2026-09-10T12:30:00Z"),
    # T7.4b: twenty rows in one millisecond; the latest is inserted last, so
    # it is not among the first 16 rows any tie-order sort would return.
    (tuple(f"2026-09-10T12:50:00.1230{n:02d}Z" for n in range(20)),
     _T7_NOW, "2026-09-10T12:50:00.123019Z"),
    # T7.4b: twenty rows in now's millisecond but after now, and one valid
    # row from the previous millisecond.
    (("2026-09-10T12:59:59.999000Z",)
     + tuple(f"2026-09-10T13:00:00.0004{n:02d}Z" for n in range(1, 21)),
     _dt.datetime(2026, 9, 10, 13, 0, 0, 400, tzinfo=_dt.timezone.utc),
     "2026-09-10T12:59:59.999000Z"),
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


def test_freshness_gather_excludes_an_index_row_after_now(
        monkeypatch, tmp_path):
    """T7.4 (failure: a reading captured after the gather's instant freshens
    the check)."""
    ns = load_script()
    _current_store(ns, monkeypatch, tmp_path)
    _index_rows("2026-09-10T13:00:00.000500Z", "2026-09-10T12:58:00.000000Z")
    state = ns["doctor_gather_state"](now_utc=_T7_NOW)
    assert state.latest_reading_at == _utc("2026-09-10T12:58:00Z")
    assert state.latest_snapshot_at is None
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


def test_freshness_gather_missing_current_epoch_index_is_unreadable(
        monkeypatch, tmp_path):
    """T7.5 (failure: a current store missing its required index table reads
    as "no readings" and so as silence)."""
    ns = load_script()
    _current_store(ns, monkeypatch, tmp_path)
    _snapshot_rows("2026-09-10T12:59:00Z")
    conn = _sys.modules["cctally"].open_db()
    try:
        conn.execute("ALTER TABLE claude_weekly_observation_index "
                     "RENAME TO claude_weekly_observation_index_1005")
        conn.commit()
    finally:
        conn.close()
    state = ns["doctor_gather_state"](now_utc=_T7_NOW)
    assert state.latest_snapshot_at == _utc("2026-09-10T12:59:00Z")
    assert state.latest_reading_at is None
    assert state.freshness_unavailable_reason == "stats_unreadable"


def test_freshness_gather_pre_index_store_falls_back_to_snapshots(
        monkeypatch, tmp_path):
    """T7.6 (failure: a legacy store without the epoch-1022 index reads as
    unavailable)."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    import _cctally_core
    _cctally_core.APP_DIR.mkdir(parents=True, exist_ok=True)
    # #787: an owner-established (0700) data dir, as on every install.
    os.chmod(_cctally_core.APP_DIR, 0o700)
    # #787 AD22: the maintenance lock every owner open creates.
    _cctally_core.STATS_LOCK_MAINTENANCE_PATH.touch()
    conn = sqlite3.connect(str(_cctally_core.DB_PATH))
    conn.execute("CREATE TABLE weekly_usage_snapshots "
                 "(id INTEGER PRIMARY KEY, captured_at_utc TEXT NOT NULL)")
    conn.execute("INSERT INTO weekly_usage_snapshots (captured_at_utc) "
                 "VALUES ('2026-09-10T12:59:00Z')")
    conn.execute("PRAGMA user_version = 13")
    conn.commit()
    conn.close()
    state = ns["doctor_gather_state"](now_utc=_T7_NOW)
    assert state.latest_snapshot_at == _utc("2026-09-10T12:59:00Z")
    assert state.latest_reading_at is None
    assert state.freshness_unavailable_reason is None
    # #1053 §6.3: the fork-count and credited-week queries this legacy table
    # set fails are tolerated and never decide the freshness outcome.
    assert state.stats_db_status["_reads"]["freshness"] == "ok"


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


def test_freshness_gather_reads_a_naive_capture_as_utc_like_sqlite(
        monkeypatch, tmp_path):
    """T7.8 (failure: on a non-UTC host a capture spelled without an offset
    is grouped by SQLite's `julianday()` as UTC but parsed by Python as host
    time, so the selection reports a moment SQLite never chose — here three
    hours older under Asia/Jerusalem)."""
    ns = load_script()
    _current_store(ns, monkeypatch, tmp_path)
    _snapshot_rows("2026-09-10T12:59:00", "2026-09-10T11:00:00Z")
    with monkeypatch.context() as tz:
        tz.setenv("TZ", "Asia/Jerusalem")
        _time.tzset()
        try:
            assert _dt.datetime(2026, 9, 10, 12).astimezone().utcoffset() == (
                _dt.timedelta(hours=3)), "the host zone must not be UTC"
            state = ns["doctor_gather_state"](now_utc=_T7_NOW)
        finally:
            tz.undo()
            _time.tzset()
    assert state.latest_snapshot_at == _utc("2026-09-10T12:59:00Z")
    assert state.freshness_unavailable_reason is None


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

def _deep_state_snapshot(state):
    import copy
    return copy.deepcopy({
        "boundary": dict(vars(state.pass_boundary)),
        "evidence": state.protocol_evidence,
        "owners": state.protocol_evidence_owners,
        "candidates": state.cutover_candidates,
    })


_DEEP_NEGATIVE_RECORDS = [
    {"v": 1, "t": "obs", "id": "o:abc", "provider": "claude",
     "payload": {"weekly_percent": 1.0}},
    {"t": "zzz"},
    {"t": "zzz", "payload": ["not", "a", "dict"]},
    {"t": "zzz", "id": ["unhashable"]},
    {"t": "zzz", "id": 7},
]


@pytest.mark.parametrize("record", _DEEP_NEGATIVE_RECORDS,
                         ids=["obs", "unknown-type", "non-dict-payload",
                              "unhashable-id", "non-string-id"])
def test_deep_scan_step_changes_nothing_for_a_record_that_does_not_matter(
        record):
    """Detects predicate drift from the loop: the indexed path replaces
    every predicate-negative record with one placeholder, which is exact
    only if the real step leaves boundary, evidence and cutover state alone
    for it and appends nothing but a None slot and a None coordinate."""
    import copy
    load_script()
    import _cctally_doctor as doctor
    state = doctor._DeepScanState()
    before = _deep_state_snapshot(state)
    original = copy.deepcopy(record)
    assert doctor._deep_scan_matters(record) is False
    doctor._deep_scan_step(record, "observations-2026-01.jsonl", 40,
                           ("observations-2026-01.jsonl", 40), state)
    assert state.decoded_records == [None]
    assert state.deep_coordinates == [None]
    assert _deep_state_snapshot(state) == before
    assert record == original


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


@pytest.mark.parametrize("module, name", [
    ("_lib_journal_router", "RETAINED_RECORD_TYPES"),
    ("_cctally_journal", "CUTOVER_OP_ID"),
    ("_lib_account_protocol", "CUTOVER_OP_ID"),
    ("_lib_account_protocol", "REVISION_OP_ID"),
    ("_lib_account_protocol", "REVISION3_OP_ID"),
    ("_lib_journal", "PROTOCOL_RESOLUTION_KINDS"),
    ("_lib_account_protocol", "WRITER_GENERATION_KEY"),
    ("_lib_account_protocol", "PROTOCOL_GENERATION"),
    ("_lib_account_protocol", "REVISION_KEY"),
    ("_lib_account_protocol", "PROTOCOL_REVISION"),
    ("_lib_account_protocol", "SUCCESSOR_REVISION_KEY"),
    ("_lib_account_protocol", "SUCCESSOR_REVISION"),
    ("_lib_account_protocol", "_ADMIN_RECORD_TYPES"),
    ("_lib_account_protocol", "_CLAUDE_OP_KINDS"),
    ("_lib_account_protocol", "_CODEX_OP_KINDS"),
    ("_lib_account_protocol", "_ADMIN_OP_KINDS"),
    ("_lib_account_protocol", "_PROTOCOL_OP_KINDS"),
    ("_lib_account_protocol", "_CLAUDE_EVT_KINDS"),
    ("_lib_account_protocol", "_QUOTA_EVT_KINDS"),
    ("_cctally_core", "STATS_INDEX_EPOCH"),
])
def test_deep_scan_index_version_moves_with_each_descriptor(
        monkeypatch, module, name):
    """Detects a checkpoint that survives a change to a constant the scan
    or the admission predicate reads, which would reuse hits or excluded
    families computed under the old meaning."""
    import importlib
    load_script()
    import _cctally_doctor as doctor
    import _lib_doctor_scan_index as dsi
    before = dsi.index_version(doctor._deep_scan_index_descriptors())
    target = importlib.import_module(module)
    value = getattr(target, name)
    if isinstance(value, (set, frozenset)):
        changed = frozenset(value | {"zz-changed"})
    elif isinstance(value, int):
        changed = value + 1
    else:
        changed = value + "-changed"
    monkeypatch.setattr(target, name, changed)
    if name.endswith("OP_ID"):
        monkeypatch.setattr(doctor, "_DEEP_SCAN_SPECIAL_IDS", None)
    assert dsi.index_version(doctor._deep_scan_index_descriptors()) != before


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
    "in-place-byte-change", "truncation-below-covered", "foreign-version",
    "bad-checksum", "invalid-entry", "non-matching-hit"])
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


def test_deep_scan_index_publication_failure_changes_nothing(
        monkeypatch, tmp_path, capsys):
    """T5 (#1054): detects a checkpoint write failure that changes doctor's
    output or exit status, or leaves a temporary file in the journal."""
    import argparse
    ns = load_script()
    jdir, _seg_a = _t4_journal(ns, monkeypatch, tmp_path)
    import _cctally_doctor
    real_replace = os.replace

    def refusing_replace(src, dst, *args, **kwargs):
        if os.fspath(dst).endswith(".doctor-scan-index"):
            raise OSError(28, "injected: no space left on device")
        return real_replace(src, dst, *args, **kwargs)

    def run():
        rc = _cctally_doctor.cmd_doctor(argparse.Namespace(
            json=True, quiet=False, verbose=False, deep=True, fix=False))
        out = json.loads(capsys.readouterr().out)
        journal = [c for c in out["categories"] if c["id"] == "journal"]
        return rc, journal

    capsys.readouterr()
    with monkeypatch.context() as m:
        m.setattr(os, "replace", refusing_replace)
        failed = run()
    assert sorted(p.name for p in jdir.iterdir()) == [
        "observations-2026-01.jsonl", "observations-2026-02.jsonl"]
    published = run()
    assert (jdir / ".doctor-scan-index").exists()
    assert failed == published


def test_deep_scan_index_is_untouched_by_a_shallow_gather(
        monkeypatch, tmp_path):
    """T6 (#1054): detects the dashboard/TUI gather paying for or mutating
    the deep scan's checkpoint, and an orphaned multi-MB temporary file — a
    doctor killed between `mkstemp` and `os.replace` — leaking disk forever:
    the next deep publication removes its own stale temporaries and nothing
    else, and a shallow gather removes nothing."""
    import builtins
    import tempfile
    ns = load_script()
    jdir, _seg_a = _t4_journal(ns, monkeypatch, tmp_path)
    touched = []
    real_open, real_mkstemp, real_replace = (
        builtins.open, tempfile.mkstemp, os.replace)

    def spy(name, real):
        def wrapper(*args, **kwargs):
            text = " ".join(str(a) for a in args) + " ".join(
                str(v) for v in kwargs.values())
            if ".doctor-scan-index" in text:
                touched.append(name)
            return real(*args, **kwargs)
        return wrapper

    monkeypatch.setattr(builtins, "open", spy("open", real_open))
    monkeypatch.setattr(tempfile, "mkstemp", spy("mkstemp", real_mkstemp))
    monkeypatch.setattr(os, "replace", spy("replace", real_replace))
    ns["doctor_gather_state"](deep=True)
    assert "replace" in touched and "mkstemp" in touched
    index = jdir / ".doctor-scan-index"
    content = (index.read_bytes(), index.stat().st_mtime_ns)
    touched.clear()
    ns["doctor_gather_state"](deep=False)
    assert touched == []
    assert (index.read_bytes(), index.stat().st_mtime_ns) == content
    monkeypatch.setattr(builtins, "open", real_open)
    monkeypatch.setattr(tempfile, "mkstemp", real_mkstemp)
    monkeypatch.setattr(os, "replace", real_replace)

    import time
    stale_at = time.time() - 7200
    stale = jdir / ".doctor-scan-index.k3j9x2qa.tmp"
    fresh = jdir / ".doctor-scan-index.p0w8n4zt.tmp"
    neighbours = [jdir / ".doctor-scan-index.tmp.keep", jdir / "x.tmp",
                  jdir / ".doctor-scan-index.tmp"]
    for path in [stale, fresh, *neighbours]:
        path.write_bytes(b"orphan")
    for path in [stale, *neighbours]:
        os.utime(path, (stale_at, stale_at))
    stale_link = jdir / ".doctor-scan-index.l1nk0000.tmp"
    os.symlink(jdir / "x.tmp", stale_link)
    os.utime(stale_link, (stale_at, stale_at), follow_symlinks=False)
    kept = [fresh, *neighbours, stale_link]
    ns["doctor_gather_state"](deep=False)
    assert stale.exists() and all(os.path.lexists(p) for p in kept)
    ns["doctor_gather_state"](deep=True)
    assert not stale.exists()
    assert all(os.path.lexists(p) for p in kept)
    assert index.exists()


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


def test_doctor_gather_uses_diagnostic_sessions(monkeypatch, tmp_path):
    """Doctor's plain read-write cache connects could create a store, run a
    checkpoint or drop sidecars from a diagnostic. The gather's cache reads
    now run in diagnostic sessions: no STARTUP or MAINTENANCE capability is
    exercised during the gather, and the cache legs still read their data."""
    ns = load_script()
    core = _owner_stores(ns, monkeypatch, tmp_path)
    events = []
    core.CAPABILITY_OBSERVERS.append(events.append)
    sessions = []
    access = _sys.modules.get("_cctally_store_access") or __import__(
        "_cctally_store_access")
    real = access.QueryService.session

    def spy(primary, **kw):
        sessions.append((primary, kw.get("policy")))
        return real(primary, **kw)

    monkeypatch.setattr(access.QueryService, "session", staticmethod(spy))
    try:
        with core.establish_authority("process"):
            state = ns["doctor_gather_state"](deep=True)
    finally:
        core.CAPABILITY_OBSERVERS.remove(events.append)
    assert not [e for e in events
                if e.capability in ("MAINTENANCE", "STARTUP")], events
    assert ("cache", "diagnostic") in sessions
    assert state.cache_entries_count == 0
    assert state.cache_db_quick_check == "ok"


def _legacy_cache_reads(monkeypatch, ns):
    """Today's doctor cache connector: a plain read-write connect."""
    import _cctally_core
    doctor = _sys.modules["_cctally_doctor"]

    class _Plain:
        def __init__(self):
            self.conn = sqlite3.connect(str(_cctally_core.CACHE_DB_PATH))

    def legacy():
        stack = contextlib.ExitStack()
        s = _Plain()
        stack.callback(s.conn.close)
        return s, stack

    monkeypatch.setattr(doctor, "_doctor_cache_session", legacy)


@pytest.mark.parametrize("cache_state", ["current", "behind"])
def test_doctor_field_parity_current_and_behind(monkeypatch, tmp_path,
                                                cache_state):
    """Round 3 F9: doctor `--json` output through diagnostic sessions equals
    the output through today's plain cache connects, on a current store and
    on a store one cache version behind (a diagnostic session admits a behind
    cache read-only and the legs report missing structures as before)."""
    ns = load_script()
    core = _owner_stores(ns, monkeypatch, tmp_path)
    monkeypatch.setenv("CCTALLY_AS_OF", "2026-11-13T12:00:00Z")
    if cache_state == "behind":
        db = _sys.modules["_cctally_db"]
        conn = sqlite3.connect(str(core.CACHE_DB_PATH))
        conn.execute(f"PRAGMA user_version = {len(db._CACHE_MIGRATIONS) - 1}")
        conn.commit()
        conn.close()
    # Imported, not looked up: whether an earlier test on this worker already
    # loaded the kernel depends on xdist's distribution.
    import _lib_doctor as lib

    def report():
        with core.establish_authority("process"):
            state = ns["doctor_gather_state"](deep=True)
        return json.dumps(lib.serialize_json(lib.run_checks(state)),
                          sort_keys=True)

    import types as _types
    retention = _sys.modules["_cctally_retention"]
    monkeypatch.setattr(retention, "_disk_usage", lambda path: _types.SimpleNamespace(
        total=2 * 1024 ** 4, used=1024 ** 4, free=1024 ** 4))
    report()                       # warm the disposable scan cache
    through_sessions = report()
    with monkeypatch.context() as m:
        _legacy_cache_reads(m, ns)
        legacy = report()
    assert through_sessions == legacy


def test_metadata_reader_serves_only_db_status(monkeypatch, tmp_path,
                                               capsys):
    """Spec 5.12: the restricted metadata reader serves `db status` (all
    three legs, the conversations status read included) and nothing in the
    doctor gather."""
    ns = load_script()
    core = _owner_stores(ns, monkeypatch, tmp_path)
    access = _sys.modules.get("_cctally_store_access") or __import__(
        "_cctally_store_access")
    callers = []
    real = access.QueryService.metadata

    def spy(store):
        callers.append((store, _sys._getframe(1).f_code.co_name))
        return real(store)

    monkeypatch.setattr(access.QueryService, "metadata", staticmethod(spy))
    with core.establish_authority("process"):
        ns["doctor_gather_state"](deep=False)
    assert callers == []
    assert ns["main"](["db", "status", "--json"]) == 0
    capsys.readouterr()
    assert sorted(callers) == [("cache", "_db_status_for"),
                               ("conversations", "_db_status_for"),
                               ("stats", "_db_status_for")]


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


def _f21_doctor(tmp_path, home, *, probes="", argv=("doctor", "--json")):
    clean = tmp_path / "clean-bin"
    env = {k: v for k, v in os.environ.items()
           if k not in ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "CCTALLY_AS_OF")}
    (tmp_path / "tmp").mkdir(exist_ok=True)
    env.update({
        "HOME": str(home), "CCTALLY_DATA_DIR": str(tmp_path / "data"),
        "TMPDIR": str(tmp_path / "tmp"), "CCTALLY_DISABLE_TELEMETRY": "1",
        "PATH": f"{clean}:/usr/bin:/bin", "TZ": "Etc/UTC",
        "CCTALLY_DOCTOR_CLAUDE_PROBES": probes,
    })
    command = [str(clean / "python3"), str(_FREE_DISK_BOOTSTRAP), str(CCTALLY),
               str(_FREE_SPACE_FLOOR_BYTES), *argv]
    if argv[0] != "doctor":
        command = [str(clean / "python3"), str(CCTALLY), *argv]
    return subprocess.run(command, env=env, capture_output=True, text=True,
                          timeout=300)


def _f21_checks(proc):
    payload = json.loads(proc.stdout)
    return {c["id"]: c for cat in payload["categories"] for c in cat["checks"]}


def test_doctor_claude_presence_and_retained_history(tmp_path, monkeypatch):
    """#1145 S2 §8 F21 (spec §6.14). Detects: a healthy Codex-only home that
    `doctor` fails (pristine, and again once `cache-sync` has initialized it,
    stats.db absent in the first); a stub `claude` without credentials that
    does not FAIL; a host `claude` outside the scrubbed PATH and HOME making
    the home Claude-present; a settings-and-history residue home treated as
    present; a copied stale project directory counted as recent activity, or
    an append to an old one not counted; a capped activity scan or an
    unreadable probe hiding a missing-credentials FAIL."""
    _f21_scrubbed_bin(tmp_path)
    home = tmp_path / "home"
    (home / ".codex" / "sessions" / "2026" / "12" / "11").mkdir(parents=True)
    # A real `claude` elsewhere on the host, outside PATH and HOME.
    host = tmp_path / "host" / "bin"
    host.mkdir(parents=True)
    (host / "claude").write_text("#!/bin/sh\nexit 0\n")
    (host / "claude").chmod(0o755)

    # ── pristine Codex-only home (§5.3): exit 0, stats.db absent ────────────
    proc = _f21_doctor(tmp_path, home)
    assert proc.returncode == 0, (proc.returncode, proc.stderr[-2000:], [
        (i, c["severity"], c["summary"]) for i, c in _f21_checks(proc).items()
        if c["severity"] != "ok"])
    checks = _f21_checks(proc)
    assert not (tmp_path / "data" / "stats.db").exists()
    for check_id in _CLAUDE_GATED_IDS:
        check = checks[check_id]
        assert (check["severity"], check["summary"]) == ("ok", _NO_CLAUDE), check
        assert check["details"]["claude_presence"] == "absent"
    assert (checks["data.forked_buckets"]["severity"],
            checks["data.forked_buckets"]["summary"]) == (
        "ok", "not applicable (no stats index yet)")
    assert not [c for c in checks.values() if c["severity"] == "fail"]

    # ── initialized: the same home after `cache-sync` ───────────────────────
    sync = _f21_doctor(tmp_path, home, argv=("cache-sync", "--source", "codex"))
    assert sync.returncode == 0, sync.stderr[-2000:]
    proc = _f21_doctor(tmp_path, home)
    assert proc.returncode == 0, [
        (i, c["severity"], c["summary"]) for i, c in _f21_checks(proc).items()
        if c["severity"] != "ok"]
    checks = _f21_checks(proc)
    for check_id in _CLAUDE_GATED_IDS:
        assert checks[check_id]["summary"] == _NO_CLAUDE, checks[check_id]

    # ── an unreadable probe never hides the missing-credentials FAIL ────────
    if os.geteuid() != 0:
        locked = tmp_path / "locked"
        locked.mkdir()
        locked.chmod(0)
        try:
            proc = _f21_doctor(tmp_path, home, probes=str(locked / "claude"))
        finally:
            locked.chmod(0o700)
        assert proc.returncode == 2
        oauth = _f21_checks(proc)["oauth.token_present"]
        assert (oauth["severity"], oauth["summary"]) == ("fail", "missing")
        assert oauth["details"]["claude_presence"]["state"] == "unreadable"
        assert oauth["details"]["claude_presence"]["failed_probe"] == str(
            locked / "claude")

    # ── a stub `claude` on the scrubbed PATH, no credentials: FAIL, exit 2 ──
    _f21_scrubbed_bin(tmp_path, claude=True)
    proc = _f21_doctor(tmp_path, home)
    assert proc.returncode == 2
    checks = _f21_checks(proc)
    assert (checks["oauth.token_present"]["severity"],
            checks["oauth.token_present"]["summary"]) == ("fail", "missing")
    assert checks["oauth.token_present"]["details"] == {}
    _f21_scrubbed_bin(tmp_path)

    # ── residue: settings, old hooks and archived history only ──────────────
    residue = tmp_path / "residue"
    project = residue / ".claude" / "projects" / "-old-project"
    project.mkdir(parents=True)
    (residue / ".claude" / "settings.json").write_text(
        '{"hooks":{"Stop":[{"matcher":"","hooks":[{"type":"command",'
        '"command":"cctally hook-tick"}]}]}}')
    (residue / ".claude" / ".credentials.json.bak").write_text("{}")
    old = project / "a.jsonl"
    old.write_text('{"type":"user"}\n')
    stale = _time.time() - 60 * 86400
    os.utime(old, (stale, stale))
    proc = _f21_doctor(tmp_path, residue)
    assert proc.returncode == 0, [
        (i, c["severity"], c["summary"]) for i, c in _f21_checks(proc).items()
        if c["severity"] != "ok"]
    checks = _f21_checks(proc)
    for check_id in _CLAUDE_GATED_IDS:
        assert checks[check_id]["summary"] == _NO_CLAUDE
        assert checks[check_id]["details"]["claude_presence"] == "history_only"
    assert checks["data.cache_sync_state"]["summary"].endswith("(historical)")

    # ── the presence classifier itself (in process) ─────────────────────────
    load_script()
    import _cctally_doctor as D
    env = {"PATH": str(tmp_path / "clean-bin"), "CCTALLY_DOCTOR_CLAUDE_PROBES": ""}
    roots = [residue / ".claude"]
    assert D.claude_presence(env, residue, roots) == "history_only"
    assert D.claude_presence(env, tmp_path / "home", [home / ".claude"]) == "absent"
    # A copied stale project directory keeps its files' old times.
    import shutil as _shutil
    _shutil.copytree(project, residue / ".claude" / "projects" / "-copied",
                     copy_function=_shutil.copy2)
    assert D.claude_presence(env, residue, roots) == "history_only"
    # A capped scan with no hit is undetermined, never absent.
    monkeypatch.setattr(D, "CLAUDE_ACTIVITY_SCAN_CAP", 2)
    assert D.claude_presence(env, residue, roots) == "unreadable"
    monkeypatch.undo()
    # An append to an old file is recent activity.
    with open(old, "a", encoding="utf-8") as handle:
        handle.write('{"type":"assistant"}\n')
    assert D.claude_presence(env, residue, roots) == "present"
    # The host `claude` is found only when the probe list names it.
    assert D.claude_presence(env, tmp_path / "home", []) == "absent"
    assert D.claude_presence(dict(env, CCTALLY_DOCTOR_CLAUDE_PROBES=str(
        host / "claude")), tmp_path / "home", []) == "present"
    assert D.claude_presence(dict(env, PATH=f"{host}:{env['PATH']}"),
                             tmp_path / "home", []) == "present"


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
