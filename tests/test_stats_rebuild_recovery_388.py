"""Issue #388 Task B: next-open interrupted-rebuild recovery."""

from __future__ import annotations

import json
import os
import pathlib
import signal
import shutil
import sqlite3
import subprocess
import sys
import time

import pytest
from datetime import datetime, timezone


@pytest.fixture(autouse=True)
def _without_account_bound_cutover_chokepoint(monkeypatch):
    """This suite pins the exact bytes, offsets, line counts or prefix
    traversals of its own journal records, so the #825/#832 append-path
    cutover establishment (covered by tests/test_statusline_cutover_f1.py)
    is switched off through its test-harness opt-out."""
    monkeypatch.setenv("CCTALLY_TEST_NO_ACCOUNT_BOUND_CUTOVER", "1")


ROOT = pathlib.Path(__file__).resolve().parents[1]
CCTALLY = ROOT / "bin" / "cctally"


def _isolated_env(tmp_path: pathlib.Path) -> dict[str, str]:
    data = tmp_path / "data"
    home = tmp_path / "home"
    claude = tmp_path / "claude"
    codex = tmp_path / "codex"
    for path in (data, home, claude / "projects", codex):
        path.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env.update(
        {
            "CCTALLY_DATA_DIR": str(data),
            "CCTALLY_DISABLE_DEV_AUTODETECT": "1",
            "CCTALLY_DISABLE_TELEMETRY": "1",
            "HOME": str(home),
            "CLAUDE_CONFIG_DIR": str(claude),
            "CODEX_HOME": str(codex),
            "TZ": "Etc/UTC",
        }
    )
    return env


def _cli(env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(CCTALLY), *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )


def _cli_with_prod_guard(
    env: dict[str, str], *args: str
) -> subprocess.CompletedProcess[str]:
    script = """
import importlib.util, pathlib, sys
from importlib.machinery import SourceFileLoader
root, *argv = sys.argv[1:]
bin_dir = pathlib.Path(root) / "bin"
sys.path.insert(0, str(bin_dir))
loader = SourceFileLoader("cctally", str(bin_dir / "cctally"))
spec = importlib.util.spec_from_loader("cctally", loader)
module = importlib.util.module_from_spec(spec)
sys.modules["cctally"] = module
loader.exec_module(module)
sys.modules["_cctally_core"].establish_script_owner()  # #787 / #861 spec 5.1
import _cctally_db
_cctally_db._would_block_prod_stats = lambda _path: True
raise SystemExit(module.main(argv))
"""
    return subprocess.run(
        [sys.executable, "-c", script, str(ROOT), *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )


def _seed(env: dict[str, str]) -> pathlib.Path:
    now = int(time.time())
    result = _cli(
        env,
        "record-usage",
        "--percent",
        "7",
        "--resets-at",
        str(now + 3 * 86400),
        "--five-hour-percent",
        "11",
        "--five-hour-resets-at",
        str(now + 3600),
    )
    assert result.returncode == 0, result.stderr
    db = pathlib.Path(env["CCTALLY_DATA_DIR"]) / "stats.db"
    assert db.exists()
    return db


def _await_marker(
    marker: pathlib.Path, process: subprocess.Popen[str], budget_s: float = 30.0
) -> None:
    deadline = time.monotonic() + budget_s
    while time.monotonic() < deadline:
        if marker.exists() and marker.read_text().strip():
            return
        assert process.poll() is None, (
            f"rebuild exited at rc={process.returncode} before {marker.name}"
        )
        time.sleep(0.01)
    raise AssertionError(f"rebuild never reached pause marker {marker}")


def _create_legacy_interrupted_state(
    env: dict[str, str], db: pathlib.Path, tmp_path: pathlib.Path
) -> int:
    """Model the pre-Task-A quarantine-before-build orchestration, then kill."""
    quarantine = db.parent / "quarantine"
    quarantine.mkdir()
    incident_at = datetime.now(timezone.utc)
    legacy_incident = quarantine / f"stats.db-{incident_at:%Y%m%dT%H%M%SZ}"
    legacy_incident.mkdir()
    moved: list[str] = []
    for suffix in ("", "-wal", "-shm"):
        member = pathlib.Path(f"{db}{suffix}")
        if member.exists():
            member.replace(legacy_incident / member.name)
            moved.append(member.name)
    (legacy_incident / "manifest.json").write_text(
        json.dumps(
            {
                "schemaVersion": 1,
                "quarantinedAtUtc": incident_at.isoformat().replace("+00:00", "Z"),
                "originalPath": str(db),
                "movedFiles": moved,
                "complete": True,
            }
        )
    )
    assert not db.exists()

    marker = tmp_path / "legacy-rebuild.pid"
    child_env = dict(env)
    child_env.update(
        {
            "CCTALLY_TEST_STATS_REBUILD_PAUSE_AT": "rebuild_fold_started",
            "CCTALLY_TEST_STATS_REBUILD_MARKER": str(marker),
        }
    )
    rebuild = subprocess.Popen(
        [sys.executable, str(CCTALLY), "db", "rebuild", "--db", "stats"],
        env=child_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        _await_marker(marker, rebuild)
        killed_pid = rebuild.pid
        os.kill(killed_pid, signal.SIGKILL)
    finally:
        if rebuild.poll() is None:
            os.kill(rebuild.pid, signal.SIGKILL)
        rebuild.communicate(timeout=30)
    assert rebuild.returncode == -signal.SIGKILL
    assert not db.exists()
    assert list(db.parent.glob("stats.db.rebuilding-*"))
    return killed_pid


def _read_usage_rows(db: pathlib.Path) -> list[tuple[float, str]]:
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        return [
            (float(row[0]), str(row[1]))
            for row in conn.execute(
                "SELECT weekly_percent, journal_id "
                "FROM weekly_usage_snapshots ORDER BY id"
            )
        ]
    finally:
        conn.close()


def _install_empty_current_epoch_destination(
    env: dict[str, str], db: pathlib.Path
) -> None:
    """Model the valid-looking empty index a pre-fix next open could create."""
    empty = db.with_name("empty-current-epoch.db")
    script = """
import importlib.util, os, pathlib, sys
from importlib.machinery import SourceFileLoader
root, target = sys.argv[1:]
bin_dir = pathlib.Path(root) / "bin"
sys.path.insert(0, str(bin_dir))
loader = SourceFileLoader("cctally", str(bin_dir / "cctally"))
spec = importlib.util.spec_from_loader("cctally", loader)
module = importlib.util.module_from_spec(spec)
sys.modules["cctally"] = module
loader.exec_module(module)
sys.modules["_cctally_core"].establish_script_owner()  # #787 / #861 spec 5.1
import _cctally_core
conn = _cctally_core.open_db(_target_path=target)
conn.close()
"""
    result = subprocess.run(
        [sys.executable, "-c", script, str(ROOT), str(empty)],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    segments = sorted(
        (pathlib.Path(env["CCTALLY_DATA_DIR"]) / "journal").glob("*.jsonl")
    )
    assert segments
    conn = sqlite3.connect(empty)
    try:
        conn.execute(
            "INSERT INTO journal_cursor (id, segment, offset) VALUES (1, ?, ?)",
            (segments[-1].name, segments[-1].stat().st_size),
        )
        conn.commit()
    finally:
        conn.close()
    empty.replace(db)


def test_next_real_cli_open_recovers_legacy_interrupted_rebuild(
    tmp_path: pathlib.Path,
) -> None:
    """Removing next-open recovery must make the CLI serve an empty index."""
    env = _isolated_env(tmp_path)
    db = _seed(env)
    before = _read_usage_rows(db)
    assert len(before) == 1 and before[0][0] == 7.0
    maintenance_lock = db.with_name("stats.db.maintenance.lock")
    assert maintenance_lock.exists()
    unrelated = db.parent / "stats.db.rebuilding-not-ours.txt"
    unrelated.write_text("preserve me")

    killed_pid = _create_legacy_interrupted_state(env, db, tmp_path)
    artifacts_before = sorted(
        path.name for path in db.parent.glob("stats.db.rebuilding-*")
    )
    assert killed_pid > 0

    opened = _cli(env, "report", "--json")
    assert opened.returncode == 0, opened.stderr
    payload = json.loads(opened.stdout)
    assert payload["current"]["weeklyPercent"] == 7.0
    assert _read_usage_rows(db) == before
    assert not list(db.parent.glob("stats.db.rebuilding-????????T??????_??????*"))
    assert unrelated.read_text() == "preserve me"
    assert maintenance_lock.exists()
    assert artifacts_before


def test_next_open_recovers_valid_looking_empty_current_epoch_destination(
    tmp_path: pathlib.Path,
) -> None:
    """Skipping journal/index consistency must leave the prior 7% invisible."""
    env = _isolated_env(tmp_path)
    db = _seed(env)
    before = _read_usage_rows(db)
    _create_legacy_interrupted_state(env, db, tmp_path)
    _install_empty_current_epoch_destination(env, db)
    assert _read_usage_rows(db) == []

    opened = _cli(env, "report", "--json")
    assert opened.returncode == 0, opened.stderr
    assert json.loads(opened.stdout)["current"]["weeklyPercent"] == 7.0
    assert _read_usage_rows(db) == before
    assert not list(db.parent.glob("stats.db.rebuilding-????????T??????_??????*"))


def test_legitimate_empty_index_is_not_rebuilt_merely_because_scratch_exists(
    tmp_path: pathlib.Path,
) -> None:
    """Treating zero rows as damage must replace this consistent empty index."""
    env = _isolated_env(tmp_path)
    data = pathlib.Path(env["CCTALLY_DATA_DIR"])
    journal = data / "journal"
    journal.mkdir()
    segment = journal / "observations-2026-07.jsonl"
    segment.write_text(
        json.dumps(
            {
                "t": "obs",
                "at": "2026-07-26T12:00:00Z",
                "src": "test-noop",
                "payload": {"kind": "noop"},
            },
            separators=(",", ":"),
            sort_keys=True,
        )
        + "\n"
    )
    db = data / "stats.db"
    _install_empty_current_epoch_destination(env, db)
    assert _read_usage_rows(db) == []

    quarantine = data / "quarantine"
    incident = quarantine / "stats.db-20260720T120000Z"
    incident.mkdir(parents=True)
    (incident / "manifest.json").write_text(
        json.dumps(
            {
                "schemaVersion": 1,
                "quarantinedAtUtc": "2026-07-20T12:00:00Z",
                "originalPath": str(db),
                "movedFiles": ["stats.db"],
                "complete": True,
            }
        )
    )
    scratch = data / "stats.db.rebuilding-20260726T120000_000000"
    shutil.copy2(db, scratch)
    scratch_journal = pathlib.Path(f"{scratch}-journal")
    scratch_journal.write_bytes(b"rollback-journal-evidence")
    inode_before = db.stat().st_ino
    incidents_before = sorted(path.name for path in quarantine.iterdir())

    opened = _cli(env, "report", "--json")
    assert opened.returncode == 0, opened.stderr
    assert json.loads(opened.stdout)["current"] is None
    assert db.stat().st_ino == inode_before
    assert sorted(path.name for path in quarantine.iterdir()) == incidents_before
    assert not scratch.exists()
    assert not scratch_journal.exists()
    assert db.with_name("stats.db.maintenance.lock").exists()


def test_cleanup_only_reclamation_honors_dev_on_prod_guard(
    tmp_path: pathlib.Path,
) -> None:
    env = _isolated_env(tmp_path)
    db = _seed(env)
    scratch = db.parent / "stats.db.rebuilding-20260726T120000_000000"
    shutil.copy2(db, scratch)
    inode_before = db.stat().st_ino

    opened = _cli_with_prod_guard(env, "report", "--json")
    assert opened.returncode == 2
    assert "prod data dir" in opened.stderr
    assert db.stat().st_ino == inode_before
    assert scratch.exists()


def test_live_rebuild_owner_blocks_open_without_reclaiming_scratch_or_lock(
    tmp_path: pathlib.Path,
) -> None:
    env = _isolated_env(tmp_path)
    db = _seed(env)
    lock = db.with_name("stats.db.maintenance.lock")
    lock_inode = lock.stat().st_ino
    marker = tmp_path / "live-rebuild.pid"
    child_env = dict(env)
    child_env.update(
        {
            "CCTALLY_TEST_STATS_REBUILD_PAUSE_AT": "rebuild_fold_started",
            "CCTALLY_TEST_STATS_REBUILD_MARKER": str(marker),
        }
    )
    rebuild = subprocess.Popen(
        [sys.executable, str(CCTALLY), "db", "rebuild", "--db", "stats"],
        env=child_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        _await_marker(marker, rebuild)
        artifacts_before = sorted(
            path.name for path in db.parent.glob("stats.db.rebuilding-*")
        )
        opened = _cli(env, "report", "--json")
        assert opened.returncode == 3
        assert _read_usage_rows(db)[0][0] == 7.0
        assert sorted(
            path.name for path in db.parent.glob("stats.db.rebuilding-*")
        ) == artifacts_before
        assert lock.stat().st_ino == lock_inode
    finally:
        if rebuild.poll() is None:
            os.kill(rebuild.pid, signal.SIGKILL)
        rebuild.communicate(timeout=30)

    retry = _cli(env, "report", "--json")
    assert retry.returncode == 0, retry.stderr
    assert json.loads(retry.stdout)["current"]["weeklyPercent"] == 7.0
    assert not list(db.parent.glob("stats.db.rebuilding-????????T??????_??????*"))
    assert lock.stat().st_ino == lock_inode


def test_three_racing_openers_share_one_recovery_and_all_see_restored_data(
    tmp_path: pathlib.Path,
) -> None:
    """Dropping exclusive ownership must let racers double-recover the family."""
    env = _isolated_env(tmp_path)
    db = _seed(env)
    before = _read_usage_rows(db)
    _create_legacy_interrupted_state(env, db, tmp_path)
    alerts = db.parent / "alerts.log"
    alert_bytes = alerts.read_bytes() if alerts.exists() else b""

    openers = [
        subprocess.Popen(
            [sys.executable, str(CCTALLY), "report", "--json"],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for _ in range(3)
    ]
    results = [process.communicate(timeout=120) for process in openers]

    assert all(process.returncode == 0 for process in openers), results
    payloads = [json.loads(stdout) for stdout, _stderr in results]
    assert [payload["current"]["weeklyPercent"] for payload in payloads] == [
        7.0,
        7.0,
        7.0,
    ]
    assert _read_usage_rows(db) == before
    incidents = sorted((db.parent / "quarantine").glob("stats.db-*"))
    assert len(incidents) == 1
    assert not list(db.parent.glob("stats.db.rebuilding-????????T??????_??????*"))
    assert (alerts.read_bytes() if alerts.exists() else b"") == alert_bytes
    assert db.with_name("stats.db.maintenance.lock").exists()
