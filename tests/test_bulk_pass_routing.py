"""#1157 spec §3.2-§3.4 (§6 tests 2 and 4): bulk passes run in a real child.

Each operation runs once through a real hidden `_bulk-pass` child (the real
``bin/`` build, the real coordinator and admission point) and once inline, on
matched small stores over the same source trees, and the committed facts and
the parent-visible results are compared. A wrong child would silently commit
different transcript or accounting rows than the in-process pass it replaces,
drop the forced retention visit's records after a from-zero replay, or leave
an owed derivation on a dashboard thread.

All stores, trees and children live under ``tmp_path``; a launch that is not
expected is refused by a launcher that raises.
"""
from __future__ import annotations

import dataclasses
import datetime as dt
import json
import pathlib
import sys
import time

import pytest

from conftest import redirect_paths
from test_901_sync_transactions import (  # noqa: F401
    BASE, Env, _claude_line, _no_detached_drains)
from _codex_zstd_fixtures import snapshot_tables

BIN_DIR = pathlib.Path(__file__).resolve().parent.parent / "bin"
if str(BIN_DIR) not in sys.path:
    sys.path.insert(0, str(BIN_DIR))

import _lib_bulk_pass as bp  # noqa: E402
import _lib_child_admission as ca  # noqa: E402

BUILD = bp.build_identity(bp.BIN_DIR)
_SKIP_COLUMNS = ("id", "last_ingested_at", "mutation_seq", "ingested_at",
                 "created_at", "updated_at")


@dataclasses.dataclass
class Routing:
    env: Env
    coord: object
    mp: object
    tmp: pathlib.Path

    def activate(self, name: str) -> None:
        redirect_paths(self.env.ns, self.mp, self.tmp / name)

    def config(self, name: str, payload: dict) -> None:
        path = self.tmp / name / ".local" / "share" / "cctally" / "config.json"
        path.write_text(json.dumps(payload))


@pytest.fixture
def routing(tmp_path, monkeypatch):
    env = Env(tmp_path, monkeypatch)
    monkeypatch.setenv("CCTALLY_DISABLE_UPDATE_CHECK", "1")
    monkeypatch.setenv("CCTALLY_DISABLE_TELEMETRY", "1")
    adm = ca.ChildAdmission(enabled=True, claim_s=0.2, ticket_ttl_s=5.0)
    monkeypatch.setattr(ca, "_ADMISSION", adm)
    coord = bp.BulkCoordinator(admission=adm, build=BUILD, bin_dir=bp.BIN_DIR)
    monkeypatch.setattr(bp, "_COORDINATOR", coord)
    import _lib_bulk_operations
    import _lib_tick_stats
    import _lib_write_io
    _lib_tick_stats.reset_for_tests()
    _lib_write_io.reset_for_tests()
    env.ops = _lib_bulk_operations
    yield Routing(env, coord, monkeypatch, tmp_path)
    coord.shutdown_fence(10)
    adm.close()


def _facts(conn, tables):
    return {table: sorted(rows) for table, rows in snapshot_tables(
        conn, tables, exclude_columns=_SKIP_COLUMNS).items()}


def _accounting(env):
    conn = env.ns["open_cache_db"]()
    try:
        env.cache.sync_codex_cache(conn)
    finally:
        conn.close()


_ACCOUNTING_TABLES = ("codex_session_entries", "codex_session_files")
_CODEX_TRANSCRIPT_TABLES = ("codex_conversation_events",
                            "codex_conversation_messages",
                            "codex_conversation_source_files")


def test_the_codex_accounting_child_commits_the_inline_facts(routing):
    """A bulk Codex accounting walk run by a real child commits the same
    accounting rows and cursors, and hands back the same stats, as the inline
    walk; the waiting thread learns the child's actual CPU and its change
    evidence, and the lifecycle record names the operation. Detects a child
    that walks a different scope, loses its stats, or whose writes are
    invisible to change detection."""
    env = routing.env
    env.rollout("a", "c-a", 3)
    env.rollout("b", "c-b", 2)
    routing.activate("inline")
    conn = env.ns["open_cache_db"]()
    try:
        inline = env.cache.sync_codex_cache(conn)
        expected = _facts(conn, _ACCOUNTING_TABLES)
    finally:
        conn.close()
    routing.activate("child")
    import _lib_bulk_predicate
    routing.mp.setattr(_lib_bulk_predicate, "BULK_PASS_MIN_BYTES", 1)
    conn = env.ns["open_cache_db"]()
    try:
        routed = env.ops.dispatch(conn, "codex-accounting",
                                  args={"role": "holder"})
        actual = _facts(conn, _ACCOUNTING_TABLES)
    finally:
        conn.close()
    assert routed is not None and routed.reason == "estimate", routed
    assert not routed.failed and not routed.handed_off
    assert actual == expected
    for field in ("files_total", "files_processed", "rows_changed"):
        assert getattr(routed.stats, field) == getattr(inline, field), field
    assert routed.changes and routed.changes > 0
    assert routed.cpu_s > 0
    [row] = routing.coord.lifecycle()
    assert (row["operation"], row["outcome"]) == ("codex-accounting", "ok")
    # The full-size campaign's positive evidence (spec §5) reads why the pass
    # left the dashboard from this record; a missing reason makes a removal
    # arm unable to show the retirement-term admission.
    assert row["reason"] == "estimate", row


def test_a_non_bulk_pass_stays_in_process_without_a_child(routing):
    """A recurring full walk over a current store is not bulk: `dispatch`
    returns None, so the caller's in-process call runs and no child starts
    (the #901 control's MEMORY temp store stays the writer's). Detects a
    child spawned for every recurring no-op walk."""
    env = routing.env
    env.rollout("a", "c-a", 1)
    routing.activate("store")
    _accounting(env)
    conn = env.ns["open_cache_db"]()
    try:
        assert env.ops.dispatch(conn, "codex-accounting") is None
        assert conn.execute("PRAGMA temp_store").fetchone()[0] == 2
    finally:
        conn.close()
    assert routing.coord.lifecycle() == []


def _recent_start() -> int:
    now = dt.datetime.now(dt.timezone.utc)
    return int((now - BASE).total_seconds()) - 86400


def test_the_codex_conversation_child_replays_and_publishes_its_retention(
        routing):
    """A from-zero Codex conversation replay run by a real child commits the
    inline replay's transcript rows, and its forced retention visit (inside
    the child, after the replay commits) deletes the expired conversation and
    returns its operation records and charge ledger, which the parent
    publishes. Detects a replay that diverges from the inline one, or a
    forced visit whose records are lost with the child."""
    env = routing.env
    env.rollout("old", "c-old", 2)
    env.rollout("new", "c-new", 2, start=_recent_start())
    stores = {}
    for name in ("inline", "child"):
        routing.activate(name)
        routing.config(name, {"conversation": {"retention_days": 30}})
        _accounting(env)
        conn = env.ns["open_conversations_db"]()
        try:
            env.cache.sync_codex_conversations(conn)
            conn.execute(
                "INSERT OR REPLACE INTO cache_meta(key, value) VALUES (?, '1')",
                (env.cache.CODEX_CONVERSATION_REPLAY_FROM_ZERO_KEY,))
            conn.commit()
            routed = None
            if name == "inline":
                env.cache.sync_codex_conversations(conn)
            else:
                routed = env.ops.dispatch(conn, "codex-conversations")
            stores[name] = (routed, _facts(conn, _CODEX_TRANSCRIPT_TABLES),
                            conn.execute(
                                "SELECT COUNT(DISTINCT conversation_key) "
                                "FROM codex_conversation_messages"
                            ).fetchone()[0])
        finally:
            conn.close()
    routed, actual, conversations = stores["child"]
    assert routed is not None and routed.reason == "replay_from_zero", routed
    assert actual == stores["inline"][1]
    assert conversations == stores["inline"][2] == 1, (
        "the forced visit retires the expired conversation, as inline")
    import _lib_tick_stats
    import _lib_write_io
    phases = [record.phase for record in
              _lib_tick_stats.snapshot().maintenance_records]
    assert phases, "the child's forced visit records were not published"
    assert _lib_write_io.maintenance_ledger(), "no charge ledger published"
    # `/api/debug/backend` reads all three back: the lifecycle record, the
    # child's separate write stream, and the forced visit's ledger.
    dash = env.ns["_load_sibling"]("_cctally_dashboard")
    [row] = dash._debug_child_admission()["bulkPasses"]
    assert (row["operation"], row["outcome"]) == ("codex-conversations", "ok")
    write_io = dash._debug_write_io()
    [child] = write_io["children"]["recent"]
    assert child["label"] == "bulk-pass:codex-conversations", child
    assert write_io["maintenance"], "the forced visit's ledger is not served"


def test_the_claude_conversation_child_matches_the_inline_pass(routing):
    """A Claude conversation rebuild run by a real child commits as many
    transcript rows as the inline rebuild, through the child's own Claude
    directory. Detects a child resolving a different transcript tree or
    dropping the rebuild argument."""
    env = routing.env
    counts = {}
    for name in ("inline", "child"):
        routing.activate(name)
        projects = routing.tmp / name / ".claude" / "projects" / "p"
        projects.mkdir(parents=True)
        (projects / "s1.jsonl").write_text("".join(
            _claude_line("s1", n, f"text {n}") for n in range(5)))
        conn = env.ns["open_conversations_db"]()
        try:
            if name == "inline":
                stats = env.cache.sync_claude_conversations(conn, rebuild=True)
            else:
                routed = env.ops.dispatch(conn, "claude-conversations",
                                          rebuild=True)
                assert routed is not None and routed.reason == "rebuild_arg"
                stats = routed.stats
            counts[name] = (stats.files_processed, conn.execute(
                "SELECT COUNT(*) FROM conversation_messages").fetchone()[0])
        finally:
            conn.close()
    assert counts["child"] == counts["inline"] and counts["child"][1] == 5


def test_owed_derivations_run_in_the_child_never_on_a_dashboard_thread(
        routing):
    """Under the dashboard's suppression an ordinary open (the startup
    schema open, a default `StartupService.ensure("conversations")`, a
    `--no-sync` owner wake) leaves the Codex contract replay owed; the
    sync-mode schema writer's derivations-only child, reached through an
    owner wake, performs it. Detects the 135-second replay running on a
    dashboard thread, or an owed derivation no child ever performs."""
    env = routing.env
    env.rollout("d", "c-d", 1)
    routing.activate("store")
    _accounting(env)
    conn = env.ns["open_conversations_db"]()
    env.cache.sync_codex_conversations(conn)
    conn.execute("INSERT OR REPLACE INTO cache_meta(key, value) "
                 "VALUES ('codex_conversation_contract_version', 'stale')")
    conn.commit()
    conn.close()
    previous = env.cache.conversation_derivations_suppressed()
    env.cache.set_conversation_derivations_suppressed(True)
    try:
        dash = env.ns["_load_sibling"]("_cctally_dashboard")
        import _cctally_store_access
        routing.mp.setattr(dash, "_SCHEMA_WAKE_RUN_DERIVATIONS", False)
        routing.mp.setattr(dash, "_SCHEMA_WAKE_DERIVATIONS_CHILD", False)
        dash._reset_schema_wake_state()

        def wake():
            dash._wake_schema_writer()
            dash._join_schema_wake_thread(60)
        for open_store in (
                lambda: dash._dashboard_startup_schema_migration(
                    run_derivations=None),
                lambda: _cctally_store_access.StartupService.ensure(
                    "conversations"),
                wake):
            open_store()
            conn = env.ns["open_conversations_db"]()
            try:
                assert env.cache.pending_conversation_derivations(conn), (
                    "a dashboard-thread open derived")
            finally:
                conn.close()
        assert routing.coord.lifecycle() == []
        routing.mp.setattr(dash, "_SCHEMA_WAKE_DERIVATIONS_CHILD", True)
        wake()
        conn = env.ns["open_conversations_db"]()
        try:
            assert not env.cache.pending_conversation_derivations(conn)
        finally:
            conn.close()
    finally:
        env.cache.set_conversation_derivations_suppressed(previous)
    [row] = routing.coord.lifecycle()
    assert (row["operation"], row["outcome"]) == (
        "conversation-derivations", "ok")


def test_an_http_refresh_hands_a_bulk_pass_to_the_owner(routing):
    """On a request thread's locked refresh a bulk pass is handed to the
    periodic owner (one owner request) and reported as ``lock_contended``;
    no child starts. Detects a request thread doing owner work (#787)."""
    env = routing.env
    env.rollout("h", "c-h", 1)
    routing.activate("store")
    conn = env.ns["open_cache_db"]()
    asked = []
    try:
        with env.ops.http_refresh_scope(lambda: asked.append(1) or 41) as scope:
            routed = env.ops.dispatch(conn, "codex-accounting", rebuild=True)
    finally:
        conn.close()
    assert routed.handed_off and routed.stats.lock_contended
    assert (asked, scope.request_id) == ([1], 41)
    assert routing.coord.lifecycle() == []


def test_a_childs_orderly_exit_checkpoints_its_frames_for_the_parent(
        routing, monkeypatch):
    """With the W9 keeper live in both processes, a bulk child's orderly
    exit attempts its PASSIVE checkpoint, so its committed frames are
    backfilled rather than left for the parent's keeper, and the parent's
    next write on its own connection still succeeds. Detects a child that
    exits with os._exit (skipping W9's finalizer), so every bulk pass leaves
    a WAL generation the dashboard then carries."""
    from test_901_wal_keeper import _retained
    monkeypatch.delenv("CCTALLY_TEST_W9_DISABLE", raising=False)
    import _lib_wal_checkpoint as wal
    wal.reset_policies()
    env = routing.env
    env.rollout("w", "c-w", 3)
    routing.activate("store")
    conn = env.ns["open_cache_db"]()
    try:
        path = conn.execute("PRAGMA database_list").fetchone()[2]
        routed = env.ops.dispatch(conn, "codex-accounting", rebuild=True)
        assert routed is not None and not routed.failed, routed
        assert routed.changes and routed.changes > 0
        # Read while the parent's connection is still open, so its own last
        # close (which may checkpoint) cannot be what drained the frames.
        assert not _retained(path), "the child's frames were left in the WAL"
    finally:
        conn.close()
        wal.reset_policies()
    conn = env.ns["open_cache_db"]()
    try:
        assert conn.execute(
            "SELECT COUNT(*) FROM codex_session_files").fetchone()[0] == 1
    finally:
        conn.close()


def test_the_conversation_pass_routes_a_replay_through_its_owner_entry(
        routing):
    """The dashboard's own conversation pass (`_conversation_sync_pass`, the
    owner entry) sends a pending from-zero Codex replay to a child, learns
    the child's CPU as that mode's cost, and counts the child's committed
    writes as changed rows, so the idle detection and the census do not
    certify a pass whose writes happened in another process. Detects a pass
    that reports an idle store after a child rewrote it, or keeps the
    waiting thread's near-zero CPU as the replay's learned cost."""
    env = routing.env
    env.rollout("p", "c-p", 2)
    routing.activate("store")
    _accounting(env)
    conn = env.ns["open_conversations_db"]()
    try:
        env.cache.sync_codex_conversations(conn)
        env.cache.sync_claude_conversations(conn)
        conn.execute(
            "INSERT OR REPLACE INTO cache_meta(key, value) VALUES (?, '1')",
            (env.cache.CODEX_CONVERSATION_REPLAY_FROM_ZERO_KEY,))
        conn.commit()
    finally:
        conn.close()
    dash = env.ns["_load_sibling"]("_cctally_dashboard")
    routing.mp.setattr(dash, "_CONVERSATION_SYNC_COSTS", {})
    status = dash._conversation_sync_pass()
    assert status == "ok", status
    assert status.changed_rows, "the child's writes were not counted"
    rows = [row for row in routing.coord.lifecycle()
            if row["operation"] == "codex-conversations"]
    assert [row["outcome"] for row in rows] == ["ok"], rows
    learned = {cost for (provider, _mode), cost in
               dash._CONVERSATION_SYNC_COSTS.items() if provider == "codex"}
    assert learned and min(learned) > 0, dash._CONVERSATION_SYNC_COSTS
    conn = env.ns["open_conversations_db"]()
    try:
        assert conn.execute(
            "SELECT 1 FROM cache_meta WHERE key=?",
            (env.cache.CODEX_CONVERSATION_REPLAY_FROM_ZERO_KEY,)
        ).fetchone() is None, "the replay marker survived the child"
    finally:
        conn.close()


# ── the production checkpoints inside a real child (§3.3, §3.4) ──────────

_OPS = pathlib.Path(__file__).resolve().parent / "_bulk_pass_ops.py"


def _real_conversation_request(routing, mode, **args):
    """A request running the production Codex conversation operation in a
    real child through the test seam (``tests/_bulk_pass_ops.py``), over a
    store whose rollout the walk has not read yet."""
    env = routing.env
    env.rollout("p", "c-p", 3)
    routing.activate("child")
    _accounting(env)
    routing.mp.setenv(bp.TEST_OPERATIONS_ENV, str(_OPS))
    return bp.make_request(
        "codex-accounting",
        {"mode": mode, "real": "codex-conversations", **args},
        budget="bulk-conversation", stores=("conversations", "cache"),
        build=routing.coord.build)


def _codex_sources(env):
    conn = env.ns["open_conversations_db"]()
    try:
        return conn.execute(
            "SELECT COUNT(*) FROM codex_conversation_source_files"
        ).fetchone()[0]
    finally:
        conn.close()


def test_a_cancelled_child_stops_its_real_walk_at_a_checkpoint(routing):
    """With the child's cancel flag set (the dashboard's SIGTERM), the
    production Codex conversation walk stops at its first locked checkpoint
    with a typed cancellation and reads no source. Detects a child whose
    real checkpoints ignore the flag, so a cancelled pass runs to completion
    (or until the watchdog's group kill) while the dashboard has given up."""
    request = _real_conversation_request(routing, "real-cancel")
    with pytest.raises(bp.BulkChildFailed) as info:
        routing.coord.run(request)
    failure = info.value.failure
    assert failure is not None, "no typed reply: the child was killed"
    assert (failure.exc_class, failure.origin) == ("PaceCancelled",
                                                    "cancelled"), failure
    assert _codex_sources(routing.env) == 0, "the walk ran past the cancel"


def test_a_forwarded_low_target_pauses_the_childs_real_locked_walk(
        routing, tmp_path):
    """A pacing frame the parent publishes reaches the child's control
    reader, and the production Codex conversation walk (which holds the
    conversation writer flock) then pauses at its locked checkpoints within
    the child's bounded pause allowance. Detects a child that paces only
    against its own CPU, or whose locked checkpoints never pause because no
    bounded region is open around the operation."""
    import threading
    ready = tmp_path / "ready"
    request = _real_conversation_request(routing, "real-paced",
                                         ready=str(ready))
    out = {}

    def run():
        try:
            out["result"] = routing.coord.run(request)
        except BaseException as exc:  # noqa: BLE001
            out["error"] = exc
    thread = threading.Thread(target=run)
    thread.start()
    deadline = time.monotonic() + 30
    while not ready.exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert ready.exists(), "the child never started its operation"
    routing.coord.publish_pacing({"reading": 1.0, "target": 0.01,
                                  "requestsWaiting": False})
    thread.join(60)
    assert "error" not in out, out.get("error")
    counters = out["result"].counters
    assert counters["lockedCalls"] > 0, counters
    assert 0.0 < counters["lockedSlept"] <= 0.5 + 0.1, counters
    assert _codex_sources(routing.env) > 0, "the paced walk did not finish"


def test_a_childs_decode_error_skip_reaches_the_parents_memo(routing):
    """A bulk Codex accounting child that skips a compressed container whose
    bytes fail to decode returns its exact fingerprint in its reply, and the
    parent memoizes it, so the next pass over the unchanged container stays
    in-process. Detects a reply that drops the evidence (or a parent that
    ignores it): a child spawned on every pass to skip the same container."""
    from _codex_zstd_fixtures import zstd_bytes
    import os
    import _lib_bulk_predicate
    routing.mp.setattr(_lib_bulk_predicate, "_DECODE_ERRORS", set())
    env = routing.env
    rollout = env.rollout("bad", "c-bad", 3)
    container = rollout.path.with_name(rollout.path.name + ".zst")
    blob = zstd_bytes(rollout.path.read_bytes())
    container.write_bytes(blob[:len(blob) // 2])
    os.unlink(rollout.path)
    routing.activate("child")
    conn = env.ns["open_cache_db"]()
    try:
        routed = env.ops.dispatch(conn, "codex-accounting",
                                  args={"role": "holder"})
        assert routed is not None and routed.reason == "unknown_compressed"
        assert not routed.failed, routed
        fp = env.cache._select_codex_container(rollout.path).fingerprint
        assert routed.stats.decode_error_containers == [fp]
        assert fp in _lib_bulk_predicate.known_decode_errors()
        assert env.ops.dispatch(conn, "codex-accounting",
                                args={"role": "holder"}) is None
    finally:
        conn.close()


# ── #1157 spec §3.8: lifetime-bounded Codex conversation passes ──────────

import collections  # noqa: E402
import os  # noqa: E402

import _lib_conversation_retention as _retention  # noqa: E402

FENCE = _retention.SLICE_FENCE_KEY
DEBT = _retention.FORCED_RETENTION_DEBT_KEY
_SLICE_TABLES = _CODEX_TRANSCRIPT_TABLES + ("codex_conversation_rollups",)
_SLICE_SKIP = _SKIP_COLUMNS + ("render_revision",)


def _meta(conn, key):
    row = conn.execute("SELECT value FROM cache_meta WHERE key=?",
                       (key,)).fetchone()
    return None if row is None else row[0]


def _arm(conn, key, value="1"):
    conn.execute("INSERT OR REPLACE INTO cache_meta(key, value) VALUES (?, ?)",
                 (key, value))
    conn.commit()


def _slice_facts(conn):
    return {table: sorted(rows) for table, rows in snapshot_tables(
        conn, _SLICE_TABLES, exclude_columns=_SLICE_SKIP).items()}


def _replace(path: pathlib.Path) -> None:
    """The same bytes under a new inode: the walks read it as a reset."""
    fresh = path.with_name(path.name + ".new")
    fresh.write_bytes(path.read_bytes())
    os.replace(fresh, path)


def _budget(env, *, bytes_limit=0, rss_limit=1 << 62):
    return env.cache.CodexConversationSliceBudget(
        bytes_limit=bytes_limit, rss_limit=rss_limit)


def _slice(env, conn, **kwargs):
    budget = kwargs.pop("budget", None) or _budget(env)
    return env.cache.sync_codex_conversations(
        conn, maintenance="caller", slice_budget=budget, **kwargs)


def _spy_visits(routing, conn, passes):
    """Record each forced visit as (pass number, fence at the call)."""
    visits = []
    real = routing.env.cache._force_retention_prune_after_replay

    def visit(*args, **kwargs):
        visits.append((len(passes) + 1, _meta(conn, FENCE)))
        return real(*args, **kwargs)
    routing.mp.setattr(routing.env.cache,
                       "_force_retention_prune_after_replay", visit)
    return visits


@pytest.mark.parametrize("recent", ["reset", "unread"])
def test_sliced_reset_passes_equal_the_uninterrupted_pass(routing, recent):
    """Conversation X has an old contributor and a recent one in different
    slices (``unread``: the recent one is a new file the first slice never
    reached) beside a genuinely expired conversation Y. Between slices, a due
    ordinary retention visit deletes nothing for either provider and changes
    no retention state, and a targeted drain pass leaves the fence armed; the
    slices reread no unchanged file, clear nothing, arm the debt with their
    first reset commit, and end with one forced visit after the fence is
    cleared, in the final pass that did not stop. The result equals one
    uninterrupted pass. Detects: X's old history expired for good while its
    recent contributor waited, a store clear, repeated reads, or a missing or
    repeated forced visit."""
    env = routing.env
    routing.mp.setattr(env.cache, "CODEX_CONVERSATION_BATCH_FILES", 1)
    x_old = env.rollout("a-xold", "c-x", 2).path
    env.rollout("b-y", "c-y", 2)
    if recent == "reset":
        env.rollout("c-xnew", "c-x", 2, start=_recent_start(), first_turn=10)
    for name in ("control", "sliced"):
        routing.activate(name)
        routing.config(name, {"conversation": {"retention_days": 30}})
        conn = env.ns["open_conversations_db"]()
        try:
            env.cache.sync_codex_conversations(conn, maintenance="caller")
        finally:
            conn.close()
    for rollout in list(env.rollouts.values()):
        _replace(rollout.path)
    if recent == "unread":
        env.rollout("c-xnew", "c-x", 2, start=_recent_start(), first_turn=10)
    routing.activate("control")
    conn = env.ns["open_conversations_db"]()
    try:
        env.cache.sync_codex_conversations(conn, maintenance="caller")
        expected = _slice_facts(conn)
    finally:
        conn.close()

    routing.activate("sliced")
    # Transcript ingest reads, per file (the prune witness's head probe of
    # a retained file is planning, not a reread of its transcript).
    reads = collections.Counter()
    real_iter = env.cache._iter_codex_fused_records_with_offsets

    def counting(fh, path_str, *args, **kwargs):
        reads[path_str] += 1
        return real_iter(fh, path_str, *args, **kwargs)

    def no_clear(_conn):
        raise AssertionError("a sliced pass cleared the store")
    routing.mp.setattr(env.cache, "_iter_codex_fused_records_with_offsets",
                       counting)
    routing.mp.setattr(env.cache, "_clear_codex_conversation_store", no_clear)
    conn = env.ns["open_conversations_db"]()
    try:
        passes = []
        visits = _spy_visits(routing, conn, passes)
        for _attempt in range(10):
            stats = _slice(env, conn)
            passes.append(stats)
            if not stats.slice_stopped:
                break
            assert stats.committed_batches >= 1, stats
            assert _meta(conn, FENCE) == "1" and _meta(conn, DEBT) is not None
            facts = _slice_facts(conn)
            state = (_meta(conn, _retention._RETENTION_LAST_PRUNE_KEY),
                     _meta(conn, _retention.APPLIED_CUTOFF_KEY),
                     _retention.read_reclaim_pending(conn))
            _retention._maybe_prune_conversation_retention(
                conn, now_utc=dt.datetime.now(dt.timezone.utc),
                retention_days=30)
            assert _slice_facts(conn) == facts, (
                "retention deleted rows while the slice fence was armed")
            assert (_meta(conn, _retention._RETENTION_LAST_PRUNE_KEY),
                    _meta(conn, _retention.APPLIED_CUTOFF_KEY),
                    _retention.read_reclaim_pending(conn)) == state
            env.cache.sync_codex_conversations(
                conn, maintenance="caller", only_paths={str(x_old)})
            assert _meta(conn, FENCE) == "1", "a targeted pass cleared the fence"
        assert len(passes) >= 2 and not passes[-1].slice_stopped, [
            (p.slice_stopped, p.committed_batches) for p in passes]
        assert visits == [(len(passes), None)], visits
        assert (_meta(conn, FENCE), _meta(conn, DEBT)) == (None, None)
        assert _meta(conn, _retention._RETENTION_LAST_PRUNE_KEY) is not None
        actual = _slice_facts(conn)
        old_history = conn.execute(
            "SELECT COUNT(*) FROM codex_conversation_messages "
            "WHERE source_path=?", (str(x_old),)).fetchone()[0]
    finally:
        conn.close()
    assert actual == expected
    assert old_history > 0, "X lost its old history"
    assert reads and set(reads.values()) == {1}, reads


def test_a_slice_killed_after_its_first_transcript_commit_keeps_the_fence(
        routing):
    """The fence commits with the slice's first transcript transaction, so
    a child killed right after that commit, before its next stop check,
    still fences retention. Detects a fence armed only at the stop."""
    env = routing.env
    routing.mp.setattr(env.cache, "CODEX_CONVERSATION_BATCH_FILES", 1)
    env.rollout("a", "c-a", 2)
    env.rollout("b", "c-b", 2)
    routing.activate("store")

    class _Killed(BaseException):
        pass
    real = env.cache._commit_codex_conversation_batch

    def commit_then_die(conn, batch, stats, progress):
        real(conn, batch, stats, progress)
        if batch.files:
            raise _Killed()
    routing.mp.setattr(env.cache, "_commit_codex_conversation_batch",
                       commit_then_die)
    conn = env.ns["open_conversations_db"]()
    try:
        with pytest.raises(_Killed):
            _slice(env, conn, budget=_budget(env, bytes_limit=1 << 40))
        assert _meta(conn, FENCE) == "1"
        assert conn.execute("SELECT COUNT(*) FROM "
                            "codex_conversation_source_files").fetchone()[0] == 1
        # §3.8 rule 5 (F7 recheck): a whole-scope pass that aborts by
        # re-raising a normalization failure has not examined the rest of
        # its scope, so the fence stays armed until a pass that does.
        routing.mp.setattr(env.cache, "_commit_codex_conversation_batch",
                           real)
        kernel = env.cache._lib_codex_conversation
        real_normalize = kernel.normalize_codex_events

        class _Malformed(Exception):
            pass

        def malformed(*_a, **_k):
            raise _Malformed()
        routing.mp.setattr(kernel, "normalize_codex_events", malformed)
        with pytest.raises(_Malformed):
            env.cache.sync_codex_conversations(conn, maintenance="caller")
        assert _meta(conn, FENCE) == "1", (
            "an aborted whole-scope pass cleared the fence")
        routing.mp.setattr(kernel, "normalize_codex_events", real_normalize)
        env.cache.sync_codex_conversations(conn, maintenance="caller")
        assert _meta(conn, FENCE) is None
    finally:
        conn.close()


@pytest.mark.parametrize("limit", ["bytes", "rss"])
def test_a_stopped_slice_commits_first_and_completes_nothing(routing, limit):
    """Either limit alone stops a slice, already reached before its first
    file, yet only after its first commit; the stopped slice records a
    partial census, certifies nothing, leaves a marker armed after its read,
    the contract stamp and the debt-only stamp alone, runs no forced visit
    and reconciles no rollup. Detects a slice that loops without progress,
    or a partial pass consuming a marker, stamping the contract or
    certifying transcripts it never read; or one that seals the publication
    backlog or clears the prune refusal (complete-diff review F2)."""
    import _lib_codex_publication_barrier as barrier
    import _lib_ingest_frontier as frontier
    env = routing.env
    routing.mp.setattr(env.cache, "CODEX_CONVERSATION_BATCH_FILES", 1)
    for name in ("a", "b", "c"):
        env.rollout(name, f"c-{name}", 2)
    routing.activate("store")
    if limit == "rss":
        routing.mp.setattr(env.cache, "_codex_slice_peak_rss", lambda: 10_000)
        budget = _budget(env, bytes_limit=1 << 62, rss_limit=5_000)
    else:
        budget = _budget(env, bytes_limit=0)
    reconciled = []
    routing.mp.setattr(env.cache, "_reconcile_codex_rollup_attribution",
                       lambda *a, **k: reconciled.append(1))
    real = env.cache._commit_codex_conversation_batch

    def commit_then_arm(conn, batch, stats, progress):
        real(conn, batch, stats, progress)
        if batch.files and _meta(conn, "conversation_rebuild_codex_pending") is None:
            _arm(conn, "conversation_rebuild_codex_pending")
    routing.mp.setattr(env.cache, "_commit_codex_conversation_batch",
                       commit_then_arm)
    conn = env.ns["open_conversations_db"]()
    try:
        _arm(conn, frontier.CODEX_CONVERSATION_WALK_DEBT_ONLY_KEY, "token")
        _arm(conn, env.cache.CODEX_ORPHAN_PRUNE_REFUSED_KEY)
        sealed = _meta(conn, barrier.PUBLISHED_SEQ_KEY)
        passes = []
        visits = _spy_visits(routing, conn, passes)
        stats = _slice(env, conn, budget=budget)
        assert stats.slice_stopped and stats.slice_stop_cause == limit, stats
        assert (stats.committed_batches, stats.files_processed) == (1, 1)
        assert not frontier.conversation_sync_certifiable("full", stats)
        status = json.loads(_meta(conn, env.cache.CODEX_CONTAINER_STATUS_KEY))
        assert status["census"] == "partial", status
        assert _meta(conn, "conversation_rebuild_codex_pending") == "1"
        assert _meta(conn, "codex_conversation_contract_version") is None
        assert _meta(conn, frontier.CODEX_CONVERSATION_WALK_DEBT_ONLY_KEY) == "token"
        assert _meta(conn, barrier.PUBLISHED_SEQ_KEY) == sealed
        assert _meta(conn, env.cache.CODEX_ORPHAN_PRUNE_REFUSED_KEY) == "1"
        assert visits == [] and reconciled == []
    finally:
        conn.close()


def test_a_stopped_slice_keeps_its_pending_marks_and_drain_request(routing):
    """A stopped slice still writes back what it marked: a container moved
    to its compressed form is held pending, and the result carries the
    verification drain request. Detects a fast return that drops the
    verification obligation."""
    from _codex_zstd_fixtures import zstd_bytes
    env = routing.env
    routing.mp.setattr(env.cache, "CODEX_CONVERSATION_BATCH_FILES", 1)
    for name in ("a", "b", "c"):
        env.rollout(name, f"c-{name}", 2)
    routing.activate("store")
    conn = env.ns["open_conversations_db"]()
    try:
        env.cache.sync_codex_conversations(conn, maintenance="caller")
        moved = env.rollouts["a"].path
        moved.with_name(moved.name + ".zst").write_bytes(
            zstd_bytes(moved.read_bytes()))
        moved.unlink()
        _replace(env.rollouts["b"].path)
        _replace(env.rollouts["c"].path)
        stats = _slice(env, conn)
        assert stats.slice_stopped and stats.committed_batches == 1, stats
        assert conn.execute(
            "SELECT container_state FROM codex_conversation_source_files "
            "WHERE path=?", (str(moved),)).fetchone()[0] == "pending"
        assert env.cache.CODEX_REPLAY_DRAIN_COMMAND in stats.drain_requested
    finally:
        conn.close()


@pytest.mark.parametrize("how", ["rebuild", "replay", "pending"])
def test_a_rebuild_or_replay_pass_ignores_the_slice_budget(routing, how):
    """A pass whose walk rebuilds or replays (the argument, the replay from
    zero, the pending rebuild) runs whole whatever its budget: its clear
    empties the store before the replay refills it, so no slice boundary in
    it is a consistent state. Detects a sliced rebuild exposing an emptied
    store."""
    env = routing.env
    routing.mp.setattr(env.cache, "CODEX_CONVERSATION_BATCH_FILES", 1)
    for name in ("a", "b", "c"):
        env.rollout(name, f"c-{name}", 2)
    routing.activate("store")
    routing.mp.setattr(env.cache, "_force_retention_prune_after_replay",
                       lambda *a, **k: None)
    conn = env.ns["open_conversations_db"]()
    try:
        env.cache.sync_codex_conversations(conn, maintenance="caller")
        if how == "replay":
            _arm(conn, env.cache.CODEX_CONVERSATION_REPLAY_FROM_ZERO_KEY)
        elif how == "pending":
            _arm(conn, "conversation_rebuild_codex_pending")
        stats = _slice(env, conn, rebuild=how == "rebuild")
        assert not stats.slice_stopped, stats
        assert stats.files_processed == 3
        assert _meta(conn, FENCE) is None
    finally:
        conn.close()


def test_reset_debt_survives_failures_and_is_settled_once(routing):
    """The debt commits with the first reset: an exception after that
    commit, and a process killed before its forced visit, both leave it,
    and the next pass that does not stop runs the visit once, though it saw
    no reset. A crash after the visit's completion commit never repeats it.
    Detects reset-restored expired transcripts kept forever after a lost
    reply or a crash between the replay and its visit."""
    env = routing.env
    routing.mp.setattr(env.cache, "CODEX_CONVERSATION_BATCH_FILES", 1)
    env.rollout("a", "c-a", 2)
    env.rollout("b", "c-b", 2)
    routing.activate("store")
    routing.config("store", {"conversation": {"retention_days": 30}})
    real_force = env.cache._force_retention_prune_after_replay
    conn = env.ns["open_conversations_db"]()
    try:
        env.cache.sync_codex_conversations(conn, maintenance="caller")
        _replace(env.rollouts["a"].path)
        _replace(env.rollouts["b"].path)

        class _Boom(Exception):
            pass
        real_commit = env.cache._commit_codex_conversation_batch

        def commit_then_fail(c, batch, stats, progress):
            real_commit(c, batch, stats, progress)
            if batch.files:
                raise _Boom()
        routing.mp.setattr(env.cache, "_commit_codex_conversation_batch",
                           commit_then_fail)
        with pytest.raises(_Boom):
            env.cache.sync_codex_conversations(conn, maintenance="caller")
        routing.mp.setattr(env.cache, "_commit_codex_conversation_batch",
                           real_commit)
        assert _meta(conn, DEBT) is not None

        class _Killed(BaseException):
            pass

        def killed(*_a, **_k):
            raise _Killed()
        routing.mp.setattr(env.cache, "_force_retention_prune_after_replay",
                           killed)
        with pytest.raises(_Killed):
            env.cache.sync_codex_conversations(conn, maintenance="caller")
        assert _meta(conn, DEBT) is not None

        passes = []
        routing.mp.setattr(env.cache, "_force_retention_prune_after_replay",
                           real_force)
        visits = _spy_visits(routing, conn, passes)
        real_stamp = _retention._stamp_retention_complete

        def stamp_then_crash(*args, **kwargs):
            real_stamp(*args, **kwargs)
            raise RuntimeError("crash after the completion commit")
        routing.mp.setattr(_retention, "_stamp_retention_complete",
                           stamp_then_crash)
        stats = env.cache.sync_codex_conversations(conn, maintenance="caller")
        assert stats.files_reset_truncated == 0 and len(visits) == 1, visits
        assert _meta(conn, DEBT) is None
        routing.mp.setattr(_retention, "_stamp_retention_complete", real_stamp)
        env.cache.sync_codex_conversations(conn, maintenance="caller")
        assert len(visits) == 1, "the settled visit ran again"
    finally:
        conn.close()


def test_the_rebuild_clear_arms_the_debt(routing):
    """A rebuild counts no per-file reset (its clear removed the cursors),
    so the clear's own transaction arms the debt, with a new generation even
    over an armed one. Detects a rebuild whose lost forced visit is never
    owed again, or one a retention enumeration already under way (started
    under the earlier generation, its cursor past the restored rows) would
    settle."""
    env = routing.env
    env.rollout("a", "c-a", 2)
    routing.activate("store")
    routing.mp.setattr(env.cache, "_force_retention_prune_after_replay",
                       lambda *a, **k: None)
    conn = env.ns["open_conversations_db"]()
    try:
        env.cache.sync_codex_conversations(conn, maintenance="caller")
        _arm(conn, DEBT, "earlier")
        stats = env.cache.sync_codex_conversations(
            conn, maintenance="caller", rebuild=True)
        assert stats.files_reset_truncated == 0
        assert _meta(conn, DEBT) not in (None, "earlier")
    finally:
        conn.close()


def _caught_up_planner(routing, dash, *, codex="caught_up", engaged=False):
    """The dashboard's planner reporting ``codex`` for Codex and caught-up
    Claude, over the real store."""
    import _lib_ingest_frontier as frontier_lib

    class _Frontier:
        def seed_provider(self, *_a, **_k):
            pass

        def commit_provider(self, *_a, **_k):
            pass

    def plans(_conn):
        if engaged:
            dash._CONVERSATION_DISCOVERY_ENGAGED["codex"] = True
        return (frontier_lib, _Frontier(), object(),
                {"claude": ((), (), True), "codex": ((), (), True)},
                {"claude": frontier_lib.FrontierPlan("claude", "caught_up"),
                 "codex": frontier_lib.FrontierPlan("codex", codex)})
    routing.mp.setattr(dash, "_conversation_frontier_plans", plans)


@pytest.mark.parametrize("owed", ["debt", "fence"])
def test_the_owner_path_services_a_fence_past_caught_up_and_debt_admits_no_child(
        routing, owed):
    """The dashboard's owner path checks an armed fence before the planner's
    ``caught_up`` shortcut and clears it with an in-process whole-scope pass.
    Armed debt is not owed pass work: it admits no child, and the ordinary
    budgeted visit after the pass, due because of it, settles it. Detects a
    store that is caught up on transcripts but keeps its retention fenced,
    its forced visit owed forever, or a child launched for retention."""
    env = routing.env
    env.rollout("p", "c-p", 2)
    routing.activate("store")
    routing.config("store", {"conversation": {"retention_days": 30}})
    conn = env.ns["open_conversations_db"]()
    try:
        env.cache.sync_codex_conversations(conn, maintenance="caller")
        _arm(conn, DEBT if owed == "debt" else FENCE)
    finally:
        conn.close()
    dash = env.ns["_load_sibling"]("_cctally_dashboard")
    _caught_up_planner(routing, dash)
    status = dash._conversation_sync_pass()
    assert status == "ok", status
    rows = [row for row in routing.coord.lifecycle()
            if row["operation"] == "codex-conversations"]
    assert rows == [], "the owner path funded a child"
    conn = env.ns["open_conversations_db"]()
    try:
        assert (_meta(conn, DEBT), _meta(conn, FENCE)) == (None, None)
    finally:
        conn.close()


def test_the_dashboard_never_runs_the_forced_visit_inline(routing):
    """In the dashboard process an in-process reset pass arms a new debt
    generation instead of visiting (a same-size rewrite estimates zero
    bytes, and the visit enumerates both providers); the next tick launches
    no child, and its ordinary budgeted visit is due because of the debt
    though the daily throttle is not, and settles it. Detects a full
    both-provider retention visit running inside the dashboard, a reset
    that keeps an earlier generation, or reset-restored expired transcripts
    kept until the next daily visit."""
    import _cctally_core
    env = routing.env
    path = env.rollout("p", "c-p", 2).path
    routing.activate("store")
    routing.config("store", {"conversation": {"retention_days": 30}})
    conn = env.ns["open_conversations_db"]()
    try:
        env.cache.sync_codex_conversations(conn, maintenance="caller")
        _replace(path)
        _arm(conn, DEBT, "earlier")
        routing.mp.setattr(_cctally_core, "_DASHBOARD_PROCESS", True)
        passes = []
        visits = _spy_visits(routing, conn, passes)
        stats = env.cache.sync_codex_conversations(conn, maintenance="caller")
        assert stats.files_reset_truncated == 1
        assert visits == [] and _meta(conn, DEBT) not in (None, "earlier")
        _arm(conn, _retention._RETENTION_LAST_PRUNE_KEY,
             _retention._iso(dt.datetime.now(dt.timezone.utc)))
        events = conn.execute(
            "SELECT COUNT(*) FROM codex_conversation_events").fetchone()[0]
        assert events > 0
    finally:
        conn.close()
    dash = env.ns["_load_sibling"]("_cctally_dashboard")
    _caught_up_planner(routing, dash)
    assert dash._conversation_sync_pass() == "ok"
    assert visits == [], "the parent visited inline"
    rows = [row for row in routing.coord.lifecycle()
            if row["operation"] == "codex-conversations"]
    assert rows == [], rows
    conn = env.ns["open_conversations_db"]()
    try:
        assert _meta(conn, DEBT) is None
        assert conn.execute("SELECT COUNT(*) FROM codex_conversation_events"
                            ).fetchone()[0] == 0
    finally:
        conn.close()


@pytest.mark.parametrize("scan", ["visit-budget", "slice-after-last-deletion"])
def test_debt_outlasting_a_paced_visit_admits_no_child(routing, scan):
    """The F1 reproduction (complete-diff review of revision 5): armed debt
    whose expired rows outlast one visit's 4 MiB/min allowance. Every
    dashboard tick with a caught-up planner launches no child, and the
    ordinary budgeted visits (one per tick, the allowance refilled between
    them) settle the debt in the visit that completes the paced deletion.
    Detects an empty child launched on every tick for retention work a
    child cannot finish, or a debt that paced visits never settle.

    ``slice-after-last-deletion`` reads one group per scan slice, so the
    visit that deletes the last expired group still has a slice to read and
    stops incomplete; a later ordinary visit that deletes nothing reaches
    both providers' ends under the same debt token and settles it (#1157
    spec §3.8 rule 11). Detects a servicer that settles
    the debt only in a visit that deleted something, or only in a forced
    visit."""
    import _cctally_core
    env = routing.env
    for name in ("p", "q", "r"):
        env.rollout(name, f"c-{name}", 150)
    routing.activate("store")
    routing.config("store", {"conversation": {"retention_days": 30}})
    conn = env.ns["open_conversations_db"]()
    try:
        env.cache.sync_codex_conversations(conn, maintenance="caller")
        for rollout in list(env.rollouts.values()):
            _replace(rollout.path)
        routing.mp.setattr(_cctally_core, "_DASHBOARD_PROCESS", True)
        env.cache.sync_codex_conversations(conn, maintenance="caller")
        assert _meta(conn, DEBT) is not None
    finally:
        conn.close()
    real = _retention._maybe_prune_conversation_retention
    wall = [dt.datetime.now(dt.timezone.utc)]
    visits = []

    def paced(conn, *, now_utc, **kwargs):
        wall[0] += dt.timedelta(minutes=2)   # refills the allowance
        if scan == "slice-after-last-deletion":
            kwargs["scan_budget_s"] = 0      # one group per scan slice
        outcome = real(conn, now_utc=wall[0], **kwargs)
        visits.append(outcome)
        return outcome
    routing.mp.setattr(_retention, "_maybe_prune_conversation_retention",
                       paced)
    dash = env.ns["_load_sibling"]("_cctally_dashboard")
    _caught_up_planner(routing, dash)
    for _tick in range(24):
        assert dash._conversation_sync_pass() == "ok"
        rows = [row for row in routing.coord.lifecycle()
                if row["operation"] == "codex-conversations"]
        assert rows == [], f"tick {_tick + 1} launched a child: {rows}"
        conn = env.ns["open_conversations_db"]()
        try:
            settled = _meta(conn, DEBT) is None
        finally:
            conn.close()
        if settled:
            break
    assert settled, visits
    assert visits[0] is not None and not visits[0].complete, (
        "one visit deleted everything: the case does not outlast a visit")
    assert visits[-1].complete and visits[-1].debt_settled, visits
    if scan == "slice-after-last-deletion":
        ran = [v for v in visits if v is not None]
        deleted = [i for i, v in enumerate(ran)
                   if v.codex_conversations or v.claude_sessions]
        assert deleted and not ran[deleted[-1]].complete, (
            "the last deletion's visit completed: no slice after it", ran)
        assert deleted[-1] < len(ran) - 1, ran
    conn = env.ns["open_conversations_db"]()
    try:
        assert conn.execute("SELECT COUNT(*) FROM codex_conversation_events"
                            ).fetchone()[0] == 0
    finally:
        conn.close()


def test_a_sliced_child_stops_and_the_next_tick_readmits(routing):
    """A bulk pass with reset work remaining is sliced: a real child stops
    after its first commit with its witness in the lifecycle record, the
    parent certifies nothing from it, and each next dispatch re-admits by
    the predicate until a pass that did not stop clears the fence and its
    forced visit settles the debt. Detects the remaining reset run as one
    unbounded child, or a stopped child's result certified as a complete
    pass."""
    import _lib_bulk_predicate
    import _lib_ingest_frontier as frontier
    env = routing.env
    routing.mp.setenv("CCTALLY_TEST_CODEX_SLICE_BYTES", "0")
    routing.mp.setattr(_lib_bulk_predicate, "BULK_PASS_MIN_BYTES", 1)
    for name in ("a", "b", "c"):
        env.rollout(name, f"c-{name}", 2)
    routing.activate("store")
    routing.config("store", {"conversation": {"retention_days": 30}})
    conn = env.ns["open_conversations_db"]()
    try:
        env.cache.sync_codex_conversations(conn, maintenance="caller")
        # The forced visit's deletions are metered by the process's measured
        # writes (#1136), which include an automatic checkpoint that lands in
        # one. Where the WAL crosses that threshold depends only on how many
        # frames the store's creation wrote (#973 added two cache tables that
        # the conversations schema creates and drops once), so start the
        # slices from a drained WAL: this test is about slicing and the debt.
        conn.execute("PRAGMA main.wal_checkpoint(TRUNCATE)")
        for rollout in env.rollouts.values():
            _replace(rollout.path)
        routed = env.ops.dispatch(conn, "codex-conversations")
        assert routed is not None and not routed.failed, routed
        assert routed.reason == "estimate"
        assert routed.stats.slice_stopped, routed.stats
        assert not frontier.conversation_sync_certifiable("full", routed.stats)
        [row] = routing.coord.lifecycle()
        assert row["outcome"] == "ok" and row["slice"]["stopped"], row
        assert row["slice"]["committedBatches"] == 1, row
        assert _meta(conn, DEBT) is not None
        for _attempt in range(6):
            routed = env.ops.dispatch(conn, "codex-conversations")
            assert routed is not None and not routed.failed, routed
            if not routed.stats.slice_stopped:
                break
        assert not routed.stats.slice_stopped
        assert len(routing.coord.lifecycle()) >= 3
        last = routing.coord.lifecycle()[-1]
        assert last["slice"]["fenceCleared"] and last["slice"]["debtSettled"]
        assert (_meta(conn, DEBT), _meta(conn, FENCE)) == (None, None)
    finally:
        conn.close()


def test_a_stopped_slice_never_advances_the_rollup_clock(routing):
    """Through the dashboard's own pass, a stopped child leaves the rollup
    clock where it was (the stopped slice reconciled nothing) and its
    captured effects still reach this process's requesters in order.
    Detects rollup drift the detector is then not due to repair for another
    cadence, or a verification drain lost with a fast-returning child."""
    import _lib_bulk_predicate
    from _codex_zstd_fixtures import zstd_bytes
    env = routing.env
    routing.mp.setenv("CCTALLY_TEST_CODEX_SLICE_BYTES", "0")
    routing.mp.setattr(_lib_bulk_predicate, "BULK_PASS_MIN_BYTES", 1)
    for name in ("a", "b", "c"):
        env.rollout(name, f"c-{name}", 2)
    routing.activate("store")
    conn = env.ns["open_conversations_db"]()
    try:
        env.cache.sync_codex_conversations(conn, maintenance="caller")
    finally:
        conn.close()
    moved = env.rollouts["a"].path
    moved.with_name(moved.name + ".zst").write_bytes(
        zstd_bytes(moved.read_bytes()))
    moved.unlink()
    _replace(env.rollouts["b"].path)
    _replace(env.rollouts["c"].path)
    dash = env.ns["_load_sibling"]("_cctally_dashboard")
    _caught_up_planner(routing, dash, codex="full", engaged=True)

    class _Clock:
        ran_at: list = []

        def due(self, *_a, **_k):
            return True

        def ran(self, *_a, **_k):
            self.ran_at.append(1)
    clock = _Clock()
    routing.mp.setattr(dash, "_CONVERSATION_ROLLUP_CLOCK", clock)
    drains = []
    routing.mp.setattr(env.cache, "_defer_codex_replay_drain",
                       lambda **k: drains.append(k) or True)
    assert dash._conversation_sync_pass() == "ok"
    [row] = [row for row in routing.coord.lifecycle()
             if row["operation"] == "codex-conversations"]
    assert row["slice"]["stopped"], row
    assert clock.ran_at == [], "a stopped slice advanced the rollup clock"
    assert drains, "the stopped child's drain request was not delivered"
