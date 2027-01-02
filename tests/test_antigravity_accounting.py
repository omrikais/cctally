"""#1144 S1 physical Antigravity accounting: the snapshot child and decoder.

I2 owns the F4 read-safety nodes of the child, the F14 decoder half and the
F2 real-layout time node (spec §6.3, §6.4, §8).  I3 and I4 extend this
module with the ledger, ingest and contention nodes.

Every producer store here is a scratch copy or a synthetic store built from
the S0 encoders (``bin/build-antigravity-fixtures.py``); the committed corpus
is never written.  Producer stores that a live SQLite writer holds are read
only through the child, which copies them; a "producer" a case corrupts or
pauses is a byte copy, never a file this process holds locks on.
"""
from __future__ import annotations

import ast
import dataclasses
import datetime as dt
import hashlib
import heapq
import importlib
import importlib.util
import json
import os
import re
import shutil
import sqlite3
import struct
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
BIN = REPO / "bin"
CORPUS = REPO / "tests/fixtures/antigravity/v1"
if str(BIN) not in sys.path:
    sys.path.insert(0, str(BIN))

import _lib_antigravity_snapshot as snap  # noqa: E402
import _lib_antigravity_wire as wire  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "build_antigravity_fixtures_for_accounting", BIN / "build-antigravity-fixtures.py")
B = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(B)

MANIFEST = json.loads((CORPUS / "manifest.json").read_text(encoding="utf-8"))
WAL_CID = "00000000-0000-4000-8000-000000000014"
NOW = dt.datetime(2026, 12, 7, tzinfo=dt.timezone.utc)
ORDER = "<" if sys.byteorder == "little" else ">"


def corpus(scenario: str, key: str) -> Path:
    return CORPUS / MANIFEST["scenarios"][scenario]["artifacts"][key]


# ── encoders (S0 builder primitives) ──────────────────────────────────────

def ts(seconds: int, nanos: "int | None" = None) -> bytes:
    return B.number(1, seconds) + (B.number(2, nanos) if nanos is not None else b"")


def gen_blob(*, primary=None, retries=(), step=None, step_form="len", stamp=None,
             container_extra=b"", model="gemini-3.6-flash", model_id=940) -> bytes:
    chat = B.number(3, model_id)
    if primary is not None:
        chat += B.message(4, primary)
    if stamp is not None or container_extra:
        chat += B.message(9, (B.message(4, stamp) if stamp is not None else b"") + container_extra)
    for retry in retries:
        chat += B.message(17, B.message(2, retry))
    if model is not None:
        chat += B.string(19, model)
    envelope = B.message(1, chat)
    if step is not None:
        envelope += B.message(2, B.varint(step)) if step_form == "len" else B.number(2, step)
    return envelope


def step_meta(stamp: bytes, *usages: bytes) -> bytes:
    return B.message(1, stamp) + B.number(3, 2) + b"".join(B.message(9, u) for u in usages)


def make_store(path: Path, generations, steps=(), *, schema=None, user_version=1,
               trajectory=True) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db:
        db.execute(f"PRAGMA user_version = {user_version}")
        db.executescript(schema or B.CONVERSATION_SCHEMA)
        for idx, blob in generations:
            db.execute("INSERT INTO gen_metadata (idx, data) VALUES (?, ?)", (idx, blob))
        for idx, meta, *kind in steps:      # ``kind``: an optional ``step_type``
            db.execute("INSERT INTO steps (idx, metadata) VALUES (?, ?)", (idx, meta))
            if kind:
                db.execute("UPDATE steps SET step_type = ? WHERE idx = ?", (*kind, idx))
        if trajectory and schema is None:
            db.execute("INSERT INTO trajectory_metadata_blob (data) VALUES (?)",
                       (B.trajectory_metadata(B.WORKSPACE),))
        db.commit()
    return path


def decode(path: Path) -> wire.DecodedStore:
    with closing(sqlite3.connect(path)) as conn:
        return wire.decode_store(conn, now_utc=NOW)


def by_slot(decoded):
    return {(r.record_kind, r.record_position, r.usage_slot): r for r in decoded.records}


# ── WAL producers ─────────────────────────────────────────────────────────

class LiveStore:
    """A real SQLite writer over a scratch copy of the corpus WAL base DB,
    auto-checkpoint off, as the F4 writer (spec §8 notes)."""

    def __init__(self, directory: Path):
        directory.mkdir(parents=True, exist_ok=True)
        self.path = directory / f"{WAL_CID}.db"
        shutil.copyfile(corpus("wal", "base-db"), self.path)
        self.conn = sqlite3.connect(self.path)
        self.conn.execute("PRAGMA wal_autocheckpoint=0")

    def commit(self, idx: int, response_id: str) -> None:
        blob = gen_blob(primary=B.usage(response_id), stamp=ts(B.BASE_TIME + idx))
        self.conn.execute("INSERT INTO gen_metadata VALUES (?, ?, ?)", (idx, blob, len(blob)))
        self.conn.commit()

    def side(self, suffix: str) -> Path:
        return Path(f"{self.path}{suffix}")

    def snapshot(self, directory: Path, sides=("", "-wal", "-shm")) -> Path:
        directory.mkdir(parents=True, exist_ok=True)
        target = directory / self.path.name
        for suffix in sides:
            if self.side(suffix).exists():
                shutil.copyfile(self.side(suffix), f"{target}{suffix}")
        return target

    def close(self) -> None:
        self.conn.close()


def side(db: Path, suffix: str) -> Path:
    return Path(f"{db}{suffix}")


def paused_producer(tmp_path: Path):
    """A producer copy whose WAL holds commits A and B while its wal-index
    still publishes A (spec §6.3 step 5).  Returns (db, shm_a, shm_b)."""
    live = LiveStore(tmp_path / "live")
    live.commit(12, "paused-a")
    db = live.snapshot(tmp_path / "home/.gemini/antigravity/conversations")
    shm_a = side(db, "-shm").read_bytes()
    live.commit(13, "paused-b")
    wal_b, shm_b = live.side("-wal").read_bytes(), live.side("-shm").read_bytes()
    wal_a = side(db, "-wal").read_bytes()
    assert wal_b.startswith(wal_a) and len(wal_b) > len(wal_a), "validity: B appends to A"
    side(db, "-wal").write_bytes(wal_b)
    side(db, "-shm").write_bytes(shm_a)
    live.close()
    return db, shm_a, shm_b


def rewrite_index(shm: Path, **changes) -> None:
    """Rewrite both wal-index header copies with a valid header checksum."""
    raw = bytearray(shm.read_bytes())
    first = bytearray(raw[:48])
    if "max_frame" in changes:
        first[16:20] = struct.pack(ORDER + "I", changes["max_frame"])
    if "n_page" in changes:
        first[20:24] = struct.pack(ORDER + "I", changes["n_page"])
    if "frame_checksum" in changes:
        first[24:32] = struct.pack(ORDER + "II", *changes["frame_checksum"])
    first[40:48] = struct.pack(ORDER + "II", *snap.wal_checksum(bytes(first[:40]), 0, 0, ORDER == ">"))
    raw[0:48] = first
    raw[48:96] = first
    shm.write_bytes(bytes(raw))


def rechecksum_wal(wal: Path, big_endian: bool) -> "list[tuple[int, int]]":
    """Re-encode a WAL's checksums in the chosen byte order; returns the
    running checksum after each frame of the current generation."""
    data = bytearray(wal.read_bytes())
    page_size = int.from_bytes(data[8:12], "big")
    data[0:4] = struct.pack(">I", snap.WAL_MAGIC_BE if big_endian else snap.WAL_MAGIC_LE)
    checksum = snap.wal_checksum(bytes(data[:24]), 0, 0, big_endian)
    data[24:32] = struct.pack(">II", *checksum)
    salt, frame_size, offset, running = data[16:24], 24 + page_size, 32, []
    while offset + frame_size <= len(data) and data[offset + 8:offset + 16] == salt:
        checksum = snap.wal_checksum(bytes(data[offset:offset + 8]), *checksum, big_endian)
        checksum = snap.wal_checksum(bytes(data[offset + 24:offset + frame_size]), *checksum, big_endian)
        data[offset + 16:offset + 24] = struct.pack(">II", *checksum)
        running.append(checksum)
        offset += frame_size
    wal.write_bytes(bytes(data))
    return running


def last_frame(wal: Path) -> bytes:
    data = wal.read_bytes()
    frame_size = 24 + int.from_bytes(data[8:12], "big")
    count = (len(data) - 32) // frame_size
    return data[32 + (count - 1) * frame_size:32 + count * frame_size]


def corrupt(path: Path, offset: int) -> None:
    data = bytearray(path.read_bytes())
    data[offset] ^= 0x01
    path.write_bytes(bytes(data))


#: The child under pytest: the same file, but ``-P`` instead of ``-I``.  The
#: isolation layer (bin/_lib_test_isolation.py) refuses a ``-I`` child because
#: its write detector cannot be installed there; ``-P`` still keeps the
#: script directory off sys.path.  The production argv is pinned statically
#: in test_child_runs_isolated_and_frames_errors.
TEST_CHILD_ARGV = [sys.executable, "-P", os.path.realpath(snap.__file__)]


def run_child(request: dict, timeout_s: float = 30):
    return snap.run_child(request, timeout_s=timeout_s, argv=TEST_CHILD_ARGV)


def unit_for(db: Path, unit_id="u", **extra) -> dict:
    return {"id": unit_id, "kind": snap.KIND_DB, "path": str(db), **extra}


def response_ids(records) -> "set[str]":
    return {r["response_id"] if isinstance(r, dict) else r.response_id
            for r in records
            if (r["code"] if isinstance(r, dict) else r.code) in wire.ATTEMPT_CODES}


def scratch_dir(tmp_path: Path) -> str:
    path = tmp_path / "scratch"
    path.mkdir(mode=0o700, exist_ok=True)
    return str(path)


def old_clock(*paths: Path):
    """A clock 3 s after the newest mtime/ctime of ``paths`` (quiescent)."""
    newest = max(max(p.stat().st_mtime_ns, p.stat().st_ctime_ns) for p in paths)
    return lambda: newest + 3_000_000_000


# ── F4: endpoint admission ────────────────────────────────────────────────

@pytest.mark.parametrize("case, admitted", [
    ("published", True),
    ("damaged_frame_before_mxframe", False),
    ("commit_past_mxframe", True),
    ("npage_disagrees", False),
    ("frame_checksum_disagrees", False),
    ("big_endian_checksums", True),
    ("stale_salt_tail", True),
    ("torn_shm", False),
    ("main_page_size_disagrees", False),
])
def test_endpoint_admission_matches_index_page_count_and_checksum(
        tmp_path, case, admitted):
    """Detects silent truncation before the committed endpoint and an
    unpublished or torn endpoint admitted: each SHM-present case of spec §6.3
    step 5."""
    live = LiveStore(tmp_path / "live")
    live.commit(12, "commit-a")
    db = live.snapshot(tmp_path / "producer")
    index_a = snap.parse_index_header(side(db, "-shm").read_bytes())
    expected_ids = {"wal-base", "commit-a"}
    if case == "damaged_frame_before_mxframe":
        corrupt(side(db, "-wal"), 32 + 24 + 100)
    elif case == "commit_past_mxframe":
        live.commit(13, "commit-past")
        side(db, "-wal").write_bytes(live.side("-wal").read_bytes())
    elif case == "npage_disagrees":
        rewrite_index(side(db, "-shm"), n_page=index_a.page_count + 1)
    elif case == "frame_checksum_disagrees":
        a, b = index_a.frame_checksum
        rewrite_index(side(db, "-shm"), frame_checksum=(a ^ 1, b))
    elif case == "big_endian_checksums":
        running = rechecksum_wal(side(db, "-wal"), big_endian=True)
        rewrite_index(side(db, "-shm"), frame_checksum=running[index_a.max_frame - 1])
    elif case == "stale_salt_tail":
        frame = bytearray(last_frame(side(db, "-wal")))
        frame[8] ^= 0xFF
        with side(db, "-wal").open("ab") as handle:
            handle.write(bytes(frame))
    elif case == "torn_shm":
        corrupt(side(db, "-shm"), 48 + 16)
    elif case == "main_page_size_disagrees":
        data = bytearray(db.read_bytes())
        data[16:18] = struct.pack(">H", 8192)
        db.write_bytes(bytes(data))
    live.close()

    result = snap.process_db_unit(unit_for(db), scratch_dir(tmp_path))
    if admitted:
        assert result["outcome"] == snap.OUTCOME_ADMITTED, result
        endpoint = result["fingerprint"]["endpoint"]
        assert endpoint["kind"] == "published"
        assert endpoint["mx_frame"] == index_a.max_frame
        assert endpoint["n_page"] == index_a.page_count
        assert response_ids(result["records"]) == expected_ids
    else:
        assert result["outcome"] == wire.STORE_UNSTABLE_COPY, result
        assert result["attempts"] == snap.COPY_ATTEMPTS
        assert "records" not in result and "fingerprint" not in result
    assert os.listdir(scratch_dir(tmp_path)) == [], "every copy is deleted"


def test_zero_frame_index_and_absent_shm_endpoints(tmp_path):
    """Detects a valid zero-frame index refused or a stale WAL revived, and
    an unquiescent or same-salt-tailed WAL admitted without an SHM (§6.3
    step 5): main_only ignores stale frames of another page size; with no
    SHM only a positively quiescent WAL with a stale-salt tail is admitted."""
    scratch = scratch_dir(tmp_path)
    live = LiveStore(tmp_path / "live")
    live.commit(12, "checkpointed")
    assert live.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0
    zero = live.snapshot(tmp_path / "zero")
    assert snap.parse_index_header(side(zero, "-shm").read_bytes()).max_frame == 0, (
        "validity: TRUNCATE leaves a valid zero-frame wal-index")
    other = tmp_path / "other" / "other.db"
    other.parent.mkdir()
    with closing(sqlite3.connect(other)) as writer:
        writer.execute("PRAGMA page_size=1024")
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("CREATE TABLE t(x)")
        writer.execute("INSERT INTO t VALUES (randomblob(3000))")
        writer.commit()
        stale = side(other, "-wal").read_bytes()
    assert int.from_bytes(stale[8:12], "big") == 1024
    side(zero, "-wal").write_bytes(stale)
    result = snap.process_db_unit(unit_for(zero), scratch)
    assert result["outcome"] == snap.OUTCOME_ADMITTED, result
    assert result["fingerprint"]["endpoint"] == {"kind": "main_only"}
    assert response_ids(result["records"]) == {"wal-base", "checkpointed"}

    # No SHM.  A later commit stays in the WAL; the producer copy lacks -shm.
    live.commit(13, "wal-only")
    quiet = live.snapshot(tmp_path / "quiet", sides=("", "-wal"))
    frame = bytearray(last_frame(side(quiet, "-wal")))
    live.close()

    frame[8] ^= 0xFF  # a stale-salt tail
    with side(quiet, "-wal").open("ab") as handle:
        handle.write(bytes(frame))
    clock = old_clock(quiet, side(quiet, "-wal"))
    result = snap.process_db_unit(unit_for(quiet), scratch, clock_ns=clock)
    assert result["outcome"] == snap.OUTCOME_ADMITTED, result
    assert result["fingerprint"]["endpoint"]["kind"] == "published"
    assert result["fingerprint"]["shm"] == {"present": False}
    assert response_ids(result["records"]) == {"wal-base", "checkpointed", "wal-only"}

    recent = lambda: max(side(quiet, "-wal").stat().st_ctime_ns, quiet.stat().st_ctime_ns) + 1_000_000_000  # noqa: E731
    result = snap.process_db_unit(unit_for(quiet), scratch, clock_ns=recent)
    assert result["outcome"] == wire.STORE_ENDPOINT_UNAVAILABLE, result
    assert "records" not in result

    frame[8] ^= 0xFF  # restore the header salts: a same-salt torn tail
    frame[100] ^= 0x01
    with side(quiet, "-wal").open("ab") as handle:
        handle.write(bytes(frame))
    clock = old_clock(quiet, side(quiet, "-wal"))
    result = snap.process_db_unit(unit_for(quiet), scratch, clock_ns=clock)
    assert result["outcome"] == wire.STORE_ENDPOINT_UNAVAILABLE, result
    assert os.listdir(scratch) == []


# ── F4: the stable probe and mirror cursors ───────────────────────────────

def test_fast_path_probe_requires_stable_descriptor_identity(tmp_path):
    """Detects a swapped path or a changed header reported ``unchanged``
    and a rewritten mirror prefix resumed from a stale cursor (§6.3 steps
    3 and 7)."""
    scratch = scratch_dir(tmp_path)
    db, _shm_a, shm_b = paused_producer(tmp_path)
    first = snap.process_db_unit(unit_for(db), scratch)
    assert first["outcome"] == snap.OUTCOME_ADMITTED
    expected = first["fingerprint"]

    copies = []
    hooks = {"after_copy": lambda opened, attempt: copies.append(attempt)}
    again = snap.process_db_unit(unit_for(db, expected_fingerprint=expected), scratch, hooks=hooks)
    assert again == {"outcome": snap.OUTCOME_UNCHANGED, "fingerprint": expected, "attempts": 1,
                     "tail": snap.TAIL_AMBIGUOUS}
    assert copies == [], "an unchanged store is not copied"

    # The index changes between the probe's two reads: never unchanged.
    def publish_once(opened, attempt):
        if attempt == 1:
            side(db, "-shm").write_bytes(shm_b)
    result = snap.process_db_unit(unit_for(db, expected_fingerprint=expected), scratch,
                                  hooks={"after_first_read": publish_once})
    assert result["outcome"] == snap.OUTCOME_ADMITTED and result["attempts"] == 2, result
    assert "paused-b" in response_ids(result["records"])
    expected = result["fingerprint"]

    # The path is replaced by an identical file between the reads.
    def replace_once(opened, attempt):
        if attempt == 1:
            shutil.copyfile(db, f"{db}.new")
            os.replace(f"{db}.new", db)
    result = snap.process_db_unit(unit_for(db, expected_fingerprint=expected), scratch,
                                  hooks={"after_first_read": replace_once})
    assert result["outcome"] == snap.OUTCOME_ADMITTED and result["attempts"] == 2, result
    assert result["fingerprint"]["main"]["ino"] != expected["main"]["ino"]
    expected = result["fingerprint"]

    # The path becomes a symlink to identical bytes.
    os.replace(db, f"{db}.real")
    os.symlink(f"{db}.real", db)
    result = snap.process_db_unit(unit_for(db, expected_fingerprint=expected), scratch)
    assert result["outcome"] == wire.STORE_UNSTABLE_COPY, result
    assert os.listdir(scratch) == []

    # Mirror cursor: identity + size + whole-prefix digest, or restart at 0.
    mirror = tmp_path / "transcript.jsonl"

    def line(n, tokens):
        return json.dumps({"type": "PLANNER_RESPONSE", "step_index": n,
                           "input_tokens": tokens, "output_tokens": 5,
                           "cache_read_tokens": 1}) + "\n"
    mirror.write_text(line(1, 10) + json.dumps({"type": "USER_INPUT"}) + "\n" + line(2, 20)
                      + '{"type": "PLANNER_RESP', encoding="utf-8")
    unit = {"id": "m", "kind": snap.KIND_MIRROR, "path": str(mirror)}
    full = snap.process_mirror_unit(unit)
    assert full["outcome"] == snap.OUTCOME_ADMITTED and full["mirror_mode"] == "full"
    assert [(r["record_position"], r["code"], r["input_tokens"]) for r in full["records"]] == [
        (1, wire.CODE_JSONL_PARTIAL, 10), (3, wire.CODE_JSONL_PARTIAL, 20)]
    assert full["cursor"]["line"] == 3, "the torn last line is not consumed"

    same = snap.process_mirror_unit({**unit, "cursor": full["cursor"]})
    assert same["outcome"] == snap.OUTCOME_UNCHANGED

    with mirror.open("a", encoding="utf-8") as handle:
        handle.write('ONSE", "input_tokens": 7, "output_tokens": 3}\n')
    tail = snap.process_mirror_unit({**unit, "cursor": full["cursor"]})
    assert tail["mirror_mode"] == "append"
    assert [(r["record_position"], r["input_tokens"]) for r in tail["records"]] == [(4, 7)]

    text = mirror.read_text(encoding="utf-8")
    mirror.write_text(text.replace('"input_tokens": 10', '"input_tokens": 90'), encoding="utf-8")
    rewritten = snap.process_mirror_unit({**unit, "cursor": tail["cursor"]})
    assert rewritten["mirror_mode"] == "full", "a rewrite inside the consumed prefix restarts"
    assert [r["input_tokens"] for r in rewritten["records"]] == [90, 20, 7]

    shutil.copyfile(mirror, f"{mirror}.new")
    os.replace(f"{mirror}.new", mirror)
    moved = snap.process_mirror_unit({**unit, "cursor": rewritten["cursor"]})
    assert moved["mirror_mode"] == "full", "a new inode restarts at offset 0"


def test_paused_index_publication_admits_old_endpoint_then_new(tmp_path):
    """Detects an unpublished commit admitted, or an SHM-only publication
    missed, through the real exec child (§6.3 step 5, paused publication):
    the WAL holds a later valid commit while the index still names the
    earlier one; publishing only the index then admits the new commit."""
    db, shm_a, shm_b = paused_producer(tmp_path)
    app = tmp_path / "app"
    app.mkdir()
    scratch = snap.make_scratch(app)
    assert Path(scratch).parent.name == snap.SCRATCH_DIRNAME
    assert Path(scratch).stat().st_mode & 0o777 == 0o700
    try:
        request = {"scratch": scratch, "units": [unit_for(db, "c")]}
        first = run_child(request)
        unit = first.units["c"]
        assert (first.done, unit.outcome) == (True, snap.OUTCOME_ADMITTED), first
        assert response_ids(unit.records) == {"wal-base", "paused-a"}
        assert unit.fingerprint["endpoint"]["mx_frame"] == snap.parse_index_header(shm_a).max_frame

        wal_before = side(db, "-wal").read_bytes()
        side(db, "-shm").write_bytes(shm_b)
        assert side(db, "-wal").read_bytes() == wal_before, "only the index changed"
        second = run_child(
            {"scratch": scratch,
             "units": [unit_for(db, "c", expected_fingerprint=unit.fingerprint)]})
        unit2 = second.units["c"]
        assert unit2.outcome == snap.OUTCOME_ADMITTED, second
        assert unit2.fingerprint != unit.fingerprint
        assert unit2.fingerprint["endpoint"]["mx_frame"] == snap.parse_index_header(shm_b).max_frame
        assert response_ids(unit2.records) == {"wal-base", "paused-a", "paused-b"}
        assert os.listdir(scratch) == []
    finally:
        snap.remove_scratch(scratch)
    assert not Path(scratch).exists()
    # Startup sweep: only entries whose pid is dead are removed (§6.3 step 2).
    root = app / snap.SCRATCH_DIRNAME
    dead, alive = root / "4194304-deadbeef", Path(snap.make_scratch(app))
    dead.mkdir(mode=0o700)
    (dead / "unit-0.db").write_bytes(b"left by a dead child")
    assert snap.sweep_scratch(app) == 1
    assert not dead.exists() and alive.is_dir()
    snap.remove_scratch(alive)


def run_in_process(request: dict, hooks=None) -> "tuple[dict, bytes]":
    parsed = snap.parse_request(json.dumps(request).encode())
    lines = []
    assert snap.run_request(parsed, lines.append, hooks=hooks) == 0
    return parsed, b"".join(json.dumps(line).encode() + b"\n" for line in lines)


def test_completion_receipt_detects_shm_only_publication(tmp_path):
    """Detects a commit published through the SHM alone during a sync
    (§6.3 step 8): the receipt's endpointAtEnd differs from the admitted
    fingerprint, so the unit is changed_during_sync and its evidence kept."""
    db, _shm_a, shm_b = paused_producer(tmp_path)
    request = {"scratch": scratch_dir(tmp_path), "units": [unit_for(db, "c")]}

    parsed, out = run_in_process(request)
    control = snap.parse_child_output(parsed, out).units["c"]
    assert control.outcome == snap.OUTCOME_ADMITTED
    assert control.endpoint_at_end == control.fingerprint

    wal_before = side(db, "-wal").read_bytes()
    hooks = {"before_receipt": lambda: side(db, "-shm").write_bytes(shm_b)}
    parsed, out = run_in_process(request, hooks)
    unit = snap.parse_child_output(parsed, out).units["c"]
    assert side(db, "-wal").read_bytes() == wal_before
    assert unit.child_outcome == snap.OUTCOME_ADMITTED
    assert unit.outcome == wire.STORE_CHANGED_DURING_SYNC
    assert response_ids(unit.records) == {"wal-base", "paused-a"}, "evidence is kept"
    assert unit.endpoint_at_end["endpoint"]["mx_frame"] == snap.parse_index_header(shm_b).max_frame


def tree_fingerprint(root: Path) -> dict:
    return {str(p.relative_to(root)): (hashlib.sha256(p.read_bytes()).hexdigest(),
                                       p.stat().st_size, p.stat().st_mtime_ns)
            for p in sorted(root.rglob("*")) if p.is_file()}


def test_held_and_absent_sidecars(tmp_path):
    """Detects a touched sidecar or any write into the producer tree: the
    child reads a store with no WAL or SHM and a store a live writer holds
    open, and the tree's paths, bytes, sizes, mtimes and sidecar presence
    are unchanged afterwards (§6.3, §8 F4 writer)."""
    home = tmp_path / "home"
    conversations = home / ".gemini/antigravity/conversations"
    conversations.mkdir(parents=True)
    at_rest = conversations / f"{B.native_id(2)}.db"
    shutil.copyfile(corpus("cli", "cli-db"), at_rest)
    live = LiveStore(conversations)
    live.commit(12, "held")
    assert live.side("-wal").exists() and live.side("-shm").exists()
    before = tree_fingerprint(home)
    app = tmp_path / "app"
    app.mkdir()
    scratch = snap.make_scratch(app)
    try:
        result = run_child({"scratch": scratch, "units": [
            unit_for(at_rest, "rest"), unit_for(live.path, "held")]})
    finally:
        snap.remove_scratch(scratch)
    assert tree_fingerprint(home) == before
    assert not side(at_rest, "-wal").exists() and not side(at_rest, "-shm").exists()
    rest, held = result.units["rest"], result.units["held"]
    assert rest.outcome == held.outcome == snap.OUTCOME_ADMITTED, result
    assert rest.fingerprint["endpoint"] == {"kind": "empty"}
    assert rest.fingerprint["wal"] == {"present": False}
    assert held.fingerprint["endpoint"]["kind"] == "published"
    assert response_ids(rest.records) == {"cli-primary"}
    assert response_ids(held.records) == {"wal-base", "held"}
    live.close()


def test_unstable_and_changed_copies_keep_current_image(tmp_path, world, monkeypatch):
    """Detects an unstable or changed copy installed as a new image, and a
    truncated or partial child stream read as complete: three unstable
    attempts give unstable_copy with no evidence, a changed source after
    admission gives changed_during_sync with its evidence, and the §6.3
    step 9 framing rules map lost lines to not_reached (child half). Install
    half (I3): an unstable copy leaves the source's current image and
    presence alone, a changed copy's evidence is installed and counted, and
    either leaves the walk incomplete with no receipt (§6.3, §6.7)."""
    scratch = scratch_dir(tmp_path)
    live = LiveStore(tmp_path / "live")
    live.commit(12, "steady")
    db = live.snapshot(tmp_path / "producer")
    db2 = live.snapshot(tmp_path / "producer2")
    live.close()

    def grow(opened, attempt):
        with side(db, "-wal").open("ab") as handle:
            handle.write(b"\0")
    result = snap.process_db_unit(unit_for(db), scratch, hooks={"after_copy": grow})
    assert result == {"outcome": wire.STORE_UNSTABLE_COPY, "attempts": snap.COPY_ATTEMPTS}
    assert os.listdir(scratch) == []

    db = db2
    result = snap.process_db_unit(unit_for(db), scratch, hooks={
        "after_copy": lambda opened, attempt: attempt == 1 and grow(opened, attempt)})
    assert result["outcome"] == snap.OUTCOME_ADMITTED and result["attempts"] == 2

    def swap_main():
        shutil.copyfile(db, f"{db}.new")
        os.replace(f"{db}.new", db)
    request = {"scratch": scratch, "units": [unit_for(db, "c")]}
    parsed, out = run_in_process(request, {"before_receipt": swap_main})
    changed = snap.parse_child_output(parsed, out).units["c"]
    assert changed.outcome == wire.STORE_CHANGED_DURING_SYNC
    assert response_ids(changed.records) == {"wal-base", "steady"}
    assert changed.endpoint_at_end != changed.fingerprint

    mirror = tmp_path / "t.jsonl"
    mirror.write_text(json.dumps({"type": "PLANNER_RESPONSE", "input_tokens": 1}) + "\n",
                      encoding="utf-8")
    request = {"scratch": scratch, "units": [
        unit_for(db, "c"), {"id": "m", "kind": snap.KIND_MIRROR, "path": str(mirror)},
        unit_for(tmp_path / "missing.db", "gone")]}
    parsed, out = run_in_process(request)
    lines = out.split(b"\n")[:-1]
    assert [json.loads(x).get("unit") for x in lines[:3]] == ["c", "m", "gone"]
    whole = snap.parse_child_output(parsed, out)
    assert whole.done and whole.units["c"].outcome == snap.OUTCOME_ADMITTED
    assert whole.units["gone"].outcome == wire.STORE_UNSTABLE_COPY

    def outcomes(stream: bytes) -> dict:
        result = snap.parse_child_output(parsed, stream)
        return {k: v.outcome for k, v in result.units.items()}
    receipt, done = lines[3], lines[4]
    # Truncated last line: unit "m" is torn mid-line and never reached.
    torn = b"\n".join([lines[0], lines[1][:20]])
    assert outcomes(torn) == {"c": wire.STORE_CHANGED_DURING_SYNC,
                              "m": wire.STORE_NOT_REACHED, "gone": wire.STORE_NOT_REACHED}
    # A malformed line for "c"; the others survive.
    malformed = b"\n".join([b'{"unit": "c", "kind": "conversation_db", "outcome": 7}',
                            lines[1], lines[2], receipt, done]) + b"\n"
    assert outcomes(malformed) == {"c": wire.STORE_NOT_REACHED, "m": snap.OUTCOME_ADMITTED,
                                   "gone": wire.STORE_UNSTABLE_COPY}
    # No receipt: evidence is kept but cannot complete.
    no_receipt = b"\n".join(lines[:3]) + b"\n"
    result = snap.parse_child_output(parsed, no_receipt)
    assert {k: v.outcome for k, v in result.units.items()} == {
        "c": wire.STORE_CHANGED_DURING_SYNC, "m": wire.STORE_CHANGED_DURING_SYNC,
        "gone": wire.STORE_UNSTABLE_COPY}
    assert response_ids(result.units["c"].records) == {"wal-base", "steady"}
    # A missing done line after the receipt is accepted.
    result = snap.parse_child_output(parsed, b"\n".join(lines[:4]) + b"\n")
    assert not result.done
    assert result.units["c"].outcome == snap.OUTCOME_ADMITTED

    # ── install half ──
    import dataclasses
    root = tmp_path / ".gemini/antigravity"
    store = _store(root, B.native_id(90), "kept")
    assert world.sync(world.discover()).state == "complete"
    current = world.rows("SELECT current_image_seq, present FROM antigravity_sources")
    real = world.ingest.snap.run_child

    def forced(outcome):
        def run(request, *, timeout_s=60.0, argv=None, on_start=None):
            fresh = dict(request, units=[{k: v for k, v in u.items()
                                          if k != "expected_fingerprint"}
                                         for u in request["units"]])
            result = real(fresh, timeout_s=timeout_s, argv=argv)
            for key, unit in list(result.units.items()):
                if outcome == wire.STORE_UNSTABLE_COPY:
                    unit = dataclasses.replace(unit, outcome=outcome, child_outcome=outcome,
                                               records=(), fingerprint=None)
                else:
                    unit = dataclasses.replace(unit, outcome=outcome)
                result.units[key] = unit
            return result
        return run
    monkeypatch.setattr(world.ingest.snap, "run_child", forced(wire.STORE_UNSTABLE_COPY))
    unstable = world.sync(world.discover())
    assert unstable.state == "incomplete" and not unstable.receipt_written
    assert world.rows("SELECT current_image_seq, present FROM antigravity_sources") == current
    with closing(sqlite3.connect(store)) as db:
        blob = gen_blob(primary=B.usage("changed"), stamp=ts(B.BASE_TIME + 11))
        db.execute("INSERT INTO gen_metadata (idx, data) VALUES (11, ?)", (blob,))
        db.commit()
    monkeypatch.setattr(world.ingest.snap, "run_child", forced(wire.STORE_CHANGED_DURING_SYNC))
    changed = world.sync(world.discover())
    assert changed.state == "incomplete" and not changed.receipt_written
    assert world.rows("SELECT current_image_seq FROM antigravity_sources")[0][0] > current[0][0]
    assert world.calls() == ["changed", "kept"]
    assert world.rows("SELECT last_probe_outcome FROM antigravity_sources") == [
        (wire.STORE_CHANGED_DURING_SYNC,)]


# ── F14: format drift, decoder half ───────────────────────────────────────

def test_format_drift_degrades_to_typed_states(tmp_path):
    """Detects a traceback, silent omission or zero for unreadable or
    unsupported evidence, and "unsupported format" shown for an I/O failure
    (§6.4 F14 controls): a future revision and schema are typed; in a
    revision-1 store malformed and ID-less rows never become attempts while
    valid records keep their counters."""
    future = tmp_path / "future.db"
    shutil.copyfile(corpus("unknown-schema", "unknown-db"), future)
    decoded = decode(future)
    assert (decoded.recognition.outcome, decoded.records) == (wire.STORE_UNSUPPORTED_REVISION, [])
    schema = make_store(tmp_path / "schema.db", [], schema=(
        "CREATE TABLE gen_metadata (idx INTEGER PRIMARY KEY, future_blob BLOB);"))
    assert decode(schema).recognition.outcome == wire.STORE_UNSUPPORTED_SCHEMA
    garbage = tmp_path / "garbage.db"
    garbage.write_bytes(b"not a sqlite database" * 64)
    assert snap.decode_copy(str(garbage)).recognition.outcome == wire.STORE_MALFORMED

    good = B.usage("ok-1", tokens=(120, 30, None, 40, 8, 22))
    wrong_type = B.number(1, 940) + B.message(2, b"x") + B.string(11, "bad-wire-type")
    too_big = B.number(1, 940) + B.number(3, 1 << 63) + B.string(11, "too-big")
    rows = [
        (10, gen_blob(primary=good, stamp=ts(B.BASE_TIME))),
        (11, gen_blob(primary=wrong_type, stamp=ts(B.BASE_TIME))),
        (12, "not a blob"),
        ("thirteen", gen_blob(primary=B.usage("text-idx"), stamp=ts(B.BASE_TIME))),
        (14, gen_blob(primary=too_big, stamp=ts(B.BASE_TIME))),
        (15, gen_blob(primary=B.usage("incompatible", tokens=(50, None, None, None, 9, None)),
                      stamp=ts(B.BASE_TIME))),
        (16, gen_blob(primary=B.usage(None), stamp=ts(B.BASE_TIME))),
        (17, gen_blob(primary=B.number(1, 940), stamp=ts(B.BASE_TIME))),
        (18, gen_blob(primary=B.usage("keyed-empty", tokens=(None,) * 6), stamp=ts(B.BASE_TIME))),
        (19, gen_blob(primary=B.usage("ok-2"), stamp=ts(B.BASE_TIME))),
        (20, b"\xff" * 11),
    ]
    control = make_store(tmp_path / "control.db", rows, schema=(
        "CREATE TABLE gen_metadata (idx, data, size INTEGER);"))
    decoded = decode(control)
    assert decoded.recognition.outcome == wire.STORE_RECOGNIZED
    codes = {(r.record_position, r.usage_slot): r.code for r in decoded.records}
    assert codes == {
        (10, "primary"): wire.CODE_REPLICA,
        (11, "record"): wire.CODE_UNDECODABLE,
        (12, "record"): wire.CODE_UNDECODABLE,
        (-1, "record@rowid:4"): wire.CODE_UNDECODABLE,
        (14, "record"): wire.CODE_UNDECODABLE,
        (15, "primary"): wire.CODE_INCOMPATIBLE,
        (16, "primary"): wire.CODE_MISSING_RESPONSE_ID,
        (17, "primary"): wire.CODE_METADATA_ONLY,
        (18, "primary"): wire.CODE_METADATA_ONLY,
        (19, "primary"): wire.CODE_REPLICA,
        (20, "record"): wire.CODE_UNDECODABLE,
    }
    records = by_slot(decoded)
    ok = records[("generation", 10, "primary")]
    assert (ok.response_id, ok.vector_state, ok.input_tokens, ok.output_tokens,
            ok.cache_write_tokens, ok.cache_read_tokens) == ("ok-1", "supported", 120, 30, None, 40)
    assert ok.lane_presence == 0b111011
    bad = records[("generation", 15, "primary")]
    assert (bad.vector_state, bad.thinking_tokens, bad.output_tokens, bad.input_tokens) == (
        wire.VECTOR_INCOMPATIBLE, 9, None, 50), "raw lanes kept, never zero-filled"
    assert all(r.lane_presence == 0 for r in decoded.records if r.code == wire.CODE_UNDECODABLE)
    attempts = {r.response_id for r in decoded.records if r.code in wire.ATTEMPT_CODES}
    assert attempts == {"ok-1", "incompatible", "ok-2"}

    # Corpus ID-less and interrupted rows; optional tables absent.
    unkeyed = tmp_path / "unkeyed.db"
    shutil.copyfile(corpus("retry", "unkeyed-db"), unkeyed)
    assert {(r.usage_slot, r.code) for r in decode(unkeyed).records} == {
        ("primary", wire.CODE_MISSING_RESPONSE_ID), ("retry:0", wire.CODE_MISSING_RESPONSE_ID)}
    ide = tmp_path / "ide.db"
    shutil.copyfile(corpus("ide", "ide-db"), ide)
    ide_records = by_slot(decode(ide))
    assert ide_records[("generation", 11, "primary")].code == wire.CODE_METADATA_ONLY
    assert ide_records[("generation", 10, "primary")].response_id == "ide-primary"
    assert ide_records[("step", 1, "step:0")].response_id == "ide-primary"
    bare = make_store(tmp_path / "bare.db", [(10, gen_blob(primary=B.usage("bare"), stamp=ts(B.BASE_TIME)))],
                      schema="CREATE TABLE gen_metadata (idx INTEGER PRIMARY KEY, data BLOB);")
    bare_decoded = decode(bare)
    assert [r.response_id for r in bare_decoded.records] == ["bare"]
    assert bare_decoded.meta.trajectory_state == "absent"

    # Store outcomes route to their disclosure line; I/O is never "format".
    assert wire.STORE_OUTCOME_LINE[wire.STORE_UNREADABLE] == "io_error"
    for code in (wire.STORE_UNSUPPORTED_REVISION, wire.STORE_UNSUPPORTED_SCHEMA,
                 wire.STORE_UNSUPPORTED_LEGACY_PB, wire.STORE_MALFORMED):
        assert wire.STORE_OUTCOME_LINE[code] == "unsupported_format"
    for code in (wire.STORE_UNSTABLE_COPY, wire.STORE_NOT_REACHED,
                 wire.STORE_ENDPOINT_UNAVAILABLE, wire.STORE_CHANGED_DURING_SYNC):
        assert wire.STORE_OUTCOME_LINE[code] == "changed_or_not_reached"

    # The child carries a revision mismatch as a typed unit outcome.
    result = snap.process_db_unit(unit_for(future), scratch_dir(tmp_path))
    assert result["outcome"] == wire.STORE_UNSUPPORTED_REVISION and result["records"] == []

    # Identity: absent differs from zero, and provenance is part of evidence.
    zero = dataclass_replace(ok, cache_write_tokens=0, lane_presence=ok.lane_presence | 4)
    assert wire.observation_evidence(zero) != wire.observation_evidence(ok)
    assert wire.observation_evidence(
        dataclass_replace(ok, timestamp_provenance=wire.PROV_STEP_MATCH)
    ) != wire.observation_evidence(ok)
    assert wire.ObservationRecord.from_wire(ok.to_wire()) == ok
    with pytest.raises(ValueError):
        wire.ObservationRecord.from_wire({**ok.to_wire(), "lane_presence": 0})


def dataclass_replace(rec, **changes):
    import dataclasses
    return dataclasses.replace(rec, **changes)


# ── F2: real-layout time ──────────────────────────────────────────────────

def test_real_layout_time_comes_from_verified_step_reference(tmp_path):
    """Detects a wrong time source or day (§6.4 timestamp resolution): the
    verified step reference beats a disagreeing chat.9.4, a referenced step
    carrying another ID falls through, a 9.4 beside 9.2 is not admitted, and
    calls either side of a UTC midnight keep their microsecond times."""
    t = B.BASE_TIME
    late = 1796083199  # 2026-11-30T23:59:59Z
    generations = [
        (1, gen_blob(primary=B.usage("real"), step=1)),
        (2, gen_blob(primary=B.usage("disagree"), step=2, step_form="varint", stamp=ts(t + 500))),
        (3, gen_blob(primary=B.usage("wrong-ref"), step=3)),
        (4, gen_blob(primary=B.usage("s0-app"), step=5, stamp=ts(t + 50))),
        (5, gen_blob(primary=B.usage("ambiguous"), step=99)),
        (6, gen_blob(primary=B.usage("beside-9-2"), container_extra=B.message(2, ts(t)),
                     stamp=ts(t + 60))),
        (7, gen_blob(primary=B.usage("late"), retries=(B.usage("late"), B.usage("next")),
                     stamp=ts(late, 999_999_999))),
        (8, gen_blob(primary=B.usage("midnight"), stamp=ts(late + 1, 0))),
        (9, gen_blob(primary=B.usage("pre-2020"), stamp=ts(1500000000))),
        (10, gen_blob(primary=B.usage("future"), stamp=ts(int(NOW.timestamp()) + 2 * 86400))),
    ]
    steps = [
        (1, step_meta(ts(t + 10), B.usage("real"))),
        (2, step_meta(ts(t + 20), B.usage("disagree"))),
        (3, step_meta(ts(t + 30), B.usage("other"))),
        (4, step_meta(ts(t + 40), B.usage("wrong-ref"))),
        (5, step_meta(ts(t + 45), B.usage("other-2"))),
        (6, step_meta(ts(t + 70), B.usage("ambiguous"))),
        (7, step_meta(ts(t + 80), B.usage("ambiguous"))),
        (8, step_meta(ts(t + 90), B.usage("step-only"))),
    ]
    decoded = decode(make_store(tmp_path / "real.db", generations, steps))
    primary = {r.response_id: r for r in decoded.records
               if r.record_kind == "generation" and r.usage_slot == "primary"}

    def iso(seconds):
        return wire.format_timestamp(seconds)
    assert (primary["real"].timestamp_utc, primary["real"].timestamp_provenance,
            primary["real"].timestamp_disagreement) == (iso(t + 10), wire.PROV_STEP_REFERENCE, False)
    assert (primary["disagree"].timestamp_utc, primary["disagree"].timestamp_provenance,
            primary["disagree"].timestamp_disagreement) == (iso(t + 20), wire.PROV_STEP_REFERENCE, True)
    assert (primary["wrong-ref"].timestamp_utc,
            primary["wrong-ref"].timestamp_provenance) == (iso(t + 40), wire.PROV_STEP_MATCH)
    assert (primary["s0-app"].timestamp_utc,
            primary["s0-app"].timestamp_provenance) == (iso(t + 50), wire.PROV_GENERATION)
    assert (primary["ambiguous"].timestamp_utc,
            primary["ambiguous"].timestamp_provenance) == (None, wire.PROV_AMBIGUOUS)
    assert (primary["beside-9-2"].timestamp_utc,
            primary["beside-9-2"].timestamp_provenance) == (None, wire.PROV_MISSING)
    assert primary["late"].timestamp_utc == "2026-11-30T23:59:59.999999Z"
    assert primary["midnight"].timestamp_utc == "2026-12-01T00:00:00.000000Z"
    assert primary["late"].timestamp_utc < primary["midnight"].timestamp_utc
    assert primary["pre-2020"].timestamp_provenance == wire.PROV_MISSING
    assert primary["future"].timestamp_provenance == wire.PROV_MISSING
    retries = {(r.usage_slot, r.response_id): r for r in decoded.records
               if r.record_position == 7 and r.usage_slot.startswith("retry")}
    for key in (("retry:0", "late"), ("retry:1", "next")):
        assert (retries[key].timestamp_utc, retries[key].timestamp_provenance,
                retries[key].kind_rank) == (
            "2026-11-30T23:59:59.999999Z", wire.PROV_ENCLOSING, wire.RANK_RETRY)
    step_only = [r for r in decoded.records if r.response_id == "step-only"]
    assert [(r.record_kind, r.timestamp_utc, r.timestamp_provenance) for r in step_only] == [
        ("step", iso(t + 90), wire.PROV_OWN_STEP)]

    # The committed corpus: the CLI layout carries a verified step reference;
    # the App layout's referenced step has no usage, so chat.9.4 applies.
    cli = by_slot(decode(Path(shutil.copyfile(corpus("cli", "cli-db"), tmp_path / "cli.db"))))
    app = by_slot(decode(Path(shutil.copyfile(corpus("app", "app-db"), tmp_path / "app.db"))))
    assert cli[("generation", 10, "primary")].timestamp_provenance == wire.PROV_STEP_REFERENCE
    assert app[("generation", 10, "primary")].timestamp_provenance == wire.PROV_GENERATION
    assert app[("generation", 10, "primary")].timestamp_utc == iso(B.BASE_TIME + 1)


# ── the child runs isolated and frames its errors ─────────────────────────

def test_child_runs_isolated_and_frames_errors(tmp_path):
    """Detects a child that imports cctally (or anything beyond stdlib and
    the wire decoder), depends on the working directory, or answers a bad
    request with a traceback instead of a framed error (§6.3 step 1)."""
    stdlib = set(getattr(sys, "stdlib_module_names", ())) | {"__future__"}
    for name in ("_lib_antigravity_snapshot.py", "_lib_antigravity_wire.py"):
        tree = ast.parse((BIN / name).read_text(encoding="utf-8"))
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported |= {alias.name.split(".")[0] for alias in node.names}
            elif isinstance(node, ast.ImportFrom):
                imported.add((node.module or "").split(".")[0])
        assert imported - stdlib <= {"_lib_antigravity_wire"}, (name, imported - stdlib)

    assert snap.child_argv() == [sys.executable, "-I", os.path.realpath(snap.__file__)]

    empty = subprocess.run(TEST_CHILD_ARGV, input=b"", capture_output=True, timeout=60)
    assert empty.returncode != 0
    assert b"Traceback" not in empty.stderr
    lines = empty.stdout.decode().splitlines()
    assert len(lines) == 1 and json.loads(lines[0])["error"]["code"] == "bad_request"

    # An installed layout elsewhere: the child must import the wire module
    # beside its own realpath, not one found through the working directory
    # or PYTHONPATH.  The copied sibling carries a distinct decoder revision.
    layout = tmp_path / "installed" / "bin"
    layout.mkdir(parents=True)
    shutil.copyfile(BIN / "_lib_antigravity_snapshot.py", layout / "_lib_antigravity_snapshot.py")
    source = (BIN / "_lib_antigravity_wire.py").read_text(encoding="utf-8")
    assert "\nDECODER_REVISION = 1\n" in source
    (layout / "_lib_antigravity_wire.py").write_text(
        source.replace("\nDECODER_REVISION = 1\n", "\nDECODER_REVISION = 977\n"), encoding="utf-8")
    store = tmp_path / "store" / f"{B.native_id(2)}.db"
    store.parent.mkdir()
    shutil.copyfile(corpus("cli", "cli-db"), store)
    scratch = scratch_dir(tmp_path)
    request = {"scratch": scratch, "budget_s": 30, "units": [unit_for(store, "c")]}
    ran = subprocess.run([sys.executable, "-P", str(layout / "_lib_antigravity_snapshot.py")],
                         input=json.dumps(request).encode(), capture_output=True,
                         cwd=BIN, timeout=60)
    assert ran.returncode == 0, ran.stderr
    result = snap.parse_child_output(request, ran.stdout)
    assert result.done and result.units["c"].outcome == snap.OUTCOME_ADMITTED
    assert result.units["c"].fingerprint["decoder_revision"] == 977
    assert response_ids(result.units["c"].records) == {"cli-primary"}


# ══ I3: discovery, lineage, ledger, install, witness and overlap ═════════

from conftest import load_script, redirect_paths  # noqa: E402

CCTALLY = BIN / "cctally"
#: The oracle's lane names, in ``wire.LANES`` order.
ORACLE_LANES = ("input_tokens", "output_tokens", "cache_creation_tokens",
                "cache_read_tokens", "reasoning_tokens", "visible_output_tokens")
EXPECTED = json.loads((CORPUS / "expected-population.json").read_text(encoding="utf-8"))
ATTEMPT_FIELDS = ("native_conversation_id", "response_id", "timestamp_utc", "time_state",
                  "model", "input_tokens", "output_tokens", "cache_write_tokens",
                  "cache_read_tokens", "thinking_tokens", "visible_output_tokens",
                  "lane_presence", "lane_conflict", "vector_state", "origin", "conflict")


class World:
    """One redirected cctally namespace (``HOME`` = ``tmp_path``) with the
    ingest module's child seam pointed at the ``-P`` test argv."""

    def __init__(self, ns, ingest, tmp_path: Path):
        self.ns, self.ingest, self.tmp = ns, ingest, tmp_path
        self.app_dir = Path(sys.modules["_cctally_core"].APP_DIR)

    def discover(self, *roots, home=None):
        env = {"ANTIGRAVITY_DATA_DIR": ",".join(map(str, roots))} if roots else {}
        return self.ingest.discover_antigravity_stores(env=env, home=home or self.tmp)

    def sync(self, discovery, **kwargs):
        with closing(self.ns["open_cache_db"]()) as conn:
            return self.ingest.sync_antigravity_cache(conn, discovery=discovery, **kwargs)

    def rows(self, sql, params=()):
        with closing(self.ns["open_cache_db"]()) as conn:
            return conn.execute(sql, params).fetchall()

    def attempts(self, lineages=None):
        sql = "SELECT " + ", ".join(ATTEMPT_FIELDS) + ", lineage_root_key FROM antigravity_attempts"
        rows = self.rows(sql + " ORDER BY native_conversation_id, response_id, lineage_root_key")
        return [r for r in rows if lineages is None or r[-1] in lineages]

    def calls(self):
        return sorted(r[1] for r in self.attempts())


def make_world(base: Path, monkeypatch) -> World:
    base.mkdir(parents=True, exist_ok=True)
    ns = load_script()
    redirect_paths(ns, monkeypatch, base)
    ingest = importlib.import_module("_cctally_antigravity_ingest")
    monkeypatch.setattr(ingest, "_CHILD_ARGV_OVERRIDE", TEST_CHILD_ARGV)
    return World(ns, ingest, base)


@pytest.fixture
def world(tmp_path, monkeypatch):
    return make_world(tmp_path, monkeypatch)


def stage(tmp_path: Path, scenario: str, key: str = "home", name: "str | None" = None) -> Path:
    """A private copy of one corpus home (never the committed tree)."""
    source = CORPUS / MANIFEST["scenarios"][scenario][key]
    target = tmp_path / "homes" / (name or f"{scenario}-{key}")
    shutil.copytree(source, target, symlinks=True)
    return target


def roots_of(home: Path) -> "list[Path]":
    return sorted(p for p in (home / ".gemini").iterdir() if p.is_dir())


def oracle_attempts(scenario: str) -> "list[dict]":
    return [a for a in EXPECTED["scenarios"][scenario]["attempts"]
            if a.get("scope") != "after_wal_commit"]


def oracle_vector(attempt: dict) -> tuple:
    return tuple(attempt["tokens"][lane] for lane in ORACLE_LANES)


def tree_state(root: Path) -> dict:
    """Every name under ``root`` (directories included) with its kind, size,
    mtime and bytes; a created, removed or touched path changes it."""
    state = {}
    for p in sorted(root.rglob("*")):
        st = p.lstat()
        digest = (hashlib.sha256(p.read_bytes()).hexdigest()
                  if p.is_file() and not p.is_symlink() else None)
        state[str(p.relative_to(root))] = (oct(st.st_mode), st.st_size, st.st_mtime_ns, digest)
    return state


# ── F2: the attempt ledger ────────────────────────────────────────────────

def test_corpus_attempt_ledger_matches_independent_population(world):
    """Detects a double-counted mirror, backup or retry replica, a dropped
    attempt, a mirror-only or unresolved record counted as a call, and a
    lane mapped to the wrong column: one sync over every corpus home yields
    exactly the independent oracle's attempts, each once, with its lanes and
    model (§6.5, Appendix A)."""
    roots, expected = [], []
    for scenario in EXPECTED["scenarios"]:
        home = stage(world.tmp, scenario)
        roots += roots_of(home)
        if scenario == "mirror":
            roots += roots_of(stage(world.tmp, scenario, "independentHome"))
        expected += oracle_attempts(scenario)
    before = {str(r): tree_state(r) for r in roots}
    result = world.sync(world.discover(*roots))
    assert result.state == "complete", result
    got = world.attempts()
    assert sorted(r[1] for r in got) == sorted(a["source_response_id"] for a in expected)
    by_response = {r[1]: r for r in got}
    for attempt in expected:
        row = by_response[attempt["source_response_id"]]
        assert row[4] == attempt["model"], attempt["id"]
        assert tuple(row[5:11]) == oracle_vector(attempt), attempt["id"]
        assert row[12] == 0 and row[15] == 0, attempt["id"]
        assert row[3] == "resolved", attempt["id"]
    # The mirror's two homes are two lineages; every other scenario one each.
    independent = [r for r in got if r[1] == "mirror-independent"]
    mirrored = [r for r in got if r[1] == "mirror-primary"]
    assert independent[0][-1] != mirrored[0][-1]
    assert {str(r): tree_state(r) for r in roots} == before
    # Mirror-only and unresolved records never become calls; the opaque
    # legacy store is a typed probe outcome.
    outcomes = dict(world.rows(
        "SELECT canonical_path, last_probe_outcome FROM antigravity_sources"))
    assert any(path.endswith(".pb") and outcome == wire.STORE_UNSUPPORTED_LEGACY_PB
               for path, outcome in outcomes.items())


def _two_root_store(world, rid_tokens: "dict[str, tuple]", cid: str):
    """One profile whose app, cli and backup roots each hold the same native
    conversation, with per-root usage vectors for one response ID."""
    profile = world.tmp / "p" / ".gemini"
    roots = []
    for name, tokens in rid_tokens.items():
        root = profile / name
        make_store(root / "conversations" / f"{cid}.db",
                   [(10, gen_blob(primary=B.usage("shared", tokens=tokens),
                                  stamp=ts(B.BASE_TIME + 10)))])
        roots.append(root)
    return roots


@pytest.mark.parametrize("order", [
    (0, 1, 2), (2, 1, 0)])
def test_conflicting_copies_reduce_identically_in_every_order(world, order):
    """Detects a conflict resolved by arrival order or by path: three copies
    of one response ID disagreeing on two lanes give the same accepted row
    (the disagreeing lanes withheld with their conflict bits, the agreeing
    lanes kept, ``conflict = 1``) whichever copy is installed first (§6.5)."""
    vectors = {"antigravity": (120, 30, 7, 40, 8, 22),
               "antigravity-cli": (121, 30, 7, 40, 8, 22),
               "antigravity-backup": (120, 30, 7, 41, 8, 22)}
    roots = _two_root_store(world, vectors, B.native_id(42))
    for count in range(1, 4):
        world.sync(world.discover(*[roots[i] for i in order[:count]]))
    (row,) = world.attempts()
    assert tuple(row[5:11]) == (None, 30, 7, None, 8, 22)
    bits = wire.LANE_BITS
    assert row[12] == bits["input_tokens"] | bits["cache_read_tokens"]
    assert row[11] == sum(bits.values()) - row[12]
    assert row[15] == 1
    # The pure reduction agrees with the stored row in every permutation.
    with closing(_cache(world)) as conn:
        observations = world.ingest._observation_rows(conn, "1 = 1", ())
    assert len(observations) == 3
    accepted = {world.ingest.reduce_attempt(p) for p in _perms(observations)}
    assert len(accepted) == 1


def _cache(world):
    return world.ns["open_cache_db"]()


def _perms(items):
    import itertools
    return list(itertools.permutations(items))


def test_observation_identity_separates_provenance_and_absent_zero(world):
    """Detects an explicit zero merged with an absent counter, and two
    timestamp provenances collapsed into one observation: each is its own
    retained observation of the one attempt, the zero lane is present with
    value 0, the absent lane contributes nothing, and no conflict is raised
    (§6.4 observation identity, §6.5 unanimity)."""
    profile = world.tmp / "p" / ".gemini"
    cid = B.native_id(43)
    zero = (120, 30, 0, 40, 8, 22)
    absent = (120, 30, None, 40, 8, 22)
    make_store(profile / "antigravity/conversations" / f"{cid}.db",
               [(10, gen_blob(primary=B.usage("z", tokens=zero), stamp=ts(B.BASE_TIME + 10)))])
    make_store(profile / "antigravity-backup/conversations" / f"{cid}.db",
               [(10, gen_blob(primary=B.usage("z", tokens=absent), stamp=ts(B.BASE_TIME + 10)))])
    roots = roots_of(profile.parent)
    assert world.sync(world.discover(*roots)).state == "complete"
    evidences = world.rows("SELECT evidence, cache_write_tokens FROM antigravity_observations")
    assert sorted(e[1] is None for e in evidences) == [False, True]
    assert len({e[0] for e in evidences}) == 2
    (row,) = world.attempts()
    assert row[7] == 0 and row[11] & wire.LANE_BITS["cache_write_tokens"]
    assert row[12] == 0 and row[15] == 0
    # Provenance is part of identity: the same counters under a different
    # timestamp provenance are a distinct observation, not the same one.
    rec = by_slot(decode(profile / "antigravity/conversations" / f"{cid}.db"))
    (one,) = [r for r in rec.values() if r.code in wire.ATTEMPT_CODES]
    other = dataclass_replace(one, timestamp_provenance=wire.PROV_ENCLOSING)
    assert wire.observation_evidence(one) != wire.observation_evidence(other)


def test_equal_native_ids_stay_provider_separated(world):
    """Detects an Antigravity conversation merged with a Claude or Codex one
    sharing its native ID, or two Antigravity lineages merged: the minted keys
    differ by provider and by lineage (§6.1)."""
    import _lib_source_identity as identity
    native = B.native_id(44)
    lineage = identity.source_root_key("/x/.gemini\0" + "0")
    keys = {identity.canonical_identity_from_root_key(p, "conversation", lineage, native, None)
            for p in ("antigravity", "codex", "claude")}
    assert len(keys) == 3
    first, second = world.tmp / "a", world.tmp / "b"
    for home in (first, second):
        make_store(home / ".gemini/antigravity/conversations" / f"{native}.db",
                   [(10, gen_blob(primary=B.usage("same-response"), stamp=ts(B.BASE_TIME)))])
    world.sync(world.discover(first / ".gemini/antigravity", second / ".gemini/antigravity"))
    rows = world.rows("SELECT conversation_key, lineage_root_key FROM antigravity_attempts")
    assert len(rows) == 2 and len({r[0] for r in rows}) == 2 and len({r[1] for r in rows}) == 2


# ── F4: read safety through the ledger, and the overlap refusal ───────────

def test_wal_only_committed_call_counted_and_tree_unchanged(world):
    """Detects a committed WAL-only call missed (a parent reading the main
    file alone) and any write into the producer tree: a store whose second
    call lives only in its WAL counts both calls, and the producer tree's
    names, sizes, mtimes and bytes are unchanged (§6.3, F4)."""
    root = world.tmp / ".gemini/antigravity"
    live = LiveStore(root / "conversations")
    live.commit(11, "wal-only")
    assert live.side("-wal").stat().st_size > 0
    before = tree_state(world.tmp / ".gemini")
    result = world.sync(world.discover())
    assert result.state == "complete", result
    assert world.calls() == ["wal-base", "wal-only"]
    assert tree_state(world.tmp / ".gemini") == before
    # The read path: one snapshot holds the selection and its attempts, with
    # an inline sync unless skipped.
    for skip in (True, False):
        read = world.ingest.get_antigravity_entries(None, None, skip_sync=skip)
        try:
            assert sorted(r.response_id for r in read.attempts) == ["wal-base", "wal-only"]
            assert read.conn_snapshot.in_transaction
            assert (read.sync is None) if skip else (read.sync.state == "complete")
        finally:
            read.close()
    assert tree_state(world.tmp / ".gemini") == before
    live.close()


def _writer_rounds(live: "LiveStore", start: int, rounds: int) -> "list[tuple]":
    progress = []
    for i in range(rounds):
        live.commit(start + i, f"ckpt-{start + i}")
        progress.append(tuple(live.conn.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()))
    return progress


def test_active_writer_checkpoint_progress_matches_control(world, monkeypatch):
    """Detects a sync that holds a producer read lock or snapshot (blocking
    or shortening the producer's checkpoints) while it reads: a live writer
    commits and checkpoints while each sync's child copies its store, and
    every checkpoint's (busy, log, checkpointed) equals a control run of the
    same writes with no reader (§6.3, F4 writer)."""
    import threading
    live = LiveStore(world.tmp / ".gemini/antigravity/conversations")
    control = LiveStore(world.tmp / "control")
    live.conn.close()  # the writer runs on its own thread
    live.conn = sqlite3.connect(live.path, check_same_thread=False)
    live.conn.execute("PRAGMA wal_autocheckpoint=0")
    real = world.ingest.snap.run_child
    observed, offset = [], [100]

    def concurrent(request, *, timeout_s=60.0, argv=None, on_start=None):
        start = offset[0]
        offset[0] += 10
        writer = threading.Thread(
            target=lambda: observed.append((start, _writer_rounds(live, start, 10))))
        writer.start()
        try:
            return real(request, timeout_s=timeout_s, argv=argv)
        finally:
            writer.join(120)
    monkeypatch.setattr(world.ingest.snap, "run_child", concurrent)
    for _ in range(3):
        world.sync(world.discover())
    try:
        assert [start for start, _ in observed] == [100, 110, 120]
        for start, progress in observed:
            assert progress == _writer_rounds(control, start, 10)
            assert all(busy == 0 and log == done for busy, log, done in progress)
    finally:
        live.close()
        control.close()
    assert "wal-base" in world.calls()


def test_symlinked_data_dir_accepts_snapshots_but_not_redirected_scratch(world):
    """Detects dropped calls with a linked data directory and scratch writes
    redirected outside it by a second symlink."""
    data = world.app_dir.rename(world.tmp / "external")
    world.app_dir.symlink_to(data, target_is_directory=True)
    home = stage(world.tmp, "cli")
    discovery = world.discover(home=home)
    before = tree_state(home)

    result = world.sync(discovery)
    assert result.state == "complete", result
    assert world.calls() == ["cli-primary"]
    assert world.ingest.witness_path(data).is_file()

    scratch = data / snap.SCRATCH_DIRNAME
    scratch.rmdir()  # The snapshot child left no private copies.
    scratch.symlink_to(home, target_is_directory=True)
    with pytest.raises(NotADirectoryError):
        world.sync(discovery, rebuild=True)
    assert tree_state(home) == before


def _overlap_cases(tmp_path: Path):
    home = tmp_path / "home"
    root = home / ".gemini/antigravity"
    make_store(root / "conversations" / f"{B.native_id(45)}.db",
               [(10, gen_blob(primary=B.usage("o"), stamp=ts(B.BASE_TIME)))])
    (root / "existing-data").mkdir()
    link = tmp_path / "linked-data"
    link.symlink_to(root / "linked-target", target_is_directory=True)
    return home, root, {"nonexistent": root / "cctally-data",
                        "existing": root / "existing-data",
                        "symlinked": link}


@pytest.mark.parametrize("data_case", ["nonexistent", "symlinked"])
@pytest.mark.parametrize("argv", [["cache-sync"], ["antigravity", "daily"], ["project", "--source", "all"]])
def test_data_dir_overlap_refused_before_any_write(tmp_path, data_case, argv):
    """Detects cctally writing its cache, locks, logs or a migrated legacy
    directory into an Antigravity store root: with the data directory equal
    to or inside a root (nonexistent, existing or reached through a symlink)
    an Antigravity-selecting command exits 2 with the §3 Q4 line, and the
    producer tree is unchanged to the byte (§6.7). An abbreviated
    ``--source`` (which argparse accepts) used to skip the pre-parse probe,
    so the legacy-directory migration could write inside the root; so did
    ``budget --vendor=antigravity`` and ``config set budget.antigravity.…``
    (#1145 S2 writers), which carry ``antigravity`` only inside a token."""
    home, root, cases = _overlap_cases(tmp_path)
    before = tree_state(root)
    env = os.environ.copy()
    env.update({"HOME": str(home), "CCTALLY_DATA_DIR": str(cases[data_case]),
                "CCTALLY_DISABLE_DEV_AUTODETECT": "1", "CCTALLY_DISABLE_UPDATE_CHECK": "1",
                "TZ": "Etc/UTC"})
    env.pop("ANTIGRAVITY_DATA_DIR", None)
    ran = subprocess.run([sys.executable, str(CCTALLY), *argv], text=True,
                         capture_output=True, env=env, timeout=120)
    assert ran.returncode == 2, (ran.stdout, ran.stderr)
    if argv[0] in ("budget", "config"):
        assert ran.stderr.strip() == (
            f"cctally {argv[0]}: the cctally data directory is inside an Antigravity"
            " data directory; cctally will not write there.")
    else:
        prefix = " ".join(argv[:2]) if argv[0] == "antigravity" else argv[0]
        assert ran.stderr.strip() == (
            f"{prefix}: Antigravity data is not read because the cctally data"
            " directory is inside an Antigravity data directory.")
    assert tree_state(root) == before
    assert not (home / ".local").exists()


@pytest.mark.parametrize("flags", [(), ("--no-sync",)], ids=["sync", "no-sync"])
def test_dashboard_refuses_a_data_dir_inside_an_antigravity_root(
        world, monkeypatch, capsys, flags):
    """Detects a dashboard that starts with its data directory inside an
    Antigravity root and then writes its caches, locks and snapshots beside
    the user's conversations. ``--no-sync`` still opens and writes stores,
    so it is refused too (#1146 S3 §6.2)."""
    home, root, cases = _overlap_cases(world.tmp)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(sys.modules["_cctally_core"], "APP_DIR", cases["existing"])
    reached = []
    monkeypatch.setitem(world.ns, "cmd_dashboard", lambda _args: reached.append("served"))
    monkeypatch.setitem(world.ns, "_migrate_legacy_data_dir",
                        lambda: reached.append("migrated"))
    before = tree_state(root)
    assert world.ns["main"](["dashboard", *flags]) == 2
    assert capsys.readouterr().err.strip() == (
        "dashboard: Antigravity data is not read because the cctally data"
        " directory is inside an Antigravity data directory.")
    assert reached == [] and tree_state(root) == before


def test_overlap_predicate_and_entry_points(world):
    """Detects the refusal applied to a Claude- or Codex-only selection (a
    working command blocked), a root inside the data directory taken for an
    overlap, or an Antigravity selection that parses at HEAD left
    unrefused (§6.7)."""
    ingest = world.ingest
    home, root, cases = _overlap_cases(world.tmp)
    discovery = world.discover(home=home)
    for case, data_dir in cases.items():
        assert ingest.antigravity_overlap(data_dir, discovery), case
    assert not ingest.antigravity_overlap(home / ".gemini", discovery)
    assert not ingest.antigravity_overlap(world.tmp / "elsewhere", discovery)
    assert not (root / "cctally-data").exists()
    parser = world.ns["build_parser"]()
    diff_windows = ["--a", "last-week", "--b", "this-week"]
    analytics = {"project": [], "diff": diff_windows,
                 "range-cost": ["--start", "2026-11-01T00:00:00Z"],
                 "cache-report": [], "explain": []}
    refused = [["cache-sync"], ["cache-sync", "--source", "all"],
               ["cache-sync", "--source", "antigravity"]] + [
        ["antigravity", leaf] for leaf in ("daily", "weekly", "monthly", "session")]
    # I6: direct and `all` analytics and explain, and the analytics leaves.
    for command, extra in analytics.items():
        for source in ("antigravity", "all"):
            refused.append([command, "--source", source, *extra])
        refused.append(["antigravity", command, *extra])
    allowed = [["cache-sync", "--source", "claude"], ["cache-sync", "--source", "codex"],
               ["project", "--source", "codex"], ["project"],
               ["diff", "--source", "codex", *diff_windows],
               ["explain", "--source", "codex"], ["explain"],
               ["claude", "explain"], ["codex", "explain"],
               ["report", "--source", "codex"], ["report"], ["daily"], ["doctor"],
               ["setup", "--antigravity", "--status"],
               ["setup", "--antigravity", "--dry-run"], ["dashboard-perf"]]
    # #1145 S2 §6.1, §6.10: a report whose sources include Antigravity and
    # setup's mutating Antigravity modes.
    refused += [["report", "--source", "antigravity"], ["report", "--source", "all"],
                ["setup", "--antigravity"], ["setup", "--antigravity", "--uninstall"],
                ["budget", "--vendor", "antigravity"],
                ["budget", "unset", "--vendor=antigravity"],
                ["budget", "--source", "antigravity"],
                ["budget", "unset", "--source=antigravity"],
                ["config", "set", "budget.antigravity.amount_usd", "5"],
                ["config", "unset", "budget.antigravity"]]
    allowed += [["budget"], ["budget", "--vendor", "codex"],
                ["budget", "--source", "codex"],
                ["config", "get", "budget.antigravity"],
                ["config", "set", "display.tz", "Etc/UTC"]]
    for argv in refused:
        assert ingest.invocation_includes_antigravity(parser.parse_args(argv)), argv
    for argv in allowed:
        assert not ingest.invocation_includes_antigravity(parser.parse_args(argv)), argv


@pytest.mark.parametrize("layout, expected", [
    ("default-missing", True),
    ("default-conversations-is-a-file", False),
])
def test_live_absence_matches_the_inventory_outcome(world, layout, expected):
    """The receipt-less `absent` (spec Appendix D, D2) must not certify a
    machine as having no Antigravity data when the inventory would not: a
    mistyped `ANTIGRAVITY_DATA_DIR` entry or a root whose `conversations`
    entry is not a directory would otherwise be shown as the healthy absent
    line instead of an unreadable store, and a root that has a
    `conversations` directory would hide its calls behind "no store"."""
    gemini = world.tmp / ".gemini" / "antigravity"
    named = None
    if layout == "default-root-without-conversations":
        gemini.mkdir(parents=True)
    elif layout == "default-root-with-conversations":
        (gemini / "conversations").mkdir(parents=True)
    elif layout == "default-conversations-is-a-file":
        gemini.mkdir(parents=True)
        (gemini / "conversations").write_text("")
    elif layout == "named-override-missing":
        named = world.tmp / "no-such-antigravity"
    elif layout == "named-override-empty-dir":
        named = world.tmp / "antigravity-elsewhere"
        named.mkdir()
    discovery = world.discover(named) if named is not None else world.discover()
    assert world.ingest.roots_absent_now(discovery) is expected


def test_child_argv_seam_is_production_inert(world, monkeypatch):
    """Detects the ``-P`` test argv leaking into production: the ingest
    module's one child seam is ``None`` as shipped, and with it unset the
    sync hands ``run_child`` no argv, so the child runs under
    ``child_argv()`` (``-I``)."""
    tree = ast.parse((BIN / "_cctally_antigravity_ingest.py").read_text(encoding="utf-8"))
    assigned = [n.value for n in ast.walk(tree) if isinstance(n, ast.AnnAssign)
                and getattr(n.target, "id", None) == "_CHILD_ARGV_OVERRIDE"]
    assert len(assigned) == 1 and ast.literal_eval(assigned[0]) is None
    monkeypatch.setattr(world.ingest, "_CHILD_ARGV_OVERRIDE", None)
    seen = []

    def spy(request, *, timeout_s=60.0, argv=None, on_start=None):
        seen.append(argv)
        return snap.ChildResult({}, None, False, 0, False, None, "")
    monkeypatch.setattr(world.ingest.snap, "run_child", spy)
    make_store(world.tmp / ".gemini/antigravity/conversations" / f"{B.native_id(46)}.db",
               [(10, gen_blob(primary=B.usage("s"), stamp=ts(B.BASE_TIME)))])
    result = world.sync(world.discover())
    assert seen == [None] and result.state == "incomplete"
    assert world.ingest.snap.child_argv()[1] == "-I"


def test_descriptor_trace_seam_is_production_inert(tmp_path, monkeypatch):
    """Detects the §11.2 acceptance instrumentation leaking into production:
    with ``CCTALLY_ANTIGRAVITY_DESCRIPTOR_TRACE`` and
    ``CCTALLY_ANTIGRAVITY_RENDEZVOUS`` unset, a copy pass over a store with
    all three producer files writes no trace line and never waits on a FIFO."""
    monkeypatch.delenv(snap.ENV_DESCRIPTOR_TRACE, raising=False)
    monkeypatch.delenv(snap.ENV_RENDEZVOUS, raising=False)

    def refuse(*_a, **_k):
        raise AssertionError("acceptance instrumentation ran with its variables unset")
    monkeypatch.setattr(snap, "_trace_append", refuse)
    monkeypatch.setattr(snap, "_rendezvous_with", refuse)
    live = LiveStore(tmp_path / "live")
    live.commit(12, "inert-a")
    db = live.snapshot(tmp_path / "producer")
    live.close()
    assert all(side(db, s).exists() for s in ("", "-wal", "-shm")), "validity: all three files"
    lines = []
    snap.run_request({"scratch": scratch_dir(tmp_path), "budget_s": 30.0,
                      "units": [unit_for(db)]}, lines.append)
    assert lines[0]["outcome"] == snap.OUTCOME_ADMITTED
    assert "inert-a" in response_ids(lines[0]["records"])


# ── F15: the documented lock slot ─────────────────────────────────────────

def _probe(path, mode) -> bool:
    """Whether a fresh open file description could take ``mode`` now."""
    import fcntl
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, mode | fcntl.LOCK_NB)
        fcntl.flock(fd, fcntl.LOCK_UN)
        return True
    except BlockingIOError:
        return False
    finally:
        os.close(fd)


def test_antigravity_writer_takes_documented_lock_slot(world, monkeypatch):
    """Detects an Antigravity write transaction outside the §6.7 order (the
    maintenance lock shared, then ``cache.db.lock`` and
    ``cache.db.antigravity.lock`` exclusive, the Codex lock untouched), a
    phase that writes without its locks, and a lock-event file written while
    the locks are held: every plan, bind, install and finish transaction,
    and the projection's owner step and every drain transaction (§6.12),
    holds exactly that set, and the events reach the file after release."""
    import _cctally_read_model_owner as owner
    import fcntl
    core = sys.modules["_cctally_core"]
    held_states = []

    def hook(phase, event, t_ns):
        if event == "acquired":
            held_states.append((phase, (
                _probe(core.CACHE_LOCK_MAINTENANCE_PATH, fcntl.LOCK_SH),
                _probe(core.CACHE_LOCK_MAINTENANCE_PATH, fcntl.LOCK_EX),
                _probe(core.CACHE_LOCK_PATH, fcntl.LOCK_SH),
                _probe(core.CACHE_LOCK_ANTIGRAVITY_PATH, fcntl.LOCK_SH),
                _probe(core.CACHE_LOCK_CODEX_PATH, fcntl.LOCK_EX))))
    monkeypatch.setattr(world.ingest, "LOCK_EVENT_HOOK", hook)
    events = world.tmp / "lock-events.jsonl"
    monkeypatch.setenv("CCTALLY_ANTIGRAVITY_LOCK_EVENTS", str(events))
    make_store(world.tmp / ".gemini/antigravity/conversations" / f"{B.native_id(47)}.db",
               [(10, gen_blob(primary=B.usage("l"), stamp=ts(B.BASE_TIME)))])
    with closing(world.ns["open_cache_db"]()) as conn:
        assert owner.arm_owner_phase(conn).armed
    assert world.sync(world.discover()).state == "complete"
    with closing(world.ns["open_cache_db"]()) as conn:
        selection = world.ingest.resolve_selection(conn, world.discover())
        assert owner.antigravity_owner_step(
            conn, deadline=time.monotonic() + 30,
            selection=selection).label == "drained"
    phases = ("plan", "bind", "install", "finish", "collect", "owner_step", "drain")
    assert {phase for phase, _ in held_states} == set(phases)
    assert all(state == (True, False, False, False, True) for _, state in held_states), held_states
    lines = [json.loads(x) for x in events.read_text(encoding="utf-8").splitlines()]
    for phase in phases:
        sequence = [e["event"] for e in lines if e["phase"] == phase]
        assert sequence[:3] == ["acquire", "acquired", "release"], (phase, sequence)
        stamps = [e["t_ns"] for e in lines if e["phase"] == phase][:3]
        assert stamps == sorted(stamps)


def test_antigravity_writer_yields_to_a_fresh_claude_waiter(world, monkeypatch):
    """Detects an Antigravity write transaction that takes ``cache.db.lock``
    ahead of a registered Claude hook (the §11.3 F15 failure: about a quarter
    of the hooks overlapping a scan skipped their own Claude ingest), one that
    keeps a lock set it took just as a waiter registered, and one that waits
    past its own deadline: while a fresh #1055 waiter record exists no lock
    set is held; the writer proceeds once the waiter is released; a waiter
    that outlives the deadline ends it contended without running the body."""
    import _lib_codex_drain_admission as adm
    ingest = world.ingest
    world.ns["open_cache_db"]().close()
    events: list = []
    monkeypatch.setattr(ingest, "LOCK_EVENT_HOOK",
                        lambda phase, event, t_ns: events.append((phase, event)))
    deadline = adm._monotonic_ns() + 5_000_000_000

    # 1. A waiter registered before the transaction: back off, then proceed
    # once the hook releases it (here after three short polls).
    waiter = adm.ClaudeWaiter.register(world.app_dir, deadline_ns=deadline)
    assert waiter is not None
    slept: list = []

    def sleep(seconds):
        slept.append(seconds)
        assert ("plan", "acquired") not in events, "took the locks while waiting"
        if len(slept) == 3:
            waiter.release()
    monkeypatch.setattr(adm, "_sleep", sleep)
    with closing(world.ns["open_cache_db"]()) as conn:
        with ingest.antigravity_write_transaction(conn, "plan"):
            pass
    assert len(slept) == 3 and all(s <= adm.SHORT_POLL_SECONDS for s in slept)
    assert events.count(("plan", "acquired")) == 1

    # 2. A waiter that registers while the set is being taken: the set is
    # released at once (an acquired/release pair) and retaken after it ends.
    events.clear()
    slept.clear()
    real_acquire = ingest.acquire_ordered_flocks
    late: list = []

    def acquire(locks, **kwargs):
        held = real_acquire(locks, **kwargs)
        if not late:
            late.append(adm.ClaudeWaiter.register(world.app_dir, deadline_ns=deadline))
        return held

    def sleep_late(seconds):
        slept.append(seconds)
        late[0].release()
    monkeypatch.setattr(ingest, "acquire_ordered_flocks", acquire)
    monkeypatch.setattr(adm, "_sleep", sleep_late)
    ran: list = []
    with ingest.antigravity_locks("drain"):
        ran.append(adm.claude_waiter_fresh(world.app_dir))
    assert ran == [False]
    assert [e for _p, e in events] == [
        "acquire", "acquired", "release", "acquired", "release"]
    monkeypatch.setattr(ingest, "acquire_ordered_flocks", real_acquire)

    # 3. A waiter outliving the transaction's deadline: contended, no body.
    events.clear()
    monkeypatch.setattr(adm, "_sleep", time.sleep)
    stuck = adm.ClaudeWaiter.register(world.app_dir, deadline_ns=deadline)
    try:
        started = time.monotonic()
        with pytest.raises(ingest.AntigravityLockContended):
            with ingest.antigravity_locks("drain", timeout=0.2):
                pytest.fail("ran the body behind a fresh waiter")
        assert 0.2 <= time.monotonic() - started < 2.0
    finally:
        stuck.release()
    assert ("drain", "acquired") not in events


def test_reinstall_rereduces_only_the_attempts_it_changes(world, monkeypatch):
    """Detects an install hold that grows with a store's history (§6.7, F15;
    the §11.3 failure: each reinstall of the WAL-only store re-reduced all of
    its ~500 retained attempts, each through a full scan of every
    observation, for a 220 ms hold): a store that gains one call re-reduces
    that call only, the ledger is unchanged otherwise, and an existing
    attempt's observations are read through an index rather than a scan."""
    ingest = world.ingest
    store = make_store(
        world.tmp / ".gemini/antigravity/conversations" / f"{B.native_id(48)}.db",
        [(10 + i, gen_blob(primary=B.usage(f"r{i}"), stamp=ts(B.BASE_TIME + i)))
         for i in range(6)])
    assert world.sync(world.discover()).state == "complete"
    before = world.attempts()
    reduced: list = []
    plans: list = []
    real_recompute = ingest._recompute_attempt
    real_rows = ingest._observation_rows

    def recompute(walk, txn, lineage, native, response_id, new_ids):
        reduced.append(response_id)
        return real_recompute(walk, txn, lineage, native, response_id, new_ids)

    def rows(conn, where, params):
        plans.append(conn.execute("EXPLAIN QUERY PLAN "
                                  + ingest._observation_rows_sql(where),
                                  params).fetchall())
        return real_rows(conn, where, params)
    monkeypatch.setattr(ingest, "_recompute_attempt", recompute)
    monkeypatch.setattr(ingest, "_observation_rows", rows)
    with closing(sqlite3.connect(store)) as db:
        db.execute("INSERT INTO gen_metadata (idx, data) VALUES (?, ?)",
                   (30, gen_blob(primary=B.usage("r6"), stamp=ts(B.BASE_TIME + 30))))
        db.commit()
    assert world.sync(world.discover()).state == "complete"
    assert reduced == ["r6"]
    after = world.attempts()
    assert [r for r in after if r[1] != "r6"] == before
    assert sorted(r[1] for r in after) == [f"r{i}" for i in range(7)]
    # The existing-attempt form of the observation read is index-driven.
    with closing(world.ns["open_cache_db"]()) as conn:
        plan = conn.execute(
            "EXPLAIN QUERY PLAN " + ingest._observation_rows_sql(
                "(o.attempt_id = ? OR o.id IN (?))"), (1, 1)).fetchall()
    assert not any(str(step[-1]).startswith("SCAN o") for step in plan), plan
    assert plans and not any(str(step[-1]).startswith("SCAN o")
                             for plan_ in plans for step in plan_), plans


# ── F5: retention, absence and loss ───────────────────────────────────────

def _support(world, discovery=None):
    """``{response_id: current_support}`` through the read path."""
    with closing(world.ns["open_cache_db"]()) as conn:
        selection = world.ingest.resolve_selection(conn, discovery or world.discover())
        rows = world.ingest.read_attempts(conn, selection, resolved_only=False)
    return {r.response_id: r.current_support for r in rows}


def _present(world):
    return dict(world.rows("SELECT canonical_path, present FROM antigravity_sources"))


def _store(root: Path, cid: str, rid: str, idx: int = 10, tokens=(120, 30, 7, 40, 8, 22)):
    return make_store(root / "conversations" / f"{cid}.db",
                      [(idx, gen_blob(primary=B.usage(rid, tokens=tokens),
                                      stamp=ts(B.BASE_TIME + idx)))])


def test_absent_moved_and_pruned_sources_keep_attempts(world):
    """Detects absence read as deletion: a counted store moved to another root
    of its profile, then replaced by its pruned shape, then deleted, keeps its
    one call counted throughout; only its current support changes (§6.7
    absence is not deletion)."""
    home = stage(world.tmp, "retention", name="h")
    cli = home / ".gemini/antigravity-cli/conversations"
    (store,) = cli.glob("*.db")
    discovery = world.discover(home=home)
    assert world.sync(discovery).state == "complete"
    assert world.calls() == ["retained-primary"]
    moved = home / ".gemini/antigravity/conversations" / store.name
    moved.parent.mkdir(parents=True)
    os.rename(store, moved)
    assert world.sync(discovery).state == "complete"
    assert world.calls() == ["retained-primary"]
    assert _present(world) == {str(store.resolve(strict=False)): 0, str(moved.resolve()): 1}
    assert _support(world, discovery) == {"retained-primary": True}
    shutil.copyfile(corpus("retention", "pruned-db"), moved)
    assert world.sync(discovery).state == "complete"
    assert world.calls() == ["retained-primary"]
    assert _support(world, discovery) == {"retained-primary": False}
    moved.unlink()
    assert world.sync(discovery).state == "complete"
    (row,) = world.attempts()
    assert tuple(row[5:11]) == oracle_vector(oracle_attempts("retention")[0])
    assert _present(world)[str(moved.parent.resolve() / moved.name)] == 0
    assert _support(world, discovery) == {"retained-primary": False}


def test_unchanged_reread_and_append_keep_current_support(world, monkeypatch):
    """Detects an unchanged store re-copied or losing its current image, and a
    mirror append dropping the records it already held: a second walk affirms
    the database unchanged without a copy (support kept, no new image), and an
    appended mirror's new image holds the old records plus the new line
    (§6.7 install, §6.3 mirror append)."""
    root = world.tmp / ".gemini/antigravity"
    _store(root, B.native_id(50), "u1")
    mirror = root / "brain" / B.native_id(51) / ".system_generated/logs/transcript.jsonl"
    mirror.parent.mkdir(parents=True)
    line = {"type": "PLANNER_RESPONSE", "input_tokens": 5, "output_tokens": 1}
    mirror.write_text(json.dumps(line) + "\n", encoding="utf-8")
    first = world.sync(world.discover())
    assert first.state == "complete" and first.stores_read == 2
    images = world.rows("SELECT source_id, image_seq FROM antigravity_images")
    second = world.sync(world.discover())
    assert second.state == "complete" and second.stores_read == 0 and second.unchanged == 2
    assert world.rows("SELECT source_id, image_seq FROM antigravity_images") == images
    assert _support(world) == {"u1": True}
    with mirror.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({**line, "input_tokens": 6}) + "\n")
    third = world.sync(world.discover())
    assert third.state == "complete" and third.stores_read == 1
    members = world.rows(
        "SELECT m.image_seq, COUNT(*) FROM antigravity_image_members m"
        " JOIN antigravity_sources s ON s.source_id = m.source_id"
        " WHERE s.kind = 'planner_mirror' GROUP BY m.image_seq ORDER BY m.image_seq")
    # The replaced image's membership is collected with it (#1146 S3 §6.3).
    assert members == [(2, 2)]
    assert _support(world) == {"u1": True}
    assert world.calls() == ["u1"]
    # `unchanged` is affirmative only against the current image's own
    # fingerprint: a child answer naming any other fingerprint is not reached.
    import dataclasses
    real = world.ingest.snap.run_child

    def stale(request, *, timeout_s=60.0, argv=None, on_start=None):
        result = real(request, timeout_s=timeout_s, argv=argv)
        for key, unit in list(result.units.items()):
            if unit.outcome == snap.OUTCOME_UNCHANGED and unit.kind == snap.KIND_DB:
                main = dict(unit.fingerprint["main"], mtime_ns=1)
                result.units[key] = dataclasses.replace(
                    unit, fingerprint=dict(unit.fingerprint, main=main))
        return result
    monkeypatch.setattr(world.ingest.snap, "run_child", stale)
    fourth = world.sync(world.discover())
    assert fourth.state == "incomplete" and fourth.unchanged == 1
    assert fourth.outcomes.get(wire.STORE_NOT_REACHED) == 1


def test_unchanged_reappearance_restores_presence(world):
    """Detects a store that returns unchanged left absent (its call reported
    without a source): its directory leaving publishes absence; renaming it
    back, the store's bytes and inode metadata unchanged, is affirmed
    unchanged and present again, with its
    ``pop`` advanced so a receipt taken before cannot certify (§6.0, §6.7)."""
    root = world.tmp / ".gemini/antigravity"
    _store(root, B.native_id(52), "back")
    aside = root / "conversations.aside"
    world.sync(world.discover())
    # Renaming the directory leaves the store's own inode metadata unchanged.
    os.rename(root / "conversations", aside)
    assert world.sync(world.discover()).state == "complete"
    assert world.rows("SELECT last_outcome FROM antigravity_roots WHERE root_path = ?",
                      (str(root.resolve()),)) == [("absent",)]
    assert set(_present(world).values()) == {0}
    pop_absent = world.rows("SELECT pop FROM antigravity_sources")[0][0]
    os.rename(aside, root / "conversations")
    result = world.sync(world.discover())
    assert result.state == "complete" and result.unchanged == 1 and result.stores_read == 0
    assert set(_present(world).values()) == {1}
    assert world.rows("SELECT pop FROM antigravity_sources")[0][0] > pop_absent
    assert _support(world) == {"back": True}


def test_older_or_failed_walk_never_publishes_absence_or_receipt(world, monkeypatch):
    """Detects a stale receipt certifying, and absence published by a walk
    that did not see the whole root: an unreadable root's walk is incomplete,
    writes no receipt and keeps its sources present; a walk superseded by a
    newer walk over the same roots publishes neither absence nor a receipt,
    and the admission rule certifies only the newest complete walk (§6.0)."""
    ingest = world.ingest
    root = world.tmp / ".gemini/antigravity"
    keep = _store(root, B.native_id(53), "keep")
    gone = _store(root, B.native_id(54), "gone")
    first = world.sync(world.discover())
    assert first.state == "complete" and first.receipt_written

    def admitted():
        with closing(world.ns["open_cache_db"]()) as conn:
            selection = ingest.resolve_selection(conn, world.discover())
            return ingest.admission(conn, selection)
    assert admitted().certified and admitted().receipt.walk_seq == first.walk_seq

    conversations = root / "conversations"
    os.chmod(conversations, 0)
    try:
        failed = world.sync(world.discover())
    finally:
        os.chmod(conversations, 0o755)
    assert failed.state == "incomplete" and not failed.receipt_written
    assert set(_present(world).values()) == {1}
    assert admitted().receipt.walk_seq == first.walk_seq
    outcome = world.rows("SELECT last_outcome FROM antigravity_roots WHERE root_path = ?",
                         (str(root.resolve()),))
    assert outcome == [(wire.STORE_UNREADABLE,)]
    assert not admitted().certified  # the root's outcome changed after the receipt

    # A walk whose inventory missed `gone` is overtaken by a newer complete
    # walk that sees it; the older walk must not publish `gone` absent.
    aside = world.tmp / "gone.db"
    os.rename(gone, aside)
    fired = []

    def overtake(phase):
        if phase == "bind" and not fired:
            fired.append(phase)
            os.rename(aside, gone)
            assert world.sync(world.discover()).state == "complete"
    monkeypatch.setattr(ingest, "_PHASE_HOOK", overtake)
    older = world.sync(world.discover())
    monkeypatch.setattr(ingest, "_PHASE_HOOK", None)
    assert fired and older.state == "superseded" and not older.receipt_written
    assert set(_present(world).values()) == {1}
    newest = world.rows("SELECT MAX(walk_seq) FROM antigravity_walks WHERE state = 'complete'")
    assert admitted().certified and admitted().receipt.walk_seq == newest[0][0]
    assert admitted().receipt.walk_seq > older.walk_seq
    assert keep.exists()


def test_rebuild_rescans_without_deleting(world):
    """Detects ``--rebuild`` deleting retained calls or trusting fingerprints:
    a rebuild re-copies every present store whatever its fingerprint and
    keeps the call of a store deleted since (§6.7 ``--rebuild``)."""
    root = world.tmp / ".gemini/antigravity"
    _store(root, B.native_id(55), "stays")
    doomed = _store(root, B.native_id(56), "doomed")
    world.sync(world.discover())
    doomed.unlink()
    result = world.sync(world.discover(), rebuild=True)
    assert result.state == "complete" and result.stores_read == 1 and result.unchanged == 0
    assert world.calls() == ["doomed", "stays"]
    observations = world.rows("SELECT COUNT(*) FROM antigravity_observations")[0][0]
    assert world.sync(world.discover(), rebuild=True).stores_read == 1
    assert world.rows("SELECT COUNT(*) FROM antigravity_observations")[0][0] == observations


def test_version_ahead_revert_and_reupgrade_keep_retained_call(world):
    """Detects a version-ahead revert or the re-upgrade dropping a retained
    call: a call accepted, its source pruned, the cache reverted to the 058
    head by the version-ahead heal and re-upgraded through 059 keeps the call
    present and counted (§6.6.4)."""
    db = sys.modules["_cctally_db"]
    home = stage(world.tmp, "retention", name="h")
    discovery = world.discover(home=home)
    world.sync(discovery)
    (store,) = (home / ".gemini/antigravity-cli/conversations").glob("*.db")
    shutil.copyfile(corpus("retention", "pruned-db"), store)
    world.sync(discovery)
    registry = list(db._CACHE_MIGRATIONS[:59])
    assert registry[-1].name == "059_antigravity_accounting"
    with closing(sqlite3.connect(sys.modules["_cctally_core"].CACHE_DB_PATH)) as conn:
        incarnation = conn.execute("SELECT value FROM cache_meta WHERE key ="
                                   " 'cache_incarnation_id'").fetchone()
        db._recover_version_ahead(conn, registry[:-1], "cache.db")
        assert conn.execute("PRAGMA user_version").fetchone()[0] == len(registry) - 1
        assert conn.execute("SELECT COUNT(*) FROM antigravity_attempts").fetchone()[0] == 1
    with closing(world.ns["open_cache_db"]()) as conn:
        assert db.accounting_admits_antigravity(conn)
        assert conn.execute("SELECT value FROM cache_meta WHERE key ="
                            " 'cache_incarnation_id'").fetchone() != incarnation
    result = world.sync(discovery)
    assert result.state == "complete"
    (row,) = world.attempts()
    assert row[1] == "retained-primary"
    assert tuple(row[5:11]) == oracle_vector(oracle_attempts("retention")[0])


# ── F5: the ledger witness ────────────────────────────────────────────────

class Crash(BaseException):
    """A process death injected at one witness protocol step."""


def witness_records(world) -> "list[dict]":
    path = world.app_dir / "antigravity-ledger-witness.log"
    if not path.exists():
        return []
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x]


def loss(world):
    with closing(world.ns["open_cache_db"]()) as conn:
        return world.ingest.witness_state(conn, world.app_dir)


def quarantine(world, monkeypatch, *, via_hook_tick=False):
    """The real corruption transition: the guarded opener observes a
    malformed image once and the opener quarantines the whole family."""
    cache_mod = sys.modules["_cctally_cache"]
    real_open = cache_mod._cache_open_guarded
    attempts = []

    def fail_once():
        attempts.append(1)
        if len(attempts) == 1:
            raise sqlite3.DatabaseError("database disk image is malformed")
        return real_open()
    # The family is damaged on disk, then the guarded opener reports the
    # malformed image before SQLite can discard the damaged sidecars.
    core = sys.modules["_cctally_core"]
    for suffix in ("", "-wal", "-shm"):
        member = Path(f"{core.CACHE_DB_PATH}{suffix}")
        if member.exists():
            member.write_bytes(b"not a sqlite database")
    monkeypatch.setattr(cache_mod, "_cache_open_guarded", fail_once)
    if via_hook_tick:
        import io
        monkeypatch.setenv("CCTALLY_DISABLE_UPDATE_CHECK", "1")
        monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b"{}"), encoding="utf-8"))
        world.ns["main"](["hook-tick", "--foreground", "--no-oauth"])
    else:
        world.ns["open_cache_db"]().close()
    monkeypatch.setattr(cache_mod, "_cache_open_guarded", real_open)
    assert attempts and list((world.app_dir / "quarantine").glob("cache.db-*"))


def _log_state(world):
    path = world.app_dir / "antigravity-ledger-witness.log"
    return path.read_bytes(), path.stat().st_mtime_ns


def test_witness_loss_states(world, tmp_path, monkeypatch, capsys):
    """Detects a lost call left undisclosed, a loss claimed before the lost
    roots were re-walked, a recovery reported as a loss, and a read path
    writing the log: after the real corruption transition the state is
    ``unknown``, stays ``unknown`` under an override walking one of the two
    witness roots, becomes a loss of exactly one when a same-day replacement
    leaves one baseline call unmatched, and is ``recovered`` when every
    source is present; ``witness_state`` never changes the log, nor do the
    report leaves (``--offline``) or ``pricing-check`` that read it (§6.6.4)."""
    home = world.tmp
    r1, r2 = home / ".gemini/antigravity", home / ".gemini/antigravity-cli"
    a1 = _store(r1, B.native_id(60), "a1")
    _store(r2, B.native_id(61), "b1")
    assert loss(world).state == "none"
    assert world.sync(world.discover()).state == "complete"
    assert loss(world).state == "none"
    a1.unlink()
    _store(r1, B.native_id(62), "c1", idx=12)
    quarantine(world, monkeypatch)
    assert world.attempts() == []
    before = _log_state(world)
    assert loss(world).as_json() == {"state": "unknown", "lostCalls": 0, "beforeDate": None}
    assert _log_state(world) == before
    assert world.sync(world.discover(r2)).state == "complete"
    assert loss(world).state == "unknown"
    assert world.sync(world.discover()).state == "complete"
    lost = loss(world)
    assert (lost.state, lost.lost_calls) == ("lost", 1) and lost.before_date
    assert [r for r in witness_records(world) if r["t"] == "loss"][0]["lostCalls"] == 1
    before = _log_state(world)
    assert loss(world) == lost and _log_state(world) == before
    # The report leaves and pricing-check read the log through the coverage
    # result and disclose the loss; none writes it.
    monkeypatch.setenv("ANTIGRAVITY_DATA_DIR", f"{r1},{r2}")
    capsys.readouterr()
    assert world.ns["main"](["antigravity", "daily", "--offline", "--json",
                             "--tz", "utc"]) == 0
    coverage = json.loads(capsys.readouterr().out)["coverage"]
    assert coverage["ledgerLoss"] == lost.as_json()
    assert world.ns["main"](["antigravity", "session", "--offline", "--tz", "utc"]) == 0
    assert "were lost with an earlier cache.db" in capsys.readouterr().out
    assert world.ns["main"](["pricing-check", "--offline", "--json"]) in (0, 1)
    assert _log_state(world) == before

    other = make_world(tmp_path / "recovered", monkeypatch)
    _store(other.tmp / ".gemini/antigravity", B.native_id(63), "d1")
    _store(other.tmp / ".gemini/antigravity-cli", B.native_id(64), "e1")
    other.sync(other.discover())
    quarantine(other, monkeypatch)
    assert loss(other).state == "unknown"
    other.sync(other.discover())
    assert loss(other).as_json() == {"state": "recovered", "lostCalls": 0, "beforeDate": None}
    assert [r["t"] for r in witness_records(other)][-1] == "recovered"


@pytest.mark.parametrize("step", ["after_prepare",
                                  "after_commit_record"])
def test_witness_protocol_survives_reversed_writers_and_crashes(world, monkeypatch, step):
    """Detects a crash at any witness step leaving an unclassified prepare,
    a reused sequence number, a committed ID with no attempt (or an attempt
    with no committed ID), and an older cache's writer appending after a
    newer epoch corrupting either epoch's records (§6.6.4)."""
    ingest = world.ingest
    root = world.tmp / ".gemini/antigravity"
    _store(root, B.native_id(66), "first")
    world.sync(world.discover())
    _store(root, B.native_id(67), "second")
    real_append = ingest._append_witness

    def inject(path, record):
        kind = record["t"]
        if step == "before_prepare" and kind == "prepare":
            raise Crash()
        if step == "before_commit_record" and kind == "commit":
            raise Crash()
        real_append(path, record)
        if (step, kind) in (("after_prepare", "prepare"), ("after_commit_record", "commit")):
            raise Crash()
    monkeypatch.setattr(ingest, "_append_witness", inject)
    with pytest.raises(Crash):
        world.sync(world.discover())
    monkeypatch.setattr(ingest, "_append_witness", real_append)
    assert world.sync(world.discover()).state == "complete"
    assert world.calls() == ["first", "second"]

    def check(w):
        with closing(w.ns["open_cache_db"]()) as conn:
            epoch = conn.execute("SELECT value FROM cache_meta WHERE key = ?",
                                 (ingest.META_LEDGER_EPOCH,)).fetchone()[0]
        own = [r for r in witness_records(w) if r.get("epoch") == epoch]
        prepares = {r["seq"]: r for r in own if r["t"] == "prepare"}
        closed = {r["seq"]: r["t"] for r in own if r["t"] in ("commit", "abort")}
        assert set(prepares) == set(closed), own
        seqs = [r["seq"] for r in own if r["t"] == "prepare"]
        assert seqs == sorted(seqs) and len(seqs) == len(set(seqs))
        committed = {i for seq, r in prepares.items() if closed[seq] == "commit"
                     for ids in r["ids"].values() for i in ids}
        current = {ingest.attempt_digest(r[0], r[1]) for r in w.attempts()}
        assert committed == current
        return epoch

    first_epoch = check(world)
    assert loss(world).state == "none"
    # Reversed writers: a newer cache (epoch two) writes, then the older
    # family (epoch one) returns and writes after it.
    core = sys.modules["_cctally_core"]
    family = [Path(f"{core.CACHE_DB_PATH}{suffix}") for suffix in ("", "-wal", "-shm")]
    aside_one = world.tmp / "epoch-one"
    aside_one.mkdir()
    for member in family:
        if member.exists():
            shutil.move(member, aside_one / member.name)
    assert world.sync(world.discover()).state == "complete"
    second_epoch = check(world)
    assert second_epoch != first_epoch and loss(world).state == "recovered"
    epoch_two_records = [r for r in witness_records(world) if r.get("epoch") == second_epoch]
    for member in family:
        if member.exists():
            member.unlink()
    for member in aside_one.iterdir():
        shutil.move(member, family[0].parent / member.name)
    _store(root, B.native_id(68), "third")
    assert world.sync(world.discover()).state == "complete"
    assert check(world) == first_epoch
    assert [r for r in witness_records(world) if r.get("epoch") == second_epoch] == \
        epoch_two_records
    assert loss(world).state == "recovered"


# ── F6: identity and lineage ──────────────────────────────────────────────

def _profiles(world):
    return world.rows("SELECT canonical_path, state, lineage_root_key, lineage_evidence"
                      " FROM antigravity_profiles ORDER BY profile_id")


def _active_lineage(world, profile: Path):
    rows = [r for r in _profiles(world)
            if r[0] == os.path.realpath(profile) and r[1] == "active"]
    assert len(rows) == 1, _profiles(world)
    return rows[0][2]


def _selected(world, discovery):
    with closing(world.ns["open_cache_db"]()) as conn:
        selection = world.ingest.resolve_selection(conn, discovery)
        rows = world.ingest.read_attempts(conn, selection, resolved_only=False)
    return selection, sorted(r.response_id for r in rows)


def _home(world, name: str, stores) -> Path:
    """``tmp/<name>/.gemini`` with ``stores`` = ``[(role dir, n, rid)]``."""
    profile = world.tmp / name / ".gemini"
    for role_dir, n, rid in stores:
        _store(profile / role_dir, B.native_id(n), rid)
    return profile


def test_roots_aliases_and_backups_count_once(world):
    """Detects a root walked twice because two names reach it (a symlink
    alias, a second spelling of the profile) and a backup copy counted as a
    second call: one profile, one owner, the alias recorded, one call
    (§6.2 aliases, §6.5)."""
    profile = _home(world, "p", [("antigravity", 70, "r70")])
    backup = profile / "antigravity-backup/conversations"
    backup.mkdir(parents=True)
    shutil.copyfile(profile / f"antigravity/conversations/{B.native_id(70)}.db",
                    backup / f"{B.native_id(70)}.db")
    alias = world.tmp / "alias"
    alias.symlink_to(profile / "antigravity", target_is_directory=True)
    spelling = world.tmp / "spelling"
    spelling.symlink_to(world.tmp / "p", target_is_directory=True)
    discovery = world.discover(profile / "antigravity", alias,
                               spelling / ".gemini/antigravity", profile / "antigravity-backup")
    assert len(discovery.roots) == 2
    assert world.sync(discovery).state == "complete"
    assert world.calls() == ["r70"]
    assert [r[0] for r in _profiles(world)] == [os.path.realpath(profile)]
    aliases = {r[0] for r in world.rows("SELECT alias_path FROM antigravity_root_aliases")}
    assert str(alias) in aliases


def test_backup_beside_live_original_counts_once(world):
    """Detects the backup root's byte copy counted beside its live original,
    the backup-only conversation dropped, or the backup outranking the live
    copy: the S0 backup case gives each call once in one lineage, the shared
    call selected from the live root (§6.5 rank)."""
    home = stage(world.tmp, "backup", name="b")
    assert world.sync(world.discover(home=home)).state == "complete"
    assert world.calls() == ["backup-only", "backup-primary"]
    assert len({r[-1] for r in world.attempts()}) == 1
    role = world.rows(
        "SELECT m.role FROM antigravity_attempts a JOIN antigravity_image_members m"
        " ON m.observation_id = a.selected_observation_id WHERE a.response_id ="
        " 'backup-primary'")
    assert {r[0] for r in role} == {"app"}


def test_move_binds_only_on_evidence_across_invocations(world):
    """Detects a moved profile starting a second history (calls counted
    twice), binding without continuity evidence, or a failing first store
    vetoing a passing later one: a move with its old path gone binds across
    invocations, one row per conversation; a move whose only shared store
    lost the old observations starts a new lineage (§6.2 binding)."""
    a = _home(world, "a", [("antigravity", 73, "m1"), ("antigravity", 74, "m2")])
    world.sync(world.discover(home=a.parent))
    lineage = _active_lineage(world, a)
    b = world.tmp / "b/.gemini"
    b.parent.mkdir()
    os.rename(a, b)
    # The first shared-ID store no longer holds the old observation; the
    # second still does.
    first = b / f"antigravity/conversations/{B.native_id(73)}.db"
    first.unlink()
    _store(b / "antigravity", B.native_id(73), "m9", idx=11)
    assert world.sync(world.discover(home=b.parent)).state == "complete"
    assert _active_lineage(world, b) == lineage
    retired = [r for r in _profiles(world) if r[1] == "retired"]
    assert [r[0] for r in retired] == [os.path.realpath(a)]
    assert json.loads(_profiles(world)[-1][3])["kind"] == "moved_from"
    assert world.calls() == ["m1", "m2", "m9"]
    assert len(world.rows("SELECT 1 FROM antigravity_conversations")) == 2

    e = _home(world, "e", [("antigravity", 75, "n1")])
    world.sync(world.discover(home=e.parent))
    old = _active_lineage(world, e)
    f = world.tmp / "f/.gemini"
    f.parent.mkdir()
    os.rename(e, f)
    (f / f"antigravity/conversations/{B.native_id(75)}.db").unlink()
    _store(f / "antigravity", B.native_id(75), "n2")
    world.sync(world.discover(home=f.parent))
    assert _active_lineage(world, f) != old


_BIND_CHILD = r"""
import json, os, pathlib, sys
sys.path.insert(0, sys.argv[1])
sys.path.insert(0, sys.argv[2])
import pytest
from conftest import load_script, redirect_paths
os.environ["CCTALLY_TEST_W9_DISABLE"] = "1"
ns = load_script()
patch = pytest.MonkeyPatch()
patch.setattr(sys.modules["_cctally_update"], "_spawn_detached", lambda command: True)
redirect_paths(ns, patch, pathlib.Path(sys.argv[3]))
import _cctally_antigravity_ingest as ingest
ingest._CHILD_ARGV_OVERRIDE = json.loads(sys.argv[5])


def barrier(phase):
    if phase == "bind":
        print("ready", flush=True)
        assert sys.stdin.readline().strip() == "go"


ingest._PHASE_HOOK = barrier
discovery = ingest.discover_antigravity_stores(
    env={"ANTIGRAVITY_DATA_DIR": sys.argv[4]}, home=pathlib.Path(sys.argv[3]))
with sys.modules["_cctally_core"].establish_authority("process"):
    conn = ns["open_cache_db"]()
    result = ingest.sync_antigravity_cache(conn, discovery=discovery)
    conn.close()
print(json.dumps({"state": result.state}), flush=True)
"""


def test_concurrent_overrides_bind_at_most_once(world):
    """Detects two concurrent invocations both binding one moved lineage (its
    history forked into two profiles): two processes, each naming one copy
    of the moved profile, meet at a barrier before the Bind transaction;
    exactly one binds and selecting both reports ``lineage_ambiguous``
    (§6.2, the F6 concurrency case)."""
    g = _home(world, "g", [("antigravity", 76, "c1")])
    world.sync(world.discover(home=g.parent))
    lineage = _active_lineage(world, g)
    h1, h2 = world.tmp / "h1/.gemini", world.tmp / "h2/.gemini"
    h1.parent.mkdir()
    os.rename(g, h1)
    shutil.copytree(h1, h2, symlinks=True)
    children = [subprocess.Popen(
        [sys.executable, "-c", _BIND_CHILD, str(REPO / "tests"), str(BIN), str(world.tmp),
         str(copy / "antigravity"), json.dumps(TEST_CHILD_ARGV)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        for copy in (h1, h2)]
    try:
        for child in children:
            assert child.stdout.readline().strip() == "ready", child.stderr.read()
        for child in children:
            child.stdin.write("go\n")
            child.stdin.flush()
        outputs = [child.communicate(timeout=120) for child in children]
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
    assert [c.returncode for c in children] == [0, 0], outputs
    lineages = [_active_lineage(world, h) for h in (h1, h2)]
    assert sorted(x == lineage for x in lineages) == [False, True]
    both = world.discover(h1 / "antigravity", h2 / "antigravity")
    selection, calls = _selected(world, both)
    assert [w["code"] for w in selection.lineage_warnings] == ["lineage_ambiguous"]
    assert calls == ["c1", "c1"]


def test_physical_root_owner_stable_across_overrides(world):
    """Detects a physical root's owner (and so its calls' keys) changing with
    the override that reaches it: reached through its profile, then through
    a standalone alias override, the root keeps its first owner and every
    attempt keeps its lineage and conversation key (§6.2 owner)."""
    z = _home(world, "z", [("antigravity", 82, "own")])
    assert world.sync(world.discover(z / "antigravity")).state == "complete"
    before = world.rows("SELECT lineage_root_key, conversation_key FROM antigravity_attempts")
    alias = world.tmp / "elsewhere"
    alias.symlink_to(z / "antigravity", target_is_directory=True)
    _store(z / "antigravity", B.native_id(83), "own2")
    assert world.sync(world.discover(alias)).state == "complete"
    after = world.rows("SELECT lineage_root_key, conversation_key FROM antigravity_attempts")
    assert after[0] == before[0] and len(after) == 2 and after[1][0] == before[0][0]
    owners = world.rows("SELECT p.canonical_path FROM antigravity_roots r"
                        " JOIN antigravity_profiles p ON p.profile_id = r.profile_id")
    assert owners == [(os.path.realpath(z),)]


def test_independent_root_reusing_both_ids_stays_separate(world):
    """Detects two independent roots merged because they reuse both the
    conversation ID and the response ID: two attempts and two conversation
    rows, and an override naming one root reads only its own call (§6.2)."""
    i1 = _home(world, "i1", [("antigravity-cli", 84, "same")])
    i2 = _home(world, "i2", [("antigravity-cli", 84, "same")])
    both = world.discover(i1 / "antigravity-cli", i2 / "antigravity-cli")
    assert world.sync(both).state == "complete"
    assert world.calls() == ["same", "same"]
    assert len(world.rows("SELECT 1 FROM antigravity_conversations")) == 2
    selection, calls = _selected(world, world.discover(i1 / "antigravity-cli"))
    assert calls == ["same"] and len(selection.lineage_keys) == 1


# ── #1261: the model of a call known only from step records ───────────────

NEON, OTHER_MODEL = "gemini-4-neon", "gemini-4-helium"
#: Invented counts in the shape of a compaction call: a large cached read
#: beside the input, and the thinking inside the output.
COMPACTION_TOKENS = (12_000, 6_000, None, 500_000, 100, 5_900)
UPGRADE_065 = "065_antigravity_step_call_models"


def _ordinary(rid, number, name, idx, retries=()):
    """A generation of ``name`` with its own usage under ``number``."""
    return idx, gen_blob(primary=B.usage(rid, model_id=number,
                                         tokens=(1000, 10, None, 200, 4, 6)),
                         retries=retries, model=name, model_id=number,
                         stamp=ts(B.BASE_TIME + idx))


def _compaction(rid="c", number=1532, idx=478, kind=23):
    """A step that is the only record of its call: a number and no name."""
    return idx, step_meta(ts(B.BASE_TIME + idx), B.usage(
        rid, model_id=number, tokens=COMPACTION_TOKENS)), kind


def _put(profile: Path, **stores) -> None:
    """Write each ``<role>=(generations, steps)`` store of ``profile`` whole;
    ``<role>__<n>`` names another conversation than 91."""
    for key, (generations, steps) in stores.items():
        role, _sep, n = key.partition("__")
        path = (profile / {"app": "antigravity", "cli": "antigravity-cli"}[role]
                / "conversations" / f"{B.native_id(int(n or 91))}.db")
        path.unlink(missing_ok=True)
        make_store(path, generations, steps)


def _upgraded_rows_agree(world) -> None:
    """The released version stored no name for a step call: from such rows the
    upgrade alone, before any sync, gives the rows that the sync gave."""
    db = sys.modules["_cctally_db"]
    synced = world.attempts()
    with closing(_cache(world)) as conn:
        conn.execute("UPDATE antigravity_attempts SET model = NULL WHERE origin = 'step'")
        conn.commit()
        next(m.handler for m in db._CACHE_MIGRATIONS if m.name == UPGRADE_065)(conn)
    assert world.attempts() == synced


_G1 = _ordinary("g1", 1532, NEON, 472)
_NAMED, _UNNAMED = {"c": (NEON, "step", 0)}, {"c": (None, "step", 0)}
#: name -> the stores written before each sync, and ``{response ID: (model,
#: origin, conflict)}`` after it.
_STEP_CALL_CASES = {
    "same-store": [(dict(app=([_G1], [_compaction()])), _NAMED)],
    "call-before-evidence": [(dict(app=([], [_compaction()])), _UNNAMED),
                             (dict(cli=([_G1], [])), _NAMED)],
    "evidence-before-call": [(dict(app=([_G1], [])), {}),
                             (dict(cli=([], [_compaction(kind=15)])), _NAMED)],
    "each-number-its-own-name": [
        (dict(app=([_G1, _ordinary("g2", 1533, OTHER_MODEL, 473)],
                   [_compaction(), _compaction("d", 1533, 479)])),
         {"c": (NEON, "step", 0), "d": (OTHER_MODEL, "step", 0)})],
    "unseen-number": [(dict(app=([_G1], [_compaction(number=1777)])), _UNNAMED)],
    "named-only-by-another-conversation": [
        (dict(app=([], [_compaction()]), app__92=([_G1], [])), _UNNAMED)],
    "named-only-by-a-retry": [
        (dict(app=([_ordinary("g1", 940, NEON, 472, [B.usage("r", model_id=1532)])],
                   [_compaction()])), _UNNAMED)],
    "named-only-by-a-record-outside-any-call": [
        (dict(app=([_ordinary(None, 1532, NEON, 472)], [_compaction()])), _UNNAMED)],
    "another-call-contradicts": [
        (dict(app=([_G1], [_compaction()])), _NAMED),
        (dict(cli=([_ordinary("g2", 1532, OTHER_MODEL, 473)], [])), _UNNAMED)],
    "a-retry-contradicts": [
        (dict(app=([_G1], [_compaction()])), _NAMED),
        (dict(app=([_G1, _ordinary("g2", 1533, OTHER_MODEL, 473,
                                   [B.usage("r", model_id=1532)])],
                   [_compaction()])), _UNNAMED)],
    # Every call of the second image is settled, so none of them is reduced.
    "a-record-outside-any-call-contradicts": [
        (dict(app=([_G1], [_compaction()])), _NAMED),
        (dict(app=([_G1, _ordinary(None, 1532, OTHER_MODEL, 473)],
                   [_compaction()])), _UNNAMED)],
    "two-numbers-in-the-call": [
        (dict(app=([_G1, _ordinary("g2", 1533, NEON, 473)],
                   [_compaction(), _compaction(number=1533, idx=479)])),
         {"c": (None, "step", 1)})],
    "own-generation-arrives": [
        (dict(app=([_G1], [_compaction()])), _NAMED),
        (dict(app=([_G1, (478, gen_blob(primary=B.usage(
            "c", model_id=1532, tokens=COMPACTION_TOKENS), model=OTHER_MODEL,
            model_id=1532))], [_compaction()])),
         {"c": (OTHER_MODEL, "generation", 0)})],
}


@pytest.mark.parametrize("case", sorted(_STEP_CALL_CASES))
def test_step_call_takes_the_name_of_its_number(world, case):
    """Detects a compaction call left out of Cost and Total Tokens although
    its conversation names its model, and a call priced as a model that the
    evidence does not name or no longer names: checked after every sync, and
    again for a call that an older version stored without a name (#1261)."""
    profile = world.tmp / "p/.gemini"
    for stores, expected in _STEP_CALL_CASES[case]:
        _put(profile, **stores)
        assert world.sync(world.discover(home=profile.parent)).state == "complete"
        rows = {r[1]: (r[4], r[14], r[15]) for r in world.attempts()}
        assert {rid: rows[rid] for rid in expected} == expected
    _upgraded_rows_agree(world)


@pytest.mark.parametrize("case", [
    "independent-folders", "returned-old-source-first", "returned-new-source-first",
    "returned-source-adds-a-second-name"])
def test_step_call_name_stays_inside_its_lineage(world, case):
    """Detects a wrong price taken from another history: two folders that
    share the conversation and response IDs change each other's model, or a
    profile that returned to its old path names a call from one of its two
    numbers, because the record with the other number belongs to the earlier
    history. Also detects a stale name in the earlier history after its own
    source gained a second name, and a returned profile whose new
    conversations never get a name (#1261)."""
    def models():
        return {r[-1]: r[4] for r in world.attempts() if r[1] == "c"}

    if case == "independent-folders":
        first, second = world.tmp / "i1/.gemini", world.tmp / "i2/.gemini"
        _put(first, cli=([_G1], [_compaction()]))
        _put(second, cli=([], [_compaction()]))
        both = world.discover(first / "antigravity-cli", second / "antigravity-cli")
        assert world.sync(both).state == "complete"
        one, two = _active_lineage(world, first), _active_lineage(world, second)
        assert models() == {one: NEON, two: None}
        _put(second, cli=([_ordinary("g1", 1532, OTHER_MODEL, 472)], [_compaction()]))
        assert world.sync(both).state == "complete"
        assert models() == {one: NEON, two: OTHER_MODEL}
        _upgraded_rows_agree(world)
        return

    home, moved = world.tmp / "p/.gemini", world.tmp / "q/.gemini"
    reused = dict(app=([_G1], [_compaction()]))
    fresh = dict(cli=([_ordinary("g2", 1533, OTHER_MODEL, 473)],
                      [_compaction(number=1533)]))
    _put(home, **reused)
    world.sync(world.discover(home=home.parent))
    earlier = _active_lineage(world, home)
    moved.parent.mkdir()
    os.rename(home, moved)
    world.sync(world.discover(home=moved.parent))
    assert _active_lineage(world, moved) == earlier, "validity: the move was bound"
    stages = {
        "returned-old-source-first": [(reused, NEON), (fresh, NEON)],
        "returned-new-source-first": [(fresh, NEON), (reused, NEON)],
        "returned-source-adds-a-second-name": [
            (reused, NEON),
            (dict(app=([_G1, _ordinary(None, 1532, OTHER_MODEL, 473)],
                       [_compaction()])), None)],
    }[case]
    _put(home, app__92=([_G1], [_compaction("new")]))
    for stores, kept in stages:
        _put(home, **stores)
        assert world.sync(world.discover(home=home.parent)).state == "complete"
        returned = _active_lineage(world, home)
        assert returned != earlier, "validity: the return starts a new history"
        assert models() == {earlier: kept, returned: None}
        assert [r[4] for r in world.attempts() if r[1] == "new"] == [NEON]
        _upgraded_rows_agree(world)


def test_another_copy_of_a_named_call_rewrites_nothing(world, monkeypatch):
    """Detects a compaction call that is written and priced again for every
    further copy of it, and a finished total that then counts as unfinished,
    because the reduction dropped the name before the rule gave it back
    (#1261)."""
    import _cctally_antigravity_ingest as ingest
    profile, copy = world.tmp / "p/.gemini", ([_G1], [_compaction()])
    _put(profile, cli=copy)
    assert world.sync(world.discover(home=profile.parent)).state == "complete"
    before, effects, real = world.attempts(), {}, ingest._recompute_attempt

    def spy(walk, txn, lineage, native, response_id, new_ids):
        effects[response_id] = real(walk, txn, lineage, native, response_id, new_ids)
        return effects[response_id]
    monkeypatch.setattr(ingest, "_recompute_attempt", spy)
    _put(profile, app=copy)
    assert world.sync(world.discover(home=profile.parent)).state == "complete"
    assert effects == {"c": None, "g1": None}
    assert world.attempts() == before and before[0][4] == before[1][4] == NEON


@pytest.mark.parametrize("number, named", [(1532, True), (1777, False)])
def test_report_counts_a_named_compaction_call(world, monkeypatch, capsys, number, named):
    """Detects a day that stays incomplete, or that misses the compaction
    call's $0.20 and half a million tokens, although the conversation names
    its model, and a day called complete while a call has no model (#1261).
    The expected cost is the dated Neon card by hand, in nano-USD."""
    root = world.tmp / "p/.gemini/antigravity"
    _put(root.parent, app=([_G1], [_compaction(number=number)]))
    monkeypatch.setenv("ANTIGRAVITY_DATA_DIR", str(root))
    assert world.ns["main"](["antigravity", "daily", "--json", "--tz", "utc"]) == 0
    totals = json.loads(capsys.readouterr().out)["totals"]
    ordinary = 1000 * 3_000 + 10 * 15_000 + 200 * 150
    compaction = 12_000 * 3_000 + 6_000 * 15_000 + 500_000 * 150
    assert compaction == 201_000_000
    assert totals["calls"] == 2
    assert round(totals["costUSD"] * 1e9) == ordinary + named * compaction
    assert totals["totalTokens"] == 1_210 + named * 518_000
    assert (totals["costComplete"], totals["totalTokensComplete"]) == (named, named)
    assert totals["unpricedByReason"] == ({} if named else {"unresolved_model": 1})


# ══ #1145 S2: the status-line receiver contract (T1 kernels, T3 receiver) ══
#
# One node, parametrized by case (spec §8 *F17 receiver* and its revision-3
# list). Kernel cases call the pure modules in process. Receiver cases run the
# real receiver as a process from a scratch lib directory holding copies of its
# modules beside a stub ``cctally`` that records how it was spawned (bundle 3
# writes the real worker). Each receiver case asserts a positive population, a
# durable valid receipt with the expected values, before any negative check.

AGQ_REG = "reg-0001"
AGQ_UTC = dt.timezone.utc
AGQ_LIBS = ("_lib_antigravity_statusline.py", "_lib_antigravity_quota.py",
            "_lib_antigravity_paths.py", "_lib_accounts.py", "_lib_data_dir.py")
AGQ_LINE = ("Gemini 5h 8% ↺2h10m · wk 25% ↺2d4h │ "
            "Third-party 5h 59% ↺1h2m · wk 100% ↺2d4h")
AGQ_FALLBACK = "cctally · Antigravity quota unavailable"
AGQ_OFFSETS = {
    "gemini-5h": dt.timedelta(hours=2, minutes=10, seconds=30),
    "gemini-weekly": dt.timedelta(days=2, hours=4, minutes=30),
    "3p-5h": dt.timedelta(hours=1, minutes=2, seconds=30),
    "3p-weekly": dt.timedelta(days=2, hours=4, minutes=30),
}
AGQ_MIB = 1 << 20

_AGQ_STUB = r'''
import fcntl, json, os, stat, sys, time
record_dir = os.environ["AGQ_STUB_RECORD_DIR"]
data_dir = os.environ.get("CCTALLY_DATA_DIR", "")
token = int(os.environ.get("CCTALLY_ANTIGRAVITY_SPAWN_TOKEN_FD", "-1"))
fds = {}
for fd in range(256):
    try:
        st = os.fstat(fd)
    except OSError:
        continue
    fds[fd] = [stat.S_IFMT(st.st_mode), st.st_dev, st.st_ino, st.st_rdev]
state = os.path.join(data_dir, "antigravity-quota")
try:
    spool_at_start = sorted(n for n in os.listdir(os.path.join(state, "spool"))
                            if n.endswith(".json"))
except OSError:
    spool_at_start = None
held = None
try:
    probe = os.open(os.path.join(state, "spawn.lock"), os.O_RDWR)
    try:
        fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
        held = False
    except BlockingIOError:
        held = True
    finally:
        os.close(probe)
    lock_ino = os.stat(os.path.join(state, "spawn.lock")).st_ino
except OSError:
    lock_ino = None
null = os.stat(os.devnull)
record = {
    "argv": sys.argv[1:], "data_dir": data_dir, "token": token,
    "fds": {str(k): v for k, v in fds.items()}, "token_held": held,
    "token_is_spawn_lock": token in fds and fds[token][2] == lock_ino,
    "stdio_null": all(fd in fds and fds[fd][0] == stat.S_IFCHR
                      and fds[fd][3] == null.st_rdev for fd in (0, 1, 2)),
    "new_session": os.getsid(0) == os.getpid(),
    "spool_at_start": spool_at_start,
}
tmp = os.path.join(record_dir, ".%d.tmp" % os.getpid())
with open(tmp, "w") as handle:
    json.dump(record, handle)
os.replace(tmp, os.path.join(record_dir, "%d.json" % os.getpid()))
time.sleep(float(os.environ.get("AGQ_STUB_HOLD", "0")))
'''

#: Runs the receiver in process so a test can set its pause seam or record its
#: import closure at ``os._exit``; argv: lib, receiver, pauses-json|-, out|-,
#: then the receiver's own arguments.
#:
#: A numeric pause value sleeps that many seconds (every original caller). The
#: pauses object also takes reserved keys, removed before ``_PAUSES`` is
#: updated (#1208 spec §4.1):
#:
#: * ``"bounds"`` replaces ``STDIN_WINDOW_S``, ``FENCE_S`` and
#:   ``EXIT_UNCHAINED_S`` (only those; lock waits and chained bounds never)
#:   before ``main``;
#: * ``"fence_after_check": true`` makes the main thread wait, before the real
#:   fence, until the capture thread has entered ``after_check`` (its cancel
#:   check passed) or finished, bounded by the receiver's stop point;
#: * ``"record": path`` appends one ``{"point", "met", "cancelled", "gate"}``
#:   line for every object pause when it returns.
#:
#: An object pause ``{"fence": bool, "gate": path-or-glob}`` waits until
#: ``cancelled`` has been set for ``FENCE_SETTLE_S`` (``fence``; so a main
#: thread that exits at the fence, not at its stop point, loses the rename
#: every time) and the gate matches an existing path (``gate``), bounded by
#: the stop point less ``GATE_MARGIN_S`` so its record
#: is written before the receiver exits. An unmet wait records ``met: false``
#: and raises: the capture swallows the exception, so no rename follows.
_AGQ_LAUNCHER = r'''
import json, os, sys
lib, receiver, pauses, out = sys.argv[1:5]
args = sys.argv[5:]
sys.path.insert(0, lib)
if out != "-":
    _real_exit = os._exit
    def _exit(code):
        try:
            mods = sorted(sys.modules)
            files = {}
            for name in mods:
                path = getattr(sys.modules.get(name), "__file__", None)
                if isinstance(path, str):
                    files[name] = path
            with open(out, "w") as handle:
                json.dump({"modules": mods, "files": files}, handle)
        finally:
            _real_exit(code)
    os._exit = _exit
if pauses == "-":
    import runpy
    sys.argv = [receiver] + args
    runpy.run_path(receiver, run_name="__main__")
else:
    import _lib_antigravity_statusline as receiver_module
    spec = json.loads(pauses)
    bounds = spec.pop("bounds", None) or {}
    fence_after_check = bool(spec.pop("fence_after_check", False))
    record = spec.pop("record", None)
    GATE_MARGIN_S = 0.5
    FENCE_SETTLE_S = 0.1
    POLL_S = 0.01
    for name, value in bounds.items():
        if name not in ("STDIN_WINDOW_S", "FENCE_S", "EXIT_UNCHAINED_S"):
            raise SystemExit("agq launcher: bound %r cannot be replaced" % name)
        setattr(receiver_module, name, float(value))
    receiver_module._PAUSES.update(spec)
    if any(isinstance(v, dict) for v in spec.values()) or fence_after_check:
        import glob, threading, time
        state = {"ctx": None}
        entered_after_check = threading.Event()
        _real_init = receiver_module._Ctx.__init__
        def _init(self, *a, **kw):
            _real_init(self, *a, **kw)
            state["ctx"] = self
        receiver_module._Ctx.__init__ = _init
        _real_pause = receiver_module._pause
        def _gate_open(gate):
            return os.path.exists(gate) or bool(glob.glob(gate))
        def _pause(point):
            if point == "after_check":
                entered_after_check.set()
            value = receiver_module._PAUSES.get(point)
            if not isinstance(value, dict):
                return _real_pause(point)
            ctx = state["ctx"]
            fence, gate = bool(value.get("fence")), value.get("gate")
            until = ctx.stop_at - GATE_MARGIN_S
            settled_at = None
            while True:
                fenced = (not fence or ctx.cancelled.is_set())
                if fenced and settled_at is None:
                    settled_at = time.monotonic() + (FENCE_SETTLE_S if fence else 0.0)
                met = (fenced and time.monotonic() >= settled_at
                       and (gate is None or _gate_open(gate)))
                if met or time.monotonic() >= until:
                    break
                time.sleep(POLL_S)
            if record:
                line = {"point": point, "met": met,
                        "cancelled": ctx.cancelled.is_set(), "gate": gate}
                fd = os.open(record, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
                try:
                    os.write(fd, (json.dumps(line) + "\n").encode("utf-8"))
                finally:
                    os.close(fd)
            if not met:
                raise RuntimeError("agq launcher: %s wait expired unmet" % point)
        receiver_module._pause = _pause
        if fence_after_check:
            _real_wait_fence = receiver_module._wait_fence
            def _wait_fence(ctx):
                while (not entered_after_check.is_set() and not ctx.done.is_set()
                       and time.monotonic() < ctx.stop_at):
                    entered_after_check.wait(POLL_S)
                _real_wait_fence(ctx)
            receiver_module._wait_fence = _wait_fence
    receiver_module.main(args)
'''


def _agq_mods():
    import _lib_accounts as A
    import _lib_antigravity_paths as P
    import _lib_antigravity_quota as Q
    return Q, P, A


def _agq_iso(when: dt.datetime) -> str:
    return when.astimezone(AGQ_UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _agq_payload(*, now=None, email="alpha@example.invalid", plan="Pro",
                 fractions=None, edit=None, extra=None) -> bytes:
    """``four-buckets.json`` with its resets shifted to ``now`` (the corpus
    resets are fixed dates, so a live capture would find them stale)."""
    base = json.loads(corpus("quota", "four-buckets").read_text(encoding="utf-8"))
    now = now or dt.datetime.now(AGQ_UTC)
    for bucket, offset in AGQ_OFFSETS.items():
        base["quota"][bucket]["reset_time"] = _agq_iso(now + offset)
        base["quota"][bucket]["reset_in_seconds"] = int(offset.total_seconds())
    for bucket, fraction in (fractions or {}).items():
        base["quota"][bucket]["remaining_fraction"] = fraction
    base["email"] = email
    if plan is None:
        base.pop("plan_tier", None)
    else:
        base["plan_tier"] = plan
    if extra:
        base.update(extra)
    if edit is not None:
        edit(base)
    return json.dumps(base).encode("utf-8")


def _agq_pad(payload: bytes, size: int) -> bytes:
    """``payload`` padded with trailing whitespace to exactly ``size`` bytes."""
    assert len(payload) <= size
    return payload + b" " * (size - len(payload))


def _agq_fresh_slot(room: float = 9.0) -> None:
    """Wait until at least ``room`` seconds remain in the current 15-s slot."""
    left = 15.0 - (time.time() % 15.0)
    if left < room:
        time.sleep(left + 0.05)


def _agq_proc(cmd, *, env, chunks=(), read_stdout=True, timeout=30.0):
    """Run one process with concurrent stdin, stdout and stderr; ``chunks`` is
    bytes to write and floats to sleep, then stdin closes."""
    started = time.monotonic()
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, env=env)
    out, err = bytearray(), bytearray()

    def writer():
        try:
            for chunk in chunks:
                if isinstance(chunk, (int, float)):
                    time.sleep(chunk)
                else:
                    proc.stdin.write(chunk)
                    proc.stdin.flush()
        except OSError:
            pass
        finally:
            try:
                proc.stdin.close()
            except OSError:
                pass

    def reader(stream, sink):
        while True:
            block = os.read(stream.fileno(), 65536)
            if not block:
                return
            sink += block

    import threading
    threads = [threading.Thread(target=writer, daemon=True),
               threading.Thread(target=reader, args=(proc.stderr, err), daemon=True)]
    if read_stdout:
        threads.append(threading.Thread(target=reader, args=(proc.stdout, out), daemon=True))
    for thread in threads:
        thread.start()
    rc = proc.wait(timeout=timeout)
    elapsed = time.monotonic() - started
    for thread in threads:
        thread.join(timeout=10)
    proc.stdout.close()
    proc.stderr.close()
    return types_ns(rc=rc, out=bytes(out), err=bytes(err), elapsed=elapsed)


def types_ns(**values):
    import types
    return types.SimpleNamespace(**values)


class _AgqWorld:
    """A scratch install: lib dir (receiver modules plus the stub ``cctally``),
    a HOME with agy's CLI root, a data dir with a committed manifest."""

    def __init__(self, tmp: Path, name: str = "w"):
        self.tmp = tmp / name
        self.lib = self.tmp / "lib"
        self.lib.mkdir(parents=True)
        for module in AGQ_LIBS:
            shutil.copy2(BIN / module, self.lib / module)
        (self.lib / "cctally").write_text(_AGQ_STUB, encoding="utf-8")
        (self.lib / "agq_launcher.py").write_text(_AGQ_LAUNCHER, encoding="utf-8")
        self.receiver = self.lib / "_lib_antigravity_statusline.py"
        self.home = self.tmp / "home"
        (self.home / ".gemini" / "antigravity-cli").mkdir(parents=True)
        self.cli_root = os.path.realpath(self.home / ".gemini" / "antigravity-cli")
        self.records = self.tmp / "records"
        self.records.mkdir()
        self.data = self.tmp / "data"
        self.data.mkdir()
        self.write_manifest()

    @property
    def state(self) -> Path:
        return self.data / "antigravity-quota"

    def write_manifest(self, data=None, **fields):
        manifest = {"state": "committed", "registration_id": AGQ_REG,
                    "cli_root": self.cli_root}
        manifest.update(fields)
        target = Path(data or self.data) / "antigravity-setup"
        target.mkdir(parents=True, exist_ok=True)
        (target / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    def env(self, **extra) -> dict:
        env = dict(os.environ)
        env.pop("ANTIGRAVITY_DATA_DIR", None)
        env.update(HOME=str(self.home), AGQ_STUB_RECORD_DIR=str(self.records))
        env.update(extra)
        return env

    def argv(self, *, data=None, chain=None, registration=AGQ_REG):
        argv = []
        if registration is not None:
            argv += ["--registration", registration]
        if data is not False:
            argv += ["--data-dir", str(data or self.data)]
        if chain is not None:
            argv += ["--chain", chain]
        return argv

    def run(self, chunks, *, argv=None, env=None, pauses=None, closure_out=None,
            read_stdout=True, clean=True, **argv_kw):
        if isinstance(chunks, bytes):
            chunks = [chunks]
        args = self.argv(**argv_kw) if argv is None else argv
        if pauses is None and closure_out is None:
            cmd = [sys.executable, str(self.receiver)] + args
        else:
            cmd = [sys.executable, str(self.lib / "agq_launcher.py"), str(self.lib),
                   str(self.receiver), json.dumps(pauses) if pauses else "-",
                   str(closure_out) if closure_out else "-"] + args
        result = _agq_proc(cmd, env=env or self.env(), chunks=chunks,
                           read_stdout=read_stdout)
        if clean:
            assert result.rc == 0, result
            assert result.err == b"", result.err
        return result

    def receipts(self, state=None) -> "list[tuple[str, dict]]":
        spool = Path(state or self.state) / "spool"
        if not spool.is_dir():
            return []
        return [(p.name, json.loads(p.read_text(encoding="utf-8")))
                for p in sorted(spool.glob("*.json"))]

    def stub_records(self, at_least: int = 1, timeout: float = 15.0) -> "list[dict]":
        deadline = time.monotonic() + timeout
        while True:
            found = sorted(self.records.glob("*.json"))
            if len(found) >= at_least or time.monotonic() > deadline:
                return [json.loads(p.read_text(encoding="utf-8")) for p in found]
            time.sleep(0.05)

    def wait_token_released(self, timeout: float = 15.0) -> bool:
        _, P, _ = _agq_mods()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if not P.lock_held(self.state / "spawn.lock"):
                return True
            time.sleep(0.05)
        return False


def _agq_line(text: str) -> bytes:
    return (text + "\n").encode("utf-8")


def _agq_assert_stub_spawn(record: dict, world: _AgqWorld) -> None:
    """The spawned worker got exactly the §6.4 entry: argv, data dir, the
    ``spawn.lock`` token held and inherited, stdio on /dev/null, a new session,
    and no other inherited pipe or socket."""
    assert record["argv"] == ["_antigravity-quota-worker", "--registration", AGQ_REG]
    assert record["data_dir"] == str(world.data)
    assert record["token_held"] is True and record["token_is_spawn_lock"] is True
    assert record["stdio_null"] is True and record["new_session"] is True
    extra = {int(fd): v for fd, v in record["fds"].items()
             if int(fd) not in (0, 1, 2, record["token"])}
    import stat as _stat
    assert not [fd for fd, v in extra.items()
                if v[0] in (_stat.S_IFIFO, _stat.S_IFSOCK)], extra
    lock_inodes = {p.stat().st_ino for p in world.state.glob("*.lock")}
    lock_inodes |= {p.stat().st_ino for p in world.state.glob("*.lease")}
    assert not [fd for fd, v in extra.items() if v[2] in lock_inodes], extra


# ── kernel cases (T1) ─────────────────────────────────────────────────────

def _agq_case_kernel_classifier(tmp_path, monkeypatch):
    """Detects a bucket filed under the wrong state: the seven precedence
    rules, first match wins; the countdown never substitutes for a reset; an
    accompanying amount is ignored (spec §6.2). And a slightly over-full
    meter shown as an old percentage, or garbage above it shown as 0% used
    (#1253)."""
    Q, _, _ = _agq_mods()
    cap = dt.datetime(2026, 12, 12, 10, 0, tzinfo=AGQ_UTC)
    good = "2026-12-12T15:00:00Z"
    usable = ("usable", None)
    bad_bucket = ("unusable", "malformed_bucket")
    bad_reset = ("unusable", "malformed_reset")
    bad_fraction = ("unusable", "malformed_fraction")
    cases = [
        ([], bad_bucket), ("x", bad_bucket), (None, bad_bucket), (3, bad_bucket),
        ({"disabled": True, "remaining_fraction": 0.5, "reset_time": good},
         ("disabled", None)),
        ({"remaining_fraction": 0.25, "reset_time": good, "remaining_amount": 7}, usable),
        ({"remaining_fraction": 1, "reset_time": good}, usable),
        ({"remaining_fraction": 0, "reset_time": good}, usable),
        ({"remaining_fraction": 0.25}, bad_reset),
        ({"remaining_fraction": 0.25, "reset_time": "no-reset"}, bad_reset),
        ({"remaining_fraction": 0.25, "reset_in_seconds": 600}, bad_reset),
        ({"remaining_fraction": True, "reset_time": good}, bad_fraction),
        ({"remaining_fraction": 1.0019629001617432, "reset_time": good}, usable),
        ({"remaining_fraction": 1.01, "reset_time": good}, usable),
        ({"remaining_fraction": 1.0019629001617432, "reset_time": "no-reset"}, bad_reset),
        ({"remaining_fraction": 1.0100001, "reset_time": good}, bad_fraction),
        ({"remaining_fraction": 1.5, "reset_time": good}, bad_fraction),
        ({"remaining_fraction": -0.25, "reset_time": good}, bad_fraction),
        ({"remaining_fraction": float("nan"), "reset_time": good}, bad_fraction),
        ({"remaining_fraction": float("inf"), "reset_time": good}, bad_fraction),
        ({"remaining_fraction": "0.5", "reset_time": good}, bad_fraction),
        ({"remaining_fraction": None, "remaining_amount": 3}, bad_fraction),
        ({"remaining_amount": 20, "reset_in_seconds": 18000}, ("unusable", "amount_only")),
        ({}, bad_bucket), ({"disabled": False}, bad_bucket),
        ({"disabled": "true", "reset_time": good}, bad_bucket),
    ]
    for raw, expected in cases:
        reading = Q.classify_bucket(raw, cap)
        assert (reading.state, reading.reason) == expected, raw
        if expected != usable:
            assert reading.used_percent is None and reading.reset_raw is None, raw
    reading = Q.classify_bucket(
        {"remaining_fraction": 0.25, "reset_time": good, "remaining_amount": 7}, cap)
    assert reading.used_percent == 75.0 and reading.reset_raw == good
    assert reading.reset_utc == "2026-12-12T15:00:00.000Z"
    for full in (1, 1.0019629001617432, 1.01):
        reading = Q.classify_bucket({"remaining_fraction": full, "reset_time": good}, cap)
        assert (reading.used_percent, reading.reset_raw, reading.reset_utc) == (
            0.0, good, "2026-12-12T15:00:00.000Z"), full
    assert Q.classify_bucket({"remaining_fraction": 0, "reset_time": good}, cap).used_percent == 100.0
    assert dict(Q.BUCKETS) == {"gemini-5h": ("gemini", 300), "gemini-weekly": ("gemini", 10080),
                               "3p-5h": ("third-party", 300), "3p-weekly": ("third-party", 10080)}


def _agq_case_kernel_reset_window(tmp_path, monkeypatch):
    """Detects a reset accepted outside [capture − 1 day, capture + 30 days],
    or in a form the strict pattern rejects (spec §6.2)."""
    Q, _, _ = _agq_mods()
    cap = dt.datetime(2026, 12, 12, 10, 0, 0, 500000, tzinfo=AGQ_UTC)

    def state(reset):
        return Q.classify_bucket({"remaining_fraction": 0.5, "reset_time": reset}, cap).state

    assert state("2026-12-11T10:00:00.5Z") == "usable"          # capture − 1 day
    assert state("2026-12-11T10:00:00.499Z") == "unusable"
    assert state("2027-01-11T10:00:00.5Z") == "usable"          # capture + 30 days
    assert state("2027-01-11T10:00:00.501Z") == "unusable"
    assert state("2026-12-12T10:00:00.123456789Z") == "usable"
    for bad in ("2026-12-12T10:00:00.1234567890Z", "2026-12-12T10:00:00z",
                "2026-12-12T10:00:00+00:00", "2026-12-12T10:00:00", "2026-13-12T10:00:00Z",
                "2026-02-30T10:00:00Z", "２０２６-12-12T10:00:00Z", "2026-12-12T10:00:00Z\n",
                "2026-12-12 10:00:00Z", "", 1765533600):
        assert state(bad) == "unusable", bad
    fine = Q.classify_bucket({"remaining_fraction": 0.5,
                              "reset_time": "2026-12-12T10:00:00.123456789Z"}, cap)
    assert fine.reset_utc == "2026-12-12T10:00:00.123Z"
    assert fine.reset_raw == "2026-12-12T10:00:00.123456789Z"


def _agq_case_kernel_version_plan_email(tmp_path, monkeypatch):
    """Detects an unvalidated version, a plan outside the five tokens, or an
    email key that is not the trimmed, case-folded ``account_key`` (§6.2, §6.3)."""
    Q, _, A = _agq_mods()
    for raw, kept in (("1.5.18", "1.5.18"), ("1.5.18-beta+2", "1.5.18-beta+2"),
                      ("9" + "a" * 31, "9" + "a" * 31), ("9" + "a" * 32, None),
                      ("v1.5", None), ("", None), ("1.5\n", None), ("1_5", None),
                      (1.5, None), (None, None)):
        assert Q.normalize_version(raw) == kept, raw
    for raw, plan in (("Pro", "pro"), (" FREE ", "free"), ("plus", "plus"),
                      ("Ultra", "other"), ("", "other"), (5, "other"), (None, "unknown")):
        assert Q.normalize_plan(raw) == plan, raw
    cap = dt.datetime(2026, 12, 12, 10, 0, tzinfo=AGQ_UTC)
    assert Q.normalize_frame(_agq_payload(now=cap, plan=None), cap).plan == "unknown"
    assert Q.normalize_email(" Alpha.Beta+Tag@Example.COM ") == "alpha.beta+tag@example.com"
    local = "a" * 64
    edge = local + "@" + "b" * (320 - 65)
    assert len(edge) == 320 and Q.normalize_email(edge) == edge
    for bad in ("a@b@c", "@x", "x@", "nobody", edge + "b", 7, None, ["a@b"]):
        assert Q.normalize_email(bad) is None, bad
    import _lib_antigravity_statusline as R
    assert R.email_account_key("Alpha@Example.Invalid ") == A.account_key(
        "antigravity", "alpha@example.invalid")
    assert R.email_account_key(None) == "unattributed"
    assert R.email_account_key("not-an-email") == "unattributed"
    assert R._PAUSES == {}                      # the pause seam is production-inert


def _agq_receipt(Q, frame, cap, **overrides):
    fields = dict(registration_id=AGQ_REG, profile_key="0" * 32,
                  account_key="unattributed", alert_gates="off", alert_rules=None,
                  captured_at=cap, nonce="ab" * 16)
    fields.update(overrides)
    return Q.build_receipt(frame, **fields)


def _agq_case_kernel_frame_and_digest(tmp_path, monkeypatch):
    """Detects a duplicate-key or non-object payload not marked ``malformed``,
    a receipt whose self-ID or schema does not verify, and a digest that moves
    with volatile fields or misses a meaningful one (§6.2, §6.3)."""
    Q, _, _ = _agq_mods()
    cap = dt.datetime(2026, 12, 12, 10, 0, tzinfo=AGQ_UTC)
    frame = Q.normalize_frame(_agq_payload(now=cap), cap)
    assert frame.frame_state == "ok" and frame.plan == "pro" and frame.agy_version == "1.5.18"
    assert all(frame.buckets[b].state == "usable" for b in Q.BUCKETS)
    for raw in (b'{"a":1,"a":2}',
                b'{"quota":{"gemini-5h":{"remaining_fraction":0.5,"remaining_fraction":0.4}}}',
                b"[]", b'"x"', b"3", b"\xff\xfe", b"{", b""):
        bad = Q.normalize_frame(raw, cap)
        assert bad.frame_state == "malformed", raw
        assert all(r.state == "absent" for r in bad.buckets.values())
        assert bad.plan == "unknown" and bad.agy_version is None and bad.email is None
    for raw in (b"{}", b'{"quota":"x"}', b'{"quota":{}}',
                b'{"quota":{"other-bucket":{"remaining_fraction":0.5}}}'):
        assert Q.normalize_frame(raw, cap).frame_state == "no_quota", raw
    assert Q.normalize_frame(
        b'{"quota":{"other-bucket":{}}}', cap).unknown_buckets == 1

    receipt = _agq_receipt(Q, frame, cap)
    assert set(receipt) == {"v", "receipt_id", "registration_id", "nonce", "captured_at",
                            "profile_key", "account_key", "plan", "agy_version",
                            "alert_gates", "alert_rules", "frame_state", "buckets",
                            "diagnostics"}
    assert receipt["v"] == 1 and receipt["captured_at"] == "2026-12-12T10:00:00.000Z"
    assert receipt["receipt_id"].startswith("agq1-") and len(receipt["receipt_id"]) == 37
    assert receipt["receipt_id"] == Q.receipt_id(receipt)
    assert Q.validate_receipt(receipt)
    assert Q.validate_receipt(json.loads(json.dumps(receipt)))
    assert set(receipt["buckets"]["gemini-5h"]) == {"state", "used_percent", "reset_raw",
                                                    "reset_utc"}

    def tampered(change):
        copy = json.loads(json.dumps(receipt))
        change(copy)
        return copy

    for change in (lambda r: r.__setitem__("plan", "free"),
                   lambda r: r["buckets"]["gemini-5h"].__setitem__("used_percent", 9.0),
                   lambda r: r.__setitem__("nonce", "cd" * 16),
                   lambda r: r.__setitem__("captured_at", "2026-12-12T10:00:01.000Z"),
                   lambda r: r.__setitem__("cwd", "/x"),
                   lambda r: r.pop("diagnostics"),
                   lambda r: r.__setitem__("v", 2),
                   lambda r: r.__setitem__("receipt_id", r["receipt_id"][:-1] + "0"),
                   lambda r: r["buckets"]["gemini-5h"].__setitem__("cwd", "/x")):
        assert not Q.validate_receipt(tampered(change))
    resealed = tampered(lambda r: r.__setitem__("alert_rules", {}))
    resealed["receipt_id"] = Q.receipt_id(resealed)
    assert not Q.validate_receipt(resealed)        # rules while the gates are off
    assert not Q.validate_receipt(_agq_receipt(Q, frame, cap, alert_gates="on"))
    assert Q.validate_receipt(_agq_receipt(Q, frame, cap, alert_gates="on", alert_rules={}))

    digest = Q.frame_digest(receipt)
    same = [
        _agq_receipt(Q, frame, cap + dt.timedelta(seconds=5), nonce="cd" * 16),
        _agq_receipt(Q, Q.normalize_frame(_agq_payload(
            now=cap, extra={"version": "1.6.0", "terminal_width": 40},
            edit=lambda b: (b["quota"]["gemini-5h"].__setitem__("reset_in_seconds", 7),
                            b["quota"].__setitem__("extra-bucket", {}))), cap), cap),
    ]
    assert [Q.frame_digest(r) for r in same] == [digest, digest]
    differ = [
        _agq_receipt(Q, frame, cap, account_key="1" * 32),
        _agq_receipt(Q, Q.normalize_frame(_agq_payload(now=cap, plan="Plus"), cap), cap),
        _agq_receipt(Q, frame, cap, alert_gates="on", alert_rules={}),
        _agq_receipt(Q, Q.normalize_frame(_agq_payload(
            now=cap, fractions={"gemini-5h": 0.91}), cap), cap),
        _agq_receipt(Q, Q.normalize_frame(_agq_payload(
            now=cap + dt.timedelta(minutes=1)), cap), cap),
    ]
    assert digest not in {Q.frame_digest(r) for r in differ}
    assert len({Q.frame_digest(r) for r in differ}) == len(differ)


def _agq_case_kernel_alert_rules(tmp_path, monkeypatch):
    """Detects alert rules recorded while the gates are off, unrelated Codex
    rules that push the Antigravity part over its bound, and an oversized
    Antigravity part that is not recorded as ``invalid`` (§6.3)."""
    Q, _, _ = _agq_mods()
    for cfg in (None, {}, {"alerts": "x"}, {"alerts": {"enabled": True}},
                {"alerts": {"enabled": True, "quota": {"enabled": "true"}}},
                {"alerts": {"enabled": False, "quota": {"enabled": True}}},
                {"alerts": {"enabled": 1, "quota": {"enabled": True}}}):
        assert Q.alert_gates(cfg) == "off" and Q.extract_alert_rules(cfg) is None, cfg

    def rule(source, index, width=8):
        return {"source": source, "source_root_key": "%032x" % index,
                "logical_limit_key": "limit-%0*d" % (width, index),
                "actual_thresholds": [90], "projected_thresholds": []}

    codex_rules = [rule("codex", i) for i in range(60)]
    ag_rule = rule("antigravity", 1)
    cfg = {"alerts": {"enabled": True, "quota": {
        "enabled": True, "actual_thresholds": [80], "projected_thresholds": [],
        "rules": codex_rules + [ag_rule, "not-an-object"]}}}
    assert len(Q.canonical_bytes(codex_rules)) > 4096
    assert Q.alert_gates(cfg) == "on"
    part = Q.extract_alert_rules(cfg)
    assert part == {"enabled": True, "actual_thresholds": [80],
                    "projected_thresholds": [], "rules": [ag_rule]}
    big = {"alerts": {"enabled": True, "quota": {
        "enabled": True, "rules": [rule("antigravity", i, 40) for i in range(40)]}}}
    assert Q.extract_alert_rules(big) == "invalid"
    cap = dt.datetime(2026, 12, 12, 10, 0, tzinfo=AGQ_UTC)
    frame = Q.normalize_frame(_agq_payload(now=cap), cap)
    invalid = _agq_receipt(Q, frame, cap, alert_gates="on", alert_rules="invalid")
    assert Q.validate_receipt(invalid)
    assert Q.validate_receipt(_agq_receipt(Q, frame, cap, alert_gates="on", alert_rules=part))
    assert Q.frame_digest(invalid) != Q.frame_digest(
        _agq_receipt(Q, frame, cap, alert_gates="on", alert_rules=part))


def _agq_case_kernel_render(tmp_path, monkeypatch):
    """Detects a compact line that differs from Appendix C: segments, ``—``
    for an unusable bucket, an omitted ``not_applicable`` 5h, the floor with
    1e-9, the countdown fallback, width truncation and the fallback line."""
    Q, _, _ = _agq_mods()
    cap = dt.datetime(2026, 12, 12, 10, 0, tzinfo=AGQ_UTC)

    def line(width=None, **kw):
        frame = Q.normalize_frame(_agq_payload(now=cap, **kw), cap)
        return Q.render_compact_line(frame, cap, frame.countdowns, width)

    assert line() == AGQ_LINE
    gemini = "Gemini 5h 8% ↺2h10m · wk 25% ↺2d4h"
    assert line(width=len(gemini) + 3) == gemini
    assert line(width=5) == gemini
    assert line(width=len(AGQ_LINE)) == AGQ_LINE

    def drop_5h(body):
        del body["quota"]["gemini-5h"], body["quota"]["3p-5h"]

    assert line(plan="Free", edit=drop_5h) == "Gemini wk 25% ↺2d4h │ Third-party wk 100% ↺2d4h"
    assert line(plan="Plus", edit=drop_5h) == "Gemini wk 25% ↺2d4h │ Third-party wk 100% ↺2d4h"
    assert line(plan="Pro", edit=drop_5h) == ("Gemini 5h — · wk 25% ↺2d4h │ "
                                              "Third-party 5h — · wk 100% ↺2d4h")
    assert line(plan="Free") == AGQ_LINE                   # evidence wins over the plan
    assert line(fractions={"gemini-weekly": -0.25}).startswith("Gemini 5h 8% ↺2h10m · wk — │ ")
    assert line(edit=lambda b: b["quota"]["gemini-weekly"].__setitem__("disabled", True)
                ).startswith("Gemini 5h 8% ↺2h10m · wk — │ ")

    def drop_3p(body):
        del body["quota"]["3p-5h"], body["quota"]["3p-weekly"]

    assert line(edit=drop_3p) == gemini
    assert line(fractions={"gemini-5h": 0.43}).startswith("Gemini 5h 57% ↺2h10m")

    def past_reset(seconds):
        def edit(body):
            body["quota"]["gemini-5h"]["reset_time"] = _agq_iso(cap - dt.timedelta(hours=1))
            body["quota"]["gemini-5h"]["reset_in_seconds"] = seconds
        return edit

    assert line(edit=past_reset(600)).startswith("Gemini 5h 8% ↺10m · wk")
    assert line(edit=past_reset("soon")).startswith("Gemini 5h 8% · wk")
    for raw in (b"[]", b"{}", b'{"quota":{"gemini-5h":{"remaining_amount":3}}}'):
        frame = Q.normalize_frame(raw, cap)
        assert Q.render_compact_line(frame, cap, frame.countdowns, None) == AGQ_FALLBACK
    assert Q.render_compact_line(None, cap, {}, None) == AGQ_FALLBACK


def _agq_case_paths_protected_roots(tmp_path, monkeypatch):
    """Detects a data directory accepted inside a producer root: an override
    that removes a default root, a symlink alias that hides one, a prefix
    sibling wrongly refused; and S1's discovery not sharing the moved
    ``root_profile`` (spec §6.1)."""
    _, P, _ = _agq_mods()
    import _cctally_antigravity_ingest as ingest
    assert ingest._root_profile is P.root_profile and ingest.ROOT_ROLES is P.ROOT_ROLES
    home = tmp_path / "home"
    gemini = home / ".gemini"
    for name, _role in P.ROOT_ROLES:
        (gemini / name).mkdir(parents=True)
    defaults = {Path(os.path.realpath(gemini / n)) for n, _ in P.ROOT_ROLES}
    assert set(P.protected_roots({}, home, None)) == defaults
    custom = tmp_path / "custom-cli"
    custom.mkdir()
    store = tmp_path / "override-store"
    (store / "conversations").mkdir(parents=True)
    roots = P.protected_roots(
        {"ANTIGRAVITY_DATA_DIR": "%s, ,%s" % (store / "conversations", tmp_path / "o2")},
        home, custom)
    assert defaults <= set(roots)
    assert {Path(os.path.realpath(custom)), Path(os.path.realpath(store)),
            Path(os.path.realpath(tmp_path / "o2"))} <= set(roots)
    plain = P.protected_roots({}, home, None)
    assert P.inside_protected(gemini / "antigravity-backup" / "d", plain)
    assert P.inside_protected(gemini / "antigravity-cli", plain)
    (tmp_path / "alias-backup").symlink_to(gemini / "antigravity-backup")
    assert P.inside_protected(tmp_path / "alias-backup" / "data", plain)
    (tmp_path / "alias-store").symlink_to(store)
    assert P.inside_protected(tmp_path / "alias-store" / "x", roots)
    assert not P.inside_protected(tmp_path / "alias-store" / "x", plain)
    assert not P.inside_protected(gemini / "antigravity-backup2" / "x", plain)
    assert not P.inside_protected(tmp_path / "data", roots)
    assert P.root_profile(str(gemini / "antigravity-ide")) == (str(gemini), "ide")
    assert P.root_profile("/x/y") == ("/x/y", "override")


def _agq_case_paths_state_and_owed(tmp_path, monkeypatch):
    """Detects state files with loose modes, a state lock that waits past its
    bound, owed work missed or invented, and a ``rejected.log`` that grows
    past 200 lines or carries free text (spec §6.3, §6.4)."""
    _, P, _ = _agq_mods()
    data = tmp_path / "data"
    data.mkdir()
    base = P.ensure_state_dir(data)
    assert base == data / "antigravity-quota"
    for directory in P.state_write_dirs(data):
        assert directory.is_dir() and (directory.stat().st_mode & 0o777) == 0o700
    now = time.time()
    assert P.owed_work(data, now) is False
    P.update_state(data, lambda s: {**s, "appended_through": ["seg-a", 10]})
    assert P.read_state(data) == {"appended_through": ["seg-a", 10]}
    assert (base / "state.json").stat().st_mode & 0o777 == 0o600
    assert P.owed_work(data, now) is True
    P.update_state(data, lambda s: {**s, "settled_through": ["seg-a", 10]})
    assert P.owed_work(data, now) is False
    P.update_state(data, lambda s: {**s, "budget_request": 2, "budget_ack": 1,
                                    "budget_next_attempt_wall": now + 100})
    assert P.owed_work(data, now) is False
    assert P.owed_work(data, now + 200) is True
    P.update_state(data, lambda s: {**s, "budget_ack": 2})
    (base / "spool" / ".pub-x.tmp").write_bytes(b"{}")
    assert P.owed_work(data, now) is False
    for sub in ("spool", "spool/appended"):
        (base / sub / "x.json").write_bytes(b"{}")
        assert P.owed_work(data, now) is True, sub
        (base / sub / "x.json").unlink()
    holder = os.open(base / "state.lock", os.O_RDWR)
    import fcntl
    fcntl.flock(holder, fcntl.LOCK_EX)
    started = time.monotonic()
    with pytest.raises(P.StateBusy):
        P.update_state(data, lambda s: s)
    assert time.monotonic() - started < 1.0
    os.close(holder)
    for i in range(205):
        assert P.append_rejected(data, name="f%d.json" % i, size=i, reason="schema",
                                 now_wall=now)
    lines = (base / "rejected.log").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 200 and lines[0].split("\t")[1:] == ["f5.json", "5", "schema"]
    P.append_rejected(data, name="a\tb\nc", size=1, reason="x y", now_wall=now)
    assert (base / "rejected.log").read_text(encoding="utf-8").splitlines()[-1].split(
        "\t")[1:] == ["?", "1", "?"]
    assert (base / "rejected.log").stat().st_mode & 0o777 == 0o600
    names = [P.spool_name(c, "agq1-" + h * 32) for c, h in (
        ("2026-12-12T10:00:00.000Z", "f"), ("2026-12-12T10:00:00.001Z", "0"),
        ("2026-12-12T10:00:00.001Z", "1"))]
    assert sorted(names) == names
    assert P.parse_spool_name(names[0]) == ("20261212T100000000Z", "agq1-" + "f" * 32)
    assert P.parse_spool_name("x.json") is None


def _agq_case_import_closure(tmp_path, monkeypatch):
    """Detects the receiver pulling in ``sqlite3``, ``bin/cctally`` or a
    ``_cctally_*`` module, statically (every import statement in its repo
    closure, lazy ones included) and at runtime through a real capture,
    pre-wake and chain (spec §6.1)."""
    import ast
    repo_seen, names = set(), set()
    queue = ["_lib_antigravity_statusline"]
    while queue:
        module = queue.pop()
        if module in repo_seen:
            continue
        repo_seen.add(module)
        tree = ast.parse((BIN / (module + ".py")).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            found = []
            if isinstance(node, ast.Import):
                found = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                found = [node.module]
            for name in found:
                top = name.split(".")[0]
                names.add(top)
                if (BIN / (top + ".py")).is_file():
                    queue.append(top)
    assert repo_seen == {"_lib_antigravity_statusline", "_lib_antigravity_quota",
                         "_lib_antigravity_paths", "_lib_accounts", "_lib_data_dir"}
    assert "sqlite3" not in names and "cctally" not in names
    assert not [n for n in names if n.startswith("_cctally")]

    world = _AgqWorld(tmp_path)
    out = tmp_path / "closure.json"
    result = world.run(_agq_payload(), closure_out=out, chain="printf chained")
    assert result.out == b"chained"
    assert len(world.receipts()) == 1                       # it really captured
    loaded = json.loads(out.read_text(encoding="utf-8"))
    modules = set(loaded["modules"])
    assert {"_lib_antigravity_quota", "_lib_antigravity_paths", "_lib_accounts",
            "subprocess"} <= modules
    assert "sqlite3" not in modules and "_sqlite3" not in modules
    assert not [m for m in modules if m.startswith("_cctally") or m == "cctally"]
    assert str(BIN / "cctally") not in loaded["files"].values()


# ── receiver cases (T3) ───────────────────────────────────────────────────

def _agq_case_no_capture_while_the_folder_moves(tmp_path, monkeypatch):
    """Detects a receipt written into a data folder that a move is copying, or
    into a copy that a move replaced, and a status line lost with it (#1001)."""
    import _lib_data_dir as D
    world = _AgqWorld(tmp_path)
    held = D.lock_exclusive(world.data, 0)
    try:
        moving = world.run(_agq_payload())
    finally:
        os.close(held)
    D.write_marker(world.data, {"folderId": "old", "role": "retained"})
    replaced = world.run(_agq_payload(), chain="printf chained")
    assert moving.out.strip() and replaced.out == b"chained"
    assert world.receipts() == [] and not world.state.exists()


def _agq_case_publish_registered(tmp_path, monkeypatch):
    """Detects a registered callback that leaves no durable receipt, a receipt
    with the wrong values, modes or name, a line that is not P2's, output on
    stderr, a non-zero exit, or no pre-wake spawn (spec §6.1, §6.3)."""
    Q, P, A = _agq_mods()
    world = _AgqWorld(tmp_path)
    before = dt.datetime.now(AGQ_UTC)
    result = world.run(_agq_payload(now=before))
    after = dt.datetime.now(AGQ_UTC)
    assert result.out == _agq_line(AGQ_LINE)
    assert result.elapsed < 0.9 + 2.0
    (name, receipt), = world.receipts()
    assert Q.validate_receipt(receipt)
    assert name == P.spool_name(receipt["captured_at"], receipt["receipt_id"])
    assert receipt["registration_id"] == AGQ_REG
    assert receipt["account_key"] == A.account_key("antigravity", "alpha@example.invalid")
    assert receipt["profile_key"] == Q.profile_key(world.cli_root)
    assert (receipt["plan"], receipt["agy_version"], receipt["frame_state"]) == (
        "pro", "1.5.18", "ok")
    assert (receipt["alert_gates"], receipt["alert_rules"]) == ("off", None)
    used = {b: receipt["buckets"][b]["used_percent"] for b in Q.BUCKETS}
    assert used == pytest.approx({"gemini-5h": 8.0, "gemini-weekly": 25.0,
                                  "3p-5h": 59.0, "3p-weekly": 100.0})
    captured = dt.datetime.strptime(receipt["captured_at"], "%Y-%m-%dT%H:%M:%S.%fZ"
                                    ).replace(tzinfo=AGQ_UTC)
    assert before - dt.timedelta(milliseconds=1) <= captured <= after
    assert (world.state.stat().st_mode & 0o777) == 0o700
    assert (world.state / "spool" / name).stat().st_mode & 0o777 == 0o600
    assert (world.state / "last" / (receipt["profile_key"] + ".json")).is_file()
    assert not list(world.state.glob(".pub-*"))
    assert not (world.state / "timing.log").exists()
    records = world.stub_records(1)
    assert records
    _agq_assert_stub_spawn(records[0], world)
    gated = {"alerts": {"enabled": True, "quota": {"enabled": True,
                                                   "actual_thresholds": [70]}}}
    (world.data / "config.json").write_text(json.dumps(gated), encoding="utf-8")
    world.run(_agq_payload(now=before))
    gated_receipts = [r for _, r in world.receipts() if r["alert_gates"] == "on"]
    assert [r["alert_rules"] for r in gated_receipts] == [
        {"enabled": True, "actual_thresholds": [70]}]


def _agq_case_no_capture_unauthorized(tmp_path, monkeypatch):
    """Detects a capture without all three authorization conditions: no
    registration or data dir, a foreign or missing registration, a manifest
    that is not ``committed``, or a CLI root that moved (spec §6.1)."""
    payload = _agq_payload()
    variants = [
        ("no-args", dict(registration=None, data=False), None),
        ("no-data-dir", dict(data=False), None),
        ("other-registration", {}, dict(registration_id="reg-other")),
        ("draining", {}, dict(state="draining")),
        ("pending-install", {}, dict(state="pending-install")),
        ("cli-root-moved", {}, dict(cli_root="/nonexistent/antigravity-cli")),
        ("no-manifest", {}, "remove"),
    ]
    for index, (label, argv_kw, manifest) in enumerate(variants):
        world = _AgqWorld(tmp_path, "w%d" % index)
        if manifest == "remove":
            (world.data / "antigravity-setup" / "manifest.json").unlink()
        elif manifest:
            world.write_manifest(**manifest)
        result = world.run(payload, **argv_kw)
        assert result.out == _agq_line(AGQ_LINE), label
        assert not world.state.exists(), label
        assert world.stub_records(0, timeout=0) == [], label
    world = _AgqWorld(tmp_path, "positive")
    world.run(payload)
    assert len(world.receipts()) == 1


def _agq_case_equal_and_changed_frames(tmp_path, monkeypatch):
    """Detects an equal frame published twice in one 15-s slot, or a changed
    frame suppressed (spec §6.3 compare-and-publish)."""
    Q, _, A = _agq_mods()
    world = _AgqWorld(tmp_path)
    now = dt.datetime.now(AGQ_UTC)
    frame_a = _agq_payload(now=now)
    frame_b = _agq_payload(now=now, fractions={"gemini-5h": 0.5})
    _agq_fresh_slot()
    world.run(frame_a)
    assert len(world.receipts()) == 1
    world.run(frame_a)
    assert len(world.receipts()) == 1
    world.run(frame_b)
    receipts = [r for _, r in world.receipts()]
    assert len(receipts) == 2
    assert len({Q.slot_of_captured(r["captured_at"]) for r in receipts}) == 1
    assert sorted(r["buckets"]["gemini-5h"]["used_percent"] for r in receipts) == \
        pytest.approx([8.0, 50.0])


def _agq_case_switch_aba_within_slot(tmp_path, monkeypatch):
    """Detects an A → B → A account switch inside one slot that loses the
    return to A or publishes out of capture order (spec §6.3)."""
    Q, _, A = _agq_mods()
    world = _AgqWorld(tmp_path)
    now = dt.datetime.now(AGQ_UTC)
    _agq_fresh_slot()
    for email in ("a@example.invalid", "b@example.invalid", "a@example.invalid"):
        world.run(_agq_payload(now=now, email=email))
    receipts = [r for _, r in world.receipts()]
    key_a = A.account_key("antigravity", "a@example.invalid")
    key_b = A.account_key("antigravity", "b@example.invalid")
    assert [r["account_key"] for r in receipts] == [key_a, key_b, key_a]
    stamps = [r["captured_at"] for r in receipts]
    assert stamps == sorted(stamps) and len(set(stamps)) == 3
    assert len({Q.slot_of_captured(s) for s in stamps}) == 1


#: The overlap phases give the capture room past any load (#1208 spec §4.2);
#: the stdin window is not replaced, so concurrent feeding stays load-bearing.
AGQ_OVERLAP_BOUNDS = {"FENCE_S": 10, "EXIT_UNCHAINED_S": 15}
def _agq_overlap_phase(world: "_AgqWorld", payloads, *, pauses=None,
                       sequential: bool = False) -> "list[dict]":
    """Run one receiver per payload through the launcher at once: write and
    close each stdin right after starting its process (no receiver waits on
    another), then collect. Returns the
    receipts this phase added. ``pauses`` maps a receiver index to extra
    pause points; ``sequential`` restores the old one-at-a-time feeding
    (the probe's control only)."""
    Q, _, _ = _agq_mods()
    before = {name for name, _ in world.receipts()}
    procs = []
    for index in range(len(payloads)):
        spec = {"bounds": AGQ_OVERLAP_BOUNDS, **((pauses or {}).get(index) or {})}
        cmd = [sys.executable, str(world.lib / "agq_launcher.py"), str(world.lib),
               str(world.receiver), json.dumps(spec), "-"] + world.argv()
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, env=world.env())
        procs.append(proc)
        if not sequential:
            try:
                with proc.stdin:
                    proc.stdin.write(payloads[index])
            except OSError:
                pass
            # communicate() on Python 3.11/3.12 would flush the closed pipe.
            proc.stdin = None
    if sequential:
        outputs = [p.communicate(payload, timeout=30) for p, payload in zip(procs, payloads)]
    else:
        outputs = [p.communicate(timeout=30) for p in procs]
    assert [p.returncode for p in procs] == [0] * len(procs)
    assert all(err == b"" for _out, err in outputs)
    receipts = [r for name, r in world.receipts() if name not in before]
    assert all(Q.validate_receipt(r) for r in receipts)
    assert not list(world.state.glob(".pub-*"))
    return receipts


def _agq_3p_used(receipts) -> "list[float]":
    return [round(r["buckets"]["3p-5h"]["used_percent"], 6) for r in receipts]


def _agq_case_overlapping_receivers(tmp_path, monkeypatch):
    """Detects concurrent receivers that lose a changed frame, including on
    the profile-lock timeout path, publish an invalid receipt, or leave a
    temporary file (spec §6.3, R-11; #1208 §4.2)."""
    import fcntl
    Q, P, _ = _agq_mods()
    world = _AgqWorld(tmp_path)
    now = dt.datetime.now(AGQ_UTC)
    frame_a = _agq_payload(now=now)
    frame_b = _agq_payload(now=now, fractions={"3p-5h": 0.2})
    # Phase 1, forced contention: the profile lock is held, so every receiver
    # publishes without comparing; five receipts show that path ran.
    base = P.ensure_state_dir(world.data)
    assert (base.stat().st_mode & 0o777) == 0o700
    profile_lock = P.open_lock(base / P.LAST / (Q.profile_key(world.cli_root) + ".lock"))
    try:
        fcntl.flock(profile_lock, fcntl.LOCK_EX)
        receipts = _agq_overlap_phase(world, [frame_a] * 4 + [frame_b])
    finally:
        os.close(profile_lock)
    assert len(receipts) == 5
    used = _agq_3p_used(receipts)
    assert 80.0 in used and 59.0 in used, used
    # Phase 2, natural concurrency: the lock is free and equal frames may
    # dedupe, but this pair's changed frame is never lost.
    frame_c = _agq_payload(now=now, fractions={"3p-5h": 0.35})
    frame_d = _agq_payload(now=now, fractions={"3p-5h": 0.1})
    receipts = _agq_overlap_phase(world, [frame_c] * 4 + [frame_d])
    used = _agq_3p_used(receipts)
    assert 65.0 in used and 90.0 in used, used
    assert len(receipts) <= 5


def _agq_case_chain_forwarding(tmp_path, monkeypatch):
    """Detects chained output that is not forwarded exactly (a non-zero
    foreign exit and empty output included), or a foreign command that does not
    receive the original bytes, while capture still happens (P1, spec §6.1)."""
    world = _AgqWorld(tmp_path)
    payload = _agq_payload()
    assert world.run(payload, chain="printf 'foreign-line'").out == b"foreign-line"
    assert len(world.receipts()) == 1
    assert world.run(payload, chain="true").out == b""
    assert world.run(payload, chain="printf x; exit 3").out == b"x"
    got = tmp_path / "got.bin"
    result = world.run(payload, chain='cat > "$AGQ_OUT"; printf ok',
                       env=world.env(AGQ_OUT=str(got)))
    assert result.out == b"ok" and got.read_bytes() == payload


def _agq_case_chain_backpressure(tmp_path, monkeypatch):
    """Detects a pump that deadlocks when the foreign command writes before it
    reads, in both directions (spec §6.1)."""
    world = _AgqWorld(tmp_path)
    payload = _agq_pad(_agq_payload(), AGQ_MIB)
    script = ("import sys, hashlib; o = sys.stdout.buffer; o.write(b'x' * 2097152); "
              "o.flush(); d = sys.stdin.buffer.read(); "
              "o.write(hashlib.sha256(d).hexdigest().encode())")
    import shlex
    chain = "%s -c %s" % (shlex.quote(sys.executable), shlex.quote(script))
    result = world.run(payload, chain=chain)
    assert result.out == b"x" * 2097152 + hashlib.sha256(payload).hexdigest().encode()
    assert len(world.receipts()) == 1


def _agq_case_chain_timeout_kills_group(tmp_path, monkeypatch):
    """Detects a hung foreign command that outlives the 4-s ceiling, survives
    SIGTERM-ignoring as a process group, or whose buffered bytes replace the
    fallback line (spec §6.1)."""
    world = _AgqWorld(tmp_path)
    pidfile = tmp_path / "foreign.pid"
    chain = ('echo $$ > "$AGQ_PID"; printf partial; trap "" TERM; '
             'while :; do sleep 1; done')
    result = world.run(_agq_payload(), chain=chain, env=world.env(AGQ_PID=str(pidfile)))
    assert result.out == _agq_line(AGQ_FALLBACK)
    assert 3.5 <= result.elapsed < 4.0 + 2.0
    assert len(world.receipts()) == 1
    pgid = int(pidfile.read_text().strip())
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.05)
    else:
        pytest.fail("foreign process group %d still alive" % pgid)


def _agq_case_blocked_sink(tmp_path, monkeypatch):
    """Detects a receiver that blocks past its 4-s ceiling when its own stdout
    stops being read (spec §6.1)."""
    world = _AgqWorld(tmp_path)
    result = world.run(_agq_payload(), chain="head -c 8388608 /dev/zero",
                       read_stdout=False)
    assert result.elapsed < 4.0 + 2.0
    assert len(world.receipts()) == 1


def _agq_case_fence_cancel(tmp_path, monkeypatch):
    """Detects a capture published after the 0.6-s fence when it had not yet
    passed its cancel check, or an exit later than 0.9 s (spec §6.1)."""
    world = _AgqWorld(tmp_path)
    result = world.run(_agq_payload(), pauses={"before_check": 0.75})
    assert result.out == _agq_line(AGQ_LINE)
    assert result.elapsed < 0.9 + 2.0
    assert world.receipts() == []
    assert world.stub_records(1), "the pre-wake ran before the cancel check"
    world.run(_agq_payload())
    assert len(world.receipts()) == 1


#: Every gated receiver's own deadline, well inside ``_agq_proc``'s 30-s
#: timeout (#1208 spec §4.1).
AGQ_GATED_BOUNDS = {"EXIT_UNCHAINED_S": 20}


def _agq_pause_records(path: Path) -> "list[dict]":
    """The launcher's ``record`` lines: one per object pause that returned."""
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()]


def _agq_case_canaries(tmp_path, monkeypatch):
    """Detects any payload field other than the validated ones reaching disk:
    canaries in every field, version, plan, resets, email, unknown buckets and
    bucket extras, through a capture and a rejection (spec §6.3)."""
    Q, _, A = _agq_mods()
    world = _AgqWorld(tmp_path)
    email = " Canary-Email-Q7@Canary-Mail.Invalid "
    canaries = {
        "version": "canary_version_q1", "plan_tier": "canary-plan-q2",
        "cwd": "/canary-cwd-q3", "session_id": "canary-session-q4",
        "conversation_id": "canary-conversation-q5",
        "transcript_path": "/canary-transcript-q6", "product": "canary-product-q8",
        "model": {"id": "canary-model-q9", "display_name": "canary-display-q10"},
        "workspace": {"current_dir": "/canary-ws-q11", "project_dir": "/canary-ws-q12"},
        "cost": {"total": "canary-cost-q13"}, "context_window": "canary-context-q14",
        "agent_state": "canary-state-q15", "terminal_width": "canary-width-q16",
    }

    def edit(body):
        body["quota"]["canary-bucket-q17"] = {"remaining_fraction": 0.5,
                                              "reset_time": "canary-reset-q18"}
        body["quota"]["3p-weekly"]["reset_time"] = "canary-reset-q19"
        body["quota"]["3p-weekly"]["note"] = "canary-note-q20"
        body["quota"]["gemini-weekly"]["remaining_amount"] = "canary-amount-q21"
        body["quota"]["gemini-5h"]["reset_in_seconds"] = "canary-countdown-q22"

    payload = _agq_payload(email=email, extra=canaries, edit=edit)
    result = world.run(payload)
    (name, receipt), = world.receipts()
    assert receipt["account_key"] == A.account_key(
        "antigravity", "canary-email-q7@canary-mail.invalid")
    assert (receipt["plan"], receipt["agy_version"]) == ("other", None)
    assert receipt["diagnostics"] == {"unknown_buckets": 1}
    assert receipt["buckets"]["3p-weekly"] == {"state": "unusable",
                                               "reason": "malformed_reset"}
    assert receipt["buckets"]["gemini-weekly"]["state"] == "usable"
    world.run(_agq_pad(payload, AGQ_MIB + 1))
    assert "oversize" in (world.state / "rejected.log").read_text(encoding="utf-8")
    blobs = [p.read_bytes() for p in world.data.rglob("*") if p.is_file()]
    blobs.append(result.out)
    assert len(blobs) >= 5
    needles = [b"canary", b"Canary", b"CANARY", b"q7@"]
    for blob in blobs:
        assert not [n for n in needles if n in blob], blob[:200]


def _agq_case_rename_after_fence_is_folded(tmp_path, monkeypatch):
    """Detects a rename that passed the cancel check and completes after the
    fence but is never journaled, folded or settled without a later
    callback: the pre-woken worker owns the lease and its exit re-scan sees
    the rename (spec §6.1 steps 2–4, §6.4; bundle 3's real worker). The worker
    is held at its exit scan, having found nothing owed, before the gate lets
    the rename through after the fence (#1208 §4.3)."""
    world = _AgwWorld(tmp_path, monkeypatch)
    try:
        world.hold("before_exit_scan")
        gate = world.base / "rename.gate"
        record = world.base / "pauses.jsonl"
        thread, box = world.receive_in_background(_agq_payload(), pauses={
            "bounds": AGQ_GATED_BOUNDS, "fence_after_check": True,
            "after_check": {"fence": True, "gate": str(gate)}, "record": str(record)})
        holder = world.held("before_exit_scan")
        assert world.spool() == [] and world.frames() == set(), "nothing renamed yet"
        gate.write_text("", encoding="utf-8")
        thread.join(30)
        assert not thread.is_alive() and "result" in box, "the receiver did not end"
        assert box["result"].out == _agq_line(AGQ_LINE)
        assert _agq_pause_records(record) == [
            {"point": "after_check", "met": True, "cancelled": True, "gate": str(gate)}]
        (name,) = world.spool()
        rid = name.split("-", 1)[1][:-5]
        assert world.worker_pids() == {holder}, "the post-wake found the lease held"
        world.release("before_exit_scan", holder)
        world.quiesce()
        assert world.frames() == {rid}
        world.assert_settled({rid})
        assert world.worker_pids() == {holder}, "only the pre-woken worker ran"
        assert world.exits() == {holder: "clean"}
    finally:
        survivors = world.close()
    assert survivors == [], survivors


_AGQ_CASES = {
    fn.__name__[len("_agq_case_"):]: fn for fn in (
        _agq_case_kernel_classifier,
        _agq_case_kernel_reset_window,
        _agq_case_kernel_version_plan_email,
        _agq_case_kernel_frame_and_digest,
        _agq_case_kernel_alert_rules,
        _agq_case_kernel_render,
        _agq_case_paths_protected_roots,
        _agq_case_paths_state_and_owed,
        _agq_case_import_closure,
        _agq_case_no_capture_while_the_folder_moves,
        _agq_case_publish_registered,
        _agq_case_no_capture_unauthorized,
        _agq_case_equal_and_changed_frames,
        _agq_case_switch_aba_within_slot,
        _agq_case_overlapping_receivers,
        _agq_case_chain_forwarding,
        _agq_case_chain_backpressure,
        _agq_case_chain_timeout_kills_group,
        _agq_case_blocked_sink,
        _agq_case_fence_cancel,
        _agq_case_canaries,
        _agq_case_rename_after_fence_is_folded,
    )
}


@pytest.mark.parametrize("case", sorted(_AGQ_CASES))
def test_antigravity_statusline_receiver_contract(case, tmp_path, monkeypatch):
    """#1145 S2 F17 receiver: the pure kernels (T1) and the status-line
    receiver process (T3). Each case's docstring names the failure it detects."""
    _AGQ_CASES[case](tmp_path, monkeypatch)


# ── #1145 S2 T2: the stats fold (§6.6, §8 F17 fold) ────────────────────────

AGF_PROFILE_ROOT = "/home/agf/.gemini/antigravity-cli"
AGF_SEGMENT = "observations-2026-12.jsonl"
AGF_TABLES = ("antigravity_quota_frames", "antigravity_quota_readings",
              "antigravity_quota_fold_diagnostics", "antigravity_quota_pairs",
              "antigravity_quota_intervals")
AGF_RESET_OFFSETS = {"gemini-5h": 3600, "gemini-weekly": 3 * 86400,
                     "3p-5h": 7200, "3p-weekly": 4 * 86400}


def agf_receipt_obs(*, captured, email="alpha@example.invalid",
                    used=(10.0, 20.0, 30.0, 40.0), nonce=1, gates="off",
                    rules=None, profile_root=AGF_PROFILE_ROOT):
    """One receipt built by B1's kernels and journaled exactly as §6.5 defines
    the observation (the worker that appends it is B3's)."""
    import _lib_accounts as A
    import _lib_antigravity_quota as Q
    import _lib_journal as J
    quota = {}
    for (bucket, offset), value in zip(AGF_RESET_OFFSETS.items(), used):
        quota[bucket] = {
            "remaining_fraction": round(1.0 - value / 100.0, 6),
            "reset_in_seconds": offset,
            "reset_time": (captured + dt.timedelta(seconds=offset)).strftime(
                "%Y-%m-%dT%H:%M:%SZ")}
    payload = {"plan_tier": "Pro", "version": "1.20.3", "quota": quota}
    if email is not None:
        payload["email"] = email
    frame = Q.normalize_frame(json.dumps(payload).encode("utf-8"), captured)
    account = (A.account_key("antigravity", frame.email)
               if frame.email else Q.UNATTRIBUTED)
    receipt = Q.build_receipt(
        frame, registration_id="reg-b2", profile_key=Q.profile_key(profile_root),
        account_key=account, alert_gates=gates, alert_rules=rules,
        captured_at=captured, nonce="%032x" % nonce)
    return J.make_obs(at=receipt["captured_at"], src="antigravity-statusline",
                      provider="antigravity", account=account,
                      payload={"kind": "antigravity_quota_receipt", **receipt})


def _agf_rows(conn, table):
    return sorted(tuple(r) for r in conn.execute(f"SELECT * FROM {table}"))


def _agf_dump(conn):
    """Every Antigravity quota row, canonically ordered."""
    return {table: _agf_rows(conn, table) for table in AGF_TABLES}


def _agf_foreign_dump(conn):
    """Every row of every table OTHER than the three Antigravity tables and
    the Antigravity registry rows: what a fold must never touch."""
    names = [r[0] for r in conn.execute(
        "SELECT name FROM sqlite_schema WHERE type='table' "
        "AND name NOT LIKE 'sqlite_%' ORDER BY name")]
    out = {}
    for name in names:
        if name in AGF_TABLES:
            continue
        where = (" WHERE provider IS NOT 'antigravity'"
                 if name == "accounts" else "")
        out[name] = sorted(
            tuple(r) for r in conn.execute(f"SELECT * FROM {name}{where}"))
    return out


def _agf_diag(conn, kind):
    row = conn.execute(
        "SELECT count FROM antigravity_quota_fold_diagnostics WHERE kind = ?",
        (kind,)).fetchone()
    return 0 if row is None else row[0]


def test_antigravity_quota_fold_is_idempotent_and_isolated(tmp_path, monkeypatch):
    """#1145 S2 §8 F17 fold (spec §6.6). Detects: a replayed or duplicated
    receipt adding rows (a crash between the journal append and the spool
    rename re-appends the same line); a `receipt_id` with a different body,
    or a forged self-ID, that is inserted rather than counted; a fold that
    touches any Codex or Claude table or moves Claude's content revision; an
    interrupted ingest cycle that keeps a half fold; a rebuild that disagrees
    with live ingest; and an interrupted publication missing Antigravity rows
    that the recovery shortcut accepts; and (amendment A1) a derived pair or
    interval row that a duplicate moves, a rolled-back cycle keeps, a
    rebuild disagrees with, or a missing, extra or wrong summary, frame or
    reading the shortcut accepts."""
    import copy
    from conftest import load_script, redirect_paths
    monkeypatch.setenv("CCTALLY_TEST_NO_ACCOUNT_BOUND_CUTOVER", "1")
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    import _cctally_core as core
    import _cctally_journal as jr
    import _lib_antigravity_quota as Q
    import _lib_journal as J

    cap = dt.datetime(2026, 12, 12, 10, 0, tzinfo=AGQ_UTC)
    first = agf_receipt_obs(captured=cap)
    receipt = {k: v for k, v in first["payload"].items() if k != "kind"}
    assert Q.validate_receipt(receipt), "the fixture receipt must be valid"

    # ── the pure fold on a fresh index, beside a Codex and a Claude population
    conn = ns["open_db"]()
    try:
        conn.execute(
            "INSERT INTO quota_threshold_events (source, source_root_key, "
            "logical_limit_key, observed_slot, window_minutes, resets_at_utc, "
            "threshold, qualifying_kind, severity, created_at_utc, disposition, "
            "alerted_at, account_key) VALUES ('codex','root','lim','primary',"
            "10080,'2026-12-14T00:00:00Z',90,'actual','warn',"
            "'2026-12-12T09:00:00Z','alerted','2026-12-12T09:00:00Z','acct')")
        conn.execute(
            "INSERT INTO accounts (account_key, provider, label_source, "
            "first_seen_utc, last_seen_utc) VALUES ('c' || hex(randomblob(4)),"
            " 'codex', 'auto', '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z')")
        conn.commit()
        foreign_before = _agf_foreign_dump(conn)
        assert foreign_before["quota_threshold_events"], "positive population"

        assert jr.fold_antigravity_receipt(conn, first, AGF_SEGMENT, 0) == (
            "inserted")
        assert jr.fold_antigravity_receipt(conn, first, AGF_SEGMENT, 900) == (
            "duplicate")
        frames = [tuple(r) for r in conn.execute(
            "SELECT receipt_id, journal_segment, journal_offset, account_key, "
            "plan, alert_gates, frame_state FROM antigravity_quota_frames")]
        assert frames == [(receipt["receipt_id"], AGF_SEGMENT, 0,
                           receipt["account_key"], "pro", "off", "ok")]
        readings = [tuple(r) for r in conn.execute(
            "SELECT bucket_id, pool_id, window_minutes, state, used_percent, "
            "resets_at_utc, captured_at_utc FROM antigravity_quota_readings "
            "ORDER BY bucket_id")]
        assert [r[:4] for r in readings] == sorted(
            (b, pool, minutes, "usable")
            for b, (pool, minutes) in Q.BUCKETS.items())
        for row in readings:
            body = receipt["buckets"][row[0]]
            assert row[4] == body["used_percent"]
            assert row[5] == body["reset_utc"]
            assert row[6] == receipt["captured_at"]
        # the derived cache: one pair row, one singleton interval per bucket
        assert [tuple(r) for r in conn.execute(
            "SELECT profile_key, account_key, first_captured_at_utc, "
            "last_captured_at_utc FROM antigravity_quota_pairs")] == [
            (receipt["profile_key"], receipt["account_key"],
             receipt["captured_at"], receipt["captured_at"])]
        intervals = [tuple(r) for r in conn.execute(
            "SELECT bucket_id, lo_reset_ms, hi_reset_ms, anchor_reset_ms, "
            "first_receipt_id, last_receipt_id, first_used_percent, "
            "max_used_percent, diff_captured_at_utc FROM "
            "antigravity_quota_intervals ORDER BY bucket_id")]
        assert [(i[0], i[4], i[5], i[8]) for i in intervals] == [
            (b, receipt["receipt_id"], receipt["receipt_id"], None)
            for b in sorted(Q.BUCKETS)]
        for i in intervals:
            body = receipt["buckets"][i[0]]
            assert i[1] == i[2] == i[3] == Q.instant_ms(body["reset_utc"])
            assert i[6] == i[7] == body["used_percent"]
        registry = [tuple(r) for r in conn.execute(
            "SELECT provider, first_seen_utc, last_seen_utc FROM accounts "
            "WHERE account_key = ?", (receipt["account_key"],))]
        assert registry == [("antigravity", first["at"], first["at"])]

        # A different body under the first receipt's ID, and a forged ID.
        tampered = copy.deepcopy(first)
        tampered["payload"]["buckets"]["gemini-5h"]["used_percent"] = 99.0
        forged = copy.deepcopy(first)
        forged["payload"]["receipt_id"] = "agq1-" + "0" * 32
        assert jr.fold_antigravity_receipt(conn, tampered, AGF_SEGMENT, 1) == (
            "invalid")
        assert jr.fold_antigravity_receipt(conn, forged, AGF_SEGMENT, 2) == (
            "invalid")
        assert _agf_diag(conn, "receipt_invalid") == 2
        assert len(_agf_rows(conn, "antigravity_quota_frames")) == 1

        # An unattributed receipt folds without a registry row.
        anonymous = agf_receipt_obs(captured=cap + dt.timedelta(minutes=1),
                                    email=None, nonce=2)
        assert jr.fold_antigravity_receipt(conn, anonymous, AGF_SEGMENT, 3) == (
            "inserted")
        assert conn.execute(
            "SELECT COUNT(*) FROM accounts WHERE account_key = 'unattributed'"
        ).fetchone()[0] == 0
        assert len(_agf_rows(conn, "antigravity_quota_readings")) == 8
        conn.commit()
        assert _agf_foreign_dump(conn) == foreign_before, (
            "the fold touched a non-Antigravity row")
    finally:
        conn.close()

    # ── through the journal: crashes between the append and the rename ─────
    tmp_path_2 = tmp_path / "journal-case"
    tmp_path_2.mkdir()
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path_2)
    import _cctally_core as core
    import _cctally_journal as jr
    second = agf_receipt_obs(captured=cap + dt.timedelta(minutes=5), nonce=3)
    ends = [jr.append_record(second) for _ in range(3)]
    line = ends[1][1] - ends[0][1]
    starts = [(seg, end - line) for seg, end in ends]
    assert len({tuple(s) for s in starts}) == 3, "three physical copies"

    # A cycle interrupted after its fold and before its commit keeps nothing.
    calls = {"n": 0}
    real_write_cursor = jr._write_cursor

    def _crash_once(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("crash before the cycle commit")
        return real_write_cursor(*args, **kwargs)

    monkeypatch.setattr(jr, "_write_cursor", _crash_once)
    with pytest.raises(RuntimeError):
        jr.run_stats_ingest(mode="authoritative")
    conn = ns["open_db"]()
    try:
        assert _agf_rows(conn, "antigravity_quota_frames") == []
        assert _agf_rows(conn, "antigravity_quota_pairs") == []
        assert _agf_rows(conn, "antigravity_quota_intervals") == []
    finally:
        conn.close()
    result = jr.run_stats_ingest(mode="authoritative")
    assert result.ran and result.consumed == 3
    monkeypatch.setattr(jr, "_write_cursor", real_write_cursor)
    conn = ns["open_db"]()
    try:
        live = _agf_dump(conn)
        coordinate = [tuple(r) for r in conn.execute(
            "SELECT journal_segment, journal_offset FROM antigravity_quota_frames")]
    finally:
        conn.close()
    assert coordinate == [tuple(starts[0])], "the first copy's coordinate stays"
    assert len(live["antigravity_quota_readings"]) == 4
    assert len(live["antigravity_quota_pairs"]) == 1
    assert len(live["antigravity_quota_intervals"]) == 4
    # A re-run consumes nothing and adds nothing.
    assert jr.run_stats_ingest(mode="authoritative").consumed == 0

    # ── a cold rebuild reproduces the live fold exactly ────────────────────
    jr.rebuild_stats_index(context=jr.RebuildContext(trigger="test-fixture"))
    conn = ns["open_db"]()
    try:
        assert _agf_dump(conn) == live
    finally:
        conn.close()

    # ── the recovery shortcut sees Antigravity rows ────────────────────────
    hw = jr.journal_safe_high_water()
    db_path = Path(core.DB_PATH)
    assert jr.stats_index_matches_journal_prefix(db_path, hw), (
        "positive control: a valid rebuilt index matches its prefix")
    raw = sqlite3.connect(str(db_path))
    try:
        frame_row = raw.execute(
            "SELECT * FROM antigravity_quota_frames").fetchone()
        raw.execute("DELETE FROM antigravity_quota_frames")
        raw.commit()
    finally:
        raw.close()
    assert not jr.stats_index_matches_journal_prefix(db_path, hw), (
        "an index missing a frame was accepted")
    raw = sqlite3.connect(str(db_path))
    try:
        raw.execute("INSERT INTO antigravity_quota_frames VALUES "
                    f"({','.join('?' * len(frame_row))})", frame_row)
        raw.commit()
        assert jr.stats_index_matches_journal_prefix(db_path, hw)
        raw.execute("DELETE FROM antigravity_quota_readings "
                    "WHERE bucket_id = '3p-weekly'")
        raw.commit()
    finally:
        raw.close()
    assert not jr.stats_index_matches_journal_prefix(db_path, hw), (
        "an index missing a reading was accepted")

    # Amendment A1: a missing, extra or wrong frame, reading or derived
    # summary is refused; each probe is undone before the next.
    def probe(mutate, undo, what):
        raw = sqlite3.connect(str(db_path))
        try:
            raw.execute(mutate[0], mutate[1])
            raw.commit()
        finally:
            raw.close()
        accepted = jr.stats_index_matches_journal_prefix(db_path, hw)
        raw = sqlite3.connect(str(db_path))
        try:
            raw.execute(undo[0], undo[1])
            raw.commit()
        finally:
            raw.close()
        assert not accepted, f"an index with {what} was accepted"
        assert jr.stats_index_matches_journal_prefix(db_path, hw), what

    jr.rebuild_stats_index(context=jr.RebuildContext(trigger="test-fixture"))
    hw = jr.journal_safe_high_water()
    assert jr.stats_index_matches_journal_prefix(db_path, hw)
    check = sqlite3.connect(str(db_path))
    try:
        (rid,) = check.execute(
            "SELECT receipt_id FROM antigravity_quota_frames").fetchone()
        pair = check.execute("SELECT * FROM antigravity_quota_pairs").fetchone()
        interval = check.execute(
            "SELECT * FROM antigravity_quota_intervals "
            "WHERE bucket_id = 'gemini-5h'").fetchone()
    finally:
        check.close()
    probe(("UPDATE antigravity_quota_frames SET plan = 'free'", ()),
          ("UPDATE antigravity_quota_frames SET plan = 'pro'", ()),
          "a wrong frame")
    probe(("INSERT INTO antigravity_quota_frames SELECT 'agq1-extra', "
           "journal_segment, journal_offset + 1, captured_at_utc, profile_key, "
           "account_key, plan, alert_gates, alert_rules, agy_version, "
           "frame_state FROM antigravity_quota_frames WHERE receipt_id = ?",
           (rid,)),
          ("DELETE FROM antigravity_quota_frames WHERE receipt_id = 'agq1-extra'",
           ()), "an extra frame")
    probe(("UPDATE antigravity_quota_readings SET reset_ms = reset_ms + 1 "
           "WHERE bucket_id = 'gemini-5h'", ()),
          ("UPDATE antigravity_quota_readings SET reset_ms = reset_ms - 1 "
           "WHERE bucket_id = 'gemini-5h'", ()), "a wrong reset key")
    probe(("DELETE FROM antigravity_quota_pairs", ()),
          ("INSERT INTO antigravity_quota_pairs VALUES (?,?,?,?)", pair),
          "a missing pair summary")
    probe(("INSERT INTO antigravity_quota_pairs VALUES "
           "('extra-profile', 'unattributed', ?, ?)", (pair[2], pair[3])),
          ("DELETE FROM antigravity_quota_pairs "
           "WHERE profile_key = 'extra-profile'", ()),
          "an extra pair summary")
    probe(("DELETE FROM antigravity_quota_intervals WHERE bucket_id = 'gemini-5h'",
           ()),
          ("INSERT INTO antigravity_quota_intervals VALUES "
           f"({','.join('?' * len(interval))})", interval),
          "a missing interval summary")
    probe(("INSERT INTO antigravity_quota_intervals SELECT profile_key, "
           "account_key, bucket_id, lo_reset_ms + 3600000, hi_reset_ms + 3600000, "
           "anchor_reset_ms + 3600000, first_captured_at_utc, first_receipt_id, "
           "first_used_percent, last_captured_at_utc, last_receipt_id, "
           "last_used_percent, max_used_percent, diff_captured_at_utc, "
           "diff_receipt_id FROM antigravity_quota_intervals "
           "WHERE bucket_id = 'gemini-5h'", ()),
          ("DELETE FROM antigravity_quota_intervals WHERE bucket_id = 'gemini-5h' "
           "AND lo_reset_ms = ?", (interval[3] + 3600000,)),
          "an extra interval summary")
    probe(("UPDATE antigravity_quota_intervals SET max_used_percent = 99.5 "
           "WHERE bucket_id = 'gemini-5h'", ()),
          ("UPDATE antigravity_quota_intervals SET max_used_percent = ? "
           "WHERE bucket_id = 'gemini-5h'", (interval[12],)),
          "a wrong interval summary")


# ── #1145 S2 T4: the worker and the CLI drain (§6.4, §8 F17 hand-off) ─────

AGW_BARRIER_ENV = "CCTALLY_TEST_AGQ_BARRIER"
#: The spec's own cap and watchdog; only the retry delays and the ingest
#: bound are shortened, so a blocked fold is seen within a second.
AGW_TIMING = {"cap_s": 45, "watchdog_s": 60, "retry_delays_s": [0.2, 0.4, 0.8, 1.6]}


class _AgwWorld:
    """A redirected cctally namespace (``HOME`` = the scratch base) whose agy
    status line is registered: the real receiver and the real worker from
    ``bin/``, a committed manifest, and the worker's test barrier
    (``CCTALLY_TEST_AGQ_BARRIER``). Every spawned worker announces itself in
    ``events.jsonl``; ``close()`` kills and reports any survivor."""

    def __init__(self, tmp_path: Path, monkeypatch, *, timing=None):
        self.base = tmp_path / "agw"
        self.base.mkdir()
        self.ns = load_script()
        redirect_paths(self.ns, monkeypatch, self.base)
        import _cctally_core as core
        import _lib_antigravity_paths as P
        self.core, self.P = core, P
        self.data = Path(core.APP_DIR)
        os.chmod(self.data, 0o700)
        cli = self.base / ".gemini" / "antigravity-cli"
        cli.mkdir(parents=True)
        self.cli_root = os.path.realpath(cli)
        self.write_manifest()
        self.barrier = self.base / "barrier"
        self.barrier.mkdir()
        self.set_timing(**(timing or {}))
        monkeypatch.setenv(AGW_BARRIER_ENV, str(self.barrier))
        monkeypatch.delenv("ANTIGRAVITY_DATA_DIR", raising=False)
        self.launcher = self.base / "agw_launcher.py"
        self.launcher.write_text(_AGQ_LAUNCHER, encoding="utf-8")
        self._fd_holds: list = []

    # setup ──────────────────────────────────────────────────────────────
    @property
    def state_dir(self) -> Path:
        return self.data / "antigravity-quota"

    def write_manifest(self, **fields):
        manifest = {"state": "committed", "registration_id": AGQ_REG,
                    "cli_root": self.cli_root}
        manifest.update(fields)
        target = self.data / "antigravity-setup"
        target.mkdir(parents=True, exist_ok=True)
        (target / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    def set_timing(self, **timing):
        (self.barrier / "timing.json").write_text(
            json.dumps({**AGW_TIMING, **timing}), encoding="utf-8")

    def module(self):
        return importlib.import_module("_cctally_antigravity_quota")

    # processes ──────────────────────────────────────────────────────────
    def receive(self, payload: bytes, *, pauses=None):
        args = ["--registration", AGQ_REG, "--data-dir", str(self.data)]
        receiver = str(BIN / "_lib_antigravity_statusline.py")
        if pauses:
            cmd = [sys.executable, str(self.launcher), str(BIN), receiver,
                   json.dumps(pauses), "-"] + args
        else:
            cmd = [sys.executable, receiver] + args
        result = _agq_proc(cmd, env=dict(os.environ), chunks=[payload])
        assert result.rc == 0 and result.err == b"", result
        return result

    def receive_in_background(self, payload: bytes, *, pauses=None):
        import threading
        box = {}
        thread = threading.Thread(
            target=lambda: box.setdefault("result", self.receive(payload, pauses=pauses)),
            daemon=True)
        thread.start()
        return thread, box

    def request(self) -> str:
        return self.P.request_worker(self.data, AGQ_REG, interpreter=sys.executable,
                                     cctally_path=str(BIN / "cctally"))

    # the barrier ────────────────────────────────────────────────────────
    def hold(self, step: str) -> None:
        (self.barrier / ("hold." + step)).write_text("", encoding="utf-8")

    def held(self, step: str, timeout: float = 45.0) -> int:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            found = list(self.barrier.glob("held.%s.*" % step))
            if found:
                return int(found[0].name.rsplit(".", 1)[1])
            time.sleep(0.02)
        raise AssertionError("no process reached %s; events=%s" % (step, self.events()))

    def release(self, step: str, pid: int) -> None:
        (self.barrier / ("held.%s.%d" % (step, pid))).unlink()

    def events(self) -> "list[dict]":
        path = self.barrier / "events.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
                if line.strip()]

    def wait_event(self, pred, timeout: float = 45.0) -> dict:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            for event in self.events():
                if pred(event):
                    return event
            time.sleep(0.02)
        raise AssertionError("event not seen; events=%s" % self.events())

    def worker_pids(self) -> "set[int]":
        return {e["pid"] for e in self.events() if e["kind"] == "start"}

    def lives(self) -> "list[dict]":
        return [e for e in self.events() if e["kind"] == "leased"]

    def exits(self) -> "dict[int, str]":
        return {e["pid"]: e["outcome"] for e in self.events() if e["kind"] == "exit"}

    @staticmethod
    def alive(pid: int) -> bool:
        try:
            done, _status = os.waitpid(pid, os.WNOHANG)
            if done == pid:
                return False
        except ChildProcessError:
            pass
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True

    def kill(self, pid: int) -> None:
        import signal
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            return
        deadline = time.monotonic() + 10
        while self.alive(pid) and time.monotonic() < deadline:
            time.sleep(0.02)
        assert not self.alive(pid)
        for stale in self.barrier.glob("held.*.%d" % pid):
            stale.unlink()      # a dead holder's claim must not satisfy held()

    def quiesce(self, timeout: float = 90.0) -> None:
        """Wait until every worker that ever started has ended and nothing
        holds the lease or the token, stable for half a second."""
        deadline = time.monotonic() + timeout
        quiet_since = None
        while time.monotonic() < deadline:
            busy = [pid for pid in self.worker_pids() if self.alive(pid)]
            if not busy:
                busy = [name for name in ("quota.lease", "spawn.lock")
                        if (self.state_dir / name).exists()
                        and self.P.lock_held(self.state_dir / name)]
            if busy:
                quiet_since = None
            elif quiet_since is None:
                quiet_since = time.monotonic()
            elif time.monotonic() - quiet_since >= 0.5:
                return
            time.sleep(0.05)
        raise AssertionError("workers did not quiesce; events=%s" % self.events())

    def close(self) -> "list[int]":
        for fd in self._fd_holds:
            try:
                os.close(fd)
            except OSError:
                pass
        survivors = []
        for pid in self.worker_pids():
            if self.alive(pid):
                deadline = time.monotonic() + 5
                while self.alive(pid) and time.monotonic() < deadline:
                    time.sleep(0.05)
                if self.alive(pid):
                    survivors.append(pid)
                    self.kill(pid)
        for proc in list(self.P._SPAWNED):
            proc.poll()
        return survivors

    # locks a test holds from outside ───────────────────────────────────
    def flock(self, path: Path, *, exclusive: bool = True) -> int:
        import fcntl
        fd = os.open(str(path), os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        self._fd_holds.append(fd)
        return fd

    def unflock(self, fd: int) -> None:
        self._fd_holds.remove(fd)
        os.close(fd)

    def publish_shared_by_other(self) -> bool:
        """True while someone else holds ``publish.lock`` (a receiver)."""
        return self.P.lock_held(self.state_dir / "publish.lock")

    # observations ───────────────────────────────────────────────────────
    def state(self) -> dict:
        return self.P.read_state(self.data)

    def spool(self) -> "list[str]":
        return sorted(p.name for p in (self.state_dir / "spool").glob("*.json"))

    def appended(self) -> "list[str]":
        return sorted(p.name for p in (self.state_dir / "spool" / "appended").glob("*.json"))

    def frame_rows(self) -> "list[tuple]":
        db = Path(self.core.DB_PATH)
        if not db.exists():
            return []
        conn = sqlite3.connect("file:%s?mode=ro" % db, uri=True)
        try:
            return [tuple(r) for r in conn.execute(
                "SELECT receipt_id, journal_segment, journal_offset "
                "FROM antigravity_quota_frames ORDER BY journal_segment, journal_offset")]
        except sqlite3.OperationalError:
            return []
        finally:
            conn.close()

    def frames(self) -> "set[str]":
        return {row[0] for row in self.frame_rows()}

    def journal_receipts(self) -> "list[tuple[str, str, int]]":
        """``(receipt_id, segment, offset)`` of every journaled receipt line."""
        out = []
        journal = Path(self.core.JOURNAL_DIR)
        for seg in sorted(journal.glob("observations-*.jsonl")):
            offset = 0
            for raw in seg.read_bytes().split(b"\n"):
                if b"antigravity_quota_receipt" in raw:
                    rid = json.loads(raw)["payload"]["receipt_id"]
                    out.append((rid, seg.name, offset))
                offset += len(raw) + 1
        return out

    def assert_settled(self, receipt_ids) -> None:
        """Nothing owed: the spool and ``appended/`` are empty, every receipt
        is folded, and settlement covers the newest append."""
        receipt_ids = set(receipt_ids)
        assert receipt_ids, "positive population"
        assert self.spool() == [] and self.appended() == [], (self.spool(), self.appended())
        assert receipt_ids <= self.frames(), (receipt_ids, self.frames())
        state = self.state()
        appended = self.P.coordinate(state.get("appended_through"))
        settled = self.P.coordinate(state.get("settled_through"))
        assert appended is not None and settled is not None and settled >= appended, state
        assert not self.P.owed_work(self.data, time.time()), state

    def plant(self, *, fractions, registration=AGQ_REG, tamper=False, config=None,
              captured=None, edit=None) -> str:
        """A receipt published into ``spool/`` as the receiver would; with
        ``config``, its gates and Antigravity rule part as the receiver reads
        them."""
        Q, P, A = _agq_mods()
        now = captured or dt.datetime.now(AGQ_UTC).replace(microsecond=0)
        frame = Q.normalize_frame(_agq_payload(now=now, fractions=fractions, edit=edit),
                                  now)
        receipt = Q.build_receipt(
            frame, registration_id=registration, profile_key=Q.profile_key(self.cli_root),
            account_key=A.account_key("antigravity", frame.email),
            alert_gates=Q.alert_gates(config) if config is not None else "off",
            alert_rules=Q.extract_alert_rules(config) if config is not None else None,
            captured_at=now, nonce=os.urandom(16).hex())
        if tamper:
            receipt["buckets"]["gemini-5h"]["used_percent"] = 77.0
        P.ensure_state_dir(self.data)
        name = P.spool_name(receipt["captured_at"], receipt["receipt_id"])
        (self.state_dir / "spool" / name).write_bytes(Q.canonical_bytes(receipt))
        return receipt["receipt_id"]


def _agw_payload(n: int) -> bytes:
    """A distinct frame per ``n``, so compare-and-publish always publishes."""
    return _agq_payload(fractions={"gemini-5h": round(0.9 - n * 0.01, 2)})


def _agw_case_failed_spawn_then_later_callback(world, monkeypatch):
    """Detects a dead successor whose token outlives it and suppresses the
    next callback's wake, leaving the first receipt stranded (spec §6.4)."""
    world.hold("before_lease")
    world.receive(_agw_payload(6))
    dead = world.held("before_lease")
    world.kill(dead)
    assert len(world.spool()) == 1
    assert not world.P.lock_held(world.state_dir / "spawn.lock")
    world.receive(_agw_payload(7))
    world.quiesce()
    rids = world.frames()
    assert len(rids) == 2
    world.assert_settled(rids)


def _agw_case_same_segment_batches_settle_first_receipt_of_second(world, monkeypatch):
    """Detects a settlement window that drops the first receipt of a second
    same-segment batch, whose start coordinate equals the first batch's
    ``settled_through`` (half-open ``[settled, applied)``, spec §6.4 step 3)."""
    mod = world.module()
    calls = []
    real = mod.settle_quota

    def recording(conn, data_dir, candidates, *, now):
        calls.append([record.receipt_id for record in candidates])
        return real(conn, data_dir, candidates, now=now)

    monkeypatch.setattr(mod, "settle_quota", recording)
    # Bundle 5: the second batch's first receipt is the only crossing, so a
    # settlement that drops it also loses the alert.
    out = _agw_alert_config(world)
    config = json.loads((world.data / "config.json").read_text(encoding="utf-8"))
    t0 = dt.datetime.now(AGQ_UTC).replace(microsecond=0)
    quiet = {"gemini-weekly": 0.9, "3p-5h": 0.9, "3p-weekly": 0.9}
    first = world.plant(fractions={**quiet, "gemini-5h": 0.5}, config=config, captured=t0)
    lease = world.flock(world.state_dir / "quota.lease")
    mod.quota_leg(world.data, deadline_mono=time.monotonic() + 30, settle=True)
    settled = world.P.coordinate(world.state()["settled_through"])
    second = world.plant(fractions={**quiet, "gemini-5h": 0.08}, config=config,
                         captured=t0 + dt.timedelta(seconds=1))
    third = world.plant(fractions={**quiet, "gemini-5h": 0.4}, config=config,
                        captured=t0 + dt.timedelta(seconds=2))
    mod.quota_leg(world.data, deadline_mono=time.monotonic() + 30, settle=True)
    world.unflock(lease)
    rows = {rid: (seg, off) for rid, seg, off in world.frame_rows()}
    order = sorted((second, third), key=rows.get)
    assert order[0] == second, "the crossing is the second batch's first receipt"
    assert rows[order[0]][0] == rows[first][0], "one segment"
    assert rows[order[0]] == settled, "the second batch starts at settled_through"
    assert calls == [[first], order], calls
    world.assert_settled({first, second, third})
    assert [(t[0], t[2], t[3]) for t in _agw_terminals(world)] == [
        ("gemini-5h", 90, "alerted")]
    notified = _agw_notified(out, expect=1)
    assert [n[0] for n in notified] == ["Antigravity Gemini 5h quota 90%"], notified


# ── bundle 5: settlement and budget interleavings (§6.12, §6.4 budget leg) ──

_AGW_NOTIFY_CAPTURE = r"""
import json, sys
with open(sys.argv[1], "a", encoding="utf-8") as handle:
    handle.write(json.dumps(sys.argv[2:]) + "\n")
"""


def _agw_alert_config(world, **extra) -> Path:
    """Alerts on with a command notifier that records its arguments (the real
    notifier path, run by the worker process); returns the record file."""
    out = world.base / "notified.jsonl"
    capture = world.base / "notify_capture.py"
    capture.write_text(_AGW_NOTIFY_CAPTURE, encoding="utf-8")
    cfg = {"alerts": {"enabled": True, "notifier": "command",
                      "command_template": [sys.executable, str(capture), str(out),
                                           "{title}", "{body}", "{axis}", "{threshold}"],
                      "quota": {"enabled": True}}}
    for key, value in extra.items():
        cfg[key] = value
    (world.data / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
    return out


def _agw_notified(out: Path, timeout: float = 10.0, expect: int = 0) -> "list[list[str]]":
    """The recorded notifier argument lists, waiting for ``expect`` of them."""
    deadline = time.monotonic() + timeout
    while True:
        rows = ([json.loads(line) for line in out.read_text(encoding="utf-8").splitlines()
                 if line.strip()] if out.exists() else [])
        if len(rows) >= expect or time.monotonic() >= deadline:
            return rows
        time.sleep(0.05)


def _agw_crossing(used: float, **others) -> bytes:
    """A frame whose Gemini 5h bucket reads ``used`` percent and whose other
    buckets stay far below every threshold."""
    fractions = {"gemini-weekly": 0.9, "3p-5h": 0.9, "3p-weekly": 0.9}
    fractions.update(others)
    fractions["gemini-5h"] = round(1.0 - used / 100.0, 6)
    return _agq_payload(fractions=fractions)


def _agw_terminals(world) -> "list[tuple]":
    db = Path(world.core.DB_PATH)
    conn = sqlite3.connect("file:%s?mode=ro" % db, uri=True)
    try:
        return [tuple(r) for r in conn.execute(
            "SELECT observed_slot, resets_at_utc, threshold, disposition "
            "FROM quota_threshold_events WHERE source = 'antigravity' "
            "ORDER BY observed_slot, resets_at_utc, threshold")]
    finally:
        conn.close()


def _agw_journal_events(world, kind: str) -> "list[dict]":
    out = []
    for seg in sorted(Path(world.core.JOURNAL_DIR).glob("*.jsonl")):
        for raw in seg.read_bytes().split(b"\n"):
            if kind.encode() in raw and b"antigravity" in raw:
                record = json.loads(raw)
                if (record.get("payload") or {}).get("kind") == kind:
                    out.append(record)
    return out


def _agw_case_crash_after_claim_append_before_pending_decision(world, monkeypatch):
    """Detects a duplicate claim or a dispatch after a worker crashes between
    its claim append and its ``pending_decision`` record: the next life's
    pinned fold reads the claim, so nothing is claimed or delivered again
    (spec §6.12 step 3, R-8)."""
    out = _agw_alert_config(world)
    world.receive(_agw_crossing(50.0))             # arms the identities
    world.quiesce()
    world.hold("after_claim_append")
    world.receive(_agw_crossing(92.0))
    world.kill(world.held("after_claim_append"))
    assert "pending_decision" not in world.state()
    assert world.request() == "spawned"
    world.quiesce()
    assert [(t[0], t[2], t[3]) for t in _agw_terminals(world)] == [
        ("gemini-5h", 90, "alerted")]
    assert len(_agw_journal_events(world, "quota_threshold_event")) == 1
    assert _agw_notified(out, timeout=1.0) == [], "a crash loses only its notification"
    world.assert_settled(world.frames())
    assert "pending_decision" not in world.state()


def _agw_case_receiver_killed_right_after_rename(world, monkeypatch):
    """Detects a receipt stranded by a receiver that dies between its rename
    into ``spool/`` and its second wake: its pre-wake already left a worker
    owning or awaiting the lease, and that worker's exit scan waits for the
    dead receiver's ``publish.lock`` and then finds the receipt (spec §6.1,
    §6.4 exit)."""
    import fcntl
    world.P.ensure_state_dir(world.data)
    publish = os.open(str(world.state_dir / "publish.lock"), os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(publish, fcntl.LOCK_SH)                   # step 1
    assert world.request() == "spawned"                   # step 2: the pre-wake
    rid = world.plant(fractions={"gemini-5h": 0.55})      # step 4: the rename
    os.close(publish)                                     # killed: no second wake
    world.quiesce()
    world.assert_settled({rid})
    assert len(world.worker_pids()) == 1
    assert set(world.exits().values()) == {"clean"}


def _agw_case_actual_dispatch_then_a_bridge(world, monkeypatch):
    """Detects a replacement claim after a late bridge: a 90 % crossing is
    dispatched in the one cycle anchored at R; a reading reset at R+900 s
    makes two ambiguous components (nothing claims), and a bridge at R+450 s
    merges them back into one credible cycle still anchored at R, whose
    terminal already stands, so nothing is dispatched again and the printed
    ``--reset-at`` still selects that cycle (spec §6.7, §6.12; §8 F17
    cycles). Amendment A1: a late receipt captured before the first sighting
    re-anchors the merged cycle, and a later 94 % reading must not claim 90
    again under the new anchor (the terminal check spans every member
    reset, the former anchor included); a 97 % reading captured just past
    ``now + 60 s`` is not evidence and claims nothing."""
    import re
    import _cctally_antigravity_quota as AQ
    import _lib_antigravity_quota as Q
    mod = world.module()
    out = _agw_alert_config(world)
    config = json.loads((world.data / "config.json").read_text(encoding="utf-8"))
    t0 = dt.datetime.now(AGQ_UTC).replace(microsecond=0)
    anchor = t0 + AGQ_OFFSETS["gemini-5h"]
    quiet = {"gemini-weekly": 0.9, "3p-5h": 0.9, "3p-weekly": 0.9}

    def reset_at(when):
        def edit(base):
            base["quota"]["gemini-5h"]["reset_time"] = _agq_iso(when)
        return edit

    def step(seconds, fraction, reset):
        world.plant(fractions={**quiet, "gemini-5h": fraction}, config=config,
                    captured=t0 + dt.timedelta(seconds=seconds), edit=reset_at(reset))
        assert mod.quota_leg(world.data, deadline_mono=time.monotonic() + 30,
                             settle=True) is not None

    world.P.ensure_state_dir(world.data)
    lease = world.flock(world.state_dir / "quota.lease")
    try:
        step(0, 0.5, anchor)
        step(1, 0.08, anchor)                                  # 92 %: dispatched
        assert len(_agw_notified(out, expect=1)) == 1
        step(2, 0.07, anchor + dt.timedelta(seconds=900))      # ambiguous
        step(3, 0.06, anchor + dt.timedelta(seconds=450))      # the bridge, 94 %
        step(-5, 0.5, anchor - dt.timedelta(seconds=300))     # re-anchors, 50 %
        step(4, 0.06, anchor)                                  # 94 % again
        future = dt.datetime.now(AGQ_UTC) + dt.timedelta(seconds=65)
        world.plant(fractions={**quiet, "gemini-5h": 0.03}, config=config,
                    captured=future,
                    edit=reset_at(anchor + dt.timedelta(seconds=1500)))
        assert mod.quota_leg(world.data, deadline_mono=time.monotonic() + 30,
                             settle=True) is not None
    finally:
        world.unflock(lease)
    terminals = _agw_terminals(world)
    assert [(t[0], t[2], t[3]) for t in terminals] == [("gemini-5h", 90, "alerted")]
    notified = _agw_notified(out, timeout=0.5)
    assert [n[0] for n in notified] == ["Antigravity Gemini 5h quota 90%"], notified
    link = re.search(r"--reset-at (\S+?)`", notified[0][1])
    assert link, notified[0][1]
    conn = sqlite3.connect(str(world.core.DB_PATH))
    try:
        (identity,) = {(r[0], r[1], "gemini-5h") for r in conn.execute(
            "SELECT profile_key, account_key FROM antigravity_quota_frames")}
        cut = t0 + dt.timedelta(seconds=10)
        cycles = AQ.antigravity_cycles(conn, identity, cut)
        printed = Q.parse_utc(link.group(1))
        assert printed == anchor, "the link names the former anchor"
        resolved = AQ.select_reset_cycle(conn, identity, cut, printed)
    finally:
        conn.close()
    (merged,) = [c for c in cycles if c.credible]
    assert merged.anchor == anchor - dt.timedelta(seconds=300)
    assert len(merged.members) == 4 and anchor in merged.members
    selected = AQ.resolve_reset_selector(cycles, printed)
    assert selected is merged
    assert resolved == merged


_AGW_CASES = {
    fn.__name__[len("_agw_case_"):]: fn for fn in (
        _agw_case_failed_spawn_then_later_callback,
        _agw_case_same_segment_batches_settle_first_receipt_of_second,
        _agw_case_crash_after_claim_append_before_pending_decision,
        _agw_case_receiver_killed_right_after_rename,
        _agw_case_actual_dispatch_then_a_bridge,
    )
}


@pytest.mark.parametrize("case", sorted(_AGW_CASES))
def test_antigravity_worker_handoff_never_strands(case, tmp_path, monkeypatch):
    """#1145 S2 §8 F17 hand-off (T4): the detached worker and the CLI drain,
    driven through the real receiver and worker processes with deterministic
    barriers. In every case no further invocation follows the final callback,
    and no worker survives the case. Each case's docstring names the failure
    it detects; bundle 5 adds the settlement and budget interleavings."""
    world = _AgwWorld(tmp_path, monkeypatch)
    try:
        _AGW_CASES[case](world, monkeypatch)
    finally:
        survivors = world.close()
    assert survivors == [], survivors


# ── #1145 S2 T6: the read model (§6.7) ─────────────────────────────────────

AGC_T0 = dt.datetime(2026, 12, 12, 10, 0, tzinfo=AGQ_UTC)
AGC_R = dt.datetime(2026, 12, 12, 12, 0, tzinfo=AGQ_UTC)


def agc_obs(*, captured, resets, used, email="alpha@example.invalid",
            plan="Pro", nonce=1, profile_root=AGF_PROFILE_ROOT, extra=None,
            alert_gates="off", alert_rules=None):
    """One receipt whose buckets carry explicit raw resets (``resets`` maps a
    bucket to its reset instant, ``used`` to its used percent); a bucket
    named in neither is absent, ``extra`` adds raw bucket bodies."""
    import _lib_accounts as A
    import _lib_antigravity_quota as Q
    import _lib_journal as J
    quota = {}
    for bucket, reset in resets.items():
        quota[bucket] = {
            "remaining_fraction": round(1.0 - used[bucket] / 100.0, 6),
            "reset_time": reset.strftime("%Y-%m-%dT%H:%M:%SZ")}
    quota.update(extra or {})
    payload = {"plan_tier": plan, "version": "1.20.3", "quota": quota}
    if email is not None:
        payload["email"] = email
    frame = Q.normalize_frame(json.dumps(payload).encode("utf-8"), captured)
    account = (A.account_key("antigravity", frame.email)
               if frame.email else Q.UNATTRIBUTED)
    receipt = Q.build_receipt(
        frame, registration_id="reg-b4", profile_key=Q.profile_key(profile_root),
        account_key=account, alert_gates=alert_gates, alert_rules=alert_rules,
        captured_at=captured, nonce="%032x" % nonce)
    return J.make_obs(at=receipt["captured_at"], src="antigravity-statusline",
                      provider="antigravity", account=account,
                      payload={"kind": "antigravity_quota_receipt", **receipt})


def antigravity_population_records(*, at: dt.datetime = AGC_T0) -> list:
    """An Antigravity population as journal records (§8 #973/#1074 row): two
    receipts of two real accounts, an arming and an alerted terminal event
    per account, and a vendor-wide budget latch. Built from the real kernels,
    so each record is one the worker could have appended."""
    import _lib_antigravity_quota as Q
    import _lib_journal as jl
    root = "/home/agc/population/.gemini/antigravity-cli"
    profile = Q.profile_key(root)
    stamp = at.strftime("%Y-%m-%dT%H:%M:%S.000Z")
    reset = (at + dt.timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    records = []
    for n, email in enumerate(("pop-a@example.invalid", "pop-b@example.invalid")):
        obs = agc_obs(captured=at + dt.timedelta(seconds=n),
                      resets={b: at + dt.timedelta(hours=2 if b.endswith("5h") else 72)
                              for b in Q.BUCKET_IDS},
                      used={b: 91.0 for b in Q.BUCKET_IDS}, email=email,
                      nonce=900 + n, profile_root=root)
        records.append(obs)
        account = obs["payload"]["account_key"]
        common = {"source": "antigravity", "source_root_key": profile,
                  "logical_limit_key": "gemini", "observed_slot": "gemini-5h",
                  "window_minutes": 300, "account_key": account,
                  "provider": "antigravity", "journal_identity_version": 2}
        records.append(jl.make_evt(
            kind="quota_alert_arming", id="ag-pop-arm-%d" % n, at=stamp,
            payload={**common, "rule_fingerprint": "fp-pop",
                     "activated_at_utc": stamp}))
        records.append(jl.make_evt(
            kind="quota_threshold_event", id="ag-pop-qte-%d" % n, at=stamp,
            payload={**common, "resets_at_utc": reset, "threshold": 90,
                     "qualifying_kind": "actual", "qualifying_percent": 91.0,
                     "projected_percent": None, "severity": "warn",
                     "created_at_utc": stamp, "disposition": "alerted",
                     "alerted_at": stamp, "suppressed_at": None}))
    period = at.strftime("%Y-%m-01T00:00:00+00:00")
    records.append(jl.make_evt(
        kind="budget", id=jl.evt_id("bm", "*", "antigravity", period,
                                    "calendar-month", 90), at=stamp,
        payload={"vendor": "antigravity", "period_start_at": period,
                 "period": "calendar-month", "threshold": 90, "budget_usd": 50.0,
                 "spent_usd": 46.0, "consumption_pct": 92.0,
                 "crossed_at_utc": stamp, "alerted_at": stamp, "account_key": "*"}))
    return records


def plant_antigravity_population(conn=None) -> int:
    """Plant :func:`antigravity_population_records`. With ``conn`` (a stats
    connection a test seeds directly) they are folded through the real fold
    and appliers without touching the journal; otherwise they are appended to
    the journal and ingested. Returns the number of records planted."""
    import _cctally_journal as jr
    records = antigravity_population_records()
    if conn is None:
        for record in records:
            jr.append_record(record)
        for _ in range(5):
            if jr.run_stats_ingest(mode="authoritative").consumed == 0:
                break
        import _cctally_core as core
        stats = sqlite3.connect("file:%s?mode=ro" % core.DB_PATH, uri=True)
        try:
            assert stats.execute(  # positive precondition: really folded
                "SELECT COUNT(*) FROM antigravity_quota_frames").fetchone()[0] == 2
        finally:
            stats.close()
        return len(records)
    for offset, record in enumerate(records):
        if record.get("t") == "obs":
            assert jr.fold_antigravity_receipt(
                conn, record, AGF_SEGMENT, 10_000 + offset * 1000) == "inserted"
        else:
            jr._apply_evt(conn, record)
    conn.commit()
    return len(records)


class _AgcStore:
    """A fresh stats index receiving receipts through the real fold."""

    def __init__(self, tmp_path, monkeypatch):
        from conftest import load_script, redirect_paths
        monkeypatch.setenv("CCTALLY_TEST_NO_ACCOUNT_BOUND_CUTOVER", "1")
        self.ns = load_script()
        redirect_paths(self.ns, monkeypatch, tmp_path)
        import _cctally_journal as jr
        self.jr = jr
        self.conn = self.ns["open_db"]()
        self.offset = 0
        self.nonce = 0

    def add(self, profile, captured, bucket_resets, *, email="alpha@example.invalid",
            plan="Pro", extra=None):
        """``bucket_resets`` maps a bucket to ``(reset, used)``."""
        self.nonce += 1
        obs = agc_obs(captured=captured,
                      resets={b: r for b, (r, _u) in bucket_resets.items()},
                      used={b: u for b, (_r, u) in bucket_resets.items()},
                      email=email, plan=plan, nonce=self.nonce,
                      profile_root=profile, extra=extra)
        assert self.jr.fold_antigravity_receipt(
            self.conn, obs, AGF_SEGMENT, self.offset) == "inserted"
        self.offset += 1000
        self.conn.commit()
        return obs["payload"]

    def evaluate(self):
        """Look for resets in everything folded, as one cycle would."""
        import _cctally_antigravity_resets as AR
        self.conn.execute("BEGIN IMMEDIATE")
        AR.evaluate_all(self.jr.IngestContext(conn=self.conn, batch=[]))
        self.conn.commit()

    def close(self):
        self.conn.close()


def _agc_profile(n):
    import _lib_antigravity_quota as Q
    root = f"/home/agc/p{n}/.gemini/antigravity-cli"
    return root, Q.profile_key(root)


# ── #1253, #1260: resets, and what the readings between them mean ─────────

def agr_readings(rows, reset=10080):
    """Readings of one window from ``(minute, used[, reset minute])``."""
    from types import SimpleNamespace

    def at(minute):
        return AGC_T0 + dt.timedelta(minutes=minute)
    return tuple(SimpleNamespace(
        receipt_id=f"r{n:02d}", captured_at=at(row[0]), used_percent=row[1],
        raw_reset=at(row[2] if len(row) > 2 else reset))
        for n, row in enumerate(rows))


def agr_minute(when):
    return None if when is None else (when - AGC_T0) // dt.timedelta(minutes=1)


def agr_reset(found, *, ident=None, **changes):
    """The stored form of a detector's result."""
    import _lib_antigravity_resets as R
    confirming = found.confirming
    return dataclasses.replace(R.Reset(
        id=ident or "aqr:" + found.first.receipt_id, kind=found.kind,
        effective_at=found.first.captured_at, resets_at=found.first.raw_reset,
        previous_resets_at=found.previous_reset,
        prior_receipt_id=found.prior.receipt_id, prior_at=found.prior.captured_at,
        prior_percent=found.prior.used_percent, high_percent=found.high_percent,
        first_receipt_id=found.first.receipt_id, first_percent=found.first.used_percent,
        confirming_receipt_id=confirming.receipt_id, confirmed_at=confirming.captured_at,
        found=("s", 0)), **changes)


def agr_in_place(window_minutes: int, readings, resets, removed):
    """The next reset inside one window, over its readings so far."""
    import _lib_antigravity_resets as R
    resets = tuple(resets)
    start = 0
    if resets:
        boundary = R._boundary(resets[-1])
        start = next((i for i, r in enumerate(readings) if R._key(r) >= boundary),
                     len(readings))
    detector = R.InPlaceDetector(window_minutes, readings[:start], resets, removed)
    for reading in readings[start:]:
        found = detector.feed(reading)
        if found is not None:
            return found
    return None


def agr_moved(earlier, later, window_minutes: int, *, resets=(), opened_by=None):
    """The move from the window of ``earlier`` to that of ``later``, over
    their readings so far."""
    import _lib_antigravity_resets as R
    if not earlier or not later or not R.too_near(
            earlier[0].raw_reset, later[0].raw_reset, window_minutes):
        return None
    first = later[0]
    before = [r for r in earlier if R._key(r) < R._key(first)]
    detector = R.MovedDetector(before, first, resets, opened_by)
    if not detector.possible:
        return None
    rest = ((R._key(r), False, r) for r in earlier[len(before):])
    for _k, is_later, reading in heapq.merge(
            rest, ((R._key(r), True, r) for r in later[1:]), key=lambda row: row[0]):
        found = detector.feed(reading, is_later)
        if found is not None:
            return found
    return None


def agr_detected(minutes, readings, removed=()):
    """Every reset the readings of one window prove, in order."""
    import _lib_antigravity_resets as R
    resets = []
    while True:
        found = agr_in_place(minutes, readings, resets, removed)
        if found is None:
            return resets
        resets.append(agr_reset(found))


def agr_reset_row(reset):
    return (reset.kind, agr_minute(reset.effective_at), reset.prior_percent,
            reset.high_percent, reset.first_percent, agr_minute(reset.confirmed_at))


#: Name, readings ``(minute, used[, reset minute])``, resets ``(kind,
#: effective, prior, high, first, confirmed)``, crossings ``(percent,
#: segment, minute)`` and the current value ``(minute, used)``. A name that
#: starts with "5-hour" is a 5-hour window.
_AGC_HIGH_35 = [(0, 3.5), (5, 3.0), (10, 0.0), (20, 0.1), (30, 0.2)]
_AGC_HIGH_35_RESET = ("zero", 10, 3.0, 3.5, 0.0, 30)
_AGC_HIGH_35_CROSSED = [(1, 0, 0), (2, 0, 0), (3, 0, 0)]
_AGC_HIGH_24 = [(0, 2.4), (5, 2.3), (10, 0.0), (20, 0.02), (30, 0.04)]
_AGC_HIGH_24_RESET = ("zero", 10, 2.3, 2.4, 0.0, 30)
_AGC_HIGH_15 = [(0, 1.5), (5, 1.4), (10, 0.0), (20, 0.1), (30, 0.2)]
_AGC_HIGH_15_RESET = ("zero", 10, 1.4, 1.5, 0.0, 30)


def _agr_climb(low, high, segment, minute):
    return [(percent, segment, minute) for percent in range(low, high + 1)]


_AGC_PROGRESS_CASES = [
    ("the incident as stored",
     [(0, 1.062), (37, .8287), (65, .0002), (70, .0016), (600, .3452), (610, .0145),
      (900, .8451), (1400, 1.1147)],
     [("zero", 65, .8287, 1.062, .0002, 600)], [(1, 0, 0), (1, 1, 1400)], (1400, 1.1147)),
    ("the incident with its full readings",
     [(0, 1.062), (37, .8287), (58, 0.0), (65, .0002), (66, 0.0), (70, .0016), (75, 0.0),
      (600, .3452), (610, .0145), (900, .8451), (1400, 1.1147)],
     [("zero", 58, .8287, 1.062, 0.0, 75)], [(1, 0, 0), (1, 1, 1400)], (1400, 1.1147)),
    ("single lagging readings",
     [(0, 1.055), (1, .101), (2, 1.055), (3, .196), (4, .2), (5, 1.082)],
     [], [(1, 0, 0)], (5, 1.082)),
    ("a lagging view for 55 minutes",
     [(0, 1.521)] + [(5 * k, 1.141) for k in range(1, 12)] + [(60, 1.53)],
     [], [(1, 0, 0)], (60, 1.53)),
    ("a fall that recovers",
     [(0, 1.6), (1, .7), (2, .1), (12, .2), (13, .7), (18, .3)],
     [], [(1, 0, 0)], (18, .3)),
    ("5-hour meter's usual first step beside an empty view",
     [(0, 1.0003), (1, 0.0), (8, .05), (17, .12), (60, 1.01)], [], [(1, 0, 0)], (60, 1.01)),
    ("two low readings", [(0, 1.5), (5, 1.4), (10, 0.0), (40, 0.1)],
     [], [(1, 0, 0)], (40, .1)),
    ("low readings within 14 minutes",
     [(0, 1.5), (5, 1.4), (10, 0.0), (17, 0.1), (24, 0.1)], [], [(1, 0, 0)], (24, .1)),
    ("low readings at one capture time",
     [(0, 1.5), (5, 1.4), (10, 0.0), (10, 0.1), (30, 0.1)], [], [(1, 0, 0)], (30, .1)),
    ("low readings past their own reset",
     [(0, 1.2, 30), (5, 1.15, 30), (10, .1, 30), (20, .1, 30), (30, .1, 30), (31, 2.2, 35)],
     [], [(1, 0, 0), (2, 0, 31)], (31, 2.2)),
    ("one stale replay after a reset",
     _AGC_HIGH_35 + [(40, 1.10), (50, 1.12), (60, .80), (61, 3.5), (62, .09), (70, .95),
                     (78, .96)],
     [_AGC_HIGH_35_RESET], _AGC_HIGH_35_CROSSED + [(1, 1, 40)], (78, .96)),
    ("a reading above the old high keeps the earlier opening",
     _AGC_HIGH_24 + [(40, 1.2), (50, 3.1)],
     [_AGC_HIGH_24_RESET],
     [(1, 0, 0), (2, 0, 0), (1, 1, 40), (2, 1, 50), (3, 1, 50)], (50, 3.1)),
    ("a dropped opening crosses at a new reading",
     _AGC_HIGH_35 + [(40, 2.9), (50, 1.1), (60, 2.1), (70, 2.2)],
     [_AGC_HIGH_35_RESET], _AGC_HIGH_35_CROSSED + [(1, 1, 50), (2, 1, 60)], (70, 2.2)),
    ("one value repeated for 20 minutes",
     _AGC_HIGH_15 + [(40, 1.2), (50, 1.2), (60, 1.2)],
     [_AGC_HIGH_15_RESET], [(1, 0, 0), (1, 1, 40)], (60, 1.2)),
    ("one value repeated for 10 minutes",
     _AGC_HIGH_15 + [(40, 1.2), (45, 1.2), (50, 1.2)],
     [_AGC_HIGH_15_RESET], [(1, 0, 0)], (30, .2)),
    ("a percent accepted while the next one opens",
     _AGC_HIGH_24 + [(40, 1.98), (50, 2.02), (60, 0.0), (70, .01), (80, .02), (90, 2.5)],
     [_AGC_HIGH_24_RESET],
     [(1, 0, 0), (2, 0, 0), (1, 1, 40), (2, 1, 90)], (90, 2.5)),
    ("several readings at one capture time",
     _AGC_HIGH_35 + [(40, 2.40), (40, 1.10), (40, 2.20), (41, 2.40), (42, .5),
                     (43, 1.3), (44, 1.4)],
     [_AGC_HIGH_35_RESET], _AGC_HIGH_35_CROSSED + [(1, 1, 43)], (44, 1.4)),
    ("a high reading at its own reset",
     [(60, 1.2, 60), (61, .1, 70), (69, .1, 80), (76, .1, 80)], [], [(1, 0, 60)], (76, .1)),
    ("two falls 40 minutes apart",
     _AGC_HIGH_35 + [(40, 4.0), (50, 0.0), (60, 0.0), (70, 0.0), (80, 4.5)],
     [_AGC_HIGH_35_RESET], _AGC_HIGH_35_CROSSED + _agr_climb(1, 4, 1, 40), (80, 4.5)),
    ("two resets",
     _AGC_HIGH_35 + [(135, 4.0), (140, 3.8), (150, 0.0), (160, 0.0), (170, 0.0), (180, 4.5)],
     [_AGC_HIGH_35_RESET, ("zero", 150, 3.8, 4.0, 0.0, 170)],
     _AGC_HIGH_35_CROSSED + _agr_climb(1, 4, 1, 135) + _agr_climb(1, 4, 2, 180), (180, 4.5)),
    ("no second level before the fall",
     [_AGC_HIGH_35[0], *_AGC_HIGH_35[2:]], [], _AGC_HIGH_35_CROSSED, (30, .2)),
    ("a fall of 1.05 points", [(0, 1.50), (5, 1.45), (10, .45), (20, .46), (30, .47)],
     [("zero", 10, 1.45, 1.50, .45, 30)], [(1, 0, 0)], (30, .47)),
    ("a fall of 1.04 points", [(0, 1.50), (5, 1.45), (10, .46), (20, .47), (30, .48)],
     [], [(1, 0, 0)], (30, .48)),
    ("a weekly fall of 25 points", [(0, 60), (5, 59), (10, 34.0), (20, 34.1), (30, 34.2)],
     [("partial", 10, 59, 60, 34.0, 30)], _agr_climb(1, 60, 0, 0), (30, 34.2)),
    ("a weekly fall of 24.9 points", [(0, 60), (5, 59), (10, 34.1), (20, 34.2), (30, 34.3)],
     [], _agr_climb(1, 60, 0, 0), (30, 34.3)),
    ("5-hour fall of 5 points", [(0, 20), (5, 19), (10, 14.0), (20, 14.1), (30, 14.2)],
     [("partial", 10, 19, 20, 14.0, 30)], _agr_climb(1, 20, 0, 0), (30, 14.2)),
    ("5-hour fall of 4.9 points", [(0, 20), (5, 19), (10, 14.1), (20, 14.2), (30, 14.3)],
     [], _agr_climb(1, 20, 0, 0), (30, 14.3)),
    ("a climb to halfway", [(0, 60), (5, 59), (10, 20), (15, 39.5), (25, 39.4)],
     [("partial", 10, 59, 60, 20, 25)],
     _agr_climb(1, 60, 0, 0) + _agr_climb(21, 39, 1, 15), None),
    ("a climb past halfway",
     [(0, 60), (5, 59), (10, 20), (15, 40), (20, 20.5), (30, 20.6), (40, 20.7)],
     [], _agr_climb(1, 60, 0, 0), (40, 20.7)),
    ("three captures over 15 minutes",
     [(0, 3.5), (5, 3.0), (10, 0.0), (17, .1), (25, .2)],
     [("zero", 10, 3.0, 3.5, 0.0, 25)], _AGC_HIGH_35_CROSSED, (25, .2)),
    ("new use after a reset", _AGC_HIGH_35 + [(40, 8.0), (50, 8.1), (60, 8.2)],
     [_AGC_HIGH_35_RESET], _AGC_HIGH_35_CROSSED + _agr_climb(1, 8, 1, 60), (60, 8.2)),
    ("an old value after a reset", _AGC_HIGH_35 + [(40, 3.4), (50, .3), (60, .4)],
     [_AGC_HIGH_35_RESET], _AGC_HIGH_35_CROSSED, (60, .4)),
    ("a later value supports the one before it",
     [(0, 90), (1, 89), (2, 20), (9, 20), (17, 20), (18, 21), (19, 22), (20, 23)],
     [("partial", 2, 89, 90, 20, 17)],
     _agr_climb(1, 90, 0, 0) + [(21, 1, 18), (22, 1, 19)], (19, 22)),
    ("5-hour small return",
     [(0, 96), (5, 95), (10, 86), (20, 86.1), (30, 86.2), (40, 90), (50, 90.1)],
     [("partial", 10, 95, 96, 86, 30)],
     _agr_climb(1, 96, 0, 0) + _agr_climb(87, 90, 1, 40), (50, 90.1)),
    ("a second fall 80 minutes after the first",
     _AGC_HIGH_35 + [(60, 4.0), (70, 4.5), (80, 3.9), (90, 0), (100, .1), (110, .2)],
     [_AGC_HIGH_35_RESET], _AGC_HIGH_35_CROSSED + _agr_climb(1, 4, 1, 60), (110, .2)),
    ("a second fall 135 minutes after the first",
     _AGC_HIGH_35 + [(60, 4.0), (70, 4.5), (135, 4.6), (140, 4.5), (145, 0), (155, .1),
                     (165, .2)],
     [_AGC_HIGH_35_RESET, ("zero", 145, 4.5, 4.6, 0, 165)],
     _AGC_HIGH_35_CROSSED + _agr_climb(1, 4, 1, 60), (165, .2)),
]


@pytest.mark.parametrize("name, rows, resets, crossings, current", _AGC_PROGRESS_CASES,
                         ids=[case[0] for case in _AGC_PROGRESS_CASES])
def test_antigravity_resets_and_walk(name, rows, resets, crossings, current):
    """Detects a reset shown where the meter only lagged, one that is missed,
    a percent shown twice or at the wrong reading after a reset, an old value
    shown as the current percent, and an earlier view that a later reading
    changes (#1253, #1260)."""
    import _lib_antigravity_resets as R
    readings = agr_readings(rows)
    minutes = 300 if name.startswith("5-hour") else 10080

    def crossed(walk):
        return [(c.percent, c.segment, agr_minute(c.reading.captured_at))
                for c in walk.crossings]

    final = agr_detected(minutes, readings)
    last = R.walk(readings, final)
    assert [agr_reset_row(r) for r in final] == resets
    assert crossed(last) == crossings
    if current is not None:
        assert (agr_minute(last.current.captured_at), last.current.used_percent) == current
    assert (last.waiting is None) == (last.current is readings[-1])
    detector = R.InPlaceDetector(minutes, (), (), ())
    fed = None
    for count, reading in enumerate(readings, 1):
        prefix = readings[:count]
        known = agr_detected(minutes, prefix)
        assert known == final[:len(known)], count
        if fed is None:  # one reading at a time finds the first one at the same place
            fed = detector.feed(reading)
            assert (fed is not None) == bool(known), count
        walk = R.walk(prefix, known)
        captured = {r.receipt_id for r in prefix}
        assert [(c.percent, c.segment, c.support.receipt_id) for c in walk.crossings] == [
            (c.percent, c.segment, c.support.receipt_id) for c in last.crossings
            if c.support.receipt_id in captured and c.segment <= len(known)], count


def test_antigravity_current_value_after_a_reset():
    """Detects the value from before a reset shown as the current percent,
    and new use hidden for longer than it takes to tell it from one (#1260)."""
    import _lib_antigravity_resets as R

    def current(rows, upto):
        readings = agr_readings(rows)[:upto]
        walk = R.walk(readings, agr_detected(10080, readings))
        return walk.current.used_percent, (
            None if walk.waiting is None else walk.waiting.used_percent)

    new_use = _AGC_HIGH_35 + [(40, 8.0), (50, 8.1), (60, 8.2)]
    assert [current(new_use, n) for n in (6, 7, 8)] == [(.2, 8.0), (.2, 8.1), (8.2, None)]
    old_value = _AGC_HIGH_35 + [(40, 3.4), (50, .3)]
    assert [current(old_value, n) for n in (6, 7)] == [(.2, 3.4), (.3, None)]
    climb = [(0, 90), (1, 89), (2, 20), (9, 20), (17, 20), (18, 21), (19, 22), (20, 23)]
    assert [current(climb, n) for n in (6, 7, 8)] == [(20, 21), (21, 22), (22, 23)]


def test_antigravity_moved_and_removed_resets():
    """Detects a changed reset time taken for a reset without a fall, one
    missed while a late view still shows the old window, a removed reset
    that comes back under another reading, and a second reset that stays
    hidden after the first one is removed (#1260)."""
    import _lib_antigravity_resets as R
    earlier = agr_readings([(0, 50), (5, 48), (15, 50)])

    def later(first=0.0, start=10, reset=14400):
        rows = agr_readings([(start, first), (start + 10, first + .1),
                             (start + 20, first + .2), (start + 26, first + .3)], reset)
        for n, row in enumerate(rows):
            row.receipt_id = f"s{n:02d}"
        return rows

    moved = agr_moved(earlier, later(), 10080)
    assert (moved.previous_reset - AGC_T0, agr_reset_row(agr_reset(moved))) == (
        dt.timedelta(minutes=10080), ("moved", 10, 48, 50, 0.0, 36))
    assert agr_moved(earlier, later()[:3], 10080) is None
    assert agr_moved(earlier, later(47.5), 10080) is None    # too small a fall
    assert agr_moved(earlier, later(reset=9000), 10080) is None  # an earlier reset
    assert agr_moved(earlier, later(start=10080), 10080) is None  # after it
    assert agr_moved(earlier, later(reset=20160 - 10), 10080) is None  # a whole window
    # ownership: nothing of the old window counts from the move on
    move = agr_reset(moved)
    lo = earlier[0].raw_reset
    assert R.resets_of([move], lo, lo) == ((), None, move)
    assert R.walk(earlier, [], ended_by=move).current is earlier[1]
    after = later()
    assert R.resets_of([move], after[0].raw_reset, after[0].raw_reset) == ((), move, None)
    walk = R.walk(after, [], opened_by=move)
    assert (walk.segments[0].reset, walk.current) == (move, after[-1])
    # a bridge joins the two windows: the same move is a reset inside it
    joined = tuple(sorted((*earlier, *after), key=lambda r: (r.captured_at, r.receipt_id)))
    inside, opened, ended = R.resets_of([move], lo, after[0].raw_reset)
    assert (inside, opened, ended) == ((move,), None, None)
    walk = R.walk(joined, inside)
    assert [s.start_percent for s in walk.segments] == [0, 0]
    assert walk.current is after[-1]
    assert agr_in_place(10080, joined, inside, ()) is None

    # a removed reset covers its own fall, also with an earlier first reading
    rows = agr_readings(_AGC_HIGH_35)
    (reset,) = agr_detected(10080, rows)
    late = agr_readings([(8, .05)])[0]
    late.receipt_id = "late"
    with_late = tuple(sorted((*rows, late), key=lambda r: r.captured_at))
    removed = dataclasses.replace(reset, removed=True, revision=1)
    assert agr_detected(10080, rows, [removed]) == []
    assert agr_detected(10080, with_late, [removed]) == []
    # one added by hand covers 15 minutes after its first lower reading
    by_hand = dataclasses.replace(removed, confirmed_at=None, confirming_receipt_id=None,
                                  found=None, added=True)
    assert [by_hand.covers(AGC_T0 + dt.timedelta(minutes=n)) for n in (5, 6, 25, 26)] == [
        False, True, True, False]
    # and removing the first of two falls brings out the second
    two = agr_readings([*_AGC_HIGH_35, (60, 2.0), (80, 1.9), (100, 0.0), (110, .05),
                        (120, .1)])
    (first,) = agr_detected(10080, two)
    assert agr_minute(first.effective_at) == 10
    (second,) = agr_detected(10080, two, [dataclasses.replace(first, removed=True)])
    assert agr_reset_row(second) == ("zero", 100, 1.9, 2.0, 0.0, 120)

    # when a reset counts, by its newest correction
    confirmed, effective = first.confirmed_at, first.effective_at
    minute = dt.timedelta(minutes=1)
    assert (first.counts(confirmed), first.counts(confirmed - minute)) == (True, False)
    added = dataclasses.replace(first, added=True)
    assert (added.counts(effective), added.counts(effective - minute)) == (True, False)
    assert not dataclasses.replace(added, removed=True).counts(confirmed)


class _AgrStore:
    """A redirected cctally namespace whose journal holds receipts, fed by
    the real ingest."""

    def __init__(self, base: Path, monkeypatch, *, ns=None):
        monkeypatch.setenv("CCTALLY_TEST_NO_ACCOUNT_BOUND_CUTOVER", "1")
        self.ns = ns or load_script()
        redirect_paths(self.ns, monkeypatch, base)
        self.monkeypatch = monkeypatch
        import _cctally_antigravity_quota as AQ
        import _cctally_core as core
        import _cctally_journal as jr
        self.AQ, self.core, self.jr = AQ, core, jr

    def append(self, *records) -> None:
        for record in records:
            self.jr.append_record(record)

    def ingest(self):
        result = self.jr.run_stats_ingest(mode="authoritative")
        assert result.error is None and result.ran, result
        return result

    def ingest_until(self, position: int):
        """One cycle that the Codex cache leg stops before ``position``."""
        with self.monkeypatch.context() as patch:
            patch.setattr(self.jr, "QUOTA_APPLIER", lambda _records, **_kw: position)
            return self.ingest()

    def crash(self) -> None:
        """One cycle that journals what it found and dies before its commit."""
        def dies(*_args, **_kwargs):
            raise RuntimeError("crash before the cycle commit")
        with self.monkeypatch.context() as patch:
            patch.setattr(self.jr, "_write_cursor", dies)
            with pytest.raises(RuntimeError):
                self.jr.run_stats_ingest(mode="authoritative")

    def rebuild(self) -> None:
        self.jr.rebuild_stats_index(
            context=self.jr.RebuildContext(trigger="test-fixture"))

    def query(self, sql, params=()):
        with closing(self.ns["open_db"]()) as conn:
            return [tuple(r) for r in conn.execute(sql, params)]

    def marked(self) -> bool:
        return bool(self.query("SELECT 1 FROM antigravity_quota_reset_state"))

    def events(self, kind="antigravity_quota_reset") -> "list[dict]":
        found = []
        for seg in sorted(Path(self.core.JOURNAL_DIR).glob("*.jsonl")):
            for raw in seg.read_bytes().split(b"\n"):
                if kind.encode() in raw:
                    record = json.loads(raw)
                    if (record.get("payload") or {}).get("kind") == kind:
                        found.append(record)
        return found

    def resets(self) -> "list[tuple]":
        """Every reset with its corrections, its position as the receipt or
        correction that lies there, so stores whose journals hold the same
        records at other offsets are comparable."""
        found = self.query(
            "SELECT r.reset_id, r.bucket_id, r.reset_kind, r.effective_at_utc, "
            "r.resets_at_utc, r.previous_resets_at_utc, r.prior_receipt_id, "
            "r.prior_percent, r.high_percent, r.first_percent, r.confirming_receipt_id, "
            "COALESCE(f.receipt_id, c.reset_id || '#' || c.revision) "
            "FROM antigravity_quota_resets r "
            "LEFT JOIN antigravity_quota_frames f ON f.journal_segment = r.found_segment "
            "AND f.journal_offset = r.found_offset "
            "LEFT JOIN antigravity_quota_reset_corrections c "
            "ON c.journal_segment = r.found_segment AND c.journal_offset = r.found_offset "
            "ORDER BY r.bucket_id, r.effective_at_utc")
        return found + self.query(
            "SELECT reset_id, revision, action, at_utc FROM "
            "antigravity_quota_reset_corrections ORDER BY reset_id, revision")

    def terminals(self) -> "list[tuple]":
        return self.query(
            "SELECT observed_slot, resets_at_utc, segment_key, threshold, disposition, "
            "qualifying_percent FROM quota_threshold_events WHERE source = 'antigravity' "
            "ORDER BY observed_slot, resets_at_utc, segment_key, threshold")

    def identity(self, bucket: str) -> tuple:
        ((profile, account),) = self.query(
            "SELECT profile_key, account_key FROM antigravity_quota_pairs "
            "ORDER BY first_captured_at_utc LIMIT 1")
        return (profile, account, bucket)


def agr_at(minute) -> dt.datetime:
    return AGC_T0 + dt.timedelta(minutes=minute)


def agr_receipts(rows, *, bucket="gemini-weekly", reset=10080, **kwargs) -> "list[dict]":
    """One receipt per ``(minute, used[, reset minute])`` of one bucket."""
    return [agc_obs(captured=agr_at(row[0]), nonce=2000 + n,
                    resets={bucket: agr_at(row[2] if len(row) > 2 else reset)},
                    used={bucket: row[1]}, **kwargs)
            for n, row in enumerate(rows)]


#: The reference table of the #1260 plan: minute, then ``(used, reset
#: minute)`` of gemini-weekly, gemini-5h and 3p-weekly; 3p-5h is malformed.
AGR_REFERENCE = [
    (-600, (10.0, 680), (3.0, -400), (40.0, 1440)),
    (-300, (20.0, 680), (4.0, -100), (50.0, 1440)),
    (0, (30.0, 680), (6.0, 200), (48.0, 1440)),
    (10, (29.0, 680), (5.0, 200), (48.0, 1440)),
    (20, (3.8, 680), (0.0, 200), (0.0, 5760)),
    (28, (4.0, 680), (2.0, 200), (0.1, 5760)),
    (35, (5.4, 680), (0.2, 200), (0.2, 5760)),
    (70, (5.4, 680), (1.2, 200), (0.3, 5760)),
    (80, (5.8, 680), (2.3, 200), (1.1, 5760)),
]
AGR_REFERENCE_BUCKETS = ("gemini-weekly", "gemini-5h", "3p-weekly")
#: The minutes of its Gemini calls, all of one cost.
AGR_REFERENCE_CALLS = (-700, -300, 0, 10, 20, 28, 30, 75)


def agr_reference_records(*, profile_root=AGF_PROFILE_ROOT, second_account=False):
    records = []
    for n, (minute, *cells) in enumerate(AGR_REFERENCE):
        records.append(agc_obs(
            captured=agr_at(minute), nonce=1000 + n, profile_root=profile_root,
            resets={b: agr_at(reset) for b, (_used, reset) in
                    zip(AGR_REFERENCE_BUCKETS, cells)},
            used={b: used for b, (used, _reset) in zip(AGR_REFERENCE_BUCKETS, cells)},
            extra={"3p-5h": {"remaining_fraction": .9, "reset_time": "no time"}}))
    if second_account:
        records.append(agc_obs(
            captured=agr_at(75), nonce=1100, profile_root=profile_root,
            email="beta@example.invalid", resets={"gemini-weekly": agr_at(680)},
            used={"gemini-weekly": 2.0}))
    return records


def agr_reference_store(base: Path, monkeypatch, *, second_account=False,
                        accounting=True) -> _AgrStore:
    """The reference table in a real store: its receipts ingested and, with
    ``accounting``, its calls synced from a CLI store under ``home``. As of
    minute 80; ``HOME`` and ``CCTALLY_AS_OF`` are set for the commands."""
    import _lib_antigravity_paths as P
    home = base / "home"
    (home / ".gemini" / "antigravity-cli").mkdir(parents=True)
    world = make_world(base / "data", monkeypatch)
    store = _AgrStore(base / "data", monkeypatch, ns=world.ns)
    store.world, store.home = world, home
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CCTALLY_AS_OF", agr_at(80).strftime("%Y-%m-%dT%H:%M:%SZ"))
    if accounting:
        conversations = home / ".gemini" / "antigravity" / "conversations"
        conversations.mkdir(parents=True)
        make_store(conversations / f"{B.native_id(1260)}.db", [
            (n, gen_blob(primary=B.usage(
                f"resp-reference-{n}", tokens=(100_000, 20_000, None, 0, 5_000, 15_000)),
                model="gemini-4-hydrogen", stamp=ts(int(agr_at(minute).timestamp()))))
            for n, minute in enumerate(AGR_REFERENCE_CALLS, start=1)])
        world.sync(world.ingest.discover_antigravity_stores(
            home=home, env={"HOME": str(home)}))
    store.append(*agr_reference_records(profile_root=P.cli_root(home),
                                        second_account=second_account))
    store.ingest()
    return store


def _agr_stored(at) -> "str | None":
    import _lib_antigravity_quota as Q
    return None if at is None else Q.format_utc_ms(agr_at(at))


def test_antigravity_resets_are_found_once_in_every_order(tmp_path, monkeypatch):
    """Detects a reset that is lost, doubled or found elsewhere when receipts
    arrive one at a time or together, when the program dies between writing a
    reset and committing it, when a cycle stops early, or after stats.db is
    rebuilt: two readers would show different percents, or an alert would be
    sent twice (#1260)."""
    import _lib_antigravity_quota as Q
    records = agr_reference_records()
    ns = load_script()

    def store(name):
        return _AgrStore(tmp_path / name, monkeypatch, ns=ns)

    live = store("live")
    seen = []
    for record in records:
        live.append(record)
        live.ingest()
        seen.append(len(live.query("SELECT 1 FROM antigravity_quota_resets")))
    # each is found at the receipt that proves it, minute 35
    assert seen == [0] * 6 + [3] * 3 and live.marked()
    expected = live.resets()
    receipt = [r["payload"]["receipt_id"] for r in records]
    (profile, account, _bucket) = live.identity("gemini-weekly")
    import _cctally_antigravity_resets as AR
    assert expected == sorted([
        (AR.reset_id((profile, account, bucket), receipt[4]), bucket, kind,
         _agr_stored(20), _agr_stored(reset), _agr_stored(previous), receipt[3],
         pytest.approx(prior), pytest.approx(high), pytest.approx(first), receipt[6],
         receipt[6])
        for bucket, kind, reset, previous, prior, high, first in (
            ("3p-weekly", "moved", 5760, 1440, 48.0, 50.0, 0.0),
            ("gemini-5h", "zero", 200, None, 5.0, 6.0, 0.0),
            ("gemini-weekly", "partial", 680, None, 29.0, 30.0, 3.8))],
        key=lambda row: row[1])
    (event,) = [e for e in live.events() if e["payload"]["bucket_id"] == "gemini-5h"]
    assert event["at"] == Q.format_utc_ms(agr_at(35))
    assert (event["payload"]["source"], event["payload"]["account_key"]) == (
        "antigravity", account)

    def crash_then(world, stop=None):
        world.crash()
        assert not world.query("SELECT 1 FROM antigravity_quota_resets")
        if stop is not None:
            marked = world.marked()
            world.ingest_until(stop)
            assert world.marked() == marked, "an early stop must not claim to have checked"
        world.ingest()

    def one_cycle(world):
        world.append(*records)
        world.ingest()

    def rebuilt(world):
        world.append(*records)
        world.rebuild()
        assert not world.marked() and not world.events()
        world.ingest()

    def rebuilt_again(world):
        one_cycle(world)
        world.rebuild()
        assert world.resets() == expected and not world.marked()
        world.ingest()

    def crashed(world):
        world.append(*records)
        crash_then(world)

    def crashed_with_marker(world):
        world.append(*records[:5])
        world.ingest()
        world.append(*records[5:])
        crash_then(world)

    def crashed_and_stopped(world):
        world.append(*records[:5])
        world.ingest()
        world.append(*records[5:])
        # the stop is before the first of the three events the crash left
        crash_then(world, stop=4)

    def rebuilt_crashed_and_stopped(world):
        world.append(*records)
        world.rebuild()
        crash_then(world, stop=1)

    for sequence in (one_cycle, rebuilt, rebuilt_again, crashed, crashed_with_marker,
                     crashed_and_stopped, rebuilt_crashed_and_stopped):
        world = store(sequence.__name__)
        sequence(world)
        assert world.resets() == expected, sequence.__name__
        assert world.marked() and len(world.events()) == 3, sequence.__name__


def test_antigravity_late_receipts_corrections_and_bridges(tmp_path, monkeypatch):
    """Detects a reset dated to the wrong journal record, which would send or
    withhold the wrong alert; a removed reset that keeps another one hidden;
    and a reset that is doubled or lost when a reading joins its two windows
    (#1260)."""
    import _cctally_antigravity_resets as AR
    ns = load_script()

    def store(name):
        return _AgrStore(tmp_path / name, monkeypatch, ns=ns)

    def positions(world):
        return [(r[2], r[-1]) for r in world.resets() if len(r) > 4]

    # the third capture arrives after a later reading
    late = store("late")
    rows = agr_receipts([(0, 52.0), (5, 51.0), (10, 0.0), (20, .1), (200, 53.0), (30, .2)])
    late.append(*rows)
    late.ingest()
    assert positions(late) == [("zero", rows[-1]["payload"]["receipt_id"])]

    # removing the first of two falls brings out the second, at the removal
    two = store("two")
    two.append(*agr_receipts([*_AGC_HIGH_35, (60, 2.0), (80, 1.9), (100, 0.0), (110, .05),
                              (120, .1)]))
    two.ingest()
    identity = two.identity("gemini-weekly")
    with closing(ns["open_db"]()) as conn:
        (first,) = AR.load_resets(conn, identity)
    two.append(AR.correction_op(identity, first, action="remove", revision=1,
                                at=agr_at(130)))
    two.ingest()
    with closing(ns["open_db"]()) as conn:
        removed, second = AR.load_resets(conn, identity)
        assert (removed.id, removed.removed, removed.revision) == (first.id, True, 1)
        assert agr_reset_row(second)[:2] == ("zero", 100) and not second.removed
        before = (second.found[0], second.found[1] - 1)
        assert [r.removed for r in AR.load_resets(conn, identity, through=before)] == [False]
    assert positions(two)[1] == ("zero", first.id + "#1")
    # a restored reset is what it was; one that no receipt proves is a manual one
    two.append(AR.correction_op(identity, removed, action="restore", revision=2,
                                at=agr_at(131)))
    manual = dataclasses.replace(
        first, id=AR.reset_id(identity, "agq1-by-hand"), first_receipt_id="agq1-by-hand",
        effective_at=agr_at(125), confirmed_at=None, confirming_receipt_id=None, found=None)
    two.append(AR.correction_op(identity, manual, action="add", revision=1, at=agr_at(132)))
    before_rebuild = None
    for step in (two.ingest, two.rebuild, two.ingest):
        step()
        with closing(ns["open_db"]()) as conn:
            loaded = AR.load_resets(conn, identity)
        assert [(r.id, r.added, r.removed, r.revision, r.found is None) for r in loaded] == [
            (first.id, False, False, 2, False), (second.id, False, False, 0, False),
            (manual.id, True, False, 1, True)]
        assert before_rebuild in (None, two.resets())
        before_rebuild = two.resets()

    # a reading between two windows joins them; the move stays one reset
    bridge = store("bridge")
    moved = [(0, 50.0, 200), (5, 48.0, 200), (10, 0.0, 215), (20, .1, 215), (30, .2, 215)]
    bridge.append(*agr_receipts(moved, bucket="gemini-5h"))
    bridge.ingest()
    found = bridge.resets()
    assert [r[2] for r in found] == ["moved"]
    bridge.append(agc_obs(captured=agr_at(40), nonce=2100,
                          resets={"gemini-5h": agr_at(207.5)}, used={"gemini-5h": .3}))
    bridge.ingest()
    assert bridge.resets() == found
    AQ = bridge.AQ
    with closing(ns["open_db"]()) as conn:
        identity = bridge.identity("gemini-5h")
        (component,) = AQ.antigravity_components(conn, identity, agr_at(40))
        view = AQ.window_view(conn, component, agr_at(40))
    assert [(s.key, s.opened_by) for s in view.segments] == [
        ("", None), (found[0][0], "moved")]
    assert view.walk.current.used_percent == pytest.approx(.3)


def test_antigravity_reference_history(tmp_path, monkeypatch):
    """Detects a view that shows the value from before a reset, a forecast
    that measures from the wrong start, spend or percents given to the wrong
    window after a changed reset time, a 5-hour percent that no longer holds
    shown as current, and a missing mark on a 5-hour window in which the week
    started again (#1260). The numbers are the plan's reference table."""
    import _cctally_antigravity_resets as AR
    store = agr_reference_store(tmp_path, monkeypatch)
    AQ = store.AQ
    as_of = agr_at(80)

    def minute(when):
        return agr_minute(when)

    with closing(store.ns["open_db"]()) as conn:
        def views(bucket, cut=as_of):
            return [AQ.window_view(conn, c, cut) for c in
                    AQ.antigravity_components(conn, store.identity(bucket), cut)]

        def segments(view):
            return [(s.index, s.count, s.opened_by, minute(s.start), minute(s.end),
                     round(s.base_percent, 6), round(s.peak_percent, 6),
                     round(s.last.used_percent, 6)) for s in view.segments]

        def crossings(view):
            return [(c.percent, c.segment, minute(c.reading.captured_at))
                    for c in view.walk.crossings]

        def uncounted(view):
            return [minute(r.captured_at) for r in view.readings
                    if r.receipt_id not in view.walk.counted]

        (weekly,) = views("gemini-weekly")
        assert segments(weekly) == [(0, 2, None, -9400, 20, 0, 30.0, 29.0),
                                    (1, 2, "partial", 20, 680, 3.8, 5.8, 5.8)]
        assert crossings(weekly) == (
            _agr_climb(1, 10, 0, -600) + _agr_climb(11, 20, 0, -300)
            + _agr_climb(21, 30, 0, 0) + [(4, 1, 28), (5, 1, 35)])
        assert uncounted(weekly) == [] and weekly.has_reset
        assert AQ.segment_wire(weekly, weekly.segments[1]) == {
            "index": 1, "count": 2, "openedBy": "partial",
            "startAt": AQ._iso(agr_at(20)), "endAt": AQ._iso(agr_at(680)),
            "peakPercent": pytest.approx(5.8)}

        *_older, five = views("gemini-5h")
        assert not any(view.has_reset for view in _older)
        assert segments(five) == [(0, 2, None, -100, 20, 0, 6.0, 5.0),
                                  (1, 2, "zero", 20, 200, 0, 1.2, 1.2)]
        assert crossings(five) == _agr_climb(1, 6, 0, 0) + [(1, 1, 70)]
        assert uncounted(five) == [28, 80]
        assert [AQ.crossed_seven_day_reset(conn, v, as_of) for v in (*_older, five)] == [
            False, False, True]

        old, new = views("3p-weekly")
        assert (old.component.credible, new.component.credible) == (True, True)
        assert segments(old) == [(0, 1, None, 1440 - 10080, 20, 0, 50.0, 48.0)]
        assert segments(new) == [(0, 1, "moved", 20, 5760, 0, 1.1, 1.1)]
        assert crossings(new) == [(1, 0, 80)] and new.has_reset and old.has_reset
        assert not old.component.live(agr_at(30)) and new.component.live(as_of)

        def status(bucket, cut=as_of):
            return AQ.identity_status(
                conn, AQ.QuotaIdentity(*store.identity(bucket)), cut)

        current = {b: status(b) for b in AGR_REFERENCE_BUCKETS}
        assert {b: (round(s.latest.used_percent, 6), minute(s.latest.captured_at),
                    None if s.waiting is None else round(s.waiting.used_percent, 6))
                for b, s in current.items()} == {
            "gemini-weekly": (5.8, 80, None), "gemini-5h": (1.2, 70, 2.3),
            "3p-weekly": (1.1, 80, None)}
        # The 5-hour value at every capture. The 2.0 of minute 28 is current
        # until minute 35 proves the reset, and the 1.2 of minute 70, which is
        # under the high from before it, waits until minute 80 supports it.
        assert [round(status("gemini-5h", agr_at(row[0])).latest.used_percent, 6)
                for row in AGR_REFERENCE] == [3.0, 4.0, 6.0, 5.0, 0.0, 2.0, .2, .2, 1.2]
        # before the third capture nothing says which window is the real one
        assert [c.credible for c in AQ.antigravity_components(
            conn, store.identity("3p-weekly"), agr_at(34))] == [False, False]

        forecasts = {}
        for bucket in AGR_REFERENCE_BUCKETS:
            forecast, why = AQ.identity_forecast(conn, current[bucket], as_of)
            assert why is None, bucket
            forecasts[bucket] = (forecast.rate_percent_per_hour,
                                 forecast.projected_percent)
        assert forecasts == {
            "gemini-weekly": pytest.approx((2.0, 25.8)),
            "gemini-5h": pytest.approx((1.2, 3.6)),
            "3p-weekly": pytest.approx((1.1, 100.0))}

        blocks, withheld = AQ.identity_blocks(conn, store.identity("gemini-5h"), as_of)
        assert not withheld
        assert [(round(b.first_percent, 6), round(b.current_percent, 6))
                for b in blocks] == [(3.0, 3.0), (4.0, 4.0), (6.0, 1.2)]
        report = {b: [(minute(c.anchor), round(last[1], 6)) for c, last in
                      AQ.report_components(conn, store.identity(b), as_of, 4)]
                  for b in ("gemini-weekly", "3p-weekly")}
        assert report == {"gemini-weekly": [(680, 5.8)],
                          "3p-weekly": [(1440, 48.0), (5760, 1.1)]}

        beside = {}
        for crossing in weekly.walk.crossings:
            found = AQ.five_hour_beside(conn, crossing, store.identity("gemini-5h"), as_of)
            beside[(crossing.segment, crossing.percent)] = (
                round(found.percent, 6), found.retired,
                None if found.effective is None else round(found.effective, 6))
        assert beside[(0, 30)] == (6.0, False, None)
        assert beside[(1, 4)] == (2.0, True, 0.0)
        assert beside[(1, 5)] == (.2, False, None)

    # a read before the resets were looked for says so, and one that may
    # ingest looks for them, also without the worker's state folder
    store.rebuild()
    data = Path(store.core.APP_DIR)
    assert not (data / "antigravity-quota").exists()
    with closing(store.ns["open_db"]()) as conn:
        assert AR.resets_pending(conn)
    AR.ensure_evaluated(data, no_sync=True)
    assert not store.marked()
    assert store.ns["main"](["antigravity", "quota", "statusline", "--json"]) == 0
    assert store.marked() and len(store.events()) == 3
    with closing(store.ns["open_db"]()) as conn:
        assert not AR.resets_pending(conn)


def _agr_wire(minute) -> str:
    return agr_at(minute).strftime("%Y-%m-%dT%H:%M:%SZ")


def _agr_cli(store, capsys, *argv, code=0):
    """One command in process: its output, or its error text when it fails."""
    capsys.readouterr()
    assert store.ns["main"](list(argv)) == code, argv
    got = capsys.readouterr()
    return got.err if code else got.out


def _agr_json(store, capsys, *argv, code=0) -> dict:
    return json.loads(_agr_cli(store, capsys, *argv, "--json", code=code))


_AGR_QUOTA = ("antigravity", "quota")


def _agr_breakdown(bucket, reset) -> tuple:
    return (*_AGR_QUOTA, "breakdown", "--bucket", bucket, "--reset-at", _agr_wire(reset))


def test_antigravity_quota_views_show_each_part_of_a_window(tmp_path, monkeypatch, capsys):
    """Detects a list view that hides a reset, shows an old value without
    saying so, gives no command for the part before a reset, or misses that
    the week started again during a 5-hour window (#1260). The numbers are
    the plan's reference table."""
    store = agr_reference_store(tmp_path, monkeypatch, accounting=False)
    T = _agr_wire
    ids = {row[1]: row[0] for row in store.resets()}

    def text(*argv):
        return _agr_cli(store, capsys, *_AGR_QUOTA, *argv).splitlines()

    def data(*argv):
        return _agr_json(store, capsys, *_AGR_QUOTA, *argv)

    def by_bucket(rows):
        return {row["bucketId"]: row for row in rows}

    # statusline: the current value, and a newer reading that may be old
    windows = by_bucket(data("statusline")["windows"])
    five = windows["gemini-5h"]
    assert five["current"]["usedPercent"] == pytest.approx(1.2)
    assert five["waitingReading"] == {"usedPercent": pytest.approx(2.3), "capturedAt": T(80)}
    assert five["segment"] == {"index": 1, "count": 2, "openedBy": "zero", "startAt": T(20),
                               "endAt": T(200), "peakPercent": pytest.approx(1.2)}
    weekly = windows["gemini-weekly"]
    assert weekly["current"]["usedPercent"] == pytest.approx(5.8)
    assert "waitingReading" not in weekly and weekly["segment"]["openedBy"] == "partial"
    lines = text("statusline")
    at = next(i for i, line in enumerate(lines) if line.startswith("Gemini 5h"))
    assert "1.2%" in lines[at] and lines[at + 1] == (
        f"  newest reading 2.3% at {T(80)} is not counted yet: "
        "it may be from before the reset")
    assert sum("not counted" in line for line in lines) == 1

    # forecast: the pace since the part's start
    forecasts = by_bucket(data("forecast")["forecasts"])
    assert {b: (f["currentPercent"], f["ratePercentPerHour"], f["projectedPercent"],
                f["segment"]["startAt"]) for b, f in forecasts.items() if b != "3p-5h"} == {
        "gemini-weekly": (*map(pytest.approx, (5.8, 2.0, 25.8)), T(20)),
        "gemini-5h": (*map(pytest.approx, (1.2, 1.2, 3.6)), T(20)),
        "3p-weekly": (*map(pytest.approx, (1.1, 1.1, 100.0)), T(20))}

    # blocks: one row per window with its parts
    blocks = data("blocks")["blocks"]
    assert [(b["bucketId"], b["resetAt"], round(b["firstPercent"], 6),
             round(b["currentPercent"], 6), b.get("crossedSevenDayReset"),
             "segments" in b, "credits" in b) for b in blocks] == [
        ("gemini-5h", T(-400), 3.0, 3.0, None, False, False),
        ("gemini-5h", T(-100), 4.0, 4.0, None, False, False),
        ("gemini-5h", T(200), 6.0, 1.2, True, False, True),
        ("gemini-weekly", T(680), 10.0, 5.8, None, True, False),
        ("3p-weekly", T(1440), 40.0, 48.0, None, True, False),
        ("3p-weekly", T(5760), 0.0, 1.1, None, True, False)]
    assert blocks[2]["credits"] == [{
        "creditedAt": T(20), "priorPercent": pytest.approx(5.0), "postPercent": 0.0,
        "deltaPp": pytest.approx(-5.0)}]
    command = (f"cctally antigravity quota breakdown --bucket gemini-weekly "
               f"--reset-at {T(680)}")
    assert [(s["index"], s["count"], s["openedBy"], s["startAt"], s["endAt"],
             round(s["peakPercent"], 6), round(s["usedPercent"], 6), s["breakdownCommand"])
            for s in blocks[3]["segments"]] == [
        (0, 2, None, T(-9400), T(20), 30.0, 29.0, command + " --segment 0"),
        (1, 2, "partial", T(20), T(680), 5.8, 5.8, command + " --segment 1")]
    assert [(s["openedBy"], s["startAt"], s["endAt"]) for b in blocks[4:]
            for s in b["segments"]] == [
        (None, T(1440 - 10080), T(20)), ("moved", T(20), T(5760))]
    lines = text("blocks")
    assert (f"⚡ Gemini 5h · 6.0% → 1.2% · reset {T(200)} · ⚡ credited -5.0pp") in lines
    row = lines.index(f"Gemini weekly · 10.0% → 5.8% · reset {T(680)}")
    assert lines[row + 1:row + 4] == [
        f"  {command}",
        f"  segment 0 · {T(-9400)} → {T(20)} · 29.0% · {command} --segment 0",
        f"  segment 1 · {T(20)} → {T(680)} · 5.8% · {command} --segment 1"]

    # history: the same readings, with what does not count and each reset
    history = by_bucket(data("history")["windows"])
    assert [(o["capturedAt"], round(o["usedPercent"], 6))
            for o in history["gemini-5h"]["observations"] if o.get("counted") is False] == [
        (T(28), 2.0), (T(80), 2.3)]
    assert len(history["gemini-5h"]["observations"]) == len(AGR_REFERENCE)
    assert not any("counted" in o for b in ("gemini-weekly", "3p-weekly")
                   for o in history[b]["observations"])
    assert {b: [(r["id"], r["kind"], r["effectiveAt"], r["resetsAt"],
                 round(r["priorPercent"], 6), round(r["firstPercent"], 6))
                for r in w["resets"]] for b, w in history.items()} == {
        "gemini-5h": [(ids["gemini-5h"], "zero", T(20), T(200), 5.0, 0.0)],
        "gemini-weekly": [(ids["gemini-weekly"], "partial", T(20), T(680), 29.0, 3.8)],
        "3p-weekly": [(ids["3p-weekly"], "moved", T(20), T(5760), 48.0, 0.0)]}
    lines = text("history")
    start = lines.index("Gemini 5h") + 1
    assert lines[start + 3:start + 7] == [
        f"  {T(10)}  5.0%  reset {T(200)}",
        f"  ⚡ reset zero 5.0% → 0.0%  {T(20)}",
        f"  {T(20)}  0.0%  reset {T(200)}",
        f"  {T(28)}  2.0%  reset {T(200)} · not counted"]
    # a range that starts after the reset does not name it
    later = by_bucket(data("history", "--since", T(30))["windows"])
    assert "resets" not in later["gemini-5h"]
    assert [o.get("counted") for o in later["gemini-5h"]["observations"]] == [None, None, False]

    # before any reset counts, nothing of this shows
    monkeypatch.setenv("CCTALLY_AS_OF", T(10))
    new = ("segment", "counted", "credit", "waiting", "crossedSeven", "⚡")
    for leaf in ("statusline", "forecast", "blocks", "history"):
        for shown in (_agr_cli(store, capsys, *_AGR_QUOTA, leaf),
                      _agr_cli(store, capsys, *_AGR_QUOTA, leaf, "--json")):
            assert not any(word in shown for word in new), (leaf, shown)
    assert '"resets"' not in _agr_cli(store, capsys, *_AGR_QUOTA, "history", "--json")


def test_antigravity_breakdowns_open_one_part_of_a_window(tmp_path, monkeypatch, capsys):
    """Detects a breakdown that adds spend from before a reset to the part
    after it, puts a call at the reset into the wrong part, shows a 5-hour
    percent that a later reading retired as current, or gives no way to the
    earlier part (#1260). The numbers are the plan's reference table."""
    store = agr_reference_store(tmp_path, monkeypatch)
    import _cctally_antigravity_ingest as ingest
    import _cctally_antigravity_resets as AR
    T = _agr_wire
    percent = ("antigravity", "percent-breakdown")
    leaf = _agr_breakdown("gemini-weekly", 680)

    def rows(payload):
        return [(m.get("segment"), m["percentThreshold"], m["capturedAt"],
                 m["cumulativeCostUSD"], m["marginalCostUSD"]) for m in payload["milestones"]]

    last = _agr_json(store, capsys, *percent)
    assert (last["schemaVersion"], last["selectedSegment"]) == (2, 1)
    assert (last["weekStartAt"], last["weekEndAt"]) == (T(-9400), T(680))
    assert [(s["index"], s["openedBy"], s["startAt"], s["endAt"]) for s in last["segments"]] == [
        (0, None, T(-9400), T(20)), (1, "partial", T(20), T(680))]
    first = _agr_json(store, capsys, *percent, "--segment", "0")
    assert first["selectedSegment"] == 0 and first["segments"] == last["segments"]
    cost = first["milestones"][0]["cumulativeCostUSD"]  # the call at -700 alone
    assert cost > 0
    near = pytest.approx
    assert rows(last) == [(1, 4, T(28), near(2 * cost), None),
                          (1, 5, T(35), near(3 * cost), near(cost))]
    assert [(m["percentThreshold"], m["cumulativeCostUSD"], m["marginalCostUSD"])
            for m in first["milestones"] if m["percentThreshold"] in (1, 10, 11, 21, 30)] == [
        (1, near(cost), None), (10, near(cost), None), (11, near(2 * cost), near(cost)),
        (21, near(3 * cost), near(cost)), (30, near(3 * cost), None)]
    beside = [{k: m.get(k) for k in ("fiveHourPercentAtCrossing", "fiveHourPercentRetired",
                                     "effectiveFiveHourPercentAtCrossing")}
              for m in (first["milestones"][-1], *last["milestones"])]
    assert [tuple(row.values()) for row in beside] == [
        (6.0, None, None), (2.0, True, 0.0), (.2, None, None)]
    every = _agr_json(store, capsys, *percent, "--segment", "all")
    assert every["selectedSegment"] is None
    assert rows(every) == rows(first) + rows(last)

    shown = _agr_cli(store, capsys, *percent, "--tz", "Etc/UTC")
    head = shown.splitlines()
    assert head[1:3] == ["segment 1 · since 2026-12-12 10:20 UTC",
                         "Week: 2026-12-12 10:20 UTC -> 2026-12-12 21:20 UTC"]
    assert "2% · retired reading" in shown and "Effective 5h reading: 0% in row 1." in shown
    assert "CREDIT" not in shown and "30%" not in shown
    others = "Other segments: 0. Show one with --segment 0, or all with --segment all."
    assert others in head
    shown = _agr_cli(store, capsys, *percent, "--tz", "Etc/UTC", "--segment", "all")
    assert shown.index("segment 0 · until 2026-12-12 10:20") < shown.index(
        "segment 1 · since 2026-12-12 10:20")
    assert shown.count("Percent breakdown:") == 2 and "Other segments" not in shown

    lines = _agr_cli(store, capsys, *leaf).splitlines()
    assert lines[1:] == [f"reset {T(680)}", f"segment 1 · since {T(20)}",
                         f"  4%  {T(28)}  4.0%", f"  5%  {T(35)}  5.4%", others]
    raw = _agr_json(store, capsys, *leaf, "--segment", "0")
    assert (raw["schemaVersion"], raw["selectedSegment"]) == (2, 0)
    assert [m["percent"] for m in raw["milestones"]] == list(range(1, 31))
    lines = _agr_cli(store, capsys, *leaf, "--segment", "all").splitlines()
    assert lines[2] == f"segment 0 · until {T(20)}" and lines[-1].startswith("  5%")

    # a 5-hour block is shown whole
    block = _agr_json(store, capsys, *percent, "--bucket", "gemini-5h")
    assert (block["schemaVersion"], block["selectedSegment"], len(block["segments"])) == (
        2, None, 2)
    assert rows(block)[0][3:] == (near(cost), None) and rows(block)[-1] == (
        1, 1, T(70), near(5 * cost), None)
    assert [c["deltaPp"] for c in block["credits"]] == [-5.0]
    assert "⚡ CREDIT" in _agr_cli(store, capsys, *percent, "--bucket", "gemini-5h")

    # the two windows of a changed reset time
    new = _agr_json(store, capsys, *percent, "--bucket", "3p-weekly")
    assert [s["openedBy"] for s in new["segments"]] == ["moved"]
    assert rows(new) == [(None, 1, T(80), None, None)]
    assert new["costWithheldReason"] == "third_party_pricing_unverified"
    old = _agr_cli(store, capsys, *_agr_breakdown("3p-weekly", 1440)).splitlines()
    assert old[2] == f"segment 0 · until {T(20)}" and old[-1].startswith(" 50%")

    for argv in ((*percent, "--segment", "2"), (*leaf, "--segment", "2")):
        assert "0 and 1" in _agr_cli(store, capsys, *argv, code=2)
    for argv in ((*percent, "--bucket", "gemini-5h", "--segment", "0"),
                 (*_agr_breakdown("gemini-5h", 200), "--segment", "all")):
        assert "shown whole" in _agr_cli(store, capsys, *argv, code=2)

    # an empty part, and one without a reset
    monkeypatch.setenv("CCTALLY_AS_OF", T(27))
    assert "segment" not in _agr_cli(store, capsys, *leaf)
    unreset = _agr_json(store, capsys, *leaf)
    assert unreset["selectedSegment"] == 0 and [s["count"] for s in unreset["segments"]] == [1]
    assert not any("segment" in m for m in unreset["milestones"])
    monkeypatch.setenv("CCTALLY_AS_OF", T(80))

    # withheld costs say why, as before
    def unavailable(*_args, **_kwargs):
        raise ingest.AntigravityUnavailable("no accounting")

    with monkeypatch.context() as patch:
        patch.setattr(ingest, "get_antigravity_entries", unavailable)
        for payload in (_agr_json(store, capsys, *percent),
                        _agr_json(store, capsys, *percent, "--segment", "all")):
            assert payload["costWithheldReason"] == "accounting_unavailable"
            assert {row[3:] for row in rows(payload)} == {(None, None)}

    # nothing is shown of a history that may still change
    message = ("Antigravity quota is being checked for earlier resets. "
               "Try again in a moment.")
    store.rebuild()
    for name, key in (("history", "windows"), ("statusline", "windows"),
                      ("forecast", "forecasts"), ("blocks", "blocks")):
        payload = _agr_json(store, capsys, *_AGR_QUOTA, name, "--no-sync")
        assert (payload[key], payload["withheldReason"]) == ([], "quotaResetsPending"), name
        assert _agr_cli(store, capsys, *_AGR_QUOTA, name, "--no-sync").endswith(message + "\n")
    assert message in _agr_cli(store, capsys, *leaf, "--no-sync", code=3)
    with monkeypatch.context() as patch:
        patch.setattr(AR, "ensure_evaluated", lambda *_a, **_kw: None)
        assert message in _agr_cli(store, capsys, *percent, code=3)
    assert not store.marked()
    assert _agr_json(store, capsys, *percent)["selectedSegment"] == 1 and store.marked()


def test_antigravity_breakdown_withholds_the_cost_of_two_accounts(
        tmp_path, monkeypatch, capsys):
    """Detects spend that two accounts share shown as one account's, in the
    part after a reset too (#1260), and an empty part without its line."""
    store = agr_reference_store(tmp_path, monkeypatch, second_account=True)
    (_profile, account, _bucket) = store.identity("gemini-weekly")
    payload = _agr_json(store, capsys, "antigravity", "percent-breakdown", "--account",
                        account[:8])
    assert payload["costWithheldReason"] == "multiple_accounts_spend_unattributed"
    assert [(m["percentThreshold"], m["cumulativeCostUSD"], m["marginalCostUSD"])
            for m in payload["milestones"]] == [(4, None, None), (5, None, None)]
    empty = "(post-credit segment, no milestones crossed yet)"
    store.append(*agr_receipts([(150, 6.2), (160, 6.1), (170, 6.0), (200, 0.0),
                                (210, 0.1), (220, 0.2)], reset=680,
                               profile_root=str(store.home / ".gemini/antigravity-cli")))
    store.ingest()
    monkeypatch.setenv("CCTALLY_AS_OF", _agr_wire(230))
    for argv in (("antigravity", "percent-breakdown"), _agr_breakdown("gemini-weekly", 680)):
        shown = _agr_cli(store, capsys, *argv, "--account", account[:8])
        assert empty in shown, argv
        assert "Other segments: 0, 1. Show one with --segment 0" in shown


def test_antigravity_report_shows_each_part_of_a_window(tmp_path, monkeypatch, capsys):
    """Detects a report that shows the percent from before a reset as the
    window's, hides the part before it, or counts the window twice (#1260)."""
    store = agr_reference_store(tmp_path, monkeypatch)
    T = _agr_wire
    report = ("report", "--source", "antigravity", "--weeks", "2")
    data = _agr_json(store, capsys, *report)["data"]
    rows = {(r["bucketId"], r["resetAt"]): r for r in data["rows"]}
    assert {key: round(row["usedPercent"], 6) for key, row in rows.items()
            if row["usedPercent"] is not None} == {
        ("gemini-5h", T(-100)): 4.0, ("gemini-5h", T(200)): 1.2,
        ("gemini-weekly", T(680)): 5.8, ("3p-weekly", T(1440)): 48.0,
        ("3p-weekly", T(5760)): 1.1}
    weekly = rows["gemini-weekly", T(680)]
    assert [(s["index"], s["count"], s["openedBy"], s["startAt"], s["endAt"],
             round(s["peakPercent"], 6), round(s["usedPercent"], 6))
            for s in weekly["segments"]] == [
        (0, 2, None, T(-9400), T(20), 30.0, 29.0),
        (1, 2, "partial", T(20), T(680), 5.8, 5.8)]
    assert weekly["dollarPerPercent"] is None
    assert "segments" not in rows["gemini-5h", T(-100)]

    parts = [f"  segment 0 · {T(-9400)} → {T(20)} · 29.0%",
             f"  segment 1 · {T(20)} → {T(680)} · 5.8%"]
    text = _agr_cli(store, capsys, *report).splitlines()
    at = next(i for i, line in enumerate(text) if line.startswith("Gemini weekly"))
    assert "5.8%" in text[at] and text[at + 1:at + 3] == parts
    both = _agr_cli(store, capsys, "report", "--source", "all", "--weeks", "2").splitlines()
    assert text[at:at + 3] == both[both.index(text[at]):][:3]
    shared = tmp_path / "report.md"
    _agr_cli(store, capsys, *report, "--format", "md", "--output", str(shared))
    table = [line for line in shared.read_text().splitlines() if line.startswith("|")]
    at = next(i for i, line in enumerate(table) if "Gemini weekly" in line)
    for part, line in zip(((T(-9400), T(20), "29.0%"), (T(20), T(680), "5.8%")),
                          table[at + 1:at + 3]):
        assert "segment" in line and all(word in line for word in part)

    # one row while an earlier reset may still be found
    import _cctally_antigravity_resets as AR
    store.rebuild()
    with monkeypatch.context() as patch:
        patch.setattr(AR, "ensure_evaluated", lambda *_a, **_kw: None)
        (row,) = _agr_json(store, capsys, *report)["data"]["rows"]
        assert (row["state"], row["reason"], row["usedPercent"]) == (
            "resets_pending", "resets_pending", None)
        assert "being checked for earlier resets" in _agr_cli(store, capsys, *report)
    assert len(_agr_json(store, capsys, *report)["data"]["rows"]) == len(data["rows"])


_AGR_INSTANT = re.compile(
    r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:\d\d)")


def test_1278_antigravity_quota_views_print_their_times_in_the_chosen_zone(
        tmp_path, monkeypatch, capsys):
    """Detects a quota view that a user in Tokyo reads nine hours wrong, text
    or JSON that a script reads and that changed without a zone being chosen,
    and a printed command that no longer names its window."""
    import shlex
    monkeypatch.setenv("TZ", "America/New_York")
    time.tzset()    # the computer's own zone must never decide
    store = agr_reference_store(tmp_path, monkeypatch, accounting=False)
    zone = ("--tz", "Asia/Tokyo")
    config = tmp_path / "zone.json"
    config.write_text(json.dumps({"display": {"tz": "Asia/Tokyo"}}))
    explicit = ("--config", str(config))
    weekly = next(row[0] for row in store.resets() if row[1] == "gemini-weekly")
    command = ("cctally antigravity quota breakdown --bucket gemini-weekly "
               "--reset-at 2026-12-12T21:20:00Z")
    fall = ("partial 29.0% → 3.8% at 2026-12-12T19:20:00+09:00 · reset "
            "2026-12-13T06:20:00+09:00")
    parts = [
        "segment 0 · 2026-12-06T06:20:00+09:00 → 2026-12-12T19:20:00+09:00 · 29.0%",
        "segment 1 · 2026-12-12T19:20:00+09:00 → 2026-12-13T06:20:00+09:00 · 5.8%"]
    views = [
        (("history",), [
            "  2026-12-12T19:10:00+09:00  5.0%  reset 2026-12-12T22:20:00+09:00",
            "  ⚡ reset zero 5.0% → 0.0%  2026-12-12T19:20:00+09:00",
            "  2026-12-12T19:28:00+09:00  2.0%  reset 2026-12-12T22:20:00+09:00"
            " · not counted"]),
        (("statusline",), [
            "Gemini weekly · 5.8% · resets 2026-12-13T06:20:00+09:00",
            "  newest reading 2.3% at 2026-12-12T20:20:00+09:00 is not counted yet: "
            "it may be from before the reset"]),
        (("forecast",), [
            "Gemini weekly · ok · current 5.8% · projected 25.8%"
            " · resets 2026-12-13T06:20:00+09:00"]),
        (("blocks",), [
            "⚡ Gemini 5h · 6.0% → 1.2% · reset 2026-12-12T22:20:00+09:00"
            " · ⚡ credited -5.0pp",
            f"  {command}",
            f"  {parts[0]} · {command} --segment 0",
            f"  {parts[1]} · {command} --segment 1"]),
        (_agr_breakdown("gemini-weekly", 680)[2:], [
            "reset 2026-12-13T06:20:00+09:00",
            "segment 1 · since 2026-12-12T19:20:00+09:00",
            "  4%  2026-12-12T19:28:00+09:00  4.0%"]),
        (_agr_breakdown("gemini-5h", 200)[2:], [
            "⚡ CREDIT  5.0% → 0.0%  2026-12-12T19:20:00+09:00"]),
        (("reset",), [f"Gemini weekly · {fall} · found · counted"]),
        (("reset", "--remove", weekly), [
            f"remove {fall}",
            f"  window with reset 2026-12-13T06:20:00+09:00 · {parts[0]}"]),
    ]
    for argv, expected in views:
        def run(*flags):
            return _agr_cli(store, capsys, *_AGR_QUOTA, *argv, *flags)

        plain = run()
        assert all(at.endswith("Z") for at in _AGR_INSTANT.findall(plain)), argv
        shown = run(*zone)
        lines = shown.splitlines()
        assert [line for line in expected if line not in lines] == [], (argv, shown)
        outside = re.sub(r"cctally antigravity quota .*", "", shown)
        assert all(at.endswith("+09:00") for at in _AGR_INSTANT.findall(outside)), argv
        # Nothing but the times differs, and only they name the zone.
        bare = re.sub(r"(projected .*%) · resets \S+", r"\1", shown)
        assert _AGR_INSTANT.sub("T", bare) == _AGR_INSTANT.sub("T", plain), argv
        assert run(*explicit) == shown
        assert run(*explicit, "--tz", "utc") == plain
        if "--remove" not in argv:
            assert run("--json", *zone) == run("--json")
    # The command that the localized list prints opens its window.
    printed = next(line for line in _agr_cli(
        store, capsys, *_AGR_QUOTA, "blocks", *zone).splitlines()
        if line == f"  {command}")
    assert _agr_cli(store, capsys, *shlex.split(printed)[1:]).startswith(
        "Antigravity quota breakdown · Gemini weekly")
    # A time that `history` printed in the zone is what `--at` takes, and the
    # answer about a wrong one names its neighbours in the same zone.
    error = _agr_cli(store, capsys, *_AGR_QUOTA, "reset", "--bucket", "gemini-weekly",
                     "--at", "2026-12-12T19:11:00+09:00", *zone, code=2)
    assert ("no reading was captured at 2026-12-12T19:11:00+09:00; the nearest are from "
            "2026-12-12T19:10:00+09:00 and 2026-12-12T19:20:00+09:00") in error


def test_1278_antigravity_breakdown_counts_windows_back_from_the_newest(
        tmp_path, monkeypatch, capsys):
    """Detects `--ago 1` opening another window than the one before the
    newest, skipping a window that `quota blocks` lists without numbers, or
    showing that window although its readings could not be told apart."""
    store = agr_reference_store(tmp_path, monkeypatch, accounting=False)

    def run(bucket, *argv, code=0):
        command = (*_AGR_QUOTA, "breakdown", "--bucket", bucket, *argv)
        capsys.readouterr()
        try:
            got = store.ns["main"](list(command))
        except SystemExit as exited:
            got = exited.code
        shown = capsys.readouterr()
        assert got == code, (argv, shown.err)
        return shown.err if code else shown.out

    for bucket, resets in (("gemini-5h", (200, -100, -400)), ("3p-weekly", (5760, 1440))):
        for ago, minute in enumerate(resets):
            for output in ((), ("--json",)):
                assert run(bucket, "--ago", str(ago), *output) == run(
                    bucket, "--reset-at", _agr_wire(minute), *output), (bucket, ago)
        count = len(resets)
        assert (f"--ago {count} does not exist; this limit has {count} windows") in run(
            bucket, "--ago", str(count), code=2)
    assert run("gemini-weekly", "--ago", "0", "--segment", "0") == run(
        "gemini-weekly", "--reset-at", _agr_wire(680), "--segment", "0")
    assert "this limit has 1 window:" in run("gemini-weekly", "--ago", "1", code=2)
    at = ("--reset-at", _agr_wire(680))
    assert "not allowed with argument" in run("gemini-weekly", "--ago", "0", *at, code=2)
    assert "--reset-at --ago is required" in run("gemini-weekly", code=2)
    assert "--ago: must be" in run("gemini-weekly", "--ago", "-1", code=2)

    # Without the reset that explains them, two weeks are too near each other.
    moved = next(row[0] for row in store.resets() if row[1] == "3p-weekly")
    _agr_cli(store, capsys, *_AGR_QUOTA, "reset", "--remove", moved, "--yes")
    assert len(_agr_json(store, capsys, *_AGR_QUOTA, "blocks", "--bucket",
                         "3p-weekly")["withheld"]) == 2
    for ago, minute in ((0, 5760), (1, 1440)):
        refused = run("3p-weekly", "--ago", str(ago), code=2)
        assert "reset_ambiguous: Reset times in this window could not be" in refused
        assert refused == run("3p-weekly", "--reset-at", _agr_wire(minute), code=2)


def test_1278_antigravity_history_keeps_its_order_across_a_clock_change(
        tmp_path, monkeypatch, capsys):
    """Detects a history that is ordered by local text: when New York sets its
    clocks back, 01:50 comes before 01:10, and the reset would be shown before
    the readings that led to it."""
    start = dt.datetime(2026, 11, 1, 5, 50, tzinfo=AGQ_UTC)
    reset = dt.datetime(2026, 11, 3, 12, 0, tzinfo=AGQ_UTC)
    store = _AgrStore(tmp_path, monkeypatch)
    milli = dt.timedelta(milliseconds=250)
    store.append(*(agc_obs(
        captured=start + dt.timedelta(minutes=minute) + milli, nonce=2600 + n,
        resets={"gemini-weekly": reset}, used={"gemini-weekly": used})
        for n, (minute, used) in enumerate(
            ((-4, 60.0), (0, 59.0), (20, 3.8), (28, 4.0), (40, 4.2)))))
    store.ingest()
    monkeypatch.setenv("CCTALLY_AS_OF", "2026-11-01T06:31:00Z")
    shown = _agr_cli(store, capsys, *_AGR_QUOTA, "history", "--tz",
                     "America/New_York").splitlines()
    at = "  reset 2026-11-03T07:00:00-05:00"
    assert shown[2:] == [
        f"  2026-11-01T01:46:00.250-04:00  60.0%{at}",
        f"  2026-11-01T01:50:00.250-04:00  59.0%{at}",
        "  ⚡ reset partial 59.0% → 3.8%  2026-11-01T01:10:00.250-05:00",
        f"  2026-11-01T01:10:00.250-05:00  3.8%{at}",
        f"  2026-11-01T01:18:00.250-05:00  4.0%{at}",
        f"  2026-11-01T01:30:00.250-05:00  4.2%{at}"]
    # In Los Angeles 1 November had not begun yet.
    since = (*_AGR_QUOTA, "history", "--since", "2026-11-01", "--tz")
    (window,) = _agr_json(store, capsys, *since, "America/New_York")["windows"]
    assert len(window["observations"]) == 5
    assert _agr_json(store, capsys, *since, "America/Los_Angeles")["windows"] == []


# ── `cctally antigravity quota reset` (#1260) ─────────────────────────────

def _agr_every_view(store, capsys) -> dict:
    """What a user sees of the reference store at its fixed instant."""
    views = {leaf: _agr_json(store, capsys, *_AGR_QUOTA, leaf)
             for leaf in ("history", "statusline", "forecast", "blocks")}
    for bucket, reset in (("gemini-weekly", 680), ("gemini-5h", 200)):
        views["leaf", bucket] = _agr_json(store, capsys, *_agr_breakdown(bucket, reset))
        views["table", bucket] = _agr_json(
            store, capsys, "antigravity", "percent-breakdown", "--bucket", bucket)
    views["report"] = _agr_json(store, capsys, "report", "--source", "antigravity",
                                "--weeks", "4")
    views["report"]["data"].pop("spendContext")  # it says when it last read
    return views


_AGR_CORRECTION = "antigravity_quota_reset_correction"


def test_antigravity_quota_reset_corrects_and_takes_back(tmp_path, monkeypatch, capsys):
    """Detects a correction that a preview already wrote, that some view does
    not show, or that cannot be taken back: percent history that stays wrong
    after a rebuild (#1260)."""
    store = agr_reference_store(tmp_path, monkeypatch, accounting=False)
    T = _agr_wire
    reset = (*_AGR_QUOTA, "reset")
    before = _agr_every_view(store, capsys)
    listed = _agr_json(store, capsys, *reset)
    assert listed["schemaVersion"] == 1
    assert sorted((r["bucketId"], r["kind"], r["effectiveAt"], r["origin"], r["state"])
                  for r in listed["resets"]) == [
        ("3p-weekly", "moved", T(20), "found", "counted"),
        ("gemini-5h", "zero", T(20), "found", "counted"),
        ("gemini-weekly", "partial", T(20), "found", "counted")]
    ids = {r["bucketId"]: r["id"] for r in listed["resets"]}
    assert ids["gemini-weekly"] in _agr_cli(store, capsys, *reset)

    def state(rid):
        (row,) = [r for r in _agr_json(store, capsys, *reset)["resets"] if r["id"] == rid]
        return row["origin"], row["state"]

    def segments(change, key):
        return [(s["resetAt"], s.get("index"), s.get("openedBy")) for s in change[key]]

    remove = (*reset, "--remove", ids["gemini-weekly"])
    for argv in (remove, (*remove, "--dry-run")):
        assert "No alert is sent" in _agr_cli(store, capsys, *argv)
    preview = _agr_json(store, capsys, *remove, "--dry-run")
    assert (preview["action"], preview["applied"], preview["reset"]["id"]) == (
        "remove", False, ids["gemini-weekly"])
    assert segments(preview, "segmentsBefore") == [(T(680), 0, None), (T(680), 1, "partial")]
    assert segments(preview, "segmentsAfter") == [(T(680), 0, None)]
    assert store.events(_AGR_CORRECTION) == []
    assert _agr_every_view(store, capsys) == before

    done = _agr_json(store, capsys, *remove, "--yes")
    assert done["applied"] is True and done["segmentsAfter"] == preview["segmentsAfter"]
    assert state(ids["gemini-weekly"]) == ("found", "removed")
    assert _agr_json(store, capsys, "antigravity", "percent-breakdown")["segments"][0][
        "count"] == 1
    assert "already removed" in _agr_cli(store, capsys, *remove, "--yes", code=2)
    restore = (*reset, "--restore", ids["gemini-weekly"], "--yes")
    _agr_cli(store, capsys, *restore)
    assert _agr_every_view(store, capsys) == before
    assert "already" in _agr_cli(store, capsys, *restore, code=2)

    # by hand: a fall that nothing proves, at a time as `history` prints it
    add = (*reset, "--bucket", "gemini-weekly", "--at", T(10))
    added = _agr_json(store, capsys, *add, "--yes")
    assert (added["reset"]["kind"], round(added["reset"]["priorPercent"], 6),
            round(added["reset"]["firstPercent"], 6)) == ("partial", 30.0, 29.0)
    assert segments(added, "segmentsAfter") == [
        (T(680), 0, None), (T(680), 1, "partial"), (T(680), 2, "partial")]
    assert state(added["reset"]["id"]) == ("added", "counted")
    after = _agr_every_view(store, capsys)
    assert after["table", "gemini-weekly"]["selectedSegment"] == 2
    assert [r["effectiveAt"] for w in after["history"]["windows"]
            if w["bucketId"] == "gemini-weekly" for r in w["resets"]] == [T(10), T(20)]
    assert len(after["report"]["data"]["rows"]) == len(before["report"]["data"]["rows"])
    remove = (*reset, "--remove", added["reset"]["id"], "--yes")
    _agr_cli(store, capsys, *remove)
    assert _agr_every_view(store, capsys) == before
    _agr_cli(store, capsys, *reset, "--restore", added["reset"]["id"], "--yes")
    assert state(added["reset"]["id"]) == ("added", "counted")
    _agr_cli(store, capsys, *remove)
    store.rebuild()
    store.ingest()
    assert _agr_every_view(store, capsys) == before
    assert state(added["reset"]["id"]) == ("added", "removed")

    # the two windows of a removed move are in doubt again
    moved = _agr_json(store, capsys, *reset, "--remove", ids["3p-weekly"], "--dry-run")
    assert [s.get("withheldReason") for s in moved["segmentsAfter"]] == [
        "reset_ambiguous", "reset_ambiguous"]
    assert [s["openedBy"] for s in moved["segmentsBefore"]] == [None, "moved"]


def test_antigravity_quota_reset_records_an_earlier_reset_time(tmp_path, monkeypatch, capsys):
    """Detects a changed reset time that nothing can prove and that a user
    cannot record either: the quota of that week stays withheld (#1260)."""
    store = _AgrStore(tmp_path / "data", monkeypatch)
    monkeypatch.setenv("CCTALLY_AS_OF", _agr_wire(60))
    store.append(*agr_receipts([(0, 5.0, 5760), (10, 6.0, 5760), (20, 6.5, 1440),
                                (30, 7.0, 1440)]))
    store.ingest()
    assert _agr_json(store, capsys, *_AGR_QUOTA, "blocks")["blocks"] == []
    done = _agr_json(store, capsys, *_AGR_QUOTA, "reset", "--bucket", "gemini-weekly",
                     "--at", _agr_wire(20), "--yes")
    assert (done["reset"]["kind"], done["reset"]["resetsAt"]) == ("moved", _agr_wire(1440))
    blocks = _agr_json(store, capsys, *_AGR_QUOTA, "blocks")
    assert blocks["withheld"] == []
    assert [(b["resetAt"], b["segments"][0]["startAt"], b["segments"][0]["endAt"])
            for b in blocks["blocks"]] == [
        (_agr_wire(1440), _agr_wire(20), _agr_wire(1440)),
        (_agr_wire(5760), _agr_wire(5760 - 10080), _agr_wire(20))]
    (window,) = _agr_json(store, capsys, *_AGR_QUOTA, "statusline", "--bucket",
                          "gemini-weekly")["windows"]
    assert window["current"]["usedPercent"] == pytest.approx(7.0)


def test_antigravity_quota_reset_refuses(tmp_path, monkeypatch, capsys):
    """Detects a correction written for a time or an id that names no reset,
    or without the user's yes (#1260). Each refusal says why."""
    store = agr_reference_store(tmp_path, monkeypatch, accounting=False)
    T = _agr_wire
    (counted,) = [row[0] for row in store.resets() if row[1] == "gemini-weekly"]
    weekly = ("--bucket", "gemini-weekly", "--at")
    journal = sorted(Path(store.core.JOURNAL_DIR).glob("*.jsonl"))
    size = [p.stat().st_size for p in journal]
    for argv, why in (
            (("--remove", "aqr:unknown", "--yes"), "no reset"),
            (("--restore", counted, "--yes"), "already"),
            ((*weekly, T(15), "--yes"), T(10)),      # names the nearest reading
            ((*weekly, T(28), "--yes"), counted),    # inside a reset that counts
            ((*weekly, T(-300), "--yes"), "not lower"),
            ((*weekly, T(-600), "--yes"), "first reading"),
            ((*weekly, "2026-12-12", "--yes"), "--at"),
            (("--at", T(10), "--yes"), "--bucket"),
            (("--bucket", "gemini-weekly", "--yes"), "--at"),
            ((*weekly, T(10), "--yes", "--dry-run"), "--dry-run"),
            ((*weekly, T(10), "--yes", "--no-sync"), "--no-sync"),
            (("--remove", counted, "--bucket", "gemini-weekly", "--yes"), "--bucket"),
            ((*weekly, T(10), "--json"), "--yes")):
        assert why in _agr_cli(store, capsys, *_AGR_QUOTA, "reset", *argv, code=2), argv
    assert [p.stat().st_size for p in journal] == size


def test_antigravity_quota_reset_waits_for_the_worker_and_leaves_it_nothing(
        tmp_path, monkeypatch, capsys):
    """Detects a correction written beside a running worker or twice after an
    interruption, and a reading that arrived while the command held the
    worker's lock and that nothing settles afterwards (#1260)."""
    import _cctally_antigravity_resets as AR
    import _lib_antigravity_paths as P
    store = agr_reference_store(tmp_path, monkeypatch, accounting=False)
    data = Path(store.core.APP_DIR)
    base = P.ensure_state_dir(data)
    P.manifest_path(data).parent.mkdir(parents=True, exist_ok=True)
    P.atomic_write_json(P.manifest_path(data), {"state": "committed",
                                                "registration_id": "reg-hand"})
    woken = []
    monkeypatch.setattr(P, "request_worker", lambda *_a, **_kw: woken.append(
        P.lock_held(base / P.QUOTA_LEASE)))
    identity = store.identity("gemini-weekly")
    with closing(store.ns["open_db"]()) as conn:
        (reset,) = [r for r in AR.load_resets(conn, identity)]
    remove = (*_AGR_QUOTA, "reset", "--remove", reset.id, "--yes")

    lease = P.open_lock(base / P.QUOTA_LEASE)
    monkeypatch.setattr(store.AQ, "RESET_LEASE_WAIT_S", .01)
    monkeypatch.setattr(store.AQ, "cli_drain", lambda *_a, **_kw: None)
    try:
        assert P.flock_wait(lease, exclusive=True, timeout_s=0)
        assert "busy" in _agr_cli(store, capsys, *remove, code=3)
    finally:
        os.close(lease)
    assert store.events(_AGR_CORRECTION) == []

    # a run that stopped between writing its correction and applying it
    store.append(AR.correction_op(identity, reset, action="remove", revision=1,
                                  at=agr_at(80)))
    woken.clear()
    late = base / P.SPOOL / "late.json"
    late.write_text("{}")
    assert "already removed" in _agr_cli(store, capsys, *remove, code=2)
    assert len(store.events(_AGR_CORRECTION)) == 1 and woken == [False]
    late.unlink()

    append = store.jr.append_records

    def arrives(records, **kwargs):
        late.write_text("{}")
        return append(records, **kwargs)

    woken.clear()
    monkeypatch.setattr(store.jr, "append_records", arrives)
    _agr_cli(store, capsys, *_AGR_QUOTA, "reset", "--restore", reset.id, "--yes")
    assert [e["payload"]["revision"] for e in store.events(_AGR_CORRECTION)] == [1, 2]
    assert woken == [False]


def test_antigravity_old_resets_are_found_without_a_second_rebuild(tmp_path, monkeypatch):
    """After an upgrade the first cycle finds the resets of the older history.
    The user would get a second full rebuild, and no views until it ends, if
    the next cycle took what that one wrote for a lost journal tail."""
    import _cctally_store as store_state
    store = _AgrStore(tmp_path / "data", monkeypatch)
    # the tail witness exists only behind the account cutover
    monkeypatch.delenv("CCTALLY_TEST_NO_ACCOUNT_BOUND_CUTOVER")
    store.append(*agr_reference_records())
    with monkeypatch.context() as older:  # a release that knew no resets
        older.setattr(store.jr, "_detect_antigravity_resets", lambda *_a, **_k: False)
        store.ingest()
    assert store.ns["main"](["db", "rebuild", "--db", "stats"]) == 0
    assert not store.marked() and not store.events()

    assert store.ingest().consumed == 0
    assert store.marked() and len(store.events()) == 3
    assert store.ingest().consumed == 3
    assert not store_state.journal_tail_recovery_pending()


def test_antigravity_reset_records_are_checked_and_recovered(tmp_path, monkeypatch):
    """Detects a reset filed under another provider or account, and a
    stats.db with a wrong or missing reset that is taken for a good one after
    an interrupted rebuild (#1260)."""
    import copy
    import _cctally_antigravity_resets as AR
    store = _AgrStore(tmp_path / "data", monkeypatch)
    jr = store.jr
    store.append(*agr_receipts(_AGC_HIGH_35))
    store.ingest()
    identity = store.identity("gemini-weekly")
    with closing(store.ns["open_db"]()) as conn:
        (reset,) = AR.load_resets(conn, identity)
    removal = AR.correction_op(identity, reset, action="remove", revision=1, at=agr_at(40))
    (event,) = store.events()
    assert jr.antigravity_semantic_ok(event) and jr.antigravity_semantic_ok(removal)
    for record in (event, removal):
        for key, value in (("source", "codex"), ("provider", "claude"), ("source", None),
                           ("account_key", None), ("account_key", "")):
            wrong = copy.deepcopy(record)
            wrong["payload"][key] = value
            assert not jr.antigravity_semantic_ok(wrong), (record["t"], key, value)
    store.append(removal)
    store.ingest()
    store.rebuild()
    db, hw = Path(store.core.DB_PATH), jr.journal_safe_high_water()
    assert jr.stats_index_matches_journal_prefix(db, hw)
    for table, change in (
            ("antigravity_quota_resets", "prior_percent = 9.0"),
            ("antigravity_quota_reset_corrections", "action = 'restore'")):
        with closing(sqlite3.connect(db)) as raw:
            row = raw.execute(f"SELECT * FROM {table}").fetchone()
            for wrong in (f"UPDATE {table} SET {change}", f"DELETE FROM {table}",
                          f"UPDATE {table} SET reset_id = 'aqr:other'"):
                raw.execute(wrong)
                raw.commit()
                assert not jr.stats_index_matches_journal_prefix(db, hw), wrong
                raw.execute(f"DELETE FROM {table}")
                raw.execute(f"INSERT INTO {table} VALUES ({','.join('?' * len(row))})", row)
                raw.commit()
                assert jr.stats_index_matches_journal_prefix(db, hw), wrong


#: Rule thresholds 50 and 80. Name, steps, and the expected ``{(segment,
#: threshold): disposition}``: segment 0 is ``""``, the others are named by
#: the minute their reset took effect. A step is a reading ``(minute,
#: used[, reset minute[, gate]])`` or a correction ``(action, minute)``.
_AGR_ALERT_BASE = [(-10, 1.0), (0, 52.0), (5, 51.0), (10, 0.0), (20, .1), (30, .2)]
_AGR_ALERTED = {("", 50): "alerted"}
_AGR_ALERT_CASES = [
    ("a threshold again after a reset", [*_AGR_ALERT_BASE, (200, 53.0), (210, 54.0)],
     {**_AGR_ALERTED, (10, 50): "alerted"}),
    ("the capture that proves the reset arrives last",
     [*_AGR_ALERT_BASE[:-1], (200, 53.0), (210, 54.0), _AGR_ALERT_BASE[-1]],
     {**_AGR_ALERTED, (10, 50): "alerted"}),
    ("the capture that supports the percent arrives last",
     [*_AGR_ALERT_BASE, (200, 51.5), (210, 51.8)],
     {**_AGR_ALERTED, (10, 50): "alerted"}),
    ("alerts off while the threshold was crossed",
     [*_AGR_ALERT_BASE, (200, 53.0, 10080, "off"), (210, 54.0, 10080, "off"), (220, 55.0),
      (230, 81.0)],
     {**_AGR_ALERTED, (10, 50): "suppressed_backfill", (10, 80): "alerted"}),
    ("the reset is removed before the threshold",
     [*_AGR_ALERT_BASE, ("remove", 10), (200, 53.0), (210, 54.0)], _AGR_ALERTED),
    ("a reset added by hand after the threshold",
     [_AGR_ALERT_BASE[0], (0, 52.0), *_AGR_ALERT_BASE[3:], (200, 53.0), (210, 54.0),
      ("add", 10), (220, 55.0)],
     {**_AGR_ALERTED, (10, 50): "suppressed_backfill"}),
    ("a correction just after the threshold",
     [*_AGR_ALERT_BASE, (200, 53.0), ("remove", 10), ("restore", 10), (210, 54.0)],
     {**_AGR_ALERTED, (10, 50): "alerted"}),
    ("a removal brings out a second reset",
     [*_AGR_ALERT_BASE, (60, 53.0), (80, 51.0), (100, 0.0), (110, .1), (120, .2),
      (240, 54.0), (250, 55.0), ("remove", 10), (260, 56.0)],
     {**_AGR_ALERTED, (10, 50): "alerted", (100, 50): "suppressed_backfill"}),
    ("a changed reset time",
     [*_AGR_ALERT_BASE[:3], (10, 0.0, 14400), (20, .1, 14400), (30, .2, 14400),
      (200, 53.0, 14400), (210, 54.0, 14400)],
     {**_AGR_ALERTED, (10, 50): "alerted"}),
]


class _AgrAlerts(_AgrStore):
    """A store whose receipts carry alert gates, settled as the worker does."""

    NOW = agr_at(400)

    def __init__(self, base, monkeypatch, *, ns=None):
        super().__init__(base, monkeypatch, ns=ns)
        import _cctally_alerts
        import _cctally_antigravity_resets as AR
        import _lib_antigravity_paths as P
        import _lib_antigravity_quota as Q
        self.AR, self.P = AR, P
        self.data = Path(self.core.APP_DIR)
        config = {"alerts": {"enabled": True, "quota": {
            "enabled": True, "actual_thresholds": [50, 80]}}}
        (self.data / "config.json").write_text(json.dumps(config), encoding="utf-8")
        P.ensure_state_dir(self.data)
        self.rules = Q.extract_alert_rules(config)
        self.sent: list = []
        monkeypatch.setattr(_cctally_alerts, "_dispatch_alert_notification",
                            self.sent.append)
        self.nonce = 0
        self.known: "dict[int, object]" = {}

    def record(self, step) -> dict:
        self.nonce += 1
        if isinstance(step[0], str):
            return self.correction(*step)
        minute, used = step[:2]
        reset = step[2] if len(step) > 2 else 10080
        gate = step[3] if len(step) > 3 else "on"
        return agc_obs(captured=agr_at(minute), nonce=3000 + self.nonce,
                       resets={"gemini-weekly": agr_at(reset)},
                       used={"gemini-weekly": used}, alert_gates=gate,
                       alert_rules=self.rules if gate == "on" else None)

    def correction(self, action, minute) -> dict:
        identity = self.identity("gemini-weekly")
        with closing(self.ns["open_db"]()) as conn:
            at = [r for r in self.AR.load_resets(conn, identity)
                  if r.effective_at == agr_at(minute)]
            if at:
                (reset,) = at
            else:  # as the command builds one, from two stored readings
                (component,) = self.AQ.antigravity_components(conn, identity, self.NOW)
                readings = self.AQ.component_readings(conn, component, self.NOW)
                index = next(i for i, r in enumerate(readings)
                             if r.captured_at == agr_at(minute))
                prior, first = readings[index - 1], readings[index]
                import _lib_antigravity_resets as R
                reset = R.Reset(
                    self.AR.reset_id(identity, first.receipt_id), R.ZERO, first.captured_at,
                    first.raw_reset, None, prior.receipt_id, prior.captured_at,
                    prior.used_percent, prior.used_percent, first.receipt_id,
                    first.used_percent, None, None)
        return self.AR.correction_op(identity, reset, action=action,
                                     revision=reset.revision + 1, at=agr_at(300))

    def settle(self, *, now=None):
        """One pass over everything that is folded and not yet settled."""
        with closing(self.ns["open_db"]()) as conn:
            settled = self.P.coordinate(self.P.read_state(self.data).get("settled_through"))
            applied = self.jr._read_cursor(conn)
            records = self.AQ._settle_records(conn, settled, applied)
            return self.AQ.settle_quota(conn, self.data, records, now=now or self.NOW)

    def rows(self) -> dict:
        names = {"": ""}
        for bucket in {row[0] for row in self.terminals()}:
            with closing(self.ns["open_db"]()) as conn:
                names.update({r.id: agr_minute(r.effective_at) for r in
                              self.AR.load_resets(conn, self.identity(bucket))})
        return {(names[key], threshold): disposition
                for _slot, _reset, key, threshold, disposition, _used in self.terminals()}


@pytest.mark.parametrize("name, steps, expected", _AGR_ALERT_CASES,
                         ids=[case[0] for case in _AGR_ALERT_CASES])
def test_antigravity_alerts_once_per_segment(tmp_path, monkeypatch, name, steps, expected):
    """Detects a threshold alert that is missing after a reset, sent twice,
    or sent for something old, and one that depends on how many receipts the
    worker settled at once (#1260)."""
    ns = load_script()
    settled = {}
    for size in (1, 2, len(steps)):
        world = _AgrAlerts(tmp_path / f"by-{size}", monkeypatch, ns=ns)
        for start in range(0, len(steps), size):
            for step in steps[start:start + size]:
                # a correction names a reset that must be stored by then
                world.append(world.record(step))
                world.ingest()
            assert world.settle().blocked_by is None
        settled[size] = world.terminals()
        assert world.rows() == expected, size
        delivered = [p["id"] for p in world.sent]
        assert len(delivered) == len(set(delivered)) == sum(
            1 for disposition in expected.values() if disposition == "alerted"), size
        assert world.settle().claimed == 0 and len(world.sent) == len(delivered)
    assert settled[1] == settled[2] == settled[len(steps)]


def test_antigravity_alerts_after_upgrade_and_rebuild(tmp_path, monkeypatch):
    """Detects a burst of old alerts after an upgrade or a rebuild of
    stats.db, a reset that hides a new one, an alert decided before the
    resets were looked for, and an alert whose identifiers changed for a user
    without any reset (#1260)."""
    world = _AgrAlerts(tmp_path / "data", monkeypatch)
    AQ, AR = world.AQ, world.AR
    # what the previous version left: receipts, one row, everything settled
    steps = [*_AGR_ALERT_BASE, (200, 53.0), (210, 54.0)]
    receipts = [world.record(step) for step in steps]
    world.append(*receipts)
    with monkeypatch.context() as patch:
        patch.setattr(AR, "evaluate_all", lambda ctx: 0)
        world.ingest()
        identity = world.identity("gemini-weekly")
        with closing(world.ns["open_db"]()) as conn:
            (component,) = AQ.antigravity_components(conn, identity, world.NOW)
            reading = AQ.component_readings(conn, component, world.NOW)[1]
        import _lib_antigravity_quota as Q
        fingerprint, _thresholds = AQ._resolved_rules(
            {}, identity, json.dumps(world.rules, sort_keys=True, separators=(",", ":")))
        world.append(AQ._arming_record(identity, fingerprint, agr_at(-10)),
                     AQ._terminal_record(identity, component, 50, "alerted", reading,
                                         agr_at(1)))
        world.ingest()
        with closing(world.ns["open_db"]()) as conn:
            cursor = world.jr._read_cursor(conn)
        AQ._update_state(world.data,
                         lambda state: {**state, "settled_through": list(cursor)})
        assert not world.marked()
        world.append(world.record((220, 55.0)))
        world.ingest()
        # nothing is decided before the resets were looked for
        with closing(world.ns["open_db"]()) as conn:
            assert AR.resets_pending(conn)
        outcome = world.settle()
        assert (outcome.settled_through, outcome.claimed) == (None, 0)
        state = world.P.read_state(world.data)
        assert world.P.coordinate(state["settled_through"]) == tuple(cursor)
    world.ingest()
    assert world.settle().blocked_by is None
    assert world.rows() == {("", 50): "alerted", (10, 50): "suppressed_backfill"}
    world.append(world.record((230, 81.0)))
    world.ingest()
    world.settle()
    rows = {("", 50): "alerted", (10, 50): "suppressed_backfill", (10, 80): "alerted"}
    assert world.rows() == rows
    (sent,) = world.sent
    ((key, *_rest),) = [r for r in world.resets() if len(r) > 4]
    assert sent["segment_key"] == key and sent["id"].endswith(":80:" + key)
    assert sent["alert_window_key"].endswith("#" + key)
    assert sent["next_command"].endswith("--segment 1")
    import _lib_alert_scope
    scope = _lib_alert_scope.derive_alert_scope(
        sent["axis"], sent["context"], sent["account_key"])
    assert (scope.window_start, scope.window_end) == (agr_at(10), agr_at(10080))
    # a rebuild between two passes decides nothing again
    world.rebuild()
    world.append(world.record((240, 82.0)))
    world.ingest()
    world.settle()
    assert world.rows() == rows and len(world.sent) == 1

    # identifiers without a segment are the ones already sent (689b17c34)
    plain = ("profile-literal", "acct-literal", "gemini-weekly")
    anchor = dt.datetime(2026, 12, 19, 10, tzinfo=AGQ_UTC)
    now = dt.datetime(2026, 12, 12, 14, tzinfo=AGQ_UTC)
    cycle = AQ.AntigravityCycle(plain, 10080, anchor, anchor, (anchor,), True, None, ())
    record = AQ._terminal_record(plain, cycle, 50, "alerted", AQ.AntigravityReading(
        "agq1-x", now, 52.0, anchor), now)
    assert record["id"] == ("qte:antigravity:profile-literal:acct-literal:gemini:"
                            "gemini-weekly:10080:2026-12-19T10:00:00.000Z:50")
    assert "segment_key" not in record["payload"]
    payload = AQ.antigravity_quota_alert_payload(
        profile_key=plain[0], account_key=plain[1], bucket_id=plain[2], anchor=anchor,
        threshold=50, used_percent=52.0, next_command="next", now=now)
    assert payload["id"] == ("quota:antigravity:profile-literal:acct-literal:gemini:"
                             "gemini-weekly:10080:2026-12-19T10:00:00Z:50")
    assert payload["alert_window_key"] == (
        "antigravity:gemini-weekly@2026-12-19T10:00:00Z")
    assert not any(k.startswith("segment") for k in (*payload, *payload["context"]))


def test_antigravity_threshold_rows_survive_the_old_store_upgrade(tmp_path, monkeypatch):
    """Detects an old stats.db whose upgrade in place loses the record of an
    alert, so that it is sent again, or that cannot store a second alert of
    the same threshold after a reset (#1260)."""
    from conftest import load_script, redirect_paths
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "old")
    import _cctally_core as core
    import _cctally_journal as jr
    with closing(ns["open_db"]()) as conn:
        fresh = dict(conn.execute(
            "SELECT name, sql FROM sqlite_schema WHERE tbl_name = 'quota_threshold_events' "
            "AND sql IS NOT NULL"))
    assert "segment_key" in fresh["quota_threshold_events"].split("UNIQUE")[1]
    with closing(sqlite3.connect(core.DB_PATH)) as raw:
        raw.row_factory = sqlite3.Row
        columns = [r["name"] for r in raw.execute(
            "PRAGMA table_info(quota_threshold_events)") if r["name"] != "segment_key"]
        old = re.sub(r"\n\s*segment_key\s+TEXT\s+NOT NULL DEFAULT '',", "",
                     fresh["quota_threshold_events"])
        old = re.sub(r",\s*segment_key\)", ")", old)
        assert "segment_key" not in old
        raw.execute("DROP TABLE quota_threshold_events")
        raw.execute(old)
        for source in ("codex", "antigravity"):
            row = {"source": source, "source_root_key": "root", "logical_limit_key": "lim",
                   "observed_slot": "slot", "window_minutes": 10080,
                   "resets_at_utc": "2026-12-14T00:00:00Z", "threshold": 90,
                   "qualifying_kind": "actual", "qualifying_percent": 91.0,
                   "severity": "warn", "created_at_utc": "2026-12-12T09:00:00Z",
                   "disposition": "alerted", "alerted_at": "2026-12-12T09:00:00Z",
                   "account_key": "acct"}
            raw.execute("INSERT INTO quota_threshold_events (%s) VALUES (%s)" % (
                ", ".join(row), ", ".join("?" * len(row))), tuple(row.values()))
        raw.execute("PRAGMA user_version = 13")
        # The last release's own first-open work is done and marked so.
        raw.execute("UPDATE stats_open_fixups SET version = 4")
        raw.commit()
        before = [tuple(r) for r in raw.execute(
            "SELECT %s FROM quota_threshold_events ORDER BY id" % ", ".join(columns))]
    for _open in range(2):
        with closing(ns["open_db"]()) as conn:
            after = [tuple(r) for r in conn.execute(
                "SELECT %s FROM quota_threshold_events ORDER BY id" % ", ".join(columns))]
            assert after == before
            assert dict(conn.execute(
                "SELECT name, sql FROM sqlite_schema WHERE tbl_name = "
                "'quota_threshold_events' AND sql IS NOT NULL")) == fresh
    # the upgraded table takes one row per segment, and Codex's upsert its key
    with closing(ns["open_db"]()) as conn:
        columns_of = ("source", "source_root_key", "logical_limit_key", "observed_slot",
                      "window_minutes", "resets_at_utc", "threshold", "qualifying_kind",
                      "qualifying_percent", "severity", "created_at_utc", "disposition",
                      "alerted_at", "account_key")
        for source, key, disposition in (("antigravity", "aqr:x", "alerted"),
                                         ("codex", None, "suppressed_backfill")):
            payload = dict(zip(columns_of, conn.execute(
                "SELECT %s FROM quota_threshold_events WHERE source = ? LIMIT 1"
                % ", ".join(columns_of), (source,)).fetchone()))
            payload["disposition"] = disposition
            if key:
                payload["segment_key"] = key
            jr._apply_quota_threshold_event(conn, {"payload": payload})
        assert [tuple(r) for r in conn.execute(
            "SELECT source, segment_key, disposition FROM quota_threshold_events "
            "ORDER BY source, segment_key")] == [
            ("antigravity", "", "alerted"), ("antigravity", "aqr:x", "alerted"),
            ("codex", "", "suppressed_backfill")]


#: Name, readings ``(minute, used[, reset minute])``, as-of minute and the
#: forecast: status, current, rate, projection, span, samples and confidence,
#: or the reason it is withheld. Minutes count from the window's start.
_AGC_FORECAST_CREDIT = [(60, 3.0), (65, 2.9), (70, 0.0), (80, .1), (90, .2)]
_AGC_FORECAST_LATE_END = [(*row, 310) for row in _AGC_FORECAST_CREDIT]
_AGC_FORECAST_CASES = [
    ("a credit inside the last run", _AGC_FORECAST_CREDIT + [(100, 3.4), (110, 4.0)], 110,
     ("ok", 4.0, 6.0, 23.0, 2400, 4, "medium")),
    ("a credit before a long gap", _AGC_FORECAST_CREDIT + [(130, 3.4), (140, 4.0)], 140,
     ("ok", 4.0, 24 / 7, 92 / 7, 4200, 1, "low")),
    ("two credits",
     [(10, 3.0), (15, 2.9), (20, 0.0), (30, .1), (40, .2), (145, 4.0), (150, 3.9),
      (160, 0.0), (170, .1), (180, .2), (190, 4.4), (200, 5.0)], 200,
     ("ok", 5.0, 7.5, 17.5, 2400, 4, "medium")),
    ("a reset to a value above 1%",
     [(60, 90.0), (65, 89.0), (70, 20.8), (80, 20.9), (90, 21.0), (110, 22.0), (129, 22.7),
      (130, 22.8)], 130,
     ("ok", 22.8, 2.0, 22.8 + 2 * 170 / 60, 3600, 5, "medium")),
    ("a credit just before the reset",
     [(270, 3.0), (275, 2.9), (280, 0.0), (288, .1), (297, .2)], 298,
     ("ok", .2, 2 / 3, 2 / 9, 1080, 2, "low")),
    ("a rollover",
     _AGC_FORECAST_CREDIT + [(100, 1.0), (110, 2.0), (310, 1.0, 600), (320, 2.0, 600)], 320,
     ("ok", 2.0, 6.0, 30.0, 1200, 1, "low")),
    ("too few readings",
     [(50, 2.0), (60, 3.0), (65, 2.9), (70, 0.0), (80, 0.0), (90, 0.0)], 95,
     ("insufficient-history", 0.0, None, None, 0, 0, None)),
    ("a credit not yet recognised",
     [(50, 2.0), (60, 3.0), (65, 2.9), (70, 0.0), (80, .1)], 80,
     ("ok", .1, .075, .375, 4800, 2, "medium")),
    ("before the latest reading's own reset",
     _AGC_FORECAST_LATE_END + [(290, 50.0, 310), (299, 60.0, 300)], 299,
     ("ok", 60.0, 60 / (229 / 60), 60 + 60 / (229 / 60) * 11 / 60, 13740, 1, "low")),
    ("at that reset", _AGC_FORECAST_LATE_END + [(290, 50.0, 310), (299, 60.0, 300)], 300,
     "cycle_ended"),
    ("an expired reading as the only step",
     _AGC_FORECAST_LATE_END + [(295, 96.0, 310), (300, 97.0, 300), (305, 96.0, 310)], 305,
     ("insufficient-history", 96.0, None, None, 0, 0, None)),
    ("that reset without a credit", [(280, 50.0, 310), (299, 60.0, 300)], 300,
     ("ok", 60.0, 60 / (290 / 60), 60 + 60 / (290 / 60) * 10 / 60, 17400, 1, "low")),
]


def test_antigravity_forecast_after_credit(tmp_path, monkeypatch):
    """Detects a forecast that is too low after a credit, one that a credit
    in another window changes, one shown for a window that has ended (#1256),
    and one that counts the percent a segment opened with as new use
    (#1260)."""
    import _cctally_antigravity_quota as AQ

    def at(minute):
        return AGC_R + dt.timedelta(minutes=minute - 300)

    store = _AgcStore(tmp_path, monkeypatch)
    wrong = {}
    try:
        for n, (name, readings, as_of_minute, expected) in enumerate(_AGC_FORECAST_CASES, 1):
            root, profile_key = _agc_profile(n)
            for row in readings:
                reset = row[2] if len(row) > 2 else 300
                store.add(root, at(row[0]), {"gemini-5h": (at(reset), row[1])})
            (account,) = store.conn.execute(
                "SELECT DISTINCT account_key FROM antigravity_quota_readings").fetchone()
            store.evaluate()
            ident = AQ.QuotaIdentity(profile_key, account, "gemini-5h")
            as_of = at(as_of_minute)
            found, got = AQ.identity_forecast(
                store.conn, AQ.identity_status(store.conn, ident, as_of), as_of)
            if found is not None:
                got = (found.status, found.current_percent, found.rate_percent_per_hour,
                       found.projected_percent, found.sample_span_seconds,
                       found.sample_count, found.confidence)
            if got != pytest.approx(expected):
                wrong[name] = (got, expected)
    finally:
        store.close()
    assert not wrong, "\n".join(f"{name}: {pair}" for name, pair in wrong.items())


def test_antigravity_reset_cycles_on_read(tmp_path, monkeypatch):
    """#1145 S2 §8 F17 cycles (spec §6.7). Detects: a 600 s jitter splitting
    one physical window or a 601 s gap merging two; a late bridge leaving two
    cycles (or re-anchoring the first); an anchor that depends on fold
    order; a real rollover merged into one cycle; an overlapping or
    over-long component rendered as a credible cycle (blocks, forecast or a
    breakdown for it); a crossing captured after the anchor but before its
    raw reset dropped from its cycle; an as-of read that later evidence
    changes; a forecast extrapolated across an interior gap; an
    `--reset-at` link printed before a bridge no longer resolving; and
    (amendment A1) a millisecond reset gap of 600.001 s merged, a neighbour
    anchor exactly ``duration − tolerance`` away made ambiguous or one a
    millisecond closer left credible, and credibility that ignores a
    neighbour outside a selection (the selector, forecast and settlement
    read only part of an identity's components). And (#1253) one identity's
    or window's credit shown in another, or in a view from before it was
    confirmed."""
    import _cctally_antigravity_quota as AQ
    import _lib_antigravity_quota as Q
    m = dt.timedelta(minutes=1)
    s = dt.timedelta(seconds=1)
    hour = dt.timedelta(hours=1)
    store = _AgcStore(tmp_path, monkeypatch)
    conn = store.conn
    acct = None
    try:
        def ident(profile_key, bucket="gemini-5h"):
            return (profile_key, acct, bucket)

        def shape(cycles):
            return [(c.anchor, c.end, tuple(c.members), c.credible, c.reason,
                     tuple((r.receipt_id, r.used_percent) for r in c.readings))
                    for c in cycles]

        # ── 600 s inclusive vs 601 s ─────────────────────────────────────
        root1, p1 = _agc_profile(1)
        first = store.add(root1, AGC_T0, {"gemini-5h": (AGC_R, 10.0)})
        acct = first["account_key"]
        store.add(root1, AGC_T0 + m, {"gemini-5h": (AGC_R + 600 * s, 12.0)})
        root2, p2 = _agc_profile(2)
        store.add(root2, AGC_T0, {"gemini-5h": (AGC_R, 10.0)})
        store.add(root2, AGC_T0 + m, {"gemini-5h": (AGC_R + 601 * s, 12.0)})
        as_of = AGC_T0 + 5 * m
        one = AQ.antigravity_cycles(conn, ident(p1), as_of)
        assert [(c.anchor, c.end, c.credible) for c in one] == [
            (AGC_R, AGC_R + 600 * s, True)]
        two = AQ.antigravity_cycles(conn, ident(p2), as_of)
        assert [(c.anchor, c.credible, c.reason) for c in two] == [
            (AGC_R, False, "reset_ambiguous"),
            (AGC_R + 601 * s, False, "reset_ambiguous")]

        # ── a late bridge after a crossing; the as-of cut before it; old links
        root3, p3 = _agc_profile(3)
        bridge_receipts = [
            (AGC_T0, AGC_R, 10.0),
            (AGC_T0 + 10 * m, AGC_R + 900 * s, 20.0),
            (AGC_T0 + 20 * m, AGC_R + 450 * s, 30.0),
        ]
        for captured, reset, used in bridge_receipts:
            store.add(root3, captured, {"gemini-5h": (reset, used)})
        before = AQ.antigravity_cycles(conn, ident(p3), AGC_T0 + 15 * m)
        assert [(c.anchor, c.credible) for c in before] == [
            (AGC_R, False), (AGC_R + 900 * s, False)]
        after = AQ.antigravity_cycles(conn, ident(p3), AGC_T0 + 25 * m)
        assert [(c.anchor, c.end, tuple(c.members), c.credible) for c in after] == [
            (AGC_R, AGC_R + 900 * s,
             (AGC_R, AGC_R + 450 * s, AGC_R + 900 * s), True)]
        assert [round(r.used_percent, 6) for r in after[0].readings] == [10.0, 20.0, 30.0]
        # the link printed for the second pre-bridge cycle selects the merged one
        for selector in (AGC_R + 900 * s, AGC_R, AGC_R + 300 * s):
            assert AQ.resolve_reset_selector(after, selector) is after[0]
        missing = AQ.resolve_reset_selector(after, AGC_R + 5 * hour)
        assert isinstance(missing, AQ.SelectorError)
        assert missing.code == "reset_not_found"
        # the same as-of read stays the same after later evidence
        assert shape(AQ.antigravity_cycles(conn, ident(p3), AGC_T0 + 15 * m)) == (
            shape(before))

        # ── reversed fold order: the anchor is the first sighting ─────────
        root4, p4 = _agc_profile(4)
        for captured, reset, used in reversed(bridge_receipts):
            store.add(root4, captured, {"gemini-5h": (reset, used)})
        rev = AQ.antigravity_cycles(conn, ident(p4), AGC_T0 + 25 * m)
        assert [(c.anchor, c.end, tuple(c.members), c.credible) for c in rev] == [
            (c.anchor, c.end, tuple(c.members), c.credible) for c in after]

        # ── a real rollover: two credible cycles ─────────────────────────
        root5, p5 = _agc_profile(5)
        store.add(root5, AGC_T0, {"gemini-5h": (AGC_R, 10.0)})
        store.add(root5, AGC_T0 + 30 * m, {"gemini-5h": (AGC_R, 40.0)})
        nxt = AGC_R + 5 * hour
        store.add(root5, AGC_R + m, {"gemini-5h": (nxt, 2.0)})
        store.add(root5, AGC_R + 10 * m, {"gemini-5h": (nxt + 20 * s, 9.0)})
        roll = AQ.antigravity_cycles(conn, ident(p5), AGC_R + 20 * m)
        assert [(c.anchor, c.start, c.credible) for c in roll] == [
            (AGC_R, AGC_R - 5 * hour, True), (nxt, AGC_R, True)]
        at = AGC_R + 20 * m
        blocks, withheld = AQ.identity_blocks(conn, ident(p5), at)
        assert [b.component.anchor for b in blocks] == [AGC_R, nxt] and not withheld
        forecast, why = AQ.identity_forecast(
            conn, AQ.identity_status(conn, AQ.QuotaIdentity(*ident(p5)), at), at)
        assert forecast.status == "ok" and why is None

        # ── an overlapping and an over-long component are withheld ───────
        root6, p6 = _agc_profile(6)
        store.add(root6, AGC_T0, {"gemini-5h": (AGC_R, 10.0)})
        store.add(root6, AGC_T0 + 5 * m, {"gemini-5h": (AGC_R + 2 * hour, 20.0)})
        root7, p7 = _agc_profile(7)
        for k in range(30):  # a chain spanning exactly duration − tolerance
            store.add(root7, AGC_T0 + k * m,
                      {"gemini-5h": (AGC_R + k * 600 * s, 10.0 + k)})
        as_of = AGC_T0 + 40 * m
        for p, count in ((p6, 2), (p7, 1)):
            cycles = AQ.antigravity_cycles(conn, ident(p), as_of)
            assert len(cycles) == count
            assert all(not c.credible and c.reason == "reset_ambiguous"
                       for c in cycles)
            blocks, withheld = AQ.identity_blocks(conn, ident(p), as_of)
            assert blocks == [] and len(withheld) == count
            forecast, why = AQ.identity_forecast(
                conn, AQ.identity_status(conn, AQ.QuotaIdentity(*ident(p)), as_of),
                as_of)
            assert forecast is None and why == "reset_ambiguous"
            assert AQ.history_points(conn, ident(p), as_of)
            sel = AQ.resolve_reset_selector(cycles, AGC_R)
            assert isinstance(sel, AQ.SelectorError)
            assert sel.code == "reset_ambiguous"
            # the indexed selector sees the neighbour outside its selection
            sel = AQ.select_reset_cycle(conn, ident(p), as_of, AGC_R)
            assert isinstance(sel, AQ.SelectorError)
            assert sel.code == "reset_ambiguous"
            assert AQ.live_cycles(conn, ident(p), horizon=as_of,
                                  now=AGC_T0 + 39 * m) == []

        # ── a crossing captured after the anchor, before its raw reset ───
        root8, p8 = _agc_profile(8)
        store.add(root8, AGC_T0, {"gemini-5h": (AGC_R, 10.0)})
        late = store.add(root8, AGC_R + 5 * m,
                         {"gemini-5h": (AGC_R + 600 * s, 50.0)})
        (cyc,) = AQ.antigravity_cycles(conn, ident(p8), AGC_R + 6 * m)
        assert cyc.anchor == AGC_R and cyc.end == AGC_R + 600 * s
        assert cyc.credible
        assert [r.receipt_id for r in cyc.readings][-1] == late["receipt_id"]
        crossing = {c.percent: c.reading.receipt_id for c in
                    AQ.window_view(conn, cyc, AGC_R + 6 * m).walk.crossings}
        assert crossing[50] == late["receipt_id"]
        assert crossing[10] != late["receipt_id"]

        # ── a credit beside another profile, account, bucket and window ───
        root11, p11 = _agc_profile(11)
        root12, p12 = _agc_profile(12)
        week = AGC_T0 + 72 * hour
        after = week + 168 * hour
        alpha, beta = "alpha@example.invalid", "beta@example.invalid"
        rows = [(root11, "gemini-weekly", alpha, offset, week, used)
                for offset, used in ((0, 1.2), (5, 1.15), (10, 0.0), (20, 0.01),
                                     (30, 0.02), (40, 1.1), (41, 1.15))]
        rows += [(root12, "gemini-weekly", alpha, 5, week, 2.3),
                 (root12, "gemini-weekly", alpha, 25, week, 0.0),
                 (root11, "gemini-weekly", beta, 6, week, 1.5),
                 (root11, "gemini-weekly", beta, 26, week, 0.0),
                 (root11, "gemini-5h", alpha, 7, AGC_R, 1.4),
                 (root11, "gemini-5h", alpha, 27, AGC_R, 0.0)]
        rows += [(root11, "gemini-weekly", alpha, 72 * 60 + offset,
                  after, used) for offset, used in ((1, 0.0), (11, 0.0), (21, 0.01))]
        account_of = {}
        for root, bucket, email, offset, reset, used in rows:
            account_of[email] = store.add(
                root, AGC_T0 + offset * m, {bucket: (reset, used)},
                email=email)["account_key"]
        store.evaluate()

        def progress(identity, cut):
            return [([(c.percent, c.segment, (c.reading.captured_at - AGC_T0) // m)
                      for c in found.crossings],
                     [(round(r.prior_percent, 6), round(r.first_percent, 6),
                       (r.effective_at - AGC_T0) // m)
                      for r in (segment.reset for segment in found.segments[1:])])
                    for found in (AQ.window_view(conn, cycle, cut).walk for cycle in
                                  AQ.antigravity_cycles(conn, identity, cut))]

        credited = ident(p11, "gemini-weekly")
        early, late_cut = AGC_T0 + 27 * m, week + 30 * m
        assert progress(credited, early) == [([(1, 0, 0)], [])]
        assert progress(credited, late_cut) == [
            ([(1, 0, 0), (1, 1, 40)], [(1.15, 0.0, 10)]), ([], [])]
        for identity, crossed in (
                (ident(p12, "gemini-weekly"), [(1, 0, 5), (2, 0, 5)]),
                ((p11, account_of[beta], "gemini-weekly"), [(1, 0, 6)]),
                (ident(p11), [(1, 0, 7)])):
            for cut in (early, late_cut):
                assert progress(identity, cut) == [(crossed, [])], (identity, cut)

        # ── an interior gap withholds the extrapolation; future evidence ─
        root9, p9 = _agc_profile(9)
        root10, p10 = _agc_profile(10)
        for offset, used in ((0, 5.0), (10, 10.0), (20, 15.0), (60, 20.0)):
            store.add(root9, AGC_T0 + offset * m, {"gemini-5h": (AGC_R, used)})
        for offset, used in ((0, 5.0), (10, 10.0), (20, 15.0), (40, 18.0),
                             (60, 20.0)):
            store.add(root10, AGC_T0 + offset * m, {"gemini-5h": (AGC_R, used)})
        as_of = AGC_T0 + 62 * m
        def forecast_of(profile_key, bucket="gemini-5h"):
            status = AQ.identity_status(
                conn, AQ.QuotaIdentity(*ident(profile_key, bucket)), as_of)
            return AQ.identity_forecast(conn, status, as_of)

        (gap, _why), (cont, _why2) = forecast_of(p9), forecast_of(p10)
        assert cont.status == "ok" and cont.sample_count >= 3
        assert gap.status == "insufficient-history"
        assert gap.projected_percent is None

        def every_projection(profile_key):
            out = []
            for bucket in Q.BUCKET_IDS:
                identity = ident(profile_key, bucket)
                out.append((
                    AQ.identity_status(conn, AQ.QuotaIdentity(*identity), as_of),
                    forecast_of(profile_key, bucket),
                    AQ.identity_blocks(conn, identity, as_of),
                    AQ.history_points(conn, identity, as_of),
                    AQ.report_components(conn, identity, as_of, 4),
                    AQ.antigravity_cycles(conn, identity, as_of)))
            return out

        frozen = every_projection(p9)
        store.add(root9, AGC_T0 + 70 * m, {"gemini-5h": (AGC_R, 99.0),
                                           "gemini-weekly": (AGC_R + 72 * hour, 1.0)})
        assert every_projection(p9) == frozen

        # ── millisecond boundaries (amendment A1) ────────────────────────
        ms = dt.timedelta(milliseconds=1)
        limit = 5 * hour - 600 * s

        def at_ms(reset, used):
            return {"gemini-5h": {"remaining_fraction": round(1 - used / 100, 6),
                                  "reset_time": Q.format_utc_ms(reset)}}

        shapes = {}
        for n, (second, third) in enumerate((
                (AGC_R + 600 * s, None),             # 600.000 s: one component
                (AGC_R + 600 * s + ms, None),        # 600.001 s: two
                (AGC_R + limit, None),               # neighbour exactly at the limit
                (AGC_R + limit - ms, None),          # a millisecond closer
                (AGC_R + limit, AGC_R + limit + 600 * s + ms))):
            root, pk = _agc_profile(20 + n)
            store.add(root, AGC_T0, {}, extra=at_ms(AGC_R, 10.0))
            store.add(root, AGC_T0 + m, {}, extra=at_ms(second, 20.0))
            if third is not None:
                store.add(root, AGC_T0 + 2 * m, {}, extra=at_ms(third, 30.0))
            cut = AGC_T0 + 5 * m
            shapes[n] = [(c.anchor, c.credible)
                         for c in AQ.antigravity_cycles(conn, ident(pk), cut)]
            first_only = AQ.select_reset_cycle(conn, ident(pk), cut, AGC_R)
            shapes[n].append(isinstance(first_only, AQ.SelectorError))
        assert shapes[0] == [(AGC_R, True), False]
        assert shapes[1] == [(AGC_R, False), (AGC_R + 600 * s + ms, False), True]
        assert shapes[2] == [(AGC_R, True), (AGC_R + limit, True), False]
        assert shapes[3] == [(AGC_R, False), (AGC_R + limit - ms, False), True]
        # the third reading's component is more than the tolerance away from
        # the second, and closer than the limit: it makes the second (outside
        # a selection of the first) ambiguous, never the first
        assert shapes[4] == [(AGC_R, True), (AGC_R + limit, False),
                             (AGC_R + limit + 600 * s + ms, False), False]
    finally:
        store.close()


# ── #1145 S2 amendment A1: the derived cache against the raw derivation ────

def _agv_receipt(profile_root, captured, buckets, nonce):
    """A receipt whose buckets carry millisecond raw resets: ``buckets``
    maps a bucket to ``(reset, used)``."""
    import _lib_antigravity_quota as Q
    extra = {b: {"remaining_fraction": round(1.0 - used / 100.0, 6),
                 "reset_time": Q.format_utc_ms(reset)}
             for b, (reset, used) in buckets.items()}
    return agc_obs(captured=captured, resets={}, used={}, extra=extra,
                   nonce=nonce, profile_root=profile_root)


def _agv_raw_cycles(conn, identity, as_of):
    """The pre-amendment read, kept as an independent oracle: every usable
    reading behind the cut, each distinct raw reset added to the shared
    ``ResetAnchorComponents`` with its first sighting as the order key, and
    credibility over every component."""
    import _cctally_antigravity_quota as AQ
    import _lib_antigravity_quota as Q
    import _lib_quota
    profile_key, account_key, bucket_id = identity
    minutes = Q.BUCKETS[bucket_id][1]
    rows = conn.execute(
        "SELECT receipt_id, captured_at_utc, used_percent, resets_at_utc "
        "FROM antigravity_quota_readings WHERE profile_key = ? "
        "AND account_key = ? AND bucket_id = ? AND state = 'usable' "
        "AND captured_at_utc <= ? ORDER BY captured_at_utc, receipt_id",
        (profile_key, account_key, bucket_id, Q.format_utc_ms(as_of))).fetchall()
    first = {}
    for rid, captured, _used, reset in rows:
        first.setdefault(reset, captured + "\0" + rid)
    components = _lib_quota.ResetAnchorComponents(tolerance_seconds=600)
    for reset, key in first.items():
        components.add(Q.parse_utc(reset), order_key=(key, 0, 0))
    members, readings = {}, {}
    for raw in components:
        members.setdefault(components.canonical(raw), []).append(raw)
    for rid, captured, used, reset in rows:
        raw = Q.parse_utc(reset)
        readings.setdefault(components.canonical(raw), []).append(
            AQ.AntigravityReading(rid, Q.parse_utc(captured), float(used), raw))
    limit = minutes * 60 - 600
    anchors = sorted(members)
    ambiguous = set()
    for i, anchor in enumerate(anchors):
        if (max(members[anchor]) - min(members[anchor])).total_seconds() >= limit:
            ambiguous.add(anchor)
        if i and (anchor - anchors[i - 1]).total_seconds() < limit:
            ambiguous.update((anchor, anchors[i - 1]))
    return [AQ.AntigravityCycle(
        identity=tuple(identity), window_minutes=minutes, anchor=a,
        end=max(members[a]), members=tuple(sorted(members[a])),
        credible=a not in ambiguous,
        reason="reset_ambiguous" if a in ambiguous else None,
        readings=tuple(readings[a])) for a in anchors]


def _agv_shape(cycles):
    """A compact, printable cycle list for an assertion message."""
    return [(c.anchor.isoformat(), c.end.isoformat(), c.credible,
             [(r.receipt_id[-4:], r.captured_at.isoformat(), r.raw_reset.isoformat(),
               r.used_percent) for r in c.readings]) for c in cycles]


def _agv_oracle_views(cycles, identity, as_of, since, until):
    """Every consumer's quota fields from the raw cycles through the shared
    kernels, exactly as the pre-amendment eager views computed them."""
    import _cctally_antigravity_quota as AQ
    import _lib_antigravity_quota as Q
    import _lib_quota
    minutes = Q.BUCKETS[identity[2]][1]
    ident = _lib_quota.QuotaWindowIdentity(
        source="antigravity", source_root_key=identity[0],
        logical_limit_key=Q.BUCKETS[identity[2]][0], observed_slot=identity[2],
        window_minutes=minutes, account_key=identity[1])

    def obs(cycle, readings=None):
        return [_lib_quota.QuotaObservation(
            identity=ident, captured_at=r.captured_at, used_percent=r.used_percent,
            resets_at=r.raw_reset, source_path="/antigravity-receipt/" + r.receipt_id,
            line_offset=0, canonical_resets_at=cycle.end)
            for r in (cycle.readings if readings is None else readings)]

    everything = [o for c in cycles for o in obs(c)]
    histories = _lib_quota.build_history(everything)
    anchor_of = {m: c.anchor for c in cycles for m in c.members}
    history = [] if not histories else [
        (AQ._iso(o.captured_at), o.used_percent, AQ._iso(o.resets_at),
         AQ._iso(anchor_of[o.resets_at]))
        for o in histories[0].observations
        if (since is None or o.captured_at >= since)
        and (until is None or o.captured_at < until)]
    latest = max((r for c in cycles for r in c.readings),
                 key=lambda r: (r.captured_at, r.receipt_id), default=None)
    blocks = []
    for cycle in cycles:
        if cycle.credible:
            (block,) = _lib_quota.build_blocks(obs(cycle))
            blocks.append((cycle.anchor, AQ._iso(block.first_observed_at),
                           AQ._iso(block.last_observed_at), block.first_percent,
                           block.current_percent))
    withheld = [(c.anchor, AQ._iso(c.readings[0].captured_at),
                 AQ._iso(c.readings[-1].captured_at)) for c in cycles if not c.credible]
    forecast = None
    if latest is not None:
        (current,) = [c for c in cycles if latest.raw_reset in c.members]
        if not current.credible:
            forecast = "reset_ambiguous"
        else:
            kept = list(current.readings)
            bound = _lib_quota.stale_after_seconds(minutes)
            for i in range(len(kept) - 1, 0, -1):
                if (kept[i].captured_at - kept[i - 1].captured_at).total_seconds() > bound:
                    kept = kept[i:]
                    break
            forecast = _lib_quota.forecast_quota(obs(current, kept), as_of)
    report = []
    for cycle in cycles:
        eligible = [r for r in cycle.readings if r.captured_at < cycle.end]
        last = (eligible or list(cycle.readings))[-1]
        report.append((cycle.anchor, cycle.credible,
                       (AQ._iso(last.captured_at), last.used_percent)
                       if cycle.credible else None))
    return {"history": history, "blocks": blocks, "withheld": withheld,
            "forecast": forecast, "report": report,
            "latest": None if latest is None else (latest.receipt_id,),
            "freshness": _lib_quota.quota_freshness(everything, as_of)}


def _agv_cached_views(conn, identity, as_of, since, until, weeks):
    """The same fields through the amendment's per-consumer reads."""
    import _cctally_antigravity_quota as AQ
    ident = AQ.QuotaIdentity(*identity)
    status = AQ.identity_status(conn, ident, as_of)
    credible, ambiguous = AQ.identity_blocks(conn, identity, as_of)
    forecast, reason = AQ.identity_forecast(
        conn, dataclasses.replace(status, state="usable"), as_of)
    if forecast is None and reason == "unavailable":
        forecast = None
    elif forecast is None:
        forecast = reason
    report = [(c.anchor, c.credible,
               None if last is None else (AQ._wire_text(last[0]), last[1]))
              for c, last in AQ.report_components(conn, identity, as_of, weeks)]
    history = [tuple(row) for row in AQ.history_points(
        conn, identity, as_of, since=since, until=until)]
    return {"history": history,
            "blocks": [(b.component.anchor, AQ._wire_text(b.first_at),
                        AQ._wire_text(b.last_at), b.first_percent, b.current_percent)
                       for b in credible],
            "withheld": [(c.anchor, AQ._wire_text(c.summary.first_at),
                          AQ._wire_text(c.summary.last_at)) for c in ambiguous],
            "forecast": forecast, "report": report,
            "latest": None if status.latest is None else (status.latest.receipt_id,),
            "freshness": status.freshness}


def test_antigravity_cached_views_match_raw_derivation(tmp_path, monkeypatch):
    """#1145 S2 amendment A1 (spec Appendix D). Detects: a derived interval
    or pair row that depends on insertion order, a duplicate or an earlier
    capture folded late; a straddling interval reused, dropped or left
    unsplit at an as-of cut; a millisecond reset gap of 600.000 s split or
    600.001 s merged; an anchor not the first sighting under equal-capture
    ties; credibility that ignores a neighbour outside the selection; a
    collapsed history, block, forecast, report, freshness, selector or
    settlement cycle that differs from the pre-amendment raw read; and a
    parser that accepts an impossible instant."""
    import random
    import _cctally_antigravity_quota as AQ
    import _lib_antigravity_quota as Q
    # the parser: strict pattern, fraction kept to the microsecond
    assert Q.parse_utc("2026-12-12T10:00:00.123456789Z") == dt.datetime(
        2026, 12, 12, 10, 0, 0, 123456, tzinfo=AGQ_UTC)
    assert Q.parse_utc("2026-12-12T10:00:00Z") == dt.datetime(
        2026, 12, 12, 10, 0, tzinfo=AGQ_UTC)
    for bad in ("2026-02-30T00:00:00Z", "2026-12-12T24:00:00Z",
                "2026-12-12T23:60:00Z", "2026-12-12T10:00:00+00:00",
                "2026-12-12 10:00:00Z", "２026-12-12T10:00:00Z"):
        assert Q.parse_utc(bad) is None, bad
    s = dt.timedelta(seconds=1)
    ms = dt.timedelta(milliseconds=1)
    hour = dt.timedelta(hours=1)
    store = _AgcStore(tmp_path, monkeypatch)
    conn = store.conn
    jr = store.jr
    # the store loads the CLI afresh: read through the modules it loaded
    import _cctally_antigravity_quota as AQ
    import _lib_antigravity_quota as Q
    seen = dict.fromkeys(("ambiguous", "credible", "split", "collapsed",
                          "forecast", "selected", "refused", "live"), 0)
    try:
        for seed in range(10):
            rng = random.Random(1145_000 + seed)
            root_a, pa = _agc_profile(100 + seed)
            root_b, pb = _agc_profile(200 + seed)
            plan = []
            t = AGC_T0
            reset = AGC_R
            for window in range(4):
                if window:
                    reset = reset + 5 * hour
                    t = max(t, reset - 5 * hour)
                for _ in range(rng.randint(4, 9)):
                    t = t + rng.choice((0 * s, 7 * ms, 90 * s, 41 * 60 * s))
                    jitter = rng.choice((0, 0, 1, -1, 600_000, 600_001, 300_250,
                                         -450_500, 900_000))
                    used = rng.choice((10.0, 10.0, 20.0, 35.5, 35.5, 50.0, 91.0))
                    plan.append((t, {"gemini-5h": (reset + jitter * ms, used),
                                     "gemini-weekly": (
                                         AGC_R + 72 * hour + rng.choice((0, 1, 2)) * s,
                                         used / 2)}))
            # a future bridge: captured after an earlier cut, joining the
            # first window's components when its jitter split them
            span = plan[-1][0]
            plan.append((span + 3 * hour, {"gemini-5h": (AGC_R - 75_125 * ms, 60.0)}))
            # equal-capture ties: two receipts at one instant
            plan.append((plan[2][0], {"gemini-5h": (AGC_R + 450 * s, 12.0)}))
            records = [(_agv_receipt(root_a, cap, b, 10_000 * seed + i),
                        _agv_receipt(root_b, cap, b, 10_000 * seed + i))
                       for i, (cap, b) in enumerate(plan)]
            offset = 1_000_000 * seed
            for rec_a, _rec_b in records:  # sorted insertion
                offset += 1000
                assert jr.fold_antigravity_receipt(conn, rec_a, AGF_SEGMENT,
                                                   offset) == "inserted"
            shuffled = [b for _a, b in records]
            rng.shuffle(shuffled)
            for rec_b in shuffled + shuffled[: len(shuffled) // 3]:  # duplicates
                offset += 1000
                assert jr.fold_antigravity_receipt(conn, rec_b, AGF_SEGMENT, offset) in (
                    "inserted", "duplicate")
            conn.commit()

            # the stored summaries equal an independent re-derivation from
            # the raw readings (the oracle at a cut past every capture),
            # whatever the insertion order, duplicates included
            far = AGC_T0 + 1000 * hour
            for profile_key in (pa, pb):
                for bucket in ("gemini-5h", "gemini-weekly"):
                    (account,) = {r[0] for r in conn.execute(
                        "SELECT account_key FROM antigravity_quota_frames "
                        "WHERE profile_key = ?", (profile_key,))}
                    stored = conn.execute(
                        "SELECT lo_reset_ms, hi_reset_ms, anchor_reset_ms, "
                        "first_captured_at_utc, first_receipt_id, "
                        "first_used_percent, last_captured_at_utc, "
                        "last_receipt_id, last_used_percent, max_used_percent, "
                        "diff_captured_at_utc, diff_receipt_id "
                        "FROM antigravity_quota_intervals WHERE profile_key = ? "
                        "AND account_key = ? AND bucket_id = ? ORDER BY lo_reset_ms",
                        (profile_key, account, bucket)).fetchall()
                    expected = []
                    for c in _agv_raw_cycles(conn, (profile_key, account, bucket), far):
                        first, last = c.readings[0], c.readings[-1]
                        diff = [r for r in c.readings
                                if r.used_percent != last.used_percent]
                        expected.append((
                            Q.instant_ms(Q.format_utc_ms(c.members[0])),
                            Q.instant_ms(Q.format_utc_ms(c.end)),
                            Q.instant_ms(Q.format_utc_ms(c.anchor)),
                            Q.format_utc_ms(first.captured_at), first.receipt_id,
                            first.used_percent, Q.format_utc_ms(last.captured_at),
                            last.receipt_id, last.used_percent,
                            max(r.used_percent for r in c.readings),
                            Q.format_utc_ms(diff[-1].captured_at) if diff else None,
                            diff[-1].receipt_id if diff else None))
                    assert [tuple(r) for r in stored] == expected, (seed, bucket)
                    assert expected  # positive precondition
            for profile_key in (pa, pb):
                ((first_at, last_at),) = conn.execute(
                    "SELECT first_captured_at_utc, last_captured_at_utc "
                    "FROM antigravity_quota_pairs WHERE profile_key = ?",
                    (profile_key,)).fetchall()
                assert (first_at, last_at) == (Q.format_utc_ms(plan[0][0]),
                                               Q.format_utc_ms(max(c for c, _b in plan)))
            first_cap = plan[0][0]
            cuts = sorted({first_cap - s, first_cap, plan[2][0],
                           plan[len(plan) // 2][0] + 1 * ms,
                           plan[-3][0], span + hour, span + 4 * hour})
            for profile_key in (pa, pb):
                account = conn.execute(
                    "SELECT DISTINCT account_key FROM antigravity_quota_frames "
                    "WHERE profile_key = ?", (profile_key,)).fetchone()[0]
                for bucket in ("gemini-5h", "gemini-weekly"):
                    identity = (profile_key, account, bucket)
                    for as_of in cuts:
                        raw = _agv_raw_cycles(conn, identity, as_of)
                        mine = AQ.antigravity_cycles(conn, identity, as_of)
                        assert mine == raw, (seed, bucket, as_of,
                                             _agv_shape(mine), _agv_shape(raw))
                        seen["ambiguous"] += any(not c.credible for c in raw)
                        seen["credible"] += any(c.credible for c in raw)
                        seen["split"] += len(raw) > conn.execute(
                            "SELECT COUNT(*) FROM antigravity_quota_intervals "
                            "WHERE profile_key = ? AND account_key = ? "
                            "AND bucket_id = ? AND first_captured_at_utc <= ?",
                            (*identity, Q.format_utc_ms(as_of))).fetchone()[0]
                        seen["collapsed"] += sum(len(c.readings) for c in raw) > len(
                            AQ.history_points(conn, identity, as_of))
                        since = None if as_of.second % 2 else first_cap + 90 * s
                        until = None if as_of.minute % 2 else as_of - 30 * s
                        expected = _agv_oracle_views(raw, identity, as_of, since, until)
                        weeks = len(raw) if seed % 2 else 2
                        got = _agv_cached_views(conn, identity, as_of, since, until,
                                                weeks)
                        expected["report"] = expected["report"][-weeks:] if raw else []
                        assert got == expected, (seed, bucket, as_of)
                        seen["forecast"] += not isinstance(expected["forecast"],
                                                           (str, type(None)))
                        # the selector, exact and within the tolerance
                        for c in raw:
                            for probe in (c.anchor, c.end, c.end + 600 * s,
                                          c.anchor - 600 * s - ms, c.members[0] + 1 * ms):
                                old = AQ.resolve_reset_selector(raw, probe)
                                new = AQ.select_reset_cycle(conn, identity, as_of, probe)
                                if isinstance(old, AQ.SelectorError):
                                    assert isinstance(new, AQ.SelectorError)
                                    assert new.code == old.code
                                    seen["refused"] += 1
                                else:
                                    assert new == old
                                    seen["selected"] += 1
                        # settlement's live cycles at a pinned now
                        now = as_of - 60 * s
                        live = [c for c in raw if c.credible and c.live(now)]
                        assert AQ.live_cycles(conn, identity, horizon=as_of,
                                              now=now) == live
                        seen["live"] += bool(live)
    finally:
        store.close()
    # every path was exercised (the oracle is not vacuous)
    assert all(seen.values()), seen


# ── Antigravity `percent-breakdown`, `agy usage --json` & App/IDE hooks ───

def _sample_agy_usage_json(
    *, gemini_weekly_rem=0.985, gemini_weekly_reset="2027-01-04T06:57:20Z",
    gemini_5h_rem=0.94, gemini_5h_reset="2026-12-28T11:57:20Z",
    tp_weekly_rem=1.0, tp_weekly_reset=None,
    tp_5h_rem=1.0, tp_5h_reset=None, status="SUCCESS",
) -> bytes:
    g_weekly = {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": gemini_weekly_rem}
    if gemini_weekly_reset is not None:
        g_weekly["reset_time"] = gemini_weekly_reset
    g_5h = {"id": "gemini-5h", "window": "5h", "remaining_fraction": gemini_5h_rem}
    if gemini_5h_reset is not None:
        g_5h["reset_time"] = gemini_5h_reset
    t_weekly = {"id": "3p-weekly", "window": "weekly", "remaining_fraction": tp_weekly_rem}
    if tp_weekly_reset is not None:
        t_weekly["reset_time"] = tp_weekly_reset
    t_5h = {"id": "3p-5h", "window": "5h", "remaining_fraction": tp_5h_rem}
    if tp_5h_reset is not None:
        t_5h["reset_time"] = tp_5h_reset
    return json.dumps({
        "conversation_id": "",
        "status": status,
        "num_turns": 0,
        "usage": {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0},
        "command": {
            "name": "usage",
            "data": {
                "groups": [
                    {"name": "Gemini Models", "buckets": [g_weekly, g_5h]},
                    {"name": "Claude and GPT models", "buckets": [t_weekly, t_5h]},
                ],
            },
        },
    }).encode("utf-8")


def test_antigravity_cli_usage_and_login_parsers():
    """Detects broken `agy login --status` email extraction, `agy usage --json`
    bucket normalization, unused-bucket handling, or account-key divergence
    between `statusLine` and `cli-usage` frames."""
    import _lib_accounts as A
    import _lib_antigravity_quota as Q

    assert Q.parse_login_status_email(
        b"Signed in as User.Name+tag@Example.COM (Google OAuth).\n"
    ) == "user.name+tag@example.com"
    assert Q.parse_login_status_email(b"Not signed in.\n") is None

    captured = dt.datetime(2026, 12, 28, 8, 0, 0, tzinfo=dt.timezone.utc)
    usage_bytes = _sample_agy_usage_json(
        gemini_weekly_rem=0.985, gemini_5h_rem=0.94,
        tp_weekly_rem=1.0, tp_weekly_reset=None,
        tp_5h_rem=1.0, tp_5h_reset=None,
    )
    frame = Q.normalize_usage_json(usage_bytes, captured, email="User.Name+tag@Example.COM")
    assert frame.frame_state == "ok"
    assert frame.email == "user.name+tag@example.com"
    assert frame.buckets["gemini-weekly"].state == Q.STATE_USABLE
    assert frame.buckets["gemini-weekly"].used_percent == pytest.approx(1.5)
    assert frame.buckets["gemini-5h"].state == Q.STATE_USABLE
    assert frame.buckets["gemini-5h"].used_percent == pytest.approx(6.0)
    # Unused 3p buckets omit reset_time and classify cleanly as malformed_reset.
    assert frame.buckets["3p-weekly"].state == Q.STATE_UNUSABLE
    assert frame.buckets["3p-weekly"].reason == "malformed_reset"

    # Account key matches a statusLine frame carrying the same email.
    sl_payload = json.dumps({
        "email": "User.Name+tag@Example.COM",
        "quota": {
            "gemini-weekly": {"remaining_fraction": 0.985, "reset_time": "2027-01-04T06:57:20Z"},
        },
    }).encode("utf-8")
    sl_frame = Q.normalize_frame(sl_payload, captured)
    assert A.account_key("antigravity", frame.email) == A.account_key("antigravity", sl_frame.email)

    # Non-SUCCESS and malformed JSON fail closed.
    bad = Q.normalize_usage_json(_sample_agy_usage_json(status="ERROR"), captured)
    assert bad.frame_state == "malformed"
    assert Q.normalize_usage_json(b"{not json", captured).frame_state == "malformed"


def test_antigravity_cli_usage_capture_merges_and_throttles(tmp_path, monkeypatch):
    """Detects `agy usage --json` captures splitting into a separate account
    partition from `statusLine`, failing to suppress unchanged frames, ignoring
    the hook throttle cooldown, or writing inside a protected Antigravity root."""
    import _cctally_antigravity_quota as AQ
    import _cctally_journal as jr
    import _lib_antigravity_paths as P

    w = make_world(tmp_path / "data", monkeypatch)
    home = tmp_path / "home"
    (home / ".gemini" / "antigravity-cli").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv(P.ENV_HOOK_THROTTLE_S, "60")

    # Seed one statusLine receipt first (at 1.2% used) for the same email/profile.
    import _lib_accounts as A
    import _lib_antigravity_quota as Q
    import _lib_journal as jl

    t0 = dt.datetime(2026, 12, 28, 8, 0, 0, tzinfo=dt.timezone.utc)
    reset_iso = "2027-01-04T06:57:20Z"
    cli_root = P.cli_root(home)
    sl_frame = Q.normalize_frame(json.dumps({
        "plan_tier": "Pro", "version": "1.6.4", "email": "alice@example.invalid",
        "quota": {
            "gemini-5h": {"remaining_fraction": 0.96, "reset_time": "2026-12-28T11:57:20Z"},
            "gemini-weekly": {"remaining_fraction": 0.988, "reset_time": reset_iso},
            "3p-5h": {"remaining_fraction": 1.0, "reset_time": "2026-12-28T11:57:20Z"},
            "3p-weekly": {"remaining_fraction": 1.0, "reset_time": reset_iso},
        },
    }).encode("utf-8"), t0)
    sl_receipt = Q.build_receipt(
        sl_frame, registration_id="reg-sl", profile_key=Q.profile_key(cli_root),
        account_key=A.account_key("antigravity", sl_frame.email),
        alert_gates="off", alert_rules=None, captured_at=t0, nonce="%032x" % 1)
    jr.append_records([jl.make_antigravity_receipt_obs(sl_receipt)])
    jr.run_stats_ingest(mode="authoritative", timeout_s=5.0)

    # Protected-root refusal before any agy spawn.
    protected_dir = home / ".gemini" / "antigravity-cli" / "inside-data"
    res_refused = AQ.capture_antigravity_cli_usage(protected_dir, home=home)
    assert res_refused.status == "refused"

    # Mock agy: returns 2.4% weekly / 8.0% 5h for alice@example.invalid.
    state = {"rem_wk": 0.976, "rem_5h": 0.92, "calls": 0}

    def fake_agy(args, *, timeout_s):
        state["calls"] += 1
        if args[:2] == ["login", "--status"]:
            return 0, b"Signed in as alice@example.invalid (Google OAuth).\n", b""
        if args[:2] == ["usage", "--json"]:
            return 0, _sample_agy_usage_json(
                gemini_weekly_rem=state["rem_wk"], gemini_weekly_reset=reset_iso,
                gemini_5h_rem=state["rem_5h"], gemini_5h_reset="2026-12-28T11:57:20Z",
            ), b""
        return 1, b"", b"unexpected"

    monkeypatch.setattr(AQ, "_run_agy_command", fake_agy)
    # Pin clock inside the cycle.
    monkeypatch.setattr(AQ.time, "time", lambda: dt.datetime(
        2026, 12, 28, 8, 5, 0, tzinfo=dt.timezone.utc).timestamp())

    r1 = AQ.capture_antigravity_cli_usage(
        w.app_dir, home=home, skip_unchanged=True, settle=False)
    assert r1.status == "captured" and r1.receipt_id

    # Within 60s cooldown, a second hook call is throttled without spawning agy.
    calls_before = state["calls"]
    r_throttled = AQ.capture_antigravity_cli_usage(
        w.app_dir, home=home, skip_unchanged=True, settle=False)
    assert r_throttled.status == "throttled"
    assert state["calls"] == calls_before

    # Advance past cooldown with identical values -> unchanged (no new receipt folded).
    monkeypatch.setattr(AQ.time, "time", lambda: dt.datetime(
        2026, 12, 28, 8, 7, 0, tzinfo=dt.timezone.utc).timestamp())
    r_same = AQ.capture_antigravity_cli_usage(
        w.app_dir, home=home, skip_unchanged=True, settle=False)
    assert r_same.status == "unchanged"

    # Both receipts merged into ONE (profile_key, account_key) pair and ONE cycle.
    with closing(w.ns["open_db"]()) as conn:
        pairs = conn.execute(
            "SELECT profile_key, account_key FROM antigravity_quota_pairs"
        ).fetchall()
        assert len(pairs) == 1
        frames = conn.execute(
            "SELECT COUNT(*) FROM antigravity_quota_frames"
        ).fetchone()[0]
        assert frames == 2


def test_antigravity_hooks_setup_and_receiver(tmp_path, monkeypatch):
    """Detects `setup --antigravity-hooks` clobbering unrelated user hooks,
    failing clean uninstall, or the `--hook` receiver blocking stdout, firing
    for `agy` CLI turns when `statusLine` is active, or missing App/IDE turns."""
    import _lib_antigravity_paths as P
    import _lib_antigravity_setup as AS
    import _lib_antigravity_statusline as SL

    home = tmp_path / "home"
    data = tmp_path / "data"
    cfg = home / ".gemini" / "config"
    cfg.mkdir(parents=True)
    hooks_file = cfg / "hooks.json"
    hooks_file.write_text(json.dumps({
        "my-linter": {"PostToolUse": [{"matcher": "edit_file", "hooks": []}]},
    }, indent=2) + "\n")
    monkeypatch.setenv("HOME", str(home))

    assert AS.antigravity_hooks_status(data, home).status == "not_installed"
    plan = AS.antigravity_hooks_plan(data, home)
    assert plan.action == "install" and plan.splice == "update"

    installed = AS.antigravity_hooks_install(data, home, force_dev=True)
    assert installed.exit_code == 0 and installed.status == "installed"
    doc = json.loads(hooks_file.read_text())
    assert "my-linter" in doc and AS.HOOKS_ENTRY_NAME in doc
    assert set(doc[AS.HOOKS_ENTRY_NAME]) >= {"enabled", "PostInvocation", "Stop"}
    # Idempotent re-install is a no-op.
    again = AS.antigravity_hooks_install(data, home, force_dev=True)
    assert again.exit_code == 0 and again.action == "none"

    # Test `--hook` receiver logic: skips CLI transcript when statusLine is committed,
    # spawns usage capture for App transcript, and always outputs `{}\n`.
    spawned = []
    monkeypatch.setattr(P, "spawn_usage_capture", lambda *a, **kw: spawned.append((a, kw)) or True)
    monkeypatch.setenv(P.ENV_HOOK_THROTTLE_S, "0")

    def run_hook_with(payload_obj):
        out_chunks = []
        opts = {"hook": True, "data_dir": str(data),
                "registration": installed.detail["registration_id"]}
        ctx = SL._Ctx(time.monotonic(), opts, None)
        ctx.payload = json.dumps(payload_obj).encode("utf-8")
        ctx.complete = True
        monkeypatch.setattr(SL, "_read_stdin", lambda _c: None)
        monkeypatch.setattr(SL, "_write_out", lambda _c, b, _u: out_chunks.append(b))
        SL._run_hook(ctx)
        return b"".join(out_chunks)

    # App transcript triggers spawn.
    out = run_hook_with({"transcriptPath": str(home / ".gemini" / "antigravity" / "brain" / "x.jsonl")})
    assert out == b"{}\n"
    assert len(spawned) == 1

    # CLI transcript is skipped once statusLine manifest is committed.
    cli_root = P.cli_root(home)
    P.atomic_write_json(P.manifest_path(data), {
        "state": "committed", "registration_id": "agy-1234", "cli_root": cli_root,
    })
    out2 = run_hook_with({"transcriptPath": os.path.join(cli_root, "brain", "y.jsonl")})
    assert out2 == b"{}\n"
    assert len(spawned) == 1  # unchanged!

    # Uninstall removes only cctally-quota and keeps my-linter intact.
    removed = AS.antigravity_hooks_uninstall(data, home, force_dev=True)
    assert removed.exit_code == 0 and removed.status == "not_installed"
    after = json.loads(hooks_file.read_text())
    assert "my-linter" in after and AS.HOOKS_ENTRY_NAME not in after


def test_antigravity_percent_breakdown_cost_gaps_and_withholding(tmp_path, monkeypatch, capsys):
    """Detects broken `cctally antigravity percent-breakdown` cycle selection,
    Gemini API-equivalent cumulative/marginal USD correlation, sibling 5h
    lookup, observation-gap disclosure, third-party/multi-account cost
    withholding, or `--sync` live capture. And (#1253) a full meter read as
    an old percentage on either capture path, a crossing after a credit that
    is missing or carries the wrong cost, and spend from before a credit
    counted twice or dropped."""
    import _cctally_antigravity_quota as AQ
    import _cctally_journal as jr
    import _lib_antigravity_paths as P
    import _lib_antigravity_quota as Q

    w = make_world(tmp_path / "data", monkeypatch)
    home = tmp_path / "home"
    app_conv = home / ".gemini" / "antigravity" / "conversations"
    cli_dir = home / ".gemini" / "antigravity-cli"
    app_conv.mkdir(parents=True)
    cli_dir.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CCTALLY_AS_OF", "2026-12-28T10:00:00Z")

    # Seed two priced Gemini attempts inside the weekly cycle [2026-12-28T06:57:20Z, 2027-01-04T06:57:20Z].
    conv_db = app_conv / f"{B.native_id(701)}.db"
    t_a1 = int(dt.datetime(2026, 12, 28, 7, 30, 0, tzinfo=dt.timezone.utc).timestamp())
    t_a2 = int(dt.datetime(2026, 12, 28, 8, 30, 0, tzinfo=dt.timezone.utc).timestamp())
    make_store(conv_db, [
        (1, gen_blob(
            primary=B.usage("resp-pb-1", tokens=(100_000, 20_000, None, 0, 5_000, 15_000)),
            model="gemini-4-hydrogen", stamp=ts(t_a1),
        )),
        (2, gen_blob(
            primary=B.usage("resp-pb-2", tokens=(200_000, 40_000, None, 0, 10_000, 30_000)),
            model="gemini-4-hydrogen", stamp=ts(t_a2),
        )),
    ])
    disc = w.ingest.discover_antigravity_stores(home=home, env={"HOME": str(home)})
    w.sync(disc)

    # Seed two quota frames in the active cycle:
    #  - 08:00Z: 1.2% weekly (5h 5.0%), crossing 1% -> captures resp-pb-1 cost
    #  - 09:00Z: 3.4% weekly (5h 14.0%), jumping 2% and 3% in ONE capture -> observation gap!
    import _lib_accounts as A
    import _lib_journal as jl

    reset_iso = "2027-01-04T06:57:20Z"
    fh_reset_iso = "2026-12-28T11:57:20Z"
    cli_root = P.cli_root(home)

    def _mk_obs(captured, wk_used, fh_used, tp_used, nonce, email="alice@example.invalid"):
        frame = Q.normalize_frame(json.dumps({
            "plan_tier": "Pro", "version": "1.6.4", "email": email,
            "quota": {
                "gemini-5h": {"remaining_fraction": round(1.0 - fh_used / 100.0, 6), "reset_time": fh_reset_iso},
                "gemini-weekly": {"remaining_fraction": round(1.0 - wk_used / 100.0, 6), "reset_time": reset_iso},
                "3p-5h": {"remaining_fraction": 0.98, "reset_time": fh_reset_iso},
                "3p-weekly": {"remaining_fraction": round(1.0 - tp_used / 100.0, 6), "reset_time": reset_iso},
            },
        }).encode("utf-8"), captured)
        return _receipt_obs(frame, captured, nonce)

    def _receipt_obs(frame, captured, nonce):
        receipt = Q.build_receipt(
            frame, registration_id="reg-pb", profile_key=Q.profile_key(cli_root),
            account_key=A.account_key("antigravity", frame.email),
            alert_gates="off", alert_rules=None, captured_at=captured,
            nonce="%032x" % nonce)
        return jl.make_antigravity_receipt_obs(receipt)

    t1 = dt.datetime(2026, 12, 28, 8, 0, 0, tzinfo=dt.timezone.utc)
    t2 = dt.datetime(2026, 12, 28, 9, 0, 0, tzinfo=dt.timezone.utc)
    jr.append_records([
        _mk_obs(t1, 1.2, 5.0, 1.5, nonce=11),
        _mk_obs(t2, 3.4, 14.0, 2.5, nonce=12),
    ])
    jr.run_stats_ingest(mode="authoritative", timeout_s=5.0)

    # 1. JSON output: schemaVersion 2, 3 milestones (1%, 2%, 3%), exact cost + 5h + observation_gap.
    rc = w.ns["main"](["antigravity", "percent-breakdown", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert (payload["schemaVersion"], payload["selectedSegment"]) == (2, 0)
    assert [s["openedBy"] for s in payload["segments"]] == [None]
    assert payload["source"] == "antigravity"
    assert payload["identity"]["bucketId"] == "gemini-weekly"
    assert payload["costWithheldReason"] is None
    assert payload["costBasis"] == "api-equivalent-list-price"
    ms = payload["milestones"]
    assert [m["percentThreshold"] for m in ms] == [1, 2, 3]
    assert ms[0]["cumulativeCostUSD"] > 0
    assert ms[0]["marginalCostUSD"] is None
    assert ms[0]["fiveHourPercentAtCrossing"] == 5.0
    assert ms[1]["cumulativeCostUSD"] > ms[0]["cumulativeCostUSD"]
    assert ms[1]["marginalCostUSD"] == pytest.approx(
        ms[1]["cumulativeCostUSD"] - ms[0]["cumulativeCostUSD"], abs=1e-9)
    assert ms[1]["fiveHourPercentAtCrossing"] == 14.0
    assert ms[2]["marginalCostUSD"] is None
    assert ms[2]["marginalCostWithheldCause"] == "observation_gap"
    assert "credits" not in payload and not any("segment" in m for m in ms)

    # 2. Terminal table renders canonical columns, observation gap note, and coverage footer.
    rc_txt = w.ns["main"](["antigravity", "percent-breakdown"])
    assert rc_txt == 0
    txt = capsys.readouterr().out
    assert "Antigravity · Gemini weekly" in txt
    assert "Observation gap: 2%-3%" in txt
    assert "observation_gap" in txt
    assert "API-equivalent list price" in txt
    assert "CREDIT" not in txt and "Credit:" not in txt

    # 2b. Unsynced local Antigravity calls written after the last cache sync
    #     must be synced inline without `--sync` (which is only for live
    #     `agy usage --json` quota capture), so cumulative cost never silently
    #     under-reports from a stale cache.db.
    import _lib_pricing
    cost_before_unsynced = ms[0]["cumulativeCostUSD"]
    t_late = int(dt.datetime(2026, 12, 28, 7, 45, 0, tzinfo=dt.timezone.utc).timestamp())
    late_tokens = (300_000, 50_000, None, 0, 10_000, 40_000)
    make_store(app_conv / f"{B.native_id(703)}.db", [
        (1, gen_blob(
            primary=B.usage("resp-pb-unsynced", tokens=late_tokens),
            model="gemini-4-hydrogen", stamp=ts(t_late),
        )),
    ])
    agy_calls = []
    with monkeypatch.context() as patch:
        patch.setattr(AQ, "_run_agy_command", lambda *a, **kw: (agy_calls.append(a), (-1, b"", b""))[1])
        rc_unsynced = w.ns["main"](["antigravity", "percent-breakdown", "--json"])
    assert rc_unsynced == 0
    assert agy_calls == [], "bare percent-breakdown must not invoke agy usage --json"
    ms_unsynced = json.loads(capsys.readouterr().out)["milestones"]
    late_price = _lib_pricing.price_antigravity_attempt(type("Row", (), {
        "model": "gemini-4-hydrogen", "model_enum": None,
        "timestamp_utc": "2026-12-28T07:45:00Z",
        "input_tokens": late_tokens[0], "output_tokens": late_tokens[1],
        "cache_write_tokens": late_tokens[2], "cache_read_tokens": late_tokens[3],
        "thinking_tokens": late_tokens[4], "visible_output_tokens": late_tokens[5],
        "vector_state": "supported", "lane_conflict": 0, "conflict": 0,
    })())
    assert late_price.nano_usd is not None and late_price.nano_usd > 0
    assert ms_unsynced[0]["cumulativeCostUSD"] == pytest.approx(
        cost_before_unsynced + late_price.nano_usd / 1e9, abs=1e-9)
    assert ms_unsynced[1]["cumulativeCostUSD"] == pytest.approx(
        ms[1]["cumulativeCostUSD"] + late_price.nano_usd / 1e9, abs=1e-9)

    # 3. Third-party bucket withholds cost cleanly with typed reason.
    rc_3p = w.ns["main"](["antigravity", "percent-breakdown", "--bucket", "3p-weekly", "--json"])
    assert rc_3p == 0
    p3 = json.loads(capsys.readouterr().out)
    assert p3["costWithheldReason"] == "third_party_pricing_unverified"
    assert all(m["cumulativeCostUSD"] is None for m in p3["milestones"])

    # 4. `--sync` captures a fresh snapshot via `_run_agy_command` and surfaces exit 3 on failure.
    monkeypatch.setattr(AQ, "_run_agy_command", lambda *_a, **_kw: (-1, b"", b"agy not found"))
    assert w.ns["main"](["antigravity", "percent-breakdown", "--sync"]) == 3
    capsys.readouterr()

    # 5. The week before had two credits inside one unchanged window (#1253).
    #    Each call's size is a power of two, so a sum names its calls.
    import _lib_pricing
    week_reset = "2026-12-28T06:57:20Z"
    utc = dt.timezone.utc

    def when(day, clock):
        return dt.datetime.fromisoformat(f"2026-12-{day}T{clock}:00+00:00")

    calls = [(1, when(21, "08:00")), (2, when(21, "09:15")), (4, when(21, "09:50")),
             (8, when(22, "08:00")), (16, when(23, "12:00")), (32, when(24, "09:30"))]
    make_store(app_conv / f"{B.native_id(702)}.db", [
        (n, gen_blob(
            primary=B.usage(f"resp-credit-{n}", tokens=(
                size * 10_000, size * 2_000, None, 0, size * 500, size * 1_500)),
            model="gemini-4-hydrogen", stamp=ts(int(at.timestamp()))))
        for n, (size, at) in enumerate(calls, start=1)])
    w.sync(w.ingest.discover_antigravity_stores(home=home, env={"HOME": str(home)}))

    over_full = 1.0019629001617432

    def _credit_obs(nonce, captured, used, via):
        bucket = {"remaining_fraction": (over_full if used is None
                                         else round(1.0 - used / 100.0, 6)),
                  "reset_time": week_reset}
        if via == "status-line":
            frame = Q.normalize_frame(json.dumps({
                "email": "alice@example.invalid",
                "quota": {"gemini-weekly": bucket}}).encode("utf-8"), captured)
        else:
            frame = Q.normalize_usage_json(json.dumps({
                "status": "SUCCESS", "command": {"data": {"groups": [
                    {"buckets": [{"id": "gemini-weekly", **bucket}]}]}}}).encode("utf-8"),
                captured, email="alice@example.invalid")
        return _receipt_obs(frame, captured, nonce)

    jr.append_records([_credit_obs(nonce, *row) for nonce, row in enumerate((
        (when(21, "09:00"), 1.062, "status-line"),
        (when(21, "09:37"), .8287, "usage"),
        (when(21, "10:05"), None, "status-line"),
        (when(21, "10:12"), .0002, "usage"),
        (when(21, "10:20"), None, "usage"),
        (when(22, "07:00"), .3452, "status-line"),
        (when(22, "09:00"), 1.1147, "usage"),
        (when(22, "09:05"), 1.1, "usage"),
        (when(23, "09:00"), 0.0, "status-line"),
        (when(23, "09:10"), .01, "status-line"),
        (when(23, "09:20"), .02, "status-line"),
        (when(24, "09:00"), 2.5, "status-line"),
        (when(24, "10:00"), 3.2, "usage")), start=100)])
    jr.run_stats_ingest(mode="authoritative", timeout_s=5.0)

    def run(as_of, *argv):
        monkeypatch.setenv("CCTALLY_AS_OF", as_of)
        assert w.ns["main"](["antigravity", *argv, "--bucket", "gemini-weekly"]) == 0
        return capsys.readouterr().out

    def table(text):
        return [[cell.strip() for cell in re.split("[│|]", line)[1:-1]]
                for line in text.splitlines() if line[:1] in ("│", "|")][1:]

    # Both capture paths read the over-full payload as an empty meter.
    for as_of in ("2026-12-21T10:05:00Z", "2026-12-21T10:20:00Z"):
        text = run(as_of, "quota", "statusline")
        assert "0.0%" in text and "latest reading unusable" not in text, as_of
        (window,) = json.loads(run(as_of, "quota", "statusline", "--json"))["windows"]
        assert (window["state"], window["reason"]) == ("usable", None)
        assert window["current"] == {**window["current"], "usedPercent": 0.0,
                                     "resetsAt": week_reset}
        assert window["freshness"]["capturedAt"] == as_of
        (forecast,) = json.loads(run(as_of, "quota", "forecast", "--json"))["forecasts"]
        assert forecast["status"] != "withheld" and forecast["reason"] is None

    # A part that nothing has crossed yet is shown as such (#1260).
    first_credit = "2026-12-21T10:05:00Z"
    as_of = "2026-12-21T10:30:00Z"
    breakdown = ("quota", "breakdown", "--reset-at", week_reset)
    empty = "(post-credit segment, no milestones crossed yet)"
    assert run(as_of, *breakdown).splitlines()[2:] == [
        f"segment 1 · since {first_credit}", empty,
        "Other segments: 0. Show one with --segment 0, or all with --segment all."]
    assert empty in run(as_of, "percent-breakdown", "--tz", "Etc/UTC")

    # The whole week: one crossing repeats, then one jump opens a segment.
    as_of = "2026-12-24T11:00:00Z"
    entries = w.ingest.get_antigravity_entries(
        when(21, "06:57"), when(24, "11:00"), skip_sync=True)
    try:
        prices = sorted(
            (dt.datetime.fromisoformat(row.timestamp_utc.replace("Z", "+00:00")),
             _lib_pricing.price_antigravity_attempt(row).nano_usd)
            for row in entries.attempts)
    finally:
        entries.close()
    assert [at for at, _nano in prices] == [at for _size, at in calls]
    second_credit = "2026-12-23T09:00:00Z"
    starts = [when(21, "06:57"), when(21, "10:05"), when(23, "09:00")]
    crossed = [(0, 1, when(21, "09:00")), (1, 1, when(22, "09:00")),
               (2, 1, when(24, "09:00")), (2, 2, when(24, "09:00")),
               (2, 3, when(24, "10:00"))]
    payload = json.loads(run(as_of, "percent-breakdown", "--segment", "all", "--json"))
    ms = payload["milestones"]
    assert [s["startAt"] for s in payload["segments"][1:]] == [first_credit, second_credit]
    assert [(m["segment"], m["percentThreshold"], m["capturedAt"]) for m in ms] == [
        (segment, percent, at.astimezone(utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
        for segment, percent, at in crossed]
    assert [m["cumulativeCostUSD"] for m in ms] == pytest.approx(
        [sum(nano for at, nano in prices if starts[segment] <= at <= reached) / 1e9
         for segment, _percent, reached in crossed], abs=1e-9)
    assert [m["marginalCostUSD"] for m in ms[:4]] == [None] * 4
    assert ms[4]["marginalCostUSD"] == pytest.approx(prices[-1][1] / 1e9, abs=1e-9)
    assert ["marginalCostWithheldCause" in m for m in ms] == [
        False, False, False, True, False]
    assert payload["credits"] == [
        {"creditedAt": first_credit, "priorPercent": .8287, "postPercent": 0.0,
         "deltaPp": -.8287},
        {"creditedAt": second_credit, "priorPercent": 1.1,
         "postPercent": 0.0, "deltaPp": -1.1}]

    shown = run(as_of, "percent-breakdown", "--tz", "Etc/UTC")
    assert [row[:2] + row[3:4] for row in table(shown)] == [
        ["1", "1%", "n/a"], ["2", "2%", "observation_gap"],
        ["3", "3%", w.ns["_fmt_usd_accounting"](prices[-1][1] / 1e9, 6)]]
    (note,) = [line for line in shown.splitlines() if "Observation gap" in line]
    assert "1%-2%" in note and "after the previous crossing" not in note

    assert run(as_of, *breakdown, "--segment", "all").splitlines()[2:] == [
        f"segment 0 · until {first_credit}",
        "  1%  2026-12-21T09:00:00Z  1.1%",
        f"segment 1 · since {first_credit} · until {second_credit}",
        "  1%  2026-12-22T09:00:00Z  1.1%",
        f"segment 2 · since {second_credit}",
        "  1%  2026-12-24T09:00:00Z  2.5%",
        "  2%  2026-12-24T09:00:00Z  2.5%",
        "  3%  2026-12-24T10:00:00Z  3.2%"]
    leaf = json.loads(run(as_of, *breakdown, "--segment", "all", "--json"))
    assert [(m["segment"], m["percent"]) for m in leaf["milestones"]] == [
        (segment, percent) for segment, percent, _at in crossed]
    assert [(c["creditedAt"], round(c["priorPercent"], 6), c["postPercent"],
             round(c["deltaPp"], 6)) for c in leaf["credits"]] == [
        (first_credit, .8287, 0.0, -.8287),
        (second_credit, 1.1, 0.0, -1.1)]
    monkeypatch.setenv("CCTALLY_AS_OF", "2026-12-28T10:00:00Z")

    # 6. Adding a second real account withholds cost for multi-account ambiguity.
    jr.append_records([_mk_obs(t2, 1.5, 4.0, 1.0, nonce=13, email="bob@example.invalid")])
    jr.run_stats_ingest(mode="authoritative", timeout_s=5.0)
    # Without --account, two active accounts are ambiguous -> exit 2.
    assert w.ns["main"](["antigravity", "percent-breakdown"]) == 2
    capsys.readouterr()
    # With --account <alice key prefix>, selects alice's cycle and withholds cost.
    alice_key = A.account_key("antigravity", "alice@example.invalid")
    rc_multi = w.ns["main"]([
        "antigravity", "percent-breakdown", "--account", alice_key[:8], "--json",
    ])
    assert rc_multi == 0
    pm = json.loads(capsys.readouterr().out)
    assert pm["costWithheldReason"] == "multiple_accounts_spend_unattributed"
    assert all(m["cumulativeCostUSD"] is None for m in pm["milestones"])


# ══ #1146 S3: settled stores, tails, stop and collection ═════════════════

AGY_APP = ".gemini/antigravity"


def _settled(world, discovery=None, conn=None):
    """``settled_read`` as a build calls it: one read transaction."""
    own = conn is None
    conn = conn or _cache(world)
    try:
        conn.execute("BEGIN")
        discovery = discovery or world.discover()
        before = conn.total_changes
        read = world.ingest.settled_read(
            conn, world.ingest.resolve_selection(conn, discovery), discovery)
        assert conn.total_changes == before, "a settled read writes nothing"
        conn.execute("ROLLBACK")
        return read
    finally:
        if own:
            conn.close()


def _at_phase(world, monkeypatch, wanted: str, action):
    """Run ``action`` once, when the outer walk reaches ``wanted``."""
    fired = []

    def hook(phase):
        if phase == wanted and not fired:
            fired.append(phase)
            action()
    monkeypatch.setattr(world.ingest, "_PHASE_HOOK", hook)
    return fired


def _die():
    raise Crash("process death")


def _interrupted(world, monkeypatch, discovery=None, *, at="finish"):
    """A walk that installs its batches and dies before ``at``."""
    _at_phase(world, monkeypatch, at, _die)
    with pytest.raises(Crash):
        world.sync(discovery or world.discover())
    monkeypatch.setattr(world.ingest, "_PHASE_HOOK", None)


def _held_flock(name: str):
    import fcntl
    fd = os.open(getattr(sys.modules["_cctally_core"], name), os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    return fd


def _resettles(world, discovery=None):
    """The next undisturbed walk settles the store and certifies it."""
    result = world.sync(discovery or world.discover())
    assert result.state == "complete", result
    read = _settled(world, discovery)
    assert read.state == "settled" and read.complete and read.at_or_after(result.walk_seq)
    with closing(_cache(world)) as conn:
        selection = world.ingest.resolve_selection(conn, discovery or world.discover())
        assert world.ingest.admission(conn, selection).certified
    return read


def _case_never_read_then_absent_then_settled(world, monkeypatch):
    root = world.tmp / AGY_APP
    (root / "conversations").mkdir(parents=True)
    assert _settled(world).state == "never_read"
    (root / "conversations").rmdir()
    absent = _settled(world)
    assert (absent.state, absent.ok, absent.complete, absent.roots) == ("absent", True, True, ())
    assert absent.at_or_after(10 ** 9), "proven absence needs no walk"
    _store(root, B.native_id(61), "a")
    result = world.sync(world.discover())
    read = _settled(world)
    assert (read.state, read.complete) == ("settled", True)
    # The identity names every selected root, the absent ones included.
    assert {r[0] for r in read.roots} == {d.root_path for d in world.discover().roots}
    assert {r[1] for r in read.roots} == {result.walk_seq}
    assert read.finished_utc
    assert read.at_or_after(None) and read.at_or_after(result.walk_seq)
    assert not read.at_or_after(result.walk_seq + 1)


def _case_older_finishes_first(world, monkeypatch):
    """The older walk finishes while a newer one has installed a store the
    older never saw: only the store's number shows it."""
    root = world.tmp / AGY_APP
    _store(root, B.native_id(61), "old")
    world.sync(world.discover())

    def newer_installs():
        _store(root, B.native_id(62), "unseen")
        _interrupted(world, monkeypatch)
    _at_phase(world, monkeypatch, "finish", newer_installs)
    older = world.sync(world.discover())
    assert older.state == "complete", "validity: the older walk finishes properly"
    read = _settled(world)
    assert read.state == "unsettled" and not read.ok
    assert not read.at_or_after(older.walk_seq)
    _resettles(world)


def _case_newer_finishes_first(world, monkeypatch):
    """The older walk ends superseded with nothing new to install: the newer
    walk's finish stands."""
    root = world.tmp / AGY_APP
    _store(root, B.native_id(61), "same")
    newer = []
    _at_phase(world, monkeypatch, "bind",
              lambda: newer.append(world.sync(world.discover())))
    older = world.sync(world.discover())
    assert older.state == "superseded"
    read = _settled(world)
    assert read.ok and read.at_or_after(newer[0].walk_seq)


def _case_superseded_install_changes_a_counted_call(world, monkeypatch):
    """The older walk read a store before it changed and installs that
    evidence after the newer walk finished: the call loses a lane to the
    conflict without any trace unless the source is stamped."""
    root = world.tmp / AGY_APP
    _store(root, B.native_id(61), "call", tokens=(120, 30, 7, 40, 8, 22))

    def newer():
        (root / "conversations" / f"{B.native_id(61)}.db").unlink()
        _store(root, B.native_id(61), "call", tokens=(999, 30, 7, 40, 8, 22))
        assert world.sync(world.discover()).state == "complete"
    _at_phase(world, monkeypatch, "bind", newer)
    assert world.sync(world.discover()).state == "superseded"
    (row,) = world.attempts()
    assert row[5] is None and row[15] == 1, "validity: the counted call changed"
    assert _settled(world).state == "unsettled"
    _resettles(world)


def _case_superseded_install_takes_a_name_away(world, monkeypatch):
    """The older walk installs a record outside any call that contradicts the
    name of a compaction call (#1261). No call is reduced, so only the name
    shows that a counted cost changed after the newer walk finished."""
    profile = (world.tmp / AGY_APP).parent
    _put(profile, app=([_G1, _ordinary(None, 1532, OTHER_MODEL, 473)], [_compaction()]))

    def models():
        return {r[1]: r[4] for r in world.attempts()}

    def newer():
        _put(profile, app=([_G1], [_compaction()]))
        assert world.sync(world.discover()).state == "complete"
        assert models() == {"c": NEON, "g1": NEON}
        assert _settled(world).ok
    _at_phase(world, monkeypatch, "bind", newer)
    assert world.sync(world.discover()).state == "superseded"
    assert models() == {"c": None, "g1": NEON}
    assert _settled(world).state == "unsettled"
    _resettles(world)


@pytest.mark.parametrize("kind", ["call", "no-call"])
def test_superseded_first_sight_of_a_store_unsettles(world, monkeypatch, kind):
    """Detects a total that lost its certification with nothing left to
    restore it: a superseded walk that is the first to see a store creates
    its source and conversation, which moves the population counter. The
    source is stamped, so the next walk is asked for and certifies again
    (#1146 S3 §6.2, extended from changed calls to new rows)."""
    root = world.tmp / AGY_APP
    _store(root, B.native_id(61), "keep")
    short = root / "conversations" / f"{B.native_id(62)}.db"
    make_store(short, [(10, gen_blob(primary=B.usage("short"), stamp=ts(B.BASE_TIME)))]
               if kind == "call" else [])

    def newer():
        short.unlink()
        assert world.sync(world.discover()).state == "complete"
    _at_phase(world, monkeypatch, "bind", newer)
    assert world.sync(world.discover()).state == "superseded"
    assert ("short" in world.calls()) == (kind == "call")
    assert _settled(world).state == "unsettled"
    _resettles(world)


def _case_probe_recorded_before_an_interruption(world, monkeypatch):
    """A probe's outcome changes coverage without stamping the source."""
    store = _store(world.tmp / AGY_APP, B.native_id(62), "breaks")
    world.sync(world.discover())
    store.write_bytes(b"not a database, but long enough to have a header" * 4)
    _interrupted(world, monkeypatch)
    (row,) = world.rows("SELECT last_walk_seq, last_probe_walk_seq, last_probe_outcome"
                        " FROM antigravity_sources WHERE canonical_path = ?",
                        (str(store.resolve()),))
    assert row[1] > row[0] and row[2] == wire.STORE_MALFORMED, row
    assert _settled(world).state == "unsettled"
    _resettles(world)


def _case_narrower_walk_after_an_interrupted_wide_one(world, monkeypatch):
    """A narrower walk shares the profile and finishes, but cannot vouch for
    the root it did not visit; for the narrower selection that root is only
    reported, while its folder exists."""
    profile = world.tmp / "p" / ".gemini"
    first, second = profile / "antigravity", profile / "antigravity-cli"
    _store(first, B.native_id(61), "one")
    _store(second, B.native_id(62), "two")
    wide, narrow = world.discover(first, second), world.discover(first)
    _interrupted(world, monkeypatch, wide)
    assert world.sync(narrow).state == "complete"
    assert _settled(world, wide).state == "unsettled"
    read = _settled(world, narrow)
    assert (read.state, read.unfinished_other_roots) == ("settled", 1)
    second.rename(second.with_name("moved"))
    assert _settled(world, narrow).unfinished_other_roots == 0
    second.with_name("moved").rename(second)
    _resettles(world, wide)
    assert _settled(world, narrow).unfinished_other_roots == 0


def _case_half_installed_store_from_an_older_version(world, monkeypatch):
    """A first walk that died after its installs leaves calls and no root."""
    _store(world.tmp / AGY_APP, B.native_id(61), "half")
    _interrupted(world, monkeypatch)
    assert world.calls() == ["half"]
    assert _settled(world).state == "unsettled"
    _resettles(world)


@pytest.mark.parametrize("phase", ["install", "finish"])
def test_contended_walk_never_settles(world, monkeypatch, phase):
    """Detects partly installed figures shown as final: a walk that lost its
    lock before an install or before the finish leaves the store unsettled,
    also when it could still write the finish row (``abandoned``)."""
    root = world.tmp / AGY_APP
    _store(root, B.native_id(61), "a")
    world.sync(world.discover())
    _store(root, B.native_id(62), "b")
    monkeypatch.setattr(world.ingest, "LOCK_TIMEOUT_S", 0.05)
    held = []
    _at_phase(world, monkeypatch, phase, lambda: held.append(_held_flock("CACHE_LOCK_PATH")))
    if phase == "install":
        # The lock frees again before the finish, which stamps the root.
        real = world.ingest._finish
        monkeypatch.setattr(world.ingest, "_finish",
                            lambda walk: (os.close(held.pop()), real(walk))[1])
    result = world.sync(world.discover())
    for fd in held:
        os.close(fd)
    assert result.state == "incomplete" and result.contended
    assert _settled(world).state == "unsettled"
    monkeypatch.setattr(world.ingest, "_PHASE_HOOK", None)
    if phase == "install":
        monkeypatch.setattr(world.ingest, "_finish", real)
    _resettles(world)


@pytest.mark.parametrize("allowed", [0, 1, 2])
def test_stopped_walk_writes_nothing_more_and_never_settles(world, monkeypatch, allowed):
    """Detects a dashboard that keeps writing after shutdown began, or a
    stopped walk taken for a finished one: once ``should_stop`` is true no
    write transaction starts and the walk ends contended."""
    root = world.tmp / AGY_APP
    _store(root, B.native_id(61), "a")
    world.sync(world.discover())
    _store(root, B.native_id(62), "b")
    phases = []
    monkeypatch.setattr(world.ingest, "LOCK_EVENT_HOOK",
                        lambda phase, event, _t: event == "acquired" and phases.append(phase))
    result = world.sync(world.discover(), should_stop=lambda: len(phases) >= allowed)
    assert phases == ["plan", "install"][:allowed], phases
    assert result.state == "incomplete" and result.contended
    monkeypatch.setattr(world.ingest, "LOCK_EVENT_HOOK", None)
    assert _settled(world).state == ("unsettled" if allowed == 2 else "settled")
    _resettles(world)


def _case_changed_incarnation(world, monkeypatch):
    """The last walk of a root under an earlier incarnation of the cache
    vouches for nothing in this one."""
    _store(world.tmp / AGY_APP, B.native_id(61), "a")
    world.sync(world.discover())
    with closing(_cache(world)) as conn:
        conn.execute("INSERT OR REPLACE INTO cache_meta (key, value) VALUES"
                     " ('cache_incarnation_id', 'another')")
        conn.commit()
    assert _settled(world).state == "unsettled"
    _resettles(world)


def _case_permanently_unreadable_root(world, monkeypatch):
    """A root that can never be read is a whole result with a named gap, not
    a store that stays on its old figures for good."""
    root = world.tmp / AGY_APP
    _store(root, B.native_id(61), "a")
    world.sync(world.discover())
    os.chmod(root / "conversations", 0)
    try:
        result = world.sync(world.discover())
    finally:
        os.chmod(root / "conversations", 0o755)
    assert result.state == "incomplete" and not result.contended
    read = _settled(world)
    assert (read.state, read.complete) == ("settled", False)
    assert read.at_or_after(result.walk_seq)


def _case_refill_but_not_owner_arming(world, monkeypatch):
    """A base-table refill is outstanding; the read models' own arming is
    not one."""
    db = sys.modules["_cctally_db"]
    _store(world.tmp / AGY_APP, B.native_id(61), "a")
    world.sync(world.discover())
    for origin, state in (("owner", "settled"), ("writer", "refill"), ("clear", "refill"),
                          ("fence", "refill")):
        with closing(_cache(world)) as conn:
            conn.execute("INSERT OR REPLACE INTO accounting_provider_state (provider, state,"
                         " rebuild_token, rebuild_origin, changed_at) VALUES ('antigravity',"
                         " 'rebuilding', 't', ?, '')", (origin,))
            conn.execute("INSERT OR IGNORE INTO cache_meta (key, value) VALUES (?, '1')",
                         (db.ACCOUNTING_FEED_ARMED_KEY,))
            conn.commit()
            assert db.accounting_provider_readiness(conn, "antigravity")[0] == "rebuilding"
        read = _settled(world)
        assert (read.state, read.ok) == (state, state == "settled"), origin


_SETTLED_CASES = {name[len("_case_"):]: fn for name, fn in list(globals().items())
                  if name.startswith("_case_")}


@pytest.mark.parametrize("case", sorted(_SETTLED_CASES))
def test_settled_rule_table(world, monkeypatch, case):
    """Detects partly installed or changed Antigravity figures published as
    final, or a whole result withheld for good (#1146 S3 §6.2): the store's
    own numbers decide, whichever process or version wrote them."""
    _SETTLED_CASES[case](world, monkeypatch)


def _mirror(root: Path, native: str, text: str = "hello") -> Path:
    path = root / "brain" / native / ".system_generated/logs/transcript.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"type": "PLANNER_RESPONSE", "content": text}) + "\n",
                    encoding="utf-8")
    return path


def _mirror_images(world) -> int:
    return world.rows("SELECT COUNT(*) FROM antigravity_images i JOIN antigravity_sources s"
                      " ON s.source_id = i.source_id WHERE s.kind = 'planner_mirror'")[0][0]


@pytest.mark.parametrize("absent_by", ["this-walk", "another-walk"])
def test_mirror_is_read_after_its_database_disappears(world, monkeypatch, absent_by):
    """Detects a conversation that vanishes from the dashboard until some
    unrelated change: its database is gone and only its mirror is left, but
    the walk that published the absence had already skipped the mirror. The
    walk says a mirror became readable, whichever walk recorded the absence,
    and the next one reads it (#1146 S3 §6.2)."""
    root = world.tmp / AGY_APP
    native = B.native_id(61)
    store = _store(root, native, "a")
    _mirror(root, native)
    assert not world.sync(world.discover()).mirror_pending
    if absent_by == "this-walk":
        store.unlink()
    else:
        # The database is back when the older walk lists it and gone for the
        # newer walk that the older one overlaps with at its child.
        store.unlink()
        real = world.ingest.snap.run_child

        def overlapped(request, **kwargs):
            monkeypatch.setattr(world.ingest.snap, "run_child", real)
            world.rows("SELECT 1")
            with closing(_cache(world)) as conn:
                conn.execute("UPDATE antigravity_sources SET present = 0"
                             " WHERE kind = 'conversation_db'")
                conn.commit()
            return real(request, **kwargs)
        _store(root, B.native_id(62), "other")  # gives the walk a child to run
        monkeypatch.setattr(world.ingest.snap, "run_child", overlapped)
    result = world.sync(world.discover())
    assert result.state == "complete" and result.mirror_pending
    assert _mirror_images(world) == 0
    after = world.sync(world.discover())
    assert not after.mirror_pending and _mirror_images(world) == 1


def test_undecodable_returned_database_causes_no_mirror_retry(world):
    """Detects a worker that walks the store every few seconds for ever: a
    database that came back undecodable still suppresses its mirror, so no
    walk reports one to read (#1146 S3 §6.2)."""
    root = world.tmp / AGY_APP
    native = B.native_id(61)
    store = _store(root, native, "a")
    _mirror(root, native)
    world.sync(world.discover())
    store.unlink()
    world.sync(world.discover())
    store.write_bytes(b"not a database, but long enough to have a header" * 4)
    for _ in range(2):
        result = world.sync(world.discover())
        assert result.state == "complete" and not result.mirror_pending


def _uncommit_tail(db: Path, keep: int) -> None:
    """Turn every frame after ``keep`` into a valid frame of an open
    transaction (commit field 0)."""
    wal = side(db, "-wal")
    data = bytearray(wal.read_bytes())
    frame = 24 + int.from_bytes(data[8:12], "big")
    for offset in range(32 + keep * frame, len(data) - frame + 1, frame):
        data[offset + 4:offset + 8] = bytes(4)
    big = int.from_bytes(data[:4], "big") == snap.WAL_MAGIC_BE
    wal.write_bytes(bytes(data))
    rechecksum_wal(wal, big)


@pytest.mark.parametrize("case, expected", [
    ("commit", "ambiguous"), ("commit-unchanged-unit", "ambiguous"),
    ("open-transaction", "clear"), ("bad-checksum", "clear"), ("old-salt", "clear"),
    ("published", "clear"), ("main-only-commit", "ambiguous"),
    ("main-only-restarted", "clear"), ("main-only-open-transaction", "clear"),
])
def test_ambiguous_tail_needs_a_commit_marker(tmp_path, case, expected):
    """Detects a new call that appears only at the next unrelated change (a
    commit whose publication touches the shared memory alone), and a store
    probed for ever because of ordinary leftovers: only a valid committed
    frame after the published endpoint makes a tail ambiguous (#1146 S3
    §6.2)."""
    db, shm_a, shm_b = paused_producer(tmp_path)
    wal, shm = side(db, "-wal"), side(db, "-shm")
    published = snap.parse_index_header(shm_a).max_frame
    page = int.from_bytes(wal.read_bytes()[8:12], "big")
    tail = 32 + published * (24 + page)
    if case == "open-transaction":
        _uncommit_tail(db, published)
    elif case == "bad-checksum":
        corrupt(wal, tail + 24 + 5)
    elif case == "old-salt":
        corrupt(wal, tail + 9)
    elif case == "published":
        shm.write_bytes(shm_b)
    elif case.startswith("main-only"):
        rewrite_index(shm, max_frame=0)
        if case == "main-only-restarted":
            # A restart advances the index's first salt and leaves the
            # checkpointed frames in the file under the old one.
            raw = bytearray(shm.read_bytes())
            salt = (int.from_bytes(raw[32:36], "big") + 1) & 0xFFFFFFFF
            raw[32:36] = salt.to_bytes(4, "big")
            shm.write_bytes(bytes(raw))
            rewrite_index(shm)
        elif case == "main-only-open-transaction":
            _uncommit_tail(db, 0)
    request = {"scratch": scratch_dir(tmp_path), "units": [unit_for(db, "c")]}
    _parsed, out = run_in_process(request)
    line = json.loads(out.split(b"\n")[0])
    if case == "commit-unchanged-unit":
        request["units"][0]["expected_fingerprint"] = line["fingerprint"]
        _parsed, out = run_in_process(request)
        line = json.loads(out.split(b"\n")[0])
        assert line["outcome"] == snap.OUTCOME_UNCHANGED
    else:
        assert line["outcome"] == snap.OUTCOME_ADMITTED, line
    assert line["tail"] == expected
    assert snap.parse_child_output(_parsed, out).units["c"].tail == expected


def test_probe_reports_a_published_commit_without_reading_rows(world):
    """Detects a call written while the producer had not yet published it
    and then never picked up: the sync names the ambiguous store with the
    endpoint it read, and a later header probe returns another endpoint once
    the commit is published. The probe needs no scratch, touches no producer
    file and calls a missing store unreadable (#1146 S3 §6.2)."""
    live, _shm_a, shm_b = paused_producer(world.tmp / "paused")
    home = world.tmp / "paused/home"
    db = str(live.resolve())
    result = world.sync(world.discover(home=home))
    assert result.state == "complete" and result.ambiguous_tails == (db,)
    baseline = result.tail_endpoints[db]
    before = tree_state(home)

    def probe(*paths):
        started = []
        found = snap.probe_endpoints(paths, on_start=started.append, argv=TEST_CHILD_ARGV)
        assert len(started) == 1 and started[0].returncode == 0
        return found
    missing = str(live.with_name("missing.db"))
    assert probe(db, missing) == {db: baseline, missing: "unreadable"}
    assert tree_state(home) == before
    side(live, "-shm").write_bytes(shm_b)
    assert probe(db)[db] not in (baseline, "unreadable")
    assert snap.probe_endpoints(()) == {}
    after = world.sync(world.discover(home=home))
    assert after.ambiguous_tails == () and "paused-b" in world.calls()
    assert not list((world.app_dir / snap.SCRATCH_DIRNAME).iterdir())


def test_fingerprint_changes_for_each_input(world, monkeypatch):
    """Detects a change the dashboard never notices, or a sweep that asks
    for a walk on every pass: the fingerprint is stable over an unchanged
    tree and changes for each thing a walk would read differently, and it
    opens no producer file (#1146 S3 §6.2)."""
    ingest = world.ingest
    root = world.tmp / AGY_APP
    native = B.native_id(61)
    store = _store(root, native, "a")
    mirror = _mirror(root, native)
    real_open = os.open

    def guarded(path, *args, **kwargs):
        assert not str(path).startswith(str(root)), "a sweep opened a producer file"
        return real_open(path, *args, **kwargs)

    def take(incarnation="i"):
        with monkeypatch.context() as patch:
            patch.setattr(os, "open", guarded)
            return ingest.inventory_fingerprint(world.discover(), incarnation=incarnation)
    seen = [take()]
    assert take() == seen[0], "an unchanged tree keeps its fingerprint"
    shm = side(store, "-shm")

    def touch_shm():
        shm.write_bytes(b"x" * 64)

    def same_size_rewrite():
        data = store.read_bytes()
        store.write_bytes(data)
        os.utime(store, ns=(1, 1))

    steps = {
        "same-size rewrite": same_size_rewrite,
        "wal": lambda: side(store, "-wal").write_bytes(b"w"),
        "shm presence": touch_shm,
        "mirror": lambda: mirror.write_text("{}\n", encoding="utf-8"),
        "legacy pb": lambda: (root / "conversations/old.pb").write_bytes(b"p"),
        "new store": lambda: _store(root, B.native_id(62), "b"),
        "irregular store": lambda: (store.rename(store.with_name("kept")),
                                    store.symlink_to(store.with_name("kept"))),
        "another root": lambda: (world.tmp / ".gemini/antigravity-cli/conversations").mkdir(
            parents=True),
        "unreadable root": lambda: (
            shutil.rmtree(world.tmp / ".gemini/antigravity-cli/conversations"),
            (world.tmp / ".gemini/antigravity-cli/conversations").write_bytes(b"")),
        "decoder": lambda: monkeypatch.setattr(wire, "DECODER_REVISION", 977),
    }
    for name, change in steps.items():
        change()
        seen.append(take())
        assert len(set(seen)) == len(seen), name
    assert take("another incarnation") not in seen
    # The shared memory's own times change on every read by the producer.
    os.utime(shm, ns=(5, 5))
    assert take() == seen[-1]


# ── collection (§6.3) ─────────────────────────────────────────────────────

def _derived(world) -> dict:
    return {table: set(world.rows("SELECT " + columns + " FROM " + table)) for table, columns in (
        ("antigravity_image_members", "source_id, image_seq, observation_id"),
        ("antigravity_images", "source_id, image_seq"),
        ("antigravity_walks", "walk_seq"))}


def _keep_oracle(world) -> dict:
    """The §6.3 keep table, computed row by row from the whole store."""
    rows = _derived(world)
    current = dict(world.rows("SELECT source_id, current_image_seq FROM antigravity_sources"))
    newest: dict = {}
    for source, seq, obs in rows["antigravity_image_members"]:
        newest[obs] = max(newest.get(obs, 0), seq)
    members = {m for m in rows["antigravity_image_members"]
               if m[1] == current.get(m[0]) or m[1] == newest[m[2]]}
    top: dict = {}
    for source, seq in rows["antigravity_images"]:
        top[source] = max(top.get(source, 0), seq)
    referenced = {(m[0], m[1]) for m in members}
    images = {i for i in rows["antigravity_images"]
              if i in referenced or i[1] in (current.get(i[0]), top[i[0]])}
    walks = world.rows("SELECT walk_seq, selection_digest, cache_incarnation, state,"
                       " finished_utc FROM antigravity_walks")
    keep = {w[0] for w in walks if w[3] == "running"}
    keep |= {r[0] for r in world.rows("SELECT last_walk_seq FROM antigravity_roots")}
    for group in {(w[1], w[2]) for w in walks}:
        complete = [w[0] for w in walks if (w[1], w[2]) == group and w[3] == "complete"]
        keep |= {max(complete)} if complete else set()
    for digest in {w[1] for w in walks}:
        finished = [(w[4], w[0]) for w in walks if w[1] == digest and w[4]]
        keep |= {max(finished)[1]} if finished else set()
    return {"antigravity_image_members": members, "antigravity_images": images,
            "antigravity_walks": {(w[0],) for w in walks if w[0] in keep}}


def _everything_a_user_sees(world, discoveries) -> list:
    """Every stored call, role, coverage result, certification and settled
    identity, for each selection."""
    report = importlib.import_module("_lib_antigravity_report")
    out = [world.attempts(), _present(world)]
    with closing(_cache(world)) as conn:
        out.append(conn.execute(
            "SELECT o.id, o.attempt_id, (SELECT m.role FROM antigravity_image_members m"
            " WHERE m.observation_id = o.id ORDER BY m.image_seq DESC LIMIT 1)"
            " FROM antigravity_observations o ORDER BY o.id").fetchall())
        for discovery in discoveries:
            selection = world.ingest.resolve_selection(conn, discovery)
            out.append(world.ingest.read_attempts(conn, selection, resolved_only=False))
            out.append(world.ingest.admission(conn, selection))
            out.append(report.antigravity_coverage(
                conn, selection, None, app_dir=world.app_dir, discovery=discovery))
            conn.commit()
            out.append(_settled(world, discovery, conn))
    return out


def _session_store(world, monkeypatch):
    """Two priced conversations and one whose model has no price, and a run
    of `antigravity <argv>` over them."""
    root = world.tmp / AGY_APP
    monkeypatch.setenv("ANTIGRAVITY_DATA_DIR", str(root))
    monkeypatch.setenv("COLUMNS", "260")

    def conversation(index, model, *tokens):
        make_store(root / "conversations" / f"{B.native_id(index)}.db", [
            (n + 1, gen_blob(
                primary=B.usage(f"r{index}-{n}", tokens=(count, 20, None, 0, 10, 10)),
                model=model, stamp=ts(B.BASE_TIME + index + n)))
            for n, count in enumerate(tokens)])

    conversation(71, "gemini-3.6-flash", 1_000_000)
    conversation(72, "gemini-3.6-flash", 2_000_000, 3_000_000)
    conversation(73, "no-such-model", 4_000_000)
    return conversation


def test_1278_antigravity_session_options(world, monkeypatch, capsys):
    """Detects one session shown with another one's missing price, an id that
    the JSON prints and `--id` does not take, a session without a price
    ranked above a priced one, and a capped artifact whose total or notes
    count sessions that it does not show."""
    _session_store(world, monkeypatch)
    monkeypatch.setenv("CCTALLY_AS_OF", "2026-12-31T00:00:00Z")

    def run(*argv, code=0):
        capsys.readouterr()
        try:
            got = world.ns["main"](["antigravity", "session", "--tz", "utc", *argv])
        except SystemExit as exited:
            got = exited.code
        shown = capsys.readouterr()
        assert got == code, shown.err
        return shown.err if code else shown.out

    def data(*argv):
        return json.loads(run("--json", *argv))

    every = data()
    cheap, dear, unpriced = every["sessions"]
    assert every["totals"]["costComplete"] is False and unpriced["costUSD"] is None
    missing = "could not be priced"
    for key in ("sessionId", "conversationKey"):
        one = data("--id", cheap[key])
        (row,) = one["sessions"]
        assert row["costUSD"] == one["totals"]["costUSD"] == cheap["costUSD"]
        assert row["costComplete"] is one["totals"]["costComplete"] is True
        assert missing not in run("-i", cheap[key])
    assert missing in run("--id", unpriced["sessionId"])
    none = data("--id", cheap["sessionId"][:-1])
    assert (none["status"], none["sessions"], none["totals"]["calls"]) == ("empty", [], 0)
    assert run("--id", "").startswith("No Antigravity usage data found")

    for width in ("260", "120", "80"):    # a cut name does not tell which model it is
        monkeypatch.setenv("COLUMNS", width)
        table = run("-b").split("\n\n")[1]
        assert re.findall(r"(?m)^[|│] ([a-z]\S+) ", table) == [
            "gemini-3.6-flash", "gemini-3.6-flash", "no-such-model"], table
        assert len({len(line) for line in table.splitlines()}) == 1, table
    share = ("--format", "md", "--output", "-")
    for output in (("--json",), share):
        strip = re.compile(r'"lastSyncUtc": "[^"]+"')
        assert strip.sub("", run("-b", *output)) == strip.sub("", run(*output))

    def rows(text):
        return [[cell.strip() for cell in line.split("|")[1:-1]]
                for line in text.splitlines() if re.match(r"\| Session \d", line)]

    def money(*sessions):
        return f"${sum(s['costUSD'] for s in sessions):,.2f}"

    assert [row[-1] for row in rows(run(*share))] == [money(cheap), money(dear), "—"]
    two = run("--top-n", "2", *share)
    assert [row[-1] for row in rows(two)] == [money(dear), money(cheap)]
    assert money(cheap, dear) in two and money(cheap, dear) + "*" not in two
    assert missing not in two and "Top 2" in two
    three = run("--top-n", "3", *share)
    assert [row[-1] for row in rows(three)] == [money(dear), money(cheap), "—"]
    assert missing in three and "Top 3" not in three
    assert "--top-n" in run("--top-n", "0", *share, code=2)
    assert run("--reveal-projects", *share).replace(
        "anonymized: false", "anonymized: true") == run(*share)


def test_1278_antigravity_no_sync_reads_what_is_stored(world, monkeypatch, capsys):
    """Detects `--no-sync` that still walks the Antigravity folders or drains
    quota receipts: a user who chose it for a quick or a read-only look waits
    for the whole sync."""
    import _cctally_antigravity_quota as quota
    conversation = _session_store(world, monkeypatch)

    def calls(leaf, *argv):
        capsys.readouterr()
        assert world.ns["main"](["antigravity", leaf, "--json", *argv]) == 0
        return json.loads(capsys.readouterr().out)["totals"]["calls"]

    asked = []
    monkeypatch.setattr(quota, "cli_drain", lambda *_a, **_k: asked.append("drain"))
    monkeypatch.setattr(quota.AR, "ensure_evaluated",
                        lambda _dir, *, no_sync: asked.append(no_sync))
    assert calls("session") == 4
    conversation(74, "gemini-3.6-flash", 10)
    for leaf in ("daily", "monthly", "weekly", "session"):
        for argv in (("--no-sync",), ("--no-sync", "--no-offline"), ("--offline",)):
            assert calls(leaf, *argv) == 4, (leaf, argv)
    assert asked == [True] * 3    # `weekly`: no drain, and no new evaluation
    assert calls("weekly") == 5 and asked[3:] == ["drain", False]


def test_collection_reaches_the_keep_set(world, monkeypatch):
    """Detects lost history: every stored call, role, certification, count
    and settled identity is the same before and after collection, which ends
    at exactly the §6.3 keep set and stays there. It also detects collection
    that never frees anything, that waits behind another writer, or that
    acts on rows another writer changed since it looked (#1146 S3 §6.3)."""
    ingest = world.ingest
    collect = ingest.collect_derived_history
    monkeypatch.setattr(ingest, "collect_derived_history", lambda conn, **_k: None)
    root = world.tmp / AGY_APP
    other = world.tmp / "p/.gemini/antigravity-backup"
    generations = [(i, gen_blob(primary=B.usage(f"r{i}"), stamp=ts(B.BASE_TIME + i)))
                   for i in range(450)]
    store = make_store(root / "conversations" / f"{B.native_id(61)}.db", generations)
    gone = _store(root, B.native_id(62), "gone")
    _store(other, B.native_id(63), "backup")
    default, override = world.discover(), world.discover(other)
    for discovery in (default, default, override, override):
        world.sync(discovery, rebuild=True)
    # Rows that vanish from later images, a store that disappears, a
    # superseded image, an interrupted walk and an incomplete one.
    with closing(sqlite3.connect(store)) as db:
        db.execute("DELETE FROM gen_metadata WHERE idx < 40")
        db.commit()
    gone.unlink()
    world.sync(default)
    _at_phase(world, monkeypatch, "bind", lambda: world.sync(world.discover(), rebuild=True))
    assert world.sync(default, rebuild=True).state == "superseded"
    _interrupted(world, monkeypatch, default, at="install")
    os.chmod(root / "conversations", 0)
    try:
        assert world.sync(default).state == "incomplete"
    finally:
        os.chmod(root / "conversations", 0o755)
    assert world.sync(default).state == "complete"

    discoveries = (default, override)
    seen = _everything_a_user_sees(world, discoveries)
    start, keep = _derived(world), _keep_oracle(world)
    assert all(keep[t] < start[t] for t in start), "validity: each relation has rows to free"
    assert len(start["antigravity_image_members"] - keep["antigravity_image_members"]) > 1024

    def run(**kwargs):
        with closing(_cache(world)) as conn:
            timeout = conn.execute("PRAGMA busy_timeout").fetchone()
            result = collect(conn, **kwargs)
            assert conn.execute("PRAGMA busy_timeout").fetchone() == timeout
            assert not conn.in_transaction
            return result

    # Another writer holds the lock: collection skips at once.
    fd = _held_flock("CACHE_LOCK_PATH")
    began = time.monotonic()
    held = run()
    os.close(fd)
    assert held.skipped == "busy" and time.monotonic() - began < 1.0
    # So it does while the base tables are being refilled.
    readiness = sys.modules["_cctally_db"]
    with monkeypatch.context() as patch:
        patch.setattr(readiness, "accounting_provider_readiness",
                      lambda _conn, _provider: ("rebuilding", "t", "writer"))
        assert run().skipped == "refill"
    assert _derived(world) == start

    # Another writer moves the current image between the look and the
    # delete: the rows it now points at survive.
    moved = []

    def move(phase, event, _t):
        if (phase, event) == ("collect", "acquired") and not moved:
            with closing(sqlite3.connect(sys.modules["_cctally_core"].CACHE_DB_PATH)) as conn:
                source, seq = conn.execute(
                    "SELECT source_id, current_image_seq FROM antigravity_sources"
                    " WHERE canonical_path = ?", (str(store.resolve()),)).fetchone()
                conn.execute("UPDATE antigravity_sources SET current_image_seq = 1"
                             " WHERE source_id = ?", (source,))
                conn.commit()
            moved.append((source, seq))
    monkeypatch.setattr(ingest, "LOCK_EVENT_HOOK", move)
    first = run()
    monkeypatch.setattr(ingest, "LOCK_EVENT_HOOK", None)
    (source, seq), = moved
    assert {m for m in start["antigravity_image_members"] if m[:2] == (source, 1)} <= (
        _derived(world)["antigravity_image_members"])
    with closing(_cache(world)) as conn:
        conn.execute("UPDATE antigravity_sources SET current_image_seq = ?"
                     " WHERE source_id = ?", (seq, source))
        conn.commit()
    assert first.members <= 512

    # Each later pass resumes from the stored cursor and is bounded.
    freed, cursors = [], set()
    for _ in range(40):
        result = run()
        assert result.skipped is None
        assert result.members + result.images + result.walks <= 512
        freed.append(result.members)
        cursors.add(world.rows("SELECT value FROM cache_meta WHERE key ="
                               " 'antigravity_retention_cursor'")[0][0])
        if _derived(world) == keep:
            break
    assert _derived(world) == keep and _keep_oracle(world) == keep
    assert len(cursors) > 2 and sum(1 for n in freed if n) > 1
    assert _everything_a_user_sees(world, discoveries) == seen
    for _ in range(4):
        run()
    assert _derived(world) == keep

    # A sync frees what it made redundant itself, at once.
    monkeypatch.setattr(ingest, "collect_derived_history", collect)
    world.sync(default, rebuild=True)
    assert _derived(world) == _keep_oracle(world)


def test_prune_feed_if_due_and_the_legacy_owed_signal(world, monkeypatch):
    """Detects accounting events kept for ever once Antigravity activity
    stops, a prune that waits behind another writer, and a legacy catch-up
    kept awake by a prune it never serves (#1146 S3 §6.3)."""
    owner = importlib.import_module("_cctally_read_model_owner")
    _store(world.tmp / AGY_APP, B.native_id(61), "a")
    world.sync(world.discover())
    due = [True]
    pruned = []
    monkeypatch.setattr(owner, "_prune_due", lambda _c, provider, _now: due[0])

    def prune(_conn, provider, **_kwargs):
        pruned.append(provider)
        due[0] = False
        return 1
    monkeypatch.setattr(owner, "prune_feed", prune)
    with closing(_cache(world)) as conn:
        fd = _held_flock("CACHE_LOCK_ANTIGRAVITY_PATH")
        assert world.ingest.prune_feed_if_due(conn) == "busy"
        os.close(fd)
        assert pruned == []
        assert world.ingest.prune_feed_if_due(conn) == "pruned" and pruned == ["antigravity"]
        assert world.ingest.prune_feed_if_due(conn) == "not_due"
    monkeypatch.setattr(owner, "_PRUNE_OWED", {("store", "antigravity")})
    assert not owner._prune_owed("store")
    owner._PRUNE_OWED.add(("store", "codex"))
    assert owner._prune_owed("store")


# ══ `antigravity weekly` by quota week (#1267) ════════════════════════════

_WKS_NOW = "12-16T12:00"
_WKS_MODELS = {"g": "gemini-4-hydrogen", "c": "claude-sonnet-4-6", "?": "mystery-1"}
_WKS_A, _WKS_B = "alpha@example.invalid", "beta@example.invalid"


def _wks_at(text: str) -> dt.datetime:
    return dt.datetime.fromisoformat(f"2026-{text}").replace(tzinfo=AGQ_UTC)


def _wks(text: str) -> str:
    """``12-06T10:00`` as the instant that the command writes."""
    return f"2026-{text}:00Z"


def _wks_store(base: Path, monkeypatch, *, calls, quota=()) -> _AgrStore:
    """``calls``: ``(at, model)``, the n-th with ``2**n`` input tokens, so a
    sum names its calls. ``quota``: ``(at, bucket, reset, percent[, fields])``,
    one receipt each, through the real journal."""
    home = base / "home"
    (home / ".gemini" / "antigravity-cli").mkdir(parents=True)
    world = make_world(base / "data", monkeypatch)
    store = _AgrStore(base / "data", monkeypatch, ns=world.ns)
    store.world, store.home = world, home
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CCTALLY_AS_OF", _wks(_WKS_NOW))
    if calls:
        conversations = home / ".gemini" / "antigravity" / "conversations"
        conversations.mkdir(parents=True)
        make_store(conversations / f"{B.native_id(1267)}.db", [
            (n + 1, gen_blob(
                primary=B.usage(f"resp-weeks-{n}", tokens=(2 ** n, 30, None, 0, 10, 20)),
                model=_WKS_MODELS[model], stamp=ts(int(_wks_at(at).timestamp()))))
            for n, (at, model) in enumerate(calls)])
        world.sync(world.ingest.discover_antigravity_stores(
            home=home, env={"HOME": str(home)}))
    if quota:
        store.append(*_wks_receipts(quota))
        store.ingest()
    return store


def _wks_receipts(quota) -> list:
    return [agc_obs(captured=_wks_at(at), nonce=5000 + n,
                    resets={bucket: _wks_at(reset)}, used={bucket: percent},
                    **(fields[0] if fields else {}))
            for n, (at, bucket, reset, percent, *fields) in enumerate(quota)]


def _wks_calls(figures: "dict | None") -> "set[int] | None":
    tokens = figures and figures["inputTokens"]
    if tokens is None:
        return None
    return {bit for bit in range(tokens.bit_length()) if tokens >> bit & 1}


def _wks_json(store, capsys, *argv) -> dict:
    return _agr_json(store, capsys, "antigravity", "weekly", "--tz", "utc", *argv)


def _wks_percent(row: dict) -> "float | None":
    """A stored fraction gives ``30.000000000000004`` for 30%."""
    return None if row["usedPct"] is None else round(row["usedPct"], 9)


def _wks_sections(payload: dict) -> "dict[str, tuple]":
    """``{label: (state, rows, outside)}``, a row as bounds, source, calls and
    percent."""
    return {section["label"]: (
        section["state"],
        [(row["weekStartAt"], row["weekEndAt"], row["weekSource"], _wks_calls(row),
          _wks_percent(row)) for row in payload["weekly"]
         if row["section"] == section["key"]],
        _wks_calls(section["outside"])) for section in payload["sections"]}


#: Both limits: weeks before the first recorded one, a gap, a reset to 20%
#: inside a week, an open week, and a call of a model that no limit names.
_WKS_CALLS = [
    ("11-13T00:00", "g"), ("11-25T00:00", "g"), ("12-02T00:00", "g"),
    ("12-04T00:00", "g"), ("12-06T10:00", "g"), ("12-12T00:00", "g"),
    ("12-06T00:00", "c"), ("12-13T00:00", "c"), ("12-12T01:00", "?")]
_WKS_QUOTA = [
    ("11-30T00:00", "gemini-weekly", "12-01T09:00", 30.0),
    ("12-05T10:00", "gemini-weekly", "12-10T09:00", 50.0),
    ("12-05T11:00", "gemini-weekly", "12-10T09:00", 49.5),
    ("12-06T10:00", "gemini-weekly", "12-10T09:00", 20.0),
    ("12-06T10:20", "gemini-weekly", "12-10T09:00", 20.0),
    ("12-06T10:40", "gemini-weekly", "12-10T09:00", 20.3),
    ("12-08T00:00", "gemini-weekly", "12-10T09:00", 26.0),
    ("12-08T01:00", "gemini-weekly", "12-10T09:00", 26.2),
    ("12-15T00:00", "gemini-weekly", "12-17T15:00", 12.0),
    ("12-07T00:00", "3p-weekly", "12-12T00:00", 20.0),
    ("12-15T00:00", "3p-weekly", "12-19T00:00", 2.0)]
_WKS_GEMINI = [
    (_wks("11-10T09:00"), _wks("11-17T09:00"), "extrapolated", {0}, None),
    (_wks("11-24T09:00"), _wks("12-01T09:00"), "reset", {1}, 30.0),
    (_wks("12-03T09:00"), _wks("12-06T10:00"), "reset", {3}, 49.5),
    (_wks("12-06T10:00"), _wks("12-10T09:00"), "reset", {4}, 26.2),
    (_wks("12-10T15:00"), _wks("12-17T15:00"), "reset", {5}, 12.0)]
_WKS_THIRD = [
    (_wks("12-05T00:00"), _wks("12-12T00:00"), "reset", {6}, 20.0),
    (_wks("12-12T00:00"), _wks("12-19T00:00"), "reset", {7}, 2.0)]


def test_1267_every_antigravity_call_is_in_its_week_or_outside(
        tmp_path, monkeypatch, capsys):
    """Usage counted twice, lost, or put on the other limit or in the wrong
    week around a gap and a reset; a cost that stands for usage before the
    reset; and a zero where a third-party cost is unknown."""
    store = _wks_store(tmp_path, monkeypatch, calls=_WKS_CALLS, quota=_WKS_QUOTA)
    payload = _wks_json(store, capsys)
    assert (payload["schemaVersion"], payload["weekBasis"], payload["status"]) == (
        2, "reset", "ok")
    assert _wks_sections(payload) == {
        "Gemini weekly": ("ok", _WKS_GEMINI, {2}),
        "Third-party weekly": ("ok", _WKS_THIRD, None)}
    (odd,) = payload["unassigned"]
    assert (odd["bucketId"], odd["reason"], _wks_calls(odd)) == (
        None, "unidentified_model", {8})
    assert _wks_calls(payload["totals"]) == set(range(9))
    gemini, third = payload["sections"]
    rows = {row["weekStartAt"]: row for row in payload["weekly"]}
    assert gemini["totals"]["costUSD"] == pytest.approx(sum(
        part["costUSD"] for part in (gemini["outside"], *(
            row for row in payload["weekly"] if row["section"] == gemini["key"]))), abs=1e-9)
    assert (third["totals"]["costUSD"], third["totals"]["calls"]) == (None, 2)
    # The week that a reset to 20% opened used 6.2 points, not 26.2.
    for start, points in (("11-24T09:00", 30.0), ("12-06T10:00", 6.2)):
        row = rows[_wks(start)]
        assert row["dollarsPerPercent"] == pytest.approx(row["costUSD"] / points, abs=1e-12)
    for start, _end, _source, _calls, _used in _WKS_THIRD:
        row = rows[start]
        assert (row["dollarsPerPercent"], row["costUSD"], row["totalTokens"],
                row["dollarsPerPercentWithheldReason"]) == (
            None, None, None, "third_party_pricing_unverified")

    # The parts of each week are those of `quota blocks`.
    blocks = _agr_json(store, capsys, *_AGR_QUOTA, "blocks", "--no-sync")["blocks"]
    recorded = [(s["startAt"], s["endAt"], s["usedPercent"]) for block in blocks
                for s in block.get("segments") or [
                    {"startAt": block["nominalStartAt"], "endAt": block["endsAt"],
                     "usedPercent": block["currentPercent"]}]]
    assert sorted(recorded) == sorted(
        (row["weekStartAt"], row["weekEndAt"], row["usedPct"])
        for row in payload["weekly"] if row["weekSource"] == "reset")

    # A range keeps its first week whole. What was recorded after its end is
    # not known in it: the next week has no row yet and its call is outside.
    early = _wks_json(store, capsys, "--since", "2026-11-28", "--until", "2026-12-04")
    assert _wks_sections(early) == {
        "Gemini weekly": ("ok", [_WKS_GEMINI[1]], {2, 3}),
        "Third-party weekly": ("ok", [], None)}
    assert early["unassigned"] == []

    calendar = _wks_json(store, capsys, "--calendar-weeks")
    assert list(calendar) == ["schemaVersion", "status", "weekly", "totals", "coverage",
                              "weekBasis", "weekStartDay"]
    assert (calendar["schemaVersion"], calendar["weekBasis"], calendar["weekStartDay"]) == (
        1, "calendar", "monday")
    assert calendar["totals"] == payload["totals"]
    assert [row["week"] for row in calendar["weekly"]] == [
        "2026-11-09", "2026-11-23", "2026-11-30", "2026-12-07"]


def test_1267_an_antigravity_rate_that_would_mislead_is_blank(
        tmp_path, monkeypatch, capsys):
    """A `$/1%` from a meter that moved less than a point, or from a cost that
    leaves calls out (G8)."""
    store = _wks_store(tmp_path, monkeypatch, calls=[
        # Before the first dated price of the model, and after it.
        ("11-12T00:00", "g"), ("11-13T00:00", "g"), ("12-13T00:00", "g")], quota=[
        ("11-16T00:00", "gemini-weekly", "11-17T00:00", 30.0),
        ("12-15T00:00", "gemini-weekly", "12-19T00:00", 0.8)])
    rows = _wks_json(store, capsys)["weekly"]
    assert [(row["unpricedCalls"], row["costUSD"] is None, row["dollarsPerPercent"],
             row["dollarsPerPercentWithheldReason"]) for row in rows] == [
        (1, False, None, "unpriced_calls"), (0, False, None, "below_one_point")]


def test_1267_antigravity_weeks_wait_while_resets_are_looked_for(
        tmp_path, monkeypatch, capsys):
    """Weeks or percents from a history that may still change, calendar weeks
    that stand in for them, or usage that disappears meanwhile (G5 case 0)."""
    store = _wks_store(tmp_path, monkeypatch, calls=_WKS_CALLS, quota=_WKS_QUOTA[:-2])
    store.rebuild()
    payload = _wks_json(store, capsys, "--offline")
    assert payload["weekly"] == []
    assert _wks_sections(payload) == {
        "Gemini weekly": ("pending", [], {0, 1, 2, 3, 4, 5}),
        # Nothing was ever recorded of this limit: that is not known yet.
        "Third-party weekly": ("pending", [], {6, 7})}
    assert {section["withheldReason"] for section in payload["sections"]} == {
        "quotaResetsPending"}
    assert _wks_calls(payload["totals"]) == set(range(9))
    import _cctally_antigravity_quota as AQ
    assert AQ.PENDING_LINE in _agr_cli(
        store, capsys, "antigravity", "weekly", "--offline")
    # Without `--offline` the command looks for them itself.
    assert _wks_sections(_wks_json(store, capsys))["Gemini weekly"][0] == "ok"


def test_1267_a_limit_without_history_has_calendar_weeks(tmp_path, monkeypatch, capsys):
    """Usage without any recorded week that vanishes, is called unassigned
    because two accounts show a 5-hour quota, or gets a guessed week."""
    store = _wks_store(tmp_path, monkeypatch, calls=_WKS_CALLS, quota=[
        ("12-15T00:00", "gemini-5h", "12-15T04:00", 12.0),
        ("12-15T01:00", "gemini-5h", "12-15T04:00", 13.0, {"email": _WKS_B})])
    payload = _wks_json(store, capsys)
    assert _wks_sections(payload) == {
        "Gemini weekly": ("no_history", [
            (_wks("11-09T00:00"), _wks("11-16T00:00"), "calendar", {0}, None),
            (_wks("11-23T00:00"), _wks("11-30T00:00"), "calendar", {1}, None),
            (_wks("11-30T00:00"), _wks("12-07T00:00"), "calendar", {2, 3, 4}, None),
            (_wks("12-07T00:00"), _wks("12-14T00:00"), "calendar", {5}, None)], None),
        "Third-party weekly": ("no_history", [
            (_wks("11-30T00:00"), _wks("12-07T00:00"), "calendar", {6}, None),
            (_wks("12-07T00:00"), _wks("12-14T00:00"), "calendar", {7}, None)], None)}
    assert [entry["reason"] for entry in payload["unassigned"]] == ["unidentified_model"]
    assert "No quota history" in _agr_cli(store, capsys, "antigravity", "weekly")


_WKS_OTHER_HOME = {"profile_root": "/home/other/.gemini/antigravity-cli"}
_WKS_NOBODY = {"email": None}


@pytest.mark.parametrize("quota, owners, reason", [
    # Two real accounts, one of them with a 5-hour quota alone: nobody.
    ([("12-14T00:00", "gemini-weekly", "12-17T00:00", 30.0),
      ("12-15T00:00", "gemini-5h", "12-15T04:00", 3.0, {"email": _WKS_B})],
     [None], "multiple_accounts_spend_unattributed"),
    # One account in two profiles: the newest weekly reading.
    ([("12-14T00:00", "gemini-weekly", "12-17T00:00", 30.0),
      ("12-15T00:00", "gemini-weekly", "12-19T00:00", 9.0, _WKS_OTHER_HOME)],
     [None, {0}], None),
    # Readings without an account do not compete with a real one.
    ([("12-14T00:00", "gemini-weekly", "12-17T00:00", 30.0),
      ("12-15T00:00", "gemini-weekly", "12-19T00:00", 9.0, _WKS_NOBODY)],
     [{0}, None], None),
    ([("12-15T00:00", "gemini-weekly", "12-19T00:00", 9.0, _WKS_NOBODY)], [{0}], None),
    ([("12-14T00:00", "gemini-weekly", "12-17T00:00", 30.0, _WKS_NOBODY),
      ("12-15T00:00", "gemini-weekly", "12-19T00:00", 9.0,
       {**_WKS_NOBODY, **_WKS_OTHER_HOME})], [None, None], "profiles_without_account"),
])
def test_1267_who_owns_the_antigravity_calls(
        tmp_path, monkeypatch, capsys, quota, owners, reason):
    """One account's usage under another's percent, or one profile's calls
    that another one's selector takes over (G5, W7)."""
    store = _wks_store(tmp_path, monkeypatch, calls=[("12-13T00:00", "g")], quota=quota)
    payload = _wks_json(store, capsys)
    gemini = [s for s in payload["sections"] if s["bucketId"] == "gemini-weekly"]
    rows = {s["key"]: [r for r in payload["weekly"] if r["section"] == s["key"]]
            for s in gemini}
    # Each row's percent names its identity.
    shown = sorted(((_wks_percent(rows[s["key"]][0]), _wks_calls(rows[s["key"]][0]),
                     rows[s["key"]][0]["figuresWithheldReason"]) for s in gemini),
                   key=lambda row: -row[0])
    withheld = reason or "counted_in_another_section"
    assert shown == [(used, calls, None if calls else withheld) for used, calls in zip(
        sorted((row[3] for row in quota if row[1] == "gemini-weekly"), reverse=True),
        owners)]
    assert [(e["bucketId"], e["reason"], _wks_calls(e)) for e in payload["unassigned"]] == (
        [("gemini-weekly", reason, {0})] if reason else [])
    assert _wks_calls(payload["totals"]) == {0}
    # A selector takes sections; the owner keeps its calls.
    for section in gemini:
        alone = _wks_json(store, capsys, "--bucket", "gemini-weekly",
                          "--profile", section["profileKey"][:12])
        mine = [s for s in gemini if s["profileKey"] == section["profileKey"]]
        assert [s["key"] for s in alone["sections"]] == [s["key"] for s in mine]
        assert alone["weekly"] == [r for s in mine for r in rows[s["key"]]]
        assert alone["unassigned"] == [e for e in payload["unassigned"]]


def test_1267_a_past_report_knows_only_what_was_recorded_by_then(
        tmp_path, monkeypatch, capsys):
    """A week divided by a reset that nobody could know of at the end of the
    report, and calls that a profile recorded later takes over (G2, G2a)."""
    later = ("12-14T00:00", "gemini-weekly", "12-19T00:00", 9.0, _WKS_OTHER_HOME)
    store = _wks_store(tmp_path, monkeypatch, calls=_WKS_CALLS, quota=[*_WKS_QUOTA, later])

    # Between the fall and its confirmation the week is whole.
    monkeypatch.setenv("CCTALLY_AS_OF", "2026-12-06T10:10:00Z")
    payload = _wks_json(store, capsys)
    assert _wks_sections(payload)["Gemini weekly"] == ("ok", [*_WKS_GEMINI[:2], (
        _wks("12-03T09:00"), _wks("12-10T09:00"), "reset", {3, 4}, 20.0)], {2})
    assert payload["sections"][0]["profileKey"] is not None
    # Before anything was recorded: steps back from the first week, one
    # section without a profile, and the calls after its start outside.
    monkeypatch.setenv("CCTALLY_AS_OF", _wks(_WKS_NOW))
    payload = _wks_json(store, capsys, "--until", "2026-11-26")
    assert [s["profileKey"] for s in payload["sections"]] == [None, None]
    assert _wks_sections(payload)["Gemini weekly"] == ("ok", [_WKS_GEMINI[0]], {1})


def test_1267_a_past_report_of_two_accounts_gives_its_calls_to_nobody(
        tmp_path, monkeypatch, capsys):
    """Calls under one limit as if one account had made them, when two were
    known by the end of the report and a week only later (G2a)."""
    store = _wks_store(tmp_path, monkeypatch, calls=_WKS_CALLS, quota=[
        ("11-25T00:00", "gemini-5h", "11-25T04:00", 3.0),
        ("11-25T01:00", "gemini-5h", "11-25T04:00", 3.0, {"email": _WKS_B}), *_WKS_QUOTA])
    payload = _wks_json(store, capsys, "--until", "2026-11-26")
    assert _wks_sections(payload)["Gemini weekly"] == ("ok", [], None)
    assert [(e["bucketId"], e["reason"], _wks_calls(e)) for e in payload["unassigned"]] == [
        ("gemini-weekly", "multiple_accounts_spend_unattributed", {0, 1})]
    assert _wks_calls(payload["totals"]) == {0, 1}


def test_1267_antigravity_weeks_that_cannot_be_told_apart_are_withheld(
        tmp_path, monkeypatch, capsys):
    """A guessed week, or calendar weeks, where two reset times overlap."""
    store = _wks_store(tmp_path, monkeypatch, calls=[
        ("12-06T00:00", "g"), ("12-12T00:00", "g")], quota=[
        ("12-04T00:00", "gemini-weekly", "12-08T00:00", 10.0),
        ("12-11T00:00", "gemini-weekly", "12-16T00:00", 5.0),
        ("12-11T01:00", "gemini-weekly", "12-18T00:00", 6.0)])
    payload = _wks_json(store, capsys)
    assert _wks_sections(payload)["Gemini weekly"] == ("ok", [
        (_wks("12-01T00:00"), _wks("12-08T00:00"), "reset", {0}, 10.0)], {1})
    assert [(w["startAt"], w["resetsAt"], w["reason"])
            for w in payload["sections"][0]["withheld"]] == [
        (_wks("12-09T00:00"), _wks("12-16T00:00"), "ambiguous"),
        (_wks("12-11T00:00"), _wks("12-18T00:00"), "ambiguous")]
    shown = _agr_cli(store, capsys, "antigravity", "weekly", "--tz", "utc")
    assert shown.count("can't be told apart") == 2 and "No week" in shown


def test_1267_an_antigravity_store_without_weekly_quota_or_calls(
        tmp_path, monkeypatch, capsys):
    """A script or a user that meets an error, or a table of nothing, where
    nothing was recorded, and a limit in use elsewhere that stays hidden."""
    store = _wks_store(tmp_path, monkeypatch, calls=[])
    for argv in ((), ("--offline",)):
        payload = _wks_json(store, capsys, *argv)
        assert (payload["schemaVersion"], payload["weekly"], payload["sections"],
                payload["unassigned"], payload["totals"]["calls"],
                payload["status"]) == (2, [], [], [], 0, "empty")
    assert _agr_cli(store, capsys, "antigravity", "weekly") == (
        "No Antigravity data found (no Antigravity store on this machine).\n")
    store.append(*_wks_receipts([("12-15T00:00", "gemini-weekly", "12-19T00:00", 9.0)]))
    store.ingest()
    payload = _wks_json(store, capsys)
    (row,) = payload["weekly"]
    assert (_wks_percent(row), row["calls"], row["costUSD"]) == (9.0, 0, None)
    assert "9.0%" in _agr_cli(store, capsys, "antigravity", "weekly")


def test_1267_antigravity_week_selectors(tmp_path, monkeypatch, capsys):
    """Flags that are ignored together, and a selector that matches nothing
    or a quota history that cannot be read but exits as if there was no
    usage."""
    store = _wks_store(tmp_path, monkeypatch, calls=_WKS_CALLS, quota=_WKS_QUOTA)
    third = _wks_json(store, capsys, "--bucket", "3p-weekly")
    assert _wks_calls(third["totals"]) == {6, 7} and third["unassigned"] == []
    for argv in (("--bucket", "3p-weekly"), ("--profile", "ab"), ("--account", "x")):
        assert "--calendar-weeks" in _agr_cli(
            store, capsys, "antigravity", "weekly", "--calendar-weeks", *argv, code=2)
    assert "--profile" in _agr_cli(
        store, capsys, "antigravity", "weekly", "--profile", "zz", code=2)
    _agr_cli(store, capsys, "antigravity", "weekly", "--account", "nobody", code=2)
    import _cctally_antigravity_weeks as weeks

    def broken(*_args, **_kwargs):
        raise sqlite3.OperationalError("disk I/O error")
    monkeypatch.setattr(weeks, "read_weekly_limits", broken)
    assert "--calendar-weeks" in _agr_cli(store, capsys, "antigravity", "weekly", code=3)
    assert _wks_json(store, capsys, "--calendar-weeks")["totals"]["calls"] == 9


def test_1267_the_antigravity_table_shows_both_limits(tmp_path, monkeypatch, capsys):
    """Two limits in one table or one sum, usage that no row shows, or a blank
    `$/1%` without a word."""
    store = _wks_store(tmp_path, monkeypatch, calls=_WKS_CALLS, quota=_WKS_QUOTA)
    monkeypatch.setenv("COLUMNS", "220")
    shown = _agr_cli(store, capsys, "antigravity", "weekly", "--tz", "utc", "--order", "desc")
    head, third = shown.split("Third-party weekly")
    assert "Gemini weekly" in head and "49.5%" in head and "20.0%" in third
    assert "Used %" in third and "$/1%" in third and "49.5%" not in third
    cells = [line.split("│")[1].strip() for line in head.splitlines() if line.count("│") > 5]
    assert [cell for cell in cells if cell][-2:] == ["No week", "Total"]
    assert head.index("Dec 10,") < head.index("Nov 10,")
    assert "All sections" in third and "third-party" in third.lower()
