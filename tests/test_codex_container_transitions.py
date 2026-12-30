"""#968 T1 + T7 transitions: verified compression is invisible; changes are not."""
from __future__ import annotations

import datetime as dt
import importlib
import json
import os
import pathlib
import sqlite3
import sys

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
for extra in (REPO_ROOT / "bin", REPO_ROOT / "tests"):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

from conftest import (  # noqa: E402
    load_script, redirect_paths)
from _codex_zstd_fixtures import (  # noqa: E402
    conversation_records, snapshot_tables, token_records, write_rollout,
    zstd_bytes)
from test_codex_bounded_ingest import _auth_json  # noqa: E402
from test_codex_prune_drain import _no_detached_drains  # noqa: F401,E402

import _lib_codex_rollout_container as rc  # noqa: E402

ACCOUNTING_TABLES = (
    "codex_session_entries", "quota_window_snapshots", "codex_file_accounts",
    "codex_file_incarnations", "codex_accounting_change_log",
    "quota_window_change_log", "codex_conversation_threads",
)
CONVERSATION_TABLES = (
    "codex_conversation_events", "codex_conversation_messages",
    "codex_conversation_rollups",
)
CURSOR_KEEP = (
    "path", "size_bytes", "last_byte_offset", "last_ingested_at",
    "last_session_id", "last_model", "last_total_tokens", "source_root_key",
    "last_native_thread_id", "last_root_thread_id", "last_parent_thread_id",
    "last_conversation_key", "last_turn_id", "account_key", "ingest_complete",
)


def _name(i):
    return f"rollout-2026-07-20T1{i}-00-00-0199aaaa-bbbb-7ccc-8ddd-eeeeffff01{i:02d}.jsonl"


@pytest.fixture
def env(tmp_path, monkeypatch):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    provider = tmp_path / "codex"
    day = provider / "sessions" / "2026" / "07" / "20"
    day.mkdir(parents=True)
    monkeypatch.setenv("CODEX_HOME", str(provider))
    monkeypatch.setattr(sys.modules["_cctally_update"], "_spawn_detached",
                        lambda command: True)
    return ns, provider, day


def _sync_both(ns, *, quota_reconcile="auto"):
    conn = ns["open_cache_db"]()
    try:
        ns["sync_codex_cache"](conn, quota_reconcile=quota_reconcile)
    finally:
        conn.close()
    conv = ns["open_conversations_db"]()
    try:
        ns["sync_codex_conversations"](conv)
    finally:
        conv.close()


def _state(ns):
    conn = ns["open_cache_db"]()
    try:
        tables = [t for t in ACCOUNTING_TABLES if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name=?", (t,)).fetchone()]
        snap = snapshot_tables(conn, tables)
        conn.row_factory = sqlite3.Row
        cursors = [{k: dict(r)[k] for k in CURSOR_KEEP} for r in conn.execute(
            "SELECT * FROM codex_session_files ORDER BY path")]
        seq = conn.execute(
            "SELECT value FROM cache_meta WHERE key='codex_physical_mutation_seq'"
        ).fetchall()
    finally:
        conn.close()
    conv = ns["open_conversations_db"]()
    try:
        tables = [t for t in CONVERSATION_TABLES if conv.execute(
            "SELECT 1 FROM sqlite_master WHERE name=?", (t,)).fetchone()]
        csnap = snapshot_tables(conv, tables)
        conv.row_factory = sqlite3.Row
        ccursors = [{k: dict(r)[k] for k in CURSOR_KEEP if k in r.keys()}
                    for r in conv.execute(
                        "SELECT * FROM codex_conversation_source_files ORDER BY path")]
    finally:
        conv.close()
    return snap, cursors, seq, csnap, ccursors


def _compress(path):
    data = path.read_bytes()
    path.with_name(path.name + ".zst").write_bytes(zstd_bytes(data))
    path.unlink()


def _cursor(ns, path):
    conn = ns["open_cache_db"]()
    try:
        conn.row_factory = sqlite3.Row
        return dict(conn.execute(
            "SELECT * FROM codex_session_files WHERE path=?", (str(path),)).fetchone())
    finally:
        conn.close()


def _drain(ns):
    return sys.modules["_cctally_cache"].run_codex_container_verification_drain(
        wait_for_requests=False)


@pytest.mark.parametrize("order", ["a-then-b"])
def test_compress_after_ingest_changes_no_derived_row(env, order):
    """T1: anchored and legacy rows, two journal-retained accounts."""
    ns, provider, day = env
    a, b, keeper = day / _name(1), day / _name(2), day / _name(3)
    accounts = {a: ("acct-a", "a@example.com"), b: ("acct-b", "b@example.com")}
    write_rollout(keeper, token_records(1, session_id="keep"))
    for path in ([a, b] if order == "a-then-b" else [b, a]):
        (provider / "auth.json").write_text(_auth_json(*accounts[path]))
        records = token_records(4, session_id=path.stem[-4:])
        records[-1]["payload"]["rate_limits"] = {
            "limit_id": "codex", "primary": {"used_percent": 31.0,
            "window_minutes": 10080, "resets_at": 1784966699}}
        write_rollout(path, records)
        _sync_both(ns, quota_reconcile="defer")
    conn = ns["open_cache_db"]()
    try:   # b becomes a legacy row: what every pre-#968 cursor looks like
        conn.execute("UPDATE codex_session_files SET content_anchor=NULL, "
                     "content_anchor_version=NULL, content_anchor_offset=NULL "
                     "WHERE path=?", (str(b),))
        conn.commit()
    finally:
        conn.close()
    # Both account-bearing paths need quota facts and trigger ledger scopes.
    conn = ns["open_cache_db"]()
    try:
        for path in (a, b):
            facts = conn.execute(
                "SELECT account_key FROM quota_window_snapshots WHERE source_path=?",
                (str(path),)).fetchall()
            assert facts and all(row[0] is not None for row in facts)
            assert conn.execute(
                "SELECT 1 FROM quota_window_change_log WHERE op='insert' "
                "AND (new_source_root_key, new_logical_limit_key, new_observed_slot) "
                "IN (SELECT source_root_key, logical_limit_key, observed_slot "
                "FROM quota_window_snapshots WHERE source_path=?)",
                (str(path),)).fetchone()
    finally:
        conn.close()
    before = _state(ns)
    (provider / "auth.json").write_text(_auth_json("acct-c", "c@example.com"))
    _compress(a)
    _compress(b)
    _sync_both(ns, quota_reconcile="defer")
    # 92e06df85: the compressed rollouts vanish from discovery and the
    # eligible prune deletes their rows here.
    assert _state(ns) == before
    _drain(ns)
    after = _state(ns)
    # The quota-deletion mutant must reach the quota oracle while these
    # independently asserted accounting/cursor/attribution invariants hold.
    assert after[1:] == before[1:]
    for table in ACCOUNTING_TABLES:
        if table not in ("quota_window_snapshots", "quota_window_change_log"):
            assert after[0][table] == before[0][table]
    assert after[0]["quota_window_snapshots"] == before[0]["quota_window_snapshots"]
    assert after[0]["quota_window_change_log"] == before[0]["quota_window_change_log"]
    assert after == before
    for path in (a, b):
        cursor = _cursor(ns, path)
        assert cursor["container_kind"] == rc.ZSTD
        assert cursor["container_state"] == "accepted"
        assert cursor["content_anchor"] is not None   # legacy row now anchored
    calls = {"n": 0}
    real = rc.resolve_zstd_backend

    def counting():
        calls["n"] += 1
        return real()

    sys.modules["_lib_codex_rollout_container"].resolve_zstd_backend = counting
    try:
        _sync_both(ns, quota_reconcile="defer")
    finally:
        sys.modules["_lib_codex_rollout_container"].resolve_zstd_backend = real
    assert calls["n"] == 0                         # unchanged fingerprint: no decode
    assert _state(ns) == before


SHARED = "0199aaaa-bbbb-7ccc-8ddd-eeeeffff0199"


def _drop_anchors(ns) -> None:
    """Make every cursor in both stores a legacy (pre-#968, unanchored) row."""
    for opener, table in (("open_cache_db", "codex_session_files"),
                          ("open_conversations_db",
                           "codex_conversation_source_files")):
        conn = ns[opener]()
        try:
            conn.execute(f"UPDATE {table} SET content_anchor=NULL, "
                         "content_anchor_version=NULL, content_anchor_offset=NULL")
            conn.commit()
        finally:
            conn.close()


def test_both_contributors_of_a_two_file_conversation_verify(env):
    """Review P1-2: the thread table holds ONE row per conversation key,
    overwritten by the contributor ingested last, so the other contributor's
    legacy equivalence must compare thread identity per key, not by path."""
    ns, provider, day = env
    first, second = day / _name(4), day / _name(5)
    write_rollout(first, conversation_records(2, session_id=SHARED, label="f"))
    write_rollout(second, conversation_records(2, session_id=SHARED, label="g"))
    _sync_both(ns)
    conn = ns["open_cache_db"]()
    try:
        owners = {r[0] for r in conn.execute(
            "SELECT source_path FROM codex_conversation_threads")}
    finally:
        conn.close()
    assert len(owners) == 1                 # one contributor owns the shared row
    _drop_anchors(ns)
    before = _state(ns)
    _compress(first)
    _compress(second)
    _sync_both(ns)
    _drain(ns)
    for path in (first, second):
        cursor = _cursor(ns, path)
        assert cursor["container_state"] == "accepted", (
            path.name, cursor["container_state_reason"])
    assert _state(ns) == before


def _mutate_same_length(data: bytes) -> bytes:
    marker = b'"output_tokens":40'
    assert marker in data
    return data.replace(marker, b'"output_tokens":41', 1)


def _entries(ns, path):
    conn = ns["open_cache_db"]()
    try:
        return conn.execute(
            "SELECT line_offset, output_tokens FROM codex_session_entries "
            "WHERE source_path=? ORDER BY line_offset", (str(path),)).fetchall()
    finally:
        conn.close()


def _incarnation(ns, path):
    conn = ns["open_cache_db"]()
    try:
        return conn.execute(
            "SELECT MAX(incarnation) FROM codex_file_incarnations").fetchone()[0]
    finally:
        conn.close()


def test_equal_length_mutation_is_detected_on_an_anchored_row(env):
    ns, _provider, day = env
    path, keeper = day / _name(1), day / _name(3)
    write_rollout(keeper, token_records(1, session_id="keep"))
    write_rollout(path, token_records(3, session_id="s1"))
    _sync_both(ns)
    mutated = _mutate_same_length(path.read_bytes())
    path.with_name(path.name + ".zst").write_bytes(zstd_bytes(mutated))
    path.unlink()
    before = _entries(ns, path)
    _sync_both(ns)
    assert _entries(ns, path) == before
    _drain(ns)
    # Never silently adopted: the anchor mismatch takes the off-hook reset.
    assert [o for _off, o in _entries(ns, path)][0] == 41
    assert _cursor(ns, path)["container_state"] == "accepted"


def test_a_verified_longer_target_ingests_only_the_tail(env):
    ns, _provider, day = env
    path, keeper = day / _name(1), day / _name(3)
    write_rollout(keeper, token_records(1, session_id="keep"))
    write_rollout(path, token_records(3, session_id="s1"))
    _sync_both(ns)
    conn = ns["open_cache_db"]()
    try:
        ids_before = conn.execute(
            "SELECT id, line_offset FROM codex_session_entries WHERE source_path=? "
            "ORDER BY line_offset", (str(path),)).fetchall()
    finally:
        conn.close()
    incarnation = _incarnation(ns, path)
    longer = day / "longer.tmp"
    write_rollout(longer, token_records(5, session_id="s1"))
    path.with_name(path.name + ".zst").write_bytes(zstd_bytes(longer.read_bytes()))
    longer.unlink()
    path.unlink()
    before = _entries(ns, path)
    _sync_both(ns)
    assert _entries(ns, path) == before
    _drain(ns)
    conn = ns["open_cache_db"]()
    try:
        ids_after = conn.execute(
            "SELECT id, line_offset FROM codex_session_entries WHERE source_path=? "
            "ORDER BY line_offset", (str(path),)).fetchall()
    finally:
        conn.close()
    assert ids_after[:len(ids_before)] == ids_before
    assert len(ids_after) == len(ids_before) + 2
    assert _incarnation(ns, path) == incarnation


def test_a_shorter_target_takes_the_off_hook_reset(env):
    ns, _provider, day = env
    path, keeper = day / _name(1), day / _name(3)
    write_rollout(keeper, token_records(1, session_id="keep"))
    write_rollout(path, token_records(5, session_id="s1"))
    _sync_both(ns)
    incarnation = _incarnation(ns, path)
    shorter = day / "shorter.tmp"
    write_rollout(shorter, token_records(2, session_id="s1"))
    path.with_name(path.name + ".zst").write_bytes(zstd_bytes(shorter.read_bytes()))
    shorter.unlink()
    path.unlink()
    _sync_both(ns)
    assert len(_entries(ns, path)) == 5            # the walk kept everything
    _drain(ns)
    assert len(_entries(ns, path)) == 2
    assert _incarnation(ns, path) == incarnation + 1


def _cumulative_records(totals, *, session_id):
    out = token_records(len(totals), session_id=session_id)
    for record, total in zip(out[2:], totals):
        record["payload"]["info"]["total_token_usage"]["total_tokens"] = total
    return out


def test_legacy_cumulative_watermark_change_is_not_adopted(env):
    """T7: identical per-turn rows, prefix cumulative 1,000 -> 2,000, then 1,500."""
    ns, _provider, day = env
    path, keeper = day / _name(1), day / _name(3)
    write_rollout(keeper, token_records(1, session_id="keep"))
    write_rollout(path, _cumulative_records(
        [100 * (i + 1) for i in range(10)], session_id="s1"))
    _sync_both(ns)
    assert _cursor(ns, path)["last_total_tokens"] == 1000
    conn = ns["open_cache_db"]()
    try:
        conn.execute("UPDATE codex_session_files SET content_anchor=NULL, "
                     "content_anchor_version=NULL, content_anchor_offset=NULL")
        conn.commit()
    finally:
        conn.close()
    before = _entries(ns, path)
    mutated = _cumulative_records(
        [200 * (i + 1) for i in range(10)] + [1500], session_id="s1")
    tmp = day / "mutated.tmp"
    write_rollout(tmp, mutated)
    path.with_name(path.name + ".zst").write_bytes(zstd_bytes(tmp.read_bytes()))
    tmp.unlink()
    path.unlink()
    _sync_both(ns)
    assert _entries(ns, path) == before
    _drain(ns)
    cursor = _cursor(ns, path)
    assert cursor["container_state"] == "unverified"
    assert cursor["last_total_tokens"] == 1000
    assert _entries(ns, path) == before            # the 1,500 event never lands


def _pending_conversation(env):
    ns, _provider, day = env
    path = day / _name(1)
    write_rollout(path, conversation_records(3, session_id=SHARED))
    _sync_both(ns)
    _compress(path)
    _sync_both(ns)
    return ns, path


@pytest.mark.parametrize("failure", ["decode-error"])
def test_inconclusive_container_keeps_both_stores_retryable(env, monkeypatch, failure):
    ns, path = _pending_conversation(env)
    before = _state(ns)
    if failure == "decoder-unavailable":
        monkeypatch.setattr(rc, "resolve_zstd_backend", lambda: rc.UNAVAILABLE)
    elif failure == "decode-error":
        target = path.with_name(path.name + ".zst")
        target.write_bytes(target.read_bytes()[:-4])
    else:
        monkeypatch.setattr(rc, "validate_full_stream", lambda selected:
                            rc.StreamValidation(False, None, None, "unstable-stat"))
    result = _drain(ns)
    assert result.pending == 2
    assert _cursor(ns, path)["container_state"] == "pending"
    assert _state(ns) == before


def test_verification_preparation_holds_no_writer_lock(env, monkeypatch):
    ns, _path = _pending_conversation(env)
    cache = sys.modules["_cctally_cache"]
    real = cache._verify_codex_container
    observed = []

    def prepare(conn, table, snap, selected):
        assert not conn.in_transaction
        take, give = ((cache._cache_store_locks, cache._release_cache_store_locks)
                      if table == "codex_session_files" else
                      (cache._conversation_store_locks,
                       cache._release_conversation_store_locks))
        token = take()
        assert token is not None
        give(token)
        observed.append(table)
        return real(conn, table, snap, selected)

    monkeypatch.setattr(cache, "_verify_codex_container", prepare)
    assert _drain(ns).adopted == 2
    assert observed == ["codex_session_files", "codex_conversation_source_files"]


def test_interrupted_adoption_keeps_pending_history(env, monkeypatch):
    ns, path = _pending_conversation(env)
    before = _state(ns)
    cache = sys.modules["_cctally_cache"]

    class Interrupted(BaseException):
        pass

    def interrupt(table, path):
        raise Interrupted()

    monkeypatch.setattr(cache, "_CODEX_VERIFY_PRECOMMIT_HOOK", interrupt)
    with pytest.raises(Interrupted):
        _drain(ns)
    assert _cursor(ns, path)["container_state"] == "pending"
    assert _state(ns) == before


@pytest.mark.parametrize("store", ["cache"])
@pytest.mark.parametrize("replace_after_yield", [True])
def test_torn_suffix_adoption_is_safe_before_second_admission(
        env, monkeypatch, store, replace_after_yield):
    _assert_torn_suffix_adoption_is_safe_before_second_admission(
        env, monkeypatch, store, replace_after_yield, b"")


def _assert_torn_suffix_adoption_is_safe_before_second_admission(
        env, monkeypatch, store, replace_after_yield, retained_suffix):
    """R01: callers between admissions cannot reset a retained verified prefix.

    A subsequent actual shrink must still reset its new physical generation.
    """
    ns, provider, day = env
    path = day / _name(1)
    (provider / "auth.json").write_text(_auth_json("acct-a", "a@example.com"))
    write_rollout(path, conversation_records(2, session_id=SHARED))
    complete = path.read_bytes()
    with path.open("ab") as fh:
        fh.write(b'{"type":"event_msg"')
    _sync_both(ns)
    before = _state(ns)
    incarnation = _incarnation(ns, path)
    (provider / "auth.json").write_text(_auth_json("acct-b", "b@example.com"))
    target = path.with_name(path.name + ".zst")
    target.write_bytes(zstd_bytes(complete + retained_suffix))
    path.unlink()
    _sync_both(ns)
    cache = sys.modules["_cctally_cache"]
    import _lib_codex_drain_admission as adm
    table = ("codex_session_files" if store == "cache" else
             "codex_conversation_source_files")
    opener = "open_cache_db" if store == "cache" else "open_conversations_db"
    # Real per-identity executor, isolated from sibling-store iteration.
    conn = ns[opener]()
    try:
        snap = cache._load_cursor_snapshot(conn, table, str(path))
        verdict = cache._verify_codex_container(conn, table, snap,
                                                 rc.select_container(path))
    finally:
        conn.close()
    assert verdict.outcome == "adopt-ingest"
    real_admit = adm.admit
    admissions = []
    interleaved = []

    def admit(*args, **kwargs):
        admissions.append(1)
        if len(admissions) == 2:
            # Adoption has committed and released gate and store locks.
            _sync_both(ns)
            interleaved.append(_state(ns))
            return adm.Admission(False, None, None)
        return real_admit(*args, **kwargs)

    monkeypatch.setattr(adm, "admit", admit)
    counts = dict(adopted=0, ingested=0, reset=0, unverified=0, pending=0,
                  yielded=0, retried=0)
    assert cache._apply_codex_verdict(
        table, str(path), snap, verdict, adm, counts,
        wait_for_requests=False) == "yield-stop"
    assert interleaved == [before]  # IDs, seeds, cursors, attribution and ledgers
    assert _incarnation(ns, path) == incarnation
    monkeypatch.setattr(adm, "admit", real_admit)
    if replace_after_yield:
        short = day / "replacement.tmp"
        write_rollout(short, conversation_records(1, session_id=SHARED))
        target.write_bytes(zstd_bytes(short.read_bytes()))
        short.unlink()
    import _sql_plan_guard as guard
    with guard.capture_sql_plans() as recorder:
        _drain(ns)
    statements = [statement for statement in recorder.statements
                  if statement.call_sites and statement.call_sites[0]
                  == "_cctally_cache._apply_codex_verdict"]
    findings, stale = guard.classify(statements, allowlist=(), pending=())
    assert not stale and not findings
    if replace_after_yield:
        assert len(_entries(ns, path)) == 1
        assert _incarnation(ns, path) == incarnation + 1
    else:
        after = _state(ns)
        assert after[0] == before[0] and after[2:4] == before[2:4], {
            "sequence_before": [(tuple(row), row.keys()) for row in before[2]],
            "sequence_after": [(tuple(row), row.keys()) for row in after[2]]}
        assert _incarnation(ns, path) == incarnation
        assert _cursor(ns, path)["size_bytes"] == len(complete + retained_suffix)
        assert _cursor(ns, path)["last_byte_offset"] == len(complete)
        for slot in (1, 4):  # Both cursor tables: only the scan target changes.
            for current, retained in zip(after[slot], before[slot], strict=True):
                assert {k: v for k, v in current.items() if k != "size_bytes"} == {
                    k: v for k, v in retained.items() if k != "size_bytes"}
        # Validation consumed the target, including any torn suffix; no complete
        # line remains unread. The committed cursor must stay at the last newline.
        assert _cursor(ns, path)["ingest_complete"] == 1
        _sync_both(ns)
        assert _state(ns) == after
        assert _incarnation(ns, path) == incarnation
        assert any("SET size_bytes=?" in statement.sql for statement in statements)


# ── #970 spec 5.5: location-only adoption and relocation verification ─────
BARRIER_TABLES = (
    "codex_barrier_membership", "codex_barrier_targets",
    "codex_barrier_population", "codex_barrier_entry_threads",
    "codex_barrier_certificates", "codex_barrier_repairs", "codex_prune_debt",
)
CONVERSATION_EXTRA = (
    "codex_conversation_publications", "codex_conversation_published_threads",
    "codex_conversation_prune_debt",
)


def _quota_records(session_id):
    records = conversation_records(2, session_id=session_id)
    records[-1]["payload"]["rate_limits"] = {
        "limit_id": "codex", "primary": {"used_percent": 21.0,
        "window_minutes": 10080, "resets_at": 1784966699}}
    return records


def _full_state(ns):
    """Every derived row (ids included), both change ledgers, the mutation
    sequence, the barrier state and every cursor column but container_path,
    in both stores — plus the two container_path columns on their own."""
    out = {}
    locations = {}
    for opener, cursor_table, tables in (
            ("open_cache_db", "codex_session_files",
             ACCOUNTING_TABLES + BARRIER_TABLES),
            ("open_conversations_db", "codex_conversation_source_files",
             CONVERSATION_TABLES + CONVERSATION_EXTRA)):
        conn = ns[opener]()
        try:
            present = [t for t in tables if conn.execute(
                "SELECT 1 FROM sqlite_master WHERE name=?", (t,)).fetchone()]
            # Some barrier tables are WITHOUT ROWID: take every column of every
            # row in a stable order instead of rowid order.
            out[opener] = {t: sorted((tuple(r) for r in conn.execute(
                f"SELECT * FROM {t}")), key=repr) for t in present}
            conn.row_factory = sqlite3.Row
            rows = [dict(r) for r in conn.execute(
                f"SELECT * FROM {cursor_table} ORDER BY path")]
            locations[opener] = [r.pop("container_path") for r in rows]
            # #789 D7: a rename moves the ctime, and a metadata-only change
            # refreshes that evidence by design; it is not content work.
            for r in rows:
                r.pop("source_ctime_ns", None)
            out[opener + ":cursors"] = rows
            out[opener + ":seq"] = conn.execute(
                "SELECT value FROM cache_meta "
                "WHERE key='codex_physical_mutation_seq'").fetchall()
        finally:
            conn.close()
    return out, locations


def _place(path, records, compressed):
    write_rollout(path, records)
    if compressed:
        _compress(path)
        return path.with_name(path.name + ".zst")
    return path


@pytest.mark.parametrize("direction", ["archive"])
@pytest.mark.parametrize("compressed", [True], ids=["zstd"])
def test_location_adoption_changes_only_container_path(env, compressed, direction):
    """#970 A3/G6: a same-volume archive or unarchive move is not content
    work. Routed as a transition or a replacement it would delete and
    re-insert history, bump the incarnation or churn the ledgers and the
    publication barrier; it must change only the accepted location, in
    both stores."""
    ns, provider, day = env
    archive = provider / "archived_sessions"
    archive.mkdir()
    write_rollout(day / _name(9), token_records(1, session_id="keep"))
    start = day if direction == "archive" else archive
    container = _place(start / _name(1), _quota_records(SHARED), compressed)
    _sync_both(ns)
    _sync_both(ns)
    before, locations = _full_state(ns)
    dest = (archive if direction == "archive" else day) / container.name
    os.rename(container, dest)
    _sync_both(ns)
    after, moved = _full_state(ns)
    assert after == before
    logical = day / _name(1)
    expected = None if dest == logical else str(dest)
    for opener in ("open_cache_db", "open_conversations_db"):
        index = [r["path"] for r in after[opener + ":cursors"]].index(str(logical))
        assert locations[opener][index] == (
            None if container == logical else str(container))
        assert moved[opener][index] == expected
    assert _cursor(ns, logical)["container_state"] == "accepted"


@pytest.mark.parametrize("compressed", [True], ids=["zstd"])
def test_relocation_with_new_inode_is_verified_not_reset(env, compressed):
    """#970 A3/SR-03: a cross-volume move (copy plus delete, so a new inode)
    must go through verification. Read as a plain replacement it would reset
    the rollout to byte zero, delete and re-insert its rows and bump the
    incarnation."""
    import shutil
    ns, provider, day = env
    archive = provider / "archived_sessions"
    archive.mkdir()
    write_rollout(day / _name(9), token_records(1, session_id="keep"))
    container = _place(day / _name(1), _quota_records(SHARED), compressed)
    _sync_both(ns)
    logical = day / _name(1)
    incarnation = _incarnation(ns, logical)
    before = _state(ns)
    dest = archive / container.name
    shutil.copy2(container, dest)
    container.unlink()
    _sync_both(ns)
    assert _cursor(ns, logical)["container_state"] == "pending"
    _drain(ns)
    cursor = _cursor(ns, logical)
    assert cursor["container_state"] == "accepted", cursor["container_state_reason"]
    assert cursor["container_path"] == str(dest)
    assert _incarnation(ns, logical) == incarnation
    assert _state(ns) == before


def test_verified_zstd_to_plain_archive_adoption_records_path(env):
    """#970 SR-05/G7: the verifier used to write container_path only for zstd,
    erasing a plain archive location; the next pass would then misread the
    archived container's position and re-route it forever."""
    ns, provider, day = env
    archive = provider / "archived_sessions"
    archive.mkdir()
    write_rollout(day / _name(9), token_records(1, session_id="keep"))
    zst = _place(day / _name(1), _quota_records(SHARED), True)
    logical = day / _name(1)
    _sync_both(ns)
    before = _state(ns)
    data = zst.read_bytes()
    backend = rc.resolve_zstd_backend()
    (archive / logical.name).write_bytes(backend.module.decompress(data))
    zst.unlink()
    _sync_both(ns)
    _drain(ns)
    for opener, table in (("open_cache_db", "codex_session_files"),
                          ("open_conversations_db",
                           "codex_conversation_source_files")):
        conn = ns[opener]()
        try:
            row = conn.execute(
                f"SELECT container_kind, container_path, container_state "
                f"FROM {table} WHERE path=?", (str(logical),)).fetchone()
        finally:
            conn.close()
        assert tuple(row) == (rc.PLAIN, str(archive / logical.name), "accepted")
    assert _state(ns) == before
    # The recorded location makes the next pass quiet: no new transition.
    _sync_both(ns)
    assert _cursor(ns, logical)["container_state"] == "accepted"
    assert _state(ns) == before


def test_move_racing_walk_adopts_or_retries(env, monkeypatch):
    """#970 spec 6: a move landing between the walk's selection and its write
    must never record a location the container no longer has (the next pass
    would then route a phantom move); it retries and converges."""
    ns, provider, day = env
    archive = provider / "archived_sessions"
    archive.mkdir()
    write_rollout(day / _name(9), token_records(1, session_id="keep"))
    logical = _place(day / _name(1), _quota_records(SHARED), False)
    _sync_both(ns)
    before, _ = _full_state(ns)
    dest = archive / logical.name
    os.rename(logical, dest)
    cache_mod = sys.modules["_cctally_cache"]
    raced = []

    def move_back(table, path):
        if not raced:
            raced.append(table)
            os.rename(dest, logical)

    monkeypatch.setattr(cache_mod, "_CODEX_LOCATION_ADOPT_HOOK", move_back)
    _sync_both(ns)
    assert raced
    after, locations = _full_state(ns)
    assert after == before
    assert locations["open_cache_db"] == [None, None]   # nothing phantom recorded
    monkeypatch.setattr(cache_mod, "_CODEX_LOCATION_ADOPT_HOOK", None)
    os.rename(logical, dest)
    _sync_both(ns)
    after, locations = _full_state(ns)
    assert after == before
    for opener in ("open_cache_db", "open_conversations_db"):
        assert str(dest) in locations[opener]


@pytest.mark.parametrize("compressed", [True], ids=["zstd"])
def test_unchanged_second_pass_is_quiet(env, monkeypatch, compressed):
    """#970 A8: after an archive move is adopted, the next pass must be
    quiet — no write, no decode — or every hook would redo the move."""
    ns, provider, day = env
    archive = provider / "archived_sessions"
    archive.mkdir()
    write_rollout(day / _name(9), token_records(1, session_id="keep"))
    container = _place(day / _name(1), _quota_records(SHARED), compressed)
    _sync_both(ns)
    os.rename(container, archive / container.name)
    _sync_both(ns)
    adopted = _full_state(ns)
    calls = {"n": 0}
    real = rc.resolve_zstd_backend

    def counting():
        calls["n"] += 1
        return real()

    monkeypatch.setattr(sys.modules["_lib_codex_rollout_container"],
                        "resolve_zstd_backend", counting)
    _sync_both(ns)
    assert calls["n"] == 0
    assert _full_state(ns) == adopted


# ── #1090: retention-aware legacy equivalence (conversations side) ─────────

#: A cutoff every fixture row precedes (they are stamped 2026-07-20).
RETENTION_CUTOFF = "2026-08-01T00:00:00Z"
RETENTION_NOW = dt.datetime(2026, 11, 13, 12, 0, tzinfo=dt.timezone.utc)
RETRY_PREFIX = "codex_legacy_retry:v1:"


def _session(i):
    return f"0199aaaa-bbbb-7ccc-8ddd-eeeeffff1{i:03d}"


def _conv_cursor(ns, path):
    conv = ns["open_conversations_db"]()
    try:
        conv.row_factory = sqlite3.Row
        return dict(conv.execute(
            "SELECT * FROM codex_conversation_source_files WHERE path=?",
            (str(path),)).fetchone())
    finally:
        conv.close()


def _conv_keys(ns, path):
    conv = ns["open_conversations_db"]()
    try:
        return sorted({r[0] for r in conv.execute(
            "SELECT conversation_key FROM codex_conversation_events "
            "WHERE source_path=? AND conversation_key IS NOT NULL",
            (str(path),))})
    finally:
        conv.close()


def _retry_record(ns, path):
    conv = ns["open_conversations_db"]()
    try:
        row = conv.execute("SELECT value FROM cache_meta WHERE key=?",
                           (RETRY_PREFIX + str(path),)).fetchone()
    finally:
        conv.close()
    return None if row is None else json.loads(row[0])


def _retention_delete_key(key, cutoff=RETENTION_CUTOFF):
    """The real paced deletion of one Codex conversation key."""
    import _cctally_core
    retention = importlib.import_module("_lib_conversation_retention")
    conn = retention.open_deletion_connection(_cctally_core.CONVERSATIONS_DB_PATH)
    try:
        result = retention.delete_group(
            conn, retention.ExpiredGroup("codex", False, key),
            now_utc=RETENTION_NOW, cutoff_iso=cutoff)
    finally:
        conn.close()
    assert result.outcome == "ok", result
    return result


def _alter_first_event(ns, path):
    conv = ns["open_conversations_db"]()
    try:
        cur = conv.execute(
            "UPDATE codex_conversation_events SET payload_json=payload_json||' ' "
            "WHERE id=(SELECT MIN(id) FROM codex_conversation_events "
            "WHERE source_path=?)", (str(path),))
        assert cur.rowcount == 1
        conv.commit()
    finally:
        conv.close()


def test_pruned_proven_legacy_cursor_verifies_and_differing_control_stays_rejected(env):
    """#1090 T1 (A1, A2): a legacy conversations cursor whose only key the
    real `delete_group` removed under a cutoff its rows precede verifies,
    while a cursor with one genuinely differing retained event stays
    rejected. Detects the defect: a pruned rollout stays unverified forever,
    and its converse, a retained difference being adopted."""
    ns, _provider, day = env
    pruned, control = day / _name(1), day / _name(2)
    write_rollout(pruned, conversation_records(2, session_id=_session(1), label="p"))
    write_rollout(control, conversation_records(2, session_id=_session(2), label="c"))
    _sync_both(ns)
    _drop_anchors(ns)
    [key] = _conv_keys(ns, pruned)
    _retention_delete_key(key)
    assert _conv_keys(ns, pruned) == []
    _alter_first_event(ns, control)
    _compress(pruned)
    _compress(control)
    _sync_both(ns)
    assert _conv_cursor(ns, pruned)["container_state"] == "pending"
    _drain(ns)
    a, b = _conv_cursor(ns, pruned), _conv_cursor(ns, control)
    assert (a["container_state"], a["container_state_reason"]) == ("accepted", None)
    assert (b["container_state"], b["container_state_reason"]) == (
        "unverified", "legacy-inequivalent")
    assert _conv_keys(ns, pruned) == [], "no row is recreated at adoption"
    assert _retry_record(ns, pruned) is None
    record = _retry_record(ns, control)
    assert record is not None and record["keys"] == _conv_keys(ns, control)
    assert record["fp"] == b["pending_container_fingerprint"]


def _retention_lib():
    return importlib.import_module("_lib_conversation_retention")


def _with_conv(ns, action):
    conv = ns["open_conversations_db"]()
    try:
        result = action(conv)
        conv.commit()
        return result
    finally:
        conv.close()


def _set_proof(ns, cutoff):
    _with_conv(ns, lambda c: _retention_lib()._merge_applied_cutoff(c, cutoff))


def _prune_key(ns, key):
    """Retention's own deletion kernel for one key (unpaced; proof is set
    separately so each case controls it)."""
    _with_conv(ns, lambda c: _retention_lib()._delete_codex_conversation(c, key))


def _prune_null_path(ns, path):
    _with_conv(ns, lambda c: _retention_lib()._delete_codex_null_path(c, str(path)))


def _root_key(ns, path):
    return _conv_cursor(ns, path)["source_root_key"]


FOREIGN = "/elsewhere/rollout-foreign.jsonl"


def _insert_foreign_event(ns, key, root, *, line_offset=0):
    _with_conv(ns, lambda c: c.execute(
        "INSERT INTO codex_conversation_events (source_path, line_offset, "
        "source_root_key, conversation_key, timestamp_utc, record_type, "
        "payload_json) VALUES (?, ?, ?, ?, '2026-07-20T10:00:00Z', "
        "'event_msg', '{}')", (FOREIGN, line_offset, root, key)))


def _insert_foreign_message(ns, key, root):
    _with_conv(ns, lambda c: c.execute(
        "INSERT INTO codex_conversation_messages (conversation_key, "
        "source_root_key, source_path, line_offset, timestamp_utc, kind, "
        "record_family, content_digest, content_len) VALUES "
        "(?, ?, ?, 0, '2026-07-20T10:00:00Z', 'user', 'message', 'd', 0)",
        (key, root, FOREIGN)))


def _newest_stamp(ns, key):
    def read(conn):
        return max(v for (v,) in conn.execute(
            "SELECT MAX(timestamp_utc) FROM codex_conversation_events "
            "WHERE conversation_key=? UNION ALL SELECT MAX(timestamp_utc) "
            "FROM codex_conversation_messages WHERE conversation_key=?",
            (key, key)) if v is not None)
    return _with_conv(ns, read)


def _null_lead():
    """Two identity-less physical events ahead of the first session_meta."""
    return [{"timestamp": "2026-07-20T09:59:5%d.000Z" % i, "type": "event_msg",
             "payload": {"type": "task_started", "seq": i}} for i in (1, 2)]


def _undated(records):
    return [{k: v for k, v in r.items() if k != "timestamp"} for r in records]


def _null_events(ns, path):
    return _with_conv(ns, lambda c: c.execute(
        "SELECT COUNT(*) FROM codex_conversation_events "
        "WHERE conversation_key IS NULL AND source_path=?",
        (str(path),)).fetchone()[0])


#: case -> (files, expected (state, reason)). Files: "target" plus optional
#: "sibling"; each a records list.
def _t2_files(case):
    one = conversation_records(2, session_id=_session(1), label="t")
    two = one + conversation_records(1, session_id=_session(2), label="u")
    if case in ("mixed-differing", "mixed-matching"):
        return {"target": two}
    if case in ("derived-null-message", "null-group-per-path"):
        files = {"target": _null_lead() + one}
        if case == "null-group-per-path":
            files["sibling"] = _null_lead() + conversation_records(
                1, session_id=_session(3), label="s")
        return files
    if case == "sibling-path":
        return {"target": one, "sibling": conversation_records(
            1, session_id=_session(1), label="s")}
    if case == "all-null-timestamps":
        return {"target": _undated(one)}
    if case == "text-order-spelling":
        records = [dict(r) for r in one]
        records[-1]["timestamp"] = "2026-07-20T10:00:14.500Z"
        return {"target": records}
    return {"target": one}


T2_CASES = {
    "mixed-differing": ("unverified", "legacy-inequivalent"),
    "mixed-matching": ("accepted", None),
    "derived-null-message": ("unverified", "legacy-inequivalent"),
    "events-elsewhere": ("unverified", "legacy-inequivalent"),
    "messages-elsewhere": ("unverified", "legacy-inequivalent"),
    "sibling-path": ("unverified", "legacy-inequivalent"),
    "null-group-per-path": ("accepted", None),
    "all-null-timestamps": ("unverified", "legacy-inequivalent"),
    "newest-equals-cutoff": ("unverified", "legacy-inequivalent"),
    "text-order-spelling": ("accepted", None),
    "stamp-only": ("unverified", "legacy-inequivalent"),
    "retention-off-history": ("accepted", None),
}


def _t2_mutate(ns, monkeypatch, case, target, sibling):
    """Retention's effect on the store, the proof, and the case's twist."""
    keys = _conv_keys(ns, target)
    key = keys[0]
    root = _root_key(ns, target)
    proof = RETENTION_CUTOFF
    if case in ("mixed-differing", "mixed-matching"):
        assert len(keys) == 2
        first = min(keys, key=lambda k: _with_conv(ns, lambda c: c.execute(
            "SELECT MIN(line_offset) FROM codex_conversation_events "
            "WHERE conversation_key=?", (k,)).fetchone()[0]))
        _prune_key(ns, first)
        if case == "mixed-differing":
            _alter_first_event(ns, target)
    elif case in ("derived-null-message", "null-group-per-path"):
        assert _null_events(ns, target) == 2
        _prune_null_path(ns, target)
        if case == "null-group-per-path":
            assert _null_events(ns, sibling) == 2
        else:
            cache = sys.modules["_cctally_cache"]
            real = cache._codex_prefix_facts

            def with_null_message(*args, **kwargs):
                facts = real(*args, **kwargs)
                stray = (-1, None) + facts.messages[0][2:]
                return facts._replace(messages=sorted(facts.messages + [stray]))

            monkeypatch.setattr(cache, "_codex_prefix_facts", with_null_message)
    elif case == "sibling-path":
        _with_conv(ns, lambda c: (
            c.execute("DELETE FROM codex_conversation_messages "
                      "WHERE source_path=?", (str(target),)),
            c.execute("DELETE FROM codex_conversation_events "
                      "WHERE source_path=?", (str(target),))))
        assert _conv_keys(ns, sibling) == [key]
    else:
        if case == "newest-equals-cutoff":
            proof = _newest_stamp(ns, key)
        elif case == "text-order-spelling":
            newest = _newest_stamp(ns, key)
            assert newest == "2026-07-20T10:00:14.500000Z", newest
            proof = "2026-07-20T10:00:14Z"   # chronologically earlier
        _prune_key(ns, key)
        if case == "events-elsewhere":
            _insert_foreign_event(ns, key, root)
        elif case == "messages-elsewhere":
            _insert_foreign_message(ns, key, root)
    if case == "stamp-only":
        _with_conv(ns, lambda c: _retention_lib()._stamp_retention_prune(
            c, RETENTION_NOW))
    else:
        _set_proof(ns, proof)
    if case == "retention-off-history":
        import _cctally_core
        import _retention_fixtures as rfx
        rfx.write_retention(pathlib.Path(_cctally_core.APP_DIR), 0)


@pytest.mark.parametrize("case", ['mixed-matching', 'messages-elsewhere'])
def test_retention_absent_group_boundaries(env, monkeypatch, case):
    """#1090 T2: one builder, one case per §6 T2 bullet. Detects false
    acceptance (a group present anywhere, an unproven or undated group, a
    NULL group with a derived NULL-key message) and the likely false
    rejection (a mixed file whose exempt group sits beside a matching
    retained one; SQLite text order of timestamp spellings; proof kept with
    retention off)."""
    ns, _provider, day = env
    files = _t2_files(case)
    target = day / _name(1)
    sibling = day / _name(2) if "sibling" in files else None
    write_rollout(target, files["target"])
    if sibling is not None:
        write_rollout(sibling, files["sibling"])
    _sync_both(ns)
    _drop_anchors(ns)
    _compress(target)
    _sync_both(ns)
    assert _conv_cursor(ns, target)["container_state"] == "pending"
    derived_keys = _conv_keys(ns, target)
    _t2_mutate(ns, monkeypatch, case, target, sibling)
    _drain(ns)
    cursor = _conv_cursor(ns, target)
    assert (cursor["container_state"],
            cursor["container_state_reason"]) == T2_CASES[case], case
    record = _retry_record(ns, target)
    if T2_CASES[case][0] == "accepted":
        assert record is None
        return
    assert record["fp"] == cursor["pending_container_fingerprint"]
    if case == "all-null-timestamps":
        assert record["permanent"] is True, record
    if case in ("newest-equals-cutoff", "stamp-only"):
        assert record["permanent"] is False
        assert record["threshold"] == "2026-07-20T10:00:14Z", record
    if case in ("events-elsewhere", "messages-elsewhere", "sibling-path"):
        # The group still has rows elsewhere: its deletion could matter.
        assert record["keys"] == derived_keys, record
        assert record["threshold"] is None and record["permanent"] is False
    if case == "mixed-differing":
        assert record["keys"] == _conv_keys(ns, target), record
    if case == "derived-null-message":
        # The NULL group can never qualify; the retained key stays a
        # dependency and the path no longer holds NULL-key events.
        assert record["permanent"] is True and record["nullGroup"] is False
        assert record["keys"] == derived_keys, record


def _legacy_single(env, *, label="t"):
    ns, _provider, day = env
    path = day / _name(1)
    write_rollout(path, conversation_records(2, session_id=_session(1),
                                             label=label))
    _sync_both(ns)
    _drop_anchors(ns)
    _compress(path)
    _sync_both(ns)
    assert _conv_cursor(ns, path)["container_state"] == "pending"
    [key] = _conv_keys(ns, path)
    return ns, path, key


def _race_seam(monkeypatch, mutate):
    """Run `mutate(n)` after the n-th conversations-side preparation."""
    cache = sys.modules["_cctally_cache"]
    real = cache._verify_codex_container
    calls = []

    def seam(conn, table, snap, selected):
        verdict = real(conn, table, snap, selected)
        if table == "codex_conversation_source_files":
            calls.append(verdict.outcome)
            mutate(len(calls))
        return verdict

    monkeypatch.setattr(cache, "_verify_codex_container", seam)
    return calls


def test_deletion_between_prepare_and_apply_ends_in_adoption(env, monkeypatch):
    """#1090 T5 race (§5.5): a deletion that lands after preparation turns
    the prepared rejection into equality; application sees the change,
    writes nothing and re-prepares, and the row adopts. Detects a stale
    rejection committed against a changed store."""
    ns, path, key = _legacy_single(env)
    _set_proof(ns, RETENTION_CUTOFF)
    _alter_first_event(ns, path)

    def mutate(n):
        if n == 1:
            _prune_key(ns, key)

    calls = _race_seam(monkeypatch, mutate)
    result = _drain(ns)
    assert calls == ["unverified", "adopt"]
    cursor = _conv_cursor(ns, path)
    assert (cursor["container_state"], cursor["container_state_reason"]) == (
        "accepted", None)
    assert result.retried >= 1 and _retry_record(ns, path) is None


# ── #1090 T5: the re-arm evaluator and its two entrances (§5.4) ────────────

ENTRANCES = ["pass", "drain"]
REARM = "_reevaluate_codex_legacy_rejections"


def _rearm_spy(monkeypatch):
    """Record every evaluator call: (re-armed, writes it made, rows after).

    `writes` is the connection's `total_changes` delta across the call, so an
    unchanged state is observable at either entrance."""
    cache = sys.modules["_cctally_cache"]
    real = getattr(cache, REARM, None)
    calls = []
    if real is None:                       # RED on a tree without it
        return calls

    def spy(conn):
        before = conn.total_changes
        rearmed = real(conn)
        rows = {r[0]: tuple(r[1:]) for r in conn.execute(
            "SELECT path, container_state, container_state_reason, "
            "pending_container_fingerprint FROM codex_conversation_source_files")}
        calls.append((rearmed, conn.total_changes - before, rows))
        return rearmed

    monkeypatch.setattr(cache, REARM, spy)
    return calls


def _enter(ns, entrance):
    """One evaluator entrance: a full conversation pass, or a drain run."""
    if entrance == "pass":
        conv = ns["open_conversations_db"]()
        try:
            return ns["sync_codex_conversations"](conv, maintenance="caller")
        finally:
            conv.close()
    return _drain(ns)


def _state_of(ns, path):
    cursor = _conv_cursor(ns, path)
    return (cursor["container_state"], cursor["container_state_reason"])


def _sibling_dependency(env):
    """A legacy target whose only key K still has rows on a sibling path S:
    rejected, with a non-permanent record whose dependency is K."""
    ns, _provider, day = env
    target, sibling = day / _name(1), day / _name(2)
    write_rollout(target, conversation_records(2, session_id=_session(1),
                                               label="t"))
    write_rollout(sibling, conversation_records(2, session_id=_session(1),
                                                label="s"))
    _sync_both(ns)
    _drop_anchors(ns)
    _compress(target)
    _sync_both(ns)
    [key] = _conv_keys(ns, target)
    assert _conv_keys(ns, sibling) == [key]
    _with_conv(ns, lambda c: (
        c.execute("DELETE FROM codex_conversation_messages WHERE source_path=?",
                  (str(target),)),
        c.execute("DELETE FROM codex_conversation_events WHERE source_path=?",
                  (str(target),))))
    _set_proof(ns, RETENTION_CUTOFF)
    _drain(ns)
    assert _state_of(ns, target) == ("unverified", "legacy-inequivalent")
    record = _retry_record(ns, target)
    assert record["keys"] == [key] and record["permanent"] is False, record
    assert record["threshold"] is None and record["cacheHeld"] is False
    return ns, target, sibling, key


@pytest.mark.parametrize("entrance", ENTRANCES)
def test_unchanged_state_writes_nothing(env, monkeypatch, entrance):
    """#1090 T5 (§5.4 invariants): with a valid non-permanent record whose
    dependency still has rows and no other trigger, the evaluator writes
    nothing (`total_changes` unchanged) and the row stays rejected. Detects
    a retry without relevant progress, or a write on every pass."""
    ns, target, _sibling, _key = _sibling_dependency(env)
    record = _retry_record(ns, target)
    calls = _rearm_spy(monkeypatch)
    _enter(ns, entrance)
    assert calls and all(n == 0 and w == 0 for n, w, _rows in calls), calls
    assert _state_of(ns, target) == ("unverified", "legacy-inequivalent")
    assert _retry_record(ns, target) == record


# ── #1090 T5: the cache-held gate (§5.2, revision 3) ───────────────────────
