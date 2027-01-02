"""#1157 spec §3.2-§3.4 (§6 tests 2 and 4): bulk passes run in a real child.

Each operation runs through a real hidden `_bulk-pass` child (the real
``bin/`` build, the real coordinator and admission point). A wrong child would
silently commit different accounting rows than the in-process pass it
replaces, or leave the transcript index as it was.

All stores, trees and children live under ``tmp_path``; a launch that is not
expected is refused by a launcher that raises.
"""
from __future__ import annotations

import dataclasses
import json
import pathlib
import sys

import pytest

from conftest import redirect_paths
from test_901_sync_transactions import Env, _no_detached_drains  # noqa: F401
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


# ── the transcript indexes (#945) ─────────────────────────────────────────

_OPS = pathlib.Path(__file__).resolve().parent / "_bulk_pass_ops.py"


def _owner(routing, name):
    """The dashboard's visits to the Claude index of a new installation."""
    routing.activate(name)
    projects = routing.tmp / name / ".claude" / "projects" / "p"
    projects.mkdir(parents=True)
    # The child finds them as the dashboard does.
    routing.mp.setenv("HOME", str(routing.tmp / name))
    import _cctally_dashboard
    return projects, _cctally_dashboard._TranscriptOwner("claude")


def _transcript(projects, name):
    (projects / f"{name}.jsonl").write_text(json.dumps({
        "type": "user", "uuid": f"u-{name}", "sessionId": name,
        "timestamp": "2026-06-01T00:00:00.000Z", "cwd": "/home/u/p",
        "message": {"role": "user", "content": f"prompt of {name}"}}) + "\n")


def test_the_first_index_is_filled_in_a_child(routing):
    """Detects a fill inside the dashboard, whose memory never goes down
    again; a child whose index nobody uses; and one child after another when
    there is nothing left to do."""
    import _lib_transcript_store as store

    projects, owner = _owner(routing, "store")
    _transcript(projects, "s1")
    result = owner.visit()
    assert result.fill.outcome == "published", result
    assert store.serving_index("claude") is not None
    [row] = routing.coord.lifecycle()
    assert (row["operation"], row["outcome"]) == ("transcripts", "ok")
    _transcript(projects, "s2")
    owner.asked.set()
    result = owner.visit()
    assert result.fill is None and result.sync.files_processed == 1, result
    assert len(routing.coord.lifecycle()) == 1


def test_a_child_that_fails_is_told_and_repeated(routing):
    """Detects a fill that stops for good, or without a word, because its
    child was ended."""
    projects, owner = _owner(routing, "store")
    _transcript(projects, "s1")
    with routing.mp.context() as broken:
        broken.setattr(routing.coord, "_launcher", _no_process)
        with pytest.raises(bp.BulkChildFailed):
            owner.visit()
    owner.asked.set()
    assert owner.visit().fill.outcome == "published"


def _no_process(*_args, **_kwargs):
    raise OSError("no process can be started")


def test_a_cancelled_child_ends_its_fill(routing):
    """Detects a dashboard that ends, or installs an update, while its child
    reads on until it is killed with a batch half written. There are more
    files than a publication reads by itself."""
    projects, _dashboard_owner = _owner(routing, "store")
    for number in range(70):
        _transcript(projects, f"s{number}")
    routing.mp.setenv(bp.TEST_OPERATIONS_ENV, str(_OPS))
    result = routing.coord.run(bp.make_request(
        "codex-accounting", {"mode": "real-cancel", "real": "transcripts",
                             "provider": "claude"},
        budget="bulk-transcripts", stores=("cache",),
        build=routing.coord.build))
    assert result.stats.fill.outcome == "partial", result
