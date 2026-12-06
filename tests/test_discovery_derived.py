"""#789/#863 Task B T4: derived work under coverage (spec §5.7, F18).

With routine full walks gone, every piece of work that ran only inside a full
pass gets a trigger keyed to its own input or cadence. Each case here is RED
against a candidate that only drops full walks: a covered `caught_up`
iteration runs no sync at all, so anything left inside the syncs never runs.
"""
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

import _lib_discovery_producer as dp  # noqa: E402
import _lib_ingest_frontier as frontier  # noqa: E402
from test_discovery_consumers import _assistant, live  # noqa: F401,E402


def _plan(mode, *, covered, paths=()):
    return frontier.FrontierPlan(
        "codex", mode, paths=frozenset(paths),
        discovery=frontier.DiscoveryContext(
            covered, ("e", 1), "pop", (1, 1), "roots", frozenset()))


# ── the Codex quota projection (first row of §5.7) ─────────────────────────

@pytest.mark.parametrize("mode,covered,expected", [
    ("caught_up", True, 1),
    ("targeted", True, 1),
    ("full", True, 1),
    ("caught_up", False, 0),
    ("targeted", False, 0),
])
def test_every_covered_codex_iteration_reconciles_the_quota_projection(
        live, monkeypatch, mode, covered, expected):
    """Detects (F18): a stats-side projection loss, a rebuilt projector or an
    overdue verification that waits forever for a Codex commit, because a
    covered caught-up iteration never reaches the post-ingest reconcile; and
    (F9) an uncovered iteration that gains a reconcile it never made."""
    quota = sys.modules["_cctally_quota"]
    calls = []
    monkeypatch.setattr(quota, "reconcile_codex_quota_projection",
                        lambda **kw: calls.append(kw))
    live.cache.discovery_derived_triggers(
        "accounting", "codex", _plan(mode, covered=covered))
    assert len(calls) == expected
    # Exactly as the post-ingest callers call it: inline, every root.
    assert all(kw == {} for kw in calls)


def test_a_failing_reconcile_does_not_fail_the_iteration(live, monkeypatch):
    """Detects: a projector error raised into the owner's tick (the store
    recovery would then restart the accounting family for a stats fault)."""
    quota = sys.modules["_cctally_quota"]

    def boom(**kw):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(quota, "reconcile_codex_quota_projection", boom)
    live.cache.discovery_derived_triggers(
        "accounting", "codex", _plan("caught_up", covered=True))


# ── pricing re-materialization (#302) ──────────────────────────────────────

@pytest.mark.parametrize("stored,expected", [
    ("2000-01-01", ("full", "pricing_changed")),   # older: re-materialize
    (None, ("caught_up", "none")),                  # current
    ("2999-12-31", ("caught_up", "none")),          # newer: refused, no loop
])
def test_a_pricing_change_rematerializes_on_a_caught_up_plan(
        live, monkeypatch, stored, expected):
    """Detects (F18): a new binary's pricing never reaching a covered
    dashboard's rollup (no full pass ever runs to arm it), and a newer
    store's fingerprint that would force a full walk on every tick."""
    cache = live.cache
    conv = live.ns["open_conversations_db"]()
    try:
        value = cache.PRICING_SNAPSHOT_DATE if stored is None else stored
        conv.execute(
            "INSERT INTO cache_meta(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (cache.CONVERSATION_ROLLUP_PRICING_FP_KEY, value))
        conv.commit()
        caught_up = frontier.FrontierPlan(
            "claude", "caught_up", discovery=frontier.DiscoveryContext(
                True, ("e", 1), "pop", (1, 1), "roots", frozenset()))
        monkeypatch.setattr(cache._ingest_frontier, "plan_discovery",
                            lambda *a, **kw: caught_up)
        owner = cache._discovery_owner("transcripts")
        plan = cache.discovery_plan(owner, "claude", "transcripts", conv,
                                    role="holder")
        assert (plan.mode, plan.reason) == expected
    finally:
        conv.close()


# ── Codex rollup attribution (#972 §5.4) ───────────────────────────────────

def _codex_rollout(live, monkeypatch, *, cwd):
    from _codex_zstd_fixtures import conversation_records, write_rollout
    home = live.app.parent.parent.parent / "codex"
    monkeypatch.setenv("CODEX_HOME", str(home))
    path = (home / "sessions" / "2026" / "07" / "20"
            / "rollout-2026-07-20T10-00-00-0199aaaa-bbbb-7ccc-8ddd-"
              "eeeeffff0001.jsonl")
    write_rollout(path, conversation_records(1, session_id="thread-1",
                                             cwd=cwd))
    return path


def _revision(conn) -> "str | None":
    row = conn.execute(
        "SELECT value FROM main.cache_meta WHERE key=?",
        (live_revision_key(),)).fetchone()
    return None if row is None else row[0]


def live_revision_key():
    return sys.modules["_cctally_cache"].CODEX_THREAD_METADATA_REVISION_KEY


def test_ingesting_thread_metadata_bumps_the_revision(live, monkeypatch):
    """Detects (F18): a thread-metadata change accounting accepts that the
    covered conversation owner learns of only at its 120 s cadence (or
    never, when the change and the cadence are both missed)."""
    _codex_rollout(live, monkeypatch, cwd=str(live.project))
    before = _revision(live.conn)
    live.cache.sync_codex_cache(live.conn)
    after = _revision(live.conn)
    assert after is not None and after != before
    live.cache.sync_codex_cache(live.conn)
    assert _revision(live.conn) == after, "an unchanged rollout is no change"


def test_the_rollup_attribution_is_due_on_a_revision_or_its_cadence(live):
    """Detects (F18): a removed worktree (no event under the watched roots)
    never re-attributed, or a detector running on every 5 s tick."""
    cache = live.cache
    conv = live.ns["open_conversations_db"]()
    try:
        state = cache.CodexRollupAttributionClock()
        assert state.due(conv, now=0.0), "the first pass compares once"
        state.ran(conv, now=0.0)
        assert not state.due(conv, now=60.0)
        assert state.due(conv, now=cache.CODEX_ROLLUP_ATTRIBUTION_CADENCE_S)
        state.ran(conv, now=200.0)
        live.conn.execute(
            "INSERT INTO cache_meta(key, value) VALUES(?, '9') "
            "ON CONFLICT(key) DO UPDATE SET value='9'",
            (live_revision_key(),))
        live.conn.commit()
        assert state.due(conv, now=201.0), "a revision bump is due at once"
    finally:
        conv.close()


def test_a_reconcile_only_conversation_pass_reattributes_a_drifted_rollup(
        live, monkeypatch, tmp_path):
    """Detects (F18): a covered caught-up conversation pass that never runs
    the drift detector (it runs only when ``only_paths is None``), so a
    thread whose working directory changed keeps its old project forever.
    The detector's comparisons are counted (`rollup_checks`)."""
    first = tmp_path / "first-worktree"
    first.mkdir()
    _codex_rollout(live, monkeypatch, cwd=str(first))
    live.cache.sync_codex_cache(live.conn)
    conv = live.ns["open_conversations_db"]()
    try:
        live.cache.sync_codex_conversations(conv)
        before = conv.execute(
            "SELECT project_key FROM main.codex_conversation_rollups"
        ).fetchall()
        assert len(before) == 1
        second = tmp_path / "second-worktree"
        second.mkdir()
        live.conn.execute(
            "UPDATE codex_conversation_threads SET cwd=?", (str(second),))
        live.conn.commit()
        work = sys.modules["_lib_work_counters"]
        work.reset()
        live.cache.sync_codex_conversations(conv, only_paths=set(),
                                            reconcile_rollups=True)
        after = conv.execute(
            "SELECT project_key FROM main.codex_conversation_rollups"
        ).fetchall()
        assert after != before
        assert sum(work.snapshot().get(work.ROLLUP_CHECKS, {}).values()) >= 1
    finally:
        conv.close()


# ── orphan heal over candidates ────────────────────────────────────────────

def _orphan_world(live, *, survivors=3):
    live.append("gone.jsonl", _assistant("m0", "r0", session="s-gone"))
    for n in range(survivors):
        live.append(f"kept-{n}.jsonl",
                    _assistant(f"m{n + 1}", f"r{n + 1}", session=f"s-{n}"))
    conv = live.ns["open_conversations_db"]()
    try:
        live.cache.sync_claude_conversations(conv)   # gates B/C's evidence
    finally:
        conv.close()
    live.baseline()
    gone = live.project / "gone.jsonl"
    gone.unlink()
    live.fake.emit(str(gone), {"removed", "is_file"})
    return gone


def _candidates(live):
    return sorted(r[0] for r in live.conn.execute(
        "SELECT path FROM discovery_orphan_candidates"))


def test_a_cli_report_records_a_removal_that_only_the_self_heal_prunes(
        live):
    """Detects (F18/F25): a reporting one-shot that prunes accounting rows
    (no gates), or a covered self-heal that never decides a candidate."""
    gone = _orphan_world(live)
    p = live.holder()
    try:
        live.sync()                                    # a CLI report
        assert _candidates(live) == [str(gone)]
        assert "m0" in live.rows()
        scope = live.cache.orphan_heal_scope(live.conn)
        assert scope == [str(gone)]
        work = sys.modules["_lib_work_counters"]
        work.reset()
        result = live.cache._prune_orphaned_cache_entries(
            live.conn, candidates=scope)
    finally:
        p.release()
    assert result.pruned_files == 1
    assert "m0" not in live.rows()
    assert _candidates(live) == []
    tracked = live.conn.execute(
        "SELECT COUNT(*) FROM session_files").fetchone()[0]
    rows = work.snapshot().get(work.CURSOR_ROWS, {}).get("session_files", 0)
    assert rows < tracked + 1, "named rows only, never the census"


def test_a_refused_candidate_is_retired_as_a_residual(live):
    """Detects: a candidate the gates refuse that is decided again on every
    60 s heal forever."""
    gone = _orphan_world(live)
    # Gate A refuses: a surviving file shares the removed file's session.
    live.append("sibling.jsonl", _assistant("m9", "r9", session="s-gone"))
    p = live.holder()
    try:
        live.sync()
        live.sync()
        result = live.cache._prune_orphaned_cache_entries(
            live.conn, candidates=live.cache.orphan_heal_scope(live.conn))
    finally:
        p.release()
    assert result.pruned_files == 0 and result.residual_paths == [str(gone)]
    assert _candidates(live) == []


def test_the_census_runs_without_coverage_or_past_the_candidate_cap(
        live, monkeypatch):
    """Detects (F9, §5.7): an uncovered dashboard whose self-heal stops
    finding orphans (today's census is the uncovered path), or an estate of
    candidates processed one named path at a time. The census reads count
    as cursor rows (ruling 3)."""
    _orphan_world(live)
    assert live.cache.orphan_heal_scope(live.conn) is None, (
        "no live holder: no coverage")
    p = live.holder()
    try:
        live.sync()
        monkeypatch.setattr(live.cache, "ORPHAN_HEAL_CANDIDATE_CAP", 0)
        assert live.cache.orphan_heal_scope(live.conn) is None
    finally:
        p.release()
    work = sys.modules["_lib_work_counters"]
    work.reset()
    result = live.cache._prune_orphaned_cache_entries(live.conn)
    assert result.pruned_files == 1
    tracked = 3
    assert work.snapshot().get(work.CURSOR_ROWS, {}).get(
        "session_files", 0) >= tracked


def test_cache_sync_prune_orphans_retires_the_candidates_it_decides(live):
    """Detects: `cache-sync --prune-orphans` leaving decided candidates for
    the self-heal to decide again."""
    gone = _orphan_world(live)
    live.append("sibling.jsonl", _assistant("m9", "r9", session="s-gone"))
    p = live.holder()
    try:
        live.sync()
        live.sync()
    finally:
        p.release()
    assert _candidates(live) == [str(gone)]
    result = live.cache._prune_orphaned_cache_entries(live.conn)
    assert result.residual_paths == [str(gone)]
    assert _candidates(live) == []


def test_the_covered_dashboard_self_heal_decides_candidates_only(live):
    """Detects (F18, §5.7): a covered dashboard whose 60 s self-heal still
    runs the estate census (a `stat` per tracked file every minute), or one
    that never decides the accounting consumer's candidates."""
    import importlib
    dash = importlib.import_module("_cctally_dashboard")
    _orphan_world(live)
    work = sys.modules["_lib_work_counters"]
    p = live.holder()
    try:
        live.sync()
        assert _candidates(live)
        work.reset()
        healed = dash._dashboard_self_heal_orphans(skip_sync=False)
        assert healed is not None and healed.pruned_files == 1
        assert _candidates(live) == []
        # The prune rotated the population (F10), so the next tick walks in
        # full and acknowledges again before coverage holds.
        assert live.sync().plan_mode == "full"
        work.reset()
        dash._dashboard_self_heal_orphans(skip_sync=False)
        assert work.snapshot().get(work.CURSOR_ROWS, {}).get(
            "session_files", 0) == 0, "no candidates: no census"
    finally:
        p.release()
