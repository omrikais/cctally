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

@pytest.mark.parametrize("mode,covered,expected", [("caught_up", True, 1)])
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
    """Detects (F18): a thread-metadata change that accounting accepts and
    that no reader of the revision learns of."""
    _codex_rollout(live, monkeypatch, cwd=str(live.project))
    before = _revision(live.conn)
    live.cache.sync_codex_cache(live.conn)
    after = _revision(live.conn)
    assert after is not None and after != before
    live.cache.sync_codex_cache(live.conn)
    assert _revision(live.conn) == after, "an unchanged rollout is no change"


# ── orphan heal over candidates ────────────────────────────────────────────

def _orphan_world(live, *, survivors=3):
    live.append("gone.jsonl", _assistant("m0", "r0", session="s-gone"))
    for n in range(survivors):
        live.append(f"kept-{n}.jsonl",
                    _assistant(f"m{n + 1}", f"r{n + 1}", session=f"s-{n}"))
    live.baseline()
    gone = live.project / "gone.jsonl"
    gone.unlink()
    live.fake.emit(str(gone), {"removed", "is_file"})
    return gone


def _candidates(live):
    return sorted(r[0] for r in live.conn.execute(
        "SELECT path FROM discovery_orphan_candidates"))


def test_a_cli_report_records_a_removal_that_the_self_heal_looks_at(live):
    """Detects (F18/F25): a covered self-heal that never looks at a removal,
    so its deletion is never confirmed, one that looks at it in every pass,
    or one that deletes what it cost (#945)."""
    gone = _orphan_world(live)
    p = live.holder()
    try:
        live.sync()                                    # a CLI report
        assert _candidates(live) == [str(gone)]
        assert live.cache.orphan_heal_scope(live.conn) == [str(gone)]
        live.cache.observe_orphan_candidates(live.conn)
        assert live.cache.orphan_heal_scope(live.conn) == []
    finally:
        p.release()
    assert live.conn.execute(
        "SELECT path FROM transcript_source_state").fetchall() == [(str(gone),)]
    assert "m0" in live.rows()
    assert _candidates(live) == []


def test_the_self_heal_takes_the_noted_removals_in_parts(live, monkeypatch):
    """Detects (F9, §5.7): a visit that looks at an estate of removals under
    the writer lock at once, or one that forgets the rest."""
    gone = _orphan_world(live)
    assert live.cache.orphan_heal_scope(live.conn) is None, (
        "no live holder: no coverage, and every pass is a full walk")
    other = live.project / "kept-0.jsonl"
    other.unlink()
    live.fake.emit(str(other), {"removed", "is_file"})
    monkeypatch.setattr(live.cache, "ORPHAN_HEAL_CANDIDATE_CAP", 1)
    p = live.holder()
    try:
        live.sync()
        assert _candidates(live) == sorted(map(str, (gone, other)))
        for left in (1, 0):
            live.cache.observe_orphan_candidates(live.conn)
            assert len(_candidates(live)) == left
    finally:
        p.release()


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
