"""#901 spec §5.4 / G3s: the retention visit's deletion connection.

A deletion that spills its cache writes the same page more than once and can
write a temp file on the user's disk. These cases pin the connection settings
that prevent it, and the bound the fallback keeps when a group is too large
for the cache.

Frames WRITTEN are counted with `SQLITE_DBSTATUS_CACHE_WRITE` on the
connection that deletes: SQLite rewrites a frame in place when a page is
spilled twice inside one transaction, so the WAL file's size cannot show the
re-spill. Temp-file bytes are counted directly (#940 revision 7j, spec §6.7):
the write accounting VFS sums every `xWrite` to a temp-class, unnamed or
delete-on-close file, and every measured connection must be opened through
it. A measurement that cannot be trusted fails; it never reads as zero.
"""
from __future__ import annotations

import datetime as dt
import importlib
import pathlib
import random
import sqlite3
import sys
import time

import pytest

_BIN = pathlib.Path(__file__).resolve().parent.parent / "bin"
if str(_BIN) not in sys.path:
    sys.path.insert(0, str(_BIN))

from conftest import load_script, redirect_paths  # noqa: E402
import _retention_fixtures as fx  # noqa: E402

UTC = dt.timezone.utc
KiB = 1024
NOW = dt.datetime(2026, 7, 17, 12, 0, tzinfo=UTC)
GROUP_ROWS = 6000
#: The Codex tables' indexes are narrower than Claude's, so a 6,000-row group
#: fits the default cache and never re-spills (measured: 15,646 default vs
#: 13,603 unbounded frames, ratio 1.15; 20,000 rows gave 2.10). The fixture is
#: sized so the validity guard below holds with margin (24,000 rows: 2.29).
CODEX_GROUP_ROWS = 24000
TEMP_SLACK = 64 * KiB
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


def _text(i):
    return f"{i:08d} " + " ".join(f"tok{(i * 7 + j) % 5000}" for j in range(150))


def _stamp(rng, base):
    return (base + dt.timedelta(seconds=rng.randrange(86_400 * 20))
            ).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _build(tmp_path, monkeypatch, provider):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    ns["open_cache_db"]().close()
    conn = ns["open_conversations_db"](attach_cache=False)
    try:
        return _build_on(conn, ns, provider)
    except BaseException:
        # #940 F1 fix round 2: the caller closes the connection only once
        # `_build` returns it, so a failure here (the attribution check
        # first) closes it.
        conn.close()
        raise


def _build_on(conn, ns, provider):
    # #940 F1 review #1: the fixture connection reads during the measured
    # product interval, so it is attributed before it builds anything.
    fx.require_attributed(conn, "fixture connection")
    retention = importlib.import_module("_lib_conversation_retention")
    try:
        importlib.import_module("_lib_write_io").reset_for_tests()
    except ModuleNotFoundError:
        pass
    rng = random.Random(901)
    old = dt.datetime(2025, 8, 1, tzinfo=UTC)
    fresh = dt.datetime(2026, 6, 20, tzinfo=UTC)
    groups = (("expire-me", old), ("keep-1", fresh), ("keep-2", fresh))
    offset = 0
    rows = GROUP_ROWS if provider == "claude" else CODEX_GROUP_ROWS
    for i in range(rows):
        for key, base in groups:
            offset += 1
            path = f"/{rng.getrandbits(64):016x}.jsonl"
            if provider == "claude":
                conn.execute(
                    "INSERT INTO conversation_messages (session_id, uuid, "
                    "source_path, byte_offset, timestamp_utc, entry_type, "
                    "text, blocks_json, model, msg_id, req_id, cwd) "
                    "VALUES (?,?,?,?,?,?,?,'[]',?,?,?,?)",
                    (key, f"u-{offset}", path, offset, _stamp(rng, base),
                     "assistant", _text(offset),
                     f"model-{rng.randrange(1000)}",
                     f"{rng.getrandbits(96):024x}",
                     f"{rng.getrandbits(64):016x}",
                     f"/work/{rng.getrandbits(48):012x}"))
            else:
                ts = _stamp(rng, base)
                conn.execute(
                    "INSERT INTO codex_conversation_events (source_path, "
                    "line_offset, source_root_key, conversation_key, "
                    "timestamp_utc, payload_json) VALUES (?,?,?,?,?,?)",
                    (path, offset, "root-a", key, ts,
                     '{"t":"' + _text(offset) + '"}'))
                conn.execute(
                    "INSERT INTO codex_conversation_messages "
                    "(conversation_key, source_root_key, source_path, "
                    "line_offset, timestamp_utc, turn_id, call_id, kind, "
                    "event_type, record_family, model, text, content_digest, "
                    "content_len, detail_json, search_tool, search_thinking) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (key, "root-a", path, offset, ts, "turn-a", None,
                     "assistant", None, "response_item", "gpt-x",
                     _text(offset), "d" * 32, len(_text(offset)), None, "", ""))
        if i % 500 == 499:
            conn.commit()
    conn.commit()
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    db_path = pathlib.Path(retention._resolve_main_db_path(conn))
    return ns, conn, retention, db_path


class _Pinned:
    """A reader pinned at a truncated WAL, plus the interval's directly
    counted SQLite writes (`writes`)."""

    def __init__(self, db_path):
        self.db_path = db_path

    def __enter__(self):
        c = sqlite3.connect(self.db_path)
        try:
            fx.require_attributed(c, "checkpoint writer")
            c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            c.close()
        self.reader = sqlite3.connect(self.db_path)
        try:
            # It stays open through the measured interval, so it is measured.
            fx.require_attributed(self.reader, "pinned reader")
            self.reader.execute("BEGIN")
            self.reader.execute("SELECT COUNT(*) FROM cache_meta").fetchone()
            self.interval = fx.measure(str(self.db_path)).begin()
        except BaseException:
            self.reader.close()
            raise
        return self

    def __exit__(self, *exc):
        try:
            self.writes = self.interval.end()
        finally:
            self.reader.rollback()
            self.reader.close()
        return False


def _attribute_seams(monkeypatch, retention):
    """#940 F1 review #1: the reclaim and state connections a visit opens
    (`_run_reclaim_attempt`, and `_update_record` for an episode's end or a
    failure) are measured too, so each must be opened through the write
    accounting VFS; a bypassing one fails the measurement when opened."""
    for seam, label in (("_open_reclaim_connection", "reclaim connection"),
                        ("_open_state_connection", "state connection")):
        real = getattr(retention, seam)

        def checked(path, _real=real, _label=label):
            conn = _real(path)
            try:
                fx.require_attributed(conn, _label)
            except BaseException:
                conn.close()
                raise
            return conn

        monkeypatch.setattr(retention, seam, checked)


def _instrument(monkeypatch, retention, seen):
    """On the candidate, wrap the per-visit deletion connection to record its
    frames written by the group's commit and its (temp_store, cache_size).
    Returns False on 56e66f07a, where deletion runs on the caller's
    connection and no seam exists."""
    if not hasattr(retention, "_open_deletion_connection"):
        return False
    _attribute_seams(monkeypatch, retention)
    real_open = retention._open_deletion_connection

    class Spy:
        def __init__(self, conn):
            # #940 F1 review #16: checked when the visit opens it, before any
            # measured work, not at its commit. A connection that fails the
            # check is closed, not leaked (#940 F1 fix round 3, R3-8).
            try:
                fx.require_attributed(conn, "deletion connection")
            except BaseException:
                conn.close()
                raise
            self._conn = conn

        def commit(self):
            result = self._conn.commit()
            seen.append({
                "frames": _cache_writes(self._conn),
                "attributed": fx.is_attributed(self._conn),
                "temp_store": int(self._conn.execute(
                    "PRAGMA temp_store").fetchone()[0]),
                "cache_size": int(self._conn.execute(
                    "PRAGMA cache_size").fetchone()[0]),
            })
            return result

        def __getattr__(self, name):
            return getattr(self._conn, name)

    monkeypatch.setattr(retention, "_open_deletion_connection",
                        lambda path: Spy(real_open(path)))
    return True


#: The attribution assertion's text. The deletion connection is checked when
#: the visit opens it (`Spy.__init__`, #940 F1 review #16), which fails the
#: measurement there; each commit also records `is_attributed`, and that
#: record is asserted afterwards as a second reading.
_BYPASS = "deletion connection: the connection bypasses the write accounting VFS"


def _seed_small_claude_group(conn, session_id, rows, ts):
    conn.executemany(
        "INSERT INTO conversation_messages (session_id, uuid, source_path, "
        "byte_offset, timestamp_utc, entry_type, text, blocks_json) "
        "VALUES (?,?,?,?,?,?,?,'[]')",
        [(session_id, f"{session_id}-{i}", f"/{session_id}.jsonl", i, ts,
          "assistant", _text(i)) for i in range(rows)])
    conn.commit()


def test_spill_free_connection_configuration(tmp_path, monkeypatch):
    """The deterministic half of the spill-free property, observed on the real
    deletion visit with no write measured (test regime reset; spec 4.3, #942).

    The WAL-frame and temp-byte measurement above is quarantined and runs on
    the scheduled run. This drives `_maybe_prune_conversation_retention` over
    two small expired groups, one above an injected fallback threshold, and
    checks the machine-safety configuration that measurement depends on:

    * bounded connection policy: the visit deletes on one connection of its
      own, never the caller's, and closes it when the visit ends, so the
      enlarged cache never outlives the visit; that connection waits a
      bounded time for a competing writer instead of failing at once, and
      caps the WAL it leaves behind (`journal_size_limit`), so a visit that
      grew the WAL never leaves it at its peak size on disk;
    * a spill-free group commits under temp_store=MEMORY
    * and under the whole-group cache target (#1157: 128 MiB, spill
      enabled), while the connection enumerates at 8 MiB;
    * the bounded fallback keeps that target and moves only its statement
      journal to the file temp store, charged as its reservation says;
    * a writer opened afterwards keeps SQLite's default cache size with
      in-memory statement journals (#901 spec 5.3a, Q11).
    """
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    ns["open_cache_db"]().close()
    conn = ns["open_conversations_db"](attach_cache=False)
    retention = importlib.import_module("_lib_conversation_retention")
    importlib.import_module("_lib_write_io").reset_for_tests()
    old, fresh_ts = "2025-08-01T12:00:00.000Z", "2026-07-17T08:00:00.000Z"
    _seed_small_claude_group(conn, "expire-small", 20, old)
    _seed_small_claude_group(conn, "expire-large", 60, old)
    _seed_small_claude_group(conn, "keep", 5, fresh_ts)
    monkeypatch.setattr(retention, "DELETION_FALLBACK_ROW_THRESHOLD", 40)
    opened, commits, bounds, spills, enumerated = [], [], [], [], []
    real_open = retention._open_deletion_connection

    class Spy:
        def __init__(self, inner):
            self._conn = inner

        def commit(self):
            commits.append((
                int(self._conn.execute("PRAGMA temp_store").fetchone()[0]),
                int(self._conn.execute("PRAGMA cache_size").fetchone()[0])))
            spills.append(
                int(self._conn.execute("PRAGMA cache_spill").fetchone()[0]))
            bounds.append((
                int(self._conn.execute("PRAGMA busy_timeout").fetchone()[0]),
                int(self._conn.execute(
                    "PRAGMA journal_size_limit").fetchone()[0])))
            return self._conn.commit()

        def __getattr__(self, name):
            return getattr(self._conn, name)

    def spying_open(path):
        spy = Spy(real_open(path))
        opened.append(spy)
        return spy

    monkeypatch.setattr(retention, "_open_deletion_connection", spying_open)
    real_count = retention.group_row_count

    def counting(count_conn, group):
        enumerated.append(int(count_conn.execute(
            "PRAGMA main.cache_size").fetchone()[0]))
        return real_count(count_conn, group)

    monkeypatch.setattr(retention, "group_row_count", counting)
    ops = []
    try:
        stats = retention._maybe_prune_conversation_retention(
            conn, now_utc=NOW, retention_days=180, force=True,
            record_phase=lambda kind, payload: ops.append(payload))
        assert stats is not None and stats.complete, stats
        deletes = [op for op in ops if op.get("outcome") == "ok"]
        assert sorted(op["rows"] for op in deletes) == [20, 60], ops
        # Bounded connection policy.
        assert len(opened) == 1, "one deletion connection per visit"
        assert opened[0]._conn is not conn
        with pytest.raises(sqlite3.ProgrammingError):
            opened[0]._conn.execute("SELECT 1")
        assert conn.execute("PRAGMA cache_size").fetchone()[0] == -2000, (
            "the caller's connection never takes the deletion cache")
        # Every commit of the visit runs with a bounded busy wait (neither
        # zero nor a stall of more than a minute) and a WAL size limit
        # (SQLite's default, -1, leaves the WAL at its peak size).
        assert bounds and all(0 < busy <= 60_000 and limit >= 0
                              for busy, limit in bounds), bounds
        # Each group commits its deletion (T1) and then its settlement (T2,
        # #1136), in order; the visit's completion stamp commits after them.
        assert len(commits) >= 2 * len(deletes) == 4, (commits, ops)
        by_mode = {op["mode"]: commit
                   for op, commit in zip(deletes, commits[0::2])}
        # #1157 spec §3.6: temp_store=MEMORY under the 128 MiB whole-group
        # target, spill enabled, at the production values; the connection
        # enumerates at 8 MiB, before and between its groups.
        assert by_mode["spill_free"] == (2, -retention.DELETION_GROUP_CACHE_KIB)
        assert (retention.DELETION_CACHE_SIZE_KIB,
                retention.DELETION_GROUP_CACHE_KIB,
                retention.DELETION_GROUP_CACHE_FALLBACK_KIB) == (
                    8_192, 131_072, 262_144)
        # `PRAGMA cache_spill` reads the spill threshold in pages: nonzero is
        # enabled.
        assert all(spill > 0 for spill in spills[0:2 * len(deletes):2]), spills
        assert enumerated and set(enumerated) == {
            -retention.DELETION_CACHE_SIZE_KIB}, enumerated
        # The bounded fallback: the target kept, the file temp store, its
        # charge.
        assert by_mode["fallback"] == (1, -retention.DELETION_GROUP_CACHE_KIB)
        [fallback] = [op for op in deletes if op["mode"] == "fallback"]
        assert fallback["rows"] == 60
        assert fallback["charged_bytes"] == retention.recompute_charge(
            {"phase": "delete", **fallback})
        assert conn.execute(
            "SELECT COUNT(*) FROM conversation_messages").fetchone()[0] == 5
    finally:
        conn.close()
    # A fresh ordinary writer keeps SQLite's defaults.
    fresh = ns["open_conversations_db"](attach_cache=False)
    try:
        assert fresh.execute("PRAGMA cache_size").fetchone()[0] == -2000
        assert fresh.execute("PRAGMA temp_store").fetchone()[0] == 2
    finally:
        fresh.close()


#: Injected below the 6,000-row group's working set (about 7,900 distinct
#: pages, 31 MiB), so the fallback's cache actually spills (spec G3s, Q8;
#: `dc4` T3's NEED: injecting the row threshold alone does not prove the
#: fallback's costs). Half the working set, as the production 256 MiB cap is
#: to a group of twice the threshold. A cap of 64 pages (1/123 of the working
#: set) rewrote each page 6.7 times and broke the 40 KiB-per-row bound
#: (281 MB for 6,000 rows): that bound assumes a cap of the same order as the
#: working set, which R-cov (vi) measures at production scale.
_SPILLING_CACHE_KIB = 16 * 1024


def test_the_fallback_actually_spills_and_stays_within_its_bound(
        tmp_path, monkeypatch):
    """Q5 with both injections: some page reaches the WAL more than once (the
    validity guard), the statement journal uses a temp file, the injected
    cache cap holds, and the whole operation stays within 40 KiB per deleted
    row and within its charge."""
    ns, conn, retention, db_path = _build(tmp_path, monkeypatch, "claude")
    try:
        monkeypatch.setattr(retention, "DELETION_FALLBACK_ROW_THRESHOLD", 100)
        monkeypatch.setattr(retention, "DELETION_GROUP_CACHE_KIB",
                            _SPILLING_CACHE_KIB)
        seen = []
        assert _instrument(monkeypatch, retention, seen)
        ops = []
        with _Pinned(db_path) as product:
            retention._maybe_prune_conversation_retention(
                conn, now_utc=NOW, retention_days=180, force=True,
                record_phase=lambda kind, payload: ops.append(payload))
            _page_size, frames = fx.wal_frames(db_path)
        [op] = ops
        assert op["mode"] == "fallback"
        page_size = conn.execute("PRAGMA page_size").fetchone()[0]
        distinct = len({pgno for _o, pgno, _c in frames})
        written = seen[0]["frames"]
        measurement = {"written": written, "distinct": distinct,
                       "writes": product.writes.summary(), "rows": op["rows"],
                       "charge": op["charged_bytes"]}
        assert written > distinct, ("validity: some page repeats", measurement)
        assert (seen[0]["temp_store"], seen[0]["cache_size"]) == (
            1, -_SPILLING_CACHE_KIB), ("the file temp store, the cap held",
                                       measurement)
        assert all(s["attributed"] for s in seen), (_BYPASS, seen)
        wal_bytes = written * (page_size + 24) + fx.WAL_HEADER_BYTES
        temp_bytes = product.writes.temp
        assert temp_bytes > TEMP_SLACK, (
            "validity: the statement journal reaches a temp file", measurement)
        total = wal_bytes + distinct * page_size + temp_bytes
        assert total <= 40 * KiB * op["rows"], measurement
        assert total <= op["charged_bytes"], (
            "the fallback's writes exceed its charge", measurement)
        assert op["charged_bytes"] == retention.recompute_charge(
            {"phase": "delete", **op})
    finally:
        conn.close()


def test_overflow_regions_counts_only_the_named_tables_chains(tmp_path):
    """#940 F1 fix round 3 (R3-2): `overflow_regions` counts the regions of
    the overflow chains that trace back, through the pointer map, to the named
    table's root, not every overflow entry in the file. Another table's
    chains spanning several regions do not count, and a table without an
    overflowing row counts zero."""
    page_size = fx.SCATTER_PAGE_SIZE
    per_region = page_size // 5 + 1
    db = tmp_path / "regions.db"
    conn = sqlite3.connect(db)
    try:
        conn.execute(f"PRAGMA page_size={page_size}")
        conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE other(payload BLOB)")
        conn.execute("CREATE TABLE named(payload BLOB)")
        conn.execute("CREATE TABLE small(payload BLOB)")
        # About 14 overflow pages per row, so these chains cover more than
        # three regions' worth of consecutive pages.
        conn.executemany("INSERT INTO other VALUES (?)",
                         ((b"\x01" * 14_000,)
                          for _ in range(3 * per_region // 14 + 2)))
        # One overflow page, so exactly one region.
        conn.execute("INSERT INTO named VALUES (?)", (b"\x02" * 1_500,))
        conn.execute("INSERT INTO small VALUES (?)", (b"\x03" * 10,))
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        assert fx.overflow_regions(db, page_size, table="named") == 1
        assert fx.overflow_regions(db, page_size, table="small") == 0
        assert fx.overflow_regions(db, page_size, table="other") >= 3
    finally:
        conn.close()


def test_the_secure_delete_precondition_rejects_a_mismatched_connection(
        tmp_path):
    """Revision 7k: `require_secure_delete` reads every schema of the
    connection and rejects a value other than the expected one."""
    conn = sqlite3.connect(tmp_path / "sd.db")
    try:
        conn.execute("PRAGMA secure_delete=1")
        with pytest.raises(AssertionError, match="precondition: probe has"):
            fx.require_secure_delete(conn, 0, "probe")
        assert fx.require_secure_delete(conn, 1, "probe") == {"main": 1}
        assert fx.set_secure_delete(conn, 0, "probe") == {"main": 0}
    finally:
        conn.close()


@pytest.mark.parametrize("seam, label", [
        pytest.param("_open_reclaim_connection", "reclaim connection",
                 id="reclaim"),
    ])
def test_a_reclaim_or_state_connection_outside_the_wrapper_fails(
        tmp_path, monkeypatch, seam, label):
    """#940 F1 review #1: a reclaim or state connection that a visit opens
    outside the write accounting VFS fails the measurement."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    ns["open_cache_db"]().close()
    conn = ns["open_conversations_db"](attach_cache=False)
    try:
        retention = importlib.import_module("_lib_conversation_retention")
        db_path = pathlib.Path(retention._resolve_main_db_path(conn))
    finally:
        conn.close()
    real = getattr(retention, seam)

    def opened_outside(path):
        fx.acct.deactivate()
        try:
            return real(path)
        finally:
            fx.acct.activate()

    monkeypatch.setattr(retention, seam, opened_outside)
    assert _instrument(monkeypatch, retention, [])
    with pytest.raises(fx.acct.NotAttributed,
                       match=label + ": the connection bypasses"):
        if seam == "_open_state_connection":
            retention._end_reclaim_episode(db_path)
        else:
            retention._run_reclaim_attempt(db_path, now=NOW,
                                           record_phase=None,
                                           clock=time.monotonic)


def test_a_pinned_reader_outside_the_wrapper_fails(tmp_path, monkeypatch):
    """#940 F1 fix round 2 (R2-8): `_Pinned`'s reader stays open through the
    measured interval, so it is attributed like every other measured
    connection; one opened outside the write accounting VFS fails, closed."""
    db = tmp_path / "pinned.db"
    setup = sqlite3.connect(db)
    try:
        setup.execute("PRAGMA journal_mode=WAL")
        setup.execute("CREATE TABLE cache_meta(k)")
        setup.commit()
    finally:
        setup.close()
    real_connect = sqlite3.connect
    opened = []

    def connect(*args, **kwargs):
        if opened:
            fx.acct.deactivate()
            try:
                conn = real_connect(*args, **kwargs)
            finally:
                fx.acct.activate()
        else:
            conn = real_connect(*args, **kwargs)
        opened.append(conn)
        return conn

    monkeypatch.setattr(sqlite3, "connect", connect)
    with pytest.raises(fx.acct.NotAttributed,
                       match="pinned reader: the connection bypasses"):
        with _Pinned(db):
            pass
    monkeypatch.undo()
    assert len(opened) == 2, opened
    with pytest.raises(sqlite3.ProgrammingError):
        opened[1].execute("SELECT 1")
