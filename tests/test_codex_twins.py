"""#968 T6: the conversations prune and the budgeted reset writer (I8)."""
from __future__ import annotations

import base64
import hashlib
import json
import os
import pathlib
import sys
import threading

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
for extra in (REPO_ROOT / "bin", REPO_ROOT / "tests"):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

from conftest import (  # noqa: E402
    load_script, redirect_paths)
from _codex_zstd_fixtures import (  # noqa: E402
    conversation_records, snapshot_tables, write_rollout)

import _lib_ingest_frontier as frontier  # noqa: E402
from conftest import as_process_owner  # noqa: E402

_base_conversation_records = conversation_records


def conversation_records(*args, **kwargs):
    records = _base_conversation_records(*args, **kwargs)
    for record in records:
        payload = record.get("payload", {})
        if payload.get("type") == "token_count":
            payload["info"]["rate_limits"] = {"limit_id": "codex", "limit_name": "codex",
                "primary": {"used_percent": 25, "window_minutes": 10080,
                            "resets_at": 1785150000}}
    records.append({"timestamp": "2026-07-20T10:59:00.000Z", "type": "response_item",
        "payload": {"type": "custom_tool_call", "call_id": "patch-1",
                    "name": "apply_patch", "input": "*** Begin Patch\n*** Add File: twins.txt\n+hello\n*** End Patch"}})
    records.append({"timestamp": "2026-07-20T10:59:01.000Z", "type": "event_msg",
        "payload": {"type": "patch_apply_end", "call_id": "patch-1",
                    "status": "completed", "changes": [{"path": "twins.txt"}],
                    "success": True}})
    return records


CONV_TABLES = ("codex_conversation_messages", "codex_conversation_events",
               "codex_conversation_file_touches",
               "codex_conversation_source_files")
#: Spec T6 "derived rows byte-identical" (review S-P3 item 2): accounting,
#: cursors, identity and account registries, quota facts, the cache-side
#: thread rows, both change ledgers and the partition-latest summary.
DURABLE_CACHE_TABLES = ("codex_session_entries", "codex_session_files",
                        "codex_file_incarnations", "codex_file_accounts",
                        "quota_window_snapshots", "codex_conversation_threads",
                        "codex_accounting_change_log",
                        "quota_window_change_log")
#: WITHOUT ROWID, so `snapshot_tables` (ORDER BY rowid) cannot read it.
PARTITION_LATEST = "codex_quota_partition_latest"
#: The physical mutation sequence and the journal coverage certificate.
DURABLE_META_KEYS = ("codex_physical_mutation_seq",
                     "codex_journal_coverage_certificate",
                     "codex_journal_coverage_progress")


def _sid(i: int) -> str:
    return f"0199aaaa-bbbb-7ccc-8ddd-eeeeffff03{i:02d}"


def _name(i: int) -> str:
    return f"rollout-2026-07-20T10-{i:02d}-00-{_sid(i)}.jsonl"


@pytest.fixture(autouse=True)
def _no_detached_drains(monkeypatch):
    """Patch each fresh sibling, including loads through imported aliases."""
    import conftest
    import subprocess
    import sys

    real_load = conftest.load_script_module
    real_popen = subprocess.Popen
    escaped = []

    def patch_current():
        update = sys.modules.get("_cctally_update")
        if update is not None:
            monkeypatch.setattr(update, "_spawn_detached", lambda command: True)

    def load_without_detaching(*args, **kwargs):
        module = real_load(*args, **kwargs)
        patch_current()
        return module

    def guard_detached(*popenargs, **kwargs):
        argv = popenargs[0] if popenargs else kwargs.get("args")
        if (kwargs.get("start_new_session") and isinstance(argv, (list, tuple))
                and argv and str(argv[-1]).startswith("_codex-")):
            escaped.append(tuple(argv))
            raise AssertionError("a Codex detached worker escaped test isolation")
        return real_popen(*popenargs, **kwargs)

    # Every conftest.load_script alias resolves this primitive at call time;
    # wrapping only this module's load_script name would miss helper-owned loads.
    monkeypatch.setattr(conftest, "load_script_module", load_without_detaching)
    monkeypatch.setattr(subprocess, "Popen", guard_detached)
    patch_current()
    yield
    assert not escaped, f"detached Codex worker attempts: {escaped!r}"


@pytest.fixture
def env(tmp_path, monkeypatch):
    ns = load_script()
    # The module runs conversations passes over July-2026 fixtures: the
    # forced retention prune must not expire them (Global Constraints).
    redirect_paths(
        ns, monkeypatch, tmp_path / "data")
    provider = tmp_path / "codex"
    day = provider / "sessions" / "2026" / "07" / "20"
    day.mkdir(parents=True)
    monkeypatch.setenv("CODEX_HOME", str(provider))
    payload = {"email": "twins@example.test", "https://api.openai.com/auth": {
        "chatgpt_account_id": "twins-account", "chatgpt_plan_type": "pro"}}
    encoded = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    (provider / "auth.json").write_text(json.dumps({"tokens": {
        "id_token": f"header.{encoded}.sig", "access_token": "a",
        "refresh_token": "r"}}))
    monkeypatch.setattr(sys.modules["_cctally_update"], "_spawn_detached",
                        lambda command: True)
    return ns, day


def _cache():
    return sys.modules["_cctally_cache"]


def _sync_both(ns):
    conn = ns["open_cache_db"]()
    try:
        ns["sync_codex_cache"](conn, quota_reconcile="defer")
    finally:
        conn.close()
    conv = ns["open_conversations_db"]()
    try:
        ns["sync_codex_conversations"](conv)
    finally:
        conv.close()


def _rows_for(conv, path: str) -> dict:
    out = {}
    for table in CONV_TABLES:
        column = "path" if table == "codex_conversation_source_files" else "source_path"
        out[table] = conv.execute(
            f"SELECT COUNT(*) FROM {table} WHERE {column}=?", (path,)).fetchone()[0]
    return out


def _identity_rows(conv, path):
    return {table: [tuple(r) for r in conv.execute(
        f"SELECT * FROM {table} WHERE "
        + ("path" if table == "codex_conversation_source_files" else "source_path")
        + "=? ORDER BY rowid", (path,))] for table in CONV_TABLES}


def _assert_derived_fixed_point(conv):
    """Rollups and the find projection are a pure function of the survivors:
    recomputing them over every key changes nothing (no row, no generation)."""
    import _lib_codex_conversation_query as query
    keys = sorted({r[0] for r in conv.execute(
        "SELECT conversation_key FROM codex_conversation_rollups "
        "UNION SELECT conversation_key FROM codex_conversation_messages") if r[0]})
    tables = ("codex_conversation_rollups", "codex_find_projection")
    gen_sql = ("SELECT value FROM cache_meta "
               "WHERE key='codex_find_projection_generation'")
    before, gen_before = snapshot_tables(conv, tables), conv.execute(gen_sql).fetchone()
    conv.execute("SAVEPOINT fixed_point")
    try:
        _cache()._recompute_codex_rollups(
            conv, keys, advance_render_revision=False, inputs_changed=False)
        query.materialize_codex_find_projection(conv, keys, cascaded=False)
        after, gen_after = snapshot_tables(conv, tables), conv.execute(gen_sql).fetchone()
    finally:
        conv.execute("ROLLBACK TO SAVEPOINT fixed_point")
        conv.execute("RELEASE SAVEPOINT fixed_point")
    assert after == before and gen_after == gen_before
    assert conv.execute(
        "SELECT COUNT(*) FROM codex_conversation_rollups r WHERE NOT EXISTS ("
        "SELECT 1 FROM codex_conversation_messages m "
        "WHERE m.conversation_key = r.conversation_key)").fetchone()[0] == 0


def test_the_conversations_prune_drains_per_identity(env, monkeypatch):
    ns, day = env
    cache_mod = _cache()
    paths = []
    for i in range(4):
        path = day / _name(i)
        write_rollout(path, conversation_records(3, session_id=_sid(i),
                                                 label=chr(97 + i)))
        paths.append(path)
    _sync_both(ns)
    keys = [str(p.resolve()) for p in paths]
    for path in paths[:3]:
        path.unlink()
    conv = ns["open_conversations_db"]()
    try:
        before = {k: _rows_for(conv, k) for k in keys}
        complete_before = {k: _identity_rows(conv, k) for k in keys}
        assert all(v > 0 for k in keys for v in before[k].values())
        stats = ns["sync_codex_conversations"](conv)
        # the walk deleted nothing; it recorded debt and requested the worker
        assert {k: _rows_for(conv, k) for k in keys} == before
        assert stats.prune_debt_pending == 3
        assert cache_mod.CODEX_PRUNE_DRAIN_COMMAND in stats.drain_requested
        # spec 5.7 (review S-P3 item 5): no completion certificate while
        # prune debt is pending, in the conversations frontier too
        assert not frontier.conversation_sync_certifiable("full", stats)
    finally:
        conv.close()

    calls: list[str] = []

    def killed_on_second(path, _root_key):
        calls.append(path)
        if len(calls) == 2:
            raise KeyboardInterrupt("killed inside the second identity")

    monkeypatch.setattr(cache_mod, "_CODEX_CONVERSATION_PRUNE_PRECOMMIT_HOOK",
                        killed_on_second)
    with pytest.raises(KeyboardInterrupt):
        cache_mod.run_codex_conversation_prune_drain(wait_for_requests=False)
    first, second = calls
    conv = ns["open_conversations_db"]()
    try:
        assert all(v == 0 for v in _rows_for(conv, first).values())
        assert _rows_for(conv, second) == before[second]
        assert _identity_rows(conv, second) == complete_before[second]
        assert _identity_rows(conv, keys[3]) == complete_before[keys[3]]
        debt = {r[0] for r in conv.execute(
            "SELECT source_path FROM codex_conversation_prune_debt")}
        assert first not in debt and second in debt
        _assert_derived_fixed_point(conv)
    finally:
        conv.close()

    monkeypatch.setattr(cache_mod, "_CODEX_CONVERSATION_PRUNE_PRECOMMIT_HOOK", None)
    while True:
        result = cache_mod.run_codex_conversation_prune_drain(
            wait_for_requests=False, max_identities=1)
        conv = ns["open_conversations_db"]()
        try:
            _assert_derived_fixed_point(conv)   # after every committed identity
        finally:
            conv.close()
        if result.remaining == 0:
            break
    conv = ns["open_conversations_db"]()
    try:
        for key in keys[:3]:
            assert all(v == 0 for v in _rows_for(conv, key).values())
        assert _rows_for(conv, keys[3]) == before[keys[3]]
        # debt drained: the next full pass certifies again
        assert frontier.conversation_sync_certifiable(
            "full", ns["sync_codex_conversations"](conv))
    finally:
        conv.close()


def _durable_state(ns):
    journal = sys.modules["_cctally_core"].JOURNAL_DIR
    files = {}
    if journal.exists():
        for item in sorted(journal.rglob("*")):
            if item.is_file():
                files[str(item.relative_to(journal))] = hashlib.sha256(
                    item.read_bytes()).hexdigest()
    conn = ns["open_cache_db"]()
    try:
        tables = snapshot_tables(conn, DURABLE_CACHE_TABLES)
        tables[PARTITION_LATEST] = sorted(
            tuple(r) for r in conn.execute(f"SELECT * FROM {PARTITION_LATEST}"))
        meta = {key: conn.execute("SELECT value FROM cache_meta WHERE key=?",
                                  (key,)).fetchone()
                for key in DURABLE_META_KEYS}
    finally:
        conn.close()
    return files, tables, meta


@pytest.mark.parametrize("change",
                         ["truncation"])
def test_a_budgeted_sync_defers_a_genuine_reset_with_no_durable_effect(
        env, monkeypatch, change):
    ns, day = env
    cache_mod = _cache()
    path = day / _name(5)
    write_rollout(path, conversation_records(4, session_id=_sid(5), label="r"))
    _sync_both(ns)
    key = str(path.resolve())

    def discovered_item():
        found = [item for item in cache_mod._discover_codex_files_with_roots()
                 if os.path.realpath(str(item.source_path)) == key]
        assert len(found) == 1
        return found[0]

    identity = cache_mod.codex_file_identity(discovered_item())
    conn = ns["open_cache_db"]()
    try:
        # `codex_file_incarnation` defaults to 1 for an identity with no
        # registry row (`bin/_cctally_cache.py:1162-1168`).
        incarnation = cache_mod.codex_file_incarnation(conn, identity)
    finally:
        conn.close()
    before_stat = path.stat()
    before_size, before_ino = before_stat.st_size, before_stat.st_ino
    # Three branches, each establishing the precondition its assertions
    # below rely on: a same-inode shrink, a new inode at the same name, and
    # the same physical file under a different first matching root.
    if change == "truncation":
        shorter = b"".join(
            json.dumps(r, separators=(",", ":")).encode("utf-8") + b"\n"
            for r in conversation_records(2, session_id=_sid(5), label="r"))
        with open(path, "r+b") as fh:          # same inode, shorter content
            fh.seek(0)
            fh.write(shorter)
            fh.truncate()
        assert path.stat().st_size < before_size        # a genuine shrink
    elif change == "replacement":
        staged = path.with_name(path.name + ".staged")
        write_rollout(staged, conversation_records(4, session_id=_sid(5), label="s"))
        os.replace(staged, path)              # new inode, possibly equal size
        assert path.stat().st_ino != before_ino         # a genuine replacement
    else:
        # Same physical file, a different first matching provider root: the
        # direct sessions root wins, exactly as in
        # tests/test_codex_fused_ingest.py's requalification test.
        monkeypatch.setenv("CODEX_HOME", str(day.parents[2]))
        assert cache_mod.codex_file_identity(discovered_item()) != identity
    conn = ns["open_cache_db"]()
    try:
        for marker in DURABLE_META_KEYS[1:]:
            conn.execute("INSERT OR REPLACE INTO cache_meta VALUES (?,?)",
                         (marker, "retained-evidence"))
        conn.commit()
    finally:
        conn.close()
    before = _durable_state(ns)
    assert all(before[2][key] is not None for key in DURABLE_META_KEYS)
    assert before[0], "journal content must be nonempty"
    for table in DURABLE_CACHE_TABLES:
        assert before[1][table], f"non-vacuous reset family: {table}"
    assert before[1][PARTITION_LATEST]
    conn = ns["open_cache_db"]()
    try:
        stats = ns["sync_codex_cache"](conn, lock_timeout=0, budget_seconds=60.0,
                                       quota_reconcile="defer")
    finally:
        conn.close()
    # journal high-water and content, incarnations, account ranges, quota
    # facts and ledgers, partition-latest, thread rows, cursors, derived
    # rows, the mutation sequence and the coverage certificate: all
    # byte-identical. (92e06df85: the budgeted walk resets in place.)
    assert _durable_state(ns) == before
    assert stats.files_deferred_reset == 1
    assert cache_mod.CODEX_REPLAY_DRAIN_COMMAND in stats.drain_requested

    # Review S-P1: the worker's targeted sync is not declined by the
    # whole-call truncation/requalification preflight; it performs the reset.
    result = cache_mod.run_codex_reset_drain(wait_for_requests=False)
    assert result.reset == 1
    now = discovered_item()
    conn = ns["open_cache_db"]()
    try:
        size, root_key = conn.execute(
            "SELECT size_bytes, source_root_key FROM codex_session_files "
            "WHERE path=?", (key,)).fetchone()
        assert size == path.stat().st_size
        assert root_key == now.source_root_key
        if change == "requalification":
            # a different root is a different durable identity (#416 3.2)
            assert cache_mod.codex_file_identity(now) != identity
        else:
            assert (cache_mod.codex_file_incarnation(conn, identity)
                    == incarnation + 1)
    finally:
        conn.close()


def test_an_unbudgeted_replacement_still_resets_atomically(env):
    ns, day = env
    path = day / _name(6)
    write_rollout(path, conversation_records(4, session_id=_sid(6), label="u"))
    _sync_both(ns)
    staged = path.with_name(path.name + ".staged")
    write_rollout(staged, conversation_records(2, session_id=_sid(6), label="v"))
    os.replace(staged, path)
    conn = ns["open_cache_db"]()
    try:
        stats = ns["sync_codex_cache"](conn, quota_reconcile="defer")
        assert conn.execute("SELECT size_bytes FROM codex_session_files "
                            "WHERE path=?", (str(path.resolve()),)).fetchone()[0] \
            == path.stat().st_size
        assert stats.files_reset_truncated == 1
        # The field is declared by this task; this pin must also pass on
        # 92e06df85, where it does not exist yet.
        assert getattr(stats, "files_deferred_reset", 0) == 0
    finally:
        conn.close()


def test_the_conversations_prune_cannot_commit_under_a_paused_writer(env, monkeypatch):
    """Spec 5.12 and I8 (review S-P2c, S-P2d). The ordinary writer is paused
    after it has read the victim's new records and normalized them into
    memory, and before its batch's first SQL write: the window in which a
    prune that committed would be undone by the buffered tuples. The prune
    executor cannot be admitted while the writer holds the Codex
    conversations provider lock; after the writer finishes, the drain deletes
    the identity and an ordinary pass resurrects nothing."""
    ns, day = env
    cache_mod = _cache()
    victim, keeper = day / _name(7), day / _name(8)
    write_rollout(victim, conversation_records(2, session_id=_sid(7), label="y"))
    write_rollout(keeper, conversation_records(2, session_id=_sid(8), label="k"))
    _sync_both(ns)
    victim_key, keeper_key = str(victim.resolve()), str(keeper.resolve())
    victim.unlink()
    conv = ns["open_conversations_db"]()
    try:
        held = _rows_for(conv, victim_key)
        assert all(v > 0 for v in held.values())
        ns["sync_codex_conversations"](conv)
        # 92e06df85 RED: today's walk deletes the orphan inline, under its own
        # provider lock, so no separate prune exists for a writer to race.
        assert _rows_for(conv, victim_key) == held, "the walk deleted the orphan"
        keeper_rows = _rows_for(conv, keeper_key)
    finally:
        conv.close()
    # The victim comes back longer while its debt row is still recorded (debt
    # is not permission): the next ordinary writer buffers new tuples for it.
    write_rollout(victim, conversation_records(4, session_id=_sid(7), label="y"))
    conv_lib = sys.modules["_lib_codex_conversation"]
    original = conv_lib.normalize_codex_events
    prepared, release = threading.Event(), threading.Event()

    def paused(events, *args, **kwargs):
        result = original(events, *args, **kwargs)
        if not prepared.is_set() and any(
                os.path.realpath(str(e.source_path)) == victim_key
                for e in events):
            # Read and normalized into memory; no SQL write yet. The writer
            # holds the provider lock and the buffered tuples.
            prepared.set()
            assert release.wait(30)
        return result

    monkeypatch.setattr(conv_lib, "normalize_codex_events", paused)
    errors: list[BaseException] = []

    def writer():
        conv_w = ns["open_conversations_db"]()
        try:
            ns["sync_codex_conversations"](conv_w)
        except BaseException as exc:  # noqa: BLE001 - surfaced below
            errors.append(exc)
        finally:
            conv_w.close()

    thread = threading.Thread(target=as_process_owner(writer), daemon=True)
    thread.start()
    assert prepared.wait(30)
    victim.unlink()                   # gone again while the tuples are buffered
    conv = ns["open_conversations_db"]()
    try:
        held = _rows_for(conv, victim_key)
    finally:
        conv.close()
    # The writer holds the Codex conversations provider lock: no admission.
    blocked = cache_mod.run_codex_conversation_prune_drain(wait_for_requests=False)
    assert blocked.identities_deleted == 0 and blocked.yielded >= 1
    conv = ns["open_conversations_db"]()
    try:
        assert _rows_for(conv, victim_key) == held
    finally:
        conv.close()
    release.set()
    thread.join(30)
    assert not thread.is_alive() and errors == []
    drained = cache_mod.run_codex_conversation_prune_drain(wait_for_requests=False)
    assert drained.identities_deleted == 1 and drained.remaining == 0
    _sync_both(ns)   # an ordinary pass afterwards resurrects nothing
    conv = ns["open_conversations_db"]()
    try:
        assert all(v == 0 for v in _rows_for(conv, victim_key).values())
        assert _rows_for(conv, keeper_key) == keeper_rows
    finally:
        conv.close()


def test_a_stale_conversation_debt_never_deletes_a_requalified_identity(env, monkeypatch):
    ns, day = env
    victim, keeper = day / _name(12), day / _name(13)
    records = conversation_records(2, session_id=_sid(12), label="stale")
    write_rollout(victim, records)
    write_rollout(keeper, conversation_records(2, session_id=_sid(13)))
    _sync_both(ns)
    key = str(victim.resolve())
    victim.unlink()
    conv = ns["open_conversations_db"]()
    try:
        ns["sync_codex_conversations"](conv, maintenance="caller")
        assert conv.execute("SELECT COUNT(*) FROM codex_conversation_prune_debt").fetchone()[0] == 1
        write_rollout(victim, records)
        monkeypatch.setenv("CODEX_HOME", str(day.parents[2]))
        stats = ns["sync_codex_conversations"](conv, maintenance="caller")
        assert stats.files_reset_truncated == 2
        before = snapshot_tables(conv, (*CONV_TABLES, "codex_conversation_rollups", "codex_find_projection"))
    finally:
        conv.close()
    victim.unlink()
    result = _cache().run_codex_conversation_prune_drain(wait_for_requests=False)
    conv = ns["open_conversations_db"]()
    try:
        assert snapshot_tables(conv, (*CONV_TABLES, "codex_conversation_rollups", "codex_find_projection")) == before
        assert result.identities_dropped == 1 and result.identities_deleted == 0
    finally:
        conv.close()
