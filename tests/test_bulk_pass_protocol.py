"""#1157 §3.3: the `_bulk-pass` child's framed transport, in process.

The parent certifies a corpus-scale pass from what the child returns, so a
frame that is accepted when it should be refused, or a result that loses a
field on the way back, turns into a false certification or lost maintenance.
Every test names the failure it detects.
"""
from __future__ import annotations

import datetime as dt
import os
import pathlib
import pickle
import sys

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
for extra in (REPO_ROOT / "bin", REPO_ROOT / "tests"):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

import _lib_bulk_pass as bp  # noqa: E402

BUILD = "a" * 64


def _pipe():
    r, w = os.pipe()
    return r, w


def _round_trip(kind, payload, *, build=BUILD):
    r, w = _pipe()
    try:
        bp.write_frame(w, kind, payload, build=build)
        os.close(w)
        w = None
        got = bp.read_frame(r, build=build)
        assert os.read(r, 1) == b"", "a frame left trailing bytes"
        return got
    finally:
        os.close(r)
        if w is not None:
            os.close(w)


def test_the_operation_allowlist_and_constants_are_the_specified_ones():
    """Detects: an operation the spec does not name becoming dispatchable,
    or a frame cap / watchdog grace drifting from the design."""
    assert bp.OPERATIONS == ("codex-accounting", "codex-conversations",
                             "claude-conversations",
                             "conversation-derivations")
    assert bp.PROTOCOL_VERSION == 1
    assert bp.MAX_FRAME_BYTES == 64 * 1024 * 1024
    assert bp.WATCHDOG_GRACE_S == 30.0


def test_a_frame_round_trips_kind_and_payload():
    """Detects: a payload altered or a kind confused in transit."""
    payload = {"x": [1, 2, (3, 4)], "when": dt.datetime(2026, 12, 4,
                                                         tzinfo=dt.timezone.utc),
               "path": pathlib.Path("/tmp/x"), "keys": frozenset({"a"})}
    assert _round_trip("result", payload) == ("result", payload)


def _raw_frame(*, magic=None, version=None, build=BUILD, kind="result",
               body=None, length=None):
    body = pickle.dumps({"ok": 1}, protocol=5) if body is None else body
    header = bp._HEADER.pack(
        bp._MAGIC if magic is None else magic,
        bp.PROTOCOL_VERSION if version is None else version,
        build.encode("ascii"),
        kind.encode("ascii").ljust(16, b"\0"),
        len(body) if length is None else length)
    return header + body


@pytest.mark.parametrize("case", ["magic", "version", "kind", "oversize",
                                  "truncated", "build"])
def test_a_malformed_frame_is_refused(case):
    """Detects: a frame from another protocol, an older or newer child, an
    unknown message, an oversized claim (a 64 MiB+ allocation) or a cut-off
    reply being accepted as a result."""
    if case == "magic":
        raw = _raw_frame(magic=b"NOTBULK!")
    elif case == "version":
        raw = _raw_frame(version=bp.PROTOCOL_VERSION + 1)
    elif case == "kind":
        raw = _raw_frame(kind="exec")
    elif case == "oversize":
        raw = _raw_frame(length=bp.MAX_FRAME_BYTES + 1)
    elif case == "truncated":
        raw = _raw_frame()[:-3]
    else:
        raw = _raw_frame(build="b" * 64)
    r, w = _pipe()
    os.write(w, raw)
    os.close(w)
    try:
        with pytest.raises(bp.ProtocolError):
            bp.read_frame(r, build=BUILD)
    finally:
        os.close(r)


def test_an_oversized_payload_is_refused_at_the_writer():
    """Detects: a writer emitting a frame the reader must refuse anyway (a
    reply that can never be accepted, discovered only after the child's
    work)."""
    r, w = _pipe()
    try:
        with pytest.raises(bp.ProtocolError):
            bp.write_frame(w, "result", b"x" * (bp.MAX_FRAME_BYTES + 1),
                           build=BUILD)
    finally:
        os.close(r)
        os.close(w)


def test_the_restricted_unpickler_refuses_a_foreign_global():
    """Detects: a reply that can name an arbitrary callable (os.system) and
    run it in the dashboard when it is read."""
    class Evil:
        def __reduce__(self):
            return (os.system, ("true",))
    body = pickle.dumps(Evil(), protocol=5)
    r, w = _pipe()
    os.write(w, _raw_frame(body=body))
    os.close(w)
    try:
        with pytest.raises(bp.ProtocolError):
            bp.read_frame(r, build=BUILD)
    finally:
        os.close(r)


def test_a_nonempty_nested_stats_result_round_trips_exactly(tmp_path,
                                                            monkeypatch):
    """Detects: the result transport dropping the fields the dashboard
    certifies from (path sets, barrier keys and targets, terminal deferrals,
    drain requests, the whole-walk scope and its witness, discovery pairs),
    as the transcript-rebuild serializer does, or the walk report's alias
    mapping, which is excluded from its equality."""
    from conftest import load_script, redirect_paths
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    cache = sys.modules["_cctally_cache"]
    source_predicate = sys.modules.get("_lib_source_predicate")
    if source_predicate is None:
        import _lib_source_predicate as source_predicate
    scope = cache._CodexPruneScope(
        configured_root_keys=frozenset({"root1", "root2"}),
        recognized_root_keys=frozenset({"root1"}))
    stats = cache.CodexIngestStats(
        files_total=3, files_processed=2, rows_changed=7,
        failed_paths={"/r/a.jsonl"},
        barrier_deferred_keys={"/r/b.jsonl": frozenset({"k1", "k2"})},
        barrier_deferred_targets={"/r/b.jsonl": ((1, 2, 3), True)},
        barrier_published_paths={"/r/c.jsonl"},
        barrier_retry_causes={"uncovered"},
        barrier_keys_terminal=1,
        barrier_terminal_keys={"/r/d.jsonl": frozenset({"k3"})},
        drain_requested=("_codex-prune-drain",),
        skip_reasons={"bad-timestamp": 2},
        whole_walk_scope=scope,
        whole_walk_scope_observed_at=12.5,
        whole_walk_discovered=(("/r/a.jsonl", "root1"),),
        whole_walk_retired_witness=(frozenset({"K"}), frozenset({"/old"})),
        heal_examined=frozenset({"/r/a.jsonl"}),
    )
    report = source_predicate.WalkReport(alias=True,
                                         aliases={"/r/link": (10, 20, 30)})
    effect = bp.Effect("launch:prune-drain", {"inOrder": True})
    result = bp.BulkResult(
        stats=stats, walk_report=report, retention_outcome=None,
        retention_ledger=[], retention_operations=[], effects=[effect],
        total_changes=9, counters={"rows": 7}, spans=[], write_bytes=4096,
        pause_s=0.5)
    kind, back = _round_trip("result", result)
    assert kind == "result"
    assert back.stats == stats
    assert type(back.stats) is cache.CodexIngestStats
    assert back.stats.whole_walk_scope == scope
    assert back.stats.barrier_terminal_keys == {"/r/d.jsonl": frozenset({"k3"})}
    assert back.walk_report == report
    assert back.walk_report.aliases == {"/r/link": (10, 20, 30)}, \
        "the alias mapping is compared explicitly: it is not in equality"
    assert back.effects == [effect]
    assert (back.total_changes, back.write_bytes, back.pause_s) == (9, 4096,
                                                                    0.5)


def test_a_typed_failure_round_trips_with_its_effects():
    """Detects: a failure reply losing the launch obligations captured
    before it (a StatsEpochRebuildDeferred that delivers no rebuild)."""
    failure = bp.BulkFailure(
        exc_class="StatsEpochRebuildDeferred", sqlite_family=None,
        origin="operation", message="pending", refusal=None,
        effects=[bp.Effect("launch:stats-epoch-rebuild", {})])
    kind, back = _round_trip("failure", failure)
    assert kind == "failure" and back == failure


def test_a_request_round_trips():
    """Detects: the child receiving different arguments, paths, policies or
    identities than the parent recorded at admission."""
    request = bp.BulkRequest(
        operation="codex-accounting",
        args={"only_paths": frozenset({"/r/a.jsonl"}), "rebuild": False},
        data_dir="/data", codex_roots=("/codex",), claude_dir="/claude",
        wait_policy="unbounded", quota_reconcile_armed=True, cpu_duty=0.35,
        trace_armed=False,
        identities=(bp.StoreIdentity("cache", 1, 2),),
        build=BUILD, budget="bulk-accounting")
    assert _round_trip("request", request) == ("request", request)


def test_build_identity_covers_the_entry_point_and_every_module(tmp_path):
    """Detects: an in-place install that replaced `bin/` mid-run going
    unnoticed because the identity misses the entry point or a module."""
    (tmp_path / "cctally").write_text("main")
    (tmp_path / "_a.py").write_text("a")
    (tmp_path / "_b.py").write_text("b")
    (tmp_path / "notes.txt").write_text("ignored")
    first = bp.build_identity(tmp_path)
    assert len(first) == 64 and int(first, 16) >= 0
    (tmp_path / "notes.txt").write_text("changed")
    assert bp.build_identity(tmp_path) == first
    for name, text in (("cctally", "main2"), ("_b.py", "b2")):
        original = (tmp_path / name).read_text()
        (tmp_path / name).write_text(text)
        assert bp.build_identity(tmp_path) != first, name
        (tmp_path / name).write_text(original)
    assert bp.build_identity(tmp_path) == first
    (tmp_path / "_c.py").write_text("c")
    assert bp.build_identity(tmp_path) != first


def test_spawn_capture_is_inactive_outside_a_child_and_records_in_order():
    """Detects: a dashboard launch captured instead of spawned (lost
    maintenance), or a child's launches recorded out of emission order."""
    assert not bp.capture_active()
    with pytest.raises(bp.SpawnCaptureError):
        bp.capture_launch("prune-drain", {})
    with bp._capture_scope() as effects:
        assert bp.capture_active()
        bp.capture_launch("replay-drain", {"short": False})
        bp.capture_launch("stats-epoch-rebuild", {})
        with pytest.raises(ValueError):
            bp.capture_launch("not-a-role", {})
    assert not bp.capture_active()
    assert [e.kind for e in effects] == ["launch:replay-drain",
                                        "launch:stats-epoch-rebuild"]
