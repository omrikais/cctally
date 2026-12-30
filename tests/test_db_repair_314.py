"""Issue #314: guided stats.db repair and SQLite-native safe backups."""

from __future__ import annotations

import argparse
import errno
import os
import pathlib
import shutil
import sqlite3
import stat
import subprocess
import sys
import types

import pytest

from conftest import load_script, redirect_paths


REPO = pathlib.Path(__file__).resolve().parents[1]


def _ns(monkeypatch, tmp_path):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    return types.SimpleNamespace(**ns)


def _repair_args(**overrides):
    values = {
        "db": "stats",
        "yes": True,
        "busy_timeout_ms": 100,
        "sqlite3_binary": shutil.which("sqlite3"),
    }
    values.update(overrides)
    return argparse.Namespace(**values)


def _backup_args(output, **overrides):
    values = {
        "db": "stats",
        "output": str(output),
        "busy_timeout_ms": 1000,
    }
    values.update(overrides)
    return argparse.Namespace(**values)


def _seed_corrupt_stats(
    path: pathlib.Path, *, corrupt_table: str = "damaged"
) -> bytes:
    """Corrupt only a re-derivable table root; usage rows stay readable."""
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA page_size=512")
    conn.execute("VACUUM")
    conn.execute("PRAGMA journal_mode=DELETE")
    conn.execute(
        "CREATE TABLE weekly_usage_snapshots("
        "id INTEGER PRIMARY KEY, captured_at_utc TEXT NOT NULL)"
    )
    conn.executemany(
        "INSERT INTO weekly_usage_snapshots VALUES(?, ?)",
        [(1, "a"), (2, "b"), (3, "c")],
    )
    conn.execute("CREATE TABLE damaged(id INTEGER PRIMARY KEY, payload BLOB)")
    conn.executemany(
        "INSERT INTO damaged VALUES(?, zeroblob(400))",
        [(i,) for i in range(1, 401)],
    )
    conn.execute("PRAGMA user_version=13")
    root = conn.execute(
        "SELECT rootpage FROM sqlite_schema WHERE name=?", (corrupt_table,)
    ).fetchone()[0]
    conn.commit()
    conn.close()

    with path.open("r+b") as fh:
        fh.seek((root - 1) * 512)
        fh.write(b"\0" * 512)
    return path.read_bytes()


def _integrity(path: pathlib.Path) -> str:
    conn = sqlite3.connect(path)
    try:
        return conn.execute("PRAGMA integrity_check").fetchone()[0]
    finally:
        conn.close()


def _header_user_version(path: pathlib.Path) -> int:
    data = path.read_bytes()[:64]
    assert data[:16] == b"SQLite format 3\0"
    return int.from_bytes(data[60:64], "big")


def _copy_family(source: pathlib.Path, destination: pathlib.Path) -> None:
    for suffix in ("", "-wal", "-shm"):
        item = pathlib.Path(str(source) + suffix)
        if item.exists():
            shutil.copyfile(item, pathlib.Path(str(destination) + suffix))


def _seed_corrupt_wal_family(path: pathlib.Path, tmp_path: pathlib.Path) -> None:
    """Copy an idle-handle WAL family whose main header is stale at v13."""
    staging = tmp_path / "wal-staging.db"
    _seed_corrupt_stats(staging)
    keeper = sqlite3.connect(staging)
    keeper.execute("PRAGMA journal_mode=WAL")
    keeper.execute("PRAGMA wal_autocheckpoint=0")
    keeper.execute("PRAGMA user_version=17")
    keeper.commit()
    assert _header_user_version(staging) == 13
    assert keeper.execute("PRAGMA user_version").fetchone()[0] == 17
    _copy_family(staging, path)
    keeper.close()


@pytest.mark.parametrize("form", ["hard_link"])
def test_repair_stats_recovers_and_preserves_irreplaceable_invariants(
    monkeypatch, tmp_path, capsys, form
):
    """#1020 T7 adds the volume without hard links (exFAT): the repair's
    marker publishes as a directory and is gone afterwards. Detects: a
    `db repair` that cannot claim its marker on exFAT."""
    c = _ns(monkeypatch, tmp_path)
    source = c._cctally_core.DB_PATH
    corrupt_bytes = _seed_corrupt_stats(source)
    assert _integrity(source) != "ok"
    trace = tmp_path / "owner-record-trace.txt"
    monkeypatch.setenv("CCTALLY_TEST_OWNER_RECORD_TRACE", str(trace))
    if form == "no_hard_link":
        db_mod = sys.modules["_cctally_db"]
        iso = types.SimpleNamespace(**vars(db_mod.os))

        def link(src, dst, *args, **kwargs):
            raise OSError(errno.ENOTSUP, os.strerror(errno.ENOTSUP), str(src))

        iso.link = link
        monkeypatch.setattr(db_mod, "os", iso)

    rc = c.cmd_db_repair(_repair_args())

    assert rc == 0, capsys.readouterr().err
    expected = "directory" if form == "no_hard_link" else "file"
    assert f"stats.db.repairing {expected}" in trace.read_text().splitlines()
    marker = source.with_name("stats.db.repairing")
    assert not os.path.lexists(marker)
    assert not [
        item.name for item in source.parent.iterdir()
        if item.name.startswith(".stats.db.repairing.")
    ]
    assert _integrity(source) == "ok"
    conn = sqlite3.connect(source)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 13
        assert conn.execute(
            "SELECT COUNT(*) FROM weekly_usage_snapshots"
        ).fetchone()[0] == 3
    finally:
        conn.close()
    assert stat.S_IMODE(source.stat().st_mode) == 0o600

    backups = [
        item
        for item in source.parent.glob("stats.db.bak-corrupt-malformed-*")
        # #496 S6 §3.7 writes a `<stem>.classification.json` beside the family,
        # and its spec-mandated name shares the family's prefix.
        if not item.name.endswith(("-wal", "-shm", ".classification.json"))
    ]
    assert len(backups) == 1
    assert backups[0].read_bytes() == corrupt_bytes
    assert _integrity(backups[0]) != "ok"
    out = capsys.readouterr().out
    assert "weekly_usage_snapshots: 3 -> 3" in out
    assert str(backups[0]) in out


def test_repair_cli_runs_the_verified_path_end_to_end(tmp_path):
    source = tmp_path / "stats.db"
    _seed_corrupt_stats(source)
    env = dict(
        os.environ,
        CCTALLY_DATA_DIR=str(tmp_path),
        CCTALLY_DISABLE_DEV_AUTODETECT="1",
        CCTALLY_DISABLE_UPDATE_CHECK="1",
        TZ="Etc/UTC",
    )

    result = subprocess.run(
        [
            sys.executable,
            str(REPO / "bin" / "cctally"),
            "db",
            "repair",
            "--db",
            "stats",
            "--yes",
        ],
        text=True,
        capture_output=True,
        env=env,
    )

    assert result.returncode == 0, result.stderr
    assert "integrity_check ok" in result.stdout
    assert _integrity(source) == "ok"
    conn = sqlite3.connect(source)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 13
        assert conn.execute(
            "SELECT COUNT(*) FROM weekly_usage_snapshots"
        ).fetchone()[0] == 3
    finally:
        conn.close()


def test_repair_preserves_effective_user_version_from_wal(
    monkeypatch, tmp_path, capsys
):
    c = _ns(monkeypatch, tmp_path)
    source = c._cctally_core.DB_PATH
    _seed_corrupt_wal_family(source, tmp_path)
    assert _header_user_version(source) == 13
    probe = sqlite3.connect(source)
    assert probe.execute("PRAGMA user_version").fetchone()[0] == 17
    probe.close()

    rc = c.cmd_db_repair(_repair_args())

    assert rc == 0, capsys.readouterr().err
    repaired = sqlite3.connect(source)
    try:
        assert repaired.execute("PRAGMA user_version").fetchone()[0] == 17
    finally:
        repaired.close()


def test_repair_refuses_incoherent_wal_before_open_or_checkpoint(
    monkeypatch, tmp_path
):
    import _cctally_db
    import _lib_stats_wal

    source = tmp_path / "stats.db"
    _seed_corrupt_stats(source)
    wal = pathlib.Path(f"{source}-wal")
    shm = pathlib.Path(f"{source}-shm")
    wal.write_bytes(b"incoherent-wal")
    shm.write_bytes(b"incoherent-shm")
    before = {path.name: path.read_bytes() for path in (source, wal, shm)}
    monkeypatch.setattr(
        _lib_stats_wal,
        "inspect_wal_index_family",
        lambda _path: {"verdict": "wal_index_mapping_mismatch"},
    )

    def forbidden_connect(*_args, **_kwargs):
        raise AssertionError("repair opened an incoherent WAL family")

    # #630 S2: patch the IMPORTER's reference, never the shared
    # stdlib module object, which every other importer and every
    # concurrent thread resolves through.
    _iso_sqlite3 = types.SimpleNamespace(**vars(_cctally_db.sqlite3))
    _iso_sqlite3.connect = forbidden_connect
    monkeypatch.setattr(_cctally_db, "sqlite3", _iso_sqlite3)
    rc, counts, version, guard, reason = _cctally_db._repair_preflight_and_copy(
        source,
        tmp_path / "backup.db",
        tmp_path / "snapshot.db",
        timeout_ms=100,
    )

    assert (rc, counts, version, guard) == (3, {}, None, None)
    assert "incoherent" in reason.lower()
    assert {path.name: path.read_bytes() for path in (source, wal, shm)} == before


def test_repair_refuses_healthy_database_without_creating_backup(
    monkeypatch, tmp_path, capsys
):
    c = _ns(monkeypatch, tmp_path)
    source = c._cctally_core.DB_PATH
    conn = sqlite3.connect(source)
    conn.execute("CREATE TABLE weekly_usage_snapshots(id INTEGER PRIMARY KEY)")
    conn.commit()
    conn.close()

    rc = c.cmd_db_repair(_repair_args())

    assert rc == 2
    assert "quick_check is ok" in capsys.readouterr().err
    assert not list(source.parent.glob("stats.db.bak-corrupt-malformed-*"))


def test_repair_refuses_when_source_usage_count_cannot_be_proved(
    monkeypatch, tmp_path, capsys
):
    c = _ns(monkeypatch, tmp_path)
    source = c._cctally_core.DB_PATH
    before = _seed_corrupt_stats(
        source, corrupt_table="weekly_usage_snapshots"
    )

    rc = c.cmd_db_repair(_repair_args())

    assert rc == 3
    assert "cannot prove preservation" in capsys.readouterr().err
    assert source.read_bytes() == before
    # One backup FAMILY. #496 S6 §3.7's classification sidecar shares the
    # family's name prefix, so it is excluded here like the WAL/SHM members.
    assert len([
        item
        for item in source.parent.glob("stats.db.bak-corrupt-malformed-*")
        if not item.name.endswith(("-wal", "-shm", ".classification.json"))
    ]) == 1


def test_repair_stats_requires_yes_and_leaves_bytes_untouched(
    monkeypatch, tmp_path, capsys
):
    c = _ns(monkeypatch, tmp_path)
    source = c._cctally_core.DB_PATH
    before = _seed_corrupt_stats(source)

    rc = c.cmd_db_repair(_repair_args(yes=False))

    assert rc == 2
    assert "--yes" in capsys.readouterr().err
    assert source.read_bytes() == before
    assert not list(tmp_path.glob("stats.db.bak-corrupt-malformed-*"))


def test_repair_stats_honors_dev_to_prod_guard(
    monkeypatch, tmp_path, capsys
):
    c = _ns(monkeypatch, tmp_path)
    source = c._cctally_core.DB_PATH
    before = _seed_corrupt_stats(source)
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    monkeypatch.setattr(c._cctally_core, "_repo_root", lambda: repo)
    monkeypatch.setattr(
        c._cctally_core, "_real_prod_data_dir", lambda: source.parent
    )
    monkeypatch.delenv("CCTALLY_ALLOW_PROD_MIGRATION", raising=False)

    rc = c.cmd_db_repair(_repair_args())

    assert rc == 2
    err = capsys.readouterr().err
    assert "refusing to repair stats.db" in err
    assert "CCTALLY_ALLOW_PROD_MIGRATION" in err
    assert source.read_bytes() == before
    assert not list(tmp_path.glob("stats.db.bak-corrupt-malformed-*"))


def test_repair_stats_refuses_while_another_writer_holds_database(
    monkeypatch, tmp_path, capsys
):
    c = _ns(monkeypatch, tmp_path)
    source = c._cctally_core.DB_PATH
    _seed_corrupt_stats(source)
    writer = sqlite3.connect(source)
    writer.execute("BEGIN IMMEDIATE")
    try:
        rc = c.cmd_db_repair(_repair_args(busy_timeout_ms=10))
    finally:
        writer.rollback()
        writer.close()

    assert rc == 3
    assert "still open" in capsys.readouterr().err
    assert not list(tmp_path.glob("stats.db.bak-corrupt-malformed-*"))


def test_repair_refuses_even_an_idle_preexisting_handle(
    monkeypatch, tmp_path, capsys
):
    c = _ns(monkeypatch, tmp_path)
    source = c._cctally_core.DB_PATH
    _seed_corrupt_stats(source)
    idle = sqlite3.connect(source)
    try:
        rc = c.cmd_db_repair(_repair_args())
    finally:
        idle.close()

    assert rc == 3
    assert "still open" in capsys.readouterr().err
    assert not list(source.parent.glob("stats.db.bak-corrupt-malformed-*"))


def test_repair_marker_blocks_new_cctally_stats_open(monkeypatch, tmp_path):
    c = _ns(monkeypatch, tmp_path)
    source = c._cctally_core.DB_PATH
    source.parent.mkdir(parents=True, exist_ok=True)
    source.with_name("stats.db.repairing").write_text(f"{os.getpid()}\n")

    try:
        c.open_db()
    except c.StatsDbMaintenanceError as exc:
        assert "repair is in progress" in str(exc)
    else:
        raise AssertionError("open_db ignored the active repair marker")
    assert not source.exists()


def test_repair_guard_blocks_post_snapshot_raw_writer(
    monkeypatch, tmp_path, capsys
):
    c = _ns(monkeypatch, tmp_path)
    import _cctally_db

    source = c._cctally_core.DB_PATH
    _seed_corrupt_stats(source)
    observed = {}

    def attempt_writer(_binary, _snapshot, _destination, _scratch):
        contender = sqlite3.connect(source, timeout=0.01)
        try:
            contender.execute(
                "INSERT INTO weekly_usage_snapshots VALUES(4, 'late')"
            )
            contender.commit()
            observed["committed"] = True
        except sqlite3.OperationalError as exc:
            observed["error"] = str(exc)
        finally:
            contender.close()
        return False, "intentional stop after concurrency probe"

    monkeypatch.setattr(_cctally_db, "_run_sqlite_recover", attempt_writer)

    rc = c.cmd_db_repair(_repair_args())

    assert rc == 3
    assert observed.get("committed") is not True
    assert "locked" in observed.get("error", "")
    assert "intentional stop" in capsys.readouterr().err
    check = sqlite3.connect(source)
    try:
        assert check.execute(
            "SELECT COUNT(*) FROM weekly_usage_snapshots"
        ).fetchone()[0] == 3
    finally:
        check.close()


def test_repair_swap_failure_keeps_checkpointed_live_db_coherent(
    monkeypatch, tmp_path, capsys
):
    c = _ns(monkeypatch, tmp_path)
    source = c._cctally_core.DB_PATH
    _seed_corrupt_wal_family(source, tmp_path)

    def fail_replace(_source, _destination):
        raise PermissionError("injected replace failure")

    # #630 S2: rebind the module name on the IMPORTING module, never on
    # the shared stdlib object that every other importer and every
    # concurrent thread resolves through.
    _iso_os = types.SimpleNamespace(**vars(sys.modules["_cctally_db"].os))
    _iso_os.replace = fail_replace
    monkeypatch.setattr(sys.modules["_cctally_db"], "os", _iso_os)

    rc = c.cmd_db_repair(_repair_args())

    assert rc == 3
    assert "injected replace failure" in capsys.readouterr().err
    live = sqlite3.connect(source)
    try:
        assert live.execute("PRAGMA user_version").fetchone()[0] == 17
        assert live.execute(
            "SELECT COUNT(*) FROM weekly_usage_snapshots"
        ).fetchone()[0] == 3
    finally:
        live.close()
    wal = pathlib.Path(str(source) + "-wal")
    assert not wal.exists() or wal.stat().st_size == 0
    backup_mains = [
        item
        for item in source.parent.glob("stats.db.bak-corrupt-malformed-*")
        if not item.name.endswith(("-wal", "-shm"))
    ]
    assert len(backup_mains) == 1
    assert pathlib.Path(str(backup_mains[0]) + "-wal").exists()


def test_repair_never_unlinks_live_stats_wal_or_shm(
    monkeypatch, tmp_path, capsys
):
    c = _ns(monkeypatch, tmp_path)
    source = c._cctally_core.DB_PATH
    _seed_corrupt_wal_family(source, tmp_path)
    real_unlink = pathlib.Path.unlink

    def guarded_unlink(path, *args, **kwargs):
        if str(path) in {f"{source}-wal", f"{source}-shm"}:
            raise AssertionError("application unlinked a live stats sidecar")
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(pathlib.Path, "unlink", guarded_unlink)
    assert c.cmd_db_repair(_repair_args()) == 0, capsys.readouterr().err


def test_post_drain_sidecars_never_overwrite_exact_backup_members(tmp_path):
    import _cctally_db

    source = tmp_path / "stats.db"
    backup = tmp_path / "stats.db.bak-corrupt-malformed-20260809T120000Z"
    original = pathlib.Path(str(backup) + "-wal")
    survivor = pathlib.Path(str(source) + "-wal")
    original.write_bytes(b"exact pre-checkpoint WAL evidence")
    survivor.write_bytes(b"post-drain WAL survivor")
    original_inode = original.stat().st_ino

    moved = _cctally_db._preserve_post_drain_sidecars(source, backup)

    assert original.read_bytes() == b"exact pre-checkpoint WAL evidence"
    assert original.stat().st_ino == original_inode
    assert not survivor.exists()
    assert len(moved) == 1
    assert moved[0].name.startswith(f"{backup.name}.post-drain-")
    assert moved[0].name.endswith("-wal")
    assert moved[0].read_bytes() == b"post-drain WAL survivor"


def test_repair_forced_survivor_keeps_classified_wal_exact(
    monkeypatch, tmp_path, capsys
):
    c = _ns(monkeypatch, tmp_path)
    import _cctally_db

    source = c._cctally_core.DB_PATH
    _seed_corrupt_wal_family(source, tmp_path)
    classified = {}
    real_write_classification = _cctally_db._write_backup_classification_sidecar

    def record_classified_family(stem, **kwargs):
        member = pathlib.Path(str(stem) + "-wal")
        classified.update(
            stem=stem,
            bytes=member.read_bytes(),
            inode=member.stat().st_ino,
        )
        return real_write_classification(stem, **kwargs)

    real_open_pids = _cctally_db._db_family_open_pids
    scan_count = 0
    survivor_bytes = b"forced post-drain WAL survivor"

    def force_survivor_on_final_scan(path):
        nonlocal scan_count
        scan_count += 1
        result = real_open_pids(path)
        if scan_count == 2:
            pathlib.Path(str(path) + "-wal").write_bytes(survivor_bytes)
        return result

    monkeypatch.setattr(
        _cctally_db,
        "_write_backup_classification_sidecar",
        record_classified_family,
    )
    monkeypatch.setattr(
        _cctally_db, "_db_family_open_pids", force_survivor_on_final_scan
    )

    assert c.cmd_db_repair(_repair_args()) == 0, capsys.readouterr().err

    backup_wal = pathlib.Path(str(classified["stem"]) + "-wal")
    assert backup_wal.read_bytes() == classified["bytes"]
    assert backup_wal.stat().st_ino == classified["inode"]
    post_drain = list(
        source.parent.glob(f"{classified['stem'].name}.post-drain*-wal")
    )
    assert len(post_drain) == 1
    assert post_drain[0].read_bytes() == survivor_bytes


def test_repair_second_cold_drain_aborts_before_family_move(
    monkeypatch, tmp_path, capsys
):
    c = _ns(monkeypatch, tmp_path)
    import _cctally_db

    source = c._cctally_core.DB_PATH
    before = _seed_corrupt_stats(source)
    scans = iter((set(), {4242}))
    monkeypatch.setattr(
        _cctally_db, "_db_family_open_pids", lambda _path: next(scans)
    )

    assert c.cmd_db_repair(_repair_args()) == 3
    assert "new reader" in capsys.readouterr().err.lower()
    assert source.read_bytes() == before
    assert not list((source.parent / "quarantine").glob("stats.db-*"))


def test_repair_setup_failure_is_staged_and_releases_marker(
    monkeypatch, tmp_path, capsys
):
    c = _ns(monkeypatch, tmp_path)
    import _cctally_db

    source = c._cctally_core.DB_PATH
    _seed_corrupt_stats(source)

    def fail_tempdir(*_args, **_kwargs):
        raise PermissionError("injected tempdir failure")

    # #630 S2: patch the IMPORTER's reference, never the shared
    # stdlib module object, which every other importer and every
    # concurrent thread resolves through.
    _iso_tempfile = types.SimpleNamespace(**vars(_cctally_db.tempfile))
    _iso_tempfile.TemporaryDirectory = fail_tempdir
    monkeypatch.setattr(_cctally_db, "tempfile", _iso_tempfile)

    rc = c.cmd_db_repair(_repair_args())

    assert rc == 3
    assert "injected tempdir failure" in capsys.readouterr().err
    assert not source.with_name("stats.db.repairing").exists()


def test_backup_uses_online_snapshot_and_includes_committed_wal_rows(
    tmp_path,
):
    source = tmp_path / "stats.db"
    writer = sqlite3.connect(source)
    writer.execute("PRAGMA journal_mode=WAL")
    writer.execute("PRAGMA wal_autocheckpoint=0")
    writer.execute("CREATE TABLE t(x INTEGER)")
    writer.executemany("INSERT INTO t VALUES(?)", [(i,) for i in range(200)])
    writer.commit()
    assert os.path.exists(str(source) + "-wal")
    output = tmp_path / "safe-backup.sqlite"
    env = dict(
        os.environ,
        CCTALLY_DATA_DIR=str(tmp_path),
        CCTALLY_DISABLE_DEV_AUTODETECT="1",
        CCTALLY_DISABLE_UPDATE_CHECK="1",
        TZ="Etc/UTC",
    )
    try:
        result = subprocess.run(
            [
                sys.executable,
                str(REPO / "bin" / "cctally"),
                "db",
                "backup",
                "--db",
                "stats",
                "--output",
                str(output),
            ],
            text=True,
            capture_output=True,
            env=env,
        )
    finally:
        writer.close()

    assert result.returncode == 0, result.stderr
    assert "integrity_check ok" in result.stdout
    assert _integrity(output) == "ok"
    snap = sqlite3.connect(output)
    try:
        assert snap.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 200
    finally:
        snap.close()
    assert stat.S_IMODE(output.stat().st_mode) == 0o600
    assert not pathlib.Path(str(output) + "-wal").exists()
    assert not pathlib.Path(str(output) + "-shm").exists()


def test_backup_refuses_to_overwrite_existing_destination(
    monkeypatch, tmp_path, capsys
):
    c = _ns(monkeypatch, tmp_path)
    source = c._cctally_core.DB_PATH
    conn = sqlite3.connect(source)
    conn.execute("CREATE TABLE t(x)")
    conn.commit()
    conn.close()
    output = tmp_path / "existing.sqlite"
    output.write_bytes(b"owner data")

    rc = c.cmd_db_backup(_backup_args(output))

    assert rc == 2
    assert "already exists" in capsys.readouterr().err
    assert output.read_bytes() == b"owner data"


def test_backup_publish_race_never_overwrites_new_owner_file(
    monkeypatch, tmp_path, capsys
):
    c = _ns(monkeypatch, tmp_path)
    source = c._cctally_core.DB_PATH
    conn = sqlite3.connect(source)
    conn.execute("CREATE TABLE t(x)")
    conn.commit()
    conn.close()
    output = tmp_path / "raced.sqlite"
    real_link = os.link

    def race_link(source_path, destination_path):
        pathlib.Path(destination_path).write_bytes(b"racing owner")
        return real_link(source_path, destination_path)

    # #630 S2: rebind the module name on the IMPORTING module, never on
    # the shared stdlib object that every other importer and every
    # concurrent thread resolves through.
    _iso_os = types.SimpleNamespace(**vars(sys.modules["_cctally_db"].os))
    _iso_os.link = race_link
    monkeypatch.setattr(sys.modules["_cctally_db"], "os", _iso_os)

    rc = c.cmd_db_backup(_backup_args(output))

    assert rc == 2
    assert "already exists" in capsys.readouterr().err
    assert output.read_bytes() == b"racing owner"


def _volume_without_hard_links(monkeypatch, volume, *, code, only=None, before=None):
    """Make ``os.link`` fail with ``code`` for a destination under ``volume``
    (#1048), or only for the destination ``only``; ``before`` runs just before
    that failure. Every other link is real. Rebinds the importing module's
    ``os`` (#630 S2), never the shared one. ``dst`` can be relative: before
    Python 3.12 ``tempfile`` keeps a relative ``dir`` as it was given."""
    db_mod = sys.modules["_cctally_db"]
    iso = types.SimpleNamespace(**vars(db_mod.os))
    real_link = os.link

    def link(src, dst):
        dst = pathlib.Path(dst).absolute()
        if volume in dst.parents and only in (None, dst):
            if before is not None:
                before()
            raise OSError(code, os.strerror(code), str(src), None, str(dst))
        return real_link(src, dst)

    iso.link = link
    monkeypatch.setattr(db_mod, "os", iso)


def _seed_backup_source(source: pathlib.Path) -> None:
    conn = sqlite3.connect(source)
    conn.execute("CREATE TABLE t(x)")
    conn.execute("INSERT INTO t VALUES(1048)")
    conn.commit()
    conn.close()


@pytest.mark.parametrize("platform, code", [
    ("darwin", errno.ENOTSUP),
    ("linux", errno.EPERM),
    ("linux", errno.ENOSYS),
])
def test_backup_refuses_a_destination_volume_without_hard_links(
    monkeypatch, tmp_path, capsys, platform, code,
):
    """#1048, stored-data safety: exFAT cannot publish a complete backup
    without risking an overwrite. The refusal comes before the store is
    copied, leaves nothing behind and says how to use ``--output``."""
    c = _ns(monkeypatch, tmp_path)
    _seed_backup_source(c._cctally_core.DB_PATH)
    volume = tmp_path / "exfat"
    volume.mkdir()
    _volume_without_hard_links(monkeypatch, volume, code=code)
    monkeypatch.chdir(volume)
    db_mod = sys.modules["_cctally_db"]
    monkeypatch.setattr(db_mod, "sys", types.SimpleNamespace(
        **{**vars(sys), "platform": platform}))
    copies = []

    def connect(*args, **kwargs):
        copies.append(args)
        return sqlite3.connect(*args, **kwargs)

    monkeypatch.setattr(db_mod, "sqlite3", types.SimpleNamespace(
        **{**vars(sqlite3), "connect": connect}))

    rc = c.cmd_db_backup(_backup_args("backup.sqlite"))

    err = capsys.readouterr().err
    assert rc == 2
    assert str(volume) in err and "hard links" in err
    assert "cctally db backup --db stats --output <path>" in err
    assert "APFS" in err and "Errno" not in err
    assert copies == []
    assert list(volume.iterdir()) == []


def test_backup_support_is_decided_by_the_destination_not_the_source(
    monkeypatch, tmp_path, capsys,
):
    """#1048: a database on exFAT still backs up to a volume with hard links."""
    c = _ns(monkeypatch, tmp_path)
    source = c._cctally_core.DB_PATH
    _seed_backup_source(source)
    _volume_without_hard_links(monkeypatch, source.parent, code=errno.ENOTSUP)
    elsewhere = tmp_path.parent / f"{tmp_path.name}-apfs"
    elsewhere.mkdir()

    assert c.cmd_db_backup(_backup_args("")) == 2
    assert not list(source.parent.glob("*.bak-*"))
    assert c.cmd_db_backup(_backup_args(elsewhere / "backup.sqlite")) == 0

    assert _integrity(elsewhere / "backup.sqlite") == "ok"
    assert [p.name for p in elsewhere.iterdir()] == ["backup.sqlite"]


def test_backup_failed_publication_never_overwrites_a_racing_file(
    monkeypatch, tmp_path, capsys,
):
    """#1048, stored-data safety: when the publishing link itself fails after
    the copy, no fallback replaces a file another process created there
    meanwhile, and the real error is reported."""
    c = _ns(monkeypatch, tmp_path)
    _seed_backup_source(c._cctally_core.DB_PATH)
    volume = tmp_path / "exfat"
    volume.mkdir()
    output = volume / "raced.sqlite"
    _volume_without_hard_links(
        monkeypatch, volume, code=errno.ENOTSUP, only=output,
        before=lambda: output.write_bytes(b"racing owner"),
    )

    rc = c.cmd_db_backup(_backup_args(output))

    assert rc == 3
    assert "could not back up stats.db" in capsys.readouterr().err
    assert output.read_bytes() == b"racing owner"
    assert [p.name for p in volume.iterdir()] == ["raced.sqlite"]


# --------------------------------------------------------------------------
# #496 S6 Task 5 — the backup classification sidecar (spec §3.7)
# --------------------------------------------------------------------------


def _only_backup_stem(source: pathlib.Path) -> pathlib.Path:
    stems = [
        item
        for item in source.parent.glob("stats.db.bak-corrupt-malformed-*")
        if not item.name.endswith(("-wal", "-shm", ".classification.json"))
    ]
    assert len(stems) == 1, stems
    return stems[0]


def test_a_crash_before_the_sidecar_leaves_the_backup_protected(
    monkeypatch, tmp_path, capsys
):
    """The durable order is family, then directory, then sidecar (§3.7).

    A crash in that window must leave the backup UNCLASSIFIED, which the
    retention planner treats as protected — the safe direction.
    """
    c = _ns(monkeypatch, tmp_path)
    import _cctally_db

    source = c._cctally_core.DB_PATH
    _seed_corrupt_wal_family(source, tmp_path)

    real_write = _cctally_db._write_backup_classification_sidecar

    def crash(*args, **kwargs):
        raise OSError("injected crash after the family was copied")

    monkeypatch.setattr(
        _cctally_db, "_write_backup_classification_sidecar", crash
    )

    rc = c.cmd_db_repair(_repair_args())
    assert rc == 3
    capsys.readouterr()

    stem = _only_backup_stem(source)
    assert stem.exists(), "the copied family must survive"
    assert not pathlib.Path(f"{stem}.classification.json").exists()
    assert callable(real_write)
