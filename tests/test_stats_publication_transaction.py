"""#496 S1 — forensics-time WAL evidence, damage scans, and the publication
transaction.

These share one file because they share the kill/drive harness: proving that a
rebuild's published bytes are validated, and that a failed publication is
durable rather than merely raised, both require killing a real process at a
known seam and then observing what a LATER process finds on disk.
"""
from __future__ import annotations

import argparse
import ast
import datetime as dt
import json
import os
import pathlib
import signal
import sqlite3
import struct
import subprocess
import sys
import time

import pytest

from conftest import load_script, redirect_paths

ROOT = pathlib.Path(__file__).resolve().parents[1]
CCTALLY = ROOT / "bin" / "cctally"
BIN = ROOT / "bin"
if str(BIN) not in sys.path:
    sys.path.insert(0, str(BIN))

_W1 = int(dt.datetime(2026, 1, 8, tzinfo=dt.timezone.utc).timestamp())


@pytest.fixture
def ns(monkeypatch, tmp_path):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    return ns


def _seed_live_index():
    """One journaled observation folded into a live stats.db."""
    import _cctally_journal as jr
    import _lib_journal as J

    jr.append_record(
        J.make_obs(
            at="2026-01-04T09:00:00Z",
            src="record-usage",
            provider="claude",
            payload={
                "weekly_percent": 7.0,
                "resets_at": _W1,
                "source": "statusline",
                "captured_at": "2026-01-04T09:00:00Z",
            },
        )
    )
    jr.run_stats_ingest(mode="authoritative")
    return jr


def _await_marker(
    marker: pathlib.Path, process: subprocess.Popen, budget_s: float = 30.0
) -> None:
    deadline = time.monotonic() + budget_s
    while time.monotonic() < deadline:
        if marker.exists() and marker.read_text().strip():
            return
        assert process.poll() is None, (
            f"process exited at rc={process.returncode} before {marker.name}"
        )
        time.sleep(0.01)
    raise AssertionError(f"process never reached pause marker {marker}")


def _test_wal_index_snapshot(db: pathlib.Path) -> dict:
    """Test-only structural view, derived independently from production code."""
    wal_path = pathlib.Path(f"{db}-wal")
    shm_path = pathlib.Path(f"{db}-shm")
    wal = wal_path.read_bytes()
    shm = shm_path.read_bytes()
    native = "<" if sys.byteorder == "little" else ">"
    page_size = struct.unpack_from(">I", wal, 8)[0]
    mx_frame = struct.unpack_from(f"{native}I", shm, 16)[0]
    n_page = struct.unpack_from(f"{native}I", shm, 20)[0]
    n_backfill = struct.unpack_from(f"{native}I", shm, 96)[0]
    n_backfill_attempted = struct.unpack_from(f"{native}I", shm, 128)[0]
    compared = min(mx_frame, (len(wal) - 32) // (24 + page_size), 4062)
    mismatches = []
    for index in range(compared):
        frame_offset = 32 + index * (24 + page_size)
        wal_page = struct.unpack_from(">I", wal, frame_offset)[0]
        shm_page = struct.unpack_from(f"{native}I", shm, 136 + index * 4)[0]
        if wal_page != shm_page:
            mismatches.append(
                {"frame": index + 1, "walPage": wal_page, "shmPage": shm_page}
            )
    return {
        "walSalt": wal[16:24].hex(),
        "shmSalt": shm[32:40].hex(),
        "pageSize": page_size,
        "mxFrame": mx_frame,
        "nPage": n_page,
        "nBackfill": n_backfill,
        "nBackfillAttempted": n_backfill_attempted,
        "comparedFrames": compared,
        "mappingMismatchCount": len(mismatches),
        "mappingMismatchSample": mismatches[:8],
    }


def _strand_incoherent_wal_index_family(
    db: pathlib.Path, tmp_path: pathlib.Path
) -> dict:
    """Build a valid WAL generation beside a stale SHM generation.

    The child creates and strands a real WAL/SHM pair. The parent then changes
    only bounded SHM structural metadata to reproduce the production
    split-generation shape without retaining any incident payload.
    """
    ready = tmp_path / "wal-index.ready"
    script = """
import os, pathlib, signal, sqlite3, sys
db, ready = sys.argv[1:]
conn = sqlite3.connect(db, timeout=15)
conn.execute("PRAGMA journal_mode=WAL")
conn.execute("PRAGMA wal_autocheckpoint=0")
conn.execute("CREATE TABLE issue514_generation (value TEXT NOT NULL)")
conn.commit()
assert conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0
conn.execute("INSERT INTO issue514_generation VALUES ('current')")
conn.commit()
pathlib.Path(ready).write_text("ready\\n")
os.kill(os.getpid(), signal.SIGSTOP)
"""
    writer = subprocess.Popen(
        [sys.executable, "-c", script, str(db), str(ready)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        _await_marker(ready, writer)
        os.kill(writer.pid, signal.SIGKILL)
        _stdout, stderr = writer.communicate(timeout=30)
    finally:
        if writer.poll() is None:
            os.kill(writer.pid, signal.SIGKILL)
            writer.wait(timeout=30)
    assert writer.returncode == -signal.SIGKILL, stderr

    wal = pathlib.Path(f"{db}-wal")
    shm = pathlib.Path(f"{db}-shm")
    current = _test_wal_index_snapshot(db)
    stale_bytes = bytearray(shm.read_bytes())
    # Make the stale generation identity different in both header copies; this
    # is a bounded structural fixture, not a recoverable SHM.
    stale_bytes[32] ^= 0x01
    stale_bytes[80] ^= 0x01
    shm.write_bytes(stale_bytes)
    stale = _test_wal_index_snapshot(db)
    assert current["walSalt"] == current["shmSalt"]
    assert stale["walSalt"] != stale["shmSalt"]

    # The production incident also carried stale aPgno[] entries. Make that
    # mismatch explicit without invalidating the older SHM header checksum:
    # aPgno[] is outside the checksummed 48-byte header copies.
    native = "<" if sys.byteorder == "little" else ">"
    wal_page = struct.unpack_from(">I", wal.read_bytes(), 32)[0]
    with shm.open("r+b") as handle:
        handle.seek(136)
        handle.write(struct.pack(f"{native}I", wal_page + 1))
    stale = _test_wal_index_snapshot(db)
    assert stale["mappingMismatchCount"] >= 1
    return stale


def _evidence_dirs(log_dir: pathlib.Path) -> list:
    if not log_dir.exists():
        return []
    return sorted(
        p for p in log_dir.iterdir()
        if p.is_dir() and "corruption-forensics" in p.name
    )


# ==========================================================================
# F8 — the damage description, and its inability to break a heal
# ==========================================================================

def test_wal_index_parser_excludes_stale_tail_frames_from_mapping_count(tmp_path):
    """Only the current WAL generation through its last commit is comparable.

    The production change this catches is treating stale physical tail bytes as
    committed frames merely because a stale SHM advertises a larger mxFrame.
    """
    import _lib_stats_wal

    db = tmp_path / "stats.db"
    db.write_bytes(b"fixture")
    page_size = 512
    current_salt = bytes.fromhex("0102030405060708")
    stale_salt = bytes.fromhex("1112131415161718")
    header = bytearray(32)
    struct.pack_into(">I", header, 0, 0x377F0682)
    struct.pack_into(">I", header, 8, page_size)
    header[16:24] = current_salt

    def frame(page, committed_pages, salt):
        raw = bytearray(24 + page_size)
        struct.pack_into(">II", raw, 0, page, committed_pages)
        raw[8:16] = salt
        return raw

    pathlib.Path(f"{db}-wal").write_bytes(
        header
        + frame(7, 10, current_salt)
        + frame(99, 20, stale_salt)
    )
    shm = bytearray(32768)
    native = "<" if sys.byteorder == "little" else ">"
    struct.pack_into(f"{native}H", shm, 14, page_size)
    struct.pack_into(f"{native}I", shm, 16, 1)
    struct.pack_into(f"{native}I", shm, 20, 10)
    shm[32:40] = current_salt
    shm[48:96] = shm[:48]
    struct.pack_into(f"{native}I", shm, 136, 7)
    struct.pack_into(f"{native}I", shm, 140, 42)
    pathlib.Path(f"{db}-shm").write_bytes(shm)

    evidence = _lib_stats_wal.inspect_wal_index_family(db)

    assert evidence["wal"]["physicalFrameCount"] == 2
    assert evidence["wal"]["currentGenerationCommitFrameCount"] == 1
    assert evidence["frameMapping"]["comparedCount"] == 1
    assert evidence["frameMapping"]["mismatchCount"] == 0
    assert evidence["verdict"] == "coherent"


def test_real_restart_stale_tail_is_coherent(tmp_path):
    """A RESTART reuses frame 1 and leaves ordinary old-salt tail bytes."""
    import _lib_stats_wal

    db = tmp_path / "stats.db"
    conn = sqlite3.connect(str(db), timeout=15)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA wal_autocheckpoint=0")
        conn.execute("CREATE TABLE payloads (value BLOB NOT NULL)")
        conn.executemany(
            "INSERT INTO payloads VALUES (zeroblob(4000))",
            [()] * 128,
        )
        conn.commit()
        assert conn.execute("PRAGMA wal_checkpoint(RESTART)").fetchone()[0] == 0
        conn.execute("INSERT INTO payloads VALUES (zeroblob(4000))")
        conn.commit()

        evidence = _lib_stats_wal.inspect_wal_index_family(db)
    finally:
        conn.close()

    assert evidence["wal"]["physicalFrameCount"] > evidence["shm"]["mxFrame"]
    assert evidence["wal"]["stalePhysicalTailFrameCount"] > 0
    assert evidence["frameMapping"]["mismatchCount"] == 0
    assert evidence["verdict"] == "coherent"


def test_lower_shm_mxframe_and_disagreeing_header_copy_are_incoherent(
    tmp_path,
):
    import _lib_stats_wal

    db = tmp_path / "stats.db"
    db.write_bytes(b"fixture")
    page_size = 512
    salt = bytes.fromhex("0102030405060708")
    wal = bytearray(32 + 2 * (24 + page_size))
    struct.pack_into(">II", wal, 0, 0x377F0682, 3007000)
    struct.pack_into(">I", wal, 8, page_size)
    wal[16:24] = salt
    for index, page in enumerate((7, 8)):
        offset = 32 + index * (24 + page_size)
        struct.pack_into(">II", wal, offset, page, 10)
        wal[offset + 8:offset + 16] = salt
    pathlib.Path(f"{db}-wal").write_bytes(wal)

    native = "<" if sys.byteorder == "little" else ">"
    shm = bytearray(32768)
    struct.pack_into(f"{native}H", shm, 14, page_size)
    struct.pack_into(f"{native}I", shm, 16, 1)
    struct.pack_into(f"{native}I", shm, 20, 10)
    shm[32:40] = salt
    shm[48:96] = shm[:48]
    struct.pack_into(f"{native}I", shm, 136, 7)
    pathlib.Path(f"{db}-shm").write_bytes(shm)

    lower_mx = _lib_stats_wal.inspect_wal_index_family(db)
    assert lower_mx["verdict"] == "wal_index_mapping_mismatch"

    shm[48] ^= 0x01
    pathlib.Path(f"{db}-shm").write_bytes(shm)
    split_copies = _lib_stats_wal.inspect_wal_index_family(db)
    assert split_copies["shm"]["headerCopiesMatch"] is False
    assert split_copies["verdict"] == "wal_index_mapping_mismatch"


@pytest.mark.parametrize(
    ("wal_bytes", "shm_bytes"),
    [
        (b"short", bytes(32768)),
        (bytes(32), bytes(32768)),
    ],
    ids=("truncated-header", "invalid-header"),
)
def test_unproven_wal_shape_is_preserved_without_sqlite_open(
    tmp_path, monkeypatch, wal_bytes, shm_bytes
):
    import _lib_stats_wal

    db = tmp_path / "stats.db"
    db.write_bytes(b"main-family-byte-proof")
    pathlib.Path(f"{db}-wal").write_bytes(wal_bytes)
    pathlib.Path(f"{db}-shm").write_bytes(shm_bytes)
    paths = [db, pathlib.Path(f"{db}-wal"), pathlib.Path(f"{db}-shm")]
    before = {path.name: path.read_bytes() for path in paths}

    # #630 S2: this was `monkeypatch.setattr(sqlite3, "connect", ...)` with a
    # body that raised. That trap fired on ANY connect anywhere in the process,
    # including one a concurrent handler thread made, so under `--dist load` it
    # could turn an unrelated open into a red against this test. There is no
    # importer-local form to move it to, because `_lib_stats_wal` has no route
    # to sqlite3 at all. So the property is asserted over the module instead of
    # trapped during one call, which is strictly more: a trap observes only the
    # call it wraps, while this fails the moment the route is created.
    imported = set()
    tree = ast.parse(
        pathlib.Path(_lib_stats_wal.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    assert imported, "parsed no imports out of _lib_stats_wal, so this proves nothing"
    assert imported <= {"__future__", "os", "pathlib", "struct", "sys"}, (
        f"_lib_stats_wal now imports {sorted(imported)}; it can no longer be "
        f"proven by inspection to open no SQLite connection, so this test needs "
        f"a real guard again"
    )

    evidence = _lib_stats_wal.inspect_wal_index_family(db)

    assert evidence["verdict"] not in {"coherent", "wal_absent", "wal_empty"}
    assert {path.name: path.read_bytes() for path in paths} == before


def test_oversized_wal_analysis_is_positionally_bounded(tmp_path, monkeypatch):
    import _lib_stats_wal

    db = tmp_path / "stats.db"
    db.write_bytes(b"fixture")
    page_size = 512
    salt = bytes.fromhex("0102030405060708")
    cap = _lib_stats_wal._FRAME_ANALYSIS_MAX
    wal_path = pathlib.Path(f"{db}-wal")
    with wal_path.open("wb") as handle:
        header = bytearray(32)
        struct.pack_into(">I", header, 0, 0x377F0682)
        struct.pack_into(">I", header, 8, page_size)
        header[16:24] = salt
        handle.write(header)
        for index in range(cap):
            frame = bytearray(24)
            struct.pack_into(">II", frame, 0, index + 1, cap + 1)
            frame[8:16] = salt
            handle.seek(32 + index * (24 + page_size))
            handle.write(frame)
        handle.truncate(32 + (cap * 8) * (24 + page_size))

    native = "<" if sys.byteorder == "little" else ">"
    shm = bytearray(5 * 32768)
    struct.pack_into(f"{native}H", shm, 14, page_size)
    struct.pack_into(f"{native}I", shm, 16, cap + 1)
    struct.pack_into(f"{native}I", shm, 20, cap + 1)
    shm[32:40] = salt
    shm[48:96] = shm[:48]
    for frame_number in range(1, cap + 1):
        index = frame_number - 1
        if index < 4062:
            offset = 136 + index * 4
        else:
            index -= 4062
            region = 1 + index // 4096
            offset = region * 32768 + (index % 4096) * 4
        struct.pack_into(f"{native}I", shm, offset, frame_number)
    pathlib.Path(f"{db}-shm").write_bytes(shm)

    read_bytes = 0
    original = _lib_stats_wal._read_at

    def counted(handle, offset, size):
        nonlocal read_bytes
        raw = original(handle, offset, size)
        read_bytes += len(raw)
        return raw

    monkeypatch.setattr(_lib_stats_wal, "_read_at", counted)
    evidence = _lib_stats_wal.inspect_wal_index_family(db)

    assert evidence["verdict"] == "analysis_truncated"
    assert evidence["frameMapping"]["truncated"] is True
    assert read_bytes < 1024 * 1024


def test_zero_wal_fast_path_rejects_a_refill_before_open(tmp_path, monkeypatch):
    """The opened descriptor, not an earlier pathname stat, owns the verdict."""
    import _lib_stats_wal

    db = tmp_path / "stats.db"
    db.write_bytes(b"fixture")
    wal = pathlib.Path(f"{db}-wal")
    shm = pathlib.Path(f"{db}-shm")
    wal.write_bytes(bytes(32))
    shm.write_bytes(bytes(32768))
    original_stat = pathlib.Path.stat
    first_wal_stat = True

    class StaleZeroStat:
        st_size = 0

    def stale_once(path, *args, **kwargs):
        nonlocal first_wal_stat
        if path == wal and first_wal_stat:
            first_wal_stat = False
            return StaleZeroStat()
        return original_stat(path, *args, **kwargs)

    monkeypatch.setattr(pathlib.Path, "stat", stale_once)
    evidence = _lib_stats_wal.inspect_wal_index_family(db)

    assert evidence["verdict"] == "capture_raced"
    assert evidence["captureStable"] is False
    assert evidence["wal"]["sizeBytes"] == 32


def test_incoherent_wal_index_is_preserved_without_checkpoint(ns, tmp_path):
    """A fallback checkpoint must not consume a stale SHM page map.

    The production change this catches is opening/checkpointing the old family
    before classifying its raw WAL/SHM generation under the cutover locks.
    """
    import _cctally_core
    import _cctally_journal as jr

    _seed_live_index()
    db = pathlib.Path(_cctally_core.DB_PATH)
    _strand_incoherent_wal_index_family(db, tmp_path)
    paths = [db, pathlib.Path(f"{db}-wal"), pathlib.Path(f"{db}-shm")]
    before = {path.name: path.read_bytes() for path in paths}
    incident = jr._preserve_stats_family_for_cutover(
        db,
        context=jr.RebuildContext(
            trigger="test-fixture",
            record_path=str(tmp_path / "rebuild-record.json"),
        ),
    )
    for path in paths:
        assert (incident / path.name).read_bytes() == before[path.name]

    after = {
        path.name: path.read_bytes() if path.exists() else None for path in paths
    }
    assert after == {path.name: None for path in paths}
    manifest = json.loads((incident / "manifest.json").read_text())
    assert manifest["sqliteRuntimeVersion"] == sqlite3.sqlite_version
    assert manifest["cutoverProtocol"] == "cold-quarantine-then-replace-v2"
    assert manifest["damage"]["checkpointOutcome"] == (
        "not_applicable_cold_quarantine"
    )


def test_inconclusive_legacy_wal_evidence_refuses_replacement(
    ns, tmp_path, monkeypatch
):
    """An inspection limit is not proof that a healthy main is corrupt."""
    import _cctally_core
    import _cctally_journal as jr
    import _lib_stats_wal

    _seed_live_index()
    db = pathlib.Path(_cctally_core.DB_PATH)
    wal = pathlib.Path(f"{db}-wal")
    shm = pathlib.Path(f"{db}-shm")
    wal.write_bytes(b"legacy-wal-evidence")
    shm.write_bytes(b"legacy-shm-evidence")
    before = {path.name: path.read_bytes() for path in (db, wal, shm)}
    monkeypatch.setattr(
        _lib_stats_wal,
        "inspect_wal_index_family",
        lambda _path: {
            "schemaVersion": 1,
            "verdict": "analysis_truncated",
            "captureStable": True,
            "reason": None,
        },
    )

    with pytest.raises(jr.JournalError, match="could not prove.*safe"):
        jr.rebuild_stats_index(
            context=jr.RebuildContext(trigger="test-fixture")
        )

    assert {path.name: path.read_bytes() for path in (db, wal, shm)} == before
    quarantine = _cctally_core.APP_DIR / "quarantine"
    assert not quarantine.exists() or list(quarantine.iterdir()) == []


# ==========================================================================
# F8 — three scan points, placed so they bracket the explicit checkpoint
# ==========================================================================

def _fail_in_place_pre_commit(monkeypatch):
    """Force the physical fallback while leaving the destination READABLE.

    #496 S3 publishes a readable destination in place and never preserves, so
    the preservation path is now reached either by a destination SQLite cannot
    open — which is never a healthy family — or by an in-place attempt that
    rolled back on a structural error. Only the second keeps a healthy old
    family, which is what a test about checkpointing one needs.
    """
    import _cctally_journal as jr
    import _lib_stats_publish as sp

    def stub(conn, scratch, **kwargs):
        exc = sqlite3.DatabaseError("database disk image is malformed")
        setattr(exc, "_cctally_publication_phase", sp.PRE_COMMIT)
        raise exc

    monkeypatch.setattr(jr, "_publish_generation_in_place", stub)


def test_healthy_old_family_is_not_replaced_after_precommit_failure(
    ns, monkeypatch,
):
    import _cctally_core

    _seed_live_index()
    _fail_in_place_pre_commit(monkeypatch)
    assert ns["cmd_db_rebuild"](argparse.Namespace(db="stats", json=False)) == 3
    quarantine = _cctally_core.APP_DIR / "quarantine"
    assert not quarantine.exists() or list(quarantine.iterdir()) == []


# ==========================================================================
# F1 — fresh-connection validation at both points
# ==========================================================================

def _main_file_of(conn) -> pathlib.Path:
    for row in conn.execute("PRAGMA database_list"):
        if row[1] == "main":
            return pathlib.Path(row[2])
    raise AssertionError("connection has no main database")


def _publication_marker(app_dir: pathlib.Path) -> pathlib.Path:
    return app_dir / "stats.db.publication"


def _rebuild_records(log_dir: pathlib.Path) -> list:
    if not log_dir.exists():
        return []
    return sorted(log_dir.glob("stats-rebuild-*.json"))


def _latest_record(log_dir: pathlib.Path) -> dict:
    records = _rebuild_records(log_dir)
    assert records, "no rebuild record was written"
    return json.loads(records[-1].read_text())


def test_the_publication_stamp_table_is_part_of_the_epoch_contract(ns):
    """#496 S3: the stamp is written INSIDE the publication transaction, so it
    has to be a real table in the epoch's schema.

    `_validate_rebuilt_stats_index` enforces an exact user-table set against a
    separately maintained required list, so the table has to be added to that
    list and to the fingerprint together; a stats schema change is an epoch
    bump, never a migration.
    """
    import _cctally_core
    import _cctally_journal as jr

    # `stats_publication_stamp` arrived at epoch 1008.
    assert _cctally_core.STATS_INDEX_EPOCH >= 1008
    assert "stats_publication_stamp" in jr._REBUILD_REQUIRED_TABLES

    _seed_live_index()
    conn = _cctally_core.open_db()
    try:
        names = {
            str(row[0])
            for row in conn.execute(
                "SELECT name FROM sqlite_schema WHERE type = 'table'"
            )
        }
        assert "stats_publication_stamp" in names
        columns = [
            str(row[1])
            for row in conn.execute(
                "PRAGMA table_info(stats_publication_stamp)"
            )
        ]
        assert columns == ["record_path", "started_at_utc", "stamped_at_utc"]
        assert int(conn.execute("PRAGMA user_version").fetchone()[0]) == (
            _cctally_core.STATS_INDEX_EPOCH)
    finally:
        conn.close()


def test_a_scratch_damaged_after_the_build_is_refused_before_publication(
    ns, monkeypatch,
):
    """The pre-publication check reads the bytes that will actually be
    published, on a connection that never saw them being written."""
    import _cctally_core
    import _cctally_journal as jr

    _seed_live_index()
    before = pathlib.Path(_cctally_core.DB_PATH).read_bytes()

    real_assert = jr._assert_stats_wal_sidecars_absent
    calls = 0

    def assert_then_damage(path, *, phase):
        nonlocal calls
        real_assert(path, phase=phase)
        calls += 1
        candidate = pathlib.Path(path)
        if calls == 1 and ".rebuilding-" in candidate.name:
            with candidate.open("r+b") as handle:
                handle.write(b"not a database\x00")

    monkeypatch.setattr(jr, "_assert_stats_wal_sidecars_absent", assert_then_damage)
    with pytest.raises(Exception):
        jr.rebuild_stats_index(
            context=jr.RebuildContext(trigger="test-fixture")
        )

    assert pathlib.Path(_cctally_core.DB_PATH).read_bytes() == before, (
        "a pre-publication refusal must leave the old family live"
    )
    quarantine = _cctally_core.APP_DIR / "quarantine"
    assert not quarantine.exists() or list(quarantine.iterdir()) == [], (
        "a pre-publication refusal must not create a quarantine incident"
    )
    assert not _publication_marker(_cctally_core.APP_DIR).exists()


def test_a_successful_rebuild_records_both_verdicts_and_leaves_no_marker(ns):
    import _cctally_core
    import _cctally_journal as jr

    _seed_live_index()
    jr.rebuild_stats_index(context=jr.RebuildContext(trigger="db-rebuild"))

    record = _latest_record(_cctally_core.LOG_DIR)
    assert record["schemaVersion"] == 1
    assert record["status"] == "ok"
    assert record["trigger"] == "db-rebuild"
    assert record["binaryEpoch"] == _cctally_core.STATS_INDEX_EPOCH
    assert record["sqliteRuntimeVersion"] == sqlite3.sqlite_version
    assert record["prePublicationValidation"] == {"ok": True, "error": None}
    assert record["postPublicationValidation"] == {"ok": True, "error": None}
    # #496 S3: an in-place publish never preserves, because preservation is a
    # consequence of destroying a file and nothing is destroyed.
    assert record["publicationMechanism"] == "in_place"
    assert record["incidentPath"] is None
    assert not _publication_marker(_cctally_core.APP_DIR).exists()
    quarantine = _cctally_core.APP_DIR / "quarantine"
    assert not quarantine.exists() or list(quarantine.iterdir()) == []


def test_a_published_family_uses_rollback_journaling_without_wal(ns):
    """A published stats generation is complete in the main file with no WAL."""
    import _cctally_core
    import _cctally_journal as jr

    _seed_live_index()
    jr.rebuild_stats_index(context=jr.RebuildContext(trigger="test-fixture"))

    db = pathlib.Path(_cctally_core.DB_PATH)
    assert db.exists()
    assert not pathlib.Path(f"{db}-wal").exists()
    assert not pathlib.Path(f"{db}-shm").exists()
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        conn.close()


def test_idle_legacy_wal_holder_forces_restart_before_transition(
    ns, tmp_path
):
    """A zero WAL is not permission to convert an idle holder's generation."""
    import _cctally_core
    import _cctally_journal as jr

    _seed_live_index()
    db = pathlib.Path(_cctally_core.DB_PATH)
    ready = tmp_path / "idle-holder.ready"
    holder_script = """
import pathlib, sqlite3, sys, time
bin_dir, db, ready = sys.argv[1:]
sys.path.insert(0, bin_dir)
from _lib_dashboard_sources import codex_stats_digest
conn = sqlite3.connect(db, timeout=15)
conn.execute("PRAGMA journal_mode=WAL")
digest = codex_stats_digest(conn)
pathlib.Path(ready).write_text(digest + "\\n")
try:
    while True:
        time.sleep(0.1)
finally:
    conn.close()
    """
    holder = subprocess.Popen(
        [sys.executable, "-c", holder_script, str(BIN), str(db), str(ready)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        _await_marker(ready, holder)
        checkpoint = sqlite3.connect(str(db), timeout=15)
        try:
            assert checkpoint.execute(
                "PRAGMA wal_checkpoint(TRUNCATE)"
            ).fetchone()[0] == 0
        finally:
            checkpoint.close()

        wal = pathlib.Path(f"{db}-wal")
        shm = pathlib.Path(f"{db}-shm")
        assert wal.exists() and wal.stat().st_size == 0
        assert shm.exists() and shm.stat().st_size >= 32768
        before = {"wal": wal.stat().st_ino, "shm": shm.stat().st_ino}

        with pytest.raises(jr.JournalError, match="restart the dashboard"):
            jr.rebuild_stats_index(
                context=jr.RebuildContext(trigger="test-fixture")
            )
        after_refusal = {
            "wal": wal.stat().st_ino if wal.exists() else None,
            "shm": shm.stat().st_ino if shm.exists() else None,
        }
        assert after_refusal == before
    finally:
        holder.terminate()
        try:
            holder.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            holder.kill()
            holder.communicate(timeout=10)

    jr.rebuild_stats_index(context=jr.RebuildContext(trigger="test-fixture"))
    probe = sqlite3.connect(str(db), timeout=15)
    try:
        assert probe.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
        assert probe.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
    finally:
        probe.close()
    assert not wal.exists()
    assert not shm.exists()


def _family_bytes(db: pathlib.Path) -> dict:
    return {suffix: pathlib.Path(f"{db}{suffix}").read_bytes()
            for suffix in ("", "-journal", "-wal", "-shm")
            if pathlib.Path(f"{db}{suffix}").exists()}


def test_header_only_legacy_wal_beside_a_live_holder_refuses_publication(
    ns, tmp_path
):
    """#1100: a destination whose header alone declares WAL (no -wal or
    -shm) is still the legacy family; the WAL-header check now reads it
    through the AD19 child, and publication must refuse beside a live holder
    before touching it. Detects: legacy detection lost on the publication
    path when only the header carries it, which would convert a family an
    older process still has open.

    The publication step is called directly: through `rebuild_stats_index`
    the destination's earlier read-only SQLite opens (the derivation-state
    and selector reads) already materialize -wal/-shm on a WAL-header file,
    so there the sidecar leg decides, not the header."""
    import _cctally_core
    import _cctally_journal as jr

    _seed_live_index()
    db = pathlib.Path(_cctally_core.DB_PATH)
    scratch = tmp_path / "scratch.db"
    scratch.write_bytes(db.read_bytes())
    conn = sqlite3.connect(str(db))
    try:
        assert conn.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
    finally:
        conn.close()
    before = _family_bytes(db)
    assert set(before) == {""} and before[""][18:20] == b"\x02\x02"
    ready = tmp_path / "header-holder.ready"
    holder = subprocess.Popen(
        [sys.executable, "-c",
         "import pathlib, sys, time\n"
         "handle = open(sys.argv[1], 'rb')\n"
         "pathlib.Path(sys.argv[2]).write_text('held\\n')\n"
         "while True:\n"
         "    time.sleep(0.1)\n",
         str(db), str(ready)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        _await_marker(ready, holder)
        with pytest.raises(jr.JournalError,
                           match="rollback-journal transition declined"):
            jr._publish_rebuilt_stats_index(
                scratch=scratch, destination=db, preserve_existing=True,
                context=jr.RebuildContext(trigger="test-fixture"),
                high_water=None, record={})
        assert _family_bytes(db) == before
        assert not _publication_marker(_cctally_core.APP_DIR).exists()
    finally:
        holder.terminate()
        try:
            holder.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            holder.kill()
            holder.communicate(timeout=10)


def test_unreadable_destination_header_refuses_publication_untouched(
    ns, monkeypatch
):
    """#1100: when the AD19 child cannot read the destination's header,
    publication cannot tell a legacy WAL family from a rollback index, so it
    refuses with the typed refusal before Phase 1. Detects: a publication
    that proceeds (and may convert a live legacy family) when it cannot tell
    the format, or one that leaves a marker or record owing a verdict."""
    import _cctally_core
    import _cctally_journal as jr
    import _cctally_store
    import _cctally_store_access

    _seed_live_index()
    db = pathlib.Path(_cctally_core.DB_PATH)
    before = _family_bytes(db)
    records = _rebuild_records(_cctally_core.LOG_DIR)
    checked = []
    real_check = _cctally_store._stats_legacy_wal_family_present

    def recording_check(path):
        checked.append(pathlib.Path(path))
        return real_check(path)

    monkeypatch.setattr(_cctally_store, "_stats_legacy_wal_family_present",
                        recording_check)
    monkeypatch.setattr(_cctally_store_access, "_run_header_probe",
                        lambda path, *a, **kw: None)
    with pytest.raises(_cctally_core.StoreUnavailable) as info:
        jr.rebuild_stats_index(
            context=jr.RebuildContext(trigger="test-fixture"))
    assert _cctally_core.store_refusal_text(info.value) == (
        "stats.db could not be read")
    assert checked and checked[-1] == db, (
        "the refusal did not come from the destination's legacy-WAL check")
    assert _family_bytes(db) == before
    assert not _publication_marker(_cctally_core.APP_DIR).exists()
    assert _rebuild_records(_cctally_core.LOG_DIR) == records


def test_a_failed_post_publication_verdict_is_durable_and_refuses_the_next_open(
    ns,
):
    """The verdict has to outlive the process that reached it.

    After `os.replace` no scratch remains, so interrupted recovery cannot fire,
    and an epoch-current index returns from `open_db` without validation. A
    raise alone would therefore leave a known-bad index accepted by every later
    command.
    """
    import _cctally_core
    import _cctally_journal as jr

    _seed_live_index()
    real_validate = jr._validate_rebuilt_stats_index

    def fail_on_the_destination(conn, high_water):
        real_validate(conn, high_water)
        if ".rebuilding-" not in _main_file_of(conn).name:
            raise jr.JournalError("injected post-publication validation failure")

    jr._validate_rebuilt_stats_index = fail_on_the_destination
    try:
        with pytest.raises(jr.JournalError, match="injected post-publication"):
            jr.rebuild_stats_index(
                context=jr.RebuildContext(trigger="db-rebuild")
            )
    finally:
        jr._validate_rebuilt_stats_index = real_validate

    marker_path = _publication_marker(_cctally_core.APP_DIR)
    marker = json.loads(marker_path.read_text())
    assert marker["status"] == "failed"
    assert marker["mechanism"] == "in_place"
    record_path = marker["recordPath"]
    record = json.loads(pathlib.Path(record_path).read_text())
    assert record["status"] == "failed"
    assert record["postPublicationValidation"]["ok"] is False
    assert "injected post-publication" in record["postPublicationValidation"]["error"]

    # A REAL second open, not an inspection of the marker.
    import _cctally_db

    with pytest.raises(_cctally_db.StatsPublicationFailedError) as caught:
        _cctally_core.open_db()
    message = str(caught.value)
    assert record_path in message
    # An in-place publication preserves nothing, so the message must not send a
    # user whose index is already known bad to a directory that was never
    # created. It must still say what to do.
    quarantine = pathlib.Path(_cctally_core.APP_DIR) / "quarantine"
    assert not quarantine.exists() or list(quarantine.iterdir()) == []
    assert "quarantine" not in message, message
    assert "db rebuild --db stats" in message


# ==========================================================================
# F1 — the crash-point map, driven through real process kills
# ==========================================================================

def _isolated_env(tmp_path: pathlib.Path) -> dict:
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


def _record_usage(env: dict) -> subprocess.CompletedProcess:
    now = int(time.time())
    return subprocess.run(
        [
            sys.executable, str(CCTALLY), "record-usage",
            "--percent", "7",
            "--resets-at", str(now + 3 * 86400),
            "--five-hour-percent", "11",
            "--five-hour-resets-at", str(now + 3600),
        ],
        env=env, capture_output=True, text=True, timeout=120,
    )


def _seed_cli(env: dict) -> pathlib.Path:
    result = _record_usage(env)
    assert result.returncode == 0, result.stderr
    db = pathlib.Path(env["CCTALLY_DATA_DIR"]) / "stats.db"
    assert db.exists()
    return db


def _kill_rebuild_at(
    env: dict, tmp_path: pathlib.Path, point: str, *, argv=None
) -> None:
    marker = tmp_path / f"{point}.pid"
    child_env = dict(env)
    child_env.update(
        {
            "CCTALLY_TEST_STATS_REBUILD_PAUSE_AT": point,
            "CCTALLY_TEST_STATS_REBUILD_MARKER": str(marker),
        }
    )
    rebuild = subprocess.Popen(
        argv or [sys.executable, str(CCTALLY), "db", "rebuild", "--db", "stats"],
        env=child_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        _await_marker(marker, rebuild)
        os.kill(rebuild.pid, signal.SIGKILL)
        rebuild.communicate(timeout=30)
    finally:
        if rebuild.poll() is None:
            os.kill(rebuild.pid, signal.SIGKILL)
            rebuild.wait(timeout=30)
    assert rebuild.returncode == -signal.SIGKILL


def _stamp_rows(db: pathlib.Path) -> list:
    """The record paths the destination's publication stamp names."""
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        return [
            str(row[0])
            for row in conn.execute(
                "SELECT record_path FROM stats_publication_stamp"
            )
        ]
    finally:
        conn.close()


def _desynchronize_the_live_cursor(db: pathlib.Path) -> None:
    """Make the live index disagree with the pinned journal high-water.

    Nothing on the ordinary open path notices, because the file carries the
    current epoch and `open_db`'s zero-DDL fast path returns it unvalidated.
    Only a publication verdict that actually validates the destination catches
    it, so this is what separates "the marker was resolved" from "the marker
    was discarded" observably.
    """
    raw = sqlite3.connect(str(db))
    try:
        raw.execute("UPDATE journal_cursor SET offset = offset + 1 WHERE id = 1")
        raw.commit()
    finally:
        raw.close()


def test_a_kill_between_the_commit_and_the_verdict_is_resolved_by_the_next_open(
    tmp_path,
):
    """#496 S3 §5, crash point "after commit before the verdict".

    An in-place publish leaves its scratch on disk until the verdict settles,
    so BOTH artifacts are present: a `.rebuilding-*` family that artifact-first
    recovery classifies first, and a pending marker whose publication is
    already live. The `scratchPath` proxy reads that state as "this run never
    replaced anything" and discards the marker, which accepts the published
    bytes without ever validating them. The stamp names the marker's record, so
    the verdict is still owed and must be rendered.
    """
    env = _isolated_env(tmp_path)
    db = _seed_cli(env)
    _kill_rebuild_at(env, tmp_path, "rebuild_after_publication_replace")

    scratches = sorted(db.parent.glob("stats.db.rebuilding-*"))
    assert scratches, (
        "an in-place publish does not consume its scratch, so the state this "
        "crash point produces carries both artifacts"
    )
    publication = db.parent / "stats.db.publication"
    state = json.loads(publication.read_text())
    assert state["status"] == "pending"
    assert state["mechanism"] == "in_place"
    record = json.loads(pathlib.Path(state["recordPath"]).read_text())
    assert record["status"] == "pending"
    assert _stamp_rows(db) == [state["recordPath"]], (
        "the publication committed, so its stamp is in the live bytes"
    )

    _desynchronize_the_live_cursor(db)

    result = _record_usage(env)
    assert result.returncode != 0, (
        "the owed verdict must be rendered against the live bytes, not "
        "discarded because a scratch happens to survive an in-place publish"
    )
    resolved = json.loads(publication.read_text())
    assert resolved["status"] == "failed"
    settled = json.loads(pathlib.Path(state["recordPath"]).read_text())
    assert settled["status"] == "failed"
    assert settled["postPublicationValidation"]["ok"] is False


def test_a_kill_before_replace_lets_interrupted_recovery_win(tmp_path):
    """#496 S3 §5, crash point "after the marker before commit".

    A scratch artifact still takes precedence, and clears the stale marker.
    Both discriminators agree here — the scratch exists AND the stamp does not
    name this record — so this is a regression guard rather than the case that
    separates them.
    """
    env = _isolated_env(tmp_path)
    db = _seed_cli(env)
    _kill_rebuild_at(env, tmp_path, "rebuild_before_cutover")

    assert sorted(db.parent.glob("stats.db.rebuilding-*")), (
        "the kill must leave the scratch artifact this branch is gated on"
    )
    publication = db.parent / "stats.db.publication"
    state = json.loads(publication.read_text())
    assert state["status"] == "pending"
    assert state["mechanism"] == "in_place"
    assert state["recordPath"] not in _stamp_rows(db), (
        "the transaction rolled back, so nothing may name this record"
    )

    result = _record_usage(env)
    assert result.returncode == 0, result.stderr
    assert sorted(db.parent.glob("stats.db.rebuilding-*")) == []
    assert not publication.exists()
    probe = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        assert probe.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        probe.close()


# ==========================================================================
# #949 — a replace publication stamps its scratch before the swap
# ==========================================================================

def _remove_stats_family(db: pathlib.Path) -> None:
    for suffix in ("", "-journal", "-wal", "-shm"):
        member = pathlib.Path(str(db) + suffix)
        if member.exists():
            member.unlink()


def _wal_sidecars(db: pathlib.Path) -> list:
    return sorted(
        p.name for p in db.parent.iterdir()
        if p.name.startswith(db.name)
        and (p.name.endswith("-wal") or p.name.endswith("-shm"))
    )


def _identity_of(path) -> tuple:
    """(stamp record paths, (stamp record, stamped_at), selector identity)."""
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        stamp = conn.execute(
            "SELECT record_path, stamped_at_utc FROM stats_publication_stamp"
        ).fetchall()
        selector = conn.execute(
            "SELECT generation_record_path, generation_stamped_at_utc "
            "FROM journal_selector_state"
        ).fetchall()
    finally:
        conn.close()
    return [tuple(r) for r in stamp], [tuple(r) for r in selector]


#: A child that runs the live rebuild WITHOUT derivation completion. `db
#: rebuild` completes derivation first, and with no trusted derivation state in
#: front of it (the destination is missing) completion publishes its own
#: predecessor scratch into a separate target by replacement, so the replace
#: seams would stop that publication instead of the live one under test. The
#: child holds what `db rebuild` holds: maintenance EXCLUSIVE and the
#: `maintenance-rebuild` write scope.
_LIVE_REBUILD_CHILD = (
    "import fcntl, importlib.util, os, sys\n"
    "from importlib.machinery import SourceFileLoader\n"
    "sys.path.insert(0, sys.argv[1])\n"
    "loader = SourceFileLoader('cctally', sys.argv[2])\n"
    "spec = importlib.util.spec_from_loader('cctally', loader)\n"
    "module = importlib.util.module_from_spec(spec)\n"
    "sys.modules['cctally'] = module\n"
    "loader.exec_module(module)\n"
    "sys.modules['_cctally_core'].establish_script_owner()\n"
    "import _cctally_core, _cctally_journal as jr, _cctally_store\n"
    "fd = os.open(str(_cctally_core.STATS_LOCK_MAINTENANCE_PATH),\n"
    "             os.O_RDWR | os.O_CREAT, 0o600)\n"
    "fcntl.flock(fd, fcntl.LOCK_EX)\n"
    "_cctally_core.note_stats_maintenance_acquired()\n"
    "with _cctally_store.stats_write_scope('maintenance-rebuild'):\n"
    "    jr.rebuild_stats_index(\n"
    "        context=jr.RebuildContext(trigger='db-rebuild'))\n"
)
_LIVE_REBUILD_ARGV = [
    sys.executable, "-c", _LIVE_REBUILD_CHILD, str(BIN), str(CCTALLY)]


def _db_rebuild(env: dict) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(CCTALLY), "db", "rebuild", "--db", "stats"],
        env=env, capture_output=True, text=True, timeout=300,
    )


def test_a_kill_after_the_replace_swap_owes_a_verdict_on_the_stamped_bytes(
    tmp_path,
):
    """#949, crash point after the swap (`rebuild_after_publication_replace`
    on the replace mechanism).

    Detects a replace publication that leaves the live bytes without its own
    identity: the scratch is consumed, so the destination's verdict is owed,
    and the bytes now live already carry the stamp and the selector identity of
    this record. The next open renders and clears the verdict; the following
    in-place rebuild accepts the replace's stamp as its predecessor.
    """
    env = _isolated_env(tmp_path)
    db = _seed_cli(env)
    _remove_stats_family(db)
    _kill_rebuild_at(
        env, tmp_path, "rebuild_after_publication_replace", argv=_LIVE_REBUILD_ARGV)

    publication = db.parent / "stats.db.publication"
    state = json.loads(publication.read_text())
    assert state["status"] == "pending"
    assert state["mechanism"] == "replace"
    assert not pathlib.Path(state["scratchPath"]).exists(), (
        "os.replace consumed the scratch"
    )
    stamp, selector = _identity_of(db)
    assert [row[0] for row in stamp] == [state["recordPath"]]
    assert selector == stamp
    assert _wal_sidecars(db) == []

    result = _record_usage(env)
    assert result.returncode == 0, result.stderr
    assert not publication.exists()

    rebuilt = _db_rebuild(env)
    assert rebuilt.returncode == 0, rebuilt.stderr
    after, after_selector = _identity_of(db)
    assert len(after) == 1 and after_selector == after
    assert after[0][0] != state["recordPath"], "a new publication stamped it"
    assert _wal_sidecars(db) == []


# ==========================================================================
# F1 — a scratch from a LATER run must not discard an earlier run's verdict
# ==========================================================================

class _SimulatedCrash(Exception):
    """Stops a rebuild exactly where a SIGKILL would, in-process."""


def _die_at(jr, point: str):
    """Replace the rebuild's pause seam with one that raises at ``point``."""
    real_pause = jr._stats_rebuild_test_pause

    def pause(reached: str) -> None:
        if reached == point:
            raise _SimulatedCrash(reached)
        real_pause(reached)

    return real_pause, pause


def test_a_later_scratch_must_not_discard_an_earlier_pending_verdict(ns):
    """#496 S1 F1. A crashed rebuild releases its flock, so a scratch on disk
    can belong to a LATER run than the pending marker beside it.

    Run A dies between `os.replace` and the verdict, leaving a pending marker
    and no scratch. Run B then dies during its fold, leaving a scratch and no
    incident. Discarding A's marker because B's scratch exists accepts A's
    published index without ever validating it, which is exactly the
    silent-acceptance class the publication transaction exists to close.
    """
    import _cctally_core
    import _cctally_db
    import _cctally_journal as jr

    _seed_live_index()
    db = pathlib.Path(_cctally_core.DB_PATH)

    real_pause, dying_pause = _die_at(jr, "rebuild_after_publication_replace")
    jr._stats_rebuild_test_pause = dying_pause
    try:
        with pytest.raises(_SimulatedCrash):
            jr.rebuild_stats_index(
                context=jr.RebuildContext(trigger="db-rebuild")
            )
    finally:
        jr._stats_rebuild_test_pause = real_pause

    marker_path = _publication_marker(_cctally_core.APP_DIR)
    run_a = json.loads(marker_path.read_text())
    assert run_a["status"] == "pending"
    # #496 S3: an in-place publish attaches its scratch read-only, so run A's
    # own scratch survives its commit too. Removing it here isolates the
    # property under test — a scratch belonging to a STRICTLY LATER run — from
    # the crash point covered by
    # `test_a_kill_between_the_commit_and_the_verdict_is_resolved_by_the_next_open`.
    for stale in sorted(db.parent.glob("stats.db.rebuilding-*")):
        stale.unlink()

    # What run A published is bad. Nothing on the ordinary open path notices:
    # the file carries the current epoch, so `open_db`'s zero-DDL fast path
    # returns it, and no scratch of run A's own remains.
    raw = sqlite3.connect(str(db))
    try:
        raw.execute("UPDATE journal_cursor SET offset = offset + 1 WHERE id = 1")
        raw.commit()
    finally:
        raw.close()

    # Run B: started later, died during its fold, left only a scratch. The
    # stamp is well past run A's incident so it cannot be read as evidence of
    # the legacy quarantine-before-build shape.
    stamp = (
        dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=10)
    ).strftime("%Y%m%dT%H%M%S_%f")
    (db.parent / f"stats.db.rebuilding-{stamp}").write_bytes(b"")

    with pytest.raises(_cctally_db.StatsPublicationFailedError) as caught:
        _cctally_core.open_db()

    resolved = json.loads(marker_path.read_text())
    assert resolved["status"] == "failed"
    assert resolved["recordPath"] in str(caught.value)
    record = json.loads(pathlib.Path(resolved["recordPath"]).read_text())
    assert record["status"] == "failed"
    assert record["postPublicationValidation"]["ok"] is False
    assert sorted(db.parent.glob("stats.db.rebuilding-*")) == [], (
        "the stale scratch is still reclaimed"
    )


def _age_quarantine_incidents(app_dir: pathlib.Path, minutes: int) -> None:
    """Restamp every existing incident directory ``minutes`` into the past.

    `_has_completed_stats_quarantine_incident` matches a scratch to an incident
    only when the scratch was created within five minutes AFTER it, which is
    what separates the legacy quarantine-before-build interruption from a Task A
    orphan. Ageing the incidents states the ordinary case — the next rebuild
    starts well after the previous one finished — without which the recovery
    path would rebuild instead of reaching the marker branch under test.
    """
    stamp = (
        dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=minutes)
    ).strftime("%Y%m%dT%H%M%S_%f")
    quarantine = app_dir / "quarantine"
    if not quarantine.is_dir():
        # #496 S3: an in-place publish never preserves, so a run that published
        # into a readable destination leaves no incident to restamp.
        return
    for incident in sorted(quarantine.iterdir()):
        incident.rename(incident.with_name(f"stats.db-{stamp}"))


def test_a_later_publication_must_not_destroy_an_earlier_owed_verdict(ns):
    """#496 S1 F1. A pre-commit failure must restore the carried verdict.

    Run A dies after publishing but before its verdict and the live generation
    is then made invalid. Run B settles that owed verdict, writes its own marker,
    and dies before changing the live database. Its pre-commit cleanup may
    reclaim its scratch, but must restore run A's failed marker rather than
    accepting the invalid generation.
    """
    import _cctally_core
    import _cctally_db
    import _cctally_journal as jr

    _seed_live_index()
    db = pathlib.Path(_cctally_core.DB_PATH)
    marker_path = _publication_marker(_cctally_core.APP_DIR)

    real_pause, dying_pause = _die_at(jr, "rebuild_after_publication_replace")
    jr._stats_rebuild_test_pause = dying_pause
    try:
        with pytest.raises(_SimulatedCrash):
            jr.rebuild_stats_index(
                context=jr.RebuildContext(trigger="db-rebuild")
            )
    finally:
        jr._stats_rebuild_test_pause = real_pause

    run_a = json.loads(marker_path.read_text())
    assert run_a["status"] == "pending"
    run_a_record = run_a["recordPath"]
    run_a_scratch = pathlib.Path(run_a["scratchPath"])

    # What run A published is invalid. Nothing on the ordinary open path
    # notices: the file carries the current epoch, so `open_db`'s zero-DDL fast
    # path returns it, and `os.replace` consumed run A's scratch.
    raw = sqlite3.connect(str(db))
    try:
        raw.execute("UPDATE journal_cursor SET offset = offset + 1 WHERE id = 1")
        raw.commit()
    finally:
        raw.close()
    _age_quarantine_incidents(_cctally_core.APP_DIR, 10)

    real_pause, dying_pause = _die_at(jr, "rebuild_before_cutover")
    jr._stats_rebuild_test_pause = dying_pause
    try:
        with pytest.raises(_SimulatedCrash):
            jr.rebuild_stats_index(
                context=jr.RebuildContext(trigger="db-rebuild")
            )
    finally:
        jr._stats_rebuild_test_pause = real_pause

    assert sorted(db.parent.glob("stats.db.rebuilding-*")) == [run_a_scratch], (
        "run B's scratch must be reclaimed while run A's evidence remains"
    )
    restored = json.loads(marker_path.read_text())
    assert restored["recordPath"] == run_a_record
    assert restored["status"] == "failed"

    with pytest.raises(_cctally_db.StatsPublicationFailedError) as caught:
        _cctally_core.open_db()
    assert run_a_record in str(caught.value), (
        "the verdict run A owed must survive run B, and must name run A's record"
    )
    record = json.loads(pathlib.Path(run_a_record).read_text())
    assert record["status"] == "failed"
    assert record["postPublicationValidation"]["ok"] is False


# ==========================================================================
# #496 S3 §5 — which discriminator, and the three states it resolves to
# ==========================================================================

def _fake_scratch(db: pathlib.Path) -> pathlib.Path:
    scratch = db.with_name(f"{db.name}.rebuilding-20260805T120000_000000")
    scratch.write_bytes(b"")
    return scratch


def test_an_unreadable_stamp_never_discards_a_pending_in_place_marker(
    ns, monkeypatch
):
    """#496 S3 §5. The three states must stay three.

    Collapsing INDETERMINATE into PROVEN_PREDECESSOR discards a verdict owed on
    bytes that may well be live; collapsing it into MATCH condemns an index on
    no evidence. Only a stamp that was READ and names another record discards.
    """
    import _cctally_core
    import _cctally_journal as jr
    import _cctally_store as st

    _seed_live_index()
    db = pathlib.Path(_cctally_core.DB_PATH)
    record_path = "/nonexistent/stats-rebuild-run-a.json"
    jr._write_publication_marker(
        db, record_path, started_at="2026-08-05T12:00:00Z",
        scratch_path=str(_fake_scratch(db)), mechanism="in_place",
    )

    monkeypatch.setattr(
        jr, "read_publication_stamp",
        lambda *_a, **_k: sqlite3.DatabaseError(
            "database disk image is malformed"
        ),
    )
    assert st._pending_stats_publication_never_replaced(db) is False, (
        "an unreadable stamp proves nothing and must not discard the marker"
    )

    monkeypatch.setattr(jr, "read_publication_stamp", lambda *_a, **_k: None)
    assert st._pending_stats_publication_never_replaced(db) is True

    monkeypatch.setattr(
        jr, "read_publication_stamp",
        lambda *_a, **_k: [{"record_path": record_path}],
    )
    assert st._pending_stats_publication_never_replaced(db) is False


def test_replace_marker_without_scratch_owes_one_shared_fail_closed_verdict(ns):
    """No scratch is not proof that a replace publication stayed predecessor."""
    import _cctally_core
    import _cctally_journal as jr
    import _cctally_store as st

    _seed_live_index()
    db = pathlib.Path(_cctally_core.DB_PATH)
    jr._write_publication_marker(
        db,
        "/nonexistent/stats-rebuild-no-scratch.json",
        started_at="2026-08-05T12:00:00Z",
        scratch_path="",
        mechanism="replace",
    )
    state = jr._read_publication_marker(db)

    assert jr._pending_publication_owes_nothing(db, state) is False
    assert st._pending_stats_publication_never_replaced(db) is False


def test_a_crash_publishing_into_a_pre_stamp_epoch_discards_the_marker(ns):
    """#496 S3 §5, the upgrade path.

    The first 1008 binary publishes into a readable epoch-1007 index, which has
    no `stats_publication_stamp` table at all. Reading that absence as a failed
    query — INDETERMINATE — would resolve the marker instead of discarding it,
    the validation would fail on the epoch, and an interrupted upgrade rebuild
    would condemn a perfectly healthy index. The destination's epoch settles it
    instead: a committed publication always leaves the current epoch behind, so
    any other epoch proves this publication never committed.
    """
    import _cctally_core
    import _cctally_journal as jr
    import _cctally_store as st

    _seed_live_index()
    db = pathlib.Path(_cctally_core.DB_PATH)
    raw = sqlite3.connect(str(db))
    try:
        raw.execute("DROP TABLE stats_publication_stamp")
        raw.execute("PRAGMA user_version=1007")
        raw.commit()
    finally:
        raw.close()

    jr._write_publication_marker(
        db, "/nonexistent/stats-rebuild-upgrade.json",
        started_at="2026-08-05T12:00:00Z",
        scratch_path=str(_fake_scratch(db)), mechanism="in_place",
    )
    assert jr.read_publication_stamp(db) is None
    assert st._pending_stats_publication_never_replaced(db) is True


# ==========================================================================
# F2 — the WAL capture is scoped to stats, and never breaks a heal
# ==========================================================================

def test_a_classified_cache_corruption_records_skipped_not_stats(ns):
    """#496 S1 F2. The evidence directory is a stats-only artifact.

    Retention for `logs/stats.db-corruption-forensics-<ts>/` is handed to S6;
    nobody owns retention for a cache or conversations family, whose WAL is
    not bounded by stats.db's 16 MiB `journal_size_limit` and has been observed
    above 256 MiB under a multi-agent hook storm (#297).
    """
    import _cctally_core
    import _cctally_db

    _cctally_core.APP_DIR.mkdir(parents=True, exist_ok=True)
    cache = pathlib.Path(_cctally_core.APP_DIR) / "cache.db"
    cache.write_bytes(b"not a database\x00" + b"\x00" * 4080)
    pathlib.Path(f"{cache}-wal").write_bytes(b"\x00" * 4096)

    bundle_path = _cctally_db.write_corruption_forensics(
        cache,
        db_label="cache",
        trigger_origin="cache-open",
        trigger_exception=sqlite3.DatabaseError(
            "database disk image is malformed"
        ),
    )
    bundle = json.loads(pathlib.Path(bundle_path).read_text())

    assert bundle["walEvidence"]["disposition"] == "skipped_not_stats"
    assert bundle["walEvidence"]["path"] is None
    assert _evidence_dirs(_cctally_core.LOG_DIR) == []


def test_the_publisher_refuses_a_scratch_at_the_wrong_index_epoch(ns, tmp_path):
    """`read_publication_stamp`'s short-circuit rests on the claim that a
    committed publication always leaves the destination at THIS binary's epoch.

    The publisher stamped `main.user_version` from `PRAGMA src.user_version`
    on trust. Upstream validation does guarantee they are equal; asserting it
    here converts that argument into an invariant.
    """
    import _cctally_core
    import _cctally_journal as jr

    scratch = tmp_path / "wrong-epoch-scratch.db"
    src = sqlite3.connect(str(scratch))
    try:
        src.execute("CREATE TABLE t (id INTEGER PRIMARY KEY)")
        src.execute(
            f"PRAGMA user_version = {_cctally_core.STATS_INDEX_EPOCH - 1}"
        )
        src.commit()
    finally:
        src.close()

    dest = tmp_path / "destination.db"
    conn = sqlite3.connect(str(dest))
    try:
        conn.execute("PRAGMA foreign_keys = 0")
        with pytest.raises(jr.JournalError, match="index epoch"):
            jr._publish_generation_in_place(
                conn,
                scratch,
                record_path="/nonexistent/record.json",
                started_at="2026-08-05T12:00:00Z",
            )
        assert int(
            conn.execute("PRAGMA main.user_version").fetchone()[0]
        ) == 0, "the refused publication must not have stamped the destination"
    finally:
        conn.close()


def test_a_third_crashed_run_must_not_drop_a_carried_verdict(ns):
    """#496 S1 F1. The carry must be transitive.

    Run A publishes an invalid index and dies before validating it. Run B
    settles A to `failed`, carries that verdict forward in its own marker, and
    dies before its own `os.replace` — so B's scratch is still on disk. Run C
    then reaches `_settle_prior_publication_verdict` and finds a pending marker
    whose OWN scratch still exists, which means B replaced nothing and owes
    nothing about the live bytes.

    Returning `None` there is right about B and wrong about A: it drops the
    verdict B was carrying, and the next opener removes the marker and connects
    to A's never-validated index. The carried block must pass through.
    """
    import _cctally_core
    import _cctally_journal as jr

    _seed_live_index()
    db = pathlib.Path(_cctally_core.DB_PATH)

    # Run B's scratch, still on disk because B died before its `os.replace`.
    live_scratch = db.with_name(f"{db.name}.rebuilding-20260805T120000_000000")
    live_scratch.write_bytes(b"")

    run_a_verdict = {
        "schemaVersion": 1,
        "status": "failed",
        "recordPath": "/nonexistent/stats-rebuild-run-a.json",
        "error": "integrity_check reported: database disk image is malformed",
    }
    jr._write_publication_marker(
        db,
        "/nonexistent/stats-rebuild-run-b.json",
        started_at="2026-08-05T12:00:00Z",
        scratch_path=str(live_scratch),
        prior=run_a_verdict,
    )

    carried = jr._settle_prior_publication_verdict(db)

    assert carried is not None, (
        "run A's verdict was dropped: a pending marker whose own scratch "
        "survives still carries an older run's failure"
    )
    assert carried["status"] == "failed"
    assert carried["error"] == run_a_verdict["error"]
    assert carried["recordPath"] == run_a_verdict["recordPath"]
