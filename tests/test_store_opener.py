"""Task 2 — unified store opener with version-gated schema apply.

Spec docs/superpowers/specs/2026-07-22-db-journal-redesign-design.md §6.1
(one opener, one policy) + §6.2 (version-gated schema apply).

The behavior change under test: for cache.db (and conversations.db once it
joins the framework in Task 10), the full schema executescript +
``add_column_if_missing`` probes + FTS branch run ONLY when the store's
stamped ``user_version`` differs from the migration-registry head. The
steady-state open becomes connect → PRAGMAs → one ``user_version`` read →
done, with zero DDL.

Isolation goes through the canonical ``load_script`` + ``redirect_paths``
helpers (never the real prod data dir). NOTE ``load_script()`` DROPS every
cached ``_cctally_*`` sibling from ``sys.modules`` (except ``_cctally_core``)
and bin/cctally reloads FRESH ones, so a top-level ``import _cctally_store``
would be a STALE object the reloaded ``open_cache_db`` never uses. Every test
therefore grabs the fresh sibling modules from ``sys.modules`` AFTER
``load_script()`` and monkeypatches those.
"""
import importlib
import re
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

import _cctally_core  # preserved across load_script(), safe at module top
from conftest import load_script, redirect_paths


# A DDL statement is a CREATE, an ALTER, or a `PRAGMA table_info(...)` probe
# (the three things add_column_if_missing / _apply_*_schema emit and the
# version gate must suppress). Policy PRAGMAs (journal_mode, synchronous, …),
# `PRAGMA user_version`, and plain SELECTs are NOT DDL.
def _is_ddl(sql: str) -> bool:
    s = sql.lstrip().upper()
    return s.startswith("CREATE") or s.startswith("ALTER") or s.startswith(
        "PRAGMA TABLE_INFO"
    )


class _DdlCounter:
    def __init__(self):
        self.count = 0
        self.statements = []

    def __call__(self, sql):
        if _is_ddl(sql):
            self.count += 1
            self.statements.append(sql.strip().splitlines()[0])


def _fresh_siblings():
    """The reloaded store/db modules that the current bin/cctally uses."""
    return sys.modules["_cctally_store"], sys.modules["_cctally_db"]


def _family(path: Path) -> dict:
    """Every member of `path`'s SQLite family that exists, by suffix."""
    return {suffix: Path(f"{path}{suffix}").read_bytes()
            for suffix in ("", "-wal", "-shm", "-journal")
            if Path(f"{path}{suffix}").exists()}


def _copy_family(path: Path, dest_dir: Path) -> Path:
    dest_dir.mkdir()
    dest = dest_dir / path.name
    for suffix, data in _family(path).items():
        Path(f"{dest}{suffix}").write_bytes(data)
    return dest


# --------------------------------------------------------------------------
# #1207 / #1203: helpers of the upgrade-hold tests
# --------------------------------------------------------------------------

#: The indexes 056, 057, 063 and 064 deliver over older rows, in the order the
#: schema apply builds them.
_UPGRADE_INDEXES = (
    "idx_qws_codex_reset_epoch", "idx_qws_codex_capture_epoch",
    "idx_qws_codex_anchor_capture", "idx_qws_codex_capture_exceptions",
    "idx_codex_entries_unowned", "idx_codex_barrier_targets_open",
)
_PREREAD = re.compile(
    r"SELECT \w+\([*1]\) FROM (\w+) (?:NOT INDEXED|INDEXED BY (\w+))")
#: Values that are new on every upgrade run.
_VOLATILE_META = ("cache_incarnation_id", "codex_quota_recovery_obligation")
_FLOCKS, _FTS_PROBE = "<acquire_ordered_flocks>", "<full-text probe>"


def _prereads(statements) -> list:
    """``(table, index or None)`` of each upgrade pre-read in ``statements``."""
    return [found.groups() for found in map(_PREREAD.match, statements)
            if found is not None]


def _btrees_opened(path: Path, statements) -> set:
    """The names of the b-trees SQLite opens to run ``statements`` against the
    store at ``path``. An index a statement names is not always the one that
    SQLite reads."""
    conn = sqlite3.connect(path)
    try:
        names = {root: name for name, root in conn.execute(
            "SELECT name, rootpage FROM sqlite_master WHERE rootpage > 0")}
        return {names[op[3]] for sql in statements
                for op in conn.execute(f"EXPLAIN {sql}")
                if op[1] == "OpenRead"}
    finally:
        conn.close()


def _with_open_transaction(events) -> list:
    """Each traced event with whether a transaction was open when it began."""
    out, inside = [], False
    for event in events:
        out.append((event, inside))
        if event.startswith("BEGIN"):
            inside = True
        elif event.startswith("COMMIT") or event.strip() == "ROLLBACK":
            inside = False
    return out


def _schema(conn) -> list:
    return conn.execute(
        "SELECT name, type, tbl_name, sql FROM sqlite_master ORDER BY name"
    ).fetchall()


def _schema_and_rows(path: Path) -> dict:
    """The schema and every table's rows, without the values that are new on
    every run (marker times, the store incarnation, arming times)."""
    conn = sqlite3.connect(path)
    try:
        schema = _schema(conn)
        out = {"": schema,
               "user_version": conn.execute("PRAGMA user_version").fetchone()}
        for name, kind, _table, _sql in schema:
            if kind != "table":
                continue
            rows = conn.execute(f'SELECT * FROM "{name}"').fetchall()
            if name == "schema_migrations":
                rows = [row[0] for row in rows]
            elif name == "cache_meta":
                rows = [(key, None if key in _VOLATILE_META else value)
                        for key, value in rows]
            out[name] = sorted(rows, key=repr)
        return out
    finally:
        conn.close()


def _older_populated_store(ns, _db) -> dict:
    """Leave a version-55 cache.db with rows in every table the pending steps
    scan or drop, without the ledger triggers and the later indexes, and
    return its file family for `_restore`."""
    path = _cctally_core.CACHE_DB_PATH
    conn = ns["open_cache_db"]()
    try:
        conn.executemany(
            "INSERT INTO quota_window_snapshots (source, source_root_key,"
            " source_path, line_offset, captured_at_utc, logical_limit_key,"
            " window_minutes, used_percent, resets_at_utc) VALUES ('codex',"
            " 'root', '/c/a.jsonl', ?, ?, 'primary', 10080, ?,"
            " '2026-12-08T00:00:00Z')",
            [(n, f"2026-12-0{n}T00:00:00Z", float(n)) for n in (1, 2, 3)])
        conn.execute(
            "INSERT INTO codex_session_files (path, size_bytes, mtime_ns,"
            " last_byte_offset, last_ingested_at, source_root_key,"
            " service_tier_state, last_service_tier) VALUES ('/c/a.jsonl',"
            " 10, 1, 10, '2026-12-03T00:00:00Z', 'root', 1, 'fast')")
        conn.execute(
            "INSERT INTO codex_entry_order (generation, root_key, source_path,"
            " conversation_key, account_key, model, speed, ts_us, line_offset,"
            " id, v_from) VALUES (1, 'root', '/c/a.jsonl', 'conv', '', 'm',"
            " '', 1, 1, 1, 1)")
        conn.execute(
            "INSERT INTO accounting_membership (generation, kind, scope_key,"
            " member_key, v_from, v_to, n) VALUES (1, 'k', 's', 'm', 1, 2, 1)")
        for name in _UPGRADE_INDEXES:
            conn.execute(f"DROP INDEX {name}")
        # A store from before 059 never recorded a provider shape.
        conn.execute("DELETE FROM cache_meta WHERE key = ?",
                     (_db.ACCOUNTING_SHAPE_KEY,))
        for (name,) in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'trigger'"
                " AND name LIKE 'trg_codex_accounting_%'").fetchall():
            conn.execute(f"DROP TRIGGER {name}")
        pending = [migration.name for migration in _db._CACHE_MIGRATIONS
                   if migration.name[:3] in (
                       "056", "057", "059", "060", "061", "062", "063",
                       "064", "065")]
        assert len(pending) == 9
        conn.executemany("DELETE FROM schema_migrations WHERE name = ?",
                         [(name,) for name in pending])
        conn.execute("PRAGMA user_version = 55")
        conn.commit()
    finally:
        conn.close()
    family = _family(path)
    assert set(family) == {""}, "the older store must be one closed file"
    return family


def _restore(path: Path, family: dict) -> None:
    for suffix in ("", "-wal", "-shm", "-journal"):
        Path(f"{path}{suffix}").unlink(missing_ok=True)
    for suffix, data in family.items():
        Path(f"{path}{suffix}").write_bytes(data)


def _record_events(monkeypatch, _store, also=None) -> list:
    """One ordered list of the opener's traced statements and its calls for
    the exclusive flocks."""
    events: list = []

    def on_statement(sql):
        events.append(sql.strip())
        if also is not None:
            also(sql)

    flocks = importlib.import_module("_lib_cache_writer_lock")
    real = getattr(flocks.acquire_ordered_flocks, "recorded_real",
                   flocks.acquire_ordered_flocks)

    def acquire(*args, **kwargs):
        events.append(_FLOCKS)
        return real(*args, **kwargs)

    acquire.recorded_real = real
    monkeypatch.setattr(_store, "_TRACE_HOOK", on_statement)
    monkeypatch.setattr(flocks, "acquire_ordered_flocks", acquire)
    return events


def test_epoch_hint_reads_a_wal_header_without_materializing_sidecars(
    tmp_path, monkeypatch
):
    """#1100: the deferred-epoch hint replaced its raw descriptor read (which
    dropped this process's own SQLite locks on close) with an immutable
    read, and must still leave a sidecar-less WAL-header family exactly as it
    was. Detects: a hint read that creates -wal/-shm beside a previous-epoch
    family, which the #538 transition must find cold."""
    path = tmp_path / "stats.db"
    conn = sqlite3.connect(path)
    try:
        assert conn.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        conn.execute("CREATE TABLE t (x)")
        conn.execute("PRAGMA user_version=1009")
        conn.commit()
    finally:
        conn.close()
    before = _family(path)
    assert set(before) == {""} and before[""][18:20] == b"\x02\x02"

    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    store, _db = _fresh_siblings()
    assert store._raw_user_version(path) == 1009
    assert _family(path) == before

    # Control: an ordinary read-only SQLite open of a copy does create them,
    # so the assertion above can tell the two reads apart.
    copy = _copy_family(path, tmp_path / "control")
    control = sqlite3.connect(f"{copy.as_uri()}?mode=ro", uri=True)
    try:
        control.execute("SELECT count(*) FROM sqlite_master").fetchall()
        assert set(_family(copy)) > {""}
    finally:
        control.close()


def test_epoch_hint_never_rolls_back_a_hot_journal(tmp_path, monkeypatch):
    """#1100: the hint reads the main file's header and never rolls back a
    hot -journal. Detects: a hint read that recovers (and so mutates) a
    crash-left family outside the guarded opener's maintenance fence."""
    path = tmp_path / "stats.db"
    conn = sqlite3.connect(path)
    try:
        conn.execute("PRAGMA journal_mode=DELETE")
        conn.execute("CREATE TABLE t (x)")
        conn.execute("PRAGMA user_version=1009")
        conn.commit()
    finally:
        conn.close()
    size = path.stat().st_size
    # A writer that dies mid-transaction after its pages spilled into the
    # main file: the journal is hot and the main file inconsistent.
    code = "\n".join([
        "import os, sqlite3",
        f"c = sqlite3.connect({str(path)!r}, isolation_level=None)",
        "c.execute('PRAGMA synchronous=OFF')",
        "c.execute('PRAGMA cache_size=5')",
        "c.execute('BEGIN IMMEDIATE')",
        "c.execute('CREATE TABLE crash (x)')",
        ("c.execute(\"WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i+1 "
         "FROM n WHERE i<400) INSERT INTO crash SELECT randomblob(3000) "
         "FROM n\")"),
        "os._exit(0)",
    ])
    subprocess.run([sys.executable, "-c", code], check=True)
    journal = Path(f"{path}-journal")
    assert journal.read_bytes()[:8] != b"\0" * 8
    assert path.stat().st_size > size
    before = _family(path)

    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    store, _db = _fresh_siblings()
    assert store._raw_user_version(path) == 1009
    assert _family(path) == before

    # Control: an ordinary open of a copy rolls the journal back.
    copy = _copy_family(path, tmp_path / "control")
    control = sqlite3.connect(copy)
    try:
        control.execute("SELECT count(*) FROM sqlite_master").fetchall()
    finally:
        control.close()
    assert _family(copy) != before


def test_epoch_hint_does_not_wait_on_the_maintenance_fence(
    tmp_path, monkeypatch
):
    """#1100: the hint reads without the guarded opener's maintenance-shared
    wait, so an ordinary open can still decide to defer while a rebuild
    holds maintenance. Detects: a hint that blocks every stats open behind a
    running rebuild."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    store, _db = _fresh_siblings()
    path = _cctally_core.DB_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    try:
        conn.execute("PRAGMA user_version=1009")
        conn.commit()
    finally:
        conn.close()
    lock_path = _cctally_core.STATS_LOCK_MAINTENANCE_PATH
    holder = subprocess.Popen(
        [sys.executable, "-c",
         "import fcntl,sys\n"
         "f=open(sys.argv[1],'w')\n"
         "fcntl.flock(f,fcntl.LOCK_EX)\n"
         "print('held',flush=True)\n"
         "sys.stdin.read()\n",
         str(lock_path)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "held"
        started = time.monotonic()
        assert store._raw_user_version(path) == 1009
        elapsed = time.monotonic() - started
    finally:
        holder.stdin.close()
        holder.wait(timeout=30)
    assert elapsed < store._STATS_OPEN_MAINTENANCE_WAIT_S / 5


# --------------------------------------------------------------------------
# (a) first open on a fresh dir creates the full schema
# --------------------------------------------------------------------------

def test_first_open_cache_creates_full_schema(tmp_path, monkeypatch):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    _store, _db = _fresh_siblings()
    conn = ns["open_cache_db"]()
    try:
        names = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        # Representative core tables from _apply_cache_schema.
        assert "session_entries" in names
        assert "session_files" in names
        assert "codex_session_entries" in names
        # Registry head stamped so the next open gates out.
        uv = conn.execute("PRAGMA user_version").fetchone()[0]
        assert uv == len(_db._CACHE_MIGRATIONS)
    finally:
        conn.close()


# --------------------------------------------------------------------------
# (b) second open executes ZERO DDL (version gate)
# --------------------------------------------------------------------------

def test_second_open_cache_executes_zero_ddl(tmp_path, monkeypatch):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    _store, _db = _fresh_siblings()

    # Positive control (non-vacuity): the FIRST open — a fresh DB below the
    # registry head — MUST run schema DDL through the trace hook. If this is
    # zero the hook never fires and the negative assertion below is vacuous.
    first = _DdlCounter()
    first_events = _record_events(monkeypatch, _store, also=first)
    ns["open_cache_db"]().close()
    assert first.count > 0, "trace hook never observed the first-open schema DDL"
    assert _FLOCKS in first_events, "the first open must take the flocks"

    # #1207 / #1203: the control for the pre-read. An older store runs it.
    _older_populated_store(ns, _db)
    upgrade_events = _record_events(monkeypatch, _store)
    ns["open_cache_db"]().close()
    assert _prereads(upgrade_events), "the upgrade open never ran a pre-read"

    # Negative: the steady-state open (user_version == registry head) runs ZERO
    # DDL — the whole schema executescript + add_column probes are gated out —
    # and neither reads ahead nor takes the exclusive flocks.
    second = _DdlCounter()
    second_events = _record_events(monkeypatch, _store, also=second)
    conn = ns["open_cache_db"]()
    try:
        assert second.count == 0, (
            f"steady-state open ran DDL: {second.statements}"
        )
        assert second_events, "trace hook never observed the steady-state open"
        assert _prereads(second_events) == []
        assert _FLOCKS not in second_events
    finally:
        conn.close()


# --------------------------------------------------------------------------
# (b2) an upgrade's lock holds (#1207, #1203)
# --------------------------------------------------------------------------

def test_upgrade_reads_cold_tables_before_the_flocks(tmp_path, monkeypatch):
    """Detects an upgrade that blocks every other cctally process while it
    reads cold pages: a table or index the upgrade scans or drops that no
    statement reads before the exclusive flocks, an index built inside the ledger's transaction, and the steps after
    the builds running outside one transaction, where a kill or another
    process could see half of them."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    _store, _db = _fresh_siblings()
    path = _cctally_core.CACHE_DB_PATH
    fresh = ns["open_cache_db"]()
    try:
        fresh_schema = _schema(fresh)
    finally:
        fresh.close()
    older = _older_populated_store(ns, _db)

    read_models = set(_db.ACCOUNTING_READ_MODEL_TABLES)
    expected = {"quota_window_snapshots", "codex_session_files",
                "codex_session_entries"} | {
        name for name, kind, table, _sql in fresh_schema
        if table in read_models and kind in ("table", "index")
        and not name.startswith("sqlite_autoindex_")}
    assert {"codex_entry_order", "idx_codex_entry_order_root_time",
            "idx_accounting_membership_closed"} <= expected

    events = _record_events(monkeypatch, _store)
    real_probe = _db._fts5_available

    def probe(conn):
        events.append(_FTS_PROBE)
        return real_probe(conn)

    monkeypatch.setattr(_db, "_fts5_available", probe)
    conn = ns["open_cache_db"]()
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == len(
            _db._CACHE_MIGRATIONS)
        assert _schema(conn) == fresh_schema
    finally:
        conn.close()

    traced = _with_open_transaction(events)
    before = traced[:events.index(_FLOCKS)]
    before_upgrade = tmp_path / "older.db"
    _restore(before_upgrade, older)
    unread = expected - _btrees_opened(
        before_upgrade, [sql for sql, _inside in before if _prereads([sql])])
    read_inside = [sql for sql, inside in before if inside and _prereads([sql])]
    builds = [next(at for at, sql in enumerate(events) if sql.startswith(
        f"CREATE INDEX IF NOT EXISTS {name} ")) for name in _UPGRADE_INDEXES]
    built_inside = [events[at].split(" ON ")[0] for at in builds
                    if traced[at][1]]
    assert (unread, read_inside, built_inside) == (set(), [], [])

    after = events[max(builds) + 1:]
    begin = next(at for at, sql in enumerate(after) if sql.startswith("BEGIN"))
    end = next(at for at, sql in enumerate(after)
               if at > begin and sql.startswith(("COMMIT", "ROLLBACK")))
    metadata = next(at for at, sql in enumerate(after) if sql.startswith(
        "CREATE INDEX IF NOT EXISTS idx_codex_entries_root_path_time "))
    assert begin < metadata < after.index(_FTS_PROBE) < end
    assert max(builds) > events.index(_FLOCKS)


@pytest.mark.parametrize("index, table, migration", [
    ("idx_qws_codex_capture_exceptions", "quota_window_snapshots",
     "063_codex_capture_exceptions"),
    ("idx_codex_entries_unowned", "codex_session_entries",
     "064_codex_hook_probe_indexes"),
])
def test_one_missing_index_prereads_only_its_table(
        tmp_path, monkeypatch, index, table, migration):
    """User failure: an upgrade that blocks every other command while it
    reads a large table with the locks held, or one that reads a table whose
    index is already there."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    store, db = _fresh_siblings()
    conn = ns["open_cache_db"]()
    try:
        conn.execute(f"DROP INDEX {index}")
        conn.execute("DELETE FROM schema_migrations WHERE name = ?",
                     (migration,))
        conn.execute(f"PRAGMA user_version={int(migration[:3]) - 1}")
        conn.commit()
    finally:
        conn.close()
    events = _record_events(monkeypatch, store)
    conn = ns["open_cache_db"]()
    try:
        assert _prereads(events[:events.index(_FLOCKS)]) == [(table, None)]
        assert conn.execute("PRAGMA user_version").fetchone() == (
            len(db._CACHE_MIGRATIONS),)
        assert conn.execute("SELECT 1 FROM schema_migrations WHERE name = ?",
                            (migration,)).fetchone()
    finally:
        conn.close()


class _FaultyReads:
    """The opener's connection with a fault injected before chosen pre-reads."""

    def __init__(self, conn, faults):
        self._conn, self._faults = conn, faults
        self.attempted, self.completed = [], []

    def execute(self, sql, *args):
        reads = _prereads([sql])
        self.attempted += reads
        for read in reads:
            self._faults.get(read, lambda: None)()
        cursor = self._conn.execute(sql, *args)
        self.completed += reads
        return cursor


def _inject_read_faults(monkeypatch, _db, faults) -> list:
    """Run the opener's own pre-read over a `_FaultyReads`; returns the list
    the wrapped connection is appended to."""
    seen: list = []
    real = _db.preread_pending_upgrade

    def preread(conn):
        seen.append(_FaultyReads(conn, faults))
        return real(seen[-1])

    monkeypatch.setattr(_db, "preread_pending_upgrade", preread)
    return seen


@pytest.mark.parametrize(
    "case", ["unreadable", "empty"])
def test_upgrade_survives_a_failed_or_absent_preread(
    tmp_path, monkeypatch, case
):
    """Detects an upgrade that fails, or ends in another state, because a
    pre-read found its object gone or the store busy; and a pre-read where
    none is due: under a rollback journal, where a long read blocks writers,
    on a new store, and on a store ahead of this binary."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    _store, _db = _fresh_siblings()
    path = _cctally_core.CACHE_DB_PATH
    older = _older_populated_store(ns, _db)

    # Control: the undisturbed upgrade of this store does read ahead.
    events = _record_events(monkeypatch, _store)
    ns["open_cache_db"]().close()
    assert _prereads(events)
    undisturbed = _schema_and_rows(path)

    def change(sql):
        other = sqlite3.connect(path, isolation_level=None)
        try:
            other.execute(sql)
        finally:
            other.close()

    def busy():
        exc = sqlite3.OperationalError("database is locked")
        exc.sqlite_errorcode = sqlite3.SQLITE_BUSY
        raise exc

    seen = []
    _restore(path, older)
    if case == "unreadable":
        gone = {
            ("quota_window_snapshots", None): busy,
            ("codex_entry_order", None):
                lambda: change("DROP TABLE codex_entry_order"),
            ("accounting_membership", "idx_accounting_membership_closed"):
                lambda: change("DROP INDEX idx_accounting_membership_closed"),
        }
        seen = _inject_read_faults(monkeypatch, _db, gone)
    elif case == "rollback_journal":
        change("PRAGMA journal_mode = DELETE")
    elif case == "empty":
        # A first open killed after it set the journal mode.
        _restore(path, {})
        change("PRAGMA journal_mode = WAL")
    else:
        change(f"PRAGMA user_version = {len(_db._CACHE_MIGRATIONS) + 1}")

    events = _record_events(monkeypatch, _store)
    conn = ns["open_cache_db"]()
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == len(
            _db._CACHE_MIGRATIONS)
    finally:
        conn.close()
    assert _FLOCKS in events
    if case == "unreadable":
        (reads,) = seen
        assert set(gone) <= set(reads.attempted)
        assert not set(gone) & set(reads.completed)
        assert reads.completed[-1] == ("codex_session_files", None)
    else:
        assert _prereads(events) == []
    if case in ("unreadable", "rollback_journal"):
        assert _schema_and_rows(path) == undisturbed


def test_a_damaged_read_model_still_opens(tmp_path, monkeypatch):
    """Detects a pre-read that turns tolerated damage into a store that no
    command can open. A migration that fails on a damaged read model is logged
    and leaves the cache usable, and reading that table early must not change
    that."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    _store, _db = _fresh_siblings()
    path = _cctally_core.CACHE_DB_PATH
    _older_populated_store(ns, _db)
    conn = sqlite3.connect(path)
    try:
        page_size = conn.execute("PRAGMA page_size").fetchone()[0]
        root = conn.execute(
            "SELECT rootpage FROM sqlite_master"
            " WHERE name = 'codex_entry_order'").fetchone()[0]
    finally:
        conn.close()
    with open(path, "r+b") as store:
        store.seek((root - 1) * page_size)
        store.write(b"\xff" * page_size)

    events = _record_events(monkeypatch, _store)
    conn = ns["open_cache_db"]()
    try:
        assert conn.execute(
            "SELECT COUNT(*) FROM quota_window_snapshots").fetchone() == (3,)
        assert conn.execute(
            "SELECT 1 FROM schema_migrations"
            " WHERE name = '059_antigravity_accounting'").fetchone() is None
    finally:
        conn.close()
    before = _prereads(events[:events.index(_FLOCKS)])
    assert ("codex_entry_order", None) in before
    assert before[-1] == ("codex_session_files", None)


@pytest.mark.parametrize("stop", [
    "after_ledger", "idx_codex_barrier_targets_open"])
def test_interrupted_schema_apply_resumes(tmp_path, monkeypatch, stop):
    """Detects a step of the schema apply that is not durable on its own (a
    kill during a later index build then repeats the slow ones) or that the
    next open cannot repeat, which would leave an upgraded store unlike an
    uninterrupted one."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    _store, _db = _fresh_siblings()
    cache = sys.modules["_cctally_cache"]
    path = _cctally_core.CACHE_DB_PATH
    older = _older_populated_store(ns, _db)
    ns["open_cache_db"]().close()
    uninterrupted = _schema_and_rows(path)
    ledger = {name for name, kind, _table, _sql in uninterrupted[""]
              if kind == "trigger" and name.startswith("trg_codex_accounting_")}
    assert ledger

    _restore(path, older)
    opened = []
    real_open = cache._cache_open_guarded

    def deny(action, name, *_rest):
        return (sqlite3.SQLITE_DENY
                if action == sqlite3.SQLITE_CREATE_INDEX and name == stop
                else sqlite3.SQLITE_OK)

    def open_guarded():
        opened.append(real_open())
        opened[-1].set_authorizer(deny)
        return opened[-1]

    def killed(_conn):
        raise sqlite3.DatabaseError("not authorized: killed after the ledger")

    with monkeypatch.context() as patch:
        patch.setattr(cache, "_cache_open_guarded", open_guarded)
        if stop == "after_ledger":
            patch.setattr(
                _db, "_apply_codex_retained_identity_inventory", killed)
        with pytest.raises(sqlite3.DatabaseError, match="not authorized"):
            ns["open_cache_db"]()
    # A killed process's open transaction is rolled back.
    for conn in opened:
        conn.close()

    other = sqlite3.connect(path)
    try:
        present = {name for name, *_rest in _schema(other)}
        version = other.execute("PRAGMA user_version").fetchone()[0]
    finally:
        other.close()
    earlier = (() if stop == "after_ledger"
               else _UPGRADE_INDEXES[:_UPGRADE_INDEXES.index(stop)])
    assert (ledger - present, present & set(_UPGRADE_INDEXES), version) == (
        set(), set(earlier), 55)

    ns["open_cache_db"]().close()
    assert _schema_and_rows(path) == uninterrupted


def test_second_open_cache_reconciles_durable_migration_error_without_ddl(
    tmp_path, monkeypatch
):
    """The version-current fast opener retries stale sentinel cleanup."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    _store, _db = _fresh_siblings()
    ns["open_cache_db"]().close()

    applied_name = _db._CACHE_MIGRATIONS[-1].name
    qualified_name = f"cache.db:{applied_name}"
    _cctally_core.LOG_DIR.mkdir(parents=True, exist_ok=True)
    _cctally_core.MIGRATION_ERROR_LOG_PATH.write_text(
        f"[2026-07-24T10:00:00Z] {qualified_name}\n"
        "  RuntimeError: stale cache failure\n"
        "  Traceback: stale cache traceback\n\n"
        "[2026-07-24T10:01:00Z] stats.db:999_unresolved\n"
        "  RuntimeError: live stats failure\n"
        "  Traceback: live stats traceback\n\n"
    )

    counter = _DdlCounter()
    monkeypatch.setattr(_store, "_TRACE_HOOK", counter)
    ns["open_cache_db"]().close()

    assert counter.count == 0, (
        f"sentinel reconciliation must not re-run schema DDL: {counter.statements}"
    )
    remaining = _cctally_core.MIGRATION_ERROR_LOG_PATH.read_text()
    assert qualified_name not in remaining
    assert "stats.db:999_unresolved" in remaining


def test_epoch_current_stats_open_reconciles_durable_migration_error(
    tmp_path, monkeypatch
):
    """The live epoch fast path retries stale stats sentinel cleanup."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    _store, _db = _fresh_siblings()
    first = ns["open_db"]()
    try:
        assert first.execute("PRAGMA user_version").fetchone()[0] == (
            _cctally_core.STATS_INDEX_EPOCH
        )
    finally:
        first.close()

    applied_name = _db._STATS_MIGRATIONS[-1].name
    qualified_name = f"stats.db:{applied_name}"
    _cctally_core.LOG_DIR.mkdir(parents=True, exist_ok=True)
    _cctally_core.MIGRATION_ERROR_LOG_PATH.write_text(
        f"[2026-07-24T10:00:00Z] {qualified_name}\n"
        "  RuntimeError: stale stats failure\n"
        "  Traceback: stale stats traceback\n\n"
        "[2026-07-24T10:01:00Z] cache.db:999_unresolved\n"
        "  RuntimeError: live cache failure\n"
        "  Traceback: live cache traceback\n\n"
    )

    ns["open_db"]().close()

    remaining = _cctally_core.MIGRATION_ERROR_LOG_PATH.read_text()
    assert qualified_name not in remaining
    assert "cache.db:999_unresolved" in remaining


# --------------------------------------------------------------------------
# (c) bumping the registry head re-triggers apply exactly once
# --------------------------------------------------------------------------

def test_registry_bump_retriggers_apply_once(tmp_path, monkeypatch):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    _store, _db = _fresh_siblings()
    ns["open_cache_db"]().close()  # schema created, user_version == head

    # Bump the registry head with a no-op migration. Append IN PLACE to the one
    # shared list object: _cctally_cache._CACHE_MIGRATIONS is bound to the very
    # same list as _cctally_db._CACHE_MIGRATIONS, so both the version gate
    # (schema_current) and the dispatcher registry see the +1 head. Manual
    # pop() in finally restores it (monkeypatch can't undo an in-place append).
    reg = _db._CACHE_MIGRATIONS
    fake = _db.Migration(
        seq=len(reg) + 1,
        name=f"{len(reg) + 1:03d}_store_test_noop",
        handler=lambda conn: None,
    )
    reg.append(fake)
    try:
        # First open after the bump: schema_current() is now false → the schema
        # apply re-triggers (DDL > 0) AND the dispatcher runs+stamps the fake,
        # advancing user_version to the new head.
        counter = _DdlCounter()
        monkeypatch.setattr(_store, "_TRACE_HOOK", counter)
        ns["open_cache_db"]().close()
        assert counter.count > 0, "registry bump did not re-trigger schema apply"

        # Next open: user_version now equals the bumped head → gated out again.
        counter2 = _DdlCounter()
        monkeypatch.setattr(_store, "_TRACE_HOOK", counter2)
        conn = ns["open_cache_db"]()
        try:
            assert counter2.count == 0, (
                f"apply re-ran after the bump was absorbed: {counter2.statements}"
            )
            assert conn.execute("PRAGMA user_version").fetchone()[0] == len(reg)
        finally:
            conn.close()
    finally:
        reg.pop()


# --------------------------------------------------------------------------
# (d) PRAGMA values per store match the §6.1 policy table
# --------------------------------------------------------------------------

def _pragma(conn, name):
    return conn.execute(f"PRAGMA {name}").fetchone()[0]


def test_pragma_policy_cache(tmp_path, monkeypatch):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    conn = ns["open_cache_db"]()
    try:
        assert _pragma(conn, "journal_mode") == "wal"
        assert _pragma(conn, "synchronous") == 1  # NORMAL
        assert _pragma(conn, "busy_timeout") == 15000
        assert _pragma(conn, "journal_size_limit") == 128 * 1024 * 1024
        assert _pragma(conn, "auto_vacuum") == 2  # INCREMENTAL
        # #901 §5.3a (Q11): statement journals in memory; cache size unchanged.
        assert _pragma(conn, "temp_store") == 2  # MEMORY
        assert _pragma(conn, "cache_size") == -2000
    finally:
        conn.close()


def test_pragma_policy_stats(tmp_path, monkeypatch):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    conn = ns["open_db"]()
    try:
        assert _pragma(conn, "journal_mode") == "delete"
        assert _pragma(conn, "synchronous") == 2  # FULL
        assert _pragma(conn, "busy_timeout") == 15000
        assert _pragma(conn, "journal_size_limit") == 16 * 1024 * 1024
        # stats auto_vacuum stays NONE on a normal open (§6.1: INCREMENTAL only
        # from the first epoch rebuild, never at in-place cutover).
        assert _pragma(conn, "auto_vacuum") == 0
        assert _pragma(conn, "temp_store") == 2  # MEMORY (#901 Q11)
        assert _pragma(conn, "cache_size") == -2000
        assert not Path(str(ns["DB_PATH"]) + "-wal").exists()
        assert not Path(str(ns["DB_PATH"]) + "-shm").exists()
    finally:
        conn.close()


def test_pragma_policy_conversations(tmp_path, monkeypatch):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    conn = ns["open_conversations_db"](attach_cache=False)
    try:
        assert _pragma(conn, "journal_mode") == "wal"
        assert _pragma(conn, "synchronous") == 1
        assert _pragma(conn, "busy_timeout") == 15000
        assert _pragma(conn, "journal_size_limit") == 128 * 1024 * 1024
        assert _pragma(conn, "auto_vacuum") == 2
        assert _pragma(conn, "temp_store") == 2  # MEMORY (#901 Q11)
        assert _pragma(conn, "cache_size") == -2000
    finally:
        conn.close()


# --------------------------------------------------------------------------
# (e) conversations still attaches cache.db read-only
# --------------------------------------------------------------------------

def test_conversations_attaches_cache_ro(tmp_path, monkeypatch):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    conn = ns["open_conversations_db"](attach_cache=True)
    try:
        dbs = {r[1] for r in conn.execute("PRAGMA database_list").fetchall()}
        assert "cache_db" in dbs
        # The attach is read-only: a write against cache_db must be refused.
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("CREATE TABLE cache_db.should_fail (x INTEGER)")
    finally:
        conn.close()
