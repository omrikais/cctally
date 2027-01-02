"""One evidence generation across registered consumers (#769 S6, #716 Task A),
and the root set as a part of the certificate.

The accounting frontier is the only consumer since the transcript indexes have
their own owner pass (#945); the coordinator still takes several. The saved
state carries directory identities but not the normalized root set, and
plan-time roots are used only to validate targets, so adding or removing a
configured root with no filesystem change anywhere left an old certificate
looking caught up.
"""
from __future__ import annotations

import pathlib
import sqlite3
import sys
import threading

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
BIN_DIR = REPO_ROOT / "bin"
if str(BIN_DIR) not in sys.path:
    sys.path.insert(0, str(BIN_DIR))

import _lib_ingest_frontier as frontier  # noqa: E402


# ── the coordinator, on its own ────────────────────────────────────────────

@pytest.fixture
def coordinator(tmp_path):
    return frontier.FrontierGenerations(tmp_path / "app")


def test_a_generation_waits_for_every_registered_consumer(coordinator):
    first = coordinator.issue("codex", "accounting")
    joined = coordinator.issue("codex", "conversation")
    assert joined == first, "a second consumer joins the live generation"
    coordinator.acknowledge("codex", "accounting", first)
    assert coordinator.issue("codex", "accounting") == first
    coordinator.acknowledge("codex", "conversation", first)
    assert coordinator.issue("codex", "accounting") != first


def test_a_retired_generation_is_replaced_by_the_next_walk(coordinator):
    first = coordinator.issue("codex", "accounting")
    coordinator.acknowledge("codex", "accounting", first)
    assert coordinator.issue("codex", "accounting") != first


def test_providers_carry_independent_generations(coordinator):
    assert coordinator.issue("codex", "accounting") != coordinator.issue(
        "claude", "accounting")


def test_dropping_a_consumer_lets_the_generation_retire(coordinator):
    """`drop_provider` after a prune must not strand every later generation."""
    first = coordinator.issue("codex", "accounting")
    coordinator.issue("codex", "conversation")
    coordinator.acknowledge("codex", "accounting", first)
    coordinator.drop("codex", "conversation")
    assert coordinator.issue("codex", "accounting") != first


def test_plan_acknowledge_and_drop_are_thread_safe(coordinator):
    """Two dashboard threads reach one coordinator; neither may corrupt it."""
    errors: list[BaseException] = []

    def worker(consumer):
        try:
            for _ in range(200):
                token = coordinator.issue("codex", consumer)
                coordinator.acknowledge("codex", consumer, token)
        except BaseException as exc:  # noqa: BLE001 — reported, not swallowed
            errors.append(exc)

    threads = [
        threading.Thread(target=worker, args=(name,))
        for name in ("accounting", "conversation")
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []


# ── the frontier uses it ─────────────────────────────────────────────────

def _cache_store(path: pathlib.Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path))
    conn.executescript(
        "CREATE TABLE cache_meta (key TEXT PRIMARY KEY, value TEXT);"
        "CREATE TABLE session_files (path TEXT);"
        "CREATE TABLE codex_session_files ("
        "  path TEXT PRIMARY KEY, size_bytes INTEGER, mtime_ns INTEGER,"
        "  last_byte_offset INTEGER, last_ingested_at TEXT,"
        "  ingest_complete INTEGER NOT NULL DEFAULT 1,"
        "  device_id INTEGER, inode INTEGER);"
        "INSERT INTO cache_meta VALUES "
        "('dashboard_codex_full_walk_complete','1');"
    )
    conn.commit()
    return conn


@pytest.fixture
def seeded(tmp_path):
    app_dir = tmp_path / "app"
    app_dir.mkdir()
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    (sessions / "rollout.jsonl").write_text('{"a":1}\n', encoding="utf-8")
    cache = _cache_store(tmp_path / "cache.db")
    yield frontier.DashboardIngestFrontier(app_dir), cache, (sessions,)
    cache.close()


def test_an_accounting_only_process_still_retires_its_generation(seeded):
    accounting, cache, roots = seeded
    assert accounting.seed_provider("codex", cache, roots=roots)
    token = accounting.evidence_generation("codex")
    plan = accounting.plan_provider("codex", cache, roots=roots)
    accounting.commit_provider(plan, cache, roots=roots)
    assert accounting.seed_provider("codex", cache, roots=roots)
    assert accounting.evidence_generation("codex") != token


def test_a_directly_constructed_accounting_frontier_still_works(tmp_path):
    """The benchmarks build one of these with no coordinator in sight."""
    app_dir = tmp_path / "app"
    app_dir.mkdir()
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    cache = _cache_store(tmp_path / "cache.db")
    try:
        state = frontier.DashboardIngestFrontier(app_dir)
        assert state.seed_provider("codex", cache, roots=(sessions,)), (
            state.last_seed_failure)
        assert state.plan_provider(
            "codex", cache, roots=(sessions,)).mode == "caught_up"
    finally:
        cache.close()


# ── the durable stamp ──────────────────────────────────────────────────────

def test_the_store_stamps_the_generation_it_acknowledged(seeded):
    accounting, cache, roots = seeded
    assert accounting.seed_provider("codex", cache, roots=roots)
    assert cache.execute(
        "SELECT value FROM cache_meta WHERE key=?",
        (frontier.frontier_generation_meta_key("codex"),)).fetchone() == (
        accounting.evidence_generation("codex"),)


def test_a_reseed_into_the_stamped_generation_rewrites_nothing(seeded):
    """Detects: a seed that joins the generation its store already carries
    rewriting the identical stamp (#862 I8i: a full-size idle dashboard
    committed the same `dashboard_frontier_generation_*` value to cache.db
    three times per provider per certificate cycle, each commit moving the
    store's write identity that every identity-keyed reuse depends on)."""
    accounting, cache, roots = seeded
    assert accounting.seed_provider("codex", cache, roots=roots)
    token = accounting.evidence_generation("codex")
    statements = []
    cache.set_trace_callback(statements.append)
    try:
        assert accounting.seed_provider("codex", cache, roots=roots)
    finally:
        cache.set_trace_callback(None)
    # Precondition: the second seed joined the same live generation.
    assert accounting.evidence_generation("codex") == token
    key = frontier.frontier_generation_meta_key("codex")
    assert not [s for s in statements if key in s and s.lstrip().upper()
                .startswith(("INSERT", "UPDATE", "REPLACE"))], statements
    assert cache.execute("SELECT value FROM cache_meta WHERE key=?",
                         (key,)).fetchone()[0] == token


# ── root membership is part of the certificate ─────────────────────────────

def test_adding_a_configured_root_forces_recovery(seeded, tmp_path):
    accounting, cache, roots = seeded
    assert accounting.seed_provider("codex", cache, roots=roots)
    extra = tmp_path / "second-sessions"
    extra.mkdir()
    plan = accounting.plan_provider("codex", cache, roots=(*roots, extra))
    assert (plan.mode, plan.reason) == ("full", "root_membership_changed")


def test_removing_a_configured_root_forces_recovery(seeded, tmp_path):
    accounting, cache, roots = seeded
    extra = tmp_path / "second-sessions"
    extra.mkdir()
    assert accounting.seed_provider("codex", cache, roots=(*roots, extra))
    plan = accounting.plan_provider("codex", cache, roots=roots)
    assert (plan.mode, plan.reason) == ("full", "root_membership_changed")


def test_reordering_the_same_roots_is_not_a_change(seeded, tmp_path):
    """Membership, not order. A reordered `$CODEX_HOME` changes nothing."""
    accounting, cache, roots = seeded
    extra = tmp_path / "second-sessions"
    extra.mkdir()
    assert accounting.seed_provider("codex", cache, roots=(*roots, extra))
    plan = accounting.plan_provider("codex", cache, roots=(extra, *roots))
    assert plan.mode == "caught_up", plan.reason


# ── the registry substitution survives a test body's own monkeypatch.undo ──

def test_the_registry_isolation_is_not_undone_by_an_in_body_undo(monkeypatch):
    """`tests/conftest.py`'s substitution must outlive `monkeypatch.undo()`.

    `monkeypatch` is ONE function-scoped instance shared by every fixture and
    by the test function of an item, so a body that calls `undo()` reverts
    every substitution the conftest fixtures made as well as its own. About
    fifteen modules in this estate call it. When the frontier registry was
    substituted through `monkeypatch`, such a body restored the REAL
    coordinator registry mid-test, and anything it registered afterwards
    leaked into the next test and was reported against that test rather than
    against the one that wrote it.

    The substitution therefore must not go through `monkeypatch`. The property
    the substitution has to keep is separate and is asserted by
    `tests/_pytest_isolation_plugin.py`: the real registry object is never
    mutated, so its identity and its length both survive the item.
    """
    import _lib_ingest_frontier as isolated_frontier

    substituted = isolated_frontier._FRONTIER_GENERATIONS
    monkeypatch.undo()
    assert isolated_frontier._FRONTIER_GENERATIONS is substituted
    # Whatever this test registers must stay inside the substituted registry.
    isolated_frontier._FRONTIER_GENERATIONS["written-by-this-test"] = object()


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(pytest.main([__file__, "-v"]))
