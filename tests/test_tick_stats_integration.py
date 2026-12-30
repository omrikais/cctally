"""The tick record, driven through a real dashboard refresh (#583 S1 §7).

Every gate here follows D-1: work bounds and same-process relative
comparisons, never a load-sensitive `elapsed < N` ceiling.

Two facts govern how these tests are written, and both were established by
measurement rather than by reading:

* **`CCTALLY_AS_OF` does not reach `_tui_build_snapshot`.** That variable is
  translated at the dashboard entry point; `_tui_build_snapshot_once` resolves
  `now_utc = now_utc or dt.datetime.now(...)`. A tick built without an explicit
  clock silently takes the degraded Codex branch over this corpus —
  `availability="partial"`, no hero, zero cycle rows — and measures the short
  branch. Every tick below is built at `CORPUS_CLOCK_UTC`.
* **A warm or idle tick reuses the Codex source bundle and never executes the
  Codex leg.** The whole cost of the resolved cycle sits in the cold build, so
  no gate here may expect Codex work on a warm or idle tick.
"""
import dataclasses
import fcntl
import importlib.machinery
import importlib.util
import json
import os
import pathlib
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import types

import pytest
from conftest import corpus_lock_path, load_script

BIN = pathlib.Path(__file__).resolve().parent.parent / "bin"
if str(BIN) not in sys.path:
    sys.path.insert(0, str(BIN))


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
            monkeypatch.setattr(update, "_spawn_detached_with_pid",
                                lambda command, **_kw: os.getpid())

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


def _load_build_bench():
    """Path-load the hyphenated generator; a plain import cannot find it."""
    path = BIN / "build-bench-fixtures.py"
    loader = importlib.machinery.SourceFileLoader("build_bench_fixtures", str(path))
    spec = importlib.util.spec_from_loader("build_bench_fixtures", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    real_load = mod.load_cctally

    def load_without_detaching():
        cctally = real_load()
        sys.modules["_cctally_update"]._spawn_detached = lambda command: True
        sys.modules["_cctally_update"]._spawn_detached_with_pid = (
            lambda command, **_kw: os.getpid())
        return cctally

    mod.load_cctally = load_without_detaching
    return mod


class _CapturingHub:
    """A real hub's publish contract, with the frames retained in order."""

    def __init__(self):
        self.published = []

    def publish(self, snap):
        self.published.append(snap)


def _corpus_env(data_dir, bbf):
    """`bbf.pinned_env` over all four axes this corpus actually created."""
    root = pathlib.Path(data_dir).parent
    codex_roots = sorted(p for p in root.glob("codex-*") if p.is_dir())
    return bbf.pinned_env(root / "data", root / "claude",
                          ",".join(str(p) for p in codex_roots), root / "home")


def _plan_detail(plan, note=""):
    """A frontier plan's mode AND its reason, for an assertion message.

    ``plan_provider`` distinguishes eighteen refusals — ``certificate_expired``,
    ``database_replaced``, ``schema_changed``, ``incomplete_store``,
    ``maintenance_changed``, ``hook_config_changed``, ``filesystem_changed``,
    ``marker_replaced``, ``ambiguous_activity``, ``target_outside_scope``,
    ``cursor_gap``, and #769 S6's SEVEN ledger-continuity refusals
    ``ledger_epoch_changed``, ``ledger_cursor_beyond_tail``,
    ``ledger_sequence_gap``, ``ledger_sequence_duplicated``,
    ``ledger_sequence_regressed``, ``ledger_legacy_record`` and the
    cross-consumer ``ledger_acknowledgements_irreconcilable`` — and every one
    of them presents to a bare
    ``assert plan.mode == "caught_up"`` as the single word ``full``. That is
    why no retained log from any past failure of this module could be
    diagnosed after the fact, and why every assertion over a plan here reports
    the reason whether or not it asserts one.
    """
    detail = f"plan mode={plan.mode!r} reason={plan.reason!r}"
    return f"{note}\n{detail}" if note else detail


def _assert_plan(plan, *, mode=None, reason=None, note=""):
    """Assert a plan's mode and/or reason, reporting both on failure."""
    if mode is not None:
        assert plan.mode == mode, _plan_detail(plan, note)
    if reason is not None:
        assert plan.reason == reason, _plan_detail(plan, note)
    return plan


def _seed_detail(state, note=""):
    """A frontier's seed refusals, for an assertion message.

    ``seed_provider`` returns a bare boolean and records WHY it refused in
    ``last_seed_failure``. An assertion that reports only the boolean says a
    seed failed and nothing about which of the refusals fired.
    """
    detail = f"last_seed_failure={dict(getattr(state, 'last_seed_failure', {}) or {})}"
    return f"{note}\n{detail}" if note else detail


# ── §7.4 regime aggregation ─────────────────────────────────────────────────


def test_a_refresh_whose_early_build_rebuilt_codex_is_active():
    """Last-write would call this idle. It is not (spec §1.5, review P1-2).

    Drives the classifier directly with the two realised decisions a single
    refresh can produce, in the order that makes last-write wrong: an early
    build rebuilds, a later one reuses. Simulating the DECISIONS rather than
    contriving a corpus that produces them is deliberate — the corpus carries
    exactly one weekly cycle, so the disagreement cannot be provoked from data.

    It takes NO corpus fixture. It requested `small_corpus` and never read it,
    which forced the shared build for a test that touches no data at all.
    """
    import _lib_tick_stats as ts
    ts.reset_for_tests()
    tick = ts.begin_tick()
    tick.set_dispatch("full")
    tick.set_codex_regime("active")   # the early, expensive build
    tick.set_dispatch("idle")
    tick.set_codex_regime("idle")     # the later build, off the reuse memo
    tick.finish(published_ns=1, published_at="x")
    rec = ts.snapshot().records[-1]
    assert rec.codex_regime == "active"
    assert rec.dispatch == "full"


# ── §7.1.4 Group A cache-open attribution ───────────────────────────────────


def _dashboard():
    cctally = load_script()
    return cctally["_load_sibling"]("_cctally_dashboard")


def test_the_wrapper_reraises_the_original_exception_unchanged(monkeypatch):
    """A diagnostic must never replace the error it was observing."""
    import _lib_tick_stats as ts
    ts.reset_for_tests()
    dash = _dashboard()
    sentinel = sqlite3.OperationalError("unable to open database file")

    def failing_open(*a, **kw):
        raise sentinel

    monkeypatch.setattr(dash._store_access(), "held_session", failing_open)
    with pytest.raises(sqlite3.OperationalError) as caught:
        dash.open_cache_query_counted()
    assert caught.value is sentinel
    assert sum(ts.snapshot().cache_open_failures.values()) == 0, (
        "an unmatched caller must increment nothing (the fail-open rule)")


def test_an_unmatched_caller_does_not_guess_by_name(monkeypatch):
    """Identity, not `co_name`: a same-named stranger must not be credited."""
    import _lib_tick_stats as ts
    ts.reset_for_tests()
    dash = _dashboard()

    def failing_open(*a, **kw):
        raise sqlite3.OperationalError("nope")

    monkeypatch.setattr(dash._store_access(), "held_session", failing_open)

    ns: dict = {}
    exec(  # noqa: S102 — a deliberate same-named impostor
        "def _group_a_daily_buckets(open_cache_db):\n"
        "    try:\n"
        "        open_cache_db()\n"
        "    except Exception:\n"
        "        return None\n",
        ns,
    )
    assert ns["_group_a_daily_buckets"](dash.open_cache_query_counted) is None
    assert sum(ts.snapshot().cache_open_failures.values()) == 0, (
        "a function merely NAMED _group_a_daily_buckets was credited")


# ── §7.3 the publish period is computed correctly ───────────────────────────


def test_the_period_is_the_gap_between_two_injected_final_publishes(
    monkeypatch,
):
    """Injected clocks, the real publication helper, a capturing hub.

    No elapsed ceiling, no sleep, no machine-speed assertion — this is the
    timing guard's explicitly permitted compare-two-observed-events shape,
    with both events supplied rather than measured.
    """
    import datetime as dt
    import _lib_tick_stats as ts
    import _cctally_tui as tui
    ts.reset_for_tests()

    injected = [
        (1_000_000_000, dt.datetime(2026, 8, 15, 0, 0, 0,
                                    tzinfo=dt.timezone.utc)),
        (4_500_000_000, dt.datetime(2026, 8, 15, 0, 0, 3, 500000,
                                    tzinfo=dt.timezone.utc)),
    ]
    ring_lengths_at_publish = []

    class _Watching:
        def publish(self, snap):
            # The record must not exist yet: a reader that sees a ring entry
            # must know the frame reached the hub (spec §7.3).
            ring_lengths_at_publish.append(len(ts.snapshot().records))

    for index, (mono, when) in enumerate(injected):
        tick = ts.begin_tick(monotonic_ns=lambda: mono)
        tick.set_dispatch("full")
        tui._tui_publish_final(
            tick, _Watching(), object(),
            monotonic_ns=lambda mono=mono: mono,
            utcnow=lambda when=when: when,
        )
        assert len(ts.snapshot().records) == index + 1

    assert ring_lengths_at_publish == [0, 1], (
        f"a ring entry appeared BEFORE its publish: {ring_lengths_at_publish}")
    records = ts.snapshot().records
    assert [r.published_ns for r in records] == [m for m, _ in injected]
    assert [r.published_at for r in records] == [w.isoformat()
                                                 for _, w in injected]
    assert records[0].period_ns is None, "the first publish has no predecessor"
    assert records[1].period_ns == 3_500_000_000
    assert records[1].publication == "final"
    ts.reset_for_tests()


def test_ingest_frontier_caught_up_targeted_and_structural_fallback(
    private_corpus, monkeypatch,
):
    """A trusted frontier skips, targets an append, and fails safe on structure.

    A private corpus BUILT at its own root, not a copy (#741, #1099). This
    test touches the directory holding a tracked source file to provoke
    `filesystem_changed`, and a copy keeps the absolute paths of the tree it
    was copied FROM — so the mutation landed in the session-shared corpus,
    changing a directory identity for every other worker. That is #721's
    mechanism, performed deliberately. The write detector now refuses it.
    """
    import _lib_ingest_frontier as frontier

    bbf = _load_build_bench()
    corpus = private_corpus("small")
    with _corpus_env(corpus, bbf) as cctally:
        conn = cctally.open_cache_db()
        try:
            claude_path = conn.execute(
                "SELECT path FROM session_files WHERE path LIKE '/%' LIMIT 1"
            ).fetchone()[0]
            codex_path = conn.execute(
                "SELECT path FROM codex_session_files WHERE path LIKE '/%' LIMIT 1"
            ).fetchone()[0]
            app_dir = pathlib.Path(corpus)
            frontier.record_activity(app_dir, "claude", claude_path)
            frontier.record_activity(app_dir, "codex", codex_path)
            state = frontier.DashboardIngestFrontier(app_dir)
            claude_roots = (pathlib.Path(claude_path).parent,)
            codex_roots = (pathlib.Path(codex_path).parent,)
            assert state.seed_provider(
                "claude", conn, roots=claude_roots), _seed_detail(state)
            assert state.seed_provider(
                "codex", conn, roots=codex_roots), _seed_detail(state)

            _assert_plan(state.plan_provider(
                "claude", conn, roots=claude_roots,
            ), mode="caught_up")
            frontier.record_activity(app_dir, "claude", claude_path)
            targeted = state.plan_provider(
                "claude", conn, roots=claude_roots,
            )
            assert targeted.mode == "targeted", _plan_detail(targeted)
            assert targeted.paths == frozenset({claude_path})

            pathlib.Path(claude_path).parent.touch()
            _assert_plan(state.plan_provider(
                "claude", conn, roots=claude_roots,
            ), mode="full", reason="filesystem_changed")

            bounded = dict(state.memory_stats())
            assert bounded["entryCount"] == 2
            assert bounded["estimatedBytes"] <= bounded["maxBytes"]
            monkeypatch.setattr(frontier, "FRONTIER_MAX_BYTES", 1)
            assert not state.seed_provider(
                "claude", conn, roots=claude_roots), _seed_detail(state)
            assert state.last_seed_failure["claude"] == "memory_budget"
            _assert_plan(state.plan_provider(
                "claude", conn, roots=claude_roots), mode="full", reason="unseeded")
            assert dict(state.memory_stats())["fallbackCount"] == 1
        finally:
            conn.close()


@pytest.mark.parametrize(
    ("provider", "table"),
    [("claude", "conversation_source_files")],
)
def test_conversation_frontier_same_size_source_replacement_requires_rebuild(
    private_corpus, provider, table,
):
    """A ticketed same-size rewrite is replacement evidence, never unchanged."""
    import _lib_ingest_frontier as frontier

    bbf = _load_build_bench()
    corpus = private_corpus("small")
    with _corpus_env(corpus, bbf) as cctally:
        conn = cctally.open_conversations_db()
        try:
            source_path = conn.execute(
                f"SELECT path FROM {table} WHERE path LIKE '/%' LIMIT 1"
            ).fetchone()[0]
            path = pathlib.Path(source_path)
            roots = (path.parent,)
            app_dir = pathlib.Path(corpus)
            frontier.record_activity(app_dir, provider, source_path)
            state = frontier.ConversationSyncFrontier(app_dir)
            assert state.seed_provider(provider, conn, roots=roots), _seed_detail(state)

            original = path.read_bytes()
            replacement = bytes([original[0] ^ 1]) + original[1:]
            path.write_bytes(replacement)
            current = path.stat()
            stored_mtime = conn.execute(
                f"SELECT mtime_ns FROM {table} WHERE path=?", (source_path,),
            ).fetchone()[0]
            if current.st_mtime_ns == stored_mtime:
                os.utime(
                    path,
                    ns=(current.st_atime_ns, current.st_mtime_ns + 1_000_000),
                )
            frontier.record_activity(app_dir, provider, source_path)

            plan = state.plan_provider(provider, conn, roots=roots)
            assert plan.mode == "full", _plan_detail(plan)
            assert plan.reason == "source_replaced", _plan_detail(plan)
        finally:
            conn.close()


@pytest.mark.parametrize("provider,table,complete_key", [
        ("claude", "session_files", "claude_ingest_walk_complete"),
    ])
def test_missing_full_walk_sentinel_invalidates_a_same_inode_store(
    private_corpus, provider, table, complete_key,
):
    """An interrupted destructive rebuild cannot retain its certificate."""
    import _lib_ingest_frontier as frontier

    bbf = _load_build_bench()
    corpus = private_corpus("small")
    with _corpus_env(corpus, bbf) as cctally:
        conn = cctally.open_cache_db()
        try:
            source_path = conn.execute(
                f"SELECT path FROM {table} WHERE path LIKE '/%' LIMIT 1"
            ).fetchone()[0]
            app_dir = pathlib.Path(corpus)
            roots = (pathlib.Path(source_path).parent,)
            frontier.record_activity(app_dir, provider, source_path)
            state = frontier.DashboardIngestFrontier(app_dir)
            assert state.seed_provider(provider, conn, roots=roots), _seed_detail(state)

            conn.execute(
                "DELETE FROM cache_meta WHERE key=?", (complete_key,)
            )
            conn.commit()
            plan = state.plan_provider(provider, conn, roots=roots)
            assert plan.mode == "full", _plan_detail(plan)
            assert plan.reason == "incomplete_store", _plan_detail(plan)
        finally:
            conn.close()


@pytest.mark.parametrize("dirty", [
    {"lock_contended": True},
    {"files_failed": 1},
    {"files_deferred_torn": 1},
    {"maintenance_failed": True},
    {"full_walk_complete": False},
    # #916: a residual-only walk with any per-file defect still refuses. A
    # stats object without the flag (Codex, ``_DebtCleared``) is the
    # ``{"full_walk_complete": False}`` case above, read through ``getattr``.
    {"full_walk_complete": False, "full_walk_residual_only": True,
     "files_failed": 1},
])
def test_a_dirty_full_provider_result_can_never_mint_a_certificate(dirty):
    import _lib_ingest_frontier as frontier

    values = {
        "lock_contended": False,
        "files_failed": 0,
        "files_deferred_torn": 0,
        "deferred_reason": None,
        "prune_refused": False,
        "budget_exhausted": False,
        "maintenance_failed": False,
        "full_walk_complete": True,
    }
    values.update(dirty)
    assert not frontier.provider_sync_certifiable(
        "full", types.SimpleNamespace(**values)
    )


def test_a_clean_residual_only_full_result_is_certifiable():
    """#916. Detects: the full leg refusing a walk whose only defect was
    orphan rows, which keeps an orphan store re-walking on every tick."""
    import _lib_ingest_frontier as frontier

    assert frontier.provider_sync_certifiable("full", types.SimpleNamespace(
        full_walk_complete=False, full_walk_residual_only=True))


def _codex_roots_from(conn):
    """The Codex session roots the private corpus actually ingested."""
    return tuple(sorted({
        pathlib.Path(str(row[0])).parent
        for row in conn.execute(
            "SELECT path FROM codex_session_files WHERE path LIKE '/%'")
    }, key=str))


def _codex_append_record(session_id: str, marker: str) -> str:
    """One valid Codex rollout record the ingesters both accept."""
    return json.dumps({
        "timestamp": "2026-09-10T12:00:00.000Z",
        "type": "event_msg",
        "payload": {"type": "token_count", "info": {
            "last_token_usage": {
                "input_tokens": 61, "cached_input_tokens": 0,
                "output_tokens": 41, "reasoning_output_tokens": 0,
                "total_tokens": 102},
            "total_token_usage": {"total_tokens": 10_000_000},
            "marker": marker,
            "session_id": session_id,
        }},
    }, separators=(",", ":")) + "\n"


def test_a_codex_append_racing_the_walk_is_found_on_the_next_normal_tick(
    private_corpus, monkeypatch,
):
    """#724, the whole of it, at the freshness bound that produced the lag.

    An append that lands mid-turn moves nothing any guard reads. There is no
    ticket, because the ticket is written by the post-turn hook; there is no
    directory change, because the file already existed; and the cursor is the
    one the walk itself just committed. The measured 83-, 151- and 165-second
    lag is the certificate's 120-second expiry being the only evidence that
    ever forced a re-walk.

    The race is the sharpest form of it: the append lands AFTER the walk
    committed that file's scan target and BEFORE the walk finished, so the
    certificate the walk mints is already stale at the moment it is minted.

    It passes for a stated reason rather than by accident. The file was just
    ingested, so it is in the recently-active set; the restat of that bounded
    set compares its size against the scan target the walk committed; and the
    clock is held at half the expiry throughout, so nothing here is the age
    bound firing.
    """
    import _lib_ingest_frontier as frontier

    bbf = _load_build_bench()
    corpus = private_corpus("small")
    clock = _FrozenClock()
    monkeypatch.setattr(frontier, "_now", clock)
    app_dir = pathlib.Path(corpus)
    marker = "769-s6-racing-append"

    with _corpus_env(corpus, bbf) as cctally:
        conn = cctally.open_cache_db()
        try:
            codex_roots = _codex_roots_from(conn)
            assert codex_roots, "the private corpus retained no Codex rollout"
            target_row = conn.execute(
                "SELECT path, last_session_id FROM codex_session_files "
                "WHERE path LIKE '/%' ORDER BY size_bytes DESC LIMIT 1"
            ).fetchone()
            target = str(target_row[0])
            session_id = str(target_row[1] or "racing-session")

            accounting = frontier.DashboardIngestFrontier(app_dir)
            cutoff = accounting.capture_cutoff()
            assert isinstance(cutoff, frontier.MarkerCutoff)
        finally:
            conn.close()

        # The transcript consumer is certified FIRST, over the corpus as it
        # stands now. Both appends below therefore land behind its certificate
        # too, which is the real shape of a tick: one pass finishes, the turn
        # continues, and the next pass has to find what arrived in between.
        conv = cctally.open_conversations_db()
        try:
            transcripts = frontier.ConversationSyncFrontier(app_dir)
            conversation_cutoff = transcripts.capture_cutoff()
            cctally.sync_codex_conversations(conv)
            assert transcripts.seed_provider(
                "codex", conv, roots=codex_roots, cutoff=conversation_cutoff,
            ), _seed_detail(transcripts)
        finally:
            conv.close()

        conn = cctally.open_cache_db()
        try:
            # The walk must actually PROCESS this file for the race to have
            # a moment to land in, so one ordinary append precedes it. That is
            # also the real shape of the incident: a turn is under way, the
            # walk picks the file up, and the next record arrives while the
            # walk is still running.
            with open(target, "a", encoding="utf-8") as fh:
                fh.write(_codex_append_record(session_id, marker + "-pre"))
                fh.flush()
                os.fsync(fh.fileno())

            appended = {"done": False}

            def race(path_str):
                # After THIS file's scan target committed, before the walk
                # finishes. No ticket is written, exactly as a mid-turn append
                # produces none.
                if appended["done"] or path_str != target:
                    return
                with open(target, "a", encoding="utf-8") as fh:
                    fh.write(_codex_append_record(session_id, marker))
                    fh.flush()
                    os.fsync(fh.fileno())
                appended["done"] = True

            walk = cctally.sync_codex_cache(conn, _on_file_committed=race)
            assert appended["done"], (
                "the race never fired, so this test proves nothing")
            assert walk.full_walk_complete, walk

            assert accounting.seed_provider(
                "codex", conn, roots=codex_roots, cutoff=cutoff,
            ), _seed_detail(accounting)
        finally:
            conn.close()

        # Well inside the age bound for every assertion below.
        clock.advance(frontier.FRONTIER_CERTIFICATE_MAX_AGE_SECONDS * 0.5)

        conn = cctally.open_cache_db()
        try:
            plan = _assert_plan(
                accounting.plan_provider("codex", conn, roots=codex_roots),
                mode="targeted", reason="recent_activity",
                note=("the racing append left no ticket, so only the "
                      "recently-active restat can find it before the expiry"),
            )
            assert plan.paths == frozenset({target}), plan.paths
            stats = cctally.sync_codex_cache(conn, only_paths=set(plan.paths))
            assert stats.files_failed == 0, stats
            accounting.commit_provider(plan, conn, roots=codex_roots)
            published = conn.execute(
                "SELECT COUNT(*) FROM codex_session_entries "
                " WHERE source_path=? AND total_tokens=102",
                (target,)).fetchone()[0]
            assert published >= 1, (
                "the appended record never reached the accounting store")
        finally:
            conn.close()

        conv = cctally.open_conversations_db()
        try:
            conversation_plan = _assert_plan(
                transcripts.plan_provider("codex", conv, roots=codex_roots),
                mode="targeted", reason="recent_activity",
                note="the transcript consumer is blind to the same append",
            )
            assert conversation_plan.paths == frozenset({target})
            cctally.sync_codex_conversations(
                conv, only_paths=set(conversation_plan.paths))
            transcripts.commit_provider(
                conversation_plan, conv, roots=codex_roots)
            stored = conv.execute(
                "SELECT COUNT(*) FROM codex_conversation_events "
                " WHERE source_path=?", (target,)).fetchone()[0]
            assert stored >= 1, (
                "the appended record never reached the transcript store")
        finally:
            conv.close()

        # One generation, and both consumers on it.
        assert accounting.evidence_generation("codex") is not None
        assert (
            accounting.evidence_generation("codex")
            == transcripts.evidence_generation("codex")
        )
        assert accounting.generation_retired(
            "codex", accounting.evidence_generation("codex")), (
            "both consumers committed, so the shared generation must retire")


class _FrozenClock:
    """A monotonic clock a test advances deliberately."""

    def __init__(self, start=1_000.0):
        self.value = float(start)

    def __call__(self):
        return self.value

    def advance(self, seconds):
        self.value += float(seconds)


_AGE_BOUND_FRONTIERS = [
    ("DashboardIngestFrontier", "open_cache_db", "session_files"),
    (
        "ConversationSyncFrontier",
        "open_conversations_db",
        "conversation_source_files",
    ),
]


@pytest.mark.parametrize(
    "frontier_class,open_db,source_table", _AGE_BOUND_FRONTIERS[:1])
def test_an_unchanged_certificate_expires_once_it_reaches_its_maximum_age(
    private_corpus, monkeypatch, frontier_class, open_db, source_table,
):
    """Staleness is bounded by elapsed time, not only by writer-supplied evidence.

    Every other guard compares evidence that some writer must produce: a hook
    ticket, a directory mtime, a schema version, a cursor.  When the hook that
    writes tickets never runs at all, appending to an already-tracked source
    file moves none of them, so the certificate stays authoritative for as long
    as the process lives.  The age bound is the only check that fires without
    any writer's cooperation, so it is what makes worst-case staleness finite.
    """
    import _lib_ingest_frontier as frontier

    bbf = _load_build_bench()
    corpus = private_corpus("small")
    clock = _FrozenClock()
    monkeypatch.setattr(frontier, "_now", clock)
    with _corpus_env(corpus, bbf) as cctally:
        conn = getattr(cctally, open_db)()
        try:
            source_path = conn.execute(
                f"SELECT path FROM {source_table} WHERE path LIKE '/%' LIMIT 1"
            ).fetchone()[0]
            roots = (pathlib.Path(source_path).parent,)
            app_dir = pathlib.Path(corpus)
            state = getattr(frontier, frontier_class)(app_dir)
            assert state.seed_provider("claude", conn, roots=roots), _seed_detail(state)

            bound = frontier.FRONTIER_CERTIFICATE_MAX_AGE_SECONDS
            clock.advance(bound * 0.5)
            _assert_plan(state.plan_provider(
                "claude", conn, roots=roots,
            ), mode="caught_up", note=(
                "a certificate inside its age bound must still skip the walk, "
                "or the bound has destroyed the fast negative outright"))

            clock.advance(bound * 0.5)
            expired = state.plan_provider("claude", conn, roots=roots)
            assert expired.mode == "full", _plan_detail(expired)
            assert expired.reason == "certificate_expired", _plan_detail(expired)
        finally:
            conn.close()


def test_dashboard_tick_skips_caught_up_estates_and_ingests_append_immediately(
    private_corpus, monkeypatch,
):
    """The real refresh uses the certificate and publishes a new row on tick 1."""
    import _lib_ingest_frontier as frontier

    bbf = _load_build_bench()
    corpus = private_corpus("small")
    with _corpus_env(corpus, bbf) as cctally:
        tui = cctally._cctally_tui
        dash = cctally._load_sibling("_cctally_dashboard")
        conn = cctally.open_cache_db()
        try:
            claude_path = conn.execute(
                "SELECT path FROM session_files WHERE path LIKE '/%' LIMIT 1"
            ).fetchone()[0]
            codex_path = conn.execute(
                "SELECT path FROM codex_session_files WHERE path LIKE '/%' LIMIT 1"
            ).fetchone()[0]
        finally:
            conn.close()
        frontier.record_activity(pathlib.Path(corpus), "claude", claude_path)
        frontier.record_activity(pathlib.Path(corpus), "codex", codex_path)

        calls = {"claude": [], "codex": []}
        real_claude = tui.sync_cache
        real_codex = tui.sync_codex_cache

        def claude_spy(conn, **kwargs):
            calls["claude"].append(kwargs.get("only_paths"))
            return real_claude(conn, **kwargs)

        def codex_spy(conn, **kwargs):
            calls["codex"].append(kwargs.get("only_paths"))
            return real_codex(conn, **kwargs)

        monkeypatch.setattr(tui, "sync_cache", claude_spy)
        monkeypatch.setattr(tui, "sync_codex_cache", codex_spy)
        ref = dash._SnapshotRef(tui._tui_empty_snapshot(bbf.CORPUS_CLOCK_UTC))
        hub = _CapturingHub()
        locked = tui._make_run_sync_now_locked(
            ref=ref, hub=hub, pinned_now=bbf.CORPUS_CLOCK_UTC,
            display_tz_pref_override=None, runtime_bind="127.0.0.1",
        )

        locked(False)  # establishes both trusted full-sync certificates
        assert ref.get().last_sync_error is None
        first_counts = {name: len(values) for name, values in calls.items()}
        conn = cctally.open_cache_db()
        try:
            probe = locked._ingest_frontier.plan_provider(
                "claude", conn,
                roots=tuple(tui._cctally_core._resolve_claude_projects_dirs()),
                guard_paths=(tui._cctally_core.CLAUDE_SETTINGS_PATH,),
            )
        finally:
            conn.close()
        assert probe.mode == "caught_up", _plan_detail(probe, (
            probe.reason, locked._ingest_frontier.last_seed_failure,
        ))
        locked(False)  # genuinely caught up: neither provider sync is called
        assert {name: len(values) for name, values in calls.items()} == first_counts

        conn = cctally.open_cache_db()
        try:
            before = conn.execute("SELECT COUNT(*) FROM session_entries").fetchone()[0]
        finally:
            conn.close()
        row = {
            "type": "assistant",
            "uuid": "issue-680-a",
            "parentUuid": None,
            "sessionId": "issue-680-session",
            "timestamp": bbf.CORPUS_CLOCK_UTC.isoformat(),
            "cwd": "/bench/issue-680",
            "gitBranch": "main",
            "requestId": "issue-680-request",
            "message": {
                "id": "issue-680-message",
                "role": "assistant",
                "model": "claude-sonnet-4-5-20250929",
                "content": "bounded append",
                "usage": {
                    "input_tokens": 100,
                    "output_tokens": 50,
                    "cache_read_input_tokens": 0,
                    "cache_creation_input_tokens": 0,
                },
            },
        }
        with pathlib.Path(claude_path).open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row) + "\n")
        frontier.record_activity(pathlib.Path(corpus), "claude", claude_path)
        locked(False)
        assert calls["claude"][-1] == {claude_path}
        assert len(calls["codex"]) == first_counts["codex"]
        conn = cctally.open_cache_db()
        try:
            after = conn.execute("SELECT COUNT(*) FROM session_entries").fetchone()[0]
        finally:
            conn.close()
        assert after == before + 1
        assert ref.get().last_sync_error is None


@pytest.mark.parametrize("rotate", [False, True])
def test_activity_marker_write_all_handles_regular_file_short_writes(
    tmp_path, monkeypatch, rotate,
):
    """A successful hook ticket is one complete newline-delimited record."""
    import _lib_ingest_frontier as frontier

    app_dir = tmp_path / "app"
    marker = frontier.activity_marker_path(app_dir)
    monkeypatch.setattr(
        frontier,
        "_MARKER_ROTATE_BYTES",
        0 if rotate else 1024 * 1024,
    )
    real_write = frontier.os.write
    writes = []

    def short_then_complete(fd, payload):
        # Shorten the TICKET's first write, not the ledger sidecar's. #769 S6
        # routes the sidecar through the same `_write_all`, and the ticket
        # payload is the one that ends with the record terminator, so that is
        # what selects it.
        if not bytes(payload).endswith(b"\n"):
            return real_write(fd, payload)
        writes.append(len(payload))
        if len(writes) == 1:
            prefix = max(1, len(payload) // 2)
            return real_write(fd, payload[:prefix])
        return real_write(fd, payload)

    monkeypatch.setattr(frontier.os, "write", short_then_complete)
    assert frontier.record_activity(app_dir, "claude", "/tmp/session.jsonl")
    raw = marker.read_bytes()
    assert raw.endswith(b"\n")
    record = json.loads(raw.decode("utf-8"))
    assert record["path"] == "/tmp/session.jsonl"
    assert record["provider"] == "claude"
    # #769 S6: every ticket carries the ledger generation it was written under
    # and its durable sequence in that ledger.
    assert isinstance(record["epoch"], str) and record["epoch"]
    assert record["seq"] == 1
    assert len(writes) >= 2


@pytest.mark.parametrize("family_after_retry", ["readable"])
def test_dashboard_second_recovery_failure_retains_complete_snapshot(
    private_corpus, monkeypatch, family_after_retry,
):
    """The real recover-once loop cannot publish its partial replacement.

    ``unreadable``: the replacement family still fails to open after the
    retried plan failed (#862, the regression `1195ed393` fixed by its
    fixture). Detects a tick that, having already surfaced the sync error,
    runs the read-model owner phase anyway: its `open_cache_db` meets the
    unreadable family and starts a second destructive recovery in the same
    tick."""
    bbf = _load_build_bench()
    corpus = private_corpus("small")
    with _corpus_env(corpus, bbf) as cctally:
        tui = cctally._cctally_tui
        dash = cctally._load_sibling("_cctally_dashboard")
        cache_mod = cctally._load_sibling("_cctally_cache")
        ref = dash._SnapshotRef(tui._tui_empty_snapshot(bbf.CORPUS_CLOCK_UTC))
        locked = tui._make_run_sync_now_locked(
            ref=ref, hub=_CapturingHub(), pinned_now=bbf.CORPUS_CLOCK_UTC,
            display_tz_pref_override=None, runtime_bind="127.0.0.1",
        )
        locked(False)
        prior = ref.get()
        assert prior.last_sync_error is None

        calls = {"plan": 0, "recover": 0}

        def fail_on_both_families(*args, **kwargs):
            calls["plan"] += 1
            raise sqlite3.DatabaseError("database disk image is malformed")

        monkeypatch.setattr(
            locked._ingest_frontier, "plan_provider", fail_on_both_families,
        )

        def replace_once(exc, *, origin, active_conn):
            calls["recover"] += 1
            cache_path = pathlib.Path(corpus) / "cache.db"
            replacement = pathlib.Path(corpus) / "cache-retry.db"
            backup = pathlib.Path(corpus) / "cache-before-retry.db"
            replacement_conn = sqlite3.connect(replacement)
            try:
                active_conn.backup(replacement_conn)
                # Model the replacement after destructive rebuild started but
                # before either provider completed. If the retry also fails,
                # reading this family would visibly publish an empty partial.
                replacement_conn.execute("DELETE FROM session_entries")
                replacement_conn.execute("DELETE FROM codex_session_entries")
                replacement_conn.execute(
                    "DELETE FROM cache_meta WHERE key IN (?, ?)",
                    (
                        "claude_ingest_walk_complete",
                        "dashboard_codex_full_walk_complete",
                    ),
                )
                replacement_conn.commit()
            finally:
                replacement_conn.close()
                active_conn.close()
            # Like `_recover_corrupt_cache`, the W9 keeper yields and the
            # whole family moves: a replacement opened beside the old WAL and
            # WAL index would read the old store's frames over its own pages.
            import _lib_wal_checkpoint
            _lib_wal_checkpoint.release(cache_path)
            for sidecar in ("", "-wal", "-shm"):
                member = cache_path.with_name(cache_path.name + sidecar)
                if member.exists():
                    member.replace(backup.with_name(backup.name + sidecar))
            replacement.replace(cache_path)
            return True

        monkeypatch.setattr(cache_mod, "_recover_corrupt_cache", replace_once)
        if family_after_retry == "unreadable":
            real_open = cache_mod._cache_open_guarded

            def open_after_retry():
                # Once the retried plan has failed, every later open of the
                # family in this tick meets the corruption again.
                if calls["plan"] >= 2:
                    raise sqlite3.DatabaseError(
                        "database disk image is malformed")
                return real_open()

            monkeypatch.setattr(
                cache_mod, "_cache_open_guarded", open_after_retry)
        locked(False)

        after = ref.get()
        assert calls == {"plan": 2, "recover": 1}, (
            "one tick may make at most one recovery attempt")
        assert after.sessions == prior.sessions
        assert after.trend == prior.trend
        assert after.current_week == prior.current_week
        assert after.last_sync_at == prior.last_sync_at
        assert after.last_sync_error.startswith("sync-cache:")
