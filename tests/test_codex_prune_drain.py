"""#968 T4/T4b: the hook never deletes; the prune drains per identity, fairly."""
from __future__ import annotations

import collections
import datetime as dt
import importlib
import json
import os
import pathlib
import sqlite3
import subprocess
import sys
import time

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
for extra in (REPO_ROOT / "bin", REPO_ROOT / "tests"):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

from conftest import load_script, redirect_paths  # noqa: E402
from _codex_zstd_fixtures import token_records, write_rollout  # noqa: E402
from test_codex_hook_lifecycle import _hook_args  # noqa: E402

import _lib_codex_drain_admission as adm  # noqa: E402

ORPHANS = 3


class Clock:
    def __init__(self):
        self.now = 50_000_000_000_000

    def __call__(self):
        return self.now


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
def estate(tmp_path, monkeypatch):
    """One recognizable root; ORPHANS replaced rollouts plus a keeper.

    #945 6.1: the drain removes only what is counted at another place too.
    These tests are about how it removes, so the proof is given; what proves
    it is in `test_accounting_missing_sources.py`."""
    ns = load_script()
    monkeypatch.setattr(sys.modules["_cctally_cache"],
                        "_codex_counted_elsewhere", lambda *_a, **_k: True)
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    provider = tmp_path / "codex"
    day = provider / "sessions" / "2026" / "07" / "20"
    day.mkdir(parents=True)
    monkeypatch.setenv("CODEX_HOME", str(provider))
    monkeypatch.setitem(ns, "_hook_tick_read_stdin_event", lambda: {
        "event": "Stop", "session_id": "codex-tick",
        "transcript_path": "", "cwd": ""})
    spawned: list[str] = []
    monkeypatch.setattr(sys.modules["_cctally_update"], "_spawn_detached",
                        lambda command: spawned.append(command) or True)
    clock = Clock()
    monkeypatch.setattr(adm, "_monotonic_ns", clock)
    paths = []
    for i in range(ORPHANS + 1):
        p = day / f"rollout-2026-07-20T1{i}-00-00-0199aaaa-bbbb-7ccc-8ddd-eeeeffff00{i:02d}.jsonl"
        records = token_records(2 + i, session_id=f"s{i}")
        # All four identities claim the same quota partition. Each deletion
        # removes its current maximum, exposing the next retained maximum.
        stamp = f"2026-07-20T10:{50 - i:02d}:00.000Z"
        records.extend([
            {"timestamp": stamp, "type": "event_msg", "payload": {
                "type": "token_count", "info": {"rate_limits": {
                    "limit_id": "codex", "limit_name": "codex",
                    "primary": {"used_percent": 10 + i,
                                "window_minutes": 10080,
                                "resets_at": 1785150000}}}}},
        ])
        write_rollout(p, records)
        paths.append(p)
    conn = ns["open_cache_db"]()
    try:
        ns["sync_codex_cache"](conn)
    finally:
        conn.close()
    for p in paths[:ORPHANS]:
        p.unlink()
    return ns, paths, spawned, clock


def _cache(ns):
    return ns["open_cache_db"]()


def _count(ns, sql, params=()):
    conn = _cache(ns)
    try:
        return conn.execute(sql, params).fetchone()[0]
    finally:
        conn.close()


def _seq(ns):
    return int(_count(ns, "SELECT COALESCE(MAX(CAST(value AS INTEGER)),0) "
                          "FROM cache_meta WHERE key='codex_physical_mutation_seq'"))


def _cache_mod():
    return importlib.import_module("_cctally_cache")


def _executor():
    """The prune executor. Bound FIRST in every executor test (review P3-8),
    so on the tree this task starts from the recorded RED is the executor's
    absence (`AttributeError: ... run_codex_prune_drain`), never an earlier
    walk-side failure."""
    return _cache_mod().run_codex_prune_drain


def _without_placement(ns):
    """Skip migration 062, so the drain runs the pre-placement path.

    #973 C15: with placement active an absence prune keeps an identity's
    quota rows (journal-only history survives it), so its deletions change no
    quota projection and leave no `quota_window_change_log` range. The
    settlement (#1034) and the reset-anchor repair (#1033) exist for the
    deletions that path still makes when 062 is pending, failed or skipped,
    and the tests of them run it there."""
    conn = _cache(ns)
    try:
        conn.execute(
            "INSERT OR IGNORE INTO schema_migrations_skipped "
            "(name, skipped_at_utc, reason) VALUES "
            "('062_codex_quota_occurrences', '2026-07-20T00:00:00Z', 'test')")
        conn.commit()
        assert not _cache_mod().codex_quota_placement_active(conn)
    finally:
        conn.close()


@pytest.fixture
def debt_estate(estate):
    """``estate`` with the ORPHANS recorded as prune debt directly, without
    running the walk: the executor tests then depend on nothing the walk-side
    change provides (on 92e06df85 a walk here would already have deleted the
    orphans inline)."""
    ns, paths, spawned, clock = estate
    conn = _cache(ns)
    try:
        for p in paths[:ORPHANS]:
            conn.execute(
                "INSERT INTO codex_prune_debt (source_path, source_root_key, "
                "recorded_at_utc) SELECT path, COALESCE(source_root_key, ''), "
                "'2026-07-20T00:00:00+00:00' FROM codex_session_files "
                "WHERE path=?", (str(p),))
        conn.commit()
    finally:
        conn.close()
    assert _count(ns, "SELECT COUNT(*) FROM codex_prune_debt") == ORPHANS
    return ns, paths, spawned, clock
def test_a_due_hook_records_debt_and_deletes_nothing(estate):
    ns, paths, spawned, _clock = estate
    entries_before = _count(ns, "SELECT COUNT(*) FROM codex_session_entries")
    assert ns["cmd_hook_tick"](_hook_args()) == 0
    # 92e06df85 deletes every orphan's rows inline inside the hook.
    assert _count(ns, "SELECT COUNT(*) FROM codex_session_entries") == entries_before
    assert _count(ns, "SELECT COUNT(*) FROM codex_prune_debt") == ORPHANS
    assert spawned == ["_codex-prune-drain"]


# These tables constitute this fixture's applicable retained tuple. The
# accounting/journal attribution history is append-only and is checked below
# through the mutation ledgers rather than expected to disappear.
_IDENTITY_TABLES = {
    "codex_session_entries": "source_path",
    "quota_window_snapshots": "source_path",
    "codex_conversation_threads": "source_path",
    "codex_session_files": "path",
    "codex_prune_debt": "source_path",
}
_COVERAGE_KEYS = ("codex_journal_coverage_certificate",
                  "codex_journal_coverage_progress")


def _rows(conn, table):
    return sorted((tuple(row) for row in conn.execute(f"SELECT * FROM {table}")),
                  key=repr)


def _seed_coverage(ns):
    """Durable, well-shaped nonempty records; both must die on EVERY delete."""
    import _lib_cache_coverage as coverage

    conn = _cache(ns)
    try:
        vector = (("fixture-segment", 100, 100),)
        cert = coverage.advance(
            None, covered=("fixture-segment", 100),
            applied_through=("fixture-segment", 100), pinned_vector=vector,
            physical_seq=_seq(ns))
        progress = coverage.make_progress(
            pass_id="fixture-pass", started_at=1, chunks=1,
            identity_root=coverage.identity_root(vector),
            physical_seq=_seq(ns), source_roots_digest=coverage.source_roots_digest(
                row[0] for row in conn.execute(
                    "SELECT source_root_key FROM codex_source_roots")),
            covered=("fixture-segment", 100))
        for key, value in zip(_COVERAGE_KEYS, (cert, progress)):
            conn.execute("INSERT OR REPLACE INTO cache_meta VALUES (?,?)",
                         (key, json.dumps(value, sort_keys=True)))
        conn.commit()
        assert _cache_mod().load_codex_journal_coverage_certificate(conn) == cert
        assert _cache_mod().load_codex_recovery_progress(conn) == progress
    finally:
        conn.close()


def _assert_partition_latest_matches_recomputation(ns):
    # Independent Python reduction over the raw observations. Do not call the
    # production summary bootstrap: the same mistake could affect both paths.
    conn = _cache(ns)
    try:
        cursor = conn.execute("SELECT * FROM quota_window_snapshots")
        names = [column[0] for column in cursor.description]
        maxima = {}
        for values in cursor:
            row = dict(zip(names, values))
            assert row["source"] == "codex"  # this fixture has no other provider
            cols = ("source_root_key", "logical_limit_key", "observed_slot",
                    "window_minutes", "limit_id", "limit_name", "observed_model",
                    "account_key")
            raw_key = tuple(row[col] for col in cols) + (
                row["canonical_resets_at_utc"] or row["resets_at_utc"],)
            # The stored keys deliberately use SQLite quote() encoding.
            key = tuple(conn.execute("SELECT quote(?)", (v,)).fetchone()[0]
                        for v in raw_key)
            epoch = int(dt.datetime.fromisoformat(
                row["captured_at_utc"].replace("Z", "+00:00")).timestamp())
            maxima[key] = max(maxima.get(key, epoch), epoch)
        assert maxima, "quota recomputation must remain nonempty (keeper survives)"
        expected = sorted((key + (epoch,) for key, epoch in maxima.items()), key=repr)
        assert _rows(conn, "codex_quota_partition_latest") == expected, (
            "partition-latest differs from independent raw-observation maxima")
    finally:
        conn.close()


class _CommittedPrefix:
    """Observe durable state through a fresh connection at identity boundaries."""
    def __init__(self, ns, paths):
        self.ns = ns
        self.paths = [str(p) for p in paths]
        self.committed = []
        self.seq0 = _seq(ns)
        conn = _cache(ns)
        try:
            self.initial = {t: _rows(conn, t) for t in _IDENTITY_TABLES}
            self.columns = {t: [r[1] for r in conn.execute(f"PRAGMA table_info({t})")]
                            for t in _IDENTITY_TABLES}
            for table, rows in self.initial.items():
                assert rows, f"nonempty {table} is required for this oracle"
            for path in self.paths:
                for table, column in _IDENTITY_TABLES.items():
                    if table == "codex_prune_debt" and path == self.paths[-1]:
                        continue
                    index = self.columns[table].index(column)
                    assert any(row[index] == path for row in self.initial[table]), (
                        table, path)
            self.accounting0 = _rows(conn, "codex_accounting_change_log")
            self.quota0 = _rows(conn, "quota_window_change_log")
            self.accounting_seq0 = int(conn.execute(
                "SELECT value FROM cache_meta WHERE key='codex_accounting_mutation_seq'"
            ).fetchone()[0])
            # #973 C15: with placement active the drain keeps quota history
            # and rebinds the certificate instead of invalidating it.
            self.placement = _cache_mod().codex_quota_placement_active(conn)
        finally:
            conn.close()
        _assert_partition_latest_matches_recomputation(ns)
        _seed_coverage(ns)

    def assert_state(self, *, coverage_present):
        ns = self.ns
        assert _seq(ns) == self.seq0 + len(self.committed), (
            "physical mutation sequence must advance at each committed prefix")
        conn = _cache(ns)
        try:
            for table, column in _IDENTITY_TABLES.items():
                index = self.columns[table].index(column)
                removed = set(self.committed)
                if self.placement and table == "quota_window_snapshots":
                    removed = set()
                expected = [r for r in self.initial[table] if r[index] not in removed]
                assert _rows(conn, table) == expected, (table, self.committed)
            coverage = conn.execute(
                "SELECT key,value FROM cache_meta WHERE key IN (?,?) ORDER BY key",
                _COVERAGE_KEYS).fetchall()
            if self.placement:
                # A pure non-covered deletion rebinds the valid certificate
                # to the sequence it bumped (spec 5.9); nothing is lost.
                assert len(coverage) == 2, coverage
                cert = _cache_mod().load_codex_journal_coverage_certificate(conn)
                assert cert["physicalMutationSeq"] == _seq(ns), (
                    "the certificate must stay bound to the current sequence")
            else:
                assert len(coverage) == (2 if coverage_present else 0), (
                    "durable coverage certificate AND recovery progress must "
                    "be invalidated", coverage)
            entries = self.initial["codex_session_entries"]
            entry_path = self.columns["codex_session_entries"].index("source_path")
            removed_entries = [r for r in entries if r[entry_path] in self.committed]
            accounting = _rows(conn, "codex_accounting_change_log")
            delta = [r for r in accounting if r not in self.accounting0]
            assert len(delta) == len(removed_entries)
            assert collections.Counter(r[4] for r in delta) == collections.Counter(
                r[entry_path] for r in removed_entries)
            assert all(r[2] == "path" for r in delta)
            assert sorted(r[1] for r in delta) == list(range(
                self.accounting_seq0 + 1, self.accounting_seq0 + len(delta) + 1))
            quota_cols = self.columns["quota_window_snapshots"]
            quota_path = quota_cols.index("source_path")
            group = ("source_root_key", "logical_limit_key", "observed_slot",
                     "window_minutes", "resets_at_utc", "canonical_resets_at_utc")
            expected_scopes = collections.Counter(
                tuple(r[quota_cols.index(c)] for c in group)
                for r in self.initial["quota_window_snapshots"]
                if r[quota_path] in self.committed)
            quota_delta = [r for r in _rows(conn, "quota_window_change_log")
                           if r not in self.quota0]
            if self.placement:
                expected_scopes = collections.Counter()
            assert all(r[1] == "delete" and r[8:] == (None,) * 6
                       for r in quota_delta)
            assert collections.Counter(r[2:8] for r in quota_delta) == expected_scopes
        finally:
            conn.close()
        _assert_partition_latest_matches_recomputation(ns)

    def durable_snapshot(self):
        conn = _cache(self.ns)
        try:
            tables = (*_IDENTITY_TABLES, "codex_quota_partition_latest",
                      "codex_accounting_change_log", "quota_window_change_log", "cache_meta")
            return {table: _rows(conn, table) for table in tables}
        finally:
            conn.close()


def test_the_worker_drains_one_identity_per_commit_with_consistent_state(
        debt_estate, monkeypatch):
    drain = _executor()
    ns, paths, _spawned, _clock = debt_estate
    oracle = _CommittedPrefix(ns, paths)
    pending = []
    observed = []

    def precommit(path, root_key):
        # The uncommitted next identity must still be wholly intact for readers.
        oracle.assert_state(coverage_present=True)
        pending.append(path)
        observed.append((path, _seq(ns)))

    def after_finish():
        if not pending:  # the separate final root cleanup also releases admission
            return
        oracle.committed.append(pending.pop())
        oracle.assert_state(coverage_present=False)
        if len(oracle.committed) < ORPHANS:
            _seed_coverage(ns)  # require invalidation again on the next identity

    monkeypatch.setattr(_cache_mod(), "_CODEX_PRUNE_PRECOMMIT_HOOK", precommit)
    monkeypatch.setattr(adm, "_after_finish", after_finish)
    result = drain(wait_for_requests=False)
    assert result.identities_deleted == ORPHANS and result.remaining == 0
    assert observed == [(str(p), oracle.seq0 + i)
                        for i, p in enumerate(paths[:ORPHANS])]
    assert oracle.committed == [str(p) for p in paths[:ORPHANS]]
    oracle.assert_state(coverage_present=False)


def test_a_kill_mid_identity_keeps_the_committed_prefix_and_the_rest_intact(
        debt_estate, monkeypatch):
    drain = _executor()
    ns, paths, _spawned, _clock = debt_estate
    oracle = _CommittedPrefix(ns, paths)
    seen = []
    committed_snapshot = []

    class Killed(BaseException):
        pass

    def precommit(path, root_key):
        oracle.assert_state(coverage_present=True)
        seen.append(path)
        if len(seen) == 2:
            raise Killed()

    def after_finish():
        if len(seen) == 1:
            oracle.committed.append(seen[0])
            oracle.assert_state(coverage_present=False)
            _seed_coverage(ns)
            committed_snapshot.append(oracle.durable_snapshot())

    monkeypatch.setattr(_cache_mod(), "_CODEX_PRUNE_PRECOMMIT_HOOK", precommit)
    monkeypatch.setattr(adm, "_after_finish", after_finish)
    with pytest.raises(Killed):
        drain(wait_for_requests=False)
    assert seen == [str(p) for p in paths[:2]]
    assert oracle.committed == [seen[0]]
    oracle.assert_state(coverage_present=True)
    # Includes every retained tuple, debt, both ledgers, summary, sequence,
    # certificate and recovery progress: the interrupted transaction changed none.
    assert oracle.durable_snapshot() == committed_snapshot[0]


def test_debt_is_not_permission_a_present_candidate_is_dropped(debt_estate):
    drain = _executor()
    ns, paths, _spawned, _clock = debt_estate
    write_rollout(paths[0], token_records(2, session_id="s0"))   # it came back
    result = drain(wait_for_requests=False)
    assert result.identities_dropped == 1
    assert _count(ns, "SELECT COUNT(*) FROM codex_session_entries "
                      "WHERE source_path=?", (str(paths[0]),)) > 0


def test_debt_only_full_walks_are_held_and_rewalk_when_the_debt_clears(
        debt_estate, monkeypatch):
    """Review N3 (spec 5.7, T7 "no perpetual full walk"): pending debt
    withholds the certificate, so a dashboard re-planned a full walk on every
    tick until the drain finished. A walk clean except for that debt now
    leaves a token, and the frontier walks such a store at most once per
    FRONTIER_DEBT_HOLD_SECONDS, and again at once when the debt reads empty."""
    drain = _executor()
    import _lib_ingest_frontier as frontier  # noqa: PLC0415
    ns, _paths, _spawned, _clock = debt_estate
    now = [1_000_000.0]
    monkeypatch.setattr(frontier, "_now", lambda: now[0])
    roots = tuple(r.walk_root for r in _cache_mod()._codex_provider_roots())
    state = frontier.DashboardIngestFrontier(ns["APP_DIR"] / "frontier-n3")
    walks = []
    walked_at = [None]          # the clock at the last full plan

    def tick(advance=10.0):
        now[0] += advance
        conn = _cache(ns)
        try:
            plan = state.plan_provider("codex", conn, roots=roots)
            if plan.mode == "full":
                walked_at[0] = now[0]
                stats = ns["sync_codex_cache"](conn, maintenance="caller")
                walks.append(stats)
                if frontier.provider_sync_certifiable("full", stats):
                    assert state.seed_provider("codex", conn, roots=roots), (
                        state.last_seed_failure)
            return plan
        finally:
            conn.close()

    plans = [tick() for _ in range(6)]
    assert [p.mode for p in plans] == ["full"] + ["caught_up"] * 5, plans
    assert {p.reason for p in plans[1:]} == {"debt_hold"}
    assert len(walks) == 1 and walks[0].prune_debt_pending == ORPHANS
    assert walks[0].full_walk_debt_only and not walks[0].full_walk_complete
    # The hold lasts no longer than a certificate may (review r3 F5): one
    # second short of FRONTIER_DEBT_HOLD_SECONDS after the full plan the store
    # is still held, and at exactly FRONTIER_DEBT_HOLD_SECONDS it is walked.
    period = frontier.FRONTIER_DEBT_HOLD_SECONDS
    assert tick(walked_at[0] + period - 1.0 - now[0]).reason == "debt_hold"
    assert now[0] - walked_at[0] == period - 1.0 and len(walks) == 1
    assert tick(1.0).mode == "full"
    assert len(walks) == 2 and walks[1].full_walk_debt_only
    assert tick().reason == "debt_hold"
    assert drain(wait_for_requests=False).remaining == 0
    assert _count(ns, "SELECT COUNT(*) FROM codex_prune_debt") == 0
    # An empty debt table ends the hold at once, and that walk certifies.
    assert tick().mode == "full"
    assert len(walks) == 3 and walks[2].full_walk_complete
    assert not walks[2].full_walk_debt_only
    assert _count(ns, "SELECT COUNT(*) FROM cache_meta WHERE key=?",
                  (frontier.CODEX_FULL_WALK_DEBT_ONLY_KEY,)) == 0
    assert tick().mode == "caught_up" and len(walks) == 3
def test_a_request_landing_between_check_and_lock_stops_admission(
        debt_estate, monkeypatch):
    """T4 step 7: a missing admission recheck is a defect. The request lands
    AFTER the first check passed and before any store lock is taken (review
    P2-6): only the after-gate recheck can stop the worker."""
    drain = _executor()
    ns, _paths, _spawned, _clock = debt_estate
    cache_mod = _cache_mod()
    original_admit = adm.admit
    stages: list[str] = []
    lock_calls = {"n": 0}
    real_locks = cache_mod._cache_store_locks

    def counting_locks():
        lock_calls["n"] += 1
        return real_locks()

    def racing_admit(app_dir, try_locks, release_locks, *, on_check=None):
        def stage(name):
            stages.append(name)
            if name == "after-gate" and stages.count("after-gate") == 1:
                # `on_check` runs before the check reads the requests, so the
                # first check ("before-gate") already passed with none fresh.
                adm.publish_waiting_request(app_dir, root_keys=[])
        return original_admit(app_dir, try_locks, release_locks, on_check=stage)

    monkeypatch.setattr(cache_mod, "_cache_store_locks", counting_locks)
    monkeypatch.setattr(adm, "admit", racing_admit)
    result = drain(wait_for_requests=False)
    assert stages[:2] == ["before-gate", "after-gate"]
    assert "after-store-locks" not in stages
    assert lock_calls["n"] == 0                     # no lock taken after the request
    assert result.identities_deleted == 0 and result.yielded >= 1
    assert _count(ns, "SELECT COUNT(*) FROM codex_prune_debt") == ORPHANS
    gate = adm.DrainGate(ns["APP_DIR"])
    assert gate.try_acquire()                       # the gate was released
    gate.release()


# ── #970 T5: archive moves, strict absence and the deletion witness ─────────

def _archive_name(i: int, day: str = "20") -> str:
    return (f"rollout-2026-07-{day}T0{i}-00-00-"
            f"0199aaaa-bbbb-7ccc-8ddd-eeeeffff09{i:02d}.jsonl")


def _archive_records(i: int, turns: int = 3) -> list:
    """A rollout that feeds accounting and quota (a weekly account-level
    window). Fewer ``turns`` is
    a byte prefix of more."""
    from _codex_zstd_fixtures import conversation_records
    records = conversation_records(turns, session_id=f"0199aaaa-arch-{i:04d}",
                                   label=f"arch{i}")
    for record in records:
        payload = record.get("payload", {})
        if payload.get("type") == "token_count":
            payload["info"]["rate_limits"] = {
                "limit_id": "codex", "limit_name": "codex",
                "primary": {"used_percent": 20 + i, "window_minutes": 10080,
                            "resets_at": 1785150000}}
    return records


def _sync(ns):
    conn = _cache(ns)
    try:
        ns["sync_codex_cache"](conn)
    finally:
        conn.close()


def _owe_drain(ns, path):
    """Debt that an older version recorded for a rollout it did not find
    (#945: the walk plans it only for a proven move)."""
    conn = _cache(ns)
    try:
        conn.execute(
            "INSERT INTO codex_prune_debt (source_path, source_root_key, "
            "recorded_at_utc) SELECT path, source_root_key, '2026-07-21' "
            "FROM codex_session_files WHERE path=?", (str(path),))
        conn.commit()
    finally:
        conn.close()


def _drain():
    return _cache_mod().run_codex_prune_drain(wait_for_requests=False)


_ARCHIVE_ROWS = (
    ("codex_session_entries", "source_path"),
    ("quota_window_snapshots", "source_path"),
    ("codex_conversation_threads", "source_path"),
)


def _identity_state(ns, path) -> dict:
    """Every derived row of one identity, plus its cursor without ``container_path`` (the one column a move may write) and
    without ``source_ctime_ns`` (#789 D7: a rename moves the ctime, and a
    metadata-only change refreshes that evidence by design)."""
    out = {}
    cursor = "codex_session_files"
    conn = _cache(ns)
    try:
        for table, column in _ARCHIVE_ROWS:
            out[table] = [tuple(r) for r in conn.execute(
                f"SELECT * FROM {table} WHERE {column}=? ORDER BY rowid",
                (str(path),))]
        cols = [r[1] for r in conn.execute(f"PRAGMA table_info({cursor})")
                if r[1] not in ("container_path", "source_ctime_ns")]
        out[cursor] = [tuple(r) for r in conn.execute(
            f"SELECT {', '.join(cols)} FROM {cursor} WHERE path=?",
            (str(path),))]
    finally:
        conn.close()
    return out


def _debt(ns) -> set:
    conn = _cache(ns)
    try:
        return {r[0] for r in conn.execute(
            "SELECT source_path FROM codex_prune_debt")}
    finally:
        conn.close()


@pytest.fixture
def archive_estate(tmp_path, monkeypatch):
    """A native home with a target and a keeper ingested from
    ``sessions/2026/07/20``, and an ``archived_sessions``."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    provider = tmp_path / "codex"
    day = provider / "sessions" / "2026" / "07" / "20"
    day.mkdir(parents=True)
    archive = provider / "archived_sessions"
    archive.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(provider))
    monkeypatch.setattr(sys.modules["_cctally_update"], "_spawn_detached",
                        lambda command: True)
    target, keeper = day / _archive_name(1), day / _archive_name(2)
    write_rollout(target, _archive_records(1))
    write_rollout(keeper, _archive_records(2))
    _sync(ns)
    state = _identity_state(ns, target)
    assert all(state[t] for t, _c in _ARCHIVE_ROWS)
    return ns, provider, day, archive, target, keeper


def test_move_after_ingest_keeps_history(archive_estate):
    """#970 R1 (AC3): archiving a rollout cctally had ingested from
    `sessions/` turned its identity into an orphan, and the prune drain
    deleted its whole history — usage, cost and quota. After the move and the
    drain every derived row must be identical."""
    ns, _provider, _day, archive, target, _keeper = archive_estate
    before = _identity_state(ns, target)
    moved = archive / target.name
    os.rename(target, moved)
    _sync(ns)
    _drain()
    _sync(ns)
    after = _identity_state(ns, target)
    # 16b055cae: the drain found no container beside the logical path and
    # deleted every family (the comparison shows empty lists).
    assert after == before
    conn = _cache(ns)
    try:
        assert conn.execute(
            "SELECT container_path FROM codex_session_files WHERE path=?",
            (str(target),)).fetchone() == (str(moved),)
    finally:
        conn.close()


def test_stale_debt_for_archived_identity_is_dropped(archive_estate):
    """Debt an older binary recorded before an archive move (or for an
    archived identity it could not see) must be dropped, never acted on: the
    rollout is present in the archive, so deleting it loses its history.
    Non-regression pin: I1's root-aware selection already finds it present;
    this guards the strict-absence rewrite of the drain."""
    ns, _provider, _day, archive, target, _keeper = archive_estate
    before = _identity_state(ns, target)
    os.rename(target, archive / target.name)
    _owe_drain(ns, target)
    result = _drain()
    assert result.identities_dropped == 1
    assert result.identities_deleted == 0
    assert _debt(ns) == set()
    assert _identity_state(ns, target) == before


def test_inaccessible_archive_keeps_debt_and_rows(archive_estate):
    """A rollout moved into an archive directory cctally cannot read is not
    proved absent: a lenient check reads the stat error as absence and the
    drain deleted its history. Its debt and rows must survive until the
    archive is readable again, when the debt is dropped."""
    ns, _provider, _day, archive, target, _keeper = archive_estate
    before = _identity_state(ns, target)
    os.rename(target, archive / target.name)
    os.chmod(archive, 0)
    try:
        _sync(ns)
        _owe_drain(ns, target)
        assert _debt(ns) == {str(target)}
        result = _drain()
        # BASE: the lenient selection read EACCES as absent and deleted.
        assert _identity_state(ns, target) == before
        assert _debt(ns) == {str(target)}
        assert result.remaining == 1
    finally:
        os.chmod(archive, 0o755)
    result = _drain()
    assert result.identities_dropped == 1
    assert _identity_state(ns, target) == before


def test_dangling_archive_link_keeps_debt_and_rows(archive_estate, tmp_path):
    """#970 N2: an `archived_sessions` symlinked to a volume that is not
    mounted reads as a missing directory to a following stat, so both
    witnesses agreed on "missing", the strict probe found nothing, and the
    drain deleted the history of a rollout that was merely archived onto
    the absent volume. A dangling link is unknown, never absence: the debt
    and the rows must survive until the volume returns, when the debt is
    dropped. A directory that genuinely does not exist still witnesses as
    missing."""
    ns, _provider, _day, archive, target, _keeper = archive_estate
    cc = _cache_mod()
    assert cc._codex_directory_witness(tmp_path / "never-created") == "missing"
    before = _identity_state(ns, target)
    volume = tmp_path / "unmounted" / "archived_sessions"
    in_flight = tmp_path / "in-flight.jsonl"
    os.rename(target, in_flight)
    archive.rmdir()
    archive.symlink_to(volume)
    _sync(ns)
    _owe_drain(ns, target)
    assert _debt(ns) == {str(target)}
    result = _drain()
    # BASE: both witnesses read "missing", so the drain deleted.
    assert result.identities_deleted == 0
    assert _identity_state(ns, target) == before
    assert _debt(ns) == {str(target)}
    volume.mkdir(parents=True)
    os.rename(in_flight, volume / target.name)
    result = _drain()
    assert result.identities_dropped == 1
    assert _identity_state(ns, target) == before


def test_dangling_sessions_link_keeps_debt_and_rows(archive_estate, tmp_path):
    """#970 V2: the twin of N2 one level up. A rollout cctally accepted in the
    archive is unarchived back into `sessions/`, which is symlinked to a
    volume that is then unmounted. Every dated directory under the dangling
    link fails a following stat with ENOENT, so the dated witness read
    "missing" on both passes, the archive witness was unchanged, the strict
    probe found nothing, the deletion witness (the readable archive, its
    accepted location) authorized it, and the drain deleted the history of
    a rollout that was merely on the absent volume. A directory under a
    dangling link is unknown, never absence: the debt and the rows must
    survive until the volume returns, when the debt is dropped. A directory
    genuinely missing under real directories still witnesses as missing."""
    ns, provider, day, archive, target, _keeper = archive_estate
    cc = _cache_mod()
    assert cc._codex_directory_witness(day / "21" / "22") == "missing"
    before = _identity_state(ns, target)
    os.rename(target, archive / target.name)
    # An archived rollout keeps the root recognizable once `sessions/` goes.
    write_rollout(archive / _archive_name(3), _archive_records(3))
    _sync(ns)                       # accepted in the archive
    assert _identity_state(ns, target) == before
    os.rename(archive / target.name, target)   # unarchived onto the volume
    sessions = provider / "sessions"
    volume = tmp_path / "unmounted" / "sessions"
    in_flight = tmp_path / "in-flight-sessions"
    os.rename(sessions, in_flight)
    sessions.symlink_to(volume)          # the volume is unmounted
    # Debt recorded before the unmount outlives it.
    _owe_drain(ns, target)
    assert _debt(ns) == {str(target)}
    result = _drain()
    # BASE: the dated witness read "missing" twice, so the drain deleted.
    assert result.identities_deleted == 0
    assert _identity_state(ns, target) == before
    assert _debt(ns) == {str(target)}
    assert cc._codex_directory_witness(day) is None
    volume.parent.mkdir(parents=True)
    os.rename(in_flight, volume)         # the volume returns
    result = _drain()
    assert result.identities_dropped == 1
    assert _identity_state(ns, target) == before


def test_unarchive_during_probe_keeps_debt(archive_estate, monkeypatch, tmp_path):
    """A move that races the probes (the dated candidates probed before the
    rename lands, the archive after it) reads as absent to an unwitnessed
    check, which deleted a rollout that was merely moving. The changed
    directory witness must keep the debt and the rows."""
    ns, _provider, day, _archive, target, _keeper = archive_estate
    before = _identity_state(ns, target)
    in_flight = tmp_path / "in-flight.jsonl"
    os.rename(target, in_flight)
    _sync(ns)
    _owe_drain(ns, target)
    assert _debt(ns) == {str(target)}
    cc = _cache_mod()
    landed: list[str] = []

    def unarchive_lands(path):
        if path == str(target) and in_flight.exists():
            os.rename(in_flight, target)   # modifies the dated directory
            landed.append(path)

    monkeypatch.setattr(cc, "_CODEX_ABSENCE_PROBE_HOOK", unarchive_lands,
                        raising=False)
    result = _drain()
    # BASE: no witness, so the drain deleted the "absent" identity.
    assert len(landed) == 1
    assert result.identities_deleted == 0
    assert _debt(ns) == {str(target)}
    assert _identity_state(ns, target) == before
    monkeypatch.setattr(cc, "_CODEX_ABSENCE_PROBE_HOOK", None, raising=False)
    result = _drain()
    assert result.identities_dropped == 1
    assert _identity_state(ns, target) == before


def _archive_first(ns, provider, i: int, *, compressed: bool):
    """An archive-only rollout whose dated directory (07/19) never existed."""
    from _codex_zstd_fixtures import compress_in_place
    archived = provider / "archived_sessions" / _archive_name(i, "19")
    write_rollout(archived, _archive_records(i))
    if compressed:
        archived = compress_in_place(archived)
    logical = provider / "sessions" / "2026" / "07" / "19" / _archive_name(i, "19")
    assert not logical.parent.exists()
    return archived, logical


@pytest.mark.parametrize("compressed", [True])
def test_an_archive_first_rollout_that_is_gone_keeps_its_costs(
        archive_estate, compressed):
    """The costs of a rollout that was deleted from the archive, and whose
    dated directory never existed, stay beside the keeper's (#945)."""
    ns, provider, _day, _archive, _target, keeper = archive_estate
    archived, logical = _archive_first(ns, provider, 5, compressed=compressed)
    _sync(ns)
    state = _identity_state(ns, logical)
    assert state["codex_session_entries"] and state["quota_window_snapshots"]
    keeper_before = _identity_state(ns, keeper)
    archived.unlink()
    _sync(ns)
    assert _debt(ns) == set()
    _drain()
    assert _identity_state(ns, logical) == state
    assert _identity_state(ns, keeper) == keeper_before


def _quota_rows(path, root, limit_key, count, start=0):
    return [
        ("codex", root, path, start + i,
         f"2026-07-20T{(start + i) // 3600 % 24:02d}:"
         f"{(start + i) // 60 % 60:02d}:{(start + i) % 60:02d}Z",
         "primary", limit_key, "codex", None, 300, 10.0,
         "2026-07-21T00:00:00Z")
        for i in range(count)
    ]


def _root_qualified_delete_steps(tmp_path, others):
    ns = load_script()
    conn = sqlite3.connect(tmp_path / f"quota-{others}.db")
    try:
        ns["_cctally_db"]._apply_cache_schema(conn)
        sql = (
            "INSERT INTO quota_window_snapshots (source, source_root_key, "
            " source_path, line_offset, captured_at_utc, observed_slot, "
            " logical_limit_key, limit_id, limit_name, window_minutes, "
            " used_percent, resets_at_utc) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)")
        root = "a" * 32
        conn.executemany(sql, _quota_rows("/r/target.jsonl", root,
                                          "limit-target", 10))
        # The other rows share the root but not the partition, so only the
        # DELETE's own access path can grow with them.
        for n in range(0, others, 100):
            conn.executemany(sql, _quota_rows(
                f"/r/other-{n}.jsonl", root, "limit-other", 100, start=n))
        conn.commit()
        counter = [0]

        def tick():
            counter[0] += 1
            return 0

        import _cctally_cache

        conn.set_progress_handler(tick, 1)
        _cctally_cache._delete_codex_file_derived_rows(
            conn, "/r/target.jsonl", source_root_key=root,
            match_source_root=True)
        conn.set_progress_handler(None, 0)
        conn.commit()
        assert conn.execute(
            "SELECT COUNT(*) FROM quota_window_snapshots "
            "WHERE source_path='/r/target.jsonl'").fetchone()[0] == 0
        assert conn.execute(
            "SELECT COUNT(*) FROM quota_window_snapshots").fetchone()[0] == others
        return counter[0]
    finally:
        conn.close()


def test_root_qualified_quota_delete_seeks_the_file(tmp_path):
    """#971 T4 (failure: the prune's root-qualified quota DELETE walks every
    quota row of the root for each deleted file, about 45 ms per file on a
    real store). Deleting one file's quota rows takes VM steps independent of
    the other quota rows the root holds."""
    small = _root_qualified_delete_steps(tmp_path, 100)
    big = _root_qualified_delete_steps(tmp_path, 10_000)
    assert big <= small + 64, (small, big)


# ── #1033 spec §5.3/§5.4: the reset-anchor evidence executor unit ───────────
#
# Failures detected: a summary published over a concurrent write (it would
# seed wrong anchors until the next bootstrap), a bootstrap that never
# finishes or never yields, a repair that leaves a stale bucket, and a clear
# that leaves the summary unusable or bumps the physical sequence.

_EV_STATE = "codex_reset_anchor_evidence"
def _ev_meta(conn, key):
    row = conn.execute("SELECT value FROM cache_meta WHERE key=?",
                       (key,)).fetchone()
    return None if row is None else row[0]


def _ev_oracle(conn):
    out = {}
    for row in conn.execute(
            "SELECT source_root_key, observed_slot, logical_limit_key, "
            "resets_at_utc, source_path, line_offset, id "
            "FROM quota_window_snapshots "
            "WHERE source='codex' AND observed_slot IS NOT NULL"):
        count, minimum = out.get(row[:4], (0, tuple(row[4:])))
        out[row[:4]] = (count + 1, min(minimum, tuple(row[4:])))
    return out


def _ev_summary(conn):
    return {row[:4]: (row[4], tuple(row[5:8]), row[8]) for row in conn.execute(
        "SELECT source_root_key, observed_slot, logical_limit_key, "
        "resets_at_utc, row_count, min_source_path, min_line_offset, min_id, "
        "stale FROM codex_reset_anchor_evidence")}


def _assert_ev_exact(ns):
    conn = _cache(ns)
    try:
        assert _ev_meta(conn, _EV_STATE) == "ready"
        oracle = _ev_oracle(conn)
        assert oracle, "non-vacuity: the store holds in-scope quota rows"
        assert _ev_summary(conn) == {
            bucket: (count, minimum, 0)
            for bucket, (count, minimum) in oracle.items()}
    finally:
        conn.close()


def _ev_set_state(ns, value):
    conn = _cache(ns)
    try:
        conn.execute("UPDATE cache_meta SET value=? WHERE key=?",
                     (value, _EV_STATE))
        conn.commit()
    finally:
        conn.close()


def _ev_foreign_id_update(ns):
    """An ``id``-only UPDATE by another writer: the change ledger cannot see
    it; only the evidence generation moves."""
    raw = sqlite3.connect(ns["_cctally_core"].CACHE_DB_PATH)
    try:
        raw.execute(
            "UPDATE quota_window_snapshots SET id = id + 100000 WHERE id = "
            "(SELECT MIN(id) FROM quota_window_snapshots WHERE source='codex')")
        raw.commit()
    finally:
        raw.close()


def test_1033_the_drain_blocks_a_contended_unit_for_the_run(
        estate, monkeypatch):
    drain = _executor()
    ns, _paths, _spawned, _clock = estate
    cc = _cache_mod()
    _ev_set_state(ns, "bootstrap")
    calls: list[int] = []
    monkeypatch.setattr(cc, "_CODEX_EVIDENCE_PREPUBLISH_HOOK",
                        lambda kind, attempt: (calls.append(attempt),
                                               _ev_foreign_id_update(ns)))
    result = drain(wait_for_requests=False)
    assert result.outcome == "drained"
    assert calls == [1, 2, 3], "at most three attempts per unit per run"
    conn = _cache(ns)
    try:
        assert _ev_meta(conn, _EV_STATE) == "bootstrap"
    finally:
        conn.close()


def test_1033_admission_refusal_yields_and_keeps_the_work(estate):
    ns, _paths, _spawned, _clock = estate
    cc = _cache_mod()
    _ev_set_state(ns, "bootstrap")
    app_dir = ns["_cctally_core"].APP_DIR
    assert adm.publish_waiting_request(app_dir, root_keys=["any"])
    budget: dict = {}
    conn = _cache(ns)
    try:
        outcome = cc._run_codex_reset_anchor_evidence_unit(
            conn, adm, "reset_anchor_evidence_bootstrap", budget=budget)
        # One refusal with budget left yields (the caller backs off) and
        # spends one of the run's attempts.
        assert outcome == "yielded"
        assert budget == {"reset_anchor_evidence_bootstrap": 2}
        assert _ev_meta(conn, _EV_STATE) == "bootstrap"
    finally:
        conn.close()
        for request in (app_dir / adm.REQUEST_DIR_NAME).glob("req-*.json"):
            request.unlink()


def test_1033_bootstrap_and_repair_aggregate_the_lexicographic_minimum(
        estate):
    """The independent-minimum counterexample: after the stored minimum is
    deleted, the survivors' minimum path and minimum offset come from
    different rows. A per-column MIN() would publish (path of one, offset of
    the other); the repair and the bootstrap must publish one real row."""
    drain = _executor()
    ns, _paths, _spawned, _clock = estate
    cc = _cache_mod()
    conn = _cache(ns)
    try:
        columns = ("source", "source_root_key", "source_path", "line_offset",
                   "captured_at_utc", "observed_slot", "logical_limit_key",
                   "window_minutes", "used_percent", "resets_at_utc")
        for path, offset in (("/x/0.jsonl", 1), ("/x/a.jsonl", 90),
                             ("/x/b.jsonl", 2)):
            conn.execute(
                f"INSERT INTO quota_window_snapshots ({', '.join(columns)}) "
                "VALUES ('codex', 'root-x', ?, ?, '2026-07-20T10:00:00Z', "
                "'primary', 'limit-x', 10080, 10.0, '2026-07-27T00:00:00Z')",
                (path, offset))
        conn.execute("DELETE FROM quota_window_snapshots "
                     "WHERE source_path='/x/0.jsonl'")
        conn.commit()
        assert conn.execute(
            "SELECT stale FROM codex_reset_anchor_evidence "
            "WHERE source_root_key='root-x'").fetchone() == (1,)
    finally:
        conn.close()
    drain(wait_for_requests=False)
    _assert_ev_exact(ns)
    conn = _cache(ns)
    try:
        row = conn.execute(
            "SELECT min_source_path, min_line_offset FROM "
            "codex_reset_anchor_evidence WHERE source_root_key='root-x'"
        ).fetchone()
        assert row == ("/x/a.jsonl", 90)
    finally:
        conn.close()
    _ev_set_state(ns, "bootstrap")
    drain(wait_for_requests=False)
    _assert_ev_exact(ns)


# ── #1034: the drain settles its own deletions (spec §5.2, §5.5) ─────────────

def _enable_codex_hooks(home: pathlib.Path, *, enabled: bool = True) -> None:
    """Install the managed handlers and the trust entries Codex records, so
    ``codex_hook_roots_all_enabled`` observes ``installed_enabled`` (or, with
    ``enabled=False``, ``installed_disabled``) through the real config."""
    home = home.resolve()
    handler = {"type": "command", "timeout": 30,
               "command": "/opt/cctally/bin/cctally hook-tick --foreground "
                          "--source codex"}
    hooks_path = home / "hooks.json"
    hooks_path.write_text(json.dumps({"hooks": {
        event: [{"hooks": [dict(handler)]}]
        for event in ("Stop", "SubagentStop")}}))
    flag = "" if enabled else "enabled = false\n"
    (home / "config.toml").write_text(
        f'[hooks.state."{hooks_path}:stop:0:0"]\ntrusted_hash = "aaa"\n{flag}'
        f'[hooks.state."{hooks_path}:subagent_stop:0:0"]\n'
        f'trusted_hash = "bbb"\n{flag}', encoding="utf-8")
    stamp = os.stat(home / "config.toml").st_mtime
    os.utime(hooks_path, (stamp - 60, stamp - 60))


def _record():
    return importlib.import_module("_cctally_record")


@pytest.fixture
def settle_estate(debt_estate):
    """``debt_estate`` ready to settle: the root's managed hooks enabled
    through the real config, and the projection materialized by a primed
    eligible pass, so the drain's deletions change a published projection."""
    from test_codex_hook_lifecycle import _eligible_reconcile
    ns, paths, spawned, clock = debt_estate
    _without_placement(ns)
    home = pathlib.Path(os.environ["CODEX_HOME"])
    # A second survivor, so a continuation can also delete the keeper: #485
    # never deletes a root's last recognizable rollout.
    write_rollout(paths[0].parent / "rollout-2026-07-20T15-00-00-0199aaaa-"
                  "bbbb-7ccc-8ddd-eeeeffff0099.jsonl",
                  token_records(2, session_id="survivor"))
    conn = _cache(ns)
    try:
        ns["sync_codex_cache"](conn)
    finally:
        conn.close()
    _enable_codex_hooks(home)
    import _lib_codex_hooks as hooks
    assert hooks.codex_hook_roots_all_enabled(_record()._codex_lifecycle_roots())
    assert _eligible_reconcile(ns).status in ("published", "current")
    return ns, paths, spawned, clock, home


def _drain_line(ns) -> dict:
    lines = [line for line in (ns["APP_DIR"] / "logs" / "hook-tick.log")
             .read_text().splitlines() if "op=prune-drain" in line]
    assert lines, "the worker wrote no op=prune-drain line"
    return dict(tok.split("=", 1) for tok in lines[-1].split()[1:] if "=" in tok)


def _hook_evidence(ns) -> tuple:
    """Lifecycle success markers and lifecycle lines: hook-only evidence."""
    markers = sorted(p.name for p in (ns["APP_DIR"] / "codex-hook-tick")
                     .glob("*.last-success"))
    log = ns["APP_DIR"] / "logs" / "hook-tick.log"
    lines = [line for line in (log.read_text().splitlines()
                               if log.exists() else [])
             if "source_root_key=" in line]
    return markers, lines


def test_the_worker_settles_its_deletions(settle_estate):
    """Detects the defect #1034 removes: the drain commits prune deletions
    that change a published projection and leaves the change-ledger range to
    the next Codex hook, which then spends seconds re-projecting it on the
    blocking path. The worker must settle the range itself, under every
    root's lifecycle lock, so the next hook's scope is empty."""
    ns, _paths, _spawned, _clock, _home = settle_estate
    import argparse
    import _cctally_quota as quota
    from helpers.quota_projection_dump import scope_recorder
    from test_codex_hook_lifecycle import (
        _next_eligible_scope_units, _scoped_units)
    cache = _cache_mod()
    with scope_recorder(quota) as scopes:
        assert cache._cmd_codex_prune_drain_body(argparse.Namespace()) == 0
    fields = _drain_line(ns)
    assert (fields["result"], fields["deleted"]) == ("drained", str(ORPHANS))
    assert fields.get("settle") == "published", fields
    assert fields["settle_projection"] == "published", fields
    assert fields["settle_eligible_roots"] == "1", fields
    assert fields["settle_budget"] == "1", fields
    assert _scoped_units(scopes) > 0, "the drain left no ledger range"
    assert _next_eligible_scope_units(ns) == 0


def _hold_lifecycle_locks(ns, roots):
    import fcntl
    base = ns["APP_DIR"] / "codex-hook-tick"
    base.mkdir(parents=True, exist_ok=True)
    fds = []
    for root in roots:
        fd = os.open(base / f"{root.source_root_key}.lock",
                     os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        fds.append(fd)
    return fds


def _flip(case, ns, monkeypatch, home, tmp_path, notes):
    """Flip one settlement premise at settlement time. Where the real config
    or store can express the premise it is used (hooks disabled, mixed roots,
    held lifecycle locks, prune debt for the pin); a predicate is patched only
    where a real state would also change what the drain loop itself does
    (no roots, an epoch rebuild, a replay refill, inventory, the quota index,
    root drift and an unreadable cache)."""
    cache, record = _cache_mod(), _record()
    if case == "hooks_disabled":
        _enable_codex_hooks(home, enabled=False)
    elif case == "mixed_roots":
        other = tmp_path / "codex-other"
        (other / "sessions").mkdir(parents=True)
        monkeypatch.setenv("CODEX_HOME", f"{home},{other}")
    elif case == "no_roots":
        monkeypatch.setattr(record, "_codex_lifecycle_roots", lambda: [])
    elif case == "locks_busy":
        notes["fds"] = _hold_lifecycle_locks(
            ns, record._codex_lifecycle_roots())
        notes["sleeps"] = []
        monkeypatch.setattr(time, "sleep", notes["sleeps"].append)
    elif case == "partial_locks":
        # Two enabled roots, another holder keeping ONE root's lock through
        # every attempt: each attempt acquires the free root only, so the
        # partial set must be released before each retry sleep.
        import fcntl
        other = tmp_path / "codex-other"
        (other / "sessions").mkdir(parents=True)
        _enable_codex_hooks(other)
        monkeypatch.setenv("CODEX_HOME", f"{home},{other}")
        roots = record._codex_lifecycle_roots()
        assert len(roots) == 2, roots
        busy = [root for root in roots
                if root.codex_home.resolve() == other.resolve()]
        assert len(busy) == 1, roots
        free = [root for root in roots if root not in busy][0]
        notes["fds"] = _hold_lifecycle_locks(ns, busy)
        free_lock = (ns["APP_DIR"] / "codex-hook-tick"
                     / f"{free.source_root_key}.lock")
        notes["free_acquirable"] = []

        def probe_free_root(_seconds):
            fd = os.open(free_lock, os.O_RDWR | os.O_CREAT, 0o600)
            try:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError:
                    notes["free_acquirable"].append(False)
                else:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                    notes["free_acquirable"].append(True)
            finally:
                os.close(fd)
        monkeypatch.setattr(time, "sleep", probe_free_root)
    elif case == "root_drift":
        import _lib_codex_hooks as hooks
        real = record._codex_lifecycle_roots
        calls = {"n": 0}

        def drifting():
            calls["n"] += 1
            roots = real()
            if calls["n"] == 1:
                return roots
            # Under the complete set: the report's occupancy must cover it.
            time.sleep(_DRIFT_HOLD_SECONDS)
            return roots + [hooks.CodexHookRoot(
                "zz-drifted", home.resolve(), home.resolve() / "hooks.json")]
        monkeypatch.setattr(record, "_codex_lifecycle_roots", drifting)
    elif case == "epoch_pending":
        notes["deferred"] = []
        monkeypatch.setattr(record, "_stats_epoch_rebuild_pending", lambda: True)
        monkeypatch.setattr(record, "_defer_stats_epoch_rebuild",
                            lambda: notes["deferred"].append(1) or "spawned")
    elif case == "replay_refill":
        monkeypatch.setattr(cache, "_codex_replay_refill_unlocked",
                            lambda conn: True)
    elif case == "inventory_pending":
        monkeypatch.setattr(cache, "codex_identity_inventory_ready",
                            lambda conn: False)
    elif case == "quota_index_pending":
        real_sync = ns["sync_codex_cache"]

        def deferring_sync(conn, **kwargs):
            stats = real_sync(conn, **kwargs)
            stats.deferred_reason = "quota_index_pending"
            return stats
        monkeypatch.setitem(ns, "sync_codex_cache", deferring_sync)
    elif case == "unusable_pin":
        conn = _cache(ns)
        try:
            conn.execute(
                "INSERT INTO codex_prune_debt (source_path, source_root_key, "
                "recorded_at_utc) VALUES (?, '', '2026-07-20T00:00:00+00:00')",
                (str(home / "sessions" / "gone.jsonl"),))
            conn.commit()
        finally:
            conn.close()
    elif case == "cache_unavailable":
        def unreadable(db_path):
            raise sqlite3.OperationalError("unable to open database file")
        monkeypatch.setattr(cache, "_hook_snapshot_connect", unreadable)
    else:
        assert case == "ready", case


_DRIFT_HOLD_SECONDS = 0.05

_DECLINES = {
    "hooks_disabled": ("hooks_disabled", ""),
    "mixed_roots": ("hooks_disabled", ""),
    "no_roots": ("no_roots", ""),
    "locks_busy": ("locks_busy", ""),
    "partial_locks": ("locks_busy", ""),
    "root_drift": ("not_ready", "root_drift"),
    "epoch_pending": ("not_ready", "epoch_pending"),
    "replay_refill": ("not_ready", "replay_pending"),
    "inventory_pending": ("not_ready", "inventory_pending"),
    "quota_index_pending": ("not_ready", "quota_index_pending"),
    "unusable_pin": ("not_ready", "pin_prune_debt"),
    "cache_unavailable": ("unavailable", "cache_unavailable"),
}

#: The core ran these declines while the settlement held every root's lock.
_DECLINES_UNDER_THE_LOCKS = {"quota_index_pending", "unusable_pin"}


def _settle_with(settle_estate, monkeypatch, tmp_path, case):
    """Run the settling drain with ``case``'s premise flipped once the
    executor loop has ended, so the flip cannot change what the loop does."""
    ns, _paths, _spawned, _clock, home = settle_estate
    cache = _cache_mod()
    real_settle = cache._settle_codex_quota_after_prune
    notes: dict = {}

    def settle():
        with monkeypatch.context() as patch:
            _flip(case, ns, patch, home, tmp_path, notes)
            try:
                return real_settle()
            finally:
                for fd in notes.get("fds", ()):
                    os.close(fd)
    monkeypatch.setattr(cache, "_settle_codex_quota_after_prune", settle)
    result = _executor()(wait_for_requests=False, settle_projection=True)
    return result, notes


@pytest.mark.parametrize("case", ['locks_busy', 'root_drift'])
def test_a_settlement_declines_with_its_specific_token(
    settle_estate, monkeypatch, tmp_path, case,
):
    """Detects a settlement that publishes where it must not (#1034 A8): on
    an install whose hooks Codex never invokes (alerts at drain time), with a
    lifecycle lock it does not hold, or on a store the hook would refuse
    (partial population). Each premise is flipped alone on the ready
    fixture; the paired ready control below does settle."""
    ns = settle_estate[0]
    from test_codex_hook_lifecycle import _next_eligible_scope_units
    result, notes = _settle_with(settle_estate, monkeypatch, tmp_path, case)
    assert result.identities_deleted == ORPHANS, result
    assert (result.settlement, result.settle_reason) == _DECLINES[case], result
    assert result.settle_projection == "" and result.settle_counts is None
    if case == "locks_busy":
        assert len(notes["sleeps"]) == 20, notes["sleeps"]
    if case == "partial_locks":
        # Between attempts an outside caller can take the free root's lock:
        # the partial set was released before every sleep, never held idle.
        assert notes["free_acquirable"] == [True] * 20, notes
    # §5.5: occupancy runs from the complete acquisition to the release, so
    # only the declines taken under the complete set report any: the root
    # drift recheck and the core's own declines.
    if case == "root_drift":
        assert result.settle_held_ms >= int(_DRIFT_HOLD_SECONDS * 1000), result
    elif case in _DECLINES_UNDER_THE_LOCKS:
        assert result.settle_held_ms > 0, result
    else:
        assert result.settle_held_ms == 0, result
    if case == "epoch_pending":
        assert notes["deferred"] == [1]
    assert _hook_evidence(ns) == ([], [])
    assert _next_eligible_scope_units(ns) > 0, (
        "a declined settlement consumed the drain's ledger range")


def _core_outcome(**fields):
    defaults = dict(sync="ok", result="noop", pinned=True, reconciled=True,
                    budget_completed=True)
    defaults.update(fields)
    return _record().CodexLifecycleCoreOutcome(**defaults)


@pytest.fixture
def loaded(tmp_path, monkeypatch):
    """The script loaded with redirected paths, for the pure settlement
    mapping tests: they read the record and cache siblings, which nothing
    else in such a test loads, so alone or on an xdist worker that ran no
    store test first they raised ``KeyError: '_cctally_record'``."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    return ns


def test_a_pre_reconcile_decline_maps_to_not_ready(loaded):
    """The other half of the phase rule: a ``noop`` before the reconcile is
    ``not_ready`` and carries no projection status."""
    cache = _cache_mod()
    core = _core_outcome(reconciled=False, pinned=False,
                         reason="pin_prune_debt", budget_completed=False)
    assert cache._settlement_token(core) == "not_ready"
    result = cache._apply_settlement(
        cache.PruneDrainResult("drained", ORPHANS, 0, 0, 0),
        cache.SettlementReport("not_ready", core, core.reason, 0.0))
    assert (result.settle_projection, result.settle_counts) == ("", None)


@pytest.mark.parametrize("token,owed", [
    ("not_ready", True), ("locks_busy", True), ("error", True),
    ("contended", True),
    ("deferred_verify", True),
    ("published", False), ("hooks_disabled", False),
])
def test_the_owed_record_follows_the_settlement_token(loaded, token, owed):
    """Detects a drain's quota settlement that is silently lost (#862 §1
    F2.4(d), FIX14 item 1): a settlement that applied nothing for a
    transient reason, a ``contended`` ingest lock included, must leave the
    settlement owed for the next caught-up tick, and one that ran or
    declined for a terminal reason must clear an earlier record. A
    ``deferred_verify`` settlement handed its over-limit range to the verify,
    which runs only when the drain ends (F2.4(e), about 100 s later at full
    size, M-FULL6), so it stays owed until the verify succeeds."""
    cache = _cache_mod()
    cache._record_codex_quota_settlement(
        cache.SettlementReport("not_ready", None, "inventory_pending", 0.0))
    assert cache.codex_quota_settlement_owed()
    cache._record_codex_quota_settlement(
        cache.SettlementReport(token, None, "", 0.0))
    assert cache.codex_quota_settlement_owed() is owed


def test_a_drain_interrupted_before_its_settlement_still_owes_it(
        settle_estate, monkeypatch):
    """Detects a settlement lost to a drain that dies after committing its
    deletions and before settling them (#862 FIX14 verification): the owed
    record must already stand when the deletions commit, so the next
    caught-up dashboard tick re-derives the settlement."""
    cache = _cache_mod()
    assert not cache.codex_quota_settlement_owed()

    def killed():
        raise KeyboardInterrupt("the drain died before its settlement")
    monkeypatch.setattr(cache, "_settle_codex_quota_after_prune", killed)
    with pytest.raises(KeyboardInterrupt):
        _executor()(wait_for_requests=False, settle_projection=True)
    assert cache.codex_quota_settlement_owed(), (
        "a drain killed after its deletions left no owed settlement")


# ── #1034 J3: the continuation after the settlement (spec §5.4) ──────────────

def _after_settlement_core(monkeypatch, action, *, raise_after=False):
    """Run ``action`` inside the settlement, right after the real core
    returned and while it still holds every lifecycle lock; optionally raise
    afterwards, as a core failing after its publication committed would."""
    record = _record()
    real = record._run_codex_lifecycle_core
    outcomes: list = []

    def core(locks, roots, **kwargs):
        outcome = real(locks, roots, **kwargs)
        outcomes.append(outcome)
        action()
        if raise_after:
            raise RuntimeError("core failed after its publication")
        return outcome
    monkeypatch.setattr(record, "_run_codex_lifecycle_core", core)
    return outcomes


def _count_settlements(monkeypatch):
    cache = _cache_mod()
    real = cache._settle_codex_quota_after_prune
    calls: list = []
    monkeypatch.setattr(cache, "_settle_codex_quota_after_prune",
                        lambda: calls.append(1) or real())
    return calls


def _keeper_debt(ns, paths):
    """Delete the estate's keeper and record it as prune debt, as a hook
    would after the rollout vanished."""
    keeper = paths[ORPHANS]
    keeper.unlink()
    conn = _cache(ns)
    try:
        conn.execute(
            "INSERT INTO codex_prune_debt (source_path, source_root_key, "
            "recorded_at_utc) SELECT path, COALESCE(source_root_key, ''), "
            "'2026-07-20T00:00:00+00:00' FROM codex_session_files "
            "WHERE path=?", (str(keeper),))
        conn.commit()
    finally:
        conn.close()
    return str(keeper)


def _stale_debt(ns, home, name="gone.jsonl"):
    conn = _cache(ns)
    try:
        conn.execute(
            "INSERT INTO codex_prune_debt (source_path, source_root_key, "
            "recorded_at_utc) VALUES (?, '', '2026-07-20T00:00:00+00:00')",
            (str(home / "sessions" / name),))
        conn.commit()
    finally:
        conn.close()


def _seed_class(case, ns, paths, home):
    cache = _cache_mod()
    if case in ("prune", "core_raises"):
        _keeper_debt(ns, paths)
        return
    conn = _cache(ns)
    try:
        if case == "finalization":
            start = dt.datetime(2026, 7, 20, tzinfo=dt.timezone.utc)
            cache.add_codex_finalization_debt(conn, spans={
                source_root_key(str(home.resolve())):
                    (start, start + dt.timedelta(days=1))})
        elif case == "owed":
            cache._store_codex_owed_maintenance(conn, {"change_log_prune": True})
        else:
            assert case == "root_cleanup", case
            conn.execute(
                "INSERT OR REPLACE INTO cache_meta (key, value) VALUES (?, '1')",
                (cache.CODEX_PRUNE_ROOT_CLEANUP_KEY,))
        conn.commit()
    finally:
        conn.close()


def _class_present(case, ns) -> bool:
    cache = _cache_mod()
    conn = _cache(ns)
    try:
        if case in ("prune", "core_raises"):
            return conn.execute(
                "SELECT 1 FROM codex_prune_debt LIMIT 1").fetchone() is not None
        if case == "finalization":
            return not cache.load_codex_finalization_debt(conn).empty
        if case == "owed":
            return cache._codex_owed_anything(conn)
        return conn.execute(
            "SELECT 1 FROM cache_meta WHERE key=?",
            (cache.CODEX_PRUNE_ROOT_CLEANUP_KEY,)).fetchone() is not None
    finally:
        conn.close()


def source_root_key(value):
    from _lib_source_identity import source_root_key as key
    return key(value)


@pytest.mark.parametrize("case", ["finalization"])
def test_debt_recorded_during_the_settlement_is_consumed(
    settle_estate, monkeypatch, case,
):
    """Detects durable work stranded behind the attempt throttle (J3): debt
    a settlement's own sync or reconcile records while the drain holds its
    single-flight lock would otherwise wait for a spawn the original marker
    throttles for 600 s. A core that raises after its publication committed
    must not skip the continuation either."""
    ns, paths, _spawned, _clock, home = settle_estate
    present_at_return: list = []

    def seed():
        _seed_class(case, ns, paths, home)
        present_at_return.append(_class_present(case, ns))
    _after_settlement_core(monkeypatch, seed,
                           raise_after=(case == "core_raises"))
    result = _executor()(wait_for_requests=False, settle_projection=True)
    assert present_at_return == [True], "the seam seeded nothing"
    expected = "error" if case == "core_raises" else "published"
    assert result.settlement == expected, result
    assert not _class_present(case, ns), (
        f"the continuation left the {case} work the settlement recorded")
    assert result.work_remaining is False, result
    # #862 FIX14 verification: identities the continuation deletes after the
    # settlement are themselves unsettled, so they leave the settlement owed;
    # a continuation that deletes none keeps the settlement's own record.
    assert _cache_mod().codex_quota_settlement_owed() is (
        case in ("prune", "core_raises")), case


def test_the_continuation_keeps_one_budget(settle_estate, monkeypatch):
    """Detects a continuation that resets the run's budget or retries a kind
    the first phase blocked (#1034 §5.4): one invocation has one
    ``max_identities`` and one blocked set, and runs one settlement."""
    ns, paths, _spawned, _clock, home = settle_estate
    cache = _cache_mod()
    _make_prune_due(ns)
    _owe(ns, change_log_prune=True)
    real_unit = cache._run_codex_executor_unit
    attempts: list = []

    def failing_unit(conn, unit):
        if unit == "change_log_prune":
            attempts.append(unit)
            return False, False
        return real_unit(conn, unit)
    monkeypatch.setattr(cache, "_run_codex_executor_unit", failing_unit)
    debt_at_settlement: list = []

    def seed():
        debt_at_settlement.append(_count(
            ns, "SELECT COUNT(*) FROM codex_prune_debt"))
        _keeper_debt(ns, paths)
        _stale_debt(ns, home)
    _after_settlement_core(monkeypatch, seed)
    settlements = _count_settlements(monkeypatch)
    budget = ORPHANS + 1

    result = _executor()(wait_for_requests=False, max_identities=budget,
                         settle_projection=True)

    assert debt_at_settlement == [0], "the first phase consumed nothing"
    assert settlements == [1], settlements
    assert result.identities_deleted + result.identities_dropped == budget
    assert result.remaining == 1, result
    assert attempts == ["change_log_prune"], (
        "the continuation retried a kind the first phase blocked")
    assert _class_present("owed", ns)
    assert result.work_remaining is True and result.outcome == "partial"


def _publish_request(ns):
    return adm.publish_waiting_request(ns["APP_DIR"], root_keys=["hook"])


def _watermark(ns):
    import _cctally_quota as quota
    stats = ns["open_db"]()
    try:
        return quota._ledger_state(stats)["watermark"]
    finally:
        stats.close()


@pytest.mark.parametrize("case", ["blocked"])
def test_the_exit_report(settle_estate, monkeypatch, case):
    """Detects a drain exit that misreports its remaining work (#1034 R-a,
    §5.4 point 6): ``outcome`` keeps the prune-row rule, ``work_remaining``
    names any remaining class, and ``ledger_retained`` is a count. A
    continuation's own deletions stay owed to the next hook, after the range
    the settlement published."""
    ns, paths, _spawned, _clock, _home = settle_estate
    cache = _cache_mod()
    kwargs = dict(wait_for_requests=False, settle_projection=True)
    watermark: list = []
    if case == "blocked":
        _make_prune_due(ns)
        _owe(ns, change_log_prune=True)
        monkeypatch.setattr(cache, "_run_codex_executor_unit",
                            lambda conn, unit: (False, False))
    elif case == "capped":
        kwargs["max_identities"] = 1
    elif case == "admission_refused":
        assert _publish_request(ns)
    elif case == "redirtied":
        def seed():
            watermark.append(_watermark(ns))
            _keeper_debt(ns, paths)
        _after_settlement_core(monkeypatch, seed)

    result = _executor()(**kwargs)

    assert isinstance(result.ledger_retained, int)
    assert result.ledger_retained >= 0, result
    expected = {
        "clean": ("drained", False, "published"),
        "blocked": ("drained", True, "published"),
        # The debt the cap left makes the pin unusable (prune_debt), so the
        # settlement declines rather than publish a partial population.
        "capped": ("partial", True, "not_ready"),
        "admission_refused": ("yielded", True, "none"),
        "redirtied": ("drained", False, "published"),
    }[case]
    assert (result.outcome, result.work_remaining, result.settlement) == (
        expected), result
    if case == "redirtied":
        from test_codex_hook_lifecycle import _next_eligible_scope_units
        assert result.identities_deleted == ORPHANS + 1, result
        assert _watermark(ns) == watermark[0], (
            "something republished after the settlement")
        conn = _cache(ns)
        try:
            ops = [row[0] for row in conn.execute(
                "SELECT op FROM quota_window_change_log WHERE seq > ?",
                (watermark[0],))]
        finally:
            conn.close()
        assert ops and set(ops) == {"delete"}, ops
        assert _next_eligible_scope_units(ns) > 0


# ── #862 §1 F2.4(d)-(e), final recheck: the drain's hand-off and the tick ──


# ── #1264: a report mentions maintenance only when its reader waits for it ──

_NOTICE = "Codex history maintenance is continuing in the background."
#: The certified current-window read and a report through `get_codex_entries`.
_REPORTS = (("codex", "weekly", "--current-window"), ("codex", "daily"))


@pytest.fixture
def report_estate(tmp_path, monkeypatch):
    """Three rollouts in the present quota week, read once. Returns ``ns``,
    their paths and the workers that were started."""
    from test_codex_quota_cli import CW_RESET, _CwRollout, _cw_home
    ns, _roots = _cw_home(tmp_path, monkeypatch, {"home-a": [
        _CwRollout(f"report-{i}")
        .quota("2026-07-15T10:00:00Z", CW_RESET, 41.0)
        .usage(f"2026-07-15T10:1{i}:00Z", 100) for i in range(3)]})
    paths = sorted((tmp_path / "home-a").rglob("*.jsonl"))
    assert len(paths) == 3
    monkeypatch.setitem(ns, "_hook_tick_read_stdin_event", lambda: {
        "event": "Stop", "session_id": "codex-tick",
        "transcript_path": "", "cwd": ""})
    spawned: list[str] = []
    monkeypatch.setattr(sys.modules["_cctally_update"], "_spawn_detached",
                        lambda command: spawned.append(command) or True)
    return ns, paths, spawned


def _report(ns, monkeypatch, capsys, argv) -> tuple:
    """One report as its own process sees it: exit code, input tokens and how
    often it printed the notice."""
    monkeypatch.setattr(_cache_mod(), "_MAINTENANCE_NOTE_EMITTED", False)
    capsys.readouterr()
    code = ns["main"]([*argv, "--json"])
    captured = capsys.readouterr()
    tokens = (json.loads(captured.out)["totals"]["inputTokens"]
              if captured.out.strip() else None)
    return code, tokens, captured.err.count(_NOTICE)


def _owed_state(ns) -> tuple:
    """``(a prune is due, the prune is recorded as owed, anything is owed)``."""
    cache = _cache_mod()
    conn = _cache(ns)
    try:
        return (cache._codex_change_log_prune_due(conn),
                cache.load_codex_owed_maintenance(conn)["change_log_prune"],
                cache._codex_owed_anything(conn))
    finally:
        conn.close()


def _new_turn(path) -> None:
    """50 input tokens that no sync has read yet."""
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "timestamp": "2026-07-15T11:00:00Z", "type": "event_msg",
            "payload": {"type": "token_count", "info": {
                "last_token_usage": {
                    "input_tokens": 50, "cached_input_tokens": 0,
                    "output_tokens": 0, "reasoning_output_tokens": 0,
                    "total_tokens": 50},
                "total_token_usage": {"total_tokens": 150}}}}) + "\n")


def _make_prune_due(ns) -> None:
    """Long use: the log's rows are older than its retained sequences."""
    cache = _cache_mod()
    conn = _cache(ns)
    try:
        assert conn.execute(
            "UPDATE cache_meta SET value=CAST(value AS INTEGER)+? "
            "WHERE key='codex_accounting_mutation_seq'",
            (cache.CODEX_CHANGE_LOG_RETAIN_SEQUENCES
             + cache.CODEX_CHANGE_LOG_PRUNE_BATCH,)).rowcount == 1
        conn.commit()
    finally:
        conn.close()


def _owe(ns, **owed) -> None:
    conn = _cache(ns)
    try:
        _cache_mod().record_codex_owed_maintenance(conn, **owed)
        conn.commit()
    finally:
        conn.close()


def _pass_the_spawn_throttle() -> None:
    """A worker may start again: its last start is over 600 seconds old."""
    import _cctally_core
    cache = _cache_mod()
    marker = _cctally_core.APP_DIR / cache.CODEX_PRUNE_DRAIN_MARKER_NAME
    marker.touch()
    old = time.time() - cache.CODEX_PRUNE_DRAIN_SPAWN_THROTTLE_SECONDS - 1
    os.utime(marker, (old, old))


@pytest.mark.parametrize("origin", ["hook", "older-version", "catch-up"])
def test_1264_work_that_a_report_finished_is_silent(
        report_estate, monkeypatch, capsys, origin):
    """After each new Codex turn every report said that maintenance was
    continuing until a worker could start, up to ten minutes later, although
    the first report had already finished the prune the hook left owed, or
    had read the file the hook had no time for. A record left by an older
    version said it too."""
    ns, paths, spawned = report_estate
    expected = 300
    if origin == "hook":
        _new_turn(paths[0])
        expected += 50
        _make_prune_due(ns)
        assert ns["cmd_hook_tick"](_hook_args()) == 0
        assert _owed_state(ns) == (True, True, True)
        assert spawned == ["_codex-prune-drain"]
        spawned.clear()
    elif origin == "catch-up":
        _new_turn(paths[0])
        expected += 50
        _owe(ns, catch_up_paths=[str(paths[0])])
        assert _owed_state(ns) == (False, False, True)
    else:
        _owe(ns, change_log_prune=True)
        assert _owed_state(ns) == (False, True, True)
    seen = []
    for argv in _REPORTS * 2:
        seen.append((_report(ns, monkeypatch, capsys, argv),
                     _owed_state(ns)))
    assert seen == [((0, expected, 0), (False, False, False))] * 4
    _pass_the_spawn_throttle()
    assert _report(ns, monkeypatch, capsys, _REPORTS[1]) == (0, expected, 0)
    assert spawned == [], "a worker started for finished work"


@pytest.mark.parametrize("work", [
    "change_log_prune", "wal_truncate", "anchor-evidence"])
def test_1264_unfinished_cleanup_is_silent_and_still_gets_its_worker(
        report_estate, monkeypatch, capsys, work):
    """Internal cleanup that a report cannot finish was announced as history
    maintenance. Silent must not mean forgotten: with no worker the change
    log or the write-ahead log would grow for good."""
    ns, _paths, spawned = report_estate
    cache = _cache_mod()
    with pytest.MonkeyPatch.context() as patch:
        if work == "change_log_prune":
            # A reader pins the WAL, so a prune too large for one commit
            # stops before its first chunk.
            _make_prune_due(ns)
            patch.setattr(cache, "_CODEX_SYNC_PRUNE_ROWS", 1)
            patch.setattr(cache, "_codex_wal_backpressure",
                          lambda conn, *, note=True: True)
        elif work == "wal_truncate":
            _owe(ns, wal_truncate=True)
        else:
            # The summary that seeds reset anchors has to be built again.
            _ev_set_state(ns, "pending")
        for argv in _REPORTS:
            spawned.clear()
            _pass_the_spawn_throttle()
            assert _report(ns, monkeypatch, capsys, argv) == (0, 300, 0)
            assert spawned == ["_codex-prune-drain"]
            assert _owed_state(ns)[2]
    _drain()
    assert _owed_state(ns) == (False, False, False)


@pytest.mark.parametrize("work", ["deletion", "catch-up", "verification"])
def test_1264_work_a_reader_waits_for_is_announced_beside_cleanup(
        report_estate, monkeypatch, capsys, work):
    """A silent report over rows still to be deleted, files still to be read
    or a compressed rollout still to be verified shows figures that will
    change, with nothing to say so; internal cleanup owed at the same time
    must not hide it."""
    from _codex_zstd_fixtures import compress_in_place
    ns, paths, _spawned = report_estate
    _owe(ns, wal_truncate=True)
    if work == "deletion":
        _owe_drain(ns, paths[0])
    elif work == "catch-up":
        # New bytes that the report cannot read either.
        _new_turn(paths[0])
        _owe(ns, catch_up_paths=[str(paths[0])])
        paths[0].chmod(0)
    else:
        compress_in_place(paths[0])
    try:
        for argv in _REPORTS:
            assert _report(ns, monkeypatch, capsys, argv)[2] == 1, argv
        if work == "catch-up":
            conn = _cache(ns)
            try:
                assert _cache_mod().load_codex_owed_catch_up(conn) == (
                    False, (str(paths[0]),)), "the unread file was forgotten"
            finally:
                conn.close()
    finally:
        if work == "catch-up":
            paths[0].chmod(0o600)
