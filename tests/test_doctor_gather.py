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


def test_gather_sets_reachable_and_pinned(tmp_path):
    """Issue #119: doctor_gather_state precomputes two availability
    booleans for the kernel — `cctally_reachable_on_path`
    (`shutil.which("cctally") is not None`) and `symlinks_path_pinned`
    (true iff cctally runs ONLY through a legacy ~/.local/bin link).

    The gather harness scrubs PATH to an empty dir below, so `cctally`
    is not reachable on $PATH and no legacy link exists → reachable is
    False and pinned is False. Both fields must be present with the
    right types regardless."""
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude" / "projects").mkdir()
    empty_path_dir = tmp_path / "empty-bin"
    empty_path_dir.mkdir()
    st = _run_gather(tmp_path, env_extra={"PATH": str(empty_path_dir)})
    assert "cctally_reachable_on_path" in st
    assert "symlinks_path_pinned" in st
    assert isinstance(st["symlinks_path_pinned"], bool)
    # Empty scrubbed PATH + no legacy link → both False.
    assert st["cctally_reachable_on_path"] is False
    assert st["symlinks_path_pinned"] is False
    # install_is_brew flows from _setup_is_brew_install(repo_root); the test
    # runs the worktree binary (not a keg), so it is present and False.
    assert "install_is_brew" in st
    assert st["install_is_brew"] is False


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


def _seed_codex_project_metadata_cache(home: pathlib.Path):
    """Seed a retained all-history partition through the real cache schema."""
    import sqlite3
    sys.path.insert(0, str(REPO / "bin"))
    import _cctally_db as db  # noqa: PLC0415
    cdir = home / ".local" / "share" / "cctally"
    cdir.mkdir(parents=True, exist_ok=True)
    (cdir / "cache.db.maintenance.lock").touch()
    conn = sqlite3.connect(str(cdir / "cache.db"))
    try:
        db._apply_cache_schema(conn)
        conn.execute(
            "INSERT INTO codex_session_entries(source_path, line_offset, timestamp_utc, session_id, model, "
            "total_tokens, source_root_key, conversation_key) VALUES "
            "('/codex/a.jsonl', 1, '2026-05-12T00:00:00Z', 'native-a', 'gpt-test', 1, 'root-a', 'key-a')"
        )
        conn.execute(
            "INSERT INTO codex_conversation_threads(conversation_key, source_root_key, native_thread_id, "
            "root_thread_id, source_path) VALUES ('key-a', 'root-a', 'native-a', 'root-a', '/codex/a.jsonl')"
        )
        conn.execute(
            "INSERT INTO codex_session_entries(source_path, line_offset, timestamp_utc, session_id, model, "
            "total_tokens, source_root_key, conversation_key) VALUES "
            "('/codex/b.jsonl', 1, '2026-05-12T00:01:00Z', 'native-b', 'gpt-test', 1, 'root-a', NULL)"
        )
        conn.execute(
            "INSERT INTO cache_meta(key, value) VALUES "
            "('codex_physical_mutation_seq', '0') "
            "ON CONFLICT(key) DO UPDATE SET value='0'"
        )
        conn.commit()
    finally:
        conn.close()


def test_gather_codex_project_metadata_is_all_history_and_identity_safe(tmp_path):
    _seed_codex_project_metadata_cache(tmp_path)
    pre_call = textwrap.dedent("""
        analytics = mod._load_sibling("_cctally_source_analytics")
        real_metadata_health = analytics.load_codex_project_metadata_health
        real_partition = analytics.load_codex_project_metadata_path_partition
        metadata_health_calls = []
        def counted_metadata_health(*args, **kwargs):
            metadata_health_calls.append("cold")
            return real_metadata_health(*args, **kwargs)
        def counted_partition(*args, paths=None, **kwargs):
            metadata_health_calls.append(
                "all" if paths is None else sorted(paths))
            return real_partition(*args, paths=paths, **kwargs)
        analytics.load_codex_project_metadata_health = counted_metadata_health
        analytics.load_codex_project_metadata_path_partition = (
            counted_partition)
    """)
    # Each gather's cumulative loader calls are MEASURED after it returns:
    # the first reads every path, the second is served warm, the third
    # re-reads only the path the Codex ledger names after a row lands there
    # (#862 I8k), and the forced-cold fourth runs the one-read loader although
    # nothing moved.
    post_call = textwrap.dedent("""
        import sqlite3
        call_counts = [list(metadata_health_calls)]
        second = mod.doctor_gather_state(
            now_utc=dt.datetime.fromisoformat('2026-05-13T14:22:32+00:00'))
        call_counts.append(list(metadata_health_calls))
        cache = sqlite3.connect(str(mod._cctally_core.CACHE_DB_PATH))
        try:
            cache.execute(
                "INSERT INTO codex_session_entries(source_path, line_offset, "
                "timestamp_utc, session_id, model, total_tokens, "
                "source_root_key, conversation_key) VALUES "
                "('/codex/c.jsonl', 1, '2026-05-12T00:02:00Z', "
                "'native-c', 'gpt-test', 1, 'root-a', NULL)"
            )
            cache.execute(
                "INSERT INTO cache_meta(key, value) VALUES "
                "('codex_physical_mutation_seq', '1') "
                "ON CONFLICT(key) DO UPDATE SET "
                "value=CAST(value AS INTEGER) + 1"
            )
            cache.commit()
        finally:
            cache.close()
        third = mod.doctor_gather_state(
            now_utc=dt.datetime.fromisoformat('2026-05-13T14:22:33+00:00'))
        call_counts.append(list(metadata_health_calls))
        fourth = mod.doctor_gather_state(
            now_utc=dt.datetime.fromisoformat('2026-05-13T14:22:34+00:00'),
            force_cold_inputs=True)
        call_counts.append(list(metadata_health_calls))
        d['__metadata_memo_probe'] = {
            'call_counts': call_counts,
            'second_total': second.codex_project_metadata_health['total_rows'],
            'third_total': third.codex_project_metadata_health['total_rows'],
            'fourth_total': fourth.codex_project_metadata_health['total_rows'],
        }
    """)
    state = _run_gather(
        tmp_path, pre_call=pre_call, post_call=post_call)
    assert state["codex_project_metadata_health"] == {
        "total_rows": 2,
        "qualified_rows": 1,
        "missing_conversation_key_rows": 1,
        "missing_thread_join_rows": 0,
        # #845 §4.3: the third reason, carried out of the gather so the check
        # can sum it. Zero here, because this store holds no undecodable value.
        "undecodable_metadata_rows": 0,
    }
    assert state["codex_project_metadata_error"] is None
    assert state.pop("__metadata_memo_probe") == {
        "call_counts": [
            ["all"], ["all"], ["all", [["root-a", "/codex/c.jsonl"]]],
            ["all", [["root-a", "/codex/c.jsonl"]], "cold"]],
        "second_total": 2,
        "third_total": 3,
        "fourth_total": 3,
    }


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


@pytest.mark.parametrize("reader", ["doctor", "page-cost"])
def test_path_log_readers_refuse_a_prune_that_split_the_memo_sequence(
        tmp_path, monkeypatch, reader):
    """Detects (#862 F4): a batched prune of the Codex path log (``max_rows``
    stops mid-sequence) that removed some rows of the oldest retained
    mutation sequence, read as complete because that sequence still equals
    the reader's memo + 1: the removed path is never re-read, so the doctor's
    reused metadata partition or a retained browse page cost goes stale. A
    memo inside the retained tail, which no prune reaches, still reads
    exactly. The ledger is sparse (sequences without rows), so the
    page-cost reader's row cap cannot stand in for the check. Since #1187 a
    bounded prune deletes whole sequences, but a store an earlier binary
    pruned can still hold the split sequence, so the readers keep refusing
    it; the split is built here directly."""
    import inspect
    sys.path.insert(0, str(REPO / "tests"))
    from conftest import load_script, redirect_paths  # noqa: PLC0415
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    import _cctally_cache as cache  # noqa: PLC0415
    import _cctally_db as db  # noqa: PLC0415
    import _cctally_doctor as doctor  # noqa: PLC0415
    import _lib_codex_conversation_query as query  # noqa: PLC0415
    conn = sqlite3.connect(str(tmp_path / "cache.db"), isolation_level=None)
    db._apply_cache_schema(conn)
    retain = inspect.signature(
        cache._prune_codex_accounting_change_log).parameters[
            "retain_sequences"].default
    memo = 7
    head = memo + 1 + retain
    conn.executemany(
        "INSERT INTO codex_accounting_change_log(mutation_seq, change_kind,"
        " source_root_key, source_path) VALUES (?, 'path', 'root-a', ?)",
        [(memo + 1, "/codex/a.jsonl"), (memo + 1, "/codex/b.jsonl"),
         (head, "/codex/c.jsonl")])
    conn.execute(
        "INSERT INTO cache_meta(key, value) VALUES"
        " ('codex_accounting_mutation_seq', ?) ON CONFLICT(key)"
        " DO UPDATE SET value = excluded.value", (str(head),))
    # The split an earlier binary's ``max_rows`` prune left behind.
    conn.execute("DELETE FROM codex_accounting_change_log"
                 " WHERE source_path = '/codex/a.jsonl'")
    assert conn.execute(
        "SELECT mutation_seq, source_path FROM codex_accounting_change_log"
        " ORDER BY seq LIMIT 1").fetchone() == (memo + 1, "/codex/b.jsonl"), (
        "non-vacuity: the prune split the memo's next sequence")

    def dirty(since):
        if reader == "doctor":
            return doctor._codex_metadata_dirty_paths(conn, since, head)
        return query._page_cost_dirty_paths(conn, "main", since, head)

    try:
        assert dirty(memo) is None
        assert dirty(head - 1) == {("root-a", "/codex/c.jsonl")}
        if reader == "page-cost":
            # Its span is what keeps it inside the tail no prune reaches.
            assert query._PAGE_COST_MAX_SEQUENCE_SPAN <= retain
    finally:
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


def test_gather_codex_project_metadata_query_failure_is_explicit(tmp_path):
    """A pre-#312 cache shape is a Doctor FAIL input, never healthy zero."""
    import sqlite3

    cache_dir = tmp_path / ".local" / "share" / "cctally"
    cache_dir.mkdir(parents=True)
    (cache_dir / "cache.db.maintenance.lock").touch()
    conn = sqlite3.connect(str(cache_dir / "cache.db"))
    try:
        conn.execute("CREATE TABLE codex_session_entries (timestamp_utc TEXT NOT NULL)")
        conn.commit()
    finally:
        conn.close()

    state = _run_gather(tmp_path)
    assert state["codex_project_metadata_health"] is None
    assert state["codex_project_metadata_error"] == "OperationalError"


def test_gather_rollup_consistent(tmp_path):
    """Equal rollup + distinct-message session counts, no pending flag → the
    three rollup fields populate, equal, and not in progress."""
    (tmp_path / ".claude" / "projects").mkdir(parents=True)
    _seed_rollup_cache(tmp_path, rollup_rows=3, msg_sessions=3)
    st = _run_gather(tmp_path)
    assert st["conv_sessions_rollup_count"] == 3
    assert st["conv_messages_distinct_sessions"] == 3
    assert st["conv_rollup_sync_in_progress"] is False


def test_gather_rollup_mismatch_quiescent(tmp_path):
    """Unequal counts, no pending flag, lock free → in_progress False (so the
    kernel WARNs on the genuine drift)."""
    (tmp_path / ".claude" / "projects").mkdir(parents=True)
    _seed_rollup_cache(tmp_path, rollup_rows=2, msg_sessions=4)
    st = _run_gather(tmp_path)
    assert st["conv_sessions_rollup_count"] == 2
    assert st["conv_messages_distinct_sessions"] == 4
    assert st["conv_rollup_sync_in_progress"] is False


def test_gather_rollup_in_progress_via_pending_flag(tmp_path):
    """A pending reingest/backfill flag → in_progress True even with a count
    mismatch (the kernel then stays OK)."""
    (tmp_path / ".claude" / "projects").mkdir(parents=True)
    _seed_rollup_cache(tmp_path, rollup_rows=2, msg_sessions=4,
                       pending_flag="conversation_sessions_backfill_pending")
    st = _run_gather(tmp_path)
    assert st["conv_rollup_sync_in_progress"] is True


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


def test_gather_rollup_probe_does_not_wait_on_exclusive_db_lock(tmp_path):
    """#320: dashboard doctor precompute must not inherit SQLite's 5s timeout."""
    (tmp_path / ".claude" / "projects").mkdir(parents=True)
    _seed_rollup_cache(tmp_path, rollup_rows=2, msg_sessions=4)
    db_path = (
        tmp_path / ".local" / "share" / "cctally" / "conversations.db"
    )
    holder = sqlite3.connect(db_path)
    try:
        holder.execute("PRAGMA locking_mode=EXCLUSIVE")
        holder.execute("BEGIN EXCLUSIVE")
        holder.execute(
            "INSERT OR REPLACE INTO cache_meta(key,value) "
            "VALUES ('exclusive_probe','held')"
        )
        started = time.monotonic()
        state = _run_gather(tmp_path)
        elapsed = time.monotonic() - started
        # This timer includes a fresh interpreter, the CLI import, and the full
        # doctor gather. Keep the ceiling below SQLite's inherited 5s default so
        # the lock regression still fails without treating unrelated startup
        # contention as transcript-probe latency.
        assert elapsed < 4.9, f"doctor transcript probe blocked for {elapsed:.2f}s"
        assert state["conv_sessions_rollup_count"] is None
        assert state["conv_messages_distinct_sessions"] is None
    finally:
        holder.rollback()
        holder.close()


def test_gather_rollup_none_when_cache_absent(tmp_path):
    """No conversations.db → both counts None, in_progress False."""
    (tmp_path / ".claude" / "projects").mkdir(parents=True)
    st = _run_gather(tmp_path)
    assert st["conv_sessions_rollup_count"] is None
    assert st["conv_messages_distinct_sessions"] is None
    assert st["conv_rollup_sync_in_progress"] is False


def test_gather_state_fresh_home_returns_state(tmp_path):
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude" / "projects").mkdir()
    st = _run_gather(tmp_path)
    assert st["cctally_version"]
    assert st["dashboard_bind_stored"] in ("loopback", "127.0.0.1")
    assert st["runtime_bind"] is None
    assert st["claude_jsonl_present"] is False
    assert st["codex_jsonl_present"] is False


def test_gather_state_codex_present_default_root(tmp_path):
    # JSONL under the default ~/.codex/sessions root → present, no $CODEX_HOME.
    sess = tmp_path / ".codex" / "sessions" / "a"
    sess.mkdir(parents=True)
    (sess / "sess-1.jsonl").write_text("{}\n")
    st = _run_gather(tmp_path)
    assert st["codex_jsonl_present"] is True


def test_gather_state_codex_present_via_codex_home_multiroot(tmp_path):
    # Issue #109: with a multi-root $CODEX_HOME, the probe is true when ANY
    # root carries session JSONL — here only the SECOND (non-default) root does.
    empty_root = tmp_path / "root-a"
    (empty_root / "sessions").mkdir(parents=True)
    data_root = tmp_path / "root-b"
    sess = data_root / "sessions" / "p"
    sess.mkdir(parents=True)
    (sess / "sess-2.jsonl").write_text("{}\n")
    # tmp_path/.codex (the default fallback) intentionally absent — proving the
    # probe followed $CODEX_HOME rather than the hardcoded home dir.
    st = _run_gather(tmp_path, env_extra={"CODEX_HOME": f"{empty_root},{data_root}"})
    assert st["codex_jsonl_present"] is True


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


def test_gather_state_codex_absent_under_custom_codex_home(tmp_path):
    # $CODEX_HOME points at a root with NO session JSONL → absent (the bug:
    # the old probe glob'd ~/.codex/sessions and could miss/misreport this).
    custom = tmp_path / "custom-codex"
    (custom / "sessions").mkdir(parents=True)
    st = _run_gather(tmp_path, env_extra={"CODEX_HOME": str(custom)})
    assert st["codex_jsonl_present"] is False


def test_gather_state_with_runtime_bind(tmp_path):
    # A stored `dashboard.bind = lan` reaches the LAN-exposure WARN only
    # through this raw config read (the doctor golden that pinned it was cut
    # in the test regime reset; the check's branches are in test_lib_doctor).
    cdir = tmp_path / ".local" / "share" / "cctally"
    cdir.mkdir(parents=True)
    (cdir / "config.json").write_text('{"dashboard": {"bind": "lan"}}')
    st = _run_gather(tmp_path, runtime_bind="0.0.0.0")
    assert st["runtime_bind"] == "0.0.0.0"
    assert st["dashboard_bind_stored"] == "lan"


def test_gather_state_detects_claude_jsonl(tmp_path):
    proj = tmp_path / ".claude" / "projects" / "p1"
    proj.mkdir(parents=True)
    (proj / "session-abc.jsonl").write_text("{}\n")
    st = _run_gather(tmp_path)
    assert st["claude_jsonl_present"] is True


def test_gather_state_corrupt_config_captured(tmp_path):
    cdir = tmp_path / ".local" / "share" / "cctally"
    cdir.mkdir(parents=True)
    (cdir / "config.json").write_text("{not valid json")
    st = _run_gather(tmp_path)
    assert st["config_json_error"]
    assert "json" in st["config_json_error"].lower() or "expecting" in st["config_json_error"].lower()


def test_gather_state_does_not_create_config_json(tmp_path):
    """Spec invariant: doctor MUST NOT write to config.json. Pre-codex bug
    was that load_config() auto-creates on first run."""
    cfg_path = tmp_path / ".local" / "share" / "cctally" / "config.json"
    assert not cfg_path.exists()
    _run_gather(tmp_path)
    assert not cfg_path.exists(), "doctor must not mutate config.json"


def test_gather_state_honors_cctally_as_of_env(tmp_path):
    """When now_utc is not passed, the gather routes through _now_utc()
    and must honor the CCTALLY_AS_OF env hook (same precedent as
    `cctally project`, `cctally weekly`, share-render). Bypassing the
    env path would leave the diagnostic non-deterministic for fixture
    tests."""
    st = _run_gather(
        tmp_path,
        now_iso=None,  # exercise the env-fallback branch
        env_extra={"CCTALLY_AS_OF": "2026-05-13T12:34:56Z"},
    )
    assert st["now_utc"] == "2026-05-13T12:34:56+00:00"


def test_setup_compute_symlink_state_helper(tmp_path):
    """Direct unit test of the extracted _setup_compute_symlink_state
    helper (shared by _setup_status and doctor_gather_state). Covers
    the three state buckets: ok / wrong / missing."""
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
        dst_dir = pathlib.Path({str(tmp_path)!r})
        # State 1: missing — empty dst_dir, all entries report "missing".
        missing = mod._setup_compute_symlink_state(repo_root, dst_dir)
        # State 2: ok — create one valid symlink to the first SETUP name.
        first = mod.SETUP_SYMLINK_NAMES[0]
        src = mod._setup_resolve_symlink_source(repo_root, first)
        (dst_dir / first).symlink_to(src)
        # State 3: wrong — create a regular file with the second name.
        second = mod.SETUP_SYMLINK_NAMES[1] if len(mod.SETUP_SYMLINK_NAMES) > 1 else None
        if second is not None:
            (dst_dir / second).write_text("not a symlink")
        present = mod._setup_compute_symlink_state(repo_root, dst_dir)
        out = {{
            "names": list(mod.SETUP_SYMLINK_NAMES),
            "missing": missing,
            "present": present,
        }}
        print(json.dumps(out))
    """)
    env = os.environ.copy()
    env["HOME"] = str(tmp_path / "home")
    env["TZ"] = "Etc/UTC"
    # Scrub PATH (issue #114): _setup_compute_symlink_state now falls back
    # to shutil.which(name) for an empty slot. The driver runs via
    # sys.executable (absolute), so it needs nothing on PATH — but an
    # inherited real PATH would let which() find the host's installed
    # `cctally`, flipping the "missing"-only assertions to "ok". Point
    # PATH at an empty dir so every empty slot stays deterministically
    # "missing".
    empty_path_dir = tmp_path / "empty-bin"
    empty_path_dir.mkdir()
    env["PATH"] = str(empty_path_dir)
    (tmp_path / "home").mkdir()
    res = subprocess.run([sys.executable, "-c", driver],
                         env=env, capture_output=True, text=True, check=True)
    payload = json.loads(res.stdout)
    names = payload["names"]
    # Missing-only run: every entry's state is "missing".
    for name, state in payload["missing"]:
        assert state == "missing", (name, state)
    # Present run: first → ok; second (if any) → wrong; rest missing.
    state_by_name = dict(payload["present"])
    assert state_by_name[names[0]] == "ok"
    if len(names) > 1:
        assert state_by_name[names[1]] == "wrong"
    for name in names[2:]:
        assert state_by_name[name] == "missing"


def test_setup_compute_symlink_state_cross_install(tmp_path):
    """Regression: a symlink that points at a DIFFERENT valid cctally
    install (e.g., user has npm-installed cctally + the source clone
    they're running doctor from) must still report "ok". The strict
    source-equality check produced 0/13 false negatives on every fresh
    `cctally dashboard` launched from the dev tree, even though the
    `~/.local/bin/cctally-*` symlinks were perfectly healthy."""
    other_install = tmp_path / "other-cctally" / "bin"
    other_install.mkdir(parents=True)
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
        other_bin = pathlib.Path({str(other_install)!r})
        # Seed the foreign install with an executable file per SETUP name
        # and symlink each name in dst_dir to it. None of the symlinks
        # point at `repo_root/bin/<name>` — the strict pre-fix check
        # would classify all of them "wrong".
        for name in mod.SETUP_SYMLINK_NAMES:
            target = other_bin / name
            target.write_text("#!/bin/sh\\nexit 0\\n")
            target.chmod(0o755)
            (dst_dir / name).symlink_to(target)
        state = mod._setup_compute_symlink_state(repo_root, dst_dir)
        print(json.dumps(state))
    """)
    env = os.environ.copy()
    env["HOME"] = str(tmp_path / "home")
    env["TZ"] = "Etc/UTC"
    (tmp_path / "home").mkdir()
    res = subprocess.run([sys.executable, "-c", driver],
                         env=env, capture_output=True, text=True, check=True)
    state_by_name = dict(json.loads(res.stdout))
    for name, st in state_by_name.items():
        assert st == "ok", (name, st)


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


def test_gather_marks_an_unreadable_refusal_record_rather_than_dropping_it(
        tmp_path):
    """A record that exists but cannot be parsed is still evidence the guard
    fired, so the gather must not degrade it to None the way the sibling Codex
    prune-refusal read does.

    Mutation: swallowing the parse error and leaving the field None.
    """
    (tmp_path / ".claude" / "projects").mkdir(parents=True)
    _seed_rollup_refusal(tmp_path, "{not json")
    st = _run_gather(tmp_path)
    assert st["conversation_rollup_pricing_refusal"] == {"__malformed__": True}


def test_gather_reads_the_conversation_rollup_pricing_fingerprint(tmp_path):
    """#705: the STORED fingerprint reaches DoctorState too, not just the
    refusal record. It is what lets `pricing.conversation_rollup_writer`
    separate an ordinary stale-process refusal from a stored value no version
    can parse — the state whose only exit is clearing that one cache_meta row.

    Mutation: gathering only the refusal record.
    """
    (tmp_path / ".claude" / "projects").mkdir(parents=True)
    _seed_rollup_cache(tmp_path, rollup_rows=1, msg_sessions=1)
    sys.path.insert(0, str(REPO / "bin"))
    import _cctally_db as db  # noqa: PLC0415
    conn = sqlite3.connect(
        str(tmp_path / ".local" / "share" / "cctally" / "conversations.db"))
    try:
        db._set_cache_meta(conn, "conversation_sessions_pricing_fp", "v2/2026-09-02")
        conn.commit()
    finally:
        conn.close()
    st = _run_gather(tmp_path)
    assert st["conversation_rollup_pricing_fp"] == "v2/2026-09-02"


def _seed_cache_db_rollup_meta(home: pathlib.Path, **rows: str):
    """Write raw cache_meta rows into the cache.db the gather probes (#705).

    The maintenance lock has to exist because `doctor_gather_state` gates every
    cache.db probe on it, exactly as `_seed_codex_project_metadata_cache` does.
    """
    sys.path.insert(0, str(REPO / "bin"))
    import _cctally_db as db  # noqa: PLC0415
    cdir = home / ".local" / "share" / "cctally"
    cdir.mkdir(parents=True, exist_ok=True)
    (cdir / "cache.db.maintenance.lock").touch()
    conn = sqlite3.connect(str(cdir / "cache.db"))
    try:
        db._apply_cache_schema(conn)
        for key, value in rows.items():
            db._set_cache_meta(conn, key, value)
        conn.commit()
    finally:
        conn.close()


def test_gather_reads_the_cache_db_rollup_pricing_refusal(tmp_path):
    """#705: the ordered-write guard runs on the cache.db connection too, so a
    refusal latched by a process that never opens conversations.db —
    `hook-tick`, `statusline`, `daily`, `report` — lives only in cache.db.
    Reading conversations.db alone reported OK for every one of them.

    Mutation: gathering the two #705 keys from conversations.db only.
    """
    (tmp_path / ".claude" / "projects").mkdir(parents=True)
    _seed_cache_db_rollup_meta(
        tmp_path,
        conversation_sessions_pricing_write_refused=json.dumps({
            "process_snapshot_date": "2026-08-25",
            "store_snapshot_date": "2026-09-30",
            "first_refused_at_utc": "2026-09-03T08:00:00Z",
        }),
        conversation_sessions_pricing_fp="2026-09-30",
    )
    st = _run_gather(tmp_path)
    assert st["cache_rollup_pricing_refusal"]["process_snapshot_date"] == \
        "2026-08-25"
    assert st["cache_rollup_pricing_fp"] == "2026-09-30"


def test_gather_marks_an_unreadable_cache_db_refusal_record(tmp_path):
    """A record that exists but cannot be parsed is evidence the guard fired,
    in cache.db exactly as in conversations.db.

    Mutation: swallowing the parse error on the cache.db leg only.
    """
    (tmp_path / ".claude" / "projects").mkdir(parents=True)
    _seed_cache_db_rollup_meta(
        tmp_path, conversation_sessions_pricing_write_refused="{not json")
    st = _run_gather(tmp_path)
    assert st["cache_rollup_pricing_refusal"] == {"__malformed__": True}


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


def test_gather_counts_the_linked_claude_cost_population(tmp_path):
    """Detects: the doctor counting decisions no retained row links to (a
    replaced physical record twice, an orphan), out-of-window or preserved
    decisions as evidence, or misreading a stalled export. Seeds decided_at
    in the production format (seconds, ``Z``) with ``now`` inside a second
    (#944 F10): a decision of the window's last second was dropped when the
    bounds were compared in microsecond format."""
    (tmp_path / ".claude" / "projects").mkdir(parents=True)
    _seed_claude_cost_cache(tmp_path)
    st = _run_gather(tmp_path, now_iso="2026-05-13T14:22:31.500000+00:00")
    d = st["accounts_state"]["claude_cost_attribution"]
    assert set(d) == {
        "windowStart", "windowEnd", "population", "totalRows",
        "fallbackRows", "fallbackRealAccountRows",
        "fallbackUnattributedRows", "byReason", "firstFallbackAt",
        "lastFallbackAt", "preservedRows", "unlinkedRows", "preservation",
        "decisionConflicts", "alignedRows", "lastDeferral"}
    assert (d["windowStart"], d["windowEnd"]) == (
        "2026-05-06T14:22:31.500000Z", "2026-05-13T14:22:31.500000Z")
    assert d["population"] == "deduplicatedClaudeCostRows"
    assert (d["totalRows"], d["fallbackRows"], d["fallbackRealAccountRows"],
            d["fallbackUnattributedRows"], d["preservedRows"],
            d["unlinkedRows"]) == (5, 3, 2, 1, 1, 1)
    assert d["byReason"] == {"open_tail": 1, "pre_timeline": 1,
                             "switch_window": 1}
    assert (d["firstFallbackAt"], d["lastFallbackAt"]) == (
        "2026-05-12T11:00:00Z", "2026-05-13T01:00:00Z")
    assert d["preservation"] == {
        "state": "stalled", "saved": 2, "total": 5,
        "lastError": "journal append failed",
        "lastErrorAt": "2026-05-13T10:00:00Z"}
    assert (d["decisionConflicts"], d["alignedRows"], d["lastDeferral"]) == (
        0, 0, None)


def test_gather_claude_cost_attribution_is_present_without_a_cache(tmp_path):
    """Detects: the check disappearing (or the gather failing) on a fresh
    install with no cache.db."""
    (tmp_path / ".claude" / "projects").mkdir(parents=True)
    d = _run_gather(tmp_path)["accounts_state"]["claude_cost_attribution"]
    assert (d["totalRows"], d["fallbackRows"]) == (0, 0)
    assert d["population"] == "deduplicatedClaudeCostRows"


def test_preserved_decisions_cost_the_population_query_no_link_probe(
        tmp_path, monkeypatch):
    """#944 F4: for a week after an upgrade every existing row is a
    preserved_history decision in the doctor's window (~700K measured), and
    the population query probed each one's link before discarding it in
    Python: ~2.8 s of SQL on every doctor run. Detects: a preserved decision
    costing the gather as much SQLite work as an evidence decision does
    (measured in VM steps through the progress handler, in-process)."""
    import types
    sys.path.insert(0, str(REPO / "tests"))
    from conftest import load_script, redirect_paths  # noqa: PLC0415
    import datetime as dt  # noqa: PLC0415
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    import _cctally_core as core  # noqa: PLC0415
    import _cctally_db as db  # noqa: PLC0415
    import _cctally_doctor as doctor  # noqa: PLC0415
    import _cctally_store_access as access  # noqa: PLC0415
    core.APP_DIR.mkdir(parents=True, exist_ok=True)
    # #787 / #861 AD28: the gather reads through a diagnostic cache session,
    # which reads only an owner-established (0700) data dir with the cache
    # maintenance lock every owner open creates.
    os.chmod(core.APP_DIR, 0o700)
    pathlib.Path(core.CACHE_LOCK_MAINTENANCE_PATH).touch()
    conn = sqlite3.connect(str(core.CACHE_DB_PATH))
    db._apply_cache_schema(conn)
    conn.commit()
    steps = [0]

    def connect(*args, **kwargs):
        handle = sqlite3.connect(*args, **kwargs)
        handle.set_progress_handler(
            lambda: steps.__setitem__(0, steps[0] + 1) or 0, 10)
        return handle
    proxy = types.SimpleNamespace(**{
        name: getattr(sqlite3, name) for name in dir(sqlite3)
        if not name.startswith("__")})
    proxy.connect = connect
    # The session's connection is made by the store-access layer.
    monkeypatch.setattr(access, "sqlite3", proxy)
    now = dt.datetime(2026, 5, 13, 14, 22, 31, tzinfo=dt.timezone.utc)

    def gather_steps():
        # The cold queries: a revision memo (#862 I8k) would otherwise serve
        # the second and third gathers by re-reading only the changed day,
        # with the same query shape.
        steps[0] = 0
        doctor._gather_claude_cost_attribution(now, force_cold=True)
        return steps[0]

    def add(prefix, basis, count):
        conn.executemany(
            "INSERT INTO claude_cost_decisions (decision_key, form, msg_id,"
            " req_id, account_key, basis, rule, decided_at_utc,"
            " journal_segment, journal_offset)"
            " VALUES (?,'k1',?,?,?,?,1,'2026-05-12T10:00:00Z',"
            " 'observations-2026-05.jsonl',0)",
            [(f"{prefix}-{i}", f"{prefix}m{i}", f"{prefix}r{i}", "a" * 32,
              basis) for i in range(count)])
        conn.executemany(
            "INSERT INTO session_entries (source_path, line_offset,"
            " timestamp_utc, model, msg_id, req_id, input_tokens,"
            " output_tokens, cache_create_tokens, cache_read_tokens,"
            " account_key, attribution_decision_key)"
            " VALUES (?, 0, '2026-05-12T00:00:00Z', 'claude-opus-4-8',"
            " ?, ?, 1, 1, 0, 0, ?, ?)",
            [(f"/p/{prefix}{i}.jsonl", f"{prefix}m{i}", f"{prefix}r{i}",
              "a" * 32, f"{prefix}-{i}") for i in range(count)])
        conn.commit()

    count = 2000
    base = gather_steps()
    add("pres", "preserved_history", count)
    with_preserved = gather_steps()
    add("evid", "timeline_agreement", count)
    with_evidence = gather_steps()
    conn.close()
    d = doctor._gather_claude_cost_attribution(now)
    assert (d["preservedRows"], d["totalRows"]) == (count, count)
    preserved_cost = with_preserved - base
    evidence_cost = with_evidence - with_preserved
    assert preserved_cost < 0.6 * evidence_cost, (preserved_cost,
                                                  evidence_cost)


def test_cost_attribution_reuses_an_unchanged_population_and_tracks_every_input(
        tmp_path, monkeypatch):
    """Detects: (a) a doctor run re-scanning the trailing week's cost
    decisions after a cache.db write that changes no decision and no link
    (#862 I8k: every 120 s certificate cycle writes cache.db, so a memo keyed
    on the store's write identity refilled ~0.5 s on 4 of 6 idle runs at full
    size), and (b) a reused result that differs from a fresh gather after any
    certifying input changed: a decision inserted, re-based, re-dated,
    deleted or preserved; a row linked by insert, relinked, re-linked by the
    ingest upsert, unlinked or deleted; a write from another process; a
    revision trigger missing; the export's progress document or migration
    marker; the conflict, aligned or deferral document; an unlinked row; the
    store replaced; or the clock moving the window past a decision, or onto
    one decided after the memo was filled."""
    import types
    sys.path.insert(0, str(REPO / "tests"))
    from conftest import load_script, redirect_paths  # noqa: PLC0415
    import datetime as dt  # noqa: PLC0415
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    import _cctally_core as core  # noqa: PLC0415
    import _cctally_doctor as doctor  # noqa: PLC0415
    import _cctally_store_access as access  # noqa: PLC0415
    import _cctally_claude_attribution as G  # noqa: PLC0415
    import _cctally_db as dbm  # noqa: PLC0415
    core.APP_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(core.APP_DIR, 0o700)
    pathlib.Path(core.CACHE_LOCK_MAINTENANCE_PATH).touch()
    monkeypatch.setattr(doctor, "_CLAUDE_COST_ATTRIBUTION_MEMO", {},
                        raising=False)
    db_path = pathlib.Path(core.CACHE_DB_PATH)
    conn = sqlite3.connect(str(db_path))
    _seed_claude_cost_rows(conn)
    # Decided after the first gather's window ends: a later window holds it.
    conn.execute(
        "INSERT INTO claude_cost_decisions (decision_key, form, msg_id,"
        " req_id, account_key, basis, reason, rule, decided_at_utc,"
        " journal_segment, journal_offset) VALUES ('k-f', 'k1', 'mf', 'rf',"
        " NULL, 'fallback', 'late', 1, '2026-05-13T14:30:00Z', 'o.jsonl', 0)")
    conn.execute(
        "INSERT INTO session_entries (source_path, line_offset,"
        " timestamp_utc, model, msg_id, req_id, input_tokens, output_tokens,"
        " cache_create_tokens, cache_read_tokens, account_key,"
        " attribution_decision_key) VALUES ('s.jsonl', 9000,"
        " '2026-05-12T00:00:00Z', 'claude-opus-4-8', 'mf', 'rf', 1, 1, 0, 0,"
        " NULL, 'k-f')")
    conn.commit()
    statements = []

    def connect(*args, **kwargs):
        handle = sqlite3.connect(*args, **kwargs)
        handle.set_trace_callback(statements.append)
        return handle
    proxy = types.SimpleNamespace(**{
        name: getattr(sqlite3, name) for name in dir(sqlite3)
        if not name.startswith("__")})
    proxy.connect = connect
    monkeypatch.setattr(access, "sqlite3", proxy)
    now = [dt.datetime(2026, 5, 13, 14, 22, 31, tzinfo=dt.timezone.utc)]

    def gather(**kw):
        statements.clear()
        return doctor._gather_claude_cost_attribution(now[0], **kw)

    def decision_scans():
        return [sql for sql in statements
                if "FROM claude_cost_decisions" in sql]

    first = gather()
    assert decision_scans()
    again = gather()
    assert again == first and not decision_scans(), decision_scans()

    def meta(key, value):
        conn.execute("INSERT OR REPLACE INTO cache_meta (key, value)"
                     " VALUES (?, ?)", (key, json.dumps(value)))

    def other_process():
        subprocess.run([sys.executable, "-c", textwrap.dedent("""
            import sqlite3, sys
            c = sqlite3.connect(sys.argv[1])
            c.execute(
                "INSERT INTO claude_cost_decisions (decision_key, form,"
                " msg_id, req_id, account_key, basis, reason, rule,"
                " decided_at_utc, journal_segment, journal_offset) VALUES"
                " ('k-x', 'k1', 'mx', 'rx', NULL, 'fallback', 'xproc', 1,"
                " '2026-05-13T02:00:00Z', 'o.jsonl', 0)")
            c.execute(
                "INSERT INTO session_entries (source_path, line_offset,"
                " timestamp_utc, model, msg_id, req_id, input_tokens,"
                " output_tokens, cache_create_tokens, cache_read_tokens,"
                " attribution_decision_key) VALUES ('x.jsonl', 0,"
                " '2026-05-13T00:00:00Z', 'claude-opus-4-8', 'mx', 'rx',"
                " 1, 1, 0, 0, 'k-x')")
            c.commit()
            """), str(db_path)], check=True)

    def drop_trigger_then_relink():
        # A write no trigger saw: the apply helper is not run, so the
        # generation stays; only the missing object can tell the reader.
        conn.execute("DROP TRIGGER trg_claude_attr_rev_entry_upd")
        conn.execute("UPDATE session_entries SET attribution_decision_key ="
                     " 'k-x2' WHERE msg_id = 'mx'")

    def restore_triggers():
        # The shared helper finds an object missing and mints a new
        # generation, so revisions kept across the gap certify nothing.
        conn.commit()
        dbm._apply_claude_attribution_revisions(conn)
        conn.execute("UPDATE session_entries SET attribution_decision_key ="
                     " 'k-x' WHERE msg_id = 'mx'")

    def replace_store():
        nonlocal conn
        replacement = tmp_path / "replacement.db"
        conn.execute("VACUUM INTO ?", (str(replacement),))
        conn.close()  # the last connection: its WAL is checkpointed away
        other = sqlite3.connect(str(replacement))
        other.execute("DELETE FROM claude_cost_decisions"
                      " WHERE decision_key = 'k-n'")
        other.commit()
        other.close()
        os.replace(replacement, db_path)
        conn = sqlite3.connect(str(db_path))

    a = "a" * 32
    upsert = (
        "INSERT INTO session_entries (source_path, line_offset,"
        " timestamp_utc, model, msg_id, req_id, input_tokens, output_tokens,"
        " cache_create_tokens, cache_read_tokens, attribution_decision_key)"
        " VALUES ('u.jsonl', ?, '2026-05-12T00:00:00Z', 'claude-opus-4-8',"
        " ?, ?, 1, 1, 0, 0, ?) ON CONFLICT(msg_id, req_id)"
        " WHERE msg_id IS NOT NULL AND req_id IS NOT NULL DO UPDATE SET"
        " attribution_decision_key = excluded.attribution_decision_key")
    # (label, mutation, whether it may scan decisions). Every write that
    # changes no decision and no link must reuse the population.
    mutations = [
        ("decision inserted", lambda: (conn.execute(
            "INSERT INTO claude_cost_decisions (decision_key, form, msg_id,"
            " req_id, account_key, basis, rule, decided_at_utc,"
            " journal_segment, journal_offset) VALUES ('k-n', 'k1', 'm9',"
            " 'r9', ?, 'timeline_agreement', 1, '2026-05-12T16:00:00Z',"
            " 'o.jsonl', 0)", (a,)), conn.execute(
            "UPDATE session_entries SET attribution_decision_key = 'k-n'"
            " WHERE msg_id = 'm9'")), True),
        ("decision re-based", lambda: conn.execute(
            "UPDATE claude_cost_decisions SET basis = 'timeline_agreement'"
            " WHERE decision_key = 'k-2'"), True),
        ("decision re-dated", lambda: conn.execute(
            "UPDATE claude_cost_decisions SET decided_at_utc ="
            " '2026-01-01T00:00:00Z' WHERE decision_key = 'k-3'"), True),
        ("decision deleted", lambda: conn.execute(
            "DELETE FROM claude_cost_decisions WHERE decision_key = 'k-10'"),
         True),
        ("decision preserved", lambda: conn.execute(
            "UPDATE claude_cost_decisions SET basis = 'preserved_history'"
            " WHERE decision_key = 'k-1'"), True),
        ("row relinked", lambda: conn.execute(
            "UPDATE session_entries SET attribution_decision_key = 'k-o'"
            " WHERE msg_id = 'm2'"), True),
        ("row unlinked", lambda: conn.execute(
            "UPDATE session_entries SET attribution_decision_key = NULL"
            " WHERE msg_id = 'm3'"), True),
        ("row linked by insert", lambda: conn.execute(
            upsert, (0, None, None, "p-b")), True),
        ("row re-linked by the upsert", lambda: conn.execute(
            upsert, (1, "m4", "r4", "k-4")), True),
        ("linked row deleted", lambda: conn.execute(
            "DELETE FROM session_entries"
            " WHERE attribution_decision_key = 'p-a'"), True),
        ("another process", other_process, True),
        ("unlinked row inserted", lambda: conn.execute(
            "INSERT INTO session_entries (source_path, line_offset,"
            " timestamp_utc, model, msg_id, req_id, input_tokens,"
            " output_tokens, cache_create_tokens, cache_read_tokens)"
            " VALUES ('n.jsonl', 0, '2026-05-12T00:00:00Z',"
            " 'claude-opus-4-8', 'mz', 'rz', 1, 1, 0, 0)"), False),
        ("export progress", lambda: meta(G.PRESERVATION_KEY, {
            "afterId": 3, "saved": 3, "total": 5, "lastError": None,
            "lastErrorAt": None, "lastChunkAt": "2026-05-13T11:00:00Z"}),
         False),
        ("export marker", lambda: conn.execute(
            "INSERT INTO schema_migrations (name, applied_at_utc) VALUES"
            " ('050_preserve_claude_cost_attribution', 'x')"), False),
        ("conflicts", lambda: meta(G.CONFLICTS_KEY, {"count": 2}), False),
        ("aligned", lambda: meta(G.ALIGNED_KEY, {"count": 7}), False),
        ("deferral", lambda: meta(G.DEFERRAL_KEY, {"reason": "torn"}),
         False),
        ("a revision trigger missing", drop_trigger_then_relink, True),
        ("triggers restored", restore_triggers, True),
        ("store replaced", replace_store, True),
    ]
    previous = first
    for label, mutate, may_scan in mutations:
        mutate()
        conn.commit()
        reused = gather()
        scanned = decision_scans()
        cold = gather(force_cold=True)
        assert reused == cold, label
        assert cold != previous, f"vacuous mutation: {label}"
        assert may_scan or not scanned, (label, scanned)
        served = gather()
        assert served == cold, label
        # With a trigger missing nothing certifies reuse: cold every time.
        assert (label == "a revision trigger missing") == bool(
            decision_scans()), label
        previous = cold
    # A write that changes nothing the leg reads (the certificate cycle's
    # generation stamps, walk records and checkpoints): nothing re-read.
    meta("dashboard_codex_full_walk_complete", {"at": "x"})
    conn.execute("UPDATE session_entries SET model = 'claude-opus-4-9'"
                 " WHERE msg_id = 'm1'")
    conn.commit()
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    assert gather() == previous and not decision_scans(), decision_scans()
    # The clock alone: 14:22:31 + 8 min holds k-f (decided 14:30); + 7 days
    # moves the window past every seeded decision.
    for minutes in (8, 7 * 24 * 60):
        now[0] = dt.datetime(2026, 5, 13, 14, 22, 31,
                             tzinfo=dt.timezone.utc) + dt.timedelta(
                                 minutes=minutes)
        reused = gather()
        assert not decision_scans()
        cold = gather(force_cold=True)
        assert reused == cold, minutes
        assert cold != previous, f"vacuous window move: {minutes}"
        previous = cold
    conn.close()


@pytest.mark.parametrize("old_hour", [
    "2026-05-09T{h:02d}:00:00Z",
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


def test_streamed_credited_weeks_equal_the_per_event_lookup(
        credit_store, credit_doctor):
    """#1216 §5.3 (failure: a wrong credited-week percent, and so a wrong or
    lost doctor warning). The gather looked up each reset event's latest
    unheld snapshot with its own `ORDER BY ... LIMIT 1` scan of the snapshot
    table (0.66 CPU-s per window at full size). The streamed map must equal
    it over ties on `captured_at_utc` (the higher id wins), held rows, a
    week with no snapshot, repeated weeks and more than one chunk."""
    conn = credit_store()
    events, snaps = [], []
    for week in range(1203):
        end = f"2026-{1 + week % 12:02d}-{1 + week % 28:02d}T{week % 24:02d}" \
              f":{week % 60:02d}:00Z#{week}"
        events.append((end, "2026-01-01T00:00:00Z"))
        if week % 7 == 3:
            continue        # no snapshot for this week
        for n in range(3):
            snaps.append((f"2026-02-0{1 + n}T00:00:00Z", f"ws-{week}",
                          end, float(week + n), 0))
        snaps.append(("2026-02-03T00:00:00Z", f"tie-{week}", end, 99.0, 0))
        snaps.append(("2026-02-09T00:00:00Z", f"held-{week}", end, 5.0, 1))
    events.append((events[0][0], "2026-01-02T00:00:00Z"))
    conn.executemany("INSERT INTO week_reset_events(new_week_end_at,"
                     " effective_reset_at_utc) VALUES (?, ?)", events)
    conn.executemany("INSERT INTO weekly_usage_snapshots(captured_at_utc,"
                     " week_start_date, week_end_at, weekly_percent,"
                     " weekly_observation_held) VALUES (?, ?, ?, ?, ?)", snaps)
    conn.executemany("INSERT INTO percent_milestones VALUES (?, ?)",
                     [("tie-0", 1), ("tie-0", 1), ("tie-1", 2)])
    recorded = _CreditConn(conn)
    streamed = _credited(recorded)
    reference = _credited(conn, streamed=False)
    assert streamed == reference
    assert len(reference) > 1000 and reference[0] == {
        "week_start_date": "tie-0", "latest_weekly_percent": 99.0,
        "post_credit_milestone_count": 2, "event_id": 1}, reference[0]
    scans = [s for s in recorded.statements if "week_end_at IN (" in s]
    assert len(scans) == 3, "one streamed statement per chunk of 500"
    assert not [s for s in recorded.statements if _PER_EVENT in s]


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


_DOCTOR_MEMOS = ("_CLAUDE_COST_ATTRIBUTION_MEMO", "_QUOTA_OBSERVATION_MEMO",
                 "_CODEX_NULL_RESET_ANCHOR_MEMO",
                 "_CODEX_PROJECT_METADATA_MEMO",
                 "_CLAUDE_ENTRY_CENSUS_MEMO", "_CODEX_ENTRY_CENSUS_MEMO")


def _reference_gather(store, monkeypatch):
    """The replaced code's gather: every raw input forced cold, every doctor
    memo isolated, the per-event credited-week statement, the `GROUP BY`
    pricing statement, the full census selector filtered to compressed
    containers, and fresh unkept sessions."""
    doctor, cache, rc = store["doctor"], store["cache"], store["rc"]
    real_collect = doctor._collect_credited_weeks
    real_park = store["access"]._KeptConnection.park
    parks = []

    def collect(conn, rows, out, latest_by_end=None, *, streamed=True):
        return real_collect(conn, rows, out, streamed=False)

    def grouped(conn, index, windowed, grouped_sql, cutoff_iso):
        return conn.execute(grouped_sql, (cutoff_iso,)).fetchall()

    def census(cache_conn=None):
        return [item for item in cache.codex_census_containers(cache_conn)
                if item.kind == rc.ZSTD]

    def unkept(self, conn, state, file):
        parks.append(real_park)
        state.body = False
        return False

    with monkeypatch.context() as m:
        for name in _DOCTOR_MEMOS:
            m.setattr(doctor, name, {})
        m.setattr(doctor, "_collect_credited_weeks", collect)
        m.setattr(store["pricing"], "_windowed_observed_model_rows", grouped)
        m.setattr(cache, "codex_census_compressed_containers", census)
        m.setattr(store["access"]._KeptConnection, "park", unkept)
        state = store["gather"](force_cold_inputs=True)
    assert parks, "non-vacuity: the reference arm's units were not kept"
    return state


def _doctor_views(store, state):
    import dataclasses  # noqa: PLC0415
    lib = store["lib"]
    report = lib.run_checks(state)
    return {"inputs": dataclasses.asdict(state),
            "report": lib.serialize_json(report),
            "envelope": lib.envelope_block(report)}


def test_the_candidate_gather_equals_the_replaced_code(
        differential_store, monkeypatch):
    """#1216 §6 row 1. Detects any memo, rewritten statement or kept
    connection that changes a doctor value (an entry census, a credited
    week, a pricing finding, the compressed-rollout census, the Codex
    metadata health), and a doctor that got cheaper because a probe
    silently stopped working. A gather on the candidate path (memos warm,
    keeps on) must equal the replaced code's gather in its raw inputs, its
    report and its dashboard envelope, with every relevant probe
    succeeding, before and after each input change of the entry-census
    memos, including the restored-trigger case, where the candidate keeps
    its Codex metadata memo (§5.9 makes it exact)."""
    store = differential_store
    write, cache, db = store["write"], store["cache"], store["db"]
    doctor = store["doctor"]
    reads = []
    for provider in ("claude", "codex"):
        real = getattr(doctor, f"_read_{provider}_entry_census")
        monkeypatch.setattr(
            doctor, f"_read_{provider}_entry_census",
            lambda conn, real=real, provider=provider: (
                reads.append(provider), real(conn))[1])
    store["gather"]()                       # warms every candidate memo

    def ledger_outage():
        write(("DROP TRIGGER trg_codex_accounting_ins", ()),
              ("INSERT INTO codex_session_entries(source_path, line_offset,"
               " timestamp_utc, session_id, model, total_tokens,"
               " source_root_key, conversation_key) VALUES"
               " ('/codex/d.jsonl', 9, '2026-05-13T01:00:00Z', 'native',"
               " 'gpt-5', 5, 'root-a', NULL)", ()))
        conn = sqlite3.connect(str(store["path"]))
        db._apply_codex_accounting_change_ledger(conn)
        conn.commit()
        conn.close()

    def replace_file():
        _replace_file(store)

    def add_rollout():
        _differential_rollout(store["codex_home"], 23, 5)

    # (label, change, whether it moves a doctor input)
    changes = (
        ("unchanged", lambda: None, False),
        ("claude insert", lambda: write(*_claude_insert(4)), True),
        ("claude newest timestamp, same count", lambda: write(
            ("UPDATE session_entries SET timestamp_utc ="
             " '2026-05-13T09:00:00Z' WHERE source_path = '/c/b.jsonl'", ()),
            _BUMP), True),
        ("claude delete and generation rotation", lambda: write(
            ("DELETE FROM session_entries WHERE line_offset = 4", ()),
            ("UPDATE cache_meta SET value = 'rotated' WHERE key = ?",
             (cache.CLAUDE_ACCOUNTING_GENERATION_KEY,))), True),
        ("schema change", lambda: write(
            ("DROP INDEX idx_entries_source", ()),
            ("CREATE INDEX idx_entries_source"
             " ON session_entries(source_path)", ())), False),
        ("incarnation rotation", lambda: write(
            ("UPDATE cache_meta SET value = 'incarnation-1216-diff'"
             " WHERE key = 'cache_incarnation_id'", ())), False),
        ("replaced file", replace_file, False),
        ("codex insert", lambda: write(
            ("INSERT INTO codex_session_entries(source_path, line_offset,"
             " timestamp_utc, session_id, model, total_tokens,"
             " source_root_key, conversation_key) VALUES"
             " ('/codex/d.jsonl', 3, '2026-05-13T00:00:00Z', 'native',"
             " 'gpt-5', 5, 'root-a', 'key-d')", ())), True),
        ("ledger trigger outage, restored", ledger_outage, True),
        ("compressed rollout added", add_rollout, True),
    )
    previous = None
    for label, change, moves in changes:
        change()
        del reads[:]
        candidate = _doctor_views(store, store["gather"]())
        if label == "unchanged":
            assert reads == [], "non-vacuity: the candidate's memos were cold"
        reference_state = _reference_gather(store, monkeypatch)
        reference = _doctor_views(store, reference_state)
        assert candidate == reference, label
        # Every relevant probe succeeded and its population is nonempty.
        st = reference_state
        assert st.cache_entries_count and st.cache_last_entry_at, label
        assert st.codex_entries_count and st.codex_last_entry_at, label
        assert st.credited_weeks, label
        assert ("claude", "claude-unpriced-1216") in {
            (gap.provider, gap.model)
            for gap in st.pricing_coverage or ()}, (label, st.pricing_coverage)
        assert st.codex_compressed_census and \
            st.codex_compressed_census["compressedOnly"], label
        assert st.codex_project_metadata_health, label
        if moves:
            assert reference["inputs"] != previous, (
                "non-vacuity: the change moved no doctor input", label)
        previous = reference["inputs"]
