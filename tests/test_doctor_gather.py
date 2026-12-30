"""Gather-layer tests for doctor_gather_state in bin/cctally.

Drives the function via subprocess so the bin/cctally import-time
side effects (path constants, banner machinery) execute in a fresh
process under a fake HOME.
"""
import json
import os
import pathlib
import sqlite3
import subprocess
import sys
import textwrap
import time

import pytest

REPO = pathlib.Path(__file__).resolve().parent.parent
CCTALLY = REPO / "bin" / "cctally"


def _run_gather(home: pathlib.Path, *, runtime_bind: "str | None" = None,
                now_iso: "str | None" = "2026-05-13T14:22:31+00:00",
                env_extra: "dict | None" = None,
                pre_call: str = "", post_call: str = "") -> dict:
    """Invoke the in-process gather via a one-liner driver script.

    If now_iso is None, the driver passes now_utc=None — exercising the
    env-fallback path (CCTALLY_AS_OF or wall-clock) inside the gather.

    pre_call is python source injected after the module loads but before
    doctor_gather_state runs — used to monkeypatch module-level helpers
    (e.g. force `_setup_is_brew_install` to True without a keg copy).
    """
    # #787: an existing data dir is owner-established (0700), as on every
    # install; Doctor's diagnostic sessions read only a private data dir.
    data_dir = home / ".local" / "share" / "cctally"
    if data_dir.is_dir():
        data_dir.chmod(0o700)
    if now_iso is None:
        now_arg = "None"
    else:
        now_arg = f"dt.datetime.fromisoformat({now_iso!r})"
    pre_call_stmt = f"exec({pre_call!r})" if pre_call else ""
    post_call_stmt = f"exec({post_call!r})" if post_call else ""
    driver = textwrap.dedent(f"""
        import sys, json, datetime as dt
        sys.path.insert(0, {str(REPO / 'bin')!r})
        import importlib.machinery, importlib.util
        loader = importlib.machinery.SourceFileLoader("cctally", {str(CCTALLY)!r})
        spec = importlib.util.spec_from_loader("cctally", loader)
        mod = importlib.util.module_from_spec(spec)
        # Register BEFORE exec — dataclass()'s frozen path inspects
        # sys.modules[cls.__module__].__dict__, which would NPE otherwise.
        sys.modules["cctally"] = mod
        loader.exec_module(mod)
        # #787 / #861 spec 5.1: this driver is a process owner, like the
        # CLI main thread that runs `doctor`.
        sys.modules["_cctally_core"].establish_script_owner()
        {pre_call_stmt}
        st = mod.doctor_gather_state(
            now_utc={now_arg},
            runtime_bind={runtime_bind!r},
        )
        # Serialize the dataclass via dataclasses.asdict for assertion.
        import dataclasses
        d = dataclasses.asdict(st)
        {post_call_stmt}
        # datetimes → isoformat for JSON-safety
        def _norm(v):
            if isinstance(v, dt.datetime):
                return v.isoformat()
            if isinstance(v, dict):
                return {{k: _norm(vv) for k, vv in v.items()}}
            if isinstance(v, list):
                return [_norm(x) for x in v]
            return v
        print(json.dumps(_norm(d), default=str))
    """)
    env = os.environ.copy()
    env["HOME"] = str(home)
    env["TZ"] = "Etc/UTC"
    # Issue #109: the codex_jsonl_present probe now reads $CODEX_HOME. Neutralize
    # a dev's exported value so the default-root probe resolves to <home>/.codex;
    # tests that exercise multi-root opt in by passing CODEX_HOME via env_extra.
    env.pop("CODEX_HOME", None)
    if env_extra:
        env.update(env_extra)
    res = subprocess.run(
        [sys.executable, "-c", driver],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr
    return json.loads(res.stdout)


def test_gather_install_is_brew_true_when_keg(tmp_path):
    """install_is_brew reads `_setup_is_brew_install(repo_root)`. The gather
    subprocess runs the worktree binary (never a keg copy), so force the
    helper True to prove the wiring populates the field rather than
    hardcoding False."""
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude" / "projects").mkdir()
    st = _run_gather(
        tmp_path,
        pre_call="mod._setup_is_brew_install = lambda *a, **k: True",
    )
    assert st["install_is_brew"] is True


def test_gather_skips_every_cache_probe_while_repair_owner_is_live(tmp_path):
    (tmp_path / ".claude" / "projects").mkdir(parents=True)
    pre_call = textwrap.dedent("""
        import os, sqlite3, time
        cache = mod.open_cache_db()
        cache.close()
        db_mod = mod._load_sibling("_cctally_db")
        marker = db_mod._repair_marker_path(mod._cctally_core.CACHE_DB_PATH)
        marker.write_text(db_mod._encode_repair_owner(
            pid=os.getpid(),
            process_start=db_mod._process_start_identity(os.getpid()),
            claim_id="doctor-live-owner",
            created_ns=time.time_ns(),
        ))
        real_connect = sqlite3.connect
        def guarded_connect(target, *args, **kwargs):
            if str(target).split("?", 1)[0].endswith("cache.db"):
                raise AssertionError("doctor opened cache.db during live repair")
            return real_connect(target, *args, **kwargs)
        sqlite3.connect = guarded_connect
    """)

    st = _run_gather(tmp_path, pre_call=pre_call)

    assert st["cache_repair_marker"]["exists"] is True
    assert st["cache_repair_marker"]["live"] is True
    assert st["cache_entries_count"] is None
    assert st["codex_entries_count"] is None
    assert st["parse_health_claude"] is None


# --- U9: conversation_sessions rollup gather (#217 S1) ----------------------

def _seed_rollup_cache(home: pathlib.Path, *, rollup_rows: int,
                       msg_sessions: int, pending_flag: "str | None" = None):
    """Build conversations.db at <home>/.local/share/cctally/ (via the real
    conversation schema) with `rollup_rows` conversation_sessions rows and
    `msg_sessions` distinct conversation_messages session_ids, optionally arming
    a `pending_flag` in cache_meta. Mirrors the path the gather reads."""
    import sqlite3
    sys.path.insert(0, str(REPO / "bin"))
    import _cctally_db as db  # noqa: PLC0415
    cdir = home / ".local" / "share" / "cctally"
    cdir.mkdir(parents=True, exist_ok=True)
    # #787 AD22: the maintenance lock every owner open creates; a diagnostic
    # read treats a missing one as an absent store and never creates it.
    (cdir / "conversations.db.maintenance.lock").touch()
    conn = sqlite3.connect(str(cdir / "conversations.db"))
    try:
        db._apply_conversations_schema(conn)
        for i in range(rollup_rows):
            conn.execute(
                "INSERT INTO conversation_sessions(session_id, msg_count) "
                "VALUES (?, ?)", (f"sess-{i}", 1))
        for i in range(msg_sessions):
            conn.execute(
                "INSERT INTO conversation_messages"
                "(session_id, uuid, source_path, byte_offset, timestamp_utc, "
                " entry_type, text, blocks_json, is_sidechain) "
                "VALUES (?,?,?,?,?,?,?,?,0)",
                (f"sess-{i}", f"u-{i}", "a.jsonl", i,
                 "2026-06-01T00:00:00Z", "human", "hi", "[]"))
        if pending_flag is not None:
            db._set_cache_meta(conn, pending_flag, "1")
        conn.commit()
    finally:
        conn.close()


def test_codex_metadata_health_rereads_only_changed_paths_and_tracks_every_input(
        tmp_path, monkeypatch):
    """Detects: (a) a doctor run re-scanning the whole Codex accounting
    history after an ingest appended rows to one file (#862 I8k: the memo was
    keyed on ``codex_physical_mutation_seq``, which every Codex ingest
    advances, so each 30 s refresh under activity paid ~0.43 s at full size),
    and (b) a reused partition that differs from a fresh one after any input
    changed: an accounting row inserted, deleted, re-keyed, unkeyed, moved,
    re-rooted or made unusable; a thread deleted, inserted or re-pointed; a
    file alias inserted, re-pointed or deleted; a write from another process;
    a bulk clear's ``full`` marker; a pruned ledger; a ledger trigger missing
    then restored, observed by a gather or (#1216 §5.9) not; or the store
    replaced; and (c) an unchanged store's
    gather re-reading the thread and alias inventory for the undecodable
    reason every 30 s (18 ms at full size), while a thread made undecodable
    by an ingest is still seen. Work is measured in VM steps
    through a progress handler on the connection the doctor is given."""
    import shutil
    import subprocess
    sys.path.insert(0, str(REPO / "tests"))
    from conftest import load_script, redirect_paths  # noqa: PLC0415
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    import _cctally_db as db  # noqa: PLC0415
    import _cctally_doctor as doctor  # noqa: PLC0415
    monkeypatch.setattr(doctor, "_CODEX_PROJECT_METADATA_MEMO", {})
    path = tmp_path / "cache.db"
    conn = sqlite3.connect(str(path), isolation_level=None)
    db._apply_cache_schema(conn)
    counter = {"line": 0}

    def entry(source_path, conversation, *, root="root-a",
              ts="2026-05-12T00:00:00Z", c=None):
        counter["line"] += 1
        (c or conn).execute(
            "INSERT INTO codex_session_entries(source_path, line_offset,"
            " timestamp_utc, session_id, model, total_tokens,"
            " source_root_key, conversation_key) VALUES"
            " (?, ?, ?, 'native', 'gpt-test', 1, ?, ?)",
            (source_path, counter["line"], ts, root, conversation))

    def thread(conversation, native, source_path):
        conn.execute(
            "INSERT INTO codex_conversation_threads(conversation_key,"
            " source_root_key, native_thread_id, root_thread_id, source_path)"
            " VALUES (?, 'root-a', ?, ?, ?)",
            (conversation, native, native, source_path))

    def alias(source_path, native):
        conn.execute(
            "INSERT INTO codex_session_files(path, size_bytes, mtime_ns,"
            " last_byte_offset, last_ingested_at, source_root_key,"
            " last_native_thread_id) VALUES (?, 1, 1, 1,"
            " '2026-05-12T00:00:00Z', 'root-a', ?)", (source_path, native))

    def ingest_tick():
        # What every Codex ingest does beside its rows (the prior memo key).
        conn.execute(
            "INSERT INTO cache_meta(key, value) VALUES"
            " ('codex_physical_mutation_seq', '1') ON CONFLICT(key)"
            " DO UPDATE SET value = CAST(value AS INTEGER) + 1")

    conn.execute("BEGIN")
    thread("key-a", "native-a", "/codex/big.jsonl")
    thread("key-s", "native-s", "/codex/small.jsonl")
    for _ in range(2000):
        entry("/codex/big.jsonl", "key-a")
    for _ in range(3):
        entry("/codex/small.jsonl", "key-s")
    alias("/codex/child.jsonl", "native-a")
    entry("/codex/child.jsonl", "key-child")
    entry("/codex/small.jsonl", None)
    entry("/codex/small.jsonl", "key-s", ts="not-a-time")
    entry("/codex/orphan.jsonl", "key-s", root=None)
    ingest_tick()
    conn.execute("COMMIT")
    steps = [0]
    conn.set_progress_handler(
        lambda: steps.__setitem__(0, steps[0] + 1) or 0, 10)

    def gather(cold=False):
        steps[0] = 0
        result = doctor._load_codex_project_metadata_health_for_doctor(
            conn, force_cold=cold)
        return result, steps[0]

    first, _ = gather()
    cold, cold_work = gather(cold=True)
    assert first == cold
    assert cold.missing_conversation_key_rows == 1
    assert cold.malformed_accounting_rows == 1
    assert cold.missing_thread_join_rows == 1  # the rootless row
    again, idle_work = gather()
    assert again == cold and idle_work * 20 < cold_work, (idle_work, cold_work)
    # Unchanged store: the undecodable-metadata reason's thread and alias
    # inventory is not re-read either (it was, every 30 s, idle or not).
    import _cctally_source_analytics as analytics  # noqa: PLC0415
    inventories = []
    real_inventory = analytics.load_codex_thread_metadata_inventory
    monkeypatch.setattr(
        analytics, "load_codex_thread_metadata_inventory",
        lambda *a, **k: inventories.append(1) or real_inventory(*a, **k))
    assert gather()[0] == cold and inventories == []
    ingest_tick()
    assert gather()[0] == cold and inventories == [1], (
        "non-vacuity: an ingest's sequence advance re-reads the inventory")
    entry("/codex/small.jsonl", "key-s")
    ingest_tick()
    appended, append_work = gather()
    assert appended == gather(cold=True)[0]
    assert appended.total_rows == cold.total_rows + 1
    assert append_work * 20 < cold_work, (append_work, cold_work)

    def ledger_trigger_restored():
        db._apply_codex_accounting_change_ledger(conn)
        entry("/codex/small.jsonl", "key-s")

    def unobserved_ledger_outage():
        # #1216 §5.9: the trigger is dropped, a keyless row written and the
        # ledger restored, all between two gathers, so no gather sees the
        # outage; the restored ledger's sequence never moved for that row.
        conn.execute("DROP TRIGGER trg_codex_accounting_ins")
        entry("/codex/small.jsonl", None)
        ingest_tick()
        db._apply_codex_accounting_change_ledger(conn)

    def bulk_clear():
        conn.execute("BEGIN")
        conn.execute("INSERT INTO cache_meta(key, value)"
                     " VALUES ('codex_accounting_bulk_clear', '1')")
        conn.execute("DELETE FROM codex_session_entries"
                     " WHERE source_path = '/codex/orphan.jsonl'")
        conn.execute("DELETE FROM cache_meta"
                     " WHERE key = 'codex_accounting_bulk_clear'")
        conn.execute("UPDATE cache_meta SET value = CAST(value AS INTEGER)"
                     " + 1 WHERE key = 'codex_accounting_mutation_seq'")
        conn.execute("INSERT INTO codex_accounting_change_log"
                     " (mutation_seq, change_kind) SELECT CAST(value AS"
                     " INTEGER), 'full' FROM cache_meta"
                     " WHERE key = 'codex_accounting_mutation_seq'")
        conn.execute("COMMIT")

    def pruned():
        entry("/codex/small.jsonl", "key-s")
        entry("/codex/small.jsonl", "key-s")
        conn.execute("DELETE FROM codex_accounting_change_log WHERE"
                     " mutation_seq < (SELECT MAX(mutation_seq)"
                     " FROM codex_accounting_change_log)")

    def other_process():
        subprocess.run([sys.executable, "-c", (
            "import sqlite3, sys; c = sqlite3.connect(sys.argv[1]);"
            " c.execute(\"INSERT INTO codex_session_entries(source_path,"
            " line_offset, timestamp_utc, session_id, model, total_tokens,"
            " source_root_key, conversation_key) VALUES ('/codex/small.jsonl',"
            " 99999, '2026-05-12T00:00:00Z', 'native', 'gpt-test', 1,"
            " 'root-a', 'key-unknown')\"); c.commit()"), str(path)],
            check=True)

    small_one = ("SELECT MIN(id) FROM codex_session_entries"
                 " WHERE source_path = '/codex/small.jsonl'")
    mutations = (
        ("row deleted", lambda: conn.execute(
            f"DELETE FROM codex_session_entries WHERE id = ({small_one})")),
        ("row unkeyed", lambda: conn.execute(
            "UPDATE codex_session_entries SET conversation_key = NULL"
            f" WHERE id = ({small_one})")),
        ("row re-keyed to no thread", lambda: conn.execute(
            "UPDATE codex_session_entries SET conversation_key ="
            f" 'key-unknown' WHERE id = ({small_one})")),
        ("row made unusable", lambda: conn.execute(
            "UPDATE codex_session_entries SET timestamp_utc = 'bad'"
            " WHERE id = (SELECT MAX(id) FROM codex_session_entries"
            " WHERE source_path = '/codex/small.jsonl')")),
        # Out of the file whose alias rescued it: its join now fails.
        ("row moved", lambda: conn.execute(
            "UPDATE codex_session_entries SET source_path ="
            " '/codex/moved.jsonl' WHERE source_path = '/codex/child.jsonl'")),
        ("row moved back", lambda: conn.execute(
            "UPDATE codex_session_entries SET source_path ="
            " '/codex/child.jsonl' WHERE source_path = '/codex/moved.jsonl'")),
        ("row re-rooted", lambda: conn.execute(
            "UPDATE codex_session_entries SET source_root_key = NULL"
            " WHERE id = (SELECT MAX(id) FROM codex_session_entries"
            " WHERE source_path = '/codex/big.jsonl')")),
        ("thread deleted", lambda: conn.execute(
            "DELETE FROM codex_conversation_threads"
            " WHERE conversation_key = 'key-s'")),
        ("thread inserted", lambda: thread(
            "key-s", "native-s", "/codex/small.jsonl")),
        ("thread for the unknown key", lambda: thread(
            "key-unknown", "native-u", "/codex/small.jsonl")),
        ("thread re-pointed", lambda: conn.execute(
            "UPDATE codex_conversation_threads SET native_thread_id ="
            " 'native-z' WHERE conversation_key = 'key-a'")),
        ("alias re-pointed", lambda: conn.execute(
            "UPDATE codex_session_files SET last_native_thread_id ="
            " 'native-z' WHERE path = '/codex/child.jsonl'")),
        ("alias deleted", lambda: conn.execute(
            "DELETE FROM codex_session_files"
            " WHERE path = '/codex/child.jsonl'")),
        ("alias inserted", lambda: alias("/codex/child.jsonl", "native-s")),
        # Moves no ledger row: the thread trigger watches join columns only.
        ("thread metadata made undecodable", lambda: conn.execute(
            "UPDATE codex_conversation_threads SET cwd = CAST(X'ff' AS BLOB)"
            " WHERE conversation_key = 'key-a'")),
        ("another process", other_process),
        ("bulk clear", bulk_clear),
        ("ledger pruned", pruned),
        ("ledger trigger missing", lambda: (
            conn.execute("DROP TRIGGER trg_codex_accounting_ins"),
            entry("/codex/small.jsonl", "key-s"))),
        ("ledger trigger restored", ledger_trigger_restored),
        ("ledger trigger outage no gather observed", unobserved_ledger_outage),
    )
    previous = appended
    for label, mutate in mutations:
        mutate()
        ingest_tick()
        reused, _work = gather()
        fresh, _ = gather(cold=True)
        assert reused == fresh, label
        assert fresh != previous, label
        previous = fresh
    settled, settled_work = gather()
    assert settled == previous and settled_work * 20 < cold_work
    conn.close()
    replacement = tmp_path / "replacement.db"
    shutil.copy(path, replacement)
    other = sqlite3.connect(str(replacement), isolation_level=None)
    entry("/codex/small.jsonl", "key-s", c=other)
    # The replacement is behind on its ledger sequence on purpose: a memo
    # keyed on the sequence alone would serve the old file's partition.
    other.execute("UPDATE cache_meta SET value = '0'"
                  " WHERE key = 'codex_accounting_mutation_seq'")
    other.close()
    os.replace(replacement, path)
    conn = sqlite3.connect(str(path), isolation_level=None)
    swapped = doctor._load_codex_project_metadata_health_for_doctor(conn)
    assert swapped == doctor._load_codex_project_metadata_health_for_doctor(
        conn, force_cold=True)
    assert swapped.total_rows == previous.total_rows + 1
    conn.close()


def test_doctor_metadata_memo_keys_the_connections_own_file(tmp_path):
    """The memo key must describe the file the passed connection reads.

    Two stores holding the same physical mutation sequence differ in content;
    a key built from the global ``CACHE_DB_PATH`` would hand the second the
    first one's retained partition.
    """
    other_path = tmp_path / "other-cache.db"
    post_call = textwrap.dedent(f"""
        import sqlite3
        doctor = mod._load_sibling("_cctally_doctor")
        analytics = mod._load_sibling("_cctally_source_analytics")
        analytics.load_codex_project_metadata_health = (
            lambda *, cache_conn: cache_conn.execute(
                "SELECT value FROM memo_marker").fetchone()[0])
        doctor._CODEX_PROJECT_METADATA_MEMO.clear()

        def store(path, marker):
            import pathlib
            pathlib.Path(str(path)).parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(path))
            conn.execute(
                "CREATE TABLE IF NOT EXISTS cache_meta "
                "(key TEXT PRIMARY KEY, value TEXT)")
            conn.execute(
                "INSERT INTO cache_meta(key, value) VALUES "
                "('codex_physical_mutation_seq', '7') "
                "ON CONFLICT(key) DO UPDATE SET value='7'")
            conn.execute("CREATE TABLE memo_marker (value TEXT)")
            conn.execute("INSERT INTO memo_marker VALUES (?)", (marker,))
            conn.commit()
            return conn

        live = store(mod._cctally_core.CACHE_DB_PATH, "live")
        other = store({str(other_path)!r}, "other")
        try:
            d['__metadata_memo_paths'] = [
                doctor._load_codex_project_metadata_health_for_doctor(live),
                doctor._load_codex_project_metadata_health_for_doctor(other),
                doctor._load_codex_project_metadata_health_for_doctor(live),
            ]
        finally:
            live.close()
            other.close()
    """)
    state = _run_gather(tmp_path, post_call=post_call)
    assert state.pop("__metadata_memo_paths") == ["live", "other", "live"]


def test_gather_rollup_mismatch_quiescent(tmp_path):
    """Unequal counts, no pending flag, lock free → in_progress False (so the
    kernel WARNs on the genuine drift)."""
    (tmp_path / ".claude" / "projects").mkdir(parents=True)
    _seed_rollup_cache(tmp_path, rollup_rows=2, msg_sessions=4)
    st = _run_gather(tmp_path)
    assert st["conv_sessions_rollup_count"] == 2
    assert st["conv_messages_distinct_sessions"] == 4
    assert st["conv_rollup_sync_in_progress"] is False


def test_gather_rollup_in_progress_via_held_lock(tmp_path):
    """#218 I-C.4: the NON-BLOCKING cache.db.lock flock probe — a writer holding
    the transcript lock (no pending flag) → in_progress True via the flock branch, NOT the
    pending-flag branch. This is the mirror image of
    test_gather_rollup_mismatch_quiescent: the SAME seed (rollup != msgs, no
    flag) is in_progress False when the lock is FREE, so a held lock is the only
    thing that flips it True — isolating the LOCK_EX|LOCK_NB probe (the branch
    with the theoretical fd/lock-leak risk).

    The lock is held from THIS (parent) process; the gather runs in a subprocess,
    so its probe opens a fresh fd and the cross-process flock conflict is the
    signal. The gather never blocks (LOCK_NB)."""
    import fcntl
    (tmp_path / ".claude" / "projects").mkdir(parents=True)
    _seed_rollup_cache(tmp_path, rollup_rows=2, msg_sessions=4)  # no pending flag
    lock_path = (
        tmp_path / ".local" / "share" / "cctally" / "conversations.db.lock"
    )
    fh = open(lock_path, "w")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX)   # a writer mid-walk holds it
        st = _run_gather(tmp_path)
        assert st["conv_rollup_sync_in_progress"] is True
    finally:
        fcntl.flock(fh, fcntl.LOCK_UN)
        fh.close()


def test_doctor_presence_and_census_include_archive(tmp_path):
    """#970 spec 5.9: an archive-only native home holds real Codex history;
    doctor must report it present and count its compressed rollout, or it
    would call a populated install empty and hide unread archived history."""
    sys.path.insert(0, str(REPO / "tests"))
    from _codex_zstd_fixtures import zstd_bytes  # noqa: PLC0415
    archive = tmp_path / ".codex" / "archived_sessions"
    archive.mkdir(parents=True)
    name = "rollout-2026-07-20T10-00-00-0199aaaa-bbbb-7ccc-8ddd-eeeeffff0a01.jsonl"
    (archive / (name + ".zst")).write_bytes(zstd_bytes(b"{}\n"))
    st = _run_gather(tmp_path)
    assert st["codex_jsonl_present"] is True
    census = st["codex_compressed_census"]
    assert census["compressedOnly"] == 1 and census["neverIngested"] == 1


def test_gather_state_corrupt_config_captured(tmp_path):
    cdir = tmp_path / ".local" / "share" / "cctally"
    cdir.mkdir(parents=True)
    (cdir / "config.json").write_text("{not valid json")
    st = _run_gather(tmp_path)
    assert st["config_json_error"]
    assert "json" in st["config_json_error"].lower() or "expecting" in st["config_json_error"].lower()


def test_gather_reads_the_prices_in_use_only_where_updates_are_eligible(tmp_path):
    """#1185. Fails when `doctor` stops telling an installed user which prices
    are in use, or starts to in a checkout. Reading them creates no file."""
    installed = "import _cctally_core as k; k._has_git_checkout_marker = lambda: False"
    env = {"CCTALLY_DISABLE_PRICING_UPDATES": ""}
    found = _run_gather(tmp_path, pre_call=installed, env_extra=env)["pricing_facts"]
    assert found["source"] == "built-in" and found["lastFetch"] is None
    assert set(found["revision"]) == {"claudeCodex", "antigravity"}
    assert _run_gather(tmp_path, env_extra=env)["pricing_facts"] is None
    assert not list(tmp_path.rglob("pricing-*"))


def test_gather_state_does_not_create_config_json(tmp_path):
    """Spec invariant: doctor MUST NOT write to config.json. Pre-codex bug
    was that load_config() auto-creates on first run."""
    cfg_path = tmp_path / ".local" / "share" / "cctally" / "config.json"
    assert not cfg_path.exists()
    _run_gather(tmp_path)
    assert not cfg_path.exists(), "doctor must not mutate config.json"


def test_setup_compute_symlink_state_dangling_symlink(tmp_path):
    """Dangling symlink → "wrong" (not "missing", not "ok"). The
    loose check derives reachability via `resolve(strict=True)` rather
    than path equality, so a target that vanished after install must
    not be misreported as a healthy slot."""
    dst_dir = tmp_path / "local-bin"
    dst_dir.mkdir()
    driver = textwrap.dedent(f"""
        import sys, json, pathlib, os
        sys.path.insert(0, {str(REPO / 'bin')!r})
        import importlib.machinery, importlib.util
        loader = importlib.machinery.SourceFileLoader("cctally", {str(CCTALLY)!r})
        spec = importlib.util.spec_from_loader("cctally", loader)
        mod = importlib.util.module_from_spec(spec)
        sys.modules["cctally"] = mod
        loader.exec_module(mod)
        repo_root = mod._setup_resolve_repo_root()
        dst_dir = pathlib.Path({str(dst_dir)!r})
        first = mod.SETUP_SYMLINK_NAMES[0]
        (dst_dir / first).symlink_to(pathlib.Path({str(tmp_path)!r}) / "does-not-exist")
        state = dict(mod._setup_compute_symlink_state(repo_root, dst_dir))
        print(json.dumps({{"first": first, "state": state[first]}}))
    """)
    env = os.environ.copy()
    env["HOME"] = str(tmp_path / "home")
    env["TZ"] = "Etc/UTC"
    (tmp_path / "home").mkdir()
    res = subprocess.run([sys.executable, "-c", driver],
                         env=env, capture_output=True, text=True, check=True)
    payload = json.loads(res.stdout)
    assert payload["state"] == "wrong"


def _seed_rollup_refusal(home: pathlib.Path, raw: str):
    """Seed a raw conversation_sessions_pricing_write_refused value in the
    conversations store the gather reads (#705)."""
    _seed_rollup_cache(home, rollup_rows=1, msg_sessions=1)
    sys.path.insert(0, str(REPO / "bin"))
    import _cctally_db as db  # noqa: PLC0415
    cdir = home / ".local" / "share" / "cctally"
    conn = sqlite3.connect(str(cdir / "conversations.db"))
    try:
        db._set_cache_meta(
            conn, "conversation_sessions_pricing_write_refused", raw)
        conn.commit()
    finally:
        conn.close()


def test_gather_reads_the_conversation_rollup_pricing_refusal(tmp_path):
    """#705: a refusal record in the conversations cache_meta reaches
    DoctorState so the pricing check can report it."""
    (tmp_path / ".claude" / "projects").mkdir(parents=True)
    _seed_rollup_refusal(tmp_path, json.dumps({
        "process_snapshot_date": "2026-08-25",
        "store_snapshot_date": "2026-09-02",
        "first_refused_at_utc": "2026-09-03T08:00:00Z",
    }))
    st = _run_gather(tmp_path)
    record = st["conversation_rollup_pricing_refusal"]
    assert record["process_snapshot_date"] == "2026-08-25"
    assert record["store_snapshot_date"] == "2026-09-02"


# --- #944 spec 5.9: accounts.claude_cost_attribution gather -----------------

def _seed_claude_cost_cache(home: pathlib.Path):
    """A cache.db with decisions covering every population boundary of the
    doctor's 7-day count, and migration 050 stalled mid-export."""
    sys.path.insert(0, str(REPO / "bin"))
    import _cctally_db as db  # noqa: PLC0415
    cdir = home / ".local" / "share" / "cctally"
    cdir.mkdir(parents=True, exist_ok=True)
    # doctor_gather_state gates every cache probe on this lock existing.
    (cdir / "cache.db.maintenance.lock").touch()
    conn = sqlite3.connect(str(cdir / "cache.db"))
    try:
        _seed_claude_cost_rows(conn)
    finally:
        conn.close()


def _seed_claude_cost_rows(conn):
    """`_seed_claude_cost_cache`'s schema and rows, on ``conn``."""
    sys.path.insert(0, str(REPO / "bin"))
    import _cctally_db as db  # noqa: PLC0415
    if True:
        db._apply_cache_schema(conn)
        conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations "
                     "(name TEXT PRIMARY KEY, applied_at_utc TEXT)")
        a = "a" * 32
        decisions = [
            # key, form, msg, req, loc, off, account, basis, reason, at
            ("k-1", "k1", "m1", "r1", None, None, a, "timeline_agreement",
             None, "2026-05-12T10:00:00Z"),
            ("k-2", "k1", "m2", "r2", None, None, a, "fallback",
             "switch_window", "2026-05-12T11:00:00Z"),
            ("k-3", "k1", "m3", "r3", None, None, None, "fallback",
             "pre_timeline", "2026-05-13T01:00:00Z"),
            # A keyed decision the retained row does not link to.
            ("k-4", "k1", "m4", "r4", None, None, a, "fallback",
             "open_tail", "2026-05-12T12:00:00Z"),
            # Outside the window.
            ("k-5", "k1", "m5", "r5", None, None, a, "fallback",
             "open_tail", "2026-04-01T00:00:00Z"),
            # A replaced physical record: two decisions at one location and
            # offset, one linked.
            ("p-a", "p1", None, None, "L" * 32, 0, a, "fallback",
             "open_tail", "2026-05-12T13:00:00Z"),
            ("p-b", "p1", None, None, "L" * 32, 0, a, "timeline_agreement",
             None, "2026-05-12T14:00:00Z"),
            ("k-8", "k1", "m8", "r8", None, None, a, "preserved_history",
             None, "2026-05-12T15:00:00Z"),
            # Decided in the second the window ends (#944 F10).
            ("k-10", "k1", "m10", "r10", None, None, a, "timeline_agreement",
             None, "2026-05-13T14:22:31Z"),
            # One second before the window starts.
            ("k-11", "k1", "m11", "r11", None, None, a, "fallback",
             "open_tail", "2026-05-06T14:22:30Z"),
        ]
        conn.executemany(
            "INSERT INTO claude_cost_decisions (decision_key, form, msg_id,"
            " req_id, loc, byte_offset, account_key, basis, reason, rule,"
            " decided_at_utc, journal_segment, journal_offset)"
            " VALUES (?,?,?,?,?,?,?,?,?,1,?,'observations-2026-05.jsonl',0)",
            decisions)
        rows = [("m1", "r1", "k-1"), ("m2", "r2", "k-2"), ("m3", "r3", "k-3"),
                ("m4", "r4", "k-other"), ("m5", "r5", "k-5"),
                (None, None, "p-a"), ("m8", "r8", "k-8"), ("m9", "r9", None),
                ("m10", "r10", "k-10"), ("m11", "r11", "k-11")]
        conn.executemany(
            "INSERT INTO session_entries (source_path, line_offset,"
            " timestamp_utc, model, msg_id, req_id, input_tokens,"
            " output_tokens, cache_create_tokens, cache_read_tokens,"
            " account_key, attribution_decision_key)"
            " VALUES ('s.jsonl', ?, '2026-05-12T00:00:00Z', 'claude-opus-4-8',"
            " ?, ?, 1, 1, 0, 0, ?, ?)",
            [(i * 100, m, r, a, link) for i, (m, r, link) in enumerate(rows)])
        conn.execute(
            "INSERT OR REPLACE INTO cache_meta (key, value) VALUES (?, ?)",
            ("claude_cost_preservation", json.dumps({
                "afterId": 2, "saved": 2, "total": 5,
                "lastError": "journal append failed",
                "lastErrorAt": "2026-05-13T10:00:00Z",
                "lastChunkAt": "2026-05-13T09:00:00Z"})))
        conn.execute("DELETE FROM schema_migrations WHERE name="
                     "'050_preserve_claude_cost_attribution'")
        conn.commit()


@pytest.mark.parametrize("old_hour", [
    # The write's own day, earlier hours: on the upgrade day the whole #944
    # export lands on the day every new decision lands on.
    "2026-05-13T{h:02d}:30:00Z"])
def test_cost_attribution_rereads_only_the_hour_a_write_changed(
        tmp_path, monkeypatch, old_hour):
    """Detects a doctor gather under active ingest re-reading the whole
    trailing week, or the whole UTC day, whenever one decision is appended
    (#862 I8k: on profiled full ticks the attribution population was the
    largest doctor leg; at full size the week holds the #944 export's
    550,054 decisions, decided over 37 hours on the M1 store, so a day
    bucket re-read them on every 30 s run for the rest of the upgrade day):
    the work after a write to one hour must not grow with another hour's
    decisions. The result still equals a fresh gather, also after the clock
    crosses an hour boundary at either end of the window."""
    import types
    sys.path.insert(0, str(REPO / "tests"))
    from conftest import load_script, redirect_paths  # noqa: PLC0415
    import datetime as dt  # noqa: PLC0415
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    import _cctally_core as core  # noqa: PLC0415
    import _cctally_doctor as doctor  # noqa: PLC0415
    import _cctally_store_access as access  # noqa: PLC0415
    core.APP_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(core.APP_DIR, 0o700)
    pathlib.Path(core.CACHE_LOCK_MAINTENANCE_PATH).touch()
    monkeypatch.setattr(doctor, "_CLAUDE_COST_ATTRIBUTION_MEMO", {},
                        raising=False)
    steps = [0]

    def connect(*args, **kwargs):
        handle = sqlite3.connect(*args, **kwargs)

        def tick():
            steps[0] += 1
            return 0
        handle.set_progress_handler(tick, 100)
        return handle
    proxy = types.SimpleNamespace(**{
        name: getattr(sqlite3, name) for name in dir(sqlite3)
        if not name.startswith("__")})
    proxy.connect = connect
    monkeypatch.setattr(access, "sqlite3", proxy)
    now = dt.datetime(2026, 5, 13, 14, 22, 31, tzinfo=dt.timezone.utc)
    work = {}
    for old_rows in (10, 2_000):
        doctor._CLAUDE_COST_ATTRIBUTION_MEMO.clear()
        if core.CACHE_DB_PATH.exists():
            for leg in ("", "-wal", "-shm"):
                pathlib.Path(f"{core.CACHE_DB_PATH}{leg}").unlink(
                    missing_ok=True)
        conn = sqlite3.connect(str(core.CACHE_DB_PATH))
        _seed_claude_cost_rows(conn)
        conn.executemany(
            "INSERT INTO claude_cost_decisions (decision_key, form, msg_id,"
            " req_id, account_key, basis, rule, decided_at_utc,"
            " journal_segment, journal_offset) VALUES (?, 'k1', ?, ?, NULL,"
            " ?, 1, ?, 'o.jsonl', 0)",
            [(f"old-{i}", f"om{i}", f"or{i}",
              "preserved_history" if i % 2 else "timeline_agreement",
              old_hour.format(h=i % 14)) for i in range(old_rows)])
        conn.executemany(
            "INSERT INTO session_entries (source_path, line_offset,"
            " timestamp_utc, model, msg_id, req_id, input_tokens,"
            " output_tokens, cache_create_tokens, cache_read_tokens,"
            " attribution_decision_key) VALUES ('o.jsonl', ?,"
            " '2026-05-09T00:00:00Z', 'claude-opus-4-8', ?, ?, 1, 1, 0, 0, ?)",
            [(i, f"om{i}", f"or{i}", f"old-{i}") for i in range(old_rows)])
        conn.commit()
        doctor._gather_claude_cost_attribution(now)
        conn.execute(
            "INSERT INTO claude_cost_decisions (decision_key, form, msg_id,"
            " req_id, account_key, basis, reason, rule, decided_at_utc,"
            " journal_segment, journal_offset) VALUES ('k-new', 'k1', 'mn',"
            " 'rn', NULL, 'fallback', 'open_tail', 1, '2026-05-13T14:00:00Z',"
            " 'o.jsonl', 0)")
        conn.execute(
            "INSERT INTO session_entries (source_path, line_offset,"
            " timestamp_utc, model, msg_id, req_id, input_tokens,"
            " output_tokens, cache_create_tokens, cache_read_tokens,"
            " attribution_decision_key) VALUES ('n.jsonl', 0,"
            " '2026-05-13T00:00:00Z', 'claude-opus-4-8', 'mn', 'rn', 1, 1,"
            " 0, 0, 'k-new')")
        conn.commit()
        steps[0] = 0
        reused = doctor._gather_claude_cost_attribution(now)
        work[old_rows] = steps[0]
        assert reused == doctor._gather_claude_cost_attribution(
            now, force_cold=True), old_rows
        assert reused["fallbackRows"] == 4 and reused["totalRows"] >= 6
        # Across an hour boundary at the window's end (14:22 -> 15:12) and,
        # a week on, its start (the old hours leave the window one by one).
        for later in (dt.timedelta(minutes=50),
                      dt.timedelta(days=3, hours=23, minutes=50),
                      dt.timedelta(days=7, hours=8)):
            moved = doctor._gather_claude_cost_attribution(now + later)
            assert moved == doctor._gather_claude_cost_attribution(
                now + later, force_cold=True), (old_rows, later)
        conn.close()
    # 1,990 more decisions in unchanged hours: a whole-week or whole-day
    # re-read costs thousands of progress callbacks (each one per 100 VM
    # steps) more.
    assert work[2_000] - work[10] < 100, work


def test_distinct_message_sessions_seek_per_session_with_the_exact_count(tmp_path):
    """Detects doctor's rollup check scanning every conversation message to
    count sessions (#862 I8h: 65 ms of every 30 s dashboard doctor run on a
    full-size conversations.db for 3,235 sessions), and, the accuracy half,
    a count that differs from COUNT(DISTINCT session_id): NULLs, many
    messages per session, adjacent ids and a store without the session
    index (which keeps the plain count)."""
    sys.path.insert(0, str(REPO / "bin"))
    import _cctally_db as db  # noqa: PLC0415
    import _cctally_doctor as doctor  # noqa: PLC0415
    conn = sqlite3.connect(str(tmp_path / "conversations.db"))
    db._apply_conversations_schema(conn)
    ids = ["a", "a0", "b", "sess-1", "sess-10", "sess-2"]
    rows = [(sid, f"u-{sid}-{n}", f"{sid}.jsonl", n)
            for sid in ids for n in range(400)]
    rows += [(None, f"u-null-{n}", "null.jsonl", n) for n in range(50)]
    conn.executemany(
        "INSERT INTO conversation_messages(session_id, uuid, source_path, "
        "byte_offset, timestamp_utc, entry_type, text, blocks_json, "
        "is_sidechain) VALUES (?,?,?,?,'2026-06-01T00:00:00Z','human','hi',"
        "'[]',0)", rows)
    conn.commit()
    plain = conn.execute(
        "SELECT COUNT(DISTINCT session_id) FROM conversation_messages "
        "WHERE session_id IS NOT NULL").fetchone()[0]
    steps = [0]

    def tick():
        steps[0] += 1
        return 0

    conn.set_progress_handler(tick, 10)
    assert doctor._conversation_distinct_message_sessions(conn) == plain == 6
    conn.set_progress_handler(None, 0)
    assert steps[0] * 10 < len(rows), steps[0]
    for name in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' "
            "AND tbl_name='conversation_messages' AND sql IS NOT NULL"
            ).fetchall():
        conn.execute(f'DROP INDEX "{name[0]}"')
    assert doctor._conversation_distinct_message_sessions(conn) == 6
    conn.close()


# --- #1216 §5.1 / §5.2: the entry census memos ------------------------------


@pytest.fixture
def census_store(tmp_path, monkeypatch):
    """Owner-opened stores in a private data dir and an in-process doctor,
    with both census memos isolated."""
    sys.path.insert(0, str(REPO / "tests"))
    from conftest import load_script, redirect_paths  # noqa: PLC0415
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    core = sys.modules["_cctally_core"]
    cache = sys.modules["_cctally_cache"]
    app = pathlib.Path(core.APP_DIR)
    app.mkdir(parents=True, exist_ok=True)
    os.chmod(app, 0o700)
    with core.establish_authority("process"):
        core.open_db().close()
        cache.open_cache_db().close()
    import _cctally_doctor as doctor  # noqa: PLC0415
    import _cctally_db as db  # noqa: PLC0415
    import _cctally_store_access as access  # noqa: PLC0415
    monkeypatch.setattr(doctor, "_CLAUDE_ENTRY_CENSUS_MEMO", {})
    monkeypatch.setattr(doctor, "_CODEX_ENTRY_CENSUS_MEMO", {})
    path = pathlib.Path(core.CACHE_DB_PATH)
    conn = sqlite3.connect(str(path))
    # The incarnation, the generation and the sequence are minted by the
    # writers (every `sync_cache`), which a fresh owner open has not run.
    db._ensure_store_incarnation_id(conn, "cache.db")
    cache._ensure_claude_accounting_generation(conn)
    conn.execute(*_BUMP)
    conn.commit()
    conn.close()
    reads = {"claude": 0, "codex": 0}
    real = {"claude": doctor._read_claude_entry_census,
            "codex": doctor._read_codex_entry_census}

    def counted(provider):
        def read(conn):
            reads[provider] += 1
            return real[provider](conn)
        return read

    monkeypatch.setattr(doctor, "_read_claude_entry_census",
                        counted("claude"))
    monkeypatch.setattr(doctor, "_read_codex_entry_census", counted("codex"))

    def census(provider, *, force_cold=False):
        fn = {"claude": doctor._claude_entry_census,
              "codex": doctor._codex_entry_census}[provider]
        with core.establish_authority("process"), \
                access.QueryService.session(
                    "cache", policy="diagnostic") as session:
            served = fn(session, force_cold=force_cold)
            fresh = real[provider](session.conn)
        assert served == fresh, (provider, served, fresh)
        return served

    def write(*statements):
        conn = sqlite3.connect(str(path), timeout=5)
        try:
            for sql, params in statements:
                conn.execute(sql, params)
            conn.commit()
        finally:
            conn.close()

    return {"census": census, "reads": reads, "write": write, "path": path,
            "db": db, "cache": cache, "core": core}


_CLAUDE_ROW = ("INSERT INTO session_entries(source_path, line_offset, "
               "timestamp_utc, model) VALUES (?, ?, ?, 'claude-test')")
_BUMP = ("INSERT INTO cache_meta(key, value) "
         "VALUES ('session_entries_mutation_seq', '1') ON CONFLICT(key) "
         "DO UPDATE SET value = CAST(cache_meta.value AS INTEGER) + 1", ())


def _claude_insert(n):
    return [(_CLAUDE_ROW, (f"/c/{n}.jsonl", n, f"2026-05-1{n % 10}T00:00:00Z")),
            _BUMP]


def _replace_file(store):
    path = store["path"]
    src = sqlite3.connect(str(path))
    replacement = path.with_name(path.name + ".replacement")
    dst = sqlite3.connect(str(replacement))
    src.backup(dst)
    src.close()
    dst.close()
    os.replace(replacement, path)


def _unused(store, provider):
    before = store["reads"][provider]
    store["census"](provider)
    store["census"](provider)
    return store["reads"][provider] - before


def test_the_claude_entry_census_is_served_only_for_an_equal_input(
        census_store):
    """#1216 §5.1: the gather re-scanned `session_entries` (COUNT, MAX) on
    every refresh, 0.64 CPU-s per window at full size. Detects a served
    census that differs from a fresh read after any input changes (an
    insert or upsert, a delete, a schema change, an incarnation rotation, a
    replaced file), a forced-cold gather that stores, and a memo used on a
    store that is behind, has a pending migration or carries no accounting
    generation."""
    store = census_store
    census, reads, write = store["census"], store["reads"], store["write"]
    census("claude")
    census("claude")
    assert reads["claude"] == 1, "an unchanged store re-read its census"
    for change in (
            _claude_insert(1),
            [("DELETE FROM session_entries WHERE line_offset = 1", ()),
             ("UPDATE cache_meta SET value = 'rotated' WHERE key = ?",
              (store["cache"].CLAUDE_ACCOUNTING_GENERATION_KEY,))],
            [("DROP INDEX idx_entries_source", ()),
             ("CREATE INDEX idx_entries_source "
              "ON session_entries(source_path)", ())],
            [("UPDATE cache_meta SET value = 'incarnation-1216' "
              "WHERE key = 'cache_incarnation_id'", ())]):
        before = reads["claude"]
        write(*change)
        census("claude")
        census("claude")
        assert reads["claude"] == before + 1, change
    before = reads["claude"]
    _replace_file(store)
    census("claude")
    assert reads["claude"] == before + 1, "a replaced file was served"
    before = reads["claude"]
    census("claude", force_cold=True)
    census("claude")
    assert reads["claude"] == before + 1, "a forced-cold read stored"
    # Unusable stores: every census reads and none is stored.
    head = len(store["db"]._CACHE_MIGRATIONS)
    last = store["db"]._CACHE_MIGRATIONS[-1].name
    write(("DELETE FROM schema_migrations WHERE name = ?", (last,)))
    assert _unused(store, "claude") == 2, "a pending migration was served"
    write(("INSERT INTO schema_migrations(name, applied_at_utc) "
           "VALUES (?, '2026-12-20T00:00:00Z')", (last,)))
    write((f"PRAGMA user_version = {head - 1}", ()))
    assert _unused(store, "claude") == 2, "a behind store was served"
    write((f"PRAGMA user_version = {head}", ()))
    write(("DELETE FROM cache_meta WHERE key = ?",
           (store["cache"].CLAUDE_ACCOUNTING_GENERATION_KEY,)))
    assert _unused(store, "claude") == 2, "an absent generation was served"


def test_the_codex_entry_census_is_served_only_for_an_equal_input(
        census_store):
    """#1216 §5.2: the gather re-scanned `codex_session_entries` on every
    refresh (0.30 CPU-s per window). Detects a served census that differs
    from a fresh read after a ledger-tracked insert, after a write made
    while a ledger trigger was dropped and then restored (the sequence does
    not move; the schema cookie does), and a memo used during a bulk
    clear."""
    store = census_store
    census, reads, write = store["census"], store["reads"], store["write"]
    row = ("INSERT INTO codex_session_entries(source_path, line_offset, "
           "timestamp_utc, session_id, model, total_tokens, "
           "source_root_key, conversation_key) VALUES "
           "(?, ?, ?, 'native', 'gpt-test', 1, 'root-a', NULL)")
    census("codex")
    census("codex")
    assert reads["codex"] == 1, "an unchanged store re-read its census"
    before = reads["codex"]
    write((row, ("/x/a.jsonl", 1, "2026-05-12T00:00:00Z")))
    census("codex")
    census("codex")
    assert reads["codex"] == before + 1
    before = reads["codex"]
    write(("DROP TRIGGER trg_codex_accounting_ins", ()),
          (row, ("/x/a.jsonl", 2, "2026-05-13T00:00:00Z")))
    conn = sqlite3.connect(str(store["path"]))
    store["db"]._apply_codex_accounting_change_ledger(conn)
    conn.commit()
    conn.close()
    census("codex")
    census("codex")
    assert reads["codex"] == before + 1, "a write around a trigger was served"
    write(("INSERT INTO cache_meta(key, value) "
           "VALUES ('codex_accounting_bulk_clear', '1')", ()))
    assert _unused(store, "codex") == 2, "a bulk clear was served"


# --- #1216 §5.3: credited weeks, one streamed pass per chunk -----------------


def _credit_store(tmp_path, *, legacy=False):
    """The three tables the credited-week leg reads, with their stats.db
    column types. ``legacy`` drops `week_reset_events.new_week_end_at`'s
    NOT NULL, which only a pre-constraint table lacks."""
    conn = sqlite3.connect(str(tmp_path / f"credit-{legacy}.db"),
                           isolation_level=None)
    conn.execute(
        "CREATE TABLE week_reset_events (id INTEGER PRIMARY KEY,"
        " new_week_end_at TEXT" + ("" if legacy else " NOT NULL") + ","
        " effective_reset_at_utc TEXT NOT NULL)")
    conn.execute(
        "CREATE TABLE weekly_usage_snapshots (id INTEGER PRIMARY KEY"
        " AUTOINCREMENT, captured_at_utc TEXT NOT NULL, week_start_date TEXT"
        " NOT NULL, week_end_at TEXT, weekly_percent REAL NOT NULL,"
        " weekly_observation_held INTEGER NOT NULL DEFAULT 0)")
    conn.execute(
        "CREATE INDEX idx_weekly_usage_week ON weekly_usage_snapshots"
        "(week_start_date, captured_at_utc DESC, id DESC)")
    conn.execute(
        "CREATE TABLE percent_milestones (week_start_date TEXT NOT NULL,"
        " reset_event_id INTEGER NOT NULL DEFAULT 0)")
    return conn


@pytest.fixture
def credit_store(tmp_path):
    """`_credit_store` connections, closed at teardown."""
    opened = []

    def make(*, legacy=False):
        opened.append(_credit_store(tmp_path, legacy=legacy))
        return opened[-1]

    yield make
    for conn in opened:
        conn.close()


def _credit_rows(conn):
    return conn.execute(
        "SELECT id, new_week_end_at, effective_reset_at_utc"
        " FROM week_reset_events ORDER BY id").fetchall()


def _credited(conn, **kwargs):
    import _cctally_doctor as doctor  # noqa: PLC0415
    out = []
    conn.execute("BEGIN")
    try:
        doctor._collect_credited_weeks(conn, _credit_rows(conn), out, **kwargs)
    finally:
        conn.execute("ROLLBACK")
    return out


class _CreditConn:
    """A connection that records its statements; ``on_streamed`` runs in
    place of the streamed credited-week statement."""

    def __init__(self, conn, on_streamed=None):
        self.conn = conn
        self.on_streamed = on_streamed
        self.statements = []

    @property
    def in_transaction(self):
        return self.conn.in_transaction

    def execute(self, sql, params=()):
        self.statements.append(" ".join(sql.split()))
        if "week_end_at IN (" in sql and self.on_streamed:
            return self.on_streamed(self.conn, sql, params)
        return self.conn.execute(sql, params)


_PER_EVENT = "WHERE week_end_at = ?"


@pytest.fixture
def credit_doctor(tmp_path, monkeypatch):
    sys.path.insert(0, str(REPO / "tests"))
    from conftest import load_script, redirect_paths  # noqa: PLC0415
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    import _cctally_doctor as doctor  # noqa: PLC0415
    return doctor


def test_a_null_week_end_matches_nothing_in_either_form(
        credit_store, credit_doctor):
    """#1216 §5.3: a NULL `end_at`, which only a legacy-shaped
    `week_reset_events` can hold, matched nothing before and matches
    nothing now, beside a snapshot whose own `week_end_at` is NULL."""
    conn = credit_store(legacy=True)
    conn.executemany("INSERT INTO week_reset_events(new_week_end_at,"
                     " effective_reset_at_utc) VALUES (?, 'x')",
                     [(None,), ("w1",)])
    conn.executemany("INSERT INTO weekly_usage_snapshots(captured_at_utc,"
                     " week_start_date, week_end_at, weekly_percent)"
                     " VALUES (?, ?, ?, ?)",
                     [("2026-01-01", "null-week", None, 9.0),
                      ("2026-01-01", "w1-start", "w1", 3.0)])
    assert _credited(conn) == _credited(conn, streamed=False) == [{
        "week_start_date": "w1-start", "latest_weekly_percent": 3.0,
        "post_credit_milestone_count": 0, "event_id": 2}]


def _undecodable_loser(credit_store):
    conn = credit_store()
    conn.execute("INSERT INTO week_reset_events(new_week_end_at,"
                 " effective_reset_at_utc) VALUES ('w1', 'x')")
    conn.execute("INSERT INTO weekly_usage_snapshots(captured_at_utc,"
                 " week_start_date, week_end_at, weekly_percent) VALUES"
                 " ('2026-01-01', CAST(x'c328ff' AS TEXT), 'w1', 1.0)")
    conn.execute("INSERT INTO weekly_usage_snapshots(captured_at_utc,"
                 " week_start_date, week_end_at, weekly_percent) VALUES"
                 " ('2026-01-02', 'winner', 'w1', 1.5)")
    return conn


def test_an_undecodable_losing_snapshot_falls_back_in_the_live_transaction(
        credit_store, credit_doctor):
    """#1216 §5.3 (review F4): the streamed statement decodes every unheld
    snapshot of a week, the replaced one only the winner. An undecodable
    losing `week_start_date` must not lose the winner's genuine warning
    (percent >= 1.0, no post-credit milestone): the failure falls back to
    the per-event statement on the same snapshot."""
    conn = _undecodable_loser(credit_store)
    recorded = _CreditConn(conn)
    got = _credited(recorded)
    assert got == _credited(conn, streamed=False) == [{
        "week_start_date": "winner", "latest_weekly_percent": 1.5,
        "post_credit_milestone_count": 0, "event_id": 1}]
    assert [s for s in recorded.statements if _PER_EVENT in s], (
        "non-vacuity: the losing row never failed the streamed statement")


def test_a_streamed_credit_failure_falls_back_only_while_the_transaction_lives(
        credit_store, credit_doctor):
    """#1216 §5.3 (review N5, R3): an interrupted streamed read leaves the
    read transaction live and falls back on the same snapshot; a failure
    after SQLite ended the transaction (an I/O error) runs no replacement
    statement and takes the existing failure path."""
    conn = _undecodable_loser(credit_store)
    conn.execute("UPDATE weekly_usage_snapshots SET week_start_date = 'ok'"
                 " WHERE id = 1")

    def interrupted(c, sql, params):
        c.set_progress_handler(lambda: 1, 1)
        try:
            return c.execute(sql, params)
        finally:
            c.set_progress_handler(None, 0)

    recorded = _CreditConn(conn, interrupted)
    assert _credited(recorded) == _credited(conn, streamed=False)
    assert [s for s in recorded.statements if _PER_EVENT in s]

    def ended(c, sql, params):
        c.execute("ROLLBACK")
        assert not c.in_transaction
        raise sqlite3.OperationalError("disk I/O error")

    recorded = _CreditConn(conn, ended)
    out = []
    conn.execute("BEGIN")
    with pytest.raises(sqlite3.OperationalError, match="disk I/O"):
        credit_doctor._collect_credited_weeks(
            recorded, _credit_rows(conn), out)
    assert not conn.in_transaction
    assert out == []
    assert not [s for s in recorded.statements if _PER_EVENT in s], (
        "a replacement statement ran after the transaction ended")


# --- #1216 §6 row 1: the differential doctor gather -------------------------

def _differential_rollout(home, day, tail, *, archived=False):
    """A compressed rollout's name and bytes; the census never decodes."""
    from _codex_zstd_fixtures import estate_name  # noqa: PLC0415
    name = estate_name(day, tail, zst=True)
    folder = (home / "archived_sessions" if archived
              else home / "sessions" / "2026" / "07" / f"{day:02d}")
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_bytes(b"compressed bytes the census never reads")
    return folder / name


@pytest.fixture
def differential_store(tmp_path, monkeypatch):
    """Owner-opened stores with every input the replaced code read
    populated: Claude and Codex entries (an unpriced model in the 30-day
    window and one before it), a Codex thread, credited weeks in stats.db,
    and compressed rollouts, plain and archived, one of them ingested."""
    import datetime as dt  # noqa: PLC0415
    sys.path.insert(0, str(REPO / "tests"))
    from conftest import load_script, redirect_paths  # noqa: PLC0415
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    codex_home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    for day, tail in ((20, 1), (20, 2), (21, 3)):
        _differential_rollout(codex_home, day, tail)
    _differential_rollout(codex_home, 22, 4, archived=True)
    core = sys.modules["_cctally_core"]
    cache = sys.modules["_cctally_cache"]
    app = pathlib.Path(core.APP_DIR)
    app.mkdir(parents=True, exist_ok=True)
    os.chmod(app, 0o700)
    with core.establish_authority("process"):
        cache.open_cache_db().close()
        stats = core.open_db()
        try:
            stats.executemany(
                "INSERT INTO week_reset_events (detected_at_utc,"
                " old_week_end_at, new_week_end_at, effective_reset_at_utc)"
                " VALUES (?, ?, ?, ?)",
                [("2026-05-01T00:00:00Z", f"old-{w}",
                  f"2026-05-0{2 + w}T00:00:00Z", "2026-05-01T00:00:00Z")
                 for w in range(3)])
            stats.executemany(
                "INSERT INTO weekly_usage_snapshots (captured_at_utc,"
                " week_start_date, week_end_date, week_end_at,"
                " weekly_percent, payload_json)"
                " VALUES (?, ?, '2026-05-08', ?, ?, '{}')",
                [(f"2026-05-0{1 + n}T00:00:00Z", f"ws-{w}",
                  f"2026-05-0{2 + w}T00:00:00Z", float(w + n))
                 for w in range(3) for n in range(3)])
            stats.commit()
        finally:
            stats.close()
    import _cctally_db as db  # noqa: PLC0415
    import _cctally_doctor as doctor  # noqa: PLC0415
    import _cctally_pricing_check as pricing  # noqa: PLC0415
    import _cctally_store_access as access  # noqa: PLC0415
    import _lib_codex_rollout_container as rc  # noqa: PLC0415
    import _lib_doctor as lib  # noqa: PLC0415
    path = pathlib.Path(core.CACHE_DB_PATH)
    conn = sqlite3.connect(str(path))
    db._ensure_store_incarnation_id(conn, "cache.db")
    cache._ensure_claude_accounting_generation(conn)
    conn.executemany(
        "INSERT INTO session_entries(source_path, line_offset, timestamp_utc,"
        " model, input_tokens) VALUES (?, ?, ?, ?, 7)",
        [("/c/a.jsonl", 1, "2026-05-12T00:00:00Z", "claude-sonnet-4-5"),
         ("/c/a.jsonl", 2, "2026-05-13T00:00:00Z", "claude-unpriced-1216"),
         ("/c/b.jsonl", 1, "2026-03-01T00:00:00Z", "claude-ancient-1216")])
    conn.execute(*_BUMP)
    conn.execute(
        "INSERT INTO codex_conversation_threads(conversation_key,"
        " source_root_key, native_thread_id, root_thread_id, source_path)"
        " VALUES ('key-d', 'root-a', 'native-d', 'native-d',"
        " '/codex/d.jsonl')")
    conn.executemany(
        "INSERT INTO codex_session_entries(source_path, line_offset,"
        " timestamp_utc, session_id, model, total_tokens, source_root_key,"
        " conversation_key) VALUES (?, ?, ?, 'native', ?, 5, 'root-a', ?)",
        [("/codex/d.jsonl", 1, "2026-05-11T00:00:00Z", "gpt-5", "key-d"),
         ("/codex/d.jsonl", 2, "2026-05-12T00:00:00Z", "gpt-unpriced-1216",
          None)])
    conn.commit()
    conn.close()
    now = dt.datetime(2026, 5, 13, 14, 22, 31, tzinfo=dt.timezone.utc)
    # The wall clock both arms read.
    monkeypatch.setattr(doctor, "_now_utc", lambda: now)
    monkeypatch.setattr(
        doctor, "now_utc_iso",
        lambda now_utc=None: core.now_utc_iso(now_utc or now))

    def gather(**kwargs):
        with core.establish_authority("process"):
            return doctor.doctor_gather_state(now_utc=now, **kwargs)

    def write(*statements):
        conn = sqlite3.connect(str(path), timeout=5)
        try:
            for sql, params in statements:
                conn.execute(sql, params)
            conn.commit()
        finally:
            conn.close()

    return {"gather": gather, "write": write, "path": path, "db": db,
            "cache": cache, "core": core, "doctor": doctor,
            "pricing": pricing, "access": access, "rc": rc, "lib": lib,
            "codex_home": codex_home, "ns": ns}


def test_credited_weeks_are_cut_at_the_gathers_instant(
        differential_store, monkeypatch):
    """#1216 review finding 7 (failure: a gather at an instant before a
    weekly reset took effect counted that reset's week as credited, because
    the credited-week cutoff read the wall clock instead of the gather's
    ``now_utc``; `data.post_credit_milestones` then judged a week the
    gather's own instant had not reached)."""
    import datetime as dt  # noqa: PLC0415
    store = differential_store
    core, doctor = store["core"], store["doctor"]
    # The real wall clock (after every effective reset in the store).
    monkeypatch.setattr(doctor, "now_utc_iso", core.now_utc_iso)
    early = dt.datetime(2026, 4, 30, tzinfo=dt.timezone.utc)
    with core.establish_authority("process"):
        before = doctor.doctor_gather_state(now_utc=early)
    assert before.credited_weeks == []
    assert store["gather"]().credited_weeks, (
        "non-vacuity: the store's resets are credited at the later instant")
