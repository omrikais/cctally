"""#968 T1 + T7 transitions: verified compression is invisible; changes are not."""
from __future__ import annotations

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


def _sync(ns, *, quota_reconcile="auto"):
    conn = ns["open_cache_db"]()
    try:
        ns["sync_codex_cache"](conn, quota_reconcile=quota_reconcile)
    finally:
        conn.close()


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
    return snap, cursors, seq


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
        _sync(ns, quota_reconcile="defer")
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
    _sync(ns, quota_reconcile="defer")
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
        _sync(ns, quota_reconcile="defer")
    finally:
        sys.modules["_lib_codex_rollout_container"].resolve_zstd_backend = real
    assert calls["n"] == 0                         # unchanged fingerprint: no decode
    assert _state(ns) == before


SHARED = "0199aaaa-bbbb-7ccc-8ddd-eeeeffff0199"


def _drop_anchors(ns) -> None:
    """Make every cursor a legacy (pre-#968, unanchored) row."""
    conn = ns["open_cache_db"]()
    try:
        conn.execute("UPDATE codex_session_files SET content_anchor=NULL, "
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
    _sync(ns)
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
    _sync(ns)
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
    _sync(ns)
    mutated = _mutate_same_length(path.read_bytes())
    path.with_name(path.name + ".zst").write_bytes(zstd_bytes(mutated))
    path.unlink()
    before = _entries(ns, path)
    _sync(ns)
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
    _sync(ns)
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
    _sync(ns)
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
    _sync(ns)
    incarnation = _incarnation(ns, path)
    shorter = day / "shorter.tmp"
    write_rollout(shorter, token_records(2, session_id="s1"))
    path.with_name(path.name + ".zst").write_bytes(zstd_bytes(shorter.read_bytes()))
    shorter.unlink()
    path.unlink()
    _sync(ns)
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
    _sync(ns)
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
    _sync(ns)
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
    _sync(ns)
    _compress(path)
    _sync(ns)
    return ns, path


@pytest.mark.parametrize("failure", ["decode-error"])
def test_inconclusive_container_stays_retryable(env, monkeypatch, failure):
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
    assert result.pending == 1
    assert _cursor(ns, path)["container_state"] == "pending"
    assert _state(ns) == before


def test_verification_preparation_holds_no_writer_lock(env, monkeypatch):
    ns, _path = _pending_conversation(env)
    cache = sys.modules["_cctally_cache"]
    real = cache._verify_codex_container
    observed = []

    def prepare(conn, table, snap, selected):
        assert not conn.in_transaction
        token = cache._cache_store_locks()
        assert token is not None
        cache._release_cache_store_locks(token)
        observed.append(table)
        return real(conn, table, snap, selected)

    monkeypatch.setattr(cache, "_verify_codex_container", prepare)
    assert _drain(ns).adopted == 1
    assert observed == ["codex_session_files"]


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


def test_torn_suffix_adoption_is_safe_before_second_admission(
        env, monkeypatch):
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
    _sync(ns)
    before = _state(ns)
    incarnation = _incarnation(ns, path)
    (provider / "auth.json").write_text(_auth_json("acct-b", "b@example.com"))
    target = path.with_name(path.name + ".zst")
    target.write_bytes(zstd_bytes(complete))
    path.unlink()
    _sync(ns)
    cache = sys.modules["_cctally_cache"]
    import _lib_codex_drain_admission as adm
    table = "codex_session_files"
    # The real executor of one identity.
    conn = ns["open_cache_db"]()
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
            _sync(ns)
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
    assert len(_entries(ns, path)) == 1
    assert _incarnation(ns, path) == incarnation + 1


# ── #970 spec 5.5: location-only adoption and relocation verification ─────
BARRIER_TABLES = (
    "codex_barrier_membership", "codex_barrier_targets",
    "codex_barrier_population", "codex_barrier_entry_threads",
    "codex_barrier_certificates", "codex_barrier_repairs", "codex_prune_debt",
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
    plus the container_path column on its own."""
    conn = ns["open_cache_db"]()
    try:
        # Some barrier tables are WITHOUT ROWID: take every column of every
        # row in a stable order instead of rowid order.
        state = {t: sorted((tuple(r) for r in conn.execute(
            f"SELECT * FROM {t}")), key=repr)
            for t in ACCOUNTING_TABLES + BARRIER_TABLES if conn.execute(
                "SELECT 1 FROM sqlite_master WHERE name=?", (t,)).fetchone()}
        state["seq"] = conn.execute(
            "SELECT value FROM cache_meta "
            "WHERE key='codex_physical_mutation_seq'").fetchall()
        conn.row_factory = sqlite3.Row
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM codex_session_files ORDER BY path")]
    finally:
        conn.close()
    locations = [r.pop("container_path") for r in rows]
    # #789 D7: a rename moves the ctime, and a metadata-only change refreshes
    # that evidence by design; it is not content work.
    for r in rows:
        r.pop("source_ctime_ns", None)
    state["cursors"] = rows
    return state, locations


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
    publication barrier; it must change only the accepted location."""
    ns, provider, day = env
    archive = provider / "archived_sessions"
    archive.mkdir()
    write_rollout(day / _name(9), token_records(1, session_id="keep"))
    start = day if direction == "archive" else archive
    container = _place(start / _name(1), _quota_records(SHARED), compressed)
    _sync(ns)
    _sync(ns)
    before, locations = _full_state(ns)
    dest = (archive if direction == "archive" else day) / container.name
    os.rename(container, dest)
    _sync(ns)
    after, moved = _full_state(ns)
    assert after == before
    logical = day / _name(1)
    expected = None if dest == logical else str(dest)
    index = [r["path"] for r in after["cursors"]].index(str(logical))
    assert locations[index] == (
        None if container == logical else str(container))
    assert moved[index] == expected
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
    _sync(ns)
    logical = day / _name(1)
    incarnation = _incarnation(ns, logical)
    before = _state(ns)
    dest = archive / container.name
    shutil.copy2(container, dest)
    container.unlink()
    _sync(ns)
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
    _sync(ns)
    before = _state(ns)
    data = zst.read_bytes()
    backend = rc.resolve_zstd_backend()
    (archive / logical.name).write_bytes(backend.module.decompress(data))
    zst.unlink()
    _sync(ns)
    _drain(ns)
    cursor = _cursor(ns, logical)
    assert (cursor["container_kind"], cursor["container_path"],
            cursor["container_state"]) == (
        rc.PLAIN, str(archive / logical.name), "accepted")
    assert _state(ns) == before
    # The recorded location makes the next pass quiet: no new transition.
    _sync(ns)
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
    _sync(ns)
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
    _sync(ns)
    assert raced
    after, locations = _full_state(ns)
    assert after == before
    assert locations == [None, None]   # nothing phantom recorded
    monkeypatch.setattr(cache_mod, "_CODEX_LOCATION_ADOPT_HOOK", None)
    os.rename(logical, dest)
    _sync(ns)
    after, locations = _full_state(ns)
    assert after == before
    assert str(dest) in locations


@pytest.mark.parametrize("compressed", [True], ids=["zstd"])
def test_unchanged_second_pass_is_quiet(env, monkeypatch, compressed):
    """#970 A8: after an archive move is adopted, the next pass must be
    quiet — no write, no decode — or every hook would redo the move."""
    ns, provider, day = env
    archive = provider / "archived_sessions"
    archive.mkdir()
    write_rollout(day / _name(9), token_records(1, session_id="keep"))
    container = _place(day / _name(1), _quota_records(SHARED), compressed)
    _sync(ns)
    os.rename(container, archive / container.name)
    _sync(ns)
    adopted = _full_state(ns)
    calls = {"n": 0}
    real = rc.resolve_zstd_backend

    def counting():
        calls["n"] += 1
        return real()

    monkeypatch.setattr(sys.modules["_lib_codex_rollout_container"],
                        "resolve_zstd_backend", counting)
    _sync(ns)
    assert calls["n"] == 0
    assert _full_state(ns) == adopted
