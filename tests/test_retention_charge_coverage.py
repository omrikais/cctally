"""#901 spec §5.4 / G3v: every operation's durable charge covers its
attributable writes, at fixture scale (non-vacuous).

Per operation kind — a 1-page and a 16-page reclaim chunk, a spill-free
deletion and one in the Q5 fallback mode (threshold injected) — each run
starts from a fully checkpointed WAL (that baseline checkpoint is not
counted), calls the product operation exactly as the visit does, and ends
with a forced `wal_checkpoint(TRUNCATE)`. Attributable bytes are the WAL frames
the operation wrote (page size + 24 each, plus the 32-byte header), the
checkpoint copy of every distinct page they hold, and its temp-file bytes,
counted directly (#940 revision 7j, spec §6.7) by the write accounting VFS
in this process, in the crash child and in the foreign checkpointer. They
must not exceed the ledger's durable charge.

Variants: a reader pins the WAL across the COMMIT and a SECOND process
performs the copy after it releases; the product's process counter is
unavailable (the independent accounting stays mandatory); the operation
crashes immediately after COMMIT, and the child publishes its counters first.
The charge is
identical in every variant. A validity guard requires each operation to
write at least one WAL frame of its own, and a mutation-free control proves
the guard can fail.

The Q8 fixture assumes freed pages are not overwritten, so its builder and
deletion connections set `secure_delete` explicitly and check its effective
value first, with an `ON` companion and mismatch controls (#940 revision 7k,
spec §6.7); each Q8 measurement prints one `Q8-RECORD` line.

A coverage failure prints the measurement. The §5.4 rule then applies: the
failing reservation part is raised to at least 1.25x its measured maximum,
rounded up to a KiB, in the constants block — never left below coverage.
"""
from __future__ import annotations

import datetime as dt
import importlib
import json
import os
import pathlib
import sqlite3
import subprocess
import sys

import pytest

_BIN = pathlib.Path(__file__).resolve().parent.parent / "bin"
if str(_BIN) not in sys.path:
    sys.path.insert(0, str(_BIN))

from conftest import load_script, redirect_paths  # noqa: E402
import _retention_fixtures as fx  # noqa: E402

UTC = dt.timezone.utc
KiB = 1024
NOW = dt.datetime(2026, 7, 17, 12, 0, tzinfo=UTC)
OLD = "2025-08-01T12:00:00.000Z"
FRESH = "2026-07-17T08:00:00.000Z"
CUTOFF = "2026-01-18T12:00:00Z"
SQLITE_DBSTATUS_CACHE_WRITE = 9


def _cache_writes(conn) -> int:
    """`SQLITE_DBSTATUS_CACHE_WRITE` for this connection: every page it wrote
    to the WAL, spills and in-place rewrites included. Reaches the `sqlite3*`
    through CPython's connection layout (PyObject_HEAD, then the handle), the
    contract `bin/_lib_sqlite_close.py` already relies on."""
    import ctypes
    import _sqlite3

    real = getattr(conn, "_conn", conn)
    fn = ctypes.CDLL(_sqlite3.__file__).sqlite3_db_status
    fn.argtypes = (ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(ctypes.c_int),
                   ctypes.POINTER(ctypes.c_int), ctypes.c_int)
    fn.restype = ctypes.c_int
    handle = ctypes.c_void_p.from_address(
        id(real) + 2 * ctypes.sizeof(ctypes.c_void_p)).value
    current, high = ctypes.c_int(), ctypes.c_int()
    assert fn(ctypes.c_void_p(handle), SQLITE_DBSTATUS_CACHE_WRITE,
              ctypes.byref(current), ctypes.byref(high), 0) == 0
    return int(current.value)


@pytest.fixture(scope="module", autouse=True)
def _write_accounting():
    """Active before any builder opens a connection, in this process."""
    with fx.write_accounting():
        yield


def _wal_pages(db_path):
    """Page numbers of the valid frames in the current WAL generation."""
    wal = pathlib.Path(f"{db_path}-wal")
    if not wal.exists():
        return [], 4096
    data = wal.read_bytes()
    if len(data) < 32:
        return [], 4096
    page_size = int.from_bytes(data[8:12], "big")
    salt = data[16:24]
    pages = []
    offset = 32
    while offset + 24 + page_size <= len(data):
        header = data[offset:offset + 24]
        if header[8:16] != salt:
            break
        pages.append(int.from_bytes(header[0:4], "big"))
        offset += 24 + page_size
    return pages, page_size


def _ledger_total(db_path, retention):
    conn = sqlite3.connect(db_path)
    try:
        record = retention.read_reclaim_pending(conn)
    finally:
        conn.close()
    return sum(b["charged"] for b in (record or {}).get("ledger", []))


def _truncate(db_path):
    conn = sqlite3.connect(db_path)
    try:
        fx.require_attributed(conn, "checkpoint writer")
        busy, log, done = conn.execute(
            "PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    finally:
        conn.close()
    assert busy == 0 and log == done


#: The second process that performs the copy: it activates the accounting
#: before it connects and publishes its own checked counters.
_FOREIGN_CHECKPOINT = r"""
import sqlite3, sys
sys.path.insert(0, sys.argv[1])
import _sqlite_write_accounting as acct
acct.activate()
interval = acct.measure("foreign checkpoint").begin()
c = sqlite3.connect(sys.argv[2])
attributed = acct.is_attributed(c)
print(c.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone(), flush=True)
c.close()
acct.publish(interval.end(), attributed=attributed)
"""


def _foreign_truncate(db_path):
    """The copy by a second process; returns its directly counted writes."""
    child = subprocess.run(
        [sys.executable, "-c", _FOREIGN_CHECKPOINT, str(fx.TESTS_DIR),
         str(db_path)],
        capture_output=True, text=True, timeout=60)
    _record, writes = fx.child_writes(child.stdout, "foreign checkpoint",
                                      stderr=child.stderr)
    assert child.returncode == 0, child.stderr
    assert child.stdout.startswith("(0,"), child.stdout
    return writes


def _store(tmp_path, monkeypatch):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    ns["open_cache_db"]().close()
    conn = ns["open_conversations_db"](attach_cache=False)
    retention = importlib.import_module("_lib_conversation_retention")
    wio = importlib.import_module("_lib_write_io")
    wio.reset_for_tests()
    return ns, conn, retention, wio, pathlib.Path(
        retention._resolve_main_db_path(conn))


#: #990 (spec D1): the planner helper's real-time floor for the tests whose
#: subject is a chunk's outcome, never the helper's own failure or deadline.
_PLANNER_FLOOR_SECONDS = 30.0


def _floor_planner_budget(monkeypatch, retention) -> None:
    """Give every planner helper of this test 30 s of its own deadline, and
    31 s of subprocess timeout with the 1.0 s start-up slack, instead of a
    direct chunk's 1.5 s default, so a multi-second host stall cannot turn
    the chunk under test into a ``helper_timeout`` refusal (#990). The
    product constants are unchanged, and a passing run never waits on the
    floor: a helper returns in about 0.05 s."""
    monkeypatch.setattr(retention, "_PLANNER_MIN_DEADLINE_SECONDS",
                        _PLANNER_FLOOR_SECONDS)


def _seed_groups(conn, sizes):
    """Expiring groups `g-<n>` of the given sizes, interleaved row by row
    with a surviving group, so a deletion dirties shared pages."""
    offset = 0
    longest = max(sizes)
    for i in range(longest):
        for key, rows, ts in [(f"g-{n}", n, OLD) for n in sizes] + [
                ("keeper", longest, FRESH)]:
            if i >= rows:
                continue
            offset += 1
            conn.execute(
                "INSERT INTO conversation_messages (session_id, uuid, "
                "source_path, byte_offset, timestamp_utc, entry_type, text, "
                "blocks_json) VALUES (?,?,?,?,?,?,?,'[]')",
                (key, f"u-{offset}", f"/{key}.jsonl", offset, ts, "assistant",
                 " ".join(f"tok{(offset * 13 + j) % 4000}" for j in range(120))))
    conn.commit()


def _interior_freelist(conn):
    conn.execute("CREATE TABLE IF NOT EXISTS g3v_a(payload BLOB)")
    conn.execute("CREATE TABLE IF NOT EXISTS g3v_b(payload BLOB)")
    for _ in range(400):
        conn.execute("INSERT INTO g3v_a VALUES (?)", (os.urandom(3000),))
        conn.execute("INSERT INTO g3v_b VALUES (?)", (os.urandom(3000),))
    conn.commit()
    conn.execute("DELETE FROM g3v_a")
    conn.commit()


def _copy(conn, target):
    dst = sqlite3.connect(target)
    try:
        conn.backup(dst)
    finally:
        dst.close()
    return target


def _run_op(retention, db_path, kind, units):
    """Run one product operation; return it with the frames its own
    connection wrote (spills and in-place rewrites included)."""
    if kind == "reclaim":
        conn = retention.open_reclaim_connection(db_path)
        try:
            fx.require_attributed(conn, "reclaim connection")
            result = retention.reclaim_chunk(conn, now_utc=NOW, pages=units)
            return result, _cache_writes(conn)
        finally:
            conn.close()
    conn = retention.open_deletion_connection(db_path)
    try:
        fx.require_attributed(conn, "deletion connection")
        result = retention.delete_group(
            conn, retention.ExpiredGroup("claude", False, f"g-{units}"),
            now_utc=NOW, cutoff_iso=CUTOFF)
        return result, _cache_writes(conn)
    finally:
        conn.close()


_CRASH_CHILD = r"""
import datetime as dt, json, os, sys
sys.path.insert(0, sys.argv[1])
sys.path.insert(0, sys.argv[2])
import _lib_conversation_retention as r
import _retention_fixtures as fx
import _sqlite_write_accounting as acct
db, kind, units = sys.argv[3], sys.argv[4], int(sys.argv[5])
# #990: the parent's planner floor; a monkeypatch cannot reach this process.
r._PLANNER_MIN_DEADLINE_SECONDS = float(sys.argv[6])
if kind == "fallback":
    r.DELETION_FALLBACK_ROW_THRESHOLD = 10
if kind == "group-cache-fallback":
    # #1157 spec §3.6: the 256 MiB whole-group cache the primary's probe may
    # select instead of the 128 MiB target.
    r.DELETION_GROUP_CACHE_KIB = r.DELETION_GROUP_CACHE_FALLBACK_KIB
acct.activate()
interval = acct.measure("crash child").begin()
if kind == "reclaim":
    raw = r.open_reclaim_connection(db)
else:
    raw = r.open_deletion_connection(db)


class Crash:
    def __init__(self, conn):
        # #940 F1 review #16: attribution is checked when the connection is
        # opened, before the operation's first statement, and a bypass is
        # published at once.
        if not acct.is_attributed(conn):
            acct.publish(interval.end(), frames=0, attributed=False)
            os._exit(18)
        self._conn = conn

    def commit(self):
        self._conn.commit()
        acct.publish(interval.end(), frames=fx.cache_writes(self._conn),
                     attributed=acct.is_attributed(self._conn))
        os._exit(17)

    def __getattr__(self, name):
        return getattr(self._conn, name)


now = dt.datetime(2026, 7, 17, 12, 0, tzinfo=dt.timezone.utc)
if kind == "reclaim":
    r.reclaim_chunk(Crash(raw), now_utc=now, pages=units)
else:
    r.delete_group(Crash(raw), r.ExpiredGroup("claude", False, "g-%d" % units),
                   now_utc=now, cutoff_iso="2026-01-18T12:00:00Z")
os._exit(0)
"""


def _measure(retention, db_path, kind, units, variant, monkeypatch, wio):
    _truncate(db_path)                       # the baseline, never counted
    charged_before = _ledger_total(db_path, retention)
    # Keeps any operation-side close from being the LAST close, which would
    # checkpoint and delete the WAL before its frames are counted.
    holder = sqlite3.connect(db_path)
    reader = None
    checkpoint = None
    try:
        holder.execute("SELECT COUNT(*) FROM cache_meta").fetchone()
        if variant == "crash":
            env = {**os.environ, "CCTALLY_DISABLE_DEV_AUTODETECT": "1"}
            child = subprocess.run(
                [sys.executable, "-c", _CRASH_CHILD, str(_BIN),
                 str(fx.TESTS_DIR), str(db_path),
                 {"delete-fallback": "fallback",
                  "delete-group-cache-fallback": "group-cache-fallback"}
                 .get(kind, kind),
                 str(units), repr(retention._PLANNER_MIN_DEADLINE_SECONDS)],
                capture_output=True, text=True, timeout=120, env=env)
            report, writes = fx.child_writes(child.stdout, "crash child",
                                             stderr=child.stderr)
            assert child.returncode == 17, child.stderr
            frames_written = report["frames"]
            assert isinstance(frames_written, int), report
        else:
            if variant == "pinned":
                reader = sqlite3.connect(db_path)
                reader.execute("BEGIN")
                reader.execute("SELECT COUNT(*) FROM cache_meta").fetchone()
            if variant == "no-counter":
                wio.reset_for_tests(
                    counter=wio.ProcessWriteCounter(platform="win32"))
            with fx.measure("operation") as interval:
                result, frames_written = _run_op(
                    retention, db_path,
                    "reclaim" if kind == "reclaim" else "delete", units)
            writes = interval.writes
            assert result.outcome == "ok", result
            if kind != "reclaim":
                # #1136: the charge covers T1, the deletion's own
                # transaction, with its own `CACHE_WRITE` count; T2's
                # settlement write is an ordinary unmarked maintenance write
                # the steady statistic counts.
                frames_written = result.frames_written
                assert isinstance(frames_written, int), result
        pages, page_size = _wal_pages(db_path)
        if reader is not None:
            reader.rollback()
            reader.close()
            reader = None
            checkpoint = _foreign_truncate(db_path)
            holder.close()
        else:
            holder.close()
            _truncate(db_path)
    finally:
        if reader is not None:
            reader.close()
        holder.close()
    wal_bytes = frames_written * (page_size + 24) + (32 if pages else 0)
    copy_bytes = len(set(pages)) * page_size
    checkpoint_temp = 0 if checkpoint is None else checkpoint.temp
    temp_bytes = writes.temp + checkpoint_temp
    return {
        "kind": kind, "units": units, "variant": variant,
        "payload": (None if variant == "crash"
                    else result.as_phase_payload()),
        "frames": frames_written, "distinct_pages": len(set(pages)),
        "wal_bytes": wal_bytes,
        "copy_bytes": copy_bytes, "temp_bytes": temp_bytes,
        "checkpoint_temp": checkpoint_temp,
        "write_classes": writes.summary()["classes"],
        "attributable": wal_bytes + copy_bytes + temp_bytes,
        "charge": _ledger_total(db_path, retention) - charged_before,
    }


def _valid(measurement) -> bool:
    return measurement["frames"] >= 1


# ── #1136 §4.2/§4.3: the final charge and its admission ─────────────────
# A wrong basis maximum, or an admission that let L stand where it is not a
# proven bound, would settle a charge below the bytes the deletion wrote.

def _retention():
    return importlib.import_module("_lib_conversation_retention")


def test_final_charge_takes_its_basis_maximum():
    final = _retention().final_charge
    assert final(reserved=100, bound=50, interval_write_bytes=70) == (
        70, "measured")
    assert final(reserved=100, bound=80, interval_write_bytes=70) == (
        80, "measured")
    assert final(reserved=100, bound=None, interval_write_bytes=70) == (
        100, "bounded")
    assert final(reserved=100, bound=None, interval_write_bytes=170) == (
        170, "bounded")
    for bound in (None, 10, 10 ** 9):
        assert final(reserved=100, bound=bound,
                     interval_write_bytes=None) == (100, "reserved")


def _admission_inputs(retention, **overrides):
    kw = dict(
        mode="spill_free", sqlite_version=(3, 45, 0),
        settings=retention.SettlementSettings(
            journal_mode="wal", synchronous=1, databases=("main", "temp"),
            temp_store=2, compile_options=("THREADSAFE=1",)),
        counter_admitted=True, filename_ok=True, reset_ok=True,
        counter_owned=False, vfs_name="unix", handle_changes=7,
        conn_changes=7, frames=3, t1_seconds=0.5)
    kw.update(overrides)
    return kw


def _settings(retention, **overrides):
    base = dict(journal_mode="wal", synchronous=1, databases=("main", "temp"),
                temp_store=2, compile_options=("THREADSAFE=1",))
    base.update(overrides)
    return retention.SettlementSettings(**base)


def test_settlement_admission_reports_the_first_failing_reason(monkeypatch):
    retention = _retention()
    monkeypatch.setattr(retention._planner, "sqlite_audited",
                        lambda version: version != (3, 1, 0))
    admit = retention.settlement_admission
    assert admit(**_admission_inputs(retention)) is None
    singles = {
        "fallback": dict(mode="fallback"),
        "unaudited_sqlite": dict(sqlite_version=(3, 1, 0)),
        "counter_unavailable": dict(counter_admitted=False),
        "counter_owned": dict(counter_owned=True),
        "unaudited_vfs": dict(vfs_name="unix-dotfile"),
        "sync_mode": dict(settings=_settings(retention, synchronous=2)),
        "attached": dict(settings=_settings(
            retention, databases=("main", "temp", "aux"))),
        "temp_not_memory": dict(settings=_settings(retention, temp_store=1)),
        "counter_range": dict(frames=0),
    }
    assert tuple(singles) == retention.SETTLEMENT_REASONS
    for reason, change in singles.items():
        assert admit(**_admission_inputs(retention, **change)) == reason
    every = {}
    for change in singles.values():
        every.update(change)
    assert admit(**_admission_inputs(retention, **every)) == "fallback"
    for change in (dict(filename_ok=False), dict(reset_ok=False),
                   dict(handle_changes=None), dict(handle_changes=6),
                   dict(handle_changes=0, conn_changes=0)):
        assert admit(**_admission_inputs(retention, **change)) == \
            "counter_unavailable", change
    for change in (dict(settings=None),
                   dict(settings=_settings(retention, journal_mode="delete")),
                   dict(settings=_settings(retention, synchronous=3))):
        assert admit(**_admission_inputs(retention, **change)) == \
            "sync_mode", change
    for change in (dict(frames=None), dict(t1_seconds=10.001)):
        assert admit(**_admission_inputs(retention, **change)) == \
            "counter_range", change
    assert admit(**_admission_inputs(retention, t1_seconds=10.0)) is None


@pytest.mark.parametrize("options, temp_store, admitted", [
    (("THREADSAFE=1",), 2, True),
    (("THREADSAFE=1",), 0, False),
    ((), 2, False),
    (("OMIT_MEMORYDB", "TEMP_STORE=3"), 2, False),
    (("TEMP_STORE=3",), 1, True),
    (("TEMP_STORE=2",), 0, True),
    (("TEMP_STORE=2",), 1, False),
    (("TEMP_STORE=1",), 2, True),
    (("TEMP_STORE=1",), 0, False),
    (("TEMP_STORE=0",), 2, False),
])
def test_temp_admission_is_the_in_memory_truth_table(
        options, temp_store, admitted, monkeypatch):
    retention = _retention()
    monkeypatch.setattr(retention._planner, "sqlite_audited",
                        lambda version: True)
    reason = retention.settlement_admission(**_admission_inputs(
        retention,
        settings=_settings(retention, compile_options=options,
                           temp_store=temp_store)))
    assert (reason is None) is admitted, reason


VARIANTS = ("base", "pinned", "no-counter", "crash")


@pytest.mark.parametrize("kind, units", [
    ("reclaim", 1), ("reclaim", 16),
    ("delete", 50), ("delete", 300),
    ("delete-fallback", 50), ("delete-fallback", 300),
    ("delete-group-cache-fallback", 300)])
def test_the_charge_covers_every_attributable_write(
        tmp_path, monkeypatch, kind, units):
    """The deletion and reclaim charges cover every attributable page write
    in every variant. #1157 spec §3.6: whole-group deletion runs at its
    production 128 MiB cache with spill enabled, and the
    ``delete-group-cache-fallback`` case runs it at the 256 MiB fallback the
    primary's probe may select. Detects a group cache whose spills or
    journal writes escape the reserved charge (an over-budget deletion the
    hourly write budget never sees)."""
    ns, conn, retention, wio, db_path = _store(tmp_path, monkeypatch)
    try:
        if kind == "reclaim":
            # The `crash` variant's child receives this floor as an argument.
            _floor_planner_budget(monkeypatch, retention)
            _interior_freelist(conn)
            # §5.4: the record is normalized outside any chunk, before the run.
            conn.commit()
            retention.normalize_reclaim_record(conn, NOW)
        else:
            _seed_groups(conn, [units])
        if kind == "delete-fallback":
            monkeypatch.setattr(retention, "DELETION_FALLBACK_ROW_THRESHOLD",
                                10)
        if kind == "delete-group-cache-fallback":
            monkeypatch.setattr(retention, "DELETION_GROUP_CACHE_KIB",
                                retention.DELETION_GROUP_CACHE_FALLBACK_KIB)
        template = _copy(conn, tmp_path / "g3v-template.db")
    finally:
        conn.close()
    results = []
    for variant in VARIANTS:
        target = tmp_path / f"g3v-{variant}.db"
        src = sqlite3.connect(template)
        try:
            _copy(src, target)
        finally:
            src.close()
        wio.reset_for_tests()
        measurement = _measure(retention, target, kind, units, variant,
                               monkeypatch, wio)
        results.append(measurement)
        assert _valid(measurement), measurement
        assert measurement["attributable"] <= measurement["charge"], (
            "coverage: raise the failing reservation part per §5.4",
            json.dumps(measurement, sort_keys=True))
    if kind == "reclaim":
        # Q9: the charge is the chunk's planned reservation, recomputed from
        # the operation record of the run that kept its result, identical in
        # every variant.
        [payload] = [m["payload"] for m in results if m.get("payload")][:1]
        expected = retention.recompute_charge({"phase": "reclaim", **payload})
        assert {m["charge"] for m in results} == {expected}
        return
    # #1136: a deletion settles to its basis. The crash child exits at T1's
    # COMMIT, so R stays durable; without X the basis is `reserved` (R); with
    # X it is `measured` (max(L, X)) spill-free and `bounded` (max(R, X)) in
    # the fallback mode. Each charge is recomputable from its own receipt.
    page_size, page_count = _geometry(template)
    reserved = retention.deletion_reservation(
        units, page_count=page_count, usable_size=page_size,
        page_size=page_size)
    for m in results:
        if m["variant"] == "crash":
            assert m["charge"] == reserved, m
            continue
        payload = m["payload"]
        assert payload["reserved_bytes"] == reserved, m
        assert payload["charged_bytes"] == m["charge"] == \
            retention.recompute_charge({"phase": "delete", **payload}), m
        if payload["interval_write_bytes"] is None:
            basis = "reserved"
        else:
            basis = "bounded" if kind == "delete-fallback" else "measured"
        if m["variant"] == "no-counter":
            assert payload["interval_write_bytes"] is None, m
        assert payload["charge_basis"] == basis, m
        assert payload["settlement"] == (
            "unchanged" if m["charge"] == reserved else "settled"), m
        assert payload["settlement_reason"] == (
            "fallback" if kind == "delete-fallback" else None), m


def _geometry(db_path):
    conn = sqlite3.connect(db_path)
    try:
        return (int(conn.execute("PRAGMA page_size").fetchone()[0]),
                int(conn.execute("PRAGMA page_count").fetchone()[0]))
    finally:
        conn.close()


# ── Q8: a small, overflow-heavy group over a fragmented file ──────────────

def _scatter_store(tmp_path, monkeypatch, *, secure_delete, builder):
    """The Q8 store, built by `builder` on connections set to
    `secure_delete` and checked before the fixture is built (revision 7k):
    `precreate_store`'s own connection and the product opener's."""
    import _cctally_core

    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    ns["open_cache_db"]().close()
    precreated = fx.precreate_store(_cctally_core.CONVERSATIONS_DB_PATH,
                                    fx.SCATTER_PAGE_SIZE,
                                    secure_delete=secure_delete)
    conn = ns["open_conversations_db"](attach_cache=False)
    retention = importlib.import_module("_lib_conversation_retention")
    importlib.import_module("_lib_write_io").reset_for_tests()
    try:
        opened = fx.set_secure_delete(conn, secure_delete,
                                      "builder connection")
        geometry = builder(conn, key=_Q8_KEY, ts=OLD, keeper_ts=FRESH)
        db_path = pathlib.Path(retention._resolve_main_db_path(conn))
    finally:
        conn.close()
    return retention, db_path, geometry, {"precreate_store": precreated,
                                          "product_opener": opened}


#: The expiring Q8 group's key (`fx.build_scattered_codex_group`'s default).
_Q8_KEY = "q8-expire"


def _q8_rows_left(db_path):
    conn = sqlite3.connect(db_path)
    try:
        return int(conn.execute(
            "SELECT COUNT(*) FROM codex_conversation_events "
            "WHERE conversation_key = ?", (_Q8_KEY,)).fetchone()[0])
    finally:
        conn.close()


def _pointer_map_page_bytes(page_size):
    """B: 1.25 x (2P + 24) rounded up to a KiB (spec §5.4), computed here
    independently of the product."""
    return -(-(5 * (2 * page_size + 24)) // (4 * KiB)) * KiB


def _independent_pointer_map_cap(page_count, usable_size, rows, page_size):
    growth = -(-(512 * KiB + 12 * KiB * rows) // page_size)
    per_map = usable_size // 5 + 1
    return -(-(page_count + growth) // per_map) + 1


def _q8(tmp_path, monkeypatch, *, required, deletion_actual=None,
        builder=fx.build_scattered_codex_group):
    """The Q8 body: build the group with `builder` at `secure_delete=
    required`, delete it with the product's `delete_group` on a deletion
    connection set to `deletion_actual` (default `required`) and checked
    against `required` before its first statement, and judge each component
    against the durable charge. `required=0` keeps the dominance guard;
    `required=1`, the companion, keeps every other bound. Prints one
    `Q8-RECORD` line and returns the measurement."""
    if deletion_actual is None:
        deletion_actual = required
    retention, db_path, geometry, built = _scatter_store(
        tmp_path, monkeypatch, secure_delete=required, builder=builder)
    _truncate(db_path)
    page_size, page_count = _geometry(db_path)
    regions = fx.overflow_regions(db_path, page_size)
    charged_before = _ledger_total(db_path, retention)
    holder = sqlite3.connect(db_path)
    reader = sqlite3.connect(db_path)
    try:
        holder.execute("SELECT COUNT(*) FROM cache_meta").fetchone()
        reader.execute("BEGIN")
        reader.execute("SELECT COUNT(*) FROM cache_meta").fetchone()
        with fx.measure("operation") as interval:
            conn = retention.open_deletion_connection(db_path)
            try:
                fx.set_secure_delete(conn, deletion_actual,
                                     "deletion connection")
                deletion = fx.require_secure_delete(conn, required,
                                                    "deletion connection")
                fx.require_attributed(conn, "deletion connection")
                result = retention.delete_group(
                    conn, retention.ExpiredGroup("codex", False,
                                                 geometry["key"]),
                    now_utc=NOW, cutoff_iso=CUTOFF)
                # #1136: T1's own `CACHE_WRITE` count; T2's settlement
                # frame follows T1's frames in the WAL.
                written = result.frames_written
                assert isinstance(written, int), result
            finally:
                conn.close()
        _wal_page_size, frames = fx.wal_frames(db_path)
        all_pages = [pgno for _offset, pgno, _commit in frames]
        pages = all_pages[:written]
        reader.rollback()
    finally:
        reader.close()
        holder.close()
    checkpoint = _foreign_truncate(db_path)
    # #940 F1 fix round 3 (R3-2): after the deletion, no overflow chain traces
    # back to the events table; the file is whole after the TRUNCATE above.
    regions_after = fx.overflow_regions(db_path, page_size)
    rows = result.rows
    assert (result.outcome, rows) == ("ok", geometry["events"]), result
    ptrmap, other = fx.classify(pages, page_size, page_size)
    frame_cost = 2 * page_size + 24
    wal_bytes = written * (page_size + 24) + fx.WAL_HEADER_BYTES
    # Temp-file bytes, counted directly in this process and in the foreign
    # checkpointer, are charged to the operation as well (#940 revision 7j).
    temp = interval.writes.temp + checkpoint.temp
    attributable = wal_bytes + len(set(all_pages)) * page_size + temp
    charge = _ledger_total(db_path, retention) - charged_before
    measurement = {"module": "charge_coverage", "builder": builder.__name__,
                   "required": required, "rows": rows,
                   "pointer_map_pages": len(ptrmap),
                   "other_pages": len(other), "frames": written,
                   "attributable": attributable, "charge": charge,
                   "temp": temp, "page_count": page_count,
                   "overflow_regions": regions,
                   "overflow_regions_after_deletion": regions_after,
                   "secure_delete": {"builder": built,
                                     "deletion": [deletion]}}
    print("Q8-RECORD " + json.dumps(measurement, sort_keys=True), flush=True)
    assert regions_after == 0, (
        "no overflow chain of the events table survives the deletion",
        measurement)
    if required == 0:
        assert len(ptrmap) > len(other), (
            "validity: pointer-map pages outnumber the others", measurement)
    assert written == len(set(pages)), ("spill-free: no page twice",
                                        measurement)
    assert attributable <= charge, (
        "coverage: raise the failing reservation part per §5.4",
        json.dumps(measurement, sort_keys=True))
    m_cap = _independent_pointer_map_cap(page_count, page_size, rows,
                                         page_size)
    assert len(ptrmap) * frame_cost <= _pointer_map_page_bytes(page_size) * m_cap
    assert (len(other) * frame_cost + fx.WAL_HEADER_BYTES + temp
            <= 512 * KiB + 15 * KiB * rows)
    payload = result.as_phase_payload()
    assert (payload["page_count"], payload["usable_size"],
            payload["page_size"], payload["pointer_map_cap"]) == (
        page_count, page_size, page_size, m_cap)
    assert payload["reservation_version"] == retention.RESERVATION_VERSION
    assert retention.recompute_charge({"phase": "delete", **payload}) == charge
    assert payload["charged_bytes"] == charge
    return measurement


def test_q8_a_scattered_overflow_deletion_is_covered_per_component(
        tmp_path, monkeypatch):
    """G3v Q8: the deletion of a small Codex conversation whose freed overflow
    pages lie in many pointer-map regions is covered, per component, by the
    durable charge, and the charge recomputed from the operation record's
    inputs equals it. RED: revision 5's 64 KiB + 12 KiB per row. Its validity
    guard holds only while freed pages are not overwritten
    (`secure_delete=OFF`, revision 7k)."""
    _q8(tmp_path, monkeypatch, required=0)


def test_q8_the_secure_delete_on_companion_is_covered_per_component(
        tmp_path, monkeypatch):
    """Revision 7k: the same scattered workload with `secure_delete=ON` on
    the builder and the deletion connection removes the eight rows, its
    attributable bytes stay within the charge, and every bound except the
    dominance guard holds."""
    _q8(tmp_path, monkeypatch, required=1)


@pytest.mark.parametrize("required, deletion_actual", [
    pytest.param(0, 1, id="off-precondition"),
    pytest.param(1, 0, id="on-companion")])
def test_q8_a_secure_delete_mismatch_is_rejected(
        tmp_path, monkeypatch, required, deletion_actual):
    """Revision 7k: the builder reports the required value while the actual
    deletion connection reports the other; the precondition rejects it
    before the measured deletion runs, so the group's rows remain."""
    import _cctally_core

    with pytest.raises(AssertionError, match="precondition: "):
        _q8(tmp_path, monkeypatch, required=required,
            deletion_actual=deletion_actual)
    assert _q8_rows_left(_cctally_core.CONVERSATIONS_DB_PATH) == \
        fx.SCATTER_EVENTS


def test_missing_child_evidence_carries_the_child_stderr():
    """#940 F1 review #5: a child that publishes no evidence fails with its
    stderr in the message."""
    child = subprocess.run(
        [sys.executable, "-c",
         "import sys; sys.stderr.write('q8-child-stderr-marker')"],
        capture_output=True, text=True, timeout=60)
    with pytest.raises(fx.acct.MeasurementInvalid,
                       match="crash child: child write evidence missing.*"
                             "q8-child-stderr-marker"):
        fx.child_writes(child.stdout, "crash child", stderr=child.stderr)


def test_the_validity_guard_can_fail(tmp_path, monkeypatch):
    """A mutation-free operation writes no frame of its own."""
    ns, conn, retention, wio, db_path = _store(tmp_path, monkeypatch)
    try:
        conn.executescript("PRAGMA incremental_vacuum;")
        retention.normalize_reclaim_record(conn, NOW)
    finally:
        conn.close()
    _truncate(db_path)
    rc = retention.open_reclaim_connection(db_path)
    try:
        result = retention.reclaim_chunk(rc, now_utc=NOW, pages=1)
    finally:
        rc.close()
    pages, _ = _wal_pages(db_path)
    assert result.outcome == "no_progress"
    assert not _valid({"frames": len(pages)})


# ── #1090 T6: the applied-cutoff merge stays inside the allowance ─────────

_APPLIED = "conversation_retention_applied_cutoff"
_LOWER = "2025-12-01T00:00:00Z"


def _applied_value(db_path):
    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute("SELECT value FROM cache_meta WHERE key=?",
                           (_APPLIED,)).fetchone()
    finally:
        conn.close()
    return None if row is None else row[0]


@pytest.mark.parametrize("stored", [None, _LOWER],
                         ids=["first-insertion", "advancement"])
def test_the_deletion_charge_covers_the_applied_cutoff_merge(
        tmp_path, monkeypatch, stored):
    """#1090 T6: a deletion that inserts the applied cutoff, or advances a
    lower one, in its own transaction stays covered by the unchanged
    reservation in every variant. Detects an overrun of the #901 allowance
    by the new state write."""
    ns, conn, retention, wio, db_path = _store(tmp_path, monkeypatch)
    try:
        _seed_groups(conn, [50])
        if stored is not None:
            conn.execute("INSERT INTO cache_meta(key, value) VALUES (?, ?)",
                         (_APPLIED, stored))
            conn.commit()
        template = _copy(conn, tmp_path / "t6-template.db")
    finally:
        conn.close()
    for variant in VARIANTS:
        target = tmp_path / f"t6-{variant}.db"
        src = sqlite3.connect(template)
        try:
            _copy(src, target)
        finally:
            src.close()
        wio.reset_for_tests()
        measurement = _measure(retention, target, "delete", 50, variant,
                               monkeypatch, wio)
        assert _valid(measurement), measurement
        assert _applied_value(target) == CUTOFF, (
            "the key really changed", stored, variant)
        assert measurement["attributable"] <= measurement["charge"], (
            "coverage: raise the failing reservation part per §5.4",
            json.dumps(measurement, sort_keys=True))


def _btree_leaves(db_path, name) -> int:
    """Leaf pages of the b-tree `name`, parsed from the file's own bytes
    after a TRUNCATE checkpoint (no dbstat dependency)."""
    conn = sqlite3.connect(db_path)
    try:
        root = int(conn.execute("SELECT rootpage FROM sqlite_schema "
                                "WHERE name=?", (name,)).fetchone()[0])
        page_size = int(conn.execute("PRAGMA page_size").fetchone()[0])
    finally:
        conn.close()
    data = pathlib.Path(db_path).read_bytes()
    leaves, stack = 0, [root]
    while stack:
        pgno = stack.pop()
        base = (pgno - 1) * page_size
        header = base + (100 if pgno == 1 else 0)
        kind = data[header]
        if kind in (0x0A, 0x0D):
            leaves += 1
            continue
        assert kind in (0x02, 0x05), (name, pgno, kind)
        cells = int.from_bytes(data[header + 3:header + 5], "big")
        stack.append(int.from_bytes(data[header + 8:header + 12], "big"))
        for i in range(cells):
            pointer = int.from_bytes(
                data[header + 12 + 2 * i:header + 14 + 2 * i], "big")
            stack.append(int.from_bytes(data[base + pointer:base + pointer + 4],
                                        "big"))
    return leaves


_META_TREES = ("cache_meta", "sqlite_autoindex_cache_meta_1")


def _meta_leaves(db_path) -> tuple:
    return tuple(_btree_leaves(db_path, name) for name in _META_TREES)


def _insertion_splits(template, probe) -> tuple:
    """Whether inserting the applied key into a copy of `template` splits
    the `cache_meta` table leaf and its primary-key index leaf."""
    src = sqlite3.connect(template)
    try:
        _copy(src, probe)
    finally:
        src.close()
    conn = sqlite3.connect(probe)
    try:
        conn.execute("PRAGMA journal_mode=DELETE").fetchone()
        before = _meta_leaves(probe)
        conn.execute("INSERT INTO cache_meta(key, value) VALUES (?, ?)",
                     (_APPLIED, CUTOFF))
        conn.commit()
    finally:
        conn.close()
    after = _meta_leaves(probe)
    return tuple(a > b for a, b in zip(after, before))


def _populate_for_double_split(conn, db_path, probe):
    """Fill `cache_meta` so the applied key's first insertion splits both
    b-trees: neighbours of the key fill its index leaf, then the last
    neighbour's value grows until the table's rightmost leaf is full."""
    neighbour = None
    for i in range(4000):
        neighbour = f"{_APPLIED}#{i:05d}"
        conn.execute("INSERT INTO cache_meta(key, value) VALUES (?, 'v')",
                     (neighbour,))
        conn.commit()
        _truncate(db_path)
        table, index = _insertion_splits(db_path, probe)
        if index:
            break
    else:
        raise AssertionError("the index leaf never filled")
    for size in range(8, 3900, 8):
        if table:
            return
        conn.execute("UPDATE cache_meta SET value=? WHERE key=?",
                     ("v" * size, neighbour))
        conn.commit()
        _truncate(db_path)
        table, index = _insertion_splits(db_path, probe)
        assert index, "growing a value never touches the index"
    assert table, "the table leaf never filled"


def _measure_completion(retention, db_path, monkeypatch, *, merge):
    _truncate(db_path)
    holder = sqlite3.connect(db_path)
    try:
        holder.execute("SELECT COUNT(*) FROM cache_meta").fetchone()
        with monkeypatch.context() as patch:
            if not merge:
                patch.setattr(retention, "_merge_applied_cutoff",
                              lambda conn, cutoff_iso: False)
            with fx.measure("operation") as interval:
                conn = retention.open_deletion_connection(db_path)
                try:
                    fx.require_attributed(conn, "deletion connection")
                    retention._stamp_retention_complete(conn, NOW, CUTOFF)
                    frames = _cache_writes(conn)
                finally:
                    conn.close()
        pages, page_size = _wal_pages(db_path)
    finally:
        holder.close()
    _truncate(db_path)
    wal_bytes = frames * (page_size + 24) + (32 if pages else 0)
    copy_bytes = len(set(pages)) * page_size
    temp = interval.writes.temp
    return {"merge": merge, "frames": frames,
            "distinct_pages": len(set(pages)), "page_size": page_size,
            "wal_bytes": wal_bytes, "copy_bytes": copy_bytes,
            "temp_bytes": temp, "attributable": wal_bytes + copy_bytes + temp,
            "applied": _applied_value(db_path),
            "leaves": _meta_leaves(db_path)}


@pytest.mark.parametrize("state", ["absent", "lower", "double-split"])
def test_the_completion_merge_stays_within_its_page_budget(
        tmp_path, monkeypatch, state):
    """#1090 T6 (revision 3, R2-P2-2): the bytes the completion's merge adds
    — the same accounting around `_stamp_retention_complete` with and
    without it — stay within eight pages of frame plus copy, with the key
    absent, a lower key stored, and a `cache_meta` populated so the first
    insertion splits both its table leaf and its primary-key index leaf.
    Detects an overrun of the #901 allowance at episode end."""
    ns, conn, retention, wio, db_path = _store(tmp_path, monkeypatch)
    try:
        assert retention.normalize_reclaim_record(conn, NOW)
        record = retention.read_reclaim_pending(conn)
        retention._write_reclaim_pending(
            conn, {**record, "continuation_cutoff": CUTOFF})
        retention._stamp_retention_prune(conn, NOW)
        if state == "lower":
            conn.execute("INSERT INTO cache_meta(key, value) VALUES (?, ?)",
                         (_APPLIED, _LOWER))
        conn.commit()
        if state == "double-split":
            _populate_for_double_split(conn, db_path, tmp_path / "probe.db")
        template = _copy(conn, tmp_path / "t6c-template.db")
    finally:
        conn.close()
    runs = {}
    for merge in (False, True):
        target = tmp_path / f"t6c-{merge}.db"
        src = sqlite3.connect(template)
        try:
            _copy(src, target)
        finally:
            src.close()
        _truncate(target)
        leaves_before = _meta_leaves(target)
        wio.reset_for_tests()
        runs[merge] = {**_measure_completion(retention, target, monkeypatch,
                                             merge=merge),
                       "leaves_before": leaves_before}
    without, with_merge = runs[False], runs[True]
    page_size = with_merge["page_size"]
    budget = 8 * (2 * page_size + 24)
    added = with_merge["attributable"] - without["attributable"]
    record = {"state": state, "added": added, "budget": budget,
              "with": with_merge, "without": without}
    print("T6-RECORD " + json.dumps(record, sort_keys=True), flush=True)
    assert without["applied"] == (_LOWER if state == "lower" else None)
    assert with_merge["applied"] == CUTOFF, ("the key really changed", record)
    assert without["leaves"] == without["leaves_before"], record
    if state == "double-split":
        assert all(a > b for a, b in zip(with_merge["leaves"],
                                         with_merge["leaves_before"])), (
            "validity: the first insertion split both b-trees", record)
    assert added <= budget, (
        "the merge's measured pages exceed the eight-page budget",
        json.dumps(record, sort_keys=True))


# ── #1136 §7.1 / §13.10: the settled charge against the offset log ───────
# Every expected value comes from the VFS oracle's per-write log, never from
# SQLite's own counter; X comes from the VFS-backed process counter, so it is
# exactly the bytes the oracle saw inside T1's interval.

class _Wrapped:
    """A deletion connection whose `execute` and `commit` a test can fault;
    everything else (and `_conn`, which the counter readers unwrap)
    delegates."""

    def __init__(self, conn, *, fail_update=False):
        self._conn = conn
        self._fail_update = fail_update

    def execute(self, sql, *args):
        if self._fail_update and sql.startswith("UPDATE cache_meta SET value=?"):
            self._fail_update = False
            raise sqlite3.OperationalError("injected T2 failure")
        return self._conn.execute(sql, *args)

    def __getattr__(self, name):
        return getattr(self._conn, name)


def _settle(monkeypatch, retention, wio, db_path, group, *, counter="vfs",
            hook=None, autocheckpoint=None, pin=False, wrap=None):
    """One `delete_group` on a fresh deletion connection, the write log open
    around it; then the remaining copies by a TRUNCATE checkpoint, logged
    apart. Returns the log split at T2's start (`t1`), the copies, the
    receipt and the durable ledger delta."""
    if counter == "vfs":
        wio.reset_for_tests(counter=fx.vfs_process_counter())
    else:
        wio.reset_for_tests(counter=wio.ProcessWriteCounter(platform="win32"))
    out = {}
    real = retention._settle_deletion_charge

    def settle(*args, **kwargs):
        out["t1_end"] = len(out["log"])
        return real(*args, **kwargs)

    monkeypatch.setattr(retention, "_settle_deletion_charge", settle)
    charged_before = _ledger_total(db_path, retention)
    holder = sqlite3.connect(db_path)
    reader = None
    try:
        holder.execute("SELECT COUNT(*) FROM cache_meta").fetchone()
        if pin:
            reader = sqlite3.connect(db_path)
            reader.execute("BEGIN")
            reader.execute("SELECT COUNT(*) FROM cache_meta").fetchone()
        conn = retention.open_deletion_connection(db_path)
        try:
            fx.require_attributed(conn, "deletion connection")
            if autocheckpoint is not None:
                conn.execute(f"PRAGMA wal_autocheckpoint = {autocheckpoint}")
            if hook is not None:
                hook(conn)
            target = conn if wrap is None else wrap(conn)
            with fx.write_log() as log:
                out["log"] = log
                result = retention.delete_group(target, group, now_utc=NOW,
                                                cutoff_iso=CUTOFF)
        finally:
            conn.close()
        if reader is not None:
            reader.rollback()
            reader.close()
            reader = None
        with fx.write_log() as copies:
            _truncate(db_path)
    finally:
        if reader is not None:
            reader.close()
        holder.close()
    assert result.outcome == "ok", result
    page_size = result.page_size
    t1 = out["log"][:out["t1_end"]]
    out.update(
        result=result, payload=result.as_phase_payload(), t1=t1,
        t1_wal=fx.classify_wal_writes(t1, page_size),
        t1_copies=fx.class_bytes(t1, "MAIN_DB"),
        t1_bytes=sum(n for _cls, _offset, n in t1),
        later_copies=fx.class_bytes(copies, "MAIN_DB"),
        charge=_ledger_total(db_path, retention) - charged_before,
        page_size=page_size)
    return out


def _claude_store(tmp_path, monkeypatch, sizes):
    ns, conn, retention, wio, db_path = _store(tmp_path, monkeypatch)
    try:
        _seed_groups(conn, sizes)
    finally:
        conn.close()
    _truncate(db_path)
    return retention, wio, db_path


def _group(retention, units):
    return retention.ExpiredGroup("claude", False, f"g-{units}")


@pytest.mark.parametrize("case", [
    "claude-50", "claude-300", "claude-300-pinned", "group-cache-fallback",
    "codex-1k-page", "applied-cutoff"])
def test_l_covers_t1_bytes(tmp_path, monkeypatch, case):
    """§7.1 L covers: T1's own WAL bytes from the offset log plus the copy
    of every page it wrote never exceed L = f(2P + 48) + 32. Detects an L
    that misses a byte class (the basis is `measured`, so L is what the
    charge would fall to whenever X is smaller)."""
    if case == "codex-1k-page":
        retention, db_path, geometry, _built = _scatter_store(
            tmp_path, monkeypatch, secure_delete=0,
            builder=fx.build_scattered_codex_group)
        wio = importlib.import_module("_lib_write_io")
        _truncate(db_path)
        group = retention.ExpiredGroup("codex", False, geometry["key"])
    else:
        units = 50 if case in ("claude-50", "applied-cutoff") else 300
        retention, wio, db_path = _claude_store(tmp_path, monkeypatch,
                                                [units])
        group = _group(retention, units)
        if case == "group-cache-fallback":
            monkeypatch.setattr(retention, "DELETION_GROUP_CACHE_KIB",
                                retention.DELETION_GROUP_CACHE_FALLBACK_KIB)
        if case == "applied-cutoff":
            conn = sqlite3.connect(db_path)
            conn.execute("INSERT INTO cache_meta(key, value) VALUES (?, ?)",
                         (_APPLIED, _LOWER))
            conn.commit()
            conn.close()
            _truncate(db_path)
    run = _settle(monkeypatch, retention, wio, db_path, group,
                  pin=case.endswith("pinned"))
    payload, wal = run["payload"], run["t1_wal"]
    frames = payload["frames_written"]
    bound = retention.settled_charge_bound(frames, run["page_size"])
    assert (payload["charge_basis"], payload["settlement_reason"]) == (
        "measured", None), payload
    assert wal["other"] == 0 and wal["header"] <= 1, wal
    assert run["t1_copies"] == 0, "no checkpoint ran inside T1"
    attributable = wal["wal_bytes"] + run["later_copies"]
    assert 0 < attributable <= bound, (run["t1_wal"], run["later_copies"],
                                       bound, payload)
    assert run["charge"] == payload["charged_bytes"] == max(
        bound, payload["interval_write_bytes"])
    assert payload["interval_write_bytes"] == run["t1_bytes"], (
        "X is exactly the oracle's bytes inside T1's interval")


def test_forced_overwrite_needs_48(tmp_path, monkeypatch):
    """§7.1: a cache smaller than the group spills pages mid-transaction;
    a spilled page dirtied again is rewritten in place and the commit
    rewrites the checksum of every later frame. L still covers, and L' = f(2P + 24) + 32 does not.
    Proves the 48 is necessary (revision 1's defect)."""
    retention, wio, db_path = _claude_store(tmp_path, monkeypatch,
                                            [_SPILL_UNITS])
    fx.force_spills(monkeypatch, retention)
    # This counterexample needs a late spill. SQLite builds that wipe freed
    # pages by default dirty more pages and spill too early for that shape.
    run = _settle(monkeypatch, retention, wio, db_path,
                  _group(retention, _SPILL_UNITS), pin=True,
                  hook=lambda conn: fx.set_secure_delete(conn, 0, "late spill"))
    payload, wal = run["payload"], run["t1_wal"]
    page = run["page_size"]
    assert wal["data_overwrite"] >= 1 and wal["header_rewrite"] >= 1, wal
    assert wal["other"] == 0, wal
    frames = payload["frames_written"]
    attributable = wal["wal_bytes"] + run["later_copies"]
    assert attributable <= retention.settled_charge_bound(frames, page)
    assert attributable > frames * (2 * page + 24) + 32, (wal, frames)
    assert payload["charge_basis"] == "measured", payload


@pytest.mark.parametrize("arm", ["base", "foreign-frames", "repeated-copy"])
def test_charge_covers_interval_bytes(tmp_path, monkeypatch, arm):
    """§7.1 X is charged: the durable ledger delta covers every byte the
    oracle saw inside T1's interval, including foreign frames T1's automatic
    checkpoint copies and frames copied a second time after a failed
    checkpoint sync left them un-backfilled. Detects a charge based on L
    alone, which misses both arms."""
    retention, wio, db_path = _claude_store(tmp_path, monkeypatch, [50])
    holder = sqlite3.connect(db_path)
    try:
        holder.execute("SELECT COUNT(*) FROM cache_meta").fetchone()
        if arm != "base":
            assert fx.foreign_backlog(db_path, 1200) >= 1000
        if arm == "repeated-copy":
            # A foreign checkpoint copies the backlog, then its database
            # sync fails: nBackfill stays, so T1's checkpoint copies it again.
            ckpt = sqlite3.connect(db_path)
            try:
                with fx.write_log() as first, fx.fail_sync("MAIN_DB") as failed:
                    with pytest.raises(sqlite3.Error):
                        ckpt.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
            finally:
                ckpt.close()
            assert failed.count == 1 and fx.class_bytes(first, "MAIN_DB") > 0
        run = _settle(monkeypatch, retention, wio, db_path, _group(retention, 50))
    finally:
        holder.close()
    payload = run["payload"]
    assert payload["interval_write_bytes"] == run["t1_bytes"]
    assert run["charge"] == payload["charged_bytes"] >= run["t1_bytes"]
    if arm != "base":
        assert run["t1_copies"] >= 1000 * run["page_size"], (
            "T1's automatic checkpoint copied the backlog", run["t1_copies"])
        assert run["charge"] == run["t1_bytes"] > payload["reserved_bytes"]


@pytest.mark.parametrize("basis", ["measured", "bounded"])
def test_forced_x_charges_x(tmp_path, monkeypatch, basis):
    """§13.10 forced X: a foreign backlog larger than max(R, L) copied inside
    T1's interval makes the durable charge exactly X, for both bases."""
    retention, wio, db_path = _claude_store(tmp_path, monkeypatch, [50])
    if basis == "bounded":
        monkeypatch.setattr(retention, "DELETION_FALLBACK_ROW_THRESHOLD", 10)
    holder = sqlite3.connect(db_path)
    try:
        holder.execute("SELECT COUNT(*) FROM cache_meta").fetchone()
        fx.foreign_backlog(db_path, 1500)
        run = _settle(monkeypatch, retention, wio, db_path, _group(retention, 50))
    finally:
        holder.close()
    payload = run["payload"]
    x = payload["interval_write_bytes"]
    bound = retention.settled_charge_bound(payload["frames_written"],
                                           run["page_size"])
    assert x > max(payload["reserved_bytes"], bound), payload
    assert payload["charge_basis"] == basis, payload
    assert payload["settlement"] == "settled"
    assert run["charge"] == payload["charged_bytes"] == x == run["t1_bytes"]


def test_failed_settlement_truncates_exclusion_to_reserved(
        tmp_path, monkeypatch):
    """§13.10 repeated copy with T2 failure: X > R and T2 fails. The durable
    charge is R, the published exclusion spans exactly R bytes from its
    start, so the steady statistic still counts X - R of the interval."""
    retention, wio, db_path = _claude_store(tmp_path, monkeypatch, [50])
    holder = sqlite3.connect(db_path)
    try:
        holder.execute("SELECT COUNT(*) FROM cache_meta").fetchone()
        fx.foreign_backlog(db_path, 1500)
        run = _settle(monkeypatch, retention, wio, db_path,
                      _group(retention, 50),
                      wrap=lambda conn: _Wrapped(conn, fail_update=True))
    finally:
        holder.close()
    payload = run["payload"]
    reserved, x = payload["reserved_bytes"], payload["interval_write_bytes"]
    assert x > reserved, payload
    assert (payload["settlement"], payload["charged_bytes"], run["charge"]) == (
        "settle_failed", reserved, reserved)
    starts, ends = list(wio._STATE.ex[2]), list(wio._STATE.ex[3])
    assert len(starts) == 1 and ends[0] - starts[0] == reserved
    assert x - (ends[0] - starts[0]) == x - reserved > 0
    conn = sqlite3.connect(db_path)
    try:
        raw = conn.execute("SELECT value FROM cache_meta WHERE key=?",
                           (retention.RECLAIM_PENDING_KEY,)).fetchone()[0]
    finally:
        conn.close()
    assert retention.settling_marker(raw), "T1's record stays durable"


def test_file_temp_control_refused(tmp_path, monkeypatch):
    """§7.1 FILE temp control: with `temp_store = FILE` the statement journal
    of a large deletion spills to a temp file. The oracle sees TEMP bytes,
    and L is refused for them: `bounded`, `temp_not_memory`, max(R, X)."""
    retention, wio, db_path = _claude_store(tmp_path, monkeypatch, [300])
    real_guard = retention._fts_integrity.install_conversation_fts_guard

    def guard(conn):
        conn.execute("PRAGMA temp_store = FILE")
        return real_guard(conn)

    monkeypatch.setattr(retention._fts_integrity,
                        "install_conversation_fts_guard", guard)
    run = _settle(monkeypatch, retention, wio, db_path, _group(retention, 300))
    payload = run["payload"]
    temp = sum(n for cls, _offset, n in run["t1"]
               if cls in fx.acct.TEMP_CLASSES or cls == fx.acct.UNTYPED)
    assert temp > 0, "the oracle sees the statement journal's temp bytes"
    assert (payload["charge_basis"], payload["settlement_reason"]) == (
        "bounded", "temp_not_memory"), payload
    assert run["charge"] == max(payload["reserved_bytes"],
                                payload["interval_write_bytes"])


#: A group large enough that `fx.force_spills`' cache spills late (#1136
#: §7.1; measured on the runner: a=3477, r=3281, o=10 at 4 KiB pages).
_SPILL_UNITS = 6000


def _tightness_run(tmp_path, monkeypatch, spills):
    units = _SPILL_UNITS if spills else 300
    retention, wio, db_path = _claude_store(tmp_path, monkeypatch, [units])
    if spills:
        fx.force_spills(monkeypatch, retention)
    return retention, _settle(monkeypatch, retention, wio, db_path,
                              _group(retention, units), autocheckpoint=1)


@pytest.mark.parametrize("spills", [False, True], ids=["plain", "overwrite"])
def test_tightness_exact_slack(tmp_path, monkeypatch, spills):
    """§13.10 tightness identity: with T1's own automatic checkpoint copying
    exactly its a pages, L - attributable = 24(a - r) + (P + 48)o + 32(1 - h)
    from the offset log, and the basis is `measured`. Detects a settlement
    that fell back to R and a formula that drifts."""
    retention, run = _tightness_run(tmp_path, monkeypatch, spills)
    payload, wal, page = run["payload"], run["t1_wal"], run["page_size"]
    a, r, o, h = (wal["frame_header"], wal["header_rewrite"],
                  wal["data_overwrite"], wal["header"])
    assert run["t1_copies"] == a * page, "the checkpoint copied exactly a pages"
    if spills:
        assert o >= 1 and r >= 1, wal
    attributable = wal["wal_bytes"] + run["t1_copies"]
    bound = retention.settled_charge_bound(payload["frames_written"], page)
    assert bound - attributable == (24 * (a - r) + (page + 48) * o
                                    + 32 * (1 - h)), (wal, payload)
    assert payload["charge_basis"] == "measured", payload


@pytest.mark.parametrize("spills", [False, True], ids=["plain", "spills"])
def test_counter_identity(tmp_path, monkeypatch, spills):
    """§7.1: f equals T1's appended frames from the offset log, plus its
    in-place overwrites when the cache spills. Detects a code path whose page
    writes the counter does not see (§5.2's premise)."""
    retention, run = _tightness_run(tmp_path, monkeypatch, spills)
    wal = run["t1_wal"]
    assert run["payload"]["frames_written"] == (
        wal["frame_header"] + wal["data_overwrite"]), wal
    if not spills:
        assert wal["data_overwrite"] == 0, wal


def _set_t1_clock(monkeypatch, retention, seconds):
    ticks = iter((0.0, float(seconds)))
    monkeypatch.setattr(retention, "_t1_clock", lambda: next(ticks))


_REFUSALS = {
    "counter_unavailable": lambda m, r, tmp: m.setattr(
        r._wal, "cache_write_reader_admitted", lambda: False),
    "counter_unavailable-filename": lambda m, r, tmp: m.setattr(
        r._wal, "handle_filename", lambda conn: "/not/the/store.db"),
    "counter_unavailable-changes": lambda m, r, tmp: m.setattr(
        r._wal, "handle_total_changes", lambda conn: -1),
    "counter_owned": "PRAGMA wal_autocheckpoint = 0",
    "unaudited_vfs": lambda m, r, tmp: m.setattr(
        r._wal, "handle_vfs_name", lambda conn: "unix-none"),
    "sync_mode": "PRAGMA synchronous = FULL",
    "temp_not_memory": "temp-file",
    "unaudited_sqlite": lambda m, r, tmp: m.setattr(
        r, "_sqlite_version_info", lambda: (3, 0, 0)),
    "counter_range": lambda m, r, tmp: _set_t1_clock(m, r, 10.001),
    "attached": "attach",
}


@pytest.mark.parametrize("case", sorted(_REFUSALS))
def test_refusal(tmp_path, monkeypatch, case):
    """§7.1 refusals: every §4.3 reason a fixture can force reports
    `bounded` with that reason and leaves max(R, X) durable, so L never
    stands where its premise does not hold."""
    retention, wio, db_path = _claude_store(tmp_path, monkeypatch, [50])
    setup = _REFUSALS[case]
    hook = None
    if setup == "temp-file":
        real_guard = retention._fts_integrity.install_conversation_fts_guard

        def guard(conn):
            conn.execute("PRAGMA temp_store = FILE")
            return real_guard(conn)

        monkeypatch.setattr(retention._fts_integrity,
                            "install_conversation_fts_guard", guard)
    elif setup == "attach":
        hook = lambda conn: fx.attach_database(conn, tmp_path / "aux.db")
    elif isinstance(setup, str):
        hook = lambda conn: conn.execute(setup)
    else:
        setup(monkeypatch, retention, tmp_path)
    run = _settle(monkeypatch, retention, wio, db_path, _group(retention, 50),
                  hook=hook)
    payload = run["payload"]
    reason = case.split("-")[0]
    assert (payload["charge_basis"], payload["settlement_reason"]) == (
        "bounded", reason), payload
    assert run["charge"] == payload["charged_bytes"] == max(
        payload["reserved_bytes"], payload["interval_write_bytes"])


def test_fallback_bounded(tmp_path, monkeypatch):
    """The Q5 fallback mode never admits L: `bounded`/`fallback`, max(R, X)."""
    retention, wio, db_path = _claude_store(tmp_path, monkeypatch, [50])
    monkeypatch.setattr(retention, "DELETION_FALLBACK_ROW_THRESHOLD", 10)
    run = _settle(monkeypatch, retention, wio, db_path, _group(retention, 50))
    payload = run["payload"]
    assert (payload["mode"], payload["charge_basis"],
            payload["settlement_reason"]) == ("fallback", "bounded",
                                              "fallback"), payload
    assert run["charge"] == max(payload["reserved_bytes"],
                                payload["interval_write_bytes"])


def test_t2_bytes_counted_by_i2_on_1k_pages(tmp_path, monkeypatch):
    """#1136 §14.6: on a 1 KiB-page store the 3,968-byte record overflows.
    Every byte T2 writes, whatever its form (the VFS oracle's log after T1,
    on the VFS-backed process counter), stays in the steady statistic: no
    exclusion's byte span reaches into T2's, so I2 counts it. Detects a mark
    that spans T2's interval, which would hide T2's writes from I2 without
    their being in any durable charge. (Observed: T2 rewrites one 1 KiB
    frame, because only the record's local JSON prefix changes and SQLite
    skips overflow pages whose content is unchanged; §14.6 makes no
    one-page rule, so the test asserts at least one frame.)"""
    retention, db_path, geometry, _built = _scatter_store(
        tmp_path, monkeypatch, secure_delete=0,
        builder=fx.build_scattered_codex_group)
    wio = importlib.import_module("_lib_write_io")
    _truncate(db_path)
    assert not retention.record_fits_locally(geometry["page_size"])
    positions = {}
    real = retention._settle_deletion_charge

    def settle(*args, **kwargs):
        positions["t2_start"] = wio._STATE.counter.read().value
        try:
            return real(*args, **kwargs)
        finally:
            positions["t2_end"] = wio._STATE.counter.read().value

    monkeypatch.setattr(retention, "_settle_deletion_charge", settle)
    group = retention.ExpiredGroup("codex", False, geometry["key"])
    run = _settle(monkeypatch, retention, wio, db_path, group)
    payload, page = run["payload"], run["page_size"]
    assert page == 1024 and payload["settlement"] == "settled", payload
    t2_log = run["log"][run["t1_end"]:]
    t2_bytes = sum(n for _cls, _offset, n in t2_log)
    assert positions["t2_end"] - positions["t2_start"] == t2_bytes
    assert t2_bytes >= page + 24, ("T2 wrote a frame", t2_bytes, t2_log)
    starts, ends = list(wio._STATE.ex[2]), list(wio._STATE.ex[3])
    assert len(starts) == 1 and ends[0] <= positions["t2_start"]
    assert ends[0] - starts[0] == payload["excluded_bytes"]
    # The statistic over a window that holds the whole operation subtracts
    # the marked span only: T2's bytes all stay written.
    total = positions["t2_end"] - starts[0]
    base_ns = int(wio._STATE.ex[0][0]) - 1
    samples = [wio._budget.CounterSample(base_ns - k * 5 * 10 ** 9,
                                         starts[0], 0) for k in range(60, 0, -1)]
    samples += [wio._budget.CounterSample(base_ns, starts[0], 0),
                wio._budget.CounterSample(base_ns + 10 ** 9,
                                          positions["t2_end"], 1)]
    now_ns = base_ns + 10 ** 9
    with wio._LOCK:
        deletions = wio._deletions_locked(now_ns)
    stat = wio._budget.steady_statistic(samples, deletions, now_ns=now_ns,
                                        warm_admitted_ns=0)
    assert stat.excluded_bytes == payload["excluded_bytes"]
    assert stat.bytes_written == total - payload["excluded_bytes"] >= t2_bytes


@pytest.mark.parametrize("seconds, reason", [(10.0, None),
                                             (10.001, "counter_range")],
                         ids=["10.0", "10.001"])
def test_counter_range_boundary(tmp_path, monkeypatch, seconds, reason):
    """#1136 §14.7: `counter_range` admits a T1 of exactly 10.0 s and refuses
    10.0 s plus 1 ms. Detects an off-by-one comparison at the threshold."""
    retention, wio, db_path = _claude_store(tmp_path, monkeypatch, [50])
    _set_t1_clock(monkeypatch, retention, seconds)
    run = _settle(monkeypatch, retention, wio, db_path, _group(retention, 50))
    payload = run["payload"]
    assert payload["t1_seconds"] == seconds
    assert payload["settlement_reason"] == reason, payload
    assert payload["charge_basis"] == ("measured" if reason is None
                                       else "bounded"), payload
